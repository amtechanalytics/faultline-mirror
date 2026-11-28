"""PostgreSQL access through the psql client (no driver dependency).

Three engines share one interface, so every stage runs the same code path:
  live    - a private PostgreSQL 16 cluster (initdb + pg_ctl) on a unix socket; used on the instance.
  record  - live, and every statement's result is stored in a JSON cache keyed by (database, role, sql).
  replay  - answers from that cache only; used by dry runs on machines without PostgreSQL.
The engine is chosen by FL_PG_MODE (live | record | replay); a dry run (RH_FAKE_VENDOR=1) defaults to replay,
everything else to live. The replay cache for the fixture warehouses is tests/fixtures/pg_replay.json.gz (gzip, mtime 0: byte-stable).
"""
from __future__ import annotations

import csv
import glob
import hashlib
import io
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from rh.util import ROOT, env_flag, journal

SUPERUSER = "fl_admin"
PORT = int(os.environ.get("FL_PG_PORT", "54329"))
REPLAY_FILE = ROOT / "tests" / "fixtures" / "pg_replay.json.gz"
PG_PACKAGE = "postgresql-16"


class SQLError(Exception):
    """A statement failed; .message holds the server's error text (first line)."""

    def __init__(self, message: str, sql: str = ""):
        super().__init__(message)
        self.message = message
        self.sql = sql


def mode() -> str:
    m = os.environ.get("FL_PG_MODE", "").strip().lower()
    if m in ("live", "record", "replay"):
        return m
    return "replay" if env_flag("RH_FAKE_VENDOR") else "live"


def _bin_dir() -> Path | None:
    env = os.environ.get("FL_PG_BIN")
    if env and (Path(env) / "pg_ctl").exists():
        return Path(env)
    cands = sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True)
    cands += ["/opt/homebrew/opt/postgresql@16/bin", "/usr/local/opt/postgresql@16/bin"]
    for c in cands:
        if (Path(c) / "pg_ctl").exists() and (Path(c) / "initdb").exists():
            return Path(c)
    w = shutil.which("pg_ctl")
    return Path(w).parent if w else None


def _as_owner(cmd: list[str]) -> list[str]:
    """initdb/pg_ctl refuse root; when running as root (generation sandbox) run them as the postgres user."""
    if os.geteuid() == 0:
        return ["runuser", "-u", "postgres", "--", *cmd]
    return cmd


def _cluster_dir() -> Path:
    if os.geteuid() == 0:
        return Path("/tmp") / ("fl-pg-" + hashlib.sha1(str(ROOT).encode()).hexdigest()[:10])
    from rh.datapins import DATA_DIR
    return DATA_DIR / "pg"


def install_if_missing() -> Path:
    """On the instance PostgreSQL comes from the Ubuntu archive (sudo apt-get); elsewhere it must already exist."""
    b = _bin_dir()
    if b:
        return b
    if os.environ.get("RH_ON_INSTANCE") == "1":
        journal("PG", f"installing {PG_PACKAGE} from the Ubuntu archive")
        subprocess.run(["sudo", "DEBIAN_FRONTEND=noninteractive", "apt-get", "update", "-y"], check=False,
                       capture_output=True, timeout=900)
        r = subprocess.run(["sudo", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", PG_PACKAGE],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise RuntimeError(f"apt-get install {PG_PACKAGE} failed: {r.stderr[-400:]}")
        b = _bin_dir()
    if not b:
        raise RuntimeError("PostgreSQL binaries not found (set FL_PG_BIN, or FL_PG_MODE=replay for a dry run)")
    return b


class LiveEngine:
    kind = "live"

    def __init__(self):
        self.bin = install_if_missing()
        self.dir = _cluster_dir()
        self.sock = self.dir / "sock"
        self._lock = threading.Lock()
        self._started = False

    # ------------------------------------------------------------- server lifecycle
    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            data = self.dir / "data"
            if not (data / "PG_VERSION").exists():
                self.dir.mkdir(parents=True, exist_ok=True)
                self.sock.mkdir(parents=True, exist_ok=True)
                if os.geteuid() == 0:
                    shutil.chown(self.dir, "postgres", "postgres")
                    shutil.chown(self.sock, "postgres", "postgres")
                r = subprocess.run(_as_owner([str(self.bin / "initdb"), "-D", str(data), "-U", SUPERUSER,
                                              "--auth=trust", "-E", "UTF8", "--locale=C"]),
                                   capture_output=True, text=True, timeout=300)
                if r.returncode != 0:
                    raise RuntimeError(f"initdb failed: {r.stderr[-400:]}")
            st = subprocess.run(_as_owner([str(self.bin / "pg_ctl"), "-D", str(data), "status"]),
                                capture_output=True, text=True)
            if st.returncode != 0:
                (self.dir / "data" / "postmaster.pid").unlink(missing_ok=True) if st.returncode == 3 else None
                opts = (f"-p {PORT} -k {self.sock} -c listen_addresses='' -c max_connections=200 "
                        f"-c shared_buffers=256MB -c fsync=off -c synchronous_commit=off -c full_page_writes=off")
                r = subprocess.run(_as_owner([str(self.bin / "pg_ctl"), "-D", str(data), "-o", opts, "-w", "-t",
                                              "120", "-l", str(self.dir / "server.log"), "start"]),
                                   capture_output=True, text=True, timeout=180)
                if r.returncode != 0:
                    log = (self.dir / "server.log").read_text()[-600:] if (self.dir / "server.log").exists() else ""
                    raise RuntimeError(f"pg_ctl start failed: {r.stderr[-300:]} {log}")
            self._started = True

    def stop(self) -> None:
        subprocess.run(_as_owner([str(self.bin / "pg_ctl"), "-D", str(self.dir / "data"), "-m", "fast", "stop"]),
                       capture_output=True, text=True)
        self._started = False

    # ------------------------------------------------------------- statements
    def _psql(self, db: str, script: str, csv_out: bool) -> subprocess.CompletedProcess:
        cmd = [str(self.bin / "psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", str(self.sock), "-p", str(PORT),
               "-U", SUPERUSER, "-d", db]
        if csv_out:
            cmd.append("--csv")
        return subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=1800)

    def execute(self, db: str, sql: str, role: str | None = None) -> None:
        """Run one script (several statements allowed); raise SQLError on the first failing statement."""
        self.start()
        script = (f"SET ROLE {role};\n" if role else "") + sql.rstrip().rstrip(";") + ";\n"
        r = self._psql(db, script, csv_out=False)
        if r.returncode != 0:
            raise SQLError(_first_error(r.stderr), sql)

    def query(self, db: str, sql: str, role: str | None = None) -> list[list[str | None]]:
        """Rows of the last statement as lists of strings (NULL -> None). Header row is dropped."""
        self.start()
        script = (f"SET ROLE {role};\n" if role else "") + "\\pset null '\\N'\n" + sql.rstrip().rstrip(";") + ";\n"
        r = self._psql(db, script, csv_out=True)
        if r.returncode != 0:
            raise SQLError(_first_error(r.stderr), sql)
        rows = list(csv.reader(io.StringIO(r.stdout)))
        return [[None if v == "\\N" else v for v in row] for row in rows[1:]]

    def copy_csv(self, db: str, table: str, path: Path, columns: list[str]) -> None:
        """Bulk load a CSV file (with header) into an existing table."""
        self.start()
        cols = ", ".join(_q(c) for c in columns)
        script = f"\\copy {table} ({cols}) FROM '{path}' WITH (FORMAT csv, HEADER true, NULL '')\n"
        r = self._psql(db, script, csv_out=False)
        if r.returncode != 0:
            raise SQLError(_first_error(r.stderr), f"copy {table}")

    def database_exists(self, db: str) -> bool:
        return bool(self.query("postgres", f"SELECT 1 FROM pg_database WHERE datname = '{db}'"))


def _first_error(stderr: str) -> str:
    for line in stderr.splitlines():
        if "ERROR:" in line:
            return line.split("ERROR:", 1)[1].strip()
    return (stderr.strip().splitlines() or ["unknown error"])[-1][:300]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _key(op: str, db: str, role: str | None, sql: str) -> str:
    return hashlib.sha256(f"{op}\x1f{db}\x1f{role or ''}\x1f{sql}".encode()).hexdigest()


class RecordingEngine(LiveEngine):
    """Live engine that stores every result so a machine without PostgreSQL can replay the same run. A key can be
    asked several times with different answers (the database changed in between), so each key keeps the sequence
    of its answers; the replay hands them out in the same order (per key the order is fixed: one database is only
    ever used by one thread at a time)."""
    kind = "record"

    def __init__(self, path: Path = REPLAY_FILE):
        super().__init__()
        self.path = path
        self.cache: dict = {}
        self._clock = threading.Lock()

    def _store(self, k: str, v) -> None:
        with self._clock:
            self.cache.setdefault(k, []).append(v)

    def execute(self, db, sql, role=None):
        k = _key("x", db, role, sql)
        try:
            super().execute(db, sql, role)
            self._store(k, {"ok": True})
        except SQLError as e:
            self._store(k, {"error": e.message})
            raise

    def query(self, db, sql, role=None):
        k = _key("q", db, role, sql)
        try:
            rows = super().query(db, sql, role)
            self._store(k, {"rows": rows})
            return rows
        except SQLError as e:
            self._store(k, {"error": e.message})
            raise

    def copy_csv(self, db, table, path, columns):
        content = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        k = _key("c", db, None, f"{table}|{','.join(columns)}|{content}")
        try:
            super().copy_csv(db, table, path, columns)
            self._store(k, {"ok": True})
        except SQLError as e:
            self._store(k, {"error": e.message})
            raise

    def database_exists(self, db):
        rows = self.query("postgres", f"SELECT 1 FROM pg_database WHERE datname = '{db}'")
        return bool(rows)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with self._clock:
            # collapse runs of identical answers to keep the file small: [value, count] pairs
            out = {}
            for k, seq in sorted(self.cache.items()):
                runs: list = []
                for v in seq:
                    if runs and runs[-1][0] == v:
                        runs[-1][1] += 1
                    else:
                        runs.append([v, 1])
                out[k] = runs
        import gzip
        tmp.write_bytes(gzip.compress((json.dumps(out, sort_keys=True, separators=(",", ":")) + "\n").encode(),
                                      compresslevel=9, mtime=0))
        os.replace(tmp, self.path)


class ReplayEngine:
    kind = "replay"

    def __init__(self, path: Path = REPLAY_FILE):
        if not path.exists():
            raise RuntimeError(f"replay cache {path} missing (record it with FL_PG_MODE=record)")
        import gzip
        raw = json.loads(gzip.decompress(path.read_bytes()))
        self.cache = {k: [v for v, n in runs for _ in range(n)] for k, runs in raw.items()}
        self.pos: dict = {}
        self._lock = threading.Lock()

    def start(self):
        return None

    def stop(self):
        return None

    def _get(self, k: str, what: str):
        with self._lock:
            seq = self.cache.get(k)
            if not seq:
                raise RuntimeError(f"replay cache has no entry for {what[:160]!r} (re-record the cache)")
            i = self.pos.get(k, 0)
            self.pos[k] = i + 1
            return seq[min(i, len(seq) - 1)]

    def execute(self, db, sql, role=None):
        v = self._get(_key("x", db, role, sql), sql)
        if "error" in v:
            raise SQLError(v["error"], sql)

    def query(self, db, sql, role=None):
        v = self._get(_key("q", db, role, sql), sql)
        if "error" in v:
            raise SQLError(v["error"], sql)
        return v["rows"]

    def copy_csv(self, db, table, path, columns):
        content = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        v = self._get(_key("c", db, None, f"{table}|{','.join(columns)}|{content}"), f"copy {table}")
        if "error" in v:
            raise SQLError(v["error"], f"copy {table}")

    def database_exists(self, db):
        return bool(self.query("postgres", f"SELECT 1 FROM pg_database WHERE datname = '{db}'"))


_ENGINE = None
_ELOCK = threading.Lock()


def engine():
    global _ENGINE
    with _ELOCK:
        if _ENGINE is None:
            m = mode()
            _ENGINE = {"live": LiveEngine, "record": RecordingEngine, "replay": ReplayEngine}[m]()
            if m == "record":
                import atexit
                atexit.register(save_recording)
        return _ENGINE


def save_recording() -> None:
    if _ENGINE is not None and getattr(_ENGINE, "kind", "") == "record":
        _ENGINE.save()


def reset_engine() -> None:
    """Tests only: forget the engine so a new FL_PG_MODE takes effect."""
    global _ENGINE
    with _ELOCK:
        _ENGINE = None


q = _q
