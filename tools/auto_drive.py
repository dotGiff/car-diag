#!/usr/bin/env python3
"""Start the drive log by itself when the car turns on, and stop it after the car is switched off (#85).

  ./diag <vehicle> auto_drive run                  the watcher (what the Pi service runs; fine by hand too)
  ./diag <vehicle> auto_drive status               what the watcher is doing + its last log lines
  ./diag <vehicle> auto_drive settings [k=v ...]   show or change thresholds (saved in .car-diag.json)
  pi/autodrive.sh install <vehicle> | uninstall | status    the systemd user service (Raspberry Pi guide)

Parked: every `poll_s` (5 s) it opens the port (exclusively), reads the battery voltage at the OBD port with
ATRV (the OBDLink EX answers from the port's always-live 12 V without waking the car), and closes the port
again, so a manual scan or `drive start` can take it between polls. It skips a poll when it sees another
process with the port open, and every car-diag tool opens the port exclusively, so two never share it.
Start, whichever comes first:
  - key on: the voltage stays `wake_drop_v` (0.15 V) or more under its resting level for `wake_polls` (2)
    polls in a row (modules and fuel pump waking). Only then does it ask the PCM `0100`; an answer starts the
    drive before the crank. At most `probe_cap_per_h` (4) such requests an hour; after that it waits for the
    voltage to reach `start_v` before probing on a drop again. A door/dome-light dip can cost one 0100 each
    with the key off (a sleeping ECU just doesn't answer); steady key-off voltage costs none.
  - engine running: the voltage is at or above `start_v` (13.2 V, alternator charging), confirmed by one 0100
    answer. No answer = a charger, or surface charge right after a drive: no voltage start at that level until
    the voltage is under `start_v` again or rises LEVEL_V (0.2 V) over every silent level of the last hour
    (a cycling maintainer climbs back to the same level; its usual time under `start_v` is learned, and a
    return after a much longer or shorter time is asked about once). At most `confirm_cap_per_h` (6) silent
    checks an hour, and a charger climbing level after level may use only 4 of them (START_RESERVE keeps 2 for
    the next start). The backup for a missed key on. On the first reading after the Pi boots it means
    "Pi booted after engine start".
  - the crank: a poll that lands under CRANK_V (11 V) asks 0100 once (silent = a flat battery, not a crank).
  - a drop under a charger's level that the PCM answers is labelled `car_on` (key on or running: can't tell);
    so is an answer to the periodic probe.
It then releases the port and runs the normal `drive start` (with `drive_args`), marked with the reason and
time (logs/<drive>_start.json, `drive status`). While the drive runs it never touches the port: it reads the
drive's CSV. Stop, then the normal `drive stop`:
  - no answer from the PCM (no new RPM in the log) for `no_answer_s` (60 s): key off. If the logger is still
    writing rows (its own 0100s go unanswered) that's the key off, with no extra request; if it stopped
    writing rows (stalled) the next poll asks 0100 once: silent = key off, an answer = the engine still runs
    (voltage can't tell on a smart alternator), so a new drive, at most `max_restarts` (3) times in a row.
  - RPM 0 and voltage under `stop_v` (12.8 V) for `stop_after_s` (60 s, as in #85): key on and no start, or a
    stall. Start-stop cars sit at RPM 0 and ~12.4 V at lights, so their owners set 600; when the engine runs
    again at the first check after such a stop, it logs START_STOP_ADVICE and `status` repeats it.
After an RPM-0 stop or a hand stop (`drive stop` while the engine runs) it stays disarmed until the PCM confirms
the engine is off: voltage only decides when to ask (a fall under `start_v`, or KEY_OFF_DROP_V (0.5 V) under
the highest reading since); an answer keeps it disarmed and the next check waits `offcheck_every_s` (300 s);
silence re-arms it. After a stop it ignores voltage drops for `settle_s` while the battery settles. A drive
someone started by hand is left alone. While a charger's level is held it asks 0100 every `charger_check_s`
(1200 s, inside the 6/h confirm cap): a charger can hide the key-on drop and the alternator, so such a drive
may start up to ~20 min late, and a shorter one may be missed (the documented limit). Its memory (armed, back-offs, probe count) is kept in
logs/.auto_drive.json, so a service restart in the same boot carries on where it was (pacing included); after a
reboot only the record of missed drives is kept.
`probe_every_s` > 0 also asks 0100 that often while parked (opt-in: that does reach the car with the key off).
Smart alternators (running at 12.4-13.0 V much of the time) can hide a whole drive from the voltage rules when
the key-on drop is small and no poll lands on the crank: `auto_drive status` says so when the last drive's
running volts were low, and `probe_every_s` 300 catches those drives (up to about 22 key-off 0100s an hour).
Read-only: the only OBD request is 0100 (Mode 01), through an allow-list wrapper that refuses anything else.
"""
import json
import math
import os
import shlex
import shutil
import statistics
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import platform_util as pu  # noqa: E402

# Thresholds (issue #85). 13.2 / 12.8 V fit the repo: the clear guard treats >= 13.0 V as running and
# drive_watch's charging check expects 12.8-15.0 V with the engine running.
DEFAULTS = {
    "poll_s": 5,              # ATRV this often while parked
    "start_v": 13.2,          # at or above (and the PCM answers): engine running -> start
    "stop_v": 12.8,           # RPM 0 and under this for stop_after_s -> stop
    "stop_after_s": 60,       # key on, engine off (RPM 0, low volts): stop; start-stop cars raise it (600)
    "no_answer_s": 60,        # no new RPM in the log this long -> stop (key off, or the logger stalled)
    "wake_drop_v": 0.15,      # this far under the resting voltage ...
    "wake_polls": 2,          # ... for this many polls in a row = car waking: ask 0100
    "probe_tries": 1,         # 0100 requests per wake
    "probe_gap_s": 2,
    "probe_backoff_s": 30,    # after a wake with no answer, no new probe for this long
    "probe_cap_per_h": 4,     # most 0100 requests on voltage drops per hour; then wait for >= start_v
    "probe_every_s": 0,       # opt-in: also ask 0100 this often while parked (0 = never)
    "settle_s": 60,           # after a stop, ignore voltage drops this long (battery surface charge settling)
    "start_retry_s": 60,      # after a failed `drive start`
    "confirm_cap_per_h": 6,   # most unanswered (key-off) 0100s an hour asking the PCM whether the car is on
    "offcheck_every_s": 300,  # disarmed and the PCM still answering: ask again after this long (or a 0.5 V fall)
    "charger_check_s": 1200,  # a charger's level held: ask the PCM this often anyway (its voltage hides a key on)
    "max_restarts": 3,        # restarts in a row after the log stalled with the engine running
    "charger_clear_polls": 1,  # polls under start_v that end a charger back-off (charger unplugged)
    "drive_args": [],         # extra `drive start` arguments, e.g. ["--mic", "plughw:2,0"]
}
VOLTS = ("start_v", "stop_v")                       # 9-16 V
POSITIVE = ("poll_s", "stop_after_s", "no_answer_s", "wake_drop_v")
NON_NEGATIVE = ("probe_gap_s", "probe_backoff_s", "probe_every_s", "settle_s", "start_retry_s", "offcheck_every_s",
                "charger_check_s")
COUNTS = {"wake_polls": 1, "probe_tries": 1, "probe_cap_per_h": 1, "max_restarts": 0, "charger_clear_polls": 1,
          "confirm_cap_per_h": 1}   # int, minimum
LEVEL_V = 0.2  # a silent PCM at >= start_v marks that level (a charger): ask again only once it rises this far over it
CRANK_V = 11.0  # a reading under this is the starter motor (or a flat battery): worth one PCM check
START_RESERVE = 2  # of confirm_cap_per_h, PCM checks a charger's rising levels or a flat battery may not use
CHARGER_STEP_V = 0.4  # a charger's next stage rises at most this much at once; an engine start jumps further
FORGET_LEVELS_S = 600  # away from a charger's level this long (from the first fall off it): unplugged, forget it
ADAPTER_MSGS = ("busy", "open", "none", "novolts", "ok", "io")
KEY_OFF_DROP_V = 0.5  # while disarmed: a fall this far from the highest reading = worth asking the PCM (key off?)
START_STOP_ADVICE = "This car looks like start-stop: drives were split at a stop. Set stop_after_s=600."
START_STOP_STOP_S = 600  # stop_after_s at or over this: the start-stop advice is not given
LOW_ALTERNATOR_V = 13.4  # a logged drive's median running volts under this: start_v can't catch a missed key on
UNPLUG_V = 0.1  # a charger's off phase falling this far under its usual low point: unplugged (or a key on)
MISSED_EVERY_S = 300  # a held-back possible start is recorded again after this long if it's still held back
MISSED_KEEP = 20  # most recent "possible drive not logged" events kept for `auto_drive status`
SURFACE_HOLD_S = 1800  # a "surface charge after a short drive?" line is annotated if a charger shows within this
SURFACE_FALL_V = 0.3  # ... back at its level after falling this far under it (a maintainer's cycle, not ATRV jitter)
ROUTINE_KEYS = ("charger",)  # a maintainer's usual cycle: folded in `status` and evicted first (never a possible drive)
# repeating lines (dips under a charger, and any line repeating its own last one within 2 x MISSED_EVERY_S: the hour's
# checks still used, a charger's budget, a dome light's probe cap): possible drives, shown, but evicted before the
# lines tied to one event (a surface charge, and the first line of a crank, a key-on drop, a level the PCM couldn't be
# asked about, a stalled log, the car on after a stop)
NOISE_KEYS = ("chg-dip",)  # always repeating: one line per charger session anyway (a count)
TAGS = ("charger", "noise")  # an entry's third field: its eviction tier (none = tied to one event)
SESSION_KEYS = ("charger",)  # its usual cycle: once per charger session (levels known); a dip may be a key on
CHG_DIP_S = 120  # a dip under a charger's level that comes back to it within this: a key on the voltage can't show
BAD_CONFIG = 78  # EX_CONFIG: the service unit's RestartPreventExitStatus (systemd won't restart-loop on it)
STATE = Path("logs") / ".auto_drive.json"   # cwd is the vehicle dir (diag runs us there)
LOG = Path("logs") / "auto_drive.log"


def load_settings(over):
    """DEFAULTS with `over` applied (from .car-diag.json "auto_drive"). Raises ValueError on a bad key/value."""
    if over is None:
        over = {}
    if not isinstance(over, dict):
        raise ValueError(f'"auto_drive" in .car-diag.json must be an object of settings, not {type(over).__name__}')
    s = dict(DEFAULTS)
    for k, v in over.items():
        if k not in DEFAULTS:
            raise ValueError(f"unknown auto_drive setting {k!r} (known: {', '.join(DEFAULTS)})")
        s[k] = parse_value(k, v)
    if not s["stop_v"] < s["start_v"]:
        raise ValueError(f"stop_v ({s['stop_v']}) must be under start_v ({s['start_v']})")
    return s


def parse_value(k, v):
    """One setting from JSON or the command line, checked. Raises ValueError with the key in the message."""
    want = DEFAULTS[k]
    if isinstance(want, list):
        out = list(v) if isinstance(v, list) else shlex.split(str(v))
        if not all(isinstance(x, str) for x in out):
            raise ValueError(f"{k}: must be a list of words")
        return out
    if isinstance(v, bool):
        raise ValueError(f"{k}: {v!r} is not a number")
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{k}: {v!r} is not a number") from None
    if not math.isfinite(x):
        raise ValueError(f"{k}: {v!r} must be a finite number")
    if k in COUNTS:
        if not x.is_integer() or x < COUNTS[k]:
            raise ValueError(f"{k}: {v!r} must be a whole number of at least {COUNTS[k]}")
        return int(x)
    if k in VOLTS and not 9 <= x <= 16:
        raise ValueError(f"{k}: {v!r} V is outside 9-16 V")
    if k == "wake_drop_v" and x > 3:
        raise ValueError(f"{k}: {v!r} V is too big a drop (0-3 V)")
    if k in POSITIVE and x <= 0:
        raise ValueError(f"{k}: {v!r} must be above 0")
    if k in NON_NEGATIVE and x < 0:
        raise ValueError(f"{k}: {v!r} can't be negative")
    return int(x) if isinstance(want, int) and x.is_integer() else x


# ---------------------------------------------------------------------------------------- adapter guard
class Refused(Exception):
    """A command the watcher may not send."""


ADAPTER_ONLY = {"ATI", "STI", "ATRV"}  # answered by the adapter itself; nothing goes on the car's bus


class Guarded:
    """The only way the watcher talks to the adapter. Allow-list: ATI/STI/ATRV, and 0100 only via key_on()
    (called after the voltage says the car woke or the engine runs). Everything else raises Refused."""

    def __init__(self, e):
        self.e = e

    def cmd(self, c, wait=5.0):
        n = "".join(str(c).split()).upper()  # as sent: no embedded CR can smuggle a second command
        if n not in ADAPTER_ONLY:
            raise Refused(f"{c!r} is not on the watcher's allow-list")
        return self.e.cmd(n, wait=wait)

    def volts(self):
        for line in self.cmd("ATRV", wait=2):
            try:
                return float(line.upper().rstrip("V"))
            except ValueError:
                continue
        return None

    def key_on(self):
        """Ask the PCM 0100 once. True if it answers (key on)."""
        from obd_log import ECU_OK
        return bool(ECU_OK.search(" ".join(self.e.cmd("0100", wait=10))))


# ---------------------------------------------------------------------------------------- watcher
NEVER = float("-inf")


class Watcher:
    """State machine: parked (polls volts) -> driving (reads the drive CSV, never the port) -> parked.
    "manual" = a drive someone else started: hands off until it's stopped.
    Dependencies are injected so tests drive it with a fake adapter, drive and clock.
    saved: status() from an earlier watcher in this same boot (a service restart), to carry on from."""

    def __init__(self, s, open_adapter, drive, now=time.monotonic, wall=datetime.now, sleep=time.sleep,
                 log=print, port_busy=lambda: False, saved=None):
        self.s, self.open_adapter, self.drive = s, open_adapter, drive
        self.now, self.wall, self.sleep, self.log, self.port_busy = now, wall, sleep, log, port_busy
        self.state = "parked"
        self.last_volts = self.prev_volts = None
        self.said = {}               # message group -> last one-off message key (see _once)
        self.missed = []             # [time, why]: possible starts held back (caps, charger, disarmed); status shows
        self.missed_at = {}          # reason key -> when it was last recorded (MISSED_EVERY_S)
        self.missed_v = {}           # reason key -> the voltage its hold-back's last event line was about
        self.moved_at = {}           # reason key -> when a voltage move last wrote its line again as an event
        self.event_v = (NEVER, None)  # (when, volts) of the last event line about a voltage, any key
        self.last_answer = self.off_since = self.row_id = self.last_row = None
        self.rebooted = False  # restored from a watcher of an earlier boot (see saved_state)
        self._fresh()
        if saved:
            self._restore(saved)
        if drive.is_running():
            self._adopt()

    def _fresh(self):
        self.first = True            # no reading yet since the Pi booted
        self.rpm0_stop = False       # stopped by the RPM-0 backstop; the next PCM check tells start-stop from key on
        self.armed = True            # False after an engine-off / hand stop until the PCM is silent (key off)
        self.peak = None             # highest reading while disarmed since the last check (a fall from it = ask)
        self.recent = deque(maxlen=3)  # resting voltages (the baseline a key-on drop is measured from)
        self.dips = 0                # polls in a row under the baseline by wake_drop_v
        self.below = 0               # polls in a row under start_v (clears a charger back-off)
        self.quiet_until = self.next_probe = self.retry_at = self.next_offcheck = self.next_charger_check = NEVER
        self.chg_dip = None          # (since, level) a dip under a charger's level (recorded if it comes back)
        self.surface = None          # (since, volts, entry) a "surface charge after a short drive?" line to check
        self.session = set()         # routine charger lines already recorded while its levels are known
        self.dip_entry = None        # (entry, count, first HH:MM) the charger session's one chg-dip line
        self.stale = False           # last_volts is from before a drive: not a "previous poll"
        self.back = False            # this poll: back at a charger's level after a real fall
        self.asked_silent = False    # this poll: a PCM check was made and came back silent
        self.top_at = None           # last poll at (or over) the highest known charger level
        self.blocked_v = None        # >= start_v but silent at this level: no voltage start until under start_v
        self.silent = []             # (time, volts) of silent PCM checks at >= start_v in the last hour
        self.offs = []               # seconds away from a charger's level before it came back (its cycle)
        self.low_point = None        # lowest reading in a charger's usual off phases
        self.away = None             # [since, lowest reading] while away from a known charger level
        self.confirms = []           # times of 0100s confirming >= start_v (hourly cap)
        self.paced = []              # times of the silent paced checks under a charger (part of confirms)
        self.saved_answer = self.saved_off = None  # a running drive's timers, from before a service restart
        self.last_probe = NEVER
        self.probes = []             # times of 0100 requests made on voltage drops (for the hourly cap)
        self.capped = False
        self.restarts = 0            # restarts in a row after a stalled log (engine confirmed still running)
        self.stalled = False
        self.check_stall = False     # after a no-data stop: is it key off, or a stalled log with the engine on?

    # ------------------------------------------------------------------ memory across a service restart
    DEADLINES = {"retry_at": "start_retry_s", "next_probe": "probe_backoff_s", "quiet_until": "settle_s",
                 "next_offcheck": "offcheck_every_s", "next_charger_check": "charger_check_s"}

    def status(self):
        now, wall = self.now(), self.wall().timestamp()
        w = lambda t: None if t == NEVER else round(wall + (t - now), 1)  # noqa: E731
        return {"state": self.state, "armed": self.armed, "last_volts": self.last_volts,
                "updated": self.wall().strftime("%Y-%m-%d %H:%M:%S"),
                "capped": self.capped, "restarts": self.restarts, "stalled": self.stalled,
                "check_stall": self.check_stall, "below": self.below,
                "probes": [w(t) for t in self.probes], "confirms": [w(t) for t in self.confirms],
                "paced": [w(t) for t in self.paced],
                "blocked_v": self.blocked_v, "peak": self.peak,
                "silent": [[w(t), v] for t, v in self.silent], "missed": self.missed,
                "offs": self.offs, "low_point": self.low_point, "last_probe": w(self.last_probe),
                "ages": self._ages(), "stale": self.stale, "top_at": None if self.top_at is None else w(self.top_at),
                "away": [w(self.away[0]), self.away[1]] if self.away else None,
                "last_answer": w(self.last_answer) if self.state == "driving" and self.last_answer is not None else None,
                "off_since": w(self.off_since) if self.state == "driving" and self.off_since is not None else None,
                **{k: w(getattr(self, k)) for k in self.DEADLINES}}

    def _ages(self):
        """Seconds since each of this hour's 0100s (and the last probe, each missed-line key) on
        the watcher's own monotonic clock: after a reboot (no RTC: the wall clock can jump) they are placed that
        long before now, so the hourly caps keep counting them (downtime counts as zero: conservative). Not the
        charger levels: a reboot is often the crank browning the Pi out, after the charger was unplugged."""
        now = self.now()
        age = lambda t: round(now - t, 1)  # noqa: E731
        return {"probes": [age(t) for t in self.probes], "confirms": [age(t) for t in self.confirms],
                "paced": [age(t) for t in self.paced],
                "last_probe": None if self.last_probe == NEVER else age(self.last_probe),
                "missed_at": {k: age(t) for k, t in self.missed_at.items() if now - t < 3600}}

    def _restore_ages(self, ages):
        """After a reboot: this hour's checks from their ages (see _ages). Anything unreadable is skipped."""
        if not isinstance(ages, dict):
            return
        now = self.now()

        def ok(a):
            return isinstance(a, (int, float)) and not isinstance(a, bool) and math.isfinite(a) and 0 <= a < 3600

        def times(k):
            xs = ages.get(k) if isinstance(ages.get(k), list) else []
            return [now - a for a in xs if ok(a)]
        self.probes, self.confirms, self.paced = times("probes"), times("confirms"), times("paced")
        if ok(ages.get("last_probe")):
            self.last_probe = now - ages["last_probe"]
        m = ages.get("missed_at") if isinstance(ages.get("missed_at"), dict) else {}
        self.missed_at = {str(k): now - a for k, a in m.items() if ok(a)}

    def _restore(self, st):
        """Carry on from status() saved by the last watcher in this boot. Every field is type-checked (a
        wrong type keeps the fresh default) and deadlines are clamped to now + their setting; anything
        unreadable means a fresh start, with one log line, never a crash."""
        if isinstance(st, dict) and st.get("reboot") is True:  # a new boot: the record of missed drives, and
            self.missed = self._read_missed(st)  # this hour's 0100s (a reboot loop mustn't reset the battery caps)
            self.rebooted = True
            self._restore_ages(st.get("ages"))
            return
        try:
            if not isinstance(st, dict):
                raise ValueError(f"not an object ({type(st).__name__})")
            now, wall = self.now(), self.wall().timestamp()

            def finite(x):
                return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

            def flag(k, default):
                return st[k] if isinstance(st.get(k), bool) else default

            def count(k):
                x = st.get(k)
                return x if isinstance(x, int) and not isinstance(x, bool) and x >= 0 else 0

            self.armed = st["armed"] if isinstance(st.get("armed"), bool) else "armed" not in st  # junk = disarmed
            self.capped = flag("capped", False)
            self.stalled = flag("stalled", False)
            self.check_stall = flag("check_stall", False)
            self.restarts = min(count("restarts"), self.s["max_restarts"])
            self.below = count("below")
            for k, setting in self.DEADLINES.items():
                x = st.get(k)
                if finite(x):
                    setattr(self, k, min(now + (x - wall), now + self.s[setting]))
            def times(k):
                xs = st.get(k) if isinstance(st.get(k), list) else []
                return [now + (x - wall) for x in xs if finite(x) and now - 3600 < now + (x - wall) <= now]

            self.probes, self.confirms, self.paced = times("probes"), times("confirms"), times("paced")
            b = st.get("blocked_v")
            self.blocked_v = float(b) if finite(b) and 9 <= b <= 16 else None
            xs = st.get("silent") if isinstance(st.get("silent"), list) else []
            self.silent = [(now + (x[0] - wall), float(x[1])) for x in xs
                           if isinstance(x, list) and len(x) == 2 and finite(x[0]) and finite(x[1])
                           and 9 <= x[1] <= 16 and now - 3600 < now + (x[0] - wall) <= now]
            xs = st.get("offs") if isinstance(st.get("offs"), list) else []
            self.offs = [float(x) for x in xs if finite(x) and 0 < x <= 3600][-6:]
            lp = st.get("low_point")
            self.low_point = float(lp) if finite(lp) and 9 <= lp <= 16 else None
            a = st.get("away")
            self.away = ([now + (a[0] - wall), float(a[1])] if isinstance(a, list) and len(a) == 2 and finite(a[0])
                         and finite(a[1]) and 9 <= a[1] <= 16 and now - 3600 < now + (a[0] - wall) <= now else None)
            self.missed = self._read_missed(st)
            lv = st.get("last_volts")  # the previous poll across a restart: a short drive while the service was
            self.last_volts = float(lv) if finite(lv) and 0 < lv < 20 else None  # down still shows as a rise
            self.stale = flag("stale", False)
            ta = st.get("top_at")
            self.top_at = max(now - 3600, min(now, now + (ta - wall))) if finite(ta) else None
            lp = st.get("last_probe")  # periodic probe pacing: a restart loop must not probe on every start
            if finite(lp):
                self.last_probe = max(now - 3600, min(now, now + (lp - wall)))
            p = st.get("peak")
            self.peak = float(p) if finite(p) and 9 <= p <= 16 and not self.armed else None
            for k, attr in (("last_answer", "saved_answer"), ("off_since", "saved_off")):
                x = st.get(k)
                if finite(x):
                    setattr(self, attr, max(now - 3600, min(now, now + (x - wall))))
        except Exception as ex:  # noqa: BLE001  (a corrupt file must never stop the watcher)
            self._fresh()
            self.log(f"Couldn't read the saved watcher state ({ex}); starting fresh.")
        self.first = False  # same boot: a running engine now is not "Pi booted after engine start"
        self.log(f"Carrying on from the last watcher in this boot (armed: {self.armed}).")

    @staticmethod
    def _read_missed(st):
        xs = st.get("missed") if isinstance(st.get("missed"), list) else []
        return Watcher._trim([[str(x[0]), str(x[1])] + ([x[2]] if len(x) == 3 and x[2] in TAGS else [])
                              for x in xs if isinstance(x, list) and len(x) in (2, 3)])

    # ------------------------------------------------------------------ helpers
    def _once(self, key, msg):
        """Log a repeating condition once until another message of its group (adapter / decision) is logged."""
        group = "adapter" if key in ADAPTER_MSGS else "why"
        if self.said.get(group) != key:
            self.log(msg)
            self.said[group] = key

    def _adopt(self):
        if self.drive.started_by_watcher():
            self.log("A drive this watcher started is still running: watching its log.")
            self._driving_from(self.now())
            if self.saved_answer is not None:  # a service restart mid-drive doesn't restart the stop timers
                self.last_answer, self.off_since = self.saved_answer, self.saved_off
            self.saved_answer = self.saved_off = None
        else:
            self.log("A drive started by hand is running: leaving it alone until it's stopped.")
            self.state = "manual"

    def _driving_from(self, t):
        self.stale = True  # the next parked poll has no previous reading (nothing polls ATRV during a drive)
        self.surface = None  # a drive's own voltages say nothing about an earlier surface-charge line
        self.state, self.last_answer, self.off_since, self.row_id, self.last_row = "driving", t, None, None, None

    # ------------------------------------------------------------------ one poll
    def tick(self):
        """One step. Returns the seconds to wait before the next."""
        {"parked": self._parked, "driving": self._driving, "manual": self._manual}[self.state]()
        return self.s["poll_s"]

    def _manual(self):
        if self.drive.is_running():
            return
        self.log("The hand-started drive has stopped: watching again (after the engine has been off).")
        self._after_stop(engine_off=True)

    def _parked(self):
        if self.drive.is_running():
            return self._adopt()
        if self.port_busy():
            return self._once("busy", "The adapter port is in use by another program: not touching it.")
        try:
            e = self.open_adapter()
        except OSError as ex:  # busy (exclusive lock), unplugged mid-open, permission; SerialException is an OSError
            return self._once("open", f"Can't open the adapter ({ex}); retrying.")
        if e is None:
            return self._once("none", "No answering adapter (unplugged, or its OBD plug isn't in the car).")
        trigger = None
        try:
            g = Guarded(e)
            v = g.volts()
            if v is None:
                return self._once("novolts", "The adapter didn't answer ATRV; retrying.")
            self._once("ok", f"Adapter answering: {v:.1f} V. Watching for key on.")
            self.prev_volts, self.last_volts = (None if self.stale else self.last_volts), v
            self.stale = False
            self.back, self.asked_silent, cand = False, False, self.surface  # (judged on this poll even if it
            # records a new one)
            trigger = self._decide(g, v)
            if trigger is None and self.state == "parked" and cand is not None:  # (a start isn't a charger)
                if self._check_surface(cand, v, self.back) and self.surface is cand:
                    self.surface = None
        except OSError as ex:  # unplugged / I/O error mid-poll: drop this poll, keep watching
            self._once("io", f"The adapter stopped answering mid-poll ({ex}); retrying.")
            trigger = None
        finally:
            try:
                e.close()  # always release the port before anything else can want it
            except Exception:  # noqa: BLE001
                pass
        if trigger:
            self._start(*trigger)

    def _confirm(self, g, v, mark=True):
        """One 0100 asking the PCM whether the car is on. A silent one (key off) counts toward confirm_cap_per_h;
        silent at or above start_v also marks that level as a charger / surface charge (unless not `mark`: the
        paced check under a known charger, which must not keep an unplugged charger's levels alive)."""
        if g.key_on():  # an awake PCM: no key-off exposure, so not counted (answered checks are paced elsewhere)
            self.blocked_v = None
            return True
        now = self.now()
        self.asked_silent = True
        self.confirms = [t for t in self.confirms if now - t < 3600] + [now]
        if v >= self.s["start_v"] and mark:
            self.blocked_v = v if self.blocked_v is None else max(self.blocked_v, v)
            self.silent.append((now, v))
        return False

    def _missed(self, key, why, v=None):
        """A possible start held back (a cap, a charger's level, disarmed with the PCM answering): never silent.
        Recorded with its time for `auto_drive status`, again every MISSED_EVERY_S while it's still held back."""
        now = self.now()
        self.last_entry = None
        held = now - self.missed_at.get(key, NEVER) <= 2 * MISSED_EVERY_S + 60  # the same hold-back goes on
        # a held-back line about a voltage is written again at once, as a new event, only when the voltage crosses
        # start_v upward, or jumps more than a charger's stage (CHARGER_STEP_V) over the last event line about a
        # voltage while that was a parked level (under start_v + CHARGER_STEP_V: surface charge, a charger's float):
        # an engine started under a cap. At most once per MISSED_EVERY_S, so a regulating alternator or a hunting
        # or stepping charger can't flood the list
        lv = self.missed_v.get(key)
        ev = self.event_v[1] if now - self.event_v[0] <= 2 * MISSED_EVERY_S + 60 else None  # any key's, lately
        ref = None if lv is None else max(lv, ev or lv)
        moved = held and v is not None and lv is not None and (
            lv < self.s["start_v"] <= v
            or ref < self.s["start_v"] + CHARGER_STEP_V - 1e-9 and v > ref + CHARGER_STEP_V + 1e-9) \
            and now - self.moved_at.get(key, NEVER) >= MISSED_EVERY_S
        if now - self.missed_at.get(key, NEVER) < MISSED_EVERY_S and not moved:
            return None
        if key in SESSION_KEYS:  # a maintainer's cycle repeats all day: once while its levels are known
            if key in self.session:
                return None
            self.session.add(key)
        # a repeat of the same hold-back (a dome light's probe cap, a flat battery's crank cap, every
        # MISSED_EVERY_S) is noise; its first line, and every surface-charge line, is tied to one event
        repeat = key != "surface" and not moved and held
        self.missed_at[key] = now
        if moved:
            self.moved_at[key] = now
        if v is not None and not repeat:  # the voltage of the hold-back's last event line
            self.missed_v[key] = v
            self.event_v = (now, v)
        t = self.wall()
        entry = [t.strftime("%Y-%m-%d %H:%M:%S"), why] + (
            ["charger"] if key in ROUTINE_KEYS else ["noise"] if key.startswith(NOISE_KEYS) or repeat else [])
        if key == "chg-dip":  # one line per charger session: the count, first and last
            if self.dip_entry is not None and self.dip_entry[0] in self.missed:
                old, n, first = self.dip_entry
                self.missed.remove(old)
                n += 1
                entry[1] = f"{n} dips under a charger's level since {first}, the last {why}"
            else:
                n, first = 1, t.strftime("%H:%M")
            self.dip_entry = (entry, n, first)
        self.missed = self._trim(self.missed + [entry])
        self.log(f"Possible drive at {t.strftime('%H:%M')} not logged: {why}")
        self.last_entry = entry
        return None  # (callers return it: no start)

    @staticmethod
    def _trim(missed):
        """Keep MISSED_KEEP, dropping the oldest of the lowest tier first: a maintainer's routine cycle, then the
        repeating lines, then those tied to one event (so noise never pushes out a surface or crank line)."""
        missed = list(missed)
        while len(missed) > MISSED_KEEP:
            for tag in TAGS + (None,):
                i = next((i for i, m in enumerate(missed) if (m[2] if len(m) > 2 else None) == tag), None)
                if i is not None:
                    del missed[i]
                    break
        return missed

    def _charger_checks(self):
        """Silent checks this hour that count against the charger budget: the paced ones come first (their own
        3 an hour), so they don't use up what a charger's new levels may spend."""
        now = self.now()
        return len(self.confirms) - len([t for t in self.paced if now - t < 3600 and t in self.confirms])

    def _wall_at(self, t):
        return (self.wall() + timedelta(seconds=t - self.now())).strftime("%H:%M") if t != NEVER else "?"

    def _check_surface(self, cand, v, back):
        """A surface-charge line that turns out to look like a charger (the voltage back at its level after a real
        fall, a maintainer's cycle; or rising over it with the PCM asked on this poll and silent) gets "(probably a
        battery charger: ...)" added. A rise the PCM wasn't asked about (hourly checks used) says nothing either
        way: no note. The line stays in `missed` either way: a charger plugged in after a short drive mustn't hide
        that drive. Returns True when the line is settled (annotated, or SURFACE_HOLD_S passed)."""
        since, lv, entry = cand
        rose = v >= lv + LEVEL_V - 1e-9 and self.asked_silent
        why = ("back at that level after falling under it" if back
               else f"it rose to {v:.1f} V with the PCM silent" if rose else None)
        if why and entry in self.missed:
            entry[1] += f" (probably a battery charger: {why})"
            self.log(f"The possible drive at {entry[0][11:16]}: probably a battery charger ({why}); kept in the "
                     "missed list.")
        return bool(why) or self.now() - since >= SURFACE_HOLD_S

    def _levels(self):
        return ([self.blocked_v] if self.blocked_v is not None else []) + [lv for _t, lv in self.silent]

    def _at_level(self, v):
        """At a known charger level (within LEVEL_V either way), not just under it."""
        return any(abs(v - lv) < LEVEL_V - 1e-9 for lv in self._levels())

    def _known_level(self, v):
        """A level where the PCM was silent (this episode, or within the hour): a charger, not the engine."""
        levels = ([self.blocked_v] if self.blocked_v is not None else []) + [lv for _t, lv in self.silent]
        # only a rise of LEVEL_V over the charger's level is new (the alternator); anything under it is the charger
        # (or a maintainer's off phase) with some load on. A key on under a charger is caught by the crank poll.
        return any(v < lv + LEVEL_V - 1e-9 for lv in levels)

    def _key_off(self):
        """The PCM is silent: the key is off. Restart counts and the probe cap start over."""
        self.restarts, self.stalled = 0, False
        if self.capped:
            self.capped = False
            self.log("Key off confirmed (PCM silent): voltage-drop probes allowed again.")

    def _ask(self, g, count):
        """One 0100. count: it's a voltage-drop probe (goes toward the hourly cap)."""
        if count:
            self.probes.append(self.now())
        return g.key_on()

    def _decide(self, g, v):
        s, now = self.s, self.now()
        first, self.first = self.first, False
        dipped = self.dips > 0  # the last poll was under the resting / charger level (a key on?)
        self.probes = [t for t in self.probes if now - t < 3600]
        self.confirms = [t for t in self.confirms if now - t < 3600]
        self.silent = [(t, lv) for t, lv in self.silent if now - t < 3600]
        high = v >= s["start_v"]
        charger = high and self._known_level(v)  # >= start_v at a level where the PCM was silent: a charger
        # back at a charger's level after time away from it: its usual cycle (same length, no deeper fall), or
        # unplugged and now a key on with the engine at that level? The unknown case asks the PCM once.
        reentry = off = low = None
        at = high and self._at_level(v)
        # a dip under a charger's level that comes back to it: maybe a key on, too short or small to ask about
        p = self.prev_volts
        if self.chg_dip is None and p is not None and p >= s["start_v"] and self._at_level(p) \
                and p - v >= s["wake_drop_v"] - 1e-9:
            self.chg_dip = (now, p)
        elif self.chg_dip is not None and (at or now - self.chg_dip[0] > CHG_DIP_S):
            since, lv = self.chg_dip
            self.chg_dip = None
            if at and now - since <= CHG_DIP_S:
                self._missed("chg-dip", f"a {now - since:.0f} s dip under a charger's {lv:.1f} V (key on?), not "
                                        "asked: the next paced PCM check is due by "
                                        f"{self._wall_at(self.next_charger_check)}")
        # (a dip that stayed >= start_v is a load on the charger, a dome light: the same level, not a re-entry)
        if at and self.away is not None and self.away[1] < s["start_v"]:
            off, low = now - self.away[0], self.away[1]
            usual = statistics.median(self.offs) if self.offs else None  # a maintainer's cycle is regular
            if (usual is not None and 0.6 * usual - s["poll_s"] <= off <= 1.5 * usual + 2 * s["poll_s"]
                    and (self.low_point is None or low >= self.low_point - UNPLUG_V)):
                self.offs = (self.offs + [off])[-6:]
                # still cycling: keep its level known past the hour (else its next climb costs a check, and a key
                # on during that climb would look like a running engine)
                self.silent = [(now if v < lv + LEVEL_V else t, lv) for t, lv in self.silent]
                self._missed("charger", f"{v:.1f} V, back at the charger's level after {off:.0f} s: taken as its "
                                        "usual cycle, the PCM not asked")
            elif self._charger_checks() >= max(1, s["confirm_cap_per_h"] - START_RESERVE):
                self._missed(f"chg-back{v:.1f}", f"{v:.1f} V, back at a charger's level after {off:.0f} s away, "
                                                 f"and {len(self.confirms)} PCM checks this hour are used: taken as "
                                                 f"the charger, keeping {START_RESERVE} for the next start")
            else:
                charger, reentry = False, off
        self.back = at and off is not None and low is not None and low <= v - SURFACE_FALL_V
        if at:
            self.away = None
        elif self._levels():
            if self.away is None:
                self.away = [now, v]  # the forget timer starts at the fall from the charger's level (unplug)
            self.away[1] = min(self.away[1], v)
            if now - self.away[0] >= FORGET_LEVELS_S:  # away this long: unplugged; forget its levels and cycle
                self.silent, self.blocked_v, self.offs, self.low_point, self.away = [], None, [], None, None
                charger = high and self._known_level(v)
        levels = self._levels()
        if not levels:
            self.top_at = None
        elif self.top_at is None or v >= max(levels) - LEVEL_V + 1e-9:
            self.top_at = now  # at the charger's top level (a steady charger, a maintainer's climb, a ramp's stage)
        elif now - self.top_at >= FORGET_LEVELS_S:
            # no rise back to its top level this long: unplugged, with surface charge (or a load) sitting at one of
            # its lower stages, so the fall-off-a-level timer never starts. Keep only the level it sits at (silent
            # there before); the higher ones (where the engine may run) are asked about again.
            keep = [lv for lv in levels if abs(v - lv) < LEVEL_V - 1e-9][:1] if high else []
            self.silent, self.blocked_v = [(now, lv) for lv in keep], (keep[0] if keep else None)
            self.offs, self.low_point, self.away, self.top_at = [], None, None, (now if keep else None)
            self.log(f"{v:.1f} V, not back at the charger's top level for {FORGET_LEVELS_S // 60} min: taken as "
                     "unplugged; its higher levels are asked about again.")
            charger = high and self._known_level(v)
        if not self._levels():
            self.session.clear()
            self.dip_entry = None  # a new charger session (or none): its routine lines may be recorded again
        if self.capped and len(self.probes) < s["probe_cap_per_h"]:
            self.capped = False
            self.log("An hour since the probe cap was reached: voltage-drop probes allowed again.")
        if high:
            self.below = 0
            if not charger:  # a fall from the alternator's level isn't key on; a fall under a charger can be
                self.quiet_until = max(self.quiet_until, now + s["settle_s"])
            if self.capped and self.armed and not charger:
                self.capped = False
                self.log(f"{v:.1f} V: voltage-drop probes allowed again.")
        else:
            self.below += 1
            if self.blocked_v is not None and self.below >= s["charger_clear_polls"]:
                self.blocked_v = None
                self.log(f"{v:.1f} V, under {s['start_v']:.1f} V again: voltage starts allowed again.")
        if self.check_stall:  # the poll after a no-data stop: key off, or a stalled log with the engine on?
            # voltage can't tell (smart alternators, start-stop): the PCM decides
            if len(self.confirms) >= s["confirm_cap_per_h"]:
                return self._missed("stall-cap", f"the drive log stopped and {len(self.confirms)} PCM checks "
                                                 "this hour are used: asking whether the engine still runs when one "
                                                 "frees up")
            on = self._confirm(g, v)  # an adapter error here keeps check_stall: asked again on the next poll
            self.check_stall = False
            if on:
                if self.restarts >= s["max_restarts"]:
                    self._disarm()
                    return self._missed("restart-cap", f"the drive log stopped {self.restarts + 1} times in a row "
                                                       "with the engine running: no more restarts until the key is off")
                self.restarts += 1
                self.stalled = True
                return "engine_running", "restarted: the drive log stopped updating while the engine ran"
            self._key_off()
            if high:
                self.log(f"{v:.1f} V after key off but the PCM is silent (surface charge or a charger): "
                         f"no voltage start at that level until it's under {s['start_v']:.1f} V or rises "
                         f"{LEVEL_V} V.")
                return None
        # resting baseline (the poll that re-arms after a hand stop resets it to that reading)
        base = max(self.recent) if self.recent else None
        if not high and base is not None and base >= s["start_v"]:
            base = None  # from a charger's level to under start_v: unplugged (or its off phase), a new resting level
            self.recent.clear()
        if high and not charger:
            self.recent.clear()
            self.dips = 0
        elif base is not None and base - v >= s["wake_drop_v"] - 1e-9:
            self.dips += 1
        else:
            self.dips = 0
            self.recent.append(v)
        if not self.armed:  # after a hand stop / engine-off stop: wait for the PCM to go silent (key off)
            if self.peak is None or v > self.peak:
                self.peak = v
            fell = self.peak - v >= KEY_OFF_DROP_V - 1e-9
            # first check: under start_v or a fall from the peak; then every offcheck_every_s whatever the volts
            # (key off right after an engine-off stop can leave surface charge at 13.2 V with no fall)
            due = now >= self.next_offcheck and (not high or self.next_offcheck != NEVER)
            if not (fell or due):
                return None
            if len(self.confirms) >= s["confirm_cap_per_h"]:
                return self._missed("off-cap", f"{v:.1f} V after a stop, and {len(self.confirms)} PCM checks this "
                                               "hour are used: can't ask whether the key is off yet")
            rpm0, self.rpm0_stop = self.rpm0_stop, False
            if self._confirm(g, v):
                self.peak, self.next_offcheck = v, now + s["offcheck_every_s"]
                if rpm0 and v >= s["stop_v"] and s["stop_after_s"] < START_STOP_STOP_S:  # the engine runs again
                    self.log(f"Advice: {START_STOP_ADVICE}")
                return self._missed("disarmed", f"{v:.1f} V and the PCM still answers after a stop: the car is on, "
                                                "and it's not being logged until the key goes off")
            self.armed, self.peak, self.next_offcheck = True, None, NEVER
            self.recent.clear()  # key off: this reading is the new resting level, not a drop from the running one
            self.recent.append(v)
            self.dips = 0
            self._key_off()
            self.log(f"Key off ({v:.1f} V, PCM silent): ready to start the next drive.")
            return None
        if now < self.retry_at:
            return None
        if first and self.rebooted and not high and v >= CRANK_V:  # the first reading after a reboot (the crank can
            # brown the Pi out, and a smart alternator's low phase or a charger's level shows nothing): ask once
            if len(self.confirms) >= s["confirm_cap_per_h"]:
                self._missed("boot-cap", f"{v:.1f} V at the first reading after a reboot, and "
                                         f"{len(self.confirms)} PCM checks this hour are used: can't ask whether "
                                         "the car is on", v)
            elif self._confirm(g, v):
                self.log(f"Pi booted with the car on ({v:.1f} V at the first reading): the crank isn't in this log.")
                return "booted_running", f"Pi booted with the car on ({v:.1f} V at the first reading, PCM answered 0100)"
        # a charger's level held: its voltage can hide a key on and the alternator, so ask the PCM on a timer
        if not self._levels() or not s["charger_check_s"]:
            self.next_charger_check = NEVER
        elif self.next_charger_check == NEVER:
            self.next_charger_check = now + s["charger_check_s"]
        elif now >= self.next_charger_check and len(self.confirms) >= s["confirm_cap_per_h"]:
            p = self.prev_volts  # a step up to a new level isn't waited on here: it's recorded below (ccap) at once
            if not (high and p is not None and v >= p + LEVEL_V - 1e-9 and not self._known_level(v)):
                return self._missed("chg-paced", f"{v:.1f} V with a charger's or surface-charge level held, and "
                                                 f"{len(self.confirms)} PCM checks this hour are used: the paced "
                                                 "check waits for a free one")
        elif now >= self.next_charger_check:
            self.next_charger_check = now + s["charger_check_s"]
            self.chg_dip = None
            self.paced = [t for t in self.paced if now - t < 3600] + [now]  # (only counted if silent)
            if self._confirm(g, v, mark=False):
                return "car_on", (f"started on the paced PCM check at {v:.1f} V (0100 answered: key on or running; "
                                  f"a charger's or surface-charge level over {s['start_v']:.1f} V hid the key on)")
            return None
        if high and not charger:
            p = self.prev_volts  # straight up from a charger's level: its next stage, not a start after a key on
            ramp = (p is not None and p >= s["start_v"] and self._known_level(p) and not dipped
                    and v - p <= CHARGER_STEP_V)  # a bigger jump is an alternator taking over: worth the reserve
            if ramp and self.silent and self._charger_checks() >= max(1, s["confirm_cap_per_h"] - START_RESERVE):
                self.blocked_v = max(self.blocked_v or 0.0, v)  # its level from now on (a drop under it = key on?)
                self.away = None
                return self._missed(f"chg-budget{v:.1f}", f"{v:.1f} V, a new level straight up from a charger's, "
                                                          f"and {len(self.confirms)} PCM checks this hour are used: "
                                                          f"taken as the charger, keeping {START_RESERVE} for the "
                                                          "next start")
            if len(self.confirms) >= s["confirm_cap_per_h"]:
                return self._missed("ccap", f"{v:.1f} V, and {len(self.confirms)} PCM checks this hour are used: "
                                            "can't ask whether the engine runs", v)
            if self._confirm(g, v):
                if reentry is not None:  # back at a charger's level: the key-on drop and the engine look alike
                    return "car_on", (f"started with a charger connected ({v:.1f} V after {reentry:.0f} s under "
                                      f"{s['start_v']:.1f} V, PCM answered 0100: key on or running)")
                if first:
                    self.log(f"Pi booted after engine start ({v:.1f} V at the first reading): "
                             "the crank isn't in this log.")
                    return "booted_running", f"Pi booted after engine start ({v:.1f} V at the first reading)"
                if p is None or v < p + LEVEL_V - 1e-9:  # no rise from the last poll: surface charge with the key
                    # on (or a start the volts don't show): the PCM says only that the car is on
                    return "car_on", (f"started at {v:.1f} V with no rise from the last reading (PCM answered 0100: "
                                      "key on or running)")
                if self._levels() or self.away is not None:  # a charger connected or just off its level: its
                    # next stage or return and a key on look alike
                    return "car_on", (f"started at {v:.1f} V, up from a charger's level (PCM answered 0100: key on "
                                      "or running)")
                return ("engine_running",
                        f"started after the engine was already running ({v:.1f} V charging; key on was missed)")
            if reentry is not None:  # the charger back after `off` s away: that's its cycle
                self.offs = (self.offs + [off])[-6:]
                self.low_point = low if self.low_point is None else min(self.low_point, low)
            self.away = None
            self.log(f"{v:.1f} V but the PCM didn't answer 0100: a battery charger, not the engine. No start on "
                     f"voltage at that level until it's under {s['start_v']:.1f} V or rises {LEVEL_V} V.")
            fell = reentry is not None and low <= v - SURFACE_FALL_V + 1e-9  # (a real fall, not ATRV jitter)
            if fell or (reentry is None and p is not None and p < s["start_v"]):  # up from resting: the surface charge
                # a short drive leaves (its key on and crank fell between polls, a smart alternator under the resting
                # level), or a charger plugged in / its cycle. It is annotated if it acts like a charger
                # (_check_surface). (No previous poll: just after a drive.)
                frm = (f"back at a charger's level after {reentry:.0f} s down to {low:.1f} V" if fell
                       else f"up from {p:.1f} V")
                self._missed("surface", f"{v:.1f} V with the PCM silent, {frm}: the surface charge after a short "
                                        "drive that wasn't seen, or a charger plugged in or cycling")
                if self.last_entry:
                    self.surface = (now, v, self.last_entry)
            return None
        if v < CRANK_V:  # a poll landed on the crank (or a flat battery)
            if self.prev_volts is not None and self.prev_volts < CRANK_V:
                return None  # still under it: a flat battery (a crank is 1-4 s), asked when it fell under
            if len(self.confirms) >= s["confirm_cap_per_h"] - START_RESERVE:  # a flat battery bobbing around
                # CRANK_V may not use the checks kept for a start at >= start_v
                return self._missed("crank-cap", f"{v:.1f} V (a crank?), and {len(self.confirms)} PCM checks this "
                                                 f"hour are used ({START_RESERVE} kept for >= {s['start_v']:.1f} V): "
                                                 "not asked")
            if self._confirm(g, v):
                return "key_on", f"started at the crank ({v:.1f} V, PCM answered 0100)"
            self._once("flat", f"{v:.1f} V with the PCM silent: a flat battery, not a crank.")
            return None
        wake = self.dips >= s["wake_polls"] and now >= self.quiet_until and now >= self.next_probe
        if wake and (self.capped or len(self.probes) >= s["probe_cap_per_h"]):
            self.capped = True
            self._missed("probe-cap", f"the voltage dropped {base - v:.2f} V (key on?), but {s['probe_cap_per_h']} "
                                      f"probes this hour found none: waiting for {s['start_v']:.1f} V instead")
            wake = False
        periodic = s["probe_every_s"] > 0 and now - self.last_probe >= s["probe_every_s"]
        if not (wake or periodic):
            return None
        why = f"voltage {base - v:.2f} V under resting for {self.dips} polls" if wake else "periodic probe"
        for i in range(s["probe_tries"]):
            if wake and len(self.probes) >= s["probe_cap_per_h"]:
                break
            answered = self._ask(g, count=wake)
            self.last_probe = now  # only once a probe got through: an adapter error mid-probe retries it
            if answered:
                if wake and base >= s["start_v"]:  # a drop under a charger's level: key on, or an alternator step
                    return "car_on", f"started with a charger connected ({why}, PCM answered 0100: key on or running)"
                if wake:
                    return "key_on", f"started at key on ({why}, PCM answered 0100)"
                return ("car_on", "started on a periodic 0100 (the car was on: key on or engine running; "
                                          "the key-on drop was missed)")
            if i + 1 < s["probe_tries"]:
                self.sleep(s["probe_gap_s"])
        self.dips = 0
        self.recent.clear()
        self.recent.append(v)  # this is the new resting level
        if wake:  # a failed periodic probe doesn't hold off the next key-on drop
            self.next_probe = self.now() + s["probe_backoff_s"]
        self.log(f"{why[0].upper() + why[1:]} but the PCM didn't answer 0100: not key on.")
        if wake and len(self.probes) >= s["probe_cap_per_h"]:
            self.capped = True
            self.log(f"{len(self.probes)} voltage-drop probes this hour: no more until {s['start_v']:.1f} V.")
        return None

    def _start(self, reason, note):
        at = self.wall().replace(microsecond=0)
        self.log(f"Starting the drive log: {note}.")
        if self.drive.start(reason, at, note):
            self._driving_from(self.now())
        else:
            self.retry_at = self.now() + self.s["start_retry_s"]
            self.log(f"`drive start` failed; trying again in {self.s['start_retry_s']:.0f} s if still needed.")

    def _driving(self):
        s = self.s
        if not self.drive.is_running():
            self.log("The drive ended outside the watcher (stopped by hand, or the logger exited).")
            return self._after_stop(engine_off=True)
        now, row = self.now(), self.drive.latest_row()
        if row and row.get("t_s") != self.row_id:
            self.row_id, self.last_row = row.get("t_s"), now
            rpm, v = num(row.get("rpm")), num(row.get("module_V"))
            if rpm is not None:  # the PCM answered this row
                self.last_answer = now
                if rpm == 0 and (v is None or v < s["stop_v"]):
                    self.off_since = now if self.off_since is None else self.off_since
                else:
                    self.off_since = None
        if self.off_since is not None and now - self.off_since >= s["stop_after_s"]:
            why, engine_off = f"engine off (RPM 0, under {s['stop_v']:.1f} V) for {s['stop_after_s']:.0f} s", True
            self.rpm0_stop = True
        elif now - self.last_answer >= s["no_answer_s"]:
            # the logger still writing rows with no RPM = its own 0100s go unanswered: key off. No new rows at
            # all = the logger stalled: the next parked poll asks the PCM.
            logger_alive = self.last_row is not None and now - self.last_row < s["no_answer_s"] / 2
            why = (f"no answer from the car for {s['no_answer_s']:.0f} s "
                   + ("(key off)" if logger_alive else "(no new rows: key off, or the log stalled)"))
            engine_off = False
        else:
            return
        self.log(f"Stopping the drive log: {why}.")
        self.drive.stop(why)
        self._after_stop(engine_off, key_off=engine_off is False and logger_alive)

    def _disarm(self):
        # the first off-check is on a timer too: surface charge can sit at 13.2 V with no fall to trigger one
        self.armed, self.peak, self.next_offcheck = False, None, self.now() + self.s["offcheck_every_s"]

    def _after_stop(self, engine_off, key_off=False):
        """engine_off: RPM 0 for stop_after_s, or a hand stop: no new drive until the PCM is silent (key off).
        Otherwise (no data: key off, or the logger stalled) the next poll asks the PCM once: silent = key off;
        answering = the engine still runs, a new drive (max_restarts in a row)."""
        self.state, self.first, self.stale = "parked", False, True
        if engine_off:
            self._disarm()
        elif key_off:
            self._key_off()
        else:
            self.check_stall = True
        self.quiet_until = self.now() + self.s["settle_s"]
        self.recent.clear()
        self.dips = 0
        self.said = {}

    def run(self, state_path=None, boot=None):
        self.log("auto_drive watching: " + ", ".join(f"{k}={v}" for k, v in self.s.items()))
        while True:
            delay = self.tick()
            if state_path:
                try:
                    write_state(Path(state_path), {**self.status(), "boot_id": boot})
                except OSError:
                    pass
            self.sleep(delay)


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------------------- real adapter + drive
_baud = [None]


def open_port():
    """Open the adapter for one poll (exclusively, via Elm; no ATZ: keeps the protocol the logger found).
    None if nothing answers. A busy port raises SerialException (an OSError), which the watcher reports."""
    from obd_tool import BAUDS, Elm
    ports = pu.find_ports()
    if not ports:
        return None
    port = ports[0]
    for baud in ([_baud[0]] if _baud[0] else []) + [b for b in BAUDS if b != _baud[0]]:
        e = Elm(port, baud)
        try:
            if any("ELM" in l or "STN" in l for l in e.cmd("ATI", wait=1.5)):
                _baud[0] = baud
                return e
        except OSError:
            e.close()
            return None
        e.close()
    return None


def port_busy(port=None, which=shutil.which, run=subprocess.run, linux=None, windows=None, proc=Path("/proc")):
    """Does another process have the adapter's port open? Unsure = True (skip this poll).
    Linux: /proc/<pid>/fd of this user's processes (other users' fd lists can't be read; a process of this user
    we can't read counts as busy). Windows: False (ports are exclusive: opening a busy one just fails).
    Elsewhere: lsof; missing, failing or timing out = busy."""
    linux = pu.IS_LINUX if linux is None else linux
    windows = pu.IS_WIN if windows is None else windows
    if port is None:
        ports = pu.find_ports()
        if not ports:
            return False
        port = ports[0]
    if windows:
        return False
    real = os.path.realpath(port)
    me = str(os.getpid())
    if linux:
        try:
            pids = [d for d in proc.iterdir() if d.name.isdigit() and d.name != me]
        except OSError:
            return True
        uid = os.getuid()
        for d in pids:
            try:
                for fd in (d / "fd").iterdir():
                    if os.path.realpath(fd) == real:
                        return True
            except FileNotFoundError:  # the process just exited
                continue
            except OSError:
                try:
                    if d.stat().st_uid == uid:  # ours, yet unreadable: can't rule it out
                        return True
                except OSError:
                    continue
        return False
    exe = which("lsof")
    if not exe:
        return True
    try:
        r = run([exe, "-t", real], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    if r.returncode not in (0, 1):  # 1 = nothing has it open
        return True
    return any(p.strip() and p.strip() != me for p in r.stdout.splitlines())


class DriveControl:
    """The normal `drive start` / `drive stop` for one vehicle dir, plus reading its state and CSV."""

    def __init__(self, vdir, drive_args=()):
        self.vdir, self.args = Path(vdir), list(drive_args)

    def _diag(self, *args):
        return subprocess.call([sys.executable, str(ROOT / "diag.py"), str(self.vdir), "drive", *args],
                               cwd=str(self.vdir))

    def start(self, reason, at, note=""):
        return self._diag("start", *self.args, "--trigger", reason, "--trigger-at",
                          at.strftime("%Y-%m-%d %H:%M:%S"), "--trigger-note", note) == 0

    def stop(self, why=""):
        return self._diag("stop") == 0

    def _state(self):
        try:
            return json.loads((self.vdir / "logs" / ".drive.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def is_running(self):
        import drive
        st = self._state()
        return bool(st) and any(drive.ours(st, k) for k in ("log", "watch", "mic"))

    def started_by_watcher(self):
        st = self._state() or {}
        return (st.get("trigger") or {}).get("reason", "manual") != "manual"

    def latest_row(self):
        st = self._state() or {}
        path = self.vdir / st.get("log", "")
        try:
            with open(path, "rb") as f:
                header = f.readline().decode("utf-8", "replace").strip().split(",")
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 16384))
                lines = [l for l in f.read().decode("utf-8", "replace").split("\n")[:-1] if l.strip()]
        except OSError:
            return None
        if not lines or lines[-1].strip().split(",") == header:
            return None
        return dict(zip(header, lines[-1].strip().split(",")))


# ---------------------------------------------------------------------------------------- commands
def file_log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def write_state(path, st):
    """Atomically: a temp file, fsync, then os.replace (as capture.py does), so a brown-out mid-write leaves the
    last whole state, never a torn one that would reset the hour's PCM-check count."""
    tmp = path.with_name("." + path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(st, indent=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def saved_state(boot):
    """The last watcher's memory if it ran in this same boot; after a reboot only its record of missed drives."""
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict):
        return None
    if boot and st.get("boot_id") == boot:
        return st
    # a new boot: timing starts fresh except the hour's 0100s (by age), and the record of misses stays
    return {"reboot": True, "missed": st.get("missed"), "ages": st.get("ages")}


def cmd_run():
    try:
        s = load_settings(pu.load_config().get("auto_drive", {}))
    except ValueError as ex:
        file_log(f"Bad auto_drive setting in .car-diag.json: {ex}. Fix it with `auto_drive settings`; not starting.")
        sys.exit(BAD_CONFIG)
    import drive
    Path("logs").mkdir(exist_ok=True)
    boot = drive.boot_id()
    w = Watcher(s, open_adapter=open_port, drive=DriveControl(Path.cwd(), s["drive_args"]), log=file_log,
                port_busy=port_busy, saved=saved_state(boot))
    try:
        w.run(state_path=STATE, boot=boot)
    except KeyboardInterrupt:
        file_log("auto_drive stopped (a running drive keeps logging; `drive stop` ends it).")


def alternator_advice(logs=Path("logs")):
    """One advice line when the newest drive log's median running volts are under LOW_ALTERNATOR_V (a smart
    alternator: start_v never catches a missed key on), else None."""
    import csv
    import statistics
    try:
        logs_csv = sorted(p for p in Path(logs).glob("*_test_drive_*.csv") if not p.name.endswith("_annotated.csv"))
        if not logs_csv:
            return None
        with open(logs_csv[-1], newline="", encoding="utf-8", errors="replace") as f:
            volts = [v for r in csv.DictReader(f)
                     if (rpm := num(r.get("rpm"))) is not None and rpm >= 400 and (v := num(r.get("module_V")))]
    except OSError:
        return None
    if len(volts) < 20:
        return None
    med = statistics.median(volts)
    if med >= LOW_ALTERNATOR_V:
        return None
    return (f"Advice: this car's alternator runs low ({med:.1f} V median while running, {logs_csv[-1].name}); "
            "set probe_every_s 300 so a missed key-on is still caught (up to about 22 key-off requests an hour): "
            "`auto_drive settings probe_every_s=300`.")


def start_stop_advice(log_text, stop_after_s):
    """The start-stop advice line when the watcher logged a split at a stop and stop_after_s is still low."""
    if stop_after_s >= START_STOP_STOP_S or START_STOP_ADVICE not in log_text:
        return None
    return f"Advice: {START_STOP_ADVICE} `auto_drive settings stop_after_s=600`."


def cmd_status():
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
        v = st.get("last_volts")
        print(f"watcher: {st['state']}{'' if st.get('armed', True) else ' (waiting for engine off)'}, "
              f"last {v if v is not None else '?'} V, updated {st['updated']}")
        kept = [m for m in st.get("missed") or [] if isinstance(m, list) and len(m) in (2, 3)]
        drives = [m for m in kept if len(m) == 2 or m[2] != "charger"]  # a maintainer's routine cycle is folded
        missed, earlier = drives[-5:], drives[:-5]
        chg = [m for m in kept if len(m) == 3 and m[2] == "charger"]
        if missed or chg:  # never silent: every held-back possible start, newest last
            print("missed (possible drives not logged):"
                  + (f"\n  + {len(earlier)} earlier possible drives, from {earlier[0][0][11:16] or earlier[0][0]} "
                     "(all in logs/auto_drive.log)" if earlier else "")
                  + "".join(f"\n  {m[0][11:16] or m[0]}  not logged: {m[1]}" for m in missed)
                  + (f"\n  + {len(chg)} of a battery maintainer's usual cycle (the PCM not asked), at "
                     + ", ".join(m[0][11:16] for m in chg[-6:]) if chg else ""))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("watcher: no state yet (not run in this vehicle dir)")
    try:
        text = LOG.read_text(encoding="utf-8")
    except OSError:
        text = ""
    lines = text.splitlines()[-5:]
    print("last log lines:" + "".join(f"\n  {l}" for l in lines) if lines else "log: none yet")
    try:
        cur = load_settings(pu.load_config().get("auto_drive", {}))
    except (ValueError, OSError):
        cur = DEFAULTS
    for advice in (alternator_advice() if not cur["probe_every_s"] else None,
                   start_stop_advice(text, cur["stop_after_s"])):
        if advice:
            print(advice)


def cmd_settings(pairs):
    over = pu.load_config().get("auto_drive", {})
    if not isinstance(over, dict):
        sys.exit('"auto_drive" in .car-diag.json is not a set of settings: fix or delete it, then retry.')
    over = dict(over)
    try:
        for p in pairs:
            if "=" not in p:
                raise ValueError(f"settings take key=value, got {p!r}")
            k, v = p.split("=", 1)
            if k not in DEFAULTS:
                raise ValueError(f"unknown setting {k!r} (known: {', '.join(DEFAULTS)})")
            over[k] = parse_value(k, v)
        s = load_settings(over)
    except ValueError as ex:
        sys.exit(f"Not saved: {ex}")
    if pairs:
        pu.save_config(auto_drive=over)
    for k, v in s.items():
        print(f"  {k} = {v}{'' if k in over else '  (default)'}")


def main(argv=None):
    argv = pu.take_port_arg(list(sys.argv[1:] if argv is None else argv))
    if not argv or argv[0] not in ("run", "status", "settings"):
        sys.exit(__doc__.split("\n\n")[0] + "\n" + __doc__.split("\n\n")[1])
    if argv[0] == "run":
        cmd_run()
    elif argv[0] == "status":
        cmd_status()
    else:
        cmd_settings(argv[1:])


if __name__ == "__main__":
    main()
