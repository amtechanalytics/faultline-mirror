"""C10: the TLC census found real schema differences, so the natural stratum is not empty."""
import json

from conftest import fake, read_jsonl


def test_natural_stratum(runs):
    census = json.loads((runs / "shared" / "census.json").read_text())
    months = {(r["provider"], r["month"]) for r in census}
    if not fake():
        assert len(months) >= 4 * 60, f"census read only {len(months)} provider-months"
    failed = json.loads((runs / "shared" / "census_failures.json").read_text()) \
        if (runs / "shared" / "census_failures.json").exists() else []
    assert len(failed) <= 0.02 * max(1, len(months) + len(failed)), f"unreadable provider-months: {failed[:5]}"
    nat = [e for e in read_jsonl(runs / "shared" / "events_all.jsonl") if e["stratum"] == "natural"]
    assert nat, "no natural events"
    assert all(e["warehouse"] == "tlc" for e in nat)
