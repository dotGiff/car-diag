#!/usr/bin/env bash
# Start Claude Code (with Remote Control) in a tmux session called "car" when the Pi boots,
# so it shows up in the Claude phone app with nothing to type.
#
#   pi/autostart.sh install     set it up (a systemd user service); run once, as your normal user
#   pi/autostart.sh uninstall   remove it
#   pi/autostart.sh status      is it installed, is the session running
#   pi/autostart.sh run         what the service runs (also fine by hand): wait for internet, git pull --ff-only
#                               the repo (log: ~/.cache/car-diag-autostart.log), start the session, say "Car diag ready."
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
  local online=no
  for _ in $(seq 1 90); do
    getent hosts api.anthropic.com >/dev/null 2>&1 && { online=yes; break; }
    sleep 2
  done
  update_repo
  command -v claude >/dev/null || { echo "claude not found in ~/.local/bin"; exit 1; }
  # When Claude exits, the window drops to a shell instead of closing, so the session stays attachable.
  tmux new-session -d -s car -c "$REPO" "claude --remote-control '$NAME'; echo; echo 'Claude exited. Start again: claude --remote-control $NAME'; exec bash -l"
  echo "started tmux session 'car' with Claude Remote Control ($NAME)"
  # Headless box: say it's up (follows `./diag voice on|off`; silent without a speaker).
  sleep 5  # give Remote Control a moment to connect
  if [ "$online" = yes ]; then announce "Car diag ready."; else announce "Car diag ready, but no internet. Turn on the hotspot."; fi
}

announce() {
  (cd "$REPO" && timeout 30 ./diag run cue "$1" >/dev/null 2>&1) || true
}

update_repo() {
  # Pull the latest tools/skills before Claude starts (so it loads the new CLAUDE.md and settings).
  # Fast-forward only: never merges or overwrites local edits; any failure just keeps the current version.
  # vehicles/ and devlog/ are git-ignored, so pulls never touch your car data. Set CAR_DIAG_NO_PULL=1 to skip.
  [ -n "${CAR_DIAG_NO_PULL:-}" ] && return 0
  local log="$HOME/.cache/car-diag-autostart.log" before after
  mkdir -p "$(dirname "$log")"
  before=$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo none)
  if timeout 60 git -C "$REPO" pull --ff-only -q >>"$log" 2>&1; then
    after=$(git -C "$REPO" rev-parse HEAD)
    if [ "$before" != "$after" ]; then
      echo "$(date '+%F %T') updated ${before:0:7} -> ${after:0:7}" | tee -a "$log"
      if git -C "$REPO" diff --name-only "$before" "$after" | grep -qx 'requirements.txt'; then
        timeout 600 "$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt" >>"$log" 2>&1 \
          || echo "$(date '+%F %T') pip install failed; run ./setup.sh" | tee -a "$log"
      fi
    else
      echo "$(date '+%F %T') already up to date (${after:0:7})" >>"$log"
    fi
  else
    echo "$(date '+%F %T') pull failed (offline or local changes); keeping ${before:0:7}" | tee -a "$log"
  fi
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
  echo "last update: $(tail -n1 "$HOME/.cache/car-diag-autostart.log" 2>/dev/null || echo none)"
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
