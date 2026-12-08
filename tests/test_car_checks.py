"""car_checks: one pass through the open car checks (#78-#86), graded from the tools' own output.

No adapter, no car: a fake runner stands in for `./diag <vehicle> <tool> …`. Each fake tool prints the lines the
real tool prints (copied from obd_tool / module / module_discover / obd_log / cat_temp_capture / drive / cloud)
and writes the files the real tool writes (scan JSON twin, modules_*.json, enhanced_*.json, CSV logs, capture
JSON, .drive.json), so the grading reads the same files and lines it will read at the car. Every verdict here is
verified only against these fakes.
"""
import csv
import datetime as dt
import json
import time
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

os.environ["CAR_DIAG_VOICE"] = "0"
TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

import car_checks as cc  # noqa: E402
import scan_data as sd  # noqa: E402

VIN = "1FAKE00TEST004352"       # made up; only its last 6 matter
DAY = "2026-12-03"
ENH = ("1E1C", "0382", "0388", "038A", "038B", "038C", "0398")
INVENTORY = ("PCM", "ABS", "IPC-HS", "SJB", "HVAC")


class Car:
    """Fake tools for one vehicle dir. Attributes change what the car / tools do."""

    def __init__(self, vdir):
        self.vdir = Path(vdir)
        self.calls = []
        self.drive_start_args = []   # the flags of each `drive start`
        self.stops = []              # (from, to) seconds after the first move stopped in traffic (speed 0)
        self.creep = None            # (from, to) seconds of logging at 5 km/h (repositioning the car)
        self.vin = VIN
        self.rpm = [0]              # successive 010C answers (last repeats); None = no answer
        self.coolant = [90]
        self.volts = 12.4
        self.stored = ["P0456"]
        self.discover_restored = True
        self.ms_answer = ("SJB", "HVAC")
        self.ms_switched = True
        self.inventory = list(INVENTORY)
        self.mod_listed = list(INVENTORY)
        self.modules_restored = True
        self.probe_ok = set(ENH)
        self.tft = 74.0
        self.on_cols = True
        self.hz = (2.1, 1.9)
        self.verdict = "car"
        self.unittest_rc = 0
        self.drive_rate = 2.0       # rows per second of the drive the fake logs
        self.drive_s = 900          # logging length (start to stop)
        self.idle_s = 0             # #99: parked at idle (speed 0) this long before the car moves
        self.park_s = 0             # #99: parked at idle at the end, logger still running
        self.log_lag_s = 15         # the logger's first row comes this long after `drive start`
        self.wall0 = None
        self.drive_cols = ["dtc_mil", "dtc_count"]   # the drive logger's code-watch columns
        self.logger_out = "Logging 12 PIDs to logs/x.csv\n"   # what the drive's logger printed (<stem>_obd.out)
        self.captures = []          # (trigger, new_codes)
        self.scan_n = 0
        self.dec2 = False
        self.dec2_pending = True
        self.plan_skip = []
        self.alive_pids = set()     # PIDs the fake system reports as running
        self.cmdlines = {}          # pid -> command line (None = can't read); default: an obd_log process
        self.boot = "boot-1"        # the fake computer's boot id
        self.ctimes = {}            # pid -> Windows creation time (None/missing = can't read)
        self.log_ctime = 133000000000000000   # .drive.json's log_ctime for the logger it starts
        self.stopped_early = None   # obd_log --enhanced prints "  stopped early: <why>" and fills few rows
        self.discover_garbage = False
        self.mod_result = None      # force every module's result (e.g. "no_answer")
        self.mc_error = None
        self.stop_rc = 0
        self.stop_log = "stopped"   # what drive stop says it did to the logger
        self.codes_off = None       # why the code watch went off mid-drive
        self.wall_s = None          # the drive's start-to-stop seconds when the log is shorter (logger died)
        self.json_error = {}        # tool -> error text written into its JSON ("probe", "read", "discover")
        self.service = False        # systemctl --user is-active car-diag-autodrive.service says active
        self.misf = None            # the six misfire DIDs' values (default all 0)
        self.probe_fail = None      # (rc, output) for a failing obd_tool probe

    # -------------------------------------------------------------- runner
    def __call__(self, args, python=False):
        args = list(args)
        if args[:2] == ["drive", "start"]:   # its flags (#99: --drive-cue, --no-ready-cue) kept apart
            self.drive_start_args.append(args[2:])
            self.calls.append("drive start")
        else:
            self.calls.append(("python " if python else "") + " ".join(args))
        if python:
            return self.unittest()
        k = tuple(args[:2])
        fn = {("obd_tool", "probe"): self.probe, ("obd_tool", "raw"): self.raw, ("obd_tool", "scan"): self.scan,
              ("module", "discover"): self.discover, ("module", "probe"): self.mprobe,
              ("module", "read"): self.mread, ("cat_temp_capture",): self.cat, ("drive", "start"): self.dstart,
              ("drive", "stop"): self.dstop, ("cloud", "status"): self.cstatus,
              ("cloud", "pending"): self.cplan}.get(k) or {("obd_log",): self.obd_log,
                                                        ("cat_temp_capture",): self.cat}.get(k[:1])
        if fn is None:
            raise AssertionError(f"unexpected tool call {args}")
        return fn(args)

    def _next(self, seq):
        v = seq[0]
        if len(seq) > 1:
            seq.pop(0)
        return v

    # -------------------------------------------------------------- obd_tool
    def probe(self, args):
        if self.probe_fail:
            return self.probe_fail
        return 0, ("Serial ports: /dev/cu.usbserial-FAKE\n"
                   "Adapter answered on /dev/cu.usbserial-FAKE @ 115200: ELM327 v1.4b\n"
                   f"  {'Battery voltage at OBD port':28s} {self.volts}V\nAdapter OK.\n")

    def raw(self, args):
        assert args[2:] == ["010C", "0105"], args
        rpm, cool = self._next(self.rpm), self._next(self.coolant)
        if rpm == "off":   # key off: obd_tool raw's one KEY OFF line, the rest skipped, exit 3 (#103)
            return 3, ("KEY OFF: no ECU answered 010C (adapter: SEARCHING... / UNABLE TO CONNECT). Turn the key on "
                       "(engine off is fine), then retry.\nSkipped (key off): 0105\n")
        if rpm == "noanswer":   # adapter silent: NO ANSWER line, exit 4, not key off
            return 4, ("NO ANSWER: the adapter didn't answer 010C (no reply, asked twice). Not a key-off reply: "
                       "check the adapter...\nSkipped (no answer): 0105\n")
        a ="['NO DATA']" if rpm is None else f"['SEARCHING...', '41 0C {int(rpm * 4) >> 8:02X} {int(rpm * 4) & 255:02X}']"
        b = "['NO DATA']" if cool is None else f"['41 05 {int(cool + 40):02X}']"
        return 0, f"010C: {a}\n0105: {b}\n"

    def scan(self, args):
        self.scan_n += 1
        stamp = f"{DAY}_10{self.scan_n:02d}"
        rec = sd.new_scan(stamp)
        rec["vin"], rec["vin_last6"] = self.vin, self.vin[-6:]
        rec["codes"]["stored"] = list(self.stored)
        rec["mil"] = False
        rec["battery_v"] = self.volts
        rec["not_read"] = []
        out = [f"VIN: {self.vin}"]
        md_extra = ""
        if "--modules" in args:
            mods = {}
            for n in self.mod_listed:
                bus = "MS-CAN" if n in ("SJB", "HVAC") else "HS-CAN"
                mods[n] = {"bus": bus, "result": "codes" if n == "SJB" else "no_codes",
                           "result_text": "1 code" if n == "SJB" else "no codes",
                           "codes": [{"code": "B1A89:13", "description": "open circuit"}] if n == "SJB" else []}
                if self.mod_result:
                    mods[n].update(result=self.mod_result, result_text="not read: no answer", codes=[])
            rec["module_codes"] = {"read": True, "bus": "HS-CAN", "buses": ["HS-CAN", "MS-CAN"],
                                   "bus_status": {"HS-CAN": "read", "MS-CAN": "read"}, "switched": ["MS-CAN"],
                                   "adapter_restored": self.modules_restored,
                                   "restore_problems": [] if self.modules_restored else ["STPR said 53"],
                                   "unread": [], "modules": mods, "error": self.mc_error,
                                   "interrupted": False}
            md_extra = ("Adapter restored: yes (back on HS-CAN: STPR confirmed)" if self.modules_restored
                        else "Adapter restored: NO (STPR said 53). Unplug and replug the adapter")
            if not self.modules_restored:
                out.append("couldn't read: the adapter wasn't confirmed restored after the module read (unplug and "
                           "replug it).")
        d = self.vdir / "scans"
        d.mkdir(exist_ok=True)
        md = d / f"scan_{stamp}.md"
        md.write_text(f"# Scan\n{md_extra}\n", encoding="utf-8")
        js = sd.save(rec, md)
        out += ["", f"Saved {md}", f"Saved {js}"]
        return 0, "\n".join(out) + "\n"

    # -------------------------------------------------------------- module
    def discover(self, args):
        if self.discover_garbage:
            return 1, "Traceback (most recent call last):\n  ...\nSerialException: port busy\n"
        mods = {"PCM": {"request_id": "7E0", "response_id": "7E8", "bus": "HS-CAN", "status": "answered",
                        "part_number": "CP9A-14C204-ABC"},
                "ABS": {"request_id": "760", "response_id": "768", "bus": "HS-CAN", "status": "answered"},
                "RCM": {"request_id": "737", "response_id": "73F", "bus": "HS-CAN", "status": "no answer"}}
        for n, rq in (("SJB", "726"), ("HVAC", "733"), ("FCIM", "7A7")):
            mods[n] = {"request_id": rq, "response_id": "?", "bus": "MS-CAN",
                       "status": "answered" if n in self.ms_answer else "no answer"}
        rec = {"kind": "module_discovery", "bus": "HS-CAN", "buses": ["HS-CAN", "MS-CAN"],
               "bus_status": {"HS-CAN": "read", "MS-CAN": "read" if self.ms_switched else
                              "MS-CAN not available on this adapter or firmware (STP 53 answered ?)"},
               "switched": ["MS-CAN"] if self.ms_switched else [], "adapter_restored": self.discover_restored,
               "restore_problems": [] if self.discover_restored else ["STPR said 53"], "answered_obd": ["PCM"],
               "modules": mods, "error": self.json_error.get("discover"), "interrupted": False}
        d = self.vdir / "scans"
        d.mkdir(exist_ok=True)
        js = d / f"modules_{DAY}_1001.json"
        js.write_text(json.dumps(rec), encoding="utf-8")
        js.with_suffix(".md").write_text("# Modules\n", encoding="utf-8")
        inv = {"modules": {n: {"confidence": "checked on this car"} for n, m in mods.items()
                           if m["status"] == "answered"}}
        inv["modules"].update({n: {"confidence": "checked on this car"} for n in self.inventory})
        (self.vdir / "module_inventory.json").write_text(json.dumps(inv), encoding="utf-8")
        tail = ("Adapter restored: yes (receive filter off, header 7DF, headers off, back on HS-CAN confirmed by STPR)"
                if self.discover_restored else
                "Adapter restored: NO (STPR said 53). Unplug and replug the adapter before the next tool.")
        return 0, (f"  PCM 7E0/7E8 answered CP9A-14C204-ABC\nSaved {js.with_suffix('.md')}\nSaved {js}\n"
                   f"Saved {self.vdir / 'module_inventory.json'}\n{tail}\n")

    def _enhanced(self, kind, values):
        dids = {}
        for d in ENH:
            if d in self.probe_ok:
                dids[d] = {"name": "Transmission fluid temp" if d == "1E1C" else f"Misfire {d}", "status": "ok",
                           "status_text": "supported", "value": values.get(d),
                           "unit": "C" if d == "1E1C" else "count"}
            else:
                dids[d] = {"name": d, "status": "not_supported", "status_text": "not supported (7F 22 31)",
                           "value": None}
        rec = {"kind": kind, "adapter_restored": True, "modules": {"PCM": {"dids": dids}},
               "error": self.json_error.get(kind.split("_")[1])}
        d = self.vdir / "scans"
        d.mkdir(exist_ok=True)
        js = d / f"enhanced_{DAY}_{kind}.json"
        js.write_text(json.dumps(rec), encoding="utf-8")
        js.with_suffix(".md").write_text("Adapter restored: yes\n", encoding="utf-8")
        return 0, (f"Saved {js.with_suffix('.md')}\nSaved {js}\n"
                   "Adapter restored (receive filter off, header 7DF, headers off).\n")

    def mprobe(self, args):
        return self._enhanced("enhanced_probe", {})

    def mread(self, args):
        assert args[2:] == list(cc.ENHANCED_DIDS), args
        misf = self.misf or [0] * 6
        return self._enhanced("enhanced_read", {"1E1C": self.tft, **{d: m for d, m in zip(ENH[1:], misf)}})

    # -------------------------------------------------------------- logs
    def write_csv(self, path, rows, rate, cols=(), filled=None, idle_s=None, park_after=None, wall0=None):
        """idle_s (drive logs): a speed_kph column, 0 for the first idle_s seconds (parked at idle), then 48, and 0
        again after park_after seconds (parked, logger still running). wall0: the wall clock of t_s 0."""
        path.parent.mkdir(exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["t_s", "wall", "rpm", *cols] + (["speed_kph"] if idle_s is not None else []))
            for i in range(rows):
                v = "3" if filled is None or i < filled else ""
                t = round(i / rate, 2)
                wall = (wall0 + dt.timedelta(seconds=t)).strftime("%H:%M:%S") if wall0 else "10:00:00"
                moving = (idle_s is not None and t >= idle_s and (park_after is None or t < park_after)
                          and not any(a <= t - idle_s < b for a, b in self.stops))
                creep = self.creep and self.creep[0] <= t < self.creep[1]
                w.writerow([t, wall, 750, *([v] * len(cols))]
                           + ([48 if moving else 5 if creep else 0] if idle_s is not None else []))

    def drive_rows(self, rows):
        park = self.drive_s - self.park_s if self.park_s else None
        self.write_csv(self.drive_csv, rows, self.drive_rate, self.drive_cols, idle_s=self.idle_s,
                       park_after=park, wall0=self.wall0)

    def obd_log(self, args):
        name = args[1]
        on = "--enhanced" in args
        hz = self.hz[1] if on else self.hz[0]
        rel = f"logs/{DAY}_{name}.csv"
        cols = (["tft_C"] + [f"misf_c{i}" for i in range(1, 7)]) if on and self.on_cols else ()
        self.write_csv(self.vdir / rel, int(hz * 300), hz, cols, filled=8 if on and self.stopped_early else None)
        out = f"\nSaved {rel}: {int(hz * 300)} rows in 300s ({hz:.1f} Hz)\n"
        if on:
            out += "\nEnhanced reads: 0 slow row(s), 7 DIDs every 4th row\n"
            if self.stopped_early:
                out += f"  misf_c1: blank 3 time(s) in 8 reads (last: no reply)\n  stopped early: {self.stopped_early}\n"
            out += "Adapter restored (receive filter off, header 7DF, headers off).\n"
        return 0, out

    def cat(self, args):
        p = self.vdir / "scans" / f"{DAY}_cat_temp_capture.txt"
        p.parent.mkdir(exist_ok=True)
        p.write_text("013C: ...\n", encoding="utf-8")
        return 0, (f"Saved scans/{p.name}\nComplete rounds: 20\nPaired 013C3D: 20 of 20 equal\n"
                   f"Single 013C / 013D: 10 of 10 equal\nVerdict: {self.verdict}: one value for both banks\n")

    def unittest(self):
        out = ("test_shared (tests.test_obd_log_cat_temp.Verdicts.test_shared) ... ok\n"
               "test_real (tests.test_obd_log_cat_temp.RealCapture.test_real) ... skipped 'no capture in "
               "tests/fixtures/cat_temp'\n\n----------------------------------------------------------------------\n"
               "Ran 6 tests in 0.01s\n\n")
        return self.unittest_rc, out + ("OK (skipped=1)\n" if self.unittest_rc == 0 else "FAILED (failures=1)\n")

    # -------------------------------------------------------------- drive
    def dstart(self, args):
        assert "--enhanced" not in args
        rel = f"logs/{DAY}_test_drive_1100.csv"
        self.drive_csv = self.vdir / rel
        # the logger's t_s 0 is after `drive start` (it connects first): its wall clock starts log_lag_s later
        self.wall0 = dt.datetime.now() + dt.timedelta(seconds=self.log_lag_s)
        # one parked row while the owner is still to press "ready" (dstop writes the whole drive)
        self.write_csv(self.drive_csv, 1, self.drive_rate, self.drive_cols,
                       idle_s=None if self.idle_s is None else max(self.idle_s, 1), wall0=self.wall0)
        (self.vdir / "logs" / f"{self.drive_csv.stem}_start.json").write_text(
            json.dumps({"reason": "manual", "log": rel}), encoding="utf-8")
        out = self.vdir / "logs" / f"{self.drive_csv.stem}_obd.out"
        out.write_text(self.logger_out, encoding="utf-8")
        (self.vdir / "logs" / ".drive.json").write_text(json.dumps(
            {"started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "log": rel, "log_pid": 4242,
             "log_ctime": self.log_ctime, "out": str(out)}), encoding="utf-8")
        return 0, f"Starting drive {DAY} 11:00\n  Logger running → {rel}\nStop after parking: drive stop\n"

    def dstop(self, args):
        self.drive_rows(int(self.drive_rate * self.drive_s) + 1)
        st = json.loads((self.vdir / "logs" / ".drive.json").read_text())
        if self.stop_rc:
            return self.stop_rc, "Traceback (most recent call last):\nOSError: disk full\n"
        t0 = dt.datetime.strptime(st["started"], "%Y-%m-%d %H:%M:%S")
        st["stopped"] = (t0 + dt.timedelta(seconds=self.wall_s or self.drive_s)).strftime("%Y-%m-%d %H:%M:%S")
        (self.vdir / "logs" / ".drive.json").write_text(json.dumps(st), encoding="utf-8")
        for i, (trig, codes) in enumerate(self.captures):
            p = self.vdir / "logs" / f"{self.drive_csv.stem}_capture_11050{i}_{trig}.json"
            p.write_text(json.dumps({"at": f"{DAY}T11:05:0{i}", "reason": f"new code {codes}",
                                     "window": {"before_s": 60, "after_s": 30, "from_t_s": 240, "to_t_s": 330},
                                     "new_codes": codes, "new_codes_ecu": [f"7E8:{c}" for c in codes],
                                     "note": "pending code seen in Mode 07", "status": "complete",
                                     "rows": [{"t_s": 240}], "columns": ["t_s"]}), encoding="utf-8")
        out = (f"Drive {st['started']} stopped: log {self.stop_log}, watch stopped\n"
               f"  Log logs/{self.drive_csv.name}: rows\n  Captures: {len(self.captures)}\n")
        if self.codes_off:
            import capture
            rec = capture.write_codes_off(self.drive_csv, "11:05:10", self.codes_off)
            out += (f"  Captures stopped: {rec['line']}. Codes that set after that weren't captured: run "
                    "`obd_tool scan` to see them.\n")
        return 0, out

    # -------------------------------------------------------------- cloud
    def cstatus(self, args):
        return 0, f"{self.vdir.name}  30 in the repo, 2 new or changed\n"

    def cplan(self, args):   # cloud pending --json
        t = self.vdir.name
        lines = []
        if self.dec2 and self.dec2_pending:
            lines = [json.dumps({"target": t, "rel": f"scans/scan_{cc.DEC2}_1830.json", "reason": "new"}),
                     json.dumps({"target": t, "rel": f"logs/{cc.DEC2}_test_drive_1840.csv", "reason": "new"})]
        for r in self.plan_skip:
            lines.append(json.dumps({"target": t, "rel": r, "reason": "oversize", "size": 60_000_000}))
        lines.append(json.dumps({"target": "devlog", "rel": f"scans/scan_{cc.DEC2}_1830.json", "reason": "new"}))
        rc = 3 if len(lines) > 1 else 0
        return rc, "\n".join(lines + [json.dumps({"done": True, "pending": len(lines), "oversize": 0,
                                                   "setup": True, "max_mb": 10.0})]) + "\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vdir = Path(self.tmp.name) / "2099-fake-car"
        (self.vdir / "logs").mkdir(parents=True)
        (self.vdir / "profile.md").write_text(f"# Car\n- **VIN `{VIN}`** (verified over OBD)\n", encoding="utf-8")
        self.car = Car(self.vdir)
        self.asked, self.said, self.slept = [], [], []
        self.answers = []
        self.t = [0.0]
        self.ask_overflow = False
        self.auto_drive = True   # #99: the fake car drives and parks before the "parked" prompt (see ask)

    def tearDown(self):
        self.tmp.cleanup()
        # a prompt that looped (#99 "Still moving" / "hasn't driven") is a failure, not a pass
        self.assertFalse(self.ask_overflow, f"asked over 50 times; last: {self.asked[-1:]}")

    def ask(self, prompt):
        self.asked.append(prompt)
        if len(self.asked) > 50:   # never hang the suite: end the loop and fail the test in tearDown
            self.ask_overflow = True
            return "stop"
        if self.auto_drive and "after you've parked" in prompt and getattr(self.car, "drive_csv", None):
            # the owner drove and parked before pressing Enter: the log so far, ending parked
            park_s = self.car.park_s
            self.car.park_s = park_s or 1
            self.car.drive_rows(int(self.car.drive_rate * self.car.drive_s) + 1)
            self.car.park_s = park_s
        a = self.answers.pop(0) if self.answers else ""
        if isinstance(a, BaseException):
            raise a
        return a

    def sleep(self, s):
        self.slept.append(s)
        self.t[0] += s

    def session(self, only=None, interactive=True):
        return cc.Session(self.vdir, runner=self.car, ask=self.ask, say=self.said.append, sleep=self.sleep,
                          clock=lambda: self.t[0], today=DAY, only=only, interactive=interactive,
                          drive_live=lambda st: not st.get("stopped"),
                          pid_alive=lambda pid: pid in self.car.alive_pids,
                          pid_cmdline=lambda pid: self.car.cmdlines.get(pid, "python tools/obd_log.py test_drive")
                          if pid in self.car.alive_pids else "",
                          boot_id=lambda: self.car.boot, force_drive=self.force_drive,
                          proc_ctime=lambda pid: self.car.ctimes.get(pid),
                          service_active=lambda: self.car.service)

    force_drive = False

    def age_logs(self, seconds=120):
        """Make every drive log older than car_checks' "a logger may still be writing it" window."""
        old = time.time() - seconds
        for p in (self.vdir / "logs").glob("*drive*.csv"):
            os.utime(p, (old, old))

    def run_(self, phase=None, resume=False, only=None, interactive=True, parked=False, redo=None, new=False):
        s = self.session(only, interactive)
        kw = dict(redo=redo) if redo else {}
        if new:
            kw["new"] = True
        rc = s.run(phase=phase, resume=resume, parked=parked, **kw)
        return rc, s.state

    def grades(self, state):
        return {k: v["grade"] for k, v in state["items"].items()}

    def assertNoUnsafeCalls(self):
        for c in self.car.calls:
            self.assertNotIn("clear", c)
            if c.startswith("obd_tool raw"):
                self.assertEqual(c, "obd_tool raw 010C 0105")


class PhaseA(Base):
    def test_all_pass(self):
        rc, st = self.run_("keyon")
        g = self.grades(st)
        self.assertEqual(rc, 0)
        for iid in ("vin", "79.discover", "81.switch", "81.answer", "81.saved", "81.restored", "80.listed",
                    "80.restored", "80.engine", "81.codes", "79.scan_after", "80.scan_after", "81.scan_after"):
            self.assertEqual(g[iid], cc.PASS, (iid, st["items"][iid]))
        self.assertEqual(g["80.forscan"], cc.LOOK)
        self.assertEqual(g["79.profile"], cc.LOOK)
        self.assertEqual(self.car.calls, ["obd_tool probe", "obd_tool raw 010C 0105", "obd_tool scan",
                                          "module discover", "obd_tool scan --modules", "obd_tool scan"])
        self.assertNoUnsafeCalls()
        self.assertEqual(st["context"]["stored_at_start"]["codes"], ["P0456"])

    def test_vin_mismatch_stops_everything(self):
        self.car.vin = "1FAKE00TEST999999"
        rc, st = self.run_()
        self.assertEqual(rc, 2)
        self.assertEqual(self.grades(st)["vin"], cc.FAIL)
        self.assertNotIn("module discover", self.car.calls)
        self.assertEqual(self.car.calls[-1], "obd_tool scan")
        self.assertNotIn(VIN, (self.vdir / st["report"]).read_text())

    def test_engine_running_asks_then_skip(self):
        self.car.rpm = [780]
        self.answers = ["skip"]
        rc, st = self.run_("keyon")
        self.assertEqual(rc, 0)
        self.assertIn("engine OFF", self.asked[0])
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")
        self.assertEqual(self.grades(st)["79.discover"], cc.SKIP)
        self.assertNotIn("module discover", self.car.calls)

    def test_engine_turned_off_after_asking(self):
        self.car.rpm = [780, 0]
        self.answers = [""]
        rc, st = self.run_("keyon")
        self.assertEqual(self.grades(st)["79.discover"], cc.PASS)
        self.assertEqual(self.car.calls.count("obd_tool raw 010C 0105"), 2)

    def test_gate_no_rpm_answer_uses_volts(self):
        self.car.rpm = [None]
        rc, st = self.run_("keyon")
        self.assertEqual(self.grades(st)["79.discover"], cc.PASS)
        self.assertEqual(self.asked, [])

    def test_gate_key_off_asks_for_key_on_then_passes(self):
        """#103: raw's KEY OFF (exit 3) is "not ready yet": never read as engine off from 12.4 V, asks, retries."""
        self.car.rpm = ["off", 0]
        self.answers = [""]
        rc, st = self.run_("keyon")
        self.assertIn("key off", self.asked[0])
        self.assertIn("Turn the key on", self.asked[0])
        self.assertIn("Turn the key on. Engine off.", self.said)
        self.assertEqual(self.car.calls.count("obd_tool raw 010C 0105"), 2)
        self.assertEqual(self.grades(st)["79.discover"], cc.PASS)

    def test_gate_key_off_no_prompt_stops_with_key_on_hint(self):
        self.car.rpm = ["off"]
        rc, st = self.run_("keyon", interactive=False)
        self.assertEqual(st["phases"]["keyon"]["status"], "stopped")
        self.assertIn("Turn the key on", st["phases"]["keyon"]["reason"])
        self.assertNotIn("obd_tool scan", self.car.calls)

    def test_gate_adapter_no_answer_is_not_key_off(self):
        """Review 2: raw's NO ANSWER (exit 4) is a plain no answer: never "Turn the key on"."""
        self.car.rpm = ["noanswer"]
        rc, st = self.run_("keyon")
        self.assertNotIn("Turn the key on. Engine off.", self.said)
        self.assertEqual(self.asked, [])          # same as any no-RPM answer at 12.4 V
        self.assertEqual(self.grades(st)["79.discover"], cc.PASS)

    def test_raw_key_off_helper(self):
        self.assertTrue(cc.raw_key_off(3, ""))
        self.assertTrue(cc.raw_key_off(1, "KEY OFF: no ECU answered 010C"))
        self.assertFalse(cc.raw_key_off(0, "010C: ['NO DATA']\n"))

    def test_gate_no_rpm_high_volts_asks(self):
        self.car.rpm, self.car.volts = [None], 13.9
        self.answers = ["s"]
        rc, st = self.run_("keyon")
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")
        self.assertIn("13.9 V", self.asked[0])

    def test_discover_not_restored_fails_and_stops(self):
        self.car.discover_restored = False
        rc, st = self.run_("keyon")
        g = self.grades(st)
        self.assertEqual(rc, 2)
        self.assertEqual(g["81.restored"], cc.FAIL)
        self.assertEqual(g["79.discover"], cc.FAIL)
        self.assertNotIn("obd_tool scan --modules", self.car.calls)
        self.assertEqual(st["phases"]["keyon"]["status"], "stopped")
        self.assertIn("Unplug", st["phases"]["keyon"]["reason"])

    def test_no_sjb_fails_answer(self):
        self.car.ms_answer = ("HVAC",)
        rc, st = self.run_("keyon")
        self.assertEqual(self.grades(st)["81.answer"], cc.FAIL)

    def test_ms_can_not_switched(self):
        self.car.ms_switched, self.car.ms_answer = False, ()
        rc, st = self.run_("keyon")
        g = self.grades(st)
        self.assertEqual(g["81.switch"], cc.FAIL)
        self.assertEqual(g["81.answer"], cc.FAIL)
        self.assertEqual(g["81.saved"], cc.SKIP)

    def test_module_missing_from_scan_modules(self):
        self.car.mod_listed = ["PCM", "ABS", "SJB", "HVAC"]
        rc, st = self.run_("keyon")
        self.assertEqual(self.grades(st)["80.listed"], cc.FAIL)
        self.assertIn("IPC-HS", st["items"]["80.listed"]["reason"])

    def test_scan_modules_not_restored(self):
        self.car.modules_restored = False
        rc, st = self.run_("keyon")
        self.assertEqual(rc, 2)
        self.assertEqual(self.grades(st)["80.restored"], cc.FAIL)
        self.assertNotIn("80.scan_after", st["items"])

    def test_unreadable_discover_never_passes(self):
        self.car.discover_garbage = True
        rc, st = self.run_("keyon")
        g = self.grades(st)
        for iid in ("79.discover", "81.switch", "81.answer", "81.saved", "81.restored"):
            self.assertEqual(g[iid], cc.FAIL, iid)
            self.assertIn("couldn't read", st["items"][iid]["reason"])
        self.assertEqual(rc, 2)   # exit 1 with no "Adapter restored" line: not believed restored

    def test_only_80_without_inventory_is_couldnt_read(self):
        rc, st = self.run_("keyon", only={80})
        self.assertEqual(self.grades(st)["80.listed"], cc.FAIL)
        self.assertIn("couldn't read", st["items"]["80.listed"]["reason"])

    def test_only_80(self):
        (self.vdir / "module_inventory.json").write_text(json.dumps(
            {"modules": {n: {"confidence": "checked on this car"} for n in INVENTORY}}))   # from an earlier discover
        rc, st = self.run_("keyon", only={80})
        self.assertNotIn("module discover", self.car.calls)
        self.assertTrue(all(k.startswith("80.") or k == "vin" for k in st["items"]))
        self.assertEqual(self.grades(st)["80.listed"], cc.PASS)


class PhaseB(Base):
    def test_gate_waits_then_all_pass(self):
        self.car.rpm, self.car.coolant = [0, 750, 760], [20, 60, 88]
        rc, st = self.run_("warm")
        g = self.grades(st)
        self.assertEqual(rc, 0)
        self.assertEqual(self.said.count("Start the engine and let it idle."), 1)
        self.assertEqual(self.slept, [30, 30])
        for iid in ("78.probe", "82.supported", "78.read", "78.restored", "82.rate", "82.columns", "82.restored",
                    "78.scan_after", "82.scan_after"):
            self.assertEqual(g[iid], cc.PASS, (iid, st["items"][iid]))
        self.assertEqual(g["83.verdict"], cc.LOOK)
        self.assertIn("cat_temp:shared", st["items"]["83.verdict"]["reason"])
        self.assertEqual(g["83.unittest"], cc.LOOK)   # RealCapture skipped until the fixture is copied
        self.assertIn("ratio 0.90", st["items"]["82.rate"]["reason"])
        logs = [c for c in self.car.calls if c.startswith("obd_log")]
        self.assertEqual(logs, ["obd_log warm_idle_82off 300", "obd_log warm_idle_82on 300 --enhanced"])
        self.assertIn("python -m unittest tests.test_obd_log_cat_temp -v", self.car.calls)
        self.assertNoUnsafeCalls()
        self.assertFalse((self.vdir.parent / "tests").exists())   # no fixture copied, no profile edit
        self.assertNotIn("cat_temp", (self.vdir / "profile.md").read_text())

    def test_gate_key_off_keeps_waiting(self):
        """#103: a key-off poll in the warm gate is "not warm yet", polled again, not an error."""
        self.car.rpm, self.car.coolant = ["off", 750], [88]
        rc, st = self.run_("warm", only={83})
        self.assertEqual(self.slept[:1], [30])
        raws = [i for i, c in enumerate(self.car.calls) if c == "obd_tool raw 010C 0105"]
        self.assertEqual(len(raws), 2)
        self.assertEqual(raws[1], raws[0] + 1)   # polled again, nothing else sent in between
        self.assertNotEqual(st["phases"]["warm"]["status"], "stopped")

    def test_gate_times_out_owner_stops_waiting(self):
        self.car.rpm, self.car.coolant = [750], [40]
        self.answers = ["n"]
        rc, st = self.run_("warm")
        self.assertEqual(rc, 2)
        self.assertIn("Keep waiting another 10 min? [Y/n]", self.asked[0])
        self.assertEqual(st["phases"]["warm"]["status"], "stopped")
        self.assertIn("engine not warm yet (coolant 40 °C", st["phases"]["warm"]["reason"])
        self.assertIn("car_checks run --resume", st["phases"]["warm"]["reason"])
        self.assertNotIn("78.probe", st["items"])
        self.assertNotIn("module probe", self.car.calls)
        self.assertLessEqual(sum(self.slept), cc.warm_gate_s(40))
        self.assertGreater(sum(self.slept), cc.GATE_MAX_S)   # 40 °C at the start: more than the 15-min floor

    def test_gate_times_out_keep_waiting(self):
        n = cc.warm_gate_s(40) // cc.GATE_EVERY_S + 3
        self.car.rpm, self.car.coolant = [750], [40] * n + [85]
        self.answers = [""]
        rc, st = self.run_("warm")
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.grades(st)["78.probe"], cc.PASS)

    def test_gate_times_out_no_terminal_halts(self):
        self.car.rpm, self.car.coolant = [750], [40]
        rc, st = self.run_("warm", interactive=False)
        self.assertEqual(rc, 2)
        self.assertEqual(self.asked, [])
        self.assertEqual(st["phases"]["warm"]["status"], "stopped")
        self.assertIn("engine not warm yet (coolant 40 °C", st["phases"]["warm"]["reason"])

    def test_enhanced_log_not_restored_graded_then_resume_keeps_good_off_log(self):
        self.car.rpm = [750]
        orig = self.car.obd_log

        def no_restore(args):
            rc, out = orig(args)
            if "--enhanced" in args:
                out = out.replace("Adapter restored (receive filter off, header 7DF, headers off).",
                                  "WARNING: couldn't confirm the adapter was restored (ATH0: no OK). Unplug and "
                                  "replug the adapter before the next tool.")
            return rc, out
        self.car.obd_log = no_restore
        rc, st = self.run_("warm")
        self.assertEqual(rc, 2)
        self.assertEqual(self.grades(st)["82.restored"], cc.FAIL)
        self.assertIn("Unplug", st["phases"]["warm"]["reason"])
        self.car.obd_log = orig
        n = len(self.car.calls)
        rc, st = self.run_("warm", resume=True)
        self.assertEqual(rc, 0)
        logs = [c for c in self.car.calls[n:] if c.startswith("obd_log")]
        self.assertEqual(logs, ["obd_log warm_idle_82on 300 --enhanced"])
        self.assertEqual(self.grades(st)["82.restored"], cc.PASS)

    def test_unsupported_did_fails(self):
        self.car.rpm = [750]
        self.car.probe_ok = set(ENH) - {"0398"}
        rc, st = self.run_("warm")
        g = self.grades(st)
        self.assertEqual(g["82.supported"], cc.FAIL)
        self.assertEqual(g["78.read"], cc.FAIL)

    def test_empty_enhanced_columns_fail(self):
        self.car.rpm = [750]
        self.car.on_cols = False
        rc, st = self.run_("warm")
        self.assertEqual(self.grades(st)["82.columns"], cc.FAIL)

    def test_enhanced_stopped_early_is_not_a_pass(self):
        """Round 4 #3: the Ford reads stopped early: rate and columns need a look, restored says so."""
        self.car.rpm = [750]
        self.car.stopped_early = "no reply from the PCM 3 times in a row"
        rc, st = self.run_("warm")
        it = st["items"]
        self.assertEqual(it["82.rate"]["grade"], cc.LOOK)
        self.assertIn("Ford reads stopped early", it["82.rate"]["reason"])
        self.assertIn("isn't an --enhanced rate; rerun", it["82.rate"]["reason"])
        self.assertEqual(it["82.columns"]["grade"], cc.LOOK)
        self.assertIn("under half the rows", it["82.columns"]["reason"])
        ev = " | ".join(it["82.columns"]["evidence"])
        self.assertIn("tft_C: 8 cells of", ev)
        self.assertIn("stopped early: no reply", ev)
        self.assertIn("misf_c1: blank 3 time(s)", ev)
        self.assertEqual(it["82.restored"]["grade"], cc.PASS)
        self.assertIn("stopped early", it["82.restored"]["reason"])

    def test_sparse_enhanced_column_needs_a_look(self):
        """Round 4 #3: a column filled in under half the rows, without "stopped early", still needs a look."""
        self.car.rpm = [750]
        orig = self.car.write_csv
        self.car.write_csv = lambda path, rows, rate, cols=(), filled=None: orig(
            path, rows, rate, cols, filled=10 if cols else None)
        rc, st = self.run_("warm")
        self.assertEqual(self.grades(st)["82.columns"], cc.LOOK)
        self.assertEqual(self.grades(st)["82.rate"], cc.PASS)

    def test_odd_tft_needs_a_look(self):
        self.car.rpm = [750]
        self.car.tft = -40.0
        rc, st = self.run_("warm")
        self.assertEqual(self.grades(st)["78.read"], cc.LOOK)

    def test_inconclusive_verdict_and_failed_unittest(self):
        self.car.rpm = [750]
        self.car.verdict, self.car.unittest_rc = "inconclusive", 1
        rc, st = self.run_("warm")
        g = self.grades(st)
        self.assertEqual(g["83.verdict"], cc.FAIL)
        self.assertEqual(g["83.unittest"], cc.FAIL)


class PhaseC(Base):
    def baseline(self, rate, seconds=900, name=f"2026-12-01_test_drive_0900.csv"):
        self.car.write_csv(self.vdir / "logs" / name, int(rate * seconds), rate)

    def drive(self, **kw):
        self.answers = ["", ""]      # ready to drive; parked
        return self.run_("drive", **kw)

    def test_no_baseline(self):
        rc, st = self.drive()
        g = self.grades(st)
        self.assertEqual(rc, 0)
        self.assertEqual(g["86.drive"], cc.PASS)
        self.assertEqual(g["86.rate"], cc.SKIP)
        self.assertIn("no baseline", st["items"]["86.rate"]["reason"])
        self.assertEqual(g["86.captures"], cc.SKIP)
        self.assertTrue(any(x.startswith("Logging. Drive when ready; the 15 minutes start when the car moves. ")
                            and x.endswith(" Then park and press Enter.") for x in self.said), self.said)
        self.assertEqual(self.car.calls[-2:], ["drive start", "drive stop"])

    def test_short_earlier_drive_is_no_baseline(self):
        self.baseline(2.0, seconds=300)
        rc, st = self.drive()
        self.assertEqual(self.grades(st)["86.rate"], cc.SKIP)

    def test_rate_within_5_percent(self):
        self.baseline(2.05)
        rc, st = self.drive()
        self.assertEqual(self.grades(st)["86.rate"], cc.PASS)

    def test_rate_off_by_20_percent(self):
        self.baseline(2.5)
        rc, st = self.drive()
        self.assertEqual(self.grades(st)["86.rate"], cc.FAIL)

    def test_capture_for_old_code_fails(self):
        self.run_("keyon")                       # stored at start: P0456
        self.car.captures = [("P0456", ["P0456"])]
        self.answers = ["", ""]
        rc, st = self.run_("drive", resume=True)
        self.assertEqual(self.grades(st)["86.no_old"], cc.FAIL)

    def test_new_capture_needs_a_look(self):
        self.run_("keyon")
        self.car.captures = [("P0301", ["P0301"])]
        self.answers = ["", ""]
        rc, st = self.run_("drive", resume=True)
        g = self.grades(st)
        self.assertEqual(g["86.no_old"], cc.PASS)
        self.assertEqual(g["86.captures"], cc.LOOK)
        self.assertIn("7E8:P0301", " ".join(st["items"]["86.captures"]["evidence"]))
        self.assertTrue(any("_capture_" in f for f in st["items"]["86.captures"]["files"]))

    def test_ctrl_c_mid_drive_stops_drive_and_resume_grades(self):
        self.answers = ["", KeyboardInterrupt()]
        rc, st = self.run_("drive")
        self.assertEqual(rc, 130)
        self.assertEqual(self.car.calls[-1], "drive stop")
        saved = json.loads((self.vdir / "logs" / cc.STATE_NAME).read_text())
        self.assertFalse(saved["context"]["drive_running"])
        self.assertEqual(saved["phases"]["drive"]["status"], "stopped")
        self.assertFalse(list((self.vdir / "logs").glob("*.tmp")))
        n = len(self.car.calls)
        rc, st = self.run_("drive", resume=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("drive start", self.car.calls[n:])
        self.assertNotIn("drive stop", self.car.calls[n:])
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)

    def test_refuses_while_another_drive_logs(self):
        (self.vdir / "logs" / ".drive.json").write_text(json.dumps({"log": "logs/x.csv", "log_pid": 1}))
        rc = cc.main(["run", "--phase", "drive"], vehicle_dir=self.vdir, runner=self.car, ask=self.ask,
                     say=self.said.append, today=DAY, drive_live=lambda st: True)
        self.assertEqual(rc, 2)
        self.assertEqual(self.car.calls, [])


class PhaseD(Base):
    def test_no_dec2_files_here(self):
        rc, st = self.run_("pi")
        g = self.grades(st)
        self.assertEqual(g["84.dec2"], cc.SKIP)
        self.assertEqual(g["85.pi"], cc.SKIP if not (cc.ROOT / "tools" / "auto_drive.py").exists() else cc.LOOK)
        self.assertEqual(self.car.calls, ["cloud status", "cloud pending --json"])

    def test_dec2_pending(self):
        (self.vdir / "scans").mkdir()
        (self.vdir / "scans" / f"scan_{cc.DEC2}_1830.json").write_text("{}")
        (self.vdir / "logs" / f"{cc.DEC2}_test_drive_1840.csv").write_text("t_s\n0\n")
        self.car.dec2 = True
        rc, st = self.run_("pi")
        g = self.grades(st)
        self.assertEqual(g["84.dec2"], cc.LOOK)
        self.assertEqual(g["84.upload"], cc.LOOK)
        self.assertIn("cloud sync", st["items"]["84.upload"]["reason"])
        self.assertIn("pending (new)", " ".join(st["items"]["84.dec2"]["evidence"]))

    def test_dec2_uploaded(self):
        (self.vdir / "scans").mkdir()
        rels = [f"scans/scan_{cc.DEC2}_1830.json", f"logs/{cc.DEC2}_test_drive_1840.csv"]
        self.upload(rels)
        rc, st = self.run_("pi")
        self.assertEqual(self.grades(st)["84.upload"], cc.PASS)

    def upload(self, rels):
        for r in rels:
            (self.vdir / r).write_text("x")
        self.car.dec2, self.car.dec2_pending = True, False

    def test_dec2_partial_is_not_a_pass(self):
        """Round 4 #1: only the Dec 2 scan here (no drive log): needs a look, naming what's missing."""
        (self.vdir / "scans").mkdir()
        self.upload([f"scans/scan_{cc.DEC2}_1830.json"])
        rc, st = self.run_("pi")
        r = st["items"]["84.upload"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn(f"no {cc.DEC2} drive log here: check on the Pi", r["reason"])
        self.assertIn("drive log", st["items"]["84.dec2"]["reason"])

    def test_dec2_changed_since_push(self):
        """`cloud pending` lists the file as changed (the repo has an older copy)."""
        (self.vdir / "scans").mkdir()
        rel = f"scans/scan_{cc.DEC2}_1830.json"
        self.upload([rel, f"logs/{cc.DEC2}_test_drive_1840.csv"])
        self.car.cplan = lambda args: (3, json.dumps({"target": self.vdir.name, "rel": rel, "reason": "changed"})
                                       + "\n" + json.dumps({"done": True, "pending": 1}) + "\n")
        rc, st = self.run_("pi")
        r = st["items"]["84.upload"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn(f"{rel} (pending (changed))", r["reason"])

    def test_dec2_skipped_by_plan(self):
        """Round 4 #2: a file `cloud pending` calls too big is never pushed: copy by hand."""
        (self.vdir / "scans").mkdir()
        log = f"logs/{cc.DEC2}_test_drive_1840.csv"
        self.upload([f"scans/scan_{cc.DEC2}_1830.json", log])
        self.car.plan_skip = [log]
        rc, st = self.run_("pi")
        r = st["items"]["84.upload"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn(f"{log} (over 10 MB: copy by hand)", r["reason"])
        self.assertNotIn("scan_", r["reason"].split("not done:")[1])


class WholePass(Base):
    def test_full_pass_report_and_state(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, st = self.run_()
        self.assertEqual(rc, 0)
        md = self.vdir / st["report"]
        self.assertEqual(md.name, f"{DAY}_car-checks.md")
        text = md.read_text()
        for h in ("## #78", "## #79", "## #80", "## #81", "## #82", "## #83", "## #84", "## #85", "## #86"):
            self.assertIn(h, text)
        self.assertNotIn(VIN, text)
        js = json.loads(md.with_suffix(".json").read_text())
        self.assertEqual(js["issues"]["81"]["items"]["81.answer"]["grade"], cc.PASS)
        outs = sorted((self.vdir / "logs" / "car_checks" / DAY).glob("*.txt"))
        self.assertEqual(len(outs), len(self.car.calls))
        self.assertTrue(all(v["status"] == "done" for v in st["phases"].values()))
        self.assertNoUnsafeCalls()
        # every check in scope got a grade
        self.assertEqual(set(st["items"]), {i[0] for i in cc.ITEMS})

    def test_resume_after_replug_skips_done_steps(self):
        self.car.modules_restored = False
        rc, _ = self.run_("keyon")
        self.assertEqual(rc, 2)
        self.car.modules_restored = True
        n = len(self.car.calls)
        self.said.clear()
        rc, st = self.run_("keyon", resume=True)
        self.assertEqual(rc, 0)
        again = self.car.calls[n:]
        self.assertNotIn("module discover", again)
        # #100: a resume reads RPM before phase A says anything, and the gate reads it again after probe
        self.assertEqual(again, ["obd_tool raw 010C 0105", "obd_tool probe", "obd_tool raw 010C 0105",
                                 "obd_tool scan", "obd_tool scan --modules", "obd_tool scan"])
        self.assertEqual(self.said, ["Phase A. Scanning, engine off."])   # engine off: an informational cue only
        self.assertEqual(self.grades(st)["80.restored"], cc.PASS)

    def test_new_run_keeps_unfinished_state(self):
        self.car.modules_restored = False
        self.run_("keyon")
        state = self.vdir / "logs" / cc.STATE_NAME
        old = json.loads(state.read_text())
        old["date"] = "2026-12-01"                 # an earlier day's unfinished pass: kept, a new one starts
        state.write_text(json.dumps(old))
        self.car.modules_restored = True
        rc, st = self.run_("keyon")
        self.assertEqual(rc, 0)
        self.assertEqual(st["date"], DAY)
        self.assertEqual(len(list((self.vdir / "logs").glob(".car_checks_*.json"))), 1)

    def test_status_and_list_run(self):
        self.run_("pi")
        cc.cmd_status(self.vdir)
        cc.cmd_list(self.vdir)
        cc.cmd_report(self.vdir)


class NoTerminal(Base):
    """#1: Claude from chat or the Pi has no terminal: never wait on input()."""

    def test_drive_is_two_commands(self):
        rc, st = self.run_(interactive=False, phase=None, only={86, 84})
        self.assertEqual(rc, 0)
        self.assertEqual(self.asked, [])
        self.assertEqual(st["phases"]["drive"]["status"], "driving")
        self.assertIn("car_checks parked", st["phases"]["drive"]["reason"])
        self.assertTrue(any(x.startswith("Logging. Drive when ready; the 15 minutes start when the car moves. ")
                            and x.endswith(" Then park and run car checks parked.") for x in self.said), self.said)
        self.assertEqual(self.car.calls[-1], "drive start")
        self.assertNotIn("cloud pending --json", self.car.calls)     # nothing after the drive starts
        rc, st = self.run_(interactive=False, resume=True)  # a resume while driving keeps driving
        self.assertEqual(rc, 0)
        self.assertNotIn("drive stop", self.car.calls)
        rc, st = self.run_(interactive=False, parked=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls[-3:], ["drive stop", "cloud status", "cloud pending --json"])
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)
        self.assertEqual(st["phases"]["drive"]["status"], "done")

    def test_main_no_prompt(self):
        rc = cc.main(["run", "--phase", "drive", "--no-prompt"], vehicle_dir=self.vdir, runner=self.car,
                     ask=self.ask, say=self.said.append, today=DAY, drive_live=lambda st: not st.get("stopped"))
        self.assertEqual(rc, 0)
        self.assertEqual(self.asked, [])
        rc = cc.main(["parked", "--no-prompt"], vehicle_dir=self.vdir, runner=self.car, ask=self.ask,
                     say=self.said.append, today=DAY, drive_live=lambda st: not st.get("stopped"))
        self.assertEqual(rc, 0)
        self.assertIn("drive stop", self.car.calls)

    def test_parked_without_a_pass(self):
        rc = cc.main(["parked"], vehicle_dir=self.vdir, runner=self.car, ask=self.ask, say=self.said.append,
                     today=DAY)
        self.assertEqual(rc, 2)
        self.assertEqual(self.car.calls, [])

    def test_engine_running_in_phase_a_halts(self):
        self.car.rpm = [780]
        rc, st = self.run_("keyon", interactive=False)
        self.assertEqual(rc, 2)
        self.assertEqual(self.asked, [])
        self.assertIn("engine OFF", st["phases"]["keyon"]["reason"])
        self.assertIn("car_checks run --resume --phase warm", st["phases"]["keyon"]["reason"])
        self.assertNotIn("module discover", self.car.calls)

    def test_eof_at_ready_prompt_halts_cleanly(self):
        self.answers = [EOFError()]
        rc, st = self.run_("drive")
        self.assertEqual(rc, 2)
        self.assertIn("--no-prompt", st["phases"]["drive"]["reason"])
        self.assertNotIn("drive start", self.car.calls)

    def test_eof_while_driving_keeps_the_drive(self):
        self.answers = ["", EOFError()]
        rc, st = self.run_("drive")
        self.assertEqual(rc, 0)
        self.assertEqual(st["phases"]["drive"]["status"], "driving")
        self.assertNotIn("drive stop", self.car.calls)
        rc, st = self.run_(parked=True)
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)


class CtrlCInDriveStart(Base):
    """#2: Ctrl-C while `drive start` is starting the logger and watcher."""

    def test_stops_the_half_started_drive(self):
        orig = self.car.dstart

        def dstart(args):
            orig(args)               # .drive.json written, logger spawned
            raise KeyboardInterrupt
        self.car.dstart = dstart
        self.answers = [""]
        rc, st = self.run_("drive")
        self.assertEqual(rc, 130)
        self.assertEqual(self.car.calls[-1], "drive stop")
        self.assertTrue(json.loads((self.vdir / "logs" / ".drive.json").read_text()).get("stopped"))
        self.car.dstart = orig
        n = len(self.car.calls)
        rc, st = self.run_("drive", resume=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls[n:], [])
        self.assertEqual(st["phases"]["drive"]["status"], "done")

    def test_stops_own_drive_even_when_not_seen_running(self):
        orig = self.car.dstart

        def dstart(args):
            orig(args)
            raise KeyboardInterrupt
        self.car.dstart = dstart
        self.answers = [""]
        s = cc.Session(self.vdir, runner=self.car, ask=self.ask, say=self.said.append, today=DAY,
                       interactive=True, drive_live=lambda st: False)   # its processes can't be seen
        self.assertEqual(s.run(phase="drive"), 130)
        self.assertEqual(self.car.calls[-1], "drive stop")   # still this pass's unstopped drive: stopped anyway
        n = len(self.car.calls)
        rc, st = self.run_("drive", resume=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls[n:], [])
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)

    def test_someone_elses_drive_is_not_stopped(self):
        (self.vdir / "logs" / ".drive.json").write_text(json.dumps(
            {"started": "2026-01-01 08:00:00", "log": "logs/x.csv", "log_pid": 7}))
        s = self.session()
        s.state = s.new_state()
        s.ctx["drive_t0"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        s.ctx["drive_running"] = True
        self.assertIsNone(s.own_drive())
        self.assertTrue(s.drive_busy())


class ResumeSameReport(Base):
    """#3: --resume, with or without --phase, re-runs skipped or unfinished phases in the same pass."""

    def test_cold_engine_then_resume_warm_keeps_phase_a(self):
        self.car.rpm, self.car.coolant = [0, 0, 750], [40]
        rc, st = self.run_(interactive=False)
        self.assertEqual(rc, 2)
        self.assertEqual(st["phases"]["warm"]["status"], "stopped")
        report = st["report"]
        self.car.coolant = [90]
        rc, st = self.run_("warm", resume=True, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(st["phases"]["warm"]["status"], "done")
        self.assertEqual(st["phases"]["keyon"]["status"], "done")
        self.assertEqual(st["report"], report)
        self.assertEqual(self.grades(st)["79.discover"], cc.PASS)
        self.assertEqual(self.grades(st)["78.read"], cc.PASS)
        self.assertEqual(len(list((self.vdir / "reports").glob("*_car-checks*.md"))), 1)

    def test_skipped_drive_runs_on_resume(self):
        self.answers = ["skip"]
        rc, st = self.run_("drive")
        self.assertEqual(st["phases"]["drive"]["status"], "skipped")
        self.answers = ["", ""]
        rc, st = self.run_(resume=True, only=None, phase="drive")
        self.assertEqual(st["phases"]["drive"]["status"], "done")
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)


class NotReadNeverPasses(Base):
    """#6: a listed module that wasn't read is not a pass."""

    def test_all_rows_not_read(self):
        self.car.mod_result = "no_answer"
        rc, st = self.run_("keyon")
        g = self.grades(st)
        self.assertEqual(g["80.listed"], cc.FAIL)
        self.assertIn("not read", st["items"]["80.listed"]["reason"])
        self.assertEqual(g["81.codes"], cc.FAIL)

    def test_module_read_error(self):
        self.car.mc_error = "CAN ERROR"
        rc, st = self.run_("keyon")
        g = self.grades(st)
        self.assertEqual(g["80.listed"], cc.FAIL)
        self.assertEqual(g["81.codes"], cc.FAIL)
        self.assertIn("CAN ERROR", st["items"]["80.listed"]["reason"])

    def test_probe_with_nothing_answered(self):
        self.car.rpm = [750]
        self.car.probe_ok = set()
        rc, st = self.run_("warm")
        self.assertEqual(self.grades(st)["78.probe"], cc.FAIL)


class DriveNotOrphaned(Base):
    """Round 2 #1: a plain `run` while this pass's drive logs must not archive (orphan) that pass."""

    def start_drive(self):
        rc, st = self.run_("drive", interactive=False)
        self.assertEqual(st["phases"]["drive"]["status"], "driving")
        return st

    def test_plain_run_during_drive_continues_the_pass(self):
        first = self.start_drive()
        rc, st = self.run_("pi", interactive=False)          # Claude does phase D while the owner drives
        self.assertEqual(rc, 0)
        self.assertEqual(st["started"], first["started"])
        self.assertFalse(list((self.vdir / "logs").glob(".car_checks_*.json")))
        self.assertEqual(st["phases"]["pi"]["status"], "done")
        rc, st = self.run_(interactive=False)                # a full plain run: still driving, nothing archived
        self.assertEqual(rc, 0)
        self.assertEqual(st["phases"]["drive"]["status"], "driving")
        self.assertNotIn("drive stop", self.car.calls)
        self.assertFalse(list((self.vdir / "logs").glob(".car_checks_*.json")))
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)

    def test_parked_finds_an_archived_pass(self):
        first = self.start_drive()
        state = self.vdir / "logs" / cc.STATE_NAME
        state.rename(state.with_name(".car_checks_old.json"))      # archived by an older version, say
        (self.vdir / "logs" / cc.STATE_NAME).write_text(json.dumps(dict(
            first, started="2026-12-03 12:00", context={}, phases={"keyon": {"status": "stopped"}})))
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(st["started"], first["started"])
        self.assertEqual(self.car.calls.count("drive stop"), 1)
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)
        self.assertEqual(len(list((self.vdir / "logs").glob(".car_checks_*.json"))), 1)   # the other pass, kept


class DriveStopConfirmed(Base):
    """Round 2 #2: 86.drive passes only after a real stop and a log covering the drive."""

    def test_dead_logger_still_gets_drive_stop(self):
        self.run_("drive", interactive=False)
        s = self.session(interactive=False)
        s.drive_live = lambda st: False          # power cut: none of the drive's processes are left
        self.assertEqual(s.run(parked=True), 0)
        self.assertEqual(self.car.calls[-3], "drive stop")
        self.assertEqual(self.grades(s.state)["86.drive"], cc.PASS)

    def test_failed_stop_needs_a_look(self):
        self.run_("drive", interactive=False)
        self.car.stop_rc = 1
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(self.grades(st)["86.drive"], cc.LOOK)
        self.assertIn("didn't confirm the stop", st["items"]["86.drive"]["reason"])

    def test_log_shorter_than_the_drive_needs_a_look(self):
        self.run_("drive", interactive=False)
        self.car.wall_s = 1800                   # 30 min drive, 15 min of log
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(self.grades(st)["86.drive"], cc.LOOK)
        self.assertIn("stopped early", st["items"]["86.drive"]["reason"])


class DriveClock(Base):
    """#99: logging may start long before the drive (parked at idle) and run on after parking; the 15 minutes are
    drive time from the log, first moving row (speed > 0) to the last, traffic stops included, never time since
    `drive start` or parked idle before or after."""

    def test_20_min_idle_then_3_min_drive_is_short(self):
        """The Dec 5 case, no terminal: 20 min parked at idle, then 3 min of driving = 3 min, not 23."""
        self.car.idle_s, self.car.drive_s = 1200, 1380
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn("drive was 3.0 min from the first move at ", r["reason"])
        self.assertIn(" to the last (3.0 moving; logging ran 23.0 min, 20.0 of it parked before or after)",
                      r["reason"])
        self.assertTrue(any("driving 3.0 min since the car first moved" in e for e in r["evidence"]))
        self.assertEqual(st["items"]["86.rate"]["grade"], cc.LOOK)
        clk = st["context"]["drive_clock"]
        self.assertEqual((clk["first_moving_t_s"], clk["moving_s"], clk["logging_before_drive_s"]),
                         (1200.0, 180.0, 1200.0))

    def test_20_min_idle_then_16_min_drive_passes_on_drive_time(self):
        self.car.idle_s, self.car.drive_s = 1200, 1200 + 960
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)
        self.assertIn("drove 16.0 min from the first move at ", st["items"]["86.drive"]["reason"])
        self.assertIn(" to the last (16.0 moving)", st["items"]["86.drive"]["reason"])

    def test_15_min_drive_with_4_min_of_stops_passes(self):
        """15 min from the first move to the last, 4 of them stopped at two 2-min lights (11 moving), after 10 min
        of parked idle: passes on drive time (stops under 3 min count); moving time is shown, not graded."""
        self.car.idle_s, self.car.drive_s = 600, 600 + 900
        self.car.stops = [(300, 420), (540, 660)]   # seconds after the first move
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.PASS, r["reason"])
        self.assertIn("drove 15.0 min from the first move at ", r["reason"])
        self.assertIn(" to the last (11.0 moving)", r["reason"])
        clk = st["context"]["drive_clock"]
        self.assertEqual((clk["drive_s"], clk["moving_s"], clk["logging_before_drive_s"]), (900.0, 660.0, 600.0))

    def test_drive_start_gets_the_15_min_cue(self):
        """car_checks asks drive start for the spoken "15 minutes driven" cue and says "Logging" itself, so the
        watcher's own "Logging. Drive when ready." is off on both paths."""
        self.answers = ["", ""]
        self.run_("drive")
        self.assertEqual(self.car.drive_start_args, [["--drive-cue", "15", "--no-ready-cue"]])

    def test_no_terminal_drive_has_only_car_checks_ready_cue(self):
        self.run_("drive", interactive=False)
        self.assertEqual(self.car.drive_start_args, [["--drive-cue", "15", "--no-ready-cue"]])
        self.assertEqual(sum(x.startswith("Logging.") for x in self.said), 1, self.said)

    def test_parked_enter_while_the_log_still_moves_is_asked_again(self):
        """An Enter while the log's last speed is above 0 never stops the drive: "Still moving", asked again; the
        drive stops only at an Enter once the log shows speed 0."""
        self.car.idle_s, self.car.drive_s = 60, 60 + 960
        rows = int(self.car.drive_rate * self.car.drive_s) + 1
        orig = self.car.dstart

        def dstart(args):
            r = orig(args)
            self.car.drive_rows(rows)   # still driving at the first Enter: the last row is moving
            return r
        self.car.dstart = dstart
        self.auto_drive = False
        asks = []

        def ask(prompt):
            asks.append(prompt)
            if len(asks) == 3:   # by the second "parked" Enter the car has stopped
                self.car.park_s = 60
                self.car.drive_rows(rows)
            return Base.ask(self, prompt)
        self.ask = ask
        rc, st = self.run_("drive")
        parked = [a for a in asks if "after you've parked" in a]
        self.assertEqual(len(parked), 2, asks)
        self.assertIn("Still moving: press Enter again once parked.", self.said)
        self.assertEqual(self.car.calls.count("drive stop"), 1)
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)

    def test_one_prompt_before_and_one_after(self):
        """Enter to start logging (still parked), then only "Press Enter after you've parked"; no "ready to drive"
        prompt and no 'p' answer."""
        self.answers = ["", ""]
        self.run_("drive")
        self.assertIn("Press Enter to start logging, car still parked", self.asked[0])
        self.assertEqual(sum("after you've parked" in a for a in self.asked), 1)
        self.assertFalse(any("ready to drive" in a.lower() for a in self.asked))

    def test_voice_off_says_time_it_yourself(self):
        self.answers = ["", ""]
        self.run_("drive")
        line = next(x for x in self.said if x.startswith("Logging."))
        self.assertIn("Voice is off: time the 15 minutes yourself, or have a passenger watch.", line)
        self.assertNotIn("hear", line)
        self.assertFalse(any("laptop" in x.lower() and "look" in x.lower() for x in self.said))

    def test_voice_on_says_you_will_hear(self):
        self.answers = ["", ""]
        with mock.patch.object(cc.Session, "voice_on", return_value=True):
            self.run_("drive")
        line = next(x for x in self.said if x.startswith("Logging."))
        self.assertIn("You'll hear when they're done.", line)

    def test_voice_on_without_a_speech_engine_says_time_it_yourself(self):
        """Voice on but nothing to speak with (platform_util finds no engine): the cue would only print, so the
        line says to time it, never "You'll hear"."""
        import platform_util as pu
        self.answers = ["", ""]
        with mock.patch.object(pu, "voice_enabled", return_value=True), \
                mock.patch.object(pu, "_pick_voice", return_value=None):
            self.run_("drive")
        line = next(x for x in self.said if x.startswith("Logging."))
        self.assertIn("Voice is off: time the 15 minutes yourself", line)
        self.assertNotIn("hear", line)

    def test_reposition_then_idle_then_short_drive_is_short(self):
        """15 s of creeping, 10 min of idle, then a 6-min drive: 6 min (the reposition doesn't start the clock)."""
        self.car.idle_s, self.car.drive_s = 615, 615 + 360
        self.car.creep = (0, 15)
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn("drive was 6.0 min from the first move", r["reason"])

    def test_4_min_stop_is_left_out_2_min_light_counts(self):
        self.car.idle_s, self.car.drive_s = 0, 1320
        self.car.stops = [(200, 320), (600, 840)]   # 2-min light (counts), 4-min stop (parked: left out)
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.PASS, r["reason"])
        self.assertIn(" to the last (16.0 moving; 4.0 min parked mid-drive left out)", r["reason"])
        clk = st["context"]["drive_clock"]
        self.assertEqual((clk["drive_s"], clk["stops_parked_s"], clk["gaps_s"]), (1080.0, 240.0, 0))

    def test_logging_gap_while_moving_is_a_gap_not_parked(self):
        """The logger lost the car for 4 min (no rows) between two moving rows: a "logging gap", left out of drive
        time and kept apart from parked stops."""
        self.car.idle_s, self.car.drive_s = 0, 1320
        orig = self.car.dstop

        def dstop(args):
            r = orig(args)
            lines = self.car.drive_csv.read_text(encoding="utf-8").splitlines(keepends=True)
            keep = [ln for ln in lines[1:] if not 600 <= float(ln.split(",")[0]) < 840]
            self.car.drive_csv.write_text(lines[0] + "".join(keep), encoding="utf-8")
            return r
        self.car.dstop = dstop
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        r = st["items"]["86.drive"]
        self.assertIn("; 4.0 min logging gap left out", r["reason"])
        self.assertNotIn("parked mid-drive", r["reason"])
        clk = st["context"]["drive_clock"]
        self.assertEqual((clk["drive_s"], clk["stops_parked_s"], clk["gaps_s"]), (1079.5, 0, 240.5))   # last row before the gap at 599.5 s

    def test_idling_after_parking_is_not_drive_time(self):
        """3 min of driving, then 13 min parked with the logger still running: 3 min, not 16."""
        self.car.idle_s, self.car.drive_s, self.car.park_s = 0, 960, 780
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(self.grades(st)["86.drive"], cc.LOOK)
        self.assertIn("drive was 3.0 min from the first move", st["items"]["86.drive"]["reason"])
        clk = st["context"]["drive_clock"]
        self.assertEqual((clk["drive_s"], clk["logging_after_drive_s"]), (180.0, 780.0))

    def test_never_moved_is_not_a_drive(self):
        """Speed 0 the whole time: the drive clock never started, whatever the logging time."""
        self.car.idle_s, self.car.drive_s = 10 ** 6, 1800
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(self.grades(st)["86.drive"], cc.LOOK)
        self.assertIn("the car never drove in the log (no movement of 20 s or more in 30.0 min of logging)",
                      st["items"]["86.drive"]["reason"])

    def test_parked_enter_after_30_min_idle_without_moving_is_not_a_drive(self):
        """Logging started, the car idled 30 min and never moved, then the parked Enter: "hasn't driven yet",
        asked again; `stop` ends it with no drive."""
        self.car.idle_s, self.car.drive_s = 10 ** 6, 1800
        self.answers = ["", "", "stop"]
        rc, st = self.run_("drive")
        self.assertIn("The car hasn't driven yet. Drive first, or type stop to end without a drive.", self.said)
        self.assertEqual(sum("after you've parked" in a for a in self.asked), 2, self.asked)
        self.assertEqual(self.car.calls.count("drive stop"), 1)
        self.assertNotIn("driving_at", st["context"])
        self.assertEqual(self.grades(st)["86.drive"], cc.LOOK)
        self.assertIn("the car never drove", st["items"]["86.drive"]["reason"])

    def test_clock_starts_at_the_first_move_not_at_an_enter(self):
        """Enter to start logging, then 20 min parked idle, then 16 min of driving: the clock starts at the first
        sustained movement; nothing the owner pressed moves it."""
        self.car.idle_s, self.car.drive_s = 1200, 1200 + 960
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)
        self.assertIn("drove 16.0 min from the first move at ", st["items"]["86.drive"]["reason"])
        clk = st["context"]["drive_clock"]
        self.assertEqual((clk["first_moving_t_s"], clk["logging_before_drive_s"], clk["drive_s"]),
                         (1200.0, 1200.0, 960.0))

    def test_no_speed_column_is_never_a_pass(self):
        self.car.idle_s = None
        self.run_("drive", interactive=False)
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(self.grades(st)["86.drive"], cc.LOOK)
        self.assertIn("can't tell when the drive began", st["items"]["86.drive"]["reason"])

    def test_enter_before_any_movement_does_not_stop_the_drive(self):
        """An Enter right after drive start (car still parked, never moved) is asked again; the owner then drives
        and parks, and the next Enter stops the drive once."""
        self.auto_drive = False
        asks = []

        def ask(prompt):
            asks.append(prompt)
            if sum("after you've parked" in a for a in asks) == 2:   # drove and parked before the second Enter
                self.car.park_s = 60
                self.car.drive_rows(int(self.car.drive_rate * self.car.drive_s) + 1)
            return Base.ask(self, prompt)
        self.ask = ask
        self.car.idle_s, self.car.drive_s = 60, 60 + 960
        rc, st = self.run_("drive")
        self.assertIn("The car hasn't driven yet. Drive first, or type stop to end without a drive.", self.said)
        self.assertIn("(or type stop)", [a for a in asks if "after you've parked" in a][1])
        self.assertEqual(self.car.calls.count("drive stop"), 1)
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)

    def test_stop_typed_while_still_moving_ends_the_drive(self):
        """`stop` at a re-ask ends it even while the live log still shows movement."""
        self.auto_drive = False
        self.car.idle_s, self.car.drive_s = 60, 60 + 960
        orig = self.car.dstart

        def dstart(args):
            r = orig(args)
            self.car.drive_rows(int(self.car.drive_rate * self.car.drive_s) + 1)   # last row moving, fresh
            return r
        self.car.dstart = dstart
        self.answers = ["", "", "stop"]
        self.run_("drive")
        self.assertIn("Still moving: press Enter again once parked.", self.said)
        self.assertEqual(sum("after you've parked" in a for a in self.asked), 2, self.asked)
        self.assertEqual(self.car.calls.count("drive stop"), 1)

    def test_stale_log_on_a_moving_row_stops_once(self):
        """The logger stopped mid-move (adapter knocked loose): the last row is moving but the file is old. One
        Enter says when and how fast the log stopped, and stops the drive once; no loop."""
        self.auto_drive = False
        self.car.idle_s, self.car.drive_s = 60, 60 + 960
        orig = self.car.dstart

        def dstart(args):
            r = orig(args)
            self.car.drive_rows(int(self.car.drive_rate * self.car.drive_s) + 1)
            old = time.time() - 120
            os.utime(self.car.drive_csv, (old, old))   # nothing written for 2 min
            return r
        self.car.dstart = dstart
        self.answers = ["", ""]
        self.run_("drive")
        msg = [x for x in self.said if x.startswith("The log stopped at ")]
        self.assertEqual(len(msg), 1, self.said)
        self.assertRegex(msg[0], r"^The log stopped at \d\d:\d\d at 30 mph; stopping now\.$")
        self.assertNotIn("Still moving: press Enter again once parked.", self.said)
        self.assertEqual(sum("after you've parked" in a for a in self.asked), 1, self.asked)
        self.assertEqual(self.car.calls.count("drive stop"), 1)

    def test_interactive_asks_only_parked_after_drive_start(self):
        """The terminal path: Enter to start logging (car still parked), drive start, then only "after you've
        parked". Nobody is asked to touch the laptop while the car moves."""
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        self.assertEqual(len(self.asked), 2, self.asked)
        self.assertIn("Press Enter to start logging, car still parked", self.asked[0])
        self.assertIn("after you've parked", self.asked[1])
        self.assertFalse(any("pull away" in a for a in self.asked + self.said))
        self.assertTrue(self.said[0].startswith("Logging. Drive when ready; the 15 minutes start when the car "
                                                "moves. "), self.said)
        self.assertTrue(self.said[0].endswith(" Then park and press Enter."), self.said)
        self.assertEqual(self.grades(st)["86.drive"], cc.PASS)


class Round5(Base):
    """Round 5: short drives, hand stops and a code watch that was off without a _codewatch_off file."""

    def test_short_drive_needs_a_look(self):
        self.car.write_csv(self.vdir / "logs" / "2026-11-30_test_drive_0900.csv", 1300, 2.0)
        self.car.drive_s = 120
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        for k in ("86.drive", "86.rate"):
            self.assertEqual(st["items"][k]["grade"], cc.LOOK, k)
            self.assertIn("drive was 2.0 min from the first move", st["items"][k]["reason"])
            self.assertIn(" to the last (2.0 moving), the check needs 15+; drive again", st["items"][k]["reason"])

    def test_hand_stop_is_never_a_pass(self):
        self.run_("drive", interactive=False)
        self.car.stop_log = "left alone (PID 4242 can't be confirmed as this drive's; if it is, stop it by hand)"
        self.car(["drive", "stop"])                 # the owner, by hand: car_checks never sees this output
        rc, st = self.run_(parked=True, interactive=False)
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn("stopped by hand: check that `drive stop` said `log stopped`", r["reason"])
        self.assertEqual(self.car.calls.count("drive stop"), 1)   # only the owner's: car_checks didn't stop it

    def test_log_written_after_the_stop(self):
        self.run_("drive", interactive=False)
        self.car(["drive", "stop"])
        st = json.loads((self.vdir / "logs" / ".drive.json").read_text())
        stop = dt.datetime.strptime(st["stopped"], "%Y-%m-%d %H:%M:%S").timestamp()
        os.utime(self.car.drive_csv, (stop + 60, stop + 60))
        rc, st = self.run_(parked=True, interactive=False)
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn("logger still running?", r["reason"])
        self.assertIn("60 s after the stop", " ".join(r["evidence"]))

    def test_no_dtc_columns_means_code_watch_off(self):
        self.car.drive_cols = []
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        for k in ("86.no_old", "86.captures"):
            r = st["items"][k]
            self.assertEqual(r["grade"], cc.LOOK, k)
            self.assertIn("code watch wasn't on for the whole drive", r["reason"])
            self.assertTrue(any("no dtc_count, dtc_mil column" in e for e in r["evidence"]))

    def test_logger_said_captures_off(self):
        self.car.logger_out = ("Logging 12 PIDs\nECU doesn't report PID 01: no new-code captures this drive.\n")
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        for k in ("86.no_old", "86.captures"):
            r = st["items"][k]
            self.assertEqual(r["grade"], cc.LOOK, k)
            self.assertIn("code watch wasn't on for the whole drive", r["reason"])
            self.assertTrue(any("no new-code captures this drive" in e for e in r["evidence"]))

    def test_logger_captures_off_mid_drive(self):
        self.car.logger_out = "Logging 12 PIDs\n\ncaptures off: OSError: adapter gone\n"
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        self.assertEqual(self.grades(st)["86.captures"], cc.LOOK)
        self.assertTrue(any("captures off: OSError" in e for e in st["items"]["86.no_old"]["evidence"]))

    def test_normal_drive_still_passes(self):
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        g = self.grades(st)
        self.assertEqual(g["86.drive"], cc.PASS)
        self.assertEqual(g["86.no_old"], cc.PASS)


class Round6(Base):
    """Round 6: a logger that died or was forced is not a clean drive; Ctrl-C in `drive stop` keeps the drive."""

    def drive(self):
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        return st["items"]

    def assert_watch_cut(self, it):
        for k in ("86.no_old", "86.captures"):
            self.assertEqual(it[k]["grade"], cc.LOOK, k)
            self.assertIn("code watch wasn't on for the whole drive", it[k]["reason"])
            self.assertNotIn("while the code watch was on", it[k]["reason"])

    def test_logger_already_stopped(self):
        self.car.stop_log = "already stopped"
        it = self.drive()
        self.assertEqual(it["86.drive"]["grade"], cc.LOOK)
        self.assertIn("the logger exited on its own before the stop", it["86.drive"]["reason"])
        self.assert_watch_cut(it)

    def test_logger_forced(self):
        self.car.stop_log = "forced"
        it = self.drive()
        self.assertEqual(it["86.drive"]["grade"], cc.LOOK)
        self.assertIn("had to be forced to stop", it["86.drive"]["reason"])
        self.assert_watch_cut(it)

    def test_logger_traceback(self):
        self.car.logger_out = ("Logging 12 PIDs\nTraceback (most recent call last):\n  File \"obd_log.py\"\n"
                               "serial.serialutil.SerialException: device disconnected\n")
        it = self.drive()
        self.assertEqual(it["86.drive"]["grade"], cc.LOOK)
        self.assertIn("logger crashed: serial.serialutil.SerialException: device disconnected",
                      it["86.drive"]["reason"])
        self.assert_watch_cut(it)
        self.assertTrue(any("logger crashed" in e for e in it["86.no_old"]["evidence"]))

    def test_stop_result_parsing(self):
        self.assertEqual(cc.stop_left_running("Drive x stopped: log already stopped, watch stopped"),
                         "already stopped")
        self.assertEqual(cc.stop_left_running("Drive x stopped: log forced, watch stopped"), "forced")
        self.assertEqual(cc.stop_left_running("Drive x stopped: log left alone (PID 9 can't be confirmed; if it "
                                              "is, stop it by hand), watch stopped")[:10], "left alone")

    def test_ctrlc_during_drive_stop_keeps_the_drive(self):
        real = self.car.dstop

        def dstop(args):
            real(args)                     # .drive.json marked stopped, then Ctrl-C reaches car_checks
            raise KeyboardInterrupt
        self.car.dstop = dstop
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        self.assertEqual(rc, 130)
        self.assertTrue(st["context"]["drive_ungraded"])
        self.car.dstop = real
        n = self.car.calls.count("drive start")
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls.count("drive start"), n)    # no new drive
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn("stopped by hand", r["reason"])

    def test_ctrlc_during_drive_stop_then_resume(self):
        real = self.car.dstop

        def dstop(args):
            real(args)
            raise KeyboardInterrupt
        self.car.dstop = dstop
        self.answers = ["", ""]
        self.run_("drive")
        self.car.dstop = real
        self.answers = ["skip"]
        asked = len(self.asked)
        rc, st = self.run_("drive", resume=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("Ready to drive", " ".join(self.asked[asked:]))
        self.assertEqual(st["items"]["86.drive"]["grade"], cc.LOOK)


class Round7(Base):
    """Round 7: "captures limited" isn't a clean code watch; --resume --only N keeps the whole report."""

    def test_captures_limited(self):
        self.car.logger_out = ("Logging 12 PIDs\ncaptures limited: start codes unreadable (stored); codes that "
                               "appear before they're read count as start codes; re-reading every 30 s\n")
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        for k in ("86.no_old", "86.captures"):
            r = st["items"][k]
            self.assertEqual(r["grade"], cc.LOOK, k)
            self.assertIn("code watch limited: start codes were unreadable", r["reason"])
            self.assertNotIn("while the code watch was on", r["reason"])
            self.assertTrue(any("captures limited: start codes unreadable" in e for e in r["evidence"]))

    def test_resume_only_keeps_the_whole_report(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, st = self.run_()
        rep = (self.vdir / st["report"]).with_suffix(".json")
        before = sorted(json.loads(rep.read_text())["issues"])
        self.assertIn("86", before)
        self.car.rpm = [750]
        rc, st = self.run_("warm", resume=True, only={82})
        js = json.loads(rep.read_text())
        self.assertEqual(sorted(js["issues"]), before)
        md = (self.vdir / st["report"]).read_text()
        for n in ("#79", "#84", "#86"):
            self.assertIn(n, md)


class Redo(Base):
    """--redo re-opens a finished phase (or one item's steps) of the pass, re-grading just those items."""

    def full_pass(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, st = self.run_()
        self.assertEqual(rc, 0)
        return st

    def test_redo_warm_for_82(self):
        self.car.stopped_early = "no reply from the PCM 3 times in a row"
        st = self.full_pass()
        self.assertEqual(st["items"]["82.rate"]["grade"], cc.LOOK)
        self.assertIn(f"./diag {self.vdir.name} car_checks run --resume --redo warm --only 82",
                      st["items"]["82.rate"]["reason"])
        self.assertIn("--redo warm --only 82", st["items"]["82.columns"]["reason"])
        before = {k: dict(v) for k, v in st["items"].items()}
        rep = (self.vdir / st["report"]).with_suffix(".json")
        issues = sorted(json.loads(rep.read_text())["issues"])
        self.car.stopped_early = None
        self.car.rpm = [750]
        n = len(self.car.calls)
        rc, st = self.run_(redo="warm", only={82})
        self.assertEqual(rc, 0)
        new = self.car.calls[n:]
        self.assertTrue(any("warm_idle_82on" in c for c in new))
        self.assertFalse(any(c.startswith(("module read", "cat_temp", "drive", "cloud")) for c in new), new)
        changed = {k for k in st["items"] if st["items"][k] != before.get(k)}
        self.assertTrue(changed and all(k.startswith("82.") for k in changed), changed)
        self.assertEqual(st["items"]["82.rate"]["grade"], cc.PASS)
        self.assertEqual(st["items"]["82.columns"]["grade"], cc.PASS)
        self.assertEqual(set(st["items"]), set(before))
        self.assertEqual(sorted(json.loads(rep.read_text())["issues"]), issues)

    def test_redo_by_item_id(self):
        self.full_pass()
        self.car.rpm = [750]
        n = len(self.car.calls)
        rc, st = self.run_(redo="82.columns")
        self.assertEqual(rc, 0)
        self.assertFalse(any(c.startswith("module read") for c in self.car.calls[n:]))
        self.assertTrue(any("warm_idle_82on" in c for c in self.car.calls[n:]))

    def test_redo_short_drive(self):
        self.car.drive_s = 120
        st = self.full_pass()
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn(f"./diag {self.vdir.name} car_checks run --resume --redo drive --only 86", r["reason"])
        keep = {k: v for k, v in st["items"].items() if not k.startswith("86.")}
        self.car.drive_s = 1000
        self.answers = ["", ""]
        n = self.car.calls.count("drive start")
        self.age_logs()
        rc, st = self.run_(redo="drive")
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls.count("drive start"), n + 1)
        self.assertEqual(st["items"]["86.drive"]["grade"], cc.PASS)
        self.assertEqual({k: v for k, v in st["items"].items() if not k.startswith("86.")}, keep)

    def test_redo_drive_no_prompt_then_parked(self):
        self.car.drive_s = 120
        self.full_pass()
        self.car.drive_s = 1000
        self.age_logs()
        rc, st = self.run_(redo="drive", interactive=False)
        self.assertEqual(rc, 0)
        self.assertTrue(st["context"]["drive_running"])
        # a second redo while this drive is ungraded must not start another drive
        n = self.car.calls.count("drive start")
        with self.assertRaises(cc.Stop) as e:
            self.run_(redo="drive", interactive=False)
        self.assertIn("car_checks parked", str(e.exception))
        self.assertEqual(self.car.calls.count("drive start"), n)
        rc, st = self.run_(parked=True, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(st["items"]["86.drive"]["grade"], cc.PASS)

    def test_redo_without_a_pass(self):
        with self.assertRaises(cc.Stop) as e:
            self.run_(redo="warm", only={82})
        self.assertIn("no saved car checks pass to redo", str(e.exception))
        self.assertEqual(self.car.calls, [])

    def test_redo_main_without_a_pass(self):
        (self.vdir / "profile.md").write_text("VIN: XXXXXXXXXXX123456\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cc.main(["run", "--resume", "--redo", "warm", "--only", "82"], vehicle_dir=self.vdir,
                         runner=self.car, ask=self.ask, say=self.said.append, today=DAY)
        self.assertEqual(rc, 2)
        self.assertIn("no saved car checks pass to redo", buf.getvalue())

    def test_redo_unknown_target(self):
        self.full_pass()
        with self.assertRaises(cc.Stop) as e:
            self.run_(redo="nonsense")
        self.assertIn("--redo takes a phase", str(e.exception))

    def test_redo_issue_not_in_phase(self):
        self.full_pass()
        with self.assertRaises(cc.Stop) as e:
            self.run_(redo="warm", only={86})
        self.assertIn("no checks for issue(s) [86]", str(e.exception))


class Round8(Base):
    """Round 8: a redone drive's rate baseline, a stray logger before a redo, redo during an ungraded drive."""

    def full_pass(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, st = self.run_(new=(self.vdir / "logs" / cc.STATE_NAME).exists())   # a second pass on purpose
        return st

    def test_redo_rate_baseline_skips_this_pass_drive(self):
        base = self.vdir / "logs" / "2026-11-30_test_drive_0900.csv"
        self.car.write_csv(base, 1300, 2.0)            # the true earlier drive, 2.0 rows/s
        self.car.drive_s = 720                          # 12 min: short for #86 but a 10+ min "baseline"
        st = self.full_pass()
        self.assertEqual(st["items"]["86.drive"]["grade"], cc.LOOK)
        self.assertEqual(st["context"]["rate_baseline"], "logs/" + base.name)
        self.car.drive_rate, self.car.drive_s = 1.5, 1000
        orig = self.car.dstart

        def dstart(args):   # the redone drive gets its own file name
            rc, out = orig(args)
            p = self.vdir / "logs" / ".drive.json"
            js = json.loads(p.read_text())
            new = f"logs/{DAY}_test_drive_1130.csv"
            os.replace(self.car.drive_csv, self.vdir / new)
            self.car.drive_csv = self.vdir / new
            js["log"] = new
            p.write_text(json.dumps(js))
            return rc, out
        self.car.dstart = dstart
        self.age_logs()
        self.answers = ["", ""]
        rc, st = self.run_(redo="drive")
        r = st["items"]["86.rate"]
        self.assertEqual(r["grade"], cc.FAIL, r)
        self.assertIn("-25.0% vs " + base.name, r["reason"])
        self.assertEqual(len(st["context"]["pass_drives"]), 2)

    def left_alone(self):
        self.car.stop_log = "left alone (PID 4242 can't be confirmed as this drive's; if it is, stop it by hand)"
        orig = self.car.dstop

        def dstop(args):   # the real drive.stop drops the PIDs from .drive.json in its finally
            rc, out = orig(args)
            p = self.vdir / "logs" / ".drive.json"
            js = json.loads(p.read_text())
            for k in ("log_pid", "watch_pid", "mic_pid"):
                js.pop(k, None)
            p.write_text(json.dumps(js))
            return rc, out
        self.car.dstop = dstop

    def test_left_running_names_the_pid_and_blocks_a_redo(self):
        self.left_alone()
        self.car.alive_pids = {4242}
        st = self.full_pass()
        r = st["items"]["86.drive"]
        self.assertEqual(r["grade"], cc.LOOK)
        self.assertIn("check `ps -p 4242`; if it's obd_log, `kill 4242`", r["reason"])
        self.assertNotIn("drive stop`), then", r["reason"])
        self.assertEqual(st["context"]["left_running_pid"], 4242)
        self.age_logs()
        n = self.car.calls.count("drive start")
        with self.assertRaises(cc.Stop) as e:
            self.run_(redo="drive")
        self.assertIn("PID 4242", str(e.exception))
        self.assertEqual(self.car.calls.count("drive start"), n)
        st = json.loads((self.vdir / "logs" / ".car_checks.json").read_text())
        self.assertIn("86.drive", st["items"])                    # nothing cleared
        self.car.alive_pids = set()                               # the owner killed it
        self.car.stop_log = "stopped"
        self.answers = ["", ""]
        rc, st = self.run_(redo="drive")
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls.count("drive start"), n + 1)

    def test_fresh_drive_log_blocks_a_redo(self):
        self.car.drive_s = 120
        self.full_pass()                                          # drive log written just now
        with self.assertRaises(cc.Stop) as e:
            self.run_(redo="drive")
        self.assertIn("a logger may still be running", str(e.exception))

    def test_redo_keyon_refused_during_ungraded_drive(self):
        self.full_pass()
        st = json.loads((self.vdir / "logs" / ".car_checks.json").read_text())
        st["context"]["drive_ungraded"] = True                    # logger died / Ctrl-C: not graded yet
        st["context"]["stored_at_start"] = {"codes": ["P0456"], "scan": "scans/x.json"}
        (self.vdir / "logs" / ".car_checks.json").write_text(json.dumps(st))
        before = (self.vdir / "logs" / ".car_checks.json").read_text()
        n = len(self.car.calls)
        for target in ("keyon", "warm", "drive"):
            with self.assertRaises(cc.Stop) as e:
                self.run_(redo=target)
            self.assertIn("car_checks parked", str(e.exception))
        self.assertEqual((self.vdir / "logs" / ".car_checks.json").read_text(), before)   # nothing cleared
        self.assertEqual(len(self.car.calls), n)

    def test_redo_keyon_keeps_stored_at_start(self):
        st = self.full_pass()
        keep = st["context"]["stored_at_start"]
        self.car.stored = ["P0456", "P0171"]
        self.car.rpm = [0]
        rc, st = self.run_(redo="keyon")
        self.assertEqual(rc, 0)
        self.assertEqual(st["context"]["stored_at_start"], keep)


class Round9(Round8):
    """Round 9: a reused PID (reboot, another program) must not block every drive; --force-drive is narrow."""

    def setUp(self):
        super().setUp()
        self.left_alone()
        self.car.alive_pids = {4242}
        st = self.full_pass()
        self.assertEqual(st["context"]["left_running_pid"], 4242)
        self.assertEqual(st["context"]["left_running_boot"], "boot-1")
        self.car.stop_log = "stopped"
        self.n = self.car.calls.count("drive start")

    def redo(self):
        self.answers = ["", ""]
        return self.run_(redo="drive")

    def saved(self):
        return json.loads((self.vdir / "logs" / ".car_checks.json").read_text())["context"]

    def test_pid_from_another_boot_does_not_block(self):
        self.car.boot = "boot-2"
        self.age_logs()
        rc, st = self.redo()
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls.count("drive start"), self.n + 1)
        self.assertNotIn("left_running_pid", st["context"])

    def test_live_pid_of_another_program_does_not_block(self):
        self.car.cmdlines = {4242: "/usr/sbin/cupsd -l"}
        self.age_logs()
        rc, st = self.redo()
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls.count("drive start"), self.n + 1)
        self.assertNotIn("left_running_pid", st["context"])

    def test_live_obd_log_pid_blocks(self):
        self.age_logs()
        with self.assertRaises(cc.Stop) as e:
            self.redo()
        self.assertIn("PID 4242, obd_log", str(e.exception))
        self.assertEqual(self.car.calls.count("drive start"), self.n)
        self.assertEqual(self.saved()["left_running_pid"], 4242)

    def test_live_obd_log_pid_blocks_even_with_force(self):
        self.age_logs()
        self.force_drive = True
        with self.assertRaises(cc.Stop):
            self.redo()
        self.assertEqual(self.car.calls.count("drive start"), self.n)

    def test_unreadable_cmdline_blocks_then_force_lets_one_drive_through(self):
        self.car.cmdlines = {4242: None}
        self.age_logs()
        with self.assertRaises(cc.Stop) as e:
            self.redo()
        msg = str(e.exception)
        self.assertIn("ps -p 4242", msg)
        self.assertIn(f"./diag {self.vdir.name} car_checks run --resume --redo drive --only 86 --force-drive", msg)
        self.assertEqual(self.car.calls.count("drive start"), self.n)
        self.force_drive = True
        rc, st = self.redo()
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls.count("drive start"), self.n + 1)

    def test_force_does_not_skip_the_fresh_log_guard(self):
        self.car.cmdlines = {4242: None}
        self.force_drive = True
        with self.assertRaises(cc.Stop) as e:       # the drive log was just written
            self.redo()
        self.assertIn("a logger may still be running", str(e.exception))
        self.assertEqual(self.car.calls.count("drive start"), self.n)

    def test_main_has_force_drive_flag(self):
        self.car.cmdlines = {4242: None}
        self.age_logs()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cc.main(["run", "--resume", "--redo", "drive", "--only", "86", "--force-drive", "--no-prompt"],
                         vehicle_dir=self.vdir, runner=self.car, ask=self.ask, say=self.said.append, today=DAY,
                         pid_alive=lambda pid: pid in self.car.alive_pids, pid_cmdline=lambda pid: None,
                         boot_id=lambda: "boot-1", drive_live=lambda st: not st.get("stopped"))
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertEqual(self.car.calls.count("drive start"), self.n + 1)


class Round10(Base):
    """Round 10: on Windows the creation time (not the image name) tells the logger from a reused PID, and the
    advice uses Windows commands."""
    full_pass = Round8.full_pass
    left_alone = Round8.left_alone

    def setUp(self):
        super().setUp()
        import drive
        from unittest import mock
        p = mock.patch.object(drive, "IS_WIN", True)
        p.start()
        self.addCleanup(p.stop)
        self.left_alone()
        orig = self.car.dstop

        def dstop(args):   # the real drive.stop also drops the ctimes from .drive.json
            rc, out = orig(args)
            q = self.vdir / "logs" / ".drive.json"
            js = json.loads(q.read_text())
            js.pop("log_ctime", None)
            q.write_text(json.dumps(js))
            return rc, out
        self.car.dstop = dstop
        self.car.alive_pids = {4242}
        self.car.cmdlines = {4242: "python.exe"}
        self.car.ctimes = {4242: self.car.log_ctime}
        st = self.full_pass()
        self.grade_text = st["items"]["86.drive"]["reason"]
        self.assertEqual(st["context"]["left_running_ctime"], self.car.log_ctime)
        self.car.stop_log = "stopped"
        self.n = self.car.calls.count("drive start")
        self.age_logs()

    def redo(self, force=False):
        self.force_drive = force
        self.answers = ["", ""]
        return self.run_(redo="drive")

    def test_grade_text_uses_windows_commands(self):
        self.assertIn('`Get-CimInstance Win32_Process -Filter "ProcessId=4242" | Select-Object CommandLine`',
                      self.grade_text)
        self.assertIn("(in PowerShell)", self.grade_text)
        self.assertIn("`taskkill /PID 4242 /T /F`", self.grade_text)
        self.assertIn(f"`.\\diag.cmd {self.vdir.name} car_checks run --resume --redo drive --only 86`",
                      self.grade_text)
        self.assertNotIn("ps -p", self.grade_text)

    def test_mismatched_ctime_does_not_block(self):
        self.car.ctimes = {4242: self.car.log_ctime + 1}          # the PID was reused by another process
        rc, st = self.redo()
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls.count("drive start"), self.n + 1)
        self.assertNotIn("left_running_pid", st["context"])

    def test_matching_ctime_blocks_with_taskkill(self):
        with self.assertRaises(cc.Stop) as e:
            self.redo(force=True)                                 # --force-drive doesn't pass a known logger
        msg = str(e.exception)
        self.assertIn("PID 4242, obd_log", msg)
        self.assertIn("`taskkill /PID 4242 /T /F`", msg)
        self.assertNotIn("kill 4242`", msg.replace("taskkill /PID 4242", ""))
        self.assertEqual(self.car.calls.count("drive start"), self.n)

    def test_unknown_ctime_refuses_with_windows_commands_then_force(self):
        self.car.ctimes = {}
        with self.assertRaises(cc.Stop) as e:
            self.redo()
        msg = str(e.exception)
        self.assertIn('`Get-CimInstance Win32_Process -Filter "ProcessId=4242" | Select-Object CommandLine`', msg)
        self.assertIn(f"`.\\diag.cmd {self.vdir.name} car_checks run --resume --redo drive --only 86 --force-drive`",
                      msg)
        self.assertNotIn("ps -p", msg)
        rc, st = self.redo(force=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.car.calls.count("drive start"), self.n + 1)

    def test_fresh_log_message_uses_windows_commands(self):
        os.utime(self.car.drive_csv, None)                        # written just now
        self.car.ctimes = {4242: self.car.log_ctime + 1}
        with self.assertRaises(cc.Stop) as e:
            self.redo()
        self.assertIn("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object CommandLine "
                      "-match 'obd_log' | Select-Object ProcessId,CommandLine", str(e.exception))
        self.assertIn("(in PowerShell)", str(e.exception))


class StoppedToolJson(Base):
    """Round 2 #3: no pass when a tool's JSON says it stopped on an error or Ctrl-C."""

    def test_probe_error(self):
        self.car.rpm = [750]
        self.car.json_error = {"probe": "CAN ERROR"}
        rc, st = self.run_("warm", only={78, 82})
        g = self.grades(st)
        self.assertEqual(g["78.probe"], cc.FAIL)
        self.assertIn("couldn't read: probe stopped (error: CAN ERROR)", st["items"]["78.probe"]["reason"])
        self.assertEqual(g["82.supported"], cc.FAIL)

    def test_read_error(self):
        self.car.rpm = [750]
        self.car.json_error = {"read": "CAN ERROR"}
        rc, st = self.run_("warm", only={78})
        self.assertEqual(self.grades(st)["78.read"], cc.FAIL)

    def test_discover_error(self):
        self.car.json_error = {"discover": "BUFFER FULL"}
        rc, st = self.run_("keyon")
        g = self.grades(st)
        for iid in ("79.discover", "81.switch", "81.answer", "81.saved"):
            self.assertEqual(g[iid], cc.FAIL, iid)


class Round3(Base):
    """Round 3: no false pass for #86 from a stale baseline, a code watch that went off, or a stop that left the
    logger running."""

    def test_code_stored_during_warm_phase_is_old_at_drive_start(self):
        self.car.rpm = [0, 0, 750]
        self.answers = []
        rc, st = self.run_("keyon")                # phase A: stored P0456
        self.car.stored = ["P0456", "P0301"]       # P0301 goes stored during the warm idle
        rc, st = self.run_("warm", resume=True)
        self.car.captures = [("P0301", ["P0301"])]
        self.answers = ["", ""]
        rc, st = self.run_("drive", resume=True)
        self.assertEqual(st["context"]["stored_at_start"]["codes"], ["P0301", "P0456"])
        self.assertEqual(self.grades(st)["86.no_old"], cc.FAIL)

    def test_no_scan_in_this_pass_is_a_look(self):
        s = self.session()
        s.state = s.new_state()
        self.assertIsNone(s.latest_stored()["scan"])

    def test_code_watch_off_is_not_clean(self):
        self.car.codes_off = "adapter stopped answering Mode 07"
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        g = self.grades(st)
        self.assertEqual(g["86.no_old"], cc.LOOK)
        self.assertEqual(g["86.captures"], cc.LOOK)
        r = st["items"]["86.captures"]
        self.assertIn("code watch off from 11:05:10", r["reason"])
        self.assertIn("weren't captured", r["reason"])
        self.assertTrue(any("_codewatch_off" in f for f in r["files"]))
        self.assertTrue(any("Captures stopped" in e for e in r["evidence"]))

    def test_stop_that_left_the_logger_alone(self):
        self.car.stop_log = "left alone (PID 4242 can't be confirmed as this drive's; if it is, stop it by hand)"
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        self.assertEqual(self.grades(st)["86.drive"], cc.LOOK)
        self.assertIn("left the logger running", st["items"]["86.drive"]["reason"])

    def test_stop_that_couldnt_stop(self):
        self.car.stop_log = "couldn't stop ([Errno 1] Operation not permitted)"
        self.answers = ["", ""]
        rc, st = self.run_("drive")
        self.assertEqual(self.grades(st)["86.drive"], cc.LOOK)

    def test_left_running_parser(self):
        self.assertEqual(cc.stop_left_running("Drive 2026-12-03 11:00:00 stopped: log stopped, watch forced"), "")
        self.assertTrue(cc.stop_left_running("Drive x stopped: log left alone (PID 9 can't be confirmed as this "
                                             "drive's; if it is, stop it by hand)"))
        self.assertTrue(cc.stop_left_running("Traceback"))

    def test_cloud_pending_unreadable_is_not_uploaded(self):
        (self.vdir / "scans").mkdir()
        rel = f"scans/scan_{cc.DEC2}_1830.json"
        (self.vdir / rel).write_text("x")
        self.car.cplan = lambda args: (0, "Traceback: something odd\n")
        rc, st = self.run_("pi")
        self.assertEqual(self.grades(st)["84.upload"], cc.FAIL)

    def test_changed_elsewhere_is_not_unchanged(self):  # newer in the repo: say pull, never "unchanged"
        (self.vdir / "scans").mkdir()
        rel = f"scans/scan_{cc.DEC2}_1830.json"
        (self.vdir / rel).write_text("x")
        t = self.vdir.name
        self.car.cplan = lambda args: (0, json.dumps({"target": t, "rel": rel, "reason": "changed elsewhere"})
                                       + "\n" + json.dumps({"done": True, "setup": True, "pending": 0,
                                                            "oversize": 0, "max_mb": 10.0}) + "\n")
        rc, st = self.run_("pi")
        self.assertEqual(self.grades(st)["84.upload"], cc.LOOK)
        self.assertIn("newer in the repo: run `cloud pull`", st["items"]["84.upload"]["reason"])

    def test_sync_not_set_up_is_not_uploaded(self):  # `cloud pending` exits 0 with a note: never a pass
        (self.vdir / "scans").mkdir()
        (self.vdir / f"scans/scan_{cc.DEC2}_1830.json").write_text("x")
        self.car.cplan = lambda args: (0, json.dumps({"done": True, "setup": False}) + "\n")
        rc, st = self.run_("pi")
        self.assertEqual(self.grades(st)["84.upload"], cc.FAIL)
        self.assertIn("not set up", st["items"]["84.upload"]["reason"])


class KeepAwake(unittest.TestCase):
    """#5: diag.py keeps the computer awake for car_checks run / parked, like obd_log."""

    def test_needs_awake(self):
        sys.path.insert(0, str(cc.ROOT))
        import diag
        self.assertTrue(diag.needs_awake("car_checks", ["run", "--resume"]))
        self.assertTrue(diag.needs_awake("car_checks", ["parked"]))
        self.assertFalse(diag.needs_awake("car_checks", ["status"]))


class Parsing(unittest.TestCase):
    def test_rpm_coolant(self):
        self.assertEqual(cc.rpm_coolant("010C: ['SEARCHING...', '41 0C 0B B8']\n0105: ['41 05 7B']\n"), (750.0, 83.0))
        self.assertEqual(cc.rpm_coolant("010C: ['NO DATA']\n0105: ['STOPPED']\n"), (None, None))
        self.assertEqual(cc.rpm_coolant("garbage"), (None, None))

    def test_adapter_ok(self):
        self.assertFalse(cc.adapter_ok("Adapter restored: NO (x). Unplug and replug the adapter"))
        self.assertFalse(cc.adapter_ok("WARNING: couldn't confirm the adapter was restored (x)."))
        self.assertTrue(cc.adapter_ok("Adapter restored: yes"))

    def test_profile_vin_masked(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "profile.md").write_text("- **VIN `3FAHP0HG5CR******`**\n")
            self.assertIsNone(cc.profile_vin6(d))


if __name__ == "__main__":
    unittest.main()


class Round11(Base):
    """Round 11: the auto_drive watcher owns the port, obd_tool's busy line, sane misfire values, one shell on
    Windows."""
    full_pass = Round8.full_pass

    def fresh_watcher_state(self, age=0):
        p = self.vdir / "logs" / ".auto_drive.json"
        p.write_text(json.dumps({"state": "idle"}))
        t = time.time() - age
        os.utime(p, (t, t))

    def assertWatcherStop(self, fn):
        with self.assertRaises(cc.Stop) as e:
            fn()
        msg = str(e.exception)
        self.assertIn("the auto_drive watcher is running", msg)
        self.assertIn("systemctl --user stop car-diag-autodrive.service", msg)
        self.assertIn("pi/autodrive.sh uninstall", msg)
        self.assertIn("systemctl --user start car-diag-autodrive.service", msg)
        self.assertEqual(self.car.calls, [])        # stopped before touching the adapter
        return msg

    def test_fresh_watcher_state_blocks_before_any_tool(self):
        self.fresh_watcher_state(age=3)
        msg = self.assertWatcherStop(lambda: self.run_())
        self.assertIn(".auto_drive.json was updated", msg)

    def test_active_service_blocks(self):
        self.car.service = True
        msg = self.assertWatcherStop(lambda: self.run_("warm"))
        self.assertFalse((self.vdir / "logs" / ".car_checks.json").exists())
        self.assertIn("car-diag-autodrive.service is active", msg)

    def test_active_service_blocks_a_redo_before_clearing(self):
        st = self.full_pass()
        before = json.loads((self.vdir / "logs" / ".car_checks.json").read_text())
        self.car.calls.clear()
        self.car.service = True
        for target in ("keyon", "warm", "drive", "86.rate"):
            self.assertWatcherStop(lambda: self.run_(redo=target))
        self.assertEqual(json.loads((self.vdir / "logs" / ".car_checks.json").read_text()), before)

    def test_stale_watcher_state_does_not_block(self):
        self.fresh_watcher_state(age=3600)
        self.car.rpm = [750]
        rc, st = self.run_("warm", only={78})
        self.assertEqual(self.grades(st)["78.read"], cc.PASS)

    def test_parked_is_not_blocked(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, st = self.run_(interactive=False)
        self.assertIn("drive", st["phases"])
        self.car.service = True                   # owner installed the watcher before grading: parked still grades
        rc, st = self.run_(parked=True, interactive=False)
        self.assertIn("86.drive", st["items"])
        self.assertTrue(any(c.startswith("drive stop") for c in self.car.calls))

    def test_pi_text_says_install_after_grading(self):
        self.assertIn("only after this pass's drive is graded", cc.PI_85)
        self.assertIn("systemctl --user stop car-diag-autodrive.service", cc.PI_85)

    def test_busy_port_line_is_passed_through(self):
        line = ("/dev/cu.usbserial-FAKE: can't open ([Errno 16] Resource busy). Another program may hold the port "
                "(a logger, drive, auto_drive or screen session)")
        self.car.probe_fail = (1, "Serial ports: /dev/cu.usbserial-FAKE\n" + line + "\n")
        rc, st = self.run_("keyon")
        self.assertEqual(rc, 2)
        why = st["phases"]["keyon"]["reason"]
        self.assertIn("can't open ([Errno 16] Resource busy). Another program may hold the port", why)
        self.assertNotIn("is the adapter plugged", why)

    def test_probe_failure_without_busy_line(self):
        self.car.probe_fail = (1, "No adapter found\n")
        rc, st = self.run_("keyon")
        self.assertEqual(rc, 2)
        self.assertIn("is the adapter plugged", st["phases"]["keyon"]["reason"])

    def misfire_grade(self, misf):
        self.car.rpm = [750]
        self.car.misf = misf
        rc, st = self.run_("warm", only={78})
        return st["items"]["78.read"]

    def test_misfire_out_of_range_needs_a_look(self):
        it = self.misfire_grade([0, 0, 3.0, 0, 0, 0])
        self.assertEqual(it["grade"], cc.LOOK, it)
        self.assertIn("misfire values outside +/-2", it["reason"])
        self.assertIn("3", it["reason"])

    def test_misfire_all_identical_nonzero_needs_a_look(self):
        it = self.misfire_grade([-2.0] * 6)
        self.assertEqual(it["grade"], cc.LOOK, it)
        self.assertIn("all six misfire values are -2: stuck?", it["reason"])

    def test_misfire_all_zero_and_small_values_pass(self):
        self.assertEqual(self.misfire_grade([0] * 6)["grade"], cc.PASS)
        self.setUp()
        self.assertEqual(self.misfire_grade([0, 0.5, -1.5, 2.0, 0, 0])["grade"], cc.PASS)

    def test_running_v_comes_from_obd_tool(self):
        import obd_tool
        self.assertIs(cc.RUNNING_V, obd_tool.RUNNING_V)
        self.assertEqual(obd_tool.RUNNING_V, 13.0)

    def test_windows_full_pass_prints_one_shell(self):
        import drive
        from unittest import mock
        with mock.patch.object(drive, "IS_WIN", True):
            self.car.stopped_early = "no reply from the PCM 3 times in a row"   # rerun texts
            Round8.left_alone(self)                                          # stray-logger texts
            self.car.alive_pids = {4242}
            self.car.ctimes = {4242: None}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.car.rpm = [0, 0, 750]
                self.answers = ["", ""]
                rc, st = self.run_(interactive=False)
                self.car.rpm = [750]
                rc, st = self.run_(parked=True, interactive=False)
                cc.main(["status"], vehicle_dir=self.vdir)
                try:
                    self.run_(redo="drive")
                except cc.Stop as e:
                    print(e)
            text = buf.getvalue() + "\n".join(f"{v.get('reason', '')} {v.get('evidence', '')}"
                                               for v in st["items"].values())
        self.assertIn(".\\diag.cmd", text)
        self.assertIn("on the Pi (Linux) run `./diag", text)       # the Pi's own commands stay Linux ones
        for pi in [f"on the Pi (Linux) run `./diag {self.vdir.name} car_checks run --phase pi`"] + \
                [l for l in cc.PI_85.replace("<vehicle>", self.vdir.name).splitlines() if "./diag" in l]:
            text = text.replace(pi, "")
        self.assertNotIn("./diag", text)
        self.assertNotIn("ps -p", text)


class OnePassOneReport(Base):
    """#100: `run` without --resume while today's pass is open refuses (or asks), never a second report."""

    def reports(self):
        return sorted(p.name for p in (self.vdir / "reports").glob("*_car-checks*.md"))

    def open_pass(self):
        rc, st = self.run_("pi", interactive=False)   # phase D only: A-C still open
        self.assertEqual(rc, 0)
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md"])
        return st

    def test_no_terminal_refuses_with_the_resume_command(self):
        first = self.open_pass()
        n = len(self.car.calls)
        with self.assertRaises(cc.Stop) as ex:
            self.run_("drive", interactive=False)
        msg = str(ex.exception)
        self.assertIn("still open", msg)
        self.assertIn("car_checks run --resume --phase drive", msg)
        self.assertIn("--new", msg)
        self.assertEqual(self.car.calls[n:], [])          # nothing sent to the car
        self.assertEqual(self.asked, [])
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md"])
        st = json.loads((self.vdir / "logs" / cc.STATE_NAME).read_text())
        self.assertEqual(st["started"], first["started"])
        self.assertFalse(list((self.vdir / "logs").glob(".car_checks_*.json")))   # nothing archived

    def test_main_no_prompt_refuses(self):
        self.open_pass()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cc.main(["run", "--phase", "drive", "--no-prompt"], vehicle_dir=self.vdir, runner=self.car,
                         ask=self.ask, say=self.said.append, today=DAY)
        self.assertEqual(rc, 2)
        self.assertIn("car_checks run --resume --phase drive", out.getvalue())
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md"])

    def test_terminal_asks_and_continues_the_same_pass(self):
        first = self.open_pass()
        self.answers = ["", ""]                              # "Continue it?" Enter = yes; then the drive's Enter
        rc, st = self.run_("drive")
        self.assertEqual(rc, 0)
        self.assertIn("Continue it (same report)? [Y/n]", self.asked[0])
        self.assertEqual(st["started"], first["started"])
        self.assertEqual(st["phases"]["drive"]["status"], "done")
        self.assertEqual(st["phases"]["pi"]["status"], "done")
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md"])

    def test_terminal_no_starts_nothing(self):
        self.open_pass()
        self.answers = ["n"]
        n = len(self.car.calls)
        with self.assertRaises(cc.Stop) as ex:
            self.run_("drive")
        self.assertIn("--resume --phase drive", str(ex.exception))
        self.assertEqual(self.car.calls[n:], [])
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md"])

    def test_finished_pass_points_to_redo(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, st = self.run_()
        self.assertTrue(all(v["status"] == "done" for v in st["phases"].values()))
        with self.assertRaises(cc.Stop) as ex:
            self.run_("warm", interactive=False)
        self.assertIn("--resume --redo warm", str(ex.exception))
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md"])

    def test_finished_pass_terminal_yes_starts_a_second_pass(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, first = self.run_()
        self.answers = ["y"]
        rc, st = self.run_("pi")
        self.assertEqual(rc, 0)
        self.assertIn("Start a second pass with its own report? [y/N]", self.asked[-1])
        self.assertNotEqual(st["report"], first["report"])
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md", f"{DAY}_car-checks_2.md"])
        kept = list((self.vdir / "logs").glob(".car_checks_*.json"))   # the finished pass is archived, not lost
        self.assertEqual(len(kept), 1)
        self.assertEqual(json.loads(kept[0].read_text())["report"], first["report"])

    def test_new_over_a_finished_pass_archives_it(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, first = self.run_()
        rc, st = self.run_("pi", interactive=False, new=True)
        self.assertEqual(rc, 0)
        kept = list((self.vdir / "logs").glob(".car_checks_*.json"))
        self.assertEqual(len(kept), 1)
        self.assertTrue(all(v["status"] == "done" for v in json.loads(kept[0].read_text())["phases"].values()))

    def test_done_phase_of_an_open_pass_points_to_redo(self):
        self.open_pass()                                               # pi done, A-C open
        for interactive in (False, True):
            with self.assertRaises(cc.Stop) as ex:
                self.run_("pi", interactive=interactive)
            msg = str(ex.exception)
            self.assertIn("car_checks run --resume --redo pi", msg)
            self.assertNotIn("--resume --phase pi", msg)
        self.assertEqual(self.asked, [])                               # no "Continue it?" that would do nothing

    def test_finished_pass_other_issues_only_suggest_new(self):
        rc, st = self.run_("pi", only={84}, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(st["phases"]["pi"]["status"], "done")
        with self.assertRaises(cc.Stop) as ex:
            self.run_(only={80}, interactive=False)
        msg = str(ex.exception)
        self.assertIn("--new --only 80", msg)
        self.assertNotIn("--redo", msg)

    def test_finished_pass_terminal_default_is_no(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        self.run_()
        self.answers = [""]
        with self.assertRaises(cc.Stop):
            self.run_("pi")
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md"])

    def test_new_while_the_drive_is_ungraded_stops(self):
        rc, st = self.run_("drive", interactive=False)
        self.assertEqual(st["phases"]["drive"]["status"], "driving")
        with self.assertRaises(cc.Stop) as ex:
            self.run_("pi", interactive=False, new=True)
        self.assertIn("grade the drive first", str(ex.exception))
        self.assertIn("car_checks parked", str(ex.exception))
        self.assertNotIn("drive stop", self.car.calls)

    def test_new_starts_a_second_pass_on_purpose(self):
        self.open_pass()
        rc, st = self.run_("pi", interactive=False, new=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.reports(), [f"{DAY}_car-checks.md", f"{DAY}_car-checks_2.md"])
        self.assertEqual(len(list((self.vdir / "logs").glob(".car_checks_*.json"))), 1)   # the open one, kept

    def test_main_new_with_resume_is_refused(self):
        with self.assertRaises(SystemExit):
            cc.main(["run", "--new", "--resume"], vehicle_dir=self.vdir, runner=self.car, today=DAY)

    def test_earlier_day_pass_does_not_block(self):
        self.open_pass()
        # the next day it starts a fresh pass (the old one is kept)
        s = cc.Session(self.vdir, runner=self.car, ask=self.ask, say=self.said.append, today="2026-12-04",
                       interactive=False)
        self.assertEqual(s.run(phase="pi"), 0)
        self.assertEqual(s.state["date"], "2026-12-04")


class ResumeFitsTheEngine(Base):
    """#100: --resume reads RPM first; with the engine running it never runs phase A or asks for key-off."""

    KEYOFF = ("Key on. Engine off.", "Turn the engine off. Key stays on.")

    def start_pass(self):
        """A pass whose phase A stopped (replug), then the owner started the engine."""
        self.car.modules_restored = False
        rc, st = self.run_("keyon", interactive=False)
        self.assertEqual(rc, 2)
        self.assertEqual(st["phases"]["keyon"]["status"], "stopped")
        self.car.modules_restored = True
        self.said.clear()
        return st

    def test_engine_running_skips_phase_a_and_runs_the_rest(self):
        first = self.start_pass()
        self.car.rpm, self.car.coolant = [780], [88]
        n = len(self.car.calls)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc, st = self.run_(resume=True, interactive=False, only=None)
        self.assertEqual(rc, 0)
        for cue in self.KEYOFF:
            self.assertNotIn(cue, self.said)
        again = self.car.calls[n:]
        self.assertEqual(again[0], "obd_tool raw 010C 0105")          # the engine read comes first
        self.assertNotIn("obd_tool probe", again)                      # phase A's gate never ran
        self.assertNotIn("module discover", again)
        self.assertNotIn("obd_tool scan --modules", again)
        self.assertIn("module probe", again)                           # warm idle went on
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")
        self.assertIn("780 rpm", st["phases"]["keyon"]["reason"])
        self.assertIn("--resume --phase keyon", st["phases"]["keyon"]["reason"])
        self.assertEqual(st["phases"]["warm"]["status"], "done")
        self.assertEqual(st["phases"]["drive"]["status"], "driving")   # no terminal: drive started, exits
        self.assertEqual(st["started"], first["started"])
        self.assertIn("Left for later: A. Key on, engine off", out.getvalue())   # also when it exits driving
        self.assertNotIn("80.scan_after", st["items"])                 # A's unrun items stay "not run yet"
        self.assertEqual(len(list((self.vdir / "reports").glob("*_car-checks*.md"))), 1)

    def test_engine_running_with_phase_keyon_only_leaves_it(self):
        self.start_pass()
        self.car.rpm = [780]
        n = len(self.car.calls)
        rc, st = self.run_("keyon", resume=True, interactive=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.asked, [])                               # no "turn it off" question either
        for cue in self.KEYOFF:
            self.assertNotIn(cue, self.said)
        self.assertEqual(self.car.calls[n:], ["obd_tool raw 010C 0105"])
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")

    def test_engine_started_between_reads_still_no_keyoff_prompt(self):
        self.start_pass()
        self.car.rpm = [None, 780]                                     # no answer first, running at the gate's read
        n = len(self.car.calls)
        rc, st = self.run_("keyon", resume=True, interactive=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.asked, [])
        for cue in self.KEYOFF:
            self.assertNotIn(cue, self.said)
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")
        self.assertEqual(self.car.calls[n:], ["obd_tool raw 010C 0105", "obd_tool probe", "obd_tool raw 010C 0105"])

    def no_answer_high_volts(self, interactive):
        self.start_pass()
        self.car.rpm, self.car.volts = [None], 14.0                    # e.g. CAN ERROR just after a replug
        n = len(self.car.calls)
        rc, st = self.run_("keyon", resume=True, interactive=interactive)
        self.assertEqual(rc, 0)                                        # not a stop: A is left for later
        self.assertEqual(self.asked, [])
        for cue in self.KEYOFF:
            self.assertNotIn(cue, self.said)
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")
        self.assertIn("no RPM answer, 14.0 V", st["phases"]["keyon"]["reason"])
        self.assertIn("--resume --phase keyon", st["phases"]["keyon"]["reason"])
        self.assertNotIn("module discover", self.car.calls[n:])
        return st

    def test_no_rpm_answer_and_14_volts_terminal(self):
        self.no_answer_high_volts(True)

    def test_no_rpm_answer_and_14_volts_no_terminal(self):
        self.no_answer_high_volts(False)

    def test_failed_rpm_read_is_no_answer(self):
        self.start_pass()
        self.car.volts = 14.0
        self.car.raw = lambda args: (1, "010C: ['41 0C 00 00']\nUNABLE TO CONNECT\n")   # exit != 0: not RPM 0
        rc, st = self.run_("keyon", resume=True, interactive=False)
        self.assertEqual(rc, 0)
        for cue in self.KEYOFF:
            self.assertNotIn(cue, self.said)
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")

    def test_no_rpm_answer_low_volts_runs_phase_a_silently(self):
        self.start_pass()
        self.car.rpm, self.car.volts = [None], 12.4
        rc, st = self.run_("keyon", resume=True, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(st["phases"]["keyon"]["status"], "done")
        self.assertEqual(self.said, [])                                # the cue needs an RPM 0 actually read

    def test_rpm_zero_read_runs_phase_a_then_cues(self):
        self.start_pass()
        self.car.rpm = [0]
        rc, st = self.run_("keyon", resume=True, interactive=False)
        self.assertEqual(st["phases"]["keyon"]["status"], "done")
        self.assertEqual(self.said, ["Phase A. Scanning, engine off."])

    def test_crank_during_probe_is_seen_by_the_gate(self):
        self.start_pass()
        self.car.rpm = [0, 780]                                        # off at the pre-read, cranked during probe
        n = len(self.car.calls)
        rc, st = self.run_("keyon", resume=True, interactive=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.said, [])
        self.assertEqual(self.car.calls[n:], ["obd_tool raw 010C 0105", "obd_tool probe", "obd_tool raw 010C 0105"])
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")

    def test_resume_without_a_saved_pass_still_reads_first(self):
        self.car.rpm, self.car.coolant = [780], [88]                   # no logs/.car_checks.json (other machine)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc, st = self.run_("keyon", resume=True, interactive=True)
        self.assertEqual(rc, 0)
        self.assertIn("no saved car checks pass here", out.getvalue())
        self.assertEqual(self.asked, [])
        self.assertEqual(self.said, [])
        for cue in self.KEYOFF:
            self.assertNotIn(cue, self.said)
        self.assertEqual(self.car.calls, ["obd_tool raw 010C 0105"])
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")

    def test_engine_off_resume_runs_phase_a(self):
        self.start_pass()
        self.car.rpm = [0]
        rc, st = self.run_("keyon", resume=True, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(st["phases"]["keyon"]["status"], "done")
        self.assertEqual(self.grades(st)["80.restored"], cc.PASS)

    def test_later_resume_with_engine_off_finishes_phase_a_in_the_same_report(self):
        self.start_pass()
        self.car.rpm, self.car.coolant = [780], [88]
        rc, st = self.run_(resume=True, interactive=False, only={78, 79, 80, 81, 82, 83})
        report = st["report"]
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")
        self.car.rpm = [0]
        rc, st = self.run_("keyon", resume=True, interactive=False)
        self.assertEqual(rc, 0)
        self.assertEqual(st["phases"]["keyon"]["status"], "done")
        self.assertEqual(st["phases"]["warm"]["status"], "done")
        self.assertEqual(st["report"], report)
        self.assertEqual(len(list((self.vdir / "reports").glob("*_car-checks*.md"))), 1)

    def test_fresh_run_still_asks_for_key_off(self):
        # the day's first pass with no saved state at all: phase A's cue and key-off question as before
        self.assertFalse((self.vdir / "logs" / cc.STATE_NAME).exists())
        self.car.rpm = [780]
        self.answers = ["skip"]
        rc, st = self.run_("keyon")
        self.assertIn("engine OFF", self.asked[0])
        self.assertIn("Key on. Engine off.", self.said)

    def assert_left_for_later(self, st, n):
        self.assertEqual(self.asked, [])
        for cue in self.KEYOFF:
            self.assertNotIn(cue, self.said)
        self.assertEqual(self.car.calls[n:], ["obd_tool raw 010C 0105"])
        self.assertEqual(st["phases"]["keyon"]["status"], "skipped")

    def finished_pass(self):
        self.car.rpm = [0, 0, 750]
        self.answers = ["", ""]
        rc, st = self.run_()
        self.assertTrue(all(v["status"] == "done" for v in st["phases"].values()))
        self.said.clear()
        self.asked.clear()
        return len(self.car.calls)

    def test_new_pass_reads_the_engine_first(self):
        n = self.finished_pass()
        self.car.rpm = [780]
        rc, st = self.run_("keyon", interactive=True, new=True)
        self.assertEqual(rc, 0)
        self.assert_left_for_later(st, n)

    def test_terminal_second_pass_reads_the_engine_first(self):
        n = self.finished_pass()
        self.car.rpm = [780]
        self.answers = ["y"]
        rc, st = self.run_("keyon", interactive=True)
        self.assertEqual(rc, 0)
        self.assertIn("Start a second pass", self.asked.pop(0))
        self.assert_left_for_later(st, n)

    def test_replacing_yesterdays_open_pass_reads_the_engine_first(self):
        self.start_pass()
        state = self.vdir / "logs" / cc.STATE_NAME
        old = json.loads(state.read_text())
        old["date"] = "2026-12-01"
        state.write_text(json.dumps(old))
        n = len(self.car.calls)
        self.car.rpm = [780]
        rc, st = self.run_("keyon", interactive=True)
        self.assertEqual(rc, 0)
        self.assertEqual(st["date"], DAY)
        self.assert_left_for_later(st, n)


class WarmGateScales(Base):
    """#100: the warm gate's wait comes from the coolant at its first read."""

    def test_formula(self):
        self.assertEqual(cc.warm_gate_s(None), cc.GATE_MAX_S)
        self.assertEqual(cc.warm_gate_s(85), cc.GATE_MAX_S)            # already warm: the 15-min floor
        self.assertEqual(cc.warm_gate_s(70), cc.GATE_MAX_S)
        self.assertEqual(cc.warm_gate_s(40), 24 * 60)
        self.assertTrue(35 * 60 <= cc.warm_gate_s(3) <= 40 * 60)       # near freezing: ~39 min
        self.assertGreater(cc.warm_gate_s(3), 28 * 60)                 # the Dec 5 warm-up (3 -> 78 °C in ~28 min)
        self.assertEqual(cc.warm_gate_s(-30), cc.GATE_CAP_S)
        self.assertLessEqual(cc.warm_gate_s(10), cc.warm_gate_s(5))

    def test_cold_start_waits_long_enough_without_asking(self):
        # Dec 5: coolant 3 °C at the first read, 78 °C after ~28 min, 80 °C at ~30 min (polled every 30 s)
        steps = 60
        self.car.rpm = [0] + [750] * (steps + 5)
        self.car.coolant = [3 + i * 77 / steps for i in range(steps + 1)] + [85]
        rc, st = self.run_("warm", interactive=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.asked, [])                               # 15 min would have asked at minute 15
        self.assertGreater(sum(self.slept), cc.GATE_MAX_S)
        self.assertEqual(st["phases"]["warm"]["status"], "done")

    def test_cold_start_no_terminal_halts_only_after_the_scaled_wait(self):
        self.car.rpm, self.car.coolant = [750], [3]
        rc, st = self.run_("warm", interactive=False)
        self.assertEqual(rc, 2)
        self.assertGreaterEqual(sum(self.slept), cc.warm_gate_s(3) - cc.GATE_EVERY_S)
        self.assertLessEqual(sum(self.slept), cc.warm_gate_s(3) + cc.GATE_EVERY_S)
        self.assertIn("engine not warm yet (coolant 3 °C", st["phases"]["warm"]["reason"])

    def test_wait_starts_when_the_engine_runs(self):
        self.car.rpm, self.car.coolant = [0] * 6 + [750], [3]         # 3 min before the owner starts it
        rc, st = self.run_("warm", interactive=False)
        self.assertEqual(rc, 2)
        self.assertGreaterEqual(sum(self.slept), 6 * cc.GATE_EVERY_S + cc.warm_gate_s(3))
        self.assertLessEqual(sum(self.slept), 6 * cc.GATE_EVERY_S + cc.warm_gate_s(3) + cc.GATE_EVERY_S)

    def test_engine_never_started_stops_after_15_min(self):
        self.car.rpm, self.car.coolant = [0], [3]
        rc, st = self.run_("warm", interactive=False)
        self.assertEqual(rc, 2)
        self.assertEqual(sum(self.slept), cc.GATE_MAX_S)

    def test_no_coolant_answer_then_cold_times_from_the_first_answer(self):
        self.car.rpm, self.car.coolant = [750], [None] * 4 + [5]      # first coolant answer after 2 min
        rc, st = self.run_("warm", interactive=False)
        self.assertEqual(rc, 2)
        self.assertEqual(sum(self.slept), 4 * cc.GATE_EVERY_S + cc.warm_gate_s(5))
