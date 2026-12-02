"""Trends across sessions (tools/trend.py).

Run: python -m unittest discover -s tests

Fixture tests/fixtures/trend/car is synthetic (not real data): three scans (two on one day), two obd_log CSVs
with a cold idle, a warm idle and a cruise, and slow PIDs (coolant, speed, volts) on every 4th row only, like
obd_log, so the windows only come out right when they are forward-filled. The acceptance test runs on the
real Fusion example in examples/.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import trend  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "trend" / "car"
FUSION = ROOT / "examples" / "2012-ford-fusion"


def build(d):
    warnings = []
    return trend.build(d, warn=warnings.append), warnings


def by_id(res):
    return {m["id"]: m for m in res["measures"]}


class FusionAcceptance(unittest.TestCase):
    """Issue #3: on the Fusion example, bank 2 catalyst is reported worsening 0.379 → 0.547 vs 0.449."""

    def setUp(self):
        self.res, _ = build(FUSION)
        self.m = by_id(self.res)

    def test_catalyst_bank2_worse(self):
        cat = self.m["mode06:0x22:0"]
        self.assertEqual([p["date"] for p in cat["points"]], ["2026-10-24", "2026-10-28", "2026-11-28", "2026-12-01"])
        self.assertAlmostEqual(cat["change"]["first"], 0.379, places=3)
        self.assertAlmostEqual(cat["change"]["latest"], 0.547, places=3)
        self.assertAlmostEqual(cat["limit"]["max"], 0.449, places=3)
        self.assertEqual(cat["change"]["verdict"], "worse")
        self.assertTrue(cat["change"]["crossed"])
        self.assertIn("mode06:0x22:0", self.res["flags"])
        self.assertEqual([p["source"] for p in cat["points"]], ["history", "history", "scan", "scan"])

    def test_bank1_catalyst_not_flagged(self):
        self.assertFalse(self.m["mode06:0x21:0"]["flag"])

    def test_only_catalyst_flagged(self):
        self.assertEqual(self.res["flags"], ["mode06:0x22:0"])

    def test_text_output(self):
        out = trend.render_text(self.res)
        self.assertIn(">> WORSE: 0.379 → 0.547 (limit 0.449)", out)
        self.assertIn("Flagged (moved toward the limit): Catalyst Monitor Bank 2", out)

    def test_log_measures_match_scorecard(self):
        # scorecard fill-obd graded the 12-01 drive: idle +40.7/+26.2, cruise +5.1/-0.5, λ 1.010/1.007
        pt = lambda i: next(p for p in self.m[i]["points"] if p["date"] == "2026-12-01")["value"]
        self.assertEqual((pt("idle_trim_b1"), pt("idle_trim_b2")), (40.7, 26.2))
        self.assertEqual((pt("cruise_trim_b1"), pt("cruise_trim_b2")), (5.1, -0.5))
        self.assertEqual((pt("cruise_lambda_b1"), pt("cruise_lambda_b2")), (1.01, 1.007))


class Windows(unittest.TestCase):
    def setUp(self):
        self.res, self.warnings = build(FIX)
        self.m = by_id(self.res)

    def test_forward_fill_and_no_mixing(self):
        idle = self.m["idle_trim_b1"]["points"][0]
        cruise = self.m["cruise_trim_b1"]["points"][0]
        self.assertEqual((idle["value"], idle["samples"]), (20.0, 60))     # cold idle (+30%) left out
        self.assertEqual((cruise["value"], cruise["samples"]), (2.0, 100))  # every cruise row, not 1 in 4
        self.assertEqual(self.m["cruise_lambda_b1"]["points"][0]["value"], 1.0)
        self.assertEqual(self.m["charging_volts"]["points"][0]["value"], 14.2)

    def test_idle_trim_worse(self):
        c = self.m["idle_trim_b1"]["change"]
        self.assertEqual((c["first"], c["latest"], c["verdict"]), (20.0, 35.0, "worse"))
        self.assertEqual(self.m["idle_trim_b2"]["change"]["verdict"], "steady")

    def test_logs_without_speed_add_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "logs").mkdir()
            (Path(t) / "logs" / "2026-01-01_leak_hunt.csv").write_text(
                "t_s,rpm,maf_gps,stft1,lam1\n" + "".join(f"{i},700,3,20,1.1\n" for i in range(100)))
            res, _ = build(t)
            self.assertEqual(res["measures"], [])


class Mode06AndHistory(unittest.TestCase):
    def setUp(self):
        self.res, self.warnings = build(FIX)
        self.m = by_id(self.res)

    def test_last_scan_of_day_and_scan_beats_history(self):
        pts = self.m["mode06:0x21:0"]["points"]
        self.assertEqual([(p["date"], p["value"], p["source"]) for p in pts],
                         [("2025-12-01", 0.05, "history"), ("2026-01-05", 0.10, "scan"), ("2026-02-01", 0.30, "scan")])
        self.assertEqual(pts[0]["max"], 0.449)  # history row borrowed the scan's limits

    def test_flags(self):
        self.assertEqual(self.res["flags"], ["mode06:0x21:0", "idle_trim_b1"])
        self.assertEqual(self.m["mode06:0xA1:0"]["change"]["verdict"], "steady")   # 0 → 5 of 32: far from limit
        self.assertEqual(self.m["mode06:0xA1:1"]["change"]["verdict"], "context")  # a temperature
        self.assertNotIn("mode06:0x3C:0", self.m)                                    # NOT RUN everywhere

    def test_bad_history_line_warned(self):
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("line 4", self.warnings[0])

    def test_parse_id(self):
        self.assertEqual(trend.parse_id("mode06:0x22"), "mode06:0x22:0")
        self.assertEqual(trend.parse_id("mode06:22:1"), "mode06:0x22:1")
        self.assertEqual(trend.parse_id("idle_trim_b2"), "idle_trim_b2")
        self.assertIsNone(trend.parse_id("bogus"))

    def test_verdict_rules(self):
        self.assertEqual(trend.verdict(0.1, -0.01, 0.5), ("worse", True))   # crossed, however small
        self.assertEqual(trend.verdict(0.3, 0.1, 0.1), ("worse", False))
        self.assertEqual(trend.verdict(-0.1, 0.0, 0.5), ("better", False))  # came back inside
        self.assertEqual(trend.verdict(0.3, 0.25, 0.1), ("steady", False))


class Cli(unittest.TestCase):
    def run_main(self, *args):
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            trend.main([str(FUSION), *args])
        return buf.getvalue()

    def test_json_contract(self):
        res = json.loads(self.run_main("--json", "--measure", "catalyst"))
        self.assertEqual(res["schema"], 1)
        self.assertEqual(set(res), {"schema", "vehicle", "generated_at", "sources", "flags", "measures"})
        self.assertEqual([m["id"] for m in res["measures"]], ["mode06:0x21:0", "mode06:0x22:0"])
        m = res["measures"][1]
        for k in ("id", "name", "kind", "units", "mid", "index", "tid", "bank", "limit", "better", "points",
                  "change", "flag"):
            self.assertIn(k, m)
        self.assertEqual((m["bank"], m["better"], m["limit"]["kind"]), (2, "lower", "fail"))
        for k in ("date", "value", "min", "max", "status", "headroom", "source", "file", "samples", "note"):
            self.assertIn(k, m["points"][0])

    def test_chart_svg_and_html(self):
        with tempfile.TemporaryDirectory() as t:
            for name in ("trend.svg", "trend.html"):
                out = Path(t) / name
                self.run_main("--chart", str(out))
                text = out.read_text(encoding="utf-8")
                self.assertIn("<svg", text)
                self.assertIn("Catalyst (Mode 06, lower is better)", text)
                self.assertIn("Warm-idle fuel trim", text)
            self.assertIn("<table>", (Path(t) / "trend.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
