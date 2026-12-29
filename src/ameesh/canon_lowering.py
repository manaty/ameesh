# SPDX-License-Identifier: AGPL-3.0-only
"""#3554 — une baisse d'exigence du canon demande deux avis.

Un diff du canon ne se classait que par ses **chemins** : `federation.yaml`
tombe sous le défaut de la politique ameesh (`light`), si bien qu'une PR qui
retirait une règle de secrets passait à un avis comme un changement de virgule.
Rien ne distinguait un durcissement (home#176 : 18 fichiers de 1 à 2 avis) d'une
baisse (#3545, le plancher posé à la main par le pilote).

Ce module compare les **politiques compilées** (`mechanics.load`) au commit de
base et à la tête, puis évalue `reviews_for` sur les fichiers suivis des dépôts
des projets déclarés, comme la mesure de home#176. Un fichier qui perd un avis
ou une classe rend un plancher de deux avis (familles indépendantes, canon §2) ;
un durcissement ou un changement neutre ne change rien.

Déclencheur : un lot qui touche `federation.yaml`, `processus/mecanique.yaml`
ou `agents/**`. Hors de ces chemins, aucun coût : le module ne lit rien.

« Projets déclarés » : les noms de `review_policies.risk_classes.projects` du
canon. Leur dépôt est celui que déclare `radar.projects` (le clone local de
l'hôte) ; un projet sans dépôt lisible est **non mesuré** et nommé au journal,
jamais supposé sain. Un projet dont la politique était lisible et ne l'est plus
à la tête (bloc retiré, document absent, YAML invalide) est une baisse : deux
avis, avec la raison au journal.

#3572 : les drapeaux `reviews.exclude_author_family` / `distinct_families` de
`processus/mecanique.yaml` sont comparés eux aussi (un passage true→false abaisse
l'exigence de tous les fichiers sans changer un seul compte) ; et la sonde
tient dans une échéance globale (`BUDGET_S`) : une politique ou un dépôt de
projet lent fait conclure au doute (deux avis), jamais attendre le gel.
Chaque commande git, jusque dans les aides (`local_commit`, `default_target`,
`remote_branch`), ne prend que le temps qui reste.

#10122 : le repli de la porte quand une famille est en pause (#6990) abaisse
l'exigence sans changer un seul compte `reviews`. Un fichier suivi qui gagne
le repli (`paused_family_reviews: 1` posé ou élargi sur la règle au compte
maximal qui le couvre) est une baisse, nommée au journal ; l'ouverture ou la
baisse de `reviews.paused_family_min_hours` aussi (`lowered_settings`). Un
ordre owner signé qui couvre la baisse reste la voie explicite (sièges ou
dérogation posés à la main, journalisés) : la sonde ne lit pas les décisions.

#10318 : la mesure dépend de l'hôte (un hôte sans les dépôts des projets
conclut au doute, un autre mesure) ; la désignation journalise donc chaque
conclusion d'une tête avec sa preuve structurée (`EVIDENCE_SCHEMA`), et ses
lecteurs (désignation, porte, quorum) la règlent par `settle` : une mesure
journalisée fait foi, un doute journalisé tient tant qu'aucune mesure datée
ne le lève. Un dépôt vide ou un commit illisible sur un diff de politique est
un doute (deux avis), jamais un « ne s'applique pas ».

#10352 : une mesure ne lève un doute que de la même base, ou écrite après lui.
La tête est immuable, mais la base avance : une cible qui a durci sa politique
entre les deux peut masquer une baisse dans l'ancien diff, et l'hôte qui doute
est précisément celui qui ne peut pas la mesurer.
"""
from __future__ import annotations

import dataclasses
import json
import os
import threading
from dataclasses import dataclass
from typing import Mapping, Iterable, Optional

from . import canon as canon_mod
from . import mechanics, plan_git, radar, review
from .deadline import Deadline

#: les fichiers du canon dont un diff peut changer la politique de revue
POLICY_FILES = ("federation.yaml", "processus/mecanique.yaml")
#: préfixe des fiches d'agents (une fiche peut changer le harnais d'un rôle)
AGENTS_PREFIX = "agents/"
#: préfixe du journal : une ligne par tête, jamais réécrite
PREFIX = "canon-review-lowering:"
#: nombre de fichiers nommés au journal (le reste est compté)
MAX_LISTED = 20
#: #3572 : échéance globale d'une comparaison (secondes), lectures du canon et
#: `ls-tree` des dépôts de projets comprises ; épuisée, elle rend un doute
BUDGET_S = 20.0
#: #3572 : drapeaux `reviews` dont un passage true→false abaisse l'exigence
FLAGS = ("exclude_author_family", "distinct_families")
#: #10122 : seuil global du repli d'une famille en pause ; 0 = aucun repli
PAUSED_MIN_HOURS = "paused_family_min_hours"
#: l'échéance est relue tous les N fichiers d'un dépôt (boucle sans git)
CHECK_EVERY = 512
#: #10318 : la preuve structurée d'une conclusion journalisée (colonne
#: `work_item_events.evidence`) ; une note à texte libre n'en porte jamais
EVIDENCE_SCHEMA = "ameesh-canon-lowering/1"


class _Expired(Exception):
    """L'échéance globale de la sonde est épuisée (#3572) : un doute."""


def _check(deadline: Optional[Deadline], what: str) -> None:
    if deadline is not None and deadline.expired():
        raise _Expired(what)


def touches(paths: Iterable) -> bool:
    """Vrai si le diff touche un fichier qui porte la politique du canon."""
    for raw in paths or ():
        path = str(raw or "").strip()
        if not path:
            continue
        if path in POLICY_FILES or path.startswith(AGENTS_PREFIX):
            return True
    return False


@dataclass(frozen=True)
class Lowered:
    """Un fichier suivi qui perd un avis ou une classe entre base et tête."""

    project: str
    path: str
    before_class: str
    after_class: str
    before_reviews: int
    after_reviews: int
    #: #10122 : la baisse quand aucun compte ne bouge (repli d'une famille en pause)
    reason: str = ""

    def to_dict(self) -> dict:
        data = {"project": self.project, "path": self.path,
                "before_class": self.before_class,
                "after_class": self.after_class,
                "before_reviews": self.before_reviews,
                "after_reviews": self.after_reviews}
        if self.reason:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True)
class Scan:
    """Un dépôt de projet effectivement mesuré."""

    project: str
    repo: str
    ref: str
    commit: str
    files: int
    base_unreadable: int = 0

    def to_dict(self) -> dict:
        return {"project": self.project, "repo": self.repo, "ref": self.ref,
                "commit": self.commit, "files": self.files,
                "base_unreadable": self.base_unreadable}


@dataclass(frozen=True)
class Detection:
    """Le résultat d'une comparaison ; `floor` vaut 2 sur une baisse ou un doute."""

    base: str
    head: str
    lowered: tuple = ()
    hardened: int = 0
    unchanged: int = 0
    scans: tuple = ()
    #: ((projet, raison), …) : politique compilable mais dépôt illisible
    unmeasured: tuple = ()
    #: une comparaison impossible est un doute, pas un « rien n'a baissé »
    errors: tuple = ()
    note: str = ""
    #: #3572 : drapeaux `reviews` passés de true à false (nom du drapeau)
    lowered_flags: tuple = ()
    #: #10122 : réglages globaux abaissés (« clé avant→après »)
    lowered_settings: tuple = ()
    #: #10318 : la conclusion réglée par le journal du lot (`settle`) : sa
    #: source, le plancher qu'il impose et le doute de ce calcul qu'il lève
    settled_by: str = ""
    settled_floor: int = 0
    lifted: tuple = ()
    #: #10318 : la conclusion de **ce** calcul à journaliser (`evidence`,
    #: `text`), posée par `settle` ; None sur un résultat non réglé
    journal: Optional[dict] = None
    #: #10343 (B cx2 #253579) : la marque de doute que la mesure de ce calcul
    #: lève, à condition d'être écrite (`written_after`) ; 0 sinon
    awaits: int = 0

    @property
    def floor(self) -> int:
        return 2 if (self.lowered or self.lowered_flags or self.lowered_settings
                     or self.errors or self.settled_floor) else 0

    @property
    def measured(self) -> bool:
        """Vrai si la comparaison a conclu sans doute (une mesure)."""
        return not self.errors and not self.settled_by

    def to_dict(self) -> dict:
        return {"base": self.base, "head": self.head, "floor": self.floor,
                "lowered": [item.to_dict() for item in self.lowered],
                "lowered_flags": list(self.lowered_flags),
                "lowered_settings": list(self.lowered_settings),
                "hardened": self.hardened, "unchanged": self.unchanged,
                "scans": [item.to_dict() for item in self.scans],
                "unmeasured": [list(item) for item in self.unmeasured],
                "errors": list(self.errors), "note": self.note,
                "settled_by": self.settled_by,
                "lifted": list(self.lifted),
                "journal": dict(self.journal) if self.journal else None,
                "awaits": int(self.awaits)}

    def journal_text(self) -> str:
        return journal_text(self)


def _probe_timeout(deadline: Optional[Deadline], what: str) -> float:
    """Le délai d'une sonde de présence, ramené au temps qui reste."""
    _check(deadline, what)
    if deadline is None:
        return plan_git.PROBE_TIMEOUT_S
    return deadline.timeout(plan_git.PROBE_TIMEOUT_S)


def _base_commit(repo: str, ref, deadline: Optional[Deadline] = None
                 ) -> Optional[str]:
    """Le commit local d'une ref, sans fetch paresseux (#2851, clone partiel)."""
    text = str(ref or "").strip()
    if not text:
        return None
    return plan_git.local_commit(
        repo, text, timeout=_probe_timeout(deadline, "the lot commits"),
        deadline=deadline)


def _merge_base(repo: str, base: str, head: str,
                deadline: Optional[Deadline] = None) -> str:
    """La base du diff du lot (`merge-base`), ou la base lue si git se tait."""
    try:
        proc = canon_mod._git(repo, "merge-base", base, head, deadline=deadline)
        out = (proc.stdout.decode("utf-8", "replace")
               if proc.returncode == 0 else None)
    except Exception:  # noqa: BLE001 - dépôt illisible : la base lue reste le doute
        out = None
    _check(deadline, "merge-base")
    return str(out or "").strip() or base


def _absent(exc: Exception, path: str) -> bool:
    return isinstance(exc, mechanics.MechanicsAbsent) and path in str(exc)


class _Memo:
    """Mémoïsation bornée, sans l'échéance dans la clé (#3572).

    Un commit ne change pas : une lecture réussie se garde ; un échec (y
    compris une échéance épuisée) ne se garde jamais. Le verrou ne couvre que
    le dictionnaire, jamais la lecture git (comme `functools.lru_cache`).
    """

    def __init__(self, size: int):
        self.size = size
        self.values: dict = {}
        self.lock = threading.Lock()

    def get(self, key, compute):
        with self.lock:
            if key in self.values:
                return self.values[key]
        value = compute()
        with self.lock:
            if key not in self.values and len(self.values) >= self.size:
                self.values.pop(next(iter(self.values)))
            self.values[key] = value
        return value

    def clear(self) -> None:
        with self.lock:
            self.values.clear()


_LOADED = _Memo(64)
_GLOBAL = _Memo(64)
_TRACKED = _Memo(64)
_SCANNED = _Memo(32)


def _load_cached(repo: str, commit: str, project: str,
                 deadline: Optional[Deadline] = None):
    """`mechanics.load` mémoïsé : un commit ne change pas, une passe non plus."""
    return _LOADED.get((repo, commit, project), lambda: mechanics.load(
        repo, commit, project, deadline=deadline))


def _load(repo: str, commit: str, project: str,
          deadline: Optional[Deadline] = None):
    """`(paramètres, erreur)` : ne lève que sur une échéance épuisée."""
    try:
        return _load_cached(repo, commit, project, deadline), None
    except (mechanics.MechanicsError, canon_mod.CanonError) as exc:
        # une lecture coupée par l'échéance n'est pas une politique illisible
        _check(deadline, "the policy of %s" % (project,))
        return None, exc


def _tracked(repo: str, commit: str, deadline: Optional[Deadline] = None) -> tuple:
    """Les fichiers **suivis** au commit : blobs ordinaires et liens symboliques.

    Les sous-modules ne sont pas des fichiers du dépôt (leur contenu vit
    ailleurs) ; un lien symbolique, lui, est un chemin que la politique classe.
    """
    return _TRACKED.get((repo, commit), lambda: _list_tracked(
        repo, commit, deadline))


def _list_tracked(repo: str, commit: str, deadline: Optional[Deadline]) -> tuple:
    proc = canon_mod._git(repo, "ls-tree", "-r", "-z", "--full-tree", commit,
                          deadline=deadline)
    if proc.returncode != 0:
        raise canon_mod.GitError(
            "git ls-tree: %s"
            % proc.stderr.decode("utf-8", "replace").strip())
    paths = []
    for entry in proc.stdout.split(b"\0"):
        if not entry:
            continue
        meta, _tab, path = entry.partition(b"\t")
        fields = meta.decode("utf-8", "replace").split(" ")
        if len(fields) != 3 or fields[1] != "blob":
            continue
        paths.append(path.decode("utf-8", "replace"))
    return tuple(sorted(paths))


def _project_repository(cfg, project: str, deadline: Optional[Deadline] = None):
    """`(racine, cible)` du dépôt déclaré du projet, ou `(None, raison)`."""
    try:
        settings = radar.settings_of(cfg)
    except Exception as exc:  # noqa: BLE001 - réglages radar illisibles
        return None, "radar settings unreadable: %s: %s" % (
            type(exc).__name__, str(exc)[:160])
    entry = settings.projects.get(project)
    if entry is None:
        return None, "no repository declared for project %r" % (project,)
    path = os.path.expanduser(str(getattr(entry, "repo", "") or "").strip())
    if not path:
        return None, "no repository declared for project %r" % (project,)
    if not os.path.isdir(path):
        return None, "repository of project %r is missing: %s" % (project, path)
    try:
        root = canon_mod.git_toplevel(path, deadline=deadline)
    except Exception:  # noqa: BLE001 - pas un dépôt : non mesurable
        root = None
    _check(deadline, "the repository of %s" % (project,))
    if not root:
        return None, "repository of project %r is not a git checkout: %s" % (
            project, path)
    target = str(getattr(entry, "target", "") or "").strip()
    if not target:
        try:
            target = plan_git.default_target(root, deadline=deadline) or ""
        except Exception:  # noqa: BLE001 - pas de cible par défaut : HEAD
            target = ""
        _check(deadline, "the target of %s" % (project,))
    return (root, target), ""


def _revision(repo: str, target: str, deadline: Optional[Deadline] = None):
    """`(ref, commit)` de la cible du projet, sinon `HEAD`, sinon rien."""
    candidates = []
    if target:
        remote = canon_mod.remote_branch(repo, target, deadline=deadline)
        if remote:
            candidates.append("refs/remotes/" + remote)
        candidates.append(target)
    candidates.append("HEAD")
    for ref in candidates:
        # `local_commit` : jamais de fetch paresseux pour une sonde de présence
        # (#2851), et une tête absente localement est un « non mesuré » explicite.
        commit = plan_git.local_commit(
            repo, ref, timeout=_probe_timeout(deadline, "the project revision"),
            deadline=deadline)
        if commit:
            return ref, commit
    return "", ""


def _scan_project(canon_repo: str, base: str, head: str, project: str,
                  repo: str, commit: str, deadline: Optional[Deadline] = None):
    """Compare `reviews_for` sur les fichiers suivis du dépôt d'un projet.

    Mémoïsé par (canon, base, tête, projet, dépôt, commit du dépôt) : un commit
    ne change pas, et la porte relit la même tête plusieurs fois.
    """
    return _SCANNED.get(
        (canon_repo, base, head, project, repo, commit),
        lambda: _scan_files(canon_repo, base, head, project, repo, commit,
                            deadline))


def _scan_files(canon_repo: str, base: str, head: str, project: str,
                repo: str, commit: str, deadline: Optional[Deadline]):
    base_loaded = _load_cached(canon_repo, base, project, deadline)
    head_loaded = _load_cached(canon_repo, head, project, deadline)
    lowered = []
    hardened = unchanged = base_unreadable = 0
    tracked = _tracked(repo, commit, deadline)
    # #11356 : la politique du projet classe aussi les chemins du dépôt du
    # canon qu'elle nomme ; ils entrent dans la mesure (une règle retirée ou
    # abaissée sur federation.yaml, agents/**, hotes/**... est une baisse).
    canon_paths = _tracked(canon_repo, head, deadline)
    named = set(named_policy_paths(base_loaded, canon_paths))
    named.update(named_policy_paths(head_loaded, canon_paths))
    known = set(tracked)
    extra = tuple(path for path in sorted(named) if path not in known)
    if extra:
        tracked = tuple(tracked) + extra
    for index, path in enumerate(tracked):
        if index % CHECK_EVERY == 0:
            _check(deadline, "the files of %s" % (project,))
        try:
            before = base_loaded.reviews_for([path])
        except (mechanics.MechanicsError, review.ReviewError):
            # Une politique de base qui ne classe pas ce chemin n'est pas une
            # baisse imputable à ce diff : elle est comptée, pas inventée.
            base_unreadable += 1
            continue
        # B1 cx3 : `reviews_for` force `risk=sensitive` dès qu'un compte
        # `train_reviews` existe ; comparer ce risque masquerait une baisse de
        # la classe déclarée (`tools/**` sensible→léger, compte inchangé). La
        # classe se lit donc dans la politique compilée, le compte à part.
        before_class, _before_rule = base_loaded.review_policy.class_of(path)
        after_class, _after_rule = head_loaded.review_policy.class_of(path)
        try:
            after = head_loaded.reviews_for([path])
        except (mechanics.MechanicsError, review.ReviewError):
            # La tête ne sait plus exiger : c'est une baisse (le doute aussi).
            lowered.append(Lowered(project, path, before_class, after_class,
                                   before.reviews, 0))
            continue
        if (review.RANK[after_class] < review.RANK[before_class]
                or after.reviews < before.reviews):
            lowered.append(Lowered(project, path, before_class, after_class,
                                   before.reviews, after.reviews))
            continue
        paused_before = _paused_fallback(base_loaded, path)
        paused_after = _paused_fallback(head_loaded, path)
        if paused_after and not paused_before:
            # #10122 : même compte, mais la porte l'admet sur un avis quand la
            # famille manquante est en pause : c'est une baisse.
            lowered.append(Lowered(project, path, before_class, after_class,
                                   before.reviews, after.reviews,
                                   reason="paused_family_reviews 0→1"))
        elif (review.RANK[after_class] > review.RANK[before_class]
              or after.reviews > before.reviews
              or (paused_before and not paused_after)):
            hardened += 1
        else:
            unchanged += 1
    return tuple(lowered), hardened, unchanged, base_unreadable, len(tracked)


def named_policy_paths(policy: mechanics.Mechanics, paths) -> tuple:
    """Parmi `paths`, les fichiers qu'une règle explicite de `policy` nomme.

    Les lots du canon sont des lots du projet (app ameesh) : leur politique de
    revue s'applique aussi aux fichiers suivis du dépôt du canon que ses règles
    nomment (federation.yaml, processus/**, agents/**, hotes/**, placements/**).
    Un fichier hors règle garde le défaut du projet et n'est pas remonté."""
    return tuple(path for path in paths
                 if policy.review_policy.class_of(path)[1] is not None)


def _paused_fallback(loaded, path: str) -> bool:
    """#10122 : vrai si la porte admet `path` sur moins d'avis en pause de famille.

    Même lecture que `lot_class` (#6990) : parmi les règles `train_reviews` qui
    couvrent le chemin, toutes celles du compte maximal déclarent un
    `paused_family_reviews` inférieur à ce compte.
    """
    entries = [(rule.reviews, rule.paused_family_reviews)
               for rule in getattr(loaded, "rules", ()) or ()
               if any(rx.fullmatch(path) for rx in rule.regexes)]
    if not entries:
        return False
    top = max(count for count, _paused in entries)
    return all(0 < paused < count for count, paused in entries if count == top)


def _same_policy(before, after) -> bool:
    """Vrai si deux `mechanics.load` portent la même politique de revue."""
    return (before.review_policy, before.rules, before.light_reviews) \
        == (after.review_policy, after.rules, after.light_reviews)


def _flags(repo: str, base: str, head: str, deadline: Optional[Deadline]):
    """#3572 : `(drapeaux abaissés, réglages abaissés, erreurs)` du document global.

    #10122 : `reviews.paused_family_min_hours` qui s'ouvre (0→n) ou baisse
    (n→m, 0 < m < n) ouvre plus tôt le repli d'une famille en pause : un
    réglage abaissé, nommé « clé avant→après ».

    `exclude_author_family` / `distinct_families` valent pour tous les fichiers
    de tous les projets : leur passage true→false est une baisse, sans qu'aucun
    compte d'avis ne bouge. Une base sans document ou illisible n'impute rien au
    diff ; une tête qui ne se lit plus, si la base se lisait, est un doute.
    """
    def read(commit):
        return _GLOBAL.get((repo, commit), lambda: mechanics.load_global(
            repo, commit, deadline=deadline))
    try:
        before = read(base)
    except (mechanics.MechanicsError, canon_mod.CanonError):
        _check(deadline, mechanics.PATH)
        return (), (), []
    try:
        after = read(head)
    except (mechanics.MechanicsError, canon_mod.CanonError) as exc:
        _check(deadline, mechanics.PATH)
        return (), (), ["%s illisible à la tête: %s"
                        % (mechanics.PATH, str(exc)[:200])]
    flags = tuple(name for name in FLAGS
                  if getattr(before, name) and not getattr(after, name))
    old = int(getattr(before, PAUSED_MIN_HOURS, 0) or 0)
    new = int(getattr(after, PAUSED_MIN_HOURS, 0) or 0)
    settings = ()
    if new > 0 and (old <= 0 or new < old):
        settings = ("reviews.%s %d→%d" % (PAUSED_MIN_HOURS, old, new),)
    return flags, settings, []


def _scan(cfg, canon_repo: str, base: str, head: str, project: str,
          deadline: Optional[Deadline] = None):
    """Le scan d'un projet : `(baisses, durcis, inchangés, scan, non mesuré)`."""
    found, reason = _project_repository(cfg, project, deadline)
    if found is None:
        return (), 0, 0, None, (project, reason)
    repo, target = found
    try:
        ref, commit = _revision(repo, target, deadline)
        if not commit:
            return (), 0, 0, None, (project, "no readable revision for %s" % (repo,))
        items, plus, same, unreadable, total = _scan_project(
            canon_repo, base, head, project, repo, commit, deadline)
    except (canon_mod.GitError, mechanics.MechanicsError, OSError) as exc:
        # un `ls-tree` coupé par l'échéance n'est pas un dépôt illisible
        _check(deadline, "the files of %s" % (project,))
        return (), 0, 0, None, (project, "scan impossible: %s: %s"
                                % (type(exc).__name__, str(exc)[:160]))
    scan = Scan(project=project, repo=repo, ref=ref, commit=commit,
                files=total, base_unreadable=unreadable)
    return items, plus, same, scan, None


def for_lot(cfg, repo: str, base, head, paths: Iterable, *,
            deadline: Optional[Deadline] = None) -> Optional[Detection]:
    """La comparaison pour un lot du canon, ou None si elle ne s'applique pas.

    None : le diff ne touche pas la politique, ne change rien (base = tête),
    ou part d'un canon sans politique (pas de `federation.yaml` à la base) —
    un lot ordinaire ne paie rien. #10318 : un dépôt vide ou absent, ou un
    commit qui ne s'y résout pas, rend un doute, jamais None. Une comparaison impossible **après** ce constat
    rend une `Detection` en erreur (plancher 2) : la politique d'un canon
    qu'on ne sait plus lire ne se suppose pas inchangée.

    Ne lève jamais : `lot_class._of_lot` est une lecture (porte, feu,
    paquet-candidats, désignation) et une sonde git qui expire est un doute,
    jamais une exception qui remonte. #3572 : toute la comparaison tient dans
    `deadline` (par défaut `BUDGET_S`) ; épuisée, elle conclut au doute.
    """
    paths = list(paths or ())
    if not touches(paths):
        return None
    if not str(repo or "").strip():
        # #10318 : un diff de politique sans dépôt lisible est un doute (§8),
        # jamais un « ne s'applique pas » qui ouvrirait le plancher à 0.
        return Detection(base=str(base or ""), head=str(head or ""),
                         errors=("dépôt du canon non nommé",))
    if deadline is None:
        deadline = Deadline(BUDGET_S)
    expired = "échéance de la sonde épuisée (%.0f s)" % (
        deadline.at - deadline.started,)
    try:
        found = _for_lot(cfg, repo, base, head, paths, deadline)
    except (_Expired, canon_mod.GitDeadline) as exc:
        return Detection(base=str(base or ""), head=str(head or ""),
                         errors=("%s: %s" % (expired, str(exc)[:200]),))
    except (canon_mod.GitError, OSError) as exc:
        return Detection(base=str(base or ""), head=str(head or ""),
                         errors=("comparaison impossible: %s: %s"
                                 % (type(exc).__name__, str(exc)[:200]),))
    if deadline.expired():
        # Une lecture coupée par l'échéance a pu se lire « non mesuré » ou
        # « rien à comparer » : le résultat entier devient un doute, en gardant
        # ce qui a été prouvé avant la coupure.
        if found is None:
            return Detection(base=str(base or ""), head=str(head or ""),
                             errors=(expired,))
        return dataclasses.replace(found, errors=found.errors + (expired,))
    return found


def _for_lot(cfg, repo: str, base, head, paths,
             deadline: Optional[Deadline] = None) -> Optional[Detection]:
    """Le corps de `for_lot`, sous la garde de ses erreurs git."""
    base_ref = str(base or "").strip()
    head_ref = str(head or "").strip()
    base_commit = _base_commit(repo, base_ref, deadline)
    head_commit = _base_commit(repo, head_ref, deadline)
    if not base_commit or not head_commit:
        # #10318 : un dépôt vide ou absent, ou un commit qui ne s'y résout pas,
        # n'est pas « rien n'a baissé » : le diff touche la politique, c'est un
        # doute (deux avis, §8), sur l'hôte qui calcule comme sur les autres.
        missing = ", ".join("%s %s" % (name, (ref or "?")[:12])
                            for name, ref, commit in (
                                ("base", base_ref, base_commit),
                                ("tête", head_ref, head_commit))
                            if not commit)
        return Detection(base=base_commit or base_ref,
                         head=head_commit or head_ref,
                         errors=("commit illisible dans %s: %s" % (repo, missing),))
    if base_commit == head_commit:
        return None
    start = _merge_base(repo, base_commit, head_commit, deadline)
    if not start:
        return Detection(base=base_commit, head=head_commit,
                         errors=("merge-base illisible",))
    try:
        base_projects = mechanics.declared_projects(repo, start, deadline=deadline)
    except mechanics.MechanicsAbsent:
        # Pas de canon à la base : un ajout de politique ne peut rien abaisser
        # (le lot part d'un canon qui n'en avait pas).
        return None
    except (mechanics.MechanicsError, canon_mod.CanonError) as exc:
        _check(deadline, "federation.yaml")
        return Detection(base=start, head=head_commit,
                         errors=("federation.yaml illisible à la base: %s"
                                 % (str(exc)[:240],),))
    try:
        head_projects = mechanics.declared_projects(repo, head_commit,
                                                    deadline=deadline)
    except mechanics.MechanicsAbsent:
        return Detection(base=start, head=head_commit,
                         errors=("federation.yaml absent à la tête",))
    except (mechanics.MechanicsError, canon_mod.CanonError) as exc:
        _check(deadline, "federation.yaml")
        return Detection(base=start, head=head_commit,
                         errors=("federation.yaml illisible à la tête: %s"
                                 % (str(exc)[:240],),))
    declared = sorted(set(base_projects) | set(head_projects))
    lowered: list = []
    hardened = unchanged = 0
    scans: list = []
    unmeasured: list = []
    flags, settings, errors = _flags(repo, start, head_commit, deadline)
    for project in declared:
        base_loaded, base_error = _load(repo, start, project, deadline)
        head_loaded, head_error = _load(repo, head_commit, project, deadline)
        if base_loaded is not None and head_loaded is not None:
            items, plus, same, scan, missing = _scan(
                cfg, repo, start, head_commit, project, deadline)
            lowered.extend(items)
            hardened += plus
            unchanged += same
            if scan is not None:
                scans.append(scan)
            if missing is not None:
                unmeasured.append(missing)
                if not _same_policy(base_loaded, head_loaded):
                    # La politique du projet a changé mais son dépôt manque :
                    # sans les fichiers, impossible de prouver un durcissement.
                    errors.append("politique de %s modifiée mais dépôt illisible: %s"
                                  % (project, missing[1]))
            continue
        if base_loaded is not None and head_loaded is None:
            if _absent(head_error, mechanics.PATH) \
                    or _absent(head_error, mechanics.FEDERATION_PATH):
                errors.append("politique de %s retirée à la tête" % (project,))
            else:
                errors.append("politique de %s illisible à la tête: %s"
                              % (project, str(head_error)[:200]))
            continue
        if project in base_projects and project not in head_projects:
            errors.append("projet %s retiré de la politique à la tête" % (project,))
            continue
        if base_loaded is None and project in base_projects:
            # La base ne compilait déjà pas ce projet (barème incomplet) : le
            # diff ne peut pas lui faire perdre un avis mesurable.
            unmeasured.append((project, "politique incomplète à la base: %s"
                               % (str(base_error)[:160],)))
    note = ""
    if not declared:
        note = "aucun projet déclaré dans la politique"
    return Detection(base=start, head=head_commit, lowered=tuple(lowered),
                     hardened=hardened, unchanged=unchanged,
                     scans=tuple(scans), unmeasured=tuple(unmeasured),
                     errors=tuple(errors), note=note, lowered_flags=flags,
                     lowered_settings=settings)


def evidence(found: Detection) -> dict:
    """#10318 : la preuve structurée d'une conclusion, telle que journalisée."""
    return {"schema": EVIDENCE_SCHEMA, "base": found.base, "head": found.head,
            "floor": found.floor, "measured": found.measured}


def conclusion_text(found: Detection) -> str:
    """#10318 : la ligne de journal d'une conclusion, baisse, doute ou mesure."""
    text = journal_text(found)
    if text:
        return text
    parts = ["%s 0 avis de plus — mesure des politiques compilées %s..%s"
             % (PREFIX, found.base[:12] or "?", found.head[:12] or "?"),
             "%d durci(s), %d inchangé(s)" % (found.hardened, found.unchanged)]
    if found.scans:
        parts.append("mesuré: %s" % ", ".join(
            "%s@%s (%s fichiers)" % (item.project, item.ref, item.files)
            for item in found.scans[:6]))
    if found.unmeasured:
        parts.append("non mesuré(s), politique inchangée: %s" % ", ".join(
            name for name, _why in found.unmeasured[:8]))
    return " — ".join(parts)[:6000]


def _entry(row) -> Optional[dict]:
    """La preuve d'une ligne du journal, ou None si elle n'en est pas une."""
    data = row.get("evidence")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    if (not isinstance(data, dict) or data.get("schema") != EVIDENCE_SCHEMA
            or type(data.get("floor")) is not int or data["floor"] not in (0, 2)
            or type(data.get("measured")) is not bool
            or not str(data.get("head") or "").strip()):
        return None
    return dict(data, id=int(row.get("id") or 0), at=row.get("created_ts"))


def journaled(db, lot: int, head: str) -> list:
    """#10318 : les conclusions journalisées pour la tête `head` du lot.

    Seule compte une ligne qui porte la preuve structurée (`evidence`), écrite
    par la désignation ; une note à texte libre au même préfixe ne la remplit
    jamais. Lève si le journal est illisible : l'appelant décide."""
    from . import storage
    rows = storage.of(db).work.events_noted(PREFIX, 0.0, ids=[int(lot)]) or []
    head = str(head or "").strip()
    found = []
    for row in sorted(rows, key=lambda r: int(r.get("id") or 0)):
        entry = _entry(row)
        if entry is not None and str(entry["head"]).strip() == head:
            found.append(entry)
    return found


def _lifts(measure, doubt) -> bool:
    """#10352 : une mesure lève un doute de même base, ou écrit après lui.

    La tête est immuable, mais la base avance : une cible qui a durci sa
    politique entre la mesure et le doute peut masquer une baisse dans
    l'ancien diff (mesure d'une autre base, antérieure au doute). Une telle
    mesure ne lève donc pas le doute ; une mesure écrite après lui, ou de la
    même base, l'a comparé au bon diff.
    """
    if not isinstance(measure, dict) or not isinstance(doubt, dict):
        return False
    if int(measure.get("id") or 0) > int(doubt.get("id") or 0):
        return True
    base = str(measure.get("base") or "").strip()
    return bool(base) and base == str(doubt.get("base") or "").strip()


def settle(own: Optional[Detection], entries, *, lifts: bool = False
           ) -> Optional[Detection]:
    """#10318 : une seule conclusion par tête, quel que soit l'hôte qui calcule.

    `entries` : les conclusions journalisées de la même tête (`journaled`).
    Une mesure journalisée fait foi (la plus stricte si plusieurs) ; un doute
    journalisé tient (deux avis) tant qu'aucune mesure datée ne le lève ;
    une baisse prouvée par ce calcul n'est jamais ignorée. #10352 : une mesure
    ne lève un doute que de la **même base**, ou écrite **après** lui : une
    mesure d'une autre base, antérieure, n'a pas comparé le même diff et peut
    laisser passer une baisse qu'un durcissement de la cible a masquée.
    `lifts` : ce calcul sera journalisé par l'appelant (la désignation), sa
    mesure lève donc un doute une fois écrite (`awaits`). Le résultat porte
    `journal`, la conclusion de ce calcul à écrire.
    """
    if own is None:
        return None
    record = {"evidence": evidence(own), "text": conclusion_text(own)}
    own = dataclasses.replace(own, journal=record)
    entries = sorted(entries or (),
                     key=lambda entry: int(entry.get("id") or 0))
    measures = [entry for entry in entries if entry["measured"]]
    doubts = [entry for entry in entries if not entry["measured"]]
    # le dernier doute qu'aucune mesure ne lève : une mesure ne lève un doute
    # que de la même base ou écrit après lui (#10352). Un doute plus récent
    # déjà levé ne masque pas un doute plus ancien resté ouvert.
    open_doubt = None
    for doubt in doubts:
        if not any(_lifts(entry, doubt) for entry in measures):
            open_doubt = doubt
    lowerings = [entry for entry in measures if int(entry["floor"]) >= 2]
    if own.measured and lifts:
        # La désignation mesure : sa conclusion sera écrite après les doutes
        # présents, donc elle les lève -- une fois écrite (`awaits`).
        if own.floor >= 2:
            return own
        if lowerings:
            return _settled(own, lowerings)
        if open_doubt is not None:
            return dataclasses.replace(own, awaits=int(open_doubt["id"]))
        if measures and own.floor < max(int(entry["floor"])
                                        for entry in measures):
            return _settled(own, measures)
        return own
    if own.measured:
        # La porte ne journalise pas : un doute non levé tient, même si ce
        # calcul mesure 0 -- ce n'est pas une mesure écrite.
        if open_doubt is not None:
            return dataclasses.replace(
                own, settled_by="journal #%d: doute non levé"
                % int(open_doubt["id"]), settled_floor=2)
        if measures:
            return _settled(own, measures)
        return own
    # Ce calcul est un doute : seules les mesures de même base ou écrites
    # après lui le lèvent ; une baisse mesurée tient toujours.
    if lowerings:
        return _settled(own, lowerings)
    if open_doubt is not None:
        return dataclasses.replace(
            own, settled_by="journal #%d: doute non levé"
            % int(open_doubt["id"]), settled_floor=2)
    if measures:
        # #10322 (B cx2) : la référence est ce doute-ci. Un doute journalisé
        # de sa base (même comparaison) le date : une mesure de même base ou
        # écrite après celui-là le lève (#10352). Sans lui, ce doute est
        # calculé après toutes les entrées : seule une mesure de sa base le
        # lève, jamais une mesure d'une autre base, ni un doute d'une autre
        # base déjà levé.
        same = [doubt for doubt in doubts
                if str(doubt.get("base") or "").strip() == own.base.strip()]
        reference = same[-1] if same else {
            "id": max(int(entry["id"]) for entry in entries) + 1,
            "base": own.base}
        valid = [entry for entry in measures if _lifts(entry, reference)]
        if valid:
            return _settled(own, valid)
    return own


def settled_for_lot(cfg, db, lot, repo: str, base, head, paths: Iterable, *,
                    lifts: bool = False) -> Optional[Detection]:
    """#10318 : `for_lot` réglé par le journal du lot (`settle`).

    Ne lève jamais, comme `for_lot`. #10343 : sûr par défaut. Un journal
    illisible (base absente, connexion médiée sans lecture du journal) est un
    doute (deux avis), jamais ce calcul seul : sa mesure à 0 n'écarte ni un
    doute ni une baisse journalisés ailleurs. Pour la porte (`lifts` faux),
    une mesure à 0 sans conclusion journalisée de la tête l'est aussi : la
    conclusion de la désignation a pu être perdue à l'écriture. Une
    conclusion à 0 ne lève pas une baisse mesurée d'une marque de la tête,
    porte comme désignation ; la porte ne descend pas non plus sous la
    dernière marque (`designated_floors`)."""
    own = for_lot(cfg, repo, base, head, paths)
    if own is None or db is None or lot is None:
        return own
    try:
        entries = journaled(db, int(lot), own.head)
    except Exception as exc:  # noqa: BLE001 - journal illisible : un doute
        return _doubt(settle(own, (), lifts=lifts),
                      "journal illisible: %s" % type(exc).__name__)
    found = settle(own, entries, lifts=lifts)
    if found.floor >= 2:
        return found
    if not lifts and not entries:
        return _doubt(found, "aucune conclusion journalisée pour %s"
                      % own.head[:12])
    # #10343 B (cx2, dev3) : une conclusion à 0 journalisée (un hôte sans le
    # dépôt d'un projet, ou un doute ancien déjà levé) masquerait la baisse
    # d'une désignation dont l'écriture a été perdue. La marque de la
    # désignation, elle, est écrite avec le gel (`risk_trace`). Une baisse
    # mesurée (ou de genre inconnu) d'une marque de la tête n'est levée ni
    # par la porte ni par une désignation suivante (B cx2 #53883, dev3
    # #53884) ; la porte ne descend pas non plus sous la dernière marque,
    # alors que la mesure d'une désignation lève un doute (#10318).
    try:
        held, last, doubt_at = designated_floors(db, int(lot), own.head)
    except Exception as exc:  # noqa: BLE001 - marques illisibles : un doute
        return _doubt(found, "marques de désignation illisibles: %s"
                      % type(exc).__name__)
    if held:
        return _doubt(found, "désignation de %s : baisse du canon mesurée,"
                      " non levable" % own.head[:12])
    if not lifts and last >= 2:
        return _doubt(found, "désignation de %s à %d avis (doute du canon)"
                      % (own.head[:12], last))
    # B cx2 #253573, dev3 : un doute compté par une marque n'est levé que par
    # une mesure ÉCRITE après elle. Une mesure plus ancienne ne distingue pas
    # une désignation qui a mesuré (preuve perdue) d'un doute qu'elle a levé
    # par cette mesure ancienne. Seule la désignation qui mesure elle-même
    # lève, et seulement une fois sa preuve écrite : `awaits` la nomme, et la
    # désignation remonte à deux avis si l'écriture manque (B cx2 #253579).
    if doubt_at and not any(entry["measured"] and int(entry["id"]) > doubt_at
                            for entry in entries):
        if not (lifts and own.measured):
            return _doubt(found, "doute d'une désignation de %s non levé par"
                          " une mesure écrite après lui" % own.head[:12])
    else:
        doubt_at = 0
    # B dev3 #53897 : un doute journalisé sans marque (couverture manuelle,
    # marque perdue au savepoint) tient la porte tant qu'aucune mesure ne le
    # lève (`settle`) ; la mesure de cette désignation ne le lève donc, elle
    # aussi, qu'une fois écrite (#10352 : même quand une mesure plus ancienne
    # existe, si elle n'a pas comparé la même base).
    pending = int(found.awaits or 0)
    if lifts and own.measured and not any(entry["measured"] for entry in entries):
        pending = max([pending] + [int(entry["id"]) for entry in entries
                                   if not entry["measured"]])
    pending = max(pending, int(doubt_at or 0))
    return dataclasses.replace(found, awaits=pending) if pending else found


def written_after(db, lot: int, head: str, after: int) -> bool:
    """#10343 : une mesure de la tête `head` est journalisée après l'entrée
    `after` (la marque d'un doute). Faux si le journal est illisible."""
    try:
        return any(entry["measured"] and int(entry["id"]) > int(after)
                   for entry in journaled(db, int(lot), head))
    except Exception:  # noqa: BLE001 - illisible : la mesure n'est pas prouvée
        return False


def held_unwritten(lowering: dict) -> dict:
    """#10343 : la conclusion `lowering` (`to_dict`) tenue à deux avis, sa
    mesure n'ayant pas été écrite après le doute qu'elle levait."""
    why = ("mesure de %s non écrite : le doute de la marque #%d tient"
           % (str(lowering.get("head") or "")[:12], int(lowering.get("awaits") or 0)))
    note = str(lowering.get("note") or "")
    return dict(lowering, floor=2, awaits=0, settled_by=why,
                note=(note + " — " if note else "") + why)


def lowered_of(lowering) -> bool:
    """#10343 : la conclusion (`Detection.to_dict`) porte une baisse mesurée
    (fichiers, drapeaux ou réglages abaissés), et non un seul doute."""
    lowering = lowering if isinstance(lowering, Mapping) else {}
    return bool(lowering.get("lowered") or lowering.get("lowered_flags")
                or lowering.get("lowered_settings"))


def designated_floor(db, lot: int, head: str) -> int:
    """#10343 : le plancher de baisse du canon que les marques de
    désignation de la tête `head` imposent à la porte (`designated_floors`).
    Lève si le journal ou une marque est illisible."""
    held, last, _doubt_at = designated_floors(db, lot, head)
    return 2 if held else last


def designated_floors(db, lot: int, head: str) -> tuple:
    """#10343 : `(held, last, doubt_at)` des marques de désignation de la
    tête `head`.

    `held` : une marque a compté une baisse mesurée, ou deux avis de genre
    inconnu ; rien ne la lève, ni la porte ni une désignation suivante.
    `last` : le plancher de la dernière marque, celle dont les relecteurs
    sont désignés ; un doute qu'elle porte est levé par la mesure écrite
    d'une désignation suivante (#10318).

    Les marques fraîches (`review-designation`) portent le plancher dans
    leur trace (`required_from.canon_lowering`) ; les continuations (#8118)
    dans `canon_lowering`. Une marque sans ce plancher (écrivain N-1,
    continuation antérieure) compte son compte requis : deux avis ou plus
    valent une baisse possible ; un report de verdicts (#2487), qui ne relit
    aucune politique, vaut un doute (B dev3 #53876).

    B cx2 (#10343, sur 449447832ff7) : une marque qui a compté une baisse
    MESURÉE (`canon_lowering_lowered`) n'est jamais levée par une marque
    plus récente à 0 — sa preuve a pu être perdue, une baisse ne se lève
    pas. Une marque à deux avis sans ce champ (écrivain antérieur) compte
    comme une baisse : son genre n'est pas prouvé. Seul un doute (marque à
    deux avis sans baisse, report de verdicts) suit la dernière marque.

    `doubt_at` : l'identifiant de la dernière marque qui a compté un doute
    (0 sans doute) ; seule une mesure journalisée après elle le lève
    (B cx2 #253573).

    `(False, 0, 0)` sans marque de cette tête. Lève si le journal ou une
    marque est illisible."""
    from . import plan_git, storage, verdict_carry
    from . import review_designation_pg as pg
    head = plan_git.full_commit_id(head)
    rows = []
    for prefix in (pg.MARK_PREFIX, pg.CONTINUED_PREFIX,
                   verdict_carry.CARRIED_MARK_PREFIX):
        rows.extend(storage.of(db).work.events_noted(
            "%s%d:" % (prefix, int(lot)), 0.0, ids=[int(lot)]) or [])
    floor = doubt_at = 0
    held = False
    for row in sorted(rows, key=lambda r: int((r or {}).get("id") or 0)):
        note = str((row or {}).get("note") or "")
        if note.startswith(verdict_carry.CARRIED_MARK_PREFIX):
            mark = verdict_carry.carried_mark_of(note)
            if mark is None:
                raise ValueError("unreadable carried mark: %r" % note[:120])
            sha = (mark.get("freeze") or {}).get("sha")
            counted, lowered = 2, False
        elif note.startswith(pg.CONTINUED_PREFIX):
            mark = pg.continued_mark_of(note)
            sha = (mark.get("freeze") or {}).get("sha")
            counted = mark.get("canon_lowering")
            lowered = mark.get("canon_lowering_lowered")
        else:
            mark = pg.designation_of(note)
            trace = pg.risk_trace_of(mark) if mark else None
            if not trace:
                continue
            sha = (trace.get("freeze") or {}).get("sha")
            counted = (trace.get("required_from") or {}).get("canon_lowering")
            lowered = trace.get("canon_lowering_lowered")
        if plan_git.full_commit_id(sha) != head:
            continue
        if isinstance(counted, int) and not isinstance(counted, bool):
            floor = int(counted)
        else:
            required = mark.get("required")
            floor = 2 if not isinstance(required, int) or required >= 2 else 0
        if floor >= 2 and lowered is not False:
            held = True
        elif floor >= 2:
            doubt_at = int((row or {}).get("id") or 0)
    return held, floor, doubt_at


def _doubt(found: Detection, why: str) -> Detection:
    """#10343 : la conclusion `found` tenue à deux avis, la raison nommée.

    La preuve à journaliser (`journal`) reste celle du calcul : la mesure
    d'une désignation lève toujours un doute, une fois écrite."""
    return dataclasses.replace(
        found, settled_by=why, settled_floor=2,
        note=(found.note + " — " if found.note else "") + why)


def _settled(own: Detection, measures: list) -> Detection:
    """La mesure journalisée la plus stricte, appliquée à ce calcul."""
    floor = max(entry["floor"] for entry in measures)
    first = next(entry for entry in measures if entry["floor"] == floor)
    if own.measured and own.floor >= floor:
        return own
    # Une baisse trouvée par ce calcul reste (plancher 2) ; seul le doute de
    # ce calcul est levé par la mesure datée.
    return dataclasses.replace(
        own, errors=(), lifted=own.errors, settled_floor=floor,
        settled_by="journal #%d: mesure %s..%s"
                   % (first["id"], str(first.get("base") or "")[:12],
                      str(first["head"])[:12]))


def journal_text(lowering, *, limit: int = MAX_LISTED) -> str:
    """La ligne de journal d'une baisse (ou d'un doute), sans jamais lever."""
    data = (lowering.to_dict() if isinstance(lowering, Detection)
            else dict(lowering or {}))
    base = str(data.get("base") or "")[:12]
    head = str(data.get("head") or "")[:12]
    if not data.get("floor"):
        return ""
    parts = ["%s 2 avis — comparaison des politiques compilées %s..%s"
             % (PREFIX, base or "?", head or "?")]
    errors = [str(item) for item in data.get("errors") or () if str(item or "")]
    if errors:
        parts.append("doute: %s" % "; ".join(errors[:4]))
    settled = str(data.get("settled_by") or "").strip()
    if settled:
        parts.append("réglé par le %s" % settled)
    flags = [str(name) for name in data.get("lowered_flags") or () if name]
    if flags:
        parts.append("%s: drapeau(x) abaissé(s) %s"
                     % (mechanics.PATH, ", ".join("%s true→false" % name
                                                  for name in flags)))
    settings = [str(item) for item in data.get("lowered_settings") or () if item]
    if settings:
        parts.append("%s: réglage(s) abaissé(s) %s"
                     % (mechanics.PATH, ", ".join(settings)))
    items = list(data.get("lowered") or ())
    if items:
        names = []
        for item in items[:limit]:
            reason = str(item.get("reason") or "")
            names.append("%s:%s %s/%s→%s/%s%s"
                         % (item.get("project"), item.get("path"),
                            item.get("before_class"), item.get("before_reviews"),
                            item.get("after_class"), item.get("after_reviews"),
                            " (%s)" % reason if reason else ""))
        tail = ""
        if len(items) > limit:
            tail = " (+%d autre(s))" % (len(items) - limit,)
        parts.append("%d fichier(s) suivis perdent un avis ou une classe: %s%s"
                     % (len(items), "; ".join(names), tail))
    scans = list(data.get("scans") or ())
    if scans:
        parts.append("mesuré: %s" % ", ".join(
            "%s@%s (%s fichiers)" % (item.get("project"), item.get("ref"),
                                     item.get("files"))
            for item in scans[:6]))
    unmeasured = list(data.get("unmeasured") or ())
    if unmeasured:
        parts.append("non mesuré(s): %s" % "; ".join(
            "%s (%s)" % (name, why) for name, why in unmeasured[:8]))
    note = str(data.get("note") or "").strip()
    if note:
        parts.append(note)
    text = " — ".join(parts)
    return text[:6000]
