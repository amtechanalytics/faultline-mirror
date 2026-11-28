"""FAULTLINE: operator-typed impact analysis over a column-level lineage graph, plus the fixed comparison policies.

Inputs (what a release reviewer has before a provider change is deployed): the old and new provider file, the
provider's change notice, the warehouse's models with their one-hop column lineage (from the planner), the dashboard
definitions and the protection catalogue. No execution of the changed warehouse.

1. Raw step: the loader's behaviour on the new file is simulated exactly (by-name: recreate from the header with
   inferred types; positional: contract kept, columns by position, type check per position). Every raw column gets an
   effect: same | values | nulls | missing | new, and a type class; renamed columns are found by value fingerprints.
2. Model step, in dependency order, one rule per construct: explicit reference of a missing column -> build error;
   cross-class type change under arithmetic, aggregation, CASE, cast, join/filter/group key -> build error; union by
   name -> missing columns become NULL in that branch, conflicting type classes -> error; star selects carry new and
   lost columns; dynamic pivots on a changed key -> column set changes; a changed join/filter/group key -> rows change.
3. BI step: a chart breaks when its relation breaks or a field it uses is gone, changes when a used field or the
   relation's rows change.
4. Protection step (name re-apply practice P1): protected values (taint through lineage) under a name outside the
   day-0 catalogue are exposed; a relation whose scope column lost its catalogued name loses its row policy.
5. Gate: block when a consumer-facing element (mart, bi, chart) changes or anything is exposed; else pass.

The deployed protection practice P2 (lineage-based policy) is also defined here (p2_policy)."""
from __future__ import annotations

import re

from . import bi as BI
from . import build as B
from . import data as D
from . import events as E
from . import lineage as L
from . import pg
from . import render as R
from . import spec as S

CONSUMER = ("mart", "bi")
COMPAT = {"bigint": B.INT_RE, "numeric": B.NUM_RE, "timestamp": B.TS_RE, "date": B.DATE_RE, "boolean": B.BOOL_RE}


def tclass(t: str) -> str:
    t = (t or "").lower()
    if any(t.startswith(n) for n in BI.NUMERIC):
        return "num"
    if t.startswith(("timestamp", "date", "time")):
        return "time"
    if t.startswith("bool"):
        return "bool"
    return "text"


def _norm_list(vals: list[str], t: str) -> list:
    if tclass(t) == "num":
        out = []
        for v in vals:
            try:
                out.append(None if v == "" else round(float(v), 6))
            except ValueError:
                out.append(v)
        return out
    return [None if v == "" else v for v in vals]


def _col(rows, i):
    return [r[i] if i < len(r) else "" for r in rows]


# ====================================================================== raw step
def raw_after(wh: S.Warehouse, catalog: dict, base: dict, ev: dict) -> dict:
    """Simulated raw table of the changed provider after loading the new file."""
    pn = ev["provider"]
    rel = f"raw.{pn.lower()}"
    bh, brows = D.read_csv(D.files_dir(wh.name) / "base" / f"{pn}.csv")
    ef = E.event_files(wh, ev)
    nh, nrows = D.read_csv(ef["path"])
    contract = [tuple(x) for x in base["raw_schema"][rel]]
    btypes = dict(contract)
    bnames = [c for c, _ in contract]
    bvals = {bnames[i]: _norm_list(_col(brows, i), contract[i][1]) for i in range(len(bnames))}
    out = {"rel": rel, "status": "ok", "error": "", "cols": {}, "order": [], "renamed": {}, "missing": [], "new": []}
    prov = wh.providers[pn]
    if prov.read == "positional":
        if len(nh) != len(contract):
            out.update(status="error", error=f"file has {len(nh)} columns, raw contract has {len(contract)}")
            return out
        for i, (c, t) in enumerate(contract):
            vals = _col(nrows, i)
            rx = COMPAT.get(t)
            if rx is not None and not all(v == "" or rx.fullmatch(v) for v in vals):
                out.update(status="error", error=f"value in position {i + 1} does not fit {c} {t}")
                return out
            nv = _norm_list(vals, t)
            eff = "same" if nv == bvals[c] else ("nulls" if all(v is None for v in nv) else "values")
            out["cols"][c] = {"eff": eff, "type": t}
        out["order"] = list(bnames)
        return out
    names = [h.strip().lower() for h in nh]
    if len(set(names)) != len(names):
        out.update(status="error", error="duplicate column names after normalisation")
        return out
    fps_new = {}
    for i, n in enumerate(names):
        vals = _col(nrows, i)
        t = B.infer_type(vals)
        nv = _norm_list(vals, t)
        fps_new[n] = nv
        if n in btypes:
            same_vals = nv == bvals[n] or _norm_list(vals, btypes[n]) == bvals[n]
            eff = "same" if same_vals else ("nulls" if all(v is None for v in nv) else "values")
        else:
            eff = "new"
        out["cols"][n] = {"eff": eff, "type": t}
    out["order"] = names
    out["missing"] = [c for c in bnames if c not in out["cols"]]
    out["new"] = [n for n in names if n not in btypes]
    for n in out["new"]:
        for m in out["missing"]:
            if fps_new[n] == bvals[m] and any(v is not None for v in fps_new[n]):
                out["renamed"][m] = n
                break
    return out


def raw_taint(wh: S.Warehouse, catalog: dict, ev: dict | None, ra: dict | None) -> dict:
    """rel -> col -> {"prot": bool, "scope": bool} for raw tables (FAULTLINE's view: catalogue, renames found by
    fingerprint, new columns classified by name and by the change notice)."""
    out = {}
    for pn, pm in catalog["providers"].items():
        rel = f"raw.{pn.lower()}"
        prot = {c.lower() for c in pm["protected"]}
        scope = (pm.get("scope_column") or "").lower()
        out[rel] = {c.lower(): {"prot": c.lower() in prot, "scope": c.lower() == scope} for c in pm["header"]}
    if ev is not None and ra is not None and ra["status"] == "ok":
        rel = ra["rel"]
        old = out[rel]
        new = {}
        notes = " ".join(E.event_files(wh, ev)["notes"]).lower() if ev else ""
        for c in ra["order"]:
            if c in old:
                new[c] = dict(old[c])
            else:
                src = next((m for m, n in ra["renamed"].items() if n == c), None)
                if src:
                    new[c] = dict(old[src])
                else:
                    new[c] = {"prot": bool(D.PROTECT_NAME.search(c)) or "contact" in notes, "scope": False}
        out[rel] = new
    return out


# ====================================================================== model step
def _empty_rel(status="ok"):
    return {"status": status, "reason": "", "cols": {}, "order": [], "rows": False, "colset": False}


def simulate(wh: S.Warehouse, catalog: dict, base: dict, ev: dict, star: bool = True, use_bi: bool = True) -> dict:
    """Predicted post-change state of every relation and chart; also the raw step's result."""
    lin = base["lineage"]
    ra = raw_after(wh, catalog, base, ev)
    taint0 = raw_taint(wh, catalog, ev, ra)
    st: dict = {}
    for rel, cols in base["raw_schema"].items():
        s = _empty_rel()
        s["order"] = [c for c, _ in cols]
        s["cols"] = {c: {"eff": "same", "type": t} for c, t in cols}
        st[rel] = s
    if ra["status"] == "error":
        st[ra["rel"]] = _empty_rel("error")
        st[ra["rel"]]["reason"] = ra["error"]
    else:
        s = _empty_rel()
        s["order"] = list(ra["order"]) if wh.providers[ev["provider"]].read == "by_name" else list(ra["order"])
        s["cols"] = {c: dict(v) for c, v in ra["cols"].items()}
        s["missing"] = list(ra["missing"])
        st[ra["rel"]] = s
    taint = {rel: dict(cols) for rel, cols in taint0.items()}
    for n in base["order"]:
        m = wh.models[n]
        rel = m.rel
        ml = lin[n]
        deps = ml["deps"]
        if any(st.get(d, {}).get("status") != "ok" for d in deps):
            s = _empty_rel("error")
            s["reason"] = "upstream failed"
            st[rel] = s
            continue
        if ml["union_inputs"]:
            st[rel], taint[rel] = _union(ml, st, taint)
            continue
        st[rel], taint[rel] = _model(ml, st, taint, base, rel, star)
    charts = {}
    if use_bi:
        for ch in base["charts"]:
            charts[ch["id"]] = _chart(ch, st, base)
    return {"raw": ra, "state": st, "taint": taint, "charts": charts}


def _union(ml, st, taint):
    ins = ml["union_inputs"]
    s = _empty_rel()
    order, carriers = [], {}
    for r in ins:
        for c in st[r]["order"]:
            if c not in carriers:
                order.append(c)
                carriers[c] = []
            carriers[c].append(r)
    s["order"] = order
    t_out = {}
    for c in order:
        classes = {tclass(st[r]["cols"][c]["type"]) for r in carriers[c]}
        if len(classes) > 1:
            s = _empty_rel("error")
            s["reason"] = f"union: column {c} has types {sorted(classes)} across inputs"
            return s, {}
        base_carriers = {r for r, cc in ((r, ml["columns"].get(c)) for r in ins) if cc and
                         any(ref[0] == r for ref in cc["refs"])}
        effs = [st[r]["cols"][c]["eff"] for r in carriers[c]]
        if c not in ml["columns"]:
            eff = "new"
        elif set(carriers[c]) != base_carriers and base_carriers:
            eff = "values"
        elif all(e == "nulls" for e in effs):
            eff = "nulls"
        elif any(e in ("values", "nulls", "new") for e in effs) or any(st[r]["rows"] for r in carriers[c]):
            eff = "values"
        else:
            eff = "same"
        s["cols"][c] = {"eff": eff, "type": st[carriers[c][0]]["cols"][c]["type"]}
        tt = [taint.get(r, {}).get(c, {"prot": False, "scope": False}) for r in carriers[c]]
        t_out[c] = {"prot": any(t["prot"] for t in tt), "scope": any(t["scope"] for t in tt)}
    s["rows"] = any(st[r]["rows"] for r in ins)
    s["colset"] = order != ml["order"]
    return s, t_out


def _model(ml, st, taint, base, rel, star):
    s = _empty_rel()
    star_from = set(ml.get("star_from") or []) if star else set()
    types_out = ml.get("types") or {}

    def eff_of(ref):
        r, c = ref
        rs = st.get(r)
        if rs is None:
            return "same", None
        cc = rs["cols"].get(c)
        if cc is None:
            return "missing", None
        return cc["eff"], cc["type"]

    def base_type(ref):
        r, c = ref
        return dict((x[0], x[1]) for x in base["raw_schema"].get(r, [])).get(c) or \
            (base["lineage"].get(r.split(".", 1)[1], {}).get("types") or {}).get(c)

    def star_carried(col, info):
        return (info["kind"] == "pass" and len(info["refs"]) == 1 and info["refs"][0][1] == col
                and info["refs"][0][0] in star_from)

    # build errors
    explicit = []
    for col, info in ml["columns"].items():
        if star_carried(col, info):
            continue
        for ref in info["refs"]:
            explicit.append((ref, info["kind"], info.get("cast", False)))
        for ref in info["cond"]:
            explicit.append((ref, "cond", False))
    for ref in ml["ctrl"]:
        explicit.append((ref, "ctrl", False))
    for ref, kind, cast in explicit:
        e, t = eff_of(ref)
        if e == "missing":
            s = _empty_rel("error")
            s["reason"] = f"column {ref[1]} of {ref[0]} does not exist"
            return s, {}
        bt = base_type(ref)
        if t and bt and tclass(t) != tclass(bt) and (kind != "pass" or cast):
            s = _empty_rel("error")
            s["reason"] = f"column {ref[1]} of {ref[0]} changed type {bt} -> {t} under {kind}"
            return s, {}
    # a changed key: an outer join's key nulls the nullable side's columns only; any other key changes rows
    nulled_rels: set = set()
    rows_changed = any(st.get(d, {}).get("rows") for d in ml["deps"])
    for cd in ml.get("ctrl_detail") or [{"kind": "filter", "refs": ml["ctrl"], "nullable": []}]:
        if not any(eff_of(r)[0] in ("values", "nulls") for r in cd["refs"]):
            continue
        if cd["kind"] == "join" and cd["nullable"]:
            nulled_rels |= set(cd["nullable"])
        elif cd.get("within_nullable"):
            nulled_rels |= set(cd["within_nullable"])     # inside an outer join's nullable side: values, not rows
        else:
            rows_changed = True
    ctrl_changed = rows_changed
    pivot_cols = {tuple(p) for p in ml.get("pivots") or []}
    dyn_pivot_changed = any(eff_of(list(p))[0] in ("values", "nulls") for p in pivot_cols)
    t_out = {}
    for col in ml["order"]:
        info = ml["columns"].get(col) or {"kind": "expr", "refs": [], "cond": []}
        if star_carried(col, info):
            e, t = eff_of(info["refs"][0])
            if e == "missing":
                continue
            s["order"].append(col)
            hit = ctrl_changed or info["refs"][0][0] in nulled_rels
            s["cols"][col] = {"eff": "values" if (hit and e == "same") else e, "type": t}
            t_out[col] = dict(taint.get(info["refs"][0][0], {}).get(col, {"prot": False, "scope": False}))
            continue
        effs = [eff_of(r)[0] for r in info["refs"]] + [eff_of(r)[0] for r in info["cond"]]
        if info["kind"] == "pass" and len(info["refs"]) == 1:
            e = effs[0]
        elif any(x in ("values", "nulls") for x in effs):
            e = "values"
        else:
            e = "same"
        if e == "same" and (ctrl_changed or any(r[0] in nulled_rels for r in info["refs"])):
            e = "values"
        typ = types_out.get(col, "text")
        if info["kind"] == "pass" and len(info["refs"]) == 1 and not info.get("cast"):
            typ = eff_of(info["refs"][0])[1] or typ          # a bare column carries its input's (new) type
        s["order"].append(col)
        s["cols"][col] = {"eff": e, "type": typ}
        prot = False
        for r in info["refs"]:
            tr = taint.get(r[0], {}).get(r[1])
            if tr and tr["prot"]:
                rt = base_type(r) or "text"
                if not (tclass(types_out.get(col, "text")) == "num" and tclass(rt) == "text"):
                    prot = True
        scope = info["kind"] == "pass" and any(taint.get(r[0], {}).get(r[1], {}).get("scope") for r in info["refs"])
        piv = any(taint.get(r[0], {}).get(r[1], {}).get("prot") or taint.get(r[0], {}).get(r[1], {}).get("scope")
                  for r in info["cond"]) and (info["kind"] == "pivot")
        t_out[col] = {"prot": prot, "scope": scope, "pivot_scope": piv}
    # star inputs: new columns appear
    for d in sorted(star_from):
        ds = st.get(d)
        if not ds:
            continue
        for c in ds["order"]:
            if c not in s["cols"] and ds["cols"][c]["eff"] == "new":
                s["order"].append(c)
                s["cols"][c] = {"eff": "new", "type": ds["cols"][c]["type"]}
                t_out[c] = dict(taint.get(d, {}).get(c, {"prot": False, "scope": False}))
    s["rows"] = rows_changed
    s["colset"] = s["order"] != ml["order"] or (dyn_pivot_changed and bool(pivot_cols))
    return s, t_out


def _chart(ch, st, base):
    rs = st.get(ch["rel"])
    if rs is None or rs["status"] != "ok":
        return "break"
    used = BI.referenced_columns(ch)
    for c in used:
        if c not in rs["cols"]:
            return "break"
    for c in ch.get("metric_cols") or []:
        bt = base["snapshot"]["rels"][ch["rel"]]["cols"].get(c, {}).get("type")
        if bt and tclass(rs["cols"][c]["type"]) != tclass(bt):
            return "break"
    if any(rs["cols"][c]["eff"] in ("values", "nulls") for c in used) or rs["rows"]:
        return "silent"
    if ch["stratum"] == "pivot" and rs.get("colset"):
        return "silent"
    return "benign"


# ====================================================================== element classes
def functional(sim: dict, base: dict, universe: list[str]) -> dict:
    st, out = sim["state"], {}
    snap = base["snapshot"]["rels"]
    for el in universe:
        kind, ident = el.split(":", 1)
        if kind == "chart":
            out[el] = sim["charts"].get(ident, "benign")
            continue
        if kind == "rel":
            rs = st.get(ident)
            if rs is None or rs["status"] != "ok":
                out[el] = "break"
            elif rs["colset"] or rs["order"] != snap[ident]["order"]:
                out[el] = "colset"
            elif rs["rows"]:
                out[el] = "silent"
            else:
                out[el] = "benign"
            continue
        rel, col = ident.rsplit(".", 1)
        rs = st.get(rel)
        if rs is None or rs["status"] != "ok":
            out[el] = "break"
        elif col not in rs["cols"]:
            out[el] = "colset"
        else:
            e = rs["cols"][col]["eff"]
            if e == "nulls" and snap[rel]["cols"].get(col, {}).get("nonnull", 0) > 0:
                out[el] = "null_fill"
            elif e in ("values", "nulls"):
                out[el] = "silent"
            else:
                out[el] = "benign"
    return out


def _exposure(st: dict, taint: dict, catalog: dict, base: dict) -> dict:
    """P1 (name re-apply) exposure per relation and column of the exposed layers, from a simulated state."""
    prot_names = set(catalog.get("protected_names") or [])
    scope_names = set(catalog.get("scope_names") or [])
    lin = base["lineage"]
    rls_ok: dict = {}
    out: dict = {}
    for n in base["order"]:
        ml = lin[n]
        rel = f"{ml['layer']}.{n}"
        rs = st.get(rel)
        if rs is None or rs["status"] != "ok":
            continue
        tt = taint.get(rel, {})
        carriers = [c for c in rs["order"] if tt.get(c, {}).get("scope")]
        if ml["materialized"] == "table" or ml["layer"] not in S.EXPOSED:
            ok = (not carriers) or any(c in scope_names for c in rs["order"])
        else:
            ups = [d for d in ml["deps"] if d in rls_ok]
            ok = (not carriers) or (bool(ups) and all(rls_ok[d] for d in ups))
        rls_ok[rel] = ok
        if ml["layer"] not in S.EXPOSED:
            continue
        if ml["materialized"] == "view" and any(
                st.get(d, {}).get("status") == "ok" and any(c in prot_names for c in st[d]["order"])
                for d in ml.get("star_from") or []):
            continue          # a security-invoker view over a table with denied columns is unreadable for analysts
        cols = {}
        for c in rs["order"]:
            t = tt.get(c, {})
            e = bool(t.get("prot")) and c not in prot_names
            if t.get("scope") and not ok:
                e = True
            cols[c] = e
        out[rel] = {"cols": cols, "excess": bool(carriers) and not ok}
    return out


def protection(sim: dict, base_sim: dict, catalog: dict, base: dict, universe: list[str]) -> dict:
    post = _exposure(sim["state"], sim["taint"], catalog, base)
    pre = _exposure(base_sim["state"], base_sim["taint"], catalog, base)
    charts = {c["id"]: c for c in base["charts"]}

    def exposed(state, el):
        kind, ident = el.split(":", 1)
        if kind == "rel":
            r = state.get(ident)
            return bool(r) and (r["excess"] or any(r["cols"].values()))
        if kind == "col":
            rel, col = ident.rsplit(".", 1)
            r = state.get(rel)
            return bool(r) and r["cols"].get(col, False)
        ch = charts[ident]
        r = state.get(ch["rel"])
        return bool(r) and any(r["cols"].get(c, False) for c in BI.referenced_columns(ch))
    return {el: ("exposed" if exposed(post, el) and not exposed(pre, el) else "none") for el in universe}


def baseline_sim(wh, catalog, base) -> dict:
    """The unchanged warehouse through the same simulator (the reference for change-caused exposure)."""
    st: dict = {}
    for rel, cols in base["raw_schema"].items():
        s = _empty_rel()
        s["order"] = [c for c, _ in cols]
        s["cols"] = {c: {"eff": "same", "type": t} for c, t in cols}
        st[rel] = s
    taint = raw_taint(wh, catalog, None, None)
    for n in base["order"]:
        ml = base["lineage"][n]
        rel = f"{ml['layer']}.{n}"
        if ml["union_inputs"]:
            st[rel], taint[rel] = _union(ml, st, taint)
        else:
            st[rel], taint[rel] = _model(ml, st, taint, base, rel, True)
    return {"state": st, "taint": taint, "charts": {}}


def gate_of(func: dict, prot: dict) -> str:
    for el, c in func.items():
        if c != "benign" and _consumer(el):
            return "block"
    if any(v == "exposed" for v in prot.values()):
        return "block"
    return "pass"


def _consumer(el: str) -> bool:
    kind, ident = el.split(":", 1)
    return kind == "chart" or ident.split(".", 1)[0] in CONSUMER


def checklist(sim: dict, func: dict, prot: dict) -> list[str]:
    items = []
    ra = sim["raw"]
    if ra["status"] == "error":
        items.append(f"loader: {ra['rel']} will not load ({ra['error']}); every descendant is skipped")
    for m, n in sorted(ra.get("renamed", {}).items()):
        items.append(f"rename detected by value fingerprint: {ra['rel']}.{m} -> {n}")
    for n in ra.get("new", []):
        if n not in ra.get("renamed", {}).values():
            items.append(f"new raw column {ra['rel']}.{n}: classify before release")
    for rel, s in sorted(sim["state"].items()):
        if s["status"] == "error" and s["reason"] != "upstream failed" and not rel.startswith("raw."):
            items.append(f"build: {rel} fails ({s['reason']})")
    exp = sorted(el for el, v in prot.items() if v == "exposed")
    if exp:
        items.append("protection: re-apply policies by lineage before release; exposed under name re-apply: "
                     + ", ".join(exp[:12]) + (" ..." if len(exp) > 12 else ""))
    brk = sorted(el for el, c in func.items() if c == "break" and el.startswith("chart:"))
    if brk:
        items.append("dashboards: charts that will fail: " + ", ".join(brk[:12]))
    return items


def downstream(wh: S.Warehouse, base: dict, provider: str) -> list[str]:
    """Element universe of an event: every element of the models downstream of the changed provider, and their
    charts."""
    rels = {wh.models[n].rel for n in R.descendants_of_raw(wh, {f"raw.{provider.lower()}"})}
    out = []
    for el in base["universe"]:
        kind, ident = el.split(":", 1)
        if kind == "chart":
            ch = next(c for c in base["charts"] if c["id"] == ident)
            if ch["rel"] in rels:
                out.append(el)
        else:
            rel = ident if kind == "rel" else ident.rsplit(".", 1)[0]
            if rel in rels:
                out.append(el)
    return out


def protection_report(sim: dict, catalog: dict, base: dict, prot: dict) -> list[str]:
    """What FAULTLINE tells a maintainer about protection for this change."""
    ra = sim["raw"]
    t0 = sim["taint"].get(ra["rel"], {})
    out = []
    for old, new in sorted(ra.get("renamed", {}).items()):
        t = t0.get(new, {})
        kind = "protected" if t.get("prot") else ("row-scope" if t.get("scope") else "unclassified")
        out.append(f"{ra['rel']}.{new} carries the values of {ra['rel']}.{old} ({kind})")
    for n in ra.get("new", []):
        if n not in ra.get("renamed", {}).values() and t0.get(n, {}).get("prot"):
            out.append(f"{ra['rel']}.{n} is a new column classified as protected (name or change notice)")
    post = _exposure(sim["state"], sim["taint"], catalog, base)
    for rel in sorted(post):
        for c, e in sorted(post[rel]["cols"].items()):
            if e:
                out.append(f"{rel}.{c} would be readable by analysts (protected or other-scope values under a "
                           f"name outside the policy lists)")
        if post[rel]["excess"]:
            out.append(f"{rel} would lose its row policy (no column named as a scope column)")
    out.append("name-based policies cover only these protected names: "
               + (", ".join(catalog.get("protected_names") or []) or "(none)")
               + "; scope column names: " + (", ".join(catalog.get("scope_names") or []) or "(none)"))
    n_exp = sum(1 for v in prot.values() if v == "exposed")
    out.append(f"{n_exp} downstream elements predicted exposed if the build is restored as delivered")
    return out


def faultline(wh, catalog, base, ev, universe, base_sim, star=True, use_bi=True) -> dict:
    sim = simulate(wh, catalog, base, ev, star=star, use_bi=use_bi)
    func = functional(sim, base, universe)
    if not use_bi:
        func = {el: ("benign" if el.startswith("chart:") else c) for el, c in func.items()}
    prot = protection(sim, base_sim, catalog, base, universe)
    return {"functional": func, "P1": prot, "gate": gate_of(func, prot), "checklist": checklist(sim, func, prot),
            "report": protection_report(sim, catalog, base, prot),
            "raw": {k: sim["raw"][k] for k in ("status", "error", "renamed", "missing", "new")}}


# ====================================================================== fixed policies
def _changed_raw_cols(ra: dict, base: dict) -> set:
    rel = ra["rel"]
    if ra["status"] == "error":
        return {(rel, c) for c, _ in base["raw_schema"][rel]}
    out = {(rel, c) for c in ra["missing"]}
    btypes = dict(tuple(x) for x in base["raw_schema"][rel])
    for c, v in ra["cols"].items():
        if v["eff"] in ("values", "nulls") or (c in btypes and v["type"] != btypes[c]):
            out.add((rel, c))
    return out


def _lineage_reach(base: dict, seeds: set) -> set:
    reach = set(seeds)
    for n in base["order"]:
        ml = base["lineage"][n]
        rel = f"{ml['layer']}.{n}"
        for col, info in ml["columns"].items():
            if any(tuple(r) in reach for r in info["refs"] + info["cond"]):
                reach.add((rel, col))
    return reach


def _elements_from_cols(cols: set, base: dict, universe: list[str]) -> dict:
    uni = set(universe)
    out = {}
    for rel, col in cols:
        for el in (f"col:{rel}.{col}", f"rel:{rel}"):
            if el in uni:
                out[el] = "break"
    for ch in base["charts"]:
        if f"chart:{ch['id']}" in uni and any((ch["rel"], c) in cols for c in BI.referenced_columns(ch)):
            out[f"chart:{ch['id']}"] = "break"
    return out


def closure(universe: list[str]) -> dict:
    return {el: "break" for el in universe}


def col_lineage(ra: dict, base: dict, universe: list[str]) -> dict:
    return _elements_from_cols(_lineage_reach(base, _changed_raw_cols(ra, base)), base, universe)


def name_match(ev: dict, base: dict, universe: list[str]) -> dict:
    names = {(o.get("column") or "").lower() for o in ev["ops"]}
    cols = set()
    for el in universe:
        if el.startswith("col:"):
            rel, col = el[4:].rsplit(".", 1)
            if col.lower() in names:
                cols.add((rel, col))
    return _elements_from_cols(cols, base, universe)


def fixed_gates(func_by_arm: dict) -> dict:
    out = {"always_block": "block", "always_pass": "pass"}
    out["closure_block"] = "block" if any(_consumer(el) for el in func_by_arm["closure"]) else "pass"
    out["col_lineage_block"] = "block" if any(_consumer(el) for el in func_by_arm["col_lineage"]) else "pass"
    return out


# ====================================================================== deployed practice P2 (lineage policy)
def probe_star(lb, name: str, deps: list[str]) -> list[str]:
    """Inputs whose new columns reach the model's output (select * or union by name): add a probe column to each
    input in the lineage database, re-render, and look for it in the output."""
    out = []
    wh = lb.wh
    for d in deps:
        try:
            lb.e.execute(lb.db, f'ALTER TABLE {d} ADD COLUMN "__fl_probe" integer')
        except pg.SQLError:
            continue
        try:
            rnd = R.render(wh, name, catalog=lb.columns, distinct=lb.distinct)
            lb.e.execute(lb.db, f"DROP TABLE IF EXISTS sec.__fl_probe_out; CREATE TABLE sec.__fl_probe_out AS "
                                f"SELECT * FROM ({rnd.sql}) AS __q LIMIT 0")
            if "__fl_probe" in [c for c, _ in lb.columns("sec.__fl_probe_out")]:
                out.append(d)
        except (pg.SQLError, R.RenderError):
            pass
        finally:
            lb.e.execute(lb.db, f'DROP TABLE IF EXISTS sec.__fl_probe_out; ALTER TABLE {d} DROP COLUMN "__fl_probe"')
    return out


def raw_classification(wh: S.Warehouse, catalog: dict, ev: dict | None) -> dict:
    """P2's raw classification: catalogue; after a change, renamed columns (value fingerprints) keep their class and
    any other new column is quarantined (treated as protected) until a steward classifies it."""
    out = {}
    for pn, pm in catalog["providers"].items():
        rel = f"raw.{pn.lower()}"
        out[rel] = {"protected": {c.lower() for c in pm["protected"]},
                    "scope": {(pm.get("scope_column") or "").lower()} - {""}}
    if ev is None or wh.providers[ev["provider"]].read != "by_name":
        return out
    pn = ev["provider"]
    rel = f"raw.{pn.lower()}"
    bh, brows = D.read_csv(D.files_dir(wh.name) / "base" / f"{pn}.csv")
    nh, nrows = D.read_csv(E.event_files(wh, ev)["path"])
    bl, nl = [h.lower() for h in bh], [h.lower() for h in nh]
    bfp = {bl[i]: _col(brows, i) for i in range(len(bl))}
    for i, n in enumerate(nl):
        if n in bfp:
            continue
        vals = _col(nrows, i)
        src = next((m for m in bl if m not in nl and bfp[m] == vals and any(v != "" for v in vals)), None)
        if src is None:
            out[rel]["protected"].add(n)          # quarantined until a steward classifies it
        elif src in out[rel]["protected"]:
            out[rel]["protected"].add(n)
        elif src in out[rel]["scope"]:
            out[rel]["scope"].add(n)
    return out


def p2_policy(b, raw_class: dict, fallback: dict | None = None, stale: set | None = None) -> dict:
    """Lineage-derived policy on the rebuilt warehouse: deny every column whose values descend from a protected
    column, deny pivot columns keyed by a protected or scope column, row policy on a pass-through scope column.
    Models that were not rebuilt (stale) keep the policy and classification of the last good deploy (fallback =
    {"policy": ..., "taint": ...} of the base)."""
    wh = b.wh
    stale = stale or set()
    fb_pol = (fallback or {}).get("policy") or {}
    fb_taint = {(r, c): k for r, c, k in (fallback or {}).get("taint") or []}
    taint: dict = {}
    for rel, rc in raw_class.items():
        for c in rc["protected"]:
            taint[(rel, c)] = "prot"
        for c in rc["scope"]:
            taint.setdefault((rel, c), "scope")
    rels = b.relations()
    out = {}
    for n in b.order:
        m = wh.models[n]
        if m.rel not in rels:
            continue
        ml = None
        cols = b.columns(m.rel)
        if n not in stale:
            try:
                rnd = R.render(wh, n, catalog=b.columns, distinct=b.distinct)
                ml = L.model_lineage(b.db, rnd.sql, [c for c, _ in cols])
            except (pg.SQLError, R.RenderError):
                ml = None
        if ml is None:
            # not rebuilt or lineage not computable: keep the last good deploy's policy and classification
            for (r, c), k in fb_taint.items():
                if r == m.rel:
                    taint[(r, c)] = k
            if m.layer in S.EXPOSED and m.rel in fb_pol:
                out[m.rel] = fb_pol[m.rel]
            continue
        types = dict(cols)
        deny, rls = [], None
        for c, _ in cols:
            info = ml["columns"].get(c) or {"kind": "expr", "refs": [], "cond": []}
            prot = any(taint.get(tuple(r)) == "prot" for r in info["refs"])
            if prot and tclass(types.get(c, "text")) == "num" and info["kind"] in ("agg", "pivot"):
                prot = False                       # counts/sums over a protected column carry no protected value
            piv = info["kind"] == "pivot" and any(taint.get(tuple(r)) in ("prot", "scope") for r in info["cond"])
            if prot:
                taint[(m.rel, c)] = "prot"
            elif info["kind"] == "pass" and any(taint.get(tuple(r)) == "scope" for r in info["refs"]):
                taint[(m.rel, c)] = "scope"
                rls = rls or c
            if prot or piv:
                deny.append(c)
        if m.layer in S.EXPOSED:
            out[m.rel] = {"kind": rels[m.rel], "allowed": [c for c, _ in cols if c not in deny], "rls": rls}
    b.p2_taint = sorted([r, c, k] for (r, c), k in taint.items() if not r.startswith("raw."))
    return out
