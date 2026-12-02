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
