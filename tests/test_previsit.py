"""Pre-visit seller message, history checklist and pasted answers (tools/previsit.py). Issue #13.

Run: python -m unittest discover -s tests

Fixture: tests/fixtures/previsit/scorecard.json is what /car-intake produces for the synthetic example listing
examples/listings/2012-ford-fusion-se.md (model issues and market from the Fusion reference case; the repair
estimates on model_issues are synthetic).
"""
import contextlib
import copy
import io
import json
import os
import re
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


def fresh():
    return pv.draft(json.loads(FIXTURE.read_text(encoding="utf-8")))


def answer(sc, text, **kw):
    return pv.apply_answer(sc, text, **kw)


def C(sc, cid):
    return S.check_map(sc)[cid]


class Draft(unittest.TestCase):
    def setUp(self):
        self.sc = fresh()
        self.msg = self.sc["seller_message"]["text"]

    def test_listing_exists(self):
        self.assertTrue(LISTING.exists())

    def test_message_asks_the_four_required_things(self):
        m = self.msg.lower()
        self.assertIn("codes cleared", m)
        self.assertIn("when?", m)
        self.assertIn("service records", m)
        self.assertIn("known problems", m)
        self.assertIn("title clean", m)

    def test_message_uses_model_problems_and_listing(self):
        self.assertIn("6F35 transmission", self.msg)            # top model issue named in the records question
        self.assertIn("transmission fluid been changed", self.msg)  # model_issues[].seller_question
        self.assertIn("2012 Ford Fusion", self.msg)
        sc = json.loads(FIXTURE.read_text())
        sc["vehicle"]["vin"] = "3FAHP0HG5CR000000"  # VIN known: room for a listing claim about work done
        self.assertIn('"new tires 2025"', pv.draft(sc)["seller_message"]["text"])
        self.assertIn("don't start it before I get there", self.msg)

    def test_message_short_and_no_buyer_details(self):
        self.assertLessEqual(len(self.msg), pv.MAX_MESSAGE_CHARS)
        self.assertNotRegex(self.msg, r"@|\(\d{3}\)|\d{3}[-. ]\d{3}[-. ]\d{4}")
        self.assertNotIn("My name", self.msg)

    def test_asks_for_vin_when_missing(self):
        self.assertIn("VIN", self.msg)  # the fixture listing has no VIN
        sc = json.loads(FIXTURE.read_text())
        sc["vehicle"]["vin"] = "3FAHP0HG5CR000000"
        self.assertNotIn("VIN", pv.draft(sc)["seller_message"]["text"])

    def test_long_message_drops_optional_questions_only(self):
        sc = json.loads(FIXTURE.read_text())
        sc["model_issues"][0]["seller_question"] = "x" * 400
        msg = pv.draft(sc)["seller_message"]
        self.assertLessEqual(len(msg["text"]), pv.MAX_MESSAGE_CHARS)
        self.assertEqual(msg["questions"][:4], self.sc["seller_message"]["questions"][:4])  # required ones kept
        self.assertNotIn("x" * 400, msg["text"])

    def test_checklist_generic_and_model_specific(self):
        hc = {h["id"]: h for h in self.sc["history_checks"]}
        for hid in ("title_brand", "title_in_name", "lien", "odometer", "total_loss_flood", "accidents", "recalls"):
            self.assertIn(hid, hc)
        self.assertIn("model_6f35_transmission", hc)
        self.assertIn("model_water_pump", hc)
        self.assertNotIn("model_electric_power_steering", hc)  # check_by_vin: covered by the recall check
        self.assertIn("162,000 mi", hc["odometer"]["look_for"])
        for h in hc.values():
            self.assertTrue(h["dealbreaker"])
            self.assertEqual(h["status"], "pending")
        for hid in ("title_brand", "title_in_name", "lien", "odometer", "total_loss_flood", "accidents", "recalls"):
            self.assertTrue(all(s["url"].startswith("https://") for s in hc[hid]["source"]))
        self.assertTrue(hc["title_brand"]["dealbreaker"].startswith("Any brand"))

    def test_redraft_keeps_recorded_status(self):
        answer(self.sc, "Title is salvage")
        pv.draft(self.sc)
        self.assertEqual(pv.hc_map(self.sc)["title_brand"]["status"], "problem")


class Answers(unittest.TestCase):
    def setUp(self):
        self.sc = fresh()
        self.before = S.compute_grade(self.sc)

    def test_fixture_grade_before(self):
        self.assertEqual(self.before["letter"], "B-")
        self.assertEqual(self.before["price"], 3200)

    def test_codes_cleared_yesterday_is_a_dealbreaker(self):
        e = answer(self.sc, "Codes were cleared yesterday, it was just an O2 sensor")
        self.assertEqual(e["topic"], "codes_cleared")
        c = C(self.sc, "codes_not_cleared")
        self.assertEqual(c["status"], "fail")
        self.assertIn("1 day ago", c["value"])
        self.assertIn("cleared recently", c["detail"])            # clear_check's buyer wording
        self.assertIn(f"{clear_check.FAIL_MI}+ mi", c["detail"])
        g = S.compute_grade(self.sc)
        self.assertEqual(g["letter"], "F")
        self.assertIn("codes_not_cleared", g["dealbreakers"])

    def test_codes_cleared_uses_clear_check_thresholds(self):
        with mock.patch.object(clear_check, "FAIL_MI", 10), mock.patch.object(clear_check, "FAIL_WARMUPS", 0), \
                mock.patch.object(clear_check, "WARN_MI", 20), mock.patch.object(clear_check, "WARN_WARMUPS", 0):
            answer(self.sc, "cleared the codes yesterday")
        self.assertEqual(C(self.sc, "codes_not_cleared")["status"], "pending")  # ~31 mi is past both patched limits
        sc = fresh()
        with mock.patch.object(clear_check, "FAIL_MI", 10), mock.patch.object(clear_check, "FAIL_WARMUPS", 0), \
                mock.patch.object(clear_check, "WARN_MI", 1000), mock.patch.object(clear_check, "WARN_WARMUPS", 0):
            answer(sc, "cleared the codes yesterday")
        self.assertEqual(C(sc, "codes_not_cleared")["status"], "warn")

    def test_codes_cleared_weeks_ago_by_warmups(self):
        answer(self.sc, "I cleared the check engine light 3 weeks ago")  # 21 warm-ups, ~650 mi → past FAIL, past WARN mi
        c = C(self.sc, "codes_not_cleared")
        self.assertEqual(c["status"], "warn")                     # 21 < WARN_WARMUPS (40)

    def test_codes_cleared_long_ago_stays_pending(self):
        answer(self.sc, "Codes cleared about 3 months ago")
        c = C(self.sc, "codes_not_cleared")
        self.assertEqual(c["status"], "pending")
        self.assertIn("90 days ago", c["value"])
        self.assertEqual(S.compute_grade(self.sc)["letter"], "B-")

    def test_codes_never_cleared_records_only(self):
        e = answer(self.sc, "Never cleared any codes")
        self.assertEqual(C(self.sc, "codes_not_cleared")["status"], "pending")
        self.assertIn("key-on scan", e["effect"])

    def test_codes_miles_ago(self):
        answer(self.sc, "battery was disconnected 50 miles ago")
        self.assertEqual(C(self.sc, "codes_not_cleared")["status"], "fail")

    def test_salvage_title(self):
        e = answer(self.sc, "Title is salvage, it was in a flood")
        self.assertEqual(e["topic"], "title")
        self.assertEqual(C(self.sc, "title_clean")["status"], "fail")
        self.assertEqual(self.sc["listing"]["title_status"], "salvage")
        self.assertEqual(pv.hc_map(self.sc)["title_brand"]["status"], "problem")
        self.assertEqual(S.compute_grade(self.sc)["letter"], "F")

    def test_rebuilt_title_but_not_rebuilt_transmission(self):
        answer(self.sc, "It has a rebuilt title")
        self.assertEqual(self.sc["listing"]["title_status"], "rebuilt")
        sc = fresh()
        e = answer(sc, "Transmission was rebuilt at 150k")
        self.assertNotEqual(e["topic"], "title")
        self.assertEqual(C(sc, "title_clean")["status"], "pass")
        self.assertEqual(sc["model_issues"][0]["this_car"], "fixed")

    def test_lien_and_name(self):
        answer(self.sc, "I still owe about $1,000 on it, the bank has the title")
        self.assertEqual(C(self.sc, "title_clean")["status"], "warn")
        self.assertEqual(self.sc["listing"]["title_status"], "lien")
        sc = fresh()
        answer(sc, "The title is in my uncle's name")
        self.assertEqual(C(sc, "title_clean")["value"], "not in seller's name")

    def test_no_title(self):
        answer(self.sc, "I lost the title but have a bill of sale")
        self.assertEqual(C(self.sc, "title_clean")["status"], "fail")

    def test_seller_clean_does_not_tick_history(self):
        answer(self.sc, "Title is clean and in my name")
        self.assertEqual(pv.hc_map(self.sc)["title_brand"]["status"], "pending")
        answer(self.sc, "NMVTIS: no brands, title clean", origin="report")
        self.assertEqual(pv.hc_map(self.sc)["title_brand"]["status"], "ok")

    def test_admitted_problem_adds_repair_and_moves_ladder(self):
        e = answer(self.sc, "Transmission shifts a little hard from 1 to 2")
        self.assertIn("repair added", e["effect"])
        self.assertEqual(self.sc["model_issues"][0]["this_car"], "yes")
        self.assertEqual(self.sc["repairs"][-1]["source"], "seller answer")
        g = S.compute_grade(self.sc)
        lad0 = {r["grade"]: r["max"] for r in self.before["ladder"]}
        lad1 = {r["grade"]: r["max"] for r in g["ladder"]}
        self.assertLess(lad1["B-"], lad0["B-"])
        self.assertEqual(g["letter"], "C-")
        answer(self.sc, "the transmission leaks a bit too")
        self.assertEqual(len(self.sc["repairs"]), 1)  # same repair isn't added twice

    def test_negated_problem_adds_nothing(self):
        answer(self.sc, "The water pump is not leaking")
        self.assertEqual(self.sc["repairs"], [])

    def test_work_done_marks_fixed(self):
        answer(self.sc, "Water pump was replaced at 140k, I have the receipt")
        wp = next(m for m in self.sc["model_issues"] if m["area"] == "Water pump")
        self.assertEqual(wp["this_car"], "fixed")
        self.assertEqual(pv.hc_map(self.sc)["model_water_pump"]["status"], "ok")

    def test_unmatched_problem_is_noted(self):
        e = answer(self.sc, "Known issues: the power windows are broken")
        self.assertIn("Not priced yet", e["effect"])
        self.assertTrue(any("power windows" in n for n in self.sc["notes"]))

    def test_no_records(self):
        answer(self.sc, "No records, sorry")
        self.assertEqual(pv.hc_map(self.sc)["model_6f35_transmission"]["status"], "problem")

    def test_price(self):
        answer(self.sc, "I'd take $2,700 cash")
        self.assertEqual(self.sc["listing"]["asking_price"], 2700)
        self.assertEqual(S.compute_grade(self.sc)["letter"], "A")

    def test_accidents(self):
        answer(self.sc, "No accidents")
        self.assertEqual(C(self.sc, "body_accident")["status"], "pending")
        answer(self.sc, "It was rear-ended in 2019, airbags went off")
        self.assertEqual(C(self.sc, "body_accident")["status"], "fail")

    def test_tmu(self):
        answer(self.sc, "Odometer was replaced, so it's TMU")
        self.assertEqual(C(self.sc, "mileage_consistent")["status"], "fail")
        self.assertEqual(S.compute_grade(self.sc)["letter"], "F")

    def test_answers_logged(self):
        answer(self.sc, "No accidents")
        a = self.sc["seller_answers"][-1]
        self.assertEqual((a["topic"], a["from"], a["text"]), ("accident", "seller", "No accidents"))

    def test_parse_since(self):
        cases = {"yesterday": (1, None), "today": (0, None), "a couple weeks ago": (14, None),
                 "2 months ago": (60, None), "last week": (7, None), "about 120 miles ago": (None, 120),
                 "no idea": (None, None)}
        for text, want in cases.items():
            self.assertEqual(pv.parse_since(text), want, text)


class Cli(unittest.TestCase):
    """End to end: draft, then pasted answers from a file, on a copy of the fixture."""

    def test_draft_then_answer(self):
        with tempfile.TemporaryDirectory() as td:
            shutil.copy(FIXTURE, Path(td) / "scorecard.json")
            env = dict(os.environ, CAR_DIAG_VOICE="0")
            out = subprocess.run([sys.executable, str(ROOT / "tools" / "previsit.py"), "draft", td],
                                 capture_output=True, text=True, env=env, check=True).stdout
            self.assertIn("SELLER MESSAGE", out)
            self.assertIn("HISTORY CHECKLIST", out)
            (Path(td) / "a.txt").write_text("Codes were cleared yesterday\nTitle is clean\n", encoding="utf-8")
            out = subprocess.run([sys.executable, str(ROOT / "tools" / "previsit.py"), "answer", td,
                                  "--file", str(Path(td) / "a.txt")],
                                 capture_output=True, text=True, env=env, check=True).stdout
            self.assertIn("Grade before: B−", out)
            self.assertIn("Grade now:    F", out)
            sc = json.loads((Path(td) / "scorecard.json").read_text())
            self.assertEqual(len(sc["seller_answers"]), 2)
            self.assertEqual(sc["grade"]["letter"], "F")
            self.assertIn("history_checks", sc)


if __name__ == "__main__":
    unittest.main()
