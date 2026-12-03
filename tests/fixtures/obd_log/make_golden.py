"""Record what obd_log sends and writes on the fake car (tests/test_capture.py's FakeCar), to compare later
versions against. Run once from the repo root on the version to pin (issue #82 pinned feat/86 + feat/78):

  CAR_DIAG_VOICE=0 .venv/bin/python tests/fixtures/obd_log/make_golden.py

Writes golden_off.json: per scenario, every command sent (AT and OBD) and the CSV with the wall column blanked
(it is the real clock). Never run it to "fix" a failing comparison: that would hide a change.
"""
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE.parents[1] / "tests"))
import test_capture as tc  # noqa: E402

SCENARIOS = {
    "warm_idle_fusion": dict(name="warm_idle", secs=30, supported=tc.FUSION, sc=lambda t: {}),
    "warm_idle_narrowband": dict(name="warm_idle", secs=30, supported=tc.NARROWBAND, sc=lambda t: {}),
    "drive_fusion_codes": dict(name="test_drive_1200", secs=150, supported=tc.FUSION,
                               sc=lambda t: ({"mil": True, "count": 1, "stored": ["P0301"],
                                              "pending": ["P0301", "7E9:U0100"]} if t >= 60 else {})),
    "drive_six_both": dict(name="test_drive_1200", secs=45, supported=tc.SIX_BOTH, sc=lambda t: {}),
}


def blank_wall(text):
    lines = text.splitlines()
    head = lines[0].split(",")
    i = head.index("wall")
    out = [lines[0]]
    for ln in lines[1:]:
        c = ln.split(",")
        c[i] = ""
        out.append(",".join(c))
    return out


def record(s, extra_argv=(), vdir=None):
    """(sent, csv lines with wall blanked, capture new_codes) for one scenario."""
    with tempfile.TemporaryDirectory() as d:
        d = vdir or d
        log, car = tc.run_drive(d, s["sc"], secs=s["secs"], name=s["name"], supported=s["supported"],
                                **({"extra": list(extra_argv)} if extra_argv else {}))
        caps = [c.get("new_codes") for c in tc.caps(log)]
        return car.sent, blank_wall(log.read_text(encoding="utf-8")), caps


if __name__ == "__main__":
    out = {}
    for k, s in SCENARIOS.items():
        sent, rows, caps = record(s)
        out[k] = {"sent": sent, "csv": rows, "captures": caps}
    (HERE / "golden_off.json").write_text(json.dumps(out, separators=(",", ":")) + "\n", encoding="utf-8")
    print({k: (len(v["sent"]), len(v["csv"])) for k, v in out.items()})
