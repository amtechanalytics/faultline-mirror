"""Build a warehouse into a PostgreSQL database and deploy access policies.

Raw zone: each provider file is loaded into raw.<provider>.
  by_name     the table is recreated from the file header (names lower-cased, types inferred from the values),
              as schema-on-read loaders do; a renamed or added column therefore reaches the raw table;
  positional  the raw table keeps its contract (columns and types fixed at first load) and the file is read by
              position, header ignored; a column-count or type mismatch fails the load.
Models are built in dependency order, as dbt does: tables with CREATE TABLE AS, views WITH (security_invoker).
A failing model is an error; its descendants are skipped.

Deployment practices (who may read what in the exposed layers xform, mart, bi):
  P0 attach-once   policies applied at the first deploy; after a change only the affected models are rebuilt and
                   they inherit the schema's default privileges (SELECT for every analyst, no row policy);
  P1 name-reapply  full rebuild, then masks and row policies re-applied by column NAME from the day-0 catalogue
                   (the common post-hook practice);
  P2 lineage       full rebuild, then protection derived from column lineage of the rebuilt warehouse (FAULTLINE).
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

from . import pg
from . import render as R
from .spec import EXPOSED, LAYERS, Warehouse

_CLONE_LOCK = threading.Lock()
COMPAT_SQL = (Path(__file__).resolve().parent / "pgcompat.sql").read_text()   # DuckDB functions (held-out port)
INT_RE = re.compile(r"-?\d{1,18}")
NUM_RE = re.compile(r"-?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?")
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
BOOL_RE = re.compile(r"(?i)true|false")


def infer_type(values: list[str]) -> str:
    vals = [v for v in values if v != ""]
    if not vals:
        return "text"
    for rx, t in ((INT_RE, "bigint"), (NUM_RE, "numeric"), (TS_RE, "timestamp"), (DATE_RE, "date"),
                  (BOOL_RE, "boolean")):
        if all(rx.fullmatch(v) for v in vals):
            return t
    return "text"


def dbname(wh: str, tag: str) -> str:
    return ("fl_" + re.sub(r"[^a-z0-9_]", "_", f"{wh}_{tag}".lower()))[:60]


class Builder:
    def __init__(self, wh: Warehouse, db: str, files: Path):
        self.wh, self.db, self.files = wh, db, files
        self.e = pg.engine()
        self.order = R.topo(wh)

    # ------------------------------------------------------------------ databases
    def create(self, template: str | None = None, fresh: bool = True) -> None:
        with _CLONE_LOCK:
            if fresh:
                self.e.execute("postgres", f"DROP DATABASE IF EXISTS {self.db} WITH (FORCE)")
            self.e.execute("postgres", f"CREATE DATABASE {self.db}" + (f" TEMPLATE {template}" if template else ""))
        if not template:
            self.e.execute(self.db, "; ".join(f"CREATE SCHEMA {s}" for s in ("raw", *LAYERS, "sec")))
            self.e.execute(self.db, COMPAT_SQL)

    def drop(self) -> None:
        with _CLONE_LOCK:
            self.e.execute("postgres", f"DROP DATABASE IF EXISTS {self.db} WITH (FORCE)")

    # ------------------------------------------------------------------ catalogue helpers
    def columns(self, rel: str) -> list[tuple[str, str]]:
        s, n = rel.split(".", 1)
        rows = self.e.query(self.db, "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                            f"JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace ns ON ns.oid = c.relnamespace "
                            f"WHERE ns.nspname = '{s}' AND c.relname = '{n}' AND a.attnum > 0 AND NOT a.attisdropped "
                            "ORDER BY a.attnum")
        return [(r[0], r[1]) for r in rows]

    def distinct(self, rel: str, column: str) -> list[str]:
        rows = self.e.query(self.db, f"SELECT DISTINCT {column}::text FROM {rel} WHERE {column} IS NOT NULL ORDER BY 1")
        return [r[0] for r in rows]

    def relations(self) -> dict:
        """rel id -> 'table'|'view' for every relation of the layer schemas."""
        rows = self.e.query(self.db, "SELECT ns.nspname || '.' || c.relname, c.relkind FROM pg_class c JOIN "
                            "pg_namespace ns ON ns.oid = c.relnamespace WHERE ns.nspname IN "
                            f"({','.join(repr(s) for s in ('raw', *LAYERS))}) AND c.relkind IN ('r','v') ORDER BY 1")
        return {r[0]: ("view" if r[1] == "v" else "table") for r in rows}

    # ------------------------------------------------------------------ raw zone
    def load_raw(self, provider: str, path: Path, header: list[str], rows: list[list[str]],
                 first_load: bool) -> str | None:
        """Load one provider file. Returns None on success or the load error."""
        prov = self.wh.providers[provider]
        rel = f"raw.{provider.lower()}"
        try:
            if prov.read == "positional" and not first_load:
                contract = [c for c, _ in self.columns(rel)]
                self.e.execute(self.db, f"TRUNCATE {rel}")
                self.e.copy_csv(self.db, rel, path, contract)
                return None
            names = [h.strip().lower() for h in header]
            if len(set(names)) != len(names):
                dup = sorted({n for n in names if names.count(n) > 1})
                raise pg.SQLError(f"duplicate column names after normalisation: {dup}")
            cols = []
            for i, n in enumerate(names):
                t = infer_type([r[i] if i < len(r) else "" for r in rows])
                cols.append(f"{pg.q(n)} {t}")
            self.e.execute(self.db, f"DROP TABLE IF EXISTS {rel} CASCADE; CREATE TABLE {rel} ({', '.join(cols)})")
            self.e.copy_csv(self.db, rel, path, names)
            return None
        except pg.SQLError as ex:
            return ex.message

    # ------------------------------------------------------------------ models
    def build_models(self, only: list[str] | None = None, as_tables: bool = False) -> dict:
        """Build models in dependency order. Returns name -> {status: ok|error|skipped, error, sql}."""
        res: dict = {}
        failed: set = set()
        g = R.dag(self.wh)
        raws = R.raw_inputs(self.wh)
        broken_raw = getattr(self, "broken_raw", set())
        for n in self.order:
            if only is not None and n not in only:
                continue
            m = self.wh.models[n]
            if set(g[n]) & failed or set(raws[n]) & broken_raw:
                failed.add(n)
                res[n] = {"status": "skipped", "error": "upstream failed"}
                continue
            try:
                r = R.render(self.wh, n, catalog=self.columns, distinct=self.distinct)
            except (R.RenderError, pg.SQLError) as ex:
                failed.add(n)
                res[n] = {"status": "error", "error": f"render: {getattr(ex, 'message', ex)}"}
                continue
            mat = "table" if as_tables else m.materialized
            drop = f"DROP {'TABLE' if mat == 'table' else 'VIEW'} IF EXISTS {m.rel} CASCADE"
            create = (f"CREATE TABLE {m.rel} AS\n{r.sql}" if mat == "table"
                      else f"CREATE VIEW {m.rel} WITH (security_invoker = true) AS\n{r.sql}")
            try:
                self.e.execute(self.db, f"{drop};\n{create}")
                res[n] = {"status": "ok", "sql": r.sql}
            except pg.SQLError as ex:
                failed.add(n)
                res[n] = {"status": "error", "error": ex.message, "sql": r.sql}
        return res


# ====================================================================== access policies
def analyst_roles(catalog: dict) -> list[str]:
    return [a["role"] for a in catalog["analysts"]]


def setup_access(b: Builder, catalog: dict) -> None:
    """Roles (cluster-wide, idempotent), scope table, schema usage and default privileges (P0's inheritance)."""
    roles = analyst_roles(catalog)
    if not roles:
        return
    stmts = []
    for r in roles:
        stmts.append(f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{r}') THEN "
                     f"CREATE ROLE {r} NOLOGIN; END IF; END $$")
    rl = ", ".join(roles)
    stmts += ["CREATE TABLE IF NOT EXISTS sec.role_scope (role_name text, scope text)", "DELETE FROM sec.role_scope"]
    for a in catalog["analysts"]:
        stmts.append(f"INSERT INTO sec.role_scope VALUES ('{a['role']}', '{a['scope']}')")
    stmts += [f"GRANT USAGE ON SCHEMA sec TO {rl}", f"GRANT SELECT ON sec.role_scope TO {rl}"]
    for s in EXPOSED:
        stmts += [f"GRANT USAGE ON SCHEMA {s} TO {rl}",
                  f"ALTER DEFAULT PRIVILEGES IN SCHEMA {s} GRANT SELECT ON TABLES TO {rl}"]
    b.e.execute(b.db, ";\n".join(stmts))


def apply_policies(b: Builder, catalog: dict, policy: dict) -> list[str]:
    """policy: rel -> {"allowed": [cols], "rls": col|None, "kind": table|view}. Returns statements that failed."""
    roles = analyst_roles(catalog)
    if not roles:
        return []
    rl = ", ".join(roles)
    errors = []
    for rel, p in sorted(policy.items()):
        stmts = [f"REVOKE ALL ON {rel} FROM {rl}"]
        if p["allowed"]:
            cols = ", ".join(pg.q(c) for c in p["allowed"])
            stmts.append(f"GRANT SELECT ({cols}) ON {rel} TO {rl}")
        if p.get("kind") == "table":
            if p.get("rls"):
                stmts += [f"ALTER TABLE {rel} ENABLE ROW LEVEL SECURITY", f"DROP POLICY IF EXISTS fl_scope ON {rel}",
                          f"CREATE POLICY fl_scope ON {rel} FOR SELECT USING ({pg.q(p['rls'])}::text IN "
                          "(SELECT scope FROM sec.role_scope WHERE role_name = current_user))"]
            else:
                stmts += [f"DROP POLICY IF EXISTS fl_scope ON {rel}", f"ALTER TABLE {rel} DISABLE ROW LEVEL SECURITY"]
        try:
            b.e.execute(b.db, ";\n".join(stmts))
        except pg.SQLError as ex:
            errors.append(f"{rel}: {ex.message}")
    return errors


def p1_policy(b: Builder, catalog: dict) -> dict:
    """Name-based: deny columns whose name is in the day-0 protected-name list; row policy on a column whose name is
    in the day-0 scope-name list."""
    prot = set(catalog.get("protected_names") or [])
    scope = list(catalog.get("scope_names") or [])
    out = {}
    for rel, kind in b.relations().items():
        if rel.split(".")[0] not in EXPOSED:
            continue
        cols = [c for c, _ in b.columns(rel)]
        out[rel] = {"kind": kind, "allowed": [c for c in cols if c not in prot],
                    "rls": next((c for c in cols if c in scope), None)}
    return out
