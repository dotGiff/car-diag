# Example: 2012 Ford Fusion SE 3.0 V6 (sanitized)

A real car, diagnosed and test-driven with these tools in Nov–Dec 2026. The VIN serial is masked, and photos and personal details are removed.

| Read this | To see |
|---|---|
| `2012-ford-fusion/profile.md` | What a vehicle profile looks like: engine facts, baselines, history, current status |
| `reports/2026-11-28_report.md` | A diagnosis: fuel trims (+40% bank 1 at idle) pointed to vacuum leaks, and `leak_hunt` plus carb cleaner pinpointed two (brake booster hose, a snapped intake bolt) |
| `docs/upper-intake-job.md` | The repair plan that came out of it |
| `scans/scan_2026-12-01_1714.md` | A full scan: codes per ECU, readiness, Mode 06 (failing bank 2 catalyst, evap gross leak) |
| `logs/2026-12-01_test_drive.csv` | A 40-minute drive log at about 2 Hz (trims, wideband λ, O2, speed, purge, evap pressure...) |
| `scorecard.json` + `reports/2026-12-01_purchase-report.html` | The used-car purchase check: grades C− at $2,860 |

Try the tools on it without a car:
```sh
./diag run scorecard grade examples/2012-ford-fusion
./diag run scorecard render examples/2012-ford-fusion    # HTML report
./diag run evap_check scan examples/2012-ford-fusion
```
`grade` rewrites `scorecard.json` and `render` writes a new report into `reports/`; `git checkout examples/` undoes both.
Windows cmd/PowerShell: `.\diag.cmd` instead of `./diag`.
