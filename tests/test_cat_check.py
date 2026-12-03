"""cat_check: catalyst verdict per bank, O2 switching, and the misfire / lean gate, offline.

Real data: examples/2012-ford-fusion (scans with Mode 06 0x21/0x22, test B log with the known vacuum leak,
cruise and test-drive logs with wideband upstream and narrowband downstream O2).
Synthetic data: lean_check's test B fixtures (normal, rich), misfire's scan fixtures, and small cruise CSVs
written by this file (narrowband upstream and downstream, made up to hit each O2 verdict).
"""
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import cat_check as cc  # noqa: E402
import parts  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
LEAN_FIX = ROOT / "tests" / "fixtures" / "lean_check"
MIS_FIX = ROOT / "tests" / "fixtures" / "misfire"


def fusion_copy(tmp, name="2012-ford-fusion", test_b="normal.csv", test_b_name="2026-11-01_0900_warm_idle_2500.csv"):
    """The Fusion in a temp vehicle dir with its test B log swapped for a lean_check fixture, under a dated name
    (before both Fusion scans, so both catalyst fails count). Returns (dir, test B path). The .md scan twins
    are dropped so tests can edit the JSONs."""
    d = Path(tmp) / name
    shutil.copytree(FUSION, d)
    for f in (d / "logs").glob("*2500*.csv"):
        f.unlink()
    for f in (d / "scans").glob("scan_*.md"):
        f.unlink()
    tb = d / "logs" / test_b_name
    shutil.copy(LEAN_FIX / test_b, tb)
    # A key-on scan from before test B, bank 2 at another value: the 11-28 and 12-01 fails are then provably new
    # runs (a first fail with nothing earlier to compare is only the baseline).
    rec = json.loads((FUSION / "scans" / "scan_2026-11-28_1127.json").read_text(encoding="utf-8"))
    rec.update(file="scan_2026-10-20_0900", taken_at="2026-10-20T09:00")
    for x in rec["mode06"]:
        if x.get("mid") == 0x22:
            x["value"] = 0.40
    (d / "scans" / "scan_2026-10-20_0900.json").write_text(json.dumps(rec), encoding="utf-8")
    return d, tb


def edit_newest_scan(d, fn):
    f = sorted((Path(d) / "scans").glob("scan_*.json"))[-1]
    rec = json.loads(f.read_text(encoding="utf-8"))
    fn(rec)
    f.write_text(json.dumps(rec), encoding="utf-8")


def bank(r, b, key="banks"):
    return next(x for x in r[key] if x["bank"] == b)


class FusionAcceptance(unittest.TestCase):
    """Issue #7: bank 2 failing, converter blocked by the known vacuum leak."""

    @classmethod
    def setUpClass(cls):
        cls.r = cc.analyse(FUSION)

    def test_bank2_failing_bank1_ok(self):
        self.assertEqual(bank(self.r, 2)["verdict"], "failing")
        self.assertEqual(bank(self.r, 1)["verdict"], "ok")
        self.assertIn("front bank", bank(self.r, 2)["position"])
        self.assertTrue(self.r["summary"].startswith("Bank 2 converter failing"))

    def test_mode06_now_from_mode06_tests(self):
        m = bank(self.r, 2, "mode06")
        self.assertEqual(m["status"], "FAIL")
        self.assertAlmostEqual(m["value"], 0.547, places=3)
        self.assertAlmostEqual(m["limit"], 0.449, places=3)
        self.assertEqual(bank(self.r, 1, "mode06")["status"], "PASS")

    def test_trend_and_headroom(self):
        t2, t1 = bank(self.r, 2, "trend"), bank(self.r, 1, "trend")
        self.assertEqual(t2["id"], "mode06:0x22:0")
        self.assertEqual(t2["verdict"], "worse")
        self.assertTrue(t2["flag"])
        self.assertEqual(t2["used_pct"], 122)
        self.assertLess(t2["headroom"], 0)
        self.assertEqual([p["date"] for p in t2["points"]][0], "2026-10-24")  # history.csv counts
        self.assertEqual(t1["verdict"], "steady")
        self.assertGreater(t1["headroom"], 0.3)

    def test_o2_switching_bank2_not_storing(self):
        o2 = self.r["o2"]
        self.assertEqual(o2["log"], "2026-12-01_test_drive.csv")  # newest log with cruise and downstream O2
        self.assertGreater(o2["cruise_s"], 600)
        b1, b2 = bank(o2, 1), bank(o2, 2)
        self.assertEqual(b1["upstream"]["kind"], "wideband")
        self.assertEqual(b1["verdict"], "ok")
        self.assertEqual(b2["verdict"], "not_storing")
        self.assertLess(b1["ratio"], cc.RATIO_WEAK)
        self.assertGreaterEqual(b2["ratio"], cc.RATIO_FAIL)
        self.assertEqual(o2["compare"]["bank"], 2)

    def test_gate_blocks_on_vacuum_leak(self):
        g = self.r["gate"]
        self.assertFalse(g["clear"])
        self.assertEqual(g["misfire"]["status"], "clear")
        self.assertEqual(g["lean"]["pattern"], "vacuum_leak")
        self.assertEqual(g["lean"]["status"], "blocked")
        self.assertEqual(g["fix_first"], "/lean-vacuum")
        self.assertEqual(g["order"], ["lean"])

    def test_no_converter_recommendation(self):
        cv = self.r["converter"]
        self.assertFalse(cv["recommend"])
        self.assertEqual(cv["banks"], [2])
        self.assertIn("NOT YET", cv["text"])
        self.assertIn("vacuum leak", cv["text"])
        self.assertIsNone(cv["dealer"])
        self.assertIn("/lean-vacuum", self.r["next"])

    def test_text_output(self):
        txt = cc.render(self.r)
        for s in ("Bank 2 (front bank): 0.547 vs limit 0.449", "not storing oxygen", "Lean running: NOT clear",
                  "Converter: NOT YET", "Next:", "After that:"):
            self.assertIn(s, txt)

    def test_cruise_log_2026_11_28_agrees(self):
        o2 = cc.o2_switching(FUSION / "logs" / "2026-11-28_cruise.csv")
        self.assertEqual(bank(o2, 2)["verdict"], "not_storing")
        self.assertEqual(bank(o2, 1)["verdict"], "ok")
        # passenger marks: steady from 12:04:29 to 12:12:19 (7.8 min)
        self.assertAlmostEqual(o2["cruise_s"] / 60, 7.6, delta=0.6)


class GateClear(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_normal_test_b_clears_gate_and_names_location(self):
        d, tb = fusion_copy(self.tmp)
        r = cc.analyse(d)  # the newest *2500* log: the dated normal copy
        self.assertEqual(r["gate"]["test_b"], str(tb))
        self.assertEqual(r["gate"]["since"], "2026-11-01T09:00")
        self.assertTrue(r["gate"]["clear"], r["gate"]["reasons"])
        cv = r["converter"]
        self.assertTrue(cv["recommend"])
        self.assertEqual(cv["location_kind"], "manifold")
        self.assertIn("exhaust manifold", cv["location"])
        self.assertIn("dealer-only", cv["dealer"])
        self.assertIn("CARB", cv["dealer"])  # the profile's CARB line
        self.assertIn("front bank", cv["text"])
        self.assertEqual(cv["confirmed_fails"][2], 2)  # 11-28 (0.578) and 12-01 (0.547): two runs
        self.assertIn("/parts", r["next"])
        txt = cc.render(r)
        self.assertIn("Where: The front catalytic converters are built into the exhaust manifolds.", txt)

    def test_rich_blocks_and_routes_to_check_engine(self):
        r = cc.analyse(FUSION, test_b=LEAN_FIX / "rich.csv")
        self.assertFalse(r["gate"]["clear"])
        self.assertEqual(r["gate"]["fix_first"], "/check-engine")
        self.assertFalse(r["converter"]["recommend"])


class GateLambdaLean(unittest.TestCase):
    """#40 / #41: a bank lean on λ, or one with no trims under load, never opens the converter gate."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def edited(self, fn):
        out = self.tmp / "edited.csv"
        with open(LEAN_FIX / "normal.csv", newline="") as f, out.open("w", newline="") as g:
            rd = csv.DictReader(f)
            w = csv.DictWriter(g, rd.fieldnames)
            w.writeheader()
            for row in rd:
                fn(row)
                w.writerow(row)
        return out

    def test_bank2_lean_on_lambda_blocks_converter(self):
        tb = self.edited(lambda row: row.update(b2s1_lambda=1.09))
        d, _ = fusion_copy(self.tmp / "car", test_b=tb)   # dated: only lean can block
        r = cc.analyse(d)
        self.assertFalse(r["gate"]["clear"])
        self.assertEqual(r["gate"]["fix_first"], "/lean-vacuum")
        self.assertFalse(r["converter"]["recommend"])
        self.assertEqual(r["gate"]["lean"]["pattern"], "lambda_only_lean")
        self.assertIn("exhaust leak ahead of the sensor", r["converter"]["text"])

    def test_commanded_enrichment_blind_lambda_blocks_converter_and_parts(self):
        # review r2: every λ row filtered (commanded λ 0.95) must not read as a clean normal
        tb = self.edited_extra(lambda row: row.update(fuel_sys=2, cmd_lambda=0.95, b2s1_lambda=1.09))
        d, tbd = fusion_copy(self.tmp / "car", test_b=tb)
        r = cc.analyse(d)
        self.assertFalse(r["gate"]["clear"])
        self.assertEqual(r["gate"]["fix_first"], "/lean-vacuum")
        self.assertFalse(parts.gate(d, "bank 2 catalytic converter", trims=str(tbd))["open"])

    def test_open_loop_inconclusive_blocks_converter_and_parts(self):
        tb = self.edited_extra(lambda row: row.update(fuel_sys=4))
        d, tbd = fusion_copy(self.tmp / "car", test_b=tb)
        r = cc.analyse(d)
        self.assertEqual(r["gate"]["lean"]["pattern"], "inconclusive")
        self.assertFalse(r["gate"]["clear"])
        self.assertFalse(r["converter"]["recommend"])
        self.assertFalse(parts.gate(d, "bank 2 catalytic converter", trims=str(tbd))["open"])
        g = parts.gate(d, "intake manifold gasket", confirmed=["spray hit at the intake gasket, repeat and taped"],
                       trims=str(tbd))
        self.assertFalse(g["open"])
        self.assertTrue([x for x in g["reasons"] if "inconclusive" in x], g["reasons"])

    def edited_extra(self, fn):
        out = self.tmp / "edited_extra.csv"
        with open(LEAN_FIX / "normal.csv", newline="") as f, out.open("w", newline="") as g:
            rd = csv.DictReader(f)
            w = csv.DictWriter(g, list(rd.fieldnames) + ["fuel_sys", "cmd_lambda"])
            w.writeheader()
            for row in rd:
                fn(row)
                w.writerow(row)
        return out

    def test_bank2_dead_wideband_whole_hold_blocks_converter(self):
        tb = self.edited(lambda row: row.update(b2s1_lambda=0.0) if 120 <= float(row["t_s"]) < 180 else None)
        d, _ = fusion_copy(self.tmp / "car", test_b=tb)   # dated: only lean can block
        r = cc.analyse(d)       # used to crash in lean_check (#41)
        self.assertFalse(r["gate"]["clear"])
        self.assertFalse(r["converter"]["recommend"])


class GateExtraBlocks(unittest.TestCase):
    """Round 1 review: things that made a false 'replace' on both tools."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def both(self, d, tb=None):
        import parts
        r = cc.analyse(d, test_b=tb)
        g = parts.gate(d, "bank 2 catalytic converter", trims=str(tb) if tb else None)
        return r, g

    def test_undated_test_b_blocks(self):
        d, _ = fusion_copy(self.tmp)
        r, g = self.both(d, LEAN_FIX / "normal.csv")  # no date in the name
        self.assertEqual(r["gate"]["lean"]["pattern"], "normal")
        self.assertFalse(r["gate"]["clear"])
        self.assertEqual(r["gate"]["since"], "")
        self.assertTrue(any("can't tell when test B ran: name it YYYY-MM-DD_HHMM_" in x
                            for x in r["gate"]["reasons"]), r["gate"]["reasons"])
        self.assertFalse(r["converter"]["recommend"])
        self.assertFalse(g["open"])
        self.assertIn("Can't tell when test B ran", cc.render(r))
        self.assertIn("dated log name", r["next"])

    def test_lean_codes_on_newest_scan_block_despite_normal_test_b(self):
        d, _ = fusion_copy(self.tmp)
        edit_newest_scan(d, lambda rec: rec["codes"]["stored"].extend(["P0171", "P0174"]))
        r, g = self.both(d)
        self.assertEqual(r["gate"]["lean"]["pattern"], "normal")
        self.assertFalse(r["gate"]["clear"])
        self.assertEqual(r["gate"]["fix_first"], "/lean-vacuum")
        self.assertTrue(any("P0171, P0174" in x for x in r["gate"]["reasons"]), r["gate"]["reasons"])
        self.assertFalse(r["converter"]["recommend"])
        self.assertFalse(g["open"])

    def test_rich_code_routes_to_check_engine(self):
        d, _ = fusion_copy(self.tmp)
        edit_newest_scan(d, lambda rec: rec["codes"]["pending"].append("P0172"))
        r, g = self.both(d)
        self.assertEqual(r["gate"]["fix_first"], "/check-engine")
        self.assertIn("rich", cc.blocker(r["gate"]))
        self.assertFalse(r["converter"]["recommend"])
        self.assertFalse(g["open"])

    def test_split_tids_any_failing_fails_the_bank(self):
        """MID 0x22 with two TIDs: 0x81 passes, 0x82 fails -> bank 2 fails, readout shows TID 0x82."""
        d, _ = fusion_copy(self.tmp)

        def split(rec):
            rows = [x for x in rec["mode06"] if x.get("mid") != 0x22]
            rows += [{"mid": 0x22, "tid": 0x81, "value": 0.30, "min": None, "max": 0.449, "status": "PASS"},
                     {"mid": 0x22, "tid": 0x82, "value": 0.547, "min": None, "max": 0.449, "status": "FAIL"}]
            rec["mode06"] = rows
        edit_newest_scan(d, split)
        r = cc.analyse(d)
        m = bank(r, 2, "mode06")
        self.assertEqual((m["status"], m["tid"]), ("FAIL", 0x82))
        self.assertAlmostEqual(m["value"], 0.547, places=3)
        self.assertEqual(bank(r, 2)["verdict"], "failing")
        self.assertIn("TID 0x82", cc.render(r))

    def test_split_tids_one_trend_row_per_bank_with_status_now(self):
        """Review PR #31 (4773177014): MID 0x22 reporting two TIDs (rows index 0 and 1) gave two bank 2 trend rows,
        and the trend lines hid the newest scan's FAIL. One row per bank (the TID mid_result picks), status shown."""
        d, _ = fusion_copy(self.tmp)

        def split(rec):
            rows = [x for x in rec["mode06"] if x.get("mid") != 0x22]
            rows += [{"mid": 0x22, "index": 0, "tid": 0x81, "value": 0.30, "min": 0.0, "max": 0.449, "status": "PASS"},
                     {"mid": 0x22, "index": 1, "tid": 0x82, "value": 0.547, "min": 0.0, "max": 0.449, "status": "FAIL"}]
            rec["mode06"] = rows
        edit_newest_scan(d, split)
        r = cc.analyse(d)
        rows = [t for t in r["trend"] if t["bank"] == 2]
        self.assertEqual([t["id"] for t in rows], ["mode06:0x22:1"])
        m06 = cc.render(r).split("O2 switching")[0].splitlines()
        lines = [x for x in m06 if x.startswith("  Bank 2 (front bank): ")]
        self.assertEqual(len(lines), 1)
        self.assertIn("FAIL", lines[0])
        self.assertIn("TID 0x82", lines[0])

    def test_trend_without_limit_has_no_none_percent(self):
        """Review PR #31 (4773177005): a trend row with no active limit printed '= None% of the limit'."""
        r = cc.analyse(FUSION)
        for t in r["trend"]:
            t.update(limit=None, used_pct=None, headroom=None)
        txt = cc.render(r)
        self.assertNotIn("None%", txt)
        self.assertNotIn("% of the limit", txt.split("O2 switching")[0])
        self.assertIn("Bank 2 (front bank): 0.547 vs limit ?", txt)


class RepeatFails(unittest.TestCase):
    def test_round3_probe4_run_minutes_dont_open_either_tool(self):
        """probe4: the pre-fix 0x22 value repeated on three scans after test B (11-29 12:00), each with since-clear
        minutes (engine run time) and rising warm-ups. Must be NOT YET on cat_check and blocked on /parts."""
        import parts
        tmp = Path(tempfile.mkdtemp())
        try:
            cases = {
                "runtime": [("scan_2026-12-01_1714", "2026-12-01T17:14", 62, 2000),
                            ("scan_2026-12-02_0900", "2026-12-02T09:00", 63, 2040),
                            ("scan_2026-12-03_0900", "2026-12-03T09:00", 64, 2080)],
                "zero": [("scan_2026-12-01_1714", "2026-12-01T17:14", 62, 0.0),
                         ("scan_2026-12-02_0900", "2026-12-02T09:00", 63, 0.0),
                         ("scan_2026-12-03_0900", "2026-12-03T09:00", 64, 0.0)],
                "samesess": [("scan_2026-12-01_1700", "2026-12-01T17:00", 62, 5),
                             ("scan_2026-12-01_1730", "2026-12-01T17:30", 62, 8),
                             ("scan_2026-12-02_0900", "2026-12-02T09:00", 63, 30)],
                "runtime_real": [("scan_2026-12-01_1714", "2026-12-01T17:14", 62, 640),
                                 ("scan_2026-12-02_0900", "2026-12-02T09:00", 63, 680),
                                 ("scan_2026-12-03_0900", "2026-12-03T09:00", 64, 720)],
            }
            for tag, rows in cases.items():
                d = tmp / tag
                shutil.copytree(FUSION, d)
                (d / "logs" / "2026-11-28_warm_idle_2500.csv").unlink()
                shutil.copy(LEAN_FIX / "normal.csv", d / "logs" / "2026-11-29_1200_warm_idle_2500.csv")
                old = json.loads((d / "scans" / "scan_2026-11-28_1127.json").read_text(encoding="utf-8"))
                oldv = next(x["value"] for x in old["mode06"] if x["mid"] == 0x22)
                base = json.loads((d / "scans" / "scan_2026-12-01_1714.json").read_text(encoding="utf-8"))
                for f in ("scan_2026-12-01_1714.json", "scan_2026-12-01_1714.md"):
                    (d / "scans" / f).unlink()
                for name, ts, wu, mins in rows:
                    j = json.loads(json.dumps(base))
                    for x in j["mode06"]:
                        if x["mid"] == 0x22:
                            x["value"] = oldv
                    j.update(file=name, taken_at=ts)
                    j["since_clear"].update(warmups=wu, minutes=mins)
                    (d / "scans" / f"{name}.json").write_text(json.dumps(j), encoding="utf-8")
                r = cc.analyse(d)
                self.assertTrue(r["gate"]["clear"], (tag, r["gate"]["reasons"]))
                self.assertFalse(r["converter"]["recommend"], tag)
                self.assertEqual(r["converter"]["confirmed_fails"][2], 0, tag)
                self.assertFalse(parts.gate(d, "bank 2 catalytic converter")["open"], tag)
        finally:
            shutil.rmtree(tmp)

    def test_round2_repro_first_fail_after_test_b_is_baseline(self):
        """Normal test B at 11:00 on 11-28, no earlier scan: the 11:27 fail may predate the fix, so only 12-01
        (a new value) counts -> NOT YET on both tools."""
        import parts
        tmp = Path(tempfile.mkdtemp())
        try:
            d = tmp / "2012-ford-fusion"
            shutil.copytree(FUSION, d)
            for f in (d / "logs").glob("*2500*.csv"):
                f.unlink()
            tb = d / "logs" / "2026-11-28_1100_warm_idle_2500.csv"
            shutil.copy(LEAN_FIX / "normal.csv", tb)
            r = cc.analyse(d)
            self.assertTrue(r["gate"]["clear"], r["gate"]["reasons"])
            self.assertFalse(r["converter"]["recommend"])
            self.assertEqual(r["converter"]["confirmed_fails"][2], 1)
            self.assertFalse(parts.gate(d, "bank 2 catalytic converter")["open"])
        finally:
            shutil.rmtree(tmp)

    def test_gate_clear_but_one_run_since_test_b_is_not_yet(self):
        """/parts' repeat-fail rule: a test B dated after the 11-28 scan leaves only the 12-01 fail."""
        tmp = Path(tempfile.mkdtemp())
        try:
            tb = tmp / "2026-11-30_1200_warm_idle_2500.csv"
            shutil.copy(LEAN_FIX / "normal.csv", tb)
            r = cc.analyse(FUSION, test_b=tb)
            self.assertTrue(r["gate"]["clear"])
            cv = r["converter"]
            self.assertFalse(cv["recommend"])
            self.assertEqual(cv["confirmed_fails"][2], 1)
            self.assertIn("NOT YET", cv["text"])
            self.assertIn("needs 2 separate runs", cv["text"])
            self.assertIn("Confirm it", r["next"])
        finally:
            shutil.rmtree(tmp)


class GateMisfire(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def car(self, fixture):
        d = self.tmp / fixture
        shutil.copytree(MIS_FIX / fixture, d)
        return d

    def test_single_misfire_and_no_test_b_misfire_first(self):
        g, _ = cc.gate(self.car("one_cylinder"))
        self.assertFalse(g["clear"])
        self.assertEqual(g["misfire"]["status"], "blocked")
        self.assertEqual(g["lean"]["pattern"], "not_tested")
        self.assertEqual(g["order"], ["misfire", "lean"])
        self.assertEqual(g["fix_first"], "/misfire")
        self.assertEqual(cc.blocker(g), "Fix the misfire")

    def test_spread_misfire_goes_lean_first(self):
        g, _ = cc.gate(self.car("spread"))
        self.assertEqual(g["misfire"]["route"], "/lean-vacuum")
        self.assertEqual(g["order"], ["lean", "misfire"])
        self.assertEqual(g["fix_first"], "/lean-vacuum")

    def test_no_scan_blocks(self):
        d = self.tmp / "empty"
        d.mkdir()
        m = cc.gate(d)[0]["misfire"]
        self.assertEqual(m["status"], "blocked")
        self.assertEqual(m["route"], "/misfire")


def write_cruise(path, minutes=5.0, up=True, down="steady", hz=2.0, mph=60):
    """Synthetic narrowband cruise log. Upstream switches every second (0.1 <-> 0.8 V); downstream is steady
    at 0.7 V, follows upstream ('switching'), or sits at 0.05 V ('low')."""
    cols = ["t_s", "wall", "rpm", "speed_kph", "coolant_C", "o2_b1s2_V", "o2_b2s2_V"]
    if up:
        cols += ["o2_b1s1_V", "o2_b2s1_V"]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        n = int(minutes * 60 * hz)
        for i in range(n):
            t = i / hz
            hi = int(t) % 2 == 0
            u = 0.8 if hi else 0.1
            d1 = 0.7
            d2 = {"steady": 0.7, "switching": u, "low": 0.05}[down]
            row = [round(t, 2), "12:00:00", 2000, round(mph * 1.609344), 90, d1, d2]
            if up:
                row += [u, u]
            w.writerow(row)


class O2Switching(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_crossings_dead_band(self):
        self.assertEqual(cc.crossings([0.1, 0.8, 0.1, 0.8], 0.45, 0.05), 3)
        self.assertEqual(cc.crossings([0.42, 0.48, 0.43, 0.47], 0.45, 0.05), 0)  # noise inside the band
        self.assertEqual(cc.crossings([0.3, 0.46, 0.6, None, 0.2], 0.45, 0.05), 2)

    def test_narrowband_steady_vs_switching(self):
        p = self.tmp / "cruise.csv"
        write_cruise(p, down="switching")
        o2 = cc.o2_switching(p)
        b1, b2 = bank(o2, 1), bank(o2, 2)
        self.assertEqual(b1["upstream"]["kind"], "narrowband")
        self.assertEqual(b1["verdict"], "ok")
        self.assertEqual(b1["downstream"]["crossings"], 0)
        self.assertEqual(b2["verdict"], "not_storing")
        self.assertAlmostEqual(b2["ratio"], 1.0, places=1)
        self.assertEqual(o2["compare"]["bank"], 2)

    def test_stuck_low_is_not_a_converter_verdict(self):
        p = self.tmp / "cruise.csv"
        write_cruise(p, down="low")
        self.assertEqual(bank(cc.o2_switching(p), 2)["verdict"], "stuck_low")

    def test_no_upstream_only_compares_banks(self):
        p = self.tmp / "cruise.csv"
        write_cruise(p, up=False)
        o2 = cc.o2_switching(p)
        self.assertEqual(bank(o2, 1)["verdict"], "no_upstream")
        self.assertIsNone(bank(o2, 1)["ratio"])

    def test_too_short_and_too_slow(self):
        p = self.tmp / "short.csv"
        write_cruise(p, minutes=1.0, down="switching")
        o2 = cc.o2_switching(p)
        self.assertEqual(bank(o2, 2)["verdict"], "too_short")
        self.assertIn("steady cruise", o2["note"])
        p2 = self.tmp / "slow.csv"
        write_cruise(p2, mph=30, down="switching")
        self.assertEqual(cc.o2_switching(p2)["cruise_s"], 0)

    def test_pick_cruise_log_skips_logs_without_cruise(self):
        (self.tmp / "logs").mkdir()
        write_cruise(self.tmp / "logs" / "2026-01-01_cruise.csv")
        write_cruise(self.tmp / "logs" / "2026-01-02_idle.csv", mph=0)
        self.assertEqual(cc.pick_cruise_log(self.tmp).name, "2026-01-01_cruise.csv")


class Verdicts(unittest.TestCase):
    def test_mode06_pass_and_o2_bad_is_weak_not_failing(self):
        scan = {"m06": [{"bank": 1, "mid": 0x21, "value": 0.1, "limit": 0.45, "status": "PASS", "used_pct": 22}],
                "codes": {"stored": [], "pending": [], "permanent": []}}
        o2 = {"banks": [{"bank": 1, "ratio": 0.9, "verdict": "not_storing"}]}
        self.assertEqual(cc.bank_verdicts(scan, [], o2, {})[0]["verdict"], "weak")

    def test_near_limit_is_weak(self):
        scan = {"m06": [{"bank": 1, "mid": 0x21, "value": 0.4, "limit": 0.45, "status": "PASS", "used_pct": 89}],
                "codes": {"stored": [], "pending": [], "permanent": []}}
        self.assertEqual(cc.bank_verdicts(scan, [], None, {})[0]["verdict"], "weak")

    def test_code_and_o2_without_mode06_is_failing(self):
        scan = {"m06": [], "codes": {"stored": ["P0420"], "pending": [], "permanent": []}}
        o2 = {"banks": [{"bank": 1, "ratio": 0.9, "verdict": "not_storing"}]}
        self.assertEqual(cc.bank_verdicts(scan, [], o2, {})[0]["verdict"], "failing")

    def test_cat_bank(self):
        self.assertEqual(cc.cat_bank("P0420"), 1)
        self.assertEqual(cc.cat_bank("P0430"), 2)
        self.assertEqual(cc.cat_bank("P0434"), 2)
        self.assertIsNone(cc.cat_bank("P0455"))


class Profile(unittest.TestCase):
    def test_fusion_positions_and_location(self):
        text = (FUSION / "profile.md").read_text(encoding="utf-8")
        pos = cc.bank_positions(text)
        self.assertTrue(pos[2].startswith("front bank"))
        self.assertTrue(pos[1].startswith("rear bank"))
        lines = cc.converter_lines(text)
        self.assertEqual(lines, ["The front catalytic converters are built into the exhaust manifolds."])
        self.assertEqual(cc.location_kind(lines), "manifold")

    def test_own_dealer_line_wins_and_underbody(self):
        text = "## Engine facts\n- Catalytic converter: underbody, behind the flex pipe. Aftermarket direct-fit at parts stores.\n"
        lines = cc.converter_lines(text)
        self.assertEqual(cc.location_kind(lines), "underbody")
        self.assertIn("Aftermarket direct-fit at parts stores", cc.dealer_note(lines, text, "underbody"))

    def test_status_lines_are_not_location(self):
        text = "- **Bank 2 catalytic converter is failing on its own** (manifold). Don't buy one yet.\n"
        self.assertEqual(cc.converter_lines(text), [])


def no_data_car(tmp):
    """The Fusion with its per-cylinder misfire rows removed: /misfire says no_data (ruled out, low
    confidence), which a converter must not accept."""
    d = tmp / "2012-ford-fusion"
    shutil.copytree(FUSION, d)
    for f in (d / "scans").glob("scan_*.json"):
        rec = json.loads(f.read_text(encoding="utf-8"))
        rec["mode06"] = [r for r in rec["mode06"] if not (r.get("mid") or 0) >= 0xA1]
        f.write_text(json.dumps(rec), encoding="utf-8")
    for f in (d / "scans").glob("scan_*.md"):
        f.unlink()
    return d


class AgreesWithParts(unittest.TestCase):
    """One converter gate: cat_check and /parts must give the same open/blocked answer on the same data."""

    def test_same_answer(self):
        import parts
        tmp = Path(tempfile.mkdtemp())
        try:
            dated, dated_tb = fusion_copy(tmp, "dated")
            nd = no_data_car(tmp)
            nd_tb = nd / "logs" / "2026-11-01_0900_warm_idle_2500.csv"
            shutil.copy(LEAN_FIX / "normal.csv", nd_tb)
            cases = [  # (name, vehicle dir, test B log or None, expected open)
                ("fusion: vacuum leak", FUSION, None, False),
                ("rich test B", FUSION, LEAN_FIX / "rich.csv", False),
                ("normal test B, dated", dated, dated_tb, True),
                ("normal test B, undated", dated, LEAN_FIX / "normal.csv", False),
                ("no_data misfire", nd, nd_tb, False),
            ]
            for name, d, tb, want in cases:
                r = cc.analyse(d, test_b=tb)
                g = parts.gate(d, "bank 2 catalytic converter", trims=str(tb) if tb else None)
                self.assertEqual(r["converter"]["recommend"], want, (name, r["converter"]["text"]))
                self.assertEqual(g["open"], want, (name, g["reasons"]))
                self.assertEqual(r["converter"]["recommend"], g["open"], name)
            r = cc.analyse(nd, test_b=nd_tb)
            self.assertEqual(r["gate"]["misfire"]["verdict"], "no_data")
            self.assertEqual(r["gate"]["misfire"]["status"], "blocked")
        finally:
            shutil.rmtree(tmp)


SHARED_NOTE = ("- **Catalyst temps (PIDs 3C/3D): one shared PCM value for both banks** "
               "[cat_temp:shared checked 2026-12-05] (013C3D replies identical; fixture tests/fixtures/cat_temp/).")


class CatTempNote(unittest.TestCase):
    """#83: the Fusion logs cat_b1_C = cat_b2_C in every row. Until the car shows why, and after a profile note
    says it's one shared PCM value, cat_check never treats a bank difference (or none) as evidence."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def with_line(self, line):
        d = self.tmp / "car"
        if d.exists():
            shutil.rmtree(d)
        shutil.copytree(FUSION, d)
        prof = d / "profile.md"
        txt = prof.read_text(encoding="utf-8").replace("## Engine facts\n", "## Engine facts\n" + line + "\n", 1)
        prof.write_text(txt, encoding="utf-8")
        return d, txt

    def test_profile_note_says_one_shared_value(self):
        d, txt = self.with_line(SHARED_NOTE)
        r = cc.analyse(d)
        ct = r["cat_temp"]
        self.assertIs(ct["shared"], True)
        self.assertEqual(ct["source"], "profile")
        self.assertEqual(ct["checked"], "2026-12-05")
        self.assertIn("one shared", ct["note"])
        self.assertIn("not evidence", ct["note"])
        out = cc.render(r)
        self.assertIn("Catalyst temp: ", out)
        self.assertIn("one shared PCM value", out)
        # the note is not a converter location line
        self.assertFalse(any("3C/3D" in s for s in cc.converter_lines(txt)))
        self.assertEqual(r["converter"]["location_kind"], cc.analyse(FUSION)["converter"]["location_kind"])

    def test_marker_kept_intact_in_profile_line(self):
        d, _ = self.with_line(SHARED_NOTE)
        self.assertIn("[cat_temp:shared checked 2026-12-05]", cc.analyse(d)["cat_temp"]["profile_line"])

    def test_log_that_clearly_differs_contradicts_the_marker(self):
        """Review r2: marker present but the analysed log's banks clearly differ -> a conflict, not shared."""
        d, _ = self.with_line(SHARED_NOTE)
        src = d / "logs" / "2026-11-28_cruise.csv"
        with src.open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        cols = list(rows[0].keys())
        for r in rows:
            if r["cat_b2_C"]:
                r["cat_b2_C"] = str(round(float(r["cat_b2_C"]) + cc.CAT_TEMP_DIFF_C + 5, 1))
        diff = self.tmp / "diff.csv"
        with diff.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
        ct = cc.analyse(d, diff)["cat_temp"]
        self.assertIsNone(ct["shared"])
        self.assertEqual(ct["source"], "conflict")
        self.assertIn("contradicts", ct["note"])
        self.assertIn("[cat_temp:shared checked 2026-12-05]", ct["note"])
        self.assertIn("cat_temp_capture", ct["note"])
        # a small difference (under the threshold) doesn't overturn a checked marker
        for r in rows:
            if r["cat_b2_C"]:
                r["cat_b2_C"] = str(round(float(r["cat_b2_C"]) - cc.CAT_TEMP_DIFF_C - 5 + 1.0, 1))
        with diff.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
        self.assertIs(cc.analyse(d, diff)["cat_temp"]["shared"], True)

    def test_prose_never_sets_shared(self):
        """Only the typed marker says shared. Prose about catalyst temps (any wording) stays unexplained (None)."""
        probes = [
            "- Catalyst temps (PIDs 3C/3D) are NOT shared: separate per bank.",
            "- Catalyst temps: shared or logger? not checked yet.",
            "- Catalyst temps (PIDs 3C/3D): one shared PCM value for both banks (checked on this car 2026-12-05).",
            "- Catalyst temp marker without a date [cat_temp:shared checked]",
            "- Catalyst temp marker with a bad date [cat_temp:shared checked 2026-13-45]",
            "- Catalyst temp marker misspelled [cat_temp:shared 2026-12-05]",
        ]
        for line in probes:
            with self.subTest(line):
                d, _ = self.with_line(line)
                ct = cc.analyse(d, d / "logs" / "2026-11-28_cruise.csv")["cat_temp"]
                self.assertIsNone(ct["shared"])
                self.assertEqual(ct["source"], "log")

    def test_location_line_mentioning_shared_still_a_location(self):
        """A converter location line that says "shared" is still read as a location (parts.category uses it)."""
        line = "- The rear catalyst sits in the shared exhaust Y-pipe, underbody, behind the flex joint."
        d, txt = self.with_line(line)
        self.assertIn(cc.plain(line).lstrip("-• ").strip(), cc.converter_lines(txt))
        self.assertIsNone(cc.analyse(d, d / "logs" / "2026-11-28_cruise.csv")["cat_temp"]["shared"])

    def test_identical_columns_without_note_are_unexplained_not_evidence(self):
        r = cc.analyse(FUSION, FUSION / "logs" / "2026-11-28_cruise.csv")
        ct = r["cat_temp"]
        self.assertIsNone(ct["shared"])  # not checked on the car: no answer either way
        self.assertEqual(ct["source"], "log")
        self.assertIn("identical", ct["note"])
        self.assertIn("not evidence", ct["note"])
        self.assertIn("Catalyst temp: ", cc.render(r))

    def test_differing_columns_and_no_columns(self):
        src = FUSION / "logs" / "2026-11-28_cruise.csv"
        with src.open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        cols = list(rows[0].keys())
        for r in rows:
            if r["cat_b2_C"]:
                r["cat_b2_C"] = str(round(float(r["cat_b2_C"]) + 12.5, 1))
        diff = self.tmp / "2026-11-28_cruise_diff.csv"
        with diff.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
        ct = cc.analyse(FUSION, diff)["cat_temp"]
        self.assertIs(ct["shared"], False)
        self.assertIsNone(ct["note"])
        nocat = self.tmp / "2026-11-28_cruise_nocat.csv"
        keep = [c for c in cols if not c.startswith("cat_")]
        with nocat.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=keep, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        r = cc.analyse(FUSION, nocat)
        self.assertIsNone(r["cat_temp"])
        self.assertNotIn("Catalyst temp: ", cc.render(r))


class Cli(unittest.TestCase):
    def test_json_cli(self):
        env = dict(os.environ, CAR_DIAG_VOICE="0")
        p = subprocess.run([sys.executable, str(ROOT / "tools" / "cat_check.py"), str(FUSION), "--json"],
                           capture_output=True, text=True, env=env, check=True)
        r = json.loads(p.stdout)
        self.assertEqual(r["schema"], 1)
        self.assertEqual(r["tool"], "cat_check")
        self.assertFalse(r["converter"]["recommend"])


if __name__ == "__main__":
    unittest.main()
