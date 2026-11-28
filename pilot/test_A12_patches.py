"""A12: maintainer replies patch models that exist, and every patch could be verified (rebuilt and scanned)."""
from conftest import read_jsonl


def test_patches(runs):
    ver = read_jsonl(runs / "pilot" / "verify.jsonl")
    assert ver, "no maintainer patch reached the verify stage"
    for v in ver:
        assert not v.get("note", "").startswith("verify error"), v["note"]
    known = sum(1 for v in ver if v["patched"])
    assert known >= len(ver) / 2, f"only {known} of {len(ver)} replies patch a model of the warehouse"
