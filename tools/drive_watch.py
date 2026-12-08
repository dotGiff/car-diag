#!/usr/bin/env python3
"""Watch a growing obd_log CSV during a test drive and print one line per event (for Claude Code's Monitor).

  ./diag run drive_watch <log.csv> [--every 300] [--watch key=value ...] [--evap] [--speak]

--speak also says ALERT/WATCH lines out loud in a few words (macOS say, Linux spd-say/espeak-ng,
Windows System.Speech; printed with a bell if there's no voice), plus "Logging" once data first flows
and "Data stopped" on a stall. For drives with no screen: a Pi in the footwell, or the passenger seat.
`./diag <vehicle> drive start` runs it this way.

Each stdout line is one notification, so output is sparse and flushed per line:
  WATCHING ...  once at start
  ALERT ...     immediately: coolant hot, charging voltage out of range while running, sustained lean
                at speed, log stalled (no new rows for 60 s)
  MOVING ...    once, at the first row of the log with speed above 0: the drive clock starts there (#99).
                Logging may start earlier (key on, parked idle) and run on after parking; that time is never
                drive time. A watcher re-armed on a log that already moved reads the saved rows first: no MOVING
  SUMMARY ...   every --every seconds: drive time = moving time (speed above 0) since the car first moved
                ("drive 12min moving", or "not moving yet"), then speed, rpm, total fuel trim (idle vs moving), wideband λ medians,
                coolant, volts, downstream O2 0.45 V crossings, for the rows since the last summary
  WATCH ...     (--evap only) once, when fuel level leaves 25–75%: the evap monitor won't run this drive
  ALERT ... capture   a capture trigger fired (new engine code / check engine light): the logger saved
                <log stem>_capture_*.json next to the log (tools/capture.py); --speak says its line once,
                "New engine code. Saved."
  ALERT ... code watch off   the logger's code watch stopped for the rest of the drive
                (<log stem>_codewatch_off.json): codes after that time aren't captured; --speak says
                "Code watch off. Codes after HH:MM aren't captured."
  RESUMED ...   rows started arriving again after a stall alert
  ENDED ...     no new rows for 180 s (logger stopped): whole-watch totals (drive time from the first
                moving row), then exit 0. Not while the logger
                is alive and retrying an adapter that isn't answering (its heartbeat file, capture.logger_paused)

Starts at the current end of the file (only rows written after start are analysed); waits for the
file to appear if it doesn't exist yet. Slow PIDs (speed, volts, ...) are forward-filled, so it works
on older logs that left them blank between reads.

Thresholds (override with --watch key=value):
  coolant_max=108 °C    volts_min=12.8  volts_max=15.0 (rpm > 500 for 5 s, sustained 3 s)
  lambda_max=1.10  lambda_secs=10  lambda_mph=30   (wideband 0.5–1.9 only, commanded λ ≈ 1, so decel
                                                    fuel cut, which reads λ 2.0, doesn't trigger it)
  stall=60  end=180  (seconds without new rows)     poll=1 (seconds between file checks)
  first=900 (before the FIRST row only: no stall alert, and wait this long before giving up; so it can be
             armed before the logger, adapter or key is ready)
"""
import argparse
import csv
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import platform_util as pu  # noqa: E402
import capture  # noqa: E402
import drive_clock  # noqa: E402

KPH_MPH = 0.621371
DEFAULTS = {"coolant_max": 108.0, "volts_min": 12.8, "volts_max": 15.0, "lambda_max": 1.10,
            "lambda_secs": 10.0, "lambda_mph": 30.0, "stall": 60.0, "end": 180.0, "first": 900.0, "poll": 1.0}
BANKS = (("B1", "stft1_pct", "ltft1_pct", "b1s1_lambda", "o2_b1s2_V"),
         ("B2", "stft2_pct", "ltft2_pct", "b2s1_lambda", "o2_b2s2_V"))


def emit(s):
    print(s, flush=True)


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


class Episode:
    """Fires once when a condition has held for `hold` seconds; re-arms after it has been clear for `clear` s."""

    def __init__(self, hold, clear=30.0):
        self.hold, self.clear = hold, clear
        self.since = self.ok_since = None
        self.fired = False

    def update(self, cond, t):
        if cond:
            self.ok_since = None
            if self.since is None:
                self.since = t
            if not self.fired and t - self.since >= self.hold:
                self.fired = True
                return True
        else:
            self.since = None
            if self.fired:
                self.ok_since = self.ok_since if self.ok_since is not None else t
                if t - self.ok_since >= self.clear:
                    self.fired = False
        return False


class Tail:
    """Read complete new lines appended to a CSV. Starts at the current end if the file already exists,
    else at the first data row once it appears."""

    def __init__(self, path):
        self.path, self.header, self.pos, self.frag = path, None, None, b""
        self.from_end = os.path.exists(path)

    def ready(self):
        if self.header is not None:
            return True
        if not os.path.exists(self.path):
            return False
        with open(self.path, "rb") as f:
            first = f.readline()
            if not first.endswith(b"\n"):
                return False
            self.header = next(csv.reader([first.decode(errors="replace").strip()]))
            self.pos = f.seek(0, os.SEEK_END) if self.from_end else f.tell()
        return True

    def rows(self):
        if not self.ready():
            return []
        size = os.path.getsize(self.path)
        if size < self.pos:  # file replaced/truncated: start over after its header
            self.header, self.frag, self.from_end = None, b"", False
            if not self.ready():
                return []
        if size == self.pos:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            data = f.read()
            self.pos = f.tell()
        lines = (self.frag + data).split(b"\n")
        self.frag = lines.pop()  # incomplete last line (logger mid-write)
        text = [l.decode(errors="replace").strip() for l in lines]
        return [dict(zip(self.header, r)) for r in csv.reader(l for l in text if l)]


def fmt_trim(vals):
    return f"{statistics.mean(vals):+.1f}" if vals else "-"


class Watch:
    def __init__(self, th, evap=False, speak=False):
        self.th, self.evap, self.evap_warned, self.speak = th, evap, False, speak
        self.last = {}            # forward-fill state
        self.win = []             # rows since last summary (numeric, filled)
        self.n_all, self.first_wall, self.last_wall = 0, None, None
        self.tot = {"mph": 0.0, "rpm": 0.0, "cool": None, "vmin": None, "vmax": None}
        self.alerts = 0
        self.running_since = None
        # the drive clock (#99): first moving row, and moving seconds (speed above 0, forward-filled)
        self.move_t, self.move_wall, self.last_t, self.moving_s, self.prev_mph = None, None, None, 0.0, None
        self.ep = {"hot": Episode(2), "vlow": Episode(3), "vhigh": Episode(3),
                   "leanB1": Episode(th["lambda_secs"]), "leanB2": Episode(th["lambda_secs"])}

    def seed(self, c):
        """A watcher started at the end of a saved log: take the drive clock from the saved rows
        (drive_clock.clock), so a re-arm neither says MOVING again nor restarts drive time at 0."""
        if c and c.get("moved"):
            self.move_t, self.move_wall, self.moving_s = c["move_t"], c["move_wall"], c["moving_s"]

    def say(self, words):
        if self.speak:
            pu.speak(words)

    def alert(self, msg, words=None):
        self.alerts += 1
        emit(f"ALERT {msg}")
        self.say(words or "Alert.")

    def capture(self, rec):
        """A capture file the logger just wrote (capture.CaptureWatch): one alert, its trigger's spoken line."""
        self.alert(f"{rec.get('time', '?')} capture: {rec.get('reason') or rec.get('trigger')}; saved {rec.get('file', '')}",
                   rec.get("say") or "Saved.")

    def codes_off(self, rec):
        """The logger's code watch stopped for the rest of the drive (capture.write_codes_off): one alert."""
        self.alert(rec.get("line", "code watch off"), rec.get("say") or "Code watch off.")

    def add(self, raw):
        for k, v in raw.items():
            if v not in ("", None):
                self.last[k] = v
        r = {k: num(v) for k, v in self.last.items() if k != "wall"}
        r["wall"] = self.last.get("wall", "")
        r["mph"] = r["speed_kph"] * KPH_MPH if r.get("speed_kph") is not None else None
        self.win.append(r)
        self.n_all += 1
        self.first_wall = self.first_wall or r["wall"]
        self.last_wall = r["wall"]
        if r.get("t_s") is not None:
            if self.last_t is not None and self.prev_mph and self.prev_mph > 0 and r["t_s"] > self.last_t:
                self.moving_s += r["t_s"] - self.last_t
            self.last_t, self.prev_mph = r["t_s"], r["mph"]
            if self.move_t is None and r["mph"] is not None and r["mph"] > 0:
                self.move_t, self.move_wall = r["t_s"], r["wall"]
                emit(f"MOVING {r['wall']} the car first moved: the drive clock starts now")
        self.check(r)
        self.totals(r)

    def totals(self, r):
        T = self.tot
        if r["mph"] is not None:
            T["mph"] = max(T["mph"], r["mph"])
        if r.get("rpm") is not None:
            T["rpm"] = max(T["rpm"], r["rpm"])
        if r.get("coolant_C") is not None:
            T["cool"] = max(T["cool"] or -99, r["coolant_C"])
        v = r.get("module_V")
        if v is not None and (r.get("rpm") or 0) > 500:
            T["vmin"] = v if T["vmin"] is None else min(T["vmin"], v)
            T["vmax"] = v if T["vmax"] is None else max(T["vmax"], v)

    def check(self, r):
        th, t = self.th, r.get("t_s")
        if t is None:
            return
        rpm = r.get("rpm") or 0
        if rpm > 500:
            self.running_since = self.running_since if self.running_since is not None else t
        else:
            self.running_since = None
        running = self.running_since is not None and t - self.running_since >= 5

        c = r.get("coolant_C")
        if self.ep["hot"].update(c is not None and c > th["coolant_max"], t):
            self.alert(f"{r['wall']} coolant {c:.0f} °C (> {th['coolant_max']:.0f}). Overheating: "
                       f"pull over safely, idle 1 min with heater on full, then shut off",
                       f"Engine overheating, {c:.0f} degrees. Pull over safely.")
        v = r.get("module_V")
        if self.ep["vlow"].update(running and v is not None and v < th["volts_min"], t):
            self.alert(f"{r['wall']} charging voltage {v:.2f} V while running (< {th['volts_min']}): "
                       f"alternator not charging", "Battery not charging. Alternator problem.")
        if self.ep["vhigh"].update(running and v is not None and v > th["volts_max"], t):
            self.alert(f"{r['wall']} charging voltage {v:.2f} V while running (> {th['volts_max']}): "
                       f"overcharging (regulator)", "Charging voltage too high.")
        fuel = r.get("fuel_level_pct")
        if self.evap and not self.evap_warned and fuel is not None and not 25 <= fuel <= 75:
            self.evap_warned = True
            emit(f"WATCH {r['wall']} fuel level {fuel:.0f}% is outside 25–75%: the evap monitor won't run "
                 f"this drive, so it can't pass or confirm a fix")
            self.say("Fuel level out of range for the evap test.")
        cmd = r.get("cmd_lambda")
        stoich = cmd is None or 0.97 <= cmd <= 1.03
        fast = r["mph"] is not None and r["mph"] > th["lambda_mph"]
        for bank, _, _, lam_k, _ in BANKS:
            lam = r.get(lam_k)
            lean = fast and stoich and lam is not None and th["lambda_max"] < lam < 1.9
            if self.ep["lean" + bank].update(lean, t):
                self.alert(f"{r['wall']} {bank} lean: wideband λ {lam:.2f} for {th['lambda_secs']:.0f}s at "
                           f"{r['mph']:.0f} mph (closed loop wants 0.97–1.03)",
                           f"Bank {bank[1]} running lean at speed.")

    def drive_clock(self):
        """Drive time = moving time (speed above 0), never logging time: parked idle before or after (#99)."""
        if self.move_t is None:
            return "not moving yet"
        return f"drive {self.moving_s / 60:.0f}min moving"

    def summary(self, period):
        w, self.win = self.win, []
        if not w:
            return
        col = lambda k, rows=w: [r[k] for r in rows if r.get(k) is not None]
        mph, rpm = col("mph"), col("rpm")
        idle = [r for r in w if r["mph"] is not None and r["mph"] < 1 and (r.get("rpm") or 0) > 400]
        moving = [r for r in w if r["mph"] is not None and r["mph"] >= 1]

        def trims(rows):
            out = []
            for bank, s, l, _, _ in BANKS:
                vals = [r[s] + r[l] for r in rows if r.get(s) is not None and r.get(l) is not None]
                if vals:
                    out.append(f"{bank} {fmt_trim(vals)}")
            return " ".join(out) + f" ({len(rows)})" if out else "-"

        lams, xs = [], []
        for bank, _, _, lk, sk in BANKS:
            lv = [x for x in col(lk) if 0.5 <= x <= 1.9]
            if lv:
                lams.append(f"{statistics.median(lv):.3f}")
            sv = col(sk)
            if sv:
                xs.append(f"{bank} {sum(1 for a, b in zip(sv, sv[1:]) if (a - 0.45) * (b - 0.45) < 0)}")
        cool, volts = col("coolant_C"), [r["module_V"] for r in w
                                          if r.get("module_V") is not None and (r.get("rpm") or 0) > 500]
        span = f"{period / 60:.0f}min" if period >= 120 else f"{period:.0f}s"
        parts = [f"SUMMARY {w[-1]['wall']} {self.drive_clock()}, last {span} n={len(w)}",
                 f"mph {min(mph):.0f}/{statistics.mean(mph):.0f}/{max(mph):.0f}" if mph else "mph -",
                 f"rpm avg {statistics.mean(rpm):.0f} max {max(rpm):.0f}" if rpm else "rpm -",
                 f"trim idle {trims(idle)} moving {trims(moving)}",
                 f"λ med {'/'.join(lams) or '-'}",
                 f"coolant {min(cool):.0f}-{max(cool):.0f}C" if cool else "coolant -",
                 f"V {min(volts):.1f}-{max(volts):.1f}" if volts else "V -",
                 f"S2 x0.45 {' '.join(xs) or '-'}"]
        emit(" | ".join(parts))

    def ended(self, quiet):
        T = self.tot
        if not self.n_all:
            return f"ENDED no rows arrived in {quiet:.0f}s (logger never started?)"
        v = f"{T['vmin']:.1f}-{T['vmax']:.1f} V" if T["vmin"] is not None else "V -"
        cool = f"{T['cool']:.0f}" if T["cool"] is not None else "-"
        moved = (f"{self.drive_clock()} from the first move at {self.move_wall}" if self.move_t is not None
                 else "never moved")
        return (f"ENDED no new rows for {quiet:.0f}s; watched {self.first_wall}-{self.last_wall}, {moved}, "
                f"{self.n_all} rows, max {T['mph']:.0f} mph, max {T['rpm']:.0f} rpm, "
                f"coolant max {cool}C, {v}, {self.alerts} alerts")


def parse_overrides(items):
    th = dict(DEFAULTS)
    for it in items or []:
        k, _, v = it.partition("=")
        if k not in th or num(v) is None:
            sys.exit(f"--watch {it}: expected key=number, keys: {', '.join(th)}")
        th[k] = float(v)
    return th


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv")
    ap.add_argument("--every", type=float, default=300, help="seconds between SUMMARY lines (default 300)")
    ap.add_argument("--watch", nargs="*", metavar="KEY=VALUE", help="threshold overrides (see above)")
    ap.add_argument("--evap", action="store_true", help="WATCH line once if fuel level leaves 25–75%%")
    ap.add_argument("--speak", action="store_true", help="say alerts out loud")
    a = ap.parse_args()
    th = parse_overrides(a.watch)
    tail, w = Tail(a.csv), Watch(th, evap=a.evap, speak=a.speak)
    if tail.ready() and tail.from_end:   # re-armed on a saved log: its drive clock comes from the saved rows
        w.seed(drive_clock.clock(a.csv))
    caps = capture.CaptureWatch(a.csv)  # only captures written after the watch starts
    emit(f"WATCHING {a.csv} ({'from current end' if tail.header else 'waiting for file'}); "
         f"SUMMARY every {a.every:.0f}s, ENDED after {th['end']:.0f}s without rows "
         f"(up to {th['first']:.0f}s for the first row)")
    now = time.time()
    last_row = last_sum = now
    stalled, flowing = False, False
    off_said = bool(capture.read_codes_off(a.csv))   # only a code watch that stops after the watch starts
    while True:
        time.sleep(th["poll"])
        now = time.time()
        new = tail.rows()
        if new:
            if stalled:
                emit(f"RESUMED rows arriving again after {now - last_row:.0f}s")
                w.say("Data back.")
                stalled, flowing = False, False
            last_row = now
            if not flowing:
                flowing = True
                w.say("Logging. Drive when ready.")
            for r in new:
                w.add(r)
        for rec in caps.new():
            w.capture(rec)
        if not off_said and (off := capture.read_codes_off(a.csv)):   # the logger's code watch stopped
            off_said = True
            w.codes_off(off)
        quiet = now - last_row
        if not w.n_all:  # nothing yet: the logger may still be waiting for the adapter / key on
            if quiet >= th["first"]:
                emit(w.ended(quiet))
                return 0
            continue
        paused = capture.logger_paused(a.csv)   # the logger is alive, retrying an adapter that isn't answering
        if quiet >= th["end"] and not paused:
            w.summary(now - last_sum)
            emit(w.ended(quiet))
            return 0
        if quiet >= th["stall"] and not stalled:
            stalled = True
            why = ("the adapter isn't answering and the logger keeps retrying: unplug and replug it if this lasts"
                   if paused else "logger stopped, engine off, or adapter unplugged; "
                   f"will end after {th['end']:.0f}s")
            w.alert(f"{time.strftime('%H:%M:%S')} no new log rows for {quiet:.0f}s ({why})",
                    "Data stopped. Check the adapter.")
        if now - last_sum >= a.every:
            w.summary(now - last_sum)
            last_sum = now


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
