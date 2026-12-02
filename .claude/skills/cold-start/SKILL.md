---
name: cold-start
description: Run and read a cold-start test over OBD-II without missing the start: soak and car checks, a key-on scan, then a logger that waits for the car and speaks "start the engine" once it is recording, the owner's first-seconds observations (rattle, smoke, long crank, rough idle), and a cold_check verdict on warm-up rate, thermostat, time to closed loop, cold-idle trims and λ per bank, idle flare and charging volts. Use for "cold start", "watch the cold start", "it's been sitting overnight", "hard start when cold", "rough when cold", "rattle on startup", "smoke on startup", P0128/P0125 (slow warm-up, thermostat), P0316 (misfire on startup), or when /check-engine or /test-drive calls for test A.
---

# cold-start: everything recording BEFORE the crank

Run from the repo root. `V=<slug>` (or `prospects/<dir>`), `D=vehicles/$V`. Thresholds, the observation table and the worked case are in `reference.md` beside this file.
Why this skill exists: on 2026-12-01 a fresh agent on the Pi hand-wrote an adapter wait loop that never ended, the owner started the engine anyway, and the log began about 30 s after the start (coolant already 47 °C). The tools now do the waiting (`obd_log --wait --cue`). **Never improvise shell wait loops, `sleep` loops or `pkill -f` here.**

## Rules for this whole skill
- **The engine starts only after the logger is recording.** The owner cranks on the spoken cue ("Logging. Start the engine.") or your chat **CRANK NOW**, never before. If it started early, say so plainly (§7); don't call it a cold start.
- **One process owns the serial port.** Order is fixed: probe → key-on scan (exits, frees the port) → logger. While the logger runs: no probe/scan/raw; answer from `cold_check` or `./diag $V tail`, which only read the CSV.
- **Read-only.** Modes 01/02/03/05/06/07/09/0A only. No clears, no actuator tests.
- **Safety:** outdoors or garage door wide open, parking brake on, in Park (manual: neutral, clutch in), nobody in front of the car, hands and hair away from the belts and fan. Thick white smoke that smells sweet, a knock that doesn't fade, oil or battery light staying on, or the temperature gauge climbing fast → **engine off**.
- **Cues are spoken AND written.** The logger speaks its own cue; you also write it in chat. If `./diag voice` says off (or the Pi has no speaker), the chat message is the only cue: tell the owner to keep the phone app open on this chat.
- **Phone-readable:** `Found:` (≤ 2 lines, °C and °F, "% extra fuel the computer adds"), `Next:` (one action), `After that:` (one line). Handshake every physical step ("say ready"), and confirm it from the data where you can (RPM, volts).
- **No parts from one cold start.** It names a direction (thermostat, leak, fueling); the follow-up test or a repeat confirms it.
- **Stop things cleanly:** TaskStop the background task, or `kill <PID>`; for a `drive` session `drive stop`. Never `pkill -f` (it matched and killed its own shell on 2026-12-01).

## 1. Intake (one message, before anything is plugged in)
- **Which car?** `./diag list`, then read `$D/profile.md` (Baselines, Current status, Open items). New car: CLAUDE.md "Adding a new vehicle". Buying it? Run `/test-drive`; its §3 uses §3–§6 here.
- **When was it last driven?** Hours, and was it a short hop? **6+ h** (ideally overnight) = a real cold start. Under 6 h: offer to wait, or log it as a "partly warm" start and say so in the write-up.
- **What changed since last session?** Parts, codes cleared, fueling. **Odometer** from the owner (never guess).
- **Symptom when cold?** Hard or long crank, rattle, smoke, rough or stalling idle, a smell, a light.
- **Outdoors or door open? Speaker on?** (`./diag voice`; respect the owner's setting.)
- **Bring this:** once it's a go, send `./diag run brief cold-start` (what to have ready, one safety line).

## 2. Connect and key-on scan (key ON, engine OFF), BEFORE the logger
1. Adapter into the OBD port (key off), USB into the laptop/Pi. `./diag $V obd_tool ports`. Not listed? Have them reseat it, wait a few seconds, run `ports` again. Don't loop in the shell.
2. `./diag $V obd_tool probe`: 12.4–12.7 V at rest. Under 12.2 V: a weak battery cranks slowly and spoils the crank test; note it.
3. "Key to ON, engine OFF (push-button: press twice without the brake). **Don't start it yet.** Say ready."
4. `./diag $V obd_tool scan` (foreground; it exits and frees the port). Check:
   - **VIN** matches the profile. Mismatch → stop and ask.
   - **Coolant** in the live snapshot: within ~8 °C of the outside temperature = cold. **60 °C (140 °F) or more = not a cold start** (§7).
   - Codes (stored/pending/permanent), MIL, readiness, distance/warm-ups since clear: the "before" picture to diff after.
5. One line to the owner: codes and coolant in plain words. Keep the key ON.

## 3. Start the logger, then cue the crank
1. Background (`run_in_background: true`), key still ON:
   `./diag $V obd_log cold_start 900 --wait 300 --cue "Logging. Start the engine."`
   900 s (15 min) shows the warm-up and thermostat; 180 s is the minimum (trims, flare, closed loop) and what `/test-drive` uses. `--wait` finds the adapter and the ECU itself (the key is already on, so it takes a few seconds). Note the task ID and the `Logging ... to <path>` line.
2. Background: `./diag $V wait "logs/*cold_start*.csv" --active --until 't_s>=1' --timeout 300`. It prints the log path once the first rows are saved (`--active` skips an older log from the same day). Call that path `$LOG` (for `run` tools: `cold_check`, `drive_watch`) and its `logs/<file name>` part `$F` (for `wait`/`tail`, whose globs are relative to the vehicle dir).
3. When it returns, write at once:
   **CRANK NOW.** "Start the engine; foot off the gas. Listen for the first 2 seconds and look at the tailpipe." (The logger has already spoken its cue; the owner may be cranking as you type, which is fine.)
   Then `./diag run cold_check $LOG`: its first line must say "No start in this log" (key-on rows, rpm 0) or "Start captured". "START NOT CAPTURED" means the engine was running before the logger: go to §7.
4. Background: `./diag $V wait "$F" --until 'rpm>=400' --timeout 120` to confirm the start. Timed out → ask: "Did it crank? Did it start?" A crank with no start is the finding (go to `/check-engine` with the scan).
5. Optional for a 15-min run: Monitor tool with `./diag run drive_watch $LOG 2>&1` (it waits for rows by itself) so a coolant or charging ALERT reaches you. Alerts only in chat.

## 4. The first seconds: ask, then record (one message right after the start)
"What did you hear and see? (1) any rattle, and did it stop within 1–2 s? (2) smoke colour, and is it clearing? (3) did it crank long? (4) idle smooth or shaking? (5) any warning lights still on?" Read the answers against reference §Observations (brief rattle = note; persistent knock, sweet white smoke, oil light = engine off). Let it idle; no revving, no driving unless you agreed on a drive for the thermostat check (reference §Thermostat).

## 5. While it warms up (quiet unless something's wrong)
- At about 3 min: `./diag run cold_check $LOG` (reads the file only; safe while logging). Send one `Found / Next / After that` with: start captured?, time to closed loop, cold-idle trims per bank, volts.
- After that, message only on an ALERT, a stall, coolant past 105 °C (221 °F), or the owner asking. Stay silent on quiet ticks.
- The logger stops itself at the set time. Owner says "done" earlier → TaskStop the logger task (§Rules), not `pkill`.

## 6. Read it, then re-scan
1. `./diag run cold_check $LOG --warm <latest warm-idle log>` (from `./diag $V latest "logs/*warm_idle*.csv"`, if one exists). It says, in order: start captured or not, soak (coolant vs intake air at key-on), crank time, flare and settle, coolant curve/thermostat, time to closed loop, cold vs warm trims and λ per bank, charging. `--json` for the numbers.
2. Logger stopped → `./diag $V obd_tool scan` again: new pending codes (P0316/P030x misfire, P0128 thermostat, P0171/P0174 lean, O2 heater P0135/P0155), Mode 06 misfire counts per cylinder. Diff against §2.
3. Branch (reference §Reading has the full table):
   - **Coolant levelled below 80 °C** after 10+ min (or drops on a drive) → thermostat stuck open. Confirm on a drive before buying one.
   - **Slow warm-up** (under 1.5 °C/min, levelled low, or still under 80 °C at the end), or **too hot** → **`/cooling`** (thermostat, fan, sensor and load from one warm-up + drive + parked-idle log).
   - **Lean cold AND at warm idle** → vacuum-leak path: test B (warm idle → 2,500) in `/check-engine`, then `leak_hunt`. **Lean only when cold** → a leak that seals when warm, or cold fueling; repeat on the next soak.
   - **Rich cold** → leaking injector, coolant sensor reading cold (check coolant vs intake air at key-on), purge stuck open (`/evap-leak` if purge looks wrong).
   - **Slow to closed loop** (over 2 min) → O2 heater circuit or coolant sensor; check the scan's codes.
   - **Long crank, misfire or roughness only when cold** → `/check-engine` misfire path (Mode 06, swap test), fuel pressure bleed-down (gauge or shop).
   - **Charging** under 13.2 V or over 15 V → `/charging`.

## 7. When it isn't a clean cold start
- **Engine already running when the logger started** (first row rpm > 0, as on 2026-12-01): say "the start wasn't captured" plainly. Keep logging; the warm-up curve and trims still count. Redo the cold start after the next 6+ h soak.
- **Coolant 60 °C+ at key-on:** not a cold start. Offer test B instead (warm idle → 2,500) or come back after a soak. On a purchase, a seller-warmed engine is a mild yellow flag: note it.
- **Partly warm** (coolant more than ~8 °C above intake air): run it, label it "partly warm" everywhere.

## 8. Write-up
- Owned car: `$D/reports/YYYY-MM-DD_report.md` (what changed, soak hours, start captured?, observations, cold_check lines, re-scan diff, likely direction with confidence, one next action). Profile: add a **Baselines** row (cold idle trims/λ per bank, time to closed loop, warm-up rate, where coolant levelled) and update **Current status / Open items**. `repair-log.csv` only if work was done (odometer from the owner).
- Purchase: `/test-drive` §3 sets the scorecard's `cold_start` check from §4 and §6.
- `devlog/YYYY-MM-DD.md`: was the start captured, how long from cue to crank, any port/wait/stop trouble, and whether the verdict held up. Log your own mistakes.
