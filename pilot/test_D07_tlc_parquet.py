"""D07: the TLC slices were read (parquet on the instance) with every column the models and the overlay need, and
with the planned slice size."""
import json

from conftest import fake


def test_tlc_provider_files(runs):
    cat = json.loads((runs / "shared" / "files" / "tlc" / "catalog.json").read_text())
    need = {"yellow": ["VendorID", "tpep_pickup_datetime", "PULocationID", "fare_amount"],
            "green": ["VendorID", "lpep_pickup_datetime", "PULocationID", "fare_amount"],
            "fhv": ["dispatching_base_num", "pickup_datetime", "PUlocationID", "Affiliated_base_number"],
            "fhvhv": ["hvfhs_license_num", "dispatching_base_num", "PULocationID", "base_passenger_fare"],
            "zones": ["LocationID", "Borough", "Zone", "service_zone"]}
    for prov, cols in need.items():
        p = cat["providers"][prov]
        assert set(cols) <= set(p["header"]), f"{prov}: missing {sorted(set(cols) - set(p['header']))}"
        if not fake() and prov != "zones":
            assert p["rows"] == 20000, f"{prov}: slice has {p['rows']} rows, planned 20000"
        assert p["rows"] > 0
