#!/usr/bin/env bash
# Shut down or reboot the Pi without a password, so Claude (or you) can do it from the phone.
#
#   pi/power.sh off       say "Shutting down", then power off. Unplug when the green light stops blinking.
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

case "${1:-}" in
  off)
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
  *) sed -n '2,10p' "$0"; exit 2 ;;
esac
