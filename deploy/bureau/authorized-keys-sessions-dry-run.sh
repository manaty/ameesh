#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Essai à blanc de authorized-keys-sessions.py (#11359, part de #6883) dans un
# conteneur sshd jetable : clés éphémères générées pour l'essai puis détruites,
# aucun hôte ni aucune clé réelle, aucun accès réseau hors téléchargement de
# l'image et de openssh dans le conteneur.
#
#   deploy/bureau/authorized-keys-sessions-dry-run.sh
#
# Vérifie sur un vrai sshd :
#   * phase add : les deux clés de session sont acceptées depuis leur origine
#     et refusées depuis une autre origine ; la clé partagée et une clé hors
#     périmètre (avec options) restent utilisables ;
#   * phase final : la clé partagée est retirée et refusée, les clés de session
#     et la clé hors périmètre restent acceptées ;
#   * rollback : la clé partagée revient et fonctionne, les clés de session
#     sont retirées et refusées ;
#   * la sortie du vérificateur porte les empreintes SHA256 (jamais les clés).
#
# Variables : AMEESH_CONTAINER_ENGINE (docker ou podman), AMEESH_DRYRUN_IMAGE
# (alpine:3.20 par défaut). Le conteneur et le dossier temporaire sont toujours
# supprimés à la sortie, y compris en cas d'échec.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
TOOL="$HERE/authorized-keys-sessions.py"
TMP=""
CONTAINER=""
ENGINE=""

cleanup() {
  if [ -n "${CONTAINER:-}" ] && [ -n "${ENGINE:-}" ]; then
    "$ENGINE" rm -f "$CONTAINER" >/dev/null 2>&1 || true
  fi
  if [ -n "${TMP:-}" ]; then
    rm -rf -- "$TMP" || true
  fi
}
trap cleanup EXIT

fail() { echo "ÉCHEC: $*" >&2; exit 1; }
ok() { echo "OK $*"; }

for command in ssh-keygen ssh python3; do
  command -v "$command" >/dev/null 2>&1 || fail "$command introuvable sur le poste"
done
if [ -n "${AMEESH_CONTAINER_ENGINE:-}" ]; then
  ENGINE=$AMEESH_CONTAINER_ENGINE
  "$ENGINE" info >/dev/null 2>&1 || fail "moteur de conteneurs $ENGINE indisponible"
elif command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  ENGINE=docker
elif command -v podman >/dev/null 2>&1 && podman info >/dev/null 2>&1; then
  ENGINE=podman
else
  fail "aucun moteur de conteneurs (docker ou podman) joignable"
fi
IMAGE=${AMEESH_DRYRUN_IMAGE:-alpine:3.20}

TMP=$(mktemp -d "${TMPDIR:-/tmp}/ameesh-ak-dryrun-XXXXXX")
chmod 700 "$TMP"

for name in legacy bg pc externe; do
  ssh-keygen -q -t ed25519 -N '' -f "$TMP/$name" -C "$name@essai.invalid"
done

python3 - "$TMP" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
def public(name):
    return (root / (name + ".pub")).read_text(encoding="utf-8").strip()

config = {
    "sessions": [
        {"session": "essai-bg", "public_key": public("bg"),
         "from": ["127.0.0.1"]},
        {"session": "essai-pc", "public_key": public("pc"),
         "from": ["127.0.0.2"]},
    ],
    "shared_keys": [public("legacy")],
}
(root / "config.json").write_text(json.dumps(config, indent=2) + "\n",
                                  encoding="utf-8")
PY

{
  echo "# essai à blanc #11359 : clé partagée et clé hors périmètre"
  cat "$TMP/legacy.pub"
  printf 'from="127.0.0.0/8" '
  cat "$TMP/externe.pub"
} > "$TMP/authorized_keys.orig"

python3 "$TOOL" verify --config "$TMP/config.json" \
  --current "$TMP/authorized_keys.orig" --expect original >/dev/null \
  || fail "état initial non reconnu original"
if python3 "$TOOL" generate --config "$TMP/config.json" \
     --current "$TMP/authorized_keys.orig" --phase final \
     > "$TMP/final.trop-tot" 2> "$TMP/final.trop-tot.err"; then
  fail "phase final acceptée avant les clés de session"
fi
[ ! -s "$TMP/final.trop-tot" ] || fail "phase final refusée mais sortie non vide"
ok "garde : final refusé avant l'ajout des deux clés de session"

python3 "$TOOL" generate --config "$TMP/config.json" \
  --current "$TMP/authorized_keys.orig" --phase add \
  > "$TMP/authorized_keys.add"
python3 "$TOOL" verify --config "$TMP/config.json" \
  --current "$TMP/authorized_keys.add" --expect testing >/dev/null \
  || fail "après add, état attendu testing absent"
ok "phase add : état testing (clé partagée encore présente)"

CONTAINER="ameesh-ak-dryrun-$$-$RANDOM"
"$ENGINE" run -d --name "$CONTAINER" "$IMAGE" sh -c '
  set -e
  apk add --no-cache openssh >/dev/null 2>&1
  ssh-keygen -A >/dev/null
  mkdir -p /run/sshd /root/.ssh /tmp/keys
  chmod 700 /root/.ssh /tmp/keys
  printf "%s\n" \
    "PermitRootLogin yes" \
    "PubkeyAuthentication yes" \
    "PasswordAuthentication no" \
    "KbdInteractiveAuthentication no" \
    "UseDNS no" \
    "StrictModes yes" > /etc/ssh/sshd_config
  exec /usr/sbin/sshd -D -e
' >/dev/null

ready=0
for _ in $(seq 1 120); do
  if "$ENGINE" logs "$CONTAINER" 2>&1 | grep -q "Server listening"; then
    ready=1
    break
  fi
  if ! "$ENGINE" ps -q -f "name=$CONTAINER" | grep -q .; then
    break
  fi
  sleep 0.5
done
if [ "$ready" != 1 ]; then
  "$ENGINE" logs "$CONTAINER" >&2 2>&1 || true
  fail "sshd du conteneur jetable indisponible"
fi
for name in legacy bg pc externe; do
  "$ENGINE" cp "$TMP/$name" "$CONTAINER:/tmp/keys/$name" >/dev/null
done
"$ENGINE" exec "$CONTAINER" sh -c 'chmod 600 /tmp/keys/*' >/dev/null

install_keys() {
  "$ENGINE" cp "$1" "$CONTAINER:/root/.ssh/authorized_keys" >/dev/null
  "$ENGINE" exec "$CONTAINER" sh -c \
    'chown root:root /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys' \
    >/dev/null
}

ssh_ok() {
  local key=$1 source=$2 expected=$3 output
  if ! output=$("$ENGINE" exec "$CONTAINER" ssh -b "$source" \
      -i "/tmp/keys/$key" -o IdentitiesOnly=yes -o BatchMode=yes \
      -o PasswordAuthentication=no -o StrictHostKeyChecking=no \
      -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
      root@127.0.0.1 "echo $expected" 2>&1); then
    echo "  sortie ssh ($key depuis $source): $output" >&2
    return 1
  fi
  [ "$output" = "$expected" ]
}

ssh_refused() {
  local key=$1 source=$2 output
  if output=$("$ENGINE" exec "$CONTAINER" ssh -b "$source" \
      -i "/tmp/keys/$key" -o IdentitiesOnly=yes -o BatchMode=yes \
      -o PasswordAuthentication=no -o StrictHostKeyChecking=no \
      -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
      root@127.0.0.1 "echo doit-pas-passer" 2>&1); then
    echo "  connexion acceptée à tort ($key depuis $source): $output" >&2
    return 1
  fi
  return 0
}

fingerprint_of() {
  python3 "$TOOL" fingerprints --config "$TMP/config.json" \
    | awk -F '\t' -v session="$1" '$1 == session {print $2}'
}
FP_BG=$(fingerprint_of essai-bg)
FP_PC=$(fingerprint_of essai-pc)
[ -n "$FP_BG" ] && [ -n "$FP_PC" ] || fail "empreintes de session illisibles"

# --- phase add : essai des deux nouvelles clés, ancienne clé gardée ---------
install_keys "$TMP/authorized_keys.add"
ssh_ok bg 127.0.0.1 ok-bg-add || fail "clé de session BG refusée depuis son origine"
ssh_ok pc 127.0.0.2 ok-pc-add || fail "clé de session PC refusée depuis son origine"
ssh_ok legacy 127.0.0.2 ok-legacy-add || fail "ancienne clé partagée refusée pendant l'essai"
ssh_ok externe 127.0.0.2 ok-externe-add || fail "clé hors périmètre refusée"
ssh_refused bg 127.0.0.2 || fail "clé BG acceptée depuis l'origine de PC"
ssh_refused pc 127.0.0.1 || fail "clé PC acceptée depuis l'origine de BG"
LOGS=$("$ENGINE" logs "$CONTAINER" 2>&1)
echo "$LOGS" | grep -F "$FP_BG" | grep -q "from 127.0.0.1" \
  || fail "journal sshd sans l'empreinte BG acceptée depuis 127.0.0.1"
echo "$LOGS" | grep -F "$FP_PC" | grep -q "from 127.0.0.2" \
  || fail "journal sshd sans l'empreinte PC acceptée depuis 127.0.0.2"
echo "$LOGS" | grep -q "not from a permitted host" \
  || fail "journal sshd sans le refus d'origine"
echo "$LOGS" | grep -q "Refused by key options" \
  || fail "journal sshd sans 'Refused by key options'"
ok "phase add : deux sessions acceptées depuis leur origine et refusées ailleurs"
echo "preuve sshd (refus depuis une autre origine) :"
echo "$LOGS" | grep -E "not from a permitted host|Refused by key options" | tail -4

# --- phase final : ancienne clé retirée en dernier --------------------------
python3 "$TOOL" generate --config "$TMP/config.json" \
  --current "$TMP/authorized_keys.add" --phase final \
  > "$TMP/authorized_keys.final"
python3 "$TOOL" verify --config "$TMP/config.json" \
  --current "$TMP/authorized_keys.final" --expect final >/dev/null \
  || fail "après final, état final attendu absent"
install_keys "$TMP/authorized_keys.final"
ssh_ok bg 127.0.0.1 ok-bg-final || fail "clé BG perdue après retrait de l'ancienne clé"
ssh_ok pc 127.0.0.2 ok-pc-final || fail "clé PC perdue après retrait de l'ancienne clé"
ssh_ok externe 127.0.0.2 ok-externe-final || fail "clé hors périmètre perdue après final"
ssh_refused legacy 127.0.0.1 || fail "ancienne clé partagée encore acceptée après final"
ssh_refused legacy 127.0.0.2 || fail "ancienne clé partagée encore acceptée après final"
ok "phase final : ancienne clé retirée et refusée, sessions et clé tierce intactes"

# --- retour arrière : ancienne clé restaurée, nouvelles clés retirées -------
python3 "$TOOL" generate --config "$TMP/config.json" \
  --current "$TMP/authorized_keys.final" --phase rollback \
  > "$TMP/authorized_keys.rollback"
python3 "$TOOL" verify --config "$TMP/config.json" \
  --current "$TMP/authorized_keys.rollback" --expect original >/dev/null \
  || fail "après rollback, état original attendu absent"
install_keys "$TMP/authorized_keys.rollback"
ssh_ok legacy 127.0.0.2 ok-legacy-rollback || fail "ancienne clé non restaurée par le retour arrière"
ssh_ok externe 127.0.0.2 ok-externe-rollback || fail "clé hors périmètre perdue au retour arrière"
ssh_refused bg 127.0.0.1 || fail "clé BG encore acceptée après retour arrière"
ssh_refused pc 127.0.0.2 || fail "clé PC encore acceptée après retour arrière"
ok "retour arrière : ancienne clé restaurée, clés de session retirées"

echo "empreintes (reçu du bureau, jamais les clés) :"
python3 "$TOOL" fingerprints --config "$TMP/config.json"

cleanup
CONTAINER=""
TMP=""
echo "OK essai à blanc terminé : conteneur supprimé, clés d'essai détruites"
