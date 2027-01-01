# SPDX-License-Identifier: AGPL-3.0-only
"""Le débit du mesh, mesuré sur les jalons (`ameesh debit`, canon 24/10/2026).

L'auditeur commence chaque passage par le débit ; le canon
(`processus/lots.md`, « Un goulot se résout sans l'owner ») nomme ce qu'il
mesure : lots en `qa` et en `blocked` par âge, relectures désignées sans
verdict par relecteur, avis bloquants que l'auteur n'a pas traités, holds et
réveils, agents au repos avec du travail dû, tours et fusions par heure,
durée des runs de CI. La mesure est **lue sur les jalons** — gels, avis,
fusions, journal — et **jamais sur les colonnes d'un lot** : `state`,
`reviewer`/`reviewers`, `wake_at` et `updated_at` peuvent être périmés, et
c'est l'erreur de l'avatar du 24/10 à 03:20Z (un lot annoncé « en attente de
relecture » alors que la colonne `reviewer` ne nommait personne de courant).

Ce module sépare la lecture (SQL, `read`) du calcul (`build`), pour que le
calcul soit témoin-testable sans base. Il ne calcule **pas** un second avis
dû : la désignation est relue dans les marques du dernier gel
(`review-designation:` / `review-designation-carried:` /
`review-designation-continued:`), les désignations et
retraits manuels (`reviewer X designated|removed`) et les verdicts qui portent
sur la tête gelée — la même règle que #3033, sans sa colonne.

Sortie : un schéma stable `ameesh-debit/1` en `--json`, un tableau court en
texte. `--check` sort 2 quand une attente de plus de `--threshold` (2 h par
défaut) **qui ne dépend pas d'un humain** reste sans geste : le passage de
l'auditeur ne peut pas dire « rien à signaler » dans ce cas. Les attentes
humaines explicites (geste owner, go encore requis, décision owner due ou non
signée, retour de l'owner, login/2FA, lot `waiting_human`) sont listées à part
et ne font pas sortir 2 : le canon ne vise que les attentes d'agent. Une
simple mention d'une règle ou d'une consigne de l'owner ne suffit pas, et un
`hold_undeployed` n'est humain que si une demande `ameesh decide` ouverte cite
le lot (champ `lot` ou `#N` de son texte, #11479). #3447 : les lots réservés à un exécutant
externe déclaré (`external_executor`) sont, de même, listés à part (« attentes
externes ») : ce n'est ni un lot sans assigné ni une attente d'agent, et ce
n'est pas `--check` qui la pousse. #6105 : pour un `system:…` déclaré, la
ligne nomme son responsable humain et la relance s'adresse à lui ; une
déclaration retirée marque la ligne et renvoie la réservation au pilote, au
lieu de laisser une attente orpheline. #3498 : un hold peut nommer son exécutant
externe et le geste attendu (`hold: attente avatar : …`,
`hold: attente owner : …`) ; le débit le range dans les mêmes « attentes
externes », avec une relance à cet exécutant — à l'échéance déclarée
(`(due 2026-10-25 12:00 UTC)`), sinon après le seuil du débit — et non à
l'agent. Une attente externe, même échue, ne fait pas sortir `--check` 2 : le
rapport la relance à chaque passage. #3773 : le hold peut aussi déclarer un
tiers extérieur sans nommer l'avatar ni l'owner (`hold: attente externe :
revue Apple`) ; le débit le range dans les mêmes « attentes externes », avec
la même relance à l'échéance ou au seuil. #4235 : un hold de pilote peut
déclarer une **fenêtre d'observation** — une attente voulue et datée
(`hold: fenêtre : …`, échéance armée par `--wake-at`) ; jusqu'à l'échéance,
le débit la range dans `window_waits`, hors `slow_waits`, et `--check` ne
sort pas 2 : rien n'est actionnable avant. À l'échéance, le hold redevient
une attente ordinaire et le réveil échu la signale. #11640 : la fenêtre
posée d'office par la passe de découpage sur un hold sans lot attendu
(`split hold window:`) vaut celle du pilote, pour ce hold. #6089 : un hold de pilote
sur un lot que le quorum a validé (il survit à la transition, #5758) est une
attente `hold_validated`, jamais humaine : au-delà du seuil compté depuis la
validation (ou un hold reposé depuis), `--check` sort 2. #10167 : le hold de
l'assigné posé avec son propre réveil (`hold: … --wake-at`, même auteur,
échéance à moins de `planned_waits.SELF_WAKE_MAX_S`) est rangé de même dans
`window_waits` (`hold_wake`) jusqu'au réveil. #11699 : un hold qui nomme
exactement un hôte du registre (pas d'alias) à l'arrêt normal, `idle-drained`
ou `returning` prises fermées, est rangé dans `window_waits`
(`hold_host_drained`) tant que ces prises restent fermées ; l'échéance est le
réveil armé du lot, sinon le retour de l'hôte. Au retour, le hold redevient
une attente ordinaire. Un lot à plusieurs détenteurs de
hold n'a qu'une ligne d'attente ; les autres détenteurs sont dans
`other_holds`. #10410 : un hold posé sur un lot dont la livraison est
enregistrée (`merged`, `delivered` ou `promoted`) n'est jamais une attente
d'agent : son objet est passé. Il est listé à part (`residual_holds`, « le
lever »), hors `slow_waits` et hors `--check` ; seul un hold de déploiement
(`hold_undeployed`) garde son signal, le contenu livré n'étant pas encore en
staging (canon §11 bis). #11053 : un hold n'est actif que s'il n'est suivi ni
d'une levée, ni d'un rendu à la file, ni d'un changement d'assigné ; le débit
relit le journal complet du lot, le flux ciblé des holds ne voyant que les
transitions et les notes hold/levée. #11695 : une attente `qa_designation`
portant sur la provenance d'un auteur et couverte par une décision owner
ouverte qui cite le lot ou le commit est listée dans `decision_waits`, hors
`slow_waits` et hors `--check`, comme un hold qui cite une décision.

Un lot relu (tous ses avis rendus) dont `branch_target` est la branche d'un
autre lot **ouvert** n'est pas une attente de paquet : il ne peut entrer
qu'avec ce lot, dont le hold couvre déjà l'attente. Le rapport le marque
`depends_on` et ne produit ni `qa_merge` ni sortie 2 pour lui (#3437).
#6214 : un prérequis explicite (`ameesh work dependencies`) encore bloquant
suit la même règle — le lot n'est pas une attente de paquet, le rapport nomme
le prérequis (`depends_on`, `blocking_dependencies`) et `--check` ne sort 2
que si le prérequis lui-même dépasse son seuil. #6607 : un lot relu dont la
tête gelée porte des commits d'un autre lot ouvert absents de la cible, sans
dépendance déclarée (`stacked-undeclared`, même lecture que
`paquet-candidats`), n'est pas non plus une attente de paquet : la ligne
devient `stacked_undeclared`, nomme le parent (`depends_on`) et le geste de
l'auteur ou du pilote (déclarer la dépendance, ou rebaser). #7435 : un lot
relu déjà membre d'un **porteur de paquet non terminé à sa tête gelée** n'est
pas non plus une attente `qa_merge` : le paquet est sa voie d'atterrissage
(§11 bis/§12), le pilote n'a rien à relancer. Le rapport le classe
`in_packet` (niveau 0, hors `slow_waits`) ; un porteur terminé, en retenue
(`blocked`, `waiting_human`, #7445) ou une composition sur une autre tête,
laisse la ligne revenir. #8540 : un lot enrôlé dans un paquet de train
(`packet_allocated`, phase `_TRAIN_CARRYING`) est porté de la même façon ;
`in_packet` porte alors la génération de file et `in_train` nomme la cible du
train. Un train en pause, en drainage, invalidé ou terminé rend la ligne au
pilote. #10088 : un lot dont la fusion est constatée mais dont le critère
d'acceptation déclaré n'est pas vérifié (note « contenu fusionné, fermeture
retenue : critère d'acceptation non vérifié ») n'est pas non plus une attente
`qa_merge` : le geste dû est la mesure de son assigné, pas un nouveau paquet.
Le rapport le classe `criterion` (attente lente de l'assigné, hors panier) ;
une note « critère vérifié : <mesure> » (mesure non vide, #10203) postérieure
au gel rend la ligne au relevé suivant, qui ne ferme le lot qu'une fois le
commit fusionné actif en staging.

#3256 B : la section `capacity` (spec `docs/design/3256-debit-file.md` §3) —
agents réveillables au repos, heures-agent au repos, lots démarrables, lot de
découpage, perte au reset par compte. `--check` sort aussi 2 quand un projet
a au moins `file.repos_part` de ses agents réveillables au repos depuis
`file.repos_s` (bloc mécanique du canon) et qu'aucun lot de découpage n'a moins
d'une heure : une file vide n'est pas « rien à signaler ».

#11512 : `--check` sort aussi 2 sur un **arrêt silencieux**
(`silent_stops`, module `debit_silent`) : lot `validated` sans ligne
`merge_queue` sur une cible à file, sans paquet depuis 2 h sur une cible à
paquet, ou dont la branche a dépassé le gel ; lot `build` sous le hold de son
porteur dont la réponse est arrivée depuis 15 min ; lot `qa` sans verdict sur
son dernier gel depuis 75 min. Chaque ligne nomme le geste et qui le doit.
"""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle

import argparse
import datetime
import json
import math
import re
import statistics
import sys
import time
from typing import Any, Iterable, Mapping

from . import packet_deferral
from . import work_lifecycle
from .roles import AUDITOR_ROLES

SCHEMA = "ameesh-debit/1"

#: fenêtre par défaut du débit (tours et fusions par heure)
DEFAULT_HOURS = 6
#: une attente au-delà de ce seuil est un goulot (canon §9, 2 h)
DEFAULT_WAIT_S = 2 * 3600
#: fenêtre des durées de CI et seuil d'un run lent
DEFAULT_CI_HOURS = 24
DEFAULT_CI_SLOW_S = 30 * 60
#: bornes de lecture (une passe d'auditeur reste une lecture)
MAX_ITEMS = 2000
MAX_CI_RUNS = 500
MAX_JOB_RUNS = 5
#: profondeur du journal ramené pour une lecture : les marques de désignation
#: et les holds/wakes des lots actifs ; les lots terminaux sont écartés.
EVENT_DAYS = 60
#: marque d'une désignation automatique (`_sync_reviewers` la relit) ; #8118 :
#: la continuation d'un regel à relecteurs inchangés est la désignation du gel,
#: elle porte le même JSON (`state`, `required`, `reviewers`, `authors`).
_MARK = re.compile(
    r"^review-designation(?:-carried|-continued)?:(\d+):(\d+):\s*(\{.*\})\s*$",
    re.S)
_MARK_NONE = re.compile(r"^review-designation-none:(\d+):(\d+):")
#: #7804 : l'état effectif d'une désignation n'est pas toujours dans la marque
#: JSON du gel. Un plancher non couvert (`review-designation-floor:… not
#: covered`), une désignation impossible (`review-designation-unavailable:`) et
#: le rafraîchissement de canon (`review-canon-refresh:… notice/checked`) disent
#: `waiting`/`unavailable` et leur cause. Les ignorer laissait la marque de
#: report (`carried`) ou des verdicts reportés passer pour un quorum : le lot
#: sortait `qa_merge` au lieu de « désignation en attente » (témoin Nexlink
#: #7678, `author provenance unknown`).
_FLOOR_WAIT = re.compile(
    r"^review-designation-floor:(\d+):(\d+):(\d+):\s*review floor \d+ "
    r"not covered at freeze #(\d+):\s*(.*?);\s*kept:\s*(.*)$", re.S)
_DESIGNATION_UNAVAILABLE = re.compile(
    r"^review-designation-unavailable:(\d+):(\d+):\s*automatic reviewer "
    r"designation not computed:\s*(.*)$", re.S)
_CANON_REFRESH = re.compile(
    r"^review-canon-refresh:(\d+):(\d+):[0-9a-fA-F]+:(notice|checked):\s*"
    r"canon policy rechecked:\s*([^;]+);\s*(.*)$", re.S)
_MARK_MANUAL = re.compile(r"^review-designation-manual:(\d+):(\d+):")
#: la provenance inconnue, telle que la désignation la dit (marque #1617,
#: plancher #3557, rafraîchissement #7624) : la famille d'un auteur ne peut pas
#: être prouvée, donc aucune famille n'est éligible pour un nouvel avis.
_PROVENANCE_UNKNOWN = re.compile(
    r"author\s+provenance\s+unknown|provenance\s+inconnue", re.I)
_PROVENANCE_SHAS = re.compile(
    r"author\s+provenance\s+unknown for \d+ commit\(s\) of the frozen range:\s*"
    r"([0-9a-f]{7,40}(?:,\s*[0-9a-f]{7,40})*)", re.I)
_MANUAL = re.compile(r"^reviewer\s+(.+?)\s+(designated|removed)\s*$")
_WAKE = re.compile(r"^wake\s*:\s*(.*)$", re.I)
_WAKE_DELIVERED = re.compile(r"scheduled wake delivered", re.I)
_DUE = re.compile(r"\(due\s+([0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}"
                  r"(?::[0-9]{2})?(?:\s+[A-Za-z][A-Za-z0-9_/+-]*)?)\)")
_PROGRAMMED = re.compile(r"\[réveil programmé\s*:\s*([^\]]+)\]", re.I)
# #7316 : un triplet au sein d’une IPv4 ne désigne pas une version.
_VERSION = re.compile(r"(?<![\d.])\b(\d+)\.(\d+)\.(\d+)\b(?!\.\d)")
#: une retenue qui attend un déploiement (#3497) : « pas/non/jamais déployé »,
#: le verbe (« reste à déployer main »), et le nom dans une formule d'attente
#: (« attente du déploiement », « inerte jusqu'au déploiement ») ou de
#: constat. « déploiement » seul ne suffit pas : un compte rendu d'avatar
#: (« vidage de déploiement 06:02Z ») n'est pas une retenue.
_UNDEPLOYED = re.compile(
    r"(?:pas|non|jamais)(?:\s+encore)?\s+d[ée]ploy[ée]e?s?"
    r"|\bd[ée]ployer\b"
    r"|\b(?:à|reste[nt]?|attend(?:s|re|ons|ent)?|attente|en\s+attente|"
    r"jusqu'au|avant|après|dès)\b[^.;]{0,60}\bd[ée]ploiement\b"
    r"|\bd[ée]ploiement\s+(?:constat[ée]e?|non\s+constat[ée]e?|à\s+faire|"
    r"attendu|requis|dû|pas\s+fait)\b", re.I)
#: #7847 : un `#N` cité par une retenue (lot, PR, ticket). Seul un lot lu peut
#: prouver la fusion ; un numéro de PR ou de ticket ne résout aucun lot.
_CITED_LOT = re.compile(r"(?<![\w/])#([1-9][0-9]*)\b")
_DEVICE_TOKEN = re.compile(r"`([^`]+)`")
_DEVICE_PHRASE = re.compile(r"\b((?:Mac|PC|portable|ordinateur)\s+de\s+[A-ZÉÈÀÂÎÔÛ][\w-]+)",
                            re.I)
_DEVICE_RANGE = re.compile(r"du\s+(\d{2})/(\d{2})/(\d{4})\s+au\s+(\d{2})/(\d{2})/(\d{4})")
_DEVICE_LINE = re.compile(r"Appareils indisponibles en vigueur\s*:\s*(.+?)(?:\.\s|\n|$)",
                          re.I | re.S)
_FR_MONTHS = {"01": 1, "02": 2, "03": 3, "04": 4, "05": 5, "06": 6,
              "07": 7, "08": 8, "09": 9, "10": 10, "11": 11, "12": 12}

#: gestes de niveau 1 (canon §2/§9) : le texte que l'auditeur colle dans son
#: rapport pour chaque attente ; un geste de niveau 2 est nommé pour le pilote.
GESTURES = {
    "review": "relancer le relecteur {who} avec la liste de ses avis dus "
              "(le débit la porte : `agent-mail send {who} \"…\" --lot {lot}`) ; "
              "au repos, le réveiller (`ameesh resume {who}`), sinon redésigner "
              "(`ameesh work reviewer {lot} <agent>`)",
    "no_reviewer": "désigner un relecteur d'une autre famille "
                   "(`ameesh work reviewer {lot} <agent>`)",
    "review_family_paused_decided":
        "pause de famille couverte par la décision owner {decisions} jusqu'au "
        "{until} : aucun geste avant l'échéance ; à cette date, l'attente "
        "redevient ordinaire (canon §9)",
    #: #10328 : lot retenu, quorum suspendu à une famille en pause.
    "review_family_paused_resume":
        "avis dus chez la famille en pause {families}, sans autre famille "
        "admise : aucun geste avant la reprise ({due}) ; à cette date, "
        "l'attente redevient ordinaire",
    #: #8320 : le créneau vient de `packets.cutoffs` (mechanics) ; sans
    #: cadence déclarée, le paquet suit la fusion du paquet en cours.
    "qa_merge": "lot relu, en attente du paquet : rappeler au pilote de le ranger "
                "dans le paquet de {slot} (canon §11 bis)",
    #: #10406 : un lot du canon (dépôt manaty/home) ne passe par aucun paquet ;
    #: sa PR se fusionne à la tête gelée par le pilote (canon §2).
    "canon_merge": "lot du canon relu, hors paquet : le pilote fusionne la PR "
                   "du canon à la tête gelée {sha} (`gh pr merge "
                   "--match-head-commit <tête gelée>`, canon §2)",
    #: #10723 : un report déterministe (réservation de migration ou note
    #: `Hors paquet` motivée) n'est pas une attente de paquet : le geste est
    #: porté par le lot bloquant, pas par le pilote du lot reporté.
    "blocked_by": "bloqué par #{blocker} : l'attente de ce lot est portée par "
                  "le lot bloquant #{blocker} (sa fusion ou le paquet qui le "
                  "porte) — ne pas relancer le pilote pour le ranger dans un "
                  "paquet",
    "qa_merge_no_slot": "lot relu, en attente du paquet : rappeler au pilote de "
                        "le ranger dans le paquet suivant, dès la fusion du "
                        "paquet en cours (canon §11 bis)",
    #: #10088 : la fusion est constatée mais la clôture est retenue ; le geste
    #: dû est la mesure de l'assigné, pas un nouveau paquet (canon §5).
    "criterion": "contenu fusionné, critère d'acceptation non vérifié : "
                 "l'assigné {who} mesure et consigne "
                 "(`ameesh work note {lot} \"critère vérifié : <mesure>\"`) ; "
                 "le relevé suivant ferme le lot",
    "qa_designation": "désignation en attente : {cause} — traiter la cause puis "
                      "relancer la désignation (`ameesh work reviewers {lot} "
                      "--apply`)",
    #: #11695 : la provenance bloquée est déjà soumise à une décision owner
    #: ouverte qui cite le lot ou le commit : aucun geste d'agent avant elle.
    "qa_designation_decision":
        "désignation en attente : {cause} — décision owner {decisions} en "
        "attente sur ce lot ou ce commit : aucun geste d'agent avant la "
        "réponse ; la décision a sa propre relance",
    "blocking_review": "relancer l'auteur {who} sur l'avis bloquant ; sans "
                       "mouvement, le pilote réassigne (canon §9 ×2)",
    "blocking_review_decision":
        "correctif prêt, décision owner {decision} en attente (échéance "
        "{until}) : aucun geste d'agent avant la réponse ; la décision a sa "
        "propre relance",
    "hold_device": "hold sans objet : demander au pilote de le lever (appareil "
                   "déclaré indisponible, canon §12)",
    "hold_undeployed": "composant hors staging non posé : demander la pose à "
                       "son exécutant déclaré (geste root) ; levée "
                       "automatique par la sonde, la borne ou le lot de pose "
                       "(canon §11 bis)",
    "hold": "relancer le détenteur du hold ({who}) ; s'il est sans objet, "
            "demander sa levée au pilote",
    #: #11116 : une attente externe posée par un non-pilote est refusée
    #: (#3498) ; son détenteur ne peut que la réécrire, le geste va au pilote.
    "hold_external_pilot": "attente externe déclarée par {holder}, pas un "
                           "pilote (#3498) : le pilote {who} la reprend à son "
                           "nom (`hold: attente {executor} : {gesture}`) ou "
                           "la lève si elle est sans objet",
    #: #10410 : le hold d'un lot livré n'a plus d'objet ; le geste est de le
    #: lever, jamais de relancer un agent sur un travail déjà livré.
    "hold_residual": "lot livré : le hold n'a plus d'objet ; le lever "
                     "(`unhold: <raison>` par son détenteur, ou par un pilote "
                     "pour toute la retenue), sans relancer personne",
    "hold_validated": "avis acquis, lot validé sous un hold de pilote : "
                      "demander à {who} si le hold tient encore, le lever "
                      "(`unhold:`) ou en redire la cause (`hold:`) (#6089)",
    "hold_external": "relancer {actor} sur le geste attendu : {gesture} "
                     "(attente externe déclarée, pas un agent à assigner ; "
                     "canon §10)",
    "hold_external_third": "suivre le tiers extérieur sur le geste attendu : "
                           "{gesture} (attente externe déclarée, pas un agent "
                           "à assigner ; relancer le pilote à l'échéance, "
                           "canon §10)",
    "hold_window": "fenêtre voulue et datée : aucune relance avant le {due} ; "
                   "à l'échéance, {motif}",
    "wake_overdue": "réveiller l'assigné : le réveil programmé est échu",
    #: #10760 : le runner reporte le réveil tant que la porte humaine du lot
    #: est ouverte (#8285) ; l'attente est celle de l'humain.
    "wake_human_gate": "attendre {executor} ({gesture}) : le runner reporte "
                       "le réveil jusqu'à la réponse",
    #: #10760 : un lot rendu à la file garde son `wake_at` ; aucun réveil ne
    #: part sans assigné (`due_wakes`).
    "wake_orphan": "réveil armé sans assigné : désarmer (`ameesh work wake "
                   "{lot} --cancel`) ou réassigner le lot",
    #: #10392 : le détenteur d'un hold est sur un hôte dont les claims sont
    #: fermés — le relancer n'ouvrira aucun tour, le geste est de réaffecter.
    "hold_unreachable": "réaffecter : l'hôte {host} de {who} a les claims fermés "
                        "depuis {age} ({reason}) — relancer le détenteur est "
                        "inopérant ; le pilote réaffecte le lot "
                        "(`ameesh work assign {lot} <agent>`)",
    #: #11699 : le hold nomme un hôte du registre à l'arrêt normal (burst
    #: `idle-drained`, ou retour pas encore acquitté) : le lot attend son
    #: retour, pas un agent. Aucune relance tant que les prises sont fermées.
    "hold_host_drained": "attendre le retour de l'hôte {host} ({mode}, prises "
                         "fermées depuis {age}) : aucune relance avant {due} ; "
                         "au retour, le hold redevient une attente ordinaire",
    #: #10392 : même lecture pour un réveil échu : l'assigné ne peut pas lire.
    "wake_unreachable": "réaffecter : l'hôte {host} de l'assigné a les claims "
                        "fermés depuis {age} ({reason}) — le réveil échu ne peut "
                        "ouvrir aucun tour ; le pilote réaffecte le lot "
                        "(`ameesh work assign {lot} <agent>`)",
}


def _external_gesture(declared: Mapping[str, Any]) -> str:
    """Le geste affiché pour une attente externe (#3498, #3773).

    Un exécutant nommé (avatar, owner) se relance ; un tiers extérieur
    (`externe`) se suit, et la relance va au pilote."""
    if str(declared.get("executor") or "") == "externe":
        return GESTURES["hold_external_third"].format(
            gesture=declared.get("gesture") or "")
    actor = "l'avatar" if declared.get("executor") == "avatar" else "l'owner"
    return GESTURES["hold_external"].format(
        actor=actor, gesture=declared.get("gesture") or "")


def _window_gesture(declared: Mapping[str, Any], due: str | None) -> str:
    """Le geste affiché pour une fenêtre d'observation (#4235).

    Le motif est cité, borné : c'est ce qui est attendu à l'échéance ; le
    texte complet reste dans `cause`."""
    motif = " ".join(str(declared.get("motif") or "").split())
    if len(motif) > 200:
        motif = motif[:199].rstrip() + "…"
    return GESTURES["hold_window"].format(due=due or "?", motif=motif)


def _paused_review_gesture(name: str, reason: str) -> str:
    """Le geste d'un avis dû chez un relecteur en pause (#6664/#6667).

    Le débit ne prescrit pas de le relancer — même dans une attente mixte
    où d'autres relecteurs sont actifs : le pilote porte le geste, désigne
    un autre relecteur ou attend la levée."""
    return ("relecteur %s en pause (%s) : pilote, désigner un autre "
            "relecteur ou attendre la levée" % (name, reason))


class DebitError(ValueError):
    """Une lecture ou une option refusée."""


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split()).casefold()


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))


def _age(now: float, ts: float | None) -> float | None:
    return None if ts is None else max(0.0, float(now) - float(ts))


def _age_label(seconds: float | None) -> str:
    """#10392 : un âge lisible, jamais une durée inventée sans mesure."""
    return "un temps inconnu" if seconds is None else _duration(seconds)


def _with_release_state(closed: dict[str, dict],
                        listing: Iterable[Mapping[str, Any]]) -> dict[str, dict]:
    """#11699 : ajoute à chaque hôte fermé le `release_state` de sa ligne de
    cycle de vie (`idle-drained` : arrêt normal du burst, retour attendu)."""
    states = {str(row.get("host") or ""): row.get("release_state")
              for row in listing or ()}
    for host, info in closed.items():
        info["release_state"] = str(states.get(host) or "") or None
    return closed


def _version(text: str) -> tuple[int, int, int] | None:
    versions = _versions(text)
    return max(versions) if versions else None


def _versions(text: str) -> list[tuple[int, int, int]]:
    """Toutes les versions d'un texte : un hold peut nommer l'installée et la
    cible (« 1.20.0 → 1.21.0 ») ; c'est la plus haute qui dit le correctif dû."""
    return [tuple(int(part) for part in match.groups())  # type: ignore[misc]
            for match in _VERSION.finditer(str(text or ""))]


def installed_version() -> str:
    """La version du paquet qui exécute la commande (`ameesh --version`).

    `from . import version` rend la FONCTION `version()` de `__init__.py` (il
    n'y a pas de module `ameesh/version.py`) : l'appeler, jamais
    `version_mod.version()` — sinon l'AttributeError était avalée, la version
    restait « unknown » et `_version_gt` ne comparait jamais (#3292, constat
    auditeur du 24/10)."""
    try:
        from . import version
        return str(version())
    except Exception:  # noqa: BLE001 - une version illisible ne bloque pas
        return "unknown"


def _version_gt(left: tuple[int, int, int], right: tuple[int, int, int] | None) -> bool:
    return right is not None and left > right


def _probe_actor(name) -> bool:
    """L'acteur mécanique de la sonde de déploiement (#10658) ?"""
    from .undeployed_holds import ACTOR_PREFIX
    return str(name or "").startswith(ACTOR_PREFIX)


def _has_undeployed_hold(ident: int, holds, *, known, states,
                         milestones) -> bool:
    """#10439 : ce lot livré porte-t-il un hold de déploiement encore actif ?

    Un lot `delivered` n'est plus une attente d'agent (#10410), sauf pour un
    hold `hold_undeployed` : le contenu est livré, pas encore posé sur un
    composant hors staging. Il faut alors le lire au lieu de l'écarter comme
    un lot terminé."""
    for hold in (holds or {}).values():
        note = str(hold.get("note") or "")
        if not _UNDEPLOYED.search(note):
            continue
        if _cites_unmerged_fix(note, known=known, states=states,
                               milestones=milestones, own=ident):
            continue
        return True
    return False


def _cites_unmerged_fix(note: Any, *, known: Iterable[int],
                        states: Mapping[int, str | None],
                        milestones: Mapping[int, Iterable[Mapping[str, Any]]],
                        own: int | None = None) -> bool:
    """#7847 : le hold cite-t-il un lot lu qui n'est pas fusionné ?

    Un hold « correctif fusionné non déployé » n'est reconnu que si les `#N`
    qu'il cite ne contredisent pas la fusion. Un `#N` qui ne correspond à
    aucun lot lu (numéro de PR, ticket, lot hors de la fenêtre) ne prouve rien
    et ne fait pas basculer la ligne ; le lot retenu lui-même (`own`) est son
    sujet, jamais le correctif cité. Un lot lu dont un jalon ou l'état du
    journal dit la fusion (`merged`, `delivered`, `promoted`) la prouve ; un
    lot lu dans un autre état ne la prouve pas : le hold reprend le geste
    ordinaire, le sens sûr. Un état illisible ne conclut pas.
    """
    known = set(known)
    for match in _CITED_LOT.finditer(str(note or "")):
        ident = int(match.group(1))
        if ident == own or ident not in known:
            continue
        if states.get(ident) in lifecycle.DELIVERED:
            continue
        if any(str(mark.get("kind") or "") in ("merged", "delivered")
               for mark in milestones.get(ident, ())):
            continue
        if states.get(ident) is None:
            continue                    # aucun état lu : ne pas conclure
        return True
    return False


def _branch_name(value: Any) -> str:
    """La branche courte d'une ref (`origin/lot/x`, `refs/heads/lot/x`)."""
    name = str(value or "").strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def _target_lot(ident: int, item: Mapping[str, Any],
                open_branches: Mapping[tuple[str, str], Iterable[int]]) -> int | None:
    """Le lot ouvert dont `branch_target` est la branche, s'il existe (#3437).

    La comparaison est faite par projet quand il est connu : deux projets
    peuvent nommer la même branche. Un lot ne dépend jamais de lui-même."""
    target = _branch_name(item.get("branch_target"))
    if not target:
        return None
    app = str(item.get("app") or "")
    found: set[int] = set()
    for (branch_app, branch), lots in open_branches.items():
        if branch != target or (app and branch_app and branch_app != app):
            continue
        found.update(int(lot) for lot in lots if int(lot) != int(ident))
    return min(found) if found else None


def _same_sha(left: Any, right: Any) -> bool:
    """Deux têtes qui nomment le même commit (préfixe d'au moins 7)."""
    a, b = str(left or "").strip().lower(), str(right or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def _rows_by_lot(rows: Iterable[Mapping[str, Any]]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for row in rows or ():
        out.setdefault(int(row["work_item_id"]), []).append(dict(row))
    for values in out.values():
        values.sort(key=lambda r: (float(r.get("at_ts") or 0.0), int(r.get("id") or 0)))
    return out


# -- réveils -----------------------------------------------------------------

def parse_wake_due(text: str) -> float | None:
    """L'échéance d'une note de réveil : `... (due 2026-10-30 08:00 UTC)` ou
    `[réveil programmé: 2026-10-24 11:15 CEST]`.

    La note est écrite dans le fuseau de l'hôte qui a posé le réveil
    (`_wake_moment`), avec son abréviation. `UTC`/`GMT`, `CET`/`CEST` (le
    fuseau du canon) et l'heure locale sont lus ; une abréviation inconnue
    rend None, jamais une heure devinée."""
    found = _PROGRAMMED.search(text or "") or _DUE.search(text or "")
    if not found:
        return None
    raw = found.group(1).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M %Z",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M"):
        try:
            parsed = time.strptime(raw, fmt)
        except ValueError:
            continue
        zone = raw.split()[-1].upper() if " " in raw else ""
        if zone in ("UTC", "GMT"):
            return float(datetime.datetime(*parsed[:6],
                                            tzinfo=datetime.timezone.utc).timestamp())
        if zone in ("CET", "CEST"):
            offset = 1 if zone == "CET" else 2
            return float(datetime.datetime(*parsed[:6],
                                           tzinfo=datetime.timezone(
                                               datetime.timedelta(hours=offset)))
                         .timestamp())
        return float(time.mktime(parsed))
    return None


def wake_state(events: Iterable[Mapping[str, Any]]) -> dict | None:
    """Le réveil encore armé d'un lot, lu dans son journal (cause incluse).

    `ameesh work wake` écrit `wake: <pourquoi> (due …)`, la consommation écrit
    `wake: scheduled wake delivered …`, l'annulation `wake: cancelled …` ;
    `work note --wake-at` ajoute `[réveil programmé: …]` à sa note. La
    dernière écriture gagne. Rend `{due_ts, due, why, by, since, source}` ou
    None."""
    armed = None
    for event in sorted(events or (),
                        key=lambda e: (float(e.get("at_ts") or 0.0),
                                       int(e.get("id") or 0))):
        text = str(event.get("note") or "").strip()
        if not text:
            continue
        match = _WAKE.match(text)
        if match:
            body = match.group(1).strip()
            if _WAKE_DELIVERED.search(body) or body.lower().startswith("cancelled"):
                armed = None
                continue
            due = parse_wake_due(text)
            armed = {"due_ts": due, "due": _iso(due), "why": _WAKE_WHY.sub("", body).strip(),
                     "by": event.get("actor") or None,
                     "since": float(event.get("at_ts") or 0.0),
                     "source": "wake"}
            continue
        if _PROGRAMMED.search(text):
            due = parse_wake_due(text)
            armed = {"due_ts": due, "due": _iso(due),
                     "why": _PROGRAMMED.sub("", text).strip(),
                     "by": event.get("actor") or None,
                     "since": float(event.get("at_ts") or 0.0),
                     "source": "note"}
    return armed


_WAKE_WHY = re.compile(r"\s*\(due\s+[^)]*\)\s*$")


# -- appareils déclarés indisponibles ---------------------------------------

def parse_device_rule(text: str) -> dict:
    """La déclaration d'appareils indisponibles du canon (§12).

    Une seule phrase porte la règle : « Appareils indisponibles en vigueur :
    **Mac de Carina (`nx-carina`) et PC de Marco, du 23/10/2026 au
    30/10/2026** ». Rend `{names, phrases, start, end, error}` ; les noms sont
    pris dans les accents graves (`nx-carina`) et dans les tournures « Mac de
    X »/« PC de X ». Une date illisible ne devine rien : `error` le dit."""
    match = _DEVICE_LINE.search(str(text or ""))
    if not match:
        return {"names": [], "phrases": [], "start": None, "end": None,
                "error": "no `Appareils indisponibles en vigueur` line"}
    declaration = match.group(1)
    names = [n.strip() for n in _DEVICE_TOKEN.findall(declaration) if n.strip()]
    phrases = [" ".join(p.split()) for p in _DEVICE_PHRASE.findall(declaration)]
    start = end = None
    date = _DEVICE_RANGE.search(declaration)
    error = None
    if date:
        try:
            day, month, year, day2, month2, year2 = date.groups()
            start = datetime.date(int(year), _FR_MONTHS[month], int(day))
            end = datetime.date(int(year2), _FR_MONTHS[month2], int(day2))
        except (ValueError, KeyError):
            error = "unreadable unavailability dates"
    else:
        error = "no unavailability dates"
    if not names and not phrases:
        error = error or "no device named"
    return {"names": list(dict.fromkeys(names)), "phrases": list(dict.fromkeys(phrases)),
            "start": start, "end": end, "error": error}


def unavailable_devices(canons, now: float) -> dict:
    """Les appareils déclarés indisponibles à `now` : fiches Host du canon
    (`indisponible_jusqu_au`, #3070) et phrase de règle du §12.

    Rend `{names, phrases, sources, unreadable}`. Une déclaration illisible ou
    une fiche périmée ne lève aucune porte (comme `device_gates`) et est dite."""
    names: list[str] = []
    phrases: list[str] = []
    sources: list[str] = []
    unreadable: list[str] = []
    for canon in canons or ():
        for host in getattr(canon, "hosts", None) or ():
            try:
                if host.unavailable_at(now):
                    names.append(str(host.title))
                    sources.append("Host %s" % host.title)
            except Exception:  # noqa: BLE001 - une fiche illisible est dite
                unreadable.append("unreadable Host fiche %s" % getattr(host, "title", "?"))
        for process in getattr(canon, "processes", None) or ():
            body = str(getattr(process, "body", "") or "")
            if "Appareils indisponibles en vigueur" not in body:
                continue
            rule = parse_device_rule(body)
            today = datetime.date.fromtimestamp(float(now))
            active = rule["start"] is not None and rule["end"] is not None \
                and rule["start"] <= today <= rule["end"]
            if active:
                for name in rule["names"]:
                    if name not in names:
                        names.append(name)
                for phrase in rule["phrases"]:
                    if phrase not in phrases:
                        phrases.append(phrase)
                sources.append("canon %s" % (getattr(process, "title", "") or "Process"))
            if rule["error"]:
                unreadable.append("device rule: %s" % rule["error"])
    # Dédoublonnage sans perdre l'ordre, et phrases retirées des noms.
    unique = list(dict.fromkeys(n for n in names if n))
    phrases = list(dict.fromkeys(p for p in phrases if p))
    return {"names": unique, "phrases": phrases, "sources": list(dict.fromkeys(sources)),
            "unreadable": unreadable}


def match_device(text: str, devices: Mapping[str, Any]) -> str | None:
    """L'appareil déclaré indisponible nommé par un texte de hold, ou None."""
    haystack = _norm(text)
    for phrase in devices.get("phrases") or ():
        if _norm(phrase) in haystack:
            return phrase
    for name in devices.get("names") or ():
        if _norm(name) and _norm(name) in haystack:
            return name
    return None


# -- avis dus (calcul unique, sur les jalons) -------------------------------

def _latest_freeze(milestones: list[dict]) -> dict | None:
    freezes = [m for m in milestones if m.get("kind") == "frozen"]
    if not freezes:
        return None
    return max(freezes, key=lambda m: (float(m.get("at_ts") or 0.0),
                                       int(m.get("id") or 0)))


def _terminal_at(milestones: list[dict]) -> float | None:
    """L'instant du dernier jalon terminal (`merged`, `closed`, `delivered`).

    Un lot qui porte un de ces jalons n'est plus en revue : la colonne d'état
    n'est pas lue, et un gel écrit après la fusion (désordre de jalons observé
    sur des lots de septembre) ne rouvre pas une revue. Une correction
    `merged → build` est lue dans le journal (`_reopened`), jamais dans une
    colonne périmée."""
    moments = [float(m.get("at_ts") or 0.0) for m in milestones
               if m.get("kind") in ("merged", "closed", "delivered")]
    return max(moments) if moments else None


#: états d'une vraie reprise de revue : le lot retravaille sa tête
_OPEN_STATES = (lifecycle.REQUESTED, lifecycle.IN_PROGRESS, lifecycle.QA, lifecycle.VALIDATED)
#: #8396 : seuls ces états prouvent une reprise après un jalon terminal. Un
#: `validated` peut suivre la fusion sans reprise : la note d'entretien du
#: canon (`review-canon-refresh:…:checked:`) écrit l'état lu avant la fusion,
#: et le journal finit alors sur `validated` pour un lot livré.
_REWORK_STATES = (lifecycle.REQUESTED, lifecycle.IN_PROGRESS, lifecycle.QA)
#: états d'une retenue de fermeture : le contenu est déjà dans la cible
_CLOSURE_STATES = ("blocked", "waiting_human")
#: états terminaux (le jalon, pas seulement la colonne)
_TERMINAL_STATES = ("merged", "closed", "delivered")
#: états finis au journal (promu, fermé) : plus aucune attente (#3672)
_CLOSED_STATES = ("promoted", "delivered", "closed")
#: #8540 : les phases d'un train qui portent encore leurs membres enrôlés.
#: `paused` (CI rouge ou interaction), `draining` (issue terminale seulement),
#: `invalidated`, `landed` et `empty` ne les porteront plus : leur ligne
#: `qa_merge` doit revenir au pilote, comme pour un porteur en retenue (#7445).
_TRAIN_CARRYING = ("composing", "publishing", "ci-intent", "ci", "ready",
                   "promoting")


def _train_documents(db) -> list[tuple[dict, dict]]:
    """#10723 : les trains d'intégration et leur document, ou une erreur.

    Même lecture que `exploitation._train_documents` : chaque ligne de
    `integration_trains` est rendue avec son document JSON décodé, pour que
    le calcul du débit lise les `enrollment_deferred` du train (réservation
    de migration) sans deviner un état absent.
    """
    from . import storage

    out: list[tuple[dict, dict]] = []
    for row in storage.of(db).work.train_states() or ():
        document = row.get("document")
        if isinstance(document, str):
            try:
                document = json.loads(document)
            except ValueError:
                continue
        if isinstance(document, Mapping):
            out.append((dict(row), dict(document)))
    return out


def _train_packet_members(states, queue_rows) -> list[dict]:
    """#8540 : les lots enrôlés dans un paquet de train encore porteur.

    L'adhésion est le reçu `packet` de la ligne de file (`packet_allocated`,
    #3560) : le train a inscrit ce lot et l'atterrit lui-même. Une note de
    journal ne la remplace pas (« packet enrollment » du 29/11 07:09Z sur
    #8528). Le document du train dit la phase ; seules les phases qui portent
    encore (`_TRAIN_CARRYING`) comptent. Un train `paused`, `draining`,
    `invalidated`, `landed` ou `empty` ne porte plus, et un membre éjecté de
    la file non plus : leur attente `qa_merge` revient.

    La génération de file et la tête gelée doivent être celles du membre du
    plan : une recomposition, un regel ou une inscription d'un autre gel ne
    sont pas couverts par l'ancienne adhésion. Une lecture illisible ou un
    document malformé ne prouve rien et laisse la ligne revenir.
    """
    entries: dict[int, dict] = {}
    for row in queue_rows or ():
        try:
            if str(row.get("state")) not in ("queued", "landing"):
                continue
            if not row.get("packet_allocated"):
                continue
            ident = int(row["work_item_id"])
            generation = int(row.get("generation") or 0)
            sha = str(row.get("frozen_sha") or "")
        except (KeyError, TypeError, ValueError):
            continue
        if generation <= 0 or not sha:
            continue
        entries[ident] = {"generation": generation, "frozen_sha": sha,
                          "target": str(row.get("target") or "")}
    out: list[dict] = []
    for state in states or ():
        document = state.get("document")
        if isinstance(document, str):
            try:
                document = json.loads(document)
            except (TypeError, ValueError):
                continue
        if not isinstance(document, Mapping):
            continue
        phase = str(document.get("phase") or "")
        if phase not in _TRAIN_CARRYING:
            continue
        plan = document.get("plan")
        if not isinstance(plan, Mapping):
            continue
        target = str(document.get("target") or "")
        for member in plan.get("members") or ():
            if not isinstance(member, Mapping):
                continue
            try:
                ident = int(member["work_item_id"])
                generation = int(member.get("generation") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            enrolled = entries.get(ident)
            if enrolled is None or enrolled["generation"] != generation:
                continue
            if target and enrolled["target"] and target != enrolled["target"]:
                continue
            sha = str(member.get("frozen_sha") or "")
            if not sha or sha != enrolled["frozen_sha"]:
                continue
            out.append({"work_item_id": ident, "frozen_sha": sha,
                        "package_id": generation, "package_state": phase,
                        "generation": generation,
                        "train": str(state.get("target_key") or "")})
    return out


def _open_packet_member(row: Mapping[str, Any],
                        packets_by_lot: Mapping[int, Iterable[Mapping[str, Any]]]
                        ) -> dict | None:
    """#7435 : le porteur non terminé qui porte déjà ce lot à sa tête gelée.

    L'appartenance vient de `work_packet_members` (la composition enregistrée,
    #2443) : une recomposition remplace l'ensemble des unités, donc un lot
    retiré n'est plus membre. #8540 : les lignes d'un train (`train_packets`)
    suivent la même lecture, avec la génération de file comme identité.
    Un porteur terminé (`lifecycle.COMPLETED`) ne
    porte plus rien ; un état absent ne prouve pas un porteur ouvert et laisse
    donc la ligne revenir. Un porteur en retenue (`blocked`, `waiting_human`,
    #7445) est encore rendu ici, mais `build` ne le laisse pas masquer
    l'attente du membre : son attente propre peut être invisible (un porteur
    bloqué sans `hold:` n'a aucune ligne à lui). La tête comparée est celle du
    **gel courant** du lot : un porteur composé avant un regel ne porte plus
    la tête examinée.
    """
    from . import packet_head
    sha = str(row.get("frozen_sha") or row.get("sha") or "")
    if not sha:
        return None
    for member in packets_by_lot.get(int(row["lot"]), ()):
        state = str(member.get("package_state") or "")
        if not state or state in lifecycle.COMPLETED:
            continue
        if packet_head.same_commit(member.get("frozen_sha"), sha):
            return dict(member)
    return None


def _criterion_withheld(freeze: Mapping[str, Any] | None,
                        events: Iterable[Mapping[str, Any]]) -> float | None:
    """#10088 : l'instant de la retenue « critère » encore ouverte, ou None.

    La note de fermeture retenue n'est écrite que pour un lot qui déclare un
    critère (`work.acceptance_criterion`) ; le débit n'a donc pas à relire le
    corps. Elle ne compte qu'après le dernier gel ; une note « critère
    vérifié : … » postérieure au gel l'a déjà levée. La retenue n'existe
    qu'après la fusion : avant elle, le lot reste une attente de paquet
    ordinaire."""
    if freeze is None:
        return None
    from . import work

    # #10366 : la même règle que `stagnation.waiting` (`work`)
    return work.criterion_withheld_at(events, freeze.get("at_ts"))


def _reopened(events: list[dict], terminal_ts: float | None) -> bool:
    """Le dernier état après le jalon décide de la réouverture.

    Une note concurrente peut porter qa après la fusion (#1982), puis les
    notes suivantes merged. Un retour à merged annule une réouverture ; un lot
    rouvert puis retenu (blocked, waiting_human) reste ouvert — mais seulement
    s'il a vraiment repris (intake/build/qa) depuis le jalon : une écriture
    `blocked` de fermeture après la fusion ne rouvre pas une revue (#3497,
    #3444 classé `qa_merge` alors que son contenu était dans main).

    #8396 : un `validated` écrit après la fusion ne prouve pas à lui seul une
    reprise. La note d'entretien du canon (`review-canon-refresh:…:checked:`)
    porte l'état lu avant la fusion ; le journal d'un lot livré finit alors sur
    `validated`. Il ne garde la revue ouverte que s'il suit un vrai retour au
    travail (intake/build/qa) après le jalon."""
    if terminal_ts is None:
        return False
    later = [e for e in events or ()
             if float(e.get("at_ts") or 0.0) > terminal_ts and e.get("state")]
    if not later:
        return False
    resumed = False
    latest_state = None
    for event in sorted(later, key=lambda e: (float(e.get("at_ts") or 0.0),
                                              int(e.get("id") or 0))):
        state = str(event["state"])
        if state in _REWORK_STATES:
            resumed = True
        elif state in _TERMINAL_STATES:
            resumed = False
        latest_state = state
    if latest_state in _CLOSURE_STATES:
        return resumed
    if latest_state == lifecycle.VALIDATED:
        return resumed
    return latest_state in _OPEN_STATES


def _closure_holds(events: list[dict], terminal_ts: float | None,
                   allowed=None) -> dict[str, dict]:
    """Les retenues posées après le jalon terminal d'un lot fusionné (#3497).

    Après une fusion, les écritures d'état du harnais (`merged` d'un
    review-after-merge, `blocked` de la fermeture retenue) ne sont pas des
    reprises : `active_holds` remet la retenue à zéro à chaque changement
    d'état, ce qui perdait la retenue de fermeture de #3444 (`hold:` de
    04:44:17, `merged` concurrent de 04:44:23). Une retenue posée dans cet
    intervalle tient donc jusqu'à une levée ou une vraie reprise (`intake`,
    `build`, `qa`) ; une retenue antérieure à la fusion est du ressort
    d'`active_holds` et n'est jamais ressuscitée ici.

    Les levées suivent #3219, sur l'autorité partagée `lift_authority` : un
    auteur ne lève que sa retenue, un pilote lève toute celle du lot. Sans
    prédicat (lecture brute), seul l'auteur est levé — jamais celle d'un
    autre (relecture cx1 du 25/10 : un `unhold` ordinaire ne doit pas
    effacer la retenue d'un pilote)."""
    from . import planned_waits

    if terminal_ts is None:
        return {}
    held: dict[str, dict] = {}
    for event in sorted(events or (),
                        key=lambda e: (float(e.get("at_ts") or 0.0),
                                       int(e.get("id") or 0))):
        if float(event.get("at_ts") or 0.0) <= terminal_ts:
            continue
        state = str(event.get("state") or "")
        if state in _OPEN_STATES:
            held = {}                   # vraie reprise : la retenue est finie
        text = str(event.get("note") or "").strip()
        if not text:
            continue
        who = event.get("actor") or ""
        if planned_waits.is_hold_note(text):
            held[who] = {"by": who or None,
                         "since": float(event.get("at_ts") or 0.0),
                         "note": text,
                         "pilot": bool(allowed(who)) if allowed is not None else False}
        elif planned_waits.is_lift_note(text):
            if allowed is not None and allowed(who):
                held = {}               # un pilote lève toute la retenue
            else:
                held.pop(who, None)     # l'auteur ne lève que la sienne
    return held


def _current_state(events: list[dict]) -> str | None:
    """L'état courant lu dans le journal (dernier événement), jamais la colonne."""
    state = None
    for event in events or ():
        if event.get("state"):
            state = str(event["state"])
    return state


#: Formules d'attente **explicites** d'un humain : un geste, un login/2FA, un go
#: ou une décision encore requis, un retour ou une demande à l'owner. Une
#: simple mention d'une règle, d'une consigne ou d'une décision déjà signée de
#: l'owner ne classe PAS l'attente humaine : les agents les citent sans cesse
#: (revue dev1 du 24/10, B1). Le statut `waiting_human` reste un signal à part.
_HUMAN_WAIT_PATTERNS = (
    # un geste, un login ou une 2FA que seul l'owner peut faire
    r"\bgeste\s+(?:de\s+l'|de\s+la\s+|du\s+|d'|des\s+)?(?:owner|propri[ée]taire)\b",
    r"\b(?:login|connexion|2fa|double\s+authentification|mot\s+de\s+passe|"
    r"identifiants?|credentials?)\b[^.;]{0,30}\b(?:owner|propri[ée]taire)\b",
    r"\b(?:owner|propri[ée]taire)\b[^.;]{0,30}\b(?:login|connexion|2fa|"
    r"double\s+authentification|mot\s+de\s+passe|identifiants?|credentials?)\b",
    # un go, un accord ou une signature encore requis
    r"\b(?:go|accord|feu\s+vert|validation|signature)\s+(?:de\s+l'|de\s+la\s+|"
    r"du\s+|d')?(?:owner|propri[ée]taire)\b[^.;,]{0,25}\b(?:requis|requise|"
    r"à\s+demander|demand[ée]e?|attendu|en\s+attente|à\s+obtenir|à\s+donner|"
    r"à\s+signer|non\s+sign[ée]e?|pas\s+sign[ée]e?)\b",
    # une décision encore due ou non signée (une décision signée ne l'est plus)
    r"\bd[ée]cision\s+(?:de\s+l'|de\s+la\s+|du\s+|d')?(?:owner|propri[ée]taire)\b"
    r"[^.;,]{0,25}\b(?:due|attendue|à\s+prendre|à\s+demander|demand[ée]e?|à\s+signer|"
    r"non\s+sign[ée]e?|pas\s+sign[ée]e?)\b",
    # la reprise dépend d'une décision de l'owner
    r"\b(?:reprise|reprendre|d[ée]pend)\b[^.;]{0,30}\b(?:de|sur|d')\s+"
    r"(?:la\s+)?d[ée]cision\s+(?:de\s+l'|de\s+la\s+|du\s+|d')?"
    r"(?:owner|propri[ée]taire)\b",
    # retour, attente ou demande à l'owner : l'owner est l'objet direct (une
    # attente d'autre chose près d'une « consigne owner » n'est pas humaine ;
    # « demandée par l'owner » non plus, et « l'owner attend » encore moins)
    r"\b(?:retour|r[ée]ponse|attente)\s+(?:de\s+l'|de\s+la\s+|du\s+|d')"
    r"(?:owner|propri[ée]taire)\b",
    r"\b(?:attendre|attend|attendons|demander|demand[ée]e?s?)\s+"
    r"(?:à\s+l'|à\s+la\s+|au\s+|l'|le\s+|la\s+)(?:owner|propri[ée]taire)\b",
    r"\b(?:owner|propri[ée]taire)\s+(?:(?:doit|devra)\s+(?:encore\s+)?"
    r"(?:valider|signer|donner|d[ée]cider|trancher|r[ée]pondre|approuver|"
    r"fournir|faire|se\s+connecter)|est\s+attendu|reviendra|signera|donnera|"
    r"validera|fournira|transmettra|r[ée]pondra)\b",
    # gestes réservés à l'avatar ou au propriétaire, non réassignables à un agent
    r"\br[ée]serv[ée]s?\s+(?:au|à\s+la|à\s+l'|aux)\s+(?:avatar\s+ou\s+au\s+)?"
    r"(?:owner|propri[ée]taire)\b",
    r"\bnon\s+r[ée]assignable\s+à\s+un\s+agent\b",
)
_HUMAN_WAIT_RE = re.compile("|".join(_HUMAN_WAIT_PATTERNS), re.I)
#: #9846 : une décision nommée par une note (`#244690`, `décision 244690`).
#: Le `#` est ambigu (lot, PR, avis) : l'appelant écarte les numéros de lots
#: qu'il connaît et ne retient que les identifiants qu'une lecture de
#: décisions connaît. Sans identifiant retrouvé, la déclaration reste une
#: attente humaine : rien ne prouve qu'elle est finie.
_LOT_REF_RE = re.compile(r"#(\d+)\b")
_DECISION_REF_RE = re.compile(r"(?:#|d[ée]cision\s+)(\d+)\b", re.I)
#: #11695 : un SHA de commit cité par une demande owner (7 à 40 hexadécimaux
#: isolés). Une provenance inconnue est nommée par son préfixe de 12 dans la
#: marque de désignation ; la demande peut citer le commit entier ou son
#: préfixe : le lien se prouve par préfixe, jamais par une sous-chaîne nue.
_COMMIT_REF_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])")
#: #9888 : une retenue de l'assigné qui réclame une décision de l'owner, même
#: quand la formule n'est pas celle que `_HUMAN_WAIT_RE` reconnaît (« décision
#: owner sur … »). Une telle note n'est humaine que si une demande `ameesh
#: decide` du lot est encore ouverte ; sinon elle est signalée (AUDITEUR
#: point 12.1) et le hold reste une attente d'agent.
_OWNER_DECISION_RE = re.compile(
    r"\b(?:d[ée]cision|decide|arbitrage|go)\b[^.;]{0,48}"
    r"\b(?:owner|propri[ée]taire)\b"
    r"|\b(?:owner|propri[ée]taire)\b[^.;]{0,48}\b(?:d[ée]cision|decide)\b"
    r"|\bowner[\s-]+decision\b", re.I)


def _human_wait(state: str | None, *texts: Any) -> bool:
    """Cette attente dépend-elle d'un humain ? (`--check` l'exclut).

    Seul un état `waiting_human` ou une formule d'attente explicite compte ;
    une règle ou une consigne de l'owner citée au passage ne suffit pas. Un
    `hold_undeployed` n'est humain que sous une demande owner ouverte qui
    cite le lot (#11479) — l'appelant le tranche avant ce prédicat."""
    if state == "waiting_human":
        return True
    return any(_HUMAN_WAIT_RE.search(str(text or "")) for text in texts)


def _entered_state(events: list[dict], state: str) -> float | None:
    """L'instant où le lot est entré dans l'état courant `state`, lu au journal.

    None si le lot n'y est pas (ou plus) ; une suite d'événements du même état
    ne le date pas à nouveau."""
    entered = None
    previous = None
    for event in events or ():
        current = event.get("state")
        if not current:
            continue
        if current != previous:
            entered = float(event.get("at_ts") or 0.0) if current == state else None
        previous = current
    return entered


def _left_state(events: list[dict], state: str) -> float | None:
    """#9885 : le dernier instant où le lot est sorti de l'état `state`.

    None s'il n'y est jamais passé, ou s'il y est encore (la sortie n'a pas
    eu lieu) ; seul le premier événement d'un autre état après `state` date
    la sortie."""
    left = None
    previous = None
    for event in events or ():
        current = event.get("state")
        if not current:
            continue
        if previous == state and current != state:
            left = float(event.get("at_ts") or 0.0)
        previous = current
    return None if previous == state else left


def _mark_int(value: Any) -> int | None:
    """Un entier de marque, ou None : une marque illisible ne devine rien."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _mark(event: dict) -> dict | None:
    """Une marque de désignation automatique, lue sans colonne de lot.

    #5430 : la marque porte aussi l'état de la désignation (`waiting` quand
    une famille éligible manque, `designated` quand les sièges sont pourvus),
    le nombre d'avis requis et le nombre manquant. Les ignorer faisait lire
    une liste `reviewers` vide — donc « aucune famille éligible » — comme un
    quorum atteint dès le premier avis. On garde aussi les familles des
    auteurs et des relecteurs : elles seules prouvent l'indépendance.
    """
    text = str(event.get("note") or "").strip()
    match = _MARK.match(text)
    if not match:
        return None
    lot, freeze = int(match.group(1)), int(match.group(2))
    try:
        document = json.loads(match.group(3))
        if not isinstance(document, Mapping):
            raise ValueError("not an object")
    except (ValueError, TypeError):
        return {"lot": lot, "freeze": freeze, "names": [], "authors": [],
                "author_families": [], "reviewer_families": {},
                "state": None, "required": None, "missing": None, "why": "",
                "unreadable": True, "at": float(event.get("at_ts") or 0.0)}
    names = []
    reviewer_families: dict[str, str] = {}
    for reviewer in document.get("reviewers") or ():
        if isinstance(reviewer, Mapping):
            name = str(reviewer.get("name") or "").strip()
            family = str(reviewer.get("family") or "").strip().lower()
        else:
            name = str(reviewer or "").strip()
            family = ""
        if name and name != "-none":
            names.append(name)
            if family:
                reviewer_families[_norm(name)] = family
    # Les auteurs de la tête (dont un relecteur qui a poussé un correctif,
    # #2888/#2739) ne peuvent pas la relire : la marque les nomme déjà.
    authors = []
    author_families: list[str] = []
    for author in document.get("authors") or ():
        if isinstance(author, Mapping):
            name = str(author.get("name") or "").strip()
            family = str(author.get("family") or "").strip().lower()
        else:
            name = str(author or "").strip()
            family = ""
        if name:
            authors.append(name)
        if family and family not in author_families:
            author_families.append(family)
    state = str(document.get("state") or "").strip().lower() or None
    return {"lot": lot, "freeze": freeze,
            "names": names, "authors": authors,
            "author_families": author_families,
            "reviewer_families": reviewer_families,
            "state": state, "required": _mark_int(document.get("required")),
            "missing": _mark_int(document.get("missing")),
            "why": str(document.get("why") or "").strip(),
            "unknown_authors": document.get("unknown_authors") or [],
            "unreadable": False, "at": float(event.get("at_ts") or 0.0)}


_MISSING_WHY = re.compile(
    r"(\d+)\s+(?:independent\s+)?reviews?\s+missing:\s*"
    r"(\d+)\s+eligible\s+famil", re.I)


def _mark_cause(mark: Mapping | None) -> str:
    """La cause courte d'un manque de relecteur, lue dans la marque (#5430).

    La marque dit « 2 independent reviews missing: 0 eligible families
    (none); forbidden author families: deepseek ». On en tire le fait qui
    commande le geste : aucune famille éligible, ou N familles éligibles, et
    les familles d'auteur interdites. Une marque sans motif lisible ne fait
    pas inventer de cause."""
    why = str((mark or {}).get("why") or "").strip()
    match = _MISSING_WHY.search(why)
    if not match:
        return ""
    eligible = int(match.group(2))
    if eligible == 0:
        cause = "aucune famille éligible"
    elif eligible == 1:
        cause = "1 famille éligible"
    else:
        cause = "%d familles éligibles" % eligible
    forbidden = re.search(r"forbidden author families:\s*([^;)]+)", why, re.I)
    if forbidden:
        families = forbidden.group(1).strip()
        if families and families.lower() not in ("none", "aucune"):
            cause += " (familles d'auteur interdites : %s)" % families
    return cause


def _independent_families(mark: Mapping | None, by_actor: Mapping,
                          authors: set[str],
                          agent_families: Mapping[str, str] | None,
                          verdict_family=None) -> int:
    """Le nombre de familles distinctes qui ont rendu un avis sur la tête.

    #5430 : `required` compte des **familles** distinctes, jamais des noms :
    deux relecteurs de la même famille ne valent qu'un avis. La famille est
    prouvée par le reçu exact du verdict (`verdict_family`, la même lecture que
    la porte), à défaut par la marque (relecteurs désignés) ou par le registre
    des agents (`harness` → famille du canon, passé par `read`) ; un acteur
    dont la famille n'est pas prouvée compte pour **une** famille inconnue,
    jamais pour plusieurs (l'indépendance ne se suppose pas, #1374). Un auteur
    de la tête ne compte pas, et sa famille est inéligible.

    #10240 : un agent déclaré codex mais exécuté en repli deepseek reste nommé
    codex par la marque du gel. Quand le reçu exact du verdict est lisible, sa
    famille est celle sous laquelle l'avis a été rendu — jamais celle de la
    marque ni celle de la session courante (#3578)."""
    mark = mark or {}
    known = {_norm(name): str(family).strip().lower()
             for name, family in (mark.get("reviewer_families") or {}).items()
             if str(family).strip()}
    registry = {_norm(name): str(family).strip().lower()
                for name, family in (agent_families or {}).items()
                if str(family).strip()}
    author_families = {str(family).strip().lower()
                       for family in mark.get("author_families") or ()
                       if str(family).strip()}
    families: set[str] = set()
    unknown = False
    for actor in by_actor:
        if actor in authors:
            continue
        family = ""
        if verdict_family is not None:
            try:
                family = str(verdict_family(by_actor[actor]) or "").strip().lower()
            except Exception:  # noqa: BLE001 - une preuve illisible ne prouve rien
                family = ""
        family = family or known.get(actor) or registry.get(actor) or ""
        if family and family in author_families:
            continue
        if family:
            families.add(family)
        else:
            unknown = True
    return len(families) + (1 if unknown else 0)


def _verdict_family_of(mark: Mapping, fallback: Mapping[str, str],
                       verdict_family) -> str:
    """La famille d'un verdict : reçu exact, à défaut marque puis registre.

    #10240 : même précédence que `_independent_families`, pour que le compte
    acquis et son détail ne divergent jamais du nombre d'avis indépendants."""
    actor = _norm((mark or {}).get("actor"))
    family = ""
    if verdict_family is not None:
        try:
            family = str(verdict_family(mark) or "").strip().lower()
        except Exception:  # noqa: BLE001 - une preuve illisible ne prouve rien
            family = ""
    return family or fallback.get(actor) or ""


def _provenance_shas(why: Any) -> list[str]:
    """Les commits de provenance inconnue nommés par une cause de désignation.

    La marque #1617 les porte dans `unknown_authors` ; les notes de plancher
    (#3557) et de rafraîchissement (#7624) ne citent que le texte « author
    provenance unknown for N commit(s) of the frozen range: <sha>, … ». Une
    cause sans liste ne devine aucun commit : elle rend une liste vide."""
    match = _PROVENANCE_SHAS.search(str(why or ""))
    if not match:
        return []
    return [value.strip() for value in match.group(1).split(",") if value.strip()]


def designations(milestones: list[dict], events: list[dict], *,
                 agent_families: Mapping[str, str] | None = None,
                 verdict_family=None) -> dict:
    """Les relecteurs désignés sur le dernier gel et leurs avis encore dus.

    Le calcul lit **les jalons et le journal**, jamais `work_items.reviewer`
    ni `reviewers` :

    * le dernier `frozen` du lot et sa tête ;
    * la dernière marque de désignation de ce gel (sélection automatique,
      report `-carried:` ou continuation `-continued:` d'un regel à
      relecteurs inchangés), et `review-designation-none:` quand le lot léger
      n'attend aucun avis ;
    * les désignations manuelles (`reviewer X designated`) et leurs retraits,
      qui survivent aux rotations : un nom jamais porté par une marque compte
      tant qu'il n'est pas retiré ; un nom qu'une marque a porté reste manuel
      si une ligne de désignation le suit (#3602), et une marque plus récente
      le rend automatique (le gel suivant peut alors le retirer) ;
      un auteur ou correcteur de la tête, nommé par la marque du dernier gel,
      ne compte jamais (#2888/#2739) ;
    * la dispense `verdict not required:` depuis le gel, levée par une
      désignation explicite ou son retrait (#1979) ;
    * les verdicts qui nomment la tête gelée : un `blocked` rendu compte
      l'avis (le relecteur a rendu), un verdict d'une autre tête ne compte pas ;
    * #5430 : une marque `waiting` (aucune famille éligible, ou sièges
      incomplets) n'est pas « prête » parce que sa liste de relecteurs est
      vide : le lot n'est prêt que si le nombre d'avis sur la tête gelée, de
      familles **distinctes et éligibles**, atteint `required` — ou si la
      porte l'a passé en `validated` (#5202). Le manque et sa cause sont
      rendus (`shortfall`, `cause`), jamais tus derrière un `ready: true` ;
    * #7804 : la dernière preuve de l'état de la désignation fait foi, y
      compris hors de la marque JSON : `review-designation-floor:… not
      covered`, `review-designation-unavailable:` et
      `review-canon-refresh:… waiting/unavailable` disent une désignation en
      attente avec sa cause (provenance inconnue, tête introuvable, plancher).
      Un report `carried` ou des verdicts reportés ne la remplacent pas : la
      ligne `qa` porte `designation_wait`, n'est pas `ready`, et ne sort pas
      `qa_merge` ;
    * #5202 : le passage en `validated` depuis le gel, que la porte n'accorde
      qu'au quorum de la tête gelée (#4423, report compris). Comme pour la
      file et le SLO (#4851), aucun désigné n'est plus dû (#5083 : quorum
      cx1 + cx3, dev3 sans avis). Une sortie de `validated` (`validated → …`,
      retour en build) lève ce quorum. Une note du journal écrite en `qa`
      sans transition (passe de report « carried quorum pending ») ne le
      lève pas.
    """
    freeze = _latest_freeze(milestones)
    if freeze is None:
        return {"freeze": None, "designees": [], "pending": [], "missing": False,
                "none": False, "unreadable": [], "quorum": None,
                "required": None, "acquired": None, "shortfall": 0,
                "why": "", "cause": "", "designation_wait": None}
    freeze_at = float(freeze.get("at_ts") or 0.0)
    freeze_sha = str(freeze.get("sha") or "").strip()
    unreadable: list[str] = []
    latest_mark = None
    none_mark = False
    waived = False
    #: #3602/#7176 : `{nom: id de la dernière marque qui le porte}`. L'id du
    #: journal, jamais l'instant du gel, ordonne une redésignation manuelle et
    #: la marque qu'elle suit : deux gestes dans la même seconde restent
    #: distincts. Un nom qu'aucune marque ne porte n'a pas d'entrée.
    ever_id: dict[str, int] = {}
    manual: dict[str, dict] = {}
    quorum_at: float | None = None
    #: #7804 : les preuves de l'état de la désignation du gel, dans l'ordre du
    #: journal. Une marque, un plancher non couvert, une désignation impossible
    #: ou un rafraîchissement de canon peuvent dire `waiting`/`unavailable` ;
    #: seule la **dernière** preuve fait foi (une nouvelle marque `designated`
    #: efface une attente antérieure, et une attente plus récente efface un
    #: report devenu faux).
    wait_evidence: list[dict] = []
    for event in sorted(events or (),
                        key=lambda e: (float(e.get("at_ts") or 0.0),
                                       int(e.get("id") or 0))):
        text = str(event.get("note") or "").strip()
        at = float(event.get("at_ts") or 0.0)
        if at >= freeze_at:
            if text.startswith("verdict not required:"):
                waived = True
                wait_evidence.append({"waiting": False, "at": at,
                                      "id": int(event.get("id") or 0)})
            elif text == "reviewer designation removed":
                waived = False
                wait_evidence.append({"waiting": False, "at": at,
                                      "id": int(event.get("id") or 0)})
            elif _MANUAL.match(text):
                waived = False
        if at > freeze_at:
            state = str(event.get("state") or "")
            if state == "validated":
                if quorum_at is None:
                    quorum_at = at
            elif text.startswith("validated →") or state not in ("", "qa"):
                quorum_at = None
        parsed = _mark(event)
        if parsed is not None:
            event_id = int(event.get("id") or 0)
            for name in parsed["names"]:
                key = _norm(name)
                ever_id[key] = max(ever_id.get(key, 0), event_id)
            if parsed.get("unreadable"):
                unreadable.append("designation mark #%s unreadable" % event.get("id"))
            if parsed["freeze"] == int(freeze.get("id") or 0):
                latest_mark = parsed
                none_mark = False
                mark_at = float(event.get("at_ts") or 0.0)
                mark_kind = str(parsed.get("state") or "")
                provenance = bool(parsed.get("unknown_authors")) \
                    or bool(_PROVENANCE_UNKNOWN.search(parsed.get("why") or ""))
                unknown = list(parsed.get("unknown_authors") or ())
                if not unknown:
                    unknown = _provenance_shas(parsed.get("why"))
                if mark_kind in ("designated", "carried", "manual", "none"):
                    wait_evidence.append({"waiting": False, "at": mark_at,
                                          "id": event_id})
                elif mark_kind == "waiting" and provenance:
                    wait_evidence.append({
                        "waiting": True, "kind": "mark", "at": mark_at,
                        "id": event_id, "why": parsed.get("why") or "",
                        "unavailable": False, "provenance": True,
                        "unknown_authors": unknown})
                elif mark_kind == "unavailable":
                    wait_evidence.append({
                        "waiting": True, "kind": "mark", "at": mark_at,
                        "id": event_id, "why": parsed.get("why") or "",
                        "unavailable": True, "provenance": provenance,
                        "unknown_authors": unknown})
            continue
        match = _MARK_NONE.match(text)
        if match and int(match.group(2)) == int(freeze.get("id") or 0):
            none_mark = True
            wait_evidence.append({"waiting": False, "at": at,
                                  "id": int(event.get("id") or 0)})
            continue
        #: #7804 : une marque `manual` couvre le gel sans nouvel avis ; elle
        #: lève une attente antérieure, comme une marque `designated`.
        manual_mark = _MARK_MANUAL.match(text)
        if manual_mark and int(manual_mark.group(2)) == int(freeze.get("id") or 0):
            wait_evidence.append({"waiting": False, "at": at,
                                  "id": int(event.get("id") or 0)})
            continue
        floor_wait = _FLOOR_WAIT.match(text)
        if (floor_wait and int(floor_wait.group(2)) == int(freeze.get("id") or 0)):
            why = " ".join(floor_wait.group(5).split())
            wait_evidence.append({
                "waiting": True, "kind": "floor", "at": at,
                "id": int(event.get("id") or 0), "why": why,
                "unavailable": False,
                "provenance": bool(_PROVENANCE_UNKNOWN.search(why)),
                "unknown_authors": _provenance_shas(why)})
            continue
        unavailable = _DESIGNATION_UNAVAILABLE.match(text)
        if (unavailable
                and int(unavailable.group(2)) == int(freeze.get("id") or 0)):
            why = " ".join(unavailable.group(3).split())
            wait_evidence.append({
                "waiting": True, "kind": "unavailable", "at": at,
                "id": int(event.get("id") or 0), "why": why,
                "unavailable": True,
                "provenance": bool(_PROVENANCE_UNKNOWN.search(why)),
                "unknown_authors": _provenance_shas(why)})
            continue
        refresh = _CANON_REFRESH.match(text)
        if refresh and int(refresh.group(2)) == int(freeze.get("id") or 0):
            refresh_state = refresh.group(4).strip().lower()
            why = " ".join(refresh.group(5).split())
            if refresh_state in ("waiting", "unavailable"):
                wait_evidence.append({
                    "waiting": True, "kind": "refresh", "at": at,
                    "id": int(event.get("id") or 0), "why": why,
                    "unavailable": refresh_state == "unavailable",
                    "provenance": bool(_PROVENANCE_UNKNOWN.search(why)),
                    "unknown_authors": _provenance_shas(why)})
            elif refresh_state in ("designated", "manual", "none"):
                wait_evidence.append({"waiting": False, "at": at,
                                      "id": int(event.get("id") or 0)})
            continue
        manual_match = _MANUAL.match(text)
        if manual_match:
            name = manual_match.group(1).strip()
            manual[_norm(name)] = {"name": name,
                                   "kind": manual_match.group(2),
                                   "at": float(event.get("at_ts") or 0.0),
                                   "id": int(event.get("id") or 0)}
    # #7804 : la dernière preuve de l'état de la désignation du gel tranche.
    # Un report (`carried`) ou une marque `designated` antérieure ne prouve
    # rien si un plancher non couvert ou un rafraîchissement de canon plus
    # récent dit `waiting`/`unavailable` : le lot n'est pas « relu, en attente
    # du paquet ». Inversement, une marque finale plus récente efface l'attente.
    wait_evidence.sort(key=lambda row: (float(row.get("at") or 0.0),
                                        int(row.get("id") or 0)))
    designation_wait = None
    wait_run_start = None
    latest_evidence = None
    for evidence in wait_evidence:
        if evidence.get("waiting"):
            if wait_run_start is None:
                wait_run_start = float(evidence.get("at") or 0.0)
            latest_evidence = evidence
        else:
            wait_run_start = None
            latest_evidence = evidence
    if (latest_evidence is not None and latest_evidence.get("waiting")
            and quorum_at is None):
        why = str(latest_evidence.get("why") or "").strip()
        designation_wait = {
            "kind": str(latest_evidence.get("kind") or "designation"),
            "state": ("unavailable" if latest_evidence.get("unavailable")
                      else "waiting"),
            "why": why,
            "provenance": bool(latest_evidence.get("provenance")),
            "unavailable": bool(latest_evidence.get("unavailable")),
            "unknown_authors": list(latest_evidence.get("unknown_authors") or ()),
            "since_ts": (wait_run_start if wait_run_start is not None
                         else float(latest_evidence.get("at") or 0.0)),
        }
    # #3818/#1979 : la dispense vaut pour ce gel seulement. Un nouveau
    # gel ou une désignation explicite rend la revue à nouveau due. #7804 :
    # une attente de désignation plus récente (rafraîchissement de canon,
    # plancher non couvert) la lève aussi — un lot ne reste pas « dispensé »
    # quand la politique du gel demande de nouveau des avis.
    if waived and designation_wait is None:
        return {"freeze": freeze, "designees": [], "pending": [],
                "missing": False, "none": True, "unreadable": [],
                "quorum": None, "required": None, "acquired": None,
                "shortfall": 0, "why": "", "cause": "",
                "designation_wait": None}
    auto = list(latest_mark["names"]) if latest_mark else []
    # Un auteur de la tête — dont le relecteur qui y a poussé un correctif
    # (#2888/#2739) — ne peut pas la relire. La marque du gel courant le dit ;
    # une désignation manuelle antérieure ne doit pas le réintroduire.
    authors = {_norm(name) for name in (latest_mark or {}).get("authors") or ()}
    designees: list[tuple[str, float]] = []
    seen: set[str] = set()
    for name in auto:
        key = _norm(name)
        if key in seen or key in authors:
            continue
        # Le retrait manuel depuis la marque retire aussi un nom automatique
        # (#3033 : le pilote a retiré dev1, dev2 désigné).
        removed = manual.get(key)
        if (removed is not None and removed["kind"] == "removed"
                and removed["at"] >= float((latest_mark or {}).get("at") or freeze_at)):
            continue
        seen.add(key)
        designated = freeze_at
        if latest_mark is not None:
            designated = max(designated, float(latest_mark.get("at") or 0.0))
        designees.append((name, designated))
    auto_names = {_norm(name) for name in auto}
    for key, choice in manual.items():
        if choice["kind"] != "designated" or key in seen or key in authors:
            continue
        last_mark = ever_id.get(key)
        if (last_mark is not None and choice["id"] <= last_mark
                and key not in auto_names):
            # #3602/#7176 : un nom déjà porté par une marque ne redevient
            # manuel que si une ligne de désignation le suit. Comparer l'id
            # du journal à la dernière marque qui le porte, jamais l'instant
            # du gel : un siège redésigné après la marque survit au nouveau
            # gel et reste dû (cx2 sur #6961, 13/11 03:17Z), comme le lit
            # `pending_reviews` (#3033).
            continue
        seen.add(key)
        designees.append((choice["name"], max(freeze_at, choice["at"])))
    by_actor = {}
    for milestone in milestones:
        if milestone.get("kind") != "verdict":
            continue
        if not _verdict_on_head(milestone, freeze, freeze_sha, freeze_at):
            continue
        by_actor[_norm(milestone.get("actor"))] = milestone
    mark_state = str((latest_mark or {}).get("state") or "")
    required = (latest_mark or {}).get("required")
    if not isinstance(required, int) or mark_state not in ("waiting", "designated"):
        required = None
    acquired = None
    shortfall = 0
    if required is not None:
        acquired = _independent_families(latest_mark, by_actor, authors,
                                         agent_families, verdict_family)
        shortfall = max(required - acquired, 0)
    pending = []
    for name, designated_at in designees:
        verdict = by_actor.get(_norm(name))
        if verdict is not None:
            continue
        if quorum_at is not None:
            continue                    # #5202/#4851 : quorum acquis sans son avis
        pending.append({"name": name, "designated_ts": designated_at,
                        "designated": _iso(designated_at)})
    cause = ""
    if quorum_at is not None:
        missing = False
    elif mark_state == "waiting" and required is not None:
        # #5430 : une désignation en attente n'est pas un quorum. Elle reste
        # manquante tant que les avis de familles distinctes n'atteignent pas
        # `required`, même si un premier avis (souvent le pilote) est rendu.
        # Un siège déjà désigné qui n'a pas encore voté est un avis dû
        # nominatif (`pending`), pas un siège impossible à pourvoir.
        missing = shortfall > 0 and not pending
        if missing:
            cause = _mark_cause(latest_mark)
    else:
        missing = (latest_mark is None and not none_mark and not designees
                   and not by_actor and quorum_at is None)
    # #7804 : une désignation en attente n'est pas un siège « aucun relecteur »
    # à désigner : sa cause est la provenance (ou une indisponibilité), et le
    # geste est de la traiter puis de relancer la désignation. Le lot n'est
    # jamais prêt tant que cette attente tient.
    if designation_wait is not None:
        missing = False
        cause = ""
    unknown_authors = list((latest_mark or {}).get("unknown_authors") or ())
    if designation_wait is not None and designation_wait.get("unknown_authors"):
        unknown_authors = list(designation_wait["unknown_authors"])
    return {"freeze": freeze, "designees": designees, "pending": pending,
            "missing": missing, "none": none_mark, "unreadable": unreadable,
            "quorum": _iso(quorum_at) if quorum_at is not None else None,
            "required": required, "acquired": acquired,
            "shortfall": shortfall, "why": str((latest_mark or {}).get("why") or ""),
            "cause": cause,
            "designation_wait": designation_wait,
            "author_families": (latest_mark or {}).get("author_families") or [],
            "unknown_authors": unknown_authors,
            # #10240 : le détail acquis suit la même preuve que le compte —
            # reçu exact du verdict, puis marque, puis registre.
            "acquired_families": sorted({
                _verdict_family_of(
                    by_actor[actor],
                    {**{_norm(name): str(family).strip().lower()
                        for name, family in (agent_families or {}).items()
                        if str(family).strip()},
                     **{_norm(name): str(family).strip().lower()
                        for name, family in
                        ((latest_mark or {}).get("reviewer_families") or {}).items()
                        if str(family).strip()}},
                    verdict_family)
                for actor in by_actor if actor not in authors} - {""})}


def _verdict_on_head(verdict: dict, freeze: dict, freeze_sha: str,
                     freeze_at: float) -> bool:
    sha = str(verdict.get("sha") or "").strip()
    if sha and freeze_sha:
        return _same_sha(sha, freeze_sha)
    return float(verdict.get("at_ts") or 0.0) >= freeze_at


def _last_ok_on_head(milestones: list[dict], freeze: dict) -> float | None:
    """#8320 : la date du dernier verdict `ok` porté sur la tête gelée."""
    freeze_at = float(freeze.get("at_ts") or 0.0)
    freeze_sha = str(freeze.get("sha") or "").strip()
    stamps = [float(m.get("at_ts") or 0.0) for m in milestones
              if m.get("kind") == "verdict" and m.get("verdict") == "ok"
              and _verdict_on_head(m, freeze, freeze_sha, freeze_at)]
    return max(stamps) if stamps else None


def blocking_review(milestones: list[dict], freeze: dict | None) -> dict | None:
    """L'avis `blocked` encore valable du dernier gel (repli sans base).

    #5328 : le **dernier verdict de chaque acteur** sur la tête tranche, comme
    le calcul unique de #3288 : un `ok` postérieur du même relecteur annule
    son blocage. La lecture réelle du débit passe par
    `review_designation_activation.due_fixes` (`read`) ; ce repli ne sert
    qu'aux témoins sans base."""
    if freeze is None:
        return None
    freeze_at = float(freeze.get("at_ts") or 0.0)
    freeze_sha = str(freeze.get("sha") or "").strip()
    last: dict[str, dict] = {}
    on_head = sorted(
        (m for m in milestones
         if m.get("kind") == "verdict"
         and _verdict_on_head(m, freeze, freeze_sha, freeze_at)),
        key=lambda m: (float(m.get("at_ts") or 0.0), int(m.get("id") or 0)))
    for milestone in on_head:
        actor = _norm(milestone.get("actor"))
        if actor:
            last[actor] = milestone
    blocked = [m for m in last.values() if m.get("verdict") == "blocked"]
    if not blocked:
        return None
    latest = max(blocked, key=lambda m: (float(m.get("at_ts") or 0.0),
                                         int(m.get("id") or 0)))
    return {"at_ts": float(latest.get("at_ts") or 0.0),
            "actor": latest.get("actor") or None,
            "sha": str(latest.get("sha") or "") or freeze_sha}


# -- holds -------------------------------------------------------------------

def _hold_awaits_family(hold: Mapping[str, Any], pauses: Iterable[Mapping]) -> bool:
    """#10328 (B cx2) : la preuve qu'un hold attend la famille en pause.

    Seul un hold de pilote (jamais le self-hold de l'assigné, dont le geste
    reste possible avant la reprise) dont la note nomme une famille en pause
    est lié à la pause ; dans le doute, le hold garde son attente ordinaire."""
    if not hold.get("pilot"):
        return False
    note = str(hold.get("cause") or "")
    return any(re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(str(pause.get("family") or "")),
                         note, re.IGNORECASE)
               for pause in pauses if pause.get("family"))


def _holds_from_events(events: list[dict], allowed=None) -> dict[str, dict]:
    """Repli sans base : la dernière retenue, levée par toute note de levée.

    `allowed` est l'autorité de levée (#3219) ; sans elle, seul l'auteur lève
    sa retenue."""
    from . import planned_waits

    held: dict[str, dict] = {}
    previous = None
    for event in sorted(events or (),
                        key=lambda e: (float(e.get("at_ts") or 0.0),
                                       int(e.get("id") or 0))):
        state = event.get("state")
        if previous is not None and state != previous:
            held = {}
        previous = state
        text = str(event.get("note") or "").strip()
        if not text:
            continue
        if planned_waits.is_hold_note(text):
            who = event.get("actor") or ""
            held[who] = {"by": who or None, "since": float(event.get("at_ts") or 0.0),
                         "note": text,
                         "pilot": bool(allowed(who)) if allowed is not None else False}
        elif planned_waits.is_lift_note(text):
            who = event.get("actor") or ""
            if allowed is not None and allowed(who):
                held = {}               # un pilote lève toute la retenue
            else:
                held.pop(who, None)     # l'auteur ne lève que la sienne
    return held


def _return_note(text: Any) -> bool:
    """#11053 : note de rendu à la file d'équipe (l'assigné est retiré)."""
    from .handoff import RETURN_NOTE as HANDOFF_RETURN_NOTE
    from .storage.interface import RETURNED_NOTE
    value = str(text or "").strip()
    return (value.startswith(RETURNED_NOTE)
            or value.startswith(HANDOFF_RETURN_NOTE))


def _assignee_change_note(text: Any) -> bool:
    """#11053 : cette note de journal change-t-elle l'assigné du lot ?

    Les débuts d'attribution sont ceux du stockage (`ASSIGN_NOTE_PREFIXES`) ;
    le retour d'une délégation échue (`delegation expired: back to …`) en est
    un aussi. Une exception §4 réécrite pour le même porteur (`assigned to X
    (before: X)`) ne change pas l'assigné."""
    from .storage.interface import ASSIGN_NOTE_PREFIXES
    value = str(text or "").strip()
    if value.startswith("delegation expired:"):
        return True
    if not value.startswith(ASSIGN_NOTE_PREFIXES):
        return False
    match = re.match(
        r"^(?:created and )?(?:assigned to|assigné à)\s+([^\s,;()]+)",
        value, re.I)
    before = re.search(r"\(before:\s*([^\s,;()]+)", value, re.I)
    if match and before and match.group(1) == before.group(1):
        return False
    return True


def _hold_ended(hold: Mapping[str, Any],
                events: Iterable[Mapping[str, Any]], *, allowed=None) -> bool:
    """#11053 : ce hold est-il suivi d'une levée, d'un rendu ou d'un
    changement d'assigné ?

    `active_holds` lit le flux ciblé (transitions + notes hold/levée) et ne
    voit donc ni le rendu à la file ni l'attribution, qui ne changent pas
    toujours l'état du lot. Le débit relit ici le journal complet. La pose
    est repérée par son auteur, son instant et sa note quand elle s'y trouve ;
    sinon les événements strictement postérieurs à `since` font foi. Une
    levée suit l'autorité #3219 : l'auteur de la retenue, ou un pilote."""
    from . import planned_waits
    ordered = list(events or ())
    since = float(hold.get("since") or 0.0)
    by = str(hold.get("by") or "")
    note = str(hold.get("note") or "").strip()
    pose = None
    for index, event in enumerate(ordered):
        at = float(event.get("at_ts") or 0.0)
        text = str(event.get("note") or "").strip()
        if (at == since and str(event.get("actor") or "") == by
                and planned_waits.is_hold_note(text) and text == note):
            pose = index
    after = (ordered[pose + 1:] if pose is not None
             else [event for event in ordered
                   if float(event.get("at_ts") or 0.0) > since])
    for event in after:
        text = str(event.get("note") or "").strip()
        if not text:
            continue
        actor = str(event.get("actor") or "")
        if planned_waits.is_lift_note(text):
            if actor == by:
                return True
            if allowed is not None:
                try:
                    if allowed(actor):
                        return True
                except Exception:  # noqa: BLE001 - autorité illisible : non
                    pass
            continue
        if _return_note(text) or _assignee_change_note(text):
            return True
    return False


def _self_hold_series_since(events: list[dict], lot: int, by,
                            *, hold: Mapping[str, Any], allowed=None,
                            milestones=()) -> float | None:
    """#11053 : la série de l'assigné s'arrête aussi au rendu ou au
    changement d'assigné, comme à un changement d'état (#9888)."""
    from . import planned_waits
    series = planned_waits.hold_series_since(
        events, lot, by, allowed=allowed, milestones=milestones)
    if series is None:
        return None
    pose = float(hold.get("since") or 0.0)
    cut = None
    for index, event in enumerate(events or ()):
        at = float(event.get("at_ts") or 0.0)
        if at < series or at > pose:
            continue
        text = str(event.get("note") or "").strip()
        if _return_note(text) or _assignee_change_note(text):
            cut = index
    if cut is None:
        return series
    return planned_waits.hold_series_since(
        list(events)[cut + 1:], lot, by, allowed=allowed,
        milestones=milestones)


# -- report ------------------------------------------------------------------

def _hours(now: float, hours: int) -> list[int]:
    end = int(float(now) // 3600) * 3600
    return [end - 3600 * i for i in range(int(hours) - 1, -1, -1)]


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def _quantiles(values: list[float]) -> dict:
    return {"count": len(values),
            "median_s": statistics.median(values) if values else None,
            "p90_s": _percentile(values, 0.9),
            "max_s": max(values) if values else None}


#: sentinelle d'un appelant sans lecture de preuves (calcul pur des tests)
_PROOFS_OMITTED = object()


def _reproduction_reminders(items: Iterable[Mapping[str, Any]],
                            plans: Mapping[int, Mapping[str, Any]] | None,
                            now: float, *, freezes: Mapping[int, str] | None = None,
                            proofs: Mapping[int, Any] | None | object
                            = _PROOFS_OMITTED) -> list[dict] | None:
    """#10397 (R3) : les lots de défaut ouverts sans plan complet ou, gelés,
    sans preuve A8 probante pour le gel courant (#11145), un par lot.

    Le rappel est **informatif** : il n'entre ni dans `slow_waits` ni dans la
    sortie 2 de `--check`, et ne retient ni gel ni paquet. `plans=None` ou
    `proofs=None` dit une lecture en échec : le rappel reste inconnu, jamais
    un faux rappel. Un plan incomplet rappelle son lot une seule fois, avec
    son état ; un plan au schéma complet mais non encore gelé n'est pas
    rappelé (aucune preuve n'est possible avant le gel) ; une fois gelé, une
    preuve absente, périmée ou non probante rappelle `work repair-proof`.
    """
    if plans is None or proofs is None:
        return None
    from . import repair_proof, reproduction_plan
    freezes = freezes or {}
    known_proofs = {} if proofs is _PROOFS_OMITTED else proofs
    out = []
    seen: set[int] = set()
    for row in items:
        ident = int(row["id"])
        if ident in seen:
            continue
        if str(row.get("type") or "") != "bug":
            continue
        if str(row.get("state") or "") in lifecycle.COMPLETED:
            continue
        evidence = plans.get(ident)
        missing_proof = False
        if evidence is not None and not reproduction_plan.validate(evidence):
            freeze = str(freezes.get(ident) or "").strip().lower()
            if not freeze:
                continue
            if reproduction_plan.complete(evidence, known_proofs.get(ident),
                                          freeze):
                continue
            missing_proof = True
        seen.add(ident)
        created = float(row.get("created_ts") or 0.0)
        gesture = (("déposer la preuve A8 de reproduction "
                    "(`%s`)" % repair_proof.command_hint(ident))
                   if missing_proof else
                   ("déposer son plan de reproduction structuré "
                    "(`ameesh work reproduction-plan %d ...`)" % ident))
        out.append({
            "lot": ident,
            "title": str(row.get("title") or ""),
            "app": str(row.get("app") or ""),
            "state": str(row.get("state") or ""),
            "assignee": row.get("assignee") or None,
            "incomplete_plan": evidence is not None and not missing_proof,
            "missing_proof": missing_proof,
            "age_s": max(0.0, now - created) if created else None,
            "gesture": gesture,
        })
    out.sort(key=lambda row: (-float(row.get("age_s") or 0.0), row["lot"]))
    return out


def build(*, items: Iterable[Mapping[str, Any]],
          milestones: Iterable[Mapping[str, Any]],
          events: Iterable[Mapping[str, Any]],
          agents: Iterable[Mapping[str, Any]] = (),
          turns: Iterable[Mapping[str, Any]] = (),
          merges: Iterable[Mapping[str, Any]] | None = None,
          ci_runs: Iterable[Mapping[str, Any]] = (),
          jobs: Iterable[Mapping[str, Any]] = (),
          now: float | None = None,
          hours: int = DEFAULT_HOURS,
          wait_s: float = DEFAULT_WAIT_S,
          ci_hours: int = DEFAULT_CI_HOURS,
          ci_slow_s: float = DEFAULT_CI_SLOW_S,
          devices: Mapping[str, Any] | None = None,
          installed: str | None = None,
          holds: Mapping[int, Mapping[str, Mapping[str, Any]]] | None = None,
          closure_allowed=None,
          ci_unreadable: Iterable[str] = (),
          fixes: Iterable[Mapping[str, Any]] | None = None,
          decisions: Iterable[Mapping[str, Any]] = (),
          decision_history: Iterable[Mapping[str, Any]] = (),
          packets: Iterable[Mapping[str, Any]] = (),
          train_packets: Iterable[Mapping[str, Any]] = (),
          train_documents: Iterable[Any] = (),
          dependencies: Mapping[int, Iterable[Mapping[str, Any]]] | None = None,
          roadmap_exhausted: Mapping[str, Mapping[str, Any]] | None = None,
          families: Iterable[str] = (),
          decision_coverages: Mapping[str, Mapping[str, Any]] | None = None,
          external_executors: Mapping[str, Mapping[str, Any]] | None = None,
          human_routes: Iterable[str] = (),
          review_pilots: Mapping[str, str] | None = None,
          closed_hosts: Iterable[str] = (),
          host_closed_since: Mapping[str, Mapping[str, Any]] | None = None,
          zone: str = "UTC",
          next_packet: float | None = None,
          verdict_family=None,
          canon_repos: Iterable[str] = (),
          plans: Mapping[int, Mapping[str, Any]] | None = None,
          proofs: Mapping[int, Any] | None | object = _PROOFS_OMITTED) -> dict:
    """Le rapport de débit, calculé sans I/O (témoins et tests).

    `canon_repos` (#10406) : les dépôts `owner/repo` des canons lisibles
    (`lot_class.canon_clones`), fournis par `read`. Un lot relu dont la
    branche est `canon/…` ou dont le dernier gel nomme l'un d'eux
    (`ameesh-freeze-repo:`) attend la fusion de sa PR de canon par le pilote
    (`canon_merge`), jamais un paquet (`qa_merge`).

    `verdict_family` (#10240) : la lecture du reçu exact d'un verdict
    (`merge_queue.verdict_family`), fournie par `read` qui a la base. Sans
    elle, la famille d'un avis reste celle de la marque ou du registre, comme
    avant le lot — le calcul pur ne devine aucune preuve qu'il ne peut lire.

    `closure_allowed` est l'autorité de levée (#3219) partagée par `read`
    (`planned_waits.lift_authority`) : un pilote lève toute la retenue de
    fermeture, un auteur ordinaire seulement la sienne. Sans elle (appel sans
    base), une levée ne retire que la retenue de son propre auteur.

    `host_closed_since` (#10392) : `{hôte: {reason, age_s, since_ts…}}` des
    hôtes dont les claims sont fermés (`work.closed_hosts_since`). Quand le
    détenteur d'un hold ou l'assigné d'un réveil échu est sur un de ces hôtes,
    aucun tour ne peut s'y ouvrir : le geste affiché est « réaffecter »
    (pilote), jamais « relancer » — la ligne porte `unwakeable` avec l'hôte,
    la raison et l'âge. `closed_hosts`, déjà lu pour les autres lignes, sert
    de repli quand la fermeture n'a pas d'horodatage (porte de fichier, pause
    d'hôte) : le geste est le même, l'âge reste inconnu. Sans ces lectures
    (appel sans base), les gestes ordinaires restent.

    `fixes` est la lecture des corrections dues de `read`
    (`review_designation_activation.due_fixes`, le calcul unique de #3288 que
    `work fixes-owed` sert aussi, #5328). Fournie — même vide —, elle fait foi
    pour les avis bloquants, la disponibilité des lots relus et les agents au
    repos avec du travail dû : le débit ne refait pas la lecture des verdicts.
    Sans elle (appel sans base), le repli `blocking_review` s'applique.

    `decisions` (#9846) : les demandes de décision owner encore ouvertes
    (`decisions.pending`). Un correctif dû sur un lot qui attend une de ces
    demandes — ou dont l'auteur a déclaré cette attente sur le lot — est une
    attente humaine : il va dans `human_waits`, avec la date de la demande,
    et ne compte plus dans `idle_agents_with_work`. Le lien avec le correctif
    est prouvé (SHA de la revue cité dans la demande, ou décision nommée par
    l'auteur) : une décision ouverte sans rapport ne masque pas un correctif
    encore dû. Seul un lot sans décision liée ni déclaration de son auteur
    garde le correctif comme travail d'agent ; une demande échue reste une
    attente humaine (sa relance est celle de la décision, pas celle de
    l'auteur).

    `decision_history` (#9846) : les demandes closes déjà lues (l'état
    actuel d'une décision nommée par une note). Une déclaration de l'auteur
    qui nomme une décision close ne tient plus :
    le correctif redevient dû (B de relecture). Une déclaration sans décision
    retrouvée reste une attente humaine — rien ne prouve qu'elle est finie et
    le doute ne réveille pas un agent pour rien ; une décision nommée encore
    ouverte la maintient.

    #9888 : un hold posé par **l'assigné lui-même** (non pilote) est une
    attente d'agent, quelle que soit sa formule : il n'est humain que s'il
    nomme une demande de décision encore ouverte **du lot** (ou si le lot est
    `waiting_human` avec une telle demande), et il ne compte pas comme
    attente d'agent quand il nomme une dépendance déclarée encore ouverte
    (`dependencies` ou branche cible). L'âge part du **premier hold de la
    série** : reposer le hold, ou alterner `hold:`/`unhold:`, ne remet pas le
    seuil à zéro (seuls un changement d'état ou une levée de pilote la
    finissent). Un self-hold qui réclame une décision owner sans demande
    ouverte est signalé (`flagged_holds`, AUDITEUR point 12.1) en plus de
    rester une attente lente. Le hold d'un pilote garde son traitement
    (#3498, #4235, #6089) : une déclaration externe, une fenêtre ou une
    attente humaine explicite restent hors `--check`.

    #4235 : un hold de pilote qui déclare une **fenêtre d'observation** avec
    son échéance armée (`planned_waits.observation_hold`) est listé dans
    `window_waits`, hors `slow_waits`, jusqu'à cette échéance ; il redevient
    une attente ordinaire ensuite.

    #5430 : `families` sont les familles du canon compilé ; avec le `harness`
    des agents, elles prouvent la famille d'un verdict et donc le nombre de
    familles **distinctes** qui ont relu la tête. Sans elles, un verdict
    compte pour une famille inconnue, jamais pour plusieurs.

    `external_executors` (#6105) : les déclarations `system:…` par nom,
    retirées comprises (`work.external_executor_declarations`). Elles nomment
    le responsable humain d'une réservation et font dire au débit qu'une
    réservation dont le système est retiré n'a plus personne : le pilote la
    lève. Sans cette lecture, la ligne garde le texte générique de #3447.

    `human_routes` (#7634) : les noms que le runtime reconnaît comme route
    humaine (avatar au canon, `report` configure dont le registre dit l'agent
    `responsible`, agent externe rattaché à un humain). Un hold qui nomme l'un
    d'eux est une attente externe `avatar` ; un nom hors de ce set
    (`pilote`, `relecture`, `CI`, `mesh-design`) reste une attente d'agent.
    Le cœur ne connaît aucun nom d'avatar en dur.

    `dependencies` (#6214) : les prérequis explicites, groupés par lot
    (`work_dependencies.grouped`). Un lot relu dont un prérequis est encore
    bloquant n'est pas une attente `qa_merge` : l'attente est celle du
    prérequis, qui nomme alors le lot dépendant. Une contrainte non bloquante
    (prérequis fusionné ou fermé) ne change rien.

    `roadmap_exhausted` (#6215) : `{projet: {"lot", "at_ts"}}` des feuilles de
    route épuisées, calculées une fois par `_roadmap_verdicts` — la même règle
    que le sommeil, via `file_decoupage.roadmap_state`. Un hold posé sur le lot
    de découpage **avant** la note d'épuisement est couvert par elle : il ne
    compte plus comme attente lente (`roadmap_waits`, hors `--check`), le lot
    de découpage restant ouvert dans l'état documenté du canon §4. Un hold
    reposé après la note est un geste nouveau et garde son traitement.

    `packets` (#3256 C, #7435) : les compositions de la fenêtre
    (`work_packet_members` et l'état du porteur). Un lot membre d'un porteur
    **non terminé** (`package_state` hors `lifecycle.COMPLETED`) et **hors
    retenue** (`blocked`, `waiting_human`, #7445) dont le `frozen_sha` est sa
    tête gelée est classé `in_packet` (niveau 0) : ce n'est pas une attente
    `qa_merge`. Un porteur en retenue ne porte plus ses membres, dont la
    ligne revient : son attente propre peut être invisible, et le membre ne
    doit pas attendre en silence qu'il soit recomposé ou fermé. La ligne
    redevient humaine quand le porteur est `waiting_human` (décision owner
    ouverte, hors `--check`) ; un porteur `blocked` la laisse en attente
    d'agent (pilote). Un état de porteur absent ne prouve rien et laisse la
    ligne ; un porteur terminé ou composé sur une autre tête la laisse
    revenir.

    `decision_coverages` (#8264) : `{famille: couverture}` calculé par `read`
    (`review_family_paused.verified_coverages`) sur des décisions closes dont
    la preuve signée est **revérifiée** (B #46462). Une pause de famille
    couverte est listée dans `decision_waits`, hors `slow_waits` et hors
    `--check` : aucun geste n'existe avant l'échéance de la décision, citée
    avec sa date de fin. À l'échéance, la ligne redevient une attente
    ordinaire. Sans couverture vérifiée, rien n'est couvert — le doute ne tait
    jamais un goulot."""
    # #3447 : le préfixe de journal est défini une fois, pour l'écrivain
    # (`work.set_external_executor`) et ce lecteur. #3498 : même lecture pour
    # la déclaration d'attente externe d'un hold.
    from .storage.interface import EXTERNAL_EXECUTOR_NOTE
    from . import file_decoupage, planned_waits
    now = time.time() if now is None else float(now)
    installed = installed_version() if installed is None else str(installed)
    installed_triple = _version(installed)
    devices = {"names": [], "phrases": [], "sources": [], "unreadable": []} \
        if devices is None else dict(devices)
    items = [dict(row) for row in items or ()]
    by_id = {int(row["id"]): row for row in items}
    #: #7435 : les compositions de la fenêtre, par lot. Le porteur et son
    #: état viennent de `_PACKETS_SQL` : un membre d'un porteur non terminé à
    #: la même tête gelée est déjà dans le paquet, pas en attente.
    packets_by_lot: dict[int, list[dict]] = {}
    for packet in packets or ():
        try:
            packets_by_lot.setdefault(int(packet["work_item_id"]),
                                      []).append(dict(packet))
        except (KeyError, TypeError, ValueError):
            continue
    #: #8540 : l'adhésion au train (`packet_allocated` + phase du document)
    #: est une seconde voie d'atterrissage ; elle ne se lit pas dans
    #: `work_packet_members`.
    train_packets_by_lot: dict[int, list[dict]] = {}
    for member in train_packets or ():
        try:
            train_packets_by_lot.setdefault(int(member["work_item_id"]),
                                            []).append(dict(member))
        except (KeyError, TypeError, ValueError):
            continue
    # #6215 : le lot de découpage d'un projet épuisé, pour reconnaître un hold
    # que la note d'épuisement couvre (`roadmap_waits`, hors --check).
    roadmap_by_lot = {
        int(entry["lot"]): (project, entry)
        for project, entry in (roadmap_exhausted or {}).items()
        if entry.get("lot") is not None}
    # #6214 : les prérequis explicites encore bloquants, groupés par lot
    # (`work_dependencies.grouped`). Une contrainte non bloquante (prérequis
    # fusionné ou fermé) ne retient rien, comme #3437 ignore un parent terminé.
    blocked_by: dict[int, set[int]] = {}
    for ident, edges in (dependencies or {}).items():
        try:
            lot = int(ident)
        except (TypeError, ValueError):
            continue
        for edge in edges or ():
            if not edge.get("blocking"):
                continue
            try:
                blocker = int(edge.get("blocker_id"))
            except (TypeError, ValueError):
                continue
            if blocker != lot:
                blocked_by.setdefault(lot, set()).add(blocker)
    agents = [dict(row) for row in agents or ()]
    #: #10392 : l'hôte de chaque agent, pour voir qu'une relance ne peut
    #: ouvrir aucun tour. La clé est l'orthographe normalisée du registre.
    agent_hosts: dict[str, str] = {}
    for agent in agents:
        name = str(agent.get("name") or "").strip()
        host = str(agent.get("host") or "").strip()
        if name and host:
            agent_hosts[_norm(name)] = host
    closed_host_since = {str(host): dict(info)
                         for host, info in (host_closed_since or {}).items()
                         if host}
    #: `closed_hosts` nomme toute fermeture connue (drainage, hôte perdu,
    #: porte de fichier, pause d'hôte). Elle n'a pas toujours d'horodatage :
    #: l'âge reste alors inconnu, mais un tour ne peut pas plus s'y ouvrir.
    closed_any = {str(host) for host in closed_hosts or () if host}

    def drained_host_named(cause) -> dict | None:
        """#11699 : l'hôte du registre, à l'arrêt normal, que nomme ce hold.

        Seul un nom exact du registre compte (pas d'alias deviné, `AG1` ne
        vaut pas `ameesh-agents-1`) ; l'hôte doit avoir ses prises fermées
        et être `idle-drained` (arrêt normal du burst) ou `returning` (retour
        demandé, non acquitté). Un drain en cours ou un hôte perdu n'est pas
        une attente datée : la règle #10392 reste."""
        text = str(cause or "")
        if not text:
            return None
        for host in sorted(closed_host_since, key=len, reverse=True):
            info = closed_host_since[host]
            mode = str(info.get("mode") or "")
            if not (mode == "returning"
                    or (mode == "draining"
                        and info.get("release_state") == "idle-drained")):
                continue
            if re.search(r"(?<![\w.-])%s(?![\w-]|\.\w)" % re.escape(host),
                         text):
                return {"host": host,
                        "mode": ("idle-drained" if mode == "draining"
                                 else mode),
                        "since_ts": info.get("since_ts"),
                        "age": _age_label(info.get("age_s"))}
        return None

    def unreachable_host(name) -> dict | None:
        """#10392 : l'hôte fermé de cet agent, ou None (humain, inconnu, ouvert)."""
        host = agent_hosts.get(_norm(str(name or "")))
        if not host:
            return None
        info = closed_host_since.get(host)
        if info is None:
            if host not in closed_any:
                return None
            info = {"reason": "claims closed"}
        return {
            "host": host,
            "reason": info.get("reason") or "claims closed",
            "since_ts": info.get("since_ts"),
            "since": _iso(info.get("since_ts")),
            "age_s": info.get("age_s"),
            "age": _age_label(info.get("age_s")),
        }

    #: #7634 : les noms de route humaine connus au runtime (canon, `report`
    #: configure, agent externe rattaché à un humain). Un hold qui nomme l'un
    #: d'eux est une attente externe normalisée `avatar` ; un nom ordinaire
    #: (`pilote`, `relecture`, `CI`) reste une attente d'agent. Le cœur ne
    #: connaît aucun nom d'avatar.
    human_routes = {str(name).strip() for name in human_routes or () if name}
    #: #6664 : un relecteur que le registre dit en pause (budget de jauge ou
    #: pause opérateur) ne lira pas la relance : le geste va au pilote, comme
    #: pour un auteur endormi (#6396/#6423). La fenêtre courte du compte
    #: (#3876) reste actionnable dans la minute et n'est pas une pause ici.
    from . import review_designation as review_designation_mod

    paused_reviewers: dict[str, str] = {}
    for agent in agents:
        name = str(agent.get("name") or "").strip()
        if not name:
            continue
        if agent.get("operator_paused"):
            paused_reviewers[_norm(name)] = "operator paused"
        elif review_designation_mod.is_budget_pause(agent):
            paused_reviewers[_norm(name)] = "budget paused"
    # #5430 : la famille d'un verdict est prouvée par le registre (harness)
    # et les familles du canon, jamais supposée du nom. Un harnais inconnu ne
    # donne pas de famille (`review_lot.family_of`), et le verdict compte
    # alors pour une seule famille inconnue. #10240 : le registre porte le
    # harnais **vivant** de la session (`registry.live_harness`) ; la famille
    # d'un verdict reste celle de son reçu exact, lue plus bas.
    agent_families: dict[str, str] = {}
    known_families = tuple(str(family).strip().lower() for family in families or ()
                           if str(family).strip())
    if known_families:
        from . import registry as registry_mod
        from .review_lot import family_of
        for agent in agents:
            name = str(agent.get("name") or "").strip()
            family = family_of(registry_mod.live_harness(agent), known_families)
            if name and family:
                agent_families[_norm(name)] = family
    #: #8264 : les couvertures vérifiées, calculées une fois par `read`.
    decision_coverages = dict(decision_coverages or {})
    #: #9846 : les demandes owner encore ouvertes, groupées par lot. Une
    #: demande échue reste ouverte : c'est une attente humaine que sa propre
    #: relance suit, pas un travail d'agent. Toutes sont gardées : une
    #: décision sans rapport avec le correctif ne doit pas le masquer (B de
    #: relecture) ; le lien est établi sur la tête bloquée ou par l'auteur.
    open_decisions: dict[int, list[dict]] = {}
    #: #9846 : l'état courant des décisions nommées par une note d'auteur.
    #: Une décision close ne tient plus la déclaration qui la nomme ; une
    #: décision ouverte la maintient. Un identifiant absent de cette lecture
    #: (numéro de lot, décision trop ancienne) ne prouve aucune clôture.
    decision_states: dict[int, str] = {}
    #: #11479 : les demandes ouvertes qui citent chaque lot, par son champ
    #: `lot` ou par un `#N` de leur texte.
    decisions_citing: dict[int, set[int]] = {}
    #: #11695 : toutes les demandes ouvertes, par identifiant, pour prouver
    #: qu'une décision cite le commit dont la provenance bloque un gel.
    open_requests: dict[int, dict] = {}
    for request in decisions or ():
        try:
            decision_states[int(request.get("id"))] = "pending"
        except (TypeError, ValueError):
            pass
        try:
            open_requests.setdefault(int(request.get("id")), dict(request))
        except (TypeError, ValueError):
            pass
        # #11479 : une demande cite aussi les lots qu'elle débloque dans son
        # texte (#272195, portée par #11374, lève les holds de #11324/#11363).
        cited = {int(match.group(1)) for match in _LOT_REF_RE.finditer(" ".join(
            [str(request.get("question") or ""), str(request.get("why") or "")]
            + [str((option or {}).get("label") or "")
               for option in request.get("options") or ()
               if isinstance(option, dict)]))}
        lot = request.get("lot")
        if isinstance(lot, int) and not isinstance(lot, bool):
            cited.add(lot)
        try:
            for number in cited:
                decisions_citing.setdefault(number, set()).add(int(request.get("id")))
        except (TypeError, ValueError):
            pass
        if not isinstance(lot, int) or isinstance(lot, bool):
            continue
        open_decisions.setdefault(lot, []).append(dict(request))
    for request in decision_history or ():
        try:
            ident = int(request.get("id"))
        except (TypeError, ValueError):
            continue
        state = str(request.get("state") or "closed")
        if state != "pending":
            decision_states.setdefault(ident, state)
    for requests in open_decisions.values():
        requests.sort(key=lambda r: (r.get("due_ts") is None,
                                     float(r.get("due_ts") or 0.0),
                                     int(r.get("id") or 0)))
    milestones_by_lot = _rows_by_lot(milestones)
    # #5328 : les corrections dues viennent de `due_fixes` (une seule lecture,
    # la même que `work fixes-owed`) ; le repli sans base reste local.
    fixes_authoritative = fixes is not None
    fixes_by_lot: dict[int, dict] = {}
    for row in fixes or ():
        try:
            fixes_by_lot[int(row["lot"])] = dict(row)
        except (KeyError, TypeError, ValueError):
            continue
    # Le journal n'est pas trié par `at_ts` : il porte son instant.
    events_by_lot: dict[int, list[dict]] = {}
    for row in events or ():
        row = dict(row)
        row.setdefault("at_ts", float(row.get("created_ts") or 0.0))
        events_by_lot.setdefault(int(row["work_item_id"]), []).append(row)
    for values in events_by_lot.values():
        values.sort(key=lambda r: (float(r.get("at_ts") or 0.0), int(r.get("id") or 0)))
    state_by_lot = {ident: _current_state(values)
                    for ident, values in events_by_lot.items()}
    #: le repli sans base ne connaît pas les rôles : il ne peut pas refuser
    #: une déclaration faute de pilote (#3498).
    holds_authoritative = holds is not None
    if holds is None:
        holds = {ident: _holds_from_events(values, allowed=closure_allowed)
                 for ident, values in events_by_lot.items()}
    hold_by_lot = {int(ident): dict(value) for ident, value in (holds or {}).items()}
    # #3497 : après un jalon terminal, une retenue de fermeture survit aux
    # écritures d'état `merged`/`blocked` du harnais (voir `_closure_holds`).
    # Un lot vraiment rouvert (build/qa après la fusion) relève d'`active_holds` :
    # ses changements d'état sont réels et lèvent la retenue.
    for ident, lot_milestones in milestones_by_lot.items():
        terminal_ts = _terminal_at(lot_milestones)
        if terminal_ts is None or _reopened(events_by_lot.get(ident, []), terminal_ts):
            continue
        closure = _closure_holds(events_by_lot.get(ident, []), terminal_ts,
                                 allowed=closure_allowed)
        entries = hold_by_lot.setdefault(ident, {})
        for who, entry in closure.items():
            current = entries.get(who)
            if current is None or float(entry["since"]) > float(
                    current.get("since") or 0.0):
                entries[who] = entry
    # #11053 : un hold n'est actif que s'il n'est suivi ni d'une levée, ni
    # d'un rendu à la file, ni d'un changement d'assigné. Le journal complet
    # du lot le dit, seul.
    for ident, entries in list(hold_by_lot.items()):
        kept = {who: entry for who, entry in entries.items()
                if not _hold_ended(entry, events_by_lot.get(ident, ()),
                                   allowed=closure_allowed)}
        if kept:
            hold_by_lot[ident] = kept
        else:
            hold_by_lot.pop(ident, None)
    held_lots = {ident for ident, entries in hold_by_lot.items() if entries}

    def author_review_notes(ident: int, since: float | None) -> list[str]:
        """#9846 : les notes de l'auteur depuis le gel de la revue courante.

        Une déclaration ancienne, suivie d'un nouveau gel, ne classe pas le
        correctif d'aujourd'hui ; une note d'un autre agent ne suffit pas.
        """
        assignee = _norm((by_id.get(ident) or {}).get("assignee"))
        if not assignee:
            return []
        notes = []
        for event in events_by_lot.get(ident, ()):
            if _norm(event.get("actor")) != assignee:
                continue
            at = event.get("at_ts")
            if since is not None and at is not None and float(at) < float(since):
                continue
            text = str(event.get("note") or "")
            if text:
                notes.append(text)
        return notes

    def declaration_survives(ident: int, note: str) -> bool:
        """#9846 : la déclaration d'une note tient-elle encore ?

        Une décision nommée et prouvée close (répondue, retirée, close) ne
        tient plus la note qui la nommait : le correctif redevient dû. Sans
        décision retrouvée, la déclaration reste humaine (aucune preuve de
        clôture) ; une décision nommée encore ouverte la maintient.
        """
        named = {int(match.group(1)) for match in _DECISION_REF_RE.finditer(note)}
        # Une année (« décision 2026 ») n'est pas un identifiant : la lire
        # comme une décision ancienne pourrait lever à tort la déclaration.
        # Un vrai identifiant de cette plage reste donc traité comme non
        # retrouvé (le doute garde l'attente humaine).
        named = {number for number in named if not 1900 <= number <= 2100}
        # Un `#` nu peut nommer le lot lui-même ou un autre lot du rapport :
        # ce ne sont pas des décisions, même si un vieil identifiant de
        # décision porte le même nombre (les deux suites sont distinctes).
        named.discard(int(ident))
        named.difference_update(by_id)
        found = {number: decision_states[number] for number in named
                 if number in decision_states}
        if not found:
            return True
        return any(state == "pending" for state in found.values())

    def declared_human_wait(ident: int, notes: Iterable[str]) -> bool:
        """#9846 : l'attente humaine est-elle déclarée pour ce correctif ?

        Une note de l'auteur dans la revue courante, ou une retenue active du
        lot qui nomme l'owner, l'avatar, ou une formule d'attente humaine.
        Une note qui nomme une décision close ne déclare plus l'attente (B de
        relecture) ; les retenues, elles, sont des gestes courants et non un
        historique.
        """
        if any(_human_wait(None, note) and declaration_survives(ident, note)
               for note in notes):
            return True
        for hold in (hold_by_lot.get(ident) or {}).values():
            note = str(hold.get("note") or "")
            if _human_wait(None, note):
                return True
            declared = planned_waits.external_hold(note, executors=human_routes)
            if declared and declared.get("executor") in ("owner", "avatar"):
                return True
        return False

    def _decision_text(decision: Mapping[str, Any]) -> str:
        parts = [str(decision.get("question") or ""),
                 str(decision.get("why") or "")]
        for option in decision.get("options") or ():
            if isinstance(option, Mapping):
                parts.append(str(option.get("label") or ""))
        return " ".join(parts).casefold()

    def provenance_decision_ids(ident: int, wait: Mapping[str, Any]) -> list[int]:
        """#11695 : les décisions owner ouvertes qui couvrent cette provenance.

        Une demande ouverte couvre le lot par son champ `lot` ou un `#N` de
        son texte (même lecture que #11479), et couvre le commit quand son
        texte cite l'un des SHA de provenance inconnue de la désignation
        (7 caractères au moins, l'un préfixe de l'autre). Hors provenance,
        aucune décision ne couvre l'attente : une indisponibilité technique
        reste un geste d'agent.
        """
        if not wait.get("provenance"):
            return []
        unknown = [str(sha).strip().casefold()
                   for sha in (wait.get("unknown_authors") or ())
                   if str(sha or "").strip()]
        if not unknown:
            unknown = [sha.casefold()
                       for sha in _provenance_shas(wait.get("why"))]
        unknown = [sha for sha in unknown if len(sha) >= 7]
        found = set(decisions_citing.get(ident) or ())
        if unknown:
            for decision_id, request in open_requests.items():
                if decision_id in found:
                    continue
                tokens = _COMMIT_REF_RE.findall(_decision_text(request))
                if any(token.startswith(sha) or sha.startswith(token)
                       for sha in unknown for token in tokens):
                    found.add(decision_id)
        return sorted(found)

    def decision_links_fix(decision: Mapping[str, Any],
                           blocked: Mapping[str, Any],
                           notes: Iterable[str]) -> bool:
        """#9846 : cette décision porte-t-elle bien sur le correctif bloqué ?

        Le lien n'est pas supposé : il est prouvé par un SHA de la revue cité
        dans la demande (tête bloquée ou tête gelée courante), ou par l'auteur
        qui nomme la décision dans une note de la revue. Une décision ouverte
        sans rapport ne masque donc pas un correctif dû (B de relecture).
        """
        text = _decision_text(decision)
        for sha in (blocked.get("sha"), blocked.get("frozen_sha")):
            prefix = str(sha or "").strip().casefold()[:12]
            if len(prefix) == 12 and prefix in text:
                return True
        try:
            ident = int(decision.get("id"))
        except (TypeError, ValueError):
            return False
        pattern = re.compile(r"(?:#|décision\s+)%d\b" % ident, re.I)
        return any(pattern.search(note) for note in notes)

    def linked_decision(ident: int, blocked: Mapping[str, Any],
                        notes: Iterable[str]) -> dict | None:
        """La première décision ouverte du lot qui porte sur ce correctif."""
        for request in open_decisions.get(ident, ()):
            if decision_links_fix(request, blocked, notes):
                return request
        return None

    #: branches des lots encore ouverts : une cible de lot qui en nomme une
    #: est une dépendance (le lot entre avec son parent), pas un paquet dû.
    open_branches: dict[tuple[str, str], list[int]] = {}

    qa: list[dict] = []
    blocked_reviews: list[dict] = []
    reviews_due: list[dict] = []
    holds_out: list[dict] = []
    #: #3498 : une déclaration externe vaut pour le lot, pas seulement pour le
    #: hold qui la porte ; les autres retenues du même lot sont couvertes.
    external_by_lot: dict[int, dict] = {}
    #: #4235 : même règle pour une fenêtre d'observation déclarée.
    window_by_lot: dict[int, dict] = {}
    #: #6423 : un réveil armé est une attente voulue et datée, comme une
    #: fenêtre ; la ligne `qa_merge` le suit au lieu de relancer le pilote
    #: avant l'échéance.
    wake_by_lot: dict[int, dict] = {}
    wakes_out: list[dict] = []
    device_holds: list[dict] = []
    undeployed_holds: list[dict] = []
    external_waits: list[dict] = []
    window_waits: list[dict] = []
    #: #6215 : holds du lot de découpage couverts par la note d'épuisement
    roadmap_waits: list[dict] = []
    #: #10410 : holds d'un lot livré, sans objet — listés à part, hors attente.
    residual_holds: list[dict] = []
    unreadable: list[str] = list(devices.get("unreadable") or ())

    for ident, item in by_id.items():
        # #3672 : un lot fermé (ou promu) au journal n'attend plus rien, même
        # sans jalon terminal (#3585, fermé « superseded » puis retenu par
        # une note `hold:`) ; ses holds et réveils ne sont pas des attentes.
        # Un lot `merged` reste lu : il peut attendre son déploiement.
        # #10439 : un lot `delivered` sous un hold de déploiement garde son
        # attente de composant ; les autres états terminaux n'attendent rien.
        state_here = state_by_lot.get(ident)
        if state_here in _CLOSED_STATES:
            if (state_here != lifecycle.DELIVERY_RECORDED
                    or not _has_undeployed_hold(
                        ident, hold_by_lot.get(ident), known=by_id,
                        states=state_by_lot, milestones=milestones_by_lot)):
                continue
        lot_milestones = milestones_by_lot.get(ident, [])
        lot_events = events_by_lot.get(ident, [])
        freeze = _latest_freeze(lot_milestones)
        terminal_ts = _terminal_at(lot_milestones)
        if terminal_ts is not None and _reopened(lot_events, terminal_ts):
            terminal_ts = None
        # #3447 : un lot réservé à un exécutant externe n'est pas « sans
        # assigné » ; il attend cet exécutant (avatar, owner), pas un agent.
        # La mesure reste lue sur le journal : la déclaration nommée par
        # `work.EXTERNAL_EXECUTOR_NOTE`, sinon la création du lot.
        external = str(item.get("external_executor") or "").strip()
        state = state_by_lot.get(ident)
        if external and not (item.get("assignee") or "").strip() \
                and terminal_ts is None and state in lifecycle.ACTIVE:
            since = item.get("created_ts")
            for event in lot_events:
                text = str(event.get("note") or "")
                if not text.startswith(EXTERNAL_EXECUTOR_NOTE):
                    continue
                at = event.get("at_ts")
                if at is not None and (since is None or float(at) > float(since)):
                    since = float(at)
            age = _age(now, since)
            # #6105 : une déclaration `system:…` porte le responsable humain à
            # qui la relance s'adresse ; retirée, elle ne porte plus personne
            # et la réservation revient au pilote au lieu d'attendre en
            # silence. Un agent `externe` ou un humain n'a pas de déclaration :
            # le texte #3447 reste.
            declaration = dict((external_executors or {}).get(external) or {})
            responsible = str(declaration.get("responsible") or "").strip() or None
            retired = bool(declaration.get("retired_at"))
            retired_by = str(declaration.get("retired_by") or "").strip() or None
            if retired:
                gesture = ("reserved to %s, a RETIRED non-agent system%s — nobody "
                           "acts for it now: the pilot clears the reservation and "
                           "hands the lot back (`ameesh work external-executor %d "
                           "--clear`)" % (
                               external,
                               " (retired by %s)" % retired_by if retired_by else "",
                               ident))
            elif responsible:
                gesture = ("the external executor %s is a non-agent system; its "
                           "declared responsible %s acts (not an agent, never "
                           "woken), or tells the pilot the reservation is without "
                           "object (`ameesh work external-executor %d --clear`)"
                           % (external, responsible, ident))
            else:
                gesture = ("the external executor %s acts (avatar/owner, not an "
                           "agent); the pilot clears the reservation if it is no "
                           "longer wanted (`ameesh work external-executor %d "
                           "--clear`)" % (external, ident))
            reminder_ts = (float(since) + max(float(wait_s), 60.0)
                           if responsible and not retired and since is not None
                           else None)
            external_waits.append({
                "lot": ident, "title": item.get("title") or "",
                "app": item.get("app") or None, "who": external,
                "responsible": responsible,
                "retired": retired, "retired_by": retired_by,
                "kind": "external", "state": state,
                "since_ts": since, "since": _iso(since), "age_s": age,
                "reminder_ts": reminder_ts, "reminder": _iso(reminder_ts),
                "reminder_due": bool(reminder_ts is not None and now >= reminder_ts),
                "gesture": gesture,
            })
        # #9617 : un journal qui finit sur `merged` dit la fin du lot, même
        # sans jalon terminal. Une note sur un lot `delivered` y inscrit sa
        # phase (`legacy_state`, `_event`) : le 30/11, 23 lots livrés sont
        # ressortis « qa · aucun relecteur ». Ni revue ni branche ouverte ;
        # ses retenues et réveils restent lus (déploiement attendu).
        finished = terminal_ts is not None or state in _TERMINAL_STATES
        if not finished:
            branch = _branch_name(item.get("branch"))
            if branch:
                open_branches.setdefault(
                    (str(item.get("app") or ""), branch), []).append(ident)
        if freeze is not None and not finished:
            designation = designations(lot_milestones, lot_events,
                                       agent_families=agent_families,
                                       verdict_family=verdict_family)
            unreadable.extend("%s: %s" % (ident, text)
                              for text in designation["unreadable"])
            pending = [p for p in designation["pending"]
                       if _norm(p["name"]) != _norm(item.get("assignee"))]
            #: #6664 : les avis dus dont le relecteur est en pause. Le geste
            #: de relance ne part pas chez lui ; l'attente reste due et le
            #: pilote la porte (désigner un autre relecteur ou attendre).
            pending_paused = {
                _norm(review["name"]): paused_reviewers[_norm(review["name"])]
                for review in pending
                if _norm(review["name"]) in paused_reviewers}
            if fixes_authoritative:
                fix = fixes_by_lot.get(ident)
                blocked = None if fix is None else {
                    "at_ts": fix.get("blocked_ts"),
                    "actor": fix.get("blocked_by") or None,
                    "sha": str(fix.get("sha") or "") or None,
                    "debtor": fix.get("name") or None,
                }
            else:
                blocked = blocking_review(lot_milestones, freeze)
            if blocked is not None:
                #: #9846 : la tête gelée courante sert aussi de preuve de lien
                #: entre une demande owner et le correctif bloqué.
                blocked.setdefault("frozen_sha", str(freeze.get("sha") or ""))
            from . import review_family_paused
            family_pauses = review_family_paused.blocked(
                designation, agents, project=item.get("app") or "",
                families=known_families, now=now,
                pilot=(review_pilots or {}).get(item.get("app") or "") or "",
                closed_hosts=closed_hosts, decisions=decision_coverages)
            age = _age(now, freeze.get("at_ts"))
            state = {
                "lot": ident, "title": item.get("title") or "",
                "app": item.get("app") or None,
                "assignee": item.get("assignee") or None,
                "frozen_ts": float(freeze.get("at_ts") or 0.0),
                "frozen": _iso(freeze.get("at_ts")),
                "verdict_ok_ts": _last_ok_on_head(lot_milestones, freeze),
                "sha": str(freeze.get("sha") or "")[:12] or None,
                #: #7435 : la tête gelée complète, pour comparer au
                #: `frozen_sha` enregistré par la composition du paquet.
                "frozen_sha": str(freeze.get("sha") or "") or None,
                "age_s": age, "pending_reviewers": [p["name"] for p in pending],
                "pending_paused": pending_paused,
                "blocked_verdict": bool(blocked),
                "missing_reviewer": bool(designation["missing"]),
                # #5430 : le manque et sa cause sont dits, pas seulement le
                # booléen : « 0 famille éligible » n'est pas « quorum atteint ».
                "missing_reviews": (int(designation.get("shortfall") or 0)
                                    if designation["missing"] else 0),
                "review_family_paused": family_pauses,
                "missing_cause": designation.get("cause") or None,
                "missing_reason": ((designation.get("why") or None)
                                   if designation["missing"] else None),
                "required_reviews": designation.get("required"),
                "acquired_reviews": designation.get("acquired"),
                #: #7804 : la désignation elle-même attend (provenance
                #: inconnue, plancher non couvert, tête introuvable) : ce n'est
                #: ni un avis dû nominatif ni « relu, attente paquet ».
                "designation_wait": designation.get("designation_wait"),
                "ready": (not pending and not designation["missing"]
                          and not designation.get("designation_wait")
                          and not blocked),
                "held": ident in held_lots,
            }
            qa.append(state)
            if blocked is not None:
                notes = author_review_notes(ident, state["frozen_ts"])
                decision = linked_decision(ident, blocked, notes)
                human_fix = bool(
                    _human_wait(state_by_lot.get(ident))
                    or declared_human_wait(ident, notes)
                    or decision)
                blocked_reviews.append({
                    "lot": ident, "title": item.get("title") or "",
                    "app": item.get("app") or None,
                    "assignee": blocked.get("debtor")
                                  or item.get("assignee") or None,
                    "held": ident in held_lots,
                    "sha": str(blocked.get("sha") or "")[:12] or None,
                    "blocked_ts": blocked["at_ts"],
                    "blocked": _iso(blocked["at_ts"]),
                    "age_s": _age(now, blocked["at_ts"]),
                    "reviewer": blocked.get("actor") or None,
                    #: #9846 : le correctif attend un humain (état
                    #: `waiting_human`, décision owner liée au correctif, ou
                    #: attente déclarée par son auteur) : ce n'est pas du
                    #: travail d'agent et `--check` ne sort pas 2 pour lui.
                    "human": human_fix,
                    "decision": decision,
                })
            for review in designation["pending"]:
                if _norm(review["name"]) == _norm(item.get("assignee")):
                    continue
                paused = pending_paused.get(_norm(review["name"]), "")
                gesture = (_paused_review_gesture(review["name"], paused)
                           if paused else
                           GESTURES["review"].format(who=review["name"], lot=ident))
                reviews_due.append({
                    "lot": ident, "reviewer": review["name"],
                    "sha": str(freeze.get("sha") or "")[:12] or None,
                    "designated_ts": review["designated_ts"],
                    "age_s": _age(now, review["designated_ts"]),
                    "title": item.get("title") or "",
                    "paused": paused or None,
                    "task": "review",
                    "gesture": gesture})
        # holds (les lots mergés peuvent encore attendre un déploiement)
        lot_holds: list[dict] = []
        rejected_window: list[str] = []
        wake = wake_state(lot_events)
        for hold in hold_by_lot.get(ident, {}).values():
            if terminal_ts is not None and float(hold.get("since") or 0.0) <= terminal_ts:
                continue
            note = str(hold.get("note") or "")
            by = hold.get("by")
            assignee = item.get("assignee")
            # #9933 : le hold d'un pilote assigné à son propre lot (découpage,
            # veille) garde son traitement (#3498, #4235, #6089) : l'âge de sa
            # pose, jamais celui de la série.
            self_hold = bool(by and assignee and _norm(by) == _norm(assignee)
                             and not hold.get("pilot"))
            # #9888 : l'âge d'un hold de l'assigné part du premier hold de sa
            # série ; reposer le hold ne remet pas le seuil à zéro.
            # #10725 : un nouveau gel coupe la série, l'âge repart du dernier
            # gel. #11053 : un rendu ou un changement d'assigné aussi.
            series_since = (_self_hold_series_since(
                lot_events, ident, by, hold=hold, allowed=closure_allowed,
                milestones=lot_milestones)
                if self_hold else None)
            since_ts = series_since if series_since is not None else hold.get("since")
            age = _age(now, since_ts)
            # #3498 : la déclaration externe est un geste de pilote ; un hold
            # ordinaire qui la porte ne soustrait pas son lot à `--check`.
            declared = planned_waits.external_hold(note, executors=human_routes)
            rejected_external = None
            # #10658 : la sonde de déploiement transcrit sur le lot de pose
            # l'attente owner d'un différé décidé par un pilote ; son acteur
            # mécanique n'est pas un pilote (sa levée ne lève que la sienne).
            if declared is not None and holds_authoritative \
                    and hold.get("pilot") is False \
                    and not _probe_actor(hold.get("by")):
                unreadable.append(
                    "lot %d: external wait declared by %s, not a pilot hold: "
                    "it stays an agent wait (#3498)"
                    % (ident, hold.get("by") or "?"))
                rejected_external = declared
                declared = None
            # #4235 : une fenêtre d'observation est un geste de pilote, comme
            # la déclaration externe ; une échéance illisible ne devine rien et
            # laisse le hold en attente d'agent (le sens sûr).
            # Le marqueur de roadmap épuisée se rouvre sur événement, sans date.
            window, due_ts = ((None, None) if file_decoupage.EXHAUSTED_RE.match(note)
                              else planned_waits.observation_for_hold(hold, wake=wake))
            if window is not None:
                if holds_authoritative and hold.get("pilot") is False:
                    # Le lot peut être couvert par la fenêtre d'un autre hold :
                    # le constat n'est écrit que si aucune fenêtre ne tient.
                    rejected_window.append(hold.get("by") or "?")
                    window = None
                else:
                    if ((due_ts is None or due_ts <= now)
                            and _decoupage_project(item) is not None):
                        # #11651 : « hold: fenêtre : » sans date lisible ni
                        # réveil, ou échue, datée d'office par la passe de
                        # découpage (#11640) : cette date fait foi.
                        auto, auto_due = _split_hold_window(hold, lot_events)
                        if auto is not None:
                            window, due_ts = auto, auto_due
                    if due_ts is None:
                        unreadable.append(
                            "lot %d: observation window due date unreadable: %s"
                            % (ident, window["due"] or "missing deadline"))
                        window = None
                    else:
                        window["due_ts"] = due_ts
            elif (declared is None and rejected_external is None
                  and (hold.get("pilot") or self_hold)
                  and _decoupage_project(item) is not None):
                # #11640 : la fenêtre datée d'office par la passe de découpage
                # (hold sans lot attendu, jusqu'à la prochaine tâche de
                # sous-usage) vaut celle du pilote, pour ce hold seulement.
                window, due_ts = _split_hold_window(hold, lot_events)
                if window is not None:
                    window["due_ts"] = due_ts
            device = match_device(note, devices)
            versions = _versions(note)
            version = max(versions) if versions else None
            # #7847 : « correctif fusionné non déployé » ne vaut que si le `#N`
            # cité est un lot réellement fusionné ; un correctif encore ouvert
            # ne peut pas attendre son staging, le hold reste ordinaire.
            undeployed = (
                bool(_UNDEPLOYED.search(note))
                or any(_version_gt(item, installed_triple) for item in versions)
            ) and not _cites_unmerged_fix(
                note, known=by_id, states=state_by_lot,
                milestones=milestones_by_lot, own=ident)
            entry = {
                "lot": ident, "title": item.get("title") or "",
                "app": item.get("app") or None,
                "assignee": item.get("assignee") or None,
                "by": hold.get("by"), "since_ts": since_ts,
                "since": _iso(since_ts), "age_s": age,
                "posed_ts": hold.get("since"),
                "cause": note, "pilot": bool(hold.get("pilot")),
                "self_hold": self_hold,
                "device": device, "undeployed": undeployed,
                "version": ".".join(str(p) for p in version) if version else None,
            }
            # #11122 : la même recherche de décision citée couvre les holds
            # de pilote ; seuls les self-holds héritent de waiting_human.
            # #9888 : un self-hold n'est humain que s'il nomme une demande de
            # décision encore ouverte du lot (ou si le lot attend une telle
            # demande) ; sinon il reste une attente d'agent. La note qui
            # réclame une décision owner sans **aucune** demande ouverte du
            # lot est signalée (une demande existante mais non nommée ne
            # prouve pas le lien, elle n'est donc pas citée à tort « sans
            # demande »).
            if self_hold or hold.get("pilot"):
                open_here: set[int] = set()
                for request in open_decisions.get(ident, ()):
                    try:
                        open_here.add(int(request.get("id")))
                    except (TypeError, ValueError):
                        continue
                named = {int(match.group(1))
                         for match in _DECISION_REF_RE.finditer(note)}
                # Une année (« décision 2026 ») n'est pas un identifiant.
                named = {number for number in named
                         if not 1900 <= number <= 2100}
                # #9888 : décisions et lots sont deux espaces d'identifiants
                # distincts. Une collision avec un numéro de lot (le lot
                # lui-même compris) n'écarte pas une référence qu'une demande
                # ouverte du lot reconnaît explicitement : c'est la demande
                # qui tranche, pas l'existence d'un lot du même numéro. Les
                # autres numéros de lot restent des références de lot.
                pending_ids = {number for number, status in decision_states.items()
                               if status == "pending"}
                explicit = {int(m.group(1)) for m in re.finditer(
                    r"d[ée]cision(?:\s+owner)?\s*(?:#|n[°o]\s*)?(\d+)\b",
                    note, re.I)}
                named.difference_update(set(by_id) - open_here - explicit)
                open_named = named & pending_ids
                if ident not in open_here:
                    named.discard(ident)
                state = state_by_lot.get(ident)
                entry["open_decision"] = bool(
                    open_named
                    or (self_hold and state == lifecycle.WAITING_HUMAN and open_here))
                entry["open_decision_ids"] = sorted((open_here | open_named) if self_hold else open_named)
                entry["decision_claimed"] = bool(
                    _human_wait(state, note)
                    or _OWNER_DECISION_RE.search(note))
            if undeployed and decisions_citing.get(ident):
                # #11479 : la pose attend une décision owner ouverte qui cite
                # le lot (#11324, #11363 sous #272195) : attente humaine.
                entry["undeployed_decision_ids"] = sorted(decisions_citing[ident])
            if declared is not None:
                entry["external"] = declared
            if rejected_external is not None:
                entry["external_rejected"] = rejected_external
            if window is not None:
                entry["observation"] = window
            elif (self_hold and declared is None and not device
                  and not undeployed):
                # #10167 : `hold: … --wake-at` de l'assigné (consigne de
                # `adapters.SCHEDULED_WAKE_PROMPT`) date son attente, dans une
                # borne de durée ; le réveil échu la rend à l'attente d'agent.
                own_wake = planned_waits.self_wake_window(hold, wake=wake, now=now)
                if own_wake is not None:
                    entry["self_wake"] = own_wake
            holds_out.append(entry)
            lot_holds.append(entry)
            if device:
                entry["device_unavailable"] = True
                device_holds.append(entry)
            if undeployed:
                entry["held_by_undeployed"] = True
                undeployed_holds.append(entry)
        declared_here = [entry for entry in lot_holds if entry.get("external")]
        if declared_here:
            chosen = max(declared_here,
                         key=lambda entry: float(entry.get("since_ts") or 0.0))
            external_by_lot[ident] = chosen
            for entry in lot_holds:
                entry["external_lot"] = True
        # #4235 : une fenêtre déclarée couvre les autres retenues du lot (le
        # témoin #4027 porte deux holds, dont un de l'assigné non pilote) ;
        # une attente externe, plus explicite, garde la priorité.
        window_here = [entry for entry in lot_holds if entry.get("observation")]
        if window_here and ident not in external_by_lot:
            chosen = max(window_here,
                         key=lambda entry: float(entry.get("since_ts") or 0.0))
            window_by_lot[ident] = chosen
            for entry in lot_holds:
                entry["window_lot"] = True
        elif rejected_window:
            for by in rejected_window:
                unreadable.append(
                    "lot %d: observation window declared by %s, not a pilot "
                    "hold: it is not a window (#4235)" % (ident, by))
        # réveils
        if (wake is not None and wake.get("due_ts") is not None
                and not (terminal_ts is not None
                         and float(wake.get("since") or 0.0) <= terminal_ts)):
            entry = {
                "lot": ident, "title": item.get("title") or "",
                "app": item.get("app") or None,
                "assignee": item.get("assignee") or None,
                "by": wake.get("by"), "due_ts": wake["due_ts"],
                "due": _iso(wake["due_ts"]),
                "due_in_s": float(wake["due_ts"]) - now,
                "why": wake.get("why") or "", "since": _iso(wake.get("since")),
                "overdue": float(wake["due_ts"]) < now,
            }
            wakes_out.append(entry)
            wake_by_lot[ident] = entry

    # #10723 : un lot relu reporté de façon déterministe (migration déjà
    # réservée par un autre lot dans le train, ou note de pilote `Hors
    # paquet` motivée qui nomme le lot bloquant) n'attend pas un paquet : il
    # est « bloqué par #N », hors qa_merge. Le geste est porté par le lot
    # bloquant, qui reste la destination de l'attente.
    deferrals = packet_deferral.train_blockers(
        train_documents or (), milestones_by_lot=milestones_by_lot)
    known_lots = set(by_id) | set(milestones_by_lot)

    def note_pilots_for(app: str) -> list[str]:
        if not review_pilots:
            return []
        chosen = str((review_pilots or {}).get(app) or "").strip()
        if chosen:
            return [chosen]
        values = [str(name).strip() for name in (review_pilots or {}).values()
                  if str(name or "").strip()]
        return sorted(set(values))

    blocked_lots: dict[int, dict] = {}
    for row in qa:
        ident = int(row["lot"])
        app = str(row.get("app") or "")
        found = deferrals.get((app, ident))
        source = "train"
        if found is None:
            item = by_id.get(ident) or {}
            found = packet_deferral.pilot_note_blocker(
                events_by_lot.get(ident, ()), own_lot=ident,
                assignee=item.get("assignee") or row.get("assignee"),
                known_lots=known_lots, pilots=note_pilots_for(app),
                milestones_by_lot=milestones_by_lot)
            source = "note"
        if found is None:
            continue
        blocker = int(found.get("blocker") or 0)
        if blocker <= 0 or blocker == ident:
            continue
        blocked_lots[ident] = {
            "blocker": blocker, "source": source,
            "reason": str(found.get("reason") or ""),
            "checked_ts": found.get("checked_ts"),
        }
        row["blocked_by"] = blocker
        row["blocker"] = blocker
        row["blocked_reason"] = str(found.get("reason") or "")
        row["blocked_source"] = source

    # Une cible qui est la branche d'un lot encore ouvert est une dépendance :
    # le lot ne peut pas entrer seul dans un paquet, il suit le lot parent
    # (dont le hold, s'il y en a un, porte déjà l'attente) (#3437). #6214 :
    # un prérequis explicite encore bloquant suit la même règle ; le rapport
    # le nomme, et le prérequis porte le lot dépendant.
    dependents_by_lot: dict[int, list[int]] = {}
    for row in qa:
        ident = int(row["lot"])
        blocked = blocked_lots.get(ident)
        if blocked is not None:
            dependents_by_lot.setdefault(int(blocked["blocker"]), []).append(ident)
        parent = _target_lot(ident, by_id[ident], open_branches)
        if parent is not None:
            row["depends_on"] = parent
            dependents_by_lot.setdefault(parent, []).append(ident)
        prerequisites = sorted(blocked_by.get(ident, ()))
        if prerequisites:
            row.setdefault("depends_on", prerequisites[0])
            row["blocking_dependencies"] = prerequisites
            for blocker in prerequisites:
                dependents_by_lot.setdefault(blocker, []).append(ident)

    # -- tableau des attentes de plus de 2 h --------------------------------
    waits: list[dict] = []

    def dependents_of(lot) -> dict:
        """Les lots relus que ce lot transporte : leur attente est la sienne."""
        children = dependents_by_lot.get(int(lot))
        return {"dependents": sorted(set(children))} if children else {}

    def add_wait(kind, entry, since, who, gesture, level=1, human=False, **extra):
        age = _age(now, since)
        if age is None or age < wait_s:
            return
        waits.append(dict({"kind": kind, "lot": entry.get("lot"),
                           "title": entry.get("title") or "",
                           "app": entry.get("app") or None,
                           "since_ts": since, "since": _iso(since),
                           "age_s": age, "who": who, "gesture": gesture,
                           "level": level, "human": bool(human)}, **extra))

    from . import lot_class
    canon_clones = [("", str(slug).strip().lower())
                    for slug in canon_repos or () if str(slug or "").strip()]
    if next_packet is not None:
        from zoneinfo import ZoneInfo
        merge_gesture = GESTURES["qa_merge"].format(
            slot=datetime.datetime.fromtimestamp(
                float(next_packet), ZoneInfo(zone)).strftime("%H:%M"))
    else:
        merge_gesture = GESTURES["qa_merge_no_slot"]
    family_paused_lots: dict[int, tuple[list, float]] = {}
    holds_by_lot: dict[int, list] = {}
    for hold in holds_out:
        holds_by_lot.setdefault(int(hold["lot"]), []).append(hold)
    for row in qa:
        state = state_by_lot.get(int(row["lot"]))
        wait = row.get("designation_wait") or {}
        declared = (external_by_lot.get(int(row["lot"])) or {}).get("external") or {}
        recorded_owner = str(declared.get("executor") or "") in ("owner", "avatar")
        #: #7804 : une provenance inconnue dont la voie owner est consignée
        #: (hold `attente owner`/`attente avatar`) est une attente humaine
        #: explicite. Elle est dite même sous la retenue : `ready` est faux et
        #: le rapport nomme la désignation, pas seulement le hold qui la porte.
        owner_provenance = bool(wait.get("provenance")) and recorded_owner
        if row.get("held") and not owner_provenance:
            # #10328 : la retenue ne masque pas une famille en pause dont le
            # quorum dépend (`review_family_paused.blocked` ne rend une pause
            # que si aucune autre famille ne le complète). Aucun geste n'existe
            # avant la reprise : le lot est rangé parmi les attentes datées,
            # échéance à la reprise la plus proche ; sans reprise lisible, le
            # doute laisse l'attente du hold.
            # B cx2 : seuls les holds liés à la pause sont rangés ainsi ; un
            # hold indépendant (self-hold de l'assigné, autre cause) garde son
            # attente et son geste (`_hold_awaits_family`).
            pauses = row.get("review_family_paused") or []
            resumes = [pause.get("resume_ts") for pause in pauses]
            if (pauses and None not in resumes and now < min(resumes)
                    and all(_hold_awaits_family(hold, pauses)
                            for hold in holds_by_lot.get(int(row["lot"]), ()))):
                family_paused_lots[int(row["lot"])] = (pauses, min(resumes))
            continue                    # la retenue active porte already sa cause
        # #7233 : an old freeze on a lot returned to intake does not make
        # its dependency wait a review wait. QA lots still need their reviews.
        if state == "intake" and row.get("blocking_dependencies"):
            continue
        reviewers = row["pending_reviewers"]
        #: #10357 : une retenue déclarée (owner/avatar, #7804/#3498) porte
        #: elle-même l'attente — humaine, et relancée au bureau. Tant qu'elle
        #: tient, aucun geste de relecteur n'est dû : la ligne dit la
        #: désignation que la retenue suspend (`qa_designation`, humaine),
        #: jamais un avis ordinaire de niveau 1. Une retenue `externe` est déjà
        #: sortie plus haut avec les attentes externes (#3498).
        held_here = bool(row.get("held"))
        if held_here:
            reviewers = []
        if row.get("review_family_paused") and not held_here:
            pauses = row["review_family_paused"]
            covered = [pause for pause in pauses if pause.get("decision")]
            if covered and len(covered) == len(pauses):
                # #8264 : la décision owner signée couvre la pause jusqu'à son
                # échéance. L'attente est listée à part et `--check` ne sort
                # pas 2 : aucun geste n'existe avant cette date, où la ligne
                # redevient une attente ordinaire.
                until = min(float(pause["decision"]["until"]) for pause in pauses)
                cited = ", ".join("#%d" % int(pause["decision"]["id"])
                                  for pause in pauses)
                add_wait(
                    "review_family_paused", row, row["frozen_ts"],
                    ", ".join(pause["family"] for pause in pauses),
                    GESTURES["review_family_paused_decided"].format(
                        decisions=cited, until=_iso(until)),
                    level=0, human=False, decided=True, pauses=pauses,
                    decisions=[pause["decision"] for pause in pauses],
                    decision_until=until, decision_until_iso=_iso(until))
            else:
                add_wait("review_family_paused", row, row["frozen_ts"],
                         ", ".join(pause["family"] for pause in pauses),
                         "vérifier le compte de repli ou demander une décision de plafond",
                         pauses=pauses)
        elif reviewers:
            paused = row.get("pending_paused") or {}
            if paused and len(paused) == len(reviewers):
                # #6664 : tous les avis dus sont chez un relecteur en pause.
                # Le débit ne prescrit pas de le relancer : le pilote porte le
                # geste (autre relecteur, ou attendre la levée).
                add_wait("qa", row, row["frozen_ts"], "pilote",
                         "relecteur(s) en pause : %s — pilote, désigner un autre "
                         "relecteur ou attendre la levée"
                         % ", ".join("%s (%s)" % (name, paused[_norm(name)])
                                     for name in reviewers),
                         human=_human_wait(state), paused=True)
            else:
                # #6667 : un geste par relecteur — relance pour un actif,
                # pilote pour un relecteur en pause. Une attente mixte ne
                # prescrit jamais de relancer celui qui est en pause.
                gesture = ", ".join(
                    _paused_review_gesture(name, paused[_norm(name)])
                    if _norm(name) in paused else
                    GESTURES["review"].format(who=name, lot=row["lot"])
                    for name in reviewers)
                add_wait("qa", row, row["frozen_ts"], ", ".join(reviewers),
                         gesture, human=_human_wait(state))
        elif row.get("blocked_verdict"):
            continue                    # l'avis bloquant a son attente dédiée
        elif row.get("designation_wait"):
            # #7804 : la désignation du gel attend une preuve (provenance des
            # auteurs, tête introuvable, plancher non couvert). Ce n'est pas un
            # avis dû ni un lot « relu, en attente du paquet » : la ligne dit la
            # cause, et le geste la traite. Une provenance inconnue dont la voie
            # owner est consignée (hold `attente owner`/`attente avatar`, #3498)
            # est une attente humaine explicite, hors `--check` ; une
            # indisponibilité technique reste une attente d'agent.
            cause = " ".join(str(wait.get("why") or "").split())
            human = _human_wait(state, cause) or owner_provenance
            #: #11695 : une provenance soumise à une décision owner ouverte
            #: qui cite le lot ou le commit est couverte par cette décision,
            #: comme un hold qui cite une décision (`decision_waits`, hors
            #: --check) ; le bucket humain existant (état `waiting_human` ou
            #: voie owner consignée) garde sa priorité.
            decisions_here = provenance_decision_ids(int(row["lot"]), wait)
            if decisions_here:
                gesture = GESTURES["qa_designation_decision"].format(
                    cause=cause or "cause non lisible",
                    decisions=", ".join("#%d" % ident
                                        for ident in decisions_here))
            else:
                gesture = GESTURES["qa_designation"].format(
                    lot=row["lot"], cause=cause or "cause non lisible")
            if recorded_owner:
                #: la voie owner consignée porte déjà le geste attendu (#3498) :
                #: le citer rend la ligne lisible sans ouvrir le hold.
                route = " ".join(str(declared.get("gesture") or "").split())
                if route:
                    gesture += " — voie owner consignée : %s" % route[:240]
            extra = ({"decided": True, "decision_ids": decisions_here}
                     if decisions_here else {})
            add_wait("qa_designation", row,
                     wait.get("since_ts") or row["frozen_ts"],
                     "owner" if (recorded_owner or decisions_here)
                     else "désignation",
                     gesture, human=human, cause=cause or None,
                     provenance=bool(wait.get("provenance")),
                     unavailable=bool(wait.get("unavailable")),
                     **extra)
        elif held_here:
            #: #10357 : la retenue déclarée porte l'attente ; même sans
            #: désignation à dire, aucun geste de relecteur n'est ajouté.
            continue
        elif row.get("missing_reviewer"):
            # #5430 : le geste porte la cause de la marque (aucune famille
            # éligible, N familles éligibles), pas seulement « aucun
            # relecteur » qui laisserait croire à un oubli de désignation.
            cause = row.get("missing_cause") or ""
            gesture = GESTURES["no_reviewer"].format(lot=row["lot"])
            if cause:
                gesture += " — cause : %s" % cause
            add_wait("qa", row, row["frozen_ts"], "aucun relecteur", gesture,
                     human=_human_wait(state), cause=cause or None,
                     missing=int(row.get("missing_reviews") or 0))
        else:
            blocked = blocked_lots.get(int(row["lot"]))
            if blocked is not None:
                blocker = int(blocked["blocker"])
                since = max(
                    row["frozen_ts"], row.get("verdict_ok_ts") or 0.0,
                    _left_state(events_by_lot.get(int(row["lot"]), []),
                                lifecycle.WAITING_HUMAN) or 0.0)
                add_wait("blocked_by", row, since,
                         "bloqué par #%d" % blocker,
                         GESTURES["blocked_by"].format(blocker=blocker),
                         level=2, human=_human_wait(state),
                         blocked_by=blocker, blocker=blocker,
                         blocked_reason=blocked.get("reason"),
                         blocked_source=blocked.get("source"),
                         **dependents_of(row["lot"]))
                continue
            if row.get("depends_on") or row.get("blocking_dependencies"):
                continue                # l'attente est celle du prérequis
            # #7435 : un lot déjà membre d'un porteur non terminé à sa tête
            # gelée n'attend pas le paquet — il y est (témoin #7374, #7063,
            # #7150, #7375 dans le paquet 634 le 14/11 à 23:15Z). Classe
            # `in_packet` de niveau 0 : visible sur la ligne `qa`, jamais une
            # attente lente ni une sortie 2. Un porteur terminé ou composé sur
            # une autre tête ne prouve rien et laisse la ligne revenir.
            # #7445 : un porteur en retenue (`blocked`, `waiting_human`) ne
            # porte plus son membre : sa ligne `qa_merge` revient, liée au
            # porteur. Un porteur `waiting_human` est une attente humaine
            # (décision owner ouverte), donc hors `--check` ; `blocked` est un
            # geste d'agent (pilote) et reste une attente lente.
            # #8540 : un membre enrôlé dans un paquet de train encore porteur
            # (`_TRAIN_CARRYING`) est déjà dans sa voie d'atterrissage : le
            # pilote n'a pas à le ranger dans un prochain paquet (témoin
            # #8528, unique membre du train nexlink en CI à 09:15Z). Un train
            # en pause, invalidé, en drainage ou terminé ne le porte plus.

            # #10088 : la fusion est constatée mais la clôture retenue pour
            # critère non vérifié : le geste dû est la mesure de l'assigné,
            # hors qa_merge et hors panier (le composeur voit déjà la tête
            # dans la cible et ne la reprend pas). Les jalons et le journal se
            # relisent pour CE lot : `freeze`/`lot_events` de la boucle
            # précédente sont ceux du dernier lot lu, pas de celui-ci.
            row_lot = int(row["lot"])
            row_freeze = _latest_freeze(milestones_by_lot.get(row_lot, []))
            withheld = _criterion_withheld(
                row_freeze, events_by_lot.get(row_lot, []))
            if withheld is not None:
                # #10179 : un réveil armé ou une fenêtre d'observation, non
                # échus, sont la fenêtre de mesure déclarée : rien à relancer
                # avant l'échéance ; échue, la ligne revient (et le réveil
                # garde son `wake_overdue`).
                armed = wake_by_lot.get(row_lot)
                if armed is not None and float(armed["due_ts"]) > now:
                    continue
                window = window_by_lot.get(row_lot)
                if (window is not None
                        and now < float(window["observation"]["due_ts"])):
                    continue
                assignee = row.get("assignee") or "l'assigné"
                add_wait("criterion", row, withheld, assignee,
                         GESTURES["criterion"].format(who=assignee,
                                                      lot=row["lot"]),
                         level=2,
                         human=(_human_wait(state)
                                or str(assignee).startswith("human:")))
                continue
            # #10406 : un lot du canon n'entre dans aucun paquet
            # (paquet-candidats l'écarte, #9754) : l'attente nomme la fusion
            # de sa PR de canon par le pilote, à la tête gelée.
            if lot_class.canon_lot(by_id.get(row_lot) or {}, canon_clones,
                                   milestones_by_lot.get(row_lot, [])):
                since = max(row["frozen_ts"], row.get("verdict_ok_ts") or 0.0)
                add_wait("canon_merge", row, since, "pilote",
                         GESTURES["canon_merge"].format(
                             sha=str(row.get("frozen_sha") or "?")[:12]),
                         level=2, human=_human_wait(state),
                         **dependents_of(row["lot"]))
                continue
            member = _open_packet_member(row, packets_by_lot)
            if member is None:
                member = _open_packet_member(row, train_packets_by_lot)
            packet = None
            if member is not None:
                carrier = str(member.get("package_state") or "")
                if carrier not in lifecycle.WAITING:
                    row["in_packet"] = int(member["package_id"])
                    if member.get("train"):
                        row["in_train"] = member["train"]
                    continue
                packet = {"package_id": int(member["package_id"]),
                          "state": carrier}
                row["packet_wait"] = packet
            # #6423 : un réveil armé ou une fenêtre d'observation, non échus,
            # sont des attentes voulues et datées : le lot n'est pas encore
            # « en attente du paquet » et rien n'est actionnable avant
            # l'échéance (témoin #659, rappelé 30 h à tort). Le réveil échu,
            # lui, garde son geste propre (`wake_overdue`) et cette ligne.
            armed = wake_by_lot.get(int(row["lot"]))
            if armed is not None and float(armed["due_ts"]) > now:
                continue
            window = window_by_lot.get(int(row["lot"]))
            if (window is not None
                    and now < float(window["observation"]["due_ts"])):
                continue
            extra = dependents_of(row["lot"])
            who = "paquet"
            if packet is not None:
                who = "paquet #%d" % packet["package_id"]
                extra.update({"packet": packet["package_id"],
                              "packet_state": packet["state"]})
            # #8320 : l'attente du paquet court du dernier verdict `ok` de la
            # tête gelée (comme `packet_parallel.daily_waits`), jamais avant le
            # gel : un lot validé à 16:10 n'attend pas le paquet depuis 12:35.
            # #9885 : ni pendant une attente humaine : le temps passé en
            # `waiting_human` (décision owner ouverte) n'est pas une attente du
            # paquet ; l'âge repart de la sortie (témoin #9762, 4 h 06
            # affichées pour 6 min après la décision signée).
            since = max(row["frozen_ts"], row.get("verdict_ok_ts") or 0.0,
                        _left_state(events_by_lot.get(int(row["lot"]), []),
                                    lifecycle.WAITING_HUMAN) or 0.0)
            row["packet_wait_since_ts"] = since
            add_wait("qa_merge", row, since, who, merge_gesture, level=2,
                     human=(_human_wait(state)
                            or (packet is not None
                                and packet["state"] == lifecycle.WAITING_HUMAN)),
                     **extra)
    def window_open(lot) -> bool:
        """#4235 : la fenêtre d'observation du lot tient encore (non échue)."""
        window = window_by_lot.get(int(lot))
        return (window is not None and int(lot) not in external_by_lot
                and now < float(window["observation"]["due_ts"]))

    for row in blocked_reviews:
        if (state_by_lot.get(int(row["lot"])) == "intake"
                and blocked_by.get(int(row["lot"]))):
            continue
        # #7090 : une correction due sous une fenêtre d'observation non échue
        # est dans `window_waits` (attente voulue et datée) ; elle redevient
        # une attente `blocking_review` à l'échéance, sans retour au backlog.
        if window_open(row["lot"]):
            row["window"] = True
            continue
        #: #9846 : l'auteur n'est pas relancé sur un correctif que le lot
        #: attend d'un humain (état `waiting_human`, décision owner ouverte,
        #: ou attente déclarée par lui). La ligne reste listée, en attente
        #: humaine, avec l'échéance de la décision quand il y en a une.
        decision = row.get("decision") or {}
        extra = {}
        gesture = GESTURES["blocking_review"].format(
            who=row.get("assignee") or "l'auteur")
        if decision:
            until = _iso(decision.get("due_ts"))
            extra = {"decision_id": int(decision["id"]),
                     "decision_until": decision.get("due_ts"),
                     "decision_until_iso": until}
            gesture = GESTURES["blocking_review_decision"].format(
                decision="#%d" % int(decision["id"]),
                until=until or "sans échéance")
        add_wait("blocking_review", row, row["blocked_ts"],
                 row.get("assignee") or row.get("reviewer") or "auteur",
                 gesture, level=1, human=bool(row.get("human")), **extra)
    hold_waits_from = len(waits)
    hold_meta: dict[int, dict[str, dict]] = {}
    for row in holds_out:
        hold_meta.setdefault(int(row["lot"]), {})[str(row.get("by") or "?")] = {
            "pilot": bool(row.get("pilot")),
            "self_hold": bool(row.get("self_hold")),
            "posed_ts": row.get("posed_ts")}
        if int(row["lot"]) in external_by_lot:
            continue                    # #3498 : attente externe, pas d'agent
        window = window_by_lot.get(int(row["lot"]))
        if (window is not None
                and now < float(window["observation"]["due_ts"])):
            continue                # #4235 : fenêtre voulue et datée, à part
        own_wake = row.get("self_wake")
        if own_wake is not None:
            # #10167 : rangé parmi les fenêtres datées jusqu'au réveil ; il ne
            # couvre que le hold de l'assigné, pas ceux des autres détenteurs.
            window_waits.append({
                "lot": row["lot"], "title": row.get("title") or "",
                "app": row.get("app") or None,
                "assignee": row.get("assignee"),
                "who": row.get("by"), "kind": "hold_wake",
                "state": state_by_lot.get(int(row["lot"])),
                "since_ts": row.get("since_ts"), "since": row.get("since"),
                "age_s": row.get("age_s"),
                "gesture": _window_gesture(own_wake, own_wake["due"]),
                "declared": own_wake["motif"], "hold_by": row.get("by"),
                "cause": row.get("cause"),
                "due_ts": own_wake["due_ts"], "due": _iso(own_wake["due_ts"]),
                "due_in_s": float(own_wake["due_ts"]) - now,
                **dependents_of(row["lot"]),
            })
            continue
        drained = (None if row.get("device") or row.get("undeployed")
                   else drained_host_named(row.get("cause")))
        if drained is not None:
            # #11699 : le lot attend le retour d'un hôte à l'arrêt normal (les
            # lots de ménage propres à un hôte ne se traitent que de lui) :
            # fenêtre datée, hors `slow_waits`, tant que ses prises sont
            # fermées. L'échéance est le réveil armé du lot s'il est à venir,
            # sinon le retour de l'hôte (pas de date inventée).
            armed = wake_by_lot.get(int(row["lot"]))
            due_ts = (float(armed["due_ts"])
                      if armed is not None and not armed.get("overdue")
                      else None)
            due = (_iso(due_ts) if due_ts is not None
                   else "le retour de %s" % drained["host"])
            window_waits.append({
                "lot": row["lot"], "title": row.get("title") or "",
                "app": row.get("app") or None,
                "assignee": row.get("assignee"),
                "who": drained["host"], "kind": "hold_host_drained",
                "state": state_by_lot.get(int(row["lot"])),
                "since_ts": row.get("since_ts"), "since": row.get("since"),
                "age_s": row.get("age_s"),
                "gesture": GESTURES["hold_host_drained"].format(
                    host=drained["host"], mode=drained["mode"],
                    age=drained["age"], due=due),
                "hold_by": row.get("by"), "cause": row.get("cause"),
                "host_wait": drained,
                "due_ts": due_ts, "due": due,
                "due_in_s": None if due_ts is None else due_ts - now,
                **dependents_of(row["lot"]),
            })
            continue
        # #9888 : un self-hold qui nomme une dépendance déclarée encore
        # ouverte ne porte pas d'attente d'agent propre — la dépendance a la
        # sienne (même règle que #3437 et #6214). Une attente sur appareil ou
        # sur correctif non déployé garde son signal distinct.
        if (row.get("self_hold") and not row.get("pilot")
                and not row.get("device") and not row.get("undeployed")):
            dependencies_here = set(blocked_by.get(int(row["lot"]), ()))
            parent = _target_lot(int(row["lot"]), by_id[int(row["lot"])],
                                 open_branches)
            if parent is not None:
                dependencies_here.add(parent)
            cited = {int(match.group(1)) for match in _CITED_LOT.finditer(
                str(row.get("cause") or ""))}
            depends = sorted(cited & dependencies_here)
            if depends and not any(
                    state_by_lot.get(blocker) == lifecycle.WAITING_HUMAN
                    or open_decisions.get(blocker) for blocker in depends):
                row["depends_on"] = depends
                continue
        # #6215 : un hold posé sur le lot de découpage avant la note
        # `roadmap: épuisée` est couvert par elle. Le lot reste ouvert dans
        # l'état documenté du canon §4 (« laissez ce lot ouvert ») : ce n'est
        # pas une attente d'agent à relancer, et la ligne de capacité dit déjà
        # la feuille de route épuisée. Il reste listé, à part, et hors
        # `--check`. Un hold reposé après la note est un geste nouveau.
        roadmap = roadmap_by_lot.get(int(row["lot"]))
        if (roadmap is not None
                and float(row.get("since_ts") or 0.0)
                <= float(roadmap[1].get("at_ts") or 0.0)):
            roadmap_waits.append({
                "lot": row["lot"], "title": row.get("title") or "",
                "app": row.get("app") or None,
                "assignee": row.get("assignee") or None,
                "by": row.get("by"), "kind": "hold_roadmap",
                "project": roadmap[0],
                "state": state_by_lot.get(int(row["lot"])),
                "since_ts": row.get("since_ts"), "since": row.get("since"),
                "age_s": row.get("age_s"), "cause": row.get("cause"),
                "roadmap_exhausted": dict(roadmap[1]),
                "gesture": ("feuille de route épuisée : ajouter des entrées "
                            "ou une décision owner (`ameesh decide`), ou noter "
                            "`roadmap: rouverte %s` sur le lot ; le hold peut "
                            "être levé" % roadmap[0]),
            })
            continue
        state = state_by_lot.get(int(row["lot"]))
        # #10410 : un lot dont la livraison est enregistrée ne peut plus porter
        # une attente d'agent : son hold n'a plus d'objet. `merged` est
        # l'orthographe historique de `delivered` encore lue au journal ;
        # `delivered` et `promoted` sont terminaux et écartés plus haut. Le
        # hold résiduel est listé à part, hors `slow_waits` et hors `--check`.
        # Le hold de déploiement garde son signal distinct : le contenu est
        # livré, pas encore en staging (canon §11 bis).
        if state in lifecycle.DELIVERED and not row.get("undeployed"):
            residual_holds.append({
                "lot": row["lot"], "title": row.get("title") or "",
                "app": row.get("app") or None,
                "assignee": row.get("assignee") or None,
                "by": row.get("by"), "kind": "hold_residual",
                "state": state,
                "since_ts": row.get("since_ts"), "since": row.get("since"),
                "age_s": row.get("age_s"), "cause": row.get("cause"),
                "gesture": GESTURES["hold_residual"],
                **dependents_of(row["lot"]),
            })
            continue
        self_hold = bool(row.get("self_hold") and not row.get("pilot"))
        human_blockers = []
        if not row.get("undeployed") and not row.get("device"):
            blockers = set(blocked_by.get(int(row["lot"]), ()))
            if self_hold:
                parent = _target_lot(int(row["lot"]), by_id[int(row["lot"])],
                                     open_branches)
                cited = {int(match.group(1)) for match in _CITED_LOT.finditer(
                    str(row.get("cause") or ""))}
                if parent is not None and parent in cited:
                    blockers.add(parent)
            for blocker in sorted(blockers):
                requests = open_decisions.get(blocker, ())
                if state_by_lot.get(blocker) == lifecycle.WAITING_HUMAN or requests:
                    human_blockers.append({"lot": blocker, "decisions": sorted(
                        int(request["id"]) for request in requests if request.get("id") is not None)})
        if human_blockers:
            add_wait("hold", row, row["since_ts"], row.get("by") or "?",
                     "attendre le bloqueur humain : " + ", ".join(
                         "#%d" % b["lot"] + (" (décisions " + ", ".join(
                             "#%d" % d for d in b["decisions"]) + ")"
                             if b["decisions"] else "") for b in human_blockers),
                     level=2, human=True, blocking_human=human_blockers,
                     **dependents_of(row["lot"]))
            continue
        if (self_hold and not row.get("open_decision")
                and not row.get("open_decision_ids")
                and row.get("decision_claimed")
                and not row.get("device") and not row.get("undeployed")):
            # #9888 / AUDITEUR point 12.1 : l'assigné déclare attendre une
            # décision humaine qu'aucune demande `ameesh decide` du lot ne
            # porte. Le hold reste une attente d'agent ; le signalement dit le
            # geste qui manque (poser la demande, ou reprendre le travail).
            row["flag"] = (
                "attente humaine sans demande ouverte (point 12.1) : "
                "poser la demande (`ameesh decide ask --lot %d --question "
                "\"…\"`) ou reprendre le travail et lever le hold (`unhold: …`)"
                % int(row["lot"]))
        # canon §11 bis : un correctif fusionné non déployé se traite sans
        # l'owner ; même une note qui cite une règle ou un go de l'owner ne
        # rend pas cette attente humaine (revue dev1 du 24/10, B1).
        # #11479 : seule une demande `ameesh decide` ouverte qui cite le lot
        # la rend humaine (la pose attend la réponse), jamais une note.
        if row.get("undeployed"):
            human = bool(row.get("undeployed_decision_ids"))
        elif self_hold:
            # #9888 : seule une demande de décision réellement ouverte du lot
            # rend le self-hold humain, jamais une simple formule.
            human = bool(row.get("open_decision"))
        else:
            human = _human_wait(state, row.get("cause"))
        if (int(row["lot"]) in family_paused_lots and not row.get("device")
                and not row.get("undeployed")):
            continue                # #10328 : la pause de famille, datée, à part
        if (row.get("pilot") and row.get("open_decision")
                and not row.get("device") and not row.get("undeployed")):
            ids = row.get("open_decision_ids") or []
            add_wait("hold", row, row["since_ts"], row.get("by") or "?",
                     "attendre la décision humaine citée : " + ", ".join(
                         "#%d" % ident for ident in ids),
                     level=2, decided=True, decision_ids=ids,
                     **dependents_of(row["lot"]))
        elif row.get("device"):
            add_wait("hold_device", row, row["since_ts"], row.get("by") or "?",
                     GESTURES["hold_device"], level=2, device=row["device"],
                     human=human, **dependents_of(row["lot"]))
        elif row.get("undeployed"):
            # #10439 : le composant vient de l'acteur mécanique
            # `ameesh:undeployed:<composant>` ; un hold historique sans
            # composant garde l'acteur comme détenteur.
            try:
                from . import undeployed_holds as undeployed_mod
                component = undeployed_mod.component_of(row.get("by"))
            except Exception:  # noqa: BLE001 - un nom lisible n'est pas la porte
                component = None
            add_wait("hold_undeployed", row, row["since_ts"],
                     component or row.get("by") or "?",
                     ("attendre la décision owner citée : " + ", ".join(
                         "#%d" % ident for ident in row["undeployed_decision_ids"]))
                     if human else GESTURES["hold_undeployed"], level=2,
                     version=row.get("version"), component=component,
                     human=human, **({"decision_ids": row["undeployed_decision_ids"]}
                                     if human else {}),
                     **dependents_of(row["lot"]))
        elif row.get("pilot") and state == lifecycle.VALIDATED:
            # #6089 : le quorum a validé le lot sous un hold de pilote, qui
            # lui survit (#5758). La condition du hold peut être remplie sans
            # que personne le dise : ce n'est jamais une attente humaine, même
            # si la cause cite un geste de l'owner. L'âge part de la
            # validation, ou d'un hold reposé depuis (le pilote a répondu).
            validated_ts = _entered_state(
                events_by_lot.get(int(row["lot"]), []), lifecycle.VALIDATED)
            since = max(float(row.get("since_ts") or 0.0),
                        float(validated_ts or 0.0)) or row["since_ts"]
            add_wait("hold_validated", row, since, row.get("by") or "?",
                     GESTURES["hold_validated"].format(who=row.get("by") or "?"),
                     level=2, human=False, cause=row.get("cause") or None,
                     validated=_iso(validated_ts), **dependents_of(row["lot"]))
        elif row.get("external_rejected"):
            # #11116 : relancer le détenteur ne fait que réécrire le hold ;
            # le pilote du projet reprend l'attente externe ou la lève.
            rejected = row["external_rejected"]
            pilot = str((review_pilots or {}).get(row.get("app") or "")
                        or "").strip()
            add_wait("hold", row, row["since_ts"], pilot or "pilote",
                     GESTURES["hold_external_pilot"].format(
                         holder=row.get("by") or "?", who=pilot or "du projet",
                         executor=rejected.get("executor") or "?",
                         gesture=rejected.get("gesture") or "…"),
                     level=2, human=human, flag=row.get("flag"),
                     holder=row.get("by") or "?",
                     **dependents_of(row["lot"]))
        else:
            unreachable = unreachable_host(row.get("by"))
            if unreachable is not None:
                # #10392 : relancer un détenteur dont l'hôte a les claims
                # fermés n'ouvrira aucun tour ; le geste dû est de réaffecter.
                add_wait("hold", row, row["since_ts"], row.get("by") or "?",
                         GESTURES["hold_unreachable"].format(
                             host=unreachable["host"],
                             who=row.get("by") or "?",
                             age=unreachable["age"],
                             reason=unreachable["reason"],
                             lot=row["lot"]),
                         level=2, human=human, flag=row.get("flag"),
                         unwakeable=unreachable,
                         **dependents_of(row["lot"]))
            else:
                add_wait("hold", row, row["since_ts"], row.get("by") or "?",
                         GESTURES["hold"].format(who=row.get("by") or "?"),
                         level=2, human=human, flag=row.get("flag"),
                         **dependents_of(row["lot"]))
    # #10167 : un hold par détenteur (#3219), mais une ligne par lot dans les
    # attentes : la ligne retenue est celle qui ne dépend pas d'un humain si
    # elle existe (elle seule fait sortir `--check` 2), sinon la plus ancienne ;
    # les autres détenteurs passent dans `other_holds`.
    hold_rows = waits[hold_waits_from:]
    del waits[hold_waits_from:]
    by_hold_lot: dict[int, list[dict]] = {}
    for row in hold_rows:
        by_hold_lot.setdefault(int(row["lot"]), []).append(row)
    for rows in by_hold_lot.values():
        rows.sort(key=lambda row: (bool(row["human"] or row.get("decided")), -float(row["age_s"]),
                                   str(row.get("who") or "")))
        # #10328 : un hold de pilote posé après le dernier self-hold de
        # l'assigné est la décision la plus récente sur le lot : c'est lui qui
        # classe, même humain (le pilote a repris l'attente à son compte).
        posed = hold_meta.get(int(rows[0]["lot"]), {})
        self_posed = [float(meta.get("posed_ts") or 0.0)
                      for meta in posed.values() if meta.get("self_hold")]
        pilots = [row for row in rows
                  if posed.get(str(row.get("who") or ""), {}).get("pilot")
                  and self_posed
                  and float(posed[str(row.get("who"))].get("posed_ts") or 0.0)
                  > max(self_posed)]
        if pilots:
            latest = max(pilots, key=lambda row: float(
                posed[str(row.get("who"))].get("posed_ts") or 0.0))
            rows.remove(latest)
            rows.insert(0, latest)
        kept = rows[0]
        if len(rows) > 1:
            kept["other_holds"] = [
                {"who": row.get("who"), "kind": row["kind"],
                 "component": row.get("component"),
                 "version": row.get("version"),
                 "since": row.get("since"), "age_s": row.get("age_s"),
                 "human": bool(row["human"])}
                for row in rows[1:]]
        waits.append(kept)
    # #10328 : un lot retenu dont le quorum attend une famille en pause n'a
    # aucun geste avant la reprise ; listé parmi les attentes datées, hors
    # `--check`, il redevient une attente ordinaire à l'échéance.
    qa_by_lot = {int(row["lot"]): row for row in qa}
    for lot, (pauses, due_ts) in sorted(family_paused_lots.items()):
        row = qa_by_lot[lot]
        families_here = ", ".join(pause["family"] for pause in pauses)
        window_waits.append({
            "lot": lot, "title": row.get("title") or "",
            "app": row.get("app") or None,
            "assignee": row.get("assignee"),
            "who": families_here, "kind": "review_family_paused",
            "state": state_by_lot.get(lot),
            "since_ts": row["frozen_ts"], "since": row.get("frozen"),
            "age_s": row.get("age_s"),
            "gesture": GESTURES["review_family_paused_resume"].format(
                families=families_here, due=_iso(due_ts)),
            "hold_by": ", ".join(sorted(hold_meta.get(lot, {}))) or None,
            "pauses": pauses,
            "due_ts": due_ts, "due": _iso(due_ts),
            "due_in_s": due_ts - now,
            **dependents_of(lot),
        })
    # #3498 : une attente externe déclarée par un hold ne relève pas de
    # `--check` ; elle porte sa relance (échéance déclarée, sinon le seuil du
    # débit), que le rapport répète à chaque passage.
    for lot, row in external_by_lot.items():
        declared = row["external"]
        since = row.get("since_ts")
        due_ts = (parse_wake_due("(due %s)" % declared["due"])
                  if declared.get("due") else None)
        if declared.get("due") and due_ts is None:
            unreadable.append("lot %d: external hold due date unreadable: %s"
                              % (lot, declared["due"]))
        reminder_ts = due_ts
        if reminder_ts is None and since is not None:
            reminder_ts = float(since) + max(float(wait_s), 60.0)
        external_waits.append({
            "lot": lot, "title": row["title"], "app": row["app"],
            "assignee": row.get("assignee"),
            "who": declared["executor"], "kind": "hold_external",
            "state": state_by_lot.get(lot),
            "since_ts": since, "since": row.get("since"),
            "age_s": row.get("age_s"),
            "gesture": _external_gesture(declared),
            "declared": declared["gesture"], "hold_by": row.get("by"),
            "cause": row.get("cause"),
            "due_ts": due_ts, "due": _iso(due_ts),
            "reminder_ts": reminder_ts, "reminder": _iso(reminder_ts),
            "reminder_due": bool(reminder_ts is not None and now >= reminder_ts),
            **dependents_of(lot),
        })
    # #4235 : une fenêtre d'observation est une attente voulue et datée ; elle
    # est listée à part **jusqu'à son échéance**, sans relance ni sortie 2 :
    # rien n'est actionnable avant. À l'échéance, le hold redevient une attente
    # ordinaire (et le réveil échu garde son geste). Une attente externe, plus
    # explicite, reste prioritaire.
    for lot, row in window_by_lot.items():
        declared = row["observation"]
        due_ts = float(declared["due_ts"])
        if lot in external_by_lot or now >= due_ts:
            continue
        window_waits.append({
            "lot": lot, "title": row["title"], "app": row["app"],
            "assignee": row.get("assignee"),
            "who": row.get("by"), "kind": "hold_window",
            "state": state_by_lot.get(lot),
            "since_ts": row.get("since_ts"), "since": row.get("since"),
            "age_s": row.get("age_s"),
            "gesture": _window_gesture(declared, _iso(due_ts)),
            "declared": declared["motif"], "hold_by": row.get("by"),
            "cause": row.get("cause"),
            "due_ts": due_ts, "due": _iso(due_ts),
            "due_in_s": due_ts - now,
            **dependents_of(lot),
        })
    #: un réveil sur une attente externe relance l'assigné qui doit porter le
    #: geste à l'avatar ; ce n'est pas une attente d'agent (#3498).
    external_lots = set(external_by_lot)
    orphan_wakes: list[dict] = []
    for row in wakes_out:
        ident = int(row["lot"])
        # #7241 : le gel répond à l'ancien réveil sans annuler sa livraison.
        # Un réveil réarmé après le gel reste actionnable.
        freeze = _latest_freeze(milestones_by_lot.get(ident, []))
        wake = wake_state(events_by_lot.get(ident, []))
        answered = bool(
            freeze and wake and freeze.get("at_ts") is not None
            and float(freeze["at_ts"]) >= float(row["due_ts"])
            and float(freeze["at_ts"]) >= float(wake.get("since") or 0.0))
        # #10760 : un hold vivant posé après l'échéance (et après l'armement)
        # répond au réveil : sa propre ligne porte l'attente.
        answered = answered or any(
            hold.get("posed_ts") is not None
            and float(hold["posed_ts"]) >= float(row["due_ts"])
            and float(hold["posed_ts"]) >= float(
                (wake or {}).get("since") or 0.0)
            for hold in holds_by_lot.get(ident, ()))
        reserved = bool(str(by_id[ident].get("external_executor") or "").strip())
        if row.get("overdue") and not row.get("assignee"):
            # #10760 : `due_wakes` filtre sur l'assigné, ce réveil ne part
            # jamais ; il est signalé à part, hors attentes et hors --check.
            row["orphan"] = True
            orphan_wakes.append(dict(row, gesture=GESTURES["wake_orphan"]
                                     .format(lot=ident)))
            continue
        if (row.get("overdue") and ident not in external_lots
                and not reserved and not answered):
            human = _human_wait(state_by_lot.get(int(row["lot"])),
                                row.get("why"))
            # #10760 : la porte humaine du runner (#8285, décision owner
            # ouverte du lot) reporte le réveil au plus
            # `FROZEN_WAKE_MAX_DEFER_S` ; le débit la lit de même. Les holds
            # `attente owner|avatar` sont déjà des attentes externes.
            gate = (planned_waits.human_gate(ident, {},
                                             open_decisions.get(ident, ()))
                    if now - float(row["due_ts"])
                    < planned_waits.FROZEN_WAKE_MAX_DEFER_S else None)
            if gate is not None:
                add_wait("wake_overdue", row, row["due_ts"],
                         gate["executor"],
                         GESTURES["wake_human_gate"].format(
                             executor=gate["executor"],
                             gesture=gate["gesture"]),
                         level=1, human=True, human_gate=gate)
                continue
            unreachable = unreachable_host(row.get("assignee"))
            if unreachable is not None:
                # #10392 : le réveil échu ne peut ouvrir aucun tour sur un
                # hôte aux claims fermés ; le pilote réaffecte le lot.
                add_wait("wake_overdue", row, row["due_ts"],
                         row.get("assignee") or "?",
                         GESTURES["wake_unreachable"].format(
                             host=unreachable["host"],
                             age=unreachable["age"],
                             reason=unreachable["reason"],
                             lot=row["lot"]),
                         level=2, human=human, unwakeable=unreachable)
            else:
                add_wait("wake_overdue", row, row["due_ts"],
                         row.get("assignee") or "?",
                         GESTURES["wake_overdue"], level=1, human=human)
    waits.sort(key=lambda row: (-float(row["age_s"]), str(row["kind"]),
                                int(row["lot"] or 0)))
    #: le canon ne vise que les attentes qui ne dépendent pas d'un humain :
    #: celles de l'owner sont listées à part et ne font pas sortir `--check` 2.
    #: #8264 : une attente couverte par une décision owner signée et non échue
    #: est listée à part, hors `slow_waits`, jusqu'à l'échéance de la décision.
    slow_waits = [row for row in waits if not row["human"] and not row.get("decided")]
    decision_waits = [row for row in waits
                      if row.get("decided") and not row["human"]]
    human_waits = [row for row in waits if row["human"]]

    # -- avis dus par relecteur ---------------------------------------------
    per_reviewer: dict[str, dict] = {}
    for review in reviews_due:
        name = review.get("reviewer")
        if not name:
            continue
        entry = per_reviewer.setdefault(name, {"reviewer": name, "count": 0,
                                               "oldest_age_s": 0.0, "lots": [],
                                               "paused": None})
        entry["count"] += 1
        entry["oldest_age_s"] = max(float(entry["oldest_age_s"]),
                                    float(review.get("age_s") or 0.0))
        entry["lots"].append(review["lot"])
        if review.get("paused") and not entry.get("paused"):
            entry["paused"] = review["paused"]
    reviews_by_reviewer = sorted(per_reviewer.values(),
                                 key=lambda r: (-float(r["oldest_age_s"]), r["reviewer"]))

    # -- agents au repos avec du travail dû ---------------------------------
    due_by_agent: dict[str, dict] = {}
    for review in reviews_due:
        name = review.get("reviewer")
        if not name:
            continue
        entry = due_by_agent.setdefault(name, {"reviews": [], "fixes": [],
                                               "oldest_age_s": 0.0})
        entry["reviews"].append(review["lot"])
        entry["oldest_age_s"] = max(float(entry["oldest_age_s"]),
                                    float(review.get("age_s") or 0.0))
    for row in blocked_reviews:
        name = row.get("assignee")
        if not name or row.get("window"):
            continue                    # #7090 : rien n'est dû avant l'échéance
        #: #9846 : un correctif qui attend un humain (décision owner ouverte,
        #: `waiting_human`, attente déclarée par son auteur) n'est pas du
        #: travail d'agent : l'auteur au repos n'est pas une capacité perdue.
        if row.get("human"):
            continue
        entry = due_by_agent.setdefault(name, {"reviews": [], "fixes": [],
                                               "oldest_age_s": 0.0})
        entry["fixes"].append(row["lot"])
        entry["oldest_age_s"] = max(float(entry["oldest_age_s"]),
                                    float(row.get("age_s") or 0.0))
    idle_with_work = []
    for agent in agents or ():
        agent = dict(agent)
        if str(agent.get("status") or "") != "idle":
            continue
        #: #7176 : une pause opérateur laisse le statut `idle` (le registre ne
        #: change que la colonne `operator_paused`). L'agent ne lira pas la
        #: relance : la ligne « avis dus » le nomme et marque la pause, il
        #: n'est pas une capacité au repos avec du travail.
        if agent.get("operator_paused"):
            continue
        due = due_by_agent.get(str(agent.get("name")))
        if not due:
            continue
        idle_with_work.append({
            "agent": agent.get("name"), "host": agent.get("host") or None,
            "harness": agent.get("harness") or None,
            "reviews": sorted(set(due["reviews"])),
            "fixes": sorted(set(due["fixes"])),
            "oldest_age_s": due["oldest_age_s"],
            "gesture": GESTURES["review"].format(who=agent.get("name"),
                                                 lot=(due["reviews"] or due["fixes"])[0]),
        })
    idle_with_work.sort(key=lambda row: (-float(row["oldest_age_s"]), row["agent"]))

    # -- tours et fusions par heure -----------------------------------------
    buckets = _hours(now, hours)
    turns_per_hour = {bucket: 0 for bucket in buckets}
    for row in turns or ():
        at = float(row.get("at_ts") or row.get("recorded_ts") or 0.0)
        bucket = int(at // 3600) * 3600
        if bucket in turns_per_hour:
            turns_per_hour[bucket] += 1
    merges_per_hour = {bucket: 0 for bucket in buckets}
    if merges is None:
        merges = [milestone for lot_milestones in milestones_by_lot.values()
                  for milestone in lot_milestones if milestone.get("kind") == "merged"]
    for milestone in merges or ():
        bucket = int(float(milestone.get("at_ts") or 0.0) // 3600) * 3600
        if bucket in merges_per_hour:
            merges_per_hour[bucket] += 1
    throughput_hours = [{"hour_ts": bucket, "hour": _iso(bucket),
                         "turns": turns_per_hour[bucket],
                         "merges": merges_per_hour[bucket]} for bucket in buckets]

    # -- CI ------------------------------------------------------------------
    cutoff = now - float(ci_hours) * 3600
    runs = []
    for row in ci_runs or ():
        row = dict(row)
        started = row.get("started_ts")
        concluded = row.get("concluded_ts")
        if started is None:
            continue
        started = float(started)
        concluded = float(concluded) if concluded is not None else None
        if (concluded if concluded is not None else now) < cutoff:
            continue
        duration = (concluded - started) if concluded is not None else (now - started)
        runs.append({"repo": row.get("repo"), "run_id": row.get("run_id"),
                     "workflow": row.get("workflow") or "",
                     "status": row.get("status") or "",
                     "branch": row.get("branch") or "",
                     "work_item_id": row.get("work_item_id"),
                     "url": row.get("url"),
                     "started_ts": started, "concluded_ts": concluded,
                     "duration_s": max(0.0, duration),
                     "running": concluded is None})
    by_workflow: dict[tuple, list[float]] = {}
    for run in runs:
        by_workflow.setdefault((run["repo"], run["workflow"]), []).append(
            float(run["duration_s"]))
    ci_groups = []
    for (repo, workflow), values in sorted(by_workflow.items()):
        group = {"repo": repo, "workflow": workflow,
                 "slow_count": sum(1 for value in values if value > ci_slow_s)}
        group.update(_quantiles(values))
        ci_groups.append(group)
    slow_runs = sorted((run for run in runs if run["duration_s"] > ci_slow_s),
                       key=lambda run: -float(run["duration_s"]))[:20]
    jobs_by_name: dict[tuple, list[float]] = {}
    slow_jobs = []
    for row in jobs or ():
        duration = float(row.get("duration_s") or 0.0)
        key = (row.get("repo"), row.get("job") or row.get("name") or "?")
        jobs_by_name.setdefault(key, []).append(duration)
        slow_jobs.append(dict(row, duration_s=duration))
    groups_jobs = []
    for (repo, name), values in sorted(jobs_by_name.items()):
        group = {"repo": repo, "job": name,
                 "slow_count": sum(1 for value in values if value > ci_slow_s)}
        group.update(_quantiles(values))
        groups_jobs.append(group)
    slow_jobs = sorted((row for row in slow_jobs
                        if float(row["duration_s"]) > ci_slow_s),
                       key=lambda row: -float(row["duration_s"]))[:20]

    # -- attente qa_merge par jour (#3256 C) --------------------------------
    from . import packet_parallel
    qa_merge = packet_parallel.daily_waits(
        packets, [mark for marks in milestones_by_lot.values() for mark in marks],
        zone=zone, now=now)

    # -- total et sortie -----------------------------------------------------
    freezes = {}
    for ident, lot_milestones in milestones_by_lot.items():
        freeze = _latest_freeze(lot_milestones)
        sha = str((freeze or {}).get("sha") or "").strip().lower()
        if sha:
            freezes[int(ident)] = sha
    reproduction_reminders = _reproduction_reminders(
        by_id.values(), plans, now, freezes=freezes, proofs=proofs)
    totals = {
        "lots": len(by_id),
        "qa": len(qa),
        #: #7435 : membres d'un porteur non terminé à leur tête gelée,
        #: classés niveau 0 (aucune attente, aucune sortie 2).
        "in_packet": len([row for row in qa if row.get("in_packet")]),
        "blocked_reviews": len(blocked_reviews),
        "reviews_due": len([r for r in reviews_due if r.get("reviewer")]),
        "missing_reviewer": len([row for row in qa if row.get("missing_reviewer")]),
        #: #7804 : désignations en attente (provenance, plancher, tête
        #: introuvable), à ne pas confondre avec un siège « aucun relecteur ».
        "designation_waits": len([row for row in qa
                                  if row.get("designation_wait")]),
        "holds": len(holds_out),
        #: #10410 : holds d'un lot livré, hors attente et hors --check.
        "residual_holds": len(residual_holds),
        #: #9888 : self-holds qui réclament une décision owner sans demande
        #: ouverte (AUDITEUR point 12.1).
        "flagged_holds": len([row for row in holds_out if row.get("flag")]),
        "wakes": len(wakes_out),
        #: #10760 : réveils échus sur un lot sans assigné, hors --check.
        "orphan_wakes": len(orphan_wakes),
        "device_holds": len(device_holds),
        "undeployed_holds": len(undeployed_holds),
        "idle_with_work": len(idle_with_work),
        "slow_waits": len(slow_waits),
        "decision_waits": len(decision_waits),
        "human_waits": len(human_waits),
        "external_waits": len(external_waits),
        "external_reminders": len([row for row in external_waits
                                   if row.get("reminder_due")]),
        "window_waits": len(window_waits),
        "roadmap_waits": len(roadmap_waits),
        "slow_ci_runs": len([run for run in runs
                             if float(run["duration_s"]) > ci_slow_s]),
        #: #10397 : rappel informatif, hors --check et hors attentes.
        "reproduction_reminders": (len(reproduction_reminders)
                                   if reproduction_reminders is not None else None),
    }
    return {
        "schema": SCHEMA,
        "at": now, "at_iso": _iso(now),
        "window_s": int(hours) * 3600, "hours": int(hours),
        "wait_s": float(wait_s),
        "installed": installed,
        "devices": {"names": list(devices.get("names") or ()),
                    "phrases": list(devices.get("phrases") or ()),
                    "sources": list(devices.get("sources") or ()),
                    "unreadable": list(devices.get("unreadable") or ())},
        "qa_merge": qa_merge,
        "totals": totals,
        #: #10397 (R3) : rappel non bloquant des plans de reproduction.
        "reproduction_reminders": reproduction_reminders,
        "slow_waits": slow_waits,
        "decision_waits": decision_waits,
        "human_waits": human_waits,
        "external_waits": sorted(
            external_waits,
            key=lambda row: (-float(row.get("age_s") or 0.0), row["lot"])),
        "window_waits": sorted(
            # #11699 : une attente de retour d'hôte sans réveil armé n'a pas
            # de date ; elle se range après les échéances datées.
            window_waits, key=lambda row: (row.get("due_ts") is None,
                                           float(row.get("due_ts") or 0.0),
                                           row["lot"])),
        #: #6215 : holds couverts par une note d'épuisement, hors --check
        "roadmap_waits": sorted(
            roadmap_waits,
            key=lambda row: (-float(row.get("age_s") or 0.0), row["lot"])),
        #: #10410 : holds résiduels d'un lot livré, hors attente et hors --check
        "residual_holds": sorted(
            residual_holds,
            key=lambda row: (-float(row.get("age_s") or 0.0), row["lot"])),
        "qa": sorted(qa, key=lambda row: (-float(row["age_s"] or 0.0), row["lot"])),
        "blocked_reviews": sorted(blocked_reviews,
                                  key=lambda row: (-float(row["age_s"] or 0.0),
                                                   row["lot"])),
        "reviews_due": sorted(reviews_due,
                              key=lambda row: (-float(row["age_s"] or 0.0),
                                               row["lot"],
                                               str(row.get("reviewer") or ""))),
        "reviews_by_reviewer": reviews_by_reviewer,
        "holds": sorted(holds_out,
                        key=lambda row: (-float(row["age_s"] or 0.0), row["lot"])),
        #: #9888 : signalés à part pour le point 12.1 de l'auditeur, même
        #: quand ils n'ont pas encore atteint le seuil du débit.
        "flagged_holds": sorted(
            [row for row in holds_out if row.get("flag")],
            key=lambda row: (-float(row["age_s"] or 0.0), row["lot"])),
        "wakes": sorted(wakes_out, key=lambda row: (row["due_ts"], row["lot"])),
        "orphan_wakes": sorted(orphan_wakes,
                               key=lambda row: (row["due_ts"], row["lot"])),
        "device_holds": device_holds,
        "undeployed_holds": sorted(undeployed_holds,
                                   key=lambda row: (-float(row["age_s"] or 0.0),
                                                    row["lot"])),
        "idle_agents_with_work": idle_with_work,
        "throughput": {
            "hours": throughput_hours,
            "turns_total": sum(turns_per_hour.values()),
            "merges_total": sum(merges_per_hour.values()),
        },
        "ci": {
            "window_hours": int(ci_hours),
            "slow_s": float(ci_slow_s),
            "runs": len(runs),
            "by_workflow": ci_groups,
            "slow_runs": slow_runs,
            "by_job": groups_jobs,
            "slow_jobs": slow_jobs,
            "unreadable": list(ci_unreadable),
        },
        "unreadable": list(dict.fromkeys(unreadable)),
    }


# -- capacité (#3256 B) ------------------------------------------------------

def _split_hold_window(hold: Mapping[str, Any],
                       events: Iterable[Mapping[str, Any]]
                       ) -> tuple[dict | None, float | None]:
    """#11640 : `(fenêtre, échéance)` posée d'office sur ce hold de découpage
    par `file_decoupage.date_hold` (dernière marque `split hold window:` de
    la clé du hold, échéance de son réveil), sinon `(None, None)`. Un réveil
    livré ou annulé depuis ne retire pas la marque : l'échéance passée rend le
    hold à l'attente ordinaire, comme une fenêtre du pilote."""
    from .file_decoupage import HOLD_WINDOW_NOTE_PREFIX, hold_key
    wanted = "%s %s " % (HOLD_WINDOW_NOTE_PREFIX, hold_key(dict(hold)))
    found = None
    for event in events or ():
        text = str(event.get("note") or "").strip()
        if text.startswith(wanted):
            found = text
    if found is None:
        return None, None
    due_ts = parse_wake_due(found)
    if due_ts is None:
        return None, None
    motif = _PROGRAMMED.sub("", found[len(HOLD_WINDOW_NOTE_PREFIX):]).strip()
    motif = motif.split(" ", 1)[1] if " " in motif else motif
    return {"motif": motif, "due": _iso(due_ts), "automatic": True}, due_ts


def _decoupage_project(lot: Mapping[str, Any]) -> str | None:
    """#3256 : le projet d'un lot de découpage, lu à sa `source`
    (`file-decoupage:<projet>`, #4273), sinon None. #10708 : seule la
    sentinelle exacte, jamais un enfant `… #<parent>`."""
    from .file_decoupage import sentinel_project
    return sentinel_project(lot.get("source"))


def _roadmap_verdicts(notes: Iterable[Mapping[str, Any]],
                      open_lots: Iterable[Mapping[str, Any]] = ()) -> dict[str, dict]:
    """#5149, #6215 : `{projet: {"lot", "at_ts"}}` des feuilles de route
    épuisées, lues par la règle de `file_decoupage` — celle du sommeil et de
    `ameesh alerts` (#4623) : **la dernière note du lot de découpage ouvert du
    projet fait foi**, une note `roadmap: rouverte <projet>` postérieure
    l'annule.

    #6215 : aucun filtre de note n'est refait ici. `file_decoupage.roadmap_state`
    lit le texte (formes réelles comprises) et `exhausted_since` le date ; les
    deux lecteurs partagent donc la même fonction. Une note posée sur un autre
    lot — fermé, d'un autre projet, ou ordinaire — est ignorée, comme pour le
    sommeil, qui ne lit que `_open_split(projet)`.

    `open_lots` : les lots ouverts, où le lot de découpage se lit à sa `source`
    (`file-decoupage:<projet>`, #4273). Le plus ancien lot ouvert de la source
    fait foi, comme `work.open_with_source` ; sans lot de découpage ouvert,
    aucune note ne vaut.
    """
    from . import file_decoupage
    out: dict[str, dict] = {}
    for project, (ident, lot_notes) in _split_notes(notes, open_lots).items():
        if file_decoupage.exhausted(lot_notes, project):
            out[project] = {"lot": ident,
                            "at_ts": file_decoupage.exhausted_since(lot_notes, project)}
    return out


def _split_notes(notes: Iterable[Mapping[str, Any]],
                 open_lots: Iterable[Mapping[str, Any]] = ()
                 ) -> dict[str, tuple[int, list[dict]]]:
    """`{projet: (lot de découpage ouvert, ses notes)}`, la sélection commune
    au verdict (`_roadmap_verdicts`) et aux intervalles (#8283)."""
    from .work import OPEN_STATES
    splits: dict[str, int] = {}
    for lot in open_lots or ():
        state = str(lot.get("state") or "")
        if state and state not in OPEN_STATES:
            # `work.open_with_source` ne lit que les états ouverts : le lot de
            # découpage fermé #4952 ne doit pas primer sur le lot ouvert.
            continue
        project = _decoupage_project(lot)
        if not project:
            continue
        ident = int(lot["id"])
        if project not in splits or ident < splits[project]:
            splits[project] = ident
    by_lot: dict[int, list[dict]] = {}
    for note in notes or ():
        try:
            ident = int(note.get("work_item_id"))
        except (TypeError, ValueError):
            continue
        by_lot.setdefault(ident, []).append(dict(note))
    return {project: (ident, by_lot.get(ident, []))
            for project, ident in splits.items()}


def _exhausted_periods(notes: Iterable[Mapping[str, Any]],
                       open_lots: Iterable[Mapping[str, Any]],
                       start: float, end: float) -> dict[str, list[list[float]]]:
    """#8283 : `{projet: [[t1, t2], …]}`, les plages de `[start, end]` où la
    route du projet était notée épuisée, lues par
    `file_decoupage.roadmap_transitions` sur les notes de son lot de découpage
    ouvert. Une réouverture ponctuelle ne coupe que sa plage : avant #8283, le
    seul verdict de l'instant valait pour toute la fenêtre. Une plage encore
    ouverte court jusqu'à `end`.

    Avant la première transition lue, la route est réputée épuisée : c'est la
    projection de #7249/#7849 pour une note d'épuisement seule (toute la
    fenêtre exclue, la note pouvant redire un épuisement plus ancien), et une
    première réouverture dit d'elle-même que la route était épuisée."""
    from . import file_decoupage
    out: dict[str, list[list[float]]] = {}
    for project, (_ident, lot_notes) in _split_notes(notes, open_lots).items():
        periods: list[list[float]] = []
        for state, at in file_decoupage.roadmap_transitions(lot_notes, project):
            at = min(max(float(at), start), end)
            if state == file_decoupage.EXHAUSTED_STATE:
                periods.append([at if periods else start, end])
            else:
                if not periods:
                    periods.append([start, end])
                periods[-1][1] = at
        periods = [period for period in periods if period[1] > period[0]]
        if periods:
            out[project] = periods
    return out


def _outside(start: float, end: float,
             periods: Iterable[Iterable[float]]) -> list[tuple[float, float]]:
    """#8283 : `[start, end]` privé des `periods` (triées, disjointes)."""
    out, cursor = [], start
    for begin, finish in sorted(tuple(period) for period in periods):
        if begin > cursor:
            out.append((cursor, min(begin, end)))
        cursor = max(cursor, finish)
    if cursor < end:
        out.append((cursor, end))
    return [(a, b) for a, b in out if b > a]


#: #5149, #6010 : un motif d'exemption du sommeil qui tient un siège de
#: relecture (`file_decoupage.REVIEW_SEAT_WHY`) cite son lot (`… on #N`,
#: `… pending freeze #N`) ; les autres (lot actionnable, courrier) se lisent
#: déjà à l'agent.
_SEAT_LOT_RE = re.compile(r"#(\d+)\s*$")
#: #6010 : un lot validé, fusionné, livré ou classé n'attend plus d'avis
#: (#6024 : `validated`).
_SEAT_CLOSED_STATES = frozenset({"validated", "merged", "promoted", "delivered",
                                 "closed"})
#: #6024 : le représentant de famille n'est gardé que pour un gel en `qa`,
#: comme `file_decoupage._reviewer_spares`.
_SPARE_WHY = "only eligible reviewer"


def _review_seats(notes: Iterable[Mapping[str, Any]],
                  exhausted: Mapping[str, Mapping[str, Any]],
                  open_lots: Iterable[Mapping[str, Any]] = ()) -> dict[str, str]:
    """#5149 : `{agent: raison}` des agents épargnés du sommeil pour un siège
    de relecture, lus aux notes `sleep exempted: <agent>: <motif>` du lot de
    découpage d'un projet épuisé, postérieures à sa note d'épuisement. Un
    siège tenu pour un avis n'est pas de la capacité au repos.

    #6010 : la note est une trace, pas l'état : seule la dernière note de
    l'agent vaut, et le siège tombe dès que le lot qu'elle cite (`#N`) n'est
    plus ouvert ou a passé sa fusion — le gel n'attend plus d'avis.

    #6024 : le siège « only eligible reviewer » exige en plus un lot en `qa`."""
    from .file_decoupage import REVIEW_SEAT_WHY, SLEEP_EXEMPT_PREFIX
    states = {int(lot["id"]): str(lot.get("state") or "")
              for lot in open_lots or () if lot.get("id") is not None}
    latest: dict[str, str] = {}
    for note in sorted(notes or (), key=lambda r: float(r.get("at_ts") or 0.0)):
        text = str(note.get("note") or "").strip()
        if not text.startswith(SLEEP_EXEMPT_PREFIX):
            continue
        entry = exhausted.get(_decoupage_project(note) or "")
        if (entry is None or note.get("work_item_id") != entry["lot"]
                or float(note.get("at_ts") or 0.0) < entry["at_ts"]):
            continue
        name, _, why = text[len(SLEEP_EXEMPT_PREFIX):].partition(":")
        name, why = name.strip(), why.strip()
        if name and name != "*":
            latest[name] = why
    out: dict[str, str] = {}
    for name, why in latest.items():
        if not why.startswith(REVIEW_SEAT_WHY):
            continue
        cited = _SEAT_LOT_RE.search(why)
        state = states.get(int(cited.group(1))) if cited else None
        if state is None or state in _SEAT_CLOSED_STATES:
            continue
        if why.startswith(_SPARE_WHY) and state != "qa":
            continue
        out[name] = "review seat: %s" % why
    return out


def _busy_spans(turns: Iterable[Mapping[str, Any]], start: float,
                end: float) -> dict[str, list[tuple[float, float]]]:
    """{agent: [(début, fin)]} des tours **sur un lot**, bornés à la fenêtre,
    fusionnés. Un tour de courrier sans lot ne fait pas sortir du repos : un
    agent sans lot en prend toutes les quelques minutes (N9 de #1677)."""
    spans: dict[str, list[tuple[float, float]]] = {}
    for row in turns or ():
        if row.get("work_item_id") is None or not row.get("agent"):
            continue
        begin = float(row.get("at_ts") or 0.0)
        finish = max(float(row.get("end_ts") or begin), begin)
        if finish < start or begin > end:
            continue
        spans.setdefault(str(row["agent"]), []).append((max(begin, start),
                                                        min(finish, end)))
    for name, values in spans.items():
        values.sort()
        merged = [values[0]]
        for begin, finish in values[1:]:
            if begin <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
            else:
                merged.append((begin, finish))
        spans[name] = merged
    return spans


def _idle_gaps(spans: list[tuple[float, float]], start: float, end: float,
               min_gap_s: float) -> float:
    """Les secondes de la fenêtre hors tour sur un lot, en ne comptant que les
    intervalles d'au moins `min_gap_s` (un agent entre deux tours d'un même
    lot, CI en cours, n'est pas « au repos depuis 30 min »)."""
    total, cursor = 0.0, start
    for begin, finish in list(spans) + [(end, end)]:
        gap = begin - cursor
        if gap > 0 and gap >= min_gap_s:
            total += gap
        cursor = max(cursor, finish)
    return total


def _capacity_agents(agents) -> list[dict]:
    """#7249: project roadmap sleep without mutating the registry rows."""
    from . import file_decoupage
    rows = [dict(row) for row in agents or ()]
    # #7249 : le sommeil de découpage est une capacité mobilisable, pas
    # une pause humaine/budget. Neutraliser seulement ce drapeau dans cette
    # projection : les transitions sleep/wake ne changent pas le dénominateur.
    for row in rows:
        if (row.get("operator_paused")
                and file_decoupage.is_sleep_reason(row.get("operator_pause_reason"))):
            row["operator_paused"] = False
    return rows


def capacity(*, agents: Iterable[Mapping[str, Any]],
             turns: Iterable[Mapping[str, Any]] = (),
             startable: Iterable[Mapping[str, Any]] = (),
             footprint: Mapping[int, Iterable[Mapping[str, Any]]] | None = None,
             prerequisites: Mapping[int, Iterable[int]] | None = None,
             open_lots: Iterable[Mapping[str, Any]] = (),
             packet_waits: Iterable[Mapping[str, Any]] = (),
             lot_waits: Iterable[Mapping[str, Any]] = (),
             roadmap_notes: Iterable[Mapping[str, Any]] = (),
             roadmap_exhausted: Mapping[str, Mapping[str, Any]] | None = None,
             window_waits: Iterable[Mapping[str, Any]] = (),
             project_holds: Mapping[str, Mapping[str, Any]] | None = None,
             losses: Iterable[Mapping[str, Any]] = (),
             now: float, window_s: float,
             repos_part: float | None, repos_s: float | None,
             canons=(), configured: bool = False,
             held: Mapping[str, str] | None = None,
             families: Iterable[str] = (),
             excluded_families: Iterable[str] = (),
             gating_ok: bool = True,
             rule_source: str = "") -> dict:
    """La section `capacity` du débit (spec #3256 §3.1), sans I/O.

    * `agents` : le relevé des agents (`operations.listing`) ; un agent
      **réveillable** l'est au sens de #4273 (`file_decoupage.wakeable` :
      exécution, ni éphémère, ni chat, ni arrêté, ni en pause, ni critique
      (`critical_verdict` sur `canons`, `configured`), ni relecteur de rôle
      (`review_designation.reviewer_role`, #7174)), et en
      plus ni retiré (`retired_ts`), ni sans exécuteur vivant
      (`_awake_runner`), ni tenu par son budget (`held`), ni d'une famille
      exclue des prises (`excluded_families`, #5005 : cette capacité-là est
      volontairement écartée, elle n'est pas une perte). `families` est la
      liste du canon qui lit la famille d'un harnais. Il compte dans le
      projet primaire de sa fiche, et une fois au mesh.
    * **au repos depuis `repos_s`** : sans lot actionnable (`idle_agents`)
      et sans tour sur un lot depuis `repos_s` ; `idle_share` = au repos /
      réveillables.
    * `idle_agent_hours` : sur la fenêtre, le temps hors tour sur un lot des
      agents **au repos** (les seuls comptés dans `idle`), par intervalles
      d'au moins `repos_s`. Un agent qui garde un lot actionnable, dont le
      budget tient le tour, ou qu'une famille exclut n'est pas une capacité
      disponible : ses trous ne comptent pas, pour que la perte affichée soit
      celle des agents qu'on peut réellement réveiller.
      L'état réveillable est celui de l'instant ; l'exclusion d'une feuille
      de route épuisée (#7249) se mesure par plages (#8283) : un agent ne
      compte d'heures, ni dans son projet ni au mesh, que hors des plages où
      la route de son projet était notée épuisée (transitions lues sur le lot
      de découpage, `_exhausted_periods`) ; la dernière plage suit le verdict
      de l'instant et s'arrête au plus ancien lot démarrable daté. Une route
      épuisée sans transition lisible l'est sur toute la fenêtre. La ligne du
      projet porte la durée exclue (`roadmap_exhausted_s`) ; si toute la
      fenêtre l'est, elle porte `idle_agent_hours_excluded` avec la raison, et
      le mesh `idle_agents_excluded` : une mesure absente n'est jamais rendue
      comme un 0,0 mesuré (le texte affiche « exclu »), et une réouverture
      ponctuelle n'annule pas toute la fenêtre. Sur une telle route,
      des lots retenus par la garde d'empreinte sont du travail qui attend :
      les heures de repos depuis la création du plus ancien (dans la
      fenêtre) se lisent à part, `idle_agent_hours_footprint`, par projet et
      au mesh (#7890).
    * `startable` : les lots démarrables (`split_startable`) ; `footprint` :
      `{lot: [bloqueurs]}` des lots d'intake retenus par la garde d'empreinte
      (#3185, #4561) — ils ne sont jamais démarrables, ils attendent la fusion
      de leur bloqueur et se lisent à part (`footprint_lots`). #10379 : un
      panier (`improvement`) démarrable compte parmi les démarrables et se
      nomme aussi dans `basket_lots` (le pilote l'assigne, la prise spontanée
      ne le prend pas) ; il tait le repli du découpage ; `open_lots` :
      les lots ouverts, où le lot de découpage se lit à sa `source`.
    * `roadmap_notes` : `{note, at_ts, work_item_id, source}` ; seule une
      note posée **sur le lot de découpage ouvert du même projet** vaut (§1),
      et la dernière fait foi comme pour le sommeil et `ameesh alerts`
      (#5149, #6215) : une note `roadmap: rouverte` l'annule ; un lot
      démarrable de l'instant rouvre la route, un lot retenu par la garde
      d'empreinte ne la rouvre pas (il n'est pas démarrable, #4717). Les notes
      `sleep exempted:` d'un siège de relecture tiennent l'agent hors de la
      capacité tant que le lot qu'elles citent est ouvert et non fusionné
      (#6010). `roadmap_exhausted` : les verdicts déjà calculés par
      `_roadmap_verdicts` (une seule lecture pour `build` et la capacité) ;
      absent, ils sont recalculés depuis `roadmap_notes` et `open_lots`.
    * `window_waits` : les fenêtres d'observation déjà lues par `build`
      (`{lot, due_ts, …}`) ; #8199 : une fenêtre **non échue** sur le lot de
      découpage tient le repli jusqu'à son échéance, comme une note de
      mouvement fraîche — sauf si un lot démarrable ou retenu par l'empreinte
      attend, dont la prise reste un geste dû.
    * `losses` : la perte au reset par compte, comme `ameesh accounts`.
    * `gating_ok` : faux quand une lecture dont dépend l'alerte a échoué
      (lots ouverts, notes, tenues de budget, historique) ; la mesure reste
      rendue, mais aucune alerte n'est levée sur une lecture incomplète.

    Une alerte par projet quand `idle_share ≥ repos_part`, qu'aucun lot de
    découpage n'a moins de `file_decoupage.FALLBACK_S` (ni de fenêtre
    d'observation non échue, #8199) et que le projet n'est pas silencieux :
    une route épuisée n'est pas une alerte, sauf si un lot démarrable ou
    retenu par la garde d'empreinte y attend encore (#6215, #4561). C'est
    cette alerte qui fait sortir `--check` 2."""
    from . import file_decoupage
    from . import projects as projects_mod
    from . import sous_utilisation
    now = float(now)
    start = now - float(window_s)
    held = dict(held or {})
    roadmap_notes = list(roadmap_notes or ())
    open_lots = list(open_lots or ())
    if roadmap_exhausted is None:
        exhausted = _roadmap_verdicts(roadmap_notes, open_lots)
    else:
        exhausted = {str(project): dict(entry)
                     for project, entry in roadmap_exhausted.items()}
    # #8199 : une fenêtre d'observation non échue sur le lot de découpage tient
    # le repli jusqu'à son échéance (le pilote a daté l'attente). La lecture
    # vient de `build` (`window_waits`) ; une échéance passée ne tient rien.
    windows = {int(row["lot"]): dict(row) for row in window_waits or ()
               if row.get("lot") is not None
               and float(row.get("due_ts") or 0.0) > now}
    for name, why in _review_seats(roadmap_notes, exhausted,
                                     open_lots).items():
        held.setdefault(name, why)
    min_gap = float(repos_s) if repos_s is not None else 0.0
    rows = _capacity_agents(agents)
    spans = _busy_spans(turns, start, now)
    last_lot_turn = {name: values[-1][1] for name, values in spans.items()}

    excluded = {str(name).strip().lower() for name in excluded_families or () if name}
    known_families = tuple(families or ())
    family_of = None
    if excluded:
        from .review_lot import family_of
    awake = [row for row in file_decoupage.wakeable(rows, list(canons or ()),
                                                    configured=configured)
             if not row.get("retired_ts") and sous_utilisation._awake_runner(row)
             and row["name"] not in held
             and not (family_of is not None
                      and family_of(row.get("harness"), known_families) in excluded)]
    # #10507 : un exécuteur vivant écarté (rôle critique, siège de relecture,
    # tenue…) est nommé avec sa raison, pour qu'un 0/0 ne se lise pas comme
    # un projet sans exécutant.
    awake_names = {row["name"] for row in awake}
    live_excluded: dict[str, dict[str, int]] = {}
    for row in rows:
        if (row["name"] in awake_names or row.get("retired_ts")
                or not sous_utilisation._awake_runner(row)):
            continue
        why = file_decoupage.exclusion(row, list(canons or ()),
                                       configured=configured)
        if why is None:
            why = "tenu" if row["name"] in held else "famille exclue"
        names = projects_mod.agent_projects(row)
        reasons = live_excluded.setdefault(names[0] if names else "", {})
        reasons[why] = reasons.get(why, 0) + 1
    idle_now = {row["name"] for row in sous_utilisation.idle_agents(
        awake, now, min_gap, waiting_free=True, actionable_idle=True)}
    rested = {name for name in idle_now
              if now - last_lot_turn.get(name, start) >= min_gap}

    # #4561 : les lots retenus par la garde d'empreinte ne sont pas
    # démarrables — `work assign` les refuse — et se lisent à part, avec le
    # lot qui les retient et son état.
    lots_by_id = {int(lot["id"]): dict(lot) for lot in open_lots or ()}
    footprint = {int(ident): [dict(blocker) for blocker in blockers]
                 for ident, blockers in (footprint or {}).items() if blockers}
    short_packet_waits = {int(row["lot"]) for row in packet_waits
                          if row.get("packet_wait_since_ts") is not None
                          and 0 <= now - float(row["packet_wait_since_ts"]) < 7200}
    # #10982 : l'attente d'un bloqueur se lit sur les attentes de `build`
    # (`footprint_waits`), qui tranchent déjà `hold_undeployed`, self-hold
    # sans décision ouverte et hold de pilote sur lot validé (gestes d'agent)
    # comme les holds `attente owner|externe`, fenêtres datées et décisions
    # signées (hors `--check`). Une attente d'agent l'emporte ; sans ligne,
    # l'état `waiting_human`.
    human_by_lot: dict[int, bool] = {}
    for row in lot_waits or ():
        if row.get("lot") is None:
            continue
        ident = int(row["lot"])
        human_by_lot[ident] = (human_by_lot.get(ident, True)
                               and bool(row.get("human")))
    footprint_by: dict[str, list[dict]] = {}
    for ident, blockers in sorted(footprint.items()):
        lot = lots_by_id.get(ident) or {}
        project = projects_mod.lot_project(lot) or ""
        delayed = []
        for blocker in blockers:
            other = lots_by_id.get(int(blocker["id"])) or blocker
            last = (other.get("last_activity_ts") or other.get("updated_ts")
                    or other.get("created_ts"))
            delayed.append({
                "id": int(blocker["id"]),
                "state": other.get("state") or blocker.get("state") or "?",
                "assignee": other.get("assignee") or blocker.get("assignee") or None,
                "stalled_s": (int(max(0.0, now - float(last)))
                              if last is not None else None)})
        # #4818 : la raison de l'attente — chevauchement, ou plafond de lots
        # en vol du dépôt (tous ses occupants le retiennent alors)
        reason = ("cap" if blockers and all(b.get("reason") == "cap" for b in blockers)
                  else "overlap")
        short_packet_wait = all(int(b["id"]) in short_packet_waits
                                for b in blockers)
        # #10982 : un lot que seuls retiennent des lots `waiting_human` (ou,
        # pour les autres, un paquet attendu depuis moins de 2 h) attend un
        # humain, pas un geste d'agent.
        human = [human_by_lot.get(int(b["id"]),
                                  _human_wait(b["state"])) for b in delayed]
        human_wait = (not short_packet_wait and any(human)
                      and all(waits or int(b["id"]) in short_packet_waits
                              for b, waits in zip(delayed, human)))
        footprint_by.setdefault(project, []).append({
            "lot": ident, "state": lot.get("state") or "",
            "reason": reason, "blockers": delayed,
            "short_packet_wait": short_packet_wait,
            "human_wait": human_wait})
    startable = [dict(lot) for lot in startable or ()
                 if int(lot["id"]) not in footprint]
    startable_by: dict[str, list[int]] = {}
    #: #10379 : les paniers parmi les démarrables, que le pilote assigne
    basket_by: dict[str, list[int]] = {}
    for lot in startable:
        startable_by.setdefault(projects_mod.lot_project(lot) or "",
                                []).append(int(lot["id"]))
        if lot.get("type") == "improvement":
            basket_by.setdefault(projects_mod.lot_project(lot) or "",
                                 []).append(int(lot["id"]))
    # #10413 : un lot qu'un prérequis déclaré encore ouvert retient (attente
    # `dependency` de `planned_waits`) n'est ni démarrable ni sous empreinte ;
    # il attend son prérequis, pas un découpage.
    prerequisite_by: dict[str, list[dict]] = {}
    for ident, blockers in sorted((prerequisites or {}).items()):
        ident = int(ident)
        if ident in footprint or not blockers:
            continue
        lot = lots_by_id.get(ident) or {}
        prerequisite_by.setdefault(projects_mod.lot_project(lot) or "", []).append({
            "lot": ident, "state": lot.get("state") or "",
            "blockers": [{"id": int(b), "state": (lots_by_id.get(int(b)) or {})
                          .get("state") or "?"} for b in sorted(blockers)]})
    decoupage: dict[str, dict] = {}
    for lot in lots_by_id.values():
        project = _decoupage_project(lot)
        if not project:
            continue
        created = _epoch(lot.get("created_ts"))
        # #7848 : le délai de repli court depuis le dernier mouvement utile
        # (note du pilote, lot créé qui cite le découpage), jamais avant la
        # création du lot ; sans mouvement lu, c'est l'âge.
        moved = _epoch(lot.get("moved_ts"))
        if created is not None and (moved is None or moved < created):
            moved = created
        entry = {"lot": int(lot["id"]), "state": lot.get("state"),
                 "assignee": lot.get("assignee") or None,
                 "created_ts": created, "age_s": _age(now, created),
                 "moved_ts": moved, "quiet_s": _age(now, moved)}
        current = decoupage.get(project)
        if current is None or (created or 0.0) > (current.get("created_ts") or 0.0):
            decoupage[project] = entry
    # La note reste l'autorité de l'épuisement. Un lot ponctuel donne du
    # travail sans réécrire cette note, ni facturer les heures de sommeil
    # précédant sa création. Sans date connue, aucune heure n'est inventée.
    available_since: dict[str, float] = {}
    undated_startable: set[str] = set()
    for lot in startable:
        project = projects_mod.lot_project(lot) or ""
        if project not in exhausted:
            continue
        at = _epoch(lot.get("created_ts"))
        if at is None:
            undated_startable.add(project)
            continue
        since = max(start, float(at))
        available_since[project] = min(available_since.get(project, now), since)

    # #7890 : une route épuisée sans lot démarrable rend ses heures exclues,
    # mais un lot retenu par la garde d'empreinte est du travail réel qui
    # attend : les heures de repos depuis sa création (dans la fenêtre) se
    # lisent sur un champ à part, `idle_agent_hours_footprint`, sans rouvrir
    # `idle_agent_hours`. Sans date connue, aucune heure n'est inventée.
    footprint_since: dict[str, float] = {}
    footprint_count: dict[str, int] = {}
    for project, held_lots in footprint_by.items():
        if project not in exhausted or project in available_since:
            continue
        for held_lot in held_lots:
            at = _epoch((lots_by_id.get(held_lot["lot"]) or {}).get("created_ts"))
            if at is None:
                continue
            since = max(start, float(at))
            footprint_since[project] = min(footprint_since.get(project, now), since)
            footprint_count[project] = footprint_count.get(project, 0) + 1

    # #8283 : l'exclusion se calcule par plage. Les plages d'épuisement viennent
    # des transitions notées sur le lot de découpage ; le verdict de l'instant
    # reste l'autorité de la dernière plage, qu'un lot démarrable daté borne
    # (`available_since`). Une route épuisée sans plage lisible (verdict passé
    # sans notes, note non datée) l'est sur toute la fenêtre, comme avant.
    periods = _exhausted_periods(roadmap_notes, open_lots, start, now)
    for project in set(periods) - set(exhausted):
        if periods[project][-1][1] >= now:
            periods[project].pop()
    for project in exhausted:
        spans_of = periods.setdefault(project, [])
        if not spans_of or spans_of[-1][1] < now:
            spans_of.append([spans_of[-1][1] if spans_of else start, now])
        if project in available_since:
            spans_of[-1][1] = max(spans_of[-1][0], available_since[project])
    allowed = {project: _outside(start, now, values)
               for project, values in periods.items()}

    def project_idle(name: str) -> float:
        """Les secondes au repos imputables de l'agent : hors des plages où la
        route de son projet était épuisée (#8283), chaque plage permise lue
        comme sa propre fenêtre — un tour à cheval sur la borne y est coupé."""
        windows = allowed.get(primary.get(name) or "", [(start, now)])
        return sum(_idle_gaps(
            [(a, min(b, high)) for a, b in spans.get(name, []) if a < high],
            low, high, min_gap) for low, high in windows)

    def hours_exclusion(project: str | None) -> str | None:
        """Pourquoi les heures de ce projet ne sont pas imputées (#7849).

        L'épuisement de la feuille de route est voulu (#7249) : les heures de
        sommeil ne sont pas une perte. On le dit au lieu de rendre un 0,0 qui
        se lirait comme une mesure ; un lot ponctuel daté borne la reprise et
        lève l'exclusion à partir de sa date.
        """
        if not project or project not in exhausted:
            return None
        if project in available_since or allowed.get(project):
            # #8283 : une partie de la fenêtre est mesurée ; la part exclue se
            # lit sur `roadmap_exhausted_s`.
            return None
        if project in undated_startable:
            return "date de création du lot démarrable inconnue"
        return "feuille de route épuisée"

    by_project: dict[str, list[dict]] = {}
    primary: dict[str, str] = {}
    for row in awake:
        names = projects_mod.agent_projects(row)
        primary[row["name"]] = names[0] if names else ""
        by_project.setdefault(primary[row["name"]], []).append(row)

    def summary(members: list[dict], project: str | None) -> dict:
        names = sorted(row["name"] for row in members)
        idle = sorted(name for name in names if name in rested)
        # un agent ne compte d'heures au repos, ni dans son projet ni au
        # mesh, que hors des plages d'épuisement de sa route (#8283) ; seuls les
        # agents au repos en comptent (ni lot actionnable, ni pause budget,
        # ni famille exclue) : les trous d'un agent occupé ne sont pas de la
        # capacité disponible (#5043)
        seconds = sum(project_idle(name) for name in idle)
        # #8320 : un lot retenu n'occupe qu'un agent ; par projet, seuls les
        # min(lots retenus, agents au repos) plus longs repos comptent, sinon
        # un seul lot se facturait N fois (38,7 h-agent pour #8312).
        held_gaps: dict[str, list[float]] = {}
        for name in idle:
            project_name = primary.get(name)
            if project_name in footprint_since:
                held_gaps.setdefault(project_name, []).append(_idle_gaps(
                    spans.get(name, []), footprint_since[project_name], now,
                    min_gap))
        held_seconds = sum(
            sum(sorted(gaps, reverse=True)[:footprint_count[project_name]])
            for project_name, gaps in held_gaps.items())
        share = (len(idle) / len(names)) if names else 0.0
        row = {"wakeable": len(names), "idle": len(idle), "idle_agents": idle,
               "idle_share": round(share, 4),
               "idle_agent_hours": round(seconds / 3600.0, 2),
               "idle_agent_hours_footprint": round(held_seconds / 3600.0, 2),
               "roadmap_exhausted": exhausted.get(project) if project else None}
        if project and project in periods:
            row["roadmap_exhausted_s"] = round(sum(
                b - a for a, b in periods[project]), 1)
        excluded = hours_exclusion(project)
        if excluded:
            # #7849 : le 0,0 n'est pas une mesure, c'est une exclusion voulue ;
            # la ligne porte la raison et le texte affiche « exclu ».
            row["idle_agent_hours_excluded"] = excluded
        return row

    projects_out = []
    alerts = []
    for project in sorted(set(by_project) | {p for p in startable_by if p}
                          | {p for p in footprint_by if p}
                          | {p for p in prerequisite_by if p}):
        if not project:
            continue
        entry = summary(by_project.get(project, []), project)
        entry["project"] = project
        entry["startable_lots"] = sorted(startable_by.get(project, []))
        entry["basket_lots"] = sorted(basket_by.get(project, []))
        entry["footprint_lots"] = sorted(footprint_by.get(project, []),
                                         key=lambda row: row["lot"])
        entry["prerequisite_lots"] = prerequisite_by.get(project, [])
        entry["live_excluded"] = dict(sorted(
            live_excluded.get(project, {}).items()))
        entry["decoupage"] = decoupage.get(project)
        # #8199 : la fenêtre est attachée au lot de découpage pour que le texte
        # dise pourquoi le repli est tenu, et non « sans mouvement ».
        window = (windows.get(int(entry["decoupage"]["lot"]))
                  if entry["decoupage"] is not None else None)
        if window is not None:
            entry["decoupage"]["window"] = {
                "due_ts": float(window["due_ts"]), "due": window.get("due")}
        hold = (project_holds or {}).get(project)
        if hold and entry["decoupage"] is not None:
            entry["decoupage"]["hold"] = dict(hold)
        projects_out.append(entry)
        fresh = entry["decoupage"] is not None and (
            entry["decoupage"].get("quiet_s") or 0.0) < file_decoupage.FALLBACK_S
        # #6215 : une route épuisée ne tait un projet que si rien n'y attend.
        # Un lot démarrable ponctuel ou un lot retenu par la
        # garde d'empreinte est du travail réel : l'alerte le nomme et porte
        # son geste (#4561).
        active_footprint = [row for row in entry["footprint_lots"]
                            if not row["short_packet_wait"]
                            and not row["human_wait"]]
        entry["footprint_packet_wait_lots"] = [row for row in entry["footprint_lots"]
                                                if row["short_packet_wait"]]
        entry["footprint_human_wait_lots"] = [row for row in entry["footprint_lots"]
                                              if row["human_wait"]]
        pending = entry["startable_lots"] or active_footprint
        # #8199 : une fenêtre non échue tait le repli (quiet_s ne le voyait
        # pas), mais jamais la prise d'un lot qui attend.
        fallback_held = window is not None and not pending
        # #8388 : le repli est dû quand le lot de découpage est sans
        # mouvement depuis plus d'une heure (`quiet_s`) et qu'aucun lot
        # démarrable n'attend. Ce champ est le déclencheur de
        # `file_decoupage.fallbacks_from_capacity` : compter l'alerte ne
        # faisait partir aucun courrier.
        quiet = (entry["decoupage"] or {}).get("quiet_s")
        fallback = bool(entry["decoupage"] is not None
                        and not entry["startable_lots"]
                        # #10413 : le découpage n'est dû qu'en l'absence
                        # d'un lot qui attend son prérequis
                        and not entry["prerequisite_lots"]
                        and entry.get("roadmap_exhausted") is None
                        and window is None
                        and hold is None
                        and quiet is not None
                        and float(quiet) >= file_decoupage.FALLBACK_S)
        if (gating_ok and repos_part is not None and entry["wakeable"]
                and entry["idle_share"] >= float(repos_part)
                and (entry["roadmap_exhausted"] is None or pending)
                and (pending or fallback
                     or not (entry["footprint_packet_wait_lots"]
                             or entry["footprint_human_wait_lots"]))
                and not fresh and not fallback_held):
            alerts.append({
                "project": project, "idle": entry["idle"],
                "wakeable": entry["wakeable"], "idle_share": entry["idle_share"],
                "startable_lots": entry["startable_lots"][:20],
                "basket_lots": entry["basket_lots"][:20],
                "footprint_lots": active_footprint[:20],
                "prerequisite_lots": entry["prerequisite_lots"][:20],
                "decoupage": entry["decoupage"],
                "fallback": fallback,
                "gesture": _capacity_gesture(
                    project, {**entry, "footprint_lots": active_footprint},
                    fallback=fallback)})
    mesh = summary(awake, None)
    mesh["startable_lots"] = sum(len(v) for v in startable_by.values())
    mesh["basket_lots"] = sum(len(v) for v in basket_by.values())
    mesh["footprint_lots"] = sum(len(v) for v in footprint_by.values())
    # #7849 : le total du mesh est la somme des heures imputées ; les agents
    # dont la mesure est exclue sont comptés à part, avec la raison, pour que
    # le 0,0 ne se lise pas comme « aucune capacité perdue ».
    excluded_projects = {
        row["project"]: row["idle_agent_hours_excluded"]
        for row in projects_out if row.get("idle_agent_hours_excluded")}
    excluded_idle = [name for name in mesh["idle_agents"]
                     if primary.get(name) in excluded_projects]
    mesh["idle_agents_excluded"] = len(excluded_idle)
    mesh["idle_hours_excluded_reasons"] = sorted(
        {excluded_projects[primary[name]] for name in excluded_idle})
    loss_rows = sorted((dict(row) for row in losses or ()),
                       key=lambda r: (str(r.get("harness")), str(r.get("account"))))
    return {
        "rule": ({"repos_part": float(repos_part), "repos_s": float(repos_s),
                  "source": rule_source}
                 if repos_part is not None and repos_s is not None else None),
        "window_s": float(window_s),
        "decoupage_grace_s": file_decoupage.FALLBACK_S,
        "gating_ok": bool(gating_ok),
        "mesh": mesh,
        "projects": projects_out,
        "plan_loss_at_reset": loss_rows,
        "held": [{"agent": name, "reason": reason} for name, reason in sorted(held.items())],
        "alerts": alerts,
    }


def _capacity_gesture(project: str, entry: Mapping[str, Any], *,
                      fallback: bool = False) -> str:
    """Le geste d'une alerte de capacité, dans l'ordre de docs/AUDITEUR.md :
    confier d'abord les lots démarrables, puis nommer les lots en attente
    d'empreinte et le lot qui les retient (#4561), puis le repli du découpage,
    puis l'ouverture du lot de découpage au pilote.

    #10379 : un panier démarrable (`basket_lots`) est un lot démarrable que
    la prise spontanée ne prend pas : le geste nomme « assigner les paniers »,
    et le découpage n'est désigné qu'une fois les paniers pris.

    #8388 : quand le repli est dû, le geste le dit même si des lots attendent
    l'empreinte — ces lots ne sont pas du découpage produit, et le courrier
    de repli part par `file_decoupage.fallbacks_from_capacity`."""
    head = "lots démarrables pour %d agent(s) de %s : " % (entry["idle"], project)
    baskets = [int(i) for i in entry.get("basket_lots") or ()]
    baskets_text = "assigner les paniers : %s (le pilote, ameesh work assign)" % (
        ", ".join("#%d" % i for i in baskets[:8]) + (", …" if len(baskets) > 8 else ""))
    if any(int(i) not in baskets for i in entry.get("startable_lots") or ()):
        gesture = head + "confier les lots démarrables (ameesh work assign)"
        return gesture + (" ; " + baskets_text if baskets else "")
    if baskets:
        return head + baskets_text
    hold = (entry.get("decoupage") or {}).get("hold")
    hold_text = ("tenu par le pilote (hold : %s)" % (hold.get("note") or "attente motivée")) if hold else ""
    if entry.get("footprint_lots"):
        gesture = head + _footprint_gesture(entry["footprint_lots"])
        if hold_text:
            gesture += " ; découpage " + hold_text
        if fallback and entry.get("decoupage"):
            gesture += (" ; le lot de découpage #%d est sans mouvement depuis plus "
                        "d'une heure : le repli de l'%s (niveau 1) est dû"
                        % (entry["decoupage"]["lot"], AUDITOR_ROLES[0]))
        return gesture
    if entry.get("prerequisite_lots"):
        # #10413 : le geste est celui du prérequis ; le découpage n'est
        # désigné qu'en l'absence d'un lot qui l'attend.
        return head + _prerequisite_gesture(entry["prerequisite_lots"])
    if hold_text:
        return head + "le lot de découpage #%d est %s" % (entry["decoupage"]["lot"], hold_text)
    if entry.get("decoupage"):
        return head + ("le lot de découpage #%d est sans mouvement depuis plus d'une "
                       "heure, sans lot démarrable — l'%s crée les lots (niveau 1, "
                       "spec §2.2)" % (entry["decoupage"]["lot"], AUDITOR_ROLES[0]))
    return head + "aucun lot de découpage ouvert — l'ouvrir au pilote (spec #3256 §2.2)"


def _prerequisite_gesture(rows: Iterable[Mapping[str, Any]]) -> str:
    """#10413 : « #V4 (intake) en attente de prérequis #V3 (build) » ; le geste
    dû porte sur le prérequis, ni sur l'assignation ni sur le découpage."""
    parts = ["#%d (%s) en attente de prérequis %s" % (
        int(row["lot"]), row.get("state") or "intake",
        ", ".join("#%d (%s)" % (int(b["id"]), b.get("state") or "?")
                  for b in row.get("blockers") or ()))
        for row in rows]
    return ("lots en attente de prérequis : %s — le geste dû porte sur le "
            "prérequis (livraison), pas sur le découpage" % " ; ".join(parts))


def _footprint_gesture(rows: Iterable[Mapping[str, Any]]) -> str:
    """#4561 : les lots d'intake que la garde d'empreinte (#3185) retient, et
    le geste dû. L'assignation n'est pas ce geste : `work assign` refuse le
    lot, et le temps perdu est celui du bloqueur — son verdict ou son paquet.
    Un bloqueur sans mouvement depuis 2 h est nommé comme tel."""
    parts = []
    for row in rows:
        blockers = list(row.get("blockers") or ())
        names = ", ".join(
            "#%d (%s)" % (int(blocker["id"]), blocker.get("state") or "?")
            for blocker in blockers)
        stalled = [blocker for blocker in blockers
                   if (blocker.get("stalled_s") or 0) >= 2 * 3600]
        tail = ""
        if stalled:
            tail = " ; sans mouvement depuis %s : %s" % (
                _duration(stalled[0].get("stalled_s")),
                ", ".join("#%d" % int(blocker["id"]) for blocker in stalled))
        if row.get("reason") == "cap":
            parts.append("#%d (%s) attend le plafond de lots en vol du dépôt (%s)%s"
                         % (int(row["lot"]), row.get("state") or "intake", names, tail))
            continue
        parts.append("#%d (%s) attend %s%s"
                     % (int(row["lot"]), row.get("state") or "intake", names, tail))
    return ("lots en attente d'empreinte : %s — le geste dû porte sur le lot "
            "qui les retient (verdict, paquet), pas sur l'assignation"
            % " ; ".join(parts))


def _loss_informative(gauge, now: float) -> bool:
    """#7522 : une fenêtre encore ouverte porte-t-elle encore sa perte ?

    Dans un relevé **partiel** (une fenêtre datée s'est remise à zéro depuis,
    une autre court encore), la fenêtre ouverte n'est qu'une borne inférieure.
    Elle n'est annoncée que si son âge de production ne dépasse pas ce qui lui
    reste (#1672) — même borne que `accounts.reading_outdated` —, sinon le
    relevé est trop ancien pour borner sa perte et le compte reste périmé.
    Sans date de production (#1132 : flux sans marqueur), l'âge est inconnu :
    un relevé non daté n'est pas présumé périmé.
    """
    stamp = getattr(gauge, "produced_at", None)
    if stamp is None:
        return True
    try:
        stamp = float(stamp)
    except (TypeError, ValueError):
        return True
    if not math.isfinite(stamp) or stamp > now:
        return True
    reset = getattr(gauge, "resets_at", None)
    if reset is None:
        return True
    return now - stamp <= float(reset) - now


def plan_losses(account_gauges: Mapping[Any, list], now: float) -> list[dict]:
    """#3256 : la part de fenêtre perdue au reset par compte de forfait, comme
    `ameesh accounts` (`accounts.lost_at_reset`). `account_gauges` : la forme
    de `sous_utilisation.latest_account_gauges`.

    #7522 : sur un relevé **partiel**, une fenêtre échue n'annonce aucune
    perte et ne périme plus les fenêtres encore ouvertes du compte — elle
    vient d'un autre relevé, ou d'un relevé dont la fenêtre courte s'est
    remise à zéro depuis ; la seven_day républiée depuis garde sa perte
    lisible. Une fenêtre ouverte trop ancienne pour ce qui lui reste
    (`_loss_informative`, borne #1672) laisse le compte périmé, comme #1561
    le demandait pour un relevé qui n'est plus qu'une borne inférieure.
    Aucune fenêtre ouverte : rien n'expire, le compte n'est pas périmé.
    Un relevé courant garde le calcul d'`accounts` sur toutes ses fenêtres :
    la borne d'âge ne s'applique qu'au partiel.
    """
    from . import accounts as accounts_mod
    from . import cost as cost_mod
    out = []
    for (harness, account), pairs in sorted(account_gauges.items(),
                                            key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
        gauges = [gauge for gauge, _ in pairs]
        dated = [gauge for gauge in gauges if getattr(gauge, "resets_at", None)]
        partial = any(gauge.reset_passed(now) for gauge in dated)
        if partial:
            opened = [gauge for gauge in gauges if gauge.expiring(now) is not None]
            informative = [gauge for gauge in opened
                           if _loss_informative(gauge, now)]
            stale = bool(opened) and not informative
            if not opened:
                # #1566 N2 : une fenêtre non datée ne prouve pas sa remise à
                # zéro ; elle n'annonce aucune perte, mais le relevé reste
                # incertain.
                stale = any(not getattr(gauge, "resets_at", None)
                            for gauge in gauges)
            found = accounts_mod.expiry(informative, now) if informative else None
        else:
            stale = bool(gauges) and cost_mod.stale_reading(gauges, now)
            found = None if stale else accounts_mod.expiry(gauges, now)
        out.append({"harness": harness, "account": account, "stale": stale,
                    "lost": round(float(found[1]), 4) if found else None,
                    "window": found[2].key if found else None,
                    "resets_in_s": (float(found[0]) - now) if found else None})
    return out


# -- lecture -----------------------------------------------------------------

def _epoch(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime.datetime):
        return float(value.timestamp())
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _next_packet(cutoffs: Iterable[str], zone: str, now: float) -> float | None:
    """#8320 : le premier créneau de paquet (`packets.cutoffs`) strictement
    après `now` ; `None` sans cadence déclarée. Le `Document` global de
    `mechanics.configured` ne porte pas `Mechanics.next_packet` : on emprunte
    ses méthodes (heure sautée, heure répétée), sans les recopier."""
    from . import mechanics

    class _Cadence:
        zone = mechanics.Mechanics.zone
        packets_on = mechanics.Mechanics.packets_on
        next_packet = mechanics.Mechanics.next_packet

        def __init__(self):
            self.timezone = zone
            self.packet_cutoffs = tuple(cutoffs or ())

    cadence = _Cadence()
    if not cadence.packet_cutoffs:
        return None
    try:
        return cadence.next_packet(now)
    except mechanics.MechanicsError:
        return None


def _rows(db, sql: str, params=()) -> list[dict]:
    return [dict(row) for row in db.query(sql, params) or ()]


#: les colonnes d'un lot lues sont des **étiquettes** (id, titre, projet,
#: assigné, exécutant externe déclaré, instant de création, branche et cible) ;
#: jamais reviewer(s), wake_at ni updated_at (canon 24/10). L'état courant d'un
#: lot se lit au journal (`state_by_lot`), pas dans sa colonne. `state` et
#: `source` ne servent qu'à reconnaître le **lot de découpage ouvert** d'un
#: projet (#6215, `file-decoupage:<projet>`) ; aucun verdict d'attente n'en
#: dépend.
_ITEMS_SQL = f"""
    SELECT w.id, w.title, w.app, w.type, w.assignee, w.priority, w.state, w.source,
           to_jsonb(w)->>'external_executor' AS external_executor,
           extract(epoch FROM w.created_at)::float8 AS created_ts,
           w.branch, w.branch_target
      FROM work_items w
     WHERE {lifecycle.not_follow_up_sql("w")}
       AND (EXISTS (SELECT 1 FROM work_item_milestones m
                     WHERE m.work_item_id = w.id AND m.at > to_timestamp(%s))
         OR EXISTS (SELECT 1 FROM work_item_events e
                     WHERE e.work_item_id = w.id AND e.created_at > to_timestamp(%s)))
       AND (
             NOT EXISTS (
               SELECT 1 FROM work_item_milestones t
                WHERE t.work_item_id = w.id
                  AND t.kind IN ('merged', 'closed', 'delivered')
                  AND t.at > coalesce(
                        (SELECT max(f.at) FROM work_item_milestones f
                          WHERE f.work_item_id = w.id AND f.kind = 'frozen'),
                        to_timestamp(0)))
             OR EXISTS (
               -- B2 (cx1) : un lot fusionné peut encore porter un hold ou une
               -- réouverture après son jalon terminal (correctif non déployé,
               -- merged → build) ; `build` les lit, `read` doit le sélectionner.
               SELECT 1 FROM work_item_events e2
                WHERE e2.work_item_id = w.id
                  AND e2.created_at > (
                        SELECT max(t.at) FROM work_item_milestones t
                         WHERE t.work_item_id = w.id
                           AND t.kind IN ('merged', 'closed', 'delivered'))
                  AND (lower(left(e2.note, 21)) LIKE 'hold:%%'
                       OR lower(left(e2.note, 20)) LIKE 'wake:%%'
                       OR e2.state IN ('{lifecycle.REQUESTED}', '{lifecycle.IN_PROGRESS}', '{lifecycle.QA}', '{lifecycle.VALIDATED}'))))
     ORDER BY w.id
     LIMIT %s
"""

_MILESTONES_SQL = """
    SELECT work_item_id, id, kind,
           extract(epoch FROM at)::float8 AS at_ts,
           sha, actor, verdict, note
      FROM work_item_milestones
     WHERE work_item_id = ANY(string_to_array(%s, ',')::bigint[])
     ORDER BY work_item_id, at, id
"""

#: le journal entier des lots retenus : les transitions y remettent les
#: retenues à zéro (`active_holds`), les marques, les désignations et les
#: réveils s'y lisent. Aucune colonne d'état du lot n'est lue.
_EVENTS_SQL = """
    SELECT work_item_id, id, state,
           extract(epoch FROM created_at)::float8 AS at_ts,
           actor, note
      FROM work_item_events
     WHERE work_item_id = ANY(string_to_array(%s, ',')::bigint[])
       AND created_at > to_timestamp(%s)
     ORDER BY work_item_id, id
"""

_AGENTS_SQL = """
    SELECT name, status, host, harness, model, effort,
           team, relit, mode, responsible, status_text, session_account,
           session_harness,
           capabilities, roles, ephemeral, operator_paused,
           extract(epoch FROM retired_at)::float8 AS retired_ts,
           extract(epoch FROM last_turn_at)::float8 AS last_turn_ts
      FROM agent_registry
     ORDER BY name
"""

_TURNS_SQL = """
    SELECT extract(epoch FROM coalesce(started_at, recorded_at))::float8 AS at_ts,
           extract(epoch FROM recorded_at)::float8 AS end_ts,
           agent, work_item_id
      FROM turn_costs
     WHERE recorded_at > to_timestamp(%s)
       AND coalesce(void_reason, '') = ''
     ORDER BY recorded_at
"""

#: #3256 : les notes `roadmap:` avec la `source` de leur lot (seule une note
#: sur un lot de découpage du projet vaut, spec §1). #6215 : l'`id` de
#: l'événement est joint pour que `file_decoupage.roadmap_state` ordonne les
#: notes par le journal, comme le sommeil — jamais par un tri d'`at_ts` à part.
#: #8198 : une sentinelle écrite dans la raison d'un `hold:`/`unhold:`
#: (`hold: roadmap: épuisée …`) est retenue par le même filtre, sinon le débit
#: ne verrait pas la note que le sommeil lit. Ce filtre est celui de
#: `file_decoupage.ROADMAP_NOTE_RE` — préfixe de retenue facultatif, casse et
#: blancs libres — et les deux se modifient ensemble (revue B : le journal
#: exact du store voyait moins que ce `~*`).
#: #8283 : `file_decoupage.SENTINEL_WRAPPER` + `roadmap\s*:` en SQL (apostrophe
#: doublée) — préfixe `hold:`/`unhold:` puis préfixe de fenêtre d'observation,
#: tous deux facultatifs. Les deux textes se modifient ensemble (un test les
#: compare) : `hold: fenêtre : roadmap: épuisée nexlink` était invisible ici.
_SENTINEL_SQL_RE = ("^(?:(?:un)?hold:\\s*)?(?:(?:fen[êe]tre(?:\\s+d[''’]observation)?"
                    "|observation\\s+window|observation|window)\\s*:\\s*)?roadmap\\s*:")
_ROADMAP_SQL = """
    SELECT e.id, e.work_item_id, e.note, w.source,
           extract(epoch FROM e.created_at)::float8 AS at_ts
      FROM work_item_events e
      JOIN work_items w ON w.id = e.work_item_id
     WHERE e.created_at > to_timestamp(%s)
       AND w.source LIKE 'file-decoupage:%%'
       AND w.source ~ '^file-decoupage:[A-Za-z0-9][A-Za-z0-9_.-]*$'
       AND (ltrim(e.note) ~* '""" + _SENTINEL_SQL_RE + """'
            OR ltrim(e.note) LIKE 'sleep exempted:%%')
     ORDER BY e.created_at
"""

#: #3256 : la `source` des lots ouverts de découpage. `open_lots_activity`
#: ne la rend pas (B6 d'impl-04 sur ac79c550) : elle est lue ici pour les
#: seuls lots ouverts qu'elle a rendus, sans élargir l'interface partagée.
_SPLIT_SOURCES_SQL = """
    SELECT id, source
      FROM work_items
     WHERE id = ANY(string_to_array(%s, ',')::bigint[])
       AND source LIKE 'file-decoupage:%%'
       AND source ~ '^file-decoupage:[A-Za-z0-9][A-Za-z0-9_.-]*$'
"""

#: #7848 : le dernier mouvement utile de chaque lot de découpage ouvert —
#: une note `roadmap:` de son assigné (le pilote), ou la création d'un lot qui
#: le cite (`#<id>` dans le titre, le corps ou la source). Les notes
#: automatiques (`ameesh`, `ameesh:*` : réveils, repli) n'en sont pas : elles
#: ne disent rien du découpage.
#: #8199 : une note `hold:`/`unhold:` ou une note de veille du pilote n'est
#: pas un mouvement non plus — #8035 (49 h) et #8082 étaient devenus « frais »
#: sur une note de 00:22Z/00:25Z, et l'alerte de découpage se taisait pendant
#: que 580 h-agent dormaient. Seule une note `roadmap:` (avec le préfixe
#: `hold:`/`unhold:` facultatif de #8198, même filtre que `_ROADMAP_SQL`)
#: compte comme geste sur la feuille de route. Sans mouvement, `moved_ts` est
#: NULL et l'âge fait foi.
_SPLIT_MOVES_SQL = """
    SELECT s.id,
           extract(epoch FROM greatest(
               (SELECT max(e.created_at) FROM work_item_events e
                 WHERE e.work_item_id = s.id
                   AND ltrim(e.note) ~* '""" + _SENTINEL_SQL_RE + """'
                   AND e.actor = s.assignee
                   AND e.actor <> 'ameesh' AND e.actor NOT LIKE 'ameesh:%%'),
               (SELECT max(w.created_at) FROM work_items w
                 WHERE w.id > s.id AND w.created_at >= s.created_at
                   AND concat_ws(' ', w.title, w.body, w.source)
                       ~ ('#' || s.id::text || '([^0-9]|$)'))))::float8 AS moved_ts
      FROM work_items s
     WHERE s.id = ANY(string_to_array(%s, ',')::bigint[])
"""

_MERGES_SQL = """
    SELECT extract(epoch FROM at)::float8 AS at_ts
      FROM work_item_milestones
     WHERE kind = 'merged' AND at > to_timestamp(%s) AND at <= to_timestamp(%s)
     ORDER BY at
"""

#: #3256 C : le SQL des paquets et des exécutions de CI vit avec le module
#: `dev` (P1b #7650) ; la fenêtre et les colonnes lues sont celles de
#: `work.packet_members_since` et `ci.recent_runs`.


def human_route_names(cfg, agents, canons) -> set[str]:
    """#7634 : les noms que le runtime reconnaît comme route humaine.

    L'avatar déclaré au canon, le `report` configuré d'un projet dont le
    registre dit l'agent `responsible` de l'humain, et l'agent `externe`
    rattaché à un humain par `responsible`. Aucun nom n'est connu en dur :
    `bureau` n'est accepté que si l'une de ces lectures le donne."""
    from . import avatars
    names = {str(name) for name in avatars.from_canons(canons or ()).values()
             if name}
    rows = list(agents or ())
    for row in rows:
        name = str(row.get("name") or "")
        human = str(row.get("responsible") or "")
        if not name or not human:
            continue
        names.update(avatars.configured_desks(cfg, human, rows))
        if row.get("mode") == "externe":
            names.add(name)
    return names


def _canon_repos(cfg, unreadable: list) -> list[str]:
    """#10406 : les dépôts des canons lisibles, pour reconnaître un lot du
    canon à la marque de son gel. Illisibles : consigné, aucun dépôt (la
    branche `canon/…` reste reconnue)."""
    try:
        from . import lot_class
        return [slug for _path, slug in lot_class.canon_clones(cfg) if slug]
    except Exception as exc:  # noqa: BLE001 - canons illisibles, consigné
        unreadable.append("canon repositories unreadable: %s"
                          % " ".join(str(exc).split())[:160])
        return []


def read(db, *, cfg=None, now: float | None = None, hours: int = DEFAULT_HOURS,
         wait_s: float = DEFAULT_WAIT_S, ci_hours: int = DEFAULT_CI_HOURS,
         ci_slow_s: float = DEFAULT_CI_SLOW_S, canons=None,
         installed: str | None = None, jobs: bool = True,
         api=None) -> dict:
    """Lit la base et rend le rapport (voir `build`). Une lecture illisible
    n'est jamais une file vide : elle est nommée dans `unreadable`.

    #8041 : une seule fenêtre de cache des canons par lecture. Sans elle,
    chaque contrôle d'autorité (`assignments.is_orchestrator`,
    `account_turn._is_critical`) relisait tous les canons : 56 relectures,
    ~30 s sur 50 s le 22/11. Des canons passés par `--canon` ne sont pas
    ceux de la configuration : ils ne remplissent pas la fenêtre."""
    from . import canon as canon_mod
    with canon_mod.configured_cache():
        return _read(db, cfg=cfg, now=now, hours=hours, wait_s=wait_s,
                     ci_hours=ci_hours, ci_slow_s=ci_slow_s, canons=canons,
                     installed=installed, jobs=jobs, api=api)


def _read(db, *, cfg, now, hours, wait_s, ci_hours, ci_slow_s, canons,
          installed, jobs, api) -> dict:
    now = time.time() if now is None else float(now)
    horizon = now - EVENT_DAYS * 86400
    unreadable: list[str] = []
    items = _rows(db, _ITEMS_SQL, (horizon, horizon, MAX_ITEMS))
    if len(items) >= MAX_ITEMS:
        unreadable.append("open-lot limit reached (%d): list truncated" % MAX_ITEMS)
    # #10397 (R3) : les plans de reproduction des lots de défaut lus. Une
    # lecture en échec est nommée et laisse le rappel inconnu, jamais un
    # faux rappel ni un silence.
    plan_ids = [int(row["id"]) for row in items if row.get("type") == "bug"]
    plans: dict[int, object] | None = {}
    try:
        from . import reproduction_plan
        plans = reproduction_plan.latest_for(db, plan_ids)
    except Exception as exc:  # noqa: BLE001 - lecture nommée, jamais devinée
        plans = None
        unreadable.append("reproduction plans unreadable: %s"
                          % " ".join(str(exc).split())[:200])
    # #11145 (A8) : les dernières preuves A8 des lots lus, pour que le rappel
    # d'un lot gelé exige la preuve probante du gel courant. Une lecture en
    # échec est nommée et laisse le rappel inconnu, jamais complaisant.
    proofs: dict[int, object] | None = {}
    try:
        from . import repair_proof
        proofs = repair_proof.latest_for_ids(db, plan_ids)
    except Exception as exc:  # noqa: BLE001 - lecture nommée, jamais devinée
        proofs = None
        unreadable.append("repair proofs unreadable: %s"
                          % " ".join(str(exc).split())[:200])
    # #6215 : une seule lecture des notes de feuille de route, partagée par
    # `build` (hold couvert par l'épuisement) et par la capacité. La règle de
    # verdict est celle de `file_decoupage.roadmap_state`, jamais une copie.
    roadmap_error = None
    try:
        roadmap_notes = _rows(db, _ROADMAP_SQL, (horizon,))
    except Exception as exc:  # noqa: BLE001 - lecture nommée, la capacité juge
        roadmap_notes = []
        roadmap_error = " ".join(str(exc).split())[:200]
    roadmap_exhausted = _roadmap_verdicts(roadmap_notes, items)
    ids = [int(row["id"]) for row in items]
    # #6214 : les prérequis explicites des lots lus (`ameesh work
    # dependencies`). Une lecture en échec est nommée, et le repli garde
    # l'ancien comportement : le rapport ne retire pas un lot sur une lecture
    # absente, l'auditeur voit l'échec dans `unreadable`.
    dependencies: dict[int, list[dict]] = {}
    try:
        from . import work_dependencies
        dependencies = work_dependencies.grouped(db, ids)
    except Exception as exc:  # noqa: BLE001 - lecture nommée, jamais devinée
        unreadable.append("blocking dependencies unreadable: %s"
                          % " ".join(str(exc).split())[:200])
    # #3256 C : la mesure qa_merge part des **membres de paquet** de la
    # fenêtre, jamais des seuls lots ouverts (`_ITEMS_SQL` écarte un lot
    # fusionné, alors que son attente est justement mesurée). Les jalons de ces
    # lots sont lus au même passage.
    from . import packet_parallel
    from . import storage
    qa_window = now - (packet_parallel.DAYS + 1) * 86400
    # #7650 : `work_packet_members` est une table du module `dev`.
    packets = [dict(row) for row in
               storage.of(db).work.packet_members_since(qa_window) or ()]
    # #9821 : l'attente jusqu'à la fusion lit toutes les compositions des
    # lots fusionnés dans la fenêtre, y compris celles d'avant la fenêtre
    # (`daily_waits` borne sa propre mesure à la composition).
    seen_members = {(int(row["package_id"]), int(row["work_item_id"]))
                    for row in packets}
    for row in storage.of(db).work.packet_members_merged_since(qa_window) or ():
        key = (int(row["package_id"]), int(row["work_item_id"]))
        if key not in seen_members:
            seen_members.add(key)
            packets.append(dict(row))
    #: #8540 : l'adhésion au train se lit au reçu `packet` de la ligne de
    #: file et à la phase centrale du document (`integration_trains`). Une
    #: lecture en échec laisse les lignes `qa_merge` revenir (aucune adhésion
    #: devinée) et se dit dans `unreadable`.
    train_packets: list[dict] = []
    train_documents: list[tuple[dict, dict]] = []
    try:
        work = storage.of(db).work
        train_documents = _train_documents(db)
        states = [dict(row, document=document)
                  for row, document in train_documents]
        train_packets = _train_packet_members(states, work.queue())
    except Exception as exc:  # noqa: BLE001 - lecture nommée, jamais devinée
        train_documents = []
        unreadable.append("integration trains unreadable: %s"
                          % " ".join(str(exc).split())[:200])
    packet_ids = {int(row["work_item_id"]) for row in packets}
    all_ids = sorted(set(ids) | packet_ids)
    if all_ids:
        # Tableau passé en littéral : le pilote `psql` de secours n'adapte pas
        # une liste Python en tableau PostgreSQL (le pilote psycopg si).
        packed = ",".join(str(int(ident)) for ident in all_ids)
        milestones = _rows(db, _MILESTONES_SQL, (packed,))
    else:
        milestones = []
    if ids:
        packed_open = ",".join(str(int(ident)) for ident in ids)
        events = _rows(db, _EVENTS_SQL, (packed_open, horizon))
    else:
        events = []
    # Les bloqueurs fermés peuvent être absents des lots ouverts et paquets.
    known_ids = set(all_ids)
    blocker_ids = {row["blocker"] for row in
                   packet_deferral.train_blockers(train_documents).values()}
    for event in events:
        blocker = packet_deferral.note_blocker(
            event.get("note"), own_lot=event.get("work_item_id"),
            known_lots=known_ids)
        if blocker is not None:
            blocker_ids.add(blocker)
    missing_ids = sorted(blocker_ids - known_ids)
    if missing_ids:
        packed_blockers = ",".join(str(ident) for ident in missing_ids)
        milestones.extend(_rows(db, _MILESTONES_SQL, (packed_blockers,)))
    # Le jour de la mesure qa_merge est le jour local du canon (§11 bis) ;
    # un canon illisible ne devine pas Europe/Paris : il dit UTC, sans
    # ajouter une lecture illisible au rapport des lots.
    zone = "UTC"
    families: tuple[str, ...] = ()
    next_packet: float | None = None
    try:
        from . import mechanics
        document = mechanics.configured(cfg)
        zone = document.timezone
        # #5430 : les familles du canon compilé servent à prouver la famille
        # d'un verdict (registre `harness` → famille), donc le nombre de
        # familles distinctes qui ont relu la tête.
        families = tuple(document.families or ())
        # #8320 : le geste qa_merge nomme le créneau déclaré (`packets.cutoffs`).
        next_packet = _next_packet(document.packet_cutoffs, zone, now)
    except Exception:  # noqa: BLE001 - zone de repli explicite, jamais devinée
        pass
    agents = _rows(db, _AGENTS_SQL)
    turns = _rows(db, _TURNS_SQL, (now - int(hours) * 3600,))
    merges = _rows(db, _MERGES_SQL,
                   (now - int(hours) * 3600, now))
    # #7650 : `ci_runs` est une table du module `dev`.
    ci_runs = [dict(row) for row in storage.of(db).ci.recent_runs(
        now, now - int(ci_hours) * 3600, MAX_CI_RUNS) or ()]

    # Appareils déclarés indisponibles : fiches Host + règle du canon §12.
    if canons is None:
        try:
            from . import canon as canon_mod
            canons = canon_mod.load_configured(cfg) if cfg is not None else []
        except Exception as exc:  # noqa: BLE001 - canon illisible : dit, pas deviné
            canons = []
            unreadable.append("canon unavailable: %s" % " ".join(str(exc).split())[:200])
    devices = unavailable_devices(canons, now)
    unreadable.extend(devices.get("unreadable") or ())

    # #7634 : les noms de route humaine connus au runtime. Un hold historique
    # qui nomme l'avatar (`bureau`) reste une attente externe ; un nom
    # ordinaire n'en devient pas une. Aucun nom n'est écrit dans le cœur.
    human_routes: set[str] = set()
    try:
        human_routes = human_route_names(cfg, agents, canons)
    except Exception as exc:  # noqa: BLE001 - route illisible : dite, pas devinée
        unreadable.append("human routes unreadable: %s"
                          % " ".join(str(exc).split())[:160])

    # Les retenues actives : la lecture d'autorité de #3219 (un hold de pilote
    # lève toute la retenue, celui d'un auteur ne lève que la sienne).
    holds: dict[int, dict] = {}
    closure_allowed = None
    try:
        from . import planned_waits
        # `active_holds` lit `created_ts` (le nom du journal) ; la lecture SQL
        # porte `at_ts` comme le reste du module : on expose les deux.
        for event in events:
            event.setdefault("created_ts", event.get("at_ts"))
        # La reconstruction des retenues de fermeture (#3497) partage la même
        # autorité de levée que `active_holds` (#3219).
        closure_allowed = planned_waits.lift_authority(db, cfg)
        holds = planned_waits.active_holds(db, events, cfg=cfg)
    except Exception as exc:  # noqa: BLE001 - repli nommé, jamais un hold inventé
        unreadable.append("holds unreadable: %s" % " ".join(str(exc).split())[:200])

    # #5328 : les corrections dues se lisent au calcul unique de #3288, celui
    # que `work fixes-owed` sert aussi ; le débit ne refait pas la lecture des
    # verdicts (un `ok` postérieur du même relecteur annule son blocage).
    # Illisible : repli local nommé, jamais une file vide ni un faux « prêt ».
    fixes = None
    try:
        from . import review_designation_activation as activation
        fixes = activation.due_fixes(db)
    except Exception as exc:  # noqa: BLE001 - repli nommé, jamais un faux dû
        unreadable.append("fixes owed unreadable: %s"
                          % " ".join(str(exc).split())[:200])

    # CI par job (#3198) : l'API GitHub est bornée aux runs les plus longs,
    # lue par le cache partagé de l'hôte (#848/860). Sans API ou sans run,
    # la durée par workflow reste, et l'absence est dite.
    jobs_rows: list[dict] = []
    ci_unreadable: list[str] = []
    if jobs and cfg is not None and ci_runs:
        reader = api
        if reader is None:
            try:
                from . import github_cli
                reader = lambda path: github_cli.read_path(cfg, path, ttl=3600)
            except Exception as exc:  # noqa: BLE001 - dit plus bas
                reader = None
                ci_unreadable.append("GitHub unavailable: %s"
                                     % " ".join(str(exc).split())[:200])
        if reader is not None:
            candidates = [run for run in ci_runs if run.get("started_ts") is not None]
            candidates = sorted(candidates, key=lambda run: -float(
                (run.get("concluded_ts") or now) - run["started_ts"]))[:MAX_JOB_RUNS]
            for run in candidates:
                path = "/repos/%s/actions/runs/%s/attempts/%s/jobs?per_page=100" % (
                    run["repo"], run["run_id"], run.get("run_attempt") or 1)
                try:
                    payload = reader(path) or {}
                except Exception as exc:  # noqa: BLE001 - un run illisible ne bloque pas
                    ci_unreadable.append("%s run %s: %s" % (
                        run["repo"], run["run_id"], " ".join(str(exc).split())[:120]))
                    continue
                for job in payload.get("jobs") or ():
                    started = job.get("started_at")
                    completed = job.get("completed_at")
                    if not started or not completed:
                        continue
                    try:
                        start_dt = datetime.datetime.fromisoformat(
                            str(started).replace("Z", "+00:00"))
                        end_dt = datetime.datetime.fromisoformat(
                            str(completed).replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    jobs_rows.append({"repo": run["repo"], "run_id": run["run_id"],
                                      "job": job.get("name") or "?",
                                      "conclusion": job.get("conclusion") or "",
                                      "status": job.get("status") or "",
                                      "duration_s": max(0.0, (end_dt - start_dt).total_seconds())})

    # #5424 N6 : le vivier d'une famille en pause est celui de la désignation
    # (pilote du projet et hôtes fermés exclus) ; illisible : personne d'exclu.
    # #8264 : les décisions owner signées et non échues qui couvrent une pause
    # de famille, preuve revérifiée à la lecture (B #46462). Une preuve refusée
    # ne couvre rien ; une lecture en échec ne couvre rien et se dit : le débit
    # ne tait jamais un goulot sur une lecture absente.
    review_pilots, closed_hosts = None, ()
    decision_coverages: dict[str, dict] = {}
    if families:
        from . import review_family_paused
        review_pilots, closed_hosts = review_family_paused.exclusions(
            cfg, db, [item.get("app") or "" for item in items], agents)
        try:
            decision_views = review_family_paused.decisions_history(db, now=now)
            decision_coverages = review_family_paused.verified_coverages(
                db, decision_views, families=families, now=now)
        except Exception as exc:  # noqa: BLE001 - une lecture absente ne couvre rien
            unreadable.append("owner decisions unreadable: %s"
                              % " ".join(str(exc).split())[:160])
    # #10392 : les hôtes dont les claims sont fermés, pour ne pas prescrire
    # « relancer » un détenteur qu'aucun tour ne peut joindre. La lecture est
    # celle du cycle de vie durable (`work.closed_hosts_since`) ; en échec,
    # les gestes ordinaires restent et le doute se dit — on ne devine pas
    # qu'un hôte est fermé.
    host_closed_since: dict[str, dict] = {}
    try:
        from . import work as work_mod
        # #11699 : la même lecture, avec `release_state` de chaque hôte, pour
        # distinguer l'arrêt normal d'un burst (`idle-drained`) d'un drain.
        listing = [dict(row) for row in
                   storage.of(db).host_lifecycle.listing() or ()]
        host_closed_since = work_mod.closed_hosts_since(db, now=now,
                                                        listing=listing)
        _with_release_state(host_closed_since, listing)
    except Exception as exc:  # noqa: BLE001 - une lecture absente ne ferme rien
        unreadable.append("closed hosts unreadable: %s"
                          % " ".join(str(exc).split())[:160])
    # #6105 : les déclarations `system:…` nomment le responsable humain d'une
    # réservation et disent qu'un système retiré ne portera plus son lot. Une
    # lecture en échec laisse le texte générique de #3447 ; elle ne fait pas
    # tomber le débit, et se dit dans `unreadable`.
    external_executors: dict[str, dict] = {}
    try:
        from . import work
        external_executors = work.external_executor_declarations(db)
    except Exception as exc:  # noqa: BLE001 - une déclaration illisible se dit
        unreadable.append("external executor declarations unreadable: %s"
                          % " ".join(str(exc).split())[:160])
    # #9846 : les demandes owner encore ouvertes, et l'état actuel des
    # décisions nommées par une note qui déclare une attente humaine (le
    # correctif redevient dû si elle est close). La lecture est bornée aux
    # références citées, jamais à tout l'historique. Une lecture en échec ne
    # retire aucun correctif du travail d'agent : elle se dit dans
    # `unreadable` ; une déclaration sans décision retrouvée reste humaine.
    open_decisions: list[dict] = []
    closed_decisions: list[dict] = []
    try:
        from . import decisions as decisions_mod
        open_decisions = decisions_mod.pending(db, now=now)
        referenced: set[int] = set()
        for event in events or ():
            text = str(event.get("note") or "")
            if not text or not _human_wait(None, text):
                continue
            referenced.update(int(match.group(1))
                              for match in _DECISION_REF_RE.finditer(text))
        for ident in sorted(referenced):
            try:
                view = decisions_mod.get(db, ident, now=now)
            except Exception as exc:  # noqa: BLE001 - une lecture absente ne prouve rien
                unreadable.append("owner decision #%d state unreadable: %s"
                                  % (ident, " ".join(str(exc).split())[:160]))
                continue
            if view is not None and str(view.get("state") or "pending") != "pending":
                closed_decisions.append(view)
    except Exception as exc:  # noqa: BLE001 - une lecture absente ne couvre rien
        unreadable.append("open owner decisions unreadable: %s"
                          % " ".join(str(exc).split())[:160])
    #: #10240 : le reçu exact du verdict, la preuve que lit la porte (#3578).
    #: Lu une fois par jalon et seulement pour les avis de la tête gelée ; une
    #: lecture impossible ne prouve aucune famille (le calcul retombe alors
    #: sur la marque puis le registre, jamais sur une supposition).
    verdict_families: dict[int, str] = {}

    def verdict_family(mark):
        ident = int((mark or {}).get("id") or 0)
        if ident in verdict_families:
            return verdict_families[ident]
        try:
            from . import merge_queue
            family = merge_queue.verdict_family(
                db, mark, families=families)
        except Exception:  # noqa: BLE001 - preuve illisible, repli explicite
            family = ""
        verdict_families[ident] = family
        return family

    report = build(items=items, milestones=milestones, events=events,
                   agents=agents, turns=turns, merges=merges, ci_runs=ci_runs,
                   jobs=jobs_rows,
                   now=now, hours=hours, wait_s=wait_s, ci_hours=ci_hours,
                   ci_slow_s=ci_slow_s, devices=devices, installed=installed,
                   holds=holds, closure_allowed=closure_allowed,
                   ci_unreadable=ci_unreadable, fixes=fixes,
                   decisions=open_decisions,
                   decision_history=closed_decisions,
                   packets=packets, train_packets=train_packets,
                   train_documents=train_documents,
                   dependencies=dependencies,
                   roadmap_exhausted=roadmap_exhausted,
                   families=families, decision_coverages=decision_coverages,
                   external_executors=external_executors,
                   human_routes=human_routes,
                   review_pilots=review_pilots,
                   closed_hosts=closed_hosts,
                   host_closed_since=host_closed_since, zone=zone,
                   next_packet=next_packet, verdict_family=verdict_family,
                   canon_repos=_canon_repos(cfg, unreadable),
                   plans=plans, proofs=proofs)
    annotate_candidate_causes(db, cfg, report, milestones, unreadable)
    # #11512 : validé sans file ni paquet, hold de build répondu, qa sans
    # verdict — trois arrêts que `--check` dit avec le geste dû.
    from . import debit_silent
    report["silent_stops"] = debit_silent.read(
        db, cfg=cfg, report=report, items=items, milestones=milestones,
        events=events, packets=packets, train_packets=train_packets, now=now,
        unreadable=unreadable)
    report["totals"]["silent_stops"] = len(report["silent_stops"])
    report["capacity"] = read_capacity(db, cfg=cfg, now=now, hours=hours, turns=turns,
                                       canons=canons, unreadable=unreadable,
                                       roadmap_notes=roadmap_notes,
                                       roadmap_error=roadmap_error,
                                       roadmap_exhausted=roadmap_exhausted,
                                       window_waits=report.get("window_waits"),
                                       packet_waits=report.get("qa"),
                                       lot_waits=footprint_waits(report))
    report["totals"]["capacity_alerts"] = len(report["capacity"]["alerts"])
    report["unreadable"] = list(dict.fromkeys(list(report["unreadable"]) + unreadable))
    return report


def footprint_waits(report: Mapping[str, Any]) -> list[dict]:
    """#10982 : les attentes de `build`, par lot, pour classer les bloqueurs
    d'empreinte de `capacity`. `human` dit « pas un geste d'agent » : les
    `slow_waits` ne le sont jamais ; `human_waits`, attentes externes (hold
    `attente owner|avatar|externe`, exécutant externe), fenêtres datées non
    échues et attentes couvertes par une décision signée le sont toutes,
    comme pour `--check`."""
    rows = [dict(row, human=False) for row in report.get("slow_waits") or ()]
    for key in ("human_waits", "external_waits", "window_waits",
                "decision_waits"):
        rows.extend(dict(row, human=True) for row in report.get(key) or ())
    return rows


def annotate_candidate_causes(db, cfg, report: Mapping[str, Any],
                              milestones: Iterable[Mapping[str, Any]],
                              unreadable: list[str]) -> None:
    """#4572 : nomme la cause **côté auteur** des attentes `qa_merge`.

    L'escalade SLO lit la même cause (`exploitation._slo_breaches`) avec le
    même moteur que `scripts/paquet-candidats.py` : le débit doit dire la
    même chose, jamais « en attente du paquet » quand le composeur ne peut
    rien. Les codes sont ceux de `packet_candidates.AUTHOR_CAUSES`
    (`freeze-not-head`, `conflict`, …), le geste nomme l'auteur.

    La lecture est locale (refs du dépôt trouvé par le gel, aucun fetch) et
    ne touche que les attentes déjà retenues ; une lecture impossible laisse
    la ligne telle quelle et se consigne. Aucune écriture."""
    from . import packet_candidates, registry, storage

    waits = list(report.get("slow_waits") or ()) \
        + list(report.get("human_waits") or ())
    rows = [row for row in waits if str(row.get("kind")) == "qa_merge"]
    if not rows:
        return
    marks_by_lot = _rows_by_lot(milestones)
    try:
        overview = registry.overview(db)
    except Exception:  # noqa: BLE001 - registre illisible : lecture par lot
        overview = []
    #: #6396/#6423 : un auteur en pause opérateur ne lira pas la relance ; le
    #: nommer comme débiteur serait l'angle mort déjà corrigé pour les briefs.
    paused = {_norm(row.get("name")) for row in overview
              if row.get("operator_paused")}
    #: #6607 : les têtes des lots ouverts, lues une fois par projet
    open_heads: dict[str, list] = {}
    by_lot = {int(row.get("lot") or 0): row for row in rows}
    for row in rows:
        lot = int(row.get("lot") or 0)
        try:
            item = storage.of(db).work.get(lot)
        except Exception as exc:  # noqa: BLE001 - ligne illisible : cause inconnue
            unreadable.append("lot %d: candidate cause unreadable: %s" % (lot, exc))
            continue
        if item is None or not str(item.get("branch") or "").strip():
            # Un lot sans branche n'est pas un candidat au paquet : la cause
            # `missing-branch` relève de la prise du lot, pas de la fusion.
            continue
        app = str(item.get("app") or "")
        if app not in open_heads:
            try:
                heads, truncated = packet_candidates.open_lot_heads(db, app)
                open_heads[app] = [] if truncated else heads
                if truncated:
                    unreadable.append("project %s: open lots truncated, stacked "
                                      "branches not read (#6607)" % (app or "?"))
            except Exception as exc:  # noqa: BLE001 - lecture nommée, pas devinée
                open_heads[app] = []
                unreadable.append("project %s: open lots unreadable for stacked "
                                  "branches: %s" % (app or "?", exc))
        try:
            cause = packet_candidates.candidate_refusal(
                db, cfg, item, marks_by_lot.get(lot, ()), overview=overview,
                open_heads=open_heads[app])
        except Exception as exc:  # noqa: BLE001 - une lecture ne fait pas tomber le débit
            unreadable.append("lot %d: candidate cause unreadable: %s" % (lot, exc))
            continue
        if not cause.get("code"):
            continue
        # Le porteur du paquet n'est pas le débiteur : le geste est celui de
        # l'auteur, avec le code et le détail du refus (mêmes mots que la
        # liste calculée).
        author = item.get("assignee") or "l'auteur"
        detail = " (%s)" % cause["detail"] if cause.get("detail") else ""
        row["cause"] = cause
        if cause["code"] == "stacked-undeclared":
            # #6607 : une branche empilée sur un lot ouvert non fusionné n'est
            # pas une attente du paquet (le composeur la refuse) : c'est une
            # dépendance non déclarée. Le geste est à l'auteur ou au pilote ;
            # la déclaration faite, #6214 range le lot derrière son parent.
            parent = int(cause.get("depends_on") or 0)
            row["kind"] = "stacked_undeclared"
            row["level"] = 1
            row["depends_on"] = parent
            row["who"] = "pilote" if _norm(author) in paused else author
            row["gesture"] = (
                "cause `stacked-undeclared`%s — %s ou pilote : `ameesh work "
                "dependencies %d --add %d`, ou rebaser sur la cible"
                % (detail, author, lot, parent))
            carrier = by_lot.get(parent)
            if carrier is not None and carrier.get("kind") == "qa_merge":
                carrier["dependents"] = sorted(
                    set(carrier.get("dependents") or ()) | {lot})
            continue
        if _norm(author) in paused:
            # #6396/#6423 : la relance ne part pas chez un auteur endormi.
            # Le pilote porte le geste (§9) : réassigner le lot ou attendre la
            # levée ; le geste de l'auteur reste dit pour celui qui le reprend.
            row["who"] = "pilote"
            row["gesture"] = (
                "cause `%s`%s — auteur %s en pause opérateur : pilote, "
                "réassigner le lot ou attendre la levée (geste dû : %s)" % (
                    cause["code"], detail, author,
                    cause.get("gesture") or "aucun"))
            continue
        row["who"] = author
        row["gesture"] = "cause `%s`%s — %s : %s" % (
            cause["code"], detail, author, cause.get("gesture") or "")


def read_capacity(db, *, cfg=None, now: float, hours: int, turns: list,
                  canons=None, unreadable: list,
                  roadmap_notes: Iterable[Mapping[str, Any]] | None = None,
                  roadmap_error: str | None = None,
                  roadmap_exhausted: Mapping[str, Mapping[str, Any]] | None = None,
                  window_waits: Iterable[Mapping[str, Any]] | None = None,
                  packet_waits: Iterable[Mapping[str, Any]] = (),
                  lot_waits: Iterable[Mapping[str, Any]] = ()) -> dict:
    """#3256 B : lit ce que `capacity` calcule. Chaque lecture en échec est
    nommée dans `unreadable` ; si l'une de celles dont dépend l'alerte manque
    (agents, lots ouverts, démarrables, notes, tenues de budget, historique),
    la mesure est rendue mais aucune alerte n'est levée (`gating_ok` faux).

    #6215 : `read` fournit les notes et les verdicts de feuille de route déjà
    lus (`roadmap_notes`, `roadmap_exhausted`) et l'échec éventuel de cette
    lecture (`roadmap_error`) ; sans eux (appel direct), la lecture et le
    calcul restent locaux, comme avant. #8199 : `window_waits` sont les
    fenêtres d'observation déjà lues par `build` — une fenêtre non échue sur
    le lot de découpage tient le repli jusqu'à son échéance."""
    from . import file_decoupage
    from . import host_lifecycle
    from . import mechanics
    from . import storage
    from . import sous_utilisation
    failed: list[str] = []

    def attempt(what, read_fn, default, *, gating=True):
        try:
            return read_fn()
        except Exception as exc:  # noqa: BLE001 - nommé, jamais deviné
            unreadable.append("capacity: %s unreadable: %s"
                              % (what, " ".join(str(exc).split())[:160]))
            if gating:
                failed.append(what)
            return default

    # Le seuil absent n'est pas une lecture en échec du débit : il est dit
    # dans la section (`rule_error`), qui ne lève alors aucune alerte.
    rule, rule_error, document = None, "", None
    try:
        document = mechanics.configured(cfg) if cfg is not None else None
        rule = document.queue_fill if document is not None else None
        if rule is None:
            rule_error = ("no `file` block in the canon mechanics "
                          "(file.repos_part, file.repos_s)")
    except Exception as exc:  # noqa: BLE001 - canon illisible : dit
        rule_error = "canon mechanics unreadable: %s" % " ".join(str(exc).split())[:160]
    families = tuple(document.families) if document is not None else ()
    excluded_families = (tuple(document.auto_take_excluded_families(now))
                         if document is not None else ())
    store = storage.of(db)
    horizon = now - EVENT_DAYS * 86400
    listing = attempt("agents", store.operations.listing, [])
    # #8194 : un suivi ouvert n'est ni démarrable ni en cours
    lots = [lot for lot in attempt("open lots",
                                   lambda: store.operations.open_lots_activity(None), [])
            if not lifecycle.is_follow_up(lot)]
    if lots:
        sources = attempt("split lot sources", lambda: {
            int(row["id"]): row["source"] for row in _rows(
                db, _SPLIT_SOURCES_SQL, (",".join(str(int(l["id"])) for l in lots),))}, {})
        lots = [dict(lot, source=sources.get(int(lot["id"]), lot.get("source")))
                for lot in lots]
        # #7848 : le dernier mouvement du lot de découpage, pas son âge. Une
        # lecture en échec ne ferme pas l'alerte : l'âge seul reste la mesure.
        splits = [str(int(lot["id"])) for lot in lots if _decoupage_project(lot)]
        moves = (attempt("split lot moves", lambda: {
            int(row["id"]): row.get("moved_ts") for row in _rows(
                db, _SPLIT_MOVES_SQL, (",".join(splits),))}, {}, gating=False)
            if splits else {})
        lots = [dict(lot, moved_ts=moves[int(lot["id"])])
                if moves.get(int(lot["id"])) is not None else lot
                for lot in lots]
    # B de cx1 sur ac79c550 : `waiting_project_lots(db=…)` et `_budget_held`
    # absorbent l'échec de leur lecteur (contrat conservateur de leurs autres
    # appelants). Ici, les lecteurs sont appelés en direct : un échec ferme
    # l'alerte au lieu de rendre « tout démarrable » ou « personne tenu ».
    def startable_lots():
        from . import planned_waits
        # #10379 : un panier ouvert sans assigné est du travail dû (le pilote
        # l'assigne) ; il passe par la même garde d'empreinte et les mêmes
        # attentes, sans entrer dans la porte de prise spontanée.
        waiting = (sous_utilisation.waiting_project_lots(lots)
                   + sous_utilisation.open_baskets(lots))
        waits = planned_waits.read(db, waiting, now=now) if waiting else {}
        # #4699 : une seule lecture d'empreinte, partagée avec `idle_capacity`
        # (#3185) ; un lot retenu n'est pas démarrable (`work assign` le
        # refuse) et se lit à part, avec ses bloqueurs et leur état (#4561).
        footprint = sous_utilisation.footprint_blockers(db, waiting, lots,
                                                        store=store)
        startable, blocked = sous_utilisation.split_startable(waiting, waits,
                                                              footprint)
        # #10413 : les lots retenus par un prérequis déclaré encore ouvert
        prerequisites = {ident: list(wait.get("lots") or ())
                         for ident, wait in blocked.items()
                         if (wait or {}).get("what") == "dependency"}
        return startable, footprint, prerequisites

    def budget_holds(rows):
        if cfg is None:
            return {}
        from . import account_turn
        held = {}
        for row in rows:
            reason = account_turn.turn_hold(cfg, db, row["name"], row)
            if reason:
                held[row["name"]] = reason
        return held

    from . import creation_gate
    split_projects = {_decoupage_project(lot) for lot in lots if _decoupage_project(lot)}
    project_holds = attempt("project holds", lambda: {
        project: hold for project in split_projects
        if (hold := creation_gate.project_hold(db, project, cfg=cfg, now=now)) is not None
    }, {})

    startable, footprint, prerequisites = (
        attempt("startable lots", startable_lots, ([], {}, {}))
        if lots else ([], {}, {}))
    # la tenue de budget ne se lit que pour les agents au repos (comme
    # `idle_capacity`) : un agent occupé n'entre pas dans la part au repos
    idle = sous_utilisation.idle_agents(
        [row for row in _capacity_agents(listing) if not row.get("retired_ts")], now, 0.0,
        waiting_free=True, actionable_idle=True)
    held = attempt("budget holds", lambda: budget_holds(idle), {})
    # #5867 : un agent dont l'hôte ne peut pas ouvrir de tour (drainage, hôte
    # perdu, porte fermée, pause de l'owner) n'est pas une capacité disponible
    # — il ne compte ni dans la part au repos ni dans les heures perdues.
    closed = attempt("host gates", lambda: host_lifecycle.closed_hosts(db), {})
    for row in listing:
        reason = closed.get(row.get("host") or "")
        if reason:
            held.setdefault(row["name"], reason)
    if roadmap_notes is None:
        notes = attempt("roadmap notes",
                        lambda: _rows(db, _ROADMAP_SQL, (horizon,)), [])
    else:
        # #6215 : la lecture de `read` fait foi ; son échec est déjà nommé et
        # ferme l'alerte de capacité, comme une lecture locale en échec.
        notes = list(roadmap_notes)
        if roadmap_error:
            unreadable.append("capacity: roadmap notes unreadable: %s"
                              % roadmap_error)
            failed.append("roadmap notes")
    losses = attempt("account gauges", lambda: plan_losses(
        sous_utilisation.latest_account_gauges(db, now), now), [], gating=False)
    out = capacity(agents=listing, turns=turns, startable=startable,
                   footprint=footprint, prerequisites=prerequisites,
                   open_lots=lots, packet_waits=packet_waits,
                   lot_waits=lot_waits,
                   roadmap_notes=notes, roadmap_exhausted=roadmap_exhausted,
                   window_waits=list(window_waits or ()),
                   project_holds=project_holds,
                   losses=losses, now=now,
                   window_s=int(hours) * 3600,
                   repos_part=rule.repos_part if rule else None,
                   repos_s=rule.repos_s if rule else None,
                   canons=list(canons or []),
                   configured=bool(canons) or cfg is not None, held=held,
                   families=families, excluded_families=excluded_families,
                   gating_ok=bool(listing) and not failed,
                   rule_source=mechanics.PATH if rule else "")
    if rule_error:
        out["rule_error"] = rule_error
    if failed:
        out["gating_unreadable"] = failed
    return out


# -- texte -------------------------------------------------------------------

def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = float(seconds)
    if seconds < 3600:
        return "%d min" % round(seconds / 60)
    hours = int(seconds // 3600)
    minutes = round((seconds - hours * 3600) / 60)
    return "%d h %02d" % (hours, minutes)


def _share(value) -> str:
    return "—" if value is None else "%d %%" % round(float(value) * 100)


def _capacity_text(cap: Mapping[str, Any] | None) -> list[str]:
    """#3256 B : la capacité se lit en premier, avec les attentes."""
    if not cap:
        return []
    rule = cap.get("rule")
    mesh = cap.get("mesh") or {}
    excluded_count = int(mesh.get("idle_agents_excluded") or 0)
    excluded_reasons = ", ".join(mesh.get("idle_hours_excluded_reasons") or ())
    # #7849 : un 0,0 d'exclusion n'est pas une mesure ; le dire.
    if excluded_count and excluded_count >= int(mesh.get("idle") or 0):
        hours_text = "heures-agent exclues (%d agent(s) : %s)" % (
            excluded_count, excluded_reasons)
    elif excluded_count:
        hours_text = "%.1f heure(s)-agent mesurées (%d agent(s) exclus : %s)" % (
            float(mesh.get("idle_agent_hours") or 0), excluded_count,
            excluded_reasons)
    else:
        hours_text = "%.1f heure(s)-agent au repos" % float(
            mesh.get("idle_agent_hours") or 0)
    held_hours = float(mesh.get("idle_agent_hours_footprint") or 0)
    if held_hours:
        # #7890 : route épuisée, mais des lots attendent leur empreinte.
        hours_text += ", %.1f heure(s)-agent au repos retenues par empreinte" % held_hours
    baskets = int(mesh.get("basket_lots") or 0)
    lines = ["", "Capacité (%s) — %d/%d agent(s) réveillable(s) au repos (%s), "
             "%s, %d lot(s) démarrable(s)%s, "
             "%d en attente d'empreinte"
             % ("seuil %s depuis %s" % (_share(rule["repos_part"]),
                                        _duration(rule["repos_s"]))
                if rule else "sans seuil, aucune alerte : %s"
                % (cap.get("rule_error") or "bloc `file` absent du canon"),
                mesh.get("idle", 0), mesh.get("wakeable", 0),
                _share(mesh.get("idle_share")), hours_text,
                int(mesh.get("startable_lots") or 0),
                " (dont %d panier(s))" % baskets if baskets else "",
                int(mesh.get("footprint_lots") or 0))]
    for row in cap.get("projects") or []:
        decoupage = row.get("decoupage")
        excluded = row.get("idle_agent_hours_excluded")
        hours = ("exclu (%s)" % excluded if excluded
                 else "%5.1f h-agent" % float(row["idle_agent_hours"]))
        parts = ["  %-14s %2d/%-2d au repos (%s) · %s · %d démarrable(s)"
                 % (row["project"][:14], row["idle"], row["wakeable"],
                    _share(row["idle_share"]), hours,
                    len(row.get("startable_lots") or ()))]
        if row.get("basket_lots"):
            parts.append("dont %d panier(s) à assigner" % len(row["basket_lots"]))
        live = row.get("live_excluded") or {}
        if live and not row["wakeable"]:
            # #10507 : 0/0 avec des exécuteurs vivants, tous écartés à dessein
            parts.append("%d exécuteur(s) vivant(s) hors capacité (%s)" % (
                sum(live.values()),
                ", ".join("%s %d" % item for item in live.items())))
        if row.get("footprint_lots"):
            parts.append("%d en attente d'empreinte" % len(row["footprint_lots"]))
        for waiting in row.get("prerequisite_lots") or ():
            # #10413 : nommé, comme le geste de l'alerte
            parts.append("#%d en attente de prérequis %s" % (
                int(waiting["lot"]), ", ".join(
                    "#%d" % int(b["id"]) for b in waiting.get("blockers") or ())))
        if row.get("footprint_packet_wait_lots"):
            parts.append("%d empreinte(s) : paquet attendu depuis moins de 2 h"
                         % len(row["footprint_packet_wait_lots"]))
        for waiting in row.get("footprint_human_wait_lots") or ():
            # #10982 : nommé, l'attente est celle d'un humain
            parts.append("#%d en attente humaine (empreinte de %s)" % (
                int(waiting["lot"]), ", ".join(
                    "#%d" % int(b["id"]) for b in waiting.get("blockers") or ())))
        if row.get("idle_agent_hours_footprint"):
            parts.append("%.1f h-agent retenues par empreinte"
                         % float(row["idle_agent_hours_footprint"]))
        if decoupage:
            text = "découpage #%d (%s" % (decoupage["lot"],
                                          _duration(decoupage.get("age_s")))
            if (decoupage.get("quiet_s") is not None
                    and decoupage.get("quiet_s") != decoupage.get("age_s")):
                text += ", dernier mouvement il y a %s" % _duration(decoupage["quiet_s"])
            hold = decoupage.get("hold") or {}
            if hold:
                text += ", tenu par le pilote (hold : %s)" % (hold.get("note") or "attente motivée")
            window = decoupage.get("window") or {}
            if window.get("due"):
                # #8199 : le repli est tenu par une fenêtre datée, pas muet.
                text += ", fenêtre d'observation jusqu'à %s" % window["due"]
            parts.append(text + ")")
        if row.get("roadmap_exhausted") and excluded != "feuille de route épuisée":
            parts.append("feuille de route épuisée")
        lines.append(" · ".join(parts))
    losses = [row for row in cap.get("plan_loss_at_reset") or []]
    if losses:
        lines.append("  Perte au reset : %s" % " · ".join(
            "%s/%s %s" % (row["harness"], row.get("account") or "défaut",
                          "relevé périmé" if row.get("stale") else
                          "%s de %s dans %s" % (_share(row.get("lost")), row.get("window"),
                                                _duration(row.get("resets_in_s")))
                          if row.get("lost") is not None else "rien n'expire")
            for row in losses))
    for alert in cap.get("alerts") or []:
        lines.append("  ⚠ %s : %d/%d au repos (%s) → %s"
                     % (alert["project"], alert["idle"], alert["wakeable"],
                        _share(alert["idle_share"]), alert["gesture"]))
    return lines


def format_text(report: Mapping[str, Any]) -> str:
    """Le tableau court du passage, dans l'ordre du canon."""
    totals = report.get("totals") or {}
    lines = ["Débit %s — %d tour(s), %d fusion(s) sur %d h, %d lot(s) ouvert(s)"
             % (report.get("at_iso"), (report.get("throughput") or {}).get("turns_total", 0),
                (report.get("throughput") or {}).get("merges_total", 0),
                report.get("hours") or 0, totals.get("lots", 0))]
    lines.extend(_capacity_text(report.get("capacity")))
    from . import debit_silent
    lines.extend(debit_silent.format_lines(report.get("silent_stops")))
    waits = report.get("slow_waits") or []
    if waits:
        lines.append("")
        lines.append("Attentes de plus de %s hors humain (%d) — le geste fait est dû "
                     "pour chacune :"
                     % (_duration(report.get("wait_s")), len(waits)))
        for row in waits[:40]:
            lines.append("  #%-6d %-16s %8s  %-22s %s"
                         % (int(row.get("lot") or 0), str(row.get("kind")),
                            _duration(row.get("age_s")),
                            str(row.get("who") or "?")[:22],
                            str(row.get("title") or "")[:48]))
            lines.append("         → %s" % row.get("gesture"))
            if row.get("other_holds"):
                lines.append("         + hold aussi de %s" % ", ".join(
                    str(other.get("who") or "?") for other in row["other_holds"]))
            if row.get("flag"):
                lines.append("         ! %s" % row["flag"])
    else:
        lines.append("")
        lines.append("Attentes de plus de %s hors humain : aucune."
                     % _duration(report.get("wait_s")))
    decided = report.get("decision_waits") or []
    if decided:
        lines.append("")
        lines.append("Attentes couvertes par une décision owner, hors --check (%d) "
                     "— en attente de décision ou de son échéance :" % len(decided))
        for row in decided[:20]:
            lines.append("  #%-6d %-16s %8s  %-22s %s"
                         % (int(row.get("lot") or 0), str(row.get("kind")),
                            _duration(row.get("age_s")),
                            str(row.get("who") or "?")[:22],
                            str(row.get("title") or "")[:48]))
            lines.append("         → %s" % row.get("gesture"))
    human = report.get("human_waits") or []
    if human:
        lines.append("")
        lines.append("Attentes humaines, hors --check (%d) :" % len(human))
        for row in human[:20]:
            line = ("  #%-6d %-16s %8s  %-22s %s"
                    % (int(row.get("lot") or 0), str(row.get("kind")),
                       _duration(row.get("age_s")),
                       str(row.get("who") or "?")[:22],
                       str(row.get("title") or "")[:48]))
            #: #9846 : la demande owner qui tient le correctif garde sa date
            #: lisible ici ; sa relance est celle de la décision.
            if row.get("decision_until_iso"):
                line += (" — décision #%s, échéance %s"
                         % (row.get("decision_id") or "?",
                            row["decision_until_iso"]))
            lines.append(line)
    else:
        lines.append("Attentes humaines, hors --check : aucune.")
    plan_reminders = report.get("reproduction_reminders")
    if plan_reminders:
        lines.append("")
        lines.append("Plans de reproduction manquants (%d) — rappel non bloquant, "
                     "hors --check :" % len(plan_reminders))
        for row in plan_reminders[:20]:
            lines.append("  #%-6d %-10s %8s  %-22s %s"
                         % (int(row.get("lot") or 0),
                            "bug" + (" (preuve)" if row.get("missing_proof")
                                     else " (incomplet)"
                                     if row.get("incomplete_plan") else ""),
                            _duration(row.get("age_s")),
                            str(row.get("assignee") or "—")[:22],
                            str(row.get("title") or "")[:48]))
            lines.append("         → %s" % row.get("gesture"))
    flagged = report.get("flagged_holds") or []
    if flagged:
        lines.append("")
        lines.append("Holds signalés — décision owner réclamée sans demande "
                     "ouverte (point 12.1, %d) :" % len(flagged))
        for row in flagged[:20]:
            lines.append("  #%-6d %-22s %8s  %s"
                         % (int(row.get("lot") or 0),
                            str(row.get("by") or "?")[:22],
                            _duration(row.get("age_s")),
                            str(row.get("cause") or "")[:60]))
            lines.append("         ! %s" % row["flag"])
    external = report.get("external_waits") or []
    if external:
        reminders = [row for row in external if row.get("reminder_due")]
        retired = [row for row in external if row.get("retired")]
        lines.append("")
        lines.append("Attentes externes, hors --check (%d) — exécutant ou tiers "
                     "déclaré, pas un agent à assigner%s%s :"
                     % (len(external),
                        " ; %d relance(s) due(s)" % len(reminders)
                        if reminders else "",
                        " ; %d réservation(s) d'un système retiré — pilote"
                        % len(retired) if retired else ""))
        for row in external[:20]:
            lines.append("  #%-6d %-16s %8s  %-22s %s"
                         % (int(row.get("lot") or 0), str(row.get("kind")),
                            _duration(row.get("age_s")),
                            str(row.get("who") or "?")[:22],
                            str(row.get("title") or "")[:48]))
            lines.append("         → %s" % row.get("gesture"))
            if row.get("retired"):
                # #6105 : le système déclaré n'existe plus ; la réservation
                # n'attend plus personne et revient au pilote.
                lines.append("         ! système retiré : le pilote lève la réservation "
                             "ou réaffecte le lot")
            if row.get("reminder_due"):
                # #3773 : un tiers extérieur (`externe`) se suit à l'avatar ;
                # les autres exécutants gardent la règle #3498 (avatar, sinon
                # owner). #6105 : un système déclaré nomme son responsable
                # humain, et c'est à lui que la relance s'adresse.
                recipient = (row.get("responsible")
                             or ("avatar" if row.get("who") in ("avatar", "externe")
                                 else "owner"))
                lines.append(
                    "         ! relance due le %s — porter %s %s%s (canon §10)"
                    % (row.get("reminder") or "?",
                       "à" if row.get("responsible") else "au", recipient,
                       " (responsable déclaré)" if row.get("responsible") else ""))
    else:
        lines.append("Attentes externes, hors --check : aucune.")
    windows = report.get("window_waits") or []
    if windows:
        lines.append("")
        lines.append("Fenêtres d'observation, hors --check (%d) — attente voulue "
                     "et datée, aucune relance avant l'échéance :" % len(windows))
        for row in windows[:20]:
            lines.append("  #%-6d %-16s %8s  %-22s %s"
                         % (int(row.get("lot") or 0), str(row.get("kind")),
                            _duration(row.get("age_s")),
                            str(row.get("who") or "?")[:22],
                            str(row.get("title") or "")[:48]))
            lines.append("         → échéance %s : %s"
                         % (row.get("due") or "?", row.get("gesture")))
    else:
        lines.append("Fenêtres d'observation, hors --check : aucune.")
    roadmap = report.get("roadmap_waits") or []
    if roadmap:
        lines.append("")
        lines.append("Feuilles de route épuisées, hors --check (%d) — le lot de "
                     "découpage reste ouvert, la note fait foi :" % len(roadmap))
        for row in roadmap[:20]:
            lines.append("  #%-6d %-16s %8s  %-22s %s"
                         % (int(row.get("lot") or 0), str(row.get("kind")),
                            _duration(row.get("age_s")),
                            str(row.get("by") or "?")[:22],
                            str(row.get("title") or "")[:48]))
            lines.append("         → %s" % row.get("gesture"))
    else:
        lines.append("Feuilles de route épuisées, hors --check : aucune.")
    residual = report.get("residual_holds") or []
    if residual:
        lines.append("")
        lines.append("Holds résiduels sur lots livrés, hors --check (%d) — le "
                     "hold n'a plus d'objet, le lever :" % len(residual))
        for row in residual[:20]:
            lines.append("  #%-6d %-16s %8s  %-22s %s"
                         % (int(row.get("lot") or 0), str(row.get("kind")),
                            _duration(row.get("age_s")),
                            str(row.get("by") or "?")[:22],
                            str(row.get("title") or "")[:48]))
            lines.append("         → %s" % row.get("gesture"))
    orphans = report.get("orphan_wakes") or []
    if orphans:
        lines.append("")
        lines.append("Réveils échus sans assigné, hors --check (%d) — aucun "
                     "ne part :" % len(orphans))
        for row in orphans[:20]:
            lines.append("  #%-6d échu le %s  %s"
                         % (int(row.get("lot") or 0), row.get("due") or "?",
                            str(row.get("title") or "")[:48]))
            lines.append("         → %s" % row.get("gesture"))
    reviews = report.get("reviews_by_reviewer") or []
    lines.append("")
    lines.append("Avis dus par relecteur : %s" % (
        " · ".join("%s %d (max %s%s)" % (row["reviewer"], row["count"],
                                       _duration(row.get("oldest_age_s")),
                                       ", en pause : %s" % row["paused"]
                                       if row.get("paused") else "")
                   for row in reviews[:12]) or "aucun"))
    lines.append("Holds : %d · réveils : %d · fenêtres : %d · sur appareil "
                 "indisponible : %d · sur correctif non déployé : %d · relances "
                 "externes : %d · signalés : %d"
                 % (totals.get("holds", 0), totals.get("wakes", 0),
                    totals.get("window_waits", 0),
                    totals.get("device_holds", 0), totals.get("undeployed_holds", 0),
                    totals.get("external_reminders", 0),
                    totals.get("flagged_holds", 0)))
    idle = report.get("idle_agents_with_work") or []
    if idle:
        lines.append("Agents au repos avec du travail dû : %s"
                     % " · ".join("%s (%d avis, %d correctif(s), max %s)"
                                  % (row["agent"], len(row["reviews"]),
                                     len(row["fixes"]), _duration(row["oldest_age_s"]))
                                  for row in idle[:10]))
    throughput = report.get("throughput") or {}
    lines.append("Tours/h : %s · Fusions/h : %s" % (
        " ".join(str(row["turns"]) for row in throughput.get("hours") or []),
        " ".join(str(row["merges"]) for row in throughput.get("hours") or [])))
    qa_merge = report.get("qa_merge") or {}
    yesterday = qa_merge.get("yesterday") or {}
    if yesterday.get("count"):
        lines.append("Attente qa_merge de la veille (%s) : médiane %s sur %d lot(s), "
                     "p90 %s" % (yesterday.get("day"), _duration(yesterday.get("median_s")),
                                 yesterday.get("count"), _duration(yesterday.get("p90_s"))))
    else:
        lines.append("Attente qa_merge de la veille (%s) : aucun lot relu mesuré"
                     % (yesterday.get("day") or "?"))
    # #9821 : la mesure à la composition ne voit ni la durée du paquet ni les
    # exclusions ; l'attente jusqu'à la fusion effective est publiée à côté.
    to_merge = qa_merge.get("to_merge") or {}
    merged_day = to_merge.get("yesterday") or {}
    if merged_day.get("count"):
        worst = to_merge.get("worst") or []
        lines.append(
            "Attente qa_merge → fusion de la veille (%s) : médiane %s sur %d lot(s), "
            "p90 %s, max %s · %dj : %d recomposition(s), %d exclusion(s)%s"
            % (merged_day.get("day"), _duration(merged_day.get("median_s")),
               merged_day.get("count"), _duration(merged_day.get("p90_s")),
               _duration(merged_day.get("max_s")),
               int(qa_merge.get("window_days") or 0),
               int(to_merge.get("recompositions") or 0),
               int(to_merge.get("exclusions") or 0),
               (" · plus longs : %s" % " ".join(
                   "#%d %s%s" % (row["lot"], _duration(row["wait_s"]),
                                 (" (×%d)" % row["compositions"]
                                  if row["compositions"] > 1 else ""))
                   for row in worst[:3])) if worst else ""))
    ci = report.get("ci") or {}
    groups = ci.get("by_workflow") or []
    if groups:
        lines.append("CI (%dh) : %s" % (
            ci.get("window_hours") or 0,
            " · ".join("%s %s n=%d p90 %s max %s" % (
                row["repo"], row["workflow"], row["count"],
                _duration(row.get("p90_s")), _duration(row.get("max_s")))
                for row in groups[:6])))
    if ci.get("by_job"):
        slow = [row for row in ci.get("by_job") or [] if row.get("slow_count")]
        lines.append("CI par job : %s" % (
            " · ".join("%s %s x%d max %s" % (row["job"], "lent", row["slow_count"],
                                             _duration(row.get("max_s")))
                       for row in slow[:6])
            or ("aucun job au-delà de %s" % _duration(ci.get("slow_s")))))
    if report.get("unreadable"):
        lines.append("Lectures illisibles : %s" % "; ".join(report["unreadable"][:6]))
    return "\n".join(lines)


# -- CLI ---------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ameesh debit",
        description="Débit mesuré sur les jalons (canon 24/10/2026) : lots en "
                    "qa/blocked par âge, avis dus, avis bloquants non traités, "
                    "holds et réveils, agents au repos avec du travail dû, tours "
                    "et fusions par heure, durée de CI par job.")
    parser.add_argument("--json", action="store_true", help="rapport complet (ameesh-debit/1)")
    parser.add_argument("--hours", type=int, default=DEFAULT_HOURS,
                        help="fenêtre des tours et fusions par heure (défaut %d)" % DEFAULT_HOURS)
    parser.add_argument("--threshold", default="2h", metavar="DURÉE",
                        help="seuil d'une attente (défaut 2h)")
    parser.add_argument("--ci-hours", type=int, default=DEFAULT_CI_HOURS,
                        help="fenêtre des durées de CI (défaut %d)" % DEFAULT_CI_HOURS)
    parser.add_argument("--ci-slow", default="30m", metavar="DURÉE",
                        help="seuil d'un run/job de CI lent (défaut 30m)")
    parser.add_argument("--no-jobs", action="store_true",
                        help="ne pas lire les jobs GitHub (durée par workflow seulement)")
    parser.add_argument("--check", action="store_true",
                        help="sortir 2 si une attente d'agent dépasse le seuil "
                             "(hors attentes humaines, externes et fenêtres "
                             "d'observation non échues, même avec une relance "
                             "due ; aucun « rien à signaler »), ou si un "
                             "projet a file.repos_part de ses agents réveillables "
                             "au repos sans lot de découpage de moins d'une heure "
                             "(#3256), ou sur un arrêt silencieux : validé sans "
                             "file ni paquet ou tête déplacée, hold de build "
                             "répondu, qa sans verdict (#11512)")
    parser.add_argument("--canon", action="append", default=None,
                        help="racine d'un canon à lire pour les appareils (répétable)")
    parser.add_argument("--installed", default=None,
                        help="version installée à comparer (défaut : ameesh --version)")
    return parser


def _duration_arg(text: str) -> float:
    value = str(text or "").strip().lower().replace(" ", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(s|m|min|h)?", value)
    if not match:
        raise DebitError("durée illisible : %r" % text)
    number = float(match.group(1))
    unit = match.group(2) or "s"
    if unit == "s":
        return number
    if unit in ("m", "min"):
        return number * 60
    return number * 3600


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        wait_s = _duration_arg(args.threshold)
        slow_s = _duration_arg(args.ci_slow)
        if args.hours <= 0 or args.ci_hours <= 0:
            raise DebitError("--hours et --ci-hours attendent un entier positif")
        from . import config as config_mod
        from . import db as db_mod
        cfg = config_mod.load()
        canons = None
        if args.canon:
            from . import canon as canon_mod
            canons = [canon_mod.load(root) for root in args.canon]
        db = db_mod.connect(cfg)
        try:
            db_mod.require_schema(db, defer=True)
            report = read(db, cfg=cfg, hours=args.hours, wait_s=wait_s,
                          ci_hours=args.ci_hours, ci_slow_s=slow_s,
                          canons=canons, installed=args.installed,
                          jobs=not args.no_jobs)
        finally:
            db.close()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(format_text(report))
        if args.check and (report["totals"].get("slow_waits")
                           or report["totals"].get("capacity_alerts")
                           or report["totals"].get("silent_stops")):
            return 2
        return 0
    except DebitError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
