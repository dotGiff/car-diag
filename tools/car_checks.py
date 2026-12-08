#!/usr/bin/env python3
"""One pass through every open car check (issues #78-#86) at the car, graded from the tools' own output.

  ./diag <vehicle> car_checks list                        the checks, grouped by phase (what to bring, how long)
  ./diag <vehicle> car_checks run [--phase keyon|warm|drive|pi] [--only 80,81] [--resume] [--no-prompt] [--new]
  ./diag <vehicle> car_checks run --resume --redo <phase|item> [--only N]
                                                          re-open a finished phase (or one item's steps) of
                                                          the pass, re-run and re-grade just those items
  ./diag <vehicle> car_checks parked [--no-prompt]        after the drive: drive stop, grade it, then phase D
  ./diag <vehicle> car_checks status                      what's done and what's left (from the state file)
  ./diag <vehicle> car_checks report                      rewrite the report from the saved results

It only orchestrates the existing tools, one at a time through ./diag (one process owns the serial port):
obd_tool probe / scan / scan --modules, module discover / probe / read, obd_log, cat_temp_capture,
drive start / stop, cloud status / plan. It never talks to the adapter itself. The one direct read is a phase
gate's `obd_tool raw 010C 0105` (RPM and coolant, Mode 01, on raw's allow-list). It never clears codes.

Phases, in the order that changes the car's state least:
  keyon  A. key on, engine off   probe (gate), scan (VIN check: probe has no VIN), module discover (#79, #81),
                                 scan --modules (#80, #81), plain scan straight after (adapter back to normal)
  warm   B. engine warm idle     gate rpm > 400 and coolant >= 80 C (polled every 30 s, spoken cue);
                                 waits 15-45 min by the coolant once running, timed from then (warm_gate_s: 3 C -> ~39 min)
                                 module probe (#78, #82), module read (#78), obd_log off/on --enhanced (#82),
                                 cat_temp_capture + its unittest (#83), plain scan after
  drive  C. a 15-minute drive    Enter to start logging (car still parked), drive start, Enter after parking (asked
                                 again while the log's last speed is above 0), drive stop (#86): captures and row
                                 rate. The 15 minutes are drive time from the log: first sustained movement (20 s)
                                 to the last, traffic stops included, stops over 3 min and parked idle before or
                                 after left out, never time since drive start (#99); the watcher says "15 minutes
                                 driven. Park when safe." (voice off: the owner times it)
  pi     D. no adapter           cloud status / plan for the Dec 2 files (#84); the auto_drive steps on the Pi (#85)

No terminal (Claude running it from chat, the Pi) or --no-prompt: nothing waits for input. Gates wait and then
halt with what to do; the drive is two commands: `run` starts it and exits, `parked` stops and grades it.
--resume re-runs skipped, stopped or unfinished phases of the same pass into the same report. One pass, one
report: `run` without --resume while today's pass is open stops with the --resume command (on a terminal it asks
"Continue it?"); a finished one points to --redo; a second pass the same day only with --new (after the drive is
graded; the earlier pass is archived, never overwritten). --resume (also with no saved pass) and a new pass over
saved state read RPM first and speak nothing unless RPM 0 was read: running, no RPM answer at 13.0 V or more, or
no RPM and no volts answer, phase A is left for later (the note says `--resume --phase keyon` with the engine off) and the
other phases go on. A finished
phase is re-done with --redo (e.g. `--redo warm --only 82` after "rerun"): only its steps for those issues run
again and only their items are re-graded; the rest of the pass and the report stay. A drive redo follows the
same rules as a first drive (an ungraded drive is graded first with `parked`; never two drives).

Grades per acceptance item: pass, fail, needs a look (with the data shown), skipped (with the reason). A tool
error or output it can't read is a fail ("couldn't read"), never a pass.

Files: reports/<date>_car-checks.md + .json (grouped by issue, evidence quoted, file paths), every tool's output
under logs/car_checks/<date>/, state in logs/.car_checks.json (written atomically; --resume continues after a
crash, a replug or a skipped phase). Ctrl-C leaves the state consistent and stops a running drive with
`drive stop`. Wrong VIN: everything stops. Spoken cues follow `./diag voice` (CAR_DIAG_VOICE=0 silences them).
"""
import argparse
import ast
import csv
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
import drive_clock  # noqa: E402  (#99: drive time counts from the first sustained movement)

STATE_NAME = ".car_checks.json"
SCHEMA = 1
DEC2 = "2026-12-02"            # #84: the day the newest scan and the drive-home log missed Drive
ENHANCED_DIDS = ("1E1C", "0382", "0388", "038A", "038B", "038C", "0398")  # PR #95's car step
MISF_COLS = tuple(f"misf_c{i}" for i in range(1, 7))
WARM_RPM, WARM_COOLANT_C = 400, 80.0
GATE_EVERY_S, GATE_MAX_S, GATE_MORE_S = 30, 15 * 60, 10 * 60   # GATE_MAX_S: the warm gate's shortest wait
GATE_CAP_S = 45 * 60           # the warm gate's longest first wait (then: keep waiting? on a terminal)
WARM_SETTLE_S, WARM_S_PER_C = 8 * 60, 24   # warm gate: 8 min to start and settle + 24 s per °C still to go
from obd_tool import RUNNING_V   # obd_tool clear's rule: 13.0 V or more = engine running
TFT_SANE_C = (0.0, 130.0)      # transmission fluid at warm idle
MISF_SANE = 2.0                # #78: a misfire DID is 1 byte signed / 64, so |value| <= 2
DRIVE_MIN_S = 15 * 60         # #86 asks for a 15+ minute drive
LOG_LIVE_S = 10               # #99: a drive log written this recently is still live
FRESH_S = 30                  # a drive log written this recently: its logger may still run, no new drive
STOP_SLACK_S = 10             # drive CSV written this long after .drive.json's stop time: logger still running
DRIVE_COVER = 0.8             # the drive log must span 80 % of the drive's start-to-stop minutes
RATE_TOL = 0.05               # #86: drive rows per second within 5 % of the earlier drive
COL_MIN_FILL = 0.5            # #82: each Ford column filled in at least half the 82on rows
BASELINE_MIN_S = 600           # the earlier drive must be 10+ minutes
LOG_S = 300                    # #82: each warm idle log


def warm_gate_s(coolant_c):
    """Seconds the warm gate waits before asking (or halting), from the coolant once the engine runs (#100):
    8 min + 24 s per °C below 80 °C (2.5 °C/min; a winter idle went 3 -> 78 °C in ~28 min at 2 °C ambient,
    ~2.7 °C/min), never under 15 or over 45 min. 3 °C -> ~39 min, 40 °C -> 24 min, 65 °C and up -> 15 min.
    No coolant answer: 15 min."""
    if coolant_c is None:
        return GATE_MAX_S
    need = WARM_SETTLE_S + WARM_S_PER_C * max(0.0, WARM_COOLANT_C - coolant_c)
    return int(min(GATE_CAP_S, max(GATE_MAX_S, need)))


PASS, FAIL, LOOK, SKIP = "pass", "fail", "needs a look", "skipped"
LATER = "left for later"       # a phase a resume postponed (phase A with the engine running, #100)
READ_RESULTS = ("codes", "no_codes")   # module_codes.READABLE: anything else is "not read", never "no codes"
GRADES = (PASS, FAIL, LOOK, SKIP)

ISSUES = {
    0: ("Before the checks", None),
    78: ("Ford Mode 22 values from the PCM (module probe / read)", 89),
    79: ("Which Ford modules answer on HS-CAN (module discover)", 90),
    80: ("Trouble codes from HS-CAN modules (scan --modules)", 91),
    81: ("MS-CAN modules on the OBDLink EX (STP 53)", 93),
    82: ("Ford PCM values in drive logs (obd_log --enhanced)", 95),
    83: ("Catalyst temp bank 1 = bank 2 (cat_temp_capture)", 87),
    84: ("Pending Drive uploads (Dec 2 files)", 88),
    85: ("Auto-start the drive log on the Pi", 96),
    86: ("Evidence when a new engine code appears (captures)", 92),
}

PHASES = ("keyon", "warm", "drive", "pi")
PHASE_ISSUES = {"keyon": (79, 80, 81), "warm": (78, 82, 83), "drive": (86,), "pi": (84, 85)}
# step name -> (phase, issues it serves): what `--redo` clears so the step runs again
STEP_ISSUES = {"A.scan_first": ("keyon", (79, 80, 81)), "A.discover": ("keyon", (79, 81)),
               "A.scan_modules": ("keyon", (80, 81)), "A.scan_after": ("keyon", (79, 80, 81)),
               "B.probe": ("warm", (78, 82)), "B.read": ("warm", (78,)), "B.log_off": ("warm", (82,)),
               "B.log_on": ("warm", (82,)), "B.cat": ("warm", (83,)), "B.scan_after": ("warm", (78, 82)),
               "D.cloud": ("pi", (84,)), "D.auto_drive": ("pi", (85,))}
PHASE_TITLE = {"keyon": "A. Key on, engine off", "warm": "B. Engine running, warm idle",
               "drive": "C. Drive (15 minutes)", "pi": "D. Pi and uploads (no adapter)"}
PHASE_TIME = {"keyon": "about 8 min", "warm": "about 20 min (plus warm-up)", "drive": "about 15-20 min",
              "pi": "about 2 min"}

# (item id, issue, phase, what it checks)
ITEMS = (
    ("vin", 0, "keyon", "VIN read by the scan matches the profile's last 6"),
    ("79.discover", 79, "keyon", "module discover lists the HS-CAN modules (the PCM answers) and ends "
                                 "\"Adapter restored: yes\""),
    ("79.profile", 79, "keyon", "Found modules and part numbers recorded in profile.md; the \"reported\" "
                                "addresses (RCM, OCSM, PSCM, APIM, HCM) checked"),
    ("79.scan_after", 79, "keyon", "Plain obd_tool scan works after discovery, no replug"),
    ("81.switch", 81, "keyon", "Discovery switched to MS-CAN (STP 53, STPR = 53)"),
    ("81.answer", 81, "keyon", "The SJB and at least one other MS-CAN module answer"),
    ("81.saved", 81, "keyon", "Those modules are saved \"checked on this car\""),
    ("81.restored", 81, "keyon", "Discovery ends \"Adapter restored: yes\" (back on HS-CAN)"),
    ("80.listed", 80, "keyon", "scan --modules lists every module in module_inventory.json"),
    ("80.restored", 80, "keyon", "scan --modules ends \"Adapter restored: yes\""),
    ("80.engine", 80, "keyon", "The engine part of scan --modules matches the plain scan"),
    ("80.forscan", 80, "keyon", "Module codes match FORScan (e.g. B1A89:13 decodes the same)"),
    ("81.codes", 81, "keyon", "scan --modules lists the MS-CAN modules with codes or \"no codes\""),
    ("80.scan_after", 80, "keyon", "Plain obd_tool scan straight after: adapter back to normal"),
    ("81.scan_after", 81, "keyon", "Plain obd_tool scan straight after: adapter back on HS-CAN"),
    ("78.probe", 78, "warm", "module probe runs with the engine warm and ends \"Adapter restored\""),
    ("82.supported", 82, "warm", "module probe reports 0382/0388/038A/038B/038C/0398/1E1C supported"),
    ("78.read", 78, "warm", "module read: transmission temp and the six misfire values look sane"),
    ("78.restored", 78, "warm", "module read ends \"Adapter restored\""),
    ("82.rate", 82, "warm", "Row rate of warm_idle_82off vs warm_idle_82on (recorded, for the PR)"),
    ("82.columns", 82, "warm", "The 82on CSV has values in misf_c1-misf_c6 and tft_C"),
    ("82.restored", 82, "warm", "The --enhanced run prints its Enhanced summary and \"Adapter restored\""),
    ("83.verdict", 83, "warm", "cat_temp_capture verdict (car / logger_*), cause written in PR #87"),
    ("83.unittest", 83, "warm", "tests.test_obd_log_cat_temp passes"),
    ("78.scan_after", 78, "warm", "Plain obd_tool scan afterwards: adapter back to normal"),
    ("82.scan_after", 82, "warm", "Plain obd_tool scan afterwards: adapter back to normal"),
    ("86.drive", 86, "drive", "drive start and drive stop run (no --enhanced)"),
    ("86.no_old", 86, "drive", "No capture for a code that was already stored at the drive start"),
    ("86.rate", 86, "drive", "Drive rows per second within 5 % of the latest earlier 10+ minute drive"),
    ("86.captures", 86, "drive", "Any new capture has its before/after window, code, ECU and notes"),
    ("84.dec2", 84, "pi", "Dec 2 scan and drive CSV: pending in cloud plan? entries in .cloud.json? "
                          "(cause goes in PR #88)"),
    ("84.upload", 84, "pi", "Dec 2 scan and drive log uploaded to the Drive folder"),
    ("85.pi", 85, "pi", "auto_drive auto-start steps on the Pi (docs/raspberry-pi.md)"),
)
ITEM = {i[0]: i for i in ITEMS}

BRING = ("OBD adapter + USB, laptop charged with the lid open (or the Pi), phone on this chat",
         "outdoors or a well-ventilated spot: the engine idles about 20 minutes",
         "a 15-minute route you can drive without touching the laptop",
         "optional: FORScan's code report for the same day (to compare module codes)")

PI_85 = """On the Pi (auto_drive, see docs/raspberry-pi.md; not installed by this tool):
  Install it only after this pass's drive is graded (`car_checks parked`): the watcher takes the port between
  polls and starts its own drive at key on. Before any later `car_checks run --redo` of phases A-C, stop it:
  systemctl --user stop car-diag-autodrive.service (start it again: systemctl --user start car-diag-autodrive.service).
  1. pi/autodrive.sh install <vehicle>, then pi/autodrive.sh status and ./diag <vehicle> auto_drive status
     (expect "Watching for key on" and the resting volts).
  2. Normal drive: key on, start, drive 10+ min, park, key off. Check `drive status` shows the start reason,
     the log stops about 60 s after key off, and logs/<drive>_start.json exists.
  3. Key on for 30 s without starting, then key off: check whether a drive starts or a line is written, and
     that `status` explains it.
  4. Parked overnight: next day logs/auto_drive.log shows 10 or fewer key-off 0100s per hour and correct
     resting volts.
  5. Optional: a battery maintainer for 30 min (status shows its folded cycle line; unplug before driving);
     pulling the Pi's power mid-drive (comes back as booted_running)."""


class Stop(Exception):
    """Stop the whole run with one clear line saying what to do."""


# ---------------------------------------------------------------------------------------------- runner
class SubprocessRunner:
    """Runs `./diag <vehicle> <args>` (or `python <args>` from the repo root) and streams its output live.
    Returns (exit code, output text). On Ctrl-C it waits for the tool to finish its own cleanup (the tool got
    the same Ctrl-C and restores the adapter), then re-raises."""

    def __init__(self, vehicle_dir):
        self.vdir = Path(vehicle_dir)

    def __call__(self, args, python=False):
        py = sys.executable
        argv = [py, *args] if python else [py, str(ROOT / "diag.py"), str(self.vdir), *args]
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        p = subprocess.Popen(argv, cwd=str(ROOT if python else self.vdir), env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1)
        out = []
        try:
            for line in p.stdout:
                print(line, end="", flush=True)
                out.append(line)
            return p.wait(), "".join(out)
        except KeyboardInterrupt:
            try:
                rest, _ = p.communicate(timeout=60)  # the tool saves its file and restores the adapter
                out.append(rest or "")
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                p.kill()
            raise


def _input(prompt):
    return input(prompt)


def _isatty():
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _drive_live(st):
    """Is a process of this .drive.json still running? drive.py's own check (alive, same boot, right program)."""
    import drive
    return any(drive.ours(st, k) for k in ("log", "watch", "mic"))


def _pid_alive(pid):
    """drive.py's liveness check (Windows-safe: os.kill(pid, 0) would send CTRL_C_EVENT there)."""
    import drive
    try:
        return drive.alive(int(pid))
    except (TypeError, ValueError):
        return False


def _pid_cmdline(pid):
    """The process's command line, "" if it's gone, None if it can't be read. Windows only gives the image name
    (python.exe says nothing about which script), so that counts as unreadable."""
    import drive
    cmd = drive.proc_cmdline(int(pid))
    if cmd and drive.IS_WIN and "obd_log" not in cmd:
        return None
    return cmd


def _is_win():
    import drive
    return bool(drive.IS_WIN)


def diag_cmd():
    """The runner as the owner types it: `.\\diag.cmd` in Windows cmd/PowerShell, else `./diag`."""
    return ".\\diag.cmd" if _is_win() else "./diag"


def _proc_ctime(pid):
    """Windows: the process's creation time (a reused PID has another one); None if unknown or not Windows."""
    import drive
    return drive.proc_ctime(int(pid))


def _boot_id():
    import drive
    return drive.boot_id()


def _same_boot(then, now):
    import drive
    return drive.same_boot(then, now)


AUTODRIVE_UNIT = "car-diag-autodrive.service"   # pi/autodrive.sh's user service (#96)
AUTODRIVE_STATE = "logs/.auto_drive.json"       # auto_drive rewrites it after every poll (poll_s, 5 s)


def _autodrive_active():
    """Linux: is the auto_drive user service active? False elsewhere or when systemctl can't tell."""
    import shutil
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        return False
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", AUTODRIVE_UNIT], capture_output=True, text=True,
                           timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.stdout.strip() == "active"


def _autodrive_window():
    """How recent logs/.auto_drive.json must be to count as a running watcher: 6 of its polls, at least 60 s."""
    try:
        import platform_util as pu
        poll = float((pu.load_config().get("auto_drive") or {}).get("poll_s", 5))
    except (ImportError, TypeError, ValueError, AttributeError):
        poll = 5.0
    return max(60.0, 6 * poll)


def _say(text):
    import cue  # the existing cue code: prints "CUE HH:MM:SS text", speaks it when `diag voice` is on
    cue.cue(text)


# ---------------------------------------------------------------------------------------------- parsing
SAVED = re.compile(r"^Saved (.+?\.(?:md|json|csv|txt))\b", re.M)
RAW_LINE = re.compile(r"^\s*([0-9A-Fa-f]{2,}|AT\w+): (\[.*\])\s*$", re.M)
VOLTS = re.compile(r"Battery voltage at OBD port\s+([0-9]+(?:\.[0-9]+)?)\s*V", re.I)
HZ = re.compile(r"^Saved (\S.*?): (\d+) rows in (\d+)s \(([0-9.]+) Hz\)", re.M)
VERDICT = re.compile(r"^Verdict: (\w+): (.*)$", re.M)
VIN_RE = re.compile(r"(?<![A-Za-z0-9*])([A-HJ-NPR-Z0-9*]{17})(?![A-Za-z0-9*])")
NOT_RESTORED = re.compile(r"Adapter restored: NO|couldn't confirm the adapter was restored|wasn't confirmed "
                          r"restored|unplug and replug",
                          re.I)


def saved_files(out, vdir, suffix=None):
    """Paths from the tools' "Saved <path>" lines (absolute, or relative to the vehicle dir)."""
    paths = []
    for m in SAVED.finditer(out or ""):
        p = Path(m.group(1).strip())
        p = p if p.is_absolute() else Path(vdir) / p
        if suffix is None or p.suffix == suffix:
            paths.append(p)
    return paths


def raw_replies(out):
    """`obd_tool raw` output -> {request: [reply lines]}."""
    got = {}
    for m in RAW_LINE.finditer(out or ""):
        try:
            lines = ast.literal_eval(m.group(2))
        except (ValueError, SyntaxError):
            continue
        if isinstance(lines, list):
            got[m.group(1).upper()] = [str(x) for x in lines]
    return got


def _payload(lines, pid):
    """Data bytes after `41 <pid>` in the first reply line that has them, else None."""
    for line in lines or []:
        toks = line.upper().split()
        if not all(re.fullmatch(r"[0-9A-F]{2,3}", t) for t in toks):
            continue
        b = [int(t, 16) for t in toks if len(t) == 2]
        for i in range(len(b) - 1):
            if b[i] == 0x41 and b[i + 1] == pid:
                return b[i + 2:]
    return None


def rpm_coolant(out):
    """(rpm or None, coolant C or None) from `obd_tool raw 010C 0105`. None = no answer, never zero."""
    r = raw_replies(out)
    p = _payload(r.get("010C"), 0x0C)
    rpm = (p[0] * 256 + p[1]) / 4 if p and len(p) >= 2 else None
    c = _payload(r.get("0105"), 0x05)
    return rpm, (c[0] - 40.0 if c else None)


def raw_key_off(rc, out):
    """True when `obd_tool raw` said no ECU answered (key off): its KEY OFF line / exit 3. Not ready yet, retry."""
    return rc == 3 or "KEY OFF:" in (out or "")


def probe_volts(out):
    m = VOLTS.search(out or "")
    return float(m.group(1)) if m else None


def adapter_ok(out):
    """False when a tool said the adapter wasn't (or couldn't be confirmed) restored."""
    return not NOT_RESTORED.search(out or "")


def profile_vin6(vdir):
    """Last 6 of the VIN in profile.md (unmasked), else None."""
    p = Path(vdir) / "profile.md"
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if "VIN" not in line:
            continue
        for m in VIN_RE.finditer(line):
            if "*" not in m.group(1)[-6:]:
                return m.group(1)[-6:]
    return None


def load_json(p):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def csv_rate(path):
    """{rows, seconds, rate} from a log's t_s column (rows per second over the logged span); None if unreadable."""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
    except OSError:
        return None
    ts = []
    for r in rows:
        try:
            ts.append(float(r.get("t_s") or ""))
        except ValueError:
            continue
    if len(ts) < 2 or ts[-1] <= ts[0]:
        return {"rows": len(rows), "seconds": 0.0, "rate": None}
    span = ts[-1] - ts[0]
    return {"rows": len(rows), "seconds": round(span, 1), "rate": round((len(ts) - 1) / span, 3)}


def column_values(path, cols):
    """{column: number of non-blank cells} (missing column = None)."""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            rd = csv.DictReader(f)
            hdr = rd.fieldnames or []
            n = {c: (0 if c in hdr else None) for c in cols}
            for r in rd:
                for c in cols:
                    if n[c] is not None and (r.get(c) or "").strip():
                        n[c] += 1
    except OSError:
        return None
    return n


def _date_key(p):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", p.name)
    return (m.group(1) if m else "", p.stat().st_mtime)


def earlier_drive(vdir, current, skip=()):
    """The most recent drive log before `current` that is 10+ minutes long: (path, csv_rate) or (None, None).
    `skip`: drive logs of this same pass (a redone drive is never compared with the pass's own first drive)."""
    cur = Path(current).resolve()
    skip = {(Path(vdir) / s).resolve() for s in skip if s}
    logs = [p for p in (Path(vdir) / "logs").glob("*drive*.csv")
            if p.resolve() != cur and p.resolve() not in skip and not p.name.endswith("_annotated.csv")]
    for p in sorted(logs, key=_date_key, reverse=True):
        if _date_key(p) > _date_key(cur):
            continue
        r = csv_rate(p)
        if r and r["rate"] and r["seconds"] >= BASELINE_MIN_S:
            return p, r
    return None, None


# ---------------------------------------------------------------------------------------------- session
class Session:
    def __init__(self, vehicle_dir, runner=None, ask=_input, say=_say, sleep=time.sleep, clock=time.time,
                 today=None, only=None, interactive=None, drive_live=None, pid_alive=None, pid_cmdline=None,
                 boot_id=None, force_drive=False, proc_ctime=None, service_active=None):
        self.vdir = Path(vehicle_dir).resolve()
        self.runner = runner or SubprocessRunner(self.vdir)
        self.ask, self._say, self.sleep, self.clock = ask, say, sleep, clock
        self.today = today or dt.date.today().isoformat()
        self.only = set(only) if only else None
        self.state_path = self.vdir / "logs" / STATE_NAME
        self.state = None
        self.vin_ok = False   # checked in this invocation (a resume next day may be on another car)
        # no terminal (Claude from chat, the Pi, --no-prompt): never wait on input(); gates time out, the drive
        # becomes `run` (starts it) + `parked` (stops and grades it)
        self.interactive = _isatty() if interactive is None else interactive
        self.drive_live = drive_live or _drive_live
        self.pid_alive = pid_alive or _pid_alive
        self.pid_cmdline = pid_cmdline or _pid_cmdline
        self.boot_id = boot_id or _boot_id
        self.proc_ctime = proc_ctime or _proc_ctime
        self.service_active = service_active or _autodrive_active
        self.force_drive = force_drive   # --force-drive: skip only the saved-PID check when its program is unknown
        self.parked = False
        self.prev = {}        # phase -> its status before this invocation
        # a resume, or a new pass over saved state (--new, a terminal "y", yesterday's open pass replaced): phase A
        # reads RPM before anything is spoken and never runs or asks for key-off at RPM > 0 (#100)
        self.read_first = False

    # ------------------------------------------------------------------ state
    def new_state(self):
        return {"schema": SCHEMA, "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "date": self.today,
                "vehicle": self.vdir.name, "only": sorted(self.only) if self.only else None,
                "phases": {}, "steps": {}, "items": {}, "context": {}, "report": None, "seq": 0}

    def load(self):
        s = load_json(self.state_path)
        return s if isinstance(s, dict) and s.get("schema") == SCHEMA else None

    def save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=1, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    @property
    def ctx(self):
        return self.state["context"]

    def out_dir(self):
        d = self.vdir / "logs" / "car_checks" / self.state["date"]
        d.mkdir(parents=True, exist_ok=True)
        return d

    def rel(self, p):
        try:
            return Path(p).resolve().relative_to(self.vdir).as_posix()
        except ValueError:
            return Path(p).as_posix()

    def in_scope(self, item_id):
        return self.only is None or ITEM[item_id][1] in self.only or ITEM[item_id][1] == 0

    # ------------------------------------------------------------------ output
    def say(self, text):
        """A short spoken cue (follows `diag voice`), also printed."""
        self._say(text)

    def grade(self, item_id, grade, reason, evidence=(), files=()):
        assert grade in GRADES and item_id in ITEM
        if not self.in_scope(item_id):
            return
        self.state["items"][item_id] = {"grade": grade, "reason": reason,
                                        "evidence": [str(e) for e in evidence if str(e).strip()],
                                        "files": [self.rel(f) for f in files if f],
                                        "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M")}
        print(f"  [{grade}] {item_id}: {reason}", flush=True)
        self.save()

    def skip_phase_items(self, phase, reason):
        for iid, _issue, ph, _t in ITEMS:
            if ph == phase and iid != "vin" and iid not in self.state["items"]:
                self.grade(iid, SKIP, reason)

    def tool(self, label, args, python=False):
        """Run one tool; its whole output is saved under logs/car_checks/<date>/. -> (rc, out, log path)."""
        self.state["seq"] += 1
        slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
        log = self.out_dir() / f"{self.state['seq']:02d}_{slug}.txt"
        shown = ("python " if python else f"{self.diag()} {self.vdir.name} ") + " ".join(args)
        print(f"\n$ {shown}", flush=True)
        self.save()
        rc, out = None, ""
        try:
            rc, out = self.runner(list(args), python=python)
        finally:
            log.write_text(f"$ {shown}\n" + (out or "") + ("" if rc is None else f"\n[exit {rc}]\n"),
                           encoding="utf-8")
        return rc, out or "", log

    def step(self, name, fn):
        """Run fn once per pass: a step marked done is skipped on --resume. A step whose data has "retry" set
        (e.g. the adapter wasn't confirmed restored) runs again on --resume."""
        st = self.state["steps"].get(name, {})
        if st.get("status") == "done":
            return st.get("data", {})
        self.state["steps"][name] = {"status": "running"}
        self.save()
        data = fn() or {}
        self.state["steps"][name] = {"status": "retry" if data.get("retry") else "done", "data": data}
        self.save()
        return data

    def prompt(self, text):
        """One answer from the owner. Only called when interactive; no terminal (EOF) halts with how to go on."""
        try:
            return (self.ask(text) or "").strip().lower()
        except EOFError:
            raise Stop("no answer (no terminal?). Run it from a terminal, or add --no-prompt: "
                       f"{self.diag()} "
                       f"{self.vdir.name} car_checks run --resume --no-prompt") from None

    def need_adapter(self, rc, out, what):
        """After an adapter tool: stop the run unless the adapter is believed back to normal."""
        if not adapter_ok(out):
            raise Stop(f"{what}: the adapter may not be back to normal. Unplug it from the car, plug it back in, "
                       f"then: {self.diag()} {self.vdir.name} car_checks run --resume")
        if rc not in (0, None) and "Adapter restored: yes" not in out and "Adapter restored (" not in out \
                and what.startswith("module"):
            raise Stop(f"{what} stopped (exit {rc}) without saying the adapter was restored. Unplug and replug "
                       f"the adapter, then: {self.diag()} {self.vdir.name} car_checks run --resume")

    # ------------------------------------------------------------------ shared steps
    def scan(self, label, modules=False):
        """obd_tool scan [--modules] -> (scan record or None, rc, out, log, files). Checks the VIN every time.
        With --modules the caller grades first, then calls need_adapter."""
        import scan_data as sd
        rc, out, log = self.tool(label, ["obd_tool", "scan"] + (["--modules"] if modules else []))
        if not modules:
            self.need_adapter(rc, out, "obd_tool scan")
        files = saved_files(out, self.vdir)
        js = [p for p in files if p.suffix == ".json" and p.name.startswith("scan_")]
        rec = None
        if js:
            try:
                rec = sd.load_scan(js[0])
            except (OSError, ValueError):
                rec = None
        if rec is not None:   # #86's "stored at the drive start" comes from the newest of these
            self.ctx.setdefault("pass_scans", []).append(self.rel(js[0]))
            self.save()
        self.check_vin(rec, log)
        return rec, rc, out, log, files

    def check_vin(self, rec, log):
        want = profile_vin6(self.vdir)
        got = (rec or {}).get("vin_last6")
        if rec is None:
            raise Stop("The scan didn't save a file, so the VIN couldn't be checked. Key ON (engine off is "
                       f"fine), adapter plugged in, then: {self.diag()} {self.vdir.name} car_checks run --resume")
        if not want:
            self.grade("vin", FAIL, "couldn't check: profile.md has no unmasked VIN line", [f"scan: ...{got}"],
                       [log])
            raise Stop("profile.md has no VIN to compare with. Add the car's VIN to profile.md, then --resume.")
        if not got:
            self.grade("vin", FAIL, "couldn't read the VIN from the scan", [], [log])
            raise Stop("The scan has no VIN. Check the key is ON, then --resume.")
        if got != want:
            self.grade("vin", FAIL, f"wrong car: scan ...{got}, profile ...{want}", [], [log])
            raise Stop(f"WRONG VIN: this car ends ...{got}, the profile says ...{want}. Everything stopped; nothing "
                       "else was sent to the car.")
        self.vin_ok = True
        if self.state["items"].get("vin", {}).get("grade") != PASS:
            self.grade("vin", PASS, f"...{got} matches profile.md", [f"scan VIN last 6: {got}"], [log])

    def ensure_vin(self):
        if not self.vin_ok:
            print("\nVIN check first (obd_tool probe doesn't read the VIN):")
            self.scan("scan_vin")

    def poll_gate(self, label):
        rc, out, log = self.tool(label, ["obd_tool", "raw", "010C", "0105"])
        # a failed read = no answer; raw's key-off (3) / no-answer (4) exits still print what did answer (#103)
        rpm, cool = rpm_coolant(out) if rc in (0, None, 3, 4) else (None, None)
        return rc, out, rpm, cool, log

    # ------------------------------------------------------------------ phase A
    def keyon_later(self, rpm, cool, volts=None):
        """Phase A left for later: a resumed pass found the engine running, or couldn't rule it out (no RPM answer
        and 13.0 V or more, or no volts either) (#100). Nothing is spoken (never ask a warm engine to be turned off
        mid-pass); the other phases go on, and the note says how to finish A."""
        seen = (f"engine running ({rpm:.0f} rpm" if rpm else
                f"engine maybe running (no RPM answer, {volts:.1f} V at the OBD port" if volts is not None else
                "engine maybe running (no RPM or volts answer")
        why = (seen + (f", coolant {cool:.0f} °C" if cool is not None else "")
               + f"): phase A needs the engine off, {LATER}; after the other phases, engine off "
               f"and key on, then `{self.diag()} {self.vdir.name} car_checks run --resume --phase keyon`")
        print(f"\n{PHASE_TITLE['keyon']}: not now, {why}.", flush=True)
        return why

    def phase_keyon(self):
        print("\n== A. Key on, engine off ==")
        if self.read_first:   # read the engine before anything is spoken (#100)
            _rc, _out, rpm, cool, _log = self.poll_gate("gate_resume")
            if rpm:
                return "skipped", self.keyon_later(rpm, cool)
        else:
            self.say("Key on. Engine off.")
        data = self.gate_keyon()   # always re-checked after probe, also on --resume (the car may have changed)
        if data.get("later"):
            return "skipped", data["later"]
        if self.read_first and data.get("rpm") == 0:   # RPM 0 read: an informational cue, never an instruction
            self.say("Phase A. Scanning, engine off.")
        if data.get("skipped"):
            self.skip_phase_items("keyon", data["skipped"])
            return "skipped", data["skipped"]
        self.step("A.scan_first", self.a_scan_first)
        self.ensure_vin()   # a resumed pass: the first scan was done earlier, check this is still the same car
        if self.wants(79, 81):
            self.step("A.discover", self.a_discover)
        if self.wants(80, 81):
            self.step("A.scan_modules", self.a_scan_modules)
        if self.wants(79, 80, 81):
            self.step("A.scan_after", self.a_scan_after)
        return "done", ""

    def diag(self):
        """The runner as the owner types it: `.\\diag.cmd` in Windows cmd/PowerShell, else `./diag`."""
        return diag_cmd()

    def redo_cmd(self, phase, issue=None, extra=""):
        return (f"`{self.diag()} {self.vdir.name} car_checks run --resume --redo {phase}"
                + (f" --only {issue}" if issue else "") + extra + "`")

    def check_cmd(self, pid):
        return (f'(in PowerShell) `Get-CimInstance Win32_Process -Filter "ProcessId={pid}" | Select-Object '
                'CommandLine`' if _is_win() else f"`ps -p {pid}`")

    def kill_cmd(self, pid):
        return f"`taskkill /PID {pid} /T /F`" if _is_win() else f"`kill {pid}`"

    def find_logger_cmd(self):
        return ("(in PowerShell) `Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object "
                "CommandLine -match 'obd_log' | Select-Object ProcessId,CommandLine`" if _is_win()
                else "`ps aux | grep '[o]bd_log'`")

    def stop_then_redo(self, pid=None):
        """`drive stop` already dropped the logger's PID from .drive.json, so a second one stops nothing: name the
        process to check and stop by hand."""
        how = (f"check {self.check_cmd(pid)}; if it's obd_log, {self.kill_cmd(pid)}" if pid else
               f"find it with {self.find_logger_cmd()} and stop that PID")
        return f"stop the logger by hand ({how}), then drive again: " + self.redo_cmd("drive", 86)

    def stray_logger(self, ctx):
        """Why no drive may start now ('' when one may): a logger this pass left running is still alive, or the
        last drive log was written in the last FRESH_S seconds."""
        pid = ctx.get("left_running_pid")
        if pid:
            gone = (not _same_boot(ctx.get("left_running_boot"), self.boot_id())   # rebooted: a reused PID
                    or not self.pid_alive(pid))
            if gone:
                cmd = ""
            elif _is_win():   # Windows names only the image (python.exe): the creation time tells a reused PID
                then, now = ctx.get("left_running_ctime"), self.proc_ctime(pid)
                cmd = None if not (then and now) else "obd_log (same creation time)" if then == now else ""
            else:
                cmd = self.pid_cmdline(pid)
            if gone or (cmd is not None and "obd_log" not in cmd):   # gone, or plainly another program
                for k in ("left_running_pid", "left_running_boot", "left_running_ctime"):
                    ctx.pop(k, None)
            elif cmd:
                return (f"the last drive's logger (PID {pid}, obd_log) is still running: {self.kill_cmd(pid)}, "
                        "then try again (one process owns the port)")
            elif not self.force_drive:
                return (f"the last drive's logger (PID {pid}) may still be running (can't tell which program it "
                        f"is): check {self.check_cmd(pid)}; if it's obd_log, {self.kill_cmd(pid)} and try again; "
                        f"if it isn't, run " + self.redo_cmd("drive", 86, " --force-drive"))
        last = ctx.get("drive_log")
        if last:
            p = Path(last) if Path(last).is_absolute() else self.vdir / last
            try:
                age = time.time() - p.stat().st_mtime
            except OSError:
                age = None
            if age is not None and age < FRESH_S:
                return (f"the last drive log ({p.name}) was written {max(age, 0):.0f} s ago: a logger may still be "
                        f"running. Check {self.find_logger_cmd()}, stop it, then try again")
        return ""

    def watcher_running(self):
        """Why the auto_drive watcher (#96) looks like it's running ('' if not): it opens the port every few
        seconds between our tool calls and starts its own `drive start` at key on."""
        try:
            age = time.time() - (self.vdir / AUTODRIVE_STATE).stat().st_mtime
        except OSError:
            age = None
        if age is not None and age < _autodrive_window():
            return f"{AUTODRIVE_STATE} was updated {max(age, 0):.0f} s ago"
        if self.service_active():
            return f"{AUTODRIVE_UNIT} is active"
        return ""

    def check_watcher(self):
        why = self.watcher_running()
        if why:
            raise Stop(f"the auto_drive watcher is running ({why}) and would take the port: pause it with "
                       f"`systemctl --user stop {AUTODRIVE_UNIT}` (or `pi/autodrive.sh uninstall`; elsewhere stop "
                       f"the `auto_drive run` you started), run the checks, then start it again: `systemctl --user "
                       f"start {AUTODRIVE_UNIT}` (or `pi/autodrive.sh install {self.vdir.name}`)")

    def wants(self, *issues):
        return self.only is None or bool(self.only & set(issues))

    def gate_keyon(self):
        while True:
            rc, out, log = self.tool("probe", ["obd_tool", "probe"])
            if rc != 0:
                busy = port_problem(out)
                raise Stop("obd_tool probe failed: " + (busy + "." if busy else "is the adapter plugged into the "
                           "car's OBD port and the USB cable in?")
                           + f" Then: {self.diag()} {self.vdir.name} car_checks run --resume")
            volts = probe_volts(out)
            g_rc, g_out, rpm, cool, _log = self.poll_gate("gate_keyon")   # after probe: a crank meanwhile shows
            off = raw_key_off(g_rc, g_out)   # key off: not ready yet (never "engine off" from silence)
            print(f"Gate: {'key off (no ECU answered)' if off else 'no answer' if rpm is None else f'{rpm:.0f} rpm'}"
                  f", {'?' if volts is None else f'{volts:.1f} V'} at the OBD port")
            if not off and (rpm == 0 or (rpm is None and volts is not None and volts < RUNNING_V)):
                return {"rpm": rpm, "volts": volts}
            why = ("key off: no ECU answered" if off else
                   f"engine running ({rpm:.0f} rpm)" if rpm else
                   f"battery {volts:.1f} V (13.0 V or more: engine running?)" if volts is not None else
                   "couldn't read RPM or volts")
            if self.read_first and not off:   # running or can't tell: never a key-off prompt on a resume (#100)
                return {"later": self.keyon_later(rpm, cool, volts)}
            do = "Turn the key on" if off else "Turn the engine off"   # key off (#103): asking for key on is safe
            self.say("Turn the key on. Engine off." if off else "Turn the engine off. Key stays on.")
            if not self.interactive:
                raise Stop(f"phase A needs the engine OFF, key ON ({why}). {do}, then: {self.diag()} "
                           f"{self.vdir.name} car_checks run --resume (or `{self.diag()} {self.vdir.name} car_checks "
                           "run --resume --phase warm` to leave phase A for later)")
            a = self.prompt(f"Phase A needs the engine OFF, key ON ({why}). {do} and press Enter, or type "
                            "'skip' to skip phase A: ")
            if a.startswith("s"):
                return {"skipped": f"phase A skipped by the owner ({why})"}

    def a_scan_first(self):
        import scan_data as sd
        rec, _rc, _out, log, files = self.scan("scan_first")
        stored = sorted(set((rec.get("codes") or {}).get("stored") or []))
        if not (getattr(self, "redoing", False) and self.ctx.get("stored_at_start")):   # a redo keeps the baseline
            self.ctx["stored_at_start"] = {"codes": stored, "scan": self.rel(files[0]) if files else None,
                                           "undecoded": "stored" in sd.unreadable(rec)}
        self.ctx["scan_first"] = [self.rel(p) for p in files if p.suffix == ".json"]
        return {"scan": self.ctx["scan_first"], "log": self.rel(log)}

    def a_discover(self):
        rc, out, log = self.tool("module_discover", ["module", "discover"])
        files = saved_files(out, self.vdir)
        js = next((p for p in files if p.suffix == ".json" and p.name.startswith("modules_")), None)
        rec = load_json(js) if js else None
        inv_path = self.vdir / "module_inventory.json"
        inv = load_json(inv_path) or {}
        restored = "Adapter restored: yes" in out and adapter_ok(out)
        ev_restored = [l for l in out.splitlines() if l.startswith("Adapter restored")]
        if rec is None:
            why = f"couldn't read: module discover saved no report (exit {rc})"
            for iid in ("79.discover", "81.switch", "81.answer", "81.saved", "81.restored"):
                self.grade(iid, FAIL, why, ev_restored + _tail(out), [log])
            self.grade("79.profile", SKIP, "discovery didn't save a report")
            self.need_adapter(rc, out, "module discover")
            return {"log": self.rel(log)}
        mods = rec.get("modules") or {}
        default = rec.get("bus") or "HS-CAN"
        broke = stopped_by(rec)
        ans = {n: m for n, m in mods.items() if str(m.get("status", "")).startswith("answered")}
        hs = [n for n, m in ans.items() if m.get("bus") == default]
        lines = [f"{m.get('bus')} {n} {m.get('request_id')}/{m.get('response_id')} {m.get('status')} "
                 f"{m.get('part_number') or ''}".rstrip() for n, m in mods.items()]
        pcm = "PCM" in hs or "PCM" in (rec.get("answered_obd") or [])
        files_ = [log, js, js.with_suffix(".md")]
        if rc == 0 and restored and pcm and hs and not broke:
            self.grade("79.discover", PASS, f"{len(hs)} {default} module(s) answered: {', '.join(hs)}; adapter "
                       "restored", lines + ev_restored, files_)
        else:
            why = (f"couldn't read: discovery stopped ({broke})" if broke else
                   "adapter not confirmed restored" if not restored else "the PCM didn't answer" if not pcm
                   else f"no {default} module answered" if not hs else f"exit {rc}")
            self.grade("79.discover", FAIL, why, lines + ev_restored, files_)
        reported = [n for n in ("RCM", "OCSM", "PSCM", "APIM-HS", "HCM") if n in mods]
        self.grade("79.profile", LOOK, "write the modules that answered (with part numbers) in profile.md; "
                   "check the reported addresses: " + ", ".join(f"{n} {mods[n].get('status')}" for n in reported),
                   [f"{n} {m.get('request_id')}/{m.get('response_id')}: {m.get('part_number') or 'no part number'}"
                    for n, m in ans.items()], files_)
        # #81: the MS-CAN switch, as the discovery JSON records it (the tool keeps no adapter command log)
        extra = [b for b in rec.get("buses") or [] if b != default]
        bs = rec.get("bus_status") or {}
        sw_ev = [f"buses: {rec.get('buses')}", f"switched: {rec.get('switched')}", f"bus_status: {bs}"]
        if not extra:
            for iid in ("81.switch", "81.answer", "81.saved"):
                self.grade(iid, FAIL, "the make profile names no extra bus: MS-CAN wasn't asked", sw_ev, files_)
        else:
            ms = extra[0]
            st = str(bs.get(ms, "not asked"))
            switched = ms in (rec.get("switched") or [])
            if broke:
                self.grade("81.switch", FAIL, f"couldn't read: discovery stopped ({broke}); {ms}: {st}", sw_ev,
                           files_)
            elif switched and (st == "read" or st.startswith("partly read")):
                self.grade("81.switch", PASS, f"switched to {ms} (STP 53; STPR confirmed 53: bus {st})", sw_ev,
                           files_)
            else:
                self.grade("81.switch", FAIL, f"{ms}: {st}", sw_ev, files_)
            ms_ans = [n for n, m in ans.items() if m.get("bus") == ms]
            ms_lines = [l for l in lines if l.startswith(ms + " ")]
            if broke:
                self.grade("81.answer", FAIL, f"couldn't read: discovery stopped ({broke})", ms_lines, files_)
            elif "SJB" in ms_ans and len(ms_ans) >= 2:
                self.grade("81.answer", PASS, f"{ms} answered: {', '.join(ms_ans)}", ms_lines, files_)
            else:
                self.grade("81.answer", FAIL, f"{ms} answered: {', '.join(ms_ans) or 'none'} (need the SJB and one "
                           "more)", ms_lines, files_)
            invm = inv.get("modules") or {}
            unsaved = [n for n in ms_ans if (invm.get(n) or {}).get("confidence") != "checked on this car"]
            if broke:
                self.grade("81.saved", FAIL, f"couldn't read: discovery stopped ({broke})",
                           [f"{n}: {(invm.get(n) or {}).get('confidence')}" for n in ms_ans], [inv_path])
            elif not ms_ans:
                self.grade("81.saved", SKIP, f"no {ms} module answered, nothing to save")
            elif unsaved:
                self.grade("81.saved", FAIL, "not saved \"checked on this car\": " + ", ".join(unsaved),
                           [f"{n}: {(invm.get(n) or {}).get('confidence')}" for n in ms_ans], [inv_path])
            else:
                self.grade("81.saved", PASS, f"{', '.join(ms_ans)} saved \"checked on this car\" in "
                           "module_inventory.json", [f"{n}: checked on this car" for n in ms_ans], [inv_path])
        if restored and rec.get("adapter_restored"):
            self.grade("81.restored", PASS, "Adapter restored: yes", ev_restored, [log])
        else:
            self.grade("81.restored", FAIL, "adapter not confirmed restored", ev_restored, [log])
        self.need_adapter(rc, out, "module discover")
        return {"json": self.rel(js), "log": self.rel(log)}

    def a_scan_modules(self):
        rec, rc, out, log, files = self.scan("scan_modules", modules=True)
        mc = (rec or {}).get("module_codes") or {}
        self.ctx["scan_modules"] = [self.rel(p) for p in files if p.suffix == ".json"]
        ev_restored = [l for l in out.splitlines() if l.startswith("Adapter restored") or "WARNING" in l]
        if not mc.get("read"):
            why = f"couldn't read: module codes not read ({mc.get('reason') or 'no module_codes in the scan'})"
            for iid in ("80.listed", "80.restored", "80.forscan", "81.codes"):
                self.grade(iid, FAIL, why, _tail(out), files + [log])
            self.need_adapter(rc, out, "obd_tool scan --modules")
            return {"json": self.ctx["scan_modules"]}
        mods = mc.get("modules") or {}
        inv = (load_json(self.vdir / "module_inventory.json") or {}).get("modules") or {}
        missing = [n for n in inv if n not in mods]
        rows = [f"{m.get('bus')} {n}: {m.get('result_text')}" for n, m in mods.items()]
        read = [n for n, m in mods.items() if m.get("result") in READ_RESULTS]
        broke = stopped_by(mc)
        if broke:
            self.grade("80.listed", FAIL, f"couldn't read: the module read stopped ({broke})", rows, files)
        elif not read:
            self.grade("80.listed", FAIL, "couldn't read: every module is listed as not read", rows, files)
        elif not inv:
            self.grade("80.listed", FAIL, "couldn't read: module_inventory.json is missing or empty", rows, files)
        elif missing:
            self.grade("80.listed", FAIL, "not listed: " + ", ".join(missing), rows, files)
        else:
            self.grade("80.listed", PASS, f"all {len(inv)} inventory modules listed, {len(read)} read"
                       + (f" ({len(mods) - len(read)} not read: see the rows)" if len(read) < len(mods) else ""),
                       rows, files)
        if mc.get("adapter_restored") and "Adapter restored: yes" in "\n".join(
                Path(p).read_text(encoding="utf-8", errors="replace") for p in files if p.suffix == ".md"):
            self.grade("80.restored", PASS, "Adapter restored: yes", ev_restored, files)
        else:
            self.grade("80.restored", FAIL, "adapter not confirmed restored"
                       + (f" ({'; '.join(mc.get('restore_problems') or [])})" if mc.get("restore_problems") else ""),
                       ev_restored, files)
        codes = [f"{m.get('bus')} {n}: {', '.join(c['code'] + ' (' + c.get('description', '') + ')' for c in m['codes'])}"
                 for n, m in mods.items() if m.get("codes")]
        self.grade("80.forscan", LOOK, "compare with FORScan's report: " + (f"{len(codes)} module(s) with codes"
                   if codes else "no module codes read") + "; unread: " + (", ".join(mc.get("unread") or []) or "none"),
                   codes or ["no codes in any module that could be read"], files)
        ms = [b for b in mc.get("buses") or [] if b != mc.get("bus")]
        if not ms:
            self.grade("81.codes", FAIL, "scan --modules read no extra bus (MS-CAN)", [f"buses: {mc.get('buses')}"],
                       files)
        else:
            msm = {n: m for n, m in mods.items() if m.get("bus") in ms}
            heard = {n: m for n, m in msm.items() if m.get("result") in ("codes", "no_codes")}
            ev = [f"{m.get('bus')} {n}: {m.get('result_text')}" for n, m in msm.items()]
            if broke:
                self.grade("81.codes", FAIL, f"couldn't read: the module read stopped ({broke})", ev, files)
            elif heard and "SJB" in heard:
                self.grade("81.codes", PASS, f"{', '.join(ms)}: codes or \"no codes\" from {', '.join(heard)}", ev,
                           files)
            elif heard:
                self.grade("81.codes", LOOK, f"{', '.join(ms)}: read {', '.join(heard)}, but not the SJB", ev, files)
            else:
                self.grade("81.codes", FAIL, f"no {', '.join(ms)} module gave codes or \"no codes\" "
                           f"({mc.get('bus_status')})", ev, files)
        self.need_adapter(rc, out, "obd_tool scan --modules")
        return {"json": self.ctx["scan_modules"]}

    def a_scan_after(self):
        rec, rc, out, log, files = self.scan("scan_after_keyon")
        ok, ev = scan_ok(rec, out)
        g, why = (PASS, "scan saved, engine computer answered, every section read") if ok else (FAIL, ev[0])
        for iid in ("79.scan_after", "80.scan_after", "81.scan_after"):
            self.grade(iid, g, why, ev, files + [log])
        self.ctx["scan_after_keyon"] = [self.rel(p) for p in files if p.suffix == ".json"]
        # 80.engine: the engine part of scan --modules vs this plain scan
        mod = self.ctx.get("scan_modules")
        if self.in_scope("80.engine"):
            if not (mod and rec):
                self.grade("80.engine", FAIL, "couldn't read: one of the two scans is missing", [], files)
            else:
                import scan_data as sd
                a = sd.load_scan(self.vdir / mod[0])
                diffs = [k for k in ("stored", "pending", "permanent")
                         if sorted((a.get("codes") or {}).get(k) or []) != sorted((rec.get("codes") or {}).get(k) or [])]
                diffs += ["VIN"] if a.get("vin_last6") != rec.get("vin_last6") else []
                diffs += ["MIL"] if a.get("mil") != rec.get("mil") else []
                ev = [f"scan --modules {k}: {(a.get('codes') or {}).get(k)}; plain: {(rec.get('codes') or {}).get(k)}"
                      for k in ("stored", "pending", "permanent")]
                if sd.not_read(a) or sd.not_read(rec) or sd.unreadable(a) or sd.unreadable(rec):
                    self.grade("80.engine", LOOK, "a scan didn't read every section: "
                               f"{sorted(sd.not_read(a) | sd.not_read(rec) | sd.unreadable(a) | sd.unreadable(rec))}", ev, [self.vdir / mod[0]] + files)
                elif diffs:
                    self.grade("80.engine", LOOK, "differs: " + ", ".join(diffs) + " (a code may have set between "
                               "the scans; look before calling it a bug)", ev, [self.vdir / mod[0]] + files)
                else:
                    self.grade("80.engine", PASS, "same engine codes, MIL and VIN", ev, [self.vdir / mod[0]] + files)
        return {"json": self.ctx["scan_after_keyon"]}

    # ------------------------------------------------------------------ phase B
    def phase_warm(self):
        print("\n== B. Engine running, warm idle ==")
        self.ensure_vin()
        self.gate_warm()
        if self.wants(78, 82):
            self.step("B.probe", self.b_probe)
        if self.wants(78):
            self.step("B.read", self.b_read)
        if self.wants(82):
            self.b_logs()   # each 5-minute log is its own step
        if self.wants(83):
            self.step("B.cat", self.b_cat)
        if self.wants(78, 82):
            self.step("B.scan_after", self.b_scan_after)
        return "done", ""

    def gate_warm(self):
        t0, cued, limit, sized = self.clock(), False, GATE_MAX_S, False   # engine never started: 15 min
        while True:
            g_rc, g_out, rpm, cool, _log = self.poll_gate("gate_warm")
            off = raw_key_off(g_rc, g_out)   # key off: not ready yet, keep polling
            if not sized and rpm and cool is not None:   # sized and timed once the engine runs (#100): time
                t0, limit, sized = self.clock(), warm_gate_s(cool), True   # before the start doesn't count
            if rpm is not None and rpm > WARM_RPM and cool is not None and cool >= WARM_COOLANT_C:
                print(f"Gate: {rpm:.0f} rpm, coolant {cool:.0f} C: warm.")
                return {"rpm": rpm, "coolant_C": cool}
            left = limit - (self.clock() - t0)
            print(f"Gate: {'key off (no ECU answered)' if off else 'no answer' if rpm is None else f'{rpm:.0f} rpm'}"
                  ", coolant "
                  f"{'?' if cool is None else f'{cool:.0f} C'}: waiting for rpm > {WARM_RPM} and coolant >= "
                  f"{WARM_COOLANT_C:.0f} C ({max(0, left) / 60:.0f} min left)", flush=True)
            if not cued:
                self.say("Start the engine and let it idle.")
                cued = True
            if left <= 0:
                cold = (f"coolant {cool:.0f} °C" if cool is not None else "coolant no answer") + \
                       (f", {rpm:.0f} rpm" if rpm is not None else ", rpm no answer")
                if self.interactive and not self.prompt(f"Engine not warm yet ({cold}). Keep waiting another "
                                                        "10 min? [Y/n] ").startswith("n"):
                    limit += GATE_MORE_S
                    continue
                raise Stop(f"engine not warm yet ({cold}): run `{self.diag()} {self.vdir.name} car_checks run --resume` "
                           "when warm")
            self.sleep(GATE_EVERY_S)

    def b_probe(self):
        rc, out, log = self.tool("module_probe", ["module", "probe"])
        js = next((p for p in saved_files(out, self.vdir, ".json") if p.name.startswith("enhanced_")), None)
        rec = load_json(js) if js else None
        files = [log] + ([js, js.with_suffix(".md")] if js else [])
        restored = rec is not None and rec.get("adapter_restored") and adapter_ok(out)
        if rec is None:
            self.grade("78.probe", FAIL, f"couldn't read: module probe saved no report (exit {rc})", _tail(out), files)
            self.grade("82.supported", FAIL, "couldn't read: no probe report", [], files)
        else:
            dids = {d: v for m in (rec.get("modules") or {}).values() for d, v in (m.get("dids") or {}).items()}
            ok = [d for d, v in dids.items() if v.get("status") == "ok"]
            broke = stopped_by(rec)
            self.grade("78.probe", PASS if restored and rc == 0 and ok and not broke else FAIL,
                       (f"couldn't read: probe stopped ({broke}); " if broke else "")
                       + f"{len(ok)} of {len(dids)} DIDs answered; adapter "
                       + ("restored" if restored else "NOT confirmed restored"),
                       [f"{d}: {v.get('status_text')}" for d, v in dids.items()], files)
            bad = [f"{d} {dids[d]['status_text'] if d in dids else 'not asked'}" for d in ENHANCED_DIDS
                   if (dids.get(d) or {}).get("status") != "ok"]
            self.grade("82.supported", FAIL if bad or broke else PASS,
                       (f"couldn't read: probe stopped ({broke})" + (f"; not answered: {'; '.join(bad)}" if bad else "")
                        if broke else ("not supported: " + "; ".join(bad)) if bad else "all seven answered"),
                       [f"{d}: {(dids.get(d) or {}).get('status_text', 'not asked')}" for d in ENHANCED_DIDS], files)
        self.need_adapter(rc, out, "module probe")
        return {"json": self.rel(js) if js else None}

    def b_read(self):
        rc, out, log = self.tool("module_read", ["module", "read", *ENHANCED_DIDS])
        js = next((p for p in saved_files(out, self.vdir, ".json") if p.name.startswith("enhanced_")), None)
        rec = load_json(js) if js else None
        files = [log] + ([js, js.with_suffix(".md")] if js else [])
        if rec is None:
            self.grade("78.read", FAIL, f"couldn't read: module read saved no report (exit {rc})", _tail(out), files)
            self.grade("78.restored", FAIL, "couldn't read: no report", [], files)
        else:
            dids = {d: v for m in (rec.get("modules") or {}).values() for d, v in (m.get("dids") or {}).items()}
            ev = [f"{d} {v.get('name')}: " + (f"{v['value']:g} {v.get('unit') or ''}".rstrip()
                                             if v.get("value") is not None else v.get("status_text", "?"))
                  for d, v in dids.items()]
            missing = [d for d in ENHANCED_DIDS if (dids.get(d) or {}).get("value") is None]
            tft = (dids.get("1E1C") or {}).get("value")
            misf = {d: (dids.get(d) or {}).get("value") for d in ENHANCED_DIDS[1:]}
            vals = [v for v in misf.values() if v is not None]
            out_r = [f"{d} {v:g}" for d, v in misf.items() if v is not None and abs(v) > MISF_SANE]
            odd_misf = (("misfire values outside +/-" + f"{MISF_SANE:g}: " + ", ".join(out_r)) if out_r else
                        (f"all six misfire values are {vals[0]:g}: stuck? (all 0 is normal at a smooth idle)"
                         if len(vals) == 6 and len(set(vals)) == 1 and vals[0] != 0 else ""))
            broke = stopped_by(rec)
            if broke:
                self.grade("78.read", FAIL, f"couldn't read: module read stopped ({broke})", ev, files)
            elif missing:
                self.grade("78.read", FAIL, "no value for " + ", ".join(missing), ev, files)
            elif not TFT_SANE_C[0] <= tft <= TFT_SANE_C[1]:
                self.grade("78.read", LOOK, f"transmission temp {tft:g} C is outside {TFT_SANE_C[0]:.0f}-"
                           f"{TFT_SANE_C[1]:.0f} C at warm idle", ev, files)
            elif odd_misf:
                self.grade("78.read", LOOK, odd_misf, ev, files)
            else:
                self.grade("78.read", PASS, f"all seven read; transmission {tft:g} C", ev, files)
            ok = bool(rec.get("adapter_restored")) and adapter_ok(out)
            self.grade("78.restored", PASS if ok else FAIL, "Adapter restored: yes" if ok else
                       "adapter not confirmed restored", [l for l in out.splitlines() if "restored" in l], files)
        self.need_adapter(rc, out, "module read")
        return {"json": self.rel(js) if js else None}

    def b_log(self, name, extra):
        """One 5-minute idle log. Never raises: b_logs grades first, then stops if the adapter isn't restored."""
        rc, out, log = self.tool(name, ["obd_log", name, str(LOG_S), *extra])
        m = HZ.search(out)
        csvp = None
        if m:
            p = Path(m.group(1))
            csvp = p if p.is_absolute() else self.vdir / p
        ok = adapter_ok(out)
        return {"rc": rc, "hz": float(m.group(4)) if m else None, "rows": int(m.group(2)) if m else None,
                "csv": self.rel(csvp) if csvp else None, "log": self.rel(log), "hz_line": m.group(0) if m else None,
                "summary": [l for l in out.splitlines()
                            if l.startswith(("Enhanced reads:", "Adapter restored", "WARNING", "--enhanced"))
                            or (l.startswith("  ") and re.search(r"stopped early|: blank \d+ time|ended early", l))],
                "stopped_early": next((l.split(":", 1)[1].strip() or "no reason given" for l in out.splitlines()
                                       if l.startswith("  stopped early:")), None),
                "has_summary": "Enhanced reads:" in out, "restored_line": "Adapter restored (" in out,
                "adapter_ok": ok, "retry": not ok}

    def b_logs(self):
        off = self.step("B.log_off", lambda: self.b_log("warm_idle_82off", []))
        on = self.step("B.log_on", lambda: self.b_log("warm_idle_82on", ["--enhanced"])) if off["adapter_ok"] \
            else None
        res = {"warm_idle_82off": off, "warm_idle_82on": on or {"hz": None, "csv": None, "hz_line": None,
                                                                 "log": None, "summary": [], "has_summary": False}}
        files = [self.vdir / r[k] for r in res.values() for k in ("log", "csv") if r.get(k)]
        on = res["warm_idle_82on"]
        early = on.get("stopped_early")
        if off["hz"] and on["hz"] and early:
            self.grade("82.rate", LOOK, f"Ford reads stopped early ({early}): the on rate ({on['hz']:g} Hz) isn't an "
                       "--enhanced rate; rerun: " + self.redo_cmd("warm", 82), [off["hz_line"], on["hz_line"]] + on["summary"], files)
        elif off["hz"] and on["hz"]:
            self.grade("82.rate", PASS, f"recorded: {off['hz']:g} Hz off, {on['hz']:g} Hz on (ratio "
                       f"{on['hz'] / off['hz']:.2f}); write both in PR #95", [off["hz_line"], on["hz_line"]], files)
        else:
            self.grade("82.rate", FAIL, "couldn't read the Hz line of " + ", ".join(
                n for n, r in res.items() if not r["hz"]), [r["hz_line"] or f"{n}: no Hz line" for n, r in
                                                            res.items()], files)
        cols = ("tft_C",) + MISF_COLS
        n = column_values(self.vdir / on["csv"], cols) if on["csv"] else None
        rows = (csv_rate(self.vdir / on["csv"]) or {}).get("rows") if on["csv"] else None
        if n is None:
            self.grade("82.columns", FAIL, "couldn't read the 82on CSV", [], files)
        else:
            ev = [f"{c}: {'missing' if n[c] is None else f'{n[c]} cells'} of {rows} rows" for c in cols] + on["summary"]
            empty = [c for c in cols if not n[c]]
            thin = [c for c in cols if n[c] and rows and n[c] < COL_MIN_FILL * rows]
            if empty:
                self.grade("82.columns", FAIL, "no values in " + ", ".join(empty), ev, files)
            elif early or thin:
                self.grade("82.columns", LOOK, (f"Ford reads stopped early ({early}); " if early else "")
                           + (f"filled in under half the rows: {', '.join(thin)}" if thin else "columns have values")
                           + "; rerun warm_idle_82on: " + self.redo_cmd("warm", 82), ev, files)
            else:
                self.grade("82.columns", PASS, "all seven columns have values in at least half the rows", ev, files)
        has_sum = on["has_summary"]
        ok = on.get("restored_line") and on.get("adapter_ok")
        self.grade("82.restored", PASS if has_sum and ok else FAIL,
                   "Enhanced summary printed, adapter restored"
                   + (f" (the Ford reads stopped early: {early})" if early else "") if has_sum and ok else
                   ("couldn't read: the --enhanced log didn't run" if not on.get("log") else
                    "couldn't read: no Enhanced summary (did --enhanced start?)" if not has_sum else
                    "adapter not confirmed restored"), on["summary"], files)
        for r, what in ((off, "obd_log"), (res["warm_idle_82on"], "obd_log --enhanced")):
            if r.get("log") and not r.get("adapter_ok"):
                self.need_adapter(r["rc"], "\n".join(r["summary"]) or "Adapter restored: NO", what)

    def b_cat(self):
        rc, out, log = self.tool("cat_temp_capture", ["cat_temp_capture"])
        cap = next(iter(saved_files(out, self.vdir, ".txt")), None)
        m = VERDICT.search(out)
        files = [log] + ([cap] if cap else [])
        ev = [l for l in out.splitlines() if l.startswith(("Complete rounds", "Paired", "Single", "Verdict"))]
        if rc != 0 or not m or not cap:
            self.grade("83.verdict", FAIL, f"couldn't read: no verdict (exit {rc})", ev or _tail(out), files)
        elif m.group(1) == "car":
            self.grade("83.verdict", LOOK, f"verdict car: one shared PCM value. To do: copy {self.rel(cap)} to "
                       f"tests/fixtures/cat_temp/{self.state['date']}_{self.vdir.name}.txt, add "
                       f"[cat_temp:shared checked {self.state['date']}] to the profile's Engine facts, write "
                       "\"car\" with this evidence in PR #87", ev, files)
        elif m.group(1).startswith("logger"):
            self.grade("83.verdict", LOOK, f"verdict {m.group(1)}: the logger. To do: copy {self.rel(cap)} to "
                       f"tests/fixtures/cat_temp/{self.state['date']}_{self.vdir.name}.txt and fix obd_log against "
                       "it; write \"logger\" with this evidence in PR #87", ev, files)
        else:
            self.grade("83.verdict", FAIL, f"verdict {m.group(1)}: {m.group(2)}", ev, files)
        self.need_adapter(rc, out, "cat_temp_capture")
        # its unittest, the way PR #87 runs it (RealCapture skips until the capture is copied into fixtures)
        trc, tout, tlog = self.tool("cat_temp_unittest", ["-m", "unittest", "tests.test_obd_log_cat_temp", "-v"],
                                    python=True)
        summary = [l for l in tout.splitlines() if re.match(r"^(Ran \d+|OK|FAILED)", l)]
        skipped = [l for l in tout.splitlines() if "RealCapture" in l or "skipped" in l.lower()][:4]
        if trc == 0 and any(l.startswith("OK") for l in summary):
            real = [l for l in tout.splitlines() if "RealCapture" in l and "skipped" in l]
            self.grade("83.unittest", LOOK if real else PASS,
                       ("passes, but RealCapture skipped: copy the capture into tests/fixtures/cat_temp/ and rerun "
                        "`CAR_DIAG_VOICE=0 .venv/bin/python -m unittest tests.test_obd_log_cat_temp -v`")
                       if real else "passes on the saved capture", summary + skipped, [tlog])
        else:
            self.grade("83.unittest", FAIL, f"unittest failed (exit {trc})", summary + _tail(tout, 8), [tlog])
        return {"capture": self.rel(cap) if cap else None, "verdict": m.group(1) if m else None}

    def b_scan_after(self):
        rec, _rc, out, log, files = self.scan("scan_after_warm")
        ok, ev = scan_ok(rec, out)
        for iid in ("78.scan_after", "82.scan_after"):
            self.grade(iid, PASS if ok else FAIL, "scan saved, engine computer answered, every section read" if ok
                       else ev[0], ev, files + [log])
        return {"json": [self.rel(p) for p in files if p.suffix == ".json"]}

    # ------------------------------------------------------------------ phase C
    def phase_drive(self):
        print("\n== C. Drive ==")
        if self.ctx.get("drive_running") and not self.ctx.get("drive_ungraded") and not self.own_json() \
                and not self.ctx.get("drive_log"):
            self.drive_not_running()   # interrupted before `drive start` wrote anything: nothing to stop
        if self.ctx.get("drive_running") or self.ctx.get("drive_ungraded"):
            return self.c_continue()
        if self.interactive and not self.parked:
            if self.prompt("Press Enter to start logging, car still parked, or type 'skip': ").startswith("s"):
                self.skip_phase_items("drive", "drive skipped by the owner")
                return "skipped", "drive skipped by the owner"
        if self.parked:
            raise Stop(f"no drive from this pass to stop: start one with {self.diag()} "
                       f"{self.vdir.name} car_checks run --phase drive --resume")
        self.ensure_vin()
        if not self.c_start():
            return "done", ""
        return self.c_continue()

    def c_start(self):
        """drive start. The drive is marked possibly running (with the time) before the call, so a Ctrl-C or crash
        in the middle still stops it: only a .drive.json started at or after that time is this run's drive."""
        why = self.stray_logger(self.ctx)
        if why:
            raise Stop(why)
        self.ctx["stored_at_start"] = self.latest_stored()   # always the newest scan before this drive
        self.ctx["drive_t0"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.ctx["drive_running"] = True
        self.save()
        # #99: the watcher speaks the 15-minute "park" cue; car_checks' own "Logging" line is the only ready cue
        rc, out, log = self.tool("drive_start", ["drive", "start", "--drive-cue", str(DRIVE_MIN_S // 60),
                                                 "--no-ready-cue"])
        st = load_json(self.vdir / "logs" / ".drive.json") or {}
        self.ctx["drive_start_log"] = self.rel(log)
        if rc != 0 or "Logger running" not in out:
            if self.own_json():
                self.stop_drive()
            self.ctx["drive_running"] = self.ctx["drive_ungraded"] = False
            self.grade("86.drive", FAIL, f"drive start failed (exit {rc})", _tail(out), [log])
            for iid in ("86.no_old", "86.rate", "86.captures"):
                self.grade(iid, SKIP, "no drive was logged")
            self.need_adapter(rc, out, "drive start")
            return False
        self.ctx["drive_log"] = st.get("log")
        self.ctx["drive_started"] = st.get("started")
        self.ctx["drive_pid"] = st.get("log_pid")   # drive stop drops it from .drive.json: kept for a stray logger
        self.ctx["drive_ctime"] = st.get("log_ctime")   # Windows: tells the logger from a reused PID
        if st.get("log") and st["log"] not in self.ctx.setdefault("pass_drives", []):
            self.ctx["pass_drives"].append(st["log"])
        self.save()
        # #99: logging runs from now, but the 15 minutes count from the first move, never parked idle
        timer = ("You'll hear when they're done." if self.voice_on() else
                 "Voice is off: time the 15 minutes yourself, or have a passenger watch.")
        first = "Logging. Drive when ready; the 15 minutes start when the car moves. " + timer
        if self.interactive:
            self.say(first + " Then park and press Enter.")
        else:
            self.say(first + " Then park and run car checks parked.")
            print(f"Logging. The 15 minutes start when the car first moves, not now. Drive 15 minutes, park, then "
                  f"run `{self.diag()} {self.vdir.name} car_checks parked`")
        print("Nobody touches the laptop while driving.")
        return True

    def voice_on(self):
        """Whether the watcher's 15-minute cue will be heard: `diag voice` (or CAR_DIAG_VOICE) on, and a speech
        engine this machine has (platform_util's pick: macOS say, PowerShell System.Speech, spd-say/espeak)."""
        import platform_util as pu
        return bool(pu.voice_enabled() and pu._pick_voice())

    def c_continue(self):
        """The drive is (or was) logging: wait for parking (interactive), or leave it to `parked`."""
        halted = self.prev.get("drive") == "stopped"   # a Ctrl-C or crash: stop it now, don't keep driving
        if self.ctx.get("drive_running") and self.own_drive() and not (self.parked or halted):
            msg = f"the drive is logging: after parking, run `{self.diag()} {self.vdir.name} car_checks parked`"
            if not self.interactive:
                return "driving", msg
            try:
                # #99: one prompt, the owner's explicit "parked". The drive stops only then: an Enter before the
                # car has driven, or while a live log still shows movement, is asked again; `stop` always ends it.
                prompt = "Press Enter after you've parked: "
                while True:
                    if self.ask(prompt).strip().lower() == "stop":
                        break
                    prompt = "Press Enter after you've parked (or type stop): "
                    why = self.not_parked_yet()
                    if not why:
                        break
                    self.say(why)
            except EOFError:
                return "driving", msg
        self.c_stop_and_grade()
        return "done", ""

    def not_parked_yet(self):
        """#99: why a parked Enter doesn't stop the drive yet, or '' to stop it. Hasn't driven (a log with a speed
        column and no sustained movement): ask again. Last row moving: ask again while the log is live (written
        in the last LOG_LIVE_S), else the logger stopped mid-move (adapter loose, crash): say so and stop once."""
        csvp = self.drive_csv()
        clk = self.drive_clock(csvp)
        if not clk or not clk["rows"] or not clk["has_speed"]:
            return ""   # can't tell: stop, and the grade says why
        if not clk["moved"]:
            return "The car hasn't driven yet. Drive first, or type stop to end without a drive."
        if clk["last_speed"] and clk["last_speed"] > 0:
            try:
                age = time.time() - os.path.getmtime(csvp)
            except OSError:
                age = LOG_LIVE_S + 1
            if age <= LOG_LIVE_S:
                return "Still moving: press Enter again once parked."
            self.say(f"The log stopped at {(clk['last_wall'] or '?')[:5]} at {clk['last_speed'] * 0.621371:.0f} mph; "
                  "stopping now.")
        return ""

    def drive_clock(self, csvp):
        """#99: the drive log's clocks (drive_clock): drive time from the first sustained movement to the last,
        stops over 3 min left out; without a sustained movement there is no drive."""
        return drive_clock.clock(csvp) if csvp else None

    def drive_csv(self):
        """This pass's drive log (ctx drive_log) as a path, or None."""
        log = self.ctx.get("drive_log")
        if not log or not str(log).endswith(".csv"):
            return None
        return Path(log) if Path(log).is_absolute() else self.vdir / log

    def own_json(self):
        """.drive.json when it is this pass's drive (started at or after drive_t0) and not stopped, else None."""
        st = load_json(self.vdir / "logs" / ".drive.json")
        t0 = self.ctx.get("drive_t0")
        return st if st and t0 and not st.get("stopped") and str(st.get("started") or "") >= t0 else None

    def own_drive(self):
        """.drive.json of this pass's drive while a process of it is still running, else None."""
        st = self.own_json()
        return st if st and self.drive_live(st) else None

    def drive_not_running(self):
        """Clear drive_running without a grade. When .drive.json is this pass's drive and says stopped (a Ctrl-C
        in or after `drive stop`), the drive happened: mark it ungraded so `parked` / --resume grade it (as a
        stop nobody here saw) instead of asking for a new drive."""
        self.ctx["drive_running"] = False
        js = load_json(self.vdir / "logs" / ".drive.json") or {}
        t0 = self.ctx.get("drive_t0")
        if js.get("stopped") and t0 and str(js.get("started") or "") >= t0:
            self.ctx["drive_ungraded"] = True
        self.save()

    def stop_drive(self):
        rc, out, log = self.tool("drive_stop", ["drive", "stop"])
        self.ctx["drive_running"] = False
        self.ctx["drive_ungraded"] = True
        self.ctx["drive_stop"] = {"rc": rc, "log": self.rel(log)}
        self.save()
        return rc, out, log

    def c_stop_and_grade(self):
        by_hand = False
        if self.own_json():   # this pass's drive, not marked stopped: always `drive stop`, alive or not (a power
            rc, out, log = self.stop_drive()   # cut or a dead logger still needs its captures finished)
            stopped = rc == 0
        else:   # stopped earlier (Ctrl-C) or by hand: grade from what's saved
            self.ctx["drive_running"] = False
            ds = self.ctx.get("drive_stop") or {}
            rc, log = ds.get("rc"), (self.vdir / ds["log"]) if ds.get("log") else None
            out = log.read_text(encoding="utf-8", errors="replace") if log and log.exists() else ""
            js = load_json(self.vdir / "logs" / ".drive.json") or {}
            t0 = self.ctx.get("drive_t0")
            ours = bool(js.get("stopped") and t0 and str(js.get("started") or "") >= t0)
            stopped = ours if not out else rc == 0   # stopped by hand: .drive.json; by us: that stop's output
            by_hand = stopped and not out             # nobody here saw what that stop did to the logger
        left = stop_left_running(out) if stopped and out else ""
        st = load_json(self.vdir / "logs" / ".drive.json") or {}
        csvp = st.get("log") or self.ctx.get("drive_log")
        csvp = (self.vdir / csvp) if csvp and not Path(csvp).is_absolute() else Path(csvp) if csvp else None
        files = [p for p in (self.vdir / self.ctx["drive_start_log"] if self.ctx.get("drive_start_log") else None,
                             log, csvp) if p]
        rate = csv_rate(csvp) if csvp else None
        a, b = _when(st.get("started")), _when(st.get("stopped"))
        wall = (b - a).total_seconds() if a and b and b > a else None
        ev = [l for l in out.splitlines() if l.strip().startswith(("Drive ", "Log ", "Captures", "Alerts"))] \
            or _tail(out)
        ev += [f".drive.json: started {st.get('started')}, stopped {st.get('stopped')}"]
        watch = []   # the code watch wasn't on for the whole drive, though no _codewatch_off file says so
        left_why, left_cuts = logger_not_clean(left) if left else ("", False)
        if left and left_cuts:
            watch.append(f"drive stop: log {left} ({left_why})")
        outp = st.get("out") or (str(csvp.with_suffix("")) + "_obd.out" if csvp else None)
        outp = (self.vdir / outp) if outp and not Path(outp).is_absolute() else Path(outp) if outp else None
        crashed = ""
        if outp:
            try:
                lines = outp.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            hit = [l.strip() for l in lines
                   if "captures off:" in l or "no new-code captures" in l or "captures limited:" in l]
            watch += [f"{outp.name}: {l}" for l in hit]
            if any(l.startswith("Traceback") for l in lines):
                last = next((l.strip() for l in reversed(lines) if l.strip()), "Traceback")
                crashed = f"logger crashed: {last}"
                watch.append(f"{outp.name}: {crashed}")
                ev.append(f"{outp.name}: {crashed}")
            if hit or crashed:
                files = files + [outp]
        still = ""
        try:
            mt = dt.datetime.fromtimestamp(csvp.stat().st_mtime) if csvp else None
        except OSError:
            mt = None
        if mt and b and (mt - b).total_seconds() > STOP_SLACK_S:
            still = (f"logger still running? the drive log was written at {mt:%H:%M:%S}, "
                     f"{(mt - b).total_seconds():.0f} s after the stop at {b:%H:%M:%S}")
            ev.append(still)
        stray = None   # a logger this drive may have left running: no drive starts while it's alive
        if (left and not left_cuts) or still:
            m = re.search(r"PID (\d+)", left or "")
            stray = int(m.group(1)) if m else self.ctx.get("drive_pid")
            self.ctx["left_running_pid"] = stray
            self.ctx["left_running_boot"] = st.get("boot_id") or self.boot_id()   # the logger's boot
            self.ctx["left_running_ctime"] = st.get("log_ctime") or self.ctx.get("drive_ctime")
        clk = self.drive_clock(csvp)
        ev.append(drive_clock.describe(clk))
        length = clk["drive_s"] if clk else 0   # #99: first move to last (stops count), never parked idle
        if not rate or not rate["rows"]:
            short = ""
        elif not clk or not clk["has_speed"]:
            short = "can't tell when the drive began (no speed column in the drive log): drive again: " \
                + self.redo_cmd("drive", 86)
        elif not clk["moved"]:   # no movement of 20 s or more is no drive (a spike or a reposition isn't)
            short = (f"the car never drove in the log (no movement of {drive_clock.SUSTAIN_S:.0f} s or more in "
                     f"{clk['capture_s'] / 60:.1f} min of logging): "
                     "drive again: " + self.redo_cmd("drive", 86))
        elif length < DRIVE_MIN_S:
            parked = clk["before_s"] + clk["after_s"]
            short = (f"drive was {length / 60:.1f} min from the first move at {clk['move_wall'] or '?'} to the last "
                     f"({clk['moving_s'] / 60:.1f} moving{_parked_mid(clk)}"
                     + (f"; logging ran {clk['capture_s'] / 60:.1f} min, {parked / 60:.1f} of it parked before or "
                        "after" if parked >= 60 else "") + ")"
                     + f", the check needs {DRIVE_MIN_S // 60}+; drive again: " + self.redo_cmd("drive", 86))
        else:
            short = ""
        self.ctx["drive_clock"] = drive_clock.record(clk)
        if not rate or not rate["rows"]:
            self.grade("86.drive", FAIL, f"couldn't read: drive log {'unreadable' if not rate else 'empty'} "
                       f"(drive stop exit {rc})", ev, files)
        elif not stopped:
            self.grade("86.drive", LOOK, f"drive stop didn't confirm the stop (exit {rc}): run `{self.diag()} "
                       f"{self.vdir.name} drive stop` and check its captures", ev, files)
        elif by_hand:
            self.grade("86.drive", LOOK, "stopped by hand: check that `drive stop` said `log stopped` (not left "
                       "alone or couldn't stop)" + (f"; {still}: " + self.stop_then_redo(stray) if still else "")
                       + (f"; {short}" if short else ""), ev, files)
        elif left:
            self.grade("86.drive", LOOK, left_why + ("" if left_cuts else ": " + self.stop_then_redo(stray))
                       + (f"; {crashed}" if crashed else ""), ev, files)
        elif crashed:
            self.grade("86.drive", LOOK, crashed, ev, files)
        elif still:
            self.grade("86.drive", LOOK, still + ": " + self.stop_then_redo(stray), ev, files)
        elif short:
            self.grade("86.drive", LOOK, short, ev, files)
        elif wall and rate["seconds"] < DRIVE_COVER * wall:
            self.grade("86.drive", LOOK, f"the log covers {rate['seconds'] / 60:.1f} of the drive's {wall / 60:.1f} "
                       "min: the logger stopped early (power cut, unplugged adapter?)", ev, files)
        else:
            self.grade("86.drive", PASS, f"stopped; drove {length / 60:.1f} min from the first move at "
                       f"{clk['move_wall'] or '?'} to the last ({clk['moving_s'] / 60:.1f} moving{_parked_mid(clk)})"
                       + f"; {rate['rows']} rows over {rate['seconds'] / 60:.1f} min of logging"
                       + (f" of {wall / 60:.1f}" if wall else ""), ev, files)
        import capture
        caps = []
        for p in (capture.captures_for(csvp) if csvp else []):
            caps.append((p, load_json(p)))
        off = capture.read_codes_off(csvp) if csvp else None
        off_ev, off_why = [], ""
        try:
            with open(csvp, newline="", encoding="utf-8", errors="replace") as f:
                head = next(csv.reader(f), [])
            lack = [c for c in ("dtc_count", "dtc_mil") if c not in head]
            if lack:
                watch.append(f"{csvp.name}: no {', '.join(lack)} column (the code watch never ran)")
        except (OSError, TypeError, StopIteration):
            watch.append("drive log unreadable: can't tell whether the code watch ran")
        if off:
            offp = capture.codes_off_path(csvp)
            files = files + [offp]
            off_why = (f"code watch off from {off.get('since') or '?'}: {off.get('why') or 'no reason given'}; codes "
                       "after that weren't captured")
            off_ev = [f"{offp.name}: {off.get('line') or off_why}"] + [l.strip() for l in out.splitlines()
                                                                       if "Captures stopped" in l]
        if watch:
            lim = [w for w in watch if "captures limited:" in w]
            why = ([] if len(lim) == len(watch) else ["code watch wasn't on for the whole drive"]) + (
                ["code watch limited: start codes were unreadable, so a code that set before they were read "
                 "counts as old"] if lim else [])
            off_why = "; ".join(([off_why] if off_why else []) + why)
            off_ev = off_ev + watch
        off = off or bool(watch)
        start = self.ctx.get("stored_at_start") or {}
        old = set(start.get("codes") or [])
        hits = [(p, r) for p, r in caps if r and old & set(r.get("new_codes") or [])]
        if not start.get("scan"):
            self.grade("86.no_old", LOOK, "no scan before the drive to compare with; captures: "
                       + (", ".join(p.name for p, _ in caps) or "none"), [], files)
        elif start.get("undecoded") and caps:
            self.grade("86.no_old", LOOK, "the start scan's stored codes were unreadable, so old vs new can't be "
                       "told apart; captures: " + ", ".join(p.name for p, _ in caps), [], files)
        elif hits:
            self.grade("86.no_old", FAIL, "capture for a code stored at the start: " + ", ".join(
                f"{p.name} ({', '.join(old & set(r.get('new_codes') or []))})" for p, r in hits),
                [f"stored at start ({start.get('scan')}): {sorted(old) or 'none'}"], files + [p for p, _ in hits])
        elif off:
            self.grade("86.no_old", LOOK, off_why, off_ev + [f"stored at start ({start.get('scan')}): "
                                                             f"{sorted(old) or 'none'}"], files)
        else:
            self.grade("86.no_old", PASS, f"{len(caps)} capture(s), none for the {len(old)} code(s) stored at the "
                       "start", [f"stored at start ({start.get('scan')}): {sorted(old) or 'none'}"], files)
        base, brate = None, None
        kept = self.ctx.get("rate_baseline")   # the baseline chosen for this pass's first drive
        if kept and (self.vdir / kept).exists():
            base, brate = self.vdir / kept, csv_rate(self.vdir / kept)
        elif csvp:
            base, brate = earlier_drive(self.vdir, csvp, self.ctx.get("pass_drives") or [])
            if base:
                self.ctx["rate_baseline"] = self.rel(base)
        if not rate or not rate.get("rate"):
            self.grade("86.rate", FAIL, "couldn't read this drive's row rate", [], files)
        elif short:
            self.grade("86.rate", LOOK, short,
                       [f"this drive: {rate['rate']:.3f} rows/s over {rate['seconds']:.0f} s"], files)
        elif not base:
            self.grade("86.rate", SKIP, "no baseline: no earlier drive log of 10+ minutes",
                       [f"this drive: {rate['rate']:.3f} rows/s over {rate['seconds']:.0f} s"], files)
        else:
            d = rate["rate"] / brate["rate"] - 1
            ev = [f"this drive: {rate['rate']:.3f} rows/s ({rate['rows']} rows, {rate['seconds']:.0f} s)",
                  f"{base.name}: {brate['rate']:.3f} rows/s ({brate['rows']} rows, {brate['seconds']:.0f} s)"]
            self.grade("86.rate", PASS if abs(d) <= RATE_TOL else FAIL, f"{d:+.1%} vs {base.name}", ev,
                       files + [base])
        new = [(p, r) for p, r in caps if (p, r) not in hits]
        if off and not new:
            self.grade("86.captures", LOOK, off_why, off_ev, files)
        elif not new:
            self.grade("86.captures", SKIP, "no new engine code set on this drive while the code watch was on: "
                       "nothing captured")
        else:
            bad, ev = [], []
            for p, r in new:
                r = r or {}
                w = r.get("window") or {}
                miss = [k for k, ok in (("window", "before_s" in w and "after_s" in w), ("rows", bool(r.get("rows"))),
                                        ("code", bool(r.get("new_codes")) or bool(r.get("codes_note"))),
                                        ("ECU", bool(r.get("new_codes_ecu")) or bool(r.get("codes_note"))),
                                        ("notes", "note" in r)) if not ok]
                ev.append(f"{p.name}: {r.get('reason')}; codes {r.get('new_codes')} ECU {r.get('new_codes_ecu')}; "
                          f"window -{w.get('before_s')}/+{w.get('after_s')} s, {len(r.get('rows') or [])} rows, "
                          f"{r.get('status')}; note: {r.get('note') or r.get('codes_note') or '-'}")
                if miss:
                    bad.append(f"{p.name} lacks {', '.join(miss)}")
            self.grade("86.captures", FAIL if bad else LOOK, "; ".join(bad) if bad else
                       f"{len(new)} new capture(s): read each one" + (f"; {off_why}" if off else ""),
                       ev + off_ev, files + [p for p, _ in new])
        self.ctx["drive_ungraded"] = False
        return {"csv": self.rel(csvp) if csvp else None, "captures": [p.name for p, _ in caps]}

    def latest_stored(self):
        """Stored codes from the newest scan taken in this pass (B's scan after, or the VIN check scan right
        before the drive). None from this pass: scan None, so 86.no_old is "needs a look", never a pass."""
        import scan_data as sd
        for rel in reversed(self.ctx.get("pass_scans") or []):
            try:
                rec = sd.load_scan(self.vdir / rel)
            except (OSError, ValueError):
                continue
            if rec and rec.get("codes") is not None:
                return {"codes": sorted(set((rec.get("codes") or {}).get("stored") or [])), "scan": rel,
                        "undecoded": "stored" in sd.unreadable(rec)}
        return {"codes": [], "scan": None}

    # ------------------------------------------------------------------ phase D
    def phase_pi(self):
        print("\n== D. Pi and uploads (no adapter) ==")
        if self.wants(84):
            self.step("D.cloud", self.d_cloud)
        if self.wants(85):
            self.step("D.auto_drive", self.d_auto)
        return "done", ""

    def d_cloud(self):
        rc1, out1, log1 = self.tool("cloud_status", ["cloud", "status"])
        rc2, out2, log2 = self.tool("cloud_plan", ["cloud", "plan"])
        plan = []
        for line in out2.splitlines():
            try:
                x = json.loads(line)
            except ValueError:
                continue
            if isinstance(x, dict):
                plan.append(x)
        st = load_json(self.vdir / ".cloud.json") or {}
        done = st.get("files") or {}
        dec2 = sorted(p for p in (list((self.vdir / "scans").glob(f"scan_{DEC2}_*"))
                                  + [q for q in (self.vdir / "logs").glob(f"{DEC2}*drive*.csv")
                                     if not q.name.endswith("_annotated.csv")]) if p.is_file())
        files = [log1, log2]
        if rc1 != 0 or rc2 != 0:
            self.grade("84.dec2", FAIL, f"couldn't read: cloud status exit {rc1}, cloud plan exit {rc2}",
                       _tail(out1) + _tail(out2), files)
            self.grade("84.upload", FAIL, "couldn't check the upload state", [], files)
            return {}
        if not plan:
            self.grade("84.dec2", FAIL, "couldn't read: cloud plan printed no plan lines", _tail(out2), files)
            self.grade("84.upload", FAIL, "couldn't read the upload state", [], files)
            return {}
        import cloud
        planned = {x.get("rel"): x.get("action") for x in plan if x.get("action") in ("create", "update")}
        skipped = set()   # cloud plan never uploads these (over its size limit): not uploaded, whatever .cloud.json says
        for x in plan:
            if x.get("action") == "skip":
                r = x.get("rel")
                skipped.update(r if isinstance(r, list) else [r] if r else [])
        state, rows = {}, []
        for p in dec2:
            rel = self.rel(p)
            entry = done.get(rel) or {}
            try:
                now = cloud.sha256(p)
            except OSError:
                now = None
            if rel in skipped:
                state[rel] = f"over {cloud.MAX_MB} MB: copy by hand"
            elif rel in planned:
                state[rel] = f"pending ({planned[rel]})"
            elif not entry:
                state[rel] = "not uploaded"
            elif not now or entry.get("sha256") != now:
                state[rel] = "changed since upload" if now else "couldn't hash it"
            else:
                state[rel] = "uploaded, unchanged"
            rows.append(f"{rel}: {state[rel]}; .cloud.json: "
                        + (f"entry {str(entry.get('sha256') or '?')[:12]}, now {str(now or '?')[:12]}" if entry
                           else "no entry"))
        kinds = {"scan": [p for p in dec2 if p.parent.name == "scans"],
                 "drive log": [p for p in dec2 if p.parent.name == "logs"]}
        missing = [k for k, v in kinds.items() if not v]
        status_line = next((l for l in out1.splitlines() if l.startswith("Files:")), "")
        if not dec2:
            self.grade("84.dec2", SKIP, f"no {DEC2} scan or drive log on this machine (they're on the Pi): on the Pi "
                       f"(Linux) run `./diag {self.vdir.name} car_checks run --phase pi`", [status_line], files)
            self.grade("84.upload", SKIP, f"no {DEC2} files here")
            return {"dec2": []}
        miss_text = "; ".join(f"no {DEC2} {k} here: check on the Pi" for k in missing)
        self.grade("84.dec2", LOOK, "write the cause in PR #88 (session ended before upload, plan ran while the "
                   "log was still growing, or something else)" + (f"; {miss_text}" if missing else ""),
                   [status_line] + rows, files + dec2)
        left = [f"{r} ({v})" for r, v in state.items() if v != "uploaded, unchanged"]
        if left:
            self.grade("84.upload", LOOK, "Claude does this: `cloud plan`, upload each line with the Google Drive "
                       "connector, then `cloud mark <rel> <id> --sha256 <hex>`; not done: " + ", ".join(left)
                       + (f"; {miss_text}" if missing else ""), rows, files)
        elif missing:
            self.grade("84.upload", LOOK, f"the {DEC2} files here are uploaded, but {miss_text}", rows, files)
        else:
            self.grade("84.upload", PASS, f"every {DEC2} file is marked uploaded and unchanged", rows, files)
        return {"dec2": [self.rel(p) for p in dec2]}

    def d_auto(self):
        if not (ROOT / "tools" / "auto_drive.py").exists():
            self.grade("85.pi", SKIP, "tools/auto_drive.py isn't here (this checkout is older than main): "
                       "update it, then check again")
            return {}
        print(PI_85.replace("<vehicle>", self.vdir.name))
        self.grade("85.pi", LOOK, "run the auto_drive steps on the Pi (printed above, from docs/raspberry-pi.md; "
                   "this tool installs no service)",
                   PI_85.replace("<vehicle>", self.vdir.name).splitlines())
        return {}

    # ------------------------------------------------------------------ run
    def drive_busy(self, ctx=None):
        """A drive that isn't this pass's is logging: one process owns the port."""
        st = load_json(self.vdir / "logs" / ".drive.json")
        if not st or st.get("stopped") or not st.get("log_pid"):
            return False
        t0 = (self.ctx if ctx is None else ctx).get("drive_t0")
        if t0 and str(st.get("started") or "") >= t0:
            return False
        return bool(self.drive_live(st))

    def run(self, phase=None, resume=False, parked=False, redo=None, new=False):
        old = self.load()
        self.parked = parked
        if redo:
            if (ITEM[redo][2] if redo in ITEM else redo) in ("keyon", "warm", "drive"):
                self.check_watcher()   # before anything of the pass is cleared
            phase, old = self.open_redo(redo, old), old
            resume = True
        if parked and not drive_pending(old):
            old = self.adopt_archived_drive(old) or old
        pending = drive_pending(old)
        if new and pending:
            raise Stop(f"this pass's drive isn't graded yet: grade the drive first: {self.diag()} {self.vdir.name} "
                       "car_checks parked (then --new starts a new pass)")
        cont = bool(old) and (resume or parked or pending)
        if old and not cont and not new and old.get("date") == self.today:
            cont = resume = self.same_day_pass(old, phase)   # never a second pass (and report) by accident
        # an explicit --resume, and any new pass that replaces saved state (--new, a terminal "y", yesterday's open
        # pass), read the engine first; only a plain run with no saved pass (or after a finished earlier day's) doesn't
        self.read_first = bool(cont or resume or new or (old and (old.get("date") == self.today
                                                                   or self.open_phases(old))))
        if resume and not cont:
            print("--resume: no saved car checks pass here (logs/.car_checks.json), so a new one starts.")
        phases = ["drive", "pi"] if parked else [phase] if phase else list(PHASES)
        todo = [p for p in phases if not (cont and old["phases"].get(p, {}).get("status") == "done")]
        if any(p in ("keyon", "warm") for p in todo) or ("drive" in todo and not pending):
            self.check_watcher()   # before anything is archived or touches the adapter (grading a drive doesn't)
        # before anything is archived: someone else's drive owns the port
        if self.drive_busy((old or {}).get("context") or {} if cont else {}) and any(p != "pi" for p in phases):
            raise Stop(f"A drive is logging (logs/.drive.json): one process owns the port. `{self.diag()} "
                       f"{self.vdir.name} drive stop` first.")
        if cont:
            self.state = old
            self.only = set(old["only"]) if old.get("only") and self.only is None else self.only
            print(f"Resuming the pass started {old['started']}."
                  + ("" if resume or parked else " Its drive isn't graded yet, so this run continues it (after "
                     f"parking: {self.diag()} {self.vdir.name} car_checks parked)."))
        elif parked:
            raise Stop(f"no car checks pass here: nothing to stop. `{self.diag()} {self.vdir.name} drive stop` "
                       "stops any drive.")
        else:
            if old:   # never overwritten: a finished pass is kept too
                keep = self.archive(old)
                print(f"The last pass ({old['started']}) " + ("wasn't finished" if self.open_phases(old) else
                      "was finished") + f"; kept as {self.rel(keep)}. Starting a new one (use --resume to continue "
                      "a pass).")
            self.state = self.new_state()
            self.save()
        self.prev = {k: v.get("status") for k, v in self.state["phases"].items()}
        fns = {"keyon": self.phase_keyon, "warm": self.phase_warm, "drive": self.phase_drive, "pi": self.phase_pi}
        need = PHASE_ISSUES
        current = None
        try:
            for ph in phases:
                if self.state["phases"].get(ph, {}).get("status") == "done":
                    continue   # --resume re-runs skipped, stopped and unfinished phases of the same pass
                if not self.wants(*need[ph]):
                    continue
                if ph in ("keyon", "warm") and self.ctx.get("drive_running") and self.own_drive():
                    print(f"{PHASE_TITLE[ph]}: not now, this pass's drive is logging (it owns the port). After "
                          f"parking: {self.diag()} {self.vdir.name} car_checks parked, then --resume.")
                    continue
                current = ph
                self.state["phases"][ph] = {"status": "running"}
                self.save()
                status, why = fns[ph]()
                self.state["phases"][ph] = {"status": status, "reason": why}
                self.save()
                self.write_report()
                if status == "driving":
                    print(f"\nDriving: {why}", flush=True)
                    self.print_later()
                    return 0
            current = None
        except KeyboardInterrupt:
            print("\nStopping (Ctrl-C)...", flush=True)
            if self.ctx.get("drive_running"):
                try:
                    if self.own_json():   # drive stop signals only processes it confirms, finishes captures
                        self.stop_drive()
                    else:   # e.g. Ctrl-C inside the after-parking `drive stop`: .drive.json already says stopped
                        self.drive_not_running()
                except KeyboardInterrupt:
                    print(f"drive stop was interrupted: run `{self.diag()} {self.vdir.name} drive stop` yourself.")
                    if not self.own_json():
                        self.drive_not_running()
            self.halt(current, "stopped (Ctrl-C)")
            return 130
        except Stop as ex:
            self.halt(current, str(ex))
            print(f"\nSTOPPED: {ex}", flush=True)
            return 2
        md = self.write_report()
        print(f"\nReport: {self.rel(md)}")
        self.print_summary()
        self.print_later()
        return 0

    def print_later(self):
        """A phase a resume left for later (engine running at phase A), with the command to finish it."""
        for ph in PHASES:
            st = self.state["phases"].get(ph) or {}
            if st.get("status") == "skipped" and LATER in (st.get("reason") or ""):
                print(f"Left for later: {PHASE_TITLE[ph]}: {st['reason']}", flush=True)

    def open_phases(self, st):
        """Phases of a saved pass's scope that aren't done (not run, stopped, skipped, driving)."""
        only = set(st["only"]) if st.get("only") else None
        return [ph for ph in PHASES if (only is None or only & set(PHASE_ISSUES[ph]))
                and (st.get("phases") or {}).get(ph, {}).get("status") != "done"]

    def same_day_pass(self, old, phase):
        """`run` without --resume while a pass from today exists (#100): one pass, one report. An open pass is
        continued only when the owner says so on a terminal; else this stops with the --resume command. A finished
        pass: a re-do is --redo; a second pass only with --new (or a yes on a terminal). -> True = continue it."""
        left = self.open_phases(old)
        base = f"{self.diag()} {self.vdir.name} car_checks run"
        ph = f" --phase {phase}" if phase else ""
        pass_only = set(old["only"]) if old.get("only") else None
        outside = bool(pass_only and self.only and not self.only <= pass_only)   # --redo would refuse these
        if left and phase in PHASES and phase not in left and not outside:
            # --resume --phase X on a done phase does nothing: say how to re-do it
            raise Stop(f"Today's car checks pass (started {old['started']}) already did {PHASE_TITLE[phase]}. To "
                       f"re-do it: {base} --resume --redo {phase}; for a second pass with its own report: "
                       f"{base} --new{ph}")
        if outside:
            raise Stop(f"Today's car checks pass (started {old['started']}) covers issue(s) "
                       f"{', '.join('#' + str(i) for i in sorted(pass_only))}, not "
                       f"{', '.join('#' + str(i) for i in sorted(self.only - pass_only))}. For those, a second pass "
                       f"with its own report: {base} --new{ph}" + (f" --only {','.join(map(str, sorted(self.only)))}"))
        if left:
            what = (f"Today's car checks pass (started {old['started']}, report {old.get('report') or 'not yet'}) "
                    f"is still open: {', '.join(PHASE_TITLE[p] for p in left)} not done.")
            if self.interactive and not self.prompt(what + " Continue it (same report)? [Y/n] ").startswith("n"):
                print(f"Continuing it (next time: {base} --resume{ph}).")
                return True
            raise Stop(f"{what} Continue it with: {base} --resume{ph} (a new pass would split today's results "
                       f"across two reports; to start over anyway: {base} --new{ph})")
        what = f"Today's car checks pass (started {old['started']}) is finished ({old.get('report')})."
        if self.interactive and self.prompt(what + " Start a second pass with its own report? [y/N] ").startswith("y"):
            return False
        raise Stop(f"{what} To re-do part of it: {base} --resume --redo {phase or '<phase>'}; for a second pass "
                   f"with its own report: {base} --new{ph}")

    def open_redo(self, redo, old):
        """`--redo <phase|item>`: re-open that phase of the saved pass for the run's issues (--only, else the
        item's issue, else every issue of the phase in the pass). Its steps for those issues and their items are
        cleared, so they run and are graded again; everything else stays. Returns the phase to run."""
        if redo in ITEM:
            ph, issues = ITEM[redo][2], {ITEM[redo][1]} if ITEM[redo][1] else None
        elif redo in PHASES:
            ph, issues = redo, None
        else:
            raise Stop(f"--redo takes a phase ({', '.join(PHASES)}) or an item id (e.g. 82.columns), not {redo!r}")
        if not old:
            raise Stop(f"no saved car checks pass to redo: start one with {self.diag()} {self.vdir.name} car_checks run")
        phase_issues = {i[1] for i in ITEMS if i[2] == ph and i[1]}
        if self.only:
            issues = self.only
        pass_only = set(old["only"]) if old.get("only") else None
        if issues is None:
            issues = phase_issues & pass_only if pass_only else phase_issues
        if not issues & phase_issues:
            raise Stop(f"--redo {redo}: phase {ph} has no checks for issue(s) {sorted(issues)} "
                       f"(it checks {sorted(phase_issues)})")
        issues &= phase_issues
        if pass_only and not issues <= pass_only:
            raise Stop(f"--redo: issue(s) {sorted(issues - pass_only)} aren't in this pass (it covers "
                       f"{sorted(pass_only)}); start a new pass for them")
        ctx = old.setdefault("context", {})
        if ph != "pi" and drive_pending(old):   # checked before anything is cleared
            raise Stop(f"this pass's drive isn't graded yet: grade it first with {self.diag()} {self.vdir.name} "
                       "car_checks parked (never two drives at once; a scan now would replace its start codes)")
        if ph == "drive":
            why = self.stray_logger(ctx)
            if why:
                raise Stop(why)
            for k in ("drive_running", "drive_ungraded"):
                ctx[k] = False
            for k in ("drive_t0", "drive_log", "drive_stop", "drive_start_log", "stored_at_start"):
                ctx.pop(k, None)
        for name in [n for n in old.get("steps", {}) if STEP_ISSUES.get(n, (None, ()))[0] == ph
                     and set(STEP_ISSUES[n][1]) & issues]:
            del old["steps"][name]
        for iid in [i[0] for i in ITEMS if i[2] == ph and i[1] in issues]:
            old.get("items", {}).pop(iid, None)
        old.setdefault("phases", {}).pop(ph, None)
        self.only = issues   # this run's steps; the report keeps the pass's whole scope (state["only"])
        self.redoing = True
        self.state = old
        self.save()
        print(f"Redo: phase {PHASE_TITLE[ph]} for issue(s) {', '.join('#' + str(i) for i in sorted(issues))}; "
              "the rest of the pass stays as it was.")
        return ph

    def adopt_archived_drive(self, current):
        """`parked` with no ungraded drive in the current pass: the archived pass whose drive is .drive.json's
        (its drive_t0 at or before that drive's start) becomes the current pass again. Returns it or None."""
        dj = load_json(self.vdir / "logs" / ".drive.json") or {}
        started = str(dj.get("started") or "")
        best = None
        for p in self.state_path.parent.glob(".car_checks_*.json"):
            s = load_json(p)
            t0 = ((s or {}).get("context") or {}).get("drive_t0")
            if s and s.get("schema") == SCHEMA and drive_pending(s) and t0 and started >= t0:
                if best is None or t0 > best[1]:
                    best = (p, t0, s)
        if not best:
            return None
        if current:
            self.archive(current)
        os.replace(best[0], self.state_path)
        print(f"Found this drive's pass ({best[2]['started']}) in {best[0].name}: continuing it.")
        return best[2]

    def archive(self, old):
        stamp = old["started"].replace(" ", "_").replace(":", "")
        keep, n = self.state_path.with_name(f".car_checks_{stamp}.json"), 2
        while keep.exists():
            keep, n = self.state_path.with_name(f".car_checks_{stamp}_{n}.json"), n + 1
        os.replace(self.state_path, keep)
        return keep

    def halt(self, phase, why):
        for name, st in self.state["steps"].items():
            if st.get("status") == "running":
                st["status"] = "interrupted"
        if phase:
            self.state["phases"][phase] = {"status": "stopped", "reason": why}
        self.save()
        md = self.write_report()
        print(f"State saved. Report so far: {self.rel(md)}. Continue with: {self.diag()} {self.vdir.name} car_checks run "
              "--resume", flush=True)

    # ------------------------------------------------------------------ report
    def scope_items(self):
        """Items of the pass's saved scope (state["only"], None = everything): the report and summary always
        cover the whole pass, even when this run (`--resume --only N`) re-does just one issue."""
        st = getattr(self, "state", None) or {}
        only = set(st["only"]) if st.get("only") else None if "only" in st else self.only
        return [i for i in ITEMS if only is None or i[1] in only or i[1] == 0]

    def print_summary(self):
        counts = {g: 0 for g in GRADES}
        for r in self.state["items"].values():
            counts[r["grade"]] += 1
        left = [i[0] for i in self.scope_items() if i[0] not in self.state["items"]]
        print(", ".join(f"{n} {g}" for g, n in counts.items()) + (f"; not run yet: {', '.join(left)}" if left else ""))

    def write_report(self):
        rep = self.vdir / "reports"
        rep.mkdir(parents=True, exist_ok=True)
        if not self.state.get("report"):
            p = rep / f"{self.state['date']}_car-checks.md"
            n = 2
            while p.exists():
                p = rep / f"{self.state['date']}_car-checks_{n}.md"
                n += 1
            self.state["report"] = self.rel(p)
            self.save()
        md = self.vdir / self.state["report"]
        items = self.state["items"]
        lines = [f"# Car checks {self.state['date']} ({self.state['vehicle']})",
                 f"Pass started {self.state['started']}. Tool outputs: logs/car_checks/{self.state['date']}/. "
                 "Grades come from the tools' own output; \"needs a look\" shows the data for a person to judge.", ""]
        lines.append("| Phase | Status |")
        lines.append("|---|---|")
        for ph in PHASES:
            st = self.state["phases"].get(ph) or {}
            lines.append(f"| {PHASE_TITLE[ph]} | {st.get('status', 'not run')}"
                         + (f": {st['reason']}" if st.get("reason") else "") + " |")
        lines.append("")
        out = {"schema": SCHEMA, "vehicle": self.state["vehicle"], "date": self.state["date"],
               "started": self.state["started"], "phases": self.state["phases"], "issues": {}}
        for issue, (title, pr) in ISSUES.items():
            its = [i for i in self.scope_items() if i[1] == issue]
            if not its:
                continue
            lines.append(f"## {'#' + str(issue) + ' ' if issue else ''}{title}" + (f" (PR #{pr})" if pr else ""))
            block = out["issues"].setdefault(str(issue), {"title": title, "pr": pr, "items": {}})
            for iid, _i, ph, what in its:
                r = items.get(iid)
                block["items"][iid] = dict(r or {"grade": "not run"}, check=what, phase=ph)
                if not r:
                    lines.append(f"- **not run yet** `{iid}`: {what}")
                    continue
                lines.append(f"- **{r['grade']}** `{iid}`: {what}. {r['reason']}")
                for e in r["evidence"][:12]:
                    lines.append(f"  > {e}")
                if r["files"]:
                    lines.append("  Files: " + ", ".join(f"`{f}`" for f in r["files"]))
            lines.append("")
        f = md.with_suffix(".md.tmp")
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(f, md)
        js = md.with_suffix(".json")
        t = js.with_suffix(".json.tmp")
        t.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(t, js)
        return md


def stopped_by(rec):
    """'' when a tool's JSON says it ran to the end, else why it stopped (its error, or Ctrl-C): no pass then."""
    rec = rec or {}
    return ("Ctrl-C" if rec.get("interrupted") else "") or (f"error: {rec['error']}" if rec.get("error") else "")


def _parked_mid(clk):
    """'; N min parked mid-drive left out' / '; N min logging gap left out' for breaks over 3 min (#99), else ''."""
    s, g = (clk or {}).get("stops_parked_s") or 0, (clk or {}).get("gaps_s") or 0
    return (f"; {s / 60:.1f} min parked mid-drive left out" if s else "") \
        + (f"; {g / 60:.1f} min logging gap left out" if g else "")


def _when(text):
    try:
        return dt.datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def stop_left_running(out):
    """What `drive stop` said about the logger when it didn't stop it ('' when it did). drive.stop_one exits 0
    and marks the drive stopped even when it left the log process alone or couldn't stop it."""
    line = next((l for l in (out or "").splitlines() if l.startswith("Drive ") and " stopped:" in l), None)
    if line is None:
        return "no \"Drive … stopped:\" line from drive stop"
    m = re.search(r"\blog ((?:[^,(]|\([^)]*\))*)", line)
    res = m.group(1).strip() if m else ""
    return "" if res == "stopped" else (res or "no log result in the \"Drive … stopped:\" line")


def logger_not_clean(left):
    """(reason for 86.drive, also cuts the code watch) for drive stop's logger result other than `stopped`."""
    if left == "already stopped":
        return "the logger exited on its own before the stop", True
    if left == "forced":
        return "the logger had to be forced to stop; its last code checks may not have finished", True
    return f"drive stop left the logger running ({left})", False


def drive_pending(state):
    """A pass whose drive was started (or may have been) and isn't graded yet."""
    c = (state or {}).get("context") or {}
    return bool(c.get("drive_running") or c.get("drive_ungraded"))


def scan_ok(rec, out):
    """(ok, evidence) for "the plain scan works": saved, engine computer answered, every section read."""
    import scan_data as sd
    if rec is None:
        return False, ["couldn't read: the scan saved no file"] + _tail(out)
    nr = sd.not_read(rec)
    und = sd.unreadable(rec)
    if nr:
        return False, [f"sections not read: {', '.join(sorted(nr))}"]
    if und:
        return False, [sd.unreadable_text(und)]
    return True, [f"{rec.get('file')}: stored {(rec.get('codes') or {}).get('stored')}, MIL "
                  f"{'on' if rec.get('mil') else 'off' if rec.get('mil') is False else '?'}, battery "
                  f"{rec.get('battery_v')} V"]


def port_problem(out):
    """obd_tool's own line about a port it couldn't open (busy, held by another program, permission), or ''."""
    for l in (out or "").splitlines():
        if re.search(r"can't open|stayed busy|hold the port|holds it|permission denied|[Pp]ort.*busy", l):
            return l.strip().rstrip(".")
    return ""


def _tail(out, n=4):
    return [l for l in (out or "").splitlines() if l.strip()][-n:]


# ---------------------------------------------------------------------------------------------- commands
def cmd_list(vdir):
    print("Car checks, in order (one pass, roughly 35-45 minutes at the car plus warm-up):")
    print("Bring: " + "; ".join(BRING))
    for ph in PHASES:
        print(f"\n{PHASE_TITLE[ph]} ({PHASE_TIME[ph]})")
        for iid, issue, p, what in ITEMS:
            if p == ph:
                print(f"  {iid:14s} {('#' + str(issue)) if issue else '':4s} {what}")


def cmd_status(vdir):
    s = Session(vdir)
    st = s.load()
    if not st:
        print(f"No car checks pass here yet: {diag_cmd()} {Path(vdir).name} car_checks run")
        return
    s.state = st
    s.only = set(st["only"]) if st.get("only") else None
    print(f"Pass started {st['started']} (report {st.get('report') or 'not written yet'})")
    for ph in PHASES:
        p = st["phases"].get(ph) or {}
        print(f"  {PHASE_TITLE[ph]:32s} {p.get('status', 'not run')}" + (f": {p['reason']}" if p.get("reason") else ""))
    for iid, _i, _p, what in s.scope_items():
        r = st["items"].get(iid)
        print(f"  [{r['grade'] if r else 'left'}] {iid}: " + (r["reason"] if r else what))
    s.print_summary()


def cmd_report(vdir):
    s = Session(vdir)
    st = s.load()
    if not st:
        sys.exit("No saved results (logs/.car_checks.json): run `car_checks run` first.")
    s.state = st
    s.only = set(st["only"]) if st.get("only") else None
    print(f"Saved {s.rel(s.write_report())}")


def main(argv=None, vehicle_dir=None, **kw):
    ap = argparse.ArgumentParser(prog="car_checks", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    r = sub.add_parser("run")
    r.add_argument("--phase", choices=PHASES)
    r.add_argument("--only", help="issue numbers, e.g. 80,81")
    r.add_argument("--resume", action="store_true")
    r.add_argument("--force-drive", action="store_true",
                   help="start the drive although a PID saved from the last drive is alive and its program can't "
                        "be told (check the PID first); never skips the other checks")
    r.add_argument("--redo", metavar="PHASE|ITEM", help="re-open a finished phase (or one item's steps) of the "
                   "saved pass and re-grade just those items, e.g. --redo warm --only 82 (implies --resume)")
    r.add_argument("--no-prompt", action="store_true", help="never ask (also when there's no terminal)")
    r.add_argument("--new", action="store_true", help="start a new pass although one from today exists (its "
                   "own report); without it, run continues today's open pass only with --resume")
    pk = sub.add_parser("parked", help="after the drive: stop the drive log, grade it, then the rest of the pass")
    pk.add_argument("--no-prompt", action="store_true")
    sub.add_parser("status")
    sub.add_parser("report")
    a = ap.parse_args(argv)
    vdir = Path(vehicle_dir or Path.cwd())
    if a.cmd == "list":
        return cmd_list(vdir)
    if a.cmd == "status":
        return cmd_status(vdir)
    if a.cmd == "report":
        return cmd_report(vdir)
    if a.no_prompt:
        kw["interactive"] = False
    only = None
    if getattr(a, "only", None):
        try:
            only = {int(x) for x in a.only.replace(" ", "").split(",") if x}
        except ValueError:
            sys.exit("--only takes issue numbers, e.g. --only 80,81")
        bad = only - (set(ISSUES) - {0})
        if bad:
            sys.exit(f"--only: no checks for issue(s) {sorted(bad)}; known: {sorted(set(ISSUES) - {0})}")
    if not (vdir / "profile.md").is_file():
        sys.exit("car_checks runs on an owned car's folder (profile.md with the VIN): "
                 f"{diag_cmd()} <vehicle> car_checks run")
    if getattr(a, "force_drive", False):
        kw["force_drive"] = True
    s = Session(vdir, only=only, **kw)
    try:
        if a.cmd == "parked":
            return s.run(parked=True)
        if a.redo and a.phase:
            sys.exit("--redo names the phase itself: drop --phase")
        if a.new and (a.resume or a.redo):
            sys.exit("--new starts a new pass: drop --resume / --redo")
        return s.run(phase=a.phase, resume=a.resume, redo=a.redo, new=a.new)
    except Stop as ex:   # before any phase started (e.g. a drive already logging)
        print(f"STOPPED: {ex}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
