# Catalyst temp capture (#83)

Every Fusion log has `cat_b1_C` = `cat_b2_C` in every row. The logger keeps distinct PIDs 3C and 3D apart
(`tests/test_obd_log_cat_temp.py`, fake PCM). Only the car's own replies can say whether the PCM sends one
value for both banks. This folder holds those replies.

## Capture (at the car, about 1 minute)

Engine warm (coolant 85 °C or more) and idling, outdoors. No logger running: one process owns the port.

```
./diag <vehicle> cat_temp_capture            # Windows cmd/PowerShell: .\diag.cmd <vehicle> cat_temp_capture
```

It sends only read-only requests (`ATH1`, `0100`, `0105`, then 3 rounds of `013C`, `013D`, `013C3D`), each
checked against `obd_tool raw`'s allow-list. It writes only the replies, UTF-8, one
`<request>: ['<reply line>', ...]` per line, to `vehicles/<vehicle>/scans/<date>_cat_temp_capture.txt`, with
no port name or adapter serial, and prints the verdict. Copy that file here as `<date>_<vehicle>.txt`.
Optionally repeat at a steady 2,500 RPM (a helper holds it) so the values move.

Re-read a saved file any time: `./diag run cat_temp_capture verdict tests/fixtures/cat_temp/<file>.txt`.
(`load_capture` also reads UTF-16 files and skips any line that isn't a reply, but a fixture must not
contain the port or adapter serial: a test checks.)

## Reading it

PIDs 3C and 3D: (256A + B) / 10 − 40 °C (SAE J1979). In a `013C3D` reply such as
`7E8 07 41 3C 11 7D 3D 11 7D` the two values are the bytes after `3C` and after `3D`.

Decide on the **paired** `013C3D` reply first: its two values come from one message, the same instant. The
single `013C` and `013D` replies are about 100 ms apart, so one shared value can tick by 0.1 °C between them
(they agree when within 0.5 °C).

No verdict ("inconclusive") without evidence:
- fewer than **3 complete rounds**, each a single `013C`, a single `013D` and a paired `013C3D`, in that
  order (a capture cut short, duplicated lines or `NO DATA` don't count): "capture again (N of 3 rounds)";
- any value outside a plausible warm-engine range, **0–1,200 °C**, or the raw bytes `00 00` / `FF FF`.

- **car:** every paired reply has 3C = 3D, and the singles agree. The PCM sends one value for both banks.
  Add this line to the vehicle's `profile.md` under **Engine facts** (the marker is what tools read; the date
  is required):
  `- **Catalyst temps (PIDs 3C/3D): one shared PCM value for both banks** [cat_temp:shared checked YYYY-MM-DD] (fixture tests/fixtures/cat_temp/<file>).`
  `cat_check` then says so instead of flagging the columns as unexplained.
- **logger, multi-PID path:** every paired reply has 3C = 3D, but the singles differ. The PCM copies one
  value into a multi-PID reply. `RealCapture.test_pcm_does_not_copy_values_in_a_multi_pid_reply` fails on
  this capture. Fix `tools/obd_log.py` to ask 3C and 3D in separate requests until it passes.
- **logger, decode:** a paired reply has 3C ≠ 3D, yet the logs show them equal.
  `RealCapture.test_logger_decodes_real_replies_like_the_bytes_say` runs the logger's decoder on the saved
  bytes and fails if it doesn't read what they say: fix `tools/obd_log.py`. If it already passes, log 60 s
  with today's logger (`./diag <vehicle> obd_log cat_temp_check 60`) and compare: the old logs came from a
  logger version before git.
- **inconclusive:** too few rounds, an implausible value (above), or the singles are mixed. Capture again.

If the marker is in the profile but a later log's banks clearly differ (median difference over 10 °C),
`cat_check` reports a conflict instead of "shared": re-check with `cat_temp_capture`.

Then run `CAR_DIAG_VOICE=0 .venv/bin/python -m unittest tests.test_obd_log_cat_temp -v`.
Old logs stay as they are.
