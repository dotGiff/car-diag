#!/usr/bin/env bash
# Start Claude Code (with Remote Control) in a tmux session called "car" when the Pi boots,
# so it shows up in the Claude phone app with nothing to type.
#
#   pi/autostart.sh install     set it up (a systemd user service); run once, as your normal user
#   pi/autostart.sh uninstall   remove it
#   pi/autostart.sh status      is it installed, is the session running
#   pi/autostart.sh run         what the service runs (also fine by hand): wait for internet, update the repo
#                               if the update mode says so (log: ~/.cache/car-diag-autostart.log), retry a queued
#                               push to the private car-diag-devlog repo in the background, start the session,
#                               say "Car diag ready."
#   pi/autostart.sh update [main]
#                               update the repo now (exit 1 and the reason if it can't); no mode = the saved one
#   pi/autostart.sh notice      a failed update's reason, for Claude's SessionStart hook (prints nothing if fine)
#   pi/autostart.sh mode        the boot update mode in effect: off or main
#
# Update mode (`./diag update-mode off|main`, saved in .car-diag.json or $CAR_DIAG_CONFIG; env CAR_DIAG_UPDATE
# overrides it; CAR_DIAG_NO_PULL=1/true/yes turns the boot update off, but `pi/autostart.sh update main` still runs):
#   off      (default) never fetch or pull at boot: nothing changes on the Pi unless you update it yourself
#   main     pull the newest main (--ff-only): every commit as it lands, unreviewed. For the maintainer's own Pi
# A release mode (newest release tag only) isn't available yet: issue #113.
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
  # No battery clock and maybe no hotspot yet: wait up to 3 min for internet (a real deadline: each lookup is cut
  # off after 5 s, so a hanging DNS can't stretch it). Start anyway after that (Claude still runs in tmux; restart
  # it once you're online if Remote Control didn't connect).
  local online=no deadline=$((SECONDS + 180))
  while [ "$SECONDS" -lt "$deadline" ]; do
    _timeout 5 getent hosts api.anthropic.com >/dev/null 2>&1 && { online=yes; break; }
    [ "$SECONDS" -lt "$deadline" ] && sleep 2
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
  # Main mode: commits on the Pi with no counterpart on GitHub ($@ = GitHub's refs, e.g. origin/main):
  # not reachable from them, not the same patch (patch-id) and not the same author time + committer time +
  # subject. A history rewrite such as filter-repo keeps all three and changes every hash; amending or rebasing
  # a commit on the Pi gives it a new committer time, so it counts as Pi-only.
  local keys pids c k pid
  keys=$(_git log --format='%at %ct %s' "$@")
  pids=$(_git log -p --no-merges --no-color "$@" --not HEAD | git patch-id --stable | cut -d' ' -f1)
  for c in $(_git rev-list --reverse HEAD --not "$@"); do
    k=$(_git log -1 --format='%at %ct %s' "$c")
    grep -qxF -- "$k" <<<"$keys" && continue
    pid=$(_git show --no-color --format= -p "$c" | git patch-id --stable | cut -d' ' -f1)
    [ -n "$pid" ] && grep -qxF -- "$pid" <<<"$pids" && continue
    printf '%s ' "${c:0:7}"
  done
}

LEFT=refs/car-diag/left   # commits an update moved away from that no other ref kept

on_github() {
  # HEAD is on a GitHub branch (as last fetched): leaving it can't lose anything.
  [ -n "$(_git for-each-ref --contains HEAD refs/remotes 2>/dev/null)" ]
}

keep_if_dropped() {
  # Right before a reset of branch $1 (e.g. refs/heads/main): if no other ref contains HEAD, the reset would leave
  # it unreferenced, so save it as $LEFT/<UTC time> and print that ref (nothing printed: no need). Returns 1 if the
  # ref can't be created: the caller must not reset then. Only another local branch or a local tag counts as
  # keeping it: remote refs go with the next prune, and the stash isn't a place anyone looks.
  local refs name try i
  refs=$(_git for-each-ref --contains HEAD --format='%(refname)' refs/heads refs/tags 2>/dev/null \
    | grep -vxF -- "$1" || true)
  [ -z "$refs" ] || return 0
  name="$LEFT/$(date -u +%Y%m%dT%H%M%SZ)"
  for i in 1 2 3 4 5; do
    try="$name"; [ "$i" = 1 ] || try="$name-$i"
    if _git update-ref "$try" HEAD "" >>"$LOG" 2>&1; then printf '%s' "$try"; return 0; fi
  done
  return 1
}

FETCH_REASON=""
fetch_from() {
  # $1 = the remote (for messages), $2... = git fetch's arguments. On failure sets FETCH_REASON: "offline" only
  # when git couldn't get through to the network (name lookup, no route, connection timeout), "timed out" when
  # the whole fetch took over 60 s, else what git said. Never waits for a password or host-key prompt: no one
  # is there to answer at boot.
  local remote="$1" err rc=0 last
  shift
  err=$(GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -oBatchMode=yes}" \
    _timeout 60 git -C "$REPO" fetch -q "$@" 2>&1) || rc=$?
  [ -z "$err" ] || printf '%s\n' "$err" >>"$LOG"
  [ "$rc" = 0 ] && return 0
  if [ "$rc" = 124 ]; then
    FETCH_REASON="fetching from GitHub ($remote) timed out after 60 s (slow connection?)"
  elif grep -qiE "could not resolve|name resolution|name or service not known|network is unreachable|no route to host|timed out" <<<"$err"; then
    FETCH_REASON="offline: couldn't reach GitHub"
  else
    # git's first fatal/error line says what went wrong (the lines after it are generic advice)
    last=$( { grep -E '^(fatal|error): ' <<<"$err" || grep -v '^[[:space:]]*$' <<<"$err" || true; } | sed -n 1p \
      | sed -E 's/^(fatal|error): //; s/[.[:space:]]+$//' | cut -c1-200)
    FETCH_REASON="fetching from GitHub ($remote) failed: ${last:-git exited $rc}"
  fi
  return 1
}

not_tracked_here() {
  # Untracked and ignored files in the worktree, one per line (vehicles/, devlog/ and .car-diag.json are
  # ignored, and git overwrites or deletes ignored files without asking, so they count too).
  _git -c core.quotepath=off ls-files --others --exclude-standard
  _git -c core.quotepath=off ls-files --others --ignored --exclude-standard
}

collisions() {
  # Local untracked or ignored paths that moving the worktree to $1 (a commit) would overwrite or delete, one per
  # line: the same path tracked there, or one is a directory of the other (GitHub tracks the file vehicles/x
  # where the Pi has vehicles/x/profile.md, or the reverse). Check before every checkout, merge or reset.
  awk -F/ 'FILENAME == ARGV[1] {
             tracked[$0] = 1; d = $1
             for (i = 2; i <= NF; i++) { dirs[d] = 1; d = d "/" $i }
             next
           }
           $0 == "" { next }
           ($0 in tracked) || ($0 in dirs) { print; next }
           { d = $1
             for (i = 2; i <= NF; i++) { if (d in tracked) { print; next }; d = d "/" $i } }' \
    <(_git -c core.quotepath=off ls-tree -r --name-only "$1") <(not_tracked_here) | sort -u
}

name_files() {   # stdin: paths, one per line -> "a b c" (at most 10, then "and N more")
  awk 'NF { n++; if (n <= 10) out = out (n > 1 ? " " : "") $0 }
       END { if (n > 10) out = out " and " (n - 10) " more"; printf "%s", out }'
}

blocking_files() {
  # Local files a move to $1 would overwrite, named (empty: none). $2 = ff (default): also tracked edits to files
  # the fast-forward changes; reset: untracked and ignored only (tracked edits go to a patch first).
  { collisions "$1"
    if [ "${2:-ff}" = ff ]; then
      comm -12 <(_git diff --name-only HEAD "$1" | sort -u) <(_git diff --name-only HEAD | sort -u)
    fi
  } | sort -u | name_files
}

blocked_reason() {   # $1 = the files (empty: see the log)
  printf 'local files on the Pi would be overwritten (%s); commit the changes from a dev machine, then move them away on the Pi and run: pi/autostart.sh update main' \
    "${1:-see $LOG}"
}

config_value() {
  # One string value from the settings file ./diag writes ($CAR_DIAG_CONFIG, else .car-diag.json), or nothing.
  # Not JSON, not an object, or not a string: nothing (like tools/platform_util.py load_config()).
  local py="$REPO/.venv/bin/python" cfg="${CAR_DIAG_CONFIG:-$REPO/.car-diag.json}"
  [ -x "$py" ] || py=python3
  [ -f "$cfg" ] || return 0
  "$py" -I -c 'import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    d = {}
v = d.get(sys.argv[2], "") if isinstance(d, dict) else ""
sys.stdout.write(v if isinstance(v, str) else "")' "$cfg" "$1" 2>/dev/null || true
}

_trim_lower() {   # trim whitespace at the ends only, lowercase (ASCII): same as platform_util.update_mode()
  local v="$1" ws=$' \t\n\r\v\f'
  v="${v#"${v%%[!$ws]*}"}"
  v="${v%"${v##*[!$ws]}"}"
  printf '%s' "$v" | LC_ALL=C tr '[:upper:]' '[:lower:]'
}

update_mode() {
  # off | main: CAR_DIAG_NO_PULL=1/true/yes = off, then CAR_DIAG_UPDATE, then "update" in the settings file.
  # Default and anything unknown (including "release", not available yet: #113): off. Keep in step with
  # tools/platform_util.py update_mode().
  local m
  case "$(_trim_lower "${CAR_DIAG_NO_PULL:-}")" in 1|true|yes) echo off; return 0 ;; esac
  if [ -n "${CAR_DIAG_UPDATE:-}" ]; then m="$CAR_DIAG_UPDATE"
  else m=$(config_value update)
  fi
  case "$(_trim_lower "$m")" in main) echo main ;; *) echo off ;; esac
}

update_repo() {
  # Bring the tools/skills up to date before Claude starts (so it loads the new CLAUDE.md and settings).
  # $1 = main from the command line, else the saved update mode (off by default: no fetch at all).
  # Mode main pulls GitHub's main into the local main branch, from the remote main tracks. Never merges.
  #   on another branch      refuse (boot updates only pull main)
  #   detached HEAD          on a GitHub branch: switch to main first (back again if the update then fails);
  #                          otherwise refuse
  # Before every checkout, merge or reset: no untracked or ignored file may be overwritten or deleted, including a
  # file where the target has a directory or the reverse (collisions); else refuse and name them.
  #   behind GitHub's main   fast-forward, unless local files would be overwritten (tracked edits, untracked or
  #                          ignored files such as vehicles/ data at a path GitHub now tracks): then refuse
  #   diverged, nothing lost GitHub's history was rewritten and every Pi commit is already there under a new
  #                          hash: unless an untracked or ignored file is in the way, save uncommitted edits to a
  #                          patch and the old commit as $LEFT/<time>, then reset to GitHub's main
  #   diverged, Pi-only work leave it alone
  # Returns 1 on failure, after logging the real reason and writing $FAILED_NOTICE, which Claude's
  # SessionStart hook shows (`pi/autostart.sh notice`) until an update works.
  mkdir -p "$(dirname "$LOG")"
  local mode="${1:-}"
  [ -n "$mode" ] || mode=$(update_mode)
  if [ "$mode" = off ]; then   # updates are off on purpose: an old failure no longer applies
    rm -f "$FAILED_NOTICE"
    log_line "boot updates are off; update now: pi/autostart.sh update main; at every boot: ./diag update-mode main"
    return 0
  fi
  local switched=no before after from target="" up show remote branch reason="" note="" own patch files left="" at changed
  before=$(_git rev-parse HEAD 2>/dev/null || echo none)
  branch=$(_git symbolic-ref -q --short HEAD 2>/dev/null || true)
  up=$(_git rev-parse --symbolic-full-name 'main@{u}' 2>/dev/null || true)   # refs/remotes/<remote>/main
  show=${up#refs/remotes/}
  remote=$(_git config branch.main.remote 2>/dev/null || true)
  if [ -z "$up" ] || [ "$up" = "$show" ] || [ -z "$remote" ]; then
    reason="the checkout has no local main branch that tracks GitHub (run: git -C $REPO switch main)"
  elif [ -n "$branch" ] && [ "$branch" != main ]; then
    reason="the checkout is on branch '$branch', not main; boot updates only pull main (run: git -C $REPO switch main)"
  elif ! fetch_from "$remote" "$remote"; then   # the remote main tracks, whatever its name
    reason="$FETCH_REASON"
  elif [ -z "$branch" ] && ! on_github; then
    reason="the checkout is detached at ${before:0:7}, which isn't on GitHub; push or drop that work, then: git -C $REPO switch main"
  elif [ -z "$branch" ] && files=$(collisions refs/heads/main | name_files) && [ -n "$files" ]; then
    reason="switching from the detached checkout (${before:0:7}) to main would overwrite files on the Pi that git doesn't track ($files); move them away, then: pi/autostart.sh update main"
  elif [ -z "$branch" ] && ! _git checkout -q main -- >>"$LOG" 2>&1; then
    reason="couldn't switch from the detached checkout (${before:0:7}) to main (local edits in the way? see $LOG)"
  else
    [ -n "$branch" ] || switched=yes
    target="$up"
  fi
  if [ -z "$reason" ]; then
    if _git merge-base --is-ancestor HEAD "$target"; then
      files=$(blocking_files "$target")   # merge refuses tracked edits and untracked files, but not ignored ones
      if [ -n "$files" ] || ! _git merge --ff-only -q "$target" >>"$LOG" 2>&1; then
        reason=$(blocked_reason "$files")
      fi
    else
      own=$(pi_only_commits "$target")
      files=$(blocking_files "$target" reset)
      if [ -n "$own" ]; then
        reason="the Pi has commits that aren't on GitHub (${own% }). If they're the Pi's own work, push them from a computer; if GitHub dropped them on purpose, reset the Pi to GitHub: git -C $REPO reset --keep $show"
      elif [ -n "$files" ]; then
        reason="GitHub's history was rewritten, but resetting to it would overwrite files on the Pi that git doesn't track ($files); move them away, then: pi/autostart.sh update main"
      else
        patch=""
        if [ -n "$(_git status --porcelain --untracked-files=no)" ]; then
          patch="$HOME/.cache/car-diag-local-edits-$(date +%Y%m%d-%H%M%S)-$$.patch"   # never overwrites an older one
          if ! ( set -C; _git diff --binary HEAD >"$patch" ) 2>>"$LOG" || [ ! -s "$patch" ]; then
            reason="GitHub's history was rewritten, but the Pi's uncommitted edits couldn't be saved to $patch, so nothing was reset"
            patch=""
          fi
        fi
        from=$(_git rev-parse HEAD)
        if [ -z "$reason" ] && ! left=$(keep_if_dropped refs/heads/main); then
          reason="GitHub's history was rewritten, but the Pi's commit ${from:0:7} couldn't be saved under $LEFT (see $LOG), so nothing was reset"
        fi
        if [ -z "$reason" ]; then
          if _git reset -q --hard "$target" >>"$LOG" 2>&1; then
            note="GitHub's history was rewritten; every Pi commit was already there, so the Pi was reset from ${from:0:7} to $show"
            [ -z "$left" ] || note="$note. The old commit is kept as $left (see it: git -C $REPO log $left)"
            [ -z "$patch" ] || note="$note. Uncommitted Pi edits were saved to $patch: commit what's worth keeping from a dev machine"
          else
            [ -z "$left" ] || _git update-ref -d "$left" >>"$LOG" 2>&1 || true
            reason="GitHub's history was rewritten and the reset to $show failed (see $LOG)"
          fi
        fi
        # the edits were saved even though nothing moved: say where (the worktree still has them too)
        [ -z "$reason" ] || [ -z "$patch" ] || reason="$reason; the uncommitted edits were also saved to $patch"
      fi
    fi
  fi
  if [ -n "$reason" ]; then
    # left a detached checkout for main but couldn't update it: go back, so "still on" is true
    at="still on ${before:0:7}"
    if [ "$switched" = yes ]; then
      files=$(collisions "$before" | name_files)
      if [ -n "$files" ]; then
        at="now on main ($(_git rev-parse --short=7 HEAD 2>/dev/null || echo unknown)), not back on ${before:0:7} (switching back would overwrite files git doesn't track: $files)"
      elif ! _git checkout -q --detach "$before" >>"$LOG" 2>&1; then
        at="now on main ($(_git rev-parse --short=7 HEAD 2>/dev/null || echo unknown)), not back on ${before:0:7} (switching back failed too; run: git -C $REPO checkout --detach ${before:0:7})"
      fi
    fi
    log_line "update ($mode) FAILED: $reason; $at"
    printf 'Pi update FAILED (%s): %s. This checkout is %s, so CLAUDE.md, skills and tools may be out of date. Tell the owner before anything else.\n' \
      "$(stamp)" "$reason" "$at" >"$FAILED_NOTICE"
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
# run waits up to 3 min for internet, then a fetch (60 s limit), a pip install when requirements change (600 s
# limit) and a spoken line (30 s limit): about 15 min at worst. 240 s could kill it mid-update. 1200 s covers every
# step with room to spare and still stops a real hang (a step with no limit of its own, e.g. a stuck checkout).
TimeoutStartSec=1200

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
  echo "boot updates: $(update_mode) (change: ./diag update-mode off|main)"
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
  update)
    case "${2:-}" in
      ""|main) ;;
      release) echo "release mode isn't available yet (#113); use: pi/autostart.sh update main"; exit 2 ;;
      *) echo "usage: pi/autostart.sh update [main]"; exit 2 ;;
    esac
    update_repo "${2:-}" || { cat "$FAILED_NOTICE"; exit 1; } ;;
  notice) notice ;;
  mode) update_mode ;;
  *) sed -n '2,23p' "$0"; exit 2 ;;
esac
