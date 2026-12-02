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
        sc["repairs"] = [{"item": "Synthetic repair", "diy": diy, "shop": shop, "check_ids": ["brakes", "tires"]}]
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
        self.assertIn("no asking price (assumed $2,860)", self.by["2012 Ford Fusion"]["pending"])
        self.assertEqual(sum_errors(v["line"]), [])
        self.assertEqual(len(self.by["2012 Ford Fusion"]["flags"]), 3)

    def test_fusion_codes_and_issues_are_priced(self):
        # its repairs name P0430 / P0455 / P0457, and its confirmed model issues link to them by check_ids
        f = self.by["2012 Ford Fusion"]
        self.assertEqual(compare.uncovered_codes(self.fusion), ([], []))
        self.assertEqual(compare.admitted_unpriced(self.fusion), [])
        self.assertFalse([p for p in f["pending"] if "admitted" in p or "not priced" in p or "no repair priced" in p])
        self.assertEqual(f["pending"], ["Clean title not checked", "Mileage consistent with history not checked",
                                        "no asking price (assumed $2,860)"])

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
        # unscanned car $300 cheaper by midpoint, but its top ($4,450) isn't below the checked car's low ($4,050)
        prov = variant(self.base, "Unscanned", price=3100, shop=[650, 1350], diy=[380, 550], misfires="pending")
        checked = variant(self.base, "Checked")
        r = self.cmp(checked, prov)
        self.assertEqual(r["cars"][0]["name"], "2011 Toyota Unscanned")
        self.assertEqual(r["cars"][0]["status"], "provisional")
        v = r["verdict"]
        self.assertEqual((v["kind"], v["pick"]), ("cant_call", None))
        self.assertTrue(v["line"].startswith("Can't call it yet"))
        self.assertIn("its top must be under $4,050, the lowest low end of the fully checked cars (2011 Toyota Checked", v["line"])

    def test_provisional_top_between_checked_low_and_mid_cant_call(self):
        # top $4,100: under the checked car's midpoint ($4,225) but not under its low end ($4,050)
        prov = variant(self.base, "Unscanned", price=3100, misfires="pending")
        r = self.cmp(variant(self.base, "Checked"), prov)
        self.assertEqual(r["cars"][0]["true_cost"], [3750, 4100])
        self.assertEqual(r["verdict"]["kind"], "cant_call")

    def test_provisional_must_beat_every_checked_low(self):
        # top $4,000 beats one checked car's low ($4,050) but not the cheaper-at-the-low-end one ($3,950)
        prov = variant(self.base, "Unscanned", price=3000, shop=[650, 1000], misfires="pending")  # 3650–4000
        wide = variant(self.base, "Wide", price=3300, shop=[650, 1500])                          # 3950–4800
        r = self.cmp(variant(self.base, "Checked"), wide, prov)
        self.assertEqual(r["verdict"]["kind"], "cant_call")
        self.assertIn("under $3,950", r["verdict"]["line"])

    def test_provisional_wins_when_cheaper_at_top_of_range(self):
        prov = variant(self.base, "Unscanned", price=2000, misfires="pending")  # top $3,000 < $4,050
        r = self.cmp(variant(self.base, "Checked"), prov)
        v = r["verdict"]
        self.assertEqual((v["kind"], v["pick"]), ("win", "2011 Toyota Unscanned"))
        self.assertIn("its top, $3,000, is under $4,050, the lowest low end of the fully checked cars", v["line"])

    def test_only_provisional_cars_cant_call(self):
        r = self.cmp(variant(self.base, "A", misfires="pending"), variant(self.base, "B", price=9000, rust="pending"))
        self.assertEqual(r["verdict"]["kind"], "cant_call")
        self.assertIn("no car is fully checked", r["verdict"]["line"])

    def test_unpriced_fail_is_provisional(self):
        sc = variant(self.base, "Leaky", price=1000, leaks="fail")  # no repair covers "leaks"
        r = self.cmp(variant(self.base, "Checked"), sc)
        leaky = next(c for c in r["cars"] if c["name"] == "2011 Toyota Leaky")
        self.assertEqual(leaky["status"], "provisional")
        self.assertIn("No fluid leaks: no repair priced", leaky["pending"])

    def test_unpriced_warn_is_provisional(self):
        # a cheap car with a warn and no repair for it: its flag row says "not priced yet", so it's not "checked"
        sc = variant(self.base, "Hot", price=1000)
        c = next(c for c in sc["checks"] if c["id"] == "cooling")
        c.update(status="warn", value="peak 112 °C")
        r = self.cmp(variant(self.base, "Checked"), sc)
        hot = next(c for c in r["cars"] if c["name"] == "2011 Toyota Hot")
        self.assertTrue(any("not priced yet" in f for f in hot["flags"]))
        self.assertEqual(hot["status"], "provisional")
        self.assertIn(c["label"] + ": no repair priced", hot["pending"])
        # its top ($1,000 + $650–1,000 = $2,000) is still under the checked car's low end, so it may win, flagged
        self.assertEqual(r["verdict"]["kind"], "win")
        self.assertIn("provisional", r["verdict"]["line"])

    def test_admitted_unpriced_model_issue_is_provisional(self):
        import previsit as pv
        issue = json.loads((ROOT / "tests" / "fixtures" / "previsit" / "scorecard.json").read_text(encoding="utf-8"))["model_issues"][0]
        a = variant(self.base, "Alpha")  # $3,400, same as b's low end region: 4,050–4,400
        a["model_issues"] = [copy.deepcopy(issue)]
        b = variant(self.base, "Beta", price=3700)  # 4,350–4,700
        before = self.cmp(copy.deepcopy(a), b)
        self.assertEqual((before["verdict"]["kind"], before["verdict"]["pick"]), ("win", "2011 Toyota Alpha"))
        effect = pv.fact_issue(a, "6f35_transmission", "yes", "seller", "slips between 2nd and 3rd")
        self.assertIn("not priced yet", effect)
        r = self.cmp(a, b)
        alpha = next(c for c in r["cars"] if c["name"] == "2011 Toyota Alpha")
        self.assertEqual(alpha["status"], "provisional")
        self.assertIn("6F35 transmission: admitted by seller, not priced", alpha["pending"])
        self.assertEqual(r["verdict"]["kind"], "cant_call")
        # once its repair is priced (--price-repair), it's checked again
        pv.fact_issue(a, "6f35_transmission", "yes", "seller", "leaks at the axle seal", price_repair=True)
        alpha = next(c for c in self.cmp(a, b)["cars"] if c["name"] == "2011 Toyota Alpha")
        self.assertNotIn("6F35 transmission: admitted by seller, not priced", alpha["pending"])

    def test_fail_with_rangeless_repair_is_provisional(self):
        sc = variant(self.base, "Leaky", price=1000, leaks="fail")
        sc["repairs"].append({"item": "Find the leak", "fixes": "Oil leak", "check_ids": ["leaks"]})  # no shop, no DIY
        sc["repairs"].append({"item": "Reseal", "shop": [0, 0], "diy": [0, 0], "check_ids": ["leaks"]})
        r = self.cmp(variant(self.base, "Checked"), sc)
        leaky = next(c for c in r["cars"] if c["name"] == "2011 Toyota Leaky")
        self.assertEqual(leaky["status"], "provisional")
        self.assertIn("No fluid leaks: no repair priced", leaky["pending"])

    def test_null_ranges_are_unpriced_not_a_crash(self):
        sc = variant(self.base, "Leaky", price=1000, leaks="fail")
        sc["repairs"].append({"item": "Reseal", "shop": [None, None], "diy": [None, None], "check_ids": ["leaks"]})
        g = scorecard.compute_grade(sc)  # used to raise TypeError in sum_ranges
        self.assertEqual(g["repairs"]["shop"], [650, 1000])
        self.assertIn("not priced yet", scorecard.sheet_text(scorecard.sheet_data(sc, g)))
        leaky = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Leaky")
        self.assertEqual(leaky["status"], "provisional")
        self.assertIn("No fluid leaks: no repair priced", leaky["pending"])

    def code_car(self, **checks):
        """A $3,000 Corolla with only the brakes and tires repairs priced, plus code/MIL check results."""
        sc = variant(self.base, "Code", price=3000)
        for cid, (st, val) in checks.items():
            next(c for c in sc["checks"] if c["id"] == cid).update(status=st, value=val)
        return sc

    def test_codes_with_no_repair_are_provisional(self):
        sc = self.code_car(stored_codes=("fail", "P0171, P0700"), mil_off=("fail", "ON"))
        r = self.cmp(variant(self.base, "Checked", price=3300), sc)  # its low $3,950 < the code car's top $4,000
        c = next(c for c in r["cars"] if c["name"] == "2011 Toyota Code")
        self.assertEqual(c["status"], "provisional")
        self.assertIn("codes with no repair priced: P0171, P0700", c["pending"])
        self.assertTrue(any(f.startswith("Codes with no repair priced: P0171, P0700") for f in c["flags"]))
        self.assertEqual(r["verdict"]["kind"], "cant_call")  # was "fully checked" and the pick before
        # a priced repair that names P0171 only still leaves P0700
        sc["repairs"].append({"item": "Vacuum leak", "fixes": "P0171 lean", "shop": [200, 300], "diy": [50, 80], "check_ids": []})
        c = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Code")
        self.assertIn("codes with no repair priced: P0700", c["pending"])
        # a check_ids link alone doesn't price a code: the repair has to name it in item or fixes
        sc["repairs"].append({"item": "Trans diagnosis", "shop": [150, 300], "diy": [0, 50], "check_ids": ["stored_codes"]})
        c = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Code")
        self.assertIn("codes with no repair priced: P0700", c["pending"])
        sc["repairs"][-1]["fixes"] = "P0700 (TCM code)"
        c = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Code")
        self.assertFalse([p for p in c["pending"] if "no repair priced" in p])  # and the light goes with the codes

    def test_mil_only_is_provisional(self):
        c = next(c for c in self.cmp(variant(self.base, "Checked"), self.code_car(mil_off=("fail", "ON")))["cars"]
                 if c["name"] == "2011 Toyota Code")
        self.assertEqual(c["status"], "provisional")
        self.assertIn("Check engine light on: no repair priced", c["pending"])

    def test_permanent_only_is_provisional(self):
        c = next(c for c in self.cmp(variant(self.base, "Checked"), self.code_car(permanent_codes=("warn", "P0300")))["cars"]
                 if c["name"] == "2011 Toyota Code")
        self.assertEqual(c["status"], "provisional")
        self.assertIn("codes with no repair priced: P0300", c["pending"])

    def admitted(self, repair):
        sc = variant(self.base, "Adm")
        mi = {"area": "Transmission", "this_car": "yes", "this_car_note": "Seller: slips 2–3"}
        if repair is not None:
            mi["repair"] = repair
        sc["model_issues"] = [mi]
        sc["repairs"].append({"shop": [50, 60], "diy": [10, 20], "check_ids": []})  # priced, but no item
        return next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Adm")

    def test_admitted_issue_without_repair_or_item_is_unmatched(self):
        for rep in (None, {"fixes": "slipping", "shop": [1500, 3000]}):
            c = self.admitted(rep)
            self.assertEqual(c["status"], "provisional", rep)
            self.assertIn("Transmission: admitted by seller, not priced", c["pending"])

    def test_admitted_issue_wording_and_explicit_link(self):
        sc = variant(self.base, "Adm")
        sc["model_issues"] = [{"area": "Brake pulsation", "this_car": "yes", "this_car_note": "Report: rotor work"},
                              {"area": "Water pump", "this_car": "yes"}]
        sc["repairs"][0]["model_issue"] = "Brake pulsation"  # car-grade: "when a repair fixes a model issue, set model_issue"
        c = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Adm")
        self.assertNotIn("Brake pulsation: per report, not priced", c["pending"])
        self.assertIn("Water pump: confirmed on the drive, not priced", c["pending"])
        sc["repairs"][0]["model_issue"] = "brake_pulsation"  # the issue id works too
        c = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Adm")
        self.assertNotIn("Brake pulsation: per report, not priced", c["pending"])
        del sc["repairs"][0]["model_issue"]
        c = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Adm")
        self.assertIn("Brake pulsation: per report, not priced", c["pending"])

    def test_shared_check_id_does_not_link_an_issue(self):
        # a transmission leak mapped to `leaks` isn't priced by a valve-cover gasket on `leaks`
        for where in ("issue", "repair"):
            sc = variant(self.base, "Trans", price=1000)
            mi = {"area": "Transmission", "this_car": "yes", "this_car_note": "Seller: drips red fluid",
                  "repair": {"item": "Axle seal", "fixes": "Transmission fluid leak", "shop": [300, 500], "diy": [50, 100],
                             "check_ids": ["leaks"] if where == "repair" else []}}
            if where == "issue":
                mi["check_ids"] = ["leaks"]
            sc["model_issues"] = [mi]
            next(c for c in sc["checks"] if c["id"] == "leaks").update(status="warn", value="oil seep at valve cover")
            sc["repairs"].append({"item": "Valve cover gasket", "fixes": "Oil seep", "shop": [200, 350], "diy": [30, 60],
                                  "check_ids": ["leaks"]})
            c = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Trans")
            self.assertEqual(c["status"], "provisional", where)
            self.assertIn("Transmission: admitted by seller, not priced", c["pending"])

    def filled(self, sc, stored, pending, perm):
        """Run fill-obd's real scan rules (scorecard.apply_scan) with these codes on a parsed Fusion scan."""
        scan = scorecard.parse_scan(FUSION / "scans" / "scan_2026-12-01_1714.md")
        scan["vin"] = None
        scan["dtcs"] = {"stored": stored, "pending": pending, "permanent": perm}
        scorecard.apply_scan(sc, scan, 2)
        return sc

    def code_reasons(self, sc):
        c = compare.compare([("a", sc, None, "a"), ("b", variant(self.base, "Checked"), None, "b")])["cars"]
        return [p for x in c if x["dir"] == "a" for p in x["pending"] if "no repair priced" in p]

    def test_fill_obd_writes_code_lists(self):
        sc = self.filled(variant(self.base, "Code"), ["P0171"], ["P0300"], ["P0420"])
        C = scorecard.check_map(sc)
        self.assertEqual((C["stored_codes"]["codes"], C["stored_codes"]["pending_codes"]), (["P0171"], ["P0300"]))
        self.assertEqual(C["permanent_codes"]["codes"], ["P0420"])
        self.assertEqual(C["permanent_codes"]["value"], "1 permanent")  # the value still has no code in it
        clean = self.filled(variant(self.base, "Clean"), [], [], [])
        self.assertEqual(scorecard.check_map(clean)["stored_codes"]["codes"], [])

    def test_pending_code_needs_a_repair(self):
        sc = self.filled(variant(self.base, "Code", price=1000), ["P0171"], ["P0300"], [])
        sc["repairs"].append({"item": "Vacuum leak", "fixes": "P0171", "shop": [100, 200], "diy": [50, 60], "check_ids": []})
        self.assertIn("codes with no repair priced: P0300", self.code_reasons(sc))

    def test_permanent_only_code_needs_a_repair(self):
        fus = load(FUSION)
        ev = next(r for r in fus["repairs"] if "evap" in r["check_ids"])
        ev["item"], ev["fixes"] = "Evap filler neck", "P0457"  # P0455 is now in no repair (it's permanent only)
        sc = self.filled(fus, ["P0430", "P0457"], ["P0430", "P0457"], ["P0455", "P0430", "P0457"])
        self.assertEqual(self.code_reasons(sc), ["codes with no repair priced: P0455"])
        # older scorecards without the lists: read from value + detail (fill-obd puts permanent codes in detail)
        for k in ("stored_codes", "permanent_codes"):
            for key in ("codes", "pending_codes"):
                scorecard.check_map(sc)[k].pop(key, None)
        self.assertEqual(self.code_reasons(sc), ["codes with no repair priced: P0455"])

    def listed(self, stored=(), pending=(), perm=()):
        """A $1,000 Corolla with the light on and fill-obd's code lists (empty lists included), no code text."""
        sc = self.code_car(mil_off=("fail", "ON"))
        C = scorecard.check_map(sc)
        C["stored_codes"].update(codes=list(stored), pending_codes=list(pending), status="fail" if stored or pending else "pass")
        C["permanent_codes"].update(codes=list(perm), status="fail" if perm else "pass")
        sc["listing"]["asking_price"] = 1000
        return sc

    def test_codes_are_lists_plus_text(self):
        # 1b: empty stored lists, but the stored value names P0300; the permanent list's P0420 is priced
        sc = self.listed(perm=["P0420"])
        scorecard.check_map(sc)["stored_codes"].update(status="fail", value="P0300")
        sc["repairs"].append({"item": "Converter", "fixes": "P0420", "shop": [900, 1500], "diy": [400, 600], "check_ids": []})
        self.assertEqual(self.code_reasons(sc), ["codes with no repair priced: P0300"])
        # 1c: stored list P0420 (priced); permanent codes only in value/detail, not in a list
        sc = self.listed(stored=["P0420"])
        scorecard.check_map(sc)["permanent_codes"].update(status="fail", value="1 permanent", detail="P0455 stay stored")
        sc["repairs"].append({"item": "Converter", "fixes": "P0420", "shop": [900, 1500], "diy": [400, 600], "check_ids": []})
        self.assertEqual(self.code_reasons(sc), ["codes with no repair priced: P0455"])
        # 1d: stored list P0420 only; the detail also names a pending P0300
        sc = self.listed(stored=["P0420"])
        scorecard.check_map(sc)["stored_codes"]["detail"] = "Stored: P0420; pending: P0300"
        sc["repairs"].append({"item": "Converter", "fixes": "P0420", "shop": [900, 1500], "diy": [400, 600], "check_ids": []})
        self.assertEqual(self.code_reasons(sc), ["codes with no repair priced: P0300"])

    def test_set_after_fill_obd_adds_a_code(self):
        # fill-obd wrote the lists; the owner then records a new code with `scorecard set` (value only)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        shutil.copy(FUSION / "scorecard.json", tmp / "scorecard.json")
        self.assertEqual(self.code_reasons(load(tmp)), [])
        run_cli(["set", str(tmp), "stored_codes", "fail", "--value", "P0430, P0457, P0302"])
        sc = load(tmp)
        self.assertEqual(scorecard.check_map(sc)["stored_codes"]["codes"], ["P0430", "P0457"])  # the list is stale
        self.assertEqual(self.code_reasons(sc), ["codes with no repair priced: P0302"])

    def test_check_ids_link_does_not_price_other_codes(self):
        # 6a: a converter linked to every code check fixes P0420 only; pending/permanent P0300 is still unpriced
        sc = self.listed(stored=["P0420"], pending=["P0300"], perm=["P0420", "P0300"])
        sc["repairs"].append({"item": "Converter", "fixes": "P0420", "shop": [900, 1500], "diy": [400, 600],
                              "check_ids": ["catalyst_b1", "stored_codes", "permanent_codes", "mil_off"]})
        r = compare.compare([("a", sc, None, "a"), ("b", variant(self.base, "Checked"), None, "b")])
        a = next(c for c in r["cars"] if c["dir"] == "a")
        self.assertEqual(a["status"], "provisional")
        self.assertEqual([p for p in a["pending"] if "no repair priced" in p], ["codes with no repair priced: P0300"])
        # with no code anywhere, the same kind of link still covers the light
        sc = self.listed()
        sc["repairs"].append({"item": "Diagnose the light", "shop": [100, 150], "diy": [0, 0], "check_ids": ["mil_off"]})
        self.assertEqual(self.code_reasons(sc), [])

    def test_ambiguous_model_issue_tag_covers_none(self):
        # 7e: two issues share an area; a repair tagged with the area can't say which one it prices
        sc = variant(self.base, "Adm", price=1000)
        sc["model_issues"] = [{"area": "Transmission", "problem": "Slip", "this_car": "yes", "this_car_note": "Seller: slips 2-3"},
                              {"area": "Transmission", "problem": "Torque converter shudder", "this_car": "yes",
                               "this_car_note": "Report: shudder"}]
        sc["repairs"].append({"item": "Rebuild", "shop": [1500, 2500], "diy": [600, 900], "check_ids": [],
                              "model_issue": "Transmission"})
        a = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Adm")
        self.assertEqual(a["status"], "provisional")
        self.assertIn("Transmission: ambiguous model_issue tag: matches 2 issues; use the issue id", a["pending"])
        # derived ids are unique (transmission, transmission_2), so each issue can be named
        self.assertEqual(scorecard.issue_ids(sc["model_issues"]), ["transmission", "transmission_2"])
        sc["repairs"][-1]["model_issue"] = "transmission_2"
        a = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Adm")
        self.assertEqual([p for p in a["pending"] if "Transmission" in p], ["Transmission: admitted by seller, not priced"])
        # a shared repair item is ambiguous the same way
        sc["repairs"][-1].pop("model_issue")
        for mi in sc["model_issues"]:
            mi["repair"] = {"item": "Rebuild"}
        a = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Adm")
        self.assertIn("Transmission: ambiguous model_issue tag: matches 2 issues; use the issue id", a["pending"])

    def test_previsit_addresses_same_area_issues_separately(self):
        import previsit as pv
        sc = variant(self.base, "Adm")
        sc["model_issues"] = [{"area": "Transmission", "problem": "Slip"},
                              {"area": "Transmission", "problem": "Shudder",
                               "repair": {"item": "Torque converter", "shop": [800, 1200], "diy": [300, 500], "check_ids": []}}]
        self.assertEqual(list(pv.issue_map(sc)), ["transmission", "transmission_2"])
        pv.fact_issue(sc, "transmission_2", "yes", "report", "shudder at 40", price_repair=True)
        self.assertEqual(sc["model_issues"][1]["this_car"], "yes")
        self.assertNotEqual(sc["model_issues"][0].get("this_car"), "yes")
        self.assertEqual(sc["repairs"][-1]["model_issue"], "transmission_2")
        a = next(c for c in self.cmp(variant(self.base, "Checked"), sc)["cars"] if c["name"] == "2011 Toyota Adm")
        self.assertFalse([p for p in a["pending"] if "Transmission" in p])

    def test_fusion_example_code_lists_match_its_scan(self):
        fus = load(FUSION)
        C = scorecard.check_map(fus)
        d = scorecard.parse_scan(FUSION / "scans" / "scan_2026-12-01_1714.md")["dtcs"]
        self.assertEqual(C["stored_codes"]["codes"], d["stored"])
        self.assertEqual(C["stored_codes"]["pending_codes"], d["pending"])
        self.assertEqual(C["permanent_codes"]["codes"], d["permanent"])

    def test_code_token_formats(self):
        cases = [("p0171, p0174", "P0171, P0174", []), ("P0171/P0174", "P0171", ["P0174"]),
                 ("P0171P0420", "P0171", ["P0420"]), ("P0171,P0420", "P0171", ["P0420"])]
        for val, fixes, want in cases:
            sc = self.code_car(stored_codes=("fail", val), mil_off=("fail", "ON"))
            sc["repairs"].append({"item": "Vac leak", "fixes": fixes, "shop": [100, 200], "diy": [50, 60], "check_ids": []})
            self.assertEqual(compare.uncovered_codes(sc), (want, []), val)
        for val in ("P01710", "2 stored", "codes present"):  # no readable code: the light and the check need a link
            sc = self.code_car(stored_codes=("fail", val), mil_off=("fail", "ON"))
            sc["repairs"].append({"item": "Vac leak", "fixes": "P0171", "shop": [100, 200], "diy": [50, 60], "check_ids": []})
            self.assertEqual([c["id"] for c in compare.uncovered_codes(sc)[1]], ["mil_off", "stored_codes"], val)

    def test_null_priced_repair_says_not_priced_in_grade(self):
        sc = copy.deepcopy(self.base)
        br = next(c for c in sc["checks"] if c["id"] == "brakes")
        br["status"] = "fail"
        for shape in ({"shop": [None, None], "diy": [None, None]}, {}):
            sc["repairs"][0] = {"item": "Front pads and rotors", "fixes": "Worn front brakes", "check_ids": ["brakes"], **shape}
            g = scorecard.compute_grade(sc)
            self.assertEqual(g["repairs"]["shop"], [400, 600], shape)
            self.assertIn("Not priced in yet: brakes.", g["explanation"], shape)
            c = next(c for c in self.cmp(sc, variant(self.base, "Checked", price=9000))["cars"] if c["dir"] == "d0")
            self.assertIn("Brakes: no repair priced", c["pending"])

    def test_tie(self):
        a = variant(self.base, "Alpha", price=3400)
        b = variant(self.base, "Beta", price=3450)  # $50 apart
        v = self.cmp(a, b)["verdict"]
        self.assertEqual((v["kind"], v["pick"]), ("tie", None))
        self.assertTrue(v["line"].startswith("Too close to call"))

    def test_price_bases(self):
        asking = variant(self.base, "Asking", price=3600)            # 4,250–4,600, mid 4,425
        assumed = variant(self.base, "Assumed", assumed=3300)        # 3,950–4,300, mid 4,125
        r = self.cmp(asking, assumed)
        self.assertEqual([c["basis"] for c in r["cars"]], ["assumed", "asking"])
        self.assertEqual(r["cars"][0]["status"], "provisional")
        self.assertIn("no asking price (assumed $3,300)", r["cars"][0]["pending"])
        self.assertEqual(r["verdict"]["kind"], "cant_call")  # top $4,300 isn't under $4,250
        self.assertIn("no asking price", r["verdict"]["line"])
        self.assertTrue(any(n.startswith("Prices:") for n in r["notes"]))
        # an assumed price low enough to beat the checked car's low end even at its top wins, flagged
        r1 = self.cmp(asking, variant(self.base, "Assumed", assumed=2500))  # top $3,500 < $4,250
        self.assertEqual((r1["verdict"]["kind"], r1["verdict"]["pick"]), ("win", "2011 Toyota Assumed"))
        self.assertIn("no asking price (assumed $2,500)", r1["verdict"]["line"])
        # an offer on the asking car flips the order, and the grade is re-computed at the offer
        r2 = self.cmp(asking, assumed, offers={0: 2800})
        top = r2["cars"][0]
        self.assertEqual((top["name"], top["basis"], top["price"]), ("2011 Toyota Asking", "offered", 2800))
        self.assertEqual(r2["verdict"]["pick"], "2011 Toyota Asking")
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

    def test_diy_only_is_provisional_and_adds_up(self):
        diy = variant(self.base, "Diy", shop=[0, 0], diy=[300, 500])
        r = self.cmp(diy, variant(self.base, "Shop", price=5000))  # 5,650–6,000
        c = r["cars"][0]
        self.assertEqual(c["diy_only"], ["Synthetic repair"])
        self.assertEqual(c["status"], "provisional")
        self.assertIn("shop price unknown for synthetic repair", c["pending"])
        self.assertEqual(c["true_cost"], [3700, 3900])
        line = r["verdict"]["line"]
        self.assertEqual(r["verdict"]["kind"], "win")  # top $3,900 < $5,650
        self.assertIn("+ DIY-only $300–500, shop ?", line)
        self.assertEqual(sum_errors(line), [])
        self.assertTrue(any("DIY-only pricing" in n for n in r["notes"]))
        self.assertIn("+ DIY-only $300–500, shop ?", compare.text(r))

    def test_unpriced_unlinked_repair_is_provisional(self):
        """#43: a repair with no shop or DIY range and no linked check ("Other repair") makes the car provisional."""
        sc = variant(self.base, "Chain")
        sc["repairs"].append({"item": "Timing chain (seller mentioned rattle)", "diy": None, "shop": None, "check_ids": []})
        r = self.cmp(sc, load(FUSION))
        c = next(c for c in r["cars"] if c["name"] == "2011 Toyota Chain")
        self.assertEqual(c["status"], "provisional")
        self.assertIn("no price for timing chain (seller mentioned rattle)", c["pending"])
        self.assertNotEqual(r["verdict"]["pick"], "2011 Toyota Chain")  # $4,050–4,400 top isn't below the Fusion's low
        self.assertEqual(r["verdict"]["kind"], "cant_call")
        for shape in ({"shop": [0, 0], "diy": [0, 0]}, {"shop": [None, None]}, {}):
            sc["repairs"][-1] = {"item": "Timing chain", "check_ids": [], **shape}
            c = next(c for c in self.cmp(sc, load(FUSION))["cars"] if c["name"] == "2011 Toyota Chain")
            self.assertIn("no price for timing chain", c["pending"], shape)

    def test_all_in_lines_add_up(self):
        mixed = variant(self.base, "Mixed", price=2000)
        mixed["repairs"].append({"item": "Window regulator", "diy": [60, 90], "check_ids": ["electrics_ac"]})
        r = self.cmp(mixed, variant(self.base, "Checked", price=6000))
        line = r["verdict"]["line"]
        self.assertIn("+ DIY-only $60–90, shop ?", line)
        self.assertEqual(sum_errors(line), [])
        self.assertEqual(sum_errors(self.cmp(variant(self.base, "A"), variant(self.base, "B", price=6000))["verdict"]["line"]), [])

    def test_same_name_gets_a_label(self):
        a = copy.deepcopy(self.base)
        b = variant(self.base, price=2500)
        b["vehicle"]["mileage"] = 120000
        r = self.cmp(a, b)
        names = [c["name"] for c in r["cars"]]
        self.assertEqual(names, ["2011 Toyota Corolla (120,000 mi)", "2011 Toyota Corolla (148,000 mi)"])
        self.assertTrue(r["verdict"]["line"].startswith("2011 Toyota Corolla (120,000 mi) wins"))
        self.assertIn("less than the 2011 Toyota Corolla (148,000 mi)", r["verdict"]["line"])
        h = compare.html(r)
        self.assertEqual(h.count('class="card pick"'), 1)
        self.assertLess(h.index('class="card pick"'), h.index("148,000 mi)</h2>"))
        # same mileage → trim; same trim too → folder label
        b["vehicle"]["mileage"], b["vehicle"]["trim"] = 148000, "S"
        self.assertIn("2011 Toyota Corolla (S)", [c["name"] for c in self.cmp(a, b)["cars"]])
        b["vehicle"]["trim"] = "LE"
        self.assertEqual(sorted(c["name"] for c in self.cmp(a, b)["cars"]),
                         ["2011 Toyota Corolla (d0)", "2011 Toyota Corolla (d1)"])

    def test_offer_cli_and_unknown_offer(self):
        out = run_cli(["compare", str(FUSION), str(COROLLA), "--offer", f"{COROLLA}=4000", "--json"])
        d = json.loads(out)
        cor = next(c for c in d["cars"] if c["name"] == "2011 Toyota Corolla")
        self.assertEqual((cor["basis"], cor["price"]), ("offered", 4000))
        with self.assertRaises(SystemExit):
            run_cli(["compare", str(FUSION), str(COROLLA), "--offer", "nope=1"])


class TestReviewFixes(unittest.TestCase):
    def test_mixed_list_and_string_code_fields(self):
        # A hand edit can leave one field a list and the other a string: the string must not split into letters.
        c = {"codes": ["P0420"], "pending_codes": "P0171", "value": "", "detail": ""}
        self.assertEqual(compare.check_codes(c), ["P0420", "P0171"])
        c = {"codes": "P0420 P0430", "pending_codes": ["P0171"], "value": "", "detail": ""}
        self.assertEqual(compare.check_codes(c), ["P0420", "P0430", "P0171"])

    def test_offer_infinite_price_exits_cleanly(self):
        for bad in ("a=inf", "a=1e999", "a=-inf"):
            with self.assertRaises(SystemExit) as cm:
                compare.parse_offers([bad])
            self.assertIn("isn't a number", str(cm.exception.code))


MONEY = r"\$([\d,]+)(?:–([\d,]+))?"


def sum_errors(line):
    """Parse '<true> all-in (<basis> $P + shop repairs $a–b[ + DIY-only $c–d, shop ?])' and check it adds up."""
    import re
    m = re.search(MONEY + r" all-in \(\w+ " + MONEY + r" \+ shop repairs " + MONEY
                  + r"(?: \+ DIY-only " + MONEY + r", shop \?)?\)", line)
    if not m:
        return [f"no all-in breakdown in: {line}"]
    n = lambda x: int(x.replace(",", "")) if x else None
    g = [n(x) for x in m.groups()]
    rng = lambda lo, hi: [lo, hi if hi is not None else lo] if lo is not None else [0, 0]
    true, price, shop, diy = rng(g[0], g[1]), g[2], rng(g[4], g[5]), rng(g[6], g[7])
    want = [price + shop[0] + diy[0], price + shop[1] + diy[1]]
    return [] if true == want else [f"{true} != {price} + {shop} + {diy}"]


if __name__ == "__main__":
    unittest.main()
