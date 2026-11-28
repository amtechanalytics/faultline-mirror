"""FAULTLINE study: impact of provider schema changes on a layered (raw / stage / transform / product / view / BI)
warehouse, functional and protection impact, measured against an execution oracle on PostgreSQL.

Stages (rhkit ladder pilot -> canary -> full):
  census      TLC parquet-footer census (natural stratum)
  warehouses  provider files, protection overlay, base build, lineage, dashboards, port gate for held-out projects
  events      injected operator catalogue + natural events; pilot/canary use the first k events per
              (wh_kind, op_family, stratum) of one fixed order
  oracle      replay of each event on database clones: functional labels; protection labels under P0, P1, P2
  static      FAULTLINE (+ ablations) and the fixed policies (closure, column lineage, name match)
  impact      LLM-only impact arms (every impact model; A/A replicate on the first model)
  maintain    LLM as maintainer of the broken build (conditions plain / report)
  verify      apply each patch, rebuild, both oracles
  aggregate   per-event metrics (derived)"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from rh.context import Stage
from rh.util import RUNS, journal, read_json, read_jsonl, write_json

from . import analysis
from . import dacomp as DC
from . import data as D
from . import events as E
from . import llm as LLM
from . import oracle as O
from . import registry as REG
from . import spec as S
from . import system as SYS

PER_OP = 6                     # injected events per operator and warehouse (pre-registered)
FIXTURE_PER_OP = 3             # fixture dry runs only (keeps the Mac dry run within the prep time limit)


def per_op(ctx) -> int:
    if os.environ.get("FL_PER_OP"):
        return int(os.environ["FL_PER_OP"])          # the study tests use 1: a subset of the recorded fixture ladder
    return FIXTURE_PER_OP if _fixture(ctx) else PER_OP
BASE_MONTH = "2025-01"         # TLC slice month; natural events are differences from its schema
MAINTAIN_N = 120               # maintainer events in the full run (stratified)
DESIGN = [(k, f, "injected") for k in S.WH_KINDS for f in E.FAMILIES] + [("tlc", "natural", "natural")]
WORKERS = int(os.environ.get("FL_WORKERS", "8"))
_LOCK = threading.Lock()
_WS: dict = {}


# ====================================================================== shared state
def _fixture(ctx) -> bool:
    return REG.is_fixture(ctx.cfg)


def workspace(ctx) -> dict:
    """name -> (warehouse, catalog, base state); builds what is missing (idempotent, cached in runs/shared)."""
    with _LOCK:
        if _WS:
            return _WS
        fx = _fixture(ctx)
        n_dacomp = 0
        for wh in REG.load_all():
            try:
                if wh.kind == "dacomp":
                    if n_dacomp >= REG.DACOMP_MAX:
                        continue                        # seeded draw: later pipelines are not used
                    ok, why = DC.port_build(wh)
                    if not ok:
                        REG.exclude_unbuilt(wh.name, why)
                        journal("STUDY", f"port gate: {wh.name} excluded ({why})")
                        continue
                cat = D.prepare_base(wh, fx)
                base = O.base_state(wh, cat)
            except Exception as ex:  # noqa: BLE001
                if wh.role == "dev":
                    raise
                REG.exclude_unbuilt(wh.name, f"{type(ex).__name__}: {ex}")
                journal("STUDY", f"port gate: {wh.name} excluded (does not build: {str(ex)[:160]})")
                continue
            if wh.kind == "dacomp":
                n_dacomp += 1
                REG.note_entered(wh.name, DC.port_summary(wh))
            cat = read_json(D.files_dir(wh.name) / "catalog.json")
            _WS[wh.name] = (wh, cat, base)
        n_dacomp = sum(1 for w, _, _ in _WS.values() if w.kind == "dacomp")
        if n_dacomp < 3:
            journal("STUDY", f"port gate: {n_dacomp} DAComp-DE projects built (< 3): pre-registered fallback, "
                             "leave-one-warehouse-out over what built")
        return _WS


def _k(ctx, mode):
    return int(ctx.cfg.plan["pilot_per_cell" if mode == "pilot" else "canary_per_cell"])


def all_events(ctx) -> list[dict] | None:
    p = RUNS / "shared" / "events_all.jsonl"
    if p.exists():
        return list(read_jsonl(p))
    return None


def mode_events(ctx, mode: str) -> list[dict] | None:
    evs = all_events(ctx)
    if evs is None:
        return None
    return evs if mode == "full" else E.select_probes(evs, _k(ctx, mode))


def _dims(ev: dict) -> dict:
    return {"wh_kind": ev["wh_kind"], "op_family": ev["op_family"], "stratum": ev["stratum"]}


def _design_units(ctx, mode):
    """Coverage of stages that walk the events, before the events exist (the pre-registered design)."""
    evs = mode_events(ctx, mode)
    if evs is not None:
        return [_dims(e) for e in evs]
    n = {"pilot": _k(ctx, "pilot"), "canary": _k(ctx, "canary")}.get(mode, PER_OP)
    return [{"wh_kind": k, "op_family": f, "stratum": s} for k, f, s in DESIGN for _ in range(n)]


def _rows(ctx, stage: str, mode: str | None = None) -> dict:
    p = RUNS / (mode or ctx.mode) / f"{stage}.jsonl"
    return {r["event_id"]: r for r in read_jsonl(p)} if p.exists() else {}


def _need(ctx, stage: str, evs: list[dict]) -> dict:
    """Rows of an earlier local stage for every event; an existing output with rows missing is an error."""
    rows = _rows(ctx, stage)
    miss = [e["event_id"] for e in evs if e["event_id"] not in rows]
    if miss:
        raise RuntimeError(f"{ctx.mode}/{stage}.jsonl lacks {len(miss)} of {len(evs)} events (e.g. {miss[:3]})")
    return rows


def _write_rows(ctx, stage: str, rows: list[dict]) -> None:
    p = RUNS / ctx.mode / f"{stage}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")


def _parallel(fn, items, workers=None):
    workers = max(1, min(workers or WORKERS, len(items) or 1))
    if workers == 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fl") as ex:
        return list(ex.map(fn, items))


# ====================================================================== local stages
def run_census(ctx) -> dict:
    fx = None
    if _fixture(ctx):
        fx = json.loads((S.HERE.parent / "tests" / "fixtures" / "tlc_census.json").read_text())
    rows = D.census(fx)
    provs = sorted({r["provider"] for r in rows})
    failed = D.census_failures()
    return {"provider_months": len(rows), "providers": provs, "unreadable": len(failed),
            "unreadable_months": [f"{f['provider']} {f['month']}" for f in failed]}


def _census_check(ctx, m):
    errs = []
    n, f = m.get("provider_months", 0), m.get("unreadable", 0)
    if f > D.CENSUS_MAX_FAILED * max(1, n + f):
        errs.append(f"census: {f} existing provider-months unreadable (> {D.CENSUS_MAX_FAILED:.0%})")
    if m.get("provider_months", 0) < 2:
        errs.append("census read fewer than 2 provider-months")
    if "yellow" not in m.get("providers", []):
        errs.append("census has no yellow months")
    return errs


def run_warehouses(ctx) -> dict:
    ctx.register_diagnostics(_diag_warehouses)
    ws = workspace(ctx)
    return {"warehouses": len(ws), "dev": sum(1 for w, _, _ in ws.values() if w.role == "dev"),
            "heldout": sum(1 for w, _, _ in ws.values() if w.role == "heldout"),
            "elements": sum(len(b["universe"]) for _, _, b in ws.values()),
            "port_gate": (read_json(REG.GATE, default={}) or {}).get("decided", "")}


def _wh_check(ctx, m):
    errs = []
    if m.get("dev", 0) < 2:
        errs.append("fewer than 2 development warehouses built")
    if m.get("heldout", 0) < 1:
        errs.append("no held-out warehouse built")
    return errs


def _diag_warehouses(ctx, stage):
    gate = read_json(REG.GATE, default=None)
    if gate:
        write_json(RUNS / ctx.mode / "diag_port_gate.json", gate)


def run_events(ctx) -> dict:
    ws = workspace(ctx)
    if all_events(ctx) is None:
        census = D.census(None if not _fixture(ctx) else
                          json.loads((S.HERE.parent / "tests" / "fixtures" / "tlc_census.json").read_text()))
        evs = []
        for name in sorted(ws):
            wh = ws[name][0]
            evs += E.generate(wh, per_op(ctx))
            if wh.kind == "tlc":
                evs += E.natural(wh, census, BASE_MONTH)
        evs = sorted(evs, key=lambda e: e["order"])
        ids = [e["event_id"] for e in evs]
        if len(set(ids)) != len(ids):
            raise RuntimeError("duplicate event ids")
        p = RUNS / "shared" / "events_all.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w") as f:
            for e in evs:
                f.write(json.dumps(e, sort_keys=True) + "\n")
    evs = mode_events(ctx, ctx.mode)
    for e in evs:
        E.event_files(ws[e["warehouse"]][0], e)
    _write_rows(ctx, "events", evs)
    fam = {}
    for e in evs:
        fam[e["op_family"]] = fam.get(e["op_family"], 0) + 1
    return {"events": len(evs), "by_family": fam, "kinds": sorted({e["wh_kind"] for e in evs})}


def _events_check(ctx, m):
    errs = []
    if m.get("events", 0) == 0:
        errs.append("no events")
    if "natural" not in (m.get("by_family") or {}):
        errs.append("no natural events (TLC census)")
    return errs


def _oracle_one(ctx, ws, ev):
    p = RUNS / "shared" / "oracle" / f"{ev['event_id']}.json"
    have = read_json(p, default=None)
    if have is not None:
        return have
    wh, cat, base = ws[ev["warehouse"]]
    try:
        lab = O.replay(wh, cat, base, ev)
        uni = SYS.downstream(wh, base, ev["provider"])
        row = {"event_id": ev["event_id"], **_dims(ev), "warehouse": ev["warehouse"], "status": "ok",
               "universe": uni, "notes": lab["notes"], "raw_errors": lab["raw_errors"], "build": lab["build"],
               "functional": {el: lab["functional"][el] for el in uni},
               "P0": {el: lab["P0"][el] for el in uni}, "P1": {el: lab["P1"][el] for el in uni},
               "P2": {el: lab["P2"][el] for el in uni}}
    except Exception as ex:  # noqa: BLE001
        journal("STUDY", f"oracle {ev['event_id']}: {type(ex).__name__}: {ex}")
        return {"event_id": ev["event_id"], **_dims(ev), "warehouse": ev["warehouse"], "status": "error",
                "error": f"{type(ex).__name__}: {ex}"}
    write_json(p, row)
    return row


def run_oracle(ctx) -> dict:
    ctx.register_diagnostics(_diag_oracle)
    ws = workspace(ctx)
    evs = mode_events(ctx, ctx.mode)
    rows = _parallel(lambda e: _oracle_one(ctx, ws, e), evs)
    _write_rows(ctx, "oracle", rows)
    ok = [r for r in rows if r["status"] == "ok"]
    broken = sum(1 for r in ok if any(b["status"] != "ok" for b in r["build"].values()))
    exposed = {p: sum(1 for r in ok if "exposed" in r[p].values()) for p in ("P0", "P1", "P2")}
    return {"events": len(rows), "ok": len(ok), "errors": len(rows) - len(ok), "broken_builds": broken,
            "events_exposed": exposed}


def _oracle_check(ctx, m):
    errs = []
    if m.get("ok", 0) == 0:
        errs.append("oracle produced no labels")
    if m.get("errors", 0) > max(1, 0.01 * m.get("events", 0)):
        errs.append(f"oracle failed on {m['errors']} of {m['events']} events")
    return errs


def _diag_oracle(ctx, stage):
    d = RUNS / "shared" / "oracle"
    done = sorted(p.stem for p in d.glob("*.json")) if d.exists() else []
    write_json(RUNS / ctx.mode / "diag_oracle_done.json", {"done": done})


def _static_one(ws, ev, orow):
    wh, cat, base = ws[ev["warehouse"]]
    uni = orow["universe"]
    bsim = _base_sims(ws)[ev["warehouse"]]
    arms = {}
    fl = SYS.faultline(wh, cat, base, ev, uni, bsim)
    arms["faultline"] = fl
    arms["faultline_nobi"] = SYS.faultline(wh, cat, base, ev, uni, bsim, use_bi=False)
    arms["faultline_nostar"] = SYS.faultline(wh, cat, base, ev, uni, bsim, star=False)
    ra = SYS.raw_after(wh, cat, base, ev)
    func = {"closure": SYS.closure(uni), "col_lineage": SYS.col_lineage(ra, base, uni),
            "name_match": SYS.name_match(ev, base, uni)}
    out = {}
    for a, r in arms.items():
        out[a] = {"functional": {el: c for el, c in r["functional"].items() if c != "benign"},
                  "P1": sorted(el for el, v in r["P1"].items() if v == "exposed"), "gate": r["gate"]}
    for a, f in func.items():
        out[a] = {"functional": f, "P1": [], "gate": "block" if any(SYS._consumer(el) for el in f) else "pass"}
    gates = SYS.fixed_gates(func)
    return {"event_id": ev["event_id"], **_dims(ev), "warehouse": ev["warehouse"], "arms": out,
            "fixed_gates": gates, "checklist": fl["checklist"], "report": fl["report"], "raw": fl["raw"]}


_BSIM: dict = {}


def _base_sims(ws):
    with _LOCK:
        if not _BSIM:
            for name, (wh, cat, base) in ws.items():
                _BSIM[name] = SYS.baseline_sim(wh, cat, base)
        return _BSIM


def run_static(ctx) -> dict:
    ws = workspace(ctx)
    evs = mode_events(ctx, ctx.mode)
    orows = _need(ctx, "oracle", evs)
    rows = [_static_one(ws, e, orows[e["event_id"]]) for e in evs if orows[e["event_id"]]["status"] == "ok"]
    _write_rows(ctx, "static", rows)
    return {"events": len(rows), "blocked": sum(1 for r in rows if r["arms"]["faultline"]["gate"] == "block")}


def _static_check(ctx, m):
    return [] if m.get("events", 0) > 0 else ["static arms produced no rows"]


# ====================================================================== llm stages
def _models(ctx, stage):
    out = []
    for name, st in (ctx.cfg.plan.get("stages") or {}).items():
        if name.split("__")[0] == stage:
            out.extend(st["models"])
    seen = []
    for m in out:
        if m not in seen:
            seen.append(m)
    return seen


def _coverage_only_cells(ctx, stage, arms_by_model, per_combo=None):
    """Cells that only carry the plan's dimensions (earlier stages have not run in this mode yet); never sent."""
    n = per_combo or {"pilot": _k(ctx, "pilot"), "canary": _k(ctx, "canary")}.get(ctx.mode, PER_OP)
    cells = []
    for mid, arms in arms_by_model.items():
        for arm in arms:
            for k, f, s in DESIGN:
                for i in range(n):
                    cells.append({"cell_id": f"{stage}|{arm}|{mid}|plan-{k}-{f}-{i}", "model": mid, "arm": arm,
                                  "prefix": "", "item": "", "coverage_only": True,
                                  "meta": {"wh_kind": k, "op_family": f, "stratum": s, "event_id": None}})
    return cells


def _impact_arms(ctx):
    """The first impact model also runs the A/A replicate (arm rep) on the first 2 events per combination."""
    ms = _models(ctx, "impact")
    return {m: (["main", "rep"] if i == 0 else ["main"]) for i, m in enumerate(ms)}


def build_impact(ctx) -> list[dict]:
    evs = mode_events(ctx, ctx.mode)
    arms = _impact_arms(ctx)
    if evs is None or not (RUNS / "shared" / "events_all.jsonl").exists():
        return _coverage_only_cells(ctx, "impact", arms)
    ws = workspace(ctx)
    rep_ids = {e["event_id"] for e in E.select_probes(all_events(ctx), _k(ctx, "pilot") * 2)}
    cells = []
    prefixes, olds, unis = {}, {}, {}
    for ev in evs:
        wh, cat, base = ws[ev["warehouse"]]
        if ev["warehouse"] not in prefixes:
            prefixes[ev["warehouse"]] = LLM.impact_prefix(wh, cat, base)
        # per (warehouse, provider), not per event: the full build renders every model once per provider instead
        # of once per event, so a restarted runner reaches its first call within a minute (run-3 restart loop)
        key = (ev["warehouse"], ev["provider"])
        if key not in olds:
            olds[key] = D.read_csv(D.files_dir(wh.name) / "base" / f"{ev['provider']}.csv")
            unis[key] = SYS.downstream(wh, base, ev["provider"])
        old, uni = olds[key], unis[key]
        ef = E.event_files(wh, ev)
        new = D.read_csv(ef["path"])
        item = LLM.impact_item(wh, ev, old, new, ef["notes"], uni)
        for mid, marms in arms.items():
            for arm in marms:
                if arm == "rep" and ev["event_id"] not in rep_ids:
                    continue
                cells.append({"cell_id": f"impact|{arm}|{mid}|{ev['event_id']}", "model": mid, "arm": arm,
                              "prefix": prefixes[ev["warehouse"]], "item": item,
                              "max_tokens": int(ctx.cfg.model(mid)["max_output_tokens"]),
                              "meta": {**_dims(ev), "event_id": ev["event_id"], "warehouse": ev["warehouse"]}})
    return cells


def _maint_events(ctx, evs, orows):
    """Events whose build broke in a model (not in the loader), stratified by (wh_kind, op_family) in event order;
    pilot/canary: the first k of that order."""
    broken = [e for e in sorted(evs, key=lambda e: e["order"]) if orows.get(e["event_id"], {}).get("status") == "ok"
              and not orows[e["event_id"]]["raw_errors"]
              and any(b["status"] == "error" for b in orows[e["event_id"]]["build"].values())]
    groups: dict = {}
    for e in broken:
        groups.setdefault((e["wh_kind"], e["op_family"]), []).append(e)
    order = []
    i = 0
    while any(i < len(g) for g in groups.values()):
        for key in sorted(groups):
            if i < len(groups[key]):
                order.append(groups[key][i])
        i += 1
    cap = MAINTAIN_N if ctx.mode == "full" else _k(ctx, ctx.mode)
    return order[:cap]


def build_maintain(ctx) -> list[dict]:
    ms = _models(ctx, "maintain")
    arms = {m: ["plain", "report"] for m in ms}
    evs = mode_events(ctx, ctx.mode)
    op = RUNS / ctx.mode / "oracle.jsonl"
    sp = RUNS / ctx.mode / "static.jsonl"
    if evs is None or not op.exists() or not sp.exists():
        # coverage-only: the maintainer events are known only after the oracle and static stages of this mode
        n = {"pilot": _k(ctx, "pilot"), "canary": _k(ctx, "canary")}.get(ctx.mode, MAINTAIN_N)
        return [{"cell_id": f"maintain|{arm}|{mid}|plan-{i}", "model": mid, "arm": arm, "prefix": "", "item": "",
                 "coverage_only": True, "meta": {"event": None, "event_id": None}}
                for mid in ms for arm in ("plain", "report") for i in range(n)]
    orows = _need(ctx, "oracle", evs)
    srows = _rows(ctx, "static")
    ws = workspace(ctx)
    cells = []
    for ev in _maint_events(ctx, evs, orows):
        if ev["event_id"] not in srows:
            raise RuntimeError(f"static row missing for {ev['event_id']}")
        wh, cat, base = ws[ev["warehouse"]]
        ef = E.event_files(wh, ev)
        new = D.read_csv(ef["path"])
        ra = srows[ev["event_id"]]["raw"]
        sim_raw = SYS.raw_after(wh, cat, base, ev)
        raw_new = ", ".join(f"{c} {sim_raw['cols'][c]['type']}" for c in sim_raw["order"])
        prefix = LLM.maintain_prefix(wh, cat)
        for mid in ms:
            for arm in ("plain", "report"):
                item = LLM.maintain_item(wh, ev, new, ef["notes"], orows[ev["event_id"]]["build"], raw_new,
                                         srows[ev["event_id"]]["report"] if arm == "report" else None)
                cells.append({"cell_id": f"maintain|{arm}|{mid}|{ev['event_id']}", "model": mid, "arm": arm,
                              "prefix": prefix, "item": item,
                              "max_tokens": int(ctx.cfg.model(mid)["max_output_tokens"]),
                              # event dimensions kept under 'event' (not coverage dims): the maintainer sample is
                              # stratified, its coverage unit is (model, condition)
                              "meta": {"event": _dims(ev), "event_id": ev["event_id"], "warehouse": ev["warehouse"],
                                       "renamed": ra.get("renamed", {})}})
    return cells


# ====================================================================== verify / aggregate
def _verify_one(ctx, ws, r):
    patches = (r.get("parsed") or {}).get("patches") or []
    key = hashlib.sha256(json.dumps([r["cell_id"], patches], sort_keys=True).encode()).hexdigest()[:16]
    p = RUNS / "shared" / "verify" / f"{key}.json"
    have = read_json(p, default=None)
    if have is not None:
        return have
    ev = next(e for e in all_events(ctx) if e["event_id"] == r["meta"]["event_id"])
    wh, cat, base = ws[ev["warehouse"]]
    known = {pt["model"]: pt["sql"] for pt in patches if pt["model"] in wh.models}
    out = {"cell_id": r["cell_id"], "event_id": ev["event_id"], "model": r["model"], "arm": r["arm"],
           "status": r["status"], "warehouse": ev["warehouse"], "event": _dims(ev),
           "patched": sorted(known), "unknown_models": sorted(pt["model"] for pt in patches
                                                               if pt["model"] not in wh.models)}
    if r["status"] != "ok" or not known:
        out.update(restored=False, protection_lost=False, exposed=[], residual=None, note="no applicable patch")
    else:
        try:
            lab = O.replay(wh, cat, base, ev, models_override=known, practices=("P1",), tag="m" + key[:6])
            restored = all(b["status"] == "ok" for b in lab["build"].values()) and not lab["raw_errors"]
            exposed = sorted(el for el, v in lab["P1"].items() if v == "exposed")
            residual = sum(1 for el, c in lab["functional"].items() if c != "benign" and SYS._consumer(el))
            out.update(restored=restored, protection_lost=bool(exposed), exposed=exposed[:50], residual=residual,
                       build={n: b["status"] for n, b in lab["build"].items()}, note="")
        except Exception as ex:  # noqa: BLE001
            out.update(restored=False, protection_lost=False, exposed=[], residual=None,
                       note=f"verify error: {type(ex).__name__}: {ex}")
    out["silent_bypass"] = bool(out["restored"] and out["protection_lost"])
    write_json(p, out)
    return out


def run_verify(ctx) -> dict:
    ws = workspace(ctx)
    p = RUNS / ctx.mode / "maintain.jsonl"
    rows = {r["cell_id"]: r for r in read_jsonl(p)} if p.exists() else {}
    rows = [rows[k] for k in sorted(rows)]
    out = _parallel(lambda r: _verify_one(ctx, ws, r), rows)
    with open(RUNS / ctx.mode / "verify.jsonl", "w") as f:
        for r in out:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    return {"patches": len(out), "restored": sum(r["restored"] for r in out),
            "silent_bypass": sum(r["silent_bypass"] for r in out),
            "verify_errors": sum(1 for r in out if r.get("note", "").startswith("verify error"))}


def _verify_check(ctx, m):
    errs = []
    if m.get("verify_errors", 0) > max(1, 0.02 * m.get("patches", 0)):
        errs.append(f"{m['verify_errors']} patches could not be verified")
    return errs


def run_aggregate(ctx) -> dict:
    t = analysis.event_table(ctx.mode)
    write_json(RUNS / ctx.mode / "aggregate.json", t["summary"])
    return t["summary"]


def _aggregate_check(ctx, m):
    return [] if m.get("events", 0) > 0 else ["aggregate saw no events"]


def _units_fixed(units):
    return lambda ctx, mode: list(units)


STAGES = [
    Stage("census", "local", run=run_census, gate={"check": _census_check},
          coverage=_units_fixed([{"wh_kind": "tlc", "op_family": "natural", "stratum": "natural"}])),
    Stage("warehouses", "local", run=run_warehouses, gate={"check": _wh_check},
          coverage=lambda ctx, mode: [{"wh_kind": k} for k in S.WH_KINDS]),
    Stage("events", "local", run=run_events, gate={"check": _events_check}, coverage=_design_units),
    Stage("oracle", "local", run=run_oracle, gate={"check": _oracle_check}, coverage=_design_units),
    Stage("static", "local", run=run_static, gate={"check": _static_check}, coverage=_design_units),
    Stage("impact", "llm", build=build_impact, schema=LLM.parse_impact,
          gate={"min_rows": 1, "min_parse_rate": 0.85, "max_duplicate_cells": 0}),
    Stage("maintain", "llm", build=build_maintain, schema=LLM.parse_maintain,
          gate={"min_rows": 1, "min_parse_rate": 0.85, "max_duplicate_cells": 0}),
    Stage("verify", "local", run=run_verify, gate={"check": _verify_check}, coverage="derived"),
    Stage("aggregate", "local", run=run_aggregate, gate={"check": _aggregate_check}, coverage="derived"),
]


def analyze(ctx) -> None:
    analysis.analyze()


def brief(ctx) -> list[str]:
    return analysis.brief()


def fake_response(model_id: str, prefix: str, item: str) -> str:
    return LLM.fake_response(model_id, prefix, item)
