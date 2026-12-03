# car-diag — vehicle diagnostics workspace

Generic tools and process for reading cars over OBD-II with an **OBDLink EX** (USB, STN2232, ELM327-compatible) on macOS (tested with the car), Linux or Windows (should work, untested with hardware).
Everything vehicle-specific lives in `vehicles/<slug>/`. **Start every session by reading that vehicle's `profile.md`.**

```
car-diag/
  CLAUDE.md            ← this file: process, tools, analysis rules (vehicle-agnostic)
  diag, diag.py        ← runner: ./diag <vehicle> <tool> [args] (Windows cmd/PowerShell: .\diag.cmd …)
  tools/               ← generic Python tools (shared by all vehicles)
  .venv/               ← Python env (pyserial, obd)
  devlog/              ← decision log for the OBD AI product (see devlog/README.md)
  vehicles/<slug>/     ← one dir per vehicle, slug = year-make-model, e.g. 2012-ford-fusion
    profile.md         ← identity, history, baselines, engine facts, current status, open items
    repair-log.csv     ← date, odometer, work_done, codes_before, codes_after, parts_cost, notes
    scans/ logs/ reports/  ← tool output (tools write to the vehicle dir automatically)
    docs/, *-photos/   ← runbooks, retros, photos the owner provides
```

## Adding a new vehicle
1. `mkdir -p vehicles/<year-make-model>` and create `profile.md` (copy the section headings from an existing profile).
2. Ask the owner: year/make/model/engine/transmission, odometer, known history, recent repairs, codes cleared recently.
3. Run `./diag <slug> obd_tool scan`, record the VIN from the scan in the profile, and use the scan as the baseline.
4. Look up engine facts yourself (bank layout, cylinder numbering, sensor types, protocol) and write them in the profile.

## Tools (`./diag <vehicle> <tool> ...`)
`./diag` works on macOS, Linux and in Git Bash on Windows; from Windows cmd/PowerShell use `.\diag.cmd` with the same arguments. `<vehicle>` is a name under `vehicles/` (or a path such as `examples/2012-ford-fusion`). `./diag list` shows vehicles and tools.

| Tool | Use |
|---|---|
| `obd_tool ports` | List serial ports and mark the adapter candidates (never opens a port). Any `obd_tool`/`obd_log`/`leak_hunt` command takes `--port <port>` to override detection |
| `obd_tool probe` | Adapter only (key off OK): port, firmware, battery voltage |
| `obd_tool scan` | Key ON: VIN, stored/pending/permanent DTCs per ECU, readiness, freeze frame, Mode 06 → `scans/scan_*.md` plus a structured twin `scans/scan_*.json` (schema in `tools/scan_data.py`) |
| `obd_tool raw <cmds…>` | Raw ELM/OBD commands. Allow-list: read-only modes 01/02/03/05/06/07/09/0A and informational AT/ST commands; anything else (04, Mode 22/UDS, `ATCAF0`, `STPX`…) is refused |
| `obd_log <test> [secs]` | Fast multi-PID Mode 01 logger (~2 Hz): trims, MAF, λ, O2, etc. → `logs/YYYY-MM-DD_<test>.csv` (adds `_HHMM` if that exists, then `_2`, `_3`…: never overwrites); also logs evap 0x53/0x54 when supported, and loop status 0x03 (`fuel_sys`, 2 = closed loop) and run time 0x1F (`run_s`) every ~4th row. `--watch` for a quick look (holds the port until killed). `--wait [S]`: wait for the adapter (plugged in and powered by the car) and key-on instead of failing; `--cue TEXT`: speak TEXT when the first row is saved (use both for cold starts) |
| `drive start [--mic [DEV]] / status / stop [--apply] / mics` | One-command drive: logger + spoken alerts (`drive_watch --speak`) + cabin-mic recording in the background; `stop` stops all three and transcribes the recording against the log (no `--start` needed; `--apply` saves the remarks for `drive_notes pending`/`decide`). For no-screen drives (Pi, passenger seat) |
| `leak_hunt [min]` | Spoken vacuum-leak detector: says "Hit, bank N" when STFT or wideband λ drops while MAF is steady. Ignores idle-up/fan cycles. **Needs two banks with wideband λ (PIDs 06/08/34/38)**; on other cars run `obd_log` and read STFT around each spray |
| `cue "TEXT" [--when GLOB --until COND] [--delay S] [--for S --then TEXT] [--confirm COND]` | Spoken cue for a hands-on step ("Spray the purge hose now", "Hold 2,500" with a countdown, then "Let go"). Waits on a log condition first if asked; prints `CUE HH:MM:SS text`. Works as `./diag <vehicle> cue` or `./diag run cue` |
| `cloud plan / mark / car-file / status` | Google Drive copy of the vehicle folder for the car file (see **Car file** below): `plan` lists uploads as JSON with file references, `mark` records Drive ids in `.cloud.json` |
| `cat_temp_capture [--rounds N]` / `run cat_temp_capture verdict <file>` | Catalyst temps 3C/3D: one shared PCM value or a logger mix-up (#83)? Key on, warm idle: sends only `ATH1 0100 0105` and rounds of `013C 013D 013C3D`, saves the replies (no port/serial) to `scans/<date>_cat_temp_capture.txt` and prints car / logger_multi_pid / logger_decode / inconclusive (fewer than 3 complete rounds, or a value outside 0–1,200 °C). Steps: `tests/fixtures/cat_temp/README.md` |
| `obd_tool clear --yes` | Clears codes (Mode 04). Refuses unless key on, engine off (RPM 0, < 13.0 V); re-reads codes after. **Only with the owner's explicit approval this session, never on a car they don't own.** `raw` refuses everything off its read-only allow-list |

Tools that take paths instead of a vehicle: run from the repo root with `./diag run <tool> ...`:

| Tool | Use |
|---|---|
| `scorecard init/fill-obd/set/status/grade/render/sheet <dir>` · `scorecard compare <dir> <dir> […] [--offer DIR=PRICE] [--out X.html]` | Purchase-check scorecard (`<dir>/scorecard.json`): create, fill OBD checks from a scan + log, set manual checks, show status, grade by price, render the HTML report; `sheet` writes the one-screen phone offer sheet (`reports/<date>_offer-sheet.html`: top 5 red flags with repair ranges, opening = top rung, target = B− ceiling, walk away above the C− ceiling); `compare` ranks two or more prospects by true cost = price + shop repairs (lowest midpoint first; walk-aways last; anything unchecked, unpriced or assumed makes a car provisional, and it wins only if the top of its range is below the low end of every fully checked car, else "can't call it yet"), side by side with grade, repair range and top 3 red flags, and one line on why the pick wins |
| `scorecard handoff <dir>` | One-page mechanic handoff for a pre-purchase inspection (`reports/<date>_mechanic-handoff.html` + `.txt`, prints on one page, fits a phone): checks OBD already cleared with their evidence, red flags with what to look at on a lift, and the lift-only checks (model weak spots, inspection items not yet done). No price or grade, VIN last 6 only, no seller/owner details |
| `previsit draft <dir>` / `answer <dir> --from seller\|report --quote "…" <fact flags>` / `suggest <dir> "reply"` | Before the trip: a short seller message (codes cleared when, records, known issues, title) and a title / history-report checklist with deal-breakers. You read the seller's reply and record each fact with a typed flag (`--title salvage`, `--cleared-days 1`, `--issue <id> yes --symptom …`); it re-grades. An admitted recent clear grades "can't judge yet" (provisional red flag, 25% of good value held back off every price) until the key-on scan settles it, not F. `suggest` only prints suggested flags |
| `scan_data convert [<dir> or <scan.md>] / show <scan>` | Turn older `scan_*.md` files into `scan_*.json` (never overwrites a JSON from `obd_tool`). New analysis tools read scans with `from scan_data import load_scan, load_scans`, not by parsing markdown |
| `nhtsa decode <VIN>` / `recalls <make> <model> <year>` / `complaints …` | NHTSA VIN decode, recalls, and complaint counts by component (JSON) |
| `drive_watch <csv> [--every 300]` | Live drive watcher for the Monitor tool: `ALERT` lines (overheat, charging, lean at speed, data stopped) and a `SUMMARY` every 5 min. `--evap`: one WATCH line if fuel leaves 25–75% (evap monitor won't run). `--speak`: says alerts out loud. Safe to arm before the logger: it waits up to 15 min for the first row (`first=900`) |
| `trend [--all] [--measure TEXT] [--json] [--chart OUT.svg\|.html]` | Is the car getting better or worse? One row per date per measure from saved scans and logs: Mode 06 results, warm-idle and cruise trims, cruise λ, charging volts, with limits; flags any that moved toward its limit. Readings from before this workspace (another scan tool, profile.md) go in `vehicles/<slug>/history.csv` (`date,measure,value,min,max,source,note`, ids in `tools/trend.py`). Works as `./diag <v> trend` or `./diag run trend <dir>` |
| `fix_check start / cleared / status / recipe` | Did the repair hold? `start --codes … --odometer N` records the repair and a baseline scan in `vehicles/<slug>/fixes.json`; `status` judges each code on later scans: held (monitor ran, code stayed away) / waiting (what's missing + drive recipe) / didn't hold (back as pending or stored, or Mode 06 failed), and why each permanent code is still there. `--apply --odometer N` updates the profile and repair log. Use **`/fix-check`**. Works as `./diag <v> fix_check` or `./diag run fix_check <cmd> <dir>` |
| `cold_check <dir> [log.csv] [--warm CSV] [--json]` | Cold-start verdict from a saved log (no adapter, safe while logging): start captured or missed, soak (coolant vs intake air), crank, idle flare, warm-up rate and thermostat plateau, time to closed loop (PID 0x03 or inferred), cold vs warm trims and λ per bank, volts |
| `misfire check/swap/verdict <dir> [scan] [--json]` | Misfire verdicts from saved scans (no adapter): Mode 06 per-cylinder counts → worst cylinder or "spread" (lean path); `swap` writes a coil/plug swap plan for the engine layout (`misfire_swap.json`, steps with spoken cues: `./diag <v> misfire say N`); it never picks a misfiring or coded cylinder as a target (an explicit `--coil-to`/`--plug-to` is taken as given, except the cylinder under test, which is refused); `verdict` re-reads the next scan: coil / plug / injector / stayed / gone. `check --json` has `misfires_ruled_out` for `/catalyst`. See **`/misfire`** |
| `cat_check <dir> [cruise.csv] [--test-b LOG] [--json]` | Catalyst verdict per bank from saved data (no adapter): Mode 06 0x21/0x22 now and its trend with headroom, downstream vs upstream O2 switching at steady cruise (ratio), and the gate: runs `misfire check` and `lean_check trims` and refuses a converter until both are clear, naming which to fix first; then the converter's location and dealer-only note from the profile. See **`/catalyst`** |
| `lean_check trims/spray <dir> [file] [--json]` · `lean_check mark "SPOT"` | Lean / vacuum-leak verdicts from saved data (no adapter): `trims` classifies test B (or a cruise log) as vacuum_leak / fuel_or_maf / rich / normal with scope (both banks, one bank); `spray` finds spray-test hits (wideband λ, else STFT) with MAF steady and lines them up with marks; `mark` (run as `./diag <vehicle> lean_check mark`) timestamps each spray |
| `cooling_check <dir> [log.csv] [--soak-hours H] [--ambient C] [--json]` | Cooling verdict from a saved log (no adapter): coolant sensor believable? (vs intake air after a soak, −40/130 °C, jumps), thermostat (cold_check's warm-up curve + drop at cruise), fan cycling at parked warm idle, peak at speed, running hot (sustained over 105 °C) and overheating (110 °C) |
| `evap_check scan/log/monitor <dir> [file] [--json]` | EVAP verdicts from saved data (no adapter): evap codes + Mode 06 evap tests in plain words; purge windows vs tank pressure with a pattern verdict; why the evap monitor is incomplete (clears, fuel ¼–¾, soak estimate) |
| `clear_check [<dir>\|scan] [--for buyer\|owner] [--speak] [--json]` | Were the codes cleared recently? From the newest scan (no adapter): clean / recently cleared / can't tell, with miles and warm-ups since the clear, monitors not ready, permanent codes with no stored code, and a counter drop since the last scan. Thresholds live in `tools/clear_check.py`; `scorecard fill-obd` uses the same verdict. Works as `./diag <v> clear_check` |
| `drive_notes run <dir> <recording> [--start HH:MM:SS] [--apply]` | Driver narration (`--start` = when the recording began; else read from the file): transcribes a phone voice recording locally (faster-whisper), aligns remarks to the drive log, checks idle/accel/brake/cruise/reverse against the data → `reports/<date>_drive-notes.md`, `<log>_annotated.csv`; `--apply` saves the remarks into scorecard.json with a per-check suggestion but sets no check from words (only a flare in the data). Then **`pending`** lists the undecided remark × check readings with ready commands, and you read the whole transcript and record each from context with **`decide <dir> --at HH:MM:SS --check <id> --as warn\|ok\|neutral --quote "their words"`** (quote must be in the remark; ok only fills a pending check; a re-decide replaces and undoes the earlier one). Undecided remarks add no red flag |
| `charging check <dir> [log.csv] [--marks F] [--json]` | Battery / alternator / overcharging / wiring verdicts from a charging log and its step marks (no adapter). Also reads plain `obd_log` CSVs (running volts only). The car-facing parts are `./diag <v> charging log` (fast volts logger, key off OK) and `charging guide` (spoken steps, writes `<log>_marks.txt`): see **`/charging`** |
| `maintenance due [<dir>] --odometer N [--severe] [--explain] [--json]` / `log <item> --odometer N [--date D] [--note TEXT]` / `show` | Maintenance due list for this car's engine: overdue / due / unknown (no record) / ok, with the next due mileage and date (whichever comes first). Schedule = `vehicles/<slug>/maintenance.json`, built from the owner's manual with a source URL per interval (example: `examples/2012-ford-fusion/`); history = `repair-log.csv` work_done: a row counts only when it says the work was done ("Oil change", "Replaced spark plugs"), one done job per row; a row saying declined/recommended/scheduled/not done, or a to-do ("Replace spark plugs", "Oil change soon"), counts for nothing; `--explain` shows which row each item matched ("(from free text)" when it wasn't tagged). **Log done work with `maintenance log <item> --odometer N` so it's read exactly** (it appends a `[maint:<item>]` row; unknown item ids are refused; an odometer below the log's highest is an old job and needs its `--date`). **`--odometer` comes from the owner**, never a scan or the profile. Works as `./diag <v> maintenance due --odometer N` |
| `photo <in> <out.jpg> [--max 1400]` | Convert a phone photo/screenshot (HEIC, PNG…) to a JPEG you can read: `sips` on macOS, else Pillow + pillow-heif (`requirements-optional.txt`) |
| `inspection plan/next/record/status <dir>` | Purchase-check photo walkthrough: `plan` builds the ordered checklist (engine bay → outside → underneath → inside, plus each model issue that has an `inspect` block, first in its zone) into `scorecard.json`; you read each photo and `record <step> --result pass\|concern\|fail\|not-checked --reason "…" --photo X.jpg` (reason: one line, 200 characters max) (photo stored without EXIF/GPS). Unanswered steps stay not checked in the report and `scorecard sheet`; it only makes a check worse (or pending → pass), and a milder re-answer needs `--supersede "why"`. `scorecard set` making a photo-backed concern/fail milder also needs `--supersede "why"` (kept on the check, shown in the report), and `na` is refused over any concern/fail step (photo-backed or by eye). See `.claude/skills/test-drive/inspection.md` |
| `parts gate / template / check / add / show` | Parts and fitment (**`/parts`**): `gate` says whether the data supports a part yet (no-premature-parts rule), then a lookup with sources goes in `<vehicle>/parts.json` (OEM and aftermarket numbers, dealer-only, approximate prices, stock; never the owner's location). `add` runs on a vehicle dir (with `profile.md`) and each `--evidence` file must be inside it; a full VIN anywhere, a location field, a seller that isn't just a chain or site name, or an address, ZIP, store number or phone number in any field is refused. Offline: the web lookup is Claude's. Works as `./diag <v> parts` |
| `brief <test> [<test>…] / list / check` | Pre-job "bring this" brief (tools, consumables, helper, time, car state, one safety line) per hands-on test type, from `tools/briefs.json`. Skills send it before their first hands-on step; `check` fails when a skill shows an unknown test type or a hands-on skill shows none |

File helpers (portable stand-ins for newest-file, wait-for-file/row and tail shell one-liners; `<glob>` is relative to the vehicle dir, never matches `*_annotated.csv`):
`./diag <vehicle> latest "<glob>" [-n N]` (newest first) · `./diag <vehicle> wait "<glob>" [--active] [--until 't_s>=120'] [--until 'event!=fan-cycle'] [--timeout S]` (blocks until a matching file exists, `--active` = written in the last 15 s, `--until` = its last row meets the condition; prints the path; quote `--until` values, and in Windows cmd/PowerShell use the word form `t_s:ge:120`, since cmd treats `>`/`<` as redirection) · `./diag <vehicle> tail "<glob>" [-n 5]`.

`./diag` keeps the computer awake while `obd_log`, `leak_hunt`, `charging log` and `obd_tool live` run (macOS `caffeinate`, Linux `systemd-inhibit`, Windows `SetThreadExecutionState`). **The laptop lid must stay open.**

## Diagnosing a problem (owned car)
Check engine light, a symptom, or "what's wrong with my car" → **`/check-engine`**. It triages broad → narrow (safety first, root causes before symptoms) and hands off to specialized skills: **`/evap-leak`**, **`/cooling`** (P0128/P0217, overheating, no heat, fan), **`/cold-start`** (test A: soak check, key-on scan, a logger that waits for the car and cues the crank, warm-up/thermostat, closed loop, cold trims), **`/charging`** (guided battery/alternator test: resting, crank dip, idle, loaded idle, 2,000 RPM; optional drain check with a multimeter), **`/lean-vacuum`** (P0171/P0174, high idle trims: test B verdict, guided spray test, spray-drift checks), **`/misfire`** (per-cylinder Mode 06 counts, guided coil/plug swap, verdict) and **`/catalyst`** (P0420/P0430: Mode 06 trend, O2 switching, no converter until misfires and lean running are fixed) exist; sensor-circuit is planned (template in `.claude/skills/check-engine/reference.md`).

After a repair or a code clear → **`/fix-check`**: record the repair, give the drive recipe for each code's monitor, then a per-code verdict on every later scan.

## Used-car purchase checks
For a car the owner is thinking of buying, use the three project skills in order: **`/car-intake`** (listing → `vehicles/prospects/<date>-<year>-<make>-<model>/scorecard.json`, research, pre-drive price ladder) → **`/test-drive`** (key-on scan for cleared codes, cold start, watched drive, hot scan, inspection) → **`/car-grade`** (repairs, price-dependent grade, published HTML report). The contract (layout, schema, checks, grading, CLIs) is `docs/purchase-check-spec.md`. Reference case: `examples/2012-ford-fusion/` (C− at $2,860).

## Car file: diagnostics that outlive this machine
So another Claude session (phone app, claude.ai, another computer) can pick up a car while the Pi or laptop is off, each vehicle has a **Google Drive folder** `car-diag · <slug>` kept up to date with **your Google Drive connector** (no rclone, no keys):
- **Car file** = a Google Doc `<year make model>: car file` in that folder. Sections in order: Status and next action · Codes and readiness (latest scan) · Baselines (trim table, Mode 06, volts) · Session log (newest first: date, odometer, what was done, verdicts, file names). Summaries and tables only; show only the last 6 VIN characters. Create it with `create_file` (contentMimeType `text/markdown`, converted to a Google Doc) and later replace it with `update_file`. Record it: `./diag <v> cloud car-file <id> <url>`.
- **Raw files** (profile, scans, CSV logs, reports, recordings): run `./diag <v> cloud plan`. It prints one JSON line per action. For `mkdir`, create a folder (`application/vnd.google-apps.folder`, parent = `parent_id`), then `cloud mark <rel> <id>`. For `create`, call `create_file` with `parentId` = the folder id, `title`, `contentMimeType` = `mime`, `disableConversionToGoogleType: true`, and **`base64Content` = the line's `ref`**; then `cloud mark <rel> <id> --sha256 <the line's sha256>` (the hash that was uploaded; `mark` refuses a file without it). For `update`, use `update_file` on `id` the same way. **Never paste file contents into a tool call:** the `ref` (sha256:<hex>:<path>) makes the app upload the file itself. Re-run `plan` until it says up to date.
- **When:** at the end of every session (after the report and profile update), before `pi/power.sh off`, and when the owner says "update the car file" or "back up". `./diag <v> cloud status` shows what's pending. No Google Drive tools in this session → say so and carry on locally.
- **Picking up elsewhere:** read the car file first, then open raw CSVs from the folder with the Google Drive connector. Back on the Pi, `profile.md` is the source of truth: merge in anything newer from the car file.

## Decision log (always)
This workspace is a prototype of an **OBD AI product for mechanics and DIYers**. During every session, keep `devlog/YYYY-MM-DD.md` up to date (format in `devlog/README.md`).
- Record each meaningful decision: the situation, what you did, why, the outcome, a verdict (✅/⚠️/❌), and a product note.
- Log mistakes honestly, including your own.
- At the end of the session, update `devlog/product-insights.md`.

## Ground rules
1. **Read-only by default.** Modes 01, 02, 03, 05, 06, 07, 09, 0A and informational `AT`/`ST` commands only. Never clear codes, run actuator tests, or send Mode 22/UDS/programming commands unless the owner explicitly asks in this session. Clearing codes resets the monitors and erases history. Clear once, after a repair, with approval.
2. **Safety:** nobody operates the laptop while driving. Start the logger before driving and stop it after parking, or let a passenger run it. Run the engine only outdoors or with ventilation. When spraying carb cleaner on a hot engine: short bursts, away from exhaust manifolds and belts.
3. **Verify the VIN** against the profile every session. Get the **odometer from the owner** (it isn't available over OBD), and never guess it.

## Communication style (owner preference)
- Ask **what has changed since last session** (parts, codes cleared, miles) before diagnosing.
- **One clear next action**, then a short "after that" line. Keep it short enough to read on a phone at the car.
- **Don't recommend buying parts until the data supports it.** Check local availability and fitment before sending the owner to a store. Say plainly when a part is likely dealer-only.
- Convert values into real units and explain them in plain language. Look up specs yourself instead of saying "find a diagram."
- If a step needs special tools, a helper, or a shop, say so up front and offer the simplest alternative.
- Before a hands-on test, send its **bring-this brief** (`./diag run brief <test>`; `./diag run brief list` shows the tests) so a session isn't cut short by a missing can of carb cleaner.
- For hands-on and timed steps (spray, press, "hold 2,500 RPM", let go), **speak the cue** with `./diag <vehicle> cue` (run it in the background when it waits on a log) and also write it in chat. Spoken text: a few words; details stay in chat. Don't speak routine progress.
- **Voice is a switch:** `./diag voice on|off` (saved in `.car-diag.json`, git-ignored; `CAR_DIAG_VOICE=0/1` overrides). It covers cues, `leak_hunt` and drive alerts. When it's off everything is printed only, so keep the chat cue. Respect the owner's setting; don't turn it back on yourself.

## Standard procedure
1. **Connect:** `obd_tool probe` (expect ~12.4–12.7 V engine off, 13.5–14.5 V running).
2. **Snapshot:** `obd_tool scan`. Diff the codes against the last report: what's new, what's gone, what changed type.
3. **Live tests** with `obd_log`, easiest first:
   - **B. Warm idle → 2,500 → idle** (coolant ≥ 85 °C): 2 min idle, 60 s at ~2,500 RPM, 2 min idle.
   - **C. Cruise:** 10+ min including 5+ min steady at 45–65 mph. Have a passenger mark the steady start and end times.
   - **A. Cold start:** use **`/cold-start`**. After a 6+ hour soak: car, odometer and the key-on scan **before** anything else (the scan must finish first: one process owns the port). Then `./diag <v> obd_log cold_start 900 --wait 300 --cue "Logging. Start the engine."` in the background, and the owner cranks **only after the cue** (or you see a first row with rpm 0). Read it with `./diag run cold_check <log>`.
4. **Pinpoint** (if a vacuum leak shows): `leak_hunt` at warm idle while spraying carb cleaner at one suspect spot at a time. Confirm any hit with a repeat spray.
5. **Report:** write `reports/YYYY-MM-DD_report.md`, append to `repair-log.csv`, update the profile's **Current status**, then update the **car file** in Google Drive (below).

## Analysis rules
**Fuel trims**
- Total = STFT + LTFT. Within ±10% is normal, and above +15% is a significant lean correction.
- **High at idle, normal at 2,500/cruise → vacuum leak.** **High everywhere / worse under load → fuel delivery or MAF under-reading.**
- Both banks equal → shared cause (plenum, MAF, fuel pressure). One bank leaner → bank-specific (injector, runner/port leak, exhaust leak ahead of the upstream sensor).
- **If STFT is pinned at its max (+50% or so), it can't move.** Use wideband λ (PIDs 0x34/0x38) instead: λ > 1.05 with trims maxed means the engine really is lean.

**Wideband λ:** closed loop should hover 0.97–1.03. λ high on only one bank → that bank has the problem.

**Downstream O2 / catalytic converter:** at steady cruise a healthy converter holds the downstream sensor fairly steady at 0.6–0.8 V. Count how often it crosses 0.45 V: if the downstream sensor switches about as often as the upstream one, the converter isn't storing oxygen. Compare banks. Mode 06 catalyst MIDs 0x21/0x22 (lower is better). **Don't recommend a converter until misfires and lean running are fixed.**

**Catalyst temps** (`cat_b1_C`/`cat_b2_C`, PIDs 3C/3D) are a PCM model on cars without catalyst temperature sensors, and may be one value for both banks (the Fusion's are identical in every log, #83). Never use a bank difference, or the lack of one, as evidence. Once checked on the car (`./diag <v> cat_temp_capture`, see `tests/fixtures/cat_temp/README.md`), the profile line gets the typed marker `[cat_temp:shared checked YYYY-MM-DD]`; only that marker, never prose, makes `cat_check` call it one shared value.

**Misfire:** Mode 06 MIDs 0xA2+ (per cylinder, TIDs 0x0B/0x0C). One cylinder → plug/coil swap test, then injector, then compression. Spread across cylinders → think lean mixture. Use **`/misfire`** (`misfire check`, `swap`, `verdict`).

**Evap:** standard OBD can't actively test it. Use the Mode 06 evap MIDs (0x3A 0.090", 0x3B 0.040", 0x3C 0.020", 0x3D purge) and PID 0x32 behavior during purge. The monitor usually needs an overnight cold soak with the tank between ¼ and ¾ full.
- **Evap codes (P0455/P0456/P0442/P0457, gas smell, code after fueling):** use the `/evap-leak` skill (Fusion reference case in `.claude/skills/evap-leak/reference.md`).

**Manufacturer-enhanced data** (ABS/BCM codes, Mode 22): recommend the OEM tool's PC software (e.g. FORScan for Ford, Windows-only) and read its exported report.

## Lessons from past sessions (tooling quirks)
- **macOS:** the FTDI device shows up as `/dev/cu.usbserial-<serial>`. macOS's built-in AppleUSBFTDI driver works, and the port may take a moment to appear after plugging in. (Untested: **Windows** shows it as `COMn` under Device Manager → Ports (COM & LPT); **Linux** as `/dev/ttyUSB0`, and the user needs the `dialout` group.) `./diag <v> obd_tool ports` shows what was found.
- The **first OBD request each session returns `SEARCHING...`** while the protocol is detected. Send `0100` with a long wait before timed reads.
- Use **`ATH1`** (headers) for DTC reads. Multi-frame (ISO-TP) replies must be reassembled per ECU, or the codes come out garbled.
- **Idle-up cycles** (e.g. radiator fan load) show as MAF doubling and RPM rising for about 5 s every 30–45 s. They aren't leaks. Separate leak hits from these by checking that MAF stayed steady.
- python-OBD's freeze-frame helpers returned nothing. Read Mode 02 raw (`02 <PID> 00`).
- Log files are timestamped (`YYYY-MM-DD_HHMM_*.csv`) so restarting a tool never overwrites an earlier run (a same-minute restart gets `_2`, `_3`…). A same-day restart once wiped a 20-minute leak-hunt log.
- **Spray drift:** carb cleaner reaches neighboring joints, so a hit at one spot can come from a nearby leak. Confirm the location with a repeat spray, a press/wiggle test, or by taping the joint and re-spraying.
- Cue timers should look for the log file only after it exists. Better: cue by hand from the latest log row, which must show no `fan-cycle` event.
- **One process owns the serial port.** While a logger runs, no `probe`/`scan`/`raw`: answer questions from the CSV tail. Run loggers in the background (`run_in_background`) through `./diag`, which keeps the computer awake. The harness blocks foreground `sleep`; wait with a background `./diag <v> wait …` or the Monitor tool.
- **Don't hand-roll adapter wait loops.** A Pi test (2026-12-01) used `until ls /dev/ttyUSB* /dev/ttyACM*`; `ls` fails if *any* glob has no match, so it waited forever and missed the cold start. Use `obd_log --wait`.
- **Stopping a background tool:** TaskStop, `drive stop`, or kill by PID. `pkill -f "<pattern>"` run inside `bash -c` matches its own shell and kills itself first (exit 144). If you must, use `pkill -f '[o]bd_log'`.
- **Monitor expires after 30 min max.** Re-arm it on expiry; the watcher must start at the current end of the file, not replay old rows.
- **Live drives: alert-only messages.** A per-minute summary in chat was noisy (2026-12-01). Message on alerts and watchlist hits; stay silent on quiet ticks.
- **Slow PIDs (speed, coolant, volts) are read about 1 row in 4.** Forward-fill them before windowing by speed, or idle/cruise windows come out wrong (the first idle analysis on 2026-12-01 was skewed this way).
- **Do the key-on scan before the engine starts** on a car you're evaluating: miles/warm-ups since clear, readiness and permanent codes reveal a recent code clear. The 12-01 drive skipped it and scanned only hot.
- **Clearing codes:** save a scan first, confirm key on / engine off from voltage and RPM (not "ready"), expect `7F 04 78` (pending) then `44`, re-read codes. Permanent codes stay until their monitor passes. Use `obd_tool clear --yes`, never `raw 04`.
- **Grade a purchase by price**, not pass/fail: as-is value = good-condition value − shop repair cost. Market numbers from search snippets are approximate; label them, and open every page you cite.
- **Drive narration:** `obd_log` test names containing "drive" read speed and throttle every row (otherwise ~1 in 4). faster-whisper's own audio decoder breaks on PyAV ≥ 15, so `drive_notes` decodes with ffmpeg. Transcribe each VAD speech chunk separately (whole-file VAD glues remarks minutes apart and smears their times), and prime whisper with drive words (else "Hard brake" → "Heartbreak").
- **A one-sample throttle spike isn't a WOT test.** Judge full-throttle fueling only when commanded λ (PID 44) drops below 1.0, and compare measured to commanded.
- **On a Raspberry Pi** (see `docs/raspberry-pi.md`): shut down or reboot **only when the owner asks in this chat**, never on your own (e.g. not to "fix" something). `.claude/settings.json` makes these commands ask for confirmation; never work around that. When asked, first stop any `drive`/logger cleanly, update the car file if this session changed anything, warn that this chat ends, then run `pi/power.sh off` (or `reboot`). If it asks for a password, `pi/power.sh setup` hasn't been run: the owner runs it once from SSH or a Connect shell.
- **`drive` runs its pieces detached** (state in `logs/.drive.json`), so it survives SSH/phone drops; stop them with `drive stop`, not TaskStop. The mic records Matroska (`.mka`) so a power cut mid-drive still leaves a readable file. Testing `--speak` on a Mac really talks: `say` is in `/usr/bin`.
