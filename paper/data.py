"""Provider files: read the pinned sources, take a deterministic slice, apply the protection overlay (canary tokens in
protected columns, row-scope tokens in the scope column), and write one CSV per provider. These CSVs are the files a
provider delivers; every change event is applied to them.

Also the TLC schema census (parquet footers of every month and provider, read with HTTP range requests) that yields
the natural stratum of real schema changes."""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import struct
import time
import urllib.request
from collections import Counter
from pathlib import Path

from rh import datapins
from rh.util import RUNS, journal, read_json, retry, write_json

from . import spec as S

ROWS_PER_PROVIDER = int(os.environ.get("FL_ROWS_PER_PROVIDER", "20000"))
CANARY_RE = r"cnry[0-9a-f]{8}"
PROTECT_NAME = re.compile(r"(name|email|phone|ssn|npi|license|base_num|address|street|dob|birth)", re.I)
MAX_ANALYSTS = 3


def files_dir(wh: str) -> Path:
    return RUNS / "shared" / "files" / wh


def canary(wh: str, col: str, value: str) -> str:
    return "cnry" + S.stable_hash("canary", wh, col.lower(), value)[:8]


def scope_token(wh: str, prefix: str, value: str) -> str:
    return "scp" + re.sub(r"[^a-z0-9]", "", prefix.lower())[:4] + S.stable_hash("scope", wh, value)[:6]


# ------------------------------------------------------------------ reading sources
def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dt.datetime):
        return v.replace(tzinfo=None).isoformat(sep=" ")
    if isinstance(v, (dt.date,)):
        return v.isoformat()
    if isinstance(v, float):
        return repr(v)
    return str(v)


def read_table(path: Path, limit: int | None) -> tuple[list[str], list[list[str]]]:
    suf = path.suffix.lower()
    if suf == ".parquet":
        import pyarrow.parquet as pq
        pf = pq.ParquetFile(str(path))
        header = list(pf.schema_arrow.names)
        rows: list[list[str]] = []
        for batch in pf.iter_batches(batch_size=min(limit or 65536, 65536)):
            cols = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
            for r in zip(*cols):
                rows.append([_fmt(v) for v in r])
                if limit and len(rows) >= limit:
                    return header, rows
        return header, rows
    if suf == ".json":
        d = json.loads(path.read_text())
        body = d if isinstance(d, list) else d.get("data", [])
        header: list[str] = []
        for r in body:
            for k in r:
                if k not in header:
                    header.append(k)
        rows = [[_fmt(r.get(h)) for h in header] for r in body[: limit or None]]
        return header, rows
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.reader(f)
        header = next(rd)
        rows = []
        for r in rd:
            if not any(c.strip() for c in r):
                continue
            if len(r) != len(header):            # ragged rows (some held-out CSVs): pad or cut to the header
                r = (r + [""] * len(header))[:len(header)]
            rows.append(r)
            if limit and len(rows) >= limit:
                break
        return header, rows


def source_path(wh: S.Warehouse, prov: S.Provider) -> Path:
    if prov.pin:
        return datapins.path(prov.pin)
    if prov.seed_path.startswith("duckdb::"):
        return _duckdb_export(wh, prov)
    return wh.root / prov.seed_path


def _duckdb_export(wh: S.Warehouse, prov: S.Provider) -> Path:
    """A table of a project's DuckDB database written as CSV (first rows in a total order of all columns)."""
    _, rel, qual = prov.seed_path.split("::")
    out = RUNS / "shared" / "duckdb" / wh.name / f"{prov.name}.csv"
    if out.exists():
        return out
    import duckdb
    out.parent.mkdir(parents=True, exist_ok=True)
    sch, tbl = qual.split(".", 1)
    con = duckdb.connect(str(wh.root / rel), read_only=True)
    try:
        con.execute(f'COPY (SELECT * FROM "{sch}"."{tbl}" ORDER BY ALL LIMIT {ROWS_PER_PROVIDER}) '
                    f"TO '{out}' (HEADER, DELIMITER ',')")
    finally:
        con.close()
    return out


# ------------------------------------------------------------------ overlay
def heldout_overlay(wh: S.Warehouse, tables: dict) -> None:
    """Protected columns and one row-scope column for a project written by others, chosen by a fixed rule before any
    arm runs: protected = text columns whose name looks personal; scope = a categorical text column with 2-8 values
    that no model uses as a literal (so tokenising it cannot change model logic), picked by a seeded draw."""
    templates = "\n".join(m.template for m in wh.models.values())
    cands = []
    for pn, (header, rows) in sorted(tables.items()):
        prov = wh.providers[pn]
        for i, h in enumerate(header):
            vals = [r[i] for r in rows if i < len(r) and r[i] != ""]
            if not vals:
                continue
            from .build import infer_type
            numeric = infer_type(vals) != "text"     # numbers, booleans, dates and timestamps are not "text"
            if PROTECT_NAME.search(h) and not numeric and not h.lower().endswith("_id"):
                prov.protected.append(h)
                continue
            distinct = sorted(set(vals))
            if numeric or not (2 <= len(distinct) <= 8):
                continue
            if any(f"'{v}'" in templates for v in distinct):
                continue
            cands.append((pn, h))
    if cands:
        pick = sorted(cands, key=lambda c: S.stable_hash("scope-pick", wh.name, *c))[0]
        wh.providers[pick[0]].scope = {"column": pick[1], "prefix": "sc"}


def apply_overlay(wh: S.Warehouse, pn: str, header: list[str], rows: list[list[str]]) -> tuple[list, list, dict]:
    prov = wh.providers[pn]
    drop = {c.lower() for c in wh.drop_columns}
    keep = [i for i, h in enumerate(header) if h.lower() not in drop]
    header = [header[i] for i in keep]
    rows = [[r[i] if i < len(r) else "" for i in keep] for r in rows]
    prot = {c.lower() for c in prov.protected}
    pidx = [i for i, h in enumerate(header) if h.lower() in prot]
    sidx = None
    if prov.scope:
        sidx = next((i for i, h in enumerate(header) if h.lower() == prov.scope["column"].lower()), None)
    scope_map: dict[str, str] = {}
    for r in rows:
        for i in pidx:
            if r[i] != "":
                r[i] = canary(wh.name, header[i], r[i])
        if sidx is not None and r[sidx] != "":
            tok = scope_map.get(r[sidx]) or scope_token(wh.name, prov.scope["prefix"], r[sidx])
            scope_map[r[sidx]] = tok
            r[sidx] = tok
    meta = {"protected": [header[i] for i in pidx],
            "scope_column": header[sidx] if sidx is not None else None,
            "scope_tokens": {v: t for v, t in sorted(scope_map.items())}}
    return header, rows, meta


def write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def read_csv(path: Path) -> tuple[list[str], list[list[str]]]:
    return read_table(path, None)


def prepare_base(wh: S.Warehouse, fixture: bool) -> dict:
    """Write runs/shared/files/<wh>/base/<provider>.csv and the warehouse's protection catalogue; idempotent."""
    out = files_dir(wh.name) / "base"
    cat_path = files_dir(wh.name) / "catalog.json"
    cached = read_json(cat_path, default=None)
    if cached and all((out / f"{p}.csv").exists() for p in wh.providers):
        for pn, pm in cached["providers"].items():
            wh.providers[pn].protected = list(pm["protected"])
            wh.providers[pn].scope = pm.get("scope")
        return cached
    limit = None if fixture else ROWS_PER_PROVIDER
    tables = {}
    for pn, prov in wh.providers.items():
        tables[pn] = read_table(source_path(wh, prov), limit)
    if wh.role == "heldout":
        heldout_overlay(wh, tables)
    cat = {"warehouse": wh.name, "providers": {}, "scope_tokens": {}, "analysts": []}
    freq: Counter = Counter()
    for pn, (header, rows) in tables.items():
        header, rows, meta = apply_overlay(wh, pn, header, rows)
        write_csv(out / f"{pn}.csv", header, rows)
        prov = wh.providers[pn]
        cat["providers"][pn] = {"header": header, "rows": len(rows), "read": prov.read,
                                "protected": meta["protected"], "scope": prov.scope,
                                "scope_column": meta["scope_column"]}
        prov.protected = meta["protected"]
        for v, t in meta["scope_tokens"].items():
            cat["scope_tokens"][t] = {"provider": pn, "value": v}
        if meta["scope_column"]:
            si = header.index(meta["scope_column"])
            freq.update(r[si] for r in rows if r[si])
    cat["analysts"] = [{"role": f"fl_{S.slug(wh.name, 20)}_a{i + 1}", "scope": tok}
                       for i, (tok, _) in enumerate(sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_ANALYSTS])]
    write_json(cat_path, cat)
    sizes = ", ".join("%s=%d" % (p, m["rows"]) for p, m in cat["providers"].items())
    journal("STUDY", f"{wh.name}: provider files written ({sizes}); {len(cat['analysts'])} analyst roles")
    return cat


# ------------------------------------------------------------------ TLC census (natural stratum)
TLC_URL = "https://d37ci6vzurychx.cloudfront.net/trip-data/{p}_tripdata_{m}.parquet"
CENSUS_PROVIDERS = ("yellow", "green", "fhv", "fhvhv")
CENSUS_FROM, CENSUS_TO = "2019-01", "2026-09"


def months(a: str, b: str) -> list[str]:
    y, m = map(int, a.split("-"))
    out = []
    while f"{y:04d}-{m:02d}" <= b:
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


CENSUS_PACE = 0.25          # seconds between requests to the TLC CDN
CENSUS_MAX_FAILED = 0.02    # share of existing provider-months whose footer may stay unreadable (recorded, reported)


def _range(url: str, spec: str, attempts: int = 6) -> tuple[bytes, int | None]:
    """Byte range of a URL: (body, total size from Content-Range). 403/429/5xx are retried with backoff (the CDN
    throttles bursts); a 403 that persists on the first request means the object does not exist."""
    def once():
        time.sleep(CENSUS_PACE)
        req = urllib.request.Request(url, headers={"User-Agent": "research-harness/1.0", "Range": f"bytes={spec}"})
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read()
            cr = r.headers.get("Content-Range") or ""
            total = int(cr.rsplit("/", 1)[1]) if "/" in cr and cr.rsplit("/", 1)[1].isdigit() else None
            return body, total
    return retry(once, attempts=attempts, base=5, cap=120)


def footer_schema(url: str) -> list[list[str]] | None:
    """Parquet schema from the footer only (two small range requests). None when the month does not exist."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    try:
        tail, total = _range(url, "-8", attempts=3)
    except Exception as e:  # noqa: BLE001
        if "404" in str(e) or "403" in str(e):
            return None
        raise
    if len(tail) != 8 or tail[4:] != b"PAR1":
        return None
    n = struct.unpack("<I", tail[:4])[0]
    spec = f"{total - n - 8}-{total - 1}" if total else f"-{n + 8}"
    foot, _ = _range(url, spec)
    buf = b"PAR1" + foot
    sch = pq.ParquetFile(pa.BufferReader(buf)).schema_arrow
    return [[f.name, str(f.type)] for f in sch]


def census(fixture_rows: list | None) -> list[dict]:
    """[{provider, month, columns:[[name, type]]}] for every available month; cached in runs/shared. A month whose
    file exists but whose footer stays unreadable after retries is recorded in census_failures.json (the census
    stage gate allows at most CENSUS_MAX_FAILED of them)."""
    p = RUNS / "shared" / "census.json"
    have = read_json(p, default=None)
    if have is not None:
        return have
    failures = []
    if fixture_rows is not None:
        rows = fixture_rows
    else:
        rows = []
        for prov in CENSUS_PROVIDERS:
            for m in months(CENSUS_FROM, CENSUS_TO):
                try:
                    cols = footer_schema(TLC_URL.format(p=prov, m=m))
                except Exception as e:  # noqa: BLE001
                    failures.append({"provider": prov, "month": m, "error": f"{type(e).__name__}: {e}"[:200]})
                    journal("STUDY", f"census: {prov} {m} unreadable after retries ({type(e).__name__}: {e})")
                    continue
                if cols is not None:
                    rows.append({"provider": prov, "month": m, "columns": cols})
    write_json(RUNS / "shared" / "census_failures.json", failures)
    write_json(p, rows)
    journal("STUDY", f"census: {len(rows)} provider-months read, {len(failures)} unreadable")
    return rows


def census_failures() -> list[dict]:
    return read_json(RUNS / "shared" / "census_failures.json", default=[]) or []


def type_class(t: str) -> str:
    t = t.lower()
    if "int" in t:
        return "int"
    if "double" in t or "float" in t or "decimal" in t:
        return "float"
    if "timestamp" in t or "date" in t:
        return "time"
    return "text"


def natural_changes(census_rows: list[dict], base_month: str) -> list[dict]:
    """One natural change per provider and distinct schema difference from the base month's schema."""
    by = {}
    for r in census_rows:
        by.setdefault(r["provider"], {})[r["month"]] = r["columns"]
    out = []
    for prov, ms in sorted(by.items()):
        base = ms.get(base_month)
        if not base:
            continue
        bmap = {c.lower(): (c, type_class(t)) for c, t in base}
        sigs: dict[str, dict] = {}
        for m, cols in sorted(ms.items()):
            if m == base_month:
                continue
            cmap = {c.lower(): (c, type_class(t)) for c, t in cols}
            ops = []
            for k, (c, tc) in sorted(bmap.items()):
                if k not in cmap:
                    ops.append({"op": "drop", "column": c})
                else:
                    c2, tc2 = cmap[k]
                    if c2 != c:
                        ops.append({"op": "case_change", "column": c, "new_name": c2})
                    if tc2 != tc:
                        ops.append({"op": "retype_natural", "column": c, "from": tc, "to": tc2})
            for k, (c2, tc2) in sorted(cmap.items()):
                if k not in bmap:
                    ops.append({"op": "add_natural", "column": c2, "type": tc2})
            if not ops:
                continue
            sig = json.dumps(ops, sort_keys=True)
            e = sigs.setdefault(sig, {"provider": prov, "ops": ops, "months": []})
            e["months"].append(m)
        out.extend(sigs.values())
    return out
