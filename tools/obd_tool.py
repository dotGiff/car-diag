#!/usr/bin/env python3
"""Read a car's OBD-II computer through an OBDLink EX (STN chip, ELM327-compatible).
macOS (tested), Linux and Windows. Windows cmd/PowerShell: `.\\diag.cmd` instead of `./diag`.

  ./diag <vehicle> obd_tool ports          # list serial ports, * = would try (never opens a port)
  ./diag <vehicle> obd_tool probe          # adapter only: find port, firmware, battery voltage
  ./diag <vehicle> obd_tool scan           # ignition ON: VIN, calibration ID/CVN, codes, monitors,
                                           #   time/distance since codes cleared, freeze frame, Mode 6
                                           #   -> scans/scan_<stamp>.md + .json (scan_data.py: schema)
  ./diag <vehicle> obd_tool live [secs]    # engine running: log fuel trims/O2/etc to CSV
  ./diag <vehicle> obd_tool raw 0100 ...   # send raw commands, print raw replies (read-only modes only)
  ./diag <vehicle> obd_tool clear --yes    # WRITE: Mode 04 clear codes. Key ON, engine OFF.
                                           #   Only with the owner's explicit approval this session.

Read-only by default: `raw` refuses write/actuator/session modes (04, 08, 10, 11, 14, 27, 28, 2E, 2F,
31, 34-37, 3B, 3D). Clearing codes resets readiness monitors and erases history; use `clear`, once,
after a repair. Output files land in vehicles/<vehicle>/scans/ with a timestamp.

Port: auto-detected (USB VID/PID: FTDI 0403, CH340 1A86, CP210x 10C4, or "OBDLink"/"STN" in the name).
Override with `--port COM3` / `--port /dev/ttyUSB0` (any command) or the OBD_PORT environment variable.
"""
import csv
import datetime as dt
import sys
import time
from pathlib import Path

import serial

import scan_data as sd
from platform_util import find_ports, no_port_help, open_new, port_table, take_port_arg
from scan_data import ECU_NAMES, decode_dtcs, isotp_payloads  # noqa: F401  (obd_log imports isotp_payloads)

IS_WIN = sys.platform == "win32"
BAUDS = [115200, 38400, 9600, 230400, 500000, 57600]
OUT = Path.cwd() / "scans"  # run from the vehicle directory (see ./diag)


class Elm:
    def __init__(self, port, baud):
        self.s = serial.Serial(port, baud, timeout=0.2)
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
    """Mode 09 reply (ATH1 lines) -> {ecu_header: [record bytes, ...]}.

    CAN reply payload is 49 <infotype> NN then NN records of `size` bytes
    (CALID: 16-byte ASCII, CVN: 4 bytes)."""
    out = {}
    for hdr, p in isotp_payloads(lines).items():
        if len(p) < 3 or p[0] != 0x49 or p[1] != infotype:
            continue
        body = p[3:] if len(p) - 3 == p[2] * size else p[2:]  # tolerate a missing NN byte
        out[hdr] = [body[i:i + size] for i in range(0, len(body) - size + 1, size)]
    return out


def calid_text(recs):
    return [bytes(b for b in r if 32 <= b < 127).decode().strip() for r in recs]


def cvn_text(recs):
    return ["".join(f"{b:02X}" for b in r) for r in recs]


def format_per_ecu(per_ecu):
    """{hdr: [str]} -> 'PCM: a, b; TCM: c' (or 'n/a')."""
    parts = [f"{ECU_NAMES.get(h, h)}: {', '.join(v)}" for h, v in sorted(per_ecu.items()) if any(v)]
    return "; ".join(parts) or "n/a"


def read_mode09(e):
    """Calibration ID (0904) and CVN (0906) per ECU header, read with headers on: ({hdr: [str]}, {hdr: [str]})."""
    e.cmd("ATH1")
    try:
        cal = {h: [t for t in calid_text(r) if t] for h, r in mode09_records(e.cmd("0904", wait=5), 0x04, 16).items()}
        cvn = {h: cvn_text(r) for h, r in mode09_records(e.cmd("0906", wait=5), 0x06, 4).items()}
    finally:
        e.cmd("ATH0")
    return cal, cvn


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


def scan():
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
    vin = bytes(b for b in hexbytes(e.cmd("0902"))[3:] if 32 < b < 127).decode()
    sd.set_vin(rec, vin[-17:] if vin else None)
    say(f"VIN: {vin[-17:] if vin else 'n/a'}")
    cal, cvn = read_mode09(e)
    sd.set_calibration(rec, cal, cvn)
    say(f"Calibration ID: {format_per_ecu(cal)}")
    say(f"CVN: {format_per_ecu(cvn)}")

    raw = {}
    e.cmd("ATH1")
    for mode, name in [("03", "Stored (confirmed)"), ("07", "Pending"), ("0A", "Permanent")]:
        lines = e.cmd(mode, wait=5)
        raw[mode] = lines
        per_ecu = decode_dtcs(lines)
        sd.set_dtcs(rec, mode, per_ecu, lines)
        txt = "; ".join(f"{ECU_NAMES.get(h, h)}: {', '.join(c) or 'none'}" for h, c in sorted(per_ecu.items()))
        say(f"{name:20s} {txt or 'none'}")
    e.cmd("ATH0")
    e.close()

    # python-obd for decoded PIDs, monitors, freeze frame, Mode 6
    say("\n## Readiness monitors & live snapshot")
    c = obd.OBD(e.port, baudrate=e.baud, fast=False, timeout=5)
    if not c.is_connected():
        say(f"python-obd could not connect ({c.status()}); raw results above still valid.")
        return
    C = obd.commands
    st = c.query(C.STATUS)
    if not st.is_null():
        v = st.value
        sd.set_status(rec, v)
        say(f"MIL (check engine light): {'ON' if v.MIL else 'off'}   DTC count: {v.DTC_count}")
        for k, t in vars(v).items():
            if getattr(t, "available", False):
                say(f"  {k:32s} {'complete' if t.complete else 'INCOMPLETE'}")
    for cmd in [C.DISTANCE_SINCE_DTC_CLEAR, C.WARMUPS_SINCE_DTC_CLEAR, C.TIME_SINCE_DTC_CLEARED, C.RUN_TIME_MIL,
                C.DISTANCE_W_MIL, C.COOLANT_TEMP, C.RPM, C.SHORT_FUEL_TRIM_1, C.LONG_FUEL_TRIM_1,
                C.SHORT_FUEL_TRIM_2, C.LONG_FUEL_TRIM_2, C.INTAKE_PRESSURE, C.MAF,
                C.FUEL_STATUS, C.CONTROL_MODULE_VOLTAGE]:
        if c.supports(cmd):
            r = c.query(cmd)
            sd.set_pid(rec, cmd.name, r.value)
            say(f"  {cmd.desc:32s} {r.value}")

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


# Service IDs that write, actuate, reprogram or open non-default diagnostic sessions.
BLOCKED_MODES = {"04": "clear DTCs (use `obd_tool clear --yes`)", "08": "on-board actuator test",
                 "10": "diagnostic session control", "11": "ECU reset", "14": "clear diagnostic info",
                 "27": "security access", "28": "communication control", "2E": "write data by ID",
                 "2F": "I/O control (actuator)", "31": "routine control", "34": "request download",
                 "35": "request upload", "36": "transfer data", "37": "transfer exit",
                 "3B": "write data (KWP)", "3D": "write memory by address"}


def blocked(cmd):
    """Reason string if a raw command is a write/actuator mode, else None. AT/ST adapter commands pass."""
    c = cmd.replace(" ", "").upper()
    if c.startswith(("AT", "ST")) or len(c) < 2:
        return None
    return BLOCKED_MODES.get(c[:2])


def raw(cmds):
    bad = [(c, blocked(c)) for c in cmds if blocked(c)]
    if bad:  # refuse before touching the adapter
        for c, why in bad:
            print(f"Refused {c}: mode {c.replace(' ', '')[:2].upper()} = {why}. `raw` is read-only.")
        sys.exit("To clear codes (owner approval required): ./diag <vehicle> obd_tool clear --yes")
    e = open_adapter()
    for c in cmds:
        print(f"{c}: {e.cmd(c, wait=10)}")
    e.close()


def parse_clear_reply(lines):
    """Mode 04 reply lines (ATH1) -> {ecu_header: 'ok' | 'pending' | 'refused NRC xx'}.
    Later frames override earlier ones, so '7F 04 78' followed by '44' ends as 'ok'."""
    out = {}
    for l in lines:
        parts = l.split()
        if len(parts) < 3 or len(parts[0]) != 3:
            continue
        try:
            hdr, b = parts[0], [int(x, 16) for x in parts[1:]]
        except ValueError:
            continue
        if b[0] >> 4 != 0:  # replies to 04 are single frames
            continue
        p = b[1:1 + (b[0] & 0xF)]
        if p[:1] == [0x44]:
            out[hdr] = "ok"
        elif len(p) >= 3 and p[0] == 0x7F and p[1] == 0x04:
            out[hdr] = "pending" if p[2] == 0x78 else f"refused NRC {p[2]:02X}"
    return out


def mil_status(lines):
    """0101 reply (ATH1) -> (mil_on, dtc_count) from the PCM (or first ECU), or None."""
    pl = isotp_payloads(lines)
    for hdr in ["7E8"] + sorted(pl):
        p = pl.get(hdr, [])
        if len(p) >= 3 and p[0] == 0x41 and p[1] == 0x01:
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
        if rpm != 0 or volts >= 13.0:
            sys.exit("Refused: engine appears to be running (RPM > 0 or voltage >= 13.0 V). "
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
        print("Result: " + ("; ".join(f"{ECU_NAMES.get(h, h)}: {v}" for h, v in sorted(res.items())) or "no reply"))
        time.sleep(1)
        print("\nVerify:")
        for mode, name in [("03", "Stored (confirmed)"), ("07", "Pending"), ("0A", "Permanent")]:
            per_ecu = decode_dtcs(e.cmd(mode, wait=5))
            txt = "; ".join(f"{ECU_NAMES.get(h, h)}: {', '.join(c) or 'none'}" for h, c in sorted(per_ecu.items()))
            print(f"  {name:20s} {txt or 'none'}")
        ms = mil_status(e.cmd("0101", wait=5))
        print(f"  MIL (check engine light): {'n/a' if ms is None else ('ON' if ms[0] else 'off')}"
              + ("" if ms is None else f"   DTC count: {ms[1]}"))
        print("  Permanent codes stay until the monitor that set them passes on a later drive.")
        e.cmd("ATH0")
    finally:
        e.close()


if __name__ == "__main__":
    a = take_port_arg(sys.argv[1:]) or ["probe"]
    {"ports": lambda: ports(), "probe": lambda: probe(), "scan": lambda: scan(),
     "live": lambda: live(int(a[1]) if len(a) > 1 else 120),
     "raw": lambda: raw(a[1:]),
     "clear": lambda: clear("--yes" in a[1:])}.get(a[0], lambda: sys.exit(__doc__))()
