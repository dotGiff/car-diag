#!/usr/bin/env python3
"""Small cross-platform helpers shared by the tools (macOS, Linux, Windows). Stdlib + pyserial only.

  find_ports()          candidate OBD adapter ports, best first (OBD_PORT env or --port overrides)
  port_table()          every serial port with VID:PID and description, for `obd_tool ports`
  no_port_help()        what to check when no port shows up, per OS
  take_port_arg(argv)   strip `--port X` / `--port=X` from argv into OBD_PORT
  speak(msg, wait=False) say something out loud (non-blocking unless wait); print + bell if there's no voice.
                         Prints only (no sound) when voice is off: `diag voice off`, or CAR_DIAG_VOICE=0
  say_cue(msg)          print `CUE HH:MM:SS msg`, then speak it if voice is on: use this for every spoken line
  voice_enabled()       the on/off setting: CAR_DIAG_VOICE env (1/0, on/off) > .car-diag.json > on
  keep_awake(pid)       stop the computer sleeping while a long run is going (see diag.py)
  open_new(path)        open a new log file for writing, never replacing one: <stem>_2, _3 ... if taken
  MidnightUnwrap()      clock times (secs of day) in file order → one monotonic timeline across midnight
  nearest_day(sod, a, b) a clock time put on a log's timeline (a..b): the day (−1, 0, +1) in or nearest the log

Nothing here opens a serial port.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

# ---------------------------------------------------------------------------------------- log files
def open_new(path, **kw):
    """Open a NEW text file for writing; never replaces an existing one (a restart in the same minute once
    wiped a 20-minute log). If `path` is taken, tries <stem>_2<suffix>, <stem>_3 ... Exclusive create ("x"),
    so two processes can't get the same name. Returns (file, path)."""
    path = Path(path)
    kw.setdefault("encoding", "utf-8")
    n = 1
    while True:
        cand = path if n == 1 else path.with_name(f"{path.stem}_{n}{path.suffix}")
        try:
            return open(cand, "x", **kw), cand
        except FileExistsError:
            n += 1


# ---------------------------------------------------------------------------------------- log clocks
class MidnightUnwrap:
    """Clock times (seconds of day) in file order → a monotonic timeline: a time that jumps back by more than
    12 h crossed midnight, so it and everything after it gets +24 h (drives logged 23:58 → 00:03)."""
    def __init__(self):
        self.prev, self.days = None, 0

    def __call__(self, sod):
        if self.prev is not None and sod + self.days * 86400 < self.prev - 43200:
            self.days += 1
        self.prev = sod + self.days * 86400
        return self.prev


def nearest_day(sod, log_a, log_b):
    """A clock time (seconds of day) on a log's timeline (log_a..log_b, from MidnightUnwrap): the day (−1, 0, +1)
    that puts it in or nearest the log, so a remark or mark at 00:01 lands in a 23:58 → 00:03 log."""
    return min((sod + k * 86400 for k in (0, 1, -1)), key=lambda t: max(log_a - t, t - log_b, 0))


# ---------------------------------------------------------------------------------------- ports
# USB VID -> chip family. FTDI first: the OBDLink EX is an FTDI FT231X/STN2232 (0403:6015).
KNOWN_VIDS = {0x0403: "FTDI", 0x1A86: "CH340/CH341", 0x10C4: "CP210x", 0x067B: "Prolific PL2303"}
NAME_HINTS = ("obdlink", "stn", "elm327", "scantool", "obd")  # in device name, description, product


def _hint_text(p):
    return " ".join(str(x or "") for x in (p.device, p.description, p.product, p.manufacturer)).lower()


def _score(p):
    """Higher = more likely an OBD adapter. None = not a candidate (debug consoles, Bluetooth stubs, ttyS)."""
    hint = any(h in _hint_text(p) for h in NAME_HINTS)
    if p.vid is None and not hint:
        return None
    score = 0
    if hint:
        score += 100
    if p.vid == 0x0403:
        score += 50
        if p.pid == 0x6015:  # FT231X / FT-X series, what the OBDLink EX uses
            score += 10
    elif p.vid in KNOWN_VIDS:
        score += 30
    elif p.vid is not None:
        score += 10  # some other USB serial device
    return score


def _comports():
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return list(list_ports.comports())


def find_ports():
    """Candidate ports, most likely OBD adapter first. Never opens a port.

    OBD_PORT (env, or --port via take_port_arg) wins outright. On macOS only /dev/cu.* is used
    (a /dev/tty.* open blocks waiting for carrier detect)."""
    forced = os.environ.get("OBD_PORT", "").strip()
    if forced:
        return [forced]
    ports = _comports()
    devs = {p.device for p in ports}
    scored = []
    for p in ports:
        if IS_MAC and p.device.startswith("/dev/tty."):
            if p.device.replace("/dev/tty.", "/dev/cu.", 1) in devs:
                continue  # same device, the cu.* node is the right one
        s = _score(p)
        if s is not None:
            scored.append((-s, p.device))
    return [d for _, d in sorted(scored)]


def port_table():
    """Human-readable list of every serial port, marking the candidates find_ports() would try."""
    cand = set(find_ports())
    rows = []
    for p in sorted(_comports(), key=lambda p: p.device):
        vidpid = f"{p.vid:04X}:{p.pid:04X}" if p.vid is not None else "----:----"
        chip = KNOWN_VIDS.get(p.vid, "")
        mark = "*" if p.device in cand else " "
        rows.append(f" {mark} {p.device:32s} {vidpid}  {chip:16s} {p.description or ''}")
    forced = os.environ.get("OBD_PORT", "").strip()
    if forced:
        rows.append(f" * {forced:32s} (from OBD_PORT / --port)")
    return rows


def no_port_help():
    if IS_WIN:
        return ("No OBD adapter port found. Is the adapter plugged in? Check Device Manager > Ports (COM & LPT) "
                "for a 'USB Serial Port (COMn)'. If it shows under 'Other devices' instead, install the FTDI VCP "
                "driver (ftdichip.com). Then retry, or pass --port COMn.")
    if IS_LINUX:
        return ("No OBD adapter port found. Is the adapter plugged in? Look for /dev/ttyUSB* or /dev/ttyACM* "
                "(`ls /dev/ttyUSB* /dev/ttyACM*`, `dmesg | tail`). If it exists but can't be opened, add yourself "
                "to the dialout group: sudo usermod -aG dialout $USER, then log out and in. Or pass --port.")
    return ("No OBD adapter port found. Is the adapter plugged in? The port can take a few seconds to appear "
            "(look for /dev/cu.usbserial-*: `ls /dev/cu.*`). Or pass --port /dev/cu.<name>.")


def take_port_arg(argv):
    """Remove `--port X` or `--port=X` from argv (in place) and put it in OBD_PORT. Returns argv."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--port" and i + 1 < len(argv):
            os.environ["OBD_PORT"] = argv[i + 1]
            del argv[i:i + 2]
            continue
        if a.startswith("--port="):
            os.environ["OBD_PORT"] = a.split("=", 1)[1]
            del argv[i]
            continue
        i += 1
    return argv


# ---------------------------------------------------------------------------------------- speech
_voice = None  # cached argv builder, or False when there's no speech engine


def _pick_voice():
    if IS_MAC and shutil.which("say"):
        return lambda m: ["say", "-r", "190", m]
    if IS_WIN:
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            # The message goes in through an env var, never into the script text (no quoting problems).
            script = ("Add-Type -AssemblyName System.Speech; "
                      "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; $s.Rate = 2; "
                      "$s.Speak($env:CAR_DIAG_SAY)")
            return lambda m: [ps, "-NoProfile", "-NonInteractive", "-Command", script]
        return False
    for exe, args in (("spd-say", []), ("espeak-ng", ["-s", "190"]), ("espeak", ["-s", "190"])):
        if shutil.which(exe):
            return lambda m, exe=exe, args=args: [exe, *args, m]
    return False


CONFIG = Path(os.environ.get("CAR_DIAG_CONFIG") or Path(__file__).resolve().parent.parent / ".car-diag.json")  # local settings, git-ignored; env for tests


def load_config():
    """The settings dict; a missing, unreadable or non-JSON file, or JSON that isn't an object, is {}."""
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def save_config(**kv):
    cfg = load_config()
    cfg.update(kv)
    CONFIG.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def voice_enabled():
    env = os.environ.get("CAR_DIAG_VOICE", "").strip().lower()
    if env in ("0", "off", "false", "no"):
        return False
    if env in ("1", "on", "true", "yes"):
        return True
    return bool(load_config().get("voice", True))


UPDATE_MODES = ("off", "release", "main")
_WS = " \t\n\r\v\f"   # the whitespace pi/autostart.sh trims: ends only, ASCII


def _trim_lower(v):
    return v.strip(_WS).translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"))


def no_pull():
    """CAR_DIAG_NO_PULL=1/true/yes (any case, ends trimmed) turns boot updates off; any other value (0, no) doesn't."""
    return _trim_lower(os.environ.get("CAR_DIAG_NO_PULL", "")) in ("1", "true", "yes")


def update_mode():
    """Pi boot-time update mode for pi/autostart.sh: (mode, source). CAR_DIAG_NO_PULL=1/true/yes = off, then
    CAR_DIAG_UPDATE (if not empty), then "update" in the settings file; default and anything unknown: off.
    source: CAR_DIAG_NO_PULL, CAR_DIAG_UPDATE (also when its value isn't recognised), saved, or default.
    Keep in step with update_mode() in pi/autostart.sh (tests/test_autostart_update.py runs both on one table)."""
    if no_pull():
        return "off", "CAR_DIAG_NO_PULL"
    env = os.environ.get("CAR_DIAG_UPDATE")
    if env:
        m = _trim_lower(env)
        return (m if m in ("release", "main") else "off"), "CAR_DIAG_UPDATE"
    raw = load_config().get("update", "")
    m = _trim_lower(raw) if isinstance(raw, str) else ""
    if m in ("release", "main"):
        return m, "saved"
    return "off", ("saved" if m == "off" else "default")


def _release_key(tag):
    parts = tag[1:].split(".") if tag.startswith("v") else []
    if len(parts) == 3 and all(p.isascii() and p.isdigit() for p in parts):
        return tuple(int(p) for p in parts)
    return None


RELEASES_NS = "refs/car-diag/releases/"   # where pi/autostart.sh fetches GitHub's release tags (never refs/tags)


def config_is_object():
    """False when the settings file exists but isn't a JSON object (unreadable, not JSON, a list...): saving would
    replace whatever is in it, so callers refuse instead."""
    if not CONFIG.exists():
        return True
    try:
        return isinstance(json.loads(CONFIG.read_text(encoding="utf-8")), dict)
    except (OSError, ValueError):
        return False


def release_hint(repo):
    """For `./diag update-mode release`: where the next release update takes this checkout, from GitHub's release
    tags (vX.Y.Z) as last fetched into refs/car-diag/releases/ (the update fetches the list first). Local tags
    don't count. "" when git can't tell."""
    def git(*args):
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=15)
        return r.stdout.split() if r.returncode == 0 else None
    try:
        head = git("rev-parse", "HEAD")
        tags = git("for-each-ref", "--format=%(refname:lstrip=3)", RELEASES_NS)
        here = git("for-each-ref", "--points-at", "HEAD", "--format=%(refname:lstrip=3)", RELEASES_NS)
    except (OSError, subprocess.SubprocessError):
        return ""
    if not head or tags is None:
        return ""
    releases = sorted((t for t in tags if _release_key(t)), key=_release_key)
    current = sorted((t for t in here or [] if _release_key(t)), key=_release_key)
    where = current[-1] if current else head[0][:7]
    if not releases:
        return (f"No release known here yet: the next boot (or pi/autostart.sh update release) checks GitHub and "
                f"moves to its highest vX.Y.Z, or stays on {where} if there is none.")
    newest = releases[-1]
    if newest in current:
        return f"This checkout is on {newest}, the newest release known here."
    return (f"The next boot (or pi/autostart.sh update release) moves this checkout ({where}) to {newest}, "
            f"the newest release known here (it checks GitHub's list first).")


def speak(msg, wait=False):
    """Say msg out loud (returns at once unless wait=True). Falls back to printing it with a terminal bell.
    With voice turned off it only prints, silently."""
    global _voice
    if not voice_enabled():
        print(f">> {msg}", flush=True)
        return False
    if _voice is None:
        _voice = _pick_voice()
    if _voice:
        env = dict(os.environ, CAR_DIAG_SAY=msg)
        io = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Windows: CREATE_NO_WINDOW, plus CREATE_BREAKAWAY_FROM_JOB so the last words ("Leak detector
        # stopped") aren't cut off when diag.py's job closes; retry without it if the job forbids that.
        flags = [0x08000000 | 0x01000000, 0x08000000] if IS_WIN else [0]
        for i, fl in enumerate(flags):
            try:
                proc = subprocess.Popen(_voice(msg), env=env, creationflags=fl, **io)
                if wait:
                    proc.wait()
                return True
            except OSError:
                if i == len(flags) - 1:
                    _voice = False
    print(f"\a>> {msg}", flush=True)
    return False


def say_cue(msg, wait=False, stamp=None):
    """Every spoken line goes through here (#103): print `CUE HH:MM:SS msg` first, always, so the session can
    write the same words in chat (the owner may be out of earshot), then speak it only when voice is on. A speech
    failure is a note on stderr, never an exception. stamp: the HH:MM:SS to print (default now)."""
    import time
    print(f"CUE {stamp or time.strftime('%H:%M:%S')} {msg}", flush=True)
    if not voice_enabled():
        return False
    try:
        return speak(msg, wait=True) if wait else speak(msg)
    except Exception as ex:  # noqa: BLE001  (speech is extra: the printed line already carries the words)
        print(f"(not spoken: {ex}; write it in chat)", file=sys.stderr, flush=True)
        return False


# ---------------------------------------------------------------------------------------- keep awake
ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001


def keep_awake(pid):
    """Keep the computer from idle-sleeping until process `pid` exits. Returns a short description,
    or None (with a note on stderr) when it can't. The lid must still stay open on a laptop.

    macOS: `caffeinate -i -w pid`. Linux: `systemd-inhibit ... tail --pid=pid -f /dev/null`.
    Windows: SetThreadExecutionState on the calling thread, so pid must be the caller's own process
    and the caller must call allow_sleep() when done (diag.py does)."""
    if IS_MAC and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-w", str(pid)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "caffeinate"
    if IS_LINUX:
        if shutil.which("systemd-inhibit") and shutil.which("tail"):
            subprocess.Popen(["systemd-inhibit", "--what=idle:sleep", "--who=car-diag", "--why=OBD logging",
                              "--mode=block", "tail", f"--pid={pid}", "-f", "/dev/null"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return "systemd-inhibit"
        print("note: no systemd-inhibit here, so the computer may sleep during this run; "
              "turn off auto-suspend for now.", file=sys.stderr)
        return None
    if IS_WIN:
        try:
            import ctypes
            if ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
                return "SetThreadExecutionState"
        except (AttributeError, OSError):
            pass
        print("note: couldn't block sleep; set Power & sleep to 'Never' for this run.", file=sys.stderr)
        return None
    print("note: don't know how to block sleep on this OS; keep the computer awake yourself.", file=sys.stderr)
    return None


def allow_sleep():
    """Windows: undo keep_awake(). No-op elsewhere (the helper process exits with the watched pid)."""
    if IS_WIN:
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        except (AttributeError, OSError):
            pass
