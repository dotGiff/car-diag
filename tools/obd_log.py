#!/usr/bin/env python3
"""Fast Mode 01 logger for the runbook's live-data tests (multi-PID requests, raw serial).

  ./diag <vehicle> obd_log <test_name> [seconds]     # e.g. warm_idle_2500 300
  ./diag <vehicle> obd_log --watch                   # print coolant/RPM/trims once a second
  (either form takes --port PORT; ./diag keeps the computer awake while it runs)
  ./diag <vehicle> obd_log cold_start 600 --wait --cue "Logging. Start the engine."
      --wait [S]   wait (default up to 600 s) for the adapter to be plugged in AND the ECU to answer (key on)
                   before logging, instead of failing. Use this for cold starts: start it, then plug in / key on.
      --cue TEXT   speak TEXT once the first row is saved (follows `diag voice`). Tell the owner to crank
                   only after this cue: then the logger is guaranteed to catch the start.
      --out PATH   write exactly this CSV (used by `drive start`); refuses to overwrite an existing file.

Writes <vehicle dir>/logs/YYYY-MM-DD_<test>.csv (YYYY-MM-DD_HHMM_<test>.csv if that exists, then _2, _3 ...:
a restart never overwrites a log). Read-only: only sends mode 01 requests (plus modes 03/07 on drive logs).
Ctrl-C stops early (file is flushed every row). Ctrl-C is also how to stop a drive log.
Exits with an error (nothing logged) when the car answers no supported PIDs (key off). The duration uses a
monotonic clock, so a clock sync mid-log (a Pi with no RTC) can't end it early.

Priority PIDs (rpm, MAF, trims, wideband, narrowband upstream O2 0x14/0x18 on cars without wideband,
downstream O2, coolant, MAP) are read every row (~2 Hz). Only PIDs the car supports are asked for.
Secondary PIDs (speed, load, volts, IAT, throttle, loop status 0x03, run time 0x1F, evap 0x32/0x53/0x54,
cat temps, ...) are read every 4th row and
forward-filled: rows in between carry the last value read, so every row has speed/volts/etc.
Test names containing "drive" (e.g. test_drive) also read speed and throttle every row, so hard
accelerations and stops (and spoken drive notes, tools/drive_notes.py) line up to ~0.5 s.
(Logs written before 2026-12-02 leave those cells blank between reads.)
Drive logs also read PID 0x01 (check engine light and stored code count: dtc_mil, dtc_count) for the capture
triggers (tools/capture.py, tools/triggers.json), without adding a request to the row: it rides in a request that has
room, else it is sent on its own only when the code watch needs it (start, every 30 s, retries).
Modes 07 and 03 are read at the start, when the light or the count changes, and every 30 s; a new code saves
logs/<log stem>_capture_<HHMMSS>_<trigger>.json with the rows 60 s before and after. Other logs are unchanged.
"""
import csv
import datetime as dt
import sys
import time
from pathlib import Path

import re

from serial import SerialException

import capture
from obd_tool import open_adapter, wait_for_adapter
from scan_data import ecu_messages, header_kind, pcm_payload
from platform_util import open_new, speak, take_port_arg

ECU_OK = re.compile(r"41\s?00")  # positive reply to 0100


def take_flags(args):
    """Strip --wait [S], --cue TEXT and --out PATH from args. Returns (args, wait_s or 0, cue or None, out)."""
    out, wait, cue, dest, i = [], 0.0, None, None, 0
    while i < len(args):
        a = args[i]
        if a == "--wait":
            wait = 600.0
            if i + 1 < len(args) and re.fullmatch(r"\d+(\.\d+)?", args[i + 1]):
                wait = float(args[i + 1]); i += 1
        elif a.startswith("--wait="):
            wait = float(a.split("=", 1)[1])
        elif a == "--cue" and i + 1 < len(args):
            cue = args[i + 1]; i += 1
        elif a.startswith("--cue="):
            cue = a.split("=", 1)[1]
        elif a == "--out" and i + 1 < len(args):
            dest = args[i + 1]; i += 1
        elif a.startswith("--out="):
            dest = a.split("=", 1)[1]
        else:
            out.append(a)
        i += 1
    return out, wait, cue, dest


def wait_for_car(limit):
    """Block until an adapter port exists, the adapter answers (it has car power), and the ECU answers 0100
    (key on). Returns the open adapter. Never gives up before `limit` seconds."""
    end = time.time() + limit
    said = False
    while True:
        e = wait_for_adapter(max(0.0, end - time.time()))
        try:
            e.cmd("ATH1")
            while True:
                r = e.cmd("0100", wait=10)
                if ECU_OK.search(" ".join(r)):
                    print("Car answered (key on).", flush=True)
                    return e
                if not said:
                    print(f"Adapter ready; waiting for key ON ({' '.join(r)[:40] or 'no reply'})...", flush=True)
                    said = True
                if time.time() > end:
                    sys.exit(f"The car never answered within {limit:.0f}s: is the key on?")
                time.sleep(2)
        except (OSError, SerialException):  # unplugged while waiting: start over
            try:
                e.close()
            except Exception:  # noqa: BLE001
                pass
            if time.time() > end:
                sys.exit(f"The adapter went away and didn't come back within {limit:.0f}s.")
            print("Adapter disconnected; waiting for it again...", flush=True)
            time.sleep(1)


def log_path(test, out=None):
    """Open the CSV for a new run; never replaces an earlier log. Returns (file, path).
    out: exact path wanted (drive start picks it so its watcher watches the same file); refuses if taken.
    Else logs/<date>_<test>.csv, or logs/<date>_<HHMM>_<test>.csv if that's taken, then _2, _3 ..."""
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            return path.open("x", newline="", encoding="utf-8"), path
        except FileExistsError:
            sys.exit(f"{path} already exists; not overwriting it. Pick another --out.")
    Path("logs").mkdir(exist_ok=True)
    path = Path("logs") / f"{dt.date.today()}_{test}.csv"
    if path.exists():
        path = path.with_name(f"{dt.datetime.now():%Y-%m-%d_%H%M}_{test}.csv")
    return open_new(path, newline="")


def u16(a, b):
    return 256 * a + b


def wr(d):  # wideband: lambda, current mA
    return {"lambda": round(u16(d[0], d[1]) * 2 / 65536, 3), "mA": round(u16(d[2], d[3]) / 256 - 128, 2)}


# pid: (name, nbytes, decoder -> value or dict)
PIDS = {
    # 0x01 monitor status: byte A bit 7 = check engine light (MIL), bits 0-6 = stored emission code count
    0x01: ("dtc", 4, lambda d: {"mil": d[0] >> 7, "count": d[0] & 0x7F}),
    # 0x03 fuel system status, bank 1 (byte A): 1 open loop (cold), 2 closed loop, 4 open (load/decel),
    # 8 open (fault), 16 closed (fault). Byte B is bank 2 on some cars; bank 1 is enough to time closed loop.
    0x03: ("fuel_sys", 2, lambda d: d[0]),
    0x04: ("load_pct", 1, lambda d: round(d[0] * 100 / 255, 1)),
    0x05: ("coolant_C", 1, lambda d: d[0] - 40),
    0x06: ("stft1_pct", 1, lambda d: round((d[0] - 128) * 100 / 128, 1)),
    0x07: ("ltft1_pct", 1, lambda d: round((d[0] - 128) * 100 / 128, 1)),
    0x08: ("stft2_pct", 1, lambda d: round((d[0] - 128) * 100 / 128, 1)),
    0x09: ("ltft2_pct", 1, lambda d: round((d[0] - 128) * 100 / 128, 1)),
    0x0B: ("map_kPa", 1, lambda d: d[0]),
    0x0C: ("rpm", 2, lambda d: u16(*d) / 4),
    0x0D: ("speed_kph", 1, lambda d: d[0]),
    0x0E: ("timing_deg", 1, lambda d: d[0] / 2 - 64),
    0x0F: ("iat_C", 1, lambda d: d[0] - 40),
    0x10: ("maf_gps", 2, lambda d: u16(*d) / 100),
    0x11: ("throttle_pct", 1, lambda d: round(d[0] * 100 / 255, 1)),
    0x14: ("o2_b1s1_V", 2, lambda d: d[0] / 200),  # narrowband upstream (cars without wideband 0x34/0x38)
    0x15: ("o2_b1s2_V", 2, lambda d: d[0] / 200),
    0x18: ("o2_b2s1_V", 2, lambda d: d[0] / 200),
    0x19: ("o2_b2s2_V", 2, lambda d: d[0] / 200),
    0x1F: ("run_s", 2, lambda d: u16(*d)),  # seconds since engine start (0 key-on engine off)
    0x2E: ("purge_cmd_pct", 1, lambda d: round(d[0] * 100 / 255, 1)),
    0x2F: ("fuel_level_pct", 1, lambda d: round(d[0] * 100 / 255, 1)),
    0x32: ("evap_Pa", 2, lambda d: (u16(*d) - 65536 if d[0] & 0x80 else u16(*d)) / 4),
    0x33: ("baro_kPa", 1, lambda d: d[0]),
    0x34: ("b1s1", 4, wr),
    0x38: ("b2s1", 4, wr),
    0x3C: ("cat_b1_C", 2, lambda d: round(u16(*d) / 10 - 40, 1)),
    0x3D: ("cat_b2_C", 2, lambda d: round(u16(*d) / 10 - 40, 1)),
    0x42: ("module_V", 2, lambda d: u16(*d) / 1000),
    0x44: ("cmd_lambda", 2, lambda d: round(u16(*d) * 2 / 65536, 3)),
    # SAE J1979 / Wikipedia "OBD-II PIDs": 0x53 = (256A+B)/200 kPa absolute, 0 to 327.675;
    # 0x54 = 256A+B as signed 16-bit, Pa, -32768 to 32767 (python-OBD's `- 32767` decode is wrong)
    0x53: ("evap_abs_kPa", 2, lambda d: round(u16(*d) / 200, 3)),
    0x54: ("evap_wide_Pa", 2, lambda d: u16(*d) - 65536 if d[0] & 0x80 else u16(*d)),
}
PRIORITY = [0x0C, 0x10, 0x06, 0x07, 0x08, 0x09, 0x34, 0x38, 0x14, 0x18, 0x15, 0x19, 0x05, 0x0B]
SECONDARY = [0x03, 0x1F, 0x04, 0x0D, 0x0E, 0x0F, 0x11, 0x2E, 0x2F, 0x32, 0x33, 0x3C, 0x3D, 0x42, 0x44, 0x53, 0x54]


def supported(e):
    """PIDs the engine ECU supports (any protocol: CAN 11/29-bit or non-CAN; ATH1 replies)."""
    sup = set()
    for base in (0x00, 0x20, 0x40):
        p = pcm_payload(e.cmd(f"01{base:02X}"), 0x41)
        if len(p) >= 6 and p[1] == base:
            bits = int.from_bytes(bytes(p[2:6]), "big")
            sup |= {base + i + 1 for i in range(32) if bits >> (31 - i) & 1}
    return sup


def query(e, pids):
    """One multi-PID request (max 6). Returns {pid: value}."""
    p = pcm_payload(e.cmd("01" + "".join(f"{x:02X}" for x in pids), wait=2), 0x41)
    out, i = {}, 1 if p and p[0] == 0x41 else len(p)
    while i < len(p):
        pid = p[i]
        if pid not in PIDS:
            break
        n = PIDS[pid][1]
        if i + 1 + n > len(p):  # truncated reply (e.g. engine just shut off)
            break
        out[pid] = PIDS[pid][2](p[i + 1:i + 1 + n])
        i += 1 + n
    return out


def flatten(vals):
    row = {}
    for pid, v in vals.items():
        name = PIDS[pid][0]
        if isinstance(v, dict):
            row.update({f"{name}_{k}": x for k, x in v.items()})
        else:
            row[name] = v
    return row


SUBCOLS = {0x01: ("mil", "count"), 0x34: ("lambda", "mA"), 0x38: ("lambda", "mA")}  # dict-valued PIDs


def columns(pids):
    cols = []
    for p in pids:
        name = PIDS[p][0]
        cols += [f"{name}_{k}" for k in SUBCOLS[p]] if p in SUBCOLS else [name]
    return cols


def chunks(lst, n=6):
    return [lst[i:i + n] for i in range(0, len(lst), n)]


def pids_per_request(lines):
    """6 PIDs per Mode 01 request on CAN; 1 on J1850 / ISO 9141 / KWP, which allow one PID per request.
    lines: an ATH1 reply to 0100."""
    hdrs = list(ecu_messages(lines))
    return 1 if hdrs and all(header_kind(h) == "noncan" for h in hdrs) else 6


def main():
    args, wait, cue, out = take_flags(take_port_arg(sys.argv[1:]))
    if wait:
        e = wait_for_car(wait)
    else:
        e = open_adapter(verbose=False)
        e.cmd("ATH1")
        e.cmd("0100", wait=10)  # first request triggers protocol search; absorb it here
    sup = supported(e)
    if not sup and not (args and args[0] == "--watch"):
        e.close()
        sys.exit("The car answered no supported PIDs (key off, or the engine computer isn't answering): "
                 "nothing to log. Turn the key on and retry.")
    per = pids_per_request(e.cmd("0100", wait=2))
    fast = [0x0D, 0x11] if args and "drive" in args[0] else []  # speed, throttle every row on drives
    pri = [p for p in PRIORITY + fast if p in sup]
    sec = [p for p in SECONDARY if p in sup and p not in fast]
    missing = [f"{p:02X}" for p in PRIORITY + SECONDARY if p not in sup]
    if missing:
        print("ECU does not support PIDs:", " ".join(missing))

    if args and args[0] == "--watch":
        try:
            while True:
                r = flatten({k: v for c in chunks([0x05, 0x0C, 0x06, 0x07, 0x08, 0x09], per) for k, v in query(e, c).items()})
                t1, t2 = r.get("stft1_pct", 0) + r.get("ltft1_pct", 0), r.get("stft2_pct", 0) + r.get("ltft2_pct", 0)
                print(f"coolant {r.get('coolant_C')}°C  rpm {r.get('rpm')}  total trim B1 {t1:+.1f}%  B2 {t2:+.1f}%   ", end="\r")
                time.sleep(1)
        except KeyboardInterrupt:
            print()
        return

    test = args[0] if args else "test"
    secs = float(args[1]) if len(args) > 1 else 300
    f, path = log_path(test, out)  # never overwrites an earlier run
    cols = ["t_s", "wall"] + columns(pri) + columns(sec)
    print(f"Logging {len(pri) + len(sec)} PIDs to {path} for {secs:.0f}s (Ctrl-C stops)")
    t0, n = time.monotonic(), 0  # monotonic: an NTP clock step (a Pi has no RTC) can't end the log early
    sec_cols, last_sec = set(columns(sec)), {}
    drive = bool(args) and "drive" in args[0]
    codes = rec = None
    alone = False   # PID 01 sent on its own request (only when the code watch needs it)
    if drive:
        try:
            rec = capture.Recorder(path)
            codes = capture.CodeWatch() if 0x01 in sup else None
            if not codes:
                print("ECU doesn't report PID 01: no new-code captures this drive.")
        except Exception as ex:  # noqa: BLE001  a capture problem must never stop the log
            print(f"captures off: {ex}", flush=True)
            rec = None
    if codes:  # PID 01 for the code watch, never as an extra request on every slow row
        if len(sec) % per:
            sec = sec + [0x01]           # a slow-group request has room: free
        elif len(pri) % per:
            pri = pri + [0x01]           # else an every-row request with room: also free
        else:
            alone = True                 # no room anywhere: its own request, only when the watch needs it
        cols += columns([0x01])
        sec_cols |= set(columns([0x01]))
    can = per == 6

    def guarded(fn):
        """Run a capture step; on any error (bad trigger list, disk full, ...) print one warning and switch
        captures off for this drive. Adapter errors still propagate, like any other read."""
        nonlocal codes, rec
        if not rec:
            return None
        try:
            return fn()
        except SerialException:
            raise
        except Exception as ex:  # noqa: BLE001
            print(f"\ncaptures off: {type(ex).__name__}: {ex}", flush=True)
            codes = rec = None
            return None
    with f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        try:
            while time.monotonic() - t0 < secs:
                vals = {}
                for c in chunks(pri, per):
                    vals.update(query(e, c))
                if n % 4 == 0:  # secondary PIDs every 4th row to keep priority rate up
                    for c in chunks(sec, per):
                        vals.update(query(e, c))
                    if alone and codes and codes.due(time.monotonic() - t0):
                        vals.update(query(e, [0x01]))
                evs = []
                if codes and 0x01 in vals:  # a fresh PID 01 reading (not forward-filled)
                    evs = guarded(lambda: codes.pid01(bool(vals[0x01]["mil"]), vals[0x01]["count"], time.monotonic() - t0,
                                                      lambda kinds: capture.read_kinds(e, kinds, can))) or []
                if codes and n % 4 == 0:  # Modes 07 + 03 every ~30 s, on slow rows only
                    evs += guarded(lambda: codes.poll(time.monotonic() - t0,
                                                      lambda kinds: capture.read_kinds(e, kinds, can))) or []
                if codes and codes.notice:
                    print(f"\n{codes.notice}", flush=True)
                    codes.notice = None
                if not vals:  # no answer this row (engine just shut off, bus busy): never a tight loop
                    time.sleep(0.5)
                row = flatten(vals)
                last_sec.update({k: v for k, v in row.items() if k in sec_cols})
                row = {**last_sec, **row}  # forward-fill secondary PIDs between reads
                row.update(t_s=round(time.monotonic() - t0, 2), wall=dt.datetime.now().strftime("%H:%M:%S"))
                w.writerow(row)
                f.flush()
                for ev in evs:
                    if ev.get("action") in ("new", "followup") and ev.get("reasons"):
                        later = "" if ev["action"] == "new" else " (later step of an earlier capture)"
                        print(f"\nCAPTURE {row['wall']} {'; '.join(ev['reasons'])}{later}", flush=True)
                    guarded(lambda: rec.code_event(ev, row))
                guarded(lambda: rec.row(row))
                n += 1
                if n == 1:
                    print(f"\nFirst row saved {row['wall']}.", flush=True)
                    if cue:
                        print(f"CUE {row['wall']} {cue}", flush=True)
                        speak(cue)
                t1 = row.get("stft1_pct", 0) + row.get("ltft1_pct", 0)
                t2 = row.get("stft2_pct", 0) + row.get("ltft2_pct", 0)
                print(f"  {row['t_s']:6.0f}s rpm {row.get('rpm', '?'):>6}  maf {row.get('maf_gps', '?'):>5}  "
                      f"trim B1 {t1:+5.1f} B2 {t2:+5.1f}  λ {row.get('b1s1_lambda', '?')}/{row.get('b2s1_lambda', '?')}  "
                      f"cool {row.get('coolant_C', '?')}°C   ", end="\r")
        except KeyboardInterrupt:
            pass
        finally:
            if codes:  # an event still held for its codes gets its file with the honest note
                for ev in guarded(lambda: codes.finish(time.monotonic() - t0)) or []:
                    guarded(lambda: rec.code_event(ev, {"t_s": rec.last_t, "wall": ""}))
            guarded(lambda: rec.close())  # captures still collecting: cut short with what was logged
    el = max(time.monotonic() - t0, 1e-6)
    print(f"\nSaved {path}: {n} rows in {el:.0f}s ({n / el:.1f} Hz)")
    e.close()


if __name__ == "__main__":
    main()
