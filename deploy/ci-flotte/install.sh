#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Lot #3312: the runners of a CI VM of the fleet (ameesh-ci-N, Ubuntu 24.04,
# `actions.runner.*` units) are never stopped in the middle of a job by the
# host's own maintenance.
#
# Cause (24/10/2026, run 40068028315; same on 21/10, run 39554271532):
# apt-daily-upgrade.timer (06:00 + up to 60 min, a different time per VM)
# runs unattended-upgrade; needrestart, in automatic mode, then restarts every
# service that maps an upgraded library — the eight runners included, jobs
# cancelled ("The runner has received a shutdown signal").
#
# What this installs (and nothing else; the runner units are not modified):
#   /etc/needrestart/conf.d/ameesh-ci-runners.conf  needrestart defers the
#       runners (like docker, dbus) instead of restarting them
#   /usr/local/sbin/ameesh-ci-runner-drain          restarts an outdated
#       runner only while it runs no job; `--all --stop --wait S` drains the
#       host before a planned stop
#   /etc/systemd/system/ameesh-ci-runner-drain.{service,timer}
#                                                   the pass, every 5 min
#   /usr/local/sbin/ameesh-ci-runner-recover and its service/timer:
#       recover failed services every minute, under the drain lock (#7319);
#       inactive (deliberately stopped) and active runners are left alone
#
#   sudo deploy/ci-flotte/install.sh --dry-run --install
#   sudo deploy/ci-flotte/install.sh --install
#   sudo deploy/ci-flotte/install.sh --check
#   sudo deploy/ci-flotte/install.sh --remove
#
# Planned stop of a CI VM (reboot, resize, image): drain first, never cut:
#   sudo systemctl stop ameesh-ci-runner-recover.timer ameesh-ci-runner-recover.service
#   sudo ameesh-ci-runner-drain --all --stop --wait 3600 && sudo systemctl reboot
# Stop both recovery units before draining: no recovery may remain running
# when the drain snapshots active runners. If maintenance is cancelled or
# finishes without reboot, start ameesh-ci-runner-recover.timer again; an
# enabled timer resumes automatically after reboot. See recovery.md.
#
# Test seam (dry runs and --check only): CI_FLOTTE_TEST_ROOT prefixes every
# path written or read.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
R=${CI_FLOTTE_TEST_ROOT:-}
CONF=/etc/needrestart/conf.d/ameesh-ci-runners.conf
TOOL=/usr/local/sbin/ameesh-ci-runner-drain
UNITS=/etc/systemd/system
SERVICE=ameesh-ci-runner-drain.service
TIMER=ameesh-ci-runner-drain.timer
RECOVER_SERVICE=ameesh-ci-runner-recover.service
RECOVER_TIMER=ameesh-ci-runner-recover.timer
RECOVER_TOOL=/usr/local/sbin/ameesh-ci-runner-recover
TRANSITION_DIR=/usr/local/libexec/ameesh-ci-transition
TRANSITION_FILES=(ci-transition-command.py ci-transition-epoch.py ci-transition-exclusion.py ci-transition-journal.py ci-transition-prepare.py ci-transition-resume.py ci-transition-watchdog.py)
DRY=0
MODE=""

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --install|--check|--remove)
      [ -z "$MODE" ] || { echo "one mode only" >&2; exit 2; }
      MODE=${1#--} ;;
    -h|--help) usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 2 ;;
  esac
  shift
done
[ -n "$MODE" ] || { echo "a mode is required: --install, --check or --remove" >&2; exit 2; }

run() {
  if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi
}

place() {  # place SRC DEST MODE
  if [ -n "$R" ] || [ "$DRY" = 1 ]; then
    echo "+ install -D -m $3 $1 $R$2"
    [ "$DRY" = 1 ] || install -D -m "$3" "$1" "$R$2"
  else
    install -D -m "$3" "$1" "$2"
  fi
}

check() {
  local ko=0
  for pair in "needrestart-ameesh-ci.conf:$CONF" "ci-runner-drain.py:$TOOL" \
      "$SERVICE:$UNITS/$SERVICE" "$TIMER:$UNITS/$TIMER" \
      "ci-runner-recover.py:$RECOVER_TOOL" \
      "$RECOVER_SERVICE:$UNITS/$RECOVER_SERVICE" "$RECOVER_TIMER:$UNITS/$RECOVER_TIMER"; do
    local src=$HERE/${pair%%:*} dest=$R${pair#*:}
    if [ ! -f "$dest" ]; then echo "KO missing: $dest"; ko=1
    elif ! cmp -s "$src" "$dest"; then echo "KO differs from the checkout: $dest"; ko=1
    else echo "OK $dest"; fi
  done
  for file in "${TRANSITION_FILES[@]}"; do
    local dest=$R$TRANSITION_DIR/$file
    if [ ! -f "$dest" ]; then echo "KO missing: $dest"; ko=1
    elif ! cmp -s "$HERE/$file" "$dest"; then echo "KO differs from the checkout: $dest"; ko=1
    else echo "OK $dest"; fi
  done
  if [ -z "$R" ]; then
    if systemctl is-active --quiet "$TIMER"; then echo "OK $TIMER active"
    else echo "KO $TIMER not active"; ko=1; fi
    if systemctl is-active --quiet "$RECOVER_TIMER"; then echo "OK $RECOVER_TIMER active"
    else echo "KO $RECOVER_TIMER not active"; ko=1; fi
    # the proof that counts: needrestart, in its own words, defers the runners
    if command -v needrestart >/dev/null && \
        perl -e 'our %nrconf; do $ARGV[0]; my @d = grep { "actions.runner.x.service" =~ /$_/ && !$nrconf{override_rc}{$_} } keys %{$nrconf{override_rc}}; exit(@d ? 0 : 1)' \
        /etc/needrestart/needrestart.conf 2>/dev/null; then
      echo "OK needrestart defers actions.runner.*"
    else
      echo "KO needrestart does not defer actions.runner.*"; ko=1
    fi
  fi
  return $ko
}

case "$MODE" in
  install)
    run install -d -m 0700 "$R/var/lib/ameesh-ci-transition"
    place "$HERE/needrestart-ameesh-ci.conf" "$CONF" 0644
    place "$HERE/ci-runner-drain.py" "$TOOL" 0755
    place "$HERE/$SERVICE" "$UNITS/$SERVICE" 0644
    place "$HERE/$TIMER" "$UNITS/$TIMER" 0644
    place "$HERE/ci-runner-recover.py" "$RECOVER_TOOL" 0755
    place "$HERE/$RECOVER_SERVICE" "$UNITS/$RECOVER_SERVICE" 0644
    place "$HERE/$RECOVER_TIMER" "$UNITS/$RECOVER_TIMER" 0644
    for file in "${TRANSITION_FILES[@]}"; do
      place "$HERE/$file" "$TRANSITION_DIR/$file" 0755
    done
    if [ -z "$R" ]; then
      run systemctl daemon-reload
      run systemctl enable --now "$TIMER" "$RECOVER_TIMER"
    fi
    [ "$DRY" = 1 ] || check
    ;;
  check)
    check
    ;;
  remove)
    if [ -z "$R" ]; then
      run systemctl disable --now "$TIMER" "$RECOVER_TIMER"
    fi
    run rm -f "$R$CONF" "$R$TOOL" "$R$UNITS/$SERVICE" "$R$UNITS/$TIMER" \
      "$R$RECOVER_TOOL" "$R$UNITS/$RECOVER_SERVICE" "$R$UNITS/$RECOVER_TIMER"
    if [ -z "$R" ]; then run systemctl daemon-reload; fi
    ;;
esac
