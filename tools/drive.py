#!/usr/bin/env python3
"""One command to start and stop a logged drive: OBD logger + spoken alerts + (optional) voice notes.

  ./diag <vehicle> drive start [--mic [DEVICE]] [--hours 4] [--no-watch] [--evap]
  ./diag <vehicle> drive status
  ./diag <vehicle> drive stop [--no-notes] [--apply] [--model base.en|small.en]
  ./diag <vehicle> drive mics                      # list microphones for --mic

start  Checks the adapter is plugged in, then starts (in the background, so they keep running if
       your SSH/phone session drops):
         • obd_log  → logs/<date>_test_drive_<HHMM>.csv (speed + throttle every row)
         • drive_watch --speak → logs/<date>_test_drive_<HHMM>_watch.txt, and says alerts out loud
           ("Coolant 110 degrees. Pull over safely.") plus "Logging" once data is flowing
         • with --mic: records the cabin mic → logs/<date>_test_drive_<HHMM>_memo.mka
           (Matroska audio: still readable if power is cut mid-drive). Narrate as you drive.
       Returns right away; nobody needs to touch the computer until you park.
stop   Stops all three cleanly (the logger saves its file), says "Drive stopped", prints a short summary,
       then, if there's a recording, transcribes it and lines it up with the log (tools/drive_notes.py;
       --apply also writes what you said into scorecard.json). Same clock for log and memo, so no
       --start time is needed.
status What's running, how long, and the latest log row.

Mic DEVICE (or env CAR_DIAG_MIC): macOS an AVFoundation audio index (default 0), Linux an ALSA device
(default "default"; a USB mic on a Pi is usually plughw:<card>,0, see `drive mics`), Windows a DirectShow
name from `drive mics` (required). Needs ffmpeg. macOS asks for microphone permission the first time.
Read-only with respect to the car: only obd_log talks to the adapter, and it only reads.
"""
import argparse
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

STATE = Path("logs") / ".drive.json"   # cwd is the vehicle dir (diag runs us there)
IS_WIN = os.name == "nt"


# ---------------------------------------------------------------------------- process helpers
def spawn(argv, out_path, stdin=False):
    """Start a background process that survives this one; stdout+stderr go to out_path."""
    out = open(out_path, "ab")
    kw = dict(stdout=out, stderr=subprocess.STDOUT, cwd=os.getcwd(),
              stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
              env=dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1"))
    if IS_WIN:
        kw["creationflags"] = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
        # a parent that ignores SIGINT (some background shells) would leave Python/ffmpeg ignoring it too
        kw["preexec_fn"] = lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)
    return subprocess.Popen(argv, **kw).pid


def alive(pid):
    if not pid:
        return False
    if IS_WIN:
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a finished child we started is a zombie until reaped; treat it as gone
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        return True


def stop_pid(pid, wait=12):
    """Ask nicely (SIGINT: logger saves, ffmpeg finalizes), then force. Returns how it ended."""
    if not alive(pid):
        return "already stopped"
    if IS_WIN:  # no SIGINT across consoles; the CSV is flushed per row and .mka survives a hard stop
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        return "stopped"
    os.kill(pid, signal.SIGINT)
    for _ in range(wait * 4):
        time.sleep(0.25)
        if not alive(pid):
            return "stopped"
    os.kill(pid, signal.SIGTERM)
    time.sleep(1)
    if alive(pid):
        os.kill(pid, signal.SIGKILL)
    return "forced"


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
    if st and any(alive(st.get(k)) for k in ("log_pid", "watch_pid", "mic_pid")):
        sys.exit(f"A drive is already running (started {st['started']}). `drive status` or `drive stop`.")
    if not os.environ.get("OBD_PORT") and not pu.find_ports():
        sys.exit(pu.no_port_help())
    Path("logs").mkdir(exist_ok=True)
    now = datetime.now()
    name = f"test_drive_{now:%H%M}"
    stem = Path("logs") / f"{now:%Y-%m-%d}_{name}"
    csv_path = stem.with_suffix(".csv")
    st = {"started": now.strftime("%Y-%m-%d %H:%M:%S"), "start_hms": now.strftime("%H:%M:%S"),
          "log": str(csv_path), "out": str(stem) + "_obd.out", "vehicle_dir": os.getcwd()}
    py = sys.executable
    st["log_pid"] = spawn([py, str(ROOT / "diag.py"), os.getcwd(), "obd_log", name, str(int(a.hours * 3600))],
                          st["out"])
    if not a.no_watch:
        st["watch"] = str(stem) + "_watch.txt"
        argv = [py, str(ROOT / "tools" / "drive_watch.py"), str(csv_path), "--speak", "--every", "300"]
        st["watch_pid"] = spawn(argv + (["--evap"] if a.evap else []), st["watch"])
    if a.mic is not None:
        dev = a.mic or os.environ.get("CAR_DIAG_MIC", "")
        st["memo"] = str(stem) + "_memo.mka"
        st["mic_pid"] = spawn(mic_argv(dev, st["memo"]), str(stem) + "_mic.out")
        st["start_hms"] = datetime.now().strftime("%H:%M:%S")  # recording starts ≈ now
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
        pu.speak("Logger problem. Check the adapter.")
    if st.get("watch"):
        print(f"  Spoken alerts on → {st['watch']}")
    if a.mic is not None:
        if mic_ok:
            print(f"  Recording → {st['memo']}  (talk normally: \"idle\", \"hard accelerate\", \"clunk over that bump\")")
        else:
            print("  ⚠ Mic recording failed:", tail_text(str(stem) + "_mic.out"), "(see `drive mics`)")
            pu.speak("Microphone problem.")
    note = clock_note()
    if note:
        print("  ⚠ " + note)
    if not ok_log:  # don't leave a watcher saying "data stopped" or a mic recording nothing useful
        for k in ("watch_pid", "mic_pid", "log_pid"):
            if st.get(k):
                stop_pid(st.pop(k), wait=3)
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


def status(_a):
    st = load()
    if not st:
        print("No drive started here.")
        return
    run = {k: alive(st.get(k + "_pid")) for k in ("log", "watch", "mic")}
    if st.get("stopped") and not any(run.values()):
        print(f"Last drive {st['started']}: stopped ({st['stopped']}). Nothing running.")
        return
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
    if st.get("watch"):
        alerts = alerts_in(st["watch"])
        print("  Alerts: " + ("; ".join(alerts[-3:]) if alerts else "none"))


def stop(a):
    st = load()
    if not st:
        sys.exit("No drive started here.")
    res = {}
    for k in ("mic", "log", "watch"):  # mic first so the recording doesn't outlast the log by much
        if st.get(k + "_pid"):
            res[k] = stop_pid(st[k + "_pid"])
    pu.speak("Drive stopped.")
    s = csv_stats(st["log"]) or {"rows": 0}
    print(f"Drive {st['started']} stopped: " + ", ".join(f"{k} {v}" for k, v in res.items()))
    print(f"  Log {st['log']}: {s['rows']} rows" + (f", {s['from']}–{s['to']}" if s.get("rows") else ""))
    if st.get("watch"):
        alerts = alerts_in(st["watch"])
        print(f"  Alerts during the drive: {len(alerts)}" + "".join(f"\n    {l}" for l in alerts[-10:]))
    st["stopped"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for k in ("log_pid", "watch_pid", "mic_pid"):
        st.pop(k, None)
    STATE.write_text(json.dumps(st, indent=2), encoding="utf-8")

    memo = st.get("memo")
    if memo and Path(memo).exists() and Path(memo).stat().st_size > 4096 and not a.no_notes:
        if not s.get("rows"):
            print("  Recording kept, but the log is empty, so there's nothing to line it up with.")
            return
        model = a.model or default_model()
        print(f"  Transcribing {memo} ({model}; a few minutes on a Pi)…")
        argv = [sys.executable, str(ROOT / "tools" / "drive_notes.py"), "run", os.getcwd(), memo,
                "--start", st["start_hms"], "--log", st["log"], "--model", model]
        sys.exit(subprocess.call(argv + (["--apply"] if a.apply else [])))
    elif memo:
        print(f"  Recording {memo}: {'skipped (--no-notes)' if a.no_notes else 'empty or missing'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--mic", nargs="?", const="", default=None, metavar="DEVICE")
    s.add_argument("--hours", type=float, default=4)
    s.add_argument("--no-watch", action="store_true", help="no spoken alerts (e.g. Claude is watching instead)")
    s.add_argument("--evap", action="store_true", help="also warn when fuel leaves 25–75%%")
    sub.add_parser("status")
    p = sub.add_parser("stop")
    p.add_argument("--no-notes", action="store_true")
    p.add_argument("--apply", action="store_true", help="write voice-note findings into scorecard.json")
    p.add_argument("--model")
    sub.add_parser("mics")
    a = ap.parse_args()
    {"start": start, "status": status, "stop": stop, "mics": lambda _a: list_mics()}[a.cmd](a)


if __name__ == "__main__":
    main()
