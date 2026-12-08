#!/usr/bin/env python3
"""Make profiles and the read-only module guard: manufacturer-enhanced reads (Mode 22 and friends) without
opening `raw`. Library (no CLI): `module.py` is the command, `makes/<make>.py` hold the per-make data. Stdlib only.

The split (issue #78):
  core (this file)   make-neutral: the profile interface, the registry, the safety blocklist, the guard, reply
                     classification, the DID decode, and ModuleLink (talk to one module, always restore).
                     No make's request IDs, response IDs or DIDs live here.
  makes/<make>.py    one MakeProfile per make: module table (name, request/response ID, bus), DID table
                     (identifier, bytes, units, formula, confidence, source), optional bus-switch commands,
                     and which extra read-only services that make needs.

Registry: the make written in the vehicle's profile.md (`Make: Ford`), else the VIN's WMI (first 3 characters,
from profile.md or the newest scans/scan_*.json). Unknown make or no profile: generic OBD-II only, no enhanced
reads, and the port is never opened for them.

Safety (core, a profile can't widen it):
  - CORE_BLOCKED services are refused always: writes, clears, actuation, session changes, security access,
    resets, downloads. A profile that names one is rejected when it loads (ProfileError).
  - A profile may only enable services from ENABLEABLE (22 one DID, 19 01 / 19 02 with a mask, 3E 00).
  - guard(profile, bus, request_id, request) is an allow-list keyed on (bus, request ID, service bytes): the
    request ID must be in the profile's module table on that bus, the service must be one the profile enables,
    a 22 read must name exactly one DID from the profile's table for that module. Adapter commands (ATSH,
    ATCAF0, STPX...) are never accepted as a request: ModuleLink composes them itself.
  - Bus-switch commands a profile supplies must be exactly one of BUS_CMDS (STP 33, STP 53, STPR); the
    transport sends core's own string, never the profile's text, and refuses any command with a control
    character (a CR would split it into two commands).
  - The transport itself is an allow-list too (LINK_CMDS): ModuleLink only ever writes ATH1 / ATH0, ATSH and
    ATCRA with a 3-digit ID (or ATCRA alone), STP 33 / STP 53 / STPR, and a request the guard passed. Any other
    protocol preset (STP 51 / 52 raw CAN, STP 54 29-bit...), a bus monitor (STMA, STM, ATMA), STPX, ATCAF0 or
    anything else is refused before a byte is written.
  - An extra bus (#81, Ford MS-CAN on pins 3/11 via STP 53) is entered only by the profile's own `enter`
    commands, read with the car parked and key on, and always left with STP 33 + STPR 33 (restore, every exit).
    "?" to the enter command = that bus is not available on this adapter or firmware (BusError.unavailable):
    callers skip that bus's modules and say so. Drive logging (obd_log, drive, leak_hunt) never switches bus.
  - Module IDs: request in 700-7F7 (not 7DF or the J1979 response IDs), response = request + 8, matching the
    adapter's automatic ISO-TP flow control (sent to response - 8), so flow control only goes to a declared
    request ID.

Replies: 7F <sid> 31 = "not supported on this car", 7F <sid> 78 = busy (keep listening), silence = "no answer",
a cut-short or mismatched reply = "unreadable". None of them is ever a value of zero.
"""
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import scan_data as sd

# ----------------------------------------------------------------------------------------------- safety
CORE_BLOCKED = {  # ISO 14229 (UDS) / ISO 14230 (KWP) / SAE J1979 services that write, clear, actuate or unlock
    "04": "clear DTCs (use `obd_tool clear --yes`)", "08": "on-board actuator test",
    "10": "diagnostic session control", "11": "ECU reset", "14": "clear diagnostic info",
    "27": "security access (seed/key)", "28": "communication control", "2C": "define data ID",
    "2E": "write data by ID", "2F": "I/O control (actuator)", "30": "I/O control (KWP actuator)",
    "31": "routine control", "34": "request download", "35": "request upload", "36": "transfer data",
    "37": "transfer exit", "3B": "write data (KWP)", "3D": "write memory by address",
    "85": "DTC setting control"}
# Read-only services a profile may enable, with the exact request length (hex digits) each must have.
ENABLEABLE = {"22": 6,      # read data by identifier: 22 + one 2-byte DID
              "1901": 6,    # number of DTCs by status mask: 19 01 <mask>
              "1902": 6,    # DTCs by status mask: 19 02 <mask>
              "3E00": 4}    # tester present, no sub-function bits
BUS_CMDS = ("STP 33", "STP 53", "STPR")  # OBDLink FRPM 8.6: HS-CAN ISO 15765 11/500, MS-CAN ISO 15765 11/125, query
# How to get back to each default bus, by its ATDPN protocol: (STN command, STPR reply that proves it).
# A non-default bus must leave with exactly this command and confirm with exactly ("STPR", reply).
DEFAULT_BUS_RETURN = {"6": ("STP 33", "33")}  # ISO 15765-4 CAN 11/500 on HS-CAN (OBDLink FRPM 8.6)
DEFAULT_HEADER = "7DF"  # SAE J1979 functional request ID, CAN 11-bit: what every other tool sends to
# Module IDs a profile may use (CAN 11-bit diagnostic range). Requests: 700-7F7 minus the functional broadcast and
# the J1979 response IDs (OBD_RESPONSE_IDS); responses: 700-7FF minus the broadcast, never equal to a request. Anything else
# (e.g. 3B3, a normal network message) could be a frame some module acts on, so no profile can name it.
REQUEST_ID_RANGE = (0x700, 0x7F7)
RESPONSE_ID_RANGE = (0x700, 0x7FF)
OBD_RESPONSE_IDS = range(0x7E8, 0x7F0)
# ISO 15765-4 (CAN 11-bit): the engine ECU answers on the first J1979 response ID and is asked on that minus 8.
# `obd_log --enhanced` may address only this module on the default bus (validate() refuses other log DIDs).
ENGINE_REQUEST_ID = format(OBD_RESPONSE_IDS[0] - 8, "X")
PENDING_WAIT = 5.0      # seconds to keep listening after 7F xx 78 (UDS P2* extended timing)
LOG_COLUMN = re.compile(r"[a-z][a-z0-9]*(?:_[A-Za-z0-9]+)*")  # obd_log CSV style: rpm, coolant_C, o2_b1s2_V
SUPPORT_FILE = "module_support.json"  # per vehicle: which identifiers answered, with the date checked

STATUS_TEXT = {"ok": "answered", "not_supported": "not supported on this car (7F 31)",
               "service_not_supported": "service not supported by this module (7F 11/12)",
               "refused": "refused by the module (negative reply)", "no_answer": "no answer",
               "unreadable": "reply unreadable (cut short or not what was asked)"}


class ProfileError(ValueError):
    """A make profile that would widen the core rules, or is malformed. Never loaded."""


class Refused(Exception):
    """The guard refused a request; nothing was sent."""


class LinkError(RuntimeError):
    """An adapter setup step (ATH1, ATSH, ATCRA, a bus switch) didn't answer as expected: nothing was asked."""


class BusError(LinkError):
    """A bus switch the adapter didn't accept. unavailable: the enter command answered "?" (the adapter or its
    firmware doesn't have that bus); bus: the bus it tried to enter (None when leaving failed)."""

    def __init__(self, msg, bus=None, unavailable=False):
        super().__init__(msg)
        self.bus, self.unavailable = bus, unavailable


UNAVAILABLE = "not available on this adapter or firmware"
# Everything ModuleLink may write, as sent (one space where the adapter expects it). A request passes guard() first.
LINK_CMDS = re.compile(r"ATH[01]|ATSH [0-9A-F]{3}|ATCRA( [0-9A-F]{3})?|ATTP [6-9]|STP 33|STP 53|STPR|"
                       r"[0-9A-F]{2}( [0-9A-F]+)?")
# After ATCRA (no argument) the OBDLink's CAN hardware filter is back in its default state, but it is only re-armed
# for OBD replies (the J1979 response IDs) "whenever ATSP, ATTP, or STP is issued" (OBDLink FRPM Rev F, ATCRA/ATCF,
# p. 13). Without that, every other module's broadcast frames pass straight through to the
# next request's reply (#101). restore() re-selects the default bus's own protocol with ATTP (try protocol: not
# saved to the adapter's memory). CAN protocols only: 6/7 ISO 15765-4 500k 11/29-bit, 8/9 250k.
REARM_PROTOCOLS = "6789"


# ----------------------------------------------------------------------------------------------- interface
@dataclass(frozen=True)
class Bus:
    """name: e.g. "HS-CAN". protocol: ATDPN number this bus reads as (6 = ISO 15765-4 CAN 11/500).
    default: the bus OBD-II itself uses (no switch). enter/leave: adapter commands to switch to it and back
    (BUS_CMDS only; each must answer OK); confirm: (command, expected reply line) sent after `leave` to prove
    the adapter is back, e.g. ("STPR", "33"). enter_confirm: (command, expected reply) sent after `enter` to
    prove the switch took, e.g. ("STPR", "53"); if it doesn't, the bus counts as unavailable (its modules
    unknown, never silent) and the link still leaves it."""
    name: str
    protocol: str
    default: bool = False
    enter: tuple = ()
    leave: tuple = ()
    confirm: tuple = ()
    enter_confirm: tuple = ()


@dataclass(frozen=True)
class Module:
    """One module: request_id / response_id (CAN 11-bit, 3 hex, inside core's REQUEST_ID_RANGE /
    RESPONSE_ID_RANGE), bus name, confidence (checked / seen / reported / unknown), source. presence_did: an
    identifier that any present module answers (discovery). Names are unique in a profile: a module on two
    buses (e.g. a gateway cluster) needs two entries with two names, such as IPC-HS and IPC-MS."""
    name: str
    request_id: str
    response_id: str
    bus: str
    confidence: str
    source: str
    presence_did: str = None
    note: str = ""


@dataclass(frozen=True)
class Did:
    """One identifier: raw bytes big-endian (two's complement when signed); value = raw * mul / div + add.
    source: the label shown until it answers on this car ("from OBDb, seen on a 2010"). column: short name
    for a log column (lowercase, unit suffix)."""
    did: str
    name: str
    module: str
    nbytes: int
    unit: str
    confidence: str
    source: str
    mul: float = 1
    div: float = 1
    add: float = 0
    signed: bool = False
    column: str = ""

    def decode(self, data):
        """Value from the data bytes after the echoed DID, or None when the length is wrong."""
        if len(data) != self.nbytes:
            return None
        raw = int.from_bytes(bytes(data), "big", signed=self.signed)
        v = raw * self.mul / self.div + self.add
        return int(v) if float(v).is_integer() and self.mul == self.div == 1 and not self.add else v


@dataclass(frozen=True)
class MakeProfile:
    make: str
    names: tuple            # make names as written in profile.md (case-insensitive)
    wmis: tuple             # VIN world manufacturer identifiers (first 3 characters)
    buses: tuple
    modules: tuple
    dids: tuple
    services: tuple         # keys of ENABLEABLE this make uses, e.g. ("22", "1901", "1902", "3E00")
    attribution: str = ""   # where the tables come from, with licence
    # Module trouble codes (UDS 19 02 <mask>, #80; the read itself is make-neutral, module_codes.py). dtc_mask: the
    # status mask this make's own tools send (2 hex digits; "" = no module code read). dtc_form: how this make's
    # tools print a code, from {code} (letter + 4) and {ft} (failure type, 2 hex). dtc_source: where both came from.
    dtc_mask: str = ""
    dtc_form: str = "{code}:{ft}"
    dtc_source: str = ""
    log_dids: tuple = ()    # DIDs `obd_log --enhanced` adds as log columns (each needs a column), in column order

    def bus(self, name):
        return next((b for b in self.buses if b.name == name), None)

    def default_bus(self):
        return next(b for b in self.buses if b.default)

    def bus_order(self):
        """Buses in the order reads visit them: the default first (no switch), then each extra bus once."""
        return [self.default_bus()] + [b for b in self.buses if not b.default]

    def modules_in_bus_order(self, modules=None):
        """Modules grouped by bus in bus_order(), profile order within a bus: one switch per extra bus."""
        mods = list(self.modules if modules is None else modules)
        return [m for b in self.bus_order() for m in mods if m.bus == b.name]

    def module(self, name):
        return next((m for m in self.modules if m.name == name), None)

    def module_at(self, bus, request_id):
        rid = norm(request_id)
        return next((m for m in self.modules if m.bus == bus and m.request_id == rid), None)

    def did(self, did, module=None):
        d = norm(did)
        return next((x for x in self.dids if x.did == d and (module is None or x.module == module)), None)

    def dids_for(self, module):
        return [d for d in self.dids if d.module == module]


def norm(s):
    """As sent: whitespace removed (so an embedded CR can't smuggle a second command), upper case."""
    return "".join(str(s or "").split()).upper()


def _hex(s, n=None):
    return bool(s) and re.fullmatch(r"[0-9A-F]+", s) is not None and (n is None or len(s) == n)


DTC_MASK_REQUIRED = 0x0D  # ISO 14229-1 status bits 0 (testFailed), 2 (pending), 3 (confirmed): what reports show


def _dtc_form_ok(form):
    """Exactly one {code} and one {ft}, plain fields only; literal text safe in a markdown table cell."""
    import string
    try:
        parts = list(string.Formatter().parse(form)) if isinstance(form, str) else None
    except ValueError:
        return False
    if not parts:
        return False
    fields = []
    for text, name, spec, conv in parts:
        if re.search(r"[|`{}\x00-\x1f\x7f]", text):
            return False
        if name is None:
            continue
        if name not in ("code", "ft") or spec or conv:
            return False
        fields.append(name)
    return sorted(fields) == ["code", "ft"]


def validate(p):
    """Raise ProfileError if the profile would widen the core rules or is malformed; else return it."""
    def bad(msg):
        raise ProfileError(f"{getattr(p, 'make', '?')} profile: {msg}")
    for s in p.services:
        s = norm(s)
        if s[:2] in CORE_BLOCKED:
            bad(f"service {s[:2]} = {CORE_BLOCKED[s[:2]]} is blocked in core; a make profile can't enable it")
        if s not in ENABLEABLE:
            bad(f"service {s} is not one core allows a profile to enable ({', '.join(ENABLEABLE)})")
    if sum(1 for b in p.buses if b.default) != 1:
        bad("needs exactly one default bus")
    elif p.default_bus().protocol not in REARM_PROTOCOLS or len(p.default_bus().protocol) != 1:
        bad(f"default bus {p.default_bus().name}: protocol {p.default_bus().protocol!r} isn't a CAN protocol the "
            f"link can re-select after a read (ATTP {'/'.join(REARM_PROTOCOLS)})")
    for b in p.buses:
        cmds = (list(b.enter) + list(b.leave) + ([b.confirm[0]] if b.confirm else [])
                + ([b.enter_confirm[0]] if b.enter_confirm else []))
        for c in cmds:
            if c not in BUS_CMDS:
                bad(f"bus {b.name}: adapter command {c!r} is not exactly one of the core bus-switch commands "
                    f"({', '.join(BUS_CMDS)})")
        if b.confirm and (len(b.confirm) != 2 or not re.fullmatch(r"[0-9A-Z]{1,8}", str(b.confirm[1]))):
            bad(f"bus {b.name}: confirm must be (command, expected reply) with a plain expected reply")
        if b.enter_confirm and (len(b.enter_confirm) != 2 or b.enter_confirm[0] != "STPR"
                                or not re.fullmatch(r"[0-9A-Z]{1,8}", str(b.enter_confirm[1]))
                                or (b.confirm and b.enter_confirm[1] == b.confirm[1])):
            bad(f"bus {b.name}: enter_confirm must be ('STPR', <this bus's preset>), different from the default's")
        if b.default and b.enter_confirm:
            bad(f"default bus {b.name} can't have switch commands")
        if b.default and (b.enter or b.leave):
            bad(f"default bus {b.name} can't have switch commands")
        if not b.default and not (b.enter and b.leave):
            bad(f"bus {b.name} needs enter and leave commands")
        if not b.default:
            ret = DEFAULT_BUS_RETURN.get(p.default_bus().protocol)
            if ret is None:
                bad(f"bus {b.name}: core doesn't know how to return to default protocol "
                    f"{p.default_bus().protocol}, so no bus switch is allowed")
            if tuple(b.leave) != (ret[0],):
                bad(f"bus {b.name}: leave must be exactly {ret[0]!r} (back to the default bus)")
            if tuple(b.confirm) != ("STPR", ret[1]):
                bad(f"bus {b.name}: confirm must be ('STPR', {ret[1]!r}) to prove the adapter is back")
    seen, names = set(), set()
    responses = {m.response_id for m in p.modules}
    for m in p.modules:
        if m.name in names:
            bad(f"module name {m.name} used twice (a module on two buses needs two names, e.g. {m.name}-HS)")
        names.add(m.name)
        if not (_hex(m.request_id, 3) and _hex(m.response_id, 3)):
            bad(f"module {m.name}: request/response IDs must be CAN 11-bit (3 upper-case hex digits)")
        q, r = int(m.request_id, 16), int(m.response_id, 16)
        if m.request_id == DEFAULT_HEADER or m.response_id == DEFAULT_HEADER:
            bad(f"module {m.name}: {DEFAULT_HEADER} is the functional broadcast ID, not a module")
        if not REQUEST_ID_RANGE[0] <= q <= REQUEST_ID_RANGE[1] or q in OBD_RESPONSE_IDS:
            bad(f"module {m.name}: request ID {m.request_id} is outside core's diagnostic request range "
                f"({REQUEST_ID_RANGE[0]:X}-{REQUEST_ID_RANGE[1]:X}, not the OBD response IDs "
                f"{OBD_RESPONSE_IDS[0]:X}-{OBD_RESPONSE_IDS[-1]:X})")
        if not RESPONSE_ID_RANGE[0] <= r <= RESPONSE_ID_RANGE[1]:
            bad(f"module {m.name}: response ID {m.response_id} is outside core's diagnostic range "
                f"({RESPONSE_ID_RANGE[0]:X}-{RESPONSE_ID_RANGE[1]:X})")
        if q == r:
            bad(f"module {m.name}: request and response ID are the same")
        if r != q + 8:
            bad(f"module {m.name}: response ID must be request ID + 8 ({q + 8:03X}): the adapter sends ISO-TP "
                "flow control to response - 8, which must be this module's request ID")
        if m.request_id in responses:
            bad(f"module {m.name}: request ID {m.request_id} is another module's response ID")
        if not p.bus(m.bus):
            bad(f"module {m.name}: unknown bus {m.bus}")
        if (m.bus, m.request_id) in seen:
            bad(f"module {m.name}: request ID {m.request_id} used twice on {m.bus}")
        seen.add((m.bus, m.request_id))
        if m.presence_did and not _hex(m.presence_did, 4):
            bad(f"module {m.name}: presence DID must be 4 hex digits")
    if p.dtc_mask:
        if not _hex(norm(p.dtc_mask), 2) or norm(p.dtc_mask) != p.dtc_mask:
            bad("dtc_mask must be one status-mask byte (2 upper-case hex digits)")
        if int(p.dtc_mask, 16) & DTC_MASK_REQUIRED != DTC_MASK_REQUIRED:
            # a narrower mask (00, 04, 08...) gets "59 02 <avail>" with no records back: a false "no codes"
            bad(f"dtc_mask {p.dtc_mask} must include bits 0, 2 and 3 (failing now, pending, confirmed): "
                f"mask & {DTC_MASK_REQUIRED:02X} == {DTC_MASK_REQUIRED:02X}")
        if "1902" not in map(norm, p.services):
            bad("dtc_mask needs service 1902 (DTCs by status mask) in services")
    if not _dtc_form_ok(p.dtc_form):
        bad("dtc_form must be literal text plus exactly one {code} and one {ft} (no attribute, index, conversion "
            "or format spec; no | ` { } or control characters in the text)")
    for d in p.dids:
        if not _hex(d.did, 4):
            bad(f"DID {d.did}: must be 4 hex digits")
        if not p.module(d.module):
            bad(f"DID {d.did}: unknown module {d.module}")
        if not 1 <= d.nbytes <= 8 or not d.div:
            bad(f"DID {d.did}: bad size or divisor")
    cols = set()
    for x in p.log_dids:
        d = p.did(x)
        if d is None:
            bad(f"log DID {x}: not in the DID table")
        if not LOG_COLUMN.fullmatch(d.column or ""):
            bad(f"log DID {x}: needs a log column name (lowercase, unit suffix, e.g. coolant_C), not {d.column!r}")
        if d.column in cols:
            bad(f"log DID {x}: column {d.column} used twice")
        cols.add(d.column)
        if not is_engine_module(p, d.module):
            bad(f"log DID {x}: module {d.module} isn't the engine module ({ENGINE_REQUEST_ID} on the default bus); "
                "the logger addresses nothing else")
    return p


def is_engine_module(p, name):
    """The module the logger may address: the engine ECU (ENGINE_REQUEST_ID) on the profile's default bus."""
    m = p.module(name)
    return bool(m) and m.bus == p.default_bus().name and m.request_id == ENGINE_REQUEST_ID


# ----------------------------------------------------------------------------------------------- registry
def load_profiles():
    """Every make profile under tools/makes, validated (a bad one raises ProfileError: never half-loaded)."""
    import makes
    return [validate(p) for p in makes.profiles()]


def select(make=None, vin=None, profiles=None):
    """The profile for this make (when written), else for this VIN's WMI; None = generic OBD-II only."""
    profiles = [validate(p) for p in profiles] if profiles is not None else load_profiles()
    if make:
        m = make.strip().lower()
        return next((p for p in profiles if m in (n.lower() for n in p.names)), None)
    wmi = (vin or "").strip().upper()[:3]
    if len(wmi) == 3 and wmi.isalnum():
        return next((p for p in profiles if wmi in p.wmis), None)
    return None


MAKE_LINE = re.compile(r"^\s*(?:[-*]\s*)?\**make\**\s*:\s*\**\s*([A-Za-z][A-Za-z .'-]*?)\s*\**\s*$", re.I | re.M)
VIN_TEXT = re.compile(r"(?<![A-Z0-9*])([A-HJ-NPR-Z0-9]{3}[A-HJ-NPR-Z0-9*]{14})(?![A-Z0-9*])")


def vehicle_make(vehicle_dir):
    p = Path(vehicle_dir) / "profile.md"
    if not p.is_file():
        return None
    m = MAKE_LINE.search(p.read_text(encoding="utf-8", errors="replace"))
    return m.group(1) if m else None


def vehicle_vin(vehicle_dir):
    """VIN (possibly masked) from the newest scan JSON, else profile.md."""
    for j in sorted((Path(vehicle_dir) / "scans").glob("scan_*.json"), reverse=True):
        try:
            v = json.loads(j.read_text(encoding="utf-8")).get("vin")
        except (OSError, ValueError, AttributeError):
            continue
        if v:
            return v
    p = Path(vehicle_dir) / "profile.md"
    if p.is_file():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if "VIN" in line:
                m = VIN_TEXT.search(line)
                if m:
                    return m.group(1)
    return None


def for_vehicle(vehicle_dir, profiles=None):
    """(profile or None, how it was chosen in plain words)."""
    make = vehicle_make(vehicle_dir)
    if make:
        p = select(make=make, profiles=profiles)
        return p, (f"make {make} from profile.md" if p else f"make {make} from profile.md: no make profile")
    vin = vehicle_vin(vehicle_dir)
    p = select(vin=vin, profiles=profiles)
    if p:
        return p, f"VIN WMI {vin[:3]}"
    return None, ("no make in profile.md and no VIN with a known WMI" if not vin
                  else f"VIN WMI {vin[:3]}: no make profile")


# ----------------------------------------------------------------------------------------------- guard
def guard(profile, bus, request_id, request):
    """None if this request may go to (bus, request_id); else the reason it is refused. Allow-list."""
    c = norm(request)
    if profile is None:
        return "no make profile for this car: generic OBD-II only, no enhanced reads"
    if c.startswith(("AT", "ST")):
        return "adapter command typed as a request: the module command composes its own adapter commands"
    if not _hex(c) or len(c) % 2:
        return "not a hex request (whole bytes)"
    sid = c[:2]
    if sid in CORE_BLOCKED:
        return f"service {sid} = {CORE_BLOCKED[sid]}: blocked in core, no make profile can allow it"
    if not profile.bus(bus):
        return f"bus {bus} is not in the {profile.make} profile"
    mod = profile.module_at(bus, request_id)
    if not mod:
        return f"request ID {norm(request_id) or '(none)'} on {bus} is not in the {profile.make} module table"
    key = next((k for k in map(norm, profile.services) if c.startswith(k)), None)
    if key is None:
        return f"service {sid} is not a read the {profile.make} profile names"
    if len(c) != ENABLEABLE[key]:
        if key == "22" and len(c) > 6:
            return "one DID per request (this asks for more than one)"
        return f"service {key} request must be {ENABLEABLE[key] // 2} bytes"
    if key == "22":
        did = c[2:]
        if not profile.did(did, mod.name) and did != (mod.presence_did or ""):
            return f"DID {did} is not in the {profile.make} profile for the {mod.name}"
    return None


# ----------------------------------------------------------------------------------------------- replies
@dataclass
class Reply:
    status: str                 # ok | not_supported | service_not_supported | refused | no_answer | unreadable
    data: list = field(default_factory=list)  # positive reply bytes after the service byte (22: after the DID)
    nrc: int = None
    lines: list = field(default_factory=list)


def _pending(msg):
    return len(msg) >= 3 and msg[0] == 0x7F and msg[2] == 0x78


def classify(lines, module, request):
    """Reply lines (ATH1) for one request -> Reply. Only frames from the module's response ID count."""
    c = norm(request)
    sid = int(c[:2], 16)
    msgs = sd.ecu_messages(lines).get(module.response_id, [])
    finals = [m for m in msgs if not _pending(m)]
    if not finals:
        return Reply("no_answer", lines=list(lines))
    if sd._short_can([l for l in lines if l.split()[:1] == [module.response_id]]):
        return Reply("unreadable", lines=list(lines))
    m = finals[-1]
    if len(m) >= 3 and m[0] == 0x7F and m[1] == sid:
        st = {0x31: "not_supported", 0x11: "service_not_supported", 0x12: "service_not_supported"}
        return Reply(st.get(m[2], "refused"), nrc=m[2], lines=list(lines))
    if not m or m[0] != sid + 0x40:
        return Reply("unreadable", lines=list(lines))
    # The positive reply echoes what was asked: 22 -> the DID, 19 01/19 02 -> the sub-function, 3E 00 -> 00.
    # Anything else (e.g. 59 04 for a 19 02 request) is an answer to another question: unreadable, never ok.
    echo = bytes.fromhex(c[2:6]) if c[:2] == "22" else bytes.fromhex(c[2:4]) if c[:2] in ("19", "3E") else b""
    if bytes(m[1:1 + len(echo)]) != echo:
        return Reply("unreadable", lines=list(lines))
    skip = len(echo) if c[:2] == "22" else 0  # data: 22 after the DID; 19/3E after the service byte (as before)
    return Reply("ok", data=list(m[1 + skip:]), lines=list(lines))


# ----------------------------------------------------------------------------------------------- transport
class ModuleLink:
    """Talk to one module at a time through the adapter, and always put the adapter back.

        with ModuleLink(elm, profile) as link:
            reply = link.request(profile.module("ENG"), "22 ABCD")   # one DID from the profile

    elm: anything with cmd(text, wait) -> [lines] (obd_tool.Elm), optionally more(wait) -> [lines] for a reply
    still coming after 7F xx 78. Per module it sends ATH1 (once), ATSH <request ID>, ATCRA <response ID>; the
    adapter's automatic ISO-TP flow control then goes to response ID - 8 (OBDLink FRPM section 12). On a module
    on another bus it first sends that bus's `enter` commands. On exit (normal, error, Ctrl-C) it sends ATCRA,
    ATSH 7DF, ATH0 and, if it switched, the bus's `leave` + `confirm`. `restored` is True only when all of that
    went through (each restore command answered OK, the bus confirm answered as expected).

    A caller that shares the adapter with its own setup (obd_log runs with ATH1 on) must re-send that setup
    after the link closes: restore leaves headers off, the receive filter reset and re-armed, and header 7DF."""

    def __init__(self, elm, profile, wait=2.0):
        self.elm, self.profile, self.wait = elm, validate(profile), wait
        self.default = profile.default_bus()
        self._bus, self._target, self._h1 = self.default, None, False
        self.restored = None
        self.restore_problems = []
        self.entered = []  # extra buses this link switched to (restore then leaves and confirms the default)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.restore()
        return False

    def _send(self, cmd):
        """The one place this link writes to the adapter. A control character (CR, LF, NUL...) would split or
        corrupt the command, so it is refused before anything is written."""
        if re.search(r"[\x00-\x1f\x7f]", cmd):
            raise Refused(f"adapter command {cmd!r} contains a control character")
        if not LINK_CMDS.fullmatch(cmd):
            raise Refused(f"adapter command {cmd!r} is not one the module link sends (LINK_CMDS allow-list)")
        return self.elm.cmd(cmd, wait=self.wait)

    @staticmethod
    def _core(cmd):
        """Core's own string for a profile's bus command (validated to be exactly one of BUS_CMDS)."""
        return BUS_CMDS[BUS_CMDS.index(cmd)]

    def _switch(self, bus):
        if bus.name == self._bus.name:
            return
        self._target = None
        if not self._bus.default:
            self._leave()
        if not bus.default:
            changed = False  # has any enter command taken effect (or might it have)?
            for c in bus.enter:
                cmd = self._core(c)
                try:
                    r = self._send(cmd)
                except BaseException:
                    self._mark(bus)  # sent, reply unknown: it may have switched, so restore must leave it
                    raise
                if any(l.strip().upper() == "OK" for l in r):
                    changed = True
                    self._mark(bus)
                    continue
                if any(l.strip() == "?" for l in r) and not changed:
                    # the adapter rejected the command: it never left the default bus, so there is nothing to
                    # leave (a plain ELM327 answers ? to STP 33 / STPR as well: sending them would be a false
                    # "not restored")
                    raise BusError(f"{bus.name} {UNAVAILABLE} ({cmd} answered ?)", bus=bus.name,
                                   unavailable=True)
                self._mark(bus)  # an unexpected reply: state unknown, leave it to be safe
                raise BusError(f"{bus.name}: couldn't switch ({cmd}: expected OK, got "
                               f"{' | '.join(r) if r else 'no reply'})", bus=bus.name)
            if bus.enter_confirm:
                cmd, want = self._core(bus.enter_confirm[0]), str(bus.enter_confirm[1])
                why = self._step(cmd, want)
                if why:  # switched on paper only: nothing heard there would mean anything
                    raise BusError(f"{bus.name} switch not confirmed ({why}): treated as not available, its "
                                   "modules unknown", bus=bus.name, unavailable=True)

    def _mark(self, bus):
        """From here on the adapter is (or may be) on `bus`: restore must leave it and confirm the default."""
        self._bus = bus
        if bus.name not in self.entered:
            self.entered.append(bus.name)

    def _leave_steps(self):
        steps = [(self._core(c), "OK") for c in self._bus.leave]
        if self._bus.confirm:
            steps.append((self._core(self._bus.confirm[0]), str(self._bus.confirm[1])))
        return steps

    def _step(self, cmd, want):
        """Send one adapter command; None when its reply has the expected line, else what went wrong."""
        r = self._send(cmd)
        if any(l.strip().upper() == want for l in r):
            return None
        return f"{cmd}: expected {want}, got {' | '.join(r) if r else 'no reply'}"

    def _leave(self):
        for cmd, want in self._leave_steps():
            why = self._step(cmd, want)
            if why:
                raise BusError(f"couldn't get back to {self.default.name}: {why}")
        self._bus = self.default

    def request(self, module, request):
        """Send one guarded request to `module` (the profile's own Module, or its name) -> Reply. Every request is
        resolved through the profile by name; an unknown name or a Module that differs from the profile's entry
        (another response ID, bus or request ID) raises Refused before anything is written."""
        name = module.name if isinstance(module, Module) else module
        mod = self.profile.module(name) if isinstance(name, str) else None
        if mod is None:
            raise Refused(f"module {name} is not in the {self.profile.make} profile")
        if isinstance(module, Module) and module != mod:
            # Only the profile's own entry: a caller's copy with another response ID, bus or request ID
            # would steer ATCRA / flow control or the bus switch outside what validate() checked.
            raise Refused(f"module {name} doesn't match the {self.profile.make} profile's entry "
                          "(pass the profile's own Module or its name)")
        why = guard(self.profile, mod.bus, mod.request_id, request)
        if why:
            raise Refused(why)
        self._switch(self.profile.bus(mod.bus))
        if self._target != mod:  # keyed on the resolved entry, not just its name
            self._target = None  # until every setup step answered OK
            steps = ([] if self._h1 else [("ATH1", "OK")]) + [(f"ATSH {mod.request_id}", "OK"),
                                                              (f"ATCRA {mod.response_id}", "OK")]
            for cmd, want in steps:
                why = self._step(cmd, want)
                if why:
                    raise LinkError(f"adapter setup for the {mod.name} failed ({why}); nothing was asked")
                if cmd == "ATH1":
                    self._h1 = True
            self._target = mod
        c = norm(request)
        lines = self._send(f"{c[:2]} {c[2:]}".strip())
        rep = classify(lines, mod, c)
        msgs = sd.ecu_messages(lines).get(mod.response_id, [])
        if rep.status == "no_answer" and msgs and all(_pending(m) for m in msgs):  # busy: keep listening
            more = getattr(self.elm, "more", None)
            end = time.time() + PENDING_WAIT
            while more and time.time() < end:
                extra = more(min(1.0, PENDING_WAIT))
                lines = lines + extra
                rep = classify(lines, mod, c)
                if rep.status != "no_answer":
                    break
                if not extra:
                    time.sleep(0.05)
        return rep

    def restore(self, headers_on=False, before_step=None):
        """Put the adapter back the way the other tools expect. Every step is sent even if an earlier one
        failed or a second Ctrl-C arrives; each failing step is named in restore_problems ("ATSH 7DF: expected
        OK, got ?"). A Ctrl-C during restore is re-raised after the last step.
        headers_on=True: back to a logger's running state instead (obd_log --enhanced between batches): receive
        filter off, header 7DF and ATH1 (sent, not assumed: an adapter that reset mid-batch comes back with headers off).
        before_step(): called before each step (obd_log's heartbeat while it retries a silent adapter)."""
        self.restore_problems = []
        steps = [("ATCRA", "OK")]
        if self._bus.default:   # re-arm the hardware filter (REARM_PROTOCOLS); `leave` (STP 33) does it otherwise
            steps.append((f"ATTP {self.default.protocol}", "OK"))
        steps += [(f"ATSH {DEFAULT_HEADER}", "OK"), ("ATH1" if headers_on else "ATH0", "OK")]
        if not self._bus.default:
            steps += self._leave_steps()
        stop = None
        for cmd, want in steps:
            try:
                if before_step:
                    before_step()
                why = self._step(cmd, want)
            except KeyboardInterrupt as ex:
                why, stop = f"{cmd}: interrupted during restore", stop or ex
            except BaseException as ex:  # noqa: BLE001  (report it; keep restoring)
                why = f"{cmd}: {ex or type(ex).__name__}"
            if why:
                self.restore_problems.append(why)
        self._bus, self._target = self.default, None
        self._h1 = headers_on and not self.restore_problems
        self.restored = not self.restore_problems
        if stop:
            raise stop
        return self.restored


def read_did(link, did):
    """One DID through a ModuleLink -> {did, name, status, value, unit, raw, nrc}. value is None unless the
    module answered with exactly the bytes the table expects."""
    rep = link.request(did.module, f"22{did.did}")
    status, value = rep.status, None
    if status == "ok":
        value = did.decode(rep.data)
        if value is None:
            status = "unreadable"
    return {"did": did.did, "name": did.name, "module": did.module, "status": status, "value": value,
            "unit": did.unit, "raw": " ".join(f"{b:02X}" for b in rep.data) if status == "ok" else None,
            "nrc": rep.nrc}


# ----------------------------------------------------------------------------------------------- per-car support
def load_support(vehicle_dir):
    p = Path(vehicle_dir) / SUPPORT_FILE
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}


SUPPORT_STATUS = {"ok": "supported"}


def record_support(vehicle_dir, profile, results, checked):
    """Merge this run's answers into <vehicle>/module_support.json (status per DID with the date checked)."""
    data = load_support(vehicle_dir) or {"schema": 1}
    data["make"] = profile.make
    data["checked"] = checked
    mods = data.setdefault("modules", {})
    for r in results:
        m = profile.module(r["module"])
        entry = mods.setdefault(m.name, {})
        entry.update(request_id=m.request_id, response_id=m.response_id, bus=m.bus)
        entry.setdefault("dids", {})[r["did"]] = {"status": SUPPORT_STATUS.get(r["status"], r["status"]),
                                                   "checked": checked}
    p = Path(vehicle_dir) / SUPPORT_FILE
    p.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return p


def supported_dids(vehicle_dir, profile):
    """DIDs this car answered before (per module_support.json), in profile order; None if never probed."""
    sup = load_support(vehicle_dir)
    if not sup or sup.get("make") != profile.make:
        return None
    mods = sup.get("modules", {})
    return [d for d in profile.dids
            if mods.get(d.module, {}).get("dids", {}).get(d.did, {}).get("status") == "supported"]
