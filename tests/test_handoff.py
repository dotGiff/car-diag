"""Mechanic handoff (scorecard.py handoff / tools/handoff.py): cleared by OBD with evidence that exists, red flags
with fixed "look at" text, lift-only checks; VIN last 6 only, no personal data or prices, fits a 390 px phone and
one printed page, nothing pending dropped silently.

Run: python -m unittest discover -s tests
"""
import copy
import json
import os
import re
import shutil
import subprocess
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
MAX_TEXT_LINES = 50  # rough one-page limit for the text copy (the HTML holds the same items)
VIN = "1HGCM82633A004352"  # synthetic test VIN


def fusion():
    return json.loads((FUSION / "scorecard.json").read_text(encoding="utf-8"))


def build(sc, d=FUSION):
    h = handoff.handoff_data(sc, d)
    return h, handoff.handoff_text(h) + "\n" + handoff.handoff_html(h, "t")


def cleared_ids(sc, d=FUSION):
    return [c["id"] for c in handoff.handoff_data(sc, d)["cleared"]]


def pdf_pages(html_text):
    """Pages when Chrome prints it (None when Chrome isn't installed)."""
    chrome = next((p for p in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                               shutil.which("google-chrome") or "", shutil.which("chromium") or "") if p and os.path.exists(p)), None)
    if not chrome:
        return None
    with tempfile.TemporaryDirectory() as td:
        src, pdf = Path(td) / "h.html", Path(td) / "h.pdf"
        src.write_text(html_text, encoding="utf-8")
        subprocess.run([chrome, "--headless", "--disable-gpu", "--no-pdf-header-footer", f"--print-to-pdf={pdf}",
                        src.as_uri()], capture_output=True, timeout=60)
        if not pdf.exists():
            return None
        m = re.findall(rb"/Count (\d+)", pdf.read_bytes())
        return max(int(x) for x in m) if m else None


class FusionHandoff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.d = cls.tmp / "fusion"
        shutil.copytree(FUSION, cls.d)
        cls.out = run(["handoff", str(cls.d), "--out", str(cls.tmp / "handoff.html")])
        cls.html = (cls.tmp / "handoff.html").read_text(encoding="utf-8")
        cls.text = (cls.tmp / "handoff.txt").read_text(encoding="utf-8")
        cls.h = handoff.handoff_data(fusion(), FUSION)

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
        self.assertIn("From an OBD-II scan (12-01) and a drive log (12-01).", self.text)

    def test_red_flags_say_what_to_look_at(self):
        ids = [f["id"] for f in self.h["flags"]]
        self.assertEqual(sorted(i for i in ids if i), ["catalyst_b2", "evap", "idle_trims"])
        self.assertTrue(all(f["look"] for f in self.h["flags"]))
        self.assertIn("Check engine light on. Codes: stored/pending P0430, P0457; permanent P0455, P0430, P0457", self.text)
        self.assertIn("Known weak spots the data showed", self.text)  # this_car "yes" from the data, one line

    def test_lift_has_weak_spot_and_unchecked_inspection(self):
        self.assertIn("left halfshaft seal", self.text)
        self.assertTrue(self.h["lift"][0]["weak_spot"])
        lift_ids = {x["id"] for x in self.h["lift"]}
        self.assertIn("rust", lift_ids)  # assumed pass ("Not inspected; owner said assume it passes") = not checked
        self.assertNotIn("electrics_ac", lift_ids)  # the buyer's check, listed under "Buyer checks"
        self.assertIn("Buyer checks, not for the lift:", self.text)
        self.assertIn("Recall/TSB check by VIN: Electric power steering", self.text)
        self.assertIn("Not checked by OBD: Stock engine calibration", self.text)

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
        self.assertTrue(all(len(x) <= handoff.LINE_MAX for x in self.text.splitlines()))
        pages = pdf_pages(self.html)
        if pages is not None:
            self.assertEqual(pages, 1)

    def test_masked_vin_shows_nothing(self):
        self.assertNotIn("3FAHP0", self.html + self.text)
        self.assertNotIn("VIN …", self.text)


class NeverClearedUnlessBacked(unittest.TestCase):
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

    def test_no_scan_or_log_recorded_clears_nothing(self):
        sc = fusion()
        sc["drive"] = {}
        h, out = build(sc)
        self.assertEqual(h["cleared"], [])
        self.assertIn("No OBD scan yet.", out)
        self.assertNotIn("12-01 scan", out)
        self.assertIn("Not checked by OBD:", out)  # the hand-set passes are listed, not dropped
        self.assertIn("No misfires", out)

    def test_hand_set_pass_on_fresh_scorecard_is_not_cleared(self):
        sc = fusion()
        sc["drive"] = {}
        for c in sc["checks"]:
            c.update(status="pending", value=None, detail=None)
        scorecard.check_map(sc)["misfires"]["status"] = "pass"
        h, out = build(sc)
        self.assertEqual(h["cleared"], [])
        self.assertIn("Nothing passed", out)

    def test_recorded_files_must_exist(self):
        sc = fusion()
        sc["drive"]["scan"] = "scans/scan_2026-12-09_0900.md"  # recorded, but not on disk
        h, out = build(sc)
        ids = [c["id"] for c in h["cleared"]]
        self.assertNotIn("misfires", ids)
        self.assertIn("cooling", ids)  # the drive log still exists
        self.assertIn("No OBD scan yet; from a drive log (12-01) only.", out)
        self.assertEqual(cleared_ids(fusion(), d=None), [])  # no vehicle dir: nothing can be backed

    def test_vin_mismatch_empties_cleared(self):
        for st in ("fail", "pending"):
            sc = fusion()
            scorecard.check_map(sc)["vin_match"]["status"] = st
            h, out = build(sc)
            self.assertEqual(h["cleared"], [], st)
            self.assertIn("re-check everything", out, st)
            self.assertNotIn("No misfires", out.split("RED FLAGS")[0], st)
        sc = fusion()
        scorecard.check_map(sc)["vin_match"]["status"] = "fail"
        self.assertIn("Scan VIN doesn't match the car: re-check everything", build(sc)[1])


class WeakSpots(unittest.TestCase):
    def test_seller_yes_and_check_by_vin_and_odd_values(self):
        sc = fusion()
        sc["model_issues"] = [
            {"area": "Water pump", "problem": "Leaks coolant", "signs": "Crust at the pump", "this_car": "yes",
             "this_car_note": "Seller: Dwight says it drips, call 867-5309"},
            {"area": "PTU", "problem": "Overheats", "this_car": "check_by_vin"},
            {"area": "Rear subframe", "problem": "Rots", "this_car": "maybe"},
            {"area": "Throttle body", "problem": "Limp mode", "this_car": "no_sign"}]
        h, out = build(sc)
        self.assertIn("Water pump (seller says yes)", out)
        self.assertIn("Crust at the pump", out)
        self.assertNotIn("Dwight", out)  # this_car_note is never printed
        self.assertIn("Recall/TSB check by VIN: PTU", out)
        self.assertIn("Rear subframe: Rots", out)
        self.assertNotIn("Throttle body", out)

    def test_previsit_issue_yes_still_shows(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            d = tmp / "fusion"
            shutil.copytree(FUSION, d)
            env = dict(os.environ, CAR_DIAG_VOICE="0")
            r = subprocess.run([sys.executable, str(ROOT / "tools" / "previsit.py"), "answer", str(d), "--from", "seller",
                                "--quote", "pump was weeping", "--issue", "water_pump", "yes"],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = run(["handoff", str(d), "--out", str(tmp / "h.html")])
            self.assertIn("Water pump (seller says yes)", out)
            self.assertNotIn("weeping", out)  # the seller's words stay out
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Privacy(unittest.TestCase):
    def test_vin_last_six_only(self):
        sc = fusion()
        sc["vehicle"]["vin"] = VIN
        C = scorecard.check_map(sc)
        C["rust"].update(status="fail", value=f"IMG_{VIN}.jpg", detail=f"see photo IMG_{VIN}.jpg and VIN{VIN}")
        C["leaks"].update(status="warn", value=VIN.lower(), detail=f"vin {VIN.lower()} stamped")
        C["misfires"]["value"] = f"VIN{VIN}"
        sc["model_issues"][0]["signs"] = f"photo IMG_{VIN}.jpg, VIN{VIN} and {VIN}_door.jpg"
        sc["model_issues"][0]["this_car"] = "not_checked"
        h, out = build(sc)
        self.assertIn("VIN …004352", out)
        self.assertNotIn("1HGCM8263", out.upper())
        self.assertNotIn(VIN[:11].lower(), out.lower())

    def test_vin_regex_has_no_word_boundaries(self):
        mask = handoff.vin_masker({"vehicle": {}})
        for s in (f"IMG_{VIN}.jpg", f"VIN{VIN}", f"{VIN}_door"):
            self.assertNotIn(VIN, mask(s), s)

    def test_no_names_phones_quotes_or_prices(self):
        sc = fusion()  # synthetic personal data and prices below; none of it may reach the handoff
        sc["listing"].update(seller_name="Dwight Okafor", seller_phone="(555) 867-5309", location="Riverton, WY",
                             claims=["Owner Bob Jones says new brakes"], contact={"email": "dwight.okafor@example.com"})
        sc["seller"] = {"name": "Dwight"}
        sc["notes"].append("Seller Dwight Okafor, call 555-867-5309, lives in Riverton")
        sc["seller_questions"] = ["Ask Dwight about the timing belt"]
        C = scorecard.check_map(sc)
        C["leaks"].update(status="fail", value="Dwight 8675309",
                          detail="Dwight says text 867-5309 or dwight.okafor@example.com; about $900 to fix")
        C["tires"].update(status="warn", detail="Bob Jones put these on, call 8675309")
        C["misfires"]["value"] = "Bob says 0"
        sc["repairs"][0]["item"] += " (Dwight's cousin Mo quoted it $1,850; Mo 555 0100)"
        sc["model_issues"][1]["problem"] += " Costs $2,400. Call 555-0100-222."
        sc["model_issues"][1]["signs"] += " Dealer quote US$ 1,100"
        h, out = build(sc)
        for s in ("Dwight", "Okafor", "Bob", "Jones", "Mo quoted", "867", "8675309", "0100", "example.com",
                  "Riverton", "$", "900", "1,850", "2,400", "1,100", "new brakes"):
            self.assertNotIn(s, out, s)
        self.assertIn("Fluid leaks: failed", out)  # the flag itself still shows, in fixed text
        self.assertIn("Tire wear: needs a look", out)
        self.assertIn("left halfshaft seal", out)

    def test_dealer_name_does_not_scrub_the_make(self):
        sc = fusion()
        sc["listing"].update(seller_name="Smith Ford Lincoln", seller_type="dealer")
        sc["model_issues"][0]["this_car"] = "not_checked"  # "Ford bulletin 13N03" in its problem text
        h, out = build(sc)
        self.assertEqual(h["name"], "2012 Ford Fusion SE")
        self.assertIn("Ford bulletin", out)  # model issue text written at intake keeps the make too
        self.assertNotIn("Smith", out)

    def test_escapes_text(self):
        sc = fusion()
        sc["model_issues"][1]["area"] = "<script>x</script>"
        self.assertNotIn("<script>x", handoff.handoff_html(handoff.handoff_data(sc, FUSION), "t"))


class Labels(unittest.TestCase):
    def test_flag_title_never_the_pass_label(self):
        for row in scorecard.STANDARD_CHECKS:
            sc = fusion()
            c = scorecard.check_map(sc)[row[0]]
            c["status"] = "fail"
            g = scorecard.compute_grade(sc)
            g["red_flags"] = [row[0]]
            f = handoff.red_flags(sc, g)[0]
            self.assertNotEqual(f["title"].split(":")[0], c["label"], row[0])

    def test_mil_without_codes_and_permanent_warn(self):
        sc = fusion()
        C = scorecard.check_map(sc)
        C["stored_codes"].update(status="pass", value="none", detail="No stored or pending codes")
        C["permanent_codes"].update(status="pass", value="none", detail="No permanent codes")
        self.assertEqual(handoff.codes_line(sc), "Check engine light on")
        self.assertIn("Check engine light on", build(sc)[1])
        C["permanent_codes"].update(status="warn", value="1 permanent", detail="P0455 permanent")
        self.assertIn("permanent P0455", handoff.codes_line(sc))

    def test_pending_obd_check_is_listed(self):
        sc = fusion()
        scorecard.check_map(sc)["catalyst_b1"].update(status="pending", value=None, detail="No catalyst result")
        out = build(sc)[1]
        self.assertRegex(out, r"Not checked by OBD: [^\n]*Catalytic converter, bank 1")


class OnePage(unittest.TestCase):
    def stress(self, long=False):
        sc = fusion()
        word = ("The intake manifold runner control sticks and the coolant crossover leaks into the valley, "
                "causing coolant loss without a visible drip " * (3 if long else 0))
        sc["model_issues"] += [{"area": f"Weak spot {i} " + ("x" * 200 if long else ""), "problem": "Wears out " + word,
                                "signs": "Noise " + word, "this_car": "not_checked"} for i in range(20)]
        for c in sc["checks"]:
            if c["source"] == "inspection":
                c["status"] = "fail"
                c["detail"] = "Found during the walkaround " + word
        sc["checks"] += [dict(scorecard.check_map(sc)["misfires"], id=f"extra_{i}", label=f"Extra OBD check {i}")
                         for i in range(10)]
        return sc

    def test_caps_with_more_lines(self):
        h, _ = build(self.stress())
        for k in ("cleared", "flags", "lift"):
            self.assertLessEqual(len(h[k]), handoff.CAPS[k], k)
        self.assertGreater(h["cleared_more"] + h["flags_more"] + h["lift_more"], 0)
        self.assertGreater(h["flags_more"], 0)
        self.assertGreater(h["lift_more"], 0)
        text = handoff.handoff_text(h)
        self.assertLessEqual(len(text.splitlines()), MAX_TEXT_LINES)
        self.assertEqual(too_wide(handoff.handoff_html(h, "t")), [])

    def test_long_text_is_capped_and_prints_on_one_page(self):
        h, _ = build(self.stress(long=True))
        text = handoff.handoff_text(h)
        self.assertTrue(all(len(x) <= handoff.LINE_MAX for x in text.splitlines()))
        self.assertIn("…", text)
        self.assertLessEqual(len(text.splitlines()), MAX_TEXT_LINES)
        html = handoff.handoff_html(h, "t")
        for it in h["lift"]:
            self.assertLessEqual(len(it["text"]), handoff.LINE_MAX)
        pages = pdf_pages(html)
        if pages is not None:
            self.assertEqual(pages, 1)


if __name__ == "__main__":
    unittest.main()
