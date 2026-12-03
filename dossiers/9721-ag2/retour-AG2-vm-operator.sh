#!/bin/bash
# #9721 — retour arrière de la pose AG2 (miroir de pose-AG2-vm-operator.sh ; repris du retour AG1 #8554 v3.19).
# Ordre : inscription (activer : retrait du hook par PR home fusionnée et VÉRIFIÉ, puis désinscription) d'abord si elle a eu lieu, puis BG, puis hub-pg-hba (si H6 posé) AVANT ag2 — la preuve par
# refus réel de vm_probe exige le passfile d'AG2 encore en place (modèle AG1 v3.19 § 5 « 1 bis ») —, puis ag2, et hub-ag2 en dernier.
# Le rôle DB vm_probe N'EST PAS touché (il sert AG1 et AG3) : seul le passfile d'AG2 est détruit.
# Pièces PARTAGÉES avec AG1, jamais retirées ici : clé hub_vm-veille et known_hosts_hub (BG), compte vm-veille,
# clé forcée et drop-in sshd du hub ; hub-ag2 ne fait que remettre les 3 fichiers d'avant l'extension (AG1 seul).
#   sudo ./retour-AG2-vm-operator.sh [--dry-run|--apply] activer <TS>     # root BG : retire AG2 de l'inscription
#   sudo ./retour-AG2-vm-operator.sh [--dry-run|--apply] bg <TS BG>       # root BG
#   HUB_SSH='<route root hub>' ./retour-AG2-vm-operator.sh [--dry-run|--apply] hub-pg-hba <TS HBA>  # si H6 posé, AVANT ag2
#   ./retour-AG2-vm-operator.sh [--dry-run|--apply] ag2 <TS AG2>          # agent@BG -> root@AG2
#   HUB_SSH='<route root hub>' ./retour-AG2-vm-operator.sh [--dry-run|--apply] hub-ag2 <TS HUB>     # root hub
set -euo pipefail
AG2=78.232.60.1; E=${ADAPTER_ETC:-/etc/ameesh-vm-adapter}; L=vm-operator   # ADAPTER_ETC : simulateur seulement
APPLY=0
case ${1:-} in --apply) APPLY=1; shift;; --dry-run) shift;; esac
PARTIE=${1:?partie activer|bg|ag2|hub-ag2|hub-pg-hba}; TS=${2:?TS de la pose (reçus)}
stop() { echo "STOP: $*" >&2; exit 2; }
[ "$PARTIE" = activer ] || python3 -I -c "import json,sys; sys.exit('ameesh-agents-2' in json.load(open('$E/enrollment.json'))['targets'])" 2>/dev/null \
  || stop "AG2 est inscrit dans enrollment.json (ou illisible) : retirer d'abord l'inscription (partie activer)"
case $PARTIE in
bg)
  [ "$(id -u)" = 0 ] || stop "root BG requis"
  RB=/root/ameesh-operator-9721-BG-$TS; [ -d "$RB" ] || stop "reçus BG $RB absents"
  # #9721 : la clé hub_vm-veille et known_hosts_hub servent AUSSI AG1 : jamais touchées ici.
  echo "état BG :"; for f in $E/ssh/ag2_vm-operator.key $E/ssh/known_hosts_ag2 $E/cibles/ameesh-agents-2.json; do [ -e "$f" ] && echo "  présent $f"; done; true
  [ $APPLY = 1 ] || { echo "(à blanc, aucun effet)"; exit 0; }
  rm -f $E/cibles/ameesh-agents-2.json $E/ssh/known_hosts_ag2
  [ -f $E/ssh/ag2_vm-operator.key ] && shred -u $E/ssh/ag2_vm-operator.key
  cmp -s <(sha256sum $E/enrollment.json) "$RB/enrollment.sha256" && echo "enrollment.json identique à avant pose" || echo "NOTE : enrollment.json a changé depuis la pose (autre geste) — sans AG2, vérifié"
  ls -1 $E/ssh $E/cibles; echo "retour BG ok"
  ;;
ag2)
  OPS=/root/ameesh-operator-9721-AG2-$TS
  R() { ssh -F none -o BatchMode=yes -o ConnectTimeout=10 "root@$AG2" bash -s -- "$@"; }
  # Lecture + contrôle de non-dérive des ACL AVANT toute mutation (aussi à blanc).
  R "$OPS" "$L" <<'EOS' || stop "état AG2 non conforme pour un retour : rien effacé"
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
[ -f "$OPS/journald-pose" ] && echo "  journald posé par #9721 : sera retiré" || echo "  journald non touché par #9721 : laissé"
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
# 4. journald : retiré seulement s'il a été posé par #9721 (le journal déjà écrit reste sur disque)
if [ -f "$OPS/journald-pose" ]; then
  rm -f /etc/systemd/journald.conf.d/persistent.conf
  [ -f "$OPS/journald-dir-cree" ] && rmdir /etc/systemd/journald.conf.d 2>/dev/null || true
  systemctl restart systemd-journald
fi
# 1-3. compte et états, code
if getent passwd "$L" >/dev/null; then pkill -u "$L" || true; userdel "$L"; fi
getent group "$L" >/dev/null && groupdel "$L" || true
rm -rf /var/lib/ameesh-vm-remote /opt/ameesh-vm-adapter
! getent passwd "$L" && [ ! -e /etc/ameesh-vm-adapter ] && [ ! -e /opt/ameesh-vm-adapter ] && echo "retour AG2 ok (reçus gardés : $OPS)"
EOS
  # Reload sous session root tenue (même garde qu'à la pose).
  ssh -F none -o BatchMode=yes "root@$AG2" sleep 90 & HOLD=$!; sleep 2
  R <<<'systemctl reload ssh; systemctl is-active ssh'
  R <<<'true' && echo "root@AG2 OK après retour" || echo "ALERTE : root@AG2 KO après reload (session tenue PID $HOLD)"
  kill "$HOLD" 2>/dev/null || true
  ;;
activer)  # ROOT BG : retire targets[ameesh-agents-2] de l'inscription. v4.1 (cx2 #242626 B1) : ORDRE INVERSE DE LA POSE —
          # 1) une PR home RE-retire lifecycle_hook de la carte d'AG2 et est fusionnée ; 2) la carte du canon EFFECTIF
          #    (fetch + HEAD = origin/main + SHA_GARDE_9721 = fusion de cette PR) est vérifiée SANS hook ; 3) seulement alors,
          #    désinscription. PR non fusionnée, canon pas à jour, fetch KO = STOP SANS désinscrire (AG2 reste inscrit et outillé).
          # AG2 doit aussi être ALLUMÉ (on ne désinscrit pas une VM arrêtée — la réveiller d'abord par l'adaptateur).
  python3 -I -c "import json,sys; sys.exit(0 if 'ameesh-agents-2' in json.load(open('$E/enrollment.json'))['targets'] else 1)" || { echo "AG2 non inscrit : rien à faire"; exit 0; }
  G="$(dirname "$0")/pose-AG2-vm-operator.sh"
  if [ "$(id -u)" = 0 ]; then runuser -u agent -- env SHA_GARDE_9721="${SHA_GARDE_9721:-}" HOME=/home/agent "$G" garde-hook; else "$G" garde-hook; fi \
    || { echo "STOP (rc 3) : la carte d'AG2 porte encore le hook (ou canon non vérifiable) : PR home de retrait à fusionner, canon à synchroniser, SHA_GARDE_9721 = sa fusion ; AUCUNE désinscription" >&2; exit 3; }
  [ "$(id -u)" = 0 ] || stop "root BG requis"
  python3 -I -c "import json,sys; sys.exit(0 if 'ameesh-agents-2' in json.load(open('$E/enrollment.json'))['targets'] else 1)" || { echo "AG2 non inscrit : rien à faire"; exit 0; }
  ssh -F none -o BatchMode=yes -o ConnectTimeout=8 "root@$AG2" true || stop "AG2 injoignable : ne pas désinscrire une VM arrêtée"
  [ $APPLY = 1 ] || { echo "(à blanc) retirerait ameesh-agents-2 de enrollment.json (sauvegarde avant)"; exit 0; }
  cp -p $E/enrollment.json $E/enrollment.json.avant-retour-9721-$TS
  /opt/ameesh-vm-adapter/venv/bin/python -I - $E/enrollment.json <<'PY2'
import json, os, sys, tempfile
from ameesh import vm_adapter
f = sys.argv[1]; live = json.load(open(f)); del live['targets']['ameesh-agents-2']
vm_adapter.enrollment(live, local_host='bureau-goal')
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(f), prefix='.enrollment.')
with os.fdopen(fd, 'w') as o: json.dump(live, o, indent=2, ensure_ascii=False); o.write('\n')
st = os.stat(f); os.chown(tmp, st.st_uid, st.st_gid); os.chmod(tmp, 0o600); os.replace(tmp, f)
print('targets =', sorted(live['targets']))
PY2
  echo "AG2 désinscrit APRÈS la garde vérifiée (carte sans hook au canon effectif)"
  ;;
hub-ag2)  # root hub : remet l'enveloppeur, le répartiteur et le sudoers d'AVANT l'extension (AG1 seul), depuis les reçus.
  [ -n "${HUB_SSH:-}" ] || stop "HUB_SSH requis"
  MV=${MV:-/opt/ameesh/src/deploy/serveur/replication/mode-veille.sh}; OPSH=/root/ameesh-operator-9721-HUB-$TS
  { printf 'set -- %q %q %q\n' "$MV" "$OPSH" "$APPLY"; cat <<'EOS'; } | $HUB_SSH bash -s || stop "hub non conforme pour un retour"
set -euo pipefail; MV=$1; OPS=$2; APPLY=$3
[ -d "$OPS" ] && [ -f "$OPS/avant.sha256" ] || { echo "reçus $OPS absents"; exit 1; }
"$MV" etat | grep -qx 'mode=actif' || { echo "mode veille non actif : rétablir d'abord (sortir --pour)"; exit 1; }
! "$MV" etat | grep -qi 'ameesh-agents-2' || { echo "marque/dette ameesh-agents-2 présente : sortir --pour ameesh-agents-2 d'abord"; exit 1; }
[ "$APPLY" = 1 ] || { echo "(à blanc) remettrait les 3 fichiers d'avant (AG1 seul)"; exit 0; }
install -m 440 -o root -g root "$OPS/avant/ameesh-vm-veille" /etc/sudoers.d/ameesh-vm-veille; visudo -c >/dev/null
install -m 755 -o root -g root "$OPS/avant/ameesh-mode-veille" /usr/local/sbin/ameesh-mode-veille
install -m 755 -o root -g root "$OPS/avant/ameesh-mode-veille-ssh" /usr/local/sbin/ameesh-mode-veille-ssh
sha256sum -c --quiet "$OPS/avant.sha256" && echo "retour hub-ag2 ok : fichiers = avant extension"
EOS
  ;;
hub-pg-hba)   # inverse de H6(b) : retire SEULEMENT les 2 lignes de #9721 (commentaire + règle, consécutives,
              # chacune présente une fois) ; tout autre changement ultérieur du fichier est conservé (avis cx2 v3).
  [ -n "${HUB_SSH:-}" ] || stop "HUB_SSH requis"
  { printf 'set -- %q %q\n' "/root/ameesh-operator-9721-HBA-$TS" "$APPLY"; cat <<'EOS'; } | $HUB_SSH bash -s
set -euo pipefail; OPS=$1; APPLY=$2; HBA=/etc/postgresql/17/main/pg_hba.conf
P() { runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -c "$1"; }
recharge() { local t0; t0=$(P 'select pg_conf_load_time()'); pg_ctlcluster 17 main reload   # signal TRAITÉ ?
  for i in $(seq 20); do [ "$(P "select pg_conf_load_time() > '$t0'::timestamptz")" = t ] && return 0; sleep 1; done
  echo "reload NON traité en 20 s"; return 1; }
C='# #9721 H6(b) : vm_probe depuis AG2 seulement (adaptateur VM)'; R='hostssl ameesh vm_probe 10.78.0.12/32 scram-sha-256'
[ -d "$OPS" ] || { echo "reçu H6 absent"; exit 1; }
[ "$(grep -cxF "$C" "$HBA")" = 1 ] && [ "$(grep -cxF "$R" "$HBA")" = 1 ] || { echo "lignes #9721 absentes ou en double : STOP, lecture humaine"; exit 1; }
nc=$(grep -nxF "$C" "$HBA" | cut -d: -f1); nr=$(grep -nxF "$R" "$HBA" | cut -d: -f1)
[ $((nc + 1)) = "$nr" ] || { echo "lignes #9721 non consécutives : STOP, lecture humaine"; exit 1; }
[ "$APPLY" = 1 ] || { echo "(à blanc) retirerait les lignes $nc-$nr de $HBA, rien d'autre"; exit 0; }
cp -p "$HBA" "$OPS/pg_hba.conf.avant-retour"
awk -v a="$nc" -v b="$nr" 'NR!=a && NR!=b' "$OPS/pg_hba.conf.avant-retour" > "$OPS/pg_hba.conf.retour"; cat "$OPS/pg_hba.conf.retour" > "$HBA"
[ "$(P 'select count(*) from pg_hba_file_rules where error is not null')" = 0 ] || { cp -p "$OPS/pg_hba.conf.avant-retour" "$HBA"; echo "pg_hba invalide : remis, rien rechargé"; exit 1; }
recharge || { echo "ALERTE : fichier sans H6 mais reload non prouvé"; exit 1; }
[ "$(P "select count(*) from pg_hba_file_rules where 'vm_probe' = any(user_name) and address = '10.78.0.12'")" = 0 ] && echo "H6 retiré du fichier (2 lignes), reload traité" || { echo "ALERTE : règle H6 encore dans le fichier"; exit 1; }
EOS
  # Preuve sur la règle CHARGÉE (avis cx2 v3.2) : connexion réelle de vm_probe depuis AG2, si son passfile est
  # encore là (d'où l'ordre du retour : H6 AVANT la partie ag2). Attendu : refus HBA de PostgreSQL.
  [ "$APPLY" = 1 ] || exit 0
  out=$(ssh -F none -o BatchMode=yes -o ConnectTimeout=10 "root@$AG2" bash -s <<'EOS' 2>&1; echo "rc=$?"
test -s /var/lib/ameesh-vm-remote/vm_probe.pgpass || { echo "PASSFILE-ABSENT"; exit 0; }
runuser -u vm-operator -- psql "$(python3 -I -c 'import json;print(json.load(open("/etc/ameesh-vm-adapter/remote-database.json"))["dsn"])') connect_timeout=10" -X -At -c "select system_user"
EOS
)
  case "$out" in
    *PASSFILE-ABSENT*) echo "NOTE : passfile AG2 déjà détruit, refus non prouvable par connexion";;
    *'no pg_hba.conf entry for host "10.78.0.12", user "vm_probe"'*|*'pg_hba.conf rejects connection for host "10.78.0.12", user "vm_probe"'*) echo "OK   vm_probe refusé par pg_hba (règle chargée sans H6)";;
    *'scram-sha-256:vm_probe'*) echo "NOTE : vm_probe encore accepté, par une AUTRE règle que H6 (H6 absent du fichier rechargé) : lecture humaine"; exit 1;;
    *) echo "ALERTE : résultat inattendu : $(echo "$out" | head -3)"; exit 1;;
  esac
  ;;
*) stop "partie inconnue";;
esac
