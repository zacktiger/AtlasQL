"""Natural language -> GeoFilter, via a language model constrained to a schema.

This is a convenience layer over the existing engine, never the engine itself.
The model's only job is to emit a GeoFilter; it never sees the database, never
writes SQL, and never executes anything. The object it returns goes through the
same Pydantic model and the same server-side validation as a filter built by
hand in the UI, and then through the same SQL builder.

Two backends, chosen by `config.PARSER_BACKEND`, and the model is the only
thing that differs between them:

  * "anthropic" - Claude, with forced strict tool use.
  * "openai" - any OpenAI-compatible server given the same schema as
    `response_format: json_schema`. That is how an open-weights model runs:
    llama.cpp's server compiles the schema into a grammar and masks every token
    that would leave it, so constrained decoding plays the part strict tool use
    plays for Claude.

Three things keep the boundary honest, on either backend:

  * The schema is generated from the live metric registry, so the metric field
    is an enum of names that actually exist. Under strict tool use or a
    grammar, a hallucinated metric cannot be represented in the response.
  * Output is forced to the schema, so the model cannot reply with prose
    instead of a filter.
  * The result is re-validated server-side anyway - parsed by the GeoFilter
    model, then checked against the registry - because a schema is a constraint
    on the model, not a guarantee about our own code paths. This matters more
    for the open backend: a hosted provider may accept `response_format` and
    not enforce it.
"""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from typing import Any

import psycopg

from atlasql import config, query
from atlasql.models import GeoFilter

log = logging.getLogger(__name__)

MODEL = "claude-opus-5"
TOOL_NAME = "emit_geo_filter"

# Extraction against a fixed schema is not a reasoning-heavy task, and this
# call sits in front of a user waiting to see their query.
EFFORT = "low"

# Thinking is left on. On this model, disabling it can cause a tool call to be
# written into the visible text instead of a tool_use block - the turn succeeds,
# the call never happens, and nothing errors. A forced tool_choice is exactly
# the shape that failure mode ruins, so the latency is worth it; effort is the
# cost lever instead.
MAX_TOKENS = 8192

SYSTEM_PROMPT = """\
You translate a user's geography question into a GeoFilter for AtlasQL, a query
engine over the world's administrative hierarchy.

Rules:
- {output_rule}
- Use only the metrics listed below. If the question needs a metric that is not
  listed, pick the closest listed one and leave the rest of the filter faithful
  to the question; the server will tell the user what is missing.
- Leave `level` as "auto" unless the user names a tier (countries, states,
  cities). "auto" picks the most detailed level where every metric has data.
- Convert units to the metric's own unit before emitting a value: "40k" is
  40000, "2,000 m" is 2000, "5 million people" is 5000000.
- `sort_by` should be the metric the user ranks by ("highest", "largest",
  "top"). Leave it null when they do not rank.
- `order` is "desc" for highest/most/largest and "asc" for lowest/least.
- `top_n` is 10 unless the user asks for a different count.

Metrics available:
{metrics}

Levels: {levels}
"""

OUTPUT_RULES = {
    "anthropic": f"Emit exactly one call to the {TOOL_NAME} tool. Never answer in prose.",
    "openai": (
        "Reply with exactly one JSON object matching the GeoFilter schema and "
        "nothing else. Never answer in prose."
    ),
}

# The open backend sends the schema twice: as text, here, and as the grammar in
# response_format. The grammar alone fixes the shape but never shows the model
# what a field means - "Tier to query; 'auto' unless the user names one" lives
# only in the schema's descriptions. Measured on evals/parse_cases.jsonl with
# Qwen3.5-2B, the grammar alone left `level` at "auto" when the question named a
# tier: level accuracy 67.5% without the text, 92.5% with it. Claude's tool use
# shows the model the schema as part of the tool, so the anthropic backend
# needs nothing extra.
SCHEMA_PREAMBLE = "\n\nThe JSON object follows this schema; read its field descriptions:\n"

# The open backend returns the filter as plain JSON with no thinking ahead of
# it, so this only has to hold one filter. A grammar allows runs of whitespace,
# and a small model can fall into one; the cap turns that into a ParseFailed in
# seconds rather than a request that runs to the timeout.
OPEN_MAX_TOKENS = 512


class ParserUnavailable(RuntimeError):
    """No API credentials configured, so the parser cannot run."""


class ParseFailed(RuntimeError):
    """The model did not return a usable filter."""


def _metric_catalogue(registry: dict[str, dict]) -> str:
    lines = []
    for name, info in sorted(registry.items()):
        unit = f" ({info['unit']})" if info.get("unit") else ""
        lines.append(f"- {name}{unit}: {info['label']}. {info.get('description') or ''}".strip())
    return "\n".join(lines)


def build_tool(metric_names: list[str]) -> dict[str, Any]:
    """The GeoFilter tool schema, with metrics pinned to the live registry.

    `strict` is set, which requires every property to be listed in `required`
    and `additionalProperties` to be false. Optional fields are expressed as a
    nullable union rather than by omission, since under strict tool use the
    model must supply every key.
    """
    metric_enum = {"type": "string", "enum": metric_names}
    return {
        "name": TOOL_NAME,
        "description": (
            "Emit the structured filter that answers the user's question. The "
            "filter is shown to the user for review before it runs."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["level", "conditions", "sort_by", "order", "top_n"],
            "properties": {
                "level": {
                    "type": "string",
                    "enum": [*config.LEVELS, "auto"],
                    "description": "Tier to query; 'auto' unless the user names one.",
                },
                "conditions": {
                    "type": "array",
                    "description": "Numeric conditions, all of which must hold.",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["metric", "op", "value"],
                        "properties": {
                            "metric": metric_enum,
                            "op": {"type": "string", "enum": [">", "<", ">=", "<=", "=="]},
                            "value": {"type": "number"},
                        },
                    },
                },
                "sort_by": {
                    "anyOf": [metric_enum, {"type": "null"}],
                    "description": "Metric to rank by, or null.",
                },
                "order": {"type": "string", "enum": ["desc", "asc"]},
                "top_n": {"type": "integer", "description": "How many results, 1 to 100."},
            },
        },
    }


# Constructing the SDK client resolves credentials, which measured 371 ms — it
# looks beyond the environment variable for a CLI profile and federated
# credentials. /metadata calls is_configured() on every page load just to decide
# whether to show the natural language box, so paying that per request made the
# frontend's first fetch four times slower than every query it can run.
#
# The client is cached instead. It is reusable and thread-safe, so this also
# gives /parse a warm HTTP connection pool rather than a fresh one per parse.
# The TTL exists for the one case where the answer can change under a running
# process: a developer running `ant auth login` mid-session. In a deployment
# credentials come from the environment and are fixed until the process
# restarts, so this only ever re-resolves an answer that cannot have changed.
_CREDENTIAL_TTL_S = 60.0
_credential_lock = threading.Lock()
_cached_client: tuple[float, Any | None, ParserUnavailable | None] | None = None


def _resolve_client():
    """Construct a client, or the ParserUnavailable explaining why not.

    The SDK constructs happily with no credentials and only fails when it comes
    to build the request headers, so constructing is not a check. The resolved
    attributes are: an unset env var is not proof of nothing, because the SDK
    also picks up an `ant auth login` profile or federated credentials, and all
    of those land here.
    """
    try:
        import anthropic
    except ImportError as exc:  # pragma: no cover - dependency is in requirements
        return None, ParserUnavailable("the anthropic package is not installed")

    client = anthropic.Anthropic()
    if not any(
        getattr(client, attribute, None)
        for attribute in ("api_key", "auth_token", "credentials")
    ):
        return None, ParserUnavailable(
            "no Anthropic credentials available; set ANTHROPIC_API_KEY to enable "
            "natural language queries"
        )
    return client, None


def _client():
    """The cached Anthropic client, or raise ParserUnavailable."""
    global _cached_client
    now = time.monotonic()
    with _credential_lock:
        cached = _cached_client
        if cached is not None and now - cached[0] < _CREDENTIAL_TTL_S:
            if cached[2] is not None:
                raise cached[2]
            return cached[1]

    client, unavailable = _resolve_client()

    with _credential_lock:
        _cached_client = (now, client, unavailable)
    if unavailable is not None:
        raise unavailable
    return client


def _forget_client() -> None:
    """Drop the cached client, so a test can change the environment."""
    global _cached_client
    with _credential_lock:
        _cached_client = None


def _translate(exc: Exception) -> Exception:
    """Map an SDK failure onto ours, so the API answers with the right status.

    Anything about credentials is the deployment's problem to fix and belongs
    in ParserUnavailable (503); everything else is this request failing and
    belongs in ParseFailed (502).
    """
    import anthropic

    if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return ParserUnavailable(f"Anthropic rejected the credentials: {exc}")
    # Raised while building headers when no credential resolved at all.
    if isinstance(exc, TypeError) and "authentication method" in str(exc):
        return ParserUnavailable(
            "no Anthropic credentials available; set ANTHROPIC_API_KEY to enable "
            "natural language queries"
        )
    if isinstance(exc, anthropic.RateLimitError):
        return ParseFailed("the parser is rate limited; try again shortly")
    if isinstance(exc, anthropic.APIConnectionError):
        return ParseFailed(f"could not reach the Anthropic API: {exc}")
    if isinstance(exc, anthropic.APIStatusError):
        return ParseFailed(f"the Anthropic API returned {exc.status_code}: {exc}")
    return exc


def _extract_tool_input(response) -> dict:
    """Pull the filter out of the response, or say what came back instead."""
    # Safety classifiers can decline a request; that arrives as a normal
    # response with an empty or partial body rather than an exception.
    if getattr(response, "stop_reason", None) == "refusal":
        raise ParseFailed("the request was declined by the model's safety system")

    for block in response.content:
        if getattr(block, "type", None) == "tool_use" and block.name == TOOL_NAME:
            return dict(block.input)

    text = " ".join(
        block.text for block in response.content if getattr(block, "type", None) == "text"
    )
    raise ParseFailed(f"the model returned no filter{': ' + text if text else ''}")


def build_system_prompt(registry: dict[str, dict], backend: str) -> str:
    return SYSTEM_PROMPT.format(
        output_rule=OUTPUT_RULES[backend],
        metrics=_metric_catalogue(registry),
        levels=", ".join(config.LEVELS),
    )


def _anthropic_filter(system: str, tool: dict[str, Any], text: str) -> dict:
    client = _client()
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=system,
            output_config={"effort": EFFORT},
            tools=[tool],
            tool_choice={"type": "tool", "name": TOOL_NAME},
            messages=[{"role": "user", "content": text}],
        )
    except Exception as exc:  # noqa: BLE001 - re-raised as one of ours below
        raise _translate(exc) from exc
    return _extract_tool_input(response)


# One HTTP client for the process, for the same reason the Anthropic client is
# cached: a warm connection pool rather than a TCP and TLS handshake per parse.
_http_lock = threading.Lock()
_http_client = None


def _http():
    global _http_client
    with _http_lock:
        if _http_client is None:
            import httpx

            _http_client = httpx.Client(timeout=config.PARSER_TIMEOUT_S)
        return _http_client


def _openai_filter(system: str, tool: dict[str, Any], text: str) -> dict:
    """Ask an OpenAI-compatible server for the filter, constrained to the schema."""
    import httpx

    if not (config.PARSER_BASE_URL and config.PARSER_MODEL):
        raise ParserUnavailable(
            "the open-model parser needs ATLASQL_PARSER_BASE_URL and ATLASQL_PARSER_MODEL"
        )
    # GeoFilter needs at least one condition. Under a grammar the model can
    # only do what the schema allows, and without this it answers a pure
    # ranking question ("top 5 most populous countries") with
    # `"conditions": []`, which validation then rejects. Set here rather than in
    # build_tool because the Claude path is unchanged and untested by this.
    schema = copy.deepcopy(tool["input_schema"])
    schema["properties"]["conditions"]["minItems"] = 1
    body = {
        "model": config.PARSER_MODEL,
        "messages": [
            {
                "role": "system",
                "content": system + SCHEMA_PREAMBLE + json.dumps(schema),
            },
            {"role": "user", "content": text},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": TOOL_NAME, "strict": True, "schema": schema},
        },
        # Extraction, not generation: the same question should give the same
        # filter every time it is asked.
        "temperature": 0,
        "max_tokens": OPEN_MAX_TOKENS,
    }
    headers = {"Authorization": f"Bearer {config.PARSER_API_KEY}"} if config.PARSER_API_KEY else {}
    url = f"{config.PARSER_BASE_URL}/chat/completions"
    try:
        response = _http().post(url, json=body, headers=headers)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403):
            raise ParserUnavailable(f"the model server rejected the credentials ({status})") from exc
        if status == 429:
            raise ParseFailed("the parser is rate limited; try again shortly") from exc
        raise ParseFailed(f"the model server returned {status}: {exc.response.text[:300]}") from exc
    except httpx.HTTPError as exc:
        raise ParseFailed(f"could not reach the model server at {url}: {exc}") from exc

    choice = response.json()["choices"][0]
    content = (choice.get("message") or {}).get("content") or ""
    if choice.get("finish_reason") == "length":
        raise ParseFailed("the model ran out of tokens before finishing the filter")
    try:
        raw = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ParseFailed(f"the model returned no filter: {content[:200]}") from exc
    if not isinstance(raw, dict):
        raise ParseFailed(f"the model returned no filter: {content[:200]}")
    return raw


_BACKENDS = {"anthropic": _anthropic_filter, "openai": _openai_filter}


def _check_registry(geo_filter: GeoFilter, registry: dict[str, dict]) -> None:
    """Reject a metric the registry does not hold, as query.validate_metrics does."""
    unknown = sorted(m for m in query._requested_metrics(geo_filter) if m not in registry)
    if unknown:
        raise query.UnknownMetricError(
            f"unknown metric(s): {', '.join(unknown)}",
            blocking_metric=unknown[0],
            known_metrics=sorted(registry),
        )


def translate(text: str, registry: dict[str, dict]) -> GeoFilter:
    """Turn a question into a validated GeoFilter against a given registry.

    `parse` calls this with the live registry. It is separate so the parser can
    be evaluated against a registry snapshot with no database (evals/).
    """
    if not registry:
        raise ParseFailed("no metrics are registered, so nothing can be parsed")
    backend = config.PARSER_BACKEND
    if backend not in _BACKENDS:
        raise ParserUnavailable(f"unknown parser backend {backend!r}")

    tool = build_tool(sorted(registry))
    raw = _BACKENDS[backend](build_system_prompt(registry, backend), tool, text)
    log.info("parsed %r -> %s", text, json.dumps(raw, sort_keys=True))

    # Re-validation, in this order on purpose: the Pydantic model rejects a
    # malformed shape, then the registry check rejects a metric that does not
    # exist. Neither trusts the schema to have held.
    geo_filter = GeoFilter.model_validate(raw)
    _check_registry(geo_filter, registry)
    return geo_filter


def parse(text: str, conn: psycopg.Connection | None = None) -> GeoFilter:
    """Turn a natural language question into a validated GeoFilter.

    Does not execute anything. The caller gets a filter to show the user.
    """
    if conn is None:
        from atlasql import db

        with db.connect() as owned:
            return parse(text, owned)

    return translate(text, query.registered_metrics(conn))


def is_configured() -> bool:
    """Whether a live parse could run, for /metadata to advertise.

    The open backend is judged on configuration alone. Probing the model
    server here would put a network round trip on every page load, which is
    the cost the cached Anthropic client exists to avoid.
    """
    if config.PARSER_BACKEND == "openai":
        return bool(config.PARSER_BASE_URL and config.PARSER_MODEL)
    if config.PARSER_BACKEND != "anthropic":
        return False
    try:
        _client()
    except ParserUnavailable:
        return False
    return True
