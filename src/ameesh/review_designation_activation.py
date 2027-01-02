# SPDX-License-Identifier: AGPL-3.0-only
"""#2447 — activate the reviewer designation at the `frozen` milestone.

`review_designation` selects reviewers without I/O, `review_designation_pg`
writes the designation and its mails in one transaction. This module is the
missing caller: it turns a `frozen` milestone into the inputs of the selection
and calls the port **inside the milestone transaction**
(`PgPort(tx, after_commit=threads)`), so the freeze and its designation are one
fact.

Inputs, all from machine sources (never a note, an assignment or a name):

- **policy**: `mechanics.load(repo, commit, project)` at the exact audited
  canon commit (`canon_state.last_good_commit` when the host has one, the
  configured ref otherwise). `train_reviews` gives the rules, `reviews.*` the
  model families; a missing or malformed policy designates nobody — it is
  reported, never guessed;
- **frozen diff**: `merge-base(target, frozen_sha)..frozen_sha`, target read
  from `branch_target`, the project's configured target, then `origin/HEAD`.
  The repository is the assignee's checkout, the host's radar repository, the
  process cwd, then (#2561) a worktree tracked by housekeeping or a sibling of
  those paths named after the lot/agent — the freeze command may run from the
  agent's session directory, another repository. The exact SHA and the issue's
  repository origin decide. The exact target branch is refreshed outside the
  freeze transaction and pinned to a commit for the whole reading (#3250);
- **authors**: the lot's assignee at freeze (`review_lot._author_at_freeze`,
  the historical turn trace, the same reference family as the merge gate) and
  every commit of the frozen range through its exact provenance receipt
  (#1465). A designated reviewer's correction is an authored commit of the
  head, whatever its size (#2888): it makes their family an author, and the
  §2 threshold only decides whether the correction should have been pushed at
  all (too big or a design change returns to the author). The authors of the
  lot's earlier freezes whose content subsists stay authors (#2924): an
  identical-content history rewrite does not make their family independent.
  #9758: the reference's historical family does not attach to a current commit
  that carries its own family (reviewer cx2's finding).
  A commit without a receipt is attributed by its agent committer's session
  family in the turn journal (`review_authors`, #2681): the reference author
  stays the author, a designated reviewer's fix remains their correction and an
  author; any other commit makes the designation wait, because an unknown
  family cannot prove independence. #2721 names that fallback in the mark
  (`proof: turn-journal`, `fallback_commits`), never as an exact receipt;
  #4343 : quand le lot déclare un prérequis (`work dependencies`) dont une tête
  gelée précède sa tête, la lecture d'auteurs commence à cette tête : les
  commits du parent sont relus dans le parent, et leur provenance inconnue ne
  bloque pas l'enfant;
- **candidates**: the registry rows of the lot's project, real session family
  only (`registry.live_harness`), availability and open-lot load;
- **pilot**: the project's `orchestrateur` in the canon, when registered; an
  empty notify is handled by the port (#1634: the freeze is kept, the
  notification is journaled as undeliverable).

Failure policy: a *data* problem (no repository, no canon policy, unreadable
evidence) never cancels the freeze — it is journaled once per freeze and the
pilot is mailed when one is known. A failed designation admits nothing: the
lot keeps its manual path (`ameesh work reviewer`), which remains the
journaled exception. The adapter also catches unexpected selection errors and
records them rather than losing a freeze to a designation bug; database
errors still cancel the milestone with it (the transaction is the guarantee).

A **light** lot has no pre-merge reviewer: canon §2 gives it tests and CI before
merge, and the other-family review after merge. The freeze journals that
outcome once (`review-designation-none:<lot>:<freeze>:`) so the absence of a
reviewer is explained, never mistaken for a failed designation (#2561).

Outside the hook, the same inputs feed the recovery path used by
`ameesh work reviewers <lot> --apply`: it replays the latest freeze, so a
capacity or canon problem fixed later can still designate the same head. The
runner also retries the journaled unavailable freezes after a successful canon
sync (`retry_pending`, bounded and idempotent), so the command is optional and
an older pilot installation is no obstacle. #3328: the same runner pass
reattributes a seat whose designated reviewer became unreachable (host closed,
stopped/dead): the same freeze is replayed with the host evidence, the move is
journaled once per (freeze, unreachable names), and the pilot gets the capacity
alert when no replacement family can be designated. #4757 (decision
mesh-design of 30/10 14:4xZ, amending #3328): a **manual** seat unreachable
past its §9 `green_verdict` deadline, without a verdict on the head, goes to a
reviewer of the same family, once per freeze (`reseat_manual`).
"""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle

import json
import os
import re
import subprocess
import sys
import time
import dataclasses
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional, Sequence

from . import alert_briefs
from . import canon as canon_mod
from . import canon_lowering
from . import db as db_mod
from . import lot_class, mechanics, plan_git, registry, review
from . import review_designation as rd
from . import review_designation_pg as pg
from . import review_authors, review_exclusion, review_floor, review_target, storage, work
from . import slo as slo_mod

#: the sender of the journal notes and automatic mails
SENDER = pg.SENDER
#: journal prefix of a policy/evidence problem: one note per freeze
UNAVAILABLE_PREFIX = "review-designation-unavailable:"
#: journal prefix of a designation deferred until after the verdict report
#: (#5481): `<lot>:<freeze>:`. The executor pass replays the report then the
#: designation if the CLI that froze was interrupted before either.
DEFERRED_PREFIX = "review-designation-deferred:"
#: a deferred marker is left to its CLI for this long before recovery acts
DEFERRED_GRACE_S = 300.0
#: lots scanned by the deferred recovery pass (the same bound as the carry pass)
DEFERRED_SWEEP = 1000
#: journal prefix of a light/no-review outcome: one note per freeze (#2561)
NONE_PREFIX = "review-designation-none:"
#: journal prefix of a floor completion (#3557): `<lot>:<freeze>:<floor>:`. One
#: note per (freeze, floor): a replay that finds the seats already kept writes
#: nothing, and a waiting outcome cannot be re-noted by a concurrent pass.
FLOOR_PREFIX = "review-designation-floor:"
#: journal prefix of a manual designation that covers the required reviews
#: (#3596): the retry queue treats it as final without re-reading the policy
MANUAL_PREFIX = "review-designation-manual:"
#: journal prefix of an unreadable mark ignored by the reviewer load (#3047):
#: the line names the offending lot and the id of the note it ignored
UNREADABLE_PREFIX = "review-designation-unreadable:"
#: journal prefix of a reviewer profile that cannot be read (#4779):
#: `<agent>:<reason>:`. One note per (agent, reason) on the lot: the refusal
#: is a fact, and a replay must not write it again.
PROFILE_UNREADABLE_PREFIX = "review-profile-unreadable:"
#: the first release that carries `ameesh work reviewers` (#2447)
RECOVERY_FROM = "1.12.0"
#: why a light lot keeps no pre-merge reviewer (canon §2, full table)
LIGHT_WHY = ("light lot: no pre-merge reviewer is due (the other-family review"
             " happens after merge)")
#: why an empty frozen diff keeps no reviewer
NO_PATH_WHY = "no changed path: no review due"


def _empty_range_why(lot: int, head: str) -> str:
    """#11828 : `base == head` (plage gelée vide) ne désigne aucun relecteur.

    Le lot n'a aucun commit propre : la désignation se route vers sa preuve de
    livraison (`work close --delivered`) au lieu de convoquer des relecteurs
    sur un diff vide (cas #11799, gel #61764)."""
    return ("empty-diff: base == head (%s): no changed path, no review is due — "
            "route to the delivery proof instead of designating reviewers: "
            "ameesh work close %d --delivered --sha %s"
            % (str(head or ""), int(lot), str(head or "")))


def _empty_range_refusal(lot: int, head: str) -> str:
    """#11828 : refus du gel dont la base égale la tête (plage vide)."""
    return ("freeze refused (already-in-target, empty-diff): base == head (%s): "
            "the frozen head carries no own commit, no review is due — for a "
            "production or delivery lot close it with its delivery proof: "
            "ameesh work close %d --delivered --sha %s; otherwise push the lot's "
            "commit and freeze its head (#11828)"
            % (str(head or ""), int(lot), str(head or "")))


def _none_why(inputs) -> str:
    """Motif NONE d'une désignation sans relecteur (#11828)."""
    if getattr(inputs, "base_equals_head", False):
        lot = int((getattr(inputs, "item", {}) or {}).get("id") or 0)
        head = str((getattr(inputs, "freeze", {}) or {}).get("sha") or "")
        return _empty_range_why(lot, head)
    return LIGHT_WHY if getattr(inputs, "paths", None) else NO_PATH_WHY


#: journal line of the waiver posed on a vehicle without own delta (#4109)
VEHICLE_WAIVER_EVENT = ("verdict not required: vehicle without own delta, members "
                        "reviewed (#1979, #4109)")
#: a frozen range longer than this is not read in one selection (bounded work)
MAX_COMMITS = 500
#: #2681 : le seuil et la lecture des auteurs sont celles de la porte et du
#: train (`review_authors`), pas une seconde règle locale.
REVIEWER_FIX_LINES = review_authors.REVIEWER_FIX_LINES
DESIGN_PREFIXES = review_authors.DESIGN_PREFIXES

#: a run of `retry_pending` reads at most this many unavailable notes
RETRY_SCAN = 200
#: and retries at most this many lots
RETRY_LIMIT = 20
#: the retry queue's cursor, under the host state directory (#2561): the last
#: unavailable note examined. A pass resumes after it and wraps at the end, so
#: the same recent lots cannot take every pass's slots and starve the older
#: ones (a resolved lot is skipped, not counted against the pass's budget).
RETRY_CURSOR = "review-designation-retry.cursor"
#: a missing frozen head is fetched from the lot's origin at most this often
FETCH_TRIES = 2
#: and each fetch is bounded (network is not allowed to hold the freeze)
FETCH_TIMEOUT = 10.0
#: #6735 : clones d'une autre origine sondés au plus pour un gel compagnon
#: sans marque (chaque sonde est locale et bornée à PROBE_TIMEOUT_S).
COMPANION_PROBES = 8

_RETRY_NOTE = re.compile(r"^review-designation-unavailable:(\d+):(\d+):")
_SHA_TEXT = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")


def enabled(cfg) -> bool:
    """True when the host reads a canon: the activation has a policy to obey."""
    return bool(cfg is not None and str(getattr(cfg, "canon", "") or "").strip())


class ActivationError(Exception):
    """The designation cannot be prepared from the machine inputs."""


@dataclass(frozen=True)
class Unavailable:
    """An expected reason not to designate: journaled, never guessed."""

    why: str
    #: no canon configured at all: a bench/host without a canon is silent
    silent: bool = False
    #: #7941 : la forge a prouvé que la cible a disparu (ls-remote sans la ref).
    #: Un échec transitoire (réseau, forge muette) reste à False et se réessaie
    #: sans alerter ; un échec terminal se note une fois par gel.
    terminal: bool = False


@dataclass(frozen=True)
class Policy:
    """The canon policy at one exact commit, with the need of the frozen diff."""

    rules: tuple
    families: tuple
    risk: str
    required: int
    ref: str
    commit: str
    source: str
    #: #3554 : la comparaison base/tête d'un lot du canon, quand elle conclut
    #: à une baisse d'exigence (`required` vaut alors au moins 2)
    canon_lowering: Optional[dict] = None
    #: #3742 : les drapeaux d'indépendance compilés au même commit que les
    #: familles, sous la forme `(exclude_author_family, distinct_families)`.
    #: Le tuple n'est pas un littéral mécanique recopié : les deux valeurs
    #: viennent du document compilé, lues par `_policy`. Vide (lecture qui n'a
    #: pas de politique, `required == 0`) : le gel n'a rien à en faire.
    review_independence: tuple = ()
    #: #6661 : le compte lu de la seule politique (barème, plancher léger,
    #: porte critique), avant la baisse de canon et le plancher du pilote ;
    #: None quand aucune politique n'a été lue
    policy_required: Optional[int] = None
    #: #6661 : le plancher posé par le pilote (`review_floor`) lu à ce gel
    floor: int = 0
    production_floor: bool = False


@dataclass
class Inputs:
    """Everything the selection needs, read once from the machine sources."""

    item: dict
    freeze: dict
    repo: str
    base: str
    paths: list
    commits: list
    policy: Policy
    authors: list
    unknown_authors: list
    #: designated reviewers' small first-round corrections (#2739): they are
    #: authors of the head (#2888), so their family is excluded; the list keeps
    #: their exact names for the personal exclusion and the trace
    correctors: list
    candidates: list
    notify: str
    #: #10283 : agents dont les derniers tours 0/0 ont une fin qui prouve
    #: qu'ils n'ont rien produit ; ils ne sont pas candidats et leurs sièges
    #: manuels ne couvrent pas ce gel.
    unproductive: tuple = ()
    #: #10506 : preuve de vie d'un exécuteur lue avec le vivier ; `prepare` la
    #: pose toujours. Sans elle (témoins qui construisent `Inputs` à la main),
    #: le contrôle n'est pas appliqué ; avec elle, une ligne sans preuve n'est
    #: ni candidate ni siège manuel couvrant.
    runner_liveness: Optional[rd.RunnerLiveness] = None
    manual: list = field(default_factory=list)
    #: the manual reviewers that prove an independent family (#2627)
    manual_seats: list = field(default_factory=list)
    #: #4582 : les acteurs qui ont déjà un verdict sur la tête gelée (SHA
    #: identique ou préfixe) : un siège manuel qui y figure n'est pas relancé.
    answered: tuple = ()
    #: #10206 : les sièges dont le **dernier** verdict sur la tête gelée est
    #: `ok` (un verdict reporté en est un : `verdict_carry` copie le jalon),
    #: `{name, family}`. La porte compte ce verdict ; la désignation doit
    #: compter son siège, même quand la famille n'a aucun candidat vivant au
    #: gel. `answered` reste la liste de tous les acteurs entendus.
    answered_seats: list = field(default_factory=list)
    #: #10206 : la classe de la tête exige-t-elle le reçu exact d'un verdict
    #: (`merge_queue` en classe sensible) ? Lu une fois dans `prepare`, réutilisé
    #: sous le verrou : `_fresh_prepared` ne relit pas la classe (lecture Git).
    receipts_required: bool = False
    #: the raw `-none` waiver of the lot (`work reviewer --no-verdict`)
    waiver: bool = False
    #: {family: advance in points over its plan pace} (#2668); empty when no
    #: gauge reading is current, which leaves the load to decide
    advances: dict = field(default_factory=dict)
    #: #3742 : SHA attribués à chaque acteur par la même lecture que les
    #: auteurs (plage courante et gels antérieurs reportés). Le refus de gel
    #: les nomme ; aucune décision ne les lit.
    author_commits: dict = field(default_factory=dict)
    #: #7745 : familles d'auteur de chaque commit de la plage courante. La
    #: désignation et le gel y lisent l'indépendance **par delta** : une
    #: famille n'exclut un relecteur que du delta qu'elle a écrit, pas des
    #: autres commits de la tête.
    commit_families: dict = field(default_factory=dict)
    #: #9939 : familles que le lot exclut lui-même de sa relecture
    #: (confidentialité). Jamais désignées, leurs sièges ne couvrent aucun
    #: avis ; le compte requis n'est pas abaissé pour autant.
    excluded_families: frozenset = frozenset()
    #: #7745 : familles qu'aucun commit de la tête ne porte (auteur reporté
    #: dont le contenu subsiste #2924) ; exclues de tous les deltas, elles ne
    #: se lavent pas par un découpage de la tête. #10006 : le doute #7324 n'y
    #: entre plus — il s'attache aux seuls commits sans reçu exact, dans
    #: `commit_families`. #9758 : la famille historique de la référence ne s'y
    #: attache pas quand son commit courant porte sa propre famille (avis cx2).
    global_families: set = field(default_factory=set)
    #: #10676 : la sortie de provenance (`review_provenance_exit.of_head`) sur
    #: la tête exacte de ce gel, ou None. Seule une sortie `applies` lève
    #: l'impossibilité #10671 au gel et à la désignation.
    provenance_exit: Optional[dict] = None
    #: #11731 point 3 : famille du harnais déclaré de chaque auteur (nom en
    #: minuscules), lue au registre ; la désignation dit dès le gel l'auteur
    #: qui a écrit sous une autre famille (emprunt de forfait #11298).
    own_families: dict = field(default_factory=dict)
    #: #3948 : marques de charge illisibles, lues avec les entrées. La note
    #: est écrite dans la transaction du gel (hors de la lecture préalable),
    #: pour ne pas séparer un diagnostic de son gel.
    unreadable: tuple = ()
    #: #3948 : état lu avec les entrées (assignation, cible, dernier gel).
    #: Relu sous le verrou du gel : une préparation longue ne doit pas désigner
    #: sur une cible ou une frise qui a bougé. Le plancher d'avis est relu à
    #: part, sous le même verrou.
    basis: dict = field(default_factory=dict)
    #: #4679 B/P2 : reçus de correctifs introuvables **sans rattachement de
    #: lot** ({name, sha, freeze}) : le gel les dit, ils n'excluent personne.
    doubts: list = field(default_factory=list)
    #: #10413 (R4) : la pointe de la cible épinglée au gel (`Target.sha`). La
    #: marque la garde ; la preuve A8 la lit avant le début du delta (#6365).
    target_tip: str = ""
    #: #11489 : le delta du lot entre la tête du gel précédent et celle-ci,
    #: lu hors transaction (`plan_git.rebase_identity`) : `{prior, mechanical,
    #: detail}`, ou None sans gel précédent. Un regel mécanique (rebase seul)
    #: ne remaille pas un siège continué dont l'avis est encore dû.
    refreeze_delta: Optional[dict] = None
    #: #11828 : la plage gelée est vide (base == tête ou tête déjà dans la
    #: cible) : aucun relecteur n'est dû, le lot se route vers sa preuve de
    #: livraison (`ameesh work close <lot> --delivered --sha <head>`).
    base_equals_head: bool = False


# --------------------------------------------------------------------------
# the canon policy, at the audited commit
# --------------------------------------------------------------------------

def _audited_commit(db, cfg, canon, source) -> str:
    """The exact commit to read for this canon: the host's last good one.

    The single implementation lives in `canon_sync.audited_commit` (moved for
    #2664, which reads the same commit for the model families): a recorded
    state is authoritative even when the current pass is invalid, and with no
    state at all the exact source commit is the only one known.
    """
    from . import canon_sync

    return canon_sync.audited_commit(db, cfg, canon, source)


class NoCanon(RuntimeError):
    """No configured canon can be read: the policy sources are unknown."""


def policy_sources(cfg, db, project: str, errors: list):
    """The configured canons whose compiled policy for `project` loads.

    Yields `(source, commit, loaded)` in the designation's order: the
    configured canons, the default one first, each Git source at its audited
    commit. A refused source is named in `errors` and skipped. Raises
    `NoCanon` (with the waiting reason) when no canon can be read at all.
    The train's canon watch (#2914) reads the same sources, so the commit it
    compares with its pin is the one the designation reads.
    """
    if cfg is None or not str(getattr(cfg, "canon", "") or "").strip():
        raise NoCanon("no canon configured: no automatic designation")
    try:
        canons = canon_mod.load_configured(cfg)
    except Exception as exc:  # noqa: BLE001 - no readable canon: explicit wait
        raise NoCanon("cannot read the configured canon: %s: %s"
                      % (type(exc).__name__, str(exc)[:200])) from exc
    if not canons:
        raise NoCanon("no readable canon configured: no review policy")
    for canon in canons:
        for source in getattr(canon, "sources", ()) or ():
            if source.mode != "git" or not source.repo or not source.commit:
                errors.append("%s: canon source is not an exact Git commit"
                              % (getattr(canon, "root", "") or "canon"))
                continue
            if getattr(source, "prefix", ""):
                errors.append("%s: canon under a sub-directory, mechanics are read"
                              " at the Git root only" % (source.repo,))
                continue
            try:
                commit = _audited_commit(db, cfg, canon, source)
            except Exception as exc:  # noqa: BLE001 - état illisible : refus, jamais de repli
                errors.append("%s: cannot read the audited state: %s"
                              % (source.repo, str(exc)[:240]))
                continue
            if not commit:
                errors.append("%s: no exact audited commit" % (source.repo,))
                continue
            try:
                loaded = mechanics.load(source.repo, commit, project)
            except (mechanics.MechanicsError, canon_mod.CanonError) as exc:
                errors.append("%s@%s: %s" % (source.repo, commit[:12],
                                             str(exc)[:240]))
                continue
            yield source, commit, loaded


def _declared_reviews(rules, paths) -> tuple[dict, int]:
    """La lecture `train_reviews` du canon compilé, par chemin (#3542).

    `mechanics.ReviewRule` porte les motifs (`.paths`) et leur nombre
    (`.reviews`). Rend `(nommés, attrape-tout)` comme
    `review.declared_reviews` : une règle qui nomme le chemin fixe son nombre ;
    une règle `**` couvre tout sans nommer et ne peut que relever le compte.
    """
    return review.declared_reviews(
        [(rule.paths, rule.reviews) for rule in rules or ()], paths)


def _policy(cfg, db, project: str, paths: Sequence[str]) -> Policy | Unavailable:
    """The first configured canon that declares a usable policy for `project`."""
    if cfg is None or not str(getattr(cfg, "canon", "") or "").strip():
        return Unavailable("no canon configured: no automatic designation", silent=True)
    errors = []
    try:
        for source, commit, loaded in policy_sources(cfg, db, project, errors):
            try:
                need = loaded.reviews_for(paths) if paths else None
                # #2627 / #3542 : le besoin que la porte de fusion calculera
                # au feu. Le nombre d'une règle `train_reviews` qui nomme le
                # chemin fait foi ; `CRITICAL_SCOPE` ne relève que les chemins
                # qu'aucune règle ne nomme, et `**` ne l'abaisse jamais.
                from . import merge_queue
                classified = (review.classify(loaded.review_policy, list(paths))
                              if paths else {"class": "light", "files": []})
                named, wide = _declared_reviews(loaded.rules, paths)
                classified["train_reviews_paths"] = named
                classified["train_reviews_wide"] = wide
                classified["project"] = project
                required = max(need.reviews if need else 0, merge_queue.required_verdicts(classified))
                # même classe que le lecteur compilé : le max des deux lectures
                risk = max((need.risk if need else "light", str(classified.get("class") or "light")),
                           key=review.RANK.__getitem__)
            except (mechanics.MechanicsError, review.ReviewError,
                    canon_mod.CanonError) as exc:
                errors.append("%s@%s: %s" % (source.repo, commit[:12],
                                             str(exc)[:240]))
                continue
            try:
                rules = tuple(rd.Rule(paths=rule.paths, reviews=rule.reviews)
                              for rule in loaded.rules)
            except rd.DesignationError as exc:
                errors.append("%s@%s: %s" % (source.repo, commit[:12], exc))
                continue
            return Policy(rules=rules, families=tuple(loaded.families),
                          risk=risk, required=required, policy_required=required,
                          ref=str(getattr(loaded, "source", "") or
                                  "%s@%s" % (source.repo, commit)),
                          commit=commit, source=source.repo,
                          # Un objet de lecture minimal (témoins, ancien
                          # appelant) peut ne pas porter les drapeaux : le
                          # repli garde la politique stricte du canon plutôt
                          # que de supposer l'inverse (#3742).
                          review_independence=(
                              bool(getattr(loaded, "exclude_author_family", True)),
                              bool(getattr(loaded, "distinct_families", True))))
    except NoCanon as exc:
        return Unavailable(str(exc))
    why = "; ".join(errors[:4]) or "no canon declares a review policy for %r" % (project,)
    return Unavailable("review policy unavailable at the audited canon commit: %s" % why)


# --------------------------------------------------------------------------
# the repository, the target and the frozen diff
# --------------------------------------------------------------------------

def _candidate_paths(db, cfg, item: Mapping) -> list[str]:
    """Local paths the agent may have frozen from, in reading order."""
    candidates: list[str] = []
    assignee = str((item or {}).get("assignee") or "").strip()
    if assignee:
        try:
            row = registry.get(db, assignee) or {}
        except Exception:  # noqa: BLE001 - unreadable registry: next hint
            row = {}
        candidates.append(str(row.get("cwd") or ""))
    try:
        # #6984 : le dépôt du projet, puis les clones que l'hôte déclare pour
        # lui (`packet_watch`, `release`) — pc-smichea n'a pas de bloc `radar`.
        candidates.extend(lot_class.declared_repo_paths(cfg, dict(item or {})))
    except Exception:  # noqa: BLE001 - no radar settings: next hint
        pass
    try:
        candidates.append(os.getcwd())
    except OSError:
        pass
    return candidates


def _tracked_worktrees(db, cfg, item: Mapping) -> list[str]:
    """The worktrees housekeeping already attributed to this lot on this host.

    #2561: `managed_worktrees` is a machine source, cheaper and more exact than
    scanning a directory; its absence (old schema, no pass yet) is not an error.
    """
    try:
        lot = int((item or {}).get("id") or 0)
    except (TypeError, ValueError):
        return []
    if not lot:
        return []
    try:
        # #7650 : le SQL de `managed_worktrees` vit avec le module `dev`.
        rows = storage.of(db).housekeeping.worktrees_for_lot(
            str(getattr(cfg, "host", "") or ""), lot)
    except Exception:  # noqa: BLE001 - no tracking table/readable row: next hint
        return []
    return [str(path or "") for path in rows or ()
            if str(path or "").strip()]


def _search_roots(paths: Sequence[str]) -> list[str]:
    """The parent directories of candidate checkouts, de-duplicated.

    A worktree created from another checkout lives beside it (the agent's
    `~/work/<project>-<agent>-<lot>` convention). When the freeze command runs
    from the agent's other repository, that sibling is the only local copy of
    the frozen head.
    """
    roots: list[str] = []
    for path in paths:
        text = os.path.expanduser(str(path or "").strip())
        if not text:
            continue
        real = os.path.realpath(text)
        if not os.path.isdir(real):
            continue
        root = os.path.dirname(real)
        if not root or root == real or root in roots:
            continue
        if root == os.path.dirname(root):  # never scan the filesystem root
            continue
        roots.append(root)
    return roots


def _neighbour_paths(roots: Sequence[str], needles: Sequence[str]) -> list[str]:
    """Immediate children of `roots` whose name carries one of `needles`."""
    out: list[str] = []
    seen = set()
    wanted = [str(needle) for needle in needles if str(needle or "").strip()]
    if not wanted:
        return out
    for root in roots:
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            if not any(needle in entry.name for needle in wanted):
                continue
            real = os.path.realpath(entry.path)
            if real in seen:
                continue
            seen.add(real)
            out.append(real)
    return out


def _configured_origin(repo: str) -> str:
    """The configured GitHub `owner/repo` of `repo`, without URL rewrites.

    `git remote get-url` applies `url.<base>.insteadOf`, which can hide the
    forge identity; the configuration value is what the issue reference names.
    """
    try:
        from . import migrations
    except Exception:  # noqa: BLE001 - no parser: no identity
        return ""
    try:
        url = canon_mod._git_out(repo, "config", "--get", "remote.origin.url",
                                 timeout=5)
    except (canon_mod.GitError, OSError):
        return ""
    if not url:
        return ""
    return migrations.github_repo(url) or ""


def _origin_matches(repo: str, slug: str) -> bool:
    """A discovered neighbour is trusted only for the lot's own repository.

    The exact SHA makes content forgery impossible, not a forged *target*: the
    base refs are read from this checkout, so a sibling of another project (or a
    local clone with no GitHub origin) must never be chosen. The issue reference
    is the machine identity; without one, the fallback keeps the old hints only.
    """
    return bool(slug) and _configured_origin(repo) == slug


def _valid_branch(branch: str) -> str:
    """A branch name that is safe as a fetch refspec, or ""."""
    branch = str(branch or "").strip()
    if not branch or branch.startswith("-") or ".." in branch \
            or any(ch.isspace() for ch in branch):
        return ""
    try:
        proc = subprocess.run(["git", "check-ref-format", "refs/heads/" + branch],
                              capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return branch if proc.returncode == 0 else ""


def _fetch_frozen(repo: str, frozen_sha: str, branch: str) -> bool:
    """Fetch the exact frozen head into a local clone of the lot's repository.

    #2561: a freeze declared after a push can name a head that no *local*
    checkout holds yet. The fetch is bounded, never shallow (canon §7), only
    writes a private `refs/ameesh/frozen/<sha>` ref, and the exact commit id is
    checked afterwards. The shallow option is never used.

    #8377 : la mécanique vit dans `plan_git.fetch_frozen`, partagée avec les
    lectures qui concluaient au doute (classe de revue, prévalidation, porte).
    """
    return plan_git.fetch_frozen(repo, frozen_sha, _valid_branch(branch),
                                 timeout=FETCH_TIMEOUT)


def _fetch_from_local_clone(paths: Sequence[str], slug: str, frozen_sha: str,
                            branch: str, seen: set) -> str:
    """The first local clone of `slug` into which the frozen head can be fetched."""
    if not slug:
        return ""
    tries = 0
    for path in paths:
        path = os.path.expanduser(str(path or "").strip())
        if not path or not os.path.isdir(path):
            continue
        # #6984 : un miroir bare n'a pas d'arbre de travail ; `git_toplevel`
        # le saute et le fetch dans ce miroir ne servait donc à rien.
        repo = canon_mod.git_repository(path)
        if not repo or repo in seen or not _origin_matches(repo, slug):
            continue
        seen.add(repo)
        tries += 1
        if _fetch_frozen(repo, frozen_sha, branch):
            return repo
        if tries >= FETCH_TRIES:
            break
    return ""


def companion_repository(db, cfg, item: Mapping, sha: str, own: str) -> str:
    """The GitHub `owner/repo` of a local clone of **another** repository
    holding `sha`, or "" (#6735).

    A lot can span two repositories (the nexlink part and a companion part,
    each frozen in turn). A freeze written before the `ameesh-freeze-repo`
    mark names no repository; the lot's own checkouts (the assignee's
    directory, the tracked worktrees, the siblings citing the lot or its
    assignee) are the machine hints `_repository` already trusts. Only a
    clone whose configured origin is a GitHub repository other than `own`
    counts: an unreadable or missing origin proves nothing."""
    own = str(own or "").strip().lower()
    if not own or not _SHA_TEXT.fullmatch(str(sha or "").strip().lower()):
        return ""
    candidates = _candidate_paths(db, cfg, item) + _tracked_worktrees(db, cfg, item)
    needles = [needle for needle in
               (str((item or {}).get("id") or ""),
                str((item or {}).get("assignee") or "").strip())
               if needle and needle != "0"]
    # #6735 (B mty-amh-impl-03) : la sonde reste locale et bornée
    # (`local_commit`, PROBE_TIMEOUT_S) — jamais `_repo_holding`, dont
    # `rev-parse` attend jusqu'à GIT_TIMEOUT sur un clone partiel — et ne vise
    # que les clones d'une autre origine, au plus COMPANION_PROBES.
    seen: set[str] = set()
    probes = 0
    for path in candidates + _neighbour_paths(_search_roots(candidates), needles):
        path = os.path.expanduser(str(path or "").strip())
        if not path or not os.path.isdir(path):
            continue
        repo = canon_mod.git_toplevel(path)
        if not repo or repo in seen:
            continue
        seen.add(repo)
        slug = _configured_origin(repo)
        if not slug or slug == own:
            continue
        probes += 1
        try:
            if plan_git.local_commit(repo, sha):
                return slug
        except Exception:  # noqa: BLE001 - clone illisible : clone suivant
            pass
        if probes >= COMPANION_PROBES:
            break
    return ""


def _repo_holding(path: str, frozen_sha: str, seen: set) -> str:
    """The repository of `path` when it holds the exact frozen commit.

    #6984 : `git_repository` accepts a bare mirror too (no working tree to walk
    up from); the exact commit id still decides.
    """
    path = os.path.expanduser(str(path or "").strip())
    if not path or not os.path.isdir(path):
        return ""
    repo = canon_mod.git_repository(path)
    if not repo or repo in seen:
        return ""
    seen.add(repo)
    try:
        # #8377/#2851 : sonde locale ; le fetch explicite de la tête exacte
        # est tenté par `_fetch_from_local_clone` si aucun clone ne la tient.
        return repo if plan_git.local_commit(repo, frozen_sha) else ""
    except Exception:  # noqa: BLE001 - unreadable repository: next hint
        return ""


def _canon_paths(cfg) -> list[str]:
    """Les clones de canon configurés sur l'hôte (#7846).

    Un lot du dépôt canon gèle une tête de ce dépôt-là, pas de celui de son
    issue ; la porte (`freeze_gate._head_repos`, #2928) lit déjà ces clones.
    """
    try:
        return [str(getattr(entry, "path", "") or "")
                for entry in canon_mod.configured(cfg)]
    except Exception:  # noqa: BLE001 - canon illisible : aucun clone
        return []


def _frozen_repository(db, item: Mapping, frozen_sha: str) -> str:
    """Le dépôt `owner/repo` que la marque du gel de `frozen_sha` nomme, ou "".

    #7846 : `ameesh-freeze-repo` (#6735) est la machine qui dit où vit la tête ;
    sans elle, une tête du canon n'était cherchée et rapatriée que dans les
    clones du dépôt de l'issue — introuvable jusqu'au fetch suivant.
    """
    try:
        lot = int((item or {}).get("id") or 0)
        rows = (storage.of(db).work.milestones(lot, None) or []) if lot else []
    except Exception:  # noqa: BLE001 - frise illisible : aucune marque
        return ""
    for row in rows:
        if str((row or {}).get("kind") or "") != "frozen":
            continue
        if not rd._same_freeze(frozen_sha, (row or {}).get("sha")):
            continue
        named = review_authors.freeze_repository(row)
        if named:
            return named
    return ""


def _repository(db, cfg, item: Mapping, frozen_sha: str, *,
                fetch: bool = True, hint: str = "") -> str:
    """The repository holding the frozen head (assignee's worktree first).

    #2561: a freeze command often runs from the agent's *session* directory
    (`~/work/nexlink-<agent>`), not from the lot's worktree. The first three
    hints then all miss the ameesh commit even though the pushed head exists in
    the agent's other checkout. The fallback reads the worktrees attributed by
    housekeeping (a trusted machine source) and the siblings of the known paths
    whose name cites the lot or its assignee; the exact commit id decides, and a
    discovered sibling must also carry the lot's own GitHub origin.

    `fetch=False` (the freeze transaction) never reaches the network: the head
    found only on origin is journaled unavailable, then fetched by the retry
    that runs outside any transaction (`retry_pending`).

    #2786: `frozen_sha` must be a full commit id. A symbolic ref (`HEAD`, a
    branch) is never resolved in this host's clone: it would read a commit
    that nobody froze (#2712).

    #7846: `hint` is the checkout that resolved the head at freeze time (the
    gate's `--repo` or its own resolution), read first. The configured canon
    clones are read after the tracked worktrees, and the repository named by
    the freeze mark (`ameesh-freeze-repo`) is trusted for a neighbour and is
    the one fetched: a canon lot's head is not in the issue's repository.
    """
    if not _SHA_TEXT.fullmatch(str(frozen_sha or "").strip().lower()):
        return ""
    candidates = ([hint] if hint else []) + _candidate_paths(db, cfg, item)
    seen: set[str] = set()
    for path in candidates:
        repo = _repo_holding(path, frozen_sha, seen)
        if repo:
            return repo
    try:
        slug = work.lot_repository(dict(item or {}), cfg)
    except Exception:  # noqa: BLE001 - no issue reference: no discovered clone
        slug = ""
    try:
        lot = str(int((item or {}).get("id") or 0))
    except (TypeError, ValueError):
        lot = ""
    hints = _tracked_worktrees(db, cfg, item)
    canons = _canon_paths(cfg)
    for path in list(hints) + canons:
        repo = _repo_holding(path, frozen_sha, seen)
        if repo:
            return repo
    named = _frozen_repository(db, item, frozen_sha)
    slugs = [value for value in (named, slug) if value]
    if not slugs:
        # #8377 : un profil de relecteurs peut ne pas déclarer
        # `github.projects` (son dépôt de référence vit dans `radar.projects`).
        # Le dépôt du lot se lit alors sur ce que l'hôte déclare pour son app,
        # avant de conclure qu'aucun clone ne tient la tête. Le SHA exact reste
        # la preuve : le fetch ne peut pas faire entrer un autre commit.
        try:
            slugs = lot_class.declared_repo_slugs(cfg, dict(item or {}))
        except Exception:  # noqa: BLE001 - configuration illisible : doute
            slugs = []
    if not slugs:
        return ""
    needles = [needle for needle in
               (lot, str((item or {}).get("assignee") or "").strip())
               if needle and needle != "0"]
    roots = _search_roots(list(candidates) + list(hints))
    neighbours = _neighbour_paths(roots, needles)
    for path in neighbours:
        repo = _repo_holding(path, frozen_sha, seen)
        if repo and any(_origin_matches(repo, value) for value in slugs):
            return repo
    # #9812 : les clones que l'hôte déclare pour le dépôt de la marque, dans
    # n'importe quel projet, et son miroir nu (`lot_class.ensure_mirror`).
    named_paths: list[str] = []
    if named:
        try:
            named_paths = list(lot_class.named_repo_paths(cfg, dict(item or {}), named))
        except Exception:  # noqa: BLE001 - réglages illisibles : le miroir
            named_paths = []
        for path in named_paths:
            repo = _repo_holding(path, frozen_sha, seen)
            if repo:
                return repo
    # The head may have been pushed but not fetched into any local clone
    # (#2517); fetch it from its own origin (the freeze mark, else the lot's),
    # bounded, and verify the SHA.
    if not fetch:
        return ""
    paths = list(candidates) + list(hints) + canons + list(neighbours)
    if named:
        # #9812 : aucun clone de ce dépôt sur l'hôte (le hub ne tient pas
        # manaty/manaty-its) : son miroir nu est ouvert, puis fetché comme les
        # autres clones. Les clones nommés passent en tête de leur dépôt.
        if not any(_origin_matches(canon_mod.git_repository(path) or path, named)
                   for path in paths + named_paths
                   if os.path.isdir(os.path.expanduser(str(path or "")))):
            try:
                mirror = lot_class.ensure_mirror(cfg, dict(item or {}), named)
            except Exception:  # noqa: BLE001 - miroir impossible : refus nommé
                mirror = ""
            if mirror and mirror not in named_paths:
                named_paths.append(mirror)
        paths = named_paths + [path for path in paths if path not in named_paths]
    branch = str((item or {}).get("branch") or "").strip()
    # #8377 : plusieurs dépôts peuvent être déclarés (le lot, puis son clone) ;
    # chacun n'est fetché que dans un clone dont l'origine est ce dépôt.
    for value in slugs[:3]:
        found = _fetch_from_local_clone(paths, value, frozen_sha, branch, set())
        if found:
            return found
    return ""


def _declared_parent_heads(db, item: Mapping, repo: str, head: str) -> tuple[str, ...]:
    """Les têtes gelées des parents d'empilement qui précèdent `head` (#4343/#4478).

    Un lot empilé sur la tête gelée d'un parent — prérequis déclaré
    (`work dependencies`) ou membre du même paquet (#3589) — porte dans la
    plage lue depuis la cible les commits du parent. Ces commits ont été relus
    sur la tête du parent : ils ne sont pas des auteurs de l'enfant, et la
    provenance inconnue d'un commit du parent ne bloque pas l'enfant.

    La lecture est celle du garde d'empilement (`freeze_stack.candidates`),
    partagée avec la porte de fusion (`review_authors.stacked_parent_heads`) :
    mêmes parents, même preuve d'ascendance, même doute qui conserve l'auteur.
    """
    return review_authors.stacked_parent_heads(db, item, repo, head)


def _resolve_base(repo: str, base: str) -> str:
    """The target to diff against: `origin/<branch>` first, then the local ref."""
    text = str(base or "").strip()
    if not text:
        return ""
    if plan_git._commit(repo, text):
        remote = canon_mod.remote_branch(repo, text)
        if remote and plan_git._commit(repo, remote):
            return remote
        return text
    remote = canon_mod.remote_branch(repo, text)
    if remote and plan_git._commit(repo, remote):
        return remote
    return ""


def _target_tip(repo: str, base: str, *, fetch: bool = True) -> str:
    """Le commit de la cible au moment de la lecture (#3116), ou "".

    `base` est la cible déclarée (`develop`, `origin/main`, un commit) ; on la
    résout d'abord comme `_range` (la ref distante fait foi) puis en commit.
    #4673 : avec `fetch=True`, la pointe publiée est relue à la forge avant la
    lecture ; `fetch=False` (transaction de gel) garde la ref locale. Une
    cible illisible rend "" : la lecture garde son comportement d'avant."""
    resolved = _resolve_base(repo, base)
    if not resolved:
        return ""
    return review_authors.target_commit(repo, resolved, fetch=fetch)


def _range(repo: str, base: str, head: str, *, bounded: bool = True) -> tuple[str, list, list]:
    """`(start, paths, commits)` of the lot's own frozen change."""
    base = _resolve_base(repo, base)
    if not base:
        raise ActivationError("no readable target branch to diff the freeze against")
    head = str(head or "").strip().lower()
    if not _SHA_TEXT.fullmatch(head):
        # #2786: never resolve a symbolic ref (`HEAD`, a branch) in this
        # clone: the frozen diff would be another commit's diff (#2712).
        raise ActivationError(
            "the frozen head %r is not a full commit id: the designation never "
            "resolves a ref in its own clone" % (head[:24],))
    if not plan_git._commit(repo, head):
        raise ActivationError("the frozen commit %s is not in %s" % (head[:12], repo))
    proc = plan_git._out(repo, "merge-base", base, head)
    if proc is None:
        raise ActivationError("cannot read merge-base(%s, %s)" % (base, head[:12]))
    start = str(proc).strip() or base
    try:
        paths = canon_mod.git_changed_paths_between(repo, start, head)
        commits = (plan_git._out(repo, "rev-list", "--no-merges",
                                 "%s..%s" % (start, head)) or "").split()
    except canon_mod.GitError as exc:
        raise ActivationError("cannot read the frozen diff: %s" % exc) from exc
    if bounded and len(commits) > MAX_COMMITS:
        raise ActivationError("the frozen range carries %d commits (limit %d):"
                              " refusing an unbounded provenance read"
                              % (len(commits), MAX_COMMITS))
    return start, paths, commits


def _reading_range(db, item: Mapping, repo: str, base: str,
                   head: str) -> tuple[str, list, list]:
    """`(start, paths, commits)` de la plage que la lecture du gel lira.

    Même calcul pour `prepare` et pour le rapatriement hors transaction
    (`prefetch_freeze_objects`) : les citations d'un correctif retiré (#7252)
    sont résolues sur **exactement** les commits que la lecture verra, au lieu
    d'une plage recomposée qui pourrait en différer. #2766 : un véhicule ne
    désigne que pour son delta propre ; les membres portent leurs avis sur
    leur propre tête gelée.
    """
    from . import packet_reviews

    start, paths, commits = _range(repo, base, head,
                                   bounded=not packet_reviews.is_vehicle(item))
    if packet_reviews.is_vehicle(item):
        # #7716 : la cible épinglée sert aussi à résoudre le gel effectif des
        # membres (repli mécanique d'un avis reporté), comme au lien du paquet.
        own = packet_reviews.designation_changes(db, int(item["id"]), item,
                                                 repo, start, head, target=base)
        if own is not None:
            paths, commits = own["paths"], own["commits"]
    return start, paths, commits


# --------------------------------------------------------------------------
# the authors: one reading shared with the train and the merge gate (#2681)
# --------------------------------------------------------------------------

def _designation_authority(db, actor: str) -> bool:
    """May `actor` have written a `reviewer X designated` journal line (#2739)?

    The line is only a text: any agent can copy it in a free note, so the text
    alone proves nothing. The write path (`work.designate_reviewer`, and the
    designation `work move qa --reviewer` makes in the same gesture) admits the
    system, a human, or an orchestrator/design agent **including the recent
    assigner history `corrector` uses**. The journal read applies the same
    authority, so an ordinary agent's note cannot make itself a designated
    reviewer (and excuse its own commit as a fix), while a designation the
    write path accepted is read back (#2776: with `history=False`, a
    `work move qa --reviewer` made by an ordinary agent was written and then
    ignored, and its retired seat was treated as an author).
    """
    actor = str(actor or "").strip()
    if not actor:
        return False
    if actor == work.SYSTEM_SENDER or actor.startswith(work.HUMAN_PREFIX):
        return True
    try:
        from . import assignments
        return assignments.is_orchestrator(
            getattr(db, "cfg", None), db, actor,
            roles=work.CORRECTOR_ROLES, history=True)
    except Exception:  # noqa: BLE001 - unreadable authority: no name counted
        return False


def _manual_designations(db, lot: int, *, until=None) -> Optional[dict]:
    """The manual reviewer designations of the lot, by name (#2739/#3602).

    Returns `{name: (journal id, created_ts)}` for the latest
    `reviewer X designated` line of each name. `work_items.reviewers` is the
    live column; `work reviewer --remove` retires a manual seat and the column
    no longer carries the name. The journal keeps the designation, so a manual
    reviewer who pushed a first-round correction stays recognizable after
    their seat is retired, exactly like the automatic names of the marks
    (#2638). Only a line written by a designation authority counts
    (`_designation_authority`): a free note carrying the same words is not a
    designation. The read is bounded by the note prefix and the lot, never by
    the last 500 events: a designation older than a talkative lot's recent
    journal stays read (#2776, same reason as #1448 N2).

    The journal id is what orders the gesture against the designation marks:
    a manual line written after a mark that carries the same name means the
    pilot re-designated it (#3602), whatever the name's automatic past. With
    `until` (the freeze instant), a line after the freeze is ignored here.
    None when the journal cannot be read: the caller decides, never a guess.
    """
    try:
        events = storage.of(db).work.events_noted(
            "reviewer ", 0.0, ids=[int(lot)]) or []
    except Exception:  # noqa: BLE001 - unreadable journal: read unknown
        return None
    found: dict = {}
    for event in events:
        note = str((event or {}).get("note") or "").strip()
        if not note.startswith("reviewer ") or not note.endswith(" designated"):
            continue
        if not _designation_authority(db, (event or {}).get("actor")):
            continue
        name = note[len("reviewer "):-len(" designated")].strip()
        if not name:
            continue
        try:
            row_id = int((event or {}).get("id") or 0)
            stamp = float((event or {}).get("created_ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if until is not None and stamp > float(until):
            continue
        if name not in found or row_id > found[name][0]:
            found[name] = (row_id, stamp)
    return found


def _journal_reviewers(db, lot: int, *, until=None) -> list:
    """The reviewer names designated by hand in the lot journal (#2739).

    The names of `_manual_designations`, oldest designation first. With
    `until` (the freeze instant), a reviewer named after the freeze is
    ignored: they did not review that head.
    """
    return list(_manual_designations(db, lot, until=until) or ())


def _designated_reviewers(db, item: Mapping, milestone: Optional[Mapping],
                          author: str) -> set[str]:
    """The names designated as reviewers of the lot, automatic or manual.

    The current column holds the previous freeze's automatic names and the
    manual exception; the journal marks keep the names a later freeze retired.
    A reviewer who pushed a first-round correction must stay recognizable after
    the freeze that retired them (#2638) — including a **manual** reviewer
    whose seat was retired from the column (#2739), read from the journal. The
    lot author is never a reviewer.
    """
    names: list[str] = []
    lot = int((item or {}).get("id") or 0)
    freeze_id = int((milestone or {}).get("id") or 0)
    try:
        names.extend(_previous_reviewers(db, lot, freeze_id))
    except Exception:  # noqa: BLE001 - unreadable journal: no automatic name
        pass
    try:
        names.extend(_journal_reviewers(db, lot,
                                        until=(milestone or {}).get("at_ts")))
    except Exception:  # noqa: BLE001 - unreadable journal: no manual name
        pass
    try:
        from .work_reviewers import designated

        names.extend(designated(dict(item or {})))
    except Exception:  # noqa: BLE001 - unreadable column: no manual name
        pass
    return {str(value).strip() for value in names
            if str(value).strip() and str(value).strip() != author}


def attribution_of_head(db, item: Mapping, milestone: Optional[Mapping],
                        repo: str, base: str, head: str, *, families=(),
                        commits=None, strict: bool = False,
                        families_out: Optional[dict] = None,
                        target: str = "", admitted_heads=(),
                        exclusions_out: Optional[list] = None,
                        commit_families_out: Optional[dict] = None,
                        global_families_out: Optional[set] = None
                        ) -> tuple[list, list, list]:
    """`(auteurs, inconnus, correcteurs)` de la plage gelée `base..head` (#2681/#2739).

    La même lecture partagée que la désignation (`review_authors.reading`),
    offerte à la porte de fusion : quand l'appelant ne passe pas les auteurs,
    elle les lit elle-même sur la plage exacte et exclut tous les auteurs
    reconnus, pas seulement l'assigné (#2726). `milestone` est le gel du lot
    quand la tête est celle-là ; il laisse `_designated_reviewers` reconnaître
    un correcteur retiré par une désignation ultérieure. Ne lève pas sur un
    inconnu : l'appelant décide (la porte refuse fermé, le train lève).

    #2961 : `strict=True` (la porte) fait d'un reçu de provenance contradictoire
    une erreur au lieu d'une absence — la famille de la référence ne se
    remplace alors pas au registre courant. `families_out` reçoit les familles
    prouvées par acteur : une famille vide est une absence **ou** une
    ambiguïté, et la porte distingue les deux.

    #2803 : `commits` remplace la plage `base..head` quand l'appelant l'a
    déjà calculée — le delta propre d'un véhicule de paquet, seul contenu que
    sa porte relit (`packet_reviews.need`). La lecture des auteurs et des
    correcteurs porte alors exactement sur ce delta, jamais sur les commits
    des membres déjà relus sur leur propre tête.

    #7745 : `commit_families_out` et `global_families_out` sont les sorties de
    la règle par delta (`review_authors.reading`) : familles de chaque commit
    et familles qui ne se rattachent à aucun commit et restent exclues partout.
    """
    if commits is None:
        _start, _paths, commits = _range(repo, base, head)
    return review_authors.reading(db, item, milestone, commits, repo,
                                  families=families, strict=strict,
                                  families_out=families_out,
                                  base=base, head=head, target=target,
                                  admitted_heads=admitted_heads,
                                  exclusions_out=exclusions_out,
                                  commit_families_out=commit_families_out,
                                  global_families_out=global_families_out)


def corrections_of_head(db, item: Mapping, milestone: Optional[Mapping],
                        repo: str, base: str, head: str, *, families=()) -> list:
    """The designated reviewers' small first-round corrections of `base..head`.

    Read from the exact frozen commits and their provenance receipts, never
    from a designation mark: a head re-integrated under a new SHA is read as it
    stands (#2739). A corrector is an author of this head (#2888): the caller
    excludes their family like any author's, and this list keeps their exact
    names for the personal exclusion. `milestone` is the lot's freeze when it
    is this head; it lets `_designated_reviewers` recognise a corrector retired
    by a later designation. The caller (the merge gate) handles an unreadable
    range as it must; this reader invents no name.
    """
    _authors, unknown, correctors = attribution_of_head(
        db, item, milestone, repo, base, head, families=families)
    if unknown:
        # #3835 : nommer le gel antérieur et le lot qui portent l'inconnu.
        raise ActivationError(
            review_authors.unknown_refusal(unknown, head_sha=head, repo=repo))
    return correctors


# --------------------------------------------------------------------------
# the candidates: real session family, availability, open-lot load
# --------------------------------------------------------------------------

def _mark_reviewers(note: str) -> Optional[list]:
    """The reviewer names a designation mark carries, or None.

    The JSON is parsed **in Python**, before any cast: a hand-written note with
    a valid mark prefix and invalid JSON is an unreadable mark, not a database
    error that aborts the freeze transaction (#3047). `designation_of` refuses
    an unreadable selection mark and `carried_mark_of` returns None; both are
    the same refusal here, and the caller journals it. #8118 : une marque de
    continuation nomme les sièges gardés — les ignorer retirerait du calcul
    des avis dus les relecteurs d'un regel à relecteurs inchangés.
    """
    from . import verdict_carry

    text = str(note or "")
    if text.startswith(pg.MARK_PREFIX):
        try:
            payload = pg.designation_of(text)
        except rd.DesignationError:
            return None
    elif text.startswith(verdict_carry.CARRIED_MARK_PREFIX):
        payload = verdict_carry.carried_mark_of(text)
    elif text.startswith(pg.CONTINUED_PREFIX):
        try:
            payload = pg.continued_mark_of(text)
        except rd.DesignationError:
            return None
    else:
        return []
    if not isinstance(payload, dict):
        return None
    reviewers = payload.get("reviewers")
    if reviewers is None:
        return []
    if not isinstance(reviewers, (list, tuple)):
        return None
    names = []
    for row in reviewers:
        if not isinstance(row, dict):
            return None
        names.append(str(row.get("name") or "").strip())
    return names


#: #3033 / #3047: the journal facts of every open lot that the pending-review
#: and fix calculation (`_owed_read`) needs, in **one** statement: the latest
#: freeze, its latest mark, every designation mark of the lot, the manual
#: designations (their journal id orders them against the marks, #3602) and
#: the verdicts (actor, head, verdict and instant — #3288 reads the blocks
#: from the same rows). Every note comes back as **text** and is parsed in
#: Python: no note is ever cast by PostgreSQL, so no bad note can abort the
#: freeze transaction this read runs in.
_PENDING_FACTS_SQL = f"""
    WITH open_items AS (
        SELECT id, assignee, reviewers, title, state, app
          FROM work_items
         WHERE state NOT IN ('{lifecycle.DELIVERY_RECORDED}', '{lifecycle.PROMOTED}', '{lifecycle.CLOSED}')
    ), latest_freeze AS (
        SELECT DISTINCT ON (m.work_item_id)
               m.work_item_id AS lot, m.id AS freeze_id, m.sha AS sha, m.at AS at
          FROM work_item_milestones m
         WHERE m.work_item_id = ANY (ARRAY(SELECT id FROM open_items))
           AND m.kind = 'frozen'
         ORDER BY m.work_item_id, m.at DESC, m.id DESC
    ), marks AS (
        SELECT e.work_item_id AS lot,
               array_agg(e.id ORDER BY e.id) AS ids,
               array_agg(e.note ORDER BY e.id) AS notes
          FROM work_item_events e
         WHERE e.work_item_id = ANY (ARRAY(SELECT lot FROM latest_freeze))
           AND (starts_with(e.note, 'review-designation:' || e.work_item_id || ':')
            OR starts_with(e.note, 'review-designation-carried:'
                                   || e.work_item_id || ':')
            OR starts_with(e.note, 'review-designation-continued:'
                                   || e.work_item_id || ':'))
         GROUP BY e.work_item_id
    ), manual AS (
        SELECT e.work_item_id AS lot,
               array_agg(e.id ORDER BY e.id) AS ids,
               array_agg(e.note ORDER BY e.id) AS notes,
               array_agg(extract(epoch FROM e.created_at)::float8
                         ORDER BY e.id) AS ts
          FROM work_item_events e
         WHERE e.work_item_id = ANY (ARRAY(SELECT lot FROM latest_freeze))
           AND starts_with(e.note, 'reviewer ')
           AND right(e.note, length(' designated')) = ' designated'
         GROUP BY e.work_item_id
    ), verdicts AS (
        SELECT v.work_item_id AS lot,
               array_agg(v.actor ORDER BY v.id) AS actors,
               array_agg(v.sha ORDER BY v.id) AS shas,
               array_agg(v.verdict ORDER BY v.id) AS kinds,
               array_agg(extract(epoch FROM v.at)::float8 ORDER BY v.id) AS ts
          FROM work_item_milestones v
         WHERE v.work_item_id = ANY (ARRAY(SELECT lot FROM latest_freeze))
           AND v.kind = 'verdict'
         GROUP BY v.work_item_id
    )
    SELECT o.id AS lot, o.assignee, o.reviewers, o.title, o.state, o.app,
           f.sha AS freeze_sha, extract(epoch FROM f.at)::float8 AS freeze_ts,
           mark.id AS note_id, extract(epoch FROM mark.created_at)::float8 AS mark_ts,
           mk.ids AS mark_ids, mk.notes AS mark_notes,
           mn.ids AS manual_ids,
           mn.notes AS manual_notes, mn.ts AS manual_ts,
           vd.actors AS verdict_actors, vd.shas AS verdict_shas,
           vd.kinds AS verdict_kinds, vd.ts AS verdict_ts
      FROM open_items o
      LEFT JOIN latest_freeze f ON f.lot = o.id
      LEFT JOIN LATERAL (
          SELECT e.id, e.created_at
            FROM work_item_events e
           WHERE e.work_item_id = f.lot
             AND e.created_at >= f.at
             AND (starts_with(e.note,
                              'review-designation:' || f.lot
                              || ':' || f.freeze_id || ':')
                  OR starts_with(e.note,
                                 'review-designation-carried:' || f.lot
                                 || ':' || f.freeze_id || ':')
                  OR starts_with(e.note,
                                 'review-designation-continued:' || f.lot
                                 || ':' || f.freeze_id || ':'))
           ORDER BY e.id DESC
           LIMIT 1
      ) mark ON true
      LEFT JOIN marks mk ON mk.lot = o.id
      LEFT JOIN manual mn ON mn.lot = o.id
      LEFT JOIN verdicts vd ON vd.lot = o.id
"""


def _owed_read(db, *, unreadable: Optional[list] = None) -> tuple[list, list, list]:
    """The open lots, the reviews still owed and the fixes due, in **one** read.

    It is the **only** calculation of a pending review (#3033) and of the fix
    that follows a blocking verdict (#3288): the selection load (`_loads`,
    #3004), the reading of an agent's queue (`pending_reviews`,
    `due_fixes`: resume brief, idle turn) and the §9 `green_verdict` /
    `blocked_freeze` relaunches all read it, so they cannot disagree. Returns
    `(lots, pending, fixes)`: `lots` is every open lot as `(lot, assignee)`;
    `pending` one row per (lot, reviewer) — `lot`, `name`, `sha` (the frozen
    head), `designated_ts`, `title`, `state`, `app` — oldest designation
    first; `fixes` one row per (lot, debtor) — `lot`, `name` (the assignee),
    `sha`, `blocked_ts` (earliest still-standing block), `blocked_by`,
    `title`, `state`, `app` — oldest block first.

    A review is pending when an open lot's **latest** freeze designates the
    agent and no verdict of theirs names that head. The designees are the
    gate's `reviewers` column (what the merge gate waits for), restricted to
    the current head:

    - a name of the **effective** mark of the latest freeze
      (`review-designation:` selection, `review-designation-carried:` report
      or `review-designation-continued:` unchanged-seat re-freeze, the last
      one in journal order — the mark `_sync_reviewers` derives the column
      from);
    - a manual designation: a name that no automatic mark of the lot ever
      carried (kept across freezes by `_sync_reviewers`), or a name whose
      latest `reviewer X designated` line (`ameesh work reviewer`) follows
      the latest mark carrying it (#3602: the pilot re-designated a name an
      earlier selection had already carried).

    An automatic name of an older freeze is therefore not a pending review of
    the new head — including during the selection itself, when the column has
    not been synced yet (#3004) — and a reviewer the pilot removed (#3004:
    dev1 removed, dev2 designated) is no longer one. Only a verdict naming the
    frozen head discharges it, full or abbreviated SHA, the `_same_freeze`
    rule; a `blocked` verdict counts, the reviewer has rendered it. A closed,
    merged or promoted lot owes nothing. A validated lot owes no further
    review, even if a surplus designated seat has no verdict (#4851).
    `designated_ts` is when the agent was
    designated for this head (latest of the freeze, the mark naming them, a
    manual designation after the mark): the start of the §9 clock.

    #3288: a fix is due when the latest freeze carries a `blocked` verdict
    that no later verdict of the **same actor** on the same head cancelled,
    and no newer freeze moved the head (a re-freeze of the same SHA is the
    same content: the block still stands). The debtor is the assignee, and
    `blocked_ts` is the **earliest** still-standing block — « blocking
    verdict → new freeze » starts at the first `blocked` of the actor's
    uninterrupted run, not at the last (#17656 B1: a second `blocked` from
    the same actor on the same head must not push the escalation back); an
    `ok` (any non-`blocked` verdict) between two blocks restarts the clock at
    the next one. With
    designated seats, only a designated reviewer's block counts and a later GO
    from another reviewer does not erase it (#2231); without a seat (empty
    column or `-none`), the head's **last** verdict decides, exactly as
    `progress._work_item_milestones` reads it. The block that discharges a
    review (`pending`) is the one that opens its fix clock.

    #3047: the marks are read as **text** and parsed by `_mark_reviewers`.
    An unreadable mark carries no name — the latest one designates nobody, an
    older one proves no automatic name — and is reported in `unreadable` as
    `(lot, note id)` for the caller to journal; a valid mark next to it is
    still read. The read raises when the base cannot be read: each caller
    decides (zero load, « unreadable » queue).
    """
    rows = db.query(_PENDING_FACTS_SQL)
    lots: list = []
    pending: list = []
    fixes: list = []
    for row in rows or ():
        try:
            lot_id = int(row["lot"])
        except (KeyError, TypeError, ValueError):
            continue
        assignee = str(row.get("assignee") or "").strip()
        lots.append((lot_id, assignee))
        frozen_sha = str(row.get("freeze_sha") or "").strip()
        if not frozen_sha:
            continue
        freeze_ts = row.get("freeze_ts")
        marks: dict = {}
        for note_id, note in zip(row.get("mark_ids") or (), row.get("mark_notes") or ()):
            names = _mark_reviewers(note)
            marks[int(note_id)] = names
            if names is None and unreadable is not None:
                unreadable.append((lot_id, int(note_id)))
        effective = (set(marks.get(int(row["note_id"])) or ())
                     if row.get("note_id") is not None else set())
        # The latest mark carrying each name: #3602 compares it with the
        # manual gesture that may have re-designated the same name later.
        ever: dict = {}
        for note_id, names in marks.items():
            for name in names or ():
                ever[name] = max(ever.get(name, 0), int(note_id))
        # `reviewer X designated`: X, at its latest line (journal id, instant)
        manual: dict = {}
        for note, note_id, ts in zip(row.get("manual_notes") or (),
                                     row.get("manual_ids") or (),
                                     row.get("manual_ts") or ()):
            name = str(note or "")[len("reviewer "):-len(" designated")]
            try:
                event_id, stamp = int(note_id), float(ts)
            except (TypeError, ValueError):
                continue
            if name not in manual or event_id > manual[name][0]:
                manual[name] = (event_id, stamp)
        verdicts = list(zip(row.get("verdict_actors") or (),
                            row.get("verdict_shas") or (),
                            row.get("verdict_kinds") or (),
                            row.get("verdict_ts") or ()))
        rendered = [(actor, sha) for actor, sha, _kind, _at in verdicts]
        seen: set = set()
        # #4851: validation has already established the review quorum. Keep
        # the lot's assignment and fix debts, but discharge surplus reviews
        # for every reader (queue, designation load and SLO) together.
        pending_seats = (() if row.get("state") == lifecycle.VALIDATED
                         else row.get("reviewers") or ())
        for raw in pending_seats:
            name = str(raw or "").strip()
            if name in ("", "-none") or name in seen:
                continue
            seen.add(name)
            manual_seat = name in manual and manual[name][0] > ever.get(name, 0)
            if name not in effective and name in ever and not manual_seat:
                continue
            if any(str(actor or "").strip().lower() == name.lower()
                   and rd._same_freeze(frozen_sha, sha)
                   for actor, sha in rendered):
                continue
            since = [float(ts) for ts in (
                freeze_ts,
                row.get("mark_ts") if name in effective else None,
                manual[name][1] if manual_seat else None) if ts is not None]
            pending.append({"lot": lot_id, "name": name, "sha": frozen_sha,
                            "designated_ts": max(since) if since else None,
                            "title": row.get("title") or "",
                            "state": row.get("state") or "",
                            "app": row.get("app") or ""})
        # #3288 : la correction due, calculée sur les mêmes verdicts.
        if not assignee:
            continue
        # #17656 (B1) : le début du blocage est le premier `blocked` d'une
        # série ininterrompue du même acteur sur la tête gelée ; un `ok`
        # entre deux blocages repart l'horloge au blocage suivant. Le dernier
        # verdict de chaque acteur tranche (un ok lève son blocage).
        streaks: dict = {}
        overall = None
        for actor, sha, kind, at in verdicts:
            actor = str(actor or "").strip()
            if not actor:
                continue
            at = float(at) if at is not None else None
            sha = str(sha or "").strip()
            applies = (rd._same_freeze(frozen_sha, sha) if sha
                       else (freeze_ts is not None and at is not None
                             and at >= float(freeze_ts)))
            if not applies:
                continue
            kind = str(kind or "").strip().lower()
            entry = streaks.setdefault(actor.lower(),
                                       {"actor": actor, "kinds": [], "at": []})
            entry["kinds"].append(kind)
            entry["at"].append(at)
            overall = (actor, kind, at)

        def _block_start(entry: dict) -> float | None:
            """Premier `blocked` de la série finale de cet acteur."""
            index = len(entry["kinds"]) - 1
            while index > 0 and entry["kinds"][index - 1] == "blocked":
                index -= 1
            return entry["at"][index]

        seats = {str(name or "").strip().lower()
                 for name in (row.get("reviewers") or ())
                 if str(name or "").strip() not in ("", "-none")}
        if seats:
            blockers = [(_entry["actor"], _block_start(_entry))
                        for key, _entry in streaks.items()
                        if key in seats and _entry["kinds"][-1] == "blocked"]
        else:
            blockers = ([(streaks[overall[0].lower()]["actor"],
                          _block_start(streaks[overall[0].lower()]))]
                        if overall is not None and overall[1] == "blocked"
                        else [])
        if blockers:
            first = min(blockers, key=lambda v: (v[1] is None, v[1] or 0.0, v[0]))
            fixes.append({"lot": lot_id, "name": assignee, "sha": frozen_sha,
                          "blocked_ts": first[1], "blocked_by": first[0],
                          "title": row.get("title") or "",
                          "state": row.get("state") or "",
                          "app": row.get("app") or ""})
    pending.sort(key=lambda r: (r["designated_ts"] is None, r["designated_ts"] or 0.0,
                                r["lot"], r["name"]))
    fixes.sort(key=lambda r: (r["blocked_ts"] is None, r["blocked_ts"] or 0.0,
                              r["lot"]))
    return lots, pending, fixes


def _pending_read(db, *, unreadable: Optional[list] = None) -> tuple[list, list]:
    """`(lots, pending)` of `_owed_read`, the reviews side (#3033)."""
    lots, pending, _fixes = _owed_read(db, unreadable=unreadable)
    return lots, pending


def _loads(db, *, unreadable: Optional[list] = None) -> dict:
    """Open lots per agent (the load of the selection), in **one** read.

    The charge of a reviewer is every open lot they carry: the lots assigned to
    them, plus the reviews they still owe (#3004) — `_pending_read`, the same
    calculation as their queue (`pending_reviews`, #3033). The second part is
    what was missing: a reviewer with an empty assignment queue but a full
    review queue looked free, so every freeze of their family picked them
    again. An unreadable read is zero, as before: never a guess and never a
    failed freeze. A lot where the agent is both assignee and designated
    reviewer counts once: `charges` is a set of (lot, agent).

    #3047: an unreadable mark charges nobody and is reported in `unreadable`
    as `(lot, note id)`; the caller journals it (`_note_unreadable`).
    """
    try:
        lots, pending = _pending_read(db, unreadable=unreadable)
    except Exception:  # noqa: BLE001 - unreadable load: zero, never a guess
        return {}
    charges = {(lot_id, assignee) for lot_id, assignee in lots if assignee}
    charges.update((row["lot"], row["name"]) for row in pending)
    out: dict = {}
    for _lot_id, name in charges:
        out[name] = out.get(name, 0) + 1
    return out


def _host_loads(db, *, now: Optional[float] = None) -> dict:
    """#11710 : `{hôte: score de charge}` du dernier relevé, vide si illisible.

    Un relevé absent ne bloque jamais la désignation : la charge de l'hôte
    n'est qu'un départage (`host_priority.load_score`).
    """
    from . import host_priority
    try:
        return host_priority.load_scores(db, now=now)
    except Exception:  # noqa: BLE001 - un relevé illisible reste neutre
        return {}


def pending_reviews(db, agent: Optional[str] = None) -> list:
    """The reviews still owed, oldest designation first (#3033), in one read.

    One row per (lot, reviewer): `lot`, `name`, `sha` (the frozen head),
    `designated_ts` (epoch of the designation for this head), `title`,
    `state`, `app`. `agent` restricts to one reviewer (names compared without
    case, like the verdict). The calculation is `_pending_read`, shared with
    the selection load (#3004); an unreadable mark designates nobody (#3047).
    The read raises when the base cannot be read: the caller says
    « unreadable », it never shows an empty queue.
    """
    _lots, pending = _pending_read(db)
    if agent is None:
        return pending
    wanted = str(agent).strip().lower()
    return [row for row in pending if row["name"].lower() == wanted]


def due_fixes(db, agent: Optional[str] = None) -> list:
    """The fixes still owed after a blocking verdict, oldest block first (#3288).

    One row per (lot, debtor): `lot`, `name` (the assignee who owes the fix),
    `sha` (the frozen head that was blocked), `blocked_ts` (epoch of the
    earliest still-standing block), `blocked_by` (its author), `title`,
    `state`, `app`. `agent` restricts to one debtor (names compared without
    case). The calculation is the `fixes` half of `_owed_read`, the same read
    as the pending reviews (#3033): a block discharges the reviewer's queue
    and opens the assignee's fix clock, one source for both. The read raises
    when the base cannot be read: the caller says « unreadable », it never
    shows an empty queue.
    """
    _lots, _pending, fixes = _owed_read(db)
    if agent is None:
        return fixes
    wanted = str(agent).strip().lower()
    return [row for row in fixes if row["name"].lower() == wanted]


def actionable_fixes(db, agent: Optional[str] = None, *, cfg=None,
                     now: float | None = None) -> list:
    """#7069: fixes that may wake their debtor now; parked debts stay owed.

    The first half of `split_fixes`. Unreadable holds or decisions raise.
    """
    return split_fixes(db, agent, cfg=cfg, now=now)[0]


def split_fixes(db, agent: Optional[str] = None, *, cfg=None,
                now: float | None = None) -> tuple[list, list]:
    """`(actionable, parked)` of `due_fixes` (#7069, #10820).

    A blocked lot with a live pilot hold is parked (intake hold reader and its
    scheduled-wake rule). #10820: so is a lot frozen on a human gesture still
    open — an owner decision pending on the lot, or a `hold: attente
    owner|avatar : <gesture>` of any author (`planned_waits.lots_human_gates`,
    the reader that defers scheduled wakes, #8285); the fix wakes again at
    the answer. A parked row carries `parked`, the reason, for the brief that
    still lists it (only the actionable half wakes). Unreadable holds or
    decisions raise.
    """
    from . import backlog, decisions, planned_waits
    rows = due_fixes(db, agent)
    if not rows:
        return [], []
    gates = planned_waits.lots_human_gates(
        db, [row["lot"] for row in rows], decisions.pending(db, now), cfg=cfg)
    blocked = [{"id": row["lot"]} for row in rows
               if row.get("state") == "blocked" and int(row["lot"]) not in gates]
    holds = backlog._take_holds(db, blocked, cfg=cfg)
    out, parked = [], []
    for row in rows:
        gate = gates.get(int(row["lot"]))
        if gate:
            parked.append(dict(row, parked="waiting for %s: %s"
                               % (gate["executor"], gate["gesture"])))
            continue
        hold = holds.get(row["lot"])
        if row.get("state") == "blocked" and hold:
            item = storage.of(db).work.get(int(row["lot"]))
            if item is None:
                raise RuntimeError("parked fix lot #%s unreadable" % row["lot"])
            if item.get("state") == "blocked" and backlog._hold_blocks(item, hold, now):
                parked.append(dict(row, parked="pilot hold"))
                continue
        out.append(row)
    return out, parked


def owed_work(db) -> tuple[list, list]:
    """`(pending, fixes)` of `_owed_read`, both halves in **one** read (#3333).

    For a caller that needs the reviews still owed and the fixes due together
    (the §9 pass: `green_verdict` and `blocked_freeze`): the rows are those of
    `pending_reviews` and `due_fixes` without an agent filter, from a single
    query instead of two. The read raises when the base cannot be read.
    """
    _lots, pending, fixes = _owed_read(db)
    return pending, fixes


def _note_unreadable(db, lot: int, state: str,
                     unreadable: Sequence[tuple]) -> None:
    """Journal unreadable designation marks once, without failing a freeze.

    The trace is written on the lot whose load observed the mark, the row the
    freeze transaction already holds: writing on the foreign lot would take a
    second lot's lock and two concurrent freezes could journal on each other.
    The line names the offending lot and the note id (#3047). The write is
    best effort, under a savepoint when a transaction is open: a failed trace
    must never abort the freeze it explains.
    """
    if not unreadable:
        return
    in_tx = db_mod.in_transaction(db)
    for bad_lot, note_id in unreadable:
        try:
            bad_lot, note_id = int(bad_lot), int(note_id)
        except (TypeError, ValueError):
            continue
        prefix = "%s%d:%d:" % (UNREADABLE_PREFIX, bad_lot, note_id)
        text = ("%s unreadable review designation mark ignored in the reviewer"
                " load (lot #%d, note #%s)" % (prefix, bad_lot, note_id))
        try:
            if storage.of(db).work.events_noted(prefix, 0.0, ids=[int(lot)]):
                continue
        except Exception:  # noqa: BLE001 - no duplicate proof: write the trace
            pass
        try:
            if in_tx:
                db.execute("SAVEPOINT review_designation_load_trace")
            try:
                storage.of(db).work.note(int(lot), state, text, SENDER)
            except Exception:  # noqa: BLE001 - a trace never blocks a freeze
                if in_tx:
                    db.execute("ROLLBACK TO SAVEPOINT review_designation_load_trace")
                    db.execute("RELEASE SAVEPOINT review_designation_load_trace")
                continue
            if in_tx:
                db.execute("RELEASE SAVEPOINT review_designation_load_trace")
        except Exception:  # noqa: BLE001 - best effort only
            continue


def _note_profile_unreadable(db, lot: int, state: str,
                             unreadable: Sequence[tuple]) -> None:
    """Journal an unreadable reviewer profile once, without failing a freeze.

    #4779: a registry row whose `capabilities` or `roles` cannot be read is
    not evidence that the agent may review — the candidacy is refused. The
    doubt is written on the lot being designated, deduplicated by
    `(agent, reason)`, so a replay or a second freeze does not repeat it. The
    write is best effort, under a savepoint when a transaction is open: a
    failed trace must never abort the freeze it explains.
    """
    if not unreadable:
        return
    in_tx = db_mod.in_transaction(db)
    for name, reason in unreadable:
        name = str(name or "").strip()
        reason = str(reason or "").strip()
        if not name or reason not in rd.UNREADABLE_PROFILE_REASONS:
            continue
        prefix = "%s%s:%s:" % (PROFILE_UNREADABLE_PREFIX, name, reason)
        text = ("%s reviewer %s refused as candidate: %s (canon §2, #4779)"
                % (prefix, name, rd.PROFILE_REASONS.get(reason, reason)))
        try:
            if storage.of(db).work.events_noted(prefix, 0.0, ids=[int(lot)]):
                continue
        except Exception:  # noqa: BLE001 - no duplicate proof: write the trace
            pass
        try:
            if in_tx:
                db.execute("SAVEPOINT review_designation_profile_trace")
            try:
                storage.of(db).work.note(int(lot), state, text, SENDER)
            except Exception:  # noqa: BLE001 - a trace never blocks a freeze
                if in_tx:
                    db.execute("ROLLBACK TO SAVEPOINT review_designation_profile_trace")
                    db.execute("RELEASE SAVEPOINT review_designation_profile_trace")
                continue
            if in_tx:
                db.execute("RELEASE SAVEPOINT review_designation_profile_trace")
        except Exception:  # noqa: BLE001 - best effort only
            continue


def _advances(db) -> dict:
    """The raw plan advance of each family, from the shared gauge history (#2668).

    The history (`quota_gauge_readings`) is read by every host of the mesh, so
    a DeepSeek host can compare the Claude and Codex plans even when it
    declares neither account. The reading is the raw pace: nominal multiplier
    and default ceiling, the same scale for every family; the declared
    `pace_multiplier`/`pace_ceiling` are deliberately not read (B of
    mesh-design on 4123b99). The gauge's own window and reset are the exact
    ones. Unreadable: an empty mapping, the selection keeps its load rule —
    never a failed freeze.
    """
    try:
        from . import review_pace, sous_utilisation

        rows = storage.of(db).operations.latest_gauges(
            since_s=sous_utilisation.PLAN_GAUGES_SINCE_S)
        return review_pace.family_advances(rows, now=time.time())
    except Exception:  # noqa: BLE001 - unreadable gauges: neutral, load decides
        return {}


def _notify(cfg, db, project: str, listing: Sequence[Mapping]) -> str:
    """The project's orchestrator, by the shared pilot rule (#2935).

    `alert_briefs.project_pilots` restricts the declared orchestrators to the
    project and, when none declares it, keeps the declared ones rather than
    naming nobody. The stable order names the first, exactly like a base
    failure. A project is never matched to a hard-coded pilot: the role comes
    from the canon and the project from the registry.
    """
    try:
        pilots = alert_briefs.project_pilots(
            str(project or "").strip(), list(listing), cfg=cfg, db=db)
    except Exception:  # noqa: BLE001 - no readable role: no recipient
        return ""
    return pilots[0] if pilots else ""


#: #10283 : les trois compteurs d'un tour. Les trois lus à zéro = rien produit.
ZERO_TOKEN_COLUMNS = ("input_tokens", "cached_input_tokens", "output_tokens")
#: #10283 : nombre de tours non productifs consécutifs qui fait une série.
#: Un seul peut être un échec passager (429, #4491 B1) : il n'exclut pas.
ZERO_TOKEN_STREAK = 2
#: #10283 : écart minimal entre le plus récent et le plus ancien tour de la
#: série. Deux échecs rapprochés sont une reprise (429 relancé en 60 s) ; une
#: série étalée est une indisponibilité durable.
ZERO_TOKEN_MIN_SPAN_S = 5 * 60.0
#: #10283 : borne de la garde. Au-delà, le relecteur redevient candidat : un
#: tour productif n'est pas la seule issue (B de cx2 : un relecteur sain aux
#: tours 0/0 ne pouvait jamais retrouver son siège ; N de l'auditeur : une
#: borne de temps ou une sonde). La désignation qui suit sert de sonde.
ZERO_TOKEN_GUARD_S = 2 * 3600.0
#: #10283 : borne de lecture par agent, assez pour dater le début d'une série.
ZERO_TOKEN_READ = 32


def _zero_token_values(row: Mapping) -> Optional[tuple]:
    """Les trois compteurs lus d'une ligne, ou None si l'un est illisible."""
    values = []
    for column in ZERO_TOKEN_COLUMNS:
        value = (row or {}).get(column)
        if value is None:
            return None
        try:
            values.append(int(value))
        except (TypeError, ValueError):
            return None
    return tuple(values)


def _turn_effect(row: Mapping) -> Optional[bool]:
    """Le tour a-t-il produit une réponse ? None = illisible (doute).

    La fin durable du tour (`turn_end` de la conversation) est la preuve, pas
    les compteurs : `completed` est un tour effectif, même à 0/0 (fil Codex
    repris à cumul inchangé avec réponse, #10256, B de cx2) ; `failed` ou
    `interrupted` n'a rien produit. Un statut absent ou inconnu ne prouve
    rien.
    """
    status = str((row or {}).get("outcome_status") or "").strip().lower()
    if not status:
        return None
    if status == "completed":
        return True
    if status in ("failed", "interrupted"):
        return False
    return None


def _zero_token_reviewers(db, listing: Sequence[Mapping], *, now=None) -> tuple:
    """#10283 : les agents dont les derniers tours n'ont rien produit.

    Le grand livre (`turn_costs`) donne la mesure, la fin de tour de la
    conversation (`turn_end`) la preuve : un relecteur dont le crédit est
    épuisé termine ses tours à 0/0 avec une fin `failed`, sans que son état
    cesse de paraître disponible. Le tour le plus récent décide : productif,
    `completed` même à 0/0 (#10256), ou sans preuve, il ne s'exclut pas. Une
    série de `ZERO_TOKEN_STREAK` tours 0/0 `failed`/`interrupted` consécutifs,
    étalée sur au moins `ZERO_TOKEN_MIN_SPAN_S` et dont le plus ancien date de
    moins de `ZERO_TOKEN_GUARD_S`, exclut ; la garde est bornée et la
    désignation qui suit la borne sert de sonde. Un compteur illisible, une
    ligne écartée, un appel fournisseur relayé, une série trop courte ou trop
    rapprochée, ou aucun tour ne prouvent rien : le doute n'exclut personne.
    Une lecture en échec rend une liste vide, jamais une exclusion devinée.
    """
    names = sorted({str((row or {}).get("name") or "").strip()
                    for row in listing or ()} - {""})
    if not names:
        return ()
    try:
        rows = storage.of(db).turn_costs.last_turns(names, count=ZERO_TOKEN_READ)
    except Exception:  # noqa: BLE001 - grand livre illisible : aucun zéro prouvé
        return ()
    now = time.time() if now is None else float(now)
    ledger: dict = {}
    for row in rows or ():
        name = str((row or {}).get("agent") or "").strip()
        if name:
            ledger.setdefault(name, []).append(row)
    out = set()
    for name, turns in ledger.items():
        streak = 0
        start = newest = None
        for row in turns:                 # du plus récent au plus ancien
            ts = float((row or {}).get("recorded_ts") or 0.0)
            if now - ts > ZERO_TOKEN_GUARD_S:
                break                     # hors de la garde : plus de preuve
            values = _zero_token_values(row)
            if values is None or any(values):
                break                     # compteur illisible ou tour productif
            if _turn_effect(row) is not False:
                break                     # répondu (0/0 effectif) ou doute
            if streak == 0:
                newest = ts
            streak += 1
            start = ts
        if (streak >= ZERO_TOKEN_STREAK and start is not None
                and newest is not None
                and newest - start >= ZERO_TOKEN_MIN_SPAN_S):
            out.add(name)
    return tuple(sorted(out))


def _candidates(listing: Sequence[Mapping], *, loads: Mapping, project: str, families,
                pilot: str, closed_hosts: Sequence[str] = (),
                unreadable_profiles: Optional[list] = None,
                relief: Sequence[str] = (),
                unproductive: Sequence[str] = (),
                runner_liveness: Optional[rd.RunnerLiveness] = None,
                host_loads: Optional[Mapping] = None) -> list:
    """The project's candidates, its pilot removed.

    The project's agents plus the agents of another team that declare it under
    `relit:` (#3185). The pilot receives the capacity alert; the review stays
    with the others, so the two roles never collapse into one mail — even when
    the pilot's card would make it a candidate. `closed_hosts` (#3328) is the
    host liveness evidence: an agent on a `draining`/`lost` host is not a
    candidate, like any recipient agent-mail cannot reach. #4779: an agent
    whose card does not prove the `propose` capacity and a role is not a
    candidate; an unreadable profile is reported through
    `unreadable_profiles` so the caller journals the doubt.
    `unproductive` (#10283) names the agents whose recent turns used no token
    **and** whose recorded end proves they produced nothing: a bounded guard
    keeps them out of the candidacy, then they are re-probed.
    #10506: `runner_liveness` is passed to the selection (`has_live_runner`):
    a candidate whose own runner proof is missing, stale or from another host
    is unavailable, even if its host serves other live runners.
    """
    candidates = rd.candidates_from_registry(listing, loads=loads,
                                             host_loads=host_loads,
                                             project=project,
                                             families=families,
                                             closed_hosts=closed_hosts,
                                             unreadable_profiles=unreadable_profiles,
                                             relief=relief,
                                             unproductive=unproductive,
                                             runner_liveness=runner_liveness)
    if pilot:
        candidates = [candidate for candidate in candidates if candidate.name != pilot]
    return candidates


def _pace_relief(cfg, db) -> tuple:
    """#10172 : les familles en pénurie dont un relecteur retenu par la seule
    allure est candidat (`review_pace_relief.starved`). Une lecture
    impossible n'en nomme aucune : le rythme tient."""
    from . import review_pace_relief
    try:
        return tuple(sorted(review_pace_relief.starved(cfg, db)))
    except Exception:  # noqa: BLE001 - doute : aucune exception au rythme
        return ()


def _runner_liveness(cfg, db, *, now: Optional[float] = None) -> rd.RunnerLiveness:
    """#10506 : l'instant et la fenêtre de la preuve de vie d'un exécuteur.

    Une seule lecture par passe, partagée par le vivier et les sièges manuels :
    la même fenêtre que `resume` et `relocation.runner_liveness_s`. L'instant
    est celui de la base (`clock_timestamp()`, l'horloge qui écrit
    `runner_seen_at`), jamais `time.time()` local : un hôte dont l'horloge
    retarde ou avance de plus d'une minute ferait sinon passer une preuve
    fraîche pour future ou périmée et viderait le vivier (#10506, relecture
    auditeur, précédent `reprise.py` #2625)."""
    if now is None:
        rows = db.query(
            "SELECT extract(epoch from clock_timestamp())::float8 AS ts")
        now = float(rows[0]["ts"])
    return rd.RunnerLiveness.from_cfg(cfg, now=now)


def _refresh_runner_candidates(candidates, listing, runner_liveness) -> list:
    """#10506 : réapplique la preuve de vie d'un exécuteur sous le verrou.

    `prepare` a lu la preuve hors transaction ; si un exécuteur s'éteint entre
    cette lecture et la désignation, la ligne ne doit pas rester candidate.
    Les candidats absents du registre relu sont aussi écartés (doute)."""
    if runner_liveness is None:
        return list(candidates or ())
    rows = {str((row or {}).get("name") or "").strip(): row
            for row in listing or () if str((row or {}).get("name") or "").strip()}
    out = []
    for candidate in candidates or ():
        name = str(getattr(candidate, "name", "") or "").strip()
        row = rows.get(name)
        if row is not None and rd.has_live_runner(row, liveness=runner_liveness):
            out.append(candidate)
            continue
        try:
            out.append(dataclasses.replace(candidate, available=False))
        except (TypeError, ValueError):
            continue
    return out


def _manual(db, item: Mapping) -> list:
    """The reviewer names that were designated by hand, not by a past freeze.

    `work_items.reviewers` holds both. An automatic name is one a
    `review-designation:` mark carries; subtracting them keeps the manual
    exception visible on a replay and lets a new freeze clear only the names
    it wrote itself. #3602: the name alone is not enough — a pilot may
    re-designate a name an earlier mark already carried. The manual journal
    line (`reviewer X designated`) is dated by its journal id: the name is
    manual again when that gesture follows the latest mark carrying it. A
    later selection that names the same reviewer makes it automatic again.
    An unreadable mark set keeps every current name manual (no gesture is
    dropped on a read we cannot prove).
    """
    from .work_reviewers import designated

    try:
        names = list(designated(dict(item or {})))
    except Exception:  # noqa: BLE001 - unreadable list: no manual exception
        return []
    if not names:
        return []
    lot = int((item or {}).get("id") or 0)
    marks = _marks(db, lot)
    if marks is None:
        return names
    carried: dict = {}
    for row_id, _kind, noted, _ts in marks:
        for reviewer in noted.get("reviewers") or ():
            name = str((reviewer or {}).get("name") or "").strip()
            if name:
                carried[name] = max(carried.get(name, 0), int(row_id))
    manual = _manual_designations(db, lot)
    if manual is None:
        return [name for name in names if name not in carried]
    return [name for name in names
            if name not in carried
            or (name in manual and manual[name][0] > carried[name])]


def _waiver(item: Mapping) -> bool:
    """The raw `-none` waiver of the lot, never overridden by a designation.

    `work_reviewers.designated` filters `-none` out: the waiver is an authority
    gesture (#1979), so it is read on the raw column here. A new freeze of
    another head lapses it in storage before the hook (#2281); when it is still
    there, no reviewer is added and no mail is sent (#2627).
    """
    from .storage.postgres.work import REVIEWER_NONE

    item = item or {}
    if str(item.get("reviewer") or "").strip() == REVIEWER_NONE:
        return True
    names = item.get("reviewers")
    if names is None:
        names = [item.get("reviewer")]
    return any(str(name or "").strip() == REVIEWER_NONE for name in names or ())


def _effective_waiver(db, item: Mapping) -> bool:
    """A signed production decision cannot be waived by a reviewer marker."""
    return (_waiver(item) and
            not review_floor.production_decision_floor(db, int(item["id"])))


def _provenance_exit(cfg, db, lot: int, freeze: Mapping, frozen_sha: str,
                     repo, authors, correctors, global_families):
    """#10676 : la sortie de provenance sur le gel lu, ou None.

    Le gel lu est provisoire au gel (identifiant au-delà des jalons), sinon le
    jalon ; avec les jalons de gel du lot, il lie l'autorisation à un seul gel
    (B cx2). Une lecture illisible ne donne aucune sortie. #11677 : lue même
    sans famille reportée, car un delta écrit par plusieurs familles peut
    aussi laisser moins de `required` familles éligibles (`short_families`)."""
    from . import review_provenance_exit
    try:
        freezes = [row for row in (work.milestones(db, int(lot)) or [])
                   if row.get("kind") == "frozen"]
        this = {"id": freeze.get("id"),
                "at_ts": freeze.get("at_ts") or time.time(),
                "sha": frozen_sha, "kind": "frozen"}
        if not any(int(row.get("id") or 0) == int(this["id"] or 0)
                   for row in freezes):
            freezes.append(this)
        return review_provenance_exit.of_head(
            db, int(lot), frozen_sha, freeze=this, freezes=freezes,
            cfg=cfg, repo=repo,
            authors=(rd.names_of(authors) | rd.names_of(correctors)),
            now=time.time())
    except Exception:  # noqa: BLE001 - preuve illisible : aucune sortie
        return None


def exit_applies(inputs) -> bool:
    """#10676 : une sortie tracée lève-t-elle l'impossibilité #10671 sur ce gel ?"""
    reading = getattr(inputs, "provenance_exit", None)
    return bool(isinstance(reading, Mapping) and reading.get("applies"))


def _delta_reading(commit_families, global_families=()):
    """#7745 : les familles d'auteur par delta, ou None sans lecture.

    La même règle que le gel (`freeze_families.assess`) et la porte
    (`merge_queue.review_gate`) : `review_deltas.delta_families` rend un delta
    par commit (famille globale reportée ajoutée) et un delta propre par
    famille reportée (#10671), et rend None si un commit de la plage n'a pas de
    lecture. Ce None garde le chemin historique, plus strict.
    """
    if not commit_families:
        return None
    from . import review_deltas
    return review_deltas.delta_families(
        list(commit_families), commit_families, global_families or ())


def _input_deltas(inputs):
    """#6661/#7745 : les deltas d'un `Inputs`, ou None s'il ne les porte pas.

    Un appelant de test peut simuler les entrées par un objet minimal
    (`types.SimpleNamespace`) : l'absence de la lecture par commit garde le
    chemin historique, jamais une `AttributeError` au milieu du gel.
    """
    return _delta_reading(getattr(inputs, "commit_families", None),
                          getattr(inputs, "global_families", ()))


def _manual_seats(manual: Sequence[str], listing: Sequence[Mapping],
                  authors: Sequence[Mapping], families, *,
                  correctors: Sequence[Mapping] = (),
                  closed_hosts: Sequence[str] = (),
                  unproductive: Sequence[str] = (),
                  answered: Sequence[str] = (),
                  commit_families=None, global_families=(),
                  excluded_families=(),
                  runner_liveness: Optional[rd.RunnerLiveness] = None) -> list:
    """The manual reviewers that cover a required seat (#2627).

    A manual reviewer is always kept in the column; this only says which ones
    count: a known family of the compiled policy, distinct from every author's
    family and from the other manual reviewers. An unknown family, or the
    author's family, does not prove independence: the seat remains missing and
    is designated automatically. A corrector cannot count its own seat either
    (#2739/#2888): a corrector is an author of this head, so its family is
    forbidden like any author's and its name does not cover a seat. #4779
    (B1 cx2): a manual seat whose card does not prove the `propose` capacity
    and a role covers nothing either — otherwise a canary designated before
    the guard, or by a path that did not read it, would keep the automatic
    selection from naming a real reviewer and the gate would stay held. The
    seat stays in the column (a pilot gesture); only its counting stops. The
    list is ordered like the column.

    #10283: a manual reviewer whose recent turns used no token with a recorded
    end proving they produced nothing (a bounded guard) covers nothing either,
    unless its verdict is already on the frozen head. #6664: an unavailable
    manual reviewer (budget pause, stopped/dead, closed host) covers nothing
    either — the freeze must fall back on
    another seat of the same family or of an eligible family instead of
    re-sending the request to a reviewer that will not read it. #7174: an
    operator pause covers nothing either unless its verdict is already on the
    frozen head: the incident of #6961 showed that a manual seat on a
    reviewer asleep by the roadmap sleep counted as coverage, so the
    designation sent its request to an agent that could not read it and
    never woke it. The seat stays in the column (a pilot gesture); only its
    counting stops. The automatic selection then names an available
    same-family reviewer, or `_wake_sleeping_reviewers` lifts the automatic
    roadmap sleep of this very reviewer when no other seat of the family is
    available. A seat whose reviewer already rendered a verdict on the frozen
    head (`answered`) still covers: the opinion exists, the pause only follows
    it.
    """
    forbidden_names, forbidden_families = rd.families_of(authors)
    _names, corrector_families = rd.families_of(correctors)
    deltas = _delta_reading(commit_families, global_families)
    if deltas is not None:
        # #7745/#10671 : seule une famille qui a écrit **tous** les deltas ne
        # couvre aucun avis. Une famille globale (contenu reporté, #2924)
        # reste ajoutée à tous les deltas de commit et forme son propre delta ;
        # la famille d'un auteur d'un autre delta reste recevable pour celui-ci.
        forbidden_families = set(deltas[0]) if deltas else set()
        for delta in deltas[1:]:
            forbidden_families &= set(delta)
    else:
        forbidden_families = forbidden_families | corrector_families
    forbidden_names = forbidden_names | rd.names_of(correctors)
    rows = {str((row or {}).get("name") or ""): row for row in listing or ()}
    answered_names = {str(name or "").strip().casefold()
                      for name in answered or () if str(name or "").strip()}
    closed = {str(host).strip() for host in closed_hosts or () if str(host).strip()}
    # #10283 : un siège manuel dont les derniers tours 0/0 ont une fin qui
    # prouve qu'ils n'ont rien produit ne couvre rien, comme un relecteur
    # indisponible ; un avis déjà rendu sur la tête reste une preuve et garde
    # sa couverture.
    unproductive = {str(name or "").strip() for name in unproductive or ()
                    if str(name or "").strip()}
    excluded = {str(value or "").strip().lower()
                for value in excluded_families or () if str(value or "").strip()}
    covered = set(forbidden_families) | excluded
    seats = []
    for name in manual or ():
        name = str(name or "").strip()
        row = rows.get(name) or {}
        # #4779 (B1 cx2) : un siège manuel sans `propose` ou sans rôle ne
        # couvre aucun avis, sinon le filtre serait contourné par un siège
        # posé avant la garde (le siège reste dans la colonne).
        eligible, _reason = rd.reviewer_eligibility(row)
        if not eligible:
            continue
        # #6664/#7174 : un relecteur que le registre dit indisponible (budget,
        # arrêt, hôte fermé, pause opérateur) ne couvre pas le siège. #10506 :
        # une preuve de vie d'exécuteur absente ou périmée non plus. Un avis
        # déjà rendu sur la tête gelée reste une preuve.
        if (not rd.is_available(row, closed_hosts=closed,
                                runner_liveness=runner_liveness)
                or name in unproductive) \
                and name.casefold() not in answered_names:
            continue
        family = rd.live_family(row, families=families)
        if (not name or name in forbidden_names or not family
                or family in covered):
            continue
        covered.add(family)
        seats.append({"name": name, "family": family})
    return seats


def _completion_seats(inputs: Inputs, rows: Sequence[Mapping],
                      excluded: Iterable = ()) -> list:
    """#11521 : les sièges qui couvrent déjà un avis lors d'une complétion.

    La même règle que la sélection (`rd.select`) : par delta d'auteur quand
    la tête porte sa lecture (#7745, #10671), sinon la règle historique
    (`rd.manual_seats`). Sans cela, un auteur à familles agrégées (claude et
    deepseek) faisait écarter un siège deepseek pourtant éligible sur une
    tête d'un seul delta claude : la complétion le remplaçait par un autre
    relecteur et laissait sa demande sans siège.
    """
    deltas = _input_deltas(inputs)
    if deltas is None:
        return rd.manual_seats(rows, authors=inputs.authors,
                               fixers=inputs.correctors,
                               families=inputs.policy.families,
                               excluded_families=excluded)
    if rd.unknown_families(inputs.authors):
        return []
    # seule une famille qui a écrit **tous** les deltas ne couvre rien ; les
    # noms des auteurs et des correcteurs restent exclus partout (#2888)
    common = set(deltas[0]) if deltas else set()
    for delta in deltas[1:]:
        common &= set(delta)
    names = rd.names_of(inputs.authors) | rd.names_of(inputs.correctors)
    declared = {str(value or "").strip().lower()
                for value in inputs.policy.families or () if str(value or "").strip()}
    covered = common | {str(value or "").strip().lower()
                        for value in excluded or () if str(value or "").strip()}
    seats: list = []
    seen: set = set()
    for row in rows or ():
        row = dict(row or {})
        name = str(row.get("name") or "").strip()
        family = str(row.get("family") or "").strip().lower()
        if (not name or name in seen or name in names
                or family in rd.PLACEHOLDER_FAMILIES
                or family not in declared or family in covered):
            continue
        seen.add(name)
        covered.add(family)
        seats.append({"name": name, "family": family})
    return seats


def _completion_covers(inputs: Inputs, seats: Sequence[Mapping]) -> bool:
    """#11521 : la couverture des sièges gardés, jugée comme `_manual_covers`."""
    required = int(inputs.policy.required)
    deltas = _input_deltas(inputs)
    if deltas is None:
        return len(seats) >= required
    from . import review_deltas
    return review_deltas.covered(
        deltas, [seat["family"] for seat in seats], required,
        policy_families=inputs.policy.families,
        carried_families=(() if exit_applies(inputs)
                          else getattr(inputs, "global_families", ()) or ()),
        lifted=exit_applies(inputs))


def _manual_covers(inputs: Inputs) -> bool:
    """Whether the manual reviewers alone prove every required opinion (#2627).

    A manual reviewer of an unknown family does not count, and an unknown
    author family or an unknown commit provenance means no independence can be
    proven at all: the designation then goes through the normal waiting path
    (and its capacity alert), never a manual no-op that would look sufficient.
    """
    if not inputs.manual:
        return False
    required = int(inputs.policy.required)
    if required == 0:
        return True
    if inputs.unknown_authors or rd.unknown_families(inputs.authors):
        return False
    deltas = _input_deltas(inputs)
    if deltas is not None:
        # #7745 : la couverture se juge par delta, comme la porte du gel.
        from . import review_deltas
        return review_deltas.covered(
            deltas, [seat["family"] for seat in inputs.manual_seats], required,
            policy_families=inputs.policy.families,
            carried_families=(() if exit_applies(inputs)
                              else getattr(inputs, "global_families", ()) or ()),
            lifted=exit_applies(inputs))
    return len(inputs.manual_seats) >= required


def _held_manual(inputs: Inputs, reported: Sequence[str] = ()) -> list:
    """Les sièges manuels gardés qui doivent être relancés sur cette tête.

    #4582 : ils couvrent un avis (`missing: 0`) mais n'ont pas de verdict sur
    la tête gelée et leur avis antérieur n'est pas reporté. `reported` sont les
    acteurs dont le verdict va être reporté (#2442), même quand le plan est
    partiel. Les sièges qui y figurent, comme ceux qui ont déjà rendu un avis
    sur la tête (`inputs.answered`), ne sont pas relancés."""
    answered = {str(name or "").strip().lower()
                for name in inputs.answered or () if str(name or "").strip()}
    answered |= {str(name or "").strip().lower()
                 for name in reported or () if str(name or "").strip()}
    return [dict(seat) for seat in inputs.manual_seats or ()
            if str((seat or {}).get("name") or "").strip().lower()
            not in answered]


def _verdicts_on(db, lot: int, sha: str) -> tuple:
    """Les acteurs qui ont déjà un verdict sur `sha` (tête gelée), #4582.

    Un siège manuel gardé ne se relance pas quand son avis porte déjà sur la
    tête gelée : le regel de la même tête, ou un verdict rendu avant le gel,
    ne redemande rien. La lecture est celle des jalons du lot (`_same_freeze`,
    les SHA abrégés compris) ; un journal illisible ne prouve aucun verdict —
    le siège sera relancé, jamais laissé sans courrier sur un doute.
    """
    names: list = []
    try:
        rows = storage.of(db).work.milestones(int(lot), None) or []
    except Exception:  # noqa: BLE001 - lecture impossible : aucun verdict prouvé
        return ()
    target = str(sha or "").strip().lower()
    if not target:
        return ()
    for row in rows:
        if str((row or {}).get("kind") or "") != "verdict":
            continue
        if not rd._same_freeze(target, (row or {}).get("sha")):
            continue
        name = str((row or {}).get("actor") or "").strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _answered_seats(db, lot: int, sha: str, listing, families, *,
                    receipts_required: bool = False) -> list:
    """Les sièges qu'un verdict `ok` couvre déjà sur la tête gelée (#10206).

    Un verdict reporté est un jalon `verdict` copié sur la nouvelle tête
    (#2442) : la porte le compte, la désignation doit compter son siège. Sans
    cela, une famille dont le relecteur est en pause au gel (ou partie) est
    annoncée « sans relecteur disponible » alors que son avis `ok` est déjà
    sur la tête — le constat du lot nexlink #6625 du 10/12.

    Seul le **dernier** verdict de chaque acteur décide (un `blocked` après un
    `ok` ne couvre rien, un `ok` après un `blocked` couvre) ; c'est la même
    règle « dernier de chaque relecteur » que la porte, appliquée après le
    même filtre de preuve : en classe sensible, un verdict sans son reçu exact
    ne compte pas, donc il ne masque pas non plus un `ok` plus ancien. La
    famille est celle de la porte (`merge_queue.verdict_family`) : le harnais
    du reçu, à défaut le harnais **déclaré** de l'acteur, jamais celui de sa
    session courante. Un acteur ne compte qu'une fois (son dernier verdict) ;
    une famille peut apparaître plusieurs fois ici : un auteur ou un correcteur
    de la tête peut avoir un `ok` dans la famille d'un relecteur indépendant
    (#10206 B impl-11). La sélection valide les noms puis ne garde qu'un siège
    par famille, dans le même ordre que la porte : dédupliquer ici, avant le
    filtre des noms, laissait l'avis d'un auteur masquer l'avis indépendant de
    sa famille et annoncer un siège manquant. Une lecture de jalons ou de
    registre illisible ne prouve aucun siège : la désignation attend, elle ne
    suppose pas un avis.
    """
    try:
        rows = storage.of(db).work.milestones(int(lot), None) or []
    except Exception:  # noqa: BLE001 - lecture impossible : aucun siège prouvé
        return []
    target = str(sha or "").strip().lower()
    if not target:
        return []
    from . import merge_queue
    from .merge_queue import _exact_verdict_receipt
    exact = bool(receipts_required)
    latest: dict = {}
    for row in rows or ():
        row = dict(row or {})
        if str(row.get("kind") or "") != "verdict":
            continue
        if not rd._same_freeze(target, row.get("sha")):
            continue
        actor = str(row.get("actor") or "").strip()
        if not actor:
            continue
        receipt = None
        if exact and not actor.startswith(work.HUMAN_PREFIX):
            receipt = _exact_verdict_receipt(db, row)
            if receipt is None:
                continue
        order = (float(row.get("at_ts") or 0.0), int(row.get("id") or 0))
        key = actor.casefold()
        if key not in latest or order > latest[key][0]:
            latest[key] = (order, row, receipt)
    seats: list = []
    for _order, row, receipt in sorted(latest.values(),
                                       key=lambda entry: entry[0]):
        if str(row.get("verdict") or "") != "ok":
            continue
        name = str(row.get("actor") or "").strip()
        try:
            family = merge_queue.verdict_family(
                db, row, families=families, receipt=receipt)
        except Exception:  # noqa: BLE001 - registre illisible : aucun siège prouvé
            continue
        if not family:
            continue
        seats.append({"name": name, "family": family})
    return seats


# --------------------------------------------------------------------------
# the inputs of one freeze
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    """The target certified outside the transaction, for one frozen head."""
    repo: str
    declared: str
    sha: str
    head: str


def prepare_target(cfg, db, item: Mapping, head: str, *,
                   fetch: bool = True, hint: str = "") -> Target | Unavailable:
    repo = _repository(db, cfg, item, head, fetch=fetch, hint=hint)
    if not repo:
        # #9812 : le dépôt nommé par la marque du gel est dit, avec l'hôte :
        # le refus ne doit pas se lire comme une panne passagère du dépôt du
        # projet.
        named = _frozen_repository(db, item, head)
        where = (" (freeze mark names %s; no clone or mirror of it on host %s"
                 " obtained the head)" % (named, getattr(cfg, "host", "") or "?")
                 if named else "")
        return Unavailable("no repository holds the frozen head %s: cannot read the"
                           " frozen diff%s" % (head[:12], where))
    base = lot_class.default_base(cfg, item, repo)
    if not base:
        # #6769 : un dépôt compagnon sans cible déclarée est refusé nommément.
        return Unavailable(lot_class.companion_refusal(cfg, item, repo)
                           or "no target branch known for lot #%d" % int(item["id"]))
    try:
        sha = review_target.resolve(repo, base, fetch=fetch)
    except (review_target.TargetError, canon_mod.GitError) as exc:
        return Unavailable(str(exc), terminal=bool(getattr(exc, "terminal", False)))
    return Target(repo, base, sha, head)


def _latest_freeze_marker(db, lot: int, *, before_id: Optional[int] = None) -> Optional[list]:
    """`[id, sha]` du `frozen` de plus grand id (strictement avant `before_id`).

    #3948 : la lecture hors transaction capture cette marque ; le hook la relit
    sous le verrou. Un gel concurrent écrit pendant la lecture rend la
    préparation incomplète (ses auteurs ne sont pas dans la lecture) : la
    désignation attend alors le rejeu de récupération au lieu de désigner sur
    une frise périmée. La borne est l'**id**, comme le filtre `id < gel` de la
    lecture des gels antérieurs — jamais `at` : l'horodatage est celui du début
    de la transaction, et un gel concurrent peut avoir commencé plus tôt.
    None = frise illisible, jamais un zéro supposé.
    """
    try:
        rows = storage.of(db).work.milestones(int(lot), None) or []
        if before_id is not None:
            rows = [row for row in rows
                    if int(row.get("id") or 0) < int(before_id)]
        rows = [row for row in rows if row.get("kind") == "frozen"]
        row = max(rows, key=lambda value: int(value.get("id") or 0),
                  default=None)
    except Exception:  # noqa: BLE001 - frise illisible : l'appelant attend
        return None
    if row is None:
        return []
    return [int(row.get("id") or 0), str(row.get("sha") or "").strip().lower()]


def _prepared_basis(item: Mapping, target, latest) -> dict:
    """L'état dont dépend la lecture préparée, à revérifier sous le verrou.

    La politique d'avis vient du contenu gelé et du commit de canon audité :
    elle ne dépend pas des verrous du lot et n'est pas relue ici (ce serait une
    lecture Git sous le verrou). Le plancher d'avis est un journal du lot : il
    est relu à part, car seul un plancher qui dépasse le compte préparé change
    le besoin (un plancher plus bas ne retire aucun avis dû).
    """
    return {
        "assignee": str((item or {}).get("assignee") or ""),
        "target_declared": str(getattr(target, "declared", "") or ""),
        "latest_freeze": latest,
    }


def prepare(cfg, db, lot: int, *, freeze: Optional[Mapping] = None,
            fetch: bool = True, target=None, note_unreadable: bool = True,
            milestone_proof: Optional[Mapping] = None) -> Inputs | Unavailable:
    """Reads the machine inputs of a freeze; an expected refusal is `Unavailable`.

    `fetch=False` keeps the read local (no `git fetch`), as the freeze
    transaction requires. A branch target then needs the `target` snapshot
    prepared outside the transaction; otherwise the read is unavailable.

    `note_unreadable=False` (#3948) skips the charge note written by the
    reading: the caller reads outside the freeze transaction and carries the
    list in `Inputs.unreadable`, so the note stays in the freeze's
    transaction. `milestone_proof` is the already-captured proof of the
    `frozen` milestone being written: it serves as the reference author's
    receipt when the milestone does not exist yet."""
    item = work.get(db, int(lot))
    if item is None:
        return Unavailable("lot #%d not found" % int(lot))
    if freeze is None:
        rows = storage.of(db).work.milestones(int(lot), pg.MILESTONES)
        row = plan_git.latest_freeze(rows)
        if row is None or not str(row.get("sha") or "").strip():
            return Unavailable("lot #%d is not frozen: no `frozen` milestone" % int(lot))
        freeze = {"id": int(row["id"]), "sha": str(row.get("sha") or "").strip(),
                  "at_ts": row.get("at_ts"), "actor": row.get("actor") or ""}
    else:
        freeze = dict(freeze)
    frozen_sha = str(freeze.get("sha") or "").strip()
    if not frozen_sha:
        return Unavailable("freeze #%s names no commit" % (freeze.get("id"),))
    # #2786: a freeze must name a full commit id. Never resolve `HEAD` or a
    # branch in this host's clone to compute the frozen diff: that is how the
    # automatic designation read "no changed path" on the #2712 freeze.
    if not _SHA_TEXT.fullmatch(frozen_sha.lower()):
        return Unavailable(
            "freeze #%s names %r, not a full commit id: the designation never "
            "resolves a ref in its own clone — freeze again with the full head "
            "(`ameesh work milestone %d frozen --sha <commit>`)"
            % (freeze.get("id"), frozen_sha, int(lot)))
    if target is None:
        target = prepare_target(cfg, db, item, frozen_sha, fetch=fetch)
    if isinstance(target, Unavailable):
        return target
    if (target.head != frozen_sha
            or target.declared != lot_class.default_base(cfg, item, target.repo)):
        return Unavailable("the target changed since refresh: retry outside the freeze transaction")
    repo, base = target.repo, target.sha
    from . import packet_reviews

    # #3250 : `base` est déjà la cible exacte épinglée hors transaction ; c'est
    # elle que la lecture de provenance reçoit (#3116), sans la re-résoudre.
    read_target = base
    try:
        start, paths, commits = _reading_range(db, item, repo, base, frozen_sha)
    except packet_reviews.VehicleError as exc:
        return Unavailable("vehicle review unreadable: %s" % exc)
    except ActivationError as exc:
        return Unavailable(str(exc))
    # #11828 : une plage gelée vide (merge-base == tête : base == tête, ou tête
    # déjà dans la cible) n'a aucun commit propre. Aucun relecteur n'est dû,
    # même avec un plancher de production signé : le lot se route vers sa
    # preuve de livraison au lieu de désigner sur un diff vide (#11799/#61764).
    base_equals_head = str(start or "").strip().lower() == frozen_sha.lower()
    project = str(item.get("app") or "").strip()
    if not base_equals_head and not project:
        return Unavailable("lot #%d declares no project: the review policy is unknown"
                           % int(lot))
    manual = _manual(db, item)
    waiver = _effective_waiver(db, item)
    answered = _verdicts_on(db, int(lot), frozen_sha)
    runner_liveness = _runner_liveness(cfg, db)
    production_floor = (review_floor.production_decision_floor(db, int(lot))
                        if not paths and not base_equals_head else "")
    if base_equals_head or (not paths and not production_floor):
        # no changed file: no review is due, and no policy needs to be read
        # #3948 : la marque est bornée par l'id provisoire du gel, comme la
        # lecture des auteurs (`id < gel`) : un gel concurrent arrivé après la
        # préparation du jalon doit rester « nouveau » sous le verrou.
        latest = _latest_freeze_marker(db, int(lot),
                                       before_id=int(freeze.get("id") or 0))
        return Inputs(item=item, freeze=freeze, repo=repo, base=start, paths=[],
                      commits=[] if base_equals_head else commits,
                      policy=Policy(rules=(), families=(), risk="light", required=0,
                                    ref="", commit="", source=""),
                      authors=[], unknown_authors=[], correctors=[], candidates=[],
                      notify="", manual=manual, waiver=waiver, answered=answered,
                      runner_liveness=runner_liveness,
                      basis=_prepared_basis(item, target, latest),
                      target_tip=read_target,
                      base_equals_head=base_equals_head)
    policy = _policy(cfg, db, project, paths)
    if isinstance(policy, Unavailable):
        return policy
    # #3554 : un lot du canon qui touche sa politique est comparé à la base ;
    # une baisse d'exigence (avis ou classe) exige deux avis. Le résultat est
    # porté par `Policy` pour que la désignation et son journal le lisent.
    # #10318 : la conclusion est réglée par le journal du lot et celle de ce
    # calcul y est écrite (`_note_canon_lowering`) : sa mesure lève un doute
    # journalisé, son doute ne lève jamais une mesure datée d'un autre hôte.
    lowering = canon_lowering.settled_for_lot(cfg, db, lot, repo, start,
                                              frozen_sha, paths, lifts=True)
    if lowering is not None:
        policy = dataclasses.replace(
            policy, required=max(int(policy.required), lowering.floor),
            canon_lowering=lowering.to_dict())
    # #3183 : le plancher posé par un pilote (`review_floor`) relève le compte
    # de la désignation comme celui de la porte ; un journal illisible attend.
    floor = review_floor.apply({}, db, int(lot), cfg=cfg)
    if floor.get("reviews_floor_unreadable"):
        return Unavailable("review floor unreadable: %s" % floor["reviews_floor_unreadable"])
    if floor.get("production_reviews_floor"):
        policy = dataclasses.replace(policy, review_independence=(True, True),
                                     production_floor=True)
    policy = dataclasses.replace(policy, floor=int(floor.get("reviews_floor") or 0))
    if int(floor.get("reviews_floor") or 0) > policy.required:
        policy = dataclasses.replace(policy, required=int(floor["reviews_floor"]))
    # #9939 : l'exclusion de familles du lot est lue avec le plancher ; un
    # journal illisible n'est pas une absence d'exclusion — la désignation
    # attend au lieu de désigner une famille que le lot interdit.
    try:
        excluded = review_exclusion.families(db, int(lot), cfg=cfg)
    except Exception as exc:  # noqa: BLE001 - lecture stricte, jamais 0 supposé
        return Unavailable("review family exclusion unreadable: %s: %s"
                           % (type(exc).__name__, str(exc)[:200]))
    listing = registry.overview(db)
    # #10283 : le grand livre décide de la disponibilité d'un relecteur dont
    # les derniers tours ne produisent plus rien (crédit épuisé).
    unproductive = _zero_token_reviewers(db, listing)
    notify = _notify(cfg, db, project, listing)
    families = policy.families
    # #10206 : les sièges qu'un verdict `ok` de la tête couvre déjà, report
    # compris ; la sélection les compte comme des sièges automatiques. La
    # preuve du verdict est celle de la porte : en classe sensible, il lui faut
    # son reçu exact, et sa famille vient de ce reçu.
    receipts_required = bool(answered) and _exact_receipts_required(
        cfg, db, int(lot), frozen_sha, repo=repo)
    answered_seats = _answered_seats(db, int(lot), frozen_sha, listing, families,
                                     receipts_required=receipts_required)
    unreadable: list = []
    # #3328 : l'hôte perdu est la preuve de non-remise que lit agent-mail
    # (#3036). Une lecture en échec ne ferme aucun hôte : on ne devine pas
    # qu'un hôte est mort, et le doute ne désigne personne d'autre.
    closed_hosts = alert_briefs.claims_closed_hosts(db)
    # #4779 : un profil de relecture illisible (capacités ou rôles) n'est pas
    # une preuve ; la candidature est refusée et le doute journalisé, même
    # quand la note de charge est différée (`note_unreadable=False`) : ce n'est
    # pas la même lecture et une donnée absente ne doit pas disparaître.
    profile_unreadable: list = []
    candidates = _candidates(listing, loads=_loads(db, unreadable=unreadable),
                             host_loads=_host_loads(db),
                             project=project, families=families, pilot=notify,
                             closed_hosts=closed_hosts,
                             unreadable_profiles=profile_unreadable,
                             relief=_pace_relief(cfg, db),
                             unproductive=unproductive,
                             runner_liveness=runner_liveness)
    if unreadable and note_unreadable:
        _note_unreadable(db, int(lot), str(item.get("state") or ""), unreadable)
    if profile_unreadable:
        _note_profile_unreadable(db, int(lot), str(item.get("state") or ""),
                                 profile_unreadable)
    # #3948 : capturée AVANT la lecture des auteurs, la marque doit être
    # antérieure à ce que cette lecture voit ; sinon un gel arrivé entre les
    # deux serait réputé déjà lu et ses auteurs manqueraient. La borne est
    # l'id provisoire du gel, exactement le filtre `id < gel` de la lecture
    # des gels antérieurs : sous le verrou, la même marque est relue avant le
    # vrai id du jalon, et tout gel concurrent apparaît entre les deux.
    latest = _latest_freeze_marker(db, int(lot),
                                   before_id=int(freeze.get("id") or 0))
    author_commits: dict = {}
    commit_families: dict = {}
    global_families: set = set()
    # #4343 : un lot empilé sur un prérequis déclaré ne relit pas les commits
    # du parent (gelé et relu sur sa propre tête) ; la provenance inconnue d'un
    # commit du parent ne bloque donc pas l'enfant.
    parent_heads = _declared_parent_heads(db, item, repo, frozen_sha)
    #: #4679 B/P2 : reçus de correctifs introuvables sans lot — dits au gel,
    #: jamais des correcteurs (la porte ne les lit pas).
    doubts: list = []
    authors, unknown, correctors = review_authors.reading(
        db, item, freeze, commits, repo, families=policy.families, trace=True,
        base=start, head=frozen_sha, target=read_target,
        commits_out=author_commits, fetch=fetch,
        commit_families_out=commit_families,
        global_families_out=global_families,
        admitted_heads=parent_heads,
        milestone_proof=milestone_proof, doubts_out=doubts)
    # #10676 : la sortie tracée (#11677 : même sans famille reportée) ; un
    # journal ou des décisions illisibles ne la supposent jamais (attente).
    provenance_exit = _provenance_exit(cfg, db, int(lot), freeze, frozen_sha,
                                       repo, authors, correctors,
                                       global_families)
    from . import review_lot
    names = {str(row.get("name") or "").strip().lower() for row in authors}
    own_families = {
        str(row.get("name") or "").strip().lower():
            review_lot.family_of(str(row.get("harness") or ""), families)
        for row in listing
        if str(row.get("name") or "").strip().lower() in names}
    return Inputs(item=item, freeze=freeze, repo=repo, base=start, paths=paths,
                  target_tip=read_target, own_families=own_families,
                  commits=commits, policy=policy, authors=authors,
                  unknown_authors=unknown, correctors=correctors,
                  candidates=candidates, notify=notify,
                  unproductive=unproductive,
                  manual=manual, waiver=waiver, answered=answered,
                  answered_seats=answered_seats,
                  receipts_required=receipts_required,
                  manual_seats=_manual_seats(manual, listing, authors, families,
                                             correctors=correctors,
                                             closed_hosts=closed_hosts,
                                             unproductive=unproductive,
                                             answered=answered,
                                             commit_families=commit_families,
                                             global_families=global_families,
                                             excluded_families=excluded,
                                             runner_liveness=runner_liveness),
                  excluded_families=frozenset(excluded),
                  advances=_advances(db), author_commits=author_commits,
                  commit_families=commit_families,
                  global_families=global_families,
                  provenance_exit=provenance_exit,
                  unreadable=tuple(unreadable),
                  runner_liveness=runner_liveness,
                  basis=_prepared_basis(item, target, latest), doubts=doubts,
                  refreeze_delta=_refreeze_delta(db, int(lot), freeze, repo,
                                                 frozen_sha, read_target))


def _refreeze_delta(db, lot: int, freeze: Mapping, repo: str, sha: str,
                    target: str) -> Optional[dict]:
    """#11489 : le regel change-t-il le contenu du lot depuis le gel précédent ?

    Lecture Git locale, hors du verrou du gel (#3948). `mechanical` n'est vrai
    que sur une preuve (`rebase_identity` : même commit ou diff écrasé de
    patch-id identique depuis la base de chaque tête) ; un doute rend False,
    et la demande de delta part comme avant."""
    try:
        prior = _previous_freeze(db, lot, int((freeze or {}).get("id") or 0))
    except Exception:  # noqa: BLE001 - frise illisible : pas de preuve
        return None
    prior_sha = str((prior or {}).get("sha") or "").strip()
    if not prior_sha or not repo or not target:
        return None
    try:
        same = plan_git.rebase_identity(repo, prior_sha, sha, target)
    except Exception as exc:  # noqa: BLE001 - doute : la demande part
        same = {"mechanical": False, "detail": "%s: %s" % (type(exc).__name__, exc)}
    return {"prior": prior_sha, "mechanical": bool(same.get("mechanical")),
            "detail": str(same.get("detail") or "")}


@dataclass(frozen=True)
class PrepareFailure:
    """A `prepare` exception captured before the freeze transaction (#3948).

    `_designate_in_transaction` journals it like an in-transaction failure;
    the exception never escapes before the milestone is written, so a read
    error still leaves the freeze to the journal instead of losing it."""

    error: Exception


def _provisional_freeze(db, lot: int, head: str, actor: str) -> dict:
    """Le jalon lu avant l'INSERT : identifiant au-delà des marques du lot.

    La lecture hors transaction précède l'INSERT : elle doit voir exactement
    les marques que le futur jalon verra. Un identifiant au-delà de tous ceux
    du lot donne le même ensemble `id < gel` ; la base attribuera le vrai.
    `at_ts` est l'heure de la base, comme le jalon (jamais l'horloge de
    l'hôte, qui peut diverger). Une lecture impossible garde une borne haute
    et l'heure locale : la désignation lira alors toutes les marques
    antérieures, ce qui est le comportement sûr.
    """
    next_id = 2 ** 31 - 1
    at_ts = time.time()
    try:
        rows = db.query(
            "SELECT coalesce(max(id), 0) + 1 AS next_id,"
            "       extract(epoch from now())::float8 AS now_ts"
            "  FROM work_item_milestones WHERE work_item_id = %s", (int(lot),))
        row = (rows or [{}])[0]
        next_id = int(row.get("next_id") or 1)
        at_ts = float(row.get("now_ts") or at_ts)
    except Exception:  # noqa: BLE001 - lecture impossible : borne haute
        pass
    return {"id": next_id, "sha": str(head or "").strip(),
            "at_ts": at_ts, "actor": str(actor or "")}


def prepare_for_freeze(cfg, db, item: Mapping, head: str, *, target=None,
                       actor: str = "",
                       proof: Optional[Mapping] = None) -> Inputs | Unavailable | PrepareFailure:
    """Lit les entrées de la désignation **avant** la transaction du gel (#3948).

    `prepare` fait des lectures Git (plage gelée, politique du canon, et
    surtout `_carried_from_previous` sur tous les gels antérieurs). Appelée
    dans la transaction du jalon, elle la laissait `idle in transaction` plus
    de 180 s sur un lot à nombreux gels (incident #3889) ; la garde
    `idle_in_transaction_session_timeout` tuait alors la connexion, et le gel
    échouait sans que rien ne soit écrit.

    La lecture se fait donc ici, hors transaction, avec la cible déjà épinglée
    (`prepare_target`) et les objets des gels antérieurs déjà rapatriés
    (`prefetch_freeze_objects`). Le hook reçoit le résultat et ne fait plus que
    les écritures, sous le verrou du lot.

    `freeze` est provisoire : son identifiant est au-delà de tous les jalons du
    lot (même ensemble de marques antérieures), son `at_ts` est l'instant de
    la lecture (le jalon sera daté par la base), et `proof` tient lieu de reçu
    pour `reference_author` puisque le jalon n'existe pas encore. Hors tour
    (`proof is None`), la preuve est **vide** et non absente : sans cette
    distinction, `reference_author` lirait le reçu du jalon provisoire, dont
    l'id — `max(id du lot) + 1` — est un bigserial global qui désigne en
    général le jalon d'un autre lot (#3948, B2 dev4). Une exception est
    capturée dans `PrepareFailure` : le gel reste écrit, la désignation attend
    et le journal le dit, comme avant.
    """
    lot = int(item["id"])
    freeze = _provisional_freeze(db, lot, head, actor)
    try:
        return prepare(cfg, db, lot, freeze=freeze, fetch=False, target=target,
                       note_unreadable=False,
                       milestone_proof=proof if proof is not None else {})
    except Exception as exc:  # noqa: BLE001 - journalisé, jamais perdu
        return PrepareFailure(exc)


def prefetch_freeze_objects(db, item: Mapping, target, head: str) -> list[str]:
    """Rapatrie hors transaction les objets des gels antérieurs (#3836).

    `prepare(fetch=False)` refuse tout accès réseau dans la transaction du gel.
    Cette passe, appelée **avant** l'ouverture de cette transaction, demande à
    la forge du dépôt de lecture les objets absents des gels antérieurs : la
    désignation retrouve alors les mêmes auteurs qu'avant, sans jamais tenir
    les verrous du gel pendant un `git fetch` (180 s par objet au plus).
    #7252 : elle prépare aussi les commits **cités** par une réécriture
    d'auteur, sur la même plage que la lecture (`_reading_range`) ; sans cela,
    la lecture `fetch=False` les déclarerait non préparés au lieu d'exclure le
    correcteur qu'ils nomment.

    `target` est le `Target` épinglé par `prepare_target` (ou `Unavailable`) ;
    une cible illisible ne rapatrie rien, la désignation attendra. Jamais
    d'exception : une forge injoignable est une absence, pas un échec du gel.
    """
    if target is None or isinstance(target, Unavailable):
        return []
    commits: Sequence[str] = ()
    try:
        _start, _paths, commits = _reading_range(db, item, target.repo,
                                                 target.sha, head)
    except Exception:  # noqa: BLE001 - plage illisible : la lecture attendra
        commits = ()
    try:
        return review_authors.prefetch_prior_freezes(
            db, item, target.repo, head, commits=commits)
    except Exception:  # noqa: BLE001 - rapatriement au mieux : le gel continue
        return []


#: #3572 : le texte de la note et l'erreur du bloc, passés par réglages locaux
#: à la transaction (jamais interpolés dans le corps PL/pgSQL)
_LOWERING_NOTE = "ameesh.canon_lowering_note"
_LOWERING_ERROR = "ameesh.canon_lowering_error"
#: #10318 : la preuve structurée de la conclusion, par le même chemin
_LOWERING_EVIDENCE = "ameesh.canon_lowering_evidence"


def _note_canon_lowering(db, item: Mapping, freeze: Mapping, inputs: Inputs) -> None:
    """#3554 : la liste des fichiers abaissés au journal, une fois par tête.

    Un journal qui refuse ne perd ni le gel ni sa désignation ; l'échec est
    consigné sur stderr, jamais tu (#10343). Sans la conclusion écrite, la
    porte tient la tête à deux avis (`canon_lowering.settled_for_lot`) : une
    écriture perdue ne lève donc aucun plancher.
    La ligne porte le préfixe `canon-review-lowering:` et les commits exacts ;
    un rejeu de la même tête ne la double pas.

    #3572 : dans la transaction du gel, l'écriture passe par un bloc PL/pgSQL
    à exception, une sous-transaction côté serveur sur les deux pilotes (sous
    psql, la première erreur ferme la session : un SAVEPOINT client ne
    rattraperait rien). La note est écrite, ou l'échec est consigné sur stderr
    et la transaction du gel continue.
    """
    lowering = getattr(inputs.policy, "canon_lowering", None)
    if not lowering:
        return
    # #10318 : la conclusion de ce calcul (baisse, doute ou mesure sans
    # baisse) est écrite avec sa preuve structurée ; la porte et le quorum la
    # relisent (`canon_lowering.settle`). Sans elle (lecture antérieure), seule
    # une baisse est journalisée, en texte.
    record = lowering.get("journal") or {}
    text = str(record.get("text") or "") or canon_lowering.journal_text(lowering)
    proof = record.get("evidence") if isinstance(record.get("evidence"), dict) else None
    if not text:
        return
    # #10343 (B cx2 #253573) : la preuve nomme son gel. Une mesure d'un
    # nouveau gel est donc écrite même si une mesure identique l'a précédée
    # (`once`) : la porte ne lève un doute que par une mesure écrite après lui.
    freeze_id = int((freeze or {}).get("id") or 0)
    if freeze_id:
        text = "%s — gel #%d" % (text, freeze_id)
        if proof is not None:
            proof = dict(proof, freeze=freeze_id)
    try:
        if db_mod.in_transaction(db):
            _note_in_transaction(db, int(item["id"]), text, proof)
        else:
            # #10343 : hors transaction, la preuve accompagne la note. Une
            # connexion médiée la refuse (contrat L107) : la note est alors
            # perdue, et la porte tient deux avis (`settled_for_lot`).
            work.note(db, int(item["id"]), text, actor=SENDER, once=True,
                      evidence=dict(proof) if proof is not None else None)
    except Exception as exc:  # noqa: BLE001 - le gel reste, l'échec est dit
        print("ameesh: canon lowering journal of lot #%d not recorded: %s: %s"
              % (int(item["id"]), type(exc).__name__, str(exc)[:200]),
              file=sys.stderr)
    # #10343 (B cx2 #253579, dev3) : une mesure qui lève le doute d'une marque
    # ne compte qu'écrite après elle. Relue après l'écriture : absente
    # (refus, échec du bloc, journal illisible), la désignation tient deux
    # avis, comme la porte, et sa marque le dit (`risk_trace`).
    awaits = int(lowering.get("awaits") or 0)
    if awaits and not canon_lowering.written_after(
            db, int(item["id"]), str(lowering.get("head") or ""), awaits):
        held = canon_lowering.held_unwritten(lowering)
        print("ameesh: lot #%d: %s" % (int(item["id"]), held["settled_by"]),
              file=sys.stderr)
        inputs.policy = dataclasses.replace(
            inputs.policy, required=max(int(inputs.policy.required), 2),
            canon_lowering=held)


def _note_in_transaction(tx, lot: int, text: str,
                         proof: Optional[Mapping] = None) -> None:
    """La note `once` du journal de baisse, isolée dans un bloc à exception.

    #10318 : `proof` (la preuve structurée de la conclusion) va dans la
    colonne `evidence` ; la même note sans preuve (écrite avant) ne la
    remplace pas."""
    tx.query("SELECT set_config(%s, %s, true) AS note, set_config(%s, '', true)"
             " AS error, set_config(%s, %s, true) AS evidence",
             (_LOWERING_NOTE, text, _LOWERING_ERROR, _LOWERING_EVIDENCE,
              json.dumps(dict(proof), sort_keys=True) if proof else ""))
    body = (
        "DECLARE v_note text := current_setting(%(note)s); "
        "v_evidence jsonb := nullif(current_setting(%(evidence)s), '')::jsonb; "
        "BEGIN "
        "PERFORM 1 FROM work_items WHERE id = %(lot)d FOR NO KEY UPDATE; "
        "INSERT INTO work_item_events (work_item_id, state, note, actor, evidence) "
        "SELECT w.id, CASE WHEN w.state = 'delivered' THEN coalesce(to_jsonb(w)->>'legacy_state', w.state) ELSE w.state END, v_note, %(actor)s, v_evidence FROM work_items w "
        "WHERE w.id = %(lot)d AND NOT EXISTS (SELECT 1 FROM work_item_events e "
        "WHERE e.work_item_id = w.id AND e.note = v_note "
        "AND e.evidence IS NOT DISTINCT FROM v_evidence); "
        "IF FOUND THEN "
        "UPDATE work_items SET updated_at = now() WHERE id = %(lot)d; "
        "END IF; "
        "EXCEPTION WHEN query_canceled OR OTHERS THEN "
        "PERFORM set_config(%(error)s, SQLERRM, true); "
        "END" % {"note": db_mod.sql_literal(_LOWERING_NOTE), "lot": int(lot),
                 "actor": db_mod.sql_literal(SENDER),
                 "evidence": db_mod.sql_literal(_LOWERING_EVIDENCE),
                 "error": db_mod.sql_literal(_LOWERING_ERROR)})
    tx.execute("DO " + db_mod.sql_literal(body))
    rows = tx.query("SELECT current_setting(%s) AS error", (_LOWERING_ERROR,))
    if rows and rows[0]["error"]:
        print("ameesh: canon lowering journal of lot #%d not recorded: %s"
              % (int(lot), rows[0]["error"]), file=sys.stderr)


# --------------------------------------------------------------------------
# the writes
# --------------------------------------------------------------------------

def _freeze_label(freeze: Mapping) -> str:
    return "#%s (%s)" % (freeze.get("id"), str(freeze.get("sha") or "")[:12])


def _floor_prefix(lot: int, freeze_id: int, floor: int) -> str:
    """The idempotent journal prefix of one floor completion (#3557)."""
    return "%s%d:%d:%d:" % (FLOOR_PREFIX, int(lot), int(freeze_id), int(floor))


def _floor_of(db, lot: int, cfg) -> int:
    """The lot's current review floor; raises when the journal cannot be read.

    #3592 : an unreadable journal must not read as a floor of 0, otherwise a
    recorded designation looks complete and its completion is skipped without
    a trace. The caller reports the failure and writes nothing."""
    floor = review_floor.apply({}, db, int(lot), cfg=cfg)
    if floor.get("reviews_floor_unreadable"):
        raise ValueError(floor["reviews_floor_unreadable"])
    return int(floor.get("reviews_floor") or 0)


def _exclusions_of(db, lot: int, cfg) -> frozenset:
    """Les familles que le lot exclut de sa relecture (#9939).

    Lève quand le journal est illisible : l'appelant rend `unavailable` ou
    refuse le raccourci, jamais une exclusion de zéro supposée."""
    return frozenset(review_exclusion.families(db, int(lot), cfg=cfg))


def _with_live_families(db, seats, *, families) -> list:
    """The seats' families read from the registry, live before recorded (#7822).

    A carried mark (`verdict_carry.carried_mark_note`) names the reported
    reviewers without their family. The completion counted no family for
    them, judged the seats short and sent the kept reviewers a new request at
    every policy recheck (#7745, #7767). The family is the live one, as the
    selection reads it; an unreadable row leaves the seat without family,
    which never covers a seat.

    #10240: a recorded family is **not** trusted over the live one either. An
    agent declared codex but executed in deepseek fallback no longer covers
    the codex seat — the completion must not count that opinion as codex. An
    unknown live family (a row that cannot be read) keeps the recorded one,
    which is the historical proof the mark carries.
    """
    out = []
    for seat in seats or ():
        seat = dict(seat)
        try:
            row = registry.get(db, seat["name"]) or {}
        except Exception:  # noqa: BLE001 - an unreadable row proves nothing
            row = {}
        live = rd.live_family(row, families=families)
        if live:
            seat["family"] = live
        out.append(seat)
    return out


def _mark_covers(mark: Mapping, floor: int, *, column=None,
                 excluded=()) -> bool:
    """True when a recorded designation already covers `floor` opinions.

    Both the recorded required count and the **distinct families** of its
    reviewers must reach the floor: a mark that declares two opinions but
    names two agents of the same family still owes an independent one.
    `column` (the live reviewer names) excludes a seat the pilot removed: the
    mark alone would otherwise pretend the seat is still designated — and
    that holds even when no floor is set (#3685), otherwise `--apply` echoed
    a removed seat as the designation of the freeze. `excluded` (#9939) names
    the families the lot excludes: a mark that seats one does not cover, so a
    recovery retires that seat and provides the missing opinion."""
    mark = dict(mark or {})
    rows = [row for row in mark.get("reviewers") or ()]
    excluded = {str(value or "").strip().lower()
                for value in excluded or () if str(value or "").strip()}
    if excluded and any(str((row or {}).get("family") or "").strip().lower()
                        in excluded for row in rows):
        return False
    if column is not None:
        kept = [row for row in rows
                if str((row or {}).get("name") or "").strip() in column]
        if len(kept) < len(rows):
            # #3685 : un siège retiré à la main n'est plus désigné. La marque
            # ne le couvre pas, même sans plancher : le rejeu doit compléter
            # la désignation vivante, jamais renvoyer l'ancienne.
            return False
        rows = kept
    if floor <= 0:
        return True
    try:
        required = int(mark.get("required") or 0)
    except (TypeError, ValueError):
        required = 0
    families = {str((row or {}).get("family") or "").strip().lower()
                for row in rows}
    families.discard("")
    return required >= floor and len(families) >= floor and len(rows) >= floor


def acquired_on_head(db, cfg, lot: int, freeze: Mapping) -> bool:
    """Une désignation **complète** est-elle acquise sur ce gel (#5481) ?

    Une marque `waiting` (aucun candidat, ou sièges partiels) n'est pas une
    désignation acquise : le retour de capacité doit pouvoir la compléter.
    Une marque `designated` ou `carried` ne compte que si son compte et ses
    sièges **vivants** couvrent le plancher d'avis courant. Sert au raccourci
    « même tête » : des sièges hérités, une attente ou un siège que le pilote
    a retiré de la colonne ne le justifient pas.

    Une marque `carried` **provisoire** (écrite au gel sur le plan du report,
    avant qu'il soit accompli) n'est pas une désignation acquise non plus : le
    report peut encore refuser, et le raccourci « même tête » figerait une
    désignation que personne n'a faite (#5481, B/P1 cx2).

    La colonne `reviewers` est lue comme `_mark_covers(..., column=live)` et
    `_previous_designees` la lisent : un siège retiré n'est plus désigné même
    quand la marque le nomme encore (#3685). Une colonne illisible ne retire
    aucun nom (la marque seule fait foi), comme ailleurs.

    Une marque `carried` ne sérialise ni `required` ni la famille des acteurs
    reportés (`carried_mark_note`) : ses sièges sont son compte
    (`_carried_shape`), et `_mark_covers` la refuserait toujours au plancher.
    Sa lecture garde donc le plancher et la colonne ; le compte des familles
    n'est vérifié que s'il est complet, sinon il ne prouverait rien et toute
    marque carried resterait non acquise (B2)."""
    effective = _effective_mark(db, int(lot), int((freeze or {}).get("id") or 0),
                                since_ts=float((freeze or {}).get("at_ts") or 0.0))
    if effective is None:
        return False
    payload = dict(effective[2] or {})
    if effective[1] == "designation" and payload.get("state") == rd.WAITING:
        return False
    if effective[1] == "carried" and payload.get("provisional"):
        # #5481 (B/P1 cx2) : la marque écrite sur le plan du report n'est
        # qu'une provision. La prendre pour acquise ferait écrire au regel de
        # la même tête une marque définitive (`same_head_plan` ne reprend pas
        # le drapeau), la CLI sauterait la sélection via `same_head`, et
        # `designate_deferred(force=True)` ne contournerait plus cette marque :
        # aucun avis acquis sur la tête, aucune demande, aucune DEFERRED à
        # reprendre. La reprise doit rester possible après interruption ou
        # refus du report ; un report accompli écrit sa marque sans le drapeau.
        return False
    try:
        floor = _floor_of(db, int(lot), cfg)
    except Exception:  # noqa: BLE001 - plancher illisible : pas de raccourci
        return False
    try:
        excluded = _exclusions_of(db, int(lot), cfg)
    except Exception:  # noqa: BLE001 - exclusion illisible : pas de raccourci
        return False
    try:
        item = work.get(db, int(lot))
    except Exception:  # noqa: BLE001 - colonne illisible : la marque seule
        item = None
    live = _live_column(item)
    if effective[1] == "carried":
        rows = _carried_shape(payload).get("reviewers") or ()
        if live is not None:
            kept = [row for row in rows
                    if str((row or {}).get("name") or "").strip() in live]
            if len(kept) < len(rows):
                # #5481 (B1) : un siège retiré n'est plus couvert ; la reprise
                # doit compléter la désignation vivante, pas la figer.
                return False
        families = {str((row or {}).get("family") or "").strip().lower()
                    for row in rows}
        if excluded & families:
            return False
        if floor > 0 and "" not in families and len(families) < floor:
            # Les acteurs reportés n'ont pas de famille écrite ; le contrôle
            # ne s'applique que si la marque les porte toutes, sinon il
            # refuserait toute marque carried (B2).
            return False
        return len(rows) >= floor
    return _mark_covers(payload, floor, column=live, excluded=excluded)


def same_head_settled(db, cfg, lot: int, sha: str,
                      item: Mapping) -> Optional[dict]:
    """Le gel précédent quand un regel de la **même tête** n'a rien à redemander.

    #5481 : un regel qui nomme le SHA déjà gelé ne remet pas le quorum en jeu ;
    les avis rendus portent sur un contenu immuable et restent acquis. Une
    dispense `-none` suffit à écarter toute demande.

    #4582 : un siège **vivant** sans verdict sur cette tête doit encore être
    demandé (un siège manuel gardé d'un gel à l'autre, un gel différé
    interrompu avant sa sélection). Le raccourci ne vaut donc que si la
    désignation est acquise (`acquired_on_head`) et qu'aucun siège de la
    colonne n'attend son avis ; sinon None : l'appelant suit la désignation
    normale, qui ne relance pas les acteurs déjà entendus (`answered`). Une
    colonne ou une frise illisible laisse le raccourci (la marque seule fait
    foi), comme `acquired_on_head`.

    Rend le gel précédent — sa trace et son identifiant servent au hook — ou
    None. Des noms de la colonne peuvent être hérités d'une AUTRE tête (un gel
    différé interrompu les garde) : seule une marque effective du gel précédent
    ou une dispense prouvent une désignation acquise. La frise se lit par le
    registre des modules (L97), jamais par un import de son implémentation.
    """
    lot = int(lot)
    try:
        marks = storage.of(db).work.milestones(lot, None) or ()
    except Exception:  # noqa: BLE001 - frise illisible : gel normal
        return None
    from .modules import registry as module_registry
    dev = module_registry.get("dev")
    if dev is None:
        # Profil nu (AMEESH_MODULES=bare) : aucun module, aucune désignation ;
        # le gel reste sur le chemin normal.
        return None
    freeze = dev.latest_freeze(marks)
    if not freeze or not plan_git.same_commit((freeze or {}).get("sha"), sha):
        return None
    if _effective_waiver(db, item):
        return freeze
    if not acquired_on_head(db, cfg, lot, freeze):
        return None
    live = _live_column(item)
    if live:
        heard = {str(mark.get("actor") or "").strip().lower()
                 for mark in marks
                 if mark.get("kind") == "verdict"
                 and plan_git.same_commit(mark.get("sha"), freeze.get("sha"))}
        if any(str(name).strip().lower() not in heard for name in live):
            return None
    return freeze


def _removed_seats(db, lot: int, freeze: Mapping, live, *,
                   released=()) -> set:
    """The automatic seats of THIS freeze absent from the live column (#3617).

    Every mark of the freeze is read, not only the effective one: a floor
    completion that could only wait partially writes a `waiting` mark naming
    the live seats, so a seat the pilot removed before it appears only in an
    older mark of the same freeze. An unreadable journal removes nobody.

    `released` (#9939) names the families whose exclusion was just lifted: a
    seat absent because an exclusion retired it is not a manual removal, so a
    clear gesture lets its family be designated again."""
    freed = {str(value or "").strip().lower() for value in released or ()
             if str(value or "").strip()}
    names = set()
    for _row_id, _kind, noted, _ts in _marks(
            db, int(lot), freeze_id=int((freeze or {}).get("id") or 0),
            since_ts=float((freeze or {}).get("at_ts") or 0.0)) or ():
        for row in (noted or {}).get("reviewers") or ():
            name = str((row or {}).get("name") or "").strip()
            family = str((row or {}).get("family") or "").strip().lower()
            if name and not (family and family in freed):
                names.add(name)
    return names - {str(name or "").strip() for name in live or ()}


def _kept_seats(shape: Mapping, item: Mapping) -> list:
    """The designated seats of a mark still present in the reviewer column.

    A name the pilot removed from the column is **not** written back: the
    floor completion completes the live designation, it does not undo a manual
    removal. The families come from the mark, the same reading the freeze
    used."""
    from .work_reviewers import designated

    rows = (shape or {}).get("reviewers") or ()
    if item is None or (item.get("reviewers") is None
                        and item.get("reviewer") is None):
        # no readable column (old schema): the mark is the only evidence
        column = {str((row or {}).get("name") or "").strip() for row in rows}
    else:
        try:
            column = {str(name or "").strip() for name in designated(dict(item))}
        except Exception:  # noqa: BLE001 - unreadable column: keep nobody
            column = set()
    seats = []
    for row in rows:
        name = str((row or {}).get("name") or "").strip()
        if name and name in column:
            seats.append({"name": name,
                          "family": str((row or {}).get("family") or "").strip()})
    return seats


def _live_column(item: Mapping) -> Optional[set]:
    """The live reviewer names of a lot, or None when the column is unreadable.

    `work_reviewers.designated` filters `-none` out: a waiver is an authority
    gesture, not a removal. An old schema (no column) and an unreadable column
    both return None, so the mark alone is trusted instead of reading every
    seat as removed (#3557/#3685)."""
    item = item or {}
    if item.get("reviewers") is None and item.get("reviewer") is None:
        return None
    try:
        from .work_reviewers import designated
        return {str(name or "").strip() for name in designated(dict(item))}
    except Exception:  # noqa: BLE001 - unreadable column: the mark alone
        return None


def _note_unavailable(db, item: Mapping, freeze: Mapping, why: str,
                      threads: list, notify: str = "") -> None:
    """One journal note per freeze, plus a mail to the pilot when one is known.

    The note is the explicit waiting state: the freeze is kept, the designation
    is not recorded (a recovery run designates the same head once the cause is
    fixed). `events_noted` is bounded to the freeze, so a replay of the same
    freeze never adds a second note.
    """
    from . import mail

    lot = int((item or {}).get("id") or 0)
    freeze_id = int(freeze.get("id") or 0)
    since = float(freeze.get("at_ts") or 0.0)
    prefix = "%s%d:%d:" % (UNAVAILABLE_PREFIX, lot, freeze_id)
    if storage.of(db).work.events_noted(prefix, since, ids=[lot]):
        return
    text = "%s automatic reviewer designation not computed: %s" % (prefix, why)
    storage.of(db).work.note(lot, str((item or {}).get("state") or ""), text, SENDER)
    if not notify:
        return
    body = "\n".join([
        "Automatic reviewer designation unavailable at freeze (canon §2, #1617/#2447).",
        "",
        "Lot: #%s \"%s\"" % (lot, " ".join(str((item or {}).get("title") or "").split())),
        "- Freeze: frozen milestone %s." % _freeze_label(freeze),
        "- Reason: %s" % why,
        "",
        "Nothing is admitted implicitly. If this lot is light, no pre-merge reviewer",
        "is due (the other-family review happens after merge, canon §2). For a",
        "normal or sensitive lot, fix the canon policy or the evidence, then retry",
        "this same freeze:",
        "  ameesh work reviewers %d --apply    (ameesh >= %s)" % (lot, RECOVERY_FROM),
        "The manual path remains available and journaled on every installed version:",
        "  ameesh work reviewer %d <agent>." % lot,
    ])
    mail.send(db, SENDER, notify, body, work_item_id=str(lot),
              payload={"review_designation": {
                  "lot": lot, "freeze": freeze_id,
                  "sha": str(freeze.get("sha") or ""), "state": "unavailable"}},
              after_commit=threads)



def _marks(db, lot: int, *, freeze_id: Optional[int] = None,
           since_ts: Optional[float] = None) -> Optional[list]:
    """Les marques automatiques du lot, dans l'ordre du journal (#2487).

    Rend `[(row_id, kind, payload, created_ts)]`, `kind` valant
    `"designation"` (une sélection, y compris `waiting`), `"carried"` (une
    marque gardée par un report) ou `"continued"` (un regel à relecteurs
    inchangés, sans nouvelle désignation, #8118). `freeze_id` restreint à un
    gel. None quand le journal est illisible : l'appelant ne retire alors
    aucun nom et ne devine pas la marque effective.
    """
    from . import verdict_carry
    lot = int(lot)
    if freeze_id is None:
        prefixes = (("%s%d:" % (pg.MARK_PREFIX, lot), "designation"),
                    (verdict_carry.carried_mark_prefix(lot), "carried"),
                    (pg.continued_mark_prefix(lot), "continued"))
    else:
        prefixes = ((pg.mark_prefix(lot, int(freeze_id)), "designation"),
                    ("%s%d:" % (verdict_carry.carried_mark_prefix(lot), int(freeze_id)),
                     "carried"),
                    (pg.continued_mark_prefix(lot, int(freeze_id)), "continued"))
    since = 0.0 if since_ts is None else float(since_ts or 0.0)
    found = []
    for prefix, kind in prefixes:
        try:
            rows = storage.of(db).work.events_noted(prefix, since, ids=[lot])
        except Exception:  # noqa: BLE001 - journal illisible : rien n'est retiré
            return None
        for row in rows or ():
            note = str(row.get("note") or "")
            if kind == "designation":
                try:
                    payload = pg.designation_of(note)
                except rd.DesignationError:
                    continue
            elif kind == "continued":
                try:
                    payload = pg.continued_mark_of(note)
                except rd.DesignationError:
                    continue
            else:
                payload = verdict_carry.carried_mark_of(note)
            if payload is None:
                continue
            try:
                noted_freeze = int((payload.get("freeze") or {}).get("id") or 0)
            except (TypeError, ValueError):
                continue
            if freeze_id is not None and noted_freeze != int(freeze_id):
                continue
            found.append((int(row.get("id") or 0), kind, payload,
                          float(row.get("created_ts") or 0.0)))
    return sorted(found, key=lambda entry: entry[0])


def _effective_mark(db, lot: int, freeze_id: int, *,
                    since_ts: Optional[float] = None) -> Optional[tuple]:
    """La dernière marque automatique de CE gel (ordre du journal), ou None.

    Sélection ou report : la plus récente décrit seule l'état du gel (#2487,
    arbitrage du pilote). Une marque illisible ou d'un autre gel est ignorée.
    """
    marks = _marks(db, lot, freeze_id=int(freeze_id), since_ts=since_ts)
    return marks[-1] if marks else None



def _note_none(db, item: Mapping, freeze: Mapping, why: str) -> None:
    """Journal a light/no-review outcome once per freeze (#2561).

    A light lot has no pre-merge reviewer (canon §2: the other family reviews
    after merge). Without a mark the freeze kept no trace, and a pilot reading
    "no reviewer" could take it for a failed designation and designate by hand.
    The note is the explicit, machine-written explanation; no mail is sent
    because nothing is expected from anyone.
    """
    lot = int((item or {}).get("id") or 0)
    freeze_id = int(freeze.get("id") or 0)
    since = float(freeze.get("at_ts") or 0.0)
    prefix = "%s%d:%d:" % (NONE_PREFIX, lot, freeze_id)
    if storage.of(db).work.events_noted(prefix, since, ids=[lot]):
        return
    storage.of(db).work.note(
        lot, str((item or {}).get("state") or ""),
        "%s automatic reviewer designation: none — %s" % (prefix, why), SENDER)


def _waive_ownless_vehicle(db, item: Mapping, inputs: "Inputs") -> None:
    """#4109 : un véhicule sans delta propre reçoit la dispense de re-verdict.

    La désignation conclut NONE (« no changed path ») : aucun avis n'est dû,
    les membres portent les leurs. Sans la dispense (#1979), les portes
    attendaient pourtant « verdict from a reviewer (none designated) » et un
    agent devait se désigner. Un véhicule avec une résolution ou un commit
    propre, ou un lot ordinaire sans chemin, ne change pas."""
    from . import packet_reviews

    if inputs.paths or inputs.commits or not packet_reviews.is_vehicle(item):
        return
    work.waive_ownless_vehicle(db, int(item["id"]), SENDER, VEHICLE_WAIVER_EVENT)


def _none_outcome(db, lot: int, freeze: Mapping) -> Optional[dict]:
    """The journaled light/no-review outcome of this freeze, or None."""
    freeze_id = int((freeze or {}).get("id") or 0)
    since = float((freeze or {}).get("at_ts") or 0.0)
    prefix = "%s%d:%d:" % (NONE_PREFIX, int(lot), freeze_id)
    try:
        rows = storage.of(db).work.events_noted(prefix, since, ids=[int(lot)])
    except Exception:  # noqa: BLE001 - unreadable journal: no recorded outcome
        return None
    if not rows:
        return None
    text = str((rows[-1] or {}).get("note") or "")
    why = text.split("none — ", 1)[1] if "none — " in text else LIGHT_WHY
    return {"state": rd.NONE, "required": 0, "reviewers": [], "why": why,
            "freeze": dict(freeze or {})}


def _previous_reviewers(db, lot: int, freeze_id: int) -> list:
    """The reviewers of the lot's automatic designations outside `freeze_id`.

    Only the journal marks are read: a name that never appeared in a mark is a
    manual designation and must survive a new freeze. A `waiting` designation
    may name the seats already provided (#3596): they are automatic too, so
    they are read here — a new freeze retires them like any automatic name
    unless the pilot re-designated them after the mark (#3602, `_manual` and
    `_sync_reviewers` compare the dated manual lines themselves). A carried
    mark (#2487) is an automatic designation too.
    """
    names: list[str] = []
    for _row_id, _kind, noted, _ts in _marks(db, lot) or ():
        try:
            noted_freeze = int((noted.get("freeze") or {}).get("id") or 0)
        except (TypeError, ValueError):
            continue
        if noted_freeze == int(freeze_id):
            continue
        for reviewer in noted.get("reviewers") or ():
            name = str((reviewer or {}).get("name") or "").strip()
            if name and name not in names:
                names.append(name)
    return names


def _carried_mark(db, lot: int, freeze_id: int, *, since_ts: Optional[float] = None) -> Optional[dict]:
    """La marque `review-designation-carried` de CE gel, ou None (#2487).

    Une marque d'un autre gel, ou d'un autre lot, ne compte pas. La lecture est
    bornée à l'instant du gel quand il est connu, comme les marques de
    désignation (#1775, N3). Une marque illisible est ignorée : la reprise
    repasse par la désignation normale, jamais par une devinette.
    """
    carried = [payload for _row_id, kind, payload, _ts in
               _marks(db, lot, freeze_id=int(freeze_id), since_ts=since_ts) or ()
               if kind == "carried"]
    return carried[-1] if carried else None


def _force_superseded(db, lot: int, freeze: Mapping,
                      expected: Optional[int]) -> bool:
    """True when the mark a forced replay was decided on is no longer effective.

    #8008 : a recovery (executor pass, deferred designation) decides `force`
    on the provisional carried mark it read. The carry may land meanwhile, on
    another host, and write the final mark under the lot lock; forcing then
    sends the kept seats a delta request they do not owe. `expected` is the id
    of the mark the caller read; without it (explicit replay) `force` keeps
    its #2487 meaning.
    """
    if expected is None:
        return False
    effective = _effective_mark(db, int(lot), int((freeze or {}).get("id") or 0),
                                since_ts=float((freeze or {}).get("at_ts") or 0.0))
    return effective is None or int(effective[0]) != int(expected)


def _carried_shape(mark: Mapping) -> dict:
    """La forme rendue par le hook et la reprise pour une désignation gardée."""
    reviewers = []
    for row in (mark or {}).get("reviewers") or ():
        name = str((row or {}).get("name") or "").strip()
        if name:
            reviewers.append({"name": name,
                              "family": str((row or {}).get("family") or "")})
    return {"state": "carried", "required": len(reviewers),
            "reviewers": reviewers,
            "freeze": dict((mark or {}).get("freeze") or {}),
            "carried": [dict(entry or {}) for entry in (mark or {}).get("carried") or ()],
            "why": str((mark or {}).get("why") or
                       "verdicts carried: the reported reviewers are kept")}


def _latest_freeze(db, lot: int) -> Optional[dict]:
    """The latest `frozen` milestone of the lot, or None."""
    row = plan_git.latest_freeze(
        storage.of(db).work.milestones(int(lot), pg.MILESTONES))
    if row is None:
        return None
    return {"id": int(row["id"]), "sha": str(row.get("sha") or "").strip(),
            "at_ts": row.get("at_ts"), "actor": row.get("actor") or ""}


def frozen_authors(db, item: Mapping) -> Optional[list]:
    """Les auteurs de la tête gelée, tels que la désignation de son gel les a lus.

    #2864 : la proposition de relecture (#1677) doit écarter les familles de
    **tous** les auteurs de la plage gelée, comme la désignation au gel
    (#1617) et la porte (#2726), et pas seulement celle de l'assigné au gel.
    La marque `review-designation` du dernier gel garde la lecture exacte de
    `review_authors.reading` (noms, familles, preuves) : c'est cette lecture
    qui fait foi ici, sans relire la plage ni deviner une famille.

    La lecture n'est complète que si la marque nomme aussi les commits qu'elle
    n'a pas pu attribuer (`unknown_authors`, #2864) : des auteurs connus ne
    prouvent pas qu'aucun autre commit ne l'est pas. Une marque sans cette
    liste (antérieure au champ), ou qui la porte non vide, ne prouve donc rien.

    Rend la liste `{name, family}`, plus `families` pour un acteur prouvé sous
    plusieurs familles (#3584), ou None quand aucune lecture **complète**
    n'est disponible : pas de gel, pas de marque pour ce gel, journal
    illisible, marque antérieure à #2721 (sans `authors`), liste
    `unknown_authors` absente ou non vide, ou liste d'auteurs vide. L'appelant
    échoue alors fermé — aucune proposition de relecture.
    """
    lot = int((item or {}).get("id") or 0)
    if not lot:
        return None
    freeze = _latest_freeze(db, lot)
    if freeze is None:
        return None
    try:
        marks = _marks(db, lot, freeze_id=int(freeze["id"]),
                       since_ts=float(freeze.get("at_ts") or 0.0))
    except Exception:  # noqa: BLE001 - journal illisible : lecture inconnue
        return None
    for _row_id, kind, noted, _ts in reversed(marks or ()):
        if kind != "designation":
            continue
        rows = noted.get("authors")
        unknown = noted.get("unknown_authors")
        # #2864 : la complétude de la provenance se prouve ; une marque d'avant
        # le champ ne la prouve pas, et un inconnu explicite l'interdit.
        if not isinstance(rows, list) or not isinstance(unknown, list):
            return None
        if [value for value in unknown if str(value).strip()]:
            return None
        authors = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            author = {"name": name,
                      "family": str(row.get("family") or "").strip().lower()}
            families = row.get("families")
            if isinstance(families, (list, tuple, set, frozenset)):
                values = sorted({str(value).strip().lower() for value in families
                                 if str(value or "").strip()})
                if values:
                    # #3584 : une marque écrite après ce lot garde l'ensemble
                    # prouvé ; la proposition de relecture en exclut chacune.
                    author["families"] = values
            authors.append(author)
        return authors or None
    return None


def _lock_current_freeze(db, lot: int, freeze: Mapping) -> bool:
    """Locks the lot row and says whether `freeze` is still the latest one.

    `add_milestone` takes the same `FOR NO KEY UPDATE` lock of the lot row
    before inserting a `frozen` milestone: under this lock no new freeze can
    commit between the check and the writes that follow in the transaction.
    A recovery of an old freeze mutates nothing, not even the reviewer column
    of the newer head (B/P1 of the Codex review cx2 on #2447).
    """
    rows = db.query("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                    (int(lot),))
    if not rows:
        return False
    last = _latest_freeze(db, int(lot))
    if last is None:
        return False
    try:
        return (int(last["id"]) == int(freeze.get("id") or 0)
                and str(last.get("sha") or "").strip().lower()
                == str(freeze.get("sha") or "").strip().lower())
    except (TypeError, ValueError):
        return False


def _sync_reviewers(db, item: Mapping, freeze: Mapping, names, *, text: str = "") -> None:
    """Makes the automatic designation visible to the gate and to progress.

    The journal mark is the authoritative record, but the reviewers read by
    the merge gate, `progress` and the stale-reviewer alert are the
    `work_items.reviewers` column (`work_reviewers.designated`). Every
    automatic name is retired except the ones of the **effective** mark of the
    freeze — the last one in journal order, selection or carried (#2487): a
    late carry therefore removes the selection it supersedes, even in the same
    freeze. A name that never appeared in a mark is a manual designation and is
    preserved. #3602: a name a mark carried, then re-designated by hand after
    that mark, is preserved too — the journal id of the manual gesture orders
    it against each carrying mark, so a later selection naming the same
    reviewer makes it automatic again. A manual waiver (`-none`) is never
    overridden. An unreadable manual journal retires nothing: a pilot's
    gesture is never dropped on a read we cannot prove.

    `text`, when given, is the journal line of this sync (a verdict carry keeps
    the reported reviewers instead of designating, #2487).

    #3661: a `waiting` effective mark keeps only its seats still in the column
    (or named by the caller). A seat the pilot removed is never written back,
    whatever the path: a selection, a replay, an unavailable or light outcome."""
    from .storage.postgres.work import has_reviewers

    if not has_reviewers(db):
        return
    lot = int((item or {}).get("id") or 0)
    freeze_id = int((freeze or {}).get("id") or 0)
    if not _lock_current_freeze(db, lot, freeze):
        # A stale replay never writes the column of the newer head (B/P1 of
        # the Codex review cx2): no designation is recorded for this freeze.
        return
    rows = db.query(
        "SELECT reviewers FROM work_items WHERE id = %s FOR NO KEY UPDATE",
        (lot,))
    if not rows:
        return
    current = [str(name) for name in (rows[0].get("reviewers") or []) if name]
    if "-none" in current:
        if not review_floor.production_decision_verified(db, lot):
            return
        current.remove("-none")
    names = [str(name or "").strip() for name in names or ()]
    names = [name for name in names if name]
    marks = _marks(db, lot)
    if marks is None:
        return                    # journal illisible : aucun nom retiré
    # The effective mark of this freeze is authoritative even when the caller
    # names no new reviewer: a partial waiting designation (#3596) keeps the
    # seats it already provided, exactly like a carried mark (#2487).
    effective = _effective_mark(db, lot, freeze_id)
    keep_marks = {effective[0]} if effective else set()
    manual = _manual_designations(db, lot)
    retired = set()
    retired_freezes = set()
    current_sha = str((freeze or {}).get("sha") or "").strip()
    retired_same_head = False
    # #4963: an unavailable selection is not a replacement of this freeze's
    # seats, including an earlier freeze of the same content. Only a proven
    # effective mark can supersede them.
    protected = {str((reviewer or {}).get("name") or "").strip()
                 for _id, _kind, noted, _ts in marks
                 if (int((noted.get("freeze") or {}).get("id") or 0) == freeze_id
                     or (current_sha and
                         str((noted.get("freeze") or {}).get("sha") or "").strip()
                         == current_sha))
                 for reviewer in noted.get("reviewers") or ()} if not effective else set()
    if manual is not None:
        for row_id, _kind, noted, _ts in marks:
            if row_id in keep_marks:
                continue
            for reviewer in noted.get("reviewers") or ():
                name = str((reviewer or {}).get("name") or "").strip()
                if not name or name in protected:
                    continue
                gesture = manual.get(name)
                if gesture is not None and gesture[0] > row_id:
                    # #3602: the pilot re-designated this name after the mark
                    # that carries it; the dated journal gesture wins over the
                    # automatic past.
                    continue
                retired.add(name)
                if name in current:
                    retired_freezes.add(int((noted.get("freeze") or {}).get("id") or 0))
                    if current_sha and (noted.get("freeze") or {}).get("sha") == current_sha:
                        retired_same_head = True
    keep = [name for name in current if name not in retired]
    wanted = [str((reviewer or {}).get("name") or "").strip()
              for reviewer in (effective[2].get("reviewers") or () if effective else ())]
    if (effective is not None and effective[1] != "carried"
            and effective[2].get("state") == rd.WAITING):
        # #3661 : les sièges d'une attente sont écrits avec leur marque ; un
        # siège absent de la colonne a été retiré par le pilote.
        wanted = [name for name in wanted if name in current]
    wanted.extend(names)
    if effective is not None and effective[1] == "carried":
        from .agent_review_hold import carried_reviewers
        wanted = carried_reviewers(db, lot, wanted)
    for name in wanted:
        if name and name not in keep:
            keep.append(name)
    if keep == current:
        return
    # #5087: superseding automatic seats does not revoke the old reviewers'
    # right to offer an opinion. Restore the setting before another write in
    # this transaction, so a subsequent explicit withdrawal remains guarded.
    with db.transaction() as tx:
        previous = tx.query(
            "SELECT current_setting('ameesh.review_seat_rotation', true) AS value")
        previous = (previous[0].get("value") if previous else None) or ""
        tx.execute("SELECT set_config('ameesh.review_seat_rotation', 'on', true)")
        tx.query(
            "UPDATE work_items SET reviewers ="
            " ARRAY(SELECT jsonb_array_elements_text(%s::jsonb)) WHERE id = %s"
            " RETURNING reviewers",
            (json.dumps(keep), lot))
        tx.execute("SELECT set_config('ameesh.review_seat_rotation', %s, true)", (previous,))
    if names:
        text = text or "reviewers designated automatically at freeze #%d: %s" % (
            freeze_id, ", ".join(names))
    elif text:
        pass
    elif retired:
        previous = sorted(value for value in retired_freezes if value != freeze_id)
        if freeze_id in retired_freezes or retired_same_head:
            text = ("automatic reviewer seats superseded at freeze #%d: %s"
                    % (freeze_id, ", ".join(sorted(retired))))
        else:
            text = ("automatic reviewer designation of freeze %s cleared"
                    " (previous head): %s" % (
                        ", ".join("#%d" % value for value in previous),
                        ", ".join(sorted(retired))))
    else:
        return
    storage.of(db).work.note(lot, str((item or {}).get("state") or ""), text, SENDER)


_SAVEPOINT = "ameesh_review_designation"
#: #5136 : la levée du sommeil dans la reprise a son propre point de retour,
#: pour ne pas se confondre avec celui du gel.
_WAKE_SAVEPOINT = "ameesh_review_designation_wake"
#: #5136 : point de retour d'un appel isolé de la levée (lecture ou levée).
_GUARD_SAVEPOINT = "ameesh_review_designation_guard"


def _savepoint(tx, name: str = _SAVEPOINT) -> None:
    tx.execute("SAVEPOINT " + name)


def _release(tx, name: str = _SAVEPOINT) -> None:
    tx.execute("RELEASE SAVEPOINT " + name)


def _rollback(tx, name: str = _SAVEPOINT) -> None:
    tx.execute("ROLLBACK TO SAVEPOINT " + name)
    tx.execute("RELEASE SAVEPOINT " + name)


def _guarded(tx, call, default):
    """Run `call` in its own savepoint, returning `default` when it fails.

    #5136 : les appels de `_wake_sleeping_reviewers` promettent qu'une lecture
    ou une levée impossible laisse la désignation « comme avant ». Leurs
    `except` avalent bien l'exception, mais sous PostgreSQL une instruction en
    échec avorte la transaction : tout ce qui suit échoue. `RELEASE` est
    refusé dans une transaction avortée, il sert donc de sonde ; un échec
    revient au point de retour et rend la transaction utilisable. Sous psql la
    première erreur ferme la session et rien ne peut être rattrapé : l'erreur
    remonte alors, comme avant ce correctif.
    """
    _savepoint(tx, _GUARD_SAVEPOINT)
    try:
        out = call()
        _release(tx, _GUARD_SAVEPOINT)
    except Exception:
        _rollback(tx, _GUARD_SAVEPOINT)
        return default
    return out


def _internal_failure(cfg, tx, item: Mapping, freeze: Mapping, threads: list,
                      exc: BaseException) -> dict:
    """Journal/notify an unexpected selection failure and return the wait.

    Called only AFTER a savepoint rollback (or before any write): no partial
    mail, mark or reviewer column can survive from the failed attempt. A
    failure to write this note propagates, which rolls the freeze back: the
    milestone and its designation are one fact, never a half-mailed freeze.
    """
    why = "internal designation error: %s: %s" % (type(exc).__name__,
                                                  str(exc)[:240])
    notify = _notify(cfg, tx, str((item or {}).get("app") or ""),
                     registry.overview(tx))
    _note_unavailable(tx, item, freeze, why, threads, notify)
    _sync_reviewers(tx, item, freeze, [])
    return {"state": "unavailable", "reviewers": [], "freeze": dict(freeze or {}),
            "why": why}


class _ForcedPort:
    """Vue du port qui ignore la sélection déjà écrite du gel (#2487).

    `force` rejoue une désignation **réelle** après un report qui a refusé : la
    sélection supplantée du même gel ne doit pas être renvoyée telle quelle par
    `recorded` (`rd.apply`), et le port doit écrire une marque plus récente que
    le report, pas rejouer l'ancienne (`PgPort.commit(force=True)`). Le verrou
    et le contrôle du gel courant restent ceux du port réel.
    """

    def __init__(self, port) -> None:
        self.port = port

    def latest_freeze(self, lot: int):
        return self.port.latest_freeze(lot)

    def previous_review(self, lot: int, freeze_id: int):
        reader = getattr(self.port, "previous_review", None)
        return reader(lot, freeze_id) if callable(reader) else {}

    def recorded(self, lot: int, freeze_id: int):
        return None

    def commit(self, lot: int, **kwargs) -> dict:
        return self.port.commit(lot, force=True, **kwargs)


class _FloorPort(_ForcedPort):
    """#3557 : le port d'une désignation complétée par un plancher d'avis.

    Les sièges déjà désignés pour ce gel sont **gardés** et ne reçoivent aucun
    second courrier ; seuls les sièges manquants sont sélectionnés et notifiés.
    La marque écrite les nomme tous, avec le compte requis `max(barème,
    plancher)`.

    Une attente (pas assez de familles indépendantes) qui ne pourvoit aucun
    siège n'écrit **aucune** marque : la désignation reste inchangée et
    l'attente est journalisée sous le verrou, une fois par `(gel, plancher)`.
    Une attente **partielle** (#3617) pourvoit les familles disponibles comme
    au gel (#3596) : la marque `waiting` nomme les sièges gardés et les
    nouveaux, seuls les nouveaux reçoivent leur demande, et la colonne garde
    tous les sièges (`_sync_reviewers` suit la marque effective). L'avis de
    capacité n'est pas envoyé : le plancher vient du pilote, l'attente est
    journalisée, et la reprise du même gel complète les sièges manquants.

    #9939 : la complétion peut aussi venir de l'exclusion d'une famille du
    lot, sans plancher ; `cause` nomme alors le vrai motif dans la marque et
    le journal, au lieu d'un « review floor 0 » trompeur. Le préfixe
    d'idempotence garde `floor`, qui reste la clé du geste.
    """

    def __init__(self, port, *, kept, examined=(), mark_id: int, floor: int,
                 cause: str = "", retire: bool = False) -> None:
        super().__init__(port)
        self.cause = str(cause or "").strip() or ("review floor %d" % int(floor))
        #: #9939 : une famille exclue du lot retire son siège de la marque
        #: effective. Même sans nouveau siège, une marque `waiting` est alors
        #: réécrite pour que la colonne et la relecture suivante ne portent
        #: plus le siège exclu.
        self.retire = bool(retire)
        self.kept = [{"name": str((seat or {}).get("name") or "").strip(),
                      "family": str((seat or {}).get("family") or "").strip()}
                     for seat in kept or ()
                     if str((seat or {}).get("name") or "").strip()]
        #: les sièges du gel **vivants au début de la passe** (la marque
        #: filtrée par la colonne) : si la colonne ne les porte plus, un retrait
        #: du pilote s'est produit pendant la passe et rien ne doit le
        #: réécrire (#3367). Un siège retiré avant la passe n'en fait pas
        #: partie : c'est un retrait acquis, pas un déplacement concurrent
        #: (B/P2 cx1).
        self.examined = {str(name or "").strip() for name in examined or ()
                         if str(name or "").strip()}
        self.mark_id = int(mark_id)
        self.floor = int(floor)
        #: les sièges ajoutés par cette complétion (trace rendue à l'appelant)
        self.added: list = []

    def commit(self, lot: int, **kwargs) -> dict:
        db = self.port.db
        freeze = dict(kwargs.get("freeze") or {})
        freeze_id = int(freeze.get("id") or 0)
        since = float(freeze.get("at_ts") or 0.0)
        rows = db.query("SELECT state, reviewers FROM work_items WHERE id = %s"
                        " FOR NO KEY UPDATE", (int(lot),))
        effective = _effective_mark(db, int(lot), freeze_id, since_ts=since)
        if effective is None or int(effective[0]) != self.mark_id:
            raise _SeatsMoved(
                "the designation of freeze #%s moved during the floor completion:"
                " nothing written" % (freeze.get("id"),))
        column = {str(name or "").strip()
                  for name in ((rows[0].get("reviewers") if rows else None) or ())}
        examined = self.examined or {seat["name"] for seat in self.kept}
        gone = sorted(examined - column)
        if gone:
            raise _SeatsMoved(
                "reviewer column changed during the floor completion (%s no longer"
                " designated): nothing written" % ", ".join(gone))
        state = str(rows[0].get("state") or "") if rows else ""
        prefix = _floor_prefix(int(lot), freeze_id, self.floor)
        names = {seat["name"] for seat in self.kept}
        new = [dict(row) for row in kwargs.get("reviewers") or ()
               if str((row or {}).get("name") or "").strip() not in names]
        if kwargs.get("state") == rd.WAITING and (new or self.retire):
            # #3617 : attente partielle, les familles disponibles sont pourvues
            # sans attendre le retour de la capacité manquante. #9939 : une
            # exclusion sans nouveau siège réécrit quand même la marque, pour
            # en retirer le siège de la famille exclue.
            kwargs["reviewers"] = self.kept + new
            kwargs["messages"] = [message for message in kwargs.get("messages") or ()
                                  if not (message or {}).get("capacity")]
            out = super().commit(lot, **kwargs)
            self.added = [str((row or {}).get("name") or "").strip() for row in new]
            out["completed"] = True
            out["added"] = list(self.added)
            if not storage.of(db).work.events_noted(prefix, since, ids=[int(lot)]):
                storage.of(db).work.note(
                    int(lot), state,
                    "%s %s partially completed the freeze #%s"
                    " designation: added %s; kept %s; %d missing: %s"
                    % (prefix, self.cause, freeze_id, ", ".join(self.added),
                       ", ".join(seat["name"] for seat in self.kept) or "none",
                       int(kwargs.get("missing") or 0),
                       str(kwargs.get("why") or "waiting")),
                    SENDER)
            return out
        if kwargs.get("state") == rd.WAITING:
            if not storage.of(db).work.events_noted(prefix, since, ids=[int(lot)]):
                storage.of(db).work.note(
                    int(lot), state,
                    "%s %s not covered at freeze #%s: %s; kept: %s"
                    % (prefix, self.cause, freeze_id,
                       str(kwargs.get("why") or "waiting"),
                       ", ".join(seat["name"] for seat in self.kept) or "none"),
                    SENDER)
            return {"state": rd.WAITING,
                    "required": int(kwargs.get("required") or 0),
                    "reviewers": [], "missing": int(kwargs.get("missing") or 0),
                    "why": str(kwargs.get("why") or ""), "freeze": freeze}
        kwargs["reviewers"] = self.kept + new
        why = str(kwargs.get("why") or "")
        kwargs["why"] = ("%s; %s completed at freeze #%s"
                         % (why, self.cause, freeze_id) if why
                         else "%s completed at freeze #%s"
                              % (self.cause, freeze_id))
        out = super().commit(lot, **kwargs)
        self.added = [str((row or {}).get("name") or "").strip() for row in new]
        out["completed"] = True
        out["added"] = list(self.added)
        if not storage.of(db).work.events_noted(prefix, since, ids=[int(lot)]):
            storage.of(db).work.note(
                int(lot), state,
                "%s %s completed the freeze #%s designation:"
                " added %s; kept %s"
                % (prefix, self.cause, freeze_id,
                   ", ".join(self.added) or "none",
                   ", ".join(seat["name"] for seat in self.kept) or "none"),
                SENDER)
        return out


def _wake_sleeping_reviewers(tx, item: Mapping, freeze: Mapping,
                             inputs: Inputs, *, excluded=()) -> Inputs:
    """#5129 : réveille les relecteurs désignés que le sommeil roadmap retient.

    Quand la sélection de ce gel manque une famille de la politique dont des
    relecteurs éligibles dorment du sommeil « feuille de route épuisée », la
    désignation voit la famille comme absente et le pilote doit la réveiller à
    la main (constat #4971). La sélection est donc rejouée **à blanc** sur le
    vivier tel qu'il serait si le sommeil n'était pas là ; les sièges qu'elle
    retient et que seul le sommeil écarte sont levés par
    `file_decoupage.wake_reviewer` (un par famille, la sélection choisit), et
    la levée est journalisée sur le lot de découpage. Le vivier est ensuite
    relu pour que la vraie sélection désigne le relecteur réveillé.

    Rien n'est levé quand la famille manque pour une autre raison qu'une pause
    du sommeil automatique : une pause humaine ou budgétaire reste, et la
    désignation attend comme avant. Une lecture impossible rend les entrées
    inchangées, jamais une levée au hasard.

    `excluded` (#3617/#3661) : les sièges que le pilote a retirés de la colonne
    de CE gel. Ils ne sont ni repris dans `previous`, ni rendus disponibles par
    la levée, ni réintroduits dans le vivier : le vivier de base reste
    `inputs.candidates`, déjà filtré par l'appelant, et seules les entrées des
    dormeurs y sont remplacées par leur version réveillée. Reconstruire tout le
    registre perdrait ce retrait et pourrait redésigner un siège retiré
    (B1 des avis cx3 et auditeur du 31/10 sur #5129).

    #5136 : la prévision reprend les sièges que la sélection réelle couvre déjà
    comme acquis (``automatic``) : elle ne classe donc que les sièges
    manquants, et un second relecteur d'une famille déjà pourvue ne peut plus
    passer devant celui de la famille absente. Chaque lecture et chaque levée
    est isolée dans un point de retour (``_guarded``) : une erreur SQL avalée
    par un ``except`` ne laisse pas la transaction avortée.
    """
    from . import file_decoupage as fd

    excluded = {str(name or "").strip() for name in excluded or ()} - {""}
    runner_liveness = getattr(inputs, "runner_liveness", None)
    policy = inputs.policy
    required = int(policy.required or 0)
    if required <= 0 or inputs.unknown_authors:
        return inputs
    if rd.unknown_families(inputs.authors):
        # L'indépendance ne peut pas être prouvée : réveiller une famille ne
        # changerait pas l'attente (elle vient de la provenance, pas de la
        # capacité).
        return inputs
    lot = int((item or {}).get("id") or 0)
    project = str((item or {}).get("app") or "").strip()
    families = {str(value or "").strip().lower()
                for value in (policy.families or ()) if str(value or "").strip()}
    excluded_families = {str(value or "").strip().lower()
                         for value in (getattr(inputs, "excluded_families", ()) or ())
                         if str(value or "").strip()}
    if not lot or not project or not families:
        return inputs
    # Les sièges déjà acquis de CE gel (une attente partielle les garde).
    previous: list = []
    try:
        # #5136 : une marque illisible ne doit pas avorter la transaction de
        # la reprise ; la lecture est isolée dans son point de retour.
        existing = _guarded(
            tx, lambda: pg.PgPort(tx).recorded(lot, int(freeze.get("id") or 0)),
            None)
    except Exception:  # noqa: BLE001 - marque illisible : rien n'est repris
        return inputs
    if existing is not None and existing.get("state") == rd.WAITING:
        previous = [dict(row) for row in existing.get("reviewers") or ()
                    if isinstance(row, Mapping)
                    and str((row or {}).get("name") or "").strip() not in excluded]
    try:
        listing, loads, closed, host_loads = _guarded(
            tx, lambda: (registry.overview(tx), _loads(tx),
                         alert_briefs.claims_closed_hosts(tx),
                         _host_loads(tx)),
            (None, None, None, None))
    except Exception:  # noqa: BLE001 - lecture impossible : aucune levée
        return inputs
    if listing is None:
        return inputs
    # Le vivier du gel, avec les seuls dormeurs que ce chemin peut lever : la
    # pause exacte du sommeil automatique de ce projet, dont la levée rendrait
    # l'agent disponible. Une autre cause (budget, compte, hôte perdu…) garde
    # le siège, même si le sommeil est aussi posé.
    sleeping: set[str] = set()
    awake_listing = []
    for row in listing or ():
        row = dict(row or {})
        name = str(row.get("name") or "").strip()
        clear = dict(row)
        if (name and name not in excluded and row.get("operator_paused")
                and str(row.get("operator_pause_by") or "") == fd.SLEEP_ACTOR
                and fd.project_of_sleep_reason(
                    str(row.get("operator_pause_reason") or "")) == project):
            clear["operator_paused"] = False
            clear["operator_pause_reason"] = ""
            clear["operator_pause_by"] = ""
            clear["operator_pause_for"] = ""
            clear["operator_pause_ts"] = None
            clear["operator_pause_until"] = None
            if rd.is_available(clear, closed_hosts=closed,
                               runner_liveness=runner_liveness):
                sleeping.add(name)
        awake_listing.append(clear)
    if not sleeping:
        return inputs
    pilot = str(inputs.notify or "").strip()
    try:
        # La sélection réelle : elle seule dit si le gel manque une famille.
        # Sans attente, le sommeil ne retire rien à ce gel et rien n'est levé.
        current = rd.select(
            required=required, authors=inputs.authors,
            candidates=inputs.candidates, families=families,
            already=list(inputs.manual_seats), fixers=inputs.correctors,
            advances=inputs.advances, automatic=previous,
            deltas=_input_deltas(inputs),
            global_families=getattr(inputs, "global_families", ()),
            excluded_families=excluded_families,
            unproductive=getattr(inputs, "unproductive", ()),
            provenance_exit=exit_applies(inputs))
        # La même sélection sur le vivier réveillé : elle nomme les sièges que
        # le sommeil retient, sans en réveiller plus que nécessaire. Le vivier
        # de base est celui du gel (retraits compris) ; on n'y remplace que
        # les entrées des dormeurs, jamais le registre entier.
        awake_candidates = _candidates(
            awake_listing, loads=loads, host_loads=host_loads,
            project=project, families=families,
            pilot=pilot, closed_hosts=closed,
            unproductive=getattr(inputs, "unproductive", ()),
            runner_liveness=runner_liveness)
        shadow_by_name = {str(candidate.name or "").strip(): candidate
                          for candidate in inputs.candidates or ()}
        # #7174 : un relecteur disponible de la même famille rend le dormeur
        # inutile. La désignation le choisit plutôt que de lever un sommeil
        # (constat #6961 : codex3 disponible alors que cx2 dormait). Les
        # familles des auteurs et correcteurs, et les sièges déjà acquis, ne
        # comptent pas : ils ne peuvent pas couvrir le siège manquant.
        forbidden_names = (rd.names_of(inputs.authors) | rd.names_of(inputs.correctors)
                           | {str((seat or {}).get("name") or "").strip()
                              for seat in inputs.manual_seats or ()})
        forbidden_families = (rd.families_of(inputs.authors)[1]
                              | rd.families_of(inputs.correctors)[1]
                              | excluded_families)
        available_families = {
            str(candidate.family or "").strip().lower()
            for candidate in inputs.candidates or ()
            if candidate.eligible(forbidden_names=forbidden_names,
                                  forbidden_families=forbidden_families,
                                  families=families)}
        for candidate in awake_candidates:
            key = str(candidate.name or "").strip()
            if key in sleeping and key in shadow_by_name:
                if str(candidate.family or "").strip().lower() in available_families:
                    continue
                shadow_by_name[key] = candidate
        shadow = list(shadow_by_name.values())
        # #5136 : la prévision reprend les sièges que la sélection réelle
        # couvre déjà (`current`) comme sièges acquis. Elle ne classe donc que
        # les sièges réellement manquants : un second relecteur d'une famille
        # déjà pourvue ne peut plus passer devant celui de la famille absente
        # et être levé pour rien.
        preview = rd.select(
            required=required, authors=inputs.authors, candidates=shadow,
            families=families, already=list(inputs.manual_seats),
            fixers=inputs.correctors, advances=inputs.advances,
            automatic=list(current.get("reviewers") or ()),
            deltas=_input_deltas(inputs),
            global_families=getattr(inputs, "global_families", ()),
            excluded_families=excluded_families,
            provenance_exit=exit_applies(inputs))
    except Exception:  # noqa: BLE001 - pas de prévision : comportement d'avant
        return inputs
    if current.get("state") != rd.WAITING:
        return inputs
    if preview.get("state") not in (rd.DESIGNATED, rd.WAITING):
        return inputs
    wanted = [str((row or {}).get("name") or "").strip()
              for row in preview.get("reviewers") or ()
              if str((row or {}).get("name") or "").strip() in sleeping]
    lifted: set[str] = set()
    for name in wanted:
        if name in lifted:
            continue
        family = next((str((seat or {}).get("family") or "").strip()
                       for seat in preview.get("reviewers") or ()
                       if str((seat or {}).get("name") or "").strip() == name), "")
        try:
            # #5136 : même point de retour que les lectures ; `RELEASE` sonde
            # une transaction avortée par une erreur SQL avalée par la levée.
            done = _guarded(
                tx, lambda name=name, family=family: fd.wake_reviewer(
                    tx, name, project, family=family, for_lot=lot, freeze=freeze),
                {})
        except Exception:  # noqa: BLE001 - la pause reste, le gel attend
            continue
        if done.get("lifted"):
            lifted.add(name)
    if not lifted:
        return inputs
    # Le vivier du gel, la pause levée : seules les entrées des relecteurs
    # réveillés passent de « indisponible » à « disponible ». Le reste du
    # vivier — retraits du pilote compris — est inchangé.
    fresh_by_name = {str(candidate.name or "").strip(): candidate
                     for candidate in inputs.candidates or ()}
    for candidate in awake_candidates:
        key = str(candidate.name or "").strip()
        if key in lifted and key in fresh_by_name:
            fresh_by_name[key] = candidate
    return dataclasses.replace(inputs, candidates=list(fresh_by_name.values()))


def risk_trace(inputs: Inputs) -> dict:
    """La trace du risque de ce gel pour la marque (#6661, M2 de #6650).

    Observation seule : la classe lue par la politique et d'où vient le compte
    requis (politique, baisse de canon, plancher du pilote), avec le commit et
    la source exacts. Rien ici ne change le compte ni les familles ; le port
    y ajoute le gel et la base qu'il écrit."""
    policy = inputs.policy
    lowering = getattr(policy, "canon_lowering", None) or {}
    return {"risk": str(policy.risk or ""),
            "required_from": {"policy": policy.policy_required,
                              "canon_lowering": int(lowering.get("floor") or 0),
                              "floor": int(policy.floor or 0)},
            # #10343 : une baisse mesurée, et non un doute (la porte ne la
            # lève jamais, `canon_lowering.designated_floor`)
            "canon_lowering_lowered": canon_lowering.lowered_of(lowering),
            "policy": {"ref": policy.ref, "commit": policy.commit,
                       "source": policy.source}}


class _TracedPort:
    """Vue du port qui joint la trace du risque à chaque marque écrite (#6661).

    Les ports enveloppés (`_ForcedPort`, `_FloorPort`, `_ReseatPort`) passent
    les arguments au port réel : la trace l'atteint sans changer `rd.apply`.

    #10413 (R4) : de même, la pointe de la cible au gel rejoint le gel écrit
    (`freeze["target_tip"]`), que le port garde dans la marque."""

    def __init__(self, port, trace: Mapping, *, target_tip: str = "") -> None:
        self.port = port
        self.trace = dict(trace)
        self.target_tip = str(target_tip or "").strip().lower()

    def latest_freeze(self, lot: int):
        return self.port.latest_freeze(lot)

    def previous_review(self, lot: int, freeze_id: int):
        reader = getattr(self.port, "previous_review", None)
        return reader(lot, freeze_id) if callable(reader) else {}

    def recorded(self, lot: int, freeze_id: int):
        return self.port.recorded(lot, freeze_id)

    def commit(self, lot: int, **kwargs) -> dict:
        freeze = kwargs.get("freeze")
        if self.target_tip and isinstance(freeze, Mapping):
            kwargs["freeze"] = dict(freeze, target_tip=self.target_tip)
        return self.port.commit(lot, risk_trace=self.trace, **kwargs)


def _selection(inputs: Inputs, port, *, force: bool = False,
               kept: Sequence[Mapping] = (), reported: Sequence[str] = ()) -> dict:
    """The `apply` call, shared by the hook and the recovery path.

    `kept` (#3367) : the seats a reassignment keeps (live, or verdict acquired
    on the frozen head). They count like the manual seats: only the missing
    seats are selected.

    `reported` (#4582) : les acteurs dont le verdict va être reporté sur la
    tête par le report (#2442), quand il ne couvre qu'une partie des sièges.
    Leur siège ne reçoit pas de nouvelle demande : l'avis est déjà sur la
    tête. `inputs.answered` écarte de même les avis déjà rendus sur elle.

    `inputs.answered_seats` (#10206) sont les sièges qu'un `ok` de la tête
    couvre déjà : la sélection les compte comme des sièges de ce gel et ne
    redemande jamais leur avis.

    `force` (#2487) rejoue une désignation **réelle** : les sièges couverts
    par un `ok` de la tête, report tardif compris, ne sont pas des sièges de
    cette sélection. Les compter ferait renvoyer la sélection reportée au lieu
    d'écrire une marque plus récente ; la sélection est donc refaite sans
    `answered_seats`. Le report reste compté par la porte : `force` ne
    supprime aucun verdict, il supersède la marque."""
    if force:
        port = _ForcedPort(port)
    port = _TracedPort(port, risk_trace(inputs),
                       target_tip=getattr(inputs, "target_tip", ""))
    held = _held_manual(inputs, reported)
    verdict_seats = (() if force
                     else list(getattr(inputs, "answered_seats", ()) or ()))
    return rd.apply(
        inputs.item, policy=inputs.policy.rules, paths=list(inputs.paths),
        port=port, freeze_sha=str(inputs.freeze.get("sha") or ""),
        authors=inputs.authors, candidates=inputs.candidates,
        risk=inputs.policy.risk, base=inputs.base, policy_ref=inputs.policy.ref,
        notify=inputs.notify, unknown_authors=inputs.unknown_authors,
        families=inputs.policy.families,
        already=list(inputs.manual_seats) + [dict(seat) for seat in kept or ()],
        fixers=inputs.correctors, held=held, doubts=inputs.doubts,
        answered=inputs.answered,
        verdict_seats=verdict_seats,
        required=inputs.policy.required, advances=inputs.advances,
        deltas=_input_deltas(inputs),
        global_families=getattr(inputs, "global_families", ()),
        production_floor=inputs.policy.production_floor,
        excluded_families=getattr(inputs, "excluded_families", ()),
        unproductive=getattr(inputs, "unproductive", ()),
        provenance_exit=exit_applies(inputs),
        own_families=getattr(inputs, "own_families", None))


def carried_plan(cfg, db, lot: int, sha: str, *,
                 repo: Optional[str] = None) -> Optional[dict]:
    """Le plan du report pour la tête qu'on s'apprête à geler, ou None (#2487).

    Lu **avant** le gel : `verdict_carry.would_carry` ne lit que les jalons et
    le dépôt, sans écrire. Un plan qui ne reporte pas la totalité des verdicts
    en attente (`refused`) ne fait pas s'abstenir la désignation : les sièges
    manquants doivent être désignés normalement. Il est rendu quand même, car
    ses entrées `carried` disent quels sièges n'ont pas à être relancés sur la
    nouvelle tête (#4582) ; l'appelant teste `refused` avant de s'abstenir.
    Une erreur de lecture ne fait jamais perdre le gel ni la désignation :
    None, le chemin normal.

    `repo` (#5481) : le dépôt fourni au gel (`--repo`). Sans lui, un hôte qui
    n'a pas le projet dans ses réglages radar rend `no-repository` alors que
    la tête vient d'être gelée depuis ce dépôt ; le report doit lire le même
    dépôt que le gel, pas seulement le clone radar.
    """
    text = str(sha or "").strip()
    if not text:
        return None
    from . import verdict_carry
    try:
        plan = verdict_carry.would_carry(cfg, db, int(lot), text, repo=repo)
    except Exception:  # noqa: BLE001 - aucune preuve : désignation normale
        return None
    if plan.get("result") != "would-carry":
        return None
    # #5481 : le plan est lu avant le report ; la marque qu'il fait écrire est
    # une provision, pas la preuve d'un report accompli.
    plan["provisional"] = True
    return plan


def _previous_freeze(db, lot: int, freeze_id: int) -> Optional[dict]:
    """Le gel qui précède `freeze_id` dans la frise du lot, ou None."""
    rows = storage.of(db).work.milestones(int(lot), pg.MILESTONES)
    earlier = [row for row in rows or ()
               if row.get("kind") == "frozen"
               and int(row.get("id") or 0) < int(freeze_id)]
    return plan_git.latest_freeze(earlier)


def _previous_designees(db, lot: int, freeze_id: int, current=None) -> list:
    """Les relecteurs désignés au gel précédent, voté ou non (#2487).

    Sur un gel réaligné, le report ne connaît que les verdicts rendus
    (`pending`) : un siège désigné au gel précédent dont le verdict n'est pas
    encore rendu doit rester dans la colonne, sinon `progress` ne l'attend plus
    et il n'est plus relancé (B/P1 de dev1). La marque **effective** du gel
    précédent seule fait foi, sélection ou report. `current` (la colonne avant
    le gel) écarte un siège que le pilote a retiré à la main.
    """
    prior = _previous_freeze(db, lot, freeze_id)
    if not prior:
        return []
    mark = _effective_mark(db, lot, int(prior["id"]),
                           since_ts=float(prior.get("at_ts") or 0.0))
    if not mark:
        return []
    kept = (None if current is None
            else {str(name or "").strip() for name in current or () if name})
    # #10283 : seuls les sièges **automatiques** de la marque. Les sièges
    # manuels y sont gardés à part (`manual`) et ne doivent jamais entrer dans
    # la marque d'un report, où `_manual`/`_sync_reviewers` les liraient comme
    # automatiques et les retireraient au gel frais suivant (B P1 auditeur).
    return [dict(reviewer) for reviewer in (mark[2].get("reviewers") or ())
            if str((reviewer or {}).get("name") or "").strip()
            and (kept is None
                 or str((reviewer or {}).get("name") or "").strip() in kept)]


def _carried_in_transaction(tx, item: Mapping, freeze: Mapping,
                            carried: Mapping) -> dict:
    """Garde les relecteurs reportés au gel, sans sélection ni courrier (#2487).

    Le report n'est pas encore écrit (il suit le COMMIT du gel) : la marque
    `review-designation-carried` dit dès le gel quels relecteurs sont gardés et
    la colonne `reviewers` les rend visibles à `progress` et à l'alerte. Les
    sièges du gel précédent qui n'ont pas encore voté restent désignés (B/P1 de
    dev1) : le report ne reporte que des verdicts, pas une attente. Le report
    lui-même, quand il aboutit, recopie les verdicts et retrouve la même marque
    (idempotente). Aucune exception attendue ici : un échec d'écriture annule le
    gel avec sa marque, comme la désignation.
    """
    from . import verdict_carry
    lot = int((item or {}).get("id") or 0)
    freeze = dict(freeze or {})
    freeze_id = int(freeze.get("id") or 0)
    effective = _effective_mark(tx, lot, freeze_id,
                                since_ts=float(freeze.get("at_ts") or 0.0))
    if effective is not None and effective[1] == "carried":
        return _carried_shape(effective[2])
    plan = dict(carried or {})
    plan.setdefault("detail", "verdicts carried: the reported reviewers are kept")
    note = verdict_carry.carried_mark_note(
        lot, freeze, plan,
        extra_reviewers=_previous_designees(tx, lot, freeze_id,
                                            (item or {}).get("reviewers")))
    storage.of(tx).work.note(lot, str((item or {}).get("state") or ""), note, SENDER)
    mark = verdict_carry.carried_mark_of(note) or {}
    out = _carried_shape(mark)
    names = [row.get("name") for row in out.get("reviewers") or ()]
    _sync_reviewers(
        tx, item, freeze, names,
        text="reviewers kept from carried verdicts at freeze #%d: %s (#2442/#2487)"
             % (freeze_id, ", ".join(str(name) for name in names)))
    return out


def _continued_seats(db, item: Mapping, inputs: "Inputs",
                     freeze: Mapping) -> list:
    """#8118 : les sièges du gel précédent, quand l'ensemble ne change pas.

    Un regel à relecteurs inchangés ne rejoue ni sélection ni désignation : les
    mêmes sièges restent, une seule demande de delta part par relecteur. Rend
    [] dès qu'un fait impose la désignation complète : sièges manuels, waiver,
    auteurs inconnus, doute, verdict déjà rendu sur la tête, correcteur parmi
    les sièges, famille qui a écrit la tête, famille retirée du canon, ou
    siège absent des candidats vivants. La comparaison porte sur les marques
    du **dernier gel effectif** (désignation, report ou continuation) : une
    chaîne de regels garde les mêmes sièges.
    """
    if inputs.manual or inputs.waiver or inputs.unknown_authors or inputs.doubts:
        return []
    required = int(inputs.policy.required)
    if required < 1:
        return []
    column = [str(name or "").strip() for name in (item or {}).get("reviewers") or ()]
    column = [name for name in column if name]
    if len(column) != required:
        return []
    context = pg.PgPort(db).previous_review(int(item["id"]), int(freeze.get("id") or 0))
    if not context.get("freeze"):
        return []
    prior = {str(row.get("name") or "").strip(): row
             for row in context.get("reviewers") or ()
             if str(row.get("name") or "").strip()}
    if set(prior) != set(column):
        return []
    answered = {str(name or "").strip() for name in inputs.answered or ()}
    if set(column) & answered:
        return []
    if set(column) & rd.names_of(inputs.correctors):
        return []
    # #2447/#8118 : la famille se relit sur les candidats **actuels**, pas sur
    # la désignation précédente. Un agent réenregistré sous une autre famille
    # change l'ensemble (et peut perdre l'indépendance ou le quorum) : la
    # continuation ne garde pas des sièges dont la preuve a changé.
    current = {str(getattr(row, "name", "") or "").strip(): row
               for row in inputs.candidates or ()
               if getattr(row, "available", True)}
    excluded = {str(value or "").strip().lower()
                for value in getattr(inputs, "excluded_families", ()) or ()
                if str(value or "").strip()}
    families = set()
    for name in column:
        row = current.get(name)
        if row is None:
            return []
        family = str(getattr(row, "family", "") or "").strip()
        if family.lower() != str(prior[name].get("family") or "").strip().lower():
            return []
        if family.lower() in excluded:
            # #9939 : l'ensemble des sièges change (une famille est exclue) :
            # la continuation ne garde pas un siège que le lot interdit.
            return []
        if family:
            families.add(family)
    if len(families) < required:
        return []
    allowed = {str(family or "").strip() for family in inputs.policy.families or ()}
    if allowed and not families <= allowed:
        return []
    authored = {str(row.get("family") or "").strip()
                for row in inputs.authors or () if isinstance(row, Mapping)}
    if families & authored:
        return []
    return [{"name": name,
             "family": str(getattr(current[name], "family", "") or "").strip()}
            for name in column]


def _continued_in_transaction(tx, item: Mapping, inputs: "Inputs",
                              freeze: Mapping, seats: Sequence[Mapping]) -> dict:
    """#8118 : un regel sans nouvelle désignation, avec une demande de delta.

    Aucune sélection, aucune marque `review-designation`, aucun second
    courrier système : une marque `review-designation-continued` dit le gel,
    les sièges gardés et les demandes réellement déposées ; chaque relecteur
    reçoit **une** demande qui nomme la nouvelle tête et le delta depuis son
    dernier verdict. Un rejeu relit la marque et ne remaille pas ; une demande
    qui couvre déjà cette tête n'est pas redéposée (#2495).
    """
    from . import mail

    lot = int((item or {}).get("id") or 0)
    freeze = dict(freeze or {})
    freeze_id = int(freeze.get("id") or 0)
    required = int(inputs.policy.required)
    prefix = pg.continued_mark_prefix(lot, freeze_id)
    since = float(freeze.get("at_ts") or 0.0)
    try:
        rows = storage.of(tx).work.events_noted(prefix, since, ids=[lot])
    except Exception:  # noqa: BLE001 - illisible : on redépose, jamais perdu
        rows = []
    if rows:
        try:
            mark = pg.continued_mark_of(str(rows[-1].get("note") or ""))
        except rd.DesignationError:
            mark = None
        if mark:
            return {"state": rd.DESIGNATED,
                    "required": int(mark.get("required") or required),
                    "reviewers": [dict(row) for row in mark.get("reviewers") or ()],
                    "missing": 0,
                    "freeze": dict(mark.get("freeze") or freeze),
                    "continued": True,
                    "why": str(mark.get("why") or "")}
    context = pg.PgPort(tx).previous_review(lot, freeze_id)
    sha = plan_git.full_commit_id(freeze.get("sha"))
    # #8118 : la continuation garde la base du delta lue à ce gel, avec la
    # même preuve structurée que la désignation (#6365) : la porte ne retombe
    # pas sur la ref `origin/<cible>` du clone qui lit, qui peut être en
    # retard. Sans base complète, aucune preuve n'est posée (lecture d'avant).
    base = plan_git.full_commit_id(inputs.base)
    migration = rd.sql_migration(inputs.paths)
    # #11489 : delta d'auteur vide (rebase mécanique prouvé sur la tête du gel
    # précédent) : un siège dont l'avis y était encore dû, ou bloqué, n'a rien
    # de neuf à lire ; aucun courrier. Un siège qui y avait rendu `ok` sans
    # report (`verdict_carry` l'a refusé) reçoit toujours sa demande : un
    # verdict sur la tête exacte reste dû.
    delta = getattr(inputs, "refreeze_delta", None) or {}
    prior_sha = str((context.get("freeze") or {}).get("sha") or "")
    mechanical = bool(delta.get("mechanical") and prior_sha
                      and rd._same_freeze(delta.get("prior"), prior_sha))
    reviewed = set(context.get("reviewed") or ())
    blocked = {str(row.get("actor") or "") for row in context.get("blocked") or ()}
    sent = []
    quiet = []
    for index, seat in enumerate(seats or ()):
        name = str((seat or {}).get("name") or "").strip()
        if not name:
            continue
        if mechanical and (name not in reviewed or name in blocked):
            quiet.append(name)
            continue
        try:
            held = mail.review_requests(tx, name, lot)
        except Exception:  # noqa: BLE001 - lecture prudente : on redépose
            held = []
        if rd.covering_request(held, lot=lot, reviewer=name, sha=sha):
            continue
        body = rd.reviewer_message(
            inputs.item, freeze=freeze, required=required, rank=index + 1,
            reviewer=seat, authors=inputs.authors, base=inputs.base,
            risk=inputs.policy.risk, policy_ref=inputs.policy.ref,
            eligible_families=len(seats or ()), correction=None,
            sql_migration=migration, previous_review=context, continued=True)
        mail.send(tx, SENDER, name, body, kind=rd.REQUEST_KIND,
                  work_item_id=str(lot),
                  payload={"review_designation": {
                      "lot": lot, "freeze": freeze_id, "sha": sha,
                      "required": required, "state": rd.DESIGNATED,
                      "reviewer": str((seat or {}).get("family") or "")}})
        sent.append({"to": name, "kind": rd.REQUEST_KIND})
    note = pg.continued_mark_note(
        lot, freeze, reviewers=seats, required=required, sent=sent,
        previous=context.get("freeze") or {},
        why=("reviewers unchanged at re-freeze: seats continued, one delta"
             " request each (#8118)"
             + ("; empty author delta (%s): no request to %s (#11489)"
                % (delta.get("detail") or "mechanical", ", ".join(quiet))
                if quiet else "")),
        authors=inputs.authors, policy_ref=inputs.policy.ref,
        base=base, unknown_authors=inputs.unknown_authors,
        canon_lowering=int((getattr(inputs.policy, "canon_lowering", None)
                            or {}).get("floor") or 0),
        canon_lowering_lowered=canon_lowering.lowered_of(
            getattr(inputs.policy, "canon_lowering", None)),
        # #10413 (R4) : la pointe figée au gel, sinon celle de ce passage
        target_tip=(pg.frozen_target_tip(tx, lot, freeze_id)
                    or getattr(inputs, "target_tip", "")))
    state = str((item or {}).get("state") or "")
    if base:
        storage.of(tx).work.record_designation_mark(
            lot, state, note, SENDER,
            pg.base_evidence(lot, freeze_id, sha, base))
    else:
        storage.of(tx).work.note(lot, state, note, SENDER)
    names = [str((seat or {}).get("name") or "").strip() for seat in seats or ()]
    _sync_reviewers(
        tx, item, freeze, names,
        text="reviewers continued at re-freeze #%d: %s (#8118)"
             % (freeze_id, ", ".join(name for name in names if name)))
    return {"state": rd.DESIGNATED, "required": required,
            "reviewers": [dict(seat) for seat in seats or ()], "missing": 0,
            "freeze": dict(freeze), "continued": True,
            "why": "reviewers unchanged at re-freeze: one delta request each"}


def _manual_outcome(db, item: Mapping, freeze: Mapping, manual: Sequence[str], *,
                    waiver: bool = False, unknown: str = "",
                    note: bool = True) -> dict:
    """The explicit manual no-op: keep the manual reviewers, add nobody (#2627).

    The note says why no automatic reviewer was added. The column is synced
    with an empty selection so a previous freeze's automatic names are retired
    while the manual names survive (`_sync_reviewers` keeps a name no mark
    carries, and now also a name the pilot re-designated after the mark that
    carried it, #3602) and a `-none` waiver is never overridden.

    `unknown` (#2637): the selection could not compute the coverage (prepare
    failed, or the policy is unavailable). The note no longer claims the manual
    reviewers cover the required reviews; it keeps them and says the coverage
    is unknown, with the reason. `note=False` lets the caller write the single
    unavailable note and its alert instead of duplicating it.
    """
    lot = int((item or {}).get("id") or 0)
    if waiver:
        text = ("automatic reviewer designation skipped at freeze %s: manual"
                " waiver (-none) is not overridden" % _freeze_label(freeze))
        why = "manual waiver (-none)"
    elif unknown:
        text = ("automatic reviewer designation skipped at freeze %s: manual"
                " reviewer(s) kept (%s); their coverage of the required"
                " review(s) is unknown because %s"
                % (_freeze_label(freeze), ", ".join(manual), unknown))
        why = "manual reviewer designation (coverage unknown)"
    else:
        text = ("automatic reviewer designation skipped at freeze %s: manual"
                " reviewer(s) already cover the required review(s) (%s); the"
                " manual designation remains the journaled exception"
                % (_freeze_label(freeze), ", ".join(manual)))
        # #3596: the retry queue reads this marker instead of re-reading the
        # policy for every manual seat; the freeze id keeps it bounded.
        text = "%s%d:%d: %s" % (MANUAL_PREFIX, lot,
                                int((freeze or {}).get("id") or 0), text)
        why = "manual reviewer designation"
    if note:
        storage.of(db).work.note(lot, str((item or {}).get("state") or ""), text, SENDER)
    _sync_reviewers(db, item, freeze, [])
    return {"state": "manual", "reviewers": [], "freeze": dict(freeze or {}),
            "why": why}


def _manual_unavailable(cfg, tx, item: Mapping, freeze: Mapping,
                        manual: Sequence[str], threads: list, why: str, *,
                        silent: bool = False) -> dict:
    """Keep the manual reviewers when the selection cannot compute coverage.

    #2637: with manual seats present, an unavailable policy or a `prepare`
    failure used to take `_manual_outcome`, which claimed the required reviews
    were covered and skipped `_note_unavailable` and its pilot alert. The manual
    seats are still kept and no automatic reviewer is added, but the waiting
    state and the alert are now explicit. A silent source (no canon configured)
    stays mail-free, and its manual note carries the unknown coverage reason.
    """
    if silent:
        return _manual_outcome(tx, item, freeze, manual, unknown=why)
    out = _manual_outcome(tx, item, freeze, manual, unknown=why, note=False)
    coverage = ("manual reviewer(s) kept (%s); their coverage of the required"
                " review(s) is unknown: %s" % (", ".join(manual), why))
    notify = _notify(cfg, tx, str((item or {}).get("app") or ""),
                     registry.overview(tx))
    _note_unavailable(tx, item, freeze, coverage, threads, notify)
    return out


def _excluded_names(inputs: Inputs) -> set[str]:
    """Les noms que la porte écarte sur la tête lue (#2812/#2888/#3836).

    La lecture de la désignation les a déjà calculés (`authors` +
    `correctors`) ; la notification des blocages levés les réutilise au lieu
    de refaire une lecture git dans la transaction du gel.
    """
    return {str(row.get("name") or "").strip().lower()
            for row in list(inputs.authors or ()) + list(inputs.correctors or ())
            if str(row.get("name") or "").strip()}


def _fresh_prepared(cfg, tx, item: Mapping, freeze: Mapping,
                    inputs: Inputs) -> Inputs | Unavailable:
    """Recolle la lecture préalable sur l'état pris sous le verrou (#3948).

    Les entrées viennent d'une lecture faite hors transaction : l'assignation,
    la cible, la frise des gels et le plancher d'avis ont pu bouger pendant ses
    ~140 s. Ils sont revérifiés ici, sous le verrou du lot ; un changement rend
    la préparation périmée et la désignation attend le rejeu de récupération
    (le gel, lui, reste écrit). Les gestes manuels (colonne `reviewers`,
    dispense `-none`) sont relus de la même façon. Le reste de la lecture
    (plage, politique, auteurs) est celui de la cible et de la frise vérifiées.
    """
    basis = dict(inputs.basis or {})
    if basis:
        lot = int(item.get("id") or 0)
        if str(item.get("assignee") or "") != str(basis.get("assignee") or ""):
            return Unavailable(
                "the reading is stale: the assignee changed during the "
                "pre-transaction reading; the designation is left to the "
                "recovery path")
        try:
            current_target = lot_class.default_base(cfg, item, inputs.repo) or ""
        except Exception:  # noqa: BLE001 - cible illisible : périmé par doute
            current_target = ""
        if str(current_target) != str(basis.get("target_declared") or ""):
            return Unavailable(
                "the reading is stale: the target changed during the "
                "pre-transaction reading (%s -> %s); the designation is left "
                "to the recovery path"
                % (basis.get("target_declared") or "?", current_target or "?"))
        expected = basis.get("latest_freeze")
        if expected is None:
            return Unavailable(
                "the reading cannot be validated: the prior freezes were "
                "unreadable when it was prepared; the designation is left to "
                "the recovery path")
        current = _latest_freeze_marker(
            tx, lot, before_id=int(freeze.get("id") or 0))
        if current is None:
            return Unavailable(
                "the reading cannot be validated: the prior freezes are "
                "unreadable under the lock; the designation is left to the "
                "recovery path")
        if list(current) != list(expected or []):
            return Unavailable(
                "the reading is stale: a freeze was written during the "
                "pre-transaction reading; the designation is left to the "
                "recovery path")
        # #3557 : un plancher posé pendant la lecture complète la désignation
        # de son côté ; la préparation, elle, a compté les avis avec l'ancien.
        # Seul un plancher qui dépasse le compte préparé manque des avis : un
        # plancher plus bas ne retire rien et laisse la lecture valable.
        floor = review_floor.apply({}, tx, lot, cfg=cfg)
        if floor.get("reviews_floor_unreadable"):
            return Unavailable(
                "the reading cannot be validated: the review floor is "
                "unreadable under the lock; the designation is left to the "
                "recovery path")
        if (not getattr(inputs, "base_equals_head", False)
                and (inputs.paths or floor.get("production_reviews_floor"))
                and int(floor.get("reviews_floor") or 0) > int(
                    inputs.policy.required)):
            return Unavailable(
                "the reading is stale: the review floor was raised during the "
                "pre-transaction reading (%s review(s) prepared, %s now "
                "required); the designation is left to the recovery path"
                % (int(inputs.policy.required),
                   int(floor.get("reviews_floor") or 0)))
        # #9939 : une exclusion ajoutée pendant la lecture préalable retire une
        # famille du vivier ; la sélection préparée pourrait l'avoir choisie.
        # Une exclusion **levée** ne retire rien à la sélection préparée
        # (elle peut seulement laisser une famille éligible de côté).
        try:
            excluded = frozenset(review_exclusion.families(tx, lot, cfg=cfg))
        except Exception as exc:  # noqa: BLE001 - lecture stricte sous verrou
            return Unavailable(
                "the reading cannot be validated: the review family exclusion "
                "is unreadable under the lock (%s: %s); the designation is left "
                "to the recovery path"
                % (type(exc).__name__, str(exc)[:200]))
        prepared_exclusions = frozenset(
            getattr(inputs, "excluded_families", ()) or ())
        if excluded - prepared_exclusions:
            return Unavailable(
                "the reading is stale: the lot's review family exclusion was "
                "extended during the pre-transaction reading; the designation "
                "is left to the recovery path")
        if excluded != prepared_exclusions:
            inputs = dataclasses.replace(inputs, excluded_families=excluded)
        # #10676 (N dev3) : la sortie de provenance est relue sous le verrou ;
        # une décision remplacée ou un geste posé pendant la lecture préalable
        # change la sélection du gel.
        fresh_exit = _provenance_exit(
            cfg, tx, lot, freeze, str(freeze.get("sha") or "").strip(),
            inputs.repo, inputs.authors, inputs.correctors,
            getattr(inputs, "global_families", ()))
        if exit_applies(inputs) != bool((fresh_exit or {}).get("applies")):
            inputs = dataclasses.replace(inputs, provenance_exit=fresh_exit)
    manual = _manual(tx, item)
    waiver = _effective_waiver(tx, item)
    # #4582 : un verdict a pu être rendu pendant la lecture préalable ; sous le
    # verrou, il est relu pour ne pas relancer un siège qui a déjà son avis.
    answered = _verdicts_on(tx, int(item.get("id") or 0),
                            str(freeze.get("sha") or ""))
    # #10206 : les sièges couverts par un `ok` sont relus avec la même lecture ;
    # un verdict rendu, reporté ou levé pendant la préparation change la
    # sélection préparée.
    listing = registry.overview(tx)
    # #10506 : la preuve de vie d'un exécuteur est relue sous le verrou : un
    # exécuteur éteint pendant la lecture Git ne reste ni candidat ni siège
    # manuel couvrant.
    runner_liveness = _runner_liveness(cfg, tx)
    candidates = _refresh_runner_candidates(inputs.candidates, listing,
                                            runner_liveness)
    manual_seats = _manual_seats(
        manual, listing, inputs.authors, inputs.policy.families,
        correctors=inputs.correctors,
        closed_hosts=alert_briefs.claims_closed_hosts(tx),
        unproductive=getattr(inputs, "unproductive", ()),
        answered=answered,
        commit_families=getattr(inputs, "commit_families", None),
        global_families=getattr(inputs, "global_families", ()),
        excluded_families=getattr(inputs, "excluded_families", ()),
        runner_liveness=runner_liveness)
    receipts_required = bool(getattr(inputs, "receipts_required", False))
    if not receipts_required and tuple(answered) != tuple(inputs.answered):
        # Un verdict est arrivé pendant la préparation : la classe n'avait pas
        # été lue (aucun verdict alors). Elle l'est ici, une fois, pour que la
        # preuve du nouveau venu soit celle de la porte.
        receipts_required = _exact_receipts_required(
            cfg, tx, int(item.get("id") or 0), str(freeze.get("sha") or ""),
            repo=inputs.repo)
    answered_seats = _answered_seats(
        tx, int(item.get("id") or 0), str(freeze.get("sha") or ""), listing,
        inputs.policy.families, receipts_required=receipts_required)
    return dataclasses.replace(
        inputs, item=dict(item), freeze=dict(freeze), manual=list(manual),
        waiver=bool(waiver), answered=answered,
        answered_seats=answered_seats, receipts_required=receipts_required,
        candidates=candidates, runner_liveness=runner_liveness,
        manual_seats=manual_seats)


def _unavailable_in_transaction(cfg, tx, item: Mapping, freeze: Mapping,
                                manual: Sequence[str], threads: list,
                                why: str, *, silent: bool = False) -> dict:
    """Journalise et notifie une désignation indisponible, sans écriture Git."""
    if manual:
        return _manual_unavailable(cfg, tx, item, freeze, manual, threads,
                                   why, silent=silent)
    if not silent:
        notify = _notify(cfg, tx, str(item.get("app") or ""),
                         registry.overview(tx))
        _note_unavailable(tx, item, freeze, why, threads, notify)
        _sync_reviewers(tx, item, freeze, [])
    return {"state": "unavailable", "reviewers": [], "freeze": dict(freeze),
            "why": why}


def _designate_in_transaction(cfg, tx, lot: int, *, milestone: Optional[Mapping],
                              threads: list, carried: Optional[Mapping] = None,
                              reading: Optional[dict] = None, target=None,
                              freezing: bool = False,
                              prepared: Optional[object] = None,
                              reported: Sequence[str] = ()) -> dict:
    """The `on_frozen` body: all writes stay in the freeze's transaction.

    `prepared` (#3948) est le résultat de `prepare_for_freeze`, lu **avant**
    l'ouverture de la transaction : `Inputs`, `Unavailable` ou
    `PrepareFailure`. Il évite de refaire dans la transaction les lectures Git
    des gels antérieurs, qui l'ont laissée inactive plus de 180 s et l'ont
    fait tuer par la garde. Absent (rejeu, appelant qui fournit son propre
    hook), la lecture se fait ici comme avant.

    `freezing` (#3742) : l'appel vient du jalon `frozen` lui-même, pas d'un
    rejeu de désignation. Après la lecture qui précède la sélection, le gel est
    refusé si les familles d'auteurs prouvés laissent moins de familles
    éligibles que d'avis requis (canon §2) ; l'exception annule le jalon avec
    la transaction. Un rejeu (`designate`) garde son comportement : il ne peut
    pas refuser un gel déjà écrit et se contente de journaliser l'attente.

    `carried` (#2487) : le plan du report quand il couvre la tête gelée ; la
    désignation s'abstient alors (marque reportée, relecteurs gardés, aucun
    courrier). Il est calculé avant le gel par `carried_plan` — la transaction
    ne fait aucune lecture réseau — et absent pour tout gel non réaligné.

    The manual reviewers already designated are **kept** (#2627). The automatic
    path completes them: it counts the manual seats that prove an independent
    family, then designates only the missing ones with the same selection and
    the same mail. It stays an explicit, journaled no-op only when the manual
    reviewers already cover the required reviews, or when a `-none` waiver is
    in force. Every expected data problem is journaled and notified, never
    raised: a freeze is a fact of the lot's timeline and must not be lost to a
    designation input. Seule exception (#3742) : une tête dont les familles
    d'auteurs prouvés rendent les avis requis impossibles est refusée avant
    toute écriture de désignation, avec les commits à renvoyer à l'assigné.

    The selection writes inside a **savepoint**: an exception while the mails,
    the mark or the reviewer column are being written rolls the attempt back
    (and truncates its deferred thread writes) before the explicit waiting
    note is written. No first mail survives without its mark, and a replay
    cannot mail the same reviewer twice (B3 of the Codex review cx2). A
    failure to write the waiting note itself propagates: the milestone and
    its designation are one fact.
    """
    item = work.get(tx, int(lot)) or {"id": int(lot), "state": "", "title": "", "app": ""}
    freeze = dict(milestone or {})
    freeze.setdefault("id", 0)
    freeze.setdefault("sha", "")
    manual = _manual(tx, item)
    if _effective_waiver(tx, item):
        return _manual_outcome(tx, item, freeze, manual, waiver=True)
    if carried:
        return _carried_in_transaction(tx, item, freeze, carried)
    if prepared is None:
        try:
            # no network read inside the freeze transaction (see the docstring)
            inputs = prepare(cfg, tx, int(lot), freeze=freeze, fetch=False,
                             target=target)
        except Exception as exc:  # noqa: BLE001 - recorded below, never guessed
            if manual:
                return _manual_unavailable(
                    cfg, tx, item, freeze, manual, threads,
                    "internal designation error: %s: %s"
                    % (type(exc).__name__, str(exc)[:240]))
            return _internal_failure(cfg, tx, item, freeze, threads, exc)
    elif isinstance(prepared, PrepareFailure):
        exc = prepared.error
        if manual:
            return _manual_unavailable(
                cfg, tx, item, freeze, manual, threads,
                "internal designation error: %s: %s"
                % (type(exc).__name__, str(exc)[:240]))
        return _internal_failure(cfg, tx, item, freeze, threads, exc)
    else:
        inputs = prepared
    if isinstance(inputs, Unavailable):
        return _unavailable_in_transaction(
            cfg, tx, item, freeze, manual, threads, inputs.why,
            silent=inputs.silent)
    if prepared is not None:
        # #3948 : la lecture est antérieure à la transaction ; l'état du lot
        # (assignation, cible, frise, colonne des relecteurs, dispense) est
        # revérifié sous le verrou. Une préparation périmée ne désigne pas.
        refreshed = _fresh_prepared(cfg, tx, item, freeze, inputs)
        if isinstance(refreshed, Unavailable):
            return _unavailable_in_transaction(
                cfg, tx, item, freeze, manual, threads, refreshed.why,
                silent=refreshed.silent)
        inputs = refreshed
        if inputs.unreadable:
            _note_unreadable(tx, int(lot), str(item.get("state") or ""),
                             list(inputs.unreadable))
    if freezing:
        # #11828 : un gel à plage vide (base == tête) est refusé avant toute
        # écriture de désignation ; l'exception annule le jalon. Le dépôt
        # lisible a déjà refusé au gel (#2786) ; ce contrôle couvre le hook
        # appelé directement et le chemin différé (#5481).
        if getattr(inputs, "base_equals_head", False):
            raise work.WorkError(
                _empty_range_refusal(int(lot), str(freeze.get("sha") or "")))
        # #3742 : refus du gel quand les familles d'auteurs prouvés
        # (correcteurs compris) laissent moins de familles éligibles que
        # d'avis requis. Avant toute écriture de désignation ; l'exception
        # annule le jalon et sa transaction. Un `-none` ou un report de
        # verdicts (#2487) sont sortis plus haut et gardent leur cours : un
        # report réutilise les avis d'une tête de contenu identique, dont les
        # auteurs ne peuvent pas avoir augmenté.
        from . import freeze_families

        freeze_families.enforce(inputs)
    # #3554 : la baisse du canon est un fait du gel, journalisée même quand la
    # couverture manuelle dispense de désigner.
    _note_canon_lowering(tx, item, freeze, inputs)
    if not carried:
        continued = _continued_seats(tx, item, inputs, freeze)
        if continued:
            # #8118 : relecteurs inchangés sur une nouvelle tête — ni sélection
            # ni nouvelle désignation, une seule demande de delta par siège.
            return _continued_in_transaction(tx, item, inputs, freeze, continued)
    if reading is not None:
        # #2812 : la même lecture que la désignation, réutilisée par la
        # notification des blocages levés (aucune lecture git redoublée).
        reading["excluded"] = _excluded_names(inputs)
    if _manual_covers(inputs) and not _held_manual(inputs, reported):
        return _manual_outcome(tx, item, freeze, inputs.manual)
    checkpoint = len(threads)
    _savepoint(tx)
    try:
        if inputs.policy.required == 0:
            out = {"state": rd.NONE, "required": 0, "reviewers": [],
                   "freeze": freeze, "why": _none_why(inputs)}
            _note_none(tx, item, freeze, out["why"])
            _sync_reviewers(tx, item, freeze, [])
            _waive_ownless_vehicle(tx, item, inputs)
        else:
            # #5129 : un gel arrivé après la mise en sommeil d'une famille ne
            # doit pas la déclarer manquante ; la désignation lève le mieux
            # classé de la famille et le désigne dans la même transaction.
            inputs = _wake_sleeping_reviewers(tx, item, freeze, inputs)
            out = _selection(inputs, pg.PgPort(tx, after_commit=threads),
                             reported=reported)
            if _manual_covers(inputs) and out.get("state") == "manual":
                # #4582 : les demandes nommaient déjà cette tête (ou le siège
                # est introuvable) : aucune marque, le journal de la
                # couverture manuelle reste l'issue du gel (comme #3596).
                out = _manual_outcome(tx, item, freeze, inputs.manual)
            if out.get("state") in (rd.DESIGNATED, rd.WAITING):
                # #3596 : une désignation partielle reste `waiting` et nomme
                # les sièges déjà pourvus ; la colonne les garde.
                _sync_reviewers(tx, item, freeze,
                                [r.get("name") for r in out.get("reviewers") or ()])
            else:
                _sync_reviewers(tx, item, freeze, [])
        _release(tx)
        return out
    except (rd.DesignationError, rd.StaleFreeze) as exc:
        try:
            _rollback(tx)
        except Exception:  # noqa: BLE001 - no rollback: the freeze must roll back
            raise exc
        del threads[checkpoint:]
        notify = _notify(cfg, tx, str(item.get("app") or ""), registry.overview(tx))
        _note_unavailable(tx, item, freeze, str(exc), threads, notify)
        _sync_reviewers(tx, item, freeze, [])
        return {"state": "unavailable", "reviewers": [], "freeze": freeze,
                "why": str(exc)}
    except Exception as exc:  # noqa: BLE001 - recorded after the savepoint rollback
        try:
            _rollback(tx)
        except Exception:  # noqa: BLE001 - no rollback: the freeze must roll back
            raise exc
        del threads[checkpoint:]
        return _internal_failure(cfg, tx, item, freeze, threads, exc)


#: journal prefix of the "your earlier block is superseded" notification
SUPERSEDED_PREFIX = "review-block-superseded:"


def _excluded_on_freeze(cfg, db, item: Mapping, freeze: Mapping, *,
                        fetch: bool = True) -> set[str]:
    """Les noms que la porte écarte sur cette tête gelée (#2812).

    Même lecture que la porte et la désignation (`review_authors.reading`) :
    les auteurs de la plage gelée, correcteurs de relecteur compris (ils sont
    auteurs de la tête, #2888). Le gel n'envoie donc pas l'invitation à un
    agent qui ne peut pas rendre un avis indépendant. Une lecture impossible
    rend l'ensemble vide : la notification garde son comportement historique et
    ne perd jamais un gel.

    #3836 : `fetch=False` quand la lecture tourne dans la transaction du gel —
    la notification ne doit pas y rapatrier un objet par le réseau.
    """
    sha = str((freeze or {}).get("sha") or "").strip().lower()
    if cfg is None or db is None or not sha:
        return set()
    try:
        item = dict(item or {})
        repo = _repository(db, cfg, item, sha, fetch=False)
        if not repo:
            return set()
        base = lot_class.default_base(cfg, item, repo)
        if not base:
            return set()
        _start, _paths, commits = _range(repo, base, sha)
        authors, _unknown, correctors = review_authors.reading(
            db, item, dict(freeze or {}), commits, repo, families=(),
            base=base, head=sha, target=_target_tip(repo, base, fetch=fetch),
            fetch=fetch,
            admitted_heads=review_authors.stacked_parent_heads(
                db, item, repo, sha))
    except Exception:  # noqa: BLE001 - plage illisible : comportement historique
        return set()
    return {str(row.get("name") or "").strip().lower()
            for row in list(authors or ()) + list(correctors or ())
            if str(row.get("name") or "").strip()}


def _superseded_candidates(db, item: Mapping, freeze: Mapping,
                           outcome: Mapping) -> tuple:
    """`(lot, gel, sha, candidats)` de la notification #2681, sans lecture Git.

    Un candidat est le dernier verdict d'un acteur qui a bloqué une **autre**
    tête et que la désignation du gel ne prévient pas déjà. La lecture est
    purement base de données : l'appelant décide quand la preuve d'exclusion
    (Git) est nécessaire, et ne la lance jamais sous le verrou du gel (#3948
    B cx3)."""
    lot = int((item or {}).get("id") or 0)
    freeze_id = int((freeze or {}).get("id") or 0)
    sha = str((freeze or {}).get("sha") or "").strip().lower()
    state = str((outcome or {}).get("state") or "")
    if not lot or not freeze_id or not sha or state in ("unavailable", "stale"):
        return lot, freeze_id, sha, []
    rows = storage.of(db).work.milestones(lot, None)
    latest: dict = {}
    for row in rows or ():
        if row.get("kind") != "verdict":
            continue
        actor = str(row.get("actor") or "").strip()
        if not actor:
            continue
        key = actor.lower()
        order = (float(row.get("at_ts") or 0.0), int(row.get("id") or 0))
        if key not in latest or order > latest[key][0]:
            latest[key] = (order, row)
    designated = {str(row.get("name") or "").strip().lower()
                  for row in (outcome or {}).get("reviewers") or ()}
    designated.update(str(name or "").strip().lower()
                      for name in (outcome or {}).get("manual") or ())
    author = str((item or {}).get("assignee") or "").strip().lower()
    candidates = []
    for key, (_order, row) in sorted(latest.items()):
        if (row.get("verdict") or "") != "blocked" or key == author:
            continue
        mark_sha = str(row.get("sha") or "").strip().lower()
        current = bool(mark_sha) and (mark_sha == sha
                                      or (len(mark_sha) >= 7 and sha.startswith(mark_sha)))
        if current or key in designated:
            # un blocage sur la tête gelée reste en vigueur ; une désignation
            # du gel envoie déjà son propre courrier au relecteur
            continue
        candidates.append((key, row, mark_sha))
    return lot, freeze_id, sha, candidates


def _notify_superseded_blocks(db, item: Mapping, freeze: Mapping, outcome: Mapping,
                              threads: Optional[list], *, cfg=None,
                              excluded: set[str] | None = None,
                              fetch: bool = True) -> None:
    """Notifie le relecteur dont le blocage portait sur une tête antérieure.

    #2681 : la porte ne lit que les verdicts de la tête gelée ; un blocage
    posé sur une tête antérieure ne bloque plus, et un `ok` indépendant sur la
    nouvelle tête suffit. Le relecteur qui a bloqué doit le savoir : un
    `notify` par (lot, gel, relecteur), jamais un doublon, et pas de courrier
    quand sa désignation du gel le prévient déjà. Une lecture impossible ne
    perd jamais un gel : la notification est au mieux.

    #2812 : on n'invite pas un agent que la porte écarte sur cette tête — un
    auteur de la plage gelée, y compris un relecteur dont la correction est un
    commit de la tête (#2888). `excluded` est la lecture déjà faite par la
    désignation ; à défaut (`None`), elle est refaite ici, et son échec laisse
    le courrier historique.

    `fetch=False` (#3836) interdit le rapatriement par la forge : la
    notification tourne dans la transaction du gel et ne doit jamais y attendre
    le réseau. `threads=None` écrit le courrier dans la transaction courante
    (chemin différé après commit, #3948) ; une liste le diffère à son tour.

    #8127 : le courrier n'appelle aucun geste (« si vous voulez re-relire »),
    donc il est déposé en `info` : lu au tour suivant, sans réveil. Le réveil
    d'un siège dû reste celui de la demande de désignation, qui couvre déjà le
    relecteur redésigné sur la nouvelle tête."""
    lot, freeze_id, sha, candidates = _superseded_candidates(
        db, item, freeze, outcome)
    if not candidates:
        return
    if excluded is None:
        excluded = _excluded_on_freeze(cfg, db, item, freeze, fetch=fetch)
    for key, row, mark_sha in candidates:
        if key in excluded:
            # #2812/#2888 : auteur de la tête ou correcteur de relecteur, son
            # avis ne compterait pas sur cette tête ; ne pas l'inviter.
            continue
        prefix = "%s%d:%d:%s:" % (SUPERSEDED_PREFIX, lot, freeze_id, key)
        if storage.of(db).work.events_noted(prefix, 0.0, ids=[lot]):
            continue
        actor = str(row.get("actor") or "").strip()
        body = "\n".join([
            "Blocage levé par une tête plus récente (canon §2, #2681).",
            "",
            "Lot: #%s" % lot,
            "- Votre dernier verdict sur une tête antérieure (%s) était BLOQUANT." % mark_sha[:12],
            "- La tête gelée courante est %s : la porte ne lit que les verdicts de" % sha[:12],
            "  cette tête. Un `ok` indépendant sur elle suffit ; votre blocage antérieur",
            "  ne la refuse pas.",
            "",
            "Si vous voulez re-relire cette tête :",
            "  ameesh work milestone %d verdict ok|blocked --sha %s --actor %s"
            % (lot, sha, actor),
        ])
        storage.of(db).work.note(
            lot, str((item or {}).get("state") or ""), prefix + sha,
            SENDER)
        from . import mail
        mail.send(db, SENDER, actor, body, work_item_id=str(lot),
                  payload={"review_block_superseded": {
                      "lot": lot, "freeze": freeze_id, "sha": sha,
                      "blocked_sha": mark_sha},
                      # #8127 : aucune action attendue de ce courrier ; sans
                      # `info`, il ouvrait un tour pour rien (R1 de #6002).
                      "info": True},
                  after_commit=threads)


def _deferred_superseded(cfg, lot: int, freeze: Mapping, result: Mapping):
    """La notification #2681 rejouée **après** le COMMIT du gel (#3948 B cx3).

    Les chemins `carried` et `waiver` de `_designate_in_transaction` sortent
    avant de renseigner la lecture d'exclusion. La notification ne doit pas
    refaire `_excluded_on_freeze` sous le verrou du gel : un lot réaligné à
    nombreux gels y relancerait `_carried_from_previous` plus de deux minutes,
    le défaut que ce lot corrige. La preuve d'exclusion est donc lue après
    commit (autocommit, aucun verrou tenu), puis la note et le courrier
    s'écrivent ensemble dans une transaction courte.
    """
    def notify(db_cfg, db):
        try:
            item = work.get(db, int(lot)) or {"id": int(lot)}
            candidates = _superseded_candidates(db, item, freeze, result)[3]
            if not candidates:
                return
            excluded = _excluded_on_freeze(cfg, db, item, freeze, fetch=False)
            with db.transaction() as tx:
                _notify_superseded_blocks(tx, item, freeze, result, None,
                                          cfg=cfg, excluded=excluded,
                                          fetch=False)
        except Exception:  # noqa: BLE001 - notification au mieux, gel gardé
            pass
    return notify


def designate_in_transaction(cfg, tx, lot: int, *, milestone: Optional[Mapping],
                             threads: list, carried: Optional[Mapping] = None,
                             target=None, freezing: bool = False,
                             prepared: Optional[object] = None,
                             reported: Sequence[str] = ()) -> dict:
    """The `on_frozen` body, plus the superseded-block notification (#2681).

    The notification is best-effort: it runs after the designation writes, and
    an error there never loses the freeze or its designation. The gate rule
    (only the frozen head's verdicts) is unchanged; this only tells a reviewer
    whose earlier block no longer blocks the new head. `freezing` (#3742) is
    passed to the body: from the `frozen` milestone, a head its author families
    make unreviewable raises before any designation write and rolls the
    milestone back; a replay of an existing freeze leaves it False.
    `prepared` (#3948) is the pre-transaction reading, handed to the body
    unchanged so no Git reading runs under the freeze's lock. Quand le corps
    sort par un chemin sans lecture préparée (`carried`, `waiver`), la
    notification #2681 est différée après le COMMIT : `_excluded_on_freeze`
    relit les gels antérieurs et ne doit jamais tourner sous le verrou du gel
    (#3948 B cx3)."""
    reading: dict = {}
    result = _designate_in_transaction(cfg, tx, lot, milestone=milestone,
                                       threads=threads, carried=carried,
                                       reading=reading, target=target,
                                       freezing=freezing, prepared=prepared,
                                       reported=reported)
    if (reading.get("excluded") is None
            and not result.get("continued")
            and str(result.get("state") or "") not in ("unavailable", "stale")):
        # #3948 B cx3 : pas de lecture préparée sur ces chemins ; la
        # notification est au mieux et se rejoue hors transaction.
        threads.append(_deferred_superseded(cfg, int(lot),
                                            dict(milestone or {}),
                                            dict(result)))
        return result
    try:
        item = work.get(tx, int(lot)) or {"id": int(lot)}
        _notify_superseded_blocks(tx, item, milestone or {}, result, threads,
                                  cfg=cfg, excluded=reading.get("excluded"),
                                  fetch=False)
    except Exception:  # noqa: BLE001 - une notification ne perd pas un gel
        pass
    return result


def hook(cfg, outcome: Optional[dict] = None, *, carried: Optional[Mapping] = None,
         target=None, prepared: Optional[object] = None,
         reported: Sequence[str] = ()):
    """The callback installed on the CLI's `frozen` milestone.

    `outcome`, when given, receives the designation shape for the command's
    message; the callback itself has no other return channel. `carried` is the
    read-only plan of the verdict carry when it covers the head being frozen
    (#2487): the callback then keeps the reported reviewers and mails nobody.
    `target` (#3250) is prepared before opening the transaction; without it a
    branch target defers to recovery instead of trusting the clone's old ref.
    `prepared` (#3948) is the machine reading prepared before the transaction;
    the hook only writes under the lock."""
    def on_frozen(tx, milestone, threads):
        result = designate_in_transaction(cfg, tx, int(milestone["work_item_id"]),
                                          milestone=milestone, threads=threads,
                                          carried=carried, target=target,
                                          freezing=True, prepared=prepared,
                                          reported=reported)
        if outcome is not None:
            outcome.clear()
            outcome.update(result)
        return result
    return on_frozen


def freeze_check_hook(cfg, outcome: Optional[dict] = None, *,
                      prepared=None):
    """Le callback du gel différé (#5481) : contrôle des familles seulement.

    La désignation est repoussée après le report, mais le refus #3742 (une
    tête dont les familles d'auteurs rendent les avis requis impossibles)
    reste un fait du **gel** : il doit annuler le jalon, pas le laisser écrit
    sans relecteur. Ce hook ne sélectionne personne, n'écrit aucun courrier :
    il exécute la même lecture préparée que le hook normal et laisse le refus
    remonter. `outcome` reçoit `deferred=True`.
    """
    def on_frozen(tx, milestone, threads):
        from . import freeze_families
        lot = int(milestone["work_item_id"])
        if isinstance(prepared, Inputs) and getattr(
                prepared, "base_equals_head", False):
            raise work.WorkError(
                _empty_range_refusal(lot, str(milestone.get("sha") or "")))
        fresh = None
        if isinstance(prepared, Inputs):
            item = work.get(tx, lot) or {"id": lot}
            fresh = _fresh_prepared(cfg, tx, item, milestone, prepared)
        if isinstance(fresh, Inputs):
            if getattr(fresh, "base_equals_head", False):
                raise work.WorkError(
                    _empty_range_refusal(lot, str(milestone.get("sha") or "")))
            freeze_families.enforce(fresh)
        storage.of(tx).work.note(
            lot, str((work.get(tx, lot) or {}).get("state") or ""),
            "%s%d:%d: %s" % (DEFERRED_PREFIX, lot, int(milestone.get("id") or 0),
                             json.dumps({"sha": str(milestone.get("sha") or ""),
                                         "why": "report evaluated before designation"},
                                        ensure_ascii=False)),
            SENDER)
        if outcome is not None:
            outcome.clear()
            outcome.update({"state": "deferred", "deferred": True,
                            "reviewers": [],
                            "freeze": {"id": int(milestone.get("id") or 0),
                                       "sha": str(milestone.get("sha") or "")}})
        return {}
    return on_frozen


def same_head_hook(outcome: Optional[dict] = None, *, previous=None):
    """Le callback d'un regel de la **même tête** (#5481).

    Un regel qui nomme exactement le SHA déjà gelé ne redésigne pas : les avis
    acquis portent sur ce SHA, et une nouvelle sélection enverrait des demandes
    de relecture pour un contenu identique (constat nexlink #5434). Le callback
    réutilise le chemin du report (#2487) : marque `review-designation-carried`,
    relecteurs gardés, aucun courrier. `previous` est le gel précédent, pour la
    trace.
    """
    def on_frozen(tx, milestone, threads):
        lot = int(milestone["work_item_id"])
        item = work.get(tx, lot) or {"id": lot}
        # #5481 (B de la revue) : la comparaison lue avant le gel n'est pas
        # une preuve sous le verrou. Un autre gel a pu changer la tête
        # entre-temps ; garder les sièges de cette autre tête serait une
        # désignation sans sélection ni contrôle des familles.
        current = _previous_freeze(tx, lot, int(milestone.get("id") or 0))
        if (not current
                or not plan_git.same_commit(current.get("sha"),
                                            milestone.get("sha"))):
            raise work.WorkError(
                "freeze refused: the frozen head changed while freezing "
                "(another freeze was written); retry the freeze")
        plan = same_head_plan(tx, lot, str(milestone.get("sha") or ""),
                              previous=previous)
        if _effective_waiver(tx, item):
            result = {"state": rd.NONE, "required": 0, "reviewers": [],
                      "freeze": dict(milestone or {}),
                      "why": "same head re-freeze (#5481): manual waiver kept"}
        elif not (plan.get("carried") or (item.get("reviewers") or ())):
            result = {"state": rd.NONE, "required": 0, "reviewers": [],
                      "freeze": dict(milestone or {}),
                      "why": "same head re-freeze (#5481): no reviewer due"}
        else:
            result = _carried_in_transaction(tx, item, milestone, plan)
        result["same_head"] = True
        if outcome is not None:
            outcome.clear()
            outcome.update(result)
        return result
    return on_frozen


def same_head_plan(db, lot: int, sha: str, *, previous=None) -> dict:
    """Le plan du report pour un regel de la même tête (#5481).

    Les verdicts rendus sur ce SHA sont repris tels quels (`from` = la même
    tête) ; le chemin `_carried_in_transaction` garde ensuite les relecteurs
    du gel précédent et n'envoie aucun courrier. Le plan n'est pas un report
    de contenu : il ne recopie pas les jalons, il les nomme.
    """
    frozen = str(sha or "").strip().lower()
    latest: dict = {}
    for mark in storage.of(db).work.milestones(int(lot), None) or ():
        if (mark.get("kind") != "verdict"
                or not plan_git.same_commit(mark.get("sha"), frozen)):
            continue
        key = str(mark.get("actor") or "").strip().lower() or "?"
        order = (float(mark.get("at_ts") or 0.0), int(mark.get("id") or 0))
        if key not in latest or order > latest[key][0]:
            latest[key] = (order, mark)
    carried = [{"actor": str(mark.get("actor") or ""),
                "verdict": str(mark.get("verdict") or "ok"),
                "from": frozen}
               for _order, mark in sorted(latest.values(), key=lambda entry: entry[0])]
    prior_id = int((previous or {}).get("id") or 0)
    return {"carried": carried,
            "detail": ("same head re-freeze (#5481): head already freeze #%d; "
                       "acquired verdicts kept" % prior_id)}


# --------------------------------------------------------------------------
# recovery and read view
# --------------------------------------------------------------------------

def _threads() -> list:
    return []


def _drain(db, threads: list) -> None:
    for record in threads:
        record(db.cfg, db)


def _stale(freeze: Mapping, why: str = "") -> dict:
    """A recovery of a freeze that is no longer the latest: nothing written."""
    default = ("freeze #%s is no longer the latest: nothing written"
               % (dict(freeze or {}).get("id"),))
    return {"state": "stale", "reviewers": [], "freeze": dict(freeze or {}),
            "why": str(why or default)}


def _designate_impl(cfg, db, lot: int, *, freeze: Optional[Mapping] = None,
                    force: bool = False, refresh_policy: bool = False,
                    expected_mark: Optional[int] = None, released=()) -> dict:
    """Replays the latest freeze outside the hook (recovery, CLI).

    The selection's mark, its mails and the reviewer column are written in ONE
    transaction, under the lot row lock that `add_milestone` also takes: a new
    freeze cannot slip between the designation and its column, and a replay of
    an old freeze writes nothing at all (B/P1 of the Codex review cx2). A
    policy/evidence problem is journaled in its own transaction; a selection
    refusal is returned, never raised to the caller.

    `refresh_policy` (#7624) rechecks a final designation against the current
    audited canon, completing missing seats without resending acquired requests.

    `force` (#2487) : rejoue la désignation réelle même quand un plan de report
    couvrait la tête (le report a refusé après le gel : les sièges manquants
    doivent être désignés). Sans lui, une désignation reportée déjà écrite est
    rendue telle quelle, et un plan de report encore valable garde les
    relecteurs reportés sans courrier. `expected_mark` (#8008) borne `force`
    à la marque que l'appelant a lue : si une autre marque est devenue
    effective (report accompli sur un autre hôte), le rejeu redevient simple.

    `released` (#9939) : les familles dont l'exclusion vient d'être levée par
    le pilote. Leurs sièges absents de la colonne ne sont pas lus comme des
    retraits manuels : la reprise peut les redésigner si le gel en manque.

    #10336 : sur un gel écrit sans hook (`defer_designation`, CLI #5481), la
    reprise applique la même reconduction que le hook quand les sièges du gel
    précédent restent valides : marque `continued`, une demande de delta par
    siège, jamais une nouvelle sélection. Un report partiel refusé (`reported`)
    garde le chemin de la sélection, qui écarte les verdicts reportés.

    #3557 : quand le plancher d'avis du lot dépasse le compte enregistré pour
    le dernier gel, la désignation de ce gel est **complétée** — les sièges
    déjà désignés sont gardés, les manquants sont choisis par la même sélection
    déterministe et notifiés, et une marque plus récente porte le nouveau
    compte. `work reviewers --apply` et `work reviewer --floor` passent ici.
    Une attente (pas assez de familles) ne retire aucun siège : la marque et la
    colonne restent la désignation valide, l'attente est journalisée. Une
    attente partielle (#3617) pourvoit déjà les familles disponibles : une
    marque `waiting` nomme les sièges gardés et les nouveaux.
    """
    item = work.get(db, int(lot)) or {"id": int(lot), "state": "", "title": "",
                                      "app": ""}
    if freeze is None:
        rows = storage.of(db).work.milestones(int(lot), pg.MILESTONES)
        row = plan_git.latest_freeze(rows)
        if row is None:
            return {"state": "unfrozen", "reviewers": [], "freeze": None,
                    "why": "lot #%d is not frozen" % int(lot)}
        freeze = {"id": int(row["id"]), "sha": str(row.get("sha") or "").strip(),
                  "at_ts": row.get("at_ts"), "actor": row.get("actor") or ""}
    freeze = dict(freeze)
    # #2786: validate the freeze BEFORE any read that resolves it — including
    # the carry plan and the effective-mark replay. A `HEAD` or a branch is
    # never resolved in this clone, and nothing is written for it.
    frozen_sha = str(freeze.get("sha") or "").strip().lower()
    if not _SHA_TEXT.fullmatch(frozen_sha):
        return {"state": "unavailable", "reviewers": [], "freeze": freeze,
                "why": ("freeze #%s names %r, not a full commit id: the designation "
                        "never resolves a ref in its own clone, nothing written"
                        % (freeze.get("id"), str(freeze.get("sha") or "")))}
    manual = _manual(db, item)
    if _effective_waiver(db, item):
        return {"state": "manual", "reviewers": [], "freeze": freeze,
                "why": "manual waiver (-none)"}
    if force and _force_superseded(db, int(lot), freeze, expected_mark):
        # #8008 : the carry landed since the caller decided to force; the
        # selection lock rechecks it for a carry that lands during `prepare`.
        force = False
    # #3557 : un plancher posé après le gel relève le besoin ; la désignation
    # enregistrée doit être **complétée** pour ce même gel, pas rejouée telle
    # quelle. #3592 : un journal illisible n'est pas un plancher nul — une
    # marque enregistrée n'est pas rendue comme si un plancher de 0 la
    # couvrait ; la complétion rapporte l'échec et n'écrit rien (marque et
    # colonne restent la désignation valide du gel).
    floor_error = ""
    try:
        floor = _floor_of(db, int(lot), cfg)
    except Exception as exc:  # noqa: BLE001 - fail closed, never guess 0
        floor_error = "%s: %s" % (type(exc).__name__, str(exc)[:200])
        floor = 0
    if floor_error and force:
        return {"state": "unavailable", "reviewers": [], "freeze": freeze,
                "why": ("review floor unreadable: %s; the designation of "
                        "freeze #%s is left untouched"
                        % (floor_error, freeze.get("id")))}
    # #9939 : la déclaration du lot retire des familles du vivier. Elle est
    # lue ici pour que `_mark_covers` refuse un siège devenu exclu et que la
    # complétion le retire ; une lecture impossible ne désigne personne.
    try:
        excluded = _exclusions_of(db, int(lot), cfg)
    except Exception as exc:  # noqa: BLE001 - lecture stricte, jamais 0 supposé
        return {"state": "unavailable", "reviewers": [], "freeze": freeze,
                "why": ("review family exclusion unreadable: %s: %s; the "
                        "designation of freeze #%s is left untouched"
                        % (type(exc).__name__, str(exc)[:200], freeze.get("id")))}
    # the live reviewer column, the same reading `_kept_seats` and the port
    # use: a seat the pilot removed is not part of the designation any more
    live = _live_column(item)
    completion = None
    waiting = False
    effective = None
    reported: list = []
    if not force:
        effective = _effective_mark(db, int(lot), int(freeze.get("id") or 0),
                                    since_ts=float(freeze.get("at_ts") or 0.0))
        waiting = (effective is not None and effective[1] != "carried"
                   and effective[2].get("state") == rd.WAITING)
        if effective is not None:
            # #2487 : la dernière marque du gel fait foi, sélection ou report.
            # Une sélection `waiting` est retentée : la capacité peut être
            # revenue, et la même marque devient `designated`.
            if floor_error:
                # #3592 : ne pas rendre la marque ; `prepare` relit le
                # plancher et échoue fermé, la branche « complétion » rend
                # `unavailable` sans écrire.
                shape = (_carried_shape(effective[2])
                         if effective[1] == "carried" else dict(effective[2]))
                completion = {"mark_id": int(effective[0]), "shape": shape}
            elif effective[1] == "carried":
                carried = _carried_shape(effective[2])
                if not refresh_policy and _mark_covers(carried, floor, column=live,
                                                       excluded=excluded):
                    return carried
                completion = {"mark_id": int(effective[0]), "shape": carried}
            elif effective[2].get("state") == rd.DESIGNATED:
                existing = dict(effective[2])
                if not refresh_policy and _mark_covers(existing, floor, column=live,
                                                       excluded=excluded):
                    return existing
                # #3557 : le plancher dépasse le compte enregistré. Les sièges
                # de la marque sont gardés ; seuls les manquants seront choisis
                # par la même sélection déterministe (famille opposée, charge,
                # disponibilité) et notifiés.
                completion = {"mark_id": int(effective[0]), "shape": existing}
        if completion is None and not floor_error:
            plan = carried_plan(cfg, db, int(lot), str(freeze.get("sha") or ""))
            # #4582 : un plan partiel ne couvre pas la tête — la désignation
            # réelle doit tourner — mais ses verdicts reportés ne sont pas
            # relancés sur elle.
            reported = [str((entry or {}).get("actor") or "").strip()
                        for entry in (plan or {}).get("carried") or ()
                        if str((entry or {}).get("actor") or "").strip()]
            if plan and not plan.get("refused"):
                with db.transaction() as tx:
                    if not _lock_current_freeze(tx, int(lot), freeze):
                        return _stale(freeze)
                    return _carried_in_transaction(tx, item, freeze, plan)
    threads = _threads()
    checkpoint = len(threads)
    try:
        inputs = prepare(cfg, db, int(lot), freeze=freeze)
        if isinstance(inputs, Unavailable):
            if completion is not None:
                # #3557 : une complétion qui ne peut pas lire ses entrées ne
                # touche à rien. La marque et la colonne restent la
                # désignation valide du gel ; le plancher reste posé et un
                # `--apply` ultérieur réessaiera.
                return {"state": "unavailable", "reviewers": [],
                        "freeze": freeze,
                        "terminal": bool(inputs.terminal),
                        "why": "review floor completion: %s" % inputs.why}
            if waiting and effective is not None:
                # #6984 : une attente enregistrée est une désignation valide.
                # Un hôte qui ne peut pas lire la tête gelée (miroir bare
                # absent, dépôt non déclaré) ne la dégrade pas en
                # « unavailable » et ne vide pas la colonne : c'est la
                # reprise depuis un dépôt qui tient la tête qui peut la
                # compléter. Sans cette garde, la passe de reprise d'un hôte
                # aveugle effaçait les sièges déjà pourvus sur #6969/#6970.
                # Le gel rejoué doit être **le dernier** : une reprise d'un
                # gel périmé rend `stale` et ne présente pas sa marque comme
                # la désignation courante (B des relectures : le test de
                # reprise périmée de #2447).
                with db.transaction() as tx:
                    if not _lock_current_freeze(tx, int(lot), freeze):
                        return _stale(freeze)
                shape = dict(effective[2])
                live = _live_column(item)
                seats = [dict(row) for row in shape.get("reviewers") or ()
                         if live is None
                         or str((row or {}).get("name") or "").strip() in live]
                if shape.get("reviewers") and not seats:
                    # #3557 : la marque d'attente nommait des sièges, mais
                    # aucun n'est plus vivant (retiré à la main). Ce n'est plus
                    # une désignation du gel : une reprise qui ne peut pas lire
                    # ses entrées le dit, sans réécrire la colonne depuis la
                    # marque.
                    return {"state": "unavailable", "reviewers": [],
                            "freeze": freeze,
                            "why": "recorded waiting designation has no live seat: %s"
                                   % inputs.why}
                shape.update({"state": rd.WAITING, "reviewers": seats,
                              "freeze": freeze,
                              "why": "recorded waiting designation kept: %s"
                                     % inputs.why})
                return shape
            if manual:
                with db.transaction() as tx:
                    if not _lock_current_freeze(tx, int(lot), freeze):
                        return _stale(freeze)
                    out = _manual_unavailable(cfg, tx, item, freeze, manual,
                                              threads, inputs.why,
                                              silent=inputs.silent)
                _drain(db, threads)
                return out
            if not inputs.silent:
                notify = _notify(cfg, db, str(item.get("app") or ""),
                                 registry.overview(db))
                with db.transaction() as tx:
                    if not _lock_current_freeze(tx, int(lot), freeze):
                        return _stale(freeze)
                    _note_unavailable(tx, item, freeze, inputs.why, threads, notify)
                    _sync_reviewers(tx, item, freeze, [])
                _drain(db, threads)
            return {"state": "unavailable", "reviewers": [], "freeze": freeze,
                    "terminal": bool(inputs.terminal),
                    "why": inputs.why}
        # #3554 : même journal hors du hook (reprise), une fois par tête.
        _note_canon_lowering(db, item, freeze, inputs)
        if _manual_covers(inputs) and not _held_manual(inputs, reported):
            # #3596 : la couverture manuelle finale est marquée au journal
            # (`MANUAL_PREFIX`) pour que la boucle de reprise ne relise pas la
            # politique à chaque passe.
            return _manual_outcome(db, item, freeze, inputs.manual)
        if completion is not None:
            # #3557 : la désignation du gel est complétée, jamais remplacée.
            if inputs.policy.required == 0:
                if getattr(inputs, "base_equals_head", False):
                    why = _none_why(inputs)
                    with db.transaction() as tx:
                        if not _lock_current_freeze(tx, int(lot), freeze):
                            return _stale(freeze)
                        _note_none(tx, item, freeze, why)
                        _sync_reviewers(tx, item, freeze, [])
                        _waive_ownless_vehicle(tx, item, inputs)
                    return {"state": rd.NONE, "required": 0, "reviewers": [],
                            "freeze": freeze, "why": why}
                return dict(completion["shape"])
            # Le snapshot **vivant** du début de passe : seuls les sièges du
            # gel encore présents dans la colonne sont examinés et gardés. Un
            # siège retiré à la main **avant** la passe n'est ni réexaminé
            # (sinon chaque essai refuse en `stale`, B/P2 cx1) ni choisi de
            # nouveau comme candidat (sinon la complétion réinscrit le retrait
            # sans courrier, B/P1 dev4) : il est exclu, et l'attente est
            # journalisée si la couverture manque.
            excluded_now = {str(value or "").strip().lower()
                            for value in getattr(inputs, "excluded_families", ()) or ()
                            if str(value or "").strip()}
            live_seats = [seat for seat in _with_live_families(
                db, _kept_seats(completion["shape"], item),
                families=inputs.policy.families)
                if str(seat.get("family") or "").strip().lower()
                not in excluded_now]
            live_names = {seat["name"] for seat in live_seats}
            mark_names = {str((row or {}).get("name") or "").strip()
                          for row in (completion["shape"] or {}).get("reviewers") or ()}
            mark_names.discard("")
            removed = mark_names - live_names
            if inputs.policy.production_floor and _waiver(item):
                removed = set()
            # #11521 : la règle de la sélection (par delta si la tête la
            # porte), jamais la règle historique seule : un siège encore
            # éligible n'est pas remplacé.
            seats = _completion_seats(
                inputs, list(inputs.manual_seats) + live_seats,
                excluded=excluded_now)
            kept = [seat for seat in seats if seat["name"] in live_names]
            retired_families = {
                str((row or {}).get("family") or "").strip().lower()
                for row in (completion["shape"] or {}).get("reviewers") or ()}
            if _completion_covers(inputs, seats) \
                    and not (retired_families & excluded_now):
                # the live seats already cover the raised floor: nothing to
                # designate, no mail, no new mark. #9939: a mark that still
                # seats an excluded family is never returned as covering.
                return dict(completion["shape"])
            if removed:
                inputs = dataclasses.replace(
                    inputs,
                    candidates=[candidate for candidate in inputs.candidates
                                if str(getattr(candidate, "name", "") or "").strip()
                                not in removed])
            with db.transaction() as tx:
                # #9939 : dire le vrai motif de la complétion. Un plancher 0
                # déclenché par une exclusion ne doit pas journaliser un
                # « review floor 0 » trompeur.
                causes = []
                retired = bool(retired_families & excluded_now)
                if floor > 0:
                    causes.append("review floor %d" % floor)
                if retired:
                    causes.append("review family exclusion")
                port = _FloorPort(
                    pg.PgPort(tx, after_commit=threads, at_freeze=False),
                    kept=kept, examined=live_names,
                    mark_id=int(completion["mark_id"]), floor=floor,
                    cause=" and ".join(causes) or "review completion",
                    retire=retired)
                out = _selection(inputs, port, kept=port.kept)
                if out.get("state") == rd.DESIGNATED or out.get("completed"):
                    _sync_reviewers(tx, item, freeze,
                                    [r.get("name") for r in out.get("reviewers") or ()])
            _drain(db, threads)
            return out
        removed = set()
        if waiting and live is not None:
            # #3617 : la reprise d'une attente (partielle ou non) ne réinscrit
            # pas un siège de CE gel que le pilote a retiré de la colonne,
            # comme la complétion du plancher (B/P1 dev4) : après une attente
            # partielle écrite par le plancher, la reprise passe ici. #3661 :
            # ni comme candidat, ni comme siège acquis de la marque `waiting`
            # (le port la lit sans eux, `retired`) ; `_sync_reviewers` ne le
            # réécrit sur aucun chemin.
            removed = _removed_seats(db, int(lot), freeze, live,
                                     released=released)
            if removed:
                inputs = dataclasses.replace(
                    inputs,
                    candidates=[candidate for candidate in inputs.candidates
                                if str(getattr(candidate, "name", "") or "").strip()
                                not in removed])
        if inputs.policy.required == 0:
            why = _none_why(inputs)
            with db.transaction() as tx:
                if not _lock_current_freeze(tx, int(lot), freeze):
                    return _stale(freeze)
                _note_none(tx, item, freeze, why)
                _sync_reviewers(tx, item, freeze, [])
                _waive_ownless_vehicle(tx, item, inputs)
            return {"state": rd.NONE, "required": 0, "reviewers": [],
                    "freeze": freeze, "why": why}
        if effective is None and not force and not reported:
            # #10336 : sur la reprise **différée** d'un gel, la désignation
            # passe par ici, hors du hook. Quand les sièges du gel précédent
            # restent valides, elle est reconduite (marque `continued`) au
            # lieu de rejouer une sélection complète : aucune demande n'est
            # déposée pour une tête déjà pourvue. Le hook applique déjà la
            # même règle ; la reprise différée doit la suivre pour que la
            # voie réelle des gels (CLI différée #5481) ne la contourne pas.
            # Un report partiel refusé (`reported`) garde le chemin de la
            # sélection, qui écarte les verdicts reportés : la continuation ne
            # les connaît pas et redemanderait un avis déjà acquis.
            with db.transaction() as tx:
                if not _lock_current_freeze(tx, int(lot), freeze):
                    return _stale(freeze)
                continued = _continued_seats(tx, item, inputs, freeze)
                if continued:
                    out = _continued_in_transaction(tx, item, inputs, freeze,
                                                    continued)
                else:
                    out = None
            if out is not None:
                _drain(db, threads)
                return out
        with db.transaction() as tx:
            if not _lock_current_freeze(tx, int(lot), freeze):
                return _stale(freeze)
            if force and _force_superseded(tx, int(lot), freeze, expected_mark):
                # #8008 : the carry writes its final mark under this same lot
                # lock; one that landed during `prepare` keeps its seats.
                raise _ForceSuperseded()
            # #5129 : une reprise d'attente lève aussi le sommeil de la
            # famille manquante, sinon le pilote doit encore la réveiller à
            # la main. Les sièges retirés de la colonne (#3617/#3661) restent
            # exclus de la prévision et du vivier final (B1 des avis du 31/10).
            # #5136 : la levée a son point de retour dans la reprise, comme le
            # gel ; une erreur qu'elle laisserait échapper revient en arrière
            # au lieu d'avorter la désignation.
            _savepoint(tx, _WAKE_SAVEPOINT)
            try:
                inputs = _wake_sleeping_reviewers(tx, item, freeze, inputs,
                                                  excluded=removed)
            except Exception:  # noqa: BLE001 - la désignation continue sans levée
                _rollback(tx, _WAKE_SAVEPOINT)
            else:
                _release(tx, _WAKE_SAVEPOINT)
            out = _selection(inputs, pg.PgPort(tx, after_commit=threads,
                                                at_freeze=False, retired=removed),
                             force=force, reported=reported)
            if _manual_covers(inputs) and out.get("state") == "manual":
                # #4582 : couverture manuelle complète sans nouvelle demande
                # (les courriers nomment déjà cette tête) : le journal #3596
                # reste l'issue du gel, comme au hook.
                out = _manual_outcome(tx, item, freeze, inputs.manual)
            names = ([r.get("name") for r in out.get("reviewers") or ()]
                     if out.get("state") in (rd.DESIGNATED, rd.WAITING) else [])
            _sync_reviewers(tx, item, freeze, names)
            try:
                _notify_superseded_blocks(tx, item, freeze, out, threads,
                                          excluded=_excluded_names(inputs),
                                          fetch=False)
            except Exception:  # noqa: BLE001 - une notification ne perd rien
                pass
        _drain(db, threads)
        return out
    except _ForceSuperseded:
        del threads[checkpoint:]
        return _designate_impl(cfg, db, int(lot), freeze=freeze,
                               refresh_policy=refresh_policy)
    except (rd.StaleFreeze, _SeatsMoved) as exc:
        # The port or the column guard refused an old freeze before any
        # write: never clear or re-register the newer head's reviewers.
        del threads[checkpoint:]
        return _stale(freeze, str(exc))
    except review_authors.SweepDeadline as exc:
        # #11800 : l'échéance du balayage d'auctorialité n'est pas une panne
        # définitive. Le gel est déjà écrit et garde sa marque de reprise
        # (`review-designation-deferred` de la CLI, ou la marque provisoire
        # d'un report) : on ne vide ni les sièges ni le journal d'attente,
        # pour que la passe suivante rejoue la même tête et envoie enfin les
        # courriers. La CLI sort proprement au lieu de s'arrêter sur
        # l'exception.
        del threads[checkpoint:]
        return {"state": "unavailable", "reviewers": [], "freeze": freeze,
                "why": "authorship sweep deadline: %s: %s"
                       % (type(exc).__name__, str(exc)[:240])}
    except rd.DesignationError as exc:
        del threads[checkpoint:]
        if completion is not None:
            # #3557 : a failed completion never clears the valid designation
            # of the freeze (unlike a first designation, which admits nothing).
            return {"state": "unavailable", "reviewers": [], "freeze": freeze,
                    "why": "review floor completion: %s" % exc}
        with db.transaction() as tx:
            if not _lock_current_freeze(tx, int(lot), freeze):
                return _stale(freeze)
            _note_unavailable(tx, item, freeze, str(exc), threads,
                              _notify(cfg, db, str(item.get("app") or ""),
                                      registry.overview(db)))
            _sync_reviewers(tx, item, freeze, [])
        _drain(db, threads)
        return {"state": "unavailable", "reviewers": [], "freeze": freeze,
                "why": str(exc)}
    except BaseException:
        del threads[checkpoint:]
        raise


def designate(cfg, db, lot: int, *, freeze: Optional[Mapping] = None,
              force: bool = False, refresh_policy: bool = False,
              expected_mark: Optional[int] = None, released=()) -> dict:
    """Rejoue la désignation hors du hook (reprise, CLI) et réconcilie le quorum.

    #10608 : une désignation qui remplace un siège sur un lot déjà `validated`
    (contrôle du canon, exclusion de famille, plancher) peut faire perdre le
    quorum sans changer l'état. La porte est relue après l'écriture : un refus
    **définitif** rend le lot à `qa` pour que le siège dû redevienne visible
    (`pending-reviews`, file, SLO) ; une porte ouverte, `None` ou illisible ne
    touche pas au lot. L'état `stale`/`unavailable`/`unfrozen` ne conclut rien
    et n'est pas réconcilié.
    """
    out = _designate_impl(cfg, db, lot, freeze=freeze, force=force,
                          refresh_policy=refresh_policy,
                          expected_mark=expected_mark, released=released)
    state = str((out or {}).get("state") or "")
    if state not in ("stale", "unavailable", "unfrozen"):
        try:
            storage.of(db).work.reconcile_validated_quorum(int(lot))
        except Exception:  # noqa: BLE001 - la désignation rendue n'est pas défaite
            pass
    return out


def _replay_designation(cfg, db, lot: int, freeze: Mapping, item: Mapping,
                        effective: Optional[tuple]) -> tuple[dict, str]:
    """The `--apply` replay, never echoing a seat that is no longer live.

    #3685 : the recorded mark is returned as it is only when every seat it
    names is still in the reviewer column and reachable (or its verdict is
    acquired on the frozen head). A seat the pilot removed is left out of the
    recovery, which completes the live designation; a seat whose host is lost
    is moved by the same `reseat` the runner pass uses, keeping the live seats.
    Returns `(applied, historical_reason)`; the reason is empty when the mark
    still describes the live designation.
    """
    dead: list = []
    kept: list = []
    removed: list = []
    if (effective is not None and effective[1] == "designation"
            and str((effective[2] or {}).get("state") or "") == rd.DESIGNATED):
        live = _live_column(item)
        if live is not None:
            try:
                by_name = _reviewer_rows(
                    storage.of(db).agents.reachability())
                closed = alert_briefs.claims_closed_hosts(db)
                # #10240 : la famille vivante d'un siège se lit dans le canon
                # compilé ; un canon illisible ne prouve aucune dérive (la
                # relecture reste possible, comme avant).
                try:
                    from . import review_lot
                    families = review_lot.compiled_families(db)
                except Exception:  # noqa: BLE001 - aucune dérive supposée
                    families = ()
                dead, kept = _dead_seats(cfg, db, int(lot), freeze,
                                         effective[2], sorted(live), by_name,
                                         closed, manual=_manual(db, item),
                                         families=families)
            except Exception as exc:  # noqa: BLE001 - unreadable evidence
                # #3685 (B2) : on ne peut pas dire quels sièges sont morts.
                # Poursuivre `designate` afficherait la marque enregistrée
                # comme vivante, avec son siège mort : on rend `unavailable`
                # sans rien écrire ni affirmer de siège vivant.
                return ({"state": "unavailable", "reviewers": [],
                         "freeze": freeze,
                         "why": "reviewer evidence unreadable: %s: %s"
                                % (type(exc).__name__, str(exc)[:200])}, "")
            removed = _removed_seats_from_mark(effective[2], live)
    if dead:
        reason = ("freeze #%s named unreachable reviewer(s): %s"
                  % (freeze.get("id"),
                     ", ".join("%s (%s)" % (name, why) for name, why in dead)))
        if removed:
            reason += ("; removed by the pilot: %s" % ", ".join(removed))
        # #3685 (B1) : un siège retiré par le pilote reste exclu de la
        # sélection, même quand un autre siège de la marque est mort : la
        # branche `reseat` ne doit pas le réinscrire.
        return reseat(cfg, db, int(lot), freeze=freeze, kept=kept, dead=dead,
                      mark_id=int(effective[0]), excluded=removed), reason
    reason = ""
    if removed:
        reason = ("freeze #%s named reviewer(s) removed by the pilot: %s"
                  % (freeze.get("id"), ", ".join(removed)))
    applied = designate(cfg, db, int(lot), freeze=freeze)
    # A live set that already covers the need can leave the recorded mark
    # untouched: never display one of its removed names as freshly designated.
    if isinstance(applied, Mapping) and applied.get("state") == rd.DESIGNATED:
        fresh = _live_column(work.get(db, int(lot)) or {})
        if fresh is not None:
            seats = [seat for seat in applied.get("reviewers") or ()
                     if str((seat or {}).get("name") or "").strip() in fresh]
            if len(seats) != len(applied.get("reviewers") or ()):
                applied = dict(applied)
                applied["reviewers"] = seats
                if not reason:
                    reason = ("freeze #%s named reviewer(s) no longer in the"
                              " reviewer column" % (freeze.get("id"),))
    return applied, reason


def reviewers(cfg, db, lot: int, *, apply: bool = False) -> dict:
    """Read the recorded designation of the latest freeze, optionally retrying it."""
    item = work.get(db, int(lot))
    if item is None:
        raise work.WorkError("lot %s not found" % int(lot))
    rows = storage.of(db).work.milestones(int(lot), pg.MILESTONES)
    row = plan_git.latest_freeze(rows)
    out = {"lot": int(lot), "freeze": None, "designation": None,
           "manual": _manual(db, item), "applied": None, "historical": ""}
    if row is None:
        return out
    freeze = {"id": int(row["id"]), "sha": str(row.get("sha") or "").strip(),
              "at_ts": row.get("at_ts"), "actor": row.get("actor") or ""}
    out["freeze"] = freeze
    marks = _marks(db, int(lot), freeze_id=int(freeze["id"]),
                   since_ts=float(freeze.get("at_ts") or 0.0))
    effective = None
    if marks is None:
        out["error"] = "the review designation journal cannot be read"
    elif marks:
        # #2487 : la dernière marque du gel fait foi, sélection ou report.
        effective = marks[-1]
        out["designation"] = (_carried_shape(effective[2])
                              if effective[1] == "carried"
                              else dict(effective[2]))
    else:
        # #2561: a light freeze has no mark; its journaled no-review outcome
        # is the explanation the CLI and the pilot read.
        none = _none_outcome(db, int(lot), freeze)
        if none is not None:
            out["designation"] = none
    if apply:
        applied, reason = _replay_designation(cfg, db, int(lot), freeze, item,
                                              effective)
        out["applied"] = applied
        out["historical"] = reason
    return out


def _retry_resolved(db, lot: int, freeze: Mapping) -> bool:
    """True when this freeze already has a final outcome.

    A `none` note, a manual designation whose coverage is journaled
    (`MANUAL_PREFIX`, #3596), a carried/designated mark or a light outcome is
    final. A **manual seat alone** is not trusted as final: the retry reads
    the coverage once, and `designate` either writes the manual marker (it
    covers) or provides the missing automatic seat beside it. A `waiting`
    mark is not final: capacity or evidence may have returned, which is
    exactly what a retry is for (#1617).
    """
    freeze_id = int((freeze or {}).get("id") or 0)
    since = float((freeze or {}).get("at_ts") or 0.0)
    for prefix in (NONE_PREFIX, MANUAL_PREFIX):
        try:
            if storage.of(db).work.events_noted(
                    "%s%d:%d:" % (prefix, int(lot), freeze_id), since,
                    ids=[int(lot)]):
                return True
        except Exception:  # noqa: BLE001 - unreadable journal: retry the freeze
            pass
    # #2487: the effective mark of the freeze can be a carried one (verdicts
    # reported from an earlier head); it is final too, exactly like a
    # designation. A waiting selection is retried.
    marks = _marks(db, int(lot), freeze_id=freeze_id, since_ts=since)
    if not marks:
        return False
    effective = marks[-1]
    if effective[1] == "carried":
        return True
    state = str((effective[2] or {}).get("state") or "")
    return state in (rd.DESIGNATED, rd.NONE)


def _cursor_path(cfg, name: str) -> str:
    """A cursor file, under the host state directory (never a repo)."""
    state = str(getattr(cfg, "state_dir", "") or "").strip()
    return os.path.join(state, name) if state else ""


def _read_cursor(cfg, name: str) -> int:
    """The last id examined for this cursor, or 0 when absent/unreadable."""
    path = _cursor_path(cfg, name)
    if not path:
        return 0
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = int(str(handle.read(64)).strip() or 0)
    except (OSError, ValueError):
        return 0
    return max(0, value)


def _write_cursor(cfg, name: str, cursor: int) -> None:
    """Atomically records the cursor; a state problem never fails the pass."""
    path = _cursor_path(cfg, name)
    if not path:
        return
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("%d\n" % max(0, int(cursor)))
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _retry_notes(db, after: int, *, scan: int = RETRY_SCAN) -> list:
    """The unavailable notes after `after`, oldest first (a bounded window).

    Ordering oldest first is what gives the cursor a direction: a pass resumes
    after the last examined note and pages forward, wrapping once. The window
    is bounded, so a large backlog is walked over several passes instead of
    reading the whole journal at once."""
    return db.query(
        "SELECT e.id, e.work_item_id, e.note FROM work_item_events e"
        " JOIN work_items w ON w.id = e.work_item_id"
        " WHERE e.note LIKE %s"
        "   AND e.created_at >= now() - interval '30 days'"
        f"   AND w.state NOT IN ('{lifecycle.DELIVERY_RECORDED}', '{lifecycle.PROMOTED}', '{lifecycle.CLOSED}')"
        "   AND e.id > %s"
        " ORDER BY e.id ASC LIMIT %s",
        (UNAVAILABLE_PREFIX + "%", int(after), int(scan)))


def designate_deferred(cfg, db, lot: int, freeze: Mapping, *,
                       force: bool = False) -> dict:
    """Désigne sous le bail `fire:<lot>` après un gel différé (#5481).

    Le bail sérialise la reprise de l'exécuteur et la CLI qui viennent toutes
    deux de constater un report refusé : une seule écrit la sélection et les
    courriers. Une marque effective déjà écrite (report ou sélection) est
    rendue telle quelle, sans nouveau geste."""
    from . import fire
    handle = fire._lock(db, int(lot))
    if handle is None:
        return {"state": "busy", "reviewers": [], "freeze": dict(freeze or {}),
                "why": "another host holds the lot's fire lease"}
    try:
        effective = _effective_mark(db, int(lot), int((freeze or {}).get("id") or 0))
        # #5481 (B des deux relectures) : une marque `carried` écrite au gel
        # sur le plan d'un report n'est qu'une provision. Si le report a
        # ensuite refusé, `force` demande la sélection réelle et ne doit pas
        # être neutralisé par cette marque. Un report réellement accompli
        # écrit une marque sans ce `why` de provision.
        provisional = bool(effective is not None and effective[1] == "carried"
                           and effective[2].get("provisional"))
        waiting = bool(effective is not None and effective[1] == "designation"
                       and effective[2].get("state") == rd.WAITING)
        if effective is not None and not waiting and not (force and provisional):
            return (_carried_shape(effective[2])
                    if effective[1] == "carried" else dict(effective[2]))
        if not waiting and not (force and provisional) \
                and _retry_resolved(db, int(lot), freeze):
            return {"state": "resolved", "reviewers": [],
                    "freeze": dict(freeze or {}),
                    "why": "a final designation outcome is already journaled"}
        return designate(cfg, db, int(lot), freeze=freeze, force=force,
                         expected_mark=(int(effective[0]) if force and provisional
                                        else None))
    finally:
        fire._unlock(handle)


def finish_deferred(cfg, db, *, dry_run: bool = False,
                    limit: int = DEFERRED_SWEEP) -> dict:
    """Reprend les gels dont la désignation a été différée (#5481).

    La CLI qui gèle diffère la désignation jusqu'après le report ; si elle est
    interrompue avant, le gel resterait en `qa` sans relecteur. Le gel écrit
    donc une marque durable `review-designation-deferred` dans sa transaction.
    Cette passe, après un délai de grâce qui laisse la CLI finir, rejoue le
    report puis la désignation (sous le bail du lot) une seule fois. Un report
    qui aboutit écrit sa marque et ne déclenche aucun courrier ; une marque
    effective ou une issue finale déjà journalisée fait sauter le lot.

    Ne lève jamais ; rend `{results, summary}` pour le journal de l'exécuteur.
    """
    out: dict = {"results": [], "summary": ""}
    try:
        rows = storage.of(db).work.open_for_sweep(int(limit))
    except Exception as exc:  # noqa: BLE001 - une passe ne casse pas l'exécuteur
        out["summary"] = "deferred designation sweep unreadable: %s" % (
            type(exc).__name__,)
        return out
    now = time.time()
    from . import verdict_carry
    ids = [int(row.get("id") or 0) for row in rows or ()]
    try:
        # une seule lecture bornée aux lots ouverts : le journal peut être long
        deferred_notes = storage.of(db).work.events_noted(
            DEFERRED_PREFIX, 0.0, ids=ids)
        unavailable_notes = storage.of(db).work.events_noted(
            UNAVAILABLE_PREFIX, 0.0, ids=ids)
    except Exception as exc:  # noqa: BLE001 - journal illisible : rien de prouvé
        out["summary"] = "deferred designation journal unreadable: %s" % (
            type(exc).__name__,)
        return out
    notes_by_lot: dict = {}
    unavailable_by_lot: dict = {}
    for note in deferred_notes or ():
        notes_by_lot.setdefault(int(note["work_item_id"]), []).append(note)
    for note in unavailable_notes or ():
        unavailable_by_lot.setdefault(int(note["work_item_id"]), []).append(note)
    for row in rows or ():
        lot = int(row.get("id") or 0)
        if str(row.get("state") or "") != "qa":
            continue
        if lot not in notes_by_lot:
            continue
        marks = work.milestones(db, lot)
        freeze = plan_git.latest_freeze(marks)
        if not freeze:
            continue
        freeze_id = int(freeze.get("id") or 0)
        prefix = "%s%d:%d:" % (DEFERRED_PREFIX, lot, freeze_id)
        notes = [note for note in notes_by_lot.get(lot, ())
                 if str(note.get("note") or "").startswith(prefix)]
        unavailable = [note for note in unavailable_by_lot.get(lot, ())
                       if str(note.get("note") or "").startswith(
                           "%s%d:%d:" % (UNAVAILABLE_PREFIX, lot, freeze_id))]
        if not notes or unavailable:
            continue
        try:
            first = min(float(note.get("created_ts") or 0.0) for note in notes)
        except (TypeError, ValueError):
            continue
        if now - first < DEFERRED_GRACE_S:
            continue
        try:
            effective = _effective_mark(db, lot, freeze_id)
            waiting = bool(effective is not None and effective[1] == "designation"
                           and effective[2].get("state") == rd.WAITING)
            # Une attente est encore à reprendre (capacité revenue) ; mais si
            # la reprise a déjà écrit une attente APRÈS la marque différée,
            # une passe suivante ne la rejoue pas en boucle.
            if effective is not None and not waiting:
                continue
            if waiting and float(effective[3] or 0.0) >= first:
                continue
            if _retry_resolved(db, lot, freeze):
                continue
        except Exception:  # noqa: BLE001 - lecture ratée : la passe suivante
            continue
        if dry_run:
            out["results"].append({"lot": lot, "result": "would-designate",
                                   "detail": "deferred designation due (#5481)"})
            continue
        try:
            carried = verdict_carry.carry(cfg, db, lot)
        except Exception as exc:  # noqa: BLE001 - une passe ne casse pas
            out["results"].append({"lot": lot, "result": "error",
                                   "detail": "%s: %s" % (type(exc).__name__, str(exc)[:160])})
            continue
        if carried.get("result") == "carried" and not carried.get("refused"):
            out["results"].append({"lot": lot, "result": "carried"})
            continue
        if carried.get("result") in ("busy", "moved"):
            continue
        try:
            plan = carried_plan(cfg, db, lot, str(freeze.get("sha") or ""))
            force = bool(plan and not plan.get("refused"))
            outcome = designate_deferred(cfg, db, lot, freeze, force=force)
        except Exception as exc:  # noqa: BLE001 - la passe suivante retente
            out["results"].append({"lot": lot, "result": "error",
                                   "detail": "%s: %s" % (type(exc).__name__, str(exc)[:160])})
            continue
        if outcome.get("state") not in ("stale", "busy"):
            out["results"].append({"lot": lot,
                                   "result": str(outcome.get("state") or "?"),
                                   "detail": str(outcome.get("why") or "")[:160]})
    if out["results"]:
        out["summary"] = "%d deferred designation(s) processed" % len(out["results"])
    return out


def retry_pending(cfg, db, *, limit: int = RETRY_LIMIT) -> dict:
    """Retries the latest freeze of lots whose designation was journaled unavailable.

    #2561: the policy and the frozen head can become readable *after* the freeze
    (canon publication then sync; the worktree found once the agent's other
    checkout exists). The freeze is kept, so the recovery replays the same head
    — never a selection on a newer one. Bounded, idempotent, and it never raises:
    the caller (the runner after a successful canon sync) only logs the summary.
    A waiting mark is retried (capacity may be back); a designated or light
    outcome is skipped.

    The pass is a **fair slice** of the queue, not the newest 20 notes again:
    `RETRY_CURSOR` keeps the last note examined, the pass resumes after it and
    wraps at the end. A resolved lot (manual coverage journaled, `none`,
    carried or designated) is skipped without consuming an attempt, and a note
    that no longer matches the lot's latest freeze is skipped too; neither can
    hold a slot forever. A blocked or unavailable lot itself does not vanish:
    it is seen again on the
    next turn of the cursor. A new freeze's note is a new id, so the cursor
    reaches it on its next turn; the link to the freeze is re-read on every
    pass, never stored in the cursor.
    """
    out = {"attempted": 0, "designated": 0, "waiting": 0, "none": 0,
           "unavailable": 0, "manual": 0, "stale": 0, "skipped": 0,
           "errors": [], "summary": ""}
    try:
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        limit = RETRY_LIMIT
    cursor = _read_cursor(cfg, RETRY_CURSOR)
    try:
        rows = _retry_notes(db, cursor)
        if not rows and cursor:
            # end of the queue: start the next turn at the oldest note
            cursor = 0
            rows = _retry_notes(db, 0)
    except Exception as exc:  # noqa: BLE001 - a retry never breaks the caller
        out["errors"].append("%s: %s" % (type(exc).__name__, str(exc)[:200]))
        out["summary"] = "no retry: journal unreadable"
        return out
    seen: set[int] = set()
    last = cursor
    attempted = 0
    for row in rows or ():
        try:
            lot = int(row.get("work_item_id") or 0)
            note_id = int(row.get("id") or 0)
        except (TypeError, ValueError):
            continue
        match = _RETRY_NOTE.match(str(row.get("note") or ""))
        if not match or int(match.group(1)) != lot or lot in seen:
            last = max(last, note_id)
            continue
        freeze_id = int(match.group(2))
        latest = _latest_freeze(db, lot)
        if latest is None or int(latest.get("id") or 0) != freeze_id:
            out["skipped"] += 1
            last = max(last, note_id)
            continue
        seen.add(lot)
        try:
            resolved = _retry_resolved(db, lot, latest)
        except Exception as exc:  # noqa: BLE001 - one lot never stops the pass
            out["errors"].append("#%d: %s: %s"
                                 % (lot, type(exc).__name__, str(exc)[:160]))
            last = max(last, note_id)
            continue
        if resolved:
            out["skipped"] += 1
            last = max(last, note_id)
            continue
        if attempted >= limit:
            # budget spent: this note stays for the next turn of the cursor
            break
        attempted += 1
        out["attempted"] = attempted
        last = max(last, note_id)
        try:
            result = designate(cfg, db, lot, freeze=latest)
        except Exception as exc:  # noqa: BLE001 - one lot never stops the pass
            out["errors"].append("#%d: %s: %s"
                                 % (lot, type(exc).__name__, str(exc)[:160]))
            continue
        state = str((result or {}).get("state") or "")
        if state in out:
            out[state] += 1
    # Always move past what this pass examined, even when no lot was attempted:
    # the next pass must not re-read the same resolved/stale notes.
    if last > cursor or cursor == 0:
        _write_cursor(cfg, RETRY_CURSOR, last)
    out["summary"] = ("%d attempted: %d designated, %d waiting, %d none,"
                      " %d unavailable, %d manual, %d stale, %d skipped"
                      % (attempted, out["designated"], out["waiting"],
                         out["none"], out["unavailable"], out["manual"],
                         out["stale"], out["skipped"]))
    return out


#: #8231 : une passe de reprise des attentes lit au plus ce nombre de lots
RESUME_SCAN = 200
#: son curseur, sous le répertoire d'état de l'hôte (B P2 ameesh-cx1) : le
#: dernier lot examiné. Une passe reprend après lui et se replie au bout,
#: comme `RETRY_CURSOR` : une fenêtre de lots sans candidat ne cache plus
#: indéfiniment les lots suivants.
RESUME_CURSOR = "review-designation-resume.cursor"


def _waiting_lots(db, after: int = 0, *, scan: Optional[int] = None) -> list:
    """Les lots en `qa` qui portent une marque d'attente récente (#8231).

    Une présélection seulement, après le lot `after` et bornée : la marque
    effective du dernier gel est relue lot par lot (`_effective_mark`),
    seule preuve de l'attente."""
    return db.query(
        "SELECT w.id, w.app FROM work_items w"
        " WHERE w.state = %s AND w.id > %s"
        "   AND EXISTS (SELECT 1 FROM work_item_events e"
        "     WHERE e.work_item_id = w.id"
        "       AND e.note LIKE %s AND e.note LIKE %s"
        "       AND e.created_at >= now() - interval '30 days')"
        " ORDER BY w.id LIMIT %s",
        (lifecycle.QA, int(after), pg.MARK_PREFIX + "%", '%"state": "waiting"%',
         int(RESUME_SCAN if scan is None else scan)))


def _resumable(payload: Mapping, available: Mapping) -> list:
    """Les relecteurs disponibles d'une famille qui manque à l'attente (#8231).

    `available` : nom → famille des candidats disponibles du projet. Une
    famille d'auteur (correcteurs compris) ou déjà pourvue par la marque ne
    compte pas : son retour ne pourvoit aucun siège. Une liste vide dit que
    rien n'a changé pour ce gel ; le rejeu ne vaut pas sa lecture git."""
    _names, forbidden = rd.families_of(payload.get("authors") or ())
    seated = {str((row or {}).get("family") or "").strip().lower()
              for row in payload.get("reviewers") or ()}
    return sorted(name for name, family in available.items()
                  if family and family not in forbidden and family not in seated)


def resume_waiting(cfg, db, *, memo: Optional[dict] = None,
                   limit: int = RETRY_LIMIT) -> dict:
    """Complète les attentes quand une famille manquante redevient disponible.

    #8231 : une désignation `waiting` (famille en pause de rythme ou de
    budget, #233013) n'était reprise que par la passe d'après synchronisation
    du canon ; le retour de la famille laissait le lot en `qa` jusqu'à un
    `work reviewers --apply` à la main. Cette passe de l'exécuteur relit le
    registre : pour chaque gel en attente dont une famille ni auteur ni déjà
    pourvue a de nouveau un candidat disponible, elle rejoue la désignation
    du même gel sous le bail du lot (`designate_deferred`). Les sièges acquis
    sont gardés, seuls les manquants sont pourvus ; un rejeu sans siège
    nouveau n'écrit rien (`PgPort._write`).

    `memo` (état de l'appelant, gardé d'une passe à l'autre) évite de
    rejouer la même situation à chaque passe : un candidat écarté pour une
    autre raison (correcteur, plancher) ne relance pas la lecture git tant
    que ni la marque ni les disponibles ne bougent. La fenêtre avance par
    `RESUME_CURSOR` et se replie au bout ; le registre entier est relu à
    chaque passe, si bien qu'un départ puis un retour vus pendant que le lot
    est hors fenêtre rejouent quand même son gel (B mty-amh-docs-01 #46318).
    Bornée, ne lève jamais.
    """
    out = {"examined": 0, "attempted": 0, "designated": 0, "waiting": 0,
           "errors": [], "results": []}
    memo = {} if memo is None else memo
    lots = memo.setdefault("lots", {})
    try:
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        limit = RETRY_LIMIT
    start = _read_cursor(cfg, RESUME_CURSOR)
    try:
        rows = _waiting_lots(db, start)
        if not rows and start:
            # bout de la file : le tour suivant reprend au plus ancien
            start = 0
            rows = _waiting_lots(db, 0)
        if not rows:
            memo.clear()
            _write_cursor(cfg, RESUME_CURSOR, 0)
            return out
        families = mechanics.configured(cfg).families
        listing = registry.overview(db)
        closed = alert_briefs.claims_closed_hosts(db)
        runner_liveness = _runner_liveness(cfg, db)
        # #10283 : un tour mesuré à zéro jeton ne rend pas la famille
        # disponible ; le retour d'un tour productif est un vrai retour.
        unproductive = set(_zero_token_reviewers(db, listing))
    except Exception as exc:  # noqa: BLE001 - la passe suivante relit
        out["errors"].append("%s: %s" % (type(exc).__name__, str(exc)[:160]))
        return out
    # Les retours se lisent sur tout le registre, pas sur la fenêtre : un
    # nom absent à la passe précédente et disponible à celle-ci est daté du
    # numéro de passe ; une signature posée avant ce retour ne vaut plus.
    turn = int(memo.get("turn") or 0) + 1
    memo["turn"] = turn
    available = {str(row.get("name") or "").strip() for row in listing
                 if rd.is_available(row, closed_hosts=closed,
                                    runner_liveness=runner_liveness)
                 and str(row.get("name") or "").strip() not in unproductive}
    available.discard("")
    returned = memo.setdefault("returned", {})
    if "available" in memo:
        for name in available - set(memo["available"]):
            returned[name] = turn
    memo["available"] = available
    pools: dict = {}
    seen: set = set()
    last = start
    for row in rows:
        lot = int(row.get("id") or 0)
        project = str(row.get("app") or "")
        if out["attempted"] >= limit:
            # budget dépensé : ce lot reste pour la passe suivante
            break
        seen.add(lot)
        last = lot
        out["examined"] += 1
        try:
            if project not in pools:
                pools[project] = {
                    candidate.name: candidate.family
                    for candidate in _candidates(
                        listing, loads={}, host_loads=_host_loads(db),
                        project=project, families=families,
                        pilot=_notify(cfg, db, project, listing),
                        closed_hosts=closed, relief=_pace_relief(cfg, db),
                        unproductive=unproductive,
                        runner_liveness=runner_liveness)
                    if candidate.available}
            freeze = _latest_freeze(db, lot)
            if not freeze:
                continue
            effective = _effective_mark(db, lot, int(freeze["id"]),
                                        since_ts=float(freeze.get("at_ts") or 0.0))
            if (effective is None or effective[1] != "designation"
                    or effective[2].get("state") != rd.WAITING):
                lots.pop(lot, None)
                continue
            names = _resumable(effective[2], pools[project])
            signature = (int(freeze["id"]), int(effective[0]), tuple(names))
            if not names:
                # B mty-amh-docs-01 : le candidat parti, son retour est une
                # situation nouvelle, rejouée même à signature identique.
                lots.pop(lot, None)
                continue
            known = lots.get(lot)
            if (known is not None and known[0] == signature
                    and not any(returned.get(name, 0) > known[1] for name in names)):
                continue
            out["attempted"] += 1
            lots[lot] = (signature, turn)
            result = designate_deferred(cfg, db, lot, freeze)
        except Exception as exc:  # noqa: BLE001 - un lot n'arrête pas la passe
            # un échec transitoire ne fige pas la situation : passe suivante
            lots.pop(lot, None)
            out["errors"].append("#%d: %s: %s" % (lot, type(exc).__name__,
                                                  str(exc)[:160]))
            continue
        state = str((result or {}).get("state") or "")
        if state == "busy":
            # le bail est tenu ailleurs : la passe suivante réessaie
            lots.pop(lot, None)
        if state in (rd.DESIGNATED, rd.WAITING):
            out[state] += 1
        out["results"].append({"lot": lot, "result": state or "?",
                               "detail": str((result or {}).get("why") or "")[:160]})
    # seuls les lots de la fenêtre lue sont oubliés : un lot hors fenêtre
    # garde sa signature jusqu'au tour du curseur qui le relit
    for lot in [lot for lot in lots if start < lot <= last and lot not in seen]:
        lots.pop(lot, None)
    # un retour plus ancien que toute signature gardée ne sert plus
    oldest = min((entry[1] for entry in lots.values()), default=turn)
    for name in [name for name, at in returned.items() if at <= oldest]:
        returned.pop(name, None)
    _write_cursor(cfg, RESUME_CURSOR, last)
    return out


#: #3328 : journal prefix of a seat reattributed because its reviewer became
#: unreachable (host closed, stopped/dead, absent). The examined names are in
#: the prefix, so a later loss of the replacement is a new reassignment while a
#: pass that could not replace the same names never loops.
REASSIGN_PREFIX = "review-designation-reassign:"
#: #3328 : the bounded scan of lots whose automatic designation is examined.
REASSIGN_SCAN = 200
#: #3328 : the reassignment scan's cursor, under the host state directory. A
#: pass resumes after the last lot examined and wraps once at the end, so a
#: backlog of non-actionable seats cannot pin the bounded window.
REASSIGN_CURSOR = "review-designation-reassign.cursor"
#: #3685 : journal prefix of a reassignment attempt that could not conclude
#: (frozen head unreadable, policy or target read failure). A transient
#: failure must not consume the `(freeze, names)` mark: the next pass retries.
REASSIGN_RETRY_PREFIX = "review-designation-reassign-retry:"
#: #3685 : transient failures journaled and retried before the seat is left to
#: the pilot (the final attempt consumes the mark, one explicit note).
REASSIGN_RETRY_MAX = 3


def _unreachable_reviewer(row: Optional[Mapping], closed_hosts: set) -> str:
    """Why a designated reviewer will not read its request, or "" (#3328).

    The evidence is the one agent-mail uses for a lost recipient
    (`alert_briefs._unavailable`, #3036): the host's claims are closed, or the
    agent is stopped/dead/blocked or no longer run by the executor. A missing
    lease is deliberately not read: an idle reviewer is woken by the request
    mail. An operator pause (the registry column) is not read either — the
    agent comes back and its seat is not lost. #4491: a `blocked` pause with a
    **named long cause** (authentication, exhausted provider credits, host not
    ready, account block, a budget gauge pause `budget : …`, whatever its
    « until » hour) and an `auth_blocked` text are lost seats, like a closed host, and
    are handed to `reseat` (dropped when the kept seats cover the reviews,
    otherwise replaced by an available agent). The account's short-window
    pause (#3876) and the end-of-turn failure marker / `429` episode (#1268,
    #1270, a minute-scale retry) stay live seats: `is_blocked_pause` reads the
    named causes, not the bare `blocked` status (auditeur's B1 on #4491).
    """
    if row is None:
        return "absent from the registry"
    # #3460 : un agent retiré ne reçoit plus de courrier, son siège est mort
    if rd.is_retired(row):
        return "retired"
    if row.get("review_hold"):
        return "review hold"
    if (row.get("mode") or "execute") != "execute":
        return "mode %s" % (row.get("mode"),)
    status = str(row.get("status") or "").strip().lower()
    # #3415 : le même ensemble que la désignation (`NON_LIVE_STATUS`), pour
    # qu'un statut non vivant ne soit ni désigné ni laissé en siège mort.
    if status in rd.NON_LIVE_STATUS:
        return "status %s" % status
    text = str(row.get("status_text") or "").strip().lower()
    # #4491 : le préfixe est nommé, comme pour « accounts : » (#3973), même
    # quand le statut n'a pas encore été rafraîchi en `blocked`.
    if text.startswith(rd.AUTH_BLOCKED_PREFIX):
        return "authentication blocked"
    if rd.is_blocked_pause(row):
        return "status blocked"
    host = str(row.get("host") or "").strip()
    if host and host in closed_hosts:
        return "host %s: claims closed" % host
    return ""


def _reviewer_rows(listing: Iterable[Mapping]) -> dict:
    """The registry rows by canonical name, aliases included (#3328).

    An alias resolves to the current row: a renamed agent is still reachable
    at its new host, and its old name in an old mark must not look dead."""
    by_name: dict = {}
    for row in listing or ():
        row = dict(row or {})
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        by_name.setdefault(name, row)
        aliases = row.get("aliases") or ()
        if isinstance(aliases, str):
            aliases = [aliases]
        try:
            for alias in aliases:
                alias = str(alias or "").strip()
                if alias:
                    by_name.setdefault(alias, row)
        except TypeError:
            continue
    return by_name


def _exact_receipts_required(cfg, db, lot: int, sha: str,
                            repo: Optional[str] = None) -> bool:
    """Whether the merge gate counts only verdicts with their exact receipt (#3369).

    In a **sensitive** class the gate filters out a verdict without its #1465
    proof (`merge_queue.review_gate`), so that verdict cannot keep a seat: the
    seat would stay dead and the head would wait for an opinion the gate will
    never read. The class is the one the gate reads (`lot_class.of_lot`): a
    doubt and an unreadable class are sensitive, exactly like the gate.
    """
    try:
        item = work.get(db, int(lot))
        reading = lot_class.of_lot(db, int(lot), cfg=cfg, item=item,
                                   repo=repo, head=str(sha or "").strip())
    except Exception:  # noqa: BLE001 - an unreadable class is a doubt: sensitive
        return True
    if not isinstance(reading, Mapping) or reading.get("doubt"):
        return True
    return str(reading.get("class") or "") == lot_class.SENSITIVE


def _head_votes(cfg, db, lot: int, sha: str, by_name: Mapping,
                *, families: Sequence[str] = ()) -> dict:
    """The verdicts on the exact frozen head, by name, with their family.

    A seat whose reviewer already gave its verdict (`ok` or `blocked`) on the
    frozen head is not lost when its host closes: the gate reads that verdict,
    and a replacement would only owe a second, useless one. Only a verdict on
    that exact commit counts (the full id, or an abbreviation of at least 7
    characters): a verdict on an earlier head, or without a commit, leaves the
    seat to replace. An actor known by an alias also counts under its
    registry name.

    #3369: in a sensitive class the seat is kept only on a verdict the gate
    will actually count, i.e. one carrying its exact #1465 receipt (the gate
    discards an unproven one). Keeping such a seat would leave a dead seat
    that is never replaced.

    #10240: the value is the family the gate reads for that verdict
    (`merge_queue.verdict_family`: exact receipt, else declared harness), ""
    when no family is proven. The drift check needs it to know whether a
    seat's vote still covers the family the mark recorded.
    """
    head = str(sha or "").strip().lower()
    votes: dict = {}
    if not head:
        return votes
    rows = []
    for row in storage.of(db).work.milestones(int(lot), None) or ():
        if row.get("kind") != "verdict":
            continue
        noted = str(row.get("sha") or "").strip().lower()
        if not noted or not (noted == head
                             or (len(noted) >= 7 and head.startswith(noted))):
            continue
        if not str(row.get("actor") or "").strip():
            continue
        rows.append(row)
    if not rows:
        return votes
    from .merge_queue import _exact_verdict_receipt, verdict_family
    exact = _exact_receipts_required(cfg, db, int(lot), head)
    for row in rows:
        actor = str(row.get("actor") or "").strip()
        receipt = None
        if exact and not actor.startswith(work.HUMAN_PREFIX):
            receipt = _exact_verdict_receipt(db, row)
            if receipt is None:
                continue
        try:
            family = str(verdict_family(db, row, families=families,
                                        receipt=receipt) or "").strip().lower()
        except Exception:  # noqa: BLE001 - an unreadable proof proves no family
            family = ""
        votes[actor.casefold()] = family
        primary = str((by_name.get(actor) or {}).get("name") or "").strip()
        if primary:
            votes[primary.casefold()] = family
    return votes


def _head_voters(cfg, db, lot: int, sha: str, by_name: Mapping,
                 *, families: Sequence[str] = ()) -> set:
    """The names whose verdict names the exact frozen head, case-folded (#3367)."""
    return set(_head_votes(cfg, db, lot, sha, by_name, families=families))


def _acquired(name: str, voters: set, by_name: Mapping) -> bool:
    """Whether `name` (or its registry name) is among the head's voters."""
    if name.casefold() in voters:
        return True
    primary = str((by_name.get(name) or {}).get("name") or "").strip()
    return bool(primary) and primary.casefold() in voters


def _voted_family(name: str, votes: Mapping, by_name: Mapping) -> Optional[str]:
    """The family of `name`'s verdict on the head, None when it did not vote."""
    if name.casefold() in votes:
        return votes[name.casefold()]
    primary = str((by_name.get(name) or {}).get("name") or "").strip()
    if primary and primary.casefold() in votes:
        return votes[primary.casefold()]
    return None


#: #10240 : la cause d'un siège mort parce que son tenant a changé de famille.
#: Le préfixe est lu par `reseat` : un siège en dérive est **libéré** quand
#: aucun remplaçant ne se présente, au lieu de rester désigné.
FAMILY_DRIFT_PREFIX = "family changed: "


def _dead_seats(cfg, db, lot: int, freeze: Mapping, payload: Mapping,
                column: Sequence[str], by_name: Mapping,
                closed: set, *, manual: Sequence[str] = (),
                families: Sequence[str] = ()) -> tuple[list, list]:
    """The dead seats of a designation mark, and the ones kept (#3685).

    Only a seat still present in the reviewer column is examined: one the
    pilot removed is history, not a live designation to move. A seat whose
    reviewer is unreachable but has already voted on the exact frozen head is
    kept (#3367). #4757: a seat the pilot re-designated after the mark
    (`manual`, #3602) is no longer the mark's: it is neither moved here, where
    its deadline and same-family guarantees would be lost (`_dead_manual_seats`
    owns it), nor rewritten as kept, which would make it automatic again; the
    reviewer sync preserves it. Returns `(dead, kept)`, `dead` being
    `[(name, why)]` and `kept` `[{"name", "family"}]`.

    #10240: a seat whose tenant now runs under another family is dead too
    (`FAMILY_DRIFT_PREFIX`): the mark recorded a family the agent no longer
    proves. A verdict already rendered under the **recorded** family keeps the
    seat — the gate counts that opinion; a verdict under the new family does
    not cover the recorded seat, so it does not save it. `families` is the
    compiled canon; without it no drift is inferred (an unreadable canon
    proves nothing)."""
    live = {str(name or "").strip() for name in column or ()
            if str(name or "").strip()}
    by_hand = set(manual or ())
    dead: list = []
    kept: list = []
    votes = None
    voters = None
    for reviewer in (payload or {}).get("reviewers") or ():
        name = str((reviewer or {}).get("name") or "").strip()
        if not name or name not in live or name in by_hand:
            continue
        row = by_name.get(name)
        why = _unreachable_reviewer(row, closed)
        recorded = str((reviewer or {}).get("family") or "").strip().lower()
        drift = False
        if not why and families and row is not None and recorded:
            running = rd.live_family(row, families=families)
            if running and running != recorded:
                if votes is None:
                    votes = _head_votes(cfg, db, int(lot),
                                        str((freeze or {}).get("sha") or ""),
                                        by_name, families=families)
                if _voted_family(name, votes, by_name) != recorded:
                    why = "%s%s -> %s" % (FAMILY_DRIFT_PREFIX, recorded, running)
                    drift = True
        if why:
            # A drifted seat is dead by family, not by reachability: a verdict
            # under another family must not keep it.
            if drift:
                dead.append((name, why))
                continue
            if voters is None:
                voters = _head_voters(cfg, db, int(lot),
                                      str((freeze or {}).get("sha") or ""),
                                      by_name)
            if not _acquired(name, voters, by_name):
                dead.append((name, why))
                continue
        kept.append({"name": name,
                     "family": str((reviewer or {}).get("family") or "").strip()})
    return dead, kept


def _removed_seats_from_mark(payload: Mapping, column: Sequence[str]) -> list:
    """The seats a designation mark names but the pilot removed (#3685).

    The live column is authoritative: a name the mark still carries but the
    column no longer does is history, and a recovery must not choose it again
    — even when another seat of the same mark is dead and moves by `reseat`.
    """
    live = {str(name or "").strip() for name in column or ()
            if str(name or "").strip()}
    recorded = {str((row or {}).get("name") or "").strip()
                for row in (payload or {}).get("reviewers") or ()}
    recorded.discard("")
    return sorted(recorded - live)


def _unreachable_lots(db, *, after: int, hosts: Sequence[str],
                      drifted: Sequence[str] = (),
                      scan: int = REASSIGN_SCAN) -> list:
    """Open lots whose reviewer column names an unreachable agent (#3328).

    The filter runs **before** the bounded window: 200 older healthy lots
    cannot hide the 201st whose seat is lost. Each name of the column is
    unnested, so a name absent from the registry is seen even beside a live
    one — the former `r.name = ANY(w.reviewers)` join kept the live row and
    never produced the missing one. A name is reachable when a registry row
    (or one of its aliases) is `execute`, not `stopped`/`dead`/`blocked` and
    not under an `auth_blocked` text (#4491), on a host whose claims are open.

    #10240: `drifted` names the agents whose live family differs from their
    declared one (read from the same registry listing). A lot whose column
    names one is selected even though the agent is reachable: `_dead_seats`
    then compares the seat's recorded family with the live one and only a real
    drift moves the seat.

    The window is ordered by lot id and starts after `after`; the caller
    wraps to 0 at the end and persists the last examined id, so a backlog of
    rows that need no action cannot starve the rows behind it.
    """
    host_sql = ""
    params: list = [int(after)]
    hosts = [str(host).strip() for host in hosts or () if str(host).strip()]
    if hosts:
        host_sql = (" AND r.host NOT IN (%s)"
                    % ", ".join(["%s"] * len(hosts)))
        params.extend(hosts)
    drift_sql = ""
    drifted = [str(name).strip() for name in drifted or () if str(name).strip()]
    if drifted:
        drift_sql = (" OR EXISTS ("
                     "     SELECT 1 FROM unnest(w.reviewers) AS dv(name)"
                     "     WHERE dv.name = ANY(%s))")
        params.append(drifted)
    params.append(int(scan))
    return db.query(
        "SELECT w.id, w.state, w.reviewers FROM work_items w"
        f" WHERE w.state NOT IN ('{lifecycle.DELIVERY_RECORDED}', '{lifecycle.PROMOTED}', '{lifecycle.CLOSED}')"
        "   AND w.reviewers IS NOT NULL AND cardinality(w.reviewers) > 0"
        "   AND w.id > %s"
        "   AND (EXISTS ("
        "     SELECT 1 FROM unnest(w.reviewers) AS rv(name)"
        "     WHERE NOT EXISTS ("
        "       SELECT 1 FROM agent_registry r"
        "       WHERE (r.name = rv.name"
        "              OR rv.name = ANY(coalesce(r.aliases, '{}'::text[])))"
        "         AND r.status NOT IN ('stopped', 'dead', 'blocked')"
        "         AND coalesce(r.status_text, '') NOT LIKE 'auth_blocked%%'"
        "         AND r.mode = 'execute'"
        + host_sql +
        "     )"
        "   )" + drift_sql + ")"
        " ORDER BY w.id ASC LIMIT %s", tuple(params))


#: #3367 : the journal reason of a reseat whose kept seats cover every opinion
COVERED_WHY = ("unreachable seat(s) dropped: the kept seats cover the required"
               " review(s)")
#: #4491 : the journal reason of a reseat whose dead seat is dropped because
#: the merge gate is already open on the frozen head (the two families of the
#: report had rendered their `ok`; only the blocked seat stayed in the
#: designation). Removing it does not withdraw an opinion and sends no mail.
GATE_COVERED_WHY = ("unreachable seat(s) dropped: the required reviews are already"
                    " ok on the frozen head")


class _SeatsMoved(Exception):
    """#3367 : the mark the pass read is no longer the freeze's effective mark."""


class _ForceSuperseded(Exception):
    """#8008 : the mark a forced replay was decided on is no longer effective."""


class _AlreadyNoted(Exception):
    """#3369 : a concurrent pass already journaled this reassignment."""


class _UnreadableInputs(Exception):
    """#3631 : a read the reassignment pass needs could not be made.

    The message names the read (`agents.reachability`, `work_items.unreachable`
    …, so the runner log says WHICH query lost the pass) and carries the
    driver's statement detail when the failure is a statement timeout.
    """


def _named_read(name: str, call):
    """Run `call`, naming the read on failure (`_UnreadableInputs`)."""
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - the caller reports and skips
        raise _UnreadableInputs(
            "%s: %s" % (name, db_mod.timeout_detail(exc))) from exc


def _reassign_prefix(lot: int, freeze_id: int, dead: Sequence[tuple]) -> str:
    """The journal prefix that makes one reassignment pass idempotent (#3328).

    It names the examined dead seats, so a later loss of a replacement is a
    new reassignment while a pass that cannot replace the same names never
    loops.
    """
    return "%s%d:%d:%s:" % (REASSIGN_PREFIX, int(lot), int(freeze_id),
                            ",".join(sorted(name for name, _why in dead or ())))


def _reassign_note(lot: int, freeze_id: int, dead: Sequence[tuple], tail: str,
                   kept: Sequence[str] = (), *,
                   label: str = "unreachable") -> str:
    """The journal note of a reassignment, shared by every outcome (#3369).

    `label` says why the seats move: `unreachable` for a lost host/agent,
    `unusable` for a seat whose tenant changed family (#10240)."""
    why_text = "; ".join("%s (%s)" % (name, why) for name, why in dead or ())
    if kept:
        tail += "; kept: %s" % ", ".join(kept)
    return ("%s reviewer(s) %s: %s; %s"
            % (_reassign_prefix(lot, freeze_id, dead), label, why_text, tail))


class _ReseatPort(_ForcedPort):
    """#3367 : the port of a reassignment, which replaces only the dead seats.

    `kept` (live seats, and seats whose verdict is acquired on the frozen head)
    stays in the written mark, before the replacements, and receives no new
    mail. Under the lock of the lot row, the effective mark must still be the
    one the pass read (`mark_id`): a concurrent pass (another host) that
    already moved the seats makes this one write nothing. Every seat the pass
    examined (kept and dead) must also still be in the reviewer column: a
    pilot's `work reviewer --remove` writes no mark, and `prepare` can take
    seconds, so a removal in that window would otherwise be written back
    (review of impl-02 on #3367). #3685: a seat the mark names but the pilot
    removed (`excluded`) is never selected again; a selection that still
    names it after a concurrent removal refuses the write instead of
    resurrecting the seat. Without a
    replacement (`waiting`), no **designation** mark is written: a waiting mark
    would retire the live seats from the column, so the designation stays as
    it is. The journal note of that waiting outcome is written under this same
    lock (#3369), before the caller alerts the pilot, so a second host's
    concurrent pass sees it and sends nothing.

    #10240 : `release` is the exception. A seat that died from a **family
    change** (`FAMILY_DRIFT_PREFIX`) cannot render the recorded family's
    opinion, so keeping it designated would wait forever. The waiting mark is
    then written: it names the kept seats (and the partial replacements the
    selection could still provide), and the column drops the drifted seat.
    """

    def __init__(self, port, *, kept: Sequence[Mapping], mark_id: int,
                 dead: Sequence[str] = (),
                 excluded: Sequence[str] = (), release: bool = False) -> None:
        super().__init__(port)
        self.kept = [{"name": str((seat or {}).get("name") or "").strip(),
                      "family": str((seat or {}).get("family") or "").strip()}
                     for seat in kept or () if str((seat or {}).get("name") or "").strip()]
        self.mark_id = int(mark_id)
        self.release = bool(release)
        self.seats = ({seat["name"] for seat in self.kept}
                      | {str(name or "").strip() for name in dead or ()
                         if str(name or "").strip()})
        self.excluded = {str(name or "").strip() for name in excluded or ()
                         if str(name or "").strip()}

    def commit(self, lot: int, **kwargs) -> dict:
        db = self.port.db
        freeze = dict(kwargs.get("freeze") or {})
        rows = db.query("SELECT reviewers FROM work_items WHERE id = %s"
                        " FOR NO KEY UPDATE", (int(lot),))
        effective = _effective_mark(db, int(lot), int(freeze.get("id") or 0))
        if effective is None or int(effective[0]) != self.mark_id:
            raise _SeatsMoved("the designation of freeze #%s moved during the pass:"
                              " nothing written" % (freeze.get("id"),))
        column = {str(name or "").strip()
                  for name in ((rows[0].get("reviewers") if rows else None) or ())}
        gone = sorted(self.seats - column)
        if gone:
            raise _SeatsMoved("reviewer column changed during the pass (%s no longer"
                              " designated): nothing written" % ", ".join(gone))
        if kwargs.get("state") == rd.WAITING:
            if not self.release:
                return {"state": rd.WAITING,
                        "required": int(kwargs.get("required") or 0),
                        "reviewers": [], "missing": int(kwargs.get("missing") or 0),
                        "why": str(kwargs.get("why") or ""), "freeze": freeze}
            # #10240 : libération. La marque d'attente nomme les sièges gardés
            # et les remplaçants partiels déjà pourvus ; le siège en dérive
            # n'y figure plus. L'avis de capacité est remplacé par l'alerte
            # de `reseat` (une seule parole au pilote).
            names = {seat["name"] for seat in self.kept}
            kwargs["reviewers"] = self.kept + [
                dict(row) for row in kwargs.get("reviewers") or ()
                if str((row or {}).get("name") or "").strip() not in names]
            kwargs["messages"] = [message for message in kwargs.get("messages") or ()
                                  if not (message or {}).get("capacity")]
            out = super().commit(lot, **kwargs)
            out["released"] = True
            return out
        names = {seat["name"] for seat in self.kept}
        kwargs["reviewers"] = self.kept + [
            dict(row) for row in kwargs.get("reviewers") or ()
            if str((row or {}).get("name") or "").strip() not in names]
        chosen = {str((row or {}).get("name") or "").strip()
                  for row in kwargs.get("reviewers") or ()}
        clash = sorted(self.excluded & chosen)
        if clash:
            raise _SeatsMoved("reviewer column changed during the pass (%s removed)"
                              " nothing written" % ", ".join(clash))
        return super().commit(lot, **kwargs)


def _reseat_alert(db, item: Mapping, freeze: Mapping, notify: str,
                  kept: Sequence[Mapping], dead: Sequence[tuple], out: Mapping,
                  threads: list, *, released: bool = False) -> None:
    """Tells the pilot that a lost seat has no replacement (#3367)."""
    if not notify or registry.get(db, notify) is None:
        return
    from . import mail

    lot = int((item or {}).get("id") or 0)
    if released:
        title = ("Reviewer seat released after a family change"
                 " (canon §2, #10240).")
        tail = [
            "The seat(s) changed family under the recorded designation, so they no",
            "longer hold that family's review. The designation was released: the",
            "seat(s) are out of the reviewer column, the kept seats stay. A request",
            "already sent is not withdrawn; a verdict still counts for the family",
            "its exact receipt names.",
            "To give the seat to another reviewer:",
        ]
    else:
        title = "Unreachable reviewer seat without a replacement (canon §2, #3328/#3367)."
        tail = [
            "The designation is unchanged: the unreachable reviewer keeps its request",
            "and reviews when its host comes back. To move the seat now:",
        ]
    body = "\n".join([
        title,
        "",
        "Lot: #%s \"%s\"" % (lot, " ".join(str((item or {}).get("title") or "").split())),
        "- Freeze: frozen milestone %s." % _freeze_label(freeze),
        "- %s: %s." % ("Released" if released else "Unreachable",
                       "; ".join("%s (%s)" % (name, why) for name, why in dead)),
        "- Kept: %s." % (", ".join(seat["name"] for seat in kept) or "none"),
        "- No replacement: %s" % (out.get("why") or "no eligible reviewer"),
        "",
    ] + tail + ["  ameesh work reviewer %d <agent>" % lot])
    mail.send(db, SENDER, notify, body, work_item_id=str(lot),
              payload={"review_designation": {
                  "lot": lot, "freeze": int((freeze or {}).get("id") or 0),
                  "sha": str((freeze or {}).get("sha") or ""),
                  "state": rd.WAITING, "reassign": True,
                  **({"released": True} if released else {})}},
              after_commit=threads)


def _gate_open(cfg, db, lot: int, freeze: Mapping) -> bool:
    """#4491: is the merge gate already open on this frozen head?

    The report's two lots had their two independent `ok` on the head while the
    only remaining seat was a blocked reviewer: the seat no longer held a
    review, it only kept `progress` in "waiting: verdict by <blocked>". The
    gate is the reference for that fact — it proves the opinions independent,
    with their exact receipts (#1468/#2928) — so this helper reuses it instead
    of re-reading verdicts locally. An unreadable gate is `False`: the caller
    replaces the seat as before, never drops it on a doubt.
    """
    from . import merge_queue
    try:
        item = work.get(db, int(lot))
        if not item:
            return False
        marks = storage.of(db).work.milestones(int(lot), None) or ()
        gate = merge_queue.review_gate_for_item(db, cfg, item, marks)
    except Exception:  # noqa: BLE001 - an unreadable gate is not an admission
        return False
    return bool(isinstance(gate, Mapping) and gate.get("ok"))


def reseat(cfg, db, lot: int, *, freeze: Mapping, kept: Sequence[Mapping],
           dead: Sequence[tuple], mark_id: int,
           excluded: Sequence[str] = ()) -> dict:
    """Replaces only the dead seats of a freeze's designation (#3367).

    `reassign_unreachable` used to replay the whole designation (`force`): a
    live reviewer could lose its seat to a less loaded agent of its family, and
    a seat whose verdict was already acquired on the frozen head was handed to
    someone else. Here the `kept` seats count like manual seats, only the
    missing ones are selected and mailed, and the new mark names the kept
    seats then the replacements. When the kept seats already cover the
    required opinions, the dead seats are simply dropped (no mail). #4491: the
    same drop happens when the **merge gate is already open** on the head —
    the missing opinions were rendered by other agents, and the blocked seat
    must not keep the lot waiting; this case sends no mail either.

    #3685: `excluded` names the seats the mark records but the pilot removed.
    They are never candidates again, even when the same mark has a dead seat to
    move (#3328/#3367); the port refuses a write that would bring one back.

    Nothing is written when the replay cannot conclude: a head or policy that
    cannot be read, no review due, or a freeze that moved returns the outcome
    with the designation untouched — the former replay cleared the whole
    column in that case. Without a replacement, the designation is unchanged
    and the pilot gets one alert, its journal note written under the lot lock
    before the mail (#3369).

    #10240: seats dead from a **family change** (`FAMILY_DRIFT_PREFIX`) are
    the exception to "unchanged": without a replacement the port writes a
    waiting mark and the column drops them (released), because such a seat
    cannot render the recorded family's opinion. The pilot is told.
    """
    freeze = dict(freeze or {})

    def unchanged(state: str, why: str) -> dict:
        return {"state": state, "reviewers": [], "freeze": freeze, "why": why}

    if not _SHA_TEXT.fullmatch(str(freeze.get("sha") or "").strip().lower()):
        return unchanged("unavailable", "freeze #%s names %r, not a full commit id"
                         % (freeze.get("id"), str(freeze.get("sha") or "")))
    item = work.get(db, int(lot)) or {"id": int(lot), "state": "", "title": "",
                                      "app": ""}
    if _effective_waiver(db, item):
        return unchanged("manual", "manual waiver (-none)")
    threads = _threads()
    try:
        inputs = prepare(cfg, db, int(lot), freeze=freeze)
        if isinstance(inputs, Unavailable):
            return unchanged("unavailable", inputs.why)
        if inputs.policy.required == 0:
            return unchanged(rd.NONE, _none_why(inputs))
        excluded_names = {str(name or "").strip() for name in excluded or ()
                          if str(name or "").strip()}
        if excluded_names:
            inputs = dataclasses.replace(
                inputs,
                candidates=[candidate for candidate in inputs.candidates
                            if str(getattr(candidate, "name", "") or "").strip()
                            not in excluded_names])
        # #4491: the required opinions may already be rendered on this head by
        # other agents (the report: two families ok, only the blocked seat
        # left). The gate is the reference; when it is open the dead seat is
        # dropped, not replaced, and no request is mailed.
        gate_open = _gate_open(cfg, db, int(lot), freeze)
        # #10240 : un siège mort par changement de famille ne peut pas rendre
        # l'avis de la famille enregistrée ; sans remplaçant, il est libéré au
        # lieu de rester désigné.
        release = any(str(why).startswith(FAMILY_DRIFT_PREFIX)
                      for _name, why in dead or ())
        with db.transaction() as tx:
            port = _ReseatPort(pg.PgPort(tx, after_commit=threads, at_freeze=False),
                               kept=kept, mark_id=mark_id,
                               dead=[name for name, _why in dead or ()],
                               excluded=sorted(excluded_names),
                               release=release)
            if gate_open:
                out = {"state": "manual", "freeze": freeze,
                       "required": int(getattr(inputs.policy, "required", 0) or 0),
                       "reviewers": [], "missing": 0, "why": GATE_COVERED_WHY}
            else:
                out = _selection(inputs, port, kept=port.kept)
            if out.get("state") == "manual" and (port.kept or gate_open):
                # #10413 (R4) : ce commit direct ne passe pas par
                # `_TracedPort` ; le port reprend la pointe figée du gel.
                out = port.commit(
                    int(lot), freeze=dict(out.get("freeze") or freeze,
                                          target_tip=getattr(inputs, "target_tip", "")),
                    required=int(out.get("required") or 0), state=rd.DESIGNATED,
                    reviewers=(), missing=0,
                    why=GATE_COVERED_WHY if gate_open else COVERED_WHY,
                    authors=inputs.authors,
                    policy_ref=inputs.policy.ref, notify=inputs.notify, messages=(),
                    unknown_authors=inputs.unknown_authors,
                    risk_trace=risk_trace(inputs))
            if out.get("state") == rd.DESIGNATED:
                _sync_reviewers(tx, item, freeze,
                                [r.get("name") for r in out.get("reviewers") or ()])
            elif out.get("state") == rd.WAITING and out.get("released"):
                # #10240 : la marque d'attente est déjà écrite ; la colonne
                # oublie le siège libéré et garde les sièges nommés.
                _sync_reviewers(tx, item, freeze,
                                [r.get("name") for r in out.get("reviewers") or ()])
                tail = ("seat(s) released from the designation: they cannot"
                        " render the recorded family; no replacement: %s"
                        % (out.get("why") or "waiting"))
                storage.of(tx).work.note(
                    int(lot), str(item.get("state") or ""),
                    _reassign_note(int(lot), int(freeze.get("id") or 0), dead, tail,
                                   [seat["name"] for seat in port.kept],
                                   label="unusable"),
                    SENDER)
                _reseat_alert(tx, item, freeze, inputs.notify, port.kept, dead, out,
                              threads, released=True)
                out["noted"] = True
            elif out.get("state") == rd.WAITING:
                # #3369: a waiting outcome writes no designation mark (it would
                # retire the live seats from the column), so the journal note
                # is its only dedup mark. It is written **under the lot lock**
                # taken by the port's commit, before the pilot's alert: a
                # concurrent pass on another host then sees it and stays
                # silent instead of alerting and noting twice.
                if storage.of(tx).work.events_noted(
                        _reassign_prefix(lot, int(freeze.get("id") or 0), dead),
                        float(freeze.get("at_ts") or 0.0), ids=[int(lot)]):
                    raise _AlreadyNoted(
                        "the waiting alert of freeze #%s was already journaled"
                        " by a concurrent pass: nothing written"
                        % (freeze.get("id"),))
                tail = ("no replacement: %s; designation unchanged"
                        % (out.get("why") or "waiting"))
                storage.of(tx).work.note(
                    int(lot), str(item.get("state") or ""),
                    _reassign_note(int(lot), int(freeze.get("id") or 0), dead, tail,
                                   [seat["name"] for seat in port.kept]),
                    SENDER)
                _reseat_alert(tx, item, freeze, inputs.notify, port.kept, dead, out,
                              threads)
                out["noted"] = True
        _drain(db, threads)
        return out
    except (_AlreadyNoted, _SeatsMoved, rd.StaleFreeze) as exc:
        return unchanged("stale", str(exc))
    except rd.DesignationError as exc:
        return unchanged("unavailable", str(exc))


#: #4757 : journal prefix of the manual seats a pass examined on a freeze
#: (`<lot>:<freeze>:`). The prefix carries no name: decision mesh-design of
#: 30/10 14:4xZ allows **one** attempt per freeze, whatever its outcome.
MANUAL_RESEAT_PREFIX = "review-designation-manual-reseat:"


def _manual_reseat_prefix(lot: int, freeze_id: int) -> str:
    return "%s%d:%d:" % (MANUAL_RESEAT_PREFIX, int(lot), int(freeze_id))


def _manual_designator(db, lot: int, name: str) -> str:
    """Who wrote the latest `reviewer <name> designated` line (#4757), or "".

    The same authority as `_manual_designations`: a free note copying the
    words is not a designation, and its writer is not told anything."""
    line = "reviewer %s designated" % name
    try:
        events = storage.of(db).work.events_noted(line, 0.0, ids=[int(lot)]) or []
    except Exception:  # noqa: BLE001 - unreadable journal: no designator
        return ""
    best = (0, "")
    for event in events:
        if str((event or {}).get("note") or "").strip() != line:
            continue
        actor = str((event or {}).get("actor") or "").strip()
        if not _designation_authority(db, actor):
            continue
        try:
            row_id = int((event or {}).get("id") or 0)
        except (TypeError, ValueError):
            continue
        if row_id > best[0]:
            best = (row_id, actor)
    return best[1]


def _dead_manual_seats(cfg, db, item: Mapping, freeze: Mapping,
                       by_name: Mapping, closed: set, *,
                       now: Optional[float] = None) -> list:
    """The manual seats the pass may hand over (#4757), `[(name, why)]`.

    Decision mesh-design of 30/10 14:4xZ, conditions 1 to 3: the reviewer is
    unreachable for `_unreachable_reviewer` (the `blocked` budget pause
    included, its « until » hour never read), the §9 `green_verdict` deadline
    has passed since the designation on this head (the latest of the freeze
    and the manual line, the start `_owed_read` gives the §9 clock), and the
    reviewer has no verdict on the frozen head. `_manual` decides what is
    manual: a name a mark carries, re-designated by hand after it (#3602), is
    a manual seat here and is left alone by `_dead_seats`.
    """
    lot = int((item or {}).get("id") or 0)
    names = _manual(db, item)
    if not names:
        return []
    lines = _manual_designations(db, lot)
    if lines is None:
        return []
    step = slo_mod.step_of("green_verdict")
    target = slo_mod.target_s(
        step, critical=int((item or {}).get("priority") or 0) == 1)
    now = time.time() if now is None else float(now)
    try:
        frozen_at = float((freeze or {}).get("at_ts") or 0.0)
    except (TypeError, ValueError):
        return []
    dead: list = []
    voters = None
    for name in names:
        if name not in lines:
            continue
        why = _unreachable_reviewer(by_name.get(name), closed)
        if not why:
            continue
        since = max(frozen_at, float(lines[name][1] or 0.0))
        if not since or now - since < target:
            continue
        if voters is None:
            voters = _head_voters(cfg, db, lot, str((freeze or {}).get("sha") or ""),
                                  by_name)
        if _acquired(name, voters, by_name):
            continue
        dead.append((name, why))
    return dead


def _head_families(inputs: "Inputs") -> set:
    """The families of the authors and correctors of the frozen head (#4757)."""
    return rd.families_of(inputs.authors)[1] | rd.families_of(inputs.correctors)[1]


def _no_provable_replacement(inputs: "Inputs") -> str:
    """Why no replacement can prove its independence on this head, or "" (#4757).

    The guard of the automatic path (`rd.apply`, `_manual_covers`): an unknown
    commit provenance or an author of unknown family makes every family doubtful."""
    if inputs.unknown_authors or rd.unknown_families(inputs.authors) \
            or rd.unknown_families(inputs.correctors):
        return "author provenance unknown"
    return ""


def _same_family_replacement(inputs: "Inputs", family: str,
                             taken: set) -> Optional[str]:
    """An available candidate of `family` for a manual seat (#4757), or None.

    Condition 4 of the decision: the manual choice serves the family coverage
    first, so the replacement is of the **same** family, never another one.
    The authors and correctors of the head, their families (a replacement of
    those proves no independence, like `_manual_seats`), the seats already in
    the column and the pilot's removals are excluded; the least loaded then
    the name decide, like the selection inside a family."""
    forbidden = set(taken) | rd.names_of(inputs.authors) | rd.names_of(inputs.correctors)
    family = str(family or "").strip().lower()
    eligible = [candidate for candidate in inputs.candidates or ()
                if candidate.eligible(forbidden_names=forbidden,
                                      forbidden_families=_head_families(inputs),
                                      families={family})]
    if not family or not eligible:
        return None
    eligible.sort(key=lambda c: (c.load, c.name))
    return eligible[0].name


def _reachable_recipient(db, name: str) -> bool:
    """A registry row that is not retired: agent-mail can deposit (#4757)."""
    if not name:
        return False
    row = registry.get(db, name)
    return row is not None and not rd.is_retired(row)


def _manual_reseat_recipient(db, designator: str, notify: str) -> str:
    """The designator of the seat, else the live pilot, else nobody (#4757).

    A retired agent reads as absent: `mail.send` would refuse it."""
    for name in (designator, notify):
        if _reachable_recipient(db, str(name or "").strip()):
            return str(name).strip()
    return ""


def _manual_reseat_alert(db, item: Mapping, freeze: Mapping, recipient: str,
                         moves: Sequence[tuple], threads: list) -> str:
    """Tells the designator what the pass did with its manual seat (#4757).

    Best effort, under a savepoint: a refused deposit never rolls back the
    seat moves nor the once-per-freeze note. Returns why the mail was not
    deposited, or ""."""
    if not recipient:
        return "no reachable designator or pilot"
    from datetime import datetime, timezone
    from . import accounts, mail

    lot = int((item or {}).get("id") or 0)
    lines = []
    for name, why, family, replacement, kept in moves:
        if replacement:
            lines.append("- %s (%s, family %s) → %s, same family."
                         % (name, why, family or "?", replacement))
        else:
            lines.append("- %s (%s, family %s): %s, the seat is kept."
                         % (name, why, family or "?", kept))
            # #7437: the host-local pause label is not a usable deadline for
            # the designator; its @epoch marker is portable across hosts.
            row = registry.get(db, name) or {}
            status = str(row.get("status_text") or "")
            deadline = accounts.pause_deadline(status)
            if deadline is not None:
                resume = datetime.fromtimestamp(deadline, timezone.utc).isoformat().replace("+00:00", "Z")
                qualifier = (" — estimation (plafond de rythme)"
                             if "pace cap" in status.lower() else "")
                lines.append("  Reprise annoncée : %s%s." % (resume, qualifier))
    body = "\n".join([
        "Unreachable manual reviewer seat past its review deadline (canon §2, §9;"
        " #4757, decision of the design role, 30/10).",
        "",
        "Lot: #%s \"%s\"" % (lot, " ".join(str((item or {}).get("title") or "").split())),
        "- Freeze: frozen milestone %s." % _freeze_label(freeze),
        *lines,
        "",
        "This pass runs once per freeze. To choose another reviewer:",
        "  ameesh work reviewer %d <agent>" % lot,
    ])
    queued = len(threads)
    db.execute("SAVEPOINT review_designation_manual_reseat_mail")
    try:
        mail.send(db, SENDER, recipient, body, work_item_id=str(lot),
                  payload={"review_designation": {
                      "lot": lot, "freeze": int((freeze or {}).get("id") or 0),
                      "sha": str((freeze or {}).get("sha") or ""),
                      "manual_reseat": [{"name": name, "replacement": replacement}
                                        for name, _why, _family, replacement, _kept in moves]}},
                  after_commit=threads)
    except Exception as exc:  # noqa: BLE001 - a mail never undoes the seat
        db.execute("ROLLBACK TO SAVEPOINT review_designation_manual_reseat_mail")
        db.execute("RELEASE SAVEPOINT review_designation_manual_reseat_mail")
        del threads[queued:]
        return "mail to %s refused: %s: %s" % (recipient, type(exc).__name__,
                                               str(exc)[:200])
    db.execute("RELEASE SAVEPOINT review_designation_manual_reseat_mail")
    return ""


def reseat_manual(cfg, db, lot: int, *, freeze: Mapping,
                  excluded: Sequence[str] = ()) -> dict:
    """Hands the dead manual seats of a freeze to their family (#4757).

    Decision mesh-design of 30/10 14:4xZ, amending #3328 (which left every
    manual seat to the pilot): the seats are those of `_dead_manual_seats`
    (conditions 1 to 3), read **under the lot lock** with the registry of that
    instant: a pilot's gesture, a verdict or a return made while `prepare` ran
    is not overridden by what the pass saw before it. Each seat goes to an
    available reviewer of the **same** family (4), written like the pilot's
    gesture (`reviewer X designated` by the system, then `reviewer X removed`)
    so the replacement stays a manual seat across freezes; the replacement
    gets the usual request and the removed seat's undelivered request is
    settled. Without a same-family reviewer whose independence is proven, the
    seat stays. Either way the attempt is journaled once per freeze under the
    lot lock, and the designator (else the pilot; a retired one reads as
    absent) gets one mail (5), best effort: a refused deposit is noted and
    never undoes the move. The assignee is never a replacement (#705), and a
    refused designation keeps that seat only. A lot
    that left `qa`, a newer freeze, a seat no longer dead, or an attempt
    already noted writes nothing (`stale`).
    """
    freeze = dict(freeze or {})
    lot = int(lot)
    freeze_id = int(freeze.get("id") or 0)

    def outcome(state: str, why: str, **extra) -> dict:
        return {"state": state, "freeze": freeze, "why": why, **extra}

    threads = _threads()
    moves: list = []
    try:
        inputs = prepare(cfg, db, lot, freeze=freeze)
        if isinstance(inputs, Unavailable):
            return outcome("unavailable", inputs.why)
        families = inputs.policy.families
        unprovable = _no_provable_replacement(inputs)
        forbidden_families = _head_families(inputs)
        with db.transaction() as tx:
            locked = tx.query(
                "SELECT state, reviewers FROM work_items WHERE id = %s"
                " FOR NO KEY UPDATE", (lot,))
            if not locked or locked[0].get("state") != lifecycle.QA:
                return outcome("stale", "lot #%d is not in qa" % lot)
            latest = _latest_freeze(tx, lot)
            if latest is None or int(latest["id"]) != freeze_id:
                return outcome("stale", "freeze #%d is no longer the latest" % freeze_id)
            prefix = _manual_reseat_prefix(lot, freeze_id)
            if storage.of(tx).work.events_noted(
                    prefix, float(freeze.get("at_ts") or 0.0), ids=[lot]):
                return outcome("stale", "already examined on freeze #%d" % freeze_id)
            column = [str(name or "").strip() for name in locked[0].get("reviewers") or ()]
            taken = set(column) | {str(name or "").strip() for name in excluded or ()}
            # A pilot's removal on this freeze stays respected: the removed
            # name is never brought back as a replacement.
            for event in storage.of(tx).work.events_noted(
                    "reviewer ", float(freeze.get("at_ts") or 0.0), ids=[lot]) or ():
                note = str((event or {}).get("note") or "").strip()
                if note.endswith(" removed") \
                        and _designation_authority(tx, (event or {}).get("actor")):
                    taken.add(note[len("reviewer "):-len(" removed")].strip())
            item = work.get(tx, lot) or {"id": lot, "title": "", "state": lifecycle.QA}
            # The assignee can never review its own lot (#705): it is not a
            # replacement, read under the lock like the column.
            assignee = str(item.get("assignee") or "").strip()
            if assignee:
                taken.add(assignee)
            listing = storage.of(tx).agents.reachability()
            if not listing:
                return outcome("unavailable", "registry unreadable or empty")
            for name, why in _dead_manual_seats(
                    cfg, tx, item, latest, _reviewer_rows(listing),
                    alert_briefs.claims_closed_hosts(tx)):
                # The reachability rows carry no harness (#3631): the family
                # is read on the full registry row, like the selection's.
                family = rd.live_family(registry.get(tx, name) or {}, families=families)
                replacement = None if unprovable \
                    else _same_family_replacement(inputs, family, taken)
                kept = unprovable or (
                    "family %s wrote this head" % family if family in forbidden_families
                    else "no %s reviewer available" % (family or "known-family"))
                designator = _manual_designator(tx, lot, name)
                if replacement:
                    taken.add(replacement)
                    # Add before removing: the column is never empty. A
                    # refused write (nothing written, #705) keeps this seat
                    # like a missing replacement; the other seats still move.
                    if storage.of(tx).work.designate_reviewer(
                            lot, replacement, actor=SENDER,
                            event="reviewer %s designated" % replacement) is None:
                        kept = "replacement %s refused" % replacement
                        replacement = None
                    else:
                        storage.of(tx).work.designate_reviewer(
                            lot, name, actor=SENDER, remove=True,
                            event="reviewer %s removed" % name)
                moves.append((name, why, family, replacement, kept, designator))
            if not moves:
                return outcome("stale", "no manual seat is dead under the lock")
            storage.of(tx).work.note(
                lot, lifecycle.QA,
                "%s manual seat(s) unreachable past the review deadline: %s"
                % (prefix, "; ".join(
                    "%s (%s) %s" % (name, why,
                                    "→ %s" % replacement if replacement
                                    else "kept: %s" % kept)
                    for name, why, _family, replacement, kept, _who in moves)),
                SENDER)
            by_recipient: dict = {}
            for name, why, family, replacement, kept, designator in moves:
                recipient = _manual_reseat_recipient(tx, designator, inputs.notify)
                by_recipient.setdefault(recipient, []).append(
                    (name, why, family, replacement, kept))
            for recipient, told in by_recipient.items():
                refused = _manual_reseat_alert(tx, item, freeze, recipient, told, threads)
                if refused:
                    storage.of(tx).work.note(
                        lot, lifecycle.QA,
                        "%s designator not told (%s): %s"
                        % (prefix, ", ".join(name for name, *_rest in told), refused),
                        SENDER)
        _drain(db, threads)
    except (rd.DesignationError, work.WorkError) as exc:
        return outcome("unavailable", str(exc))
    item = work.get(db, lot) or {"id": lot}
    for name, _why, _family, replacement, _kept, _who in moves:
        if not replacement:
            continue
        work._reviewer_request(db, item, replacement, SENDER, cfg=cfg)
        work._settle_reviewer_requests(cfg, db, item, name, SENDER)
    replaced = [(name, replacement) for name, _w, _f, replacement, _k, _d in moves
                if replacement]
    return outcome(rd.DESIGNATED if replaced else rd.WAITING,
                   "manual seat(s) reseated" if replaced
                   else "no same-family replacement",
                   replaced=replaced,
                   kept=[name for name, _w, _f, replacement, _k, _d in moves
                         if not replacement])


def reassign_unreachable(cfg, db, *, limit: int = RETRY_LIMIT) -> dict:
    """Replays the designation of a lot whose reviewer became unreachable.

    #3328 : the freeze hook now excludes a closed host, but a designation
    written before the host was lost keeps a dead seat: the request sits in a
    mailbox nobody will read, and the freeze waits for a verdict that cannot
    come. On the next runner pass, an open lot whose **effective automatic**
    mark of its latest freeze names an unreachable reviewer gets that seat
    replaced on the same freeze (`reseat`), with the usual selection, else the
    pilot's alert and the designation unchanged. The seat is journaled once per
    `(freeze, unreachable names)`: a replacement that later dies is a new loss
    and is handled again; a pass that cannot replace the same names does not
    loop.

    #3685 : a transient read failure (frozen head or policy unreadable) writes
    no consuming note. It is journaled under `REASSIGN_RETRY_PREFIX` and
    retried on the next pass, at most `REASSIGN_RETRY_MAX` times; only a
    replacement or an explicit "no candidate" consumes the `(freeze, names)`
    mark. The failure **after** the last retry consumes it with a note that
    leaves the seat to the pilot (so `REASSIGN_RETRY_MAX` retries then one
    final read), so an unreadable head cannot loop or disappear silently.

    #3367 : only the dead seats move. A live seat is never replaced, and an
    unreachable reviewer whose verdict is acquired on the exact frozen head
    keeps its seat (`_head_voters`): the 15:54Z pass of 24/10 had re-designated
    the whole set of 10 lots whose two families had already approved the head.

    #3369 : in a sensitive class a seat is kept only on a verdict that carries
    the exact #1465 receipt the gate requires; a waiting outcome writes its
    journal note under the lot lock, so two concurrent hosts alert once.

    #4491 : a long `blocked` reviewer (the runner's marked authentication,
    host, database or account pause) and a row whose `status_text` starts with
    `auth_blocked` are unreachable like a stopped agent: the seat is dropped
    when the kept seats cover the required reviews, otherwise replaced by an
    available agent. The freeze selection reads the same `is_blocked_pause`
    and `auth_blocked` prefix, so the two never disagree; the account's
    short-window pause keeps its seat on both sides (#3876).

    #4757 (decision mesh-design of 30/10 14:4xZ, amending the #3328 contract
    that left every manual seat to the pilot): on a lot in `qa`, a **manual**
    seat whose reviewer is unreachable, whose §9 `green_verdict` deadline has
    passed since its designation on the head and who has no verdict on it is
    handed to an available reviewer of the **same** family (`reseat_manual`),
    once per freeze, journaled, with a mail to its designator; without such a
    reviewer the seat stays and the designator is told. The automatic seats
    of the same lot are then examined as before.

    #10240 : a seat whose tenant now runs under another family (declared codex,
    live session deepseek) is examined too, even though the agent is
    reachable. `_dead_seats` compares the mark's recorded family with
    `review_designation.live_family`; an opinion already rendered under the
    recorded family keeps the seat, one rendered under the new family does
    not. A drifted seat is replaced like an unreachable one, or **released**
    (waiting mark, column drops it) when no replacement exists — it cannot
    render the recorded family's review, so keeping it designated would wait
    forever. The prefilter (`_unreachable_lots(drifted=…)`) reads the agents
    whose live family differs from their declared one; a canon that cannot be
    read proves no drift.

    The pass reads only machine evidence (registry, host lifecycle, journal)
    and never raises: the runner logs the summary. It does not touch a manual
    designation before its deadline, a name the pilot already removed from the reviewer column, a
    carried verdict mark, a waiting mark, or a lot where the mark belongs to an
    older freeze. A registry or journal read failure skips the pass instead of
    moving seats on a doubt.
    """
    out = {"examined": 0, "reassigned": 0, "waiting": 0, "released": 0,
           "retried": 0,
           "exhausted": 0, "skipped": 0, "manual_reseated": 0, "manual_kept": 0,
           "errors": [], "summary": ""}
    try:
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        limit = RETRY_LIMIT
    cursor = _read_cursor(cfg, REASSIGN_CURSOR)
    try:
        from .storage.postgres.work import has_reviewers
        if not _named_read("work_items.reviewers", lambda: has_reviewers(db)):
            out["summary"] = "no reviewer column: nothing to reassign"
            return out
        # #3631 : six colonnes suffisent (joignabilité), au lieu de la vue
        # d'observabilité complète que la base commune faisait expirer.
        listing = _named_read(
            "agents.reachability", lambda: storage.of(db).agents.reachability())
        if not listing:
            out["summary"] = "registry unreadable or empty: no reassignment"
            return out
        by_name = _reviewer_rows(listing)
        # #10240 : les agents dont la famille **vivante** (harnais de session)
        # diffère de la famille déclarée. C'est un préfiltre : `_dead_seats`
        # compare la famille enregistrée du siège à la vivante. Un canon
        # illisible ne prouve aucune dérive, la passe garde son cours.
        try:
            from . import review_lot
            families = review_lot.compiled_families(db)
        except Exception:  # noqa: BLE001 - aucune preuve de dérive
            families = ()
        drifted: list[str] = []
        if families:
            from .review_lot import family_of
            for name, agent_row in by_name.items():
                declared = family_of(str(agent_row.get("harness") or ""), families)
                running = rd.live_family(agent_row, families=families)
                if declared and running and declared != running:
                    drifted.append(name)
        closed = _named_read(
            "alert_briefs.claims_closed_hosts",
            lambda: alert_briefs.claims_closed_hosts(db))
        hosts = [str(host).strip() for host in closed if str(host).strip()]
        # #3328 (relecture) : le filtre est dans la requête, AVANT la fenêtre
        # bornée. Les 200 lots anciens sains ne peuvent plus masquer le 201e
        # dont le siège est perdu ; le curseur fait avancer une passe dont les
        # lignes examinées ne demandent rien, puis se replie une fois au bout.
        rows = _named_read(
            "work_items.unreachable",
            lambda: _unreachable_lots(db, after=cursor, hosts=hosts,
                                      drifted=drifted))
        if not rows and cursor:
            cursor = 0
            rows = _named_read(
                "work_items.unreachable",
                lambda: _unreachable_lots(db, after=0, hosts=hosts,
                                          drifted=drifted))
        if not rows:
            if cursor:
                # The queue is empty: the next pass starts at the oldest lot
                # again instead of re-reading an exhausted window.
                _write_cursor(cfg, REASSIGN_CURSOR, 0)
            out["summary"] = "no unreachable evidence"
            return out
    except _UnreadableInputs as exc:
        # #3631 : la passe nomme la lecture qui a expiré (et la requête, quand
        # le pilote l'a portée) au lieu de perdre 639 passes en silence.
        out["errors"].append(str(exc))
        out["summary"] = "no reassignment: inputs unreadable"
        return out
    except Exception as exc:  # noqa: BLE001 - the pass never breaks the caller
        out["errors"].append("%s: %s" % (type(exc).__name__, str(exc)[:200]))
        out["summary"] = "no reassignment: inputs unreadable"
        return out
    attempted = 0
    last = cursor
    for row in rows or ():
        try:
            lot = int(row.get("id") or 0)
            state = str(row.get("state") or "")
        except (TypeError, ValueError):
            continue
        if not lot:
            continue
        if attempted >= limit:
            # budget spent: the cursor stops before this row, which the next
            # pass examines first instead of starving behind it.
            break
        # The cursor moves over every row a pass examines, including a row
        # that raises: a poison seat is retried after the wrap, never at the
        # cost of the rows behind it.
        last = max(last, lot)
        try:
            freeze = _latest_freeze(db, lot)
            if freeze is None:
                out["skipped"] += 1
                continue
            freeze_id = int(freeze.get("id") or 0)
            mark = _effective_mark(db, lot, freeze_id,
                                   since_ts=float(freeze.get("at_ts") or 0.0))
            # #4757 : the manual seats first, once per freeze; the automatic
            # seats of the same lot follow in this pass.
            if state == lifecycle.QA and not storage.of(db).work.events_noted(
                    _manual_reseat_prefix(lot, freeze_id),
                    float(freeze.get("at_ts") or 0.0), ids=[lot]):
                item = work.get(db, lot) or {}
                manual_dead = _dead_manual_seats(
                    cfg, db, item, freeze, by_name, closed)
                if manual_dead:
                    attempted += 1
                    moved = reseat_manual(
                        cfg, db, lot, freeze=freeze,
                        excluded=_removed_seats_from_mark(
                            (mark[2] if mark else None) or {},
                            row.get("reviewers") or ()))
                    moved_state = str(moved.get("state") or "")
                    if moved_state == rd.DESIGNATED:
                        out["manual_reseated"] += 1
                    elif moved_state == rd.WAITING:
                        out["manual_kept"] += 1
                    elif moved_state == "unavailable":
                        out["errors"].append("#%d manual: %s"
                                             % (lot, moved.get("why")))
            if mark is None or mark[1] != "designation" \
                    or str((mark[2] or {}).get("state") or "") != rd.DESIGNATED:
                out["skipped"] += 1
                continue
            # #3367 : a live seat, or a verdict acquired on the frozen head,
            # is kept as it is; the pilot's removals are history. #4757 : the
            # column is read again, the manual branch above may have moved it,
            # and a seat re-designated by hand stays out of this path.
            item = work.get(db, lot) or {}
            column = item.get("reviewers") or ()
            dead, kept = _dead_seats(cfg, db, lot, freeze, mark[2], column,
                                     by_name, closed, manual=_manual(db, item),
                                     families=families)
            if not dead:
                out["skipped"] += 1
                continue
            # #3685 (B1) : a seat the mark records but the column no longer
            # names was removed by the pilot. It stays out of the replacement
            # selection even when another seat of the same mark is dead.
            removed = _removed_seats_from_mark(mark[2], column)
            prefix = _reassign_prefix(lot, freeze_id, dead)
            since = float(freeze.get("at_ts") or 0.0)
            if storage.of(db).work.events_noted(prefix, since, ids=[lot]):
                out["skipped"] += 1
                continue
            out["examined"] += 1
            attempted += 1
            result = reseat(cfg, db, lot, freeze=freeze, kept=kept, dead=dead,
                            mark_id=int(mark[0]), excluded=removed)
        except Exception as exc:  # noqa: BLE001 - one lot never stops the pass
            out["errors"].append("#%d: %s: %s"
                                 % (lot, type(exc).__name__, str(exc)[:160]))
            continue
        outcome = str((result or {}).get("state") or "")
        if outcome == "stale":
            # The freeze or its mark moved under the pass (another host's
            # pass, a new freeze): nothing was written, the next pass reads
            # the new designation.
            out["skipped"] += 1
            continue
        kept_names = [seat["name"] for seat in kept]
        if outcome == "unavailable":
            # #3685 : a head or policy that cannot be read is transient. The
            # failure is journaled under its own prefix and retried on the next
            # pass, so it never consumes the `(freeze, names)` mark; only a
            # replacement or an explicit "no candidate" does. The attempts are
            # capped: the last one consumes the mark with a note that leaves
            # the seat to the pilot.
            why = str((result or {}).get("why") or outcome)
            retry_prefix = "%s%d:%d:%s:" % (
                REASSIGN_RETRY_PREFIX, lot, freeze_id,
                ",".join(sorted(name for name, _why in dead)))
            try:
                attempts = len(storage.of(db).work.events_noted(
                    retry_prefix, since, ids=[lot]) or ())
            except Exception as exc:  # noqa: BLE001 - one lot never stops the pass
                out["errors"].append("#%d retry journal: %s: %s"
                                     % (lot, type(exc).__name__, str(exc)[:160]))
                continue
            try:
                if attempts >= REASSIGN_RETRY_MAX:
                    out["exhausted"] += 1
                    tail = ("%s; retry cap %d reached: the seat is left to the"
                            " pilot" % (why, REASSIGN_RETRY_MAX))
                    storage.of(db).work.note(
                        lot, state,
                        _reassign_note(lot, freeze_id, dead, tail, kept_names),
                        SENDER)
                else:
                    out["retried"] += 1
                    storage.of(db).work.note(
                        lot, state,
                        "%s attempt %d/%d: reviewer(s) unreachable: %s; %s"
                        % (retry_prefix, attempts + 1, REASSIGN_RETRY_MAX,
                           "; ".join("%s (%s)" % (name, _why)
                                     for name, _why in dead),
                           why),
                        SENDER)
            except Exception as exc:  # noqa: BLE001 - the next pass retries
                out["errors"].append("#%d retry note: %s: %s"
                                     % (lot, type(exc).__name__, str(exc)[:160]))
            continue
        added = [str((reviewer or {}).get("name") or "").strip()
                 for reviewer in (result or {}).get("reviewers") or ()
                 if str((reviewer or {}).get("name") or "").strip() not in kept_names]
        if outcome == rd.DESIGNATED:
            out["reassigned"] += 1
            tail = ("replaced by %s" % ", ".join(added) if added
                    else str(result.get("why") or COVERED_WHY))
        elif outcome == rd.WAITING and (result or {}).get("released"):
            out["released"] += 1
            tail = ("seat(s) released from the designation: they cannot render"
                    " the recorded family; no replacement: %s"
                    % (result.get("why") or "waiting"))
        elif outcome == rd.WAITING:
            out["waiting"] += 1
            tail = ("no replacement: %s; designation unchanged"
                    % (result.get("why") or "waiting"))
        else:
            tail = "designation unchanged: %s" % (result.get("why") or outcome)
        if (result or {}).get("noted"):
            # #3369: the waiting note was written under the lot lock, with its
            # single alert; a concurrent pass never reaches this point twice.
            continue
        try:
            storage.of(db).work.note(
                lot, state, _reassign_note(lot, freeze_id, dead, tail, kept_names,
                                           label=("unusable" if
                                                  (result or {}).get("released")
                                                  else "unreachable")),
                SENDER)
        except Exception as exc:  # noqa: BLE001 - the mark is already written
            out["errors"].append("#%d note: %s: %s"
                                 % (lot, type(exc).__name__, str(exc)[:160]))
    # Move past what the pass examined even when nothing was attempted: the
    # next pass starts after it and wraps once at the end, so a backlog of
    # non-actionable seats cannot pin the window forever.
    if last > cursor or cursor == 0:
        _write_cursor(cfg, REASSIGN_CURSOR, last)
    out["summary"] = ("%d examined: %d reassigned, %d waiting, %d released,"
                      " %d retried, %d exhausted, %d skipped; manual: %d reseated,"
                      " %d kept"
                      % (out["examined"], out["reassigned"], out["waiting"],
                         out["released"], out["retried"], out["exhausted"],
                         out["skipped"], out["manual_reseated"],
                         out["manual_kept"]))
    return out
