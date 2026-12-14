"""The open-model backend: any OpenAI-compatible server, schema-constrained.

These run against the registry snapshot in evals/ and a mocked HTTP transport,
so they need neither a database nor a model server. As with the Claude tests,
what they check is the boundary, not the model: the schema reaches the server
as a constraint, and whatever comes back is re-validated.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from atlasql import config, parser, query

REGISTRY = json.loads(
    (Path(__file__).resolve().parent.parent / "evals" / "metric_registry.json").read_text(
        encoding="utf-8"
    )
)

GOOD = {
    "level": "auto",
    "conditions": [{"metric": "gdp_per_capita", "op": ">", "value": 40000}],
    "sort_by": None,
    "order": "desc",
    "top_n": 10,
}


@pytest.fixture
def open_backend(monkeypatch):
    monkeypatch.setattr(config, "PARSER_BACKEND", "openai")
    monkeypatch.setattr(config, "PARSER_BASE_URL", "http://model.test/v1")
    monkeypatch.setattr(config, "PARSER_MODEL", "some-open-model")
    monkeypatch.setattr(config, "PARSER_API_KEY", "")
    sent: list[dict] = []

    def install(handler):
        def recording(request: httpx.Request) -> httpx.Response:
            sent.append(json.loads(request.content))
            return handler(request)

        monkeypatch.setattr(
            parser, "_http", lambda: httpx.Client(transport=httpx.MockTransport(recording))
        )
        return sent

    return install


def completion(content: str, finish_reason: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]},
    )


def test_the_schema_is_sent_as_a_constraint_not_a_suggestion(open_backend):
    sent = open_backend(lambda r: completion(json.dumps(GOOD)))
    result = parser.translate("rich countries", REGISTRY)

    assert result.conditions[0].metric == "gdp_per_capita"
    body = sent[0]
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["strict"] is True
    metric_enum = fmt["json_schema"]["schema"]["properties"]["conditions"]["items"][
        "properties"
    ]["metric"]["enum"]
    assert metric_enum == sorted(REGISTRY)
    assert body["model"] == "some-open-model"
    assert body["temperature"] == 0
    # The prompt carries the real catalogue, and asks for JSON rather than a tool call.
    system = body["messages"][0]["content"]
    assert all(name in system for name in REGISTRY)
    assert parser.TOOL_NAME + " tool" not in system
    # The schema is also in the prompt as text. The grammar fixes the shape but
    # does not tell the model what a field means; without the descriptions a
    # small model leaves `level` at "auto" when a tier is named (evals/).
    assert parser.SCHEMA_PREAMBLE in system
    assert "Tier to query; 'auto' unless the user names one." in system
    # A GeoFilter needs a condition, so the grammar must not allow none.
    assert fmt["json_schema"]["schema"]["properties"]["conditions"]["minItems"] == 1


def test_a_hallucinated_metric_is_rejected_even_if_the_server_ignored_the_schema(open_backend):
    """A hosted provider can accept response_format and not enforce it."""
    bad = {**GOOD, "conditions": [{"metric": "unicorn_density", "op": ">", "value": 1}]}
    open_backend(lambda r: completion(json.dumps(bad)))
    with pytest.raises(query.UnknownMetricError) as excinfo:
        parser.translate("unicorns", REGISTRY)
    assert excinfo.value.blocking_metric == "unicorn_density"


def test_an_unknown_sort_metric_is_rejected_too(open_backend):
    open_backend(lambda r: completion(json.dumps({**GOOD, "sort_by": "happiness"})))
    with pytest.raises(query.UnknownMetricError):
        parser.translate("happy rich countries", REGISTRY)


def test_prose_instead_of_json_is_a_parse_failure(open_backend):
    open_backend(lambda r: completion("Sure! Here are some rich countries..."))
    with pytest.raises(parser.ParseFailed, match="no filter"):
        parser.translate("rich countries", REGISTRY)


def test_running_out_of_tokens_is_reported_not_parsed(open_backend):
    open_backend(lambda r: completion('{"level": "auto", "conditions": [', "length"))
    with pytest.raises(parser.ParseFailed, match="out of tokens"):
        parser.translate("rich countries", REGISTRY)


def test_a_malformed_filter_is_rejected_before_the_engine(open_backend):
    open_backend(lambda r: completion(json.dumps({**GOOD, "top_n": 5000})))
    with pytest.raises(Exception) as excinfo:  # pydantic ValidationError
        parser.translate("rich countries", REGISTRY)
    assert "top_n" in str(excinfo.value)


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, parser.ParserUnavailable), (429, parser.ParseFailed), (500, parser.ParseFailed)],
)
def test_server_errors_map_onto_the_right_exception(open_backend, status, expected):
    open_backend(lambda r: httpx.Response(status, text="nope"))
    with pytest.raises(expected):
        parser.translate("rich countries", REGISTRY)


def test_an_unreachable_server_is_a_parse_failure(open_backend):
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    open_backend(refuse)
    with pytest.raises(parser.ParseFailed, match="could not reach"):
        parser.translate("rich countries", REGISTRY)


def test_configuration_alone_decides_availability(monkeypatch):
    """No network probe: /metadata calls this on every page load."""
    monkeypatch.setattr(config, "PARSER_BACKEND", "openai")
    monkeypatch.setattr(config, "PARSER_BASE_URL", "http://model.test/v1")
    monkeypatch.setattr(config, "PARSER_MODEL", "")
    assert parser.is_configured() is False
    monkeypatch.setattr(config, "PARSER_MODEL", "some-open-model")
    assert parser.is_configured() is True


def test_an_unknown_backend_is_unavailable_not_a_crash(monkeypatch):
    monkeypatch.setattr(config, "PARSER_BACKEND", "nonsense")
    assert parser.is_configured() is False
    with pytest.raises(parser.ParserUnavailable):
        parser.translate("rich countries", REGISTRY)
