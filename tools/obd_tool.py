#!/usr/bin/env python3
"""Read a car's OBD-II computer through an OBDLink EX (STN chip, ELM327-compatible).
macOS (tested), Linux and Windows. Windows cmd/PowerShell: `.\\diag.cmd` instead of `./diag`.

  ./diag <vehicle> obd_tool ports          # list serial ports, * = would try (never opens a port)
  ./diag <vehicle> obd_tool probe          # adapter only: find port, firmware, battery voltage
  ./diag <vehicle> obd_tool scan           # ignition ON: VIN, calibration ID/CVN, codes, monitors,
                                           #   time/distance since codes cleared, freeze frame, Mode 6
                                           #   -> scans/scan_<stamp>.md + .json (scan_data.py: schema)
  ./diag <vehicle> obd_tool scan --modules [--all]  # also trouble codes from every module the make profile
                                           #   lists (Ford: ABS, airbag, cluster...; MS-CAN body, audio,
                                           #   climate after STP 53, back on HS-CAN after; UDS 19 02, read-only,
                                           #   module_codes.py); --all asks modules discovery found silent
  ./diag <vehicle> obd_tool live [secs]    # engine running: log fuel trims/O2/etc to CSV
  ./diag <vehicle> obd_tool raw 0100 ...   # send raw commands, print raw replies (read-only modes only)
  ./diag <vehicle> obd_tool raw --wait 120 010C 0105  # key off (UNABLE TO CONNECT): one KEY OFF line, the
                                           #   other OBD requests skipped, exit 3; --wait S (or --wait=S): wait
                                           #   for key on; adapter silent = NO ANSWER line, exit 4. Key-off
                                           #   detection needs ATSP0 (default); after ATSP6 it's CAN ERROR/NO DATA
  ./diag <vehicle> obd_tool clear --yes    # WRITE: Mode 04 clear codes. Key ON, engine OFF.
                                           #   Only with the owner's explicit approval this session.

Read-only by default: `raw` sends only read-only modes (01, 02, 03, 05, 06, 07, 09, 0A) and informational /
display AT/ST commands (allow-list: READ_MODES, ADAPTER_CMDS); everything else (04, 22, UDS, ATCAF0, STPX...)
is refused. Clearing codes resets readiness monitors and erases history; use `clear`, once,
after a repair. Output files land in vehicles/<vehicle>/scans/ with a timestamp.

Port: auto-detected (USB VID/PID: FTDI 0403, CH340 1A86, CP210x 10C4, or "OBDLink"/"STN" in the name).
Override with `--port COM3` / `--port /dev/ttyUSB0` (any command) or the OBD_PORT environment variable.
"""
import csv
import datetime as dt
import re
import sys
import time
from pathlib import Path

import serial

import scan_data as sd
from platform_util import find_ports, no_port_help, open_new, port_table, take_port_arg
from scan_data import decode_dtcs, dtc_undecoded, ecu_messages, ecu_name, header_kind

IS_WIN = sys.platform == "win32"
BAUDS = [115200, 38400, 9600, 230400, 500000, 57600]
OUT = Path.cwd() / "scans"  # run from the vehicle directory (see ./diag)


class Elm:
    def __init__(self, port, baud):
        # exclusive: a second car-diag process (logger, scan, auto_drive watcher) gets "busy" instead of sharing
        # the port and garbling both conversations (POSIX flock; Windows ports are always exclusive). Not covered:
        # `scan` (readiness / Mode 06) and `live` reopen it through python-OBD, which can't lock; the watcher's
        # port_busy() still sees those sessions, so only the close -> reopen gap is exposed
        self.s = serial.Serial(port, baud, timeout=0.2, exclusive=True)
        self.port, self.baud = port, baud

    def cmd(self, c, wait=5.0):
        self.s.reset_input_buffer()
        self.s.write((c + "\r").encode())
        buf, end = b"", time.time() + wait
        while time.time() < end:
            buf += self.s.read(256)
            if buf.rstrip().endswith(b">"):
                break
        txt = buf.decode(errors="replace").replace("\r", "\n").replace(">", "")
        lines = [l.strip() for l in txt.split("\n") if l.strip() and l.strip() != c]
        return lines

    def more(self, wait=1.0):
        """Reply lines still arriving after cmd() returned (a module's late answer after 7F xx 78); [] if none."""
        buf, end = b"", time.time() + wait
        while time.time() < end:
            buf += self.s.read(256)
            if buf.rstrip().endswith(b">"):
                break
        txt = buf.decode(errors="replace").replace("\r", "\n").replace(">", "")
        return [l.strip() for l in txt.split("\n") if l.strip()]

    def close(self):
        self.s.close()


def open_adapter(verbose=True, give_up=True, errors=None):
    """Find the adapter and initialise it. give_up=False: return None instead of exiting when there's no port
    or nothing answers (wait_for_adapter retries). errors: a list that gets (port, SerialException) for each
    port that couldn't be opened."""
    ports = find_ports()
    if not ports:
        if not give_up:
            return None
        sys.exit(no_port_help())
    for port in ports:
        for baud in BAUDS:
            try:
                e = Elm(port, baud)
            except serial.SerialException as ex:
                if errors is not None:
                    errors.append((port, ex))
                if verbose or give_up:  # wait_for_adapter reports it itself
                    print(f"  {port}: can't open ({ex})")
                break
            try:
                e.s.write(b"\r\r")
                time.sleep(0.2)
                r = e.cmd("ATI", wait=1.5)
                if any("ELM" in l or "STN" in l for l in r):
                    if verbose:
                        print(f"Adapter answered on {port} @ {baud}: {r}")
                    for c in ["ATZ", "ATE0", "ATL0", "ATS1", "ATH0", "ATSP0"]:
                        e.cmd(c, wait=3)
                    return e
            except (OSError, serial.SerialException) as ex:  # unplugged / re-enumerated mid-probe
                _close_quietly(e)
                if verbose or give_up:
                    print(f"  {port}: went away while probing ({ex})")
                break  # this port is gone for now; a waiting caller tries again
            e.close()
    if not give_up:
        return None
    sys.exit(f"Port(s) {ports} opened but nothing answered ATI at any baud rate.")


def _close_quietly(e):
    try:
        e.close()
    except Exception:  # noqa: BLE001  (the device is already gone)
        pass


RUNNING_V = 13.0  # at the OBD port: this or more means the engine (alternator) is running; clear refuses


def open_error_help(port, ex):
    """Plain words for a port that exists but won't open, and whether waiting can fix it."""
    txt = str(ex)
    denied = getattr(ex, "errno", None) == 13 or "Permission denied" in txt
    if denied and not IS_WIN:  # (on Windows "Access is denied" usually means another program has the port)
        hint = ("permission denied. Add yourself to the dialout group: sudo usermod -aG dialout $USER, then "
                "log out and in" if sys.platform.startswith("linux") else "permission denied for this user")
        return f"{port}: can't open ({txt}): {hint}.", False
    return (f"{port}: can't open ({txt}). Another program may hold the port (a logger, `drive`, a scan, or "
            "another app): one process owns the port. Still waiting...", True)


def wait_for_adapter(limit, poll=2.0):
    """Like open_adapter, but keeps trying for up to `limit` seconds instead of exiting: waits for the port
    to appear AND for the adapter to answer. With the laptop's USB plugged in first, the port exists while
    the adapter itself has no power until its OBD plug goes into the car. A port that can't be opened is
    reported once (busy: keeps waiting; permission denied: stops now, waiting won't fix it). An adapter
    unplugged or re-enumerating mid-probe just means "keep waiting"."""
    end = time.time() + limit
    said_port = said_power = said_open = False
    while True:
        busy = False
        if not find_ports():
            if not said_port:
                print("Waiting for the OBD adapter to be plugged in...", flush=True)
                said_port = True
        else:
            if said_port and not said_power:
                time.sleep(2)  # let the port settle after it appears
            errors = []
            try:
                e = open_adapter(verbose=False, give_up=False, errors=errors)
            except (OSError, serial.SerialException):  # unplugged mid-probe: keep waiting until the deadline
                e = None
            if e:
                return e
            if errors:
                busy = True
                msg, can_wait = open_error_help(*errors[0])
                if not can_wait:
                    sys.exit(msg)
                if not said_open:
                    print(msg, flush=True)
                    said_open = True
            elif not said_power:
                print("Adapter port found but the adapter isn't answering: is its plug in the car's OBD port? "
                      "Waiting...", flush=True)
                said_power = True
        if time.time() > end:
            if busy:
                sys.exit(f"The adapter port stayed busy for {limit:.0f}s: close whatever holds it, then retry.")
            sys.exit(f"No answering adapter after {limit:.0f}s." if find_ports()
                     else f"No adapter after {limit:.0f}s.")
        time.sleep(poll)


def ports():
    """List serial ports without opening any. * = a candidate open_adapter() would try, in order."""
    rows = port_table()
    print("Serial ports (* = OBD adapter candidate, tried in this order: "
          f"{', '.join(find_ports()) or 'none'}):")
    print("\n".join(rows) if rows else "  none")
    if not find_ports():
        print(no_port_help())


def probe():
    print("Serial ports:", find_ports() or "none")
    e = open_adapter()
    for c, label in [("ATI", "ELM id"), ("STI", "STN firmware"), ("STDI", "Device"),
                     ("STSN", "Serial no."), ("ATRV", "Battery voltage at OBD port")]:
        print(f"  {label:28s} {' | '.join(e.cmd(c))}")
    print("\nAdapter OK. Turn ignition to ON (engine off is fine) and run: scan")
    e.close()


def hexbytes(lines):
    """Join ELM reply lines into a list of bytes, skipping status text."""
    out = []
    for l in lines:
        if any(w in l for w in ("SEARCHING", "NO DATA", "ERROR", "STOPPED", "UNABLE", "?")):
            continue
        l = l.split(":", 1)[-1] if ":" in l and len(l.split(":")[0]) <= 2 else l
        try:
            out += [int(x, 16) for x in l.split()]
        except ValueError:
            pass
    return out


def mode09_records(lines, infotype, size):
    """Mode 09 reply (ATH1 lines) -> {ecu_header: [record bytes, ...]} (VIN: 17 bytes, CALID: 16-byte ASCII,
    CVN: 4 bytes).

    CAN: one ISO-TP payload 49 <infotype> NN, then NN records of `size` bytes.
    Non-CAN (J1850, ISO 9141, KWP): one line per 4 data bytes, 49 <infotype> <seq> d d d d; the data is joined in
    seq order, and leading pad bytes (the VIN's first line is 00 00 00 '1') are dropped to a multiple of size."""
    out = {}
    for hdr, msgs in ecu_messages(lines).items():
        mine = [p for p in msgs if len(p) >= 3 and p[0] == 0x49 and p[1] == infotype]
        if not mine:
            continue
        if header_kind(hdr) == "noncan":
            body = [b for p in sorted(mine, key=lambda p: p[2]) for b in p[3:]]
            body = body[len(body) % size:]
        else:
            p = mine[-1]
            body = p[3:] if len(p) - 3 == p[2] * size else p[2:]  # tolerate a missing NN byte
        out[hdr] = [body[i:i + size] for i in range(0, len(body) - size + 1, size)]
    return out


def vin_text(lines):
    """VIN from a 0902 reply (ATH1, any protocol): the engine ECU's record, else the first ECU's; None if none.
    Only the 17 record bytes are read, so the 49 02 NN prefix of each line never leaks in as 'I' + junk."""
    recs = mode09_records(lines, 0x02, 17)
    for hdr in sorted(recs, key=lambda h: (ecu_name(h) != "PCM", h)):
        for r in recs[hdr]:
            t = bytes(b for b in r if 32 < b < 127).decode()
            if t:
                return t
    return None


def calid_text(recs):
    return [bytes(b for b in r if 32 <= b < 127).decode().strip() for r in recs]


def cvn_text(recs):
    return ["".join(f"{b:02X}" for b in r) for r in recs]


def format_per_ecu(per_ecu):
    """{hdr: [str]} -> 'PCM: a, b; TCM: c' (or 'n/a')."""
    parts = [f"{ecu_name(h)}: {', '.join(v)}" for h, v in sorted(per_ecu.items()) if any(v)]
    return "; ".join(parts) or "n/a"


def read_mode09(e):
    """VIN (0902), calibration ID (0904) and CVN (0906), read with headers on so every protocol's frames can be
    told apart: (vin or None, {hdr: [str]}, {hdr: [str]})."""
    e.cmd("ATH1")
    try:
        vin = vin_text(e.cmd("0902", wait=5))
        cal = {h: [t for t in calid_text(r) if t] for h, r in mode09_records(e.cmd("0904", wait=5), 0x04, 16).items()}
        cvn = {h: cvn_text(r) for h, r in mode09_records(e.cmd("0906", wait=5), 0x06, 4).items()}
    finally:
        e.cmd("ATH0")
    return vin, cal, cvn


def dtc_text(lines, per_ecu):
    """One scan line's worth for a mode 03/07/0A reply: 'PCM: P0420; TCM: none', 'none', or couldn't decode."""
    txt = "; ".join(f"{ecu_name(h)}: {', '.join(c) or 'none'}" for h, c in sorted(per_ecu.items()))
    if dtc_undecoded(lines, per_ecu):  # error / truncated / unknown reply: never "none", never a full list
        if txt:
            return f"{txt}; {sd.UNDECODED} the rest (reply incomplete, more codes may be missing; see Raw DTC replies)"
        return f"{sd.UNDECODED} (reply under Raw DTC replies; codes unknown, NOT none)"
    return txt or "none"


EVAP_MIDS = {0x39: 'cap off / 0.150"', 0x3A: '0.090" leak', 0x3B: '0.040" leak', 0x3C: '0.020" leak',
             0x3D: "purge flow"}  # SAE J1979 OBDMIDs; 0x31-0x38 are EGR/VVT
PA_PER_INH2O = 249.089


def _mag(x):
    return float(getattr(x, "magnitude", x))


def evap_lines(rec, evap):
    """EVAP summary, one line per real test (scan_data.mode06_tests): a split-limit pair (same value, limits
    that meet at one boundary, e.g. the 2012 Fusion's 0.090" test) is one test that passes at or below the
    boundary, not one PASS row and one FAIL row. evap: [(mid, row index or None, python-OBD test, status)]."""
    tid_of = {(r["mid"], r["index"]): r.get("tid") for r in rec.get("mode06") or []}
    split = {(t["mid"], t["indexes"][0]): t for t in sd.mode06_tests(rec) if t["split"]}
    second = {(t["mid"], t["indexes"][1]) for t in split.values()}
    out = []
    for mid, idx, t, st in evap:
        if idx is not None and (mid, idx) in second:
            continue
        u = str(getattr(t.value, "units", ""))
        v, lo, hi = (_mag(x) for x in (t.value, t.min, t.max))
        inh2o = f" ({v / PA_PER_INH2O:+.2f} inH2O)" if u == "pascal" else ""
        pair = split.get((mid, idx)) if idx is not None else None
        if pair:
            tids = "+".join(f"{tid_of.get((mid, i)) or 0:02X}" for i in pair["indexes"])
            lim = f"passes at or below {pair['boundary']:g} (TIDs {tids}: one test, split limits)"
            st = pair["status"]
        else:
            lim = f"limits {lo:g} to {hi:g}"
        out.append(f"  MID {mid:02X} {EVAP_MIDS[mid]:16s} TID {t.tid:02X}  {v:g} {u}{inh2o}  {lim}  {st}")
    return out


def m6_status(test):
    """PASS / FAIL / NOT RUN for one python-OBD MonitorTest. All-zero value and limits = not run
    (python-OBD's own `passed` calls that a pass). Compares magnitudes so a unit quirk can't hide a FAIL."""
    try:
        v, lo, hi = _mag(test.value), _mag(test.min), _mag(test.max)
    except (TypeError, ValueError):
        return "PASS" if test.passed else "FAIL"
    return sd.m6_status(v, lo, hi)


def scan(modules=False, all_=False):
    """modules: also read every make-profile module's trouble codes (#80), after the engine codes."""
    import obd

    e = open_adapter()
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    OUT.mkdir(exist_ok=True)
    report = []
    rec = sd.new_scan(stamp)  # the .json twin: filled from the same values the markdown prints

    def say(s=""):
        print(s)
        report.append(s)

    say(f"# Scan {stamp}")
    batt = ' '.join(e.cmd('ATRV'))
    sd.set_battery(rec, batt)
    say(f"Battery: {batt}")
    r = e.cmd("0100", wait=10)
    if not hexbytes(r):
        say(f"ECU did not answer 0100: {r}. Ignition ON? Key fully turned to RUN?")
        e.close()
        return
    rec["protocol"] = ' '.join(e.cmd('ATDP'))
    say(f"Protocol: {rec['protocol']}")
    vin, cal, cvn = read_mode09(e)
    sd.set_vin(rec, vin[-17:] if vin else None)
    say(f"VIN: {vin[-17:] if vin else 'n/a'}")
    sd.set_calibration(rec, cal, cvn)
    say(f"Calibration ID: {format_per_ecu(cal)}")
    say(f"CVN: {format_per_ecu(cvn)}")

    raw = {}
    e.cmd("ATH1")
    for mode, name in [("03", "Stored (confirmed)"), ("07", "Pending"), ("0A", "Permanent")]:
        lines = e.cmd(mode, wait=5)
        raw[mode] = lines
        per_ecu = decode_dtcs(lines)
        sd.set_dtcs(rec, mode, per_ecu, lines, undecoded=dtc_undecoded(lines, per_ecu))
        say(f"{name:20s} {dtc_text(lines, per_ecu)}")
    e.cmd("ATH0")
    mres = None
    if modules:  # #80: UDS 19 02 from every module on the default bus, through the make profile's guard
        import module_codes
        try:
            mres = module_codes.for_scan(e, OUT.parent, vin=rec["vin"], all_=all_)
        except Exception as ex:  # noqa: BLE001  (a profile or adapter problem must not lose the engine scan)
            mres = {"read": False, "reason": f"stopped: {ex}", "restored": False}  # unknown: assume not
        rec["module_codes"] = module_codes.record(mres)
        report.append("")
        report.extend(module_codes.markdown(mres))
    e.close()

    # python-obd for decoded PIDs, monitors, freeze frame, Mode 6
    say("\n## Readiness monitors & live snapshot")

    at = ["connect"]  # the python-obd section being read; None once all of them were read

    def obd_sections():  # python-obd: returns early when it can't connect; the scan is saved either way
        c = obd.OBD(e.port, baudrate=e.baud, fast=False, timeout=5)
        if not c.is_connected():
            say(f"python-obd could not connect ({c.status()}); raw results above still valid. Readiness, freeze "
                "frame and Mode 06: couldn't read.")
            return
        C = obd.commands
        at[0] = "readiness"
        st = c.query(C.STATUS)
        if not st.is_null():
            v = st.value
            sd.set_status(rec, v)
            say(f"MIL (check engine light): {'ON' if v.MIL else 'off'}   DTC count: {v.DTC_count}")
            for k, t in vars(v).items():
                if getattr(t, "available", False):
                    say(f"  {k:32s} {'complete' if t.complete else 'INCOMPLETE'}")
        at[0] = "pids"
        for cmd in [C.DISTANCE_SINCE_DTC_CLEAR, C.WARMUPS_SINCE_DTC_CLEAR, C.TIME_SINCE_DTC_CLEARED, C.RUN_TIME_MIL,
                    C.DISTANCE_W_MIL, C.COOLANT_TEMP, C.RPM, C.SHORT_FUEL_TRIM_1, C.LONG_FUEL_TRIM_1,
                    C.SHORT_FUEL_TRIM_2, C.LONG_FUEL_TRIM_2, C.INTAKE_PRESSURE, C.MAF,
                    C.FUEL_STATUS, C.CONTROL_MODULE_VOLTAGE]:
            if c.supports(cmd):
                r = c.query(cmd)
                sd.set_pid(rec, cmd.name, r.value)
                say(f"  {cmd.desc:32s} {r.value}")

        at[0] = "freeze_frame"
        say("\n## Freeze frame (mode 02)")
        ff = c.query(C.FREEZE_DTC, force=True)
        sd.set_freeze(rec, dtc=ff.value)
        say(f"  Freeze-frame DTC: {ff.value}")
        for name in ["RPM", "SPEED", "COOLANT_TEMP", "ENGINE_LOAD", "SHORT_FUEL_TRIM_1", "LONG_FUEL_TRIM_1",
                     "SHORT_FUEL_TRIM_2", "LONG_FUEL_TRIM_2", "INTAKE_PRESSURE", "FUEL_STATUS"]:
            fc = getattr(C, "DTC_" + name, None)
            if fc is not None:
                r = c.query(fc, force=True)
                if not r.is_null():
                    sd.set_freeze(rec, name=name, value=r.value)
                    say(f"  {name:20s} {r.value}")

        at[0] = "mode06"
        say("\n## Mode 6 (on-board test results) — FAIL = value outside limits, (not run) = all zeros")
        evap = []
        for cmd in C[6]:
            if cmd is None or not c.supports(cmd):
                continue
            r = c.query(cmd)
            if r.is_null():
                continue
            mid = int(cmd.command[2:4], 16)
            try:  # unit/scaling ID per TID, so readers know which tests are signed
                uas = sd.mode06_uas(r.messages[0].data) if r.messages else {}
            except (AttributeError, IndexError, TypeError):
                uas = {}
            for test in r.value.tests if hasattr(r.value, "tests") else []:
                if test.value is None:
                    continue
                try:
                    row = sd.add_mode06(rec, mid, cmd.desc, test.tid, test.desc, test.value, test.min, test.max,
                                        uas=uas.get(test.tid))
                    st, idx = row["status"], row["index"]
                except (TypeError, ValueError):  # value not a number: keep it in the .md only
                    st, idx = m6_status(test), None
                flag = {"FAIL": "   <-- FAIL", "NOT RUN": "   (not run)"}.get(st, "")
                say(f"  {cmd.desc[:38]:38s} {test.desc[:34]:34s} val={test.value} "
                    f"min={test.min} max={test.max} [MID {mid:02X} TID {test.tid:02X}]{flag}")
                if mid in EVAP_MIDS:
                    evap.append((mid, idx, test, st))
        c.close()
        if evap:  # no "val=" here, so scorecard.py's Mode 06 parser skips these lines
            say("\n## EVAP tests (Mode 06) — leak tests want vacuum at or past the limit; 249 Pa ≈ 1 inH2O")
            for line in evap_lines(rec, evap):
                say(line)
        at[0] = None

    if mres is not None and mres.get("restored") is False:
        say("couldn't read: the adapter wasn't confirmed restored after the module read (unplug and replug it). "
            "Readiness, freeze frame and Mode 06 were not read in this scan; the codes above still stand.")
    else:
        try:
            obd_sections()
        except Exception as ex:  # noqa: BLE001  (never lose the engine codes already read)
            say(f"couldn't read: python-obd stopped ({ex or type(ex).__name__}). Sections from here on were "
                "not read in this scan; the codes above still stand.")
    if at[0] is not None:  # sections not read are unknown, not absent: readers must not take them as "none"
        rec["not_read"] = list(sd.OBD_SECTIONS[sd.OBD_SECTIONS.index(at[0]):] if at[0] in sd.OBD_SECTIONS
                               else sd.OBD_SECTIONS)
        say(sd.NOT_READ_LINE + ", ".join(rec["not_read"]) + ".")   # so the .md alone keeps it (from_markdown)

    say("\n## Raw DTC replies")
    for m, l in raw.items():
        say(f"  {m}: {l}")
    path = OUT / f"scan_{stamp}.md"
    path.write_text("\n".join(report) + "\n", encoding="utf-8")
    jpath = sd.save(sd.finish(rec), path)
    print(f"\nSaved {path}\nSaved {jpath}")


def live(seconds=120):
    import obd

    e = open_adapter(verbose=False)
    port, baud = e.port, e.baud
    e.close()
    c = obd.OBD(port, baudrate=baud, fast=False, timeout=3)
    if not c.is_connected():
        sys.exit(f"Not connected to ECU: {c.status()}")
    C = obd.commands
    want = [C.RPM, C.SPEED, C.COOLANT_TEMP, C.ENGINE_LOAD, C.THROTTLE_POS, C.INTAKE_PRESSURE, C.MAF,
            C.SHORT_FUEL_TRIM_1, C.LONG_FUEL_TRIM_1, C.SHORT_FUEL_TRIM_2, C.LONG_FUEL_TRIM_2,
            C.O2_B1S1, C.O2_B1S2, C.O2_B2S1, C.O2_B2S2, C.TIMING_ADVANCE, C.INTAKE_TEMP,
            C.COMMANDED_EQUIV_RATIO]
    cmds = [x for x in want if c.supports(x)]
    OUT.mkdir(exist_ok=True)
    f, path = open_new(OUT / f"live_{dt.datetime.now():%Y-%m-%d_%H%M}.csv", newline="")  # never overwrite
    print(f"Logging {len(cmds)} PIDs for {seconds}s to {path}  (Ctrl-C to stop early)")
    with f:
        w = csv.writer(f)
        w.writerow(["t_s"] + [x.name for x in cmds])
        t0 = time.time()
        try:
            while time.time() - t0 < seconds:
                row = [f"{time.time() - t0:.1f}"]
                for x in cmds:
                    v = c.query(x).value
                    row.append(getattr(v, "magnitude", v) if v is not None else "")
                w.writerow(row)
                f.flush()
                print("  " + "  ".join(f"{n.name[:10]}={r}" for n, r in zip(cmds[:7], row[1:8])), end="\r")
        except KeyboardInterrupt:
            pass
    c.close()
    print(f"\nSaved {path}")


# `raw` is an allow-list: anything not named here is refused before the adapter is opened.
# OBD requests: hex only, first byte a read-only service (SAE J1979): 01 current data, 02 freeze frame,
# 03 stored codes, 05 O2 sensor tests (non-CAN), 06 on-board test results, 07 pending codes, 09 vehicle info,
# 0A permanent codes. An odd digit count is allowed (the ELM's trailing "expected replies" digit).
# Mode 22 / UDS / KWP services are refused even when they only read: ground rule 1 needs the owner's request.
READ_MODES = {"01", "02", "03", "05", "06", "07", "09", "0A"}
# Adapter commands that only report, or set how replies are shown / which read is sent. Not here, on purpose:
# ATCAF0 (formatting off: the next "data" goes out as a raw CAN frame, e.g. 01 04 = clear codes), STPX/STPXR
# (send any message), ATWM/ATSD/ATPP/ATFC/ATCEA (keep-alive message, EEPROM, flow control, raw addressing),
# ATMA/STM (bus monitors), ATBRD/STSBR (baud: can lose the port), ATSH (a header turns a "read" into a frame
# to any CAN ID: ATSH 3B3 then 01 11 22 ...; nothing needs it), and every command not named.
ADAPTER_CMDS = [r"ATZ", r"ATWS", r"ATD", r"ATI", r"AT@1", r"ATDPN?", r"ATRV", r"ATCS", r"ATIGN", r"ATKW",
                r"ATPPS", r"ATBD", r"ATE[01]", r"ATL[01]", r"ATS[01]", r"ATH[01]", r"ATCAF1", r"ATAT[0-2]",
                r"ATST[0-9A-F]{2}", r"ATSPA?[0-9A-C]", r"ATTPA?[1-9A-C]",
                r"STI", r"STDI", r"STSN", r"STMFR", r"STDICPO"]
ADAPTER_RE = re.compile("|".join(ADAPTER_CMDS))
KNOWN_WRITES = {"04": "clear DTCs (use `obd_tool clear --yes`)", "08": "on-board actuator test",
                "10": "diagnostic session control", "11": "ECU reset", "14": "clear diagnostic info",
                "22": "manufacturer data (Mode 22: owner request only)", "27": "security access",
                "28": "communication control", "2C": "define data ID", "2E": "write data by ID",
                "2F": "I/O control (actuator)", "30": "I/O control (KWP actuator)", "31": "routine control",
                "34": "request download", "35": "request upload", "36": "transfer data", "37": "transfer exit",
                "3B": "write data (KWP)", "3D": "write memory by address", "85": "DTC setting control"}


def normalize(cmd):
    """The command as it will be sent: all whitespace removed, upper case (so an embedded CR can't smuggle a
    second command through)."""
    return "".join(cmd.split()).upper()


def blocked(cmd):
    """Reason string if `raw` must refuse this command, else None. Allow-list: read-only OBD services
    (READ_MODES) and the adapter commands in ADAPTER_CMDS; everything else is refused."""
    c = normalize(cmd)
    if c.startswith(("AT", "ST")):
        return None if ADAPTER_RE.fullmatch(c) else "adapter command not on the read-only list"
    if len(c) < 2 or any(ch not in "0123456789ABCDEF" for ch in c):
        return "not a hex OBD request"
    if c[:2] in READ_MODES:
        return None
    return f"mode {c[:2]} = " + KNOWN_WRITES.get(c[:2], "not a read-only OBD mode")


KEY_OFF_EXIT = 3        # `raw` exit code when no ECU answered (key off): car_checks' gates read it as "not yet"
KEY_OFF_MARK = "KEY OFF:"
KEY_OFF_POLL_S = 2.0


def key_off_reply(lines):
    """True when the adapter says no ECU answered at all: CAN `UNABLE TO CONNECT`, or a non-CAN `BUS INIT: ...ERROR`
    (key off, or no ECU on the port). NO DATA is not key off: an ECU answered the bus but not that PID."""
    for l in lines or []:
        u = l.upper()
        if "UNABLE TO CONNECT" in u or ("BUS INIT" in u and "ERROR" in u):
            return True
    return False


NO_ANSWER_EXIT = 4      # `raw` exit code when the adapter itself gave no usable reply (not key off)
NO_ANSWER_MARK = "NO ANSWER:"


def searching_only(lines):
    """True when the reply is non-empty and every line is `SEARCHING...`: the protocol search outlasted the wait,
    so the answer (data or UNABLE TO CONNECT) is still coming and the adapter is busy."""
    return bool(lines) and all("SEARCHING" in l.upper() for l in lines)


def no_reply(lines):
    """True when the reply carries nothing: empty, or only SEARCHING... / STOPPED lines (STOPPED = the adapter cut
    the request short). Never data, never key off by itself."""
    return all(("SEARCHING" in l.upper() or l.strip().upper() == "STOPPED") for l in lines or [])


def raw_ask(e, n, wait=10):
    """Send one request; a reply with nothing in it (no_reply: SEARCHING... only, STOPPED, empty) gets its late
    lines read (Elm.more), and if there are still none the request is asked once more, so a late UNABLE TO CONNECT
    isn't lost and the next request never goes to a busy adapter."""
    r = e.cmd(n, wait=wait)
    if no_reply(r):
        r = r + e.more(wait=wait)
        if no_reply(r):
            r = e.cmd(n, wait=wait)
    return r


def raw_args(args):
    """(commands, wait seconds) from `raw [--wait S | --wait=S] cmd ...`."""
    cmds, wait, i = [], 0.0, 0
    while i < len(args):
        a = args[i]
        if a == "--wait" or a.startswith("--wait="):
            val = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
            try:
                wait = float(val)
            except ValueError:
                sys.exit("raw --wait needs seconds, e.g. --wait 120")
            i += 1 if "=" in a else 2
            continue
        cmds.append(a)
        i += 1
    return cmds, wait


def raw(args):
    """Send read-only commands. Key off (UNABLE TO CONNECT): one KEY OFF line, the remaining OBD requests are
    skipped (AT/ST commands still run) and the exit code is KEY_OFF_EXIT; `--wait S` first re-asks that request
    every KEY_OFF_POLL_S seconds until S seconds (wall clock) have passed for the key to come on; a re-ask under
    way at the deadline may finish past it. A reply with nothing in it (SEARCHING... only, STOPPED, empty) is read
    on and asked once more (raw_ask); still nothing = NO ANSWER line ("adapter didn't answer"), the remaining OBD
    requests skipped, exit NO_ANSWER_EXIT (not key off).
    Key-off detection relies on ATSP0 (auto protocol search, open_adapter's default): after an explicit ATSP6 in the
    batch the adapter answers a key-off car with CAN ERROR / NO DATA instead, which `raw` prints as replies."""
    cmds, wait = raw_args(args)
    bad = [(c, blocked(c)) for c in cmds if blocked(c)]
    if bad:  # refuse before touching the adapter
        for c, why in bad:
            print(f"Refused {c}: {why}. `raw` is read-only.")
        sys.exit("Allowed: modes " + ", ".join(sorted(READ_MODES)) + " and informational AT/ST commands. "
                 "To clear codes (owner approval required): ./diag <vehicle> obd_tool clear --yes")
    e = open_adapter()
    stop, skipped = None, []   # stop: "key off" | "no answer" once an OBD request got that
    try:
        for c in cmds:
            n = normalize(c)
            obd = not n.startswith(("AT", "ST"))
            if obd and stop:
                skipped.append(c)
                continue
            r = raw_ask(e, n) if obd else e.cmd(n, wait=10)
            empty = lambda x: key_off_reply(x) or no_reply(x)  # noqa: E731
            if obd and empty(r) and wait > 0:
                print(f"No ECU answered {c} (key off?): waiting up to {wait:.0f} s for the key to come on...",
                      flush=True)
                deadline = time.monotonic() + wait   # a real deadline: each re-ask can itself take 10-30 s
                while empty(r) and time.monotonic() < deadline:
                    time.sleep(max(0.0, min(KEY_OFF_POLL_S, deadline - time.monotonic())))
                    if time.monotonic() >= deadline:
                        break
                    r = raw_ask(e, n)
            if obd and key_off_reply(r):
                stop = "key off"
                print(f"{KEY_OFF_MARK} no ECU answered {c} (adapter: {' / '.join(r)}). Turn the key on "
                      "(engine off is fine), then retry. If the key is on, no engine computer is answering on "
                      "this port.", flush=True)
                continue
            if obd and no_reply(r):
                stop = "no answer"
                print(f"{NO_ANSWER_MARK} the adapter didn't answer {c} ({' / '.join(r) or 'no reply'}, asked twice). "
                      "Not a key-off reply: check the adapter is seated and powered, or unplug and replug it, then "
                      "retry.", flush=True)
                continue
            print(f"{c}: {r}")
    finally:
        e.close()
    if stop:
        if skipped:
            print(f"Skipped ({stop}): " + " ".join(skipped))
        sys.exit(KEY_OFF_EXIT if stop == "key off" else NO_ANSWER_EXIT)


def parse_clear_reply(lines):
    """Mode 04 reply lines (ATH1, any protocol) -> {ecu_header: 'ok' | 'pending' | 'refused NRC xx'}.
    Later frames override earlier ones, so '7F 04 78' followed by '44' ends as 'ok'."""
    out = {}
    for hdr, msgs in ecu_messages(lines).items():
        for p in msgs:
            if p[:1] == [0x44]:
                out[hdr] = "ok"
            elif len(p) >= 3 and p[0] == 0x7F and p[1] == 0x04:
                out[hdr] = "pending" if p[2] == 0x78 else f"refused NRC {p[2]:02X}"
    return out


def mil_status(lines):
    """0101 reply (ATH1, any protocol) -> (mil_on, dtc_count) from the PCM (or first ECU), or None."""
    p = sd.pcm_payload(lines, 0x41)
    if len(p) >= 3 and p[1] == 0x01:
        return bool(p[2] & 0x80), p[2] & 0x7F
    return None


def parse_volts(lines):
    for l in lines:
        try:
            return float(l.upper().rstrip("V"))
        except ValueError:
            continue
    return None


def clear(confirmed):
    if not confirmed:
        sys.exit("clear erases stored/pending codes, freeze frame and readiness monitors (a buyer or "
                 "inspector will see 'monitors incomplete').\nOnly with the owner's explicit approval, "
                 "key ON, engine OFF:  ./diag <vehicle> obd_tool clear --yes")
    e = open_adapter()
    try:
        r = e.cmd("0100", wait=10)
        if not hexbytes(r):
            sys.exit(f"ECU did not answer 0100: {r}. Ignition ON?")
        volts = parse_volts(e.cmd("ATRV"))
        rpm_b = hexbytes(e.cmd("010C", wait=3))
        rpm = (256 * rpm_b[2] + rpm_b[3]) / 4 if len(rpm_b) >= 4 and rpm_b[:2] == [0x41, 0x0C] else None
        print(f"Key-on check: RPM {rpm}, battery {volts} V")
        if rpm is None or volts is None:
            sys.exit("Refused: couldn't read RPM or voltage, so can't confirm engine is off.")
        if rpm != 0 or volts >= RUNNING_V:
            sys.exit(f"Refused: engine appears to be running (RPM > 0 or voltage >= {RUNNING_V} V). "
                     "Turn the engine OFF, leave the key ON, and retry.")
        e.cmd("ATH1")
        lines = e.cmd("04", wait=15)
        res = parse_clear_reply(lines)
        if res and all(v == "pending" for v in res.values()):  # ECU said "busy, wait" (7F 04 78)
            # ELM/STN normally keeps listening after a 78; this catches a late 44 if it didn't.
            buf, end = b"", time.time() + 10
            while time.time() < end and not buf.rstrip().endswith(b">"):
                buf += e.s.read(256)
            more = buf.decode(errors="replace").replace("\r", "\n").replace(">", "").split("\n")
            lines += [l.strip() for l in more if l.strip()]
            res = parse_clear_reply(lines)
        print(f"Clear reply: {lines}")
        print("Result: " + ("; ".join(f"{ecu_name(h)}: {v}" for h, v in sorted(res.items())) or "no reply"))
        time.sleep(1)
        print("\nVerify:")
        for mode, name in [("03", "Stored (confirmed)"), ("07", "Pending"), ("0A", "Permanent")]:
            lines = e.cmd(mode, wait=5)
            print(f"  {name:20s} {dtc_text(lines, decode_dtcs(lines))}")
        ms = mil_status(e.cmd("0101", wait=5))
        print(f"  MIL (check engine light): {'n/a' if ms is None else ('ON' if ms[0] else 'off')}"
              + ("" if ms is None else f"   DTC count: {ms[1]}"))
        print("  Permanent codes stay until the monitor that set them passes on a later drive.")
        e.cmd("ATH0")
    finally:
        e.close()


if __name__ == "__main__":
    a = take_port_arg(sys.argv[1:]) or ["probe"]
    {"ports": lambda: ports(), "probe": lambda: probe(), "scan": lambda: scan(modules="--modules" in a[1:], all_="--all" in a[1:]),
     "live": lambda: live(int(a[1]) if len(a) > 1 else 120),
     "raw": lambda: raw(a[1:]),
     "clear": lambda: clear("--yes" in a[1:])}.get(a[0], lambda: sys.exit(__doc__))()
