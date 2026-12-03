#!/usr/bin/env python3
"""Trouble codes from every module in the make profile's table (Ford: HS-CAN: ABS, airbag, cluster, steering,
seat-weight sensor, SYNC...; MS-CAN, #81: body module, audio, climate, front controls...), read-only.
Make-neutral: the read is UDS service 19 (ISO 14229-1, ReadDTCInformation); the status mask, the way codes are
printed and their source come from the make profile (dtc_mask / dtc_form / dtc_source). This file has no make's
IDs and no adapter protocol command. Run it as `./diag <vehicle> obd_tool scan --modules` (key ON): the
codes land in the scan's .md and .json next to the engine codes.

Buses: the default bus first, then each extra bus the profile names, once (the profile's enter command, e.g.
Ford STP 53; on every exit the leave + confirm, STP 33 then STPR = 33). "?" to the enter command = that bus's
modules "couldn't read: <bus> not available on this adapter or firmware", and the read carries on. A make with no
extra bus never switches. Read with the car parked, key on; drive logging never does this.

Per module in the profile's table, through make_profile's guard and one ModuleLink (ATSH / ATCRA, restored on
every exit): one request, 19 02 <mask> (DTCs by status mask; no length byte in front:
`03 19 02 8F` is refused with 7F 03 11). Modules discovery (#79) found silent on 2+ dates (module_states() ==
no_answer) are skipped; `--all` asks them too; unknown modules are asked.

Only a complete, fully decoded positive reply from the module's own response ID, 59 02 <availability mask> then
4-byte records (3 DTC bytes + 1 status byte), counts as a code list; with no records it is "no codes". Anything
else is "couldn't read", never "no codes" and never a partial list: silence / NO DATA, a reply from another ID, a
cut-short multi-frame (ISO-TP) reply, a length that isn't whole records, a negative reply (7F 19 xx), and adapter
errors (CAN ERROR, BUS ERROR, BUFFER FULL, ?, an empty reply). 7F 19 11 / 12 / 31 = "this module doesn't support
the UDS code read": recorded, and no other service is tried.

DTC bytes: the first two are the usual letter + 4 digits (bits 7-6 of byte 1: 00 P, 01 C, 10 B, 11 U), the third
is the failure type (Ford prints `B1A89:13`). Status byte (ISO 14229-1 DTCStatusMask, explained at
https://dbcutility.com/blog/uds-dtc-0x19-status-byte/): bit 0 testFailed (failing now), bit 1 failed this
operation cycle, bit 2 pending, bit 3 confirmed (stored), bit 7 warning indicator (lamp) requested. Descriptions:
SAE generic codes only (P0/P2/P34-P39/B0/B3/C0/C3/U0/U3, from python-OBD's table); manufacturer codes say
"description not looked up". Never clears: service 14 stays blocked in core.
"""
import re

import make_profile as mp
import module_discover as mdisc
import scan_data as sd

STATUS_BITS_SOURCE = "https://dbcutility.com/blog/uds-dtc-0x19-status-byte/"
NOT_LOOKED_UP = "description not looked up"
STATUS_BITS = ((0, "failing_now"), (1, "failed_this_cycle"), (2, "pending"), (3, "stored"), (7, "lamp"))
UNSUPPORTED = {0x11, 0x12, 0x31}  # service / sub-function not supported, request out of range
READABLE = ("codes", "no_codes")
TEXT = {"no_answer": "couldn't read: no answer", "unreadable": "couldn't read: reply cut short or malformed",
        "not_asked": "not asked"}


# ----------------------------------------------------------------------------------------------- decode
def dtc_code(a, b):
    """First two DTC bytes -> letter + 4 hex digits (SAE J2012 / ISO 15031-6), e.g. 9A 89 -> B1A89."""
    return "PCBU"[a >> 6] + str((a >> 4) & 3) + f"{a & 0xF:X}{b:02X}"


def status_flags(st):
    return {name: bool(st >> bit & 1) for bit, name in STATUS_BITS}


def _generic(code):
    l, d = code[0], code[1]
    if l == "P":
        return d in "02" or code[1:3] in ("34", "35", "36", "37", "38", "39")
    return d in "03"


def describe(code):
    """SAE description for a generic code (python-OBD's table), else NOT_LOOKED_UP. Never a guess."""
    if not _generic(code):
        return NOT_LOOKED_UP
    try:
        from obd.codes import DTC
    except ImportError:
        return NOT_LOOKED_UP
    return DTC.get(code) or NOT_LOOKED_UP


def decode_records(data, form="{code}:{ft}"):
    """Data of a 59 reply after the service byte: 02 <availability mask> <records> -> (mask, [record dicts]).
    ValueError unless it is exactly that with whole 4-byte records: never a partial list."""
    data = list(data or [])
    if len(data) < 2 or data[0] != 0x02:
        raise ValueError("not a 19 02 reply")
    recs = data[2:]
    if len(recs) % 4:
        raise ValueError(f"{len(recs)} record bytes is not whole 4-byte records")
    out = []
    for i in range(0, len(recs), 4):
        a, b, ft, st = recs[i:i + 4]
        dtc = dtc_code(a, b)
        out.append({"code": form.format(code=dtc, ft=f"{ft:02X}"), "dtc": dtc, "failure_type": f"{ft:02X}",
                    "status": f"{st:02X}", **status_flags(st), "description": describe(dtc)})
    return data[1], out


def request_for(profile):
    return "1902" + mp.norm(profile.dtc_mask)


def readable(result):
    return result.get("result") in READABLE


# ----------------------------------------------------------------------------------------------- read
def _blank(m, result, text=None):
    return {"module": m.name, "request_id": m.request_id, "response_id": m.response_id, "bus": m.bus,
            "note": m.note, "result": result, "result_text": text or TEXT.get(result, result), "nrc": None,
            "availability_mask": None, "codes": [], "stored": None, "pending": None, "failing_now": None,
            "raw": []}


def read_module(link, module, profile):
    """One 19 02 <mask> through the link -> result dict. result: codes | no_codes | unsupported | refused |
    no_answer | unreadable | adapter_error. stored/pending/failing_now are lists only when readable, else None."""
    rep = link.request(module, request_for(profile))
    r = _blank(module, rep.status)
    r["raw"] = list(rep.lines)
    err = mdisc.adapter_error(rep.lines)
    if err:
        r.update(result="adapter_error", result_text=f"couldn't read: adapter error ({err})")
        return r
    msgs = sd.ecu_messages(rep.lines).get(module.response_id, [])
    finals = [x for x in msgs if not (x[:1] == [0x7F] and x[2:3] == [0x78])]  # busy (7F xx 78) isn't an answer
    if rep.status == "ok" and len(finals) != 1:  # two answers to one question: neither can be trusted as complete
        r.update(result="unreadable", result_text=f"couldn't read: {len(finals)} replies to one request")
        return r
    if rep.status == "ok":
        try:
            mask, recs = decode_records(rep.data, profile.dtc_form)
        except ValueError as ex:
            r.update(result="unreadable", result_text=f"couldn't read: {ex}")
            return r
        n = len(recs)
        r.update(result="codes" if recs else "no_codes", availability_mask=f"{mask:02X}", codes=recs,
                 result_text=f"{n} code{'s' if n != 1 else ''}" if recs else "no codes",
                 stored=[c["code"] for c in recs if c["stored"]], pending=[c["code"] for c in recs if c["pending"]],
                 failing_now=[c["code"] for c in recs if c["failing_now"]])
        return r
    if rep.nrc is not None:
        r["nrc"] = f"{rep.nrc:02X}"
        if rep.nrc in UNSUPPORTED:
            r.update(result="unsupported", result_text=f"doesn't support the UDS code read (7F 19 {rep.nrc:02X})")
        else:
            r.update(result="refused", result_text=f"couldn't read: refused (7F 19 {rep.nrc:02X})")
        return r
    r["result"] = "no_answer" if rep.status == "no_answer" else "unreadable"
    r["result_text"] = TEXT[r["result"]]
    return r


def targets(profile):
    """Modules asked: the profile's whole table, default bus first, then each extra bus (one switch per bus)."""
    return profile.modules_in_bus_order()


SILENT_BUS = "no module answered (the bus may not be wired or reachable here)"


def heard_from(r):
    """True when the module transmitted from its own response ID this run (codes, no codes, a refusal or an
    unreadable reply from that ID). no_answer and adapter errors are not hearing from it."""
    if r["result"] in ("codes", "no_codes", "unsupported", "refused"):
        return True
    return r["result"] == "unreadable" and bool(sd.ecu_messages(r.get("raw") or []).get(r["response_id"]))


def read_all(elm, profile, vehicle_dir, all_=False, report=None, chosen_by=""):
    """Read codes from every target module through one ModuleLink -> result dict (see record()). The link is
    built (profile validated) before any byte is sent; ATDPN, the reads and the restore sit in one try/finally.
    Skips only modules module_states() calls no_answer, unless all_."""
    res = {"read": False, "make": profile.make, "chosen_by": chosen_by, "reason": None, "modules": {},
           "interrupted": False, "error": None, "restored": None, "restore_problems": [], "protocol": None,
           "buses": [], "bus_status": {}, "skipped_buses": {}, "switched": [], "silent_buses": []}
    if not profile.dtc_mask or "1902" not in map(mp.norm, profile.services):
        res["reason"] = f"the {profile.make} profile doesn't name a module code read (19 02 status mask)"
        return res
    link = mp.ModuleLink(elm, profile)  # validates: a bad profile stops here, before any byte is sent
    bus = profile.default_bus()
    todo = targets(profile)
    states = mdisc.module_states(vehicle_dir, profile)
    res.update(read=True, bus=bus.name, request=" ".join(re.findall("..", request_for(profile))),
               dtc_source=profile.dtc_source,
               buses=[b.name for b in profile.bus_order() if any(m.bus == b.name for m in todo)])
    for m in todo:
        res["modules"][m.name] = _blank(m, "not_asked")
    ask = None  # the modules this run means to ask (todo minus those discovery found silent), once ATDPN is OK
    try:
        try:
            dpn = " ".join(elm.cmd("ATDPN")).strip().upper()
            res["protocol"] = dpn
            if dpn.lstrip("A") != bus.protocol:
                res["error"] = (f"module codes need protocol {bus.protocol} on {bus.name} (ISO 15765-4 CAN 11-bit); "
                                f"this car reports ATDPN {dpn or '?'}. Nothing was sent to a module.")
            else:
                ask = []
                for m in todo:
                    if not all_ and states.get(m.name) == "no_answer":
                        res["modules"][m.name]["result_text"] = (
                            f"not asked: no answer to `module discover` on {mdisc.SKIP_AFTER_DATES}+ dates "
                            "(`--all` asks anyway)")
                        continue
                    ask.append(m)

                def one(link_, m):
                    r = read_module(link_, m, profile)
                    res["modules"][m.name] = r
                    return r
                _, skipped = mdisc.each_module(link, ask, one, report=report)
                for b, why in skipped.items():
                    res["skipped_buses"][b] = why
                    for m in ask:
                        if m.bus == b:
                            res["modules"][m.name]["result_text"] = f"couldn't read: {why}"
        except KeyboardInterrupt:
            res["interrupted"] = True
        except (mp.Refused, mp.LinkError, OSError) as ex:
            res["error"] = str(ex)
    finally:
        try:
            link.restore()
        except KeyboardInterrupt:
            res["interrupted"] = True
        res["restored"], res["restore_problems"] = bool(link.restored), list(link.restore_problems)
        res["switched"] = list(link.entered)
    asked = [{"module": n} for n, r in res["modules"].items() if r["result"] != "not_asked"]
    res["bus_status"] = mdisc.bus_status(profile, todo if ask is None else ask, asked, res["skipped_buses"],
                                         "Ctrl-C" if res["interrupted"] else ("error" if res["error"] else None))
    # module_discover.silent_buses()'s rule: a bus read to the end where no module answered can't be told from
    # a bus that isn't wired or reachable here, so say so instead of a plain "read". The default bus counts as
    # heard: its protocol (ATDPN) was detected from the engine's answer, as discovery counts 0100.
    heard = {r["bus"] for r in res["modules"].values() if heard_from(r)} | {bus.name}
    asked_buses = {r["bus"] for r in res["modules"].values() if r["result"] != "not_asked"}
    for b in [b for b in res["buses"] if b in asked_buses - heard and res["bus_status"].get(b) == "read"]:
        res["bus_status"][b] = SILENT_BUS
        res["silent_buses"].append(b)
    if res["interrupted"] or res["error"]:
        why = "stopped (Ctrl-C)" if res["interrupted"] else "stopped on an error"
        for r in res["modules"].values():
            if r["result"] == "not_asked" and r["result_text"] == "not asked":
                r["result_text"] = f"not read ({why})"
    return res


# ----------------------------------------------------------------------------------------------- output
def _unread(res):
    return [n for n, r in res.get("modules", {}).items() if not readable(r)]


def record(res):
    """The scan JSON's `module_codes` block: per module name its result, codes, and stored / pending /
    failing_now lists (None = unknown, never [] for a module that couldn't be read)."""
    if not res.get("read"):
        return {"read": False, "reason": res.get("reason")}
    mods = {n: {k: v for k, v in r.items() if k != "module"} for n, r in res["modules"].items()}
    return {"read": True, "make": res["make"], "chosen_by": res.get("chosen_by"), "bus": res["bus"],
            "buses": res.get("buses", [res["bus"]]), "bus_status": res.get("bus_status", {}),
            "silent_buses": res.get("silent_buses", []), "switched": res.get("switched", []), "request": res["request"], "protocol": res["protocol"],
            "interrupted": res["interrupted"],
            "error": res["error"], "adapter_restored": res["restored"], "restore_problems": res["restore_problems"],
            "unread": _unread(res), "status_bits_source": STATUS_BITS_SOURCE, "dtc_source": res.get("dtc_source"),
            "modules": mods}


def _cell(r, key):
    if not readable(r):
        return "unknown"
    return ", ".join(r[key]) or "—"


def markdown(res):
    """Lines for the scan's `## Module codes` section."""
    if not res.get("read"):
        return ["## Module codes", f"Module codes: not read ({res.get('reason') or 'unknown reason'}). "
                "Their codes are unknown, not “no codes”."]
    mods = list(res["modules"].values())
    buses = res.get("buses") or [res["bus"]]
    lines = [f"## Module codes ({res['request']} on {' + '.join(buses)}, {res['make']} profile)",
             "Read-only: one UDS 19 02 (DTCs by status mask) per module, default session, through the module guard"
             + (f"; one bus at a time, the adapter put back on {res['bus']} after" if len(buses) > 1 else "")
             + ". Engine codes are above (Mode 03/07/0A).", "",
             "| Bus | Module | Request / response | Result | Stored | Pending | Failing now |",
             "|---|---|---|---|---|---|---|"]
    for r in mods:
        lines.append(f"| {r['bus']} | {r['module']} | {r['request_id']} / {r['response_id']} | {r['result_text']} | "
                     f"{_cell(r, 'stored')} | {_cell(r, 'pending')} | {_cell(r, 'failing_now')} |")
    codes = [(r["bus"], r["module"], c) for r in mods for c in r["codes"]]
    if codes:
        yn = {True: "yes", False: "no"}
        lines += ["", "| Bus | Module | Code | Status | Stored | Pending | Failing now | Lamp | Description |",
                  "|---|---|---|---|---|---|---|---|---|"]
        lines += [f"| {b} | {m} | {c['code']} | {c['status']} | {yn[c['stored']]} | {yn[c['pending']]} | "
                  f"{yn[c['failing_now']]} | {yn[c['lamp']]} | {c['description']} |" for b, m, c in codes]
    lines.append("")
    unread = _unread(res)
    if unread:
        lines.append(f"**Couldn't read {len(unread)} of {len(mods)} modules** ({', '.join(unread)}): their codes "
                     "are unknown, not “no codes”. A module that didn't answer may be an option this car doesn't "
                     "have, or asleep; it is not proof the system is OK.")
    for why in res.get("skipped_buses", {}).values():
        lines.append(f"**{why}:** its modules were not read; their codes are unknown.")
    for b in res.get("silent_buses", []):
        lines.append(f"**No module answered on {b} this run:** the bus may not be wired or reachable here, so its "
                     "modules' codes are unknown (not “no codes”).")
    if res["interrupted"]:
        lines.append("**Stopped early (Ctrl-C):** modules marked “not read” were not read.")
    if res["error"]:
        lines.append(f"**Stopped:** {res['error']}")
    lines.append(mdisc.restored_line(res["restored"], res["restore_problems"], res.get("switched"), res["bus"]))
    lines += ["", f"Status byte (ISO 14229-1, {STATUS_BITS_SOURCE}): bit 0 = failing now, bit 2 = pending, bit 3 = "
              "confirmed (stored), bit 7 = warning lamp requested. Code form and status mask: "
              f"{res.get('dtc_source') or res['make'] + ' profile'}. “no codes” only on a complete reply from the "
              "module's own ID. Codes in other modules can only be cleared with the owner's explicit approval in a "
              "later, separate change; this scan never clears anything."]
    return lines


def for_scan(elm, vehicle_dir, vin=None, all_=False):
    """obd_tool scan --modules: pick the make profile (profile.md make, else a VIN WMI, including the VIN this scan
    just read), read every module, print progress -> result dict for markdown() / record()."""
    profile, how = mp.for_vehicle(vehicle_dir)
    if profile is None and not mp.vehicle_make(vehicle_dir) and vin:
        profile = mp.select(vin=vin)
        how = f"VIN WMI {vin[:3]} from this scan" if profile else how
    if profile is None:
        return {"read": False, "reason": f"no make profile for this car: {how}"}
    print(f"Module codes ({profile.make} profile, {how}):")
    res = read_all(elm, profile, vehicle_dir, all_=all_, chosen_by=how,
                   report=lambda r: print(f"  {r['bus']:7s} {r['module']:8s} {r['result_text']}"))
    if not res.get("read"):
        print(f"  not read: {res['reason']}")
        return res
    for why in res.get("skipped_buses", {}).values():
        print(f"  {why}: those modules were not read.")
    for b in res.get("silent_buses", []):
        print(f"  No module answered on {b}: the bus may not be wired or reachable here; its codes are unknown.")
    if not res["restored"]:
        print(f"WARNING: couldn't confirm the adapter was restored ({'; '.join(res['restore_problems'])}). "
              "Unplug and replug the adapter before the next tool.")
    return res
