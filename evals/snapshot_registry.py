"""Write evals/metric_registry.json: the metric registry, without a database.

The parser eval needs the registry the live `/parse` builds its prompt and
schema from. Loading the real database takes gigabytes of ETL, so this reads
the same constants the ETL jobs pass to `db.register_metric` straight out of
their source, by evaluating the module-level assignments with `ast` — the
geospatial stack those modules import is never loaded.

The output is what `query.registered_metrics` returns after a full import.
Re-run it whenever an ETL job's label, unit or description changes.

    python evals/snapshot_registry.py
"""

from __future__ import annotations

import ast
import json
import sys
import types
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
ETL = ROOT / "atlasql" / "etl"
OUT = Path(__file__).resolve().parent / "metric_registry.json"


class Indicator(NamedTuple):  # mirrors atlasql.etl.world_bank.Indicator
    code: str
    label: str
    unit: str
    description: str


def constants(module: str, names: set[str], extra: dict | None = None) -> dict:
    """Evaluate the module-level assignments named, in source order."""
    tree = ast.parse((ETL / f"{module}.py").read_text(encoding="utf-8"))
    ns: dict = {"Indicator": Indicator, **(extra or {})}
    for node in tree.body:
        target = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target = node.target
        if target is not None:
            if isinstance(target, ast.Name) and target.id in names:
                ns[target.id] = eval(compile(ast.Expression(node.value), module, "eval"), ns)
        elif isinstance(node, ast.FunctionDef) and node.name in names:
            exec(compile(ast.Module([node], []), module, "exec"), ns)
    return ns


def build() -> dict[str, dict]:
    registry: dict[str, dict] = {}

    def add(name, label, unit, description, source):
        registry[name] = {
            "metric_name": name,
            "label": label,
            "unit": unit,
            "description": description,
            "source": source,
        }

    wb = constants("world_bank", {"INDICATORS"})
    for name, ind in wb["INDICATORS"].items():
        add(name, ind.label, ind.unit, ind.description, "World Bank")

    population_floor = constants("geonames", {"POPULATION_FLOOR"})["POPULATION_FLOOR"]
    # geonames registers `population` too, over the World Bank entry; its text
    # is what the live registry ends up holding once the city import has run.
    gn = ast.parse((ETL / "geonames.py").read_text(encoding="utf-8"))
    for node in ast.walk(gn):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "register_metric"
        ):
            kw = {k.arg: k.value for k in node.keywords}
            add(
                "population",
                ast.literal_eval(kw["label"]),
                ast.literal_eval(kw["unit"]),
                ast.literal_eval(kw["description"]),
                ast.literal_eval(kw["source"]),
            )

    gg = constants(
        "gridded_gdp", {"METRIC", "TOTAL_METRIC", "DESCRIPTION", "TOTAL_DESCRIPTION", "SOURCE"}
    )
    add(gg["METRIC"], "GDP per capita (PPP)", "2021 int$", gg["DESCRIPTION"], gg["SOURCE"])
    add(gg["TOTAL_METRIC"], "GDP (PPP)", "2021 int$", gg["TOTAL_DESCRIPTION"], gg["SOURCE"])

    el = constants("elevation", {"METRICS"})
    for name, (label, description) in el["METRICS"].items():
        add(
            name,
            label,
            "m",
            f"{description} GMTED2010 30 arc-second DEM, zonal statistics.",
            "USGS/NGA GMTED2010",
        )

    co = constants("coastline", {"METRIC", "SCALE", "DESCRIPTION", "SOURCE"})
    add(co["METRIC"], "Coastline length", "km", co["DESCRIPTION"], co["SOURCE"])

    # Rivers register inside a function with f-strings over MAJOR_ORDER.
    rv_src = (ETL / "rivers.py").read_text(encoding="utf-8")
    rv_ns = constants("rivers", {"MAJOR_ORDER"})
    for node in ast.walk(ast.parse(rv_src)):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "register_metric":
            kw = {k.arg: k.value for k in node.keywords}
            ev = lambda n: eval(compile(ast.Expression(n), "rivers", "eval"), rv_ns)  # noqa: E731
            add(ev(kw["metric_name"]), ev(kw["label"]), ev(kw["unit"]), ev(kw["description"]), ev(kw["source"]))

    # Subregion counts: one per populated level below continent.
    sys.modules["atlasql.etl.geonames"] = types.SimpleNamespace(POPULATION_FLOOR=population_floor)
    try:
        sr = constants("subregions", {"metric_name", "_describe"})
        for child in ("country", "state", "county", "city"):
            label, unit, description, source = sr["_describe"](child)
            add(sr["metric_name"](child), label, unit, description, source)
    finally:
        del sys.modules["atlasql.etl.geonames"]

    return dict(sorted(registry.items()))


if __name__ == "__main__":
    registry = build()
    OUT.write_text(json.dumps(registry, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(registry)} metrics to {OUT.relative_to(ROOT)}")
    for name, info in registry.items():
        print(f"  {name:24} {info['unit'] or '':12} {info['label']}")
