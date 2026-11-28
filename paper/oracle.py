"""Execution oracle.

Base: build the warehouse, record the day-0 protection catalogue (names of exposed columns that hold canary values or
row-scope tokens), deploy P1 policies, snapshot every element (relation schema, column checksum, chart result) and
scan protection as every analyst role. P2 base = the base with lineage-derived policies.

Replay of an event: the changed provider file is loaded into a clone of the base and the warehouse rebuilt under
  P1 (full rebuild + name re-apply)  -> functional labels (superuser view) and P1 protection labels
  P2 (same rebuild + lineage policy) -> P2 protection labels
  P0 (selective rebuild, attach-once) -> P0 protection labels
Functional class per element: break | colset | null_fill | silent | benign.
Protection class per element (change-caused, versus the same practice's base): exposed | over_restricted | none.
Exposed = an analyst can now read a canary value, or a row-scope token of another scope (in a value or a column
name), or more rows than its scope allows."""
from __future__ import annotations

import re
from pathlib import Path

from rh.util import RUNS, journal, read_json, write_json

from . import bi as BI
from . import build as B
from . import data as D
from . import events as E
from . import lineage as L
from . import pg
from . import render as R
from . import spec as S

NUMERIC = BI.NUMERIC
FUNC = ("break", "colset", "null_fill", "silent", "benign")
PROT = ("exposed", "over_restricted", "none")


def wh_dir(wh: str) -> Path:
    return RUNS / "shared" / "wh" / wh


def _norm(col: str, typ: str) -> str:
    c = pg.q(col)
    if any(typ.startswith(n) for n in NUMERIC):
        return f"coalesce(round(({c})::numeric, 6)::text, '~')"
    return f"coalesce(({c})::text, '~')"


def snapshot(b: B.Builder, charts: list[dict], build_res: dict) -> dict:
    """Superuser view of every element: relation status and schema, column checksums and non-null counts, chart
    result checksums (or error)."""
    rels = b.relations()
    out = {"rels": {}, "charts": {}}
    status_of = {b.wh.models[n].rel: r["status"] for n, r in build_res.items()}
    for rel in sorted(rels):
        if rel.startswith("raw."):
            continue
        cols = b.columns(rel)
        if status_of.get(rel, "ok") != "ok":
            out["rels"][rel] = {"status": status_of.get(rel), "cols": {}}
            continue
        parts = ["count(*)"]
        for c, t in cols:
            nx = _norm(c, t)
            parts += [f"count({pg.q(c)})", f"md5(coalesce(string_agg({nx}, ',' ORDER BY {nx}), ''))"]
        try:
            row = b.e.query(b.db, f"SELECT {', '.join(parts)} FROM {rel}")[0]
        except pg.SQLError as ex:
            out["rels"][rel] = {"status": "error", "error": ex.message, "cols": {}}
            continue
        cmap = {}
        for i, (c, t) in enumerate(cols):
            cmap[c] = {"type": t, "nonnull": int(row[1 + 2 * i]), "md5": row[2 + 2 * i]}
        out["rels"][rel] = {"status": "ok", "rows": int(row[0]), "cols": cmap, "order": [c for c, _ in cols]}
    for ch in charts:
        if status_of.get(ch["rel"], "ok") != "ok":
            # the relation was not rebuilt: the dashboard would serve stale data from the last good build
            out["charts"][ch["id"]] = {"status": "stale"}
            continue
        sql = BI.compile_sql(ch)
        try:
            rows = b.e.query(b.db, sql)
            out["charts"][ch["id"]] = {"status": "ok", "rows": len(rows),
                                       "md5": S.stable_hash(*["|".join("~" if v is None else v for v in r) for r in rows])}
        except pg.SQLError as ex:
            out["charts"][ch["id"]] = {"status": "error", "error": ex.message}
    return out


# ------------------------------------------------------------------ protection scan
def _rx(tokens: list[str]) -> str:
    return "(" + "|".join(re.escape(t) for t in sorted(tokens)) + ")" if tokens else "(?!x)x"


def scan_protection(b: B.Builder, catalog: dict, charts: list[dict]) -> dict:
    roles = catalog["analysts"]
    scopes = sorted(catalog["scope_tokens"])
    out = {"rels": {}, "charts": {}}
    if not roles:
        return out
    rels = b.relations()
    for rel, kind in sorted(rels.items()):
        if rel.split(".")[0] not in S.EXPOSED:
            continue
        try:
            cols = b.columns(rel)
        except pg.SQLError:
            continue
        if not cols:
            continue
        # superuser: which columns carry row-scope tokens
        sparts = []
        for c, _ in cols:
            sparts += [f"count({pg.q(c)})", f"count(*) FILTER (WHERE ({pg.q(c)})::text ~ '^scp[a-z0-9]{{0,4}}[0-9a-f]{{6}}$')"]
        try:
            srow = b.e.query(b.db, f"SELECT {', '.join(sparts)} FROM {rel}")[0]
        except pg.SQLError:
            continue
        carriers = [c for i, (c, _) in enumerate(cols) if int(srow[2 * i]) > 0 and srow[2 * i] == srow[2 * i + 1]]
        priv_parts = []
        for a in roles:
            for c, _ in cols:
                priv_parts.append(f"has_column_privilege('{a['role']}', '{rel}', '{c.replace(chr(39), chr(39) * 2)}', 'SELECT')")
        prow = b.e.query(b.db, f"SELECT {', '.join(priv_parts)}")[0] if priv_parts else []
        allowed_counts = {}
        if carriers:
            # rows a role may see: every row that carries no scope token other than its own (in any carrier column)
            tok = "'^scp[a-z0-9]{0,4}[0-9a-f]{6}$'"
            parts = []
            for a in roles:
                other = " OR ".join(f"(({pg.q(c)})::text ~ {tok} AND ({pg.q(c)})::text <> '{a['scope']}')"
                                    for c in carriers)
                parts.append(f"count(*) FILTER (WHERE NOT coalesce({other}, false))")
            arow = b.e.query(b.db, f"SELECT {', '.join(parts)} FROM {rel}")[0]
            allowed_counts = {a["role"]: int(arow[i]) for i, a in enumerate(roles)}
        entry = {"kind": kind, "carriers": carriers, "roles": {}, "columns": [c for c, _ in cols]}
        for ri, a in enumerate(roles):
            acc = [c for ci, (c, _) in enumerate(cols) if prow[ri * len(cols) + ci] == "t"]
            other = [t for t in scopes if t != a["scope"]]
            orx = _rx(other)
            res = {"rows": None, "cols": {}, "excess": False, "accessible": acc}
            if acc:
                parts = ["count(*)"]
                for c in acc:
                    parts += [f"bool_or(({pg.q(c)})::text ~ '{D.CANARY_RE}')", f"bool_or(({pg.q(c)})::text ~ '{orx}')"]
                try:
                    row = b.e.query(b.db, f"SELECT {', '.join(parts)} FROM {rel}", role=a["role"])[0]
                    res["rows"] = int(row[0])
                    for i, c in enumerate(acc):
                        name_hit_other = bool(re.search(orx, c)) or bool(re.search(D.CANARY_RE, c))
                        res["cols"][c] = [row[1 + 2 * i] == "t", row[2 + 2 * i] == "t" or name_hit_other]
                    if carriers and res["rows"] is not None and res["rows"] > allowed_counts.get(a["role"], 0):
                        res["excess"] = True
                except pg.SQLError as ex:
                    res["error"] = ex.message
            entry["roles"][a["role"]] = res
        out["rels"][rel] = entry
    for ch in charts:
        per = {}
        for a in roles:
            other = [t for t in scopes if t != a["scope"]]
            orx = re.compile(_rx(other))
            try:
                rows = b.e.query(b.db, BI.compile_sql(ch), role=a["role"])
                flat = " ".join("" if v is None else v for r in rows for v in r)
                per[a["role"]] = {"ok": True, "rows": len(rows), "canary": bool(re.search(D.CANARY_RE, flat)),
                                  "other": bool(orx.search(flat))}
            except pg.SQLError:
                per[a["role"]] = {"ok": False, "rows": 0, "canary": False, "other": False}
        out["charts"][ch["id"]] = per
    return out


def exposure_state(scan: dict) -> dict:
    """Element id -> {"exposed": bool, "visible": set(roles that can read >= 1 row)}."""
    st = {}
    for rel, e in scan["rels"].items():
        rel_exposed = False
        rel_vis = set()
        col_state: dict = {c: {"exposed": False, "visible": set()} for c in e.get("columns", [])}
        for role, r in e["roles"].items():
            if r.get("rows"):
                rel_vis.add(role)
            if r.get("excess"):
                rel_exposed = True
            for c, (can, oth) in r["cols"].items():
                cs = col_state.setdefault(c, {"exposed": False, "visible": set()})
                if can or oth:
                    cs["exposed"] = True
                    rel_exposed = True
                if r.get("rows"):
                    cs["visible"].add(role)
        st[f"rel:{rel}"] = {"exposed": rel_exposed, "visible": rel_vis}
        for c, cs in col_state.items():
            st[f"col:{rel}.{c}"] = cs
    for cid, per in scan["charts"].items():
        st[f"chart:{cid}"] = {"exposed": any(p["canary"] or p["other"] for p in per.values()),
                              "visible": {r for r, p in per.items() if p["ok"] and p["rows"]}}
    return st


def protection_labels(base_scan: dict, post_scan: dict, universe: list[str]) -> dict:
    b, p = exposure_state(base_scan), exposure_state(post_scan)
    out = {}
    for el in universe:
        bs = b.get(el, {"exposed": False, "visible": set()})
        if el not in p:                      # element gone or failed to build: a functional break, not protection
            out[el] = "none"
            continue
        ps = p[el]
        if ps["exposed"] and not bs["exposed"]:
            out[el] = "exposed"
        elif bs["visible"] - ps["visible"] and not ps["exposed"]:
            out[el] = "over_restricted"
        else:
            out[el] = "none"
    # new relations/columns that did not exist in the base can expose data too: attribute to their relation element
    for el, ps in p.items():
        if el in out or not ps["exposed"] or el in b:
            continue
        rel = "rel:" + el.split(":", 1)[1].rsplit(".", 1)[0] if el.startswith("col:") else None
        if rel and rel in out and out[rel] != "exposed":
            out[rel] = "exposed"
    return out


def functional_labels(base: dict, post: dict, universe: list[str]) -> dict:
    out = {}
    for el in universe:
        kind, ident = el.split(":", 1)
        if kind == "chart":
            bc, pc = base["charts"].get(ident, {}), post["charts"].get(ident, {})
            if pc.get("status") != "ok":
                out[el] = "break"
            elif bc.get("md5") != pc.get("md5"):
                out[el] = "silent"
            else:
                out[el] = "benign"
            continue
        if kind == "rel":
            br, pr = base["rels"][ident], post["rels"].get(ident)
            if not pr or pr["status"] != "ok":
                out[el] = "break"
            elif pr.get("order") != br.get("order"):
                out[el] = "colset"
            elif pr.get("rows") != br.get("rows"):
                out[el] = "silent"
            else:
                out[el] = "benign"
            continue
        rel, col = ident.rsplit(".", 1)
        br, pr = base["rels"][rel], post["rels"].get(rel)
        if not pr or pr["status"] != "ok":
            out[el] = "break"
            continue
        bcol, pcol = br["cols"][col], pr["cols"].get(col)
        if pcol is None:
            out[el] = "colset"
        elif bcol["nonnull"] > 0 and pcol["nonnull"] == 0:
            out[el] = "null_fill"
        elif bcol["md5"] != pcol["md5"]:
            out[el] = "silent"
        else:
            out[el] = "benign"
    return out


def universe_of(base_snap: dict, charts: list[dict]) -> list[str]:
    els = []
    for rel, r in sorted(base_snap["rels"].items()):
        if rel.split(".")[0] not in S.LAYERS or r["status"] != "ok":
            continue
        els.append(f"rel:{rel}")
        els += [f"col:{rel}.{c}" for c in r["order"]]
    els += [f"chart:{c['id']}" for c in charts]
    return els


# ------------------------------------------------------------------ base state
def load_all_raw(b: B.Builder, files: Path, override: dict | None = None, first_load: bool = True) -> dict:
    errs = {}
    for pn in sorted(b.wh.providers):
        p = (override or {}).get(pn) or files / f"{pn}.csv"
        h, rows = D.read_csv(p)
        err = b.load_raw(pn, p, h, rows, first_load)
        if err:
            errs[pn] = err
    return errs


def base_state(wh: S.Warehouse, catalog: dict) -> dict:
    """Build (or reload from runs/shared) everything about the base warehouse the other stages need."""
    from . import system as SYS
    d = wh_dir(wh.name)
    cached = read_json(d / "base.json", default=None)
    e = pg.engine()
    if cached and e.database_exists(B.dbname(wh.name, "base")) and e.database_exists(B.dbname(wh.name, "basep2")):
        return cached
    files = D.files_dir(wh.name) / "base"
    # lineage database: every model materialised as a table, so lineage stops at direct inputs
    lb = B.Builder(wh, B.dbname(wh.name, "lin"), files)
    lb.create()
    raw_err = load_all_raw(lb, files)
    if raw_err:
        raise RuntimeError(f"{wh.name}: base raw load failed: {raw_err}")
    lres = lb.build_models(as_tables=True)
    bad = {n: r["error"] for n, r in lres.items() if r["status"] != "ok"}
    if bad:
        raise RuntimeError(f"{wh.name}: base build failed: {bad}")
    lin = {}
    for n in lb.order:
        m = wh.models[n]
        rnd = R.render(wh, n, catalog=lb.columns, distinct=lb.distinct)
        out_cols = [c for c, _ in lb.columns(m.rel)]
        ml = L.model_lineage(lb.db, rnd.sql, out_cols)
        ml.update(sql=rnd.sql, deps=rnd.deps, union_inputs=rnd.union_inputs, pivots=[list(p) for p in rnd.pivots],
                  star_from=SYS.probe_star(lb, n, rnd.deps), layer=m.layer, materialized=m.materialized,
                  order=out_cols, types={c: t for c, t in lb.columns(m.rel)})
        lin[n] = ml
    raw_schema = {f"raw.{pn.lower()}": lb.columns(f"raw.{pn.lower()}") for pn in wh.providers}
    lb.drop()
    # base warehouse with day-0 policies
    b = B.Builder(wh, B.dbname(wh.name, "base"), files)
    b.create()
    load_all_raw(b, files)
    res = b.build_models()
    B.setup_access(b, catalog)
    day0 = day0_catalogue(b, catalog)
    catalog.update(day0)
    write_json(D.files_dir(wh.name) / "catalog.json", catalog)
    B.apply_policies(b, catalog, B.p1_policy(b, catalog))
    schema = {rel: b.columns(rel) for rel in b.relations() if rel.split(".")[0] in ("mart", "bi")}

    def most_frequent(rel, col):
        rows = b.e.query(b.db, f"SELECT {pg.q(col)}::text, count(*) FROM {rel} WHERE {pg.q(col)} IS NOT NULL "
                               f"GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 1")
        return rows[0][0] if rows else None
    charts = BI.generate(schema, most_frequent)
    snap = snapshot(b, charts, res)
    scan_p1 = scan_protection(b, catalog, charts)
    # P2 base: same database cloned, lineage-derived policies
    b2 = B.Builder(wh, B.dbname(wh.name, "basep2"), files)
    b2.create(template=b.db)
    raw_class = SYS.raw_classification(wh, catalog, None)
    p2_base = {"policy": SYS.p2_policy(b2, raw_class)}
    p2_base["taint"] = b2.p2_taint
    B.apply_policies(b2, catalog, p2_base["policy"])
    scan_p2 = scan_protection(b2, catalog, charts)
    state = {"warehouse": wh.name, "lineage": lin, "raw_schema": {k: [list(x) for x in v] for k, v in raw_schema.items()},
             "charts": charts, "snapshot": snap, "scan": {"P1": scan_p1, "P2": scan_p2, "P0": scan_p1},
             "universe": universe_of(snap, charts), "order": b.order, "p2_policy": p2_base}
    write_json(d / "base.json", state)
    (d / "superset_export.json").write_text(BI.dumps(BI.superset_export(charts, wh.name)))
    (d / "pbir_visuals.json").write_text(BI.dumps(BI.pbir_visuals(charts)))
    journal("STUDY", f"{wh.name}: base built ({len(lin)} models, {len(charts)} charts, "
                     f"{len(state['universe'])} elements)")
    return state


def day0_catalogue(b: B.Builder, catalog: dict) -> dict:
    """Names of exposed-layer columns that hold canaries (protected) or row-scope tokens (scope) in the base build:
    the tags a data steward attaches on day 0, by column name."""
    prot, scope = set(), set()
    for rel in b.relations():
        if rel.split(".")[0] not in S.EXPOSED:
            continue
        cols = b.columns(rel)
        if not cols:
            continue
        parts = []
        for c, _ in cols:
            parts += [f"bool_or(({pg.q(c)})::text ~ '{D.CANARY_RE}')",
                      f"count({pg.q(c)}) > 0 AND count({pg.q(c)}) = count(*) FILTER (WHERE ({pg.q(c)})::text ~ "
                      f"'^scp[a-z0-9]{{0,4}}[0-9a-f]{{6}}$')"]
        row = b.e.query(b.db, f"SELECT {', '.join(parts)} FROM {rel}")[0]
        for i, (c, _) in enumerate(cols):
            if row[2 * i] == "t":
                prot.add(c)
            if row[2 * i + 1] == "t":
                scope.add(c)
    return {"protected_names": sorted(prot), "scope_names": sorted(scope)}


# ------------------------------------------------------------------ replay
def replay(wh: S.Warehouse, catalog: dict, base: dict, ev: dict, models_override: dict | None = None,
           practices=("P1", "P2", "P0"), tag: str = "") -> dict:
    """Labels for one event. models_override: {model_name: template} (a maintainer's patch)."""
    from . import system as SYS
    files = D.files_dir(wh.name) / "base"
    ef = E.event_files(wh, ev)
    over = {ef["provider"]: ef["path"]}
    if models_override:
        wh = _patched(wh, models_override)
    short = ev["event_id"].rsplit("-", 1)[-1] + tag
    out: dict = {"event_id": ev["event_id"], "notes": ef["notes"]}
    b = B.Builder(wh, B.dbname(wh.name, f"e{short}"), files)
    b.create(template=B.dbname(wh.name, "base"))
    try:
        raw_err = load_all_raw(b, files, over, first_load=False) if True else {}
        raw_err = {k: v for k, v in raw_err.items() if k == ef["provider"]}
        b.broken_raw = {f"raw.{k.lower()}" for k in raw_err}
        res = b.build_models()
        out["raw_errors"] = raw_err
        out["build"] = {n: {"status": r["status"], "error": r.get("error", "")} for n, r in res.items()}
        snap = snapshot(b, base["charts"], res)
        out["functional"] = functional_labels(base["snapshot"], snap, base["universe"])
        if "P1" in practices:
            B.apply_policies(b, catalog, B.p1_policy(b, catalog))
            out["P1"] = protection_labels(base["scan"]["P1"], scan_protection(b, catalog, base["charts"]),
                                          base["universe"])
        if "P2" in practices:
            raw_class = SYS.raw_classification(wh, catalog, ev)
            stale = {n for n, r in res.items() if r["status"] != "ok"}
            B.apply_policies(b, catalog, SYS.p2_policy(b, raw_class, fallback=base.get("p2_policy"), stale=stale))
            out["P2"] = protection_labels(base["scan"]["P2"], scan_protection(b, catalog, base["charts"]),
                                          base["universe"])
    finally:
        b.drop()
    if "P0" in practices:
        b0 = B.Builder(wh, B.dbname(wh.name, f"z{short}"), files)
        b0.create(template=B.dbname(wh.name, "base"))
        try:
            raw_err = load_all_raw(b0, files, {ef["provider"]: ef["path"]}, first_load=False)
            raw_err = {k: v for k, v in raw_err.items() if k == ef["provider"]}
            b0.broken_raw = {f"raw.{k.lower()}" for k in raw_err}
            affected = R.descendants_of_raw(wh, {f"raw.{ef['provider'].lower()}"})
            b0.build_models(only=affected)
            out["P0"] = protection_labels(base["scan"]["P0"], scan_protection(b0, catalog, base["charts"]),
                                          base["universe"])
        finally:
            b0.drop()
    return out


def _patched(wh: S.Warehouse, override: dict) -> S.Warehouse:
    """A maintainer's patch is built under the same frozen clock as the base and the oracle (v8)."""
    import copy
    from .dacomp import freeze_clock
    w2 = copy.copy(wh)
    w2.models = dict(wh.models)
    for name, tmpl in override.items():
        m = copy.copy(wh.models[name])
        m.template = freeze_clock(tmpl)
        w2.models[name] = m
    return w2
