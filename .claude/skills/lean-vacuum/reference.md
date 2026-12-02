# lean-vacuum reference

Supports `SKILL.md`. CLAUDE.md "Analysis rules" is the source of truth; if this file disagrees, CLAUDE.md wins: fix this file.

## Thresholds (`tools/lean_check.py`)
| What | Value | Why |
|---|---|---|
| Lean | total trim (STFT + LTFT) above +15%, or wideband λ above 1.05 (even with small trims: `lambda_only_lean`) | CLAUDE.md: significant lean correction; λ > 1.05 = really lean. λ from closed-loop rows only when `fuel_sys` is logged; commanded λ (`cmd_lambda`) off 1.00 ± 0.03 skipped |
| Normal | within ±10% | |
| Borderline | +10 to +15% or λ 1.03–1.05 at idle or 2,500, nothing past the lean line; or banks' λ 0.05+ apart with nothing else wrong | not a verdict (low confidence, `lean` null): re-test warm |
| Warm enough | coolant ≥ 80 °C at idle | colder → inconclusive: cold enrichment hides lean running |
| Rich | below −10%, or λ below 0.97, at idle or at 2,500 | |
| One bank | banks 10+ points apart at idle (or λ 0.05 apart with close trims) | bank-specific cause |
| Vacuum leak | lean at idle, ≤ +10% at 2,500 and 10+ points better | unmetered air matters most at low airflow |
| Fuel or MAF | still above +15% at 2,500 (same line as idle) | the shortfall grows with airflow |
| Pinned | STFT ≥ +45% | can't move further: judge by λ (> 1.05 = really lean) |
| Spray hit (wideband) | λ 0.035+ below its baseline for 2+ rows | leak_hunt's own threshold |
| Spray hit (no wideband) | STFT 8+ points below its baseline for 2+ rows | |
| Airflow jump | MAF 20%+ off its 20 s median | fan or idle-up cycle, throttle: rows skipped, plus 3 s to settle |
| Grades | small < 1.5×, clear 1.5–2.5×, strong ≥ 2.5× the threshold | small hits only count when the short-term trim also fell (the controller answered) |
| Trim recovery | after a λ ≤ 0.5 dropout, an STFT reset to 0, 1.5 s+ without an STFT reading, or (no wideband) a fan/idle-up cycle | the trim restarts away from its level and drifts back over ~10–15 s, which looks like a spray: the bank sits out until λ and STFT are back within half a threshold of (or cross) their earlier baseline, max 30 s |
| Recovery, not spray (wideband) | λ falls while an unpinned STFT rises 2+ points | dropped (taped log 14:55:21) |
| Marks | one event per mark | a hit after the mark first; the 30 s "written late" fallback only takes hits no other mark claimed (aim-away sprays stay honest) |
| Level shift | a "drop" lasting over 12 s (λ) or 30 s (STFT, which pulls down and decays back over ~10–15 s), timed from when it first went under the threshold | the level moved, not a spray: baseline restarts, and a mark inside that window reads MASKED (spray again), never "no response" |
| Repeat spray | the trim comes back from its deepest point, then drops again, each by a full threshold and by at least twice the bank's normal swing at rest (10th–90th percentile) | a second event, even while the trim is still below its baseline (repeats 8–10 s apart). A trim that hunts slowly and wide (±5 every 6 s or slower) can't show a repeat that close: the mark reads MASKED (`inside_hit`); wait ~20 s between sprays |
Baselines are the median of the last 15 s of usable rows. Rows within 25 s after a hit stay out of it, because the trim overshoots lean while it recovers.
Blank cells: `trims` shows a bank `n/a` with a note when it has no STFT at idle, in the hold or on one idle side (wideband dropouts blank it); `spray` doesn't forward-fill trims or λ, so a blank STFT cell starts a recovery. Row and mark times keep counting past midnight.

## Test B timing
`obd_log warm_idle_2500 330`: 0–120 s idle, PRESS at 120 s ("Hold 2,500"), LET GO at 180 s, idle to 330 s. Confirm the hold from the log (`./diag $V tail "logs/*warm_idle_2500*.csv"`: rpm 2,300–2,700). `lean_check trims` trims 5 s off each phase edge and needs 10+ rows between 1,900 and 3,300 RPM while parked.
No 2,500 hold but a drive log with 30+ rows at 60 km/h (37 mph) or more → it uses the cruise as the load phase. Good enough for /catalyst; test B is still the cleaner test.

## Where to spray (closest to the scope first)
Look up this engine's layout before the test and list the spots in the profile. Typical order:
| Scope | Spots |
|---|---|
| Both banks / one-bank engine | Intake boot between MAF and throttle body (cracks, clamps) · throttle body gasket · upper intake (plenum) gasket seams and its bolts · PCV valve, hose and grommet · brake booster hose, check valve and its port on the intake · MAP sensor seal and bolt · purge line at the intake · small vacuum lines (HVAC, fuel pressure regulator on older cars) · EGR valve gasket · oil filler cap and dipstick seal (PCV side) |
| One bank | That bank's lower intake (runner) gasket · injector O-rings on that bank · vacuum ports on that side · then an **exhaust** leak ahead of that bank's upstream O2 (below) |
Spots under the plenum (PCV on many V6s) can't be sprayed: list them as "not tested" and inspect them when the intake comes off.

## Not a vacuum leak
- **Exhaust leak ahead of the upstream O2 sensor:** outside air is pulled in on exhaust pulses, the sensor reads lean and the computer adds fuel. Spray won't find it. Look for soot at the manifold joints, a tick on a cold start that fades as it warms (`/cold-start`), or a cracked manifold. Usually one bank.
- **Fuel delivery:** lean at 2,500 and worse under load. Fuel pressure needs a gauge (parts-store loaner) or a shop. Some cars report rail pressure (PID 0x22/0x23; `/check-engine` reference §RAW).
- **MAF under-reading:** lean everywhere, MAF g/s low for the engine (`/check-engine` reference §MAF). MAF cleaner spray (not carb cleaner) on the sensor wire, key off, let it dry fully.

## Spray drift (why one hit isn't proof)
Cleaner vapor spreads and gets pulled toward the nearest leak. A "hit" at one spot can come from a joint a few inches away.
1. **Repeat:** same spot, same burst. No second hit → it was a fluke or a fan cycle.
2. **Aim away:** neighbors within a hand's width, one at a time, nozzle pointed away from the suspect. The strongest response wins.
3. **Press/wiggle:** no spray. Press the joint or wiggle the hose for 15–20 s while logging; the trims drop if pressing seals it. A hand often can't seal a gasket (the Fusion bolt corner didn't respond to pressing).
4. **Tape/cap and re-spray:** tape seals the hose joint from outside. If it still hits, the air gets in somewhere the tape doesn't cover (a cracked port or the gasket under it).
5. **Distance:** two hits more than ~25 cm (10 in) apart are two leaks, not drift.
Write each check in the spray table with its result.

## Narrowband or one-bank cars (no leak_hunt)
`leak_hunt` needs wideband λ and short-term trim on both banks. Everything else:
1. Background: `./diag $V obd_log spray_hunt 1200` (~2 rows/s; STFT, MAF and RPM every row).
2. For each spot: `./diag $V cue "Spray <spot> now"`, then `./diag $V lean_check mark "<spot>"` right after.
3. 10–15 s later: `./diag run lean_check spray $D`. It lines each mark up with the log: HIT (grade, STFT before → after), no response, or MASKED (an airflow jump covered more than 20% of the 15 s after the mark: spray again).
4. A pinned STFT (near +50%) can't rise and barely falls: a real hit may show only on the other bank, or not at all (Fusion bolt corner without λ: no hit; booster without λ: the 2 strong sprays, not the smaller hose-top dip). Dips right after a fan cycle are the trim climbing back, and are skipped. Repeat the spray on a spot whose mark shows no response, and wait out fan cycles.
Marks are `HH:MM:SS label` lines; `--marks FILE` reads another file. Hand-written marks may be late: a hit up to 30 s before a mark still counts, flagged "mark written late?".

## Worked case: 2012 Ford Fusion SE 3.0 V6 (2026-11-28)
Files in `examples/2012-ford-fusion/`: `logs/2026-11-28_warm_idle_2500.csv`, the `*leak_hunt*` logs, `logs/2026-11-28_press_test_marks.txt`, `reports/2026-11-28_report.md`.
- **Test B** (`lean_check trims`): `vacuum_leak`, `both_banks`, high. Idle B1 +24%, B2 +30% → 2,500 B1 +2%, B2 +2%; λ 1.00 both; idle MAP 30 kPa (good vacuum). B1 short-term trim reached +48% at idle.
- **Spray** (leak_hunt, wideband): MAP sensor, front and back intake seams: no response (`lean_check spray` finds no hits in those logs, even though the older detector flagged fan-cycle dips in the MAP log).
- **Broken-bolt corner of the upper intake:** hits at 13:39:30 (small, bank 2; right after a fan cycle, so leak_hunt missed it live) and 13:44:35 (clear, both banks, λ1 1.13 → 1.05).
- **Brake booster hose, bottom joint at the intake:** 14:34:57 strong (λ1 1.15 → 0.77, λ2 0.99 → 0.71, STFT2 +13 → −16%), repeat 14:36:05 strong. The hose top at 14:34:48 gave a smaller dip (drift toward the bottom joint).
- **Drift checks:** reseated the hose and clamp → still a strong hit (14:44:15). Taped the joint → the first spray was MASKED by a fan cycle, the second still hit (14:56:3x). Conclusion: the air enters through the plastic port or the manifold around it, not past the hose. The two leaks are about 25–35 cm apart: two leaks, not drift.
- **Result:** don't buy a hose; remove the upper intake, inspect the booster port and PCV, fix the bolt, new gasket. Then repeat test B.
- **Lesson:** the press test and purge sprays (14:08–14:28) were lost when a restart overwrote the log; tools now timestamp log names. The hand-written marks were up to 26 s late; `lean_check mark` right after each cue fixes that.
