#!/usr/bin/env python3
"""Writes the SYNTHETIC lean_check fixtures in this folder (no real car behind them).

    python3 tests/fixtures/lean_check/make_fixtures.py

Test B logs (obd_log column names, 1 row per 2 s to keep them small): 120 s idle, 60 s at ~2,500 RPM, 120 s idle, with small
deterministic ripple. Real-data cases come from examples/2012-ford-fusion/ instead.
"""
import csv
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
COLS = ["t_s", "wall", "rpm", "maf_gps", "stft1_pct", "ltft1_pct", "stft2_pct", "ltft2_pct",
        "b1s1_lambda", "b2s1_lambda", "coolant_C", "map_kPa", "speed_kph", "baro_kPa"]


def wall(t, start=10 * 3600):
    s = start + int(t)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def test_b(name, idle, hold, lam_idle=(1.0, 1.0), banks=2, wideband=True, coolant=90):
    """idle/hold = ((stft1, ltft1), (stft2, ltft2)) total trims split into short and long term."""
    cols = COLS if banks == 2 else [c for c in COLS if "2" not in c.split("_")[0]]
    if not wideband:
        cols = [c for c in cols if "lambda" not in c]
    with (HERE / name).open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for t in range(0, 300, 2):
            ph = hold if 120 <= t < 180 else idle
            rip = math.sin(t / 3.0) * 2.0
            rpm = 2500 + 30 * math.sin(t) if 120 <= t < 180 else 700 + 10 * math.sin(t)
            row = {"t_s": t, "wall": wall(t), "rpm": round(rpm, 1), "maf_gps": 11.0 if 120 <= t < 180 else 2.6,
                   "coolant_C": coolant, "map_kPa": 26 if 120 <= t < 180 else 31, "speed_kph": 0, "baro_kPa": 85}
            for b in (1, 2):
                st, lt = ph[b - 1]
                row[f"stft{b}_pct"] = round(st + rip, 1)
                row[f"ltft{b}_pct"] = lt
                row[f"b{b}s1_lambda"] = round(lam_idle[b - 1] + 0.01 * math.sin(t / 2.0), 3) if ph is idle else 1.0
            w.writerow([row[c] for c in cols])


def spray_inline4():
    """One bank, no wideband, ~2 rows/s at warm idle. Fan cycles every 40 s (MAF doubles for 5 s).
    A real spray at 10:01:00 (STFT drops 14 points while MAF holds), a spray with no response at 10:02:00,
    and a spray at 10:02:58 that a fan cycle covers. Marks in spray_marks.txt."""
    with (HERE / "2026-01-01_spray_hunt_inline4.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "wall", "rpm", "maf_gps", "stft1_pct", "ltft1_pct", "coolant_C"])
        for i in range(2 * 200):
            t = i / 2
            stft, maf, rpm = 12 + 1.5 * math.sin(t / 1.7), 2.4, 720 + 8 * math.sin(t)
            fan = (t % 40) >= 30 and (t % 40) < 35 and not (55 <= t < 75)
            if fan or 177 <= t < 182:       # 10:02:57–10:03:02 covers the third spray
                maf, rpm = 4.8, 800
                stft -= 9                   # trims dip during a fan cycle: must NOT count as a hit
            if 61 <= t < 66:                # the leak: carb cleaner drawn in, mixture rich, STFT pulled down
                stft -= 14 * math.sin(math.pi * (t - 61) / 5) + 2
                rpm += 25
            w.writerow([f"{t:.1f}", wall(t), round(rpm, 1), maf, round(stft, 1), 4.7, 91])
    (HERE / "2026-01-01_spray_marks.txt").write_text(
        "10:01:00 PCV hose at valve cover\n10:02:00 brake booster hose\n10:02:58 throttle body gasket\n",
        encoding="utf-8")


def response(tau, peak, dur):
    """STFT pull-down after a spray tau s ago: down to -peak in 2 s, then back linearly by dur s."""
    if tau < 0 or tau >= dur:
        return 0.0
    return -peak * tau / 2 if tau < 2 else -peak * (dur - tau) / (dur - 2)


def spray_slow_trim(out=HERE, amp=1.5, period=2 * math.pi * 1.7):
    """One bank, no wideband, 2 rows/s, steady MAF, no fan cycles. Slow and repeated STFT responses:
    10:01:00 one long response (≥ 8 points down for ~14 s, longer than the old 12 s limit);
    10:02:30 a response and 10:02:40 a repeat spray 10 s later, while the trim is still a few points low;
    10:03:30 a spray with no response; 10:04:20 the trim level steps down 15 points for 60 s (not a spray).
    amp/period set the trim's normal hunting (tests write a ±5 copy to a temp dir)."""
    out = Path(out)
    with (out / "2026-01-02_spray_hunt_slow.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "wall", "rpm", "maf_gps", "stft1_pct", "ltft1_pct", "coolant_C"])
        for i in range(2 * 400):
            t = i / 2
            stft = 12 + amp * math.sin(2 * math.pi * t / period)
            stft += response(t - 61, 20, 24) + response(t - 151, 18, 12) + response(t - 161, 18, 12)
            if 260 <= t < 320:
                stft -= 15
            w.writerow([f"{t:.1f}", wall(t), round(720 + 8 * math.sin(t), 1), 2.4, round(stft, 1), 4.7, 91])
    (out / "2026-01-02_spray_marks.txt").write_text(
        "10:01:00 PCV hose\n10:02:30 booster hose\n10:02:40 booster hose repeat\n10:03:30 throttle body\n"
        "10:04:20 intake boot\n", encoding="utf-8")


if __name__ == "__main__":
    test_b("fuel_or_maf.csv", idle=((10, 8), (9, 8)), hold=((14, 9), (13, 9)), lam_idle=(1.01, 1.01))
    test_b("bank1_leak.csv", idle=((18, 7), (2, 1)), hold=((1, 2), (0, 1)), lam_idle=(1.02, 1.0))
    test_b("normal.csv", idle=((2, 1), (1, 1)), hold=((0, 1), (-1, 1)))
    test_b("rich.csv", idle=((-8, -6), (-7, -6)), hold=((-1, -1), (-1, -1)), lam_idle=(0.95, 0.95))
    test_b("inline4_leak.csv", idle=((15, 7), (0, 0)), hold=((1, 2), (0, 0)), banks=1, wideband=False)
    test_b("borderline12.csv", idle=((6, 6), (6, 6)), hold=((6, 6), (6, 6)))          # +12% everywhere
    test_b("rich_at_load.csv", idle=((0, 0), (0, 0)), hold=((-10, -8), (-10, -8)))    # −18% at 2,500 only
    test_b("cold_normal.csv", idle=((1, 0), (0, 0)), hold=((1, 0), (0, 0)), coolant=60)
    test_b("cold_lean.csv", idle=((1, 20), (0, 20)), hold=((1, 20), (0, 20)), coolant=60)    # LTFT +20, cold
    spray_inline4()
    spray_slow_trim()
    print("fixtures written to", HERE)
