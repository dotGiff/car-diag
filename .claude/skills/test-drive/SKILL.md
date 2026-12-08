---
name: test-drive
description: Run a used-car test drive at the car over OBD-II: key-on scan for cleared codes and hidden history, cold start, a logged drive watched live (alerts only), a hot re-scan and a quick manual inspection, all written into the prospect's scorecard.json. Use when the owner says "at the car", "starting the test drive", "plugged in", "I'm with the seller", or "watch this drive".
---

# test-drive: at the car

Contract: `docs/purchase-check-spec.md`. Usually follows `/car-intake`; then hand off to `/car-grade`.
Run from the repo root. `V=prospects/<dir>` (for `./diag`), `D=vehicles/$V` (for `scorecard`), `SC="./diag run scorecard"`. Windows cmd/PowerShell: `.\diag.cmd` instead of `./diag`.
No scorecard yet (owner skipped intake)? Ask year/make/model/price and run `$SC init $D ...` first; do the research later in `/car-grade`.

## Rules for this whole skill
- **Handshake every physical step.** Ask the owner to do one thing and say "done"/"ready". Never assume a step happened; confirm from data where possible (voltage, RPM).
- **One process owns the serial port.** While `obd_log` runs, no `probe`/`scan`/`raw`. Answer questions from the tail of the CSV.
- **Nobody touches the laptop while driving.** Start everything before the car moves; the passenger or nobody handles the laptop.
- **Read-only.** Never clear codes on a car the owner doesn't own. On an owned car, only with explicit approval in this session, via `./diag $V obd_tool clear --yes` (key on, engine off).
- Messages: short, phone-readable, one next action. Values in plain units (°C and °F, mph, %).

## 1. Arrive and connect
0. Not at the car yet? Send `./diag run brief test-drive` (what to bring, one safety line).
1. Ask: "Has the car been started today?" A cold engine (sat 6+ h) is the best test. If the seller warmed it, note it in `notes` and in the `cold_start` detail; that's a mild yellow flag on its own.
2. Have the owner plug the OBDLink into the port under the dash (key off) and the USB into the laptop. `./diag $V obd_tool ports` (lists ports without opening them; the adapter is a `*` line: macOS `/dev/cu.usbserial-*`, Windows `COMn`, Linux `/dev/ttyUSB0`). Wait a few seconds and recheck before declaring failure.
3. `./diag $V obd_tool probe`. Infer state from voltage: ~12.4–12.7 V off; < 12.2 V weak battery (note it); 13.5–14.5 V means the engine is running (it was warmed up).

## 2. Key-on scan (the hidden-history check), BEFORE the engine starts
1. "Turn the key to ON, engine off (push-button: press twice without the brake). Say ready."
2. `./diag $V obd_tool scan` → `scans/scan_*.md`. Plain scan only on a seller's car: `--modules` (ABS, airbag, cluster... codes through a make profile) switches the adapter, and a failed restore after the module read can lose readiness and the since-clear counters this key-on scan exists for. Add `--modules` only on the owner's own car once it has run on the Fusion. If a module read did run, record a stored module code as a red flag with `./diag run scorecard set $D <check> warn --detail "ABS C1145:1C stored"` on the closest check (ABS → `brakes`, steering → `steering_suspension`, airbag/cluster/other → `electrics_ac`); "couldn't read" is unknown, never clean. First request shows `SEARCHING...`; that's normal.
3. Immediately: `$SC fill-obd $D --scan <that scan path>` (pass `--scan` explicitly; no `--log` yet).
   Then `./diag $V clear_check --speak` (says the verdict out loud when voice is on). Its first line is the **first line** of your report below. fill-obd already wrote the same verdict into `codes_not_cleared`.
4. Report in ≤ 5 lines:
   - **The clear_check line (first).**
   - **VIN** vs the listing/scorecard. Mismatch → stop and say so plainly (dealbreaker).
   - MIL, stored / pending / permanent codes, each in plain words. Permanent codes survive clearing and are the strongest evidence.
   - Calibration ID shown; flag only if it looks non-stock or the listing mentions a tune.
5. Compare against the seller's claims (e.g. "no check engine light").

## 3. Cold start (only if the engine is cold)
Follow **`/cold-start` §3–§6** (`.claude/skills/cold-start/SKILL.md`) with these purchase settings; don't improvise the timing:
1. The key-on scan from §2 above is its scan; key stays ON. Logger: `./diag $V obd_log cold_start 180 --wait 300 --cue "Logging. Start the engine."` (`run_in_background: true`), then its `wait ... --active` step, and **CRANK NOW** only once the first row is saved (`cold_check` then confirms "Start captured").
2. Ask its first-seconds questions (rattle, smoke, long crank, rough idle, lights). `$SC set $D cold_start pass|warn|fail --detail "..."` from its §Observations table: brief chain rattle that stops in 1–2 s: warn. Blue smoke: fail. Thick white sweet-smelling smoke: fail (coolant), and check `oil_condition` carefully later. Add the `cold_check` start/closed-loop/trim lines to the detail.
3. Seller warmed it (coolant 60 °C+ at key-on, or the first row already running)? Not a cold start: say so, note it in `notes` and the `cold_start` detail (a mild yellow flag), and skip to §4.
4. Let the logger finish (or TaskStop it; never `pkill -f`) before starting the drive logger.

## 4. The drive
**No-screen option** (Pi in the footwell, or nobody to watch the chat): `./diag $V drive start --mic [DEVICE]` instead of steps 1–3. It starts the logger, spoken alerts and the cabin-mic recording in one go, and `./diag $V drive stop --apply` after parking replaces the TaskStop and the `drive_notes run` in §5 (still do its `pending`/`decide` step). You can still Monitor the alerts: `tail -n 0 -F <the _watch.txt path it printed>`. Otherwise:
1. Start the drive logger BEFORE the owner drives: `./diag $V obd_log test_drive 3600` (`run_in_background: true`). Note the task ID.
2. Once the CSV exists (`LOG=$(./diag $V wait "logs/*test_drive*.csv" --active --timeout 60)`), arm the watcher with the **Monitor** tool:
   `./diag run drive_watch $LOG --every 300 2>&1`, `timeout_ms: 1800000`, description "test drive watch".
   It starts at the current end of the file. On expiry, re-arm with the same command (the drive isn't over until the owner says so or `ENDED` appears).
3. **Voice narration (recommended).** Before pulling out, the owner starts a voice recording on their phone (any recorder app: iPhone Voice Memos, Android Recorder...; phone in a cupholder, not handheld) and talks normally during the drive: what they're doing ("idle", "hard accelerate", "hard brake", "backing up", "cruising at 60", "turning") and what they feel or hear ("clunk over that bump", "shift flared", "brakes pulse", "shifts smooth"). Short phrases, said as they happen. Stop the recording after parking.
4. Send the route once, before they leave:
   - Idle 30 s with the A/C on, then off.
   - One firm acceleration from a stop to ~45 mph (feel every shift; listen for clunks).
   - **5+ minutes steady at 45–65 mph** (this fills the cruise trims, λ and catalyst data).
   - A few stops: brake firmly once (pulling? pulsing?), a slow full-lock turn in a lot (clicks?).
   - Park, leave it idling 2 minutes, then say "parked".
   - Plus the top 2–3 `watchlist` items, worded as things to feel or hear.
   - "Don't touch the laptop while driving. I'll only message if something's wrong."
5. While driving, message **only** for:
   - `ALERT` lines (overheating, charging out of range, lean at speed, data stopped). Say what it means and what to do ("Coolant 110 °C / 230 °F: pull over safely and idle; don't shut it off hot").
   - A SUMMARY that shows a `watchlist` item (e.g. bank 1 λ > 1.05 at cruise).
   - `ENDED`: the logger stopped. Usually the engine was shut off; ask if they've parked.
   `MOVING` (the car's first move: the drive clock starts there) is informational: **stay quiet** on it. A `CUE` line (e.g. "15 minutes driven. Park when safe.") was spoken: write its words in chat, nothing more (#103). Drive time in SUMMARY counts from the first move, never from logging start.
   For a SUMMARY with nothing notable, **write nothing** and follow the global quiet-tick rule (no text; mark the session read if the sidebar tool exists). Per-minute chatter was noisy on 2026-12-01.

## 5. After parking ("parked", "I'm home", "back")
1. TaskStop the watcher (Monitor) and the logger.
2. Engine still running → "Turn it off, then key ON engine off, say ready." Hot scan: `./diag $V obd_tool scan`. (A scan with the engine running is fine too; it fills Mode 06 either way.)
3. `$SC fill-obd $D --scan <hot scan> --log $LOG`.
   **If they narrated:** have them copy the recording to the laptop (AirDrop, USB cable or a cloud drive; it usually lands in the Downloads folder; .m4a or any audio ffmpeg reads) and read the start time off the recorder app's list (copying can change file dates). Then:
   `./diag run drive_notes run $D <path to the recording> --start HH:MM:SS --apply`
   It transcribes on the laptop (no upload), lines remarks up with the log (auto-shifts ±2 min using idle/accel/brake events; check the "shifted" line, and if it's large or the events say "check timing", fix `--start`), checks each spoken event against the data, and saves the remarks with a per-check suggestion. **Words set no check until you decide them; never leave red flags to the regex.** Run `./diag run drive_notes pending $D`, read the whole transcript, and record every remark × check from context ("Brakes. They're grinding." is the brakes; "Hard brake. It stopped." is the car stopping): `./diag run drive_notes decide $D --at HH:MM:SS --check <id> --as warn|ok|neutral --quote "<their words>" --reason "…"`, trimming the quote to the words that show it. Do this before grading, until `pending` says every reading is decided. Then read `reports/<date>_drive-notes.md` and lead with anything they felt that the data backs up (e.g. a flare they felt plus an RPM jump). Skip the items their decided remarks answered in the inspection below. Tell the owner the 3 most important results in plain words: trims idle vs cruise, misfires, catalysts, cooling, charging, any new pending codes (new pending codes after a drive is a red flag).
4. **Photo walkthrough (preferred):** send `./diag run brief inspection`, then follow `inspection.md` in this skill's folder: `./diag run inspection plan $D` builds the ordered photo checklist (with this model's weak spots), and each photo is converted, read by you and recorded with `inspection record`. Unanswered steps stay not checked. Then do only the items below it doesn't cover: `trans_shifts`, `steering_suspension`, `brakes` (pedal feel, pulsing, pulling; a rotor photo can't pass it), `electrics_ac` (A/C, heat, windows; the dash photo can't pass it) and `listing.claims`.
   Without photos: manual inspection, one item at a time, handshake each. `$SC set $D <id> <status> --detail "..."` after each answer:
   - `trans_shifts` (from the drive: smooth? slips, flares, harsh 1–2 or 2–3?), `brakes`, `steering_suspension`.
   - `oil_condition`: pull the dipstick, wipe on a paper towel. Milky or tan = fail (head gasket). Also look under the oil cap.
   - `coolant_condition`: **only with the engine cold or by looking at the overflow tank. Never open a hot radiator cap.**
   - `leaks`: flashlight under the engine and transmission after idling.
   - `tires` (even wear? date code), `rust` (subframe, rocker panels, brake lines), `body_accident` (paint mismatch, panel gaps, overspray), `electrics_ac`.
   - Each `listing.claims` item: confirmed / not / couldn't check → `notes`.
   Accept "skip" for anything; leave it pending and say it'll show as unchecked.
5. "Done. Grading now." → run `/car-grade`.

## Owned car instead of a prospect
Same flow with `V=<slug>`. Clearing codes: only after explicit approval, and only after the hot scan has saved the history. Explain once what clearing erases (monitors, freeze frame; permanent codes stay). Then `./diag $V obd_tool clear --yes`; it checks key on / engine off itself.

## Decision log
Append to `devlog/YYYY-MM-DD.md`: engine cold or warm at arrival, cleared-code verdict, alerts and how they were handled, any watcher/logger trouble (re-arms, gaps, port conflicts), and messages that turned out noisy or wrong. Log your own mistakes.
