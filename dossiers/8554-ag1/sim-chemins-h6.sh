#!/bin/bash
# #8554 v3.6 — simulation des chemins H6 (avis cx2 v3.3) : faux ssh (AG1) et faux hub, AUCUN accès réseau.
# Usage : bash sim-chemins-h6.sh   (depuis n'importe où ; travaille dans un répertoire temporaire)
# Les cas « retour » lisent le vrai /etc/ameesh-vm-adapter/enrollment.json (garde AG1 non inscrit) : à jouer sur BG.
set -u; ICI=$(cd "$(dirname "$0")" && pwd); T=$(mktemp -d); export T; mkdir -p "$T/bin"
cp "$ICI/pose-AG1-vm-operator.sh" "$ICI/retour-AG1-vm-operator.sh" "$T/"
cat > "$T/bin/ssh" <<'EOF'
#!/bin/bash
in=$(cat)
if [ -n "${AG1OUT:-}" ]; then echo "${AG1OUT#*:}"; exit ${AG1OUT%%:*}; fi
if [[ "$in" == *"test -s /var/lib/ameesh-vm-remote/vm_probe.pgpass"* && "$in" != *pg_stat_ssl* ]]; then exit 0; fi
if [[ "$in" == *pg_stat_ssl* ]]; then n=$(cat "$T/n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$T/n"
  v=$([ $n = 1 ] && echo "$AVANT" || echo "$APRES"); echo "${v#*:}"; exit ${v%%:*}; fi
echo "ssh inattendu" >&2; exit 99
EOF
cat > "$T/bin/fakehub" <<'EOF'
#!/bin/bash
in=$(cat)
if [ -n "${HUBRC:-}" ]; then echo "hub retour (sim rc $HUBRC)"; exit $HUBRC; fi
if [[ "$in" == *'echo "H6 applicable'* ]]; then echo "H6 applicable (sim)"; exit 0; fi
if [[ "$in" == *pg_hba.conf.neuf* ]]; then echo pose >> "$T/hub.log"; exit 0; fi
if [[ "$in" == *'pg_hba restauré et rechargé"'* ]]; then echo restaure >> "$T/hub.log"; exit $RESTORE_RC; fi
echo "hub inattendu" >&2; exit 98
EOF
chmod +x "$T"/bin/*
REF='2:psql: error: FATAL:  no pg_hba.conf entry for host "10.78.0.11", user "vm_probe", database "ameesh", SSL encryption'
OK='0:scram-sha-256:vm_probe|t'; TO='255:ssh: connect to host 78.232.56.22 port 22: Connection timed out'
KO=0
pose() { rm -f "$T/n" "$T/hub.log"; touch "$T/hub.log"
  out=$(PATH=$T/bin:$PATH HUB_SSH=fakehub AVANT="$2" APRES="$3" RESTORE_RC=${4:-0} bash "$T/pose-AG1-vm-operator.sh" --apply hub-pg-hba 2>&1); rc=$?
  hub=$(tr '\n' ' ' < "$T/hub.log"); r="rc=$rc hub=[${hub% }]"
  [ "$r" = "$5" ] && echo "OK   pose : $1 ($r)" || { echo "KO   pose : $1 : attendu $5, obtenu $r"; echo "$out" | tail -3; KO=1; }; }
retour() { out=$(PATH=$T/bin:$PATH HUB_SSH=fakehub HUBRC=$2 AG1OUT="$3" bash "$T/retour-AG1-vm-operator.sh" --apply hub-pg-hba 20261129T000000Z 2>&1); rc=$?
  [ "$rc" = "$4" ] && echo "OK   retour : $1 (rc=$rc)" || { echo "KO   retour : $1 : attendu rc=$4, obtenu rc=$rc"; echo "$out" | tail -3; KO=1; }; }
pose "refus pg_hba puis connexion SCRAM/SSL" "$REF" "$OK" 0 "rc=0 hub=[pose]"
pose "refus puis transport KO après pose → restauration" "$REF" "$TO" 0 "rc=2 hub=[pose restaure]"
pose "refus puis refus après pose → restauration" "$REF" "$REF" 0 "rc=2 hub=[pose restaure]"
pose "restauration elle-même KO → ALERTE" "$REF" "$REF" 1 "rc=2 hub=[pose restaure]"
pose "transport KO avant → STOP, rien posé" "$TO" "$OK" 0 "rc=2 hub=[]"
pose "mot de passe faux avant → STOP, rien posé" '2:psql: error: FATAL:  password authentication failed for user "vm_probe"' "$OK" 0 "rc=2 hub=[]"
pose "déjà SCRAM/SSL → H6 inutile" "$OK" "$OK" 0 "rc=2 hub=[]"
pose "md5 sans SSL avant → pose" "0:md5:vm_probe|f" "$OK" 0 "rc=0 hub=[pose]"
retour "refus réel après retrait" 0 "$REF" 0
retour "passfile AG1 absent" 0 "0:PASSFILE-ABSENT" 0
retour "encore accepté par une autre règle" 0 "0:scram-sha-256:vm_probe" 1
retour "transport KO" 0 "$TO" 1
retour "hub KO" 1 "0:x" 1
# v3.6 (impl-03 B3) : la simulation injecte « |t » ; elle doit donc vérifier que les preuves réelles rendent bien t/f.
# PostgreSQL rend `bool::text` en true/false (vérifié sur le PG 17 du hub : `|false` contre `|f`).
for f in pose-AG1-vm-operator.sh tests-AG1-vm-operator.sh; do
  if grep -q "||ssl from pg_stat_ssl" "$ICI/$f" || ! grep -q "case when ssl then 't' else 'f' end from pg_stat_ssl" "$ICI/$f"; then
    echo "KO   $f : la preuve SSL ne rend pas t/f"; KO=$((KO+1)); else echo "OK   $f : preuve SSL rendue en t/f"; fi
done
rm -rf "$T"; [ $KO = 0 ] && echo "SIMULATION : tous les chemins conformes" || { echo "SIMULATION : ÉCARTS"; exit 1; }
