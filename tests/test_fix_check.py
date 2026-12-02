"""Fix confirmation loop (tools/fix_check.py, issue #4).

Run: python -m unittest discover -s tests

Fixtures in tests/fixtures/fix_check/ come from make_fixtures.py there: the "before" scan is the real Fusion scan
of 2026-12-01 (trimmed); every scan after it is synthetic (a pretend evap repair, codes cleared at the repair).
held/ = evap monitor complete, codes gone; not_held/ = P0457 back as pending; waiting/ = monitor not run yet.
Other cases are built in a temp dir by editing those scans.
"""
import contextlib
import copy
import csv
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import fix_check  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "fix_check"
FUSION = ROOT / "examples" / "2012-ford-fusion"


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        fix_check.main(list(argv))
    return out.getvalue()


def evaluate(d, **kw):
    data = fix_check.load_fixes(d)
    return fix_check.evaluate(d, fix_check.pick_fix(data), **kw)


def by_code(res):
    return {r["code"]: r for r in res["codes"]}


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def copy(self, name):
        d = self.tmp / name
        shutil.copytree(FIX / name, d)
        return d

    def scan(self, d, stem):
        return json.loads((d / "scans" / f"{stem}.json").read_text())

    def put_scan(self, d, rec):
        (d / "scans" / f"{rec['file']}.json").write_text(json.dumps(rec))

    def set_fix(self, d, **kw):
        data = fix_check.load_fixes(d)
        data["fixes"][0].update(kw)
        fix_check.save_fixes(d, data)


class Acceptance(unittest.TestCase):
    """The issue's fixture pair: monitor complete → fix held; code back as pending → didn't hold."""

    def test_fix_held(self):
        res = evaluate(FIX / "held")
        self.assertEqual(res["verdict"], "held")
        for code in ("P0455", "P0457"):
            self.assertEqual(by_code(res)[code]["verdict"], "held")
            self.assertEqual(by_code(res)[code]["reason"], "monitor_complete")
        self.assertEqual(res["cleared"], {"cleared": True, "how": "noted", "scan": "scan_2026-12-06_0800"})

    def test_didnt_hold(self):
        res = evaluate(FIX / "not_held")
        self.assertEqual(res["verdict"], "not_held")
        r = by_code(res)["P0457"]
        self.assertEqual((r["verdict"], r["reason"]), ("not_held", "back_pending"))
        self.assertIn("2026-12-04", r["text"])

    def test_waiting_names_monitor_and_whats_missing(self):
        res = evaluate(FIX / "waiting")
        self.assertEqual(res["verdict"], "waiting")
        r = by_code(res)["P0455"]
        self.assertEqual((r["verdict"], r["reason"], r["monitor"]), ("waiting", "monitor_incomplete", "evap"))
        self.assertIn("¼", r["recipe"])
        self.assertIn("cold start", r["recipe"])
        self.assertTrue(any("1 warm-up," in m for m in r["missing"]))
        self.assertTrue(any("NOT RUN" in m for m in r["missing"]))
        text = fix_check.render(res)
        self.assertIn("Drive recipe:", text)
        self.assertIn("Same steps as P0455.", text)  # P0457 shares the evap monitor


class Permanent(unittest.TestCase):
    def test_held_permanent_reasons(self):
        res = evaluate(FIX / "held")
        perm = {p["code"]: p for p in res["permanent"]}
        self.assertEqual(perm["P0455"]["reason"], "needs_another_pass")
        self.assertTrue(perm["P0455"]["targeted"])
        self.assertEqual(perm["P0430"]["reason"], "other_fault")
        self.assertFalse(perm["P0430"]["targeted"])
        self.assertEqual(res["permanent_cleared"], [{"code": "P0457", "scan": "scan_2026-12-06_0800"}])

    def test_waiting_permanent_reason(self):
        perm = {p["code"]: p for p in evaluate(FIX / "waiting")["permanent"]}
        self.assertEqual(perm["P0455"]["reason"], "monitor_not_run")
        self.assertIn("never erases", perm["P0455"]["text"])

    def test_back_permanent_reason(self):
        perm = {p["code"]: p for p in evaluate(FIX / "not_held")["permanent"]}
        self.assertEqual(perm["P0457"]["reason"], "fault_back")


class Judging(Temp):
    def test_undecoded_codes_never_held(self):
        """#39: a scan whose code replies couldn't be decoded has no code list; it can't prove a fix held."""
        d = self.copy("held")
        stem = sorted(p.stem for p in (d / "scans").glob("scan_*.json"))[-1]
        rec = self.scan(d, stem)
        rec["dtc_undecoded"] = ["03", "07"]
        self.put_scan(d, rec)
        res = evaluate(d)
        self.assertEqual(res["verdict"], "waiting")
        for code in ("P0455", "P0457"):
            self.assertEqual((by_code(res)[code]["verdict"], by_code(res)[code]["reason"]),
                             ("waiting", "codes_unreadable"))

    def test_mode06_fail_after_clear_is_not_held(self):
        d = self.copy("held")
        self.set_fix(d, codes=["P0430"])
        rec = self.scan(d, "scan_2026-12-06_0800")
        rec["codes"] = {"stored": [], "pending": [], "permanent": ["P0430"]}
        self.put_scan(d, rec)  # catalyst bank 2 still 0.547 vs 0.449 (FAIL), after the clear
        r = by_code(evaluate(d))["P0430"]
        self.assertEqual((r["verdict"], r["reason"], r["mode06"]), ("not_held", "mode06_fail", "fail"))
        self.assertIn("0.547", r["text"])

    def test_mode06_unchanged_without_clear_is_stale(self):
        d = self.copy("held")
        self.set_fix(d, codes=["P0430"], cleared=False)
        rec = self.scan(d, "scan_2026-12-06_0800")
        rec["codes"] = {"stored": [], "pending": [], "permanent": ["P0430"]}
        rec["since_clear"] = {"distance_km": 2100.0, "warmups": 75, "minutes": None}  # no clear: counters went up
        self.put_scan(d, rec)
        res = evaluate(d)
        self.assertFalse(res["cleared"]["cleared"])
        r = by_code(res)["P0430"]
        self.assertEqual(r["mode06"], "stale")
        self.assertEqual(r["verdict"], "held")  # was stored at the baseline, gone now, monitor complete
        self.assertEqual(r["reason"], "went_away")
        self.assertIn("no clear detected", r["text"])  # neutral: a clear may have happened unnoticed

    def test_clear_detected_from_counters(self):
        d = self.copy("waiting")
        self.set_fix(d, cleared=False)
        res = evaluate(d)
        self.assertEqual(res["cleared"], {"cleared": True, "how": "counters", "scan": "scan_2026-12-03_0800"})

    def test_cleared_at_after_scan_is_not_fresh(self):
        d = self.copy("waiting")
        self.set_fix(d, cleared=True, cleared_at="2026-12-03T09:00")
        rec = self.scan(d, "scan_2026-12-03_0800")
        rec["since_clear"] = {"distance_km": 2000.0, "warmups": 70, "minutes": None}
        self.put_scan(d, rec)
        self.assertFalse(evaluate(d)["cleared"]["cleared"])

    def test_not_cleared_still_set_is_waiting(self):
        d = self.copy("waiting")
        self.set_fix(d, cleared=False, codes=["P0457"])
        rec = self.scan(d, "scan_2026-12-03_0800")
        rec["codes"]["stored"] = ["P0457"]
        rec["since_clear"] = {"distance_km": 2000.0, "warmups": 70, "minutes": None}
        self.put_scan(d, rec)
        r = by_code(evaluate(d))["P0457"]
        self.assertEqual((r["verdict"], r["reason"]), ("waiting", "not_cleared"))

    def test_continuous_monitor_counts_drives(self):
        d = self.copy("waiting")
        self.set_fix(d, codes=["P0301"])
        self.assertEqual(by_code(evaluate(d))["P0301"]["reason"], "few_drives")  # 1 warm-up since the clear
        self.assertEqual(by_code(evaluate(d, drives=3))["P0301"]["verdict"], "held")
        rec = self.scan(d, "scan_2026-12-03_0800")
        rec["since_clear"]["warmups"] = 4
        self.put_scan(d, rec)
        r = by_code(evaluate(d))["P0301"]
        self.assertEqual((r["verdict"], r["reason"]), ("held", "drives_ok"))

    def test_no_counter(self):
        d = self.copy("waiting")
        self.set_fix(d, codes=["P0301"])
        rec = self.scan(d, "scan_2026-12-03_0800")
        rec["since_clear"] = {"distance_km": None, "warmups": None, "minutes": None}
        self.put_scan(d, rec)
        self.assertEqual(by_code(evaluate(d))["P0301"]["reason"], "no_counter")

    def test_code_back_after_a_clean_scan(self):
        d = self.copy("held")
        rec = self.scan(d, "scan_2026-12-06_0800")
        later = copy.deepcopy(rec)
        later.update(file="scan_2026-12-09_0800", taken_at="2026-12-09T08:00")
        later["codes"]["stored"] = ["P0455"]
        self.put_scan(d, later)
        res = evaluate(d)
        self.assertEqual(by_code(res)["P0455"]["reason"], "back_stored")
        self.assertEqual(evaluate(d, scan_ref="scan_2026-12-06_0800")["verdict"], "held")  # as of the earlier scan

    def test_no_scan_since_repair(self):
        d = self.copy("waiting")
        (d / "scans" / "scan_2026-12-03_0800.json").unlink()
        res = evaluate(d)
        self.assertIsNone(res["latest"])
        self.assertEqual({r["reason"] for r in res["codes"]}, {"no_scan"})
        self.assertEqual({p["code"] for p in res["permanent"]}, {"P0455", "P0430", "P0457"})

    def _set_evap(self, rec, mids, status, value):
        for m in rec["mode06"]:
            if m["mid"] in mids:
                m.update(value=value, min=-8192.0, max=8191.75, status=status)

    def test_purge_pass_alone_is_not_a_leak_pass(self):
        # review #4 round 1: 0x3D purge passing while the 0.090" leak test is NOT RUN must not read as held
        d = self.copy("waiting")
        rec = self.scan(d, "scan_2026-12-03_0800")
        self._set_evap(rec, {0x3D}, "PASS", -1.0)
        self.put_scan(d, rec)
        res = evaluate(d)
        for code in ("P0455", "P0457"):
            r = by_code(res)[code]
            self.assertEqual((r["verdict"], r["reason"], r["mode06"]), ("waiting", "monitor_incomplete", "not_run"))
        self.assertEqual(res["verdict"], "waiting")

    def test_partial_leak_test_is_not_a_pass(self):
        d = self.copy("waiting")
        rec = self.scan(d, "scan_2026-12-03_0800")
        rows = [m for m in rec["mode06"] if m["mid"] == 0x3A]
        rows[0].update(value=-2400.0, min=-8192.0, max=8191.75, status="PASS")  # one of three 0x3A rows ran
        self.put_scan(d, rec)
        r = by_code(evaluate(d))["P0455"]
        self.assertEqual((r["verdict"], r["mode06"]), ("waiting", "partial"))

    def test_own_leak_test_passing_is_held(self):
        d = self.copy("waiting")
        rec = self.scan(d, "scan_2026-12-03_0800")
        self._set_evap(rec, {0x3A}, "PASS", -2400.0)  # every 0.090" row ran and passed; monitor still incomplete
        self.put_scan(d, rec)
        r = by_code(evaluate(d))["P0455"]
        self.assertEqual((r["verdict"], r["reason"], r["mode06"]), ("held", "mode06_pass", "pass"))


class SplitLimitMid(unittest.TestCase):
    """Review round 2: the Fusion reports the 0.090" evap test (0x3A) as two rows with the same value and limits
    [-1992.5, 8191.75] / [-8192, -1992.5]; one of them always reads FAIL. The pair is one test, passing at or
    below -1,992.5 Pa (vacuum reached, per the evap-leak reference)."""

    def test_real_fusion_rows_are_one_failing_test(self):
        from scan_data import load_scan, mode06_tests
        for stem, value in (("scan_2026-11-28_1127", -522.25), ("scan_2026-12-01_1714", -519.0)):
            rec = load_scan(FUSION / "scans" / f"{stem}.json")
            tests = [t for t in mode06_tests(rec) if t["mid"] == 0x3A]
            self.assertEqual(len(tests), 2, stem)  # the split pair + the all-zero row
            split = next(t for t in tests if t["split"])
            self.assertEqual(split["indexes"], [0, 2])
            self.assertEqual((split["value"], split["boundary"], split["status"]), (value, -1992.5, "FAIL"))
            self.assertEqual(next(t for t in tests if not t["split"])["status"], "NOT RUN")
            # other MIDs pass through one row per test
            self.assertEqual(sum(1 for t in mode06_tests(rec) if t["mid"] == 0x22), 1)

    def test_split_pair_passes_when_vacuum_reached(self):
        from scan_data import mode06_tests
        rows = [{"mid": 0x3A, "index": 0, "value": -2400.0, "min": -1992.5, "max": 8191.75, "units": "pascal",
                 "status": "FAIL"},
                {"mid": 0x3A, "index": 1, "value": 0.0, "min": 0.0, "max": 0.0, "units": "pascal", "status": "NOT RUN"},
                {"mid": 0x3A, "index": 2, "value": -2400.0, "min": -8192.0, "max": -1992.5, "units": "pascal",
                 "status": "PASS"}]
        split = next(t for t in mode06_tests({"mode06": rows}) if t["split"])
        self.assertEqual(split["status"], "PASS")

    def test_fusion_split_pass_is_held(self):
        res = evaluate(FIX / "split_pass")
        self.assertEqual(res["verdict"], "held")
        for code in ("P0455", "P0457"):
            r = by_code(res)[code]
            self.assertEqual(r["verdict"], "held")
            self.assertEqual(r["mode06"], "partial")  # pair passed; the all-zero row is still NOT RUN

    def test_fusion_split_fail_is_not_held(self):
        r = by_code(evaluate(FIX / "split_fail"))["P0455"]
        self.assertEqual((r["verdict"], r["reason"], r["mode06"]), ("not_held", "mode06_fail", "fail"))
        self.assertIn("passes at or below -1,992.5", r["text"])

    def test_unrelated_rows_not_merged(self):
        from scan_data import mode06_tests
        rows = [{"mid": 0x3A, "index": 0, "value": -500.0, "min": -1992.5, "max": 8191.75, "units": "pascal",
                 "status": "PASS"},
                {"mid": 0x3A, "index": 1, "value": -400.0, "min": -8192.0, "max": -1992.5, "units": "pascal",
                 "status": "FAIL"}]  # different values: two tests
        self.assertEqual([t["split"] for t in mode06_tests({"mode06": rows})], [False, False])

    def test_split_pair_merged_only_for_evap_mids(self):
        # Synthetic: the same split shape on a MID whose passing side isn't "at or below" (0x01 O2 sensor,
        # 0x3D purge flow passes above its limit, 0x39 unknown) stays two rows, so a real fail can't be read as a
        # pass. The FAIL row stays visible. Only the leak-size tests 0x3A-0x3C merge.
        from scan_data import mode06_tests
        def pair(mid):
            return [{"mid": mid, "index": 0, "value": 50.0, "min": 0.0, "max": 100.0, "units": "x", "status": "PASS"},
                    {"mid": mid, "index": 1, "value": 50.0, "min": 100.0, "max": 200.0, "units": "x",
                     "status": "FAIL"}]
        for mid in (0x01, 0x39, 0x3D):
            tests = mode06_tests({"mode06": pair(mid)})
            self.assertEqual([(t["split"], t["status"]) for t in tests], [(False, "PASS"), (False, "FAIL")], hex(mid))
        for mid in (0x3A, 0x3B, 0x3C):
            tests = mode06_tests({"mode06": pair(mid)})
            self.assertEqual([(t["split"], t["status"]) for t in tests], [(True, "PASS")], hex(mid))


class Monitors(unittest.TestCase):
    def test_code_to_monitor(self):
        cases = {"P0420": ("catalyst", [0x21]), "P0430": ("catalyst", [0x22]), "P0455": ("evap", [0x3A]),
                 "P0457": ("evap", [0x3A]), "P0442": ("evap", [0x3B]), "P0456": ("evap", [0x3C]),
                 "P0441": ("evap", [0x3D]), "P0446": ("evap", [0x39, 0x3A, 0x3B, 0x3C, 0x3D]),
                 "P0135": ("o2_heater", None),
                 "P0136": ("o2", None), "P2195": ("o2", None), "P0401": ("egr_vvt", None),
                 "P0011": ("egr_vvt", None), "P0302": ("misfire", [0xA3]), "P0300": ("misfire", None),
                 "P0310": ("misfire", [0xAB]), "P0312": ("misfire", [0xAD]), "P0301": ("misfire", [0xA2]),
                 "P0316": ("misfire", None),
                 "P0171": ("fuel", [0x81]), "P0174": ("fuel", [0x82]), "P0128": ("thermostat", None),
                 "P0113": ("component", None), "P1000": ("maker", None), "U0100": ("maker", None),
                 "P0411": ("secondary_air", None)}
        for code, (key, mids) in cases.items():
            k, m = fix_check.code_monitor(code)
            self.assertEqual(k, key, code)
            if mids is not None:
                self.assertEqual(m, mids, code)

    def test_every_monitor_has_a_recipe(self):
        for key, m in fix_check.MONITORS.items():
            self.assertTrue(m["recipe"], key)

    def test_recipe_cli(self):
        out = run("recipe", "P0455", "p0430")
        self.assertIn("P0455 → evap monitor", out)
        self.assertIn("P0430 → catalyst monitor", out)
        self.assertIn("0x22", out)


class Writing(Temp):
    def test_start_records_repair_and_repair_log(self):
        d = self.tmp / "car"
        (d / "scans").mkdir(parents=True)
        shutil.copy(FIX / "waiting" / "scans" / "scan_2026-12-01_1714.json", d / "scans")
        out = run("start", str(d), "--codes", "p0455", "P0457", "--odometer", "162300", "--date", "2026-12-02",
                  "--work", "Replaced filler neck", "--cleared", "--parts-cost", "85")
        self.assertIn("evap monitor", out)
        fix = fix_check.load_fixes(d)["fixes"][0]
        self.assertEqual(fix["id"], "2026-12-02_1")
        self.assertEqual(fix["codes"], ["P0455", "P0457"])
        self.assertEqual(fix["odometer"], 162300)
        self.assertEqual(fix["baseline_scan"], "scan_2026-12-01_1714")
        self.assertTrue(fix["cleared"])
        rows = list(csv.DictReader((d / "repair-log.csv").read_text().splitlines()))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["odometer"], "162300")
        self.assertEqual(rows[0]["codes_before"], "P0430 P0457 (perm P0455 P0430 P0457)")
        self.assertEqual(rows[0]["parts_cost"], "85")
        run("start", str(d), "--codes", "P0430", "--odometer", "162310", "--date", "2026-12-02", "--no-log")
        self.assertEqual(fix_check.load_fixes(d)["fixes"][1]["id"], "2026-12-02_2")
        self.assertEqual(len(list(csv.DictReader((d / "repair-log.csv").read_text().splitlines()))), 1)

    def test_apply_updates_profile_and_repair_log_once(self):
        d = self.copy("not_held")
        (d / "profile.md").write_text("# Car\n\n## Current status (2026-12-01)\n- old line\n\n## Open items\n")
        with self.assertRaises(SystemExit):
            run("status", str(d), "--apply")  # needs the odometer
        out = run("status", str(d), "--apply", "--odometer", "162350")
        self.assertIn("repair-log.csv", out)
        prof = (d / "profile.md").read_text()
        self.assertEqual(prof.count(fix_check.MARK_START), 1)
        self.assertIn("P0457 didn't hold", prof)
        self.assertLess(prof.index(fix_check.MARK_START), prof.index("- old line"))
        rows = list(csv.DictReader((d / "repair-log.csv").read_text().splitlines()))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["date"], "2026-12-04")
        self.assertIn("P0457 didn't hold", rows[0]["codes_after"])
        fix = fix_check.load_fixes(d)["fixes"][0]
        self.assertEqual(fix["decided"], {"P0457": "not_held"})
        self.assertEqual(fix["status"], "open")  # P0455 still waiting
        run("status", str(d), "--apply", "--odometer", "162350")
        self.assertEqual(len(list(csv.DictReader((d / "repair-log.csv").read_text().splitlines()))), 1)
        self.assertEqual((d / "profile.md").read_text().count(fix_check.MARK_START), 1)

    def test_apply_closes_held_fix(self):
        d = self.copy("held")
        run("status", str(d), "--apply", "--odometer", "162480")
        fix = fix_check.load_fixes(d)["fixes"][0]
        self.assertEqual(fix["status"], "held")
        self.assertEqual(fix["checks"][-1]["codes"], {"P0455": "held", "P0457": "held"})
        self.assertIn("## Current status", (d / "profile.md").read_text())  # created when missing

    def test_json(self):
        res = json.loads(run("status", str(FIX / "held"), "--json"))
        self.assertEqual(res["schema"], 1)
        self.assertEqual(res["verdict"], "held")
        self.assertEqual(res["post_scans"], ["scan_2026-12-06_0800"])


class FusionReference(Temp):
    """The real Fusion clear (2026-12-01, no repair): nothing since, so every code waits on its monitor and all three
    permanent codes stay with the reason."""

    def test_fusion_clear(self):
        d = self.tmp / "fusion"
        shutil.copytree(FUSION / "scans", d / "scans")
        run("start", str(d), "--codes", "P0430", "P0455", "P0457", "--odometer", "162205", "--date", "2026-12-01",
            "--baseline", "scan_2026-12-01_1714", "--cleared", "--no-log")
        res = evaluate(d)
        self.assertEqual(res["baseline"], "scan_2026-12-01_1714")
        self.assertEqual(res["verdict"], "waiting")
        self.assertEqual({r["monitor"] for r in res["codes"]}, {"catalyst", "evap"})
        self.assertEqual({p["code"] for p in res["permanent"]}, {"P0455", "P0430", "P0457"})


if __name__ == "__main__":
    unittest.main()
