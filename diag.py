#!/usr/bin/env python3
"""car-diag runner. Same commands on macOS, Linux and Windows. Stdlib only.

  diag list                                  vehicles, examples and tools
  diag <vehicle> <tool> [args]               run tools/<tool>.py inside the vehicle dir (output lands there)
  diag run <tool> [args]                     run tools/<tool>.py from the current dir (tools that take paths:
                                             scorecard, evap_check, cold_check, cooling_check, clear_check,
                                             lean_check, nhtsa, drive_watch, drive_notes, scan_data, trend,
                                             fix_check, misfire, cat_check, photo, maintenance, charging check,
                                             parts, previsit, inspection, brief, cue)
  diag <vehicle> latest <glob> [-n N]        newest file(s) matching <glob> under the vehicle dir, newest first
  diag <vehicle> wait <glob> [--active] [--until COL>=VALUE ...] [--timeout S]
                                             block until a matching file exists (--active: one written in the
                                             last 15 s), and until its last CSV row meets every --until
                                             (ops >= <= > < = !=, e.g. 't_s>=120' 'event!=fan-cycle', quoted;
                                             or words ge le gt lt eq ne: t_s:ge:120, needed in Windows cmd/
                                             PowerShell, where > and < are redirection); print its path
  diag <vehicle> tail <glob> [-n N]          header + last N rows (default 5) of the newest match
  diag voice [on|off|test]                   spoken cues/alerts on or off (saved in .car-diag.json;
                                             env CAR_DIAG_VOICE=0/1 overrides); off = printed only
  diag update-mode [off|main]                Pi boot-time update (pi/autostart.sh): off (default) never pulls,
                                             main = every commit on main (saved in .car-diag.json; env
                                             CAR_DIAG_UPDATE overrides, CAR_DIAG_NO_PULL=1/true/yes = boot update
                                             off). Update now: pi/autostart.sh update main. Release mode: #113

How to call it:  macOS/Linux/Git Bash `./diag ...`   Windows cmd/PowerShell `.\\diag.cmd ...`   any OS `python diag.py ...`
<vehicle> is a name under vehicles/ (2012-ford-fusion, prospects/<dir>), or a path such as examples/2012-ford-fusion.
<glob> is relative to the vehicle dir (quote it), e.g. "logs/*test_drive*.csv". *_annotated.csv and *_capture_*.json never match.
Tools run with the repo's venv Python (.venv/bin/python or .venv\\Scripts\\python.exe), else this Python.
obd_log, leak_hunt, obd_tool live, charging log and car_checks run/parked keep the computer awake while they run (macOS caffeinate, Linux
systemd-inhibit, Windows SetThreadExecutionState); a laptop lid must still stay open.
"""
import glob
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / "tools"
HELPERS = ("latest", "wait", "tail")
LIBS = {"platform_util", "converter_gate", "handoff", "capture", "make_profile", "module_discover", "drive_clock"}  # modules in tools/ that aren't tools


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def venv_python():
    for p in (ROOT / ".venv" / "bin" / "python", ROOT / ".venv" / "Scripts" / "python.exe"):
        if p.exists():
            return str(p)
    return sys.executable


def show(p):
    """Path for printing: relative to the current dir when it's under it, forward slashes on every OS."""
    p = Path(p).resolve()
    try:
        return p.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return p.as_posix()


def resolve_vehicle(arg):
    for c in (ROOT / "vehicles" / arg, ROOT / arg, Path(arg).expanduser()):
        if c.is_dir():
            return c.resolve()
    die(f"no vehicle dir: vehicles/{arg}")


def list_all():
    def dirs(d):
        return sorted(x.name for x in d.iterdir() if x.is_dir() and not x.name.startswith(".")) if d.is_dir() else []
    print("vehicles:")
    for v in dirs(ROOT / "vehicles"):
        print(v)
    ex = dirs(ROOT / "examples")
    if ex:
        print("examples:")
        for v in ex:
            print(f"examples/{v}")
    print("tools:")
    for t in sorted(p.stem for p in TOOLS.glob("*.py")):
        if t not in LIBS and not t.startswith("_"):
            print(t)


# ------------------------------------------------------------------------------------- run a tool
KEEP_AWAKE = {"obd_log", "leak_hunt"}


def needs_awake(tool, args):
    return tool in KEEP_AWAKE or (tool == "obd_tool" and args[:1] == ["live"]) or (tool == "charging" and args[:1] == ["log"]) \
        or (tool == "car_checks" and args[:1] in (["run"], ["parked"]))


def run_tool(tool, args, cwd):
    script = TOOLS / f"{tool}.py"
    if not script.is_file() or tool in LIBS:
        die(f"no tool: tools/{tool}.py  (./diag list shows the tools)")
    py = venv_python()
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    argv = [py, str(script), *args]
    awake = needs_awake(tool, args)
    sys.path.insert(0, str(TOOLS))
    import platform_util as pu  # stdlib-only at import time

    if os.name != "nt":
        # exec keeps the pid, so Ctrl-C and background-task stops reach the tool directly (it owns the port),
        # and caffeinate -w / tail --pid watch the right process.
        os.chdir(cwd)
        if awake:
            pu.keep_awake(os.getpid())
        os.execve(py, argv, env)

    # Windows: no real exec. Run it as a child inside a kill-on-close job object (this process joins the job
    # first, so the child and the venv launcher's real python are in it from the start): stopping diag also
    # stops the tool and frees the COM port.
    job = _win_job()  # noqa: F841  (the handle must stay open while we wait)
    p = subprocess.Popen(argv, cwd=str(cwd), env=env)
    if awake:
        pu.keep_awake(os.getpid())
    try:
        while True:
            try:
                rc = p.wait()
                break
            except KeyboardInterrupt:
                continue  # Ctrl-C reaches the tool too; let it stop and save its file
    finally:
        if awake:
            pu.allow_sleep()
    sys.exit(rc)


def _win_job():
    """Put this process (and so every child started after this) in a Windows job object that kills them
    all when this process exits. Breakaway is allowed, so speech can outlive it. Best effort."""
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount",
                        "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXT_LIMIT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = EXT_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x2000 | 0x800  # KILL_ON_JOB_CLOSE | BREAKAWAY_OK
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):  # ExtendedLimitInformation
            return None
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            return None
        return job
    except Exception:  # noqa: BLE001  (never block a run over this)
        return None


# ------------------------------------------------------------------------------------- file helpers
def matches(vdir, pattern):
    """Files matching pattern under vdir, newest first, never *_annotated.csv or a drive's *_capture_*.json."""
    hits = [Path(p) for p in glob.glob(os.path.join(str(vdir), pattern), recursive=True)]
    hits = [p for p in hits if p.is_file() and not p.name.endswith("_annotated.csv")
            and not ("_capture_" in p.name and p.name.endswith(".json"))]
    return sorted(hits, key=lambda p: p.stat().st_mtime, reverse=True)


def last_row(path):
    """(header, last complete data row) of a CSV as two lists of strings, or (header, None)."""
    with open(path, "rb") as f:
        header = f.readline().decode("utf-8", "replace").rstrip("\r\n").split(",")
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 65536))
        tail = f.read().decode("utf-8", "replace")
    lines = tail.split("\n")[:-1]  # drop a partly written last line
    lines = [l.rstrip("\r") for l in lines if l.strip()]
    if not lines or lines[-1].split(",") == header:
        return header, None
    return header, lines[-1].split(",")


COND = re.compile(r"^\s*([^<>=!]+?)\s*(>=|<=|!=|=|>|<)\s*(.*?)\s*$")
WORD_COND = re.compile(r"^\s*([^:]+):(ge|le|gt|lt|eq|ne):(.*?)\s*$")
WORD_OPS = {"ge": ">=", "le": "<=", "gt": ">", "lt": "<", "eq": "=", "ne": "!="}


def parse_cond(s):
    m = WORD_COND.match(s)
    if m:
        return m.group(1), WORD_OPS[m.group(2)], m.group(3)
    m = COND.match(s)
    if not m:
        die(f"bad --until {s!r}: use 'COL>=VALUE' (ops >= <= > < = !=) or COL:ge:VALUE (ge le gt lt eq ne)")
    return m.groups()


def cond_ok(header, row, cond):
    col, op, want = cond
    if row is None or col not in header:
        return False
    i = header.index(col)
    have = row[i] if i < len(row) else ""
    try:
        a, b = float(have), float(want)
    except ValueError:
        if op in ("=", "!="):
            return (have == want) == (op == "=")
        return False
    return {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "=": a == b, "!=": a != b}[op]


def helper(vdir, name, rest):
    import argparse
    ap = argparse.ArgumentParser(prog=f"diag <vehicle> {name}")
    ap.add_argument("glob")
    if name in ("latest", "tail"):
        ap.add_argument("-n", type=int, default=1 if name == "latest" else 5)
    else:
        ap.add_argument("--active", action="store_true", help="only a file written in the last 15 s")
        ap.add_argument("--until", action="append", default=[], metavar="COL>=VALUE")
        ap.add_argument("--timeout", type=float, default=0, help="seconds (0 = wait forever)")
        ap.add_argument("--poll", type=float, default=1.0)
    a = ap.parse_args(rest)

    if name == "latest":
        hits = matches(vdir, a.glob)
        if not hits:
            die(f"no match for {a.glob} in {show(vdir)}")
        for p in hits[:a.n]:
            print(show(p))
        return
    if name == "tail":
        hits = matches(vdir, a.glob)
        if not hits:
            die(f"no match for {a.glob} in {show(vdir)}")
        with open(hits[0], encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        print(f"# {show(hits[0])}")
        print("\n".join(lines[:1] + lines[max(1, len(lines) - a.n):]))
        return

    conds = [parse_cond(c) for c in a.until]
    end = time.time() + a.timeout if a.timeout else None
    while True:
        now = time.time()
        for p in matches(vdir, a.glob):
            if a.active and now - p.stat().st_mtime > 15:
                break  # newest first: nothing older can be active either
            if conds:
                header, row = last_row(p)
                if not all(cond_ok(header, row, c) for c in conds):
                    break  # only the newest qualifying file counts
            print(show(p), flush=True)
            return
        if end and time.time() > end:
            die(f"timed out after {a.timeout:g} s waiting for {a.glob}" + (f" with {' and '.join(a.until)}" if conds else ""))
        time.sleep(a.poll)


# ------------------------------------------------------------------------------------- main
def main(argv):
    try:  # paths go into $(...) in Git Bash: no CRLF from Windows text mode
        sys.stdout.reconfigure(newline="\n")
    except (AttributeError, ValueError):
        pass
    if not argv or argv[0] in ("list", "-h", "--help", "help"):
        if argv and argv[0] != "list":
            print(__doc__)
        list_all()
        return
    if argv[0] == "voice":  # diag voice [on|off|test]: speech for cues, leak_hunt, drive alerts
        sys.path.insert(0, str(TOOLS))
        import platform_util as pu
        arg = argv[1].lower() if len(argv) > 1 else ""
        if arg in ("on", "off"):
            pu.save_config(voice=arg == "on")
        elif arg == "test":
            pu.speak("Voice check. Car diag can talk.", wait=True)
            return
        elif arg:
            die("usage: diag voice [on|off|test]")
        env = os.environ.get("CAR_DIAG_VOICE")
        print(f"voice {'on' if pu.voice_enabled() else 'off'}"
              + (f" (CAR_DIAG_VOICE={env} overrides the saved setting)" if env else ""))
        return
    if argv[0] == "update-mode":  # diag update-mode [off|main]: what pi/autostart.sh does at boot
        sys.path.insert(0, str(TOOLS))
        import platform_util as pu
        arg = argv[1].lower() if len(argv) > 1 else ""
        if arg == "release":
            die("release mode isn't available yet (#113); use: diag update-mode off|main")
        if arg in pu.UPDATE_MODES:
            if not pu.config_is_object():
                die(f"{pu.CONFIG} isn't a JSON object, so it wasn't changed: fix or remove it, then run "
                    f"./diag update-mode {arg} again")
            pu.save_config(update=arg)
        elif arg:
            die("usage: diag update-mode [off|main]")
        mode, src = pu.update_mode()
        what = {"off": "never updates at boot (update by hand: pi/autostart.sh update main)",
                "main": "pulls every new commit on main at boot (unreviewed)"}[mode]
        note = ""
        if src == "CAR_DIAG_NO_PULL":
            note = f" (CAR_DIAG_NO_PULL={os.environ.get('CAR_DIAG_NO_PULL')} is set: it overrides the saved setting)"
        elif src == "CAR_DIAG_UPDATE":
            env = os.environ.get("CAR_DIAG_UPDATE")
            note = f" (CAR_DIAG_UPDATE={env} overrides the saved setting"
            if pu._trim_lower(env) == "release":
                note += "; release mode isn't available yet (#113), so the mode is off"
            elif pu._trim_lower(env) not in pu.UPDATE_MODES:
                note += "; that value isn't recognised (off or main), so the mode is off"
            note += ")"
        print(f"update mode {mode}: {what}" + note)
        return
    if argv[0] == "run":
        if len(argv) < 2:
            die("usage: diag run <tool> [args]")
        run_tool(argv[1], argv[2:], Path.cwd())
        return
    if len(argv) < 2:
        list_all()
        return
    vdir = resolve_vehicle(argv[0])
    if argv[1] in HELPERS:
        helper(vdir, argv[1], argv[2:])
        return
    run_tool(argv[1], argv[2:], vdir)


if __name__ == "__main__":
    main(sys.argv[1:])
