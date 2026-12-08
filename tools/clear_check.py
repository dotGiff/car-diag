#!/usr/bin/env python3
"""Were the codes cleared recently? A plain-words verdict from a key-on scan. Read-only, no adapter.

    ./diag <vehicle> clear_check [--for buyer|owner] [--speak] [--json]     # newest scan of that car
    ./diag run clear_check <dir | scan.md | scan.json> [--for ...] [--speak] [--json]

Verdicts:
  clean    codes last cleared long ago: the monitors have had time to catch hidden faults
  recent   codes cleared recently: whatever was wrong may not show yet (a seller's wipe before a showing)
  unknown  can't tell: the car doesn't report the clear counters and the monitors don't settle it

Evidence: miles and warm-ups since the clear (PIDs 0x31/0x30), engine time since it (0x4E), incomplete
monitors (evap left out: it is often incomplete on a healthy car), permanent codes with no matching stored
code (they survive a clear), and a counter that went down since an earlier scan of the same car.

--for buyer (default) words it for a used-car check (/test-drive); --for owner for your own car
(/check-engine): "monitors not ready yet, the light may come back". --speak says the short version out
loud (only when voice is on: `./diag voice`). The scorecard's codes_not_cleared check uses verdict() too,
so the thresholds below are the only ones. Stdlib only.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_data import load_scan, not_read, scan_files, unreadable, unreadable_text  # noqa: E402

MI_PER_KM = 0.621371

# ---------------------------------------------------------------------------- thresholds (the one place)
# A fresh clear resets the counters to 0 and every non-continuous monitor to incomplete. Most monitors finish
# within a few drive cycles (~50-100 mi, 3-10 warm-ups), so a clear under FAIL_* is the classic pre-sale wipe:
# faults that take a few drives to re-set are still hidden. WARN_* is "fairly recent: ask why". Warm-ups count
# once per cold start that warms the coolant ~22 °C (40 °F) to at least 70 °C (160 °F).
FAIL_MI = 200          # under this many miles since the clear -> recent (fail)
FAIL_WARMUPS = 20      # or under this many warm-ups -> recent (fail)
WARN_MI = 500          # under this -> recent (warn: fairly recent, ask why)
WARN_WARMUPS = 40
MANY_INCOMPLETE = 2    # this many incomplete monitors (evap excluded) = "not finished since a reset"
THRESHOLDS = {"fail_mi": FAIL_MI, "fail_warmups": FAIL_WARMUPS, "warn_mi": WARN_MI,
              "warn_warmups": WARN_WARMUPS, "many_incomplete": MANY_INCOMPLETE,
              "evap_excluded": True}
STATUS = {("recent", "fail"): "fail", ("recent", "warn"): "warn", ("clean", None): "pass",
          ("unknown", "warn"): "warn", ("unknown", None): "pending"}


def _plain(monitor):
    return monitor.replace("_MONITORING", "").replace("_SYSTEM", "").replace("_", " ").lower().replace("egr vvt", "EGR/VVT")


def _since(mi, wu):
    parts = []
    if mi is not None:
        parts.append(f"{round(mi):,} mi")
    if wu is not None:
        parts.append(f"{wu} warm-up" + ("" if wu == 1 else "s"))
    return " and ".join(parts)


def counters_dropped(prev, cur):
    """True when a since-clear counter went down between two scans of one car: cleared in between."""
    if not prev or not cur:
        return False
    a, b = prev.get("since_clear") or {}, cur.get("since_clear") or {}
    da, db = a.get("distance_km"), b.get("distance_km")
    wa, wb = a.get("warmups"), b.get("warmups")
    return bool((da is not None and db is not None and db < da - 1) or (wa is not None and wb is not None and wb < wa))


def verdict(rec, prev=None):
    """Verdict dict for one structured scan record (scan_data schema). `prev`: an earlier scan of the same car."""
    sc = rec.get("since_clear") or {}
    km, wu, minutes = sc.get("distance_km"), sc.get("warmups"), sc.get("minutes")
    mi = km * MI_PER_KM if km is not None else None
    wu = int(wu) if wu is not None else None
    ready = rec.get("readiness") or {}
    supported = {k: s for k, s in ready.items() if s != "not_supported"}
    incomplete = [k for k, s in supported.items() if s == "incomplete"]
    inc = [k for k in incomplete if not k.startswith("EVAPORATIVE")]
    codes = rec.get("codes") or {}
    active = set(codes.get("stored") or []) | set(codes.get("pending") or [])
    unread = unreadable(rec)  # code lists the scan couldn't decode, even partly: unknown, never "none" (#39)
    # "Permanent with no stored code" needs complete stored and pending lists (a cut-short stored list makes a
    # stored code look missing) and a permanent list: otherwise it can't be checked, and isn't claimed.
    perm_only = [] if unread else [c for c in codes.get("permanent") or [] if c not in active]
    dropped = counters_dropped(prev, rec)
    unread_sec = not_read(rec) & {"readiness", "pids"}  # the scan couldn't read them: unknown, not unreported

    have_counters = mi is not None or wu is not None
    reason = None
    if have_counters:
        if (mi is not None and mi < FAIL_MI) or (wu is not None and wu < FAIL_WARMUPS):
            v, level = "recent", "fail"
        elif (mi is not None and mi < WARN_MI) or (wu is not None and wu < WARN_WARMUPS):
            v, level = "recent", "warn"
        elif len(inc) >= MANY_INCOMPLETE:
            v, level = "unknown", "warn"
            reason = (f"the counters say {_since(mi, wu)} ago, but {len(inc)} monitors aren't done. A battery "
                      "disconnect or module reset also does that, or a fault keeps them from running")
        else:
            v, level = "clean", None
    elif unread_sec:
        v, level = "unknown", None
        reason = ("this scan couldn't read " + " or ".join(
            x for k, x in (("pids", "miles since the clear"), ("readiness", "monitor status")) if k in unread_sec)
            + " (adapter/read failure). Re-scan with the key on")
    elif not supported:
        v, level = "unknown", None
        reason = "the car doesn't report miles since the clear or monitor status"
    elif len(inc) >= MANY_INCOMPLETE or (perm_only and inc):
        v, level = "recent", "warn"
    elif unread and inc:  # a permanent code with no stored one would make this "recent"; can't see the codes
        v, level = "unknown", None
        reason = ("the car doesn't report miles since the clear, some monitors aren't done, and its "
                  + unreadable_text(unread))
    else:
        v, level = "unknown", None
        reason = ("the car doesn't report miles since the clear. Monitors are "
                  + ("all done" if not inc else "mostly done") + ", so no clear in the last few drives")
    # A counter drop since the previous scan is evidence only: the current counters decide. (A drop needs both
    # scans' counters, and current counters under WARN_* already make it "recent", so it never forces a verdict.)
    prev_day = ((prev or {}).get("taken_at") or "")[:10] or "earlier"

    n_inc = len(incomplete)  # shown to people: every monitor not ready (the thresholds leave evap out)
    evidence = []
    if have_counters:
        evidence.append(f"Since the last clear: {_since(mi, wu)}"
                        + (f", {minutes / 60:,.1f} engine hours" if minutes is not None else ""))
    elif "pids" in unread_sec:
        evidence.append("Miles and warm-ups since the clear: couldn't read (adapter/read failure)")
    else:
        evidence.append("Miles and warm-ups since the clear: not reported by this car")
    if "readiness" in unread_sec:
        evidence.append("Monitors: couldn't read (adapter/read failure)")
    if supported:
        evidence.append(f"Monitors: {len(supported) - len(incomplete)}/{len(supported)} complete"
                        + (f"; not ready: {', '.join(_plain(k) for k in incomplete)}" if incomplete else "")
                        + (" (evap alone is normal)" if incomplete and not inc else ""))
    if perm_only:
        evidence.append(f"Permanent with no stored code: {', '.join(perm_only)}. Permanent codes survive a clear"
                        + (" (with this many miles, they are just waiting for their monitor to pass)"
                           if v == "clean" else ""))
    if unread:
        evidence.append(unreadable_text(unread)[0].upper() + unreadable_text(unread)[1:]
                        + ": permanent codes with no stored code can't be checked")
    if dropped:
        evidence.append(f"Cleared since the {prev.get('taken_at') or 'earlier'} scan: "
                        f"the since-clear counters went down")

    since = _since(mi, wu)
    not_ready = (f"{n_inc} monitor{'s' if n_inc != 1 else ''} not ready" if n_inc else "monitors ready")
    if v == "recent":
        when = f"{since} ago" if since else "recently"
        if since and (mi or 0) < 1 and not wu:
            when = f"just now ({since})"
        if dropped and prev:
            when += f", since the {prev_day} scan"
        buyer = (f"Codes were cleared {'recently' if level == 'fail' else 'fairly recently'}: {when}, {not_ready}. "
                 + ("Whatever was wrong may not show yet. " if level == "fail" else "")
                 + "Ask the seller why.")
        if not have_counters:
            buyer = (f"Codes were probably cleared recently: {not_ready}"
                     + (f", and permanent {', '.join(perm_only)} with no stored code" if perm_only else "")
                     + ". The car doesn't report miles since the clear. Ask the seller why.")
        owner = (f"Codes were cleared {when}. "
                 + (f"{n_inc} monitor{'s' if n_inc != 1 else ''} not ready yet, so the light may come back. "
                    if n_inc else "Monitors are ready, but some faults take more drives to come back. ")
                 + "Drive normally for a week before judging a repair.")
        say_b = "Codes were cleared recently. Ask the seller why."
        say_o = "Codes were cleared recently. Monitors not ready yet." if n_inc else "Codes were cleared recently."
    elif v == "clean":
        if incomplete or perm_only:
            caveat = ((f" Not run yet: {', '.join(_plain(k) for k in incomplete)}, so a fault there may not show "
                       "yet." if incomplete else "")
                      + (f" Permanent {', '.join(perm_only)} with no stored code: an old fault whose monitor "
                         "hasn't passed since." if perm_only else ""))
        else:
            caveat = " Every monitor has run since then." if supported else ""  # no readiness data: no claim
        ago = f"{since} ago" + (f" (since the {prev_day} scan)" if dropped else "")
        buyer = f"No recent code clear: last cleared {ago}." + caveat
        owner = f"Codes last cleared {ago}, so this isn't a fresh clear." + caveat
        say_b = say_o = "No recent code clear."
    else:
        buyer = f"Can't tell if the codes were cleared: {reason}."
        owner = buyer
        say_b = say_o = "Can't tell if the codes were cleared."

    return {"verdict": v, "status": STATUS[(v, level)], "level": level,
            "miles": round(mi) if mi is not None else None, "warmups": wu,
            "engine_hours": round(minutes / 60, 1) if minutes is not None else None,
            "monitors": {"supported": len(supported), "complete": len(supported) - len(incomplete),
                         "incomplete": incomplete, "incomplete_non_evap": inc},
            "permanent_only": perm_only, "codes_unreadable": sorted(unread), "cleared_since_prev": dropped,
            "prev_scan": prev.get("file") if dropped and prev else None,
            "scan": rec.get("file"), "taken_at": rec.get("taken_at"),
            "value": since or None, "reason": reason, "evidence": evidence,
            "text": {"buyer": buyer, "owner": owner}, "say": {"buyer": say_b, "owner": say_o},
            "thresholds": THRESHOLDS}


# ---------------------------------------------------------------------------- CLI
def previous_scan(path):
    """Record of the scan just before this scan file in its vehicle's scans/ dir, or None."""
    p = Path(path)
    files = scan_files(p.parent.parent) if p.parent.name == "scans" else []
    stems = [f.stem for f in files]
    i = stems.index(p.stem) if p.stem in stems else 0
    return _readable_before(files[:i])


def _readable_before(files):
    """The newest of these scans that read its since-clear counters: one that couldn't is no baseline for a
    counter drop (#80)."""
    for f in reversed(files):
        rec = load_scan(f)
        if "pids" not in not_read(rec):
            return rec
    return None


def pick(path):
    """(scan record, previous record or None) for a vehicle dir / scans dir / scan file."""
    p = Path(path)
    if p.is_file():
        return load_scan(p), previous_scan(p)
    d = p.parent if p.name == "scans" else p
    files = scan_files(d)
    if not files:
        sys.exit(f"no scans in {d / 'scans'}: run `./diag <vehicle> obd_tool scan` (key on) first")
    return load_scan(files[-1]), _readable_before(files[:-1])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", nargs="?", default=".", help="vehicle dir (default: here), scans dir or one scan")
    ap.add_argument("--for", dest="audience", choices=["buyer", "owner"], default="buyer")
    ap.add_argument("--speak", action="store_true", help="say the short verdict (only when voice is on)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rec, prev = pick(a.path)
    r = verdict(rec, prev)
    if a.json:
        print(json.dumps(r, indent=1, ensure_ascii=False))
    else:
        print(r["text"][a.audience])
        for e in r["evidence"]:
            print(f"  - {e}")
        print(f"  ({r['verdict']}: scan {r['scan']}; thresholds: recent under {FAIL_MI} mi or {FAIL_WARMUPS} "
              f"warm-ups, fairly recent under {WARN_MI} mi or {WARN_WARMUPS})")
    if a.speak:
        import contextlib
        import platform_util as pu
        with contextlib.redirect_stdout(sys.stderr if a.json else sys.stdout):  # keep --json output clean
            pu.say_cue(r["say"][a.audience], wait=True)
    return r


if __name__ == "__main__":
    main()
