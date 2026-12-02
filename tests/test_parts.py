"""Parts and fitment records (tools/parts.py): the no-premature-parts gate, the record format, labels, privacy.
All offline: the web lookups happen in the /parts skill at run time, never here.

Run: python -m unittest discover -s tests
"""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import parts  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
FIX = ROOT / "tests" / "fixtures" / "parts"
GASKET = FIX / "fusion_upper_intake_gasket.json"          # real lookup 2026-12-02, sources opened
CONVERTER = FIX / "fusion_bank2_manifold_converter.json"  # real lookup 2026-12-02, sources opened
CONFIRMED = ["booster port: repeat spray hit, still hit with the joint taped"]


def load(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


def scan(file, taken, cat_b2="FAIL", misfire=0.0, codes=()):
    """Synthetic scan record (scan_data schema, only the fields the gate reads)."""
    rows = [{"mid": 0x21, "status": "PASS", "value": 0.12},
            {"mid": 0x22, "status": cat_b2, "value": 0.55 if cat_b2 == "FAIL" else 0.2}]
    rows += [{"mid": 0xA1 + c, "cylinder": c, "value": misfire, "status": "PASS"} for c in range(1, 7)]
    return {"file": file, "taken_at": taken, "codes": {"stored": list(codes), "pending": [], "permanent": []},
            "mode06": rows}


class Category(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(parts.category("upper intake manifold gasket"), "intake_leak")
        self.assertEqual(parts.category("PCV hose"), "intake_leak")
        self.assertEqual(parts.category("bank 2 manifold catalytic converter"), "catalyst")
        self.assertEqual(parts.category("exhaust manifold with catalyst"), "catalyst")
        self.assertEqual(parts.category("thermostat"), "other")

    def test_review_repros(self):
        for part, want in [("intake camshaft position sensor", "other"), ("intake air temperature sensor", "other"),
                           ("intake cam solenoid", "other"), ("IAT sensor", "other"),
                           ("intake manifold runner control actuator", "other"),
                           ("front exhaust manifold", "catalyst"), ("Exhaust Manifold And Catalyst Assy", "catalyst"),
                           ("pre-cat", "catalyst"), ("precat", "catalyst"), ("exhaust manifold gasket", "other"),
                           ("MAP sensor seal", "intake_leak"), ("MAP sensor", "other"), ("vacuum hose", "intake_leak"),
                           ("brake booster port grommet", "intake_leak"), ("intake tube", "intake_leak"),
                           ("throttle body gasket", "intake_leak")]:
            self.assertEqual(parts.category(part), want, part)

    def test_stated_category(self):
        self.assertEqual(parts.pick_category("front exhaust manifold", "other")[0], "catalyst")
        self.assertIsNotNone(parts.pick_category("front exhaust manifold", "other")[1])
        self.assertIsNotNone(parts.pick_category("upper intake gasket", "catalyst")[1])
        # stricter is allowed: an "other" part can be gated as a catalyst or intake part
        self.assertEqual(parts.pick_category("downpipe assembly", "catalyst"), ("catalyst", None))
        self.assertIsNotNone(parts.pick_category("thermostat", "nonsense")[1])

    def test_log_start(self):
        self.assertEqual(parts.log_start(FUSION / "logs" / "2026-11-28_warm_idle_2500.csv"), "2026-11-28T11:46")
        self.assertEqual(parts.log_start(Path("2026-12-05_0930_warm_idle_2500.csv")), "2026-12-05T09:30")

    def test_bank(self):
        self.assertEqual(parts.bank_of("bank 2 manifold catalytic converter"), 2)
        self.assertEqual(parts.bank_of("B1 converter"), 1)
        self.assertIsNone(parts.bank_of("catalytic converter"))


class GateFusion(unittest.TestCase):
    """The real Fusion data: vacuum leak at idle (test B), B2 catalyst failing, no misfires."""

    def test_gasket_needs_a_physical_check(self):
        g = parts.gate(FUSION, "upper intake manifold gasket")
        self.assertFalse(g["open"])
        self.assertTrue(any("physical" in r for r in g["reasons"]))

    def test_gasket_open_with_pattern_and_confirmed_hit(self):
        g = parts.gate(FUSION, "upper intake manifold gasket", confirmed=CONFIRMED)
        self.assertTrue(g["open"], g["reasons"])
        self.assertTrue(any("vacuum_leak" in e for e in g["evidence"]))

    def test_converter_blocked_while_lean(self):
        g = parts.gate(FUSION, "bank 2 manifold catalytic converter", confirmed=["anything"])
        self.assertFalse(g["open"])
        self.assertTrue(any("lean running not ruled out" in r for r in g["reasons"]))
        # no misfires on the real data; B2 fails, but only the 12-01 scan is after test B (11-28 11:46):
        # the 11-28 11:27 key-on scan came before it, so it doesn't count
        self.assertTrue(any("misfires 0" in e for e in g["evidence"]))
        self.assertTrue(any("fails in 1 scan(s)" in r for r in g["reasons"]))

    def test_front_exhaust_manifold_gets_catalyst_rules(self):
        g = parts.gate(FUSION, "front exhaust manifold", confirmed=["x"], supported_by=["y"],
                       evidence=["logs/2026-12-01_test_drive.csv"])
        self.assertEqual(g["category"], "catalyst")
        self.assertFalse(g["open"])

    def test_intake_sensor_not_opened_by_vacuum_leak(self):
        g = parts.gate(FUSION, "intake camshaft position sensor", confirmed=CONFIRMED)
        self.assertEqual(g["category"], "other")
        self.assertFalse(g["open"])

    def test_stated_category_cant_loosen(self):
        g = parts.gate(FUSION, "bank 2 manifold catalytic converter", stated="other", confirmed=["x"],
                       supported_by=["y"], evidence=["logs/2026-12-01_test_drive.csv"])
        self.assertFalse(g["open"])
        self.assertTrue(any("doesn't match" in r for r in g["reasons"]))

    def test_other_part_needs_verdict_file_and_check(self):
        g = parts.gate(FUSION, "thermostat")
        self.assertFalse(g["open"])
        self.assertEqual(len(g["reasons"]), 3)
        g = parts.gate(FUSION, "thermostat", confirmed=["upper hose cold at 90 C"],
                       supported_by=["cooling_check: thermostat stuck_open, confirmed at cruise"],
                       evidence=["logs/2026-12-01_test_drive.csv"])
        self.assertTrue(g["open"], g["reasons"])
        g = parts.gate(FUSION, "thermostat", confirmed=["x"], supported_by=["y"], evidence=["logs/nope.csv"])
        self.assertFalse(g["open"])
        self.assertTrue(any("not found" in r for r in g["reasons"]))


class GateCatalystRules(unittest.TestCase):
    """Synthetic scans, with lean_check stubbed to 'normal' (no lean running) so only the scan rules decide."""

    def setUp(self):
        self._orig = parts.lean_check.analyse_trims
        parts.lean_check.analyse_trims = lambda p: {"verdict": {"pattern": "normal", "scope": None, "lean": False,
                                                                "confidence": "high"}}

    def tearDown(self):
        parts.lean_check.analyse_trims = self._orig

    def g(self, scans):
        # the Fusion's test B log is dated 2026-11-28: only scans on or after that day count
        return parts.gate(FUSION, "bank 2 manifold catalytic converter", scans=scans)

    def test_open_after_two_fails(self):
        r = self.g([scan("s1", "2026-12-05T08:00"), scan("s2", "2026-12-09T08:00")])
        self.assertTrue(r["open"], r["reasons"])

    def test_one_fail_is_not_enough(self):
        r = self.g([scan("s1", "2026-12-05T08:00")])
        self.assertFalse(r["open"])

    def test_fails_before_test_b_dont_count(self):
        r = self.g([scan("s0", "2026-11-01T08:00"), scan("s1", "2026-12-05T08:00")])
        self.assertFalse(r["open"])

    def test_misfires_block(self):
        r = self.g([scan("s1", "2026-12-05T08:00"), scan("s2", "2026-12-09T08:00", misfire=3.0)])
        self.assertFalse(r["open"])
        r = self.g([scan("s1", "2026-12-05T08:00"), scan("s2", "2026-12-09T08:00", codes=["P0304"])])
        self.assertFalse(r["open"])

    def test_same_day_scan_counts_only_after_test_b_time(self):
        # test B log started 2026-11-28 11:46
        self.assertFalse(self.g([scan("s0", "2026-11-28T11:27"), scan("s1", "2026-12-05T08:00")])["open"])
        self.assertTrue(self.g([scan("s0", "2026-11-28T12:30"), scan("s1", "2026-12-05T08:00")])["open"])

    def test_bank_1_failing_doesnt_open_bank_2(self):
        r = self.g([scan("s1", "2026-12-05T08:00", cat_b2="PASS"), scan("s2", "2026-12-09T08:00", cat_b2="PASS")])
        self.assertFalse(r["open"])


class RecordFormat(unittest.TestCase):
    def test_fixtures_are_valid(self):
        self.assertEqual(parts.validate(load(GASKET)), [])
        self.assertEqual(parts.validate(load(CONVERTER)), [])

    def test_every_entry_needs_a_source_and_date(self):
        lk = load(GASKET)
        del lk["oem"][0]["source_url"]
        lk["aftermarket"][0]["checked"] = "last week"
        errs = parts.validate(lk)
        self.assertTrue(any("oem[0]: source_url" in e for e in errs))
        self.assertTrue(any("aftermarket[0]: checked" in e for e in errs))

    def test_price_label_must_be_approximate(self):
        lk = load(GASKET)
        lk["oem"][0]["price_label"] = "exact"
        self.assertTrue(any("price_label" in e for e in parts.validate(lk)))

    def test_finalize_labels_every_price(self):
        g = parts.gate(FUSION, "upper intake manifold gasket", confirmed=CONFIRMED)
        rec = parts.finalize(load(GASKET), g, FUSION)
        for name in parts.ENTRY_LISTS:
            for e in rec[name]:
                if e.get("price_usd") is not None:
                    self.assertEqual(e["price_label"], "approximate")
        self.assertEqual(rec["status"], "offered")
        self.assertIn("3.0L V6", rec["vehicle"]["description"])

    def test_blocked_refused_unless_research(self):
        g = parts.gate(FUSION, "bank 2 manifold catalytic converter")
        with self.assertRaises(ValueError):
            parts.finalize(load(CONVERTER), g, FUSION)
        rec = parts.finalize(load(CONVERTER), g, FUSION, research=True)
        self.assertEqual(rec["status"], "research_only")
        self.assertFalse(rec["gate"]["open"])


class Privacy(unittest.TestCase):
    def test_location_keys_refused(self):
        for key in ("zip", "city", "address", "location"):
            lk = load(GASKET)
            lk["availability"][0][key] = "somewhere"
            self.assertTrue(any("location" in e for e in parts.validate(lk)), key)
        lk = load(GASKET)
        lk["search"] = {"zip_code": "x"}
        self.assertTrue(parts.validate(lk))

    def test_zip_in_seller_refused_but_part_numbers_fine(self):
        lk = load(GASKET)
        lk["availability"][0]["seller"] = "AutoZone 80202"
        self.assertTrue(any("ZIP" in e for e in parts.validate(lk)))
        # Fel-Pro MS 97194 has five digits: part numbers must not trip the ZIP check
        self.assertEqual(parts.validate(load(GASKET)), [])

    def test_full_vin_refused(self):
        lk = load(GASKET)
        lk["vehicle"] = {"vin": "1FAHP3F20CL123456"}
        self.assertTrue(any("VIN" in e for e in parts.validate(lk)))

    def test_saved_files_have_no_location(self):
        for p in (GASKET, CONVERTER, FUSION / "parts.json"):
            text = p.read_text(encoding="utf-8").lower()
            for word in ('"zip', '"city', '"address', '"location'):
                self.assertNotIn(word, text, p)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.d = self.tmp / "car"
        shutil.copytree(FUSION, self.d, ignore=shutil.ignore_patterns("*.html", "*photos*", "parts.json"))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_cli(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = parts.main(list(args))
        return rc, buf.getvalue()

    def test_add_show_roundtrip(self):
        rc, out = self.run_cli("add", str(self.d), str(CONVERTER))
        self.assertEqual(rc, 2)
        self.assertIn("NOT SAVED", out)
        self.assertFalse((self.d / "parts.json").exists())
        rc, _ = self.run_cli("add", str(self.d), str(CONVERTER), "--research")
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("add", str(self.d), str(GASKET), "--confirmed", CONFIRMED[0])
        self.assertEqual(rc, 0)
        rc, out = self.run_cli("show", str(self.d))
        self.assertIn("9L8Z-9H486-B", out)
        self.assertIn("AE5Z-5G232-B", out)
        self.assertIn("RESEARCH ONLY", out)
        self.assertIn("(approximate)", out)
        self.assertIn("source: https://", out)
        data = load(self.d / "parts.json")
        self.assertEqual([x["status"] for x in data["lookups"]], ["research_only", "offered"])
        # re-adding the same part on the same day replaces it, no duplicates
        self.run_cli("add", str(self.d), str(GASKET), "--confirmed", CONFIRMED[0])
        self.assertEqual(len(load(self.d / "parts.json")["lookups"]), 2)

    def test_blocked_converter_never_saved_as_offered(self):
        ok = ["--supported-by", "wiper check", "--evidence", "logs/2026-12-01_test_drive.csv", "--confirmed", "x"]
        attacks = [["--part", "wiper blade"] + ok, ["--category", "other"] + ok, ["--category", "intake_leak"] + ok,
                   ["--part", "upper intake manifold gasket", "--confirmed", "x"]]
        for extra in attacks:
            rc, out = self.run_cli("add", str(self.d), str(CONVERTER), *extra)
            self.assertNotEqual(rc, 0, extra)
            self.assertFalse((self.d / "parts.json").exists(), extra)
        lk = load(CONVERTER)
        lk["category"] = "other"
        sneaky = self.tmp / "sneaky.json"
        sneaky.write_text(json.dumps(lk))
        self.assertNotEqual(self.run_cli("add", str(self.d), str(sneaky), *ok)[0], 0)
        self.assertFalse((self.d / "parts.json").exists())
        self.run_cli("add", str(self.d), str(CONVERTER), "--research", *ok)
        self.assertEqual([x["status"] for x in load(self.d / "parts.json")["lookups"]], ["research_only"])

    def test_invalid_lookup_not_saved(self):
        bad = self.tmp / "bad.json"
        lk = load(GASKET)
        lk["oem"][0]["source_url"] = ""
        bad.write_text(json.dumps(lk))
        rc, out = self.run_cli("add", str(self.d), str(bad), "--confirmed", "x")
        self.assertEqual(rc, 1)
        self.assertFalse((self.d / "parts.json").exists())

    def test_gate_exit_codes(self):
        self.assertEqual(self.run_cli("gate", str(self.d), "--part", "bank 2 catalytic converter")[0], 2)
        self.assertEqual(self.run_cli("gate", str(self.d), "--part", "upper intake gasket",
                                      "--confirmed", "x")[0], 0)


if __name__ == "__main__":
    unittest.main()
