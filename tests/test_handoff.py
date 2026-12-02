"""Mechanic handoff (scorecard.py handoff / tools/handoff.py): cleared by OBD with evidence that exists, red flags
with fixed "look at" text, lift-only checks; VIN last 6 only, no personal data or prices, fits a 390 px phone and
one printed page, nothing pending dropped silently.

Run: python -m unittest discover -s tests
"""
import contextlib
import copy
import datetime as dt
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


def more_count(line, prefix):
    """Items a joined line stands for: the ones shown plus its '+N more'."""
    body = line[len(prefix):]
    m = re.search(r" \+(\d+) more$", body)
    shown = body[: m.start()] if m else body
    return len(shown.split(", ")) + (int(m.group(1)) if m else 0)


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
        # the weak spot maps to "leaks", which is itself pending: its area joins that line, the text prints once
        self.assertIn("Oil, coolant, transmission and power-steering leaks from below · weak spots: 6F35 transmission",
                      self.text)
        self.assertEqual(self.text.count("power-steering leaks from below"), 1)
        self.assertNotIn("halfshaft", self.text)  # its problem/signs prose never prints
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
        self.assertEqual(h["cleared"], [])  # p6 B2: the drive log exists, but names no car without its scan
        self.assertIn("No OBD scan yet; from a drive log (12-01) only.", out)
        self.assertIn("Not checked by OBD: ", out)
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
        self.assertIn("Confirm this known weak spot on the lift", out)  # no inspect / check_ids: general
        self.assertNotIn("Crust at the pump", out)  # signs prose never prints
        self.assertNotIn("Dwight", out)  # this_car_note is never printed
        self.assertIn("Recall/TSB check by VIN: PTU", out)
        self.assertIn("Rear subframe · check: general", out)
        self.assertNotIn("Rots", out)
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


class Mileage(unittest.TestCase):
    def sub(self, mileage):
        sc = fusion()
        sc["vehicle"]["mileage"] = mileage
        return handoff.handoff_data(sc, FUSION)["sub"]

    def test_float_mileage_prints_rounded(self):
        self.assertIn("162,205 mi", self.sub(162205.0))
        self.assertIn("162,206 mi", self.sub(162205.6))
        self.assertIn("162,205 mi", self.sub(162205))

    def test_bad_mileage_is_skipped(self):
        for bad in (float("nan"), float("inf"), -5, True, "162205", None):
            self.assertNotIn(" mi", self.sub(bad), bad)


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
        titles = [f["title"] for f in handoff.red_flags(sc, scorecard.compute_grade(sc))]
        self.assertIn("Tire wear: needs a look", titles)  # low warn: kept, behind the cap
        self.assertIn("6F35 transmission · check:", out)

    def test_dealer_name_does_not_scrub_the_make(self):
        sc = fusion()
        sc["listing"].update(seller_name="Smith Ford Lincoln", seller_type="dealer")
        sc["model_issues"][0].update(this_car="not_checked", area="Ford 6F35 halfshaft seal")
        h, out = build(sc)
        self.assertEqual(h["name"], "2012 Ford Fusion SE")
        self.assertIn("Ford 6F35 halfshaft seal · check:", out)  # an area keeps the make too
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
        self.assertIn(handoff.NO_NAME, text)  # a 200-character "area" isn't a name
        self.assertLessEqual(len(text.splitlines()), MAX_TEXT_LINES)
        html = handoff.handoff_html(h, "t")
        for it in h["lift"]:
            self.assertLessEqual(len(it["text"]), handoff.LINE_MAX)
        pages = pdf_pages(html)
        if pages is not None:
            self.assertEqual(pages, 1)


class KnownShapesOnly(unittest.TestCase):
    """Round 2: print only what matches a known shape; drop the rest (probe cases p1 A, A2, B, C, D, E)."""

    def test_bad_values_never_reach_the_page(self):
        sc = fusion()
        C = scorecard.check_map(sc)
        C["charging"].update(status="pass", value="(801) 555 0100")
        C["misfires"].update(status="pass", value="123 N 400 W")
        C["idle_trims"].update(value="+1 801 555 0100")
        h, out = build(sc)
        for s in ("555 0100", "400 W", "801 555"):
            self.assertNotIn(s, out, s)
        self.assertIn("No misfires (Mode 06, 12-01 scan)", out)  # still cleared, just without the value

    def test_vehicle_fields_reduced_to_vocabulary(self):
        sc = fusion()
        v = sc["vehicle"]
        v.update(trim="SE call Dwight 801.555.0100", engine="3.0L V6 $4,500 obo",
                 transmission="auto, see jdoe@mail.com", drivetrain="FWD 123 N 400 W")
        h, out = build(sc)
        for s in ("Dwight", "555.0100", "$4,500", "obo", "jdoe@mail.com", "400 W"):
            self.assertNotIn(s, out, s)
        self.assertEqual(h["name"], "2012 Ford Fusion")  # trim with a phone: omitted
        self.assertEqual(h["spec"], "3.0L V6 · automatic · FWD")
        name, spec = handoff.vehicle_lines({"year": 2020, "make": "Ford", "model": "Escape", "trim": "SE Sport",
                                            "engine": "1.5L EcoBoost I-3 turbo hybrid", "transmission": "CVT",
                                            "drivetrain": "Intelligent 4WD"})
        self.assertEqual((name, spec), ("2020 Ford Escape SE Sport", "1.5L I3 turbo hybrid · CVT · 4WD"))
        self.assertEqual(handoff.vehicle_lines({"trim": "Platinum Reserve Hybrid", "transmission": "10-speed"}),
                         ("", ""))  # 3 words of trim: dropped; "10-speed" names no transmission type

    def test_unread_stored_codes_are_shown(self):
        sc = fusion()
        C = scorecard.check_map(sc)
        C["stored_codes"].update(status="warn", value="1 pending", detail="One pending code (unreadable)")
        C["permanent_codes"].update(status="pass")
        self.assertIn("Stored/pending codes present (not read)", handoff.codes_line(sc))

    def test_other_sources_pending_are_listed(self):
        sc = fusion()
        sc["checks"].append({"id": "custom_x", "group": "x", "label": "Custom history check", "source": "history",
                             "severity": "medium", "dealbreaker": False, "status": "pending"})
        line = next(x for x in build(sc)[0]["also"] if x.startswith("Buyer checks"))
        self.assertEqual(more_count(line, "Buyer checks, not for the lift: "), 6)  # 5 standard + the custom one
        sc["checks"][-1]["label"] = "Ask Dwight at 801-555-0100"
        self.assertNotIn("Dwight", build(sc)[1])  # custom labels print only in name shape


class ScanProvesTheCar(unittest.TestCase):
    """Probe p2: evidence files must be this car's scans/logs, and the scan VIN must match vehicle.vin."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.d = cls.tmp / "prospect"
        shutil.copytree(FUSION, cls.d)
        (cls.tmp / "othercar" / "scans").mkdir(parents=True)
        shutil.copy(FUSION / "scans" / "scan_2026-11-28_1127.md", cls.tmp / "othercar" / "scans" / "scan_2019-01-01_0900.md")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def h(self, **drive):
        sc = fusion()
        sc["drive"].update(drive)
        return handoff.handoff_data(sc, self.d)

    def test_only_this_cars_scan_and_log_files(self):
        for scan in ("../othercar/scans/scan_2019-01-01_0900.md", "/etc/hosts", "profile.md", "scans",
                     str(self.tmp / "othercar" / "scans" / "scan_2019-01-01_0900.md")):
            h = self.h(scan=scan)
            self.assertFalse([c for c in h["cleared"] if "scan" in c["evidence"]], scan)
            self.assertTrue(h["source"].startswith("No OBD scan yet"), scan)
        h = self.h(scan="profile.md", log="repair-log.csv")
        self.assertEqual(h["cleared"], [])
        h = self.h(scan="scans/scan_2026-11-28_1127.md")  # an older scan of the same car is fine
        self.assertIn("Mode 06, 11-28 scan", [c["evidence"] for c in h["cleared"]])

    def test_scan_vin_must_match(self):
        sc = fusion()
        sc["vehicle"]["vin"] = VIN  # the scan says 3FAHP0HG5CR******
        h = handoff.handoff_data(sc, self.d)
        self.assertEqual(h["cleared"], [])
        self.assertIn("re-check everything", h["vin_warning"])
        self.assertTrue(handoff.vins_agree("3FAHP0HG5CR******", "3FAHP0HG5CR******"))
        self.assertTrue(handoff.vins_agree("***********004352", VIN))
        self.assertFalse(handoff.vins_agree("***********004352", "3FAHP0HG5CR******"))  # nothing to compare
        self.assertFalse(handoff.vins_agree(VIN, None))

    def test_vin_match_not_pass_warns(self):
        for st in ("fail", "pending", "na", "warn", None):
            sc = fusion()
            c = scorecard.check_map(sc)["vin_match"]
            if st is None:
                sc["checks"].remove(c)
            else:
                c["status"] = st
            h = handoff.handoff_data(sc, self.d)
            self.assertEqual(h["cleared"], [], st)
            self.assertIn("re-check everything", h["vin_warning"], st)


class WalkthroughNeverPrinted(unittest.TestCase):
    """#15's photo walkthrough: step reasons, photo file names, step history, `inspection` text and the
    set_by/set_at stamps are free text or bookkeeping; none of it reaches the handoff."""

    def test_reasons_photos_and_stamps_stay_out(self):
        import inspection
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        d = tmp / "car"
        shutil.copytree(FUSION, d)
        photos = ROOT / "tests" / "fixtures" / "inspection"
        steps = [("oil_dipstick", "pass", "ReasonOil Dwight said fine", "towel.jpg"),
                 ("tire_front", "concern", "ReasonTire call 801 555 0100", "tread.jpg"),
                 ("issue_6f35_transmission", "fail", "ReasonTrans $1,800 quote at 123 N 400 W", "dark.jpg"),
                 ("coolant_tank", "not-checked", "ReasonCoolant too dark", None)]
        sc = json.loads((d / "scorecard.json").read_text(encoding="utf-8"))
        for m in sc["model_issues"]:
            if isinstance(m.get("inspect"), dict):
                m["inspect"].update(ask="InspectAsk call Dwight", look_for="InspectLook $900 fix")
        (d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        with open(os.devnull, "w") as null, contextlib.redirect_stdout(null):
            inspection.main(["plan", str(d)])
        for sid, res, why, img in steps:
            argv = ["record", str(d), sid, "--result", res, "--reason", why]
            argv += ["--photo", str(photos / img)] if img else []
            with open(os.devnull, "w") as null, contextlib.redirect_stdout(null):
                inspection.main(argv)
        sc = json.loads((d / "scorecard.json").read_text(encoding="utf-8"))
        sc["inspection"]["note"] = "InspectionNote jdoe@mail.com"
        self.assertTrue(any(c.get("set_by") for c in sc["checks"]))
        h, out = build(sc, d)
        for s in ("Reason", "InspectAsk", "InspectLook", "Dwight", "555 0100", "1,800", "400 W", "InspectionNote", "jdoe", ".jpg", "inspection/",
                  "walkthrough", "Walkthrough", "set_by", "set_at", "Superseded", "Buyer's word"):
            self.assertNotIn(s, out, s)
        for c in sc["checks"]:
            if c.get("set_at"):
                self.assertNotIn(c["set_at"], out)
        # the weak spot the walkthrough found ranks high: shown on screen and on paper, by area only
        self.assertLess([f["title"] for f in h["flags"]].index("Known weak spots the data showed"),
                        handoff.PRINT_CAPS["flags"])
        self.assertIn("6F35 transmission", [f for f in h["flags"] if f["title"].startswith("Known weak")][0]["look"])
        # p8: the uncapped lists and the page data hold none of it either (a leak past the cap still counts)
        whole = json.dumps([h, handoff.red_flags(sc, scorecard.compute_grade(sc)), handoff.lift_checks(sc),
                            handoff.also_lines(sc, [], [])], ensure_ascii=False)
        for s in ("Reason", "InspectAsk", "InspectLook", "Dwight", "jdoe", ".jpg", "Walkthrough"):
            self.assertNotIn(s, whole, s)


class RoundThree(unittest.TestCase):
    """Round 3 probes (h17r3 p5-p7): names, per-check values, ordering, joined lines, who set a pass, layout."""

    # p5: vehicle fields
    def test_vehicle_name_fields_in_shape_only(self):
        sc = fusion()
        sc["vehicle"].update(model="Fusion SE asking $2,860 OBO call Dwight 801-555-0100",
                             make="Ford (jdoe@mail.com)", year="2012 at 123 Main Street")
        h, out = build(sc)
        self.assertEqual(h["name"], "SE")  # year, make and model failed their shapes; the trim alone is left
        for s in ("2,860", "Dwight", "555-0100", "jdoe", "Main Street"):
            self.assertNotIn(s, out, s)
        sc = fusion()
        sc["vehicle"]["model"] = "Fusion 3FA HP0 HG5 CR1 23456"  # spaced VIN in the model
        self.assertEqual(build(sc)[0]["name"], "2012 Ford SE")
        sc = fusion()
        sc["vehicle"]["trim"] = "Dwight Schrute Edition"
        self.assertEqual(build(sc)[0]["name"], "2012 Ford Fusion")
        for year, ok in ((2012, True), ("1980", True), (1979, False), (dt.date.today().year + 2, False), ("12", False)):
            self.assertEqual(handoff.vehicle_lines({"year": year, "make": "Ford"})[0].startswith(str(year)), ok, year)
        self.assertEqual(handoff.vehicle_lines({"year": 2019, "make": "Ford Motor Company Inc", "model": "F-150",
                                                "trim": "XLT"})[0], "2019 F-150 XLT")  # make: 1-3 words

    def test_title_built_from_the_filtered_name(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        d = tmp / "car"
        shutil.copytree(FUSION, d)
        sc = fusion()
        sc["vehicle"].update(model="Fusion asking $2,860 call Dwight", year="2012 at 123 Main Street")
        (d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        run(["handoff", str(d), "--out", str(tmp / "h.html")])
        title = re.search(r"<title>(.*?)</title>", (tmp / "h.html").read_text(encoding="utf-8")).group(1)
        self.assertEqual(title, "Ford SE Mechanic Handoff")

    def test_name_shape(self):
        for ok in ("6F35 transmission", "4T65E", "TSB 16-0043", "F-150 rear axle", "Evap purge valve", "PCV/intake",
                   "Evap: purge valve", "F-150", "4R100", "3.0L", "6F35", "16-0043",
                   "Ford 6F35 halfshaft seal", "Weak spot area number 0"):
            self.assertTrue(handoff.name_ok(ok), ok)
        for bad in ("Call 555 0100", "€900 fix", "$900", "Ask @dwight_s", "123 Main Street", "84101-1234",
                    "3FAHP0HG5CR123456", "3FA HP0 HG5 CR1 23456", "one two three four five six seven",
                    "", "x" * 30, "jdoe@mail.com", "Pump (2,860)"):
            self.assertFalse(handoff.name_ok(bad), bad)

    # p5: model-issue prose never prints, whatever its format
    def test_model_issue_prose_never_prints(self):
        fmts = ["Repair runs about 2,860 at a dealer.", "Expect 1,500 to 2,500 for the fix.", "Fix is €900 at most shops.",
                "Fix is 900 bucks.", "Fix runs two grand.", "Shop quoted 1800 for it.", "Drop it at 123 Main Street.",
                "Shop at 1 Elm St does it.", "Dwight Schrute replaced it last year.", "Reach jdoe at gmail dot com.",
                "Phone is eight oh one five five five.", "3FA.HP0.HG5.CR1.234.56 affected.", "Affects 3fahp0hg5cr123456.",
                "Ring 555 0100 for details.", "Ring +44 20 7946 0958.", "Shop is in 84101-1234 area.",
                "Ask @dwight_s on the forum."]
        for f in fmts:
            for this_car, note in (("not_checked", None), ("yes", "Seller: yes"), ("yes", "found"), ("check_by_vin", None)):
                sc = fusion()
                sc["model_issues"].append({"area": "Probe area", "problem": "Known weak spot here. " + f, "signs": f,
                                           "this_car": this_car, "this_car_note": note})
                h, out = build(sc)
                whole = out + json.dumps([handoff.red_flags(sc, scorecard.compute_grade(sc)), handoff.lift_checks(sc),
                                          handoff.also_lines(sc, [], [])], ensure_ascii=False)
                self.assertNotIn(f.rstrip("."), whole, (f, this_car))
                self.assertNotIn("Known weak spot here", whole)
                if note != "found":  # a found weak spot joins the Fusion's three on one line (counted in +N more)
                    self.assertIn("Probe area", whole, this_car)
        sc = fusion()
        sc["model_issues"] = [{"area": "Ask @dwight_s", "problem": "p", "this_car": "not_checked"},
                              {"area": "", "problem": "p", "this_car": "check_by_vin"}]
        out = build(sc)[1]
        self.assertIn(f"{handoff.NO_NAME} · check: general", out)
        self.assertIn(f"Recall/TSB check by VIN: {handoff.NO_NAME}", out)

    def test_weak_spot_maps_to_its_check(self):
        mi = {"area": "Water pump", "inspect": {"check": "leaks"}}
        self.assertEqual(handoff.weak_spot_line(mi), "Water pump · check: No fluid leaks: " + handoff.LIFT["leaks"])
        mi = {"area": "Subframe", "inspect": False, "repair": {"check_ids": ["idle_trims", "rust"]}}
        self.assertEqual(handoff.weak_spot_line(mi), "Subframe · check: Frame/subframe rust: " + handoff.LIFT["rust"])
        self.assertEqual(handoff.weak_spot_line({"area": "PTU"}), "PTU · check: general")

    # p5: values in each check's own shape only
    def test_values_in_their_checks_shape(self):
        good = {"codes_not_cleared": ["1,212 mi · 68 warm-ups", "40 mi · 1 warm-up", "12 warm-ups"],
                "readiness": ["7/8 complete"], "misfires": ["0 / 0 / 31 / 0 / 0 / 2"], "idle_trims": ["+40.7% / +26.2%"],
                "lambda_cruise": ["λ 1.010 / 1.007"], "cam_timing": ["0.3–0.4° error"],
                "under_load": ["3,620 rpm · 76 mph", "2,800 rpm max"], "cooling": ["peak 103 °C"],
                "charging": ["14.3–14.7 V"], "catalyst_b1": ["0.121 / 0.449", "0.121"], "evap": ['0.090" fail', "fail"],
                "stored_codes": ["P0430, P0457", "none"], "permanent_codes": ["3 permanent"], "mil_off": ["ON", "off"]}
        for cid, vals in good.items():
            for v in vals:
                self.assertEqual(handoff.trusted_value(v, cid), v, (cid, v))
        bad = ["555, 867, 5309", "555 / 867 / 5309", "8,675,309 mi", "2860", "2,860 mi", "+1 / 801 / 555 / 0100",
               "555.0100", "(801) 555 0100", "123 N 400 W", "$900", "Bob says 0", "3FAHP0HG5CR123456", "1,850 dollars"]
        for v in bad:
            self.assertIsNone(handoff.trusted_value(v, "cooling"), v)
            self.assertIsNone(handoff.trusted_value(v, "misfires" if v != "2860" else "charging"), v)
        self.assertIsNone(handoff.trusted_value("12.5 g/s", "not_a_check"))
        for v in bad:
            sc = fusion()
            scorecard.check_map(sc)["cooling"]["value"] = v
            self.assertNotIn(v, build(sc)[1], v)

    # p6 A: a pass set by hand is not cleared by OBD
    def test_manual_pass_is_not_cleared(self):
        sc = fusion()
        C = scorecard.check_map(sc)
        C["evap"].update(status="pass", value=None, detail="owner says fixed")
        scorecard.stamp(C["evap"], "manual")
        C["idle_trims"].update(status="pass", value=None)
        scorecard.stamp(C["idle_trims"], "manual")
        C["misfires"]["set_by"] = "obd"  # fill-obd's own stamp still clears
        h, out = build(sc)
        ids = [c["id"] for c in h["cleared"]]
        self.assertNotIn("evap", ids)
        self.assertNotIn("idle_trims", ids)
        self.assertIn("misfires", ids)
        self.assertIn("Not checked by OBD (set by hand): Fuel trims at warm idle, Evap system", out)
        self.assertNotIn("owner says", out)

    # p6 B: log-only evidence
    def test_log_only_clears_nothing(self):
        sc = fusion()
        del sc["drive"]["scan"]
        h, out = build(sc)
        self.assertEqual(h["cleared"], [])
        self.assertIsNone(h["vin_warning"])  # vin_match passed earlier; the passes are just not backed here
        line = next(x for x in h["also"] if x.startswith("Not checked by OBD: "))
        self.assertEqual(more_count(line, "Not checked by OBD: "), 11)  # 10 data passes + the pending calibration
        self.assertRegex(line, r" \+\d+ more$")

    # p6 C: severity, then fail before warn; found weak spots rank high
    def test_flag_order(self):
        sc = fusion()
        C = scorecard.check_map(sc)
        C["tires"].update(status="warn")
        C["electrics_ac"].update(status="fail")
        C["rust"].update(status="warn")
        sc["model_issues"][1].update(this_car="yes", this_car_note="Transmission fluid dark, leaking at halfshaft seal")
        h, out = build(sc)
        titles = [f["title"] for f in handoff.red_flags(sc, scorecard.compute_grade(sc))]
        self.assertEqual(titles[:3], ["Bank 2 converter failing", "Rust: needs a look", "Known weak spots the data showed"])
        self.assertLess(titles.index("Rust: needs a look"), titles.index("A/C, heat, windows or lights problem: failed"))
        self.assertLess(titles.index("A/C, heat, windows or lights problem: failed"), titles.index("Tire wear: needs a look"))
        self.assertLess(titles.index("Fuel trims off at idle"), titles.index("A/C, heat, windows or lights problem: failed"))
        shown = [f["title"] for f in h["flags"]][: handoff.PRINT_CAPS["flags"]]  # on paper too
        self.assertIn("Rust: needs a look", shown)
        self.assertIn("Known weak spots the data showed", shown)
        self.assertNotIn("leaking at halfshaft", out)
        flags = handoff.handoff_html(h, "t").split('class="card flags"')[1].split("</section>")[0]
        self.assertIn("<li><b>Rust: needs a look</b>", flags)  # within the print cap: no "np" class
        self.assertNotIn("A/C, heat, windows or lights problem", flags)  # past both caps, counted in "+N more"
        self.assertIn(f'+ {len(titles) - len(h["flags"])} more', flags)

    # p6 D: joined lines are cut by whole items, with the right count
    def test_joined_lines_count_every_item(self):
        sc = fusion()
        for i in range(10):
            sc["model_issues"].append({"area": f"Weak spot area number {i}", "problem": "x.", "signs": "y.",
                                       "this_car": "yes", "this_car_note": "found"})
            sc["model_issues"].append({"area": f"Recall campaign area {i}", "problem": "x.", "signs": "y.",
                                       "this_car": "check_by_vin"})
        h, out = build(sc)
        found = next(f for f in h["flags"] if f["title"].startswith("Known weak"))
        self.assertEqual(more_count(found["look"], ""), 13)  # the Fusion's 3 + 10
        self.assertRegex(found["look"], r" \+\d+ more$")
        vin = next(x for x in h["also"] if x.startswith("Recall/TSB"))
        self.assertEqual(more_count(vin, "Recall/TSB check by VIN: "), 11)
        self.assertRegex(vin, r" \+\d+ more$")
        for line in h["also"] + [found["look"]]:
            self.assertLessEqual(len(line), handoff.PRINT_LINE)  # never cut by characters on paper
            self.assertNotIn("…", line)
        sc = fusion()
        sc["model_issues"] = [{"area": f"Call 555-010{i}", "problem": "p", "this_car": "check_by_vin"} for i in range(3)]
        vin = next(x for x in build(sc)[0]["also"] if x.startswith("Recall/TSB"))
        self.assertEqual(more_count(vin, "Recall/TSB check by VIN: "), 3)  # three unnamed spots stay three
        long = handoff.join_items("P: ", ["A" * 80, "B"])
        self.assertEqual(long, "P: " + "A" * (handoff.ITEM_MAX - 1) + "…, B")  # only the long item is cut

    # p7: layout stress cases print on one page and fit a phone
    def _stress(self):
        L = ("Heavy surface rust on both rear frame rails and the rear subframe mounts, flaking at the rocker pinch "
             "welds, brake lines corroded at the tank crossover and near the calipers; ") * 2
        sc = fusion()
        sc["vehicle"].update(trim="Platinum Reserve Hybrid Long Range Sport Appearance Package Edition" * 2,
                             engine="3.5L EcoBoost twin-turbo V6 direct-injection port-injection flex fuel " * 3,
                             transmission="10-speed automatic with paddle shifters and sport mode " * 2,
                             drivetrain="Intelligent 4WD with terrain management" * 2, vin=VIN)
        sc["model_issues"] = [{"area": f"Known issue number {i} " + "X" * 60, "problem": L, "signs": L, "this_car": t}
                              for i, t in enumerate(["not_checked"] * 12 + ["yes"] * 4 + ["check_by_vin"] * 6)]
        for mi in sc["model_issues"][12:16]:
            mi["this_car_note"] = "Seller: yes"
        for c in sc["checks"]:
            if c["source"] in ("inspection", "listing", "research"):
                c["status"] = "pending"
            if c["id"] in ("cooling", "charging", "misfires", "cruise_trims", "under_load"):
                c.update(status="fail", value="Z" * 120)
        sc["checks"] += [dict(scorecard.check_map(sc)["readiness"], id=f"x{i}",
                              label="Extra pending OBD check with a long label " * 2, status="pending") for i in range(10)]
        return sc

    def _tokens(self):
        sc = fusion()
        sc["vehicle"].update(make="Mercedes-Benz-AMG-Performance-Division-Special-Vehicle-Operations" * 2,
                             model="Sprinter-Cargo-Extended-High-Roof" * 3)
        sc["model_issues"] = [{"area": "A" * 150, "problem": "B" * 150 + ".", "signs": "C" * 150, "this_car": t,
                               "this_car_note": "Seller: yes"}
                              for t in ["not_checked"] * 10 + ["yes"] * 6 + ["check_by_vin"] * 6]
        for c in sc["checks"]:
            if c["source"] in ("inspection", "listing", "research"):
                c["status"] = "pending"
            if c["id"] in ("cooling", "charging", "misfires", "cruise_trims", "under_load", "idle_trims"):
                c["status"] = "fail"
        return sc

    def test_layout_stress_cases(self):
        weak = fusion()  # p10: nine open weak spots all mapped to a pending check
        weak["model_issues"] = [{"area": f"Weak spot {chr(65 + i)} with a longer name here", "this_car": "not_checked",
                                 "inspect": {"check": "leaks"}} for i in range(9)]
        for c in weak["checks"]:
            if c["source"] == "inspection":
                c["status"] = "pending"
        for name, sc in (("stress", self._stress()), ("tokens", self._tokens()), ("fusion", fusion()), ("weak", weak)):
            h = handoff.handoff_data(sc, FUSION)
            html, text = handoff.handoff_html(h, "t"), handoff.handoff_text(h)
            self.assertEqual(too_wide(html), [], name)
            self.assertTrue(all(len(x) <= handoff.LINE_MAX for x in text.splitlines()), name)
            self.assertLessEqual(len(text.splitlines()), MAX_TEXT_LINES, name)
            for s in ("XXXXXXXXXX", "ZZZZZZZZZZ", "BBBBBBBBBB", "CCCCCCCCCC", "AAAAAAAAAA", "Heavy surface", "Mercedes",
                      "Platinum"):
                self.assertNotIn(s, html + text, (name, s))
            pages = pdf_pages(html)
            if pages is not None:
                self.assertEqual(pages, 1, name)


class RoundFour(unittest.TestCase):
    """Round 4 probes (h17r4 p9-p10): price/handle words, a VIN in pieces, lift order, the lamp warn, "Evap:"."""

    # p9 C / D: price- and contact-shaped words never pass as names
    def test_price_and_handle_words_rejected(self):
        for tok in ("2860OBO", "USD2860", "OBO2860", "2.8k", "2k", "1.9K", "x5550100", "Tel5550100", "Tel:5550100",
                    "dwight.schrute", "fb.me/dwight", "gmail.com/jdoe", "@dwight", "555-01-00"):
            for s in (f"Fusion {tok}", f"Transmission {tok}"):
                self.assertFalse(handoff.name_ok(s), s)
            sc = fusion()
            sc["vehicle"]["model"] = f"Fusion {tok}"
            sc["model_issues"].append({"area": f"Transmission {tok}", "this_car": "not_checked"})
            h, out = build(sc)
            self.assertNotIn(tok, out, tok)
            self.assertEqual(h["name"], "2012 Ford SE")
        for ok in ("6F35", "4T65E", "F-150", "4R100", "3.0L", "16-0043", "TSB 16-0043", "Evap:"):
            self.assertTrue(handoff.name_ok(ok), ok)

    # p9 B: a full VIN split across words is caught with the gaps taken out
    def test_split_vin_never_prints(self):
        vin = "1FAHP3HN5CW123456"
        cases = [("model", f"Fusion {vin[:13]} {vin[13:15]} {vin[15:]}"), ("model", "Fusion 1FAHP3HN5CW 12 34 56"),
                 ("model", "Fusion 1FAHP-3HN5C.W123/456"), ("trim", "SE 1FAHP3HN5CW12")]
        for field, val in cases:
            sc = fusion()
            sc["vehicle"]["vin"] = vin
            sc["vehicle"][field] = val
            out = build(sc)[1]
            self.assertNotIn("1FAHP", out, val)
        sc = fusion()
        sc["vehicle"]["vin"] = vin
        sc["model_issues"].append({"area": "VIN 1FAHP3HN5CW12 34 56", "this_car": "not_checked"})
        sc["model_issues"].append({"area": "Seen on 1FAH P3HN 5CW1 2345 6", "this_car": "check_by_vin"})
        out = build(sc)[1]
        self.assertNotIn("1FAH", out)
        # a masked VIN: its visible part (6+ characters) counts as the car's VIN
        self.assertFalse(handoff.name_ok("Fusion 3FAHP0 HG5CR", vin="3FAHP0HG5CR******"))
        self.assertTrue(handoff.name_ok("Ford 6F35 halfshaft seal", vin="3FAHP0HG5CR******"))  # words run together

    # p9 G: lift sorted by severity; high and dealbreaker checks never hidden behind general weak spots
    def test_lift_sorted_by_severity_with_print_cap(self):
        sc = fusion()
        sc["model_issues"] = [{"area": f"Weak spot {chr(65 + i)}", "this_car": "not_checked"} for i in range(7)]
        for c in sc["checks"]:
            if c["source"] == "inspection":
                c["status"] = "pending"
        h, out = build(sc)
        C = scorecard.check_map(sc)
        full = handoff.lift_checks(sc)  # the whole list; h["lift"] is the screen-capped head of it

        def top(x):
            c = C[x["id"]]
            return c["severity"] == "high" or bool(c.get("dealbreaker"))
        high = [i for i, x in enumerate(full) if not x["weak_spot"] and top(x)]
        weak = [i for i, x in enumerate(full) if x["weak_spot"]]
        lower = [i for i, x in enumerate(full) if not x["weak_spot"] and not top(x)]
        self.assertTrue(high and weak and lower)
        self.assertLess(max(high), min(weak))  # general weak spots go after the high checks...
        self.assertLess(max(weak), min(lower))  # ...and before medium / low
        ranks = [scorecard.SEV_RANK[C[full[i]["id"]]["severity"]] for i in lower]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual([x["text"] for x in h["lift"]], [x["text"] for x in full[:len(h["lift"])]])
        cap = handoff.PRINT_CAPS["lift"]
        self.assertGreater(cap, len(high))
        shown = [x["id"] for x in h["lift"][:cap]]
        for cid in ("rust", "trans_shifts", "oil_condition"):
            self.assertIn(cid, shown)
        lift_html = out[out.index('class="card lift"'):]
        lis = re.findall(r'<li( class="np")?>(.*?)</li>', lift_html)
        printed = " ".join(t for np, t in lis if not np)
        self.assertEqual(sum(1 for np, _ in lis if not np), cap)
        for i in high:
            self.assertIn(handoff.html_escape(full[i]["text"]), printed)
        # a weak spot takes its check's severity: mapped to rust it sorts with the high checks
        sc["model_issues"].append({"area": "Rear subframe", "this_car": "not_checked", "inspect": {"check": "rust"}})
        sc["checks"] = [c for c in sc["checks"] if c["id"] != "rust"]
        texts = [x["text"] for x in build(sc)[0]["lift"]]
        i = next(k for k, t in enumerate(texts) if t.startswith("Rear subframe"))
        self.assertLess(i, min(k for k, t in enumerate(texts) if t.startswith("Weak spot")))

    def test_weak_spot_never_repeats_a_pending_checks_lift_text(self):
        sc = fusion()
        for c in sc["checks"]:
            if c["source"] == "inspection":
                c["status"] = "pending"
        sc["model_issues"] = [{"area": f"Seal {i}", "this_car": "not_checked", "inspect": {"check": "leaks"}}
                              for i in range(3)]
        h = build(sc)[0]
        text = handoff.handoff_text(h)
        self.assertEqual(text.count(handoff.LIFT["leaks"]), 1)
        self.assertIn(f"{handoff.LIFT['leaks']} · weak spots: Seal 0, Seal 1, Seal 2", text)
        self.assertFalse(any(x["weak_spot"] for x in h["lift"]))

    # p9 F: a lamp warn is never lost
    def test_mil_warn_shows_in_the_code_line(self):
        sc = fusion()
        C = scorecard.check_map(sc)
        for cid in ("stored_codes", "permanent_codes"):
            C[cid].update(status="pass", value="none")
        C["mil_off"].update(status="warn", value="ON")
        h, out = build(sc)
        self.assertEqual(h["codes"], "Check engine light: needs a look")
        self.assertIn("Check engine light: needs a look", out)
        # a symptom folds out of the flags only when the code line covers it
        g = {"red_flags": ["idle_trims", "mil_off"]}
        sc2 = fusion()
        C2 = scorecard.check_map(sc2)
        for cid in ("stored_codes", "permanent_codes"):
            C2[cid]["status"] = "pass"
        C2["mil_off"]["status"] = "pending"
        self.assertIsNone(handoff.codes_line(sc2))
        self.assertIn("mil_off", [f["id"] for f in handoff.red_flags(sc2, g)])
        C2["mil_off"]["status"] = "warn"
        self.assertNotIn("mil_off", [f["id"] for f in handoff.red_flags(sc2, g)])

    # p9 E: "Evap:" with a trailing colon prints by name
    def test_fusion_evap_area_prints_by_name(self):
        sc = fusion()
        mi = next(m for m in sc["model_issues"] if str(m.get("area", "")).startswith("Evap:"))
        mi["this_car"] = "check_by_vin"
        out = build(sc)[1]
        self.assertIn("Evap: purge valve and capless filler", out)
        self.assertFalse(handoff.name_ok("Tel:5550100"))


class RoundFive(unittest.TestCase):
    """Round 5 probes (h17r5 p11-p14): a VIN split by colons, VIN runs of 7+, the codes line on paper."""

    SPLIT = ("Fusion 1FAHP3HN5: CW12 34 56", "1FAHP: 3HN5C: W12: 34: 56")

    # p11: any non-alphanumeric separator, for an unmasked, a masked and a missing VIN on file, through the CLI title
    def test_colon_split_vin_never_prints(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        for n, (vin, val) in enumerate((v, s) for v in ("1FAHP3HN5CW123456", "1FAHP3HN5CW******", None)
                                       for s in self.SPLIT):
            self.assertFalse(handoff.name_ok(val, vin=vin), (vin, val))
            sc = fusion()
            sc["vehicle"]["vin"] = vin
            sc["vehicle"]["model"] = val
            sc["model_issues"].append({"area": val, "this_car": "not_checked"})
            out = build(sc)[1]
            self.assertNotIn("1FAHP", out, (vin, val))
            d = tmp / f"car{n}"
            shutil.copytree(FUSION, d)
            (d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
            run(["handoff", str(d), "--out", str(tmp / f"h{n}.html")])
            page = (tmp / f"h{n}.html").read_text(encoding="utf-8")
            self.assertEqual(re.search(r"<title>(.*?)</title>", page).group(1), "2012 Ford SE Mechanic Handoff")
            self.assertNotIn("1FAHP", page)

    def test_vin_masker_allows_separators(self):
        mask = handoff.vin_masker({"vehicle": {"vin": "1FAHP3HN5CW123456"}})
        for s in ("see 1FAHP: 3HN5C: W12: 34: 56 here", "1fahp-3hn5c.w123/456", "1FAHP3HN5CW123456"):
            self.assertNotIn("1FAHP", mask(s).upper(), s)
        self.assertEqual(mask("Ford 6F35 halfshaft seal"), "Ford 6F35 halfshaft seal")

    # gap (c): 7+ characters in a row of the VIN on file drop the field
    def test_vin_run_of_seven_drops_the_field(self):
        vin = "1FAHP3HN5CW123456"
        self.assertFalse(handoff.name_ok("Fusion 1FAHP 3HN5CW", vin=vin))
        self.assertFalse(handoff.name_ok("HN5 CW1 23", vin=vin))  # 7 in a row: HN5CW12
        self.assertTrue(handoff.name_ok("HN5 CW", vin=vin))  # 5: fine
        sc = fusion()
        sc["vehicle"]["vin"] = vin
        sc["vehicle"]["model"] = "Fusion 1FAHP 3HN5CW"
        h, out = build(sc)
        self.assertEqual(h["name"], "2012 Ford SE")
        self.assertNotIn("3HN5CW", out)
        # p14: real names on file still print with a VIN on file (the Fusion's own and a random one)
        for v in (fusion()["vehicle"]["vin"], vin, "3FAHP0HG5CR654321"):
            sc = fusion()
            sc["vehicle"]["vin"] = v
            names = [sc["vehicle"][k] for k in ("make", "model", "trim")] + [m["area"] for m in sc["model_issues"]]
            for nm in names + ["6F35 transmission", "4T65E", "F-150 EcoBoost", "TSB 16-0043", "CVT judder JF011E"]:
                self.assertTrue(handoff.name_ok(nm, vin=v), (v, nm))

    # p13: the codes line is never clipped on paper; permanent codes always show
    def _codes_case(self, mil, stored, perm):
        sc = fusion()
        C = scorecard.check_map(sc)
        C["mil_off"]["status"] = mil
        C["stored_codes"].update(status="fail", value=", ".join(stored), detail="")
        C["permanent_codes"].update(status="fail", value=f"{len(perm)} permanent", detail=" ".join(perm))
        return sc

    def test_codes_line_wraps_on_paper(self):
        codes = ["P0171", "P0174", "P0300", "P0301", "P0302", "P0420", "P0430", "P0457"]
        for mil, stored, perm in (("warn", codes[:6], ["P0455"]), ("fail", codes, ["P0455"]),
                                  ("fail", codes[:5], ["P0300", "P0420", "P0455"])):
            h = handoff.handoff_data(self._codes_case(mil, stored, perm), FUSION)
            html = handoff.handoff_html(h, "t")
            line = re.search(r"<p><b>(.*?)</b></p>", html).group(1)
            self.assertNotIn('class="prt"', line)  # one copy, the same on screen and paper
            for c in stored + perm:
                self.assertIn(c, line, (mil, c))
            self.assertNotIn("…", line)
            pages = pdf_pages(html)
            if pages is not None:
                self.assertEqual(pages, 1, (mil, len(stored), len(perm)))

    def test_codes_cut_whole_and_permanent_flag_kept(self):
        many = [f"P0{n}" for n in range(300, 330)]
        sc = self._codes_case("fail", many, ["P0455", "P0456", "P0457"])
        line, all_perm = handoff.codes_info(sc)
        self.assertLessEqual(len(line), handoff.LINE_MAX)
        self.assertTrue(all_perm)
        self.assertIn("permanent P0455, P0456, P0457", line)
        shown = re.findall(r"P0[0-9]{3}", line.split(";")[0])
        self.assertIn(f"+{len(many) - len(shown)} more codes", line)
        g = {"red_flags": ["idle_trims", "stored_codes", "permanent_codes"]}
        self.assertNotIn("permanent_codes", [f["id"] for f in handoff.red_flags(sc, g)])
        # too many permanent codes to show them all: the permanent flag stays
        sc = self._codes_case("fail", many, many)
        line, all_perm = handoff.codes_info(sc)
        self.assertFalse(all_perm)
        self.assertRegex(line, r"permanent P0300.* \+\d+ more codes$")
        ids = [f["id"] for f in handoff.red_flags(sc, g)]
        self.assertIn("permanent_codes", ids)
        self.assertNotIn("stored_codes", ids)


class RealisticPrint(unittest.TestCase):
    @unittest.skipUnless(pdf_pages("<p>x</p>"), "Chrome not installed")
    def test_p4_realistic_case_prints_on_one_page(self):
        sc = fusion()
        sc["model_issues"] += [{"area": f"Intake manifold runner {i}", "problem": "The intake manifold runner control "
                                "sticks and the coolant crossover leaks into the valley, causing coolant loss",
                                "signs": "Sweet smell, coolant level dropping between oil changes, white crust at the "
                                "rear of the intake", "this_car": "not_checked"} for i in range(8)]
        sc["model_issues"] += [{"area": f"Rear main seal {i}", "problem": "Oil seeps at the bell housing",
                                "signs": "Oil drip under the bell housing after parking overnight", "this_car": "yes",
                                "this_car_note": "Seller: yes"} for i in range(3)]
        C = scorecard.check_map(sc)
        C["misfires"].update(status="fail", value="0 / 0 / 31 / 0 / 0 / 2")
        C["cooling"].update(status="warn", value="peak 108 °C")
        for c in sc["checks"]:
            if c["source"] == "inspection":
                c["status"] = "pending"
        html = handoff.handoff_html(handoff.handoff_data(sc, FUSION), "t")
        self.assertIn('class="np"', html)
        self.assertEqual(pdf_pages(html), 1)


if __name__ == "__main__":
    unittest.main()
