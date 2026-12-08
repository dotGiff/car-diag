#!/usr/bin/env python3
"""Vacuum-leak hunt: watch short-term fuel trims at idle and speak when they drop sharply
(carb cleaner drawn into a leak makes the engine go rich -> STFT falls).

  ./diag <vehicle> leak_hunt [minutes] [--port PORT]

Logs every sample + events to <vehicle dir>/logs/YYYY-MM-DD_HHMM_leak_hunt.csv. Read-only (mode 01 only).
Speaks with `say` (macOS), spd-say/espeak (Linux) or System.Speech (Windows); with no voice it prints
">> Hit. bank 1" with a terminal bell. ./diag keeps the computer awake while it runs.
"""
import csv
import datetime as dt
import statistics as st
import sys
import time
from collections import deque
from pathlib import Path

from obd_tool import open_adapter
from obd_log import chunks, flatten, pids_per_request, query, supported
from platform_util import open_new, say_cue, take_port_arg

DROP = 8.0       # % below rolling baseline that counts as a hit
LDROP = 0.035    # lambda drop below baseline that counts as a hit (works even when STFT is pinned)
COOLDOWN = 5.0   # s between announcements


def say(msg):
    say_cue(msg)  # prints `CUE HH:MM:SS msg`, then speaks it when voice is on (#103)


def main():
    argv = take_port_arg(sys.argv[1:])
    minutes = float(argv[0]) if argv else 30
    e = open_adapter(verbose=False)
    e.cmd("ATH1")
    e.cmd("0100", wait=10)
    need = [0x0C, 0x10, 0x06, 0x08, 0x34, 0x38]  # rpm, MAF, STFT B1/B2, wideband λ B1/B2
    missing = [f"{p:02X}" for p in need if p not in supported(e)]
    if missing:  # without these it could never call a hit: say so instead of logging nothing (#39)
        e.close()
        sys.exit(f"leak_hunt needs PIDs {' '.join(f'{p:02X}' for p in need)}; this car doesn't report "
                 f"{' '.join(missing)}. Run `obd_log` instead and read STFT around each spray (lean_check spray).")
    per = pids_per_request(e.cmd("0100", wait=2))  # 1 on J1850 / ISO 9141 / KWP, 6 on CAN
    Path("logs").mkdir(exist_ok=True)
    # timestamped, and _2, _3 ... on a same-minute restart: never overwrite
    f, path = open_new(Path("logs") / f"{dt.datetime.now():%Y-%m-%d_%H%M}_leak_hunt.csv", newline="")
    hist1, hist2, histm, hl1, hl2 = (deque(maxlen=40) for _ in range(5))  # ~10 s of baseline
    last_alert, low1, low2, quiet_until = 0, 0, 0, 0
    say("Leak detector ready")
    print(f"Logging to {path}")
    t0 = time.time()
    with f:
        w = csv.writer(f)
        w.writerow(["t_s", "wall", "rpm", "maf_gps", "stft1", "lam1", "stft2", "lam2", "base1", "base2", "event"])
        while time.time() - t0 < minutes * 60:
            r = flatten({k: v for c in chunks(need, per) for k, v in query(e, c).items()})
            s1, s2 = r.get("stft1_pct"), r.get("stft2_pct")
            l1, l2 = r.get("b1s1_lambda"), r.get("b2s1_lambda")
            if None in (s1, s2, l1, l2):
                continue
            bl1 = st.median(hl1) if len(hl1) >= 12 else None
            bl2 = st.median(hl2) if len(hl2) >= 12 else None
            b1 = st.median(hist1) if len(hist1) >= 12 else None
            b2 = st.median(hist2) if len(hist2) >= 12 else None
            m = r.get("maf_gps") or 0
            bm = st.median(histm) if len(histm) >= 12 else None
            histm.append(m)
            # airflow jump (fan/idle-up cycle, throttle opening) -> not a leak signal; ignore and don't learn
            if bm is not None and abs(m - bm) > 0.25 * bm:
                quiet_until = time.time() + 8  # trims take a few seconds to recover after the cycle
            quiet = time.time() < quiet_until
            hit1 = not quiet and ((b1 is not None and s1 < b1 - DROP) or (bl1 is not None and l1 < bl1 - LDROP))
            hit2 = not quiet and ((b2 is not None and s2 < b2 - DROP) or (bl2 is not None and l2 < bl2 - LDROP))
            low1 = low1 + 1 if hit1 else 0
            low2 = low2 + 1 if hit2 else 0
            event = ""
            if (low1 >= 2 or low2 >= 2) and time.time() - last_alert > COOLDOWN:
                banks = " and ".join(b for b, lo in (("bank 1", low1), ("bank 2", low2)) if lo >= 2)
                event = f"HIT {banks} stft {s1}/{s2} (base {b1}/{b2}) lambda {l1}/{l2} (base {bl1}/{bl2})"
                say(f"Hit. {banks}")
                last_alert = time.time()
            # only feed baseline when not in a hit, so a sustained leak response doesn't become the new normal
            if not low1 and not quiet:
                hist1.append(s1); hl1.append(l1)
            if not low2 and not quiet:
                hist2.append(s2); hl2.append(l2)
            if quiet:
                event = event or "fan-cycle"
            w.writerow([f"{time.time() - t0:.1f}", dt.datetime.now().strftime("%H:%M:%S"), r.get("rpm"),
                        r.get("maf_gps"), s1, l1, s2, l2,
                        b1 if b1 is None else round(b1, 1), b2 if b2 is None else round(b2, 1), event])
            f.flush()
            if event:
                print(dt.datetime.now().strftime("%H:%M:%S"), event)
    say("Leak detector stopped")
    e.close()


if __name__ == "__main__":
    main()
