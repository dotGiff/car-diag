#!/usr/bin/env python3
"""Catalyst temp capture (#83): are bank 1 and bank 2 catalyst temps (PIDs 3C/3D) one shared PCM value, or
does the logger mix them up? Read-only.

    ./diag <vehicle> cat_temp_capture [--rounds N] [--port PORT]     # at the car: warm engine, idling
    ./diag run cat_temp_capture verdict <capture.txt>                # no adapter: read a saved capture

At the car it sends a fixed list of read-only requests (ATH1, 0100, 0105, then N rounds of 013C, 013D,
013C3D; each also checked against obd_tool's `raw` allow-list) and writes ONLY the replies, one
`<request>: ['<reply line>', ...]` line each, UTF-8, to scans/<date>_cat_temp_capture.txt in the vehicle dir
(never the port name or the adapter's serial). Then it prints the verdict. Copy the file to
tests/fixtures/cat_temp/<date>_<vehicle>.txt and run tests.test_obd_log_cat_temp (README there).

Verdict (PIDs 3C/3D = (256A + B) / 10 - 40 deg C, SAE J1979). The paired 013C3D reply decides first: both
values come from one message, the same instant. Single 013C / 013D replies are ~100 ms apart, so a shared
value can tick by 0.1 deg C between them; they agree when within SINGLE_TOL_C. Only complete rounds count
(a single 013C, a single 013D and a paired 013C3D, in that order); any verdict needs MIN_ROUNDS (3) of them.
  inconclusive first  any value outside PLAUSIBLE_C (0-1,200 deg C) or raw 0x0000 / 0xFFFF; or fewer than 3
                      complete rounds ("capture again (N of 3 rounds)").
  car                 every paired reply has 3C = 3D, and every round's singles agree.
                      -> add "[cat_temp:shared checked YYYY-MM-DD]" to the profile line about it.
  logger_multi_pid    every paired reply has 3C = 3D, but every round's singles differ: the PCM copies one
                      value into a multi-PID reply. Fix: obd_log asks 3C and 3D in separate requests.
  logger_decode       a paired reply has 3C != 3D, yet the logs show them equal: the logger's decode or column
                      path. RealCapture (tests/test_obd_log_cat_temp.py) checks the decoder on these bytes.
  inconclusive        also: the singles are mixed (some agree, some differ).
"""
import datetime as dt
import ast
import re
import sys
from pathlib import Path

from scan_data import pcm_payload

SINGLE_TOL_C = 0.5
MIN_ROUNDS = 3              # complete rounds (single 3C, single 3D, pair, in that order) needed for any verdict
PLAUSIBLE_C = (0.0, 1200.0)  # a warm engine's catalyst; outside it (or raw 0x0000 / 0xFFFF) = no verdict
COMMANDS_HEAD = ["ATH1", "0100", "0105"]
ROUND = ["013C", "013D", "013C3D"]
LINE = re.compile(r"^\s*(0[0-9A-Fa-f]+|AT[0-9A-Z@?]+):\s*(\[.*\])\s*$")


def commands(rounds=3):
    return COMMANDS_HEAD + ROUND * rounds


def read_text(path):
    """A capture's text whatever wrote it: UTF-8 (with or without BOM) or UTF-16 with a BOM (Windows
    PowerShell 5.1's Tee-Object / `>`)."""
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def load_capture(path):
    """Capture file -> [(request, reply lines)]. Only `<request>: [...]` lines count: anything else (an
    "Adapter answered on <port>" line from `obd_tool raw`) is ignored."""
    out = []
    for line in read_text(path).splitlines():
        m = LINE.match(line)
        if not m:
            continue
        try:
            lines = ast.literal_eval(m.group(2))
        except (ValueError, SyntaxError):
            continue  # malformed reply line: skipped, like any non-reply line
        if isinstance(lines, list):
            out.append((m.group(1).upper(), [str(x) for x in lines]))
    return out


def decode_raw(lines):
    """{0x3C/0x3D: raw 16-bit value} straight from the reply bytes."""
    p, out, i = pcm_payload(lines, 0x41), {}, 1
    while i + 2 < len(p) and p[i] in (0x3C, 0x3D):
        out[p[i]] = 256 * p[i + 1] + p[i + 2]
        i += 3
    return out


def decode_cat(lines):
    """{0x3C/0x3D: deg C} straight from the reply bytes (independent of obd_log.query)."""
    return {k: round(v / 10 - 40, 1) for k, v in decode_raw(lines).items()}


def implausible(raw):
    """Reason string when a raw 3C/3D value can't be a warm catalyst, else None."""
    if raw in (0x0000, 0xFFFF):
        return f"raw {raw:04X}"
    c = round(raw / 10 - 40, 1)
    return None if PLAUSIBLE_C[0] <= c <= PLAUSIBLE_C[1] else f"{c} °C"


def rounds_of(pairs):
    """Complete rounds in file order: a 013C reply with 3C, then 013D with 3D, then 013C3D with both, back to
    back. Returns [(single3C, single3D, pair3C, pair3D)] as raw values; partial or out-of-order ones are dropped."""
    seq = [(c, decode_raw(lines)) for c, lines in pairs if c in ROUND]
    out, i = [], 0
    while i + 2 < len(seq):
        (c1, a), (c2, b), (c3, p) = seq[i:i + 3]
        if (c1, c2, c3) == tuple(ROUND) and 0x3C in a and 0x3D in b and 0x3C in p and 0x3D in p:
            out.append((a[0x3C], b[0x3D], p[0x3C], p[0x3D]))
            i += 3
        else:
            i += 1
    return out


def verdict(pairs):
    """pairs: load_capture output. Returns {"verdict", "rounds", "paired": [(b1, b2)], "singles": [(b1, b2)],
    "text"} with values in deg C. Only complete rounds count (rounds_of)."""
    rounds = rounds_of(pairs)
    deg = lambda r: round(r / 10 - 40, 1)
    paired = [(deg(r[2]), deg(r[3])) for r in rounds]
    singles = [(deg(r[0]), deg(r[1])) for r in rounds]
    res = {"rounds": len(rounds), "paired": paired, "singles": singles}
    bad = sorted({why for r in rounds for x in r if (why := implausible(x))})
    if bad:
        return {**res, "verdict": "inconclusive",
                "text": f"not a plausible warm catalyst temperature ({', '.join(bad)}; expected "
                        f"{PLAUSIBLE_C[0]:.0f}–{PLAUSIBLE_C[1]:.0f} °C): is the engine warm, does the PCM support "
                        "3C/3D? Capture again."}
    if len(rounds) < MIN_ROUNDS:
        return {**res, "verdict": "inconclusive",
                "text": f"capture again ({len(rounds)} of {MIN_ROUNDS} rounds): each round needs a single 013C, "
                        "a single 013D and a paired 013C3D reply, in that order."}
    agree = [abs(a - b) <= SINGLE_TOL_C for a, b in singles]
    if any(a != b for a, b in paired):
        v, t = "logger_decode", ("the paired reply carries two different values, so the PCM sends one per bank. "
                                 "If the logs show them equal, the logger's decode or columns are wrong.")
    elif all(agree):
        v, t = "car", ("the paired reply has 3C = 3D every time and the single replies agree: one shared PCM "
                       "value. Add [cat_temp:shared checked <date>] to the profile line about it.")
    elif not any(agree):
        v, t = "logger_multi_pid", ("the singles differ but the paired reply has them equal: the PCM copies one "
                                    "value in a multi-PID reply. Fix obd_log: ask 3C and 3D in separate requests.")
    else:
        v, t = "inconclusive", "the single replies are mixed (some agree, some differ): capture again."
    return {**res, "verdict": v, "text": t}


def render(r):
    return "\n".join([f"Complete rounds: {r['rounds']} (need {MIN_ROUNDS})",
                      f"Paired 013C3D (bank 1, bank 2 °C): {r['paired'] or 'none'}",
                      f"Single 013C / 013D: {r['singles'] or 'none'}",
                      f"Verdict: {r['verdict']}: {r['text']}"])


def capture(e, cmds, f):
    """Send each command (all on the read-only allow-list) and write only `<cmd>: [replies]` lines."""
    from obd_tool import blocked  # pyserial needed only here
    bad = [c for c in cmds if blocked(c)]
    if bad:
        raise SystemExit(f"refused (not read-only): {bad}")
    for c in cmds:
        f.write(f"{c}: {e.cmd(c, wait=10)}\n")
        f.flush()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["verdict"]:
        if len(argv) != 2:
            sys.exit("usage: cat_temp_capture verdict <capture.txt>")
        print(render(verdict(load_capture(argv[1]))))
        return
    from obd_tool import open_adapter
    from platform_util import open_new, take_port_arg
    argv = take_port_arg(argv)
    rounds = 3
    if "--rounds" in argv:
        i = argv.index("--rounds") + 1
        if i >= len(argv) or not argv[i].isdigit() or int(argv[i]) < 1:
            sys.exit("usage: cat_temp_capture [--rounds N] [--port PORT]   (N = a whole number, 1 or more)")
        rounds = int(argv[i])
    Path("scans").mkdir(exist_ok=True)
    e = open_adapter(verbose=False)
    try:
        f, path = open_new(Path("scans") / f"{dt.date.today()}_cat_temp_capture.txt")
        with f:
            capture(e, commands(rounds), f)
    finally:
        e.close()
    print(f"Saved {path}")
    print(render(verdict(load_capture(path))))


if __name__ == "__main__":
    main()
