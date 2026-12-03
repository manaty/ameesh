#!/bin/bash
# #9721 v4.1 — simulation (retour compris) de pre-activer / verifier-recu (avis cx2 #242561 B1-B3, mesh-design #242566 (3)) :
# faux ssh (AG2 : `ameesh role status --json`), faux gh (runs de CI), faux tests-AG2, canon git jetable, inscription
# et OPDIR jetables. AUCUN accès réseau, aucun fichier réel lu ni écrit (surcharges OPDIR_9721, ADAPTER_ETC,
# CANON_9721, CANON_MIN_9721, TESTS_9721, SIM_HHMM réservées à ce simulateur).
# Usage : bash sim-activation.sh   (sous agent ; travaille dans un répertoire temporaire)
set -u; ICI=$(cd "$(dirname "$0")" && pwd); T=$(mktemp -d); export T; mkdir -p "$T/bin" "$T/etc/cibles" "$T/op"
POSE="$ICI/pose-AG2-vm-operator.sh"; export PROBE=mty-amh-impl-05
cat > "$T/bin/ssh" <<'EOF'
#!/bin/bash
in=$(cat)
case "$in" in
  *"role status"*)
    role=$(sed -n 's/^set -- \([^ ]*\).*/\1/p' <<<"$in" | head -1)
    [ "${ROLE_RC:-0}" = 0 ] || { echo "role status: permission denied" >&2; exit "$ROLE_RC"; }
    [ "${ROLE_SSH:-ok}" = ok ] || { echo "ssh: connect to host 78.232.60.1 port 22: Connection timed out" >&2; exit 255; }
    [ "${ROLE_JSON:-ok}" = ok ] || { echo "pas du json"; exit 0; }
    python3 -I -c '
import json, os, sys
r = sys.argv[1]; c = []
if os.environ.get("CAND", "present") == "present":
    c.append({"host": "ameesh-agents-1", "ready": os.environ.get("READY", "true") == "true",
              "fresh": os.environ.get("FRESH", "true") == "true", "diagnostic": "sim"})
print(json.dumps({"name": r, "stopped": os.environ.get("STOPPED") == "1", "candidates": c}))' "$role";;
  *) echo "ssh inattendu" >&2; exit 99;;
esac
EOF
cat > "$T/bin/gh" <<'EOF'
#!/bin/bash
[ "$1 ${2:-}" = "auth status" ] && { [ "${GH_AUTH:-ok}" = ok ] && exit 0; echo "You are not logged into any GitHub hosts" >&2; exit 1; }
st=; while [ $# -gt 0 ]; do [ "$1" = --status ] && st=$2; shift; done
[ "${GH_RC:-0}" = 0 ] || { echo "gh: HTTP 502" >&2; exit "$GH_RC"; }
[ "${GH_JSON:-ok}" = ok ] || { echo "<html>"; exit 0; }
if [ -n "${GH_RUN:-}" ] && [ "$st" = "${GH_STATUS:-in_progress}" ]; then echo "[$GH_RUN]"; else echo "[]"; fi
EOF
printf '#!/bin/bash\nexit ${TESTS_RC:-0}\n' > "$T/bin/faux-tests"
chmod +x "$T"/bin/*
export PATH="$T/bin:$PATH" GH_9721="$T/bin/gh" OPDIR_9721="$T/op" ADAPTER_ETC="$T/etc" TESTS_9721="$T/bin/faux-tests" HUB_SSH=fauxhub SIM_HHMM=1400
# canon jetable : mesh-design et orchestrateur candidats sur AG2 et AG1
canon() { rm -rf "$T/canon"; mkdir -p "$T/canon/agents"; git -C "$T/canon" init -q
  printf 'candidats: [%s]\n' "${1:-ameesh-agents-2, ameesh-agents-1}" > "$T/canon/agents/mesh-design.md"
  printf 'candidats: [%s]\n' "${2:-ameesh-agents-2, ameesh-agents-1}" > "$T/canon/agents/orchestrateur.md"
  mkdir -p "$T/canon/hotes"; { echo '---'; echo 'policy:'; echo '  runs_interface: none'
    [ "${HOOK:-}" = 1 ] && echo '  lifecycle_hook: "@ameesh-python -m ameesh.vm_adapter request"'; echo 'capacity: burst'; echo '---'; } > "$T/canon/hotes/ameesh-agents-2.md"
  git -C "$T/canon" add -A; git -C "$T/canon" -c user.name=sim -c user.email=sim@sim.invalid commit -qm sim
  rm -rf "$T/origin.git"; git init -q --bare "$T/origin.git"; git -C "$T/canon" remote add origin "$T/origin.git"
  git -C "$T/canon" push -q origin HEAD:main; git -C "$T/canon" fetch -q origin main
  export SHA_GARDE_9721=$(git -C "$T/canon" rev-parse HEAD)
  export CANON_9721="$T/canon" CANON_MIN_9721=$(git -C "$T/canon" rev-parse HEAD); }
etat() { local cibles='"ameesh-agents-1": {}, "ameesh-agents-3": {}'; [ $# -gt 0 ] && cibles=$1
  canon; printf '{"enabled": true, "targets": {%s}}\n' "$cibles" > "$T/etc/enrollment.json"
  python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); d["probe_agent"]=sys.argv[2]; print(json.dumps(d,indent=2,ensure_ascii=False))' "$ICI/cible-ameesh-agents-2.json" "$PROBE" > "$T/etc/cibles/ameesh-agents-2.json"
  echo '{"targets": {"ameesh-agents-2": {"probe_agent": "__SONDE_AG2_A_CHOISIR__", "replica": true}}}' > "$T/op/entree.json"; rm -f "$T/op/pre-activer.ok"; }
KO=0; NOTE() { echo "$*"; }
cas() { # cas « intitulé » rc_attendu reçu_attendu(oui|non) -- env… partie
  local t=$1 want=$2 recu=$3; shift 3; [ "$1" = -- ] && shift
  out=$(env "$@" bash "$POSE" --apply pre-activer 2>&1); rc=$?
  r=$([ -f "$T/op/pre-activer.ok" ] && echo oui || echo non)
  if [ "$rc" = "$want" ] && [ "$r" = "$recu" ]; then echo "OK   $t (rc=$rc, reçu=$r)"; else echo "KO   $t : attendu rc=$want reçu=$recu, obtenu rc=$rc reçu=$r"; echo "$out" | tail -4 | sed 's/^/       /'; KO=$((KO+1)); fi; }
verif() { # verif « intitulé » rc_attendu reçu_après(oui|non) -- env…
  local t=$1 want=$2 recu=$3; shift 3; [ "$1" = -- ] && shift
  out=$(env "$@" bash "$POSE" verifier-recu 2>&1); rc=$?
  r=$([ -f "$T/op/pre-activer.ok" ] && echo oui || echo non)
  if [ "$rc" = "$want" ] && [ "$r" = "$recu" ]; then echo "OK   $t (rc=$rc, reçu après=$r)"; else echo "KO   $t : attendu rc=$want reçu=$recu, obtenu rc=$rc reçu=$r"; echo "$out" | tail -4 | sed 's/^/       /'; KO=$((KO+1)); fi; }
recu() { etat; env bash "$POSE" --apply pre-activer >/dev/null 2>&1; [ -f "$T/op/pre-activer.ok" ] || { echo "KO   préparation du reçu impossible"; KO=$((KO+1)); }; }
NOTE "== positifs"
etat; cas "P0 candidat AG1 ready+fresh, AG1 inscrit, CI libre, hors coupure" 0 oui --
etat '"ameesh-agents-3": {}'; cas "P1 AG1 en ligne et prêt mais NON inscrit (relève par role status)" 0 oui --
etat; cas "P2 role status en erreur mais AG1 inscrit (réveillable)" 0 oui -- ROLE_RC=1
NOTE "== B1 / E15 : canon"
etat; cas "N1 canon absent" 3 non -- CANON_9721=/nonexistent
etat; cas "N2 canon avant la version voulue (CANON_MIN inconnu)" 3 non -- CANON_MIN_9721=0123456789abcdef0123456789abcdef01234567
etat; canon "ameesh-agents-1" "ameesh-agents-1"; cas "N3 aucun rôle candidat sur AG2" 3 non --
etat; canon "ameesh-agents-1" "ameesh-agents-2, ameesh-agents-1"; cas "N4 mesh-design absent des rôles d'AG2" 3 non --
etat; canon "ameesh-agents-2" "ameesh-agents-2, ameesh-agents-1"; cas "N5 mesh-design sans autre candidat" 3 non --
NOTE "== B1 / E15 : autre candidat ni prêt ni inscrit (AG1 drainé hors inscription)"
etat '"ameesh-agents-3": {}'; cas "N6 role status : ssh KO" 3 non -- ROLE_SSH=ko
etat '"ameesh-agents-3": {}'; cas "N7 role status : commande en erreur" 3 non -- ROLE_RC=1
etat '"ameesh-agents-3": {}'; cas "N8 sortie non JSON" 3 non -- ROLE_JSON=ko
etat '"ameesh-agents-3": {}'; cas "N9 candidat ready=false" 3 non -- READY=false
etat '"ameesh-agents-3": {}'; cas "N10 candidat fresh=false" 3 non -- FRESH=false
etat '"ameesh-agents-3": {}'; cas "N11 candidat absent du classement" 3 non -- CAND=absent
etat '"ameesh-agents-3": {}'; cas "N12 rôle arrêté" 3 non -- STOPPED=1
etat; echo '{' > "$T/etc/enrollment.json"; cas "N13 enrollment.json illisible" 3 non --
etat; echo '{"enabled": false, "targets": {"ameesh-agents-1": {}}}' > "$T/etc/enrollment.json"; cas "N14 inscription désactivée" 3 non --
NOTE "== B3 : CI de paquet et créneau"
etat; cas "N30 gh introuvable (préflight)" 3 non -- GH_9721=/nonexistent/gh
etat; cas "N31 gh non authentifié (préflight)" 3 non -- GH_AUTH=ko
etat; cas "N15 gh en erreur" 3 non -- GH_RC=1
etat; cas "N16 gh sortie non JSON" 3 non -- GH_JSON=ko
etat; cas "N17 run du workflow paquet en cours" 3 non -- 'GH_RUN={"databaseId":1,"workflowName":"paquet","headBranch":"main","status":"in_progress"}'
etat; cas "N18 run tests sur integration/paquet-* en file" 3 non -- GH_STATUS=queued 'GH_RUN={"databaseId":2,"workflowName":"tests","headBranch":"integration/paquet-h-20261203-09","status":"queued"}'
etat; cas "P3 run hors paquet en cours (pages) : ignoré" 0 oui -- 'GH_RUN={"databaseId":3,"workflowName":"pages","headBranch":"main","status":"in_progress"}'
etat; cas "N19 créneau de coupure 21:45Z" 3 non -- SIM_HHMM=2145
etat; cas "N20 tests fin/inscription/veille en échec" 3 non -- TESTS_RC=1
NOTE "== B2 : reçu lié, invalidé, recontrôlé au geste"
recu; env CANON_9721=/nonexistent bash "$POSE" --apply pre-activer >/dev/null 2>&1; [ ! -f "$T/op/pre-activer.ok" ] && echo "OK   N21 un pre-activer qui échoue supprime le reçu précédent" || { echo "KO   N21 reçu survivant"; KO=$((KO+1)); }
recu; verif "P4 verifier-recu : liaison et conditions volatiles prouvées" 0 oui --
recu; verif "N22 sonde changée" 2 non -- PROBE=mty-amh-impl-06
recu; echo '{"targets": {"ameesh-agents-2": {"probe_agent": "__SONDE_AG2_A_CHOISIR__", "replica": true, "x": 1}}}' > "$T/op/entree.json"; verif "N23 entree.json changé" 2 non --
recu; echo ' ' >> "$T/etc/cibles/ameesh-agents-2.json"; verif "N24 cible posée changée" 2 non --
recu; printf '{"enabled": true, "targets": {"ameesh-agents-1": {}, "ameesh-agents-3": {}, "x": {}}}\n' > "$T/etc/enrollment.json"; verif "N25 enrollment.json changé" 2 non --
recu; python3 -I -c 'import json,sys; f=sys.argv[1]; d=json.load(open(f)); d["ts"]-=901; json.dump(d,open(f,"w"))' "$T/op/pre-activer.ok"; verif "N26 reçu de plus de 15 min" 2 non --
recu; verif "N27 CI de paquet démarrée entre pre-activer et le geste" 2 non -- 'GH_RUN={"databaseId":4,"workflowName":"paquet","headBranch":"main","status":"in_progress"}'
recu; verif "N32 gh non authentifié au moment du geste (préflight verifier-recu)" 2 non -- GH_AUTH=ko
recu; verif "N28 créneau de coupure atteint entre pre-activer et le geste" 2 non -- SIM_HHMM=0945
etat; verif "N29 aucun reçu" 2 non --
NOTE "== v4 : garde hook (décision mesh-design #242606)"
etat; HOOK=1 canon; cas "N33 carte AVEC lifecycle_hook avant activer : STOP" 3 non --
etat; echo x > "$T/canon/x"; git -C "$T/canon" add -A; git -C "$T/canon" -c user.name=sim -c user.email=sim@sim.invalid commit -qm avance; cas "N34 canon non synchronisé (HEAD ≠ origin/main) : STOP" 3 non --
recu; HOOK=1 canon; verif "N35 hook remis AVANT le geste (verifier-recu) : STOP" 2 non --
etat; cas "N38 SHA de fusion de la PR de garde non fourni : STOP" 3 non -- SHA_GARDE_9721=
etat; cas "N39 SHA de garde absent du canon synchronisé : STOP" 3 non -- SHA_GARDE_9721=0123456789abcdef0123456789abcdef01234567
etat; git -C "$T/canon" remote set-url origin "$T/nulle-part.git"; cas "N40 git fetch origin main en échec : STOP" 3 non --
etat; rm -rf "$T/autre"; git clone -q -b main "$T/origin.git" "$T/autre" 2>/dev/null; echo y > "$T/autre/y"; git -C "$T/autre" add -A
  git -C "$T/autre" -c user.name=sim -c user.email=sim@sim.invalid commit -qm distant; git -C "$T/autre" push -q origin HEAD:main
  cas "N41 suivi distant en retard (origin/main avancé, HEAD local non synchronisé) : STOP" 3 non --
# v4.2 (cx2 #242645) : SHA de garde ANTÉRIEUR à la carte (git show en échec) : avant v4.2, la négation du pipeline
# l'aurait pris pour « sans hook » ; désormais lecture explicite, échec = STOP.
etat; git -C "$T/canon" rm -q hotes/ameesh-agents-2.md; git -C "$T/canon" -c user.name=sim -c user.email=sim@sim.invalid commit -qm "sans carte"
  SANS=$(git -C "$T/canon" rev-parse HEAD); git -C "$T/canon" checkout -q HEAD~1 -- hotes/ameesh-agents-2.md
  git -C "$T/canon" -c user.name=sim -c user.email=sim@sim.invalid commit -qm "carte rétablie"; git -C "$T/canon" push -q origin HEAD:main
  cas "N42 SHA de garde antérieur à la carte (lecture en échec) : STOP" 3 non -- SHA_GARDE_9721=$SANS
hook() { local t=$1 want=$2; shift 2; [ "$1" = -- ] && shift; out=$(env "$@" bash "$POSE" verifier-hook 2>&1); rc=$?
  [ "$rc" = "$want" ] && echo "OK   $t (rc=$rc)" || { echo "KO   $t : attendu rc=$want, obtenu rc=$rc"; echo "$out" | tail -3 | sed 's/^/       /'; KO=$((KO+1)); }; }
etat '"ameesh-agents-1": {}, "ameesh-agents-2": {}, "ameesh-agents-3": {}'; hook "N36 carte SANS hook après activer : écart" 4 --
# PR de remise APRÈS la PR de garde : SHA_GARDE = commit sans hook, puis un commit qui remet la ligne, synchronisé.
remettre_hook() { sed -i 's/^  runs_interface: none$/&\n  lifecycle_hook: "@ameesh-python -m ameesh.vm_adapter request"/' "$T/canon/hotes/ameesh-agents-2.md"
  git -C "$T/canon" -c user.name=sim -c user.email=sim@sim.invalid commit -qam remise; git -C "$T/canon" push -q origin HEAD:main; }
etat '"ameesh-agents-1": {}, "ameesh-agents-2": {}, "ameesh-agents-3": {}'; remettre_hook; hook "P5 PR de garde puis PR de remise (ligne de 56d114f) après activer" 0 --
etat; HOOK=1 canon; hook "N37 verifier-hook alors qu'AG2 n'est pas inscrit : écart" 4 --
[ -n "${GARDER:-}" ] && exit 0; NOTE "== retour : hook RE-retiré et vérifié AVANT toute désinscription (cx2 #242626 B1)"
RET="$ICI/retour-AG2-vm-operator.sh"
ret() { local t=$1 want=$2; shift 2; [ "$1" = -- ] && shift; local avant; avant=$(sha256sum < "$T/etc/enrollment.json")
  out=$(env "$@" bash "$RET" --apply activer 20261203T000000Z 2>&1); rc=$?
  [ "$(sha256sum < "$T/etc/enrollment.json")" = "$avant" ] && inch=inchangée || inch=MODIFIÉE
  if [ "$rc" = "$want" ] && [ $inch = inchangée ]; then echo "OK   $t (rc=$rc, inscription $inch)"; else echo "KO   $t : attendu rc=$want inscription inchangée, obtenu rc=$rc $inch"; echo "$out" | tail -3 | sed 's/^/       /'; KO=$((KO+1)); fi; }
etat '"ameesh-agents-1": {}, "ameesh-agents-2": {}, "ameesh-agents-3": {}'; remettre_hook; ret "R1 hook encore présent (PR de retrait non fusionnée) : STOP sans désinscription" 3 --
etat '"ameesh-agents-1": {}, "ameesh-agents-2": {}, "ameesh-agents-3": {}'; remettre_hook; git -C "$T/canon" remote set-url origin "$T/nulle-part.git"; ret "R2 fetch en échec au retour : STOP sans désinscription" 3 --
etat '"ameesh-agents-1": {}, "ameesh-agents-2": {}, "ameesh-agents-3": {}'; ret "R3 SHA de la PR de retrait non fourni : STOP sans désinscription" 3 -- SHA_GARDE_9721=
etat '"ameesh-agents-1": {}, "ameesh-agents-2": {}, "ameesh-agents-3": {}'; ret "R4 carte sans hook vérifiée : la garde passe, la suite exige root BG (rc 2 ici)" 2 --
rm -rf "$T"; [ $KO = 0 ] && echo "SIMULATION : tous les cas conformes" || { echo "SIMULATION : $KO ÉCART(S)"; exit 1; }
