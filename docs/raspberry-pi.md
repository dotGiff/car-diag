# Raspberry Pi in the car

Run car-diag on a Raspberry Pi 4 tucked in the footwell instead of a laptop on your lap. Use it from your phone.

```
 OBD port ── OBDLink EX (USB) ──┐
                                ├── Raspberry Pi 4 ── Wi-Fi ── phone hotspot ── internet (Claude)
 USB mic (voice notes) ─────────┘        │
 12 V socket ── USB-C car charger ───────┘        phone: Claude app (Remote Control) or an SSH app
```

> **Status:** this guide was written before anyone tested it in a car. Every step uses standard Raspberry Pi OS tools, but expect to adjust. Please report what breaks.

## Parts
| Have | Part | Notes |
|---|---|---|
| ✅ | Raspberry Pi 4 Model B, 4 GB | Pi 5 also works. Avoid the Pi Zero (too slow). |
| ✅ | OBDLink EX (USB) | Linux supports it out of the box (FTDI), no driver needed |
| ✅ | microSD, **High Endurance**, 32 GB+ | Endurance cards cope with constant log writes and heat |
| ✅ | USB-C microSD reader | To flash the card from your computer |
| ✅ | Case + fan/heatsink | A parked car gets hot. Mount it low, not on the dash. |
| ✅ | Official Pi 4 USB-C wall supply | **For bench setup at home only** |
| ☐ | **12 V car charger, USB-C, steady 5 V / 3 A (15 W+)** + short USB-C cable | Weak chargers cause under-voltage and flaky USB. See the "Check power" step below. |
| ☐ | **USB microphone** (clip-on lapel mic is best) | For drive narration |
| ☐ | Recommended: **safe-shutdown UPS HAT for Pi 4** | Lets the Pi shut down cleanly when the key turns off. Without one, always shut down before turning the car off. |
| ☐ | Optional: small USB/Bluetooth speaker | Spoken alerts and `leak_hunt` callouts |

## 1. Flash the card (at home, on your computer)
1. Install **Raspberry Pi Imager** (raspberrypi.com/software) and insert the card with the reader.
2. Choose **Raspberry Pi 4** → **Raspberry Pi OS Lite (64-bit)** → your card.
3. When asked to customize settings, choose **Edit settings** and set:
   - Hostname: `car-diag`
   - A username and password
   - Wi-Fi: **your home network** (you'll add the phone hotspot in step 3)
   - Time zone. **This matters:** log times must match your voice-memo times.
   - **Services → Enable SSH**, with a public key if you have one, or a password
4. Write the card, put it in the Pi, and power it from the **wall supply**. Wait about 2 minutes.

## 2. Log in and install the basics
From your computer on the same Wi-Fi:
```sh
ssh <user>@car-diag.local
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y git python3-venv ffmpeg espeak-ng alsa-utils tmux
sudo usermod -aG dialout,audio $USER      # serial port + mic access
sudo reboot                               # group changes need a fresh login
```

## 3. Add your phone's hotspot as a second Wi-Fi network
The Pi switches to whichever known network is in range.
```sh
sudo nmcli connection add type wifi ifname wlan0 con-name phone ssid "<hotspot name>" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "<hotspot password>" connection.autoconnect-priority 10
nmcli connection show                      # home + phone both listed
```
- **iPhone:** in Settings → Personal Hotspot, turn on **Maximize Compatibility**. Keep that screen open the first time the Pi connects.
- To find the Pi on the hotspot: from an SSH app on the phone try `car-diag.local`, or look up the Pi's IP in the hotspot's connected-devices list (Android shows it).

## 4. Install car-diag
```sh
cd ~
git clone https://github.com/<you>/car-diag.git     # private repo: run `gh auth login` first, or use an SSH deploy key
cd car-diag
./setup.sh
```
`faster-whisper` installs on 64-bit Pi OS. If the install fails or is too slow, skip narration for now (comment it out in `requirements.txt`). Everything else works without it.

**Check it works without the car** (uses the bundled example):
```sh
./diag run scorecard grade examples/2012-ford-fusion    # → Grade C− at $2,860
./diag run evap_check scan examples/2012-ford-fusion    # → 0.090" test FAIL
```

## 5. Install Claude Code
```sh
curl -fsSL https://claude.ai/install.sh | bash
cd ~/car-diag && claude          # log in once; the skills and CLAUDE.md load from the repo
```
Use it from your phone in one of two ways:
- **Claude app (Remote Control):** start `claude` in a `tmux` session on the Pi (`tmux new -s car`, then `claude`). Then connect to it from the Claude app with Remote Control. Remote Control is newer than this guide, so check the Claude Code docs or `/help` for the current steps. `tmux` keeps the session alive if your connection drops.
- **SSH app** (Termius, Blink, JuiceSSH): `ssh <user>@car-diag.local`, then `tmux attach -t car`.

## 6. First test in the car (engine off, parked)
1. Plug the car charger into the 12 V socket and the Pi into it. Plug the OBDLink EX into the Pi and the OBD port. Turn the hotspot on.
2. Check power and heat:
   ```sh
   vcgencmd get_throttled     # 0x0 = good. Anything else = under-voltage or overheating: get a stronger charger
   vcgencmd measure_temp
   ```
3. Check the clock. **The Pi has no battery-backed clock**; it sets the time from the internet when it boots. If it booted without the hotspot, log times are wrong and voice notes won't line up.
   ```sh
   timedatectl | grep synchronized     # must say "yes" before you log a drive
   ```
4. Check the adapter: `./diag run obd_tool ports` (or `ls /dev/ttyUSB*`), then `./diag <vehicle> obd_tool probe`.
5. Key on, engine off: `./diag <vehicle> obd_tool scan`. Or just tell Claude "plugged in" and let the skills drive.

## 7. A drive without a laptop
Start everything **before** the car moves. Nobody touches a screen while driving.

**Logger** (keeps running if your phone disconnects):
```sh
tmux new -d -s log "cd ~/car-diag && ./diag <vehicle> obd_log test_drive 3600"
```
**Voice notes from the Pi's mic.** The recording's start time is in its file name, so you don't have to read it off a phone:
```sh
arecord -l                                    # find the USB mic's card number, e.g. "card 2"
START=$(date +%H:%M:%S); F=~/car-diag/vehicles/<vehicle>/logs/$(date +%F_%H%M)_memo.wav
tmux new -d -s mic "arecord -D plughw:2,0 -f S16_LE -r 16000 -c 1 $F"
echo "$START $F" > ~/last_memo.txt
```
**After parking:** stop both, then analyze:
```sh
tmux kill-session -t mic; tmux send-keys -t log C-c
read START F < ~/last_memo.txt
./diag run drive_notes run vehicles/<vehicle> "$F" --start $START --apply --model base.en
```
Use `base.en` on a Pi 4; it's several times faster than `small.en` and fine for short commands. Expect a few minutes for a 30–40 minute drive with sparse talking.

Live alerts work the same as on a laptop: Claude runs `drive_watch` against the log. With the speaker attached, `espeak-ng "Coolant hot. Pull over."` can speak them.

## 8. Power: don't corrupt the card
- **Without a UPS HAT:** run `sudo shutdown -h now` and wait for the green light to stop blinking (~15 s) **before** turning the key off. Cranking the engine also dips power. Start the car first, then plug in the Pi.
- **With a UPS HAT:** follow the HAT's guide to install its shutdown service, so it powers down cleanly on its own when car power drops.
- Many cars keep the 12 V socket live with the key off. Unplug the Pi when parked, or it will slowly drain the battery.
- Back up the card now and then: copy `vehicles/` off the Pi (`scp -r <user>@car-diag.local:car-diag/vehicles ./pi-backup`).

## Troubleshooting
| Symptom | Fix |
|---|---|
| `ls /dev/ttyUSB*` shows nothing | Re-plug the EX, check `dmesg | tail`. Try another USB port (blue = USB 3, either works). |
| `Permission denied: /dev/ttyUSB0` | You're not in `dialout` yet: `groups` to check. Log out and back in after `usermod`. |
| USB drops out, random resets | Under-voltage (`vcgencmd get_throttled` ≠ 0x0). Get a stronger charger and a shorter, thicker cable. |
| Can't find the Pi on the hotspot | iPhone: Maximize Compatibility on, hotspot screen open. Try the IP instead of `car-diag.local`. |
| Voice notes are off by minutes | The clock wasn't synced at boot. Boot with the hotspot on and check `timedatectl`. |
| Transcription is very slow | Use `--model base.en` or `tiny.en`, or copy the recording to a faster computer and run `drive_notes` there. |

## Later (ideas, not built)
- A physical **start/stop button** with a status LED on the Pi's pins, so a drive starts with one press.
- A small **web dashboard** served by the Pi (live gauges, scorecard, report) that opens in any phone browser.
- Auto-start the logger when the engine starts, and auto-shutdown on low voltage. The tools already read battery voltage.
