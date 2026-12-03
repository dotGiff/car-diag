#!/usr/bin/env python3
"""Condition-triggered captures during a logged drive: when something specific happens on the car, mark the
moment and save a small evidence file around it, so it can be found later without scrolling the whole CSV.

Used by obd_log (drive logs only: test names containing "drive"), drive_watch (spoken alert) and drive stop
(summary). Rules live in tools/triggers.json (data only; format in its "_about" and in the README):

  new_engine_code  (live)  a pending or stored code that wasn't there at the start, the check engine light
                           turning on, or the stored-code count rising. The logger reads Mode 01 PID 01 (MIL bit +
                           code count) in its slow group; when either changes it reads Mode 07 and Mode 03 once,
                           and it reads Mode 07 alone every PENDING_EVERY_S (30 s) on a slow row, since PID 01
                           counts stored codes only. Pending and stored are each judged against their own
                           start-of-drive list; codes present at the start never trigger. An unreadable or cut-short
                           reply (scan_data.dtc_undecoded), and NO DATA on CAN, is never "codes went away" and never
                           a new code: it's re-read every 5 s (6 times), then on every 30 s poll. On other buses a
                           NO DATA-only reply counts as "none" only for a baseline seen twice, never over a known
                           list. A code that goes pending -> stored (light on) is one event: the later step goes in
                           the first capture's "followups".
  column rules     (off)   {"all": [{column, op, value}, ...], "for_s": N} on the logged columns.

Capture file: logs/<drive log stem>_capture_<HHMMSS>_<trigger>.json next to the drive log (so `cloud plan`
uploads it; the diag file helpers never match it). Written at the trigger with status "collecting", then
rewritten "complete" once after_s seconds after the trigger have been logged, or "cut_short" at stop with
whatever exists (note says how much; also when the before-window is short, before_logged_s). Rows come from the running CSV; nothing extra is read from the car.
"""
import csv
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_data import _data_line, decode_dtcs, dtc_undecoded  # noqa: E402

SCHEMA = 1
TRIGGERS_FILE = Path(__file__).with_name("triggers.json")
TAG = "_capture_"
OPS = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}
CODE_CONDITIONS = {"new_or_mil_on"}
RETRY_EVERY_S, RETRIES = 5.0, 6
AMEND_S = 60.0  # a capture saved with unreadable codes takes codes/reasons read this long after it (its after-window)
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


def load_triggers(path=None):
    return validate(json.loads(Path(path or TRIGGERS_FILE).read_text(encoding="utf-8"))["triggers"])


# ---------------------------------------------------------------------------------------------- codes
NODATA = "nodata"  # non-CAN reply that was only NO DATA: maybe "no codes", maybe nobody answered
KINDS = ("pending", "stored")
MODE = {"pending": "07", "stored": "03"}


def _decode(lines, can=True):
    """(codes, codes counted per ECU) for one Mode 03/07 reply. codes is a sorted list, None when unreadable
    (dtc_undecoded, no reply, or NO DATA on CAN, where every ECU answers 43/47 00 when it has none), or NODATA
    (non-CAN NO DATA only: accepted as "none" only on a second matching read, never over a known list)."""
    lines = [l for l in lines if l.strip()]
    per = decode_dtcs(lines)
    if not lines or dtc_undecoded(lines, per):
        return None, 0
    if not any(_data_line(l) for l in lines):
        return (None if can else NODATA), 0
    return sorted({c for cs in per.values() for c in cs}), sum(len(cs) for cs in per.values())


def _codes(lines, can=True):
    return _decode(lines, can)[0]


def read_kinds(e, kinds=KINDS, can=True):
    """Read the given kinds (Mode 07 for pending, 03 for stored), once each. {"pending": ..., "stored": ...,
    "stored_n": codes counted per ECU (one code from two ECUs counts 2, like PID 01's count)}."""
    out = {}
    for k in KINDS:
        if k in kinds:
            out[k], n = _decode(e.cmd(MODE[k], wait=5), can)
            if k == "stored":
                out["stored_n"] = n
    return out


def read_codes(e, can=True):
    """Mode 07 then Mode 03."""
    return read_kinds(e, KINDS, can)


class CodeWatch:
    """The new_engine_code rule. Feed it every fresh PID 01 reading (pid01) and call poll() on slow rows. It
    decides when to read codes (read(kinds) -> read_kinds-style dict) and returns an event dict or None.

    Each kind (pending, stored) is judged against its own start-of-drive baseline; a kind whose baseline isn't
    readable yet never makes a code "new" (its first clean read becomes the baseline), and is re-read on the
    5 s retries and then on every slow poll. A stored-count rise is evidence on its own. A code read before
    never becomes "new" again and an unreadable/NO DATA reply never makes one "gone".
    One physical code event gives one capture. Event keys: action, reasons, new_codes, before, after, where
    action is
      "new"       a new capture
      "update"    belongs to the capture saved with unreadable codes, while its window (AMEND_S) is open:
                  codes read since, a light/count change, or new codes inside that window
      "followup"  a later step (light on / count rise) of codes captured earlier this drive: added to that
                  capture, decided only on readable stored codes
      "hold"      light/count changed with codes unreadable after something was captured: wait for a re-read
                  before deciding new vs followup (the resolved event has from_hold; never read -> its own
                  "new" capture marked unresolved)."""

    def __init__(self):
        self.state = None                          # (mil, count) last processed
        self.known = {k: None for k in KINDS}      # last accepted list per kind
        self.base = {k: None for k in KINDS}       # start-of-drive set per kind, None until readable
        self.nodata = {k: False for k in KINDS}    # last read of the kind was a (non-CAN) NO DATA
        self.seen, self.captured = set(), set()    # every code read this drive; codes that were "new"
        self.retry_at, self.retries_left = None, 0
        self.wait = None   # {"until", "unexplained"}: the capture just saved had unreadable codes: it takes what's
                           # read until "until" (its window), and after that only stored codes explaining its
                           # count rise ("unexplained" codes still to account for)
        self.hold = None   # {"reasons", "before", "until"}: light/count change waiting for readable codes
        self.next_poll = None
        self.notice, self._noticed = None, False

    def snapshot(self, mil, count, codes):
        return {"mil": mil, "count": count, "stored": codes.get("stored"), "pending": codes.get("pending")}

    def pid01(self, mil, count, t, read):
        """One fresh PID 01 reading at t_s = t. Codes are read on the first reading, a change, or a due retry."""
        first = self.state is None
        changed = not first and (mil, count) != self.state
        retry = self.retry_at is not None and t >= self.retry_at
        if not (first or changed or retry):
            return self._expire(t)
        prev = self.state
        before = None if first else self.snapshot(*prev, self.known)
        self.state = (mil, count)
        self.next_poll = t + PENDING_EVERY_S  # 07 is read now
        acc, new = self._absorb(self._read(read, KINDS, count))
        self._schedule(acc, t, fresh=first or changed)
        if first:
            return None
        mil_on = changed and mil and not prev[0]
        count_up = changed and isinstance(count, int) and isinstance(prev[1], int) and count > prev[1]
        return self._event(t, acc, new, mil_on, count_up and f"stored code count rose {prev[1]} → {count}",
                           before, self.snapshot(mil, count, acc), count - prev[1] if count_up else 0)

    def poll(self, t, read):
        """Slow-row poll, at most every PENDING_EVERY_S: Mode 07, plus Mode 03 while stored is unreadable or
        an event waits for its codes."""
        if self.state is None or (self.next_poll is not None and t < self.next_poll):
            return self._expire(t) if self.state is not None else None
        self.next_poll = t + PENDING_EVERY_S
        kinds = ["pending"]
        if self.base["stored"] is None or self.wait or self.hold or self.retry_at is not None:
            kinds.append("stored")
        before = self.snapshot(*self.state, self.known)
        acc, new = self._absorb(self._read(read, kinds, self.state[1]))
        if all(acc.get(k) is not None for k in kinds):
            self.retry_at = None
        return self._event(t, acc, new, False, None, before, self.snapshot(*self.state, {**self.known, **acc}))


    def _read(self, read, kinds, count):
        codes = read(kinds)
        codes = {k: codes.get(k) for k in kinds} | {"stored_n": codes.get("stored_n")}
        st = codes.get("stored")
        if isinstance(st, list) and isinstance(count, int):
            n = codes["stored_n"] if codes["stored_n"] is not None else len(st)
            if n < count:  # PID 01 counts more stored codes than arrived: partial
                codes["stored"] = None
        codes.pop("stored_n")
        return codes

    def _accept(self, k, v):
        """The list to take from this read, or None (unreadable / not trusted)."""
        if v is None:
            return None
        if v == NODATA:
            twice, self.nodata[k] = self.nodata[k], True
            if self.known[k]:
                return None            # never let NO DATA replace a non-empty list ("gone")
            if self.base[k] is None and not twice:
                return None            # a baseline from NO DATA needs two matching reads
            return []
        self.nodata[k] = False
        return v

    def _absorb(self, codes):
        """Fold accepted lists into what's known. Returns ({kind: accepted list or None}, new codes)."""
        acc, new = {}, []
        for k, v in codes.items():
            a = acc[k] = self._accept(k, v)
            if a is None:
                continue
            if self.base[k] is None:
                self.base[k] = set(a)  # first clean read of a kind is its baseline: nothing in it is new
            else:
                new += [c for c in a if c not in self.seen and c not in self.base[k] and c not in new]
            self.known[k] = a
            self.seen |= set(a)
        return acc, new

    def _expire(self, t):
        """Time-outs on a call that reads nothing: the wait window closing, or a hold that was never read."""
        if self.wait and t > self.wait["until"] and not self.wait["unexplained"]:
            self.wait = None
        if self.hold and t >= self.hold["until"]:
            return self._unresolved()
        return None

    def _unresolved(self):
        h, self.hold = self.hold, None
        self.wait = {"until": h["t"] + AMEND_S, "unexplained": h.get("rise", 0)}
        return {"action": "new", "from_hold": True, "reasons": h["reasons"], "new_codes": [],
                "before": h["before"], "after": h["after"],
                "note": "codes unreadable at the time: can't tell whether this is a code captured earlier this drive"}

    def _event(self, t, acc, new, mil_on, count_reason, before, after, rise=0):
        unreadable = any(v is None for v in acc.values())
        stored = set(acc.get("stored") or [])
        reasons = ["check engine light came on"] if mil_on else []
        for c in new:
            kinds = [k for k in KINDS if c in (acc.get(k) or [])]
            reasons.append(f"new {' and '.join(kinds)} code {c}")
        if count_reason and not any(c in stored for c in new):
            reasons.append(count_reason)
        else:
            rise = 0  # the new stored code explains the rise
        w = self.wait
        if w and t > w["until"] and not w["unexplained"]:
            self.wait = w = None
        # past its window, a waiting capture takes only stored codes that explain its count rise
        explains = bool(w) and w["unexplained"] > 0 and bool(new) and set(new) <= stored \
            and len(new) <= w["unexplained"]
        ev = None
        if w and (t <= w["until"] or explains):   # the capture saved with unreadable codes: it's this one
            if reasons or not unreadable:
                ev = {"action": "update", "reasons": reasons, "new_codes": new, "before": before, "after": after}
            w["unexplained"] = max(0, w["unexplained"] - len([c for c in new if c in stored]))
            if not unreadable:
                self.wait = None
        elif self.hold:
            h = self.hold
            h["reasons"] += [r for r in reasons if r not in h["reasons"]]
            h["rise"] = h.get("rise", 0) + rise
            if new or not unreadable:  # readable now (or a new code shows anyway): decide
                self.hold = None
                if any(c in stored for c in new):  # the new stored code explains the count rise
                    h["reasons"] = [r for r in h["reasons"] if not r.startswith("stored code count rose")]
                ev = {"action": self._kind(acc, new), "from_hold": True, "reasons": h["reasons"],
                      "new_codes": new, "before": h["before"], "after": after}
                if ev["action"] == "new" and unreadable:
                    self.wait = {"until": h["t"] + AMEND_S, "unexplained": h["rise"] if not new else 0}
            else:
                h["after"] = after
                if t >= h["until"]:
                    ev = self._unresolved()
        else:
            if w and not unreadable:   # past the window, clean read, nothing to explain any more
                self.wait = None
            if reasons:
                if unreadable and not new and self.captured:  # new vs later step? re-read first
                    self.hold = {"reasons": reasons, "before": before, "after": after, "t": t, "rise": rise,
                                 "until": t + RETRIES * RETRY_EVERY_S}
                    return {"action": "hold"}
                ev = {"action": self._kind(acc, new), "reasons": reasons, "new_codes": new, "before": before,
                      "after": after}
                if ev["action"] == "new" and unreadable:
                    self.wait = {"until": t + AMEND_S, "unexplained": rise}
        if ev:
            self.captured |= set(new)
        return ev

    def _kind(self, acc, new):
        """'followup' when there's no new code and the readable stored codes beyond the start list were all
        captured earlier this drive (pending -> stored); else 'new'."""
        st, base = acc.get("stored"), self.base["stored"]
        if new or not self.captured or st is None or base is None:
            return "new"
        grown = set(st) - base
        return "followup" if grown and grown <= self.captured else "new"

    def _schedule(self, acc, t, fresh):
        if all(v is not None for v in acc.values()):
            self.retry_at, self.retries_left = None, 0
            return
        if fresh:
            self.retries_left = RETRIES
        if self.retries_left > 0:
            self.retries_left -= 1
            self.retry_at = t + RETRY_EVERY_S
        else:
            self.retry_at = None  # the slow poll keeps re-reading the unreadable kind
            if not self._noticed and any(b is None for b in self.base.values()):
                self._noticed = True
                kinds = " and ".join(k for k in KINDS if self.base[k] is None)
                self.notice = (f"captures limited: start codes unreadable ({kinds}); "
                               f"re-reading every {PENDING_EVERY_S:.0f} s")


# ---------------------------------------------------------------------------------------------- files
def is_capture(p):
    n = Path(p).name
    return TAG in n and n.endswith(".json") and not n.startswith(".")


def captures_for(log):
    """Capture files of one drive log in the order they started (the record's "at" timestamp, then t_s; file
    time when a record can't be read). Not by name: HHMMSS in the name sorts wrong across midnight."""
    log = Path(log)

    def key(p):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            return (rec.get("at") or "", float(rec.get("t_s") or 0))
        except (OSError, ValueError):
            return (dt.datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds"), 0.0)
    return sorted(log.parent.glob(f"{log.stem}{TAG}*.json"), key=key)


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
    tcol = cols.index("t_s") if rows else None
    ts = [rec["t_s"]] + ([float(rows[-1][tcol])] if rows else []) + ([last_t] if last_t is not None else [])
    rec["after_logged_s"] = round(min(w["to_t_s"], max(ts)) - rec["t_s"], 1)
    first = float(rows[0][tcol]) if rows else rec["t_s"]
    rec["before_logged_s"] = round(max(0.0, rec["t_s"] - max(first, w["from_t_s"])), 1)
    notes = []
    if rec["before_logged_s"] < w["before_s"] - 2:  # rows come every ~0.5 s: allow a little slack
        notes.append(f"Logging started {rec['before_logged_s']:.0f} s before the trigger: the before-window "
                     f"({w['before_s']:.0f} s) is short.")
    if final:
        want = w["to_t_s"] - rec["t_s"]
        if rec["after_logged_s"] >= want - 0.05:
            rec["status"] = "complete"
        else:
            rec["status"] = "cut_short"
            notes.append(f"Logging stopped {rec['after_logged_s']:.0f} s after the trigger: the after-window "
                         f"({want:.0f} s) was cut short.")
    rec["note"] = " ".join(notes)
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
        self.held_row = None  # row of a code event on hold (codes unreadable), until it's decided
        self.last_t = None

    def code_rules(self):
        return [t for t in self.triggers if "codes" in t["condition"]]

    def code_event(self, ev, row):
        action = ev.get("action", "new")
        if action == "hold":   # remember the moment: the capture (or followup) is anchored here once decided
            self.held_row = self.held_row or {"t_s": row.get("t_s"), "wall": row.get("wall")}
            return
        if ev.get("from_hold") and self.held_row:
            row = self.held_row
        self.held_row = None
        for trig in self.code_rules():
            mine = [p for p in captures_for(self.log) if _trigger_of(p) == trig["name"]]
            if mine and action == "update":
                self._amend(mine[-1], ev)
            elif mine and action == "followup":
                self._followup(mine[-1], ev, row)
            elif ev["reasons"]:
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
               "at": dt.datetime.now().isoformat(timespec="milliseconds"),
               "t_s": t, "window": {"before_s": trig["before_s"], "after_s": trig["after_s"],
                                    "from_t_s": round(t - trig["before_s"], 2), "to_t_s": round(t + trig["after_s"], 2)},
               "status": "collecting", "after_logged_s": 0.0, "before_logged_s": 0.0, "note": "", **(extra or {}),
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

