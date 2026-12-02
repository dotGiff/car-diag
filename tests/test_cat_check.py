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

FUSION = ROOT / "examples" / "2012-ford-fusion"
LEAN_FIX = ROOT / "tests" / "fixtures" / "lean_check"
MIS_FIX = ROOT / "tests" / "fixtures" / "misfire"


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
    def test_normal_test_b_clears_gate_and_names_location(self):
        r = cc.analyse(FUSION, test_b=LEAN_FIX / "normal.csv")
        self.assertTrue(r["gate"]["clear"])
        cv = r["converter"]
        self.assertTrue(cv["recommend"])
        self.assertEqual(cv["location_kind"], "manifold")
        self.assertIn("exhaust manifold", cv["location"])
        self.assertIn("dealer-only", cv["dealer"])
        self.assertIn("CARB", cv["dealer"])  # the profile's CARB line
        self.assertIn("front bank", cv["text"])
        self.assertEqual(cv["confirmed_fails"][2], 2)  # 11-28 and 12-01: two runs, /parts' CAT_FAILS
        self.assertIn("/parts", r["next"])
        txt = cc.render(r)
        self.assertIn("Where: The front catalytic converters are built into the exhaust manifolds.", txt)

    def test_rich_blocks_and_routes_to_check_engine(self):
        r = cc.analyse(FUSION, test_b=LEAN_FIX / "rich.csv")
        self.assertFalse(r["gate"]["clear"])
        self.assertEqual(r["gate"]["fix_first"], "/check-engine")
        self.assertFalse(r["converter"]["recommend"])


class RepeatFails(unittest.TestCase):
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
            cases = [  # (name, vehicle dir, test B log or None, expected open)
                ("fusion: vacuum leak", FUSION, None, False),
                ("rich test B", FUSION, LEAN_FIX / "rich.csv", False),
                ("normal test B", FUSION, LEAN_FIX / "normal.csv", True),
                ("no_data misfire", no_data_car(tmp), LEAN_FIX / "normal.csv", False),
            ]
            for name, d, tb, want in cases:
                r = cc.analyse(d, test_b=tb)
                g = parts.gate(d, "bank 2 catalytic converter", trims=str(tb) if tb else None)
                self.assertEqual(r["converter"]["recommend"], want, (name, r["converter"]["text"]))
                self.assertEqual(g["open"], want, (name, g["reasons"]))
                self.assertEqual(r["converter"]["recommend"], g["open"], name)
            r = cc.analyse(cases[3][1], test_b=LEAN_FIX / "normal.csv")
            self.assertEqual(r["gate"]["misfire"]["verdict"], "no_data")
            self.assertEqual(r["gate"]["misfire"]["status"], "blocked")
        finally:
            shutil.rmtree(tmp)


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
