#!/bin/bash
# #9721 (parent #8029, carte manaty/home#344 fusionnée 56d114f) — pose du compte VM non root de l'adaptateur
# sur AG2 (ameesh-agents-2, 78.232.60.1), reprise de la pose AG1 #8554 v3.19 (branche dossier/8554-ag1, 1f13c7d34 ; elle-même reprise d'AG3
# #6002), au code M = 4a3e9dac52202af1c1b79f923ee86eda1958bc6d (tag v1.84.0 = venv actuel du worker BG).
#
# Différences avec AG1 (dossier DOSSIER-POSE-AG2.md §0) :
#  - code v1.84.0 (et non 92b8c240) : vm-commande.py (#9645 budgets par étape du retour), health.py (#9638
#    drain aux prises fermées, #9577 relève), copies root /opt contrôlées par le staging (#9623) ;
#  - hub : l'enveloppeur ameesh-mode-veille, le sudoers et la commande forcée de vm-veille EXISTENT déjà (pose AG1)
#    et n'acceptent que ameesh-agents-1 : partie hub-ag2 = EXTENSION à ameesh-agents-2 (aucune création de compte
#    ni de clé) ; la clé hub_vm-veille de BG est réutilisée telle quelle ;
#  - réplique : AG2 = 10.78.0.12, priorité 90 dans noeuds.conf ; H6(b) éventuel pour 10.78.0.12/32 ;
#  - UUID : lus par la partie uuid dans les métadonnées de la VM (root AG2, lecture), jamais affichés ;
#  - sonde : PROBE obligatoire pour ag2/bg/activer, choisie au relevé (E11) parmi les personas placées sur AG2.
#
# AUCUNE activation avant la partie activer : la cible n'est PAS ajoutée à /etc/ameesh-vm-adapter/enrollment.json
# (pas de drapeau par cible : toute entrée de `targets` est active dès que `enabled: true`, cas actuel AG1+AG3).
# Le rôle DB vm_probe existe déjà (#6002) : il n'est NI recréé NI modifié, son mot de passe ne change pas.
#
# Usage (à blanc par défaut ; --apply explicite ; une partie à la fois, dans cet ordre) :
#   ./pose-AG2-vm-operator.sh [--dry-run|--apply] releve          # lecture seule AG2/AG3/BG + hôtes des rôles, jamais d'effet
#   ./pose-AG2-vm-operator.sh [--dry-run|--apply] uuid            # root AG2 (lecture des métadonnées) -> entree.json 0600 agent
#   ./pose-AG2-vm-operator.sh [--dry-run|--apply] menage          # root AG2 : caches pip/uv puis outil L73 (#9642), consigné au lot
#   ./pose-AG2-vm-operator.sh [--dry-run|--apply] cle             # agent@BG : paire dédiée ag2_vm-operator
#   PROBE=… ./pose-AG2-vm-operator.sh [--dry-run|--apply] ag2     # agent@BG -> root@AG2 (gestes root AG2)
#   ./pose-AG2-vm-operator.sh [--dry-run|--apply] passfile-de-ag3 <TS>  # root AG3 -> root AG2, flux sans disque BG
#   sudo PROBE=… SHA_GARDE_9721=… ./pose-AG2-vm-operator.sh [--dry-run|--apply] bg # ROOT sur BG (clé, known_hosts, cible)
#   HUB_SSH='<route root hub>' ./pose-AG2-vm-operator.sh [--dry-run|--apply] releve-hub   # lecture seule hub
#   HUB_SSH='<route root hub>' SHA_8557=<sha> ./pose-AG2-vm-operator.sh [--dry-run|--apply] hub-ag2   # extension de l'enveloppeur
#   HUB_SSH='<route root hub>' ./pose-AG2-vm-operator.sh [--dry-run|--apply] hub-pg-hba   # seulement si la règle effective n'est pas SCRAM, ou est absente
#   PROBE=… HUB_SSH=… ./pose-AG2-vm-operator.sh [--dry-run|--apply] pre-activer  # agent : conditions (relève des rôles, tests) → reçu 15 min
#   PROBE=… ./pose-AG2-vm-operator.sh verifier-recu                # agent : liaison du reçu + conditions volatiles (appelé par activer)
#   SHA_GARDE_9721=<sha de fusion de la PR home de garde> est requis par toute partie qui lit la carte (garde-hook, ag2, bg,
#   hub-ag2, pre-activer, verifier-recu, verifier-hook)
#   ./pose-AG2-vm-operator.sh verifier-hook                        # agent : après activer, la carte porte de nouveau le hook (PR home)
#   sudo PROBE=… SHA_GARDE_9721=… ./pose-AG2-vm-operator.sh [--dry-run|--apply] activer   # ROOT BG : fusion dans enrollment.json (feu)
# Puis : tests-AG2-vm-operator.sh. Retour : retour-AG2-vm-operator.sh.
# Hérité de #8554 v3.x (relectures cx2/impl-03) : set -E + trap ERR (v3.8/v3.9) ; arguments ssh par « set -- » %q (v3.12) ;
# journald Storage=auto + /var/log/journal = persistant (v3.8) ; Match all terminal admis (v3.7) ; H6 par règle pg_hba
# EFFECTIVE + preuve par connexion réelle (v3.x) ; partie bg (v3.11). Parties AG1 SANS objet pour AG2 (déjà posées,
# partagées) : hub-pare-feu (H0 #9601), bg-hub, hub (H1-H5), hub-enveloppeur (v3.16), hub-enveloppeur-sortir (v3.17),
# ag1-health (v3.18 : AG2 reçoit d'emblée le health.py de v1.84.0).
# HUB_SSH : route root vers le hub NOMMÉE par la décision owner citant #9721 (aucune par défaut ; le script
# n'envoie que « bash -s » + script sur l'entrée standard).
set -Eeuo pipefail   # v3.9 (impl-03) : -E pour que le trap ERR voie les échecs dans RC/R3/RH
ICI=$(cd "$(dirname "$0")" && pwd)
AG2=78.232.60.1; AG3=51.15.137.245; HOTE=ameesh-agents-2; LOGIN=vm-operator
PROBE=${PROBE:-}   # sonde : persona placée sur AG2, choisie au relevé (E11) ; obligatoire pour ag2, bg, pre-activer, activer
OPDIR=${OPDIR_9721:-/home/agent/.local/state/ameesh/operators/9721-ag2}   # entree.json (UUID), 0700/0600 agent, hors dépôt
# v1.1 (avis cx2 #242561) : surcharges réservées au simulateur sim-activation.sh (jamais au réel) : OPDIR_9721, ADAPTER_ETC,
# CANON_9721, CANON_MIN_9721, TESTS_9721, GH_9721, SIM_HHMM. Au réel elles sont absentes et les valeurs par défaut s'appliquent.
CANON=${CANON_9721:-/home/agent/canon}; CANON_MIN=${CANON_MIN_9721:-56d114f}   # canon BG : présent, lisible, ⊇ #344
TESTS=${TESTS_9721:-$ICI/tests-AG2-vm-operator.sh}; GH=${GH_9721:-gh}   # GH_9721 : simulateur seulement
M=4a3e9dac52202af1c1b79f923ee86eda1958bc6d
SRC=/home/agent/development/manaty/ameesh
CLE_DIR=/home/agent/.config/ameesh-vm-adapter/9721-cle; CLE=$CLE_DIR/ag2_vm-operator
CLE_HUB_BG=/etc/ameesh-vm-adapter/ssh/hub_vm-veille.key   # clé hub EXISTANTE (pose AG1 #8554), réutilisée
HUB_DEST=${HUB_DEST:-10.77.0.1}; VLOGIN=vm-veille      # destination SSH du worker vers le hub (relevé E14)
DB_HOST=10.78.0.10; DB_PORT=5432                        # DSN AG2 (mesh-design #238008)
MV=${MV:-/opt/ameesh/src/deploy/serveur/replication/mode-veille.sh}   # chemin sur le hub (relevé E14)
E=${ADAPTER_ETC:-/etc/ameesh-vm-adapter}
APPLY=0
case ${1:-} in --apply) APPLY=1; shift;; --dry-run) shift;; esac
PARTIE=${1:?partie : releve|uuid|menage|cle|ag2|passfile-de-ag3|bg|releve-hub|hub-ag2|hub-pg-hba|pre-activer|verifier-recu|activer|verifier-hook|garde-hook}; shift || true
case $PARTIE in ag2|bg|pre-activer|verifier-recu|activer) [[ $PROBE =~ ^[a-z0-9][a-z0-9-]{1,62}$ ]] || { echo "STOP: PROBE (sonde placée sur AG2, relevé E11) obligatoire pour $PARTIE" >&2; exit 2; };; esac
stop() { echo "STOP: $*" >&2; exit 2; }
# v3.8 : un échec non capté (errexit) n'est plus muet : ligne et partie, et rappel du retour.
trap 'echo "ÉCHEC (rc=$?) ligne $LINENO, partie ${PARTIE:-?} : état partiel possible ; retour-AG2-vm-operator.sh --dry-run puis --apply" >&2' ERR
# v3.12 : ssh recolle ses arguments en une chaîne que le shell distant redécoupe aux espaces (le DSN de l'étape 7
# arrivait réduit à « host=10.78.0.10 » le 30/11) : arguments transmis comme RH, par « set -- » protégé en %q.
RC() { { printf 'set -- '; printf '%q ' "$@"; printf '\n'; cat; } | ssh -F none -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes "root@$AG2" bash -s; }
R3() { { printf 'set -- '; printf '%q ' "$@"; printf '\n'; cat; } | ssh -F none -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes "root@$AG3" bash -s; }
# Les pièces locales doivent correspondre à SHA256SUMS (relu, figé).
# Règle pg_hba EFFECTIVE pour vm_probe@ameesh depuis 10.78.0.12 en SSL (avis cx2 v3) : première règle
# candidate de pg_hba_file_rules (ordre réel, includes compris). sur=f = correspondance non décidable ici
# (nom d'hôte, samenet/samehost, mot-clé de base, expression /regex ; avis cx2 v3.2 ; une liste @fichier est déjà développée par pg_hba_file_rules, v3.6).
# Les règles IPv6 sont écartées : le client 10.78.0.12 est IPv4 (avis impl-03 B1)
# → STOP et lecture humaine.
REGLE_SQL="select rule_number||'|'||file_name||'|'||line_number||'|'||type||'|'||coalesce(address,'')||'|'||auth_method||'|'||case when sur then 't' else 'f' end
from (select r.*, (address = 'all' or address ~ '^[0-9.]+\$') and not (database && array['samerole','samegroup','sameuser'])
    and not exists (select 1 from unnest(database || user_name) x where x ~ '^[@/]') as sur
  from pg_hba_file_rules r where error is null and type in ('host','hostssl')
   and (database && array['all','ameesh','samerole','samegroup','sameuser'] or exists (select 1 from unnest(database) x where x ~ '^[@/]'))
   and (user_name && array['all','vm_probe'] or exists (select 1 from unnest(user_name) u where u ~ '^[@/]') or exists (select 1 from unnest(user_name) u where u like '+%'
        and pg_has_role('vm_probe', substr(u,2), 'member')))
   and address !~ ':'      -- IPv6 : jamais pour un client IPv4 (familles distinctes, check_ip ; avis impl-03 B1)
   and (address is null or address !~ '^[0-9.]+\$' or address = 'all'
        or ('10.78.0.12'::inet & coalesce(netmask,'255.255.255.255')::inet) = (address::inet & coalesce(netmask,'255.255.255.255')::inet))
 ) c order by rule_number limit 1"
# Connexion RÉELLE de vm_probe depuis AG2 avec sa carte : rend « system_user|ssl » (attendu
# « scram-sha-256:vm_probe|t »), ou l'erreur PostgreSQL. Preuve que la règle CHARGÉE est la bonne.
preuve_ag2() { RC <<'EOS'
runuser -u vm-operator -- psql "$(python3 -I -c 'import json;print(json.load(open("/etc/ameesh-vm-adapter/remote-database.json"))["dsn"])') connect_timeout=10" \
  -X -At -v ON_ERROR_STOP=1 -c "select system_user||'|'||case when ssl then 't' else 'f' end from pg_stat_ssl where pid = pg_backend_pid()" 2>&1
EOS
}
RH() { [ -n "${HUB_SSH:-}" ] || stop "HUB_SSH (route root hub de la décision #9721) non fourni"
  { printf 'set -- '; printf '%q ' "$@"; printf '\n'; cat; } | $HUB_SSH bash -s; }
verifie_pieces() { (cd "$ICI" && grep -E ' (cible-ameesh-agents-2\.json|enrollment-entree-ag2\.candidat\.json)$' SHA256SUMS | sha256sum -c --quiet -) || stop "pièce ≠ SHA256SUMS"; }

# DSN de vm_probe : repris À L'OCTET de la carte vivante d'AG3 (aucun secret dedans ; refus si password=).
dsn_ag3() {
  R3 <<'EOS'
set -euo pipefail
python3 -I -c 'import json,sys; d=json.load(open("/etc/ameesh-vm-adapter/remote-database.json")); s=d["dsn"]
assert "password" not in s.lower() and "user=vm_probe" in s and "passfile=/var/lib/ameesh-vm-remote/vm_probe.pgpass" in s, "dsn AG3 inattendu"
assert set(d) == {"host","schema","dsn"}, "clés AG3 inattendues"
print(d["schema"]); print(s)'
EOS
}

# DSN d'AG2 : dbname et schéma d'AG3, hôte/port 10.78.0.10:5432, sslmode=require, passfile d'AG2.
dsn_ag2() { local d; d=$(dsn_ag3) || return 1
  printf '%s\n' "$(sed -n 1p <<<"$d")"
  sed -n 2p <<<"$d" | python3 -I -c 'import sys,shlex
kv=dict(x.split("=",1) for x in sys.stdin.read().split())
assert set(kv) <= {"host","port","dbname","user","sslmode","passfile"} and kv["user"]=="vm_probe"
kv.update(host=sys.argv[1], port=sys.argv[2], sslmode="require")
print(" ".join(k+"="+kv[k] for k in ("host","port","dbname","user","sslmode","passfile")))' "$DB_HOST" "$DB_PORT"; }

# Cible avec la sonde réelle : la pièce relue porte __SONDE_AG2_A_CHOISIR__, remplacé par $PROBE (seul champ variable).
cible_rendue() { python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["probe_agent"]=="__SONDE_AG2_A_CHOISIR__"; d["probe_agent"]=sys.argv[2]; print(json.dumps(d,indent=2,ensure_ascii=False))' "$ICI/cible-ameesh-agents-2.json" "$PROBE"; }


# v4 — garde hook (décision mesh-design #242606, avis cx2 B1) : `policy.lifecycle_hook` est RETIRÉ de la carte canon
# hotes/ameesh-agents-2.md (PR home séparée, autre agent) jusqu'à l'inscription : sans hook, aucun drainage (manuel ou
# automatique) d'AG2 n'envoie de demande à l'adaptateur pendant la pose. Lecture du canon SYNCHRONISÉ : HEAD = origin/main
# lue (sinon écart), puis présence de la ligne exacte de 56d114f. carte_hook rend « avec », « sans », ou échoue.
HOOK_LIGNE='  lifecycle_hook: "@ameesh-python -m ameesh.vm_adapter request"'
# v4.1 (impl-03 #242618, mesh-design #242625) : la carte exigée est celle de la PR manaty/home de GARDE (#349, dev5, tête
# c6da0e77, retrait du hook), une fois fusionnée : SHA_GARDE_9721 = SHA de fusion de #349 (inconnu à la rédaction), fourni
# par l'exécutant. Au retour, SHA_GARDE_9721 = SHA de fusion de la PR home qui RE-retire le hook. Absent ou mal
# formé = STOP explicite ; le canon synchronisé doit le contenir (merge-base), et la carte y être SANS hook.
SHA_GARDE=${SHA_GARDE_9721:-}
carte_hook() {
  local h o
  [[ $SHA_GARDE =~ ^[0-9a-f]{7,40}$ ]] || { echo "   ÉCART : SHA_GARDE_9721 (SHA de fusion de la PR home de garde) non fourni : STOP" >&2; return 1; }
  # v4.1 (cx2 #242626 B2) : HEAD = origin/main en local ne prouve pas que le suivi distant est à jour : on relit d'abord le
  # distant (`git fetch origin main`, lecture : seules les références de suivi bougent). Échec = STOP.
  timeout 60 git -C "$CANON" fetch -q origin main 2>/dev/null || { echo "   ÉCART : git fetch origin main en échec sur $CANON : STOP" >&2; return 1; }
  h=$(git -C "$CANON" rev-parse -q --verify HEAD 2>/dev/null) && o=$(git -C "$CANON" rev-parse -q --verify origin/main 2>/dev/null) \
    || { echo "   ÉCART : canon $CANON : HEAD ou origin/main illisible" >&2; return 1; }
  [ "$h" = "$o" ] || { echo "   ÉCART : canon non synchronisé après fetch (HEAD ${h:0:9} ≠ origin/main ${o:0:9}) : canon sync d'abord" >&2; return 1; }
  git -C "$CANON" merge-base --is-ancestor "$SHA_GARDE" "$o" 2>/dev/null || { echo "   ÉCART : le canon synchronisé ne contient pas la PR de garde ($SHA_GARDE)" >&2; return 1; }
  # v4.2 (cx2 #242645) : la carte au SHA de garde est LUE explicitement ; un échec de lecture (SHA antérieur à la carte,
  # chemin absent) est un STOP, jamais une absence de hook par négation d'un pipeline en échec.
  local g; g=$(git -C "$CANON" show "$SHA_GARDE:hotes/ameesh-agents-2.md" 2>/dev/null) \
    || { echo "   ÉCART : carte hotes/ameesh-agents-2.md illisible au SHA de garde $SHA_GARDE : STOP" >&2; return 1; }
  [ -n "$g" ] || { echo "   ÉCART : carte vide au SHA de garde $SHA_GARDE : STOP" >&2; return 1; }
  if grep -qE '^[[:space:]]*lifecycle_hook[[:space:]]*:' <<<"$g"; then
    echo "   ÉCART : à $SHA_GARDE, la carte porte encore lifecycle_hook : ce n'est pas la PR de garde" >&2; return 1; fi
  local f; f=$(git -C "$CANON" show "$o:hotes/ameesh-agents-2.md" 2>/dev/null) || { echo "   ÉCART : carte hotes/ameesh-agents-2.md illisible à origin/main" >&2; return 1; }
  if grep -qxF -- "$HOOK_LIGNE" <<<"$f"; then echo avec
  elif grep -qE '^[[:space:]]*lifecycle_hook[[:space:]]*:' <<<"$f"; then echo "   ÉCART : lifecycle_hook présent sous une autre forme que la ligne de 56d114f" >&2; return 1
  else echo sans; fi; }
garde_sans_hook() { local c; c=$(carte_hook) || return 1
  [ "$c" = sans ] || { echo "   ÉCART : la carte d'AG2 porte encore lifecycle_hook : STOP (garde #242606 : carte SANS hook jusqu'à activer)"; return 1; }
  echo "   OK   carte AG2 sans lifecycle_hook (canon synchronisé à origin/main)"; }

# B3 (avis cx2 #242561) — « hors CI de paquet », PREUVE POSITIVE par lecture GitHub (gh, lecture seule) : pour chacun des
# états non terminés (queued, in_progress, waiting, requested, pending), `gh run list -R manaty/ameesh --status S` doit
# répondre (rc 0, JSON liste) et ne contenir AUCUN run du workflow « paquet » ni d'une branche integration/paquet-*
# (la CI d'un paquet horaire tourne sur sa branche d'intégration). Une erreur gh, une sortie non JSON = STOP (fermé).
# Choix : c'est la source de vérité des runs (la même que lit ameesh notify) ; l'heure seule ne prouve rien.
# v3 (note impl-03) : préflight gh sous agent — binaire présent ET session authentifiée, sinon STOP clair.
gh_preflight() {
  command -v "$GH" >/dev/null 2>&1 || { echo "   ÉCART : gh introuvable ($GH) : CI de paquet non vérifiable, STOP"; return 1; }
  "$GH" auth status >/dev/null 2>&1 || { echo "   ÉCART : gh non authentifié sous $(id -un) (gh auth status) : CI de paquet non vérifiable, STOP"; return 1; }
  echo "   OK   gh présent et authentifié"; }
ci_paquet_libre() {
  local st out n=0
  gh_preflight || return 1
  for st in queued in_progress waiting requested pending; do
    if ! out=$("$GH" run list -R manaty/ameesh --status "$st" --limit 100 --json databaseId,workflowName,headBranch,status 2>&1); then
      echo "   ÉCART : gh run list --status $st en erreur : $(tail -1 <<<"$out")"; return 1; fi
    n=$(python3 -I -c '
import json, sys
runs = json.loads(sys.stdin.read()); assert isinstance(runs, list)
hit = [r for r in runs if r.get("workflowName") == "paquet" or str(r.get("headBranch") or "").startswith("integration/paquet-")]
for r in hit: print("run %s %s %s" % (r.get("databaseId"), r.get("workflowName"), r.get("headBranch")), file=sys.stderr)
print(len(hit))' <<<"$out" 2>"$TMPE") || { echo "   ÉCART : réponse gh illisible ($st)"; return 1; }
    [ "$n" = 0 ] || { echo "   ÉCART : CI de paquet en cours ($st) : $(tr '\n' ';' < "$TMPE")"; return 1; }
  done
  echo "   OK   aucune CI de paquet en cours (5 états lus)"; }
creneau_libre() { local h=${SIM_HHMM:-$(date -u +%H%M)}
  if { [ "$h" -ge 0930 ] && [ "$h" -le 1030 ]; } || { [ "$h" -ge 2130 ] && [ "$h" -le 2230 ]; }; then echo "   ÉCART : trop près d'une coupure ($h Z)"; return 1; fi
  echo "   OK   hors coupures ($h Z)"; }
# B2 — reçu de pre-activer : LIÉ à la sonde, aux empreintes de entree.json, de la cible rendue et posée, de
# enrollment.json et du canon, et à l'état vérifié ; invalidé au DÉBUT de chaque pre-activer ; activer le recontrôle.
empreintes_activation() { python3 -I - "$OPDIR/entree.json" "$E/cibles/ameesh-agents-2.json" "$E/enrollment.json" "$PROBE" "$(git -C "$CANON" rev-parse HEAD 2>/dev/null)" "$(cible_rendue | sha256sum | cut -c1-64)" <<'PY3'
import hashlib, json, sys
h = lambda f: hashlib.sha256(open(f, 'rb').read()).hexdigest()
entree, cible, enr, probe, canon, rendue = sys.argv[1:7]
assert canon, 'canon illisible'
print(json.dumps({'schema': 'its9721-pre-activer/1', 'probe': probe, 'entree': h(entree), 'cible_posee': h(cible),
                  'cible_rendue': rendue, 'enrollment': h(enr), 'canon': canon}, sort_keys=True))
PY3
}
conditions_volatiles() { local ok=0
  echo "== garde hook (#242606)"; garde_sans_hook || ok=1
  echo "== relève des rôles élus (#9721, mesh-design #242566)"; releve_roles || ok=1
  echo "== CI de paquet"; ci_paquet_libre || ok=1
  echo "== créneau"; creneau_libre || ok=1
  return $ok; }

# Relève des rôles élus portés par AG2 (#9721) — v2 (avis cx2 #242561 B1 + mesh-design #242566 (3)) : LECTURE SEULE,
# FERMÉE PAR DÉFAUT : rend 0 SEULEMENT si tout est prouvé positivement ; toute erreur (canon, ssh, commande, JSON) est
# nommée et vaut écart. Règle (mesh-design #242566) : pour CHAQUE rôle élu dont AG2 est candidat (canon `candidats:`),
#  (a) il existe au moins un AUTRE candidat dans le canon, ET
#  (b) cet autre candidat est soit EN LIGNE ET PRÊT (`ameesh role status ROLE --json`, lu sous ameesh sur AG2 :
#      rc 0, un seul objet, name = ROLE, non stopped, le candidat présent avec ready = true ET fresh = true — une
#      candidature fraîche et prête est publiée par le runner vivant du rôle), soit INSCRIT dans enrollment.json
#      de BG (inscription lisible, enabled = true, l'hôte dans targets) et donc réveillable par l'adaptateur.
# Un autre candidat non inscrit ET non prêt (AG1 drainé hors inscription) = écart (STOP de pre-activer/activer).
# Canon : $CANON présent, dépôt git lisible, HEAD ⊇ $CANON_MIN (#344) ; aucun rôle candidat sur AG2, ou mesh-design
# absent (placé sur AG2, #242532) = écart (canon inattendu), jamais « rien à relever ».
# Le hub (manaty-mesh-1, capacity: services, max_agents 0) porte l'élection (base, baux) mais aucun rôle.
_releve_roles() {
  local ROLES r h autres out ok=0 un_ok
  [ -d "$CANON/.git" ] && [ -r "$CANON/agents" ] || { echo "   ÉCART : canon $CANON absent ou illisible"; return 1; }
  git -C "$CANON" rev-parse -q --verify HEAD >/dev/null 2>&1 || { echo "   ÉCART : canon $CANON sans HEAD lisible"; return 1; }
  git -C "$CANON" merge-base --is-ancestor "$CANON_MIN" HEAD 2>/dev/null || { echo "   ÉCART : canon $CANON avant $CANON_MIN (ou $CANON_MIN inconnu)"; return 1; }
  ROLES=$(grep -l -E '^candidats:.*\bameesh-agents-2\b' "$CANON"/agents/*.md 2>/dev/null | xargs -r -n1 basename | sed 's/\.md$//' | sort -u)
  [ -n "$ROLES" ] || { echo "   ÉCART : aucun rôle élu candidat sur AG2 dans le canon (attendu au moins mesh-design)"; return 1; }
  grep -qx mesh-design <<<"$ROLES" || { echo "   ÉCART : mesh-design absent des rôles candidats sur AG2 (canon inattendu)"; return 1; }
  local INSCRITS
  INSCRITS=$(python3 -I -c 'import json,sys; e=json.load(open(sys.argv[1])); assert e.get("enabled") is True, "inscription désactivée"; print(" ".join(sorted(e["targets"])))' "$E/enrollment.json" 2>"$TMPE") \
    || { echo "   ÉCART : enrollment.json illisible ou désactivé ($(tail -1 "$TMPE"))"; return 1; }
  for r in $ROLES; do
    autres=$(sed -n 's/^candidats:[[:space:]]*\[\(.*\)\]/\1/p' "$CANON/agents/$r.md" | tr ',' '\n' | tr -d ' "'"'" | grep -vx 'ameesh-agents-2' | grep .) \
      || { echo "   ÉCART : $r n'a aucun autre candidat que AG2 dans le canon"; ok=1; continue; }
    un_ok=0
    if out=$(RC "$r" <<'EOS2'
runuser -u ameesh -- env HOME=/home/ameesh /home/ameesh/.local/bin/ameesh role status "$1" --json
EOS2
); then :; else echo "   NOTE : $r : role status en erreur (ssh ou commande, rc $?) : seule l'inscription peut prouver"; out=; fi
    for h in $autres; do
      if [ -n "$out" ] && python3 -I -c '
import json, sys
r, h, txt = sys.argv[1], sys.argv[2], sys.stdin.read()
objs = [json.loads(l) for l in txt.splitlines() if l.strip()]
assert len(objs) == 1, "attendu 1 objet, %d" % len(objs)
o = objs[0]; assert o.get("name") == r, "name %r" % o.get("name"); assert not o.get("stopped"), "rôle arrêté"
c = [x for x in o.get("candidates") or [] if x.get("host") == h]
assert len(c) == 1, "candidat %s absent du classement" % h
assert c[0].get("ready") is True and c[0].get("fresh") is True, "candidat %s ready=%r fresh=%r (%s)" % (h, c[0].get("ready"), c[0].get("fresh"), c[0].get("diagnostic"))
' "$r" "$h" <<<"$out" 2>"$TMPE"; then echo "   OK   $r : relève vers $h EN LIGNE ET PRÊT (ready+fresh)"; un_ok=1; continue; fi
      [ -z "$out" ] || echo "   NOTE : $r/$h non prêt : $(tail -1 "$TMPE" 2>/dev/null)"
      if grep -qw -- "$h" <<<"$INSCRITS"; then echo "   OK   $r : relève vers $h RÉVEILLABLE (inscrit dans enrollment.json)"; un_ok=1; continue; fi
      echo "   ÉCART : $r/$h ni prêt ni inscrit"
    done
    [ $un_ok = 1 ] || { echo "   ÉCART : $r sans relève prouvée"; ok=1; }
  done
  return $ok; }
releve_roles() { local rc; TMPE=$(mktemp); _releve_roles && rc=0 || rc=$?; rm -f "$TMPE"; return $rc; }

case $PARTIE in
# ---------------------------------------------------------------------------------------------------
releve)   # E1-E12 du dossier : lecture seule, aucun effet, même avec --apply.
RC "$LOGIN" "$PROBE" <<'EOS'
set -u; L=$1; P=$2
echo "== hôte : $(hostname) ; $(uptime -p) ; disque / : $(df -h --output=avail / | tail -1) libres"
echo "== E1 compte $L : $(getent passwd "$L" || echo absent)"
for f in /opt/ameesh-vm-adapter /var/lib/ameesh-vm-remote /var/lib/ameesh-vm-health /etc/ameesh-vm-adapter \
         "/etc/ssh/authorized_keys/$L" /etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf /etc/sudoers.d/ameesh-vm-operator \
         /home/ameesh/.config/systemd/user/ameesh-vm-health.service /home/ameesh/.config/systemd/user/ameesh-vm-health.timer; do
  { [ -e "$f" ] || [ -L "$f" ]; } && echo "   PRÉSENT (écart) : $f"; done
echo "== E2 sshd : drop-ins : $(ls /etc/ssh/sshd_config.d/ | tr '\n' ' ')"
grep -Hn -i '^[[:space:]]*\(match\|authorizedkeysfile\|forcecommand\|include\)' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf 2>/dev/null | sed 's/^/   /'
echo "   sshd -T ($L) authorizedkeysfile : $(sshd -T -C user=$L,host=localhost,addr=127.0.0.1 2>/dev/null | awk '$1=="authorizedkeysfile"{$1="";print}')"
echo "   sshd -T ($L) forcecommand : $(sshd -T -C user=$L,host=localhost,addr=127.0.0.1 2>/dev/null | awk '$1=="forcecommand"{$1="";print}')"
echo "   permituserenvironment global : $(sshd -T | awk '$1=="permituserenvironment"{print $2}') ; sshd -t rc $(sshd -t >/dev/null 2>&1; echo $?)"
echo "   /etc/ssh/authorized_keys : $(stat -c '%a %U:%G' /etc/ssh/authorized_keys 2>/dev/null || echo absent)"
echo "== E4 journald : $(systemd-analyze cat-config systemd/journald.conf 2>/dev/null | grep -E '^(Storage|SystemMaxUse)=' | tr '\n' ' ')"
echo "   drop-ins : $(ls /etc/systemd/journald.conf.d/ 2>/dev/null | tr '\n' ' ') ; /var/log/journal : $(stat -c '%a %U:%G' /var/log/journal 2>/dev/null || echo absent)"
echo "   boots listés : $(journalctl --list-boots --no-pager 2>/dev/null | wc -l) ; usage : $(journalctl --disk-usage 2>/dev/null)"
echo "== E5 python : /usr/bin/python3 -> $(readlink -f /usr/bin/python3) $(stat -Lc '%F %U %a' /usr/bin/python3) ; python3.12 : $(command -v python3.12 || echo absent) ; visudo : $(command -v visudo) ; setfacl : $(command -v setfacl || echo absent)"
echo "== E6 ameesh : uid $(id -u ameesh) ; env $(stat -c '%U:%a' /home/ameesh/.config/ameesh/env) ; linger $(loginctl show-user ameesh -p Linger --value)"
echo "   parents venv : $(stat -c '%a %U' /home/ameesh /home/ameesh/.local /home/ameesh/.local/share /home/ameesh/.local/share/ameesh | tr '\n' ' ')"
echo "   ACL existantes : $(getfacl -p /home/ameesh /home/ameesh/.local /home/ameesh/.local/share /home/ameesh/.local/share/ameesh 2>/dev/null | grep -c '^user:[^:]')"
echo "   venv-courant -> $(readlink /home/ameesh/.local/share/ameesh/venv-courant 2>/dev/null) ; venv -> $(readlink /home/ameesh/.local/share/ameesh/venv 2>/dev/null)"
echo "== E7 runners actifs : $(systemctl --user -M ameesh@ list-units 'ameesh-runner-agent@*' --state=active --no-legend 2>/dev/null | wc -l)"
echo "== E11 sonde : personas à runner actif sur AG2 (choisir une persona NON gouvernance, placée ICI seulement, peu chargée) :"
systemctl --user -M ameesh@ list-units 'ameesh-runner-agent@*' --state=active --no-legend 2>/dev/null | awk '{print $1}' | sed -E 's/ameesh-runner-agent@(.*)\.service/\1/' | tr '\n' ' ' | sed 's/^/   /'; echo
[ -z "$P" ] || echo "   sonde retenue $P : $(systemctl --user -M ameesh@ is-active "ameesh-runner-agent@$P.service" 2>/dev/null)"
echo "== E7b disque / : $(df -k --output=avail / | tail -1) Kio libres (préalable ag2 : > 10 Gio)"
echo "== E3 réplique : $(systemctl list-units --no-legend 'postgresql*' 2>/dev/null | awk '{print $1,$4}' | tr '\n' ' ') ; standby : $(pgrep -a -f 'postgres.*(walreceiver|startup recovering)' 2>/dev/null | head -2 | tr '\n' ' ')"
echo "== E8 wg : $(ip -4 -o addr show wg0 2>/dev/null | awk '{print $4}')"
echo "== E10 autres comptes à clé forcée : $(getent group systemd-journal)"
EOS
DSNR=$(dsn_ag3) || stop "DSN AG3 illisible"
echo "== E9 DSN vm_probe d'AG3 (sans secret) :"; sed 's/^/   /' <<<"$DSNR"
echo "   DSN retenu pour AG2 : $(dsn_ag2 | sed -n 2p)"
DSN_HOST=$DB_HOST; DSN_PORT=$DB_PORT
RC "$DSN_HOST" "$DSN_PORT" <<'EOS' || true
timeout 3 bash -c "echo > /dev/tcp/$1/$2" && echo "   $1:$2 joignable depuis AG2" || echo "   ÉCART : $1:$2 injoignable depuis AG2"
EOS
echo "== BG : $(stat -c '%a %U:%G %n' $E/ssh $E/cibles | tr '\n' ' ')"
ls -1 $E/ssh $E/cibles | sed 's/^/   /'
python3 -I -c "import json; e=json.load(open('$E/enrollment.json')); print('   enrollment : enabled', e['enabled'], '; targets', sorted(e['targets']))"
echo "== BG : known_hosts agent pour $AG2 : $(ssh-keygen -F $AG2 -f /home/agent/.ssh/known_hosts | grep -vc '^#')"
echo "== E16 carte canon AG2 (#344) : $(git -C /home/agent/canon log -1 --format=%h) ; $(grep -E '^capacity:|^[[:space:]]+(runs_interface|lifecycle_hook):|^[[:space:]]+lend:' /home/agent/canon/hotes/ameesh-agents-2.md | tr -s ' ' | tr '\n' ';')"
echo "== E15 relève des rôles élus portés par AG2 (STOP à l'activation si écart) :"
releve_roles && echo "   relève OK" || echo "   relève NON prouvée : activation refusée tant qu'elle l'est"
echo "(relevé seul, aucun effet)"
;;
# ---------------------------------------------------------------------------------------------------
menage)   # mesh-design #242566 (1) : partie SÉPARÉE, root AG2, à blanc par défaut, résultat à consigner au lot #9721.
          # Seuil dur 10 Gio (préalable ag2, STOP) ; 12 Gio = cible AFFICHÉE seulement, jamais bloquante. Ordre fixé : a) caches pip/uv de l'utilisateur ameesh ;
          # b) worktrees de /home/ameesh/work classés par l'outil L73 (`ameesh housekeeping`, #9642 livré dans le paquet
          #    #9682 / v1.84.0) : un worktree avec des commits non poussés RESTE (garantie de l'outil, aucune heuristique ici) ;
          # c) journald : 256M au lieu de 500M, posé par G4 (partie ag2), rien ici.
RC "$APPLY" <<'EOS'
set -Eeuo pipefail; APPLY=$1; C=/home/ameesh/.cache; A() { runuser -u ameesh -- env HOME=/home/ameesh /home/ameesh/.local/bin/ameesh "$@"; }
libre() { df -k --output=avail / | tail -1; }
echo "== disque / avant : $(( $(libre) / 1024 / 1024 )) Gio libres (seuil 10, cible 12)"
echo "== a) caches : $(du -sh $C/pip $C/uv 2>/dev/null | tr '\n' ' ')"
echo "== b) outil L73, passage à blanc (rien retiré) :"
A housekeeping --dry-run 2>&1 | sed 's/^/   /' | tail -40
[ "$APPLY" = 1 ] || { echo "(à blanc : aucun effet)"; exit 0; }
! pgrep -u ameesh -x 'pip|pip3|uv' >/dev/null || { echo "STOP : pip/uv en cours sous ameesh"; exit 1; }
for d in "$C/pip" "$C/uv"; do [ -d "$d" ] && [ ! -L "$d" ] && rm -rf --one-file-system -- "$d"; done
echo "   a) caches retirés ; libre : $(( $(libre) / 1024 / 1024 )) Gio"
A housekeeping --apply --by "bureau #9721 (mesh-design #242566)" 2>&1 | sed 's/^/   /' | tail -40
L=$(libre); echo "== disque / après : $(( L / 1024 / 1024 )) Gio libres ; seuil 10 Gio : $([ "$L" -gt $((10*1024*1024)) ] && echo OK || echo NON) ; cible 12 Gio (AFFICHÉE, non bloquante ; le seuil dur reste 10 Gio, préalable de ag2) : $([ "$L" -ge $((12*1024*1024)) ] && echo atteinte || echo NON atteinte)"
echo "(à consigner au lot #9721 : sortie ci-dessus)"
EOS
;;
# ---------------------------------------------------------------------------------------------------
cle)      # agent@BG, sans root : paire dédiée AG2 seulement ; la clé hub_vm-veille existante (pose AG1) est réutilisée.
[ "$(id -un)" = agent ] || stop "partie cle : sous agent"
for k in "$CLE" "$CLE.pub" "$E/ssh/ag2_vm-operator.key"; do [ ! -e "$k" ] || stop "clé déjà présente : $k"; done
[ -f "$CLE_HUB_BG" ] || stop "clé hub existante $CLE_HUB_BG absente : la pose hub d'AG1 n'est pas celle attendue"
if [ $APPLY = 0 ]; then echo "(à blanc) génèrerait $CLE (ed25519, 0600, dossier 0700)"; exit 0; fi
install -d -m 700 "$CLE_DIR"; umask 077
ssh-keygen -q -t ed25519 -N '' -C "vm-adapter-ag2@bureau-goal 9721" -f "$CLE"
ssh-keygen -lf "$CLE.pub"; echo "Empreinte à consigner au lot #9721 (publique seulement)."
;;
# ---------------------------------------------------------------------------------------------------
ag2)
garde_sans_hook || stop "garde hook (#242606) : retirer d'abord lifecycle_hook de la carte d'AG2 (PR home)"
[ -f "$CLE.pub" ] || stop "clé publique dédiée absente : lancer d'abord la partie cle"
PUB_TYPE=$(awk '{print $1}' "$CLE.pub"); PUB_B64=$(awk '{print $2}' "$CLE.pub")
[ "$PUB_TYPE" = ssh-ed25519 ] && [[ $PUB_B64 =~ ^[A-Za-z0-9+/]+=*$ ]] || stop "clé publique dédiée illisible"
[ "$PUB_B64" != "$(awk '{print $2}' /home/agent/.ssh/id_ed25519.pub)" ] || stop "la clé dédiée est la clé générale"
git -C "$SRC" cat-file -e "$M^{commit}" || stop "M absent du clone"
DSN=$(dsn_ag2) || stop "DSN illisible"; SCHEMA=$(sed -n 1p <<<"$DSN"); DSN=$(sed -n 2p <<<"$DSN")
DSN_HOST=$DB_HOST; DSN_PORT=$DB_PORT
# 0. Préalables (lecture seule) : STOP au premier écart.
RC "$LOGIN" "$DSN_HOST" "$DSN_PORT" "$PROBE" <<'EOS' || stop "préalables AG2"
set -euo pipefail; L=$1; H=$2; P=$3; PR=$4
! getent passwd "$L" >/dev/null || { echo "compte $L existe"; exit 1; }
for f in /opt/ameesh-vm-adapter /var/lib/ameesh-vm-remote /var/lib/ameesh-vm-health /etc/ameesh-vm-adapter \
         "/etc/ssh/authorized_keys/$L" /etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf /etc/sudoers.d/ameesh-vm-operator \
         /home/ameesh/.config/systemd/user/ameesh-vm-health.service /home/ameesh/.config/systemd/user/ameesh-vm-health.timer; do
  { [ ! -e "$f" ] && [ ! -L "$f" ]; } || { echo "présent : $f"; exit 1; }; done
getent group systemd-journal >/dev/null; sshd -t; command -v visudo >/dev/null; command -v python3.12 >/dev/null
# #6002 leçon 11/11 : lire la configuration effective AVANT de poser. Aucune règle existante ne doit déjà
# capter le login (Match User */all avec AuthorizedKeysFile/ForceCommand placés avant 55-).
[ "$(sshd -T -C "user=$L,host=localhost,addr=127.0.0.1" | awk '$1=="forcecommand" && $2!="none"')" = "" ] || { echo "une ForceCommand capte déjà $L"; exit 1; }
akf=$(sshd -T -C "user=$L,host=localhost,addr=127.0.0.1" | awk '$1=="authorizedkeysfile"{$1="";print substr($0,2)}')
akr=$(sshd -T -C "user=root,host=localhost,addr=127.0.0.1" | awk '$1=="authorizedkeysfile"{$1="";print substr($0,2)}')
[ "$akf" = "$akr" ] || { echo "authorizedkeysfile de $L déjà spécialisé : « $akf »"; exit 1; }
# Le Match User de 55- doit précéder tout autre Match qui fixerait les mêmes mots-clés (premier gagnant).
for f in /etc/ssh/sshd_config.d/[0-4]*.conf /etc/ssh/sshd_config.d/5[0-4]*.conf; do [ -e "$f" ] || continue
  # v3.7 : un « Match all » terminal (rien après, ex. 50-ameesh-guest.conf) ne fixe aucun mot-clé ; seul un Match
  # générique suivi d'au moins une directive avant le Match suivant ou la fin du fichier est un écart.
  awk '/^[[:space:]]*(#|$)/{next} /^[[:space:]]*[Mm][Aa][Tt][Cc][Hh][[:space:]]/{g=($0 ~ /^[[:space:]]*[Mm][Aa][Tt][Cc][Hh][[:space:]]+([Aa][Ll][Ll]|[Uu][Ss][Ee][Rr][[:space:]]+\*)[[:space:]]*$/); next} g{bad=1} END{exit !bad}' "$f" && { echo "Match générique avant 55- : $f"; exit 1; }; done
[ "$(sshd -T | awk '$1=="permituserenvironment"{print $2}')" = no ] || { echo "PermitUserEnvironment global ≠ no"; exit 1; }
py=$(readlink -f /usr/bin/python3); [ "$(stat -c '%F %U' "$py")" = "regular file root" ] && [ $(( 0$(stat -c '%a' "$py") & 022 )) -eq 0 ] || { echo "/usr/bin/python3 -> $py non root/inscriptible"; exit 1; }
[ "$(stat -c '%U:%a' /home/ameesh/.config/ameesh/env)" = ameesh:600 ] && [ "$(loginctl show-user ameesh -p Linger --value)" = yes ] || { echo "env d'ameesh non ameesh:0600, ou linger"; exit 1; }
for d in /home/ameesh /home/ameesh/.local /home/ameesh/.local/share /home/ameesh/.local/share/ameesh; do
  getfacl -p "$d" 2>/dev/null | grep -q "^user:$L:" && { echo "ACL $L déjà sur $d"; exit 1; }; done
timeout 3 bash -c "echo > /dev/tcp/$H/$P" || { echo "$H:$P injoignable"; exit 1; }
[ "$(systemctl --user -M ameesh@ is-active "ameesh-runner-agent@$PR.service")" = active ] || { echo "runner de la sonde $PR inactif"; exit 1; }
df_k=$(df -k --output=avail / | tail -1); [ "$df_k" -gt $((10*1024*1024)) ] || { echo "moins de 10 Gio libres sur /"; exit 1; }
echo "préalables OK ; journald : $(systemd-analyze cat-config systemd/journald.conf | grep -E '^Storage=' | tail -1) ; runners actifs : $(systemctl --user -M ameesh@ list-units 'ameesh-runner-agent@*' --state=active --no-legend | wc -l)"
EOS
if [ $APPLY = 0 ]; then
  # Essai à blanc de l'étape 2 (leçon v4.5) : pip --dry-run ./src-<sha> dans un venv jetable sous /tmp.
  TARB=$(mktemp "${TMPDIR:-/tmp}/9721-src-blanc.XXXXXX"); trap 'rm -f "$TARB"' EXIT
  git -C "$SRC" archive --format=tar --prefix="src-${M:0:12}/" "$M" > "$TARB"
  BLANC='set -euo pipefail; S12=${1:0:12}; T=$(mktemp -d /tmp/9721-blanc.XXXXXX); trap "rm -rf \"$T\"" EXIT
tar -C "$T" -xf -; cd "$T"; python3.12 -m venv venv
venv/bin/pip install -q --dry-run --no-deps --no-compile "./src-$S12"
echo "étape 2 à blanc : pip accepte ./src-$S12 (venv jetable retiré)"'
  ssh -F none -o BatchMode=yes -o ConnectTimeout=10 "root@$AG2" bash -c "$(printf %q "$BLANC")" _ "$M" < "$TARB" || stop "étape 2 à blanc refusée"
  echo "DSN retenu (sans secret) : $DSN"; echo "(à blanc : aucun effet hors /tmp)"; exit 0
fi
TS=$(date -u +%Y%m%dT%H%M%SZ)-$$; OPS=/root/ameesh-operator-9721-AG2-$TS
# 1. Compte non root (shell /bin/sh pour la ForceCommand), mot de passe verrouillé, systemd-journal seul.
RC "$LOGIN" "$OPS" <<'EOS'
set -euo pipefail; L=$1; OPS=$2; umask 077; install -d -m 700 "$OPS"
for u in root ameesh; do sshd -T -C "user=$u,host=x,addr=127.0.0.1" | sort > "$OPS/sshd-avant-$u.txt"; done
useradd --system --shell /bin/sh --home-dir /var/lib/ameesh-vm-remote --no-create-home --user-group "$L"
passwd -l "$L" >/dev/null; usermod -aG systemd-journal "$L"
[ "$(id -nG "$L" | tr ' ' '\n' | sort | tr '\n' ' ')" = "systemd-journal $L " ] || { echo "groupes inattendus : $(id -nG "$L")"; exit 1; }
id "$L"
EOS
# 2. Code + venv root non inscriptibles au SHA M ; remote/ et checks/ de M.
TAR=$(mktemp "${TMPDIR:-/tmp}/9721-src.XXXXXX"); trap 'rm -f "$TAR"' EXIT
git -C "$SRC" archive --format=tar --prefix="src-${M:0:12}/" "$M" > "$TAR"
scp -q -F none -o BatchMode=yes "$TAR" "root@$AG2:$OPS/src.tar"
RC "$M" "$OPS" <<'EOS'
set -euo pipefail; SHA=$1; OPS=$2; S12=${SHA:0:12}; O=/opt/ameesh-vm-adapter
install -d -m 755 -o root -g root "$O"; tar -C "$O" -xf "$OPS/src.tar"; rm -f "$OPS/src.tar"
chown -R root:root "$O/src-$S12"; chmod -R go-w "$O/src-$S12"
cd "$O"; python3.12 -m venv "venv-$S12"; "venv-$S12/bin/pip" install -q --no-compile "./src-$S12" >/dev/null; ln -sfn "venv-$S12" venv
"$O/venv/bin/python" -I -c 'import ameesh' || { echo "ameesh non importable"; exit 1; }
install -d -m 755 -o root -g root remote checks
install -m 644 -o root -g root "src-$S12/deploy/vm-adapter/remote/vm-remote.py" remote/vm-remote.py
install -m 644 -o root -g root "src-$S12/deploy/vm-adapter/remote/checks/health.py" checks/health.py
install -m 644 -o root -g root "src-$S12/deploy/mise-a-jour/venv-processus.py" checks/venv-processus.py
chown -R root:root "$O"; chmod -R go-w "$O"
ecrit=$(find "$O" -xdev \( -perm -g+w -o -perm -o+w \) ! -type l); [ -z "$ecrit" ] || { echo "inscriptible : $ecrit"; exit 1; }
nonroot=$(find "$O" -xdev ! -user root); [ -z "$nonroot" ] || { echo "non root : $nonroot"; exit 1; }
sha256sum remote/vm-remote.py checks/health.py checks/venv-processus.py
EOS
# 3. États : reçus du compte VM (0700) et reçu partagé de santé (ameesh:vm-operator 2750).
RC "$LOGIN" <<'EOS'
set -euo pipefail; L=$1
install -d -m 700 -o "$L" -g "$L" /var/lib/ameesh-vm-remote
install -d -m 2750 -o ameesh -g "$L" /var/lib/ameesh-vm-health
stat -c '%a %U:%G %n' /var/lib/ameesh-vm-remote /var/lib/ameesh-vm-health
EOS
# 4. Journal persistant (README étape 5) : SEULEMENT si Storage effectif ≠ persistent (sinon rien n'est touché).
RC "$OPS" <<'EOS'
set -euo pipefail; OPS=$1
# v3.8 : sans ligne Storage= active, grep sortait en 1 et errexit arrêtait la pose sans message (AG2, 30/11 05:00Z).
st=$(systemd-analyze cat-config systemd/journald.conf | sed -n 's/^Storage=//p' | tail -1)
# Storage=auto (défaut) avec /var/log/journal présent = journal déjà persistant (previous_boot disponible).
if [ "$st" = persistent ] || { [ "${st:-auto}" = auto ] && [ -d /var/log/journal ]; }; then
  echo "journald déjà persistant (Storage=${st:-auto} effectif, /var/log/journal présent) : inchangé"; exit 0; fi
F=/etc/systemd/journald.conf.d/persistent.conf; [ ! -e "$F" ] || { echo "$F existe sans Storage=persistent effectif"; exit 1; }
[ -d /etc/systemd/journald.conf.d ] || { install -d -m 755 -o root -g root /etc/systemd/journald.conf.d; touch "$OPS/journald-dir-cree"; }
printf '%s\n' '# #9721 : journal persistant pour previous_boot (README deploy/vm-adapter étape 5)' '[Journal]' 'Storage=persistent' 'SystemMaxUse=256M' > "$OPS/persistent.conf"
install -m 644 -o root -g root "$OPS/persistent.conf" "$F"; touch "$OPS/journald-pose"
systemctl restart systemd-journald; journalctl --flush
[ "$(systemd-analyze cat-config systemd/journald.conf | sed -n 's/^Storage=//p' | tail -1)" = persistent ] && [ -d /var/log/journal ] || { echo "journald non persistent après pose"; exit 1; }
echo "journald persistent posé (SystemMaxUse=256M, mesh-design #242566)"
EOS
# 5. Clé DÉDIÉE forcée (root 0644) + Match sshd ; contrôles avant/après ; reload sous session tenue.
RC "$LOGIN" "$OPS" "$PUB_B64" <<'EOS'
set -euo pipefail; L=$1; OPS=$2; PUB="ssh-ed25519 $3"
FORCE='/opt/ameesh-vm-adapter/venv/bin/python -I /opt/ameesh-vm-adapter/remote/vm-remote.py dispatch'
[ -d /etc/ssh/authorized_keys ] || touch "$OPS/authorized_keys-dir-cree"
install -d -m 755 -o root -g root /etc/ssh/authorized_keys
printf 'restrict,command="%s" %s vm-adapter-ag2\n' "$FORCE" "$PUB" > "$OPS/authorized_keys-$L"
install -m 644 -o root -g root "$OPS/authorized_keys-$L" "/etc/ssh/authorized_keys/$L"
FRAG="$OPS/55-ameesh-vm-operator.conf"
cat > "$FRAG" <<CONF
# #9721 : compte VM non root de l'adaptateur (deploy/vm-adapter/remote/sshd-match.example à 4a3e9dac (v1.84.0)).
# PermitUserEnvironment reste global (« no », relevé avant pose) : interdit dans Match.
Match User $L
    AuthorizedKeysFile /etc/ssh/authorized_keys/$L
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    PermitTTY no
    AllowTcpForwarding no
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    PermitTunnel no
    PermitListen none
    X11Forwarding no
    ForceCommand $FORCE
Match all
CONF
TEST="$OPS/sshd-test.conf"; { cat /etc/ssh/sshd_config; echo; cat "$FRAG"; } > "$TEST"
sshd -t -f "$TEST" || { echo "fragment sshd invalide, rien installé"; exit 1; }
install -m 644 -o root -g root "$FRAG" /etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf
sshd -t || { mv /etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf "$OPS/55-refuse.conf"; echo "sshd -t en échec : drop-in retiré, rien rechargé"; exit 1; }
for u in root ameesh; do sshd -T -C "user=$u,host=x,addr=127.0.0.1" | sort | cmp -s - "$OPS/sshd-avant-$u.txt" || { mv /etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf "$OPS/55-refuse.conf"; echo "ECART sshd -T $u : drop-in retiré"; exit 1; }; done
eff=$(sshd -T -C "user=$L,host=localhost,addr=127.0.0.1")
for kv in "authorizedkeysfile /etc/ssh/authorized_keys/$L" "forcecommand $FORCE" "permituserenvironment no" "allowagentforwarding no" \
          "allowstreamlocalforwarding no" "allowtcpforwarding no" "permittunnel no" "permitlisten none" "permittty no"; do
  printf '%s\n' "$eff" | grep -qxF "$kv" || { mv /etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf "$OPS/55-refuse.conf"; echo "sshd -T $L : « $kv » absent : drop-in retiré"; exit 1; }; done
echo "sshd -T $L conforme (clé dédiée, commande forcée, transferts fermés)"
EOS
ssh -F none -o BatchMode=yes "root@$AG2" sleep 90 & HOLD=$!; sleep 2
RC <<'EOS'
set -euo pipefail; systemctl reload ssh; systemctl is-active ssh
EOS
RC <<<'true' && echo "root@AG2 OK après reload" || { echo "ALERTE : root@AG2 KO après reload — session tenue (PID $HOLD) : retirer le drop-in 55-" >&2; wait "$HOLD"; exit 2; }
kill "$HOLD" 2>/dev/null || true
# 6. sudoers : arrêt de cette VM seulement.
RC "$LOGIN" "$OPS" <<'EOS'
set -euo pipefail; L=$1; OPS=$2; F="$OPS/ameesh-vm-operator.sudoers"
printf '%s\n' '# #9721 : arrêt de cette VM seulement' "$L ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff --no-block" > "$F"
visudo -cf "$F"; install -m 440 -o root -g root "$F" /etc/sudoers.d/ameesh-vm-operator; visudo -c >/dev/null
sudo -l -U "$L" | grep -F '(root) NOPASSWD: /usr/bin/systemctl poweroff --no-block'
EOS
# 7. Cartes root. Connexion DB = rôle vm_probe EXISTANT (dbname/schéma d'AG3, hôte 10.78.0.10:5432). AUCUN passfile ici :
#    emplacement /var/lib/ameesh-vm-remote/vm_probe.pgpass laissé à l'exécutant (partie passfile-de-ag3).
RC "$LOGIN" "$HOTE" "$PROBE" "$SCHEMA" "$DSN" <<'EOS'
set -euo pipefail; L=$1; HOTE=$2; PROBE=$3; SCHEMA=$4; DSN=$5; E=/etc/ameesh-vm-adapter
install -d -m 755 -o root -g root "$E"
python3 -I - "$E" "$HOTE" "$PROBE" "$(id -u ameesh)" "$SCHEMA" "$DSN" <<'PY'
import json, os, sys
e, hote, probe, uid, schema, dsn = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5], sys.argv[6]
assert 'password' not in dsn.lower()
venv = '/home/ameesh/.local/share/ameesh/venv'
check = lambda k: ['/usr/bin/python3', '-I', '/opt/ameesh-vm-adapter/checks/health.py', k]
docs = {
 'remote.json': (0o640, {'host': hote, 'probe_agent': probe,
     'ameesh_config': e + '/remote-database.json', 'state_dir': '/var/lib/ameesh-vm-remote',
     'fresh_seconds': 60, 'reconcile_deadline_s': 900,
     'checks': {k: check(k) for k in ('version-mode', 'doctor')}}),
 'remote-database.json': (0o640, {'host': hote, 'schema': schema, 'dsn': dsn}),
 'health-reader.json': (0o640, {'receipt': '/var/lib/ameesh-vm-health/health.json',
     'producer_uid': uid, 'period_s': 60, 'venv': venv}),
 # #8069 : plus de clé `units` (le producteur lit le gestionnaire utilisateur).
 'health-producer.json': (0o644, {'venv': venv, 'verifier': '/opt/ameesh-vm-adapter/checks/venv-processus.py',
     'environment_file': '/home/ameesh/.config/ameesh/env', 'receipt': '/var/lib/ameesh-vm-health/health.json'}),
}
for name, (mode, value) in docs.items():
    fd = os.open(os.path.join(e, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, 'w') as f:
        json.dump(value, f, indent=2, sort_keys=True); f.write('\n')
print('cartes écrites :', ', '.join(docs))
PY
chown root:"$L" "$E/remote.json" "$E/remote-database.json" "$E/health-reader.json"; chmod 640 "$E/remote.json" "$E/remote-database.json" "$E/health-reader.json"
chown root:root "$E/health-producer.json"; chmod 644 "$E/health-producer.json"
stat -c '%a %U:%G %n' "$E"/*
EOS
# 8. ACL de traversée --x (décision #200777 O1 reprise d'AG3) ; reçu avant/après pour le retour borné.
RC "$LOGIN" "$OPS" <<'EOS'
set -euo pipefail; umask 077; L=$1; OPS=$2; B=/home/ameesh
P="$B $B/.local $B/.local/share $B/.local/share/ameesh"
stat -c '%a %U:%G %n' $P > "$OPS/acl-parents.mode.avant"
if ! command -v setfacl >/dev/null; then DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends acl >/dev/null; echo acl > "$OPS/paquet-acl-pose"; fi
getfacl -p $P > "$OPS/acl-parents.avant"
for d in $P; do setfacl -m "u:$L:--x" "$d"; done
for d in $P; do getfacl -p "$d" | grep -qx "user:$L:--x" || { echo "ACL absente sur $d"; exit 1; }
  ! getfacl -p "$d" | grep -q '^default:' || { echo "ACL par défaut sur $d"; exit 1; }; done
getfacl -p $P > "$OPS/acl-parents.apres"; chmod 600 "$OPS"/acl-parents.*
if runuser -u "$L" -- ls /home/ameesh >/dev/null 2>&1; then echo "vm-operator LISTE /home/ameesh"; exit 1; fi
runuser -u "$L" -- /home/ameesh/.local/share/ameesh/venv-courant/bin/python -I -c 'import sys; print("python de venv-courant exécuté :", sys.prefix)'
EOS
# 9. Unités utilisateur d'ameesh (modèles de M), minuteur activé ; reçu frais attendu sous 70 s.
RC "$M" <<'EOS'
set -euo pipefail; SHA=$1; U=/home/ameesh/.config/systemd/user; S=/opt/ameesh-vm-adapter/src-${SHA:0:12}/deploy/vm-adapter/remote/checks
install -d -m 755 -o ameesh -g ameesh "$U"
for f in ameesh-vm-health.service ameesh-vm-health.timer; do install -m 644 -o ameesh -g ameesh "$S/$f" "$U/$f"; done
systemctl --user -M ameesh@ daemon-reload; systemctl --user -M ameesh@ enable --now ameesh-vm-health.timer
sleep 70; stat -c '%a %U:%G %y %n' /var/lib/ameesh-vm-health/health.json
EOS
echo "pose AG2 faite ($OPS). TS=$TS"
echo "Suite : passfile-de-ag3 $TS (exécutant), puis sudo $0 --apply bg, puis tests-AG2-vm-operator.sh."
;;
# ---------------------------------------------------------------------------------------------------
passfile-de-ag3)
# EMPLACEMENT LAISSÉ À L'EXÉCUTANT. Le rédacteur n'a ni lu ni copié la valeur. Le secret de vm_probe est
# unique (un rôle, un mot de passe) : AG2 reçoit le passfile d'AG3 dont SEULS les champs hôte:port de la
# ligne vm_probe sont réécrits en 10.78.0.10:5432 (DSN d'AG2, mesh-design #238008) ; le rôle ne change pas.
# Flux root@AG3 -> (tube ssh de BG, jamais écrit sur le disque de BG, jamais affiché) -> root@AG2.
# Contrôle SUR AG2 : exactement une ligne vm_probe, et empreinte des champs 3+ (base:rôle:secret) identique
# avant/après réécriture (l'empreinte voyage en 1re ligne du flux, jamais en argument).
TS=${1:?TS de la partie ag2}; OPS=/root/ameesh-operator-9721-AG2-$TS
if [ $APPLY = 0 ]; then
  R3 <<'EOS' || stop "passfile AG3 absent, droits inattendus ou pas exactement une ligne vm_probe"
F=/var/lib/ameesh-vm-remote/vm_probe.pgpass
[ "$(stat -c '%a %U:%G' $F)" = "600 vm-operator:vm-operator" ] && [ "$(grep -c '^[^:]*:[^:]*:[^:]*:vm_probe:' $F)" = 1 ] \
  && echo "AG3 : passfile 0600 vm-operator, une ligne vm_probe, hôte:port = $(cut -d: -f1-2 $F | head -1) (valeur non lue)"
EOS
  RC "$OPS" <<'EOS' || stop "AG2 pas prêt pour le passfile"
[ -d "$1" ] && [ "$(stat -c '%a %U' /var/lib/ameesh-vm-remote)" = "700 vm-operator" ] && [ ! -e /var/lib/ameesh-vm-remote/vm_probe.pgpass ] && echo "AG2 : emplacement libre"
EOS
  echo "(à blanc, aucune copie)"; exit 0
fi
{ R3 <<<'F=/var/lib/ameesh-vm-remote/vm_probe.pgpass; grep "^[^:]*:[^:]*:[^:]*:vm_probe:" $F | cut -d: -f3- | sha256sum | cut -c1-64; grep "^[^:]*:[^:]*:[^:]*:vm_probe:" $F'; } \
 | ssh -F none -o BatchMode=yes "root@$AG2" "set -euo pipefail; umask 077; read -r H; [[ \$H =~ ^[0-9a-f]{64}\$ ]] || exit 1; \
   T=\$(mktemp /var/lib/ameesh-vm-remote/.pg.XXXXXX); sed -E 's/^[^:]*:[^:]*:/$DB_HOST:$DB_PORT:/' > \"\$T\"; \
   [ \"\$(grep -c . \"\$T\")\" = 1 ] && [ \"\$(cut -d: -f3- \"\$T\" | sha256sum | cut -c1-64)\" = \"\$H\" ] && grep -q '^$DB_HOST:$DB_PORT:[^:]*:vm_probe:' \"\$T\" \
     || { shred -u \"\$T\"; echo 'copie non conforme : détruite'; exit 1; }; \
   chown vm-operator:vm-operator \"\$T\"; chmod 600 \"\$T\"; mv -T \"\$T\" /var/lib/ameesh-vm-remote/vm_probe.pgpass; \
   touch $OPS/passfile-pose; stat -c '%a %U:%G %n' /var/lib/ameesh-vm-remote/vm_probe.pgpass" || stop "copie du passfile refusée"
echo "passfile posé sur AG2 pour $DB_HOST:$DB_PORT (valeur jamais affichée ni écrite sur BG)"
;;
bg)       # ROOT sur BG, temps 1 (B1-B3 partie AG2) — v3.11 : partie annoncée depuis v1 mais jamais écrite (constat jour J).
# v4 : garde hook lue sous agent (le canon appartient à agent ; git refuse un dépôt d'un autre propriétaire sous root).
[ "$(id -u)" = 0 ] && { runuser -u agent -- env SHA_GARDE_9721="${SHA_GARDE_9721:-}" HOME=/home/agent "$ICI/pose-AG2-vm-operator.sh" garde-hook || stop "garde hook (#242606) : carte d'AG2 avec lifecycle_hook"; }
# Pose la clé ag2, known_hosts_ag2 et la cible (sonde = $PROBE). #9721 : la partie hub de BG (clé vm-veille, known_hosts_hub)
# EXISTE déjà (bg-hub de #8554) et sert aussi AG2 : elle n'est ni reposée ni modifiée ; son absence = STOP.
# Reçus /root/ameesh-operator-9721-BG-$TS (enrollment.sha256), attendus par retour-AG2-vm-operator.sh bg <TS>.
[ "$(id -u)" = 0 ] || stop "partie bg : root BG requis"
U=agent; KH_AGENT=/home/agent/.ssh/known_hosts; CIBLE_SRC="$(dirname "$0")/cible-ameesh-agents-2.json"
python3 -I -c "import json,sys; sys.exit('$HOTE' in json.load(open('$E/enrollment.json'))['targets'])" || stop "$HOTE déjà inscrit"
for f in "$E/ssh/ag2_vm-operator.key" "$E/ssh/known_hosts_ag2" "$E/cibles/$HOTE.json"; do [ ! -e "$f" ] || stop "déjà présent : $f"; done
for f in "$CLE_HUB_BG" "$E/ssh/known_hosts_hub"; do [ "$(stat -c '%U %a' "$f" 2>/dev/null)" = "agent 600" ] || stop "pièce hub partagée (#8554) absente ou altérée : $f"; done
python3 -I -c "import json,sys; e=json.load(open('$E/enrollment.json')); sys.exit(0 if sorted(e['targets'])==['ameesh-agents-1','ameesh-agents-3'] else 1)" || stop "targets ≠ [AG1, AG3]"
CIB=$(cible_rendue) || stop "cible non rendue (sonde)"
[ -f "$CLE" ] && [ "$(stat -c '%U %a' "$CLE")" = "$U 600" ] || stop "clé source absente ou mal protégée : $CLE"
[ "$(cd "$(dirname "$0")" && grep ' cible-ameesh-agents-2.json$' SHA256SUMS | sha256sum -c --quiet - && echo ok)" = ok ] || stop "cible non conforme à SHA256SUMS"
KH1=$(ssh-keygen -F "$AG2" -f "$KH_AGENT" | grep -v '^#' | grep ' ssh-ed25519 ') || stop "aucune entrée ed25519 de confiance d'agent pour $AG2"
if [ $APPLY = 0 ]; then
  echo "(à blanc) poserait : $E/ssh/ag2_vm-operator.key (cmp puis shred de la source), known_hosts_ag2 ($(printf '%s\n' "$KH1" | ssh-keygen -lf - | awk '{print $2}')), cibles/$HOTE.json (agent 0600) ; sonde $PROBE ; partie hub : déjà posée (#8554)"; exit 0; fi
TS=$(date -u +%Y%m%dT%H%M%SZ)-$$; RB=/root/ameesh-operator-9721-BG-$TS; install -d -m 700 "$RB"; sha256sum "$E/enrollment.json" > "$RB/enrollment.sha256"
install -m 600 -o $U -g $U "$CLE" "$E/ssh/ag2_vm-operator.key"; cmp -s "$CLE" "$E/ssh/ag2_vm-operator.key" || stop "copie de la clé ag2 différente"; shred -u "$CLE"
printf '%s\n' "$KH1" > "$RB/known_hosts_ag2"; install -m 600 -o $U -g $U "$RB/known_hosts_ag2" "$E/ssh/known_hosts_ag2"
printf '%s\n' "$CIB" > "$RB/cible.json"; install -m 600 -o $U -g $U "$RB/cible.json" "$E/cibles/$HOTE.json"; cmp -s "$RB/cible.json" "$E/cibles/$HOTE.json" || stop "cible copiée différente"
cmp -s <(sha256sum "$E/enrollment.json") "$RB/enrollment.sha256" || stop "enrollment.json modifié pendant la pose"
stat -c '%a %U:%G %n' "$E"/ssh/* "$E"/cibles/*
echo "pose BG (temps 1) faite ($RB). TS=$TS — enrollment.json inchangé, $HOTE NON inscrit."
;;
releve-hub)   # E3/E9/E14 : lecture seule sur le hub (route root de la décision), jamais d'effet.
RH "$MV" "$VLOGIN" "$REGLE_SQL" <<'EOS'
set -u; MV=$1; L=$2; REGLE_SQL=$3; P() { runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -c "$1" 2>&1; }
echo "== hub : $(hostname) ; wg0 $(ip -4 -o addr show wg0 2>/dev/null | awk '{print $4}') ; privé $(ip -4 -o addr | awk '/10\.78\./{print $4}' | tr '\n' ' ')"
SSN=$(P 'show synchronous_standby_names'); ATT='ANY 1 ("ameesh-agents-1", "ameesh-agents-2")'
echo "== E3 primaire : in_recovery=$(P 'select pg_is_in_recovery()') ; synchronous_standby_names=« $SSN » ; synchronous_commit=$(P 'show synchronous_commit')"
[ "$SSN" = "$ATT" ] && echo "   R4 OK : liste = valeur attendue (lib.sh #8027)" || echo "   R4 ÉCART (STOP + note au lot) : attendu « $ATT »"
echo "   application_name en flux : $(P "select string_agg(application_name||'='||sync_state, ' ' order by 1) from pg_stat_replication")"
echo "   pg_stat_replication (nom|adresse|état|sync|write_lag|flush_lag|replay_lag|retard_octets) :"
P "select application_name, client_addr, state, sync_state, coalesce(write_lag::text,'-'), coalesce(flush_lag::text,'-'), coalesce(replay_lag::text,'-'), pg_wal_lsn_diff(pg_current_wal_flush_lsn(), replay_lsn) from pg_stat_replication order by 1" | sed 's/^/     /'
echo "   slots : $(P "select string_agg(slot_name||':'||active, ' ') from pg_replication_slots")"
echo "== E3 mode veille : $(stat -c '%a %U:%G %n' "$MV" 2>&1) ; état : $("$MV" etat 2>&1 | tr '\n' ' ')"
d=$(ls -1t /home/ameesh/sauvegardes/ameesh-*.dump 2>/dev/null | head -1); echo "   dernière sauvegarde : ${d:-AUCUNE} ($( [ -n "$d" ] && echo $(( ($(date +%s) - $(stat -c %Y "$d")) / 3600 )) h))" ; echo "   minuteur : $(systemctl is-active ameesh-sauvegarde.timer 2>&1)"
echo "   conf.d : $(ls /etc/postgresql/17/main/conf.d/ 2>&1 | tr '\n' ' ') ; Patroni : $(systemctl is-active patroni 2>&1)"
echo "== E9 écoute :5432/:6432 : $(ss -ltnpH '( sport = :5432 or sport = :6432 )' 2>/dev/null | awk '{print $4, $6}' | tr '\n' ' ')"
echo "   PgBouncer sur le hub : $(systemctl list-units --all --no-legend '*pgbouncer*' 2>/dev/null | awk '{print $1,$3}' | tr '\n' ' ') $(pgrep -a pgbouncer | head -3 | tr '\n' ' ')"
EFF=$(P "$REGLE_SQL"); echo "   R2 règle effective vm_probe@ameesh ← 10.78.0.12 (n°|fichier|ligne|type|adresse|auth|sûr) : ${EFF:-AUCUNE}"
case "$EFF" in
  *'|hostssl|'*'|scram-sha-256|t') echo "   R2 : première règle = hostssl SCRAM → PAS de H6";;
  *'|host|'*'|scram-sha-256|t') echo "   R2 : première règle = host SCRAM → PAS de H6 ; SSL non imposé côté serveur (DSN sslmode=require) : le refus sans SSL de « tests ag2 » sera une NOTE, pas un échec (impl-03 B2)";;
  '') echo "   R2 : aucune règle ne laisse passer vm_probe → H6(b) requis (partie hub-pg-hba)";;
  *'|reject|'*|*'|t') echo "   R2 : première règle ≠ SCRAM ($EFF) → H6(b) requis, inséré AVANT elle (partie hub-pg-hba)";;
  *) echo "   R2 : correspondance non décidable ($EFF) → STOP, lecture humaine, note au lot";;
esac
echo "   mode-veille.sh connaît --pour (#8557) : $(grep -q -- '--pour' "$MV" && echo oui || echo NON) ; /opt/ameesh/src : $(git -C /opt/ameesh/src log -1 --format='%h %cs' 2>/dev/null)"
echo "   pg_hba (lignes vm_probe / 10.78 / all, sans secret) :"; grep -nE 'vm_probe|10\.78\.|^[^#]*[[:space:]]all[[:space:]]+all' /etc/postgresql/17/main/pg_hba.conf 2>/dev/null | sed 's/^/     /'
echo "   rôle vm_probe : $(P "select rolname||' login='||rolcanlogin||' scram='||(rolpassword like 'SCRAM-SHA-256\$%') from pg_authid where rolname='vm_probe'")"
echo "== E14 sshd : compte $L : $(getent passwd "$L" || echo absent) ; drop-ins : $(ls /etc/ssh/sshd_config.d/ | tr '\n' ' ')"
echo "   sshd -T $L : akf=$(sshd -T -C user=$L,host=localhost,addr=127.0.0.1 2>/dev/null | awk '$1=="authorizedkeysfile"{$1="";print}') force=$(sshd -T -C user=$L,host=localhost,addr=127.0.0.1 2>/dev/null | awk '$1=="forcecommand"{$1="";print}') pue=$(sshd -T | awk '$1=="permituserenvironment"{print $2}')"
echo "   écoute ssh : $(sshd -T | awk '$1=="listenaddress"{print $2}' | tr '\n' ' ') ; clé d'hôte ed25519 : $(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub | awk '{print $2}')"
echo "== E17 pose hub d'AG1 (doit EXISTER, sera étendue à ameesh-agents-2 par hub-ag2) :"
for f in /usr/local/sbin/ameesh-mode-veille /usr/local/sbin/ameesh-mode-veille-ssh /etc/sudoers.d/ameesh-vm-veille /etc/ssh/authorized_keys/$L /etc/ssh/sshd_config.d/55-ameesh-vm-veille.conf; do
  [ -e "$f" ] && echo "   $(sha256sum "$f" | cut -c1-16) $(stat -c '%a %U:%G' "$f") $f" || echo "   ABSENT (écart : pose hub AG1 attendue) : $f"; done
echo "   noms acceptés par l'enveloppeur : $(grep -oE 'ameesh-agents-[0-9]+' /usr/local/sbin/ameesh-mode-veille 2>/dev/null | sort -u | tr '\n' ' ')"
echo "   sortir passe --pour : $(grep -E 'sortir' /usr/local/sbin/ameesh-mode-veille 2>/dev/null | grep -q -- '--pour' && echo oui || echo NON) (attendu oui depuis #8554 v3.17)"
echo "   sudoers : $(grep -v '^#' /etc/sudoers.d/ameesh-vm-veille 2>/dev/null | tr -s ' ')"
echo "   noeuds.conf : $(grep -E '^ameesh-agents-2[[:space:]]' /opt/ameesh/src/deploy/serveur/replication/noeuds.conf 2>/dev/null | tr -s ' ')"
echo "   marques de partantes / dettes : $("$MV" etat 2>&1 | grep -iE 'marque|partante|dette' | tr '\n' ' ')"
echo "   AMEESH_REPLICATION_NOM=manaty-mesh-1 dans l'enveloppeur (#8554 v3.16) : $(grep -q 'AMEESH_REPLICATION_NOM=manaty-mesh-1' /usr/local/sbin/ameesh-mode-veille 2>/dev/null && echo oui || echo NON)"
echo "(relevé hub seul, aucun effet)"
EOS
;;
# ---------------------------------------------------------------------------------------------------
hub-ag2)  # Gestes root HUB H7-H9 : EXTENSION de la pose hub d'AG1 (#8554 v3.17) à ameesh-agents-2. Aucun compte, aucune clé
          # nouvelle. Les trois fichiers sont réécrits en entier (forme README v1.84.0 « un enveloppeur par réplique »,
          # ici une liste fermée de deux noms) ; l'ancien contenu est gardé en reçu pour le retour (retour hub-ag2).
garde_sans_hook || stop "garde hook (#242606) : carte d'AG2 avec lifecycle_hook"
RH "$MV" "$VLOGIN" "${SHA_8557:?SHA_8557 (commit de #8557 : entrer|sortir --pour)}" <<'EOS' || stop "préalables hub"
set -euo pipefail; MV=$1; L=$2; SHA_8557=$3
[ "$(runuser -u postgres -- psql -XAt -c 'select pg_is_in_recovery()')" = f ] || { echo "ce nœud n'est pas primaire : STOP (jamais #7314)"; exit 1; }
[ "$(stat -c '%F %U' "$MV")" = "regular file root" ] && [ $(( 0$(stat -c '%a' "$MV") & 022 )) -eq 0 ] || { echo "$MV absent ou inscriptible"; exit 1; }
"$MV" etat | grep -qx 'mode=actif' || { echo "mode veille non « actif » : aucune extension pendant une veille"; exit 1; }
# Preuve de VERSION (repris de #8554 v3.17b, avis cx2) : le fichier exécuté est celui du dépôt, qui contient #8557.
[ "$(readlink -f "$MV")" = /opt/ameesh/src/deploy/serveur/replication/mode-veille.sh ] || { echo "$MV n'est pas le fichier du dépôt"; exit 1; }
git -C /opt/ameesh/src merge-base --is-ancestor "$SHA_8557" HEAD || { echo "/opt/ameesh/src ne contient pas #8557"; exit 1; }
git -C /opt/ameesh/src diff --quiet HEAD -- deploy/serveur/replication/mode-veille.sh || { echo "mode-veille.sh modifié localement"; exit 1; }
# L'enveloppeur vivant doit être celui de #8554 v3.17 (NOM du hub + sortir --pour ameesh-agents-1) : sinon STOP (pose AG1 à finir d'abord).
grep -q 'AMEESH_REPLICATION_NOM=manaty-mesh-1' /usr/local/sbin/ameesh-mode-veille || { echo "enveloppeur sans v3.16 (AMEESH_REPLICATION_NOM)"; exit 1; }
grep -q -- 'sortir --pour ameesh-agents-1' /usr/local/sbin/ameesh-mode-veille || { echo "enveloppeur sans v3.17 (sortir --pour)"; exit 1; }
grep -qE '^ameesh-agents-2[[:space:]]+10\.78\.0\.12[[:space:]]+standby[[:space:]]+oui' /opt/ameesh/src/deploy/serveur/replication/noeuds.conf || { echo "ameesh-agents-2 n'est pas candidate synchrone dans noeuds.conf"; exit 1; }
getent passwd "$L" >/dev/null || { echo "compte $L absent : la pose hub d'AG1 n'est pas en place"; exit 1; }
for f in /usr/local/sbin/ameesh-mode-veille /usr/local/sbin/ameesh-mode-veille-ssh /etc/sudoers.d/ameesh-vm-veille "/etc/ssh/authorized_keys/$L" /etc/ssh/sshd_config.d/55-ameesh-vm-veille.conf; do
  [ -f "$f" ] && [ ! -L "$f" ] || { echo "absent ou lien : $f"; exit 1; }; done
! grep -q 'ameesh-agents-2' /usr/local/sbin/ameesh-mode-veille /usr/local/sbin/ameesh-mode-veille-ssh /etc/sudoers.d/ameesh-vm-veille || { echo "ameesh-agents-2 déjà accepté : extension déjà faite ?"; exit 1; }
sshd -t; command -v visudo >/dev/null
echo "préalables hub-ag2 OK"
EOS
[ $APPLY = 1 ] || { echo "(à blanc : aucun effet sur le hub)"; exit 0; }
TS=$(date -u +%Y%m%dT%H%M%SZ); OPSH=/root/ameesh-operator-9721-HUB-$TS
RH "$MV" "$VLOGIN" "$OPSH" <<'EOS'
set -euo pipefail; MV=$1; L=$2; OPS=$3; umask 077; install -d -m 700 "$OPS"
install -d -m 700 "$OPS/avant"; cp -p /usr/local/sbin/ameesh-mode-veille /usr/local/sbin/ameesh-mode-veille-ssh /etc/sudoers.d/ameesh-vm-veille "$OPS/avant/"
sha256sum /usr/local/sbin/ameesh-mode-veille /usr/local/sbin/ameesh-mode-veille-ssh /etc/sudoers.d/ameesh-vm-veille > "$OPS/avant.sha256"
# H7 enveloppeur : liste FERMÉE de deux répliques ; entrer ET sortir passent --pour <nom> (README v1.84.0, #8557) ;
# attentes sous standby_timeout_s = 90 ; le verrou du hub sérialise les deux répliques (refus immédiat si tenu).
cat > "$OPS/ameesh-mode-veille" <<SH
#!/bin/bash
# #8554 + #9721 : argv exacts « entrer|sortir ameesh-agents-1 » et « entrer|sortir ameesh-agents-2 » seulement.
set -euo pipefail
[ \$# -eq 2 ] || exit 2
case \$1 in entrer | sortir) ;; *) exit 2 ;; esac
case \$2 in ameesh-agents-1 | ameesh-agents-2) ;; *) exit 2 ;; esac
export AMEESH_REPLICATION_ATTENTE_TOURS=40 AMEESH_REPLICATION_ATTENTE_REVEIL=40 AMEESH_REPLICATION_NOM=manaty-mesh-1  # #8554 v3.16
exec $MV "\$1" --pour "\$2" --raison "vm-adapter #8029 #8554 #9721"
SH
# H8 répartiteur de la clé forcée : quatre argv exacts
cat > "$OPS/ameesh-mode-veille-ssh" <<'SH'
#!/bin/bash
# #8554 + #9721 : commande forcée de vm-veille ; aucun autre mot, aucun shell.
set -euo pipefail
case ${SSH_ORIGINAL_COMMAND:-} in
  "entrer ameesh-agents-1"|"sortir ameesh-agents-1"|"entrer ameesh-agents-2"|"sortir ameesh-agents-2")
    exec /usr/bin/sudo -n /usr/local/sbin/ameesh-mode-veille $SSH_ORIGINAL_COMMAND ;;
  *) echo "refus" >&2; exit 1 ;;
esac
SH
for f in ameesh-mode-veille ameesh-mode-veille-ssh; do bash -n "$OPS/$f"; done
# mesh-design #242566 (2) : l'enveloppeur ne passe JAMAIS --sans-sauvegarde (la garde de sauvegarde < 26 h de mode-veille
# reste entière) ; tout argument en plus est refusé (rc 2) AVANT mode-veille : la veille n'est pas posée, l'adaptateur
# n'arrête pas la VM (échec de standby_enter_argv = attente, README vm-adapter).
! grep -q -- 'sans-sauvegarde' "$OPS/ameesh-mode-veille" "$OPS/ameesh-mode-veille-ssh" || { echo "enveloppeur porte --sans-sauvegarde : refus"; exit 1; }
# H9 sudoers : quatre argv exacts
F="$OPS/ameesh-vm-veille.sudoers.neuf"
printf '%s\n' '# #8554 + #9721 : mode veille de la base, quatre argv seulement' \
  "$L ALL=(root) NOPASSWD:NOSETENV: /usr/local/sbin/ameesh-mode-veille entrer ameesh-agents-1, /usr/local/sbin/ameesh-mode-veille sortir ameesh-agents-1, /usr/local/sbin/ameesh-mode-veille entrer ameesh-agents-2, /usr/local/sbin/ameesh-mode-veille sortir ameesh-agents-2" > "$F"
visudo -cf "$F"
# Pose : sudoers d'abord (sur-ensemble de l'ancien), puis enveloppeur, puis répartiteur ; chaque install est atomique.
install -m 440 -o root -g root "$F" /etc/sudoers.d/ameesh-vm-veille; visudo -c >/dev/null
for f in ameesh-mode-veille ameesh-mode-veille-ssh; do install -m 755 -o root -g root "$OPS/$f" /usr/local/sbin/$f; done
sudo -l -U "$L" | grep -c 'ameesh-mode-veille' >/dev/null
# Contrôles sans effet : noms hors liste refusés par l'enveloppeur (rc 2) AVANT tout appel à mode-veille.
for a in "entrer ameesh-agents-3" "sortir manaty-mesh-1" "etat x" "entrer" "entrer ameesh-agents-2 --sans-sauvegarde" "entrer ameesh-agents-1 --sans-sauvegarde" "sortir ameesh-agents-2 --sans-sauvegarde"; do
  rc=0; /usr/local/sbin/ameesh-mode-veille $a >/dev/null 2>&1 || rc=$?; [ $rc = 2 ] || { echo "enveloppeur accepte « $a » (rc $rc) : retour aux fichiers d'avant"; install -m 440 -o root -g root "$OPS/avant/ameesh-vm-veille" /etc/sudoers.d/ameesh-vm-veille; for g in ameesh-mode-veille ameesh-mode-veille-ssh; do install -m 755 -o root -g root "$OPS/avant/$g" /usr/local/sbin/$g; done; exit 1; }; done
echo "hub-ag2 posé (reçus $OPS) ; aucun reload sshd nécessaire (authorized_keys et drop-in inchangés)"
EOS
echo "TS_HUB_AG2=$TS"
;;
# ---------------------------------------------------------------------------------------------------
hub-pg-hba)   # H6(b) CONDITIONNEL (#238024) : seulement si la règle EFFECTIVE pour vm_probe@ameesh ← 10.78.0.12
              # n'est pas SCRAM. Ajoute « hostssl ameesh vm_probe 10.78.0.12/32 scram-sha-256 » AVANT la première
              # règle concurrente (PostgreSQL applique la première qui correspond ; avis cx2 v3), puis reload.
              # pg_hba_file_rules décrit le FICHIER, pas ce qui est chargé (avis cx2 v3.2) : la preuve est
              # (a) pg_conf_load_time avancé après le reload, puis (b) une connexion réelle de vm_probe depuis AG2,
              # SSL, identité scram-sha-256:vm_probe. Sinon restauration + reload. Préalable : passfile AG2 posé (G8).
RC <<<'test -s /var/lib/ameesh-vm-remote/vm_probe.pgpass' || stop "passfile AG2 absent : passfile-de-ag3 d'abord (G8)"
# Codes de retour capturés hors errexit (avis cx2 v3.3). Avant H6, seuls deux résultats sont admis :
# un refus pg_hba de PostgreSQL (cas attendu), ou une connexion acceptée par une autre méthode/sans SSL.
# Toute autre erreur (ssh, délai, mot de passe, serveur absent) = STOP, rien posé.
rc=0; AVANT=$(preuve_ag2) || rc=$?; echo "connexion AG2 avant H6 (rc $rc) : $AVANT"
[ "$AVANT" != 'scram-sha-256:vm_probe|t' ] || stop "vm_probe passe déjà en SCRAM/SSL : H6 inutile"
case "$AVANT" in
  *'no pg_hba.conf entry for host "10.78.0.12", user "vm_probe"'*|*'pg_hba.conf rejects connection for host "10.78.0.12", user "vm_probe"'*) ;;
  *:vm_probe'|'[tf]) [ $rc = 0 ] || stop "résultat incohérent (rc $rc)";;
  *) stop "connexion AG2 en échec hors pg_hba : transport/authentification à lever d'abord";;
esac
RH "$REGLE_SQL" <<'EOS' || stop "H6 non applicable ou préalable faux"
set -euo pipefail; REGLE_SQL=$1; HBA=/etc/postgresql/17/main/pg_hba.conf
P() { runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -c "$1"; }
[ "$(P 'select pg_is_in_recovery()')" = f ] || { echo "non primaire"; exit 1; }
[ "$(P 'show hba_file')" = "$HBA" ] || { echo "hba_file ≠ $HBA"; exit 1; }
! grep -qE '^[[:space:]]*hostssl[[:space:]]+ameesh[[:space:]]+vm_probe[[:space:]]+10\.78\.0\.12/32' $HBA || { echo "ligne vm_probe déjà présente"; exit 1; }
EFF=$(P "$REGLE_SQL"); echo "règle effective (fichier) : ${EFF:-AUCUNE}"
case "$EFF" in
  *'|scram-sha-256|t') echo "première règle = SCRAM : H6 inutile"; exit 1;;
  ''|*'|t') ;;
  *) echo "correspondance non décidable : lecture humaine"; exit 1;;
esac
[ -z "$EFF" ] || [ "$(echo "$EFF" | cut -d'|' -f2)" = "$HBA" ] || { echo "règle concurrente dans un fichier inclus : hors périmètre H6"; exit 1; }
echo "H6 applicable (insertion avant la ligne $(echo "$EFF" | cut -d'|' -f3), ou en fin si aucune règle)"
EOS
[ $APPLY = 1 ] || { echo "(à blanc : aucun effet)"; exit 0; }
TS=$(date -u +%Y%m%dT%H%M%SZ); OPS=/root/ameesh-operator-9721-HBA-$TS
RH "$OPS" "$REGLE_SQL" <<'EOS' || stop "H6 non posé (voir ci-dessus)"
set -euo pipefail; OPS=$1; REGLE_SQL=$2; HBA=/etc/postgresql/17/main/pg_hba.conf; umask 077; install -d -m 700 "$OPS"
P() { runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -c "$1"; }
recharge() { local t0; t0=$(P 'select pg_conf_load_time()'); pg_ctlcluster 17 main reload   # signal TRAITÉ ?
  for i in $(seq 20); do [ "$(P "select pg_conf_load_time() > '$t0'::timestamptz")" = t ] && return 0; sleep 1; done
  echo "reload NON traité en 20 s"; return 1; }
C='# #9721 H6(b) : vm_probe depuis AG2 seulement (adaptateur VM)'; R='hostssl ameesh vm_probe 10.78.0.12/32 scram-sha-256'
cp -p "$HBA" "$OPS/pg_hba.conf.avant"
EFF=$(P "$REGLE_SQL"); N=$(echo "$EFF" | cut -s -d'|' -f3)
if [ -n "$N" ]; then awk -v n="$N" -v c="$C" -v r="$R" 'NR==n{print c; print r} {print}' "$OPS/pg_hba.conf.avant" > "$OPS/pg_hba.conf.neuf"
else { cat "$OPS/pg_hba.conf.avant"; printf '%s\n' "$C" "$R"; } > "$OPS/pg_hba.conf.neuf"; fi
cat "$OPS/pg_hba.conf.neuf" > "$HBA"
[ "$(P 'select count(*) from pg_hba_file_rules where error is not null')" = 0 ] || { cp -p "$OPS/pg_hba.conf.avant" "$HBA"; echo "pg_hba invalide : restauré, rien rechargé"; exit 1; }
restaure() { cp -p "$OPS/pg_hba.conf.avant" "$HBA"; recharge || true; echo "$1 : pg_hba restauré et rechargé"; exit 1; }
recharge || restaure "reload non prouvé"
APRES=$(P "$REGLE_SQL"); echo "règle effective (fichier) après : $APRES"
case "$APRES" in *"|$HBA|"*'|hostssl|10.78.0.12|scram-sha-256|t') ;; *) restaure "la règle du fichier n'est pas H6";; esac
echo "rechargé (pg_conf_load_time avancé)"
EOS
# Tout échec après pose (refus, transport, délai) passe par la restauration : jamais de sortie errexit ici.
rc=0; APRES=$(preuve_ag2) || rc=$?; echo "connexion AG2 après H6 (rc $rc) : $APRES"
if [ $rc != 0 ] || [ "$APRES" != 'scram-sha-256:vm_probe|t' ]; then
  if RH "$OPS" <<'EOS'
set -euo pipefail; OPS=$1; HBA=/etc/postgresql/17/main/pg_hba.conf
P() { runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -c "$1"; }
recharge() { local t0; t0=$(P 'select pg_conf_load_time()'); pg_ctlcluster 17 main reload   # signal TRAITÉ ?
  for i in $(seq 20); do [ "$(P "select pg_conf_load_time() > '$t0'::timestamptz")" = t ] && return 0; sleep 1; done
  echo "reload NON traité en 20 s"; return 1; }
cp -p "$OPS/pg_hba.conf.avant" "$HBA"; recharge; echo "pg_hba restauré et rechargé"
EOS
  then stop "connexion réelle KO après H6 : restauré"
  else stop "ALERTE : connexion KO après H6 ET restauration en échec ($OPS) : lecture humaine immédiate"; fi
fi
echo "H6 posé et prouvé par connexion réelle (reçu $OPS ; retour : retour-AG2-vm-operator.sh hub-pg-hba $TS)"
;;
# ---------------------------------------------------------------------------------------------------
uuid)     # UUID serveur/projet et zone d'AG2 lus dans les MÉTADONNÉES de la VM (root AG2, lecture, aucun secret cloud) ;
          # alternative : API Scaleway avec scaleway.json en root BG (décision). Jamais affichés ; entree.json 0600 agent.
[ "$(id -un)" = agent ] || stop "partie uuid : sous agent"
[ ! -e "$OPDIR/entree.json" ] || stop "$OPDIR/entree.json existe déjà"
META=$(RC <<'EOS'
curl -fsS --max-time 5 'http://169.254.42.42/conf?format=json'
EOS
) || stop "métadonnées AG2 illisibles"
if [ $APPLY = 0 ]; then
  python3 -I -c 'import json,sys,re; m=json.loads(sys.stdin.read()); U=re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
print("nom", m.get("name"), "; zone", (m.get("location") or {}).get("zone_id"), "; id UUID", bool(U.match(m.get("id",""))), "; projet UUID", bool(U.match(m.get("project",""))))' <<<"$META"
  echo "(à blanc : rien écrit)"; exit 0; fi
install -d -m 700 "$OPDIR"; umask 077
META_AG2="$META" python3 -I - "$ICI/enrollment-entree-ag2.candidat.json" "$OPDIR/entree.json" <<'PY2'
import json, re, sys, os
m = json.loads(os.environ['META_AG2']); U = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z')
assert m.get('name') == 'ameesh-agents-2', 'nom de VM inattendu'
z = (m.get('location') or {}).get('zone_id'); assert z == 'fr-par-1', 'zone inattendue'
assert U.match(m.get('id', '')) and U.match(m.get('project', '')), 'UUID illisibles'
d = json.load(open(sys.argv[1])); t = d['targets']['ameesh-agents-2']
t['server_id'] = m['id']; t['project_id'] = m['project']; t['zone'] = z
fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as f: json.dump(d, f, indent=1, ensure_ascii=False); f.write('\n')
print('entree.json écrit (UUID non affichés), sonde encore à fixer à l activation')
PY2
;;
# ---------------------------------------------------------------------------------------------------
# ---------------------------------------------------------------------------------------------------
pre-activer)  # agent@BG, LECTURE : conditions de l'activation ; reçu LIÉ (B2), invalidé au début, valable 15 min.
[ "$(id -un)" = agent ] || stop "partie pre-activer : sous agent"
rm -f "$OPDIR/pre-activer.ok"                 # B2 : tout pre-activer commence par invalider le reçu précédent
[ -f "$OPDIR/entree.json" ] || stop "entree.json absent (partie uuid)"
cmp -s <(cible_rendue) "$E/cibles/ameesh-agents-2.json" || stop "cible posée ≠ pièce rendue avec la sonde $PROBE"
ok=0; TMPE=$(mktemp)
conditions_volatiles || ok=1
echo "== cible acceptée par vm-commande et sonde active"; PROBE="$PROBE" "$TESTS" --apply fin >/dev/null 2>&1 && echo "   OK   tests fin" || { echo "   ÉCART : tests fin"; ok=1; }
echo "== inscription hors ligne"; PROBE="$PROBE" "$TESTS" --apply inscription "$OPDIR/entree.json" >/dev/null 2>&1 && echo "   OK   inscription" || { echo "   ÉCART : inscription refusée"; ok=1; }
echo "== chemin veille vers le hub (sortir ameesh-agents-2 hors veille, no-op ; --sans-sauvegarde refusé)"
if [ -n "${HUB_SSH:-}" ]; then PROBE="$PROBE" "$TESTS" --apply veille >/dev/null 2>&1 && echo "   OK   veille" || { echo "   ÉCART : veille"; ok=1; }; else echo "   ÉCART : HUB_SSH requis pour le test veille"; ok=1; fi
rm -f "$TMPE"
[ $ok = 0 ] || { echo "STOP : conditions non réunies, aucun reçu"; exit 3; }
[ $APPLY = 1 ] || { echo "(à blanc) conditions réunies ; --apply écrit le reçu lié"; exit 0; }
E1=$(empreintes_activation) || stop "empreintes illisibles"
python3 -I -c 'import json,sys,time; d=json.loads(sys.argv[1]); d["ts"]=int(time.time()); d["verifie"]="releve_roles+ci_paquet+creneau+tests fin/inscription/veille"; print(json.dumps(d,sort_keys=True))' "$E1" > "$OPDIR/pre-activer.ok.t"
chmod 600 "$OPDIR/pre-activer.ok.t"; mv -f "$OPDIR/pre-activer.ok.t" "$OPDIR/pre-activer.ok"; echo "reçu pre-activer écrit (lié, valable 15 min)"
;;
# ---------------------------------------------------------------------------------------------------
verifier-recu)  # agent@BG, LECTURE : le contrôle d'activer (liaison du reçu + conditions volatiles), sans geste ;
                # appelé par activer (root) via runuser, et par le simulateur. rc 0 seulement si tout est prouvé.
[ "$(id -un)" = agent ] || stop "partie verifier-recu : sous agent"
R=$OPDIR/pre-activer.ok; [ -f "$R" ] || stop "reçu pre-activer absent"
E1=$(empreintes_activation) || { rm -f "$R"; stop "empreintes illisibles : reçu invalidé"; }
python3 -I -c '
import json, sys, time
r = json.load(open(sys.argv[1])); a = json.loads(sys.argv[2])
assert time.time() - r["ts"] <= 900, "reçu de plus de 15 min"
for k in ("schema", "probe", "entree", "cible_posee", "cible_rendue", "enrollment", "canon"):
    assert r.get(k) == a[k], "liaison rompue : %s" % k
' "$R" "$E1" 2>"$R.err" || { m=$(tail -1 "$R.err"); rm -f "$R" "$R.err"; stop "reçu invalide ($m) : invalidé"; }
rm -f "$R.err"; TMPE=$(mktemp)
conditions_volatiles || { rm -f "$TMPE" "$R"; stop "conditions volatiles non réunies au moment du geste : reçu invalidé"; }
rm -f "$TMPE"; echo "reçu lié et conditions volatiles prouvés"
;;
# ---------------------------------------------------------------------------------------------------
activer)  # ROOT BG, AU FEU (mesh-design) et sous décision : fusion de targets[ameesh-agents-2] dans enrollment.json.
[ "$(id -u)" = 0 ] || stop "partie activer : root BG"
R=$OPDIR/pre-activer.ok
# B2 : liaison du reçu ET préconditions volatiles recontrôlées AU MOMENT DU GESTE, sous agent (clés ssh, gh) ; échec = reçu invalidé.
runuser -u agent -- env SHA_GARDE_9721="${SHA_GARDE_9721:-}" PROBE="$PROBE" HOME=/home/agent "$ICI/pose-AG2-vm-operator.sh" verifier-recu || stop "verifier-recu refusé : rien inscrit"
python3 -I -c "import json,sys; e=json.load(open('$E/enrollment.json')); sys.exit(0 if 'ameesh-agents-2' not in e['targets'] else 1)" || stop "AG2 déjà inscrit"
[ $APPLY = 1 ] || { echo "(à blanc) fusionnerait $OPDIR/entree.json (sonde $PROBE) dans $E/enrollment.json, avec sauvegarde"; exit 0; }
TS=$(date -u +%Y%m%dT%H%M%SZ); cp -p "$E/enrollment.json" "$E/enrollment.json.avant-9721-$TS"
/opt/ameesh-vm-adapter/venv/bin/python -I - "$E/enrollment.json" "$OPDIR/entree.json" "$PROBE" <<'PY2' || stop "fusion refusée : rien changé"
import json, os, sys, tempfile
from ameesh import vm_adapter
f, add, probe = sys.argv[1], json.load(open(sys.argv[2])), sys.argv[3]
live = json.load(open(f)); t = add['targets']['ameesh-agents-2']
assert t['probe_agent'] == '__SONDE_AG2_A_CHOISIR__' and t['replica'] is True
t['probe_agent'] = probe; live['targets']['ameesh-agents-2'] = t
vm_adapter.enrollment(live, local_host='bureau-goal')          # refus = exception, rien écrit
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(f), prefix='.enrollment.')
with os.fdopen(fd, 'w') as o: json.dump(live, o, indent=2, ensure_ascii=False); o.write('\n')
st = os.stat(f); os.chown(tmp, st.st_uid, st.st_gid); os.chmod(tmp, 0o600); os.replace(tmp, f)
print('inscription : targets =', sorted(live['targets']))
PY2
rm -f "$R"; echo "AG2 ACTIVÉE à $(date -u +%FT%TZ) (sauvegarde enrollment.json.avant-9721-$TS) : heure à confirmer à mesh-design"
# v4 (#242606) : DERNIER geste = remettre le hook, par une PR home (pas par ce script) qui rétablit dans
# hotes/ameesh-agents-2.md, sous `policy:`, exactement la ligne de 56d114f :
#   lifecycle_hook: "@ameesh-python -m ameesh.vm_adapter request"
echo "DERNIER GESTE (#242606, #242625) : PR home remettant dans hotes/ameesh-agents-2.md, JUSTE APRÈS « runs_interface: none », la ligne exacte « $HOOK_LIGNE » (identique à 56d114f), au feu de mesh-design ; puis, canon synchronisé : $0 verifier-hook"
runuser -u agent -- env SHA_GARDE_9721="${SHA_GARDE_9721:-}" HOME=/home/agent "$ICI/pose-AG2-vm-operator.sh" verifier-hook || echo "ÉCART (attendu tant que la PR home n'est pas fusionnée) : relancer verifier-hook après la fusion"
;;
# ---------------------------------------------------------------------------------------------------
garde-hook)   # agent@BG, LECTURE (#242606) : rc 0 seulement si la carte d'AG2 est SANS lifecycle_hook (canon synchronisé).
garde_sans_hook || exit 3
;;
# ---------------------------------------------------------------------------------------------------
verifier-hook)  # agent@BG, LECTURE (#242606) : après activer, la carte d'AG2 doit porter de nouveau la ligne exacte de 56d114f
                # (PR home fusionnée, canon synchronisé à origin/main) ; sinon écart (rc 4). Vérifie aussi qu'AG2 est inscrit.
python3 -I -c "import json,sys; sys.exit(0 if 'ameesh-agents-2' in json.load(open('$E/enrollment.json'))['targets'] else 1)" \
  || { echo "ÉCART : AG2 non inscrit : le hook ne se remet qu'après activer"; exit 4; }
c=$(carte_hook) || exit 4
[ "$c" = avec ] || { echo "ÉCART : carte d'AG2 encore SANS lifecycle_hook après activer : PR home de remise non fusionnée (ou canon non synchronisé)"; exit 4; }
echo "OK   carte d'AG2 avec lifecycle_hook (ligne de 56d114f) : drainage outillé par l'adaptateur"
;;
*) stop "partie inconnue : $PARTIE";;
esac
