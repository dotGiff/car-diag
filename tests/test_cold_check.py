"""cold_check: cold-idle trim / λ wording, offline, on a synthetic cold start (#64, #40's λ rule).

The log: 6 s key-on (rpm 0), then 6 min of idle, coolant 15 → ~51 °C (all in the cold phase), open loop for
the first 30 s (PID 0x03 = 1), closed loop after (2). Trims and λ are fixed per bank.
"""
import csv
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import cold_check  # noqa: E402

COLS = ["t_s", "wall", "rpm", "maf_gps", "coolant_C", "iat_C", "stft1_pct", "ltft1_pct", "stft2_pct", "ltft2_pct",
        "b1s1_lambda", "b2s1_lambda", "fuel_sys", "speed_kph"]


def cold_start(path, s1, l1, s2, l2, lam1, lam2, closed_code=2, every=1):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        for i in range(0, 732):                    # 0.5 s rows
            t = i * 0.5
            running = t >= 6
            since = t - 6
            closed = running and since >= 30
            w.writerow([t, f"07:{int(t // 60):02d}:{int(t % 60):02d}", 750 if running else 0,
                        3.0 if running else 0, round(15 + max(since, 0) * 0.1, 1), 14,
                        s1 if closed else 0, l1, s2 if closed else 0, l2,
                        lam1 if closed else 0.9, lam2 if closed else 0.9,
                        "" if i % every else (closed_code if closed else (1 if running else 0)), 0])
    return path


class ColdTrims(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def trims_line(self, *args):
        r = cold_check.analyse(cold_start(self.tmp / "2026-01-01_cold_start.csv", *args))
        line = next((x for x in r["verdict"] if x.startswith("Trims at")), None)
        self.assertIsNotNone(line, r["verdict"])
        return line

    def test_plus13_is_borderline_not_within_normal(self):
        # #64: +13% total on both banks is above the ±10% normal band
        line = self.trims_line(6, 7, 6, 7, 1.0, 1.0)
        self.assertIn("B1 +13%, B2 +13%", line)
        self.assertNotIn("Within normal", line)
        self.assertIn("BORDERLINE on B1, B2", line)

    def test_plus5_is_within_normal(self):
        line = self.trims_line(2, 3, 2, 3, 1.0, 1.0)
        self.assertIn("Within normal", line)

    def test_plus18_is_lean(self):
        line = self.trims_line(10, 8, 2, 3, 1.0, 1.0)
        self.assertIn("LEAN on B1", line)

    def test_one_bank_lean_on_lambda_is_lean(self):
        # #40's rule in cold_check too: λ over 1.05 is lean even with small trims
        line = self.trims_line(2, 3, 2, 3, 1.0, 1.09)
        self.assertIn("LEAN on B2", line)
        self.assertIn("reads lean on wideband", line)
        self.assertNotIn("Within normal", line)

    def test_lambda_threshold_uses_unrounded_median(self):
        line = self.trims_line(2, 3, 2, 3, 1.0, 1.034)
        self.assertIn("BORDERLINE on B2", line)

    def test_other_bank_rich_is_not_hidden_by_lambda_lean(self):
        # review: B1 −15% with B2 λ 1.09 printed only "LEAN on B2"
        line = self.trims_line(-10, -5, 2, 3, 1.0, 1.09)
        self.assertIn("LEAN on B2", line)
        self.assertIn("B1 runs RICH (-15%", line)

    def test_other_bank_borderline_is_not_hidden_by_rich(self):
        line = self.trims_line(-10, -5, 6, 7, 1.0, 1.0)
        self.assertIn("RICH on B1", line)
        self.assertIn("B2 is BORDERLINE lean", line)

    def test_fuel_sys_16_counts_as_closed_loop(self):
        # review r2: PID 0x03 = 16 (closed loop, O2 sensor fault) was read as open loop: no trims line at all
        for every in (1, 4):
            with self.subTest(every=every):
                r = cold_check.analyse(cold_start(self.tmp / "2026-01-01_cold_start.csv", 2, 3, 2, 3, 1.0, 1.09,
                                                  closed_code=16, every=every))
                line = next((x for x in r["verdict"] if x.startswith("Trims at")), "")
                self.assertIn("LEAN on B2", line, r["verdict"])
        self.assertTrue(cold_check.is_closed({"fuel_sys": 16}))
        self.assertFalse(cold_check.is_closed({"fuel_sys": 4}))

    def test_phases_output_is_rounded(self):
        r = cold_check.analyse(cold_start(self.tmp / "2026-01-01_cold_start.csv", 2, 3, 2, 3, 1.0, 1.034))
        self.assertEqual(r["phases"]["cold (<60 °C)"]["B2"]["lambda"], 1.03)

    def test_lambda_just_out_of_band_is_borderline(self):
        line = self.trims_line(2, 3, 2, 3, 1.0, 1.04)
        self.assertIn("BORDERLINE on B2", line)


if __name__ == "__main__":
    unittest.main()
