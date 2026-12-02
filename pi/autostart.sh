#!/usr/bin/env bash
# Start Claude Code (with Remote Control) in a tmux session called "car" when the Pi boots,
# so it shows up in the Claude phone app with nothing to type.
#
#   pi/autostart.sh install     set it up (a systemd user service); run once, as your normal user
#   pi/autostart.sh uninstall   remove it
#   pi/autostart.sh status      is it installed, is the session running
#   pi/autostart.sh run         what the service runs (also fine by hand): wait for internet, start the session
#
# Attach any time: tmux attach -t car   (leave without stopping Claude: Ctrl-b, then d)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="${CAR_DIAG_RC_NAME:-car-diag}"   # session name shown in the Claude app
UNIT="car-diag-claude.service"
UNIT_DIR="$HOME/.config/systemd/user"
export PATH="$HOME/.local/bin:$PATH"

run() {
  if tmux has-session -t car 2>/dev/null; then
    echo "tmux session 'car' already running"; exit 0
  fi
  # No battery clock and maybe no hotspot yet: wait up to 3 min for internet. Start anyway after that
  # (Claude still runs in tmux; restart it once you're online if Remote Control didn't connect).
  for _ in $(seq 1 90); do
    getent hosts api.anthropic.com >/dev/null 2>&1 && break
    sleep 2
  done
  command -v claude >/dev/null || { echo "claude not found in ~/.local/bin"; exit 1; }
  # When Claude exits, the window drops to a shell instead of closing, so the session stays attachable.
  tmux new-session -d -s car -c "$REPO" "claude --remote-control '$NAME'; echo; echo 'Claude exited. Start again: claude --remote-control $NAME'; exec bash -l"
  echo "started tmux session 'car' with Claude Remote Control ($NAME)"
}

install() {
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/$UNIT" <<EOF
[Unit]
Description=Claude Code with Remote Control in tmux (car-diag)
After=default.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$REPO/pi/autostart.sh run
ExecStop=-/usr/bin/tmux kill-session -t car
TimeoutStartSec=240

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable "$UNIT"
  if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
    echo
    echo "One more step (needs your password): let your services start at boot without a login:"
    echo "  sudo loginctl enable-linger $USER"
  fi
  echo "Installed. It starts at the next boot; to start it now: systemctl --user start $UNIT"
}

uninstall() {
  systemctl --user disable --now "$UNIT" 2>/dev/null || true
  rm -f "$UNIT_DIR/$UNIT"
  systemctl --user daemon-reload
  echo "Removed. (Linger left as is; undo with: sudo loginctl disable-linger $USER)"
}

status() {
  echo "service: $(systemctl --user is-enabled "$UNIT" 2>/dev/null || echo not installed), $(systemctl --user is-active "$UNIT" 2>/dev/null || true)"
  echo "linger:  $(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo unknown)"
  if tmux has-session -t car 2>/dev/null; then echo "tmux 'car': running"; else echo "tmux 'car': not running"; fi
}

case "${1:-}" in
  run) run ;;
  install) install ;;
  uninstall) uninstall ;;
  status) status ;;
  *) sed -n '2,10p' "$0"; exit 2 ;;
esac
