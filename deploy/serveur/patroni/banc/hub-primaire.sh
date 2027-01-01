#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Banc jetable EP8.4 (lot #11658) : la topologie réelle d'EP8.3, hub primaire
# et nofailover, face à Patroni ; puis la topologie révisée proposée (hub
# candidat préféré) avec la veille #8027, la clôture d'un ancien primaire et
# les témoins de panne. Trois conteneurs et un réseau propres à l'invocation,
# supprimés à la sortie ; aucun hôte du mesh n'est touché.
#
#   ameesh heavy -- deploy/serveur/patroni/banc/hub-primaire.sh [reelle|revisee]
#
# Sans argument, les deux parties tournent, chacune sur un banc neuf.
set -euo pipefail

IMAGE=${BANC_IMAGE:-ameesh-banc-grappe:6902}
ICI=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
SERVEUR=$(cd -- "$ICI/../.." && pwd)
RACINE=$(mktemp -d "${TMPDIR:?TMPDIR requis}/hub-primaire.XXXXXXXX")
PROJET="ameesh-hub-${BASHPID}"
RESEAU="$PROJET-reseau"
NOMS=(banc-1 banc-2 banc-3)
HUB=banc-3
PGDATA=/var/lib/postgresql/17/main
PGBIN=/usr/lib/postgresql/17/bin
ETAT=""

nettoyer() {
  local n code=$?
  if (( code != 0 )); then
    for n in "${NOMS[@]}"; do
      printf '\n--- %s ---\n' "$n" >&2
      docker exec "$PROJET-$n" sh -c 'for f in /var/lib/postgresql/17/main/serveur.log /var/log/patroni-banc.log; do if [ -f "$f" ]; then tail -n 30 "$f"; fi; done' >&2 2>/dev/null || true
      # Journaux complets gardés hors du dossier supprimé, pour l'analyse.
      mkdir -p -- "$TMPDIR/hub-primaire-journaux/$n"
      docker cp "$PROJET-$n:/var/log/patroni-banc.log" "$TMPDIR/hub-primaire-journaux/$n/" 2>/dev/null || true
      docker cp "$PROJET-$n:$PGDATA/log" "$TMPDIR/hub-primaire-journaux/$n/" 2>/dev/null || true
      docker cp "$PROJET-$n:$PGDATA/serveur.log" "$TMPDIR/hub-primaire-journaux/$n/" 2>/dev/null || true
    done
    printf 'journaux complets : %s\n' "$TMPDIR/hub-primaire-journaux" >&2
  fi
  demonter
  rm -rf -- "$RACINE"
}
trap nettoyer EXIT

demonter() {
  local n
  for n in "${NOMS[@]}"; do docker rm -f "$PROJET-$n" >/dev/null 2>&1 || true; done
  docker network rm "$RESEAU" >/dev/null 2>&1 || true
}

echec() { printf 'ÉCHEC : %s\n' "$*" >&2; exit 1; }
constat() { printf '[%s] %s\n' "$PARTIE" "$*"; }
sql() { local n=$1; shift; docker exec -u postgres "$PROJET-$n" psql -X -qAt -v ON_ERROR_STOP=1 -c "$*"; }
ctl() { docker exec "$PROJET-$HUB" /banc-source/patroni/patronictl "$@"; }
adopter() {
  local n=$1; shift
  docker exec -e AMEESH_PATRONI_TOPOLOGIE=/etc/ameesh/topologie.json \
    -e AMEESH_REPLICATION_NOEUDS=/etc/ameesh/noeuds.conf \
    -e AMEESH_REPLICATION_PGCONF="$PGDATA" -e PG_VERSION=17 \
    "$PROJET-$n" /banc-source/patroni/adopter.sh "$@" "$n"
}
veille() {
  docker exec -e PG_VERSION=17 -e AMEESH_REPLICATION_NOM="$HUB" \
    -e AMEESH_REPLICATION_NOEUDS=/etc/ameesh/noeuds.conf \
    -e AMEESH_REPLICATION_PGCONF="$PGDATA" -e AMEESH_REPLICATION_ATTENTE_REVEIL=60 \
    "$PROJET-$HUB" /banc-source/replication/mode-veille.sh "$@"
}

# Vrai si le nœud accepte une écriture ordinaire dans le délai.
ecrit() {
  local n=$1 valeur=$2
  timeout "${3:-15}" docker exec -u postgres "$PROJET-$n" psql -X -qAt -v ON_ERROR_STOP=1 \
    -c "INSERT INTO temoin_ep83 VALUES ('$valeur')" >/dev/null 2>&1
}
en_recuperation() { sql "$1" 'SELECT pg_is_in_recovery()' 2>/dev/null; }

# Leader de la clé DCS, lu par l'API Patroni du nœud donné (vide : aucun).
leader_dcs() {
  docker exec "$PROJET-${1:-$HUB}" /banc-source/patroni/patronictl list -f json 2>/dev/null \
    | python3 -c 'import json,sys
for m in json.load(sys.stdin):
    if m.get("Role") == "Leader" and m.get("State") == "running":
        print(m["Member"])' || true
}
attendre() {
  local delai=$1 i; shift
  for ((i = 0; i < delai; i++)); do
    "$@" && return 0
    sleep 1
  done
  return 1
}
# Vrai si Patroni (clé /sync du DCS) tient le nœud pour synchrone : c'est ce
# que l'API de bascule contrôle, un peu après pg_stat_replication.
synchrone_dcs() {
  docker exec "$PROJET-$HUB" /banc-source/patroni/patronictl list -f json 2>/dev/null \
    | python3 -c 'import json,sys
sys.exit(0 if any(m.get("Member") == sys.argv[1] and m.get("Role") == "Sync Standby"
                  for m in json.load(sys.stdin)) else 1)' "$1"
}
leader_est() { [[ $(leader_dcs "${2:-$HUB}") == "$1" ]]; }
synchrone_est() {
  [[ $(sql "$HUB" "SELECT count(*) FROM pg_stat_replication WHERE application_name='$1' AND state='streaming' AND sync_state='sync'" 2>/dev/null) == 1 ]]
}
liste_synchrone() { sql "$HUB" 'SHOW synchronous_standby_names'; }
liste_vide() { [[ -z $(liste_synchrone) ]]; }
en_flux() {
  local n=$1
  [[ $(sql "$HUB" "SELECT count(*) FROM pg_stat_replication WHERE application_name='$n' AND state='streaming' AND replay_lsn >= pg_current_wal_flush_lsn()" 2>/dev/null) == 1 ]]
}
patroni_demarrer() { docker exec "$PROJET-$1" systemctl enable --now patroni.service; }
patroni_arreter() {
  # SIGTERM : Patroni arrête PostgreSQL proprement et rend la clé leader,
  # comme « systemctl stop patroni » ou l'arrêt de l'hôte.
  docker exec "$PROJET-$1" pkill -TERM -f '/opt/patroni/venv/bin/patroni ' || true
  attendre 60 bash -c "! docker exec '$PROJET-$1' pgrep -f '/opt/patroni/venv/bin/patroni ' >/dev/null" \
    || echec "Patroni ne s'arrête pas sur $1"
}
etcd_demarrer() { docker exec "$PROJET-$1" systemctl enable --now etcd.service; }
# Arrêt d'une VM d'agent : la base s'arrête proprement (en pause, Patroni la
# laisse tourner à son propre arrêt), puis l'hôte s'éteint.
eteindre() {
  docker exec -u postgres "$PROJET-$1" "$PGBIN/pg_ctl" -D "$PGDATA" -m fast -w stop >/dev/null 2>&1 || true
  docker stop -t 10 "$PROJET-$1" >/dev/null
}

# --- banc EP8.3 : hub primaire, deux flux, Patroni arrêté ----------------------

monter_ep83() {
  ETAT="$RACINE/$PARTIE"
  mkdir -p -- "$ETAT"
  # Adresses fixes : etcd et Patroni les portent dans leur configuration, et
  # un conteneur arrêté puis relancé ne doit pas changer d'adresse.
  local n hub="$PROJET-$HUB" slot flux=0 essai reseau=""
  for ((essai = 0; essai < 20; essai++)); do
    reseau="172.31.$(( (BASHPID + essai * 7) % 200 + 20 ))"
    docker network create --label ameesh.banc=hub-primaire --subnet "$reseau.0/24" "$RESEAU" >/dev/null 2>&1 && break
    reseau=""
  done
  [[ -n $reseau ]] || echec "aucun sous-réseau libre pour le banc"
  declare -gA ADRESSE=([banc-1]="$reseau.11" [banc-2]="$reseau.12" [banc-3]="$reseau.10")
  for n in "${NOMS[@]}"; do
    docker run -d --init --name "$PROJET-$n" --hostname "$n" --network "$RESEAU" --ip "${ADRESSE[$n]}" \
      --network-alias "$n" --label ameesh.banc=hub-primaire \
      -v "$SERVEUR:/banc-source:ro" --entrypoint sleep "$IMAGE" infinity >/dev/null
    docker exec "$PROJET-$n" install -d -o postgres -g postgres -m 0700 "$PGDATA"
    docker exec "$PROJET-$n" usermod -a -G ssl-cert postgres
  done
  docker exec -u postgres "$hub" "$PGBIN/initdb" -D "$PGDATA" --auth=trust --no-sync >/dev/null
  docker exec "$hub" install -d -o postgres -g postgres -m 0755 "$PGDATA/conf.d"
  docker exec "$hub" bash -c 'cat >> "$1/postgresql.conf" <<'"'"'CFG'"'"'
listen_addresses = '\''*'\''
wal_level = replica
wal_log_hints = on
max_wal_senders = 10
max_replication_slots = 10
ssl = on
ssl_cert_file = '\''/etc/ssl/certs/ssl-cert-snakeoil.pem'\''
ssl_key_file = '\''/etc/ssl/private/ssl-cert-snakeoil.key'\''
include_dir = '\''conf.d'\''
CFG
cat >> "$1/pg_hba.conf" <<'"'"'HBA'"'"'
host all all 0.0.0.0/0 trust
host replication all 0.0.0.0/0 trust
HBA' _ "$PGDATA"
  docker exec -u postgres "$hub" "$PGBIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/serveur.log" -w start >/dev/null
  sql "$HUB" 'CREATE ROLE replicator WITH REPLICATION LOGIN' >/dev/null
  sql "$HUB" 'CREATE ROLE rewind WITH LOGIN' >/dev/null
  sql "$HUB" "CREATE TABLE temoin_ep83 (valeur text PRIMARY KEY); INSERT INTO temoin_ep83 VALUES ('avant-adoption')" >/dev/null
  for n in banc-1 banc-2; do
    slot=${n//-/_}
    sql "$HUB" "SELECT pg_create_physical_replication_slot('$slot')" >/dev/null
    docker exec -u postgres "$PROJET-$n" "$PGBIN/pg_basebackup" \
      -h "$HUB" -U replicator -D "$PGDATA" -R -S "$slot" -X stream --no-sync --checkpoint=fast >/dev/null
    docker exec "$PROJET-$n" bash -c 'printf "\nprimary_conninfo = '\''host=%s user=replicator application_name=%s'\''\n" "$3" "$2" >> "$1/postgresql.auto.conf"' _ "$PGDATA" "$n" "$HUB"
    docker exec -u postgres "$PROJET-$n" "$PGBIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/serveur.log" -w start >/dev/null
  done
  for _ in {1..30}; do
    flux=$(sql "$HUB" "SELECT count(*) FROM pg_stat_replication WHERE state='streaming' AND application_name IN ('banc-1','banc-2')")
    [[ $flux == 2 ]] && break
    sleep 1
  done
  [[ $flux == 2 ]] || echec "deux flux EP8.3 attendus, trouvé $flux"
  [[ $(en_recuperation "$HUB") == f ]] || echec "le hub n'est pas primaire EP8.3"
  constat "EP8.3 : $HUB (hub) primaire, banc-1 et banc-2 en flux, Patroni arrêté"
}

# Topologie rendue : « reelle » reprend topologie-banc.json (le hub banc-3 est
# nofailover, nosync, priorité 0, comme manaty-mesh-1 dans topologie.json) ;
# « revisee » est la proposition de #11658 : le hub est candidat, primaire
# préféré et candidat synchrone (une bascule planifiée en mode synchrone ne
# vise qu'un synchrone), les deux agents restent candidats synchrones.
configurer() {
  local mode=$1 n conteneur
  for n in "${NOMS[@]}"; do printf '%s\n' "${ADRESSE[$n]}" >> "$ETAT/adresses"; done
  python3 - "$ICI/topologie-banc.json" "$ETAT/adresses" "$ETAT/topologie.json" "$mode" "$HUB" <<'PY'
import ipaddress, json, sys
source, adresses, sortie, mode, hub = sys.argv[1:]
with open(source, encoding='utf-8') as f:
    topologie = json.load(f)
with open(adresses, encoding='utf-8') as f:
    adresses = f.read().splitlines()
topologie['reseau'] = str(ipaddress.ip_network(adresses[0] + '/16', strict=False))
topologie['chemins']['pg_conf'] = topologie['chemins']['pg_data']
for noeud, adresse in zip(topologie['noeuds'], adresses, strict=True):
    noeud['adresse'] = adresse
if mode == 'revisee':
    topologie['primaire_prefere'] = hub
    priorites = {'banc-1': 90, 'banc-2': 80, hub: 100}
    for noeud in topologie['noeuds']:
        noeud['priorite'] = priorites[noeud['nom']]
        noeud['nofailover'] = False
        noeud['nosync'] = False
        noeud['role'] = 'primaire préféré (hub)' if noeud['nom'] == hub else 'candidat synchrone'
with open(sortie, 'w', encoding='utf-8') as f:
    json.dump(topologie, f)
PY
  "$ICI/../generer-tls.sh" --sortie "$ETAT/tls" --topologie "$ETAT/topologie.json" >/dev/null
  "$ICI/../generer-configuration.py" --topologie "$ETAT/topologie.json" \
    --secrets "$ETAT/tls/secrets.env" --sortie "$ETAT/config" --tous --verifier >/dev/null
  python3 - "$ETAT/topologie.json" "$HUB" > "$ETAT/noeuds.conf" <<'PY'
import json, sys
with open(sys.argv[1], encoding='utf-8') as f:
    topologie = json.load(f)
for n in topologie['noeuds']:
    print(n['nom'], n['adresse'], 'primaire' if n['nom'] == sys.argv[2] else 'standby',
          'non' if n['nosync'] else 'oui', 'oui' if n['nofailover'] else 'non', n['priorite'])
PY
  for n in "${NOMS[@]}"; do
    conteneur="$PROJET-$n"
    docker exec "$conteneur" install -d -m 0755 /etc/patroni/tls /etc/etcd/tls /etc/ameesh/tls /var/lib/ameesh-db
    docker cp "$ETAT/config/$n/patroni.yml" "$conteneur:/etc/patroni/patroni.yml"
    docker cp "$ETAT/config/$n/patroni.env" "$conteneur:/etc/ameesh/patroni.env"
    docker cp "$ETAT/config/$n/etcd.yml" "$conteneur:/etc/etcd/etcd.yml"
    docker cp "$ETAT/tls/$n/." "$conteneur:/etc/patroni/tls/"
    docker cp "$ETAT/tls/$n/." "$conteneur:/etc/etcd/tls/"
    docker cp "$ETAT/tls/ca.crt" "$conteneur:/etc/ameesh/tls/ca.crt"
    docker cp "$ETAT/topologie.json" "$conteneur:/etc/ameesh/topologie.json"
    docker cp "$ETAT/noeuds.conf" "$conteneur:/etc/ameesh/noeuds.conf"
    docker cp "$ICI/systemctl-banc.sh" "$conteneur:/usr/local/bin/systemctl"
    docker exec "$conteneur" bash -c 'chown -R postgres:postgres /etc/patroni /etc/etcd /var/lib/ameesh-db; chown root:root /etc/ameesh/patroni.env; chmod 600 /etc/ameesh/patroni.env; chmod 755 /usr/local/bin/systemctl; echo auto > /var/lib/postgresql/17/main/start.conf; chown postgres:postgres /var/lib/postgresql/17/main/start.conf'
    # Sur le banc, pg_conf est le data_dir : un start.conf à root y ferait
    # échouer pg_rewind à mi-chemin (data_dir inutilisable, constat #11658).
  done
  for n in "${NOMS[@]}"; do etcd_demarrer "$n"; done
  for n in "${NOMS[@]}"; do
    adopter "$n" --geste-reel etcd >/dev/null
    # Le pg_hba permissif du banc n'est jamais celui d'un hôte réel. La
    # topologie réelle échoue ici : son refus est constaté par l'appelant.
    [[ $mode == reelle ]] || adopter "$n" --accepter-hba verifier >/dev/null
  done
  constat "topologie $mode rendue, etcd en quorum"
}

# --- partie 1 : topologie réelle ----------------------------------------------

partie_reelle() {
  PARTIE=reelle
  monter_ep83
  configurer reelle

  # 1. La garde d'adopter.sh refuse le hub nofailover.
  local sortie
  if sortie=$(adopter "$HUB" --geste-reel --accepter-hba primaire 2>&1); then
    echec "adopter.sh primaire a accepté le hub nofailover"
  fi
  grep -q 'nofailover' <<< "$sortie" || { printf '%s\n' "$sortie" >&2; echec "refus sans motif nofailover"; }
  constat "garde : adopter.sh primaire refuse le hub nofailover"

  # 2. Ce que la garde évite : Patroni démarré sur le data_dir du hub base
  #    arrêtée (le geste de passer_sous_patroni). Patroni redémarre la base en
  #    réplique et, nofailover, ne la promeut jamais : aucun leader.
  docker exec "$PROJET-$HUB" systemctl disable --now postgresql@17-main
  patroni_demarrer "$HUB"
  sleep 45
  [[ -z $(leader_dcs) ]] || echec "un leader est apparu avec le hub nofailover arrêté puis repris"
  [[ $(en_recuperation "$HUB") == t ]] || echec "le hub n'est pas en récupération sous Patroni"
  ! ecrit "$HUB" 'nofailover-arret' 5 || echec "écriture acceptée sans leader"
  docker exec "$PROJET-$HUB" grep -Eq 'not allowed to (promote|become primary)' /var/log/patroni-banc.log \
    || echec "motif Patroni « not allowed to promote » absent du journal"
  constat "base arrêtée puis reprise par Patroni : hub en réplique, aucun leader après 45 s, écriture refusée (« not allowed to promote »)"

  # 3. Variante : Patroni attaché à la base du hub encore primaire. Il prend la
  #    clé (un primaire en marche passe la garde nofailover de Patroni), mais
  #    la perd pour de bon au premier arrêt de Patroni ou de l'hôte.
  patroni_arreter "$HUB"
  docker exec "$PROJET-$HUB" rm -f "$PGDATA/standby.signal"
  docker exec -u postgres "$PROJET-$HUB" "$PGBIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/serveur.log" -w start >/dev/null
  [[ $(en_recuperation "$HUB") == f ]] || echec "le hub n'est pas revenu primaire hors Patroni"
  patroni_demarrer "$HUB"
  attendre 60 leader_est "$HUB" || echec "Patroni attaché au primaire en marche n'a pas pris la clé"
  ecrit "$HUB" 'nofailover-attache' || echec "écriture refusée sur le hub leader attaché"
  constat "base en marche attachée : le hub nofailover prend la clé leader (chemin fragile, voir ci-dessous)"
  patroni_arreter "$HUB"
  patroni_demarrer "$HUB"
  sleep 45
  [[ -z $(leader_dcs) ]] || echec "le hub nofailover a repris la clé après un arrêt de Patroni"
  [[ $(en_recuperation "$HUB") == t ]] || echec "le hub n'est pas en réplique après l'arrêt de Patroni"
  constat "arrêt puis redémarrage de Patroni sur le hub : aucun leader après 45 s ; un redémarrage d'hôte ou de service suffit à perdre le primaire"
  constat "conclusion : l'adoption avec le hub nofailover n'est pas durable ; plan de rechange = topologie révisée"
  demonter
}

# --- partie 2 : topologie révisée, veille, clôture, pannes ---------------------

# Entrée en veille sous Patroni, hors veille et avec quorum. Un échec avant la
# pause laisse Patroni maître de la liste synchrone : les agents ne sont pas
# arrêtés.
entrer_veille() {
  leader_est "$HUB" || { constat "veille refusée : le leader n'est pas le hub"; return 1; }
  ctl edit-config --force --set synchronous_mode=false >/dev/null
  if ! attendre 30 liste_vide; then
    ctl edit-config --force --set synchronous_mode=true >/dev/null
    constat "veille refusée : liste synchrone non vidée par Patroni"
    return 1
  fi
  if ! veille entrer --sans-sauvegarde 'banc jetable #11658' >"$ETAT/entrer.log" 2>&1; then
    ctl edit-config --force --set synchronous_mode=true >/dev/null
    cat "$ETAT/entrer.log" >&2
    constat "veille refusée par mode-veille.sh entrer ; Patroni synchrone rétabli"
    return 1
  fi
  liste_vide || echec "liste synchrone non vide après mode-veille.sh entrer"
  ctl pause --wait >/dev/null
}

# Réveil : quorum d'abord, primaire hub ensuite, répliques par Patroni (seul
# gestionnaire qui les démarre, toujours en réplique sans clé : c'est la
# clôture d'un ancien primaire), puis liste EP8.3, puis synchrone Patroni.
sortir_veille() {
  local n
  for n in "$@"; do
    docker start "$PROJET-$n" >/dev/null
    etcd_demarrer "$n"
  done
  adopter "$HUB" --geste-reel etcd >/dev/null
  if ! leader_est "$HUB"; then
    # Hub perdu pendant la veille : ses écritures n'existent que chez lui.
    # Les répliques ne courent pas tant que le hub n'a pas repris la clé.
    constat "réveil : le hub n'est pas leader, reprise de Patroni avant les répliques"
    ctl resume --wait >/dev/null
    attendre 90 leader_est "$HUB" || echec "le hub ne reprend pas la clé au réveil"
  fi
  for n in "$@"; do patroni_demarrer "$n"; done
  if ctl show-config 2>/dev/null | grep -q '^pause: true'; then ctl resume --wait >/dev/null; fi
  for n in "$@"; do
    attendre 90 en_flux "$n" || echec "réveil : $n ni en flux ni rattrapée"
  done
  veille sortir >"$ETAT/sortir.log" 2>&1 || { cat "$ETAT/sortir.log" >&2; echec "mode-veille.sh sortir refusé"; }
  ctl edit-config --force --set synchronous_mode=true >/dev/null
  attendre 60 bash -c "$(declare -f sql synchrone_est); PROJET='$PROJET' HUB='$HUB'; for n in $*; do synchrone_est \$n && exit 0; done; exit 1" \
    || echec "réveil : aucun synchrone Patroni parmi $*"
  # La liste ANY 1 réécrite par sortir reviendrait si Patroni retirait la
  # sienne (B4 #6861) : neutralisée une fois Patroni synchrone.
  docker exec -e AMEESH_REPLICATION_NOEUDS=/etc/ameesh/noeuds.conf \
    -e AMEESH_REPLICATION_PGCONF="$PGDATA" -e PG_VERSION=17 "$PROJET-$HUB" bash -c \
    '. /banc-source/replication/lib.sh; . /banc-source/patroni/lib-patroni.sh; neutraliser_synchrone_fragment'
  ctl reload ameesh-banc "$HUB" --force >/dev/null
}

partie_revisee() {
  PARTIE=revisee
  monter_ep83
  configurer revisee
  local n t0 duree

  # 1. Adoption par les vraies phases, hub primaire préféré.
  adopter "$HUB" --geste-reel --accepter-hba primaire >/dev/null
  adopter banc-1 --geste-reel --accepter-hba standby >/dev/null
  adopter banc-2 --geste-reel --accepter-hba standby >/dev/null
  attendre 60 synchrone_est banc-1 || attendre 5 synchrone_est banc-2 || echec "aucun synchrone après adoption"
  attendre 60 bash -c "$(declare -f adopter); PROJET='$PROJET' PGDATA='$PGDATA'; adopter $HUB grappe >/dev/null 2>&1" \
    || { adopter "$HUB" grappe || true; echec "grappe non conforme après adoption"; }
  for n in "${NOMS[@]}"; do
    [[ $(sql "$n" "SELECT count(*) FROM temoin_ep83 WHERE valeur='avant-adoption'") == 1 ]] || echec "donnée EP8.3 absente sur $n"
  done
  constat "adoption : $HUB leader Patroni (candidat préféré), deux répliques en flux dont une synchrone, donnée EP8.3 présente partout"

  # Environnement EP8.3 de mode-veille.sh dans le conteneur du hub.
  docker exec "$PROJET-$HUB" bash -c 'cat > /etc/ameesh/replication.env <<'"'"'ENV'"'"'
REPLICATION_SUBNET=172.16.0.0/12
REPLICATOR_PASSWORD=motdepassejetable123456789
REWIND_PASSWORD=motdepassejetable123456789
ENV
chmod 600 /etc/ameesh/replication.env
cat > /usr/local/bin/pg_ctlcluster <<'"'"'SH'"'"'
#!/bin/sh
set -eu
[ "$*" = "17 main reload" ] || exit 1
exec runuser -u postgres -- /usr/lib/postgresql/17/bin/pg_ctl -D /var/lib/postgresql/17/main reload
SH
chmod 755 /usr/local/bin/pg_ctlcluster'
  docker exec -u postgres "$PROJET-$HUB" createdb ameesh
  sql "$HUB" 'SELECT 1' >/dev/null
  docker exec -u postgres "$PROJET-$HUB" psql -X -qAt -d ameesh -v ON_ERROR_STOP=1 \
    -c 'CREATE TABLE agent_registry (status text, lease_owner text, lease_expires_at timestamptz)' >/dev/null

  # 2. Veille : seul le hub reste allumé, au-delà du TTL du bail.
  entrer_veille || echec "entrée en veille refusée sur une grappe saine"
  for n in banc-1 banc-2; do eteindre "$n"; done
  sleep 40
  ecrit "$HUB" 'veille-1' || echec "commit ordinaire bloqué pendant la veille"
  [[ $(en_recuperation "$HUB") == f ]] || echec "le hub n'est plus primaire pendant la veille"
  constat "veille : agents arrêtés depuis 40 s (TTL 30 s, quorum etcd perdu), commit ordinaire confirmé sur le hub"

  # 3. Clôture d'un ancien primaire : banc-2 est promue hors Patroni pendant
  #    la veille et reçoit une écriture divergente (accident simulé).
  docker start "$PROJET-banc-2" >/dev/null
  docker exec -u postgres "$PROJET-banc-2" "$PGBIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/serveur.log" -w start >/dev/null
  sql banc-2 "SELECT pg_promote()" >/dev/null
  attendre 20 bash -c "[[ \$(docker exec -u postgres '$PROJET-banc-2' psql -X -qAt -c 'SELECT pg_is_in_recovery()') == f ]]" \
    || echec "banc-2 n'a pas pu être promue hors Patroni (accident simulé)"
  ecrit banc-2 'divergent' || echec "écriture divergente refusée sur banc-2 promue"
  eteindre banc-2
  constat "accident simulé : banc-2 promue hors Patroni pendant la veille, écriture divergente, puis arrêtée"

  # 4. Réveil avec banc-2 seule : banc-1 est perdue pendant la veille.
  sortir_veille banc-2
  [[ $(en_recuperation banc-2) == t ]] || echec "banc-2 (ancien primaire) n'est pas en réplique"
  [[ $(sql banc-2 "SELECT count(*) FROM temoin_ep83 WHERE valeur='divergent'") == 0 ]] || echec "écriture divergente conservée sur banc-2"
  [[ $(sql banc-2 "SELECT count(*) FROM temoin_ep83 WHERE valeur='veille-1'") == 1 ]] || echec "écriture de veille absente de banc-2"
  docker exec "$PROJET-banc-2" grep -q 'rewind' /var/log/patroni-banc.log || echec "pg_rewind absent du journal de banc-2"
  synchrone_est banc-2 || echec "banc-2 non synchrone après le réveil"
  ecrit "$HUB" 'apres-reveil' || echec "écriture refusée après le réveil"
  liste=$(liste_synchrone)
  constat "réveil sans banc-1 : ancien primaire banc-2 rembobiné par Patroni (pg_rewind), écriture divergente écartée, banc-2 synchrone ($liste)"
  # Hors veille, une réplique qui revient ne fait que rejoindre le flux.
  docker start "$PROJET-banc-1" >/dev/null
  etcd_demarrer banc-1
  patroni_demarrer banc-1
  attendre 90 en_flux banc-1 || echec "banc-1 ne rejoint pas après son retour"
  constat "retour tardif de banc-1 : en flux et rattrapée"

  # 5. Perte du hub hors veille : bascule sur un agent, retour du hub en
  #    réplique, veille refusée, bascule planifiée vers le hub.
  t0=$(date +%s)
  docker kill "$PROJET-$HUB" >/dev/null
  attendre 90 bash -c "$(declare -f leader_dcs); PROJET='$PROJET'; [[ \$(leader_dcs banc-1) == banc-[12] ]]" \
    || echec "aucun agent promu après la perte du hub"
  duree=$(( $(date +%s) - t0 ))
  nouveau=$(leader_dcs banc-1)
  constat "perte du hub éveillé : $nouveau promue en ${duree} s"
  docker start "$PROJET-$HUB" >/dev/null
  etcd_demarrer "$HUB"
  patroni_demarrer "$HUB"
  attendre 120 bash -c "[[ \$(docker exec -u postgres '$PROJET-$HUB' psql -X -qAt -c 'SELECT pg_is_in_recovery()' 2>/dev/null) == t ]]" \
    || echec "le hub revenu n'est pas en réplique"
  if veille entrer --sans-sauvegarde 'banc jetable #11658' >"$ETAT/entrer-hors-hub.log" 2>&1; then
    echec "veille acceptée alors que le primaire n'est pas le hub"
  fi
  ! entrer_veille >/dev/null || echec "entrer_veille accepté alors que le leader n'est pas le hub"
  constat "hub revenu en réplique ; veille refusée tant que le primaire n'est pas le hub"
  attendre 90 bash -c "$(declare -f sql); PROJET='$PROJET'; [[ \$(sql $HUB \"SELECT status FROM pg_stat_wal_receiver\" 2>/dev/null) == streaming ]]" \
    || echec "le hub revenu n'est pas en flux"
  # En mode synchrone, Patroni ne bascule que vers un synchrone : deux
  # synchrones le temps de la bascule, sans fenêtre asynchrone.
  ctl edit-config --force --set synchronous_node_count=2 >/dev/null
  attendre 60 synchrone_dcs "$HUB" \
    || echec "le hub n'est pas synchrone avant la bascule planifiée"
  ctl switchover --leader "$nouveau" --candidate "$HUB" --force >/dev/null
  attendre 90 leader_est "$HUB" || echec "bascule planifiée vers le hub refusée"
  ctl edit-config --force --set synchronous_node_count=1 >/dev/null
  attendre 90 en_flux "$nouveau" || echec "$nouveau ne suit pas le hub après la bascule"
  ecrit "$HUB" 'apres-bascule' || echec "écriture refusée sur le hub après bascule"
  constat "bascule planifiée vers le hub acceptée (impossible avec nofailover) ; $nouveau en flux"

  # 6. Perte du hub pendant la veille : indisponibilité jusqu'au réveil, puis
  #    reprise par le hub sans perte des écritures de veille.
  entrer_veille || echec "entrée en veille refusée après le retour du hub"
  for n in banc-1 banc-2; do eteindre "$n"; done
  sleep 35
  ecrit "$HUB" 'veille-2' || echec "commit ordinaire bloqué pendant la seconde veille"
  docker kill "$PROJET-$HUB" >/dev/null
  docker start "$PROJET-$HUB" >/dev/null
  etcd_demarrer "$HUB"
  patroni_demarrer "$HUB"
  sleep 30
  ! ecrit "$HUB" 'hub-seul-apres-panne' 5 || echec "le hub seul a accepté une écriture sans quorum après sa panne"
  constat "perte du hub en veille : base indisponible (pas de quorum etcd, Patroni ne démarre pas la base) jusqu'au réveil"
  sortir_veille banc-1 banc-2
  leader_est "$HUB" || echec "le hub n'est pas leader après le réveil"
  for n in "${NOMS[@]}"; do
    [[ $(sql "$n" "SELECT count(*) FROM temoin_ep83 WHERE valeur IN ('veille-1','apres-reveil','apres-bascule','veille-2')") == 4 ]] \
      || echec "témoins absents sur $n après le second réveil"
  done
  ecrit "$HUB" 'fin' || echec "écriture refusée en fin de banc"
  adopter "$HUB" grappe >/dev/null || echec "grappe non conforme en fin de banc"
  constat "réveil après panne du hub : hub leader, écritures de veille présentes sur les trois nœuds, grappe conforme"
  demonter
}

docker image inspect "$IMAGE" >/dev/null
case ${1:-tout} in
  reelle) partie_reelle ;;
  revisee) partie_revisee ;;
  tout) partie_reelle; partie_revisee ;;
  *) echec "partie inconnue : $1 (reelle|revisee)" ;;
esac
printf 'banc hub-primaire : vert\n'
