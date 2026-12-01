#!/bin/bash
# #8554 — pose INACTIVE du compte VM non root de l'adaptateur sur AG1 (ameesh-agents-1, 78.232.56.22),
# reprise de la séquence AG3 #6002 (pose v4.5 + mise à jour v4.6 + clé dédiée v3 du 11/11), au code
# M = 92b8c24033da (venv adaptateur BG actuel, README deploy/vm-adapter à ce SHA).
#
# AUCUNE activation : la cible n'est PAS ajoutée à /etc/ameesh-vm-adapter/enrollment.json (pas de drapeau
# par cible : toute entrée de `targets` est active dès que `enabled: true`, ce qui est le cas pour AG3).
# Le rôle DB vm_probe existe déjà (pose #6002 du 08/11) : il n'est NI recréé NI modifié ici, et son
# mot de passe n'est pas changé (sinon AG3 perdrait sa connexion).
#
# Usage (à blanc par défaut ; --apply explicite ; une partie à la fois, dans cet ordre) :
#   ./pose-AG1-vm-operator.sh [--dry-run|--apply] releve          # lecture seule AG1/AG3/BG, jamais d'effet
#   ./pose-AG1-vm-operator.sh [--dry-run|--apply] cle             # agent@BG : paire dédiée ag1_vm-operator
#   ./pose-AG1-vm-operator.sh [--dry-run|--apply] ag1             # agent@BG -> root@AG1 (gestes root AG1)
#   ./pose-AG1-vm-operator.sh [--dry-run|--apply] passfile-de-ag3 <TS>  # root AG3 -> root AG1, flux sans disque BG
#   sudo ./pose-AG1-vm-operator.sh [--dry-run|--apply] bg         # ROOT sur BG (temps 1 : clé ag1, known_hosts_ag1, cible)
#   FP_HUB=<empreinte> sudo ./pose-AG1-vm-operator.sh [--dry-run|--apply] bg-hub   # ROOT BG, temps 2 : clé vm-veille, known_hosts_hub (reprise)
#   HUB_SSH='<route root hub>' SHA_9601=<sha> ./pose-AG1-vm-operator.sh [--dry-run|--apply] hub-pare-feu   # H0 temps 2 : :22 BG→hub (#9601)
#   HUB_SSH='<route root hub>' ./pose-AG1-vm-operator.sh [--dry-run|--apply] releve-hub   # lecture seule hub
#   HUB_SSH='<route root hub>' ./pose-AG1-vm-operator.sh [--dry-run|--apply] hub          # gestes root hub H1-H5
# Puis : tests-AG1-vm-operator.sh. Retour : retour-AG1-vm-operator.sh.
#
# v3 (mesh-design #238024) : argv EXACTS `entrer ameesh-agents-1` / `sortir ameesh-agents-1` ; l'enveloppeur
# appelle `mode-veille.sh entrer --pour ameesh-agents-1` (lot #8557) ; partie hub posée UNE fois, après #8557
# actif en staging et /opt/ameesh/src du hub à jour (préalable vérifié : MV connaît --pour) ; vm_probe direct
# au PostgreSQL du hub (hostssl scram) ; H6 seulement si la règle pg_hba EFFECTIVE pour vm_probe depuis 10.78.0.11
# n'est pas SCRAM (partie hub-pg-hba, preuve par connexion réelle depuis AG1).
# v2 (mesh-design #238008) : AG1 réplique synchrone (replica: true, mode-veille.sh entrer/sortir via un
# enveloppeur root sur le HUB manaty-mesh-1 — primaire permanent, noeuds.conf — appelé par une clé SSH
# forcée vers un compte non root vm-veille + sudoers à deux argv) ; DSN AG1 = 10.78.0.10:5432
# sslmode=require ; passfile AG1 adapté à cet hôte/port ; #7314 (promouvoir.sh) jamais utilisé.
# v3.13 (#9601, mesh-design #240010) : partie « hub-pare-feu » (H0), PREMIER geste du temps 2 : installe sur le hub
# l'ameesh-bg-peer.sh de #9601 (copie /opt/ameesh/src, contenant SHA_9601), pose le drapeau root 0644
# /etc/ameesh-bg-peer/ssh-veille et relance ameesh-bg-peer.service (BG-IN = 5432 + 22 vers 10.77.0.1 + DROP).
# Le pair BG est retiré puis remis par le script : coupure BG↔hub de quelques secondes. Échec = ancien script et
# drapeau retirés, service relancé (BG-IN d'origine). Retour : retour-AG1-vm-operator.sh hub-pare-feu <TS>.
# HUB_SSH : route root vers le hub NOMMÉE par la décision owner citant #8554 (aucune par défaut ; le script
# n'envoie que « bash -s » + script sur l'entrée standard, donc indifférent au nombre de sauts).
set -Eeuo pipefail   # v3.9 (impl-03) : -E pour que le trap ERR voie les échecs dans R1/R3/RH
ICI=$(cd "$(dirname "$0")" && pwd)
AG1=78.232.56.22; AG3=51.15.137.245; HOTE=ameesh-agents-1; LOGIN=vm-operator; PROBE=mty-amh-impl-02
M=92b8c24033da676d851cdf3ba09c146479bf3456
SRC=/home/agent/development/manaty/ameesh
CLE_DIR=/home/agent/.config/ameesh-vm-adapter/8554-cle; CLE=$CLE_DIR/ag1_vm-operator; CLE_HUB=$CLE_DIR/hub_vm-veille
HUB_DEST=${HUB_DEST:-10.77.0.1}; VLOGIN=vm-veille      # destination SSH du worker vers le hub (relevé E14)
DB_HOST=10.78.0.10; DB_PORT=5432                        # DSN AG1 (mesh-design #238008)
MV=${MV:-/opt/ameesh/src/deploy/serveur/replication/mode-veille.sh}   # chemin sur le hub (relevé E14)
E=/etc/ameesh-vm-adapter
APPLY=0
case ${1:-} in --apply) APPLY=1; shift;; --dry-run) shift;; esac
PARTIE=${1:?partie : releve|cle|ag1|passfile-de-ag3|bg|hub-pare-feu|bg-hub|releve-hub|hub|hub-enveloppeur|hub-enveloppeur-sortir|hub-pg-hba|ag1-health}; shift || true
stop() { echo "STOP: $*" >&2; exit 2; }
# v3.8 : un échec non capté (errexit) n'est plus muet : ligne et partie, et rappel du retour.
trap 'echo "ÉCHEC (rc=$?) ligne $LINENO, partie ${PARTIE:-?} : état partiel possible ; retour-AG1-vm-operator.sh --dry-run puis --apply" >&2' ERR
# v3.12 : ssh recolle ses arguments en une chaîne que le shell distant redécoupe aux espaces (le DSN de l'étape 7
# arrivait réduit à « host=10.78.0.10 » le 30/11) : arguments transmis comme RH, par « set -- » protégé en %q.
R1() { { printf 'set -- '; printf '%q ' "$@"; printf '\n'; cat; } | ssh -F none -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes "root@$AG1" bash -s; }
R3() { { printf 'set -- '; printf '%q ' "$@"; printf '\n'; cat; } | ssh -F none -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes "root@$AG3" bash -s; }
# Les pièces locales doivent correspondre à SHA256SUMS (relu, figé).
# Règle pg_hba EFFECTIVE pour vm_probe@ameesh depuis 10.78.0.11 en SSL (avis cx2 v3) : première règle
# candidate de pg_hba_file_rules (ordre réel, includes compris). sur=f = correspondance non décidable ici
# (nom d'hôte, samenet/samehost, mot-clé de base, expression /regex ; avis cx2 v3.2 ; une liste @fichier est déjà développée par pg_hba_file_rules, v3.6).
# Les règles IPv6 sont écartées : le client 10.78.0.11 est IPv4 (avis impl-03 B1)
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
        or ('10.78.0.11'::inet & coalesce(netmask,'255.255.255.255')::inet) = (address::inet & coalesce(netmask,'255.255.255.255')::inet))
 ) c order by rule_number limit 1"
# Connexion RÉELLE de vm_probe depuis AG1 avec sa carte : rend « system_user|ssl » (attendu
# « scram-sha-256:vm_probe|t »), ou l'erreur PostgreSQL. Preuve que la règle CHARGÉE est la bonne.
preuve_ag1() { R1 <<'EOS'
runuser -u vm-operator -- psql "$(python3 -I -c 'import json;print(json.load(open("/etc/ameesh-vm-adapter/remote-database.json"))["dsn"])') connect_timeout=10" \
  -X -At -v ON_ERROR_STOP=1 -c "select system_user||'|'||case when ssl then 't' else 'f' end from pg_stat_ssl where pid = pg_backend_pid()" 2>&1
EOS
}
RH() { [ -n "${HUB_SSH:-}" ] || stop "HUB_SSH (route root hub de la décision #8554) non fourni"
  { printf 'set -- '; printf '%q ' "$@"; printf '\n'; cat; } | $HUB_SSH bash -s; }
verifie_pieces() { (cd "$ICI" && grep -E ' (cible-ameesh-agents-1\.json|enrollment-entree-ag1\.candidat\.json)$' SHA256SUMS | sha256sum -c --quiet -) || stop "pièce ≠ SHA256SUMS"; }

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

# DSN d'AG1 : dbname et schéma d'AG3, hôte/port 10.78.0.10:5432, sslmode=require, passfile d'AG1.
dsn_ag1() { local d; d=$(dsn_ag3) || return 1
  printf '%s\n' "$(sed -n 1p <<<"$d")"
  sed -n 2p <<<"$d" | python3 -I -c 'import sys,shlex
kv=dict(x.split("=",1) for x in sys.stdin.read().split())
assert set(kv) <= {"host","port","dbname","user","sslmode","passfile"} and kv["user"]=="vm_probe"
kv.update(host=sys.argv[1], port=sys.argv[2], sslmode="require")
print(" ".join(k+"="+kv[k] for k in ("host","port","dbname","user","sslmode","passfile")))' "$DB_HOST" "$DB_PORT"; }

case $PARTIE in
# ---------------------------------------------------------------------------------------------------
releve)   # E1-E12 du dossier : lecture seule, aucun effet, même avec --apply.
R1 "$LOGIN" "$PROBE" <<'EOS'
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
echo "   sonde $P : $(systemctl --user -M ameesh@ is-active "ameesh-runner-agent@$P.service" 2>/dev/null)"
echo "== E3 réplique : $(systemctl list-units --no-legend 'postgresql*' 2>/dev/null | awk '{print $1,$4}' | tr '\n' ' ') ; standby : $(pgrep -a -f 'postgres.*(walreceiver|startup recovering)' 2>/dev/null | head -2 | tr '\n' ' ')"
echo "== E8 wg : $(ip -4 -o addr show wg0 2>/dev/null | awk '{print $4}')"
echo "== E10 autres comptes à clé forcée : $(getent group systemd-journal)"
EOS
DSNR=$(dsn_ag3) || stop "DSN AG3 illisible"
echo "== E9 DSN vm_probe d'AG3 (sans secret) :"; sed 's/^/   /' <<<"$DSNR"
echo "   DSN retenu pour AG1 : $(dsn_ag1 | sed -n 2p)"
DSN_HOST=$DB_HOST; DSN_PORT=$DB_PORT
R1 "$DSN_HOST" "$DSN_PORT" <<'EOS' || true
timeout 3 bash -c "echo > /dev/tcp/$1/$2" && echo "   $1:$2 joignable depuis AG1" || echo "   ÉCART : $1:$2 injoignable depuis AG1"
EOS
echo "== BG : $(stat -c '%a %U:%G %n' $E/ssh $E/cibles | tr '\n' ' ')"
ls -1 $E/ssh $E/cibles | sed 's/^/   /'
python3 -I -c "import json; e=json.load(open('$E/enrollment.json')); print('   enrollment : enabled', e['enabled'], '; targets', sorted(e['targets']))"
echo "== BG : known_hosts agent pour $AG1 : $(ssh-keygen -F $AG1 -f /home/agent/.ssh/known_hosts | grep -vc '^#')"
echo "(relevé seul, aucun effet)"
;;
# ---------------------------------------------------------------------------------------------------
cle)      # agent@BG, sans root : paire dédiée ; la privée ne quitte BG que vers /etc/…/ssh (partie bg).
[ "$(id -un)" = agent ] || stop "partie cle : sous agent"
for k in "$CLE" "$CLE.pub" "$CLE_HUB" "$CLE_HUB.pub" "$E/ssh/ag1_vm-operator.key" "$E/ssh/hub_vm-veille.key"; do [ ! -e "$k" ] || stop "clé déjà présente : $k"; done
if [ $APPLY = 0 ]; then echo "(à blanc) génèrerait $CLE et $CLE_HUB (ed25519, 0600, dossier 0700)"; exit 0; fi
install -d -m 700 "$CLE_DIR"; umask 077
ssh-keygen -q -t ed25519 -N '' -C "vm-adapter-ag1@bureau-goal 8554" -f "$CLE"
ssh-keygen -q -t ed25519 -N '' -C "vm-adapter-veille@bureau-goal 8554" -f "$CLE_HUB"
ssh-keygen -lf "$CLE.pub"; ssh-keygen -lf "$CLE_HUB.pub"; echo "Empreintes à consigner au lot #8554 (publiques seulement)."
;;
# ---------------------------------------------------------------------------------------------------
ag1)
[ -f "$CLE.pub" ] || stop "clé publique dédiée absente : lancer d'abord la partie cle"
PUB_TYPE=$(awk '{print $1}' "$CLE.pub"); PUB_B64=$(awk '{print $2}' "$CLE.pub")
[ "$PUB_TYPE" = ssh-ed25519 ] && [[ $PUB_B64 =~ ^[A-Za-z0-9+/]+=*$ ]] || stop "clé publique dédiée illisible"
[ "$PUB_B64" != "$(awk '{print $2}' /home/agent/.ssh/id_ed25519.pub)" ] || stop "la clé dédiée est la clé générale"
git -C "$SRC" cat-file -e "$M^{commit}" || stop "M absent du clone"
DSN=$(dsn_ag1) || stop "DSN illisible"; SCHEMA=$(sed -n 1p <<<"$DSN"); DSN=$(sed -n 2p <<<"$DSN")
DSN_HOST=$DB_HOST; DSN_PORT=$DB_PORT
# 0. Préalables (lecture seule) : STOP au premier écart.
R1 "$LOGIN" "$DSN_HOST" "$DSN_PORT" "$PROBE" <<'EOS' || stop "préalables AG1"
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
  TARB=$(mktemp "${TMPDIR:-/tmp}/8554-src-blanc.XXXXXX"); trap 'rm -f "$TARB"' EXIT
  git -C "$SRC" archive --format=tar --prefix="src-${M:0:12}/" "$M" > "$TARB"
  BLANC='set -euo pipefail; S12=${1:0:12}; T=$(mktemp -d /tmp/8554-blanc.XXXXXX); trap "rm -rf \"$T\"" EXIT
tar -C "$T" -xf -; cd "$T"; python3.12 -m venv venv
venv/bin/pip install -q --dry-run --no-deps --no-compile "./src-$S12"
echo "étape 2 à blanc : pip accepte ./src-$S12 (venv jetable retiré)"'
  ssh -F none -o BatchMode=yes -o ConnectTimeout=10 "root@$AG1" bash -c "$(printf %q "$BLANC")" _ "$M" < "$TARB" || stop "étape 2 à blanc refusée"
  echo "DSN retenu (sans secret) : $DSN"; echo "(à blanc : aucun effet hors /tmp)"; exit 0
fi
TS=$(date -u +%Y%m%dT%H%M%SZ)-$$; OPS=/root/ameesh-operator-8554-AG1-$TS
# 1. Compte non root (shell /bin/sh pour la ForceCommand), mot de passe verrouillé, systemd-journal seul.
R1 "$LOGIN" "$OPS" <<'EOS'
set -euo pipefail; L=$1; OPS=$2; umask 077; install -d -m 700 "$OPS"
for u in root ameesh; do sshd -T -C "user=$u,host=x,addr=127.0.0.1" | sort > "$OPS/sshd-avant-$u.txt"; done
useradd --system --shell /bin/sh --home-dir /var/lib/ameesh-vm-remote --no-create-home --user-group "$L"
passwd -l "$L" >/dev/null; usermod -aG systemd-journal "$L"
[ "$(id -nG "$L" | tr ' ' '\n' | sort | tr '\n' ' ')" = "systemd-journal $L " ] || { echo "groupes inattendus : $(id -nG "$L")"; exit 1; }
id "$L"
EOS
# 2. Code + venv root non inscriptibles au SHA M ; remote/ et checks/ de M.
TAR=$(mktemp "${TMPDIR:-/tmp}/8554-src.XXXXXX"); trap 'rm -f "$TAR"' EXIT
git -C "$SRC" archive --format=tar --prefix="src-${M:0:12}/" "$M" > "$TAR"
scp -q -F none -o BatchMode=yes "$TAR" "root@$AG1:$OPS/src.tar"
R1 "$M" "$OPS" <<'EOS'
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
R1 "$LOGIN" <<'EOS'
set -euo pipefail; L=$1
install -d -m 700 -o "$L" -g "$L" /var/lib/ameesh-vm-remote
install -d -m 2750 -o ameesh -g "$L" /var/lib/ameesh-vm-health
stat -c '%a %U:%G %n' /var/lib/ameesh-vm-remote /var/lib/ameesh-vm-health
EOS
# 4. Journal persistant (README étape 5) : SEULEMENT si Storage effectif ≠ persistent (sinon rien n'est touché).
R1 "$OPS" <<'EOS'
set -euo pipefail; OPS=$1
# v3.8 : sans ligne Storage= active, grep sortait en 1 et errexit arrêtait la pose sans message (AG1, 30/11 05:00Z).
st=$(systemd-analyze cat-config systemd/journald.conf | sed -n 's/^Storage=//p' | tail -1)
# Storage=auto (défaut) avec /var/log/journal présent = journal déjà persistant (previous_boot disponible).
if [ "$st" = persistent ] || { [ "${st:-auto}" = auto ] && [ -d /var/log/journal ]; }; then
  echo "journald déjà persistant (Storage=${st:-auto} effectif, /var/log/journal présent) : inchangé"; exit 0; fi
F=/etc/systemd/journald.conf.d/persistent.conf; [ ! -e "$F" ] || { echo "$F existe sans Storage=persistent effectif"; exit 1; }
[ -d /etc/systemd/journald.conf.d ] || { install -d -m 755 -o root -g root /etc/systemd/journald.conf.d; touch "$OPS/journald-dir-cree"; }
printf '%s\n' '# #8554 : journal persistant pour previous_boot (README deploy/vm-adapter étape 5)' '[Journal]' 'Storage=persistent' 'SystemMaxUse=500M' > "$OPS/persistent.conf"
install -m 644 -o root -g root "$OPS/persistent.conf" "$F"; touch "$OPS/journald-pose"
systemctl restart systemd-journald; journalctl --flush
[ "$(systemd-analyze cat-config systemd/journald.conf | sed -n 's/^Storage=//p' | tail -1)" = persistent ] && [ -d /var/log/journal ] || { echo "journald non persistent après pose"; exit 1; }
echo "journald persistent posé (SystemMaxUse=500M)"
EOS
# 5. Clé DÉDIÉE forcée (root 0644) + Match sshd ; contrôles avant/après ; reload sous session tenue.
R1 "$LOGIN" "$OPS" "$PUB_B64" <<'EOS'
set -euo pipefail; L=$1; OPS=$2; PUB="ssh-ed25519 $3"
FORCE='/opt/ameesh-vm-adapter/venv/bin/python -I /opt/ameesh-vm-adapter/remote/vm-remote.py dispatch'
[ -d /etc/ssh/authorized_keys ] || touch "$OPS/authorized_keys-dir-cree"
install -d -m 755 -o root -g root /etc/ssh/authorized_keys
printf 'restrict,command="%s" %s vm-adapter-ag1\n' "$FORCE" "$PUB" > "$OPS/authorized_keys-$L"
install -m 644 -o root -g root "$OPS/authorized_keys-$L" "/etc/ssh/authorized_keys/$L"
FRAG="$OPS/55-ameesh-vm-operator.conf"
cat > "$FRAG" <<CONF
# #8554 : compte VM non root de l'adaptateur (deploy/vm-adapter/remote/sshd-match.example à 92b8c240).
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
ssh -F none -o BatchMode=yes "root@$AG1" sleep 90 & HOLD=$!; sleep 2
R1 <<'EOS'
set -euo pipefail; systemctl reload ssh; systemctl is-active ssh
EOS
R1 <<<'true' && echo "root@AG1 OK après reload" || { echo "ALERTE : root@AG1 KO après reload — session tenue (PID $HOLD) : retirer le drop-in 55-" >&2; wait "$HOLD"; exit 2; }
kill "$HOLD" 2>/dev/null || true
# 6. sudoers : arrêt de cette VM seulement.
R1 "$LOGIN" "$OPS" <<'EOS'
set -euo pipefail; L=$1; OPS=$2; F="$OPS/ameesh-vm-operator.sudoers"
printf '%s\n' '# #8554 : arrêt de cette VM seulement' "$L ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff --no-block" > "$F"
visudo -cf "$F"; install -m 440 -o root -g root "$F" /etc/sudoers.d/ameesh-vm-operator; visudo -c >/dev/null
sudo -l -U "$L" | grep -F '(root) NOPASSWD: /usr/bin/systemctl poweroff --no-block'
EOS
# 7. Cartes root. Connexion DB = rôle vm_probe EXISTANT (dbname/schéma d'AG3, hôte 10.78.0.10:5432). AUCUN passfile ici :
#    emplacement /var/lib/ameesh-vm-remote/vm_probe.pgpass laissé à l'exécutant (partie passfile-de-ag3).
R1 "$LOGIN" "$HOTE" "$PROBE" "$SCHEMA" "$DSN" <<'EOS'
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
R1 "$LOGIN" "$OPS" <<'EOS'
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
R1 "$M" <<'EOS'
set -euo pipefail; SHA=$1; U=/home/ameesh/.config/systemd/user; S=/opt/ameesh-vm-adapter/src-${SHA:0:12}/deploy/vm-adapter/remote/checks
install -d -m 755 -o ameesh -g ameesh "$U"
for f in ameesh-vm-health.service ameesh-vm-health.timer; do install -m 644 -o ameesh -g ameesh "$S/$f" "$U/$f"; done
systemctl --user -M ameesh@ daemon-reload; systemctl --user -M ameesh@ enable --now ameesh-vm-health.timer
sleep 70; stat -c '%a %U:%G %y %n' /var/lib/ameesh-vm-health/health.json
EOS
echo "pose AG1 faite ($OPS). TS=$TS"
echo "Suite : passfile-de-ag3 $TS (exécutant), puis sudo $0 --apply bg, puis tests-AG1-vm-operator.sh."
;;
# ---------------------------------------------------------------------------------------------------
passfile-de-ag3)
# EMPLACEMENT LAISSÉ À L'EXÉCUTANT. Le rédacteur n'a ni lu ni copié la valeur. Le secret de vm_probe est
# unique (un rôle, un mot de passe) : AG1 reçoit le passfile d'AG3 dont SEULS les champs hôte:port de la
# ligne vm_probe sont réécrits en 10.78.0.10:5432 (DSN d'AG1, mesh-design #238008) ; le rôle ne change pas.
# Flux root@AG3 -> (tube ssh de BG, jamais écrit sur le disque de BG, jamais affiché) -> root@AG1.
# Contrôle SUR AG1 : exactement une ligne vm_probe, et empreinte des champs 3+ (base:rôle:secret) identique
# avant/après réécriture (l'empreinte voyage en 1re ligne du flux, jamais en argument).
TS=${1:?TS de la partie ag1}; OPS=/root/ameesh-operator-8554-AG1-$TS
if [ $APPLY = 0 ]; then
  R3 <<'EOS' || stop "passfile AG3 absent, droits inattendus ou pas exactement une ligne vm_probe"
F=/var/lib/ameesh-vm-remote/vm_probe.pgpass
[ "$(stat -c '%a %U:%G' $F)" = "600 vm-operator:vm-operator" ] && [ "$(grep -c '^[^:]*:[^:]*:[^:]*:vm_probe:' $F)" = 1 ] \
  && echo "AG3 : passfile 0600 vm-operator, une ligne vm_probe, hôte:port = $(cut -d: -f1-2 $F | head -1) (valeur non lue)"
EOS
  R1 "$OPS" <<'EOS' || stop "AG1 pas prêt pour le passfile"
[ -d "$1" ] && [ "$(stat -c '%a %U' /var/lib/ameesh-vm-remote)" = "700 vm-operator" ] && [ ! -e /var/lib/ameesh-vm-remote/vm_probe.pgpass ] && echo "AG1 : emplacement libre"
EOS
  echo "(à blanc, aucune copie)"; exit 0
fi
{ R3 <<<'F=/var/lib/ameesh-vm-remote/vm_probe.pgpass; grep "^[^:]*:[^:]*:[^:]*:vm_probe:" $F | cut -d: -f3- | sha256sum | cut -c1-64; grep "^[^:]*:[^:]*:[^:]*:vm_probe:" $F'; } \
 | ssh -F none -o BatchMode=yes "root@$AG1" "set -euo pipefail; umask 077; read -r H; [[ \$H =~ ^[0-9a-f]{64}\$ ]] || exit 1; \
   T=\$(mktemp /var/lib/ameesh-vm-remote/.pg.XXXXXX); sed -E 's/^[^:]*:[^:]*:/$DB_HOST:$DB_PORT:/' > \"\$T\"; \
   [ \"\$(grep -c . \"\$T\")\" = 1 ] && [ \"\$(cut -d: -f3- \"\$T\" | sha256sum | cut -c1-64)\" = \"\$H\" ] && grep -q '^$DB_HOST:$DB_PORT:[^:]*:vm_probe:' \"\$T\" \
     || { shred -u \"\$T\"; echo 'copie non conforme : détruite'; exit 1; }; \
   chown vm-operator:vm-operator \"\$T\"; chmod 600 \"\$T\"; mv -T \"\$T\" /var/lib/ameesh-vm-remote/vm_probe.pgpass; \
   touch $OPS/passfile-pose; stat -c '%a %U:%G %n' /var/lib/ameesh-vm-remote/vm_probe.pgpass" || stop "copie du passfile refusée"
echo "passfile posé sur AG1 pour $DB_HOST:$DB_PORT (valeur jamais affichée ni écrite sur BG)"
;;
ag1-health)   # v3.18 (auditeur #240410, #9577) : remplace SEULEMENT /opt/ameesh-vm-adapter/checks/health.py d'AG1 par celui de v1.81.0.
# Source : tag v1.81.0 vérifié à la forge (commit e541d927…), fichier extrait par git show, empreinte figée ci-dessous.
TAG=v1.81.0; TAGC=e541d9272d324ab3ca59955da9685fb33b9aa16c; HSHA=d91d96e7a52df09bdafd4947462ffe84681acfc1a14e16dd42f2e8fd6e25c9b8
[ "$(git ls-remote https://github.com/manaty/ameesh "refs/tags/$TAG^{}" | cut -f1)" = "$TAGC" ] || stop "tag $TAG ≠ $TAGC à la forge"
NOUV=$(git -C "$SRC" show "$TAGC:deploy/vm-adapter/remote/checks/health.py" | base64 -w0) || stop "lecture de health.py au tag"
[ "$(printf '%s' "$NOUV" | base64 -d | sha256sum | cut -c1-64)" = "$HSHA" ] || stop "health.py au tag ≠ empreinte figée"
R1 "$NOUV" "$HSHA" "$APPLY" <<'EOS'
set -Eeuo pipefail; NOUV=$1; HSHA=$2; APPLY=$3; F=/opt/ameesh-vm-adapter/checks/health.py
AV=$(sha256sum "$F" | cut -c1-64); echo "AG1 health.py actuel ${AV:0:12}, cible ${HSHA:0:12}"
[ "$AV" != "$HSHA" ] || { echo "déjà à jour"; exit 0; }
[ "$APPLY" = 1 ] || { echo "(à blanc)"; exit 0; }
TS=$(date -u +%Y%m%dT%H%M%SZ); OPS=/root/ameesh-operator-8554-AG1-HEALTH-$TS; install -d -m 700 "$OPS"; cp -p "$F" "$OPS/health.py.avant"
T=$(mktemp /opt/ameesh-vm-adapter/checks/.health.XXXXXX); printf '%s' "$NOUV" | base64 -d > "$T"
[ "$(sha256sum "$T" | cut -c1-64)" = "$HSHA" ] || { rm -f "$T"; echo "copie ≠ empreinte"; exit 1; }
python3 -I -B -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$T" || { rm -f "$T"; echo "health.py ne se lit pas"; exit 1; }   # sans .pyc
# v3.18b/c (avis cx2 B) : succès = service lancé AVEC succès ET reçu RENOUVELÉ après le lancement, doctor=true, reason vide ;
# sinon retour automatique à l'ancien health.py, et rc 1 (rc 3 si le retour lui-même n'est pas prouvé).
# v3.18c : tout ce qui peut échouer après le mv est défini AVANT lui, et chaque échec passe par retour.
ID=$(id -u ameesh); U() { runuser -u ameesh -- env XDG_RUNTIME_DIR=/run/user/$ID DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$ID/bus systemctl --user "$@"; }
RC=/var/lib/ameesh-vm-health/health.json
retour() { set +e; echo "ÉCHEC validation : $1 — retour à l'ancien health.py" >&2
  install -m 644 -o root -g root "$OPS/health.py.avant" "$F" && cmp -s "$OPS/health.py.avant" "$F" && { echo "retour PROUVÉ (health.py d'avant, ${AV:0:12})" >&2; exit 1; }
  echo "ALERTE : retour NON prouvé — $F à restaurer depuis $OPS/health.py.avant" >&2; exit 3; }
trap 'retour "erreur inattendue ligne $LINENO"' ERR
chown root:root "$T"; chmod 644 "$T"; mv -T "$T" "$F"; echo "posé ($OPS ; retour : install -m 644 $OPS/health.py.avant $F)"
T0=$(date +%s.%N) || retour "horloge"
U start ameesh-vm-health.service || retour "démarrage du service en échec"
RES=$(U show -p Result --value ameesh-vm-health.service) || retour "lecture de Result impossible"
[ "$RES" = success ] || retour "Result = $RES"
python3 -I -B - "$RC" "$T0" <<'PY' || retour "reçu non renouvelé ou non sain"
import json, sys
d = json.load(open(sys.argv[1]))
assert d.get("schema") == "ameesh-vm-health/1", d.get("schema")
assert float(d["timestamp"]) > float(sys.argv[2]), "reçu antérieur au lancement"
assert d.get("doctor") is True and not d.get("reason"), (d.get("doctor"), d.get("reason"))
print("reçu renouvelé : doctor=true, reason vide, mode", d.get("mode"))
PY
EOS
;;
# ---------------------------------------------------------------------------------------------------
bg)       # ROOT sur BG, temps 1 (B1-B3 partie AG1) — v3.11 : partie annoncée depuis v1 mais jamais écrite (constat jour J).
# Pose la clé ag1, known_hosts_ag1 et la cible. La partie hub (clé vm-veille, known_hosts_hub) est « bg-hub », au temps 2 :
# le 30/11, le pare-feu du hub (chaîne BG-IN) n'ouvre que 5432 à BG, donc aucun keyscan :22 n'est possible avant.
# Reçus /root/ameesh-operator-8554-BG-$TS (enrollment.sha256), attendus par retour-AG1-vm-operator.sh bg <TS>.
[ "$(id -u)" = 0 ] || stop "partie bg : root BG requis"
U=agent; KH_AGENT=/home/agent/.ssh/known_hosts; CIBLE_SRC="$(dirname "$0")/cible-ameesh-agents-1.json"
python3 -I -c "import json,sys; sys.exit('$HOTE' in json.load(open('$E/enrollment.json'))['targets'])" || stop "$HOTE déjà inscrit"
for f in "$E/ssh/ag1_vm-operator.key" "$E/ssh/known_hosts_ag1" "$E/cibles/$HOTE.json"; do [ ! -e "$f" ] || stop "déjà présent : $f"; done
[ -f "$CLE" ] && [ "$(stat -c '%U %a' "$CLE")" = "$U 600" ] || stop "clé source absente ou mal protégée : $CLE"
[ "$(cd "$(dirname "$0")" && grep ' cible-ameesh-agents-1.json$' SHA256SUMS | sha256sum -c --quiet - && echo ok)" = ok ] || stop "cible non conforme à SHA256SUMS"
KH1=$(ssh-keygen -F "$AG1" -f "$KH_AGENT" | grep -v '^#' | grep ' ssh-ed25519 ') || stop "aucune entrée ed25519 de confiance d'agent pour $AG1"
if [ $APPLY = 0 ]; then
  echo "(à blanc) poserait : $E/ssh/ag1_vm-operator.key (cmp puis shred de la source), known_hosts_ag1 ($(printf '%s\n' "$KH1" | ssh-keygen -lf - | awk '{print $2}')), cibles/$HOTE.json (agent 0600) ; partie hub : « bg-hub » au temps 2"; exit 0; fi
TS=$(date -u +%Y%m%dT%H%M%SZ)-$$; RB=/root/ameesh-operator-8554-BG-$TS; install -d -m 700 "$RB"; sha256sum "$E/enrollment.json" > "$RB/enrollment.sha256"
install -m 600 -o $U -g $U "$CLE" "$E/ssh/ag1_vm-operator.key"; cmp -s "$CLE" "$E/ssh/ag1_vm-operator.key" || stop "copie de la clé ag1 différente"; shred -u "$CLE"
printf '%s\n' "$KH1" > "$RB/known_hosts_ag1"; install -m 600 -o $U -g $U "$RB/known_hosts_ag1" "$E/ssh/known_hosts_ag1"
install -m 600 -o $U -g $U "$CIBLE_SRC" "$E/cibles/$HOTE.json"; cmp -s "$CIBLE_SRC" "$E/cibles/$HOTE.json" || stop "cible copiée différente"
cmp -s <(sha256sum "$E/enrollment.json") "$RB/enrollment.sha256" || stop "enrollment.json modifié pendant la pose"
stat -c '%a %U:%G %n' "$E"/ssh/* "$E"/cibles/*
echo "pose BG (temps 1) faite ($RB). TS=$TS — enrollment.json inchangé, $HOTE NON inscrit."
;;
hub-pare-feu)   # H0, temps 2 (#9601) : ouvre :22 de BG (10.77.0.6) vers 10.77.0.1, sur le hub. Avant bg-hub et hub.
[ -n "${SHA_9601:-}" ] || stop "SHA_9601 obligatoire (commit de #9601 actif en staging)"
RH "$SHA_9601" <<'EOS' || stop "préalables pare-feu hub"
set -euo pipefail; SHA=$1; N=/opt/ameesh/src/deploy/serveur/ameesh-bg-peer.sh; I=/usr/local/sbin/ameesh-bg-peer.sh; F=/etc/ameesh-bg-peer/ssh-veille
git -C /opt/ameesh/src merge-base --is-ancestor "$SHA" HEAD || { echo "/opt/ameesh/src ne contient pas #9601"; exit 1; }
git -C /opt/ameesh/src diff --quiet HEAD -- deploy/serveur/ameesh-bg-peer.sh || { echo "$N modifié localement"; exit 1; }
grep -q '^SSH_VEILLE=/etc/ameesh-bg-peer/ssh-veille$' "$N" || { echo "$N sans drapeau ssh-veille"; exit 1; }
bash -n "$N"; [ -e "$F" ] && { echo "drapeau déjà présent : $F"; exit 1; }
[ "$(systemctl is-active ameesh-bg-peer.service)" = active ] || { echo "ameesh-bg-peer.service inactif"; exit 1; }
[ "$(iptables -w 5 -S BG-IN | tail -n +2)" = "$(printf '%s\n%s' '-A BG-IN -d 10.77.0.1/32 -p tcp -m tcp --dport 5432 -j ACCEPT' '-A BG-IN -j DROP')" ] || { echo "BG-IN n'est pas l'état d'origine"; exit 1; }
echo "préalables pare-feu OK : installé $(sha256sum "$I" | cut -c1-12), nouveau $(sha256sum "$N" | cut -c1-12)"
EOS
[ $APPLY = 1 ] || { echo "(à blanc : aucun effet sur le hub)"; exit 0; }
TS=$(date -u +%Y%m%dT%H%M%SZ); OPSF=/root/ameesh-operator-8554-HUBFW-$TS
# v3.14 (avis cx2 B) : TS affiché AVANT tout geste, pour qu'un retour soit possible après n'importe quel échec.
echo "TS=$TS (reçus hub $OPSF ; retour : retour-AG1-vm-operator.sh hub-pare-feu $TS)"
RH "$OPSF" <<'EOS'
set -euo pipefail; OPS=$1; N=/opt/ameesh/src/deploy/serveur/ameesh-bg-peer.sh; I=/usr/local/sbin/ameesh-bg-peer.sh; F=/etc/ameesh-bg-peer/ssh-veille
ORIG="$(printf '%s\n%s' '-A BG-IN -d 10.77.0.1/32 -p tcp -m tcp --dport 5432 -j ACCEPT' '-A BG-IN -j DROP')"
umask 077; install -d -m 700 "$OPS"; cp -p "$I" "$OPS/ameesh-bg-peer.sh.avant"; iptables -w 5 -S BG-IN > "$OPS/bg-in-avant.txt"
# v3.14 (avis cx2 B) : la restauration est PROUVÉE (service actif, BG-IN d'origine, pair BG) ; sinon ALERTE distincte.
# v3.15 (avis cx2) : chaque geste de restauration est capturé (jamais de sortie errexit sans verdict).
defait() { set +e; echo "$1 : restauration de l'état d'origine" >&2; local ok=1
  rm -f "$F" || ok=0; [ ! -e "$F" ] || ok=0
  install -m 0755 -o root -g root "$OPS/ameesh-bg-peer.sh.avant" "$I" && cmp -s "$OPS/ameesh-bg-peer.sh.avant" "$I" || ok=0
  systemctl restart ameesh-bg-peer.service || ok=0
  [ "$(systemctl is-active ameesh-bg-peer.service)" = active ] || ok=0
  [ "$(iptables -w 5 -S BG-IN 2>/dev/null | tail -n +2)" = "$ORIG" ] || ok=0
  wg show wg0 allowed-ips | grep -q '10.77.0.6/32' || ok=0
  if [ $ok = 1 ]; then echo "restauration PROUVÉE : service actif, BG-IN d'origine, pair BG présent" >&2; exit 1; fi
  echo "ALERTE : restauration NON prouvée (service/BG-IN/pair) — état hub à lire : $I status ; reçus $OPS" >&2; exit 3; }
{ install -m 0755 -o root -g root "$N" "$I" && cmp -s "$N" "$I"; } || defait "installation du script"
install -m 0644 -o root -g root /dev/null "$F" || defait "pose du drapeau"
systemctl restart ameesh-bg-peer.service || defait "restart ameesh-bg-peer"
[ "$(iptables -w 5 -S BG-IN | tail -n +2)" = "$(printf '%s\n%s\n%s' '-A BG-IN -d 10.77.0.1/32 -p tcp -m tcp --dport 5432 -j ACCEPT' '-A BG-IN -d 10.77.0.1/32 -p tcp -m tcp --dport 22 -j ACCEPT' '-A BG-IN -j DROP')" ] || defait "BG-IN inattendue"
"$I" status 2>&1 | head -2 || true
wg show wg0 allowed-ips | grep -q '10.77.0.6/32' || defait "pair BG absent après relance"
echo "H0 posé ($OPS)"
EOS
# v3.14 (avis cx2 B) : les deux accès depuis BG CONDITIONNENT le succès ; sinon STOP et retour à faire.
ok22=0; for i in 1 2 3 4 5 6; do ssh-keyscan -T 5 -t ed25519 "$HUB_DEST" 2>/dev/null | grep -q ' ssh-ed25519 ' && { ok22=1; break; }; sleep 5; done
ok5432=0; for i in 1 2 3; do timeout 10 bash -c "echo > /dev/tcp/$HUB_DEST/5432" 2>/dev/null && { ok5432=1; break; }; sleep 5; done
[ $ok22 = 1 ] && [ $ok5432 = 1 ] || stop "H0 posé côté hub MAIS accès BG non prouvés (:22=$ok22, :5432=$ok5432) : retour-AG1-vm-operator.sh --apply hub-pare-feu $TS"
echo "H0 OK : depuis BG, $HUB_DEST:22 (keyscan) et :5432 joignables. TS=$TS"
;;
bg-hub)   # ROOT sur BG, temps 2 (partie hub de B1-B2), REPRISE après « bg » : exige les artefacts AG1 déjà posés et intacts.
[ "$(id -u)" = 0 ] || stop "partie bg-hub : root BG requis"
: "${FP_HUB:?FP_HUB requis (releve-hub, E14)}"; U=agent
python3 -I -c "import json,sys; sys.exit('$HOTE' in json.load(open('$E/enrollment.json'))['targets'])" || stop "$HOTE déjà inscrit"
for f in "$E/ssh/ag1_vm-operator.key" "$E/ssh/known_hosts_ag1" "$E/cibles/$HOTE.json"; do
  [ "$(stat -c '%U %a' "$f" 2>/dev/null)" = "$U 600" ] || stop "temps 1 absent ou altéré : $f (poser « bg » d'abord)"; done
cmp -s "$(dirname "$0")/cible-ameesh-agents-1.json" "$E/cibles/$HOTE.json" || stop "cible en place ≠ cible relue"
for f in "$E/ssh/hub_vm-veille.key" "$E/ssh/known_hosts_hub"; do [ ! -e "$f" ] || stop "déjà présent : $f"; done
[ -f "$CLE_HUB" ] && [ "$(stat -c '%U %a' "$CLE_HUB")" = "$U 600" ] || stop "clé source absente ou mal protégée : $CLE_HUB"
KHH=$(ssh-keyscan -T 10 -t ed25519 "$HUB_DEST" 2>/dev/null | grep ' ssh-ed25519 ') || stop "keyscan $HUB_DEST vide (pare-feu du hub ouvert à BG sur :22 ?)"
[ "$(printf '%s\n' "$KHH" | ssh-keygen -lf - | awk '{print $2}')" = "$FP_HUB" ] || stop "empreinte du hub ≠ FP_HUB"
if [ $APPLY = 0 ]; then echo "(à blanc) poserait : $E/ssh/hub_vm-veille.key (cmp puis shred), known_hosts_hub ($FP_HUB)"; exit 0; fi
TS=$(date -u +%Y%m%dT%H%M%SZ)-$$; RB=/root/ameesh-operator-8554-BG-HUB-$TS; install -d -m 700 "$RB"; sha256sum "$E/enrollment.json" > "$RB/enrollment.sha256"
install -m 600 -o $U -g $U "$CLE_HUB" "$E/ssh/hub_vm-veille.key"; cmp -s "$CLE_HUB" "$E/ssh/hub_vm-veille.key" || stop "copie de la clé hub différente"; shred -u "$CLE_HUB"
printf '%s\n' "$KHH" > "$RB/known_hosts_hub"; install -m 600 -o $U -g $U "$RB/known_hosts_hub" "$E/ssh/known_hosts_hub"
cmp -s <(sha256sum "$E/enrollment.json") "$RB/enrollment.sha256" || stop "enrollment.json modifié pendant la pose"
stat -c '%a %U:%G %n' "$E/ssh/hub_vm-veille.key" "$E/ssh/known_hosts_hub"
echo "pose BG partie hub faite ($RB). TS=$TS. Retour : retour-AG1-vm-operator.sh bg <TS du temps 1> retire aussi ces deux fichiers."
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
EFF=$(P "$REGLE_SQL"); echo "   R2 règle effective vm_probe@ameesh ← 10.78.0.11 (n°|fichier|ligne|type|adresse|auth|sûr) : ${EFF:-AUCUNE}"
case "$EFF" in
  *'|hostssl|'*'|scram-sha-256|t') echo "   R2 : première règle = hostssl SCRAM → PAS de H6";;
  *'|host|'*'|scram-sha-256|t') echo "   R2 : première règle = host SCRAM → PAS de H6 ; SSL non imposé côté serveur (DSN sslmode=require) : le refus sans SSL de « tests ag1 » sera une NOTE, pas un échec (impl-03 B2)";;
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
for f in /usr/local/sbin/ameesh-mode-veille /usr/local/sbin/ameesh-mode-veille-ssh /etc/sudoers.d/ameesh-vm-veille /etc/ssh/authorized_keys/$L /etc/ssh/sshd_config.d/55-ameesh-vm-veille.conf; do [ -e "$f" ] && echo "   PRÉSENT (écart) : $f"; done
echo "(relevé hub seul, aucun effet)"
EOS
;;
# ---------------------------------------------------------------------------------------------------
hub-enveloppeur)   # v3.16 : remplace SEULEMENT /usr/local/sbin/ameesh-mode-veille posé en v3.15 (AMEESH_REPLICATION_NOM).
RH "$MV" "${TS_HUB:?TS_HUB de la pose hub}" "$APPLY" <<'EOS'
set -euo pipefail; MV=$1; OPS=/root/ameesh-operator-8554-HUB-$2; APPLY=$3; W=/usr/local/sbin/ameesh-mode-veille
[ -d "$OPS" ] && [ -f "$W" ] || { echo "pose hub $OPS ou $W absente"; exit 1; }
grep -q 'AMEESH_REPLICATION_NOM=' "$W" && { echo "enveloppeur déjà corrigé"; exit 1; }
grep -qx 'manaty-mesh-1 .*primaire.*' <(sed -E 's/[[:space:]]+/ /g' "$(dirname "$MV")/noeuds.conf") || { echo "manaty-mesh-1 non primaire dans noeuds.conf"; exit 1; }
N=$(sed 's/^export AMEESH_REPLICATION_ATTENTE_TOURS=40 AMEESH_REPLICATION_ATTENTE_REVEIL=40$/& AMEESH_REPLICATION_NOM=manaty-mesh-1/' "$W")
[ "$(diff <(cat "$W") <(printf '%s\n' "$N") | grep -c '^[<>]')" = 2 ] || { echo "modification inattendue de l'enveloppeur"; exit 1; }
if [ "$APPLY" != 1 ]; then diff <(cat "$W") <(printf '%s\n' "$N") || true; echo "(à blanc)"; exit 0; fi
cp -p "$W" "$OPS/ameesh-mode-veille.avant-v316"; printf '%s\n' "$N" > "$OPS/ameesh-mode-veille.v316"; bash -n "$OPS/ameesh-mode-veille.v316"
install -m 755 -o root -g root "$OPS/ameesh-mode-veille.v316" "$W"; echo "enveloppeur v3.16 posé (avant : $OPS/ameesh-mode-veille.avant-v316)"
EOS
;;
hub-enveloppeur-sortir)   # v3.17 (réserve B impl-03 / mesh-design #240402) : la ligne « sortir » de l'enveloppeur posé passe à « sortir --pour ameesh-agents-1 ».
RH "$MV" "${TS_HUB:?TS_HUB de la pose hub}" "$APPLY" "${SHA_8557:?SHA_8557 (commit de #8557 contenant sortir --pour)}" <<'EOS'
set -euo pipefail; MV=$1; OPS=/root/ameesh-operator-8554-HUB-$2; APPLY=$3; SHA_8557=$4; W=/usr/local/sbin/ameesh-mode-veille
[ -d "$OPS" ] && [ -f "$W" ] || { echo "pose hub $OPS ou $W absente"; exit 1; }
grep -q 'AMEESH_REPLICATION_NOM=manaty-mesh-1' "$W" || { echo "enveloppeur sans v3.16 : hub-enveloppeur d'abord"; exit 1; }
grep -q -- 'sortir --pour ameesh-agents-1' "$W" && { echo "enveloppeur déjà en v3.17"; exit 1; }
# v3.17b (avis cx2 B) : preuve de VERSION, pas de texte : le fichier exécuté est celui du dépôt, et le dépôt contient #8557.
preuve_mv() { local R=/opt/ameesh/src F=deploy/serveur/replication/mode-veille.sh
  [ "$(readlink -f "$MV")" = "$R/$F" ] || { echo "$MV n'est pas $R/$F"; return 1; }
  git -C "$R" merge-base --is-ancestor "$SHA_8557" HEAD || { echo "$R ne contient pas #8557 ($SHA_8557)"; return 1; }
  git -C "$R" diff --quiet HEAD -- "$F" || { echo "$F modifié localement"; return 1; }
  [ -z "$(git -C "$R" status --porcelain -- "$F")" ] || { echo "$F non suivi ou modifié"; return 1; }
  echo "preuve sortir --pour : $F = HEAD $(git -C "$R" rev-parse --short HEAD) ⊇ #8557 $(git -C "$R" rev-parse --short "$SHA_8557")"; }
preuve_mv
VIEUX="  sortir) exec $MV sortir --raison \"vm-adapter #8029 #8554\" ;;"
NEUF="  sortir) exec $MV sortir --pour ameesh-agents-1 --raison \"vm-adapter #8029 #8554\" ;;"
[ "$(grep -cxF -- "$VIEUX" "$W")" = 1 ] || { echo "ligne sortir attendue absente ou multiple"; exit 1; }
N=$(awk -v v="$VIEUX" -v n="$NEUF" '$0==v{print n; next}{print}' "$W")
[ "$(diff <(cat "$W") <(printf '%s\n' "$N") | grep -c '^[<>]')" = 2 ] || { echo "modification inattendue de l'enveloppeur"; exit 1; }
if [ "$APPLY" != 1 ]; then diff <(cat "$W") <(printf '%s\n' "$N") || true; echo "(à blanc)"; exit 0; fi
cp -p "$W" "$OPS/ameesh-mode-veille.avant-v317"; printf '%s\n' "$N" > "$OPS/ameesh-mode-veille.v317"; bash -n "$OPS/ameesh-mode-veille.v317"
install -m 755 -o root -g root "$OPS/ameesh-mode-veille.v317" "$W"; echo "enveloppeur v3.17 posé (avant : $OPS/ameesh-mode-veille.avant-v317)"
EOS
;;
hub)      # Gestes root HUB H1-H5 : enveloppeur mode-veille + compte vm-veille à clé forcée (README vm-adapter
          # « Mode veille de la base » : contrôleur ≠ hub → commande SSH forcée ; sudoers à deux argv).
[ -f "$CLE_HUB.pub" ] || stop "clé publique hub_vm-veille absente : partie cle d'abord"
HPUB=$(awk '{print $2}' "$CLE_HUB.pub"); [[ $HPUB =~ ^[A-Za-z0-9+/]+=*$ ]] && [ "$(awk '{print $1}' "$CLE_HUB.pub")" = ssh-ed25519 ] || stop "clé hub illisible"
FROM_BG=${FROM_BG:?FROM_BG = adresse source de BG vue par le hub (relevé E14, ex. 10.77.0.6)}
RH "$MV" "$VLOGIN" "${SHA_8557:-}" <<'EOS' || stop "préalables hub"
set -euo pipefail; MV=$1; L=$2; SHA_8557=$3   # v3.16 : SHA_8557 transmis (absent du shell distant en v3.15)
[ "$(runuser -u postgres -- psql -XAt -c 'select pg_is_in_recovery()')" = f ] || { echo "ce nœud n'est pas primaire : STOP (jamais #7314)"; exit 1; }
[ "$(stat -c '%F %U' "$MV")" = "regular file root" ] && [ $(( 0$(stat -c '%a' "$MV") & 022 )) -eq 0 ] || { echo "$MV absent ou inscriptible"; exit 1; }
"$MV" etat | grep -qx 'mode=actif' || { echo "mode veille non « actif »"; exit 1; }
# #238024 : partie hub seulement après #8557 (entrer --pour) déployé sur le hub.
grep -q -- '--pour' "$MV" || { echo "$MV sans --pour : #8557 pas encore sur le hub, partie hub reportée"; exit 1; }
[ -n "${SHA_8557:-}" ] || { echo "SHA_8557 obligatoire (commit de #8557 actif en staging, mesh-design #238034)"; exit 1; }
git -C /opt/ameesh/src merge-base --is-ancestor "$SHA_8557" HEAD || { echo "/opt/ameesh/src ne contient pas #8557"; exit 1; }
# v3.17b (avis cx2 B) : le fichier exécuté est celui du dépôt (sortir --pour de #8557), pas une copie divergente.
[ "$(readlink -f "$MV")" = /opt/ameesh/src/deploy/serveur/replication/mode-veille.sh ] || { echo "$MV n'est pas le fichier du dépôt"; exit 1; }
git -C /opt/ameesh/src diff --quiet HEAD -- deploy/serveur/replication/mode-veille.sh || { echo "mode-veille.sh modifié localement"; exit 1; }
! getent passwd "$L" >/dev/null || { echo "compte $L existe"; exit 1; }
for f in /usr/local/sbin/ameesh-mode-veille /usr/local/sbin/ameesh-mode-veille-ssh /etc/sudoers.d/ameesh-vm-veille "/etc/ssh/authorized_keys/$L" /etc/ssh/sshd_config.d/55-ameesh-vm-veille.conf; do
  { [ ! -e "$f" ] && [ ! -L "$f" ]; } || { echo "présent : $f"; exit 1; }; done
sshd -t; command -v visudo >/dev/null
[ "$(sshd -T | awk '$1=="permituserenvironment"{print $2}')" = no ] || { echo "PermitUserEnvironment global ≠ no"; exit 1; }
[ -z "$(sshd -T -C "user=$L,host=localhost,addr=127.0.0.1" | awk '$1=="forcecommand" && $2!="none"')" ] || { echo "une ForceCommand capte déjà $L"; exit 1; }
echo "préalables hub OK"
EOS
[ $APPLY = 1 ] || { echo "(à blanc : aucun effet sur le hub)"; exit 0; }
TS=$(date -u +%Y%m%dT%H%M%SZ); OPSH=/root/ameesh-operator-8554-HUB-$TS
RH "$MV" "$VLOGIN" "$OPSH" "$HPUB" "$FROM_BG" <<'EOS'
set -euo pipefail; MV=$1; L=$2; OPS=$3; PUB="ssh-ed25519 $4"; FROM=$5; umask 077; install -d -m 700 "$OPS"
for u in root postgres; do sshd -T -C "user=$u,host=x,addr=127.0.0.1" | sort > "$OPS/sshd-avant-$u.txt"; done
# H1 compte non root, sans mot de passe, sans groupe supplémentaire
useradd --system --shell /bin/sh --home-dir /nonexistent --no-create-home --user-group "$L"; passwd -l "$L" >/dev/null
[ "$(id -nG "$L")" = "$L" ] || { echo "groupes inattendus"; exit 1; }
# H2 enveloppeur fixe (README vm-adapter, #238024) : deux argv exacts, attentes sous standby_timeout_s = 90.
# `entrer ameesh-agents-1` → mode-veille.sh entrer --pour ameesh-agents-1 (#8557 : 0 sans toucher la liste si
# l'autre candidate est en flux et rattrapée ; sinon liste vidée sans attendre les tours du mesh ; flock).
# `sortir ameesh-agents-1` → mode-veille.sh sortir --pour ameesh-agents-1 (v3.17 : seul ce sortir efface la marque de partante d'AG1, #8557).
cat > "$OPS/ameesh-mode-veille" <<SH
#!/bin/bash
# #8554 / #8557 : argv exacts « entrer ameesh-agents-1 » et « sortir ameesh-agents-1 » seulement.
set -euo pipefail
[ \$# -eq 2 ] && [ "\$2" = ameesh-agents-1 ] || exit 2
export AMEESH_REPLICATION_ATTENTE_TOURS=40 AMEESH_REPLICATION_ATTENTE_REVEIL=40 AMEESH_REPLICATION_NOM=manaty-mesh-1  # v3.16 : hostname ameesh-mesh-manaty ≠ noeuds.conf
case \$1 in
  entrer) exec $MV entrer --pour ameesh-agents-1 --raison "vm-adapter #8029 #8554" ;;
  sortir) exec $MV sortir --pour ameesh-agents-1 --raison "vm-adapter #8029 #8554" ;;   # v3.17 : efface la marque d'AG1 (#8557)
  *) exit 2 ;;
esac
SH
# H3 répartiteur de la clé forcée : SSH_ORIGINAL_COMMAND exactement l'un des deux argv, sinon refus
cat > "$OPS/ameesh-mode-veille-ssh" <<'SH'
#!/bin/bash
# #8554 : commande forcée de vm-veille ; aucun autre mot, aucun shell.
set -euo pipefail
case ${SSH_ORIGINAL_COMMAND:-} in
  "entrer ameesh-agents-1") exec /usr/bin/sudo -n /usr/local/sbin/ameesh-mode-veille entrer ameesh-agents-1 ;;
  "sortir ameesh-agents-1") exec /usr/bin/sudo -n /usr/local/sbin/ameesh-mode-veille sortir ameesh-agents-1 ;;
  *) echo "refus" >&2; exit 1 ;;
esac
SH
for f in ameesh-mode-veille ameesh-mode-veille-ssh; do bash -n "$OPS/$f"; install -m 755 -o root -g root "$OPS/$f" /usr/local/sbin/$f; done
# H4 sudoers : deux argv exacts
F="$OPS/ameesh-vm-veille.sudoers"
printf '%s\n' '# #8554 : mode veille de la base, deux argv seulement' \
  "$L ALL=(root) NOPASSWD:NOSETENV: /usr/local/sbin/ameesh-mode-veille entrer ameesh-agents-1, /usr/local/sbin/ameesh-mode-veille sortir ameesh-agents-1" > "$F"
visudo -cf "$F"; install -m 440 -o root -g root "$F" /etc/sudoers.d/ameesh-vm-veille; visudo -c >/dev/null
# H5 clé forcée (source BG seule) + Match sshd
[ -d /etc/ssh/authorized_keys ] || touch "$OPS/authorized_keys-dir-cree"
install -d -m 755 -o root -g root /etc/ssh/authorized_keys
printf 'restrict,from="%s",command="/usr/local/sbin/ameesh-mode-veille-ssh" %s vm-adapter-veille\n' "$FROM" "$PUB" > "$OPS/ak"
install -m 644 -o root -g root "$OPS/ak" "/etc/ssh/authorized_keys/$L"
FRAG="$OPS/55-ameesh-vm-veille.conf"
cat > "$FRAG" <<CONF
# #8554 : compte vm-veille (mode veille de la base, commande forcée), modèle sshd-match.example.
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
    ForceCommand /usr/local/sbin/ameesh-mode-veille-ssh
Match all
CONF
{ cat /etc/ssh/sshd_config; echo; cat "$FRAG"; } > "$OPS/t.conf"; sshd -t -f "$OPS/t.conf"
install -m 644 -o root -g root "$FRAG" /etc/ssh/sshd_config.d/55-ameesh-vm-veille.conf
retire() { mv /etc/ssh/sshd_config.d/55-ameesh-vm-veille.conf "$OPS/55-refuse.conf"; echo "$1 : drop-in retiré, rien rechargé"; exit 1; }
sshd -t || retire "sshd -t"
for u in root postgres; do sshd -T -C "user=$u,host=x,addr=127.0.0.1" | sort | cmp -s - "$OPS/sshd-avant-$u.txt" || retire "ECART sshd -T $u"; done
eff=$(sshd -T -C "user=$L,host=localhost,addr=127.0.0.1")
for kv in "authorizedkeysfile /etc/ssh/authorized_keys/$L" "forcecommand /usr/local/sbin/ameesh-mode-veille-ssh" "permittty no" "allowtcpforwarding no" "permitlisten none" "permituserenvironment no"; do
  printf '%s\n' "$eff" | grep -qxF "$kv" || retire "« $kv » absent"; done
sudo -l -U "$L" | grep -F 'NOPASSWD' 
echo "hub posé (reçus $OPS) ; reload ssh à suivre"
EOS
$HUB_SSH sleep 90 & HOLD=$!; sleep 2
RH <<<'systemctl reload ssh; systemctl is-active ssh'
RH <<<'true' && echo "root@hub OK après reload" || { echo "ALERTE root hub KO : session tenue PID $HOLD, retirer 55-ameesh-vm-veille.conf" >&2; wait "$HOLD"; exit 2; }
kill "$HOLD" 2>/dev/null || true; echo "TS_HUB=$TS"
;;
hub-pg-hba)   # H6(b) CONDITIONNEL (#238024) : seulement si la règle EFFECTIVE pour vm_probe@ameesh ← 10.78.0.11
              # n'est pas SCRAM. Ajoute « hostssl ameesh vm_probe 10.78.0.11/32 scram-sha-256 » AVANT la première
              # règle concurrente (PostgreSQL applique la première qui correspond ; avis cx2 v3), puis reload.
              # pg_hba_file_rules décrit le FICHIER, pas ce qui est chargé (avis cx2 v3.2) : la preuve est
              # (a) pg_conf_load_time avancé après le reload, puis (b) une connexion réelle de vm_probe depuis AG1,
              # SSL, identité scram-sha-256:vm_probe. Sinon restauration + reload. Préalable : passfile AG1 posé (G8).
R1 <<<'test -s /var/lib/ameesh-vm-remote/vm_probe.pgpass' || stop "passfile AG1 absent : passfile-de-ag3 d'abord (G8)"
# Codes de retour capturés hors errexit (avis cx2 v3.3). Avant H6, seuls deux résultats sont admis :
# un refus pg_hba de PostgreSQL (cas attendu), ou une connexion acceptée par une autre méthode/sans SSL.
# Toute autre erreur (ssh, délai, mot de passe, serveur absent) = STOP, rien posé.
rc=0; AVANT=$(preuve_ag1) || rc=$?; echo "connexion AG1 avant H6 (rc $rc) : $AVANT"
[ "$AVANT" != 'scram-sha-256:vm_probe|t' ] || stop "vm_probe passe déjà en SCRAM/SSL : H6 inutile"
case "$AVANT" in
  *'no pg_hba.conf entry for host "10.78.0.11", user "vm_probe"'*|*'pg_hba.conf rejects connection for host "10.78.0.11", user "vm_probe"'*) ;;
  *:vm_probe'|'[tf]) [ $rc = 0 ] || stop "résultat incohérent (rc $rc)";;
  *) stop "connexion AG1 en échec hors pg_hba : transport/authentification à lever d'abord";;
esac
RH "$REGLE_SQL" <<'EOS' || stop "H6 non applicable ou préalable faux"
set -euo pipefail; REGLE_SQL=$1; HBA=/etc/postgresql/17/main/pg_hba.conf
P() { runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -c "$1"; }
[ "$(P 'select pg_is_in_recovery()')" = f ] || { echo "non primaire"; exit 1; }
[ "$(P 'show hba_file')" = "$HBA" ] || { echo "hba_file ≠ $HBA"; exit 1; }
! grep -qE '^[[:space:]]*hostssl[[:space:]]+ameesh[[:space:]]+vm_probe[[:space:]]+10\.78\.0\.11/32' $HBA || { echo "ligne vm_probe déjà présente"; exit 1; }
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
TS=$(date -u +%Y%m%dT%H%M%SZ); OPS=/root/ameesh-operator-8554-HBA-$TS
RH "$OPS" "$REGLE_SQL" <<'EOS' || stop "H6 non posé (voir ci-dessus)"
set -euo pipefail; OPS=$1; REGLE_SQL=$2; HBA=/etc/postgresql/17/main/pg_hba.conf; umask 077; install -d -m 700 "$OPS"
P() { runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -c "$1"; }
recharge() { local t0; t0=$(P 'select pg_conf_load_time()'); pg_ctlcluster 17 main reload   # signal TRAITÉ ?
  for i in $(seq 20); do [ "$(P "select pg_conf_load_time() > '$t0'::timestamptz")" = t ] && return 0; sleep 1; done
  echo "reload NON traité en 20 s"; return 1; }
C='# #8554 H6(b) : vm_probe depuis AG1 seulement (adaptateur VM)'; R='hostssl ameesh vm_probe 10.78.0.11/32 scram-sha-256'
cp -p "$HBA" "$OPS/pg_hba.conf.avant"
EFF=$(P "$REGLE_SQL"); N=$(echo "$EFF" | cut -s -d'|' -f3)
if [ -n "$N" ]; then awk -v n="$N" -v c="$C" -v r="$R" 'NR==n{print c; print r} {print}' "$OPS/pg_hba.conf.avant" > "$OPS/pg_hba.conf.neuf"
else { cat "$OPS/pg_hba.conf.avant"; printf '%s\n' "$C" "$R"; } > "$OPS/pg_hba.conf.neuf"; fi
cat "$OPS/pg_hba.conf.neuf" > "$HBA"
[ "$(P 'select count(*) from pg_hba_file_rules where error is not null')" = 0 ] || { cp -p "$OPS/pg_hba.conf.avant" "$HBA"; echo "pg_hba invalide : restauré, rien rechargé"; exit 1; }
restaure() { cp -p "$OPS/pg_hba.conf.avant" "$HBA"; recharge || true; echo "$1 : pg_hba restauré et rechargé"; exit 1; }
recharge || restaure "reload non prouvé"
APRES=$(P "$REGLE_SQL"); echo "règle effective (fichier) après : $APRES"
case "$APRES" in *"|$HBA|"*'|hostssl|10.78.0.11|scram-sha-256|t') ;; *) restaure "la règle du fichier n'est pas H6";; esac
echo "rechargé (pg_conf_load_time avancé)"
EOS
# Tout échec après pose (refus, transport, délai) passe par la restauration : jamais de sortie errexit ici.
rc=0; APRES=$(preuve_ag1) || rc=$?; echo "connexion AG1 après H6 (rc $rc) : $APRES"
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
echo "H6 posé et prouvé par connexion réelle (reçu $OPS ; retour : retour-AG1-vm-operator.sh hub-pg-hba $TS)"
;;
*) stop "partie inconnue : $PARTIE";;
esac
