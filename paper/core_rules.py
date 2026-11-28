"""Post-hoc core-rules projection (t15).

Keeps only the *break* predictions of the faultline arm. Breaks come only from the
core rules (load error, explicit reference, type, union type conflict, failure
propagation, chart break), so the projection scores a rule base without the
column-set, silent, null-fill, row-key, star, union and pivot reasoning.
It re-scores existing run records; no warehouse is built and no model is called.

Usage: python -m paper.core_rules [runs_dir] [out_csv]
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

from . import stats as ST

DEV_KINDS = ("tlc", "cms")


def _jsonl(p: Path):
    with open(p) as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def _nb(func: dict, uni: list[str]) -> set:
    return {el for el in uni if func.get(el, "benign") != "benign"}


def main(runs: Path, out: Path) -> dict:
    oracle = {r["event_id"]: r for r in _jsonl(runs / "oracle.jsonl") if r["status"] == "ok"}
    static = {r["event_id"]: r for r in _jsonl(runs / "static.jsonl")}
    rows = []
    for eid in sorted(oracle):
        o, s = oracle[eid], static[eid]["arms"]
        uni = o["universe"]
        gold = _nb(o["functional"], uni)
        fl = s["faultline"]["functional"]
        core = {el: v for el, v in fl.items() if v == "break"}
        rows.append({"role": "dev" if o["wh_kind"] in DEV_KINDS else "heldout", "warehouse": o["warehouse"],
                     "impacted": bool(gold),
                     "faultline": ST.f1(_nb(fl, uni), gold), "core_rules": ST.f1(_nb(core, uni), gold),
                     "col_lineage": ST.f1(_nb(s["col_lineage"]["functional"], uni), gold)})
    res, table = {}, []
    for split, rs in (("heldout", [r for r in rows if r["role"] == "heldout"]), ("all", rows),
                      ("heldout_impacted", [r for r in rows if r["role"] == "heldout" and r["impacted"]])):
        for a in ("faultline", "core_rules", "col_lineage"):
            v = [r[a] for r in rs]
            lo, hi = ST.bootstrap_ci(v)
            table.append([split, a, len(v), ST.mean(v), lo, hi])
            res[f"{split}:{a}"] = round(ST.mean(v), 4)
        for x, y in (("core_rules", "col_lineage"), ("faultline", "core_rules")):
            d = [r[x] - r[y] for r in rs]
            lo, hi = ST.bootstrap_ci(d)
            table.append([split, f"{x}-{y}", len(d), ST.mean(d), lo, hi])
            res[f"{split}:{x}-{y}"] = [round(ST.mean(d), 4), round(lo, 4), round(hi, 4)]
    held = [r for r in rows if r["role"] == "heldout"]
    for w in sorted({r["warehouse"] for r in held}):
        rs = [r for r in held if r["warehouse"] == w]
        for a in ("faultline", "core_rules", "col_lineage"):
            table.append([f"warehouse:{w}", a, len(rs), ST.mean([r[a] for r in rs]), "", ""])
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["split", "arm", "n_events", "macro_f1", "ci_lo", "ci_hi"])
        for r in table:
            w.writerow([ST.fmt(v) if isinstance(v, float) else v for v in r])
    return res


if __name__ == "__main__":
    runs = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("runs/full")
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("results/t15_core_rules.csv")
    print(json.dumps(main(runs, out), indent=1))
