# Catalyst temp capture (#83)

Every Fusion log has `cat_b1_C` = `cat_b2_C` in every row. The logger keeps distinct PIDs 3C and 3D apart
(`tests/test_obd_log_cat_temp.py`, fake PCM). Only the car's own replies can say whether the PCM sends one
value for both banks. This folder holds those replies.

## Capture (at the car, about 2 minutes)

Engine warm (coolant 85 °C or more) and idling, outdoors. No logger running: one process owns the port.
Read-only: modes 01 and `ATH1` only, which `obd_tool raw` already allows.

```
./diag <vehicle> obd_tool raw ATH1 0100 0105 013C 013D 013C3D 013C 013D 013C3D 013C 013D 013C3D \
  | tee tests/fixtures/cat_temp/$(date +%F)_<vehicle>.txt
```

Windows PowerShell: `.\diag.cmd <vehicle> obd_tool raw ... | Tee-Object tests\fixtures\cat_temp\<date>_<vehicle>.txt`.
Optionally repeat once at a steady 2,500 RPM (a helper holds it) into a second file, so the values move.

Each line of the file is `<request>: ['<reply line>', ...]` with headers on. `0100` absorbs `SEARCHING...`,
`0105` shows the engine was warm (coolant = byte − 40 °C).

## Reading it

PIDs 3C and 3D: (256A + B) / 10 − 40 °C (SAE J1979). In a `013C3D` reply such as
`7E8 07 41 3C 11 7D 3D 11 7D` the two values are the bytes after `3C` and after `3D`.

- **Car:** in every `013C3D` reply the bytes after 3C and 3D are the same, and the single `013C` / `013D`
  replies asked back to back agree too. The PCM sends one value for both banks. Add this line to the
  vehicle's `profile.md` under **Engine facts** (date of the capture):
  `- **Catalyst temps (PIDs 3C/3D): one shared PCM value for both banks** (checked on this car YYYY-MM-DD: 013C, 013D and 013C3D replies identical; fixture tests/fixtures/cat_temp/<file>).`
  `cat_check` then says so instead of flagging the columns as unexplained.
- **Logger:** the replies differ (bank 1 and bank 2 bytes not the same) but the logs show them equal.
  `tests/test_obd_log_cat_temp.py` `RealCapture` runs the logger's decoder on every saved capture and fails
  if it doesn't read what the bytes say: fix `tools/obd_log.py` until it passes. If it already passes, log
  60 s with today's logger (`./diag <vehicle> obd_log cat_temp_check 60`) and compare its columns to the
  capture: the old logs came from a logger version before git.

Either way, run the tests after saving the file:
`CAR_DIAG_VOICE=0 .venv/bin/python -m unittest tests.test_obd_log_cat_temp -v`.
Old logs stay as they are.
