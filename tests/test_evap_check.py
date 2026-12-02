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
