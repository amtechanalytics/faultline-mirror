"""S22: the pilot's events are the first event of each (wh_kind, op_family, stratum) in the one fixed event order,
so the canary's probes extend the pilot's and every later stage uses the same items."""
from conftest import read_jsonl


def test_pilot_probes_are_first_of_fixed_order(runs, cfg):
    from paper import events as E
    allev = read_jsonl(runs / "shared" / "events_all.jsonl")
    pilot = read_jsonl(runs / "pilot" / "events.jsonl")
    want = E.select_probes(allev, int(cfg.plan["pilot_per_cell"]))
    assert [e["event_id"] for e in pilot] == [e["event_id"] for e in want]
    ids = {e["event_id"] for e in pilot}
    for st in ("oracle", "static"):
        got = {r["event_id"] for r in read_jsonl(runs / "pilot" / f"{st}.jsonl")}
        assert got == ids, f"{st}: events differ from the probe set"
    imp = {r["meta"]["event_id"] for r in read_jsonl(runs / "pilot" / "impact.jsonl")}
    assert imp == ids, "impact: events differ from the probe set"
