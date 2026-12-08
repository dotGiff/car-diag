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
#   pi/autostart.sh update [release|main]
#                               update the repo now (exit 1 and the reason if it can't); no mode = the saved one
#   pi/autostart.sh notice      a failed update's reason, for Claude's SessionStart hook (prints nothing if fine)
#   pi/autostart.sh mode        the boot update mode in effect: off, release or main
#
# Update mode (`./diag update-mode off|release|main`, saved in .car-diag.json or $CAR_DIAG_CONFIG; env
# CAR_DIAG_UPDATE overrides it; CAR_DIAG_NO_PULL=1/true/yes turns the boot update off, but an explicit
# `pi/autostart.sh update release|main` still runs):
#   off      (default) never fetch or pull at boot: nothing changes on the Pi unless you update it yourself
#   release  check out GitHub's highest release tag vX.Y.Z, detached (never an untagged commit; local main stays
#            put and `update main` returns to it)
#   main     pull the newest main (--ff-only): every commit as it lands, unreviewed. For the maintainer's own Pi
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

RELEASES=refs/car-diag/releases   # GitHub's release tags, fetched here so local refs/tags are never touched
LEFT=refs/car-diag/left           # commits an update moved away from that no other ref kept

on_github() {
  # HEAD is on a GitHub branch or release (as last fetched): nothing on it can be lost. Main mode, leaving a release.
  [ -n "$(_git for-each-ref --contains HEAD refs/remotes "$RELEASES" 2>/dev/null)" ]
}

keep_if_dropped() {
  # Before moving HEAD: if no ref but $1 (the branch about to move, or nothing) contains it, it would be left
  # unreferenced (a Pi commit on a GitHub branch since deleted, a withdrawn release): save it under $LEFT and print
  # the ref. A local tag or branch counts as keeping it.
  local refs name i=1
  refs=$(_git for-each-ref --contains HEAD --format='%(refname)' 2>/dev/null | grep -vxF -- "${1:-HEAD}" || true)
  [ -z "$refs" ] || return 0
  name="$LEFT/$(date -u +%Y%m%dT%H%M%SZ)"
  while ! _git update-ref "$name$([ "$i" = 1 ] || echo "-$i")" HEAD "" 2>/dev/null; do
    i=$((i + 1)); [ "$i" -le 20 ] || return 0
  done
  printf '%s' "$name$([ "$i" = 1 ] || echo "-$i")"
}

FETCH_REASON=""
fetch_from() {
  # $1 = the remote (for messages), $2... = git fetch's arguments. On failure sets FETCH_REASON: "offline" only
  # when git couldn't get through to the network (name lookup, no route, timeout), else what git said.
  local remote="$1" err rc=0 last
  shift
  err=$(_timeout 60 git -C "$REPO" fetch -q "$@" 2>&1) || rc=$?
  [ -z "$err" ] || printf '%s\n' "$err" >>"$LOG"
  [ "$rc" = 0 ] && return 0
  if [ "$rc" = 124 ] || grep -qiE "could not resolve|name resolution|name or service not known|network is unreachable|no route to host|timed out" <<<"$err"; then
    FETCH_REASON="offline: couldn't reach GitHub"
  else
    # git's first fatal/error line says what went wrong (the lines after it are generic advice)
    last=$( { grep -E '^(fatal|error): ' <<<"$err" || grep -v '^[[:space:]]*$' <<<"$err" || true; } | sed -n 1p \
      | sed -E 's/^(fatal|error): //; s/[.[:space:]]+$//' | cut -c1-200)
    FETCH_REASON="fetching from GitHub ($remote) failed: ${last:-git exited $rc}"
  fi
  return 1
}

blocking_files() {
  # Local files the fast-forward would overwrite: tracked edits and untracked files that GitHub's update changes.
  local up="$1" theirs mine
  theirs=$(_git diff --name-only HEAD "$up")
  mine=$( { _git diff --name-only HEAD; _git ls-files --others --exclude-standard; } | sort -u)
  comm -12 <(sort -u <<<"$theirs") <(printf '%s\n' "$mine") | paste -sd' ' -
}

blocked_reason() {   # $1 = target, $2 = mode
  local files
  files=$(blocking_files "$1")
  printf 'local files on the Pi would be overwritten (%s); commit the changes from a dev machine, then remove them on the Pi and run: pi/autostart.sh update %s' \
    "${files:-see $LOG}" "$2"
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
  # off | release | main: CAR_DIAG_NO_PULL=1/true/yes = off, then CAR_DIAG_UPDATE, then "update" in the settings
  # file. Default and anything unknown: off. Keep in step with tools/platform_util.py update_mode().
  local m
  case "$(_trim_lower "${CAR_DIAG_NO_PULL:-}")" in 1|true|yes) echo off; return 0 ;; esac
  if [ -n "${CAR_DIAG_UPDATE:-}" ]; then m="$CAR_DIAG_UPDATE"
  else m=$(config_value update)
  fi
  case "$(_trim_lower "$m")" in release) echo release ;; main) echo main ;; *) echo off ;; esac
}

RELEASE_RE='^v[0-9]+\.[0-9]+\.[0-9]+$'   # release tags; anything else (v1.2.0-rc1, nightly) is never picked

update_repo() {
  # Bring the tools/skills up to date before Claude starts (so it loads the new CLAUDE.md and settings).
  # $1 = release|main from the command line, else the saved update mode (off by default: no fetch at all).
  # Never merges; committed work is never reset away and uncommitted edits are saved before any reset.
  # vehicles/ and devlog/ are git-ignored, so updates never touch car data.
  # release: the target is GitHub's highest vX.Y.Z tag (version order; a withdrawn tag is gone, so the next highest),
  #   fetched into $RELEASES (never refs/tags), checked out detached, so the local main branch never follows a
  #   release. Before moving: no Pi-only commits (reachable from HEAD but from no remote branch, no release, and
  #   none of GitHub's commits seen before this fetch: a release GitHub later withdrew is never Pi work), and no
  #   local edits in the way. A commit the move would leave with no ref at all is kept under $LEFT (one-time note).
  # main: the target is GitHub's main (from a detached release checkout: switch back to main first).
  #   behind the target      fast-forward (fails, and names the files, if local edits would be overwritten)
  #   diverged, nothing lost GitHub's history was rewritten and every Pi commit is already there under a new
  #                          hash: save any uncommitted edits to a patch, then reset to the target
  #   diverged, Pi-only work leave it alone
  # Returns 1 on failure, after logging the real reason and writing $FAILED_NOTICE, which Claude's
  # SessionStart hook shows (`pi/autostart.sh notice`) until an update works.
  mkdir -p "$(dirname "$LOG")"
  local mode="${1:-}"
  [ -n "$mode" ] || mode=$(update_mode)
  if [ "$mode" = off ]; then   # updates are off on purpose: an old failure no longer applies
    rm -f "$FAILED_NOTICE"
    log_line "boot updates are off; update now: pi/autostart.sh update release (or main); at every boot: ./diag update-mode release (or main)"
    return 0
  fi
  local switched=no before after target="" label="" up="" remote branch known newest info="" reason="" note="" own patch changed
  local left="" left_note="" at
  before=$(_git rev-parse HEAD 2>/dev/null || echo none)
  branch=$(_git symbolic-ref -q --short HEAD 2>/dev/null || true)
  if [ "$mode" = main ]; then
    # On a branch: its upstream. Detached (after a release update): local main's upstream, switched to below.
    if [ -n "$branch" ]; then
      up=$(_git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)
    else
      up=$(_git rev-parse --abbrev-ref --symbolic-full-name 'main@{u}' 2>/dev/null || true)
    fi
    remote=$(_git config "branch.${branch:-main}.remote" 2>/dev/null || true)
    if [ -z "$up" ] || [ -z "$remote" ]; then
      reason="the checkout isn't on a branch that tracks GitHub (run: git -C $REPO switch main)"
    elif ! fetch_from "$remote" "$remote"; then   # the branch's own remote, whatever its name
      reason="$FETCH_REASON"
    elif [ -z "$branch" ] && ! on_github; then
      reason="the checkout is detached at ${before:0:7}, which isn't on GitHub; push or drop that work, then: git -C $REPO switch main"
    elif [ -z "$branch" ] && ! _git checkout -q main -- >>"$LOG" 2>&1; then
      reason="couldn't switch from the release checkout (${before:0:7}) back to main (local edits in the way? see $LOG)"
    else
      [ -n "$branch" ] || switched=yes
      target="$up"; label="$up"
    fi
  else   # release: on a branch or a detached HEAD; fetch from the branch's remote, else origin
    remote=""
    [ -n "$branch" ] && remote=$(_git config "branch.$branch.remote" 2>/dev/null || true)
    [ -n "$remote" ] || remote=origin
    # GitHub's commits as this checkout knew them before the fetch: its remote branches and the releases that point
    # at or contain HEAD (the fetch may move or delete them). Never local tags: a Pi commit tagged here is Pi work.
    known=$( { _git for-each-ref --format='%(objectname)' refs/remotes
               _git for-each-ref --contains HEAD --format='%(objectname)' "$RELEASES"; } 2>/dev/null | sort -u || true)
    if ! _git remote get-url "$remote" >/dev/null 2>&1; then
      reason="the checkout has no remote '$remote' to fetch releases from"
    # GitHub's v* tags into $RELEASES (forced: a moved tag is taken; pruned: a deleted one goes), plus the branches.
    # --no-tags and the private namespace: local refs/tags (pi-experiment, a Pi's own v9.9.9) are never touched
    elif ! fetch_from "$remote" --no-tags --force --prune "$remote" "+refs/heads/*:refs/remotes/$remote/*" \
        "+refs/tags/v*:$RELEASES/v*"; then
      reason="$FETCH_REASON"
    else
      newest=$(_git for-each-ref --sort=-v:refname --format='%(refname:lstrip=3)' "$RELEASES" \
        | grep -E "$RELEASE_RE" | sed -n 1p || true)
      if [ -z "$newest" ]; then
        info="no release yet; staying on ${before:0:7}"
      elif [ "$(_git rev-parse "$RELEASES/$newest^{commit}")" = "$before" ]; then
        info="up to date ($newest)"
      else
        # shellcheck disable=SC2086   # $known: one hash per word
        own=$(_git rev-list HEAD --not --remotes --glob="$RELEASES/*" $known | cut -c1-7 | paste -sd' ' -)
        if [ -n "$own" ]; then
          [ "${#own}" -le 160 ] || own="${own:0:160}..."
          reason="the Pi has commits that aren't on GitHub ($own); push or drop them, then: pi/autostart.sh update release"
        else
          target="$RELEASES/$newest^{commit}"; label="$newest"
        fi
      fi
    fi
  fi
  if [ -z "$reason" ] && [ -n "$info" ]; then
    rm -f "$FAILED_NOTICE"
    log_line "$info"
    return 0
  fi
  if [ -z "$reason" ] && [ "$mode" = release ]; then
    # any direction (newer, a tag moved sideways, a withdrawn release's lower successor); uncommitted edits that
    # don't collide are carried over, colliding ones stop it
    left=$(keep_if_dropped)
    if ! _git checkout -q --detach "$target" >>"$LOG" 2>&1; then
      reason=$(blocked_reason "$target" "$mode")
    fi
  elif [ -z "$reason" ]; then
    if _git merge-base --is-ancestor HEAD "$target"; then
      if ! _git merge --ff-only -q "$target" >>"$LOG" 2>&1; then
        reason=$(blocked_reason "$target" "$mode")
      fi
    else
      own=$(pi_only_commits "$target")
      if [ -n "$own" ]; then
        reason="the Pi has commits that aren't on GitHub (${own% }); push or drop them, then: pi/autostart.sh update $mode"
      else
        patch=""
        if [ -n "$(_git status --porcelain --untracked-files=no)" ]; then
          patch="$HOME/.cache/car-diag-local-edits-$(date +%Y%m%d-%H%M%S).patch"
          if ! _git diff --binary HEAD >"$patch" 2>>"$LOG" || [ ! -s "$patch" ]; then
            reason="GitHub's history was rewritten, but the Pi's uncommitted edits couldn't be saved to $patch, so nothing was reset"
          fi
        fi
        if [ -z "$reason" ]; then
          left=$(keep_if_dropped "refs/heads/$(_git symbolic-ref -q --short HEAD 2>/dev/null || echo HEAD)")
          if _git reset -q --hard "$target" >>"$LOG" 2>&1; then
            note="GitHub's history was rewritten; every Pi commit was already there, so the Pi was reset from ${before:0:7} to $label"
            [ -n "$patch" ] && note="$note. Uncommitted Pi edits were saved to $patch: commit what's worth keeping from a dev machine"
          else
            reason="GitHub's history was rewritten and the reset to $label failed (see $LOG)"
          fi
        fi
      fi
    fi
  fi
  if [ -n "$reason" ]; then
    # left the release checkout for main but couldn't update it: go back, so "still on" is true
    at="still on ${before:0:7}"
    if [ "$switched" = yes ] && ! _git checkout -q --detach "$before" >>"$LOG" 2>&1; then
      at="now on main ($(_git rev-parse --short=7 HEAD 2>/dev/null || echo unknown)), not back on the release ${before:0:7} (switching back failed too; run: git -C $REPO checkout --detach ${before:0:7})"
    fi
    log_line "update ($mode) FAILED: $reason; $at"
    printf 'Pi update FAILED (%s): %s. This checkout is %s, so CLAUDE.md, skills and tools may be out of date. Tell the owner before anything else.\n' \
      "$(stamp)" "$reason" "$at" >"$FAILED_NOTICE"
    return 1
  fi
  rm -f "$FAILED_NOTICE"
  after=$(_git rev-parse HEAD 2>/dev/null || echo none)
  if [ -n "$left" ]; then   # the commit the Pi was on is no longer on GitHub and nothing else kept it
    left_note="the commit it was on (${before:0:7}) is no longer on GitHub, so it was kept as $left (see it: git -C $REPO log $left)"
    if [ -n "$note" ]; then note="$note. Also, $left_note"
    elif [ "$mode" = release ]; then note="updated ${before:0:7} -> ${after:0:7} (release $label); $left_note"
    else note="updated ${before:0:7} -> ${after:0:7}; $left_note"; fi
  fi
  if [ -n "$note" ]; then
    log_line "$note"
    printf 'Pi update (%s): %s.\n' "$(stamp)" "$note" >"$ONE_TIME_NOTE"
  elif [ "$before" != "$after" ]; then
    if [ "$mode" = release ]; then log_line "updated ${before:0:7} -> ${after:0:7} (release $label)"
    else log_line "updated ${before:0:7} -> ${after:0:7}"; fi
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
  echo "boot updates: $(update_mode) (change: ./diag update-mode off|release|main)"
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
    case "${2:-}" in ""|release|main) ;; *) echo "usage: pi/autostart.sh update [release|main]"; exit 2 ;; esac
    update_repo "${2:-}" || { cat "$FAILED_NOTICE"; exit 1; } ;;
  notice) notice ;;
  mode) update_mode ;;
  *) sed -n '2,24p' "$0"; exit 2 ;;
esac
