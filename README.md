# car-diag

Diagnose your car, or check one you're thinking of buying, with a $100 OBD-II adapter, a laptop and [Claude Code](https://claude.com/claude-code).

You plug in, say what's going on ("check engine light came on", "I'm at the seller's car"), and Claude runs the scans and live tests. It explains the results in plain language and narrows down to a likely cause, a grade, or "this needs a shop". You stay hands-on (spraying, pressing, driving) and Claude watches the data.

It grew out of fixing a 2012 Ford Fusion: two intake vacuum leaks found by spraying carb cleaner while a script called out "hit, bank 1", plus a bad catalyst and an evap leak. A used-car test drive of the same car later turned into a graded purchase report.

> **Read-only by default.** The tools only read data (OBD modes 01/02/03/05/06/07/09/0A). Clearing codes needs an explicit `--yes` and only runs key-on, engine-off. Nothing writes to the car's computer. This is a helper, not a mechanic. Check safety-critical work with a professional.

## What you need
- **Claude Code** for the skills. It needs a paid Claude plan (a subscription or API billing). The tools also work on their own from the command line, no Claude needed: see [Try it without a car](#try-it-without-a-car).
- **An OBD-II adapter.** Built and tested with an **OBDLink EX** (USB, FTDI, STN2232, ELM327-compatible). Other USB ELM327/STN adapters should work: port detection picks up FTDI, CH340, CP210x and Prolific USB serial chips, or a port whose name says OBDLink, STN, ELM327 or OBD. **Bluetooth and Wi-Fi adapters are untested.** The tools open a serial port only, so a Wi-Fi (TCP) adapter won't connect; a Bluetooth adapter paired as a serial port might, with `--port`.
- **A computer:** macOS (tested with a car), Linux or Windows (should work, untested with hardware). See [Platforms](#platforms). Or a **Raspberry Pi** in the car ([docs/raspberry-pi.md](docs/raspberry-pi.md)): the tools run offline, but talking to Claude needs internet, e.g. your phone's hotspot.
- **A car from 1996 or later** (US OBD-II). Built on a CAN car (2008+). Older protocols should work through the adapter's auto-detect but are untested. EU (EOBD) cars: the generic modes will likely work, but that's untested.
- **Ford for the extras.** Manufacturer-enhanced data (Mode 22 values, other modules' codes) has a Ford profile only so far. Every other make gets generic OBD-II. NHTSA recall and complaint lookups are US-only.
- **Python 3.10+.** Optional: **ffmpeg** for voice-recording drive narration.

## Setup
```sh
git clone <this repo> car-diag && cd car-diag
./setup.sh                 # macOS/Linux: venv + dependencies   (Windows: .\setup.ps1, see Platforms)
claude                     # start Claude Code here; CLAUDE.md and the skills load automatically
```
Then just talk to it: *"New car: 2015 Honda Civic, check engine light is on, adapter's plugged in."* For a new vehicle, Claude creates `vehicles/<year-make-model>/` with a profile and does a baseline scan.

## Try it without a car
`examples/2012-ford-fusion/` is a real car's data (VIN masked). After `./setup.sh`, these run with no adapter and change no files:
```sh
./diag list                                              # vehicles, examples and tools
./diag run lean_check trims examples/2012-ford-fusion    # idle vs 2,500 trims → "vacuum leak, both banks"
./diag run cat_check examples/2012-ford-fusion           # bank 2 converter failing, but fix the vacuum leak first
./diag run trend examples/2012-ford-fusion               # Mode 06 results over time: catalyst bank 2 getting worse
./diag run clear_check examples/2012-ford-fusion         # were the codes cleared recently? (no: 1,212 mi ago)
./diag examples/2012-ford-fusion module info             # the Ford make profile: modules and Mode 22 values
```
To grade it as a purchase and render its HTML report, see [examples/README.md](examples/README.md). `scorecard grade` and `render` write into the example folder (`scorecard.json`, `reports/`); `git checkout examples/` undoes that.

**Without Claude:** every tool runs from the shell the same way. `./diag help` lists the commands.

## Skills (`.claude/skills/`)
| Skill | When | What it does |
|---|---|---|
| **`/check-engine`** | The light came on, or the car runs badly | Starting point for diagnosis. Intake and safety stops, key-on scan, sorts the codes into families (safety first, root causes before symptoms), then runs the easiest test that separates the suspects and follows its "if X → Y" branch until the data names a cause, a specialized skill, or a shop. |
| **`/cold-start`** | After the car sat 6+ h; hard start, rough or smoky when cold, slow warm-up (P0128) | Key-on scan first, then a logger that waits for the car and says "start the engine" once it's recording, so the start is never missed. Asks what you heard and saw in the first seconds, then reads the warm-up curve, thermostat, time to closed loop, cold-idle trims per bank and charging. |
| **`/misfire`** | P0300–P0316, flashing check engine light, rough idle or shaking | Per-cylinder misfire counts from Mode 06 name the worst cylinder (spread across cylinders → lean mixture instead). A spoken, guided coil/plug swap for that engine's layout, one drive, a re-scan, and a verdict: coil, plug, or stayed (then injector, then a compression test). |
| **`/charging`** | Battery light, slow crank, battery keeps dying, P0562/P0563/P0620s | Spoken 5-minute test: key-off resting volts, cranking dip, idle, idle with loads on, 2,000 RPM, each logged and labeled; then a battery / alternator / overcharging / wiring verdict. Optional parasitic-drain check (needs a multimeter). |
| **`/cooling`** | P0128, overheating, gauge high or dropping on the highway, no cabin heat, fan never on | One log (warm-up, a short drive, 10 min parked idle) read for the coolant sensor, thermostat, fan cycling and temperature under load. |
| **`/evap-leak`** | P0455/P0456/P0442/P0457, gas smell, "gas cap code" | Evap tests from Mode 06, tank pressure during purge, a check of whether the evap monitor could run, then physical checks from cheapest up (cap → hoses → tank side → smoke test). |
| **`/lean-vacuum`** | P0171/P0174, high fuel trims at idle, "vacuum leak" | Test B (warm idle → 2,500 → idle) read by `lean_check`: vacuum leak, fuel/MAF, one bank, rich or normal. Then a guided carb-cleaner spray test (spoken on cars with wideband sensors, marked sprays read from short-term trim on others) and spray-drift checks before naming a joint. |
| **`/catalyst`** | P0420/P0430, "do I need a new cat?" | Mode 06 catalyst test per bank with its trend and headroom to the limit, downstream vs upstream O2 switching at steady cruise, then a hard gate: no converter while misfires or lean running remain (it says which to fix first). Once clear: where that engine's converter sits and whether it's typically dealer-only. |
| **`/parts`** | A skill's data named a part: "what part do I need", "where can I buy it" | Gates the part on the diagnosis first (no parts before the data supports them), then finds the OEM number, aftermarket equivalents, dealer-only or not, approximate prices and stock near you, each with its source. Saved to `parts.json`. |
| **`/fix-check`** | After a repair or a code clear; "did my fix work?", monitors not ready | Records the repair and a baseline scan, gives a plain drive recipe for each code's monitor, then on every later scan says per code: fix held, still waiting (and what's missing), or didn't hold. Tracks permanent codes until they erase. |
| **`/car-intake`** | Before seeing a used car | Turns a marketplace listing into a scorecard: known problems for that model, NHTSA recalls and complaints, market value, questions for the seller, and a price ladder for the drive. |
| **`/test-drive`** | At the seller's car | Key-on scan for recently cleared codes, cold start, a logged drive watched live (alerts only), optional voice narration, hot scan, and a guided inspection. |
| **`/car-grade`** | After the drive | Repair estimates, a **price-dependent grade** (as-is value = good-condition value − repair cost), and a published HTML report. Plus a one-screen phone offer sheet for the seller talk: top red flags with repair costs, opening offer, target, walk-away. |

More specialized diagnostic skills are planned: sensor circuit. `check-engine/reference.md` has the template.

## Tools (`tools/`)
One runner, `diag`, for everything (`diag.py`; `./diag` on macOS/Linux/Git Bash, `.\diag.cmd` in Windows cmd/PowerShell, or `python diag.py` anywhere):
- `./diag <vehicle> <tool> [args]`: car-facing tools, run inside `vehicles/<vehicle>/` so output lands there. `<vehicle>` can also be a path, e.g. `examples/2012-ford-fusion`.
- `./diag run <tool> [args]`: tools that take paths (scorecard, previsit, inspection, evap_check, cold_check, cooling_check, clear_check, lean_check, misfire, cat_check, charging check, maintenance, parts, scan_data, nhtsa, drive_watch, drive_notes, trend, fix_check, brief, photo), run from the repo root.
- `./diag list`; and file helpers `./diag <vehicle> latest|wait|tail "<glob>"` (see `./diag help`).

It uses the venv's Python, and keeps the computer awake while `obd_log`, `leak_hunt`, `obd_tool live` and `charging log` run.

**Speech on/off:** `./diag voice off` silences every spoken cue and alert (they're still printed); `./diag voice on` turns it back on, `./diag voice test` checks the speaker. `CAR_DIAG_VOICE=0` or `1` overrides it for one shell.

| Tool | What it does |
|---|---|
| `obd_tool ports / probe / scan / raw / clear --yes` | List serial ports (never opens one). Adapter check. Full scan: VIN, codes per ECU, readiness, freeze frame, Mode 06 → markdown report plus a JSON twin for other tools. Raw read-only commands (key off: one `KEY OFF:` line, the rest skipped, exit 3; `--wait S` waits for key on; adapter silent: `NO ANSWER:`, exit 4). Guarded code clear. |
| `module info / probe / read / discover` | Manufacturer-enhanced values (Mode 22) from the engine computer through the car's make profile (Ford first: transmission temp, per-cylinder misfire, head temp, cam timing, generator command). Read-only: a core allow-list guard refuses writes, clears, sessions, security access and actuation, and no make profile can widen it. `probe` records which values this car answers; `read` saves a markdown report plus a JSON twin. `module discover` lists which of the make profile's modules answer, with part numbers, and saves that with the vehicle. `obd_tool scan --modules` adds every module's trouble codes (ABS, airbag, cluster...; UDS 19 02) to the scan, next to the engine codes. On a Ford both also reach the MS-CAN body bus (pins 3/11: body module, audio, climate, front controls) through the OBDLink EX's own transceiver switch, car parked, and always put the adapter back on HS-CAN. Cars without a make profile stay generic OBD-II |
| `car_checks` | One guided pass at the car through the open hardware checks (#78–#86): key on, warm idle, a 15-minute drive, then the upload and Pi checks. It runs the existing tools one at a time, grades each check pass / fail / needs a look / skipped from their own output, and writes `reports/<date>_car-checks.md`. `--resume` continues after a replug or Ctrl-C. See [Car checks](#car-checks) |
| `obd_log <test> [secs]` | Multi-PID logger at about 2 Hz (trims, MAF, wideband λ, O2, temperatures, speed...) → CSV. `--enhanced` adds the make profile's Mode 22 values as extra columns ([Enhanced log columns](#enhanced-log-columns)) |
| `leak_hunt [min]` | Spoken vacuum-leak detector for carb-cleaner spraying ("Hit, bank 2"). Currently needs two banks with wideband sensors. |
| `drive start [--enhanced] / status / stop` | One command for a no-screen drive: logger, spoken alerts and a cabin-mic recording; `stop` lists the drive's [captures](#captures-evidence-when-something-happens) and transcribes and lines the notes up with the log |
| `auto_drive run / status / settings` | Pi key-on watcher: starts `drive start` when the car turns on and `drive stop` after it's off; `status` shows missed drives and advice ([setup](docs/raspberry-pi.md#start-the-log-automatically-optional)) |
| `drive_watch` | Live drive watcher: alert lines for overheating, charging, lean at speed, logger stopped, and a new capture ("New engine code. Saved."). `--speak` says them out loud |
| `drive_notes` | Phone voice-recording narration: local transcription, lined up with the drive log; checks what you said against the data |
| `cold_check` | Cold-start verdict from a saved log: start captured or missed, soak, crank, flare, warm-up and thermostat, closed loop, cold vs warm trims, volts |
| `lean_check trims / spray / mark` | Test B verdict (vacuum leak, fuel/MAF, one bank, rich, normal), spray-test hits from a saved log with or without wideband, and spray timestamps |
| `charging log / guide / check` | Charging test: fast battery-volts logger (works key off, catches the crank dip), spoken step guide that writes step marks, and battery / alternator / overcharging / wiring verdicts from the saved log |
| `cooling_check` | Cooling verdict from a saved log: coolant sensor believable, thermostat, fan cycling at idle, temperature under load, overheating |
| `trend` | Better or worse over time: Mode 06 results, warm-idle and cruise trims, cruise λ and charging volts by date, with limits; flags what moved toward its limit. `--json`, `--chart` (SVG/HTML). Earlier readings from other tools go in the vehicle's `history.csv` |
| `misfire check / swap / verdict / say` | Misfire counts per cylinder and a verdict (`misfires_ruled_out` in `--json`), a coil/plug swap plan with spoken steps (never picks a misfiring cylinder), and the after-swap verdict |
| `cat_check <dir> [cruise.csv] [--test-b LOG]` | Catalyst verdict per bank (Mode 06 + trend, O2 switching ratio at cruise) and the misfire/lean gate before any converter (`--json` for skills) |
| `cat_temp_capture [--rounds N]` / `run cat_temp_capture verdict <file>` | Catalyst temps 3C/3D: one shared PCM value or a logger mix-up (#83)? Key on, warm idle: sends only `ATH1 0100 0105` and rounds of `013C 013D 013C3D`, saves the replies (no port/serial) to `scans/<date>_cat_temp_capture.txt` and prints car / logger_multi_pid / logger_decode / inconclusive (fewer than 3 complete rounds, or a value outside 0–1,200 °C). Steps: `tests/fixtures/cat_temp/README.md` |
| `fix_check start / cleared / status / recipe` | Did the repair hold? Per-code verdict from the scans since the repair (monitor ran, code back, Mode 06), permanent codes with the reason they remain, drive recipes per monitor |
| `scan_data convert / show` | Turns older markdown scans into the JSON twin the analysis tools read (never overwrites one from `obd_tool`) |
| `evap_check scan / log / monitor` | Evap verdict from a scan, purge-window analysis of a log, and "could the evap monitor run?" |
| `clear_check` | Were the codes cleared recently? Clean / recently cleared / can't tell from a key-on scan, with the evidence (miles and warm-ups since the clear, monitors not ready). `--for owner` wording, `--speak`, `--json` |
| `parts gate / template / check / add / show` | Parts and fitment: gates a part on the diagnosis (no parts before the data supports them), then saves the cited lookup (OEM and aftermarket numbers, dealer-only, approximate prices, stock) to `parts.json`. The `/parts` skill does the web lookup |
| `scorecard` | Purchase-check scorecard: init, fill from OBD, set checks, grade, render HTML, `sheet` (phone offer sheet: opening, target, walk-away, top red flags, same numbers as the report), `compare` (two or more prospects side by side, ranked by price + shop repairs) |
| `scorecard handoff` | One-page mechanic handoff for the pre-purchase inspection: what OBD already cleared (with evidence), red flags to confirm on a lift, and the checks only a lift can do. Printable, phone-readable, no price, VIN last 6 only |
| `previsit` | Before the trip: seller message, title / history-report checklist, and the seller's answers recorded as typed facts → scorecard. A code clear the seller admits grades "can't judge yet" (25% of value held back) until the key-on scan |
| `nhtsa` | NHTSA VIN decode, recalls, complaints (free public API) |
| `cue` | Spoken cue for a hands-on step: `cue "Hold 2,500" --for 60 --then "Let go"`, or wait for a log condition first (`--when logs/*.csv --until 'event!=fan-cycle'`). Every cue (and every spoken alert) is also printed as `CUE HH:MM:SS text`. `cue --stats` speaks the newest scan, or that day's newest key-on scan (light, codes, monitors not ready, volts) from files only |
| `brief` | What to bring before a hands-on test (tools, consumables, helper, time, one safety line), one shared definition per test in `tools/briefs.json`: `./diag run brief leak-hunt`. `check` validates the skills against it |
| `cloud` | Pushes `devlog/` and each owned car folder (with `profile.md`; prospects stay local) to your private repo `car-diag-devlog` (`devlog/`, `profiles/<car>/`) with a deploy key, so another Claude session can pick a car up while the Pi is off. `cloud sync` (also run in the background by `drive stop`; queued with no network, retried at boot), `cloud pull` (bring in files changed elsewhere; text changed on both sides is merged, lines both machines added at the end and devlog entries from two machines are both kept; edits that overlap are listed with the repo's copy in `<file>.remote` and settled with `cloud resolve`, never overwritten), `cloud status` / `cloud pending` list files not pushed yet; `pi/power.sh off` refuses while any are waiting (`--anyway` overrides). Audio/video and files over 10 MB are never pushed. One-time setup: docs/raspberry-pi.md, "Back up to the private repo" |
| `maintenance` | Maintenance due list: overdue / due / unknown / ok for the car's engine at the owner's odometer (`due --odometer N`), from a cited per-vehicle schedule (`maintenance.json`) and `repair-log.csv`. `--explain` shows which log row each item matched (log one done job per row, named plainly in `work_done`, e.g. "Oil change"). `log <item> --odometer N` appends a `[maint:<item>]` row that is read exactly. `show` prints the schedule and sources |
| `photo` | Phone photo/screenshot (HEIC, PNG...) → JPEG, with EXIF/GPS removed |
| `inspection` | Used-car photo walkthrough: an ordered checklist per model (fluids, leaks, tires, brakes, body, rust, plus that model's weak spots, e.g. the Fusion's transmission seal). Claude reads each photo; the tool records pass / concern / fail / not checked into the scorecard. Unanswered steps show as not checked, never as a pass. Overruling a photo's concern or fail by hand (`scorecard set`) needs a `--supersede` reason |

### Car checks

`./diag <vehicle> car_checks run` walks through every open car check in one visit, in the order that changes the
car least, roughly 35–45 minutes plus warm-up:

1. **Key on, engine off** (about 8 min): adapter probe, a scan that checks the VIN, module discovery (HS-CAN and
   MS-CAN), `scan --modules`, and a plain scan to show the adapter is back to normal.
2. **Warm idle** (about 20 min): it says "Start the engine and let it idle" and waits until RPM is over 400 and
   coolant is 80 °C, then runs `module probe` and `read`, two 5-minute idle logs (plain and `--enhanced`), the
   catalyst-temperature capture and its test, and a plain scan.
3. **Drive** (15–20 min): it starts the drive log and says when to go; press Enter after parking. Run from
   chat or the Pi (no terminal, or `--no-prompt`), it starts the drive and exits; after parking run
   `./diag <vehicle> car_checks parked`.
4. **Uploads and Pi** (2 min, no adapter): which Dec 2 files are still waiting for the repo sync, and the Pi auto-start
   steps to do by hand.

Bring the adapter and laptop (lid open) or the Pi, park outdoors or somewhere ventilated, and plan a 15-minute
route. A FORScan code report from the same day is useful for comparing module codes. `car_checks list` shows every
check; `--phase warm` or `--only 80,81` runs part of it; `status` and `report` read the saved results. A wrong VIN
stops everything. If a tool can't confirm the adapter is back to normal, it stops and asks you to unplug and replug
the adapter, then `--resume`. The warm-up wait depends on the coolant when the engine is first seen running, and
counts from then: 8 minutes plus 24 seconds per °C below 80 °C, 15 to 45 minutes (about 39 minutes from 3 °C in
winter); an engine never started stops it after 15 minutes. If the engine isn't warm by then it asks
whether to keep waiting (or, with no terminal, stops); `--resume` picks up the skipped or stopped phases in the same
report. One pass makes one report: while today's pass is open a plain `run` stops with the `--resume` command (a
terminal asks to continue it); a finished one points to `--resume --redo <phase>` or `--new` (a terminal asks "Start a
second pass with its own report? [y/N]"); old state is kept in `logs/.car_checks_<started>.json`. A resume or a new
pass over saved state reads RPM first: engine running, or no RPM answer at 13.0 V or more, leaves phase A for later
without a word (finish it with `car_checks run --resume --phase keyon`, engine off). When a check says to
rerun or drive again, it prints the command: `car_checks run --resume --redo warm --only 82` re-does only the warm
idle steps for #82 and re-grades those items, keeping the rest of the pass (`--redo drive` for a new drive, once
the last one is graded). A drive won't start while the last drive's logger may still be running (its log was
written in the last 30 s, or the PID it left behind is still an obd_log process). A PID from before a reboot, or
one now used by another program, no longer counts. When car_checks can't read that PID's command line it says so:
check `ps -p <PID>`, and if it isn't obd_log add `--force-drive` to the redo command. That skips only the saved-PID
check, never the 30-second one or a drive that is still logging.

On a Pi with the auto_drive watcher installed (`pi/autodrive.sh install`), pause it before the checks: it opens the
port every few seconds and starts its own drive at key on. car_checks stops before phases A-C (and before a
`--redo` of them) while the watcher looks active (`logs/.auto_drive.json` updated in the last minute, or
`systemctl --user is-active car-diag-autodrive.service`). Pause it with `systemctl --user stop
car-diag-autodrive.service`, run the checks, then `systemctl --user start car-diag-autodrive.service`. Install it
for the first time only after the pass's drive is graded.

### Captures: evidence when something happens
On a drive log (`drive start`, or any `obd_log` test name containing "drive"), the logger watches for trigger conditions and, when one fires, saves a small evidence file next to the log: `logs/<drive log>_capture_<HHMMSS>_<trigger>.json` with what triggered it, the time, the codes before and after, and the log rows from 60 s before to 60 s after (taken from the running CSV). The file is written at the moment (`"status": "collecting"`), finished once the after-window is logged (`"complete"`), or at stop with what exists (`"cut_short"`, with a note saying how much). `drive_watch` says the trigger's line ("New engine code. Saved.") if voice is on, `drive stop` lists the captures, and `cloud sync` pushes them with the rest of the vehicle folder.

The live trigger, `new_engine_code`, runs on drive logs only. It saves a capture when:
- a pending or stored code appears that wasn't on that kind's start-of-drive list (a pending code is caught within about 30 s);
- a code that was pending at the start goes stored ("pending code P0301 (ECU 7E8) confirmed: now stored"), which with two-trip logic is the usual way the light comes on mid-drive;
- the check engine light turns on, or the stored-code count rises.

Codes are told apart by ECU and code (`7E8:U0100` and `7E9:U0100` are two codes); captures name the ECU (`new_codes_ecu`, followups' `codes_ecu`). A code stored at the start is never a new code. If the light was off at the start (or its state unknown) and it comes on with no new code to explain it, that is captured once, with a note naming the start code ("no new code: P0301 (ECU 7E8) was stored at the start with the light off"); later flaps of the light are followups on that capture. With the light already on at the start, it stays silent. One new code gives one capture file and one alert. A later step of that code (pending → stored, the light it turns on, coming back after a clear) is added to its own capture as a `followup`, never to whichever capture is newest.

How it reads the car: PID 01 (light and stored-code count, columns `dtc_mil`/`dtc_count`) rides in a request with a free PID slot (slow group first, then the every-row group). Only on a car with no free slot is it sent on its own, and only when the code watch needs it (start, retries, every 30 s). Modes 07 (pending) and 03 (stored) are read at the start, when the light or the count changes, and every 30 s on the slow rows (`PENDING_EVERY_S` in `tools/capture.py`): PID 01 counts only the engine ECU's lamp codes, so other codes show only there. No other OBD modes are sent. Logs that aren't drives are unchanged: same columns, same requests.

Cost, on the fake car over a 10-minute drive against the same drive with captures off:
- quiet drive: about 0.8% fewer rows (1.2% on a car with no free PID slot);
- worst case (stored codes never readable and the count rising, so codes are re-read every 5 s all drive): 4.2% fewer rows with the Fusion's PIDs, 4.8% with a narrowband car's (`NARROWBAND` in `tests/test_capture.py`), 6.7% on a car with no free PID slot.

When codes can't be read at the moment:
- An unreadable or cut-short reply (fewer stored codes than PID 01 counts, or a bare NO DATA on CAN) is never "codes went away" and never a new code. It's re-read every 5 s, up to 6 times, then on every 30 s poll. The log says once if the start-of-drive codes couldn't be read ("captures limited").
- Each light-on or count rise is its own event. If the codes can't be read then, it gets a capture right away with a "can't tell" note (`codes_note`). If a known code could explain it (one captured earlier, or a start code), it waits without a file instead. The light coming on again with no count rise, after a light-on capture this drive, is a silent followup on that capture (no second file or alert), however long the codes stay unreadable; a code captured earlier that isn't stored yet still makes that event wait for its own capture's followup. Codes are re-read every 5 s for up to 5 minutes (`REREAD_S`), then every 30 s.
- The next complete read settles every waiting event, oldest first, giving out codes in the order they were first seen. A known code that went stored explains an event first (a followup on its own capture, at the event's moment). New stored codes then go to events that still need one (up to the count rise, within 10 minutes, `CLAIM_S`).
- When one read settles more than one event, which code came at which event can't be known: every capture and followup it settles (and the capture a followup lands on) says it's a best guess.
- A waiting event still unread after 5 minutes, or when the log stops, gets its own capture with the honest note. A count drop (codes cleared) ends an event's claim, and while codes are unreadable it marks the last stored list as possibly cleared, so a code that comes back is recognised.
- A note is never removed: later steps only add to it.

Limits, each said in the capture's `codes_note`:
- **Start list unreadable:** codes that appear before a kind's start-of-drive list can be read count as start codes. Captures made before then say "weren't readable yet".
- **Non-CAN NO DATA:** NO DATA can mean "no codes" or a lost reply. It becomes an empty start list only after 30 s of it (for stored codes, only while PID 01 counts none), and a code first read over such a list may have been there at the start ("NO DATA" note).
- **An ECU that answers late:** codes in the first reply of an ECU that didn't answer when the start list was read can't be told old from new, so they are captured (one capture per reply) with "this ECU didn't answer at the start, so this may be an old code", then known. An ECU that answered before and is silent now keeps its codes.
- **Cleared before the start list:** if PID 01's count drops before a kind's start list could be read, codes first read against that list "may be a start code returning after a clear".
- **Short before-window:** a capture made less than 60 s into the log has `before_logged_s` and a note saying so.
- **Errors:** a broken trigger list or a write error prints one "captures off" line and the log carries on.

Triggers are a data-only list in `tools/triggers.json`, so a later trigger is a new entry, not new code:

```json
{"name": "new_engine_code", "enabled": true,
 "condition": {"codes": "new_or_mil_on"},
 "before_s": 60, "after_s": 60, "say": "New engine code. Saved."}

{"name": "charging_dip", "enabled": false,
 "condition": {"all": [{"column": "module_V", "op": "<", "value": 12.8},
                       {"column": "rpm", "op": ">", "value": 500}], "for_s": 5},
 "before_s": 30, "after_s": 30, "say": "Charging voltage low. Saved."}
```

| Field | Meaning |
|---|---|
| `name` | lowercase_with_underscores, unique; used in the capture file name |
| `enabled` | only `new_engine_code` is on; `charging_dip` is an example, switched off |
| `condition` | `{"codes": "new_or_mil_on"}`, or `{"all": [clauses], "for_s": N}`: every clause (`column` from the `obd_log` CSV, `op` one of `< <= > >=`, numeric `value`) holds for N seconds; fires once per episode |
| `before_s`, `after_s` | seconds of log rows kept before and after the moment (0–600) |
| `say` | the spoken line (through `drive_watch`'s alerts, only when voice is on) |

### Enhanced log columns

`obd_log <test> [secs] --enhanced` (and `drive start --enhanced`) also logs manufacturer values that standard OBD-II doesn't have, so they line up with trims and λ in the same CSV. The logger stays make-neutral: the list comes from the car's make profile (`log_dids` in `tools/makes/<make>.py`). For Ford it's the PCM's per-cylinder misfire acceleration (`misf_c1`–`misf_c6`), misfire events in the latest cycle (`misf_events`), transmission fluid temp (`tft_C`), cylinder head temp (`cht_C`), knock sensors (`knock1`, `knock2`, raw) and commanded EVAP purge (`purge22_pct`), with decode tables from OBDb (CC BY-SA 4.0). Only the values `./diag <vehicle> module probe` marked supported on this car are asked; run the probe once with the engine running first. Log DIDs must live in the engine computer on the profile's default bus (`ENGINE_REQUEST_ID` in `tools/make_profile.py`: the module the CAN OBD-II rules put at the first diagnostic address): profile validation refuses any other module, so a drive log never switches bus or addresses a body or ABS module. A make profile that fails validation (the car's, or any other under `tools/makes`, since they're loaded together) never stops the log, nor does any other problem starting the switch: `--enhanced` prints one line ("the make profile is invalid (...); enhanced off, logging generic OBD-II only") and the run logs generic OBD-II only.

- They are read on the slow rows (every 4th row, after the Mode 01 and code reads), **three per slow row in turn** (`PER_ROW` in `tools/obd_log.py`), in profile order, so Ford's misfire cylinders come first and all twelve values come round every 16 rows (about every 9–11 s on the fake car below). Between its reads a value is forward-filled like the slow PIDs. A read that fails (no answer, "not supported", cut short) blanks only that value until its next good read; the others keep their last value. A value not read again within 3 rotations (`STALE_ROTATIONS`) is blanked too: blank means unknown, never 0 and never an old number. The run carries on. The end-of-run summary says how often each column was blank and why.
- Mode 22 needs the module's own address. Around each batch the logger switches the adapter to it (`ATSH`/`ATCRA` through the same module guard `module` uses), then puts back the logger's state: `ATCRA`, `ATTP 6`, `ATSH 7DF`, `ATH1` (sent every time, not assumed, so an adapter that reset mid-batch gets its headers back; `ATH0` only at the end of the run, in the full restore). Every Mode 01, 03 and 07 request still goes to the functional address, so captures still hear every ECU's codes. Mode 22 only ever goes to the module's own address: any reply in a batch that isn't a clean answer from the module (no answer, unreadable or headerless, another ID, a negative reply other than 7F 22 31 "not supported") ends the batch and goes straight to the restore, so after an adapter reset at most the one read in flight went out on the wrong header; the rest are asked first on the next slow row.
- If that state can't be confirmed (the adapter answered `?` or reset itself), enhanced reads stop for the rest of the run, new-code captures pause, and the logger retries `ATCRA`, `ATTP 6`, `ATSH 7DF`, `ATH1` about once a second. Until they answer OK no Mode 01 request is sent and **no row is written**, so `drive_watch` says "Data stopped. Check the adapter." after a minute (and "Data back" later). It doesn't end while the logger is retrying (a heartbeat file, `logs/.<drive>_paused.json`, rewritten before every retry step, so at least every 5 s even when the adapter answers nothing; drive_watch counts it alive for 15 s), however long the outage; it ends as usual once the logger stops. One line in the logger's output says so and to unplug and replug the adapter if it lasts, and a second line says when Mode 01 is logged again. Then the code watch reads PID 01 and Modes 07/03 again: every event that read produces (a new code, a light coming on with only start codes, a later step of an earlier capture) carries the note "Set while the adapter wasn't answering or just before (between HH:MM:SS, the last full code read, and HH:MM:SS): exact time unknown": the window starts at the last full code read, not when rows stopped, since a code can set between the two (with no full read before the outage: "between the start of the drive and HH:MM:SS"). If the start-of-drive list was never readable before the outage, that read isn't taken as the start list: its codes are captured with "The start-of-drive list was never read ... this may be an old code", unless the other kind's start list was read and shows the code is new. Later codes are captured as usual. A capture whose after-window spans the outage counts only the logged seconds (`after_logged_s`) and its note names the gap ("No rows for N s during an adapter outage"). If that read fails, captures stay off for the rest of the drive: `drive_watch` says "Code watch off. Codes after HH:MM aren't captured." (from `logs/<drive>_codewatch_off.json`) and `drive stop` lists it. The run ends with the adapter restored (`ATCRA`, `ATTP 6`, `ATSH 7DF`, `ATH0`), on Ctrl-C and errors too.
- No make profile, never probed, nothing supported, or not CAN 11-bit: the switch says why and the log is exactly as without it. With the switch off, requests and columns are unchanged (`tests/test_enhanced_log.py` compares them with `tests/fixtures/obd_log/golden_off.json`).
- Cost: 8 more commands per slow row (3 reads + 5 framing), whatever the number of supported values. On the fake car (every command 0.12 s, the same fake as the captures numbers above) over 10 minutes with the Fusion's PIDs: warm idle 3.03 rows/s off, 1.75 on (42% fewer rows); drive log (codes polled) 2.21 off, 1.44 on (35% fewer). The fake charges an AT command as much as an OBD request; on the adapter AT commands answer locally and are much cheaper. With them at 0.02 s: warm idle 2.25 rows/s (26% fewer), drive 1.75 (20% fewer). Measure on the car (issue #82) before relying on the rate.

`CLAUDE.md` is the playbook Claude follows: ground rules, analysis rules (fuel trims, λ, catalyst, misfire, evap) and hard-won tooling lessons. It's worth reading even if you don't use Claude. `docs/purchase-check-spec.md` is the scorecard and grading contract.

## Your data stays local
`vehicles/` (VINs, logs, photos, reports), `devlog/` entries and session handoffs are git-ignored. Only the tools, skills and docs are tracked. `cloud sync` copies `devlog/` and owned cars from `vehicles/` (not prospects, audio/video or files over 10 MB) to a repo named `car-diag-devlog` (on GitHub over SSH, owned by the account you set up; create it private), refuses remotes with any other name, host or HTTPS, and refuses to push if the repo can be read anonymously (public). It never pushes to this public repo. Drive narration is transcribed on your machine. `nhtsa.py` sends only the VIN or make/model/year to NHTSA's public API.

When you use Claude, the commands it runs and their output (VIN, codes, logs) go to Anthropic as part of the conversation. The optional backup (`cloud sync`: devlog, car files, scans, logs) goes only to your own private GitHub repo `car-diag-devlog`, and only if you set it up.

## Layout
```
CLAUDE.md            playbook: process, ground rules, analysis rules, tooling lessons
diag.py              runner: ./diag <vehicle> <tool> [args], ./diag run <tool> [args]
diag, diag.cmd       thin wrappers that find Python and call diag.py (sh / Windows cmd)
setup.sh, setup.ps1  venv + dependencies (macOS/Linux, Windows)
tools/               Python tools
templates/           HTML purchase report template
docs/                purchase-check spec, Raspberry Pi guide
pi/                  Raspberry Pi autostart, key-on drive log (autodrive.sh) and power scripts
tests/               unit tests (python -m unittest discover -s tests)
.claude/skills/      Claude Code skills
examples/            a real (sanitized) Fusion: profile, scans, logs, reports, scorecard
vehicles/<slug>/     one folder per car (git-ignored): profile.md, repair-log.csv, scans/, logs/, reports/
devlog/              optional decision log (format in devlog/README.md; entries git-ignored)
```

## Platforms
| OS | Status | Setup |
|---|---|---|
| **macOS** | Tested with the adapter and a real car | `./setup.sh`. The FTDI driver is built in; the adapter shows up as `/dev/cu.usbserial-*`. `brew install ffmpeg` for narration. |
| **Linux** | Should work, untested with hardware | `sudo apt install python3-venv ffmpeg espeak-ng`, then `./setup.sh`. The adapter is `/dev/ttyUSB0` (or `ttyACM0`); add yourself to the `dialout` group (`sudo usermod -aG dialout $USER`, then log out and in) to open it without sudo. Speech uses `spd-say` or `espeak-ng`/`espeak`; keep-awake uses `systemd-inhibit` when present. |
| **Windows** | Should work, untested with hardware | Install Python 3.10+ (`winget install Python.Python.3.12`) and optionally `winget install Gyan.FFmpeg`. In PowerShell in the repo folder: `powershell -ExecutionPolicy Bypass -File .\setup.ps1` (or allow local scripts once with `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then `.\setup.ps1`). Then `.\diag.cmd list`. The adapter is `COMn` in Device Manager → Ports (COM & LPT); if it's under "Other devices", install the FTDI VCP driver. Where Claude Code runs commands in Git Bash (its usual shell on Windows), `./diag` works as on macOS. |

Adapters: tested over USB only. **Bluetooth and Wi-Fi adapters are untested** (a Wi-Fi adapter won't connect: the tools open serial ports only).

On every OS: `./diag <vehicle> obd_tool ports` lists the serial ports it found and marks the adapter candidates (it never opens a port); `--port <port>` or the `OBD_PORT` environment variable overrides detection.
Optional HEIC photo conversion off macOS: `pip install -r requirements-optional.txt` into the venv (Pillow + pillow-heif).

**Raspberry Pi (in the car, no laptop):** see [docs/raspberry-pi.md](docs/raspberry-pi.md).

**WSL:** not recommended. USB serial devices need `usbipd-win` to be passed through to WSL, and speech and keep-awake don't reach Windows from there. Use native Windows instead.

## Safety
- Nobody touches the laptop while driving. Start logging before you move, or have a passenger handle it.
- Run engines outdoors. Spray carb cleaner in short bursts, away from hot exhaust and belts.
- Never open a hot radiator cap.
- Clearing codes erases monitor and freeze-frame history. Clear once, after a repair.

## License
No license yet, so all rights are reserved. You're welcome to read it and try it. Open an issue if you'd like to reuse it.
