"""Maintenance due list (tools/maintenance.py) on the Fusion schedule and a fixture repair log.

Run: python -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import maintenance as mt  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
SCHEDULE = FUSION / "maintenance.json"
LOG = ROOT / "tests" / "fixtures" / "maintenance" / "repair-log.csv"   # synthetic history
TODAY = dt.date(2026, 12, 2)


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = mt.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def by_id(res):
    return {a["id"]: a for a in res["items"]}


class Schedule(unittest.TestCase):
    def test_every_item_cites_a_url(self):
        sched = mt.load_schedule(SCHEDULE)
        for it in sched["items"]:
            self.assertTrue(it["source"], it["id"])
            for s in it["source"]:
                self.assertTrue(sched["sources"][s]["url"].startswith("https://"), s)

    def test_covers_the_ticket_items(self):
        ids = {it["id"] for it in mt.load_schedule(SCHEDULE)["items"]}
        for need in ("spark_plugs", "coolant", "atf", "air_filter", "cabin_filter", "oil", "timing"):
            self.assertIn(need, ids)

    def test_uncited_item_is_rejected(self):
        bad = {"sources": {}, "items": [{"id": "x", "name": "x", "miles": 1, "source": ["nope"]}]}
        p = ROOT / "tests" / "fixtures" / "maintenance" / "_bad.json"
        p.write_text(json.dumps(bad))
        try:
            with self.assertRaises(ValueError):
                mt.load_schedule(p)
        finally:
            p.unlink()


# Realistic repair-log phrasings -> the set of item ids they must match (empty = none).
# Review repros (round 1) are marked "repro".
PHRASINGS = [
    # spark plugs
    ("Replaced spark plugs", {"spark_plugs"}),
    ("Replaced coil packs and plugs", {"spark_plugs"}),                      # repro
    ("New spark plugs (Motorcraft SP-515)", {"spark_plugs"}),
    ("Spark plugs replaced, gapped 0.052", {"spark_plugs"}),
    ("Replaced spark plug wires", set()),                                   # repro
    ("spark plug wire set", set()),                                         # repro
    ("Swap test: cyl 2 plug to cyl 4, coil to cyl 5", set()),
    ("Swapped plugs between cylinders 2 and 4", set()),
    ("Replaced oil drain plug gasket", set()),
    # coolant
    ("coolant flush", {"coolant"}),                                         # repro
    ("Drain and fill coolant", set()),                                      # imperative: a to-do (review of #47)
    ("Drained and filled coolant", {"coolant"}),
    ("Coolant change, Motorcraft Orange", {"coolant"}),
    ("Flushed cooling system and refilled antifreeze", {"coolant"}),
    ("Replaced coolant temp sensor", set()),                                # repro
    ("Replaced coolant reservoir", set()),                                  # repro
    ("Replaced upper coolant hose", set()),                                 # repro
    ("Replaced antifreeze reservoir cap", set()),                           # repro
    ("Topped off coolant", set()),
    # oil
    ("Changed engine oil", {"oil"}),                                        # repro
    ("LOF", {"oil"}),                                                       # repro
    ("Oil and filter change", {"oil"}),                                     # repro
    ("Oil change, 5W-20", {"oil"}),
    ("Change oil pressure switch", set()),                                  # repro
    ("Oil pressure sender replaced", set()),                                # repro
    ("Fixed oil leak at oil pan gasket", set()),
    ("Checked oil level", set()),
    # air filters
    ("Replaced engine and cabin air filters", {"air_filter", "cabin_filter"}),  # repro
    ("Replaced cabin and engine air filters", {"air_filter", "cabin_filter"}),
    ("New air filter", {"air_filter"}),
    ("Replaced engine air filter", {"air_filter"}),
    ("Replace cabin air filter", set()),                                    # imperative: a to-do (review of #47)
    ("Replaced cabin air filter", {"cabin_filter"}),
    ("Cabin filter replaced", {"cabin_filter"}),
    ("Inspected cabin air filter, OK", set()),
    ("Replaced air filter box lid clip", set()),
    # transmission
    ("Transmission fluid change", {"atf"}),
    ("ATF drain and fill", {"atf"}),
    ("Changed automatic transmission fluid (Mercon LV)", {"atf"}),
    ("Transmission flush", {"atf"}),
    ("Checked transmission fluid level", set()),                            # repro
    ("Transmission fluid leak repaired at cooler line", set()),             # repro
    ("Replaced ATF cooler line", set()),                                    # repro
    # belts
    ("New serpentine belt", {"belt_replace", "belt_inspect"}),
    ("Replaced drive belt", {"belt_replace", "belt_inspect"}),
    ("Replaced serpentine belt and tensioner", {"belt_replace", "belt_inspect"}),
    ("Inspected accessory drive belt, no cracks", {"belt_inspect"}),
    ("Replaced drive belt tensioner", set()),                               # repro
    ("Replaced idler pulley", set()),
    # tires / inspection
    ("Tire rotation", {"tires"}),
    ("Rotated tires", {"tires"}),
    ("Tires rotated", {"tires"}),                                           # round 6
    ("Tires rotated and balanced", {"tires"}),
    ("Rotated and balanced tires", {"tires"}),
    ("Rotate and balance", set()),                                          # imperative (review of #47)
    ("Rotate & balance", set()),
    ("Rotated & balanced", {"tires"}),
    ("Tires, rotation", {"tires"}),
    ("4 new tires, rotation", {"tires"}),
    ("Tires balanced", set()),                                              # balance alone is not a rotation
    ("No tire rotation", set()),
    ("Tire pressure check", set()),
    ("Replaced front brake rotors", set()),
    # timing
    ("Timing chain and guides replaced", {"timing"}),
    # diagnostic rows like the real Fusion log
    ("Diagnostic only: OBDLink EX scan, warm idle/2500 test, cruise log", set()),
    ("Codes cleared (Mode 04) at owner request, no repair done", set()),
    ("Purge valve replaced", set()),
    ("Battery replaced", set()),
    # round 2: declined / recommended / only inspected is not done (shared veto, either word order)
    ("Cabin air filter checked, OK", set()),                                # repro
    ("Inspect cabin air filter", set()),                                    # repro
    ("Engine air filter checked", set()),                                   # repro
    ("Air filter inspected, recommend replacement", set()),                 # repro
    ("Spark plugs inspected", set()),                                       # repro
    ("Oil change declined", set()),                                         # repro
    ("Customer declined coolant flush", set()),                             # repro
    ("Transmission flush declined", set()),                                 # repro
    ("Recommended spark plugs", set()),                                     # repro
    ("Multi-point inspection, no oil change", set()),                       # MPI alone is not a rotation (round 5)
    ("Multi-point inspection; oil change declined; recommend coolant flush and spark plugs", set()),  # repro: row veto
    ("oil change; declined coolant flush", set()),  # row veto: log done work on its own row
    ("Oil change done, customer declined cabin air filter", set()),
    ("Coolant flush due", set()),
    ("Needs spark plugs", set()),
    ("Spark plugs not replaced", set()),
    ("No new spark plugs this visit", set()),
    ("Quoted transmission fluid change", set()),
    ("Replaced spark plugs to fix check engine light", set()),              # "light" vetoes the row (round 4)
    ("Drive belt inspected OK", {"belt_inspect"}),
    ("Serpentine belt replacement recommended", set()),
    ("Tire rotation declined", set()),
    # round 2: common phrasings that must count
    ("Oil/filter change", {"oil"}),                                         # repro
    ("Radiator flush", {"coolant"}),                                        # repro
    ("Flushed radiator and refilled", {"coolant"}),
    ("Replaced radiator cap", set()),
    ("R&R serpentine belt", {"belt_replace", "belt_inspect"}),              # repro
    ("R&R drive belt", {"belt_replace", "belt_inspect"}),                   # repro
    ("R&R drive belt tensioner", set()),
    # round 3: the not-done word vetoes the whole row, wherever it sits
    ("Coolant flush - declined", set()),                                    # repro
    ("Transmission fluid exchange - customer declined", set()),             # repro
    ("Declined: spark plugs, coolant flush", set()),                        # repro
    ("Customer declined spark plugs, coolant flush, cabin filter", set()),  # repro
    ("Recommended services: spark plugs, coolant flush, air filter", set()),  # repro
    ("Coolant flush - not performed", set()),                               # repro
    ("Coolant flush requested by customer, not done", set()),               # repro
    ("Coolant flush needed", set()),                                        # repro
    ("Coolant flush deferred", set()),                                      # repro
    ("Spark plugs - didn't replace", set()),
    ("Oil change postponed", set()),
    ("Advised air filter", set()),
    ("Estimate: transmission fluid change", set()),
    ("Oil change due to leak repair", {"oil"}),                           # 'due to' isn't 'due'
    # round 3: looking-only words only count when they sit next to the job
    ("Oil change and multi-point inspection", {"oil"}),                   # MPI is not a rotation (round 5)
    ("Oil change and inspection", {"oil"}),                               # repro
    ("Oil and filter change and inspect brakes", {"oil"}),                # repro
    ("Replaced spark plugs, checked tire pressure", {"spark_plugs"}),
    ("Engine air filter dirty", set()),
    ("Cabin filter looks good", set()),
    ("Looked at spark plugs", set()),
    ("Spark plugs worn", set()),
    # round 4: a row counts only with positive evidence the work was done
    ("Bought spark plugs", set()),                                          # repro
    ("Spark plugs fouled, cyl 3", set()),                                   # repro
    ("Compression test, plugs removed and reinstalled", set()),             # repro
    ("Coolant drain plug leaking", set()),                                  # repro
    ("Radiator drain petcock replaced", set()),                             # repro
    ("Next oil change at 170,000", set()),                                  # repro
    ("TODO coolant flush", set()),                                          # repro
    ("Oil change scheduled 12/15", set()),                                  # repro
    ("Oil change light reset", set()),
    ("Oil change reminder", set()),
    ("Customer refused coolant flush", set()),
    ("Coolant flush waived", set()),
    ("Coolant flush pending", set()),
    ("Will do coolant flush later", set()),
    ("Coolant flush to do", set()),
    ("Spark plugs never replaced", set()),
    ("Spark plugs ordered", set()),
    ("Spark plugs on order", set()),
    ("Purchased engine air filter", set()),
    ("Cabin filter - parts only", set()),
    ("Coolant flush - no", set()),
    ("Coolant flush - none", set()),
    ("Spark plugs didn’t replace", set()),
    ("Coolant flush wasn’t done", set()),
    ("Oil change won’t be needed", set()),
    ("Spark plugs didnt get replaced", set()),
    ("Coolant flush cant be done today", set()),
    ("Oil change wasnt done", set()),
    ("Coolant: replaced the hose only", set()),
    ("Engine oil level low", set()),
    ("Spark plugs", set()),
    ("Cabin air filter", set()),
    # round 4: realistic positives that must still count
    ("Replaced plugs", {"spark_plugs"}),
    ("New spark plugs", {"spark_plugs"}),
    ("Plugs - done", {"spark_plugs"}),
    ("Oil & filter", {"oil"}),
    ("Flushed coolant", {"coolant"}),
    ("Air filter replaced", {"air_filter"}),
    ("Changed cabin filter", {"cabin_filter"}),
    ("Installed new cabin air filter", {"cabin_filter"}),
    ("Put in new spark plugs", {"spark_plugs"}),
    ("Coolant drained and refilled", {"coolant"}),
    ("Spark plugs changed at 160k", {"spark_plugs"}),
    ("Transmission fluid exchanged", {"atf"}),
    ("Serviced transmission fluid", {"atf"}),
    ("Engine oil changed, Motorcraft filter", {"oil"}),
    ("Serpentine belt renewed", {"belt_replace", "belt_inspect"}),
    ("Checked serpentine belt", {"belt_inspect"}),
    ("Plugs performed", {"spark_plugs"}),
    # round 5: a noun that only modifies another part is not the service (head-noun rule)
    ("Replaced coolant degas bottle (cracked)", set()),                     # repro
    ("Replaced coolant overflow bottle", set()),                            # repro
    ("Replaced coolant bypass hose", set()),                                # repro
    ("Replaced coolant thermostat housing", set()),                         # repro
    ("Replaced oil filler cap", set()),                                     # repro
    ("Replaced VCT oil control solenoid", set()),                           # repro
    ("Replaced oil filter adapter gasket", set()),                          # repro
    ("Replaced oil sending unit", set()),                                   # repro
    ("New oil filter cap", set()),                                          # repro
    ("Replaced transmission fluid temperature sensor", set()),              # repro
    ("Replaced trans fluid pressure switch", set()),                        # repro
    ("Replaced trans fluid dipstick tube", set()),                          # repro
    ("Replaced vacuum plugs", set()),                                       # repro
    ("Replaced expansion plugs", set()),                                    # repro
    ("Replaced cam plugs", set()),                                          # repro
    ("Replaced connector plugs", set()),                                    # repro
    ("Replaced air filter intake tube", set()),                             # repro
    ("Replaced cabin filter blower motor", set()),                          # repro
    ("Coolant bypass hose replaced", set()),
    ("Replaced coils (not the plugs)", set()),
    ("Multi-point inspection", set()),                                      # repro: MPI alone
    ("Replaced 6 plugs", {"spark_plugs"}),
    ("Replaced coolant and thermostat", {"coolant"}),
    ("Replaced spark plugs & coils", {"spark_plugs"}),
    # round 5: common owner phrasings that must count (veto exemptions)
    ("Oil change, reset oil life", {"oil"}),
    ("Oil change & filter, reset oil life monitor", {"oil"}),
    ("LOF, reset maintenance reminder", {"oil"}),
    ("Oil change, oil life reset to 100%", {"oil"}),
    ("Oil change, reset oil change light", {"oil"}),
    ("Reset oil change light", set()),                                      # no done-form: still nothing
    ("Reset oil life", set()),
    ("Oil change, next due 172,000", {"oil"}),
    ("Oil change - next at 172000", {"oil"}),
    ("Oil change, next 172k", {"oil"}),
    ("Replaced spark plugs (not coils)", {"spark_plugs"}),
    ("Replaced spark plugs (not done)", set()),
    ("Replaced spark plugs, check engine light on", set()),                 # "light" still vetoes
    # round 5: structured tag rows are read exactly (see `maintenance log`)
    ("[maint:spark_plugs] Spark plugs", {"spark_plugs"}),
    ("[maint:coolant] Engine coolant change, declined nothing", {"coolant"}),
    ("[maint:bogus] Spark plugs replaced", set()),
    # issue #47: rows that say the work was NOT done (overdue, an answer of no/N/A, skip, requested, undecided)
    ("Oil change overdue", set()),                                          # repro
    ("Coolant flush is overdue", set()),                                    # repro
    ("Coolant flush: no", set()),                                           # repro
    ("Coolant flush \u2014 no", set()),                                     # repro (em dash)
    ("Coolant flush \u2013 no", set()),                                     # en dash
    ("Oil change? No.", set()),                                             # repro
    ("Coolant flush? no", set()),
    ("Coolant flush - N/A", set()),                                         # repro
    ("Oil change: none", set()),
    ("Oil change no", set()),
    ("Transmission fluid change: skip", set()),                             # repro
    ("Oil change - skipping", set()),
    ("Coolant flush (customer to decide)", set()),                          # repro
    ("Coolant flush undecided", set()),
    ("Oil change requested by customer", set()),                            # repro
    ("Spark plugs - replace", set()),                                       # repro: a to-do, not a record
    ("Spark plugs - replacing", set()),
    ("Cabin filter: change", set()),
    # issue #47: done rows that must still count
    ("Spark plugs - replaced", {"spark_plugs"}),
    ("Oil change: done", {"oil"}),
    ("Oil change - no leaks", {"oil"}),
    ("Replaced spark plugs, no misfires since", {"spark_plugs"}),
    ("Replace spark plugs", set()),                                         # imperative: a to-do line
    # review of #47: free text counts only with a positive done signal; hedges and to-dos never count
    ("Transmission service \u2014 wait until spring", set()),
    ("Should replace spark plugs", set()),
    ("plan to change oil", set()),
    ("Customer wants oil change", set()),
    ("Ask about coolant flush", set()),
    ("Oil change soon", set()),
    ("Oil change maybe", set()),
    ("Oil change: tomorrow", set()),
    ("Oil change in 3,000 miles", set()),
    ("Coolant flush in spring", set()),
    ("Coolant flush?", set()),
    ("Oil change (customer to bring oil)", set()),
    ("Spark plugs to be replaced", set()),
    ("Rotate tires", set()),
    ("Change oil and filter", set()),
    ("Flush cooling system", set()),
    ("Oil change coupon", set()),                                           # done-noun followed by a non-remark
    ("Changed oil and filter", {"oil"}),
    ("Rotated tires", {"tires"}),
    ("Oil change: no issues", {"oil"}),
    ("Oil change. No leaks.", {"oil"}),
]


class Phrasings(unittest.TestCase):
    def test_table(self):
        items = mt.load_schedule(SCHEDULE)["items"]
        for text, want in PHRASINGS:
            got = {it["id"] for it in items if mt.matches(it, text)}
            with self.subTest(text=text):
                self.assertEqual(got, want)


class DueList(unittest.TestCase):
    def setUp(self):
        self.res = mt.due_list(FUSION, 162205, TODAY, schedule=SCHEDULE, log=LOG)
        self.items = by_id(self.res)

    def test_overdue_by_miles(self):
        a = self.items["cabin_filter"]  # 141,800 + 20,000 = 161,800 < 162,205
        self.assertEqual(a["status"], "overdue")
        self.assertEqual(a["next_miles"], 161800)

    def test_overdue_by_time(self):
        a = self.items["coolant"]  # changed 2018-06 at 98,000: 3 years has passed (and 148,000 mi)
        self.assertEqual(a["status"], "overdue")
        self.assertEqual(a["next_date"], "2021-06-01")

    def test_time_alone_makes_it_overdue(self):
        res = mt.due_list(FUSION, 120000, TODAY, schedule=SCHEDULE, log=_log_with(self,
            "2020-01-01,100000,Coolant flush"))
        self.assertEqual(by_id(res)["coolant"]["status"], "overdue")  # 20k mi of 50k, but 6+ years

    def test_due_soon(self):
        a = self.items["tires"]  # 152,900 + 10,000 = 162,900: within 1,000 mi
        self.assertEqual(a["status"], "due")

    def test_ok_with_next_mileage_and_date(self):
        a = self.items["oil"]
        self.assertEqual(a["status"], "ok")
        self.assertEqual((a["next_miles"], a["next_date"]), (170400, "2027-10-10"))
        self.assertEqual(self.items["spark_plugs"]["next_miles"], 260500)

    def test_unknown_without_record(self):
        self.assertEqual(self.items["atf"]["status"], "unknown")
        self.assertIn("no record", self.items["atf"]["why"])
        self.assertEqual(self.items["belt_replace"]["status"], "unknown")

    def test_record_without_odometer_is_unknown_for_a_miles_interval(self):
        a = self.items["air_filter"]
        self.assertEqual(a["status"], "unknown")
        self.assertIn("no odometer", a["why"])

    def test_one_time_inspections(self):
        self.assertEqual(self.items["belt_inspect"]["status"], "ok")  # 119,000 covers 100k and 120k

    def test_timing_chain_has_no_interval(self):
        self.assertEqual(self.items["timing"]["status"], "no interval")

    def test_diagnostic_rows_match_nothing(self):
        diag_rows = mt.load_log(FUSION / "repair-log.csv")
        sched = mt.load_schedule(SCHEDULE)
        for it in sched["items"]:
            self.assertIsNone(mt.last_record(it, diag_rows), it["id"])

    def test_sorted_worst_first(self):
        order = [mt.ORDER[a["status"]] for a in self.res["items"]]
        self.assertEqual(order, sorted(order))

    def test_severe_shortens_intervals(self):
        res = mt.due_list(FUSION, 162205, TODAY, severe=True, schedule=SCHEDULE, log=LOG)
        oil = by_id(res)["oil"]
        self.assertEqual(oil["next_miles"], 165400)
        self.assertEqual(oil["next_date"], "2027-04-10")
        self.assertEqual(by_id(res)["spark_plugs"]["next_miles"], 220500)

    def test_first_interval_before_first_service(self):
        res = mt.due_list(FUSION, 40000, TODAY, schedule=SCHEDULE, log=_log_with(self))
        self.assertEqual(by_id(res)["atf"]["status"], "ok")          # miles only, far from 150k
        self.assertEqual(by_id(res)["coolant"]["status"], "unknown")  # has a time limit, age unknown


class LastRecord(unittest.TestCase):
    def test_higher_odometer_beats_a_dated_row(self):
        log = _log_with(self, "2020-05-01,100000,Replaced spark plugs", ",150000,Replaced spark plugs")
        a = by_id(mt.due_list(FUSION, 162205, TODAY, schedule=SCHEDULE, log=log))["spark_plugs"]
        self.assertEqual(a["last"]["odometer"], 150000)
        self.assertEqual(a["next_miles"], 250000)

    def test_dates_decide_when_an_odometer_is_missing(self):
        log = _log_with(self, "2020-05-01,,Oil change", "2026-10-01,,Oil change")
        a = by_id(mt.due_list(FUSION, 162205, TODAY, schedule=SCHEDULE, log=log))["oil"]
        self.assertEqual(a["last"]["date"], "2026-10-01")

    def test_odometer_without_date_is_judged_by_miles(self):
        log = _log_with(self, ",160000,Oil change")
        a = by_id(mt.due_list(FUSION, 162205, TODAY, schedule=SCHEDULE, log=log))["oil"]
        self.assertEqual((a["status"], a["next_miles"], a["next_date"]), ("ok", 170000, None))
        self.assertEqual(a["why"], "judged by miles only (no date)")


class MissingOdometer(unittest.TestCase):
    def test_undated_miles_far_past_the_interval_is_unknown(self):
        # oil logged with a date but no odometer; the car was already at 140,000 by then
        log = _log_with(self, "2026-09-01,140000,Tire rotation", "2026-10-10,,Oil change")
        a = by_id(mt.due_list(FUSION, 162205, TODAY, schedule=SCHEDULE, log=log))["oil"]
        self.assertEqual(a["status"], "unknown")
        self.assertIn("140,000 mi by then, 22,205 mi ago, more than the 10,000 mi interval", a["why"])

    def test_close_odometer_is_still_judged_by_date(self):
        log = _log_with(self, "2026-09-01,158000,Tire rotation", "2026-10-10,,Oil change")
        a = by_id(mt.due_list(FUSION, 162205, TODAY, schedule=SCHEDULE, log=log))["oil"]
        self.assertEqual(a["status"], "ok")
        self.assertEqual(a["why"], "last record has no odometer: judged by date only")

    def test_one_time_item_with_record_but_no_odometer_is_unknown(self):
        # review 4773176232: a dated record with no odometer used to read as overdue with no reason
        log = _log_with(self, "2024-01-01,,Inspected serpentine belt")
        a = by_id(mt.due_list(FUSION, 125000, TODAY, schedule=SCHEDULE, log=log))["belt_inspect"]
        self.assertEqual(a["status"], "unknown")
        self.assertEqual(a["why"], "last record has no odometer: add it to repair-log.csv")


class LogCommand(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        shutil.copy(SCHEDULE, self.dir / "maintenance.json")
        (self.dir / "repair-log.csv").write_text(
            "date,odometer,work_done,codes_before,codes_after,parts_cost,notes\n"
            "2026-11-28,162017,Diagnostic only: scan,,,0,")  # no trailing newline on purpose

    def test_appends_a_tagged_row_read_exactly(self):
        code, out, _ = run("log", str(self.dir), "spark_plugs", "--odometer", "162,300", "--date", "2026-12-03",
                           "--note", "Motorcraft SP-515, $60")
        self.assertEqual(code, 0)
        self.assertIn("Logged line 3", out)
        rows = mt.load_log(self.dir / "repair-log.csv")
        self.assertEqual(rows[-1]["work_done"], "[maint:spark_plugs] Spark plugs")
        self.assertEqual((rows[-1]["odometer"], rows[-1]["date"]), (162300, dt.date(2026, 12, 3)))
        self.assertEqual(len(rows), 2)  # the missing newline was repaired, not glued onto the last row
        res = mt.due_list(self.dir, 162400, TODAY)
        plugs = by_id(res)["spark_plugs"]
        self.assertEqual((plugs["status"], plugs["next_miles"]), ("ok", 262300))
        self.assertEqual(plugs["last"]["how"], "tag")
        # the tag is the only thing read: no other item picks the row up
        self.assertEqual([a["id"] for a in res["items"] if a["last"]], ["spark_plugs"])

    def test_backfill_below_highest_odometer_needs_a_date(self):
        code, _, err = run("log", str(self.dir), "oil", "--odometer", "150000")
        self.assertEqual(code, 2)
        self.assertIn("150,000 mi is below the log's highest (162,017 mi on 2026-11-28): this is an old job, "
                      "give its --date (from the receipt)", err)
        self.assertEqual(len(mt.load_log(self.dir / "repair-log.csv")), 1)  # nothing written
        code, _, _ = run("log", str(self.dir), "oil", "--odometer", "150000", "--date", "2025-06-01")
        self.assertEqual(code, 0)

    def test_refuses_unknown_item_and_lists_valid_ones(self):
        code, _, err = run("log", str(self.dir), "plugs", "--odometer", "162300")
        self.assertEqual(code, 2)
        self.assertIn("unknown item 'plugs'", err)
        self.assertIn("spark_plugs", err)
        self.assertIn("coolant", err)

    def test_requires_odometer(self):
        code, _, err = run("log", str(self.dir), "oil")
        self.assertEqual(code, 2)
        self.assertIn("--odometer is required", err)

    def test_creates_the_log_with_a_header(self):
        (self.dir / "repair-log.csv").unlink()
        code, _, _ = run("log", str(self.dir), "oil", "--odometer", "1000", "--date", "2026-12-01")
        self.assertEqual(code, 0)
        text = (self.dir / "repair-log.csv").read_text()
        self.assertTrue(text.startswith("date,odometer,work_done"))
        self.assertIn("[maint:oil] Engine oil and filter", text)

    def test_output_recommends_log_and_explain_marks_free_text(self):
        code, out, _ = run("due", str(FUSION), "--odometer", "162205", "--date", "2026-12-02", "--log", str(LOG),
                           "--explain")
        self.assertEqual(code, 0)
        self.assertIn("maintenance log <item> --odometer N", out)
        self.assertIn('"New spark plugs (Motorcraft SP-515)" (from free text)', out)


class Explain(unittest.TestCase):
    def test_explain_names_the_rows(self):
        code, out, _ = run("due", str(FUSION), "--odometer", "162205", "--date", "2026-12-02",
                           "--log", str(LOG), "--explain")
        self.assertEqual(code, 0)
        self.assertIn('matched* line 8: 2026-10-15, 160,500 mi, "New spark plugs (Motorcraft SP-515)"', out)
        self.assertIn("matched: no repair-log row", out)
        unmatched = out.split("matched no item")[1]
        self.assertIn("Diagnostic only", unmatched)

    def test_explain_shows_vetoed_rows(self):
        log = _log_with(self, "2026-10-10,160400,Oil change; declined coolant flush")
        code, out, _ = run("due", str(FUSION), "--odometer", "162205", "--date", "2026-12-02",
                           "--log", log, "--explain")
        self.assertEqual(code, 0)
        self.assertIn('row skipped: says "declined" (declined/recommended/not done) - log done work on its own row',
                      out)
        self.assertRegex(out, re.compile(r"^UNKNOWN\s+Engine oil and filter", re.M))

    def test_explain_hints_at_not_clearly_done_rows(self):  # review of #47
        log = _log_with(self, "2026-10-10,160400,Replace spark plugs", "2026-11-01,161000,Diagnostic only scan")
        code, out, _ = run("due", str(FUSION), "--odometer", "162205", "--date", "2026-12-02",
                           "--log", log, "--explain")
        self.assertEqual(code, 0)
        self.assertIn('"Replace spark plugs"\n    (not clearly done: log it with `maintenance log spark_plugs`', out)
        self.assertRegex(out, re.compile(r"^UNKNOWN\s+Spark plugs", re.M))
        after_diag = out.split('"Diagnostic only scan"')[1].split("\n")[1]
        self.assertNotIn("not clearly done", after_diag)   # a row naming no item gets no hint

    def test_plain_output_has_no_rows(self):
        _, out, _ = run("due", str(FUSION), "--odometer", "162205", "--date", "2026-12-02", "--log", str(LOG))
        self.assertNotIn("matched", out)


class Odometer(unittest.TestCase):
    def test_refuses_without_odometer(self):
        code, out, err = run("due", str(FUSION))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("Ask the owner", err)

    def test_rejects_garbage(self):
        code, _, err = run("due", str(FUSION), "--odometer", "lots")
        self.assertEqual(code, 2)
        self.assertIn("Ask the owner", err)

    def test_odometer_below_log_is_refused(self):
        code, _, err = run("due", str(FUSION), "--odometer", "150000", "--log", str(LOG))
        self.assertEqual(code, 2)
        self.assertIn("check the reading with the owner", err)

    def test_says_where_the_odometer_came_from(self):
        code, out, _ = run("due", str(FUSION), "--odometer", "162,205", "--date", "2026-12-02",
                           "--log", str(LOG))
        self.assertEqual(code, 0)
        self.assertIn("162,205 mi (owner's reading)", out)
        self.assertRegex(out, re.compile(r"^OVERDUE\s+Cabin air filter", re.M))

    def test_json(self):
        code, out, _ = run("due", str(FUSION), "--odometer", "162205", "--date", "2026-12-02",
                           "--log", str(LOG), "--json")
        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertEqual(res["odometer_source"], "owner (--odometer)")
        self.assertTrue(all(a["sources"] for a in res["items"]))

    def test_real_fusion_log_is_all_unknown(self):
        code, out, _ = run("due", str(FUSION), "--odometer", "162205", "--date", "2026-12-02")
        self.assertEqual(code, 0)
        self.assertNotIn("OVERDUE", out)
        self.assertIn("UNKNOWN", out)

    def test_show(self):
        code, out, _ = run("show", str(FUSION))
        self.assertEqual(code, 0)
        self.assertIn("https://www.manualsdir.com/manuals/602113/ford-2012-fusion-v2.html?page=357", out)


def _log_with(test, *rows):
    """A temp repair log (header + rows) for one test, deleted after it."""
    import os
    import tempfile
    f = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False)
    f.write("date,odometer,work_done,codes_before,codes_after,parts_cost,notes\n")
    for r in rows:
        f.write(r + ",,,0,\n")
    f.close()
    test.addCleanup(os.unlink, f.name)
    return f.name


if __name__ == "__main__":
    unittest.main()
