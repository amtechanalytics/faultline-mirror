"""D10: the held-out projects were found and the port gate decided (jaffle always ports; the DAComp-DE draw, or the
pre-registered fallback, is recorded with a reason for every excluded project)."""
import json


def test_port_gate(runs):
    gate = json.loads((runs / "shared" / "port_gate.json").read_text())
    assert gate.get("decided"), "port gate made no decision"
    assert any(p["ported"] for p in gate["jaffle"]), "jaffle-shop-classic did not port"
    assert gate["dacomp"], "no dbt project found in the DAComp-DE archive (layout differs from the expected one)"
    for p in gate["dacomp"]:
        assert p["ported"] or p["reason"], f"{p['project']}: excluded without a reason"
    built = [d.name for d in (runs / "shared" / "wh").iterdir() if (d / "base.json").exists()]
    assert "jaffle" in built
