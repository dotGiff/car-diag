#!/usr/bin/env python3
"""Condition-triggered captures during a logged drive: when something specific happens on the car, mark the
moment and save a small evidence file around it, so it can be found later without scrolling the whole CSV.

Used by obd_log (drive logs only: test names containing "drive"), drive_watch (spoken alert) and drive stop
(summary). Rules live in tools/triggers.json (data only; format in its "_about" and in the README):

  new_engine_code  (live)  a pending or stored code that wasn't there at the start, or the check engine light
                           turning on. The logger reads Mode 01 PID 01 (MIL bit + code count) in its slow group;
                           when either changes it reads Mode 07 and Mode 03 once. PID 01's count covers stored
                           codes only, so Mode 07 alone is also read every PENDING_EVERY_S (30 s) on a slow row:
                           a pending-only code is caught within about 30 s. Codes present at the start of the
                           drive never trigger. An unreadable or cut-short code reply is never "codes went away"
                           and never a new code (scan_data.dtc_undecoded): it is re-read every 5 s, at most 6
                           times. A code that goes pending -> stored (light on) is one event: the later step is
                           added to the first capture's "followups", not a second capture.
  column rules     (off)   {"all": [{column, op, value}, ...], "for_s": N} on the logged columns.

Capture file: logs/<drive log stem>_capture_<HHMMSS>_<trigger>.json next to the drive log (so `cloud plan`
uploads it; the diag file helpers never match it). Written at the trigger with status "collecting", then
rewritten "complete" once after_s seconds after the trigger have been logged, or "cut_short" at stop with
whatever exists (note says how much). Rows come from the running CSV; nothing extra is read from the car.
"""
import csv
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_data import decode_dtcs, dtc_undecoded  # noqa: E402

SCHEMA = 1
TRIGGERS_FILE = Path(__file__).with_name("triggers.json")
TAG = "_capture_"
OPS = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}
CODE_CONDITIONS = {"new_or_mil_on"}
RETRY_EVERY_S, RETRIES = 5.0, 6
PENDING_EVERY_S = 30.0  # Mode 07 poll while a drive log runs (one request; slow rows only)


# ---------------------------------------------------------------------------------------------- triggers
def validate(triggers):
    """Check a trigger list; returns it with defaults filled. Raises ValueError on anything unknown."""
    out, names = [], set()
    for t in triggers:
        name = t.get("name", "")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name) or name in names:
            raise ValueError(f"trigger name {name!r}: lowercase_with_underscores, unique")
        names.add(name)
        for k in ("before_s", "after_s"):
            v = t.get(k)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= 600:
                raise ValueError(f"trigger {name}: {k} must be 0-600 seconds")
        c = t.get("condition") or {}
        if "codes" in c:
            if c["codes"] not in CODE_CONDITIONS or len(c) != 1:
                raise ValueError(f"trigger {name}: codes condition must be one of {sorted(CODE_CONDITIONS)}")
        else:
            clauses = c.get("all") or ([c] if "column" in c else [])
            if not clauses:
                raise ValueError(f"trigger {name}: condition needs 'codes' or 'all'")
            for cl in clauses:
                if cl.get("op") not in OPS or not isinstance(cl.get("column"), str) \
                        or not isinstance(cl.get("value"), (int, float)) or isinstance(cl.get("value"), bool):
                    raise ValueError(f"trigger {name}: clause {cl} needs column, op ({' '.join(OPS)}), number value")
            fs = c.get("for_s", 0)
            if not isinstance(fs, (int, float)) or fs < 0:
                raise ValueError(f"trigger {name}: for_s must be a number of seconds")
            c = {"all": clauses, "for_s": fs}
        out.append({**t, "condition": c, "enabled": bool(t.get("enabled")), "say": t.get("say") or "Saved."})
    return out


def load_triggers(path=TRIGGERS_FILE):
    return validate(json.loads(Path(path).read_text(encoding="utf-8"))["triggers"])


# ---------------------------------------------------------------------------------------------- codes
def _codes(lines):
    lines = [l for l in lines if l.strip()]
    per = decode_dtcs(lines)
    return None if not lines or dtc_undecoded(lines, per) else sorted({c for cs in per.values() for c in cs})


def read_pending(e):
    """Mode 07 only: [codes], or None when unreadable (never "no codes")."""
    return _codes(e.cmd("07", wait=5))


def read_codes(e):
    """Mode 07 then Mode 03, once each. {"pending": [codes] or None, "stored": [...] or None}; None = unreadable
    (dtc_undecoded, or no reply at all), never "no codes"."""
    return {kind: _codes(e.cmd(mode, wait=5)) for mode, kind in (("07", "pending"), ("03", "stored"))}


class CodeWatch:
    """The new_engine_code rule. Feed it every fresh PID 01 reading (pid01) and call poll_pending on slow rows;
    it decides when to read codes and returns an event dict (reasons, new_codes, before, after; "update": True
    when a retry adds codes to the event just saved; "followup": True when it's a later step of a code already
    captured this drive, e.g. pending -> stored with the light on)."""

    def __init__(self):
        self.state = None          # (mil, count) last processed
        self.codes = {"stored": None, "pending": None}   # last readable list per kind
        self.base_ok = {"stored": False, "pending": False}
        self.seen = set()          # every code read this drive (never shrinks: a short reply isn't "gone")
        self.retry_at, self.retries_left, self.open_event = None, 0, False
        self.captured = set()      # codes that were "new" in an event this drive
        self.next_pending = None   # t_s of the next Mode 07 poll

    def snapshot(self, mil, count, codes):
        return {"mil": mil, "count": count, "stored": codes.get("stored"), "pending": codes.get("pending")}

    def pid01(self, mil, count, t, read):
        """One fresh PID 01 reading at t_s = t. read() reads Modes 07 and 03 (only called on the first reading,
        a change, or a due retry). Returns an event or None."""
        first = self.state is None
        changed = not first and (mil, count) != self.state
        retry = self.retry_at is not None and t >= self.retry_at
        if not (first or changed or retry):
            return None
        before = None if first else self.snapshot(*self.state, self.codes)
        mil_on = changed and mil and not self.state[0]
        was_open = self.open_event
        codes = self._read(read, count)
        new, ready = self._absorb(codes)
        self.state = (mil, count)
        self.next_pending = t + PENDING_EVERY_S  # 07 was just read
        self._schedule(codes, t, fresh=first or changed)
        if first:
            return None
        unreadable = any(v is None for v in codes.values())
        ev = self._event(mil_on, new, ready, codes, before, self.snapshot(mil, count, codes), unreadable)
        if ev and was_open and not mil_on and not changed:
            ev["update"] = True   # a retry finished reading the codes of the event just saved
        if ev or not unreadable:
            self.open_event = bool(ev) and unreadable
        return ev

    def poll_pending(self, t, read):
        """Mode 07 alone, at most every PENDING_EVERY_S (after the first PID 01 reading). read() -> [codes] or
        None (unreadable: nothing is new, nothing is gone). Returns an event or None."""
        if self.state is None or (self.next_pending is not None and t < self.next_pending):
            return None
        self.next_pending = t + PENDING_EVERY_S
        before = self.snapshot(*self.state, self.codes)
        codes = {"pending": read()}
        new, ready = self._absorb(codes)
        after = self.snapshot(*self.state, {**self.codes, "pending": codes["pending"]})
        return self._event(False, new, ready, codes, before, after, codes["pending"] is None)

    def _absorb(self, codes):
        """Fold readable lists into what's known; returns (new codes, ready). Unreadable kinds change nothing."""
        ready = all(self.base_ok.values())
        new = []
        for k, v in codes.items():
            if v is None:
                continue
            if ready:
                new += [c for c in v if c not in self.seen and c not in new]
            self.codes[k] = v
            self.seen |= set(v)
            self.base_ok[k] = True  # a kind unreadable before: its first readable list becomes its baseline
        return new, ready

    def _event(self, mil_on, new, ready, codes, before, after, unreadable):
        reasons = ["check engine light came on"] if mil_on else []
        for c in new:
            kinds = [k for k in ("pending", "stored") if c in (codes.get(k) or [])]
            reasons.append(f"new {' and '.join(kinds)} code {c}")
        if not reasons:
            return None
        ev = {"reasons": reasons, "new_codes": new, "before": before, "after": after}
        if not ready:
            ev["note"] = "the start-of-drive code list was unreadable, so new codes can't be told from old ones"
        stored = codes.get("stored")
        if mil_on and not new and not unreadable and self.captured and stored and set(stored) <= self.captured:
            ev["followup"] = True  # the light came on for a code already captured this drive (pending -> stored)
        self.captured |= set(new)
        return ev

    def _read(self, read, count):
        codes = read()
        st = codes.get("stored")
        if st is not None and count is not None and len(st) < count:  # PID 01 says more are stored: partial
            codes["stored"] = None
        return codes

    def _schedule(self, codes, t, fresh):
        if all(v is not None for v in codes.values()):
            self.retry_at, self.retries_left = None, 0
            return
        if fresh:
            self.retries_left = RETRIES
        if self.retries_left > 0:
            self.retries_left -= 1
            self.retry_at = t + RETRY_EVERY_S
        else:
            self.retry_at = None


# ---------------------------------------------------------------------------------------------- files
def is_capture(p):
    n = Path(p).name
    return TAG in n and n.endswith(".json") and not n.startswith(".")


def captures_for(log):
    """Capture files of one drive log, oldest first."""
    log = Path(log)
    return sorted(log.parent.glob(f"{log.stem}{TAG}*.json"))


def _rows(log, lo, hi):
    """(columns, rows as lists of strings) of the CSV with lo <= t_s <= hi. Skips a half-written last line."""
    try:
        with open(log, encoding="utf-8", newline="") as f:
            text = f.read()
    except OSError:
        return [], []
    if not text.endswith("\n"):
        text = text[:text.rfind("\n") + 1]
    rd = csv.reader(text.splitlines())
    cols = next(rd, [])
    if "t_s" not in cols:
        return cols, []
    i, out = cols.index("t_s"), []
    for r in rd:
        try:
            t = float(r[i])
        except (ValueError, IndexError):
            continue
        if lo <= t <= hi:
            out.append(r)
    return cols, out


def _write(path, rec):
    tmp = path.with_name("." + path.name + ".tmp")  # dot-file: cloud plan skips it
    tmp.write_text(json.dumps(rec, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def fill(path, log=None, last_t=None, final=False):
    """Refresh a capture's rows from its CSV. final: mark it complete, or cut_short if the after-window wasn't
    all logged (last_t: newest t_s the logger wrote, else the CSV's last row in the window). Returns the record."""
    path = Path(path)
    rec = json.loads(path.read_text(encoding="utf-8"))
    log = Path(log) if log else path.with_name(rec["log"])
    w = rec["window"]
    cols, rows = _rows(log, w["from_t_s"], w["to_t_s"])
    rec["columns"], rec["rows"] = cols, rows
    ts = [rec["t_s"]] + ([float(rows[-1][cols.index("t_s")])] if rows else []) + ([last_t] if last_t is not None else [])
    rec["after_logged_s"] = round(min(w["to_t_s"], max(ts)) - rec["t_s"], 1)
    if final:
        want = w["to_t_s"] - rec["t_s"]
        if rec["after_logged_s"] >= want - 0.05:
            rec["status"], rec["note"] = "complete", ""
        else:
            rec["status"] = "cut_short"
            rec["note"] = (f"Logging stopped {rec['after_logged_s']:.0f} s after the trigger: the after-window "
                           f"({want:.0f} s) was cut short.")
    _write(path, rec)
    return rec


def finish_open(log):
    """Close any capture of this log still 'collecting' (logger stopped or killed): cut short with what exists.
    Returns all capture records of the log."""
    out = []
    for p in captures_for(log):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            if rec.get("status") == "collecting":
                rec = fill(p, log, final=True)
            out.append((p, rec))
        except (OSError, ValueError, KeyError):
            continue
    return out


def describe(rec):
    """One line: 12:01:30 new pending code P0301 (complete)."""
    st = rec.get("status", "?")
    st = "cut short" if st == "cut_short" else st
    later = "".join(f"; then {f.get('time', '?')} {f.get('reason', '')}" for f in rec.get("followups") or [])
    return f"{rec.get('time', '?')} {'; '.join(rec.get('reasons') or [rec.get('trigger', '?')])}{later} ({st})"


class Recorder:
    """Starts, fills and finishes capture files for one drive log. code_event() for the codes rule; row() after
    every CSV row is written (column rules and completing captures); close() at stop."""

    def __init__(self, log, triggers=None):
        self.log = Path(log)
        self.triggers = [t for t in (load_triggers() if triggers is None else triggers) if t["enabled"]]
        self.open = []    # {"path", "name", "to"}: captures still collecting their after-window
        self.held = {}    # column rule name -> since t_s, or "fired"
        self.last_t = None

    def code_rules(self):
        return [t for t in self.triggers if "codes" in t["condition"]]

    def code_event(self, ev, row):
        for trig in self.code_rules():
            if ev.get("update"):
                mine = [o["path"] for o in self.open if o["name"] == trig["name"]]
                if mine:
                    self._amend(mine[-1], ev)
                    continue
            if ev.get("followup"):
                mine = [p for p in captures_for(self.log) if _trigger_of(p) == trig["name"]]
                if mine:
                    self._followup(mine[-1], ev, row)
                    continue
            self.start(trig, row, reasons=ev["reasons"], extra={
                "new_codes": ev["new_codes"], "codes_before": ev["before"], "codes_after": ev["after"],
                **({"codes_note": ev["note"]} if ev.get("note") else {})})

    def _amend(self, path, ev):
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["reasons"] += [r for r in ev["reasons"] if r not in rec["reasons"]]
        rec["new_codes"] += [c for c in ev["new_codes"] if c not in rec["new_codes"]]
        rec["codes_after"] = ev["after"]
        rec["reason"] = "; ".join(rec["reasons"])
        _write(path, rec)

    def _followup(self, path, ev, row):
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec.setdefault("followups", []).append({"time": str(row.get("wall") or ""), "t_s": _num(row.get("t_s")),
                                                "reason": "; ".join(ev["reasons"]), "codes_after": ev["after"]})
        _write(path, rec)

    def row(self, row):
        t = _num(row.get("t_s"))
        if t is None:
            return
        self.last_t = t
        for trig in self.triggers:
            c = trig["condition"]
            if "all" not in c:
                continue
            ok = all(_test(row.get(cl["column"]), cl) for cl in c["all"])
            h = self.held.get(trig["name"])
            if not ok:
                self.held.pop(trig["name"], None)
            elif h is None:
                self.held[trig["name"]] = t
                h = t
            if ok and h != "fired" and t - h >= c["for_s"]:
                self.held[trig["name"]] = "fired"
                what = " and ".join(f"{cl['column']} {cl['op']} {cl['value']}" for cl in c["all"])
                self.start(trig, row, reasons=[f"{what} for {c['for_s']:g} s"])
        for o in list(self.open):
            if t >= o["to"]:
                fill(o["path"], self.log, t, final=True)
                self.open.remove(o)

    def start(self, trig, row, reasons, extra=None):
        t = _num(row.get("t_s")) or 0.0
        wall = str(row.get("wall") or "")
        hms = re.sub(r"\D", "", wall)[:6] or f"{int(t):06d}"
        path = self.log.with_name(f"{self.log.stem}{TAG}{hms}_{trig['name']}.json")
        n = 2
        while path.exists():
            path = self.log.with_name(f"{self.log.stem}{TAG}{hms}_{trig['name']}_{n}.json")
            n += 1
        rec = {"schema": SCHEMA, "trigger": trig["name"], "reason": "; ".join(reasons), "reasons": reasons,
               "say": trig["say"], "log": self.log.name, "date": dt.date.today().isoformat(), "time": wall,
               "t_s": t, "window": {"before_s": trig["before_s"], "after_s": trig["after_s"],
                                    "from_t_s": round(t - trig["before_s"], 2), "to_t_s": round(t + trig["after_s"], 2)},
               "status": "collecting", "after_logged_s": 0.0, "note": "", **(extra or {}),
               "columns": [], "rows": []}
        _write(path, rec)
        fill(path, self.log, t, final=trig["after_s"] == 0)
        if trig["after_s"]:
            self.open.append({"path": path, "name": trig["name"], "to": rec["window"]["to_t_s"]})
        return path

    def close(self):
        for o in self.open:
            try:
                fill(o["path"], self.log, self.last_t, final=True)
            except (OSError, ValueError, KeyError):
                pass
        self.open = []


def _trigger_of(p):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8")).get("trigger")
    except (OSError, ValueError):
        return None


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _test(v, cl):
    v = _num(v)
    return v is not None and OPS[cl["op"]](v, cl["value"])


# ---------------------------------------------------------------------------------------------- drive_watch
class CaptureWatch:
    """New capture files of one drive log since this watch started (from_end) or since the beginning."""

    def __init__(self, log, from_end=True):
        self.log = Path(log)
        self.seen = {p.name for p in captures_for(self.log)} if from_end else set()

    def new(self):
        out = []
        for p in captures_for(self.log):
            if p.name in self.seen:
                continue
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # being written: next poll
            self.seen.add(p.name)
            rec["file"] = p.name
            out.append(rec)
        return out

