# catalyst reference

Supports `SKILL.md`. `tools/cat_check.py` applies the numbers marked *; if this file and the tool disagree, fix one of them. CLAUDE.md "Analysis rules" is the source of truth.

## Mode 06 catalyst tests
| MID | Bank | Read |
|---|---|---|
| 0x21 | 1 | lower is better; FAIL over the limit (the Fusion's limit: 0.449) |
| 0x22 | 2 | |
| 0x23 / 0x24 | 3 / 4 | rare |
- Pass/fail comes from `scan_data.mode06_tests(rec)` on the newest scan, never raw rows.
- The trend comes from `./diag run trend $D --json` (measures `mode06:0x21:0` … `mode06:0x24:0`): every reading with its date (scans plus `history.csv`), headroom to the limit, and `worse` / `steady` / `better`. One trend row per bank*: the measure of the test the newest scan's gate result picked; the `% of the limit` shows only when that trend has a limit.
- **Weak*:** a pass at 80% of the limit or more.
- Zeros on a test right after a clear = not run yet, not a pass.

## O2 switching at steady cruise
A healthy converter stores oxygen and smooths out the upstream swings, so the downstream sensor sits fairly steady at 0.6–0.8 V. A worn one passes the swings through: the downstream sensor starts switching like the upstream one.
- **Window*:** 45–75 mph, coolant 70 °C or more, closed loop (PID 03 = 2 when logged), no fuel cut (wideband λ over 1.3) and no enrichment (commanded λ under 0.98). Slow PIDs are forward-filled first. Runs of such rows with no gap over 5 s; runs under 20 s dropped. Needs 2+ min in total.
- **Crossings*:** narrowband sensors (downstream, and upstream on cars without wideband): 0.45 V with a ±0.05 V dead band (it has to go from under 0.40 V to over 0.50 V). Wideband upstream: λ 1.00 ± 0.01. The dead band keeps sensor noise out of the count.
- **Ratio*** = downstream / upstream crossings (needs 10+ upstream): under 0.40 `ok`, 0.40–0.75 `weak`, 0.75+ `not_storing`.
- **Stuck low*:** downstream under 0.1 V for 60%+ of the cruise = the sensor, or an exhaust leak ahead of it. Not a converter verdict. (The Fusion's bank 1 downstream sensor read 0.01–0.04 V for months before it came back.)
- **Banks compared*:** one bank's downstream switching 2× the other's or more (and 5+ per minute) is named.
- No upstream column (a narrowband car logged before `obd_log` read PIDs 0x14/0x18) → `no_upstream`: banks compared only.
- The counts differ from the profile's older counts (no dead band, every cruise row): compare ratios, not raw counts.

## Bank verdict*
| Verdict | When |
|---|---|
| `failing` | Mode 06 FAIL on the newest scan; or O2 `not_storing` with a catalyst code or no Mode 06 result |
| `weak` | Mode 06 at 80%+ of its limit; O2 `weak`; O2 `not_storing` while Mode 06 passes (they disagree: drive and rescan); or a catalyst code with no other evidence |
| `ok` | Mode 06 passes under 80%, or O2 `ok`, and nothing worse |
| `unknown` | no Mode 06 and no O2 data |

## Gate*
| Check | Clear when | Else |
|---|---|---|
| Misfire (`misfire.analyse()` on the newest scan) | `misfires_ruled_out` true (Mode 06 answered, misfire monitor complete, no recent clear) **and** per-cylinder counts exist (verdict `no_data` blocks) and all read 0 | `/misfire` (spread → `/lean-vacuum`) |
| Recent clear (`clear_check --json`) | not `warn` | `warn` = caution only: rescan after a few drives |
| Lean (`lean_check.analyse_trims()`, newest `*2500*` log, or `--test-b LOG`; the name must carry `YYYY-MM-DD_HHMM_`, or a date plus a wall-clock first row, else blocked; also blocked by P0171/P0174 → `/lean-vacuum` or P0172/P0175 → `/check-engine` on the newest scan) | `lean` false, pattern `normal`, confidence not `low` | `/lean-vacuum`; `rich` → `/check-engine` (rich mixture overheats and fouls converters); no test B → run it |
| Repeat fail (only for the converter line) | that bank's catalyst MID failed in 2+ separate monitor runs at or after test B's start (`converter_gate.catalyst_fails`): a fail counts only when it can be shown to be new: its value differs from the result before it (the last scan before test B, then the previous scan), or the codes were cleared after test B and after the previous scan, shown only by a since-clear counter (warm-ups or distance) dropping between two scans that are both after test B, since a clear resets Mode 06. Since-clear minutes (PID 0x4E) are engine run time, not clock time, so they never prove a clear came after test B. A first fail with nothing earlier to compare is only the baseline (it may be left over from before the fix), so with no scan from before test B it takes three fail scans, each with a new value; the same value again is the old result, whatever the day or warm-up count | `NOT YET`: 2+ warm drives on separate days, rescan each |
Order: misfire first, then lean; spread misfire → lean first. All of it is `tools/converter_gate.py`, shared with `parts gate`, so `/catalyst` and `/parts` give the same open/blocked answer (`tests/test_cat_check.py` `AgreesWithParts`).

## Converter location and part
From profile.md: the `Bank N = ...` line (which bank is front/rear) and the engine-facts line that mentions the converter with a place word (manifold, underbody, downpipe, front pipe, Y-pipe). A profile line that says "dealer" or "aftermarket" wins over the generic note.
- **Manifold converter** (built into the exhaust manifold): the part is the manifold. OEM usually dealer-only; aftermarket direct-fit often exists. Studs and heat shields seize: often a shop job.
- **Underbody**: aftermarket direct-fit is common at parts stores; OEM usually dealer-only.
- EPA-approved in most states; CARB-approved in CARB states.
- Part lookup goes through `/parts`.

## Worked case: 2012 Ford Fusion 3.0 V6 (examples/2012-ford-fusion)
`./diag run cat_check examples/2012-ford-fusion`:
- P0430 stored, pending and permanent (scan 2026-12-01 17:14, before the owner's clear).
- Mode 06 bank 2 (0x22): 0.547 vs limit 0.449 = 122% of the limit, FAIL. Trend worse: 0.379 (Oct 24, BlueDriver) → 0.453 → 0.578 → 0.547. Bank 1 (0x21): 0.121, 27% of the limit, steady.
- O2 at steady cruise (test drive, 21.8 min): bank 1 ratio 0.13 (ok), bank 2 0.83 (not storing). Bank 2's downstream switches 3.6× as often as bank 1's. The Nov 28 cruise log agrees (0.20 vs 1.40).
- Gate: misfires ruled out (0 counts, monitor complete). Lean: **vacuum_leak** (test B Nov 28: idle +24/+30%, 2,500 +2/+2%).
- **Converter: NOT YET.** Fix the vacuum leak first: `/lean-vacuum` (two confirmed leaks on the upper intake: the broken captive bolt corner and the brake booster port).
- Once clear: bank 2 is the front bank (cylinders 4–6, radiator side), and its converter is built into the exhaust manifold, so the part is the front manifold. OEM is a dealer part; the owner's state doesn't require CARB parts.
