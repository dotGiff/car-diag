#!/usr/bin/env python3
"""The one converter gate, shared by cat_check (/catalyst) and parts (/parts). A library: no CLI. Stdlib only.

CLAUDE.md: no converter until misfires and lean running are fixed. Both tools import these functions, so they
can't disagree on whether the root causes are cleared.

misfire_check(rec)   on the newest scan:
    blocked  misfire.analyse() says misfires_ruled_out false (recent clear, permanent code, monitor incomplete,
             any misfire ...), route /misfire (a spread misfire: /lean-vacuum);
             or verdict "no_data" / no per-cylinder counts at all (a converter needs the counts to exist);
             or any per-cylinder Mode 06 count above 0 (stricter than /misfire's floor of 5)
    caution  clear_check says the codes were cleared fairly recently ("warn"): not a block
    clear    otherwise
lean_check_verdict(tv)   on lean_check.analyse_trims(test B)["verdict"]:
    clear only when lean is false, pattern "normal" and confidence not "low".
    "rich" blocks too (a rich mixture overheats and fouls a converter), route /check-engine; anything else
    (vacuum_leak, fuel_or_maf, lambda_only_lean, borderline, inconclusive) or no test B log: /lean-vacuum.
    gate() adds two more blocks to the lean side:
      - an undated test B (log_start can't read YYYY-MM-DD and a time from the name, HHMM or the first row's
        wall clock; never the file's modified time): the repeat-fail count needs to know when it ran.
      - a mixture code on the newest scan (P0171/P0174 lean → /lean-vacuum, P0172/P0175 rich → /check-engine;
        stored, pending or permanent), even when test B reads normal: the code is newer evidence.
gate(d, scans=None, trims=None)   both, plus the order: misfires first (raw fuel cooks a converter fastest), but
    a spread misfire is the lean path itself, so lean first then.
catalyst_fails(scans, mid, since)   separate monitor runs where that catalyst MID failed at or after `since`
    (the test B log's start). A run counts only when it can be shown to be new: Mode 06 keeps the last result
    until the monitor re-runs, so a fail is a run only when its value differs from the result before it (the
    last one before `since`, then the previous scan), or when the codes were cleared after `since` and after the
    previous scan (a clear resets Mode 06; shown only by a since-clear counter drop between two scans after
    `since`, never by since-clear minutes, which are engine run time). A first fail with nothing earlier to compare against is the
    baseline, not a run. A converter needs CAT_FAILS of them: the fail has to repeat after the mixture is
    proven right.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clear_check  # noqa: E402
import lean_check  # noqa: E402
import misfire  # noqa: E402
from scan_data import load_scans, mode06_tests, not_read, unreadable, unreadable_text  # noqa: E402

CAT_FAILS = 2              # catalyst must fail in this many monitor runs after the mixture is proven right
CAT_MID = {1: 0x21, 2: 0x22, 3: 0x23, 4: 0x24}
MISFIRE_FAULTS = ("single", "few", "spread", "code_only", "clearing")
LEAN_CODES = ("P0171", "P0174")
RICH_CODES = ("P0172", "P0175")
UNDATED = "can't tell when test B ran: name it YYYY-MM-DD_HHMM_…"


# ------------------------------------------------------------------------------------- test B log
def trims_log(d, given=None):
    """The test B log: `given` (a path, or relative to the vehicle dir), else the newest logs/*2500*.csv."""
    d = Path(d)
    if given:
        p = Path(given).expanduser()
        if not p.exists() and (d / given).exists():
            p = d / given
        return p if p.exists() else None
    return lean_check.newest(d, ["2500"]) if (d / "logs").is_dir() else None


def log_start(path):
    """'YYYY-MM-DDTHH:MM' when a log started: the name's date, and its HHMM or else the first row's wall clock.
    "" when that can't be read (no date in the name, or a date but no time): never the file's modified time."""
    p = Path(path)
    m = re.match(r"(\d{4}-\d{2}-\d{2})(?:_(\d{2})(\d{2}))?_", p.name)
    if not m:
        return ""
    if m.group(2):
        return f"{m.group(1)}T{m.group(2)}:{m.group(3)}"
    try:
        with open(p, encoding="utf-8") as fh:
            head = fh.readline().strip().split(",")
            row = fh.readline().strip().split(",")
        w = row[head.index("wall")] if "wall" in head else ""
        t = lean_check.TIME_RE.search(w)
        if t:
            return f"{m.group(1)}T{int(t.group(1)):02d}:{t.group(2)}"
    except (OSError, IndexError, ValueError):
        pass
    return ""


# ------------------------------------------------------------------------------------- repeat fails
def mid_result(s, mid):
    """MID `mid`'s result in one scan, judged over every test of that MID (scan_data.mode06_tests): any FAIL
    makes it a FAIL (that test is returned), else the first test; None when the MID is missing."""
    tests = [x for x in mode06_tests(s) if x.get("mid") == mid]
    return next((x for x in tests if x.get("status") == "FAIL"), tests[0] if tests else None)


def cleared_after(s, since, last):
    """True when the codes were provably cleared after `since` and after `last` (the previous scan): a since-clear
    counter (warm-ups or distance) dropped between `last` and this scan, both at or after `since`. A clear resets
    Mode 06, so the next result is a fresh monitor run. Since-clear minutes (PID 0x4E) are engine RUN time, not
    wall-clock time, so they can only show a clear came before a point, never after one: not used here."""
    return bool(last is not None and (last.get("taken_at") or "") >= since
                and (s.get("taken_at") or "") >= since and clear_check.counters_dropped(last, s))


def catalyst_fails(scans, mid, since=""):
    """Separate monitor runs, at or after `since`, where catalyst MID `mid` FAILS. Mode 06 keeps the last result
    until the monitor re-runs, so a fail counts only when it can be shown to be new: its value differs from the
    result before it (the last one before `since`, then each previous scan), or the codes were cleared after
    `since` and after the previous scan (cleared_after). A first fail with nothing before it to compare is only
    the baseline (it may be left over from before the fix); a key-on and a hot scan with one value are one run,
    whatever the day or warm-up count."""
    out, prev, last, reset = [], None, None, False
    for s in scans:
        t = s.get("taken_at") or ""
        if t >= since and cleared_after(s, since, last):
            reset = True
        if "pids" not in not_read(s):   # a scan that couldn't read the since-clear counters can't show a clear
            last = s
        r = mid_result(s, mid)
        if not r:
            continue
        v = r.get("value")
        if t < since:
            prev = v
            continue
        new, why = (True, "cleared") if reset else ((prev is not None and v != prev), "new value")
        reset, prev = False, v
        if r.get("status") != "FAIL" or not new:
            continue
        out.append({"file": s["file"], "day": t[:10], "warmups": (s.get("since_clear") or {}).get("warmups"),
                    "value": v, "max": r.get("max"), "tid": r.get("tid"), "why": why})
    return out


# ------------------------------------------------------------------------------------- the two checks
def misfire_check(rec):
    """{status clear|caution|blocked, verdict, route, summary, reasons[], evidence[], cautions[], scan}."""
    if rec is None:
        return {"status": "blocked", "verdict": "not_checked", "route": "/misfire", "scan": None,
                "summary": "Misfires not checked: no scan. Scan after a drive first.",
                "reasons": ["no scans: run obd_tool scan"], "evidence": [], "cautions": []}
    m = misfire.analyse(rec)
    reasons, ev, cautions = [], [], []
    route = None
    if not m["misfires_ruled_out"]:
        route = "/lean-vacuum" if m.get("route") == "/lean-vacuum" else "/misfire"
        reasons.append(f"misfires not ruled out ({rec['file']}: misfire verdict {m['verdict']}; "
                       f"{m.get('ruled_out_basis') or m.get('summary') or ''}): {route} first")
    else:
        ev.append(f"{rec['file']}: misfire verdict {m['verdict']} ({m.get('ruled_out_basis') or ''}), "
                  f"confidence {m.get('confidence')}")
    cyls = misfire.cylinder_counts(rec)
    # misfire's "no_data" (monitor complete, no codes, but no per-cylinder counts) rules misfires out for
    # /misfire with low confidence. Not enough for the most expensive part: the counts must exist.
    if m["verdict"] == "no_data" or not any(x.get("current") is not None or x.get("avg10") is not None
                                            for x in cyls.values()):
        route = route or "/misfire"
        reasons.append("this scan couldn't read Mode 06 (adapter/read failure): no per-cylinder misfire counts. "
                       "Re-scan with the key on" if "mode06" in not_read(rec) else
                       "no per-cylinder misfire counts on this car: can't rule out misfires from Mode 06. "
                       "Clear misfire codes and a smooth idle aren't proof; get a shop misfire check")
    busy = sorted(c for c, x in cyls.items() if (x["current"] or 0) > 0 or (x["avg10"] or 0) > 0)
    if busy:
        route = route or "/misfire"
        reasons.append(f"Mode 06 misfire counts above 0 on cylinder {', '.join(map(str, busy))}")
    cl = clear_check.verdict(rec)
    if cl.get("verdict") == "recent" and cl.get("level") == "warn":
        cautions.append(f"codes cleared fairly recently ({clear_check._since(cl.get('miles'), cl.get('warmups'))}"
                        "): the misfire and catalyst monitors have had few runs; re-scan after more driving")
    summary = m.get("summary") or ""
    if reasons and m["misfires_ruled_out"]:
        summary = reasons[0][0].upper() + reasons[0][1:] + "."
    if cautions:
        summary += " Caution: " + cautions[0] + "."
    return {"status": "blocked" if reasons else ("caution" if cautions else "clear"), "verdict": m["verdict"],
            "route": route, "summary": summary, "reasons": reasons, "evidence": ev, "cautions": cautions,
            "scan": rec.get("file")}


def lean_check_verdict(tv, log=None):
    """{status clear|blocked, pattern, confidence, lean, route, reasons[], evidence[], log, ...}."""
    name = Path(log).name if log else None
    if tv is None:
        return {"status": "blocked", "pattern": "not_tested", "confidence": None, "lean": None, "log": None,
                "route": "/lean-vacuum", "summary": "Lean running not checked: no test B log (warm idle → 2,500 → idle).",
                "reasons": ["no test B log (warm idle → 2,500 → idle): run /lean-vacuum §3 first"], "evidence": []}
    g = {"pattern": tv.get("pattern"), "confidence": tv.get("confidence"), "lean": tv.get("lean"), "log": name,
         "summary": tv.get("summary"), "idle_total_pct": tv.get("idle_total_pct"),
         "load_total_pct": tv.get("load_total_pct"), "reasons": [],
         "evidence": [f"lean_check trims {name}: {tv.get('pattern')} ({tv.get('scope') or '-'}), "
                      f"confidence {tv.get('confidence')}"]}
    if tv.get("lean") is False and tv.get("pattern") == "normal" and tv.get("confidence") != "low":
        g.update(status="clear", route=None)
    elif tv.get("pattern") == "rich":
        g.update(status="blocked", route="/check-engine")
        g["reasons"].append("test B says rich: a rich mixture overheats and fouls converters, fix it first "
                            "(/check-engine, rich branch)")
    else:
        g.update(status="blocked", route="/lean-vacuum")
        g["reasons"].append(f"lean running not ruled out (test B: {tv.get('pattern')}, lean "
                            f"{'null' if tv.get('lean') is None else str(tv.get('lean')).lower()}): fix that first, "
                            "a lean engine kills converters")
    return g


def mixture_codes(rec):
    """{"lean": [...], "rich": [...]}: P0171/P0174 and P0172/P0175 on a scan, stored, pending or permanent."""
    codes = (rec or {}).get("codes") or {}
    have = {c for k in ("stored", "pending", "permanent") for c in codes.get(k) or []}
    return {"lean": [c for c in LEAN_CODES if c in have], "rich": [c for c in RICH_CODES if c in have]}


def _block(lean, route, reason):
    if lean["status"] != "blocked":
        lean.update(status="blocked", route=route)
    lean["reasons"].append(reason)


def gate(d, scans=None, trims=None):
    """Both checks and the order. `scans` overrides load_scans(d); `trims` is the test B log (default: newest)."""
    d = Path(d)
    scans = load_scans(d) if scans is None else scans
    tlog = trims_log(d, trims)
    tv = lean_check.analyse_trims(tlog)["verdict"] if tlog else None
    mis = misfire_check(scans[-1] if scans else None)
    lean = lean_check_verdict(tv, tlog)
    since = log_start(tlog) if tlog else ""
    if tlog and not since:
        _block(lean, "/lean-vacuum", f"{UNDATED} ({Path(tlog).name}; re-run test B with obd_log, which names it)")
    mc = mixture_codes(scans[-1] if scans else None)
    if mc["lean"]:
        _block(lean, "/lean-vacuum", f"lean code {', '.join(mc['lean'])} on the newest scan ({scans[-1]['file']}), "
                                     "newer than test B can vouch for: fix the lean running first (/lean-vacuum)")
    unread = unreadable(scans[-1]) if scans else set()
    if unread:  # a lean or rich code there would block: unknown codes can't clear the gate (#39)
        _block(lean, "/check-engine", f"newest scan ({scans[-1]['file']}): {unreadable_text(unread)}, so lean/rich "
                                      "codes can't be ruled out: re-scan, or read codes with another tool")
    if mc["rich"]:
        _block(lean, "/check-engine", f"rich code {', '.join(mc['rich'])} on the newest scan ({scans[-1]['file']}): "
                                      "a rich mixture fouls converters, fix it first (/check-engine, rich branch)")
    blocked = [k for k, g in (("misfire", mis), ("lean", lean)) if g["status"] == "blocked"]
    if "misfire" in blocked and "lean" in blocked and mis.get("route") == "/lean-vacuum":
        blocked = ["lean", "misfire"]  # a spread misfire is the lean path itself
    first = {"misfire": mis, "lean": lean}[blocked[0]]["route"] if blocked else None
    return {"clear": not blocked, "fix_first": first, "order": blocked, "misfire": mis, "lean": lean,
            "test_b": str(tlog) if tlog else None, "since": since,
            "reasons": lean["reasons"] + mis["reasons"], "evidence": lean["evidence"] + mis["evidence"],
            "cautions": mis["cautions"], "scans": scans}


def bank_fails(g, bank):
    """Repeat-fail runs for one bank since the gate's test B log."""
    return catalyst_fails(g["scans"], CAT_MID[bank], g["since"])
