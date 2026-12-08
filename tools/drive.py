#!/usr/bin/env python3
"""One command to start and stop a logged drive: OBD logger + spoken alerts + (optional) voice notes.

  ./diag <vehicle> drive start [--mic [DEVICE]] [--hours 4] [--no-watch] [--evap] [--enhanced]
                               [--trigger REASON --trigger-at "YYYY-MM-DD HH:MM:SS" --trigger-note TEXT]
  ./diag <vehicle> drive status
  ./diag <vehicle> drive stop [--no-notes] [--apply] [--model base.en|small.en]
  ./diag <vehicle> drive mics                      # list microphones for --mic

start  Checks the adapter is plugged in, then starts (in the background, so they keep running if
       your SSH/phone session drops):
         • obd_log  → logs/<date>_test_drive_<HHMM>.csv (speed + throttle every row; _2, _3 ... on a
           same-minute restart, so no earlier drive is ever overwritten)
         • drive_watch --speak → logs/<date>_test_drive_<HHMM>_watch.txt, and says alerts out loud
           ("Coolant 110 degrees. Pull over safely.") plus "Logging" once data is flowing
         • with --mic: records the cabin mic → logs/<date>_test_drive_<HHMM>_memo.mka
           (Matroska audio: still readable if power is cut mid-drive). Narrate as you drive.
       --enhanced: the logger also reads the make profile's enhanced values (Ford PCM: per-cylinder misfire,
       transmission and head temp, ...) as extra columns on its slow rows (`obd_log --enhanced`; only those
       `module probe` found supported on this car). Off by default.
       --drive-cue MIN: the watcher says once "MIN minutes driven. Park when safe." (car_checks: 15).
       --no-ready-cue: the watcher doesn't say "Drive when ready" (car_checks gives its own prompts).
       Returns right away; nobody needs to touch the computer until you park.
       Why and when it started goes in logs/<date>_test_drive_<HHMM>_start.json and `drive status`:
       --trigger key_on / engine_running / booted_running / car_on come from auto_drive (the Pi's key-on watcher);
       without --trigger the drive is marked "manual". Logging can start before the drive (at key on, or
       parked at idle) and run on after parking: drive time runs from the first sustained movement (speed above
       0 for 20 s) to the last (traffic stops count; stops over 3 min and parked idle don't), and `status` / `stop` report it with moving time
       and logging time apart, and add those to <stem>_start.json.
stop   Stops all three cleanly (the logger saves its file), says "Drive stopped", prints a short summary
       (alerts, and any captures: logs/<drive>_capture_*.json, saved when a new engine code appeared),
       then, if there's a recording, transcribes it and lines it up with the log (tools/drive_notes.py;
       --apply also saves your remarks into scorecard.json; they set no check until Claude reads them with
       `drive_notes pending` / `decide`). Same clock for log and memo, so no --start time is needed.
       Ends by starting a background push of devlog/ and the cars to the private car-diag-devlog repo
       (`cloud sync`; queued if there's no network) and says so in one line; the files are counted and pushed
       in the background (`cloud status` shows the result).
status What's running, drive (moving) time since the car first moved (logging time apart), the latest log row.

Mic DEVICE (or env CAR_DIAG_MIC): macOS an AVFoundation audio index (default 0), Linux an ALSA device
(default "default"; a USB mic on a Pi is usually plughw:<card>,0, see `drive mics`), Windows a DirectShow
name from `drive mics` (required). Needs ffmpeg. macOS asks for microphone permission the first time.
Read-only with respect to the car: only obd_log talks to the adapter, and it only reads.
"""
import argparse
import csv
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import platform_util as pu  # noqa: E402
import capture  # noqa: E402
import cloud  # noqa: E402
import drive_clock  # noqa: E402

STATE = Path("logs") / ".drive.json"   # cwd is the vehicle dir (diag runs us there)
IS_WIN = os.name == "nt"


# ---------------------------------------------------------------------------- process helpers
# What each background process's command line contains, so a PID left in .drive.json from before a reboot
# (or a crash) that now belongs to some other program is never signalled. Windows checks creation times instead.
EXPECT = {"log": ("obd_log",), "watch": ("drive_watch",), "mic": ("ffmpeg",)}
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def spawn(argv, out_path, stdin=False):
    """Start a background process that survives this one; stdout+stderr go to out_path."""
    with open(out_path, "ab") as out:  # the child keeps its own handle
        kw = dict(stdout=out, stderr=subprocess.STDOUT, cwd=os.getcwd(),
                  stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                  env=dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1"))
        if not IS_WIN:
            kw["start_new_session"] = True
            # a parent that ignores SIGINT (some background shells) would leave Python/ffmpeg ignoring it too
            kw["preexec_fn"] = lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)
            return subprocess.Popen(argv, **kw).pid
        # Windows: diag.py runs us inside a kill-on-close job object, which would kill these when `drive start`
        # returns. Break away from it (the job allows that); retry without if this job forbids it.
        base = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        try:
            return subprocess.Popen(argv, creationflags=base | CREATE_BREAKAWAY_FROM_JOB, **kw).pid
        except OSError:
            return subprocess.Popen(argv, creationflags=base, **kw).pid


def boot_id():
    """An id that changes every boot (Linux boot_id, macOS boot session UUID), or None if unknown.
    Unlike a boot time it doesn't move when a Pi with no RTC syncs its clock mid-drive.
    Windows: "win-boot:<epoch s>" from GetTickCount64 (compared with a tolerance, see same_boot)."""
    try:
        if pu.IS_LINUX:
            return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
        if pu.IS_MAC:
            r = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"], capture_output=True, text=True, timeout=5)
            return r.stdout.strip() or None
        if IS_WIN:
            ms = _win_tick_ms()
            return f"win-boot:{time.time() - ms / 1000:.0f}" if ms is not None else None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def same_boot(then, now):
    """False only when both ids are known and say the computer rebooted in between."""
    if not then or not now:
        return True
    if then.startswith("win-boot:") and now.startswith("win-boot:"):  # derived from the clock: allow drift
        try:
            return abs(float(then[9:]) - float(now[9:])) < 120
        except ValueError:
            return False
    return then == now


def _win_tick_ms():
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        k32.GetTickCount64.restype = ctypes.c_ulonglong
        return int(k32.GetTickCount64())
    except Exception:  # noqa: BLE001
        return None


def proc_ctime(pid):
    """Windows: the process's creation time (FILETIME, 100 ns ticks) via OpenProcess + GetProcessTimes; a
    reused PID has a different one. None if it can't be read (or not on Windows)."""
    if not IS_WIN or not pid:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            ft = [wintypes.FILETIME() for _ in range(4)]
            if not k32.GetProcessTimes(h, *(ctypes.byref(f) for f in ft)):
                return None
            return (ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return None


def proc_cmdline(pid):
    """The process's command line (Windows: its image name), "" if it doesn't exist, None if unknown."""
    try:
        if IS_WIN:
            r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                               capture_output=True, text=True, timeout=10)
            for row in csv.reader(r.stdout.splitlines()):
                if len(row) > 1 and row[1].strip() == str(pid):
                    return row[0]
            return ""
        r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def alive(pid):
    """Is a process with this PID running (and not a zombie we started)?"""
    if not pid:
        return False
    if IS_WIN:
        return bool(proc_cmdline(pid))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # another user's process: we start ours as this user, so it isn't one of ours
        return False
    try:  # a finished child we started is a zombie until reaped; treat it as gone
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        return True


def ours(st, key):
    """Is st[key_pid] still the process this drive started? Checks it's alive, that the computer hasn't
    rebooted since (boot id), and that it's the expected program: on Windows its creation time must match
    the one saved at start (the image name alone, python.exe, says nothing); elsewhere its command line.
    Unsure → not ours: never signal a stranger."""
    pid = st.get(key + "_pid")
    if not alive(pid):
        return False
    if not same_boot(st.get("boot_id"), boot_id()):
        return False
    if IS_WIN:
        then, now = st.get(key + "_ctime"), proc_ctime(pid)
        return bool(then and now and then == now)
    cmd = proc_cmdline(pid)
    if cmd is None:  # can't tell what it is: only trust it if the boot id proved this is the same boot
        return bool(st.get("boot_id") and boot_id())
    return EXPECT[key][0] in cmd.lower()


def stop_pid(pid, wait=12):
    """Ask nicely (SIGINT: logger saves, ffmpeg finalizes), then force. Returns how it ended.
    Call only for a PID `ours()` vouched for."""
    if not alive(pid):
        return "already stopped"
    if IS_WIN:  # no SIGINT across consoles; the CSV is flushed per row and .mka survives a hard stop
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        return "stopped"
    try:
        os.kill(pid, signal.SIGINT)
        for _ in range(wait * 4):
            time.sleep(0.25)
            if not alive(pid):
                return "stopped"
        os.kill(pid, signal.SIGTERM)
        time.sleep(1)
        if alive(pid):
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return "stopped"
    return "forced"


def stop_one(st, key, wait=12):
    """Stop st's <key> process if it's still ours; never raises (one stuck process mustn't block the rest)."""
    if not st.get(key + "_pid"):
        return None
    try:
        if not ours(st, key):
            if alive(st[key + "_pid"]):  # the PID runs, but we can't confirm it's ours: say so, don't claim "stopped"
                return (f"left alone (PID {st[key + '_pid']} can't be confirmed as this drive's; "
                        "if it is, stop it by hand)")
            return "already stopped"
        return stop_pid(st[key + "_pid"], wait=wait)
    except OSError as ex:
        return f"couldn't stop ({ex})"


def free_stem(now):
    """logs/<date>_test_drive_<HHMM>, plus _2, _3 ... if any file of that drive already exists (a restart in
    the same minute must never overwrite the earlier log, watch file or recording)."""
    base = Path("logs") / f"{now:%Y-%m-%d}_test_drive_{now:%H%M}"
    n = 1
    while True:
        stem = Path(str(base) + (f"_{n}" if n > 1 else ""))
        if not any(Path(str(stem) + ext).exists() for ext in (".csv", "_obd.out", "_watch.txt", "_memo.mka", "_mic.out", "_start.json")):
            return stem
        n += 1


def tail_text(p, chars=1200):
    try:
        lines = Path(p).read_text(encoding="utf-8", errors="replace").replace("\r", "\n").splitlines()
        return "\n".join(l for l in lines if l.strip())[-chars:]
    except OSError:
        return ""


def alerts_in(p):
    try:
        return [l for l in Path(p).read_text(encoding="utf-8", errors="replace").splitlines()
                if l.startswith(("ALERT ", "WATCH "))]
    except OSError:
        return []


# ---------------------------------------------------------------------------- checks
def clock_note():
    """Linux (e.g. a Pi with no RTC): warn if the clock never synced. Log and memo share the clock, so
    alignment is still right; only the dates/times in reports would be off."""
    if not pu.IS_LINUX or not shutil.which("timedatectl"):
        return None
    r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True, text=True)
    if r.stdout.strip() == "yes":
        return None
    return ("clock not synced to the internet yet (no hotspot at boot?): log times may be wrong. "
            "Voice notes still line up; turn the hotspot on to fix the times.")


def default_model():
    return "base.en" if platform.machine().lower() in ("aarch64", "arm64", "armv7l") and pu.IS_LINUX else "small.en"


# ---------------------------------------------------------------------------- mic
def mic_argv(device, out):
    ff = shutil.which("ffmpeg")
    if not ff:
        sys.exit("--mic needs ffmpeg (macOS: brew install ffmpeg; Linux: sudo apt install ffmpeg; "
                 "Windows: winget install Gyan.FFmpeg)")
    if pu.IS_MAC:
        src = ["-f", "avfoundation", "-i", f":{device or '0'}"]
    elif IS_WIN:
        if not device:
            sys.exit("Windows needs the mic name: run `drive mics`, then `drive start --mic \"<name>\"`.")
        src = ["-f", "dshow", "-i", f"audio={device}"]
    else:
        src = ["-f", "alsa", "-i", device or "default"]
    return [ff, "-hide_banner", "-loglevel", "error", "-nostdin", *src,
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "matroska", "-y", str(out)]


def list_mics():
    ff = shutil.which("ffmpeg")
    if pu.IS_LINUX and shutil.which("arecord"):
        print(subprocess.run(["arecord", "-l"], capture_output=True, text=True).stdout or "no capture devices")
        print("Use --mic plughw:<card>,<device>, e.g. --mic plughw:2,0 for 'card 2: ... device 0'.")
        return
    if not ff:
        sys.exit("needs ffmpeg to list microphones")
    if pu.IS_MAC:
        r = subprocess.run([ff, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                           capture_output=True, text=True)
        txt = r.stderr.split("audio devices:")[-1]
        for m in re.finditer(r"\[(\d+)\] (.+)", txt):
            print(f"  --mic {m.group(1)}   {m.group(2)}")
    elif IS_WIN:
        r = subprocess.run([ff, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                           capture_output=True, text=True)
        for m in re.finditer(r'"([^"]+)" \(audio\)', r.stderr):
            print(f'  --mic "{m.group(1)}"')
    else:
        print('  --mic default   (ALSA default capture device)')


# ---------------------------------------------------------------------------- commands
def load():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def start(a):
    st = load()
    if st and any(ours(st, k) for k in ("log", "watch", "mic")):
        sys.exit(f"A drive is already running (started {st['started']}). `drive status` or `drive stop`.")
    if not os.environ.get("OBD_PORT") and not pu.find_ports():
        sys.exit(pu.no_port_help())
    Path("logs").mkdir(exist_ok=True)
    now = datetime.now()
    name = f"test_drive_{now:%H%M}"  # "drive" in the test name: obd_log reads speed + throttle every row
    stem = free_stem(now)
    csv_path = Path(str(stem) + ".csv")
    st = {"started": now.strftime("%Y-%m-%d %H:%M:%S"), "start_hms": now.strftime("%H:%M:%S"),
          "log": str(csv_path), "out": str(stem) + "_obd.out", "vehicle_dir": os.getcwd(), "boot_id": boot_id()}
    reason = getattr(a, "trigger", None) or "manual"
    st["trigger"] = {"reason": reason, "at": getattr(a, "trigger_at", None) or st["started"],
                     "note": getattr(a, "trigger_note", None) or ("started by hand" if reason == "manual" else reason)}
    # the drive's own record of why/when it started (state.json is overwritten by the next drive)
    # two clocks (#99): logging starts now; the drive clock starts at the first sustained movement
    Path(str(stem) + "_start.json").write_text(json.dumps({**st["trigger"], "started": st["started"],
                                                           "logging_started": st["started"], "log": st["log"],
                                                           "drive_clock": DRIVE_CLOCK_RULE,
                                                           "first_moving_wall": None}, indent=2), encoding="utf-8")
    py = sys.executable
    # --out: the logger writes exactly the file the watcher, status and stop read (it never renames it)
    st["log_pid"] = spawn([py, str(ROOT / "diag.py"), os.getcwd(), "obd_log", name, str(int(a.hours * 3600)),
                           "--out", str(csv_path.resolve())]
                          + (["--enhanced"] if getattr(a, "enhanced", False) else []), st["out"])
    if not a.no_watch:
        st["watch"] = str(stem) + "_watch.txt"
        argv = [py, str(ROOT / "tools" / "drive_watch.py"), str(csv_path), "--speak", "--every", "300"]
        argv += ["--evap"] if a.evap else []
        argv += ["--drive-cue", str(a.drive_cue)] if getattr(a, "drive_cue", None) else []
        argv += ["--no-ready-cue"] if getattr(a, "no_ready_cue", False) else []
        st["watch_pid"] = spawn(argv, st["watch"])
    if a.mic is not None:
        dev = a.mic or os.environ.get("CAR_DIAG_MIC", "")
        st["memo"] = str(stem) + "_memo.mka"
        st["mic_pid"] = spawn(mic_argv(dev, st["memo"]), str(stem) + "_mic.out")
        st["start_hms"] = datetime.now().strftime("%H:%M:%S")  # recording starts ≈ now
    for k in ("log", "watch", "mic"):  # Windows: creation times, so stop never kills a reused PID
        ct = proc_ctime(st.get(k + "_pid"))
        if ct:
            st[k + "_ctime"] = ct
    STATE.write_text(json.dumps(st, indent=2), encoding="utf-8")

    # confirm things actually came up (adapter init takes ~10-15 s: the first request searches protocols)
    print(f"Starting drive {st['started']} …")
    ok_log = False
    for _ in range(40):
        time.sleep(1)
        if csv_path.exists() and csv_path.stat().st_size > 200:
            ok_log = True
            break
        if not alive(st["log_pid"]):
            break
    mic_ok = a.mic is None or alive(st.get("mic_pid"))
    if ok_log:
        print(f"  Logger running → {csv_path}")
    else:
        print(f"  ⚠ Logger isn't writing yet{' (it exited)' if not alive(st['log_pid']) else ''}. Its output:")
        print("    " + tail_text(st["out"]).replace("\n", "\n    "))
        pu.say_cue("Logger problem. Check the adapter.")
    if st.get("watch"):
        print(f"  Spoken alerts on → {st['watch']}")
    if a.mic is not None:
        if mic_ok:
            print(f"  Recording → {st['memo']}  (talk normally: \"idle\", \"hard accelerate\", \"clunk over that bump\")")
        else:
            print("  ⚠ Mic recording failed:", tail_text(str(stem) + "_mic.out"), "(see `drive mics`)")
            pu.say_cue("Microphone problem.")
    note = clock_note()
    if note:
        print("  ⚠ " + note)
    if not ok_log:  # don't leave a watcher saying "data stopped" or a mic recording nothing useful
        for k in ("watch", "mic", "log"):
            stop_one(st, k, wait=3)
            st.pop(k + "_pid", None)
            st.pop(k + "_ctime", None)
        st["stopped"] = "start failed"
        STATE.write_text(json.dumps(st, indent=2), encoding="utf-8")
        sys.exit("Nothing is running now. Fix the adapter/logger, then `drive start` again.")
    print("Stop after parking: drive stop")
    sys.exit(0 if mic_ok else 1)


def csv_stats(path):
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    if len(lines) < 2:
        return {"rows": 0}
    hdr = lines[0].split(",")
    first, last = lines[1].split(","), lines[-1].split(",")
    g = lambda row, k: row[hdr.index(k)] if k in hdr and hdr.index(k) < len(row) else ""
    return {"rows": len(lines) - 1, "from": g(first, "wall"), "to": g(last, "wall"), "last": dict(zip(hdr, last))}


DRIVE_CLOCK_RULE = ("drive time = first sustained movement (speed above 0 for 20 s) to the last, traffic stops "
                    "included, stops over 3 min left out; logging may start earlier and run on after parking")


def start_json(st):
    log = str(st.get("log") or "")
    return Path(log[:-4] + "_start.json") if log.endswith(".csv") else None


def clock_line(st):
    """Drive time from the first sustained movement (#99), logging time apart; once the car has moved, when it
    first moved goes into <stem>_start.json. Never raises: a summary line must not break status or stop."""
    try:
        p = start_json(st)
        rec = json.loads(p.read_text(encoding="utf-8")) if p and p.exists() else None
        c = drive_clock.clock(st["log"])
        if c and c["moved"] and rec is not None:
            new = {**rec, **drive_clock.record(c)}
            new.setdefault("drive_clock", DRIVE_CLOCK_RULE)
            if new != rec:   # only when a value changed: `status` is run often
                p.write_text(json.dumps(new, indent=2), encoding="utf-8")
        return drive_clock.describe(c) if c else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def trigger_line(st):
    t = st.get("trigger")
    return f"Why it started: {t['note']} ({t['reason']}, {t['at']})" if t else None


def status(_a):
    st = load()
    if not st:
        print("No drive started here.")
        return
    run = {k: ours(st, k) for k in ("log", "watch", "mic")}
    if st.get("stopped") and not any(run.values()):
        print(f"Last drive {st['started']}: stopped ({st['stopped']}). Nothing running.")
        return
    trig = trigger_line(st)
    if trig:
        print(trig)
    print(f"Drive started {st['started']}: logger {'running' if run['log'] else 'stopped'}"
          + (f", alerts {'on' if run['watch'] else 'off'}" if st.get("watch_pid") else "")
          + (f", mic {'recording' if run['mic'] else 'stopped'}" if st.get("mic_pid") else ""))
    s = csv_stats(st["log"])
    if s and s["rows"]:
        L = s["last"]
        mph = f"{float(L['speed_kph']) * 0.621371:.0f} mph" if L.get("speed_kph") not in (None, "") else "? mph"
        v = lambda k: L.get(k) or "?"
        print(f"  {s['rows']} rows {s['from']}–{s['to']}; latest: {mph}, rpm {v('rpm')}, "
              f"coolant {v('coolant_C')} °C, {v('module_V')} V")
        cl = clock_line(st)
        if cl:
            print(f"  {cl[0].upper()}{cl[1:]}")
    if st.get("watch"):
        alerts = alerts_in(st["watch"])
        print("  Alerts: " + ("; ".join(alerts[-3:]) if alerts else "none"))


def stop(a):
    st = load()
    if not st:
        sys.exit("No drive started here.")
    res = {}
    try:
        for k in ("mic", "log", "watch"):  # mic first so the recording doesn't outlast the log by much
            r = stop_one(st, k)
            if r:
                res[k] = r
    finally:  # always record the stop, so a stale state file can't block `drive start`
        st["stopped"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for k in ("log_pid", "watch_pid", "mic_pid", "log_ctime", "watch_ctime", "mic_ctime"):
            st.pop(k, None)
        STATE.write_text(json.dumps(st, indent=2), encoding="utf-8")
    pu.say_cue("Drive stopped.")
    s = csv_stats(st["log"]) or {"rows": 0}
    print(f"Drive {st['started']} stopped: " + ", ".join(f"{k} {v}" for k, v in res.items()))
    print(f"  Log {st['log']}: {s['rows']} rows" + (f", {s['from']}–{s['to']}" if s.get("rows") else ""))
    cl = clock_line(st) if s.get("rows") else None
    if cl:
        print(f"  {cl[0].upper()}{cl[1:]}")
    if trigger_line(st):
        print("  " + trigger_line(st))
    if st.get("watch"):
        alerts = alerts_in(st["watch"])
        print(f"  Alerts during the drive: {len(alerts)}" + "".join(f"\n    {l}" for l in alerts[-10:]))
    caps = capture.finish_open(st["log"])  # a logger that was killed leaves one "collecting": cut it short
    if caps:
        print(f"  Captures: {len(caps)}" + "".join(f"\n    {capture.describe(r)} → {p}" for p, r in caps))
    off = capture.read_codes_off(st["log"])
    if off:
        print(f"  Captures stopped: {off.get('line')}. Codes that set after that weren't captured: run "
              "`obd_tool scan` to see them.")

    rc = 0
    memo = st.get("memo")
    if memo and Path(memo).exists() and Path(memo).stat().st_size > 4096 and not a.no_notes:
        if not s.get("rows"):
            print("  Recording kept, but the log is empty, so there's nothing to line it up with.")
        else:
            model = a.model or default_model()
            print(f"  Transcribing {memo} ({model}; a few minutes on a Pi)…")
            argv = [sys.executable, str(ROOT / "tools" / "drive_notes.py"), "run", os.getcwd(), memo,
                    "--start", st["start_hms"], "--log", st["log"], "--model", model]
            sys.stdout.flush()
            rc = subprocess.call(argv + (["--apply"] if a.apply else []))
    elif memo:
        print(f"  Recording {memo}: {'skipped (--no-notes)' if a.no_notes else 'empty or missing'}")
    line = cloud_line(st)  # last, so the push includes the finished log and drive notes (#84, #104)
    if line:  # a prospect too: devlog/ still goes (the prospect itself is never synced)
        print(line)
    if rc:
        sys.exit(rc)


def cloud_line(st):
    """Start the background push of devlog/ and the cars to the private repo (#104/#105) and say so."""
    try:
        started = datetime.strptime(st.get("started", ""), "%Y-%m-%d %H:%M:%S")
        msg = cloud.default_message(drive=f"{started:%H%M}", now=started)
    except ValueError:
        msg = cloud.default_message()
    try:
        return cloud.drive_stop_line(msg)
    except Exception as ex:  # noqa: BLE001  (a sync problem must not hide the drive summary)
        return f"Repo sync: couldn't start ({ex}); run `cloud status`"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--mic", nargs="?", const="", default=None, metavar="DEVICE")
    s.add_argument("--hours", type=float, default=4)
    s.add_argument("--no-watch", action="store_true", help="no spoken alerts (e.g. Claude is watching instead)")
    s.add_argument("--evap", action="store_true", help="also warn when fuel leaves 25–75%%")
    s.add_argument("--trigger", help="why it started (auto_drive: key_on, engine_running, booted_running, car_on)")
    s.add_argument("--trigger-at", help="when the trigger happened, YYYY-MM-DD HH:MM:SS")
    s.add_argument("--trigger-note", help="the reason in words, for the report")
    s.add_argument("--drive-cue", type=float, metavar="MIN",
                   help="the watcher says once \"MIN minutes driven. Park when safe.\" (drive time, #99)")
    s.add_argument("--no-ready-cue", action="store_true",
                   help="the watcher doesn't say \"Drive when ready\" (car_checks gives its own prompts)")
    s.add_argument("--enhanced", action="store_true",
                   help="also log the make profile's enhanced values (obd_log --enhanced)")
    sub.add_parser("status")
    p = sub.add_parser("stop")
    p.add_argument("--no-notes", action="store_true")
    p.add_argument("--apply", action="store_true", help="save the voice-note remarks into scorecard.json (drive_notes pending/decide)")
    p.add_argument("--model")
    sub.add_parser("mics")
    a = ap.parse_args()
    {"start": start, "status": status, "stop": stop, "mics": lambda _a: list_mics()}[a.cmd](a)


if __name__ == "__main__":
    main()
