# misfire reference

Supports `SKILL.md`. `tools/misfire.py` applies the numbers marked *; if this file and the tool disagree, fix one of them.

## Mode 06 misfire data
| MID | What | TIDs |
|---|---|---|
| 0xA1 | Misfire monitor, general (manufacturer TIDs: totals, catalyst temperature) | maker-defined |
| 0xA2 + n−1 | Cylinder n (0xA2 = cylinder 1 … 0xAD = cylinder 12) | **0x0B** average count over the last 10 drives, **0x0C** count on the last/current drive |
- Limits are 0–65535 on most cars, so PASS/FAIL means nothing here. Read the counts.
- Counts update once per drive. Scan after the drive, key on, engine off. A clear zeroes them.
- No 0xA2+ rows = the car doesn't report per-cylinder counts in Mode 06. Codes are then the only standard OBD evidence. Live per-cylinder data: on a car whose make profile lists it (`./diag <v> module info`; the Ford profile has "Misfire events, latest cycle" and "Misfire acceleration, cylinder 1–6"), read it with `./diag <v> module read`; otherwise it needs OEM software (Mode 22, e.g. FORScan).

## Verdict rules (`misfire check`)
- **Floor*:** a cylinder counts at 5+ misfires on the last drive, or 2+ on the 10-drive average. The last drive is used when any cylinder reaches its floor, else the average.
- **Share*:** a cylinder is flagged when it also has at least half the worst cylinder's count.
- 1 flagged = `single`, 2 = `few`, 3+ = `spread`.
- `misfires_ruled_out` is true only for `none` (no codes, counts under the floor) and `no_data` (no per-cylinder counts on this car, no codes; confidence low). **Both need Mode 06 rows in the scan and `MISFIRE_MONITORING` = complete.** Codes cleared recently (`clear_check`'s fail thresholds: few miles or warm-ups since the clear; the numbers live only in `tools/clear_check.py`) → `recently_cleared`, false: right after a clear the monitor can read complete with every count at 0. MID 0xA2+ rows with no TID 0x0B/0x0C value count as no per-cylinder data. Otherwise: `monitor_incomplete` (monitor incomplete) or `unknown` (Mode 06 empty, or the monitor missing / not_supported), both false. Stored, pending or permanent P0300–P0316 keep it false.
- `recently_cleared` fires only at `clear_check`'s `fail` level. A `warn` clear (fairly recent) can still give `none`, so `/catalyst` should run `clear_check` itself and treat a `warn` with caution.

## JSON for other skills (`misfire check --json`, schema 1)
`{"schema": 1, "tool": "misfire", "scan", "taken_at", "verdict", "misfires_ruled_out", "ruled_out_basis", "confidence", "basis", "worst_cylinders", "cylinders": [{"cylinder", "current", "avg10", "flagged"}], "codes", "code_cylinders", "monitor", "summary", "next", "route"}`.
`/catalyst` reads `misfires_ruled_out`: don't judge a converter while it's false.

## Swap plan (`misfire_swap.json`)
`{"schema": 1, "created", "cylinder", "before_scan", "basis", "coil_type", "before_flagged", "before_counts": {"2": {"current", "avg10"}}, "moves": {"coil": 1, "plug": 3}, "layout": {"banks", "source"}, "steps": [{"n", "text", "cue"}], "results": [verdict…]}`.
Each part goes to a different cylinder, so one drive separates them. Targets*: same bank, nearest position, never a misfiring cylinder or one with its own misfire code (P0301–P0312); other bank only when the bank runs out. If no clean cylinder is left it stops and asks for `--coil-to`/`--plug-to` or fewer `--parts`. A `--<part>-to` equal to the cylinder under test is refused.
After-swap verdict* (`misfire verdict`, last-drive counts):
- **Spread** is a whole-engine call: `misfire check` on the after scan says `spread` (3+ cylinders). Never worked out from a subgroup.
- Otherwise each cylinder in the swap is judged against **its own before count**. Old cylinder **quiet**: under the floor (5), or dropped to 20% or less of its before count (40 → 6 is quiet). **Held**: kept half or more. A destination is **hit**: at least floor + its before count, and at least twice it. Hits under half the strongest hit are dropped (the same share rule as `misfire check`). A hit is **strong** at half the old cylinder's before count or more (never when the plan was built on the 10-drive average or the old cylinder's before count was under the floor: then every hit asks for a confirming drive); 2+ hits with none strong are noise (counted as no hits: 41 then 5 → one hit; 6 and 5 after 40 → none).
- Ladder: 2+ destinations hit → `both_moved` (both parts, or a shared cause). Quiet + 1 hit → that part; if that hit isn't strong (6 counts where there were 40), `confirm: true` and the wording says drive once more and re-scan before buying. Quiet + none → `gone` (`other` when a cylinder outside the swap newly misfires). Not quiet + 1 hit → `mixed` if held, else `partly`. Not quiet + none → `stayed`.
- Cylinders flagged before the swap that weren't part of it (`before_flagged`) take no part in any of this. They're listed as `still_misfiring` (unchanged: they need their own swap test).
- Some ECUs reset the TID 0x0C current-drive count at a new key cycle, so a `gone` result after the re-scan should be confirmed with a second drive.
Coil type*: `cop` and `unknown` move coil + plug (unknown never claims coil-on-plug); `waste` and `distributor` move plug + plug wire and refuse a coil swap. The re-scan step names the vehicle (`./diag <slug> obd_tool scan`).

## Codes
| Code | Meaning | First move |
|---|---|---|
| P0300 | Random / multiple misfire | `misfire check`: spread → `/lean-vacuum`; one cylinder hiding behind it → swap |
| P0301–P0312 | Misfire, cylinder n | swap test on n |
| P0313 | Misfire with low fuel | fill the tank, re-check |
| P0314 | Single-cylinder misfire, cylinder not named | `misfire check` names it |
| P0316 | Misfire on startup (first 1,000 revs) | `/cold-start` |

## Which part, cheapest check first
1. **Coil** (coil-on-plug): swap. Look for a cracked boot or carbon tracking.
2. **Plug**: swap; read it. Oily = rings/valve seals; fuel-wet = not firing or flooding; white/blistered = lean or too hot; cracked insulator.
3. **Injector**: swap if it's on top of the engine. Under the intake: a mechanic's stethoscope (or a long screwdriver to the ear) at idle, compare with its neighbors; a noid light (loaner) checks the driver signal. A clogged injector often shows its bank's trims leaner.
4. **Compression** (below).
Waste-spark packs fire two cylinders from one coil (companions, e.g. 1/4 and 2/3 on many 4-cylinders): two misfiring companions point to the pack.

## Compression
Needs a screw-in compression gauge (loaner from AutoZone, O'Reilly or Advance; or about $30–40). Shop: about $100–150.
1. Engine warm, then off. Fuel pump fuse (or relay) and the coil connectors out.
2. All plugs out. Gauge in cylinder 1. Throttle pedal to the floor.
3. Crank 4–5 compression strokes; write down the reading. Repeat for every cylinder.
4. Healthy: all within about 10–15% of each other (most engines 130–190 psi; the spec matters less than the spread).
5. One low → a teaspoon of oil in that cylinder, retest. Rises = rings. Stays = valve or head gasket → leak-down test (shop). Two neighbors low = head gasket.

## Worked case: 2012 Fusion 3.0 V6 (examples/2012-ford-fusion)
- Bank 1 = rear (1–3, under the intake), bank 2 = front (4–6). Oct 2026: P0300/P0316 with cylinder 2 suspected.
- Oct 20 swap: cylinder 2's plug to 4, its coil to 5 (front bank, easy reach; with the tool: `misfire swap --cyl 2 --plug-to 4 --coil-to 5`). The misfire didn't follow either: plug and coil ruled out.
- The real cause was a shared vacuum leak (+44% trim at idle, MAP sensor missing its bolt, then an intake corner bolt). Once it was fixed, Mode 06 read 0 on all six cylinders (Nov 28, Dec 1: `misfire check` = `none`, ruled out). Lesson: a misfire that ignores the swap on a lean engine is often the mixture, so check trims before the injector and compression steps.
