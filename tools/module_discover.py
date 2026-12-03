#!/usr/bin/env python3
"""Which modules answer on the default bus (Ford: HS-CAN, OBD pins 6 and 14), read-only. Make-neutral: the
candidate table, the presence identifier and the decode come from the vehicle's make profile; this file has no
make's IDs. Run it as `./diag <vehicle> module discover` (key ON).

Per candidate in the profile's module table (default bus, with a presence_did), through make_profile's guard
and ModuleLink (ATSH / ATCRA, restored on every exit):
  1. 22 <presence DID> (Ford: F188, software part number). A positive reply from the module's own response ID
     = answered; its data is decoded as ASCII (the part or software number).
  2. Otherwise, once: 3E 00 (tester present), only if the profile enables it. A 7E 00 from its own response
     ID = answered.
  3. Neither positive, but a well-formed 7F <sid> <NRC> came from its own response ID: "answered (refused: NRC
     xx)", present (only that module transmits from that ID) but no part number.
  Anything else (silence / NO DATA, a reply from another ID, a 7F cut short or malformed, busy 7F xx 78 that
  never resolves) = "no answer". Never "absent": an option the car doesn't have, a module asleep and a wrong address
  all look the same from here. A busy reply (7F xx 78) waits for the real one (ModuleLink).
The adapter's own reply timeout (ATST, ~200 ms by default) bounds each silent probe; no CAN ID outside the
table is ever addressed, because an unknown ID may be a normal network message that some module acts on.

Saves scans/modules_<stamp>.md + .json, then <vehicle>/module_inventory.json (per module: answered or no
answer, date checked, last date it answered, times of silent runs, answered_obd = the date it answered J1979 0100,
part number, confidence "checked on this car" once it has answered). module_states() turns that into present /
no_answer / unknown; later reads skip only no_answer (plain NO DATA on 2+ runs at least 20 h apart, never an
answer; an adapter error such as CAN ERROR never counts), `--all` asks all.
"""
import datetime as dt
import json
import sys
from pathlib import Path

import make_profile as mp
import scan_data as sd
from platform_util import open_new

INVENTORY_FILE = "module_inventory.json"
STAMP = "%Y-%m-%d_%H%M"
CHECKED = "checked on this car"


def candidates(profile):
    """Modules discovery may address: the profile's table on its default bus, those with a presence DID."""
    bus = profile.default_bus().name
    return [m for m in profile.modules if m.bus == bus and m.presence_did]


def part_number(data):
    """ASCII from a presence reply (padding 00 / FF / spaces trimmed); 'hex ..' when not printable; None if empty."""
    b = bytes(data or [])
    t = b.rstrip(b"\x00\xff ").lstrip(b" ")
    if not t:
        return None
    if all(0x20 <= c < 0x7F for c in t):
        return t.decode("ascii")
    return "hex " + " ".join(f"{c:02X}" for c in b)


def _nrc_text(rep):
    if rep.nrc is not None:
        return f"7F {rep.nrc:02X}"
    return mp.STATUS_TEXT[rep.status]


def answered(status):
    """True for "answered" and "answered (refused: NRC xx)": the module transmitted from its own response ID."""
    return str(status or "").startswith("answered")


def quiet(lines):
    """True when a reply is plain silence: NO DATA (SEARCHING... before it is fine). An empty reply, CAN ERROR,
    BUS ERROR, BUFFER FULL, ? and the like are adapter trouble, not silence."""
    return bool(lines) and all(sd._quiet_line(l) for l in lines) and \
        any(l.strip().upper().startswith("NO DATA") for l in lines)


def adapter_error(lines):
    """The first line that is neither data nor quiet status ('empty reply' when nothing came), else None."""
    if not lines:
        return "empty reply"
    return next((l.strip() for l in lines if not sd._data_line(l) and not sd._quiet_line(l)), None)


def probe(link, module):
    """One module -> result dict. A positive reply from its own response ID = answered (with part number); only
    a well-formed 7F from its own ID = "answered (refused: NRC xx)"; anything else = no answer. silent = every
    probe got plain NO DATA (only that may count toward skipping later); an adapter error is said so."""
    did = module.presence_did
    res = {"module": module.name, "request_id": module.request_id, "response_id": module.response_id,
           "bus": module.bus, "status": "no answer", "answered_by": None, "part_number": None}
    rep = link.request(module, f"22{did}")
    replies = [rep.lines]
    refusal = rep.nrc  # classify() sets nrc only for a whole 7F <sid> <nrc> from this module's response ID
    detail = [f"22 {did}: {_nrc_text(rep) if rep.status != 'ok' else 'answered'}"]
    if rep.status == "ok":
        res.update(status="answered", answered_by=f"22 {did}", part_number=part_number(rep.data))
    elif "3E00" in map(mp.norm, link.profile.services):
        rep = link.request(module, "3E00")
        replies.append(rep.lines)
        ok = rep.status == "ok" and rep.data == [0x00]
        detail.append(f"3E 00: {'answered' if ok else (_nrc_text(rep) if rep.status != 'ok' else 'unexpected reply')}")
        if ok:
            res.update(status="answered", answered_by="3E 00")
        elif refusal is None:
            refusal = rep.nrc
    if not answered(res["status"]) and refusal is not None:
        res.update(status=f"answered (refused: NRC {refusal:02X})", answered_by="negative reply (7F)")
    res["silent"] = not answered(res["status"]) and all(quiet(x) for x in replies)
    err = None if answered(res["status"]) else next((e for e in map(adapter_error, replies) if e), None)
    if err:
        res["status"] = f"no answer (adapter error: {err})"
    res["adapter_error"] = err
    res["detail"] = "; ".join(detail)
    return res


def discover(elm, profile, report=None, link=None):
    """Probe every candidate through one ModuleLink. -> {results, not_asked, interrupted, error, restored,
    restore_problems}. Ctrl-C and adapter errors stop the loop; the link restores the adapter either way."""
    todo = candidates(profile)
    results, interrupted, error = [], False, None
    link = link or mp.ModuleLink(elm, profile)
    try:
        with link:
            for m in todo:
                r = probe(link, m)
                results.append(r)
                if report:
                    report(r)
    except KeyboardInterrupt:
        interrupted = True
    except (mp.Refused, mp.LinkError, OSError) as ex:
        error = str(ex)
    asked = {r["module"] for r in results}
    return {"results": results, "not_asked": [m.name for m in todo if m.name not in asked],
            "interrupted": interrupted, "error": error, "restored": bool(link.restored),
            "restore_problems": list(link.restore_problems)}


# ----------------------------------------------------------------------------------------------- inventory
SKIP_AFTER_DATES = 2  # a module is "no_answer" (later reads may skip it) only after this many silent runs...
SKIP_SPAN_HOURS = 20  # ...the first and last at least this far apart (two runs across midnight don't count)
WHEN = "%Y-%m-%dT%H:%M"


def load_inventory(vehicle_dir):
    """<vehicle>/module_inventory.json, cleaned: {} unless the top level is a dict; a `modules` value that isn't
    a dict, and any module entry that isn't a dict, are dropped. A broken file never stops a read."""
    p = Path(vehicle_dir) / INVENTORY_FILE
    try:
        inv = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (OSError, ValueError):
        return {}
    if not isinstance(inv, dict):
        return {}
    mods = inv.get("modules")
    inv["modules"] = {k: v for k, v in mods.items() if isinstance(v, dict)} if isinstance(mods, dict) else {}
    return inv


def _times(entry):
    """Silent-run times (no_answer_at) that parse; anything else in the file is ignored."""
    d = entry.get("no_answer_at")
    out = []
    for x in d if isinstance(d, list) else []:
        try:
            out.append(dt.datetime.strptime(x, WHEN))
        except (TypeError, ValueError):
            continue
    return sorted(set(out))


def obd_responders(profile, lines):
    """Modules on the default bus whose response ID gave a positive 41 00 in this ATH1 reply to 0100."""
    ids = {h for h, ms in sd.ecu_messages(lines).items() if any(m[:2] == [0x41, 0x00] for m in ms)}
    bus = profile.default_bus().name
    return [m.name for m in profile.modules if m.bus == bus and m.response_id in ids]


def save_inventory(vehicle_dir, profile, results, checked, obd=(), when=None):
    """Merge this run into <vehicle>/module_inventory.json. Only modules asked this run get a status; a module
    in `obd` (answered J1979 0100 this run) gets answered_obd = today. An earlier answer is kept (last_answered,
    part number) when a module is silent today. A module that got plain NO DATA to every probe gets `when`
    (YYYY-MM-DDTHH:MM) added to no_answer_at, unless the module that answered 0100 had an adapter error this
    run (then nobody's silence counts)."""
    when = when or f"{checked}T00:00"
    voided = any(r.get("adapter_error") for r in results if r["module"] in set(obd))
    inv = load_inventory(vehicle_dir)
    if inv.get("make") != profile.make:
        inv = {"schema": 1, "modules": {}}
    inv.setdefault("schema", 1)
    inv.update(make=profile.make, bus=profile.default_bus().name, checked=checked)
    mods = inv["modules"]
    for r in results:
        m = profile.module(r["module"])
        prev = mods.get(m.name, {})
        now = answered(r["status"])
        last = checked if now else prev.get("last_answered")
        silent = [t.strftime(WHEN) for t in _times(prev)]
        if r.get("silent") and not voided and when not in silent:
            silent.append(when)
        mods[m.name] = dict(prev, **{
            "request_id": m.request_id, "response_id": m.response_id, "bus": m.bus,
            "status": r["status"], "checked": checked, "last_answered": last, "no_answer_at": silent,
            "answered_by": r["answered_by"] if now else prev.get("answered_by"),
            "part_number": r["part_number"] or prev.get("part_number"),
            "source": m.source, "detail": r["detail"]})
    for name in obd:
        m = profile.module(name)
        mods[name] = dict(mods.get(name, {}), request_id=m.request_id, response_id=m.response_id, bus=m.bus,
                          answered_obd=checked)
    for name, e in mods.items():
        m = profile.module(name)
        if m and (e.get("last_answered") or e.get("answered_obd")):
            e["confidence"] = CHECKED
        elif m:
            e["confidence"] = m.confidence
    p = Path(vehicle_dir) / INVENTORY_FILE
    p.write_text(json.dumps(inv, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return p


def entry_state(entry):
    """present: answered discovery, or answered J1979 0100, at least once. no_answer: an entry with no answer
    ever and plain NO DATA on at least SKIP_AFTER_DATES runs, first and last SKIP_SPAN_HOURS or more apart.
    unknown: anything else (no entry, one silent run, adapter errors, a partial run that never asked it)."""
    if not isinstance(entry, dict) or not entry:
        return "unknown"
    if entry.get("last_answered") or entry.get("answered_obd"):
        return "present"
    t = _times(entry)
    span = (t[-1] - t[0]).total_seconds() / 3600 if t else 0
    return "no_answer" if len(t) >= SKIP_AFTER_DATES and span >= SKIP_SPAN_HOURS else "unknown"


def module_states(vehicle_dir, profile):
    """{module name: present | no_answer | unknown} for every module in the profile. Only no_answer may be
    skipped by later reads (#80 too); unknown must still be asked."""
    inv = load_inventory(vehicle_dir)
    mods = inv.get("modules", {}) if inv.get("make") == profile.make else {}
    return {m.name: entry_state(mods.get(m.name)) for m in profile.modules}


def present_modules(vehicle_dir, profile):
    """Modules whose state is present (profile order), or None if discovery never ran for this make. For
    deciding what to skip, use module_states(): a module that isn't present may still be unknown."""
    inv = load_inventory(vehicle_dir)
    if not inv or inv.get("make") != profile.make:
        return None
    st = module_states(vehicle_dir, profile)
    return [m for m in profile.modules if st[m.name] == "present"]


# ----------------------------------------------------------------------------------------------- command
def _line(r):
    addr = f"{r['request_id']}/{r['response_id']}"
    extra = r["part_number"] or (f"(by {r['answered_by']})" if r["status"] == "answered" else "")
    return f"  {r['module']:8s} {addr:8s} {r['status']:10s} {extra}".rstrip()


def _headers_off(elm):
    """ATH0, checked. -> list of problems ([] = restored)."""
    try:
        r = elm.cmd("ATH0")
    except KeyboardInterrupt:
        return ["ATH0: interrupted"]
    except Exception as ex:  # noqa: BLE001  (report it)
        return [f"ATH0: {ex or type(ex).__name__}"]
    return [] if any(l.strip().upper() == "OK" for l in r) else [f"ATH0: expected OK, got {' | '.join(r) or 'no reply'}"]


def _say_restored(ok, problems):
    if ok:
        print("Adapter restored: yes (receive filter off, header 7DF, headers off).")
    else:
        print(f"Adapter restored: NO ({'; '.join(problems) or 'unknown'}). Unplug and replug the adapter before "
              "`obd_tool scan` or `obd_log`.")


def run(elm, profile, vehicle_dir, today=None, stamp=None, chosen_by=""):
    """Discovery through an open adapter -> (markdown path, json path). The ModuleLink is built (and the profile
    validated) before anything is sent. 0100 is read with headers on (ATH1) to learn which module answers
    J1979. Exits before any header is set when the engine computer doesn't answer 0100 or the car isn't on the
    default bus's protocol. From ATH1 to the end of discovery one try/finally restores the adapter; every exit
    says whether that was confirmed."""
    import module as modcmd
    vehicle_dir = Path(vehicle_dir)
    today = today or dt.date.today().isoformat()
    stamp = stamp or dt.datetime.now().strftime(STAMP)
    when = stamp.replace("_", "T")[:13] + ":" + stamp[-2:]
    bus = profile.default_bus()
    if not candidates(profile):
        sys.exit(f"The {profile.make} profile has no candidate modules with a presence check on {bus.name}.")
    link = mp.ModuleLink(elm, profile)  # validates: a bad profile stops here, before any byte is sent
    stop, res, obd, dpn = None, None, [], "?"
    interrupted, error = False, None
    try:
        try:
            elm.cmd("ATH1")
            r = elm.cmd("0100", wait=10)
            if not modcmd._answered_0100(r):
                stop = f"The engine computer did not answer 0100: {r}. Ignition ON? Key fully turned to RUN?"
            else:
                dpn = " ".join(elm.cmd("ATDPN")).strip().upper()
                if dpn.lstrip("A") != bus.protocol:
                    stop = (f"Module discovery needs protocol {bus.protocol} on {bus.name} (ISO 15765-4 CAN "
                            f"11-bit); this car reports ATDPN {dpn or '?'}. Nothing was sent to a module.")
            if not stop:
                obd = obd_responders(profile, r)
                print(f"Modules on {bus.name} ({profile.make} candidate table, read-only):")
                res = discover(elm, profile, report=lambda x: print(_line(x)), link=link)
        except KeyboardInterrupt:
            interrupted = True
        except (mp.Refused, mp.LinkError, OSError) as ex:
            error = str(ex)
    finally:
        if link.restored is None:  # the link never ran: only ATH1 was changed
            problems = _headers_off(elm)
            restored = not problems
        else:
            problems, restored = list(link.restore_problems), bool(link.restored)
    if stop:
        print(stop)
        _say_restored(restored, problems)
        sys.exit(1)
    if res is None:
        res = {"results": [], "not_asked": [m.name for m in candidates(profile)], "interrupted": interrupted,
               "error": error, "restored": restored, "restore_problems": problems}
    res["answered_obd"] = obd
    if res["interrupted"]:
        print("\nStopped (Ctrl-C).")
    if res["error"]:
        print(f"\nStopped: {res['error']}")
    md, js = write_report(vehicle_dir, profile, stamp, res, chosen_by, dpn)  # first: a bad inventory can't lose it
    print(f"\nSaved {md}\nSaved {js}")
    if res["results"]:
        print(f"Saved {save_inventory(vehicle_dir, profile, res['results'], today, obd, when)}")
    _say_restored(res["restored"], res["restore_problems"])
    return md, js


def write_report(vehicle_dir, profile, stamp, res, chosen_by, dpn):
    out = vehicle_dir / "scans"
    out.mkdir(parents=True, exist_ok=True)
    inv = load_inventory(vehicle_dir)
    inv = inv.get("modules", {}) if inv.get("make") == profile.make else {}
    obd = set(res.get("answered_obd", ()))
    bus = profile.default_bus().name
    rec = {"schema": 1, "kind": "module_discovery", "file": None,
           "taken_at": stamp.replace("_", "T")[:13] + ":" + stamp[-2:], "make": profile.make,
           "chosen_by": chosen_by, "protocol": dpn, "bus": bus, "interrupted": res["interrupted"],
           "error": res["error"], "adapter_restored": res["restored"], "restore_problems": res["restore_problems"],
           "not_asked": res["not_asked"], "answered_obd": res.get("answered_obd", []), "modules": {}}
    rows = []
    for r in res["results"]:
        m = profile.module(r["module"])
        conf = (CHECKED if answered(r["status"]) or m.name in obd or entry_state(inv.get(m.name)) == "present"
                else m.confidence)
        rec["modules"][m.name] = {"request_id": m.request_id, "response_id": m.response_id, "bus": m.bus,
                                  "status": r["status"], "answered_by": r["answered_by"],
                                  "part_number": r["part_number"], "detail": r["detail"], "confidence": conf,
                                  "source": m.source, "note": m.note}
        rows.append(f"| {m.name} | {m.request_id} / {m.response_id} | {r['status']} | {r['part_number'] or '—'} "
                    f"| {conf} | {r['detail']} |")
    for name in res["not_asked"]:
        m = profile.module(name)
        rows.append(f"| {m.name} | {m.request_id} / {m.response_id} | not asked | — | {m.confidence} | — |")
    f, md = open_new(out / f"modules_{stamp}.md")
    rec["file"] = md.stem
    lines = [f"# Modules on {bus} {stamp}",
             f"Make profile: {profile.make}" + (f" ({chosen_by})" if chosen_by else "") + f". Protocol: ATDPN {dpn}.",
             "Read-only: only the profile's candidate IDs, each asked its presence identifier (22) and, if that "
             "got no positive reply, tester present (3E 00) once. Default session; no session change.", "",
             "| Module | Request / response | Answer | Part / software number | Confidence | Detail |",
             "|---|---|---|---|---|---|", *rows, ""]
    if res["interrupted"]:
        lines.append("**Stopped early (Ctrl-C):** modules marked “not asked” were not probed.")
    if res["error"]:
        lines.append(f"**Stopped:** {res['error']}")
    lines.append("Adapter restored: " + ("yes" if res["restored"] else
                                         f"NO ({'; '.join(res['restore_problems']) or 'unknown'}). "
                                         "**Unplug and replug the adapter before the next tool.**"))
    lines += ["", "“answered” = a positive reply from the module's own response ID; “answered (refused: NRC xx)” = "
              "only a negative reply (7F) from its own ID: the module is there, but gave no part number. "
              "“no answer” = silence, a reply from another ID or a cut-short reply: normal for options the car doesn't have, but not "
              "proof a module is absent. Confidence becomes “checked on this car” once a module has answered "
              f"here (kept in {INVENTORY_FILE}); the others keep the profile's label."]
    with f:
        f.write("\n".join(lines) + "\n")
    js = md.with_suffix(".json")
    js.write_text(json.dumps(rec, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return md, js
