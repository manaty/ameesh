# SPDX-License-Identifier: AGPL-3.0-only
"""Prévalidation au gel (#1770) : exécuter sur VM les tests associés au diff.

Règle préparée (#1616), activée par le bloc `prevalidation` du canon : le gel
d'un lot n'est valable que si la tête candidate a passé la sélection par
impact de la carte L161e et du plan L161f, exécutée sur une VM agents.

Ce module ne choisit pas les tests : il lit le plan de
`scripts/test-plan.py` (schéma `ameesh-test-plan/1`) et **refuse**, cause
nommée, tout ce que la CI élargirait — carte absente ou périmée, sélection
non sûre, repli sur la suite complète. La suite complète n'est jamais
exécutée par la prévalidation, et aucun repli local n'est permis :
l'exécution passe par `ameesh offload run --fallback none` sur un hôte
d'agents, jamais sur le poste de l'owner. Sur une sélection incertaine, le
plan de repli contractuel (#3800) déclare `mode: contract` : il ne se fait
pas passer pour une sélection impactée et son rapport dit les contrats joués.

La preuve est lue dans la sortie de la VM : le flux `ameesh-test-event/1`
(événements `fin` par part, modules réellement exécutés = événements `test`)
et le marqueur de durée. Elle est **exhaustive** : chaque part attendue doit
avoir sa fin verte, chaque module attendu doit avoir été exécuté, et les
modules du rapport sont ceux réellement vus — jamais ceux du plan.

Le geste lie la tête prouvée à ce qui part sur la VM : `--repo` (ou le cwd)
désigne l'arbre unique dont les contrats sont lus et dont la tête est vérifiée
(HEAD = `--sha`) ; le contenu envoyé n'est pas une photographie de l'arbre de
travail mais l'arbre **construit** du SHA candidat plus le plan relu, figé par
son identité et passé à l'offload (`--snapshot`) : ni fichier non suivi, ni
flag `assume-unchanged`/`skip-worktree`, ni modification locale ne peut s'y
glisser. Le plan est un chemin relatif, refusé hors de l'arbre ou ignoré par
git, ou s'il ne peut pas entrer dans l'arbre du SHA (conflit fichier/répertoire,
`plan-path-conflict`). La tête est relue après le run, en local et, si
`--published-ref` est nommée, au distant : un mouvement pendant la validation
invalide le rapport.
Le rapport porte lot, SHA complet, base, commit de carte, identité de l'arbre
envoyé, modules exécutés, hôte, résultat et durée ; il n'est pas un verdict et
ne remplace aucune relecture (#1617, #1756).

Le lot #4071 — le guest n'est pas le poste. Le profil d'offload `ameesh` ne
peut pas exécuter les tests qui exigent les unités systemd, le HOME/UID ou les
canaux Unix courts du poste, ni ceux dont l'environnement diverge (recette
libpq, snapshot sans histoire). `GUEST_EXCLUSIONS` les déclare module par
module, avec une raison ; `validate` les retire du **plan envoyé au guest**
(jamais de la suite complète), et le rapport les nomme (`excluded`) en séparant
leurs échecs éventuels (`excluded_failed`) d'un rouge réel. Aucun motif de nom
n'y intervient.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Sequence

from . import offload
from .deadline import Deadline

#: schéma du plan lu (`scripts/test-plan.py`, L161f)
PLAN_SCHEMA = "ameesh-test-plan/1"
#: schéma de la carte (`scripts/map.py`, L161e)
CARD_SCHEMA = "ameesh-carte/1"
#: schéma du flux de test (`scripts/test-parts.py`)
FLOW_SCHEMA = "ameesh-test-event/1"
#: schéma du rapport de prévalidation
REPORT_SCHEMA = "ameesh-prevalidation/1"
#: lanceur de part appliqué quand le bloc canon ne le nomme pas : la convention
#: du plan L161f, chemin dépôt, contrat CLI `run --plan --part --driver --flow`.
#: Un projet qui a son propre outil le déclare (`parts_script` du bloc, #1770).
DEFAULT_PARTS_SCRIPT = "scripts/test-parts.py"
#: lectures d'objets au SHA candidat sans `refs/replace` (#1819) : un
#: remplacement local réécrit le contenu lu sans changer le SHA, la preuve
#: divergerait de la référence publiée
NO_REPLACE = offload.NO_REPLACE
#: marge locale après l'échéance d'un passage : le client offload annule son
#: job et rend son résultat avant que le lanceur ne soit tué ; le shell invité
#: annule aussi à la perte de session. Reste sous la marge de publication.
OFFLOAD_LOCAL_GRACE_S = 15.0

#: causes de refus d'une prévalidation ; le gel n'est pas écrit, la cause est dite
CAUSES = (
    "card-missing",       # carte absente, illisible ou sans commit
    "card-stale",         # carte périmée par son âge
    "foundation-changed",  # socle de test modifié : la suite complète est imposée (#10570)
    "selection-unsafe",   # le plan n'est pas sûr (fondation, bloc inconnu, retrait…)
    "plan-path-conflict",   # un parent du plan est un fichier au SHA (conflit D/F, #1820)
    "selection-full",     # le plan retombe sur la suite complète : refus (repli contrat #3800)
    "head-moved",         # le plan ne porte pas la tête candidate exacte
    "no-vm",              # VM absente, injoignable, job refusé (offload 75)
    "gate-preempted",     # le run a été arrêté par la porte de l'hôte (drain), pas une VM
    "run-red",            # la sélection est rouge
    "run-incomplete",     # timeout, annulation, part sans fin : inexploitable (124/130/70)
    "transport-lost",     # connexion perdue, résultat non authentifié
    "block-missing",      # le canon ne porte pas le bloc `prevalidation` (#1770)
    "tooling-missing",    # le dépôt candidat n'a pas le plan ni le lanceur (#2794)
    "queued",             # aucun créneau heavy dans le délai : « en file » (#7161)
)

#: #11603 : âge au-delà duquel une carte est dite périmée par son âge, seuil du
#: plan (`scripts/test-plan.py`, `MAX_AGE_H`) pour les plans qui ne portent pas
#: déjà le drapeau `stale`.
CARD_STALE_HOURS = 48.0

#: #4071 — tests qu'un guest d'offload ne peut pas exécuter, par profil
#: (`ameesh` pour la suite du projet), avec leur raison nommée.
#:
#: Liste **déclarative** : un module exact par entrée, jamais un motif de nom.
#: Le guest n'est pas le poste : ni son HOME/UID (unités systemd, chemins
#: `/run/user/…`), ni ses canaux Unix courts, ni l'histoire du dépôt (un
#: snapshot n'a pas de parent), ni la recette libpq du poste. Ces modules
#: restent dans la **suite complète** (CI, `main`, paquets) ; seule la
#: sélection envoyée au guest les retire (`filter_guest_plan`), et le rapport
#: les nomme (`excluded`, `excluded_failed`) pour qu'un échec de test exclu ne
#: se lise jamais comme un rouge réel (§3). Les huit entrées sont celles
#: observées au run réel #4044 du 27/10 (hôte agents-3, 2 486 tests, 91
#: échecs) ; une entrée nouvelle se justifie par un run réel, pas par un nom.
GUEST_EXCLUSIONS: dict[str, dict[str, str]] = {
    "ameesh": {
        "test_503_agent_host":
            "hôte : unités systemd, HOME/UID et chemins du poste",
        "test_3114_host_wide_drain":
            "hôte : drain d'hôte (doubles de test_503)",
        "test_l93_device_state":
            "hôte : canaux Unix courts sous XDG_RUNTIME_DIR du poste",
        "test_l112_host_gate":
            "hôte : porte d'hôte par socket Unix",
        "test_approve":
            "guest (#4044) : dossier d'état privé et journal du poste (2 échecs)",
        "test_653_db_connections":
            "guest (#4044) : recette socket DSN libpq du poste (1 échec)",
        "test_l161f_plan":
            "guest (#4044) : plan L161f dans le snapshot (1 échec)",
        "test_1323_actif":
            "guest (#4044) : point d'entrée deploy/mise-a-jour (1 échec)",
        "test_5947_preflight_cli_n_moins_1":
            "guest : instantané sans histoire (offload), les tags de release "
            "ne voyagent pas ; le banc N-1 se joue localement et au paquet (#7985)",
    },
}

#: #7985 : les sauts qui disent qu'un contrat n'a pas été joué, désignés par
#: module et préfixe de test. Un contrat peut sauter pour une raison
#: d'environnement (psql, PG < 16, root, appareil absent…) : ce saut reste
#: consigné mais ne rend pas la preuve non concluante (canon §3, revue
#: #44935). Seul le banc N-1, lui, saute parce que le contrat n'a pas été
#: joué ; ses classes sont nommées ici.
DESIGNATED_SKIPS: dict[str, tuple[str, ...]] = {
    "test_5947_preflight_cli_n_moins_1": (
        "tests.test_5947_preflight_cli_n_moins_1.PreflightCliPrecedentTest",
        "tests.test_5947_preflight_cli_n_moins_1.IncidentRejoueTest",
    ),
}


def _designated_skip(module: str, tests) -> bool:
    """#7985 : ce module de contrat a-t-il sauté un test désigné ?"""
    prefixes = DESIGNATED_SKIPS.get(str(module))
    if not prefixes:
        return False
    return any(str(name).startswith(prefixes) for name in (tests or ()))


#: #7988 — un même test rouge en prévalidation invitée sur au moins
#: `RECURRENT_LOTS` lots distincts (celui-ci compris), dans la fenêtre
#: `RECURRENT_WINDOW_S`, ne dit rien du lot : il dépend de l'hôte invité ou de
#: la cible. Il est classé « environnement », non concluant (§3), et ouvre un
#: lot de cause. Seul le nom exact du test compte, jamais un motif, et
#: seulement entre lots du même projet et dépôt ; les porteurs de paquet ne
#: comptent pas (ils portent le code de leurs unités).
RECURRENT_LOTS = 2
#: la fenêtre de lecture des rouges des autres lots (48 h, comme la carte)
RECURRENT_WINDOW_S = 48 * 3600


def recurrent_failures(rows, lot: int, *, ignored=()) -> dict[str, list[int]]:
    """#7988 : `{test: [lots]}` des tests rouges sur d'autres lots que `lot`.

    `rows` : les rapports non verts récents (`work_item_id`, `report`) ;
    `ignored` : les lots écartés par l'appelant (autre projet ou dépôt,
    porteurs de paquet). Les lots rendus sont distincts et triés ; le lot
    courant n'y figure jamais."""
    excluded = {int(lot)} | {int(c) for c in ignored}
    seen: dict[str, set[int]] = {}
    for row in rows or ():
        try:
            other = int(row.get("work_item_id"))
        except (TypeError, ValueError, AttributeError):
            continue
        if other <= 0 or other in excluded:
            continue
        report = row.get("report")
        if isinstance(report, str):
            try:
                report = json.loads(report)
            except ValueError:
                continue
        if not isinstance(report, dict):
            continue
        for name in report.get("failed") or ():
            seen.setdefault(str(name), set()).add(other)
    return {name: sorted(lots) for name, lots in seen.items()}


class PrevalidationError(Exception):
    """Un refus nommé : la prévalidation s'arrête, elle ne suppose rien.

    `cause` appartient à [`CAUSES`] ; ce refus n'écrit ni jalon ni verdict.
    """

    def __init__(self, cause: str, why: str = ""):
        super().__init__("%s: %s" % (cause, why) if why else cause)
        self.cause = cause
        self.why = why


def load_parameters(repo: str, commit: str, project: str, *,
                    deadline: Deadline | None = None):
    """Lit le canon relu (#1616) et rend `(document, bloc prevalidation)`.

    Le consommateur explicite refuse un bloc absent, cause `block-missing` :
    aucune sélection, aucun hôte et aucun délai ne se supposent. L'accroche
    automatique du gel ne l'appelle pas tant que la règle n'est pas adoptée.
    Le lecteur `mechanics` est importé ici pour rester nommément refusable.
    Avec ``deadline`` (#2665), les lectures git du canon ne prennent que le
    temps qui reste ; une échéance épuisée est ``run-incomplete``, jamais un
    ``block-missing`` trompeur.
    """
    try:
        from . import mechanics
    except ImportError as exc:  # lecteur absent : refus nommé, jamais de repli
        raise PrevalidationError("block-missing",
                                 "mechanics reader absent: %s" % exc) from exc
    if deadline is not None and deadline.expired():
        raise PrevalidationError(
            "run-incomplete", "budget de prévalidation épuisé avant la lecture du canon")
    try:
        document = mechanics.load(repo, commit, project, deadline=deadline)
    except mechanics.MechanicsError:
        if deadline is not None and deadline.expired():
            raise PrevalidationError(
                "run-incomplete",
                "budget de prévalidation épuisé pendant la lecture du canon") from None
        raise
    if document.prevalidation is None:
        raise PrevalidationError("block-missing",
                                 "%s has no prevalidation block" % document.source)
    return document, document.prevalidation
#: sort du run selon le code de sortie de `ameesh offload run --fallback none`
RUN_OUTCOMES = {0: "green", 1: "run-red", 75: "no-vm", 124: "run-incomplete",
                130: "run-incomplete", 70: "run-incomplete", 255: "transport-lost"}
#: marqueurs écrits par le script distant
SECONDS_MARK = "ameesh-prevalidation-seconds="
PART_MARK = "ameesh-prevalidation-part="
_SECONDS_RE = re.compile(r"^%s(\d+)\s*$" % re.escape(SECONDS_MARK), re.M)
_PART_RE = re.compile(r"^%s([A-Za-z0-9_.:-]+)\s*$" % re.escape(PART_MARK), re.M)
#: #4039 : un échec d'environnement, pas de code — une fixture de classe ou
#: de module (`setUpClass (tests.x.C)`, `setUpModule (tests.x)`…) ou la base
#: injoignable de `tests/support.py`. Seul un échec de corps de test est rouge.
_FIXTURE_RE = re.compile(r"^(setUp|tearDown)(Class|Module) \(")
_ENVIRONMENT_RE = re.compile(r"Postgres injoignable")
#: notes du client offload quand la porte de l'hôte refuse ou arrête un run
#: (drain, retour, prises fermées, éligibilité non prouvable, drain en
#: attente) : avant le départ du job (`refused on …`) comme pendant son cours
#: (`stopped on …`, dont le bail invité perdu, job annulé).
#: Un refus de porte n'est pas une VM absente (#2298, #8553).
_GATE_STOP_RE = re.compile(
    r"^ameesh offload: (?:stopped on|refused on) .*: host "
    r"(?:stopped|draining|returning|lost|idle-drained|claims closed"
    r"|eligibility unavailable|drain pending|lease lost)\b",
    re.M)


def _same_commit(a: str | None, b: str | None) -> bool:
    """Deux identifiants qui nomment le même commit (préfixe admis)."""
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a and b) and (a == b or a.startswith(b) or b.startswith(a))


def _missing(problem: str) -> bool:
    text = (problem or "").lower()
    return ("absent" in text or "missing" in text or "introuvable" in text
            or "illisible" in text or "unreadable" in text or "no map" in text)


def _stale_card(card: dict | None, problem: str) -> bool:
    """La carte est-elle périmée par son âge (#11603) ?

    Un motif d'usage (« chemin non classé », « outillage SQL modifié ») décrit
    une carte fraîche qui ne couvre pas le diff : ce n'est pas une carte
    périmée, la sélection est seulement non sûre."""
    card = card or {}
    if card.get("stale") is True:
        return True
    age = card.get("age_h")
    if isinstance(age, (int, float)) and not isinstance(age, bool) \
            and age > CARD_STALE_HOURS:
        return True
    text = (problem or "").lower()
    return any(marker in text for marker in ("vieille", "périmée", "perimee",
                                             "older than"))


def part_label(part: dict) -> str:
    """L'étiquette d'une part : celle du marqueur écrit par le script distant."""
    return "%s:%s" % (part.get("driver"), part.get("part"))


def _fin_label(part: str, fins_par_part: dict) -> str:
    """Une part sans fin verte, avec le statut observé (diagnostic du refus)."""
    return "%s (%s)" % (part, fins_par_part.get(part) or "sans fin")


def test_module(name: str) -> str:
    """Le module de test d'un nom unittest, ou "" si le nom n'en porte pas.

    `tests.test_503_agent_host.AgentHostTest.test_x` et
    `setUpClass (tests.test_503_agent_host.AgentHostTest)` désignent tous deux
    le module `test_503_agent_host` ; c'est ce grain que la liste #4071
    déclare. Aucun rapprochement par sous-chaîne : le nom doit commencer par
    `tests.` et son deuxième champ est le module."""
    text = str(name or "").strip()
    for prefix in ("setUpClass (", "tearDownClass (",
                   "setUpModule (", "tearDownModule ("):
        if text.startswith(prefix) and text.endswith(")"):
            text = text[len(prefix):-1]
            break
    fields = text.split(".")
    return fields[1] if len(fields) >= 2 and fields[0] == "tests" else ""


@dataclass(frozen=True)
class Selection:
    """La sélection à exécuter, ou les causes de son refus (`ok` faux).

    `parts` ne porte que des listes de modules explicites : une part sans
    liste serait « le reste de la suite », que la prévalidation ne court
    jamais."""

    head: str
    base: str = ""
    card_commit: str = ""
    modules: tuple[str, ...] = ()
    parts: tuple[dict, ...] = ()
    causes: tuple[str, ...] = ()
    why: str = ""
    plan_path: str = ""
    #: #3800 : repli contractuel quand la sélection n'a pas pu être prouvée ;
    #: porte la cause d'origine et les modules de contrat réellement joués.
    fallback: dict | None = None
    #: #7985 : modules du contrat (toujours.txt) de la sélection. Un saut
    #: désigné (banc N-1) n'est pas un test joué : la preuve le dit non
    #: concluant (canon §3), jamais vert. Les sauts d'environnement d'un
    #: contrat restent consignés sans bloquer (revue #44935).
    contracts: tuple[str, ...] = ()
    #: #4071 : modules retirés du plan parce que le guest ne peut pas les
    #: exécuter, avec leur raison nommée. Ils restent dans la suite complète.
    excluded: tuple[dict, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.causes

    def proof(self, *, lot: int, host: str, run: dict, flow: dict | None = None,
              head_after: str = "", tree: dict | None = None,
              recurrent: dict | None = None) -> dict:
        """Le rapport de prévalidation, sans effet de verdict.

        `run` : `{"outcome", "exit", "seconds"}` ; `flow` : le flux lu
        (`modules`, `tests`, `fins_par_part`). `head_after` : la tête relue
        après le run (locale et/ou publiée) ; si elle diffère du SHA validé, le
        rapport est invalidé (`head-moved`). `tree` : ce qui a été vérifié et ce
        qui est parti (tête observée, identité du snapshot envoyé, chemin du
        plan), recopié dans le rapport. `recurrent` (#7988) : `{test: [lots]}`
        des tests vus rouges sur d'autres lots (`recurrent_failures`) ; un échec
        qui y figure atteint `RECURRENT_LOTS` lots distincts et compte comme un
        échec d'environnement (`environment_recurrent`).

        La preuve est **exhaustive** : chaque part attendue doit avoir sa fin
        verte — seul `succes` est vert ; `echec` est rouge, tout autre statut
        (interrompu, inconnu, vide) est incomplet —, chaque module attendu doit
        avoir été exécuté (hors modules déclarés exclus du guest, #4071), et les
        modules du rapport sont ceux réellement vus — jamais ceux du plan (une
        preuve ne s'invente pas)."""
        flow = flow or {}
        causes = list(self.causes)
        if head_after and not _same_commit(head_after, self.head):
            causes.append("head-moved")
        executed = tuple(sorted(str(m) for m in (flow.get("modules") or ())))
        fins_par_part = flow.get("fins_par_part") or {}
        planned_parts = tuple(sorted(part_label(p) for p in self.parts))
        #: #4071 : le module exclu du guest est déclaré par la liste, pas par
        #: un motif de nom. Un échec dont le module est exclu est non concluant
        #: (§3) : il ne peint pas la part en rouge, et le rapport le range à
        #: part (`excluded_failed`).
        excluded = tuple(dict(item) for item in self.excluded
                         if isinstance(item, dict))
        excluded_names = {str(item.get("module")) for item in excluded}
        all_failed = [str(t) for t in (flow.get("failed") or ())]
        excluded_failed = [name for name in all_failed
                           if test_module(name) in excluded_names]
        failed = [name for name in all_failed
                  if test_module(name) not in excluded_names]
        # une part rouge et une part sans fin verte ne disent pas la même chose :
        # la première a tourné et échoué, la seconde n'a pas rendu son verdict.
        # Un statut inconnu n'est jamais vert (#1770, P1 cx1).
        red: list[str] = []
        for part in planned_parts:
            if fins_par_part.get(part) != "echec":
                continue
            named = [str(t) for t in
                     ((flow.get("failed_by_part") or {}).get(part) or ())]
            if named and all(test_module(t) in excluded_names for t in named):
                continue
            red.append(part)
        if red and all_failed and not failed and "failed_by_part" not in flow \
                and all(test_module(t) in excluded_names for t in all_failed):
            # flux ancien, sans `failed_by_part` : tous les échecs observés
            # sont exclus ; aucune preuve réelle ne reste. Avec `failed_by_part`,
            # une part rouge sans test exclu nommé reste rouge (crash, import).
            red = []
        unfinished = [p for p in planned_parts
                      if fins_par_part.get(p) not in ("succes", "echec")]
        missing_modules = [m for m in self.modules
                           if m not in set(executed) and m not in excluded_names]
        #: #7985 : seuls les sauts désignés (banc N-1) disent que le contrat
        #: n'a pas été joué ; les sauts d'environnement d'un contrat restent
        #: consignés sans rendre la preuve non concluante (revue #44935).
        skipped_tests = flow.get("skipped_tests") or {}
        skipped_contracts = [
            m for m in self.contracts
            if m not in excluded_names
            and _designated_skip(m, skipped_tests.get(m) or ())]
        detail: list[str] = []
        if self.fallback:
            #: #3800 : la preuve dit toujours que la sélection n'était pas
            #: prouvée — un vert de contrat ne se lit pas comme un vert de
            #: sélection. #3954 : quand le repli porte aussi les contrats
            #: transverses et les tests changés du lot, il le dit.
            origin = [str(c) for c in (self.fallback.get("causes") or ())
                      if str(c)]
            cause = ", ".join(origin) or str(self.fallback.get("cause") or "incertaine")
            joues = ("contrats et tests du lot"
                     if self.fallback.get("transverse")
                     or self.fallback.get("changed_tests")
                     or self.fallback.get("own_impacted")
                     or self.fallback.get("importers") else "contrats seuls")
            line = ("sélection incertaine (%s) : %s (%d module(s))"
                    % (cause, joues, len(self.modules)))
            #: #7823 : la part du lot se lit à part — ses tests, et les
            #: importateurs statiques de ses fichiers retenus dans le budget.
            own = len(self.fallback.get("changed_tests") or ())
            own_impacted = len(self.fallback.get("own_impacted") or ())
            importers = len(self.fallback.get("importers") or ())
            dropped = int(self.fallback.get("importers_dropped") or 0)
            #: #10084 : les témoins directs (tests qui nomment une fonction
            #: changée), et ceux que leur budget n'a pas laissé jouer : à jouer
            #: par l'auteur avant le paquet.
            witnesses = len(self.fallback.get("witnesses") or ())
            left = [item for item in (self.fallback.get("witnesses_skipped") or ())
                    if isinstance(item, dict)]
            if own or own_impacted or importers or dropped or witnesses or left:
                line += ("; lot : %d test(s) changé(s), %d lecteur(s) du diff "
                         "propre, %d témoin(s), %d importateur(s)%s"
                         % (own, own_impacted, witnesses, importers,
                            " (%d au-delà du budget)" % dropped if dropped else ""))
            if left:
                line += ("; témoins non joués (budget), à jouer avant le "
                         "paquet : %s%s"
                         % (", ".join("%s (%s s)" % (item.get("module"),
                                                    item.get("seconds"))
                                      for item in left[:4]),
                            " (+%d)" % (len(left) - 4) if len(left) > 4 else ""))
            detail.append(line)
        if excluded:
            detail.append(
                "%d module(s) exclu(s) du guest : %s%s"
                % (len(excluded),
                   ", ".join("%s (%s)" % (item["module"], item["reason"])
                             for item in excluded[:4]),
                   " (+%d)" % (len(excluded) - 4) if len(excluded) > 4 else ""))
        if excluded_failed:
            detail.append(
                "tests en échec dans un module exclu du guest (non concluant) : "
                "%s%s" % (", ".join(excluded_failed[:6]),
                          " (+%d)" % (len(excluded_failed) - 6)
                          if len(excluded_failed) > 6 else ""))
        outcome = run.get("outcome") or ""
        #: #4039 : seuls les échecs réels (non exclus du guest) comptent pour
        #: la qualification d'environnement ; un échec d'un module exclu ne
        #: doit ni empêcher un run purement environnemental d'être non
        #: concluant, ni verdir une part rouge anonyme. Une part rouge n'est
        #: expliquée que par ses **propres** échecs nommés d'environnement :
        #: une part sans test nommé (crash, import) reste rouge.
        environment = set(str(t) for t in (flow.get("environment") or ())) & set(failed)
        #: #7988 : le même test rouge sur d'autres lots distincts est de
        #: l'environnement, comme une fixture : la part qu'il peint n'est
        #: expliquée que si tous ses échecs nommés le sont.
        others = {str(k): sorted({int(x) for x in v if int(x) != int(lot)})
                  for k, v in (recurrent or {}).items()}
        repeated = [t for t in failed
                    if len(others.get(t) or ()) + 1 >= RECURRENT_LOTS]
        environment |= set(repeated)
        explained = True
        for part in red:
            named = [str(t) for t in
                     ((flow.get("failed_by_part") or {}).get(part) or ())]
            named = [t for t in named if test_module(t) not in excluded_names]
            if not named or any(t not in environment for t in named):
                explained = False
                break
        environment_only = (bool(failed) and all(t in environment for t in failed)
                            and explained)
        if causes:
            outcome = "refused"
        elif environment_only and (outcome == "run-red"
                                   or (outcome == "green" and red)):
            outcome = "run-incomplete"
            causes.append("run-incomplete")
            if repeated:
                detail.append(_repeated_line(repeated, others))
            detail.append("échecs d'environnement seuls (%d) : %s%s"
                          % (len(failed), ", ".join(failed[:4]),
                             " (+%d)" % (len(failed) - 4)
                             if len(failed) > 4 else ""))
        elif outcome in ("green", "run-red"):
            if red or failed:
                outcome = "run-red"
                causes.append("run-red")
                if repeated:
                    detail.append(_repeated_line(repeated, others))
                if red:
                    detail.append("parts rouges: %s" % ", ".join(red[:4]))
                if failed:
                    detail.append("tests en échec: %s%s"
                                  % (", ".join(failed[:6]),
                                     " (+%d)" % (len(failed) - 6)
                                     if len(failed) > 6 else ""))
            elif outcome == "run-red" and not all_failed:
                # un code de sortie rouge sans test nommé n'est pas un échec
                # exclu : rien ne prouve que la part est verte.
                outcome = "run-red"
                causes.append("run-red")
                detail.append("run rouge sans test en échec nommé")
            elif unfinished:
                outcome = "run-incomplete"
                causes.append("run-incomplete")
                detail.append("parts sans fin verte: %s"
                              % ", ".join(_fin_label(p, fins_par_part)
                                          for p in unfinished[:4]))
            elif missing_modules:
                outcome = "run-incomplete"
                causes.append("run-incomplete")
                detail.append("modules planifiés non exécutés: %s"
                              % ", ".join(sorted(missing_modules)[:4]))
            elif skipped_contracts:
                outcome = "run-incomplete"
                causes.append("run-incomplete")
                detail.append("contrats sautés (sauts désignés, non concluants, "
                              "canon §3) : %s%s"
                              % (", ".join(skipped_contracts[:4]),
                                 " (+%d)" % (len(skipped_contracts) - 4)
                                 if len(skipped_contracts) > 4 else ""))
            else:
                # un run `run-red` dont tous les échecs sont ceux de modules
                # exclus du guest n'a plus de rouge réel : il est vert.
                outcome = "green"
        elif outcome == "run-incomplete" and red and failed and not explained:
            #: #7823 : une part finie en échec avant l'échéance est un rouge
            #: réel (seul `echec` d'une part terminée compte, jamais une part
            #: coupée) ; le budget épuisé ensuite ne l'efface pas.
            outcome = "run-red"
            causes.append("run-red")
            detail.append("parts rouges avant l'échéance (run incomplet): %s"
                          % ", ".join(red[:4]))
            detail.append("tests en échec: %s%s"
                          % (", ".join(failed[:6]),
                             " (+%d)" % (len(failed) - 6)
                             if len(failed) > 6 else ""))
        else:
            causes.append(outcome)
        unique: list[str] = []
        for cause in causes:
            if cause not in unique:
                unique.append(cause)
        if "run-incomplete" in unique and len(planned_parts) > 1:
            #: #10084 : dire ce qui a été joué — une part du lot finie verte
            #: avant l'échéance se lit en tête, avant les modules muets.
            detail.insert(0, _played_line(self.parts, fins_par_part))
        #: #10091 : un repli publie deux verdicts séparés — le lot (témoins
        #: directs et voisins) et les contrats. Le verdict du lot reste lisible
        #: quand le budget coupe les contrats ; un rouge du lot, même nommé
        #: avant la fin de sa part, n'est jamais effacé par le run incomplet.
        verdicts = None
        if self.fallback:
            #: #10091 (B cx2) : `gate-preempted` est une indisponibilité
            #: d'infrastructure, pas un refus de la preuve. Un échec nommé du
            #: lot reste rouge même si la porte a arrêté le run ensuite ; seul,
            #: `gate-preempted` laisse la preuve non concluante.
            refused = [c for c in unique
                       if c not in ("run-incomplete", "run-red",
                                    "gate-preempted")]
            verdicts = _fallback_verdicts(
                self, executed=set(executed), fins_par_part=fins_par_part,
                red=red, failed=failed, environment=environment,
                failed_by_part=(flow.get("failed_by_part") or {}),
                excluded_names=excluded_names, refused=refused,
                skipped_contracts=skipped_contracts, outcome=outcome)
            #: #10091 : un rouge **nommé** avant la fin de sa part est un
            #: résultat, pas une indisponibilité. Le run reste incomplet pour
            #: les contrats, mais l'issue globale est rouge : le gel et la
            #: porte du paquet lisent le même fait que le verdict du lot.
            if any(v.get("state") == "red" for v in verdicts.values()) \
                    and outcome != "run-red":
                outcome = "run-red"
                if "run-red" not in unique:
                    unique.append("run-red")
                detail.append("rouge nommé avant l'échéance (run incomplet)")
        report = {
            "schema": REPORT_SCHEMA,
            "lot": int(lot), "sha": self.head, "base": self.base,
            "card": self.card_commit,
            # les modules EXÉCUTÉS seulement : le plan ne remplit jamais la preuve
            "modules": list(executed),
            "planned": list(self.modules),
            "missing": sorted(missing_modules),
            "skipped_contracts": skipped_contracts,
            "parts": list(flow.get("parts") or ()),
            "planned_parts": list(planned_parts),
            "tests": flow.get("tests"),
            "host": host, "outcome": outcome,
            "exit": run.get("exit"), "seconds": run.get("seconds"),
            "failed": failed,
            "excluded": list(excluded),
            "excluded_failed": excluded_failed,
            "causes": unique, "ok": not unique, "detail": detail,
        }
        if repeated:
            report["environment_recurrent"] = [
                {"test": t, "lots": others.get(t) or []} for t in repeated]
        if self.fallback:
            report["selection"] = "contract"
            report["fallback"] = dict(self.fallback)
        if verdicts is not None:
            report["verdicts"] = verdicts
        if tree is not None:
            report["tree"] = tree
        return report


#: #10091 : les deux preuves d'un repli contractuel. « lot » couvre les tests
#: changés, les témoins directs (#10084) et les voisins d'import (importateurs,
#: #7823/#8046), joués avant les contrats ; « contrats » couvre les contrats
#: déclarés, le filet historique et les contrats transverses. Un lot vert garde
#: sa valeur quand le budget épuisé coupe les contrats : `meets_canon` garde
#: son exigence complète et la CI du paquet reste la preuve des contrats.
VERDICT_LOT = "lot"
VERDICT_CONTRACTS = "contracts"
VERDICT_KINDS = (VERDICT_LOT, VERDICT_CONTRACTS)


def _verdict_parts(selection: Selection) -> dict[str, list[dict]]:
    """#10091 : les parts du repli, rangées sous la preuve qu'elles portent.

    Le plan de ``contract_fallback`` marque chaque part (`verdict`) ; un plan
    de repli antérieur ne porte pas la marque et se range par les listes du
    bloc ``fallback`` (tests changés, témoins, importateurs), jamais par son
    étiquette. Une part sans liste de modules n'existe pas (`selection` la
    refuse) ; une part sans marque ni module du lot est un contrat, le repli
    n'ayant qu'un lot et des contrats."""
    fallback = selection.fallback or {}
    own: set[str] = set()
    for key in ("changed_tests", "own_impacted", "witnesses", "importers"):
        own |= {str(name) for name in (fallback.get(key) or ())}
    groups: dict[str, list[dict]] = {kind: [] for kind in VERDICT_KINDS}
    for part in selection.parts:
        modules = {str(name) for name in (part.get("modules") or ())}
        mark = str(part.get("verdict") or "")
        if mark in groups:
            groups[mark].append(part)
        elif modules and modules <= own:
            groups[VERDICT_LOT].append(part)
        else:
            groups[VERDICT_CONTRACTS].append(part)
    return groups


def _verdict_state(kind: str, parts: Sequence[dict], *,
                   executed, fins_par_part: dict, red, failed, environment,
                   failed_by_part: dict, excluded_names, refused,
                   skipped_contracts, outcome: str,
                   declared: Sequence[str] = ()) -> dict:
    """#10091 : l'état d'une preuve du repli, concluant vert ou rouge.

    Vert : chaque part de la preuve a sa fin ``succes``, chaque module attendu
    a été exécuté, et aucun test de la preuve n'a échoué hors environnement.
    Rouge : un test de la preuve a réellement échoué — nommé hors environnement
    et hors module exclu du guest (canon §3) —, y compris avant la fin de sa
    part : un rouge ne se perd pas dans une part coupée. Non concluant
    autrement (part sans fin, module muet, contrat sauté, part finie en échec
    sans test nommé) : le budget ou l'infrastructure n'est pas un vert.

    #10091 (B cx2) : `declared` porte les contrats déclarés par la sélection.
    Un contrat promu dans la part du lot (test changé, témoin ou importateur)
    reste un contrat : son échec ou son absence ne peut donc pas laisser la
    preuve des contrats verte."""
    planned: list[str] = []
    for name in declared:
        text = str(name)
        if text not in planned and text not in excluded_names:
            planned.append(text)
    for part in parts:
        for name in part.get("modules") or ():
            text = str(name)
            if text not in planned and text not in excluded_names:
                planned.append(text)
    labels = [part_label(part) for part in parts]
    planned_set = set(planned)
    played = [name for name in planned if name in executed]
    missing = [name for name in planned if name not in executed]
    failed_here = [str(t) for t in failed
                   if test_module(str(t)) in planned_set]
    real = [t for t in failed_here if t not in environment]
    #: #10091 : une part `echec` n'est rouge que si un de ses échecs nommés
    #: n'est pas d'environnement ; sans échec nommé, seul un run terminé
    #: (sortie rouge) la qualifie — une part coupée ne dit rien (canon §3).
    red_parts: list[str] = []
    for label in labels:
        if label not in red:
            continue
        named = [str(t) for t in (failed_by_part.get(label) or ())
                 if test_module(str(t)) not in excluded_names]
        if any(t not in environment for t in named):
            red_parts.append(label)
        elif not named and outcome == "run-red":
            red_parts.append(label)
    skipped = [name for name in skipped_contracts if name in planned_set]
    state = "incomplete"
    why = ""
    if refused:
        why = "rapport refusé : %s" % ", ".join(str(c) for c in refused[:2])
    elif not parts or not planned:
        why = ("aucun témoin ni voisin du lot dans le plan"
               if kind == VERDICT_LOT else "aucun contrat dans le plan")
    elif real or red_parts:
        state = "red"
        named = real or [t for t in failed_here]
        if named:
            why = ("tests en échec: %s%s"
                   % (", ".join(named[:4]),
                      " (+%d)" % (len(named) - 4) if len(named) > 4 else ""))
        else:
            why = "parts rouges: " + ", ".join(red_parts[:4])
    elif failed_here and all(t in environment for t in failed_here):
        why = ("échecs d'environnement seuls: %s%s"
               % (", ".join(failed_here[:4]),
                  " (+%d)" % (len(failed_here) - 4)
                  if len(failed_here) > 4 else ""))
    elif missing:
        why = ("modules non exécutés: %s%s"
               % (", ".join(missing[:4]),
                  " (+%d)" % (len(missing) - 4) if len(missing) > 4 else ""))
    elif any(fins_par_part.get(label) not in ("succes",) for label in labels):
        why = ("parts sans fin verte: %s"
               % ", ".join("%s (%s)" % (label, fins_par_part.get(label)
                                         or "sans fin")
                           for label in labels
                           if fins_par_part.get(label) != "succes"))
    elif skipped:
        why = ("contrats sautés (non concluants): %s"
               % ", ".join(skipped[:4]))
    elif outcome not in ("green", "run-red", "run-incomplete"):
        why = "run %s" % (outcome or "sans issue")
    else:
        #: #10091 : le run peut rester incomplet à cause d'une **autre**
        #: preuve ; une preuve dont toutes les parts ont fini verte et dont
        #: tous les modules ont tourné est concluante pour elle-même.
        state = "green"
    return {"state": state, "conclusive": state in ("green", "red"),
            "modules": planned, "played": played, "missing": missing,
            "parts": labels, "failed": failed_here, "why": why}


def _fallback_verdicts(selection: Selection, *, executed, fins_par_part,
                       red, failed, environment, failed_by_part,
                       excluded_names, refused, skipped_contracts,
                       outcome) -> dict:
    """#10091 : les deux verdicts du repli, calculés sur le même flux."""
    groups = _verdict_parts(selection)
    return {kind: _verdict_state(
                kind, groups[kind], executed=executed,
                fins_par_part=fins_par_part, red=red, failed=failed,
                environment=environment, failed_by_part=failed_by_part,
                excluded_names=excluded_names, refused=refused,
                skipped_contracts=skipped_contracts, outcome=outcome,
                declared=(selection.contracts
                          if kind == VERDICT_CONTRACTS else ()))
            for kind in VERDICT_KINDS}


def _played_line(parts: Sequence[dict], fins_par_part: dict) -> str:
    """#10084 : l'état de chaque part d'un run incomplet, dans l'ordre joué."""
    shown = []
    for part in parts:
        label = part_label(part)
        name = str(part.get("label") or "").strip()
        shown.append("%s%s (%d module(s)) : %s"
                     % (label, " " + name if name else "",
                        len(part.get("modules") or ()),
                        fins_par_part.get(label) or "sans fin"))
    return "joué : " + ", ".join(shown)


def _repeated_line(repeated: Sequence[str], others: dict) -> str:
    """#7988 : la ligne du rapport qui nomme les tests rouges ailleurs."""
    shown = ["%s (aussi %s)" % (t, ", ".join("#%d" % n for n in others.get(t) or ()))
             for t in repeated[:4]]
    return ("environnement : même test rouge sur %d lots distincts ou plus "
            "(#7988, non concluant) : %s%s"
            % (RECURRENT_LOTS, ", ".join(shown),
               " (+%d)" % (len(repeated) - 4) if len(repeated) > 4 else ""))


def plan_text(path: str) -> str:
    """Le contenu du plan, lu une fois : c'est ce texte qui est prouvé.

    Le même texte est parsé et embarqué dans l'arbre envoyé (`--snapshot`) :
    un plan modifié entre la lecture et le run ne peut donc pas faire exécuter
    autre chose que ce qui a été validé."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError("plan illisible (%s): %s" % (path, exc)) from None


def parse_plan(text: str, path: str = "") -> dict:
    """Le plan L161f depuis son texte (jamais deviné, jamais relu du disque)."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError("plan illisible (%s): %s" % (path or "contenu", exc)) from None
    if not isinstance(data, dict):
        raise ValueError("plan %s : objet attendu" % (path or "contenu"))
    return data


def read_plan(path: str) -> dict:
    """Le plan écrit par `scripts/test-plan.py plan --out` (jamais deviné)."""
    return parse_plan(plan_text(path), path)


def planned_modules(plan: dict) -> tuple[str, ...]:
    """Les modules que les parts du plan exécuteront, sans doublon.

    Le plan L161f (`scripts/test-plan.py`) porte les listes dans
    `parts.<pilote>[].modules` ; `selection.modules` n'est qu'un **compte**
    (`selected`, `impacted`, `contract` aussi). La sélection se lit donc dans
    ses parts : lire le compte comme une liste faisait échouer la commande sur
    un vrai plan (`TypeError`), défaut trouvé par la preuve réelle (#1770)."""
    modules: list[str] = []
    seen: set[str] = set()
    for _driver, listed in sorted((plan.get("parts") or {}).items()):
        for part in listed or ():
            for name in (part.get("modules") if isinstance(part, dict) else None) or ():
                text = str(name)
                if text not in seen:
                    seen.add(text)
                    modules.append(text)
    return tuple(modules)


def guest_excluded(profile: str) -> tuple[dict, ...]:
    """#4071 : les modules que ce profil de guest ne peut pas exécuter.

    Rend `(module, raison)` dans l'ordre alphabétique. Un profil inconnu n'a
    aucune exclusion : la liste est propre à un profil d'offload, pas une
    règle générale qui retirerait des tests du guest de tous les projets."""
    listed = GUEST_EXCLUSIONS.get(str(profile or "").strip(), {})
    return tuple({"module": name, "reason": reason}
                 for name, reason in sorted(listed.items()))


def filter_guest_plan(plan: dict, excluded: Sequence[dict]
                      ) -> tuple[dict, tuple[dict, ...]]:
    """#4071 : retire du plan les modules exclus du guest, et dit lesquels.

    Le plan envoyé au guest est celui qui est filtré : ses parts, ses classes,
    sa liste de contrats et le bloc `fallback` sont recalculés, et les comptes
    de `selection` suivent (le plan L161f ne porte que des comptes). Rend
    `(plan, appliqués)` ; `appliqués` ne contient que les modules réellement
    présents (un module déclaré mais absent n'a rien retiré). Le plan d'entrée
    n'est pas modifié."""
    if not isinstance(plan, dict) or not excluded:
        return plan, ()
    names = {str(item.get("module")) for item in excluded
             if isinstance(item, dict) and item.get("module")}
    if not names:
        return plan, ()

    def kept(values) -> list[str]:
        return [str(value) for value in (values or ())
                if str(value) not in names]

    removed: set[str] = set()
    raw_parts = plan.get("parts")
    parts: dict[str, list[dict]] = {}
    if isinstance(raw_parts, dict):
        for driver, listed in raw_parts.items():
            kept_parts: list[dict] = []
            for part in listed or ():
                if not isinstance(part, dict) \
                        or not isinstance(part.get("modules"), (list, tuple)):
                    # plan malformé : ne pas le réparer en silence, `selection`
                    # le refusera ; on ne retire que ce qu'on sait lire.
                    kept_parts.append(part)
                    continue
                before = [str(name) for name in part["modules"]]
                modules = [name for name in before if name not in names]
                removed |= {name for name in before if name in names}
                if not modules:
                    continue
                folio = dict(part)
                folio["modules"] = modules
                kept_parts.append(folio)
            if kept_parts:
                parts[str(driver)] = kept_parts

    raw_contract = plan.get("contract")
    if isinstance(raw_contract, (list, tuple)):
        removed |= {str(name) for name in raw_contract if str(name) in names}
    fallback = plan.get("fallback") if isinstance(plan.get("fallback"), dict) else None
    if fallback and isinstance(fallback.get("modules"), (list, tuple)):
        removed |= {str(name) for name in fallback["modules"]
                    if str(name) in names}
    if not removed:
        return plan, ()
    applied = tuple(dict(item) for item in excluded
                    if isinstance(item, dict) and str(item.get("module")) in removed)

    new = dict(plan)
    if isinstance(raw_parts, dict):
        new["parts"] = parts
    raw_classes = plan.get("classes")
    if isinstance(raw_classes, dict):
        new["classes"] = {str(name): value
                          for name, value in raw_classes.items()
                          if str(name) not in names}
    if isinstance(raw_contract, (list, tuple)):
        new["contract"] = kept(raw_contract)
    if fallback:
        folio = dict(fallback)
        for key in ("modules", "contracts", "transverse", "changed_tests",
                    "own_impacted"):
            if isinstance(fallback.get(key), (list, tuple)):
                folio[key] = kept(fallback.get(key))
        folio["excluded"] = [dict(item) for item in applied]
        new["fallback"] = folio
    raw_selection = plan.get("selection")
    if isinstance(raw_selection, dict):
        selection_block = dict(raw_selection)
        modules = planned_modules(new)
        classes = new.get("classes") if isinstance(new.get("classes"), dict) else {}
        selection_block.update(
            selected=len(modules), modules=len(modules),
            impacted=sum(1 for name in modules
                         if isinstance(classes.get(name), (list, tuple))
                         and classes[name]
                         and str(classes[name][0]) in ("P0", "P1")),
            contract=len(new.get("contract") or ()))
        new["selection"] = selection_block
    new["guest_excluded"] = [dict(item) for item in applied]
    return new, applied


def selection(plan: dict, *, head: str, base: str = "", plan_path: str = "",
              excluded: Sequence[dict] = ()) -> Selection:
    """La sélection d'un plan pour la tête `head`, ou les causes du refus.

    `excluded` (#4071) porte les modules que le guest ne peut pas exécuter :
    ils ne sont pas exigés dans la preuve et leurs échecs éventuels sont dits
    non concluants. Le plan lui-même est filtré par `validate` avant l'envoi ;
    ce paramètre sert à la preuve et aux appelants qui jugent un plan brut.

    Un plan insuffisant est un **résultat**, pas une exception : le gel sera
    refusé avec la cause nommée."""
    causes: list[str] = []
    why: list[str] = []
    if not isinstance(plan, dict):
        return Selection(head=head, base=base, plan_path=plan_path,
                         causes=("selection-unsafe",), why="plan illisible")
    got = str(plan.get("head") or "")
    if not _same_commit(got, head):
        causes.append("head-moved")
        why.append("plan %s != tête %s" % (got[:12] or "—", head[:12] or "—"))
    fallback = plan.get("fallback") if isinstance(plan.get("fallback"), dict) else None
    card = plan.get("map") if isinstance(plan.get("map"), dict) else None
    card_commit = str((card or {}).get("commit") or "")
    sel = plan.get("selection") if isinstance(plan.get("selection"), dict) else {}
    modules = planned_modules(plan)
    mode = str(sel.get("mode") or "")
    if fallback is None:
        foundation = [str(p) for p in (plan.get("foundation") or ()) if p]
        if foundation:
            #: #10570 : un changement de socle impose la suite complète quelle
            #: que soit la carte ; la cause dite en premier est celle-là, pas
            #: une carte périmée qui l'accompagne.
            causes.append("foundation-changed")
            why.append("socle de test modifié: %s" % foundation[0])
        if not card or not card.get("used"):
            problem = str((card or {}).get("problem") or "carte absente")
            if _missing(problem):
                causes.append("card-missing")
            elif _stale_card(card, problem):
                causes.append("card-stale")
            else:
                #: #11603 : une carte fraîche qui ne couvre pas le diff est une
                #: sélection non sûre, jamais une carte périmée.
                causes.append("selection-unsafe")
            why.append(problem)
        elif card.get("stale"):
            #: #3450 : une carte périmée juge encore le diff propre d'un lot en CI,
            #: mais la prévalidation au gel exige une carte fraîche (elle prouve la
            #: tête avant le gel) ; le refus reste nommé, pas une indisponibilité
            #: silencieuse.
            causes.append("card-stale")
            why.append("carte de mesure périmée (%s h)" % card.get("age_h", "?"))
        if mode == "full":
            causes.append("selection-full")
            why.append(str(sel.get("why") or "repli sur la suite complète"))
        elif mode != "impacted":
            causes.append("selection-unsafe")
            why.append("mode de sélection %r" % (mode or "absent",))
        if not plan.get("sure"):
            causes.append("selection-unsafe")
            unsure = list(plan.get("unsure") or ())
            why.append("sélection non sûre: %s" % (unsure[0] if unsure else "raison absente"))
        if not plan.get("phase2_safe"):
            causes.append("selection-unsafe")
            why.append("phase 2 non sûre: %s" % (plan.get("phase2_why") or "raison absente"))
    elif mode != "contract":
        #: #3800 : un plan de repli contractuel se déclare ; il ne se fait pas
        #: passer pour une sélection impactée complète.
        causes.append("selection-unsafe")
        why.append("mode de repli %r" % (mode or "absent",))
    if not modules:
        causes.append("selection-unsafe")
        why.append("aucun module sélectionné")
    candidates = plan.get("contract")
    contract = tuple(str(m) for m in (candidates or ()))
    if contract and not set(contract) <= set(modules):
        causes.append("selection-unsafe")
        why.append("contrats absents de la sélection: %s"
                   % ", ".join(sorted(set(contract) - set(modules))[:3]))
    parts: list[dict] = []
    for driver, listed in sorted((plan.get("parts") or {}).items()):
        for part in listed or ():
            label = part.get("part") if isinstance(part, dict) else "?"
            listed_modules = part.get("modules") if isinstance(part, dict) else None
            if not isinstance(listed_modules, (list, tuple)) or not listed_modules:
                causes.append("selection-unsafe")
                why.append("part %s %s sans liste de modules" % (driver, label))
                continue
            entry = {"driver": str(driver), "part": part.get("part"),
                     "of": part.get("of"), "label": part.get("label") or "",
                     "modules": tuple(str(m) for m in listed_modules),
                     "estimate_s": part.get("estimate_s")}
            #: #10091 : le plan de repli marque la preuve que porte la part
            #: (« lot » ou « contrats ») ; le rapport la relit, jamais une
            #: étiquette de présentation.
            if str(part.get("verdict") or ""):
                entry["verdict"] = str(part["verdict"])
            parts.append(entry)
    announced = sel.get("selected")
    if isinstance(announced, int) and not isinstance(announced, bool) \
            and announced != len(modules):
        causes.append("selection-unsafe")
        why.append("plan incohérent: %d module(s) annoncés, %d dans les parts"
                   % (announced, len(modules)))
    unique: list[str] = []
    for cause in causes:
        if cause not in unique:
            unique.append(cause)
    return Selection(head=head, base=base, card_commit=card_commit,
                     modules=modules, parts=tuple(parts),
                     causes=tuple(unique), why=" ; ".join(why), plan_path=plan_path,
                     fallback=fallback, contracts=contract,
                     excluded=tuple(dict(item) for item in excluded
                                    if isinstance(item, dict)))


def host_allowed(host: str, *, local: str | None = None, deny: Sequence[str] = (),
                 declared: Sequence[str] = ()) -> tuple[bool, str]:
    """L'hôte est-il une VM d'agents (jamais le poste local non déclaré) ?

    `local` : nom de l'hôte courant ; `deny` : motifs d'hôtes interdits
    (configuration, `AMEESH_PREVALIDATION_DENY`) ; `declared` : les hôtes du
    bloc canon. Un hôte local **déclaré au canon** est une VM d'agents (le
    mesh) et reste admis : décision pilote du 19/10 (#2644) pour que les
    accroches puissent tourner depuis `ameesh-agents-1` ; un poste non déclaré
    reste refusé. Une chaîne vide est refusée : sans hôte, l'offload
    retomberait localement."""
    name = (host or "").strip()
    if not name:
        return False, "no-vm"
    bare = name.rsplit("@", 1)[-1].split(":", 1)[0].strip().lower()
    if not bare:
        return False, "no-vm"
    allowed_local = {str(item).rsplit("@", 1)[-1].split(":", 1)[0].strip().lower()
                     for item in (declared or ())}
    here = (local if local is not None else (os.uname().nodename or "")).strip().lower()
    if here and (bare == here or here.startswith(bare + ".") or bare.startswith(here + ".")) \
            and bare not in allowed_local:
        return False, "no-vm"
    for pattern in deny:
        motif = (pattern or "").strip().lower()
        if motif and (motif == bare or motif in bare):
            return False, "no-vm"
    return True, ""


def remote_script(plan_path: str, parts: Sequence[dict],
                  python: str = "", parts_script: str = "") -> str:
    """Le script exécuté sur la VM : chaque part, son flux, puis la durée.

    Chaque part est lancée séparément, sa sortie verbeuse est écartée (seul le
    flux JSONL revient, plus le marqueur de part) ; le code de sortie est
    conservé sans interrompre les autres parts. La carte (durées) n'est pas
    embarquée : les parts portent déjà leurs modules et `test-parts.py` se
    replie sur `tests/parts/durees.json`.

    `parts_script` vient du bloc canon (`parts_script`) : un projet qui n'a pas
    `scripts/test-parts.py` nomme le sien ; absent, `DEFAULT_PARTS_SCRIPT`
    s'applique.

    L'interpréteur vient du profil d'offload du guest quand il en pose un :
    `AMEESH_TEST_VENV` est le contrat L159b du profil de projet (le venv en
    cache porte les dépendances du projet et la base jetable), donc les parts
    tournent avec `$AMEESH_TEST_VENV/bin/python3` ; sans lui, `python3` du
    système. Le paramètre `python` force un interpréteur (tests)."""
    lanceur = _q(str(parts_script or DEFAULT_PARTS_SCRIPT))
    lignes = ["ec=0", "debut=$(date +%s)", "flux=$(mktemp -d)"]
    if python:
        runner = _q(str(python))
    else:
        lignes += ['py="${AMEESH_TEST_VENV:+$AMEESH_TEST_VENV/bin/python3}"',
                   '[ -n "$py" ] || py=python3']
        runner = '"$py"'
    for index, part in enumerate(parts, 1):
        driver = _q(str(part.get("driver")))
        numero = _q(str(part.get("part")))
        fichier = '"$flux/part-%d.jsonl"' % index
        lignes.append('echo "%s%s"' % (PART_MARK, part_label(part)))
        lignes.append("%s %s run --plan %s --part %s --driver %s"
                      " --flow %s >/dev/null 2>&1 || ec=$?"
                      % (runner, lanceur, _q(plan_path), numero, driver, fichier))
        lignes.append("cat %s 2>/dev/null || true" % fichier)
    lignes += ["fin=$(date +%s)", 'echo "%s$((fin-debut))"' % SECONDS_MARK,
               "rm -rf \"$flux\"", "exit $ec"]
    return "\n".join(lignes)


# --------------------------------------------------------------------------
# la liaison tête / arbre / plan : ce qui part sur la VM est ce qui est prouvé
# --------------------------------------------------------------------------

def resolved_head(root: str, *, runner=subprocess.run) -> str:
    """Le HEAD résolu du dépôt `root` (`""` si git ne peut pas le lire)."""
    proc = runner(["git", "-C", root, "rev-parse", "HEAD"],
                  capture_output=True, text=True)
    if getattr(proc, "returncode", 1):
        return ""
    return (getattr(proc, "stdout", "") or "").strip()


def head_state(root: str, head: str, *,
               runner=subprocess.run) -> tuple[bool, str, str]:
    """La tête de `root` est-elle le `head` annoncé ?

    Rend `(ok, cause, tête observée)`. L'arbre de travail n'a plus à être
    propre : ce n'est pas lui qui part (voir `pinned_snapshot`), seule la tête
    est vérifiée avant et après le run."""
    got = resolved_head(root, runner=runner)
    if not got:
        return False, "dépôt illisible (git rev-parse HEAD dans %s)" % root, ""
    if not _same_commit(got, head):
        return False, ("arbre à %s, tête annoncée %s"
                       % (got[:12], (head or "—")[:12])), got
    return True, "", got


def pinned_snapshot(root: str, head: str, plan_rel: str, plan: str, *,
                    deadline: Deadline | None = None) -> str:
    """L'identité exacte de ce qui part sur la VM : `head` + le plan relu.

    `offload.snapshot()` photographie l'arbre de travail — fichiers non suivis
    compris, et flags `assume-unchanged`/`skip-worktree` remis puis relus
    (`offload.py`) — donc `git status` ne prouve pas ce qui part. Le geste ne
    photographie plus : il **construit** l'arbre voulu (arbre du SHA candidat
    plus le plan tel qu'il vient d'être lu), le fige par son identité et la
    passe à l'offload (`--snapshot`) : le contenu exécuté ne dépend plus de
    l'état local, et le rapport peut nommer l'identité envoyée.

    Un échec de construction est un refus `selection-unsafe` : `head-moved`
    reste réservé à la tête qui a réellement bougé (`head_state`). Une
    échéance épuisée est `run-incomplete` : c'est une indisponibilité, pas un
    contenu faux (#2665)."""
    try:
        # `offload` lit une échéance monotone absolute, pas l'objet Deadline
        bound = None if deadline is None else time.monotonic() + deadline.remaining()
        return offload.snapshot_with(root, head, {plan_rel: plan}, deadline=bound)
    except offload.SnapshotTimeout as exc:
        raise PrevalidationError(
            "run-incomplete", "arbre du SHA non construit dans le budget: %s" % exc) \
            from None
    except offload.OffloadError as exc:
        raise PrevalidationError("selection-unsafe",
                                 "arbre du SHA + plan non constructible: %s" % exc) from None


def _tree_entries(root: str, head: str, paths: Sequence[str], *,
                  runner=subprocess.run) -> list[tuple[str, str, str]]:
    """Les entrées `(mode, type, chemin)` de `paths` dans l'arbre `head`.

    `ls-tree -z` rend les chemins bruts, sans guillemets ; une lecture
    impossible ou une sortie inattendue refuse (`selection-unsafe`) plutôt que
    de supposer un chemin sûr."""
    if not paths:
        return []
    proc = runner(["git", "-C", root, *NO_REPLACE, "--literal-pathspecs", "ls-tree", "-z",
                   head, "--", *paths], capture_output=True, text=True)
    if getattr(proc, "returncode", 1):
        raise PrevalidationError("selection-unsafe",
                                 "chemin du plan invérifiable au SHA candidat")
    entries: list[tuple[str, str, str]] = []
    for raw in (getattr(proc, "stdout", "") or "").split("\0"):
        if not raw:
            continue
        meta, sep, path = raw.partition("\t")
        fields = meta.split()
        if not sep or len(fields) != 3:
            raise PrevalidationError("selection-unsafe",
                                     "sortie ls-tree illisible pour le chemin du plan")
        entries.append((fields[0], fields[1], path))
    return entries


def remote_plan_path(plan_path: str, root: str, *, head: str = "",
                     runner=subprocess.run) -> str:
    """Le chemin du plan tel qu'il existe dans l'arbre envoyé à la VM.

    Le plan est un artefact relatif au dépôt, hors des chemins du SHA candidat :
    il ne doit remplacer aucun fichier de ce SHA, ni tomber sous un parent qui
    y est un fichier — ce second cas est le conflit D/F que `update-index`
    refuserait plus tard, nommé ici (`plan-path-conflict`) avant toute
    construction. Les chemins hors du dépôt ou ignorés refusent aussi
    (`selection-unsafe`)."""
    absolute = os.path.abspath(plan_path)
    relative = os.path.relpath(absolute, os.path.abspath(root))
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        raise PrevalidationError("selection-unsafe",
                                 "plan hors de l'arbre envoyé à la VM: %s" % plan_path)
    remote = relative.replace(os.sep, "/")
    if head:
        if _tree_entries(root, head, [remote], runner=runner):
            raise PrevalidationError("selection-unsafe",
                                     "le plan remplacerait un chemin du SHA candidat: %s" % remote)
        parts = remote.split("/")
        parents = ["/".join(parts[:cut]) for cut in range(1, len(parts))]
        for _mode, kind, path in _tree_entries(root, head, parents, runner=runner):
            # Plusieurs pathspecs peuvent faire développer un arbre par Git :
            # ses autres enfants ne sont pas des parents du plan.
            if path in parents and kind != "tree":
                qualifie = {"blob": "un fichier",
                            "commit": "un sous-module"}.get(kind, "un objet " + kind)
                raise PrevalidationError(
                    "plan-path-conflict",
                    "le plan %s tombe sous %s, %s au SHA candidat"
                    " (conflit fichier/répertoire)" % (remote, path, qualifie))
    proc = runner(["git", "-C", root, "check-ignore", "-q", "--", remote],
                  capture_output=True, text=True)
    if getattr(proc, "returncode", 1) == 0:
        raise PrevalidationError("selection-unsafe",
                                 "plan ignoré par git, non transporté: %s" % remote)
    return remote


def _q(value: str) -> str:
    return shlex.quote(value)


def offload_argv(host: str, command: str, *, timeout: int | None = None,
                 wait_timeout: int | None = None, snapshot: str = "",
                 profile: str = "",
                 executable: str = "ameesh",
                 ready_file: str = "",
                 prepare_file: str = "",
                 prepare_timeout: int = 0) -> list[str]:
    """L'appel d'offload, toujours `--fallback none` : pas de repli local.

    `--snapshot` fige le contenu envoyé (arbre construit du SHA + plan) ; sans
    lui, l'offload photographierait l'arbre de travail. `profile` choisit le
    profil du guest L159b (dépendances et base du projet) ; absent, le profil
    par défaut de l'hôte s'applique. `--wait-timeout` borne l'attente locale du
    client (slot, transport, push), `--timeout` le job distant à partir de son
    slot (#2665). `ready_file` (#11540) fait écrire au client ce fichier au
    `start` du guest : l'attente du créneau n'entre pas dans la borne murale
    de l'appelant. `prepare_file` / `prepare_timeout` (#11555) font écrire un
    fichier au `prepare` du guest et donnent à la préparation (checkout, cache
    de dépendances, hook before) sa propre borne d'attente, hors borne de la
    série."""
    argv = [executable, "offload", "run", "--host", host]
    if profile:
        argv += ["--profile", str(profile)]
    argv += ["--fallback", "none"]
    if timeout:
        argv += ["--timeout", str(int(timeout))]
    if wait_timeout:
        argv += ["--wait-timeout", str(int(wait_timeout))]
    if snapshot:
        argv += ["--snapshot", str(snapshot)]
    if ready_file:
        argv += ["--ready-file", str(ready_file)]
    if prepare_file:
        argv += ["--prepare-file", str(prepare_file)]
    if prepare_timeout:
        argv += ["--prepare-timeout", str(int(prepare_timeout))]
    return argv + ["--", "bash", "-lc", command]


def classify(exit_code: int, output: str = "") -> str:
    """Le sort du run depuis le code de sortie de l'offload (contrat L159b).

    Le code 75 couvre l'absence d'hôte, le refus/arrêt du job **et** la
    connexion perdue : les notes de l'offload les distinguent. Un job refusé
    **avant son départ** (`refused on … host stopped|draining`) ou arrêté par
    la porte de l'hôte (drain, `stopped on … host stopped|draining`) est une
    `gate-preempted`, jamais un `no-vm` : la VM existe, c'est l'hôte qui a
    refusé ou préempté le run (#2298, #4008)."""
    code = int(exit_code)
    output = output or ""
    if code == 75 and "lost the connection" in output:
        return "transport-lost"
    if code == 75 and _GATE_STOP_RE.search(output):
        return "gate-preempted"
    return RUN_OUTCOMES.get(code, "run-incomplete")


def parse_flow(text: str) -> dict:
    """Le flux `ameesh-test-event/1` lu dans la sortie distante.

    Rend les modules réellement exécutés (événements `test`), le nombre de
    tests, les tests en échec (nom complet, pour le refus nommé), les statuts
    de fin par part et les parts vues. Un part sans événement `fin` reste
    visible : c'est un run incomplet, jamais un vert. #7985 : les tests
    sautés sont nommés par module (`skipped_tests`) ; la preuve ne retient
    que les sauts désignés (`DESIGNATED_SKIPS`), un saut d'environnement
    restant consigné sans bloquer (revues #44933, #44935)."""
    modules: set = set()
    skipped_tests: dict[str, list[str]] = {}
    failed: list[str] = []
    environment_hits: set = set()
    body_hits: set = set()
    failed_by_part: dict[str, list[str]] = {}
    parts: list[str] = []
    fins: list[str] = []
    fins_par_part: dict = {}
    tests = 0
    courant = ""
    for ligne in (text or "").splitlines():
        ligne = ligne.strip()
        marque = _PART_RE.match(ligne)
        if marque:
            courant = marque.group(1)
            if courant not in parts:
                parts.append(courant)
            continue
        if not ligne.startswith("{"):
            continue
        try:
            event = json.loads(ligne)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("schema") != FLOW_SCHEMA:
            continue
        kind = event.get("type")
        part = courant or str(event.get("part") or "")
        if kind == "test":
            tests += 1
            module = str(event.get("module") or "")
            if module:
                modules.add(module)
                if str(event.get("statut") or "") == "saute" \
                        and event.get("test"):
                    nom = str(event["test"])
                    skipped_tests.setdefault(module, []).append(nom)
            if str(event.get("statut") or "") in ("echec", "erreur",
                                                  "succes_inattendu") \
                    and event.get("test"):
                nom = str(event["test"])
                if nom not in failed:
                    failed.append(nom)
                # chaque occurrence compte : un même nom en environnement dans
                # une part et en assertion dans une autre reste un rouge
                if _FIXTURE_RE.match(nom) \
                        or _ENVIRONMENT_RE.search(str(event.get("extrait") or "")):
                    environment_hits.add(nom)
                else:
                    body_hits.add(nom)
                if part:
                    failed_by_part.setdefault(part, []).append(nom)
        elif kind == "fin":
            statut = str(event.get("statut") or "")
            fins.append(statut)
            if part:
                fins_par_part[part] = statut
                if part not in parts:
                    parts.append(part)
    #: les noms dont **toutes** les occurrences en échec sont d'environnement
    environment = tuple(nom for nom in failed
                        if nom in environment_hits and nom not in body_hits)
    return {"modules": tuple(sorted(modules)), "failed": tuple(failed), "tests": tests,
            "environment": environment,
            "skipped_tests": {module: tuple(names)
                              for module, names in skipped_tests.items()},
            "parts": tuple(parts), "fins": tuple(fins), "fins_par_part": fins_par_part,
            "failed_by_part": {part: tuple(names)
                               for part, names in failed_by_part.items()}}


def parse_seconds(text: str) -> float | None:
    """La durée distante écrite par le script, en secondes (None si absente)."""
    found = _SECONDS_RE.search(text or "")
    return float(found.group(1)) if found else None


def _as_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def _offload_incomplete(host: str, started: float, output: str, why: str) -> dict:
    """Un run que le budget local a interrompu : indisponible, jamais vert."""
    return {"outcome": "run-incomplete", "exit": 124, "host": host,
            "flow": parse_flow(output),
            "seconds": round(time.monotonic() - started, 1), "reason": why}


def run_offload(host: str, command: str, *, timeout: int | None = None,
                snapshot: str = "", profile: str = "", cwd: str | None = None,
                env: dict | None = None,
                runner=subprocess.run, executable: str = "ameesh",
                deadline: Deadline | None = None) -> dict:
    """Exécute la sélection sur la VM et rend `{outcome, exit, seconds, host, flow}`.

    Aucun repli : un transport perdu n'est jamais rejoué ici (la suite peut
    tourner encore sur la VM). La durée distante est lue dans la sortie, la
    durée murale sert de repli. `profile` est le profil d'offload du guest
    (dépendances et base du projet).

    Avec `deadline` (#2665/N cx2), le **geste local** est borné : le client
    reçoit un `--wait-timeout` qui annule son job (slot, transport, push du
    snapshot) et rend un résultat avant le garde-fou local. Ce garde-fou tue
    le client en dernier recours ; la perte de session fait annuler le job par
    le shell invité. Un dépassement est `run-incomplete` (124), jamais un
    vert."""
    started = time.monotonic()
    wait = None if deadline is None else deadline.remaining()
    if wait is not None and wait <= 0:
        return _offload_incomplete(host, started, "",
                                   "budget de prévalidation épuisé avant l'offload")
    remote_timeout = int(timeout or 0)
    wait_timeout = 0
    local_timeout = None
    if wait is not None:
        remote_timeout = max(1, int(min(remote_timeout or wait, wait)))
        wait_timeout = max(1, int(wait - min(OFFLOAD_LOCAL_GRACE_S, wait / 2.0)))
        local_timeout = wait + OFFLOAD_LOCAL_GRACE_S
    argv = offload_argv(host, command, timeout=remote_timeout or None,
                        wait_timeout=wait_timeout or None, snapshot=snapshot,
                        profile=profile, executable=executable)
    local = {} if local_timeout is None else {"timeout": local_timeout}
    try:
        proc = runner(argv, cwd=cwd, env=env, capture_output=True, text=True,
                      **local)
    except subprocess.TimeoutExpired as exc:
        output = "\n".join((_as_text(exc.stdout), _as_text(exc.stderr)))
        return _offload_incomplete(
            host, started, output,
            "attente locale de l'offload dépassée; session fermée, job annulé côté VM")
    # Les flux ont des lignes indépendantes, même sans saut final sur stdout.
    output = "\n".join((getattr(proc, "stdout", "") or "",
                        getattr(proc, "stderr", "") or ""))
    result = {"outcome": classify(proc.returncode, output), "exit": int(proc.returncode),
              "host": host, "flow": parse_flow(output)}
    result["seconds"] = parse_seconds(output)
    if result["seconds"] is None:
        result["seconds"] = round(time.monotonic() - started, 1)
    return result


# --------------------------------------------------------------------------
# la sélection doit rester dans ce que le canon déclare (#1770)
# --------------------------------------------------------------------------

def contract_modules(paths, repo: str = "", *, head: str = "",
                     runner=subprocess.run) -> tuple[tuple[str, ...], str]:
    """Les modules que les fichiers de contrat déclarés exigent, dans l'ordre.

    Même forme que `tests/parts/toujours.txt` (un module par ligne, sa raison
    après `#`, lignes vides et commentaires entiers ignorés). Un fichier
    déclaré illisible rend la cause : le canon déclare une garantie qu'on ne
    peut pas relire, donc rien ne se prouve. Avec `head`, la lecture porte sur
    les objets Git de ce commit, jamais sur les modifications locales."""
    modules: list[str] = []
    for path in paths or ():
        full = os.path.join(repo, str(path)) if repo else str(path)
        if head:
            # `cat-file blob` : contenu brut d'un fichier, un répertoire refuse
            # (`show` listerait l'arbre et en ferait des modules)
            proc = runner(["git", "-C", repo or ".", *NO_REPLACE, "cat-file", "blob",
                           "%s:%s" % (head, path)],
                          capture_output=True, text=True)
            if getattr(proc, "returncode", 1):
                return (), "contrat déclaré illisible au SHA candidat: %s" % path
            text = getattr(proc, "stdout", "") or ""
        else:
            try:
                with open(full, "r", encoding="utf-8") as fh:
                    text = fh.read()
            except OSError as exc:
                return (), "contrat déclaré illisible: %s (%s)" % (path, exc)
        for line in text.splitlines():
            name = line.split("#", 1)[0].strip()
            if name and name not in modules:
                modules.append(name)
    return tuple(modules), ""


def meets_canon(plan: dict, params, repo: str = "", *, head: str = "",
                runner=subprocess.run,
                excluded: Sequence[dict] = (),
                contract_policy="configured", project: str = "ameesh",
                canon_repo: str = "", canon_commit: str = "",
                deadline=None) -> tuple[bool, str]:
    """La sélection du plan tient-elle exactement dans le canon ?

    Le canon déclare les classes retenues et les fichiers de contrat ; le plan
    porte la classe de chaque module (`classes`) et la liste des contrats qu'il
    a retenus. La sélection doit être exactement `classes déclarées ∪ contrats`
    du plan, **et** les contrats ne se déclarent pas tout seuls :

    - tout module listé par un fichier de contrat déclaré doit être exécuté ;
    - le plan ne peut pas compter comme contrat un module absent de ces
      fichiers (un contrat inventé n'est pas une garantie du canon).

    `excluded` (#4071) retire de cette exigence les modules que le guest ne
    peut pas exécuter : ils restent dans la suite complète, pas dans la
    sélection envoyée. Sans classes lisibles, rien ne se prouve : refus.

    #6186 : la politique de contrat du projet est lue là où le projet l'a
    déclarée — le canon exact qui a fourni son bloc (`canon_repo`,
    `canon_commit`), sinon le canon configuré, avec `project`. Aucun nom de
    projet ni chemin d'un autre projet n'est supposé par le moteur. L'arbre
    candidat fournit son inventaire dans le plan (`contract_plan.inventory`),
    pour un projet dont les tests ne sont pas des `tests/test_*.py`.
    """
    classes = plan.get("classes") if isinstance(plan, dict) else None
    if not isinstance(classes, dict) or not classes:
        return False, "plan sans classes : la sélection ne se prouve pas"
    declared = tuple(getattr(params, "classes", ()) or ())
    if not declared:
        return False, "canon sans classes déclarées"
    skipped = {str(item.get("module")) for item in excluded
               if isinstance(item, dict) and item.get("module")}
    required, problem = contract_modules(getattr(params, "contracts", ()) or (), repo,
                                        head=head, runner=runner)
    if problem:
        return False, problem
    from . import contract_plan
    if contract_policy != "configured":
        policy = contract_policy
    elif canon_repo and canon_commit:
        try:
            policy = contract_plan.policy_from_canon(
                canon_repo, canon_commit, project, deadline=deadline)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return False, "contract policy unreadable: " + str(exc)
    else:
        policy = contract_plan.configured_policy(project)
    shared = plan.get("contract_plan")
    if policy is not None and (not isinstance(shared, dict) or not shared.get("active")):
        return False, "active contract policy missing from plan"
    if shared is not None:
        try:
            contract_plan.consume(shared)
            if shared.get("commit") != head:
                return False, "contract plan candidate differs"
            if shared.get("active"):
                if policy is None:
                    return False, "contract plan policy unavailable"
                inventory = shared.get("inventory")
                if not inventory:
                    # N-1 block without the candidate universe: ameesh's
                    # historical layout is the only readable convention.
                    inventory = contract_plan.git(
                        repo, "ls-tree", "-r", "--name-only", head, "--", "tests",
                        deadline=deadline).splitlines()
                    inventory = [p[6:-3] for p in inventory
                                 if re.fullmatch(r"tests/test[^/]*\.py", p)]
                verified = contract_plan.build(
                    repo, head, shared["base"], inventory, required, (), policy,
                    deadline=deadline)
                if (shared.get("registry_digest") != verified["registry_digest"]
                        or shared["contracts"] != verified["contracts"]):
                    return False, "contract plan registry or contracts differ"
                if bool(shared.get("full_suite_required")) \
                        != bool(verified["full_suite_required"]):
                    # A plan that under-declares the conservative fallback is
                    # replayed as a full-suite selection, never read as green.
                    return False, "contract plan fallback differs"
                required = tuple(verified["contracts"])
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
            return False, "contract plan unreadable: " + str(exc)
    required = tuple(name for name in required if name not in skipped)
    contract = {str(m) for m in (plan.get("contract") or ())} - skipped
    chosen = set(planned_modules(plan)) - skipped
    if required:
        absent = sorted(set(required) - chosen)
        if absent:
            return False, "contrats déclarés absents de la sélection: %s" % ", ".join(absent[:3])
        invented = sorted(contract - set(required))
        if invented:
            return False, ("contrats hors des fichiers déclarés: %s"
                           % ", ".join(invented[:3]))
    expected = {str(m) for m, entry in classes.items()
                if isinstance(entry, (list, tuple)) and entry
                and str(entry[0]) in declared}
    expected |= contract
    expected -= skipped
    missing = sorted(expected - chosen)
    extra = sorted(chosen - expected)
    if missing:
        return False, "modules attendus absents de la sélection: %s" % ", ".join(missing[:3])
    if extra:
        return False, "modules hors des classes déclarées: %s" % ", ".join(extra[:3])
    return True, ""


def published_head(ref: str, *, repo: str = ".", remote: str = "origin",
                   runner=subprocess.run) -> str:
    """La tête d'une référence **publiée** : ce que porte le distant.

    Un ref local ne prouve pas la publication ; une lecture impossible refuse
    (`head-moved`) plutôt que de valider un résultat sur une tête incertaine."""
    proc = runner(["git", "-C", repo, "ls-remote", remote, ref],
                  capture_output=True, text=True)
    if getattr(proc, "returncode", 1) != 0:
        raise PrevalidationError("head-moved", "tête publiée illisible: %s" % ref)
    for ligne in (getattr(proc, "stdout", "") or "").splitlines():
        champs = ligne.split()
        if len(champs) == 2 and champs[1] in (ref, "refs/heads/" + ref):
            return champs[0]
    raise PrevalidationError("head-moved", "référence publiée introuvable: %s" % ref)


def _bounded_runner(runner, deadline: Deadline | None):
    """Un runner git qui ne dépasse jamais l'échéance du passage (#2665).

    Chaque appel reçoit le temps qui reste ; un dépassement est une
    indisponibilité `run-incomplete`, jamais un refus de sélection.
    """
    if deadline is None:
        return runner

    def call(*args, **kwargs):
        left = deadline.remaining()
        if left <= 0:
            raise PrevalidationError(
                "run-incomplete", "budget de prévalidation épuisé avant git")
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = left
        try:
            return runner(*args, **kwargs)
        except subprocess.TimeoutExpired:
            raise PrevalidationError(
                "run-incomplete", "budget de prévalidation épuisé pendant git") from None

    return call


def validate(*, lot: int, plan_path: str, head: str, host: str, params,
             base: str = "", repo: str = "", published_ref: str = "",
             profile: str = "", remote: str = "origin", local: str | None = None,
             cwd: str | None = None, env: dict | None = None,
             runner=subprocess.run, git_runner=subprocess.run,
             snapshotter=None, executable: str = "ameesh",
             contract_policy="configured", project: str = "ameesh",
             canon_repo: str = "", canon_commit: str = "",
             deadline: Deadline | None = None,
             recurrent: dict | None = None) -> dict:
    """Le geste complet : contrôles du canon, exécution distante, rapport.

    Refuse avant tout run un hôte hors du canon, un contrat déclaré introuvable
    ou une sélection élargie ; aucun repli local, aucune écriture de jalon. Le
    rapport rendu n'est pas un verdict (#1617, #1756).

    `profile` (#4071) nomme le profil d'offload du guest. Ses exclusions
    déclarées (`GUEST_EXCLUSIONS`) retirent du plan **envoyé** les modules que
    le guest ne peut pas exécuter ; la suite complète n'est jamais filtrée.

    Avec `deadline` (#2665/N cx2), le geste ne commence aucune étape après
    l'échéance et `run_offload` borne l'attente locale du client (slot,
    transport, push) ; une échéance épuisée est `run-incomplete`, jamais un
    vert. `recurrent` (#7988) : les tests rouges d'autres lots, passés au
    rapport (`Selection.proof`)."""
    #: lot 0 : une composition de train, sans lot de paquet (rapport non
    #: persisté, cf. #2644) ; un identifiant négatif reste refusé.
    if not isinstance(lot, int) or isinstance(lot, bool) or lot < 0:
        raise PrevalidationError("selection-unsafe", "lot invalide: %r" % (lot,))
    name = (host or "").strip()
    declared = tuple(getattr(params, "hosts", ()) or ())
    if name not in declared:
        raise PrevalidationError(
            "no-vm",
            "hôte %r hors des hôtes déclarés au canon (hôtes admis : %s)"
            % (name, ", ".join(str(item) for item in declared) or "aucun"))
    allowed, why = host_allowed(name, local=local, declared=declared)
    if not allowed:
        raise PrevalidationError("no-vm", why)
    if deadline is not None and deadline.expired():
        raise PrevalidationError("run-incomplete",
                                 "budget de prévalidation épuisé avant le plan")
    # chaque git local (contrats, tête avant/après, chemin du plan) reçoit le
    # temps qui reste : un git bloqué ne dépasse plus le bail (#2665).
    git_runner = _bounded_runner(git_runner, deadline)
    # Les contrats et le contenu exécuté viennent du même SHA, jamais du disque.
    # `--repo` désigne le dépôt ; sans lui, le cwd.
    root = os.path.abspath(cwd or repo or os.getcwd())
    text = plan_text(plan_path)
    plan = parse_plan(text, plan_path)
    #: #4071 : le guest ne joue pas les modules que son profil déclare
    #: inexécutables ; le plan filtré est celui qui part (le même texte est
    #: parsé et embarqué), et le rapport nomme les retirés. La suite complète
    #: n'est jamais filtrée : elle garde ces modules.
    excluded = guest_excluded(profile)
    applied: tuple[dict, ...] = ()
    if excluded:
        plan, applied = filter_guest_plan(plan, excluded)
        if applied:
            text = json.dumps(plan, indent=1, ensure_ascii=False) + "\n"
    within, why = meets_canon(plan, params, root, head=head, runner=git_runner,
                              excluded=excluded, contract_policy=contract_policy,
                              project=project, canon_repo=canon_repo,
                              canon_commit=canon_commit, deadline=deadline)
    chosen = selection(plan, head=head, base=base, plan_path=plan_path,
                       excluded=applied)
    if not chosen.ok:
        raise PrevalidationError(chosen.causes[0], chosen.why)
    if not within:
        raise PrevalidationError("selection-unsafe", why)
    # la tête annoncée est celle de l'arbre ; ce qui part sur la VM n'est pas
    # l'arbre de travail mais l'arbre construit du SHA + le plan relu, figé ici
    ok_head, why_head, tree_head = head_state(root, head, runner=git_runner)
    if not ok_head:
        raise PrevalidationError("head-moved", why_head)
    if deadline is not None and deadline.expired():
        raise PrevalidationError("run-incomplete",
                                 "budget de prévalidation épuisé avant l'arbre du SHA")
    remote_plan = remote_plan_path(plan_path, root, head=head, runner=git_runner)
    if snapshotter is not None:
        pinned = snapshotter(root, head, remote_plan, text)
    else:
        pinned = pinned_snapshot(root, head, remote_plan, text, deadline=deadline)
    result = run_offload(name, remote_script(
        remote_plan, chosen.parts,
        parts_script=getattr(params, "parts_script", None) or ""),
        timeout=int(getattr(params, "timeout_seconds", 0) or 0),
        snapshot=pinned, profile=profile, cwd=root, env=env, runner=runner,
        executable=executable, deadline=deadline)
    # la tête est relue APRÈS le run : l'arbre local d'abord (a-t-il bougé
    # pendant l'exécution ?), la référence publiée ensuite si elle est nommée.
    # Une relecture impossible ne vaut pas « inchangée » : elle invalide.
    observed = resolved_head(root, runner=git_runner)
    after = "" if _same_commit(observed, head) else (observed or "illisible")
    if published_ref:
        remote_head = published_head(published_ref, repo=root, remote=remote,
                                     runner=git_runner)
        if not _same_commit(remote_head, head):
            after = remote_head
    # le rapport dit ce qui a été vérifié et ce qui est parti : l'arbre local
    # (tête observée), l'identité exacte du snapshot envoyé et le plan qu'il
    # porte ; la référence publiée seulement quand l'opérateur l'a nommée
    tree = {"head": tree_head, "snapshot": pinned, "plan": remote_plan}
    if published_ref:
        tree["published_ref"] = published_ref
    return chosen.proof(lot=lot, host=name, run=result, flow=result.get("flow"),
                        head_after=after, tree=tree, recurrent=recurrent)


def attest_report(report: dict, *, tree: str, scope: dict, lots: list,
                  results: dict, timestamp: str, links: list) -> dict:
    """Add F's envelope to the existing JSON report, retaining N-1 fields.

    Only the execution producer calls this: sealing detects corruption, and
    does not confer authority or replace a review/CI. No SQL format changes.
    """
    from . import test_attestation as evidence
    result = dict(report)
    result["attestation"] = evidence.seal({
        "schema": evidence.SCHEMA, "source_sha": report["sha"],
        "base_sha": report["base"], "tree": tree,
        "change_id": str(report["lot"]), "lots": lots, "scope": scope,
        "results": results, "timestamp": timestamp, "links": links,
        "patch_id": None,
    })
    return result


def reuse_report(report: dict | None, *, head: str, tree: str, scope: dict,
                 now, max_age_seconds=None) -> tuple[dict | None, tuple[str, ...]]:
    """N-1/malformed reports are misses; compare content, never ancestry.

    Preserve the original envelope/time and both SHAs on reuse: a regel
    cannot refresh the age of an execution that has not been repeated.
    """
    from . import test_attestation as evidence
    if not isinstance(report, dict) or "attestation" not in report:
        return None, ("attestation-absent",)
    if "tree" in report and not isinstance(report["tree"], dict):
        return None, ("report-tree-invalid",)
    try:
        verdict = evidence.reuse(report["attestation"], candidate_sha=head,
                                 tree=tree, scope=scope, now=now,
                                 max_age_seconds=max_age_seconds)
    except (evidence.AttestationError, TypeError, ValueError) as exc:
        return None, (getattr(exc, "cause", "attestation-invalid"),)
    if not verdict.reusable:
        return None, verdict.causes
    result = dict(report)
    result["sha"] = head
    if isinstance(result.get("tree"), dict):
        # N-1: observed candidate head, while snapshot keeps execution origin.
        result["tree"] = dict(result["tree"], head=head)
    result["reuse"] = {"source_sha": verdict.source_sha,
                       "candidate_sha": verdict.candidate_sha}
    return result, ()


def record(conn, report: dict) -> None:
    """Persiste le rapport APRÈS le run distant (0450), hors de toute transaction.

    Rien n'est écrit avant l'exécution : aucun verrou de base n'est tenu pendant
    que la VM exécute la sélection. Le rapport n'est pas un verdict (#1617,
    #1756) ; cette écriture n'active aucune règle."""
    from . import storage
    storage.of(conn).prevalidation.record(report)


# --------------------------------------------------------------------------
# la commande explicite : refus nommé, aucun jalon, accroche automatique inactive
# --------------------------------------------------------------------------

#: sous-commandes `ameesh work …` portées par ce module
COMMANDS = ("prevalidate",)


def add_parsers(work_sub, func) -> None:
    """`ameesh work prevalidate` : prévalidation explicite d'une tête candidate."""
    parser = work_sub.add_parser(
        "prevalidate", help="#1770 : exécuter la sélection du canon sur une VM avant un gel")
    parser.add_argument("lot", type=int)
    parser.add_argument("--sha", required=True, help="tête candidate exacte")
    parser.add_argument("--plan", default="",
                        help="plan L161f (scripts/test-plan.py) ; absent, le plan est "
                             "calculé sur la tête avec la carte du gel (#11601)")
    parser.add_argument("--host", default="",
                        help="VM agents (jamais le poste local) ; absent, "
                             "premier hôte déclaré au canon")
    parser.add_argument("--profile", default="",
                        help="profil d'offload du guest (dépendances et base du projet)")
    parser.add_argument("--base", default="")
    parser.add_argument("--repo", default="",
                        help="arbre du lot : contrats, tête vérifiée, plan embarqué")
    parser.add_argument("--canon-repo", default="",
                        help="dépôt du canon relu ; absent, un canon configuré "
                             "qui porte le commit exact")
    parser.add_argument("--canon-commit", default="", help="commit exact du canon relu")
    parser.add_argument("--project", default="",
                        help="projet du canon ; absent, l'application du lot")
    parser.add_argument("--published-ref", default="",
                        help="référence relue au distant après le run (invalide si elle bouge)")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=func)


def _command_project(cfg, db, args) -> str:
    """Projet de la commande : `--project`, sinon l'application du lot (#11783).

    Un lot d'un autre projet validé depuis un hôte dont le projet par défaut
    est ameesh lisait le bloc `ameesh` du canon (mauvais hôtes, mauvais plan) sans que
    personne ait passé `--project`. Le projet explicite reste prioritaire ;
    à défaut, l'application du lot, puis le projet de l'hôte, puis la
    convention historique `ameesh`."""
    explicit = str(getattr(args, "project", "") or "").strip()
    if explicit:
        return explicit
    app = ""
    if db is not None:
        from . import work
        item = work.get(db, int(args.lot))
        app = str((item or {}).get("app") or "").strip()
    return app or str(getattr(cfg, "project", "") or "").strip() or "ameesh"


def _canon_repository(cfg, args, commit: str) -> str:
    """Dépôt qui porte le commit exact du canon relu (#11851).

    `--canon-repo` explicite reste prioritaire. Sans lui, le commit exact est
    cherché dans les canons configurés (le canon par défaut d'abord), puis dans
    le `--repo` ou le répertoire courant quand ils portent ce dépôt (usage
    historique) ; le commit doit être complet, jamais un préfixe.
    """
    explicit = str(getattr(args, "canon_repo", "") or "").strip()
    if explicit:
        return explicit
    from . import canon
    candidates: list[str] = []
    if cfg is not None:
        for entry in canon.configured(cfg):
            path = str(getattr(entry, "path", "") or "").strip()
            if path and path not in candidates:
                candidates.append(path)
    for repo in (getattr(args, "repo", ""), "."):
        repo = str(repo or "").strip()
        if repo and repo not in candidates:
            candidates.append(repo)
    commit = str(commit or "").strip()
    for repo in candidates:
        try:
            if canon.git_commit(repo, commit) == commit:
                return repo
        except (canon.GitError, OSError):
            continue
    return str(getattr(args, "repo", "") or "").strip() or "."


def _prepare_plan(cfg, db, args, params, project: str = ""):
    """#11601 : le plan de la commande explicite, avec la carte du gel.

    Un plan écrit à la main par ``scripts/test-plan.py plan`` sans ``--map``
    ne porte aucune carte : la prévalidation explicite concluait toujours
    ``card-missing``, sur tout hôte, alors que l'artefact ``carte`` était
    publié. Sans ``--plan``, la commande relit la carte comme le gel
    (``map_for`` : locale, sinon dernier artefact de la cible) et calcule le
    plan dans un arbre détaché de la tête. Rend ``(Prepared, à nettoyer)``."""
    from . import prevalidation_calls as calls
    from . import work
    repo = args.repo or "."
    item = work.get(db, int(args.lot)) if db is not None else None
    project = project or str(getattr(args, "project", "") or "").strip()
    carte, cleanup = calls.map_for(calls._repo_slug(cfg, item), repo)
    try:
        prepared = calls.prepare(
            repo, args.sha, args.base or calls.target_base(repo, item),
            map_path=carte, project=project,
            plan_script=getattr(params, "plan_script", None) or calls.DEFAULT_PLAN_SCRIPT)
    except BaseException:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)
        raise
    return prepared, cleanup


def run(cfg, db, args) -> int:
    """La commande explicite refuse un canon sans bloc, cause `block-missing`.

    Elle n'écrit ni jalon ni verdict : l'accroche automatique du gel reste
    inactive tant que la règle n'est pas adoptée."""
    from . import mechanics  # refus nommé si le lecteur manque (load_parameters)
    from .db import SchemaMissing, explain as db_explain
    try:
        if not isinstance(args.lot, int) or isinstance(args.lot, bool) or args.lot <= 0:
            raise PrevalidationError("selection-unsafe", "lot invalide: %r" % (args.lot,))
        params = None
        project = ""
        canon_repo = (str(getattr(args, "canon_repo", "") or "").strip()
                      or args.repo or ".")
        if args.canon_commit:
            project = _command_project(cfg, db, args)
            canon_repo = _canon_repository(cfg, args, args.canon_commit)
            _, params = load_parameters(canon_repo, args.canon_commit, project)
        if params is None:
            raise PrevalidationError("block-missing",
                                     "aucun canon relu fourni (--canon-commit)")
        host = str(getattr(args, "host", "") or "").strip()
        if not host:
            declared = tuple(getattr(params, "hosts", ()) or ())
            if not declared:
                raise PrevalidationError(
                    "no-vm", "aucun hôte déclaré au canon (--host attendu)")
            host = str(declared[0])
        plan_path, repo, base = args.plan, args.repo or "", args.base
        prepared, cleanup = None, ""
        try:
            if not plan_path:
                prepared, cleanup = _prepare_plan(cfg, db, args, params, project)
                plan_path, repo = prepared.path, prepared.tree
                base = base or prepared.base
            report = validate(lot=args.lot, plan_path=plan_path, head=args.sha,
                              host=host, profile=getattr(args, "profile", ""),
                              params=params, base=base, repo=repo,
                              published_ref=args.published_ref, remote=args.remote,
                              project=project, canon_repo=canon_repo,
                              canon_commit=args.canon_commit)
        finally:
            if prepared is not None:
                prepared.close()
            if cleanup:
                shutil.rmtree(cleanup, ignore_errors=True)
    except PrevalidationError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"schema": REPORT_SCHEMA, "lot": args.lot,
                              "outcome": "refused", "ok": False,
                              "causes": [exc.cause], "why": exc.why}, sort_keys=True))
        else:
            print("prévalidation refusée : %s%s"
                  % (exc.cause, (" — " + exc.why) if exc.why else ""))
        return 1
    except (ValueError, mechanics.MechanicsError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"schema": REPORT_SCHEMA, "lot": args.lot,
                              "outcome": "refused", "ok": False,
                              "causes": ["selection-unsafe"], "why": str(exc)},
                             sort_keys=True))
        else:
            print("prévalidation refusée : %s" % exc)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(report, sort_keys=True))
    elif report["ok"]:
        print("prévalidation verte : lot %s, %s, %s module(s), %s s sur %s"
              % (report["lot"], report["sha"][:12], len(report["modules"]),
                 report["seconds"], report["host"]))
    else:
        print("prévalidation refusée : %s" % ", ".join(report["causes"]))
    # Le rapport s'imprime AVANT l'écriture : un run réel ne se perd jamais
    # parce que la table (0450, livrée avec le lot) n'est pas encore migrée.
    # L'avertissement nomme la cause et `ameesh migrate` ; le sort du run, lui,
    # reste celui du run.
    try:
        record(db, report)  # après le run, hors de toute transaction
    except SchemaMissing as exc:
        print("prévalidation : rapport non persisté — %s" % db_explain(exc),
              file=sys.stderr)
    return 0 if report["ok"] else 1
