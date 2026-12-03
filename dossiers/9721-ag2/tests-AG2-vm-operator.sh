#!/bin/bash
# #9721 — preuves de fin de pose AG2 (reprise de tests-AG3 v4.6 B, avec la clé DÉDIÉE de la cible BG).
# Lecture seule : aucune écriture en base, aucun halt, aucun probe-start. Chaque attendu est asserté (rc 1 si écart).
#   ./tests-AG2-vm-operator.sh [--dry-run|--apply] fin     # après pose AG2 + passfile + pose BG (agent@BG)
#   ./tests-AG2-vm-operator.sh [--dry-run|--apply] pooling # OPTIONNEL (#238024 : PostgreSQL direct) — à blanc base
#   HUB_SSH='<route root hub>' ./tests-AG2-vm-operator.sh [--dry-run|--apply] veille   # après pose hub + bg
#   ./tests-AG2-vm-operator.sh [--dry-run|--apply] boot    # après le PROCHAIN redémarrage d'AG2 (preuve boot -1)
#   ./tests-AG2-vm-operator.sh --apply inscription <fichier entrée AG2 rempli>   # validation hors ligne (aucune écriture)
# --dry-run (défaut) : n'affiche que les commandes prévues.
set -u
APPLY=0
case ${1:-} in --apply) APPLY=1; shift;; --dry-run) shift;; esac
PHASE=${1:?phase fin|boot|inscription}
AG2=78.232.60.1; HOTE=ameesh-agents-2; PROBE=${PROBE:?PROBE = sonde placée sur AG2 (relevé E11)}; P=/opt/ameesh-vm-adapter/remote; E=/etc/ameesh-vm-adapter
CIBLE=$E/cibles/ameesh-agents-2.json; CLE=$E/ssh/ag2_vm-operator.key; KH=$E/ssh/known_hosts_ag2
O=(-F none -o BatchMode=yes -o IdentitiesOnly=yes -o "IdentityFile=$CLE" -o "UserKnownHostsFile=$KH" -o StrictHostKeyChecking=yes -o ConnectTimeout=8)
if [ $APPLY = 0 ]; then echo "(à blanc) phase $PHASE : ssh ${O[*]} vm-operator@$AG2 <argv admis/refusés> ; lectures root AG2 ; vm-commande halted"; exit 0; fi
[ "$(id -un)" = agent ] || { echo "sous agent (compte du worker)"; exit 2; }
ECHEC=0
attendu() { local voulu=$1; shift; local rc=0; ssh "${O[@]}" "vm-operator@$AG2" "$@" >/dev/null 2>&1 || rc=$?
  local ok=0; case $voulu in
    admis) [ $rc -eq 0 ] && ok=1;;
    refuse) [ $rc -ne 0 ] && [ $rc -ne 255 ] && ok=1;;   # refus par le dispatch, pas par le transport
    erreur) [ $rc -eq 1 ] && ok=1;;
    attente) [ $rc -eq 75 ] && ok=1;;
    auth) [ $rc -eq 255 ] && ok=1;;
  esac
  if [ $ok = 1 ]; then echo "OK   $voulu rc=$rc : $*"; else echo "ECHEC attendu $voulu, rc=$rc : $*"; ECHEC=1; fi; }
echo "tests #9721 AG2 phase $PHASE $(date -u +%FT%TZ)"
case $PHASE in
fin)
  # BG : fichiers de la cible privés au compte du worker ; cible = pièce relue ; AG2 NON inscrit.
  for f in "$CLE" "$KH" "$CIBLE"; do [ "$(stat -c '%a %U' "$f")" = "600 agent" ] && echo "OK   $f 0600 agent" || { echo "ECHEC droits $f"; ECHEC=1; }; done
  python3 -I -c 'import json,sys; a=json.load(open(sys.argv[1])); b=json.load(open(sys.argv[2])); b["probe_agent"]=sys.argv[3]; sys.exit(a!=b)' "$CIBLE" "$(dirname "$0")/cible-ameesh-agents-2.json" "$PROBE" \
    && echo "OK   cible posée = pièce relue (sonde $PROBE)" || { echo "ECHEC cible ≠ pièce"; ECHEC=1; }
  python3 -I -c "import json,sys; sys.exit('$HOTE' in json.load(open('$E/enrollment.json'))['targets'])" \
    && echo "OK   AG2 absent de enrollment.json (pose inactive)" || { echo "ECHEC AG2 inscrit"; ECHEC=1; }
  # Distant, sous vm-operator, clé dédiée (celle du worker).
  attendu admis /usr/bin/true
  attendu admis $P/version-mode
  attendu admis $P/doctor
  attendu erreur $P/quiesce          # aucune porte draining/returning sur AG2 : refus fermé
  attendu erreur $P/runners
  attendu attente $P/probe-receipt 0123456789abcdef0123456789abcdef   # nonce inconnu : 75 SANS accès base (cartes + état local) ; la base est prouvée en phase pooling
  attendu refuse id
  attendu refuse /bin/sh -c id
  attendu refuse /usr/bin/sudo -n /usr/bin/systemctl status ssh
  attendu refuse $P/version-mode extra
  # journalctl -b -1 : admis seulement s'il existe un boot précédent PERSISTANT ; sinon non concluant (phase boot).
  rc=0; ssh "${O[@]}" "vm-operator@$AG2" /usr/bin/journalctl -b -1 -n 1 -o cat --no-pager >/dev/null 2>&1 || rc=$?
  [ $rc -eq 0 ] && echo "OK   journalctl -b -1 lu sous vm-operator" || echo "NC   journalctl -b -1 rc=$rc (pas de boot précédent persistant : preuve en phase boot)"
  out=$(ssh "${O[@]}" -tt "vm-operator@$AG2" /usr/bin/true 2>&1); echo "$out" | grep -qi "PTY allocation request failed" && echo "OK   PTY refusé" || { echo "ECHEC PTY : $out"; ECHEC=1; }
  # La clé générale de BG n'ouvre PAS vm-operator (clé dédiée seule) ; root@AG2 reste joignable.
  rc=0; ssh -F none -o BatchMode=yes -o IdentitiesOnly=yes -o "IdentityFile=$HOME/.ssh/id_ed25519" -o "UserKnownHostsFile=$KH" -o StrictHostKeyChecking=yes "vm-operator@$AG2" /usr/bin/true >/dev/null 2>&1 || rc=$?
  [ $rc -eq 255 ] && echo "OK   clé générale refusée pour vm-operator" || { echo "ECHEC clé générale rc=$rc"; ECHEC=1; }
  ssh -F none -o BatchMode=yes "root@$AG2" true && echo "OK   root@AG2" || { echo "ECHEC root@AG2"; ECHEC=1; }
  # Chaîne opérateur de l'adaptateur, sans verbe ni verrou ni écriture : validation target() + preflight()
  # (clé, known_hosts, state_dir, ameesh_config privés au worker) puis argv `alive` par Commande.ssh -> 0.
  # (`halted` rendrait 1 aussi bien sur VM vivante que sur cible refusée : non discriminant.)
  rc=0; /opt/ameesh-vm-adapter/venv/bin/python -I - "$CIBLE" <<'PY2' || rc=$?
import runpy, sys
m = runpy.run_path('/opt/ameesh-vm-adapter/commandes/vm-commande.py')
c = m['Commande'](m['target'](m['read_json'](sys.argv[1])), natif=None)
c.preflight()
sys.exit(0 if c.ssh(c.t['remote']['alive'], alive=True)[0] == 0 else 3)
PY2
  [ $rc -eq 0 ] && echo "OK   cible acceptée par vm-commande (target+preflight) et alive rc 0 par son transport" || { echo "ECHEC chaîne vm-commande rc=$rc"; ECHEC=1; }
  # Lectures root AG2 : sudoers, sshd effectif, ACL, reçu de santé, journald.
  r=$(ssh -F none -o BatchMode=yes "root@$AG2" 'set -u; L=vm-operator
    sudo -l -U $L | grep -qF "(root) NOPASSWD: /usr/bin/systemctl poweroff --no-block" || echo "KO sudoers"
    [ "$(sudo -l -U $L | grep -c NOPASSWD)" = 1 ] || echo "KO sudoers en trop"
    eff=$(sshd -T -C user=$L,host=localhost,addr=127.0.0.1); echo "$eff" | grep -qx "authorizedkeysfile /etc/ssh/authorized_keys/$L" || echo "KO akf"
    [ "$(wc -l < /etc/ssh/authorized_keys/$L)" = 1 ] || echo "KO plusieurs clés"
    for d in /home/ameesh /home/ameesh/.local /home/ameesh/.local/share /home/ameesh/.local/share/ameesh; do
      getfacl -p "$d" | grep -qx "user:$L:--x" || echo "KO acl $d"; getfacl -p "$d" | grep -q "^default:" && echo "KO defaut $d"; done
    runuser -u $L -- ls /home/ameesh >/dev/null 2>&1 && echo "KO liste"
    [ "$(stat -c "%a %U:%G" /var/lib/ameesh-vm-remote/vm_probe.pgpass)" = "600 $L:$L" ] || echo "KO passfile"
    # v3.19 : même règle que la pose (v3.8) : persistent, ou auto (défaut) avec /var/log/journal présent.
    st=$(systemd-analyze cat-config systemd/journald.conf | sed -n "s/^Storage=//p" | tail -1)
    { [ "$st" = persistent ] || { [ "${st:-auto}" = auto ] && [ -d /var/log/journal ]; }; } || echo "KO journald (Storage=${st:-auto})"
    runuser -u $L -- journalctl --list-boots --no-pager >/dev/null 2>&1 || echo "KO list-boots sous $L"
    set -- $(stat -c "%a %U:%G %Y" /var/lib/ameesh-vm-health/health.json) $(stat -c "%a %U:%G" /var/lib/ameesh-vm-health) $(date +%s)
    [ "$1 $2 $4 $5" = "640 ameesh:$L 2750 ameesh:$L" ] && [ $(( $6 - $3 )) -lt 180 ] || echo "KO reçu santé"
    python3 -I -c "import json; d=json.load(open(\"/var/lib/ameesh-vm-health/health.json\")); assert d[\"version_mode\"] is True and d[\"doctor\"] is True" 2>/dev/null || echo "KO reçu santé rouge"
    echo fin')
  [ "$r" = fin ] && echo "OK   sudoers seul, clé unique, ACL --x, passfile 0600, journald persistent, reçu de santé vert et frais" || { echo "ECHEC lectures root AG2 : $r"; ECHEC=1; }
  # vm_probe depuis AG2 (lecture seule) : connexion, contrat de M' (6 relations), courrier refusé.
  res=$(ssh -F none -o BatchMode=yes "root@$AG2" "runuser -u vm-operator -- psql \"\$(python3 -I -c 'import json;print(json.load(open(\"/etc/ameesh-vm-adapter/remote-database.json\"))[\"dsn\"])')\" -X -At -v ON_ERROR_STOP=1 -f -" <<'SQL' 2>&1
SET default_transaction_read_only = on;
SELECT 'qui|' || current_user;
SELECT 'porte_ag2|' || count(*) FROM public.host_lifecycle WHERE host = 'ameesh-agents-2' AND mode IN ('draining','returning');
DO $$ BEGIN PERFORM 1 FROM public.agent_mailbox LIMIT 0; RAISE NOTICE 'mailbox=LISIBLE';
EXCEPTION WHEN insufficient_privilege THEN RAISE NOTICE 'mailbox=refus'; END $$;
SQL
)
  echo "$res" | grep -q '^qui|vm_probe$' && echo "OK   connexion vm_probe depuis AG2" || { echo "ECHEC connexion vm_probe : $res"; ECHEC=1; }
  echo "$res" | grep -q '^porte_ag2|0$' && echo "OK   aucune porte fermée AG2 (justifie quiesce/runners rc 1)" || { echo "ECHEC porte AG2 : $res"; ECHEC=1; }
  echo "$res" | grep -q 'mailbox=refus' && echo "OK   agent_mailbox refusé à vm_probe" || { echo "ECHEC agent_mailbox"; ECHEC=1; }
  # Refus attendu sans SSL (avis cx2 v3/v3.2) : seulement APRÈS preuve de connexion SSL avec les mêmes paramètres
  # (identité scram-sha-256:vm_probe, ssl=t), puis code de sortie ≠ 0 ET refus HBA de PostgreSQL « no encryption ».
  # Acceptation SCRAM sans SSL = NOTE (règle host, impl-03 B2). Toute autre erreur (ssh, DSN, mot de passe,
  # serveur absent) = ECHEC, jamais un faux OK.
  q() { ssh -F none -o BatchMode=yes -o ConnectTimeout=10 "root@$AG2" "runuser -u vm-operator -- psql \"\$(python3 -I -c 'import json;print(json.load(open(\"/etc/ameesh-vm-adapter/remote-database.json\"))[\"dsn\"])') $1 connect_timeout=10\" -X -At -c \"select system_user||'|'||case when ssl then 't' else 'f' end from pg_stat_ssl where pid = pg_backend_pid()\""; }
  ssl=$(q sslmode=require 2>&1); rc_ssl=$?
  if [ $rc_ssl -eq 0 ] && [ "$ssl" = 'scram-sha-256:vm_probe|t' ]; then
    echo "OK   vm_probe en SSL, identité scram-sha-256:vm_probe"
    nossl=$(q sslmode=disable 2>&1); rc=$?
    if [ $rc -ne 0 ] && echo "$nossl" | grep -qE 'no pg_hba\.conf entry for host "10\.78\.0\.12", user "vm_probe", database "[^"]+", no encryption|pg_hba\.conf rejects connection for host "10\.78\.0\.12", user "vm_probe"'; then
      echo "OK   vm_probe sans SSL refusé par pg_hba (rc $rc)"
    elif [ $rc -eq 0 ] && [ "$nossl" = 'scram-sha-256:vm_probe|f' ]; then
      # Règle effective « host … scram-sha-256 » (releve-hub) : SSL non imposé côté serveur, garanti par le DSN
      # (sslmode=require). Constat, pas un échec (impl-03 B2) ; H6 n'est pas posé pour cela.
      echo "NOTE vm_probe accepté SANS SSL (règle host SCRAM) : SSL garanti par le DSN seul"
    else echo "ECHEC refus sans SSL non prouvé (rc $rc) : $(echo "$nossl" | head -2)"; ECHEC=1; fi
  else echo "ECHEC connexion SSL vm_probe (rc $rc_ssl) : $(echo "$ssl" | head -2) ; test sans SSL non joué"; ECHEC=1; fi
  ;;
boot)
  # README étape 5 : preuve SOUS le compte réellement utilisé par previous_boot, sans root ni sudo.
  out=$(ssh "${O[@]}" "vm-operator@$AG2" /usr/bin/journalctl -b -1 -n 1 -o cat --no-pager 2>/dev/null); rc=$?
  [ $rc -eq 0 ] && python3 -I -c "import json,re,sys; sys.exit(0 if re.fullmatch(json.load(open('$CIBLE'))['previous_boot_end'], sys.argv[1].strip().splitlines()[-1]) else 1)" "$out" \
    && echo "OK   boot -1 lu sous vm-operator, fin = previous_boot_end ($out)" || { echo "ECHEC boot -1 rc=$rc : « $out »"; ECHEC=1; }
  n=$(ssh -F none -o BatchMode=yes "root@$AG2" 'runuser -u vm-operator -- journalctl --list-boots --no-pager | wc -l')
  [ "${n:-0}" -ge 2 ] && echo "OK   list-boots sous vm-operator : $n boots" || { echo "ECHEC list-boots : $n"; ECHEC=1; }
  ;;
pooling)
  # mesh-design #238008 : valider le chemin base de probe-start/probe-receipt À BLANC, avec le pilote réel du
  # venv (db.connect writer=False, comme vm-remote.py), sous vm-operator, à travers 10.78.0.10:5432 :
  # SET LOCAL non fuyant d'une transaction à l'autre, verrou de porte transactionnel, vm_probe_send REFUSÉ
  # (AG2 hors retour : « not enrolled in closed return » attendu, jamais « clean session » ni droit), reçu lu.
  # Toute transaction est annulée ; rien n'est écrit.
  res=$(ssh -F none -o BatchMode=yes "root@$AG2" "runuser -u vm-operator -- /opt/ameesh-vm-adapter/venv/bin/python -I - $PROBE" <<'PY' 2>&1
import sys
from ameesh import config, db as db_mod
ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
cfg = config.load_file('/etc/ameesh-vm-adapter/remote-database.json', env=ENV)
db = db_mod.connect(cfg, writer=False)
class Annule(Exception): pass
def tx_once(n):
    try:
        with db.transaction() as tx:
            tx.execute("SET LOCAL statement_timeout = '4000ms'"); tx.execute("SET LOCAL lock_timeout = '1000ms'")
            tx.query("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ('host-gate:ameesh-agents-2',))
            st = tx.query("SELECT current_setting('statement_timeout') AS v")[0]['v']
            print('tx%d statement_timeout=%s' % (n, st))
            raise Annule
    except Annule:
        pass
for n in (1, 2, 3):
    tx_once(n)
    print('hors-tx%d statement_timeout=%s' % (n, db.query("SELECT current_setting('statement_timeout') AS v")[0]['v']))
print('verrous_xact_restants=%s' % db.query("SELECT count(*) AS n FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()")[0]['n'])
try:
    with db.transaction() as tx:
        tx.query('SELECT * FROM vm_probe_send(%s,%s,%s,%s,%s)', ('ameesh-agents-2', sys.argv[1], 1, 0, '0' * 32))
        print('send=ACCEPTE'); raise Annule
except Annule:
    pass
except Exception as e:
    m = str(e)
    print('send=' + ('refus-porte' if 'not enrolled in closed return' in m else 'clean-session' if 'clean session' in m
                     else 'droit' if 'permission' in m else 'autre'))
try:
    with db.transaction() as tx:
        n = len(tx.query('SELECT * FROM vm_probe_receipt(%s,%s,%s,%s,%s,%s)', ('ameesh-agents-2', sys.argv[1], 1, 0, '0' * 32, 1)))
        print('recu_lignes=%d' % n); raise Annule
except Annule:
    pass
except Exception:
    print('recu=erreur')
PY
)
  echo "$res" | sed 's/^/     /'
  [ "$(echo "$res" | grep -c '^tx[123] statement_timeout=4s$')" = 3 ] && echo "OK   SET LOCAL appliqué dans chaque transaction" || { echo "ECHEC SET LOCAL"; ECHEC=1; }
  ! echo "$res" | grep -q '^hors-tx[123] statement_timeout=4s$' && echo "OK   SET LOCAL non fuyant hors transaction (pooling)" || { echo "ECHEC SET LOCAL fuit hors transaction"; ECHEC=1; }
  echo "$res" | grep -q '^verrous_xact_restants=0$' && echo "OK   verrou de porte relâché en fin de transaction" || { echo "ECHEC verrou restant"; ECHEC=1; }
  echo "$res" | grep -q '^send=refus-porte$' && echo "OK   vm_probe_send atteint la porte et refuse hors retour (rien écrit)" || { echo "ECHEC vm_probe_send : $(echo "$res" | grep '^send=')"; ECHEC=1; }
  echo "$res" | grep -q '^recu_lignes=0$' && echo "OK   vm_probe_receipt exécutable, 0 ligne" || { echo "ECHEC vm_probe_receipt"; ECHEC=1; }
  ;;
veille)
  # Chaîne BG -> hub de standby_*_argv, SANS entrer : `sortir` hors veille est un no-op idempotent (README
  # réplication : « mode veille inactif : rien à rétablir »). Exige d'abord l'état « actif » lu par la route root.
  [ -n "${HUB_SSH:-}" ] || { echo "HUB_SSH requis"; exit 2; }
  et=$($HUB_SSH bash -s <<<"${MV:-/opt/ameesh/src/deploy/serveur/replication/mode-veille.sh} etat" | head -1)
  [ "$et" = mode=actif ] || { echo "ECHEC état mode veille « $et » : test non lancé"; exit 1; }
  ENR=$(dirname "$0")/enrollment-entree-ag2.candidat.json
  mapfile -t SORTIR < <(python3 -I -c "import json,sys; [print(a) for a in json.load(open(sys.argv[1]))['targets']['ameesh-agents-2']['standby_exit_argv']]" "$ENR")
  rc=0; timeout 90 "${SORTIR[@]}" >/dev/null 2>&1 || rc=$?
  [ $rc -eq 0 ] && echo "OK   standby_exit_argv (« sortir ameesh-agents-2 » hors veille, no-op) rc 0 : clé, known_hosts, compte, sudoers, enveloppeur" || { echo "ECHEC sortir rc=$rc"; ECHEC=1; }
  H=(-F none -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityFile=$E/ssh/hub_vm-veille.key -o UserKnownHostsFile=$E/ssh/known_hosts_hub -o StrictHostKeyChecking=yes -l vm-veille)
  HD=${SORTIR[-3]}
  # #9721 : après hub-ag2, « entrer|sortir ameesh-agents-1|2 » sont admis ; tout le reste est refusé. « entrer » n'est JAMAIS lancé.
  for c in id etat entrer sortir "entrer ameesh-agents-3" "sortir manaty-mesh-1" "entrer ameesh-agents-2 x" "sortir --sans-sauvegarde x" "sortir ameesh-agents-2;id" "entrer ameesh-agents-2 --sans-sauvegarde" "sortir ameesh-agents-2 --sans-sauvegarde" "entrer ameesh-agents-1 --sans-sauvegarde" "/bin/sh -c id"; do
    rc=0; ssh "${H[@]}" "$HD" "$c" >/dev/null 2>&1 || rc=$?
    [ $rc -ne 0 ] && [ $rc -ne 255 ] && echo "OK   refus rc=$rc : $c" || { echo "ECHEC « $c » rc=$rc"; ECHEC=1; }; done
  # mesh-design #242566 (2) : l'enveloppeur vivant ne contient pas --sans-sauvegarde et le refuse en argument (rc 2, sans effet).
  r=$($HUB_SSH bash -s <<<'W=/usr/local/sbin/ameesh-mode-veille; grep -q -- sans-sauvegarde $W /usr/local/sbin/ameesh-mode-veille-ssh && echo PRESENT; $W entrer ameesh-agents-2 --sans-sauvegarde >/dev/null 2>&1; echo rc=$?')
  [ "$r" = rc=2 ] && echo "OK   enveloppeur sans --sans-sauvegarde, argument refusé rc 2 (aucune veille, VM allumée)" || { echo "ECHEC --sans-sauvegarde : « $r »"; ECHEC=1; }
  out=$(ssh "${H[@]}" -tt "$HD" sortir ameesh-agents-2 2>&1); echo "$out" | grep -qi "PTY allocation request failed" && echo "OK   PTY refusé" || { echo "ECHEC PTY"; ECHEC=1; }
  et2=$($HUB_SSH bash -s <<<"${MV:-/opt/ameesh/src/deploy/serveur/replication/mode-veille.sh} etat" | head -1)
  [ "$et2" = mode=actif ] && echo "OK   mode veille toujours actif (aucune entrée)" || { echo "ECHEC état après test : $et2"; ECHEC=1; }
  ;;
inscription)
  # Validation HORS LIGNE de l'entrée candidate, fusionnée en mémoire avec l'inscription vivante, par la
  # fonction du worker (venv réel). Rien n'est écrit ; aucune valeur (UUID) n'est affichée.
  F=${2:?fichier de l entrée AG2 remplie (0600, hors dépôt)}
  /opt/ameesh-vm-adapter/venv/bin/python -I - "$E/enrollment.json" "$F" "$PROBE" <<'PY' && echo "OK   inscription fusionnée acceptée par enrollment()" || { echo "ECHEC inscription refusée"; ECHEC=1; }
import json, sys
from ameesh import vm_adapter
live = json.load(open(sys.argv[1])); add = json.load(open(sys.argv[2]))
assert set(add) <= {'_note', 'standby_timeout_s', 'targets'} and set(add['targets']) == {'ameesh-agents-2'}
assert 'ameesh-agents-2' not in live['targets']
live['targets'].update(add['targets'])
if 'standby_timeout_s' in add:
    live['standby_timeout_s'] = add['standby_timeout_s']
t = add['targets']['ameesh-agents-2']
if t.get('probe_agent') == '__SONDE_AG2_A_CHOISIR__':
    t['probe_agent'] = sys.argv[3]
assert t.get('replica') is True, 'AG2 doit être replica: true (#238008)'
try:
    vm_adapter.enrollment(live, local_host='bureau-goal')
except vm_adapter.Refused as e:
    print('refus :', e); sys.exit(1)
PY
  ;;
*) echo "phase inconnue"; exit 2;;
esac
exit $ECHEC
