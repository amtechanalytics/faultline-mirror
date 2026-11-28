"""S27: before any change, the lineage policy (P2) leaves nothing readable that it should protect, and the
name-based policy (P1) applies a row policy where its scope column names are present (the base the change-caused
labels are measured against)."""
import json


def test_base_protection(runs):
    from paper import oracle as O
    for p in sorted((runs / "shared" / "wh").glob("*/base.json")):
        b = json.loads(p.read_text())
        st = O.exposure_state(b["scan"]["P2"])
        exposed = sorted(el for el, v in st.items() if v["exposed"])
        assert not exposed, f"{b['warehouse']}: P2 base exposes {exposed[:6]}"
        roles = {r for e in b["scan"]["P1"]["rels"].values() for r in e["roles"]}
        assert roles, f"{b['warehouse']}: no analyst role was scanned"
