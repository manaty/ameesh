# SPDX-License-Identifier: AGPL-3.0-only
"""#2644 — la prévalidation #1770 appelée par l'outillage.

Le geste existe (`ameesh work prevalidate`, #1770) mais aucun code ne
l'appelait : le paquet h-0500 a été regelé trois fois pour des rouges que la
sélection P0/P1 aurait vus avant la suite complète. Ce module porte les trois
accroches, avec les paramètres **compilés du canon** (`prevalidation` :
classes, contrats, hôtes, délai, lanceur de part) :

* ``gate_packet`` avant l'étiquette ``ci-full-<sha>`` d'un porteur
  ``integration/**`` : **seul un rouge** refuse nommément, avec les tests en
  cause, sans poser d'étiquette. Une prévalidation indisponible (carte
  absente ou trop vieille, VM absente, canon sans bloc, sélection non
  prouvée, run incomplet) ne bloque jamais : le motif est journalisé et la
  demande part (décision pilote 19/10) ;
* ``after_freeze`` au jalon ``frozen`` : le rapport est attaché à la tête
  gelée, le gel n'est jamais refusé ni perdu (il est déjà écrit quand ce
  module s'exécute) ; une indisponibilité est journalisée ; son échéance est
  plafonnée par celle du **gel entier** (#4073), qui couvre aussi les
  contrôles statiques passés avant lui ;
* ``gate_train`` dans le passage du train, avant publication : un rouge
  arrête la publication, une indisponibilité est journalisée et la CI reste
  la preuve finale ; son passage entier est borné sous ``land.LOCK_TTL_S``
  (#2665).

#4136 : un véhicule composé par ``scripts/paquet-auto.py`` porte à sa tête un
manifeste qui consigne ses tests locaux (unités, voisins, contrats) ; ni le
gel ni ``ci run --full`` ne le prévalident une seconde fois
(``composer_tested``). #4304/#7740 : le manifeste de paquet-auto déclare ses
tests locaux, joués sur le préfixe composé de chaque unité avant la poussée ;
il dispense de même (la prévalidation rejouerait les mêmes tests ciblés). Un
lot ordinaire, ou un véhicule composé à la main sans ce manifeste, garde sa
prévalidation.

Les hôtes viennent du bloc canon ; un hôte **local déclaré au canon** est
admis (décision pilote 19/10 06:03, pour que les accroches tournent depuis
`ameesh-agents-1`), un poste local non déclaré reste refusé.

Le plan L161f n'est jamais deviné. Il est calculé par le
``scripts/test-plan.py`` du **commit candidat** (arbre détaché), avec la carte
mesurée fournie par l'appelant quand elle existe, sinon la dernière carte
publiée (artefact ``carte`` de GitHub, même lecture que la restauration
``tests.yml``). Sans carte fraîche, le plan retombe sur la suite complète :
``prevalidation.validate`` refuse ``selection-full`` / ``selection-unsafe``,
et ``contract_fallback`` (#3800) joue alors les contrats déclarés au canon
(``tests/parts/toujours.txt``) plus ``test_cluster`` et ``test_l161f_contract``,
en le disant dans le rapport. Aucun repli local, aucun test supposé. Le
rapport passe par ``prevalidation.record`` (0450), après le
run distant et hors de toute transaction ; une table absente n'annule jamais
un run réel.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, replace

from . import canon as canon_mod
from . import land, lot_class, mechanics, packet_guard, plan_git, prevalidation
from . import registry, work
from . import transverse_contracts
from .deadline import Deadline

#: le calculateur du plan L161f, lu dans l'arbre du candidat (convention
#: ameesh ; un projet le remplace par `prevalidation.plan_script`)
DEFAULT_PLAN_SCRIPT = "scripts/test-plan.py"
#: nom du plan écrit dans l'arbre du candidat (relatif, embarqué par l'offload)
PLAN_NAME = "ameesh-prevalidation-plan.json"
#: borne de la génération du plan (lecture du dépôt, pas une suite de tests)
PLAN_TIMEOUT = 900
#: causes pour lesquelles un autre hôte déclaré au canon peut être essayé
RETRYABLE = ("no-vm", "gate-preempted", "transport-lost")
#: issues d'un run qui n'a pas exécuté la sélection : indisponible, pas rouge
TRANSPORT_OUTCOMES = ("no-vm", "gate-preempted", "transport-lost")
#: préfixe des notes du gel (lecture courte)
JOURNAL_PREFIX = "prevalidation"
#: artefact de la mesure carte (#161e) publié par `.github/workflows/carte.yml`
CARTE_ARTIFACT = "carte"
#: #3352 : la carte se lit sur la **cible** (`main`), jamais sur un run de PR.
#: Depuis #3343, `carte.yml` tourne aussi sur `pull_request` ; le filtre de
#: branche du run écarté, un artefact de PR fournirait une carte dont la tête
#: n'est pas ancêtre de la cible, que `scripts/test-plan.py` refuserait
#: ensuite (`selection-unsafe`, ou `card-stale` si la carte est aussi périmée)
#: jusqu'au prochain run carte de `main`.
CARTE_BRANCH = "main"
#: #10255 : artefacts `carte` lus par l'API, du plus récent au plus ancien. Le
#: run planifié sauté par sa fenêtre finit vert **sans artefact** (#6157) ;
#: cinq runs verts de suite pouvaient toutes en manquer alors qu'une carte
#: valide restait publiée — tous les gels retombaient sur la suite complète
#: (97 à 136 modules, au-delà de la borne). Le nombre borne la lecture, pas
#: les runs : chaque candidat est filtré par branche et par expiration.
CARTE_ARTIFACTS = 50
#: #2644/N dev1 : la prévalidation du train tourne avant `_held()`, mais le
#: bail de la cible (land.LOCK_TTL_S, 1800 s par défaut) court déjà. Ces deux
#: plafonds bornent le plan et le run ; ils ne composent pas une borne du
#: passage (#2665/N cx1) : `Deadline` les ramène au temps qui reste.
TRAIN_PLAN_TIMEOUT = 300
TRAIN_RUN_TIMEOUT = 1200
#: #2665/N cx1 : marge gardée sous le bail de la cible pour relire et publier
#: après la prévalidation ; proportionnelle quand le bail est réglé plus court.
TRAIN_LOCK_MARGIN = 300.0
#: borne du nettoyage d'un arbre préparé (retrait du worktree git)
TRAIN_CLEANUP_TIMEOUT = 120
#: #4067 : budget entier d'une prévalidation appelée par un gel
#: (``work milestone frozen``) ou une demande de CI (``ci run``), file
#: d'attente de l'hôte comprise. Le compositeur borne ces commandes à 600 s
#: (``FREEZE_TIMEOUT`` de paquet-auto, ``COMMAND_TIMEOUT`` de paquet-horaire) ;
#: sans échéance, l'offload attendait jusqu'au ``timeout_seconds`` du canon
#: (3600 s) et la commande était tuée avant de rendre la main. L'appelant peut
#: la régler (``--prevalidation-budget``) ; épuisée, elle est ``run-incomplete``
#: (« timeout »), indisponible, jamais un rouge.
CALLER_BUDGET_S = 420.0
#: #4073 : budget entier du geste ``work milestone ... frozen`` — contrôles
#: statiques du gel ([`freeze_checks.TIMEOUT`], 300 s) puis prévalidation,
#: sous le même ``FREEZE_TIMEOUT`` de 600 s du compositeur. Les deux étapes
#: partagent cette échéance au lieu d'additionner leurs plafonds (300 + 420) ;
#: la marge de 30 s couvre le démarrage du processus et la sortie.
#: #7161 : l'attente d'un créneau heavy est hors du budget de travail
#: (`Deadline.pause`), jamais au-delà de la borne murale de l'appelant : la
#: prévalidation rend « en file » avant que le compositeur ne tue la commande.
FREEZE_BUDGET_S = 570.0


def _scratch_parent() -> str:
    """#11494 : parent des arbres jetables de prévalidation, jamais /tmp.

    Même règle que les contrôles du train (#11072) : le TMPDIR sur disque
    hors de /tmp, sinon `<état ameesh>/tmp` ; RuntimeError sans dossier sûr.
    """
    from .train_ci import _tmp_parent
    return _tmp_parent()


def caller_deadline(budget: float | None = None, clock=time.monotonic,
                    limit: Deadline | None = None) -> Deadline:
    """L'échéance d'une prévalidation appelée par un gel ou un ``ci run``.

    ``limit`` (#4073) plafonne le budget par le temps qui reste d'une échéance
    déjà commencée — celle du gel entier, contrôles statiques compris.

    #7161 : la borne murale du geste appelant est transmise à part
    (``Deadline.wall``) ; l'attente d'un créneau heavy peut être suspendue du
    budget de travail, jamais du temps avant cette borne. Sans ``limit``, le
    geste est composé sous les 600 s du compositeur, comme le gel.
    """
    seconds = CALLER_BUDGET_S if budget is None else float(budget)
    if limit is not None:
        seconds = min(seconds, limit.remaining())
        wall = limit.at
    else:
        seconds = max(0.0, seconds)
        wall = clock() + max(FREEZE_BUDGET_S, seconds)
    return Deadline(seconds, clock=clock, wall=wall)


def freeze_deadline(clock=time.monotonic) -> Deadline:
    """L'échéance du geste ``work milestone ... frozen`` entier (#4073).

    Elle commence avant les contrôles statiques et se partage entre eux et la
    prévalidation, pour que la commande rende la main sous les 600 s du
    compositeur (``FREEZE_TIMEOUT`` de paquet-auto, ``COMMAND_TIMEOUT`` de
    paquet-horaire). Sa borne murale est le geste entier : la prévalidation
    n'en hérite que le temps qui reste.
    """
    return Deadline(FREEZE_BUDGET_S, clock=clock)


#: #7161 — la prévalidation passe par la file des suites lourdes de l'hôte
#: (`ameesh heavy`, L131) : au plus `max_heavy_suites` en parallèle, comme une
#: suite. Un gel qui attend son tour est « en file » : l'attente est suspendue
#: du budget de travail (`Deadline.pause`) et n'est jamais un `run-incomplete`.
#: Passé ce délai, la prévalidation est rendue « en file » sans run ; le gel,
#: lui, est déjà écrit et n'est pas défait.
PREVALIDATION_QUEUE_S = 900.0
#: le même délai, réglable pour les bancs et les témoins
PREVALIDATION_QUEUE_ENV = "AMEESH_PREVALIDATION_QUEUE_S"
#: #7161 : marge gardée avant la borne murale de l'appelant pour rendre
#: « en file » (écriture du journal, sortie du processus) ; même marge que
#: celle de ``FREEZE_BUDGET_S`` sous les 600 s du compositeur.
PREVALIDATION_QUEUE_MARGIN_S = 30.0


def queue_wait_seconds() -> float:
    """Le délai d'attente d'un créneau heavy : le défaut ou l'environnement."""
    raw = os.environ.get(PREVALIDATION_QUEUE_ENV)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return PREVALIDATION_QUEUE_S
    return value if value >= 0 else PREVALIDATION_QUEUE_S


def queue_bound_seconds(deadline: Deadline | None = None) -> float:
    """#7161 — l'attente maximale d'un créneau, jamais au-delà du mur appelant.

    Le budget de travail peut être rendu après l'attente (``Deadline.pause``),
    mais la commande extérieure a une borne murale (570 s de gel, 600 s du
    compositeur) : on rend « en file » avant, jamais après.
    """
    bound = queue_wait_seconds()
    if deadline is not None:
        bound = min(bound, deadline.wall_remaining() - PREVALIDATION_QUEUE_MARGIN_S)
    return max(0.0, bound)


def _queue_note(text: str) -> None:
    print("prévalidation en file : %s" % text, file=sys.stderr, flush=True)


@contextmanager
def heavy_queue(cfg, command: str, *, say=None,
                deadline: Deadline | None = None):
    """#7161 — tient un créneau de la file heavy de l'hôte pendant le passage.

    Rend le temps d'attente en secondes. L'attente est suspendue du budget de
    travail (`Deadline.pause`) : le run qui suit garde le budget qu'il avait,
    et l'attente n'est jamais comptée comme un `run-incomplete`. Elle reste
    bornée par le mur de l'appelant : sans créneau dans
    [`PREVALIDATION_QUEUE_S`] ou avant ce mur, lève `queued` : la prévalidation
    est « en file », le gel reste écrit."""
    from . import heavy

    if cfg is None or not str(getattr(cfg, "state_dir", "") or ""):
        yield 0.0
        return
    clock = deadline.clock if deadline is not None else time.monotonic
    started = clock()
    log = _queue_note if say is None else say
    held = heavy.acquire(cfg, command=command, log=log,
                         max_wait_s=queue_bound_seconds(deadline))
    waited = clock() - started
    if held is None:
        raise prevalidation.PrevalidationError(
            "queued",
            "aucun créneau heavy libre après %ds ; la prévalidation est en "
            "file, le gel reste écrit" % int(waited))
    try:
        if deadline is not None:
            deadline.pause(waited)
        yield waited
    finally:
        heavy.release(held[1])


#: #8537 — l'appel synchrone du gel attend le retour de l'hôte de
#: prévalidation avant de prendre son créneau heavy (#7161). La limite vient
#: du canon (`prevalidation.timeout_seconds`), jamais une durée en dur ; la
#: borne murale de l'appelant la raccourcit. L'hôte est relu dans la base,
#: pas sondé sur la VM : le retour est écrit par l'adaptateur.
HOST_WAIT_POLL_S = 10.0
#: marge gardée avant la borne murale pour rendre la main proprement
HOST_WAIT_MARGIN_S = PREVALIDATION_QUEUE_MARGIN_S


def _host_wait_note(text: str) -> None:
    print("prévalidation : %s" % text, file=sys.stderr, flush=True)


def _ready_prevalidation_hosts(db, hosts):
    """Les hôtes déclarés déjà disponibles, ou None si la lecture est vaine.

    `available` avec prises ouvertes (ou une ligne absente : l'hôte n'a jamais
    été retiré) est le retour prouvé par `host_lifecycle` (`complete_return`).
    Un mode `draining`/`returning`/`lost`, un `idle-drained` ou des prises
    fermées ne sont pas prêts : #8537 n'attend que sur un hôte réellement
    rouvert, et #8553 refuse d'y déporter un job invité. Une connexion médiée
    ou une lecture impossible rend None : l'appelant garde le comportement
    d'avant (aucune attente), jamais une attente sur un doute."""
    if db is None:
        return None
    from . import host_lifecycle, storage

    try:
        lifecycle = getattr(storage.of(db), "host_lifecycle", None)
        if lifecycle is None:
            return None
        rows = {str(row.get("host") or ""): row
                for row in lifecycle.listing() or ()}
    except Exception:  # noqa: BLE001 - pas d'attente sur une lecture impossible
        return None
    ready = set()
    for host in hosts:
        if not host_lifecycle.guest_refusal(rows.get(host)):
            ready.add(host)
    return ready


def wait_for_prevalidation_host(db, hosts, *, deadline: Deadline | None = None,
                                limit: float = 0.0, say=None,
                                sleep=time.sleep, clock=time.monotonic):
    """#8537 — attendre le retour d'un hôte de prévalidation, hors créneau heavy.

    Le gel vivant arme la cause de retour (`host_release.prevalidation_wake_evidence`,
    lue par l'adaptateur VM) ; l'appel synchrone, chez l'auteur qui a l'arbre,
    attend ici qu'un des hôtes déclarés soit `available` **avant** de prendre
    son créneau heavy. La limite `limit` est celle du canon
    (`prevalidation.timeout_seconds`) ; la borne murale de l'appelant la
    raccourcit. Une limite nulle (canon sans durée) n'attend pas.

    Rend ``(hôte revenu ou None, secondes attendues)``. Un hôte déjà prêt, une
    lecture de cycle de vie impossible ou une limite épuisée ne fait pas
    attendre : le run part comme avant et rend `no-vm` si l'hôte manque.
    """
    started = clock()
    hosts = [str(host) for host in hosts or () if str(host)]
    limit = max(0.0, float(limit or 0.0))
    if not hosts or limit <= 0.0:
        return None, 0.0
    ready = _ready_prevalidation_hosts(db, hosts)
    if ready is None or ready:
        return None, 0.0
    if deadline is not None:
        limit = min(limit, deadline.wall_remaining() - HOST_WAIT_MARGIN_S)
    if limit <= 0.0:
        return None, 0.0
    log = _host_wait_note if say is None else say
    log("hôte(s) %s en retour, attente bornée à %ds"
        % (", ".join(hosts), int(limit)))
    until = started + limit
    while True:
        remaining = until - clock()
        if remaining <= 0.0:
            return None, clock() - started
        sleep(min(HOST_WAIT_POLL_S, remaining))
        ready = _ready_prevalidation_hosts(db, hosts)
        if ready is None:
            return None, clock() - started
        if ready:
            waited = clock() - started
            log("hôte revenu : %s (après %ds)" % (sorted(ready)[0], int(waited)))
            return sorted(ready)[0], waited


def _timeout_error(deadline: Deadline, where: str) -> prevalidation.PrevalidationError:
    """Une échéance de l'appelant épuisée : indisponible, motif ``timeout``."""
    return prevalidation.PrevalidationError("run-incomplete", _timed_out(deadline, where))


def _timed_out(deadline: Deadline | None, why: str) -> str:
    """``why`` préfixé de « timeout » quand l'échéance de l'appelant est épuisée."""
    if deadline is None or not deadline.expired() or str(why).startswith("timeout"):
        return why
    #: #7161 : `Deadline.pause` allonge `at` ; le motif nomme le budget reçu,
    #: pas le temps de mur (une attente de créneau heavy ne le gonfle pas).
    budget = getattr(deadline, "budget", deadline.at - deadline.started)
    head = "timeout — budget de l'appelant (%d s) épuisé" % round(budget)
    return "%s%s" % (head, (" " + why) if why else "")


def train_deadline(clock=time.monotonic) -> Deadline:
    """Le budget entier d'un passage de prévalidation du train (#2665).

    Le bail de la cible court déjà quand la prévalidation commence ; la marge
    de publication reste sous ``land.LOCK_TTL_S``, y compris quand ce bail est
    réglé plus court que la marge par défaut.
    """
    ttl = max(0.0, float(land.LOCK_TTL_S))
    margin = min(TRAIN_LOCK_MARGIN, ttl / 6.0)
    return Deadline(max(0.0, ttl - margin), clock=clock)


@dataclass(frozen=True)
class Parameters:
    """Les paramètres compilés d'un canon, et d'où ils viennent."""

    params: object
    repo: str
    commit: str
    project: str
    #: #11710 : hôtes du canon déclarés prêteurs d'invité (`runs_interface`
    #: `guest` ou `lending`) ; le composeur les choisit par charge pour ses
    #: séries lourdes, en plus des hôtes admis du bloc de prévalidation.
    guest_hosts: tuple[str, ...] = ()

    @property
    def hosts(self) -> tuple[str, ...]:
        return tuple(getattr(self.params, "hosts", ()) or ())


def _guest_hosts(cfg, canon) -> tuple[str, ...]:
    """Hôtes du canon qui portent une interface invité (`guest`/`lending`)."""
    from . import host_idle
    out: list[str] = []
    for host in getattr(canon, "hosts", ()) or ():
        title = getattr(host, "title", None)
        if not title:
            continue
        try:
            interface, _origin = host_idle.runs_interface(cfg, [canon], title)
        except Exception:  # noqa: BLE001 - un canon illisible n'ajoute rien
            continue
        if interface in (host_idle.RUNS_GUEST, host_idle.RUNS_LENDING):
            out.append(str(title))
    return tuple(dict.fromkeys(out))


@dataclass
class Prepared:
    """Un arbre détaché au commit candidat, avec le plan généré dedans."""

    repo: str
    root: str
    tree: str
    path: str
    rel: str
    plan: dict
    #: #3954 : la base de fusion (base → tête) que le plan a jugée ; le repli
    #: contractuel relit le même intervalle pour les contrats transverses.
    base: str = ""

    def close(self, timeout: float = TRAIN_CLEANUP_TIMEOUT) -> None:
        """Retire le worktree ; ``timeout`` est le temps qui reste au passage."""
        try:
            subprocess.run(["git", "-C", self.repo, "worktree", "remove", "--force",
                            self.tree], capture_output=True, text=True,
                           timeout=max(0.0, float(timeout)))
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(self.root, ignore_errors=True)


# --------------------------------------------------------------------------
# les paramètres : le canon relu, jamais une valeur par défaut
# --------------------------------------------------------------------------

def parameters(cfg, project: str, *, canon_repo: str = "",
               canon_commit: str = "",
               deadline: Deadline | None = None) -> Parameters:
    """Les paramètres de prévalidation du projet, au commit exact du canon.

    Un ``canon_repo``/``canon_commit`` explicite est lu tel quel (geste de
    reprise, banc) ; sinon le premier canon configuré qui porte un bloc
    ``prevalidation`` pour ce projet est retenu. Aucun fallback : un canon
    sans bloc, illisible ou sans commit exact refuse ``block-missing``.
    Avec ``deadline`` (#2665), la découverte des canons configurés
    (``canon.load_configured`` : résolution git, manifeste, fiches) et la
    lecture des paramètres ne prennent que le temps qui reste au passage ;
    une échéance épuisée est ``run-incomplete``, pas un ``block-missing``
    trompeur.
    """
    if canon_repo and canon_commit:
        _, params = prevalidation.load_parameters(canon_repo, canon_commit, project,
                                                  deadline=deadline)
        return Parameters(params=params, repo=canon_repo, commit=canon_commit,
                          project=project)
    if cfg is None or not str(getattr(cfg, "canon", "") or "").strip():
        raise prevalidation.PrevalidationError(
            "block-missing", "aucun canon configuré : paramètres de prévalidation inconnus")
    try:
        canons = canon_mod.load_configured(cfg, deadline=deadline)
    except canon_mod.GitDeadline:
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé pendant la découverte des canons") from None
    except Exception as exc:  # noqa: BLE001 - un canon illisible ne prouve rien
        raise prevalidation.PrevalidationError(
            "block-missing", "canon configuré illisible: %s: %s"
            % (type(exc).__name__, str(exc)[:200])) from None
    if not canons:
        raise prevalidation.PrevalidationError(
            "block-missing", "aucun canon lisible configuré")
    errors: list[str] = []
    for canon in canons:
        for source in getattr(canon, "sources", ()) or ():
            if deadline is not None and deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete",
                    "budget de prévalidation épuisé pendant la lecture du canon")
            if getattr(source, "mode", "") != "git" or not source.repo or not source.commit:
                errors.append("%s: source de canon sans commit exact"
                              % (getattr(canon, "root", "") or "canon"))
                continue
            if getattr(source, "prefix", ""):
                errors.append("%s: canon sous un sous-répertoire" % source.repo)
                continue
            try:
                _, params = prevalidation.load_parameters(source.repo, source.commit,
                                                          project, deadline=deadline)
            except prevalidation.PrevalidationError as exc:
                if exc.cause == "run-incomplete":
                    raise
                errors.append("%s@%s: %s" % (source.repo, str(source.commit)[:12], exc))
                continue
            except mechanics.MechanicsError as exc:
                if deadline is not None and deadline.expired():
                    raise prevalidation.PrevalidationError(
                        "run-incomplete",
                        "budget de prévalidation épuisé pendant la lecture du canon") from None
                errors.append("%s@%s: %s" % (source.repo, str(source.commit)[:12],
                                             str(exc)[:200]))
                continue
            return Parameters(params=params, repo=source.repo,
                              commit=source.commit, project=project,
                              guest_hosts=_guest_hosts(cfg, canon))
    raise prevalidation.PrevalidationError(
        "block-missing", "; ".join(errors[:4]) or "aucun canon ne porte de bloc prevalidation")


def repository(cfg, db, item, head: str, *, explicit: str = "",
               deadline: Deadline | None = None) -> str:
    """Le dépôt qui porte la tête candidate, ou ``""``.

    L'arbre explicite d'abord, puis le répertoire courant (le composeur est
    dans l'arbre du paquet), le worktree de l'assigné (registre) et le dépôt du
    projet. Un doute ne devine pas : un chemin qui ne porte pas le commit n'est
    pas retenu.

    #8377 : un clone **déclaré** n'est pas fetché par un minuteur ; une tête
    gelée poussée après son dernier fetch y est absente et la prévalidation
    journalisait « aucun arbre ne porte la tête ». Après le balayage local, le
    SHA exact est donc demandé à l'origine des clones déclarés (borné par
    ``deadline`` et [`plan_git.FETCH_FROZEN_TIMEOUT_S`]), puis la sonde locale
    reprend. Seul le commit exact décide : un clone qui ne l'obtient pas ne
    change rien au doute.
    """
    wanted = (head or "").strip().lower()
    if not wanted:
        return ""
    candidates: list[str] = [explicit, os.getcwd()]
    assignee = str((item or {}).get("assignee") or "").strip()
    if db is not None and assignee:
        try:
            row = registry.get(db, assignee) or {}
        except Exception:  # noqa: BLE001 - registre illisible : indice suivant
            row = {}
        candidates.append(str(row.get("cwd") or ""))
    declared: list[str] = []
    try:
        # #6984 : le dépôt du projet et les clones déclarés par l'hôte
        # (`packet_watch`, `release`) ; un miroir bare est lu par SHA.
        declared = lot_class.declared_repo_paths(cfg, dict(item or {}))
        candidates.extend(declared)
    except Exception:  # noqa: BLE001 - pas de radar : indice suivant
        pass
    seen: set[str] = set()
    for path in candidates:
        path = os.path.expanduser(str(path or "").strip())
        if not path or not os.path.isdir(path):
            continue
        top = canon_mod.git_repository(path)
        if not top or top in seen:
            continue
        seen.add(top)
        # #8377/#2851 : la sonde d'abord locale (`local_commit`) ; un clone
        # partiel ne doit pas réveiller le promisor avant le fetch borné de
        # la tête exacte, tenté plus bas.
        if plan_git.local_commit(top, wanted):
            return top
    # #8377 : la tête peut avoir été poussée après le dernier fetch du clone
    # déclaré. Le SHA exact est demandé à l'origine de ce clone ; le commit
    # n'est retenu qu'une fois relu localement.
    fetched: set[str] = set()
    branch = str((item or {}).get("branch") or "")
    for path in declared:
        path = os.path.expanduser(str(path or "").strip())
        if not path or not os.path.isdir(path):
            continue
        top = canon_mod.git_repository(path)
        if not top or top in fetched:
            continue
        fetched.add(top)
        try:
            if plan_git.fetch_frozen(
                    top, wanted, branch,
                    timeout=plan_git.FETCH_FROZEN_TIMEOUT_S,
                    deadline=deadline):
                return top
        except (canon_mod.GitError, canon_mod.GitDeadline):
            continue
    return ""


def _carte_run_measured(runner, slug: str, ident, *,
                        deadline: Deadline | None = None) -> bool:
    """#10255/B : le run qui a publié l'artefact est bien `carte.yml`, vert.

    Un artefact homonyme d'un autre workflow, ou publié par une exécution
    `carte.yml` qui a échoué ensuite, n'est pas la carte mesurée : le plan ne
    doit pas bâtir sa sélection dessus. Le contrôle d'ascendance seul ne
    prouve ni la provenance ni une mesure complète.
    """
    got = runner(["gh", "api", "repos/%s/actions/runs/%s" % (slug, ident)],
                 capture_output=True, text=True,
                 timeout=deadline.timeout(30) if deadline is not None else 30)
    if got.returncode:
        return False
    run = json.loads(got.stdout or "{}")
    if not isinstance(run, dict):
        return False
    return (str(run.get("path") or "").endswith("/carte.yml")
            and str(run.get("conclusion") or "") == "success")


def map_for(repo_slug: str, repo: str = "", *, explicit: str = "",
            runner=subprocess.run, deadline: Deadline | None = None) -> tuple[str, str]:
    """La carte mesurée à passer au plan : explicite, locale, ou artefact carte.

    Rend ``(chemin, répertoire à nettoyer)`` ; ``("", "")`` quand aucune carte
    n'est disponible (le plan retombera sur la suite complète, et la
    prévalidation refusera). Le dernier artefact ``carte`` non expiré d'une
    exécution de ``CARTE_BRANCH`` est téléchargé dans un répertoire
    temporaire : la fraîcheur et l'ascendance de son commit restent vérifiées
    par ``scripts/test-plan.py``, jamais supposées ici. La branche du run
    écarte les artefacts de PR (#3352). Avec ``deadline``, les deux appels
    réseau ne prennent que le temps qui reste au passage (#2665).
    """
    text = (explicit or "").strip()
    if text:
        return text, ""
    if repo:
        local = os.path.join(repo, "carte", "carte.json.gz")
        if os.path.isfile(local):
            return local, ""
    slug = (repo_slug or "").strip()
    if not slug:
        return "", ""
    if deadline is not None and deadline.expired():
        return "", ""
    try:
        # #10255 : lire les artefacts, pas les N derniers runs verts. Une
        # mesure planifiée sautée par sa fenêtre finit verte sans artefact
        # (#6157) ; une suite de runs sautés épuisait les cinq essais alors
        # qu'une carte plus ancienne restait publiée, et chaque gel retombait
        # sur la suite complète (97 à 136 modules, au-delà de la borne).
        listed = runner(["gh", "api",
                         "repos/%s/actions/artifacts?name=%s&per_page=%d"
                         % (slug, CARTE_ARTIFACT, CARTE_ARTIFACTS)],
                        capture_output=True, text=True,
                        timeout=deadline.timeout(30) if deadline is not None else 30)
        if listed.returncode:
            return "", ""
        payload = json.loads(listed.stdout or "{}")
        artifacts = (payload.get("artifacts")
                     if isinstance(payload, dict) else None)
        if not isinstance(artifacts, list):
            return "", ""
        for artifact in artifacts:
            if not isinstance(artifact, dict) or artifact.get("expired"):
                continue
            run = artifact.get("workflow_run")
            run = run if isinstance(run, dict) else {}
            #: #3352 : la carte de la cible seulement, jamais un artefact de PR.
            #: Un fork peut nommer sa tête `main` : le dépôt de tête doit être
            #: celui de la cible, sinon la carte est refusée (défense en plus
            #: de l'ascendance vérifiée par le plan).
            if str(run.get("head_branch") or "") != CARTE_BRANCH:
                continue
            if (run.get("repository_id") is None
                    or run.get("repository_id") != run.get("head_repository_id")):
                continue
            ident = run.get("id") or artifact.get("workflow_run_id")
            if not ident:
                continue
            if deadline is not None and deadline.expired():
                return "", ""
            if not _carte_run_measured(runner, slug, ident, deadline=deadline):
                continue
            if deadline is not None and deadline.expired():
                return "", ""
            #: #11052 : le TMPDIR de l'unité release, même après mise en cache
            #: de `tempfile` ; #11494 : sans lui, l'état ameesh, jamais /tmp.
            tmp = tempfile.mkdtemp(prefix="ameesh-carte-", dir=_scratch_parent())
            got = runner(["gh", "run", "download", str(ident), "--repo", slug, "-n",
                          CARTE_ARTIFACT, "-D", tmp], capture_output=True, text=True,
                         timeout=deadline.timeout(120) if deadline is not None else 120)
            path = os.path.join(tmp, "carte.json.gz")
            if not got.returncode and os.path.isfile(path):
                return path, tmp
            shutil.rmtree(tmp, ignore_errors=True)
        return "", ""
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError,
            RuntimeError):
        return "", ""


def target_base(repo: str, item) -> str:
    """La base de comparaison du lot : la cible, le distant d'abord."""
    target = str((item or {}).get("branch_target") or "main").strip() or "main"
    for candidate in (plan_git._commit(repo, "origin/" + target),
                      plan_git._commit(repo, target)):
        if candidate:
            return candidate
    return ""


# --------------------------------------------------------------------------
# l'arbre candidat et son plan : le script du SHA, jamais celui du disque
# --------------------------------------------------------------------------

def _run_git(repo: str, *args: str, timeout: int = 120):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          timeout=timeout)


def tooling(repo: str, head: str, params: Parameters, *,
            deadline: Deadline | None = None) -> None:
    """#2794 : le plan et le lanceur de part existent au SHA candidat.

    Le bloc ``prevalidation`` du canon du projet déclare ses outils : le script
    de plan (``plan_script``) et le lanceur de part (``parts_script``). Absents,
    la convention d'ameesh s'applique (``scripts/test-plan.py``,
    ``scripts/test-parts.py``) ; un dépôt qui ne les porte pas n'est pas
    prévalidable. Le refus est nommé ``tooling-missing`` avant tout arbre, carte
    ou hôte, au lieu d'un ``can't open file`` de Python lu comme
    ``selection-unsafe``. Une tête qui n'est pas un commit est laissée au refus
    de ``prepare``.
    """
    full = str(head or "").strip().lower()
    planner = str(getattr(params.params, "plan_script", None)
                  or DEFAULT_PLAN_SCRIPT)
    launcher = str(getattr(params.params, "parts_script", None)
                   or prevalidation.DEFAULT_PARTS_SCRIPT)
    git = ["git", "-C", repo, *prevalidation.NO_REPLACE]
    absent = []
    limit = deadline.timeout if deadline is not None else (lambda cap: cap)
    try:
        if deadline is not None and deadline.expired():
            raise prevalidation.PrevalidationError(
                "run-incomplete", "budget de prévalidation épuisé avant l'outillage")
        if not full or subprocess.run(
                [*git, "rev-parse", "--verify", "--quiet", full + "^{commit}"],
                capture_output=True, text=True, timeout=limit(60)).returncode:
            return
        for path in (planner, launcher):
            if subprocess.run([*git, "cat-file", "-e", "%s:%s" % (full, path)],
                              capture_output=True, text=True,
                              timeout=limit(60)).returncode:
                absent.append(path)
    except (OSError, subprocess.SubprocessError):
        return
    if absent:
        raise prevalidation.PrevalidationError(
            "tooling-missing", "%s absent de %s au SHA %s : le projet %s n'outille pas "
            "la prévalidation (plan L161f et lanceur de part déclarés)"
            % (", ".join(absent), repo, full[:12], params.project or "?"))


def _free_name(repo: str, head: str, *, deadline: Deadline | None = None) -> str:
    """Un nom de plan qui ne remplace aucun chemin du SHA candidat."""
    for index in range(0, 20):
        if deadline is not None and deadline.expired():
            raise prevalidation.PrevalidationError(
                "run-incomplete", "budget de prévalidation épuisé avant le plan")
        name = PLAN_NAME if index == 0 else "ameesh-prevalidation-plan-%d.json" % index
        wait = deadline.timeout(120) if deadline is not None else 120
        proc = _run_git(repo, "cat-file", "-e", "%s:%s" % (head, name), timeout=wait)
        if proc.returncode != 0:
            return name
    raise prevalidation.PrevalidationError(
        "selection-unsafe", "aucun nom libre pour le plan dans l'arbre du candidat")


def _merge_base(repo: str, base: str, head: str, *, timeout: int = 120) -> str:
    """Le merge-base de la base de comparaison et de la tête, ou ``""`` (#3800).

    Le plan L161f exige la base de fusion d'un lot, pas le tip de la cible :
    comparer le tip à la tête fait passer les changements de la cible depuis
    le point de branche pour des changements du lot (en sens inverse), et une
    carte en retard rend alors toute branche « non sûre » (fondation, données,
    scripts hors socle).
    """
    proc = _run_git(repo, "merge-base", base, head, timeout=timeout)
    if proc.returncode:
        return ""
    out = (proc.stdout or "").strip().split()
    return out[0] if out else ""


def prepare(repo: str, head: str, base: str, *, map_path: str = "",
            plan_script: str = DEFAULT_PLAN_SCRIPT, project: str = "",
            timeout: int = PLAN_TIMEOUT, deadline: Deadline | None = None) -> Prepared:
    """Construit un arbre détaché de ``head`` et y calcule le plan L161f.

    Le script lu est celui du commit candidat — ``plan_script`` déclaré par le
    bloc ``prevalidation`` du projet, sinon la convention d'ameesh
    ``scripts/test-plan.py``. ``AMEESH_PROJECT`` porte le projet au script pour
    qu'il lise le registre de son propre canon ; absent, le script garde sa
    convention. La carte mesurée est passée en lecture seule à ``--map`` quand
    l'appelant en fournit une. L'arbre reste vivant jusqu'à
    ``Prepared.close()`` : le plan doit rester dans l'arbre pour être embarqué
    dans la preuve. Avec ``deadline`` (#2665), aucun appel git ni le plan ne
    dépasse le temps qui reste au passage.
    """
    limit = deadline.timeout if deadline is not None else (lambda cap: cap)

    def commit_probe(rev: str) -> str | None:
        """La sonde de présence d'un commit, bornée au temps qui reste (#2665).

        La sonde garde ``NO_LAZY_FETCH`` (c'est ``plan_git._commit`` qui la
        porte) et ne repart pas de ``GIT_TIMEOUT`` : une échéance épuisée est
        ``run-incomplete``, jamais un ``selection-unsafe`` trompeur.
        """
        if deadline is not None and deadline.expired():
            raise prevalidation.PrevalidationError(
                "run-incomplete",
                "budget de prévalidation épuisé avant la sonde du commit")
        try:
            return plan_git._commit(repo, rev, timeout=limit(canon_mod.GIT_TIMEOUT))
        except canon_mod.GitError:
            if deadline is not None and deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete",
                    "budget de prévalidation épuisé pendant la sonde du commit") from None
            raise

    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete", "budget de prévalidation épuisé avant l'arbre du SHA")
    full = str(head or "").strip().lower()
    if not commit_probe(full):
        raise prevalidation.PrevalidationError(
            "selection-unsafe", "la tête %s n'est pas un commit de %s"
            % ((full or "?")[:12], repo))
    base = str(base or "").strip().lower()
    if not base or not commit_probe(base):
        raise prevalidation.PrevalidationError(
            "selection-unsafe", "base de comparaison inconnue de %s: %r"
            % (repo, (base or "—")[:12]))
    #: #3800 : le plan juge le diff propre du lot, donc `--base` est la base de
    #: fusion avec la tête, jamais le tip de la cible. Le tip sert encore à
    #: nommer la cible dans le rapport ; il ne juge plus le diff.
    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete", "budget de prévalidation épuisé avant le merge-base")
    try:
        comparison = _merge_base(repo, base, full,
                                 timeout=limit(canon_mod.GIT_TIMEOUT))
    except (OSError, subprocess.SubprocessError) as exc:
        if deadline is not None and deadline.expired():
            raise prevalidation.PrevalidationError(
                "run-incomplete",
                "budget de prévalidation épuisé pendant le merge-base") from None
        raise prevalidation.PrevalidationError(
            "selection-unsafe", "merge-base illisible: %s: %s"
            % (type(exc).__name__, str(exc)[:200])) from None
    if not comparison:
        raise prevalidation.PrevalidationError(
            "selection-unsafe", "base de fusion inconnue de %s entre %s et %s"
            % (repo, base[:12], full[:12]))
    #: #11052 : l'arbre jetable va dans le TMPDIR courant, jamais en dur
    #: sous /tmp quand l'unité release en pose un ; #11494 : sans TMPDIR
    #: (ou sous /tmp), sous l'état ameesh, jamais dans le /tmp partagé.
    try:
        scratch = _scratch_parent()
    except RuntimeError as exc:
        raise prevalidation.PrevalidationError(
            "selection-unsafe", "dossier temporaire sûr indisponible : %s"
            % exc) from None
    root = tempfile.mkdtemp(prefix="ameesh-prevalidation-", dir=scratch)
    tree = os.path.join(root, "tree")
    try:
        proc = _run_git(repo, "worktree", "add", "--detach", tree, full,
                        timeout=limit(120))
    except (OSError, subprocess.SubprocessError) as exc:
        shutil.rmtree(root, ignore_errors=True)
        if deadline is not None and deadline.expired():
            raise prevalidation.PrevalidationError(
                "run-incomplete",
                "budget de prévalidation épuisé pendant l'arbre du SHA") from None
        raise prevalidation.PrevalidationError(
            "selection-unsafe", "arbre du SHA non constructible: %s: %s"
            % (type(exc).__name__, str(exc)[:300])) from None
    if proc.returncode:
        shutil.rmtree(root, ignore_errors=True)
        raise prevalidation.PrevalidationError(
            "selection-unsafe", "arbre du SHA non constructible: %s"
            % ((proc.stderr or proc.stdout or "").strip()[-300:] or "git worktree add"))
    try:
        try:
            if deadline is not None and deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete", "budget de prévalidation épuisé avant le plan")
            rel = _free_name(tree, full, deadline=deadline)
        except (OSError, subprocess.SubprocessError) as exc:
            if deadline is not None and deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete",
                    "budget de prévalidation épuisé pendant le nom du plan") from None
            raise prevalidation.PrevalidationError(
                "selection-unsafe", "nom du plan non vérifiable: %s: %s"
                % (type(exc).__name__, str(exc)[:200])) from None
        planner = str(plan_script or DEFAULT_PLAN_SCRIPT)
        plan_path = os.path.join(tree, rel)
        argv = [sys.executable, os.path.join(tree, planner), "plan",
                "--out", rel, "--event", "workflow_dispatch", "--ref", "",
                "--base", comparison, "--mode", "lot"]
        if map_path:
            argv += ["--map", os.path.abspath(map_path)]
        env = None
        if project:
            # The project's adapter reads its own canon/registry; an N-1
            # adapter ignores the variable and keeps its convention.
            env = dict(os.environ, AMEESH_PROJECT=project)
        try:
            if deadline is not None and deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete", "budget de prévalidation épuisé avant le plan")
            generated = subprocess.run(argv, cwd=tree, capture_output=True, text=True,
                                       timeout=limit(timeout), env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            if deadline is not None and deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete",
                    "budget de prévalidation épuisé pendant le plan L161f") from None
            raise prevalidation.PrevalidationError(
                "selection-unsafe", "plan L161f non calculable: %s: %s"
                % (type(exc).__name__, str(exc)[:300])) from None
        if generated.returncode:
            tail = ((generated.stderr or "") + (generated.stdout or "")).strip()[-500:]
            raise prevalidation.PrevalidationError(
                "selection-unsafe", "%s a refusé le plan: %s"
                % (planner, tail or "exit %d" % generated.returncode))
        try:
            with open(plan_path, "r", encoding="utf-8") as fh:
                plan = json.load(fh)
        except (OSError, ValueError) as exc:
            raise prevalidation.PrevalidationError(
                "selection-unsafe", "plan L161f illisible: %s" % exc) from None
        if not isinstance(plan, dict):
            raise prevalidation.PrevalidationError(
                "selection-unsafe", "plan L161f: objet JSON attendu")
        return Prepared(repo=repo, root=root, tree=tree, path=plan_path,
                        rel=rel, plan=plan, base=comparison)
    except BaseException:
        try:
            _run_git(repo, "worktree", "remove", "--force", tree,
                     timeout=limit(120))
        except Exception:  # noqa: BLE001 - nettoyage au mieux
            pass
        shutil.rmtree(root, ignore_errors=True)
        raise


# --------------------------------------------------------------------------
# #3800 : le repli contractuel quand la sélection n'est pas prouvée
# --------------------------------------------------------------------------

#: contrats lus quand le canon n'en déclare aucun (convention ameesh)
FALLBACK_CONTRACTS = ("tests/parts/toujours.txt",)
#: modules ajoutés au repli même s'ils ne sont pas dans le fichier de contrat :
#: le lecteur des contrats de la porte de fusion et le rôle superviseur.
FALLBACK_MODULES = ("test_cluster", "test_l161f_contract")
#: refus de sélection qui déclenchent le repli (une tête déplacée, un plan
#: illisible ou une panne d'hôte n'en sont pas : ils ne se prouvent pas par des
#: contrats)
FALLBACK_CAUSES = ("selection-full", "selection-unsafe", "card-missing", "card-stale",
                   "foundation-changed")


def _comparison(prepared: Prepared, base: str, head: str) -> str:
    """Le commit de comparaison du diff du lot : la base préparée, sinon la
    base de fusion avec la cible (jamais le tip de la cible)."""
    comparison = str(getattr(prepared, "base", "") or "").strip() \
        or str(base or "").strip()
    if not comparison:
        comparison = _merge_base(prepared.repo, base or "origin/main", head)
    return comparison


def _changed_paths(prepared: Prepared, base: str, head: str, *,
                   deadline: Deadline | None = None) -> list[tuple[str, str]] | None:
    """Les fichiers de l'intervalle base de fusion → tête, pour #3954.

    Le repli contractuel doit voir les mêmes changements que le plan : la
    base de fusion, pas le tip de la cible. Une lecture impossible rend
    ``None`` : le repli ne peut pas conclure qu'aucun contrat transverse
    n'est dû (B/P2 cx3 de #3954), il joue alors tous les contrats transverses
    déclarés, ou refuse plutôt que d'écrire un vert incomplet.
    """
    comparison = _comparison(prepared, base, head)
    if not comparison:
        return None
    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé avant la lecture des changements")
    bounded = prevalidation._bounded_runner(subprocess.run, deadline)
    try:
        proc = bounded(["git", "-C", prepared.repo, *prevalidation.NO_REPLACE,
                        "diff", "--name-status", "--no-renames",
                        comparison, head], capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, "returncode", 1):
        return None
    out: list[tuple[str, str]] = []
    for line in (getattr(proc, "stdout", "") or "").splitlines():
        status, _, path = line.partition("\t")
        if path:
            out.append((status[:1], path))
    return out


def _tree_modules(prepared: Prepared, head: str, *,
                  deadline: Deadline | None = None) -> set[str] | None:
    """Les modules de ``tests/`` présents à la tête, ou ``None`` si illisible.

    La déclaration des contrats transverses est vérifiée sur l'arbre du
    candidat, comme les contrats déclarés : un module disparu rend le repli
    incertain (B/P2 cx3 de #3954), jamais silencieusement sauté.
    """
    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé avant la lecture des tests")
    bounded = prevalidation._bounded_runner(subprocess.run, deadline)
    try:
        proc = bounded(["git", "-C", prepared.repo, *prevalidation.NO_REPLACE,
                        "ls-tree", "--name-only", "-z", head, "tests/"],
                       capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, "returncode", 1):
        return None
    out: set[str] = set()
    for name in (getattr(proc, "stdout", "") or "").split("\0"):
        if name.startswith("tests/test") and name.endswith(".py"):
            out.add(os.path.basename(name)[:-3])
    return out


#: #7823 : budget, en secondes mesurées (`tests/parts/durees.json`, pilote
#: psycopg), des modules qui importent les fichiers changés du lot. Le repli
#: tient dans la prévalidation d'un gel (`FREEZE_BUDGET_S`) : le lot y passe
#: avant les contrats, jamais toute la suite.
FALLBACK_IMPORTERS_BUDGET_S = 120.0
#: durée d'un module absent de la table (même forfait que paquet-attribution)
FALLBACK_UNKNOWN_S = 60.0
#: fichiers changés dont on cherche les importateurs (une racine de graphe)
FALLBACK_IMPORTED_FILES = 40
#: #8046 : profondeur du graphe d'imports lue depuis chaque fichier changé
#: (directs, puis transitifs). Au-delà, un test est trop loin du diff pour
#: valoir sa place dans le budget d'un gel.
FALLBACK_IMPORTER_MAX_DISTANCE = 3
#: #8046 : modules visités au plus par racine (borne le coût de la lecture)
FALLBACK_IMPORTER_MAX_NODES = 500
#: #8046 : modules retenus au plus par fichier changé. Le budget mesuré seul
#: laissait partir des dizaines de modules à 0 s, dont le démarrage n'est pas
#: dans la table ; neuf couvre les directs d'un petit module et garde le lot
#: jouable dans la prévalidation d'un gel.
FALLBACK_IMPORTERS_PER_ROOT = 9
#: #8046 : délai de la lecture du graphe d'imports (git + analyse)
FALLBACK_GRAPH_TIMEOUT = 120
DURATIONS_PATH = "tests/parts/durees.json"
#: #10084 : budget, en secondes mesurées, des **témoins directs** du lot —
#: les tests qui importent un fichier changé et nomment une fonction ou une
#: classe que le diff touche. Le quota « plus court d'abord » des importateurs
#: les laissait de côté : test_7745_delta_gate et test_3220 portaient
#: l'ancienne règle de `merge_queue.review_gate` et ne sont apparus rouges
#: qu'en CI de paquet (08-09/12). Les témoins passent avec les tests du lot,
#: dans la première part, avant les importateurs et les contrats.
FALLBACK_WITNESS_BUDGET_S = 180.0
#: noms changés retenus au plus (un motif `git grep` par passage)
FALLBACK_WITNESS_SYMBOLS = 60
#: un nom plus court, ou trop commun, ne désigne rien dans les tests
FALLBACK_WITNESS_MIN_LENGTH = 4
FALLBACK_WITNESS_COMMON = frozenset({
    "main", "load", "save", "close", "open", "read", "write", "apply",
    "build", "check", "parse", "start", "stop", "update", "setUp",
    "tearDown"})
_DEF_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _own_tests(changes, tree_modules: set[str]) -> list[str]:
    """#7823 : les modules de test que le diff **propre** du lot ajoute ou change.

    Les classes P0 du plan ne suffisent plus : avec une carte de 46 h, le plan
    juge la dérive de `main` depuis la carte, et ses P0 portaient 247 modules
    que le lot ne touchait pas (#7813, 18/11)."""
    out = []
    for status, path in changes:
        name = os.path.basename(path)[:-3] if path.endswith(".py") else ""
        if status != "D" and path.startswith("tests/test") \
                and name in tree_modules and name not in out:
            out.append(name)
    return sorted(out)


def _dotted(path: str) -> str:
    """`src/ameesh/x/y.py` → `ameesh.x.y` ; `tests/support.py` → `tests.support`."""
    if not path.endswith(".py"):
        return ""
    if path.startswith("src/"):
        stem = path[len("src/"):-3]
    elif path.startswith("tests/") and not os.path.basename(path).startswith("test"):
        stem = path[:-3]
    else:
        return ""
    parts = [p for p in stem.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p) for p in parts):
        return ""
    return ".".join(parts)


def _durations(prepared: Prepared, head: str, run) -> dict[str, float]:
    """Les secondes par module de la table du candidat (psycopg), ou `{}`."""
    try:
        proc = run(["git", "-C", prepared.repo, *prevalidation.NO_REPLACE,
                    "show", "%s:%s" % (head, DURATIONS_PATH)],
                   capture_output=True, text=True)
        if getattr(proc, "returncode", 1):
            return {}
        table = json.loads(getattr(proc, "stdout", "") or "{}").get("psycopg")
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return {}
    if not isinstance(table, dict):
        return {}
    out = {}
    for name, seconds in table.items():
        try:
            out[str(name)] = float(seconds)
        except (TypeError, ValueError):
            continue
    return out


def _module_name(path: str) -> str:
    """Le nom importable d'un fichier Python de `src/` ou `tests/`, ou ``""``."""
    if not path.endswith(".py"):
        return ""
    if path.startswith("src/"):
        stem = path[len("src/"):-3]
    elif path.startswith("tests/"):
        stem = path[:-3]
    else:
        return ""
    if stem.endswith("/__init__"):
        stem = stem[:-len("/__init__")]
    parts = [part for part in stem.split("/") if part]
    if not parts or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part)
                            for part in parts):
        return ""
    return ".".join(parts)


def _import_targets(text: str, importer: str, known: set[str]) -> set[str]:
    """Les modules du SHA qu'une ligne ``import``/``from`` importe (#8046).

    Résout les imports relatifs depuis le paquet de ``importer``. Un nom
    importé n'est retenu que s'il est un module du SHA : ``from a import b``
    lie ``a.b`` quand c'est un module, sinon le module ``a`` (import de
    symbole). Il ne lie jamais ``a`` au seul prétexte que ``b`` est un module :
    le paquet lui-même n'est pas la dépendance utile, et le lier rendrait tous
    les tests importateurs d'un nom quelconque de ``a`` des importateurs
    directs du fichier changé.
    """
    line = str(text or "").strip()
    if line.startswith("from "):
        match = re.match(r"from\s+(\S+)\s+import\s+(.+)$", line)
        if not match:
            return set()
        base, names = match.group(1), match.group(2)
        names = (names.split("#", 1)[0].replace("(", "").replace(")", "")
                 .replace("\\", ""))
        if base.startswith("."):
            dots = len(base) - len(base.lstrip("."))
            rest = base[dots:]
            package = importer.rpartition(".")[0]
            for _ in range(dots - 1):
                package = package.rpartition(".")[0]
            if not package:
                return set()
            base = (package + "." + rest).strip(".") if rest else package
        targets: set[str] = set()
        submodule = False
        for name in names.split(","):
            name = name.strip().split(" as ")[0].strip()
            if not name or name == "*" \
                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                continue
            target = (base + "." + name).strip(".")
            if target in known:
                targets.add(target)
                submodule = True
        if not submodule and base in known:
            targets.add(base)
        return targets
    if line.startswith("import "):
        names = line[len("import "):].split("#", 1)[0]
        targets = set()
        for name in names.split(","):
            name = name.strip().split(" as ")[0].strip()
            if name in known and re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*", name):
                targets.add(name)
        return targets
    return set()


def _import_graph(prepared: Prepared, head: str, *,
                  deadline: Deadline | None = None
                  ) -> tuple[dict[str, set[str]], set[str]]:
    """#8046 : le graphe inverse des imports au SHA candidat.

    Une seule lecture de l'arbre (``git ls-tree``) et une seule lecture des
    lignes d'import (``git grep``) : ``rev[module]`` est l'ensemble des modules
    qui l'importent, ``known`` l'ensemble des modules du SHA. Un import sur
    plusieurs lignes, dynamique ou conditionnel n'est pas vu (même limite que
    la sélection #7823) ; la ci-full du paquet reste la preuve finale. Une
    lecture impossible rend ``({}, set())`` : le repli garde alors les seuls
    tests du diff, jamais un élargissement supposé.
    """
    if not str(getattr(prepared, "repo", "") or ""):
        return {}, set()
    bounded = prevalidation._bounded_runner(subprocess.run, deadline)
    timeout = FALLBACK_GRAPH_TIMEOUT
    if deadline is not None:
        timeout = min(timeout, max(0.0, deadline.remaining()))
    if timeout <= 0:
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé avant le graphe d'imports")
    tree = ["git", "-C", prepared.repo, *prevalidation.NO_REPLACE,
            "ls-tree", "-r", "--name-only", "-z", head]
    try:
        proc = bounded(tree, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}, set()
    if getattr(proc, "returncode", 1):
        return {}, set()
    modules = {}
    for path in (getattr(proc, "stdout", "") or "").split("\0"):
        if not path.endswith(".py"):
            continue
        module = _module_name(path)
        if module:
            modules[path] = module
    known = set(modules.values())
    grep = ["git", "-C", prepared.repo, *prevalidation.NO_REPLACE,
            "grep", "-n", "-E", r"^[[:space:]]*(import|from)[[:space:]]",
            head, "--", "*.py"]
    try:
        proc = bounded(grep, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}, known
    if getattr(proc, "returncode", 1):
        return {}, known
    rev: dict[str, set[str]] = {}
    for line in (getattr(proc, "stdout", "") or "").splitlines():
        fields = line.split(":", 3)
        if len(fields) != 4:
            continue
        importer = modules.get(fields[1])
        if not importer:
            continue
        for target in _import_targets(fields[3], importer, known):
            rev.setdefault(target, set()).add(importer)
    return rev, known


def _test_module(module: str, tree_modules: set[str]) -> str:
    """`tests.test_2820_events_rotation` → `test_2820_events_rotation`."""
    if not module.startswith("tests.test_"):
        return ""
    name = module[len("tests."):]
    return name if name in tree_modules else ""


def _importer_candidates(rev: dict[str, set[str]], roots,
                         tree_modules: set[str]) -> dict[str, dict[str, int]]:
    """#8046 : pour chaque fichier changé, ses tests importateurs et leur
    distance d'import (1 = direct, 2 et 3 = transitifs). Le parcours est borné
    en profondeur et en modules visités par racine."""
    out: dict[str, dict[str, int]] = {}
    for root in roots:
        found: dict[str, int] = {}
        seen = {root: 0}
        queue = deque([root])
        while queue and len(seen) <= FALLBACK_IMPORTER_MAX_NODES:
            node = queue.popleft()
            distance = seen[node]
            if distance >= FALLBACK_IMPORTER_MAX_DISTANCE:
                continue
            for importer in rev.get(node, ()):
                if importer in seen:
                    continue
                seen[importer] = distance + 1
                name = _test_module(importer, tree_modules)
                if name and name not in found:
                    found[name] = distance + 1
                queue.append(importer)
        out[root] = found
    return out


def _budget_importers(queues: dict[str, dict[str, int]],
                      durations: dict[str, float], taken: set[str],
                      budget: float,
                      per_root_max: int = FALLBACK_IMPORTERS_PER_ROOT
                      ) -> tuple[list[str], list[str]]:
    """#8046 : un quota par fichier changé, puis la coupe au budget global.

    Chaque racine (fichier changé) retient d'abord ses `per_root_max`
    importateurs les plus pertinents : par distance d'import (directs, puis
    transitifs), puis par durée mesurée. Une racine très importée ne peut donc
    plus consommer seule le budget avant qu'une autre, modérément importée,
    n'ait joué les siens : c'est ce qui arrivait à `test_2820_events_rotation`
    (6 s, neuvième de `housekeeping`) face aux importateurs bon marché d'un
    autre fichier dans la coupe globale de #7823.

    Le budget `budget` (secondes mesurées) reste une borne **globale** : si la
    somme des modules retenus la dépasse, les moins pertinents sont retirés
    d'abord — plus grande distance d'import, puis plus longue durée. Un
    importateur direct coûteux passe donc avant un transitif bon marché, et
    les directs courts avant les directs longs. Le reliquat n'est pas
    redistribué : il reste la marge entre la table mesurée et le run réel, qui
    l'a déjà dépassée (#7823). Rend `(ordre de jeu, noms laissés de côté)`.
    """
    live = []
    for root, found in queues.items():
        queue = []
        for name, distance in found.items():
            if name in taken:
                continue
            queue.append((distance, durations.get(name, FALLBACK_UNKNOWN_S),
                          name))
        queue.sort()
        if queue:
            live.append((root, queue))
    if not live:
        return [], []
    picked: dict[str, list[str]] = {root: [] for root, _ in live}
    owner: dict[str, str] = {}
    for root, queue in live:
        for _distance, _seconds, name in queue:
            if len(picked[root]) >= per_root_max:
                break
            if name in owner:
                continue
            owner[name] = root
            picked[root].append(name)
    #: la distance la plus courte parmi les racines qui voient le module : un
    #: test qui importe directement un fichier changé reste direct même si une
    #: autre racine ne l'atteint que par un intermédiaire.
    distance = {}
    for _root, queue in live:
        for d, _seconds, name in queue:
            if name in owner and d < distance.get(name, 99):
                distance[name] = d
    seconds = {name: durations.get(name, FALLBACK_UNKNOWN_S) for name in owner}
    spent = sum(seconds.values())
    if spent > budget + 1e-9:
        for name in sorted(owner, key=lambda n: (-distance[n], -seconds[n], n)):
            if spent <= budget + 1e-9:
                break
            picked[owner[name]].remove(name)
            del owner[name]
            spent -= seconds[name]
    # Ordre de jeu : un module de chaque racine à tour de rôle, du plus
    # pertinent au moins pertinent : un rouge du lot est vu tôt, avant que
    # les contrats ne prennent le reste du budget.
    order: list[str] = []
    index = {root: 0 for root, _ in live}
    while True:
        moved = False
        for root, _queue in live:
            if index[root] < len(picked[root]):
                order.append(picked[root][index[root]])
                index[root] += 1
                moved = True
        if not moved:
            break
    all_names = {name for _root, queue in live for _d, _s, name in queue}
    return order, sorted(all_names - set(owner))


def _importers(prepared: Prepared, head: str, changes, tree_modules: set[str],
               taken, *, deadline: Deadline | None = None
               ) -> tuple[list[str], list[str]]:
    """#7823/#8046 : le repli statique borné — les tests qui importent les
    fichiers changés du lot.

    Le graphe inverse des imports est lu au SHA candidat, puis parcouru depuis
    chaque fichier **source** changé : directs (distance 1), puis transitifs
    (2, 3). Un changement de l'infrastructure de test (`tests/support.py`)
    n'est pas une racine : ses importateurs sont presque toute la suite, que
    la CI du paquet couvre et que le budget du gel ne peut pas jouer ; les
    tests du lot restent pris par `_own_tests`. Chaque fichier changé retient
    au plus `FALLBACK_IMPORTERS_PER_ROOT` modules, par distance puis durée
    mesurée (`tests/parts/durees.json`) ; la coupe au budget global
    `FALLBACK_IMPORTERS_BUDGET_S` retire ensuite les plus éloignés, puis les
    plus longs (`_budget_importers`).
    Rend `(modules retenus dans l'ordre de jeu, noms laissés de côté)`. Un
    import sur plusieurs lignes ou dynamique n'est pas vu (la ci-full du paquet
    reste la preuve finale).
    """
    queues, durations = _importer_queues(prepared, head, changes,
                                         tree_modules, deadline=deadline)
    if not queues:
        return [], []
    return _budget_importers(
        queues, durations, set(taken), FALLBACK_IMPORTERS_BUDGET_S)


def _importer_queues(prepared: Prepared, head: str, changes,
                     tree_modules: set[str], *,
                     deadline: Deadline | None = None
                     ) -> tuple[dict[str, dict[str, int]], dict[str, float]]:
    """Les tests importateurs de chaque fichier source changé, avec leur
    distance, et la table des durées mesurées (`_importers`, `_witnesses`)."""
    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé avant les importateurs du lot")
    if not str(getattr(prepared, "repo", "") or ""):
        return {}, {}
    roots = []
    for status, path in changes:
        dotted = _dotted(path) if status != "D" else ""
        if not dotted or dotted.startswith("tests.") or dotted in roots:
            continue
        roots.append(dotted)
    roots = roots[:FALLBACK_IMPORTED_FILES]
    if not roots:
        return {}, {}
    bounded = prevalidation._bounded_runner(subprocess.run, deadline)
    durations = _durations(prepared, head, bounded)
    graph, _known = _import_graph(prepared, head, deadline=deadline)
    return _importer_candidates(graph, roots, tree_modules), durations


def _changed_symbols(prepared: Prepared, base: str, head: str, *,
                     deadline: Deadline | None = None) -> dict[str, set[str]]:
    """#10084 : `{module: {noms}}` des fonctions et classes que le diff touche.

    `git diff -U0` des fichiers source donne les lignes changées ; le fichier
    lu au SHA candidat et parsé (`ast`) donne, pour chacune, **toutes** les
    fonctions et classes qui la contiennent (classe, méthode, fonction
    englobante d'un helper imbriqué). Le contexte de hunk de git ne suffit
    pas : il nomme la classe d'une méthode, ou un helper imbriqué qui précède
    le hunk (`_verdict_family` au lieu de `review_gate`, #10062). Un retrait
    pur se lit au SHA de comparaison, où ses lignes existent encore (#10094 :
    une fin de corps retirée nomme sa fonction). Une ligne retirée
    `def x`/`class x` nomme aussi ce qu'elle retire. Un nom court ou
    commun (`FALLBACK_WITNESS_COMMON`) est écarté : il désignerait la moitié
    des tests. Une lecture impossible rend `{}` : les témoins manquent, les
    importateurs restent (jamais de rétrécissement).
    """
    if not str(getattr(prepared, "repo", "") or ""):
        return {}
    comparison = _comparison(prepared, base, head)
    if not comparison:
        return {}
    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé avant les témoins du lot")
    bounded = prevalidation._bounded_runner(subprocess.run, deadline)
    try:
        proc = bounded(["git", "-C", prepared.repo, *prevalidation.NO_REPLACE,
                        "diff", "-U0", "--no-color", "--no-renames",
                        "--no-ext-diff", comparison, head, "--", "src/"],
                       capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return {}
    if getattr(proc, "returncode", 1):
        return {}
    #: par fichier : les plages de lignes changées au SHA, celles des retraits
    #: purs au SHA de comparaison, et les noms déclarés par une ligne ajoutée
    #: ou retirée
    ranges: dict[str, list[tuple[int, int]]] = {}
    removed: dict[str, list[tuple[int, int]]] = {}
    declared: dict[str, set[str]] = {}
    path = ""
    for line in (getattr(proc, "stdout", "") or "").splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else ""
            if not _dotted(path):
                path = ""
            continue
        if not path or line.startswith("--- "):
            continue
        hunk = _HUNK_RE.match(line)
        if hunk:
            first, count = int(hunk.group(3)), int(hunk.group(4) or 1)
            if count:
                ranges.setdefault(path, []).append((first, first + count - 1))
                continue
            #: #10094 : un retrait pur (`+c,0`) n'a plus de ligne au SHA ; en
            #: fin de corps, la ligne c reste dans la fonction et c+1 la quitte.
            #: Les lignes retirées se lisent au SHA de comparaison.
            old, gone = int(hunk.group(1)), int(hunk.group(2) or 1)
            if gone:
                removed.setdefault(path, []).append((old, old + gone - 1))
            continue
        if line[:1] in "+-":
            found = _DEF_RE.match(line[1:])
            if found:
                declared.setdefault(path, set()).add(found.group(1))
    #: un nom qui est aussi un composant de module (`ameesh`, `storage`…)
    #: désignerait chaque test qui importe le paquet
    touched = set(ranges) | set(removed) | set(declared)
    components = {part for path in touched
                  for part in _dotted(path).split(".")}
    out: dict[str, set[str]] = {}
    for path in sorted(touched)[:FALLBACK_IMPORTED_FILES]:
        names = set(declared.get(path) or ())
        if ranges.get(path):
            names |= _enclosing(prepared, head, path, ranges[path], bounded)
        if removed.get(path):
            names |= _enclosing(prepared, comparison, path, removed[path],
                                bounded)
        kept = {name for name in names
                if len(name) >= FALLBACK_WITNESS_MIN_LENGTH
                and name not in FALLBACK_WITNESS_COMMON
                and name not in components
                and not (name.startswith("__") and name.endswith("__"))}
        if kept:
            out[_dotted(path)] = kept
    return out


def _enclosing(prepared: Prepared, head: str, path: str, spans, run) -> set[str]:
    """Les fonctions et classes du fichier au SHA qui recoupent une plage."""
    try:
        proc = run(["git", "-C", prepared.repo, *prevalidation.NO_REPLACE,
                    "show", "%s:%s" % (head, path)],
                   capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return set()
    if getattr(proc, "returncode", 1):
        return set()
    try:
        tree = ast.parse(getattr(proc, "stdout", "") or "")
    except (SyntaxError, ValueError):
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
            continue
        top = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        bottom = getattr(node, "end_lineno", None) or node.lineno
        for first, last in spans:
            if top <= last and first <= bottom:
                out.add(node.name)
                break
    return out


def _symbol_hits(prepared: Prepared, head: str, symbols, *,
                 deadline: Deadline | None = None) -> dict[str, dict[str, int]]:
    """#10084 : `{module de test: {nom: occurrences}}` des tests qui nomment
    un symbole changé.

    Une seule lecture `git grep -o -w` au SHA candidat sur `tests/test*.py`
    (motif ERE POSIX, #7930 : `-w` borne le mot, jamais `\\b`)."""
    names = sorted(set(symbols))[:FALLBACK_WITNESS_SYMBOLS]
    if not names:
        return {}
    bounded = prevalidation._bounded_runner(subprocess.run, deadline)
    try:
        proc = bounded(["git", "-C", prepared.repo, *prevalidation.NO_REPLACE,
                        "grep", "-o", "-w", "-E", "|".join(names), head,
                        "--", "tests/test*.py"],
                       capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return {}
    #: 1 : aucun test ne nomme un symbole changé (pas une erreur)
    if getattr(proc, "returncode", 2) not in (0, 1):
        return {}
    out: dict[str, dict[str, int]] = {}
    for line in (getattr(proc, "stdout", "") or "").splitlines():
        fields = line.split(":", 2)
        if len(fields) != 3 or not fields[1].endswith(".py"):
            continue
        counts = out.setdefault(os.path.basename(fields[1])[:-3], {})
        counts[fields[2]] = counts.get(fields[2], 0) + 1
    return out


def _witnesses(prepared: Prepared, head: str, base: str, queues,
               durations: dict[str, float], taken, *,
               deadline: Deadline | None = None
               ) -> tuple[list[str], list[dict]]:
    """#10084 : les témoins directs du lot sous `FALLBACK_WITNESS_BUDGET_S`.

    Un témoin importe un fichier changé (`queues`, distance ≤ 3, sans quota
    par racine) et nomme une fonction ou une classe que le diff de ce fichier
    touche. Ordre : distance d'import, puis secondes mesurées par citation
    d'un nom changé (le témoin qui exerce le plus la fonction pour son coût
    d'abord) ; un témoin qui ne tient plus dans le budget est laissé de
    côté et le suivant, plus court, peut encore passer. Rend `(témoins dans
    l'ordre de jeu, [{module, seconds}] laissés de côté)` : le rapport les
    nomme pour que l'auteur les joue lui-même avant le paquet."""
    if not queues:
        return [], []
    symbols = _changed_symbols(prepared, base, head, deadline=deadline)
    wanted = {root: symbols.get(root) or set() for root in queues}
    hits = _symbol_hits(prepared, head,
                        set().union(*wanted.values()), deadline=deadline)
    if not hits:
        return [], []
    distance_of: dict[str, int] = {}
    cited: dict[str, int] = {}
    for root, found in queues.items():
        for name, distance in found.items():
            if name in taken:
                continue
            counts = hits.get(name) or {}
            here = sum(counts.get(symbol, 0) for symbol in wanted[root])
            if not here:
                continue
            distance_of[name] = min(distance, distance_of.get(name, distance))
            cited[name] = max(here, cited.get(name, 0))
    order: list[str] = []
    skipped: list[dict] = []
    spent = 0.0
    for name in sorted(distance_of, key=lambda n: (
            distance_of[n],
            durations.get(n, FALLBACK_UNKNOWN_S) / cited[n], n)):
        seconds = durations.get(name, FALLBACK_UNKNOWN_S)
        if spent + seconds > FALLBACK_WITNESS_BUDGET_S + 1e-9:
            skipped.append({"module": name, "seconds": round(seconds, 1)})
            continue
        order.append(name)
        spent += seconds
    return order, skipped


def contract_fallback(prepared: Prepared, params, *, head: str, base: str,
                      deadline: Deadline | None = None) -> dict | None:
    """#3800 : sur sélection incertaine, la prévalidation joue les contrats.

    Le plan d'un lot peut retomber sur la suite complète (carte en retard,
    fichier de la cible hors socle, sélection non sûre). Refuser alors sans
    rien exécuter laissait passer des rouges de contrat déterministes jusqu'à
    la CI du paquet. Ce repli remplace le refus par un **plan contractuel**
    explicite : les modules de ``params.contracts`` (``tests/parts/toujours.txt``
    par convention), plus ``test_cluster`` et ``test_l161f_contract``, en une part
    psycopg. #3954 y ajoute les **contrats transverses** que les fichiers du
    lot rendent dus (``transverse_contracts``) et les tests du lot lui-même
    (P0 du plan) : un test d'identité changé et un contrat de l'exécuteur ne
    dépendent pas de la mesure par blocs pour être dus. Le plan écrit dans
    l'arbre porte ``fallback`` : le rapport dit la cause d'origine et les
    modules joués, il ne se lit pas comme un vert de sélection. `validate`
    retire ensuite de ce plan les tests que le guest ne peut pas exécuter
    (#4071, `GUEST_EXCLUSIONS`) ; la suite complète les garde.

    #7823 : les « tests du lot » sont ceux de son diff propre, plus les
    importateurs statiques de ses fichiers sous `FALLBACK_IMPORTERS_BUDGET_S`
    (`_importers`), jamais les P0 d'un plan jugé depuis une carte ancienne. Le
    lot passe dans une première part, les contrats dans une seconde.

    Rend le bloc ``fallback`` quand le repli a été écrit, ``None`` sinon (le
    refus d'origine reste alors la réponse). Un contrat déclaré illisible ne
    se suppose pas : pas de repli, le refus est nommé par l'appelant.
    """
    plan = getattr(prepared, "plan", None)
    path = str(getattr(prepared, "path", "") or "")
    tree = str(getattr(prepared, "tree", "") or "")
    if not isinstance(plan, dict) or not path or not tree:
        return None
    chosen = prevalidation.selection(plan, head=head, base=base)
    #: une tête déplacée n'est pas une sélection incertaine : le plan ne parle
    #: pas de la tête candidate, aucun contrat ne la prouve.
    if chosen.ok or "head-moved" in chosen.causes \
            or not (set(chosen.causes) & set(FALLBACK_CAUSES)):
        return None
    block = getattr(params, "params", params)
    declared = tuple(getattr(block, "contracts", ()) or ())
    #: #3800/N cx2 B1 : `gate_train` lit les contrats sous le bail de la cible.
    #: La lecture git doit être bornée par la même échéance que le reste du
    #: passage (`validate` borne déjà `contract_modules` ainsi) ; un
    #: `git cat-file` suspendu ne doit pas dépasser le budget global.
    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé avant la lecture des contrats")
    bounded = prevalidation._bounded_runner(subprocess.run, deadline)
    required, problem = prevalidation.contract_modules(
        declared or FALLBACK_CONTRACTS, repo=prepared.tree, head=head,
        runner=bounded)
    if problem:
        return None
    shared = plan.get("contract_plan")
    if isinstance(shared, dict) and shared.get("active"):
        from . import contract_plan
        try:
            contract_plan.consume(shared)
        except ValueError:
            return None
        required = tuple(sorted(set(required) | set(shared["contracts"])))
    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé pendant la lecture des contrats")
    #: #3954 : la déclaration des contrats transverses est relue dans l'arbre
    #: du candidat ; un module déclaré disparu rend le repli incertain (B/P2
    #: cx3), jamais silencieusement sauté.
    tree_modules = _tree_modules(prepared, head, deadline=deadline)
    if tree_modules is None:
        return None
    if transverse_contracts.problem(tree_modules):
        return None
    #: #3954 : les contrats transverses dus par les fichiers du lot, et les
    #: tests que le lot change lui-même (P0 du plan) — ils sont dus par le
    #: diff, pas par la carte, et un repli « contrats seuls » les sautait.
    #: Le plan du candidat peut déjà les nommer (`transverse`) : ils comptent
    #: même si le diff relu ci-dessous est illisible.
    known = plan.get("transverse") if isinstance(plan.get("transverse"), dict) else {}
    changes = _changed_paths(prepared, base, head, deadline=deadline)
    if changes is None:
        #: diff illisible : on ne peut pas conclure qu'aucun contrat
        #: transverse n'est dû. Les jouer tous est le seul repli conservateur
        #: (le contraire sauterait test_l107 sur un lot d'interface).
        transverse = {str(name): "diff illisible : contrat transverse joué"
                      for name in transverse_contracts.CONTRACTS}
        diff_read = False
    else:
        transverse = dict(transverse_contracts.hits(changes))
        diff_read = True
    for name, why in known.items():
        transverse.setdefault(str(name), str(why) or "plan L161f")
    #: Le plan peut déjà classer un contrat transverse en P0/P1 sans porter le
    #: champ `transverse` (sélecteur antérieur) : sa classe est une preuve
    #: suffisante, et le repli ne doit pas la perdre.
    for name, entry in (plan.get("classes") or {}).items():
        if str(name) not in transverse_contracts.CONTRACTS:
            continue
        if isinstance(entry, (list, tuple)) and entry \
                and str(entry[0]) in ("P0", "P1"):
            transverse.setdefault(str(name), "classe %s du plan" % entry[0])
    changed_tests = [str(name) for name, entry in (plan.get("classes") or {}).items()
                     if isinstance(entry, (list, tuple)) and entry
                     and str(entry[0]) == "P0"]
    #: #11572 : les modules que le plan relie à son **diff propre** (lecteurs
    #: des données changées, blocs des fichiers changés) sont dus par le diff,
    #: même classés P1. Sans eux, le repli sautait test_8549_ci_hosts sur un
    #: changement de tests/parts/toujours.txt (#11557) : rouge en CI de paquet.
    own_impact = plan.get("own_impact") if isinstance(plan.get("own_impact"), dict) else {}

    def own_readers(exclude) -> list[str]:
        out: list[str] = []
        for key, entry in own_impact.items():
            name = str(key)
            if name in exclude or name in out or name not in tree_modules:
                continue
            if isinstance(entry, (list, tuple)) and entry \
                    and str(entry[0]) in ("P0", "P1"):
                out.append(name)
        return sorted(out)

    own_diff = own_readers(set(changed_tests))
    #: #7823 : diff lu, seuls les tests que le lot change lui-même comptent.
    #: Les P0 d'un plan jugé depuis le commit de la carte portent toute la
    #: dérive de `main` (247 modules le 18/11 pour #7813) : le repli jouait
    #: alors la suite presque entière et n'aboutissait jamais dans sa borne.
    #: Un P0 garde sa place s'il nomme un fichier du diff (projet sans
    #: `tests/test*.py`) ; diff illisible, les P0 restent (élargir, jamais
    #: rétrécir en silence).
    importers: list[str] = []
    importers_skipped: list[str] = []
    witnesses: list[str] = []
    witnesses_skipped: list[dict] = []
    direct_callers: list[str] = []
    callers_over: list[dict] = []
    if changes is not None:
        changes = [(str(item[0]), str(item[1]))
                   if isinstance(item, (list, tuple)) and len(item) >= 2
                   else ("M", str(item)) for item in changes]
        stems = {os.path.splitext(path)[0] for status, path in changes
                 if status != "D"}
        own = set(_own_tests(changes, tree_modules))
        own.update(name for name in changed_tests
                   if name in stems or any(stem.endswith("/" + name)
                                           for stem in stems))
        changed_tests = sorted(own)
        #: #11572 (relecture mty-amh-impl-11, c4c12c672) : un lecteur du diff
        #: propre classé P0 par la dérive de la cible quitte `changed_tests`
        #: au filtrage ci-dessus ; `own_diff` ne l'exclut qu'après ce
        #: filtrage, avec les seuls tests que le lot change lui-même.
        own_diff = own_readers(set(changed_tests))
        taken = set(changed_tests) | set(own_diff) | set(required) | set(transverse)
        queues, durations = _importer_queues(prepared, head, changes,
                                             tree_modules, deadline=deadline)
        #: #10084 : les témoins directs d'abord, sous leur propre budget ; les
        #: importateurs bon marché se partagent ensuite le leur. Un témoin qui
        #: est aussi un contrat est promu dans la part du lot (B impl-11) :
        #: laissé dans la dernière part, il pouvait ne pas être joué avant
        #: l'échéance sans figurer dans `witnesses_skipped`.
        witnesses, witnesses_skipped = _witnesses(
            prepared, head, base, queues, durations,
            set(changed_tests) | set(own_diff), deadline=deadline)
        if queues:
            importers, importers_skipped = _budget_importers(
                queues, durations, taken | set(witnesses),
                FALLBACK_IMPORTERS_BUDGET_S)
        witnesses_skipped = [item for item in witnesses_skipped
                             if item["module"] not in importers]
        #: #11831 : les tests existants qui appellent une fonction ou une
        #: méthode du diff passent en tête de la part du lot, dans le budget
        #: des témoins, avant les tests propres du lot ; le reste est joué au
        #: gel sous `ameesh heavy` (`callers.at_freeze`).
        from . import callers as callers_mod
        comparison = (_comparison(prepared, base, head)
                      if str(getattr(prepared, "repo", "") or "") else "")
        if comparison:
            picked = callers_mod.select(
                prepared.repo, comparison, head,
                budget=FALLBACK_WITNESS_BUDGET_S, exclude=changed_tests,
                timings=durations)
            direct_callers = [name for name in picked.callers
                              if name in tree_modules]
            callers_over = picked.over
    #: #6186 : les modules de la porte et du superviseur sont un filet propre à
    #: ameesh ; l'inventaire du plan dit si le projet les porte. Sans inventaire
    #: (plan N-1), le filet historique reste appliqué.
    historical = FALLBACK_MODULES
    if isinstance(shared, dict) and shared.get("active"):
        inventory = set(shared.get("inventory") or ())
        if inventory:
            historical = tuple(name for name in FALLBACK_MODULES
                               if name in inventory)
    #: #7823 : parts jouées dans l'ordre — le lot (ses tests et, #10084, ses
    #: témoins directs), les importateurs de ses fichiers, puis les contrats.
    #: Chaque part rend son flux en finissant : un budget épuisé plus loin
    #: garde la preuve du lot, et un rouge du lot est vu avant l'échéance.
    own_part: list[str] = []
    for name in (*direct_callers, *sorted(changed_tests), *own_diff, *witnesses):
        if name not in own_part:
            own_part.append(name)
    importer_part = [name for name in dict.fromkeys(importers)
                     if name not in own_part]
    contract_part: list[str] = []
    for name in (*required, *historical, *sorted(transverse)):
        if name not in contract_part and name not in own_part \
                and name not in importer_part:
            contract_part.append(name)
    modules = own_part + importer_part + contract_part
    if not modules:
        return None
    classes = tuple(getattr(block, "classes", ()) or ())
    rank = classes[0] if classes else "P1"
    extra = bool(transverse or changed_tests or own_diff or importers or witnesses
                 or direct_callers)
    fallback = {
        "cause": chosen.causes[0],
        "causes": list(chosen.causes),
        "why": chosen.why,
        "contracts": list(required),
        "transverse": sorted(transverse),
        "changed_tests": sorted(changed_tests),
        "own_impacted": list(own_diff),
        "importers": list(importers),
        "importers_dropped": len(importers_skipped),
        "importers_skipped": list(importers_skipped),
        "witnesses": list(witnesses),
        "witnesses_skipped": list(witnesses_skipped),
        "callers": list(direct_callers),
        "callers_over": list(callers_over),
        "transverse_all": not diff_read,
        "diff": "read" if diff_read else "unreadable",
        "modules": list(modules),
    }
    plan = json.loads(json.dumps(plan))
    plan["head"] = head
    plan["fallback"] = fallback
    plan["selection"] = {
        "mode": "contract",
        "why": (("sélection incertaine (%s): contrats et tests du lot" if extra
                 else "sélection incertaine (%s): contrats seuls")
                % chosen.causes[0]),
        "modules": len(modules), "impacted": len(modules),
        "contract": len(required), "selected": len(modules), "skipped": 0,
        "impacted_estimate_s": 0.0, "total_estimate_s": 0.0,
    }
    #: `meets_canon` exige que les contrats déclarés soient dans la sélection
    #: et que les classes retenues soient exactement les modules joués.
    plan["contract"] = list(required)
    plan["classes"] = {name: [rank, "contrat (#3800)"] for name in modules}
    #: #10091 : chaque part du repli déclare la preuve qu'elle porte, pour que
    #: le rapport publie un verdict « lot » distinct du verdict « contrats ».
    #: Le lot (tests changés, témoins directs, importateurs) passe avant les
    #: contrats : son verdict reste concluant quand le budget coupe ceux-ci.
    listed = [(label, names, verdict) for label, names, verdict in
              (("psycopg lot", own_part, prevalidation.VERDICT_LOT),
               ("psycopg importateurs", importer_part, prevalidation.VERDICT_LOT),
               ("psycopg contrats", contract_part,
                prevalidation.VERDICT_CONTRACTS))
              if names]
    plan["parts"] = {
        "psycopg": [{"part": index, "of": len(listed), "label": label,
                     "modules": list(names), "estimate_s": 0.0,
                     "verdict": verdict}
                    for index, (label, names, verdict) in enumerate(listed, 1)],
        "psql": [],
    }
    if deadline is not None and deadline.expired():
        raise prevalidation.PrevalidationError(
            "run-incomplete",
            "budget de prévalidation épuisé avant l'écriture du plan de contrats")
    try:
        with open(prepared.path, "w", encoding="utf-8") as fh:
            json.dump(plan, fh, indent=1, ensure_ascii=False)
            fh.write("\n")
    except OSError:
        return None
    prepared.plan = plan
    return fallback


# --------------------------------------------------------------------------
# le run et son rapport
# --------------------------------------------------------------------------

def report_state(report: dict) -> str:
    """`green`, `red` ou `unavailable` : seul un rouge réel est un rouge.

    Un run incomplet (timeout, part sans fin, module muet), une préemption de
    la porte ou un transport perdu ne disent pas qu'un test a échoué : selon
    la décision pilote du 19/10, ils sont indisponibles et ne bloquent pas.
    #10091 : un verdict de repli rouge est un rouge réel, même nommé avant la
    fin de sa part — le run incomplet qui suit ne l'efface pas.
    """
    if report.get("ok"):
        return "green"
    verdicts = report.get("verdicts")
    if isinstance(verdicts, dict):
        for kind in (prevalidation.VERDICT_LOT, prevalidation.VERDICT_CONTRACTS):
            verdict = verdicts.get(kind)
            if isinstance(verdict, dict) and verdict.get("state") == "red":
                return "red"
    causes = set(report.get("causes") or ())
    if "run-red" in causes or report.get("outcome") == "run-red":
        return "red"
    return "unavailable"


def journal_state(report: dict) -> str:
    """#10255 : l'état que le journal du gel nomme, distinct de la preuve complète.

    ``green``/``red`` restent la preuve entière. Un verdict « lot » concluant
    dont les contrats sont coupés par la borne se dit ``lot-conclusive:
    green|red`` : le gel le mesure sans le faire passer pour un vert complet,
    la CI du paquet restant la preuve des contrats (canon §3). Tout le reste
    est ``unavailable``. Jamais un faux vert complet.
    """
    state = report_state(report)
    if state in ("green", "red"):
        return state
    verdicts = report.get("verdicts")
    if not isinstance(verdicts, dict):
        return state
    proof = verdicts.get(prevalidation.VERDICT_LOT)
    if isinstance(proof, dict) and proof.get("conclusive") \
            and str(proof.get("state") or "") in ("green", "red"):
        return "lot-conclusive: %s" % proof["state"]
    return state


def verdicts_text(verdicts: dict) -> str:
    """#10091 : les deux preuves d'un repli, le lot puis les contrats.

    Le lot se lit en premier : un lot vert reste concluant quand le budget
    épuisé coupe les contrats, et la CI complète du paquet reste la preuve de
    ceux-ci (canon §3, `meets_canon` inchangé). Un rouge du lot est nommé
    rouge, jamais noyé dans un run incomplet."""
    if not isinstance(verdicts, dict):
        return ""
    bits: list[str] = []
    for kind, label in ((prevalidation.VERDICT_LOT, "verdict lot"),
                        (prevalidation.VERDICT_CONTRACTS, "contrats")):
        verdict = verdicts.get(kind)
        if not isinstance(verdict, dict):
            continue
        state = str(verdict.get("state") or "")
        if state == "green":
            state_text = "CONCLUANT — verte"
        elif state == "red":
            state_text = "CONCLUANT — ROUGE"
        else:
            state_text = "non concluant"
        line = ("%s : %s (%d/%d module(s))"
                % (label, state_text, len(verdict.get("played") or ()),
                   len(verdict.get("modules") or ())))
        why = str(verdict.get("why") or "")
        if why and state != "green":
            line += " — " + why
        bits.append(line)
    return " ; ".join(bits)


def describe(report: dict) -> str:
    """Le refus nommé d'un rapport : verdicts, cause, tests en échec, modules muets."""
    bits: list[str] = []
    #: #10091 : les deux preuves du repli passent avant la cause globale, pour
    #: qu'un lot vert (ou rouge) ne se lise pas comme un simple timeout.
    verdicts = verdicts_text(report.get("verdicts"))
    if verdicts:
        bits.append(verdicts)
    causes = [str(c) for c in (report.get("causes") or ())]
    if causes:
        bits.append(", ".join(causes))
    failed = [str(t) for t in (report.get("failed") or ())]
    if failed:
        bits.append("tests en échec: " + ", ".join(failed[:6])
                    + (" (+%d)" % (len(failed) - 6) if len(failed) > 6 else ""))
    missing = [str(m) for m in (report.get("missing") or ())]
    #: #10084 : les modules muets dans l'ordre du plan (le lot d'abord), pas
    #: dans l'ordre alphabétique où les contrats masquaient les tests du lot.
    order = {str(m): i for i, m in enumerate(report.get("planned") or ())}
    missing.sort(key=lambda m: (order.get(m, len(order)), m))
    if missing:
        bits.append("modules non exécutés: " + ", ".join(missing[:4])
                    + (" (+%d)" % (len(missing) - 4) if len(missing) > 4 else ""))
    detail = [str(d) for d in (report.get("detail") or ())]
    if detail:
        bits.append("; ".join(detail[:3]))
    return " — ".join(bit for bit in bits if bit) or str(report.get("outcome") or "?")


def _selection_has_work(plan, params) -> bool:
    """#8537 : le plan a-t-il un module des classes du canon ou un contrat ?

    Sans module des classes déclarées ni contrat, la prévalidation n'a rien à
    prouver : réveiller un hôte pour elle annulerait #8536. Le plan de repli
    (#3800) porte, lui, ses modules en P0 dès qu'il existe. Un plan sans bloc
    `classes` lisible est laissé à `validate` : ici on ne refuse que ce qui est
    prouvé vide, jamais sur un doute."""
    if not isinstance(plan, dict):
        return True
    classes = plan.get("classes")
    if not isinstance(classes, dict):
        return True
    declared = tuple(getattr(getattr(params, "params", params),
                            "classes", ()) or ())
    expected = {str(name) for name, entry in classes.items()
                if isinstance(entry, (list, tuple)) and entry
                and str(entry[0]) in declared}
    expected |= {str(name) for name in (plan.get("contract") or ())}
    return bool(expected)


def _require_selection_work(plan, params) -> None:
    """#8537 : refuser avant le réveil une sélection prouvée hors canon.

    `validate` refait le contrôle complet avant le run distant ; ici seul le
    filtre des classes déclarées et des contrats est avancé, pour ne pas tenir
    une VM éveillée pour une sélection qui n'a rien du canon (relecture cx2).
    Un doute sur le plan n'est pas un refus : `validate` le jugera."""
    if not _selection_has_work(plan, params):
        raise prevalidation.PrevalidationError(
            "selection-unsafe",
            "aucun module des classes déclarées ni contrat dans la sélection")


def _open_demand(db, lot: int, head: str, *, deadline: Deadline | None,
                 window: float, hosts, warn=None):
    """#8537 : arme la demande de prévalidation, bornée par l'appelant.

    Rend le domaine de stockage (pour la lever), ou None quand la demande ne
    peut pas être écrite : le gel reste écrit et le run part comme avant, mais
    l'hôte ne sera pas réveillé par elle. Une écriture impossible est signalée,
    jamais fatale au gel."""
    if db is None:
        return None
    remaining = deadline.wall_remaining() if deadline is not None else float(window or 0.0)
    if remaining <= 0.0:
        return None
    try:
        from . import storage
        store = storage.of(db).prevalidation
        store.open_demand(int(lot), str(head or "").strip().lower(),
                          waiting_until=time.time() + remaining,
                          hosts=tuple(hosts or ()))
        return store
    except Exception as exc:  # noqa: BLE001 - la demande est un réveil, pas le run
        if warn is not None:
            warn("prévalidation : demande non armée — %s" % exc)
        return None


def _close_demand(store, lot: int, head: str, *, warn=None) -> None:
    """#8537 : lève la demande, quelle que soit l'issue de l'appel."""
    if store is None:
        return
    try:
        store.close_demand(int(lot), str(head or "").strip().lower())
    except Exception as exc:  # noqa: BLE001 - une demande expirée est sans effet
        if warn is not None:
            warn("prévalidation : demande non levée — %s" % exc)


def _run_hosts_annotated(prepared, params, *, host_wait: float, **kwargs):
    """#8537 : `_run_hosts`, et le temps déjà donné à l'hôte dans le refus."""
    try:
        return _run_hosts(prepared, params, **kwargs)
    except prevalidation.PrevalidationError as exc:
        if host_wait and exc.cause in TRANSPORT_OUTCOMES:
            exc.why = (("%s ; hôte attendu %ds" % (exc.why, int(host_wait)))
                       if exc.why else "hôte attendu %ds" % int(host_wait))
        raise


def _annotate_report(report, *, waited: float, host_wait: float,
                     fallback: dict | None):
    """#8537 : la preuve ne cache ni l'attente de l'hôte ni celle du créneau."""
    if not isinstance(report, dict):
        return report
    if waited:
        report.setdefault("queue_wait_s", round(waited, 1))
    if host_wait:
        report.setdefault("host_wait_s", round(host_wait, 1))
    if fallback:
        played = dict(fallback)
        if isinstance(report.get("planned"), list):
            played["modules"] = list(report["planned"])
        if "excluded" in report:
            played["excluded"] = list(report.get("excluded") or ())
        report.setdefault("fallback", played)
        report.setdefault("selection", "contract")
    return report


def run(cfg, db, lot: int, *, repo: str, head: str, base: str, project: str,
        branch: str = "", map_path: str = "", repo_slug: str = "", profile: str = "",
        record: bool = True, say=None, warn=None, executable: str = "ameesh",
        validate=None, deadline: Deadline | None = None,
        wait_host: bool = False) -> dict:
    """Le geste complet : canon, plan du candidat, run sur les hôtes, rapport.

    Les hôtes du canon sont essayés dans l'ordre quand l'indisponibilité est
    de transport (`no-vm`, porte de l'hôte, connexion perdue), jamais après un
    rouge : un rouge est un résultat, pas une raison de changer de VM. Le
    rapport est persisté après le run, hors de toute transaction ; l'échec de
    cette écriture est signalé, jamais transformé en refus (le run réel reste
    la preuve).

    `profile` nomme le profil d'offload du guest ; sans lui, le profil du
    **projet** s'applique (convention L159b : `ameesh` porte le venv et la
    base jetable). Un automatisme qui ne le nommait pas jouait le profil
    `default`, sans base : les contrats tombaient en `setUpClass` et la
    prévalidation rendait un faux rouge (#4008).

    Avec ``deadline`` (#4067), le passage — canon, carte, plan, run sur
    l'hôte, nettoyage — lit la même échéance : le job distant est annulé à
    l'échéance (``--wait-timeout``) et le geste rend ``run-incomplete``
    (« timeout ») dans le délai de l'appelant. #7161 : la prévalidation prend
    un créneau de la file heavy de l'hôte avant son travail lourd (plan,
    snapshot, run) ; le temps d'attente de ce créneau est suspendu du budget
    de travail, il n'est jamais un ``run-incomplete``, mais la commande rend
    « en file » avant la borne murale de l'appelant (``Deadline.wall``).

    #8537 : `wait_host` (le gel seulement) calcule d'abord le plan — pour ne
    pas réveiller un hôte sans sélection à jouer — puis écrit la ligne
    `waiting-host` de la demande (`open_demand`), attend le retour d'un hôte
    déclaré hors de tout créneau heavy, et la lève à sa sortie quelle que
    soit l'issue. La demande porte `waiting_until`, l'échéance réelle de
    l'appelant : interrompue, elle expire avec lui au lieu de tenir une VM
    éveillée pour rien. Le vrai rapport ou un non concluant la remplace.
    """
    profile = (profile or project or "").strip()
    params = parameters(cfg, project, deadline=deadline)
    #: #8537 : la limite déclarée au canon, lue AVANT que l'échéance de
    #: l'appelant ne remplace `timeout_seconds` par le budget restant.
    declared_wait = float(getattr(params.params, "timeout_seconds", 0) or 0.0)
    if deadline is not None:
        cap = int(getattr(params.params, "timeout_seconds", 0) or 0)
        governed = int(max(1.0, min(cap or deadline.remaining(), deadline.remaining())))
        params = Parameters(params=replace(params.params, timeout_seconds=governed),
                            repo=params.repo, commit=params.commit,
                            project=params.project, guest_hosts=params.guest_hosts)
    if not repo:
        raise prevalidation.PrevalidationError(
            "selection-unsafe", "aucun arbre ne porte la tête %s" % (head or "?")[:12])
    #: décision pilote 19/10 06:03 : un hôte local **déclaré au canon** est
    #: admis (agents-1), un poste non déclaré reste refusé. Refuser tôt évite
    #: de calculer un plan et de télécharger une carte pour un run qui ne peut
    #: pas partir.
    declared = params.hosts
    if not any(prevalidation.host_allowed(host, declared=declared)[0]
               for host in declared):
        raise prevalidation.PrevalidationError(
            "no-vm", "aucun hôte de prévalidation autorisé (%s)"
            % ", ".join(declared))
    tooling(repo, head, params, deadline=deadline)
    recurrent = seen_elsewhere(db, lot, cfg=cfg, warn=warn)
    carte, cleanup = map_for(repo_slug, repo, explicit=map_path, deadline=deadline)
    prepared = None
    demand = None
    try:
        if not wait_host:
            #: chemin historique (paquet, reprise) : plan et run dans un seul
            #: créneau heavy, aucune demande ni attente d'hôte.
            if deadline is not None and deadline.expired():
                raise _timeout_error(deadline, "avant la file heavy")
            #: #7161 : le plan, le snapshot et le run invité passent par la file
            #: des suites lourdes de l'hôte (`ameesh heavy`, L131). L'attente d'un
            #: créneau est suspendue de l'échéance : elle n'est jamais un
            #: `run-incomplete`, et le run garde le budget qu'il avait.
            with heavy_queue(cfg, "prévalidation #%d %s"
                             % (lot, (head or "?")[:12]),
                             say=say, deadline=deadline) as waited:
                if deadline is not None and deadline.expired():
                    raise _timeout_error(deadline, "avant l'arbre du SHA")
                prepared = prepare(repo, head, base, map_path=carte,
                                   plan_script=getattr(params.params, "plan_script", None)
                                   or DEFAULT_PLAN_SCRIPT,
                                   project=params.project, deadline=deadline)
                fallback = contract_fallback(prepared, params, head=head, base=base,
                                             deadline=deadline)
                if deadline is not None and deadline.expired():
                    raise _timeout_error(deadline, "avant l'hôte")
                report = _run_hosts_annotated(
                    prepared, params, host_wait=0.0, lot=lot, head=head, base=base,
                    branch=branch, profile=profile, say=say,
                    executable=executable, validate=validate,
                    deadline=deadline, recurrent=recurrent)
                _annotate_report(report, waited=waited, host_wait=0.0,
                                 fallback=fallback)
        else:
            #: #8537 : le plan d'abord, dans son créneau, pour ne pas réveiller
            #: un hôte sans sélection à jouer ; l'attente de l'hôte reste hors
            #: de tout créneau heavy.
            if deadline is not None and deadline.expired():
                raise _timeout_error(deadline, "avant la file heavy")
            with heavy_queue(cfg, "prévalidation #%d %s"
                             % (lot, (head or "?")[:12]),
                             say=say, deadline=deadline) as waited_plan:
                if deadline is not None and deadline.expired():
                    raise _timeout_error(deadline, "avant l'arbre du SHA")
                prepared = prepare(repo, head, base, map_path=carte,
                                   plan_script=getattr(params.params, "plan_script", None)
                                   or DEFAULT_PLAN_SCRIPT,
                                   project=params.project, deadline=deadline)
                fallback = contract_fallback(prepared, params, head=head, base=base,
                                             deadline=deadline)
                _require_selection_work(prepared.plan, params)
            #: la ligne `waiting-host` n'est écrite que si l'hôte est
            #: réellement arrêté : c'est la cause de réveil, pas un état du gel.
            #: Elle meurt avec cet appel, jamais avec une durée en dur.
            ready = _ready_prevalidation_hosts(db, declared)
            demand = None
            if ready is not None and not ready and declared_wait > 0:
                demand = _open_demand(db, lot, head, deadline=deadline,
                                      window=declared_wait, hosts=declared,
                                      warn=warn)
            #: sans ligne `waiting-host`, aucun réveil ne peut venir : attendre
            #: un hôte endormi ne ferait que consommer la borne de l'appelant.
            host_wait = 0.0
            if demand is not None:
                _returned, host_wait = wait_for_prevalidation_host(
                    db, declared, deadline=deadline, limit=declared_wait, say=say)
            if host_wait and deadline is not None:
                #: #7161 : attendre n'est pas travailler ; le budget de travail
                #: est suspendu du temps d'attente, jamais de la borne murale.
                deadline.pause(host_wait)
            if deadline is not None and deadline.expired():
                raise _timeout_error(deadline, "avant l'hôte")
            with heavy_queue(cfg, "prévalidation #%d %s"
                             % (lot, (head or "?")[:12]),
                             say=say, deadline=deadline) as waited_run:
                report = _run_hosts_annotated(
                    prepared, params, host_wait=host_wait, lot=lot, head=head,
                    base=base, branch=branch, profile=profile, say=say,
                    executable=executable, validate=validate,
                    deadline=deadline, recurrent=recurrent)
                _annotate_report(report, waited=waited_plan + waited_run,
                                 host_wait=host_wait, fallback=fallback)
    finally:
        _close_demand(demand, lot, head, warn=warn)
        if prepared is not None:
            prepared.close(timeout=TRAIN_CLEANUP_TIMEOUT if deadline is None
                           else max(1.0, deadline.timeout(TRAIN_CLEANUP_TIMEOUT)))
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)
    if record and db is not None \
            and str(report.get("outcome") or "") not in TRANSPORT_OUTCOMES:
        try:
            prevalidation.record(db, report)
        except Exception as exc:  # noqa: BLE001 - 0450 absente ou base en défaut
            if warn is not None:
                warn("prévalidation : rapport non persisté — %s" % exc)
    if db is not None and report.get("environment_recurrent"):
        cause_lots(cfg, db, report, project=project, warn=warn)
    return report


# --------------------------------------------------------------------------
# #7988 : le même test rouge sur plusieurs lots distincts
# --------------------------------------------------------------------------

#: source du lot de cause, un par (projet, module de test) : `work.add_or_note`
#: note les occurrences suivantes sur le lot ouvert au lieu d'en ouvrir un autre
CAUSE_SOURCE = "prevalidation-environment:%s:%s"


def _scope(cfg, item: dict | None) -> tuple[str, str] | None:
    """#7988 (B cx2/dev3) : le projet d'un lot et son dépôt **effectif**.

    Le dépôt se résout comme `ci.repo_of` : celui du ticket (`issue_ref`),
    sinon celui configuré pour le projet. `None` pour un lot illisible, sans
    projet, sans dépôt prouvé, ou porteur de paquet (il contient ses unités,
    leur rouge n'est pas indépendant du sien)."""
    if not item or packet_guard.is_packet_branch(str(item.get("branch") or "")):
        return None
    app = str(item.get("app") or "").strip()
    if not app:
        return None
    from . import plan_github
    parts = plan_github._ref_parts(item.get("issue_ref"))
    repo = parts[0] if parts and parts[0] else None
    if not repo and cfg is not None:
        try:
            repo = plan_github.settings_of(cfg).repo_for(app)
        except Exception:  # noqa: BLE001 - réglages illisibles : dépôt non prouvé
            repo = None
    if not repo:
        return None
    return app.casefold(), str(repo).strip().casefold()


def seen_elsewhere(db, lot: int, *, cfg=None, warn=None) -> dict:
    """#7988 : `{test: [lots]}` des tests rouges en prévalidation sur d'autres
    lots **du même projet et du même dépôt effectif** (`_scope`), hors
    porteurs de paquet, dans `prevalidation.RECURRENT_WINDOW_S`.

    `prevalidation_reports` est partagée par tous les projets : un test
    homonyme d'un autre projet ou dépôt ne dit rien de celui-ci. Un lot dont
    le dépôt n'est pas prouvé ne compte pas ; un porteur de paquet ou un lot
    courant sans dépôt prouvé est jugé seul. Une lecture impossible rend `{}` :
    chaque gel est alors jugé seul, comme avant, et rien n'est supposé vert."""
    if db is None or int(lot or 0) <= 0:
        return {}
    from . import storage

    def scope(number: int) -> tuple[str, str] | None:
        try:
            return _scope(cfg, work.get(db, number))
        except Exception:  # noqa: BLE001 - lot illisible : ne compte pas
            return None

    mine = scope(int(lot))
    if mine is None:
        return {}
    try:
        rows = storage.of(db).prevalidation.failures_since(
            int(lot), prevalidation.RECURRENT_WINDOW_S)
    except Exception as exc:  # noqa: BLE001 - lecture impossible : jugé seul
        if warn is not None:
            warn("prévalidation : rouges des autres lots illisibles — %s" % exc)
        return {}
    ignored = {other for other in {int(r.get("work_item_id") or 0)
                                   for r in rows or ()}
               if scope(other) != mine}
    return prevalidation.recurrent_failures(rows, int(lot), ignored=ignored)


def cause_lots(cfg, db, report: dict, *, project: str, warn=None) -> list[dict]:
    """#7988 : un lot de cause par module de test rouge sur plusieurs lots.

    Le canon §3 dit le test dépendant de l'environnement défaut du test,
    corrigé à la source : le lot le demande, et un lot déjà ouvert pour ce
    module reçoit l'occurrence en note. Une création impossible est signalée,
    jamais transformée en refus du gel."""
    lot = int(report.get("lot") or 0)
    head = str(report.get("sha") or "")[:12]
    by_module: dict[str, list[dict]] = {}
    for entry in report.get("environment_recurrent") or ():
        name = str(entry.get("test") or "")
        module = prevalidation.test_module(name) or name
        by_module.setdefault(module, []).append(entry)
    made: list[dict] = []
    for module, entries in sorted(by_module.items()):
        lots = sorted({lot} | {int(n) for e in entries for n in e.get("lots") or ()})
        cited = ", ".join("#%d" % n for n in lots)
        tests = "\n".join("- %s" % e.get("test") for e in entries)
        try:
            made.append(work.add_or_note(
                db, source=CAUSE_SOURCE % (project, module),
                occurrence="prévalidation invitée : %s encore rouge sur #%d (tête %s) ; "
                           "lots vus : %s" % (module, lot, head, cited),
                actor="ameesh", cfg=cfg, app=project, type="bug", priority=2,
                title="Prévalidation invitée : %s rouge sur %d lots distincts "
                      "(%s) — test dépendant de l'environnement"
                      % (module, len(lots), cited),
                body="Constat (#7988) : les mêmes tests sont rouges en "
                     "prévalidation invitée sur %d lots distincts (%s) ; le "
                     "rouge est classé environnement, non concluant (canon §3), "
                     "et ne retient plus ces gels.\n%s\n"
                     "Attendu : reproduire dans l'invité (#4044), nommer la "
                     "dépendance (HOME, UID, droits, binaire, minuterie…) et "
                     "corriger le test à la source ; l'exclure de l'invité "
                     "(`GUEST_EXCLUSIONS`) seulement si la dépendance est "
                     "légitime, raison écrite. Preuve : une prévalidation "
                     "invitée verte sur ces tests." % (len(lots), cited, tests),
                footprint=["tests/%s.py" % module] if module.startswith("test")
                else []))
        except Exception as exc:  # noqa: BLE001 - le lot de cause ne bloque rien
            if warn is not None:
                warn("prévalidation : lot de cause %s non ouvert — %s" % (module, exc))
    return made


def _run_hosts(prepared: Prepared, params: Parameters, *, lot: int, head: str,
               base: str, branch: str, profile: str, say, executable: str,
               validate, deadline: Deadline | None = None,
               recurrent: dict | None = None) -> dict:
    """Les hôtes déclarés, dans l'ordre, sans repli local ni après un rouge.

    Avec ``deadline`` (#2665), chaque tentative ne reçoit que le temps qui
    reste au passage ; une échéance épuisée arrête les replis multi-hôtes et
    se dit ``run-incomplete``, jamais un rouge.
    """
    check = validate or prevalidation.validate
    hosts = params.hosts
    if not hosts:
        raise prevalidation.PrevalidationError(
            "block-missing", "le bloc prevalidation du canon ne déclare aucun hôte")
    last: prevalidation.PrevalidationError | None = None
    for index, host in enumerate(hosts):
        last = None
        attempt = params
        if deadline is not None:
            if deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete",
                    "budget de prévalidation épuisé avant l'hôte %s" % host)
            cap = float(getattr(params.params, "timeout_seconds", 0) or 0)
            remaining = deadline.remaining()
            governed = int(max(1.0, min(cap or remaining, remaining)))
            attempt = Parameters(
                params=replace(params.params, timeout_seconds=governed),
                repo=params.repo, commit=params.commit, project=params.project,
                guest_hosts=params.guest_hosts)
        try:
            report = check(
                lot=lot, plan_path=prepared.path, head=head, host=host,
                params=attempt.params, base=base, repo=prepared.tree,
                published_ref=branch, profile=profile, executable=executable,
                project=attempt.project, canon_repo=attempt.repo,
                canon_commit=attempt.commit, deadline=deadline,
                **({"recurrent": recurrent} if recurrent else {}))
        except prevalidation.PrevalidationError as exc:
            if exc.cause in RETRYABLE and index + 1 < len(hosts):
                if deadline is not None and deadline.expired():
                    raise prevalidation.PrevalidationError(
                        "run-incomplete",
                        "budget de prévalidation épuisé après l'hôte %s: %s"
                        % (host, exc.why or exc.cause)) from exc
                last = exc
                continue
            raise
        if not report.get("ok") and set(report.get("causes") or ()) & set(RETRYABLE) \
                and index + 1 < len(hosts):
            if deadline is not None and deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete",
                    "budget de prévalidation épuisé après l'hôte %s" % host)
            last = prevalidation.PrevalidationError(
                (report.get("causes") or ("no-vm",))[0], describe(report))
            continue
        return report
    if last is not None:
        raise last
    raise prevalidation.PrevalidationError("no-vm", "aucun hôte de prévalidation disponible")


# --------------------------------------------------------------------------
# (a) la porte du paquet, avant l'étiquette ci-full-<sha>
# --------------------------------------------------------------------------

#: #4136 : le manifeste d'un véhicule composé par paquet-auto (sans agent)
COMPOSER_MARK = "Composeur : `scripts/paquet-auto.py`"
#: #4136 : la ligne de ses tests locaux (`_tests_summary` de paquet-auto)
COMPOSER_TESTS_RE = re.compile(
    r"^- Tests locaux : .*?(\d+) tests exécutés, (\d+) échec\(s\)", re.MULTILINE)
#: #4304/#7740 : la ligne d'un manifeste de paquet-auto déclarant ses tests
#: locaux (`TESTS_PARALLEL_LINE`). #7740 : ils sont joués avant la poussée,
#: sur le préfixe composé de chaque unité ; l'ancienne formulation (#4304,
#: après la poussée, en parallèle de la CI) reste reconnue pour les
#: manifestes déjà poussés.
COMPOSER_PARALLEL_RE = re.compile(
    r"^- Tests locaux : (?:joués par le composeur sur le préfixe composé de "
    r"chaque unité, avant la poussée \(#7740\)|joués par le composeur après "
    r"la poussée, en parallèle de la CI complète \(#4304\))", re.MULTILINE)


def composer_tested(cfg, db, item, head: str, *, repo: str = "") -> dict | None:
    """#4136 : le véhicule a-t-il été testé en local par son composeur ?

    Rend ``{"manifest": chemin, "sha": tête, "tests": n}`` quand le lot porte
    une branche ``integration/**`` et que sa tête publie le manifeste de
    paquet-auto avec des tests locaux exécutés, sans échec — ou déclarés joués
    avant la poussée sur le préfixe de chaque unité (#7740,
    ``"parallel": True``, ``tests`` 0, clé gardée pour compatibilité) —, et
    que la tête est le commit de ce manifeste ; sinon ``None``.
    Un doute (arbre absent, manifeste illisible, autre composeur, aucun test,
    un échec) ne dispense de rien : la prévalidation reste due.
    """
    from . import packet_red
    head = str(head or "").strip().lower()
    if not head or not packet_red.is_carrier(item):
        return None
    where = repository(cfg, db, item, head, explicit=repo)
    if not where:
        return None
    from . import packet_snapshot
    from .db import DbError
    try:
        receipt = packet_snapshot.lookup(db=db, checkout=where, head=head,
            branch=str(item.get("branch") or ""), package_id=int(item.get("id") or 0),
            target=item.get("branch_target") or None)
    except (packet_snapshot.SnapshotError, DbError):
        # An unreadable receipt proves nothing: the prevalidation remains due,
        # but a database outage must not break the freeze or the packet gate.
        return None
    if receipt:
        tests = receipt["payload"].get("tests") or {}
        if tests.get("status") == "parallel":
            return {"manifest": "packet-snapshot:%d" % receipt["id"], "sha": head,
                    "tests": 0, "parallel": True}
        if tests.get("status") != "success" or int(tests.get("count") or 0) <= 0:
            return None
        return {"manifest": "packet-snapshot:%d" % receipt["id"], "sha": head,
                "tests": int(tests["count"])}
    path = packet_red.manifest_name(str((item or {}).get("branch") or ""))
    try:
        text = plan_git._out(where, "show", "%s:%s" % (head, path)) or ""
        # paquet-auto gèle le commit de son manifeste : un commit posé
        # ensuite (correctif à la main) n'a pas été testé par le composeur.
        last = plan_git._out(where, "log", "-1", "--format=%H", head, "--", path) or ""
    except Exception:  # noqa: BLE001 - arbre illisible : rien n'est dispensé
        return None
    if last.strip().lower() != head:
        return None
    if COMPOSER_MARK not in text:
        return None
    if COMPOSER_PARALLEL_RE.search(text):
        return {"manifest": path, "sha": head, "tests": 0, "parallel": True}
    found = COMPOSER_TESTS_RE.search(text)
    if not found or int(found.group(1)) <= 0 or int(found.group(2)) != 0:
        return None
    return {"manifest": path, "sha": head, "tests": int(found.group(1))}


def skipped_text(tested: dict) -> str:
    """#4136 : la ligne de journal d'un véhicule dispensé (ni rouge ni indisponible)."""
    how = ("tested by its composer before the push"
           if tested.get("parallel") else "tested by the composer")
    return "%s skipped: vehicle %s (manifest %s)" % (
        JOURNAL_PREFIX, how, str(tested.get("sha") or "")[:12])


def gate_packet(cfg, db, item, decision: dict, *, repo: str = "",
                map_path: str = "", say=None, warn=None,
                deadline: Deadline | None = None) -> dict:
    """La prévalidation d'un porteur ``integration/**`` : rouge, ou état dit.

    Décision du pilote (19/10, #2644) : **seul un rouge bloque** ``ci run``.
    Une prévalidation indisponible — carte absente ou de plus de 48 h, hôte
    absent, canon sans bloc, sélection non prouvée, run incomplet — ne bloque
    jamais : l'appelant journalise le motif et pose l'étiquette. Rend donc
    toujours un état :

    * ``{"state": "green", "report": …}`` : la sélection a tourné et est verte ;
    * ``{"state": "red", "report": …}`` : un test a échoué, l'appelant refuse ;
    * ``{"state": "unavailable", "cause"/"why", "report"?}`` : rien de prouvé,
      l'appelant continue et cite le motif ;
    * ``{"state": "skipped", "manifest", "sha", "why"}`` (#4136) : véhicule
      testé en local par paquet-auto, aucun offload lancé.

    L'exception déclarée au journal du paquet n'est pas lue ici : elle
    appartient à l'appelant (packet_guard), qui choisit de ne pas bloquer.

    #4067 : le passage est borné par ``deadline`` (par défaut
    ``CALLER_BUDGET_S``) pour que ``ci run`` rende la main sous le délai du
    compositeur ; une échéance épuisée est ``unavailable`` (« timeout »).
    """
    head = str(decision.get("sha") or "").strip().lower()
    item = item or {}
    tested = composer_tested(cfg, db, item, head, repo=repo)
    if tested:
        return {"state": "skipped", **tested, "why": skipped_text(tested)}
    if deadline is None:
        deadline = caller_deadline()
    lot = int(item.get("id") or decision.get("work_item") or 0)
    where = repository(cfg, db, item, head, explicit=repo, deadline=deadline)
    if not where:
        return {"state": "unavailable", "cause": "selection-unsafe",
                "why": "aucun arbre ne porte la tête %s (--prevalidation-repo)"
                       % (head[:12] or "?")}
    try:
        report = run(cfg, db, lot, repo=where, head=head,
                     base=decision.get("base") or "",
                     project=str(item.get("app") or "ameesh"),
                     branch=str(item.get("branch") or ""), map_path=map_path,
                     repo_slug=str(decision.get("repo") or ""), say=say, warn=warn,
                     deadline=deadline)
    except prevalidation.PrevalidationError as exc:
        if exc.cause == "queued":
            #: #7161 : aucun créneau heavy dans le délai. Ce n'est pas un
            #: run-incomplete : la porte du paquet cite « en file » et
            #: laisse la CI complète rester la preuve finale.
            return {"state": "unavailable", "cause": "queued",
                    "why": "prévalidation en file : %s" % exc.why}
        return {"state": "unavailable", "cause": exc.cause,
                "why": _timed_out(deadline, exc.why)}
    except Exception as exc:  # noqa: BLE001 - une indisponibilité, jamais un vert
        why = "%s: %s" % (type(exc).__name__, str(exc)[:300])
        if deadline.expired():
            return {"state": "unavailable", "cause": "run-incomplete",
                    "why": _timed_out(deadline, why)}
        return {"state": "unavailable", "cause": "selection-unsafe", "why": why}
    state = report_state(report)
    if state == "green":
        return {"state": "green", "report": report}
    if state == "red":
        return {"state": "red", "report": report, "why": describe(report),
                "verdicts": report.get("verdicts")}
    return {"state": "unavailable",
            "cause": (report.get("causes") or ("run-incomplete",))[0],
            "why": _timed_out(deadline, describe(report)), "report": report,
            #: #10091 : le porteur cite le verdict du lot, distinct des contrats.
            "verdicts": report.get("verdicts")}


# --------------------------------------------------------------------------
# (b) le gel : résultat attaché, jamais bloquant
# --------------------------------------------------------------------------

def _modules_fingerprint(missing, verdicts=None) -> str:
    """Jeton stable de la liste des modules non exécutés (#4769).

    Le journal déduplique une indisponibilité par (lot, cause). Pour
    ``run-incomplete``, cette clé masquait aussi la liste des modules d'une
    tête ultérieure. Le jeton, ajouté à la note, permet de comparer la liste
    au dernier constat de la cause sans citer la tête : une nouvelle liste
    écrit sa ligne, la même liste (même ordre ou non) n'ajoute rien.

    #10091 : les états des deux verdicts du repli font partie du jeton. Une
    tête dont la preuve du lot passe de non concluante à verte (ou à rouge)
    est un fait nouveau, même si les mêmes contrats manquent au budget.
    """
    modules = sorted({str(m) for m in (missing or ())})
    states = []
    if isinstance(verdicts, dict):
        for kind in (prevalidation.VERDICT_LOT,
                     prevalidation.VERDICT_CONTRACTS):
            verdict = verdicts.get(kind)
            if isinstance(verdict, dict):
                states.append("%s:%s" % (kind, str(verdict.get("state") or "")))
    digest = hashlib.sha256(
        "\n".join(modules + states).encode("utf-8")).hexdigest()[:12]
    return "[modules %d:%s]" % (len(modules), digest)


def _journal(db, lot: int, text: str, *, key: str = "",
             fingerprint: str = "") -> None:
    """Une note de journal, au mieux : le gel ne dépend jamais d'elle.

    #4758 : ``once=True`` ne déduplique que le texte exact. Une note
    d'indisponibilité qui cite la tête ou le chemin du dépôt change à chaque
    gel et revient donc à chaque fois. ``key`` est la clé stable du couple
    (lot, cause), sans SHA ni chemin : quand une note du lot commence déjà par
    elle, rien n'est réécrit. Une lecture impossible n'empêche jamais la note.

    #4769 : ``fingerprint`` (la liste des modules non exécutés) rend la cause
    ``run-incomplete`` de nouveau visible quand cette liste change. La
    déduplication reste celle de la cause tant que le dernier constat porte le
    même jeton ; une liste différente écrit une ligne à sa tête.
    """
    if db is None:
        return
    try:
        if key:
            try:
                noted = work.events_noted(db, int(lot), key)
            except Exception:  # noqa: BLE001 - clé illisible : la note passe
                noted = []
            if noted:
                if not fingerprint:
                    return
                last = noted[-1]
                last = (str(last.get("note") or "")
                        if isinstance(last, dict) else "")
                if fingerprint in last:
                    return
        work.note(db, int(lot), text, actor="ameesh", once=True)
    except Exception:  # noqa: BLE001 - une note ne bloque pas un gel
        pass


def after_freeze(cfg, db, lot: int, sha: str, *, repo: str = "",
                 map_path: str = "", say=None, warn=None,
                 deadline: Deadline | None = None) -> dict:
    """La prévalidation du gel, après que le jalon ``frozen`` est écrit.

    Le résultat est attaché à la tête gelée dans ``prevalidation_reports`` et
    résumé au journal. Un rouge, une sélection non prouvée, une indisponibilité
    ou un dépôt sans outillage (#8321) ne défont pas le gel : il est déjà
    écrit, et ce geste ne lève pas. Rend
    ``{"state": "green"|"red"|"unavailable"|"skipped", ...}``.

    #4067 : borné par ``deadline`` (par défaut ``CALLER_BUDGET_S``), pour que
    ``work milestone frozen`` rende la main sous le délai du compositeur.
    """
    if deadline is None:
        deadline = caller_deadline()
    try:
        return _after_freeze(cfg, db, lot, sha, repo=repo, map_path=map_path,
                             say=say, warn=warn, deadline=deadline)
    except Exception as exc:  # noqa: BLE001 - le gel est déjà écrit, rien ne le défait
        why = _timed_out(deadline, "%s: %s" % (type(exc).__name__, str(exc)[:300]))
        _journal(db, lot, "%s unavailable: %s" % (JOURNAL_PREFIX, why))
        return {"state": "unavailable", "why": why}


def freeze_line(outcome: dict | None) -> str:
    """#7823 : ce que la commande de gel affiche de sa prévalidation.

    Une prévalidation non concluante ne doit pas passer pour une absence de
    tests : le gel dit combien de modules prévus ont réellement tourné, et
    que les tests impactés du lot restent à jouer avant le paquet.
    #10091 : un repli affiche ses deux verdicts ; un lot vert reste concluant
    sous des contrats coupés par le budget, dont la CI du paquet reste la
    preuve. Un lot non concluant garde le conseil de jouer ses tests."""
    if not isinstance(outcome, dict):
        return ""
    state = str(outcome.get("state") or "")
    report = outcome.get("report") if isinstance(outcome.get("report"), dict) else {}
    ran = len(report.get("modules") or ())
    planned = len(report.get("planned") or ())
    played = (" (%d/%d module(s) joué(s))" % (ran, planned)) if planned else ""
    verdicts = report.get("verdicts")
    both = verdicts_text(verdicts)
    if state == "green":
        return "prevalidation: verte%s%s" % (
            played, (" — " + both) if both else "")
    if state == "red":
        return "prevalidation: ROUGE%s — %s" % (played, describe(report))
    if state == "unavailable":
        why = describe(report) if report else str(outcome.get("why") or "")
        lot = (verdicts.get(prevalidation.VERDICT_LOT)
               if isinstance(verdicts, dict) else None)
        if isinstance(lot, dict) and lot.get("state") == "green":
            return ("prevalidation: %s — la CI complète du paquet reste la "
                    "preuve des contrats%s" % (both, played))
        if both:
            return ("prevalidation: NON CONCLUANTE%s — %s ; les tests impactés "
                    "du lot n'ont pas été prouvés avant le paquet ; à jouer "
                    "localement (`ameesh work prevalidate`)" % (played, both))
        return ("prevalidation: NON CONCLUANTE%s — les tests impactés du lot "
                "n'ont pas été prouvés avant le paquet ; à jouer localement "
                "(`ameesh work prevalidate`) : %s" % (played, why[:400]))
    if state in ("queued", "skipped"):
        return "prevalidation: %s — %s" % (
            "en file" if state == "queued" else "sautée",
            str(outcome.get("why") or "")[:300])
    return ""


def _repo_slug(cfg, item) -> str:
    """`owner/name` du lot pour l'artefact carte, ou ``""`` (pas de réseau)."""
    try:
        from . import ci
        return ci.repo_of(cfg, dict(item or {}), repo="") or ""
    except Exception:  # noqa: BLE001 - sans dépôt GitHub, pas d'artefact carte
        return ""


def _after_freeze(cfg, db, lot: int, sha: str, *, repo: str = "",
                  map_path: str = "", say=None, warn=None,
                  deadline: Deadline | None = None) -> dict:
    item = work.get(db, int(lot)) if db is not None else None
    if item is None:
        return {"state": "unavailable", "why": "lot inconnu"}
    head = str(sha or "").strip().lower()
    if not head:
        _journal(db, lot, "%s unavailable: gel sans --sha" % JOURNAL_PREFIX)
        return {"state": "unavailable", "why": "gel sans --sha"}
    tested = composer_tested(cfg, db, item, head, repo=repo)
    if tested:
        _journal(db, lot, skipped_text(tested))
        return {"state": "skipped", **tested, "why": skipped_text(tested)}
    where = repository(cfg, db, item, head, explicit=repo, deadline=deadline)
    if not where:
        key = "%s unavailable: aucun arbre ne porte" % JOURNAL_PREFIX
        _journal(db, lot, "%s %s" % (key, head[:12]), key=key)
        return {"state": "unavailable", "why": "aucun arbre ne porte la tête"}
    base = target_base(where, item)
    if not base:
        _journal(db, lot, "%s unavailable: cible du lot illisible (%s)"
                 % (JOURNAL_PREFIX, item.get("branch_target") or "main"))
        return {"state": "unavailable", "why": "cible illisible"}
    try:
        report = run(cfg, db, lot, repo=where, head=head, base=base,
                     project=str(item.get("app") or "ameesh"),
                     branch=str(item.get("branch") or ""), map_path=map_path,
                     repo_slug=_repo_slug(cfg, item), say=say, warn=warn,
                     deadline=deadline, wait_host=True)
    except prevalidation.PrevalidationError as exc:
        if exc.cause == "queued":
            #: #7161 : le gel attend un créneau heavy ; il est déjà écrit et
            #: n'est pas défait. « en file » n'est pas un run-incomplete.
            key = "%s en file" % JOURNAL_PREFIX
            _journal(db, lot, "%s: %s" % (key, exc.why), key=key)
            return {"state": "queued", "cause": "queued", "why": exc.why}
        if exc.cause == "tooling-missing":
            #: #8321 : un dépôt qui ne porte ni plan ni lanceur n'a rien à
            #: jouer : le gel le dit « sautée », jamais « non concluante », et
            #: ne renvoie pas vers `ameesh work prevalidate` pour un test qui
            #: n'existe pas.
            key = "%s skipped: %s" % (JOURNAL_PREFIX, exc.cause)
            _journal(db, lot, "%s — project not tooled: %s" % (key, exc.why),
                     key=key)
            return {"state": "skipped", "cause": exc.cause,
                    "why": "projet non outillé : %s" % exc.why}
        why = _timed_out(deadline, exc.why)
        key = "%s unavailable: %s" % (JOURNAL_PREFIX, exc.cause)
        text = "%s%s" % (key, (" — " + why) if why else "")
        _journal(db, lot, text, key=key)
        return {"state": "unavailable", "cause": exc.cause, "why": why}
    state = report_state(report)
    named = journal_state(report)
    why = describe(report)
    wait = report.get("queue_wait_s")
    suffix = (" (en file %ss)" % wait) if wait else ""
    if named.startswith("lot-conclusive: "):
        #: #10255 : la preuve du lot conclut, les contrats sont coupés par la
        #: borne. Le journal nomme ce fait à part — jamais un faux vert complet
        #: — et l'écrit une fois par tête gelée, comme un vert ou un rouge.
        _journal(db, lot, "%s %s %s: %s%s"
                 % (JOURNAL_PREFIX, named, head[:12], why, suffix))
    elif state == "unavailable":
        why = _timed_out(deadline, why)
        cause = (report.get("causes") or ("run-incomplete",))[0]
        key = "%s unavailable: %s" % (JOURNAL_PREFIX, cause)
        fingerprint = ""
        if cause == "run-incomplete" and report.get("missing"):
            fingerprint = _modules_fingerprint(report.get("missing"),
                                               report.get("verdicts"))
            _journal(db, lot, "%s %s — tête %s: %s%s"
                     % (key, fingerprint, head[:12], why, suffix),
                     key=key, fingerprint=fingerprint)
        else:
            _journal(db, lot, "%s — tête %s: %s%s" % (key, head[:12], why, suffix),
                     key=key)
    else:
        _journal(db, lot, "%s %s %s: %s%s"
                 % (JOURNAL_PREFIX, state, head[:12], why, suffix))
    return {"state": state, "report": report,
            "verdicts": report.get("verdicts")}


# --------------------------------------------------------------------------
# (c) le train, avant sa publication
# --------------------------------------------------------------------------

def gate_train(cfg, *, repo: str, head: str, base: str, canon_repo: str = "",
               canon_commit: str = "", project: str = "ameesh",
               repo_slug: str = "", map_path: str = "",
               say=None, warn=None, clock=None) -> dict:
    """La prévalidation de la composition, avant ``train_git.publish``.

    Un rouge lève ``PrevalidationError`` : rien n'est publié. Une
    indisponibilité (canon sans bloc, VM absente, plan non prouvé) est
    journalisée par l'appelant et ne bloque pas : la CI complète du paquet
    reste la preuve finale, et le train ne s'arrête pas sur une VM muette.
    Il n'y a pas de lot de paquet à ce stade : le rapport (lot 0) n'est pas
    persisté dans ``prevalidation_reports``.

    Le passage entier est borné sous ``land.LOCK_TTL_S`` (#2665) : carte,
    préparation, replis multi-hôtes et nettoyage lisent une même échéance
    monotone, avec la marge gardée pour relire et publier. Une échéance
    épuisée est une indisponibilité ``run-incomplete``, jamais un rouge.
    """
    if not repo:
        return {"state": "unavailable", "why": "dépôt du train inconnu"}
    deadline = train_deadline(clock or time.monotonic)
    try:
        params = parameters(cfg, project, canon_repo=canon_repo,
                            canon_commit=canon_commit, deadline=deadline)
        declared = params.hosts
        if not any(prevalidation.host_allowed(host, declared=declared)[0]
                   for host in declared):
            return {"state": "unavailable", "cause": "no-vm",
                    "why": "aucun hôte de prévalidation autorisé (%s)"
                           % ", ".join(declared)}
        governed = min(int(getattr(params.params, "timeout_seconds", 0) or 0),
                       TRAIN_RUN_TIMEOUT)
        params = Parameters(params=replace(params.params, timeout_seconds=governed),
                            repo=params.repo, commit=params.commit,
                            project=params.project, guest_hosts=params.guest_hosts)
        tooling(repo, head, params, deadline=deadline)
        carte, cleanup = map_for(repo_slug, repo, explicit=map_path,
                                 deadline=deadline)
        if deadline.expired():
            raise prevalidation.PrevalidationError(
                "run-incomplete", "budget de prévalidation épuisé avant l'arbre du SHA")
        prepared = None
        try:
            prepared = prepare(repo, head, base, map_path=carte,
                               plan_script=getattr(params.params, "plan_script", None)
                               or DEFAULT_PLAN_SCRIPT,
                               project=params.project,
                               timeout=TRAIN_PLAN_TIMEOUT, deadline=deadline)
            fallback = contract_fallback(prepared, params, head=head, base=base,
                                         deadline=deadline)
            if deadline.expired():
                raise prevalidation.PrevalidationError(
                    "run-incomplete", "budget de prévalidation épuisé avant l'hôte")
            report = _run_hosts(prepared, params, lot=0, head=head, base=base,
                                branch="", profile=project, say=say,
                                executable="ameesh", validate=None,
                                deadline=deadline)
            if fallback:
                report.setdefault("fallback", fallback)
                report.setdefault("selection", "contract")
        finally:
            if prepared is not None:
                prepared.close(timeout=deadline.timeout(TRAIN_CLEANUP_TIMEOUT))
            if cleanup:
                shutil.rmtree(cleanup, ignore_errors=True)
    except prevalidation.PrevalidationError as exc:
        # #2644/#4073 : un rouge levé (rapport, hôte ou contrat) n'est pas une
        # indisponibilité ; le train ne publie pas.
        if exc.cause == "run-red":
            raise
        return {"state": "unavailable", "cause": exc.cause,
                "why": _timed_out(deadline, exc.why)}
    except Exception as exc:  # noqa: BLE001 - panne d'outillage : indisponible
        return {"state": "unavailable", "cause": "internal",
                "why": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
    state = report_state(report)
    if state == "red":
        raise prevalidation.PrevalidationError("run-red", describe(report))
    if state == "unavailable":
        return {"state": "unavailable",
                "cause": (report.get("causes") or ("run-incomplete",))[0],
                "why": describe(report), "report": report}
    if deadline.expired():
        return {"state": "unavailable", "cause": "run-incomplete",
                "why": "budget de prévalidation épuisé avant publication",
                "report": report}
    return {"state": "green", "report": report}
