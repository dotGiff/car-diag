#!/usr/bin/env python3
"""SYNTHETIC misfire fixtures: small scan JSONs built from the 2012 Fusion's real 2026-12-01 scan.

No logged car has misfire counts yet (the Fusion read 0 on every cylinder), so the counts and codes here are
made up; the record shape, the Mode 06 rows (MIDs 0xA1-0xA7, TIDs 0x0B/0x0C) and the bank layout are the
Fusion's. Only misfire Mode 06 rows, codes and readiness are kept.
Re-run to regenerate (deterministic): python tests/fixtures/misfire/make_fixtures.py

  one_cylinder/   cylinder 2 misfiring (P0302), then after a coil 2<->1 / plug 2<->3 swap the misfire is on
                  cylinder 1 (coil verdict)
  stayed/         same before scan; after the swap the misfire is still on cylinder 2 (stayed verdict)
  spread/         P0300 with counts on cylinders 1, 3, 4 and 6 (lean path)
  few/            cylinders 2 and 4 misfiring; after a swap on cylinder 2 only cylinder 4 is left (unchanged)
  recently_cleared/  codes cleared minutes ago: monitor complete, counts 0, since_clear 0 km / 0 warm-ups / 1 min
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SRC = ROOT / "examples" / "2012-ford-fusion" / "scans" / "scan_2026-12-01_1714.json"
PROFILE = """# Synthetic test car (misfire fixtures)

## Engine facts
- **Bank 1 = rear bank (cylinders 1–3, firewall side). Bank 2 = front bank (cylinders 4–6, radiator side).**
"""


def scan(stamp, counts, codes, since_clear=None):
    """counts {cyl: (avg10, current)}; codes {"stored": [...], "pending": [...], "permanent": [...]}."""
    base = json.loads(SRC.read_text(encoding="utf-8"))
    rec = {k: base[k] for k in ("schema", "protocol", "ignition", "readiness")}
    rec.update(source="obd_tool", file=f"scan_{stamp}", taken_at=f"{stamp[:10]}T{stamp[11:13]}:{stamp[13:]}",
               vin=None, vin_last6=None, mil=bool(codes.get("stored")),
               codes={k: codes.get(k, []) for k in ("stored", "pending", "permanent")})
    rows = []
    for r in base["mode06"]:
        if not (0xA1 <= (r["mid"] or 0) <= 0xAD):
            continue
        r = dict(r)
        c = r.get("cylinder")
        if c in counts and r["tid"] in (0x0B, 0x0C):
            r["value"] = float(counts[c][0 if r["tid"] == 0x0B else 1])
        rows.append(r)
    rec["mode06"] = rows
    if since_clear:
        rec["since_clear"] = since_clear
    return rec


def write(case, recs):
    d = HERE / case
    (d / "scans").mkdir(parents=True, exist_ok=True)
    (d / "profile.md").write_text(PROFILE, encoding="utf-8")
    for rec in recs:
        (d / "scans" / f"{rec['file']}.json").write_text(json.dumps(rec, indent=1) + "\n", encoding="utf-8")


BEFORE = scan("2026-12-05_0900", {2: (22, 48)}, {"stored": ["P0302"], "pending": ["P0302"]})
write("one_cylinder", [BEFORE, scan("2026-12-05_1130", {1: (3, 41), 2: (20, 1)},
                                    {"stored": ["P0302"], "pending": ["P0301"]})])
write("stayed", [BEFORE, scan("2026-12-05_1130", {2: (24, 52), 1: (0, 1)},
                              {"stored": ["P0302"], "pending": ["P0302"]})])
write("spread", [scan("2026-12-06_0800", {1: (6, 14), 3: (5, 11), 4: (7, 16), 6: (4, 9), 2: (0, 2)},
                      {"stored": ["P0300"], "pending": ["P0300"]})])
write("few", [scan("2026-12-07_0900", {2: (18, 40), 4: (14, 30)}, {"stored": ["P0300"], "pending": ["P0302", "P0304"]}),
              scan("2026-12-07_1130", {2: (16, 1), 4: (15, 30)}, {"stored": ["P0300"], "pending": ["P0304"]})])
write("recently_cleared", [scan("2026-12-08_0900", {}, {}, {"distance_km": 0.0, "warmups": 0, "minutes": 1.0})])
