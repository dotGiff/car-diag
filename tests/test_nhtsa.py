"""NHTSA complaint counting (tools/nhtsa.py) on a mocked API response: no network.

Run: python -m unittest discover -s tests
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import nhtsa  # noqa: E402

# Shape of api.nhtsa.gov/complaints/complaintsByVehicle: components joined with a bare ",",
# names that themselves contain ", ".
RESPONSE = {"count": 4, "results": [
    {"odiNumber": 1, "components": "SERVICE BRAKES, HYDRAULIC", "summary": "brake pedal soft"},
    {"odiNumber": 2, "components": "ENGINE,FUEL SYSTEM, GASOLINE", "summary": "stalls, fuel smell"},
    {"odiNumber": 3, "components": "SERVICE BRAKES, HYDRAULIC,SERVICE BRAKES, AIR", "summary": "brakes"},
    {"odiNumber": 4, "components": "", "summary": "no component"},
]}


class Components(unittest.TestCase):
    def test_split_keeps_names_with_comma_space(self):  # issue #57
        self.assertEqual(nhtsa.split_components("ENGINE,FUEL SYSTEM, GASOLINE"),
                         ["ENGINE", "FUEL SYSTEM, GASOLINE"])
        self.assertEqual(nhtsa.split_components("SERVICE BRAKES, HYDRAULIC"), ["SERVICE BRAKES, HYDRAULIC"])

    def test_complaints_count_whole_component_names(self):  # issue #57
        with mock.patch.object(nhtsa, "get", return_value=RESPONSE) as get:
            out = nhtsa.complaints("FORD", "FUSION", 2012)
        get.assert_called_once()
        counts = {t["component"]: t["count"] for t in out["top"]}
        self.assertEqual(counts, {"SERVICE BRAKES, HYDRAULIC": 2, "ENGINE": 1, "FUEL SYSTEM, GASOLINE": 1,
                                  "SERVICE BRAKES, AIR": 1, "UNKNOWN": 1})
        for bogus in ("HYDRAULIC", "GASOLINE", "AIR", "SERVICE BRAKES", "FUEL SYSTEM"):
            self.assertNotIn(bogus, counts)
        self.assertEqual(out["total_complaints"], 4)


if __name__ == "__main__":
    unittest.main()
