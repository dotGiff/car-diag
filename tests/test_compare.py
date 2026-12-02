"""Compare prospects (tools/compare.py, `scorecard compare`): rank by true cost, never recommend on missing data.

Fixtures: the Fusion example (provisional: title and mileage history not checked) and a synthetic, fully checked
2011 Corolla (tests/fixtures/compare/, placeholder VIN). Ranking cases build variants of the Corolla in memory.

Run: python -m unittest discover -s tests
"""
import contextlib
import copy
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import compare  # noqa: E402
import scorecard  # noqa: E402
from test_sheet import too_wide  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
COROLLA = ROOT / "tests" / "fixtures" / "compare" / "2011-toyota-corolla"


def load(d):
    return json.loads((d / "scorecard.json").read_text(encoding="utf-8"))


def variant(base, name=None, price=None, assumed=None, shop=None, diy=None, **checks):
    """A copy of `base` with a new model name, price, one repair's ranges, or check statuses (id=status)."""
    sc = copy.deepcopy(base)
    if name:
        sc["vehicle"]["model"] = name
    if price is not None:
        sc["listing"]["asking_price"] = price
    if assumed is not None:
        sc["listing"]["asking_price"], sc["listing"]["assumed_price"] = None, assumed
        sc["listing"]["price_note"] = "Synthetic: assumed market price"
    if shop is not None or diy is not None:
        sc["repairs"] = [{"item": "Synthetic repair", "diy": diy, "shop": shop, "check_ids": ["brakes"]}]
    for cid, st in checks.items():
        next(c for c in sc["checks"] if c["id"] == cid)["status"] = st
    return sc


def run_cli(argv):
    buf, saved = io.StringIO(), sys.argv
    try:
        with contextlib.redirect_stdout(buf):
            sys.argv = ["scorecard.py"] + argv
            scorecard.main()
    finally:
        sys.argv = saved
    return buf.getvalue()


class TestFusionVsFixture(unittest.TestCase):
    def setUp(self):
        self.fusion, self.corolla = load(FUSION), load(COROLLA)
        self.cmp = compare.compare([(FUSION, self.fusion, None, "fusion"), (COROLLA, self.corolla, None, "corolla")])
        self.by = {c["name"]: c for c in self.cmp["cars"]}

    def test_fixture_is_synthetic(self):
        self.assertTrue(self.corolla["vehicle"]["vin"].startswith("SYNTH"))
        self.assertIn("Synthetic", self.corolla["_fixture"])

    def test_numbers_come_from_compute_grade(self):
        for sc, name in ((self.fusion, "2012 Ford Fusion"), (self.corolla, "2011 Toyota Corolla")):
            g, c = scorecard.compute_grade(sc), self.by[name]
            self.assertEqual(c["letter"], g["letter"])
            self.assertEqual(c["price"], g["price"])
            self.assertEqual(c["repairs"], g["repairs"])
            shop = g["repairs"]["shop"]
            self.assertEqual(c["true_cost"], [g["price"] + shop[0], g["price"] + shop[1]])
        f = self.by["2012 Ford Fusion"]
        self.assertEqual((f["letter"], f["price"], f["basis"], f["true_cost"]), ("C-", 2860, "assumed", [3910, 4910]))

    def test_ranked_by_true_cost_and_verdict(self):
        names = [c["name"] for c in self.cmp["cars"]]
        self.assertEqual(names, ["2011 Toyota Corolla", "2012 Ford Fusion"])
        v = self.cmp["verdict"]
        self.assertEqual((v["kind"], v["pick"]), ("win", "2011 Toyota Corolla"))
        self.assertIn("$185 less", v["line"])
        self.assertEqual(self.by["2012 Ford Fusion"]["status"], "provisional")
        self.assertEqual(len(self.by["2012 Ford Fusion"]["flags"]), 3)

    def test_cli_table_and_html(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        before = (FUSION / "scorecard.json").read_bytes()
        out = run_cli(["compare", str(FUSION), str(COROLLA), "--out", str(tmp / "c.html")])
        self.assertEqual((FUSION / "scorecard.json").read_bytes(), before, "compare must not write scorecards")
        for want in ("True cost", "Flag 3", "Rule: Ranked by true cost", "2011 Toyota Corolla wins", "PROVISIONAL", "assumed $2,860"):
            self.assertIn(want, out)
        self.assertTrue(out.strip().splitlines()[-2].startswith("2011 Toyota Corolla wins"))
        h = (tmp / "c.html").read_text(encoding="utf-8")
        self.assertEqual(too_wide(h), [])
        self.assertIn("--bad-soft", h)  # the sheet's tokens
        self.assertNotIn(self.corolla["vehicle"]["vin"], h)

    def test_needs_two(self):
        with self.assertRaises(SystemExit):
            run_cli(["compare", str(COROLLA)])


class TestRanking(unittest.TestCase):
    def setUp(self):
        self.base = load(COROLLA)  # $3,400 asking, shop $650–1,000 → $4,050–4,400

    def cmp(self, *scs, offers=None):
        offers = offers or {}
        return compare.compare([(f"d{i}", sc, offers.get(i), f"d{i}") for i, sc in enumerate(scs)])

    def test_dealbreaker_never_first(self):
        cheap_bad = variant(self.base, "Cheapo", price=500, title_clean="fail")
        pricey = variant(self.base, "Pricey", price=6000)
        r = self.cmp(cheap_bad, pricey)
        self.assertEqual([c["name"] for c in r["cars"]], ["2011 Toyota Pricey", "2011 Toyota Cheapo"])
        last = r["cars"][-1]
        self.assertEqual((last["status"], last["letter"]), ("walk_away", "F"))
        self.assertTrue(last["flags"][0].startswith("Dealbreaker: clean title"))
        self.assertEqual(r["verdict"]["pick"], "2011 Toyota Pricey")
        self.assertIn("WALK AWAY", compare.text(r))

    def test_all_walk_away_no_pick(self):
        r = self.cmp(variant(self.base, "A", rust="fail"), variant(self.base, "B", oil_condition="fail"))
        self.assertEqual((r["verdict"]["kind"], r["verdict"]["pick"]), ("none", None))

    def test_provisional_cant_call_it_yet(self):
        # unscanned car $300 cheaper by midpoint, but its top ($4,400 - 300 + 350 = $4,450) isn't below $4,225
        prov = variant(self.base, "Unscanned", price=3100, shop=[650, 1350], diy=[380, 550], misfires="pending")
        checked = variant(self.base, "Checked")
        r = self.cmp(checked, prov)
        self.assertEqual(r["cars"][0]["name"], "2011 Toyota Unscanned")
        self.assertEqual(r["cars"][0]["status"], "provisional")
        v = r["verdict"]
        self.assertEqual((v["kind"], v["pick"]), ("cant_call", None))
        self.assertTrue(v["line"].startswith("Can't call it yet"))
        self.assertIn("2011 Toyota Checked is the cheapest fully checked car", v["line"])

    def test_provisional_wins_when_cheaper_at_top_of_range(self):
        prov = variant(self.base, "Unscanned", price=2000, misfires="pending")  # top $3,000 < $4,225
        r = self.cmp(variant(self.base, "Checked"), prov)
        v = r["verdict"]
        self.assertEqual((v["kind"], v["pick"]), ("win", "2011 Toyota Unscanned"))
        self.assertIn("provisional, but cheaper even at the top", v["line"])

    def test_only_provisional_cars_cant_call(self):
        r = self.cmp(variant(self.base, "A", misfires="pending"), variant(self.base, "B", price=9000, rust="pending"))
        self.assertEqual(r["verdict"]["kind"], "cant_call")

    def test_unpriced_fail_is_provisional(self):
        sc = variant(self.base, "Leaky", price=1000, leaks="fail")  # no repair covers "leaks"
        r = self.cmp(variant(self.base, "Checked"), sc)
        leaky = next(c for c in r["cars"] if c["name"] == "2011 Toyota Leaky")
        self.assertEqual(leaky["status"], "provisional")
        self.assertIn("No fluid leaks (no repair priced)", leaky["pending"])

    def test_tie(self):
        a = variant(self.base, "Alpha", price=3400)
        b = variant(self.base, "Beta", price=3450)  # $50 apart
        v = self.cmp(a, b)["verdict"]
        self.assertEqual((v["kind"], v["pick"]), ("tie", None))
        self.assertTrue(v["line"].startswith("Too close to call"))

    def test_price_bases(self):
        asking = variant(self.base, "Asking", price=3600)            # mid $4,425
        assumed = variant(self.base, "Assumed", assumed=3300)        # mid $4,125
        r = self.cmp(asking, assumed)
        self.assertEqual([c["basis"] for c in r["cars"]], ["assumed", "asking"])
        self.assertIn("price assumed", r["verdict"]["line"])
        self.assertTrue(any(n.startswith("Prices:") for n in r["notes"]))
        # an offer on the asking car flips the order, and the grade is re-computed at the offer
        r2 = self.cmp(asking, assumed, offers={0: 2800})
        top = r2["cars"][0]
        self.assertEqual((top["name"], top["basis"], top["price"]), ("2011 Toyota Asking", "offered", 2800))
        sc = copy.deepcopy(asking)
        sc["listing"]["asking_price"] = 2800
        self.assertEqual(top["letter"], scorecard.compute_grade(sc)["letter"])
        self.assertEqual(asking["listing"]["asking_price"], 3600, "offer must not change the input")

    def test_no_price_listed_after_priced(self):
        none = variant(self.base, "Unpriced")
        none["listing"]["asking_price"] = None
        r = self.cmp(none, variant(self.base, "Priced", price=9000))
        self.assertEqual([c["status"] for c in r["cars"]], ["checked", "no_price"])
        self.assertEqual(r["verdict"]["kind"], "win")
        self.assertIn("only car with a price", r["verdict"]["line"])

    def test_diy_only_said_out_loud(self):
        diy = variant(self.base, "Diy", shop=[0, 0], diy=[100, 200])
        r = self.cmp(diy, variant(self.base, "Shop", price=5000))
        c = r["cars"][0]
        self.assertEqual(c["diy_only"], ["Synthetic repair"])
        self.assertEqual(c["true_cost"], [3500, 3600])
        self.assertIn("DIY-only pricing", r["verdict"]["line"])
        self.assertTrue(any("DIY-only pricing" in n for n in r["notes"]))

    def test_offer_cli_and_unknown_offer(self):
        out = run_cli(["compare", str(FUSION), str(COROLLA), "--offer", f"{COROLLA}=4000", "--json"])
        d = json.loads(out)
        cor = next(c for c in d["cars"] if c["name"] == "2011 Toyota Corolla")
        self.assertEqual((cor["basis"], cor["price"]), ("offered", 4000))
        with self.assertRaises(SystemExit):
            run_cli(["compare", str(FUSION), str(COROLLA), "--offer", "nope=1"])


if __name__ == "__main__":
    unittest.main()
