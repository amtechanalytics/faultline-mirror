"""DAComp-DE pipelines as held-out warehouses.

The DAComp-DE archive holds task folders, not dbt projects. A `dacomp-de-evol-*` folder is a complete layered
pipeline written for DuckDB:
  raw_data/<table>.csv                 provider files (loaded into raw.<table>)
  sql/{staging,intermediate,marts}/... plain SQL, one model per file, reading raw.x / staging.x / intermediate.x
  config/layer_dependencies.yaml       the models of each layer (and an optional execution order)
  run.py                               the original orchestrator (CREATE TABLE <schema>.<model> AS (<sql>))
The two evol tasks of a pair share one pipeline; one pipeline per domain is used (the lowest-numbered task).

Port (fixed rules, declared in the paper):
  1. schema-qualified references become ref()/source(): raw.x -> source, staging/intermediate/marts/mart.x -> ref;
  2. a small DuckDB -> PostgreSQL rewrite: try_cast(e AS t) -> fl_try_cast((e)::text, NULL::t); regexp_matches(...)
     -> fl_regexp_matches(...) (boolean); count_if(c) -> count(*) FILTER (WHERE c) is not used: sum(CASE ...);
     `double` as a type -> double precision; `interval 30 day` -> interval '30 day';
     plus the PostgreSQL functions in paper/pgcompat.sql (strptime, strftime, date_diff/datediff, round(double, n),
     median, epoch, ifnull, regexp_extract, hash);
  3. every model is materialised as a table (as run.py does);
  4. frozen clock: current_timestamp, current_date, now(), today() and similar read public.fl_now() (FROZEN_NOW), so
     the base build and every replay see the same time (v8 oracle correction).
Port gate: models that do not build are excluded with their descendants (recorded). A pipeline enters when at least
MIN_BUILT_SHARE of its models and at least one mart build."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from . import spec as S

LAYER = {"staging": "stage", "intermediate": "xform", "marts": "mart", "mart": "mart"}
MIN_BUILT_SHARE = 0.6
REF = re.compile(r'\b(raw|staging|intermediate|marts|mart|main)\s*\.\s*("?)([A-Za-z_][\w$]*)\2', re.I)


def discover(base: Path) -> list[tuple[Path, str]]:
    """(task folder, pipeline name) for one evol task per pipeline domain."""
    seen: dict = {}
    for cfg in sorted(base.rglob("config/layer_dependencies.yaml")):
        root = cfg.parent.parent
        if not root.name.startswith("dacomp-de-evol-") or not (root / "sql").is_dir() \
                or not (root / "raw_data").is_dir():
            continue
        dom = domain(root)
        if dom and dom not in seen:
            seen[dom] = root
    return [(root, dom) for dom, root in sorted(seen.items(), key=lambda kv: kv[1].name)]


def domain(root: Path) -> str:
    y = _config(root)
    for t in (y.get("layers", {}).get("staging", {}) or {}).get("tables") or []:
        m = re.match(r"stg_([a-z0-9_]+?)__", str(t))
        if m:
            return m.group(1)
    return root.name


def _config(root: Path) -> dict:
    try:
        return yaml.safe_load((root / "config" / "layer_dependencies.yaml").read_text()) or {}
    except Exception:  # noqa: BLE001
        return {}


def model_files(root: Path) -> dict:
    """model name -> (layer folder, path) for the models the pipeline's config lists, in its execution order."""
    y = _config(root)
    out: dict = {}
    for folder, spec in (y.get("layers") or {}).items():
        if folder not in LAYER:
            continue
        order = (y.get("execution_order") or {}).get(folder) or (spec or {}).get("tables") or []
        for t in list(order) + list((spec or {}).get("tables") or []):
            t = str(t).strip()
            if not t or t in out:
                continue
            hits = sorted((root / "sql" / folder).rglob(f"{t}.sql")) if (root / "sql" / folder).exists() else []
            if hits:
                out[t] = (folder, hits[0])
    return out


def port_reason(root: Path) -> str | None:
    if not list((root / "raw_data").glob("*.csv")):
        return "no raw_data CSV files"
    if not model_files(root):
        return "no model listed in config/layer_dependencies.yaml has a SQL file"
    return None


# ------------------------------------------------------------------ SQL rewrite
def _close(sql: str, i: int) -> int:
    depth = 0
    q = None
    while i < len(sql):
        c = sql[i]
        if q:
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_as(body: str) -> tuple[str, str] | None:
    """'expr AS type' at depth 0 -> (expr, type)."""
    depth, q = 0, None
    last = None
    for i, c in enumerate(body):
        if q:
            if c == q:
                q = None
            continue
        if c in "'\"":
            q = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0 and body[i:i + 4].lower() == " as " :
            last = i
    if last is None:
        return None
    return body[:last], body[last + 4:].strip()


def _rewrite_calls(sql: str, name: str, fn) -> str:
    rx = re.compile(r"\b%s\s*\(" % name, re.I)
    out, pos = [], 0
    while True:
        m = rx.search(sql, pos)
        if not m:
            break
        start = m.end() - 1
        end = _close(sql, start)
        if end < 0:
            break
        new = fn(sql[start + 1:end])
        out.append(sql[pos:m.start()])
        if new is None:
            out.append(sql[m.start():end + 1])
        else:
            out.append(new)
        pos = end + 1
    out.append(sql[pos:])
    return "".join(out)


def _type(t: str) -> str:
    t = t.strip()
    t = re.sub(r"(?i)^double$", "double precision", t)
    t = re.sub(r"(?i)^(string|varchar)$", "text", t)
    t = re.sub(r"(?i)^(hugeint|ubigint)$", "numeric", t)
    t = re.sub(r"(?i)^(int64|long)$", "bigint", t)
    return t


def dialect(sql: str) -> str:
    def try_cast(body):
        sp = _split_as(body)
        if not sp:
            return None
        e, t = sp
        return f"public.fl_try_cast(({e})::text, NULL::{_type(t)})"

    def count_if(body):
        return f"sum(CASE WHEN ({body}) THEN 1 ELSE 0 END)"

    sql = _rewrite_calls(sql, "try_cast", try_cast)
    sql = _rewrite_calls(sql, "count_if", count_if)
    sql = re.sub(r"(?i)\bregexp_matches\s*\(", "public.fl_regexp_matches(", sql)
    sql = re.sub(r"(?i)(::|\bas\s+)double\b(?!\s+precision)", r"\1double precision", sql)
    sql = re.sub(r"(?i)\binterval\s+(\d+)\s+(year|month|week|day|hour|minute|second)s?\b", r"interval '\1 \2'", sql)
    return freeze_clock(sql)


# Frozen clock (oracle correction, v8): a model that reads the current time gives a different value in every build, so
# the base snapshot and an event's replay would differ with no change at all. Every reference to the current time is
# replaced by public.fl_now() (paper/pgcompat.sql), which returns FROZEN_NOW in every build of the study.
FROZEN_NOW = "2026-11-09 00:00:00+00"
_CLOCK = [
    (r"(?i)\bget_current_timestamp\s*\(\s*\)", "public.fl_now()"),
    (r"(?i)\bcurrent_timestamp\s*\(\s*\)", "public.fl_now()"),
    (r"(?i)\btransaction_timestamp\s*\(\s*\)", "public.fl_now()"),
    (r"(?i)\bstatement_timestamp\s*\(\s*\)", "public.fl_now()"),
    (r"(?i)\bclock_timestamp\s*\(\s*\)", "public.fl_now()"),
    (r"(?i)\bgetdate\s*\(\s*\)", "public.fl_now()"),
    (r"(?i)(?<![\w.])now\s*\(\s*\)", "public.fl_now()"),
    (r"(?i)\btoday\s*\(\s*\)", "(public.fl_now())::date"),
    (r"(?i)\bcurrent_date\s*\(\s*\)", "(public.fl_now())::date"),
    (r"(?i)\bcurrent_timestamp\b(?!\s*\()", "public.fl_now()"),
    (r"(?i)\blocaltimestamp\b(?!\s*\()", "(public.fl_now())::timestamp"),
    (r"(?i)\bcurrent_date\b(?!\s*\()", "(public.fl_now())::date"),
]


_NOT_CODE = re.compile(r"(--[^\n]*|/\*.*?\*/|'(?:[^']|'')*')", re.S)


def freeze_clock(sql: str) -> str:
    """Replace every reading of the current time outside string literals and comments by the study's frozen clock.
    Comments are skipped too (v9): an apostrophe in a comment ("-- each posting's ...") would otherwise pair with the
    next literal's quote and hide the rest of the model from the rewrite (dacomp_lever int_lever__posting_performance)."""
    parts = _NOT_CODE.split(sql)
    for i in range(0, len(parts), 2):
        for pat, rep in _CLOCK:
            parts[i] = re.sub(pat, rep, parts[i])
    return "".join(parts)


def to_template(sql: str, models: set, providers: set, own: str = "") -> str:
    def sub(m):
        schema, name = m.group(1).lower(), m.group(3)
        if schema == "raw" and name in providers:
            return "{{ source('raw', '%s') }}" % name
        if schema != "raw" and name in models and name != own:
            return "{{ ref('%s') }}" % name
        return m.group(0)
    body = sql.replace("{{", "{ {").replace("{%", "{ %").replace("{#", "{ #")
    body = REF.sub(sub, body)
    body = dialect(body).rstrip()
    while body.endswith(";"):
        body = body[:-1].rstrip()
    return body + "\n"


def raw_map(root: Path, files: dict) -> dict:
    """raw table name read by the SQL -> CSV file in raw_data. The pipelines' run.py import the CSVs under their
    table names; the files carry a domain prefix and/or a _data suffix (customer360__nicknames.csv -> raw.nicknames,
    sf_account_data.csv -> raw.account). Rule: exact stem, else the unique stem equal to <prefix>__<t>, <prefix>_<t>,
    <t>_data or <prefix>_<t>_data."""
    csvs = {p.stem: p for p in sorted((root / "raw_data").glob("*.csv"))}
    wanted = set()
    for _folder, path in files.values():
        for m in REF.finditer(path.read_text(errors="replace")):
            if m.group(1).lower() == "raw":
                wanted.add(m.group(3))
    out = {}
    for t in sorted(wanted):
        if t in csvs:
            out[t] = csvs[t]
            continue
        rx = re.compile(r"(?:[a-z0-9_]+?__|[a-z0-9]+_)?%s(?:_data)?" % re.escape(t), re.I)
        hits = [s for s in csvs if rx.fullmatch(s)]
        if len(hits) == 1:
            out[t] = csvs[hits[0]]
    used = {p for p in out.values()}
    for stem, p in csvs.items():
        if p not in used and stem not in out:
            out[stem] = p
    return out


def load(root: Path, name: str) -> S.Warehouse:
    files = model_files(root)
    providers = raw_map(root, files)
    models = {}
    for n, (folder, path) in files.items():
        if n in providers:
            continue
        tmpl = to_template(path.read_text(errors="replace"), set(files), set(providers), own=n)
        models[n] = S.Model(name=n, layer=LAYER[folder], template=tmpl, path=str(path.relative_to(root)),
                            materialized="table")
    excluded = _drop_cycles(models)
    provs = {pn: S.Provider(name=pn, pin=None, read="by_name", seed_path=str(p.relative_to(root)))
             for pn, p in providers.items()}
    wh = S.Warehouse(name=name, kind="dacomp", role="heldout", providers=provs, models=models, root=root)
    wh.port_excluded = excluded
    return wh


def _drop_cycles(models: dict) -> dict:
    """Remove models on a reference cycle (DuckDB's CREATE OR REPLACE lets a pipeline read an earlier build of a
    table it is rebuilding) and every model that reads a removed one. Returns {model: reason}."""
    deps = {n: set(re.findall(r"ref\('(\w+)'\)", m.template)) for n, m in models.items()}
    excluded: dict = {}
    state: dict = {}

    def visit(n, stack):
        if state.get(n) == 2:
            return
        if state.get(n) == 1:
            for x in stack[stack.index(n):]:
                excluded.setdefault(x, "reference cycle")
            return
        state[n] = 1
        for d in sorted(deps.get(n, ())):
            if d in models:
                visit(d, stack + [n])
        state[n] = 2
    for n in sorted(models):
        visit(n, [])
    changed = True
    while changed:
        changed = False
        for n in sorted(models):
            if n not in excluded and any(d in excluded for d in deps[n]):
                excluded[n] = "reads an excluded model"
                changed = True
    for n in excluded:
        models.pop(n, None)
    return excluded


# ------------------------------------------------------------------ build half of the port gate
def port_build(wh: S.Warehouse) -> tuple[bool, str]:
    """Build the pipeline once on PostgreSQL from its provider slices; keep the models that build (a model that fails,
    or reads one that failed, is excluded and recorded) and the providers they read. Enters when at least
    MIN_BUILT_SHARE of the pipeline's listed models and at least one mart build. Cached in runs/shared/port."""
    from rh.util import RUNS, read_json, write_json
    from . import build as B
    from . import data as D
    from . import render as R
    cache = RUNS / "shared" / "port" / f"{wh.name}.json"
    res = read_json(cache, default=None)
    total = len(wh.models) + len(getattr(wh, "port_excluded", {}))
    if res is None:
        d = RUNS / "shared" / "port" / wh.name
        d.mkdir(parents=True, exist_ok=True)
        b = B.Builder(wh, B.dbname(wh.name, "port"), d)
        b.create()
        try:
            raw_err = {}
            for pn, prov in sorted(wh.providers.items()):
                h, rows = D.read_table(D.source_path(wh, prov), D.ROWS_PER_PROVIDER)
                p = d / f"{pn}.csv"
                D.write_csv(p, h, rows)
                e = b.load_raw(pn, p, h, rows, True)
                if e:
                    raw_err[pn] = e
            b.broken_raw = {f"raw.{k.lower()}" for k in raw_err}
            built = b.build_models()
        finally:
            b.drop()
        res = {"status": {n: r["status"] for n, r in built.items()},
               "errors": {n: (r.get("error") or "").splitlines()[0][:200] for n, r in built.items()
                          if r["status"] != "ok"},
               "raw_errors": raw_err}
        write_json(cache, res)
    ok = sorted(n for n, st in res["status"].items() if st == "ok")
    drop = {n: res["errors"].get(n, "") or "upstream failed" for n in wh.models if n not in ok}
    for n in drop:
        wh.models.pop(n, None)
    wh.port_excluded = {**getattr(wh, "port_excluded", {}), **drop}
    used = set()
    for deps in R.raw_inputs(wh).values():
        used |= {r.split(".", 1)[1] for r in deps}
    for pn in [p for p in wh.providers if p.lower() not in used]:
        wh.providers.pop(pn)
    marts = [n for n in ok if wh.models.get(n) and wh.models[n].layer == "mart"]
    share = len(ok) / total if total else 0.0
    wh.port_share = (len(ok), total, len(marts))
    if share < MIN_BUILT_SHARE or not marts:
        return False, f"{len(ok)} of {total} models build on PostgreSQL ({share:.0%}), {len(marts)} marts " \
                      f"(needs >= {MIN_BUILT_SHARE:.0%} and >= 1 mart)"
    return True, ""


def port_summary(wh: S.Warehouse) -> str:
    ok, total, marts = getattr(wh, "port_share", (len(wh.models), len(wh.models), 0))
    return f"{ok} of {total} models build ({marts} marts); {len(wh.providers)} providers; excluded: " + \
        ", ".join(sorted(getattr(wh, "port_excluded", {}))[:20])
