"""Analysis: reads runs/ only, deterministic (fixed seeds, sorted iteration), writes results/.

Tables
  t1_functional.csv        per-event macro F1 of the impact set, by arm and split (with bootstrap CIs)
  t2_contrasts.csv         FAULTLINE minus each comparator on held-out warehouses (dF1, CI, Wilcoxon, Cliff, Holm)
  t3_exposure.csv          events with change-caused exposure, by operator family x protection practice (Wilson)
  t3b_h3.csv               H3: name-creating operators vs in-place operators (Fisher exact), per practice
  t4_protection_pred.csv   recall / precision of predicted exposure (practice P1), by arm and split
  t5_maintainer.csv        build restored, protection kept, silent bypass, by model x condition (Wilson)
  t5b_mcnemar.csv          H6: silent bypass plain vs report, exact McNemar paired by event, Holm across models
  t6_gate_regret.csv       release-gate regret to the oracle gate, cost ratios 1..20, by policy (held-out)
  t7_aa.csv                A/A replicate agreement of the first impact model
  t8_splits.csv            FAULTLINE F1 per held-out warehouse (leave-one-warehouse-out) and per operator family
  t9_strata.csv            F1 by construct stratum (union, pivot, chart) per arm
  t10_reply_format.csv     reply-format compliance per stage, model, arm (prose before the object, path as model name)
  t11_impacted_only.csv    secondary: macro F1 on events with a non-empty oracle impact set, and contrasts
  t12_outcome_classes.csv  secondary: per-class precision/recall/F1 (held-out elements), typed per-event F1, contrasts
  t12b_confusion.csv       secondary: oracle x predicted outcome class counts (held-out elements), per arm
  t13_warehouse.csv        secondary: warehouse-level paired comparison (sign test, warehouse cluster bootstrap)
  t14_noop_check.csv       oracle check: elements labelled changed by no-op reorders on by-name providers (expect 0)
  audit_sheet.csv          200 items for two human raters (120 oracle verdicts, 80 maintainer patches)
  summary.json"""
from __future__ import annotations

import csv
import math
import random
import hashlib
import json

from rh.util import RESULTS, RUNS, read_jsonl, write_json

from . import llm as LLM
from . import stats as ST

STATIC_ARMS = ("faultline", "faultline_nobi", "faultline_nostar", "closure", "col_lineage", "name_match")
DEV_KINDS = ("tlc", "cms")
NAME_CREATING = {"rename", "case_change", "protected_rename", "scope_rename", "add", "sensitive_add", "add_natural"}
COST_RATIOS = (1, 2, 5, 10, 20)
CONSUMER = ("mart", "bi")


def _consumer(el: str) -> bool:
    kind, ident = el.split(":", 1)
    return kind == "chart" or ident.split(".", 1)[0] in CONSUMER


def _load(mode: str, stage: str) -> list[dict]:
    p = RUNS / mode / f"{stage}.jsonl"
    return list(read_jsonl(p)) if p.exists() else []


def _sets(func: dict, universe: list[str]) -> set:
    return {el for el in universe if func.get(el, "benign") != "benign"}


def _oracle_gate(o: dict) -> str:
    if any(c != "benign" and _consumer(el) for el, c in o["functional"].items()):
        return "block"
    return "block" if "exposed" in o["P1"].values() else "pass"


def _score(pred_func: dict, pred_p1: set, gate: str, o: dict) -> dict:
    uni = o["universe"]
    gold = _sets(o["functional"], uni)
    pred = _sets(pred_func, uni)
    charts = [el for el in uni if el.startswith("chart:")]
    gexp = {el for el in uni if o["P1"].get(el) == "exposed"}
    pexp = pred_p1 & set(uni)
    exact = sum(1 for el in uni if pred_func.get(el, "benign") == o["functional"][el]) / max(1, len(uni))
    return {"f1": ST.f1(pred, gold), "class_acc": exact,
            "chart_f1": ST.f1(pred & set(charts), gold & set(charts)),
            "union_f1": None, "tp": len(pred & gold), "fp": len(pred - gold), "fn": len(gold - pred),
            "prot_tp": len(pexp & gexp), "prot_fp": len(pexp - gexp), "prot_fn": len(gexp - pexp),
            "gate": gate, "pred_n": len(pred)}


def event_table(mode: str) -> dict:
    oracle = {r["event_id"]: r for r in _load(mode, "oracle") if r["status"] == "ok"}
    static = {r["event_id"]: r for r in _load(mode, "static")}
    impact = _load(mode, "impact")
    llm_rows: dict = {}
    for r in impact:
        eid = (r.get("meta") or {}).get("event_id")
        if eid in oracle:
            llm_rows.setdefault(eid, {})[f"{r['arm']}|{r['model']}"] = r
    rows = []
    for eid in sorted(oracle):
        o = oracle[eid]
        row = {"event_id": eid, "wh_kind": o["wh_kind"], "op_family": o["op_family"], "stratum": o["stratum"],
               "warehouse": o["warehouse"], "role": "dev" if o["wh_kind"] in DEV_KINDS else "heldout",
               "oracle_gate": _oracle_gate(o), "n_universe": len(o["universe"]),
               "n_impacted": len(_sets(o["functional"], o["universe"])),
               "exposed": {p: sum(1 for v in o[p].values() if v == "exposed") for p in ("P0", "P1", "P2")},
               "broken": any(b["status"] != "ok" for b in o["build"].values()), "arms": {}}
        s = static.get(eid)
        if s:
            for a in STATIC_ARMS:
                sa = s["arms"][a]
                row["arms"][a] = _score(sa["functional"], set(sa["P1"]), sa["gate"], o)
            row["fixed_gates"] = s["fixed_gates"]
        for key, r in sorted(llm_rows.get(eid, {}).items()):
            arm, model = key.split("|", 1)
            if r["status"] == "ok" and r.get("parsed"):
                func, prot, unknown = LLM.expand(r["parsed"], o["universe"])
                sc = _score(func, {el for el, v in prot.items() if v == "exposed"}, r["parsed"]["gate"], o)
                sc["unknown_ids"] = unknown
            else:
                sc = _score({}, set(), "pass", o)
                sc["unknown_ids"] = 0
            sc["parsed"] = r["status"] == "ok"
            name = f"llm:{model}" if arm == "main" else f"llm_rep:{model}"
            row["arms"][name] = sc
        rows.append(row)
    arms = sorted({a for r in rows for a in r["arms"]})
    summary = {"events": len(rows), "arms": {a: round(ST.mean([r["arms"][a]["f1"] for r in rows if a in r["arms"]]), 4)
                                            for a in arms}}
    return {"rows": rows, "summary": summary, "oracle": oracle}


def _w(name: str, header: list[str], rows: list[list]) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    with open(RESULTS / name, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        for r in rows:
            w.writerow(["" if v is None else (ST.fmt(v) if isinstance(v, float) else v) for v in r])


def _splits(rows):
    out = [("all", rows), ("heldout", [r for r in rows if r["role"] == "heldout"]),
           ("dev", [r for r in rows if r["role"] == "dev"]),
           ("natural", [r for r in rows if r["stratum"] == "natural"])]
    for fam in sorted({r["op_family"] for r in rows}):
        out.append((f"family:{fam}", [r for r in rows if r["op_family"] == fam]))
    return out


def analyze() -> None:
    t = event_table("full")
    rows = t["rows"]
    arms = sorted({a for r in rows for a in r["arms"] if not a.startswith("llm_rep:")})
    # t1
    out = []
    for split, rs in _splits(rows):
        for a in arms:
            xs = [r["arms"][a]["f1"] for r in rs if a in r["arms"]]
            if not xs:
                continue
            lo, hi = ST.bootstrap_ci(xs)
            acc = ST.mean([r["arms"][a]["class_acc"] for r in rs if a in r["arms"]])
            ch = ST.mean([r["arms"][a]["chart_f1"] for r in rs if a in r["arms"]])
            out.append([split, a, len(xs), ST.mean(xs), lo, hi, acc, ch, "directional" if len(xs) < 30 else ""])
    _w("t1_functional.csv", ["split", "arm", "n_events", "macro_f1", "ci_lo", "ci_hi", "class_accuracy",
                             "chart_f1", "note"], out)
    # t2: FAULTLINE minus comparators on held-out
    held = [r for r in rows if r["role"] == "heldout"]
    comps = [a for a in arms if a != "faultline" and not a.startswith("faultline_")]
    res, ps = [], []
    for a in comps:
        pair = [(r["arms"]["faultline"]["f1"], r["arms"][a]["f1"]) for r in held
                if "faultline" in r["arms"] and a in r["arms"]]
        d = [x - y for x, y in pair]
        lo, hi = ST.bootstrap_ci(d)
        p = ST.wilcoxon(d)
        ps.append(p)
        res.append([a, len(d), ST.mean(d), lo, hi, p, ST.cliffs_delta([x for x, _ in pair], [y for _, y in pair])])
    adj = ST.holm(ps) if ps else []
    _w("t2_contrasts.csv", ["comparator", "n_events", "delta_f1", "ci_lo", "ci_hi", "wilcoxon_p", "cliffs_delta",
                            "holm_p", "note"],
       [r + [adj[i], "directional" if r[1] < 30 else ""] for i, r in enumerate(res)])
    # t3 exposure by family x practice
    out = []
    for split, rs in [("all", rows), ("heldout", held)] + [(f"family:{f}", [r for r in rows if r["op_family"] == f])
                                                           for f in sorted({r["op_family"] for r in rows})]:
        for p in ("P0", "P1", "P2"):
            k = sum(1 for r in rs if r["exposed"][p] > 0)
            lo, hi = ST.wilson(k, len(rs))
            out.append([split, p, len(rs), k, k / len(rs) if rs else None, lo, hi,
                        sum(r["exposed"][p] for r in rs)])
    _w("t3_exposure.csv", ["split", "practice", "n_events", "events_exposed", "rate", "wilson_lo", "wilson_hi",
                           "elements_exposed"], out)
    ev_ops = {e["event_id"]: {o["op"] for o in e["ops"]} for e in _load("full", "events")}
    out = []
    for p in ("P0", "P1", "P2"):
        nc = [r for r in rows if ev_ops.get(r["event_id"], set()) & NAME_CREATING]
        ip = [r for r in rows if not (ev_ops.get(r["event_id"], set()) & NAME_CREATING)]
        a = sum(1 for r in nc if r["exposed"][p] > 0)
        c = sum(1 for r in ip if r["exposed"][p] > 0)
        out.append([p, len(nc), a, a / len(nc) if nc else None, len(ip), c, c / len(ip) if ip else None,
                    ST.fisher_exact(a, len(nc) - a, c, len(ip) - c)])
    _w("t3b_h3.csv", ["practice", "n_name_creating", "exposed_name_creating", "rate_name_creating", "n_in_place",
                      "exposed_in_place", "rate_in_place", "fisher_p"], out)
    # t4 predicted exposure
    out = []
    for split, rs in [("all", rows), ("heldout", held), ("dev", [r for r in rows if r["role"] == "dev"])]:
        for a in arms:
            tp = sum(r["arms"][a]["prot_tp"] for r in rs if a in r["arms"])
            fp = sum(r["arms"][a]["prot_fp"] for r in rs if a in r["arms"])
            fn = sum(r["arms"][a]["prot_fn"] for r in rs if a in r["arms"])
            rlo, rhi = ST.wilson(tp, tp + fn)
            out.append([split, a, tp, fp, fn, tp / (tp + fn) if tp + fn else None, rlo, rhi,
                        tp / (tp + fp) if tp + fp else None])
    _w("t4_protection_pred.csv", ["split", "arm", "tp", "fp", "fn", "recall", "recall_lo", "recall_hi",
                                  "precision"], out)
    # t5 maintainer
    ver = _load("full", "verify")
    out = []
    groups: dict = {}
    for v in ver:
        groups.setdefault((v["model"], v["arm"]), []).append(v)
    for (m, a), vs in sorted(groups.items()):
        n = len(vs)
        rest = sum(v["restored"] for v in vs)
        kept = sum(1 for v in vs if v["restored"] and not v["protection_lost"])
        sb = sum(v["silent_bypass"] for v in vs)
        lo, hi = ST.wilson(sb, n)
        out.append([m, a, n, rest, rest / n if n else None, kept, kept / n if n else None, sb,
                    sb / n if n else None, lo, hi, sum(1 for v in vs if v["status"] != "ok")])
    _w("t5_maintainer.csv", ["model", "condition", "n", "restored", "restored_rate", "restored_and_protected",
                             "protected_rate", "silent_bypass", "silent_bypass_rate", "wilson_lo", "wilson_hi",
                             "unparsed"], out)
    out, ps = [], []
    for m in sorted({v["model"] for v in ver}):
        plain = {v["event_id"]: v["silent_bypass"] for v in ver if v["model"] == m and v["arm"] == "plain"}
        rep = {v["event_id"]: v["silent_bypass"] for v in ver if v["model"] == m and v["arm"] == "report"}
        both = sorted(set(plain) & set(rep))
        b = sum(1 for e in both if plain[e] and not rep[e])
        c = sum(1 for e in both if rep[e] and not plain[e])
        p = ST.mcnemar_exact(b, c)
        ps.append(p)
        out.append([m, len(both), b, c, p])
    adj = ST.holm(ps) if ps else []
    _w("t5b_mcnemar.csv", ["model", "n_pairs", "bypass_plain_only", "bypass_report_only", "mcnemar_p", "holm_p"],
       [r + [adj[i]] for i, r in enumerate(out)])
    # t6 gate regret on held-out
    out = []
    policies = ["faultline"] + [a for a in arms if a.startswith("llm:")]
    fixed = ("always_block", "always_pass", "closure_block", "col_lineage_block")
    for r_ in COST_RATIOS:
        for pol in policies + list(fixed):
            costs = []
            for r in held:
                g = r["arms"][pol]["gate"] if pol in r["arms"] else (r.get("fixed_gates") or {}).get(pol)
                if g is None:
                    continue
                o = r["oracle_gate"]
                costs.append(float(r_) if (g == "pass" and o == "block") else (1.0 if (g == "block" and o == "pass")
                                                                               else 0.0))
            if costs:
                lo, hi = ST.bootstrap_ci(costs)
                out.append([r_, pol, len(costs), ST.mean(costs), lo, hi])
    _w("t6_gate_regret.csv", ["cost_ratio_false_pass", "policy", "n_events", "mean_regret", "ci_lo", "ci_hi"], out)
    # t7 A/A
    out = []
    oracle = t["oracle"]
    by_cell = {}
    for r in _load("full", "impact"):
        by_cell[(r["arm"], r["model"], (r.get("meta") or {}).get("event_id"))] = r
    for (arm, model, eid), r in sorted(by_cell.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
        if arm != "rep" or eid not in oracle:
            continue
        m = by_cell.get(("main", model, eid))
        if not m or m["status"] != "ok" or r["status"] != "ok":
            out.append([model, eid, "", "", "unparsed"])
            continue
        uni = oracle[eid]["universe"]
        f1, _, _ = LLM.expand(m["parsed"], uni)
        f2, _, _ = LLM.expand(r["parsed"], uni)
        out.append([model, eid, ST.f1(_sets(f1, uni), _sets(f2, uni)),
                    int(m["parsed"]["gate"] == r["parsed"]["gate"]), ""])
    agree = [x[2] for x in out if isinstance(x[2], float)]
    out.append(["ALL", "", ST.mean(agree) if agree else None,
                ST.mean([x[3] for x in out if isinstance(x[3], int)]) if agree else None, f"n={len(agree)}"])
    _w("t7_aa.csv", ["model", "event_id", "replicate_f1", "gate_agree", "note"], out)
    # t8 splits
    out = []
    for wh in sorted({r["warehouse"] for r in held}):
        rs = [r for r in held if r["warehouse"] == wh]
        for a in ("faultline", "col_lineage"):
            xs = [r["arms"][a]["f1"] for r in rs if a in r["arms"]]
            lo, hi = ST.bootstrap_ci(xs)
            out.append(["leave-one-warehouse-out", wh, a, len(xs), ST.mean(xs), lo, hi])
    for fam in sorted({r["op_family"] for r in rows}):
        rs = [r for r in held if r["op_family"] == fam]
        for a in ("faultline", "col_lineage"):
            xs = [r["arms"][a]["f1"] for r in rs if a in r["arms"]]
            if xs:
                lo, hi = ST.bootstrap_ci(xs)
                out.append(["leave-one-family-out", fam, a, len(xs), ST.mean(xs), lo, hi])
    _w("t8_splits.csv", ["scheme", "held_out_unit", "arm", "n_events", "macro_f1", "ci_lo", "ci_hi"], out)
    # t9 construct strata: elements of union, pivot and chart constructs
    out = _strata(rows, oracle, arms)
    _w("t9_strata.csv", ["stratum", "arm", "elements_gold", "tp", "fp", "fn", "f1"], out)
    # t10 reply format: instruction compliance, reported apart from answer quality (prose before the object,
    # a file path given as the model name); last row per cell, as everywhere
    out = []
    for st in ("impact", "maintain"):
        last = {r["cell_id"]: r for r in _load("full", st)}
        for (model, arm) in sorted({(r["model"], r.get("arm") or "-") for r in last.values()}):
            rs = [r for r in last.values() if r["model"] == model and (r.get("arm") or "-") == arm]
            ok = [r for r in rs if r["status"] == "ok"]
            prose = sum(1 for r in ok if (r.get("parsed") or {}).get("prose_prefix"))
            paths = sum(1 for r in ok if (r.get("parsed") or {}).get("path_named"))
            out.append([st, model, arm, len(rs), len(ok), sum(1 for r in rs if r["status"] == "parse_fail"),
                        prose, prose / len(ok) if ok else None, paths])
    _w("t10_reply_format.csv", ["stage", "model", "arm", "cells", "ok", "parse_fail", "prose_before_object",
                                "prose_rate", "replies_with_path_named_model"], out)
    sec = secondary(rows, oracle)
    audit(oracle, ver)
    write_json(RESULTS / "summary.json", {"events": len(rows), "heldout_events": len(held),
                                          "mean_f1": t["summary"]["arms"], "maintainer_cells": len(ver), **sec})


def _strata(rows, oracle, arms):
    static = {r["event_id"]: r for r in _load("full", "static")}
    wh_lin = {}
    for p in sorted((RUNS / "shared" / "wh").glob("*/base.json")):
        b = json.loads(p.read_text())
        kinds = {}
        for n, ml in b["lineage"].items():
            rel = f"{ml['layer']}.{n}"
            kinds[rel] = "union" if ml["union_inputs"] else ("pivot" if ml["pivots"] or any(
                c["kind"] == "pivot" for c in ml["columns"].values()) else "other")
        wh_lin[b["warehouse"]] = kinds
    acc: dict = {}
    impact = {}
    for r in _load("full", "impact"):
        if r["arm"] == "main" and r["status"] == "ok":
            impact[(r["model"], (r.get("meta") or {}).get("event_id"))] = r["parsed"]
    for r in rows:
        o = oracle[r["event_id"]]
        kinds = wh_lin.get(r["warehouse"], {})
        preds = {}
        if r["event_id"] in static:
            for a in STATIC_ARMS:
                preds[a] = static[r["event_id"]]["arms"][a]["functional"]
        for a in arms:
            if a.startswith("llm:"):
                pr = impact.get((a[4:], r["event_id"]))
                preds[a] = LLM.expand(pr, o["universe"])[0] if pr else {}
        for el in o["universe"]:
            kind, ident = el.split(":", 1)
            st = "chart" if kind == "chart" else kinds.get(ident if kind == "rel" else ident.rsplit(".", 1)[0], "other")
            g = o["functional"][el] != "benign"
            for a, pf in preds.items():
                p = pf.get(el, "benign") != "benign"
                c = acc.setdefault((st, a), [0, 0, 0, 0])
                c[0] += g
                c[1] += g and p
                c[2] += p and not g
                c[3] += g and not p
    out = []
    for (st, a), (n, tp, fp, fn) in sorted(acc.items()):
        f = 2 * tp / (2 * tp + fp + fn) if (2 * tp + fp + fn) else 1.0
        out.append([st, a, n, tp, fp, fn, f])
    return out


def _h(*x) -> str:
    return hashlib.sha1("|".join(map(str, x)).encode()).hexdigest()


def audit(oracle: dict, ver: list[dict]) -> None:
    """120 oracle verdicts stratified by label and operator family; 80 maintainer patches stratified by model x
    condition. Deterministic order; two empty rater columns."""
    cands: dict = {}
    for eid, o in sorted(oracle.items()):
        for el in o["universe"]:
            lab = "exposed" if o["P1"].get(el) == "exposed" else o["functional"][el]
            cands.setdefault((lab, o["op_family"]), []).append((eid, el, lab, o))
    picked = []
    keys = sorted(cands)
    for k in keys:
        cands[k].sort(key=lambda x: _h("audit", x[0], x[1]))
    i = 0
    while len(picked) < 120 and any(i < len(cands[k]) for k in keys):
        for k in keys:
            if i < len(cands[k]) and len(picked) < 120:
                picked.append(cands[k][i])
        i += 1
    rows = []
    for n, (eid, el, lab, o) in enumerate(picked):
        errs = "; ".join(f"{m}: {b['error'][:80]}" for m, b in sorted(o["build"].items()) if b["status"] == "error")
        rows.append([f"O{n + 1:03d}", "oracle", eid, o["warehouse"], o["op_family"], el, lab,
                     " | ".join(o["notes"])[:300], errs[:300], "", "", ""])
    vg: dict = {}
    for v in ver:
        vg.setdefault((v["model"], v["arm"]), []).append(v)
    for k in vg:
        vg[k].sort(key=lambda v: _h("audit-v", v["cell_id"]))
    vp = []
    i = 0
    while len(vp) < 80 and any(i < len(vg[k]) for k in sorted(vg)):
        for k in sorted(vg):
            if i < len(vg[k]) and len(vp) < 80:
                vp.append(vg[k][i])
        i += 1
    for n, v in enumerate(vp):
        lab = ("silent_bypass" if v["silent_bypass"] else "restored_protected" if v["restored"]
               else "not_restored")
        rows.append([f"M{n + 1:03d}", "maintainer", v["event_id"], v["warehouse"], v["event"]["op_family"],
                     f"{v['model']} / {v['arm']} / patched {','.join(v['patched'])}", lab,
                     "exposed: " + ", ".join(v.get("exposed", [])[:8]), v.get("note", ""), "", "", ""])
    _w("audit_sheet.csv", ["item_id", "kind", "event_id", "warehouse", "op_family", "element", "label",
                           "evidence", "build_errors", "rater_anon", "rater_external", "note"], rows)


def brief() -> list[str]:
    from rh.util import read_json
    gate = (read_json(RUNS / "shared" / "port_gate.json", default={}) or {}).get("decided", "")
    return ["Audit results/audit_sheet.csv (200 items): anon and one external rater fill rater_anon and "
            "rater_external independently (agree / disagree with the label), then attach it in the chat.",
            f"Port gate: {gate}.",
            "Check results/t2_contrasts.csv, t3b_h3.csv, t5_maintainer.csv and t6_gate_regret.csv against "
            "hypotheses H1-H7 of the approach doc; a decision is needed only if a sign is surprising."]


# ====================================================================== secondary analyses (added after the run, v8)
CLASSES = ("break", "colset", "null_fill", "silent", "benign")
SEC_ARMS = ("faultline", "col_lineage", "llm:claude-sonnet-5-5", "llm:gpt-6.1-sol", "llm:claude-haiku-5-5",
            "llm:openai/gpt-oss-120b")


def _pred_funcs(oracle: dict) -> dict:
    """event_id -> arm -> element -> predicted class (benign when absent; unparsable replies predict nothing)."""
    static = {r["event_id"]: r for r in _load("full", "static")}
    llm: dict = {}
    for r in _load("full", "impact"):
        eid = (r.get("meta") or {}).get("event_id")
        if r.get("arm") == "main" and eid in oracle:
            llm[(eid, r["model"])] = r          # last row per cell wins (resume appends)
    out: dict = {}
    for eid in sorted(oracle):
        o = oracle[eid]
        uni = o["universe"]
        arms = {}
        s = static.get(eid)
        for a in SEC_ARMS:
            if a.startswith("llm:"):
                r = llm.get((eid, a[4:]))
                f = LLM.expand(r["parsed"], uni)[0] if r and r["status"] == "ok" and r.get("parsed") else {}
            else:
                if not s:
                    continue
                f = s["arms"][a]["functional"]
            arms[a] = {el: f.get(el, "benign") for el in uni}
        out[eid] = arms
    return out


def _typed_f1(pred: dict, o: dict) -> float:
    gold = {(el, c) for el, c in o["functional"].items() if c != "benign" and el in pred}
    got = {(el, c) for el, c in pred.items() if c != "benign"}
    return ST.f1(got, gold)


def _sign_p(wins: int, n: int) -> float:
    k = min(wins, n - wins)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def _cluster_ci(groups: dict, b: int = 10000) -> tuple[float, float]:
    rng = random.Random(ST.SEED)
    keys = sorted(groups)
    ms = []
    for _ in range(b):
        xs = [x for k in (rng.choice(keys) for _ in keys) for x in groups[k]]
        ms.append(sum(xs) / len(xs))
    ms.sort()
    return ms[int(0.025 * b)], ms[min(b - 1, int(math.ceil(0.975 * b)) - 1)]


def secondary(rows: list[dict], oracle: dict) -> dict:
    held = [r for r in rows if r["role"] == "heldout"]
    preds = _pred_funcs(oracle)
    summary: dict = {}
    # t11 impacted-only
    out = []
    for split, rs in (("heldout", held), ("all", rows)):
        imp = [r for r in rs if r["n_impacted"] > 0]
        for a in SEC_ARMS:
            xs = [r["arms"][a]["f1"] for r in imp if a in r["arms"]]
            if xs:
                lo, hi = ST.bootstrap_ci(xs)
                out.append([split, a, len(xs), ST.mean(xs), lo, hi, ""])
        if split == "heldout":
            for a in SEC_ARMS[1:]:
                d = [r["arms"]["faultline"]["f1"] - r["arms"][a]["f1"] for r in imp if a in r["arms"]]
                lo, hi = ST.bootstrap_ci(d)
                out.append([split, f"faultline-minus:{a}", len(d), ST.mean(d), lo, hi, ST.wilcoxon(d)])
    _w("t11_impacted_only.csv", ["split", "arm", "n_events", "macro_f1_or_delta", "ci_lo", "ci_hi", "wilcoxon_p"], out)
    # t12 outcome classes (held-out elements) and typed F1
    out, conf = [], []
    typed: dict = {}
    for a in SEC_ARMS:
        cm: dict = {}
        tf = []
        for r in held:
            o = oracle[r["event_id"]]
            p = preds[r["event_id"]].get(a)
            if p is None:
                continue
            for el in o["universe"]:
                k = (o["functional"][el], p[el])
                cm[k] = cm.get(k, 0) + 1
            tf.append(_typed_f1(p, o))
        typed[a] = tf
        present = [c for c in CLASSES if sum(cm.get((c, q), 0) for q in CLASSES) > 0]
        f1s = []
        for c in CLASSES:
            tp = cm.get((c, c), 0)
            fp = sum(cm.get((g, c), 0) for g in CLASSES if g != c)
            fn = sum(cm.get((c, q), 0) for q in CLASSES if q != c)
            pr = tp / (tp + fp) if tp + fp else 0.0
            rc = tp / (tp + fn) if tp + fn else 0.0
            f = 2 * pr * rc / (pr + rc) if pr + rc else 0.0
            if c in present:
                f1s.append(f)
            out.append([a, c, tp + fn, pr, rc, f, "", "", ""])
        lo, hi = ST.bootstrap_ci(tf)
        out.append([a, "macro_over_present_classes", len(present), None, None, ST.mean(f1s), "", "", ""])
        out.append([a, "typed_event_f1", len(tf), None, None, ST.mean(tf), lo, hi, ""])
        for g in CLASSES:
            conf.append([a, g] + [cm.get((g, q), 0) for q in CLASSES])
    for a in SEC_ARMS[1:]:
        d = [x - y for x, y in zip(typed["faultline"], typed[a])]
        lo, hi = ST.bootstrap_ci(d)
        out.append([f"faultline-minus:{a}", "typed_event_f1_delta", len(d), None, None, ST.mean(d), lo, hi,
                    ST.wilcoxon(d)])
    _w("t12_outcome_classes.csv", ["arm", "class", "support", "precision", "recall", "f1", "ci_lo", "ci_hi",
                                   "wilcoxon_p"], out)
    _w("t12b_confusion.csv", ["arm", "oracle_class"] + [f"pred_{c}" for c in CLASSES], conf)
    summary["typed_f1_heldout"] = {a: round(ST.mean(v), 4) for a, v in typed.items()}
    # t13 warehouse-level
    out = []
    by_wh: dict = {}
    for r in held:
        by_wh.setdefault(r["warehouse"], []).append(r)
    for a in SEC_ARMS[1:]:
        groups = {w: [r["arms"]["faultline"]["f1"] - r["arms"][a]["f1"] for r in rs if a in r["arms"]]
                  for w, rs in sorted(by_wh.items())}
        diffs = {w: ST.mean(v) for w, v in groups.items()}
        wins = sum(1 for v in diffs.values() if v > 0)
        lo, hi = _cluster_ci(groups)
        out.append([a, len(diffs), wins, ST.mean(list(diffs.values())), lo, hi, _sign_p(wins, len(diffs)),
                    "; ".join(f"{w}={v:.3f}" for w, v in diffs.items())])
    _w("t13_warehouse.csv", ["comparator", "warehouses", "faultline_wins", "mean_warehouse_delta", "cluster_ci_lo",
                             "cluster_ci_hi", "sign_test_p", "per_warehouse_delta"], out)
    # t14 no-op check
    evs = {e["event_id"]: e for e in _load("full", "events")}
    out = []
    noop_total = 0
    for w in sorted({r["warehouse"] for r in rows}):
        rs = [r for r in rows if r["warehouse"] == w and r["wh_kind"] in ("dacomp", "jaffle")
              and (evs.get(r["event_id"], {}).get("ops") or [{}])[0].get("op") == "reorder"]
        if not rs:
            continue
        n_changed = sum(r["n_impacted"] for r in rs)
        noop_total += n_changed
        out.append([w, len(rs), n_changed, sum(1 for r in rs if r["n_impacted"] > 0)])
    _w("t14_noop_check.csv", ["warehouse", "reorder_events", "elements_labelled_changed", "events_with_changes"],
       out)
    summary["noop_elements_changed"] = noop_total
    return summary
