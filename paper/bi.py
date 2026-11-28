"""BI layer: dashboards generated for every warehouse by one fixed rule (no hand-picked charts), stored as Superset
export definitions (dataset + chart params) and as Power BI visual definitions (parse-only), and executed by compiling
each chart to the SQL Superset issues for these chart types (table, aggregated metric, ratio metric, native filter,
pivot table).

Chart strata: table, aggregate, calculated, filter, pivot."""
from __future__ import annotations

import json

from . import spec as S

NUMERIC = ("bigint", "integer", "numeric", "double precision", "real", "smallint")


def _num(t: str) -> bool:
    return any(t.startswith(n) for n in NUMERIC)


def generate(schema: dict, most_frequent) -> list[dict]:
    """schema: rel -> [(col, type)] for relations in mart and bi; most_frequent(rel, col) -> value or None."""
    charts = []
    for rel in sorted(schema):
        if rel.split(".")[0] not in ("mart", "bi"):
            continue
        cols = schema[rel]
        nums = [c for c, t in cols if _num(t) and not c.endswith("_id")]
        texts = [c for c, t in cols if not _num(t)]
        base = f"{S.slug(rel.replace('.', '_'), 40)}"
        charts.append({"id": f"{base}__table", "stratum": "table", "rel": rel, "columns": [c for c, _ in cols][:5]})
        if nums:
            charts.append({"id": f"{base}__agg", "stratum": "aggregate", "rel": rel, "metric": f"sum({nums[0]})",
                           "metric_cols": [nums[0]], "groupby": texts[:1]})
        if len(nums) >= 2:
            charts.append({"id": f"{base}__calc", "stratum": "calculated", "rel": rel,
                           "metric": f"sum({nums[1]}) / nullif(sum({nums[0]}), 0)", "metric_cols": [nums[1], nums[0]],
                           "groupby": []})
        if texts:
            v = most_frequent(rel, texts[0])
            if v is not None:
                charts.append({"id": f"{base}__filter", "stratum": "filter", "rel": rel, "metric": "count(*)",
                               "metric_cols": [], "groupby": [], "filter": [texts[0], v]})
        if len(texts) >= 2 and nums:
            charts.append({"id": f"{base}__pivot", "stratum": "pivot", "rel": rel, "metric": f"sum({nums[0]})",
                           "metric_cols": [nums[0]], "groupby": texts[:2]})
    return charts


def compile_sql(ch: dict) -> str:
    rel = ch["rel"]
    if ch["stratum"] == "table":
        cols = ", ".join(f'"{c}"' for c in ch["columns"])
        return f"SELECT {cols} FROM {rel} ORDER BY {', '.join(str(i + 1) for i in range(len(ch['columns'])))} LIMIT 1000"
    where = ""
    if ch.get("filter"):
        c, v = ch["filter"]
        where = f" WHERE \"{c}\" = '" + str(v).replace("'", "''") + "'"
    gb = ", ".join(f'"{g}"' for g in ch.get("groupby") or [])
    sel = (gb + ", " if gb else "") + f"{ch['metric']} AS metric"
    sql = f"SELECT {sel} FROM {rel}{where}"
    if gb:
        sql += f" GROUP BY {gb} ORDER BY {gb}"
    return sql


def referenced_columns(ch: dict) -> list[str]:
    cols = list(ch.get("columns") or []) + list(ch.get("metric_cols") or []) + list(ch.get("groupby") or [])
    if ch.get("filter"):
        cols.append(ch["filter"][0])
    return sorted(set(cols))


def superset_export(charts: list[dict], wh: str) -> dict:
    """Superset-style export: datasets and charts (params as Superset stores them)."""
    datasets = sorted({c["rel"] for c in charts})
    out = {"datasets": [{"table_name": r.split(".")[1], "schema": r.split(".")[0], "database": wh} for r in datasets],
           "charts": []}
    for c in charts:
        viz = {"table": "table", "aggregate": "big_number_total" if not c.get("groupby") else "bar",
               "calculated": "big_number_total", "filter": "big_number_total", "pivot": "pivot_table_v2"}[c["stratum"]]
        params = {"viz_type": viz, "datasource": c["rel"]}
        if c.get("metric"):
            params["metrics"] = [{"expressionType": "SQL", "sqlExpression": c["metric"], "label": "metric"}]
        if c.get("groupby"):
            params["groupby"] = c["groupby"]
        if c.get("columns"):
            params["all_columns"] = c["columns"]
        if c.get("filter"):
            params["adhoc_filters"] = [{"expressionType": "SIMPLE", "subject": c["filter"][0], "operator": "==",
                                        "comparator": c["filter"][1], "clause": "WHERE"}]
        out["charts"].append({"slice_name": c["id"], "params": params})
    return out


def pbir_visuals(charts: list[dict]) -> dict:
    """Power BI report-definition (PBIR) visual.json bodies, one per chart (parse-only artefact)."""
    out = {}
    for c in charts:
        fields = [{"field": {"Column": {"Expression": {"SourceRef": {"Entity": c["rel"].split(".")[1]}},
                                        "Property": col}}} for col in referenced_columns(c)]
        out[c["id"]] = {"$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/"
                                   "visualContainer/1.0.0/schema.json",
                        "name": c["id"], "visual": {"visualType": "tableEx" if c["stratum"] == "table" else "card",
                                                    "query": {"queryState": {"Values": {"projections": fields}}}}}
    return out


def dumps(obj) -> str:
    return json.dumps(obj, indent=1, sort_keys=True) + "\n"
