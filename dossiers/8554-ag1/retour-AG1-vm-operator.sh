#!/bin/bash
# #8554 — retour arrière de la pose AG1 (miroir de pose-AG1-vm-operator.sh ; repris de retour-AG3 v4.4).
# Ordre : BG d'abord (la cible n'est référencée par aucune inscription : sans effet sur le worker), puis AG1.
# Le rôle DB vm_probe N'EST PAS touché (il sert AG3) : seul le passfile d'AG1 est détruit.
# Préalable absolu : AG1 absent de /etc/ameesh-vm-adapter/enrollment.json (sinon STOP : retirer d'abord
# l'inscription par son propre retour, jamais une cible inscrite dont la VM serait arrêtée).
#   sudo ./retour-AG1-vm-operator.sh [--dry-run|--apply] bg <TS BG>    # root BG
#   ./retour-AG1-vm-operator.sh [--dry-run|--apply] ag1 <TS AG1>       # agent@BG -> root@AG1
#   HUB_SSH='<route root hub>' ./retour-AG1-vm-operator.sh [--dry-run|--apply] hub <TS HUB>  # root hub
#   HUB_SSH='<route root hub>' ./retour-AG1-vm-operator.sh [--dry-run|--apply] hub-pare-feu <TS HUBFW>  # v3.13, EN DERNIER
#   HUB_SSH='<route root hub>' ./retour-AG1-vm-operator.sh [--dry-run|--apply] hub-pg-hba <TS HBA>  # si H6 posé ; AVANT ag1 (v3.3)
# v2 : ordre BG, AG1, puis hub. Le hub n'est retiré que si le mode veille est « actif » (aucune dette de
# veille) ; sinon STOP : la liste synchrone se rétablit d'abord par `mode-veille.sh sortir` (jamais #7314).
set -euo pipefail
AG1=78.232.56.22; E=/etc/ameesh-vm-adapter; L=vm-operator
APPLY=0
case ${1:-} in --apply) APPLY=1; shift;; --dry-run) shift;; esac
PARTIE=${1:?partie bg|ag1|hub|hub-pg-hba|hub-pare-feu}; TS=${2:?TS de la pose (reçus)}
stop() { echo "STOP: $*" >&2; exit 2; }
python3 -I -c "import json,sys; sys.exit('ameesh-agents-1' in json.load(open('$E/enrollment.json'))['targets'])" 2>/dev/null \
  || stop "AG1 est inscrit dans enrollment.json (ou illisible) : retirer d'abord l'inscription"
case $PARTIE in
bg)
  [ "$(id -u)" = 0 ] || stop "root BG requis"
  RB=/root/ameesh-operator-8554-BG-$TS; [ -d "$RB" ] || stop "reçus BG $RB absents"
  echo "état BG :"; for f in $E/ssh/ag1_vm-operator.key $E/ssh/known_hosts_ag1 $E/ssh/hub_vm-veille.key $E/ssh/known_hosts_hub $E/cibles/ameesh-agents-1.json; do [ -e "$f" ] && echo "  présent $f"; done; true
  [ $APPLY = 1 ] || { echo "(à blanc, aucun effet)"; exit 0; }
  rm -f $E/cibles/ameesh-agents-1.json $E/ssh/known_hosts_ag1 $E/ssh/known_hosts_hub
  for k in $E/ssh/ag1_vm-operator.key $E/ssh/hub_vm-veille.key; do [ -f "$k" ] && shred -u "$k"; done
  cmp -s <(sha256sum $E/enrollment.json) "$RB/enrollment.sha256" && echo "enrollment.json identique à avant pose" || echo "NOTE : enrollment.json a changé depuis la pose (autre geste) — sans AG1, vérifié"
  ls -1 $E/ssh $E/cibles; echo "retour BG ok"
  ;;
ag1)
  OPS=/root/ameesh-operator-8554-AG1-$TS
  R() { ssh -F none -o BatchMode=yes -o ConnectTimeout=10 "root@$AG1" bash -s -- "$@"; }
  # Lecture + contrôle de non-dérive des ACL AVANT toute mutation (aussi à blanc).
  R "$OPS" "$L" <<'EOS' || stop "état AG1 non conforme pour un retour : rien effacé"
set -u; OPS=$1; L=$2; B=/home/ameesh; P="$B $B/.local $B/.local/share $B/.local/share/ameesh"
[ -d "$OPS" ] || { echo "reçus $OPS absents"; exit 1; }
echo "état avant retour :"
for f in /home/ameesh/.config/systemd/user/ameesh-vm-health.timer /var/lib/ameesh-vm-health /etc/ameesh-vm-adapter \
         /var/lib/ameesh-vm-remote /etc/sudoers.d/ameesh-vm-operator /etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf \
         /etc/ssh/authorized_keys/$L /opt/ameesh-vm-adapter /etc/systemd/journald.conf.d/persistent.conf; do [ -e "$f" ] && echo "  présent $f"; done
getent passwd "$L" >/dev/null && echo "  compte $L"
if [ -f "$OPS/acl-parents.apres" ]; then
  getfacl -p $P 2>/dev/null | cmp -s - "$OPS/acl-parents.apres" || { echo "ACL en dérive depuis la pose : STOP"; exit 1; }
  echo "  ACL conformes au reçu après pose"
else
  for d in $P; do getfacl -p "$d" | grep -q "^user:$L:" && { echo "ACL $L sans reçu sur $d : STOP"; exit 1; }; done; echo "  aucune ACL $L (pose arrêtée avant l'étape 8)"
fi
[ -f "$OPS/journald-pose" ] && echo "  journald posé par #8554 : sera retiré" || echo "  journald non touché par #8554 : laissé"
true
EOS
  [ $APPLY = 1 ] || { echo "(à blanc, aucun effet)"; exit 0; }
  R "$OPS" "$L" <<'EOS'
set -eu; OPS=$1; L=$2; B=/home/ameesh; P="$B $B/.local $B/.local/share $B/.local/share/ameesh"
# 9. minuteur et service utilisateur d'ameesh (traités séparément)
U=/home/ameesh/.config/systemd/user
if [ -e $U/ameesh-vm-health.timer ]; then systemctl --user -M ameesh@ disable --now ameesh-vm-health.timer; fi
if [ -e $U/ameesh-vm-health.service ]; then systemctl --user -M ameesh@ stop ameesh-vm-health.service || true; fi
rm -f $U/ameesh-vm-health.timer $U/ameesh-vm-health.service; systemctl --user -M ameesh@ daemon-reload
systemctl --user -M ameesh@ reset-failed ameesh-vm-health.service ameesh-vm-health.timer 2>/dev/null || true
# 8. ACL : restauration bornée depuis le reçu (setfacl --restore), puis égalité au reçu avant
if [ -f "$OPS/acl-parents.avant" ]; then
  (cd / && setfacl --restore="$OPS/acl-parents.avant")
  getfacl -p $P | cmp -s - "$OPS/acl-parents.avant" || { echo "ACL ≠ reçu avant après restauration"; exit 1; }
  stat -c '%a %U:%G %n' $P | cmp -s - "$OPS/acl-parents.mode.avant" || { echo "modes ≠ reçu avant"; exit 1; }
fi
if [ -f "$OPS/paquet-acl-pose" ]; then DEBIAN_FRONTEND=noninteractive apt-get remove -y -q acl >/dev/null; fi
# 7. cartes + passfile (détruit, le rôle vm_probe reste) ; 6. sudoers ; 5. sshd + clé dédiée
[ -f /var/lib/ameesh-vm-remote/vm_probe.pgpass ] && shred -u /var/lib/ameesh-vm-remote/vm_probe.pgpass
rm -rf /etc/ameesh-vm-adapter /var/lib/ameesh-vm-health
rm -f /etc/sudoers.d/ameesh-vm-operator; visudo -c >/dev/null
rm -f /etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf "/etc/ssh/authorized_keys/$L"; sshd -t
if [ -f "$OPS/authorized_keys-dir-cree" ]; then rmdir /etc/ssh/authorized_keys 2>/dev/null || echo "/etc/ssh/authorized_keys non vide : gardé"; fi
# 4. journald : retiré seulement s'il a été posé par #8554 (le journal déjà écrit reste sur disque)
if [ -f "$OPS/journald-pose" ]; then
  rm -f /etc/systemd/journald.conf.d/persistent.conf
  [ -f "$OPS/journald-dir-cree" ] && rmdir /etc/systemd/journald.conf.d 2>/dev/null || true
  systemctl restart systemd-journald
fi
# 1-3. compte et états, code
if getent passwd "$L" >/dev/null; then pkill -u "$L" || true; userdel "$L"; fi
getent group "$L" >/dev/null && groupdel "$L" || true
rm -rf /var/lib/ameesh-vm-remote /opt/ameesh-vm-adapter
! getent passwd "$L" && [ ! -e /etc/ameesh-vm-adapter ] && [ ! -e /opt/ameesh-vm-adapter ] && echo "retour AG1 ok (reçus gardés : $OPS)"
EOS
  # Reload sous session root tenue (même garde qu'à la pose).
  ssh -F none -o BatchMode=yes "root@$AG1" sleep 90 & HOLD=$!; sleep 2
  R <<<'systemctl reload ssh; systemctl is-active ssh'
  R <<<'true' && echo "root@AG1 OK après retour" || echo "ALERTE : root@AG1 KO après reload (session tenue PID $HOLD)"
  kill "$HOLD" 2>/dev/null || true
  ;;
hub)
  [ -n "${HUB_SSH:-}" ] || stop "HUB_SSH requis"
  MV=${MV:-/opt/ameesh/src/deploy/serveur/replication/mode-veille.sh}; OPSH=/root/ameesh-operator-8554-HUB-$TS
  RH() { { printf 'set -- '; printf '%q ' "$@"; printf '\n'; cat; } | $HUB_SSH bash -s; }
  RH "$MV" "$OPSH" <<'EOS' || stop "hub non conforme pour un retour : rien effacé"
set -u; MV=$1; OPS=$2; [ -d "$OPS" ] || { echo "reçus $OPS absents"; exit 1; }
"$MV" etat | grep -qx 'mode=actif' || { echo "mode veille non actif : rétablir d'abord la liste (sortir)"; exit 1; }
for f in /usr/local/sbin/ameesh-mode-veille /usr/local/sbin/ameesh-mode-veille-ssh /etc/sudoers.d/ameesh-vm-veille /etc/ssh/authorized_keys/vm-veille /etc/ssh/sshd_config.d/55-ameesh-vm-veille.conf; do [ -e "$f" ] && echo "  présent $f"; done
getent passwd vm-veille >/dev/null && echo "  compte vm-veille"; true
EOS
  [ $APPLY = 1 ] || { echo "(à blanc, aucun effet)"; exit 0; }
  RH "$OPSH" <<'EOS'
set -eu; OPS=$1
rm -f /etc/ssh/sshd_config.d/55-ameesh-vm-veille.conf /etc/ssh/authorized_keys/vm-veille; sshd -t
if [ -f "$OPS/authorized_keys-dir-cree" ]; then rmdir /etc/ssh/authorized_keys 2>/dev/null || echo "/etc/ssh/authorized_keys non vide : gardé"; fi
rm -f /etc/sudoers.d/ameesh-vm-veille; visudo -c >/dev/null
rm -f /usr/local/sbin/ameesh-mode-veille-ssh /usr/local/sbin/ameesh-mode-veille
if getent passwd vm-veille >/dev/null; then pkill -u vm-veille || true; userdel vm-veille; fi
getent group vm-veille >/dev/null && groupdel vm-veille || true
echo "retour hub ok (reçus gardés : $OPS)"
EOS
  $HUB_SSH sleep 90 & HOLD=$!; sleep 2
  RH <<<'systemctl reload ssh; systemctl is-active ssh'
  RH <<<'true' && echo "root@hub OK après retour" || echo "ALERTE : root hub KO après reload (session tenue PID $HOLD)"
  kill "$HOLD" 2>/dev/null || true
  ;;
hub-pare-feu)   # inverse de H0 (v3.13) : drapeau retiré, service relancé → BG-IN = 5432 + DROP. Le script #9601 reste
               # installé (sans drapeau, comportement d'avant). Le pair BG est retiré puis remis (coupure de quelques secondes).
  [ -n "${HUB_SSH:-}" ] || stop "HUB_SSH requis"
  RHF() { { printf 'set -- '; printf '%q ' "$@"; printf '\n'; cat; } | $HUB_SSH bash -s; }
  RHF "/root/ameesh-operator-8554-HUBFW-$TS" "$APPLY" <<'EOS'
set -euo pipefail; OPS=$1; APPLY=$2; F=/etc/ameesh-bg-peer/ssh-veille
[ -d "$OPS" ] || { echo "reçus $OPS absents"; exit 1; }
getent passwd vm-veille >/dev/null && { echo "compte vm-veille présent : retour « hub » d'abord"; exit 1; }
echo "drapeau : $([ -e "$F" ] && echo présent || echo absent)"; iptables -w 5 -S BG-IN | tail -n +2
[ "$APPLY" = 1 ] || { echo "(à blanc, aucun effet)"; exit 0; }
rm -f "$F"; systemctl restart ameesh-bg-peer.service
[ "$(iptables -w 5 -S BG-IN | tail -n +2)" = "$(printf '%s\n%s' '-A BG-IN -d 10.77.0.1/32 -p tcp -m tcp --dport 5432 -j ACCEPT' '-A BG-IN -j DROP')" ] || { echo "BG-IN inattendue après retour"; exit 1; }
wg show wg0 allowed-ips | grep -q '10.77.0.6/32' || { echo "pair BG absent après relance"; exit 1; }
echo "retour H0 ok côté hub : BG-IN d'origine, pair BG présent"
EOS
  # v3.14 (avis cx2) : retour vérifié depuis BG : 5432 rejoint, 22 de nouveau fermé.
  [ $APPLY = 1 ] || exit 0
  ok5432=0; for i in 1 2 3; do timeout 10 bash -c "echo > /dev/tcp/10.77.0.1/5432" 2>/dev/null && { ok5432=1; break; }; sleep 5; done
  ssh-keyscan -T 5 -t ed25519 10.77.0.1 2>/dev/null | grep -q ' ssh-ed25519 ' && ferme22=0 || ferme22=1
  [ $ok5432 = 1 ] && [ $ferme22 = 1 ] || stop "retour H0 NON prouvé depuis BG (:5432=$ok5432, :22 fermé=$ferme22)"
  echo "retour H0 prouvé depuis BG : :5432 joignable, :22 fermé"
  ;;
hub-pg-hba)   # inverse de H6(b) : retire SEULEMENT les 2 lignes de #8554 (commentaire + règle, consécutives,
              # chacune présente une fois) ; tout autre changement ultérieur du fichier est conservé (avis cx2 v3).
  [ -n "${HUB_SSH:-}" ] || stop "HUB_SSH requis"
  { printf 'set -- %q %q\n' "/root/ameesh-operator-8554-HBA-$TS" "$APPLY"; cat <<'EOS'; } | $HUB_SSH bash -s
set -euo pipefail; OPS=$1; APPLY=$2; HBA=/etc/postgresql/17/main/pg_hba.conf
P() { runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -c "$1"; }
recharge() { local t0; t0=$(P 'select pg_conf_load_time()'); pg_ctlcluster 17 main reload   # signal TRAITÉ ?
  for i in $(seq 20); do [ "$(P "select pg_conf_load_time() > '$t0'::timestamptz")" = t ] && return 0; sleep 1; done
  echo "reload NON traité en 20 s"; return 1; }
C='# #8554 H6(b) : vm_probe depuis AG1 seulement (adaptateur VM)'; R='hostssl ameesh vm_probe 10.78.0.11/32 scram-sha-256'
[ -d "$OPS" ] || { echo "reçu H6 absent"; exit 1; }
[ "$(grep -cxF "$C" "$HBA")" = 1 ] && [ "$(grep -cxF "$R" "$HBA")" = 1 ] || { echo "lignes #8554 absentes ou en double : STOP, lecture humaine"; exit 1; }
nc=$(grep -nxF "$C" "$HBA" | cut -d: -f1); nr=$(grep -nxF "$R" "$HBA" | cut -d: -f1)
[ $((nc + 1)) = "$nr" ] || { echo "lignes #8554 non consécutives : STOP, lecture humaine"; exit 1; }
[ "$APPLY" = 1 ] || { echo "(à blanc) retirerait les lignes $nc-$nr de $HBA, rien d'autre"; exit 0; }
cp -p "$HBA" "$OPS/pg_hba.conf.avant-retour"
awk -v a="$nc" -v b="$nr" 'NR!=a && NR!=b' "$OPS/pg_hba.conf.avant-retour" > "$OPS/pg_hba.conf.retour"; cat "$OPS/pg_hba.conf.retour" > "$HBA"
[ "$(P 'select count(*) from pg_hba_file_rules where error is not null')" = 0 ] || { cp -p "$OPS/pg_hba.conf.avant-retour" "$HBA"; echo "pg_hba invalide : remis, rien rechargé"; exit 1; }
recharge || { echo "ALERTE : fichier sans H6 mais reload non prouvé"; exit 1; }
[ "$(P "select count(*) from pg_hba_file_rules where 'vm_probe' = any(user_name) and address = '10.78.0.11'")" = 0 ] && echo "H6 retiré du fichier (2 lignes), reload traité" || { echo "ALERTE : règle H6 encore dans le fichier"; exit 1; }
EOS
  # Preuve sur la règle CHARGÉE (avis cx2 v3.2) : connexion réelle de vm_probe depuis AG1, si son passfile est
  # encore là (d'où l'ordre du retour : H6 AVANT la partie ag1). Attendu : refus HBA de PostgreSQL.
  [ "$APPLY" = 1 ] || exit 0
  out=$(ssh -F none -o BatchMode=yes -o ConnectTimeout=10 "root@$AG1" bash -s <<'EOS' 2>&1; echo "rc=$?"
test -s /var/lib/ameesh-vm-remote/vm_probe.pgpass || { echo "PASSFILE-ABSENT"; exit 0; }
runuser -u vm-operator -- psql "$(python3 -I -c 'import json;print(json.load(open("/etc/ameesh-vm-adapter/remote-database.json"))["dsn"])') connect_timeout=10" -X -At -c "select system_user"
EOS
)
  case "$out" in
    *PASSFILE-ABSENT*) echo "NOTE : passfile AG1 déjà détruit, refus non prouvable par connexion";;
    *'no pg_hba.conf entry for host "10.78.0.11", user "vm_probe"'*|*'pg_hba.conf rejects connection for host "10.78.0.11", user "vm_probe"'*) echo "OK   vm_probe refusé par pg_hba (règle chargée sans H6)";;
    *'scram-sha-256:vm_probe'*) echo "NOTE : vm_probe encore accepté, par une AUTRE règle que H6 (H6 absent du fichier rechargé) : lecture humaine"; exit 1;;
    *) echo "ALERTE : résultat inattendu : $(echo "$out" | head -3)"; exit 1;;
  esac
  ;;
*) stop "partie inconnue";;
esac
