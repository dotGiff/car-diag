#!/usr/bin/env bash
# Start Claude Code (with Remote Control) in a tmux session called "car" when the Pi boots,
# so it shows up in the Claude phone app with nothing to type.
#
#   pi/autostart.sh install     set it up (a systemd user service); run once, as your normal user
#   pi/autostart.sh uninstall   remove it
#   pi/autostart.sh status      is it installed, is the session running
#   pi/autostart.sh run         what the service runs (also fine by hand): wait for internet, update the repo
#                               (log: ~/.cache/car-diag-autostart.log), retry a queued push to the private
#                               car-diag-devlog repo in the background, start the session, say "Car diag ready."
#   pi/autostart.sh update      update the repo now (exit 1 and the reason if it can't)
#   pi/autostart.sh notice      a failed update's reason, for Claude's SessionStart hook (prints nothing if fine)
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
  local update_ok=yes
  update_repo || update_ok=no
  retry_sync
  command -v claude >/dev/null || { echo "claude not found in ~/.local/bin"; exit 1; }
  # When Claude exits, the window drops to a shell instead of closing, so the session stays attachable.
  tmux new-session -d -s car -c "$REPO" "claude --remote-control '$NAME'; echo; echo 'Claude exited. Start again: claude --remote-control $NAME'; exec bash -l"
  echo "started tmux session 'car' with Claude Remote Control ($NAME)"
  # Headless box: say it's up (follows `./diag voice on|off`; silent without a speaker).
  sleep 5  # give Remote Control a moment to connect
  if [ "$online" = yes ]; then announce "Car diag ready."; else announce "Car diag ready, but no internet. Turn on the hotspot."; fi
  [ "$update_ok" = yes ] || announce "Update failed. Using the old version."
}

retry_sync() {
  # A push to car-diag-devlog that was queued (no network at drive stop): retry it in the background, so it
  # never holds up the session. Does nothing when nothing is queued or sync isn't set up. --max-seconds 1500:
  # sync never starts a push it can't finish by then (pushes go in groups of at most 20 MB, ~17 min each on a
  # 20 kB/s hotspot) and leaves the rest queued; 1800 s is only a backstop above that.
  (cd "$REPO" && _timeout 1800 ./diag run cloud sync --if-queued --max-seconds 1500 >>"$LOG" 2>&1 &) || true
}

announce() {
  (cd "$REPO" && _timeout 30 ./diag run cue "$1" >/dev/null 2>&1) || true
}

FAILED_NOTICE="$HOME/.cache/car-diag-update-notice"  # update failed: shown at every Claude session start until one works
ONE_TIME_NOTE="$HOME/.cache/car-diag-update-note"    # e.g. "reset after a history rewrite": shown at one session start
LOG="$HOME/.cache/car-diag-autostart.log"

stamp() {
  # No battery clock: until NTP syncs, the Pi's time is the last saved one, so say so in the log.
  local s; s=$(date '+%F %T')
  [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)" = no ] && s="$s (clock not synced)"
  printf '%s' "$s"
}

log_line() { echo "$(stamp) $*" | tee -a "$LOG"; }   # printed and kept in the log
_git() { git -C "$REPO" "$@"; }
_timeout() { if command -v timeout >/dev/null; then timeout "$@"; else shift; "$@"; fi; }  # macOS has none (tests)

pi_only_commits() {
  # Commits on the Pi with no counterpart on GitHub: not the same patch (git cherry "-") and not the same
  # author time + committer time + subject. A history rewrite such as filter-repo keeps all three and changes
  # every hash; amending or rebasing a commit on the Pi gives it a new committer time, so it counts as Pi-only.
  local up="$1" keys sign c k
  keys=$(_git log --format='%at %ct %s' "$up")
  _git cherry "$up" HEAD | while read -r sign c; do
    [ "$sign" = "+" ] || continue
    k=$(_git log -1 --format='%at %ct %s' "$c")
    grep -qxF -- "$k" <<<"$keys" || printf '%s ' "${c:0:7}"
  done
}

blocking_files() {
  # Local files the fast-forward would overwrite: tracked edits and untracked files that GitHub's update changes.
  local up="$1" theirs mine
  theirs=$(_git diff --name-only HEAD "$up")
  mine=$( { _git diff --name-only HEAD; _git ls-files --others --exclude-standard; } | sort -u)
  comm -12 <(sort -u <<<"$theirs") <(printf '%s\n' "$mine") | paste -sd' ' -
}

update_repo() {
  # Bring the tools/skills up to date before Claude starts (so it loads the new CLAUDE.md and settings).
  # Never merges; committed work is never reset away and uncommitted edits are saved before any reset.
  # vehicles/ and devlog/ are git-ignored, so updates never touch car data.
  #   behind GitHub          fast-forward (fails, and names the files, if local edits would be overwritten)
  #   diverged, nothing lost GitHub's history was rewritten and every Pi commit is already there under a new
  #                          hash: save any uncommitted edits to a patch, then reset to GitHub
  #   diverged, Pi-only work leave it alone
  # Returns 1 on failure, after logging the real reason and writing $FAILED_NOTICE, which Claude's
  # SessionStart hook shows (`pi/autostart.sh notice`) until an update works. CAR_DIAG_NO_PULL=1 skips it.
  mkdir -p "$(dirname "$LOG")"
  if [ -n "${CAR_DIAG_NO_PULL:-}" ]; then rm -f "$FAILED_NOTICE"; return 0; fi   # updates are off on purpose
  local before after up reason="" note="" own patch files changed
  before=$(_git rev-parse HEAD 2>/dev/null || echo none)
  up=$(_git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)
  if [ -z "$up" ]; then
    reason="the checkout isn't on a branch that tracks GitHub (run: git -C $REPO switch main)"
  elif ! _timeout 60 git -C "$REPO" fetch -q >>"$LOG" 2>&1; then   # the branch's own remote, whatever its name
    reason="offline: couldn't reach GitHub"
  elif _git merge-base --is-ancestor HEAD "$up"; then
    if ! _git merge --ff-only -q "$up" >>"$LOG" 2>&1; then
      files=$(blocking_files "$up")
      reason="local files on the Pi would be overwritten (${files:-see $LOG}); commit the changes from a dev machine, then remove them on the Pi and run: pi/autostart.sh update"
    fi
  else
    own=$(pi_only_commits "$up")
    if [ -n "$own" ]; then
      reason="the Pi has commits that aren't on GitHub (${own% }); push or drop them, then: pi/autostart.sh update"
    else
      patch=""
      if [ -n "$(_git status --porcelain --untracked-files=no)" ]; then
        patch="$HOME/.cache/car-diag-local-edits-$(date +%Y%m%d-%H%M%S).patch"
        if ! _git diff --binary HEAD >"$patch" 2>>"$LOG" || [ ! -s "$patch" ]; then
          reason="GitHub's history was rewritten, but the Pi's uncommitted edits couldn't be saved to $patch, so nothing was reset"
        fi
      fi
      if [ -z "$reason" ]; then
        if _git reset -q --hard "$up" >>"$LOG" 2>&1; then
          note="GitHub's history was rewritten; every Pi commit was already there, so the Pi was reset from ${before:0:7} to $up"
          [ -n "$patch" ] && note="$note. Uncommitted Pi edits were saved to $patch: commit what's worth keeping from a dev machine"
        else
          reason="GitHub's history was rewritten and the reset to $up failed (see $LOG)"
        fi
      fi
    fi
  fi
  if [ -n "$reason" ]; then
    log_line "update FAILED: $reason; still on ${before:0:7}"
    printf 'Pi update FAILED (%s): %s. This checkout is still on %s, so CLAUDE.md, skills and tools may be out of date. Tell the owner before anything else.\n' \
      "$(stamp)" "$reason" "${before:0:7}" >"$FAILED_NOTICE"
    return 1
  fi
  rm -f "$FAILED_NOTICE"
  after=$(_git rev-parse HEAD 2>/dev/null || echo none)
  if [ -n "$note" ]; then
    log_line "$note"
    printf 'Pi update (%s): %s.\n' "$(stamp)" "$note" >"$ONE_TIME_NOTE"
  elif [ "$before" != "$after" ]; then
    log_line "updated ${before:0:7} -> ${after:0:7}"
  else
    echo "$(stamp) already up to date (${after:0:7})" >>"$LOG"
  fi
  if [ "$before" != "$after" ]; then
    changed=$(_git diff --name-only "$before" "$after" 2>/dev/null || echo requirements.txt)   # no pipe: grep -q can't SIGPIPE it
    if [ "$before" = none ] || grep -qx 'requirements.txt' <<<"$changed"; then
      _timeout 600 "$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt" >>"$LOG" 2>&1 \
        || log_line "pip install failed; run ./setup.sh"
    fi
  fi
  return 0
}

notice() {
  # For Claude's SessionStart hook: the failed-update notice (until an update works), then the one-time note.
  # Only where the autostart service is installed (the Pi): a dev machine that ran `update` by hand stays quiet.
  [ -f "$UNIT_DIR/$UNIT" ] || return 0
  [ -f "$FAILED_NOTICE" ] && cat "$FAILED_NOTICE"
  if [ -f "$ONE_TIME_NOTE" ]; then cat "$ONE_TIME_NOTE"; rm -f "$ONE_TIME_NOTE"; fi
  return 0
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
  [ -f "$FAILED_NOTICE" ] && cat "$FAILED_NOTICE"
  echo "linger:  $(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo unknown)"
  if tmux has-session -t car 2>/dev/null; then echo "tmux 'car': running"; else echo "tmux 'car': not running"; fi
}

case "${1:-}" in
  run) run ;;
  install) install ;;
  uninstall) uninstall ;;
  status) status ;;
  update) update_repo || { cat "$FAILED_NOTICE"; exit 1; } ;;
  notice) notice ;;
  *) sed -n '2,12p' "$0"; exit 2 ;;
esac
