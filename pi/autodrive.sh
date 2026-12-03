#!/usr/bin/env bash
# Start the drive log by itself when the car turns on, and stop it after it's switched off
# (tools/auto_drive.py, run as a systemd user service while the Pi is on). Opt-in.
#
#   pi/autodrive.sh install <vehicle>   set it up for one car (a name under vehicles/); run once, as your normal user
#   pi/autodrive.sh uninstall           remove it (a drive that is running keeps logging; `drive stop` ends it)
#   pi/autodrive.sh status              is it installed and running, what the watcher is doing, its last log lines
#
# Thresholds: ./diag <vehicle> auto_drive settings  (see docs/raspberry-pi.md, "Start the log automatically")
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT="car-diag-autodrive.service"
UNIT_DIR="$HOME/.config/systemd/user"

vehicle_of_unit() {
  sed -n 's#^ExecStart=.*/diag \(.*\) auto_drive run$#\1#p' "$UNIT_DIR/$UNIT" 2>/dev/null || true
}

install() {
  local v="${1:-}"
  if [ -z "$v" ]; then echo "usage: pi/autodrive.sh install <vehicle>   (./diag list shows them)" >&2; exit 2; fi
  if [ ! -d "$REPO/vehicles/$v" ] && [ ! -d "$REPO/$v" ]; then
    echo "no vehicle dir: vehicles/$v  (./diag list shows them)" >&2; exit 1
  fi
  mkdir -p "$UNIT_DIR"
  # KillMode=process: stopping or restarting the watcher never kills a drive it started (the logger, alerts and
  # mic run detached); the watcher picks that drive up again when it comes back.
  cat > "$UNIT_DIR/$UNIT" <<EOF
[Unit]
Description=car-diag: start the drive log at key on, stop it at key off
After=default.target

[Service]
Type=simple
ExecStart=$REPO/diag $v auto_drive run
Restart=on-failure
RestartSec=10
KillMode=process
RestartPreventExitStatus=78
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now "$UNIT"
  if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
    echo
    echo "One more step (needs your password): let your services start at boot without a login:"
    echo "  sudo loginctl enable-linger $USER"
  fi
  echo "Installed and started for $v. Check it: pi/autodrive.sh status"
}

uninstall() {
  systemctl --user disable --now "$UNIT" 2>/dev/null || true
  rm -f "$UNIT_DIR/$UNIT"
  systemctl --user daemon-reload
  echo "Removed. A drive it started keeps logging until: ./diag <vehicle> drive stop"
}

status() {
  echo "service: $(systemctl --user is-enabled "$UNIT" 2>/dev/null || echo not installed), $(systemctl --user is-active "$UNIT" 2>/dev/null || true)"
  local v
  v="$(vehicle_of_unit)"
  if [ -z "$v" ]; then echo "vehicle: none (not installed)"; return 0; fi
  echo "vehicle: $v"
  echo "linger:  $(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo unknown)"
  (cd "$REPO" && ./diag "$v" auto_drive status) || true
}

case "${1:-}" in
  install) install "${2:-}" ;;
  uninstall) uninstall ;;
  status) status ;;
  *) sed -n '2,9p' "$0"; exit 2 ;;
esac
