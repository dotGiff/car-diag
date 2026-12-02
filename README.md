# car-diag

Diagnose your car, or check one you're thinking of buying, with a $100 OBD-II adapter, a laptop and [Claude Code](https://claude.com/claude-code).

You plug in, say what's going on ("check engine light came on", "I'm at the seller's car"), and Claude runs the scans and live tests. It explains the results in plain language and narrows down to a likely cause, a grade, or "this needs a shop". You stay hands-on (spraying, pressing, driving) and Claude watches the data.

It grew out of fixing a 2012 Ford Fusion: two intake vacuum leaks found by spraying carb cleaner while a script called out "hit, bank 1", plus a bad catalyst and an evap leak. A used-car test drive of the same car later turned into a graded purchase report.

> **Read-only by default.** The tools only read data (OBD modes 01/02/03/06/07/09/0A). Clearing codes needs an explicit `--yes` and only runs key-on, engine-off. Nothing writes to the car's computer. This is a helper, not a mechanic. Check safety-critical work with a professional.

## What you need
- **An OBD-II adapter.** Built and tested with an **OBDLink EX** (USB, STN2232, ELM327-compatible). Other ELM327/STN USB adapters should work. Bluetooth adapters are untested.
- **A car from 1996 or later** (US OBD-II). Built on a CAN car (2008+). Older protocols should work through the adapter's auto-detect but are untested.
- **macOS** (tested). Linux should work (`/dev/ttyUSB*`/`ttyACM*` are auto-detected; you may need to be in the `dialout` group), but it's untested. `caffeinate` in the docs is macOS-only; skip it on Linux.
- **Python 3.10+**, and **Claude Code** for the skills. The tools also work on their own from the command line.
- Optional: **ffmpeg** for voice-memo drive narration.

## Setup
```sh
git clone <this repo> car-diag && cd car-diag
./setup.sh                 # venv + dependencies
claude                     # start Claude Code here; CLAUDE.md and the skills load automatically
```
Then just talk to it: *"New car: 2015 Honda Civic, check engine light is on, adapter's plugged in."* For a new vehicle, Claude creates `vehicles/<year-make-model>/` with a profile and does a baseline scan.

## Skills (`.claude/skills/`)
| Skill | When | What it does |
|---|---|---|
| **`/check-engine`** | The light came on, or the car runs badly | Starting point for diagnosis. Intake and safety stops, key-on scan, sorts the codes into families (safety first, root causes before symptoms), then runs the easiest test that separates the suspects and follows its "if X → Y" branch until the data names a cause, a specialized skill, or a shop. |
| **`/evap-leak`** | P0455/P0456/P0442/P0457, gas smell, "gas cap code" | Evap tests from Mode 06, tank pressure during purge, a check of whether the evap monitor could run, then physical checks from cheapest up (cap → hoses → tank side → smoke test). |
| **`/car-intake`** | Before seeing a used car | Turns a marketplace listing into a scorecard: known problems for that model, NHTSA recalls and complaints, market value, questions for the seller, and a price ladder for the drive. |
| **`/test-drive`** | At the seller's car | Key-on scan for recently cleared codes, cold start, a logged drive watched live (alerts only), optional voice narration, hot scan, and a guided inspection. |
| **`/car-grade`** | After the drive | Repair estimates, a **price-dependent grade** (as-is value = good-condition value − repair cost), and a published HTML report. |

More specialized diagnostic skills are planned: lean/vacuum leak, misfire, catalyst, cooling, charging and sensor circuit. `check-engine/reference.md` has the template.

## Tools (`tools/`)
Run car-facing tools through `./diag <vehicle> <tool> [args]`, which writes output into `vehicles/<vehicle>/`. Run the rest with `.venv/bin/python tools/<tool>.py`.

| Tool | What it does |
|---|---|
| `obd_tool probe / scan / raw / clear --yes` | Adapter check. Full scan: VIN, codes per ECU, readiness, freeze frame, Mode 06 → markdown report. Raw read-only commands. Guarded code clear. |
| `obd_log <test> [secs]` | Multi-PID logger at about 2 Hz (trims, MAF, wideband λ, O2, temperatures, speed...) → CSV |
| `leak_hunt [min]` | Spoken vacuum-leak detector for carb-cleaner spraying ("Hit, bank 2"). Currently needs two banks with wideband sensors. |
| `drive_watch.py` | Live drive watcher: alert lines for overheating, charging, lean at speed, and logger stopped |
| `drive_notes.py` | Voice-memo narration: local transcription, lined up with the drive log; checks what you said against the data |
| `evap_check.py scan / log / monitor` | Evap verdict from a scan, purge-window analysis of a log, and "could the evap monitor run?" |
| `scorecard.py` | Purchase-check scorecard: init, fill from OBD, set checks, grade, render HTML |
| `nhtsa.py` | NHTSA VIN decode, recalls, complaints (free public API) |

`CLAUDE.md` is the playbook Claude follows: ground rules, analysis rules (fuel trims, λ, catalyst, misfire, evap) and hard-won tooling lessons. It's worth reading even if you don't use Claude. `docs/purchase-check-spec.md` is the scorecard and grading contract.

## Your data stays local
`vehicles/` (VINs, logs, photos, reports), `devlog/` entries and session handoffs are git-ignored. Only the tools, skills and docs are tracked. Drive narration is transcribed on your machine. `nhtsa.py` sends only the VIN or make/model/year to NHTSA's public API.

## Layout
```
CLAUDE.md            playbook: process, ground rules, analysis rules, tooling lessons
diag                 runner: ./diag <vehicle> <tool> [args]
setup.sh             venv + dependencies
tools/               Python tools
templates/           HTML purchase report template
docs/                purchase-check spec
.claude/skills/      Claude Code skills
examples/            a real (sanitized) Fusion: profile, scans, logs, reports, scorecard
vehicles/<slug>/     one folder per car (git-ignored): profile.md, repair-log.csv, scans/, logs/, reports/
devlog/              optional decision log (format in devlog/README.md; entries git-ignored)
```

## Try it without a car
`examples/2012-ford-fusion/` is a real, sanitized case. See [examples/README.md](examples/README.md) to grade it, render its report, or replay its drive log through the tools.

## Safety
- Nobody touches the laptop while driving. Start logging before you move, or have a passenger handle it.
- Run engines outdoors. Spray carb cleaner in short bursts, away from hot exhaust and belts.
- Never open a hot radiator cap.
- Clearing codes erases monitor and freeze-frame history. Clear once, after a repair.

## License
No license yet, so all rights are reserved. You're welcome to read it and try it. Open an issue if you'd like to reuse it.
