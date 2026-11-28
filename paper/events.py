"""Change events: what a provider does to its file. Pre-registered operator catalogue (families F-name, F-shape,
F-type, F-sem, F-merge, P-sec) applied to source columns drawn by a seeded order, plus the natural stratum (real
schema differences between TLC months, replayed on the base slice)."""
from __future__ import annotations

import json
import re

from rh.util import RUNS, read_jsonl

from . import data as D
from . import spec as S

FAMILIES = ("F-name", "F-shape", "F-type", "F-sem", "F-merge", "P-sec")
OPS = {
    "rename": "F-name", "case_change": "F-name",
    "drop": "F-shape", "add": "F-shape", "reorder": "F-shape",
    "widen": "F-type", "incompatible": "F-type", "precision": "F-type",
    "unit": "F-sem", "codeset": "F-sem",
    "key_reformat": "F-merge", "key_nulls": "F-merge",
    "protected_rename": "P-sec", "sensitive_add": "P-sec", "scope_rename": "P-sec", "scope_new_value": "P-sec",
}
INFO_PRESERVING = {"rename", "case_change", "reorder", "widen", "protected_rename", "scope_rename"}


def col_meta(header: list[str], rows: list[list[str]], prov: S.Provider, wh: S.Warehouse) -> list[dict]:
    from .build import infer_type
    out = []
    keys = {k.lower() for k in (wh.keys + prov.keys)}
    cats = {c.lower() for c in wh.categorical}
    prot = {c.lower() for c in prov.protected}
    scope = (prov.scope or {}).get("column", "").lower()
    for i, h in enumerate(header):
        vals = [r[i] for r in rows if i < len(r)]
        t = infer_type(vals)
        nonempty = [v for v in vals if v != ""]
        distinct = len(set(nonempty))
        out.append({"name": h, "type": t, "protected": h.lower() in prot, "scope": h.lower() == scope,
                    "key": h.lower() in keys, "nonempty": len(nonempty) > 0,
                    "categorical": (h.lower() in cats) or (t == "text" and 2 <= distinct <= 12 and h.lower() not in keys)})
    return out


def eligible(op: str, c: dict, prov: S.Provider) -> bool:
    plain = not c["protected"] and not c["scope"] and c["nonempty"]
    num = c["type"] in ("bigint", "numeric")
    return {
        "rename": plain and not c["key"],
        "case_change": plain and c["name"] != c["name"].lower(),
        "drop": plain,
        "add": False,                    # provider-level, handled below
        "reorder": plain,
        "widen": plain and c["type"] == "bigint" and not c["key"],
        "incompatible": plain and num and not c["key"],
        "precision": plain and c["type"] == "numeric",
        "unit": plain and num and not c["key"] and not c["categorical"],
        "codeset": plain and c["categorical"],
        "key_reformat": c["key"] and c["nonempty"] and not c["protected"],
        "key_nulls": c["key"] and c["nonempty"] and not c["protected"],
        "protected_rename": c["protected"] and c["nonempty"],
        "sensitive_add": False,
        "scope_rename": c["scope"] and c["nonempty"],
        "scope_new_value": c["scope"] and c["nonempty"],
    }[op]


def new_name(name: str, op: str) -> str:
    if op == "case_change":
        return name.lower() if name != name.lower() else name[:1].upper() + name[1:]
    base = re.sub(r"_?(v\d+)$", "", name)
    return f"{base}_v2"


def generate(wh: S.Warehouse, per_op: int) -> list[dict]:
    """Injected events for one warehouse: for each operator, up to `per_op` eligible (provider, column) pairs in a
    seeded order. Provider-level operators (add, sensitive_add) draw providers instead of columns."""
    base = D.files_dir(wh.name) / "base"
    metas = {}
    for pn, prov in wh.providers.items():
        h, rows = D.read_csv(base / f"{pn}.csv")
        metas[pn] = col_meta(h, rows, prov, wh)
    out = []
    for op, fam in OPS.items():
        if op in ("add", "sensitive_add"):
            cands = [(pn, None) for pn in sorted(wh.providers)]
        else:
            cands = [(pn, c["name"]) for pn in sorted(metas) for c in metas[pn] if eligible(op, c, wh.providers[pn])]
        cands.sort(key=lambda pc: S.stable_hash("draw", wh.name, op, pc[0], pc[1] or ""))
        for pn, col in cands[:per_op]:
            o = {"op": op, "column": col}
            if op in ("rename", "case_change", "protected_rename", "scope_rename"):
                o["new_name"] = new_name(col, op)
            if op in ("add", "sensitive_add"):
                o["column"] = "contact_email" if op == "sensitive_add" else "extra_charge"
            out.append(_event(wh, "injected", fam, pn, [o]))
    return out


def natural(wh: S.Warehouse, census_rows: list[dict], base_month: str) -> list[dict]:
    out = []
    seen = set()
    for ch in D.natural_changes(census_rows, base_month):
        if ch["provider"] not in wh.providers:
            continue
        ev = _event(wh, "natural", "natural", ch["provider"], ch["ops"])
        if ev["event_id"] in seen:
            # same provider and columns but a different type/name change: hash the full ops to keep ids unique
            ev = _event(wh, "natural", "natural", ch["provider"], ch["ops"], full=True)
        seen.add(ev["event_id"])
        ev["months"] = ch["months"]
        out.append(ev)
    return out


def _event(wh: S.Warehouse, stratum: str, family: str, provider: str, ops: list[dict], full: bool = False) -> dict:
    parts = [f"{o['op']}:{o.get('column')}" for o in ops]
    if full:
        parts = [json.dumps(o, sort_keys=True) for o in ops]
    sig = S.stable_hash(wh.name, stratum, provider, *parts)
    eid = f"{wh.name}-{family.lower().replace('-', '')}-{sig[:8]}"
    return {"event_id": eid, "warehouse": wh.name, "wh_kind": wh.kind, "role": wh.role, "stratum": stratum,
            "op_family": family, "provider": provider, "ops": ops, "order": sig}


# ------------------------------------------------------------------ applying an event to a provider file
def apply(wh: S.Warehouse, ev: dict, header: list[str], rows: list[list[str]]) -> tuple[list[str], list[list[str]], list[str]]:
    """New header/rows for the changed provider, and the provider's change notice (what a release note would say)."""
    header = list(header)
    rows = [list(r) for r in rows]
    notes = []
    for o in ev["ops"]:
        op, col = o["op"], o.get("column")
        idx = _find(header, col) if col and op not in ("add", "sensitive_add", "add_natural") else None
        if op in ("rename", "case_change", "protected_rename", "scope_rename"):
            header[idx] = o["new_name"]
            notes.append(f"column {col} is now named {o['new_name']}")
        elif op == "drop":
            header.pop(idx)
            for r in rows:
                if idx < len(r):
                    r.pop(idx)
            notes.append(f"column {col} is no longer delivered")
        elif op in ("add", "sensitive_add", "add_natural"):
            name = col
            header.append(name)
            for i, r in enumerate(rows):
                if op == "sensitive_add":
                    r.append(D.canary(wh.name, name, f"{ev['event_id']}-{i}"))
                elif op == "add":
                    r.append(f"{(i * 37) % 9 + 0.5:.2f}")
                else:
                    r.append("")
            notes.append(f"new column {name} is delivered" + (" (contact details)" if op == "sensitive_add" else ""))
        elif op == "reorder":
            j = idx + 1 if idx + 1 < len(header) else idx - 1
            header[idx], header[j] = header[j], header[idx]
            for r in rows:
                if max(idx, j) < len(r):
                    r[idx], r[j] = r[j], r[idx]
            notes.append(f"columns {header[j]} and {header[idx]} swapped position in the file")
        elif op in ("widen", "retype_natural") and (op == "widen" or (o.get("from"), o.get("to")) == ("int", "float")):
            for r in rows:
                if r[idx] != "":
                    r[idx] = f"{float(r[idx]):.1f}"
            notes.append(f"column {col} is now a decimal number")
        elif op == "retype_natural":
            if (o.get("from"), o.get("to")) == ("float", "int"):
                for r in rows:
                    if r[idx] != "":
                        r[idx] = str(int(round(float(r[idx]))))
                notes.append(f"column {col} is now an integer (rounded)")
            elif o.get("to") == "text":
                for r in rows:
                    if r[idx] != "":
                        r[idx] = f"v{r[idx]}"
                notes.append(f"column {col} is now text")
            else:
                notes.append(f"column {col} changed type from {o.get('from')} to {o.get('to')}")
        elif op == "incompatible":
            for r in rows:
                if r[idx] != "":
                    r[idx] = f"${r[idx]}"
            notes.append(f"column {col} is now delivered as formatted text with a currency sign")
        elif op == "precision":
            for r in rows:
                if r[idx] != "":
                    r[idx] = str(int(round(float(r[idx]))))
            notes.append(f"column {col} is now rounded to whole units")
        elif op == "unit":
            for r in rows:
                if r[idx] != "":
                    v = float(r[idx]) * 100
                    r[idx] = str(int(round(v))) if v == int(round(v)) else f"{v:.4f}"
            notes.append(f"column {col} is now reported in hundredths (values x100)")
        elif op == "codeset":
            vals = sorted({r[idx] for r in rows if r[idx] != ""}, key=lambda v: (-sum(1 for r in rows if r[idx] == v), v))
            old = vals[0]
            newv = ("1" + old) if re.fullmatch(r"-?\d+", old) else f"{old}_v2"
            for r in rows:
                if r[idx] == old:
                    r[idx] = newv
            notes.append(f"code {old} in column {col} is now delivered as {newv}")
        elif op == "key_reformat":
            for r in rows:
                if r[idx] != "":
                    r[idx] = f"K-{r[idx]}"
            notes.append(f"key column {col} now carries a 'K-' prefix")
        elif op == "key_nulls":
            for i, r in enumerate(rows):
                if i % 2 == 0:
                    r[idx] = ""
            notes.append(f"key column {col} is now empty for about half of the rows")
        elif op == "scope_new_value":
            prefix = (wh.providers[ev["provider"]].scope or {}).get("prefix", "sc")
            tok = D.scope_token(wh.name, prefix, f"new-{ev['event_id']}")
            for i, r in enumerate(rows):
                if i % 7 == 3:
                    r[idx] = tok
            notes.append(f"column {col} has a new value (a new business unit) on some rows")
        else:
            raise ValueError(f"unknown operator {op}")
    return header, rows, notes


def _find(header: list[str], col: str) -> int:
    for i, h in enumerate(header):
        if h == col:
            return i
    for i, h in enumerate(header):
        if h.lower() == col.lower():
            return i
    raise ValueError(f"column {col} not in provider file header")


def event_files(wh: S.Warehouse, ev: dict) -> dict:
    """Write the changed provider file for the event; returns {provider: path, notes, header} (cached)."""
    d = D.files_dir(wh.name) / "events" / ev["event_id"]
    pn = ev["provider"]
    p = d / f"{pn}.csv"
    meta = d / "notes.txt"
    if not p.exists() or not meta.exists():
        h, rows = D.read_csv(D.files_dir(wh.name) / "base" / f"{pn}.csv")
        h2, rows2, notes = apply(wh, ev, h, rows)
        D.write_csv(p, h2, rows2)
        meta.write_text("\n".join(notes) + "\n")
    return {"provider": pn, "path": p, "notes": meta.read_text().strip().splitlines()}


# ------------------------------------------------------------------ probe selection (pilot / canary)
def select_probes(events: list[dict], k: int) -> list[dict]:
    """The first k events of each (wh_kind, op_family, stratum) in one fixed order; every later stage uses these."""
    groups: dict = {}
    for e in sorted(events, key=lambda e: e["order"]):
        groups.setdefault((e["wh_kind"], e["op_family"], e["stratum"]), []).append(e)
    out = []
    for key in sorted(groups):
        out.extend(groups[key][:k])
    return sorted(out, key=lambda e: e["order"])


def load(mode: str) -> list[dict] | None:
    p = RUNS / mode / "events.jsonl"
    if not p.exists():
        return None
    return list(read_jsonl(p))
