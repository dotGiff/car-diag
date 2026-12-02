#!/usr/bin/env python3
"""Regenerate the cooling_check fixtures. Run from the repo root: python tests/fixtures/cooling/make_fixtures.py

healthy_drive_fusion.csv          REAL: examples/2012-ford-fusion/logs/2026-12-01_test_drive.csv, trimmed to the
                                  columns cooling_check reads and one row every ~2 s (slow PIDs forward-filled).
                                  Engine already running at 71 °C, 87 °C after ~2 min, held 97–101, peak 103.
SYNTHETIC (no real car data for these faults yet; shapes follow the /cooling reference thresholds):
healthy_cold_fan_synthetic.csv    6 h+ soak (coolant = intake air at key-on), warm-up ~5 °C/min, thermostat
                                  holds ~92 °C, short drive, then parked idle where the fan cycles 101 ↔ 97 °C.
stuck_open_synthetic.csv          cold start, slow warm-up levelling at ~71 °C at idle, then 8 min at 60 mph
                                  where it falls to ~62 °C.
dead_fan_synthetic.csv            warm engine, 6 min at 50 mph holding ~93 °C, then parked idle climbing to
                                  112 °C with no fall and no idle-ups.
bad_sensor_synthetic.csv          overnight soak but the coolant sensor reads 22 °C colder than intake air.
"""
import csv
import math
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from cold_check import load_rows  # noqa: E402

COLS = ["t_s", "wall", "rpm", "maf_gps", "coolant_C", "iat_C", "speed_kph", "load_pct", "module_V"]
DT = 2.0


def wall(t, h=7, m=0):
    s = int(t) + h * 3600 + m * 60
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def write(name, rows):
    with open(HERE / name, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        for r in rows:
            w.writerow([r.get(c, "") for c in COLS])
    print(f"{name}: {len(rows)} rows")


class Sim:
    """Tiny state machine: phases of key-on / idle / drive with a coolant model per phase."""

    def __init__(self, seed, cool, iat):
        self.rnd = random.Random(seed)
        self.t, self.cool, self.iat, self.rows = 1.0, cool, iat, []

    def row(self, rpm, maf, kph, load, volts):
        n = self.rnd.uniform
        self.rows.append({"t_s": f"{self.t:.1f}", "wall": wall(self.t), "rpm": round(rpm + (n(-15, 15) if rpm else 0)),
                          "maf_gps": round(maf * (1 + n(-0.03, 0.03)), 2) if rpm else 0,
                          "coolant_C": round(self.cool), "iat_C": round(self.iat),
                          "speed_kph": round(kph), "load_pct": round(load, 1), "volts": volts,
                          "module_V": round(volts + n(-0.05, 0.05), 2)})
        self.t += DT

    def key_on(self, secs):
        for _ in range(int(secs / DT)):
            self.row(0, 0, 0, 0, 12.5)

    def run(self, secs, target, tau, rpm=700, maf=2.2, kph=0, load=22, cap=None, maf_fn=None):
        """Coolant moves toward `target` with time constant `tau` s (cap = thermostat ceiling)."""
        for i in range(int(secs / DT)):
            self.cool += (target - self.cool) * DT / tau
            if cap is not None:
                self.cool = min(self.cool, cap)
            m = maf_fn(i) if maf_fn else maf
            self.row(rpm, m, kph, load, 14.2)


def healthy_cold_fan():
    s = Sim(1, cool=12, iat=11)
    s.key_on(20)
    s.run(17 * 60, target=140, tau=1000, cap=92)          # ~7 °C/min early, thermostat caps at 92
    s.run(6 * 60, target=93, tau=60, rpm=2100, maf=22, kph=100, load=60)   # drive: holds 92–93
    # parked idle: heat soak up to 101, fan on → 97, off → 101 ... (3 cycles)
    for _ in range(3):
        s.run(90, target=110, tau=200, maf=2.2)                              # rising, fan off
        while s.cool < 101:
            s.run(DT, target=110, tau=200)
        s.run(60, target=96, tau=25, maf_fn=lambda i: 3.0, rpm=760)          # fan on: idle-up, falls to ~97
    s.run(60, target=100, tau=200)
    write("healthy_cold_fan_synthetic.csv", s.rows)


def stuck_open():
    s = Sim(2, cool=8, iat=7)
    s.key_on(20)
    s.run(16 * 60, target=120, tau=900, cap=71)                             # levels off at 71 at idle
    s.run(8 * 60, target=60, tau=200, rpm=2000, maf=20, kph=97, load=50)     # cruise: falls to ~62
    write("stuck_open_synthetic.csv", s.rows)


def dead_fan():
    s = Sim(3, cool=88, iat=24)
    s.run(60, target=92, tau=60)                                             # warm restart
    s.run(6 * 60, target=93, tau=60, rpm=1800, maf=18, kph=80, load=50)      # 50 mph: ram air holds it
    s.run(13 * 60, target=125, tau=900)                                      # parked: climbs, never falls
    write("dead_fan_synthetic.csv", s.rows)


def bad_sensor():
    s = Sim(4, cool=-8, iat=14)
    s.key_on(20)
    s.run(10 * 60, target=120, tau=1500, cap=70)                             # offset: reads ~22 °C cold
    write("bad_sensor_synthetic.csv", s.rows)


def fusion():
    src = ROOT / "examples/2012-ford-fusion/logs/2026-12-01_test_drive.csv"
    _, rows = load_rows(src)
    out, nxt = [], 0.0
    for r in rows:
        if r["t_s"] >= nxt:
            out.append({c: r.get(c, "") for c in COLS})
            nxt = r["t_s"] + DT
    write("healthy_drive_fusion.csv", out)


if __name__ == "__main__":
    fusion()
    healthy_cold_fan()
    stuck_open()
    dead_fan()
    bad_sensor()
