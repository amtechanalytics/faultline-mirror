"""S21: replaying an event twice gives identical oracle labels (the oracle is a pure function of the files)."""
import json

import pytest

from conftest import fake, read_jsonl


def test_replay_twice_identical(runs):
    if fake():
        pytest.skip("dry run: replay cache answers each statement once in recorded order")
    import paper
    from paper import oracle as O
    from rh.context import Context
    ctx = Context(mode="pilot")
    ws = paper.workspace(ctx)
    ev = read_jsonl(runs / "pilot" / "events.jsonl")[0]
    wh, cat, base = ws[ev["warehouse"]]
    a = O.replay(wh, cat, base, ev, tag="r1")
    b = O.replay(wh, cat, base, ev, tag="r2")
    for k in ("functional", "P0", "P1", "P2"):
        assert json.dumps(a[k], sort_keys=True) == json.dumps(b[k], sort_keys=True), k
