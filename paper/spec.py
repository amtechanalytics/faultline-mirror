"""Warehouse definitions.

A warehouse is a set of provider files (raw zone) plus SQL models in layers (stage, xform, mart, bi) written with a
small dbt-compatible template language (ref, source, config, var, Jinja control flow) and two introspective macros
(fl_union_relations, fl_pivot). Development warehouses (tlc, cms) live in paper/warehouses/<name>/. Held-out
warehouses are dbt projects written by others (jaffle-shop-classic, DAComp-DE projects): their seeds become provider
files and their models are rendered unchanged.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from rh.util import journal

HERE = Path(__file__).resolve().parent
DEV_DIR = HERE / "warehouses"
LAYERS = ("stage", "xform", "mart", "bi")
EXPOSED = ("xform", "mart", "bi")
FOLDER_LAYER = {"stage": "stage", "staging": "stage", "xform": "xform", "intermediate": "xform", "mart": "mart",
                "marts": "mart", "bi": "bi", "reporting": "bi"}
DEFAULT_MAT = {"stage": "view", "xform": "table", "mart": "table", "bi": "view"}
WH_KINDS = ("tlc", "cms", "jaffle", "dacomp")


@dataclass
class Model:
    name: str
    layer: str
    template: str
    path: str                         # path relative to the project (what a maintainer edits)
    materialized: str

    @property
    def rel(self) -> str:
        return f"{self.layer}.{self.name}"


@dataclass
class Provider:
    name: str
    pin: str | None                   # data pin holding the source file (dev) or None (seed inside a project pin)
    read: str = "by_name"             # by_name | positional
    scope: dict | None = None         # {column, prefix} -> row-scope tokens
    protected: list = field(default_factory=list)
    seed_path: str | None = None      # held-out: path of the seed CSV inside the unpacked project
    keys: list = field(default_factory=list)


@dataclass
class Warehouse:
    name: str                         # unique id, e.g. tlc, cms, jaffle, dacomp_ecom_metrics
    kind: str                         # tlc | cms | jaffle | dacomp  (coverage dimension wh_kind)
    role: str                         # dev | heldout
    providers: dict
    models: dict                      # name -> Model
    root: Path                        # project root (models live under root/models)
    keys: list = field(default_factory=list)
    categorical: list = field(default_factory=list)
    drop_columns: list = field(default_factory=list)

    def model(self, name: str) -> Model:
        return self.models[name]


def slug(v: str, n: int = 40) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", str(v)).strip("_").lower()
    return (s or "x")[:n]


def _layer_of(rel_path: Path) -> str:
    parts = rel_path.parts
    if len(parts) > 1 and parts[0].lower() in FOLDER_LAYER:
        return FOLDER_LAYER[parts[0].lower()]
    return "mart"


def _project_materializations(project_yml: dict) -> dict:
    """Folder -> materialization from dbt_project.yml `models:` (supports `materialized` and `+materialized`)."""
    out = {}
    models = (project_yml or {}).get("models") or {}
    for _, cfg in models.items():
        if not isinstance(cfg, dict):
            continue
        base = cfg.get("materialized") or cfg.get("+materialized")
        if base:
            out[""] = base
        for k, v in cfg.items():
            if isinstance(v, dict):
                m = v.get("materialized") or v.get("+materialized")
                if m:
                    out[k.lower()] = m
    return out


_CFG = re.compile(r"config\s*\(([^)]*)\)", re.S)


def _file_materialization(text: str) -> str | None:
    m = _CFG.search(text)
    if not m:
        return None
    mm = re.search(r"materialized\s*=\s*['\"](\w+)['\"]", m.group(1))
    return mm.group(1) if mm else None


def load_models(root: Path, project_mats: dict | None = None) -> dict:
    out = {}
    mdir = root / "models"
    for p in sorted(mdir.rglob("*.sql")):
        rel = p.relative_to(mdir)
        layer = _layer_of(rel)
        text = p.read_text()
        folder = rel.parts[0].lower() if len(rel.parts) > 1 else ""
        mat = (_file_materialization(text) or (project_mats or {}).get(folder) or (project_mats or {}).get("")
               or DEFAULT_MAT[layer])
        mat = "view" if mat == "view" else "table"         # ephemeral/incremental are built as tables here
        name = p.stem
        if name in out:
            raise ValueError(f"duplicate model name {name} in {root}")
        out[name] = Model(name=name, layer=layer, template=text, path=str(Path("models") / rel), materialized=mat)
    return out


def load_dev(name: str) -> Warehouse:
    d = DEV_DIR / name
    spec = yaml.safe_load((d / "warehouse.yaml").read_text())
    provs = {}
    for pn, pc in spec["providers"].items():
        provs[pn] = Provider(name=pn, pin=pc["pin"], read=pc.get("read", "by_name"), scope=pc.get("scope"),
                             protected=list(pc.get("protected") or []), keys=list(pc.get("keys") or []))
    return Warehouse(name=spec["name"], kind=spec["name"], role="dev", providers=provs, models=load_models(d),
                     root=d, keys=list(spec.get("keys") or []), categorical=list(spec.get("categorical") or []),
                     drop_columns=list(spec.get("drop_columns") or []))


# ------------------------------------------------------------------ held-out dbt projects
UNSUPPORTED = re.compile(r"\b(dbt_utils|dbt_expectations|adapter\.|run_query|statement\(|load_result|"
                         r"is_incremental|snapshot|dbt\.[a-z_]+\()", re.I)


def discover_projects(base: Path) -> list[tuple[Path, str]]:
    """Every directory holding a dbt_project.yml, with the project name."""
    out = []
    for p in sorted(base.rglob("dbt_project.yml")):
        if any(part.startswith(".") for part in p.relative_to(base).parts):
            continue
        try:
            y = yaml.safe_load(p.read_text()) or {}
        except Exception:  # noqa: BLE001
            y = {}
        out.append((p.parent, str(y.get("name") or p.parent.name)))
    return out


MAX_DUCKDB_BYTES = 4 << 30


def project_sources(root: Path) -> dict:
    """Source tables shipped with a project: seed CSVs (seeds/**.csv, data/**.csv), else the tables of a DuckDB
    database file shipped in the project. name -> seed_path ("<relpath>" or "duckdb::<relpath>::<schema>.<table>")."""
    out = {}
    for d in ("seeds", "data"):
        if (root / d).exists():
            for p in sorted((root / d).rglob("*.csv")):
                out.setdefault(p.stem, str(p.relative_to(root)))
    if out:
        return out
    dbs = sorted(p for p in root.rglob("*.duckdb") if p.is_file() and p.stat().st_size < MAX_DUCKDB_BYTES)
    if not dbs:
        return out
    try:
        import duckdb
    except ImportError:
        return out
    for db in dbs[:1]:
        con = duckdb.connect(str(db), read_only=True)
        try:
            rows = con.execute("SELECT table_schema, table_name FROM information_schema.tables "
                               "WHERE table_type = 'BASE TABLE' ORDER BY 1, 2").fetchall()
        finally:
            con.close()
        for sch, tbl in rows:
            out.setdefault(tbl, f"duckdb::{db.relative_to(root)}::{sch}.{tbl}")
    return out


def port_reason(root: Path) -> str | None:
    """None when the project can be built by this harness; otherwise why not (the port gate's exclusion reason).
    A project that passes here must still build on PostgreSQL (checked when its base is built)."""
    sources = project_sources(root)
    if not sources:
        return "no shipped source data (no seed CSV files and no readable DuckDB database)"
    models = sorted((root / "models").rglob("*.sql")) if (root / "models").exists() else []
    if not models:
        return "no models"
    if len(models) > 60:
        return f"{len(models)} models (cap 60)"
    for m in models:
        t = m.read_text(errors="ignore")
        if UNSUPPORTED.search(t):
            return f"{m.name}: uses a package macro or adapter call not available here"
        for src in re.findall(r"source\(\s*['\"]\w+['\"]\s*,\s*['\"](\w+)['\"]\s*\)", t):
            if src not in sources:
                return f"{m.name}: source table {src} has no shipped data"
        for ref in re.findall(r"ref\(\s*['\"](\w+)['\"]\s*\)", t):
            if ref not in sources and not any(x.stem == ref for x in models):
                return f"{m.name}: ref('{ref}') is neither a model nor shipped data"
    return None


def load_project(root: Path, kind: str, name: str) -> Warehouse:
    y = yaml.safe_load((root / "dbt_project.yml").read_text()) or {}
    models = load_models(root, _project_materializations(y))
    provs = {}
    for tbl, sp in sorted(project_sources(root).items()):
        if tbl in models:
            continue
        provs[tbl] = Provider(name=tbl, pin=None, read="by_name", seed_path=sp)
    return Warehouse(name=name, kind=kind, role="heldout", providers=provs, models=models, root=root)


def heldout_name(kind: str, project: str) -> str:
    return kind if kind == "jaffle" else f"dacomp_{slug(project, 24)}"


def stable_hash(*parts) -> str:
    return hashlib.sha256("\x1f".join(map(str, parts)).encode()).hexdigest()


def log(msg: str) -> None:
    journal("STUDY", msg)
