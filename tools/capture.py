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
                           a new code. On other buses a NO DATA-only reply counts as "none" only for a baseline seen
                           twice, never over a known list. One new code = one capture; its later steps (pending ->
                           stored, light on, back after a clear) are "followups" on its own file. Events read with
                           codes unreadable are settled by a ledger (CodeWatch): re-read every 5 s while unresolved.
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
RETRY_EVERY_S, RETRIES = 5.0, 6  # re-read unreadable codes every 5 s (6 times at the start or a change)
PENDING_EVERY_S = 30.0  # Mode 07 poll while a drive log runs (one request; slow rows only)
REREAD_S = 300.0  # an unresolved item keeps the 5 s re-reads this long (then the 30 s poll); a held event gets its file
CLAIM_S = 600.0   # an unresolved capture takes new stored codes (up to its count rise) while younger than this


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
    """The new_engine_code rule. Feed it every fresh PID 01 reading (pid01) and call poll() on slow rows; both
    return a list of events (often empty). It decides when to read codes (read(kinds) -> read_kinds-style dict).

    Each kind (pending, stored) is judged against its own start-of-drive baseline; a kind whose baseline isn't
    readable yet never makes a code "new" (its first clean read becomes the baseline). Codes there at the start
    never trigger, even when they come back or light the lamp. An unreadable/NO DATA reply never makes a code
    "gone" or "new".

    A ledger of items, one per capture (or per event still waiting for its codes):
      - every code captured as new is mapped to its item (owner); a mapped code is never new again, and its
        later steps (pending -> stored, the light it turns on, coming back after a clear) are followups on
        that code's own item;
      - each light-on / stored-count rise is its own item. Read with codes unreadable, it's "unresolved" with
        need = codes it still has to explain (the count rise). The next complete stored read settles every
        unresolved item, oldest first: new stored codes go to the oldest item that still needs them (up to its
        need, if it's under CLAIM_S old), the rest are explained by codes already known (followups), or the
        item keeps an honest note;
      - an unresolved event that a known code could explain (one captured earlier still pending, or a start
        code) is held without a file: settled by the read, or given a file with a "can't tell" note after
        REREAD_S;
      - a count drop below an item's level closes its claim; while anything is unresolved and under REREAD_S
        old, codes are re-read every RETRY_EVERY_S, else on the 30 s poll.
    Events: {"action": "new"|"update"|"followup"|"hold"|"drop", "item": id, ...}. "new" is a new capture file
    (the only one that alerts); "update" fills an item's file; "followup" adds a later step to the file of item
    `item` ("anchor": the held event's id, whose moment it is); "hold"/"drop" start/end a held moment."""

    def __init__(self):
        self.state = None                          # (mil, count) last processed
        self.known = {k: None for k in KINDS}      # last accepted list per kind
        self.base = {k: None for k in KINDS}       # start-of-drive set per kind, None until readable
        self.nodata = {k: False for k in KINDS}    # last read of the kind was a (non-CAN) NO DATA
        self.seen = set()                          # every code read this drive (start codes and captured ones)
        self.known_n = None                        # stored codes counted per ECU in the last accepted read
        self.owner = {}                            # code -> id of the item that captured it as new
        self.items = {}                            # id -> item (see _item)
        self._ids = 0
        self.retry_at, self.retries_left = None, 0
        self.next_poll = self.next_reread = None
        self.notice, self._noticed = None, False

    def snapshot(self, mil, count, codes):
        return {"mil": mil, "count": count, "stored": codes.get("stored"), "pending": codes.get("pending")}

    # ------------------------------------------------------------------ reading
    def pid01(self, mil, count, t, read):
        """One fresh PID 01 reading at t_s = t. Codes are read on the first reading, a change, a due baseline
        retry, or every RETRY_EVERY_S while an item is unresolved (under REREAD_S old)."""
        evs = self._tick(t)
        first = self.state is None
        changed = not first and (mil, count) != self.state
        due = (self.retry_at is not None and t >= self.retry_at) or \
            (self._fast(t) and (self.next_reread is None or t >= self.next_reread))
        if not (first or changed or due):
            return evs
        prev = self.state
        before = None if first else self.snapshot(*prev, self.known)
        prev_stored = self.known["stored"]
        self.state = (mil, count)
        self.next_poll = t + PENDING_EVERY_S  # 07 is read now
        acc, new = self._absorb(self._read(read, KINDS, count))
        self._schedule(acc, t, fresh=first or changed)
        if not first:
            ints = isinstance(count, int) and isinstance(prev[1], int)
            mil_on = changed and mil and not prev[0]
            rise = count - prev[1] if changed and ints and count > prev[1] else 0
            drop = changed and ints and count < prev[1]
            evs += self._step(t, acc, new, prev_stored, mil_on, rise, prev[1], drop, before,
                              self.snapshot(mil, count, acc))
        self.next_reread = t + RETRY_EVERY_S if self._fast(t) else None
        return evs

    def poll(self, t, read):
        """Slow-row poll, at most every PENDING_EVERY_S: Mode 07, plus Mode 03 while stored is unreadable or an
        item is unresolved."""
        evs = self._tick(t)
        if self.state is None or (self.next_poll is not None and t < self.next_poll):
            return evs
        self.next_poll = t + PENDING_EVERY_S
        kinds = ["pending"]
        if self.base["stored"] is None or self._open() or self.retry_at is not None or self._behind():
            kinds.append("stored")
        before = self.snapshot(*self.state, self.known)
        prev_stored = self.known["stored"]
        acc, new = self._absorb(self._read(read, kinds, self.state[1]))
        if all(acc.get(k) is not None for k in kinds):
            self.retry_at = None
        return evs + self._step(t, acc, new, prev_stored, False, 0, self.state[1], False, before,
                                self.snapshot(*self.state, {**self.known, **acc}))

    def finish(self, t=None):
        """Drive over: a held event never settled gets its file with the honest note."""
        evs = []
        for it in self._open():
            if not it["file"]:
                it["note"] = self._cant_tell(it, t)
                evs += self._file(it, {}, [], it["after"])
            it["open"] = False
        return evs

    def _read(self, read, kinds, count):
        codes = read(kinds)
        codes = {k: codes.get(k) for k in kinds} | {"stored_n": codes.get("stored_n")}
        st = codes.get("stored")
        if isinstance(st, list):
            n = codes["stored_n"] if codes["stored_n"] is not None else len(st)
            if isinstance(count, int) and n < count:  # PID 01 counts more stored codes than arrived: partial
                codes["stored"] = None
            else:
                self.known_n = n
        codes.pop("stored_n")
        return codes

    def _behind(self):
        """PID 01 counts more stored codes than the last complete stored read showed (it was cut short or
        unreadable since): keep reading Mode 03 on the poll."""
        n = self.state[1] if self.state else None
        return isinstance(n, int) and (self.known_n is None or self.known_n < n)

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
        return acc, sorted(new)

    def _schedule(self, acc, t, fresh):
        """Baseline retries: an unreadable read at the start or at a change is re-read every 5 s (6 times)."""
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

    # ------------------------------------------------------------------ ledger
    def _item(self, t, reasons, need, level, before, after):
        self._ids += 1
        it = {"id": self._ids, "t": t, "reasons": list(reasons), "codes": [], "need": need, "level": level,
              "file": False, "open": False, "held": False, "before": before, "after": after, "note": None, "cands": []}
        self.items[it["id"]] = it
        return it

    def _open(self):
        return sorted((i for i in self.items.values() if i["open"]), key=lambda i: (i["t"], i["id"]))

    def _fast(self, t):
        return any(t - i["t"] < REREAD_S for i in self._open())

    def _tick(self, t):
        """Time-outs: a held event gets its file after REREAD_S; a claim closes after CLAIM_S."""
        evs = []
        for it in self._open():
            if not it["file"] and t - it["t"] >= REREAD_S:
                it["note"] = self._cant_tell(it, t)
                evs += self._file(it, {}, [], it["after"])
            if t - it["t"] >= CLAIM_S:
                it["open"] = False   # keeps its note; later new codes get their own capture
        return evs

    def _candidates(self):
        """Codes that could explain a light/count change without being new: captured earlier this drive or there
        at the start, and not known to be stored already."""
        st = set(self.known["stored"] or [])
        pool = set(self.owner) | (self.base["pending"] or set()) | (self.base["stored"] or set())
        return sorted(c for c in pool if c not in st)

    def _cant_tell(self, it, t):
        what = ", ".join(f"{c} ({'captured earlier this drive' if c in self.owner else 'there at the start'})"
                         for c in it["cands"])
        long = f" for {t - it['t']:.0f} s" if t is not None else ""
        return (f"codes unreadable{long}: can't tell whether this is a new code or {what}" if what
                else NOTE_UNREAD)

    @staticmethod
    def _code_reasons(codes, acc):
        out = []
        for c in codes:
            kinds = [k for k in KINDS if c in (acc.get(k) or [])]
            out.append(f"new {' and '.join(kinds) or 'stored'} code {c}")
        return out

    def _file(self, it, acc, codes, after, drop_count=False):
        """A new capture file for item it, with these new codes."""
        it["file"] = True
        for c in codes:
            self.owner[c] = it["id"]
            it["codes"].append(c)
        reasons = [r for r in it["reasons"] if not (drop_count and r.startswith("stored code count rose"))]
        ev = {"action": "new", "item": it["id"], "reasons": reasons + self._code_reasons(codes, acc),
              "new_codes": list(codes), "before": it["before"], "after": after}
        if it["note"]:
            ev["note"] = it["note"]
        return [ev]

    def _close(self, it, why):
        it["open"] = False
        it["note"] = f"{it['note'] or NOTE_UNREAD}. {why}"
        if it["file"]:
            return [{"action": "update", "item": it["id"], "reasons": [], "new_codes": [], "note": it["note"]}]
        return self._file(it, {}, [], it["after"])

    def _step(self, t, acc, new, prev_stored, mil_on, rise, prev_count, drop, before, after):
        evs = []
        count = self.state[1]
        if drop:  # codes were cleared: an item counting on a higher level can't claim any more
            for it in self._open():
                if isinstance(it["level"], int) and count < it["level"]:
                    evs += self._close(it, "The stored code count dropped back before the codes were read.")
        reasons = (["check engine light came on"] if mil_on else []) + \
                  ([f"stored code count rose {prev_count} → {count}"] if rise else [])
        if "stored" not in acc and not reasons and self.known["stored"] is not None and not self._behind():
            if new:   # pending-only poll; the stored list read last is still current
                return evs + self._file(self._item(t, [], 0, count, before, after), acc, new, after)
            return evs
        if acc.get("stored") is None:
            return evs + self._unread(t, acc, new, reasons, rise, count, before, after)
        return evs + self._settle(t, acc, new, prev_stored, reasons, rise, count, before, after)

    def _unread(self, t, acc, new, reasons, rise, count, before, after):
        """Stored codes unreadable (or not read): new pending codes get their capture now; a light/count change
        is an unresolved item (held when a known code could explain it)."""
        if not new and not reasons:
            return []
        it = self._item(t, reasons, rise, count, before, after)
        it["open"] = True   # settled by the next complete stored read
        if new:
            it["note"] = NOTE_UNREAD_STORED if reasons else NOTE_STORED_LATER
            return self._file(it, acc, new, after)
        it["cands"] = self._candidates()
        if it["cands"]:
            it["held"] = True
            return [{"action": "hold", "item": it["id"]}]
        it["note"] = NOTE_UNREAD
        return self._file(it, acc, [], after)

    def _settle(self, t, acc, new, prev_stored, reasons, rise, count, before, after):
        """A complete stored read: settle every unresolved item (oldest first), then this read's own change."""
        st = set(acc["stored"])
        pool = [c for c in new if c in st]
        grown = None if prev_stored is None else sorted(st - set(prev_stored) - set(new))
        evs, updates, follows, drops = [], {}, {}, []
        for it in self._open():
            it["open"] = False
            take, pool = pool[:it["need"]], pool[it["need"]:]
            if not take and not it["need"] and it["codes"]:   # its codes are known: fill in the stored list
                it["note"] = None
                evs.append({"action": "update", "item": it["id"], "after": after, "note": None})
            elif take and it["file"]:
                for c in take:
                    self.owner[c] = it["id"]
                    it["codes"].append(c)
                it["note"] = None
                updates[it["id"]] = ev = {"action": "update", "item": it["id"], "new_codes": take,
                                          "reasons": self._code_reasons(take, acc), "after": after, "note": None}
                evs.append(ev)
            elif take:   # a held event: its new code makes it a capture, at the held moment
                evs += self._file(it, acc, take, after)
            else:
                evs += self._explain(it, grown, st, after, updates, follows, drops)
        own_new = pool + [c for c in new if c not in st]
        if own_new or reasons:
            it = self._item(t, reasons, rise, count, before, after)
            if own_new:
                evs += self._file(it, acc, own_new, after, drop_count=bool(rise) and any(c in st for c in own_new))
            else:
                evs += self._explain(it, grown, st, after, updates, follows, drops)
        return evs + list(follows.values()) + drops

    def _explain(self, it, grown, st, after, updates, follows, drops):
        """Item it got no new code from a complete stored read: explain it by codes already known."""
        if grown is None:
            src, note = [], NOTE_NO_BASE
        else:
            src = grown or sorted(st)
            note = None
        mine = [c for c in src if self.owner.get(c) not in (None, it["id"])]
        itself = [c for c in src if self.owner.get(c) == it["id"]]
        start = [c for c in src if c not in self.owner]
        if grown is not None and not (mine or itself or start):
            note = NOTE_NOTHING
        for c in mine:   # a later step of a code captured earlier: on that code's own file
            o = self.owner[c]
            if o in updates:
                updates[o]["reasons"] += [r for r in it["reasons"] if r not in updates[o]["reasons"]]
                continue
            f = follows.setdefault(o, {"action": "followup", "item": o, "reasons": [], "codes": [],
                                       "after": after})
            f["codes"].append(c)
            f["reasons"] += [r for r in it["reasons"] if r not in f["reasons"]]
            if not it["file"]:
                f["anchor"] = it["id"]
        if it["file"]:
            if note is None and not itself:
                note = "Codes read later show no new code: " + "; ".join(
                    [f"{c} was captured earlier this drive" for c in mine] +
                    [f"{c} was there at the start" for c in start]) + "."
            it["note"] = note
            return [{"action": "update", "item": it["id"], "reasons": [], "new_codes": [], "after": after,
                     "note": note}]
        if note:     # nothing known explains it: it's evidence on its own
            it["note"] = note
            return self._file(it, {}, [], after)
        if it["held"]:   # explained by known codes (followups above) or start codes only (never a trigger)
            drops.append({"action": "drop", "item": it["id"]})
        return []


NOTE_UNREAD = "codes unreadable at the time: can't tell which code this is"
NOTE_UNREAD_STORED = "stored codes unreadable at the time: the count rise isn't matched to a code yet"
NOTE_STORED_LATER = "stored codes unreadable at the time"
NOTE_NO_BASE = "stored codes before this were unreadable: can't tell which stored code is new"
NOTE_NOTHING = "codes read later show no stored code that explains this"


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
        self.files = {}   # (code rule name, CodeWatch item id) -> capture file
        self.anchors = {}  # CodeWatch item id -> row of a held event (its moment), until it's decided
        self.last_t = None

    def code_rules(self):
        return [t for t in self.triggers if "codes" in t["condition"]]

    def code_event(self, ev, row):
        """One CodeWatch event. Files are found by the event's item (the code's own capture), never by age."""
        action, item = ev.get("action", "new"), ev.get("item")
        if action == "hold":   # remember the moment: the capture (or followup) is anchored here once decided
            self.anchors.setdefault(item, {"t_s": row.get("t_s"), "wall": row.get("wall")})
            return
        if action == "drop":
            self.anchors.pop(item, None)
            return
        at = self.anchors.pop(item, None) if action == "new" else self.anchors.get(ev.get("anchor"))
        for trig in self.code_rules():
            path = self.files.get((trig["name"], item))
            if action == "new" and ev.get("reasons"):
                self.files[(trig["name"], item)] = self.start(trig, at or row, reasons=ev["reasons"], extra={
                    "new_codes": ev["new_codes"], "codes_before": ev["before"], "codes_after": ev["after"],
                    **({"codes_note": ev["note"]} if ev.get("note") else {})})
            elif path and action == "update":
                self._amend(path, ev)
            elif path and action == "followup":
                self._followup(path, ev, at or row)

    def _amend(self, path, ev):
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["reasons"] += [r for r in ev.get("reasons") or [] if r not in rec["reasons"]]
        rec["new_codes"] += [c for c in ev.get("new_codes") or [] if c not in rec["new_codes"]]
        if "after" in ev:
            rec["codes_after"] = ev["after"]
        if "note" in ev:   # None: settled, the "can't tell" note goes
            if ev["note"]:
                rec["codes_note"] = ev["note"]
            else:
                rec.pop("codes_note", None)
        rec["reason"] = "; ".join(rec["reasons"])
        _write(path, rec)

    def _followup(self, path, ev, row):
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec.setdefault("followups", []).append({"time": str(row.get("wall") or ""), "t_s": _num(row.get("t_s")),
                                                "reason": "; ".join(ev["reasons"]), "codes": ev.get("codes") or [],
                                                "codes_after": ev["after"]})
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

