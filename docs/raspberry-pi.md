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
After boot it waits for internet (up to 3 min), updates car-diag if you turned that on (below), then starts `claude --remote-control car-diag` in the tmux session `car`. With a speaker plugged in it then says **"Car diag ready."** (or "…but no internet. Turn on the hotspot."), so you know it's up without looking. `./diag voice off` silences it. `pi/autostart.sh status` checks it; `uninstall` removes it. The service may take up to 20 min to start (a 3-min internet wait, the update and a `pip install` each have their own limit); a service installed before that limit existed had 240 s, so run `pi/autostart.sh install` again once to pick it up. If you booted with no signal, Remote Control may not connect: open a Connect shell, `tmux attach -t car`, exit Claude and run `claude --remote-control car-diag` again.

**Updates at boot are off unless you turn them on.** The Pi sits in your car and Claude runs whatever the checkout holds, so it never pulls new code on its own by default. Pick a mode once on the Pi (saved in `.car-diag.json`, which git ignores):

| Command | At every boot |
|---|---|
| `./diag update-mode off` | Nothing (the default): no fetch, no pull |
| `./diag update-mode main` | Pulls every new commit on `main` from GitHub (fast-forward only), reviewed or not. Only for a Pi you develop on |

A release mode (only the newest release tag) isn't available yet: it's planned in issue #113, and `./diag update-mode release` says so and saves nothing.

`./diag update-mode` with no argument shows the current mode (and says when an environment variable overrides it, or holds a value it doesn't recognise); `pi/autostart.sh status` (and `pi/autostart.sh mode`) shows it too. `CAR_DIAG_UPDATE=off|main` overrides the saved mode for one command (any other value, `release` included, means off), and `CAR_DIAG_NO_PULL=1` (or `true`/`yes`) turns the boot update off whatever the mode (an explicit `pi/autostart.sh update main` still runs); `CAR_DIAG_NO_PULL=0` changes nothing. `CAR_DIAG_CONFIG` points both at another settings file. A `.car-diag.json` that isn't a JSON object counts as no setting (off), and `./diag update-mode off|main` refuses to overwrite it. An update never overwrites or deletes a file git doesn't track or ignores (your `vehicles/` data, `devlog/`, `.car-diag.json`), including where GitHub has a file and the Pi a folder of the same name, or the reverse. That's checked before every switch, fast-forward and reset; if one would, it stops and names the files.

**Update by hand** any time (online): `pi/autostart.sh update main` pulls the newest `main`. It only updates your local `main` branch from the remote it tracks: on another branch it stops and says so (`git switch main`); on a detached checkout of a GitHub commit it switches to `main` first (and back again if the update fails). Same checks and messages as the boot update; then restart Claude (or reboot) so it loads the new CLAUDE.md and skills.

**Maintainer's Pi (keep pulling `main` at boot, as before):** run once on the Pi, after this change has reached it: `cd ~/car-diag && ./diag update-mode main`.

**When the update fails** (only in mode `main`: no internet ("offline": the name lookup or connection failed), a fetch slower than 60 s ("timed out"), any other fetch error (it never waits for a password or SSH host-key prompt) (git's own message is given, e.g. a remote that's wrong or refuses access), files on the Pi that GitHub's update would overwrite (tracked edits, untracked or ignored files), a checkout on another branch, or commits that exist only on the Pi, including amended ones: if they're the Pi's own work, push them from a computer; if GitHub dropped them on purpose, `git reset --keep origin/main` on the Pi), the Pi keeps its current version and says **"Update failed. Using the old version."** after "Car diag ready." The reason is in `~/.cache/car-diag-autostart.log`, and Claude shows it at the start of every session (`pi/autostart.sh notice`, a SessionStart hook in `.claude/settings.json`) until an update works. `pi/autostart.sh update` retries by hand in the saved mode. If GitHub's history was rewritten but every commit on the Pi is already there (same author time, commit time and message under a new hash), it resets the Pi to GitHub's `main` on its own and says once which commit it moved from. Before the reset it saves any uncommitted edits to `~/.cache/car-diag-local-edits-<time>-<pid>.patch` (a new file each time; the notice names it even if the reset then stops) and, unless a local branch or tag still has it, keeps the old commit as `refs/car-diag/left/<UTC time>`; if either can't be saved, or the reset would overwrite an untracked or ignored file, it doesn't reset (and a failed reset removes that ref again). The session notice appears only where the autostart service is installed, so running `update` on a laptop never puts it in your laptop sessions. Don't edit tracked files on the Pi: make changes on a computer, push them, and update the Pi. Log times before the clock syncs are marked "(clock not synced)": the Pi has no battery clock.

**Shutting down:** never just unplug. Run `pi/power.sh setup` once (asks your password); after that `pi/power.sh off` (or tell Claude in the app "shut down the Pi") powers off with no password. Before powering off, `pi/power.sh off` checks `devlog/` and every car: if a devlog, scan, log or report hasn't been pushed to the private car-diag-devlog repo yet, it lists the files and **does not shut down**. It also refuses when it can't check (a damaged `.devlog-repo/` clone); before the repo sync is set up it only prints a note. Audio/video and files over 10 MB are listed every time but don't stop the shutdown; copy them by hand. A conflict (a file changed on the Pi and elsewhere) also blocks until it's merged. Run `./diag run cloud sync` (or tell Claude "back up") and try again, or run `pi/power.sh off --anyway` to shut down and leave them on the Pi (the next session reports them). Wait for the green light to stop blinking, then unplug. Without setup: `sudo shutdown -h now`. Claude always asks you to confirm before it shuts down or reboots (a rule in the repo's `.claude/settings.json`; the confirmation pops up in the phone app). The same rule asks before it clears codes. Don't run Claude in bypass-permissions mode on the Pi, or you lose that check.

**Car file in the private repo:** the Pi's Claude keeps each car's `car-file.md` (status, codes, baselines, a session log) next to its profile, scans, logs and reports, and `cloud sync` pushes them to `profiles/<car>/` in your private `car-diag-devlog` repo. Open them from claude.ai or the Claude app (GitHub connector) or github.com to pick up where the Pi left off, even with the Pi off; edits made there come back with `cloud pull`.

**Two machines (Pi and laptop):** each remembers what it last pushed or pulled per file. When both changed a file, `cloud sync` and `cloud pull` merge it: lines both machines added at the end (`todo.md`, `repair-log.csv`, a dated log) are all kept, the repo's first; `devlog/*.md` (product-insights.md, the dated logs) keeps both machines' lines (a line edited on both machines is kept in both versions, so `todo.md` gets a normal merge instead, or a conflict if the same item changed on both); other text files merge when the edits don't touch the same lines. The first time a second machine syncs a file both have, it merges against the oldest version in the repo's history if that's where its copy came from, or when one copy is the other plus lines at the start or end; otherwise it's a conflict (never both copies glued together). A clean merge is written locally and pushed. If edits overlap (or it's a photo), nothing is overwritten: the repo's copy is saved next to yours as `<file>.remote`, `cloud sync` exits 3 and `pi/power.sh off` waits. Merge by hand, then `./diag <car> cloud resolve <file> --keep-local` (or `--take-remote` to use the repo's copy); `--keep-local` refuses a file that isn't a conflict, so it can't push an old copy over a newer one. Say "back up" any time; Claude also does it at the end of each session, and `drive stop` does it after every drive.

**Back up to the private repo (one time, you do this):** `cloud sync` pushes `devlog/` and every owned car folder to a private GitHub repo named `car-diag-devlog` that you own (`devlog/` and `profiles/<car>/` on `main`) with a deploy key that can write to that repo only. Never use a key that can push to the public car-diag repo. Create the private repo first (`gh repo create <you>/car-diag-devlog --private`); `cloud setup` and every push check that it can't be read anonymously, and refuse a public one. The remote must be the SSH form on github.com (`git@github.com:<you>/car-diag-devlog.git`): HTTPS and ssh-config aliases are refused, and ssh runs with `-F /dev/null` so your `~/.ssh/config` can't swap in your personal key; `--owner` defaults to `dotGiff`, the maintainer's account, so pass yours.
```sh
ssh-keygen -t ed25519 -N "" -C "car-diag-devlog deploy key" -f ~/.ssh/car_diag_devlog
# on any computer logged in to GitHub as the repo owner (gh auth login), add the PUBLIC half to car-diag-devlog only:
gh repo deploy-key add ~/.ssh/car_diag_devlog.pub --repo <you>/car-diag-devlog --allow-write --title "car-diag Pi"
./diag run cloud setup --key ~/.ssh/car_diag_devlog --owner <you>   # saved in .car-diag.json (git-ignored)
./diag run cloud sync                                 # first push; clones into .devlog-repo/ (git-ignored)
```
`cloud setup` refuses `~/.ssh/id_*` keys: use a dedicated deploy key like the one above, never your personal key. Copy the `.pub` file to that computer first if `gh` isn't logged in on the Pi. Do the same on the laptop with its own key (title "car-diag laptop") if you sync from there too. `drive stop` then pushes in the background after every drive; with no signal the push is queued and goes out at the next boot, drive stop or `cloud sync`. Text (devlogs, profile, scans, CSV logs) goes in its own commit first; audio/video (cabin recordings, phone video) and files over 10 MB are never pushed (`cloud setup --include-media` opts audio/video under the limit in): copy them by hand. Files are overwritten in place (git keeps the history) and nothing is ever deleted from the repo. SSH runs non-interactively against GitHub's published host keys, pinned in `tools/github_known_hosts`. Background output goes to `.devlog-repo.log` (rotated to `.devlog-repo.log.1` at about 1 MB).

**Moving from the Google Drive car file:** if a car has a Google Doc car file from before, copy its text into `vehicles/<car>/car-file.md` (then `cloud sync`), and trash the old `car-diag · <car>` Drive folder and Doc by hand.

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

### Start the log automatically (optional)
In short:
- **What it does:** watches the battery voltage at the adapter, starts the normal `drive start` when you switch the car on (early enough that the crank is in the log), and runs `drive stop` after you switch it off.
- **What it sends with the key off:** up to 10 `0100` requests an hour (read-only, a sleeping ECU just doesn't answer), to tell a battery charger from the engine and to catch a key on without a crank.
- **Two known gaps:** unplug a battery charger before driving (a short drive under a charger can be missed); on a smart alternator set `probe_every_s=300` (`status` says when).
- **Start-stop car:** set `stop_after_s=600`, or a light longer than 60 s ends the log there and the rest of the drive isn't logged (`status` says when).
- **Check it:** `./diag <vehicle> auto_drive status`. **Turn it off:** `pi/autodrive.sh uninstall`.

```sh
pi/autodrive.sh install <vehicle>        # e.g. 2012-ford-fusion; starts now and at every boot
sudo loginctl enable-linger $USER        # once, if you haven't already for autostart.sh
pi/autodrive.sh status                   # service, what the watcher is doing, its last log lines
pi/autodrive.sh uninstall                # remove it
```
<details>
<summary><b>How it decides</b> (details)</summary>

- **Parked:** every 5 s it opens the port, reads the battery voltage at the OBD port (`ATRV`, answered by the OBDLink EX itself, which is powered from the OBD port's always-live 12 V), and closes the port again, so a scan or `drive` can use it between polls. With steady key-off voltage it sends the car nothing. It skips a poll when it sees another program with the port open, and car-diag's own port opens are exclusive, so two car-diag programs never share it. One exception: `obd_tool scan` (its readiness / Mode 06 part) and `obd_tool live` reopen the port through python-OBD, which can't lock it; the watcher still sees those sessions and skips its poll, so only the moment between closing and reopening is exposed. A program outside car-diag that doesn't lock the port isn't covered either.
- **Start, whichever comes first:**
  - **Key on:** switching the key on wakes the car's modules and fuel pump, and the voltage drops a little. When it stays 0.15 V or more under its resting level for 2 polls in a row, it asks the engine computer `0100` once; if it answers, the drive starts right away, before you crank. Wait for **"Logging"** from the speaker before cranking and the crank is in the log (voice off: wait until `./diag <vehicle> drive status` shows the drive running).
  - **Engine running:** voltage at or above 13.2 V (alternator charging), confirmed by one `0100` answer. This is the backup for a missed key on (a strong battery may barely drop); the log then starts after the engine was already running. No answer means a **battery charger**, or surface charge right after a drive: it logs that and makes no voltage start at that level until the voltage falls under 13.2 V or rises 0.2 V over every level where the car was silent in the last hour (a maintainer that cycles climbs back to the same level). It learns how long a maintainer usually sits under 13.2 V, and asks once when it comes back after a much longer or shorter time (unplugged, then a drive). Levels are forgotten 10 minutes after the voltage first falls off them (unplugged), or when it hasn't been back at the charger's top level for 10 minutes (unplugged with surface charge sitting at one of a charger's lower stages: only that level is kept, the higher ones are asked about again), and a return after a fall deeper than the maintainer's usual low point is asked once. A `0100` answer at a voltage no higher than the reading before (surface charge with the key on), or a rise from a charger's level or just off it (its next stage and a key on look alike), starts a drive marked "key on or running", not "engine already running". A drop under a charger's level that the car answers starts a drive marked "key on or running". While a charger's level is held it also asks `0100` once every 20 minutes (`charger_check_s`), because a charger can hide both the key-on drop and the alternator: **a drive with a charger connected can start logging up to about 20 minutes late, and a shorter drive may be missed.** These paced checks are 3 of the 6 PCM checks an hour, not extra. A short dip under a charger's level that comes back is logged as a possible drive.
  - **Crank:** a poll that lands on the crank (under 11 V) asks `0100` once. No answer means a flat battery: it asks again only after the voltage has been back over 11 V, and a flat battery bobbing around 11 V may use only 4 of the 6 hourly checks.
  - **Key-off exposure (accepted by the owner):** a door/dome-light dip can trigger at most 4 single `0100` requests an hour with the key off; a sleeping ECU just doesn't answer. After 4 in an hour it stops probing on drops until the voltage reaches 13.2 V. Voltage at or above 13.2 V with the key off (a charger, surface charge) costs at most one `0100` each time it climbs to a new level plus one every 20 minutes while it holds, and no more than 6 an hour; a charger stepping up level after level may use only 4 of those, so 2 stay for the next start. Parked worst case with the default settings: **10 key-off `0100`s an hour** (4 drop probes + 6 PCM checks; checking whether the key is off after a stop is one of the 6), plus 12 an hour with `probe_every_s` 300, or 120 an hour with 30. The hour's count carries across a service restart and a reboot (timed on the Pi's uptime, so a clock with no RTC can't reset it): a Pi stuck rebooting stays inside these caps. A charger's levels are not carried across a reboot (the crank browning the Pi out usually comes after the charger was unplugged), and the first reading after a reboot asks `0100` once, inside the caps (a smart alternator's low phase shows nothing on the voltage); with the hour's checks used it logs a "Possible drive" line instead.
- **Missed drives are never silent, with two exceptions:** whenever it holds back a possible start (a cap reached, a charger's level, stopped by hand with the engine still on, or 13.2 V+ with the car silent straight after resting: the surface charge of a short drive it didn't see, or a charger plugged in), it logs "Possible drive at HH:MM not logged: <reason>", and `auto_drive status` lists the newest 5 under **missed**, with "+ N earlier possible drives, from HH:MM" when there are more (the last 20 are kept, across restarts and reboots). Only one kind of line is folded: a battery maintainer's usual cycle ("taken as its usual cycle") is recorded once while it stays connected, `status` shows it as one "+ N of a battery maintainer's usual cycle" line with the times, and it's the first dropped when more than 20 are kept. Every other line is a possible drive: `status` shows each with its time, and none is ever taken back. Past 20, the repeating ones (dips under a charger, which are kept as one line with a count per charger session, and any line repeating its own last one within about 11 minutes at the same level: the hour's PCM checks still used, a dome light's probe cap; a held-back line is written again at once, as a new event, only when the voltage crosses 13.2 V upward or jumps more than 0.4 V, a charger's stage, from a parked level: an engine started while the checks were used; at most once every 5 minutes, so a regulating alternator or a hunting charger can't push older lines out) are dropped before the lines tied to one event (every surface-charge line, and the first line of a crank, a key-on drop, a level the car couldn't be asked about, a stalled log, the car on after a stop). A "surface charge" line (13.2 V+ with the car silent, up from resting or back at a charger's level after a 0.3 V fall) gets "(probably a battery charger: …)" added when the voltage then acts like one (back at that level after falling 0.3 V under it, or rising 0.2 V over it with the car asked and silent). **The exceptions:** (1) with a charger connected, a drive shorter than about 20 minutes whose key on doesn't show on the voltage can be missed with no line at all (see above): unplug the charger before driving. (2) On a smart alternator, a drive shorter than `probe_every_s` (5 minutes at 300) can be missed with no line when no poll lands on the crank, the key-on drop lasts under 2 polls and the voltage never reaches 13.2 V (running in the alternator's low phase, no surface charge over 13.2 V after it).
- **Stop:** no new data from the car for 60 s: the key is off (the logger keeps writing rows with no RPM), or the logger stalled (no new rows: then it asks `0100` once; silent = key off, an answer = the engine still runs and it starts a fresh drive, up to 3 times in a row). That `0100` is one of the 6 PCM checks an hour: if they're all used (a charger, a flat battery), the restart waits for one to free up, up to an hour, and it logs a "Possible drive" line saying so. Then the normal `drive stop` (which also transcribes a mic recording). RPM 0 and under 12.8 V for 60 s (`stop_after_s`) also stops it: key on and never started, or a stall. **Start-stop cars** sit at RPM 0 and about 12.4 V at a light, so on the default 60 s a light longer than that stops the log mid-drive: the rest of the drive isn't logged (it waits for key off, with a "Possible drive" line). Fix: `./diag <vehicle> auto_drive settings stop_after_s=600`. When the engine is running again at the first check after such a stop, the watcher logs it and `auto_drive status` prints "This car looks like start-stop: drives were split at a stop. Set stop_after_s=600." until you raise it.
- **After `drive stop` by hand with the engine running (or the RPM-0 backstop),** the engine computer decides when it may start again, not the voltage: a fall under 13.2 V or 0.5 V from the highest reading only makes it ask `0100`. An answer means the car is still on (a smart alternator at 12.9 V, a start-stop stop, a regulation dip): it stays stopped and asks again at most every 5 minutes (`offcheck_every_s`). Silence means key off, and the next drive is caught as usual.
- **Smart alternators** (many cars from about 2012 on) charge at 12.4–13.0 V much of the time, so a drive with a small key-on drop and no poll on the crank can be missed completely. `auto_drive status` prints a line when the last drive's running volts were under 13.4 V: set `probe_every_s=300` so a missed key on is still caught on any drive longer than 5 minutes (up to about 22 `0100`s an hour with the key off: 12 periodic + the 10 above; a shorter drive can be missed, exception 2 above).
- **Restarts of the service** in the same boot carry on where it was (`logs/.auto_drive.json`, written atomically so a brown-out never leaves it torn): a running engine isn't relabelled "Pi booted after engine start" and a hand stop isn't undone. A bad setting in `.car-diag.json` stops the service with a log line (status 78) instead of a restart loop.
- **Why it started** goes in the drive's `logs/<date>_test_drive_<HHMM>_start.json` and `drive status`: "started at key on", "started at the crank", "started after the engine was already running", "key on or running" (`car_on`: a periodic probe or a drop under a charger), or "Pi booted after engine start". A drive you start by hand is marked "manual", and the watcher leaves it alone. Logging starts at key on, but drive time runs from the first sustained movement (speed above 0 for 20 s) to the last movement, traffic stops included, stops over 3 min left out, with moving time beside it: `drive status` and `drive stop` report it, and `_start.json` records when the car first moved.
- Watcher log: `vehicles/<vehicle>/logs/auto_drive.log` (also `journalctl --user -u car-diag-autodrive`).

</details>

**Settings** (saved in `.car-diag.json`): `./diag <vehicle> auto_drive settings` lists them; change one with `key=value`:
```sh
./diag <vehicle> auto_drive settings drive_args="--mic plughw:2,0"   # record voice notes on every auto drive
./diag <vehicle> auto_drive settings wake_drop_v=0.1                 # your car's key-on drop is smaller
systemctl --user restart car-diag-autodrive                          # the watcher reads settings at start
```
`start_v` 13.2, `stop_v` 12.8 (both 9–16 V), `stop_after_s` 60 (start-stop cars: 600), `no_answer_s` 60, `poll_s` 5, `wake_drop_v` 0.15, `wake_polls` 2, `probe_cap_per_h` 4, `confirm_cap_per_h` 6, `offcheck_every_s` 300, `charger_check_s` 1200 (0 = off), `charger_clear_polls` 1, `max_restarts` 3. Bad values are refused with one line and nothing is saved. If key on is never caught on your car (status keeps saying "started after the engine was already running"), `probe_every_s=30` also asks the car `0100` every 30 s while parked. That does talk to the car with the key off, so it's off by default.

**Power limits (read this before counting on the crank):**
- The Pi must be **running before the key turns**. On a 12 V socket that's switched with the ignition, the Pi only boots at key on and takes tens of seconds, so the crank is missed. The watcher then logs **"Pi booted after engine start"** and the drive is marked that way.
- To capture the crank, power the Pi from something that's on before the key: a USB battery pack, a UPS HAT, or an always-live socket. An always-live socket runs the Pi down the car battery (about 3 W, roughly 0.25 A at 12 V: a healthy battery covers days, not weeks). Unplug it or shut it down when the car will sit.
- Cranking dips the voltage; a Pi fed from the car can brown out and reboot during the crank. A battery pack or UPS HAT avoids that.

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
- Auto-shutdown on low voltage. The tools already read battery voltage (`auto_drive` watches it while parked).
