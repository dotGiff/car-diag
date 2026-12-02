"""EVAP verdicts from saved scans (tools/evap_check.py): Mode 06 judged per real test, not per row.

Run: python -m unittest discover -s tests
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import evap_check as ec  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
SCAN = FUSION / "scans" / "scan_2026-12-01_1714.md"  # real: 0.090" test (MID 0x3A) at -519 Pa, rows 0 and 2


class FusionSplitPair(unittest.TestCase):
    """The Fusion reports the 0.090" test as two rows with one value and limits [-1992.5, 8191.75] and
    [-8192, -1992.5]. Row by row, one always fails. As one test it passes at or below -1,992.5 Pa."""

    def test_real_rows_read_fail(self):
        rows = ec.evap_rows(SCAN)
        gross = [r for r in rows if r["mid"] == 0x3A]
        self.assertEqual([(r["index"], r["value"], r["status"]) for r in gross],
                         [(0, -519.0, "PASS"), (1, 0.0, "NOT RUN"), (2, -519.0, "FAIL")])  # as the car sent them
        tests = [t for t in ec.evap_tests(rows) if t["mid"] == 0x3A]
        self.assertEqual([(t["rows"], t["split"], t["status"]) for t in tests],
                         [([0, 2], True, "FAIL"), ([1], False, "NOT RUN")])
        self.assertEqual((tests[0]["min"], tests[0]["max"], tests[0]["boundary"]), (-8192.0, -1992.5, -1992.5))
        self.assertEqual(ec.mid_verdict(ec.evap_tests(rows))[0x3A], "FAIL")
        self.assertIn("0.090\" test reached 26% of the vacuum it needs (-519 of -1992.5 Pa)",
                      ec.interpret(ec.evap_tests(rows)))

    def test_same_rows_at_2400_pa_read_pass(self):
        # The real scan with the 0.090" value set to -2400 Pa (vacuum reached): row 0 now "fails" its
        # [-1992.5, 8191.75] limits, row 2 passes. As one test it is a PASS, so no leak verdict.
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / SCAN.name
            p.write_text(SCAN.read_text(encoding="utf-8").replace("val=-519.0 pascal", "val=-2400.0 pascal"),
                         encoding="utf-8")
            rows = ec.evap_rows(p)
            self.assertEqual([r["status"] for r in rows if r["mid"] == 0x3A], ["FAIL", "NOT RUN", "PASS"])
            tests = ec.evap_tests(rows)
            self.assertEqual(next(t for t in tests if t["mid"] == 0x3A and t["split"])["status"], "PASS")
            self.assertEqual(ec.mid_verdict(tests)[0x3A], "PASS")
            self.assertTrue(ec.interpret(tests).startswith("Evap tests that ran pass (0.090\""))

    def test_scan_report_uses_tests(self):
        r = ec.scan_report(FUSION, SCAN)
        self.assertEqual(r["mode06_verdict"]['0.090" leak'], "FAIL")
        self.assertEqual(sum(1 for t in r["mode06_evap"] if t["mid"] == 0x3A), 2)       # pair + all-zero row
        self.assertEqual(sum(1 for t in r["mode06_evap_rows"] if t["mid"] == 0x3A), 3)  # raw rows kept

    def test_monitor_report_reads_the_test(self):
        r = ec.monitor_report(FUSION)
        self.assertEqual([s["gross_090"] for s in r["scans"]], ["FAIL", "FAIL"])
        self.assertEqual([s["gross_090_values"] for s in r["scans"]], [[-522.25], [-519.0]])


class ScorecardEvapCheck(unittest.TestCase):
    """scorecard fill-obd's evap check judges the same real tests (from the scan's structured record)."""

    def evap(self, value):
        import scorecard
        from scan_data import load_scan
        rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
        for r in rec["mode06"]:
            if r["mid"] == 0x3A and r["status"] != "NOT RUN":
                r["value"] = value
        scan = scorecard.parse_scan(SCAN)
        scan["record"] = rec
        sc = {"vehicle": {}, "listing": {}, "checks": [scorecard.new_check(r) for r in scorecard.STANDARD_CHECKS]}
        scorecard.apply_scan(sc, scan, 2)
        return scorecard.check_map(sc)["evap"]

    def test_real_fusion_fails(self):
        c = self.evap(-519.0)
        self.assertEqual((c["status"], c["value"]), ("fail", "0.090\" fail"))

    def test_vacuum_reached_is_not_a_fail(self):
        c = self.evap(-2400.0)  # pair passes; the evap monitor is still incomplete on this scan
        self.assertEqual((c["status"], c["value"]), ("pending", "incomplete"))



try:
    import obd  # noqa: F401
    import serial  # noqa: F401
    HAVE_OBD = True
except ImportError:
    HAVE_OBD = False


class Qty:
    """Stand-in for a python-OBD pint quantity: .magnitude and .units."""
    def __init__(self, v, units="pascal"):
        self.magnitude, self.units = v, units


class FakeTest:
    """Stand-in for a python-OBD MonitorTest (synthetic values)."""
    def __init__(self, tid, v, lo, hi):
        self.tid, self.value, self.min, self.max = tid, Qty(v), Qty(lo), Qty(hi)


@unittest.skipUnless(HAVE_OBD, "needs the repo venv (python-OBD, pyserial)")
class ObdToolEvapLines(unittest.TestCase):
    """obd_tool scan's EVAP summary: a 0.090" split pair at -2400 Pa is one PASS line; NOT RUN stays a line."""

    def test_pair_at_2400_is_one_pass_line(self):
        import obd_tool
        import scan_data as sd
        rec = sd.new_scan("2026-12-02_0900")
        evap = []
        for t in (FakeTest(0x80, -2400.0, -1992.5, 8191.75), FakeTest(0x81, 0.0, 0.0, 0.0),
                  FakeTest(0x82, -2400.0, -8192.0, -1992.5)):
            row = sd.add_mode06(rec, 0x3A, 'EVAP Monitor (0.090")', t.tid, "Unknown", t.value, t.min, t.max)
            evap.append((0x3A, row["index"], t, row["status"]))
        self.assertEqual([e[3] for e in evap], ["FAIL", "NOT RUN", "PASS"])  # row by row, one "fails"
        lines = obd_tool.evap_lines(rec, evap)
        self.assertEqual(len(lines), 2)
        self.assertIn("TID 80  -2400 pascal", lines[0])
        self.assertTrue(lines[0].endswith("passes at or below -1992.5 (TIDs 80+82: one test, split limits)  PASS"))
        self.assertTrue(lines[1].endswith("TID 81  0 pascal (+0.00 inH2O)  limits 0 to 0  NOT RUN"))


if __name__ == "__main__":
    unittest.main()


def fusion_copy(t, extra_scans=(), extra_repair_rows=()):
    """Copy the Fusion example to t; extra_scans = [(stamp, rpm, coolant, warmups, km)] made from the 12-01 scan."""
    import re
    import shutil
    d = Path(t) / "car"
    shutil.copytree(FUSION, d)
    text = SCAN.read_text(encoding="utf-8")
    for stamp, rpm, cool, wu, km in extra_scans:
        x = text.replace("# Scan 2026-12-01_1714", f"# Scan {stamp}")
        x = re.sub(r"(Engine RPM\s+)[\d.]+", lambda m: m.group(1) + str(rpm), x) if rpm is not None else \
            re.sub(r".*Engine RPM.*\n", "", x)
        x = re.sub(r"(Engine Coolant Temperature\s+)[\d.]+", lambda m: m.group(1) + str(cool), x)
        x = re.sub(r"(warm-ups since codes cleared )[\d.]+", lambda m: m.group(1) + str(wu), x)
        x = re.sub(r"(Distance traveled since codes cleared )[\d.]+", lambda m: m.group(1) + str(km), x)
        (d / "scans" / f"scan_{stamp}.md").write_text(x, encoding="utf-8")
    if extra_repair_rows:
        with (d / "repair-log.csv").open("a", encoding="utf-8") as fh:
            for row in extra_repair_rows:
                fh.write(row + "\n")
    return d


def cold_drive_log(d, start="08:05", cool=18, iat=15, minutes=20):
    """A synthetic obd_log drive on 2026-12-02 starting at `start` with a consistent cold engine."""
    h, m = map(int, start.split(":"))
    lines = ["t_s,wall,rpm,coolant_C,iat_C,fuel_level_pct"]
    for i in range(minutes + 1):
        mm = h * 60 + m + i
        lines.append(f"{i * 60},{mm // 60:02d}:{mm % 60:02d}:00,{800 + i},{cool + 3 * i},{iat},45")
    (d / "logs" / "2026-12-02_cold_drive.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


class KeyOnScanKeepsSoak(unittest.TestCase):
    """Issue #62: the standard key-on scan right before the logger isn't a run; it must not reset the soak.
    Only when the data agrees: RPM 0, the log that follows (within 20 min) starts at the scan's coolant, and
    that coolant is within cold_check.SOAK_GAP of the intake air. Otherwise the scan counts, as before."""

    def soak(self, stamp, rpm, cool, log=None):
        with tempfile.TemporaryDirectory() as t:
            d = fusion_copy(t, [(stamp, rpm, cool, 68.0, 1951.0)])
            if log is not None:
                cold_drive_log(d, **log)
            r = ec.monitor_report(d)
        name = "2026-12-02_cold_drive.csv" if log is not None else "2026-12-01_test_drive.csv"
        drive = next(x for x in r["logs"] if x["log"] == name)
        return drive["soak_before_h_est"], any("soak before the last logged drive" in b for b in r["blockers"])

    def test_cold_key_on_scan_does_not_end_soak(self):
        # last activity: the 12-01 drive ended 17:14; scan 08:00, logger 08:05 at the same cold coolant
        self.assertEqual(self.soak("2026-12-02_0800", 0, 18, {"cool": 18, "iat": 15}), (14.8, False))

    def test_scan_cold_but_log_starts_warm_counts(self):
        # Fusion 12-01 drive starts at coolant 71 °C: a 24 °C scan 4 min before it doesn't add up
        self.assertEqual(self.soak("2026-12-01_1630", 0, 24), (0.1, True))

    def test_coolant_far_from_intake_air_counts(self):
        for cool in (5, 33):   # intake air 23 °C: 18 below or 10 above is not a soaked engine
            self.assertEqual(self.soak("2026-12-02_0800", 0, cool, {"cool": cool, "iat": 23}), (0.1, True), cool)

    def test_long_lead_counts(self):
        self.assertEqual(self.soak("2026-12-02_0730", 0, 18, {"cool": 18, "iat": 15}), (0.6, True))

    def test_engine_off_but_hot_scan_still_counts(self):
        self.assertEqual(self.soak("2026-12-02_0800", 0, 85, {"cool": 85, "iat": 15}), (0.1, True))

    def test_heat_soaked_engine_counts(self):
        # coolant near intake air but warm (hot day / heat-soaked): not a cold engine (cold_check.COLD_MAX)
        for cool, iat in ((75, 68), (60, 54)):
            self.assertEqual(self.soak("2026-12-02_0800", 0, cool, {"cool": cool, "iat": iat}), (0.1, True), cool)

    def test_running_or_unknown_rpm_still_counts(self):
        for rpm in (700, None):
            self.assertEqual(self.soak("2026-12-02_0800", rpm, 18, {"cool": 18, "iat": 15}), (0.1, True), rpm)


class SameDayClear(unittest.TestCase):
    """Issue #63: the repair log has dates only. A same-day scan whose since-clear counters dropped shows the
    clear came before it; without that evidence a same-day clear still counts as after the scan."""
    CLEAR = '2026-12-01,162205,"Codes cleared (Mode 04)","","",0,""'

    def run_monitor(self, wu, km, rows=()):
        with tempfile.TemporaryDirectory() as t:
            d = fusion_copy(t, [("2026-12-01_2000", 0, 40, wu, km)], rows)
            return ec.monitor_report(d), ec.scan_report(d, d / "scans" / "scan_2026-12-01_2000.md")

    def test_counters_dropped_clear_is_before_the_scan(self):
        r, sr = self.run_monitor(0.0, 0.0)
        self.assertEqual(r["clears_in_repair_log_since_latest_scan"], [])
        self.assertNotIn("cleared since", r["headline"])
        self.assertFalse(any("after the latest scan" in b for b in r["blockers"]))
        self.assertEqual(sr["clears_on_or_after_scan"], [])

    def test_no_drop_keeps_the_clear_after(self):
        r, sr = self.run_monitor(68.0, 1951.0)
        self.assertIn("cleared since", r["headline"])
        self.assertEqual(len(sr["clears_on_or_after_scan"]), 1)

    def test_two_clears_that_day_stay_ambiguous(self):
        r, _ = self.run_monitor(0.0, 0.0, [self.CLEAR])
        self.assertIn("cleared since", r["headline"])

    def test_later_clear_after_a_new_scan_still_counts(self):
        # review repro: a 12-03 scan whose drop is explained by the 12-01 clear, then a clear on 12-03
        with tempfile.TemporaryDirectory() as t:
            d = fusion_copy(t, [("2026-12-03_0900", 0, 40, 3.0, 50.0)],
                            ['2026-12-03,162400,"Codes cleared (Mode 04) after scan","","",0,""'])
            r = ec.monitor_report(d)
            sr = ec.scan_report(d, d / "scans" / "scan_2026-12-03_0900.md")
        self.assertIn("cleared since", r["headline"])
        self.assertEqual([c[0] for c in r["clears_in_repair_log_since_latest_scan"]], ["2026-12-03"])
        self.assertEqual([c[0] for c in sr["clears_on_or_after_scan"]], ["2026-12-03"])

    def test_unlogged_clear_drop_does_not_hide_a_later_logged_clear(self):
        # 12-02 68 warm-ups → 12-03 3 warm-ups: an unlogged clear; the logged 12-03 clear came after the scan
        with tempfile.TemporaryDirectory() as t:
            d = fusion_copy(t, [("2026-12-02_0900", 700, 90, 68.0, 1951.0), ("2026-12-03_0900", 0, 40, 3.0, 50.0)],
                            ['2026-12-03,162400,"Codes cleared (Mode 04)","","",0,""'])
            r = ec.monitor_report(d)
        self.assertIn("codes were cleared since", r["headline"])

    def test_fusion_clear_after_hot_scan_still_reported(self):
        r = ec.monitor_report(FUSION)
        self.assertIn("cleared since", r["headline"])


class RepairLogClearWording(unittest.TestCase):
    """Review: a repair-log row is "cleared" (marker, or done wording with no intent/negation in its clause),
    "maybe" (mentions a clear some other way: quoted, never read as "not cleared"), or nothing."""

    def test_three_way(self):
        for txt in ("No leak codes cleared", "No CEL codes cleared", "Codes cleared (Mode 04) at owner request",
                    "Cleared codes after repair; not driven yet", "cleared P0455 (not P0456)",
                    "Replaced purge valve - no leak found, cleared", "ran obd_tool clear --yes",
                    "Codes erased (Mode 04)", "[clear] after cap swap", "[maint:clear]"):
            self.assertEqual(ec.clear_kind(txt), "cleared", txt)
        for txt in ("recommended clearing codes", "will clear tomorrow", "to be cleared after drive",
                    "should clear codes next visit", "plan: clear codes", "clear pending owner OK",
                    "haven't cleared codes", "not cleared", "no change (not cleared)", "no clear",
                    "no codes cleared", "owner declined to clear", "unclear if cleared", "left codes uncleared",
                    "Mode 04 clear", "reset codes", "No codes returned after clear", "scheduled clear later"):
            self.assertEqual(ec.clear_kind(txt), "maybe", txt)
        for txt in ("", "Oil change", "Cleaned MAF; codes still present", "Replaced gas cap"):
            self.assertIsNone(ec.clear_kind(txt), txt)

    def test_maybe_row_is_ambiguous_in_monitor_and_scan(self):
        with tempfile.TemporaryDirectory() as t:
            d = fusion_copy(t, [("2026-12-03_0900", 0, 40, 70.0, 2000.0)],
                            ['2026-12-03,162400,"Recommended clearing codes after the drive","P0455","",0,""'])
            r = ec.monitor_report(d)
            sr = ec.scan_report(d, d / "scans" / "scan_2026-12-03_0900.md")
        self.assertIn("may have been reset since (possible clear, check: "
                      "'Recommended clearing codes after the drive')", r["headline"])
        self.assertEqual(r["clears_in_repair_log_since_latest_scan"], [])
        self.assertEqual(len(r["possible_clears_in_repair_log_since_latest_scan"]), 1)
        self.assertTrue(any(b.startswith("Possible clear, check:") for b in r["blockers"]))
        self.assertEqual(len(sr["possible_clears_on_or_after_scan"]), 1)

    def test_negated_wording(self):
        for txt in ("not cleared", "no change (not cleared)", "Codes not yet cleared", "declined clear",
                    "didn't clear codes", "never cleared", ""):
            self.assertFalse(ec.says_cleared(txt), txt)
        for txt in ("Codes cleared (Mode 04) at owner request", "Cleared codes", "clear --yes after repair",
                    "not driven; codes cleared", "Replaced cap, cleared codes"):
            self.assertTrue(ec.says_cleared(txt), txt)

    def test_fusion_rows(self):
        self.assertEqual([c[0] for c in ec.clears_from_repair_log(FUSION)], ["2026-12-01"])

    def test_not_cleared_row_is_no_confident_clear(self):
        with tempfile.TemporaryDirectory() as t:
            d = fusion_copy(t, [("2026-12-03_0900", 0, 40, 70.0, 2000.0)],
                            ['2026-12-03,162400,"Diagnostic only","P0455","not cleared",0,""'])
            r = ec.monitor_report(d)
        self.assertNotIn("codes were cleared since", r["headline"])
        self.assertIn("may have been reset since", r["headline"])   # quoted for the reader, never dropped
        self.assertEqual(r["clears_in_repair_log_since_latest_scan"], [])
