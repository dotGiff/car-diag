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
    answer (no answer = a battery charger on a parked car: it backs off for `charger_backoff_s`). The backup for
    a missed key on. On the first reading after the Pi boots it means "Pi booted after engine start".
It then releases the port and runs the normal `drive start` (with `drive_args`), marked with the reason and
time (logs/<drive>_start.json, `drive status`). While the drive runs it never touches the port: it reads the
drive's CSV. Stop, then the normal `drive stop`:
  - RPM 0 and voltage under `stop_v` (12.8 V) for `stop_after_s` (60 s): engine off, or key on and no start.
    It then waits for the voltage to fall under `stop_v` before it can start again.
  - no answer from the PCM (no new RPM in the log) for `no_answer_s` (60 s): key off, or the logger stalled.
    If the engine is still running it starts a new drive, at most `max_restarts` (3) times in a row.
After a stop it ignores voltage drops for `settle_s` while the battery settles. A drive someone started by hand
is left alone, and after a hand stop it waits for the engine to be off. Its memory (armed, back-offs, probe
count) is kept in logs/.auto_drive.json, so a service restart in the same boot carries on where it was.
`probe_every_s` > 0 also asks 0100 that often while parked (opt-in: that does reach the car with the key off).
Read-only: the only OBD request is 0100 (Mode 01), through an allow-list wrapper that refuses anything else.
"""
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections import deque
from datetime import datetime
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
    "stop_after_s": 60,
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
    "charger_backoff_s": 3600,  # >= start_v but the PCM is silent (charger): no voltage start for this long
    "max_restarts": 3,        # restarts in a row after the log stalled with the engine running
    "drive_args": [],         # extra `drive start` arguments, e.g. ["--mic", "plughw:2,0"]
}
VOLTS = ("start_v", "stop_v")                       # 9-16 V
POSITIVE = ("poll_s", "stop_after_s", "no_answer_s", "wake_drop_v")
NON_NEGATIVE = ("probe_gap_s", "probe_backoff_s", "probe_every_s", "settle_s", "start_retry_s", "charger_backoff_s")
COUNTS = {"wake_polls": 1, "probe_tries": 1, "probe_cap_per_h": 1, "max_restarts": 0}   # int, minimum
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
        self.first = True            # no reading yet since the Pi booted
        self.armed = True            # False after an engine-off / hand stop until the engine is seen off
        self.recent = deque(maxlen=3)  # resting voltages (the baseline a key-on drop is measured from)
        self.dips = 0                # polls in a row under the baseline by wake_drop_v
        self.quiet_until = self.next_probe = self.retry_at = self.charger_until = NEVER
        self.last_probe = NEVER
        self.probes = []             # times of 0100 requests made on voltage drops (for the hourly cap)
        self.capped = False
        self.restarts = 0            # restarts in a row after a stalled log
        self.stalled = False
        self.last_volts = None
        self.said = None
        self.last_answer = self.off_since = self.row_id = None
        if saved:
            self._restore(saved)
        if drive.is_running():
            self._adopt()

    # ------------------------------------------------------------------ memory across a service restart
    def status(self):
        now, wall = self.now(), self.wall().timestamp()
        w = lambda t: None if t == NEVER else round(wall + (t - now), 1)  # noqa: E731
        return {"state": self.state, "armed": self.armed, "last_volts": self.last_volts,
                "updated": self.wall().strftime("%Y-%m-%d %H:%M:%S"),
                "capped": self.capped, "restarts": self.restarts, "stalled": self.stalled,
                "probes": [w(t) for t in self.probes],
                "retry_at": w(self.retry_at), "charger_until": w(self.charger_until),
                "next_probe": w(self.next_probe), "quiet_until": w(self.quiet_until)}

    def _restore(self, st):
        now, wall = self.now(), self.wall().timestamp()
        m = lambda x: NEVER if x is None else now + (float(x) - wall)  # noqa: E731
        self.first = False  # same boot: a running engine now is not "Pi booted after engine start"
        self.armed = bool(st.get("armed", True))
        self.capped = bool(st.get("capped", False))
        self.restarts = int(st.get("restarts", 0))
        self.stalled = bool(st.get("stalled", False))
        self.probes = [m(t) for t in st.get("probes") or [] if t is not None]
        for k in ("retry_at", "charger_until", "next_probe", "quiet_until"):
            setattr(self, k, m(st.get(k)))
        self.log(f"Carrying on from the last watcher in this boot (armed: {self.armed}).")

    # ------------------------------------------------------------------ helpers
    def _once(self, key, msg):
        if self.said != key:
            self.log(msg)
            self.said = key

    def _adopt(self):
        if self.drive.started_by_watcher():
            self.log("A drive this watcher started is still running: watching its log.")
            self._driving_from(self.now())
        else:
            self.log("A drive started by hand is running: leaving it alone until it's stopped.")
            self.state = "manual"

    def _driving_from(self, t):
        self.state, self.last_answer, self.off_since, self.row_id = "driving", t, None, None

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
            self.last_volts = v
            trigger = self._decide(g, v)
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

    def _ask(self, g, count):
        """One 0100. count: it's a voltage-drop probe (goes toward the hourly cap)."""
        if count:
            self.probes.append(self.now())
        return g.key_on()

    def _decide(self, g, v):
        s, now = self.s, self.now()
        first, self.first = self.first, False
        self.probes = [t for t in self.probes if now - t < 3600]
        if v >= s["start_v"] and self.capped:
            self.capped = False
            self.log(f"{v:.1f} V: voltage-drop probes allowed again.")
        if not self.armed:
            if v < s["stop_v"]:
                self.armed, self.restarts, self.stalled = True, 0, False
                self.recent.clear()
                self.dips = 0
                self.recent.append(v)
                self.log(f"Engine off ({v:.1f} V): ready to start the next drive.")
            return None
        if v < s["stop_v"]:
            self.restarts, self.stalled = 0, False
        if now < self.retry_at:
            return None
        if v >= s["start_v"]:
            self.recent.clear()
            self.dips = 0
            if now < self.charger_until:
                return None
            if self._ask(g, count=False):
                if first:
                    self.log(f"Pi booted after engine start ({v:.1f} V at the first reading): "
                             "the crank isn't in this log.")
                    return "booted_running", f"Pi booted after engine start ({v:.1f} V at the first reading)"
                if self.stalled:
                    return "engine_running", "restarted: the drive log stopped updating while the engine ran"
                return ("engine_running",
                        f"started after the engine was already running ({v:.1f} V charging; key on was missed)")
            self.armed, self.charger_until = False, now + s["charger_backoff_s"]
            self.log(f"{v:.1f} V but the PCM didn't answer 0100: a battery charger, not the engine. No start on "
                     f"voltage for {s['charger_backoff_s']:.0f} s.")
            return None
        base = max(self.recent) if self.recent else None
        if base is not None and base - v >= s["wake_drop_v"] - 1e-9:
            self.dips += 1
        else:
            self.dips = 0
            self.recent.append(v)
        wake = self.dips >= s["wake_polls"] and now >= self.quiet_until and now >= self.next_probe
        if wake and self.capped:
            self._once("capped", f"Voltage dropped again, but {s['probe_cap_per_h']} probes in the last hour "
                                 f"found no key on: waiting for {s['start_v']:.1f} V (engine running) instead.")
            wake = False
        periodic = s["probe_every_s"] > 0 and now - self.last_probe >= s["probe_every_s"]
        if not (wake or periodic):
            return None
        self.last_probe = now
        why = f"voltage {base - v:.2f} V under resting for {self.dips} polls" if wake else "periodic probe"
        for i in range(s["probe_tries"]):
            if wake and len(self.probes) >= s["probe_cap_per_h"]:
                break
            if self._ask(g, count=wake):
                return "key_on", f"started at key on ({why}, PCM answered 0100)"
            if i + 1 < s["probe_tries"]:
                self.sleep(s["probe_gap_s"])
        self.dips = 0
        self.recent.clear()
        self.recent.append(v)  # this is the new resting level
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
            self.row_id = row.get("t_s")
            rpm, v = num(row.get("rpm")), num(row.get("module_V"))
            if rpm is not None:  # the PCM answered this row
                self.last_answer = now
                if rpm == 0 and (v is None or v < s["stop_v"]):
                    self.off_since = now if self.off_since is None else self.off_since
                else:
                    self.off_since = None
        if self.off_since is not None and now - self.off_since >= s["stop_after_s"]:
            why, engine_off = f"engine off (RPM 0, under {s['stop_v']:.1f} V) for {s['stop_after_s']:.0f} s", True
        elif now - self.last_answer >= s["no_answer_s"]:
            why, engine_off = f"no answer from the car for {s['no_answer_s']:.0f} s (key off, or the log stalled)", False
        else:
            return
        self.log(f"Stopping the drive log: {why}.")
        self.drive.stop(why)
        self._after_stop(engine_off)

    def _after_stop(self, engine_off):
        """engine_off: RPM 0 seen (or a hand stop): wait for the engine to be off before the next start.
        Otherwise (no data: key off, or the logger stalled) stay armed, so a still-running engine (>= start_v
        and the PCM answering) gets a new drive, up to max_restarts in a row."""
        self.state, self.first = "parked", False
        if engine_off:
            self.armed = False
        else:
            self.restarts += 1
            self.stalled = True
            self.armed = self.restarts <= self.s["max_restarts"]
            if not self.armed:
                self.log(f"The log stopped {self.restarts} times in a row: no more restarts until the engine is off.")
        self.quiet_until = self.now() + self.s["settle_s"]
        self.recent.clear()
        self.dips = 0
        self.said = None

    def run(self, state_path=None, boot=None):
        self.log("auto_drive watching: " + ", ".join(f"{k}={v}" for k, v in self.s.items()))
        while True:
            delay = self.tick()
            if state_path:
                try:
                    Path(state_path).write_text(json.dumps({**self.status(), "boot_id": boot}, indent=2),
                                                encoding="utf-8")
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


def saved_state(boot):
    """The last watcher's memory, only if it ran in this same boot (else None: a fresh boot starts fresh)."""
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return st if isinstance(st, dict) and boot and st.get("boot_id") == boot else None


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


def cmd_status():
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
        v = st.get("last_volts")
        print(f"watcher: {st['state']}{'' if st.get('armed', True) else ' (waiting for engine off)'}, "
              f"last {v if v is not None else '?'} V, updated {st['updated']}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("watcher: no state yet (not run in this vehicle dir)")
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-5:]
    except OSError:
        lines = []
    print("last log lines:" + "".join(f"\n  {l}" for l in lines) if lines else "log: none yet")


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
