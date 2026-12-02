"""Mechanic handoff (scorecard.py handoff / tools/handoff.py): cleared by OBD with evidence, red flags with what to
look at, lift-only checks; VIN last 6 only, no personal data, fits a 390 px phone and one printed page.

Run: python -m unittest discover -s tests
"""
import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))
import handoff  # noqa: E402
import scorecard  # noqa: E402
from test_sheet import run, too_wide  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
MAX_TEXT_LINES = 40  # rough one-page limit for the text copy (the HTML holds the same items)


def fusion():
    return json.loads((FUSION / "scorecard.json").read_text(encoding="utf-8"))


def cleared_ids(sc):
    return [c["id"] for c in handoff.handoff_data(sc)["cleared"]]


class FusionHandoff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.d = cls.tmp / "fusion"
        cls.d.mkdir()
        shutil.copy(FUSION / "scorecard.json", cls.d / "scorecard.json")
        cls.out = run(["handoff", str(cls.d), "--out", str(cls.tmp / "handoff.html")])
        cls.html = (cls.tmp / "handoff.html").read_text(encoding="utf-8")
        cls.text = (cls.tmp / "handoff.txt").read_text(encoding="utf-8")
        cls.h = handoff.handoff_data(fusion())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_three_sections(self):
        for head in ("Cleared by OBD", "Red flags to confirm", "Checks only a lift can do"):
            self.assertIn(head, self.html)
        self.assertIn(self.text.strip(), self.out)  # the text copy is what the CLI prints

    def test_cleared_with_evidence(self):
        self.assertIn("No misfires: 0 / 0 / 0 / 0 / 0 / 0 (Mode 06, 12-01 scan)", self.text)
        self.assertIn("Warms up and holds temperature: peak 103 °C (12-01 drive log)", self.text)
        self.assertTrue(all(c["evidence"] for c in self.h["cleared"]))

    def test_red_flags_say_what_to_look_at(self):
        ids = [f["id"] for f in self.h["flags"]]
        self.assertEqual(sorted(ids), ["catalyst_b2", "evap", "idle_trims"])  # codes/MIL fold into the code line
        self.assertTrue(all(f["look"] for f in self.h["flags"]))
        self.assertIn("Codes: stored/pending P0430, P0457; permanent P0455, P0430, P0457", self.text)

    def test_lift_has_weak_spot_and_unchecked_inspection(self):
        self.assertIn("left halfshaft seal", self.text)
        self.assertTrue(self.h["lift"][0]["weak_spot"])
        lift_ids = {x["id"] for x in self.h["lift"]}
        self.assertIn("rust", lift_ids)  # assumed pass ("Not inspected; owner said assume it passes") = not checked
        self.assertNotIn("electrics_ac", lift_ids)  # the buyer's check, not a lift check

    def test_no_price_or_grade(self):
        for s in ("$", "Grade", "Walk away"):
            self.assertNotIn(s, self.text)

    def test_fits_a_phone_and_prints(self):
        self.assertEqual(too_wide(self.html), [])
        self.assertIn("@media print", self.html)
        self.assertIn("@page", self.html)
        self.assertIn("prefers-color-scheme: dark", self.html)
        self.assertNotRegex(self.html, r"https?://")

    def test_one_page(self):
        self.assertLessEqual(len(self.text.splitlines()), MAX_TEXT_LINES)

    def test_masked_vin_shows_nothing(self):
        self.assertNotIn("3FAHP0", self.html + self.text)
        self.assertNotIn("VIN", self.text)


class NeverClearedUnlessPassed(unittest.TestCase):
    def test_fusion_cleared_are_all_data_passes(self):
        sc = fusion()
        C = scorecard.check_map(sc)
        for cid in cleared_ids(sc):
            self.assertEqual(C[cid]["status"], "pass", cid)
            self.assertEqual(C[cid]["source"], "obd", cid)
            self.assertFalse(scorecard.is_assumed(C[cid]), cid)

    def test_any_check_set_to_pending_or_bad_leaves_cleared(self):
        base = fusion()
        for cid in cleared_ids(base):
            for st in ("pending", "warn", "fail", "na"):
                sc = copy.deepcopy(base)
                scorecard.check_map(sc)[cid]["status"] = st
                self.assertNotIn(cid, cleared_ids(sc), f"{cid} {st}")

    def test_assumed_or_inspection_pass_is_not_cleared(self):
        sc = fusion()
        C = scorecard.check_map(sc)
        C["misfires"]["detail"] = "Not inspected; owner said assume it passes"
        C["brakes"].update(status="pass", detail="Pads look fine")  # passed, but by eye, not OBD
        ids = cleared_ids(sc)
        self.assertNotIn("misfires", ids)
        self.assertNotIn("brakes", ids)

    def test_all_pending_scorecard_clears_nothing(self):
        sc = fusion()
        for c in sc["checks"]:
            c["status"] = "pending"
        h = handoff.handoff_data(sc)
        self.assertEqual(h["cleared"], [])
        self.assertIn("Nothing passed", handoff.handoff_html(h, "t"))


class Privacy(unittest.TestCase):
    def test_vin_last_six_only(self):
        sc = fusion()
        sc["vehicle"]["vin"] = "1HGCM82633A004352"  # synthetic test VIN
        C = scorecard.check_map(sc)
        C["leaks"].update(status="fail", detail="Tag on frame reads 1HGCM82633A004352")
        h = handoff.handoff_data(sc)
        out = handoff.handoff_html(h, "t") + handoff.handoff_text(h)
        self.assertIn("VIN …004352", out)
        self.assertNotIn("1HGCM8263", out)

    def test_no_seller_name_phone_email_or_location(self):
        sc = fusion()  # synthetic personal data below; none of it may reach the handoff
        sc["listing"].update(seller_name="Dwight Okafor", seller_phone="(555) 867-5309",
                             contact={"email": "dwight.okafor@example.com"})
        sc["vehicle"]["location"] = "Riverton"
        sc["notes"].append("Seller Dwight Okafor, call 555-867-5309, lives in Riverton")
        sc["seller_questions"] = ["Ask Dwight about the timing belt"]
        C = scorecard.check_map(sc)
        C["leaks"].update(status="fail", detail="Dwight says text 555.867.5309 or dwight.okafor@example.com; drip seen in Riverton")
        C["tires"].update(status="warn", detail="Okafor replaced them, call (555) 867-5309")
        h = handoff.handoff_data(sc)
        out = handoff.handoff_html(h, "t") + handoff.handoff_text(h)
        for s in ("Dwight", "Okafor", "867-5309", "867.5309", "5309", "example.com", "Riverton"):
            self.assertNotIn(s, out, s)
        self.assertIn("Confirm:", out)  # the leak flag itself still shows, scrubbed

    def test_escapes_text(self):
        sc = fusion()
        sc["repairs"][0]["item"] = "<script>x</script>"
        self.assertNotIn("<script>x", handoff.handoff_html(handoff.handoff_data(sc), "t"))


class OnePage(unittest.TestCase):
    def test_caps_with_more_lines(self):
        sc = fusion()
        sc["model_issues"] += [{"area": f"Weak spot {i}", "problem": "Wears out", "signs": "Noise",
                                "this_car": "not_checked"} for i in range(20)]
        for c in sc["checks"]:
            if c["source"] == "inspection":
                c["status"] = "fail"
                c["detail"] = "Found during the walkaround"
        sc["checks"] += [dict(scorecard.check_map(sc)["misfires"], id=f"extra_{i}", label=f"Extra OBD check {i}")
                         for i in range(10)]
        h = handoff.handoff_data(sc)
        for k in ("cleared", "flags", "lift"):
            self.assertLessEqual(len(h[k]), handoff.CAPS[k], k)
            self.assertGreater(h[f"{k}_more"], 0, k)
        text = handoff.handoff_text(h)
        self.assertLessEqual(len(text.splitlines()), MAX_TEXT_LINES)
        self.assertEqual(text.count("more"), 3)
        self.assertEqual(too_wide(handoff.handoff_html(h, "t")), [])


if __name__ == "__main__":
    unittest.main()
