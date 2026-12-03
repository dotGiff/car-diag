#!/usr/bin/env python3
"""Start the drive log by itself when the car turns on, and stop it after the car is switched off (#85).

  ./diag <vehicle> auto_drive run                  the watcher (what the Pi service runs; fine by hand too)
  ./diag <vehicle> auto_drive status               what the watcher is doing + its last log lines
  ./diag <vehicle> auto_drive settings [k=v ...]   show or change thresholds (saved in .car-diag.json)
  pi/autodrive.sh install <vehicle> | uninstall | status    the systemd user service (Raspberry Pi guide)

Parked: every `poll_s` (5 s) it opens the port, reads the battery voltage at the OBD port with ATRV (the
OBDLink EX answers from the port's always-live 12 V without waking the car), and closes the port again, so a
manual scan or `drive start` can take it between polls. It never opens the port while another program holds it.
Start, whichever comes first:
  - key on: the voltage drops by `wake_drop_v` or more (modules and fuel pump waking). Only then does it ask
    the PCM `0100` (up to `probe_tries` times); an answer starts the drive before the crank. No drop, no
    request: with the key off the car only ever sees nothing; the adapter sees ATI/ATRV.
  - engine running: the voltage is at or above `start_v` (13.2 V, alternator charging). The backup for a
    missed key-on. On the first reading after the watcher starts it means "Pi booted after engine start".
It then releases the port and runs the normal `drive start` (with `drive_args`), marked with the reason and
time (logs/<drive>_start.json, `drive status`). While the drive runs it never touches the port: it reads the
drive's CSV. Stop, then the normal `drive stop`:
  - RPM 0 and voltage under `stop_v` (12.8 V) for `stop_after_s` (60 s): engine off, or key on and no start;
  - no answer from the PCM (no RPM in the log) for `no_answer_s` (60 s): key off.
After a stop it waits for the voltage to fall under `stop_v` (engine off) before it can start again, and
ignores voltage drops for `settle_s` while the battery settles. A drive someone started by hand is left alone.
`probe_every_s` > 0 also asks 0100 that often while parked (opt-in: that does reach the car with the key off).
Read-only: the only OBD request is 0100 (Mode 01), through an allow-list wrapper that refuses anything else.
"""
import json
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
    "poll_s": 5,            # ATRV this often while parked
    "start_v": 13.2,        # at or above: engine running (alternator charging) -> start
    "stop_v": 12.8,         # RPM 0 and under this for stop_after_s -> stop
    "stop_after_s": 60,
    "no_answer_s": 60,      # PCM silent this long -> stop (key off)
    "wake_drop_v": 0.15,    # a voltage drop this big (vs the last 3 readings) = car waking: ask 0100
    "probe_tries": 3,       # 0100 attempts per wake (the PCM can take a second or two to boot)
    "probe_gap_s": 2,
    "probe_backoff_s": 30,  # after a wake with no answer, no new probe for this long
    "probe_every_s": 0,     # opt-in: also ask 0100 this often while parked (0 = never)
    "settle_s": 60,         # after a stop, ignore voltage drops this long (battery surface charge settling)
    "start_retry_s": 60,    # after a failed `drive start`
    "drive_args": [],       # extra `drive start` arguments, e.g. ["--mic", "plughw:2,0"]
}
STATE = Path("logs") / ".auto_drive.json"   # cwd is the vehicle dir (diag runs us there)
LOG = Path("logs") / "auto_drive.log"


def load_settings(over):
    """DEFAULTS with `over` applied (from .car-diag.json "auto_drive"). Raises ValueError on a bad key/value."""
    s = dict(DEFAULTS)
    for k, v in (over or {}).items():
        if k not in DEFAULTS:
            raise ValueError(f"unknown auto_drive setting {k!r} (known: {', '.join(DEFAULTS)})")
        s[k] = parse_value(k, v)
    if not s["stop_v"] < s["start_v"]:
        raise ValueError(f"stop_v ({s['stop_v']}) must be under start_v ({s['start_v']})")
    for k in ("poll_s", "stop_after_s", "no_answer_s", "probe_tries", "wake_drop_v"):
        if s[k] <= 0:
            raise ValueError(f"{k} must be above 0")
    return s


def parse_value(k, v):
    want = DEFAULTS[k]
    if isinstance(want, list):
        return list(v) if isinstance(v, list) else shlex.split(str(v))
    try:
        return float(v) if isinstance(want, float) else int(float(v)) if float(v).is_integer() else float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{k}: {v!r} is not a number") from None


# ---------------------------------------------------------------------------------------- adapter guard
class Refused(Exception):
    """A command the watcher may not send."""


ADAPTER_ONLY = {"ATI", "STI", "ATRV"}  # answered by the adapter itself; nothing goes on the car's bus


class Guarded:
    """The only way the watcher talks to the adapter. Allow-list: ATI/STI/ATRV, and 0100 only via key_on()
    (called after a voltage drop says the car woke). Everything else raises Refused before it is sent."""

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
class Watcher:
    """State machine: parked (polls volts) -> driving (reads the drive CSV, never the port) -> parked.
    "manual" = a drive someone else started: hands off until it's stopped.
    Dependencies are injected so tests drive it with a fake adapter, drive and clock."""

    def __init__(self, s, open_adapter, drive, now=time.monotonic, wall=datetime.now, sleep=time.sleep,
                 log=print, port_busy=lambda: False):
        self.s, self.open_adapter, self.drive = s, open_adapter, drive
        self.now, self.wall, self.sleep, self.log, self.port_busy = now, wall, sleep, log, port_busy
        self.state = "parked"
        self.first = True            # no reading yet since the watcher started
        self.armed = True            # False after a stop until the engine is seen off
        self.recent = deque(maxlen=3)
        self.quiet_until = self.next_probe = self.retry_at = float("-inf")
        self.last_probe = float("-inf")
        self.last_volts = None
        self.said = None
        self.last_answer = self.off_since = self.row_id = None
        if drive.is_running():
            self._adopt()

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

    def status(self):
        return {"state": self.state, "armed": self.armed, "last_volts": self.last_volts,
                "updated": self.wall().strftime("%Y-%m-%d %H:%M:%S")}

    # ------------------------------------------------------------------ one poll
    def tick(self):
        """One step. Returns the seconds to wait before the next."""
        {"parked": self._parked, "driving": self._driving, "manual": self._manual}[self.state]()
        return self.s["poll_s"]

    def _manual(self):
        if self.drive.is_running():
            return
        self.log("The hand-started drive has stopped: watching again (after the engine has been off).")
        self._after_stop()

    def _parked(self):
        if self.drive.is_running():
            return self._adopt()
        if self.port_busy():
            return self._once("busy", "The adapter port is in use by another program: not touching it.")
        try:
            e = self.open_adapter()
        except Exception as ex:  # noqa: BLE001  (unplugged mid-open, permission, ...)
            return self._once("open", f"Can't open the adapter ({ex}); retrying.")
        if e is None:
            return self._once("none", "No answering adapter (unplugged, or its OBD plug isn't in the car).")
        trigger = None
        try:
            v = Guarded(e).volts()
            if v is None:
                return self._once("novolts", "The adapter didn't answer ATRV; retrying.")
            self._once("ok", f"Adapter answering: {v:.1f} V. Watching for key on.")
            self.last_volts = v
            trigger = self._decide(Guarded(e), v)
        finally:
            try:
                e.close()  # always release the port before anything else can want it
            except Exception:  # noqa: BLE001
                pass
        if trigger:
            self._start(*trigger)

    def _decide(self, g, v):
        s, now = self.s, self.now()
        first, self.first = self.first, False
        if first and v >= s["start_v"]:
            self.log(f"Pi booted after engine start ({v:.1f} V at the first reading): the crank isn't in this log.")
            return "booted_running", f"Pi booted after engine start ({v:.1f} V at the first reading)"
        if not self.armed:
            if v < s["stop_v"]:
                self.armed = True
                self.log(f"Engine off ({v:.1f} V): ready to start the next drive.")
            self.recent.append(v)
            return None
        if now < self.retry_at:
            return None
        if v >= s["start_v"]:
            return ("engine_running",
                    f"started after the engine was already running ({v:.1f} V charging; key on was missed)")
        drop = max(self.recent) - v if self.recent else 0.0
        self.recent.append(v)
        wake = drop >= s["wake_drop_v"] - 1e-9 and now >= self.quiet_until and now >= self.next_probe
        periodic = s["probe_every_s"] > 0 and now - self.last_probe >= s["probe_every_s"]
        if not (wake or periodic):
            return None
        self.last_probe = now
        why = f"voltage dropped {drop:.2f} V" if wake else "periodic probe"
        for i in range(int(s["probe_tries"])):
            if g.key_on():
                return "key_on", f"started at key on ({why}, PCM answered 0100)"
            if i + 1 < s["probe_tries"]:
                self.sleep(s["probe_gap_s"])
        self.next_probe = self.now() + s["probe_backoff_s"]
        self.log(f"{why.capitalize()} but the PCM didn't answer 0100: not key on (no new probe for "
                 f"{s['probe_backoff_s']:.0f} s).")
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
            return self._after_stop()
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
            why = f"engine off (RPM 0, under {s['stop_v']:.1f} V) for {s['stop_after_s']:.0f} s"
        elif now - self.last_answer >= s["no_answer_s"]:
            why = f"no answer from the car for {s['no_answer_s']:.0f} s (key off)"
        else:
            return
        self.log(f"Stopping the drive log: {why}.")
        self.drive.stop(why)
        self._after_stop()

    def _after_stop(self):
        self.state, self.armed, self.first = "parked", False, False
        self.quiet_until = self.now() + self.s["settle_s"]
        self.recent.clear()
        self.said = None

    def run(self, state_path=None):
        self.log("auto_drive watching: " + ", ".join(f"{k}={v}" for k, v in self.s.items()))
        while True:
            delay = self.tick()
            if state_path:
                try:
                    Path(state_path).write_text(json.dumps(self.status(), indent=2), encoding="utf-8")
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
    """Open the adapter for one poll (no ATZ: keeps the protocol the logger found). None if nothing answers."""
    from obd_tool import BAUDS, Elm
    import serial
    ports = pu.find_ports()
    if not ports:
        return None
    port = ports[0]
    for baud in ([_baud[0]] if _baud[0] else []) + [b for b in BAUDS if b != _baud[0]]:
        e = Elm(port, baud)  # a SerialException (busy, permission) is reported by the watcher
        try:
            if any("ELM" in l or "STN" in l for l in e.cmd("ATI", wait=1.5)):
                _baud[0] = baud
                return e
        except (OSError, serial.SerialException):
            e.close()
            return None
        e.close()
    return None


def port_busy():
    """Does another process have the adapter's port open? Linux: /proc/*/fd; elsewhere lsof. Unsure: False
    (Windows ports are exclusive: opening a busy one just fails)."""
    ports = pu.find_ports()
    if not ports:
        return False
    real = os.path.realpath(ports[0])
    if pu.IS_LINUX:
        me = str(os.getpid())
        for d in Path("/proc").iterdir():
            if not d.name.isdigit() or d.name == me:
                continue
            try:
                for fd in (d / "fd").iterdir():
                    if os.path.realpath(fd) == real:
                        return True
            except OSError:
                continue
        return False
    if shutil.which("lsof"):
        try:
            r = subprocess.run(["lsof", "-t", real], capture_output=True, text=True, timeout=10)
            return any(p.strip() and p.strip() != str(os.getpid()) for p in r.stdout.splitlines())
        except (OSError, subprocess.SubprocessError):
            return False
    return False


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


def cmd_run():
    s = load_settings(pu.load_config().get("auto_drive", {}))
    Path("logs").mkdir(exist_ok=True)
    w = Watcher(s, open_adapter=open_port, drive=DriveControl(Path.cwd(), s["drive_args"]), log=file_log,
                port_busy=port_busy)
    try:
        w.run(state_path=STATE)
    except KeyboardInterrupt:
        file_log("auto_drive stopped (a running drive keeps logging; `drive stop` ends it).")


def cmd_status():
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
        v = st.get("last_volts")
        print(f"watcher: {st['state']}{'' if st.get('armed', True) else ' (waiting for engine off)'}, "
              f"last {v if v is not None else '?'} V, updated {st['updated']}")
    except (OSError, ValueError, KeyError):
        print("watcher: no state yet (not run in this vehicle dir)")
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-5:]
    except OSError:
        lines = []
    print("last log lines:" + "".join(f"\n  {l}" for l in lines) if lines else "log: none yet")


def cmd_settings(pairs):
    cfg = pu.load_config()
    over = dict(cfg.get("auto_drive", {}))
    for p in pairs:
        if "=" not in p:
            sys.exit(f"settings take key=value, got {p!r}")
        k, v = p.split("=", 1)
        if k not in DEFAULTS:
            sys.exit(f"unknown setting {k!r} (known: {', '.join(DEFAULTS)})")
        over[k] = parse_value(k, v)
    try:
        s = load_settings(over)
    except ValueError as ex:
        sys.exit(str(ex))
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
