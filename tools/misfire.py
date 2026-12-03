#!/usr/bin/env python3
"""Misfire verdicts and a guided coil/plug/injector swap, from saved scans. Never talks to the adapter.

  ./diag run misfire check   <dir> [scan] [--json]          per-cylinder counts, worst cylinder(s), next step
  ./diag run misfire swap    <dir> [--cyl N] [--parts coil,plug|plug,wire|injector] [--coil-type cop|waste|
                                   distributor] [--coil-to A] [--plug-to B] [--wire-to W] [--injector-to C]
                                   [--banks "1,2,3/4,5,6"] [--json]
  ./diag run misfire verdict <dir> [after_scan] [--json]    did the misfire follow the part?
  ./diag <vehicle> misfire say <step>                       speak one step of the saved swap plan
  (./diag <vehicle> misfire check|swap|verdict ... works too: <dir> defaults to the current dir)

<dir> is a vehicle dir (vehicles/<slug>, a name under vehicles/, examples/2012-ford-fusion). Scans are read with
scan_data.load_scan (the .json twin, else converted from the .md). Default scan: the newest.

Data: Mode 06 MID 0xA1 (general) and 0xA2+ (cylinder 1, 2, ...). Per cylinder, TID 0x0B = average misfire count
over the last 10 drives, TID 0x0C = count for the last/current drive. The swap compares 0x0C before and after
one drive, so no code clear is needed. Misfire codes P0300-P0316 from stored, pending and permanent.

check   verdict  "none"      no misfire codes, counts under the floor, monitor complete
                                                                             -> misfires_ruled_out true
                 "no_data"   Mode 06 answered and the monitor is complete, but this car has no per-cylinder
                             counts; no codes                                -> ruled out on codes only (low)
                             (also when MID 0xA2+ rows exist but none has a TID 0x0B/0x0C count)
                 "recently_cleared"  no codes or counts, but clear_check says the codes were cleared recently
                             (its fail thresholds: few miles or warm-ups since the clear) -> not ruled out
                 "monitor_incomplete"  no codes or counts, misfire monitor incomplete -> not ruled out
                 "unknown"   no codes, but Mode 06 empty or the misfire monitor missing / not_supported
                                                                             -> not ruled out
                 "clearing"  only a permanent misfire code, counts clean     -> not ruled out until it erases
                 "codes_unreadable"  no misfire code or counts seen, but the scan couldn't decode a code reply
                             (scan_data dtc_undecoded)                       -> not ruled out
                 "code_only" stored/pending misfire code, counts zero (cleared, or not this drive)
                 "single"    one cylinder carries the misfires               -> swap test on it
                 "few"       two cylinders carry them (shared coil pack? side by side = head gasket?)
                 "spread"    3+ cylinders                                    -> lean mixture: /lean-vacuum
        A cylinder counts when its count >= the floor (MIN_COUNT: 5 on the last drive, 2 on the 10-drive average)
        and >= half the worst cylinder's count. Last-drive counts are used when any reaches the floor, else
        the 10-drive average.
swap    Picks where each part goes: the nearest cylinders on the same bank that aren't misfiring (layout from
        --banks, else the profile's "Bank N ... cylinders 1-3" line, else one bank numbered 1..n, flagged as
        assumed). Writes <dir>/misfire_swap.json: the plan, the before counts and the steps with short spoken
        cues. --cyl defaults to the worst cylinder of the newest scan. Coil type (--coil-type, else profile.md
        words "coil-on-plug" / "waste spark" / "coil pack" / "distributor", else unknown): cop and unknown move
        coil + plug (unknown says to stop if one pack feeds several cylinders); waste and distributor move plug +
        plug wire and refuse a coil swap (one coil fires several cylinders).
verdict Reads the newest scan taken after the plan's before-scan (last-drive counts, TID 0x0C).
        "spread" is a whole-engine call: check's verdict on the after scan is spread. Otherwise each cylinder in
        the swap is judged only against its own before count: the old cylinder is QUIET under the floor or at
        <= 20% of its before count, HELD when it keeps >= 50%; a destination is HIT at >= floor + its before
        count and >= twice it; hits under half the strongest hit are dropped, and 2+ hits none of which reach
        half the old cylinder's before count are noise (0 hits). Ladder: 2+ hits "both_moved" (both parts, or a
        shared cause); quiet + 1 hit = that part ("coil" | "plug" | "wire" | "injector"; "confirm": true when
        the hit is under half the old count: drive once more before buying); quiet + 0 hits "gone" (or "other" when a cylinder
        outside the swap newly misfires); not quiet + 1 hit "mixed" (held) or "partly" (re-drive to confirm);
        not quiet + 0 hits "stayed" (next: injector, then compression). Cylinders flagged before the swap and
        not part of it take no part in this and are listed in "still_misfiring" (they need their own swap
        test). Appends the verdict to the plan's results, except two non-verdicts that are never saved:
        "no_new_scan" (the scan isn't newer than the swap) and "not_read" (the scan couldn't read Mode 06, so
        there are no counts: re-scan). swap refuses to plan from a scan that couldn't read Mode 06.
say     Speaks step N's cue (follows ./diag voice; prints `CUE HH:MM:SS text` either way).

--json (check) schema 1, for /catalyst and other skills:
  {"schema": 1, "tool": "misfire", "scan": stem, "taken_at", "verdict", "misfires_ruled_out": bool,
   "ruled_out_basis": str, "confidence": "high"|"medium"|"low", "basis": "current"|"avg10"|null,
   "worst_cylinders": [int], "cylinders": [{"cylinder", "current", "avg10", "flagged"}],
   "codes": {"stored": [...], "pending": [...], "permanent": [...]} (misfire codes only),
   "code_cylinders": [int], "monitor": "complete"|"incomplete"|"not_supported"|null,
   "summary": str, "next": str, "route": "/misfire swap" | "/lean-vacuum" | null}
  misfires_ruled_out is true only for "none" and "no_data", which both need Mode 06 rows in the scan and
  MISFIRE_MONITORING "complete", and no recent clear (clear_check). /catalyst should wait while it is false.
  recently_cleared fires only at clear_check's "fail" level; a "warn" clear (fairly recent) can still give
  "none", so /catalyst should run clear_check itself and treat a warn with caution.
Stdlib only.
"""
import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_data import load_scan, not_read, scan_files, unreadable, unreadable_text  # noqa: E402
import clear_check  # noqa: E402  (the one set of recently-cleared thresholds)

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = 1
MIN_COUNT = {"current": 5.0, "avg10": 2.0}
SHARE = 0.5          # a cylinder counts when it has at least this share of the worst cylinder's count
QUIET = 0.2          # after a swap, the old cylinder is "quiet" at or under this share of its before count
HELD = 0.5           # ...and "held" (still its own fault) when it keeps this share or more
PLAN = "misfire_swap.json"
MISFIRE_CODE = re.compile(r"^P03(0\d|1[0-6])$")
PARTS = ("coil", "plug", "wire", "injector")

COMPRESSION = ("Compression test next. It needs a screw-in compression gauge: free loaner at most parts stores "
               "(AutoZone, O'Reilly, Advance), or about $30-40 to buy; a shop charges about $100-150. Simplest: "
               "engine warm, all plugs out, fuel pump fuse out, throttle held open, 4-5 cranks per cylinder. "
               "Healthy = all cylinders within about 10-15% of each other. If this one is low, add a teaspoon of "
               "oil and retest: it rises = rings, it stays = valve or head gasket (leak-down test at a shop).")
INJECTOR = ("Check the trims first (test B): a lean engine misfires on its weakest cylinder whatever you swap. Then injector. If it's easy to reach, swap it the same way (misfire swap --parts injector) and drive "
            "again. If it's under the intake, listen first: a mechanic's stethoscope (or a long screwdriver to your "
            "ear) on each injector at idle; the bad one clicks weaker or not at all. A noid light (loaner) checks "
            "the wiring signal. A clogged injector often also makes its bank's trims run leaner.")


# ----------------------------------------------------------------------------- reading scans
def cylinder_counts(rec):
    """{cyl: {"cylinder", "current", "avg10"}} from Mode 06 MIDs 0xA2+ (TID 0x0B avg10, 0x0C current)."""
    out = {}
    for r in rec.get("mode06") or []:
        mid = r.get("mid")
        cyl = r.get("cylinder") or (mid - 0xA1 if isinstance(mid, int) and 0xA2 <= mid <= 0xAD else None)
        if not cyl:
            continue
        c = out.setdefault(cyl, {"cylinder": cyl, "current": None, "avg10": None})
        tid, idx, count = r.get("tid"), r.get("index"), (r.get("units") or "count") == "count"
        if tid == 0x0B or (tid is None and idx == 0 and count):
            c["avg10"] = r.get("value")
        elif tid == 0x0C or (tid is None and idx == 1 and count):
            c["current"] = r.get("value")
    return dict(sorted(out.items()))


def misfire_codes(rec):
    codes = rec.get("codes") or {}
    return {k: [c for c in codes.get(k, []) if MISFIRE_CODE.match(c)] for k in ("stored", "pending", "permanent")}


def code_cyl(code):
    n = int(code[3:])
    return n if 1 <= n <= 12 else None


def analyse(rec):
    """The check verdict for one scan record (see the module docstring)."""
    cyls = cylinder_counts(rec)
    codes = misfire_codes(rec)
    active_codes = codes["stored"] + codes["pending"]
    code_cyls = sorted({c for c in map(code_cyl, active_codes + codes["permanent"]) if c})
    monitor = (rec.get("readiness") or {}).get("MISFIRE_MONITORING")
    has_counts = any(c["current"] is not None or c["avg10"] is not None for c in cyls.values())
    cleared = clear_check.verdict(rec)
    recently_cleared = cleared["verdict"] == "recent" and cleared["level"] == "fail"
    m6_unread = "mode06" in not_read(rec)

    basis = None
    for b in ("current", "avg10"):
        if any((c[b] or 0) >= MIN_COUNT[b] for c in cyls.values()):
            basis = b
            break
    worst = []
    if basis:
        top = max(c[basis] or 0 for c in cyls.values())
        worst = [n for n, c in cyls.items() if (c[basis] or 0) >= MIN_COUNT[basis] and (c[basis] or 0) >= SHARE * top]
        worst.sort(key=lambda n: -(cyls[n][basis] or 0))
    for n, c in cyls.items():
        c["flagged"] = n in worst

    r = {"schema": SCHEMA, "tool": "misfire", "scan": rec.get("file"), "taken_at": rec.get("taken_at"),
         "basis": basis, "worst_cylinders": worst, "cylinders": list(cyls.values()), "codes": codes,
         "code_cylinders": code_cyls, "monitor": monitor, "misfires_ruled_out": False, "confidence": "high",
         "route": None}

    def fmt(ns):
        return ", ".join(f"{n} ({cyls[n][basis]:g})" for n in ns)
    what = "on the last drive" if basis == "current" else "on the 10-drive average"
    if len(worst) >= 3:
        r.update(verdict="spread", route="/lean-vacuum",
                 summary=f"Misfires spread over {len(worst)} cylinders {what}: {fmt(worst)}.",
                 next="Spread misfires point to the mixture, not one coil: check fuel trims and λ (test B) and "
                      "go to /lean-vacuum (vacuum leak, low fuel pressure, MAF). Swap tests won't help here.",
                 ruled_out_basis="misfire counts on 3+ cylinders")
    elif worst:
        one = len(worst) == 1
        r.update(verdict="single" if one else "few", route="/misfire swap",
                 summary=f"Misfires on cylinder{'' if one else 's'} {fmt(worst)} {what}.",
                 next=(f"Swap test on cylinder {worst[0]}: move its coil and plug to other cylinders, drive, "
                       "re-scan (misfire swap)." if one else
                       f"Two cylinders: on a waste-spark coil pack check whether {worst[0]} and {worst[1]} share a "
                       f"coil; side by side can mean a head gasket (compression test). Otherwise swap-test "
                       f"cylinder {worst[0]} first."),
                 ruled_out_basis="per-cylinder misfire counts")
    elif active_codes:
        r.update(verdict="code_only", route="/misfire swap" if code_cyls else None, confidence="medium",
                 worst_cylinders=code_cyls,
                 summary=f"Misfire code {', '.join(active_codes)}; " + (
                     "this scan couldn't read Mode 06 (adapter/read failure), so there are no per-cylinder counts."
                     if m6_unread else "no counts in Mode 06 (codes or counts were cleared, or this drive didn't "
                     "misfire)."),
                 next=("Drive the kind of drive that sets it (15-20 min, warm idle and steady cruise), then "
                       "re-scan for per-cylinder counts." + (f" The code names cylinder {code_cyls[0]}: the swap "
                                                             "test can start from it." if code_cyls else "")),
                 ruled_out_basis="misfire code stored or pending")
    elif m6_unread:   # counts weren't read: "clean", "no counts" or a cleared/monitor story can't be told (#80)
        why = "this scan couldn't read Mode 06 (adapter/read failure)"
        perm = f"Permanent misfire code {', '.join(codes['permanent'])}; " if codes["permanent"] else ""
        r.update(verdict="unknown", confidence="low",
                 summary=f"{perm or 'No misfire codes, but '}{why}, so misfires can't be ruled out.",
                 next="Re-scan (key on, engine off) so Mode 06 is read.",
                 ruled_out_basis=why)
    elif codes["permanent"]:
        r.update(verdict="clearing", confidence="medium",
                 summary=f"Only a permanent misfire code ({', '.join(codes['permanent'])}); counts are clean.",
                 next="It erases itself once the misfire monitor passes on later drives. Re-scan after a few "
                      "drives; if counts or a pending code come back, run the swap test.",
                 ruled_out_basis="permanent misfire code not yet erased")
    elif unreadable(rec):  # code lists unknown: "no misfire codes" can't be said (#39)
        why = unreadable_text(unreadable(rec))
        r.update(verdict="codes_unreadable", confidence="low",
                 summary=f"No misfire counts flagged, but {why}, so misfires can't be ruled out.",
                 next="Re-scan (key on, engine off); if the code reply still won't decode, read codes with another "
                      "scan tool.",
                 ruled_out_basis=why)
    elif recently_cleared:
        sc = rec.get("since_clear") or {}
        since = clear_check._since(sc["distance_km"] * clear_check.MI_PER_KM if sc.get("distance_km") is not None
                                   else None, sc.get("warmups"))
        r.update(verdict="recently_cleared", confidence="low",
                 summary=f"No misfire codes or counts, but codes were cleared recently ({since or 'counters low'}): "
                         "a clear zeroes the counts and the monitor can read complete before it has seen much.",
                 next="Drive normally for a few days (several warm-ups, 200+ mi) and re-scan before calling "
                      "misfires clean.",
                 ruled_out_basis=f"codes cleared recently ({since or 'clear_check: recent'}); counts not "
                                 "rebuilt yet")
    elif monitor == "incomplete":
        r.update(verdict="monitor_incomplete", confidence="low",
                 summary="No misfire codes or counts, but the misfire monitor hasn't completed.",
                 next="Drive 10-15 min and re-scan before calling misfires clean.",
                 ruled_out_basis="misfire monitor incomplete")
    elif not rec.get("mode06") or monitor != "complete":
        why = ("this scan couldn't read Mode 06 (adapter/read failure)" if "mode06" in not_read(rec) else
               "Mode 06 didn't answer in this scan" if not rec.get("mode06") else
               f"the misfire monitor is {monitor or 'missing from the scan'}")
        r.update(verdict="unknown", confidence="low",
                 summary=f"No misfire codes, but {why}, so misfires can't be ruled out.",
                 next="Re-scan after a drive (key on, engine off) so readiness and Mode 06 are read.",
                 ruled_out_basis=why)
    elif not has_counts:
        r.update(verdict="no_data", misfires_ruled_out=True, confidence="low",
                 summary="No misfire codes. This car doesn't report per-cylinder misfire counts in Mode 06.",
                 next="Nothing to do for misfires. Live per-cylinder counts need OEM software (Mode 22).",
                 ruled_out_basis="no misfire codes (no per-cylinder counts on this car)")
    else:
        r.update(verdict="none", misfires_ruled_out=True,
                 summary=f"No misfires: no codes, every cylinder under {MIN_COUNT['current']:g} on the last drive.",
                 next="Misfires are ruled out for now.",
                 ruled_out_basis="no misfire codes and per-cylinder counts under the floor")
    return r


# ----------------------------------------------------------------------------- vehicle dir and files
def resolve_dir(arg):
    for c in (Path(arg).expanduser(), ROOT / "vehicles" / arg, ROOT / arg):
        if c.is_dir():
            return c.resolve()
    sys.exit(f"no vehicle dir: {arg}")


def split_paths(paths):
    """[dir] [scan] in any order -> (dir, scan path or None)."""
    d, f = None, None
    for p in paths:
        if Path(p).suffix in (".md", ".json") or Path(p).is_file():
            f = Path(p)
        else:
            d = resolve_dir(p)
    d = d or Path(".").resolve()
    if f and not f.exists() and (d / f).exists():
        f = d / f
    if f and not f.exists() and (d / "scans" / f.name).exists():
        f = d / "scans" / f.name
    return d, f


def newest_scan(d, after=None):
    fs = [p for p in scan_files(d) if after is None or p.stem > after]
    return fs[-1] if fs else None


# ----------------------------------------------------------------------------- layout and swap plan
def parse_cyls(text):
    out = []
    for a, b in re.findall(r"(\d+)(?:\s*[–-]\s*(\d+))?", text):
        out += list(range(int(a), int(b) + 1)) if b else [int(a)]
    return out


def parse_banks(spec):
    """'1,2,3/4,5,6' or '1-3/4-6' -> [[1,2,3],[4,5,6]]."""
    return [parse_cyls(part) for part in spec.split("/") if parse_cyls(part)]


def profile_banks(d):
    """Banks from profile.md lines like 'Bank 1 = rear bank (cylinders 1–3, ...)' or 'Bank 2: cylinders 2, 4, 6'."""
    p = d / "profile.md"
    if not p.exists():
        return None
    banks = {}
    rx = r"Bank\s*(\d)\b[^\n.]*?cylinders?\s+(\d+(?:\s*(?:[–-]|,|and)\s*\d+)*)"
    for b, cyls in re.findall(rx, p.read_text(encoding="utf-8", errors="replace"), re.I):
        banks.setdefault(int(b), parse_cyls(cyls.replace("and", ",")))
    return [banks[k] for k in sorted(banks)] if banks else None


def engine_layout(d, rec, spec=None):
    if spec:
        return {"banks": parse_banks(spec), "source": "--banks"}
    pb = profile_banks(d)
    if pb:
        return {"banks": pb, "source": "profile.md"}
    n = max(cylinder_counts(rec) or {4: None})
    return {"banks": [list(range(1, n + 1))], "source": "assumed",
            "note": f"Layout assumed: one bank, cylinders 1-{n} in a row. Check the profile's engine facts; "
                    "on a V engine pass --banks (e.g. Ford '1-3/4-6', GM '1,3,5/2,4,6')."}


def pick_targets(cyl, layout, avoid, n):
    """n destination cylinders for cyl's parts: same bank first, nearest by position, never a misfiring one."""
    banks = layout["banks"]
    own = next((b for b in banks if cyl in b), [])
    pos = own.index(cyl) if cyl in own else 0
    same = sorted((c for c in own if c != cyl), key=lambda c: (abs(own.index(c) - pos), c))
    other = sorted((c for b in banks if b is not own for c in b if c != cyl), key=lambda c: (abs(c - cyl), c))
    return [c for c in same + other if c not in avoid][:n]


COIL_TYPES = ("cop", "waste", "distributor", "unknown")
DEFAULT_PARTS = {"cop": ("coil", "plug"), "unknown": ("coil", "plug"), "waste": ("plug", "wire"),
                 "distributor": ("plug", "wire")}
NEXT = {"coil": "Replace that coil (match the part number on it; check fitment and stock first). Plugs are cheap: "
                "if they're old, do all of them.",
        "plug": "Replace the plugs (all of them if they're old), gapped and torqued to spec.",
        "wire": "Replace the plug wires (as a set if they're old); check the boots for cracks and carbon tracks.",
        "injector": "Replace or have that injector cleaned/flow-tested; check its connector first."}


def profile_coil_type(d):
    """cop / waste / distributor from profile.md words, else unknown."""
    p = Path(d) / "profile.md"
    t = p.read_text(encoding="utf-8", errors="replace").lower() if p.exists() else ""
    if re.search(r"coil[- ]on[- ]plug|\bcop\b|coil per cylinder", t):
        return "cop"
    if re.search(r"waste[- ]spark|coil pack|coil cassette|coil rail", t):
        return "waste"
    if re.search(r"\bdistributor\b(?![- ]?less)", t):   # not "distributorless": that's DIS, coil type still unknown (#61)
        return "distributor"
    return "unknown"


def vehicle_arg(d):
    """How to name dir d to ./diag: the slug under vehicles/, else the path from the repo root, else absolute."""
    d = Path(d).resolve()
    for base in (ROOT / "vehicles", ROOT):
        try:
            return d.relative_to(base.resolve()).as_posix()
        except ValueError:
            pass
    return d.as_posix()


def build_steps(cyl, moves, layout, coil_type="unknown", veh="<vehicle>"):
    steps = [{"text": "Engine off, key out. If it's been running, let it cool 30 min (spark plugs in a hot "
                      "aluminum head can strip threads). Photo the coil and plug wiring before you start.",
              "cue": "Engine off. Let it cool."}]
    if "coil" in moves:
        a = moves["coil"]
        how = ("unplug each connector, usually one bolt each" if coil_type == "cop" else
               "only if each cylinder has its own coil sitting on its plug. If one coil pack, rail or a distributor "
               "feeds several cylinders, stop and tell me: we'll swap plugs and plug wires instead")
        steps.append({"text": f"Swap the ignition coils of cylinder {cyl} and cylinder {a} ({how}). Cylinder {cyl}'s "
                              f"coil goes on {a}, {a}'s goes on {cyl}. Connectors click home.",
                      "cue": f"Swap coil {cyl} and {a}."})
    if "wire" in moves:
        w = moves["wire"]
        steps.append({"text": f"Swap the spark plug wires of cylinder {cyl} and cylinder {w} at the plug end (if they "
                              "won't reach, swap the wires end to end). One wire at a time; boots click onto the plug.",
                      "cue": f"Swap plug wire {cyl} and {w}."})
    if "plug" in moves:
        b = moves["plug"]
        steps.append({"text": f"Swap the spark plugs of cylinder {cyl} and cylinder {b}. Thread them by hand first, "
                              "then torque to the plug maker's spec. Look at both: oily, fuel-wet, white-blistered "
                              "or a cracked insulator is a finding by itself (photo it).",
                      "cue": f"Swap plug {cyl} and {b}."})
    if "injector" in moves:
        c = moves["injector"]
        steps.append({"text": f"Swap the fuel injectors of cylinder {cyl} and cylinder {c}. Relieve fuel pressure "
                              "first (pump fuse out, crank until it stalls), new O-rings, no fuel smell after. "
                              "Under the intake = shop job, or skip to the stethoscope check.",
                      "cue": f"Swap injector {cyl} and {c}."})
    steps += [
        {"text": "Everything reconnected? Start it. A flashing check engine light means a hard misfire: shut it off "
                 "and recheck the connectors you touched.",
         "cue": "Start the engine."},
        {"text": "Drive the kind of drive that set the misfire, 15-20 min: warm idle 2-3 min, steady 35-55 mph, "
                 "a few gentle accelerations (if it misfired at idle or when cold, include that). Nobody touches "
                 "the laptop while driving.",
         "cue": "Drive now. About fifteen minutes."},
        {"text": f"Park, engine off, key ON. Re-scan: ./diag {veh} obd_tool scan, then "
                 f"./diag {veh} misfire verdict.",
         "cue": "Park. Key on, engine off. Scan."},
    ]
    for i, s in enumerate(steps, 1):
        s["n"] = i
    return steps


def make_plan(d, scan_path, cyl=None, parts=None, dest=None, banks=None, coil_type=None):
    rec = load_scan(scan_path)
    if "mode06" in not_read(rec):   # the plan's before counts would all be blank and later read as zero (#80)
        sys.exit(f"{Path(scan_path).name} couldn't read Mode 06 (adapter/read failure): no misfire counts to plan "
                 "a swap from. Re-scan (key on, engine off), then run misfire swap.")
    a = analyse(rec)
    coil_type = coil_type or profile_coil_type(d)
    parts = list(parts or DEFAULT_PARTS[coil_type])
    if "coil" in parts and coil_type in ("waste", "distributor"):
        sys.exit(f"coil type {coil_type}: one coil fires several cylinders, so a coil swap can't single one out. "
                 "Use --parts plug,wire (swap the plug and its wire), or move the whole pack only if your manual "
                 "shows the positions aren't companions.")
    if cyl is None:
        if not a["worst_cylinders"]:
            sys.exit(f"{a['summary']} No cylinder to swap-test; pass --cyl N if a code or symptom names one.")
        cyl = a["worst_cylinders"][0]
    layout = engine_layout(d, rec, banks)
    dest = {k: v for k, v in (dest or {}).items() if v and k in parts}
    want = [p for p in parts if p not in dest]
    if cyl in dest.values():
        sys.exit(f"--{next(p for p, c in dest.items() if c == cyl)}-to {cyl} is the cylinder under test: "
                 "a part has to move to a different cylinder")
    avoid = set(a["worst_cylinders"]) | set(a["code_cylinders"]) | set(dest.values()) | {cyl}
    picks = iter(pick_targets(cyl, layout, avoid, len(want)))
    moves = {p: dest.get(p) or next(picks, None) for p in parts}
    if None in moves.values():
        sys.exit(f"not enough cylinders without a misfire or misfire code to move every part to its own one "
                 f"(avoiding {sorted(avoid - {cyl})}). Choose with --{'-to/--'.join(want)}-to, or swap fewer "
                 "parts with --parts.")
    if len(set(moves.values())) < len(moves):
        sys.exit(f"each part needs its own destination cylinder: {moves}")
    cyls = {c["cylinder"]: c for c in a["cylinders"]}
    plan = {"schema": SCHEMA, "created": dt.datetime.now().strftime("%Y-%m-%dT%H:%M"), "cylinder": cyl,
            "before_scan": rec.get("file"), "basis": a["basis"], "coil_type": coil_type,
            "before_flagged": a["worst_cylinders"],
            "before_counts": {str(n): {"current": c["current"], "avg10": c["avg10"]} for n, c in cyls.items()},
            "moves": moves, "layout": layout,
            "steps": build_steps(cyl, moves, layout, coil_type, vehicle_arg(d)), "results": []}
    if a["verdict"] == "spread":
        plan["warning"] = "Misfires are spread over 3+ cylinders: a swap test rarely helps. Go to /lean-vacuum first."
    return plan


# ----------------------------------------------------------------------------- verdict after the swap drive
def before_flagged(plan):
    """Cylinders flagged in the before scan (stored in the plan; rebuilt from before_counts for older plans)."""
    if "before_flagged" in plan:
        return list(plan["before_flagged"])
    b = plan.get("basis")
    if not b:
        return []
    vals = {int(n): (c or {}).get(b) or 0 for n, c in plan.get("before_counts", {}).items()}
    top = max(vals.values(), default=0)
    return [n for n, x in vals.items() if x >= MIN_COUNT[b] and x >= SHARE * top]


NOT_A_VERDICT = ("no_new_scan", "not_read")   # swap_verdict results that are never saved to the plan


def swap_verdict(plan, rec):
    """After-swap verdict. Spread is a whole-engine call (analyse of the after scan); otherwise each cylinder in the
    swap is judged only against its own before count (last-drive counts, TID 0x0C):
      old cylinder QUIET  after < floor, or after <= QUIET x before (dropped by 80%+)
      old cylinder HELD   not quiet and after >= HELD x before (kept half or more)
      destination HIT     after >= floor + its before count, and at least twice its before count
    Hits below SHARE x the strongest hit are dropped (analyse's share rule). A hit is STRONG at >= SHARE x the old
    cylinder's before count, never when the plan was built on the 10-drive average or the old cylinder's before
    count is under the floor (then any hit asks for a confirming drive); 2+ hits with none strong are noise and
    count as 0 hits.
    Ladder: 2+ hits -> both_moved; quiet + 1 hit -> that part (confirm: true when the hit isn't strong: drive
    once more before buying); quiet + 0 hits -> gone (other when a cylinder outside the swap newly misfires);
    not quiet + 1 hit -> mixed (held) or partly; not quiet + 0 hits -> stayed.
    Cylinders flagged before the swap and not part of it only fill still_misfiring; they take no part in any
    of the above."""
    a = analyse(rec)
    cyls = {c["cylinder"]: c for c in a["cylinders"]}
    cyl, moves = plan["cylinder"], plan["moves"]
    floor = MIN_COUNT["current"]

    def after(n):
        return (cyls.get(n) or {}).get("current") or 0

    def before(n):
        return (plan["before_counts"].get(str(n)) or {}).get("current") or 0

    in_swap = {cyl} | set(moves.values())
    pre = set(before_flagged(plan)) - in_swap
    unchanged = sorted((n for n in pre if after(n) >= floor), key=lambda n: -after(n))
    now, was = after(cyl), before(cyl)
    quiet = now < floor or (was > 0 and now <= QUIET * was)
    held = not quiet and now >= HELD * was
    hits = [p for p, d in moves.items() if after(d) >= floor + before(d) and after(d) >= 2 * before(d)]
    hits.sort(key=lambda p: -after(moves[p]))
    if hits:   # analyse's share rule: a destination far below the strongest one is noise, not a moved fault
        top = after(moves[hits[0]])
        hits = [p for p in hits if after(moves[p]) >= SHARE * top]
    # A hit is strong only against a real last-drive count on the old cylinder: a plan built on the 10-drive
    # average (last-drive counts all 0) or a before count under the floor can't show the misfire moved (#60).
    weak_before = plan.get("basis") != "current" or was < floor
    strong = [] if weak_before else [p for p in hits if after(moves[p]) >= SHARE * was]
    noise = []
    if len(hits) >= 2 and not strong and not weak_before:   # small counts on several destinations, none carrying it
        noise, hits = hits, []
    elsewhere = [n for n in a["worst_cylinders"] if n not in in_swap and n not in pre] \
        if a["basis"] == "current" else []

    def at(p):
        return f"cylinder {moves[p]} ({after(moves[p]):g})"
    v = {"schema": SCHEMA, "after_scan": rec.get("file"), "taken_at": rec.get("taken_at"), "cylinder": cyl,
         "moves": moves, "worst_after": a["worst_cylinders"] if a["basis"] == "current" else [],
         "old_cylinder": {"before": was, "after": now, "quiet": quiet},
         "hits": {p: after(moves[p]) for p in hits},
         "counts_after": {str(n): c["current"] for n, c in cyls.items()}}
    injector_left = "injector" not in moves
    if rec.get("file") and plan.get("before_scan") and rec["file"] <= plan["before_scan"]:
        v.update(verdict="no_new_scan", text="This scan isn't newer than the swap. Drive, then re-scan.")
        return v
    if "mode06" in not_read(rec):   # no counts were read: zero counts here would say "gone" (#80)
        v.update(verdict="not_read", worst_after=[], hits={}, counts_after={},
                 old_cylinder={"before": was, "after": None, "quiet": None},
                 text=f"{rec.get('file') or 'This scan'} couldn't read Mode 06 (adapter/read failure), so there are "
                      "no misfire counts to judge the swap by. Re-scan (key on, engine off).")
        return v
    if a["verdict"] == "spread" and a["basis"] == "current":
        v.update(verdict="spread", text=f"After the swap the misfires are on {len(a['worst_cylinders'])} cylinders "
                 f"({a['summary']}): think mixture, not parts. Go to /lean-vacuum.")
        return v
    if len(hits) >= 2:
        v.update(verdict="both_moved", text=f"Misfires on {' and '.join(at(p) for p in hits)}, where the "
                 f"{' and the '.join(hits)} went (cylinder {cyl} now {now:g}, was {was:g}). Both parts are bad, or "
                 "something they share is (connector, wiring, that bank's mixture).",
                 next=f"Swap the {hits[1]} back to cylinder {cyl}, drive and re-scan: whichever cylinder still "
                      "misfires names the part. Check that bank's trims (test B) too.")
    elif quiet and hits:
        part = hits[0]
        if part in strong:
            v.update(verdict=part, confirm=False, text=f"The misfire followed the {part} to {at(part)}; cylinder "
                     f"{cyl} is now {now:g} (was {was:g}). The {part} is bad.", next=NEXT[part])
        else:   # moved, but a small count next to the old one (or no last-drive count to compare): confirm first
            if plan.get("basis") != "current":
                why = "the swap was planned from the 10-drive average, so there's no last-drive count to compare"
            elif was < floor:
                why = (f"cylinder {cyl} had only {was:g} misfires before the swap, under the floor of {floor:g}, "
                       "so there's nothing to compare")
            else:
                why = "that's a small count for one drive"
            v.update(verdict=part, confirm=True, text=f"It looks like the {part}: the misfire moved to {at(part)} "
                     f"and cylinder {cyl} is now {now:g} (was {was:g}), but {why}.",
                     next=f"Drive the same route once more and re-scan to confirm before buying it. If cylinder "
                          f"{moves[part]} still misfires: {NEXT[part]}")
    elif quiet and elsewhere:
        v.update(verdict="other", text=f"Cylinder {cyl} is quiet ({now:g}, was {was:g}), but cylinder "
                 f"{', '.join(f'{n} ({after(n):g})' for n in elsewhere)} now misfires and no part went there. Recheck "
                 "every connector and boot you touched, then drive and re-scan.")
    elif quiet:
        lead = f"Cylinder {cyl} has no misfires" if unchanged else "No misfires"
        if noise:
            lead = (f"Only small counts ({', '.join(at(p) for p in noise)}, none near cylinder {cyl}'s {was:g}) "
                    f"and cylinder {cyl} is quiet")
        v.update(verdict="gone", text=f"{lead} on the drive after the swap (cylinder {cyl}: {now:g}, was {was:g}). "
                 "Either reseating fixed a bad connection, or this drive didn't trigger it. Drive the same route once "
                 "more and re-scan; if it stays clean, it was the connection. Leave the parts where they are.")
    elif hits and held:
        v.update(verdict="mixed", confirm=True, part=hits[0], text=f"Misfires on cylinder {cyl} ({now:g}, was {was:g}) and on "
                 f"{at(hits[0])}, where the {hits[0]} went. Two faults, or the drive was too short. Drive once more "
                 "and re-scan before buying anything.")
    elif hits:
        part = hits[0]
        v.update(verdict="partly", part=part, confirm=True, text=f"The misfire mostly followed the {part} to {at(part)}, but "
                 f"cylinder {cyl} still has {now:g} (was {was:g}).",
                 next=f"Likely the {part}. Drive the same route once more and re-scan to confirm before buying it.")
    else:
        v.update(verdict="stayed", text=f"The misfire stayed on cylinder {cyl} ({now:g} counts, was {was:g}); the "
                 f"{' and '.join(moves)} moved without it, so {'they are' if len(moves) > 1 else 'it is'} not the "
                 "cause.", next=INJECTOR if injector_left else COMPRESSION,
                 next_step="injector" if injector_left else "compression")
    if unchanged:
        v["still_misfiring"] = unchanged
        those = ", ".join(f"{c} ({after(c):g})" for c in unchanged)
        v["text"] += (f" Cylinder {those} misfired before the swap too and wasn't part of it: unchanged, it needs "
                      f"its own swap test (misfire swap --cyl {unchanged[0]}).")
    return v


# ----------------------------------------------------------------------------- output
def print_check(r):
    print(f"Misfire check, {r['scan']}: {r['verdict'].upper()}")
    print(r["summary"])
    if r["cylinders"]:
        print("  cyl  last drive  10-drive avg")
        for c in r["cylinders"]:
            cur = "-" if c["current"] is None else f"{c['current']:g}"
            avg = "-" if c["avg10"] is None else f"{c['avg10']:g}"
            print(f"  {c['cylinder']:>3}  {cur:>10}  {avg:>12}{'   <-- worst' if c['flagged'] else ''}")
    mc = [f"{k} {', '.join(v)}" for k, v in r["codes"].items() if v]
    print(f"Misfire codes: {'; '.join(mc) if mc else 'none'}. Misfire monitor: {r['monitor'] or 'not in scan'}.")
    print(f"Misfires ruled out: {'yes' if r['misfires_ruled_out'] else 'no'} ({r['ruled_out_basis']}; "
          f"confidence {r['confidence']}).")
    print(f"Next: {r['next']}")


def print_plan(plan, path):
    m = plan["moves"]
    print(f"Swap test, cylinder {plan['cylinder']} (before: {plan['before_scan']}). Plan saved: {path}")
    print("Moves: " + ", ".join(f"{p} {plan['cylinder']} <-> {c}" for p, c in m.items()))
    print("Banks: " + " / ".join(",".join(map(str, b)) for b in plan["layout"]["banks"]) +
          f" (from {plan['layout']['source']})")
    for note in (plan["layout"].get("note"), plan.get("warning")):
        if note:
            print("NOTE: " + note)
    for s in plan["steps"]:
        print(f"{s['n']}. {s['text']}\n   spoken: \"{s['cue']}\"")


def jdump(x):
    print(json.dumps(x, indent=1, ensure_ascii=False))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["check", "swap", "verdict", "say"])
    ap.add_argument("paths", nargs="*", help="[vehicle dir] [scan] (say: the step number)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--cyl", type=int)
    ap.add_argument("--parts", help="parts to move: coil, plug, wire, injector (default: coil,plug; plug,wire for "
                                    "waste-spark or distributor ignition)")
    ap.add_argument("--coil-type", choices=COIL_TYPES, help="cop (coil on plug), waste (coil pack/rail), "
                                                             "distributor; default from profile.md, else unknown")
    for p in PARTS:
        ap.add_argument(f"--{p}-to", type=int, dest=f"{p}_to")
    ap.add_argument("--banks", help="cylinders per bank, e.g. '1-3/4-6' or '1,3,5/2,4,6'")
    a = ap.parse_args(argv)

    if a.cmd == "say":
        step = [p for p in a.paths if p.isdigit()]
        rest = [p for p in a.paths if not p.isdigit()]
        d, _ = split_paths(rest)
        plan = json.loads((d / PLAN).read_text(encoding="utf-8")) if (d / PLAN).exists() else None
        if not plan or not step:
            sys.exit(f"say <step>: needs {d / PLAN} (run misfire swap first) and a step number")
        s = next((s for s in plan["steps"] if s["n"] == int(step[0])), None)
        if not s:
            sys.exit(f"no step {step[0]} (1-{len(plan['steps'])})")
        import cue  # noqa: E402  (imports diag and platform_util; only needed here)
        cue.cue(s["cue"])
        return

    d, f = split_paths(a.paths)
    if a.cmd == "verdict":
        pp = d / PLAN
        if not pp.exists():
            sys.exit(f"no {pp}: run `misfire swap` before the swap")
        plan = json.loads(pp.read_text(encoding="utf-8"))
        f = f or newest_scan(d, after=plan["before_scan"])
        if not f:
            sys.exit(f"no scan newer than {plan['before_scan']}: drive, then `./diag <vehicle> obd_tool scan`")
        v = swap_verdict(plan, load_scan(f))
        if v["verdict"] not in NOT_A_VERDICT:
            plan["results"] = [r for r in plan.get("results", []) if r.get("after_scan") != v["after_scan"]] + [v]
            pp.write_text(json.dumps(plan, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        if a.json:
            jdump(v)
        else:
            print(f"Swap verdict, {v['after_scan']}: {v['verdict'].upper()}")
            print(v["text"])
            if v.get("next"):
                print(f"Next: {v['next']}")
        return

    f = f or newest_scan(d)
    if not f:
        sys.exit(f"no scans in {d / 'scans'}: run `./diag <vehicle> obd_tool scan` first")
    if a.cmd == "check":
        r = analyse(load_scan(f))
        jdump(r) if a.json else print_check(r)
        return
    parts = [p.strip() for p in a.parts.split(",") if p.strip()] if a.parts else None
    bad = [p for p in parts or [] if p not in PARTS]
    if bad or parts == []:
        sys.exit(f"--parts: choose from {', '.join(PARTS)}")
    plan = make_plan(d, f, a.cyl, parts, {p: getattr(a, f"{p}_to") for p in PARTS}, a.banks, a.coil_type)
    path = d / PLAN
    path.write_text(json.dumps(plan, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    jdump(plan) if a.json else print_plan(plan, path)


if __name__ == "__main__":
    main()
