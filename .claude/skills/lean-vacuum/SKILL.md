---
name: lean-vacuum
description: Lean running and vacuum leaks over OBD-II, from the code to the leaking joint. Runs test B (warm idle → 2,500 → idle) and classifies it with lean_check (vacuum leak / fuel delivery or MAF / one bank / rich / normal), then a guided carb-cleaner spray test: the spoken leak detector on cars with wideband sensors on both banks, or a plain log plus marked sprays read from short-term trim on other cars. Confirms each hit against spray drift (repeat, aim away, press/wiggle, tape and re-spray) before naming a part. Use for P0171, P0174, "system too lean", high or positive fuel trims at idle, "vacuum leak", hissing at idle, rough or hunting idle with lean trims, P2195/P2197 that trims confirm, lean misfire spread across cylinders (P0300), or when /check-engine row 4 or /cold-start sends a lean result here. Also the "rule out lean running" step /catalyst calls (lean_check trims --json).
---

# lean-vacuum: pattern first, then the joint, then prove it

Run from the repo root. `V=<slug>`, `D=vehicles/$V`. Read `$D/profile.md` first (Baselines, Open items).
Thresholds, the spray map, the narrowband procedure and the worked Fusion case are in `reference.md` beside this file.
`L="./diag run lean_check"`: reads saved CSVs only, never the port, so it's safe while a logger runs. Plain verdict first; `--json` for the numbers.

## Rules for this whole skill
- **Read-only.** Modes 01/02/03/05/06/07/09/0A only. No clears or actuator tests unless the owner asks this session, and no writes. Mode 22/UDS only through the make-profile `module` tools: read-only, declared in the profile (CLAUDE.md ground rule 1).
- **One process owns the serial port.** While `obd_log` or `leak_hunt` runs: no probe, scan or raw. Answer from `$L` or `./diag $V tail`.
- **The pattern decides the path, not the code.** P0171/P0174 says "lean", not why. Test B separates a leak from fuel or MAF.
- **No parts until a hit survives the drift checks (§4).** A hit names a joint, not a part. Check fitment and stock first; say so plainly when a part is likely dealer-only.
- **Carb cleaner is flammable and the engine is hot.** Read §5 out before the first spray, every session.
- **Spoken and written cues.** Every SPRAY / PRESS / LET GO goes through `./diag $V cue` and into chat. Voice off (`./diag voice`) → chat is the only cue.
- **Phone-readable:** `Found:` (≤ 2 lines, "% extra fuel the computer adds", λ in plain words), `Next:` (one action), `After that:` (one line).

## 1. What the codes mean
| Code | Meaning | Note |
|---|---|---|
| P0171 / P0174 | System lean, bank 1 / bank 2 | Both banks → a shared cause. One bank → that bank's side of the engine |
| P2195 / P2197 | Upstream O2 stuck lean, bank 1 / 2 | Believe it only once trims agree; otherwise it's the sensor (`/check-engine` row 3) |
| P0300 + lean trims | Misfire spread across cylinders | Lean mixture first, coils later |
| P0172 / P0175 (rich) | Opposite problem | `lean_check trims` says `rich`; purge stuck open → `/evap-leak` |
Bank 1 is the side with cylinder 1. Look up this engine's layout yourself and write it in the profile.

## 2. Ask first (one message, up to 4 questions)
- What changed since last session: parts, intake work (gasket, plenum, throttle body off and on?), codes cleared, fuel added?
- Odometer (never guess it). Light steady or flashing? Flashing → misfire path in `/check-engine` first.
- Symptoms: rough or hunting idle, stall at stops, hiss, whistle, hesitation under load?
- Is there a can of carb or throttle-body cleaner, a fire extinguisher, and someone to spray while you watch the data?
Then send what to bring: `./diag run brief idle-2500 leak-hunt`.

## 3. Data: test B, then read it
1. `./diag $V obd_tool probe`, then key on: `./diag $V obd_tool scan`. Check the VIN against the profile. Note lean codes (stored, pending, permanent), the freeze frame (idle at 0 mph = leak-like; load at speed = fuel-like) and Mode 06 misfire rows.
2. Engine warm (coolant ≥ 85 °C / 185 °F), accessories off. Background: `./diag $V obd_log warm_idle_2500 330`. Cues: "foot ready on the pedal?", then background `./diag $V cue "Hold 2,500" --when "logs/*warm_idle_2500*.csv" --active --until 't_s>=120'` and `./diag $V cue "Let go" --when "logs/*warm_idle_2500*.csv" --active --until 't_s>=180'` (reference §Test B).
3. `$L trims $D` (newest `*2500*` log). Relay the first line and the two trim lines. Read the verdict:
   | `pattern` / `scope` | Means | Next |
   |---|---|---|
   | `vacuum_leak` / `both_banks` | Lean at idle, near normal at 2,500 | §4 spray test: shared spots first (plenum, PCV, booster, MAP, throttle body) |
   | `vacuum_leak` / `bank_1` or `bank_2` | One side leaner | §4 on that bank: runner/manifold gasket, injector O-rings; exhaust leak ahead of its O2 sensor (reference §Not a vacuum leak) |
   | `fuel_or_maf` | Still lean (> +15%) at 2,500, as bad or worse | No spray test yet. MAF check (`/check-engine` reference §MAF), then fuel pressure (gauge or shop) |
   | `rich` | Extra fuel, not air (at idle, or below −10% / λ < 0.97 at 2,500) | `/evap-leak` (purge stuck open), injector, coolant sensor; rich only at 2,500 → also fuel pressure |
   | `lambda_only_lean` / the λ-lean bank | Wideband λ above 1.05 while the trims stay small | No spray test, no MAF/fuel pressure yet: exhaust leak ahead of that bank's upstream sensor (reference §Not a vacuum leak), then the sensor itself; only then treat it as a lean bank |
   | `borderline` | +10 to +15% or λ 1.03–1.05 somewhere (or banks' λ 0.05+ apart), nothing past the lean line | Not a verdict: re-test fully warm, and spray-test only if idle passes +15% |
   | `normal` | No lean running in this test | Lean code was intermittent: cruise log (test C) and a cold start (`/cold-start`) |
   | `inconclusive` | Engine not warm (< 80 °C), no warm idle, or no hold | Redo test B warm, with the 60 s hold |
   A short-term trim near +50% is pinned: judge by λ (λ above 1.05 = really lean). λ above 1.05 counts as lean even with small trims (`lambda_only_lean` when only λ says so). λ is judged on closed-loop rows only when the log has PID 0x03 (`fuel_sys` 2 or 16), and rows with commanded λ (PID 0x44) away from 1.00 are skipped; no closed-loop rows at idle or 2,500 → `inconclusive`, a bank with all its λ skipped → low confidence, `lean` null. A `normal` with a bank that had no usable trim at idle or 2,500 is low confidence, `lean` null. A test C cruise or test drive log also works: `$L trims <log>` uses steady driving as the load phase.

## 4. Pinpoint: spray test, cheapest first
Warm idle, Park, brake on, hood up, cleaner with the straw nozzle. Spray **one spot per burst**, about 1 s, then wait for the reading (≈10 s) before the next spot. Order: the spray map in reference §Where to spray, closest to the scope first.
- **Wideband on both banks** (the profile's PIDs include 0x34 and 0x38): background `./diag $V leak_hunt 20`. It says "Hit, bank N" on its own. Cue each spray after the fan or idle-up cycle ends: background `./diag $V cue "Spray <spot> now" --when "logs/*leak_hunt*.csv" --active --until 'event!=fan-cycle' --delay 3`, then `./diag $V lean_check mark "<spot>"`.
- **Other cars** (one bank, or narrowband O2): background `./diag $V obd_log spray_hunt 1200`. Cue with `./diag $V cue "Spray <spot> now"`, then `./diag $V lean_check mark "<spot>"` right away. About 10–15 s later run `$L spray $D`: it reads short-term trim around each mark (a drop of 8+ points with MAF steady).
- After each spray, tell the owner HIT / no response / MASKED ("a fan cycle covered it, spray again") from `$L spray $D`. The marks file is `logs/<date>_spray_marks.txt`.
- **A hit isn't a leak until it passes the drift checks** (reference §Spray drift), cheapest first:
  1. **Repeat** the same spot: it must hit again.
  2. **Aim away:** spray the neighbors (anything within about a hand's width) one at a time. Hits there too → the cleaner is drifting; find the strongest.
  3. **Press or wiggle** the joint by hand, no spray (`cue "Press the joint now"`, then "Let go" after 20 s). Trims dropping while pressed → that joint.
  4. **Tape or cap** the joint (electrical tape, a vacuum cap) and spray again. The hit stops → that joint. It still hits → the air gets in nearby or under it (on the Fusion: the plastic port, not the hose).
  Two independent pieces of evidence (repeat hit + tape stops it, or + visible crack) = name the joint. One = "likely", keep going.
- **No hit at any reachable spot** → shop smoke test (≈ $100–150; ask for intake and evap in one visit). Say so plainly; no guessing at parts.

## 5. Safety (say it before the first spray)
- **Fire:** carb cleaner and its vapor burn. Short bursts with the straw. **Never toward the exhaust manifolds, turbo, catalytic converter, alternator, coils or plug wires.** A fire extinguisher (class B) within reach. Flame or smoke → engine off, step back, extinguisher.
- **Moving parts:** the electric fan can start any time. Hands, sleeves, hair and the can away from the fan and belts. No loose clothing.
- **The car:** Park (manual: neutral), parking brake on, nobody in front. Outdoors or the garage door wide open.
- **You:** eye protection and gloves. Don't spray into the air intake or throttle bore (that tests nothing and can stall it).
- **Don't** use propane or a lit torch; don't spray a running engine that has a fuel smell or wet fuel anywhere: stop and find that first.

Part named → **`/parts`**: `./diag $V parts gate` first, then part numbers, approximate prices and stock, each with its source.

## 6. Confirm the fix
1. After the repair, re-run **the same test B**: `$L trims <new log>`, and compare with the old one (`./diag $V latest "logs/*2500*.csv" -n 2`). Success: idle total within ±10% on each bank, λ near 1.00.
2. Clear codes only with the owner's OK this session, after a repair: save a scan, then `./diag $V obd_tool clear --yes`.
3. Drive normally a few days, then re-scan: no P0171/P0174, even pending; fuel system readiness complete. A permanent code erases itself once its monitor passes. **`/fix-check`** tracks this per code across scans.
4. The LTFT takes a few drives to relearn: a first test B with the long-term trim still high but the short-term trim negative is the fix working, not failing.

## 7. Write-up
- `$D/reports/YYYY-MM-DD_report.md`: codes, `trims` verdict with the idle vs 2,500 numbers per bank, the spray table (time, spot, result, λ/STFT before → after), drift checks done, likely joint with confidence, one next action.
- Profile: **Baselines** (warm idle and 2,500 trims and λ per bank), **Current status**, **Open items** (spots not yet sprayed, unreachable spots).
- `repair-log.csv` row when work was done (odometer from the owner).
- `devlog/YYYY-MM-DD.md`: why you chose each spot, which hits were drift, whether the verdict held after the repair. Log your own mistakes.

## For other skills
`./diag run lean_check trims <log> --json` → `verdict.pattern` (`vacuum_leak`, `fuel_or_maf`, `lambda_only_lean`, `rich`, `borderline`, `normal`, `inconclusive`), `verdict.scope`, `verdict.lean`, `lean_at_idle`, `lean_at_load`, `load_phase` (`hold_2500` or `cruise`), `warm` (true / false / null = no coolant reading), `idle_total_pct`, `load_total_pct`, `idle_lambda`, `confidence` (`high`, `medium`, `low`), `summary`.
`verdict.lean` is `true` (lean at idle or under load), `false` (a warm log with a load phase showed no lean running), or `null` (can't tell: a cold log, even one that reads lean; no coolant reading and not lean; `borderline`; or no load phase and idle not lean). **Never read `lean` alone:** check `pattern` and `confidence` too. `/catalyst` and `/parts` (one shared gate, `tools/converter_gate.py`) require `lean == false`, `pattern` `normal` and `confidence` not `low` (and no misfires) before blaming a converter. `rich` blocks too (a rich mixture overheats and fouls a converter) → `/check-engine` rich branch; anything else → run test B warm first.
`lean_check spray <log> --json` → `events` (wall, peak_wall, banks, grade small/clear/strong, λ and STFT base → min per bank, MAF range), `marks` (label → hit / no_response / masked, with `why` = `airflow`, `long_drop` or `inside_hit` (still inside the hit before) when masked), `long_drops` (windows too long to call a spray), `verdict.hits`, `verdict.strongest`.
