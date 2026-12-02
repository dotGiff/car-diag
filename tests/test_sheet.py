"""Phone negotiation sheet (scorecard.py sheet): same numbers as the full report, fits a 390 px phone, no personal data.

Run: python -m unittest discover -s tests
"""
import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import scorecard  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
PHONE_PX = 390


def too_wide(html, limit=PHONE_PX):
    """Anything that would force a sideways scroll on a `limit`-px phone. Empty list = fits."""
    bad = []
    if not re.search(r'<meta name="viewport" content="width=device-width', html):
        bad.append("no width=device-width viewport meta")
    for m in re.finditer(r"(?<![-\w])(min-width|width|flex-basis)\s*:\s*(\d+(?:\.\d+)?)px", html):
        if float(m.group(2)) > limit:
            bad.append(m.group(0))
    for m in re.finditer(r"(?<![-\w])(min-width|width)\s*:\s*(\d+(?:\.\d+)?)(vw|%)", html):
        if float(m.group(2)) > 100:
            bad.append(m.group(0))
    for m in re.finditer(r'\swidth="(\d+)"', html):
        if int(m.group(1)) > limit:
            bad.append(m.group(0).strip())
    bad += re.findall(r"white-space\s*:\s*(?:nowrap|pre)\b", html)
    bad += re.findall(r"<table|<pre", html)
    return bad


def run(argv):
    buf, saved = io.StringIO(), sys.argv
    try:
        with contextlib.redirect_stdout(buf):
            sys.argv = ["scorecard.py"] + argv
            scorecard.main()
    finally:
        sys.argv = saved
    return buf.getvalue()


def checks(sc, **status):
    for c in sc["checks"]:
        if c["id"] in status:
            c["status"] = status[c["id"]]
    return sc


class FusionMatchesReport(unittest.TestCase):
    """The sheet and the full report come from one compute_grade: every number must be equal."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.d = cls.tmp / "fusion"
        cls.d.mkdir()
        shutil.copy(FUSION / "scorecard.json", cls.d / "scorecard.json")
        run(["render", str(cls.d), "--out", str(cls.tmp / "report.html")])
        cls.out = run(["sheet", str(cls.d), "--out", str(cls.tmp / "sheet.html")])
        report = (cls.tmp / "report.html").read_text(encoding="utf-8")
        blob = re.search(r'<script id="scorecard" type="application/json">(.*?)</script>', report, re.S).group(1)
        cls.report = json.loads(blob.replace("<\\/", "</").replace("<\\!--", "<!--"))
        cls.html = (cls.tmp / "sheet.html").read_text(encoding="utf-8")
        cls.s = scorecard.sheet_data(json.loads((cls.d / "scorecard.json").read_text(encoding="utf-8")))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_offer_numbers_equal_report_ladder(self):
        lad = {r["grade"]: r["max"] for r in self.report["grade"]["ladder"]}
        n = self.s["negotiation"]
        self.assertEqual((n["opening"], n["target"], n["walk_away"]), (lad["B+"], lad["B-"], lad["C-"]))
        self.assertEqual((n["opening"], n["target"], n["walk_away"]), (1200, 2200, 2900))  # spec's Fusion acceptance
        for v in (1200, 2200, 2900):
            self.assertIn(scorecard.money(v), self.html)
        self.assertIn("Open $1,200 · Target $2,200 · Walk away above $2,900", self.out)

    def test_repair_ranges_equal_report(self):
        by_item = {r["item"]: r for r in self.report["repairs"]}
        priced = [f for f in self.s["flags"] if f["shop"]]
        self.assertEqual(len(priced), 3)
        for f in priced:
            self.assertEqual(f["shop"], by_item[f["repair"]]["shop"])
            self.assertEqual(f["diy"], by_item[f["repair"]]["diy"])
            self.assertIn(scorecard.mrange(f["shop"]), self.html)
        self.assertEqual(self.s["repairs"], self.report["grade"]["repairs"])
        self.assertEqual(self.s["letter"], self.report["grade"]["letter"])
        self.assertEqual(self.s["price"], self.report["grade"]["price"])
        self.assertIn("$1,050–2,050", self.html)

    def test_worst_flag_first_and_symptoms_folded_into_repairs(self):
        ids = [f["id"] for f in self.s["flags"]]
        self.assertEqual(ids, ["catalyst_b2", "idle_trims", "evap"])
        self.assertIn("P0430, P0457", self.html)  # codes to show the seller

    def test_fits_a_phone(self):
        self.assertEqual(too_wide(self.html), [])
        self.assertIn("prefers-color-scheme: dark", self.html)
        self.assertIn(':root[data-theme="dark"]', self.html)
        self.assertNotRegex(self.html, r"https?://")  # self-contained: works with no signal at the car

    def test_no_personal_data(self):
        self.assertNotIn("3FAHP0", self.html)  # example VIN is masked: nothing to show
        self.assertNotIn("VIN", self.html)


class WidthChecker(unittest.TestCase):
    def test_catches_wide_things(self):
        ok = '<meta name="viewport" content="width=device-width, initial-scale=1"><style>main{max-width:480px}</style>'
        self.assertEqual(too_wide(ok), [])
        for bad in ("main{width:420px}", "div{min-width: 600px}", "td{white-space:nowrap}"):
            self.assertTrue(too_wide(ok.replace("main{max-width:480px}", bad)), bad)
        self.assertTrue(too_wide(ok + '<img width="800">'))
        self.assertTrue(too_wide("<style></style>"))  # no viewport meta


class EdgeCases(unittest.TestCase):
    def setUp(self):
        self.sc = json.loads((FUSION / "scorecard.json").read_text(encoding="utf-8"))

    def test_dealbreaker_means_walk_away_at_any_price(self):
        checks(self.sc, rust="fail")
        s = scorecard.sheet_data(self.sc)
        self.assertTrue(s["negotiation"]["walk_away_any_price"])
        html = scorecard.sheet_html(s, "t")
        self.assertIn("Walk away at any price", html)
        self.assertNotIn("Open at", html)
        self.assertEqual(too_wide(html), [])

    def test_no_market_prices_no_offer_numbers(self):
        self.sc["market"]["tiers"] = {}
        s = scorecard.sheet_data(self.sc)
        self.assertIsNone(s["negotiation"])
        self.assertIn("No market prices yet", scorecard.sheet_html(s, "t"))

    def test_at_most_five_flags(self):
        checks(self.sc, brakes="fail", tires="fail", leaks="fail", cooling="warn", charging="fail")
        s = scorecard.sheet_data(self.sc)
        self.assertEqual(len(s["flags"]), 5)
        self.assertGreater(s["flags_hidden"], 0)
        self.assertIn("more in the full report", scorecard.sheet_html(s, "t"))

    def test_vin_last_six_only(self):
        self.sc["vehicle"]["vin"] = "1HGCM82633A004352"  # synthetic test VIN
        html = scorecard.sheet_html(scorecard.sheet_data(self.sc), "t")
        self.assertIn("VIN …004352", html)
        self.assertNotIn("1HGCM8263", html)

    def test_escapes_text(self):
        self.sc["repairs"][0]["item"] = "<script>x</script>"
        html = scorecard.sheet_html(scorecard.sheet_data(self.sc), "t")
        self.assertNotIn("<script>x", html)


if __name__ == "__main__":
    unittest.main()
