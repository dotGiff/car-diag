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
    (vacuum_leak, fuel_or_maf, borderline, inconclusive) or no test B log: /lean-vacuum.
gate(d, scans=None, trims=None)   both, plus the order: misfires first (raw fuel cooks a converter fastest), but
    a spread misfire is the lean path itself, so lean first then.
catalyst_fails(scans, mid, since)   separate monitor runs where that catalyst MID failed at or after `since`
    (the test B log's start). A converter needs CAT_FAILS of them: the fail has to repeat after the mixture is
    proven right.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clear_check  # noqa: E402
import lean_check  # noqa: E402
import misfire  # noqa: E402
from scan_data import load_scans, mode06_tests  # noqa: E402

CAT_FAILS = 2              # catalyst must fail in this many monitor runs after the mixture is proven right
CAT_MID = {1: 0x21, 2: 0x22, 3: 0x23, 4: 0x24}
MISFIRE_FAULTS = ("single", "few", "spread", "code_only", "clearing")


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
    """'YYYY-MM-DDTHH:MM' when a log started: the name's date, and its HHMM or else the first row's wall clock."""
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
    return m.group(1)


# ------------------------------------------------------------------------------------- repeat fails
def mid_result(s, mid):
    """MID `mid`'s result in one scan, judged over every test of that MID (scan_data.mode06_tests): any FAIL
    makes it a FAIL (that test is returned), else the first test; None when the MID is missing."""
    tests = [x for x in mode06_tests(s) if x.get("mid") == mid]
    return next((x for x in tests if x.get("status") == "FAIL"), tests[0] if tests else None)


def catalyst_fails(scans, mid, since=""):
    """Scans (at or after `since`) where catalyst MID `mid` FAILS, counting a result once: Mode 06 keeps the last
    result until the monitor re-runs, so a scan counts only on a different day, after more warm-ups, or with a
    changed value than the last counted one."""
    out, last = [], None
    for s in scans:
        if (s.get("taken_at") or "") < since:
            continue
        r = mid_result(s, mid)
        if not r or r.get("status") != "FAIL":
            continue
        wu = (s.get("since_clear") or {}).get("warmups")
        cur = {"file": s["file"], "day": (s.get("taken_at") or "")[:10], "warmups": wu, "value": r.get("value"),
               "max": r.get("max")}
        if last is not None:
            reran = (cur["day"] != last["day"]
                     or (wu is not None and last["warmups"] is not None and wu > last["warmups"])
                     or cur["value"] != last["value"])
            if not reran:
                continue
        out.append(cur)
        last = cur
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
        reasons.append("no per-cylinder misfire counts on this car: can't rule out misfires from Mode 06. "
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


def gate(d, scans=None, trims=None):
    """Both checks and the order. `scans` overrides load_scans(d); `trims` is the test B log (default: newest)."""
    d = Path(d)
    scans = load_scans(d) if scans is None else scans
    tlog = trims_log(d, trims)
    tv = lean_check.analyse_trims(tlog)["verdict"] if tlog else None
    mis = misfire_check(scans[-1] if scans else None)
    lean = lean_check_verdict(tv, tlog)
    blocked = [k for k, g in (("misfire", mis), ("lean", lean)) if g["status"] == "blocked"]
    if "misfire" in blocked and "lean" in blocked and mis.get("route") == "/lean-vacuum":
        blocked = ["lean", "misfire"]  # a spread misfire is the lean path itself
    first = {"misfire": mis, "lean": lean}[blocked[0]]["route"] if blocked else None
    return {"clear": not blocked, "fix_first": first, "order": blocked, "misfire": mis, "lean": lean,
            "test_b": str(tlog) if tlog else None, "since": log_start(tlog) if tlog else "",
            "reasons": lean["reasons"] + mis["reasons"], "evidence": lean["evidence"] + mis["evidence"],
            "cautions": mis["cautions"], "scans": scans}


def bank_fails(g, bank):
    """Repeat-fail runs for one bank since the gate's test B log."""
    return catalyst_fails(g["scans"], CAT_MID[bank], g["since"])
