"""Build 2026-12-02_warm_idle_2500_enhanced.csv: lean_check's test B fixture (bank1_leak.csv) with the Ford
--enhanced columns (#82) appended the way obd_log writes them: read every 4th row, forward-filled, and blank
(unknown) after a failed read until the next good one (rows 40-47: tft_C; rows 80-87: every enhanced column).

  .venv/bin/python tests/fixtures/obd_log/make_enhanced_fixture.py
"""
import csv
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "lean_check" / "bank1_leak.csv"
OUT = HERE / "2026-12-02_warm_idle_2500_enhanced.csv"
COLS = ["misf_c1", "misf_c2", "misf_c3", "misf_c4", "misf_c5", "misf_c6", "misf_events", "tft_C", "cht_C",
        "knock1", "knock2", "purge22_pct"]


def values(i):
    k = i // 4
    return {"misf_c1": 0.015625, "misf_c2": -0.015625, "misf_c3": 0.0, "misf_c4": 0.03125,
            "misf_c5": -0.109375, "misf_c6": 0.0, "misf_events": k % 3, "tft_C": 60 + k * 0.0625,
            "cht_C": 97.296875, "knock1": 512 + k, "knock2": 498, "purge22_pct": 11.682129}


rows = list(csv.DictReader(SRC.open(newline="", encoding="utf-8")))
head = list(rows[0].keys()) + COLS
with OUT.open("w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=head)
    w.writeheader()
    last = {}
    for i, r in enumerate(rows):
        if i % 4 == 0:
            v = values(i)
            if 40 <= i < 48:
                v["tft_C"] = None
            if 80 <= i < 88:
                v = {c: None for c in COLS}
            for c, x in v.items():
                if x is None:
                    last.pop(c, None)
                else:
                    last[c] = x
        w.writerow({**r, **last})
print(OUT, len(rows))
