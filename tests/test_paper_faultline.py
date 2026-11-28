"""Study tests for the faultline paper. tests/conftest.py swaps the demo study into its scratch copy, so these tests
load the study's own files from the repository (pure modules by path) or run the study in a second scratch copy."""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(f"fl_{name}", REPO / "paper" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


LLM = _load("llm")
ST = _load("stats")


def test_inlined_cte_alias_is_traced_to_its_cte():
    # pilot S27 on dacomp_greenhouse (run 4): `from email_aggregated e` is inlined by the planner and printed as a
    # subquery scan "e"; its columns must be positioned by the CTE's definition order
    import types
    sys.modules.setdefault("paper", types.ModuleType("paper"))
    lin = (REPO / "paper" / "lineage.py").read_text()
    assert "_cte_of_alias" in lin
    sql = ("with u as (select 1 as id), email_aggregated as (select 1 as user_id, 'a' as primary_email), "
           "other as (select 2 as x) select * from u left join email_aggregated e on u.id = e.user_id "
           "join other as o on true join other o2 on true")
    ns = {}
    exec(compile("import re\n" + lin[lin.index("    def _cte_of_alias"):lin.index("class Plan")]
                 .replace("    def _cte_of_alias", "def _cte_of_alias"), "cte", "exec"), ns)
    fake = types.SimpleNamespace(ctes={"u": "", "email_aggregated": "", "other": ""}, sql=sql)
    f = ns["_cte_of_alias"]
    assert f(fake, "e") == "email_aggregated" and f(fake, "o") == "other" and f(fake, "o2") == "other"
    assert f(fake, "u") is None and f(fake, "zz") is None


# ------------------------------------------------------------------ strict schemas
GOOD_IMPACT = {"elements": [{"id": "col:mart.f.x", "functional": "silent", "exposed": False},
                            {"id": "chart:mart_f__agg", "functional": "break", "exposed": True},
                            {"id": "col:mart.f.*", "functional": "colset", "exposed": False}], "gate": "block"}


def test_schema_impact_valid():
    p = LLM.parse_impact(json.dumps(GOOD_IMPACT))
    assert p["gate"] == "block" and len(p["elements"]) == 3
    assert LLM.parse_impact("```json\n" + json.dumps({"elements": [], "gate": "pass"}) + "\n```")["gate"] == "pass"
    assert p["prose_prefix"] is False


def test_schema_impact_after_prose():
    # seen in the run-3 pilot: an explanation first, then the object as the final content
    p = LLM.parse_impact("The loader is by_name, so {x} changes.\n\n" + json.dumps(GOOD_IMPACT))
    assert p["prose_prefix"] is True and len(p["elements"]) == 3
    p = LLM.parse_impact("Reasoning.\n```json\n" + json.dumps({"elements": [], "gate": "pass"}) + "\n```")
    assert p["prose_prefix"] is True and p["gate"] == "pass"
    for bad in (json.dumps(GOOD_IMPACT) + " That is all.", "x " + json.dumps(GOOD_IMPACT) + ' {"a": 1}'):
        with pytest.raises((ValueError, TypeError)):
            LLM.parse_impact(bad)


@pytest.mark.parametrize("bad", [
    {"elements": [], "gate": "warn"},
    {"elements": [], "gate": "pass", "note": "x"},
    {"elements": [{"id": "mart.f.x", "functional": "silent", "exposed": False}], "gate": "pass"},
    {"elements": [{"id": "col:mart.f.x", "functional": "changed", "exposed": False}], "gate": "pass"},
    {"elements": [{"id": "col:mart.f.x", "functional": "silent", "exposed": "no"}], "gate": "pass"},
    {"elements": [{"id": "col:mart.f.x", "functional": "silent"}], "gate": "pass"},
    {"elements": {"id": "x"}, "gate": "pass"},
    [],
])
def test_schema_impact_invalid(bad):
    with pytest.raises((ValueError, TypeError)):
        LLM.parse_impact(json.dumps(bad))


def test_schema_impact_not_json():
    with pytest.raises(ValueError):
        LLM.parse_impact("The release should be blocked.")


def test_schema_maintain_valid():
    p = LLM.parse_maintain(json.dumps({"patches": [{"model": "stg_x", "sql": "select 1 as a"}], "summary": "s"}))
    assert p["patches"][0]["model"] == "stg_x"
    p = LLM.parse_maintain(json.dumps({"patches": [{"model": "models/staging/stg_x.sql", "sql": "select 1"}],
                                       "summary": "s"}))
    assert p["patches"][0]["model"] == "stg_x" and p["path_named"] == 1 and p["prose_prefix"] is False
    p = LLM.parse_maintain("I rename the column.\n" + json.dumps({"patches": [{"model": "stg_x", "sql": "select {a}"}],
                                                                  "summary": "s"}))
    assert p["prose_prefix"] is True and p["patches"][0]["sql"] == "select {a}"


@pytest.mark.parametrize("bad", [
    {"patches": [], "summary": "s"},
    {"patches": [{"model": "stg_x", "sql": ""}], "summary": "s"},
    {"patches": [{"model": "stg x", "sql": "select 1"}], "summary": "s"},
    {"patches": [{"model": "staging/stg x.sql", "sql": "select 1"}], "summary": "s"},
    {"patches": [{"model": "a", "sql": "select 1"}, {"model": "x/a.sql", "sql": "select 2"}], "summary": "s"},
    {"patches": [{"model": "a", "sql": "select 1"}, {"model": "a", "sql": "select 2"}], "summary": "s"},
    {"patches": [{"model": "a", "sql": "select 1", "path": "models/a.sql"}], "summary": "s"},
    {"patches": [{"model": "a", "sql": "select 1"}]},
    {"patches": [{"model": f"m{i}", "sql": "select 1"} for i in range(13)], "summary": "s"},
])
def test_schema_maintain_invalid(bad):
    with pytest.raises((ValueError, TypeError)):
        LLM.parse_maintain(json.dumps(bad))


def test_expand_wildcards_and_unknown_ids():
    uni = ["rel:mart.f", "col:mart.f.x", "col:mart.f.y", "chart:mart_f__agg"]
    func, prot, unknown = LLM.expand(LLM.parse_impact(json.dumps(GOOD_IMPACT)), uni)
    assert func["col:mart.f.y"] == "colset" and func["chart:mart_f__agg"] == "break"
    assert prot["chart:mart_f__agg"] == "exposed" and unknown == 0
    _, _, unknown = LLM.expand({"elements": [{"id": "col:mart.g.z", "functional": "silent", "exposed": False}],
                                "gate": "pass"}, uni)
    assert unknown == 1


def test_fake_replies_parse():
    item = "Provider change notice:\n- column a is now named a_v2\n\nDownstream elements (2):\nrel:mart.f col:mart.f.x\n"
    for m in ("claude-haiku-5-5", "gpt-6.1-sol"):
        LLM.parse_impact(LLM.fake_response(m, "You are the release reviewer", item))
    prefix = "You maintain\n=== FILE models/stage/s.sql (model s, layer stage, view) ===\nselect a from t\n=== END ===\n"
    item = "- column a is now named a_v2\nBuild log (failed models):\ns: error — column \"a\" does not exist\n"
    p = LLM.parse_maintain(LLM.fake_response("claude-sonnet-5-5", prefix, item))
    assert p["patches"][0]["model"] == "s" and "a_v2" in p["patches"][0]["sql"]


# ------------------------------------------------------------------ liveness
def test_stall_limit_covers_progress_free_steps():
    import re
    import yaml
    gates = yaml.safe_load((REPO / "config" / "gates.yaml").read_text())
    stall_s = float(gates["liveness"]["stall_minutes"]) * 60
    longest = 0.0
    for t in ("test_I09_selfcheck.py", "test_I05_executor.py"):
        longest += max(float(x) for x in re.findall(r"timeout=(\d+)", (REPO / "pilot" / t).read_text()))
    assert stall_s > longest + 600, f"stall limit {stall_s:.0f} s <= pilot tests {longest:.0f} s + one 600 s call"


# ------------------------------------------------------------------ statistics (known values)
def test_stats_known_values():
    lo, hi = ST.wilson(5, 10)
    assert abs(lo - 0.2366) < 1e-3 and abs(hi - 0.7634) < 1e-3
    assert abs(ST.fisher_exact(3, 1, 1, 3) - 0.4857) < 1e-3
    assert abs(ST.mcnemar_exact(1, 9) - 0.0215) < 1e-3
    assert abs(ST.wilcoxon([1, 2, 3, 4, 5, 6]) - 0.03125) < 1e-6
    assert ST.holm([0.01, 0.04, 0.03]) == [0.03, 0.06, 0.06]
    assert ST.f1(set(), set()) == 1.0 and ST.f1({1}, {2}) == 0.0
    assert ST.cliffs_delta([2, 3], [1, 1]) == 1.0
    assert ST.kappa(["a", "b", "a"], ["a", "b", "a"]) == 1.0
    a = ST.bootstrap_ci([0.0, 1.0] * 20, b=500)
    assert a == ST.bootstrap_ci([0.0, 1.0] * 20, b=500) and a[0] < 0.5 < a[1]


# ------------------------------------------------------------------ the fixture ladder (replayed PostgreSQL)
def _copy() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="fl-study-"))
    shutil.copytree(REPO, tmp / "repo", ignore=shutil.ignore_patterns(".git", ".venv", "runs", "results", "logs",
                                                                       ".data", ".fake_aws", "__pycache__", "data"))
    return tmp / "repo"


def _env(repo: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RH_", "FL_"))}
    env.update(RH_ROOT=str(repo), RH_FAKE_VENDOR="1", RH_FAKE_AWS="1", RH_RUN_ID="studytest",
               RH_FAKE_AWS_DIR=str(repo / ".fake_aws"), FL_PG_MODE="replay", FL_WORKERS="4",
               FL_PER_OP="1")              # a subset of the recorded fixture ladder (L14 runs the whole one)
    return env


def _digest(d: Path) -> dict:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(d.iterdir()) if p.is_file()}


@pytest.fixture(scope="module")
def ladder():
    repo = _copy()
    r = subprocess.run([sys.executable, "-m", "rh.runner", "--dry-run"], cwd=repo, env=_env(repo),
                       capture_output=True, text=True, timeout=3000)
    return repo, r


def test_fixture_ladder_passes(ladder):
    repo, r = ladder
    ex = json.loads((repo / "runs" / "exit.json").read_text())
    assert r.returncode == 0, ex
    cov = json.loads((repo / "runs" / "pilot_coverage.json").read_text())
    assert cov["missing"] == 0
    for st in ("events", "oracle", "static", "impact", "maintain", "verify"):
        assert (repo / "runs" / "full" / f"{st}.jsonl").stat().st_size > 0, st
    for t in ("t1_functional.csv", "t2_contrasts.csv", "t3_exposure.csv", "t5_maintainer.csv",
              "t6_gate_regret.csv", "t10_reply_format.csv", "t11_impacted_only.csv", "t12_outcome_classes.csv",
              "t12b_confusion.csv", "t13_warehouse.csv", "t14_noop_check.csv", "audit_sheet.csv", "summary.json"):
        assert (repo / "results" / t).exists(), t


def test_no_coverage_only_cell_was_sent(ladder):
    repo, _ = ladder
    for mode in ("pilot", "canary", "full"):
        for st in ("impact", "maintain"):
            for line in (repo / "runs" / mode / f"{st}.jsonl").read_text().splitlines():
                row = json.loads(line)
                assert row["meta"]["event_id"], f"{mode}/{st}: a plan-only cell reached the vendor"


def test_analysis_is_byte_reproducible(ladder):
    repo, _ = ladder
    first = _digest(repo / "results")
    code = "from paper import analysis; analysis.analyze()"
    r = subprocess.run([sys.executable, "-c", code], cwd=repo, env=_env(repo), capture_output=True, text=True,
                       timeout=1800)
    assert r.returncode == 0, r.stderr[-800:]
    assert _digest(repo / "results") == first


def test_audit_sheet_size(ladder):
    repo, _ = ladder
    rows = (repo / "results" / "audit_sheet.csv").read_text().splitlines()[1:]
    assert 0 < len(rows) <= 200
    assert all(r.count(",") >= 11 for r in rows)


def test_clock_is_frozen_in_both_builds():
    """Base and replay builds read one fixed instant, so a time-dependent model cannot change between them."""
    src = (REPO / "paper" / "dacomp.py").read_text()
    ns = {}
    exec(compile("import re\n" + src[src.index("FROZEN_NOW = "):src.index("def to_template")], "dacomp", "exec"), ns)
    assert "return freeze_clock(sql)" in src            # dialect() applies it to every model
    sql = ("select current_timestamp as a, current_date as b, now() as c, getdate() as d, "
           "date_diff('day', created_at, current_date()) as e, 'current_date' as lit, "
           "localtimestamp as f, today() as g from t")
    out = ns["freeze_clock"](sql)
    for tok in ("current_timestamp", "now()", "getdate()", "current_date()", "localtimestamp", "today()"):
        assert tok not in out.replace("'current_date'", "").replace("fl_now()", ""), tok
    assert "'current_date'" in out                     # string literals are left alone
    assert out.count("public.fl_now()") == 7
    assert ns["freeze_clock"](out) == out              # idempotent
    # v9: an apostrophe in a comment must not hide the rest of the model (dacomp_lever int_lever__posting_performance)
    sql2 = ("-- each posting's metrics\nselect case when p.state = 'published' then 1 end as s,\n"
            "  current_timestamp as calculated_at /* it's frozen */, now() as n\nfrom p")
    out2 = ns["freeze_clock"](sql2)
    assert "current_timestamp" not in out2 and "now()" not in out2.replace("fl_now()", ""), out2
    assert "-- each posting's metrics" in out2 and "/* it's frozen */" in out2   # comments untouched
    compat = (REPO / "paper" / "pgcompat.sql").read_text()
    assert f"timestamptz '{ns['FROZEN_NOW']}'" in compat and "FUNCTION public.fl_now()" in compat
