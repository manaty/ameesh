#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Substitut minimal de systemctl, réservé aux conteneurs jetables EP8.3.
set -euo pipefail
[[ -f /.dockerenv && -d /banc-source ]] || { echo 'conteneur du banc requis' >&2; exit 1; }
case "$*" in
  'is-active --quiet patroni.service') pgrep -f '^/opt/patroni/venv/bin/python.*/opt/patroni/venv/bin/patroni ' >/dev/null ;;
  'enable --now etcd.service')
    if ! pgrep -x etcd >/dev/null; then
      nohup /usr/local/bin/etcd --config-file /etc/etcd/etcd.yml >/var/log/etcd-banc.log 2>&1 </dev/null &
    fi ;;
  'disable --now postgresql@17-main')
    runuser -u postgres -- /usr/lib/postgresql/17/bin/pg_ctl -D /var/lib/postgresql/17/main -m fast -w stop ;;
  'enable --now patroni.service')
    set -a
    . /etc/ameesh/patroni.env
    set +a
    nohup gosu postgres /opt/patroni/venv/bin/patroni /etc/patroni/patroni.yml >/var/log/patroni-banc.log 2>&1 </dev/null & ;;
  *) printf 'commande systemctl non prise en charge : %s\n' "$*" >&2; exit 1 ;;
esac
