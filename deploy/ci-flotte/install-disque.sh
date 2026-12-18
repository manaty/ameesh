#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# #5630 — bureau : poser d'abord /etc/ameesh-ci-disque.env depuis l'exemple.
# sudo bash deploy/ci-flotte/install-disque.sh --install|--check|--remove
# CI_FLOTTE_TEST_ROOT : installation isolée, sans systemctl ni root.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
R=${CI_FLOTTE_TEST_ROOT:-}
TOOL=/usr/local/lib/ameesh-ci/ci-disque.py
UNITS=/etc/systemd/system
TIMER=ameesh-ci-disque.timer
SERVICE=ameesh-ci-disque.service
MEASURE_SERVICE=ameesh-ci-mesure.service
MEASURE_TIMER=ameesh-ci-mesure.timer
# #10578 : un timer OnCalendar porte sa prochaine échéance dans
# NextElapseUSecRealtime (NextElapseUSecMonotonic vaut 0 ou est absent) ;
# une ancre relative seule la porte dans NextElapseUSecMonotonic. Les deux
# horloges sont lues : une échéance réelle dans l'une suffit.
has_next_elapse() {
  local timer=$1 next
  for next in \
    "$(systemctl show --property=NextElapseUSecRealtime --value "$timer" 2>/dev/null || true)" \
    "$(systemctl show --property=NextElapseUSecMonotonic --value "$timer" 2>/dev/null || true)"; do
    case "$next" in ''|0|infinity|n/a) continue ;; esac
    return 0
  done
  return 1
}
# #10596 : juste après enable --now, un minuteur déjà déclenché est
# ActiveState=active SubState=running ; systemd ne calcule sa prochaine
# échéance qu'à la fin du premier service déclenché. On borne l'attente
# (service de mesure : 30 s) au lieu de conclure à tort « has no next elapse ».
timer_running() {
  local timer=$1
  [ "$(systemctl show --property=ActiveState --value "$timer" 2>/dev/null || true)" = active ] || return 1
  [ "$(systemctl show --property=SubState --value "$timer" 2>/dev/null || true)" = running ]
}
wait_next_elapse() {
  local timer=$1 timeout=${2:-45} waited=0
  until has_next_elapse "$timer"; do
    timer_running "$timer" || return 1
    [ "$waited" -lt "$timeout" ] || return 1
    sleep 1
    waited=$((waited + 1))
  done
}
check() {
  local controle=${1:-full} ko=0 pair src dest snap
  # #10596 : --install vient d'activer les minuteurs ; --check peut tomber
  # pendant ce premier déclenchement. Attendre sa fin avant la structure.
  if [ -z "$R" ]; then
    wait_next_elapse "$MEASURE_TIMER" || true
  fi
  for pair in "../../scripts/ci-disque.py:$TOOL" "$SERVICE:$UNITS/$SERVICE" "$TIMER:$UNITS/$TIMER" "$MEASURE_SERVICE:$UNITS/$MEASURE_SERVICE" "$MEASURE_TIMER:$UNITS/$MEASURE_TIMER"; do
    src=$HERE/${pair%%:*}; dest=$R${pair#*:}
    if ! cmp -s "$src" "$dest"; then echo "KO missing or differs: $dest"; ko=1
    else echo "OK $dest"; fi
  done
  [ -d "$R/var/lib/ameesh-ci-disk" ] || { echo 'KO native disk spool absent'; ko=1; }
  [ -d "$R/var/lib/ameesh-ci-menage" ] || { echo 'KO cleanup pass record directory absent'; ko=1; }
  snap=$R/var/lib/ameesh-ci-disk/snapshot.json
  if [ "$controle" = full ] && { [ -z "$R" ] || [ -e "$snap" ]; }; then
    if [ ! -f "$snap" ]; then echo 'KO missing physical snapshot'; ko=1
    elif ! /usr/bin/python3 -I "$R$TOOL" fraicheur --snapshot "$snap"; then
      echo 'KO stale or unreadable physical snapshot'; ko=1
    fi
  fi
  if [ -z "$R" ]; then
    [ "$(stat -c %u:%a /var/lib/ameesh-ci-disk)" = 0:755 ] || { echo 'KO protected measurement directory'; ko=1; }
    # #10789 : relevé des passes de ménage, écrit par runner, lu par la mesure.
    [ "$(stat -c %U:%a /var/lib/ameesh-ci-menage)" = runner:755 ] || { echo 'KO cleanup pass record directory'; ko=1; }
    [ "$(stat -c %u:%a /usr/local/lib/ameesh-ci)" = 0:755 ] || { echo 'KO protected executable directory'; ko=1; }
    [ "$(stat -c %u:%a /usr/local/lib/ameesh-ci/ci-disque.py)" = 0:755 ] || { echo 'KO protected probe executable'; ko=1; }
    systemctl is-active --quiet "$MEASURE_TIMER" || { echo "KO $MEASURE_TIMER inactive"; ko=1; }
    has_next_elapse "$MEASURE_TIMER" || { echo "KO $MEASURE_TIMER has no next elapse"; ko=1; }
    [ -f /etc/ameesh-ci-disque.env ] || { echo 'KO /etc/ameesh-ci-disque.env absent'; ko=1; }
    systemctl is-active --quiet "$TIMER" || { echo "KO $TIMER inactive"; ko=1; }
  fi
  return "$ko"
}
main() {
  local mode
  case "${1:-}" in
    --install|--check|--remove) mode=${1#--} ;;
    *) echo 'usage: install-disque.sh --install|--check|--remove' >&2; exit 2 ;;
  esac
  [ $# = 1 ] || exit 2
  case "$mode" in
    install)
      if [ -z "$R" ] && [ ! -f /etc/ameesh-ci-disque.env ]; then
        echo 'poser /etc/ameesh-ci-disque.env depuis le fichier exemple avant installation' >&2
        exit 1
      fi
      [ ! -L "$R/var/lib/ameesh-ci-disk" ] || { echo 'refusing linked native directory' >&2; exit 1; }
      [ ! -L "$R/var/lib/ameesh-ci-menage" ] || { echo 'refusing linked cleanup record directory' >&2; exit 1; }
      if [ -z "$R" ]; then
        install -d -o root -g root -m 0755 /var/lib/ameesh-ci-disk
        install -d -o runner -g runner -m 0755 /var/lib/ameesh-ci-menage
        [ ! -L /usr/local/lib/ameesh-ci ] || exit 1
        install -d -o root -g root -m 0755 /usr/local/lib/ameesh-ci
      else
        install -d -m 0755 "$R/var/lib/ameesh-ci-disk"
        install -d -m 0755 "$R/var/lib/ameesh-ci-menage"
      fi
      install -D -m 0755 "$HERE/../../scripts/ci-disque.py" "$R$TOOL"
      for unit in "$SERVICE" "$TIMER" "$MEASURE_SERVICE" "$MEASURE_TIMER"; do
        install -D -m 0644 "$HERE/$unit" "$R$UNITS/$unit"
      done
      if [ -z "$R" ]; then
        systemctl daemon-reload
        systemctl enable --now "$TIMER" "$MEASURE_TIMER"
      fi
      check structure
      ;;
    check) check full ;;
    remove)
      if [ -z "$R" ]; then systemctl disable --now "$TIMER" "$MEASURE_TIMER"; systemctl stop "$SERVICE" "$MEASURE_SERVICE"; fi
      rm -f "$R$TOOL" "$R$UNITS/$SERVICE" "$R$UNITS/$TIMER" "$R$UNITS/$MEASURE_SERVICE" "$R$UNITS/$MEASURE_TIMER"
      if [ -z "$R" ]; then systemctl daemon-reload; fi
      ;;
  esac
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
