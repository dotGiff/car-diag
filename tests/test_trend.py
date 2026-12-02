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

    def test_flags_catalyst_overall_and_idle_trim_last_step(self):
        # bank 1 idle trim: hand-entered +44% (Oct) → +25.7 (Nov 28) → +40.7 (Dec 1): steady overall, worse lately
        self.assertEqual(self.res["flags"], ["mode06:0x22:0", "mode06:0x3A:0", "idle_trim_b1"])
        self.assertEqual(self.m["mode06:0x22:0"]["flag_reason"], "overall")
        # evap 0.090" test: steady at about -520 Pa, a real FAIL (never reached -1992.5 Pa) both times
        self.assertEqual(self.m["mode06:0x3A:0"]["flag_reason"], "scan_fail")
        idle = self.m["idle_trim_b1"]
        self.assertEqual((idle["change"]["verdict"], idle["change"]["last_step"], idle["flag_reason"]),
                         ("steady", "worse", "last_step"))

    def test_text_output(self):
        out = trend.render_text(self.res)
        self.assertIn(">> WORSE: 0.379 → 0.547 (limit 0.449)", out)
        self.assertIn("Flagged (getting worse or failing): Catalyst Monitor Bank 2, EVAP Monitor (0.090\"), "
                      "Warm-idle fuel trim, bank 1", out)
        self.assertIn("EVAP Monitor (0.090\") (Mode 06 MID 0x3A, results 0+2, one test, pascal)", out)
        self.assertIn(">> FAIL (scan), steady: -522 → -519", out)
        self.assertIn(">> WORSE since the last reading: +25.7% → +40.7%", out)

    def test_evap_split_pair_is_one_real_test(self):
        # The Fusion reports the 0.090" test as rows 0 and 2 (same value, limits [-1992.5, 8191.75] and
        # [-8192, -1992.5]). One measure, judged on the passing range: -519 Pa never reached -1992.5, a real FAIL.
        self.assertNotIn("mode06:0x3A:2", self.m)
        m = self.m["mode06:0x3A:0"]
        self.assertEqual((m["split"], m["indexes"]), (True, [0, 2]))
        self.assertEqual((m["limit"]["min"], m["limit"]["max"]), (-8192.0, -1992.5))
        self.assertEqual(m["limit"]["active"], {"min": None, "max": -1992.5})
        self.assertEqual([p["status"] for p in m["points"]], ["fail", "fail"])
        self.assertAlmostEqual(m["points"][-1]["headroom"], -1992.5 - -519.0)
        self.assertEqual(m["better"], "lower")
        self.assertFalse(self.m["mode06:0x22:0"]["split"])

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
        self.assertEqual(self.m["mode06:0xA1:0"]["change"]["verdict"], "moving")   # 0 → 5 of 32: far from limit
        self.assertFalse(self.m["mode06:0xA1:0"]["flag"])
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


def measure(mid, index, units, lo, hi, values, name=None, statuses=None, uas=None, signed=None):
    m = trend.new_measure(mid, index, name, units)
    for i, v in enumerate(values):
        m["points"].append({"date": f"2026-0{i + 1}-01", "value": v, "min": lo, "max": hi, "source": "scan",
                            "file": None, "samples": None, "note": None,
                            "status": statuses[i] if statuses else None, "_uas": uas, "_signed": signed})
    return trend.finish(m)


class ReviewRound4(unittest.TestCase):
    """Signedness comes from the scan's unit/scaling ID when it recorded one; the unit name is only a guess."""

    def test_mode06_uas_from_raw_reply(self):
        import scan_data as sd
        data = [0x46, 0x3A, 0x80, 0xFE, 0xFD, 0xF6, 0xF8, 0x36, 0x7F, 0xFF,
                0x3A, 0x81, 0x0A, 0, 0, 0, 0, 0, 0, 0xAA]    # trailing partial byte ignored
        self.assertEqual(sd.mode06_uas(bytearray(data)), {0x80: 0xFE, 0x81: 0x0A})
        rec = sd.new_scan("2026-12-02_0900")
        row = sd.add_mode06(rec, 0x3A, "x", 0x80, "Unknown", -522.5, -2000.0, 8191.75, units="pascal", uas=0xFE)
        self.assertEqual((row["uas"], row["signed"]), (0xFE, True))
        row = sd.add_mode06(rec, 0x01, "x", 0x01, "Unknown", 450.0, 0.0, 7995.27, units="millivolt", uas=0x0A)
        self.assertEqual((row["uas"], row["signed"]), (0x0A, False))
        row = sd.add_mode06(rec, 0x01, "x", 0x02, "Unknown", 450.0, 0.0, 7995.27, units="millivolt")
        self.assertNotIn("uas", row)

    def test_signed_millivolt_closing_on_zero_is_flagged(self):
        m = measure(0x01, 1, "millivolt", 0.0, 1000.0, [500, 250, 20], uas=0x8A)
        self.assertEqual((m["uas"], m["signed"]), (0x8A, True))
        self.assertEqual((m["limit"]["zero_floor"], m["limit"]["zero_floor_basis"]), (False, "scan"))
        self.assertEqual((m["better"], m["change"]["verdict"], m["flag"]), ("inside", "worse", True))

    def test_unsigned_millivolt_still_a_floor(self):
        m = measure(0x01, 1, "millivolt", 0.0, 1000.0, [500, 250, 20], uas=0x0A)
        self.assertEqual((m["limit"]["zero_floor"], m["limit"]["zero_floor_basis"]), (True, "scan"))
        self.assertEqual((m["better"], m["change"]["verdict"], m["flag"]), ("lower", "better", False))
        m = measure(0x01, 1, "millivolt", 0.0, 1000.0, [500, 250, 20], signed=False)
        self.assertEqual((m["limit"]["zero_floor"], m["limit"]["zero_floor_basis"]), (True, "scan"))

    def test_uas_0x39_percent_can_go_negative(self):
        m = measure(0x81, 0, "percent", 0.0, 50.0, [30, 5], uas=0x39)
        self.assertEqual((m["signed"], m["limit"]["zero_floor"]), (False, False))

    def test_no_uas_falls_back_to_unit_guess(self):
        m = measure(0x01, 1, "millivolt", 0.0, 1000.0, [500, 250, 20])
        self.assertEqual((m["uas"], m["signed"]), (None, None))
        self.assertEqual((m["limit"]["zero_floor"], m["limit"]["zero_floor_basis"]), (True, "unit_guess"))
        res, _ = build(FUSION)   # example scans were converted from markdown: no uas recorded
        cat = by_id(res)["mode06:0x22:0"]
        self.assertEqual((cat["limit"]["zero_floor_basis"], cat["uas"]), ("unit_guess", None))
        self.assertTrue(all("_uas" not in p for p in cat["points"]))


class ReviewRound3(unittest.TestCase):
    """A Mode 06 min of 0 is a real limit for signed units; a scan FAIL is never hidden or contradicted."""

    def text(self, m):
        return trend.render_text({"vehicle": "x", "sources": {"scans": [], "logs": [], "history": []},
                                  "measures": [m]})

    def test_signed_pressure_crossing_zero_with_placeholder_max(self):
        m = measure(0x3B, 0, "pascal", 0.0, 8191.75, [120, -40], statuses=["pass", "fail"])
        self.assertFalse(m["limit"]["zero_floor"])
        self.assertEqual(m["limit"]["active"], {"min": 0.0, "max": None})
        self.assertEqual((m["better"], m["change"]["verdict"], m["change"]["crossed"], m["flag"]),
                         ("higher", "worse", True, True))
        out = self.text(m)
        self.assertIn(">> WORSE: 120 → -40.0, now outside the limit", out)
        self.assertNotIn("steady and inside", out)

    def test_signed_pressure_real_max(self):
        m = measure(0x3B, 0, "pascal", 0.0, 500.0, [100, -20], statuses=["pass", "fail"])
        self.assertEqual((m["better"], m["change"]["verdict"], m["flag"]), ("inside", "worse", True))
        self.assertNotIn("better:", self.text(m))

    def test_signed_mv_per_s(self):
        m = measure(0x02, 2, "millivolt / second", 0.0, 20000.0, [300, -50], statuses=["pass", "fail"])
        self.assertEqual((m["change"]["verdict"], m["flag"]), ("worse", True))

    def test_reading_below_zero_makes_zero_real_even_for_unsigned_unit(self):
        m = measure(0x30, 0, "percent", 0.0, 10.0, [2, -1], statuses=["pass", "fail"])
        self.assertFalse(m["limit"]["zero_floor"])
        self.assertEqual(m["limit"]["active"]["min"], 0.0)

    def test_unsigned_min_zero_still_a_floor(self):
        m = measure(0x22, 0, "ratio", 0.0, 0.44921875, [0.30, 0.10])
        self.assertTrue(m["limit"]["zero_floor"])
        self.assertEqual((m["limit"]["active"], m["better"], m["change"]["verdict"]),
                         ({"min": None, "max": 0.44921875}, "lower", "better"))

    def test_scan_fail_always_flagged_and_shown(self):
        # no limit to judge against (signed min placeholder, max placeholder), but the scan says FAIL
        m = measure(0x3D, 0, "pascal", -8192.0, 8191.75, [10, 12], statuses=["pass", "fail"])
        self.assertEqual((m["change"]["verdict"], m["flag"], m["flag_reason"]), ("no limit", True, "scan_fail"))
        self.assertTrue(trend.interesting(m))
        out = self.text(m)
        self.assertIn(">> FAIL (scan)", out)
        self.assertIn("the scan marks it FAIL", out)
        self.assertNotIn("more Mode 06 results", out)


class ReviewRound1(unittest.TestCase):
    def test_placeholder_bounds(self):
        for b in (65535.0, -8192.0, 8191.75, 7995.2699999999995, 1.9988175):
            self.assertTrue(trend.is_placeholder(b), b)
        for b in (0.0, 0.44921875, 372.0, -1992.5, 17.32, 3.8, None):
            self.assertFalse(trend.is_placeholder(b), b)
        self.assertEqual(trend.active_limits("fail", -8192.0, -1992.5), (None, -1992.5))
        self.assertEqual(trend.active_limits("fail", -996.25, 8191.75), (-996.25, None))

    def test_misfire_count_climb_flags(self):
        m = measure(0xA3, 0, "count", 0.0, 65535.0, [0, 22, 3000], "Misfire Cylinder 2 Data")
        self.assertEqual(m["limit"]["active"], {"min": None, "max": None})
        self.assertEqual((m["limit"]["rule"], m["better"]), ("count_rise", "lower"))
        self.assertIn("[no limit; judged on count rise, 10+ counts = worse]",
                      trend.render_text({"vehicle": "x", "sources": {"scans": [], "logs": [], "history": []},
                                         "measures": [m]}))
        self.assertEqual((m["change"]["verdict"], m["change"]["last_step"], m["flag"]), ("worse", "worse", True))
        m = measure(0xA3, 0, "count", 0.0, 65535.0, [0, 3, 2])
        self.assertEqual((m["change"]["verdict"], m["flag"]), ("steady", False))

    def test_evap_one_real_side(self):
        # 0.090" leak test: must pull below -1992.5 Pa; -8192 is the encoding floor
        m = measure(0x3A, 2, "pascal", -8192.0, -1992.5, [-2600, -2000])
        self.assertEqual(m["limit"]["active"], {"min": None, "max": -1992.5})
        self.assertEqual((m["limit"]["min"], m["limit"]["rule"]), (-8192.0, "headroom"))  # raw kept
        self.assertEqual((m["better"], m["change"]["verdict"], m["flag"]), ("lower", "worse", True))

    def test_active_limits_in_json(self):
        cat = measure(0x22, 0, "ratio", 0.0, 0.44921875, [0.3])
        self.assertEqual(cat["limit"]["active"], {"min": None, "max": 0.44921875})   # 0 floor is not a limit
        o2 = measure(0x01, 0, "ampere", 1.62, 3.8, [2.8])
        self.assertEqual((o2["limit"]["active"], o2["better"]), ({"min": 1.62, "max": 3.8}, "inside"))
        pct = measure(0xA1, 0, "percent", 0.0, 1.9988175, [0.1, 0.5])   # placeholder max, not a count
        self.assertEqual((pct["limit"]["rule"], pct["better"], pct["change"]["verdict"]), ("none", None, "no limit"))
        res, _ = build(FUSION)
        idle = by_id(res)["idle_trim_b1"]
        self.assertEqual((idle["limit"]["active"], idle["limit"]["rule"]), ({"min": -10.0, "max": 10.0}, "headroom"))

    def test_moving_is_its_own_verdict(self):
        m = measure(0x22, 0, "ratio", 0.0, 0.44921875, [0.05, 0.22])
        self.assertEqual((m["change"]["verdict"], m["flag"], m["flag_reason"]), ("moving", False, None))
        m = measure(0x22, 0, "ratio", 0.0, 0.44921875, [0.05, 0.40])
        self.assertEqual((m["change"]["verdict"], m["flag"]), ("worse", True))

    def test_history_with_bom(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "history.csv").write_bytes(
                "\ufeffdate,measure,value,min,max,source,note\n2026-01-01,mode06:0x22,0.3,0,0.449,x,\n".encode("utf-8"))
            res, warnings = build(t)
            self.assertEqual(warnings, [])
            self.assertEqual(by_id(res)["mode06:0x22:0"]["points"][0]["value"], 0.3)

    def test_nan_values_skipped(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "logs").mkdir()
            rows = "".join(f"{i},700,{'nan' if i % 2 else 10},5,5,5,90,0,14.0\n" for i in range(80))
            (d / "logs" / "2026-01-01_idle.csv").write_text(
                "t_s,rpm,stft1_pct,ltft1_pct,stft2_pct,ltft2_pct,coolant_C,speed_kph,module_V\n" + rows)
            (d / "history.csv").write_text("date,measure,value,min,max,source,note\n2026-01-01,idle_trim_b2,nan,,,,\n")
            res, warnings = build(d)
            self.assertEqual(len(warnings), 1)
            m = by_id(res)
            self.assertEqual(m["idle_trim_b1"]["points"][0]["value"], 15.0)
            self.assertIn("<svg", trend.render_svg(res))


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
                  "change", "flag", "flag_reason"):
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


class SweepI(unittest.TestCase):
    """Issues #58 (round real limits read as placeholders) and #59 (a same-day NOT RUN re-scan erased a reading)."""

    def test_round_limits_are_real(self):
        for b in (8.0, 16.0, 50.0, 100.0, 128.0, 200.0, 256.0, 300.0, 600.0, 6000.0, 20000.0):
            self.assertFalse(trend.is_placeholder(b), b)
            self.assertFalse(trend.is_placeholder(b, 0x10), b)
        self.assertTrue(trend.is_placeholder(65535.0, 0x10))
        self.assertTrue(trend.is_placeholder(65535 * 0.001526, 0x30))
        self.assertFalse(trend.is_placeholder(7995.27, 0x10))      # 0x0A's end, not this test's
        self.assertTrue(trend.is_placeholder(7995.27, 0x0A))
        self.assertTrue(trend.is_placeholder(-8192.0, 0xFE))
        self.assertFalse(trend.is_placeholder(-8192.0, 0x0A))

    def test_o2_ms_closing_on_round_limit_is_flagged(self):
        for uas in (0x10, None):
            m = measure(0x01, 1, "millisecond", 0.0, 100.0, [40, 70, 98], uas=uas)
            self.assertEqual(m["limit"]["active"], {"min": None, "max": 100.0})
            self.assertEqual((m["change"]["verdict"], m["flag"]), ("worse", True), uas)

    def test_not_run_rescan_keeps_the_days_reading(self):
        import scan_data as sd
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "scans").mkdir()
            for stamp, v in (("2026-11-01_0900", 0.20), ("2026-12-01_0900", 0.43), ("2026-12-01_1100", 0.0)):
                rec = sd.new_scan(stamp)
                hi = 0.449 if v else 0.0
                sd.add_mode06(rec, 0x21, "Catalyst Monitor Bank 1", 0x80, None, v, 0.0, hi, units="ratio")
                sd.save(rec, d / "scans" / f"scan_{stamp}.json")
            res, _ = build(d)
            cat = by_id(res)["mode06:0x21:0"]
            self.assertEqual([(p["date"], p["value"]) for p in cat["points"]],
                             [("2026-11-01", 0.20), ("2026-12-01", 0.43)])
            self.assertTrue(cat["flag"])
            self.assertEqual(res["sources"]["scans"], ["scan_2026-11-01_0900", "scan_2026-12-01_0900"])
