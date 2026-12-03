# Raspberry Pi in the car

Run car-diag on a Raspberry Pi 4 tucked in the footwell instead of a laptop on your lap. Use it from your phone.

```
 OBD port ── OBDLink EX (USB) ──┐
                                ├── Raspberry Pi 4 ── Wi-Fi ── phone hotspot ── internet (Claude)
 USB mic (voice notes) ─────────┘        │
 12 V socket ── USB-C car charger ───────┘        phone: Claude app (Remote Control) or an SSH app
```

## How it reaches Claude
Claude doesn't run on the Pi. The Pi runs **Claude Code** (the same program as on a laptop), and the model runs on Anthropic's servers. All the Pi needs is internet, which it gets from your phone's hotspot.

```
Pi (Claude Code + car-diag tools) ── Wi-Fi ── phone hotspot ── internet ── Anthropic (the model)
        │
     OBDLink EX → car
```

1. **Install and log in once** on the Pi (step 5). It stays signed in.
2. **Talk to it from your phone.** The Pi has no screen. Use the Claude app (Remote Control), or an SSH app attached to the same `tmux` session.
3. When you message it, Claude runs the car-diag tools **on the Pi**, which reads the car. The commands and their output go to Anthropic as part of the conversation, the same as on a laptop.

**No signal?** The tools are all local: `drive start/stop`, the logger, spoken alerts, cues and voice-note transcription keep working. You just can't chat with Claude until you're back online. Then it reads the saved logs and reports.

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
| ☐ | Optional: small USB/Bluetooth speaker | Spoken alerts, `cue` and `leak_hunt` callouts. `./diag voice off` mutes them all |

## 1. Flash the card (at home, on your computer)
1. Install **Raspberry Pi Imager** (raspberrypi.com/software) and insert the card with the reader.
2. Choose **Raspberry Pi 4** → **Raspberry Pi OS Lite (64-bit)** → your card.
3. When asked to customize settings, choose **Edit settings** and set:
   - Hostname: `car-diag`
   - A username and password
   - Wi-Fi: **your home network** (you'll add the phone hotspot in step 3)
   - Time zone. **This matters:** log times must match your voice-memo times.
   - **Services → Enable SSH**, with a public key if you have one, or a password. On a Mac: `pbcopy < ~/.ssh/id_ed25519.pub`, then paste.
   - **Raspberry Pi Connect: turn it on** (free Raspberry Pi ID; turn on two-factor). It gives you a terminal on the Pi from any phone browser at connect.raspberrypi.com, with no address to find. It's the easiest way back in when you're on the hotspot.
4. Write the card, put it in the Pi, and power it from the **wall supply**. Wait 3–5 minutes: the first boot resizes the card and restarts once by itself. It's ready when the green light is mostly off. SSH can refuse connections for the first minute or two.

> Got the desktop version instead of Lite? No need to re-flash: `sudo raspi-config nonint do_boot_behaviour B1` boots it to text mode (saves memory). Connect's screen sharing then goes away; its remote shell stays.
>
> **Card reader not showing up on a Mac?** Look for the "Allow accessory to connect?" pop-up (System Settings → Privacy & Security). MacBook Pros also have an SD slot: use the microSD's adapter sleeve.

## 2. Log in and install the basics
From your computer on the same Wi-Fi:
```sh
ssh <user>@car-diag.local
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y git python3-venv ffmpeg espeak-ng alsa-utils tmux
sudo usermod -aG dialout,audio $USER      # serial port + mic access (Imager users usually have these already)
echo 'dtoverlay=gpio-fan,gpiopin=14,temp=60000' | sudo tee -a /boot/firmware/config.txt   # official case fan: on at 60 °C
sudo reboot                               # group changes need a fresh login
```
`sudo` asks for your password, so run these yourself (Claude can't type it). The official case fan has 3 wires on pins 4 (red, 5 V), 6 (black, ground) and 8 (blue, control): the outer row, starting at the second pin from the corner by the USB-C port.
```sh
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
git clone https://github.com/dotGiff/car-diag.git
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
- **Raspberry Pi Connect** (phone browser): Remote shell, then `tmux attach -t car`. Use this when Claude was closed and you're on the hotspot.

If `tmux new -s car` says `duplicate session: car`, the session is still running: `tmux attach -t car`. Leave tmux without stopping Claude: Ctrl-b, then d.

**Test the hotspot before the car:** turn the hotspot on, run `sudo nmcli connection up phone` (your SSH from the computer will freeze; that's expected), then ask Claude from the phone app which Wi-Fi it's on. Turn the hotspot off and the Pi returns to home Wi-Fi within a minute.

**Start Claude automatically at boot** (recommended; then the Pi just shows up in the Claude app):
```sh
cd ~/car-diag && git pull
pi/autostart.sh install
sudo loginctl enable-linger $USER      # once: lets it start without anyone logging in
sudo reboot
```
After boot it waits for internet (up to 3 min), pulls the latest car-diag from GitHub (fast-forward only; your `vehicles/` data is never touched; skipped if offline; `CAR_DIAG_NO_PULL=1` turns it off), then starts `claude --remote-control car-diag` in the tmux session `car`. With a speaker plugged in it then says **"Car diag ready."** (or "…but no internet. Turn on the hotspot."), so you know it's up without looking. `./diag voice off` silences it. `pi/autostart.sh status` checks it; `uninstall` removes it. If you booted with no signal, Remote Control may not connect: open a Connect shell, `tmux attach -t car`, exit Claude and run `claude --remote-control car-diag` again.

**Shutting down:** never just unplug. Run `pi/power.sh setup` once (asks your password); after that `pi/power.sh off` (or tell Claude in the app "shut down the Pi") powers off with no password. Before powering off, `pi/power.sh off` checks every car that has a Drive folder: if a scan, log or report hasn't been uploaded to Google Drive yet, it lists the files and **does not shut down**. It also refuses when it can't check (a damaged `.cloud.json`, no `vehicles/` folder). Files over 100 MB (a mic recording longer than about 50 minutes) can't go through Claude's Drive connection: they're listed every time but don't stop the shutdown; copy them to Drive by hand. Tell Claude "update the car file" and try again, or run `pi/power.sh off --anyway` to shut down and leave them on the Pi (the next session reports them). Wait for the green light to stop blinking, then unplug. Without setup: `sudo shutdown -h now`. Claude always asks you to confirm before it shuts down or reboots (a rule in the repo's `.claude/settings.json`; the confirmation pops up in the phone app). The same rule asks before it clears codes. Don't run Claude in bypass-permissions mode on the Pi, or you lose that check.

**Car file in Google Drive:** the Pi's Claude keeps each car in a Google Drive folder, `car-diag · <car>`, using the Google Drive connection already on its Claude account (no extra setup). The folder holds a **car file** Google Doc (status, codes, baselines, a session log) plus the raw scans, logs and reports. Open it from claude.ai, the Claude app or Google Drive to pick up where the Pi left off, even with the Pi off. Say "update the car file" any time; Claude also does it at the end of each session. If the Pi's Claude account has no Google Drive connected, connect it in claude.ai → Settings → Connectors.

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

```sh
./diag run drive mics                                  # once: find the USB mic, e.g. plughw:2,0
./diag <vehicle> drive start --mic plughw:2,0          # logger + spoken alerts + voice recording
```
It checks the adapter, starts everything in the background (it keeps running if your phone disconnects), and returns. When data starts flowing the speaker says **"Logging. Drive when ready."** Narrate as you drive ("idle", "hard accelerate", "clunk over that bump"). Alerts are spoken: "Engine overheating, 110 degrees. Pull over safely." `./diag <vehicle> drive status` shows progress at any time.

**After parking:**
```sh
./diag <vehicle> drive stop --apply        # stops everything, says "Drive stopped", transcribes the recording
```
The log and the recording share the Pi's clock, so the voice notes line up with no `--start` time. On a Pi the default speech model is `base.en` (several times faster than `small.en`); expect a few minutes for a 30–40 minute drive. `--apply` writes what you said into the car's `scorecard.json` (leave it off for an owned car without one). Set `CAR_DIAG_MIC=plughw:2,0` in `~/.bashrc` to skip typing the device.

Claude can still watch live: the spoken-alert watcher also writes `logs/<date>_test_drive_<HHMM>_watch.txt`.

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
| Report times are wrong | The clock wasn't synced at boot (`drive start` warns). Voice notes still line up. Boot with the hotspot on and check `timedatectl`. |
| No speech | `./diag voice` must say `on` (`./diag voice test`). Then `sudo apt install espeak-ng`; check the speaker with `espeak-ng hello`. Without a voice, alerts print with a bell. |
| `drive start --mic` says mic failed | `./diag run drive mics`, then use the `plughw:<card>,0` it lists. |
| Transcription is very slow | `drive stop --model tiny.en`, or `--no-notes` and copy the `.mka` recording to a faster computer and run `drive_notes` there. |

## Later (ideas, not built)
- A physical **start/stop button** with a status LED on the Pi's pins that runs `drive start`/`drive stop`.
- A small **web dashboard** served by the Pi (live gauges, scorecard, report) that opens in any phone browser.
- Auto-start the logger when the engine starts, and auto-shutdown on low voltage. The tools already read battery voltage.
