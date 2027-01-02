#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
#
# Mise à jour d'ameesh vers L60–L74 sur le SERVEUR du mesh (profil L55),
# lancée depuis le poste, étape par étape. Procédure : docs/BASCULE.md,
# « Mise à jour vers L60–L74 ». AUCUNE migration ici : `poste.sh migrer` l'a
# faite pour toute la base du mesh, qui est celle du serveur.
#
#   deploy/mise-a-jour/vm.sh <étape> [REF]
#   deploy/mise-a-jour/vm.sh agents verifier|retour-recent|installer|timers|canon-executant|redemarrer|controler|retour [REF]
#     ou `agents unites-desactivees` (une persona par ligne, voir plus bas)
#     AGENTS_SSH=root@cible, HOTE_AGENTS=nom du registre dans BASCULE_ENV —
#     un BASCULE_ENV par VM d'agents ; unités utilisateur sous ameesh, liste
#     du registre lue sur la VM. Voir docs/DEPLOIEMENT-HOTE-AGENTS.md.
#
#   verifier     contrôles, rien n'est modifié
#   retour-recent  #10116 : heure UTC (HH:MM) du retour de l'hôte si sa
#                dernière transition de cycle de vie date de moins de
#                STAGING_RETOUR_RECENT_S (900 s), que ses prises sont
#                ouvertes et qu'il est `returning` ou `available` ; code 1
#                sinon, 3 si la base est illisible. Lecture seule : le
#                staging s'en sert pour réessayer un préflight tombé pendant
#                que les exécuteurs d'un hôte tout juste revenu redémarrent.
#   installer    code REF dans /opt/ameesh/src (détaché), venv versionné
#                préparé à l'écart (dépendances psycopg et crypto, #3619) puis bascule
#                atomique du venv (#1969) ; refuse tant que la base du mesh
#                n'a pas toutes les migrations de REF
#   redemarrer   ameesh-runner@<persona>, une par une : arrêt prouvé
#                (SIGTERM, drainage borné) puis démarrage ; si
#                DRAIN_ATTENTE > 0, une pause opérateur courte (drain #2152)
#                est posée pour le seul agent courant, en tour ou au repos
#                (idle/queued), puis levée après son démarrage — aucun
#                tour interrompu ; geste d'opérateur : à lancer hors session
#                liée à un agent (le CLI local refuse bad_actor), sinon le
#                drain est refusé et le redémarrage de cet agent s'arrête sans
#                tour interrompu ; refuse tant que les migrations du code
#                installé manquent ; un agent dont la pause budget (ou une
#                pause opérateur déclarée) est lisible au registre ne peut
#                reprendre aucun bail : son unité est rechargée et il est
#                nommé « non vérifiée : pause … », sans échec (#7717) ; le
#                sommeil automatique du découpage (#3256 §2.3, #9573) est un
#                état sain et ne rend pas l'hôte non vérifié
#   timers       pose les minuteries mécaniques EP5 (veille GitHub, CI,
#                projection) sur cet hôte s'il est candidat du rôle élu ;
#                refuse explicitement les passes dont la clé `github` locale
#                manque (#3327) ; sans effet sur un hôte non candidat
#   canon-executant  avance l'épingle `canon_ref` de l'exécutant de staging
#                sur la tête du canon déjà lu par les agents de l'hôte
#                (#8109) ; rend un JSON, ne modifie rien d'autre, ne pose
#                aucun fichier sur l'hôte (le helper passe par l'entrée
#                standard) ; un refus est rendu, pas une panne de l'hôte
#   controler    unités actives, journal récent, venv du MainPID vivant,
#                ameesh doctor et minuteries de rôle sur le serveur
#   unites-desactivees  une persona par ligne : celles du registre (ni
#                arrêtées ni retirées) dont l'unité runner est désactivée ou
#                masquée sur cet hôte. La santé staging les reçoit et tient
#                leur courrier pour un avertissement, jamais un KO (#7785) :
#                un exécuteur volontairement retiré ne fait pas revenir un
#                déploiement en arrière. Le retrait définitif, lui, passe par
#                `ameesh agent retire`, nommé dans l'avertissement.
#   (agents)     redemarrer et controler partagent un seul périmètre (#4437) :
#                agents du registre menés (activité, bail et venv exigés) ;
#                persona arrêtée ou unité désactivée : aucune activité ni bail
#                exigés, mais une unité encore active est rechargée sur le
#                nouveau code et son venv est prouvé ; une unité masquée
#                encore active est seulement arrêtée (systemd refuse de la
#                démarrer) ; toute autre unité ameesh-runner-agent@ active sur
#                l'hôte (candidat d'un rôle élu, agent retiré/déplacé, #4248) :
#                rechargée et venv prouvé, sans bail exigé ; le contrôle d'un
#                agent en pause budget ou opérateur porte sur ce venv, jamais
#                sur un bail qu'aucun tour ne peut reprendre (#7717) ; le
#                sommeil automatique du découpage est admis comme état sain
#                (#9573)
#   retour       bascule en arrière vers le venv précédent conservé, puis
#                redémarre
#
#   En mode agents, installer et retour travaillent dans le layout du compte
#   ameesh (~/.local/share/ameesh : clone src, instantanés src-<sha7>
#   jamais écrasés mais élagués en fin de bascule réussie (#6606),
#   previous-sha, venv), avec les mêmes gardes de migrations ; le
#   redémarrage reste hors tour sous bail. L'installation ne redémarre
#   personne, le retour bascule en arrière vers le venv précédent conservé
#   puis redémarre et contrôle.
#   Avant toute mutation, l'identité effective du compte runner (son
#   EnvironmentFile) doit être celle de HOTE_AGENTS, et un journal de
#   récupération retient le code quitté : une installation inachevée ferme la
#   commande, « installer » refuse tant que ce journal existe (le résoudre par
#   « retour »), et « retour » ramène à ce code, même sans previous-sha.
#
# REF (installer) : commit, branche ou étiquette du dépôt qui contient ce
# script ; défaut : HEAD de ce dépôt. Si le serveur ne le trouve pas chez
# l'origine (branche non poussée), il le reçoit en paquet git par SSH.
#
# Paramètres lus dans $BASCULE_ENV (défaut ~/.config/ameesh/bascule.env, celui
# de la bascule L57) : VM (adresse WireGuard), PERSONAS_VM (personas servies
# par le serveur ; liste vide admise, un hôte sans exécutant). Aucun secret
# n'est lu ni affiché. DRAIN_ATTENTE (0 = jamais, défaut) ne mesure plus une
# attente : c'est un interrupteur. > 0 pose la pause opérateur #2152
# juste avant l'arrêt du seul agent courant (K = 0), puis la lève après son
# démarrage ; 0 l'arrêt prouvé #1152 sans pause.
# GARDE_ACCEPTER_BASCULE (0, défaut) : après revue du contenu public de
# ~ameesh-staging/.config/ameesh/bascule.env, 1 autorise l'installateur de la
# garde de staging (#6806) à mettre à jour l'empreinte ENV_SHA ; 0 refuse un
# fichier qui diffère du versionnement.
set -euo pipefail
shopt -s inherit_errexit

unset AMEESH_DSN AGENT_MESH_DSN  # le statut des personas se lit sur la base du mesh

BASCULE_ENV=${BASCULE_ENV:-$HOME/.config/ameesh/bascule.env}
[ -r "$BASCULE_ENV" ] || { echo "paramètres absents : $BASCULE_ENV" >&2; exit 2; }
# shellcheck disable=SC1090
. "$BASCULE_ENV"
MODE=serveur
if [ "${1:-}" = agents ]; then MODE=agents; shift; fi
ACTION=${1:-}
if [ "$MODE" = agents ]; then
  case "$ACTION" in
    redemarrer|controler|verifier|retour-recent|installer|timers|canon-executant|retour|unites-desactivees) ;;
    *) echo "mode agents : verifier, retour-recent, installer, timers, canon-executant, redemarrer, controler, unites-desactivees ou retour attendu" >&2; exit 2 ;;
  esac
  : "${AGENTS_SSH:?AGENTS_SSH manquant dans $BASCULE_ENV}" "${HOTE_AGENTS:?HOTE_AGENTS manquant dans $BASCULE_ENV}"
  [[ $AGENTS_SSH =~ ^[a-zA-Z0-9_.@:-]+$ && $AGENTS_SSH != -* ]] || { echo "AGENTS_SSH invalide" >&2; exit 2; }
  [[ $HOTE_AGENTS =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || { echo "HOTE_AGENTS invalide" >&2; exit 2; }
else
  # #1928 : PERSONAS_VM défini mais vide est une configuration valide (hôte
  # sans exécutant, ce que staging.sh écrit) ; les boucles serveur savent être
  # vides. Seule une variable absente est refusée.
  : "${VM:?VM manquant dans $BASCULE_ENV}" "${PERSONAS_VM?PERSONAS_VM manquant dans $BASCULE_ENV}"
fi

ICI="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=bail.sh
. "$ICI/bail.sh"
DEPOT="$(git -C "$ICI" rev-parse --show-toplevel)"
AMEESH="$HOME/.local/share/ameesh/venv/bin/ameesh"   # celui du poste, pour lire les statuts
SRC=/opt/ameesh/src
VENV=/opt/ameesh/venv
#: venv stable du compte runner sur une VM d'agents (`ExecStart` le vise)
VENV_AGENTS=/home/ameesh/.local/share/ameesh/venv
PRECEDENT=/opt/ameesh/precedent
TRAVAIL="$HOME/.local/state/ameesh/mise-a-jour"
# #2152 : quand un agent est en tour, une pause opérateur courte (drain) peut
# être posée avant l'arrêt du seul agent courant (#4000), pour qu'aucun nouveau
# tour ne soit admis pendant l'arrêt ; le SIGTERM draine le tour en cours —
# aucun tour interrompu — et la pause est levée après le démarrage. 0 (défaut)
# = jamais : l'arrêt prouvé #1152 suffit ; > 0 = pause immédiate (la valeur ne
# mesure plus une attente, le nom est conservé pour la configuration).
DRAIN_ATTENTE=${DRAIN_ATTENTE:-0}
[[ $DRAIN_ATTENTE =~ ^[0-9]+$ ]] \
  || { echo "DRAIN_ATTENTE invalide : « $DRAIN_ATTENTE » (0 = désactivé, > 0 = pause immédiate)" >&2; exit 2; }
# #2184/N3 : un lien SSH mort ou figé ne doit pas suspendre une pose, une
# levée ou une lecture de drain. Le keepalive borne la connexion ; les appels
# de drain ont une borne locale Python, y compris sans `timeout` sur le poste.
DRAIN_APPEL_DELAI=${DRAIN_APPEL_DELAI:-60}
[[ $DRAIN_APPEL_DELAI =~ ^[0-9]+$ ]] && [ "$DRAIN_APPEL_DELAI" -gt 0 ] \
  || { echo "DRAIN_APPEL_DELAI invalide : « $DRAIN_APPEL_DELAI » (secondes attendues)" >&2; exit 2; }
# #2198/N2 : la borne locale dépasse la borne distante de cette marge, pour que
# le `timeout` distant rende son code (124, refus) avant que le client ne tue
# le groupe ; à bornes égales, la réponse distante était perdue.
DRAIN_MARGE_LOCALE=${DRAIN_MARGE_LOCALE:-20}
[[ $DRAIN_MARGE_LOCALE =~ ^[0-9]+$ ]] && [ "$DRAIN_MARGE_LOCALE" -gt 0 ] \
  || { echo "DRAIN_MARGE_LOCALE invalide : « $DRAIN_MARGE_LOCALE » (secondes attendues)" >&2; exit 2; }
# #2198/N4 : les lectures (list, show, --help) n'ont pas le coût d'une pose ou
# d'une levée ; une borne plus courte évite qu'un lien mort ne coûte
# DRAIN_APPEL_DELAI par agent et par lecture. 30 s couvre largement les
# mesures du poste (list ~3,5 s, show ~3,4 s en psql ; moins en psycopg) et
# l'aller-retour systemd-run.
DRAIN_LECTURE_DELAI=${DRAIN_LECTURE_DELAI:-30}
[[ $DRAIN_LECTURE_DELAI =~ ^[0-9]+$ ]] && [ "$DRAIN_LECTURE_DELAI" -gt 0 ] \
  || { echo "DRAIN_LECTURE_DELAI invalide : « $DRAIN_LECTURE_DELAI » (secondes attendues)" >&2; exit 2; }
# #4358 : une lecture `show --json` vide ou illisible (timeout, relève d'un
# rôle élu en cours) n'est pas concluante : relue LECTURE_ESSAIS fois à
# LECTURE_ECART s d'écart avant d'être rendue « illisible ».
LECTURE_ESSAIS=${LECTURE_ESSAIS:-3}
[[ $LECTURE_ESSAIS =~ ^[0-9]+$ ]] && [ "$LECTURE_ESSAIS" -gt 0 ] \
  || { echo "LECTURE_ESSAIS invalide : « $LECTURE_ESSAIS » (entier > 0 attendu)" >&2; exit 2; }
LECTURE_ECART=${LECTURE_ECART:-3}
[[ $LECTURE_ECART =~ ^[0-9]+$ ]] \
  || { echo "LECTURE_ECART invalide : « $LECTURE_ECART » (secondes attendues)" >&2; exit 2; }
# #6528 : l'arrêt prouvé n'attend plus TimeoutStopSec (35 min) en plein tour.
# #8513 : la fin de tour attendue (ARRET_BORNE) vaut la borne ANNONCÉE par
# l'exécuteur — `AMEESH_DRAIN_SECONDS`, 1800 s par défaut, cf.
# src/ameesh/config.py et deploy/systemd/ameesh-runner-agent@.service. Un
# second SIGTERM avant cette borne tue le tour que le runner était en train de
# drainer (28/11 10:29Z : second signal à 301 s, deux tours perdus) ; le
# défaut de 300 s de #6528/#6537 contredisait donc l'annonce. ARRET_BUDGET
# (0 par défaut) est un plafond FACULTATIF par runner ; à 0 chaque runner
# dispose de sa borne entière, et #11716 les arrêts étant menés en parallèle,
# l'étape reste bornée par la plus longue borne d'un runner plus ses phases
# forcées (et non plus par la somme des tours). Puis arrêt forcé (second
# SIGTERM, puis SIGKILL), chacun attendu au plus ARRET_FORCE_BORNE s. État relu
# toutes les ARRET_SONDE s. #6536/N2 : quand il est posé, le budget décompte
# aussi le temps des phases forcées.
ARRET_BORNE=${ARRET_BORNE:-1800}
ARRET_BUDGET=${ARRET_BUDGET:-0}
ARRET_FORCE_BORNE=${ARRET_FORCE_BORNE:-60}
ARRET_SONDE=${ARRET_SONDE:-2}
for _v in ARRET_BORNE ARRET_BUDGET ARRET_FORCE_BORNE; do
  [[ ${!_v} =~ ^[0-9]+$ ]] \
    || { echo "$_v invalide : « ${!_v} » (secondes attendues)" >&2; exit 2; }
done
[[ $ARRET_SONDE =~ ^[0-9]+$ ]] && [ "$ARRET_SONDE" -gt 0 ] \
  || { echo "ARRET_SONDE invalide : « $ARRET_SONDE » (secondes > 0 attendues)" >&2; exit 2; }
# #2184/R3 : une pose distante peut encore committer après la dernière lecture
# du client (SSH coupé, timeout local) ; seule une échéance absolue, comparée
# par la base sous le verrou de ligne, refuse une pose tardive. DRAIN_ECHEANCE
# est la fenêtre laissée à une pose normale (epoch local + cette durée) ;
# DRAIN_BORNE_INSTRUCTION couvre le statement_timeout de la base (30 s par
# défaut, réglable) et DRAIN_DERIVE la dérive d'horloge entre les hôtes (NTP).
DRAIN_ECHEANCE=${DRAIN_ECHEANCE:-15}
DRAIN_BORNE_INSTRUCTION=${DRAIN_BORNE_INSTRUCTION:-30}
DRAIN_DERIVE=${DRAIN_DERIVE:-5}
for _d in DRAIN_ECHEANCE DRAIN_BORNE_INSTRUCTION DRAIN_DERIVE; do
  _v=${!_d}
  [[ $_v =~ ^[0-9]+$ ]] && [ "$_v" -gt 0 ] \
    || { echo "$_d invalide : « $_v » (secondes attendues)" >&2; exit 2; }
done
unset _d _v
mkdir -p "$TRAVAIL"; chmod 700 "$TRAVAIL"

etape() { printf '\n== %s\n' "$*"; }
# #5425 : le battement de staging.sh lit ce fichier : la date de sa derniere
# ecriture prouve le progres du redemarrage glissant, son contenu donne le
# nombre de runners qui fixe l'echeance de l'hote. Jamais bloquant.
signaler_progres() {  # nombre de runners
  [ -n "${STAGING_PROGRES:-}" ] || return 0
  printf '%s\n' "$1" > "$STAGING_PROGRES" 2>/dev/null || true
}
# #2184/N3 : options communes à tous les liens SSH du script. ConnectTimeout
# borne l'établissement ; ServerAliveInterval/CountMax coupent un lien devenu
# muet (30 s) au lieu de laisser la commande suspendue.
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10
          -o ServerAliveInterval=10 -o ServerAliveCountMax=3)
ssh_vm() { ssh "${SSH_OPTS[@]}" "root@$VM" "$@"; }
# #4793 : le venv ne contient pas les exécutables root de l'invité. Mettre
# aussi à jour ceux-ci, sans rejouer le provisionnement (clés/configuration).
# Le helper vient de l'opérateur, les octets de l'arbre visé, y compris lors
# d'un retour vers un commit antérieur à l'introduction du helper.
runtime_invite() {  # transport, arbre exact, [--check]
  local transport=$1 source=$2 verification=${3:-}
  ENTREE_STDIN=1 "$transport" "python3 - '$source' $verification" < "$ICI/guest-runtime.py"
}
# #1969 : le helper de bascule atomique est copié depuis le poste, pour que
# l'installation et le retour emploient la même version quel que soit le
# commit déployé (l'ancien code n'a pas forcément le fichier).
# Exécuté en root : jamais dans /tmp (partagé), mais sous /root, privé.
BASCULE_VM=/root/.cache/ameesh/bascule-$$.py
envoyer_bascule_vm() {
  [ -r "$ICI/bascule.py" ] || { echo "bascule.py introuvable : $ICI/bascule.py" >&2; return 1; }
  ssh_vm "umask 077; mkdir -p ${BASCULE_VM%/*} && cat > $BASCULE_VM" < "$ICI/bascule.py"
}
BASCULE_AGENTS=/home/ameesh/.local/state/ameesh/mise-a-jour/bascule-$$.py
# #6806 : pieces de la garde de staging envoyees depuis le poste (comme
# bascule.py) vers un dossier prive de root sur la cible, puis executees en
# root : jamais depuis l'arbre du compte ameesh, qu'un tour d'agent peut
# ecrire.
GARDE_AGENTS_DIR=/root/.cache/ameesh/garde-$$
envoyer_bascule_agents() {
  local b64
  [ -r "$ICI/bascule.py" ] || { echo "bascule.py introuvable : $ICI/bascule.py" >&2; return 1; }
  b64=$(base64 -w0 "$ICI/bascule.py") || return 1
  utilisateur_agents bash -c "mkdir -p /home/ameesh/.local/state/ameesh/mise-a-jour
    printf %s '$b64' | base64 -d > $BASCULE_AGENTS
    chmod 600 $BASCULE_AGENTS"
}
# Versions de migration du commit $1 (clone du serveur) absentes de la base
# du mesh, une par ligne ; rien si toutes sont passées.
migrations_absentes() {
  local connues faites
  connues=$(ssh_vm "git -C $SRC ls-tree --name-only '$1' src/ameesh/migrations/" \
    | sed -nE 's#.*/0*([0-9]+)_[^/]*\.sql$#\1#p' | sort -n)
  [ -n "$connues" ] || { echo "aucune migration lue dans $1" >&2; exit 1; }
  faites=$(ssh_vm "runuser -u postgres -- psql -X -At -d ameesh -c 'SELECT version FROM schema_migrations'" | sort -n)
  comm -23 <(sort <<<"$connues") <(sort <<<"$faites") | sort -n
}
exiger_migrations() {  # $1 : commit, $2 : ce qu'on s'apprête à faire
  local absentes
  absentes=$(migrations_absentes "$1" | tr '\n' ' ') || exit 1
  [ -z "$absentes" ] && return 0
  echo "migrations ${absentes}absentes de la base du mesh : lancer d'abord « poste.sh migrer » ($2 refusé)" >&2
  exit 1
}
# HEAD du clone de la cible (agents ou serveur) : un commit dont la présence
# distante est prouvée, utilisable comme base du paquet. Vide si illisible.
tete_clone_distante() {
  if [ "$MODE" = agents ]; then
    utilisateur_agents bash -c 'git -C /home/ameesh/.local/share/ameesh/src rev-parse --verify "HEAD^{commit}" 2>/dev/null || true'
  else
    ssh_vm "git -C $SRC rev-parse --verify 'HEAD^{commit}' 2>/dev/null || true"
  fi
}
# Envoie le commit $1 dans un fichier temporaire de la cible $2 (root@…) : paquet
# git du poste pour un clone qui n'atteint pas l'origine (le dépôt local doit
# contenir le commit). La seule base exclue est le HEAD de la cible, que la
# cible prouve présente avant l'envoi ; sans base lisible, ou si l'exclusion
# vide le paquet, le paquet est autonome — plus de « Refusing to create empty
# bundle » pour une cible déjà fusionnée dans origin/main (#1252 B4). Le nom
# distant vient de `mktemp` (créé en 0600 par le root distant : ni nom fixe
# pré-créable, ni symlink exploitable), puis la cible est rendue lisible par le
# compte ameesh (`chmod 644` sur la cible : le umask du root distant ne décide
# pas de la lecture). Le chemin créé est publié dans PAQUET_DISTANT ; l'appelant
# le retire après le fetch (#1252 R2 : lisibilité et nom non devinable).
paquet_git() {
  local sha=$1 hote=$2 base distant
  PAQUET_DISTANT=
  git -C "$DEPOT" cat-file -e "$sha^{commit}" 2>/dev/null \
    || { echo "commit $sha absent du dépôt local : paquet git impossible" >&2; return 1; }
  base=$(tete_clone_distante) || true
  [[ $base =~ ^[0-9a-fA-F]{40}$ ]] \
    && git -C "$DEPOT" cat-file -e "$base^{commit}" 2>/dev/null || base=
  # #1155 : la création du paquet est déléguée à `paquet-git.sh` (exclusions
  # calculées sur les objets réellement présents chez le destinataire, ref
  # temporaire retirée dans tous les cas) ; #1252 B4 : une base inconnue ou
  # égale au commit visé est ignorée, le paquet reste autonome.
  "$ICI/paquet-git.sh" "$DEPOT" refs/mise-a-jour/vm "$sha" \
    "$TRAVAIL/ameesh.bundle" "$base" \
    || { rm -f "$TRAVAIL/ameesh.bundle"; return 1; }
  distant=$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$hote" \
              'umask 077; mktemp /tmp/ameesh.bundle.XXXXXX') \
    || { rm -f "$TRAVAIL/ameesh.bundle"
         echo "fichier temporaire distant impossible : paquet git non envoyé" >&2; return 1; }
  [[ $distant =~ ^/[A-Za-z0-9._/-]+$ ]] \
    || { ssh -o BatchMode=yes "$hote" "rm -f '$distant'" 2>/dev/null || true
         rm -f "$TRAVAIL/ameesh.bundle"
         echo "chemin distant inattendu : $distant" >&2; return 1; }
  chmod 644 "$TRAVAIL/ameesh.bundle"
  scp -q -o BatchMode=yes "$TRAVAIL/ameesh.bundle" "$hote:$distant" \
    || { ssh -o BatchMode=yes "$hote" "rm -f '$distant'" 2>/dev/null || true
         rm -f "$TRAVAIL/ameesh.bundle"; return 1; }
  ssh -o BatchMode=yes "$hote" "chmod 644 '$distant'" \
    || { ssh -o BatchMode=yes "$hote" "rm -f '$distant'" 2>/dev/null || true
         rm -f "$TRAVAIL/ameesh.bundle"; return 1; }
  rm -f "$TRAVAIL/ameesh.bundle"
  PAQUET_DISTANT=$distant
}
# Commandes sur la VM d'agents : utilisateur ameesh et son bus systemd,
# la base reste celle de la configuration du compte de l’unité.
# -n : le client consomme son entrée standard même quand la commande distante
# ne la lit pas. Sans lui, la boucle `while read` de controler_agents lui livre
# la liste des agents et n'en contrôle qu'un seul (#1455).
# #3311 : ENTREE_STDIN=1 (via utilisateur_agents_stdin) transmet au contraire
# l'entrée standard, pour faire lire le helper de preuve du venv sur la cible.
ssh_agents() {
  local opts=("${SSH_OPTS[@]}")
  [ "${ENTREE_STDIN:-}" = 1 ] || opts+=(-n)
  if [ "${BORNE_APPEL_DRAIN:-}" = 1 ]; then
    # #2198/N2 : la borne locale (BORNE_APPEL_LOCAL) dépasse toujours la borne
    # distante, pour laisser le `timeout` distant rendre son code.
    appel_drain "${BORNE_APPEL_LOCAL:-$DRAIN_APPEL_DELAI}" \
      ssh "${opts[@]}" "$AGENTS_SSH" "$@"
  else ssh "${opts[@]}" "$AGENTS_SSH" "$@"; fi
}
utilisateur_agents() {
  local commande; printf -v commande '%q ' "$@"
  ssh_agents "set -euo pipefail
    uid=\$(id -u ameesh)
    runuser -u ameesh -- env HOME=/home/ameesh XDG_RUNTIME_DIR=/run/user/\$uid \
      DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/\$uid/bus $commande"
}
# #3311 : même environnement que utilisateur_agents, entrée standard ouverte.
utilisateur_agents_stdin() {
  ENTREE_STDIN=1 utilisateur_agents "$@"
}
commande_agents() {
  # Use the runner's systemd EnvironmentFile parser, including literal $/#.
  # `systemd-run -p` does not expand the `%h` specifier (a transient unit's
  # properties are not specifier-expanded): it would refuse
  # `EnvironmentFile=%h/...` as "not absolute" (#1133). Expand $HOME in the
  # shell, where it is the ameesh home set by `utilisateur_agents`.
  utilisateur_agents bash -c 'set -euo pipefail
    test -r "$HOME/.config/ameesh/env" \
      || { echo "runner environment file unreadable: $HOME/.config/ameesh/env" >&2; exit 1; }
    exec systemd-run --user --pipe --wait --quiet \
      -p EnvironmentFile="$HOME/.config/ameesh/env" -- "$@"' -- "$@"
}
ameesh_agents() { commande_agents /home/ameesh/.local/share/ameesh/venv/bin/ameesh "$@"; }
python_agents() { commande_agents /home/ameesh/.local/share/ameesh/venv/bin/python "$@"; }
# Borne tout l'appel, transport SSH compris. Un keepalive ne limite pas une
# commande sur un lien vivant. Python est déjà requis sur le poste ; le groupe
# est tué avant de récolter le chef, descendants compris.
# #2198/N1 : l'enfant est dans sa propre session (start_new_session), donc le
# signal reçu par le client (SIGINT/SIGTERM) ne l'atteint pas tout seul : on le
# transmet au groupe de l'enfant, puis on meurt du signal reçu (#2578).
appel_drain() {  # $1 : délai local ; $2… : commande
  python3 - "$@" <<'PY'
import os, signal, subprocess, sys

delai = int(sys.argv[1])
p = None
recus = []


class Interrompu(Exception):
    def __init__(self, signum):
        self.signum = signum


# #11515 : gestionnaires installés avant Popen. Un signal reçu avant que `p`
# soit connu est noté, sans interrompre le lancement, puis transmis dès le
# retour de Popen ; sinon KeyboardInterrupt laissait l'enfant orphelin. Seul
# le premier signal lève l'exception.
def transmettre(signum, frame):
    recus.append(signum)
    if p is not None and len(recus) == 1:
        raise Interrompu(signum)


for _sig in (signal.SIGINT, signal.SIGTERM):
    signal.signal(_sig, transmettre)


def tuer_groupe(sig):
    try:
        os.killpg(p.pid, sig)
    except ProcessLookupError:
        pass


try:
    p = subprocess.Popen(sys.argv[2:], start_new_session=True)
    if recus:
        raise Interrompu(recus[0])
    code = p.wait(timeout=delai)
except Interrompu as e:
    # Ne pas laisser l'enfant orphelin : le signal est transmis, une courte
    # grâce lui est laissée, puis le groupe est tué s'il résiste.
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, signal.SIG_IGN)
    tuer_groupe(e.signum)
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        tuer_groupe(signal.SIGKILL)
        p.wait()
    print("appel de drain interrompu (signal %d transmis)" % e.signum,
          file=sys.stderr)
    # #2578 : mourir du signal reçu, comme l'enfant. Un code de sortie
    # 128+sig est une sortie ordinaire : appelé directement (hors $(…) ou
    # pipeline), le script de déploiement continuerait après le Ctrl-C ;
    # bash n'arrête la commande en cours que si elle est tuée par le signal.
    signal.signal(e.signum, signal.SIG_DFL)
    os.kill(os.getpid(), e.signum)
except subprocess.TimeoutExpired:
    tuer_groupe(signal.SIGKILL)
    p.wait()
    print("appel de drain expiré", file=sys.stderr)
    sys.exit(124)
sys.exit(code)
PY
}
# La VM est Linux : sa propre borne évite une commande distante orpheline
# après perte du client. Elle ne dépend pas des outils installés sur le poste.
ameesh_agents_drain() {
  BORNE_APPEL_DRAIN=1 BORNE_APPEL_LOCAL=$((DRAIN_APPEL_DELAI + DRAIN_MARGE_LOCALE)) \
    commande_agents timeout --kill-after=5 "$DRAIN_APPEL_DELAI" \
    /home/ameesh/.local/share/ameesh/venv/bin/ameesh "$@"
}
# #2198/N4 : lectures (list, show, --help) bornées par leur propre délai, plus
# court que celui d'une pose ou d'une levée.
ameesh_agents_lecture() {
  BORNE_APPEL_DRAIN=1 BORNE_APPEL_LOCAL=$((DRAIN_LECTURE_DELAI + DRAIN_MARGE_LOCALE)) \
    commande_agents timeout --kill-after=5 "$DRAIN_LECTURE_DELAI" \
    /home/ameesh/.local/share/ameesh/venv/bin/ameesh "$@"
}
ameesh_local_drain() {
  appel_drain "$DRAIN_APPEL_DELAI" "$AMEESH" "$@"
}
# #4358 : `show --json` d'une persona, relu tant qu'il n'est pas un objet JSON,
# au plus LECTURE_ESSAIS fois. Rc 3 (non concluant, que l'appelant traite sans
# échec d'étape) seulement si la dernière lecture a rendu code 0 avec une
# sortie vide ou tronquée, a été coupée par sa borne (124, 137) ou a perdu son
# transport SSH (255, déjà incertain pour poser_drain) : la relève d'un rôle
# élu, un lien passager. Une erreur explicite du CLI reste un échec (rc 1,
# #3114)
# $2… : la commande de lecture du mode.
lire_show() {  # persona commande… → objet JSON sur une ligne ; rc 3 si illisible
  local p=$1 sortie essai rc
  shift
  for ((essai = 1; essai <= LECTURE_ESSAIS; essai++)); do
    rc=0; sortie=$("$@" show "$p" --json) || rc=$?
    if [ "$rc" = 0 ] && python3 -c 'import json,sys
r = json.loads(sys.stdin.read())
if not isinstance(r, dict): sys.exit(1)
print(json.dumps(r))' <<<"$sortie" 2>/dev/null; then
      return 0
    fi
    if ((essai < LECTURE_ESSAIS)); then sleep "$LECTURE_ECART"; fi
  done
  case $rc in
    0|124|137|255)
      echo "$p : lecture du registre vide, tronquée, coupée ou sans transport (code $rc, $LECTURE_ESSAIS essais)" >&2
      return 3 ;;
  esac
  echo "$p : lecture du registre en erreur (code $rc, $LECTURE_ESSAIS essais)" >&2
  return 1
}
lire_bail() {  # rc 3 : registre illisible (#4358), rc 1 : placement modifié
  local ligne
  if [ "$MODE" = agents ]; then
    ligne=$(lire_show "$1" ameesh_agents_lecture) || return
    python3 -c 'import json,sys
r = json.loads(sys.stdin.read())
if r.get("host") != sys.argv[1]: sys.exit("placement modifié")
print(json.dumps(r))' "$HOTE_AGENTS" <<<"$ligne"
  else lire_show "$1" "$AMEESH"; fi
}
# #3412 : après un redémarrage, un rôle élu peut passer à un autre hôte
# candidat ; l'élection le fait à une époque supérieure, c'est l'issue normale
# de la gouvernance élue (§11), pas une perte de bail. Lit `role status` par le
# CLI qui vient d'être basculé et rend le détail du transfert quand il est
# légitime ; 1 sinon (le bail n'est pas repris par un autre hôte candidat).
role_elu_repris_ailleurs() {  # persona epoch-before
  local p=$1 avant=$2 rapport
  rapport=$(ameesh_agents_lecture role status "$p" --json) || return 1
  python3 -c 'import json,sys
avant, hote = int(sys.argv[1]), sys.argv[2]
try:
    row = json.loads(sys.stdin.read().strip().splitlines()[0])
except (ValueError, IndexError):
    raise SystemExit(1)
holder = row.get("holder")
epoque = int(row.get("epoch") or 0)
candidats = {c.get("host") for c in row.get("candidates") or ()}
if not row.get("elected") or not holder or holder == hote:
    raise SystemExit(1)
if epoque <= avant or holder not in candidats:
    raise SystemExit(1)
print("bail du rôle élu repris par %s (époque %d > %d) — reprise normale"
      % (holder, epoque, avant))' "$avant" "$HOTE_AGENTS" <<<"$rapport"
}
# #4112/#4239 : l'exécuteur arrêté a-t-il réservé le rôle élu à cet hôte
# (#4086) ? Son journal depuis le début du redémarrage le dit (`elected role
# reserved to <hôte>`). La réservation ne fait plus échouer la reprise
# ailleurs : un hôte encore sur l'ancien code l'ignore, et elle expire en
# 90 s ; la relève reste l'issue normale du §11 (#4239). Le journal qualifie
# seulement l'avertissement (reprise locale non concluante, sans retour).
reservation_ecrite() {  # persona epoch-depuis
  local journal
  journal=$(utilisateur_agents journalctl --user -u "$(unite_agents "$1")" \
    --since "@$2" --no-pager -o cat) || return 1
  grep -qF "] elected role reserved to $HOTE_AGENTS for " <<<"$journal"
}
statut_de_json() { python3 -c 'import json,sys; print(json.load(sys.stdin).get("status") or "")'; }
statut() {  # #4358 : « illisible » plutôt qu'une trace JSONDecodeError
  local ligne
  ligne=$(lire_bail "$1") || { echo illisible; return 0; }
  statut_de_json <<<"$ligne"
}
# #7717 : la pause lisible au registre (`show --json`), budget d'abord puis
# opérateur. Un agent dans cet état ne peut commencer aucun tour : son bail
# n'est pas à reprendre, et le contrôle porte sur le venv chargé.
# #9573 : le sommeil automatique du découpage (#3256 §2.3) est distingué
# d'une vraie pause opérateur : c'est un état sain pour la vérification de
# l'hôte, seule la pause opérateur reste signalée. La classification vit dans
# `pause-type.py`, commune à vm.sh et poste.sh.
pause_de_json() {  # stdin : show JSON → « budget », « sommeil », « opérateur » ou vide
  python3 "$ICI/pause-type.py"
}
# #9645 : un hôte en retrait (draining, ou returning prises fermées) ne peut
# ouvrir aucun tour : ses agents n'ont donc pas de bail à reprendre, et son
# contrôle de préflight ne doit pas échouer sur cette absence. Le prédicat est
# celui de `begin_turn` (`ameesh_agent_claims_open`, 0417/0552), lu sur la base
# du mesh ; la tolérance ne vaut que pour un retrait volontaire (`draining` ou
# `returning`), jamais pour un hôte `lost` ni pour une simple fermeture de
# fence. Une lecture impossible (base, fonction absente sur un schéma
# antérieur) ne conclut rien et laisse la règle stricte du bail s'appliquer.
# 0 = prises fermées.
prises_fermees_agents() {  # persona
  local etat
  etat=$(python_agents -c 'import sys
from ameesh import config, db
conn = db.connect(config.load())
try:
    ligne = conn.query(
        "SELECT h.mode AS mode, ameesh_agent_claims_open(h.host, %s) AS ouvert"
        " FROM host_lifecycle h WHERE h.host = %s",
        (sys.argv[2], sys.argv[1]))
    if not ligne:
        raise SystemExit(3)
    mode, ouvert = ligne[0].get("mode"), ligne[0].get("ouvert")
    if mode not in ("draining", "returning") or not isinstance(ouvert, bool):
        raise SystemExit(3)
    print("fermees" if not ouvert else "ouvertes")
except SystemExit:
    raise
except Exception:
    raise SystemExit(3)
finally:
    conn.close()' "$HOTE_AGENTS" "$1") || return 1
  [ "$etat" = fermees ]
}
# #10116 : un hôte d'agents tout juste revenu (VM réveillée par l'adaptateur)
# rouvre ses prises avant que ses exécuteurs ne soient relancés ; le préflight
# qui tombe dans cet intervalle dit « bail absent » sans dire pourquoi. Cette
# lecture nomme le retour réel : `returning` prises ouvertes, ou `available`,
# dont la dernière transition date de moins de STAGING_RETOUR_RECENT_S.
# 0 et HH:MM (UTC) si le retour est récent ; 1 sinon ; 3 si la lecture échoue
# (non concluant : jamais un retour récent supposé).
retour_recent_agents() {
  local seuil=${STAGING_RETOUR_RECENT_S:-900}
  [[ $seuil =~ ^[0-9]+$ ]] && [ "$seuil" -gt 0 ] || seuil=900
  python_agents -c 'import sys, time
from ameesh import config, db
conn = None
try:
    conn = db.connect(config.load())
    lignes = conn.query(
        "SELECT mode, claims_open,"
        " extract(epoch FROM now() - updated_at)::float8 AS age_s,"
        " extract(epoch FROM updated_at)::float8 AS updated_ts"
        " FROM host_lifecycle WHERE host = %s", (sys.argv[1],))
    if not lignes:
        raise SystemExit(1)
    mode = lignes[0].get("mode")
    ouvert = lignes[0].get("claims_open")
    age = lignes[0].get("age_s")
    stamp = lignes[0].get("updated_ts")
    if mode not in ("available", "returning") or ouvert is not True:
        raise SystemExit(1)
    if age is None or stamp is None or float(age) > float(sys.argv[2]):
        raise SystemExit(1)
    print(time.strftime("%H:%M", time.gmtime(float(stamp))))
except SystemExit:
    raise
except Exception:
    raise SystemExit(3)
finally:
    if conn is not None:
        conn.close()' "$HOTE_AGENTS" "$seuil"
}
heure_base() {
  if [ "$MODE" = agents ]; then
    python_agents -c 'from ameesh import config,db
conn = db.connect(config.load())
try: print(conn.query("SELECT extract(epoch FROM clock_timestamp()) AS ts")[0]["ts"])
finally: conn.close()'
  else
    ssh_vm "runuser -u postgres -- psql -X -At -d ameesh -c 'SELECT extract(epoch FROM clock_timestamp())'"
  fi
}
proprietaire_de() {
  local sortie id unite pid
  if [ "$MODE" = agents ]; then
    unite=$(unite_agents "$1")
    sortie=$(utilisateur_agents systemctl --user show -p ExecStart --value "$unite") || return 1
  else
    unite=ameesh-runner@$1
    sortie=$(ssh_vm "systemctl show -p ExecStart --value $unite") || return 1
  fi
  id=$(bail_runner_id <<<"$sortie") \
    || { echo "$unite: ExecStart unreadable" >&2; return 1; }
  if [ -n "$id" ]; then echo "$id"
  else
    if [ "$MODE" = agents ]; then
      pid=$(utilisateur_agents systemctl --user show -p MainPID --value "$unite") || return 1
    else pid=$(ssh_vm "systemctl show -p MainPID --value $unite") || return 1; fi
    echo ":$pid"
  fi
}
# #1152 : systemctl sur une unité, sur le bon bus — bus utilisateur d'ameesh
# (mode agents) ou VM (mode serveur). Les mots de commande sont fixes et un nom
# d'unité n'a pas d'espace : la chaîne ssh est sûre.
unite_systemctl() {  # unité commande [arguments]
  local u=$1; shift
  if [ "$MODE" = agents ]; then utilisateur_agents systemctl --user "$@" "$u"
  else ssh_vm "systemctl $* $u"; fi
}
# #1152 : arrêt PROUVÉ avant tout démarrage. Le SIGTERM de `stop` ferme
# l'admission : le tour en cours se termine (drainage), plus aucun nouveau
# tour ne part. On ne décide pas d'arrêter sur une lecture de statut — un tour
# peut partir juste après elle — et on ne relance jamais au-dessus d'un
# processus vivant. Clear a preexisting failure BEFORE stop (#1907), so a new
# failure during drainage stays visible.
# #4437 : l'arrêt seul sert à une unité masquée encore active, qui ne peut pas
# être rechargée (systemd refuse de la démarrer).
# #6528 : l'attente est bornée (ARRET_BORNE, plafond facultatif ARRET_BUDGET).
# #8513 : ARRET_BORNE vaut la borne de drainage annoncée par l'exécuteur ; le
# second SIGTERM n'arrive donc qu'après elle. Un tour encore en cours est alors
# arrêté par ce second SIGTERM au processus principal : le runner arrête le
# tour et remet sa consigne en attente (`request_stop`) ; s'il ne sort pas,
# SIGKILL au groupe de l'unité. Le point sûr est l'absence de processus :
# inactive, ou failed (SIGKILL, délai d'arrêt) avec un cgroup vide, et
# MainPID=0. Un processus restant n'est jamais prouvé.
attendre_arret() {  # unité borne — 0 hors service, 1 encore actif, 2 illisible
  local u=$1 n=$(( $2 / ARRET_SONDE )) i etat
  for ((i = 0; ; i++)); do
    etat=$(unite_systemctl "$u" show -p ActiveState --value) || return 2
    case $etat in inactive|failed) return 0 ;; esac
    ((i < n)) || return 1
    sleep "$ARRET_SONDE"
  done
}
cgroup_vide() {  # unité — 0 si aucun processus ne reste dans son cgroup
  local cg f
  cg=$(unite_systemctl "$1" show -p ControlGroup --value) || return 1
  [ -n "$cg" ] || return 0
  # un chemin de cgroup est absolu, sans `..` ; une autre sortie est illisible
  [[ $cg == /* && $cg != *..* ]] || return 1
  f=/sys/fs/cgroup$cg/cgroup.procs
  # #6536/N1 : une lecture en échec n'est pas un cgroup vide ; seul un fichier
  # disparu (cgroup supprimé par systemd, même pendant la lecture) l'est.
  if [ "$MODE" = agents ]; then
    utilisateur_agents sh -c 'p=$(cat "$1") || { [ ! -e "$1" ]; exit; }; [ -z "$p" ]' sh "$f"
  else
    printf -v f '%q' "$f"
    ssh_vm "p=\$(cat $f) || { [ ! -e $f ]; exit; }; [ -z \"\$p\" ]"
  fi
}
# Le client `systemctl stop` est borné par `timeout` (code 124) : le job
# d'arrêt, lui, continue dans systemd, et le drainage avec lui.
stop_borne() {  # unité borne
  if [ "$MODE" = agents ]; then
    utilisateur_agents timeout "$2" systemctl --user stop "$1"
  else ssh_vm "timeout $2 systemctl stop $1"; fi
}
arreter_hors_tour() {  # unité — 0 quand l'arrêt est prouvé (aucun processus, MainPID=0)
  local u=$1 etat pid debut borne rc plafond
  etat=$(unite_systemctl "$u" show -p ActiveState --value) \
    || { echo "$u : lecture d'ActiveState impossible — aucun démarrage" >&2; return 1; }
  if [ "$etat" = failed ]; then
    unite_systemctl "$u" reset-failed \
      || { echo "$u : reset-failed échoue — aucun démarrage" >&2; return 1; }
  fi
  plafond=$ARRET_BUDGET
  borne=$ARRET_BORNE
  if ((plafond > 0)); then ((borne <= plafond)) || borne=$plafond; fi
  ((borne > 0)) || borne=1  # `timeout 0` ne borne rien
  debut=$(horloge)
  etape "$u : attente de fin de tour (au plus $borne s) — arrêt prouvé en cours"
  rc=0; stop_borne "$u" "$borne" || rc=$?
  case $rc in
    0) ;;
    124) rc=1 ;;  # tour encore en cours : arrêt forcé ci-dessous
    *) echo "$u : l'arrêt échoue après $(( $(horloge) - debut )) s (code $rc) — aucun démarrage" >&2
       return 1 ;;
  esac
  if [ "$rc" = 1 ]; then
    echo "$u : tour encore en cours après $borne s — arrêt forcé : second SIGTERM, le tour s'arrête et sa consigne est remise en attente" >&2
    unite_systemctl "$u" kill --kill-who=main --signal=SIGTERM || true
    rc=0; attendre_arret "$u" "$ARRET_FORCE_BORNE" || rc=$?
  fi
  if [ "$rc" = 1 ]; then
    echo "$u : encore actif $ARRET_FORCE_BORNE s après le second SIGTERM — SIGKILL au groupe de l'unité" >&2
    unite_systemctl "$u" kill --kill-who=all --signal=SIGKILL || true
    rc=0; attendre_arret "$u" "$ARRET_FORCE_BORNE" || rc=$?
  fi
  # #6536/N2 : quand un plafond est posé, les phases forcées comptent aussi
  # dans le budget de l'étape. #8513 : sans plafond (0), chaque unité garde sa
  # borne entière et l'étape reste bornée par le nombre d'unités.
  if ((plafond > 0)); then
    ARRET_BUDGET=$(( plafond - ($(horloge) - debut) ))
    ((ARRET_BUDGET > 0)) || ARRET_BUDGET=0
  fi
  if [ "$rc" != 0 ]; then
    echo "$u : arrêt non prouvé (unité encore active après SIGKILL, ou état illisible) — aucun démarrage" >&2
    return 1
  fi
  etat=$(unite_systemctl "$u" show -p ActiveState --value) || return 1
  pid=$(unite_systemctl "$u" show -p MainPID --value) || return 1
  if [ "$pid" != 0 ]; then
    echo "$u : arrêt non prouvé (ActiveState=$etat, MainPID=$pid) — aucun démarrage" >&2
    return 1
  fi
  case $etat in
    inactive) ;;
    failed)
      cgroup_vide "$u" \
        || { echo "$u : arrêt non prouvé (ActiveState=failed, processus restant dans le cgroup ou cgroup illisible) — aucun démarrage" >&2; return 1; }
      unite_systemctl "$u" reset-failed \
        || { echo "$u : reset-failed échoue — aucun démarrage" >&2; return 1; }
      etat=$(unite_systemctl "$u" show -p ActiveState --value) || return 1
      [ "$etat" = inactive ] \
        || { echo "$u : reset-failed sans effet (ActiveState=$etat) — aucun démarrage" >&2; return 1; }
      echo "$u : failed après l'arrêt (SIGKILL ou délai d'arrêt), aucun processus restant — arrêt prouvé, échec effacé" ;;
    *)
      echo "$u : arrêt non prouvé (ActiveState=$etat, MainPID=$pid) — aucun démarrage" >&2
      return 1 ;;
  esac
  if ((plafond > 0)); then
    etape "$u : arrêt prouvé — attente $(( $(horloge) - debut )) s, budget d'arrêt restant $ARRET_BUDGET s"
  else
    etape "$u : arrêt prouvé — attente $(( $(horloge) - debut )) s, budget d'arrêt sans plafond"
  fi
}
redemarrer_hors_tour() {  # unité — 0 quand l'arrêt est prouvé puis l'unité démarrée
  local u=$1
  arreter_hors_tour "$u" || return 1
  unite_systemctl "$u" start || { echo "$u : le démarrage échoue" >&2; return 1; }
}
# #4373 : `list --json` est relu tant qu'il n'est pas un tableau JSON, au plus
# LECTURE_ESSAIS fois (même politique que lire_show, #4358) : une sortie vide
# ou coupée (code 0 vide, 124, 137, 255) est passagère — relève d'un rôle élu,
# lien qui tombe — et ne fait plus échouer l'étape de staging. Une erreur
# explicite du CLI reste un échec (#3114). Un registre encore illisible après
# relectures rend rc 3 : sans liste, l'appelant ne peut ni redémarrer ni
# contrôler les exécuteurs, et un hôte vide ne doit pas être vert (#4239).
lire_liste() {  # → tableau JSON sur une ligne ; rc 3 si illisible
  local sortie essai rc essais=${LECTURE_ESSAIS:-3} ecart=${LECTURE_ECART:-3}
  # #4358 valide ces paramètres quand il les définit ; seuls, on les borne à
  # la même politique (3 lectures, 3 s d'écart).
  [[ $essais =~ ^[0-9]+$ ]] && [ "$essais" -gt 0 ] || essais=3
  [[ $ecart =~ ^[0-9]+$ ]] || ecart=3
  for ((essai = 1; essai <= essais; essai++)); do
    rc=0; sortie=$(ameesh_agents_lecture list --json) || rc=$?
    if [ "$rc" = 0 ] && sortie=$(python3 -c 'import json,sys
rows = json.loads(sys.stdin.read())
if not isinstance(rows, list): sys.exit(1)
print(json.dumps(rows))' <<<"$sortie" 2>/dev/null); then
      printf '%s\n' "$sortie"
      return 0
    fi
    if ((essai < essais)); then sleep "$ecart"; fi
  done
  case $rc in
    0|124|137|255)
      echo "registre de $HOTE_AGENTS : lecture vide, tronquée, coupée ou sans transport (code $rc, $essais essais)" >&2
      return 3 ;;
  esac
  echo "registre de $HOTE_AGENTS : lecture en erreur (code $rc)" >&2
  return 1
}
# Lecture sur l'hôte, jamais depuis PERSONAS_VM ni les unités déjà actives :
# une unité manquante doit être contrôlée elle aussi. Ignorer et nommer les
# noms invalides ; ne pas transformer un registre vide en succès.
# `avec-arretes` inclut les personas arrêtées du registre : le redémarrage de
# déploiement doit recharger leur unité si elle tourne encore (#1633), là où le
# contrôleur ne les attend pas (aucun bail d'une persona arrêtée) mais prouve
# le venv d'une unité encore active (#4437).
agents_du_registre() {
  local arretes=${1:-} noms liste
  liste=$(lire_liste) || return $?
  noms=$(python3 -c 'import json,re,sys
rows = json.loads(sys.stdin.read())
avec_arretes = sys.argv[2:] == ["avec-arretes"]
# Même règle que ameesh.config.NAME_RE (config.py:48), utilisée par
# registry._check_name : 1 à 64 caractères, lettres/chiffres puis . _ -.
names = set()
for r in rows:
    if r.get("host") != sys.argv[1] or (r.get("mode") or "execute") != "execute":
        continue
    # #4239 : un agent retire du registre (resident experimental, cas
    # pilot-resident-4064) sort du staging ; ameesh list le montre encore
    # avec retired_ts.
    if r.get("retired_ts"):
        continue
    if r.get("status") == "stopped" and not avec_arretes:
        continue
    name = r.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        print("agent " + repr(name) + " : nom invalide dans le registre, ignoré", file=sys.stderr)
        continue
    names.add(name)
names = sorted(names)
if not names: sys.exit("aucun agent à mener sur " + sys.argv[1])
print("\n".join(names))' "$HOTE_AGENTS" "$arretes" <<<"$liste") || return 1
  printf '%s\n' "$noms"
}

unite_agents() { printf 'ameesh-runner-agent@%s.service' "$1"; }
# #4239 : état systemd de l'unité d'une persona. Une unité absente ou illisible
# rend rc 1 : l'appelant la traite comme à mener (jamais un succès silencieux).
# Seuls `disabled` et `masked` sont reconnus « hors périmètre » : aucun
# exécuteur actif n'est attendu, mais une unité encore active doit tout de
# même charger le code installé (#4437).
etat_unite_agents() {  # persona → UnitFileState
  utilisateur_agents systemctl --user show -p UnitFileState --value \
    "$(unite_agents "$1")" 2>/dev/null
}
# #7785 : personas du registre (ni arrêtées ni retirées) dont l'unité runner est
# désactivée ou masquée sur cet hôte, une par ligne. La santé staging reçoit
# ces noms : leur courrier est un avertissement nommant `agent retire`, jamais
# un KO de déploiement — le retrait volontaire d'un exécuteur ne doit pas faire
# revenir un staging en arrière. Une unité illisible n'est pas devinée : elle
# n'est pas listée, et la santé reste stricte pour cette persona. Un hôte sans
# agent n'est pas une erreur.
unites_desactivees() {
  local noms p etat rc=0
  noms=$(agents_du_registre) || rc=$?
  case "$rc" in
    0) ;;
    1) return 0 ;;  # aucun agent à mener sur cet hôte
    *) return "$rc" ;;
  esac
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    etat=$(etat_unite_agents "$p") || continue
    case "$etat" in
      disabled|masked) printf '%s\n' "$p" ;;
    esac
  done <<<"$noms"
}
# #4248 : un rôle élu (§11) a un exécuteur sur chaque hôte candidat, mais le
# registre ne porte que l'hôte du bail : agents_du_registre ne voit pas ici le
# candidat en attente, qui restait sur l'ancien code puis reprenait le bail.
# Les unités actives de l'hôte font foi pour le code chargé. $1… : personas
# déjà menées par le registre ; sortie : les autres unités actives.
# #4437 : redemarrer et controler passent le même périmètre mené, pour que le
# balayage des unités actives couvre exactement ce que l'autre commande a
# ignoré.
unites_hors_registre() {
  local sortie u p q connu
  sortie=$(utilisateur_agents systemctl --user list-units 'ameesh-runner-agent@*.service' \
    --state=active --plain --no-legend) \
    || { echo "unités ameesh-runner-agent@ actives illisibles sur $HOTE_AGENTS" >&2; return 1; }
  while read -r u _; do
    [ -n "$u" ] || continue
    p=${u#ameesh-runner-agent@}; p=${p%.service}
    if [ "$(unite_agents "$p")" != "$u" ] \
        || ! [[ $p =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]; then
      echo "unité $u : nom invalide, ignorée" >&2; continue
    fi
    connu=0
    for q in "$@"; do [ "$q" = "$p" ] && connu=1; done
    [ "$connu" = 1 ] || printf '%s\n' "$p"
  done <<<"$sortie"
}
echec_agent() {
  echo "$1 : $2 — journalctl --user -u $(unite_agents "$1") -n 50 (utilisateur ameesh sur $AGENTS_SSH)" >&2
}

# --- #2152 : drain d'un agent qui enchaîne les tours -------------------------
# Attendre qu'un agent enchaînant les tours de continuation rende la main ne
# finit jamais (16-17/10 : 57 min, puis de nouveau). Avec DRAIN_ATTENTE > 0, le
# redémarrage pose d'abord les pauses de tous les agents en tour ou au repos
# (#3114, #3120), puis arrête les unités en parallèle et attend chacune avec sa
# borne (#11716) : les fins de tour se chevauchent, une persona idle ne peut
# plus commencer un tour pendant le balayage, et l'étape dure le plus long tour.
# L'arrêt prouvé prend ensuite la suite ; l'unité est redémarrée, puis la pause
# est levée — jamais un tour interrompu. Le mesh journalise la pose et la levée
# (operator_pause_events).
#
# Identité du drain (R1 B1/B2) : le motif exact de la pause — unique par pose
# (jeton) — est l'identité stable de l'opération. La levée passe par
# « resume --operator --expect-reason <motif> », conditionnel et atomique côté
# base : une pause étrangère, même posée après une levée externe et avant
# notre reprise, n'est jamais levée (aucune course lecture → écriture). Si la
# réponse de la pause est perdue ou illisible (SSH coupé, JSON tronqué), le
# script réconcilie par l'état réel : la pause en place est la nôtre (motif
# identique) et le drain continue, sinon rien n'est levé ni redémarré. Aucun
# drain ne survit à sa sortie (trap EXIT).
#
# Geste d'opérateur : pause et reprise passent par le CLI local, qui refuse
# une session liée à un agent (bad_actor). Le drain exige donc un chemin
# opérateur humain (vm.sh lancé hors session d'agent) ; sinon la pose est
# refusée, le script s'arrête sans redémarrer l'agent et le dit.
DRAINS=()  # entrées « persona<TAB>motif<TAB>échéance locale<TAB>incertain »
DRAINS_INDISPONIBLES=()  # personas dont la pose a été refusée
DRAINS_NON_LEVES=()      # personas dont notre pause n'a pas pu être levée
ILLISIBLES_REPORTEES=()  # #4358 : personas relues en fin de balayage
ILLISIBLES=()            # #4358 : personas laissées en l'état, registre illisible
OPERATEUR_DRAIN=
# #2184/N4 : l'horloge du drain est injectable par les bancs (fichier de
# secondes), pour ne pas dépendre d'un budget de temps réel ; en production,
# c'est l'horloge monotone du shell.
horloge() {
  if [ -n "${HORLOGE_FICHIER:-}" ] && [ -r "$HORLOGE_FICHIER" ]; then
    cat "$HORLOGE_FICHIER"
  else
    printf '%s' "$SECONDS"
  fi
}
# #2184/R3 : échéance absolue remise à la base. En test, `date` est injecté et
# suit HORLOGE_FICHIER ; en production, l'epoch du poste (hôtes NTP).
horloge_epoque() {
  date +%s
}
drain_lieu() {
  if [ "$MODE" = agents ]; then printf 'agents %s sur %s' "$ACTION" "$HOTE_AGENTS"
  else printf '%s sur %s' "$ACTION" "$VM"; fi
}
drain_jeton() { printf '%s-%s-%s' "$(hostname)" "$$" "$RANDOM"; }
drain_motif() {  # $1 jeton → raison exacte de la pause (identité du drain)
  printf 'drain de déploiement #2152 (vm.sh %s) [%s]' "$(drain_lieu)" "$1"
}
drain_reprise() {  # raison journalisée par la levée
  printf 'reprise après drain de déploiement #2152 (vm.sh %s) : redémarrage hors tour effectué' \
    "$(drain_lieu)"
}
# #2184/N6 : l'humain qui lance vm.sh sur le poste. Même règle que
# `ameesh serve` (serve.owner) : AMEESH_OPERATEUR explicite, puis le défaut
# configuré / l'humain déclaré unique, sinon l'utilisateur Unix du poste. Le
# CLI distant valide le format ; on refuse un acteur illisible plutôt que de
# consigner un acteur faux.
# #5967 (#5495, phase 2) : l'exécuteur élu du staging n'est pas un humain. Son
# unité pose AMEESH_OPERATEUR=ameesh:staging ; vm.sh ne l'admet que prouvé sur
# l'hôte (preuve_unite_staging) et le CLI de la cible ne l'admet que pour ce
# drain, avec l'owner de sa configuration pour principal (agent_pause.py).
ACTEUR_STAGING=ameesh:staging
UNITE_STAGING=ameesh-staging.service
# Preuve : ce processus est dans le cgroup de l'unité du contrôleur élu
# (cgroup v2, « 0::/…/ameesh-staging.service »), hors de tout tour d'agent.
# Là où le fragment de l'unité est installé, systemd refuse une unité
# transitoire du même nom. Ce n'est pas une frontière contre l'appelant de
# vm.sh (il tient déjà la clé de déploiement) : la preuve empêche seulement
# d'attribuer au service un drain lancé d'ailleurs.
preuve_unite_staging() {  # $1 : fichier cgroup du processus
  local ligne
  [ -z "${AGENT_MAIL_NAME:-}${AMEESH_TURN_ID:-}" ] || return 1
  [ -r "$1" ] || return 1
  while IFS= read -r ligne; do
    [[ $ligne == 0::*/"$UNITE_STAGING" ]] && return 0
  done <"$1"
  return 1
}
operateur_drain() {
  local h=
  if [ "${AMEESH_OPERATEUR:-}" = "$ACTEUR_STAGING" ]; then
    preuve_unite_staging /proc/self/cgroup || return 1
    printf '%s' "$ACTEUR_STAGING"
    return 0
  elif [ -n "${AMEESH_OPERATEUR:-}" ]; then
    h=$AMEESH_OPERATEUR
  elif [ -x "${AMEESH%/*}/python" ]; then
    h=$("${AMEESH%/*}/python" -c 'from ameesh import config, serve
print(serve.owner(config.load()))' 2>/dev/null) || h=
  fi
  [ -n "$h" ] || h="human:${USER:-$(id -un)}"
  [[ $h =~ ^human:[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}$ ]] || return 1
  printf '%s' "$h"
}
# #5967 : le CLI de la cible doit connaître l'acteur machine pour la pose ET
# pour la levée ; sinon arrêt prouvé sans drain, comme un CLI sans #2152.
drain_acteur_supporte() {
  local action aide
  for action in pause resume; do
    if [ "$MODE" = agents ]; then aide=$(ameesh_agents_lecture "$action" --help 2>&1) || return 1
    else aide=$(ameesh_local_drain "$action" --help 2>&1) || return 1; fi
    grep -q -- '--actor' <<<"$aide" && grep -qF -- "$ACTEUR_STAGING" <<<"$aide" || return 1
  done
}
choisir_operateur_drain() {  # pose OPERATEUR_DRAIN, sinon DRAIN_ATTENTE=0
  local operateur
  if ! operateur=$(operateur_drain); then
    if [ "${AMEESH_OPERATEUR:-}" = "$ACTEUR_STAGING" ]; then
      echo "acteur $ACTEUR_STAGING non prouvé (hors de l'unité $UNITE_STAGING, ou dans un tour d'agent) — arrêt sans drain" >&2
    else
      echo "opérateur illisible (human:<id> attendu, ou AMEESH_OPERATEUR) — arrêt sans drain" >&2
    fi
    DRAIN_ATTENTE=0
  elif [ "$operateur" = "$ACTEUR_STAGING" ] && ! drain_acteur_supporte; then
    echo "drain #2152 indisponible : le CLI de la cible ne connaît pas --actor $ACTEUR_STAGING (installer #5967 avant la phase 2 de #5495) — arrêt prouvé sans drain" >&2
    DRAIN_ATTENTE=0
  else
    OPERATEUR_DRAIN=$operateur
  fi
}
drain_supporte() {  # le CLI de la cible connaît la reprise conditionnelle ET l'échéance
  local aide
  if [ "$MODE" = agents ]; then aide=$(ameesh_agents_lecture resume --help 2>&1) || return 1
  else aide=$(ameesh_local_drain resume --help 2>&1) || return 1; fi
  grep -q -- '--expect-reason' <<<"$aide" || return 1
  # #2184/R3 : sans --not-after côté cible, la pose n'a pas de barrière ; on
  # désactive le drain plutôt que de poser une pause sans échéance.
  if [ "$MODE" = agents ]; then aide=$(ameesh_agents_lecture pause --help 2>&1) || return 1
  else aide=$(ameesh_local_drain pause --help 2>&1) || return 1; fi
  grep -q -- '--not-after' <<<"$aide"
}
# #5967 : l'acteur machine n'envoie pas --human : le principal est l'owner
# de la configuration de la cible, pas une valeur du client.
drain_acteur() {
  if [ "$OPERATEUR_DRAIN" = "$ACTEUR_STAGING" ]; then
    DRAIN_ACTEUR=(--actor "$ACTEUR_STAGING")
  else
    DRAIN_ACTEUR=(--human "$OPERATEUR_DRAIN")
  fi
}
pause_operateur() {  # $1 persona, $2 motif, $3 échéance epoch ; --json : « changed »
  local echeance=${3:-}
  local -a DRAIN_ACTEUR
  drain_acteur
  if [ "$MODE" = agents ]; then
    if [ -n "$echeance" ]; then
      ameesh_agents_drain pause "$1" --reason "$2" "${DRAIN_ACTEUR[@]}" \
        --not-after "$echeance" --json
    else
      ameesh_agents_drain pause "$1" --reason "$2" "${DRAIN_ACTEUR[@]}" --json
    fi
  else
    if [ -n "$echeance" ]; then
      ameesh_local_drain pause "$1" --reason "$2" "${DRAIN_ACTEUR[@]}" \
        --not-after "$echeance" --json
    else
      ameesh_local_drain pause "$1" --reason "$2" "${DRAIN_ACTEUR[@]}" --json
    fi
  fi
}
reprise_operateur() {  # $1 persona, $2 motif attendu ; lève cette pause-là, ou rien
  local -a DRAIN_ACTEUR
  drain_acteur
  if [ "$MODE" = agents ]; then
    ameesh_agents_drain resume "$1" --operator --reason "$(drain_reprise)" \
      --expect-reason "$2" "${DRAIN_ACTEUR[@]}" --json
  else
    ameesh_local_drain resume "$1" --operator --reason "$(drain_reprise)" \
      --expect-reason "$2" "${DRAIN_ACTEUR[@]}" --json
  fi
}
json_champ() {  # $1 champ ; stdin : objet JSON → « 1 »/« 0 » pour un booléen, sinon la valeur
  python3 -c 'import json,sys
v = json.load(sys.stdin).get(sys.argv[1])
print("" if v is None else (1 if v is True else (0 if v is False else v)))' "$1"
}
pause_etat() {  # stdin : `show --json` → « <operator_paused>|<raison> »
  python3 -c 'import json,sys
r = json.loads(sys.stdin.read() or "{}")
print("%d|%s" % (1 if r.get("operator_paused") else 0, r.get("operator_pause_reason") or ""))'
}
# #4358 : un registre illisible après LECTURE_ESSAIS lectures rend
# « illisible|0|… » (rc 0) : l'appelant reporte la persona (reporter_illisible).
# #7717 : le 4e champ dit la pause budget (`paused_on_budget`, la même lecture
# que `handoff.paused`) — un agent sans tour ne peut reprendre aucun bail.
# #9573 : le 5e champ distingue le sommeil automatique (`sommeil`) d'une vraie
# pause opérateur (`opérateur`), pour ne pas déclarer l'hôte non vérifié dans
# le premier cas.
etat_agent() {  # $1 persona → « statut|pause|raison du skip|pause budget|pause auto »
  local ligne rc=0 pause
  if [ "$MODE" = agents ]; then
    ligne=$(lire_show "$1" ameesh_agents_lecture) || rc=$?
  else
    ligne=$(lire_show "$1" ameesh_local_drain) || rc=$?
  fi
  if [ "$rc" = 3 ]; then echo "illisible|0|lecture vide ou illisible|0|"; return 0; fi
  [ "$rc" = 0 ] || return "$rc"
  pause=$(pause_de_json <<<"$ligne") || pause=
  case "$pause" in
    sommeil|opérateur) ;;
    *) pause= ;;
  esac
  if [ "$MODE" = agents ]; then
    python3 -c 'import json,sys
r = json.loads(sys.stdin.read())
# Même lecture que `handoff.paused` ; le préfixe couvre un CLI antérieur au
# champ `paused_on_budget` (retour arrière).
budget = (r.get("paused_on_budget")
          or (r.get("status") == "blocked"
              and (r.get("status_text") or "").startswith("budget : ")))
if r.get("host") != sys.argv[1]:
    print("skip|0|hôte=%s|0|" % (r.get("host") or "absent"))
elif (r.get("mode") or "execute") != "execute":
    print("skip|0|mode=%s|0|" % (r.get("mode") or "execute"))
else:
    print("%s|%d||%d|%s" % (r.get("status") or "",
                            1 if r.get("operator_paused") else 0,
                            1 if budget else 0,
                            sys.argv[2]))' "$HOTE_AGENTS" "$pause" <<<"$ligne"
  else
    # #2198/N5 : le mode compte aussi en mode serveur ; sans cette garde,
    # une persona passée `externe`/`observe` était redémarrée avec les autres.
    python3 -c 'import json,sys
r = json.loads(sys.stdin.read())
budget = (r.get("paused_on_budget")
          or (r.get("status") == "blocked"
              and (r.get("status_text") or "").startswith("budget : ")))
if (r.get("mode") or "execute") != "execute":
    print("skip|0|mode=%s|0|" % (r.get("mode") or "execute"))
else:
    print("%s|%d||%d|%s" % (r.get("status") or "",
                            1 if r.get("operator_paused") else 0,
                            1 if budget else 0,
                            sys.argv[1]))' "$pause" <<<"$ligne"
  fi
}
# #4358 : persona au registre illisible pendant le balayage (relève d'un rôle
# élu, timeout de lecture). Non concluant : notre drain est levé, la persona
# est relue une fois en fin de balayage (la relève a eu le temps d'aboutir,
# §11 : moins de 5 min) ; encore illisible, elle est laissée en l'état avec un
# avertissement. Jamais un échec de l'étape, jamais un retour arrière. Agit
# sur `restantes` de l'appelant (redemarrer, redemarrer_agents).
reporter_illisible() {  # persona
  local e
  lever_drain_sans_arreter "$1" "registre illisible" || true
  for e in ${ILLISIBLES_REPORTEES[@]+"${ILLISIBLES_REPORTEES[@]}"}; do
    if [ "$e" = "$1" ]; then
      echo "WARNING $1: registre toujours illisible en fin de balayage — exécuteur laissé en l'état (non concluant, sans retour)"
      ILLISIBLES+=("$1")
      return 0
    fi
  done
  echo "WARNING $1: registre illisible (lecture vide) — relu en fin de balayage"
  ILLISIBLES_REPORTEES+=("$1")
  restantes+=("$1")
}
# Une entrée de DRAINS : persona<TAB>motif<TAB>échéance locale<TAB>incertain.
# L'échéance n'est attendue que si la pose est incertaine (timeout, réponse
# illisible, lien coupé) ; une pose confirmée n'a pas de second écrivain.
drain_motif_de() {  # $1 persona → motif exact si ce drain est le nôtre (rc 1 sinon)
  local e p m ech inc
  for e in ${DRAINS[@]+"${DRAINS[@]}"}; do
    IFS=$'\t' read -r p m ech inc <<<"$e"
    if [ "$p" = "$1" ]; then printf '%s' "$m"; return 0; fi
  done
  return 1
}
drain_motif_incertain_de() {  # $1 persona → motif de l'intention encore incertaine (rc 1 sinon)
  local e p m ech inc
  for e in ${DRAINS[@]+"${DRAINS[@]}"}; do
    IFS=$'\t' read -r p m ech inc <<<"$e"
    if [ "$p" = "$1" ] && [ "$inc" = 1 ]; then printf '%s' "$m"; return 0; fi
  done
  return 1
}
drain_echeance_incertaine_de() {  # $1 persona → échéance locale si la pose est incertaine
  local e p m ech inc
  for e in ${DRAINS[@]+"${DRAINS[@]}"}; do
    IFS=$'\t' read -r p m ech inc <<<"$e"
    if [ "$p" = "$1" ] && [ "$inc" = 1 ]; then printf '%s' "$ech"; return 0; fi
  done
  return 1
}
drain_marque_certaine() {  # $1 persona : la pose a été confirmée
  local e p m ech inc reste=()
  for e in ${DRAINS[@]+"${DRAINS[@]}"}; do
    IFS=$'\t' read -r p m ech inc <<<"$e"
    if [ "$p" = "$1" ]; then reste+=("$p"$'\t'"$m"$'\t'"$ech"$'\t'0)
    else reste+=("$e"); fi
  done
  DRAINS=(${reste[@]+"${reste[@]}"})
}
attendre_echeance() {  # $1 échéance sur l'horloge du drain
  while [ "$(horloge)" -lt "$1" ]; do sleep 15; done
}
drain_retire() {  # $1 persona : notre drain n'est plus en place
  local e reste=()
  for e in ${DRAINS[@]+"${DRAINS[@]}"}; do
    [ "${e%%$'\t'*}" = "$1" ] || reste+=("$e")
  done
  DRAINS=(${reste[@]+"${reste[@]}"})
}
# #11285 : un vm.sh tue entre la pose du drain #2152 et sa levee (TERM du bail,
# arret de service) laisse sa pause orpheline. Le motif exact est l'identite du
# drain (comme cote CLI, agent_pause.DRAIN_REASON_RE) et son jeton encode
# hostname-PID-RANDOM : seul un drain pose par un vm.sh de cet hote dont le PID
# n'existe plus est orphelin. Un vm.sh vivant sur le meme hote, ou un jeton
# d'un autre hote, reste une pause etrangere : le lever en pleine reprise
# laisserait repartir un tour avant son arret.
DRAIN_MOTIF_RE='^drain de déploiement #2152 \(vm\.sh [^()[:cntrl:]]{1,200}\) \[([A-Za-z0-9._-]{1,200})\]$'
est_vivant_pid() {  # $1 pid : vivant, zombie exclu ; doute = vivant
  local pid=$1 etat
  if [ -e "/proc/$pid" ]; then
    if [ -r "/proc/$pid/stat" ]; then
      etat=$(sed -n 's/^.*) \([A-Za-z]\).*$/\1/p' "/proc/$pid/stat" 2>/dev/null) || etat=""
      case "$etat" in Z|X|x) return 1 ;; esac
    fi
    return 0
  fi
  kill -0 "$pid" 2>/dev/null
}
drain_orphelin_2152() {  # $1 persona : adopte une pause #2152 orpheline dans DRAINS
  local etat pose raison jeton hote_local hote_jeton pid_jeton
  etat=$(pause_reelle "$1") || return 1
  IFS='|' read -r pose raison <<<"$etat"
  [ "$pose" = 1 ] || return 1
  [[ $raison =~ $DRAIN_MOTIF_RE ]] || return 1
  jeton=${BASH_REMATCH[1]}
  if [[ ! $jeton =~ ^(.+)-([0-9]+)-([0-9]+)$ ]]; then
    echo "$1 : drain de déploiement #2152 laissé étranger (jeton illisible : $jeton)" >&2
    return 1
  fi
  hote_jeton=${BASH_REMATCH[1]}
  pid_jeton=${BASH_REMATCH[2]}
  hote_local=$(hostname 2>/dev/null) || hote_local=""
  if [ -z "$hote_local" ] || [ "$hote_jeton" != "$hote_local" ]; then
    echo "$1 : drain de déploiement #2152 laissé étranger (posé sur ${hote_jeton:-?}, pas ${hote_local:-?})" >&2
    return 1
  fi
  if est_vivant_pid "$pid_jeton"; then
    echo "$1 : drain de déploiement #2152 encore tenu par un vm.sh vivant (pid $pid_jeton) — laissé étranger" >&2
    return 1
  fi
  if [ -z "${OPERATEUR_DRAIN:-}" ]; then choisir_operateur_drain; fi
  if [ -z "${OPERATEUR_DRAIN:-}" ] || ! drain_supporte; then
    echo "$1 : drain de déploiement #2152 orphelin non levé (opérateur ou reprise conditionnelle indisponible) — pause laissée en place" >&2
    return 1
  fi
  drain_retire "$1"
  DRAINS+=("$1"$'\t'"$raison"$'\t\t'0)
  echo "$1 : drain de déploiement #2152 orphelin reconnu (vm.sh interrompu) — levée conditionnelle prévue" >&2
  return 0
}
drain_marque_indisponible() {  # $1 persona : ne pas reposer pendant ce balayage
  DRAINS_INDISPONIBLES+=("$1")
  echo "$1 : drain indisponible pour ce balayage — les autres agents continuent" >&2
}
drain_est_indisponible() {  # $1 persona
  local e
  for e in ${DRAINS_INDISPONIBLES[@]+"${DRAINS_INDISPONIBLES[@]}"}; do
    [ "$e" = "$1" ] && return 0
  done
  return 1
}
pause_reelle() {  # $1 persona → « <operator_paused>|<raison> » de l'état réel
  local ligne
  # #2184/N1 : lecture par nom, sans la garde de placement de lire_bail : un
  # agent déplacé pendant le drain doit encore pouvoir être constaté levé.
  # #4358 (dev3) : lecture par lire_show, relue si vide ou tronquée ;
  # illisible (rc 3) ou en erreur, l'état réel reste « illisible » (rc 1).
  if [ "$MODE" = agents ]; then
    ligne=$(lire_show "$1" ameesh_agents_lecture) || return 1
  else
    ligne=$(lire_show "$1" ameesh_local_drain) || return 1
  fi
  pause_etat <<<"$ligne"
}
drain_secours() {  # $1 persona, $2 motif : geste exact si la levée a échoué
  echo "  pause à lever à la main : ameesh resume $1 --operator --reason '$(drain_reprise)' --expect-reason '$2'" >&2
  [ "$MODE" = agents ] && echo "  (sur $HOTE_AGENTS, compte ameesh)" >&2
  return 0
}
poser_drain() {  # $1 persona : pause immédiate (en tour ou au repos)
  local motif sortie change etat pose raison rc=0 refusal reuse=0
  local echeance_abs echeance_locale
  # #3120/B2 : une intention incertaine antérieure peut encore aboutir. La
  # conserver (même motif) : une nouvelle pose avec ce motif rend un
  # changed=false reconnaissable comme le nôtre, et le trap pourra lever la
  # pause si elle commitait entre-temps.
  if motif=$(drain_motif_incertain_de "$1"); then
    reuse=1
    echo "$1 : intention de drain incertaine conservée (motif réutilisé)" >&2
  else
    motif=$(drain_motif "$(drain_jeton)")
  fi
  # #2184/R3 : la pose porte une échéance absolue, comparée par la base sous
  # le verrou. Le nettoyage attend l'échéance locale (fenêtre + borne
  # d'instruction + dérive) avant de lire et de lever.
  echeance_abs=$(( $(horloge_epoque) + DRAIN_ECHEANCE ))
  echeance_locale=$(( $(horloge) + DRAIN_ECHEANCE + DRAIN_BORNE_INSTRUCTION + DRAIN_DERIVE ))
  # R1 B2 : une intention certaine périmée est remplacée ; une intention
  # incertaine garde son motif (#3120/B2). L'entrée est réécrite avec la
  # nouvelle échéance dans les deux cas.
  drain_retire "$1"
  # Track the intent before the call: both its reply and the reconciliation
  # read can fail after commit. EXIT still attempts the conditional cleanup.
  DRAINS+=("$1"$'\t'"$motif"$'\t'"$echeance_locale"$'\t'1)
  echo "$1 : admission fermée — pose immédiate d'une pause opérateur (drain #2152)"
  sortie=$(pause_operateur "$1" "$motif" "$echeance_abs") || rc=$?
  if [ "$rc" = 0 ]; then
    if change=$(json_champ changed <<<"$sortie") && [ -n "$change" ]; then
      if [ "$change" = 1 ]; then
        if [ "$reuse" = 1 ]; then
          # #3120/B3 : une requête incertaine antérieure peut encore aboutir
          # après cette pose ; sa barrière reste suivie jusqu'à son échéance,
          # même si cette pose-ci est confirmée.
          echo "$1 : nouvelle pose confirmée — barrière de l'ancienne intention conservée jusqu'à son échéance" >&2
        else
          drain_marque_certaine "$1"
        fi
        echo "$1 : drain posé — le tour en cours se termine, aucun tour interrompu ; redémarrage dès qu'il est hors tour"
        return 0
      fi
      refusal=$(json_champ refusal <<<"$sortie")
      if [ "$refusal" = not_after ]; then
        if [ "$reuse" = 1 ]; then
          # #3120/B3 : ne pas retirer l'intention antérieure sur ce refus ;
          # le trap attend son échéance et tranche par l'état réel.
          echo "$1 : pose refusée par l'échéance — intention incertaine antérieure conservée" >&2
          return 1
        fi
        # #2184/R3 : la base a refusé la pose tardive ; aucune pause n'existe,
        # aucune attente n'est utile.
        drain_retire "$1"
        echo "$1 : pose de pause refusée par l'échéance (not_after) — aucun drain, aucune attente" >&2
        return 1
      fi
      # changed=false : la pause en place peut être la nôtre si une intention
      # incertaine antérieure a commité entre-temps (#3120/B2). L'état réel
      # tranche avant de retirer l'intention.
      if ! etat=$(pause_reelle "$1"); then
        echo "$1 : pause déjà présente mais état illisible — intention conservée" >&2
        return 1
      fi
      IFS='|' read -r pose raison <<<"$etat"
      if [ "$pose" = 1 ] && [ "$raison" = "$motif" ]; then
        drain_marque_certaine "$1"
        echo "$1 : drain posé (confirmé par l'état réel) — le tour en cours se termine, aucun tour interrompu"
        return 0
      fi
      if [ "$reuse" = 1 ]; then
        # La première pose peut encore aboutir : garder son intention suivie ;
        # le trap la lèvera ou constatera qu'elle a été refusée.
        echo "$1 : pause en place sans notre motif — intention incertaine conservée" >&2
        return 0
      fi
      # Posée entre notre lecture et la nôtre : elle n'est pas de ce script,
      # il ne la lèvera pas (on ne lève que la pause qu'on a posée).
      drain_retire "$1"
      echo "$1 : pause opérateur déjà posée par un autre acteur — laissée en place"
      return 0
    fi
    echo "$1 : réponse de pause illisible — réconciliation par l'état réel" >&2
  else
    echo "$1 : pose du drain refusée (voir ci-dessus) — réconciliation par l'état réel" >&2
  fi
  # R1 B2 : la pause a peut-être abouti sans réponse lisible (SSH coupé, JSON
  # tronqué). L'état réel tranche : motif identique = c'est notre drain.
  if ! etat=$(pause_reelle "$1"); then
    echo "$1 : état illisible — aucun redémarrage de cet agent" >&2
    drain_secours "$1" "$motif"
    return 1
  fi
  IFS='|' read -r pose raison <<<"$etat"
  if [ "$pose" = 1 ] && [ "$raison" = "$motif" ]; then
    # La pause est là. Si une intention antérieure est encore incertaine, sa
    # barrière doit survivre à cette confirmation (#3120/B3) : un écrivain
    # tardif pourrait reposer le motif après la levée.
    if [ "$reuse" = 1 ]; then
      echo "$1 : drain confirmé — barrière de l'ancienne intention conservée jusqu'à son échéance" >&2
    else
      drain_marque_certaine "$1"
    fi
    echo "$1 : drain posé (confirmé par l'état réel) — le tour en cours se termine, aucun tour interrompu"
    return 0
  fi
  # Timeout local ou transport SSH coupé : la pause distante peut encore
  # aboutir après cette relecture. L'intention reste suivie pour que EXIT
  # tente la levée conditionnelle (motif identique) au lieu de l'orpheliner.
  case $rc in
    124|137|255) ;;
    *)
      if [ "$reuse" = 1 ]; then
        # #3120/B3 : un refus de cette pose ne prouve pas que la requête
        # antérieure a échoué ; garder sa barrière suivie.
        echo "$1 : pose refusée — intention incertaine antérieure conservée" >&2
      else
        drain_retire "$1"
      fi ;;
  esac
  if [ "$pose" = 1 ]; then
    echo "$1 : la pause en place n'est pas celle de ce drain — aucun redémarrage, aucune levée" >&2
    echo "  pause étrangère laissée intacte (motif : $raison)" >&2
  else
    echo "$1 : la pause en place n'est pas celle de ce drain — aucun redémarrage, aucune levée (elle n'existe plus)" >&2
  fi
  return 1
}
lever_drain() {  # $1 persona, $2 cause, $3 = 1 : dernière tentative (message définitif)
  local motif sortie change etat pose raison echeance final=${3:-1}
  motif=$(drain_motif_de "$1") || return 0
  # #2184/R3 : une pose incertaine peut encore être en cours d'exécution
  # (unité créée en retard). On attend l'échéance + la borne d'instruction +
  # la dérive avant de lire : au-delà, la base refuse toute pose tardive, et
  # cette lecture devient probante.
  if echeance=$(drain_echeance_incertaine_de "$1"); then
    echo "$1 : pose incertaine — attente de l'échéance avant relecture (barrière base)" >&2
    attendre_echeance "$echeance"
  fi
  sortie=$(reprise_operateur "$1" "$motif") && change=$(json_champ changed <<<"$sortie") || change=
  if [ "$change" = 1 ]; then
    # Levée par nous ; l'état réel doit le confirmer.
    if ! etat=$(pause_reelle "$1"); then
      echo "$1 : drain levé, mais relecture de la pause impossible — vérifier « ameesh show $1 »" >&2
      drain_secours "$1" "$motif"
      return 1
    fi
    IFS='|' read -r pose raison <<<"$etat"
    [ "$pose" = 0 ] || {
      echo "$1 : pause toujours posée après reprise — l'agent reste en pause opérateur" >&2
      drain_secours "$1" "$motif"
      return 1; }
    drain_retire "$1"
    echo "$1 : drain levé ($2) — reprise prouvée (operator_paused=false)"
    return 0
  fi
  if [ "$change" = 0 ]; then
    # Rien levé : la pause en place n'est plus la nôtre (étrangère), ou elle
    # était déjà levée. Dans les deux cas notre drain n'est plus en place, et
    # aucune pause étrangère n'a été touchée (R1 B1).
    if ! etat=$(pause_reelle "$1"); then
      # #2498 : l'intention est retirée. La reprise conditionnelle (motif
      # identique, atomique) n'a rien levé : notre pause n'est plus en place,
      # et l'échéance attendue plus haut exclut une pose tardive. Une nouvelle
      # tentative du trap ne lèverait rien ; seul l'état reste à vérifier.
      echo "$1 : reprise conditionnelle sans effet et état illisible — vérifier « ameesh show $1 »" >&2
      drain_retire "$1"; return 1
    fi
    IFS='|' read -r pose raison <<<"$etat"
    drain_retire "$1"
    if [ "$pose" = 1 ]; then
      echo "$1 : pause étrangère laissée en place (elle n'est pas celle de ce drain, $2)" >&2
    else
      echo "$1 : drain déjà levé par un autre acteur ($2)"
    fi
    return 0
  fi
  # Réponse illisible ou reprise refusée : réconcilier par l'état réel avant
  # de conclure — ne jamais lever une pause qui n'est pas la nôtre.
  if ! etat=$(pause_reelle "$1"); then
    if [ "$final" = 1 ]; then
      echo "$1 : drain NON levé (reprise sans réponse lisible, état illisible) — l'agent peut rester en pause opérateur" >&2
      drain_secours "$1" "$motif"
    else
      echo "$1 : levée non confirmée (reprise sans réponse lisible) — nouvelle tentative à la sortie du script" >&2
    fi
    return 1
  fi
  IFS='|' read -r pose raison <<<"$etat"
  if [ "$pose" = 1 ] && [ "$raison" = "$motif" ]; then
    # #2198/N3 : ne pas annoncer « NON levé » avant la dernière tentative du
    # trap EXIT ; le message définitif n'apparaît qu'après la seconde passe.
    if [ "$final" = 1 ]; then
      echo "$1 : drain NON levé (reprise refusée ou sans réponse) — l'agent reste en pause opérateur" >&2
      drain_secours "$1" "$motif"
    else
      echo "$1 : levée non confirmée (reprise refusée ou sans réponse) — nouvelle tentative à la sortie du script" >&2
    fi
    return 1
  fi
  drain_retire "$1"
  if [ "$pose" = 1 ]; then
    echo "$1 : pause étrangère laissée en place (le drain n'était plus celui posé, $2)" >&2
  else
    echo "$1 : drain levé ($2) — état réel confirmé (operator_paused=false)"
  fi
  return 0
}
lever_drain_sans_arreter() {  # $1 persona, $2 cause ; consigne l'échec, ne stoppe pas
  # #2198/N3 : la sortie du script retente ; le message définitif est donc
  # réservé au trap EXIT (final=1), pas à cette tentative intermédiaire.
  lever_drain "$1" "$2" 0 && return 0
  local e
  for e in ${DRAINS_NON_LEVES[@]+"${DRAINS_NON_LEVES[@]}"}; do
    [ "$e" = "$1" ] && return 1
  done
  DRAINS_NON_LEVES+=("$1")
  return 1
}
lever_drains() {  # sortie du script : aucun drain ne survit à la commande
  local e code tentative final
  # #2184/N3 : une coupure SSH passagère ne doit pas laisser la pause au
  # premier échec ; une seconde passe, bornée par les timeouts, la retire.
  for tentative in 1 2; do
    code=0
    for e in ${DRAINS[@]+"${DRAINS[@]}"}; do
      final=0
      [ "$tentative" = 2 ] && final=1
      lever_drain "${e%%$'\t'*}" "sortie du script" "$final" || code=1
    done
    [ "$code" = 0 ] && return 0
    [ "$tentative" = 1 ] && sleep 2
  done
  return "$code"
}
signaler_drains_non_leves() {
  local e
  DRAINS_NON_LEVES=()
  for e in ${DRAINS[@]+"${DRAINS[@]}"}; do
    DRAINS_NON_LEVES+=("${e%%$'\t'*}")
  done
  etape "ERREUR: drain(s) NON levé(s) : ${DRAINS_NON_LEVES[*]} — reprise conditionnelle requise"
}
sortie_drains() {
  local code=$?
  # Un arrêt/démarrage ou un lien SSH peut échouer avant le bilan normal.
  if ! lever_drains; then
    signaler_drains_non_leves
    code=1
  fi
  exit "$code"
}
trap 'sortie_drains' EXIT
exiger_drain_precedent_leve() {
  [ "${#DRAINS[@]}" -gt 0 ] || return 0
  # Réconcilier les échecs passagers avant de toucher l'agent suivant.
  # Deux passes, comme à la sortie ; après leur verdict, aucune quatrième
  # tentative ne peut rendre le bilan « NON levé » périmé (#2498).
  if ! lever_drains; then
    trap - EXIT
    echo "drain précédent non réconcilié — balayage arrêté avant $1" >&2
    signaler_drains_non_leves
    return 1
  fi
  DRAINS_NON_LEVES=()
}
drains_non_leves_relus() {  # #2498 : passe du trap avant le verdict
  # Le message « NON levé(s) » précédait la seconde passe du trap et pouvait
  # être périmé. La passe est faite ici ; ne restent signalés que les drains
  # encore suivis (notre pause toujours en place ou état illisible).
  [ "${#DRAINS_NON_LEVES[@]}" -gt 0 ] || return 0
  lever_drains || true
  # Cette passe remplace le nettoyage de sortie : aucune nouvelle tentative
  # ne doit lever un drain après le verdict « NON levé(s) ».
  trap - EXIT
  local p e reste=()
  for p in "${DRAINS_NON_LEVES[@]}"; do
    for e in ${DRAINS[@]+"${DRAINS[@]}"}; do
      [ "${e%%$'\t'*}" = "$p" ] && { reste+=("$p"); break; }
    done
  done
  if [ "${#reste[@]}" -gt 1 ]; then
    mapfile -t reste < <(printf '%s\n' "${reste[@]}" | sort)
  fi
  DRAINS_NON_LEVES=(${reste[@]+"${reste[@]}"})
}

# #4000 : K = 0. Cette préparation ne vise que la persona courante, jamais
# les suivantes. Les intentions de pause restent dans le shell du trap EXIT.
preparer_drain() {  # une seule persona, juste avant son arrêt
  [ "$DRAIN_ATTENTE" -gt 0 ] || return 0
  local p=$1 etat st deja_pause detail pause_budget pause_auto
  etat=$(etat_agent "$p") \
    || { echo "$p : registre illisible avant le drain — aucun arrêt" >&2; return 1; }
  IFS='|' read -r st deja_pause detail pause_budget pause_auto <<<"$etat"
  case "$st" in
    running|idle|queued)
      if [ "$deja_pause" != 1 ]; then
        # --not-after borne la POSE, pas la durée de la pause. Son échéance
        # est recalculée dans poser_drain pour chaque appel, même en fin de
        # passe. Une pause étrangère n'est ni doublée ni levée.
        if ! poser_drain "$p"; then
          # Une persona au repos n'a pas besoin du drain : un échec ne la
          # condamne pas (#2184/N2, #3120/B1). La boucle d'arrêt pose le
          # drain de rattrapage si elle est entrée en tour depuis.
          if [ "$st" = running ]; then
            drain_marque_indisponible "$p"
          else
            echo "$p : au repos, drain non posé — arrêt prouvé sans drain s'il le reste" >&2
          fi
        fi
      fi ;;
  esac
}

recharger_unite_arretee() {  # persona arrêtée au registre : recharge son unité active, sinon rien
  local p=$1 u
  u=$(unite_agents "$p")
  if utilisateur_agents systemctl --user is-active --quiet "$u"; then
    if utilisateur_agents systemctl --user restart "$u" \
        && utilisateur_agents systemctl --user is-active --quiet "$u"; then
      echo "$p : arrêté dans le registre — unité redémarrée pour charger le nouveau code, aucun tour"
      return 0
    fi
    return 1
  fi
  echo "$p : arrêté dans le registre — unité déjà arrêtée, rien à recharger"
  return 0
}

# #11716 : une séquence interrompue entre l'arrêt prouvé et le démarrage
# laisse une unité runner ACTIVÉE mais inactive ; le registre peut encore
# dire idle (aucun exécuteur). Après un redémarrage et à chaque contrôle,
# cette unité est démarrée, sauf arrêt exprès : persona `stopped` au registre
# (#1131), agent retiré, mode non execute, ou unité disabled/masked. Les
# unités d'un agent sont cherchées sous son nom ET ses alias (identité
# systemd d'avant renommage). Échec : l'agent est nommé et rendu dans
# UNITES_NON_DEMARREES.
UNITES_NON_DEMARREES=()
reconcilier_unites_runner() {
  local liste candidates nom_agent s u etat active rc=0
  UNITES_NON_DEMARREES=()
  liste=$(lire_liste) || return $?
  candidates=$(python3 -c 'import json,re,sys
rows = json.loads(sys.stdin.read())
host = sys.argv[1]
seen = set()
out = []
for r in rows:
    if r.get("host") != host or (r.get("mode") or "execute") != "execute":
        continue
    if r.get("retired_ts"):
        continue
    if (r.get("status") or "") == "stopped":
        continue
    name = r.get("name")
    spellings = [name] + [str(a) for a in (r.get("aliases") or ()) if isinstance(a, str)]
    for s in spellings:
        if not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", s):
            continue
        if s in seen:
            continue
        seen.add(s)
        out.append("%s\t%s" % (name, s))
print("\n".join(out))' "$HOTE_AGENTS" <<<"$liste") || return 1
  while IFS=$'\t' read -r nom_agent s; do
    [ -n "$s" ] || continue
    u=$(unite_agents "$s")
    etat=$(etat_unite_agents "$s") || etat=
    case "$etat" in
      enabled|enabled-runtime) ;;
      *) continue ;;
    esac
    # Lecture de périmètre, écrite `--property=` pour la distinguer des
    # lectures d'arrêt prouvé (`show -p ActiveState`) dans les journaux.
    active=$(unite_systemctl "$u" show --property=ActiveState --value) || continue
    [ "$active" = inactive ] || continue
    if utilisateur_agents systemctl --user start "$u" \
        && utilisateur_agents systemctl --user is-active --quiet "$u"; then
      if [ "$nom_agent" != "$s" ]; then
        echo "$nom_agent : unité $u activée mais inactive (ancien nom) — démarrée"
      else
        echo "$nom_agent : unité activée mais inactive — démarrée"
      fi
    else
      echec_agent "$nom_agent" "unité $u activée mais inactive : le démarrage échoue"
      UNITES_NON_DEMARREES+=("$nom_agent")
      rc=1
    fi
  done <<<"$candidates"
  return "$rc"
}

redemarrer_agents() {
  local noms p st avant ligne heure attendu tenu restantes i rc total
  local etat deja_pause detail pause_budget pause_auto pause_etrangere hors etat_unite
  local non_verifiees=() echecs=() echecs_hors=() echecs_arret=()
  # #7717 : personas dont une pause lisible au registre interdit tout tour —
  # le bail n'est pas à reprendre, la preuve porte sur le venv (controler).
  local pauses_budget=() pauses_operateur=()
  local -a taches_p=() taches_u=() taches_type=() taches_st=()
  local -a taches_budget=() taches_auto=() taches_etrangere=()
  local -a taches_tenu=() taches_avant=() taches_heure=()
  local -A pid_vers_tache=()
  local dossier idx fini u genre rc_arret demarrage_ok restants_taches
  DRAINS_INDISPONIBLES=()
  DRAINS_NON_LEVES=()
  ILLISIBLES_REPORTEES=()
  ILLISIBLES=()
  # #1633 : inclure les personas arrêtées pour recharger leur unité active.
  noms=$(agents_du_registre avec-arretes) || return 1
  mapfile -t restantes <<<"$noms"
  total=${#restantes[@]}
  # R1 B2 : ne jamais poser une pause qu'on ne saurait pas lever. Un CLI de
  # cible antérieur à #2152 ne connaît pas --expect-reason : on ne draine pas.
  if [ "$DRAIN_ATTENTE" -gt 0 ] && ! drain_supporte; then
    echo "drain #2152 indisponible : le CLI de la cible ne connaît pas --expect-reason et --not-after (installer le code #2184/R3 avant de redémarrer) — arrêt prouvé sans drain" >&2
    DRAIN_ATTENTE=0
  fi
  # #2184/N6 : l'acteur d'audit est l'opérateur du poste, pas le compte de la
  # VM. Sans acteur lisible, mieux vaut arrêter sans drain que consigner faux.
  if [ "$DRAIN_ATTENTE" -gt 0 ]; then choisir_operateur_drain; fi
  etape "exécuteurs de $HOTE_AGENTS (${#restantes[@]}), arrêt prouvé avant chaque démarrage"
  # #11716 : le drain est posé à TOUS les runners de l'hôte d'abord, puis les
  # arrêts partent en parallèle et chacun est attendu avec sa borne : l'étape
  # dure le plus long tour, et non plus la somme. Les unités spéciales (masquée
  # active, désactivée active) suivent le même chemin d'arrêt prouvé.
  # #4358 : boucle indexée, `reporter_illisible` ajoute en fin de liste.
  for ((i = 0; i < ${#restantes[@]}; i++)); do
      p=${restantes[i]}
      signaler_progres "${#restantes[@]}"
      # #4437 : une seule classification pour redemarrer et controler.
      # Le statut et l'état de l'unité sont relus avant toute pause.
      if ! etat=$(etat_agent "$p"); then
        echo "$p : registre en erreur — aucun restart" >&2
        echecs_arret+=("$p")
        continue
      fi
      IFS='|' read -r st deja_pause detail pause_budget pause_auto <<<"$etat"
      if [ "$st" = illisible ]; then reporter_illisible "$p"; continue; fi
      if [ "$st" = skip ]; then
        echo "$p : déplacé ou mode non execute ($detail), ignoré"; continue
      fi
      if [ "$deja_pause" = 1 ] && ! drain_motif_de "$p" >/dev/null; then
        drain_orphelin_2152 "$p" || true
      fi
      etat_unite=$(etat_unite_agents "$p") || etat_unite=
      # Une unité masquée ne peut pas être démarrée : si elle tourne encore,
      # le seul geste sûr est de l'arrêter (aucun exécuteur actif attendu).
      if [ "$etat_unite" = masked ]; then
        if utilisateur_agents systemctl --user is-active --quiet "$(unite_agents "$p")"; then
          taches_p+=("$p"); taches_u+=("$(unite_agents "$p")")
          taches_type+=(masked); taches_st+=("$st")
          taches_budget+=("$pause_budget"); taches_auto+=("$pause_auto")
          taches_etrangere+=(0); taches_tenu+=(0)
          taches_avant+=(""); taches_heure+=("")
        else
          echo "$p : unité masquée, aucun exécuteur actif exigé — hors périmètre"
        fi
        continue
      fi
      # #1131 : persona arrêtée par le propriétaire — un déploiement ne la
      # réactive pas. #1633 : son unité encore active est seulement rechargée
      # sur le nouveau code, sans bail ni tour ; une unité déjà arrêtée n'est
      # pas relancée. #4437 : le statut arrêté prime sur l'unité désactivée,
      # sinon l'unité resterait sur l'ancien code et le contrôle la rejetterait.
      if [ "$st" = stopped ]; then
        if ! recharger_unite_arretee "$p"; then
          echec_agent "$p" "unité d'une persona arrêtée : ne redémarre pas"
          echecs_arret+=("$p")
        fi
        continue
      fi
      # #4239/#4437 : une unité désactivée n'exige ni activité ni bail ; si
      # elle tourne encore, elle est rechargée sur le nouveau code (arrêt
      # prouvé), sinon elle resterait sur l'ancien et le contrôle la rejetterait.
      if [ "$etat_unite" = disabled ]; then
        if utilisateur_agents systemctl --user is-active --quiet "$(unite_agents "$p")"; then
          taches_p+=("$p"); taches_u+=("$(unite_agents "$p")")
          taches_type+=(disabled); taches_st+=("$st")
          taches_budget+=("$pause_budget"); taches_auto+=("$pause_auto")
          taches_etrangere+=(0); taches_tenu+=(0)
          taches_avant+=(""); taches_heure+=("")
        else
          echo "$p : unité désactivée, aucun exécuteur actif exigé — hors périmètre"
        fi
        continue
      fi
      if ! preparer_drain "$p"; then
        lever_drain_sans_arreter "$p" "registre illisible avant le drain" || true
        echec_agent "$p" "registre illisible avant le drain : aucun arrêt"
        echecs_arret+=("$p")
        continue
      fi
      drain_est_indisponible "$p" && continue
      # Le placement peut changer : relire avant de toucher une unité que cet
      # hôte ne doit plus mener.
      if ! etat=$(etat_agent "$p"); then
        lever_drain_sans_arreter "$p" "registre en erreur après le drain" || true
        echo "$p : registre en erreur après le drain — aucun restart" >&2
        echecs_arret+=("$p")
        continue
      fi
      IFS='|' read -r st deja_pause detail pause_budget pause_auto <<<"$etat"
      if [ "$st" = illisible ]; then reporter_illisible "$p"; continue; fi
      if [ "$st" = skip ]; then
        lever_drain_sans_arreter "$p" "placement modifié" || true
        echo "$p : déplacé ou mode non execute ($detail), ignoré"; continue
      fi
      # #7717 : une pause opérateur qui n'est PAS le drain de ce script
      # survivra au redémarrage — aucun tour, donc aucun bail à reprendre.
      # Le drain, lui, est levé avant la preuve : le bail reste exigé.
      pause_etrangere=0
      if [ "$deja_pause" = 1 ] && ! drain_motif_de "$p" >/dev/null; then
        if ! drain_orphelin_2152 "$p"; then
          pause_etrangere=1
        fi
      fi
      # #1131 : persona arrêtée par le propriétaire — un déploiement ne la
      # réactive pas. #1633 : son unité encore active est seulement rechargée
      # sur le nouveau code, sans bail ni tour ; une unité déjà arrêtée n'est
      # pas relancée. #2152 : un drain posé par ce script est levé.
      if [ "$st" = stopped ]; then
        lever_drain_sans_arreter "$p" "persona arrêtée" || true
        if ! recharger_unite_arretee "$p"; then
          echec_agent "$p" "unité d'une persona arrêtée : ne redémarre pas"
          echecs_arret+=("$p")
        fi
        continue
      fi
      # Une pause peut avoir été levée pendant la relecture : rattraper le
      # tour courant sans toucher aux autres agents.
      if [ "$st" = running ] && [ "$deja_pause" != 1 ] && [ "$DRAIN_ATTENTE" -gt 0 ]; then
        # #2184/N2 : un refus de pose ne stoppe que cet agent ; les autres
        # agents du balayage continuent, et la sortie du script le signale.
        if ! poser_drain "$p"; then
          drain_marque_indisponible "$p"
          continue
        fi
        # La pause prend effet en fin de tour ; relire l'état pour le journal
        # et tenir compte d'un déplacement ou d'un arrêt survenu entre-temps,
        # mais ne pas attendre : l'arrêt prouvé prend la suite.
        if ! etat=$(etat_agent "$p"); then
          lever_drain_sans_arreter "$p" "registre en erreur après le drain" || true
          echo "$p : registre en erreur après le drain — aucun restart" >&2
          echecs_arret+=("$p")
          continue
        fi
        IFS='|' read -r st deja_pause detail pause_budget pause_auto <<<"$etat"
        if [ "$st" = illisible ]; then reporter_illisible "$p"; continue; fi
        if [ "$st" = skip ]; then
          lever_drain_sans_arreter "$p" "placement modifié" || true
          echo "$p : déplacé ou mode non execute ($detail), ignoré"; continue
        fi
        if [ "$st" = stopped ]; then
          lever_drain_sans_arreter "$p" "persona arrêtée" || true
          if ! recharger_unite_arretee "$p"; then
            echec_agent "$p" "unité d'une persona arrêtée : ne redémarre pas"
            echecs_arret+=("$p")
          fi
          continue
        fi
      fi
      # #502: only a runner that held its lease must take it again (bail.sh)
      rc=0; ligne=$(lire_bail "$p") || rc=$?
      if [ "$rc" = 3 ]; then reporter_illisible "$p"; continue; fi
      if [ "$rc" != 0 ] || ! heure=$(heure_base) \
          || ! attendu=$(proprietaire_de "$p"); then
        echec_agent "$p" "registre, heure de base ou ExecStart illisible, aucun restart"
        lever_drain_sans_arreter "$p" "métadonnées illisibles" || true
        echecs_arret+=("$p")
        continue
      fi
      avant=$(bail_epoque <<<"$ligne")
      tenu=0
      bail_valide -1 "$attendu" "$heure" <<<"$ligne" && tenu=1
      taches_p+=("$p"); taches_u+=("$(unite_agents "$p")")
      taches_type+=(actif); taches_st+=("$st")
      taches_budget+=("$pause_budget"); taches_auto+=("$pause_auto")
      taches_etrangere+=("$pause_etrangere"); taches_tenu+=("$tenu")
      taches_avant+=("$avant"); taches_heure+=("$heure")
  done
  # #11716 : tous les drains sont posés ; chaque arrêt part en parallèle et
  # chacun est attendu avec SA borne (ARRET_BORNE, 1800 s par défaut, #8513).
  # Un arrêt prouvé rend immédiatement la main pour démarrer l'unité et lever
  # le drain de ce runner, sans attendre les tours des autres.
  if [ "${#taches_p[@]}" -gt 0 ]; then
    dossier="$TRAVAIL/redemarrer-$$"
    mkdir -p "$dossier" || { echo "dossier de travail d'arrêt impossible : $dossier" >&2; return 1; }
    for ((idx = 0; idx < ${#taches_p[@]}; idx++)); do
      u=${taches_u[idx]}
      (
        trap - EXIT
        rc=0
        arreter_hors_tour "$u" || rc=$?
        printf '%s\n' "$rc" > "$dossier/$idx.rc"
        exit 0
      ) >"$dossier/$idx.out" 2>"$dossier/$idx.err" &
      pid_vers_tache[$!]=$idx
    done
    restants_taches=${#taches_p[@]}
    while [ "$restants_taches" -gt 0 ]; do
      fini=
      wait -n -p fini || true
      idx=${pid_vers_tache[$fini]:-}
      if [ -z "$idx" ]; then
        restants_taches=$((restants_taches - 1))
        continue
      fi
      unset 'pid_vers_tache[$fini]'
      restants_taches=$((restants_taches - 1))
      if [ -f "$dossier/$idx.out" ]; then cat "$dossier/$idx.out"; fi
      if [ -f "$dossier/$idx.err" ]; then cat "$dossier/$idx.err" >&2; fi
      if [ -r "$dossier/$idx.rc" ]; then read -r rc_arret < "$dossier/$idx.rc"
      else rc_arret=1; fi
      p=${taches_p[idx]}
      u=${taches_u[idx]}
      genre=${taches_type[idx]}
      st=${taches_st[idx]}
      if [ "$rc_arret" != 0 ]; then
        case "$genre" in
          masked) echec_agent "$p" "unité masquée encore active : ne s'arrête pas" ;;
          disabled) echec_agent "$p" "unité désactivée encore active : ne redémarre pas" ;;
          *) echec_agent "$p" "arrêt non prouvé ou ne redémarre pas" ;;
        esac
        lever_drain_sans_arreter "$p" "arrêt non prouvé" || true
        echecs_arret+=("$p")
        continue
      fi
      etape "progression : $p arrêté"
      signaler_progres "$total"
      if [ "$genre" = masked ]; then
        echo "$p : unité masquée encore active — arrêtée, aucun exécuteur actif exigé"
        continue
      fi
      demarrage_ok=1
      if ! unite_systemctl "$u" start; then
        echo "$u : le démarrage échoue" >&2
        demarrage_ok=0
      elif ! unite_systemctl "$u" is-active --quiet; then
        demarrage_ok=0
      fi
      if [ "$demarrage_ok" != 1 ]; then
        case "$genre" in
          disabled) echec_agent "$p" "unité désactivée encore active : ne redémarre pas" ;;
          *) echec_agent "$p" "arrêt non prouvé ou ne redémarre pas" ;;
        esac
        lever_drain_sans_arreter "$p" "démarrage échoué" || true
        echecs_arret+=("$p")
        continue
      fi
      etape "progression : $p redémarré"
      signaler_progres "$total"
      if [ "$genre" = disabled ]; then
        echo "$p : unité désactivée encore active — rechargée sur le nouveau code, bail non exigé"
        continue
      fi
      # #2152 : l'unité tourne sur le nouveau code — la pause du drain est
      # levée ici, avant la preuve de reprise du bail.
      lever_drain_sans_arreter "$p" "redémarrage hors tour" || true
      # #7717 : une pause budget, ou une pause opérateur qui n'est pas notre
      # drain, interdit tout nouveau tour. Le bail ne peut donc pas être repris
      # et ne doit pas faire échouer le redémarrage : l'unité est vivante sur
      # le code installé, et `controler` prouve son venv (jamais le bail).
      # #9573 : le sommeil automatique du découpage est un état sain, pas une
      # pause opérateur : il ne rend pas l'hôte « non vérifié ».
      if [ "${taches_budget[idx]}" = 1 ]; then
        pauses_budget+=("$p")
        echo "$p : redémarré (était $st) — non vérifiée : pause budget (aucun tour, aucun bail à reprendre)"
        continue
      elif [ "${taches_auto[idx]}" = sommeil ]; then
        echo "$p : redémarré (était $st) — sommeil automatique (feuille de route épuisée), aucun tour à reprendre"
        continue
      elif [ "${taches_etrangere[idx]}" = 1 ]; then
        pauses_operateur+=("$p")
        echo "$p : redémarré (était $st) — non vérifiée : pause opérateur (aucun tour, aucun bail à reprendre)"
        continue
      elif [ "${taches_tenu[idx]}" = 0 ]; then
        echo "WARNING $p: not checked: no lease before the restart, no sign of life"
        non_verifiees+=("$p")
      elif ! attendu=$(proprietaire_de "$p") \
          || ! attendre_bail "${taches_avant[idx]}" "$attendu" "$p"; then
        # #3412/#4239 : un rôle élu repris par un autre hôte candidat est une
        # issue normale ; un vrai échec ne stoppe que cet agent, le balayage
        # continue (#2184/N2) et la sortie nomme les échecs à la fin.
        if detail=$(role_elu_repris_ailleurs "$p" "${taches_avant[idx]}"); then
          # #4112 : l'exécuteur arrêté avait pu réserver le rôle à cet hôte,
          # mais #4239 : un hôte encore sur l'ancien code l'ignore et elle
          # expire en 90 s — la relève ailleurs reste légitime (§11). C'est
          # une reprise locale non concluante, jamais un retour arrière.
          if reservation_ecrite "$p" "$(( ${taches_heure[idx]%.*} - 5 ))"; then
            echo "WARNING $p: $detail — réservation @restart écrite puis non honorée (relève légitime §11, sans retour)"
          else
            echo "WARNING $p: $detail"
          fi
        else
          echec_agent "$p" "active, mais bail non repris"
          echecs+=("$p")
          continue
        fi
      fi
      echo "$p : redémarré (était $st)"
    done
    rm -f "$dossier"/*.rc "$dossier"/*.out "$dossier"/*.err
    rmdir "$dossier" 2>/dev/null || true
  fi
  # #4248 : candidats d'un rôle élu dont le bail est sur un autre hôte (ou
  # unités que le registre ne place plus ici) : arrêt prouvé puis démarrage,
  # sans drain (la pause viserait la persona sur l'hôte du bail) ni preuve de
  # bail (ils n'en tiennent pas) ; `controler` prouve ensuite leur venv.
  # #4437 : le registre entier (arrêtés et désactivés compris) est exclu du
  # balayage, car ces personas ont été traitées ci-dessus ; le contrôle, lui,
  # ne mène que les personas actives et exige le venv pour tout le reste.
  if ! hors=$(unites_hors_registre "${restantes[@]}"); then
    echecs_hors+=("(liste illisible)")
  else
    while IFS= read -r p; do
      [ -n "$p" ] || continue
      if redemarrer_hors_tour "$(unite_agents "$p")" \
          && unite_systemctl "$(unite_agents "$p")" is-active --quiet; then
        echo "$p : unité active hors registre de $HOTE_AGENTS (candidat d'un rôle élu ou persona hors périmètre) — redémarrée sur le nouveau code, bail non exigé"
      else
        echec_agent "$p" "unité active hors registre : arrêt non prouvé ou ne redémarre pas"
        echecs_hors+=("$p")
      fi
    done <<<"$hors"
  fi
  # #11716 : aucune unité runner activée ne reste inactive sans arrêt exprès
  # (séquence interrompue entre stop et start, ou unité d'un agent renommé
  # restée sous son ancien nom, que la boucle ci-dessus n'a pas menée).
  if ! reconcilier_unites_runner; then
    for p in ${UNITES_NON_DEMARREES[@]+"${UNITES_NON_DEMARREES[@]}"}; do
      echecs_arret+=("$p")
    done
  fi
  if [ "${#non_verifiees[@]}" -gt 0 ]; then
    mapfile -t non_verifiees < <(printf '%s\n' "${non_verifiees[@]}" | sort)
    etape "WARNING: ${#non_verifiees[@]} persona(s) not checked (no lease before the restart, no sign of life): ${non_verifiees[*]}"
  fi
  if [ "${#pauses_budget[@]}" -gt 0 ]; then
    mapfile -t pauses_budget < <(printf '%s\n' "${pauses_budget[@]}" | sort)
    etape "WARNING: ${#pauses_budget[@]} persona(s) non vérifiée(s) : pause budget (aucun tour, aucun bail à reprendre) : ${pauses_budget[*]}"
  fi
  if [ "${#pauses_operateur[@]}" -gt 0 ]; then
    mapfile -t pauses_operateur < <(printf '%s\n' "${pauses_operateur[@]}" | sort)
    etape "WARNING: ${#pauses_operateur[@]} persona(s) non vérifiée(s) : pause opérateur (aucun tour, aucun bail à reprendre) : ${pauses_operateur[*]}"
  fi
  if [ "${#ILLISIBLES[@]}" -gt 0 ]; then
    mapfile -t ILLISIBLES < <(printf '%s\n' "${ILLISIBLES[@]}" | sort)
    etape "WARNING: ${#ILLISIBLES[@]} persona(s) au registre illisible, laissée(s) en l'état (non concluant) : ${ILLISIBLES[*]}"
  fi
  if [ "${#echecs_hors[@]}" -gt 0 ]; then
    mapfile -t echecs_hors < <(printf '%s\n' "${echecs_hors[@]}" | sort)
    etape "ERREUR: unité(s) active(s) hors registre non redémarrée(s) : ${echecs_hors[*]} — elles restent sur l'ancien code"
  fi
  if [ "${#echecs_arret[@]}" -gt 0 ]; then
    mapfile -t echecs_arret < <(printf '%s\n' "${echecs_arret[@]}" | sort -u)
    etape "ERREUR: ${#echecs_arret[@]} agent(s) non redémarré(s) : ${echecs_arret[*]} — balayage poursuivi, les autres redémarrés"
  fi
  if [ "${#echecs[@]}" -gt 0 ]; then
    mapfile -t echecs < <(printf '%s\n' "${echecs[@]}" | sort)
    etape "ERREUR: ${#echecs[@]} agent(s) sans bail repris : ${echecs[*]} — balayage poursuivi, les autres redémarrés"
    return 1
  fi
  [ "${#echecs_hors[@]}" = 0 ] || return 1
  [ "${#echecs_arret[@]}" = 0 ] || return 1
  if [ "${#DRAINS_INDISPONIBLES[@]}" -gt 0 ]; then
    etape "ERREUR: drain(s) indisponible(s) : ${DRAINS_INDISPONIBLES[*]} — agents laissés en l'état, balayage poursuivi"
    return 1
  fi
  drains_non_leves_relus
  if [ "${#DRAINS_NON_LEVES[@]}" -gt 0 ]; then
    # #2198/N3, #2498 : drains_non_leves_relus a déjà fait les deux passes du
    # trap (la dernière en final=1) et retiré le trap ; le verdict est définitif.
    etape "ERREUR: drain(s) NON levé(s) : ${DRAINS_NON_LEVES[*]} — lever à la main : ameesh resume <agent> --operator --reason …"
    return 1
  fi
}

# --- mode agents : installer / retour (layout du compte ameesh) -------------
# Clone ~/.local/share/ameesh/src, venv ~/.local/share/ameesh/venv, code
# installé depuis des instantanés src-<sha7> jamais écrasés mais élagués
# en fin de bascule réussie (#6606), sha du code d'avant dans previous-sha.
# Un instantané est un worktree détaché du commit
# (arbre exact, jamais copié d'un clone sale) ; un instantané préexistant n'est
# réutilisé que si son HEAD et son contenu correspondent au commit. L'identité
# effective du compte runner et le journal de récupération sont vérifiés avant
# toute mutation. Détail : docs/DEPLOIEMENT-HOTE-AGENTS.md.

installe_agents() {  # code réellement installé (direct_url.json du venv VIVANT)
  utilisateur_agents bash -c 'set -euo pipefail
    P=/home/ameesh/.local/share/ameesh; V=$P/venv; L=$V
    # #1969 : le venv stable porte les lanceurs ; les métadonnées du code servi
    # sont celles du venv versionné vivant (lien venv-courant), pas du lib
    # d’origine conservé pour les processus déjà lancés.
    if [ -L "$P/venv-courant" ]; then
      C=$(readlink "$P/venv-courant")
      case $C in /*) L=$C;; *) L=$P/$C;; esac
    fi
    for d in "$L"/lib/python*/site-packages/ameesh-*.dist-info; do
      [ -r "$d/direct_url.json" ] || continue
      python3 -c "import json,sys
u = json.load(open(sys.argv[1])).get(\"url\", \"\")
print(u.rsplit(\"src-\", 1)[-1] if \"src-\" in u else \"\")" "$d/direct_url.json"
      exit 0
    done'
}
clone_agents() {
  utilisateur_agents bash -c 'git -C /home/ameesh/.local/share/ameesh/src rev-parse HEAD 2>/dev/null || true'
}
previous_agents() {
  utilisateur_agents bash -c 'cat /home/ameesh/.local/share/ameesh/previous-sha 2>/dev/null || true'
}
# Identité effective du compte runner, lue dans l'environnement de l'unité
# (EnvironmentFile) : le paquet installé peut être cassé par l'installation
# inachevée que « retour » doit justement réparer, donc le repli reproduit
# config.load().host sans importer le paquet — AMEESH_HOST/AGENT_MESH_HOST,
# puis le champ `host` du JSON désigné par AMEESH_CONFIG/AGENT_MESH_CONFIG
# (repli sur la config héritée agent-mesh, comme config.load), puis le nom
# d'hôte. Un fichier présent mais illisible, ou un host non textuel ou vide,
# ferme la commande au lieu de retomber sur le nom machine (#1252 B3).
identite_agents() {
  local h
  if h=$(python_agents -c 'from ameesh import config
h = config.load().host
if not isinstance(h, str) or not h.strip():
    raise SystemExit("host unprovable")
print(h)' 2>/dev/null) && [ -n "${h//[$'\r\n ']/}" ]; then
    printf '%s\n' "${h//[$'\r\n ']/}"
    return 0
  fi
  commande_agents python3 -c '
import json, os, socket, sys

def expand(chemin):
    return os.path.abspath(os.path.expanduser(chemin))

def refus(message):
    print(message, file=sys.stderr)
    sys.exit(1)

legacy = expand(os.environ.get("AGENT_MESH_CONFIG") or "~/.config/agent-mesh/config.json")
chemin = expand(os.environ.get("AMEESH_CONFIG") or os.environ.get("AGENT_MESH_CONFIG")
                or "~/.config/ameesh/config.json")
if not os.path.exists(chemin) and os.path.exists(legacy):
    chemin = legacy  # une config agent-mesh existante reste lue (config.load)

absent = object()
hote = absent
if os.path.exists(chemin):
    try:
        with open(chemin, encoding="utf-8") as fh:
            brut = json.load(fh)
    except (OSError, ValueError) as exc:
        refus("unreadable config %s: %s" % (chemin, exc))
    if not isinstance(brut, dict):
        refus("unreadable config %s: JSON object expected" % chemin)
    if "host" in brut:
        hote = brut["host"]

env_hote = os.environ.get("AMEESH_HOST") or os.environ.get("AGENT_MESH_HOST")
if env_hote:
    valeur = env_hote
elif hote is not absent:
    valeur = hote
else:
    valeur = socket.gethostname().split(".")[0]
if not isinstance(valeur, str) or not valeur.strip():
    refus("host unprovable in the runner environment")
print(valeur.strip("\r\n "))
'
}
exiger_identite_agents() {
  local h
  h=$(identite_agents) || {
    echo "identité du compte runner illisible sur $AGENTS_SSH (EnvironmentFile) : aucune mutation" >&2
    exit 1; }
  h=${h//[$'\r\n']/}
  [ -n "$h" ] || {
    echo "identité du compte runner vide sur $AGENTS_SSH : aucune mutation" >&2
    exit 1; }
  [ "$h" = "$HOTE_AGENTS" ] || {
    echo "hôte effectif du compte runner « $h » ≠ HOTE_AGENTS « $HOTE_AGENTS » : $BASCULE_ENV ne vise pas cette VM, aucune mutation" >&2
    exit 1; }
}
# Journal de récupération (#1252 B1) : SHA du code quitté, celui que « retour »
# doit réinstaller si l'installation échoue après avoir remplacé le paquet.
# Écrit avant toute mutation, effacé seulement après une réinstallation
# réussie ; distinct de previous-sha, publié lui aussi seulement au succès.
# Une relance d'« installer » après un échec ne doit jamais écraser ce journal :
# le SHA quitté reste la cible de récupération jusqu'à résolution par « retour ».
etat_journal_agents() {  # sha40, « absent » ou « invalide »
  utilisateur_agents bash -c 'f=/home/ameesh/.local/share/ameesh/installation-en-cours
    [ -e "$f" ] || { echo absent; exit 0; }
    [ -r "$f" ] || { echo invalide; exit 0; }
    sha=$(sed -n "s/^sha=//p" "$f" | head -n1)
    if [ -z "$sha" ] || [ "${#sha}" -ne 40 ] || [ -n "${sha//[0-9a-fA-F]/}" ]; then
      echo invalide; exit 0
    fi
    echo "$sha"'
}
ecrire_journal_agents() {  # $1 : sha40 quitté, $2 : sha40 visé ; refuse d'écraser
  utilisateur_agents bash -c "set -euo pipefail
    umask 077
    P=/home/ameesh/.local/share/ameesh
    f=\$P/installation-en-cours
    test ! -e \"\$f\" || { echo 'journal de récupération déjà présent' >&2; exit 1; }
    t=\$(mktemp \"\$P/.installation-en-cours.XXXXXX\")
    printf 'sha=%s\ninstantane=src-%s\ncible=%s\n' '$1' '${1:0:7}' '$2' > \"\$t\"
    mv \"\$t\" \"\$f\""
}
effacer_journal_agents() {
  utilisateur_agents bash -c 'rm -f /home/ameesh/.local/share/ameesh/installation-en-cours'
}
# Vérifie le contenu du disque d'un instantané contre les objets du commit $1,
# sans passer par l'index : `assume-unchanged` et `skip-worktree` ne masquent
# rien, chaque fichier est haché et comparé au blob du commit, et un fichier
# modifié, absent, en trop, ou au mauvais mode est refusé. Affiche « ok » ou la
# raison du refus (#1252 B2).
verifier_contenu_agents() {  # $1 : sha40
  utilisateur_agents python3 -c '
import hashlib, os, stat, subprocess, sys

sha = sys.argv[1]
d = "/home/ameesh/.local/share/ameesh/src-" + sha[:7]

def git(*args):
    return subprocess.run(["git", "-C", d, *args], capture_output=True)

if not os.path.lexists(d):
    print("absent"); sys.exit(0)
if os.path.islink(d) or not os.path.isdir(d):
    print("chemin non répertoire"); sys.exit(0)
if not os.path.exists(os.path.join(d, ".git")):
    print("sans dépôt git : contenu non prouvable"); sys.exit(0)
res = git("rev-parse", "--verify", "HEAD^{commit}")
tete = res.stdout.decode().strip() if res.returncode == 0 else ""
if tete != sha:
    print("HEAD=" + (tete or "illisible")); sys.exit(0)
res = git("ls-tree", "-r", "-z", "--full-tree", sha)
if res.returncode != 0:
    print("arbre du commit illisible"); sys.exit(0)

attendus = {}
for entree in res.stdout.split(b"\0"):
    if not entree:
        continue
    meta, chemin = entree.split(b"\t", 1)
    mode, genre, objet = meta.decode().split()
    attendus[chemin.decode("utf-8", "surrogateescape")] = (mode, genre, objet)

vus = set()
for racine, repertoires, fichiers in os.walk(d, followlinks=False):
    # Un lien symbolique vers un répertoire est un élément du disque à vérifier,
    # pas un répertoire à parcourir.
    liens = [n for n in repertoires if os.path.islink(os.path.join(racine, n))]
    repertoires[:] = [n for n in repertoires if n not in liens]
    elements = fichiers + liens
    if racine == d:
        repertoires[:] = [n for n in repertoires if n != ".git"]
        elements = [n for n in elements if n != ".git"]
    for nom in elements:
        chemin = os.path.relpath(os.path.join(racine, nom), d)
        vus.add(chemin)
        attendu = attendus.get(chemin)
        if attendu is None:
            print("fichier en trop : " + chemin); sys.exit(0)
        mode, genre, objet = attendu
        complet = os.path.join(racine, nom)
        if genre == "commit":
            if os.path.islink(complet) or not os.path.isdir(complet):
                print("sous-module absent : " + chemin); sys.exit(0)
            continue
        try:
            st = os.lstat(complet)
        except OSError:
            print("fichier illisible : " + chemin); sys.exit(0)
        if mode == "120000":
            if not stat.S_ISLNK(st.st_mode):
                print("type différent du commit : " + chemin); sys.exit(0)
            try:
                donnees = os.readlink(complet).encode("utf-8", "surrogateescape")
            except OSError:
                print("lien illisible : " + chemin); sys.exit(0)
        else:
            if not stat.S_ISREG(st.st_mode):
                print("type différent du commit : " + chemin); sys.exit(0)
            try:
                with open(complet, "rb") as fh:
                    donnees = fh.read()
            except OSError:
                print("fichier illisible : " + chemin); sys.exit(0)
        if hashlib.sha1(b"blob %d\0" % len(donnees) + donnees).hexdigest() != objet:
            print("contenu modifié : " + chemin); sys.exit(0)
        if (mode == "100755") != bool(st.st_mode & stat.S_IXUSR):
            print("mode différent du commit : " + chemin); sys.exit(0)
manquants = sorted(set(attendus) - vus)
if manquants:
    print("fichier absent : " + manquants[0]); sys.exit(0)
print("ok")
' "$1"
}
# État d'un instantané src-<sha7> : « absent », « ok » (arbre exact du commit)
# ou la raison du refus. Un instantané venu d'un clone sale, modifié depuis sa
# création ou sans dépôt git n'est jamais installé (#1252 B2). Les fichiers
# ignorés comptent : un `build/` ajouté serait consommé par le build suivant.
etat_instantane_agents() {
  verifier_contenu_agents "$1"
}
# Retire les artefacts de construction ignorés (build/, *.egg-info, __pycache__)
# d'un instantané existant : le build suivant repart de l'arbre du commit.
nettoyer_instantane_agents() {
  utilisateur_agents bash -c 'd=/home/ameesh/.local/share/ameesh/src-'"${1:0:7}"'
    [ -e "$d/.git" ] && git -C "$d" clean -qfdX || true'
}
creer_instantane_agents() {  # $1 : sha40 ; refuse d'écraser un chemin existant
  # Le contenu créé est vérifié exactement par assurer_instantane_agents, qui
  # rappelle etat_instantane_agents juste après (objets du commit, pas l'index).
  utilisateur_agents bash -c 'set -euo pipefail
    P=/home/ameesh/.local/share/ameesh; d=$P/src-'"${1:0:7}"'
    test ! -e "$d" || { echo "instantané déjà présent : $d" >&2; exit 1; }
    git -C "$P/src" worktree add -q --detach "$d" '"$1"'
    test "$(git -C "$d" rev-parse HEAD)" = '"$1"''
}
assurer_instantane_agents() {  # $1 : sha40 ; instantané exact, créé ou vérifié
  local sha=$1 etat
  nettoyer_instantane_agents "$sha"
  etat=$(etat_instantane_agents "$sha") \
    || { echo "instantané src-${sha:0:7} illisible" >&2; return 1; }
  if [ "$etat" = absent ]; then
    creer_instantane_agents "$sha" \
      || { echo "création de l'instantané src-${sha:0:7} refusée" >&2; return 1; }
    etat=$(etat_instantane_agents "$sha") \
      || { echo "instantané src-${sha:0:7} illisible après création" >&2; return 1; }
  fi
  [ "$etat" = ok ] || {
    echo "instantané src-${sha:0:7} refusé ($etat) : le contenu ne correspond pas au commit ; le retirer à la main (aucun écrasement automatique)" >&2
    return 1; }
}
# Réinstallation depuis l'instantané $1 : venv versionné préparé à l'écart
# puis bascule atomique (#1969). $2 (facultatif) : version quittée, adoptée
# sans pip à la première conversion. Le retour, lui, ne passe pas par ici : il
# rebascule le lien vers le venv conservé (`retour_agents`).
reinstaller_agents() {
  local court=${1:0:7} precedent=${2:0:7}
  envoyer_bascule_agents || return 1
  utilisateur_agents bash -c "set -euo pipefail
    P=/home/ameesh/.local/share/ameesh; V=\$P/venv
    python3 $BASCULE_AGENTS preparer --venv \"\$V\" --src \"\$P/src-$court\" --version $court
    python3 $BASCULE_AGENTS activer --venv \"\$V\" --version $court ${precedent:+--precedent $precedent}
    \"\$V/bin/python\" -c 'import psycopg, cryptography, ameesh; print(\"psycopg\", psycopg.__version__, \"crypto\", cryptography.__version__)'"
}

# --- garde de demarrage du staging (#6806) ---------------------------------
# La garde (empreinte sha256 de bascule.env, ENV_SHA) etait du code d'hote
# hors depot : elle est desormais versee dans deploy/mise-a-jour/. `vm.sh`
# l'envoie depuis le poste, comme bascule.py, dans un dossier prive de root
# (0700) puis execute l'installateur en root : le code pose ne vient jamais de
# l'arbre du compte ameesh, qu'un tour d'agent peut ecrire. L'installateur
# rend 3 quand le compte dedie ameesh-staging n'existe pas (AG3) : saut
# attendu. Aucun service n'est demarre ni arrete ; la pose verifie ensuite la
# garde sous le compte dedie.
envoyer_garde_agents() {
  local piece b64 pieces=(garde-staging.py staging-startup-guard.py
    systemd/ameesh-staging-10-native-actor.conf)
  ssh_agents "umask 077; rm -rf $GARDE_AGENTS_DIR; mkdir -p $GARDE_AGENTS_DIR/systemd" \
    || return 1
  for piece in "${pieces[@]}"; do
    if [ ! -r "$ICI/$piece" ]; then
      echo "piece de la garde introuvable : $ICI/$piece" >&2
      return 1
    fi
    b64=$(base64 -w0 "$ICI/$piece") || return 1
    ssh_agents "printf %s '$b64' | base64 -d > $GARDE_AGENTS_DIR/$piece" \
      || return 1
  done
}
installer_garde_staging() {  # $1 : sha40 installe (pour la trace)
  local rc=0 accepter=
  etape "garde de demarrage du staging (#6806) sur $HOTE_AGENTS (code ${1:0:9})"
  case "${GARDE_ACCEPTER_BASCULE:-0}" in
    0) ;;
    1) accepter='--accepter-bascule'
       echo "bascule.env : changement revu, ENV_SHA sera mis a jour (GARDE_ACCEPTER_BASCULE=1)" ;;
    *) echo "GARDE_ACCEPTER_BASCULE invalide : « ${GARDE_ACCEPTER_BASCULE} » (0 ou 1 attendu)" >&2
       return 1 ;;
  esac
  if ! envoyer_garde_agents; then
    ssh_agents "rm -rf $GARDE_AGENTS_DIR" || true
    echo "pieces de la garde non envoyees : garde de staging non posee" >&2
    return 1
  fi
  ssh_agents "python3 $GARDE_AGENTS_DIR/garde-staging.py --source $GARDE_AGENTS_DIR/staging-startup-guard.py installer $accepter --dropin $GARDE_AGENTS_DIR/systemd/ameesh-staging-10-native-actor.conf" \
    || rc=$?
  ssh_agents "rm -rf $GARDE_AGENTS_DIR" || true
  case "$rc" in
    0) echo "garde installee sous le compte ameesh-staging (verifiee si l'hote est candidat)" ;;
    3) echo "hote sans compte ameesh-staging : aucune garde de staging a poser (saut attendu)" ;;
    *) echo "garde de staging non installee (rc $rc)" >&2; return 1 ;;
  esac
}

# --- plafond du journal systemd sur les hôtes d'agents (#11363) -------------
# Le drop-in est envoye depuis le poste, comme la garde de staging, dans un
# dossier prive de root puis execute en root : le code pose ne vient jamais de
# l'arbre du compte ameesh. Le helper valide, redemarre journald, vide et
# plafonne les archives ; un drop-in deja identique ne redemarre pas journald.
envoyer_journald_agents() {
  local b64
  [ -r "$ICI/journald-hote.py" ] \
    || { echo "journald-hote.py introuvable : $ICI/journald-hote.py" >&2; return 1; }
  b64=$(base64 -w0 "$ICI/journald-hote.py") || return 1
  ssh_agents "umask 077; rm -rf /root/.cache/ameesh/journald-$$; mkdir -p /root/.cache/ameesh/journald-$$" \
    || return 1
  ssh_agents "printf %s '$b64' | base64 -d > /root/.cache/ameesh/journald-$$/installer.py" \
    || return 1
}
installer_journald_agents() {
  local rc=0
  etape "plafond journald (#11363) sur $HOTE_AGENTS"
  if ! envoyer_journald_agents; then
    ssh_agents "rm -rf /root/.cache/ameesh/journald-$$" || true
    echo "helper journald non envoye : plafond du journal non pose" >&2
    return 1
  fi
  ssh_agents "python3 -I /root/.cache/ameesh/journald-$$/installer.py" || rc=$?
  ssh_agents "rm -rf /root/.cache/ameesh/journald-$$" || true
  if [ "$rc" -ne 0 ]; then
    echo "plafond journald non pose sur $HOTE_AGENTS (code $rc)" >&2
    return 1
  fi
  echo "plafond journald applique sur $HOTE_AGENTS (SystemMaxUse=1G)"
}

# --- agent GnuPG des VM d'agents (#3320) -----------------------------------
# Un hôte d'agents ne tient aucune clé privée : l'agent GnuPG n'y sert à rien
# et, non dumpable, il retient le ménage des sorties de build (#3195). Après
# une installation réussie, si ~/.gnupg/private-keys-v1.d est absent ou vide,
# les sockets utilisateur sont masqués et l'agent tué ; une clé privée, ou un
# état illisible, laisse tout en place et journalise le doute. Jamais dans
# poste.sh : le poste de l'owner tient ses clés. Idempotent : une relance
# d'« installer » rejoue l'étape (masquer un socket déjà masqué réussit).
etat_cle_gpg_agents() {  # → absente | vide | cle | doute
  utilisateur_agents bash -c 'set -euo pipefail
    h=$HOME/.gnupg
    # « Absent » ne se prouve que sur une traversée prouvée : sans le bit x,
    # test -e et test -L échouent aussi (EACCES), et un home GnuPG illisible
    # passerait pour absent (#3320 B1 : masquage dans le doute).
    if [ ! -d "$HOME" ] || [ ! -x "$HOME" ]; then echo doute; exit 0; fi
    if [ -L "$h" ]; then
      if [ ! -d "$h" ] || [ ! -x "$h" ]; then echo doute; exit 0; fi
    elif [ ! -e "$h" ]; then
      echo absente; exit 0
    elif [ ! -d "$h" ] || [ ! -x "$h" ]; then
      echo doute; exit 0
    fi
    d=$h/private-keys-v1.d
    if [ -L "$d" ]; then echo doute; exit 0; fi
    if [ ! -e "$d" ]; then echo absente; exit 0; fi
    if [ ! -d "$d" ] || [ ! -x "$d" ]; then echo doute; exit 0; fi
    if ! premier=$(find "$d" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null); then
      echo doute; exit 0
    fi
    if [ -n "$premier" ]; then echo cle; else echo vide; fi'
}
masquer_agent_gpg_agents() {
  local etat
  if ! etat=$(etat_cle_gpg_agents); then
    echo "état de ~/.gnupg/private-keys-v1.d illisible sur $HOTE_AGENTS : étape GnuPG non appliquée" >&2
    return 1
  fi
  case "$etat" in
    absente|vide)
      etape "agent GnuPG de $HOTE_AGENTS : aucune clé privée ($etat), sockets utilisateur masqués"
      if ! utilisateur_agents systemctl --user mask --now \
          gpg-agent.socket gpg-agent-ssh.socket gpg-agent-extra.socket \
          gpg-agent-browser.socket keyboxd.socket; then
        echo "masquage des sockets GnuPG en échec sur $HOTE_AGENTS" >&2
        return 1
      fi
      if ! utilisateur_agents gpgconf --kill gpg-agent; then
        echo "gpgconf --kill gpg-agent en échec sur $HOTE_AGENTS" >&2
        return 1
      fi
      echo "sockets GnuPG masqués et gpg-agent tué (aucune clé privée sur cet hôte)"
      ;;
    cle)
      echo "clé privée dans ~/.gnupg/private-keys-v1.d : sockets GnuPG laissés en place (doute conservé)"
      ;;
    *)
      echo "état de ~/.gnupg/private-keys-v1.d non prouvé ($etat) : rien touché (doute conservé)" >&2
      ;;
  esac
}
releve_agents() {  # identité et pièces du bon hôte, avant tout geste
  local installe clone previous
  installe=$(installe_agents) || return 1
  clone=$(clone_agents) || return 1
  previous=$(previous_agents) || return 1
  echo "code installé : ${installe:-inconnu} ; clone : ${clone:-?} ; previous-sha : ${previous:-absent}"
}
# Versions de migration du commit $1 (clone de la VM) absentes de la base
# commune du mesh : même garde que le mode serveur.
# #9909 : après une migration non additive, le code installé refuse toute
# connexion d'écrivain à la base migrée (« writes refused … unknown to this
# code »). Cette lecture de schema_migrations est un diagnostic : elle ouvre
# la connexion sans admission d'écrivain (`writer=False`, connu de tout code
# depuis #4975), donc l'ancien code la sert comme le code cible. Une lecture en
# échec arrête l'installation : elle ne se lit jamais comme « tout absent ».
migrations_absentes_agents() {
  local connues faites
  connues=$({ utilisateur_agents bash -c "git -C /home/ameesh/.local/share/ameesh/src ls-tree --name-only '$1' src/ameesh/migrations/" || true; } \
    | sed -nE 's#.*/0*([0-9]+)_[^/]*\.sql$#\1#p' | sort -n)
  [ -n "$connues" ] || { echo "aucune migration lue dans $1" >&2; exit 1; }
  faites=$(python_agents -c 'from ameesh import config,db
conn = db.connect(config.load(), writer=False)
try:
    for row in conn.query("SELECT version FROM schema_migrations"):
        print(row["version"])
finally:
    conn.close()') \
    || { echo "schema_migrations illisible sur la base du mesh depuis $HOTE_AGENTS : migrations non prouvées" >&2; exit 1; }
  faites=$(sort -n <<<"$faites")
  [ -n "$faites" ] || { echo "schema_migrations vide sur la base du mesh : migrations non prouvées" >&2; exit 1; }
  comm -23 <(sort <<<"$connues") <(sort <<<"$faites") | sort -n
}
exiger_migrations_agents() {
  local absentes
  absentes=$(migrations_absentes_agents "$1" | tr '\n' ' ') || exit 1
  [ -z "$absentes" ] && return 0
  echo "migrations ${absentes}absentes de la base du mesh : « poste.sh migrer » d'abord (installation refusée)" >&2
  exit 1
}

# #3311 : le lanceur ExecStart est stable (#1969) : un exécuteur déjà lancé
# peut rester sur l'ancien venv après une bascule, et l'hôte paraître sain. Le
# helper est lu sur stdin, donc il ne dépend pas de la version installée sur la
# cible ; il prouve l'argv[0] concret du MainPID (/proc, après bascule).
preuve_venv_agents() {  # persona → 0 si le MainPID vivant exécute le venv installé
  local p=$1 u pid
  u=$(unite_agents "$p")
  pid=$(utilisateur_agents systemctl --user show -p MainPID --value "$u") \
    || { echo "$u : MainPID illisible — venv non prouvé" >&2; return 1; }
  [[ $pid =~ ^[0-9]+$ ]] \
    || { echo "$u : MainPID invalide ($pid) — venv non prouvé" >&2; return 1; }
  if [ ! -r "$ICI/venv-processus.py" ]; then
    echo "venv-processus.py introuvable : $ICI/venv-processus.py" >&2
    return 1
  fi
  # #5094 : les exécuteurs #5029 sont non dumpables ; seul root peut
  # vérifier /proc/PID/exe. Le transport agents est déjà administratif.
  ENTREE_STDIN=1 ssh_agents "python3 - '$pid' '$VENV_AGENTS' '$u'" \
    < "$ICI/venv-processus.py"
}

# #9909 : préflight d'une fenêtre non additive déclarée (staging.sh
# --sans-retour pose FENETRE_NON_ADDITIVE=1). Les exécuteurs y sont arrêtés
# exprès (runbook, étape 2) et le code installé ne peut plus lire la base
# migrée : la preuve de vie (bail, doctor, minuteries) est impossible et
# remplacée par la preuve d'arrêt, lue par systemd seul, sans base ni CLI.
# Une unité d'exécuteur encore active (ou en transition) ou une lecture
# systemd non concluante fait échouer le préflight : un exécuteur vivant
# pendant la fenêtre contredit le runbook. Le `controler` d'après
# installation reste complet (code cible).
verifier_fenetre_agents() {
  local sortie actives u p etat pid echec=0
  etape "fenêtre non additive : preuve d'arrêt des exécuteurs de $HOTE_AGENTS (sans base)"
  releve_agents || { echo "relevé du code impossible" >&2; echec=1; }
  sortie=$(utilisateur_agents systemctl --user list-units 'ameesh-runner-agent@*.service' \
    --all --plain --no-legend) \
    || { echo "unités ameesh-runner-agent@ illisibles sur $HOTE_AGENTS : arrêt non prouvé" >&2; return 1; }
  actives=$(utilisateur_agents systemctl --user list-units 'ameesh-runner-agent@*.service' \
    --state=active,activating,deactivating,reloading --plain --no-legend) \
    || { echo "unités actives ameesh-runner-agent@ illisibles sur $HOTE_AGENTS : arrêt non prouvé" >&2; return 1; }
  if [ -n "$actives" ]; then
    echo "fenêtre non additive : exécuteur(s) encore vivant(s) sur $HOTE_AGENTS — les arrêter d'abord (runbook) :" >&2
    printf '%s\n' "$actives" >&2
    return 1
  fi
  while read -r u _; do
    [ -n "$u" ] || continue
    p=${u#ameesh-runner-agent@}; p=${p%.service}
    if [ "$(unite_agents "$p")" != "$u" ] \
        || ! [[ $p =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]; then
      echo "unité $u : nom invalide, ignorée" >&2; continue
    fi
    etat=$(unite_systemctl "$u" show -p ActiveState --value) || etat=
    pid=$(unite_systemctl "$u" show -p MainPID --value) || pid=
    case "$etat:$pid" in
      inactive:0) echo "$u : arrêté (inactive, MainPID=0)" ;;
      failed:0)
        if cgroup_vide "$u"; then echo "$u : arrêté (failed, aucun processus restant)"
        else echo "$u : failed avec processus restant ou cgroup illisible — arrêt non prouvé" >&2; echec=1; fi ;;
      *) echo "$u : arrêt non prouvé (ActiveState=${etat:-?}, MainPID=${pid:-?})" >&2; echec=1 ;;
    esac
  done <<<"$sortie"
  [ "$echec" = 0 ] || { echo "préflight de fenêtre en échec sur $HOTE_AGENTS" >&2; return 1; }
  echo "préflight de fenêtre vert : aucun exécuteur vivant sur $HOTE_AGENTS ; la preuve de vie est due au « controler » d'après installation"
}

# #11710 : au retour vers N-1, `role timers --install` réécrit les unités
# résidentes de N en oneshot mais ne stoppe pas leurs processus actifs, qui
# empêcheraient les minuteries N-1 de lancer leurs oneshots. Le helper
# (envoyé par l'entrée standard) arrête les boucles restantes et prouve leur
# mort ; il ne touche pas un oneshot N-1.
# #5094 : transport administratif direct (SSH root), sans runuser ameesh qui
# perdrait l'accès aux processus non dumpables ; l'environnement du compte et
# du bus utilisateur d'ameesh lui est fourni.
arreter_boucles_residentes_agents() {
  ENTREE_STDIN=1 ssh_agents "uid=\$(id -u ameesh); HOME=/home/ameesh XDG_RUNTIME_DIR=/run/user/\$uid DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/\$uid/bus python3 -" \
    < "$ICI/boucles-residentes.py"
}

controler_agents() {
  local noms p ligne heure attendu detail pause hors echec=0 etat_unite st rc
  local menes=()
  # #11716 : une unité activée mais inactive (séquence interrompue entre
  # l'arrêt et le démarrage) est démarrée avant le contrôle, sauf arrêt exprès.
  if ! reconcilier_unites_runner; then echec=1; fi
  etape "code installé sur $HOTE_AGENTS"
  releve_agents || { echo "relevé du code impossible" >&2; echec=1; }
  local runtime_sha
  if runtime_sha=$(installe_agents) && [[ $runtime_sha =~ ^[0-9a-fA-F]{7,40}$ ]]; then
    runtime_invite ssh_agents "/home/ameesh/.local/share/ameesh/src-${runtime_sha:0:7}" --check \
      || { echo "runtime invité différent du code installé" >&2; echec=1; }
  else
    echo "runtime invité non prouvé : commit du venv installé absent ou invalide" >&2
    echec=1
  fi
  noms=$(agents_du_registre avec-arretes) || return 1
  while IFS= read -r p; do
    etape "$p"
    # #4437 : même liste que redemarrer (personas arrêtées comprises). Une
    # persona arrêtée n'exige ni activité ni bail ; son unité encore active
    # est contrôlée sur le venv par le balayage ci-dessous.
    # #4358 : une lecture vide ou coupée est non concluante, jamais un échec
    # d'étape ; on ne peut alors ni classer ni exiger le bail de la persona.
    rc=0; ligne=$(lire_bail "$p") || rc=$?
    if [ "$rc" = 3 ]; then
      echo "WARNING $p: registre illisible (lecture vide) — preuve de bail non concluante (sans retour)"
      continue
    fi
    [ "$rc" = 0 ] \
      || { echec_agent "$p" "registre, placement ou bail illisible"; echec=1; continue; }
    st=$(statut_de_json <<<"$ligne")
    if [ "$st" = stopped ]; then
      echo "$p : arrêté dans le registre — ni activité ni bail exigés (une unité active est contrôlée ci-dessous)"
      continue
    fi
    # #4239/#4437 : une unité désactivée ou masquée n'a pas d'exécuteur actif
    # attendu : ni unité active ni bail exigés. Si elle tourne encore, elle
    # n'est pas « menée » ici et le balayage des unités actives ci-dessous
    # prouve son venv, exactement comme le redémarrage l'a rechargée.
    etat_unite=$(etat_unite_agents "$p") || etat_unite=
    if [ "$etat_unite" = masked ]; then
      echo "$p : unité masquée, aucun exécuteur actif exigé — hors périmètre (une unité active est contrôlée ci-dessous)"
      continue
    fi
    if [ "$etat_unite" = disabled ]; then
      echo "$p : unité désactivée, aucun exécuteur actif exigé — hors périmètre (une unité active est contrôlée ci-dessous)"
      continue
    fi
    menes+=("$p")
    utilisateur_agents systemctl --user is-active --quiet "$(unite_agents "$p")" \
      && utilisateur_agents journalctl --user -u "$(unite_agents "$p")" -n 15 --no-pager \
      || { echec_agent "$p" "unité inactive ou journal inaccessible"; echec=1; }
    preuve_venv_agents "$p" \
      || { echec_agent "$p" "le MainPID vivant n'exécute pas le venv installé"; echec=1; }
    # #7717 : même règle que `redemarrer` (#4437 : un seul périmètre). Une
    # pause budget ou opérateur interdit tout tour : le bail n'est pas à
    # reprendre, le venv vivant vient d'être prouvé ci-dessus.
    # #9573 : le sommeil automatique du découpage (#3256 §2.3) est un état
    # sain — l'hôte reste vérifié ; seule une vraie pause opérateur est
    # signalée comme non vérifiée.
    pause=$(pause_de_json <<<"$ligne")
    if [ "$pause" = sommeil ]; then
      echo "$p : sommeil automatique (feuille de route épuisée) — aucun tour à reprendre, venv prouvé ; hôte vérifié"
      continue
    elif [ -n "$pause" ]; then
      echo "WARNING $p: non vérifiée : pause $pause — preuve de bail non applicable (aucun tour, venv prouvé, sans retour)"
      continue
    fi
    if ! { heure=$(heure_base) && attendu=$(proprietaire_de "$p") \
             && bail_valide 0 "$attendu" "$heure" <<<"$ligne"; }; then
      # #4239 : un rôle élu repris par un autre hôte candidat pendant le
      # contrôle est une relève normale (§11), pas une preuve locale
      # manquante ; l'échec ne tient que si le rôle reste sans titulaire.
      # Époque 0 : le contrôle n'a pas d'époque d'avant, tout détenteur
      # vivant ailleurs convient.
      if detail=$(role_elu_repris_ailleurs "$p" 0); then
        echo "WARNING $p: $detail — preuve locale non concluante (sans retour)"
      elif prises_fermees_agents "$p"; then
        # #9645 : hôte retiré du service (draining, ou returning prises
        # fermées) : aucun tour ne peut s'ouvrir, donc aucun bail à reprendre.
        # L'unité et le venv vivant sont prouvés plus haut ; le préflight d'un
        # hôte drainé au repos ne doit pas échouer sur cette seule absence.
        echo "WARNING $p: preuve de bail non applicable : prises de $HOTE_AGENTS fermées (retrait en cours) — aucun tour possible, venv prouvé (sans retour)"
      else
        echec_agent "$p" "bail absent, étranger ou expiré, ou preuve illisible"; echec=1
      fi
    fi
  done <<<"$noms"
  # #4248 : un candidat de rôle élu actif ici, bail ailleurs, doit lui aussi
  # vivre sur le venv installé (l'hôte n'est pas sain sinon) ; aucun bail exigé.
  # #4437 : tout ce que la boucle n'a pas mené (persona arrêtée, unité
  # désactivée ou masquée encore active, agent retiré/déplacé, candidat élu)
  # est contrôlé ici sur le seul venv — même périmètre que `redemarrer`, qui
  # recharge ces unités sur le nouveau code.
  if ! hors=$(unites_hors_registre ${menes[@]+"${menes[@]}"}); then
    echec=1
  else
    while IFS= read -r p; do
      [ -n "$p" ] || continue
      etape "$p (unité active hors registre de $HOTE_AGENTS : candidat d'un rôle élu ou persona hors périmètre, bail non exigé)"
      preuve_venv_agents "$p" \
        || { echec_agent "$p" "le MainPID vivant n'exécute pas le venv installé"; echec=1; }
    done <<<"$hors"
  fi
  # #3345 : un profil de runner peut diverger de config.json sans bruit (train
  # resté en shadow, github absent). Contrôle léger, sans base, avant le doctor
  # complet : il nomme le profil et la feuille divergente.
  etape "profils de runner contre config.json (#3345)"
  ameesh_agents doctor --profiles || echec=1
  etape "ameesh doctor sur $HOTE_AGENTS"
  ameesh_agents doctor || echec=1
  # #3327 : un hôte candidat sans minuterie de rôle laisse le relevé GitHub
  # muet ; le contrôle échoue au lieu d'attendre la prochaine panne.
  etape "minuteries de rôle (EP5) sur $HOTE_AGENTS"
  # #3311 × #3327 : le CLI lit son DSN dans l'EnvironmentFile du service ; un
  # appel direct sous runuser n'a pas cet environnement et échoue sur un hôte
  # sain. `ameesh_agents` passe par systemd-run + EnvironmentFile, comme doctor.
  # #11710 : les unités des passes courtes sont devenues des boucles
  # résidentes ; reposer les unités avec le CLI INSTALLÉ avant de les juger,
  # comme la minuterie de l'auditeur (#6643, #11707) et le retour (#8380),
  # garde le contrôle vert après un retour vers N-1 (unités de N) et sous N
  # (pose idempotente). Un échec de pose est un échec du contrôle.
  ameesh_agents role timers --install || echec=1
  arreter_boucles_residentes_agents || echec=1
  ameesh_agents role timers --check || echec=1
  # #5863 : le passage court de l'auditeur, posé jusqu'ici à la main (3 h).
  # #5937 : contrôlé seulement si le code INSTALLÉ connaît ce passage. Un CLI
  # antérieur (préflight d'une montée vers #5863, ou retour arrière) rend pour
  # --role auditeur les passes génériques et juge périmées les unités du vrai
  # observateur : le préflight échouait sur toutes les VM. La question est
  # posée au python du venv qui portera le contrôle, sous le compte ameesh
  # (python_agents, comme ameesh_agents) : jamais une lecture root dans les
  # dossiers d'agent, jamais un chemin supposé. L'étape est nommée, jamais
  # sautée en silence ; une réponse illisible reste un échec.
  local passe_auditeur tick_auditeur
  rc=0
  passe_auditeur=$(python_agents -c 'from ameesh import role_timers as r
print(getattr(r, "AUDITOR_PASS", "") or "-")') || rc=$?
  if [ "$rc" != 0 ] || [ -z "$passe_auditeur" ]; then
    echo "minuterie de l'auditeur : role_timers du venv installé illisible (rc $rc)" >&2
    echec=1
  elif [ "$passe_auditeur" = - ]; then
    etape "minuterie de l'auditeur (#5863) : le code installé ne la connaît pas, contrôle après l'installation"
  else
    # #6643 : l'unité de N lance `ameesh auditor tick`, que le CLI d'un retour
    # arrière (N-1) ne connaît pas et juge donc périmée. Le retour repose la
    # minuterie avec le CLI INSTALLÉ avant de la contrôler : l'unité de N
    # laisse alors place à celle de N-1, et le contrôle est vert.
    rc=0
    tick_auditeur=$(python_agents -c 'from ameesh import role_timers as r
print(getattr(r, "AUDITOR_TICK", "") or "-")') || rc=$?
    # #11707 : N retire le passage horaire (ameesh-auditeur-court) au profit
    # du relevé du lundi ; un retour vers N-1 doit reposer l'unité horaire,
    # et une montée retirer la précédente. La repose par le CLI INSTALLÉ est
    # donc faite à chaque contrôle (idempotente), plus seulement avant #6643.
    if [ "$rc" != 0 ] || [ -z "$tick_auditeur" ]; then
      echo "minuterie de l'auditeur : passe déterministe du venv installé illisible (rc $rc)" >&2
      echec=1
    else
      etape "minuterie de l'auditeur : repose avec le CLI installé (#6643, #11707)"
      ameesh_agents role timers --role auditeur --install || echec=1
    fi
    ameesh_agents role timers --role auditeur --check || echec=1
  fi
  [ "$echec" = 0 ] || { echo "contrôles en échec" >&2; return 1; }
  echo "contrôles verts"
}

timers_agents() {
  # #3327 : installe les minuteries mécaniques de la veille GitHub sur cet
  # hôte s'il est candidat du rôle élu. `role timers` refuse explicitement les
  # passes qui dépendent de `github.projects` quand la clé locale manque.
  etape "minuteries de rôle (EP5) sur $HOTE_AGENTS"
  # #3311 × #3327 : même environnement que le service (DSN, canon, github).
  ameesh_agents role timers --install
  # #5863 : les minuteries de l'auditeur, sous son bail élu ; #11707 : le
  # relevé du lundi remplace le passage horaire, retiré à la pose. Sans rôle
  # auditeur : rien.
  ameesh_agents role timers --role auditeur --install
}

canon_executant_agents() {
  # #8109 : l'épingle `canon_ref` de l'exécutant de staging est déplacée au
  # déploiement, sur la tête du canon que les agents de CET hôte viennent de
  # lire ; un refus (check rouge, divergence, compte absent) est rendu et
  # laissé au témoin `staging_canon_stale`, jamais une panne de l'hôte. Le
  # helper passe par l'entrée standard (`python3 -`) : rien n'est posé dans
  # l'arbre du compte ameesh, et root ne lit aucun secret.
  # stdout ne porte que le JSON du helper (staging.sh le lit) : l'en-tête
  # humain part sur stderr.
  printf '\n== %s (#8109) sur %s\n' "épingle canon de l'exécutant" "$HOTE_AGENTS" >&2
  ENTREE_STDIN=1 ssh_agents "python3 -" < "$ICI/canon-executant.py"
}

installer_sentinelle_agents() {
  # #8062 : la sentinelle des identifiants (`ameesh accounts check`, L226a)
  # est une unité d'hôte, pas un rôle : la mise à jour la pose et l'active.
  # Unités réécrites et `enable --now` rejouable = idempotent ; un échec ne
  # défait pas le code déjà installé, il se rejoue par « installer ».
  local court=$1
  etape "minuterie des identifiants (#8062) sur $HOTE_AGENTS"
  utilisateur_agents bash -c "set -euo pipefail
    S=/home/ameesh/.local/share/ameesh/src-$court
    U=/home/ameesh/.config/systemd/user
    install -d -m 0755 \"\$U\"
    install -m 0644 \"\$S/deploy/systemd/ameesh-credentials.service\" \\
                    \"\$S/deploy/systemd/ameesh-credentials.timer\" \"\$U/\"
    systemctl --user daemon-reload
    systemctl --user enable --now ameesh-credentials.timer" \
    || { echo "minuterie des identifiants non posée sur $HOTE_AGENTS" >&2; return 1; }
}

installer_reconciliation_agents() {
  # #10438 : le passage automatique de réconciliation des lots de pose est une
  # unité d'hôte requise (§14), jamais dépendante d'un serveur reportable. Il
  # lit la sonde V3 et reste en observation tant que le bloc `deployed` n'est
  # pas au canon appliqué (activation après déploiement du lecteur).
  local court=$1
  etape "minuterie de réconciliation des composants (#10438) sur $HOTE_AGENTS"
  utilisateur_agents bash -c "set -euo pipefail
    S=/home/ameesh/.local/share/ameesh/src-$court
    U=/home/ameesh/.config/systemd/user
    install -d -m 0755 \"\$U\"
    install -m 0644 \"\$S/deploy/systemd/ameesh-staging-components.service\" \\
                    \"\$S/deploy/systemd/ameesh-staging-components.timer\" \"\$U/\"
    systemctl --user daemon-reload
    systemctl --user enable --now ameesh-staging-components.timer" \
    || { echo "minuterie de réconciliation non posée sur $HOTE_AGENTS" >&2; return 1; }
}

installer_agents() {
  local ref=${1:-HEAD} sha court avant complet courant journal
  exiger_identite_agents
  # 0. une installation inachevée (journal de récupération présent) se résout
  # par « retour » : relancer « installer » écraserait la cible de récupération
  # par un SHA dont le premier pip a déjà publié le direct_url.json (#1252 B1).
  journal=$(etat_journal_agents) \
    || { echo "journal de récupération illisible sur $HOTE_AGENTS : installation refusée" >&2; exit 1; }
  case "$journal" in
    absent) ;;
    invalide)
      echo "journal de récupération invalide sur $HOTE_AGENTS : installation refusée (le corriger ou le retirer à la main, puis « $0 agents retour »)" >&2
      exit 1 ;;
    *)
      echo "installation inachevée (journal de récupération : ${journal:0:9}) : lancer d'abord « $0 agents retour », installation refusée" >&2
      exit 1 ;;
  esac
  sha=$(git -C "$DEPOT" rev-parse --verify "$ref^{commit}")
  court=${sha:0:7}
  etape "VM d'agents $HOTE_AGENTS ($AGENTS_SSH) : commit visé ${sha:0:9} ($ref)"
  ssh_agents hostname
  # 1. le commit doit être dans le clone de la VM : origine, sinon paquet du poste
  utilisateur_agents bash -c 'git -C /home/ameesh/.local/share/ameesh/src fetch -q origin' \
    || echo "origine injoignable : paquet du poste"
  if ! utilisateur_agents bash -c "git -C /home/ameesh/.local/share/ameesh/src cat-file -e '$sha^{commit}'" 2>/dev/null; then
    etape "la VM n'a pas ce commit : envoi d'un paquet git"
    paquet_git "$sha" "$AGENTS_SSH"
    utilisateur_agents bash -c "git -C /home/ameesh/.local/share/ameesh/src fetch -q '$PAQUET_DISTANT' refs/mise-a-jour/vm"
    ssh_agents "rm -f '$PAQUET_DISTANT'"
  fi
  # 2. migrations du commit passées sur la base commune du mesh
  etape "migrations de ${sha:0:9} passées sur la base du mesh"
  exiger_migrations_agents "$sha" installer
  # 2 bis. #11363 : plafonner le journal journald sur l'hôte d'agents par le
  # chemin root existant, avant toute mutation du code : un échec laisse le
  # code en place et une relance le rejoue (helper idempotent).
  if ! installer_journald_agents; then
    echo "plafond journald non pose sur $HOTE_AGENTS : installation refusée avant mutation" >&2
    exit 1
  fi
  # 3. relevé avant : sans sha d'avant, le retour serait impossible
  avant=$(installe_agents) || true
  [[ $avant =~ ^[0-9a-fA-F]{7,40}$ ]] || avant=
  complet=
  if [ -n "$avant" ]; then
    complet=$(utilisateur_agents bash -c "git -C /home/ameesh/.local/share/ameesh/src rev-parse --verify '$avant^{commit}'" 2>/dev/null || true)
  fi
  if [ -z "$complet" ]; then
    courant=$(clone_agents) || true
    [[ $courant =~ ^[0-9a-fA-F]{40}$ ]] && complet=$courant
  fi
  [ -n "$complet" ] || { echo "code d'avant introuvable (direct_url.json, clone) : installation refusée, retour impossible" >&2; exit 1; }
  echo "avant : ${complet:0:9} (installé ${avant:-inconnu}, clone $(clone_agents))"
  # 4. instantané exact du code quitté : le retour s'appuiera dessus
  assurer_instantane_agents "$complet" \
    || { echo "instantané du code quitté indisponible : installation refusée (retour impossible)" >&2; exit 1; }
  # 5. instantané exact de la révision visée : un instantané préexistant altéré
  # fait refuser l'installation, avant toute mutation et sans l'écraser
  assurer_instantane_agents "$sha" \
    || { echo "instantané de ${sha:0:9} indisponible : installation refusée avant toute mutation" >&2; exit 1; }
  # 6. sauvegarde privée 0600 de l'état (env et unités)
  utilisateur_agents bash -c "set -euo pipefail
    umask 077
    T=/home/ameesh/.local/state/ameesh/mise-a-jour
    mkdir -p \"\$T\"
    cp /home/ameesh/.config/ameesh/env \"\$T/env-$court\"
    cp /home/ameesh/.config/systemd/user/ameesh-runner-agent@*.service \"\$T/\" 2>/dev/null || true
    echo \"sauvegarde : \$T/env-$court, unités\""
  # 7. journal de récupération AVANT toute mutation : le SHA du code quitté,
  # même si un pip s'arrête au milieu et si previous-sha est plus ancien.
  ecrire_journal_agents "$complet" "$sha" \
    || { echo "journal de récupération non écrit : installation refusée" >&2; exit 1; }
  echo "journal : « $0 agents retour » ramènera à ${complet:0:9} si l'installation échoue"
  # 8. mutation : clone détaché sur la cible, puis installation depuis son
  # instantané (l'instantané est déjà vérifié ci-dessus).
  if ! utilisateur_agents bash -c "set -euo pipefail
      P=/home/ameesh/.local/share/ameesh
      git -C \"\$P/src\" checkout -q --detach '$sha'
      test \"\$(git -C \"\$P/src\" rev-parse HEAD)\" = '$sha'"; then
    echo "checkout de ${sha:0:9} inachevé : « $0 agents retour » revient à ${complet:0:9}" >&2
    exit 1
  fi
  etape "installation dans le venv (depuis src-$court)"
  if ! reinstaller_agents "$sha" "$complet"; then
    echo "installation inachevée : « $0 agents retour » revient à ${complet:0:9} (journal conservé)" >&2
    exit 1
  fi
  if ! runtime_invite ssh_agents "/home/ameesh/.local/share/ameesh/src-$court"; then
    echo "runtime invité non mis à jour : installation inachevée, journal conservé ; lancer retour" >&2
    exit 1
  fi
  # 9. previous-sha seulement après une installation réussie, et seulement si
  # le code installé change : relancer « installer » sur le SHA déjà en place
  # ne doit pas écraser la cible de retour (sinon « retour » revient sur place,
  # un faux retour — #1252 R2). Sans previous-sha, on n'en invente pas un.
  if [ "$complet" != "$sha" ]; then
    utilisateur_agents bash -c "printf '%s\n' '$complet' > /home/ameesh/.local/share/ameesh/previous-sha"
  else
    echo "code ${sha:0:9} déjà installé : previous-sha inchangé (aucun faux retour)"
  fi
  effacer_journal_agents
  # 10. #3320 : après l'installation du code, retirer l'agent GnuPG inutile.
  # #3195, prérequis de ce lot, garde les worktrees de lots ouverts avant que
  # ce retrait ne débloque le ménage des sorties de build.
  # Idempotent : relancer « installer » rejoue l'étape, sockets déjà masqués.
  if ! masquer_agent_gpg_agents; then
    echo "étape GnuPG en échec : code ${sha:0:9} installé ; la relancer par « $0 agents installer ${sha:0:9} » (idempotente)" >&2
    return 1
  fi
  # #6806 : la garde de demarrage du staging est du code d'hote ; elle est
  # envoyee depuis le poste (comme bascule.py), jamais executee depuis l'arbre
  # du compte ameesh. Un echec ne defait pas le code (previous-sha est deja
  # ecrit) : relancer « installer » est idempotent.
  if ! installer_garde_staging "$sha"; then
    echo "code ${sha:0:9} installe mais garde de staging non posee ; relancer « $0 agents installer ${sha:0:9} » (idempotente)" >&2
    return 1
  fi
  # #8062 : sans la sonde, `credential_health` n'est plus relu et une échéance
  # passe sans alerte ; l'unité est posée par la mise à jour, pas à la main.
  if ! installer_sentinelle_agents "$court"; then
    echo "code ${sha:0:9} installé mais minuterie des identifiants non posée ; relancer « $0 agents installer ${sha:0:9} » (idempotente)" >&2
    return 1
  fi
  # #10438 : la réconciliation des lots de pose est portée par une VM d'agents
  # requise, pas par le serveur reportable ; rejouable et idempotente.
  if ! installer_reconciliation_agents "$court"; then
    echo "code ${sha:0:9} installé mais minuterie de réconciliation non posée ; relancer « $0 agents installer ${sha:0:9} » (idempotente)" >&2
    return 1
  fi
  echo "installé depuis src-$court (avant $complet). Les exécuteurs tournent encore l'ancien code : « $0 agents redemarrer », puis « $0 agents controler »."
}

retour_agents() {
  local cible court etat complet
  exiger_identite_agents
  etat=$(etat_journal_agents) \
    || { echo "journal de récupération illisible sur $HOTE_AGENTS : retour refusé" >&2; exit 1; }
  case "$etat" in
    absent)
      cible=$(previous_agents) || true
      [ -n "$cible" ] || { echo "previous-sha absent sur $HOTE_AGENTS : aucun retour possible" >&2; exit 1; }
      [[ $cible =~ ^[0-9a-fA-F]{7,40}$ ]] || { echo "previous-sha invalide : $cible" >&2; exit 1; }
      ;;
    invalide)
      echo "journal de récupération invalide sur $HOTE_AGENTS : retour refusé (le corriger ou le retirer à la main)" >&2
      exit 1 ;;
    *)
      cible=$etat
      echo "installation inachevée : retour au code quitté ${cible:0:9} (journal de récupération)" ;;
  esac
  court=${cible:0:7}
  etape "VM d'agents $HOTE_AGENTS ($AGENTS_SSH) : retour au commit ${cible:0:9}"
  # la cible doit exister dans le clone, sinon paquet git du poste
  if ! utilisateur_agents bash -c "git -C /home/ameesh/.local/share/ameesh/src cat-file -e '$cible^{commit}'" 2>/dev/null; then
    git -C "$DEPOT" cat-file -e "$cible^{commit}" 2>/dev/null \
      || { echo "commit $cible absent du dépôt local : retour impossible d'ici" >&2; exit 1; }
    etape "la VM n'a pas ce commit : envoi d'un paquet git"
    paquet_git "$cible" "$AGENTS_SSH"
    utilisateur_agents bash -c "git -C /home/ameesh/.local/share/ameesh/src fetch -q '$PAQUET_DISTANT' refs/mise-a-jour/vm"
    ssh_agents "rm -f '$PAQUET_DISTANT'"
  fi
  complet=$(utilisateur_agents bash -c "git -C /home/ameesh/.local/share/ameesh/src rev-parse --verify '$cible^{commit}'" 2>/dev/null || true)
  [ -n "$complet" ] || { echo "commit $cible illisible dans le clone de la VM : retour refusé" >&2; exit 1; }
  # instantané exact de la cible : créé depuis les objets, ou vérifié s'il
  # existe, avant toute mutation ; un instantané altéré fait refuser le retour.
  assurer_instantane_agents "$complet" \
    || { echo "instantané de ${complet:0:9} indisponible : retour refusé avant toute mutation" >&2; exit 1; }
  if ! utilisateur_agents bash -c "set -euo pipefail
      P=/home/ameesh/.local/share/ameesh
      git -C \"\$P/src\" checkout -q --detach '$complet'
      test \"\$(git -C \"\$P/src\" rev-parse HEAD)\" = '$complet'"; then
    echo "checkout de ${complet:0:9} inachevé : relancer « $0 agents retour »" >&2
    exit 1
  fi
  etape "retour par la bascule, sans pip (venv versionné conservé)"
  if ! envoyer_bascule_agents \
     || ! utilisateur_agents bash -c "set -euo pipefail
        P=/home/ameesh/.local/share/ameesh; V=\$P/venv
        python3 $BASCULE_AGENTS retour --venv \"\$V\"
        \"\$V/bin/python\" -c 'import psycopg, ameesh; print(\"retour\", ameesh.__file__)'"; then
    echo "retour par la bascule inachevé : relancer « $0 agents retour »" >&2
    exit 1
  fi
  # succès : le code installé devient la cible idempotente du retour, et le
  # journal d'une installation inachevée a rempli son rôle.
  runtime_invite ssh_agents "/home/ameesh/.local/share/ameesh/src-$court" || return 1
  utilisateur_agents bash -c "printf '%s\n' '$complet' > /home/ameesh/.local/share/ameesh/previous-sha"
  effacer_journal_agents
  echo "code ${complet:0:9} réinstallé depuis src-$court ; previous-sha = ${complet:0:9} (retour idempotent)."
  redemarrer_agents
  # #8380 : repose les unités de rôle et de veille avec le CLI INSTALLÉ (N-1)
  # avant de les contrôler. Une unité rendue par N (PATH canonique) serait dite
  # périmée par le `check_host` de N-1, qui comparait encore le PATH de
  # l'appelant ; même principe que #6643 pour la minuterie de l'auditeur. Un
  # échec de pose ne retient pas le retour : le contrôle nommera l'écart.
  ameesh_agents role timers --install \
    || echo "retour : pose des minuteries de rôle et de veille en échec (le contrôle nommera l'écart)" >&2
  # #11710 : les boucles résidentes de N ne doivent pas survivre au retour ;
  # le contrôle les arrête aussi de nouveau avant de juger les unités.
  arreter_boucles_residentes_agents \
    || echo "retour : arrêt des boucles résidentes en échec (le contrôle nommera l'écart)" >&2
  controler_agents
}

verifier() {
  local absentes
  etape "serveur"
  ssh_vm "hostname; echo \"code : \$(git -C $SRC rev-parse --short HEAD) ; installé : \$($VENV/bin/pip show ameesh | sed -n 's/^Version: //p')\""
  etape "exécuteurs du serveur"
  for p in $PERSONAS_VM; do
    echo "$p : $(ssh_vm "systemctl is-active ameesh-runner@$p" || true), statut $(statut "$p")"
  done
  etape "migrations du code installé absentes de la base du mesh"
  absentes=$(migrations_absentes HEAD | tr '\n' ' ') || exit 1
  echo "${absentes:-aucune}"
}

installer() {
  local ref=${1:-HEAD} sha
  sha=$(git -C "$DEPOT" rev-parse --verify "$ref^{commit}")
  etape "commit visé : ${sha:0:9} ($ref)"
  ssh_vm "set -e; git -C $SRC rev-parse HEAD > $PRECEDENT; echo \"précédent : \$(cut -c1-9 $PRECEDENT)\"
    git -C $SRC fetch -q origin || echo 'origine injoignable : paquet du poste'"
  if ! ssh_vm "git -C $SRC cat-file -e '$sha^{commit}'" 2>/dev/null; then
    etape "le serveur n'a pas ce commit : envoi d'un paquet git"
    paquet_git "$sha" "root@$VM"
    ssh_vm "set -e; git -C $SRC fetch -q '$PAQUET_DISTANT' refs/mise-a-jour/vm; rm -f '$PAQUET_DISTANT'"
  fi
  # Le venv du serveur sert aussi les commandes des agents (mail send…) : le
  # nouveau code n'y entre qu'une fois la base migrée (10/10, L151)
  etape "migrations de ${sha:0:9} passées sur la base du mesh"
  exiger_migrations "$sha" installer
  etape "préparation isolée puis bascule dans $VENV (#1969)"
  envoyer_bascule_vm
  ssh_vm "set -e
    git -C $SRC checkout -q --detach '$sha'
    test \"\$(git -C $SRC rev-parse HEAD)\" = '$sha'
    python3 $BASCULE_VM preparer --venv $VENV --src $SRC --version ${sha:0:7}
    python3 $BASCULE_VM activer --venv $VENV --version ${sha:0:7} --precedent \$(cut -c1-7 $PRECEDENT)
    rm -f $BASCULE_VM
    $VENV/bin/python -c 'import psycopg, cryptography, ameesh.budget, ameesh.projects; print(\"psycopg\", psycopg.__version__, \"crypto\", cryptography.__version__, \": modules L70 et L62 présents\")'"
  runtime_invite ssh_vm "$SRC"
  # #8062 : la sentinelle des identifiants sur le serveur, en unité système
  # (les personas tournent sous ameesh avec /opt/ameesh/venv). Rejouable :
  # unités réécrites et `enable --now`. Sans elle, une échéance est muette.
  etape "minuterie des identifiants (#8062) sur le serveur"
  ssh_vm "set -e
    install -m 0644 $SRC/deploy/serveur/ameesh-credentials.service \
                    $SRC/deploy/systemd/ameesh-credentials.timer /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now ameesh-credentials.timer"
  # #5559 : le relevé de l'hôte (disque de la base) suit le code installé ;
  # rejouable, sans redémarrage d'exécuteur.
  etape "relevé de l'hôte (ameesh-releve-hote.timer, #5559)"
  ssh_vm "set -e
    install -m 0644 $SRC/deploy/serveur/ameesh-releve-hote.service $SRC/deploy/serveur/ameesh-releve-hote.timer /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now ameesh-releve-hote.timer"
  echo "installé. Les exécuteurs tournent encore l'ancien code : redemarrer, sans tarder."
}

redemarrer() {
  # shellcheck source=bail.sh
  . "$ICI/bail.sh"
  local p st avant ligne heure tenu attendu restantes i rc
  local etat deja_pause detail pause_budget pause_auto pause_etrangere
  local non_verifiees=()
  # #7717 : mêmes catégories qu'en mode agents — pause budgétaire ou
  # opérateur lisible au registre : aucun tour, donc aucun bail à reprendre.
  local pauses_budget=() pauses_operateur=()
  DRAINS_INDISPONIBLES=()
  DRAINS_NON_LEVES=()
  ILLISIBLES_REPORTEES=()
  ILLISIBLES=()
  # le code écrit ses nouvelles colonnes (relevé de l'hôte, tours) : sans
  # elles, l'exécuteur redémarré échouerait
  exiger_migrations "$(ssh_vm "git -C $SRC rev-parse HEAD")" redemarrer
  # R1 B1 : un CLI (ou une base) antérieur à 0458 ne saurait pas lever la
  # pause conditionnelle ; ne jamais poser un drain qu'on ne saurait pas lever.
  if [ "$DRAIN_ATTENTE" -gt 0 ] && ! drain_supporte; then
    echo "drain #2152 indisponible : le CLI de la cible ne connaît pas --expect-reason et --not-after (installer le code #2184/R3 avant de redémarrer) — arrêt prouvé sans drain" >&2
    DRAIN_ATTENTE=0
  fi
  # #2184/N6 : l'acteur d'audit est l'opérateur du poste, pas le compte de la
  # VM. Sans acteur lisible, mieux vaut arrêter sans drain que consigner faux.
  if [ "$DRAIN_ATTENTE" -gt 0 ]; then choisir_operateur_drain; fi
  # shellcheck disable=SC2206
  restantes=($PERSONAS_VM)
  etape "exécuteurs du serveur (${#restantes[@]}), arrêt prouvé avant chaque démarrage"
  # #4358 : boucle indexée, `reporter_illisible` ajoute en fin de liste.
  for ((i = 0; i < ${#restantes[@]}; i++)); do
      p=${restantes[i]}
      signaler_progres "${#restantes[@]}"
      # Ne jamais poser le drain suivant tant que le précédent reste suivi.
      # Le trap réconcilie et rapporte toute pause restante, même sur échec.
      exiger_drain_precedent_leve "$p" || return 1
      preparer_drain "$p" || return 1
      drain_est_indisponible "$p" && continue
      etat=$(etat_agent "$p") \
        || { echo "$p: registry unreadable — nothing restarted" >&2; exit 1; }
      IFS='|' read -r st deja_pause detail pause_budget pause_auto <<<"$etat"
      if [ "$st" = illisible ]; then reporter_illisible "$p"; continue; fi
      if [ "$st" = skip ]; then
        lever_drain_sans_arreter "$p" "placement modifié" || true
        echo "$p : déplacé ou mode non execute ($detail), ignoré"; continue
      fi
      # #7717 : le drain de ce script est levé avant la preuve ; une pause
      # opérateur étrangère, elle, survit au redémarrage. #11285 : une pause
      # #2152 laissée par un vm.sh interrompu est notre drain orphelin, levé
      # conditionnellement et suivi jusqu'à preuve de reprise.
      pause_etrangere=0
      if [ "$deja_pause" = 1 ] && ! drain_motif_de "$p" >/dev/null; then
        if ! drain_orphelin_2152 "$p"; then
          pause_etrangere=1
        fi
      fi
      # #1131 : persona arrêtée par le propriétaire — un déploiement ne la
      # réactive pas.
      # #1633 : son unité encore active est seulement rechargée sur le nouveau
      # code, sans bail ni tour ; une unité déjà arrêtée n'est pas relancée.
      # #2152 : un drain posé par ce script est levé.
      if [ "$st" = stopped ]; then
        lever_drain_sans_arreter "$p" "persona arrêtée" || true
        if ssh_vm "systemctl is-active --quiet ameesh-runner@$p"; then
          ssh_vm "systemctl restart ameesh-runner@$p; sleep 10; systemctl is-active --quiet ameesh-runner@$p" \
            || { echo "$p : unité d'une persona arrêtée, ne redémarre pas — journalctl -u ameesh-runner@$p -n 50" >&2; exit 1; }
          echo "$p : arrêté dans le registre — unité redémarrée pour charger le nouveau code, aucun tour"
        else
          echo "$p : arrêté dans le registre — unité déjà arrêtée, rien à recharger"
        fi
        continue
      fi
      # Rattraper un tour commencé après la préparation de cet agent.
      if [ "$st" = running ] && [ "$deja_pause" != 1 ] && [ "$DRAIN_ATTENTE" -gt 0 ]; then
        # #2184/N2 : un refus de pose ne stoppe que cet agent ; les autres
        # agents du balayage continuent, et la sortie du script le signale.
        if ! poser_drain "$p"; then
          drain_marque_indisponible "$p"
          continue
        fi
        etat=$(etat_agent "$p") \
          || { echo "$p: registry unreadable — nothing restarted" >&2; exit 1; }
        IFS='|' read -r st deja_pause detail pause_budget pause_auto <<<"$etat"
        if [ "$st" = illisible ]; then reporter_illisible "$p"; continue; fi
        if [ "$st" = skip ]; then
          lever_drain_sans_arreter "$p" "placement modifié" || true
          echo "$p : déplacé ou mode non execute ($detail), ignoré"; continue
        fi
        if [ "$st" = stopped ]; then
          lever_drain_sans_arreter "$p" "persona arrêtée" || true
          if ssh_vm "systemctl is-active --quiet ameesh-runner@$p"; then
            ssh_vm "systemctl restart ameesh-runner@$p; sleep 10; systemctl is-active --quiet ameesh-runner@$p" \
              || { echo "$p : unité d'une persona arrêtée, ne redémarre pas — journalctl -u ameesh-runner@$p -n 50" >&2; exit 1; }
            echo "$p : arrêté dans le registre — unité redémarrée pour charger le nouveau code, aucun tour"
          else
            echo "$p : arrêté dans le registre — unité déjà arrêtée, rien à recharger"
          fi
          continue
        fi
      fi
      # #502: only a runner that held its lease must take it again (bail.sh)
      rc=0; ligne=$(lire_bail "$p") || rc=$?
      if [ "$rc" = 3 ]; then reporter_illisible "$p"; continue; fi
      [ "$rc" = 0 ] && heure=$(heure_base) && attendu=$(proprietaire_de "$p") \
        || { echo "$p: registry, database clock or ExecStart unreadable — nothing restarted" >&2; exit 1; }
      avant=$(bail_epoque <<<"$ligne")
      tenu=0
      bail_valide -1 "$attendu" "$heure" <<<"$ligne" && tenu=1
      # #1152 : arrêt PROUVÉ (SIGTERM, drainage) avant le démarrage ; plus
      # d'attente d'un créneau « idle » (starvation impl07, #1152/R1) — le
      # statut `running` n'empêche plus l'arrêt, il draine.
      redemarrer_hors_tour "ameesh-runner@$p" && sleep 10 \
        && unite_systemctl "ameesh-runner@$p" is-active --quiet \
        || { echo "$p : ne redémarre pas — journalctl -u ameesh-runner@$p -n 50 ; puis « $0 retour »" >&2; exit 1; }
      # #2152 : l'unité tourne sur le nouveau code — la pause du drain est
      # levée ici, avant la preuve de reprise du bail.
      lever_drain_sans_arreter "$p" "redémarrage hors tour" || true
      # #7717 : une pause budget ou opérateur interdit tout tour : le bail
      # n'est pas à reprendre, le redémarrage n'échoue pas pour autant.
      # #9573 : le sommeil automatique du découpage est un état sain, pas une
      # pause opérateur : il ne rend pas l'hôte « non vérifié ».
      if [ "$pause_budget" = 1 ]; then
        pauses_budget+=("$p")
        echo "$p : redémarré (était $st) — non vérifiée : pause budget (aucun tour, aucun bail à reprendre)"
        continue
      elif [ "$pause_auto" = sommeil ]; then
        echo "$p : redémarré (était $st) — sommeil automatique (feuille de route épuisée), aucun tour à reprendre"
        continue
      elif [ "$pause_etrangere" = 1 ]; then
        pauses_operateur+=("$p")
        echo "$p : redémarré (était $st) — non vérifiée : pause opérateur (aucun tour, aucun bail à reprendre)"
        continue
      elif [ "$tenu" = 0 ]; then
        echo "WARNING $p: not checked: no lease before the restart, no sign of life"
        non_verifiees+=("$p")
      elif ! attendu=$(proprietaire_de "$p") || ! attendre_bail "$avant" "$attendu" "$p"; then
        echo "$p: active, but did not take its lease again — journalctl -u ameesh-runner@$p -n 50; then « $0 retour »" >&2
        exit 1
      fi
      echo "$p : redémarré (était $st)"
  done
  if [ ${#non_verifiees[@]} -gt 0 ]; then
    etape "WARNING: ${#non_verifiees[@]} persona(s) not checked (no lease before the restart, no sign of life): ${non_verifiees[*]}"
  fi
  if [ ${#pauses_budget[@]} -gt 0 ]; then
    etape "WARNING: ${#pauses_budget[@]} persona(s) non vérifiée(s) : pause budget (aucun tour, aucun bail à reprendre) : ${pauses_budget[*]}"
  fi
  if [ ${#pauses_operateur[@]} -gt 0 ]; then
    etape "WARNING: ${#pauses_operateur[@]} persona(s) non vérifiée(s) : pause opérateur (aucun tour, aucun bail à reprendre) : ${pauses_operateur[*]}"
  fi
  if [ ${#ILLISIBLES[@]} -gt 0 ]; then
    etape "WARNING: ${#ILLISIBLES[@]} persona(s) au registre illisible, laissée(s) en l'état (non concluant) : ${ILLISIBLES[*]}"
  fi
  if [ ${#DRAINS_INDISPONIBLES[@]} -gt 0 ]; then
    etape "ERREUR: drain(s) indisponible(s) : ${DRAINS_INDISPONIBLES[*]} — agents laissés en l'état, balayage poursuivi"
    exit 1
  fi
  drains_non_leves_relus
  if [ ${#DRAINS_NON_LEVES[@]} -gt 0 ]; then
    # #2198/N3, #2498 : drains_non_leves_relus a déjà fait les deux passes du
    # trap (la dernière en final=1) et retiré le trap ; le verdict est définitif.
    etape "ERREUR: drain(s) NON levé(s) : ${DRAINS_NON_LEVES[*]} — lever à la main : ameesh resume <agent> --operator --reason …"
    exit 1
  fi
}

# #3311 : comme preuve_venv_agents, sur le serveur (`ameesh-runner@<p>`,
# ExecStart /opt/ameesh/venv/bin/ameesh). Le helper arrive par stdin.
preuve_venv_vm() {  # persona → 0 si le MainPID vivant exécute le venv installé
  local u=ameesh-runner@$1 pid
  pid=$(ssh_vm "systemctl show -p MainPID --value $u") \
    || { echo "$u : MainPID illisible — venv non prouvé" >&2; return 1; }
  [[ $pid =~ ^[0-9]+$ ]] \
    || { echo "$u : MainPID invalide ($pid) — venv non prouvé" >&2; return 1; }
  if [ ! -r "$ICI/venv-processus.py" ]; then
    echo "venv-processus.py introuvable : $ICI/venv-processus.py" >&2
    return 1
  fi
  ssh_vm "python3 - '$pid' '$VENV' '$u'" < "$ICI/venv-processus.py"
}

controler() {
  local echec=0
  runtime_invite ssh_vm "$SRC" --check || echec=1
  for p in $PERSONAS_VM; do
    etape "$p"
    ssh_vm "systemctl is-active ameesh-runner@$p && journalctl -u ameesh-runner@$p -n 15 --no-pager" || echec=1
    preuve_venv_vm "$p" || echec=1
    "$AMEESH" show "$p" | head -4 || echec=1
  done
  # #3345 : mêmes profils de runner que côté agents, sur le serveur.
  etape "profils de runner contre config.json (#3345)"
  ssh_vm "runuser -l ameesh -c 'ameesh doctor --profiles'" || echec=1
  etape "ameesh doctor sur le serveur"
  ssh_vm "runuser -l ameesh -c 'ameesh doctor' | tail -8" || echec=1
  # #5559 : informatif (canon §3, non concluant) ; host_unsampled le dira
  etape "relevé de l'hôte (#5559)"
  ssh_vm "systemctl is-active ameesh-releve-hote.timer; journalctl -u ameesh-releve-hote -n 2 --no-pager -o cat" \
    || echo "relevé de l'hôte : minuteur inactif ou illisible (non bloquant)" >&2
  [ "$echec" = 0 ] || { echo "contrôles en échec" >&2; exit 1; }
  echo; echo "contrôles verts"
}

retour() {
  etape "retour au commit d'avant, par la bascule (sans pip)"
  envoyer_bascule_vm
  ssh_vm "set -e; test -s $PRECEDENT
    python3 $BASCULE_VM retour --venv $VENV
    rm -f $BASCULE_VM
    git -C $SRC checkout -q --detach \"\$(cat $PRECEDENT)\"
    echo \"code : \$(git -C $SRC rev-parse --short HEAD)\""
  runtime_invite ssh_vm "$SRC"
  echo "base inchangée : les migrations passées avant l'installation sont additives, l'ancien code les ignore"
  redemarrer
}

if [ "$MODE" = agents ]; then
  case "$ACTION" in
    redemarrer) redemarrer_agents ;;
    verifier)
      if [ "${FENETRE_NON_ADDITIVE:-0}" = 1 ]; then verifier_fenetre_agents
      else controler_agents; fi ;;
    controler) controler_agents ;;
    retour-recent) retour_recent_agents ;;
    installer) installer_agents "${2:-HEAD}" ;;
    timers) timers_agents ;;
    canon-executant) canon_executant_agents ;;
    unites-desactivees) unites_desactivees ;;
    retour) retour_agents ;;
  esac
  exit
fi

case "${1:-}" in
  verifier) verifier ;;
  installer) installer "${2:-HEAD}" ;;
  redemarrer) redemarrer ;;
  controler) controler ;;
  retour) retour ;;
  *) sed -n '4,28p' "$0" >&2; exit 2 ;;
esac
