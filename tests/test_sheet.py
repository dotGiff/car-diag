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


OFFER_RE = re.compile(r'<div class="num (open|target|walk)"><span>[^<]*</span><b>\$([\d,]+)</b></div>')


def offer_errors(html, n):
    """Each labelled block (open / target / walk) holds its own number from negotiation(), in that order."""
    found = [(k, int(v.replace(",", ""))) for k, v in OFFER_RE.findall(html)]
    want = [("open", n["opening"]), ("target", n["target"]), ("walk", n["walk_away"])]
    return [] if found == want else [f"offer blocks {found} != {want}"]


def li_errors(html, flags):
    """The i-th <li> holds the i-th flag's title and its own range (shop, else DIY), and no other flag's range."""
    lis = re.findall(r"<li>(.*?)</li>", html, re.S)
    if len(lis) != len(flags):
        return [f"{len(lis)} <li> for {len(flags)} flags"]
    errs = []
    rng = lambda f: scorecard.mrange(f["shop"] or f["diy"]) if (f["shop"] or f["diy"]) else None
    for i, (li, f) in enumerate(zip(lis, flags)):
        if scorecard.html_escape(f["title"]) not in li:
            errs.append(f"li {i}: no title {f['title']}")
        own = rng(f)
        if own and own not in li:
            errs.append(f"li {i}: no range {own}")
        for j, g in enumerate(flags):
            other = rng(g)
            if j != i and other and other != own and other in li:
                errs.append(f"li {i}: holds flag {j}'s range {other}")
    return errs


def total_of(s):
    """Shown ranges plus the '+N more' sums."""
    sh = scorecard.sum_ranges(s["flags"], "shop")
    dy = scorecard.sum_ranges(s["flags"], "diy")
    h = s["hidden"]
    return [sh[0] + h["shop"][0], sh[1] + h["shop"][1]], [dy[0] + h["diy"][0], dy[1] + h["diy"][1]]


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

    def test_labelled_blocks_hold_their_own_numbers(self):
        self.assertEqual(offer_errors(self.html, self.s["negotiation"]), [])
        self.assertEqual(li_errors(self.html, self.s["flags"]), [])

    def test_swapped_labels_are_caught(self):
        swapped = self.html.replace("$1,200", "@@").replace("$2,900", "$1,200").replace("@@", "$2,900")
        self.assertTrue(offer_errors(swapped, self.s["negotiation"]))
        lis = self.html.replace("$600–1,200", "@@").replace("$300–500", "$600–1,200").replace("@@", "$300–500")
        self.assertTrue(li_errors(lis, self.s["flags"]))

    def test_listed_ranges_add_up_to_total(self):
        self.assertEqual(total_of(self.s), (self.s["repairs"]["shop"], self.s["repairs"]["diy"]))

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


class DiyOnlyGrade(unittest.TestCase):
    """#44: a repair priced DIY only is never $0 in the grade, the as-is value or the ladder."""

    def setUp(self):
        self.sc = json.loads((FUSION / "scorecard.json").read_text(encoding="utf-8"))
        self.before = scorecard.compute_grade(self.sc)

    def test_diy_only_counts_at_diy_price_and_is_provisional(self):
        for r in self.sc["repairs"]:
            r["shop"] = None  # DIY still $400–900 in total
        g = scorecard.compute_grade(self.sc)
        good = self.sc["market"]["tiers"]["good"]
        self.assertEqual(g["repairs"]["counted"], [400, 900])
        self.assertEqual(g["as_is"], [good[0] - 900, good[1] - 400])
        self.assertLess(g["as_is"][1], good[1])  # not the full good-condition value
        self.assertLessEqual(g["ladder"][0]["max"], self.before["ladder"][0]["max"] + 1000)
        self.assertNotEqual(g["letter"], "B-")  # was B− with every repair at $0
        self.assertTrue(g["provisional"])
        self.assertEqual(len(g["repairs"]["shop_unknown"]), 3)
        self.assertIn("Shop price unknown for 3 repairs", g["explanation"])
        self.assertIn("counted at the DIY price ($400–900)", g["explanation"])
        self.assertIn("Provisional until a shop quote is in", g["explanation"])
        self.assertIn("provisional", scorecard.sheet_text(scorecard.sheet_data(self.sc, g)))

    def test_one_diy_only_repair_adds_its_diy_range(self):
        self.sc["repairs"][0]["shop"] = [0, 0]  # intake gasket: shop $300–500 → unknown, DIY $50–150
        g = scorecard.compute_grade(self.sc)
        sh = self.before["repairs"]["shop"]
        self.assertEqual(g["repairs"]["counted"], [sh[0] - 300 + 50, sh[1] - 500 + 150])
        self.assertTrue(g["provisional"])
        self.assertIn("Shop price unknown for Upper intake gasket", g["explanation"])

    def test_unpriced_repair_is_provisional_and_shown(self):
        """A repair with neither a shop nor a DIY price counts $0, so the grade, sheet and report say so."""
        for c in self.sc["checks"]:
            if c["status"] == "pending":
                c["status"] = "pass"
        self.assertFalse(scorecard.compute_grade(self.sc)["provisional"])
        self.sc["repairs"].append({"item": "Timing chain (seller mentioned rattle)", "diy": None, "shop": None, "check_ids": []})
        g = scorecard.compute_grade(self.sc)
        self.assertTrue(g["provisional"])
        self.assertEqual(g["repairs"]["unpriced"], ["Timing chain (seller mentioned rattle)"])
        self.assertIn("No price yet for Timing chain (seller mentioned rattle)", g["explanation"])
        self.assertIn("Provisional until every repair is priced.", g["explanation"])
        s = scorecard.sheet_data(self.sc, g)
        txt, html = scorecard.sheet_text(s), scorecard.sheet_html(s, "t")
        for out in (txt, html):
            self.assertIn("Provisional: 1 repair not priced yet", out)
        self.assertIn("provisional", txt.splitlines()[1])

    def test_fully_shop_priced_grade_unchanged(self):
        g = self.before
        self.assertEqual(g["repairs"]["counted"], g["repairs"]["shop"])
        self.assertEqual(g["repairs"]["shop_unknown"], [])
        self.assertEqual((g["letter"], g["as_is"]), ("C-", [810, 2210]))


class SharedPagesVinLastSix(unittest.TestCase):
    """Published pages (report, sheet, compare) show a VIN as its last 6 only, embedded JSON included."""

    def render(self, sc):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "car"
            d.mkdir()
            (d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
            out = d / "report.html"
            run(["render", str(d), "--out", str(out)])
            return out.read_text(encoding="utf-8")

    def test_fusion_example_report_has_no_vin(self):
        sc = json.loads((FUSION / "scorecard.json").read_text(encoding="utf-8"))
        html = self.render(sc)
        self.assertNotIn(sc["vehicle"]["vin"], html)
        self.assertNotIn("3FAHP0HG5CR", html)  # its known part (the last 6 aren't known, so no VIN at all)

    def test_full_vin_and_mismatch_masked_in_report_sheet_and_compare(self):
        import compare
        sc = json.loads((FUSION / "scorecard.json").read_text(encoding="utf-8"))
        sc["vehicle"]["vin"] = "1HGCM82633A004352"  # synthetic test VINs
        sc["listing"]["url"] = "https://example.com/listing/1HGCM82633A004352"
        sc["repairs"].append({"item": "Check title for 2T1BURHE0JC123456", "diy": [10, 20], "shop": None, "check_ids": []})
        sc["repairs"].append({"item": "Ask about 2T1BURHE0JC654321", "check_ids": []})  # no price at all
        c = next(c for c in sc["checks"] if c["id"] == "vin_match")
        c.update(status="fail", value="1HGCM82633A654321",
                 detail="The car reports 1HGCM82633A654321, but the listing says 1HGCM82633A004352")
        html = self.render(sc)
        self.assertIn("…004352", html)
        self.assertIn("…654321", html)
        s = scorecard.sheet_data(sc)
        cmp = compare.compare([("a", sc, None, "a"), ("b", json.loads((FUSION / "scorecard.json").read_text()), None, "b")])
        for out in (html, scorecard.sheet_text(s), scorecard.sheet_html(s, "t"), compare.text(cmp), compare.html(cmp), json.dumps(cmp)):
            for bad in ("1HGCM82633A004352", "1HGCM82633A654321", "33A004", "33A654", "2T1BURHE0JC"):
                self.assertNotIn(bad, out)
        self.assertEqual(sc["vehicle"]["vin"], "1HGCM82633A004352")  # the scorecard itself keeps it
        row = next(c for c in cmp["cars"] if c["dir"] == "a")
        self.assertIn("Check title for …123456", row["repairs"]["shop_unknown"])
        self.assertIn("Ask about …654321", row["repairs"]["unpriced"])

    def test_masker_boundaries(self):
        """A 17-digit listing id, a hash or a long part number survives; the car's VIN in a URL doesn't."""
        sc = {"vehicle": {"vin": "1HGCM82633A004352"}}  # synthetic test VIN
        m = scorecard.vin_tail_masker(sc)
        for keep in ("https://www.facebook.com/marketplace/item/12345678901234567/",
                     "https://example.com/itm/98765432109876543?hash=a3f9c2e81b7d4f60a3f9c2e81b7d4f60",
                     "part ABCDEFGHJKLMNPRSTUV2", "ref 12345678901234567"):
            self.assertEqual(m(keep), keep)
        self.assertEqual(m("https://example.com/cars/1HGCM82633A004352/details"), "https://example.com/cars/…004352/details")
        self.assertEqual(m("https://example.com/cars/vin1HGCM82633A004352x"), "https://example.com/cars/vin…004352x")
        self.assertEqual(m("Reported VIN: 2T1BURHE0JC654321."), "Reported VIN: …654321.")
        self.assertEqual(m("IMG_2T1BURHE0JC654321.jpg"), "IMG_…654321.jpg")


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
        self.assertGreater(s["hidden"]["count"], 0)
        self.assertIn("more in the full report", scorecard.sheet_html(s, "t"))

    def test_shared_check_id_lists_each_repair(self):
        self.sc["repairs"].append({"item": "PCV valve and hose", "fixes": "Idle vacuum leak", "diy": [20, 60],
                                   "shop": [120, 220], "check_ids": ["idle_trims"]})
        s = scorecard.sheet_data(self.sc)
        idle = [f for f in s["flags"] if f["id"] == "idle_trims"]
        self.assertEqual([f["shop"] for f in idle], [[300, 500], [120, 220]])
        self.assertEqual(total_of(s), (s["repairs"]["shop"], s["repairs"]["diy"]))
        html = scorecard.sheet_html(s, "t")
        self.assertEqual(li_errors(html, s["flags"]), [])

    def test_unlinked_repair_is_listed_and_adds_up(self):
        self.sc["repairs"].append({"item": "Front brake pads", "diy": [60, 100], "shop": [200, 300], "check_ids": []})
        self.sc["repairs"].append({"item": "Tie rod end", "diy": [40, 80], "shop": [150, 250], "check_ids": ["tires"]})
        s = scorecard.sheet_data(self.sc)
        other = [f for f in s["flags"] if f["other"]]
        self.assertEqual([f["repair"] for f in other], ["Front brake pads", "Tie rod end"])
        self.assertEqual(total_of(s), (s["repairs"]["shop"], s["repairs"]["diy"]))
        self.assertIn("Front brake pads", scorecard.sheet_html(s, "t"))

    def test_unlinked_repair_keeps_code_flags(self):
        """Only a repair linked to a code-family flag folds the MIL / code flags; an unrelated one must not hide them."""
        self.sc["repairs"] = [{"item": "Brake pads", "diy": [60, 100], "shop": [200, 300], "check_ids": []}]
        g = scorecard.compute_grade(self.sc)
        entries, _ = scorecard.sheet_flags(self.sc, g, limit=99)
        ids = [f["id"] for f in entries]
        self.assertEqual(ids, ["mil_off", "stored_codes", "permanent_codes", "catalyst_b2", "idle_trims", "evap", None])

    def test_hidden_repairs_still_add_up(self):
        checks(self.sc, brakes="fail", tires="fail", leaks="fail")
        for cid, lo in (("brakes", 200), ("tires", 400), ("leaks", 100)):
            self.sc["repairs"].append({"item": cid, "diy": [lo // 2, lo], "shop": [lo, 2 * lo], "check_ids": [cid]})
        s = scorecard.sheet_data(self.sc)
        self.assertGreater(s["hidden"]["count"], 0)
        self.assertEqual(total_of(s), (s["repairs"]["shop"], s["repairs"]["diy"]))
        self.assertIn(scorecard.mrange(s["hidden"]["shop"]), scorecard.sheet_html(s, "t"))

    def test_repairs_worth_more_than_the_car(self):
        self.sc["repairs"].append({"item": "Transmission rebuild", "diy": [2500, 3500], "shop": [4000, 6000],
                                   "check_ids": ["trans_shifts"]})
        checks(self.sc, trans_shifts="warn")
        g = scorecard.compute_grade(self.sc)
        self.assertTrue(all(r["max"] is None or r["max"] >= 0 for r in g["ladder"]), g["ladder"])  # report too
        s = scorecard.sheet_data(self.sc, g)
        self.assertTrue(s["negotiation"]["upside_down"])
        html = scorecard.sheet_html(s, "t")
        self.assertIn("Repairs cost more than the car is worth: walk away, or parts-car price only", html)
        self.assertNotIn('class="num', html)
        self.assertIn(scorecard.UPSIDE_DOWN, scorecard.sheet_text(s))

    def test_top_rung_zero_is_not_upside_down(self):
        self.sc["repairs"] = [{"item": "Engine work", "diy": [500, 700], "shop": [2600, 2900], "check_ids": ["idle_trims"]}]
        g = scorecard.compute_grade(self.sc)
        lad = {r["grade"]: r["max"] for r in g["ladder"]}
        s = scorecard.sheet_data(self.sc, g)
        n = s["negotiation"]
        self.assertFalse(n["upside_down"])
        self.assertEqual((n["opening"], n["target"], n["walk_away"]), (0, 650, 2800))
        self.assertEqual((n["opening"], n["target"], n["walk_away"]), (lad["B+"], lad["B-"], lad["C-"]))  # = report
        html = scorecard.sheet_html(s, "t")
        self.assertNotIn(scorecard.UPSIDE_DOWN, html)
        self.assertEqual(offer_errors(html, n), [])
        self.assertIn("No good-deal price", html)
        self.assertIn("Open $0 (no good-deal price) · Target $650 · Walk away above $2,800", scorecard.sheet_text(s))

    def test_text_names_each_repair_on_a_shared_flag(self):
        self.sc["repairs"].append({"item": "PCV valve and hose", "diy": [20, 60], "shop": [120, 220],
                                   "check_ids": ["idle_trims"]})
        text = scorecard.sheet_text(scorecard.sheet_data(self.sc))
        self.assertIn("(Upper intake gasket", text)
        self.assertIn("(PCV valve and hose)", text)
        self.assertNotIn("(Evap smoke test", text)  # single-repair flags stay short

    def test_diy_only_repair_shows_its_cost(self):
        self.sc["repairs"][0]["shop"] = None
        s = scorecard.sheet_data(self.sc)
        f = next(f for f in s["flags"] if f["id"] == "idle_trims")
        self.assertEqual(scorecard.cost_text(f), "DIY $50–150, shop ?")
        html = scorecard.sheet_html(s, "t")
        self.assertIn("DIY $50–150", html)
        self.assertEqual(li_errors(html, s["flags"]), [])
        self.sc["repairs"][0]["diy"] = None
        f = next(f for f in scorecard.sheet_data(self.sc)["flags"] if f["id"] == "idle_trims")
        self.assertEqual(scorecard.cost_text(f), "not priced yet")

    def test_vin_last_six_only(self):
        self.sc["vehicle"]["vin"] = "1HGCM82633A004352"  # synthetic test VIN
        html = scorecard.sheet_html(scorecard.sheet_data(self.sc), "t")
        self.assertIn("VIN …004352", html)
        self.assertNotIn("1HGCM8263", html)

    def test_vin_mismatch_flag_shows_last_six_only(self):
        """#42: on a VIN mismatch the flag's value is the scan's full VIN; the sheet prints its last 6 only."""
        self.sc["vehicle"]["vin"] = "1HGCM82633A004352"  # synthetic test VINs
        c = next(c for c in self.sc["checks"] if c["id"] == "vin_match")
        c.update(status="fail", value="1HGCM82633A654321",
                 detail="The car reports 1HGCM82633A654321, but the listing says 1HGCM82633A004352")
        self.sc["repairs"][0]["item"] = "Confirm 1HGCM82633A004352 on the dash plate"
        s = scorecard.sheet_data(self.sc)
        f = next(f for f in s["flags"] if f["id"] == "vin_match")
        self.assertEqual(f["value"], "…654321")
        out = scorecard.sheet_text(s) + scorecard.sheet_html(s, "t")
        self.assertIn("…654321", out)
        for full in ("1HGCM82633A654321", "1HGCM82633A004352", "1HGCM8263"):
            self.assertNotIn(full, out)
        self.assertNotIn("33A654", out)  # nothing past the last 6

    def test_escapes_text(self):
        self.sc["repairs"][0]["item"] = "<script>x</script>"
        html = scorecard.sheet_html(scorecard.sheet_data(self.sc), "t")
        self.assertNotIn("<script>x", html)


if __name__ == "__main__":
    unittest.main()
