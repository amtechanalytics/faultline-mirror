"""The warehouses of the study: development warehouses (tlc, cms) and held-out dbt projects written by others
(jaffle-shop-classic, DAComp-DE projects that pass the port gate)."""
from __future__ import annotations

import csv
from pathlib import Path

from rh import datapins
from rh.util import RUNS, read_json, write_json

from . import spec as S

DEV = ("tlc", "cms")
DACOMP_MAX = 6                       # seeded draw of at most this many DAComp-DE projects that pass the port gate
GATE = RUNS / "shared" / "port_gate.json"
ID_LIKE = ("id",)


def is_fixture(cfg) -> bool:
    return all(str(p.get("url", "")).startswith("file://") for p in cfg.pins)


def _keys_from_seeds(wh: S.Warehouse) -> None:
    """Held-out projects declare no keys: a seed column named id or ending in _id is a key (fixed rule)."""
    from . import data as D
    for prov in wh.providers.values():
        with open(D.source_path(wh, prov), newline="", encoding="utf-8") as f:
            header = next(csv.reader(f), [])
        prov.keys = [h for h in header if h.lower() == "id" or h.lower().endswith("_id")]


def _project_root(pin: str) -> Path:
    base = datapins.path(pin)
    return base


_CACHE: dict = {}


def load_all() -> list[S.Warehouse]:
    if "all" not in _CACHE:
        _CACHE["all"] = _load_all()
    return _CACHE["all"]


def _load_all() -> list[S.Warehouse]:
    """Every warehouse of the study, in a fixed order (DAComp-DE pipelines in the seeded draw order); the first half
    of the port gate is written to runs/shared/port_gate.json, the build half by the warehouses stage."""
    from . import dacomp as DC
    out = [S.load_dev(n) for n in DEV]
    gate = {"jaffle": [], "dacomp": [], "decided": None}
    base = _project_root("jaffle")
    for root, name in S.discover_projects(base):
        reason = S.port_reason(root)
        gate["jaffle"].append({"project": name, "path": str(root.relative_to(base)), "ported": reason is None,
                               "reason": reason or ""})
        if reason is None:
            wh = S.load_project(root, "jaffle", S.heldout_name("jaffle", name))
            _keys_from_seeds(wh)
            out.append(wh)
    base = _project_root("dacomp_de")
    passing = []
    for root, dom in DC.discover(base):
        reason = DC.port_reason(root)
        gate["dacomp"].append({"project": dom, "path": str(root.relative_to(base)), "ported": reason is None,
                               "reason": reason or ""})
        if reason is None:
            passing.append((root, dom))
    for root, dom in sorted(passing, key=lambda rd: S.stable_hash("dacomp-draw", rd[1])):
        wh = DC.load(root, S.heldout_name("dacomp", dom))
        _keys_from_seeds(wh)
        out.append(wh)
    gate["decided"] = ("held-out candidates: jaffle + %d DAComp-DE pipelines in seeded draw order; at most %d enter "
                       "(build half of the gate in build_failed / entered)" % (len(passing), DACOMP_MAX))
    old = read_json(GATE, default=None) or {}
    for k in ("build_failed", "entered"):
        gate[k] = old.get(k, [])
    if old != gate:
        write_json(GATE, gate)
    return out


def by_name() -> dict:
    return {w.name: w for w in load_all()}


def exclude_unbuilt(name: str, reason: str) -> None:
    """Build half of the port gate: a held-out warehouse that ports but does not build (enough) is excluded."""
    _note("build_failed", name, reason)


def note_entered(name: str, detail: str) -> None:
    _note("entered", name, detail)


def _note(key: str, name: str, reason: str) -> None:
    gate = read_json(GATE, default={}) or {}
    gate.setdefault(key, [])
    if not any(x["warehouse"] == name for x in gate[key]):
        gate[key].append({"warehouse": name, "reason": reason[:300]})
        gate[key].sort(key=lambda x: x["warehouse"])
    write_json(GATE, gate)
