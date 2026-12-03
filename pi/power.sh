#!/usr/bin/env bash
# Shut down or reboot the Pi without a password, so Claude (or you) can do it from the phone.
#
#   pi/power.sh off       say "Shutting down", then power off. Unplug when the green light stops blinking.
#                         First checks every car with a Drive folder: if files haven't been uploaded yet
#                         (`cloud pending --all`), it lists them and does NOT power off.
#   pi/power.sh off --anyway   power off even with files waiting to upload (they stay on the Pi)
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

uploads_pending() {  # 0 = nothing waiting; else prints what is (or why the check failed)
  local out rc=0
  out="$(cd "$REPO" && ./diag run cloud pending --all 2>&1)" || rc=$?
  [ "$rc" -eq 0 ] && return 0
  if [ "$rc" -eq 3 ]; then
    echo "Not shutting down: these files haven't reached Google Drive yet."
    echo "$out" | sed 's/^/  /'
    echo "Upload them first (tell Claude \"update the car file\"), or power off anyway: pi/power.sh off --anyway"
  else
    echo "Not shutting down: couldn't check for files waiting to upload (exit $rc):"
    echo "$out" | sed 's/^/  /'
    echo "Power off anyway: pi/power.sh off --anyway"
  fi
  return 1
}

case "${1:-}" in
  off)
    if [ "${2:-}" = "--anyway" ]; then
      if ! out="$(cd "$REPO" && ./diag run cloud pending --all 2>&1)"; then
        echo "Powering off anyway. Left on the Pi, not in Google Drive:"
        echo "$out" | sed 's/^/  /'
      fi
    elif [ -n "${2:-}" ]; then
      echo "unknown option: $2 (only --anyway)"; exit 2
    elif ! uploads_pending; then
      say "Files not uploaded yet. Not shutting down." >/dev/null
      exit 1
    fi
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
