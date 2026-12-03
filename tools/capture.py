#!/usr/bin/env python3
"""Condition-triggered captures during a logged drive: when something specific happens on the car, mark the
moment and save a small evidence file around it, so it can be found later without scrolling the whole CSV.

Used by obd_log (drive logs only: test names containing "drive"), drive_watch (spoken alert) and drive stop
(summary). Rules live in tools/triggers.json (data only; format in its "_about" and in the README):

  new_engine_code  (live)  a pending or stored code that wasn't there at the start, the check engine light
                           turning on, or the stored-code count rising. On drive logs the logger reads Mode 01
                           PID 01 (MIL bit + code count) in a free PID slot (or alone, only when due()); on the
                           first reading and each change it reads Modes 07 and 03, and again every PENDING_EVERY_S
                           (30 s) on a slow row (pending codes, non-lamp codes and other ECUs' codes show only
                           there). A code is ECU header + DTC ("7E8:U0100"). Pending and stored are each judged
                           against their own start-of-drive list: a code stored at the start is never new (the
                           light coming on for it with the light off at the start is captured once), a
                           code pending at the start that goes stored is (once: "confirmed: now stored"). An
                           unreadable or cut-short reply (scan_data.dtc_undecoded, or fewer codes than PID 01
                           counts), and NO DATA on CAN, is never "codes went away" and never a new code. On other
                           buses NO DATA counts as "none" only after PENDING_EVERY_S of it, never over a known list.
                           One new code = one capture; its later steps (pending -> stored, light on, back after a
                           clear) are "followups" on its own file. Events read with codes unreadable are settled
                           by a ledger (CodeWatch): re-read every 5 s while unresolved.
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
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_data import _data_line, decode_dtcs, dtc_undecoded  # noqa: E402

SCHEMA = 1
TRIGGERS_FILE = Path(__file__).with_name("triggers.json")
TAG = "_capture_"
OPS = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}
CODE_CONDITIONS = {"new_or_mil_on"}
RETRY_EVERY_S, RETRIES = 5.0, 6  # re-read unreadable codes every 5 s (6 times at the start or a change)
PENDING_EVERY_S = 30.0  # Mode 07 + 03 poll while a drive log runs (slow rows only)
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


def key_of(hdr, code):
    """A code as the ECU that set it plus the DTC: "7E8:P0301" ("P0301" when the reply had no headers). The same
    DTC from two ECUs is two codes."""
    return f"{hdr}:{code}" if hdr else code


def dtc(k):
    return k.rsplit(":", 1)[-1]


def ecu(k):
    return k.rsplit(":", 1)[0] if ":" in k else None


def _decode(lines, can=True):
    """(codes, count, ecus) for one Mode 03/07 reply. codes is a sorted list of keys (key_of: ECU header + DTC), None
    when unreadable (dtc_undecoded, no reply, or NO DATA on CAN, where every ECU answers 43/47 00 when it has
    none), or NODATA (non-CAN NO DATA only: see CodeWatch._accept). count = codes over all ECUs. ecus = the
    headers that answered, codes or not (empty without headers)."""
    lines = [l for l in lines if l.strip()]
    per = decode_dtcs(lines)
    if not lines or dtc_undecoded(lines, per):
        return None, 0, []
    if not any(_data_line(l) for l in lines):
        return (None if can else NODATA), 0, []
    keys = sorted({key_of(h, c) for h, cs in per.items() for c in cs})
    return keys, len(keys), sorted(h for h in per if h)


def _codes(lines, can=True):
    return _decode(lines, can)[0]


def read_kinds(e, kinds=KINDS, can=True):
    """Read the given kinds (Mode 07 for pending, 03 for stored), once each. {"pending": keys, "stored": keys,
    "stored_n": stored codes over all ECUs (compared with PID 01's count), "pending_ecus"/"stored_ecus": the
    headers that answered (with headers on)}."""
    out = {}
    for k in KINDS:
        if k in kinds:
            out[k], n, hs = _decode(e.cmd(MODE[k], wait=5), can)
            if hs:
                out[f"{k}_ecus"] = hs
            if k == "stored":
                out["stored_n"] = n
    return out


def read_codes(e, can=True):
    """Mode 07 then Mode 03."""
    return read_kinds(e, KINDS, can)


def _show(v):
    """Codes for a capture file: DTCs (an ECU's header is in the *_ecu twin), None when unreadable."""
    return sorted({dtc(k) for k in v}) if isinstance(v, list) else None


class CodeWatch:
    """The new_engine_code rule. Feed it every fresh PID 01 reading (pid01) and call poll() on slow rows; both
    return a list of events (often empty). It decides when to read codes (read(kinds) -> read_kinds-style dict).
    Codes are keys: ECU header + DTC (key_of), so the same DTC set by a second ECU is a new code.

    Baselines: each kind (pending, stored) is judged against its own start-of-drive list, set by its first clean
    read; codes there at the start are never new for that kind (a start-pending code going stored is a new stored
    code, see _matures). A kind unreadable at the start is the documented limit: codes
    that appear before its first clean read count as start codes (captures say so in codes_note). An
    unreadable/NO DATA reply never makes a code "gone" or "new". On non-CAN buses NO DATA may mean "none" or a
    lost reply: it becomes a baseline only after NO DATA for PENDING_EVERY_S (stored: and PID 01 count 0), and
    a code first read over such a baseline is captured with a note that it may have been there at the start.
    Per ECU (replies with headers): codes in the first reply of an ECU first heard after its kind's start list
    are captured with a "may be an old code" note; a silent ECU keeps its codes.
    A count drop before a kind's start list was read: codes first read against it may be start codes returning.

    Polls read Mode 07 and Mode 03 every PENDING_EVERY_S (codes from ECUs that PID 01 doesn't count, and codes
    that don't light the lamp, show there).

    A ledger of items, one per capture (or per event still waiting for its codes):
      - every code captured as new maps to its item (owner); a mapped code is never new again, and its later
        steps (pending -> stored, the light it turns on, coming back after a clear) are followups on that
        code's own item;
      - the light coming on with only start codes to explain it (the light off or unknown at the start) is
        captured once per drive with a note naming them; its later flaps are followups on that capture;
      - with stored codes unreadable, the light coming on again (no count rise, no code captured earlier still
        waiting to go stored) after a light-on capture this drive is a silent followup on the latest such capture,
        never a second "can't tell" file and alert (_flap);
      - each light-on / stored-count rise is its own item. Read with stored codes unreadable it is unresolved,
        need = its count rise. An unresolved event that a known code could explain (captured earlier and not
        stored yet, or a start code) is held without a file, with those codes as its candidates;
      - the next complete stored read settles every unresolved item, oldest first, in order of first appearance:
        a known code that went stored since the last complete read explains an item first (a followup on that
        code's own file); then new stored codes go to items still needing one (within CLAIM_S); the rest keeps
        an honest note. When one read settles more than one event, every split is a best guess and each entry
        it settles (followups and the file they land on too) says so; a note is only ever added to. A count drop
        while stored codes are unreadable marks the last list stale;
      - a held event still unread after REREAD_S gets a file with a "can't tell" note; a count drop below an
        item's level closes its claim; while anything is unresolved (under REREAD_S old) codes are re-read every
        RETRY_EVERY_S.
    Events: {"action": "new"|"update"|"followup"|"hold"|"drop", "item": id, ...}. "new" is a new capture file
    (the only one that alerts); "update" fills an item's file; "followup" adds a later step to the file of item
    `item` ("anchor": the held event's id, whose moment it is); "hold"/"drop" start/end a held moment."""

    def __init__(self):
        self.state = None                          # (mil, count) last processed
        self.t0 = None
        self.known = {k: None for k in KINDS}      # last accepted list (keys) per kind
        self.base = {k: None for k in KINDS}       # start-of-drive set per kind, None until readable
        self.base_t = {k: None for k in KINDS}     # when that baseline was set
        self.weak = {k: False for k in KINDS}      # baseline came from NO DATA only (non-CAN)
        self.nodata_since = {k: None for k in KINDS}  # start of the current run of NO DATA replies
        self.nodata_base = {k: False for k in KINDS}  # the baseline itself came from NO DATA
        self.weak_codes = set()                    # codes first read over a NO DATA baseline
        self.heard = {k: set() for k in KINDS}     # ECU headers that have answered, per kind
        self.late_ecu = set()                      # codes in the first reply of an ECU first heard after the start
        self.cleared = {k: False for k in KINDS}   # the count dropped before this kind's start list was read
        self.returning = set()                     # codes first read against such a list
        self.count0 = None                         # PID 01 count at the start
        self.mil0 = None                           # the light at the start (None: unknown)
        self.start_light = None                    # item that captured a start code lighting the lamp
        self.lit_codes = []                        # the start codes it named
        self.first_t = {}                          # code -> when it was first read
        self.stale = set()                         # stored codes that may have been cleared (count drop, unread)
        self.seen = set()                          # every code read this drive (start codes and captured ones)
        self.matured = set()                       # start-pending codes captured when first read as stored
        self.owner = {}                            # code -> id of the item that captured it as new
        self.items = {}                            # id -> item (see _item)
        self._ids = 0
        self.retry_at, self.retries_left = None, 0
        self.next_poll = self.next_reread = None
        self.notice, self._noticed = None, False
        self.last_read_t = None                    # when every kind was last read (accepted)
        self.resume_nobase = set()                 # during resume(): kinds whose start list was never read
        self.nobase_codes = set()                  # codes first read by such a resume (may be old)
        self.nobase_kinds = set()                  # kinds whose start list that resume stood in for
        self.proven_new = set()                    # codes new against a start list that was really read

    def snapshot(self, mil, count, codes):
        out = {"mil": mil, "count": count, "stored": _show(codes.get("stored")),
               "pending": _show(codes.get("pending"))}
        for k in KINDS:
            v = codes.get(k)
            if isinstance(v, list) and any(ecu(c) for c in v):
                out[f"{k}_ecu"] = list(v)
        return out

    # ------------------------------------------------------------------ reading
    def due(self, t):
        """A PID 01 reading at t would be used: the first one, a baseline retry, a 5 s re-read while something is
        unresolved, or the 30 s poll. (obd_log reads PID 01 on its own request only then, on cars where it
        doesn't fit an existing one.)"""
        return (self.state is None or (self.retry_at is not None and t >= self.retry_at)
                or (self._fast(t) and (self.next_reread is None or t >= self.next_reread))
                or self.next_poll is None or t >= self.next_poll)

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
        if first:
            self.t0, self.count0, self.mil0 = t, count, mil
        elif isinstance(count, int) and isinstance(prev_count := self.state[1], int) and count < prev_count \
                and isinstance(self.count0, int) and self.count0 > 0:
            for k in KINDS:   # cleared before this kind's start list was read: a start code may come back
                self.cleared[k] = self.cleared[k] or self.base[k] is None
        prev = self.state
        before = None if first else self.snapshot(*prev, self.known)
        prev_stored = self.known["stored"]
        self.state = (mil, count)
        self.next_poll = t + PENDING_EVERY_S  # both are read now
        acc, new = self._absorb(*self._read(read, KINDS, count), t)
        if all(v is not None for v in acc.values()):
            self.last_read_t = t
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
        """Slow-row poll, at most every PENDING_EVERY_S: Mode 07 and Mode 03."""
        evs = self._tick(t)
        if self.state is None or (self.next_poll is not None and t < self.next_poll):
            return evs
        self.next_poll = t + PENDING_EVERY_S
        before = self.snapshot(*self.state, self.known)
        prev_stored = self.known["stored"]
        acc, new = self._absorb(*self._read(read, KINDS, self.state[1]), t)
        if all(acc.get(k) is not None for k in KINDS):
            self.retry_at = None
            self.last_read_t = t
        return evs + self._step(t, acc, new, prev_stored, False, 0, self.state[1], False, before,
                                self.snapshot(*self.state, acc))

    def resume(self, t, mil, count, read, note):
        """After an outage (the logger couldn't read anything, so neither could the watch): read the codes now,
        PID 01 (mil, count; None when unreadable) first, then Modes 07 and 03 if that didn't read them. Codes
        new against the start lists and not captured yet get a capture; start codes and captured ones stay as
        they are. Every event this produces (new, update, followup, a light with only start codes) carries
        `note`: a string, or note(last_read_t) -> string, last_read_t being when the codes were last read in
        full before the outage (None: never), the start of the window they could have set in. A kind whose start
        list was never read doesn't take this read as its start list: its codes are captured, noted as maybe
        old. Returns the events; read() results are the caller's to judge (an unreadable restart read means the
        watch can't go on)."""
        text = note(self.last_read_t) if callable(note) else note
        self.resume_nobase = {k for k in KINDS if self.base[k] is None}
        try:
            evs, polled = [], self.next_poll
            if mil is not None:
                evs += self.pid01(mil, count, t, read)
            if self.next_poll == polled:   # pid01 didn't read the codes (no change): read them now
                self.next_poll = t
                evs += self.poll(t, read)
        finally:
            self.resume_nobase = set()
        for ev in evs:
            if ev.get("action") in ("new", "update", "followup"):
                ev["note"] = _join(ev.get("note"), text)
            it = self.items.get(ev.get("item"))
            if it is not None and ev.get("action") not in ("drop", "followup"):
                it["note"] = _join(it["note"], text)   # a held one gets its file later, note included
        return evs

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
        raw = read(kinds)
        codes = {k: raw.get(k) for k in kinds}
        st = codes.get("stored")
        if isinstance(st, list):
            n = raw.get("stored_n") if raw.get("stored_n") is not None else len(st)
            if isinstance(count, int) and n < count:  # PID 01 counts more stored codes than arrived: partial
                codes["stored"] = None
        ecus = {k: raw[f"{k}_ecus"] for k in kinds if isinstance(codes[k], list) and raw.get(f"{k}_ecus")}
        return codes, ecus

    def _accept(self, k, v, t):
        """The list to take from this read, or None (unreadable / not trusted)."""
        if v is None:
            return None
        if v == NODATA:
            if self.nodata_since[k] is None:
                self.nodata_since[k] = t
            if self.known[k] or (k == "stored" and self.state[1] != 0):
                return None            # never "gone", and never "none" while PID 01 counts stored codes
            if self.base[k] is None:   # a baseline from NO DATA: a run of them, and for stored a count of 0
                if t - self.nodata_since[k] < PENDING_EVERY_S:
                    return None
                self.weak[k] = self.nodata_base[k] = True
            return []
        self.nodata_since[k] = None
        return v

    def _absorb(self, codes, ecus, t):
        """Fold accepted lists into what's known. Returns ({kind: accepted list or None}, new codes).
        ecus: {kind: headers that answered} when the reply had headers. An ECU first heard after its kind's start
        list was read: the codes in its first reply are captured with a note (they may be old: PID 01 counts only
        the engine ECU's codes, so nothing tells old from new). An ECU heard before that is silent now keeps its
        codes."""
        acc, new, seen0 = {}, [], set(self.seen)
        for k, v in codes.items():
            real = isinstance(v, list)
            a = acc[k] = self._accept(k, v, t)
            if a is None:
                continue
            hs = set(ecus.get(k) or ())
            if self.base[k] is None and k in self.resume_nobase:
                # first read after an outage, with no start list before it: not a silent start list; its codes
                # are judged against an empty one (captured, noted as maybe old)
                self.base[k], self.base_t[k] = set(), t
                self.nobase_codes |= set(a)
                self.nobase_kinds.add(k)
            if self.base[k] is None:
                self.base[k], self.base_t[k] = set(a), t  # first clean read is the baseline: nothing in it is new
                self.heard[k] |= hs
                if self.cleared[k]:
                    self.cleared[k] = "read"
            else:
                if hs and self.heard[k]:
                    gone = self.heard[k] - hs   # answered before, silent now: not "codes gone"
                    a = acc[k] = sorted(set(a) | {c for c in self.known[k] or [] if ecu(c) in gone})
                    late = hs - self.heard[k]
                    if late:
                        self.heard[k] |= late
                        # its first reply may hold old codes or new ones: captured (with this read's other
                        # new codes, one capture) with a note, then known like any captured code
                        self.late_ecu |= {c for c in a if ecu(c) in late and (c not in seen0 or
                                                                             self._matures(k, c))}
                elif hs:
                    self.heard[k] |= hs
                fresh = [c for c in a if c not in self.base[k] and c not in new and
                         (c not in self.seen or self._matures(k, c))]
                self.matured |= {c for c in fresh if c in self.seen}
                if fresh and self.weak[k]:
                    self.weak_codes |= set(fresh)
                new += fresh
                if k not in self.nobase_kinds:   # a read start list shows these are new: never "maybe old"
                    self.proven_new |= {c for c in a if c in new and c not in self.base[k]}
                if real:
                    self.weak[k] = False   # a real reply: the NO DATA baseline is settled either way
            self.known[k] = a
            self.seen |= set(a)
            for c in a:
                self.first_t.setdefault(c, t)
        for k in KINDS:   # new codes read against a start list that was read after an unread clear
            if self.cleared[k] == "read":
                self.returning |= set(new) & set(acc.get(k) or [])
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
                self.notice = (f"captures limited: start codes unreadable ({kinds}); codes that appear before "
                               f"they're read count as start codes; re-reading every {PENDING_EVERY_S:.0f} s")

    # ------------------------------------------------------------------ ledger
    def _item(self, t, reasons, need, level, before, after):
        self._ids += 1
        it = {"id": self._ids, "t": t, "reasons": list(reasons), "codes": [], "need": need, "level": level,
              "file": False, "open": False, "held": False, "before": before, "after": after, "note": None,
              "cands": []}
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
        st = set(self.known["stored"] or []) - self.stale
        pool = set(self.owner) | (self.base["pending"] or set()) | (self.base["stored"] or set())
        return sorted(c for c in pool if c not in st)

    def _cant_tell(self, it, t):
        what = ", ".join(f"{_name(c)} ({'captured earlier this drive' if c in self.owner else 'there at the start'})"
                         for c in it["cands"])
        long = f" for {t - it['t']:.0f} s" if t is not None else ""
        return (f"codes unreadable{long}: can't tell whether this is a new code or {what}" if what
                else NOTE_UNREAD)

    def _matures(self, k, c):
        """A code pending at the start read as stored for the first time: a new stored code (judged against the
        stored start list), the usual way the light comes on (two-trip logic). Codes stored at the start, and
        codes already captured this drive (their later steps are followups), never count."""
        return k == "stored" and c in (self.base["pending"] or ()) and c not in self.owner

    def _code_reasons(self, codes, acc):
        out = []
        for c in codes:
            if c in self.matured:
                out.append(f"pending code {_name(c)} confirmed: now stored")
                continue
            kinds = [k for k in KINDS if c in (acc.get(k) or [])]
            out.append(f"new {' and '.join(kinds) or 'stored'} code {_name(c)}")
        return out

    def _limits(self, codes, t):
        """codes_note text for documented limits that apply to these new codes, captured at t."""
        notes = []
        if set(codes) & self.late_ecu:
            notes.append(NOTE_LATE_ECU)
        if set(codes) & self.nobase_codes - self.proven_new:
            notes.append(NOTE_NOBASE_OUTAGE)
        if set(codes) & self.returning:
            notes.append(NOTE_RETURNING)
        if set(codes) & self.weak_codes:
            notes.append("Before this read the ECU answered only NO DATA (non-CAN bus): if those were lost "
                         "replies, this code may have been there at the start.")
        late = [k for k in KINDS if not self.nodata_base[k] and k not in self.nobase_kinds and  # said above
                # this kind's start list unknown at t
                (self.base_t[k] is None or (self.base_t[k] - (self.t0 or 0) > 2 * RETRY_EVERY_S
                                            and self.base_t[k] >= t))]
        if late:
            notes.append(f"Start {' and '.join(late)} codes weren't readable yet: codes that appeared before they "
                         f"were first read count as start codes.")
        return " ".join(notes)

    def _file(self, it, acc, codes, after, drop_count=False):
        """A new capture file for item it, with these new codes."""
        it["file"] = True
        for c in codes:
            self.owner[c] = it["id"]
            it["codes"].append(c)
        if codes:
            it["note"] = _join(it["note"], self._limits(codes, it["t"]))
        reasons = [r for r in it["reasons"] if not (drop_count and r.startswith("stored code count rose"))]
        ev = {"action": "new", "item": it["id"], "reasons": reasons + self._code_reasons(codes, acc),
              "new_codes": _show(codes), "new_codes_ecu": list(codes), "before": it["before"], "after": after}
        if it["note"]:
            ev["note"] = it["note"]
        return [ev]

    def _close(self, it, why):
        it["open"] = False
        it["note"] = _join(it["note"] or NOTE_UNREAD, why)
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
        if drop and acc.get("stored") is None:   # codes cleared while unreadable: the last list may be stale
            self.stale |= set(prev_stored or [])
        if acc.get("stored") is None:
            return evs + self._unread(t, acc, new, reasons, rise, count, before, after)
        return evs + self._settle(t, acc, new, prev_stored, reasons, rise, count, before, after)

    def _unread(self, t, acc, new, reasons, rise, count, before, after):
        """Stored codes unreadable: new pending codes get their capture now; a light/count change is an
        unresolved item (held when a known code could explain it)."""
        if not new and not reasons:
            return []
        if not new and not rise:
            flap = self._flap(after)
            if flap:
                return flap
        it = self._item(t, reasons, rise, count, before, after)
        it["open"] = True   # settled by the next complete stored read
        if new:
            it["note"] = NOTE_UNREAD_STORED if reasons else NOTE_STORED_LATER
            return self._file(it, acc, new, after)
        it["cands"] = self._candidates()
        if not it["cands"] and not rise and self.start_light is not None:
            it["cands"] = list(self.lit_codes)   # the light again for start codes already captured lighting it
        if it["cands"]:
            it["held"] = True
            return [{"action": "hold", "item": it["id"]}]
        it["note"] = NOTE_UNREAD
        return self._file(it, acc, [], after)

    def _flap(self, after):
        """The light came on again (no new code, no count rise) with stored codes unreadable, after a light-on
        capture this drive: a silent followup on the latest such capture, never a second file or alert. Not when a
        code captured earlier and not yet stored (or a start-pending code) could explain it: that event is held as
        before, so the code's own file (or its own capture) gets it."""
        cands = self._candidates()
        if cands and not set(cands) <= set(self.lit_codes):
            return []
        lit = [i for i in self.items.values() if i["file"] and "check engine light came on" in i["reasons"]]
        if not lit:
            return []
        o = max(lit, key=lambda i: (i["t"], i["id"]))
        return [{"action": "followup", "item": o["id"], "reasons": ["check engine light came on"], "codes": [],
                 "codes_ecu": [], "after": after}]

    def _settle(self, t, acc, new, prev_stored, reasons, rise, count, before, after):
        """A complete stored read: settle every unresolved item (oldest first), then this read's own change."""
        st = set(acc["stored"])
        pool = [c for c in new if c in st]
        grown = None if prev_stored is None else sorted(st - (set(prev_stored) - self.stale) - set(new))
        self.stale = set()
        avail = list(grown or [])
        opens = self._open()
        evs, updates, follows, drops = [], {}, {}, []
        # Codes go to events in order of first appearance: a known code that went stored since the last complete
        # read (it could be any unresolved event: they all came after that read) before a new one.
        expl, took = {}, {}
        for it in opens:
            known = sorted(avail, key=lambda c: (self.first_t.get(c, t), c))
            mine = known[:max(it["need"], 1) if it["held"] else it["need"]]
            for c in mine:
                avail.remove(c)
            expl[it["id"]] = mine
            need = 0 if mine else it["need"]
            took[it["id"]], pool = pool[:need], pool[need:]
        own_new = pool + [c for c in new if c not in st]
        # More than one event settled by this one read: which code goes with which is a guess, on every entry.
        guess = len(opens) + bool(own_new or reasons) >= 2 and bool(st or own_new)
        gnote = NOTE_GUESS.format(t=t) if guess else None
        for it in opens:
            it["open"] = False
            take = took[it["id"]]
            if not take and not it["need"] and it["codes"] and not expl.get(it["id"]):
                it["note"] = _join(it["note"], gnote, self._limits(it["codes"], it["t"]))  # its codes are known
                evs.append({"action": "update", "item": it["id"], "after": after, "note": it["note"]})
            elif take and it["file"]:
                for c in take:
                    self.owner[c] = it["id"]
                    it["codes"].append(c)
                it["note"] = _join(it["note"], gnote, self._limits(take, it["t"]))
                updates[it["id"]] = ev = {"action": "update", "item": it["id"], "new_codes": _show(take),
                                          "new_codes_ecu": take, "reasons": self._code_reasons(take, acc),
                                          "after": after, "note": it["note"]}
                evs.append(ev)
            elif take:   # a held event: its new code makes it a capture, at the held moment
                it["note"] = _join(it["note"], gnote)
                evs += self._file(it, acc, take, after)
            else:
                src = expl.get(it["id"]) or (None if grown is None else (avail or sorted(st)))
                evs += self._explain(it, src, after, updates, follows, drops, gnote)
        if own_new or reasons:
            it = self._item(t, reasons, rise, count, before, after)
            if own_new:
                it["note"] = gnote
                evs += self._file(it, acc, own_new, after, drop_count=bool(rise) and any(c in st for c in own_new))
            else:
                evs += self._explain(it, None if grown is None else (avail or sorted(st)), after, updates,
                                     follows, drops, gnote)
        return evs + list(follows.values()) + drops

    def _explain(self, it, src, after, updates, follows, drops, gnote=None):
        """Item it got no new code from a complete stored read: explain it by codes already known (src: the
        known codes that went stored, or None when the stored list before this was never read)."""
        if src is None:
            src, note = [], NOTE_NO_BASE
        else:
            note = None
        own = {c: self.owner[c] for c in src if self.owner.get(c) not in (None, it["id"])}
        itself = [c for c in src if self.owner.get(c) == it["id"]]
        start = [c for c in src if c not in self.owner]
        # The light came on with only start codes to explain it: captured once per drive unless the light was
        # already on at the start; later flaps are followups on that capture.
        lit = "check engine light came on" in it["reasons"] and start and not (own or itself) \
            and self.mil0 is not True
        if lit and self.start_light not in (None, it["id"]):
            own, start, lit = {c: self.start_light for c in start}, [], False
        mine = list(own)
        if note is None and not (mine or itself or start):
            note = NOTE_NOTHING
        for c in mine:   # a later step of a code captured earlier: on that code's own file
            o = own[c]
            if o in updates:
                updates[o]["reasons"] += [r for r in it["reasons"] if r not in updates[o]["reasons"]]
                continue
            f = follows.setdefault(o, {"action": "followup", "item": o, "reasons": [], "codes": [],
                                       "codes_ecu": [], "after": after})
            if dtc(c) not in f["codes"]:
                f["codes"].append(dtc(c))
            f["codes_ecu"].append(c)
            f["reasons"] += [r for r in it["reasons"] if r not in f["reasons"]]
            f.setdefault("anchor", it["id"])   # at this event's moment
            if gnote:   # the code's own file says so too
                f["note"] = gnote
                self.items[o]["note"] = _join(self.items[o]["note"], gnote)
        if lit:
            self.start_light, self.lit_codes = it["id"], list(start)
            note = (f"no new code: {', '.join(_name(c) for c in start)} {'was' if len(start) == 1 else 'were'} "
                    f"stored at the start" + (" with the light off" if self.mil0 is False else
                                              "; the light's state at the start is unknown"))
        if it["file"]:
            if note is None and not itself:
                note = "Codes read later show no new code: " + "; ".join(
                    [f"{_name(c)} {'was captured' if c in self.owner else 'lit the lamp'} "
                     f"{'later' if self.items[own[c]]['t'] > it['t'] else 'earlier'} this drive" for c in mine] +
                    [f"{_name(c)} was there at the start" for c in start]) + "."
            it["note"] = _join(it["note"], note, gnote, self._limits(it["codes"], it["t"]) if it["codes"] else "")
            return [{"action": "update", "item": it["id"], "reasons": [], "new_codes": [], "after": after,
                     "note": it["note"]}]
        if note:     # nothing known explains it: it's evidence on its own
            it["note"] = _join(it["note"], note, gnote)
            return self._file(it, {}, [], after)
        if it["held"]:   # explained by known codes (followups above) or start codes only (never a trigger)
            drops.append({"action": "drop", "item": it["id"]})
        return []


def _join(*notes):
    """Notes joined in order, each once. A note is only ever added to: a later step never clears one."""
    out = ""
    for n in notes:
        if not n or n in out:
            continue
        if out and out in n:
            out = n
        else:
            out = f"{out}{'' if not out else ' ' if out.endswith('.') else '. '}{n}"
    return out or None


def _ecus(field, keys):
    """{field: keys} when the codes carry the ECU that set them ("7E8:P0301"), else {} (no headers)."""
    keys = [k for k in keys or [] if ecu(k)]
    return {field: keys} if keys else {}


def _name(k):
    """P0301, or P0301 (ECU 7E8) when the reply had headers."""
    return f"{dtc(k)} (ECU {ecu(k)})" if ecu(k) else k


NOTE_UNREAD = "codes unreadable at the time: can't tell which code this is"
NOTE_UNREAD_STORED = "stored codes unreadable at the time: the count rise isn't matched to a code yet"
NOTE_STORED_LATER = "stored codes unreadable at the time"
NOTE_NO_BASE = "stored codes before this were unreadable: can't tell which stored code is new"
NOTE_NOTHING = "codes read later show no stored code that explains this"
NOTE_LATE_ECU = ("This ECU didn't answer at the start, so this may be an old code: its first reply came after the "
                 "start-of-drive codes were read.")
NOTE_NOBASE_OUTAGE = ("The start-of-drive list was never read (unreadable until the adapter stopped answering): "
                      "this may be an old code.")
NOTE_RETURNING = ("The stored code count dropped before the start codes were first read: this may be a start code "
                  "returning after a clear.")
NOTE_GUESS = ("Codes were unreadable across more than one event: they were first read together at {t:.0f} s, so "
              "which code belongs to which event is a best guess.")


# ---------------------------------------------------------------------------------------------- files
OFF_TAG = "_codewatch_off"


def codes_off_path(log):
    log = Path(log)
    return log.with_name(f"{log.stem}{OFF_TAG}.json")


def write_codes_off(log, since, why):
    """The code watch stopped for the rest of the drive: <log stem>_codewatch_off.json, which drive_watch says
    out loud and `drive stop` lists. since: HH:MM:SS from which codes aren't captured."""
    hhmm = since[:5] if since else "now"
    rec = {"since": since, "why": why, "line": f"code watch off from {since or 'now'}: {why}",
           "say": f"Code watch off. Codes after {hhmm} aren't captured."}
    _write(codes_off_path(log), rec)
    return rec


def read_codes_off(log):
    try:
        return json.loads(codes_off_path(log).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


PAUSED_TAG = "_paused"
# The logger beats before each retry step; the longest step is one adapter command's full wait (5 s, obd_tool
# ELM.cmd) or the 1 s retry pause. A heartbeat older than this (3 missed beats): the logger isn't retrying any
# more (killed, crashed).
PAUSED_FRESH_S = 15.0


def paused_path(log):
    log = Path(log)
    return log.with_name(f".{log.stem}{PAUSED_TAG}.json")   # dot-file: cloud plan skips it


def mark_paused(log, since):
    """Heartbeat while the logger writes no rows because the adapter isn't answering (rewritten each retry):
    drive_watch stays on through the outage instead of ending when rows stop."""
    _write(paused_path(log), {"since": since, "pid": os.getpid()})


def clear_paused(log):
    try:
        paused_path(log).unlink()
    except OSError:
        pass


def logger_paused(log, now=None):
    """True while the logger is alive and retrying the adapter (a fresh heartbeat)."""
    try:
        age = (time.time() if now is None else now) - paused_path(log).stat().st_mtime
    except OSError:
        return False
    return age < PAUSED_FRESH_S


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


GAP_S = 5.0   # rows come every ~0.5 s (slow rows ~2 s): a longer stretch without one is a gap in the log


def _gaps(ts, t, reach):
    """(from, to) stretches longer than GAP_S with no row, between the window's rows, the trigger t and reach."""
    pts = sorted(set(ts) | {t, reach})
    return [(a, b) for a, b in zip(pts, pts[1:]) if b - a > GAP_S]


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
    reach = min(w["to_t_s"], max(ts))   # how far the after-window got, rows or not
    first = float(rows[0][tcol]) if rows else rec["t_s"]
    # stretches with no rows (an adapter outage: the logger writes none) don't count as logged
    gaps = _gaps([float(r[tcol]) for r in rows] if rows else [], rec["t_s"], reach)
    after_gap = sum(b - a for a, b in gaps if a >= rec["t_s"])
    before_gap = sum(b - a for a, b in gaps if b <= rec["t_s"])
    rec["after_logged_s"] = round(reach - rec["t_s"] - after_gap, 1)
    rec["before_logged_s"] = round(max(0.0, rec["t_s"] - max(first, w["from_t_s"]) - before_gap), 1)
    notes = []
    if gaps:
        notes.append(f"No rows for {sum(b - a for a, b in gaps):.0f} s during an adapter outage (" +
                     ", ".join(f"{a:.0f}–{b:.0f} s" for a, b in gaps) + "): those seconds weren't logged.")
    started = rec["t_s"] - max(first, w["from_t_s"])   # from the first row: a gap is named above, not here
    if started < w["before_s"] - 2:  # rows come every ~0.5 s: allow a little slack
        notes.append(f"Logging started {started:.0f} s before the trigger: the before-window "
                     f"({w['before_s']:.0f} s) is short.")
    if final:
        want = w["to_t_s"] - rec["t_s"]
        if reach - rec["t_s"] >= want - 0.05:   # the window ran its course (any gap is noted above)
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
        self.anchors = {}  # CodeWatch item id -> its moment (row of the hold or of the capture)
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
        if action == "new":   # the event's moment: its capture starts there, and so does a followup it anchors
            at = self.anchors.setdefault(item, {"t_s": row.get("t_s"), "wall": row.get("wall")})
        else:
            at = self.anchors.get(ev.get("anchor"))
        for trig in self.code_rules():
            path = self.files.get((trig["name"], item))
            if action == "new" and ev.get("reasons"):
                self.files[(trig["name"], item)] = self.start(trig, at or row, reasons=ev["reasons"], extra={
                    "new_codes": ev["new_codes"], **_ecus("new_codes_ecu", ev.get("new_codes_ecu")),
                    "codes_before": ev["before"], "codes_after": ev["after"],
                    **({"codes_note": ev["note"]} if ev.get("note") else {})})
            elif path and action == "update":
                self._amend(path, ev)
            elif path and action == "followup":
                self._followup(path, ev, at or row)

    def _amend(self, path, ev):
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["reasons"] += [r for r in ev.get("reasons") or [] if r not in rec["reasons"]]
        rec["new_codes"] += [c for c in ev.get("new_codes") or [] if c not in rec["new_codes"]]
        more = _ecus("new_codes_ecu", ev.get("new_codes_ecu")).get("new_codes_ecu", [])
        if more:
            rec["new_codes_ecu"] = rec.get("new_codes_ecu", []) + [c for c in more if c not in rec.get("new_codes_ecu", [])]
        if "after" in ev:
            rec["codes_after"] = ev["after"]
        if ev.get("note"):   # added to, never cleared
            rec["codes_note"] = _join(rec.get("codes_note"), ev["note"])
        rec["reason"] = "; ".join(rec["reasons"])
        _write(path, rec)

    def _followup(self, path, ev, row):
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec.setdefault("followups", []).append({"time": str(row.get("wall") or ""), "t_s": _num(row.get("t_s")),
                                                "reason": "; ".join(ev["reasons"]), "codes": ev.get("codes") or [],
                                                **_ecus("codes_ecu", ev.get("codes_ecu")),
                                                **({"note": ev["note"]} if ev.get("note") else {}),
                                                "codes_after": ev["after"]})
        if ev.get("note"):   # about the later step, not the capture's own codes
            rec["codes_note"] = _join(rec.get("codes_note"), f"Later step at {row.get('wall') or '?'}: {ev['note']}")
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

