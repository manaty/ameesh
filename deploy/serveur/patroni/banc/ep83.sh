#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Banc jetable EP8.3 : PostgreSQL autonome, hub primaire et deux flux.
# Les conteneurs et le réseau sont propres à cette invocation ; aucun service
# de l'hôte ni aucune donnée existante ne sont utilisés.
set -euo pipefail

IMAGE=${BANC_IMAGE:-ameesh-banc-grappe:6902}
ICI=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
SERVEUR=$(cd -- "$ICI/../.." && pwd)
ETAT=$(mktemp -d "${TMPDIR:?TMPDIR requis}/ep83.XXXXXXXX")
PROJET="ameesh-ep83-${BASHPID}"
RESEAU="$PROJET-reseau"
NOMS=(banc-1 banc-2 banc-3)
PGDATA=/var/lib/postgresql/17/main
PGBIN=/usr/lib/postgresql/17/bin

nettoyer() {
  local n code=$?
  if (( code != 0 )); then
    for n in "${NOMS[@]}"; do
      docker exec "$PROJET-$n" sh -c 'for f in /var/lib/postgresql/17/main/serveur.log /var/log/etcd-banc.log /var/log/patroni-banc.log; do if [ -f "$f" ]; then tail -n 25 "$f"; fi; done' >&2 2>/dev/null || true
    done
  fi
  for n in "${NOMS[@]}"; do docker rm -f "$PROJET-$n" >/dev/null 2>&1 || true; done
  docker network rm "$RESEAU" >/dev/null 2>&1 || true
  rm -rf -- "$ETAT"
}
trap nettoyer EXIT

docker image inspect "$IMAGE" >/dev/null
docker network create --label ameesh.banc=ep83 "$RESEAU" >/dev/null
for n in "${NOMS[@]}"; do
  docker run -d --name "$PROJET-$n" --hostname "$n" --network "$RESEAU" \
    --network-alias "$n" --label ameesh.banc=ep83 \
    -v "$SERVEUR:/banc-source:ro" --entrypoint sleep "$IMAGE" infinity >/dev/null
  docker exec "$PROJET-$n" install -d -o postgres -g postgres -m 0700 "$PGDATA"
  docker exec "$PROJET-$n" usermod -a -G ssl-cert postgres
done

hub="$PROJET-banc-3"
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
docker exec -u postgres "$hub" psql -X -v ON_ERROR_STOP=1 -c 'CREATE ROLE replicator WITH REPLICATION LOGIN' >/dev/null
docker exec -u postgres "$hub" psql -X -v ON_ERROR_STOP=1 -c 'CREATE ROLE rewind WITH LOGIN' >/dev/null
docker exec -u postgres "$hub" psql -X -v ON_ERROR_STOP=1 \
  -c "CREATE TABLE temoin_ep83 (valeur text PRIMARY KEY); INSERT INTO temoin_ep83 VALUES ('avant-adoption')" >/dev/null
for n in banc-1 banc-2; do
  slot=${n//-/_}
  docker exec -u postgres "$hub" psql -X -v ON_ERROR_STOP=1 \
    -c "SELECT pg_create_physical_replication_slot('$slot')" >/dev/null
  docker exec -u postgres "$PROJET-$n" "$PGBIN/pg_basebackup" \
    -h banc-3 -U replicator -D "$PGDATA" -R -S "$slot" -X stream --no-sync --checkpoint=fast >/dev/null
  docker exec "$PROJET-$n" bash -c 'printf "\nprimary_conninfo = '\''host=banc-3 user=replicator application_name=%s'\''\n" "$2" >> "$1/postgresql.auto.conf"' _ "$PGDATA" "$n"
  docker exec -u postgres "$PROJET-$n" "$PGBIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/serveur.log" -w start >/dev/null
done

# Les requêtes échouent si le hub n'est pas primaire, si les deux répliques
# ne sont pas en flux, ou si un serveur a démarré sous Patroni.
for n in "${NOMS[@]}"; do
  if docker exec "$PROJET-$n" pgrep -f '/opt/patroni/venv/bin/patroni' >/dev/null; then
    printf 'Patroni actif sur %s\n' "$n" >&2; exit 1
  fi
done
for _ in {1..30}; do
  flux=$(docker exec -u postgres "$hub" psql -X -qAt -c "SELECT count(*) FROM pg_stat_replication WHERE state='streaming' AND application_name IN ('banc-1','banc-2')")
  [[ $flux == 2 ]] && break
  sleep 1
done
[[ $flux == 2 ]] || { printf 'Deux flux attendus, trouvé %s\n' "$flux" >&2; exit 1; }
for n in "${NOMS[@]}"; do
  role=$(docker exec -u postgres "$PROJET-$n" psql -X -qAt -c 'SELECT pg_is_in_recovery()')
  if [[ $n == banc-3 ]]; then [[ $role == f ]]; else [[ $role == t ]]; fi
  temoin=$(docker exec -u postgres "$PROJET-$n" psql -X -qAt -c 'SELECT valeur FROM temoin_ep83')
  [[ $temoin == avant-adoption ]] || { printf 'Donnée EP8.3 absente sur %s\n' "$n" >&2; exit 1; }
done
printf 'EP8.3 : banc-3 primaire, banc-1 et banc-2 en streaming, Patroni arrêté\n'

# Topologie expérimentale : le hub est candidat Patroni et banc-1 est
# nofailover. Elle sert uniquement à éprouver le mécanisme d'adoption ; elle
# ne constitue pas un changement de la topologie de production.
for n in "${NOMS[@]}"; do
  docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$PROJET-$n" >> "$ETAT/adresses"
done
python3 - "$ICI/topologie-banc.json" "$ETAT/adresses" "$ETAT/topologie.json" <<'PY'
import ipaddress, json, sys
with open(sys.argv[1], encoding='utf-8') as f:
    topologie = json.load(f)
with open(sys.argv[2], encoding='utf-8') as f:
    adresses = f.read().splitlines()
topologie['primaire_prefere'] = 'banc-2'
topologie['reseau'] = str(ipaddress.ip_network(adresses[0] + '/16', strict=False))
topologie['chemins']['pg_conf'] = topologie['chemins']['pg_data']
for noeud, adresse in zip(topologie['noeuds'], adresses, strict=True):
    noeud['adresse'] = adresse
    noeud['nofailover'] = noeud['nom'] == 'banc-1'
    noeud['nosync'] = noeud['nom'] == 'banc-1'
    noeud['priorite'] = {'banc-1': 0, 'banc-2': 100, 'banc-3': 90}[noeud['nom']]
with open(sys.argv[3], 'w', encoding='utf-8') as f:
    json.dump(topologie, f)
PY
"$ICI/../generer-tls.sh" --sortie "$ETAT/tls" --topologie "$ETAT/topologie.json"
"$ICI/../generer-configuration.py" --topologie "$ETAT/topologie.json" \
  --secrets "$ETAT/tls/secrets.env" --sortie "$ETAT/config" --tous --verifier

python3 - "$ETAT/topologie.json" > "$ETAT/noeuds.conf" <<'PY'
import json, sys
with open(sys.argv[1], encoding='utf-8') as f:
    topologie = json.load(f)
for n in topologie['noeuds']:
    print(n['nom'], n['adresse'], 'primaire' if n['nom'] == 'banc-3' else 'standby',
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
  docker exec "$conteneur" bash -c 'chown -R postgres:postgres /etc/patroni /etc/etcd /var/lib/ameesh-db; chown root:root /etc/ameesh/patroni.env; chmod 600 /etc/ameesh/patroni.env; chmod 755 /usr/local/bin/systemctl; echo auto > /var/lib/postgresql/17/main/start.conf'
done

# Les unités systemd sont représentées uniquement dans les conteneurs. Les
# commandes du parcours restent les vrais scripts d'adoption du dépôt.
for n in "${NOMS[@]}"; do
  docker exec "$PROJET-$n" systemctl enable --now etcd.service
done
adopter() {
  local n=$1; shift
  docker exec -e AMEESH_PATRONI_TOPOLOGIE=/etc/ameesh/topologie.json \
    -e AMEESH_REPLICATION_NOEUDS=/etc/ameesh/noeuds.conf \
    -e AMEESH_REPLICATION_PGCONF="$PGDATA" -e PG_VERSION=17 \
    "$PROJET-$n" /banc-source/patroni/adopter.sh "$@" "$n"
}
for n in "${NOMS[@]}"; do
  adopter "$n" --geste-reel etcd
  # Le pg_hba volontairement permissif du banc n'est jamais celui d'un hôte
  # réel ; l'option accepte uniquement cet écart dans les conteneurs.
  adopter "$n" --accepter-hba verifier
done
adopter banc-3 --geste-reel --accepter-hba primaire
adopter banc-1 --geste-reel --accepter-hba standby
adopter banc-2 --geste-reel --accepter-hba standby
# Patroni attribue le rôle synchrone lors de son prochain cycle, après que
# l'adoption du standby a constaté le streaming.
synchrone=0
for _ in {1..60}; do
  synchrone=$(docker exec -u postgres "$hub" psql -X -qAt -c "SELECT count(*) FROM pg_stat_replication WHERE application_name='banc-2' AND state='streaming' AND sync_state='sync'")
  [[ $synchrone == 1 ]] && break
  sleep 1
done
[[ $synchrone == 1 ]] || { printf 'banc-2 non synchrone après 60 secondes\n' >&2; exit 1; }
attendre_grappe() {
  local i
  for ((i=0; i<60; i++)); do
    if adopter banc-3 grappe >"$ETAT/grappe.log" 2>&1; then
      cat "$ETAT/grappe.log"
      return 0
    fi
    sleep 1
  done
  cat "$ETAT/grappe.log" >&2
  return 1
}
attendre_grappe
for n in "${NOMS[@]}"; do
  temoin=$(docker exec -u postgres "$PROJET-$n" psql -X -qAt -c 'SELECT valeur FROM temoin_ep83')
  [[ $temoin == avant-adoption ]] || { printf 'Donnée adoptée absente sur %s\n' "$n" >&2; exit 1; }
done
printf 'Adoption EP8.3 : grappe saine et donnée témoin conservée sur les trois nœuds\n'

# Le vrai script EP8.3 doit refuser la veille si Patroni maintient la liste
# synchrone. Seul pg_ctlcluster est adapté au conteneur sans systemd.
docker exec "$hub" bash -c 'cat > /etc/ameesh/replication.env <<'"'"'ENV'"'"'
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
if docker exec -e PG_VERSION=17 -e AMEESH_REPLICATION_NOM=banc-3 \
  -e AMEESH_REPLICATION_NOEUDS=/etc/ameesh/noeuds.conf \
  -e AMEESH_REPLICATION_PGCONF="$PGDATA" "$hub" \
  /banc-source/replication/mode-veille.sh entrer --sans-sauvegarde 'banc jetable' >"$ETAT/veille.log" 2>&1; then
  printf 'Le mode veille EP8.3 a accepté malgré Patroni : résultat inattendu\n' >&2; exit 1
fi
if ! grep -q 'un autre gestionnaire (Patroni ?) tient la liste' "$ETAT/veille.log"; then
  cat "$ETAT/veille.log" >&2; exit 1
fi
printf 'Intégration EP8.3 : arrêt refusé car Patroni tient la liste synchrone\n'

# Étude de la veille : seul le hub expérimental reste allumé. On dépasse le
# TTL du bail pour ne pas confondre maintien durable et délai d'expiration.
ctl() { docker exec "$hub" /banc-source/patroni/patronictl "$@"; }
ctl pause --wait
for n in banc-1 banc-2; do docker stop -t 10 "$PROJET-$n" >/dev/null; done
sleep 40
timeout 20 docker exec -u postgres -e PGAPPNAME=essai_veille "$hub" \
  psql -X -v ON_ERROR_STOP=1 -c "INSERT INTO temoin_ep83 VALUES ('synchrone-veille')" >"$ETAT/ecriture.log" 2>&1 &
ecriture_pid=$!
sleep 5
attente=$(docker exec -u postgres "$hub" psql -X -qAt -c "SELECT coalesce(wait_event_type || '/' || wait_event, 'aucune') FROM pg_stat_activity WHERE application_name='essai_veille'")
printf 'Veille : attente de l’écriture par défaut : %s\n' "${attente:-aucune session}"
[[ $attente == IPC/SyncRep ]] || { printf 'Attente synchrone non observée\n' >&2; exit 1; }
docker exec -u postgres "$hub" psql -X -qAt -c "SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE application_name='essai_veille'" >/dev/null
wait "$ecriture_pid" || true
# Essai distinct : engagement local explicite, sans garantie de réplication
# pendant la veille. Il n'autorise aucun changement de configuration réelle.
timeout 15 docker exec -u postgres "$hub" psql -X -v ON_ERROR_STOP=1 \
  -c "SET synchronous_commit=local; INSERT INTO temoin_ep83 VALUES ('pendant-veille')" >/dev/null
printf 'Veille : écriture à engagement local confirmée sur le hub\n'

# Au réveil, rétablir etcd avant Patroni. Ne démarrer manuellement que des
# répertoires portant standby.signal : une ambiguïté doit arrêter le banc.
for n in banc-1 banc-2; do docker start "$PROJET-$n" >/dev/null; done
for n in banc-1 banc-2; do docker exec "$PROJET-$n" systemctl enable --now etcd.service; done
adopter banc-3 --geste-reel etcd
standbys_valides() {
  local n attendu=$1 identifiant
  [[ $attendu =~ ^[0-9]+$ ]] || return 1
  for n in banc-1 banc-2; do
    docker exec "$PROJET-$n" test -f "$PGDATA/standby.signal" || return 1
    identifiant=$(docker exec -u postgres -e LC_ALL=C "$PROJET-$n" "$PGBIN/pg_controldata" "$PGDATA" \
      | awk -F: '/^Database system identifier:/ {gsub(/[[:space:]]/, "", $2); print $2}')
    [[ $identifiant == "$attendu" ]] || return 1
  done
}
identifiant_hub=$(docker exec -u postgres "$hub" psql -X -qAt -c 'SELECT system_identifier FROM pg_control_system()')
# Un répertoire ambigu doit interdire le démarrage des deux répliques ; le
# test négatif modifie uniquement le système de fichiers du conteneur jetable.
docker exec "$PROJET-banc-2" mv "$PGDATA/standby.signal" "$PGDATA/standby.signal.banc"
if standbys_valides "$identifiant_hub"; then
  printf 'Réveil : garde standby.signal défaillante\n' >&2; exit 1
fi
docker exec "$PROJET-banc-2" mv "$PGDATA/standby.signal.banc" "$PGDATA/standby.signal"
if standbys_valides 0; then
  printf 'Réveil : garde identifiant système défaillante\n' >&2; exit 1
fi
standbys_valides "$identifiant_hub" || { printf 'Réveil : répertoire standby ambigu\n' >&2; exit 1; }
printf 'Réveil : quorum rétabli, garde des deux standbys vérifiée (cas négatif inclus)\n'
for n in banc-1 banc-2; do
  docker exec "$PROJET-$n" systemctl enable --now patroni.service
  docker exec -u postgres "$PROJET-$n" "$PGBIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/serveur.log" -w start >/dev/null
done
ctl resume --wait
for _ in {1..60}; do
  synchrone=$(docker exec -u postgres "$hub" psql -X -qAt -c "SELECT count(*) FROM pg_stat_replication WHERE application_name='banc-2' AND state='streaming' AND sync_state='sync'")
  [[ $synchrone == 1 ]] && break
  sleep 1
done
[[ $synchrone == 1 ]] || { printf 'Réveil : banc-2 non synchrone après 60 secondes\n' >&2; exit 1; }
attendre_grappe
for n in "${NOMS[@]}"; do
  temoin=$(docker exec -u postgres "$PROJET-$n" psql -X -qAt -c "SELECT count(*) FROM temoin_ep83 WHERE valeur IN ('avant-adoption','pendant-veille')")
  [[ $temoin == 2 ]] || { printf 'Réveil : données témoins absentes sur %s\n' "$n" >&2; exit 1; }
done
printf 'Réveil : grappe saine et données témoins présentes sur les trois nœuds\n'

# Piste distincte : désactiver la gestion synchrone de Patroni pendant que le
# quorum existe encore, avant la pause. Ce n'est pas une procédure réelle :
# la durabilité est réduite et la transition du déclencheur reste à concevoir.
ctl edit-config --force --set synchronous_mode=false
# L'entrée précédente refusée a restauré le fragment EP8.3 : la liste peut
# donc rester non vide même après retrait de la valeur gérée par Patroni.
# Fournir une base de test avec zéro tour pour exercer la vraie entrée globale.
docker exec -u postgres "$hub" createdb ameesh
docker exec -u postgres "$hub" psql -X -d ameesh -v ON_ERROR_STOP=1 \
  -c 'CREATE TABLE agent_registry (status text, lease_owner text, lease_expires_at timestamptz)' >/dev/null
sleep 15
if ! docker exec -e PG_VERSION=17 -e AMEESH_REPLICATION_NOM=banc-3 \
  -e AMEESH_REPLICATION_NOEUDS=/etc/ameesh/noeuds.conf \
  -e AMEESH_REPLICATION_PGCONF="$PGDATA" "$hub" \
  /banc-source/replication/mode-veille.sh entrer --sans-sauvegarde 'banc jetable' >"$ETAT/veille-asynchrone.log" 2>&1; then
  cat "$ETAT/veille-asynchrone.log" >&2; exit 1
fi
liste=$(docker exec -u postgres "$hub" psql -X -qAt -c 'SHOW synchronous_standby_names')
[[ -z $liste ]] || { printf 'Liste synchrone non vide après entrée en veille\n' >&2; exit 1; }
ctl pause --wait
for n in banc-1 banc-2; do docker stop -t 10 "$PROJET-$n" >/dev/null; done
sleep 40
timeout 15 docker exec -u postgres "$hub" psql -X -v ON_ERROR_STOP=1 \
  -c "INSERT INTO temoin_ep83 VALUES ('veille-asynchrone')" >/dev/null
printf 'Piste expérimentale : commit ordinaire confirmé sans standby après désactivation synchrone et pause\n'

# Si les répliques ne reviennent pas, le vrai sortir doit échouer sans
# annoncer le réveil ni imposer une liste qui bloquerait les écritures.
if docker exec -e PG_VERSION=17 -e AMEESH_REPLICATION_NOM=banc-3 \
  -e AMEESH_REPLICATION_NOEUDS=/etc/ameesh/noeuds.conf \
  -e AMEESH_REPLICATION_PGCONF="$PGDATA" -e AMEESH_REPLICATION_ATTENTE_REVEIL=2 "$hub" \
  /banc-source/replication/mode-veille.sh sortir >"$ETAT/reveil-sans-replique.log" 2>&1; then
  printf 'Réveil sans réplique accepté à tort\n' >&2; exit 1
fi
if ! grep -q 'aucune réplique non marquée rattrapée' "$ETAT/reveil-sans-replique.log"; then
  cat "$ETAT/reveil-sans-replique.log" >&2; exit 1
fi
docker exec "$hub" grep -qx 'mode=veille' /etc/ameesh/mode-veille
liste=$(docker exec -u postgres "$hub" psql -X -qAt -c 'SHOW synchronous_standby_names')
[[ -z $liste ]] || { printf 'Réveil refusé mais liste synchrone non vide\n' >&2; exit 1; }
timeout 15 docker exec -u postgres "$hub" psql -X -v ON_ERROR_STOP=1 \
  -c "INSERT INTO temoin_ep83 VALUES ('apres-reveil-refuse')" >/dev/null
printf 'Panne expérimentale : sortie sans réplique refusée, veille et liste vide conservées\n'

# Réveil de cette piste : les contrôles ci-dessous restent propres au banc et
# ne prouvent pas la clôture d'un ancien primaire ni l'identité des disques.
for n in banc-1 banc-2; do docker start "$PROJET-$n" >/dev/null; done
for n in banc-1 banc-2; do docker exec "$PROJET-$n" systemctl enable --now etcd.service; done
adopter banc-3 --geste-reel etcd
standbys_valides "$identifiant_hub" || { printf 'Réveil asynchrone : répertoire standby ambigu\n' >&2; exit 1; }
for n in banc-1 banc-2; do
  docker exec "$PROJET-$n" systemctl enable --now patroni.service
  docker exec -u postgres "$PROJET-$n" "$PGBIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/serveur.log" -w start >/dev/null
done
if ! docker exec -e PG_VERSION=17 -e AMEESH_REPLICATION_NOM=banc-3 \
  -e AMEESH_REPLICATION_NOEUDS=/etc/ameesh/noeuds.conf \
  -e AMEESH_REPLICATION_PGCONF="$PGDATA" -e AMEESH_REPLICATION_ATTENTE_REVEIL=60 "$hub" \
  /banc-source/replication/mode-veille.sh sortir >"$ETAT/reveil-asynchrone.log" 2>&1; then
  cat "$ETAT/reveil-asynchrone.log" >&2; exit 1
fi
ctl resume --wait
ctl edit-config --force --set synchronous_mode=true
for _ in {1..60}; do
  synchrone=$(docker exec -u postgres "$hub" psql -X -qAt -c "SELECT count(*) FROM pg_stat_replication WHERE application_name='banc-2' AND state='streaming' AND sync_state='sync'")
  [[ $synchrone == 1 ]] && break
  sleep 1
done
[[ $synchrone == 1 ]] || { printf 'Réveil asynchrone : synchrone non rétabli\n' >&2; exit 1; }
attendre_grappe
for n in "${NOMS[@]}"; do
  temoin=$(docker exec -u postgres "$PROJET-$n" psql -X -qAt -c "SELECT count(*) FROM temoin_ep83 WHERE valeur IN ('veille-asynchrone', 'apres-reveil-refuse')")
  [[ $temoin == 2 ]] || { printf 'Réveil asynchrone : témoin absent sur %s\n' "$n" >&2; exit 1; }
done
printf 'Piste expérimentale : sortie de veille, synchrone rétabli et témoin présent sur les trois nœuds\n'
