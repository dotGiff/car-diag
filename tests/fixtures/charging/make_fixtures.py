#!/usr/bin/env python3
"""SYNTHETIC charging-test fixtures (no real car data): `charging log` CSVs + `charging guide` marks files.

No weak battery, weak alternator or overcharging car has been logged yet, so these are modelled, not
recorded. The healthy case uses the 2012 Fusion's real running volts (14.3-14.7 V on the 2026-12-01 test
drive, 14.2-14.4 V warm idle on 2026-11-28); the rest/crank numbers are typical textbook values.
Re-run to regenerate (deterministic): python tests/fixtures/charging/make_fixtures.py
"""
import csv
import datetime as dt
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent
START = dt.datetime(2026, 12, 1, 10, 0, 0)
MARKS = [("rest", 0), ("key_on", 30), ("crank", 40), ("idle", 44), ("loads", 104), ("rpm2000", 164), ("end", 200)]
CASES = {  # rest V, crank min V, idle V, loaded idle V, 2,000 RPM (loads on) V
    "healthy": (12.62, 10.6, 14.40, 13.90, 14.30),
    "weak_battery": (12.05, 8.90, 14.60, 13.80, 14.40),
    "weak_alternator": (12.55, 10.40, 13.10, 12.30, 12.80),
    "overcharging": (12.60, 10.50, 15.40, 15.10, 15.60),
    # smart charging: a full battery, so the computer idles the alternator low until loads come on
    "smart_charging": (12.60, 10.50, 12.90, 13.80, 14.30),
}


def rows(case):
    rest, crank, idle, loaded, high = CASES[case]
    rnd = random.Random(case)
    t, out = 0.0, []
    while t < 205:
        rpm = module = None
        if t < 30:                       # key off: adapter volts only
            v = rest
        elif t < 40:                     # key on, engine off: a little lower (fuel pump, modules)
            v, rpm = rest - 0.15, 0
        elif t < 41.2:                   # cranking: sag fast, hold near the minimum, recover as it fires
            x = (t - 40) / 1.2
            v = rest - 0.15 - (rest - 0.15 - crank) * min(1, x / 0.2, (1 - x) / 0.2)
            rpm = 180 + 60 * rnd.random()
        else:
            rpm = 1200 - 450 * min(1, (t - 41.2) / 8)       # start flare settling to 750
            if t < 104:
                v = idle
            elif t < 164:
                v = idle + (loaded - idle) * min(1, (t - 104) / 3)
            elif t < 200:
                rpm = 750 + 1250 * min(1, (t - 164) / 4)
                v = loaded + (high - loaded) * min(1, (t - 164) / 4)
            else:
                v = idle
        v += rnd.uniform(-0.05, 0.05)
        if rpm is not None:
            rpm = round(rpm + rnd.uniform(-15, 15) if rpm > 0 else rpm, 2)
            module = round(v - 0.08, 3)
        out.append({"t_s": round(t, 2), "wall": (START + dt.timedelta(seconds=t)).strftime("%H:%M:%S"),
                    "batt_V": round(v, 2), "module_V": module, "rpm": rpm})
        t += 0.1 if 39 <= t < 42 else 0.5   # fast around the crank, like `charging log`
    return out


if __name__ == "__main__":
    for case in CASES:
        with (HERE / f"synthetic_{case}.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["t_s", "wall", "batt_V", "module_V", "rpm"])
            w.writeheader()
            w.writerows(rows(case))
        (HERE / f"synthetic_{case}_marks.txt").write_text(
            "".join(f"{lab} {(START + dt.timedelta(seconds=s)):%H:%M:%S}\n" for lab, s in MARKS))
