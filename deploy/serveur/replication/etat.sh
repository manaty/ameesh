#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-only
#
# État de réplication du nœud local (lot #6868, EP8.3a ; mode veille #8027)
# — lecture seule.
#
#   etat.sh [nom-du-noeud]
#
# Sur un primaire : rôles des standbys (pg_stat_replication), synchrones
# attendus, slots et leur état (actif, wal_status, invalidation_reason),
# paramètres de réplication.
# Sur un standby : flux entrant (pg_stat_wal_receiver), source, slot, retards.
# Affiche aussi le mode veille (#8027) et, sur un primaire, si le primaire
# effectif est bien celui de l'inventaire (le hub).
# Les avertissements sont imprimés mais ne changent pas le code de sortie :
# 0 si le serveur répond, 1 s'il ne répond pas. Aucun secret n'est lu, aucune
# connexion distante n'est faite (le pgpass n'est pas nécessaire).
set -euo pipefail
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
  cat <<'EOF'
usage: etat.sh [nom-du-noeud]

Lit l'état local (aucune connexion distante, aucun secret) :
  - rôle effectif et paramètres de réplication ;
  - primaire : standbys connectés, sync_state, slots, WAL retenu ;
  - standby : flux entrant, source, slot, retards.
Sortie 0 si le serveur répond, 1 sinon. Les avertissements ne bloquent pas.
EOF
}

nom=""
case ${1:-} in
  -h | --help) usage; exit 0 ;;
  '') ;;
  -*) die "option inconnue : $1 (voir --help)" ;;
  *) nom=$1 ;;
esac
(( $# <= 1 )) || die "au plus un nom de nœud"

lire_noeuds
trouver_primaire
charger_noeud_local "$nom"

printf 'nœud              : %s (%s)\n' "$NOM_LOCAL" "$HOTE_LOCAL"
printf 'inventaire        : rôle %s, synchrone %s, nofailover %s, priorité %s\n' \
  "$ROLE_INVENTAIRE" "$SYNC_LOCAL" "$NOFAIL_LOCAL" "$PRIO_LOCAL"
printf 'synchrones voulus : %s\n' "$(liste_sync)"
veille=0
mode_veille_actif && veille=1
if (( veille )); then
  depuis=$(valeur_veille at || true)
  avant=$(valeur_veille sync_avant || true)
  printf 'mode veille       : actif (depuis %s ; liste avant : %s)\n' \
    "${depuis:-?}" "${avant:-?}"
else
  printf 'mode veille       : inactif\n'
fi

if ! pg_isready -q 2>/dev/null; then
  printf 'état              : INJOIGNABLE (pg_isready)\n'
  exit 1
fi

if ! recovery=$(psql_local -tAc 'SELECT pg_is_in_recovery()'); then
  printf 'état              : JOIGNABLE mais rôle illisible (psql)\n'
  exit 1
fi
if [[ $recovery == t ]]; then
  role=standby
else
  role=primaire
fi
printf 'état              : joignable, %s\n' "$role"

wal_level=$(psql_local -tAc 'SHOW wal_level')
wal_log_hints=$(psql_local -tAc 'SHOW wal_log_hints')
sync_names=$(psql_local -tAc 'SHOW synchronous_standby_names')
max_senders=$(psql_local -tAc 'SHOW max_wal_senders')
max_slots=$(psql_local -tAc 'SHOW max_replication_slots')
printf 'wal_level         : %s (attendu replica)\n' "$wal_level"
printf 'wal_log_hints     : %s (attendu on pour pg_rewind)\n' "$wal_log_hints"
printf 'synchrones actifs : %s\n' "${sync_names:-aucun}"
printf 'max_wal_senders   : %s\n' "$max_senders"
printf 'max_replication_slots : %s\n' "$max_slots"

avertissements=0
avertir() {
  printf 'AVERTISSEMENT     : %s\n' "$*"
  avertissements=$((avertissements + 1))
}

[[ $wal_log_hints == on ]] || avertir "wal_log_hints=$wal_log_hints : pg_rewind de ce nœud impossible (activer, redémarrer)"
[[ $wal_level == replica ]] || avertir "wal_level=$wal_level : la réplication en flux est impossible"

if (( veille )) && [[ $role != primaire ]]; then
  avertir "marqueur de veille présent sur un standby ($NOM_LOCAL) : le mode veille ne s'écrit que sur le primaire (hub) ; à retirer"
fi
if [[ $role == primaire && $NOM_LOCAL != "$PRIMAIRE_NOM" ]]; then
  avertir "primaire effectif $NOM_LOCAL, primaire d'inventaire $PRIMAIRE_NOM (hub) : bascule de secours ; mode-veille.sh entrer refuse tant que le primaire n'est pas revenu sur le hub"
fi

# Un nœud nofailover ne doit jamais apparaître dans synchronous_standby_names.
for ((i = 0; i < ${#NOEUDS_NOMS[@]}; i++)); do
  [[ ${NOEUDS_NOFAIL[$i]} == oui ]] || continue
  if [[ $sync_names == *"${NOEUDS_NOMS[$i]}"* ]]; then
    avertir "${NOEUDS_NOMS[$i]} est nofailover mais apparaît dans synchronous_standby_names"
  fi
done

if [[ $role == primaire ]]; then
  echo
  echo 'standbys connectés (application_name|state|sync_state|sent_lsn|replay_lsn) :'
  lignes=$(psql_local -tAc 'SELECT application_name, state, sync_state, sent_lsn, replay_lsn FROM pg_stat_replication ORDER BY application_name')
  sync_en_flux=0
  quorum=0
  if [[ -z $lignes ]]; then
    echo '  (aucun)'
    (( veille )) || avertir "aucun standby connecté : RPO non garanti"
  else
    while IFS='|' read -r app etat sync_state sent replay; do
      [[ -n $app ]] || continue
      printf '  %-20s %-10s %-8s sent=%s replay=%s\n' "$app" "$etat" "$sync_state" "${sent:-?}" "${replay:-?}"
      # ANY 1 rend sync_state=quorum en PostgreSQL 17 ; « sync » reste accepté.
      [[ $etat == streaming && $sync_names == *"\"$app\""* ]] && sync_en_flux=1
      [[ $sync_state == sync || $sync_state == quorum ]] && quorum=1
    done <<< "$lignes"
  fi
  # B1 de revue #6868 : une liste posée sans candidat en flux fait attendre
  # chaque COMMIT indéfiniment (PostgreSQL seul, sans Patroni). En veille
  # (#8027), une liste vide est l'état voulu, pas une dégradation.
  if (( veille )); then
    if [[ -n $sync_names ]]; then
      avertir "mode veille actif mais synchronous_standby_names=$sync_names : la liste devrait être vide (un autre gestionnaire l'a reposée ? Patroni, configurer-noeud.sh) ; rejouer mode-veille.sh entrer"
    elif [[ -n $lignes ]]; then
      echo '  (mode veille : liste synchrone vide attendue, répliques laissées en asynchrone)'
    fi
  elif [[ -z $sync_names ]]; then
    avertir "synchronous_standby_names vide : synchrone inactif (amorçage ou dégradation), RPO non garanti ; rejouer configurer-noeud.sh après le flux pour activer"
  elif (( sync_en_flux == 0 )); then
    avertir "synchronous_standby_names=$sync_names mais aucun candidat en flux : les COMMIT peuvent attendre indéfiniment ; dégager par configurer-noeud.sh --sans-synchrone, puis rétablir"
  elif (( quorum == 0 )); then
    avertir "aucun standby sync/quorum malgré synchronous_standby_names=$sync_names : RPO dégradé (candidat en rattrapage ?)"
  fi

  echo
  echo 'slots physiques (slot_name|active|wal_status|invalidation_reason) :'
  slots=$(psql_local -tAc "SELECT slot_name, active, wal_status, coalesce(invalidation_reason, '') FROM pg_replication_slots ORDER BY slot_name")
  if [[ -z $slots ]]; then
    echo '  (aucun)'
  else
    while IFS='|' read -r slot actif statut raison; do
      [[ -n $slot ]] || continue
      printf '  %-24s actif=%-5s wal_status=%-10s invalidation_reason=%s\n' "$slot" "${actif:-?}" "${statut:-?}" "${raison:--}"
      if [[ -n $raison ]]; then
        avertir "slot $slot invalidé (invalidation_reason=$raison, wal_status=${statut:-?}, actif=${actif:-?}) : il ne retient plus de WAL ; le recréer réservé (configurer-noeud.sh, standby arrêté) puis re-seed"
      elif [[ $statut == lost ]]; then
        avertir "slot $slot perdu (WAL non retenu) : re-seed du standby concerné"
      elif [[ $statut == unreserved || $statut == extended ]]; then
        avertir "slot $slot en état $statut : WAL non réservé, surveiller le disque"
      fi
      if [[ $actif != t && -z $raison ]]; then
        avertir "slot $slot inactif : il retient du WAL jusqu'à max_slot_wal_keep_size"
      fi
    done <<< "$slots"
  fi
else
  echo
  # pg_stat_wal_receiver n'a ni write_lag ni flush_lag ni replay_lag (elles
  # sont dans pg_stat_replication, côté primaire) : LSN et horodatage réels
  # de PostgreSQL 17 (B2 de revue #6868).
  echo 'flux entrant (status|sender_host|slot_name|written_lsn|flushed_lsn|latest_end_lsn|last_msg_receipt_time) :'
  lignes=$(psql_local -tAc "SELECT status, coalesce(sender_host, ''), coalesce(slot_name, ''), coalesce(written_lsn::text, ''), coalesce(flushed_lsn::text, ''), coalesce(latest_end_lsn::text, ''), coalesce(to_char(last_msg_receipt_time, 'YYYY-MM-DD HH24:MI:SS'), '') FROM pg_stat_wal_receiver")
  if [[ -z $lignes ]]; then
    echo '  (aucun)'
    avertir "aucun flux entrant : pg_stat_wal_receiver est vide"
  else
    while IFS='|' read -r statut source slot written flushed latest recu; do
      [[ -n $statut ]] || continue
      printf '  statut=%s source=%s slot=%s written_lsn=%s flushed_lsn=%s latest_end_lsn=%s recu=%s\n' \
        "$statut" "${source:-?}" "${slot:-?}" "${written:-?}" "${flushed:-?}" "${latest:-?}" "${recu:-?}"
      [[ $statut == streaming ]] || avertir "flux $statut (attendu streaming)"
    done <<< "$lignes"
  fi
fi

echo
if (( avertissements == 0 )); then
  echo 'bilan             : conforme aux attentes de ce lot'
else
  printf 'bilan             : %d avertissement(s), voir ci-dessus (non bloquant ici)\n' "$avertissements"
fi
