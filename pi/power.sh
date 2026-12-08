#!/usr/bin/env bash
# Shut down or reboot the Pi without a password, so Claude (or you) can do it from the phone.
#
#   pi/power.sh off       say "Shutting down", then power off. Unplug when the green light stops blinking.
#                         First checks devlog/ and every car: if files haven't been pushed to the private
#                         car-diag-devlog repo yet (`cloud pending --all`), it lists them and does NOT power off.
#   pi/power.sh off --anyway   power off even with files waiting to be pushed (they stay on the Pi)
#   pi/power.sh reboot    say "Rebooting", then reboot (Claude comes back on its own if autostart is installed)
#   pi/power.sh setup     once, needs your password: allow your user to power off/reboot without one
#   pi/power.sh remove    undo setup
#
# setup adds a polkit rule for this user only, for power-off and reboot only (nothing else gets
# password-free). Works from SSH, a Connect shell, and Claude running in tmux.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RULE=/etc/polkit-1/rules.d/50-car-diag-power.rules

say() {  # spoken if voice is on and a speaker is attached; always printed
  (cd "$REPO" && ./diag run cue "$1" >/dev/null 2>&1) || true
  echo "$1"
}

check_uploads() {  # CHECK_RC / CHECK_OUT from `cloud pending --all` (0 ok or not set up, 3 pending, 4 only never-pushed files, 1 can't check)
  CHECK_RC=0
  CHECK_OUT="$(cd "$REPO" && ./diag run cloud pending --all --quiet 2>&1)" || CHECK_RC=$?
}

indent() { if [ -n "$1" ]; then printf '%s\n' "$1" | sed 's/^/  /'; fi; }

case "${1:-}" in
  off)
    anyway=""
    if [ "${2:-}" = "--anyway" ]; then anyway=1
    elif [ -n "${2:-}" ]; then echo "unknown option: $2 (only --anyway)"; exit 2
    fi
    check_uploads
    case "$CHECK_RC" in
      0|4)  # nothing to push (or sync not set up: a note); audio/video and too-big files are never pushed, so show them but don't block
        if [ -n "$CHECK_OUT" ]; then printf '%s\n' "$CHECK_OUT"; fi ;;
      3)
        if [ -n "$anyway" ]; then
          echo "Powering off anyway. Left on the Pi, not in the car-diag-devlog repo:"
          indent "$CHECK_OUT"
        else
          echo "Not shutting down: these files haven't been pushed to the car-diag-devlog repo yet."
          indent "$CHECK_OUT"
          echo "Push them first (./diag run cloud sync, or tell Claude \"back up\"), or power off anyway: pi/power.sh off --anyway"
          say "Files not backed up yet. Not shutting down." >/dev/null
          exit 1
        fi ;;
      *)
        if [ -n "$anyway" ]; then
          echo "Powering off anyway; couldn't check for files waiting to be pushed (exit $CHECK_RC):"
          indent "$CHECK_OUT"
        else
          echo "Not shutting down: couldn't check for files waiting to be pushed (exit $CHECK_RC):"
          indent "$CHECK_OUT"
          echo "Power off anyway: pi/power.sh off --anyway"
          exit 1
        fi ;;
    esac
    say "Shutting down. Unplug when the green light stops blinking."
    exec systemctl poweroff --no-ask-password ;;
  reboot)
    say "Rebooting."
    exec systemctl reboot --no-ask-password ;;
  setup)
    sudo tee "$RULE" >/dev/null <<EOF
// car-diag: let $USER power off / reboot without a password (pi/power.sh)
polkit.addRule(function (action, subject) {
  if (subject.user == "$USER" &&
      /^org\.freedesktop\.login1\.(power-off|reboot)(-multiple-sessions|-ignore-inhibit)?$/.test(action.id)) {
    return polkit.Result.YES;
  }
});
EOF
    sudo chmod 644 "$RULE"
    echo "Done: '$USER' can now run pi/power.sh off|reboot without a password." ;;
  remove)
    sudo rm -f "$RULE"
    echo "Removed. Shutdown needs sudo again." ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
