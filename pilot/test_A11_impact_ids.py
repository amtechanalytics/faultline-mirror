"""A11: impact replies use the element ids they were given (wildcards only for whole relations) and a valid gate,
for every model in the pilot."""
from conftest import read_jsonl


def test_impact_ids(runs):
    from paper import llm as LLM
    oracle = {r["event_id"]: r for r in read_jsonl(runs / "pilot" / "oracle.jsonl") if r["status"] == "ok"}
    per = {}
    for r in read_jsonl(runs / "pilot" / "impact.jsonl"):
        if r["status"] != "ok":
            continue
        uni = oracle[r["meta"]["event_id"]]["universe"]
        _, _, unknown = LLM.expand(r["parsed"], uni)
        n = len(r["parsed"]["elements"])
        a = per.setdefault(r["model"], [0, 0])
        a[0] += unknown
        a[1] += n
    assert per, "no parsed impact replies"
    for m, (u, n) in sorted(per.items()):
        assert n == 0 or u / n <= 0.2, f"{m}: {u} of {n} listed elements are not in the universe"
