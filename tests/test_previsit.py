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
        self.assertEqual(S.compute_grade(self.sc)["letter"], "F")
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

    def test_cleared_yesterday_is_a_dealbreaker(self):
        apply(self.sc, ("cleared_days", 1), quote="cleared them yesterday")
        c = C(self.sc, "codes_not_cleared")
        self.assertEqual(c["status"], "fail")
        self.assertIn("cleared recently", c["detail"])  # clear_check's buyer wording
        self.assertIn(f"{clear_check.WARN_MI}+ mi", c["detail"])
        self.assertEqual(S.compute_grade(self.sc)["letter"], "F")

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
            self.assertIn("Grade now:    F", out)
            sc = json.loads((Path(td) / "scorecard.json").read_text())
            self.assertEqual([a["fact"] for a in sc["seller_answers"]], ["title", "cleared_days"])
            self.assertEqual(sc["grade"]["letter"], "F")
            r = subprocess.run([sys.executable, str(TOOL), "answer", td, "--from", "seller"],
                               capture_output=True, text=True, env=env)
            self.assertNotEqual(r.returncode, 0)  # no fact flag → refuses
            before = (Path(td) / "scorecard.json").read_bytes()
            for args in (["--from", "report", "--price", "2500"], ["--from", "seller", "--price", "0"],
                         ["--from", "seller", "--price-repair"]):
                r = subprocess.run([sys.executable, str(TOOL), "answer", td, *args], capture_output=True, text=True, env=env)
                self.assertNotEqual(r.returncode, 0, args)
            self.assertEqual((Path(td) / "scorecard.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
