"""D09: the CMS state slices have the planned size, one state each, real column names, and CPT text dropped."""
import json

from conftest import fake


def test_cms_provider_files(runs):
    cat = json.loads((runs / "shared" / "files" / "cms" / "catalog.json").read_text())
    for st in ("il", "tx", "ca"):
        p = cat["providers"][st]
        assert "HCPCS_Desc" not in p["header"], "AMA CPT descriptions must be dropped"
        for c in ("Rndrng_NPI", "Rndrng_Prvdr_State_Abrvtn", "HCPCS_Cd", "Place_Of_Srvc"):
            assert c in p["header"], f"{st}: missing {c}"
        if not fake():
            assert p["rows"] == 5000, f"{st}: {p['rows']} rows, planned 5000"
    toks = {v["value"] for v in cat["scope_tokens"].values()}
    assert {"IL", "TX", "CA"} <= toks, f"each slice must hold its own state: {sorted(toks)}"
