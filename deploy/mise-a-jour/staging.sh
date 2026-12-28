#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
#
# Mise a jour « staging » du mesh ameesh : les quatre VM d'abord, le poste en
# dernier s'il est en ligne, sante bornee par hote, retour automatique, traces
# JSONL et attestation « staging actif » vers le rapporteur (#1323).
# Procedure : docs/DEPLOIEMENT-HOTE-AGENTS.md, « Sequence staging ».
#
#   deploy/mise-a-jour/staging.sh [--a-blanc] [--hotes "nom …"]
#                                [--lots "n …"] [--rapporteurs "agent …"]
#                                [--sans-sauvegarde] [--sans-sonde]
#                                [--sans-poste] [--absent nom=raison]
#                                [--sans-retour[=ROLLBACK]] [REF]
#   deploy/mise-a-jour/staging.sh --retour-sur-arret FICHIER [REF]
#   deploy/mise-a-jour/staging.sh --reveil HOTE [REF]
#
# --retour-sur-arret : etape interne (#5450), lancee par le superviseur qui a
# arrete une sequence (staging_executor.tick ou run_staging). FICHIER est
# l'etat ecrit par le piege TERM (hote, etape, previous-sha, outil, journal) ;
# elle rejoue `retour` puis `controler` sur cet hote, hors du groupe tue,
# trace le resultat et, en echec, remet la marche manuelle au pilote.
#
# --reveil HOTE : etape interne (#10501), lancee par l'executeur de staging
# quand une VM d'agents `burst` reportee dans l'attestation active se reveille
# sur une version en retard. Un seul hote (agents, dans HOTES_STAGING),
# incompatible avec --hotes : ni sauvegarde, ni migration, ni autre hote ;
# installer, redemarrer, timers, controles, controler, sante, puis trace finale
# `actif ok <sha>` apres relecture du checkout et du venv vivant. La sequence
# est partielle par construction : aucune attestation n'est ecrite ici.
#
# REF : commit, branche ou etiquette du depot (defaut : HEAD). Il doit etre un
# ancetre de origin/main, sauf HORS_MAIN=1 (BRANCHE_MAIN pour viser une autre
# branche).
#
# La sequence est lancable depuis le poste ou depuis une VM (bureau-goal,
# VM d'agents). Le poste ne se met a jour qu'en local (poste.sh, unites
# systemd du poste) : executee ailleurs, la sequence le declare ABSENT, saute
# ses etapes (verifier, sauvegarde, migrations, role, installer, redemarrer,
# controler, sante) avec la trace « poste absent, mise a jour a son retour »,
# et n'attend pas son retour. Sur le poste, la sequence complete reste celle
# des cinq hotes (VM d'abord). L'hote local est HOTE_LOCAL s'il est pose,
# sinon AMEESH_HOST, sinon le champ « host » de la configuration ameesh, sinon
# `hostname -s` ; le poser dans BASCULE_ENV sur une VM dont la configuration
# porterait « pc-smichea » evite une fausse detection (#3848). Un serveur du
# mesh sans acces root (manaty-mesh-1, aucun executant, sauvegarde seulement)
# peut etre declare absent de la meme facon avec
# `--absent manaty-mesh-1=raison` : les trois VM d'agents restent requises et
# atteste ; l'attestation le nomme dans `reportes`, sans bloquer la sequence
# (bureau #147558). Une VM d'agents de classe `burst` dont l'adaptateur VM a
# solde l'arret est reportee de meme (#9984, `burst idle-drained`), sans
# bloquer la sequence ; toute autre VM d'agents reste requise.
#
# #10116 : un ko de `verifier` porte dans sa trace la cause relevee par vm.sh
# (`echec_agent` : persona et raison, ou derniere etape), sous forme bornee et
# expurgee. Un hote d'agents dont le retour date de moins de
# STAGING_RETOUR_RECENT_S (900 s) et dont les prises sont rouvertes est
# reessaye avant le ko, par pas de STAGING_PREFLIGHT_PAUSE_S (15 s) dans une
# echeance de STAGING_PREFLIGHT_REESSAI_S (300 s, chaque verifier consomme le
# delai) : ses executeurs peuvent ne pas etre encore relances. Jamais en
# fenetre non additive, ou `verifier` prouve l'arret des executeurs. Un ko
# persistant le dit (« hote revenu a HH:MM, executeurs pas encore rouverts »),
# avec la cause.
#
# #10573 : avant de declarer une VM burst reveillee (revalidation de depart ou
# de fin), la preuve d'arret solde `arrete_burst` est relue
# STAGING_BURST_ESSAIS fois (3 au total, 2 s d'ecart par STAGING_BURST_ECART_S) :
# une panne passagere de la lecture (base ou canon illisible, timeout) ne
# produit ni preuve partielle ni demande de reveil sur une VM eteinte.
#
# Les outils python de la sequence (sonde de courrier, notification, et
# actif.py en fin de sequence) tournent avec le venv du lanceur sur le poste et
# les VM d'agents ; ailleurs (bureau-goal, sans venv ameesh ni route vers la
# base), sur HOTE_OUTILS, une VM d'agents de la sequence (HOTE_MIGRATIONS par
# defaut), par ssh (#3976). Le journal est recopie a actif.py, qui ecrit son
# attestation sur la VM et la depose aussi dans le journal partage du mesh
# (`ameesh_events`, #3981) ; le poste la relit sans ssh.
# Une sonde qui n'a pas pu tourner (outil absent, ssh, base injoignable) ou
# n'a pas conclu (sans-sonde) est non concluante (canon §3) : aucun retour de
# l'hote, la sequence continue et l'attestation porte, pour cet hote, la
# mention « sonde non concluante : <raison> », reportee au staging suivant
# (#4126, decision du pilote ; analogie §12). Seul un negatif la retient.
#
# Sans HOTES_STAGING (cas de bureau-goal, qui n'a qu'un fichier par VM), la
# topologie est composee des bascule-a1.env, bascule-a2.env et bascule-agents-3.env du dossier de
# BASCULE_ENV (AGENTS_SSH + HOTE_AGENTS) et de SERVEUR_SSH (ou VM) pour
# manaty-mesh-1 ; pc-smichea reste absent (poste reporte).
#
# HOTES_STAGING (BASCULE_ENV) : la topologie, une entree « nom=cible » par
# hote, dans cet ordre :
#   ameesh-agents-1=root@10.77.0.3 ameesh-agents-2=root@10.77.0.4 ameesh-agents-3=root@10.77.0.5
#   manaty-mesh-1=root@10.77.0.1 pc-smichea=poste
# Les quatre VM sont requises. pc-smichea=poste est optionnel : omis, il est
# declare absent et la sequence des quatre VM peut attester. « poste » (ou
# « local ») designe le poste, en dernier. Le mode de chaque hote est deduit de
# son nom : manaty-mesh-1 est le serveur du mesh (Postgres, `vm.sh`),
# pc-smichea le poste (`poste.sh`), les autres sont des VM d'agents
# (`vm.sh agents`). VM (BASCULE_ENV) doit etre l'adresse de manaty-mesh-1 ;
# PERSONAS_VM peut etre vide (hote sans executant).
#
# Options lues dans BASCULE_ENV : SONDE_<HOTE> (cible de la sonde de courrier,
# par defaut la premiere persona menee de l'hote ; occupee, elle est attendue
# ATTENTE_CIBLE secondes (300 s), puis remplacee par une persona libre du meme
# hote, #4126), ATTENTE_COURRIER (300 s),
# SOUFFRANCE_COURRIER (900 s), NOTIF_STAGING (mesh-design), DRAIN_ATTENTE
# (vm.sh, 0 = jamais, > 0 = pause immédiate), LOTS_VERIF et RAPPORTEURS_VERIF
# (voir le signal ci-dessous).
#
# --hotes limite la sequence a un sous-ensemble, dans l'ordre canonique. Les
# noms sont normalises : un seul exemplaire par hote, quel que soit le
# separateur (espace, tabulation, nouvelle ligne). Le poste ne peut pas y
# figurer sans les quatre VM : le canon §14 exige des VM saines avant toute
# modification du poste, et un sous-ensemble n'en apporte aucune preuve. Nomme
# alors que le poste est absent, il est ignore (deja reporte) : la selection
# est celle des VM nommees, sans lui.
#
# --sans-poste (ou SANS_POSTE=1 dans BASCULE_ENV) declare le poste absent meme
# si la sequence tourne sur lui : ses etapes sont sautees et tracees, comme
# lorsqu'elle part d'une VM.
#
# --absent nom=raison (repete) declare un hote sans acces reportable :
# manaty-mesh-1 ou pc-smichea. Les trois VM d'agents ne le sont jamais ; chaque
# absence est tracee au commit vise et reprise dans l'attestation.
#
# --sans-retour[=ROLLBACK] (#4616) desactive le retour automatique : apres une
# migration non additive (fenetre de migration, go owner), reinstaller le
# previous-sha sur la base deja migree serait dangereux (l'ancien code lit mal
# le nouvel etat). Un echec d'hote est alors trace (`retour` desactive), la
# sequence s'arrete sur cet hote sans `exec_hote retour`, et le courrier urgent
# au pilote donne la marche manuelle : executeurs arretes, rollback SQL
# d'abord (ROLLBACK, par exemple
# src/ameesh/migrations/rollback/0518_generic_delivery_state.sql), puis retour
# de code de l'hote. L'attestation d'une sequence saine porte la mention
# « retour automatique desactive ». Sans l'option, rien ne change.
# #9909 : l'option declare aussi la fenetre au preflight des VM d'agents :
# executeurs arretes expres, l'ancien code ne lisant plus la base migree,
# `vm.sh agents verifier` prouve leur arret (systemd) au lieu de leur vie ;
# le `controler` d'apres installation reste complet.
#
# --lots / --rapporteurs (ou LOTS_VERIF / RAPPORTEURS_VERIF) : les lots livres
# par ce deploiement et les agents a reveiller quand il est reellement actif.
# En fin de sequence complete et saine, l'attestation « staging actif »
# (deploy/mise-a-jour/actif.py, #1323) est ecrite sous
# ~/.local/state/ameesh/mise-a-jour/actif-<commit>.json et chaque rapporteur
# recoit un courrier unique par commit (hotes, commit relu actif, preuves
# installer/redemarrer/controler/sante). « Complete » = les quatre VM prouvees,
# plus le poste s'il est en ligne ; poste absent, l'attestation porte les quatre
# VM et le champ `reportes` qui nomme le poste et sa mise a jour a son retour.
# Un echec ou un retour n'emet aucun signal de reussite ; un sous-ensemble de
# VM n'atteste rien ; aucun lot n'est clos automatiquement.
#
# La preuve d'activation d'un hote en mode serveur (sans executant, comme
# manaty-mesh-1) est specifique : son `controler` vert et une sonde croisee
# remise a une persona menee d'un AUTRE hote canonique, posterieure a son
# redemarrage — la remise traverse alors sa base (actif.py ; avis R2 B1 #1323).
# Un hote a executants garde la regle locale : une sante `sans-sonde` (personas
# menees toutes occupees ou en pause) n'atteste rien, et une remise croisee n'y
# est pas acceptee ; `auto` sans aucune persona menee rend `sans-objet` (#9946).
# #9946 : quand l'hote est prouve en drainage (draining/returning, prises
# fermees) ou n'a aucune persona menee, aucune remise n'est observable : la
# sonde est `sans-objet` (code 4), tracee `sans-objet`, ni retour ni report au
# staging suivant ; installer/redemarrer/controler restent exiges et prouves,
# et l'attestation porte le motif une fois (`sans_objet`).
#
# Etapes : verifier chaque hote (lecture seule) ; sauvegarder puis migrer REF
# (additif seulement, base partagee) — la sauvegarde est celle du poste ; quand
# il est absent, c'est le dump du serveur seul (ameesh-sauvegarde.service sur
# manaty-mesh-1, gardé sur la VM, sans rapatriement), et les migrations sont
# alors appliquees depuis une VM d'agents (clone de travail DEPOT_VM verifie au
# preflight, snapshot git archive de src, dry-run additif d'abord, puis
# --additive-only), comme le chemin bureau-goal (#3848 ; clone absent, #4050 :
# refus nomme avant toute sauvegarde, sans retour automatique) ; puis, hote par hote
# dans l'ordre ci-dessus : installer, [poste] role, redemarrer, controler,
# sante (unites, baux et doctor par `controler`, puis courrier reellement remis
# par une sonde). Un echec = retour automatique de l'HOTE (previous-sha),
# controle du retour, arret de la sequence et courrier urgent au pilote. Un
# hote deja au commit vise avant la sequence n'a rien a annuler : aucun retour
# n'est lance, car previous-sha (celui de l'installation d'avant) redescendrait
# sous le SHA vise, donc sous le SHA atteste (#6778) ; la trace porte
# `retour`/`sans-objet`, la sequence s'arrete et le pilote est notifie. Rien
# n'est repris apres un echec ; relancer la commande est sur : un hote deja au
# commit vise ne le reinstallle pas (le previous-sha reste le bon).
# Un seul operateur a la fois : un second passage sort en 75 (verrou
# ~/.local/state/ameesh/mise-a-jour/staging.lock) sans rien modifier. Entre
# hotes et voies (executant elu, main, release), le debut exclusif dans le
# journal partage `staging.sequence` sort aussi en 75 (#4885), meme apres
# l'echeance de l'autre sequence ; STAGING_PREVIOUS_RUN=<run> leve ce refus
# pour une sequence dont l'arret est prouve.
#
# Traces : une ligne JSON par evenement (date, hote, etape, verdict, sha,
# precedent, detail) dans ~/.local/state/ameesh/mise-a-jour/staging-<date>.jsonl ;
# `precedent` nomme la version que « retour » reinstalle reellement. Le detail
# de l'etape `sante` est le rapport JSON de sante-courrier.py (hote, commit,
# verdict, message de sonde remis, destinataire, delai) : c'est la preuve
# structuree que actif.py exige (#1323) ; un verdict `sans-sonde` n'en est pas
# une : l'attestation le dit pour cet hote (« sonde non concluante »), sans
# le compter comme prouve (#4126). Un verdict `sans-objet` (#9946) ne prouve
# pas non plus la remise, mais il nomme un etat attendu (drainage, aucune
# persona menee) et n'est pas reporte : actif.py le porte comme tel.
set -euo pipefail
shopt -s inherit_errexit

# #6761 : l'executeur eLu transmet la source de sa config (nom de variable,
# jamais sa valeur) : la sequence garde CE DSN et retire les autres alias.
# Sans source nommee, rien n'est herite, comme avant (poste.sh/vm.sh).
preparer_env_sequence() {
  local source=${AMEESH_SEQUENCE_DSN:-} var
  for var in AMEESH_DSN AGENT_MESH_DSN AMEESH_DATABASE_URL AGENT_MESH_DATABASE_URL; do
    if [ -z "$source" ] || [ "$var" != "$source" ]; then
      unset "$var"
    fi
  done
}
# Jamais la base d'un environnement herite (meme piege que poste.sh/vm.sh).
preparer_env_sequence

BASCULE_ENV=${BASCULE_ENV:-$HOME/.config/ameesh/bascule.env}
[ -r "$BASCULE_ENV" ] || { echo "parametres absents : $BASCULE_ENV" >&2; exit 2; }
# shellcheck disable=SC1090
. "$BASCULE_ENV"

ICI="$(cd "$(dirname "$0")" && pwd)"
DEPOT="$(git -C "$ICI" rev-parse --show-toplevel)"
VM_SH="$ICI/vm.sh"
POSTE_SH="$ICI/poste.sh"
SONDE_PY="$ICI/sante-courrier.py"
ACTIF_PY="$ICI/actif.py"
CONTROLES_PY="$ICI/controles-vm.py"
SUIVI_PY="$DEPOT/src/ameesh/staging_watch.py"
PARTAGE="$HOME/.local/share/ameesh"
VENV="$PARTAGE/venv"
AMEESH="$VENV/bin/ameesh"
TRAVAIL="$HOME/.local/state/ameesh/mise-a-jour"
JOURNAL=${STAGING_JOURNAL:-"$TRAVAIL/staging-$(date +%F).jsonl"}
#: #3981 : etat de l'utilisateur ameesh sur HOTE_OUTILS, ou actif.py tourne
#: quand le lanceur n'a ni venv ni base (bureau-goal). Meme arbre que
#: py_sequence, qui y vise le venv et l'instantane src.
HOME_OUTILS=/home/ameesh
TRAVAIL_OUTILS="$HOME_OUTILS/.local/state/ameesh/mise-a-jour"
#: debut de l'execution (UTC) : fenetre de l'attestation, le journal etant
#: quotidien et pouvant contenir une execution precedente du meme jour.
DEPUIS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
ATTENTE_COURRIER=${ATTENTE_COURRIER:-300}
ATTENTE_CIBLE=${ATTENTE_CIBLE:-300}
#: #10116 : retour recent d'un hote d'agents, reprise du preflight bornee par
#: une echeance (jamais un nombre d'essais : un verifier lent doit consommer
#: le delai). Reglees ici et non dans BASCULE_ENV pour que le staging de test
#: les pose par l'environnement ; le seuil est transmis a vm.sh.
STAGING_RETOUR_RECENT_S=${STAGING_RETOUR_RECENT_S:-900}
STAGING_PREFLIGHT_REESSAI_S=${STAGING_PREFLIGHT_REESSAI_S:-300}
STAGING_PREFLIGHT_PAUSE_S=${STAGING_PREFLIGHT_PAUSE_S:-15}
[[ $STAGING_RETOUR_RECENT_S =~ ^[0-9]+$ ]] && [ "$STAGING_RETOUR_RECENT_S" -gt 0 ] \
  || STAGING_RETOUR_RECENT_S=900
[[ $STAGING_PREFLIGHT_REESSAI_S =~ ^[0-9]+$ ]] \
  || STAGING_PREFLIGHT_REESSAI_S=300
[[ $STAGING_PREFLIGHT_PAUSE_S =~ ^[0-9]+$ ]] && [ "$STAGING_PREFLIGHT_PAUSE_S" -gt 0 ] \
  || STAGING_PREFLIGHT_PAUSE_S=15
#: #10573 : lectures de la preuve d'arret solde avant de declarer une VM burst
#: reveillee, et ecart en secondes entre deux lectures (0 admis pour les bancs).
STAGING_BURST_ESSAIS=${STAGING_BURST_ESSAIS:-3}
STAGING_BURST_ECART_S=${STAGING_BURST_ECART_S:-2}
[[ $STAGING_BURST_ESSAIS =~ ^[1-9][0-9]*$ ]] || STAGING_BURST_ESSAIS=3
[[ $STAGING_BURST_ECART_S =~ ^[0-9]+$ ]] || STAGING_BURST_ECART_S=2
#: hotes dont la sonde n'a pas conclu (#4126) : nommes en fin de sequence
NON_CONCLUANTS=()
#: #9946 : hotes dont la sonde est sans objet (en drainage ou sans persona
#: menee) : classement attendu, ni retour ni report au staging suivant
SANS_OBJET=()
SOUFFRANCE_COURRIER=${SOUFFRANCE_COURRIER:-900}
NOTIF_STAGING=${NOTIF_STAGING:-mesh-design}
#: #9623 : les fichiers root de l'adaptateur VM (/opt/ameesh-vm-adapter) ne
#: sont pas poses par le staging. Une divergence est tracee par hote, puis
#: demandee au bureau qui seul a le geste root ; jamais un `ko` (l'hote reste
#: actif, l'attestation n'est pas retenue).
CONTROLES_VM_DIR=${CONTROLES_VM_DIR:-/opt/ameesh-vm-adapter}
NOTIF_BUREAU=${NOTIF_BUREAU:-bureau}
CONTROLES_VM_RETARD=()
CONTROLES_VM_DETAILS=()
CONTROLES_VM_LOTS=()
CONTROLES_VM_SANTE=()
CONTROLES_VM_SANTE_DETAILS=()
#: #11110 : hotes en retard dont l'outil de rattrapage a repondu (il est pose) ;
#: le geste prescrit est alors l'outil (tag + commit), la repose manuelle en repli.
CONTROLES_VM_CATCHUP=()
TAG_RATTRAPAGE=""
LOTS_VERIF=${LOTS_VERIF:-}
RAPPORTEURS_VERIF=${RAPPORTEURS_VERIF:-}
#: ordre canonique du staging : VM d'abord, poste en dernier
HOTES_AGENTS=(ameesh-agents-1 ameesh-agents-2 ameesh-agents-3)
HOTE_SERVEUR=manaty-mesh-1
ORDRE=("${HOTES_AGENTS[@]}" "$HOTE_SERVEUR" pc-smichea)
#: VM de la sequence complete ; seul le serveur sans acces root est reportable
HOTES_VMS=("${HOTES_AGENTS[@]}" "$HOTE_SERVEUR")
#: #9984 : prefixe exact de la preuve d'arret solde d'une VM d'agents burst.
#: Seul `ameesh host staging-off` l'emet ; tout autre texte laisse l'hote requis.
MARQUEUR_BURST="burst idle-drained"
declare -A DRAINED_RAISON=()
DRAINED_AGENTS=()
#: sans le poste, cette sequence pourra attester les quatre VM (poste reporte)
SANS_POSTE=${SANS_POSTE:-0}
SERVEUR_ABSENT=0
SERVEUR_RAISON=""
POSTE_RAISON_DECLAREE=""
declare -A ABSENT_DECLARE=()
#: dossier des dumps de ameesh-sauvegarde.service sur manaty-mesh-1 (poste.sh)
SAUVEGARDES_VM=${SAUVEGARDES_VM:-/home/ameesh/sauvegardes}
SAUVEGARDES_VM=${SAUVEGARDES_VM%/}
CONFIG_HOTE=${AMEESH_CONFIG:-${AGENT_MESH_CONFIG:-$HOME/.config/ameesh/config.json}}
#: hote qui execute la sequence : le poste (pc-smichea) ne se met a jour qu'en
#: local ; ailleurs, il est absent et sa mise a jour est reportee a son retour.
hote_courant() {
  local hote=""
  if [ -n "${HOTE_LOCAL:-}" ]; then
    printf '%s\n' "$HOTE_LOCAL"
    return 0
  fi
  # les services du poste posent AMEESH_HOST ; la configuration le repete.
  if [ -n "${AMEESH_HOST:-}" ]; then
    printf '%s\n' "${AMEESH_HOST,,}"
    return 0
  fi
  if [ -n "${AGENT_MESH_HOST:-}" ]; then
    printf '%s\n' "${AGENT_MESH_HOST,,}"
    return 0
  fi
  if [ -r "$CONFIG_HOTE" ]; then
    hote=$(python3 -c 'import json, sys
try:
    donnees = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    raise SystemExit(1)
hote = donnees.get("host") if isinstance(donnees, dict) else None
if not isinstance(hote, str) or not hote.strip():
    raise SystemExit(1)
print(hote.strip().lower())' "$CONFIG_HOTE" 2>/dev/null) || hote=""
  fi
  if [ -z "$hote" ]; then
    hote=$(hostname -s 2>/dev/null || hostname)
  fi
  printf '%s\n' "${hote,,}"
}
HOTE_LOCAL=$(hote_courant)
HOTE_LOCAL=${HOTE_LOCAL,,}

A_BLANC=0
SAUVER=1
SONDE=1
HOTES_FILTRE=""
REVEIL_HOTE=""
REF=HEAD
POSITIONNELS=0
#: #4616 : 1 = aucun retour automatique (migration non additive posee)
SANS_RETOUR=0
ROLLBACK_SQL=""
#: #5450 : etat laisse par le piege TERM, rejoue par le superviseur
RETOUR_SUR_ARRET=""
#: #5450 : arret demande par la surveillance de progression (TERM du lanceur)
ARRET_SURVEILLANCE=0
#: #5450 : arret supervise — le superviseur survivant publie l'etat terminal
#: apres quiescence et retour borne ; le EXIT du lanceur ne doit pas le faire
ARRET_SUPERVISE=0
#: #5450 : un echec d'hote est deja en cours de traitement (retour, courrier)
ECHEC_EN_COURS=0

usage() { sed -n '9,29p' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --a-blanc) A_BLANC=1 ;;
    --sans-sauvegarde) SAUVER=0 ;;
    --sans-sonde) SONDE=0 ;;
    --sans-poste) SANS_POSTE=1 ;;
    --sans-retour) SANS_RETOUR=1 ;;
    --sans-retour=*)
      SANS_RETOUR=1
      ROLLBACK_SQL=${1#--sans-retour=}
      [ -n "$ROLLBACK_SQL" ] || { echo "--sans-retour= : rollback vide" >&2; exit 2; }
      ;;
    --retour-sur-arret)
      RETOUR_SUR_ARRET=${2:?--retour-sur-arret attend un fichier d etat}; shift
      ;;
    --absent)
      _absent=${2:?--absent attend NOM=RAISON}
      shift
      ABSENT_DECLARE[${_absent%%=*}]=${_absent#*=}
      ;;
    --hotes) HOTES_FILTRE=${2:?--hotes attend une liste de noms}; shift ;;
    --reveil) REVEIL_HOTE=${2:?--reveil attend un nom d hote}; shift ;;
    --lots) LOTS_VERIF=${2:?--lots attend une liste de lots}; shift ;;
    --rapporteurs) RAPPORTEURS_VERIF=${2:?--rapporteurs attend une liste d agents}; shift ;;
    -h|--aide|--help) usage; exit 0 ;;
    --*) echo "option inconnue : $1" >&2; exit 2 ;;
    *) REF=$1; POSITIONNELS=$((POSITIONNELS + 1)) ;;
  esac
  shift
done
[ "$POSITIONNELS" -le 1 ] || { echo "un seul REF attendu" >&2; exit 2; }
for _nom in "${!ABSENT_DECLARE[@]}"; do
  _raison=${ABSENT_DECLARE[$_nom]}
  [ -n "$_raison" ] || { echo "--absent : raison vide pour « $_nom »" >&2; exit 2; }
  case "$_nom" in
    manaty-mesh-1) SERVEUR_ABSENT=1; SERVEUR_RAISON=$_raison ;;
    pc-smichea) SANS_POSTE=1; POSTE_RAISON_DECLAREE=$_raison ;;
    *) echo "--absent : hôte non reportable « $_nom » (seuls manaty-mesh-1 et pc-smichea)" >&2; exit 2 ;;
  esac
done

# Liste normalisee (virgule, espace, tabulation, nouvelle ligne) : un seul
# exemplaire par element, ordre d'apparition conserve. Le globbing est
# desactive le temps du decoupage.
normaliser_liste() {  # valeurs…
  local brut=$* item vus=""
  set -f
  for item in $(printf '%s' "$brut" | tr ',;\t\n' '    '); do
    [ -n "$item" ] || continue
    case " $vus " in *" $item "*) continue ;; esac
    vus="$vus $item"
    printf '%s\n' "$item"
  done
  set +f
}
VERIF_LOTS=()
VERIF_RAPPORTEURS=()
while IFS= read -r item; do
  [ -n "$item" ] && VERIF_LOTS+=("$item")
done < <(normaliser_liste "$LOTS_VERIF")
while IFS= read -r item; do
  [ -n "$item" ] && VERIF_RAPPORTEURS+=("$item")
done < <(normaliser_liste "$RAPPORTEURS_VERIF")

etape() { printf '\n== %s\n' "$*"; }
mode_de() {
  case "$1" in
    pc-smichea) echo poste ;;
    manaty-mesh-1) echo serveur ;;
    ameesh-agents-*) echo agents ;;
    *) echo inconnu ;;
  esac
}
# SONDE_<HOTE> : nom d'hote -> nom de variable (majuscules, - et . en _)
var_sonde_de() { printf 'SONDE_%s\n' "$(printf '%s' "$1" | tr 'a-z.-' 'A-Z__')"; }

# --- topologie ------------------------------------------------------------
declare -A CIBLE=()
declare -A FICHIER_HOTE=()
declare -A CHOISI=()   #: selection normalisee de --hotes (un nom = une entree)
#: #6778 : 1 = hote deja au commit vise avant la sequence (installation
#: ignoree) ; un retour previous-sha le ferait redescendre sous le SHA atteste.
declare -A DEJA_A_CIBLE=()
POSTE_ABSENT=0
POSTE_RAISON=""
HOTES=()
TOPOLOGIE_COMPOSEE=0
if [ -z "${HOTES_STAGING:-}" ]; then
  # #3848 : le bureau VM n'a qu'un fichier par VM d'agents (bascule-a1/a2.env et bascule-agents-3.env).
  # Composer la topologie depuis ces trois fichiers ; manaty-mesh-1 vient de
  # SERVEUR_SSH (ou VM), pc-smichea reste absent (poste reporte).
  DIR_BASCULE=$(dirname "$BASCULE_ENV")
  compose=()
  for f in "$DIR_BASCULE/bascule-a1.env" "$DIR_BASCULE/bascule-a2.env" "$DIR_BASCULE/bascule-agents-3.env"; do
    [ -r "$f" ] || continue
    entree=$(
      # shellcheck disable=SC1090
      . "$f" >/dev/null 2>&1 || exit 1
      [ -n "${HOTE_AGENTS:-}" ] && [ -n "${AGENTS_SSH:-}" ] || exit 1
      printf '%s=%s' "$HOTE_AGENTS" "$AGENTS_SSH"
    ) || entree=""
    [ -n "$entree" ] && compose+=("$entree")
  done
  if [ ${#compose[@]} -ge ${#HOTES_AGENTS[@]} ]; then
    SERVEUR_SSH=${SERVEUR_SSH:-${VM:+root@$VM}}
    if [ -z "$SERVEUR_SSH" ]; then
      echo "HOTES_STAGING absent de $BASCULE_ENV ; topologie composee depuis $DIR_BASCULE/bascule-a{1,2}.env et bascule-agents-3.env," >&2
      echo "mais manaty-mesh-1 manque : poser SERVEUR_SSH=root@10.77.0.1 (ou VM=10.77.0.1) dans l'environnement ou BASCULE_ENV" >&2
      exit 2
    fi
    HOTES_STAGING="${compose[*]} manaty-mesh-1=$SERVEUR_SSH"
    TOPOLOGIE_COMPOSEE=1
    echo "topologie staging composee depuis $DIR_BASCULE/bascule-a{1,2}.env et bascule-agents-3.env : $HOTES_STAGING" >&2
  else
    echo "HOTES_STAGING absent de $BASCULE_ENV : declarer les quatre VM (pc-smichea=poste en option)" >&2
    echo "  ou poser $DIR_BASCULE/bascule-a1.env, bascule-a2.env et bascule-agents-3.env (AGENTS_SSH, HOTE_AGENTS) et SERVEUR_SSH" >&2
    echo "  HOTES_STAGING=\"ameesh-agents-1=root@… ameesh-agents-2=root@… ameesh-agents-3=root@… manaty-mesh-1=root@… pc-smichea=poste\"" >&2
    exit 2
  fi
fi
for entree in $HOTES_STAGING; do
  nom=${entree%%=*}
  cible=${entree#*=}
  if [ "$entree" = "$nom" ] || [ -z "$nom" ] || [ -z "$cible" ]; then
    echo "HOTES_STAGING : entree invalide « $entree » (nom=cible attendu)" >&2; exit 2
  fi
  [ "$(mode_de "$nom")" != inconnu ] \
    || { echo "HOTES_STAGING : hote inconnu « $nom » (connus : ${ORDRE[*]})" >&2; exit 2; }
  [ -z "${CIBLE[$nom]:-}" ] \
    || { echo "HOTES_STAGING : hote « $nom » declare deux fois" >&2; exit 2; }
  if [ "$(mode_de "$nom")" = poste ]; then
    case "$cible" in poste|local) ;; *) echo "HOTES_STAGING : $nom doit viser « poste » (local)" >&2; exit 2 ;; esac
  else
    [[ $cible =~ ^[a-zA-Z0-9_.@:-]+$ && $cible != -* ]] \
      || { echo "HOTES_STAGING : cible SSH invalide pour $nom" >&2; exit 2; }
  fi
  CIBLE[$nom]=$cible
done
# Les quatre VM sont requises : sans elles, aucune sequence n'apporte de preuve.
for nom in "${HOTES_VMS[@]}"; do
  [ -n "${CIBLE[$nom]:-}" ] \
    || { echo "HOTES_STAGING : les quatre VM sont requises (${HOTES_VMS[*]})" >&2; exit 2; }
done

# --- poste : present ou absent --------------------------------------------
# Le poste ne se met a jour qu'en local : poste.sh et ses unites systemd ne
# s'executent que sur lui. Depuis une VM, il est declare absent, ses etapes
# sont sautees et sa mise a jour reportee a son retour (canon §14) ; il ne
# retient ni le staging ni les lots. Sur le poste, la sequence complete reste
# celle des cinq hotes, VM d'abord.
if [ -n "${CIBLE[pc-smichea]:-}" ]; then
  if [ "$HOTE_LOCAL" = pc-smichea ] && [ "$SANS_POSTE" != 1 ]; then
    :
  else
    POSTE_ABSENT=1
    if [ -n "$POSTE_RAISON_DECLAREE" ]; then
      POSTE_RAISON=$POSTE_RAISON_DECLAREE
    elif [ "$HOTE_LOCAL" = pc-smichea ]; then
      POSTE_RAISON="poste declare absent par l'operateur : mise a jour a son retour, jamais en dessous"
    else
      POSTE_RAISON="poste absent (sequence lancee depuis $HOTE_LOCAL) : mise a jour a son retour, jamais en dessous"
    fi
  fi
else
  if [ "$HOTE_LOCAL" = pc-smichea ] && [ "$SANS_POSTE" != 1 ]; then
    echo "HOTES_STAGING sans pc-smichea alors que la sequence tourne sur le poste ($HOTE_LOCAL) : ajouter pc-smichea=poste, ou lancer depuis une VM (--sans-poste pour le declarer absent)" >&2
    exit 2
  fi
  POSTE_ABSENT=1
  if [ -n "$POSTE_RAISON_DECLAREE" ]; then
    POSTE_RAISON=$POSTE_RAISON_DECLAREE
  else
    POSTE_RAISON="poste absent de la topologie (sequence lancee depuis $HOTE_LOCAL) : mise a jour a son retour, jamais en dessous"
  fi
fi

# VM sert aussi a poste.sh (migrations, sauvegarde) : la topologie et VM
# doivent dire la meme chose. La topologie composee pose VM depuis SERVEUR_SSH.
# Verifie avant toute lecture de base (#9984) : un refus ne doit rien appeler.
ADRESSE_MESH=${CIBLE[manaty-mesh-1]#*@}
if [ "$TOPOLOGIE_COMPOSEE" = 1 ] && [ -z "${VM:-}" ]; then
  VM=$ADRESSE_MESH
fi
if [ "${VM:-}" != "$ADRESSE_MESH" ]; then
  echo "VM (« ${VM:-absent} ») doit etre l'adresse de manaty-mesh-1 (« $ADRESSE_MESH ») dans $BASCULE_ENV" >&2
  exit 2
fi
PERSONAS_VM_VAL=${PERSONAS_VM:-}

# --- selection ------------------------------------------------------------
if [ -n "$REVEIL_HOTE" ]; then
  [ -z "$HOTES_FILTRE" ] || { echo "--reveil : incompatible avec --hotes" >&2; exit 2; }
  [ -n "${CIBLE[$REVEIL_HOTE]:-}" ] \
    || { echo "--reveil : « $REVEIL_HOTE » n'est pas dans HOTES_STAGING" >&2; exit 2; }
  [ "$(mode_de "$REVEIL_HOTE")" = agents ] \
    || { echo "--reveil : « $REVEIL_HOTE » doit etre une VM d'agents" >&2; exit 2; }
  HOTES_FILTRE=$REVEIL_HOTE
fi
if [ -n "$HOTES_FILTRE" ]; then
  # Selection normalisee : un nom connu compte une seule fois, quel que soit
  # le separateur (espace, tabulation, nouvelle ligne) ; le globbing est
  # desactive pour que chaque mot soit compare tel quel. « pc-smichea » repete
  # quatre fois ne peut donc plus tenir lieu des quatre VM (avis R1 B4).
  set -f
  for choisi in $HOTES_FILTRE; do
    [ -n "${CIBLE[$choisi]:-}" ] \
      || { echo "--hotes : « $choisi » n'est pas dans HOTES_STAGING" >&2; exit 2; }
    CHOISI[$choisi]=1
  done
  set +f
  # Poste absent : nomme, il est ignore (deja reporte), et le controle §14
  # ci-dessous ne porte que sur un poste reellement mis a jour (relecture dev1).
  if [ "$POSTE_ABSENT" = 1 ] && [ -n "${CHOISI[pc-smichea]:-}" ]; then
    unset 'CHOISI[pc-smichea]'
    echo "--hotes : pc-smichea ignore (poste absent, deja reporte)" >&2
  fi
else
  for nom in "${HOTES_VMS[@]}"; do CHOISI[$nom]=1; done
  [ "$POSTE_ABSENT" = 1 ] || CHOISI[pc-smichea]=1
fi
# canon §14 : le poste ne se met a jour qu'apres des VM saines. Le controle
# porte sur la selection normalisee, jamais sur la chaine brute : le case
# sur espaces litteraux etait contourne par tabulation, nouvelle ligne et
# doublons (avis R1 B4).
if [ -n "${CHOISI[pc-smichea]:-}" ]; then
  for nom in "${HOTES_AGENTS[@]}"; do
    [ -n "${CHOISI[$nom]:-}" ] \
      || { echo "--hotes : pc-smichea ne se met a jour que dans la sequence complete des cinq hotes (canon §14 : VM saines d'abord)" >&2; exit 2; }
  done
  if [ "$SERVEUR_ABSENT" != 1 ]; then
    [ -n "${CHOISI[manaty-mesh-1]:-}" ] \
      || { echo "--hotes : pc-smichea ne se met a jour que dans la sequence complete des cinq hotes (canon §14 : VM saines d'abord)" >&2; exit 2; }
  fi
fi
HOTES=()
for nom in "${ORDRE[@]}"; do
  [ -n "${CHOISI[$nom]:-}" ] || continue
  if [ "$nom" = manaty-mesh-1 ] && [ "$SERVEUR_ABSENT" = 1 ]; then continue; fi
  HOTES+=("$nom")
done
[ ${#HOTES[@]} -gt 0 ] || { echo "--hotes : liste vide" >&2; exit 2; }
# Complete = les quatre VM, plus le poste s'il est en ligne. Un poste absent ne
# rend pas la sequence partielle : son absence est prouvee par la trace et
# l'attestation le nomme dans `reportes`.
SEQUENCE_COMPLETE=1
for nom in "${HOTES_AGENTS[@]}"; do
  case " ${HOTES[*]} " in *" $nom "*) ;; *) SEQUENCE_COMPLETE=0 ;; esac
done
if [ "$SERVEUR_ABSENT" = 0 ]; then
  case " ${HOTES[*]} " in *" $HOTE_SERVEUR "*) ;; *) SEQUENCE_COMPLETE=0 ;; esac
fi
if [ "$POSTE_ABSENT" = 0 ]; then
  case " ${HOTES[*]} " in *" pc-smichea "*) ;; *) SEQUENCE_COMPLETE=0 ;; esac
fi
# #10501 : un reveil ne publie jamais d'attestation lui-meme (la preuve
# complete l'attestation partagee existante via l'executeur).
if [ -n "$REVEIL_HOTE" ]; then
  SEQUENCE_COMPLETE=0
fi

# --- VM d'agents burst arretees par l'adaptateur VM (#9984) ----------------
# Un arret solde vaut un poste eteint : la VM est REPORTEE, sa mise a jour se
# fera a son reveil, jamais en dessous. #10661 : pour le report initial, une
# requete d'arret pending (`--pending`) vaut aussi report tant que la sequence
# peut encore la solder ; la preuve finale exige un arret solde (sans
# `--pending`). Aucune preuve (canon illisible, base injoignable, requete
# obsolete ou absente, hote baseline) = l'hote reste requis. Le dry-run ne lit
# pas la base et ne touche a rien.
arrete_burst() {  # nom : report initial, 0 si arret solde ou requete pending
  local nom=$1 sortie
  [ "$A_BLANC" = 0 ] || return 1
  [ -x "$VENV/bin/python" ] || return 1
  sortie=$(PYTHONPATH="$DEPOT/src${PYTHONPATH:+:$PYTHONPATH}" \
    timeout 20 "$VENV/bin/python" -m ameesh.host_cli host staging-off "$nom" --pending 2>/dev/null) || return 1
  case "$sortie" in
    "$MARQUEUR_BURST"*) printf '%s\n' "$sortie"; return 0 ;;
  esac
  return 1
}
arrete_burst_solde() {  # nom : preuve finale, 0 seulement si l'arret est solde
  local nom=$1 sortie
  [ "$A_BLANC" = 0 ] || return 1
  [ -x "$VENV/bin/python" ] || return 1
  sortie=$(PYTHONPATH="$DEPOT/src${PYTHONPATH:+:$PYTHONPATH}" \
    timeout 20 "$VENV/bin/python" -m ameesh.host_cli host staging-off "$nom" 2>/dev/null) || return 1
  case "$sortie" in
    "$MARQUEUR_BURST"*) printf '%s\n' "$sortie"; return 0 ;;
  esac
  return 1
}
# #10573 : relit la preuve avant de conclure a sa perte. Une panne passagere
# d'arrete_burst (base ou canon illisible, timeout 20 s) n'est pas un reveil :
# seule une absence persistante de preuve apres STAGING_BURST_ESSAIS lectures
# (espacees de STAGING_BURST_ECART_S) declare l'hote perdu. #10661 : `initial`
# relit le report (pending admis), `final` exige l'arret solde : un pending qui
# persiste jusqu'a l'attestation n'est pas une preuve d'arret.
arrete_burst_relu() {  # nom preuve(initial|final) : 0 et la raison sur stdout
  local nom=$1 preuve=${2:-initial} raison essai
  for ((essai = 1; essai <= STAGING_BURST_ESSAIS; essai++)); do
    if [ "$preuve" = final ]; then
      if raison=$(arrete_burst_solde "$nom"); then
        printf '%s\n' "$raison"
        return 0
      fi
    elif raison=$(arrete_burst "$nom"); then
      printf '%s\n' "$raison"
      return 0
    fi
    if ((essai < STAGING_BURST_ESSAIS)); then
      sleep "$STAGING_BURST_ECART_S"
    fi
  done
  return 1
}
# #9984 B (ameesh-cx2) : la detection precede le verrou et le debut exclusif.
# Revalide chaque VM reportee : un reveil dans l'intervalle laisse la VM
# reportee (raison `burst idle-drained`), jamais tracee `verifier ko` ; la
# preuve reste PARTIELLE et l'hote y reste reporte sans avoir ete verifie ni
# mis a jour (#10564). Chaque lecture est relue avant de declarer la preuve
# perdue (#10573). `initial` accepte le pending du report initial ; `final`
# exige un arret solde (#10661).
DRAINED_PERDUES=()
revalider_reportees() {  # preuve(initial|final)
  local preuve=${1:-initial} nom raison
  DRAINED_PERDUES=()
  for nom in ${DRAINED_AGENTS[@]+"${DRAINED_AGENTS[@]}"}; do
    if raison=$(arrete_burst_relu "$nom" "$preuve"); then
      DRAINED_RAISON[$nom]=$raison
    else
      DRAINED_PERDUES+=("$nom")
      DRAINED_RAISON[$nom]="$MARQUEUR_BURST : arret non solde avant ou pendant la sequence (reveil ou requete pending), hote non verifie ; mise a jour a son retour, jamais en dessous"
    fi
  done
  return 0
}
if [ "$A_BLANC" = 0 ] && [ -z "$REVEIL_HOTE" ]; then
  restauration=()
  for nom in "${HOTES[@]}"; do
    if [ "$(mode_de "$nom")" = agents ] && raison=$(arrete_burst "$nom"); then
      DRAINED_AGENTS+=("$nom")
      DRAINED_RAISON[$nom]=$raison
      continue
    fi
    restauration+=("$nom")
  done
  HOTES=("${restauration[@]}")
  [ ${#HOTES[@]} -gt 0 ] || { echo "sequence vide : toutes les VM demandees sont arretees (\`burst idle-drained\`)" >&2; exit 2; }
  if [ ${#DRAINED_AGENTS[@]} -gt 0 ]; then
    # Une VM burst reportee ne rend pas la sequence partielle : comme le poste
    # absent, elle est prouvee absente et nommee dans `reportes`.
    SEQUENCE_COMPLETE=1
    for nom in "${HOTES_AGENTS[@]}"; do
      case " ${HOTES[*]} " in
        *" $nom "*) ;;
        *) case " ${DRAINED_AGENTS[*]} " in *" $nom "*) ;; *) SEQUENCE_COMPLETE=0 ;; esac ;;
      esac
    done
    if [ "$SERVEUR_ABSENT" = 0 ]; then
      case " ${HOTES[*]} " in *" $HOTE_SERVEUR "*) ;; *) SEQUENCE_COMPLETE=0 ;; esac
    fi
    if [ "$POSTE_ABSENT" = 0 ]; then
      case " ${HOTES[*]} " in *" pc-smichea "*) ;; *) SEQUENCE_COMPLETE=0 ;; esac
    fi
    for nom in "${DRAINED_AGENTS[@]}"; do
      echo "  $nom : arrete ($MARQUEUR_BURST), reporte — mise a jour a son reveil" >&2
    done
  fi
fi

# Hote des migrations quand le poste est absent (#3848), choisi et valide avant
# toute mutation : une VM d'agents de la sequence. #5692 : rejouable quand le
# preflight reporte le poste (base secondaire bloquee) — la sequence continue
# alors sans lui, migrations depuis une VM.
HOTE_MIGRATIONS=${HOTE_MIGRATIONS:-}
choisir_hote_migrations() {
  if [ -z "$HOTE_MIGRATIONS" ]; then
    for nom in ameesh-agents-2 ameesh-agents-1 ameesh-agents-3; do
      case " ${HOTES[*]} " in *" $nom "*) HOTE_MIGRATIONS=$nom; break ;; esac
    done
  fi
  if [ -z "$HOTE_MIGRATIONS" ] || [ "$(mode_de "$HOTE_MIGRATIONS")" != agents ]; then
    echo "HOTE_MIGRATIONS (« ${HOTE_MIGRATIONS:-absent} ») doit etre une VM d'agents de la sequence" >&2
    return 2
  fi
  case " ${HOTES[*]} " in
    *" $HOTE_MIGRATIONS "*) ;;
    *) echo "HOTE_MIGRATIONS (« $HOTE_MIGRATIONS ») n'est pas dans la sequence (${HOTES[*]})" >&2; return 2 ;;
  esac
}
if [ "$POSTE_ABSENT" = 1 ] && [ -z "$REVEIL_HOTE" ]; then
  choisir_hote_migrations || exit $?
fi

# #3976 : les outils python de la sequence (sonde de courrier, notification)
# ont besoin du venv ameesh et d'une route vers la base. Le poste et les VM
# d'agents les ont ; ailleurs (bureau-goal), ils tournent sur HOTE_OUTILS, une
# VM d'agents de la sequence (HOTE_MIGRATIONS par defaut), sous l'utilisateur
# ameesh, avec l'instantane src du commit vise (migrer_depuis_vm).
OUTILS_DISTANTS=0
if [ "$(mode_de "$HOTE_LOCAL")" != poste ] && [ "$(mode_de "$HOTE_LOCAL")" != agents ]; then
  OUTILS_DISTANTS=1
  HOTE_OUTILS=${HOTE_OUTILS:-${HOTE_MIGRATIONS:-$REVEIL_HOTE}}
  if [ -z "$HOTE_OUTILS" ] || [ "$(mode_de "$HOTE_OUTILS")" != agents ]; then
    echo "HOTE_OUTILS (« ${HOTE_OUTILS:-absent} ») doit etre une VM d'agents de la sequence" >&2
    exit 2
  fi
  case " ${HOTES[*]} " in
    *" $HOTE_OUTILS "*) ;;
    *) echo "HOTE_OUTILS (« $HOTE_OUTILS ») n'est pas dans la sequence (${HOTES[*]})" >&2; exit 2 ;;
  esac
fi

# --- cible ----------------------------------------------------------------
SHA=$(git -C "$DEPOT" rev-parse --verify "${REF}^{commit}") \
  || { echo "REF introuvable dans $DEPOT : $REF" >&2; exit 2; }
SHA=${SHA,,}
if [ "${HORS_MAIN:-0}" != 1 ]; then
  BRANCHE=${BRANCHE_MAIN:-origin/main}
  git -C "$DEPOT" merge-base --is-ancestor "$SHA" "$BRANCHE" \
    || { echo "$SHA n'est pas un ancetre de $BRANCHE (HORS_MAIN=1 pour forcer)" >&2; exit 2; }
fi

mkdir -p "$TRAVAIL"; chmod 700 "$TRAVAIL"
mkdir -p "$(dirname "$JOURNAL")"
touch "$JOURNAL"; chmod 600 "$JOURNAL"

# Operateur unique (#2448) : le staging est une sequence d'hotes, jamais deux a
# la fois, qu'il soit lance a la main ou par la release automatique. Le verrou
# tombe avec le processus ; un second passage sort en 75 sans rien modifier
# (un `--a-blanc` reste possible, il ne modifie rien).
if [ "$A_BLANC" != 1 ]; then
  VERROU="$TRAVAIL/staging.lock"
  exec 9>"$VERROU"
  if ! flock -n 9; then
    echo "staging deja en cours (verrou $VERROU) : rien n'est modifie" >&2
    exit 75
  fi
fi

# Un BASCULE_ENV temporaire par hote : vm.sh relit le fichier qu'on lui donne,
# et la topologie doit primer sur d'eventuels AGENTS_SSH/HOTE_AGENTS restes
# dans le fichier prive.
# #10260 : `snap-<sha8>` est l'extraction `git archive` du commit sur une VM
# d'agents (migrations et outils distants de CETTE sequence). Il ne sert plus
# rien apres la sequence. Chaque instantane porte `.ameesh-snapshot` (SHA
# complet, date, identite de la sequence) ; la fin de la sequence y ajoute
# `done=`, et un passage suivant ne retire que les instantanes termines depuis
# plus de 24 h. Preuves exigees avant tout retrait : nom exact `snap-<8 hex>`,
# marqueur dont le SHA complet correspond au nom, aucun `.git`, jamais le SHA
# courant. Creation, usage et purge sont serialises par un verrou `flock` sur
# l'hote (`$snap/.ameesh-snapshots.lock`) : sans lui, une purge pouvait lire
# l'ancien marqueur puis retirer le dossier qu'une autre sequence venait de
# recreer. Sans cela un dossier d'environ 40 Mo restait a chaque release : 161
# dossiers, 5,2 Go mesures sur ameesh-agents-2 le 11/12. Un instantane est
# reproductible depuis son SHA (`git archive`), rien ne se perd.
STAGING_ID="$(hostname 2>/dev/null || echo hote):$$:$(date -u +%s)"
# #10260 : la purge de sortie n'a de sens que si la sequence a cree puis
# utilise un instantane pour muter la base. Sur un arret avant toute
# mutation (preflight refuse, sauvegarde KO), aucun ssh de menage : les
# tests de la sequence comptent ces appels et rien ne doit partir.
SNAP_UTILISE=0
nettoyer_snapshots() {
  [ "$A_BLANC" != 1 ] || return 0
  [ "${SNAP_UTILISE:-0}" = 1 ] || return 0
  local nom cible vus="" snap_q sha_q id_q
  printf -v snap_q '%q' "${SNAP_VM:-/home/ameesh/work}"
  printf -v sha_q '%q' "$SHA"
  printf -v id_q '%q' "$STAGING_ID"
  for nom in "${HOTE_MIGRATIONS:-}" "${HOTE_OUTILS:-}"; do
    [ -n "$nom" ] || continue
    [ "$(mode_de "$nom" 2>/dev/null)" = agents ] || continue
    case " $vus " in *" $nom "*) continue ;; esac
    vus+=" $nom"
    cible=${CIBLE[$nom]:-}
    [ -n "$cible" ] || continue
    ssh -o BatchMode=yes -o ConnectTimeout=10 "$cible" \
      "runuser -u ameesh -- env HOME=/home/ameesh bash -s -- $snap_q $sha_q $id_q" \
      <<'REMOTE' 2>/dev/null || true
set -u
snap=$1
sha=$2
id=$3
[[ $snap = /* ]] || exit 0
[[ $sha =~ ^[0-9a-f]{40}$ ]] || exit 0
[ -d "$snap" ] || exit 0
# #10260 : le meme verrou d'hote que les creations/usage. Il couvre la lecture
# du marqueur ET le rm, sinon une sequence pouvait recreer le dossier entre les
# deux et se le faire retirer.
exec 9>"$snap/.ameesh-snapshots.lock" || exit 0
flock -w 30 9 || exit 0
current="$snap/snap-${sha:0:8}"
# 1) La sequence courante marque son propre instantane comme termine. Le
#    prochain passage ne le retirera qu'apres 24 h ; s'il a ete recree par
#    une autre sequence (autre `sequence=`), on ne le marque pas.
if [ -f "$current/.ameesh-snapshot" ] && [ ! -L "$current/.ameesh-snapshot" ] \
   && [ ! -e "$current/.git" ] && [ ! -L "$current/.git" ] \
   && grep -qx "sha=$sha" "$current/.ameesh-snapshot" \
   && grep -qx "sequence=$id" "$current/.ameesh-snapshot" \
   && ! grep -q '^done=' "$current/.ameesh-snapshot"; then
  printf 'done=%s\n' "$(date -u +%FT%TZ)" >> "$current/.ameesh-snapshot"
fi
# 2) Retirer les instantanes termines depuis plus de 24 h. Aucun balayage au
#    nom seul : le marqueur, le SHA complet et l'absence de `.git` sont exiges,
#    et le SHA courant n'est jamais retire (il peut encore servir au suivant).
for d in "$snap"/snap-*; do
  [ -d "$d" ] && [ ! -L "$d" ] || continue
  [ "$d" = "$current" ] && continue
  name=${d##*/}
  [[ $name =~ ^snap-[0-9a-f]{8}$ ]] || continue
  if [ -e "$d/.git" ] || [ -L "$d/.git" ]; then continue; fi
  marker="$d/.ameesh-snapshot"
  [ -f "$marker" ] && [ ! -L "$marker" ] || continue
  msha=$(sed -n 's/^sha=//p' "$marker" | head -n 1)
  [[ $msha =~ ^[0-9a-f]{40}$ ]] || continue
  [ "${msha:0:8}" = "${name#snap-}" ] || continue
  grep -q '^done=' "$marker" || continue
  [ -n "$(find "$marker" -mmin +1440 -print -quit 2>/dev/null)" ] || continue
  rm -rf -- "$d"
done
REMOTE
  done
}
nettoyer() {
  local rc=$?
  nettoyer_snapshots || true
  if [ "${SUIVI_DEMARRE:-0}" = 1 ]; then
    # EXIT is best effort only. SIGKILL or a dead launcher is detected by
    # the independent alerts pass from the already committed deadline.
    arreter_battement
    if [ "$ARRET_SUPERVISE" = 1 ]; then
      # #5450 : l'arret supervise n'est pas terminal ici. Laisser `running`
      # dans le journal partage tient la garde (staging_watch.in_flight) et
      # le demarrage exclusif refuse toute seconde sequence jusqu'a ce que
      # le superviseur, apres quiescence et retour borne, publie `failed`.
      echo "suivi laisse running : arret et retour confies au superviseur" >&2
    else
      publier_suivi failed || true
    fi
  fi
  rm -f "$SUIVI_COURANTE" "$SUIVI_PROGRES"
  local f
  for f in ${FICHIER_HOTE[@]+"${FICHIER_HOTE[@]}"}; do rm -f "$f"; done
  return "$rc"
}
# #5425 : l'etape en cours (hote, etape, debut) et le progres des runners, lus
# par le battement, qui ne voit pas les variables du lanceur.
SUIVI_COURANTE="$TRAVAIL/staging-$$-etape"
SUIVI_PROGRES="$TRAVAIL/staging-$$-progres"
trap nettoyer EXIT
for nom in "${HOTES[@]}"; do
  f="$TRAVAIL/staging-$$-$nom.env"
  ( umask 077; : > "$f" )
  case "$(mode_de "$nom")" in
    agents) printf 'AGENTS_SSH=%s\nHOTE_AGENTS=%s\n' "${CIBLE[$nom]}" "$nom" > "$f" ;;
    serveur) printf 'VM=%s\nPERSONAS_VM=%s\n' "$ADRESSE_MESH" "$PERSONAS_VM_VAL" > "$f" ;;
    poste) ;;
  esac
  FICHIER_HOTE[$nom]=$f
done

SHA_TRAVE=${SHA:0:9}
PRECEDENT=""
trace() {  # hote etape verdict [detail] [rapport-json]
  # #5425 : une etape close garde son heure de debut dans sa ligne de journal ;
  # le snapshot suivant ne la reconstruit donc plus depuis la fin.
  local debut="" hote_courant="" etape_courante=""
  if [ -r "$SUIVI_COURANTE" ]; then
    IFS=$'\t' read -r hote_courant etape_courante debut _ < "$SUIVI_COURANTE" || debut=""
    if [ "$hote_courant" != "$1" ] || [ "$etape_courante" != "$2" ] \
       || ! [[ "$debut" =~ ^[0-9]+$ ]]; then
      debut=""
    fi
  fi
  python3 - "$JOURNAL" "$1" "$2" "$3" "${4:-}" "$SHA" "$PRECEDENT" "${5:-}" "$debut" <<'PY'
import json, sys, time
(path, hote, etape, verdict, detail, sha, precedent, rapport,
 debut) = sys.argv[1:10]
line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hote": hote, "etape": etape, "verdict": verdict,
        "sha": sha or None, "precedent": precedent or None,
        "detail": detail or None}
if debut:
    line["started"] = float(debut)
# le rapport de sonde reste structure dans la trace, pas seulement en texte
# (#2190) ; `detail` garde sa forme historique, lue par actif.py.
if rapport:
    try:
        objet = json.loads(rapport)
    except ValueError:
        objet = None
    if isinstance(objet, dict):
        line["rapport"] = objet
with open(path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(line, ensure_ascii=False) + "\n")
PY
  if [ "${SUIVI_DEMARRE:-0}" = 1 ]; then
    publier_suivi running || echo "suivi staging indisponible" >&2
  fi
}

# --- gestes par hote ------------------------------------------------------
poste_transitoire() {  # redemarrer|retour
  # #3039 : le tick tourne dans ameesh-release.service. Le dispatcher poste
  # refuse ce cgroup (#2950), y compris pour le retour automatique. Seuls ces
  # gestes quittent le service ; les VM et les controles restent synchrones
  # dans le staging. Aucun repli direct : un echec doit declencher echec_hote.
  local unite="poste-maj-staging-$$-$1" env_args=()
  env_args+=(--setenv=BASCULE_ENV="$BASCULE_ENV")
  [ -n "${AMEESH_CONFIG:-}" ] && env_args+=(--setenv=AMEESH_CONFIG="$AMEESH_CONFIG")
  # #6761 : la source du DSN est transmise par son NOM ; systemd-run en copie
  # la valeur depuis l'environnement du lanceur, jamais sur la ligne de
  # commande ni dans un journal.
  [ -n "${AMEESH_SEQUENCE_DSN:-}" ] && env_args+=(--setenv="$AMEESH_SEQUENCE_DSN")
  systemd-run --user --collect --wait --pipe --unit "$unite" \
    --working-directory "$PWD" "${env_args[@]}" "$POSTE_SH" "$@"
}
exec_hote() {  # nom action [args…]
  local nom=$1; shift
  case "$(mode_de "$nom")" in
    poste)
      case "$1" in
        redemarrer|retour) poste_transitoire "$@" ;;
        *) "$POSTE_SH" "$@" ;;
      esac ;;
    # #9909 : --sans-retour declare la fenetre non additive ; `agents verifier`
    # y prouve l'arret des executeurs au lieu de leur vie (sans base).
    agents) env BASCULE_ENV="${FICHIER_HOTE[$nom]}" STAGING_PROGRES="$SUIVI_PROGRES" \
      STAGING_RETOUR_RECENT_S="$STAGING_RETOUR_RECENT_S" \
      FENETRE_NON_ADDITIVE="$SANS_RETOUR" "$VM_SH" agents "$@" ;;
    serveur) env BASCULE_ENV="${FICHIER_HOTE[$nom]}" STAGING_PROGRES="$SUIVI_PROGRES" "$VM_SH" "$@" ;;
  esac
}
ssh_lire() { ssh -o BatchMode=yes -o ConnectTimeout=10 "$1" "$2"; }
# commit installe sur l'hote, vide si illisible (jamais bloquant : c'est une
# lecture pour la trace et pour eviter de reinstaller le meme commit).
sha_installe() {
  local nom=$1
  case "$(mode_de "$nom")" in
    poste) readlink "$PARTAGE/src-current" 2>/dev/null | sed -n 's/^src-//p' ;;
    agents) ssh_lire "${CIBLE[$nom]}" \
      "runuser -u ameesh -- git -C /home/ameesh/.local/share/ameesh/src rev-parse HEAD" 2>/dev/null ;;
    serveur) ssh_lire "${CIBLE[$nom]}" "git -C /opt/ameesh/src rev-parse HEAD" 2>/dev/null ;;
  esac || true
}
# Code du venv vivant, indépendant du checkout et de l'exécutant staging.
# Une lecture absente ou ambiguë ne prouve aucune divergence.
sha_venv_agents() {
  local nom=$1 brut lien
  case "$(mode_de "$nom")" in
    poste) brut=$(readlink "$PARTAGE/venv-courant" 2>/dev/null) || return 3
      brut=${brut##*/}; brut=${brut#venv-} ;;
    agents) brut=$(ssh_lire "${CIBLE[$nom]}" "runuser -u ameesh -- python3 -c 'import glob,json,os,sys,urllib.parse; p=\"/home/ameesh/.local/share/ameesh/venv-courant\"; paths=glob.glob(p+\"/lib/python*/site-packages/ameesh-*.dist-info/direct_url.json\"); assert os.path.islink(p) and len(paths)==1; url=json.load(open(paths[0])).get(\"url\",\"\"); print(os.path.basename(os.readlink(p)).removeprefix(\"venv-\")+\" \"+urllib.parse.unquote(url).rstrip(\"/\").rsplit(\"/src-\",1)[1])'" 2>/dev/null) || return 3 ;;
    serveur) brut=$(ssh_lire "${CIBLE[$nom]}" 'readlink /opt/ameesh/venv-courant' 2>/dev/null) || return 3
      brut=${brut##*/}; brut=${brut#venv-} ;;
    *) return 3 ;;
  esac
  if [ "$(mode_de "$nom")" = agents ]; then
    lien=${brut%% *}; brut=${brut#* }
    [[ $lien =~ ^[0-9a-fA-F]{7,40}$ ]] || return 3
    [[ $brut =~ ^[0-9a-fA-F]{7,40}$ ]] || return 3
    # Signaler toute divergence, même si seul le nom du lien est incorrect.
    sha_cible "$lien" || brut=$lien
  fi
  [[ $brut =~ ^[0-9a-fA-F]{7,40}$ ]] || return 3
  printf '%s\n' "${brut,,}"
}
sha_cible() { [[ $1 =~ ^[0-9a-fA-F]{7,40}$ ]] && [ "${1,,}" = "${SHA:0:${#1}}" ]; }
precedent_retour() {  # commit que « retour » reinstalle reellement
  local nom=$1
  case "$(mode_de "$nom")" in
    poste) cat "$TRAVAIL/precedent" 2>/dev/null ;;
    agents) ssh_lire "${CIBLE[$nom]}" \
      "runuser -u ameesh -- cat /home/ameesh/.local/share/ameesh/previous-sha" 2>/dev/null ;;
    serveur) ssh_lire "${CIBLE[$nom]}" "cat /opt/ameesh/precedent" 2>/dev/null ;;
  esac || true
}
# Migrations depuis une VM d'agents quand le poste est absent (#3848) : le
# chemin du bureau (snapshot git archive de src, venv courant, PYTHONPATH sur
# l'instantane), dry-run additif d'abord, puis application additive seule.
# La base est commune : un seul hote suffit. Aucun secret ne traverse la
# commande ; le SHA est un commit deja resolu par git.
DEPOT_VM=${DEPOT_VM:-/home/ameesh/work/ameesh-release}
SNAP_VM=${SNAP_VM:-/home/ameesh/work}
# #10116 : cause bornee d'un ko de `verifier` pour la trace. vm.sh nomme
# chaque echec d'executant « persona : raison — journalctl … » (echec_agent) ;
# sans echec_agent, la derniere etape et sa derniere ligne disent ou le
# controle s'est arrete. Le texte est normalise, expurge et borne : il entre
# dans le journal et dans l'alerte terminale (#6761).
resume_preflight() {  # sortie combinee de vm.sh
  printf '%s\n' "$1" | python3 -c '
import re, sys
lignes = [" ".join(l.split()) for l in sys.stdin.read().splitlines()]
lignes = [l for l in lignes if l]
echecs = []
etapes = []
for ligne in lignes:
    m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,63}) : (.+?) — journalctl --user -u ",
                 ligne)
    if m:
        echecs.append("%s : %s" % (m.group(1), m.group(2)))
    elif ligne.startswith("== "):
        etapes.append(ligne[3:].strip())
autres = [l for l in lignes
          if not l.startswith("== ") and l != "contrôles en échec"]
if echecs:
    detail = " ; ".join(echecs[:3])
else:
    detail = "etape %s" % etapes[-1] if etapes else ""
    if autres:
        detail = (detail + " : " if detail else "") + autres[-1]
detail = " ".join(detail.split())
# Memes regles de nettoyage que public_reason (#6761), y compris les
# identifiants portes par un en-tete Authorization.
detail = re.sub(r"\bpostgres(?:ql)?://\S+", "<dsn>", detail, flags=re.I)
detail = re.sub(r"\b(?:bearer|basic)\s+\S+", "<credentials>", detail, flags=re.I)
detail = re.sub(r"(?i)\b(password|passwd|pwd|secret|token|dsn|"
                r"database_url|ameesh_dsn|agent_mesh_dsn)\s*[:=]\s*\S+",
                r"\1=<secret>", detail)
print(detail[:200])
'
}
# #4050 : le clone de travail des migrations doit exister sur l'hote qui les
# applique quand le poste est absent. Un hote neuf n'en a pas : le preflight le
# constate avant sauvegarde, migration et tout arret de runner, nomme le geste
# exact et s'arrete sans retour automatique (rien n'a ete modifie).
verifier_clone_migrations() {  # nom
  local nom=$1 cible=${CIBLE[$1]} depot sortie
  printf -v depot '%q' "$DEPOT_VM"
  if sortie=$(ssh_lire "$cible" \
      "runuser -u ameesh -- git -C $depot rev-parse --verify HEAD && runuser -u ameesh -- git -C $depot remote get-url origin" 2>&1); then
    return 0
  fi
  {
    echo "clone des migrations absent ou illisible sur $nom ($DEPOT_VM)"
    echo "  geste exact (clone complet, jamais --depth/--shallow, canon §7) :"
    printf "    ssh %s 'runuser -u ameesh -- git clone https://github.com/manaty/ameesh.git %s'\n" \
      "$cible" "$DEPOT_VM"
    if [ -n "$sortie" ]; then printf '  lecture : %s\n' "$sortie"; fi
    echo "  rien n'a ete modifie ; aucun retour automatique"
  } >&2
  return 1
}
migrer_depuis_vm() {  # nom sha
  local nom=$1 sha=$2 cible=${CIBLE[$1]} a b c e f
  printf -v a '%q' "$sha"
  printf -v b '%q' "$DEPOT_VM"
  printf -v c '%q' "$SNAP_VM"
  # #9897 : le nom de l'exécutant configuré (ROLE_EXECUTOR dans BASCULE_ENV)
  # traverse le ssh, sinon le rejeu automatique viserait le seul nom par défaut.
  printf -v e '%q' "${ROLE_EXECUTOR:-ameesh_executor}"
  # #10260 : identite de la sequence, ecrite dans le marqueur de l'instantane.
  printf -v f '%q' "$STAGING_ID"
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$cible" \
    "runuser -u ameesh -- env HOME=/home/ameesh bash -s -- $a $b $c $e $f" <<'REMOTE'
set -euo pipefail
R=$1
depot=$2
snap=$3
executor_role=${4:-ameesh_executor}
id=${5:?}
# #10260 : verrou de l'hote pour la creation ET l'usage de l'instantane ; la
# purge prend le meme verrou avant son controle et son rm.
mkdir -p -- "$snap"
exec 9>"$snap/.ameesh-snapshots.lock"
flock -w 30 9 || { echo "verrou des instantanes occupe" >&2; exit 75; }
d="$snap/snap-${R:0:8}"
rm -rf -- "$d"
mkdir -p -- "$d"
git -C "$depot" fetch -q origin
git -C "$depot" archive "$R" src deploy/sql | tar -x -C "$d"
printf 'sha=%s\ncreated=%s\nsequence=%s\n' "$R" "$(date -u +%FT%TZ)" "$id" > "$d/.ameesh-snapshot"
# #10260 : la sequence marque elle-meme son instantane termine en sortant,
# meme si une etape echoue : la purge d'une sequence suivante pourra le
# retirer apres 24 h sans dependre d'un second passage de celle-ci.
marquer_done() {
  [ -f "$d/.ameesh-snapshot" ] && [ ! -L "$d/.ameesh-snapshot" ] || return 0
  grep -q '^done=' "$d/.ameesh-snapshot" && return 0
  printf 'done=%s\n' "$(date -u +%FT%TZ)" >> "$d/.ameesh-snapshot"
}
trap marquer_done EXIT
cd "$d"
# #7368 : contrôle bloquant de la liste réellement en attente (lecture seule),
# puis dry-run additif ; un refus laisse la base intacte et ne relance rien.
PYTHONPATH="$d/src" "$HOME/.local/share/ameesh/venv/bin/python3" -m ameesh.staging_migrations_preflight --repo "$depot" --sha "$R" --project ameesh
PYTHONPATH="$d/src" "$HOME/.local/share/ameesh/venv/bin/python3" -m ameesh migrate --dry-run --additive-only
PYTHONPATH="$d/src" "$HOME/.local/share/ameesh/venv/bin/python3" -m ameesh migrate --additive-only
# #7873 : droits des connexions limitées rejoués sous la même connexion, puis
# audités (_contrat-bureau.sql) ; un refus (code 5) arrête la séquence avant
# toute installation : aucun exécuteur n'est relancé, la version reste la
# précédente (§14). #7982 : même rejeu du contrat du rôle superviseur, sous la
# même connexion (propriétaire des tables), refus = code 6 ; une migration qui
# ajoute une colonne au contrat ne laisse plus le trou jusqu'au retour du poste.
# #7986 : les autres contrats rejouables (superviseur-contenus, approve,
# module-writers, pod-provisioner) passent par droits_roles, même connexion,
# refus = code 7 ; un rôle absent est sauté, sans création ni altération.
# #10345 : un délai client n'est pas un refus de droit. droits_roles rejoue le
# contrat une fois (borne serveur doublée) ; s'il reste non concluant, code 8
# (« audit non concluante : délai ») ; outil ou base indisponible, code 9.
PYTHONPATH="$d/src" "$HOME/.local/share/ameesh/venv/bin/python3" -m ameesh.droits_limites --sql-dir "$d/deploy/sql" || exit 5
PYTHONPATH="$d/src" "$HOME/.local/share/ameesh/venv/bin/python3" -m ameesh.droits_superviseur --sql-dir "$d/deploy/sql" || exit 6
PYTHONPATH="$d/src" AMEESH_EXECUTOR_ROLE="$executor_role" "$HOME/.local/share/ameesh/venv/bin/python3" -m ameesh.droits_roles --sql-dir "$d/deploy/sql" || {
  rc_roles=$?
  case "$rc_roles" in
    1) exit 7 ;;
    3) exit 8 ;;
    *) exit 9 ;;
  esac
}
REMOTE
}
# #5692 : preflight de la base que le chemin sans poste va migrer. Meme
# instantane que `migrer_depuis_vm`, mais dry-run additif seul : une migration
# non additive est constatee AVANT la sauvegarde, pas apres elle. Code 3 (guard
# additif) ou toute autre erreur arrete le preflight, rien n'a ete modifie.
verifier_migrations_vm() {  # nom sha
  local nom=$1 sha=$2 cible=${CIBLE[$1]} a b c f
  printf -v a '%q' "$sha"
  printf -v b '%q' "$DEPOT_VM"
  printf -v c '%q' "$SNAP_VM"
  printf -v f '%q' "$STAGING_ID"
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$cible" \
    "runuser -u ameesh -- env HOME=/home/ameesh bash -s -- $a $b $c $f" <<'REMOTE'
set -euo pipefail
R=$1
depot=$2
snap=$3
id=${4:?}
# #10260 : verrou de l'hote pour la creation ET l'usage de l'instantane.
mkdir -p -- "$snap"
exec 9>"$snap/.ameesh-snapshots.lock"
flock -w 30 9 || { echo "verrou des instantanes occupe" >&2; exit 75; }
d="$snap/snap-${R:0:8}"
rm -rf -- "$d"
mkdir -p -- "$d"
git -C "$depot" fetch -q origin
git -C "$depot" archive "$R" src | tar -x -C "$d"
printf 'sha=%s\ncreated=%s\nsequence=%s\n' "$R" "$(date -u +%FT%TZ)" "$id" > "$d/.ameesh-snapshot"
# #10260 : la sequence marque elle-meme son instantane termine en sortant,
# meme si une etape echoue : la purge d'une sequence suivante pourra le
# retirer apres 24 h sans dependre d'un second passage de celle-ci.
marquer_done() {
  [ -f "$d/.ameesh-snapshot" ] && [ ! -L "$d/.ameesh-snapshot" ] || return 0
  grep -q '^done=' "$d/.ameesh-snapshot" && return 0
  printf 'done=%s\n' "$(date -u +%FT%TZ)" >> "$d/.ameesh-snapshot"
}
trap marquer_done EXIT
cd "$d"
# #7368 : le contrôle juge les migrations réellement en attente sur la base,
# avant la sauvegarde comme avant l'application.
PYTHONPATH="$d/src" "$HOME/.local/share/ameesh/venv/bin/python3" -m ameesh.staging_migrations_preflight --repo "$depot" --sha "$R" --project ameesh
PYTHONPATH="$d/src" "$HOME/.local/share/ameesh/venv/bin/python3" -m ameesh migrate --dry-run --additive-only
REMOTE
}

# Sauvegarde du serveur quand le poste est absent (relecture dev1 #3848) : le
# meme service que poste.sh (ameesh-sauvegarde.service, pg_dump sur la VM),
# dont un nouveau dump est exige ; il reste sur manaty-mesh-1, sans
# rapatriement. Sortie : chemin, taille, SHA-256. Aucun DSN ne traverse la
# commande.
sauvegarde_serveur_vm() {
  printf '%s\n' "$SAUVEGARDES_VM" | timeout --foreground --kill-after=30 9060 ssh -o BatchMode=yes -o ConnectTimeout=10 \
    "${CIBLE[manaty-mesh-1]}" 'set -eu
    IFS= read -r d
    test -d "$d"
    # #5799, même motif que #5787 : $d appartient à ameesh, qui pourrait y
    # remplacer une liste par un lien que la redirection root suivrait :
    # listes dans un dossier privé de root.
    t=$(mktemp -d)
    trap "rm -rf -- \"$t\"" EXIT HUP INT TERM
    before=$t/avant
    after=$t/apres
    find "$d" -maxdepth 1 -type f -name "ameesh-*.dump" -printf "%f %i %s %T@\n" | sort > "$before"
    systemctl start ameesh-sauvegarde.service
    test "$(systemctl show ameesh-sauvegarde.service -p Result --value)" = success
    test "$(systemctl show ameesh-sauvegarde.service -p ExecMainStatus --value)" = 0
    find "$d" -maxdepth 1 -type f -name "ameesh-*.dump" -printf "%f %i %s %T@\n" | sort > "$after"
    new=$(comm -13 "$before" "$after" | tail -1 | cut -d" " -f1)
    if [ -z "$new" ]; then
      echo "ameesh-sauvegarde : aucun nouveau dump dans $d" >&2
      exit 1
    fi
    f="$d/$new"
    test -f "$f"
    printf "%s\n" "$f"
    stat -c %s -- "$f"
    sha256sum -- "$f" | cut -d" " -f1
  '
}
# #3976 : un outil python de la sequence (script, ou « - » pour une source sur
# l'entree standard). En local avec le venv du lanceur ; sinon sur HOTE_OUTILS
# (voir plus haut) : la source part sur l'entree standard de ssh, chaque
# argument est cite pour le shell distant, PYTHONPATH vise l'instantane src du
# commit (absent, python l'ignore et prend le paquet installe). Un outil qui ne
# peut pas tourner (venv absent, ssh en echec : 127, 255…) n'est jamais lu comme
# un verdict sur un hote : voir verdict_sonde.
citer() { printf "'%s'" "${1//\'/\'\\\'\'}"; }
py_sequence() {  # script|- [args…]
  local script=$1 a commande
  shift
  if [ "$OUTILS_DISTANTS" != 1 ]; then
    if [ "$script" = "$SUIVI_PY" ]; then
      PYTHONPATH="$DEPOT/src${PYTHONPATH:+:$PYTHONPATH}" "$VENV/bin/python" -m ameesh.staging_watch "$@"
    else
      "$VENV/bin/python" "$script" "$@"
    fi
    return
  fi
  commande="runuser -u ameesh -- env HOME=/home/ameesh"
  commande+=" PYTHONPATH=$(citer "$SNAP_VM/snap-${SHA:0:8}/src")"
  commande+=" /home/ameesh/.local/share/ameesh/venv/bin/python3 -"
  for a in "$@"; do commande+=" $(citer "$a")"; done
  if [ "$script" = - ]; then
    ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 \
      "${CIBLE[$HOTE_OUTILS]}" "$commande"
  else
    ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 \
      "${CIBLE[$HOTE_OUTILS]}" "$commande" < "$script"
  fi
}
# #3981 : le journal de la sequence reste ecrit par le lanceur ; actif.py qui
# tourne sur HOTE_OUTILS doit le lire la-bas. #5797 : mkdir et ecriture sous
# l'identite ameesh (runuser), 0600, jamais en root ni chown : ce chemin
# appartient au compte d'agents, un lien pose par lui menerait root ailleurs.
copier_journal_outils() {  # source locale distant
  local source=$1 distant=$2
  ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 \
    "${CIBLE[$HOTE_OUTILS]}" \
    "runuser -u ameesh -- sh -c $(citer 'umask 077; mkdir -p -- "$1" && cat > "$2"') sh $(citer "$TRAVAIL_OUTILS") $(citer "$distant")" \
    < "$source"
}
# Verdict d'une sonde de courrier (#3976, canon §3) : « ok » (code 0), « ko »
# (code 1 ET rapport JSON de sante-courrier.py au verdict ko : la sonde a
# tourne et constate un defaut de l'hote), « sans-objet » (code 4 ET rapport
# au verdict sans-objet : hote en drainage ou sans persona menee, aucune
# remise possible ; #9946, classement attendu et non reporte), sinon
# « non-concluant » : outil absent (126, 127), ssh en echec (255), base
# injoignable (verdict non-concluant, code 3), sortie sans rapport. Seul
# « ko » rend l'hote malsain.
verdict_sonde() {  # code sortie
  [ "$1" = 0 ] && { echo ok; return; }
  if [ "$1" = 1 ] && printf '%s\n' "$2" | python3 -c 'import json, sys
lignes = [l for l in sys.stdin.read().splitlines() if l.strip()]
try:
    rapport = json.loads(lignes[-1])
except (IndexError, ValueError):
    raise SystemExit(1)
raise SystemExit(0 if isinstance(rapport, dict) and rapport.get("verdict") == "ko" else 1)'; then
    echo ko
    return
  fi
  if [ "$1" = 4 ] && printf '%s\n' "$2" | python3 -c 'import json, sys
lignes = [l for l in sys.stdin.read().splitlines() if l.strip()]
try:
    rapport = json.loads(lignes[-1])
except (IndexError, ValueError):
    raise SystemExit(1)
sans = rapport.get("sans_objet") if isinstance(rapport, dict) else None
raise SystemExit(0 if (isinstance(rapport, dict)
                       and rapport.get("verdict") == "sans-objet"
                       and isinstance(sans, dict)
                       and str(sans.get("raison") or "").strip()) else 1)'; then
    echo sans-objet
    return
  fi
  echo non-concluant
}
# #7785 : les personas dont l'unité runner est désactivée ou masquée sur
# l'hôte, lues par le script de déploiement de cet hôte (vm.sh agents /
# poste.sh). C'est une preuve d'intention lue dans systemd, pas une supposition
# sur le silence : la santé ne tolère que les noms rendus ici. Une lecture en
# échec laisse la santé stricte (jamais un KO masqué) et se nomme.
unites_desactivees_hote() {  # nom → lignes « --unite-desactivee » et le nom
  local nom=$1 sortie rc=0 ligne
  [ "$(mode_de "$nom")" = serveur ] && return 0
  sortie=$(exec_hote "$nom" unites-desactivees) || rc=$?
  if [ "$rc" != 0 ]; then
    echo "unites desactivees de $nom : lecture non concluante (code $rc), la sante reste stricte" >&2
    return 0
  fi
  while IFS= read -r ligne; do
    [ -n "$ligne" ] || continue
    printf '%s\n' --unite-desactivee "$ligne"
  done <<<"$sortie"
}
sante_hote() {  # nom [jamais] : la preuve (rapport JSON) va dans SANTE_DETAIL
  local nom=$1 sans=${2:-} cible_sonde var sortie rc venv rc_venv=0 args_hote=() args_sonde=() args_unites=()
  SANTE_DETAIL=""
  SANTE_RC=""
  venv=$(sha_venv_agents "$nom") || rc_venv=$?
  if [ "$rc_venv" = 0 ] && ! sha_cible "$venv"; then
      SANTE_DETAIL=$(python3 -c 'import json,sys; print(json.dumps({"hote":sys.argv[1], "sha":sys.argv[2], "verdict":"ko", "pourquoi":"venv vivant %s, attendu %s" % tuple(sys.argv[3:])}))' "$nom" "$SHA" "$venv" "$SHA_TRAVE")
      printf '%s\n' "$SANTE_DETAIL"
      return 1
  fi
  var=$(var_sonde_de "$nom")
  cible_sonde=${!var:-}
  if [ "$(mode_de "$nom")" = poste ]; then
    etape "doctor --harness (harnais servis par le poste)"
    "$AMEESH" doctor --harness || return 1
  fi
  # un hote en mode serveur n'a pas d'executant : sante-courrier.py sonde
  # alors une persona menee d'un autre hote, remise a travers sa base
  # (actif.py, avis R2 B1 #1323).
  if [ "$(mode_de "$nom")" = serveur ]; then
    args_hote=(--serveur)
  fi
  mapfile -t args_unites < <(unites_desactivees_hote "$nom")
  if [ "$SONDE" = 1 ] && [ "$sans" != jamais ]; then
    etape "courrier de $nom (sonde de remise reelle)"
    args_sonde=(--sonde "${cible_sonde:-auto}" --attente "$ATTENTE_COURRIER"
      --attente-cible "$ATTENTE_CIBLE")
  else
    etape "courrier de $nom (lecture seule, sonde desactivee)"
    args_sonde=(--sonde jamais)
  fi
  rc=0
  sortie=$(py_sequence "$SONDE_PY" --hote "$nom" "${args_sonde[@]}" \
    --souffrance "$SOUFFRANCE_COURRIER" --sha "$SHA" --json \
    ${args_hote[@]+"${args_hote[@]}"} \
    ${args_unites[@]+"${args_unites[@]}"}) || rc=$?
  printf '%s\n' "$sortie"
  SANTE_DETAIL=$sortie
  # 3 : la sonde n'a pas pu tourner ou conclure (non concluant), jamais un hote malsain
  # 4 : #9946, sonde sans objet (hote en drainage ou sans persona menee) :
  # attendue, ni echec ni report au staging suivant ; install/control prouves.
  case "$(verdict_sonde "$rc" "$sortie")" in
    ok) if [ "$rc_venv" != 0 ]; then
      SANTE_RC=3
      SANTE_DETAIL=$(python3 -c 'import json,sys; print(json.dumps({"hote":sys.argv[1], "sha":sys.argv[2], "verdict":"non-concluant", "pourquoi":"venv vivant illisible"}))' "$nom" "$SHA")
      return 3
    fi; return 0 ;;
    sans-objet) if [ "$rc_venv" != 0 ]; then
      SANTE_RC=3
      SANTE_DETAIL=$(python3 -c 'import json,sys; print(json.dumps({"hote":sys.argv[1], "sha":sys.argv[2], "verdict":"non-concluant", "pourquoi":"venv vivant illisible"}))' "$nom" "$SHA")
      return 3
    fi; return 4 ;;
    ko) return 1 ;;
    *) SANTE_RC=$rc; return 3 ;;
  esac
}
notifier_a() {  # dest sujet corps [cle idempotente]
  local dest=$1 sujet=$2 corps=$3 cle=${4:-}
  py_sequence - "$dest" "$sujet" "$corps" "$cle" <<'PY' \
    || echo "notification non remise (courrier indisponible)" >&2
import sys
from ameesh import config, db, mail, work
dest, sujet, corps, cle = sys.argv[1:5]
conn = db.connect(config.load())
try:
    mail.send(conn, work.SYSTEM_SENDER, dest, "%s\n\n%s" % (sujet, corps),
              kind="event", payload={"urgent": True, "staging": {"sujet": sujet}},
              idempotency_key=cle or None)
finally:
    conn.close()
PY
}
notifier() {  # sujet corps
  notifier_a "$NOTIF_STAGING" "$1" "$2"
}

# #5450 : etape de retour apres arret, rejouee par le superviseur qui a tue le
# groupe (staging_executor.tick, run_staging). Elle tourne hors de ce groupe,
# bornee par l'appelant ; elle trace le resultat et ne rend la main qu'apres
# « retour ok » + controler, ou apres avoir remis la marche manuelle au pilote.
# Aucun etat de sequence n'est publie ici : la garde reste au superviseur.
if [ -n "$RETOUR_SUR_ARRET" ]; then
  if [ ! -r "$RETOUR_SUR_ARRET" ]; then
    echo "retour apres arret : etat illisible ($RETOUR_SUR_ARRET)" >&2
    exit 2
  fi
  hote_retour="" etape_retour="" precedent_retour="" outil_retour="" journal_etat="" sha_etat=""
  IFS=$'\t' read -r hote_retour etape_retour precedent_retour outil_retour \
    journal_etat sha_etat < "$RETOUR_SUR_ARRET" || true
  if [ -z "$hote_retour" ] || [ -z "$etape_retour" ]; then
    echo "retour apres arret : etat incomplet ($RETOUR_SUR_ARRET)" >&2
    exit 2
  fi
  case " ${HOTES[*]} " in
    *" $hote_retour "*) ;;
    *) echo "retour apres arret : hote $hote_retour hors de la sequence (${HOTES[*]})" >&2; exit 2 ;;
  esac
  if [ -z "$outil_retour" ]; then
    case "$(mode_de "$hote_retour")" in
      poste) outil_retour="poste.sh retour" ;;
      agents) outil_retour="vm.sh agents retour" ;;
      serveur) outil_retour="vm.sh retour" ;;
      *) outil_retour="la remise en version precedente de $hote_retour" ;;
    esac
  fi
  PRECEDENT=$precedent_retour
  journal_etat=${journal_etat:-$JOURNAL}
  # #11285 : une etape `redemarrer` interrompue n'a rien a annuler (le code
  # cible est deja installe et teste par installer) ; elle reprend le
  # redemarrage puis controle, sans retour previous-sha. Le redemarrage est
  # idempotent et leve aussi un drain #2152 laisse par le vm.sh tue.
  if [ "$etape_retour" = redemarrer ]; then
    case "$(mode_de "$hote_retour")" in
      poste) outil_retour="poste.sh redemarrer" ;;
      agents) outil_retour="vm.sh agents redemarrer" ;;
      serveur) outil_retour="vm.sh redemarrer" ;;
      *) outil_retour="le redemarrage de $hote_retour" ;;
    esac
    etape "$hote_retour : reprise du redemarrage apres arret"
    if exec_hote "$hote_retour" redemarrer; then
      trace "$hote_retour" redemarrer ok "reprise du redemarrage apres arret appliquee"
      etape "$hote_retour : controle de la reprise apres arret"
      if exec_hote "$hote_retour" controler; then
        trace "$hote_retour" controler ok "unites et baux verts apres reprise du redemarrage"
        rm -f -- "$RETOUR_SUR_ARRET"
        echo "reprise du redemarrage apres arret effectuee et controlee sur $hote_retour" >&2
        exit 0
      fi
      trace "$hote_retour" controler ko "l'hote ne repond pas apres la reprise du redemarrage"
      detail_retour="La reprise du redemarrage a ete appliquee mais les controles echouent."
    else
      trace "$hote_retour" redemarrer ko "la reprise du redemarrage apres arret a echoue"
      detail_retour="La reprise du redemarrage apres arret a echoue."
    fi
    notifier "staging #5450 : reprise du redemarrage apres arret en ECHEC sur $hote_retour" \
      "Le staging $SHA_TRAVE a ete arrete par la surveillance de progression sur $hote_retour, etape $etape_retour. $detail_retour L'hote peut rester a mi-parcours (redemarrage interrompu, version precedente ${PRECEDENT:-previous-sha} enregistree). Remise manuelle : $outil_retour, puis controler. Trace : $journal_etat"
    rm -f -- "$RETOUR_SUR_ARRET"
    echo "reprise du redemarrage apres arret en echec sur $hote_retour (marche manuelle remise au pilote)" >&2
    exit 1
  fi
  etape "$hote_retour : retour automatique apres arret (previous-sha ${PRECEDENT:-previous-sha})"
  if exec_hote "$hote_retour" retour; then
    trace "$hote_retour" retour ok "retour automatique apres arret applique"
    etape "$hote_retour : controle du retour apres arret"
    if exec_hote "$hote_retour" controler; then
      trace "$hote_retour" controle-retour ok "unites et baux verts apres retour"
      rm -f -- "$RETOUR_SUR_ARRET"
      echo "retour apres arret effectue et controle sur $hote_retour" >&2
      exit 0
    fi
    trace "$hote_retour" controle-retour ko "l'hote ne repond pas apres le retour"
    detail_retour="Le retour automatique a ete applique mais les controles echouent."
  else
    trace "$hote_retour" retour ko "le retour automatique apres arret a echoue"
    detail_retour="Le retour automatique apres arret a echoue."
  fi
  notifier "staging #5450 : retour apres arret en ECHEC sur $hote_retour" \
    "Le staging $SHA_TRAVE a ete arrete par la surveillance de progression sur $hote_retour, etape $etape_retour. $detail_retour L'hote peut rester a mi-parcours (version precedente ${PRECEDENT:-previous-sha} enregistree). Remise manuelle : $outil_retour, puis controler. Trace : $journal_etat"
  rm -f -- "$RETOUR_SUR_ARRET"
  echo "retour apres arret en echec sur $hote_retour (marche manuelle remise au pilote)" >&2
  exit 1
fi
echec_hote() {  # nom etape detail : retour de l'hote, controle, arret, courrier
  local nom=$1 ou=$2 detail=$3 rapport="" complement=""
  ECHEC_EN_COURS=1
  # le rapport JSON de la sonde n'est pas perdu : il va dans la trace (objet
  # `rapport`) et dans la notification, pas seulement « sante en echec » (#2190).
  if [ "$ou" = sante ] && [ -n "$SANTE_DETAIL" ]; then
    rapport=$SANTE_DETAIL
    complement=$(printf '\n\nRapport de sonde (JSON) :\n%s' "$rapport")
  fi
  trace "$nom" "$ou" ko "$detail" "$rapport"
  echo "!! $nom : $ou en echec — $detail" >&2
  if [ -n "$rapport" ]; then
    printf '   rapport de sonde : %s\n' "$rapport" >&2
  fi
  if [ "$SANS_RETOUR" = 1 ]; then
    retour_desactive "$nom" "$ou" "$detail" "$complement"
  fi
  # #6778 : rien n'a ete installe sur un hote deja au commit vise ; rejouer
  # previous-sha le ferait redescendre sous le SHA vise (atteste).
  if [ "${DEJA_A_CIBLE[$nom]:-0}" = 1 ]; then
    retour_inutile "$nom" "$ou" "$detail" "$complement"
  fi
  etape "$nom : retour automatique (previous-sha)"
  if ! exec_hote "$nom" retour; then
    trace "$nom" retour ko "le retour lui-meme a echoue"
    notifier "staging #1155 : retour de $nom en ECHEC" \
      "Le staging $SHA_TRAVE a echoue sur $nom ($ou : $detail) et son retour automatique a echoue.$complement Sequence arretee ; intervention requise. Trace : $JOURNAL"
    exit 1
  fi
  trace "$nom" retour ok "retour au commit precedent applique"
  etape "$nom : controle du retour"
  if ! exec_hote "$nom" controler; then
    trace "$nom" controle-retour ko "l'hote ne repond pas apres le retour"
    notifier "staging #1155 : retour de $nom non verifie" \
      "Le staging $SHA_TRAVE a echoue sur $nom ($ou : $detail) ; le code precedent est reinstalle mais ses controles echouent.$complement Sequence arretee ; intervention requise. Trace : $JOURNAL"
    exit 1
  fi
  trace "$nom" controle-retour ok "unites et baux verts apres retour"
  notifier "staging #1155 : $nom en echec, retour effectue" \
    "Le staging $SHA_TRAVE a echoue sur $nom ($ou : $detail). Retour automatique effectue et controle (unites, baux, doctor). Sequence arretee avant les hotes suivants : rien d'autre n'a ete modifie.$complement Trace : $JOURNAL"
  echo "sequence arretee sur $nom (retour effectue et controle)" >&2
  exit 1
}

# #6778 : un hote deja au commit vise avant la sequence n'a rien a annuler.
# « retour » rejouerait le previous-sha conserve (celui de l'installation
# d'avant), donc un commit anterieur au SHA vise : il redescendrait sous le SHA
# atteste (AG2 7e1c5fe -> 8bdc815, run fcc24db8). Aucun geste de code : trace,
# arret de la sequence et courrier au pilote.
retour_inutile() {  # nom etape detail complement
  local nom=$1 ou=$2 detail=$3 complement=$4 precedent
  precedent=$(precedent_retour "$nom" || true)
  trace "$nom" retour sans-objet \
    "hote deja au commit $SHA_TRAVE avant la sequence : aucun retour (previous-sha ${precedent:-illisible} redescendrait sous le SHA vise)"
  notifier "staging #6778 : $nom en echec, aucun retour (deja au commit vise)" \
    "Le staging $SHA_TRAVE a echoue sur $nom ($ou : $detail). $nom etait deja au commit vise avant cette sequence : aucun retour automatique n'a ete lance, car previous-sha (${precedent:-illisible}) le ferait redescendre sous le SHA atteste. $nom reste sur $SHA_TRAVE. Sequence arretee avant les hotes suivants ; rien d'autre n'a ete modifie.$complement Trace : $JOURNAL"
  echo "sequence arretee sur $nom (aucun retour : hote deja au commit vise)" >&2
  exit 1
}

# #4616 : --sans-retour. Apres une migration non additive, l'ancien code sur
# la base migree est dangereux : aucun `exec_hote retour`. L'echec est trace,
# la sequence s'arrete sur cet hote et le pilote recoit la marche manuelle,
# rollback SQL d'abord, retour de code ensuite.
retour_desactive() {  # nom etape detail complement
  local nom=$1 ou=$2 detail=$3 complement=$4 precedent rollback marche outil
  precedent=$(precedent_retour "$nom" || true)
  case "$(mode_de "$nom")" in
    poste) outil="poste.sh retour" ;;
    agents) outil="vm.sh agents retour" ;;
    serveur) outil="vm.sh retour" ;;
  esac
  rollback=${ROLLBACK_SQL:-le rollback SQL de la migration non additive posee (src/ameesh/migrations/rollback/)}
  marche=$(printf '%s\n' \
    "Marche manuelle (dans cet ordre) :" \
    "1. arreter les executeurs des hotes deja passes a $SHA_TRAVE ;" \
    "2. rollback SQL d'abord, en une transaction sur la base du mesh : $rollback ;" \
    "3. seulement ensuite, retour de code de $nom vers ${precedent:-previous-sha (illisible)} : $outil (BASCULE_ENV de l'hote), puis controler ; de meme pour chaque hote deja a $SHA_TRAVE ;" \
    "4. relancer les executeurs et verifier (doctor, courrier).")
  trace "$nom" retour desactive "retour automatique desactive (--sans-retour) : rollback SQL d'abord ($rollback), puis retour de code"
  printf '   retour automatique desactive (--sans-retour) : %s reste sur %s\n%s\n' \
    "$nom" "$SHA_TRAVE" "$marche" >&2
  notifier "staging #4616 : $nom en echec, retour automatique desactive" \
    "Le staging $SHA_TRAVE a echoue sur $nom ($ou : $detail). Retour automatique desactive (--sans-retour) : aucun retour n'a ete lance, $nom reste sur $SHA_TRAVE. Sequence arretee avant les hotes suivants ; intervention requise.

$marche$complement

Trace : $JOURNAL"
  echo "sequence arretee sur $nom (retour automatique desactive)" >&2
  exit 1
}

# #3976 : la sonde n'a pas pu tourner (outil absent, ssh, base injoignable)
# ou n'a pas conclu (#4089 : remise sans tour termine, attente budget) :
# non concluant (canon §3), jamais « malsain ». Aucun retour de l'hote, qui a
# passe installer, redemarrer et controler. #4126 (decision du pilote) : la
# sequence continue ; l'attestation porte la mention de cet hote, reportee
# au staging suivant.
sonde_non_concluante() {  # nom
  local nom=$1 detail
  detail="sante non concluante (code ${SANTE_RC:-?}) : lecture ou sonde non concluante, aucun retour"
  trace "$nom" sante non-concluant "${SANTE_DETAIL:-$detail}" "$SANTE_DETAIL"
  NON_CONCLUANTS+=("$nom")
  echo "!! $nom : $detail ; $nom reste sur $SHA_TRAVE, la sequence continue (mention dans l'attestation)" >&2
  notifier "staging : sante de $nom non concluante, sequence poursuivie sans retour" \
    "Le staging $SHA_TRAVE a installe, redemarre et controle $nom, mais sa sante n'a pas conclu ($detail). Non concluant (canon §3) : $nom n'est PAS remis en arriere et la sequence continue ; l'attestation portera « sonde non concluante » pour $nom, a reprendre au staging suivant. Sortie de la sonde : ${SANTE_DETAIL:-vide}. Trace : $JOURNAL"
}

# #9946 : sonde sans objet (hote en drainage ou sans persona menee). Aucun tour
# ne peut la recevoir, donc aucune remise reelle n'est observable : c'est un
# etat ATTENDU, pas un non-concluant a repeter. Aucun retour, aucune
# notification de sante (le courrier « staging actif » porte le motif une
# fois) ; l'hote reste prouve par installer/redemarrer/controler.
sonde_sans_objet() {  # nom
  local nom=$1 detail
  detail="sonde sans objet (hote en drainage ou sans persona menee), install/control prouves"
  trace "$nom" sante sans-objet "${SANTE_DETAIL:-$detail}" "$SANTE_DETAIL"
  SANS_OBJET+=("$nom")
  echo ".. $nom : sonde sans objet (hote en drainage ou sans persona menee, non reportee) ; installation et controles verts, sequence continue" >&2
}

# --- plan -----------------------------------------------------------------
etape "plan staging : ${HOTES[*]} ; cible $SHA_TRAVE"
for nom in "${HOTES[@]}"; do
  printf '  %-16s %-8s %s\n' "$nom" "$(mode_de "$nom")" "${CIBLE[$nom]}"
done
# #4880: a committed start must exist BEFORE any host mutation. Unlike the
# local flock and EXIT trap this evidence survives SIGKILL of the launcher.
SUIVI_RUN=${STAGING_RUN_ID:-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')}
SUIVI_DEBUT=$(date +%s)
SUIVI_DELAI=${STAGING_TIMEOUT_S:-39600}
SUIVI_DEMARRE=0
# #5425 : un retard se juge sur le battement et le progres, plus sur une seule
# echeance de parcours. #5450 : STAGING_TIMEOUT_S (11 h) n'est plus que le
# secours d'un lanceur sans battement ; la surveillance arrete sur overdue().
# Un hote a pour budget BASE + runners x plafond de tour : un redemarrage
# glissant attend la fin de tour de chaque runner.
SUIVI_BATTEMENT_S=${STAGING_BATTEMENT_S:-120}
SUIVI_SILENCE_S=${STAGING_SILENCE_S:-900}
SUIVI_PLAFOND_TOUR_S=${STAGING_PLAFOND_TOUR_S:-1800}
SUIVI_BASE_HOTE_S=${STAGING_BASE_HOTE_S:-900}
SUIVI_RUNNERS_DEFAUT=${STAGING_RUNNERS_DEFAUT:-20}
SUIVI_BATTEMENT_PID=
# #5425 N2 : `sleep 0` ou une valeur non numerique ferait tourner le battement
# en boucle serree ; valider avant tout publish et tout geste. #5450 : plancher
# a 1 s, une valeur positive minuscule reste une boucle serree.
valider_battement() {
  local valeur
  valeur=$(python3 - "$SUIVI_BATTEMENT_S" <<'PY'
import math, sys
try:
    value = float(sys.argv[1])
except ValueError:
    raise SystemExit(1)
if not 1 <= value < math.inf:
    raise SystemExit(1)
print(value)
PY
  ) || { echo "STAGING_BATTEMENT_S invalide : « $SUIVI_BATTEMENT_S » (secondes finies et >= 1 attendues)" >&2; return 2; }
  SUIVI_BATTEMENT_S=$valeur
}
valider_battement || exit $?
publier_suivi() {  # etat [options de staging_watch…]
  local etat=$1 instantane
  shift
  instantane=$(python3 - "$JOURNAL" "$SUIVI_RUN" "$SHA" "$SUIVI_DEBUT" \
    "$SUIVI_DELAI" "$NOTIF_STAGING" "$etat" "$DEPUIS" "$SUIVI_COURANTE" \
    "$SUIVI_PROGRES" "$SUIVI_SILENCE_S" "$SUIVI_PLAFOND_TOUR_S" \
    "$SUIVI_BASE_HOTE_S" "$SUIVI_RUNNERS_DEFAUT" "${HOTE_LOCAL:-}" <<'PY'
import calendar, json, os, re, sys, time
(path, run, sha, start, duration, notify, state, since, current_path,
 runners_path, silence, cap, base, default_runners, launcher_host) = sys.argv[1:]

# #6761 : la sequence NOMME sa derniere erreur, bornee et expurgee, pour que la
# demande en echec et son alerte disent la cause reelle. Jamais un DSN ni un
# secret : le texte est nettoye ici, avant d'entrer dans le journal partage.
def public_reason(value, limit=300):
    text = ' '.join(str(value or '').split())
    if not text:
        return ''
    text = re.sub(r'\bpostgres(?:ql)?://\S+', '<dsn>', text, flags=re.I)
    text = re.sub(r'\b(?:bearer|basic)\s+\S+', '<credentials>', text, flags=re.I)
    text = re.sub(r'(?i)\b(password|passwd|pwd|secret|token|dsn|'
                  r'database_url|ameesh_dsn|agent_mesh_dsn)\s*[:=]\s*\S+',
                  r'\1=<secret>', text)
    return text[:limit]
duration = float(duration)
if not 0 < duration < float('inf'):
    raise SystemExit('STAGING_TIMEOUT_S must be finite and positive')
silence, cap, base = float(silence), float(cap), float(base)
if not (0 < silence < float('inf') and 0 < cap < float('inf') and 0 <= base < float('inf')):
    raise SystemExit('staging liveness settings must be finite and positive')
def epoch(stamp):
    return float(calendar.timegm(time.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ')))
hosts, first, last_line = {}, {}, {}
last_error = ''
progress = float(start)
with open(path, encoding='utf-8') as stream:
    for number, line in enumerate(stream):
        row = json.loads(line)
        if row.get('sha') == sha and row.get('ts', '') >= since:
            at = epoch(row['ts'])
            # #5425 : le debut de l'etape est dans la ligne ; a defaut (journal
            # d'un ancien lanceur), la fin reste la seule heure connue.
            try:
                started = float(row['started']) if row.get('started') is not None else at
            except (TypeError, ValueError):
                started = at
            first.setdefault(row['hote'], started)
            last_line[row['hote']] = number
            if row.get('verdict') == 'ko' and row.get('detail'):
                last_error = str(row['detail'])
            progress = max(progress, at)
            # #5691 : la trace `installer ok` est la seule preuve que la cible
            # a ete installee sur cet hote. Le marqueur se garde sur les etapes
            # suivantes (redemarrage, controle, sante), pour qu'un
            # `verifier/ok` de preflight ne se lise pas comme une installation.
            # `retour ok` reinstalle la version precedente : la cible ne l'est
            # plus (avis auditeur), et `controle-retour ok` ne la remet pas.
            # #5706 : un `retour ko` laisse l'hote dans un etat incertain ; il
            # ne prouve pas davantage la cible, et ne doit pas rester compte
            # comme installe.
            installe = bool(hosts.get(row['hote'], {}).get('installed'))
            if row['etape'] == 'installer' and row['verdict'] == 'ok':
                installe = True
            elif row['etape'] in ('retour', 'controle-retour'):
                installe = False
            hosts[row['hote']] = {'stage': row['etape'], 'verdict': row['verdict'],
                                  'since': started, 'installed': installe}
try:
    with open(current_path, encoding='utf-8') as stream:
        host, stage, began, mark = stream.read().rstrip('\n').split('\t')
    began, mark = float(began), int(mark)
except (OSError, ValueError):
    host = None
stall = cap + silence
if host:
    progress = max(progress, began)
    first.setdefault(host, began)
    # a line of this host after the step began closes it (ok, ko, retour)
    if last_line.get(host, -1) < mark:
        runners = ''
        try:
            progress = max(progress, os.path.getmtime(runners_path))
            with open(runners_path, encoding='utf-8') as stream:
                runners = stream.read().strip()
        except OSError:
            pass
        budget = base + int(runners or default_runners) * cap
        # #5682 : sauvegarde = dump serveur (9060) + rapatriement (3600) +
        # dump de l'ancienne base (3600), plus 60 s de marge.
        if stage == 'sauvegarde':
            budget = max(budget, 16320)
            stall = max(stall, 16320)
        # the workstation's restart runs in its own unit and reports no
        # runner: only its budget can judge it
        if stage == 'redemarrer' and not runners:
            stall = budget
        hosts[host] = {'stage': stage, 'verdict': 'en-cours', 'since': began,
                       'deadline': first[host] + budget,
                       'installed': bool(hosts.get(host, {}).get('installed'))}
snapshot = dict(run=run, sha=sha, started=float(start),
                deadline=float(start)+duration, state=state, host=launcher_host,
                hosts=hosts, notify=notify, beat=time.time(), progress=progress,
                silence_s=silence, stall_s=stall)
if state == 'failed':
    reason = public_reason(last_error)
    if reason:
        snapshot['reason'] = reason
print(json.dumps(snapshot))
PY
  ) || return
  py_sequence "$SUIVI_PY" "$instantane" "$@"
}
# #5425 : chaque etape est publiee des son debut, avec son heure.
debut_etape() {  # hote etape
  printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$(date +%s)" "$(wc -l < "$JOURNAL")" > "$SUIVI_COURANTE"
  : > "$SUIVI_PROGRES"
  publier_suivi running || echo "suivi staging indisponible" >&2
}
# #5425 N3 : `kill -0` reussit sur un zombie non reape ; lire l'etat /proc
# pour ne pas continuer a publier pour un lanceur deja mort.
lanceur_vivant() {  # pid
  local pid=$1 etat
  [ -n "$pid" ] || return 1
  if [ -r "/proc/$pid/stat" ]; then
    etat=$(sed -n 's/^.*) \([A-Za-z]\).*$/\1/p' "/proc/$pid/stat" 2>/dev/null) || etat=""
    case "$etat" in Z|X|x) return 1 ;; esac
  fi
  kill -0 "$pid" 2>/dev/null
}
# Le battement prouve le lanceur : il s'arrete avec lui, meme tue par SIGKILL,
# et ne garde ni le verrou (fd 9) ni ses sorties. `sleep` en arriere-plan : un
# TERM l'interrompt, mais attend la fin d'une publication en cours, pour
# qu'aucun `running` tardif ne suive l'etat final.
lancer_battement() {
  valider_battement || return $?
  local lanceur=$$
  (
    exec 9>&- >/dev/null 2>&1
    trap 'exit 0' TERM
    set +e
    while :; do
      sleep "$SUIVI_BATTEMENT_S" &
      wait $!
      lanceur_vivant "$lanceur" || exit 0
      publier_suivi running
    done
  ) &
  SUIVI_BATTEMENT_PID=$!
}
arreter_battement() {
  [ -n "${SUIVI_BATTEMENT_PID:-}" ] || return 0
  kill "$SUIVI_BATTEMENT_PID" 2>/dev/null || true
  wait "$SUIVI_BATTEMENT_PID" 2>/dev/null || true
  SUIVI_BATTEMENT_PID=
}
# #5450 : la surveillance (run_staging, staging_executor) arrete une sequence
# retardee par TERM. Le piege ne fait jamais le retour lui-meme : il ecrit
# l'etape ouverte dans un etat que le superviseur, qui survit au groupe tue,
# rejoue comme une etape a part, bornee (`--retour-sur-arret`). Le retour d'un
# hote refait son redemarrage glissant (jusqu'a 30 min) : il ne tient pas dans
# la grace avant le KILL du groupe, et une remise a moitie faite serait pire
# qu'une sequence arretee. Le superviseur tient la garde et le worktree jusqu'a
# « retour ok » ou l'echec ; la marche manuelle reste le repli.
arret_surveillance() {
  local hote="" etape_ouverte="" debut="" marque="" lignes="" outil detail
  [ "$ARRET_SURVEILLANCE" = 0 ] || return 0
  ARRET_SURVEILLANCE=1
  ARRET_SUPERVISE=1
  trap - TERM
  if [ -r "$SUIVI_COURANTE" ]; then
    IFS=$'\t' read -r hote etape_ouverte debut marque < "$SUIVI_COURANTE" || true
    lignes=$(wc -l < "$JOURNAL" 2>/dev/null || echo 0)
  fi
  # une ligne de journal apres la marque signifie que l'etape est close : son
  # hote a deja ete controle, il n'y a pas de mutation en cours a signaler.
  if [ -n "$hote" ] && [ "${marque:-x}" = "$lignes" ] && [ "$SUIVI_DEMARRE" = 1 ]; then
    case "$(mode_de "$hote")" in
      poste) outil="poste.sh retour" ;;
      agents) outil="vm.sh agents retour" ;;
      serveur) outil="vm.sh retour" ;;
      *) outil="la remise en version precedente de $hote" ;;
    esac
    # #11285 : une etape `redemarrer` interrompue reprend (idempotente, aucun
    # retour previous-sha, y compris hote deja au commit vise ou migration non
    # additive) ; le superviseur rejoue redemarrer puis controler. Un vm.sh tue
    # en plein drain laisse sa pause #2152 : le redemarrage la reconnait et la
    # leve, donc aucun executeur n'est laisse draine.
    if [ "$etape_ouverte" = redemarrer ]; then
      case "$(mode_de "$hote")" in
        poste) outil="poste.sh redemarrer" ;;
        agents) outil="vm.sh agents redemarrer" ;;
        serveur) outil="vm.sh redemarrer" ;;
        *) outil="le redemarrage de $hote" ;;
      esac
      if [ "$ECHEC_EN_COURS" = 1 ]; then
        detail="arret demande par la surveillance de progression ; reprise d'echec du redemarrage confiee au superviseur (hors groupe, borne)"
      else
        detail="arret demande par la surveillance de progression ; reprise du redemarrage confiee au superviseur (hors groupe, borne)"
      fi
      ( umask 077; printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
          "$hote" "${etape_ouverte:-surveillance}" "${PRECEDENT:-}" \
          "$outil" "$JOURNAL" "$SHA" > "$DEPOT/.retour-apres-arret" ) \
        || echo "etat de reprise non ecrit dans $DEPOT" >&2
      trace "$hote" "${etape_ouverte:-surveillance}" ko "$detail"
      echo "staging arrete par la surveillance (reprise du redemarrage confiee au superviseur)" >&2
      exit 1
    fi
    # #4616 : apres une migration non additive, aucun retour de code n'est
    # lance (l'ancien code est dangereux sur la base migree) : la marche
    # manuelle existante, rollback SQL d'abord, reste le seul chemin.
    if [ "$SANS_RETOUR" = 1 ]; then
      retour_desactive "$hote" "${etape_ouverte:-surveillance}" \
        "arret demande par la surveillance de progression" ""
    fi
    # #6778 : un hote deja au commit vise avant la sequence n'a rien a annuler ;
    # aucun etat de retour n'est laisse au superviseur (pas de `retour` a jouer,
    # previous-sha redescendrait sous le SHA vise).
    if [ "${DEJA_A_CIBLE[$hote]:-0}" = 1 ]; then
      trace "$hote" "${etape_ouverte:-surveillance}" ko \
        "arret demande par la surveillance de progression ; aucun retour : hote deja au commit $SHA_TRAVE avant la sequence"
      echo "staging arrete par la surveillance (aucun retour : $hote etait deja au commit vise)" >&2
      exit 1
    fi
    # L'etat reste dans le worktree, que le superviseur conserve jusqu'a la
    # fin du retour ; aucun secret n'y est ecrit.
    ( umask 077; printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
        "$hote" "${etape_ouverte:-surveillance}" "${PRECEDENT:-}" \
        "$outil" "$JOURNAL" "$SHA" > "$DEPOT/.retour-apres-arret" ) \
      || echo "etat de retour non ecrit dans $DEPOT" >&2
    if [ "$ECHEC_EN_COURS" = 1 ]; then
      detail="arret demande par la surveillance de progression ; retour d'echec interrompu, confie au superviseur (hors groupe, borne)"
    else
      detail="arret demande par la surveillance de progression ; retour automatique confie au superviseur (hors groupe, borne)"
    fi
    trace "$hote" "${etape_ouverte:-surveillance}" ko "$detail"
    echo "staging arrete par la surveillance (retour confie au superviseur)" >&2
    exit 1
  fi
  echo "staging arrete par la surveillance (aucune etape d'hote ouverte)" >&2
  exit 1
}
trap arret_surveillance TERM
if [ "$POSTE_ABSENT" = 1 ]; then
  printf '  %-16s %-8s %s\n' pc-smichea absent "reporte — $POSTE_RAISON"
fi
if [ "$SERVEUR_ABSENT" = 1 ]; then
  printf '  %-16s %-8s %s\n' manaty-mesh-1 absent "reporte — $SERVEUR_RAISON"
fi
if [ "$A_BLANC" = 1 ]; then
  if [ -n "$REVEIL_HOTE" ]; then
    echo "  etapes : reveil staging de ${REVEIL_HOTE} seul — installer, redemarrer, controler, sante au commit actif ; aucune migration ni sauvegarde"
  elif [ "$POSTE_ABSENT" = 1 ]; then
    echo "  etapes : verifier les VM de la sequence ; sauvegarde du serveur sur manaty-mesh-1 (poste absent ; sautee si le serveur est reporte) ; migrations appliquees depuis une VM d'agents (additif, dry-run d'abord) ; puis par hote installer, redemarrer, timers (agents et poste), controler, sante"
  else
    echo "  etapes : verifier partout, sauvegarder+migrer ${SHA_TRAVE} (additif), puis par hote installer, redemarrer, timers (agents et poste), controler, sante"
  fi
  if [ "$SANS_RETOUR" = 1 ]; then
    echo "  retour automatique desactive (--sans-retour) : un echec arrete la sequence sans retour ; marche manuelle au pilote, rollback SQL ${ROLLBACK_SQL:-de la migration posee} d'abord"
  fi
  if [ "$SEQUENCE_COMPLETE" = 1 ]; then
    echo "  sequence complete et saine : attestation « staging actif » et courrier aux rapporteurs"
  elif [ -n "$REVEIL_HOTE" ]; then
    echo "  sequence partielle : aucune attestation staging"
  else
    echo "  sequence partielle : attestation partielle des hotes actifs et courrier aux rapporteurs"
  fi
  exit 0
fi

# La preuve d'absence du poste precede toute mutation : actif.py exige cet
# evenement pour attester les quatre VM sans lui. Il porte le commit vise,
# comme tous les autres, et n'est jamais un `retour`.
# #4885 : le verrou flock ne vaut que pour cet hote. Le debut est exclusif
# dans le journal partage : refuse (75, rien n'est modifie) tant qu'une autre
# sequence est `running`, quelle que soit sa voie (executant elu #4880,
# lancement a la main, release synchrone), meme apres son echeance : celle-ci
# alerte mais ne prouve aucun arret. STAGING_PREVIOUS_RUN nomme une sequence
# dont l'arret est prouve (sonde de quiescence de l'executant, ou l'operateur
# qui l'a verifie) : elle est close en `failed` et ne bloque plus.
# Un identifiant deja present au journal (STAGING_RUN_ID herite ou reutilise)
# est refuse de meme : un debut est toujours une nouvelle sequence.
rc_suivi=0
publier_suivi running --exclusive \
  ${STAGING_PREVIOUS_RUN:+--supersede "$STAGING_PREVIOUS_RUN"} || rc_suivi=$?
if [ "$rc_suivi" -eq 75 ]; then
  echo "staging deja en cours (journal partage staging.sequence) : rien n'est modifie" >&2
  exit 75
fi
[ "$rc_suivi" -eq 0 ] || exit "$rc_suivi"
SUIVI_DEMARRE=1
lancer_battement
# #9984 B (ameesh-cx2) : la detection a eu lieu avant le verrou et le debut
# exclusif. Une fois la sequence publiee `running`, revalide la preuve : un
# reveil dans l'intervalle est vu, et l'adaptateur refuse tout poweron tant
# que la sequence tient le journal partage. #10564 : l'hote reveille reste
# reporte (`burst idle-drained`) ; seule la revalidation de FIN decide de la
# preuve partielle (une panne passagere au depart puis preuve retrouvee en fin
# doit donner une attestation complete, #10564 B1 auditeur). #10661 : ce
# report initial admet encore le pending ; la revalidation finale, elle,
# exige un arret solde.
revalider_reportees initial
for nom in ${DRAINED_PERDUES[@]+"${DRAINED_PERDUES[@]}"}; do
  echo "  $nom : preuve d'arret solde perdue (reveil en cours) — reporte, non verifie, preuve partielle" >&2
done
if [ -z "$REVEIL_HOTE" ]; then
if [ "$POSTE_ABSENT" = 1 ]; then
  trace pc-smichea absent reporte "$POSTE_RAISON"
  echo "  pc-smichea : absent (reporte) — $POSTE_RAISON"
fi
if [ "$SERVEUR_ABSENT" = 1 ]; then
  trace "$HOTE_SERVEUR" absent reporte "$SERVEUR_RAISON"
  echo "  $HOTE_SERVEUR : absent (reporte) — $SERVEUR_RAISON"
fi
# #9984 : la preuve d'arret solde precede toute mutation, comme celle du poste ;
# actif.py exige cet evenement au commit vise pour attester sans la VM.
for nom in "${DRAINED_AGENTS[@]}"; do
  trace "$nom" absent reporte "${DRAINED_RAISON[$nom]}"
  echo "  $nom : arrete (reporte) — ${DRAINED_RAISON[$nom]}"
done

# --- preflight (lecture seule), sauvegarde, puis migrations ---------------
etape "preflight : verifier chaque hote (lecture seule)"
for nom in "${HOTES[@]}"; do
  # #4050 : sur le chemin sans poste, les migrations partent de
  # HOTE_MIGRATIONS avec le clone DEPOT_VM. Un hote neuf n'en a pas : le
  # constater ici, avant sauvegarde, migration et tout arret de runner. Un
  # refus nomme, sans retour automatique : rien n'a ete modifie.
  if [ "$POSTE_ABSENT" = 1 ] && [ "$nom" = "$HOTE_MIGRATIONS" ] \
     && ! verifier_clone_migrations "$nom"; then
    trace "$nom" verifier ko "clone des migrations absent ou illisible ($DEPOT_VM)"
    echo "preflight en echec sur $nom : rien n'a ete modifie" >&2
    exit 1
  fi
  # #5692 : sur le poste, `poste.sh prevol` sonde CHAQUE base configuree
  # (mesh et ancienne) depuis l'instantane de la cible, AVANT `verifier` : une
  # configuration secondaire illisible ou refusee doit reporter le poste, pas
  # faire echouer tout le preflight (`verifier` lit la meme configuration).
  # Une non additive sur une base secondaire ne retient pas les VM : le poste
  # est reporte d'emblee, comme s'il etait absent, et la sequence continue
  # sans lui. Une non additive sur la base du mesh arrete tout avant la
  # sauvegarde.
  if [ "$nom" = pc-smichea ] && [ "$POSTE_ABSENT" = 0 ]; then
    rc_prevol=0
    sortie_prevol=$(exec_hote "$nom" prevol "$SHA" 2>&1) || rc_prevol=$?
    printf '%s\n' "$sortie_prevol"
    if [ "$rc_prevol" = 4 ]; then
      POSTE_ABSENT=1
      detail_prevol=$(printf '%s\n' "$sortie_prevol" | sed -n 's/^poste : //p' | head -1)
      POSTE_RAISON="migrations non additives en attente sur une base secondaire (${detail_prevol:-voir le preflight}) : poste reporte d'emblee, mise a jour a son retour"
      nouveaux=()
      for h in "${HOTES[@]}"; do
        [ "$h" = pc-smichea ] || nouveaux+=("$h")
      done
      HOTES=("${nouveaux[@]}")
      choisir_hote_migrations || exit $?
      trace pc-smichea absent reporte "$POSTE_RAISON"
      echo "  pc-smichea : absent (reporte) — $POSTE_RAISON"
      # L'hote de migrations change : son clone et le dry-run additif de la
      # cible passent ici, avant la sauvegarde (meme controle que le preflight
      # ordinaire du chemin sans poste).
      if ! verifier_clone_migrations "$HOTE_MIGRATIONS"; then
        trace "$HOTE_MIGRATIONS" verifier ko "clone des migrations absent ou illisible ($DEPOT_VM)"
        echo "preflight en echec sur $HOTE_MIGRATIONS : clone des migrations absent ou illisible ($DEPOT_VM) ; rien n'a ete modifie" >&2
        exit 1
      fi
      if ! verifier_migrations_vm "$HOTE_MIGRATIONS" "$SHA"; then
        trace "$HOTE_MIGRATIONS" verifier ko "preflight des migrations de $SHA_TRAVE en echec (non additive ou illisible)"
        echo "preflight en echec sur $HOTE_MIGRATIONS : migrations de $SHA_TRAVE refusees avant sauvegarde ; rien n'a ete modifie" >&2
        exit 1
      fi
      continue
    fi
    if [ "$rc_prevol" != 0 ]; then
      trace "$nom" verifier ko "preflight des migrations en echec (code $rc_prevol)"
      echo "preflight en echec sur $nom : migrations de $SHA_TRAVE refusees avant sauvegarde ; rien n'a ete modifie" >&2
      exit 1
    fi
  fi
  # #10116 : la sortie de vm.sh porte la cause du ko (echec_agent) ; elle est
  # gardee pour la trace. Un hote d'agents tout juste revenu, prises
  # rouvertes, peut n'avoir pas encore relance ses executeurs : le controle
  # est reessaye dans une echeance ($SECONDS), chaque pause et chaque verifier
  # consommant ce delai, jamais un nombre d'essais. En fenetre non additive,
  # verifier prouve l'arret des executeurs : attendre leur reprise n'a pas de
  # sens, aucune reprise n'est tentee.
  preflight_debut=$SECONDS
  preflight_rc=0
  preflight_sortie=$(exec_hote "$nom" verifier 2>&1) || preflight_rc=$?
  if [ "$preflight_rc" != 0 ]; then
    printf '%s\n' "$preflight_sortie" >&2
  else
    printf '%s\n' "$preflight_sortie"
  fi
  preflight_retour=""
  preflight_essais=0
  if [ "$preflight_rc" != 0 ] && [ "$SANS_RETOUR" != 1 ] \
     && [ "$STAGING_PREFLIGHT_REESSAI_S" -gt 0 ] \
     && [ "$(mode_de "$nom")" = agents ]; then
    preflight_retour=$(exec_hote "$nom" retour-recent 2>/dev/null) || preflight_retour=""
    [[ $preflight_retour =~ ^[0-9]{2}:[0-9]{2}$ ]] || preflight_retour=""
  fi
  while [ "$preflight_rc" != 0 ] && [ -n "$preflight_retour" ] \
        && [ $((SECONDS - preflight_debut)) -lt "$STAGING_PREFLIGHT_REESSAI_S" ]; do
    preflight_reste=$((STAGING_PREFLIGHT_REESSAI_S - (SECONDS - preflight_debut)))
    preflight_pause=$STAGING_PREFLIGHT_PAUSE_S
    [ "$preflight_pause" -gt "$preflight_reste" ] && preflight_pause=$preflight_reste
    [ "$preflight_pause" -ge 1 ] || preflight_pause=1
    preflight_essais=$((preflight_essais + 1))
    etape "preflight de $nom : hôte revenu à $preflight_retour, exécuteurs pas encore rouverts — nouvelle tentative $preflight_essais dans ${preflight_pause}s (échéance ${STAGING_PREFLIGHT_REESSAI_S}s)"
    sleep "$preflight_pause"
    preflight_rc=0
    preflight_sortie=$(exec_hote "$nom" verifier 2>&1) || preflight_rc=$?
    if [ "$preflight_rc" != 0 ]; then
      printf '%s\n' "$preflight_sortie" >&2
    else
      printf '%s\n' "$preflight_sortie"
    fi
  done
  if [ "$preflight_rc" != 0 ]; then
    preflight_detail="echec du preflight"
    preflight_cause=$(resume_preflight "$preflight_sortie")
    [ -n "$preflight_cause" ] && preflight_detail="$preflight_detail : $preflight_cause"
    if [ -n "$preflight_retour" ] && [ "$preflight_essais" -gt 0 ]; then
      preflight_detail="$preflight_detail ; hôte revenu à $preflight_retour, exécuteurs pas encore rouverts"
    elif [ -n "$preflight_retour" ]; then
      preflight_detail="$preflight_detail ; hôte revenu à $preflight_retour, échéance de reprise (${STAGING_PREFLIGHT_REESSAI_S}s) épuisée"
    fi
    preflight_detail=${preflight_detail:0:300}
    trace "$nom" verifier ko "$preflight_detail"
    echo "preflight en echec sur $nom : rien n'a ete modifie" >&2
    exit 1
  fi
  # #5692 : le preflight joue le dry-run additif de la cible sur la base que
  # le chemin sans poste va migrer — avant la sauvegarde, pas apres elle.
  if [ "$POSTE_ABSENT" = 1 ] && [ "$nom" = "$HOTE_MIGRATIONS" ]; then
    if ! verifier_migrations_vm "$nom" "$SHA"; then
      trace "$nom" verifier ko "preflight des migrations de $SHA_TRAVE en echec (non additive ou illisible)"
      echo "preflight en echec sur $nom : migrations de $SHA_TRAVE refusees avant sauvegarde ; rien n'a ete modifie" >&2
      exit 1
    fi
  fi
  trace "$nom" verifier ok
done

if [ "$SAUVER" = 1 ]; then
  if [ "$POSTE_ABSENT" = 1 ] && [ "$SERVEUR_ABSENT" = 1 ]; then
    # serveur reporte (aucun acces root) : aucun dump possible d'ici ; la
    # sauvegarde quotidienne du serveur reste la seule (bureau #147558). Rien
    # n'est journalise a son nom : un hote reporte ne porte que son evenement
    # absent/reporte, toute autre etape contredirait l'absence (actif.py,
    # preuve_absence ; avis cx2 sur h-34).
    etape "sauvegarde sautee (poste et serveur reportes)"
    echo "  sauvegarde non faite (poste et serveur reportes) ; sauvegarde quotidienne du serveur seule"
  elif [ "$POSTE_ABSENT" = 1 ]; then
    etape "sauvegarde du serveur sur manaty-mesh-1 (poste absent, dump garde sur la VM)"
    debut_etape manaty-mesh-1 sauvegarde
    if ! meta=$(sauvegarde_serveur_vm); then
      trace manaty-mesh-1 sauvegarde ko "sauvegarde serveur en echec"
      echo "sauvegarde serveur en echec : rien n'a ete modifie" >&2
      exit 1
    fi
    dump=$(sed -n '1p' <<<"$meta")
    taille=$(sed -n '2p' <<<"$meta")
    empreinte=$(sed -n '3p' <<<"$meta")
    case "$dump" in
      "$SAUVEGARDES_VM"/ameesh-*.dump) ;;
      *) echo "sauvegarde serveur : chemin de dump inattendu" >&2; exit 1 ;;
    esac
    case "$taille" in ''|*[!0-9]*|0) echo "sauvegarde serveur : taille invalide" >&2; exit 1 ;; esac
    case "$empreinte" in
      ''|*[!0-9a-f]*) echo "sauvegarde serveur : empreinte invalide" >&2; exit 1 ;;
    esac
    [ "${#empreinte}" -eq 64 ] || { echo "sauvegarde serveur : empreinte invalide" >&2; exit 1; }
    trace manaty-mesh-1 sauvegarde ok "dump serveur avant migrations : $dump ($taille octets, sha256 $empreinte)"
    echo "  sauvegarde serveur : $dump ($taille octets)"
  else
    etape "sauvegarde de la base du mesh (poste.sh sauvegarder)"
    debut_etape poste sauvegarde
    "$POSTE_SH" sauvegarder || { echo "sauvegarde en echec : rien n'a ete modifie" >&2; exit 1; }
    trace poste sauvegarde ok "sauvegarde avant migrations"
  fi
fi

if [ "$POSTE_ABSENT" = 1 ]; then
  # Chemin VM (#3848) : la base commune est migree depuis une VM d'agents, avec
  # le meme instantane et la meme garde additive que le bureau (HOTE_MIGRATIONS
  # est choisi et valide avant le plan, avec HOTE_OUTILS).
  etape "migrations de $SHA_TRAVE depuis $HOTE_MIGRATIONS (poste absent, additives seulement)"
  debut_etape "$HOTE_MIGRATIONS" migrations
  # #10260 : a partir d'ici la sequence cree et utilise un instantane ;
  # sa sortie marque `done=` et purge les anciens. Avant, aucun ssh.
  SNAP_UTILISE=1
  rc_migrer=0
  sortie_migrer=$(migrer_depuis_vm "$HOTE_MIGRATIONS" "$SHA") || rc_migrer=$?
  [ -z "$sortie_migrer" ] || printf '%s\n' "$sortie_migrer"
  if [ "$rc_migrer" = 5 ]; then
    # #7873 : base migree, mais droits des connexions limitees refuses par
    # l'audit (le droit est nomme plus haut) : rien n'est installe.
    trace "$HOTE_MIGRATIONS" droits ko "droits des connexions limitees refuses par _contrat-bureau.sql apres les migrations"
    echo "droits des connexions limitees en echec : aucune installation, version precedente conservee" >&2
    exit 1
  elif [ "$rc_migrer" = 6 ]; then
    # #7982 : base migree, mais contrat du role superviseur refuse par l'audit
    # (la colonne ou le droit est nomme plus haut) : rien n'est installe.
    trace "$HOTE_MIGRATIONS" droits ko "contrat du role superviseur refuse par _contrat-superviseur.sql apres les migrations"
    echo "contrat du superviseur en echec : aucune installation, version precedente conservee" >&2
    exit 1
  elif [ "$rc_migrer" = 7 ]; then
    # #7986 : base migree, mais un contrat de role rejouable (contenus,
    # approve, module-writers, pod-provisioner) est refuse par son audit.
    trace "$HOTE_MIGRATIONS" droits ko "contrat de role refuse par l'audit apres les migrations"
    echo "contrats de rôle en echec : aucune installation, version precedente conservee" >&2
    exit 1
  elif [ "$rc_migrer" = 8 ]; then
    # #10345 : delai client au rejeu, meme apres le nouvel essai borne plus
    # large : aucun droit n'a derive, l'audit n'a pas conclu. Ce n'est pas un
    # refus : la trace et le message le nomment, et la sequence s'arrete.
    trace "$HOTE_MIGRATIONS" droits ko "audit non concluante : délai au rejeu des contrats de role apres les migrations (deux essais)"
    echo "audit des contrats de rôle non concluante : délai (deux essais) : aucune installation, version precedente conservee" >&2
    exit 1
  elif [ "$rc_migrer" = 9 ]; then
    # #10345 : psql, la base ou un script de rejeu indisponible : la aussi
    # l'audit n'a pas conclu ; le dire sans l'appeler un refus de droit.
    trace "$HOTE_MIGRATIONS" droits ko "audit non concluante : outil, base ou script de rejeu indisponible apres les migrations"
    echo "audit des contrats de rôle non concluante : outil, base ou script indisponible : aucune installation, version precedente conservee" >&2
    exit 1
  elif [ "$rc_migrer" != 0 ]; then
    trace "$HOTE_MIGRATIONS" migrations ko "migrations en echec depuis la VM"
    echo "migrations en echec : aucune installation" >&2
    exit 1
  fi
  detail_rejeux=$(printf '%s\n' "$sortie_migrer" | grep -E 'contrat tenu|contrat bureau conforme|rejeu saute' || true)
  [ -n "$detail_rejeux" ] || detail_rejeux="detail des rejeux indisponible"
  trace "$HOTE_MIGRATIONS" migrations ok "migrations de $SHA_TRAVE appliquees depuis un snapshot VM (additif, dry-run d'abord) ; resultats des contrats : $detail_rejeux"
else
  etape "migrations de $SHA_TRAVE (additives seulement, base partagee)"
  debut_etape poste migrations
  # #2357 : une sonde d'auto-prise en echec ne doit pas arreter la sequence. La
  # suite par hote installe et redemarre les VM d'abord, le poste en dernier
  # (canon §14) ; sans ce drapeau, poste.sh redemarrerait le poste tout de suite
  # et interromprait l'operateur avant les VM, sur une base deja migree.
  MIGRER_SANS_REDEMARRAGE=1 "$POSTE_SH" migrer --additif-seulement "$SHA" || { echo "migrations en echec : aucune installation" >&2; exit 1; }
  trace poste migrations ok "migrations de $SHA_TRAVE passees avant toute installation"
fi
else
  # #10501 : reveil d'une seule VM d'agents, deja attestee cible : aucune
  # sauvegarde, migration, preflight global ni autre hote.
  etape "reveil staging : $REVEIL_HOTE sur $SHA_TRAVE (hote seul, sans sauvegarde ni migration)"
fi

# #9623 / #9794 : comparer les copies root et le venv cible de l'adaptateur VM
# au commit deploye. Le staging ne les installe pas (le bureau les pose
# root:root) : une difference est un fait, pas une panne de l'hote. La trace
# `controles-vm` porte le rapport JSON complet (fichier, sha installe, sha
# attendu) ; `retard` est repris dans l'attestation et une demande idempotente
# part au bureau. Aucun `ko` : l'hote reste actif et l'attestation n'est pas
# retenue (canon §3).
controles_vm_hote() {  # nom -> rapport JSON, code 0 (ok/absent) | 1 (retard) | 3 (doute)
  local nom=$1 cible=${CIBLE[$1]} sortie rc=0 chemin
  local -a chemins=()
  if [ ! -r "$CONTROLES_PY" ]; then
    printf '{"schema": "ameesh-controles-vm/1", "hote": "%s", "verdict": "non-concluant", "detail": "outil controles-vm.py absent du depot deploye", "fichiers": {}}\n' "$nom"
    return 3
  fi
  mapfile -t chemins < <(python3 "$CONTROLES_PY" --chemins --adapter "$CONTROLES_VM_DIR" 2>/dev/null) || true
  if [ "${#chemins[@]}" -eq 0 ]; then
    printf '{"schema": "ameesh-controles-vm/1", "hote": "%s", "verdict": "non-concluant", "detail": "liste des fichiers controles illisible", "fichiers": {}}\n' "$nom"
    return 3
  fi
  if [ "$(mode_de "$nom")" = poste ]; then
    python3 "$CONTROLES_PY" --repo "$DEPOT" --sha "$SHA" --hote "$nom" \
      --adapter "$CONTROLES_VM_DIR" --local
    return $?
  fi
  local commande=sha256sum
  for chemin in "${chemins[@]}"; do
    case "$chemin" in
      *'*'*)
        # #9794 : le venv cible est un motif `python3.*` que le shell distant
        # doit developper. L'outil n'emet que des chemins absolus surs (il
        # refuse tout autre metacaractere) : le motif part donc non quote.
        commande+=" $chemin" ;;
      *)
        commande+=" $(printf '%q' "$chemin")" ;;
    esac
  done
  # `|| true` borne le code du sha256sum distant (fichier absent) ; seul
  # l'echec ssh (255) rend la lecture non concluante.
  sortie=$(ssh_lire "$cible" "$commande 2>/dev/null || true") || rc=$?
  if [ "$rc" -ne 0 ]; then
    printf '{"schema": "ameesh-controles-vm/1", "hote": "%s", "verdict": "non-concluant", "detail": "lecture des fichiers /opt impossible (ssh code %s)", "fichiers": {}}\n' "$nom" "$rc"
    return 3
  fi
  printf '%s\n' "$sortie" | python3 "$CONTROLES_PY" --repo "$DEPOT" --sha "$SHA" \
    --hote "$nom" --adapter "$CONTROLES_VM_DIR" --lecture -
}

# #9837 : le staging est le moment qui possede a la fois le commit deploye et
# l'acces root a la VM. Une etiquette de release unique sur ce commit fait
# verifier la release par le helper root ; sans etiquette unique (tete verte
# hors creneau), le helper suit le commit staging atteste, ancetre de main sur
# la forge. Un refus laisse le retard en fait durable, jamais une panne.
etiquette_release() {  # sha -> vX.Y.Z, code 1 si aucune ou plusieurs
  local sha=$1 tag obj peeled tags=""
  while IFS=' ' read -r tag obj peeled; do
    [[ $tag =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || continue
    if [ "$obj" = "$sha" ] || [ "$peeled" = "$sha" ]; then
      tags+="$tag"$'\n'
    fi
  done < <(git -C "$DEPOT" for-each-ref \
      --format='%(refname:strip=2) %(objectname) %(*objectname)' refs/tags \
      2>/dev/null || true)
  tags=${tags%$'\n'}
  [ -n "$tags" ] || return 1
  [ "$(printf '%s\n' "$tags" | wc -l)" -eq 1 ] || return 1
  printf '%s\n' "$tags"
}

# Le helper verifie lui-meme l'etiquette ou l'ancetre main contre la forge,
# refuse toute descente de version et publie un recu ; ici, seul son rapport
# borne est lu. Un tag vide demande la forme --staging (tete non etiquetee).
rattrapage_vm() {  # nom tag-ou-vide sha -> rapport JSON normalise
  local nom=$1 tag=$2 sha=$3 sortie rc=0 commande
  if ! [[ $sha =~ ^[0-9a-f]{40}$ ]] \
     || { [ -n "$tag" ] && ! [[ $tag =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; }; then
    printf '{"schema": "ameesh-vm-adapter-catchup/1", "verdict": "non-concluant", "detail": "parametres de rattrapage invalides"}\n'
    return 0
  fi
  if [ -n "$tag" ]; then
    commande="/usr/local/sbin/ameesh-vm-adapter-catchup $tag $sha"
  else
    commande="/usr/local/sbin/ameesh-vm-adapter-catchup --staging $sha"
  fi
  sortie=$(ssh_lire "${CIBLE[$nom]}" "$commande" 2>/dev/null) || rc=$?
  printf '%s' "$sortie" | python3 -c '
import json, sys
rc = int(sys.argv[1])
try:
    data = json.loads(sys.stdin.read() or "{}")
except ValueError:
    data = {}
if not isinstance(data, dict):
    data = {}
verdict = data.get("verdict")
if verdict not in ("ok", "sante-non-concluante", "sante-ko",
                   "sante-sans-objet", "refus"):
    verdict = "non-concluant"
    if rc == 127:
        detail = "helper de rattrapage absent (code 127)"
    else:
        detail = "rapport de rattrapage illisible (code %s)" % rc
    data = {"verdict": verdict, "detail": detail}
else:
    detail = data.get("detail")
    data["detail"] = detail[:300] if isinstance(detail, str) else verdict
data["schema"] = "ameesh-vm-adapter-catchup/1"
print(json.dumps(data, ensure_ascii=False, sort_keys=True))
' "$rc"
}

# --- sequence par hote ----------------------------------------------------
for nom in "${HOTES[@]}"; do
  installe=$(sha_installe "$nom" || true)
  vivant=$(sha_venv_agents "$nom" || true)
  DEJA_A_CIBLE[$nom]=0
  # le poste publie un nom court (src-<7>) ; les VM un SHA complet : comparer
  # le prefixe installe au prefixe correspondant de la cible.
  if sha_cible "$installe" && sha_cible "$vivant"; then
    # rien n'est reinstallé : « retour » rejouerait le previous-sha conserve,
    # pas la version courante (avis R1 N2).
    DEJA_A_CIBLE[$nom]=1
    PRECEDENT=$(precedent_retour "$nom" || true)
    etape "$nom : deja au commit $SHA_TRAVE — installation ignoree (previous-sha preserve)"
    trace "$nom" installer ok "deja installe (${installe:0:9})"
  else
    # l'installateur enregistre la version courante comme cible de retour.
    PRECEDENT=${vivant:-$installe}
    etape "$nom : installer $SHA_TRAVE"
    debut_etape "$nom" installer
    if ! exec_hote "$nom" installer "$SHA"; then
      if sha_cible "$installe"; then
        trace "$nom" installer ko "installation en echec : checkout cible, venv vivant ${vivant:-illisible}"
        notifier "staging : installation de $nom en echec, sans retour" "Le checkout est deja a la cible $SHA_TRAVE, mais le venv vivant est ${vivant:-illisible}. Installation en echec ; aucun retour automatique, intervention requise. Trace : $JOURNAL"
        echo "installation en echec sur $nom : checkout cible, venv vivant ${vivant:-illisible} ; aucun retour" >&2
        exit 1
      fi
      echec_hote "$nom" installer "installation en echec"
    fi
    trace "$nom" installer ok "installe ${SHA_TRAVE} (precedent ${PRECEDENT:-inconnu})"
  fi
  if [ "$(mode_de "$nom")" = poste ]; then
    etape "$nom : role"
    debut_etape "$nom" role
    exec_hote "$nom" role || echec_hote "$nom" role "role en echec"
    trace "$nom" role ok
  fi
  etape "$nom : redemarrer"
  debut_etape "$nom" redemarrer
  exec_hote "$nom" redemarrer || echec_hote "$nom" redemarrer "redemarrage en echec"
  trace "$nom" redemarrer ok
  # #4416 : installer les nouvelles unites avant leur controle, sur le poste
  # et les VM d'agents ; le serveur historique n'expose pas cette action.
  if [ "$(mode_de "$nom")" != serveur ]; then
    etape "$nom : timers"
    debut_etape "$nom" timers
    exec_hote "$nom" timers || echec_hote "$nom" timers "installation des minuteries en echec"
    trace "$nom" timers ok
  fi
  # #8109 : l'épingle canon de l'exécutant de staging suit la tête du canon
  # que les agents de CET hôte viennent de lire ; le déploiement staging est
  # le moment qui possède à la fois le canon et l'accès root au candidat.
  # Un refus ne fait ni échouer ni revenir l'hôte : `staging_canon_stale`
  # reste le témoin, et la raison est tracée.
  if [ "$(mode_de "$nom")" = agents ]; then
    etape "$nom : canon de l'exécutant"
    debut_etape "$nom" canon-executant
    canon_json=""
    canon_rc=0
    canon_json=$(exec_hote "$nom" canon-executant) || canon_rc=$?
    canon_detail=$(printf '%s' "$canon_json" | python3 -c '
import json, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except ValueError:
    data = {}
etat = data.get("state") or "rapport illisible"
raison = data.get("reason")
print("%s%s" % (etat, ": " + raison if raison else ""))
' 2>/dev/null) || canon_detail="rapport illisible"
    if [ "$canon_rc" = 0 ] && [ -n "$canon_json" ]; then
      trace "$nom" canon-executant ok "$canon_detail" "$canon_json"
    else
      # Verdict non concluant, jamais `ko` : actif.py bornerait les preuves de
      # l'hôte à ce ko et l'attestation staging ne serait plus émise. Le
      # refus d'épingle est un témoin (`staging_canon_stale`), pas un échec de
      # l'hôte (#8109).
      trace "$nom" canon-executant non-concluant "$canon_detail" "$canon_json"
      echo "canon de l'exécutant non avancé sur $nom : $canon_detail (non concluant, staging_canon_stale reste le témoin)" >&2
    fi
  fi
  # #9837 / #9623 / #9794 : comparer les copies root et le venv cible de
  # l'adaptateur VM au commit deploye, apres l'activation des runners et
  # avant la sante. Une difference est un fait, pas une panne de l'hote. Sur
  # une VM d'agents, un `retard` declenche le rattrapage root : le helper
  # verifie l'etiquette de release unique ou, a defaut, l'ancetre du commit
  # staging sur main, contre la forge, et refuse toute descente de version.
  # Le rapport final est la preuve tracee.
  controles_json=""
  controles_json=$(controles_vm_hote "$nom") || true
  controles_verdict=""
  controles_detail=""
  controles_lots=""
  IFS=$'\t' read -r controles_verdict controles_detail controles_lots < <(printf '%s' "$controles_json" | python3 -c '
import json, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except ValueError:
    data = {}
if not isinstance(data, dict):
    data = {}
print("%s\t%s\t%s" % (data.get("verdict") or "non-concluant",
                      data.get("detail") or "rapport illisible",
                      ",".join(data.get("lots") or [])))
' 2>/dev/null) || true
  [ -n "$controles_verdict" ] || controles_verdict="non-concluant"
  [ -n "$controles_detail" ] || controles_detail="rapport illisible"
  rattrapage_json=""
  rattrapage_verdict=""
  rattrapage_detail=""
  if [ "$(mode_de "$nom")" = agents ] && [ "$controles_verdict" = retard ]; then
    # Une etiquette unique fait verifier la release ; son absence (tete verte
    # hors creneau) fait suivre le commit staging atteste sur main.
    tag_rattrapage=$(etiquette_release "$SHA") || tag_rattrapage=""
    TAG_RATTRAPAGE=$tag_rattrapage
    rattrapage_json=$(rattrapage_vm "$nom" "$tag_rattrapage" "$SHA")
    IFS=$'\t' read -r rattrapage_verdict rattrapage_detail < <(printf '%s' "$rattrapage_json" | python3 -c '
import json, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except ValueError:
    data = {}
if not isinstance(data, dict):
    data = {}
print("%s\t%s" % (data.get("verdict") or "non-concluant",
                  data.get("detail") or "rapport illisible"))
' 2>/dev/null) || true
    [ -n "$rattrapage_verdict" ] || rattrapage_verdict="non-concluant"
    [ -n "$rattrapage_detail" ] || rattrapage_detail="rapport illisible"
    # Relire apres le geste root : seule cette lecture finale est tracee.
    controles_json=$(controles_vm_hote "$nom") || true
    IFS=$'\t' read -r controles_verdict controles_detail controles_lots < <(printf '%s' "$controles_json" | python3 -c '
import json, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except ValueError:
    data = {}
if not isinstance(data, dict):
    data = {}
print("%s\t%s\t%s" % (data.get("verdict") or "non-concluant",
                      data.get("detail") or "rapport illisible",
                      ",".join(data.get("lots") or [])))
' 2>/dev/null) || true
    [ -n "$controles_verdict" ] || controles_verdict="non-concluant"
    [ -n "$controles_detail" ] || controles_detail="rapport illisible"
    trace "$nom" adapter-rattrapage "$rattrapage_verdict" "$rattrapage_detail" "$rattrapage_json"
  fi
  trace "$nom" controles-vm "$controles_verdict" "$controles_detail" "$controles_json"
  case "$controles_verdict" in
    retard)
      controles_detail_mail=$controles_detail
      if [ -n "$rattrapage_detail" ]; then
        controles_detail_mail+=" ; rattrapage root : $rattrapage_detail"
      fi
      CONTROLES_VM_RETARD+=("$nom")
      CONTROLES_VM_DETAILS+=("$controles_detail_mail")
      # Un rapport normalise ok/sante/refus prouve que l'outil est pose ; un
      # code 127 ou un rapport illisible ne prouve rien (repli R3/repose).
      case "$rattrapage_verdict" in
        ok|sante-ko|sante-non-concluante|refus) CONTROLES_VM_CATCHUP+=("$nom") ;;
      esac
      if [ -n "$controles_lots" ]; then
        # Newline: `read` renvoie 1 a EOF sans fin de ligne, et `set -e`
        # arreterait la sequence juste apres l'installation.
        IFS=, read -r -a _lots_hote < <(printf '%s\n' "$controles_lots")
        CONTROLES_VM_LOTS+=("${_lots_hote[@]}")
      fi
      echo "contrôles VM en retard sur $nom : $controles_detail_mail" >&2 ;;
    non-concluant)
      echo "contrôles VM non concluants sur $nom : $controles_detail" >&2 ;;
    ok)
      # Les fichiers sont a jour mais le recu de sante du rattrapage ne
      # conclut pas : fait durable pour le bureau, jamais un `ko` d'hote.
      # #11112 : `sante-sans-objet` (aucune carte producteur sur l'hote) est
      # un verdict net, pas un recu manquant : aucune demande.
      if [ "$rattrapage_verdict" = sante-ko ] \
         || [ "$rattrapage_verdict" = sante-non-concluante ]; then
        CONTROLES_VM_SANTE+=("$nom")
        CONTROLES_VM_SANTE_DETAILS+=("$rattrapage_detail")
      fi ;;
  esac
  etape "$nom : controler"
  debut_etape "$nom" controler
  exec_hote "$nom" controler || echec_hote "$nom" controler "controles en echec"
  trace "$nom" controler ok
  etape "$nom : sante"
  debut_etape "$nom" sante
  rc=0
  sante_hote "$nom" || rc=$?
  case $rc in
    0) ;;
    3) sonde_non_concluante "$nom"; continue ;;
    4) sonde_sans_objet "$nom"; continue ;;
    *) echec_hote "$nom" sante "sante en echec" ;;
  esac
  # `detail` reste le rapport JSON (lu par actif.py) ; le meme contenu part en
  # objet `rapport` pour la lecture structuree de la trace (#2190).
  trace "$nom" sante ok "$SANTE_DETAIL" "$SANTE_DETAIL"
done

if [ -n "$REVEIL_HOTE" ]; then
  # #10501 : preuve finale hors de la boucle (une sante non concluante ou sans
  # objet fait `continue`) : le checkout ET le venv vivant doivent etre a la
  # cible, puis la trace `actif ok <sha>` ferme le journal du reveil.
  installe_reveil=$(sha_installe "$REVEIL_HOTE" || true)
  vivant_reveil=$(sha_venv_agents "$REVEIL_HOTE" || true)
  if sha_cible "$installe_reveil" && sha_cible "$vivant_reveil"; then
    trace "$REVEIL_HOTE" actif ok "${installe_reveil,,}"
  else
    detail_reveil="installation non prouvee a la cible : checkout ${installe_reveil:-illisible}, venv vivant ${vivant_reveil:-illisible}"
    trace "$REVEIL_HOTE" actif ko "$detail_reveil"
    echo "reveil staging en echec sur $REVEIL_HOTE : $detail_reveil" >&2
    exit 1
  fi
fi

# #9623 : une divergence des copies root est un fait durable, pas une panne de
# l'hote. La demande part au bureau (seul detenteur du geste root), une seule
# fois pour un meme couple commit + etat des fichiers : la cle d'idempotence
# ne porte ni l'heure ni le journal, sinon chaque staging la renverrait.
if [ "${#CONTROLES_VM_RETARD[@]}" -gt 0 ] \
   || [ "${#CONTROLES_VM_SANTE[@]}" -gt 0 ]; then
  controles_texte=""
  if [ "${#CONTROLES_VM_RETARD[@]}" -gt 0 ]; then
    controles_texte="Contrôles VM en retard au commit $SHA_TRAVE :"
    for i in "${!CONTROLES_VM_RETARD[@]}"; do
      controles_texte+=$'\n'"- ${CONTROLES_VM_RETARD[$i]} : ${CONTROLES_VM_DETAILS[$i]}"
    done
    controles_texte+=$'\n'"Tant que la copie root est en retard, aucun lot touchant ces fichiers n'est actif (canon §5)."
    if [ "${#CONTROLES_VM_LOTS[@]}" -gt 0 ]; then
      controles_lots_texte=$(printf '%s\n' "${CONTROLES_VM_LOTS[@]}" \
        | sort -u | tr '\n' ' ')
      controles_texte+=$'\n'"Lots dont le correctif reste inactif tant que la copie root n'est pas reposee (ne pas les declarer faits) : ${controles_lots_texte% }."
    fi
    if [ "${#CONTROLES_VM_CATCHUP[@]}" -gt 0 ]; then
      if [ -n "$TAG_RATTRAPAGE" ]; then
        commande_catchup="sudo -n /usr/local/sbin/ameesh-vm-adapter-catchup $TAG_RATTRAPAGE $SHA"
      else
        commande_catchup="/usr/local/sbin/ameesh-vm-adapter-catchup --staging $SHA (en root : la regle sudoers ne couvre que la forme tag + commit)"
      fi
      controles_texte+=$'\n\n'"Geste root attendu (bureau) : l'outil de rattrapage est posé sur ${CONTROLES_VM_CATCHUP[*]} ; lever le refus nommé ci-dessus puis rejouer : $commande_catchup. Rc 3 (reçu de santé non concluant) n'est pas un échec. La repose manuelle ci-dessous n'est qu'un repli (outil refusé)."
    fi
    geste_manuel="Geste root attendu (bureau)"
    [ "${#CONTROLES_VM_CATCHUP[@]}" -eq 0 ] || geste_manuel="Repli (bureau)"
    controles_texte+=$'\n\n'"$geste_manuel : reposer les fichiers /opt/ameesh-vm-adapter/checks et /opt/ameesh-vm-adapter/remote depuis ce commit (dossier du bureau, pose-AG1-vm-operator.sh) et le venv adaptateur cible (/opt/ameesh-vm-adapter/venv -> venv-<sha12>, etape 2 du README vm-adapter), puis vérifier que le reçu de santé repart (systemctl --user status ameesh-vm-health.service) et relire sur l'hôte, en lecture seule : ameesh staging-vm-reread --reason <lot du geste> (#9845, efface l'alerte sans attendre le staging suivant). Preuve : journal $JOURNAL ; l'attestation staging porte le verdict et les lots."
    [ "${#CONTROLES_VM_CATCHUP[@]}" -eq "${#CONTROLES_VM_RETARD[@]}" ] \
      || controles_texte+=$'\n\n'"Rattrapage automatique : poser une fois l'outil deploy/vm-adapter/remote/adapter-catchup.py en /usr/local/sbin/ameesh-vm-adapter-catchup, root:root 0755 (README vm-adapter) ; il vérifie l'étiquette de release ou, à défaut, que le commit staging est un ancêtre de main sur la forge, et refuse toute descente de version. Le staging suivant rattrape alors seul."
  fi
  if [ "${#CONTROLES_VM_SANTE[@]}" -gt 0 ]; then
    [ -z "$controles_texte" ] || controles_texte+=$'\n\n'
    controles_texte+="Rattrapage root effectué au commit $SHA_TRAVE, mais reçu de santé non concluant :"
    for i in "${!CONTROLES_VM_SANTE[@]}"; do
      controles_texte+=$'\n'"- ${CONTROLES_VM_SANTE[$i]} : ${CONTROLES_VM_SANTE_DETAILS[$i]}"
    done
    controles_texte+=$'\n'"Le staging continue (canon §3) ; vérifier le reçu /var/lib/ameesh-vm-health/health.json et relancer ameesh-vm-health.service sous ameesh. Preuve : journal $JOURNAL."
  fi
  controles_cle=$(printf '%s\n' "$SHA" "${CONTROLES_VM_DETAILS[@]}" \
    "${CONTROLES_VM_SANTE_DETAILS[@]}" | sha256sum | cut -d' ' -f1)
  if [ "${#CONTROLES_VM_RETARD[@]}" -gt 0 ]; then
    controles_titre="staging : contrôles VM en retard ($SHA_TRAVE)"
  else
    controles_titre="staging : rattrapage VM sans reçu de santé ($SHA_TRAVE)"
  fi
  notifier_a "$NOTIF_BUREAU" "$controles_titre" "$controles_texte" "controles-vm-$controles_cle"
  if [ "${#CONTROLES_VM_RETARD[@]}" -gt 0 ]; then
    echo "contrôles VM en retard : demande envoyée à $NOTIF_BUREAU (${CONTROLES_VM_RETARD[*]})" >&2
  fi
  if [ "${#CONTROLES_VM_SANTE[@]}" -gt 0 ]; then
    echo "rattrapage VM sans reçu de santé : demande envoyée à $NOTIF_BUREAU (${CONTROLES_VM_SANTE[*]})" >&2
  fi
fi

etape "sequence staging terminee : ${HOTES[*]} sur $SHA_TRAVE"
if [ "${#SANS_OBJET[@]}" -gt 0 ]; then
  echo "sonde sans objet (hote en drainage ou sans persona menee, non reportee) : ${SANS_OBJET[*]}" >&2
fi
if [ "${#NON_CONCLUANTS[@]}" -gt 0 ]; then
  echo "sonde non concluante (reportee au staging suivant) : ${NON_CONCLUANTS[*]}" >&2
fi
# #9984 B (ameesh-cx2) : revalide la preuve d'arret avant d'attester. Un
# reveil survenu pendant la sequence (ou un poweron deja engage, ou un pending
# non solde #10661) laisse l'hote reporte (`burst idle-drained`), jamais ko ni
# absent non prouve ; mais l'hote n'a ete ni verifie ni mis a jour : la preuve
# reste PARTIELLE et un reveil de rattrapage est demande apres l'attestation
# (#10564).
revalider_reportees final
if [ "${#DRAINED_PERDUES[@]}" -gt 0 ]; then
  SEQUENCE_COMPLETE=0
fi
for nom in ${DRAINED_PERDUES[@]+"${DRAINED_PERDUES[@]}"}; do
  echo "  $nom : preuve d'arret solde non obtenue avant l'attestation (reveil en cours ou requete pending non soldee) — reporte, non verifie, preuve partielle, reveil de rattrapage demande" >&2
  trace "$nom" absent reporte "${DRAINED_RAISON[$nom]}"
done
echo "traces : $JOURNAL"
trace sequence sequence ok

# --- signal « staging actif » (#1323) ------------------------------------
# Durable et borne : l'attestation n'est ecrite que si les quatre VM (et le
# poste s'il est en ligne) sont tous prouves (installer, redemarrer, controler,
# sante reelle) et si le commit relu apres la sequence est la cible ; chaque
# rapporteur n'est reveille qu'une fois par commit. Un poste absent est admis :
# l'attestation porte les quatre VM et `reportes` nomme le poste et sa mise a
# jour a son retour. #10564 : une sequence partielle (sous-ensemble, hote en
# echec) publie une attestation PARTIELLE des seuls hotes actifs, qui nomme
# reportes et non attestes ; elle n'est jamais une preuve complete. Un reveil
# (#10501) n'ecrit toujours aucune attestation ici. Un echec d'emission ne
# remet pas en cause le deploiement : l'attestation reste, le relais operateur
# prend le courrier.
SIGNAL_ACTIF=1
if [ "$SEQUENCE_COMPLETE" != 1 ]; then
  if [ -n "$REVEIL_HOTE" ]; then
    SIGNAL_ACTIF=0
    echo "signal actif : sequence partielle (${HOTES[*]}), aucune attestation staging" >&2
  else
    echo "signal actif : sequence partielle (${HOTES[*]}), attestation partielle des hotes actifs" >&2
  fi
fi
if [ "$SIGNAL_ACTIF" = 1 ]; then
  etape "signal actif staging ($SHA_TRAVE)"
  ARGS_ACTIF=(--sha "$SHA" --depuis "$DEPUIS")
  [ "$SEQUENCE_COMPLETE" = 1 ] || ARGS_ACTIF+=(--partiel)
  [ "$SONDE" = 1 ] || ARGS_ACTIF+=(--sans-sonde)
  [ "$SANS_RETOUR" = 0 ] || ARGS_ACTIF+=(--sans-retour)
  for nom in "${HOTES[@]}"; do
    actif_sha=$(sha_installe "$nom" || true)
    ARGS_ACTIF+=(--hote "$nom=${actif_sha,,}" --mode "$nom=$(mode_de "$nom")")
  done
  if [ "$POSTE_ABSENT" = 1 ]; then
    ARGS_ACTIF+=(--absent "pc-smichea=$POSTE_RAISON")
  fi
  if [ "$SERVEUR_ABSENT" = 1 ]; then
    ARGS_ACTIF+=(--absent "$HOTE_SERVEUR=$SERVEUR_RAISON")
  fi
  for nom in ${DRAINED_AGENTS[@]+"${DRAINED_AGENTS[@]}"}; do
    ARGS_ACTIF+=(--absent "$nom=${DRAINED_RAISON[$nom]}")
  done
  if [ "$SEQUENCE_COMPLETE" != 1 ]; then
    # Une VM burst dont la preuve d'arret est perdue est reportee non
    # verifiee : actif.py demande son reveil de rattrapage apres l'attestation.
    for nom in ${DRAINED_PERDUES[@]+"${DRAINED_PERDUES[@]}"}; do
      ARGS_ACTIF+=(--reveille "$nom")
    done
    # Un hote canonique ni actif ni reporte est nomme non atteste dans la
    # preuve partielle (sous-ensemble --hotes, hote absent du tour).
    for nom in "${ORDRE[@]}"; do
      dans_hotes=0
      for hote in "${HOTES[@]}"; do
        [ "$hote" = "$nom" ] && { dans_hotes=1; break; }
      done
      [ "$dans_hotes" = 0 ] || continue
      if [ "$nom" = pc-smichea ] && [ "$POSTE_ABSENT" = 1 ]; then continue; fi
      if [ "$nom" = "$HOTE_SERVEUR" ] && [ "$SERVEUR_ABSENT" = 1 ]; then continue; fi
      dans_drained=0
      for hote in ${DRAINED_AGENTS[@]+"${DRAINED_AGENTS[@]}"}; do
        [ "$hote" = "$nom" ] && { dans_drained=1; break; }
      done
      [ "$dans_drained" = 0 ] || continue
      ARGS_ACTIF+=(--non-atteste "$nom=hors sequence partielle : non atteste")
    done
  fi
  for lot in ${VERIF_LOTS[@]+"${VERIF_LOTS[@]}"}; do
    ARGS_ACTIF+=(--lot "$lot")
  done
  for rapporteur in ${VERIF_RAPPORTEURS[@]+"${VERIF_RAPPORTEURS[@]}"}; do
    ARGS_ACTIF+=(--rapporteur "$rapporteur")
  done
  rc=0
  suffixe_actif=""
  [ "$SEQUENCE_COMPLETE" = 1 ] || suffixe_actif="-partiel"
  ATTESTATION_ACTIF="$TRAVAIL/actif-${SHA:0:12}${suffixe_actif}.json"
  JOURNAL_ACTIF="$JOURNAL"
  # #3981 : depuis bureau-goal, actif.py tourne sur HOTE_OUTILS avec le venv et
  # la base d'une VM ; le journal local part avec lui. La preuve partagee est
  # un evenement `ameesh_events` que release_cutoff relit sur le poste.
  if [ "$OUTILS_DISTANTS" = 1 ]; then
    ATTESTATION_ACTIF="$TRAVAIL_OUTILS/actif-${SHA:0:12}${suffixe_actif}.json"
    JOURNAL_ACTIF="$TRAVAIL_OUTILS/staging-$(date +%F)-$$.jsonl"
    if copier_journal_outils "$JOURNAL" "$JOURNAL_ACTIF"; then
      py_sequence "$ACTIF_PY" --journal "$JOURNAL_ACTIF" "${ARGS_ACTIF[@]}" || rc=$?
    else
      echo "signal actif non emis : journal non copie vers $HOTE_OUTILS ($JOURNAL)" >&2
      rc=1
    fi
  else
    # #9622 : actif.py lit `ameesh` dans le DEPOT deploye, jamais le paquet
    # INSTALLE du venv, qui peut etre en retard (N-1) apres une passe
    # interrompue ; sans cela `vm_adapter_report`, entree apres coup, manque
    # et le rapport worker devient illisible (AttributeError).
    PYTHONPATH="$DEPOT/src${PYTHONPATH:+:$PYTHONPATH}" \
      "$VENV/bin/python" "$ACTIF_PY" --journal "$JOURNAL_ACTIF" "${ARGS_ACTIF[@]}" || rc=$?
  fi
  if [ "$rc" -ne 0 ]; then
    arreter_battement
    publier_suivi unattested || echo "suivi staging indisponible" >&2
    SUIVI_DEMARRE=0
    if [ "$rc" -eq 5 ]; then
      echo "signal actif ambigu (emission anterieure non prouvee, aucun renvoi automatique) : attestation $ATTESTATION_ACTIF a verifier, journal $JOURNAL_ACTIF a relayer a la main" >&2
    elif [ "$OUTILS_DISTANTS" = 1 ]; then
      echo "signal actif non emis (rc=$rc) : journal $JOURNAL_ACTIF sur $HOTE_OUTILS a relayer a la main" >&2
    else
      echo "signal actif non emis (rc=$rc) : journal $JOURNAL_ACTIF a relayer a la main" >&2
    fi
  fi
fi

if [ "$SUIVI_DEMARRE" = 1 ]; then
  arreter_battement
  if [ "$SEQUENCE_COMPLETE" = 1 ]; then
    publier_suivi completed || echo "suivi staging indisponible" >&2
  else
    publier_suivi partial || echo "suivi staging indisponible" >&2
  fi
  SUIVI_DEMARRE=0
fi
