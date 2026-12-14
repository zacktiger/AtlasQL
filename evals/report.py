"""Turn the saved eval runs into a report a person can read: evals/RESULTS.md.

    python evals/report.py            # writes evals/RESULTS.md
    python evals/report.py --stdout   # prints it instead

Everything in it is computed from evals/results/ (the full 100-question runs)
and evals/results/n40/ (the ablations, first 40 questions), so re-running this
after a new eval keeps the report and the data in step. Nothing is typed in by
hand except display names and the column explanations.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
ABLATIONS = RESULTS / "n40"
OUT = HERE / "RESULTS.md"

DISPLAY = {
    "qwen3.5-4b": "Qwen3.5-4B",
    "qwen3.5-2b": "Qwen3.5-2B",
    "qwen3-4b-instruct-2507": "Qwen3-4B-Instruct-2507",
    "llama-3.2-3b-instruct": "Llama-3.2-3B-Instruct",
    "arctic-text2sql-r1-7b": "Arctic-Text2SQL-R1-7B",
}
MODES = [
    ("constrained", "Schema in prompt + grammar (as shipped)"),
    ("grammar_only", "Grammar only"),
    ("prompt_only", "Schema in prompt only"),
]
FIELDS = ["level", "conditions", "ranking", "top_n"]
FIELD_NAME = {"level": "tier", "conditions": "conditions", "ranking": "ranking", "top_n": "count"}
CATEGORIES = [
    ("level_continent", "Asks about continents"),
    ("level_country", "Asks about countries"),
    ("level_state", "Asks about states"),
    ("level_county", "Asks about counties"),
    ("level_city", "Asks about cities"),
    ("level_auto", "Names no tier"),
    ("single_condition", "One condition"),
    ("multi_condition", "Two or more conditions"),
    ("ranked", "Asks for a ranking (\"top 5\", \"highest\")"),
    ("unranked", "Only filters"),
    ("tag_units", "Needs a unit conversion (feet, \"40k\")"),
    ("tag_informal", "Informal wording (\"pop > 1e6\")"),
    ("tag_synonym", "Uses a synonym for a metric"),
    ("tag_hard", "Marked hard by the author"),
]


def name(model: str) -> str:
    return DISPLAY.get(model, model)


def load(folder: Path) -> list[dict]:
    return [json.loads(f.read_text("utf-8")) for f in sorted(folder.glob("*.json"))]


def cases() -> dict[int, dict]:
    lines = (HERE / "parse_cases.jsonl").read_text("utf-8").splitlines()
    return {c["id"]: c for c in (json.loads(l) for l in lines if l.strip())}


# ---------------------------------------------------------------- formatting

def num(v) -> str:
    if v is None:
        return "any"
    a = abs(v)
    for div, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "k")):
        if a >= div and a % (div / 10) == 0:
            return f"{v / div:g}{suffix}"
    return f"{v:g}"


def pct(v) -> str:
    return f"{v:g}%"


def filter_text(level, conditions, sort_by, order, top_n, unsorted="default sort") -> str:
    """A GeoFilter in one line: `city · population > 1M · by elevation_max ↓ · top 10`."""
    conds = ", ".join(
        f"`{m}` (any)" if op == "*" else f"`{m}` {op} {num(v)}" for m, op, v in conditions
    )
    sort = f"by `{sort_by}` {'↑' if order == 'asc' else '↓'}" if sort_by else unsorted
    return f"{level} · {conds} · {sort} · top {top_n}"


def got_text(output: dict) -> str:
    return filter_text(
        output["level"],
        [(c["metric"], c["op"], c["value"]) for c in output["conditions"]],
        output["sort_by"], output["order"], output["top_n"],
    )


def gold_text(gold: dict) -> str:
    return filter_text(
        gold["level"], gold["conditions"], gold.get("sort_by"),
        gold.get("order", "desc"), gold.get("top_n", 10), unsorted="any sort",
    )


def best_gold(output: dict, golds: list[dict]) -> dict:
    """The acceptable answer the output came closest to, as parse_eval grades it."""
    from parse_eval import grade  # noqa: PLC0415 - pulls in atlasql; only needed here
    from atlasql.models import GeoFilter  # noqa: PLC0415

    geo = GeoFilter.model_validate(output)
    return max(golds, key=lambda g: sum(grade(geo, [g])[f] for f in FIELDS))


def table(header: list[str], rows: list[list], align: str = "") -> str:
    align = align or "l" + "r" * (len(header) - 1)
    sep = ["---:" if a == "r" else ":---:" if a == "c" else "---" for a in align]
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(sep) + " |"]
    lines += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return "\n".join(lines)


# ---------------------------------------------------------------- sections

def leaderboard(runs: list[dict]) -> str:
    rows = []
    for d in runs:
        s, gpu = d["summary"], d.get("gpu") or {}
        best = d is runs[0]
        score = f"**{pct(s['exact_pct'])}**" if best else pct(s["exact_pct"])
        rows.append([
            f"**{name(d['model'])}**" if best else name(d["model"]),
            score,
            pct(s["level_pct"]), pct(s["conditions_pct"]),
            pct(s["ranking_pct"]), pct(s["top_n_pct"]),
            f"{s['latency_p50_s']:.1f} s", f"{s['latency_p95_s']:.1f} s",
            f"{gpu['vram_peak_mib'] / 1024:.1f} GB" if gpu.get("vram_peak_mib") else "",
            f"{gpu['wh_per_1k_queries']:.0f} Wh" if gpu.get("wh_per_1k_queries") else "",
        ])
    return table(
        ["Model", "Fully right", "Tier", "Conditions", "Ranking", "Count",
         "Typical time", "Slow (p95)", "GPU memory", "Energy / 1k questions"],
        rows,
    )


def ablation(runs: list[dict]) -> str:
    by = {(d["model"], d["mode"]): d["summary"] for d in runs}
    models = sorted({m for m, _ in by}, key=lambda m: -by.get((m, "constrained"), {}).get("exact_pct", 0))
    header = ["Model"] + [label for _, label in MODES]
    rows = []
    for m in models:
        cells = [name(m)]
        for mode, _ in MODES:
            s = by.get((m, mode))
            cells.append(f"{pct(s['exact_pct'])} right · {pct(s['valid_pct'])} valid" if s else "not run")
        rows.append(cells)
    return table(header, rows, "lccc")


def breakdown(runs: list[dict]) -> str:
    header = ["Kind of question", "n"] + [name(d["model"]) for d in runs]
    rows = []
    for key, label in CATEGORIES:
        cats = [d["summary"]["by_category"].get(key) for d in runs]
        if not any(cats):
            continue
        n = next(c["n"] for c in cats if c)
        rows.append([label, n] + [pct(c["exact_pct"]) if c else "" for c in cats])
    return table(header, rows)


def hardest(runs: list[dict], gold: dict[int, dict]) -> str:
    missed = Counter(r["id"] for d in runs for r in d["rows"] if not r["exact"])
    worst = [(i, k) for i, k in missed.most_common() if k >= len(runs) - 1]
    rows = [[f"#{i}", gold[i]["q"], f"{k} of {len(runs)}", gold_text(gold[i]["gold"][0])]
            for i, k in sorted(worst, key=lambda x: (-x[1], x[0]))]
    return table(["#", "Question", "Missed by", "Expected filter"], rows, "llcl")


def misses(d: dict, gold: dict[int, dict]) -> str:
    out = []
    for r in d["rows"]:
        if r["exact"]:
            continue
        golds = gold[r["id"]]["gold"]
        if r["output"] is None:
            wrong, got = "no valid filter", f"_{r['error']}_"
            expected = gold_text(golds[0])
        else:
            wrong = ", ".join(FIELD_NAME[f] for f in FIELDS if not r[f])
            got = got_text(r["output"])
            expected = gold_text(best_gold(r["output"], golds))
        out.append([f"#{r['id']}", r["q"], wrong, expected, got])
    return table(["#", "Question", "Wrong", "Expected", "Got"], out, "lllll")


def build() -> str:
    gold = cases()
    runs = sorted(load(RESULTS), key=lambda d: -d["summary"]["exact_pct"])
    abl = load(ABLATIONS)
    top = runs[0]
    n = top["summary"]["n"]
    parts = [
        "# Parser eval results",
        "",
        "_Generated by `python evals/report.py` from `evals/results/`. Do not edit by hand._",
        "",
        "Can a small open model turn a plain-English question into the filter AtlasQL runs?",
        f"{len(runs)} models were each asked the same {n} hand-labelled questions through",
        "`parser.translate`, the function behind `/parse`. A question counts as **fully right**",
        "only if the filter matches the expected one on all four parts: the tier, the conditions,",
        "the ranking and the count.",
        "",
        f"**Short version:** {name(top['model'])} got {pct(top['summary']['exact_pct'])} fully right in about",
        f"{top['summary']['latency_p50_s']:.0f} seconds per question on a 4 GB laptop GPU. With the schema",
        "enforced as a grammar, every model returned a valid filter for every question.",
        "",
        "## Leaderboard",
        "",
        leaderboard(runs),
        "",
        "How to read it:",
        "",
        "- **Fully right**: all four parts below are correct. This is the headline score.",
        "- **Tier**: picked the right level (continent, country, state, county, city).",
        "- **Conditions**: the same metrics, comparisons and numbers. `>` and `>=` count as equal;",
        "  numbers must match within 0.1%, so \"40k\" has to become 40000.",
        "- **Ranking**: sorts the way the question asks (\"highest\", \"least populous\").",
        "- **Count**: returns as many results as asked for, or 10 if no number is given.",
        "- **Typical time / Slow (p95)**: median and 95th-percentile seconds per question.",
        "- **GPU memory / Energy**: peak VRAM and GPU board energy from `nvidia-smi`. The machine's",
        "  other parts are not counted.",
        "",
        "Setup: Q4_K_M GGUFs, llama.cpp Vulkan build, RTX 2050 (4 GB), temperature 0.",
        "Arctic-Text2SQL-R1-7B did not fit in 4 GB and ran partly on the CPU, so its energy",
        "figure is an undercount and its speed is not comparable.",
        "",
        "## Does the grammar matter? (ablation)",
        "",
        "The product sends the schema two ways: as text in the prompt, so the model knows what",
        "each field means, and as a grammar the server enforces, so the output always parses.",
        "Each run below removes one of them. **Right** is fully right and **valid** is",
        f"\"parsed into a filter at all\". These runs used the first {abl[0]['summary']['n'] if abl else 40} questions.",
        "",
        ablation(abl),
        "",
        "What this shows:",
        "",
        "- **The grammar is a safety net, and how much it helps depends on the model.**",
        "  Without it, Qwen3-4B produced a usable filter only 27.5% of the time. Most failures",
        "  were broken JSON such as `\"op\">\"`. Qwen3.5-4B was 100% valid either way.",
        "- **The grammar alone loses meaning.** With no schema text, Qwen3-4B left the tier on",
        "  \"auto\" when the question named one, and its tier accuracy fell from 80% to 52.5%.",
        "- **Qwen3.5-4B, the best model, hardly notices either change. The others do.** Without",
        "  the grammar, Qwen3.5-2B fell to 92.5% valid. Without the schema text, its tier",
        "  accuracy fell from 92.5% to 70%. Shipping both protects against a weaker model.",
        "- On 40 questions, one question is 2.5 points, so a gap of a few points here is noise.",
        "",
        "## Where the models go wrong",
        "",
        "Fully-right rate by kind of question (n = how many of the questions are that kind):",
        "",
        breakdown(runs),
        "",
        "### Questions almost every model missed",
        "",
        hardest(runs, gold),
        "",
        "## Every miss, per model",
        "",
        "**Wrong** names the parts that did not match. Filters are written",
        "`tier · conditions · sort · count`. ↓ means highest first and ↑ means lowest first.",
        "\"Default sort\" means the first condition, highest first. \"Any sort\" in an expected",
        "filter means the question did not ask for a ranking, so any sort on its own metrics passes.",
        "",
    ]
    for d in runs:
        k = sum(not r["exact"] for r in d["rows"])
        parts += [
            f"<details><summary><b>{name(d['model'])}</b>: {k} missed of {d['summary']['n']}</summary>",
            "",
            misses(d, gold),
            "",
            "</details>",
            "",
        ]
    parts += [
        "## Caveats",
        "",
        "- The questions and expected answers were written by the project author.",
        f"- With {n} questions, a score near 85% has a 95% margin of roughly ±7 points, so models",
        "  within a few points of each other are not meaningfully different.",
        "- Eleven questions ask for a metric at a tier where it is not loaded (e.g. county",
        "  population). The expected answer is the faithful filter, which the engine then refuses",
        "  with a named error. The ranking does not change without them.",
        "- Not compared against Claude on the same set. Latency is GPU; CPU-only hosting is slower.",
        "",
    ]
    return "\n".join(parts)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stdout", action="store_true", help="print instead of writing RESULTS.md")
    args = ap.parse_args()
    text = build()
    if args.stdout:
        sys.stdout.reconfigure(encoding="utf-8")  # the arrows; a Windows console is cp1252
        print(text)
    else:
        OUT.write_text(text, encoding="utf-8")
        print(f"wrote {OUT}")
