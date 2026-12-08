#!/usr/bin/env python3
"""Read manufacturer-enhanced values (Mode 22, read data by identifier) from a module, read-only, through the
vehicle's make profile. `obd_tool raw` stays as strict as before: this command composes its own adapter
commands (ATSH / ATCRA), the user never types a header, and every request passes make_profile.guard().

  ./diag <vehicle> module info           # which make profile this car gets, its modules and DIDs, and what
                                         #   the last probe and discovery found (no adapter)
  ./diag <vehicle> module discover       # parked, key ON: which of the profile's modules answer, default bus
                                         #   then extra buses (Ford: HS-CAN, then MS-CAN via STP 53, always
                                         #   back with STP 33 + STPR); part numbers; saves module_inventory.json
                                         #   and scans/modules_<stamp>.md + .json (module_discover.py)
  ./diag <vehicle> module probe          # key ON (engine running for most values): ask every DID once;
                                         #   saves <vehicle>/module_support.json (status + date per DID)
  ./diag <vehicle> module read [DID ...] # read the DIDs the probe found supported (or the named ones)
  probe / read skip a module only when discovery says no_answer (NO DATA on 2+ runs 20 h apart, never answered, not the
  module that answers 0100); --all asks every module anyway.

probe and read write scans/enhanced_<stamp>.md plus a JSON twin (.json). Each value is labelled "checked on
this car" once it answered here, otherwise with the profile's source (e.g. "from OBDb, seen on a 2010").
"not supported on this car" (7F 22 31), "no answer" and "unreadable" are never a value of zero.

The make comes from the vehicle's profile.md (`- Make: Ford`) or the VIN's WMI. No make profile: generic
OBD-II only, and the adapter is not opened. Needs ISO 15765-4 CAN 11-bit (ATDPN 6) on the default bus.
Ctrl-C, errors and refusals all end with the adapter restored (ATCRA, ATTP 6, ATSH 7DF, ATH0); if that can't be
confirmed the command says so: unplug and replug the adapter before the next tool.
"""
import datetime as dt
import json
import sys
from pathlib import Path

import make_profile as mp
from platform_util import open_new, take_port_arg

STAMP = "%Y-%m-%d_%H%M"


def open_elm():
    import obd_tool  # pyserial: only when the adapter is really needed
    return obd_tool.open_adapter()


def _answered_0100(lines):
    return any("41 00" in " ".join(l.upper().split()) or "4100" in l.upper().replace(" ", "") for l in lines)


def pick_dids(profile, vehicle_dir, kind, dids, all_=False):
    """The DID objects to ask, in profile order for probe / default read."""
    if dids:
        out = []
        for d in dids:
            x = profile.did(d)
            if x is None:
                sys.exit(f"Refused {d}: not in the {profile.make} profile's DID table (`module info` lists them).")
            out.append(x)
        return out, ""
    import module_discover
    st = module_discover.module_states(vehicle_dir, profile)
    skip = set() if all_ else {d.module for d in profile.dids if st.get(d.module) == "no_answer"}
    skip_note = (f"Skipping {', '.join(sorted(skip))}: no answer to `module discover` on "
                 f"{module_discover.SKIP_AFTER_DATES}+ dates and never answered (`--all` asks anyway)."
                 if skip else "")
    if kind == "probe":
        return [d for d in profile.dids if d.module not in skip], skip_note
    sup = mp.supported_dids(vehicle_dir, profile)
    if sup is None:
        return ([d for d in profile.dids if d.module not in skip],
                " ".join(x for x in ("Never probed on this car: asking every DID once (run `module probe` to save "
                                     "which answer).", skip_note) if x))
    if not sup:
        sys.exit("The last probe found no supported DIDs (engine off? key off?). Run `module probe` again with "
                 "the engine running.")
    return sup, ""


def run(elm, profile, vehicle_dir, kind, dids=None, today=None, stamp=None, chosen_by="", all_=False):
    """Probe or read through an open adapter -> (markdown path, json path). Exits (SystemExit) before any
    header is set when the car isn't on the profile's default bus protocol or a DID isn't in the profile."""
    vehicle_dir = Path(vehicle_dir)
    today = today or dt.date.today().isoformat()
    stamp = stamp or dt.datetime.now().strftime(STAMP)
    todo, note = pick_dids(profile, vehicle_dir, kind, dids, all_=all_)
    bus = profile.default_bus()

    r = elm.cmd("0100", wait=10)
    if not _answered_0100(r):
        sys.exit(f"The engine computer did not answer 0100: {r}. Ignition ON? Key fully turned to RUN?")
    dpn = " ".join(elm.cmd("ATDPN")).strip().upper()
    if dpn.lstrip("A") != bus.protocol:
        sys.exit(f"Enhanced reads need protocol {bus.protocol} on {bus.name} (ISO 15765-4 CAN 11-bit); this car "
                 f"reports ATDPN {dpn or '?'}. Nothing was sent to a module.")

    before = mp.load_support(vehicle_dir)
    results, interrupted, error = [], False, None
    if note:
        print(note)
    link = mp.ModuleLink(elm, profile)
    try:
        with link:
            for d in todo:
                res = mp.read_did(link, d)
                results.append(res)
                val = "" if res["value"] is None else f"{res['value']:g} {d.unit}".rstrip()
                print(f"  {d.module} {d.did} {d.name:40s} {val or mp.STATUS_TEXT[res['status']]}")
    except KeyboardInterrupt:
        interrupted = True
        print("\nStopped (Ctrl-C).")
    except (mp.Refused, mp.LinkError, OSError) as ex:
        error = str(ex)
        print(f"\nStopped: {error}")

    if results:
        mp.record_support(vehicle_dir, profile, results, today)
    md, js = write_report(vehicle_dir, profile, kind, stamp, results, before, link, interrupted, error,
                          chosen_by, dpn)
    print(f"\nSaved {md}\nSaved {js}")
    if results:
        print(f"Saved {vehicle_dir / mp.SUPPORT_FILE}")
    if link.restored:
        print("Adapter restored (receive filter reset and re-armed, header 7DF, headers off).")
    else:
        print("WARNING: couldn't confirm the adapter was restored "
              f"({'; '.join(link.restore_problems) or 'unknown'}). Unplug and replug the adapter before "
              "`obd_tool scan` or `obd_log`.")
    return md, js


def _source(res, did, before):
    if res["status"] == "ok":
        return "checked on this car"
    prev = before.get("modules", {}).get(did.module, {}).get("dids", {}).get(did.did, {})
    if prev.get("status") == "supported":
        return f"checked on this car ({prev.get('checked')})"
    return did.source


def write_report(vehicle_dir, profile, kind, stamp, results, before, link, interrupted, error, chosen_by, dpn):
    out = vehicle_dir / "scans"
    out.mkdir(parents=True, exist_ok=True)
    rec = {"schema": 1, "kind": f"enhanced_{kind}", "file": None, "taken_at": stamp.replace("_", "T")[:13] + ":"
           + stamp[-2:], "make": profile.make, "chosen_by": chosen_by, "protocol": dpn,
           "interrupted": interrupted, "error": error, "adapter_restored": bool(link.restored),
           "restore_problems": link.restore_problems, "attribution": profile.attribution, "modules": {}}
    rows = []
    for res in results:
        d = profile.did(res["did"], res["module"])
        m = profile.module(res["module"])
        mod = rec["modules"].setdefault(m.name, {"request_id": m.request_id, "response_id": m.response_id,
                                                 "bus": m.bus, "dids": {}})
        src = _source(res, d, before)
        mod["dids"][d.did] = {"name": d.name, "status": res["status"], "status_text": mp.STATUS_TEXT[res["status"]],
                              "value": res["value"], "unit": d.unit, "raw": res["raw"], "nrc": res["nrc"],
                              "source": src}
        shown = "—" if res["value"] is None else f"{res['value']:g} {d.unit}".rstrip()
        rows.append(f"| {m.name} | {d.did} | {d.name} | {shown} | {mp.STATUS_TEXT[res['status']]} | {src} |")
    f, md = open_new(out / f"enhanced_{stamp}.md")
    rec["file"] = md.stem
    lines = [f"# Enhanced {kind} {stamp}",
             f"Make profile: {profile.make}" + (f" ({chosen_by})" if chosen_by else "") + f". Protocol: ATDPN {dpn}.",
             "Read-only: Mode 22 one identifier per request, default session, through the module guard.", "",
             "| Module | DID | Name | Value | Status | Source |",
             "|---|---|---|---|---|---|", *rows, ""]
    if not results:
        lines.append("Nothing was read.")
    if interrupted:
        lines.append("**Stopped early (Ctrl-C):** identifiers after the last row were not asked.")
    if error:
        lines.append(f"**Stopped:** {error}")
    lines.append("Adapter restored: " + ("yes" if link.restored else
                                         f"NO ({'; '.join(link.restore_problems) or 'unknown'}). "
                                         "**Unplug and replug the adapter before the next tool.**"))
    lines += ["", f"Decode tables: {profile.attribution}. Values marked “checked on this car” answered here; "
              "others are only known from that source. “not supported on this car” = 7F 22 31; "
              "“no answer” = silence. Neither is a zero."]
    with f:
        f.write("\n".join(lines) + "\n")
    js = md.with_suffix(".json")
    js.write_text(json.dumps(rec, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return md, js


def info(profile, how, vehicle_dir):
    print(f"Make profile: {profile.make} ({how})")
    print(f"Services: {', '.join(profile.services)} (read-only; core blocks writes, clears, actuation, sessions)")
    import module_discover
    inv = module_discover.load_inventory(vehicle_dir)
    found = inv.get("modules", {}) if inv.get("make") == profile.make else {}
    print(f"Last discovery: {inv.get('checked') if found else 'never'}")
    for m in profile.modules:
        e = found.get(m.name)
        seen = ""
        if e:
            seen = f"; {module_discover.entry_state(e)}"
            seen += f", {e['status']} on {e['checked']}" if e.get("status") and e.get("checked") else ""
            seen += f", last answered {e['last_answered']}" if e.get("last_answered") else ""
            seen += f", answered 0100 on {e['answered_obd']}" if e.get("answered_obd") else ""
            seen += f", {e['part_number']}" if e.get("part_number") else ""
        print(f"Module {m.name}: request {m.request_id} / response {m.response_id} on {m.bus} "
              f"[{(e or {}).get('confidence') or m.confidence}{seen}]")
    sup = mp.load_support(vehicle_dir)
    mods = sup.get("modules", {}) if sup.get("make") == profile.make else {}
    print(f"Last probe: {sup.get('checked') if mods else 'never'}")
    for d in profile.dids:
        st = mods.get(d.module, {}).get("dids", {}).get(d.did)
        lab = f"{st['status']} ({st['checked']})" if st else d.source
        print(f"  {d.module} {d.did} {d.name:40s} {d.unit:6s} {lab}")
    print(f"Tables: {profile.attribution}")


def main(argv, vehicle_dir=None):
    vehicle_dir = Path(vehicle_dir or Path.cwd())
    argv = take_port_arg(list(argv))
    all_ = "--all" in argv
    argv = [a for a in argv if a != "--all"]
    if not argv or argv[0] not in ("info", "probe", "read", "discover"):
        sys.exit(__doc__)
    profile, how = mp.for_vehicle(vehicle_dir)
    if profile is None:
        sys.exit(f"No make profile for this car ({how}): generic OBD-II only, no enhanced reads. "
                 "Add `- Make: <make>` to profile.md if a profile exists for it (`module info` lists none).")
    if argv[0] == "info":
        return info(profile, how, vehicle_dir)
    e = open_elm()
    try:
        if argv[0] == "discover":
            import module_discover
            module_discover.run(e, profile, vehicle_dir, chosen_by=how)
        else:
            run(e, profile, vehicle_dir, argv[0], dids=argv[1:], chosen_by=how, all_=all_)
    finally:
        e.close()


if __name__ == "__main__":
    main(sys.argv[1:])
