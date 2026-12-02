# evap-leak reference case: 2012 Ford Fusion SE 3.0 V6 (P0455 / P0457)

Status at 2026-12-01: **leak location NOT found yet.** This case shows how the data was read and what's still untested, not a solved fix.
Sources: `.claude/handoffs/2026-12-01_evap-leak.md`, `examples/2012-ford-fusion/profile.md`, scans `scan_2026-11-28_1127.md` and `scan_2026-12-01_1714.md`.

## Facts
- Capless "Easy Fuel" filler (Ford funnel cleaning: in and out ~10 times, wipe the flap, no lubricants).
- Bought with an evap leak, stalling and codes cleared by the seller.
- Oct: **purge valve stuck open** (P2196 rich, low-RPM stalling) → replaced, stalling stopped. Purge quick-connect and purge valve connector were missing locking clips → repaired. The fitting was **Ford dealer-only** and a related hose **discontinued**: two wasted trips to NAPA/O'Reilly.
- Nov 6 (BlueDriver): confirmed + pending P0457; permanent P0455, P0457.
- Nov 28 / Dec 1 (OBDLink): P0457 confirmed + pending; evap the **only incomplete monitor**.

## The numbers
| Item | Value | Reading |
|---|---|---|
| Mode 06 0.090" (MID 0x3A) | −522 Pa (11-28), −519 Pa (12-01); must reach −1,992.5 Pa | Pulled only ~¼ of the needed vacuum: big leak or not sealing (vent/filler) |
| Mode 06 0.020" (MID 0x3C) | all zeros | Not run; not a pass |
| Purge cmd (0x2E) | 0–97% | Purge commanded normally |
| Tank pressure (0x32) during purge | −464 Pa (11-28), −378 Pa (12-01) | Purge valve flows; some vacuum reaches the tank side |
| Fuel level (0x2F) | 78–86% (11-28, **too full**), 36–46% (12-01, in range) | 11-28 drive couldn't count for the monitor |

`evap_check` on this data (expected output): `scan` → 0.090" FAIL, "reached 26% of the vacuum it needs"; `log` (12-01) → 12 purge windows, 32 min, tank down to −378 Pa, verdict "big leak downstream"; `monitor` → incomplete, cleared 12-01 after the last scan, 0.090" re-ran between scans (−522 → −519 Pa) and failed again.

## What was done, and what it proved
- Nov 28: spray/wiggle at the purge quick-connect (intake side) and purge valve hose ends. Hits were spray drift onto the brake booster port (an **intake** vacuum leak). **This tested nothing on the evap sealing side.** Lesson: `leak_hunt` doesn't find evap leaks.
- Dec 1: codes cleared at the owner's request **without a repair**. Permanent P0455/P0457 stay until the evap monitor passes; the clear restarted the wait.

## Planned order (untested as of 2026-12-01)
1. Capless filler cleaning (free, 2 min). Unknown whether it was ever done: ask first.
2. Let the monitor re-run: 6+ h cold soak, tank ¼–¾, normal drive; re-scan MID 0x3A/0x3C and look for pending P0455/P0457.
3. Still failing → shop smoke test (~$100–150), intake + evap in one visit. Alternative: capless filler neck (~$70–200).
4. Never checked: purge line between the purge valve and the canister; canister, vent valve and lines at the tank (needs ramps/stands). Vent valve is a common Ford suspect in general, **not verified for this car**.
