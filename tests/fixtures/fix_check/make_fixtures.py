#!/usr/bin/env python3
"""Build the fix_check fixtures. Run: python tests/fixtures/fix_check/make_fixtures.py

The "before" scan is the real Fusion scan of 2026-12-01 17:14 (examples/), trimmed to the PCM and the evap and
catalyst Mode 06 rows. Everything after it is SYNTHETIC (the Fusion has no scan after its clear): a pretend
evap repair (filler neck) recorded on 2026-12-02 at 162,300 mi, codes cleared at the repair, then:
  held/       2026-12-06: evap monitor complete, evap Mode 06 passing, P0455/P0457 gone; permanent P0455 still
              there (needs another passing drive); P0430 back (the catalyst was never fixed: not a target)
  not_held/   2026-12-04: P0457 back as pending after 2 warm-ups, evap monitor still incomplete
  waiting/    2026-12-03: no codes, evap monitor incomplete, evap Mode 06 NOT RUN (1 warm-up since the clear)
  split_pass/ 2026-12-06: the real Fusion split-limit 0x3A rows at -2,400 Pa (vacuum reached), evap complete
  split_fail/ same, at -519 Pa (the Fusion's real failing value): the 0.090" test failed after the repair
"""
import copy
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
FUSION = HERE.parents[2] / "examples" / "2012-ford-fusion" / "scans" / "scan_2026-12-01_1714.json"
KEEP_MIDS = {0x21, 0x22, 0x3A, 0x3C, 0x3D}


def trim(rec):
    r = copy.deepcopy(rec)
    r["mode06"] = [m for m in r["mode06"] if m["mid"] in KEEP_MIDS]
    r["pids"] = {}
    r["raw_dtc"] = {}
    return r


def evap_rows(rows, state):
    for m in rows:
        if not 0x39 <= m["mid"] <= 0x3D:
            continue
        if state == "keep":  # leave the real rows as they are
            continue
        if state == "pass":  # a sealed system: pulls well past the gross-leak limit, every test ran and passed
            m.update(value=-2400.0 if m["units"] == "pascal" else 1.0, min=-8192.0, max=8191.75, status="PASS")
        else:
            m.update(value=0.0, min=0.0, max=0.0, status="NOT RUN")


def after(base, stamp, warmups, km, stored, pending, permanent, evap_ready, evap_m06):
    r = copy.deepcopy(base)
    r["file"] = f"scan_{stamp}"
    r["taken_at"] = f"{stamp[:10]}T{stamp[11:13]}:{stamp[13:15]}"
    r["source"] = "synthetic"
    r["codes"] = {"stored": stored, "pending": pending, "permanent": permanent}
    r["ecus"] = {"PCM": {"header": "7E8", **r["codes"]}}
    r["mil"] = bool(stored)
    r["dtc_count"] = len(stored)
    r["since_clear"] = {"distance_km": km, "warmups": warmups, "minutes": None}
    r["mil_on"] = {"distance_km": 5.0 if stored else 0.0, "minutes": None}
    r["readiness"]["EVAPORATIVE_SYSTEM_MONITORING"] = evap_ready
    evap_rows(r["mode06"], evap_m06)
    return r


def write(dirname, scans, fix):
    d = HERE / dirname / "scans"
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob("*.json"):
        old.unlink()
    for s in scans:
        (d / f"{s['file']}.json").write_text(json.dumps(s, indent=1) + "\n")
    (HERE / dirname / "fixes.json").write_text(json.dumps({"schema": 1, "fixes": [fix]}, indent=1) + "\n")


def main():
    base = trim(json.loads(FUSION.read_text()))
    fix = {"id": "2026-12-02_1", "date": "2026-12-02", "odometer": 162300, "work": "Replaced filler neck (synthetic)",
           "codes": ["P0455", "P0457"], "baseline_scan": base["file"], "cleared": True, "cleared_at": None,
           "parts_cost": 0.0, "created_at": "2026-12-02T10:00:00", "status": "open", "checks": []}
    write("held", [base, after(base, "2026-12-06_0800", 6, 180.0, ["P0430"], ["P0430"], ["P0430", "P0455"],
                               "complete", "pass")], fix)
    write("not_held", [base, after(base, "2026-12-04_0800", 2, 40.0, [], ["P0457"], ["P0455", "P0430", "P0457"],
                                   "incomplete", "not_run")], fix)
    write("waiting", [base, after(base, "2026-12-03_0800", 1, 15.0, [], [], ["P0455", "P0430", "P0457"],
                                  "incomplete", "not_run")], fix)
    # The Fusion's real 0x3A rows: one test reported as two rows with complementary limits ([-1992.5, 8191.75]
    # and [-8192, -1992.5]) plus an all-zero row. Only the value changes; each row's status is recomputed the way
    # scan_data does, so one of the pair always reads FAIL. Passing = vacuum reached: -2,400 Pa (pass), -519 (fail).
    for name, value in (("split_pass", -2400.0), ("split_fail", -519.0)):
        r = after(base, "2026-12-06_0800", 6, 180.0, [], [], ["P0430", "P0455", "P0457"], "complete", "keep")
        for m in r["mode06"]:
            if m["mid"] == 0x3A and m["status"] != "NOT RUN":
                m["value"] = value
                m["status"] = "PASS" if m["min"] <= value <= m["max"] else "FAIL"
        write(name, [base, r], fix)


if __name__ == "__main__":
    main()
