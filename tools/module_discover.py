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

Saves <vehicle>/module_inventory.json (per module: answered or no answer, date checked, last date it answered,
part number, confidence "checked on this car" once it has answered) and scans/modules_<stamp>.md + .json.
"""
import datetime as dt
import json
import sys
from pathlib import Path

import make_profile as mp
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


def probe(link, module):
    """One module -> result dict. A positive reply from its own response ID = answered (with part number); only
    a well-formed 7F from its own ID = "answered (refused: NRC xx)"; anything else = no answer."""
    did = module.presence_did
    res = {"module": module.name, "request_id": module.request_id, "response_id": module.response_id,
           "bus": module.bus, "status": "no answer", "answered_by": None, "part_number": None}
    rep = link.request(module, f"22{did}")
    refusal = rep.nrc  # classify() sets nrc only for a whole 7F <sid> <nrc> from this module's response ID
    detail = [f"22 {did}: {_nrc_text(rep) if rep.status != 'ok' else 'answered'}"]
    if rep.status == "ok":
        res.update(status="answered", answered_by=f"22 {did}", part_number=part_number(rep.data))
    elif "3E00" in map(mp.norm, link.profile.services):
        rep = link.request(module, "3E00")
        ok = rep.status == "ok" and rep.data == [0x00]
        detail.append(f"3E 00: {'answered' if ok else (_nrc_text(rep) if rep.status != 'ok' else 'unexpected reply')}")
        if ok:
            res.update(status="answered", answered_by="3E 00")
        elif refusal is None:
            refusal = rep.nrc
    if not answered(res["status"]) and refusal is not None:
        res.update(status=f"answered (refused: NRC {refusal:02X})", answered_by="negative reply (7F)")
    res["detail"] = "; ".join(detail)
    return res


def discover(elm, profile, report=None):
    """Probe every candidate through one ModuleLink. -> {results, not_asked, interrupted, error, restored,
    restore_problems}. Ctrl-C and adapter errors stop the loop; the link restores the adapter either way."""
    todo = candidates(profile)
    results, interrupted, error = [], False, None
    link = mp.ModuleLink(elm, profile)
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
def load_inventory(vehicle_dir):
    p = Path(vehicle_dir) / INVENTORY_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except ValueError:
        return {}


def save_inventory(vehicle_dir, profile, results, checked):
    """Merge this run into <vehicle>/module_inventory.json. Only modules asked this run are touched; an earlier
    answer is kept (last_answered, part number) when a module is silent today."""
    inv = load_inventory(vehicle_dir)
    if inv.get("make") != profile.make:
        inv = {"schema": 1}
    inv.update(make=profile.make, bus=profile.default_bus().name, checked=checked)
    mods = inv.setdefault("modules", {})
    for r in results:
        m = profile.module(r["module"])
        prev = mods.get(m.name, {})
        now = answered(r["status"])
        last = checked if now else prev.get("last_answered")
        mods[m.name] = {
            "request_id": m.request_id, "response_id": m.response_id, "bus": m.bus,
            "status": r["status"], "checked": checked, "last_answered": last,
            "answered_by": r["answered_by"] if now else prev.get("answered_by"),
            "part_number": r["part_number"] or prev.get("part_number"),
            "confidence": CHECKED if last else m.confidence, "source": m.source, "detail": r["detail"]}
    p = Path(vehicle_dir) / INVENTORY_FILE
    p.write_text(json.dumps(inv, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return p


def present_modules(vehicle_dir, profile):
    """Modules that have answered on this car (profile order), or None if discovery never ran for this make.
    Later reads use it to talk only to modules that exist here."""
    inv = load_inventory(vehicle_dir)
    if not inv or inv.get("make") != profile.make:
        return None
    mods = inv.get("modules", {})
    return [m for m in profile.modules if mods.get(m.name, {}).get("last_answered")]


# ----------------------------------------------------------------------------------------------- command
def _line(r):
    addr = f"{r['request_id']}/{r['response_id']}"
    extra = r["part_number"] or (f"(by {r['answered_by']})" if r["status"] == "answered" else "")
    return f"  {r['module']:8s} {addr:8s} {r['status']:10s} {extra}".rstrip()


def run(elm, profile, vehicle_dir, today=None, stamp=None, chosen_by=""):
    """Discovery through an open adapter -> (markdown path, json path). Exits before any header is set when
    the engine computer doesn't answer 0100 or the car isn't on the default bus's protocol."""
    import module as modcmd
    vehicle_dir = Path(vehicle_dir)
    today = today or dt.date.today().isoformat()
    stamp = stamp or dt.datetime.now().strftime(STAMP)
    bus = profile.default_bus()
    if not candidates(profile):
        sys.exit(f"The {profile.make} profile has no candidate modules with a presence check on {bus.name}.")
    r = elm.cmd("0100", wait=10)
    if not modcmd._answered_0100(r):
        sys.exit(f"The engine computer did not answer 0100: {r}. Ignition ON? Key fully turned to RUN?")
    dpn = " ".join(elm.cmd("ATDPN")).strip().upper()
    if dpn.lstrip("A") != bus.protocol:
        sys.exit(f"Module discovery needs protocol {bus.protocol} on {bus.name} (ISO 15765-4 CAN 11-bit); this "
                 f"car reports ATDPN {dpn or '?'}. Nothing was sent to a module.")

    print(f"Modules on {bus.name} ({profile.make} candidate table, read-only):")
    res = discover(elm, profile, report=lambda x: print(_line(x)))
    if res["interrupted"]:
        print("\nStopped (Ctrl-C).")
    if res["error"]:
        print(f"\nStopped: {res['error']}")
    inv_path = save_inventory(vehicle_dir, profile, res["results"], today) if res["results"] else None
    md, js = write_report(vehicle_dir, profile, stamp, res, chosen_by, dpn)
    print(f"\nSaved {md}\nSaved {js}")
    if inv_path:
        print(f"Saved {inv_path}")
    if res["restored"]:
        print("Adapter restored (receive filter off, header 7DF, headers off).")
    else:
        print("WARNING: couldn't confirm the adapter was restored "
              f"({'; '.join(res['restore_problems']) or 'unknown'}). Unplug and replug the adapter before "
              "`obd_tool scan` or `obd_log`.")
    return md, js


def write_report(vehicle_dir, profile, stamp, res, chosen_by, dpn):
    out = vehicle_dir / "scans"
    out.mkdir(parents=True, exist_ok=True)
    inv = load_inventory(vehicle_dir).get("modules", {})
    bus = profile.default_bus().name
    rec = {"schema": 1, "kind": "module_discovery", "file": None,
           "taken_at": stamp.replace("_", "T")[:13] + ":" + stamp[-2:], "make": profile.make,
           "chosen_by": chosen_by, "protocol": dpn, "bus": bus, "interrupted": res["interrupted"],
           "error": res["error"], "adapter_restored": res["restored"], "restore_problems": res["restore_problems"],
           "not_asked": res["not_asked"], "modules": {}}
    rows = []
    for r in res["results"]:
        m = profile.module(r["module"])
        conf = inv.get(m.name, {}).get("confidence") or (CHECKED if answered(r["status"]) else m.confidence)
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
