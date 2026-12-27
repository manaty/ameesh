#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-only
#
# Mode veille de la base du mesh (lot #8027 ; arrêt d'une seule réplique
# #8557).
#
#   mode-veille.sh entrer [--pour NOM] [--raison TEXTE] [--sans-sauvegarde RAISON]
#   mode-veille.sh sortir [--pour NOM] [--raison TEXTE]
#   mode-veille.sh etat
#
# Au repos, seul le hub reste allumé : il doit être le primaire. Avant que le
# déclencheur de veille (#8029) n'arrête ameesh-agents-1 et ameesh-agents-2,
# « entrer » vide synchronous_standby_names — sans quoi chaque COMMIT
# attendrait un standby éteint — puis attend la fin des tours et consigne
# l'état. Au réveil, « sortir » attend qu'une réplique soit en flux et ait
# rejoué le flush courant, puis rétablit la contrainte.
#
# « entrer --pour NOM » (#8557) sert à l'arrêt d'une seule réplique par le
# vm_adapter : NOM doit être une candidate synchrone de l'inventaire. Si une
# autre candidate que NOM est en flux et rattrapée, ANY 1 reste satisfait :
# sortie 0 sans toucher la liste ni recharger. Sinon la liste est vidée comme
# pour un repos complet, sans attendre les tours du mesh (le quiesce et le
# contrôle des runners de l'hôte par le vm_adapter en tiennent lieu). Un
# verrou flock sérialise entrer et sortir ; il est refusé sans attente par
# défaut (le worker rejoue au tick suivant).
#
# Cycle de vie des marques de partantes (B de revue #8557) : une marque NOM
# signifie « l'arrêt de NOM est décidé, son retour n'est pas confirmé ». Elle
# est posée quand entrer --pour NOM rend 0 (non-requis ou liste vidée) et
# protège les entrées suivantes : NOM, même en flux et rattrapée, n'est plus
# comptée comme l'autre candidate durable, donc une nouvelle entrée vide la
# liste au lieu de laisser ANY 1 reposer sur une réplique qui va s'arrêter.
# Seul sortir --pour NOM, après avoir observé NOM en flux ET rattrapée, efface
# la marque de NOM : c'est la confirmation de son retour. Si l'effacement
# échoue, le sortir échoue et la marque et la dette de sortie restent, pour
# rejeu (le worker ne lève sa dette qu'au succès complet). Un sortir pour un
# autre hôte, un sortir global ou un échec ne touchent jamais la marque d'un
# autre hôte — sans quoi A qui revient (ou abandonne son arrêt) pendant que B
# s'arrête encore effacerait la marque de B, et une entrée de A pourrait
# croire B disponible puis laisser les deux s'arrêter avec une liste non vide
# (COMMIT bloqués). Un sortir global exige donc une candidate rattrapée non
# marquée ; il ne retire aucune marque. Seul retour-arriere.sh (geste
# d'exploitant) efface le fichier des marques.
#
# Le script est idempotent et ne fait aucun geste si le primaire n'est pas le
# hub : dans ce cas le déclencheur doit d'abord ramener le primaire sur le hub
# (bascule planifiée), jamais arrêter les agents.
#
# Contrat avec le déclencheur : sortie 0 = le geste peut suivre (arrêt ou
# réveil des agents) ; sortie non nulle = ne pas arrêter les agents, l'état
# est consigné dans $AMEESH_REPLICATION_VEILLE (/etc/ameesh/mode-veille).
# #11260 : sortie 3 = sortir --pour NOM en veille, NOM non rattrapée, mais la
# liste a été rétablie avec une autre candidate non marquée rattrapée ; le
# retour de NOM n'est pas confirmé (marque et dette conservées, à rejouer).
#
# Sauvegarde logique : « entrer » exige un dump de moins de 26 h dans
# /home/ameesh/sauvegardes (le minuteur ameesh-sauvegarde) ; --sans-sauvegarde
# RAISON est la dérogation d'exploitant, consignée. Aucun secret n'est lu pour
# ce contrôle ; replication.env (0600) ne sert qu'au fragment de configuration.
set -euo pipefail
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
  cat <<'EOF'
usage: mode-veille.sh entrer [--pour NOM] [--raison TEXTE] [--sans-sauvegarde RAISON]
       mode-veille.sh sortir [--pour NOM] [--raison TEXTE]
       mode-veille.sh etat

  entrer   vide synchronous_standby_names sur le primaire (le hub), attend la
           fin des tours (aucun bail vivant) et consigne l'état. Exige une
           sauvegarde logique de moins de 26 h ; --sans-sauvegarde RAISON
           déroge, la raison est consignée. Avec --pour NOM (une candidate
           synchrone de noeuds.conf), ne fait rien si une autre candidate non
           marquée est en flux et rattrapée ; sinon vide la liste sans
           attendre les tours. Un non-requis, comme une entrée avec --pour,
           marque NOM partante.
  sortir   attend qu'une réplique synchrone soit en flux et ait rejoué le
           flush courant, rétablit ANY 1, recharge et consigne. Avec
           --pour NOM, attend NOM elle-même (retour confirmé) et n'efface que
           sa marque de partante ; sans --pour, exige une candidate non
           marquée et ne retire aucune marque. Un échec conserve les marques,
           sauf celle dont l'effacement a déjà été confirmé.
  etat     lit le marqueur local (aucun geste, aucun secret).

Sortie 0 si le geste peut suivre (arrêt ou réveil des agents), non nulle
sinon. Le primaire doit être le hub : ailleurs, le script refuse.
EOF
}

action=${1:-}
(( $# )) && shift
raison=""
sans_sauvegarde=""
pour=""
while (( $# )); do
  case $1 in
    --pour)
      shift
      (( $# )) || die "--pour attend le nom d'une réplique"
      [[ $1 =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] \
        || die "--pour : nom de réplique invalide « $1 »"
      pour=$1
      ;;
    --raison)
      shift
      (( $# )) || die "--raison attend un texte"
      raison=$1
      ;;
    --sans-sauvegarde)
      shift
      (( $# )) || die "--sans-sauvegarde attend une raison"
      sans_sauvegarde=$1
      ;;
    -h | --help) usage; exit 0 ;;
    --) shift; break ;;
    -*) die "option inconnue : $1 (voir --help)" ;;
    *) die "argument inattendu : $1 (voir --help)" ;;
  esac
  shift
done
[[ -z $raison ]] || raison=${raison//$'\n'/ }
[[ -z $sans_sauvegarde ]] || sans_sauvegarde=${sans_sauvegarde//$'\n'/ }

case $action in
  etat)
    [[ -z $pour ]] || die "--pour ne s'applique pas à etat"
    if mode_veille_actif; then
      printf 'mode=veille\n'
      sed -e '/^mode=/d' -- "$VEILLE_ETAT"
    else
      printf 'mode=actif\n'
    fi
    # Les marques expliquent pourquoi une entrée vide la liste ou pourquoi le
    # réveil global attend une ancre non marquée (#8557). Lecture seule.
    if [[ -r $MARQUES_PARTANTS && -s $MARQUES_PARTANTS ]]; then
      printf 'partants=%s\n' "$(sed -e '/^[[:space:]]*$/d' -- "$MARQUES_PARTANTS" | paste -sd, -)"
    fi
    exit 0
    ;;
  entrer | sortir) ;;
  *) usage >&2; exit 2 ;;
esac

# Verrou du hub (#8557) : deux répliques peuvent s'arrêter ensemble. entrer et
# sortir se sérialisent. Par défaut le verrou tenu est refusé sans attente : le
# worker du vm_adapter rejoue au tick suivant, et sa borne (standby_timeout_s)
# n'est jamais consommée par une attente. AMEESH_REPLICATION_VERROU_ATTENTE
# peut donner une attente bornée pour un opérateur. Le verrou est libéré à la
# sortie du script, y compris par le trap d'annulation.
prendre_verrou() {
  local attente=${AMEESH_REPLICATION_VERROU_ATTENTE:-0} dossier
  [[ $attente =~ ^[0-9]+$ ]] \
    || die "AMEESH_REPLICATION_VERROU_ATTENTE invalide : « $attente » (secondes entières)"
  dossier=$(dirname -- "$VEILLE_ETAT")
  [[ -d $dossier ]] || install -d -m 0755 -- "$dossier"
  exec 9>"$VEILLE_ETAT.lock" || die "verrou de la veille impossible : $VEILLE_ETAT.lock"
  if (( attente == 0 )); then
    flock -n 9 \
      || die "verrou de la veille déjà tenu : une autre réplique entre ou sort ; réessayer au prochain tick"
  else
    flock -w "$attente" 9 \
      || die "verrou de la veille occupé après ${attente}s : une autre réplique entre ou sort ; réessayer"
  fi
}

prendre_verrou
charger_env
lire_noeuds
trouver_primaire
charger_noeud_local
if [[ -n $pour ]]; then
  [[ $pour != "$NOM_LOCAL" ]] \
    || die "« $pour » est le nœud local ($NOM_LOCAL) : la veille ne s'arrête pas elle-même"
  est_candidat_synchrone "$pour" \
    || die "« $pour » n'est pas une candidate synchrone de l'inventaire $NOEUDS (candidates : $(candidats_synchrones)) : refusé"
fi

veille=0
mode_veille_actif && veille=1
sync_avant=""
sync_apres=""
sauvegarde=""
raison_etat=$raison
marqueur_pose=0
nouvelle_entree=0
resultat_echec=""
tours_echec="?"
partants=""
marque_ajoutee=0

maintenant() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# Écrit l'état clé=valeur atomiquement (0644 : lisible par le déclencheur et
# les opérateurs, sans secret). Le marqueur « mode=veille » force la liste
# vide dans le fragment (lib.sh).
ecrire_etat() {
  local mode=$1
  shift
  local dossier tmp
  dossier=$(dirname -- "$VEILLE_ETAT")
  [[ -d $dossier ]] || install -d -m 0755 -- "$dossier"
  tmp=$(mktemp "$dossier/.mode-veille.XXXXXX") || die "temporaire impossible dans $dossier"
  {
    printf 'mode=%s\n' "$mode"
    printf '%s\n' "$@"
  } > "$tmp"
  chmod 0644 -- "$tmp"
  if (( EUID == 0 )); then
    chown root:root -- "$tmp" || die "chown root impossible sur $tmp"
  fi
  mv -f -- "$tmp" "$VEILLE_ETAT"
}

consigner() {
  local mode=$1 tours=$2 resultat=$3
  ecrire_etat "$mode" \
    "at=$(maintenant)" \
    "noeud=$NOM_LOCAL" \
    "primaire=$PRIMAIRE_NOM" \
    "sync_avant=${sync_avant:-}" \
    "sync_apres=${sync_apres:-}" \
    "sauvegarde=${sauvegarde:-}" \
    "tours=${tours}" \
    "pour=${pour:-}" \
    "resultat=${resultat}" \
    "raison=${raison_etat:-}"
}

# Consigne et journalise le non-geste de #8557 : une autre candidate que NOM
# est en flux et rattrapée, la liste ANY 1 reste satisfaite sans toucher ni la
# configuration ni le serveur. Hors veille, l'état repasse en mode=actif avec
# le résultat ; une veille déjà active n'est jamais défaite par ce non-geste.
consigner_non_requis() {
  local autre=$1
  if (( !veille )); then
    ecrire_etat actif \
      "at=$(maintenant)" \
      "noeud=$NOM_LOCAL" \
      "primaire=$PRIMAIRE_NOM" \
      "pour=$pour" \
      "autre=$autre" \
      "resultat=non-requis"
  fi
  log "veille : non requis (autre candidate : $autre) — liste synchrone inchangée, aucun rechargement"
}

# Marques des partantes (#8557) : un non-requis pour NOM, comme une entrée avec
# --pour NOM, note NOM. L'entrée suivante ne compte plus NOM comme « l'autre
# candidate » et vide la liste même si NOM n'a pas encore disparu du flux ;
# sans cela, deux arrêts décidés avant que la première réplique ne tombe
# pouvaient tous deux ne rien faire, puis laisser la liste ANY 1 sans aucun
# standby (COMMIT bloqués). Les marques sont lues et écrites sous le verrou ;
# une marque illisible ou non écrite fait échouer l'entrée, pour que le worker
# du vm_adapter n'arrête pas la réplique.
charger_partants() {
  partants=""
  [[ -e $MARQUES_PARTANTS ]] || return 0
  [[ -r $MARQUES_PARTANTS ]] \
    || die "marques de partantes illisibles : $MARQUES_PARTANTS (geste refusé)"
  partants=$(sed -e '/^[[:space:]]*$/d' -- "$MARQUES_PARTANTS") \
    || die "marques de partantes illisibles : $MARQUES_PARTANTS (geste refusé)"
  return 0
}

est_partant() {
  local nom=$1
  [[ -n $partants ]] || return 1
  grep -qxF -- "$nom" <<< "$partants"
}

# Pose la marque de NOM et retient si elle est nouvelle (marque_ajoutee) : le
# trap d'échec doit pouvoir retirer une marque posée par une entrée qui n'a
# finalement pas rendu 0, sans jamais retirer celle d'une entrée antérieure.
marquer_partant() {
  local nom=$1 dossier tmp nouveau
  marque_ajoutee=0
  est_partant "$nom" || marque_ajoutee=1
  dossier=$(dirname -- "$MARQUES_PARTANTS")
  [[ -d $dossier ]] || install -d -m 0755 -- "$dossier"
  tmp=$(mktemp "$dossier/.mode-veille-partants.XXXXXX") \
    || die "temporaire impossible pour les marques de partantes dans $dossier"
  if [[ -n $partants ]]; then
    nouveau=$(printf '%s\n%s\n' "$partants" "$nom" | sort -u) \
      || { rm -f -- "$tmp"; die "tri des marques de partantes impossible : $MARQUES_PARTANTS (entrée refusée)"; }
  else
    nouveau=$nom
  fi
  printf '%s\n' "$nouveau" > "$tmp" \
    || { rm -f -- "$tmp"; die "écriture des marques de partantes impossible : $MARQUES_PARTANTS (entrée refusée)"; }
  chmod 0644 -- "$tmp" \
    || { rm -f -- "$tmp"; die "mode des marques de partantes impossible : $tmp"; }
  if (( EUID == 0 )); then
    chown root:root -- "$tmp" \
      || { rm -f -- "$tmp"; die "propriétaire des marques de partantes impossible : $tmp"; }
  fi
  mv -f -- "$tmp" "$MARQUES_PARTANTS" \
    || { rm -f -- "$tmp"; die "pose de la marque de partante impossible : $MARQUES_PARTANTS (entrée refusée)"; }
  partants=$nouveau
}

# Efface la seule marque de NOM : c'est la confirmation de son retour, donnée
# par sortir --pour NOM quand NOM est observée en flux et rattrapée. Les
# marques des autres hôtes sont conservées : leur arrêt peut encore être en
# cours, et les compter comme disponibles laisserait ANY 1 reposer sur une
# réplique qui va s'arrêter (B de revue #8557). Best-effort : une marque qui
# reste ne fait qu'être plus conservatrice à l'entrée suivante (sûr, jamais
# bloquant) ; elle n'est jamais retirée par le sortir d'un autre hôte.
demarquer_partant() {
  local nom=$1 dossier tmp nouveau
  [[ -n $partants ]] || return 0
  est_partant "$nom" || return 0
  nouveau=$(grep -vxF -- "$nom" <<< "$partants" || true)
  dossier=$(dirname -- "$MARQUES_PARTANTS")
  if [[ -z $nouveau ]]; then
    if rm -f -- "$MARQUES_PARTANTS" 2>/dev/null; then
      partants=""
      return 0
    fi
    log "ATTENTION : marque de $nom non retirée de $MARQUES_PARTANTS (conservée, entrée suivante plus prudente)"
    return 1
  fi
  tmp=$(mktemp "$dossier/.mode-veille-partants.XXXXXX" 2>/dev/null) || {
    log "ATTENTION : temporaire impossible dans $dossier ; marque de $nom conservée"
    return 1
  }
  if printf '%s\n' "$nouveau" > "$tmp" 2>/dev/null \
    && chmod 0644 -- "$tmp" 2>/dev/null \
    && { (( EUID != 0 )) || chown root:root -- "$tmp" 2>/dev/null; } \
    && mv -f -- "$tmp" "$MARQUES_PARTANTS" 2>/dev/null; then
    partants=$nouveau
    return 0
  fi
  rm -f -- "$tmp" 2>/dev/null || true
  log "ATTENTION : marque de $nom non retirée de $MARQUES_PARTANTS (conservée, entrée suivante plus prudente)"
  return 1
}

# Annule une entrée fraîche qui a échoué avant que le déclencheur n'arrête
# les agents : sans cela le marqueur resterait posé et la liste synchrone
# vide, dégradant la durabilité sans échéance. On rétablit donc la liste si
# un candidat est en flux, on retire le marqueur et on consigne l'échec en
# mode=actif (aucun forçage de liste vide). Une entrée déjà en veille n'est
# jamais défaite par ce retour arrière : l'état de veille existant prime.
annuler_entree() {
  set +e
  local resultat=${resultat_echec:-echec-entree}
  # Une marque posée par cette entrée qui n'a pas rendu 0 ne correspond à
  # aucun arrêt décidé : on la retire (jamais celle d'une entrée antérieure).
  # Pour un non-requis, cette entrée ne pose pas de marqueur d'état.
  if (( marque_ajoutee )) && [[ -n $pour ]]; then
    if demarquer_partant "$pour"; then
      log "entrée échouée : marque de $pour retirée (aucun arrêt décidé)"
    else
      log "entrée échouée : marque de $pour conservée (entrée suivante plus prudente)"
    fi
  fi
  (( marqueur_pose && nouvelle_entree )) || return 0
  retirer_mode_veille
  ecrire_fichier "$CONF_FRAGMENT" 0644 "$(fragment_conf)"
  pg_ctlcluster "$PG_VERSION" main reload
  sync_apres=$(psql_local -tAc 'SHOW synchronous_standby_names' 2>/dev/null || true)
  consigner actif "$tours_echec" "$resultat"
  log "entrée annulée : marqueur retiré, liste synchrone rétablie (${sync_apres:-vide}) ; agents à ne pas arrêter"
}

trap 'code=$?; if (( code != 0 )); then annuler_entree; fi; exit "$code"' EXIT

# Le primaire doit être le hub : la veille n'a de sens que sur la VM qui reste
# allumée. Un primaire sur un agent est une bascule de secours, pas un état de
# veille ; on refuse avant tout geste.
exiger_primaire() {
  [[ $NOM_LOCAL == "$PRIMAIRE_NOM" ]] \
    || die "le primaire d'inventaire est $PRIMAIRE_NOM, pas $NOM_LOCAL : la veille exige le primaire sur le hub (ramener le primaire par une bascule planifiée avant d'arrêter les agents)"
  pg_isready -q 2>/dev/null \
    || die "PostgreSQL ne répond pas sur $NOM_LOCAL : veille refusée"
  role=$(role_effectif)
  [[ $role == primaire ]] \
    || die "$NOM_LOCAL est $role, pas primaire : veille refusée (le primaire doit être le hub)"
}

# Dernier dump logique assez récent, sans pipeline (les noms peuvent contenir
# des espaces). Retourne 1 si aucun : l'appelant refuse ou déroge.
trouver_sauvegarde() {
  local fichier="" dernier="" recent=0 horodatage maintenant_s
  [[ -d $SAUVEGARDES_DIR ]] || return 1
  for fichier in "$SAUVEGARDES_DIR"/ameesh-*.dump; do
    [[ -f $fichier ]] || continue
    horodatage=$(stat -c '%Y' -- "$fichier" 2>/dev/null) || continue
    [[ $horodatage =~ ^[0-9]+$ ]] || continue
    if (( horodatage > recent )); then
      recent=$horodatage
      dernier=$fichier
    fi
  done
  (( recent > 0 )) || return 1
  maintenant_s=$(date +%s)
  (( maintenant_s - recent <= SAUVEGARDE_MAX_AGE_S )) || return 1
  printf '%s' "$dernier"
}

# Attend qu'aucun bail de tour ne soit vivant ; imprime le dernier compte.
attendre_tours() {
  local essais=$(( ATTENTE_TOURS / 2 )) i compte=0
  (( essais > 0 )) || essais=1
  for ((i = 0; i < essais; i++)); do
    compte=$(tours_en_cours) \
      || die "baux des tours illisibles (base ameesh) : impossible de prouver la fin des tours, agents à ne pas arrêter"
    [[ $compte =~ ^[0-9]+$ ]] || die "compte de tours invalide « $compte » : agents à ne pas arrêter"
    if (( compte == 0 )); then
      printf '0'
      return 0
    fi
    (( i + 1 < essais )) && sleep 2
  done
  printf '%s' "$compte"
  return 1
}

# Attend qu'un candidat synchrone non marqué partante soit en flux et rattrapé
# ; imprime les noms non marqués rattrapés, ou rien en cas de dépassement. Une
# candidate marquée ne peut pas servir d'ancre : son arrêt est décidé et elle
# peut disparaître juste après, laissant ANY 1 sans standby (B de revue
# #8557).
attendre_rattrapage_non_marque() {
  local essais=$(( ATTENTE_REVEIL / 2 )) i
  (( essais > 0 )) || essais=1
  for ((i = 0; i < essais; i++)); do
    rattrapes_non_marques && return 0
    (( i + 1 < essais )) && sleep 2
  done
  return 1
}

# Une seule lecture, sans attente : imprime les candidates non marquées en flux
# et rattrapées, ou rend 1 s'il n'y en a aucune.
rattrapes_non_marques() {
  local rattrapes nom
  local -a retenus=()
  rattrapes=$(sync_candidats_rattrapes || true)
  while IFS= read -r nom; do
    [[ -n $nom ]] || continue
    est_partant "$nom" && continue
    retenus+=("$nom")
  done <<< "$rattrapes"
  (( ${#retenus[@]} )) || return 1
  printf '%s\n' "${retenus[@]}"
}

# Attend que NOM précisément soit en flux et rattrapée : c'est la confirmation
# de son retour, qui autorise à effacer sa seule marque. Imprime tous les noms
# rattrapés, ou rien en cas de dépassement.
attendre_rattrapage_de() {
  local cible=$1 essais=$(( ATTENTE_REVEIL / 2 )) i rattrapes=""
  (( essais > 0 )) || essais=1
  for ((i = 0; i < essais; i++)); do
    rattrapes=$(sync_candidats_rattrapes || true)
    if grep -qxF -- "$cible" <<< "$rattrapes"; then
      printf '%s' "$rattrapes"
      return 0
    fi
    (( i + 1 < essais )) && sleep 2
  done
  return 1
}

entrer() {
  exiger_primaire

  # #8557 : arrêt d'une seule réplique. Si une autre candidate que NOM est en
  # flux et rattrapée et n'est pas marquée partante, ANY 1 reste satisfait
  # sans elle : aucun geste, aucun rechargement. La sauvegarde n'est pas
  # requise pour ce non-geste (la durabilité reste portée par l'autre
  # candidate). NOM est marquée partante pour que l'entrée de l'autre réplique
  # vide la liste même si NOM est encore visible en flux (B1 de revue), et sa
  # marque reste jusqu'à ce que son propre sortir --pour NOM confirme son
  # retour ; une marque non écrite fait échouer l'entrée, donc le worker
  # n'arrête rien.
  if [[ -n $pour ]]; then
    charger_partants
    autres=$(sync_candidats_rattrapes_sauf "$pour")
    autre=""
    if [[ -n $autres ]]; then
      while IFS= read -r nom; do
        [[ -n $nom ]] || continue
        if est_partant "$nom"; then
          log "veille : $nom déjà partante, ignorée comme autre candidate pour $pour"
          continue
        fi
        autre=$nom
        break
      done <<< "$autres"
    fi
    if [[ -n $autre ]]; then
      marquer_partant "$pour"
      consigner_non_requis "$autre"
      return 0
    fi
  fi

  if (( veille )); then
    sync_avant=$(valeur_veille sync_avant || true)
    sauvegarde=$(valeur_veille sauvegarde || true)
    raison_etat=$(valeur_veille raison || true)
    log "mode veille déjà actif : vérification de la liste synchrone et des tours"
  else
    sync_avant=$(psql_local -tAc 'SHOW synchronous_standby_names') \
      || die "synchronous_standby_names illisible : veille refusée"
    if [[ -n $sans_sauvegarde ]]; then
      sauvegarde="sans: $sans_sauvegarde"
      info "sauvegarde logique non vérifiée (--sans-sauvegarde) : $sans_sauvegarde"
    else
      sauvegarde=$(trouver_sauvegarde) \
        || die "aucune sauvegarde logique de moins de $((SAUVEGARDE_MAX_AGE_S / 3600)) h dans $SAUVEGARDES_DIR : lancer deploy/serveur/sauvegarder-base.sh, ou --sans-sauvegarde <raison>"
      log "sauvegarde logique : $sauvegarde"
    fi
  fi

  # Le marqueur est posé avant la configuration : le fragment le lit et vide
  # la liste, même si un candidat est encore en flux. Une entrée fraîche est
  # annulée par le trap EXIT si la suite échoue (les agents ne sont pas
  # arrêtés) ; une entrée déjà en veille n'est jamais défaite.
  (( veille )) || nouvelle_entree=1
  consigner veille "?" "en-cours"
  marqueur_pose=1
  ecrire_fichier "$CONF_FRAGMENT" 0644 "$(fragment_conf)"
  controler_configuration
  pg_ctlcluster "$PG_VERSION" main reload
  log "configuration rechargée (pg_ctlcluster $PG_VERSION main reload)"

  apres=""
  for ((i = 0; i < 5; i++)); do
    apres=$(psql_local -tAc 'SHOW synchronous_standby_names' || true)
    [[ -z $apres ]] && break
    sleep 1
  done
  if [[ -n $apres ]]; then
    sync_apres=$apres
    resultat_echec="echec-gestionnaire"
    consigner veille "?" "echec-gestionnaire"
    die "synchronous_standby_names=$apres après rechargement : un autre gestionnaire (Patroni ?) tient la liste ; veille refusée, agents à ne pas arrêter"
  fi

  if [[ -n $pour ]]; then
    # #8557 : le quiesce et le contrôle des runners de l'hôte par le
    # vm_adapter tiennent lieu de l'attente des tours du mesh ; l'arrêt d'une
    # seule réplique ne doit pas dépendre du travail des autres hôtes.
    tours_consigne="non-attendu"
    log "veille : tours du mesh non attendus (--pour $pour) ; le quiesce de l'hôte par vm_adapter en tient lieu"
  else
    if ! restants=$(attendre_tours); then
      tours_echec=$restants
      resultat_echec="tours-restants"
      consigner veille "$restants" "tours-restants"
      die "tours encore en cours ($restants) après ${ATTENTE_TOURS}s : ne pas arrêter les agents (entrée annulée, liste synchrone rétablie)"
    fi
    tours_consigne="0"
  fi
  # La liste est vide : la marque de partante est posée maintenant. Un échec
  # d'écriture fait échouer l'entrée (le worker n'arrête pas) ; sur une entrée
  # fraîche le trap rétablit la liste et le marqueur d'état.
  if [[ -n $pour ]]; then
    marquer_partant "$pour"
  fi
  consigner veille "$tours_consigne" "ok"

  log "veille : synchronous_standby_names vidé (avant : ${sync_avant:-aucun})"
  if [[ -n $pour ]]; then
    log "veille : sauvegarde : ${sauvegarde:-?} ; consigné dans $VEILLE_ETAT ; le déclencheur peut arrêter $pour"
  else
    log "veille : tours en cours : 0 ; sauvegarde : ${sauvegarde:-?}"
    log "veille : consigné dans $VEILLE_ETAT ; le déclencheur peut arrêter les agents"
  fi
}

# Rétablit la liste synchrone au réveil : retire le marqueur de veille, réécrit
# le fragment, recharge et relit. Pose sync_apres. Si la liste reste vide,
# revient à l'état veille et échoue (die).
retablir_liste() {
  local i apres=""
  retirer_mode_veille
  ecrire_fichier "$CONF_FRAGMENT" 0644 "$(fragment_conf)"
  controler_configuration
  pg_ctlcluster "$PG_VERSION" main reload
  log "configuration rechargée (pg_ctlcluster $PG_VERSION main reload)"
  for ((i = 0; i < 5; i++)); do
    apres=$(psql_local -tAc 'SHOW synchronous_standby_names' || true)
    [[ -n $apres ]] && break
    sleep 1
  done
  if [[ -z $apres ]]; then
    # Revenir à l'état veille plutôt que laisser un marqueur « actif » mentir :
    # la liste vide est sûre (aucun COMMIT bloqué), la veille sera rejouée.
    sync_apres=""
    consigner veille "0" "echec-reveil"
    ecrire_fichier "$CONF_FRAGMENT" 0644 "$(fragment_conf)"
    pg_ctlcluster "$PG_VERSION" main reload
    die "synchronous_standby_names toujours vide après le réveil : état de veille conservé, réplique en flux non confirmée"
  fi
  sync_apres=$apres
}

sortir() {
  exiger_primaire

  if (( !veille )); then
    # Hors veille, aucun geste sur la liste. Un sortir --pour NOM reste une
    # confirmation de retour : NOM doit être observée en flux et rattrapée,
    # comme en veille, sinon le geste échoue et sa marque (donc sa dette côté
    # vm_adapter) est conservée pour un rejeu. Celles des autres hôtes
    # restent : leur arrêt peut encore être en cours. Sans --pour, aucune
    # marque n'est retirée (le sortir d'un hôte ne confirme jamais le retour
    # d'un autre).
    if [[ -n $pour ]]; then
      charger_partants
      if ! rattrapes=$(attendre_rattrapage_de "$pour"); then
        flux=$(sync_candidats_en_flux || true)
        die "retour de $pour non confirmé après ${ATTENTE_REVEIL}s : $pour n'est pas en flux et rattrapée (en flux : ${flux:-aucune}) ; mode veille inactif, sa marque et sa dette de sortie sont conservées"
      fi
      if ! demarquer_partant "$pour"; then
        die "retour de $pour confirmé (en flux et rattrapée), mais sa marque n'a pas pu être retirée : sa marque et sa dette de sortie sont conservées pour rejeu"
      fi
      log "mode veille inactif : retour de $pour confirmé (en flux et rattrapée), sa marque est retirée ; les marques des autres hôtes sont conservées"
    else
      log "mode veille inactif : rien à rétablir (aucune marque retirée)"
    fi
    return 0
  fi
  charger_partants
  sync_avant=$(valeur_veille sync_avant || true)
  sauvegarde=$(valeur_veille sauvegarde || true)
  raison_etat=$(valeur_veille raison || true)

  if [[ -n $pour ]]; then
    if ! rattrapes=$(attendre_rattrapage_de "$pour"); then
      flux=$(sync_candidats_en_flux || true)
      # #11260 : NOM ne revient pas (slot perdu, réplique hors flux), mais une
      # autre candidate non marquée est en flux et rattrapée. Une candidate
      # non marquée n'est pas en cours d'arrêt (tout arrêt par le worker passe
      # par entrer --pour, qui la marque) : elle peut porter ANY 1, comme pour
      # le sortir global. On rétablit donc la liste avec elle au lieu de la
      # laisser vide sans échéance. Le retour de NOM reste non confirmé : sa
      # marque et sa dette de sortie sont conservées, et le code 3 fait
      # rejouer le worker, hors veille cette fois (branche sans geste sur la
      # liste).
      if autres=$(rattrapes_non_marques); then
        retablir_liste
        consigner actif "0" "reveil-partiel"
        printf 'ERREUR : %s\n' "retour de $pour non confirmé après ${ATTENTE_REVEIL}s : $pour n'est pas en flux et rattrapée (en flux : ${flux:-aucune}) ; liste synchrone rétablie avec $(printf '%s' "$autres" | paste -sd, -) ($sync_apres) ; sa marque et sa dette de sortie sont conservées" >&2
        exit 3
      fi
      sync_apres=""
      consigner veille "0" "reveil-incomplet"
      die "retour de $pour non confirmé après ${ATTENTE_REVEIL}s : $pour n'est pas en flux et rattrapée (en flux : ${flux:-aucune}) ; aucune autre réplique non marquée rattrapée : liste synchrone laissée vide, sa marque et sa dette de sortie sont conservées"
    fi
    # B de revue cx2 (#49205) : l'effacement de la marque fait partie de la
    # confirmation. S'il échoue, on échoue avant de rétablir la liste : la
    # veille reste active (liste vide), la marque et la dette de sortie
    # restent, et le worker rejoue.
    if ! demarquer_partant "$pour"; then
      sync_apres=""
      consigner veille "0" "reveil-marque-non-retiree"
      die "retour de $pour confirmé (en flux et rattrapée), mais sa marque n'a pas pu être retirée : liste synchrone laissée vide, sa marque et sa dette de sortie sont conservées pour rejeu"
    fi
  elif ! rattrapes=$(attendre_rattrapage_non_marque); then
    flux=$(sync_candidats_en_flux || true)
    sync_apres=""
    consigner veille "0" "reveil-incomplet"
    die "aucune réplique non marquée rattrapée après ${ATTENTE_REVEIL}s (en flux : ${flux:-aucune}) : liste synchrone laissée vide, marques conservées, agents à vérifier avant de rétablir"
  fi

  retablir_liste
  consigner actif "0" "ok"

  log "réveil : réplique(s) rattrapée(s) : $(printf '%s' "$rattrapes" | paste -sd, -)"
  log "réveil : synchronous_standby_names rétabli : $sync_apres"
  if [[ -n $pour ]]; then
    log "réveil : retour de $pour confirmé, sa marque de partante levée ; les marques des autres hôtes sont conservées"
  else
    log "réveil : aucune marque retirée (une marque n'est effacée que par le sortir --pour de son hôte)"
  fi
  log "réveil : consigné dans $VEILLE_ETAT ; le déclencheur peut rendre les agents"
}

case $action in
  entrer) entrer ;;
  sortir) sortir ;;
esac
