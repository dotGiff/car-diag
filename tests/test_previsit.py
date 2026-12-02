"""Pre-visit seller message, history checklist and structured answers (tools/previsit.py). Issue #13.

Run: python -m unittest discover -s tests

Fixture: tests/fixtures/previsit/scorecard.json is what /car-intake produces for the synthetic example listing
examples/listings/2012-ford-fusion-se.md (model issues and market from the Fusion reference case; the repair
estimates on model_issues are synthetic). Claude reads the seller's text; the tool only takes typed facts.
"""
import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import clear_check  # noqa: E402
import previsit as pv  # noqa: E402
import scorecard as S  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "previsit" / "scorecard.json"
LISTING = ROOT / "examples" / "listings" / "2012-ford-fusion-se.md"
TOOL = ROOT / "tools" / "previsit.py"
TRANS = "6f35_transmission"


def raw():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def fresh():
    return pv.draft(raw())


def C(sc, cid):
    return S.check_map(sc)[cid]


def HC(sc, hid):
    return pv.hc_map(sc)[hid]["status"]


def apply(sc, *facts, origin="seller", quote=None):
    return pv.apply_facts(sc, list(facts), origin, quote)


class Draft(unittest.TestCase):
    def setUp(self):
        self.sc = fresh()
        self.msg = self.sc["seller_message"]["text"]

    def test_listing_exists(self):
        self.assertTrue(LISTING.exists())

    def test_message_asks_the_four_required_things(self):
        m = self.msg.lower()
        for s in ("codes cleared", "when?", "service records", "known problems", "title clean"):
            self.assertIn(s, m)

    def test_message_uses_model_problems_and_listing(self):
        self.assertIn("6F35 transmission", self.msg)
        self.assertIn("transmission fluid been changed", self.msg)  # model_issues[].seller_question
        self.assertIn("2012 Ford Fusion", self.msg)
        self.assertIn("don't start it before I get there", self.msg)
        sc = raw()
        sc["vehicle"]["vin"] = "3FAHP0HG5CR000000"
        self.assertIn('"new tires 2025"', pv.draft(sc)["seller_message"]["text"])

    def test_message_short_and_no_buyer_details(self):
        self.assertLessEqual(len(self.msg), pv.MAX_MESSAGE_CHARS)
        self.assertNotRegex(self.msg, r"@|\(\d{3}\)|\d{3}[-. ]\d{3}[-. ]\d{4}")

    def test_asks_for_vin_when_missing(self):
        self.assertIn("VIN", self.msg)
        sc = raw()
        sc["vehicle"]["vin"] = "3FAHP0HG5CR000000"
        self.assertNotIn("VIN", pv.draft(sc)["seller_message"]["text"])

    def test_long_message_drops_optional_questions_only(self):
        sc = raw()
        sc["model_issues"][0]["seller_question"] = "x" * 400
        msg = pv.draft(sc)["seller_message"]
        self.assertLessEqual(len(msg["text"]), pv.MAX_MESSAGE_CHARS)
        self.assertEqual(msg["questions"][:4], self.sc["seller_message"]["questions"][:4])

    def test_checklist(self):
        hc = pv.hc_map(self.sc)
        generic = ("title_brand", "title_in_name", "lien", "odometer", "total_loss_flood", "accidents", "recalls")
        for hid in generic:
            self.assertIn(hid, hc)
            self.assertTrue(hc[hid]["dealbreaker"])
            self.assertEqual(hc[hid]["status"], "pending")
        self.assertIn("model_" + TRANS, hc)
        self.assertNotIn("model_electric_power_steering", hc)  # check_by_vin: the recall check covers it
        self.assertIn("162,000 mi", hc["odometer"]["look_for"])
        for hid in ("title_brand", "odometer", "total_loss_flood", "accidents", "recalls"):
            self.assertTrue(hc[hid]["source"])
            self.assertTrue(all(s["url"].startswith("https://") for s in hc[hid]["source"]))
        self.assertIn("state's DMV", hc["lien"]["where"])
        urls = json.dumps(self.sc["history_checks"])
        self.assertNotIn("oregon", urls.lower())

    def test_redraft_keeps_recorded_status(self):
        apply(self.sc, ("title", "salvage"))
        pv.draft(self.sc)
        self.assertEqual(HC(self.sc, "title_brand"), "problem")


class ReviewRepros(unittest.TestCase):
    """Round-1 review repros, now mapped to flags by Claude (not parsed by the tool)."""

    def setUp(self):
        self.sc = fresh()

    def test_cost_for_the_trans_is_not_a_price(self):
        # "cost me $1800 for the trans": a repair cost, not a price. Claude maps it to records, never --price.
        apply(self.sc, ("records", "partial"), quote="cost me $1800 for the trans")
        self.assertEqual(self.sc["listing"]["asking_price"], 3200)
        self.assertEqual(S.compute_grade(self.sc)["letter"], "B-")
        sugg = [f for _, fl in pv.suggest(self.sc, "cost me $1800 for the trans") for f in fl]
        self.assertFalse(any(f.startswith("--price") for f in sugg))
        self.assertFalse(any(f.startswith("--issue") for f in sugg))  # work done, not a problem

    def test_mixed_reply_keeps_the_clear(self):
        # "title is clean, no accidents, codes cleared last week" → three facts.
        apply(self.sc, ("title", "clean"), ("accidents", "none"), ("cleared_days", 7),
              quote="title is clean, no accidents, codes cleared last week")
        c = C(self.sc, "codes_not_cleared")
        self.assertEqual(c["status"], "fail")
        self.assertIn("7 days ago", c["value"])
        g = S.compute_grade(self.sc)
        self.assertEqual(g["cant_judge"][0]["id"], "codes_not_cleared")  # #13: can't judge yet, not F
        self.assertTrue(g["provisional"])
        sugg = [f for _, fl in pv.suggest(self.sc, "title is clean, no accidents, codes cleared last week") for f in fl]
        self.assertIn("--cleared-days 7", sugg)

    def test_no_accidents_reported_does_not_touch_total_loss(self):
        apply(self.sc, ("accidents", "none"), origin="report", quote="no accidents reported")
        self.assertEqual(HC(self.sc, "accidents"), "ok")
        self.assertEqual(HC(self.sc, "total_loss_flood"), "pending")
        apply(self.sc, ("loss_record", "none"), origin="report", quote="no total loss, flood or theft records")
        self.assertEqual(HC(self.sc, "total_loss_flood"), "ok")

    def test_light_came_on_is_not_a_clear(self):
        apply(self.sc, ("mil", "on"), quote="check engine light came on yesterday")
        self.assertEqual(C(self.sc, "codes_not_cleared")["status"], "pending")
        self.assertEqual(C(self.sc, "mil_off")["status"], "fail")
        sugg = [f for _, fl in pv.suggest(self.sc, "check engine light came on yesterday") for f in fl]
        self.assertTrue(any(f.startswith("--mil on") for f in sugg))
        self.assertFalse(any(f.startswith("--cleared") for f in sugg))

    def test_hedged_accident_never_suggested_none(self):
        sugg = [f for _, fl in pv.suggest(self.sc, "no accidents but bumper replaced") for f in fl]
        self.assertFalse(any(f.startswith("--accidents none") for f in sugg))
        self.assertTrue(any(f.startswith("--accidents minor") for f in sugg))

    def test_slipping_transmission_is_not_a_halfshaft_seal(self):
        before = S.compute_grade(self.sc)
        e = apply(self.sc, ("issue", (TRANS, "yes"), "slips going into 3rd"))[0]
        self.assertIn("not priced yet", e["effect"])
        self.assertEqual(self.sc["repairs"], [])
        self.assertEqual(self.sc["model_issues"][0]["this_car"], "yes")
        self.assertEqual(S.compute_grade(self.sc)["ladder"], before["ladder"])


class ReviewRound2(unittest.TestCase):
    """PR #32 review: suggest negation and bare "light", listing-less scorecards."""

    def setUp(self):
        self.sc = fresh()

    def sugg(self, text):
        return [f for _, fl in pv.suggest(self.sc, text) for f in fl]

    def test_negated_flood_is_not_a_title_brand(self):
        sugg = self.sugg("Title is clean, never been in a flood")
        self.assertIn("--title clean", sugg)
        self.assertFalse(any(f.startswith("--title flood") for f in sugg))

    def test_bare_light_came_on_suggests_mil_on(self):
        sugg = self.sugg("light came on last week")
        self.assertTrue(any(f.startswith("--mil on") for f in sugg))
        self.assertFalse(any(f.startswith("--cleared") for f in sugg))
        self.assertIn("--mil off", self.sugg("no warning lights on"))

    def test_scorecard_without_listing(self):
        for fact in (("title", "salvage"), ("title", "lien"), ("price", 2700)):
            sc = fresh()
            del sc["listing"]
            apply(sc, fact, quote="x")
            self.assertIn("listing", sc)


class Facts(unittest.TestCase):
    def setUp(self):
        self.sc = fresh()
        self.before = S.compute_grade(self.sc)

    def test_fixture_grade_before(self):
        self.assertEqual((self.before["letter"], self.before["price"]), ("B-", 3200))

    def test_cleared_yesterday_is_cant_judge_yet(self):
        # Owner decision (#13): an admitted recent clear is "can't judge yet", a red flag that weighs heavily,
        # not a dealbreaker F, until a key-on scan settles it.
        apply(self.sc, ("cleared_days", 1), quote="cleared them yesterday")
        c = C(self.sc, "codes_not_cleared")
        self.assertEqual(c["status"], "fail")
        self.assertIn("cleared recently", c["detail"])  # clear_check's buyer wording
        self.assertIn(f"{clear_check.WARN_MI}+ mi", c["detail"])
        g = S.compute_grade(self.sc)
        self.assertNotEqual(g["letter"], "F")
        self.assertEqual(g["dealbreakers"], [])
        self.assertTrue(g["provisional"])
        self.assertEqual(g["label"], S.CANT_JUDGE_LABEL)
        self.assertEqual(g["red_flags"][0], "codes_not_cleared")
        self.assertTrue(g["headline"].startswith("Can't judge yet"))

    def test_cleared_uses_clear_check_thresholds(self):
        with mock.patch.multiple(clear_check, FAIL_MI=10, FAIL_WARMUPS=0, WARN_MI=1000, WARN_WARMUPS=0):
            apply(self.sc, ("cleared_days", 1))
        self.assertEqual(C(self.sc, "codes_not_cleared")["status"], "warn")
        sc = fresh()
        with mock.patch.multiple(clear_check, FAIL_MI=10, FAIL_WARMUPS=0, WARN_MI=20, WARN_WARMUPS=0):
            apply(sc, ("cleared_days", 1))
        self.assertEqual(C(sc, "codes_not_cleared")["status"], "pending")

    def test_warn_level_days_advice_counts_to_warn_thresholds(self):
        apply(self.sc, ("cleared_days", 21))  # ~650 mi, 21 warm-ups: past FAIL, under WARN_WARMUPS (40)
        c = C(self.sc, "codes_not_cleared")
        self.assertEqual(c["status"], "warn")
        self.assertIn("about 19 more days", c["detail"])
        self.assertNotIn(" 0 more day", c["detail"])
        for days in range(0, 45):
            sc = fresh()
            apply(sc, ("cleared_days", days))
            self.assertNotIn(" 0 more day", C(sc, "codes_not_cleared")["detail"] or "")

    def test_cleared_long_ago_stays_pending(self):
        apply(self.sc, ("cleared_days", 90))
        c = C(self.sc, "codes_not_cleared")
        self.assertEqual(c["status"], "pending")
        self.assertIn("90 days ago", c["value"])

    def test_salvage_title(self):
        apply(self.sc, ("title", "salvage"))
        self.assertEqual(C(self.sc, "title_clean")["status"], "fail")
        self.assertEqual(self.sc["listing"]["title_status"], "salvage")
        self.assertEqual(HC(self.sc, "title_brand"), "problem")
        self.assertEqual(HC(self.sc, "total_loss_flood"), "pending")
        self.assertEqual(S.compute_grade(self.sc)["letter"], "F")

    def test_flood_title_marks_flood_record(self):
        apply(self.sc, ("title", "flood"))
        self.assertEqual(HC(self.sc, "total_loss_flood"), "problem")

    def test_lien_and_name(self):
        apply(self.sc, ("title", "lien"))
        self.assertEqual(C(self.sc, "title_clean")["status"], "warn")
        sc = fresh()
        apply(sc, ("title", "not-in-name"))
        self.assertEqual(C(sc, "title_clean")["value"], "not in seller's name")

    def test_probe_repros_price_nothing_without_flag(self):
        # Round-2 probes: none of these may add a repair unless Claude passes --price-repair.
        probes = [((TRANS, "yes"), "fluid was changed"), ((TRANS, "yes"), "no leaks"),
                  (("water_pump", "yes"), "water pump was replaced"), ((TRANS, "yes"), "slips going into 3rd")]
        for iid_val, symptom in probes:
            sc = fresh()
            e = apply(sc, ("issue", iid_val, symptom))[0]
            self.assertEqual(sc["repairs"], [], symptom)
            self.assertIn("not priced yet", e["effect"])
            self.assertEqual(e["symptom"], symptom)  # recorded, never matched
            self.assertEqual(S.compute_grade(sc)["ladder"], self.before["ladder"])

    def test_price_repair_adds_repair(self):
        e = apply(self.sc, ("issue", (TRANS, "yes"), "red drip under the driver-side axle", True))[0]
        self.assertIn("repair added", e["effect"])
        self.assertTrue(e["price_repair"])
        self.assertEqual(self.sc["repairs"][-1]["source"], "seller answer")
        g = S.compute_grade(self.sc)
        lad0 = {r["grade"]: r["max"] for r in self.before["ladder"]}
        lad1 = {r["grade"]: r["max"] for r in g["ladder"]}
        self.assertLess(lad1["B-"], lad0["B-"])
        self.assertEqual(g["letter"], "C-")
        apply(self.sc, ("issue", (TRANS, "yes"), "leaks a bit", True))
        self.assertEqual(len(self.sc["repairs"]), 1)

    def test_price_repair_needs_yes_and_an_estimate(self):
        with self.assertRaises(SystemExit):
            apply(self.sc, ("issue", (TRANS, "no"), None, True))
        with self.assertRaises(SystemExit):
            apply(self.sc, ("issue", ("timing_chain_and_phasers", "yes"), "rattle", True))  # no repair estimate

    def test_draft_shows_repair_item_and_fixes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pv.print_draft(self.sc)
        self.assertIn('6f35_transmission: repair "6F35 left halfshaft seal + fluid" fixes "Transmission fluid leak"',
                      out.getvalue())

    def test_unknown_issue_id(self):
        with self.assertRaises(SystemExit):
            apply(self.sc, ("issue", ("nope", "yes")))

    def test_price(self):
        apply(self.sc, ("price", 2700), quote="I'd take $2,700 cash")
        self.assertEqual(self.sc["listing"]["asking_price"], 2700)
        self.assertEqual(S.compute_grade(self.sc)["letter"], "A")

    def test_price_only_from_seller_and_above_zero(self):
        with self.assertRaises(SystemExit):
            apply(self.sc, ("price", 2700), origin="report")
        with self.assertRaises(SystemExit):
            apply(self.sc, ("price", 0))
        self.assertEqual(self.sc["listing"]["asking_price"], 3200)

    def test_unchanged_effect_line(self):
        apply(self.sc, ("title", "salvage"))
        e = apply(self.sc, ("title", "missing"))[0]
        self.assertEqual(e["effect"], "title_clean already fail, unchanged")
        e = apply(self.sc, ("title", "lien"))[0]
        self.assertEqual(e["effect"], "title_clean already fail, unchanged")
        apply(self.sc, ("accidents", "major"))
        e = apply(self.sc, ("accidents", "minor"))[0]
        self.assertEqual(e["effect"], "body_accident already fail, unchanged")

    def test_accidents(self):
        apply(self.sc, ("accidents", "minor"))
        self.assertEqual(C(self.sc, "body_accident")["status"], "warn")
        apply(self.sc, ("accidents", "major"))
        self.assertEqual(C(self.sc, "body_accident")["status"], "fail")

    def test_tmu(self):
        apply(self.sc, ("odometer_ok", "tmu"))
        self.assertEqual(C(self.sc, "mileage_consistent")["status"], "fail")
        self.assertEqual(S.compute_grade(self.sc)["letter"], "F")

    def test_no_records(self):
        apply(self.sc, ("records", "no"))
        self.assertEqual(HC(self.sc, "model_" + TRANS), "problem")

    def test_answers_logged(self):
        apply(self.sc, ("accidents", "none"), quote="No accidents")
        a = self.sc["seller_answers"][-1]
        self.assertEqual((a["fact"], a["value"], a["from"], a["quote"]), ("accidents", "none", "seller", "No accidents"))


class SellerCantImprove(unittest.TestCase):
    def test_good_seller_facts_never_lift_a_check(self):
        sc = fresh()
        apply(sc, ("title", "lien"), ("accidents", "major"), ("odometer_ok", "tmu"), ("mil", "on"), ("cleared_days", 1))
        snap = {c["id"]: c["status"] for c in sc["checks"]}
        apply(sc, ("title", "clean"), ("accidents", "none"), ("odometer_ok", "yes"), ("mil", "off"),
              ("cleared", "never"), ("cleared_days", 400), ("records", "yes"), ("loss_record", "none"))
        self.assertEqual({c["id"]: c["status"] for c in sc["checks"]}, snap)
        self.assertTrue(all(h["status"] != "ok" for h in sc["history_checks"]))

    def test_seller_clean_title_only_fills_a_pending_title(self):
        sc = raw()
        S.check_map(sc)["title_clean"].update(status="pending", value=None, detail=None)
        sc = pv.draft(sc)
        apply(sc, ("title", "clean"))
        self.assertEqual(C(sc, "title_clean")["status"], "pass")
        self.assertEqual(HC(sc, "title_brand"), "pending")

    def test_seller_cant_turn_fail_into_warn(self):
        sc = fresh()
        apply(sc, ("title", "salvage"))
        apply(sc, ("title", "lien"))
        self.assertEqual(C(sc, "title_clean")["status"], "fail")


class ReportOnlyOk(unittest.TestCase):
    def test_only_report_ticks_history_checks(self):
        facts = [("title", "clean"), ("accidents", "none"), ("odometer_ok", "yes"), ("loss_record", "none")]
        sc = fresh()
        apply(sc, *facts, origin="seller")
        for hid in ("title_brand", "accidents", "odometer", "total_loss_flood"):
            self.assertEqual(HC(sc, hid), "pending", hid)
        apply(sc, *facts, origin="report", quote="NMVTIS report")
        for hid in ("title_brand", "accidents", "odometer", "total_loss_flood"):
            self.assertEqual(HC(sc, hid), "ok", hid)
        self.assertEqual(C(sc, "mileage_consistent")["status"], "pass")


class ReportCantClearProblem(unittest.TestCase):
    """A report moves a history check pending → ok only; never problem → ok."""

    def check(self, bad_fact, report_fact, hid, cid, cstatus):
        sc = fresh()
        apply(sc, bad_fact)
        e = apply(sc, report_fact, origin="report", quote="clean report")[0]
        self.assertEqual(HC(sc, hid), "problem")
        self.assertEqual(C(sc, cid)["status"], cstatus)
        self.assertIn("unchanged", e["effect"])
        if C(sc, cid).get("dealbreaker"):
            self.assertEqual(S.compute_grade(sc)["letter"], "F")

    def test_salvage_then_clean(self):
        self.check(("title", "salvage"), ("title", "clean"), "title_brand", "title_clean", "fail")

    def test_major_then_none(self):
        self.check(("accidents", "major"), ("accidents", "none"), "accidents", "body_accident", "fail")

    def test_flood_then_loss_none(self):
        self.check(("title", "flood"), ("loss_record", "none"), "total_loss_flood", "title_clean", "fail")

    def test_tmu_then_yes(self):
        self.check(("odometer_ok", "tmu"), ("odometer_ok", "yes"), "odometer", "mileage_consistent", "fail")


class Suggest(unittest.TestCase):
    def test_suggest_never_writes(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "scorecard.json"
            shutil.copy(FIXTURE, f)
            before = f.read_bytes()
            out = subprocess.run([sys.executable, str(TOOL), "suggest", td,
                                  "Title is salvage, codes cleared yesterday, I'd take $2,500, trans slips"],
                                 capture_output=True, text=True, env=dict(os.environ, CAR_DIAG_VOICE="0"), check=True).stdout
            self.assertEqual(f.read_bytes(), before)
            self.assertIn("SUGGESTIONS ONLY", out)
            self.assertIn("--cleared-days 1", out)
            self.assertIn("--price 2500", out)
            self.assertIn("--issue 6f35_transmission yes", out)
        sc = fresh()
        snap = copy.deepcopy(sc)
        pv.suggest(sc, "salvage title, airbags went off, no records")
        self.assertEqual(sc, snap)


class Cli(unittest.TestCase):
    def test_draft_then_answer(self):
        with tempfile.TemporaryDirectory() as td:
            shutil.copy(FIXTURE, Path(td) / "scorecard.json")
            env = dict(os.environ, CAR_DIAG_VOICE="0")
            run = lambda *a: subprocess.run([sys.executable, str(TOOL), *a], capture_output=True, text=True,
                                            env=env, check=True).stdout
            out = run("draft", td)
            self.assertIn("SELLER MESSAGE", out)
            self.assertIn("--price-repair only when", out)
            out = run("answer", td, "--from", "seller", "--quote", "cleared it yesterday, title's clean",
                      "--cleared-days", "1", "--title", "clean")
            self.assertIn("Grade before: B−", out)
            self.assertIn("PROVISIONAL", out)
            self.assertIn(S.CANT_JUDGE_LABEL, out)
            sc = json.loads((Path(td) / "scorecard.json").read_text())
            self.assertEqual([a["fact"] for a in sc["seller_answers"]], ["title", "cleared_days"])
            self.assertEqual(sc["grade"]["cant_judge"][0]["id"], "codes_not_cleared")
            self.assertNotEqual(sc["grade"]["letter"], "F")
            r = subprocess.run([sys.executable, str(TOOL), "answer", td, "--from", "seller"],
                               capture_output=True, text=True, env=env)
            self.assertNotEqual(r.returncode, 0)  # no fact flag → refuses
            before = (Path(td) / "scorecard.json").read_bytes()
            for args in (["--from", "report", "--price", "2500"], ["--from", "seller", "--price", "0"],
                         ["--from", "seller", "--price-repair"]):
                r = subprocess.run([sys.executable, str(TOOL), "answer", td, *args], capture_output=True, text=True, env=env)
                self.assertNotEqual(r.returncode, 0, args)
            self.assertEqual((Path(td) / "scorecard.json").read_bytes(), before)



class AdmittedClear(unittest.TestCase):
    """Owner decision on #13: a seller's (or report's) admitted recent clear → "can't judge yet": provisional, a red
    flag listed first, weighs heavily on price; never a final F, never better than no admission; a key-on scan
    settles it."""

    def setUp(self):
        self.sc = fresh()
        self.before = S.compute_grade(self.sc)
        apply(self.sc, ("cleared_days", 1), quote="cleared them yesterday")
        self.g = S.compute_grade(self.sc)

    def test_weighs_heavily_on_every_rung(self):
        res = self.g["risk_reserve"]
        gmid = sum(self.sc["market"]["tiers"]["good"]) / 2
        self.assertEqual(res, S.round50(S.CLEARED_RESERVE_SHARE * gmid))
        self.assertGreater(res, 0)
        for b, a in zip(self.before["ladder"], self.g["ladder"]):
            if b["max"] is not None:
                self.assertLessEqual(a["max"], max(0, b["max"] - res + 50), b["grade"])  # 50: rounding
                self.assertLess(a["max"], b["max"], b["grade"])

    def test_never_better_than_without_it(self):
        order = ["A", "B+", "B", "B-", "C", "C-", "D", "F"]
        self.assertGreaterEqual(order.index(self.g["letter"]), order.index(self.before["letter"]))
        for price in (500, 1500, 2500, 3200, 5000):
            for sc in (self.sc,):
                sc["listing"]["asking_price"] = price
                other = copy.deepcopy(sc)
                S.check_map(other)["codes_not_cleared"].update(status="pending", set_by="obd")
                self.assertGreaterEqual(order.index(S.compute_grade(sc)["letter"]),
                                        order.index(S.compute_grade(other)["letter"]), price)

    def test_red_flag_first_on_sheet_and_status(self):
        apply(self.sc, ("accidents", "major"), ("mil", "on"))
        g = S.compute_grade(self.sc)
        self.assertEqual(g["red_flags"][0], "codes_not_cleared")
        s = S.sheet_data(self.sc, g)
        self.assertEqual(s["flags"][0]["id"], "codes_not_cleared")
        self.assertTrue(s["flags"][0]["cant_judge"])
        txt = S.sheet_text(s)
        self.assertIn("RED FLAG: codes cleared recently", txt)
        self.assertIn("1. Codes recently cleared", txt)
        self.assertIn(S.CANT_JUDGE_COST, txt)
        html = S.sheet_html(s, "t")
        self.assertIn("RED FLAG: codes cleared recently", html)
        self.assertLess(html.index("Codes recently cleared"), html.index("Check engine light on"))

    def test_real_dealbreaker_still_f(self):
        apply(self.sc, ("title", "salvage"))
        g = S.compute_grade(self.sc)
        self.assertEqual(g["letter"], "F")
        self.assertEqual(g["dealbreakers"], ["title_clean"])

    def test_condition_only_grade_is_serious_and_provisional(self):
        self.sc["market"] = {}
        g = S.compute_grade(self.sc)
        self.assertEqual((g["letter"], g["provisional"]), ("D", True))
        self.assertEqual(g["label"], S.CANT_JUDGE_LABEL)

    def test_key_on_scan_settles_it(self):
        # fill-obd writes clear_check's verdict and stamps the check `obd`: then it's a normal check again.
        ch = C(self.sc, "codes_not_cleared")
        S.setc(ch, "fail", "12 mi · 1 warm-up", "cleared recently")  # the scan confirms the clear
        g = S.compute_grade(self.sc)
        self.assertEqual(g["cant_judge"], [])
        self.assertEqual(g["letter"], "F")  # a scan-proven recent clear stays a dealbreaker
        sc = fresh()
        apply(sc, ("cleared_days", 1))
        S.setc(C(sc, "codes_not_cleared"), "pass", "4,000 mi · 60 warm-ups", "not cleared recently")
        g = S.compute_grade(sc)
        self.assertEqual((g["cant_judge"], g["risk_reserve"]), ([], 0))

    def test_real_key_on_scan_settles_it(self):
        # The Fusion example scan through apply_scan (what fill-obd does): its clear_check verdict re-stamps the
        # check `obd`, so "can't judge yet" ends either way.
        scan_p = ROOT / "examples" / "2012-ford-fusion" / "scans" / "scan_2026-12-01_1714.md"
        scan = S.parse_scan(scan_p)
        scan["record"] = S.load_scan(scan_p)
        S.apply_scan(self.sc, scan, 2)
        ch = C(self.sc, "codes_not_cleared")
        self.assertEqual(ch["set_by"], "obd")
        self.assertEqual(S.compute_grade(self.sc)["cant_judge"], [])

    def test_scan_that_cant_tell_leaves_it_open(self):
        scan_p = ROOT / "examples" / "2012-ford-fusion" / "scans" / "scan_2026-12-01_1714.md"
        scan = S.parse_scan(scan_p)
        scan["record"] = S.load_scan(scan_p)
        pending = {"status": "pending", "miles": None, "warmups": None, "cleared_since_prev": False,
                   "value": None, "text": {"buyer": ""}, "engine_hours": None, "verdict": "unknown"}
        with mock.patch.object(S.clear_check, "verdict", return_value=pending):
            S.apply_scan(self.sc, scan, 2)
        self.assertEqual(C(self.sc, "codes_not_cleared")["set_by"], "previsit")
        self.assertTrue(S.compute_grade(self.sc)["cant_judge"])

    def test_still_before_the_drive(self):
        # finding 3: the admitted clear is no OBD result; the "if the drive is clean" caveat stays
        self.assertTrue(self.before["pre_drive"])
        self.assertTrue(self.g["pre_drive"])
        self.assertIn("Before the drive", self.g["explanation"])
        self.assertIn("Before the drive", S.sheet_text(S.sheet_data(self.sc, self.g)) + " ".join(
            S.sheet_html(S.sheet_data(self.sc, self.g), "t").split()))

    def test_any_previsit_obd_answer_is_still_before_the_drive(self):
        # round 4: a warn-level admitted clear (20 days) or the seller's "light is on" is no OBD result either
        for facts in ((("cleared_days", 20),), (("mil", "on"),), (("cleared_days", 20), ("mil", "on"))):
            sc = fresh()
            apply(sc, *facts, quote="x")
            self.assertTrue(any(c.get("set_by") == "previsit" and c.get("source") == "obd" for c in sc["checks"]), facts)
            g = S.compute_grade(sc)
            self.assertTrue(g["pre_drive"], facts)
            self.assertIn("Before the drive", g["explanation"], facts)
        sc = fresh()  # a real OBD result still ends "before the drive"
        apply(sc, ("cleared_days", 20), quote="x")
        S.check_map(sc)["misfires"].update(status="pass", set_by="obd")
        self.assertFalse(S.compute_grade(sc)["pre_drive"])

    def test_no_pass_label_as_a_problem(self):
        # finding 4: never "Problems found: codes not recently cleared" (the passing label)
        self.assertNotIn("codes not recently cleared", self.g["explanation"].lower())
        self.assertNotIn("Problems found", self.g["explanation"])
        apply(self.sc, ("mil", "on"))
        g = S.compute_grade(self.sc)
        self.assertIn("Problems found: check engine light on.", g["explanation"])

    def test_provisional_wording_without_pending(self):
        # round 3: only the admitted clear is provisional → no "Provisional until these are checked: ." and the
        # report's pending lead says provisional, not "the grade stands"
        for c in self.sc["checks"]:
            if c["status"] == "pending":
                c["status"] = "pass"
        g = S.compute_grade(self.sc)
        self.assertEqual((g["pending_high"], g["provisional"]), ([], True))
        self.assertNotIn("Provisional until these are checked: .", g["explanation"])
        self.assertNotIn("checked: .", g["explanation"])
        self.assertIn("Can't judge yet", g["explanation"])
        tpl = S.TEMPLATE.read_text(encoding="utf-8")
        lead = tpl[tpl.index('$("pendLead").textContent'):]
        lead = lead[:lead.index(";\n")]
        self.assertIn("nonEmpty(G.cant_judge) ? ", lead)
        self.assertLess(lead.index("nonEmpty(G.cant_judge)"), lead.index("so the grade stands"))

    def test_seller_cant_lift_it(self):
        apply(self.sc, ("cleared", "never"), ("cleared_days", 400))
        self.assertTrue(S.compute_grade(self.sc)["cant_judge"])

    def test_compare_calls_it_provisional(self):
        import compare
        good = copy.deepcopy(self.sc)
        S.check_map(good)["codes_not_cleared"].update(status="pending", set_by="obd")
        row = compare.car("x", self.sc)
        self.assertEqual(row["status"], "provisional")
        self.assertTrue(any("can't judge until the key-on scan" in w for w in row["pending"]))
        self.assertFalse(any(w.startswith("Codes not recently cleared") for w in row["pending"]))
        base = compare.car("y", good)
        self.assertEqual(row["true_cost"][1] - base["true_cost"][1], self.g["risk_reserve"])
        self.assertIn("Codes recently cleared", row["flags"][0])

    def test_handoff_lists_it_first(self):
        import handoff
        apply(self.sc, ("mil", "on"))
        flags = handoff.red_flags(self.sc, S.compute_grade(self.sc))
        self.assertIn("can't judge yet", flags[0]["title"])
        self.assertIn("rescan", flags[0]["look"])


if __name__ == "__main__":
    unittest.main()
