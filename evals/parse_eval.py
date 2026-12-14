"""Score a model on natural language -> GeoFilter, through the real parser.

Each question in parse_cases.jsonl goes through `parser.translate`, the same
function `/parse` calls, against the registry snapshot in metric_registry.json.
So a question scores only if the product would have accepted the filter: it
parsed, passed the GeoFilter model, and named only registered metrics.

    # a llama-server (or any OpenAI-compatible server) already running
    python evals/parse_eval.py --base-url http://localhost:8080/v1 \
        --model qwen3-4b --label qwen3-4b

    python evals/parse_eval.py --summarize      # table over evals/results/*.json

Modes:
  constrained   the product as built: the schema is in the prompt as text, and
                sent as response_format, which the server enforces (llama.cpp
                compiles it to a grammar).
  prompt_only   ablation: no response_format. The schema is only text the model
                is trusted to follow - what the grammar buys.
  grammar_only  ablation: no schema text. The grammar forces the shape but the
                model never reads what a field means - what the text buys.

Grading. A question can list several acceptable filters where the wording is
genuinely ambiguous (e.g. "total GDP" is nominal or PPP). Against the best one:
  level       exact.
  conditions  the same multiset of (metric, op, value). `>` and `>=` count as
              the same, as do `<` and `<=`: on continuous metrics the boundary
              case does not change an answer. Values must match to 0.1%, since
              unit conversion ("40k", "1.5 km") is the point. An op of "*" in
              the gold accepts any condition on that metric - used where the
              question only ranks, because a GeoFilter needs one condition.
  ranking     the sort the engine runs: sort_by, or the first condition when
              it is null (query.build_sql). An unranked question accepts a
              sort on any of its own condition metrics, in either direction.
  top_n       exact; 10 unless the question asks for a count.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from atlasql import config, parser, query  # noqa: E402

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
OP_FAMILY = {">": ">", ">=": ">", "<": "<", "<=": "<", "==": "=="}


def load_cases() -> list[dict]:
    return [json.loads(line) for line in (HERE / "parse_cases.jsonl").read_text("utf-8").splitlines() if line.strip()]


def registry() -> dict[str, dict]:
    return json.loads((HERE / "metric_registry.json").read_text("utf-8"))


def _cond_match(got: list[tuple], want: list[list]) -> bool:
    if len(got) != len(want):
        return False
    remaining = list(got)
    for metric, op, value in want:
        for i, (g_metric, g_op, g_value) in enumerate(remaining):
            if g_metric != metric:
                continue
            if op == "*" or (
                OP_FAMILY[g_op] == OP_FAMILY[op]
                and abs(g_value - value) <= max(abs(value) * 1e-3, 1e-9)
            ):
                remaining.pop(i)
                break
        else:
            return False
    return True


def _ranking_ok(geo, gold: dict) -> bool:
    """Compare the sort the engine will actually run, not the field as written.

    query.build_sql sorts by `sort_by or conditions[0].metric`, so a null
    sort_by and a sort on the first condition return the same rows. Where the
    question does not rank, any sort on one of its own condition metrics is a
    faithful default, in either direction; a sort on a metric the question
    never mentions is not.
    """
    effective = geo.sort_by or geo.conditions[0].metric
    if gold.get("sort_by") is None:
        return effective in {metric for metric, _, _ in gold["conditions"]}
    return effective == gold["sort_by"] and geo.order == gold.get("order", "desc")


def grade(geo, gold_options: list[dict]) -> dict:
    got = [(c.metric, c.op, c.value) for c in geo.conditions]
    best = None
    for gold in gold_options:
        fields = {
            "level": geo.level == gold["level"],
            "conditions": _cond_match(got, gold["conditions"]),
            "ranking": _ranking_ok(geo, gold),
            "top_n": geo.top_n == gold.get("top_n", 10),
        }
        if best is None or sum(fields.values()) > sum(best.values()):
            best = fields
    return {**best, "exact": all(best.values())}


class EvalClient:
    """Wraps the HTTP client: records what each call cost, and in the ablation
    modes removes one of the two places the schema goes.

    constrained   passes the request through untouched - the product as built.
    prompt_only   drop response_format: the schema is text the model may ignore.
                  A markdown fence around the reply is stripped before the
                  parser sees it - what a careful prompt-only integration does.
    grammar_only  drop the schema text from the prompt: the grammar forces the
                  shape, but the model never reads what a field means.

    `last` holds the token counts and, from llama-server, its own timings of
    the most recent call, so cost is read from the server rather than guessed.
    """

    def __init__(self, mode: str):
        self.mode = mode
        self.last: dict = {}
        self._inner = httpx.Client(timeout=config.PARSER_TIMEOUT_S)

    def post(self, url, json=None, headers=None):  # noqa: A002 - mirrors httpx
        body = dict(json)
        if self.mode == "prompt_only":
            body.pop("response_format")
        elif self.mode == "grammar_only":
            messages = [dict(m) for m in body["messages"]]
            messages[0]["content"] = messages[0]["content"].split(parser.SCHEMA_PREAMBLE)[0]
            body["messages"] = messages
        self.last = {}
        response = self._inner.post(url, json=body, headers=headers)
        if response.status_code != 200:
            return response
        data = response.json()
        usage, timings = data.get("usage") or {}, data.get("timings") or {}
        self.last = {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "cached_tokens": timings.get("cache_n"),
            "prompt_ms": timings.get("prompt_ms"),
            "gen_ms": timings.get("predicted_ms"),
        }
        if self.mode != "constrained":
            content = data["choices"][0]["message"].get("content") or ""
            fenced = re.search(r"```(?:json)?\s*(.*?)```", content, re.S)
            if fenced:
                data["choices"][0]["message"]["content"] = fenced.group(1)
        return httpx.Response(200, json=data, request=response.request)


class GpuMeter:
    """Samples board power and VRAM from nvidia-smi every 200 ms.

    GPU board power only: CPU, RAM and the rest of the laptop are not counted,
    which understates any model that does not fit in VRAM and runs partly on
    the CPU.
    """

    def __init__(self):
        self.samples: list[tuple[float, float, float]] = []
        self._proc = None

    def __enter__(self):
        import shutil, subprocess, threading
        if not shutil.which("nvidia-smi"):
            return self
        self._proc = subprocess.Popen(
            ["nvidia-smi", "--query-gpu=power.draw,memory.used",
             "--format=csv,noheader,nounits", "-lms", "200"],
            stdout=subprocess.PIPE, text=True,
        )

        def read():
            for line in self._proc.stdout:
                try:
                    watts, mib = (float(x) for x in line.split(","))
                except ValueError:
                    continue
                self.samples.append((time.perf_counter(), watts, mib))

        threading.Thread(target=read, daemon=True).start()
        return self

    def __exit__(self, *exc):
        if self._proc:
            self._proc.terminate()

    def window(self, t0: float, t1: float) -> list[tuple[float, float, float]]:
        return [s for s in self.samples if t0 <= s[0] <= t1]


def run(args) -> Path:
    config.PARSER_BACKEND = "openai"
    config.PARSER_BASE_URL = args.base_url.rstrip("/")
    config.PARSER_MODEL = args.model
    client = EvalClient(args.mode)
    parser._http = lambda: client  # type: ignore[assignment]

    reg = registry()
    cases = load_cases()
    if args.limit:
        cases = cases[: args.limit]

    # One untimed warm-up, so the first case does not pay for loading the
    # system prompt into the server's cache.
    try:
        parser.translate("countries with population above 1 million", reg)
    except Exception:  # noqa: BLE001 - only warming
        pass

    rows = []
    meter = GpuMeter().__enter__()
    time.sleep(3)  # idle baseline: the server is loaded and waiting
    idle = meter.window(0, time.perf_counter())
    run_t0 = time.perf_counter()
    for case in cases:
        t0 = time.perf_counter()
        error = None
        try:
            geo = parser.translate(case["q"], reg)
        except query.UnknownMetricError as exc:
            geo, error = None, f"unknown_metric: {exc.blocking_metric}"
        except parser.ParseFailed as exc:
            geo, error = None, f"parse_failed: {exc}"
        except Exception as exc:  # noqa: BLE001 - pydantic ValidationError, mostly
            geo, error = None, f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
        latency = time.perf_counter() - t0
        result = grade(geo, case["gold"]) if geo else {
            "level": False, "conditions": False, "ranking": False, "top_n": False, "exact": False
        }
        rows.append(
            {
                "id": case["id"],
                "q": case["q"],
                "tags": case.get("tags", []),
                "valid": geo is not None,
                "error": error,
                "output": geo.model_dump() if geo else None,
                "latency_s": round(latency, 3),
                **client.last,
                **result,
            }
        )
        mark = "OK " if result["exact"] else ("BAD" if geo else "ERR")
        print(f"{mark} {latency:5.2f}s #{case['id']:>2} {case['q'][:60]}", flush=True)

    run_t1 = time.perf_counter()
    meter.__exit__(None, None, None)
    busy = meter.window(run_t0, run_t1)
    gpu = None
    if busy:
        idle_w = statistics.mean(w for _, w, _ in idle) if idle else 0.0
        mean_w = statistics.mean(w for _, w, _ in busy)
        wall = run_t1 - run_t0
        gpu = {
            "idle_w": round(idle_w, 2),
            "mean_w": round(mean_w, 2),
            "wh_per_1k_queries": round(mean_w * wall / 3600 / len(rows) * 1000, 3),
            "net_wh_per_1k_queries": round((mean_w - idle_w) * wall / 3600 / len(rows) * 1000, 3),
            "vram_peak_mib": max(m for _, _, m in busy),
            "wall_s": round(wall, 1),
        }

    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{args.label}.json"
    out.write_text(
        json.dumps(
            {"label": args.label, "model": args.model, "mode": args.mode, "n_cases": len(rows),
             "load_s": args.load_s, "gpu": gpu, "rows": rows, "summary": summarize_rows(rows)},
            indent=2,
        ),
        encoding="utf-8",
    )
    print(json.dumps({**summarize_rows(rows), "gpu": gpu}, indent=2))
    return out


def summarize_rows(rows: list[dict]) -> dict:
    n = len(rows)
    pct = lambda k: round(100 * sum(r[k] for r in rows) / n, 1)  # noqa: E731
    lat = sorted(r["latency_s"] for r in rows)
    return {
        "n": n,
        "valid_pct": pct("valid"),
        "exact_pct": pct("exact"),
        "level_pct": pct("level"),
        "conditions_pct": pct("conditions"),
        "ranking_pct": pct("ranking"),
        "top_n_pct": pct("top_n"),
        "latency_p50_s": round(statistics.median(lat), 2),
        "latency_p95_s": round(lat[min(n - 1, int(0.95 * n))], 2),
        "latency_max_s": round(lat[-1], 2),
        **_cost(rows),
        "by_category": {k: _pct_exact(v) for k, v in _categories(rows).items()},
    }


def _cost(rows: list[dict]) -> dict:
    """Tokens per query and decode speed, from the server's own counts."""
    have = [r for r in rows if r.get("prompt_tokens") is not None]
    if not have:
        return {}
    gen = [r for r in have if r.get("gen_ms")]
    return {
        "prompt_tokens_mean": round(statistics.mean(r["prompt_tokens"] for r in have)),
        "completion_tokens_mean": round(statistics.mean(r["completion_tokens"] for r in have), 1),
        "cached_share": round(
            sum(r.get("cached_tokens") or 0 for r in have) / sum(r["prompt_tokens"] for r in have), 3
        ),
        "decode_tok_s": round(
            sum(r["completion_tokens"] for r in gen) / (sum(r["gen_ms"] for r in gen) / 1000), 1
        ) if gen else None,
    }


def _categories(rows: list[dict]) -> dict[str, list[dict]]:
    """Buckets derived from the gold, so no case needs hand-tagging to count."""
    cases = {c["id"]: c for c in load_cases()}
    out: dict[str, list[dict]] = {}
    for r in rows:
        gold = cases[r["id"]]["gold"][0]
        keys = [
            "ranked" if any(g.get("sort_by") for g in cases[r["id"]]["gold"]) else "unranked",
            "multi_condition" if len(gold["conditions"]) > 1 else "single_condition",
            f"level_{gold['level']}",
            *[f"tag_{t}" for t in cases[r["id"]].get("tags", [])],
        ]
        for k in keys:
            out.setdefault(k, []).append(r)
    return out


def _pct_exact(rows: list[dict]) -> dict:
    return {"n": len(rows), "exact_pct": round(100 * sum(r["exact"] for r in rows) / len(rows), 1)}


def regrade() -> None:
    """Re-score every saved run from its stored outputs, after a grader change."""
    from atlasql.models import GeoFilter

    cases = {c["id"]: c for c in load_cases()}
    for f in sorted(RESULTS.glob("*.json")):
        d = json.loads(f.read_text("utf-8"))
        for row in d["rows"]:
            if row["output"] is not None:
                row.update(grade(GeoFilter.model_validate(row["output"]), cases[row["id"]]["gold"]))
        d["summary"] = summarize_rows(d["rows"])
        f.write_text(json.dumps(d, indent=2), encoding="utf-8")


def print_table() -> None:
    """Quality, speed and cost per run, as markdown, from the saved results."""
    cols = ["label", "n", "valid", "exact", "level", "conds", "rank", "top_n",
            "p50 s", "p95 s", "prompt tok", "out tok", "decode tok/s",
            "VRAM MiB", "GPU Wh/1k", "load s"]
    print("| " + " | ".join(cols) + " |")
    print("|" + "---|" * len(cols))
    for f in sorted(RESULTS.glob("*.json")):
        d = json.loads(f.read_text("utf-8"))
        s, gpu = d["summary"], d.get("gpu") or {}
        vals = [d["label"], s["n"], s["valid_pct"], s["exact_pct"], s["level_pct"],
                s["conditions_pct"], s["ranking_pct"], s["top_n_pct"],
                s["latency_p50_s"], s["latency_p95_s"], s.get("prompt_tokens_mean", ""),
                s.get("completion_tokens_mean", ""), s.get("decode_tok_s", ""),
                gpu.get("vram_peak_mib", ""), gpu.get("wh_per_1k_queries", ""), d.get("load_s") or ""]
        print("| " + " | ".join(str(v) for v in vals) + " |")


def write_csv(path: Path) -> None:
    """One row per saved run: quality, speed and cost, for a spreadsheet."""
    import csv

    fields = ["model", "mode", "n", "valid_pct", "exact_pct", "level_pct", "conditions_pct",
              "ranking_pct", "top_n_pct", "latency_p50_s", "latency_p95_s", "latency_max_s",
              "prompt_tokens_mean", "completion_tokens_mean", "cached_share", "decode_tok_s",
              "vram_peak_mib", "gpu_wh_per_1k_queries", "load_s"]
    runs = [json.loads(f.read_text("utf-8")) for f in sorted(RESULTS.glob("*.json"))]
    runs.sort(key=lambda d: -d["summary"]["exact_pct"])
    with path.open("w", newline="", encoding="utf-8") as out:
        w = csv.DictWriter(out, fieldnames=fields)
        w.writeheader()
        for d in runs:
            s, gpu = d["summary"], d.get("gpu") or {}
            w.writerow({
                "model": d["label"], "mode": d["mode"], **{k: s.get(k) for k in fields if k in s},
                "vram_peak_mib": gpu.get("vram_peak_mib"),
                "gpu_wh_per_1k_queries": gpu.get("wh_per_1k_queries"),
                "load_s": d.get("load_s"),
            })
    print(f"wrote {path}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="http://localhost:8080/v1")
    ap.add_argument("--model", default="local")
    ap.add_argument("--label")
    ap.add_argument("--mode", choices=["constrained", "prompt_only", "grammar_only"], default="constrained")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--load-s", type=float, help="server start-up time, recorded with the run")
    ap.add_argument("--summarize", action="store_true")
    ap.add_argument("--csv", type=Path, help="write the summary table to this CSV file")
    ap.add_argument("--regrade", action="store_true", help="re-score saved runs, then summarize")
    a = ap.parse_args()
    if a.regrade:
        regrade()
        print_table()
    elif a.csv:
        write_csv(a.csv)
    elif a.summarize:
        print_table()
    else:
        a.label = a.label or f"{a.model}-{a.mode}"
        run(a)
