# SPDX-License-Identifier: AGPL-3.0-only
"""L539 — la classe de revue d'un LOT : light, normal, sensitive ou release.

Le canon (processus/lots.md §8, `review_policies.risk_classes`) déclare les
portées par projet ; ce module rend la classe du **lot**, c'est-à-dire du diff
qu'il emporte depuis sa cible — `merge-base(target, frozen_sha)..frozen_sha` —
et non d'un ensemble de fichiers donné par l'appelant.

Deux axes, dans cet ordre :

* **release** : la cible est `release/*`, ou le lot est de type `release` ; un
  lot release ne se fusionne jamais tout seul (vol. B) ;
* le diff gelé, classé par la politique du projet du lot (`row["app"]`), tous
  les canons configurés lus — un chemin sensible pour l'un l'emporte, et un
  canon qui ne déclare pas ce projet ne dit rien de lui.

Tout doute rend `sensitive`, jamais `light` : lot non gelé, dépôt ou politique
illisibles, diff impossible à lire. La classe n'est qu'une **lecture** : elle
n'autorise rien à elle seule — la file de fusion garde le gel, la CI verte sur
la tête gelée, les portes et le bail.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from ... import canon as canon_mod
from ... import plan_git, review as review_mod, work

LIGHT = "light"
NORMAL = "normal"
SENSITIVE = "sensitive"
RELEASE = "release"
#: la plus haute l'emporte entre deux lectures (un chemin sensible pour l'un)
RANK = {LIGHT: 0, NORMAL: 1, SENSITIVE: 2, RELEASE: 3}
#: classe rendue dans le doute : jamais une classe rassurante par défaut.
#: Le drapeau `doubt` dit si la classe est un doute ou une lecture : deux
#: lectures de la même tête se comparent par le maximum, jamais en rétrogradant
#: une classe calculée (revue #544 r1).
DOUBT = SENSITIVE


def _normalized_target(ref) -> str:
    """Une cible ramenée à sa branche : `origin/x`, `refs/heads/x` et
    `refs/remotes/origin/x` valent `x` (revue #544 r1)."""
    text = str(ref or "").strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def release_reason(row: dict, *targets) -> str:
    """Pourquoi ce lot est « release » (chaîne vide sinon).

    L'axe release ne dépend ni du dépôt ni du canon : une cible `release/*` —
    celle portée par le lot **ou la cible résolue à l'atterrissage**, écrite
    `origin/release/1.10` ou `refs/heads/release/1.10` — ou un lot de type
    `release` se lit sur la ligne du lot seule.
    """
    for candidate in tuple(targets) + (row.get("branch_target"),):
        value = _normalized_target(candidate)
        if value == RELEASE or value.startswith(RELEASE + "/"):
            return "target %s" % value
    if str(row.get("type") or "").strip().lower() == RELEASE:
        return "lot type release"
    return ""


def release_vehicle(row: dict) -> str:
    """Pourquoi ce lot porte une release (chaîne vide sinon) — #3936.

    `release_reason`, plus la **tête** `release/**` : une PR `release/11y →
    main` est un lot release (canon §8 « PR release/* ») même quand sa cible
    est `main`. Sa fusion est le geste du pilote sur la tête verte (canon §2),
    sans nouveau gel : l'horloge SLO ne doit pas en attendre un. La classe de
    la porte (`release_reason`, `of_lot`) n'est pas changée ici.
    """
    reason = release_reason(row)
    if reason:
        return reason
    head = _normalized_target(row.get("branch"))
    if head.startswith(RELEASE + "/"):
        return "head %s" % head
    return ""


def _ref(canon) -> str:
    sources = getattr(canon, "sources", None) or []
    return str(getattr(sources[0], "commit", "") or "") if sources else ""


#: #3331 : les lots du canon nomment leur branche `canon/<lot>-…` (#2511).
CANON_BRANCH_PREFIX = "canon/"
#: #3331 : une PR de lot (`owner/repo#12`), même forme que la réf. d'issue.
_PR_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#\d+$")


def _pr_slug(item: dict) -> str:
    """`owner/repo` (minuscules) de la PR du lot, ou "" (#3331)."""
    match = _PR_REF_RE.match(str(item.get("pr_ref") or "").strip())
    if not match:
        return ""
    return ("%s/%s" % (match.group(1), match.group(2))).casefold()


#: #3331 : le clone du canon et son slug, lus une fois par chemin (un
#: `repository` est appelé à chaque lot d'un relevé).
_CANON_CHECKOUTS: dict[str, bool] = {}
_CANON_SLUGS: dict[str, str] = {}


def _canon_slug(path: str) -> str:
    """`owner/repo` de l'`origin` du clone du canon, lu une fois, ou ""."""
    if path not in _CANON_SLUGS:
        _CANON_SLUGS[path] = plan_git._repo_slug(path) or ""
    return _CANON_SLUGS[path]


def _canon_checkout(path: str) -> bool:
    """Le dossier est-il un dépôt git ? (positif mémorisé, le chemin est stable)."""
    known = _CANON_CHECKOUTS.get(path)
    if known is None:
        known = bool(plan_git._out(path, "rev-parse", "--show-toplevel"))
        if known:
            _CANON_CHECKOUTS[path] = True
    return known


def canon_clones(cfg) -> list[tuple[str, str]]:
    """Les clones **lisibles** des canons configurés, avec leur `owner/repo`.

    #3350 : un hôte peut configurer plusieurs canons (L42) ; le dépôt d'un lot
    du canon se choisit donc parmi TOUS ces clones, jamais sur le premier
    lisible. Un canon dont le dossier n'est pas un dépôt git, ou dont
    l'`origin` n'est pas exploitable, ne dit rien : il est écarté (le slug
    vide ne correspond à aucune PR).
    """
    if cfg is None:
        return []
    try:
        entries = canon_mod.configured(cfg)
    except Exception:  # noqa: BLE001 - configuration illisible : pas de clone
        return []
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in entries:
        path = os.path.expanduser(str(getattr(entry, "path", "") or ""))
        if not path or path in seen or not os.path.isdir(path) \
                or not _canon_checkout(path):
            continue
        seen.add(path)
        found.append((path, _canon_slug(path)))
    return found


def canon_clone(cfg) -> Optional[str]:
    """Le premier clone lisible du canon configuré (chemin de `ameesh canon show`).

    #3331 : c'est là que vivent la branche et le gel d'un lot du canon, jamais
    dans le clone du projet. None quand aucun canon n'est configuré ou que son
    dossier n'est pas un dépôt lisible : l'appelant rend alors un doute.

    #3350 : ce premier clone ne suffit pas à nommer le dépôt d'un lot quand
    plusieurs canons sont configurés — `repository` choisit par la PR, sur
    `canon_clones`.
    """
    clones = canon_clones(cfg)
    return clones[0][0] if clones else None


def _canon_lot(item: dict, clones: list[tuple[str, str]]) -> tuple[bool, Optional[str]]:
    """(lot du canon, clone où le lire) — le clone est None dans le doute.

    #3331 : un lot `canon/<lot>-…` (#2511) ou dont la PR est celle d'un canon
    a son gel dans le clone du canon, pas dans celui de son `app`.
    #3350 : la PR nomme le dépôt parmi TOUS les canons lisibles. Sans
    correspondance, un lot `canon/…` est un doute explicite — jamais le
    premier canon configuré. Une branche `canon/…` sans PR n'est lisible que
    si un seul canon est configuré ; plusieurs canons laissent un doute.
    """
    canon_branch = any(str(item.get(key) or "").strip().startswith(CANON_BRANCH_PREFIX)
                       for key in ("branch", "branch_target"))
    pr = _pr_slug(item)
    if pr:
        for path, slug in clones:
            if slug == pr:
                return True, path
        if not canon_branch:
            return False, None
        # La PR nomme un dépôt : sans clone lisible de CE dépôt, un lot
        # `canon/…` ne se lit pas dans un autre canon (ni dans le projet).
        # Un canon seul dont l'`origin` est illisible ne peut ni confirmer ni
        # infirmer la PR : la branche le désigne encore (#3331 conservé).
        if len(clones) == 1 and not clones[0][1]:
            return True, clones[0][0]
        return True, None
    if not canon_branch:
        return False, None
    return True, (clones[0][0] if len(clones) == 1 else None)


#: #10406 : la ligne machine du gel qui nomme le dépôt de sa tête (#6735),
#: même texte que `review_authors.FREEZE_REPO_MARK`.
_FREEZE_REPO_MARK = "ameesh-freeze-repo:"


def canon_lot(item: dict, clones: list[tuple[str, str]],
              milestones=()) -> bool:
    """Le lot vit-il dans le dépôt d'un canon (manaty/home) ? (#9754, #10406)

    `_canon_lot` le lit sur la branche `canon/…` ou la PR. #10406 : un lot du
    canon dont la branche ne porte pas ce préfixe (`auditeur/10383-…`) et
    sans PR écrite se lit au **dernier gel** : sa marque `ameesh-freeze-repo:`
    nomme le dépôt d'un canon lisible (#10171, #10383). Une marque d'un autre
    dépôt, ou des canons sans slug, ne disent rien."""
    if _canon_lot(item, clones)[0]:
        return True
    freezes = [m for m in milestones or () if m.get("kind") == "frozen"]
    if not freezes:
        return False
    last = max(freezes, key=lambda m: (float(m.get("at_ts") or 0.0),
                                       int(m.get("id") or 0)))
    named = ""
    for line in str(last.get("note") or "").splitlines():
        line = line.strip()
        if line.startswith(_FREEZE_REPO_MARK):
            named = line[len(_FREEZE_REPO_MARK):].strip().lower()
    return bool(named) and any(slug == named for _path, slug in clones if slug)


def repository(cfg, item: dict) -> Optional[str]:
    """Le chemin du dépôt du lot, ou None.

    #3331 : le dépôt suit la **PR** du lot quand elle vit dans le dépôt du
    canon — un lot `canon/…` a son gel dans le clone du canon de l'hôte, pas
    dans le clone de son `app` (ni dans le dossier de travail de son assigné).
    Sans clone du canon lisible, None : un doute explicite rendu par
    l'appelant, jamais le mauvais dépôt qui répète « ce commit n'est pas là ».

    #3350 : plusieurs canons peuvent être configurés ; le dépôt se choisit sur
    le slug de la PR parmi TOUS les clones lisibles, jamais le premier canon.
    Une PR de canon sans clone correspondant est un doute, pas un autre canon.

    Sinon le dépôt du projet (`radar.projects`), comme avant ; une PR qui
    nomme un AUTRE dépôt que celui du projet et dont aucun clone lisible n'est
    connu rend None (doute), jamais le clone du projet. Jamais d'exception :
    un hôte sans réglages radar n'a pas de dépôt à proposer, et l'appelant
    rend un doute.
    """
    from ... import radar
    if cfg is None:
        return None
    is_canon, clone = _canon_lot(item, canon_clones(cfg))
    if is_canon:
        return clone
    name = str(item.get("app") or "").strip()
    project_repo = None
    if name:
        try:
            project = radar.settings_of(cfg).projects.get(name)
        except Exception:  # noqa: BLE001 - réglages radar illisibles : pas de dépôt
            project = None
        project_repo = getattr(project, "repo", None) or None
    pr = _pr_slug(item)
    if pr and project_repo:
        # #3331 : une PR dans un AUTRE dépôt que celui du projet (le canon)
        # ne se lit pas dans ce clone ; sans clone de ce dépôt, c'est un doute.
        slug = plan_git._repo_slug(project_repo)
        if slug and slug != pr:
            return None
    return project_repo


def declared_repo_paths(cfg, item: dict) -> list[str]:
    """Les clones locaux que cet hôte déclare pour l'app du lot (#6984).

    `radar.projects.<app>.repo` reste le dépôt du projet ([`repository`]) ;
    un hôte sans bloc `radar` — pc-smichea — déclare le sien dans
    `packet_watch.projects.<app>.repo` ou `release.projects.<app>.repo`. Ces
    deux blocs ne servaient qu'à la composition et aux coupures : la
    désignation au gel et la lecture d'auteurs ne voyaient alors aucun clone
    du projet sur cet hôte, même quand la tête gelée y était (checkout ou
    miroir bare). Le chemin n'est qu'une **piste** : l'appelant garde la
    règle « seul le commit exact décide », donc un bloc déclaré pour un autre
    hôte ne peut rien faire gagner de faux.

    L'ordre est radar, packet-watch, release ; les doublons et les chemins
    vides sont retirés. Une configuration illisible est ignorée, les autres
    chemins restent : un doute ne retire jamais une piste valide.
    """
    if cfg is None:
        return []
    name = str((item or {}).get("app") or "").strip()
    paths: list[str] = []

    def add(value) -> None:
        text = str(value or "").strip()
        if text and text not in paths:
            paths.append(text)

    try:
        add(repository(cfg, dict(item or {})))
    except Exception:  # noqa: BLE001 - pas de réglage radar : les blocs suivants
        pass
    if not name:
        return paths
    for block_name in ("packet_watch", "release"):
        block = getattr(cfg, block_name, None)
        if not isinstance(block, dict):
            continue
        projects = block.get("projects")
        if not isinstance(projects, dict):
            continue
        for project_name, entry in sorted(projects.items()):
            if not isinstance(entry, dict):
                continue
            # `repository()` ne nomme le dépôt du lot que par l'app ; les deux
            # autres blocs nomment le projet. Un lot sans app ne reçoit rien.
            if str(project_name or "").strip() != name:
                continue
            add(entry.get("repo"))
    return paths


def declared_repo_slugs(cfg, item: dict) -> list[str]:
    """Les dépôts GitHub que cet hôte déclare pour l'app du lot (#8377).

    `work.lot_repository` lit `github.projects` ; un profil de relecteurs n'en
    a pas (son dépôt de référence est déclaré par `radar.projects.<app>`, ou
    par les blocs `packet_watch`/`release`). Sans cette lecture, la
    désignation d'un gel absent ne savait pas quel dépôt fetcher et rendait
    « no repository holds the frozen head ». Les slugs viennent d'abord du
    bloc `radar` (`github`), puis de l'`origin` des clones déclarés (même
    ordre que [`declared_repo_paths`]).

    Un chemin n'est qu'une piste : l'appelant fetche ce clone et garde la
    règle « seul le commit exact décide ». Une configuration illisible est
    ignorée, les autres slugs restent."""
    if cfg is None:
        return []
    name = str((item or {}).get("app") or "").strip()
    slugs: list[str] = []

    def add(value) -> None:
        text = str(value or "").strip().lower()
        if text and text not in slugs:
            slugs.append(text)

    if name:
        try:
            from ... import radar
            project = radar.settings_of(cfg).projects.get(name)
            add(getattr(project, "github", "") or "")
        except Exception:  # noqa: BLE001 - réglages illisibles : les clones
            pass
    try:
        paths = declared_repo_paths(cfg, dict(item or {}))
    except Exception:  # noqa: BLE001 - configuration illisible : aucun slug
        paths = []
    for path in paths:
        try:
            add(_origin_slug(path))
        except Exception:  # noqa: BLE001 - origine illisible : piste suivante
            continue
    return slugs


def named_repo_paths(cfg, item: dict, slug: str) -> list[str]:
    """Les clones locaux dont l'`origin` est le dépôt GitHub `slug` (#8236).

    Le gel d'un lot peut désigner un **autre** dépôt que celui de son `app`
    (`ameesh-freeze-repo:`, #2603/#6735) : un lot du canon a sa tête dans le
    clone du canon de l'hôte, pas dans celui du projet. `repository()` ne le
    voit qu'une fois le `pr_ref` écrit — à la fermeture — et la porte restait
    alors « inconclusive » sur un lot ouvert.

    On lit donc les clones **lisibles** des canons configurés et les clones
    que l'hôte déclare pour l'app du lot (`declared_repo_paths`), et on ne
    garde que ceux dont l'origine est ce dépôt. Le chemin n'est qu'une
    **piste** : l'appelant garde la règle « seul le commit exact décide ».
    """
    wanted = str(slug or "").strip().lower()
    if not wanted or cfg is None:
        return []
    paths: list[str] = []
    try:
        clones = canon_clones(cfg)
    except Exception:  # noqa: BLE001 - canons illisibles : les déclarés restent
        clones = []
    for path, known in clones:
        if known == wanted:
            paths.append(path)
    try:
        declared = declared_repo_paths(cfg, item)
    except Exception:  # noqa: BLE001 - réglages illisibles : les canons restent
        declared = []
    for path in declared:
        if path in paths:
            continue
        try:
            # Le slug est mémorisé par chemin (comme pour les canons) : la
            # porte lit N lots d'une passe sans relancer un git config.
            if _canon_slug(path) == wanted:
                paths.append(path)
        except Exception:  # noqa: BLE001 - origin illisible : piste suivante
            continue
    # #9812 : le miroir que l'hôte a ouvert pour ce dépôt (`ensure_mirror`).
    mirror = mirror_path(cfg, wanted)
    if mirror and mirror not in paths and os.path.isdir(mirror):
        paths.append(mirror)
    return paths


#: #9812 : `owner/repo` GitHub, sans chemin relatif ni option déguisée.
_MIRROR_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}/[a-z0-9._-]{1,100}$")
#: #9812 : sous `state_dir` de l'hôte, un miroir nu par dépôt.
MIRRORS_DIR = "mirrors"


def mirror_path(cfg, slug: str) -> str:
    """Le miroir nu de `slug` sur cet hôte (`<state_dir>/mirrors/<owner>/<repo>.git`),
    ou "" pour un slug invalide (#9812). Le chemin peut ne pas exister."""
    wanted = str(slug or "").strip().lower()
    root = str(getattr(cfg, "state_dir", "") or "") if cfg is not None else ""
    if not root or not _MIRROR_SLUG.fullmatch(wanted) or wanted.endswith(".git") \
            or any(part in (".", "..") for part in wanted.split("/")):
        return ""
    owner, name = wanted.split("/", 1)
    return os.path.join(os.path.expanduser(root), MIRRORS_DIR, owner, name + ".git")


def _mirror_owners(cfg, item: dict) -> set[str]:
    """Les propriétaires GitHub que l'hôte ou le lot déclare déjà (#9812).

    Une marque de gel est écrite par l'agent qui gèle : elle ne suffit pas à
    faire ouvrir un miroir d'un dépôt d'un autre propriétaire. Seuls comptent
    le dépôt du lot (issue, `github.projects`), ceux que l'hôte déclare pour
    son app et les clones de canon."""
    slugs: list[str] = []
    try:
        slugs.append(work.lot_repository(dict(item or {}), cfg))
    except Exception:  # noqa: BLE001 - aucun dépôt de lot : les déclarés
        pass
    try:
        slugs.extend(declared_repo_slugs(cfg, dict(item or {})))
    except Exception:  # noqa: BLE001 - réglages illisibles : les autres
        pass
    try:
        slugs.extend(slug for _path, slug in canon_clones(cfg))
    except Exception:  # noqa: BLE001 - canons illisibles : les autres
        pass
    return {str(slug).strip().lower().partition("/")[0]
            for slug in slugs if "/" in str(slug or "")}


def ensure_mirror(cfg, item: dict, slug: str) -> str:
    """Le miroir nu de `slug` sur cet hôte, ouvert au besoin, ou "" (#9812).

    Un gel marqué `ameesh-freeze-repo:` sur un dépôt dont l'hôte n'a aucun
    clone (manaty/manaty-its lu par le hub) restait « no repository holds the
    frozen head » : la désignation, le rafraîchissement du canon et la porte
    ne savaient pas où fetcher. Le miroir est un `git init --bare` avec
    `origin` sur GitHub, rien d'autre : l'appelant y fetche la **tête exacte**
    (`plan_git.fetch_frozen`), et seul ce commit relu décide. Le propriétaire
    du dépôt doit être l'un de ceux que le lot ou l'hôte déclarent déjà
    ([`_mirror_owners`]) ; tout doute rend "" et l'appelant refuse nommément."""
    wanted = str(slug or "").strip().lower()
    path = mirror_path(cfg, wanted)
    if not path:
        return ""
    if os.path.isdir(path):
        return path if _canon_slug(path) == wanted else ""
    if wanted.partition("/")[0] not in _mirror_owners(cfg, item):
        return ""
    import subprocess
    import tempfile
    parent = os.path.dirname(path)
    try:
        os.makedirs(parent, exist_ok=True)
        scratch = tempfile.mkdtemp(prefix=".init-", dir=parent)
    except OSError:
        return ""
    url = "https://github.com/%s.git" % wanted
    try:
        for args in (["init", "--quiet", "--bare", scratch],
                     ["-C", scratch, "remote", "add", "origin", url]):
            proc = subprocess.run(["git"] + args, capture_output=True, text=True,
                                  timeout=10)
            if proc.returncode:
                raise OSError(proc.stderr.strip() or "git %s failed" % args[0])
        # Deux lectures concurrentes : la première qui renomme gagne, l'autre
        # relit le miroir déjà en place.
        os.rename(scratch, path)
    except (OSError, subprocess.SubprocessError):
        import shutil
        shutil.rmtree(scratch, ignore_errors=True)
        if not os.path.isdir(path):
            return ""
    _CANON_SLUGS.pop(path, None)
    return path if _canon_slug(path) == wanted else ""


def project_target(cfg, app: str) -> str:
    """La cible déclarée du projet, ou "" (#6525).

    Une seule résolution, partagée avec la CLI, `work add`/`branch` et
    `resolutions` : `intake_neighbors.project_target` lit la configuration
    compilée des coupures du canon (`release.projects.<p>.target`), puis la
    cible d'atterrissage de l'hôte (`radar.projects.<p>.target`), puis
    l'unique branche de base déclarée (`github.projects.<p>.base`). Aucune
    valeur propre à un client n'est écrite ici (§7).
    """
    if cfg is None or not app:
        return ""
    try:
        from ... import intake_neighbors
        return intake_neighbors.project_target(cfg, app)
    except Exception:  # noqa: BLE001 - configuration absente ou invalide : aucun défaut
        return ""


def _origin_slug(repo: str) -> str:
    """Le dépôt GitHub `owner/repo` configuré pour `remote.origin` de `repo`, ou ""."""
    if not repo:
        return ""
    try:
        from ... import migrations
        url = canon_mod._git_out(repo, "config", "--get", "remote.origin.url")
        return migrations.github_repo(str(url or "").strip()) or ""
    except Exception:  # noqa: BLE001 - origine illisible : aucune identité
        return ""


def companion_repository(cfg, item: dict, repo: str) -> str:
    """Le dépôt `owner/repo` de `repo` quand c'est un **compagnon** du projet
    du lot, ou "" (#6769).

    Un lot multi-dépôt (#6735) gèle aussi dans un autre dépôt que celui de son
    projet : le lot nexlink #6746 porte une PR de manaty/manaty-its. Le dépôt
    du projet est celui que la configuration lui déclare (`github.projects`),
    jamais celui de l'issue ni de la PR. Le doute ne fait pas de compagnon :
    projet sans dépôt déclaré, origine illisible ou hors GitHub, ou fork (même
    nom de dépôt) gardent la cible du projet."""
    app = str((item or {}).get("app") or "").strip()
    if cfg is None or not app or not repo:
        return ""
    try:
        from ... import intake_neighbors, migrations
        declared = intake_neighbors._project_slug(cfg, app)
        declared = migrations.repo_key(declared) if declared else ""
    except Exception:  # noqa: BLE001 - configuration illisible : aucun compagnon
        return ""
    own = _origin_slug(repo).lower()
    if not declared or not own:
        return ""
    if own.rpartition("/")[2] == str(declared).lower().rpartition("/")[2]:
        return ""
    # B mty-amh-impl-01 : un clone du canon (lot `canon/…`, #3331) garde la
    # cible de son projet ; ce n'est pas un dépôt compagnon.
    try:
        top = os.path.realpath(canon_mod.git_toplevel(repo) or repo)
        for path, slug in canon_clones(cfg):
            if os.path.realpath(path) == top or (slug and slug.lower() == own):
                return ""
    except Exception:  # noqa: BLE001 - canons illisibles : le doute garde le projet
        return ""
    return own


def companion_target(cfg, companion: str, repo: str) -> str:
    """La cible **déclarée** d'un dépôt compagnon, ou "" (#6769) : celle du
    projet qui déclare ce dépôt (même résolution que `project_target`), puis
    `git config ameesh.target` du clone. Jamais `origin/HEAD`."""
    try:
        from ... import intake_neighbors
        target = intake_neighbors.project_target(cfg, "", slug=companion)
    except Exception:  # noqa: BLE001 - configuration illisible : la suivante
        target = ""
    if target:
        return target
    try:
        return plan_git.declared_target(repo) or ""
    except Exception:  # noqa: BLE001 - dépôt illisible : aucune cible
        return ""


def companion_refusal(cfg, item: dict, repo: str) -> str:
    """Le refus nommé d'un compagnon sans cible déclarée, ou "" (#6769)."""
    companion = companion_repository(cfg, item, repo)
    if not companion or str((item or {}).get("branch_target") or "").strip():
        return ""
    if companion_target(cfg, companion, repo):
        return ""
    app = str((item or {}).get("app") or "").strip()
    parent = project_target(cfg, app)
    inherited = ("the project target %s is not inherited" % parent if parent
                 else "the project's target is not inherited")
    return ("lot #%s: %s is a companion repository of project %s; %s and no "
            "target is declared for %s (its default branch is not guessed) — "
            "declare it (`git -C %s config %s <branch>`) or pass the lot's "
            "explicit target; nothing guessed"
            % (item.get("id") or "?", companion, app, inherited, companion,
               repo, plan_git.TARGET_GIT_KEY))


def _is_companion_slug(cfg, item: dict, slug: str) -> bool:
    """`slug` est-il un autre dépôt que celui déclaré pour le projet du lot ?

    #9812 : la lecture par slug de [`companion_repository`], pour l'hôte qui
    n'a pas de clone du compagnon (affichage du hub). Même doute : projet sans
    dépôt déclaré, même nom de dépôt (fork) ou clone de canon → False."""
    wanted = str(slug or "").strip().lower()
    app = str((item or {}).get("app") or "").strip()
    if cfg is None or not app or "/" not in wanted:
        return False
    try:
        from ... import intake_neighbors, migrations
        declared = intake_neighbors._project_slug(cfg, app)
        declared = migrations.repo_key(declared) if declared else ""
    except Exception:  # noqa: BLE001 - configuration illisible : pas de compagnon
        return False
    if not declared or wanted.rpartition("/")[2] == declared.rpartition("/")[2]:
        return False
    try:
        if any((known or "").lower() == wanted for _path, known in canon_clones(cfg)):
            return False
    except Exception:  # noqa: BLE001 - canons illisibles : le doute garde le projet
        return False
    return True


def default_base(cfg, item: dict, repo: str, *, declared_only: bool = False) -> Optional[str]:
    """La cible du lot : `branch_target`, puis la cible du projet, puis celle
    du dépôt (`plan_git.default_target`, `ameesh.target` ou `origin/HEAD`).

    #6525 : la cible du projet se lit par la résolution partagée
    (`project_target`) — la configuration compilée du canon d'abord, comme
    les releases, puis `radar`, puis la base déclarée du dépôt — jamais
    `origin/HEAD` pour un projet qui en déclare une.

    `declared_only` (#2660) : ne retenir que les cibles **déclarées** — lot,
    projet, puis `git config ameesh.target` — et rendre None sans elles,
    jamais la branche par défaut du clone. Un clone nexlink a `origin/HEAD`
    sur main alors que son projet intègre sur develop : ce repli ferait
    vérifier un numéro de migration contre la mauvaise branche en silence.
    """
    explicit = str(item.get("branch_target") or "").strip()
    if explicit:
        return explicit
    # #6769 : un dépôt compagnon n'hérite ni de la cible du projet ni du repli
    # du dépôt ; il n'a que la sienne, déclarée, jamais `origin/HEAD` deviné
    # (la cible réelle de manaty/manaty-its#5 n'est ni main ni develop).
    companion = companion_repository(cfg, item, repo)
    if companion:
        return companion_target(cfg, companion, repo) or None
    target = project_target(cfg, str(item.get("app") or "").strip())
    if target:
        return target
    if declared_only:
        try:
            return plan_git.declared_target(repo)
        except Exception:  # noqa: BLE001 - dépôt illisible : l'appelant doutera
            return None
    try:
        return plan_git.default_target(repo)
    except Exception:  # noqa: BLE001 - dépôt illisible : l'appelant doutera
        return None


def target_warning(cfg, item: dict, repo: Optional[str], *, named_repo: str = "") -> str:
    """L'alerte d'un lot existant dont la cible explicite est la branche par
    défaut du dépôt alors que son projet en déclare une autre, ou "" (#6525).

    La cible explicite n'est jamais réécrite en silence : l'alerte la nomme et
    donne le geste qui la corrige. `repo` peut manquer (affichage hors clone) :
    seul `main`/`master`, les replis connus de `plan_git`, sont alors reconnus.

    #9812 : `named_repo` est le dépôt que nomme la marque du gel. Un dépôt
    compagnon (manaty/manaty-its d'un lot nexlink) n'hérite pas de la cible du
    projet (#6769) : sa cible explicite n'est comparée qu'à celle déclarée
    pour ce dépôt, et rien n'est dit quand il n'en déclare aucune.
    """
    explicit = str(item.get("branch_target") or "").strip()
    if not explicit:
        return ""
    if _is_companion_slug(cfg, item, named_repo):
        try:
            from ... import intake_neighbors
            declared = intake_neighbors.project_target(cfg, "", slug=named_repo)
        except Exception:  # noqa: BLE001 - configuration illisible : rien à dire
            declared = ""
        if not declared or plan_git.short_branch(declared) == plan_git.short_branch(explicit):
            return ""
        return ("lot #%s: branch target %s differs from the target %s declared for"
                " repository %s; fix it explicitly (`ameesh work branch %s %s"
                " --target %s`) — nothing was rewritten silently"
                % (item.get("id") or "?", explicit, declared, named_repo,
                   item.get("id") or "?", item.get("branch") or "<branch>", declared))
    project = project_target(cfg, str(item.get("app") or "").strip())
    if not project:
        return ""
    written = plan_git.short_branch(explicit)
    declared = plan_git.short_branch(project)
    if not written or written == declared:
        return ""
    default = ""
    if repo:
        try:
            default = plan_git.short_branch(plan_git.repository_default_target(repo) or "")
        except Exception:  # noqa: BLE001 - dépôt illisible : alerte au mieux
            default = ""
    if not default:
        fallback = {plan_git.short_branch(name) for name in plan_git.DEFAULT_TARGETS}
        default = written if written in fallback else ""
    if written != default:
        return ""
    return ("lot #%s: branch target %s is the repository default, but project %s "
            "declares %s; fix it explicitly (`ameesh work branch %s %s --target %s`) "
            "— nothing was rewritten silently"
            % (item.get("id") or "?", explicit, item.get("app") or "?",
               project, item.get("id") or "?", item.get("branch") or "<branch>",
               project))


def _refreshed_base(repo: str, target: str) -> str:
    """Le commit de la cible `target` relu à la forge, ou '' (#8377).

    La ref locale d'un clone n'est fraîche que de son dernier fetch : même
    quand la tête gelée est déjà présente (rapatriée par une lecture
    précédente, `repo_for_freeze` ou la prévalidation), `origin/<cible>` peut
    nommer un ancêtre de la cible publiée. Le diff depuis cette ref
    contiendrait alors les fusions déjà entrées dans la cible, et la classe
    couvrirait plus que le lot. La pointe publiée est donc lue par
    `ls-remote`, puis l'objet exact est rapatrié — la ref partagée reste
    intacte. Une forge muette laisse la ref locale faire foi (''), et une
    échéance de balayage épuisée écarte la lecture (#2851)."""
    try:
        from ... import review_authors
        # #2851 : une échéance de balayage épuisée ne paie pas le réseau ; la
        # ref locale fait foi comme avant #8377 (classe prudente, jamais
        # rassurante). Un balayage encore ouvert garde sa borne habituelle.
        sweep = review_authors.active_sweep()
        if sweep is not None and sweep.deadline.expired():
            return ""
        return review_authors.refreshed_target(repo, target) or ""
    except Exception:  # noqa: BLE001 - forge muette : la ref locale fait foi
        return ""


def _landing_ref(repo: str, target: str) -> str:
    """La référence qui lit la cible d'atterrissage `target` dans `repo`.

    `refs/remotes/<distant>/<cible>` quand le clone la connaît, sinon `target`
    tel quel (dépôt sans distant, SHA) : jamais une branche locale qu'aucun
    `fetch` ne fait avancer quand sa version distante est lisible (#3068).
    La référence est rendue **complète** : le nom court `origin/main` se
    résout d'abord en `refs/tags/origin/main`, et une étiquette homonyme
    remplacerait la cible dans le diff de classe (B1 de la relecture cx2)."""
    try:
        remote = canon_mod.remote_branch(repo, target)
        if remote:
            full = "refs/remotes/" + remote
            if plan_git._commit(repo, full):
                return full
    except canon_mod.GitError:  # sonde illisible : le diff dira son erreur
        pass
    return target


#: #5404 : la racine git d'un dossier de travail du registre, une fois trouvée
#: (seul le positif) : un sous-processus par dossier et par gel sinon.
_TOPLEVELS: dict = {}


def repo_for_freeze(db, cfg, item: dict, frozen: str, *, extra_paths=(),
                    overview: list | None = None) -> tuple[str, str]:
    """Le dépôt local qui contient le commit gelé `frozen`, et ce commit résolu.

    L'hôte qui lit un lot (alerte SLO, vue) n'est pas forcément celui de son
    auteur : `radar` ne connaît pas toujours le dépôt du projet. On essaie donc,
    dans l'ordre, le dossier de travail de l'assigné (registre), le dépôt du
    projet (`repository`), tout dossier de travail local du registre, les
    chemins `extra_paths` de l'appelant, puis le dossier courant. Le premier
    dont le dépôt résout `frozen` en commit gagne.

    Rend `(dépôt, commit complet)` — le SHA résolu, jamais le préfixe reçu
    (#2564) — ou `("", "")` si aucun dépôt ne le résout : l'appelant ne conclut
    pas (jamais de classe rassurante par défaut). `overview` réutilise les
    lignes de `registry.overview` déjà lues par l'appelant (une passe = une
    lecture pour N lots, #2564) ; `None` les relit.

    #2851 : la sonde est locale (`plan_git.local_commit`). Un clone partiel
    d'un autre projet dont le commit manque lançait sinon un fetch paresseux
    (~10 s) avant d'échouer, et le balayage des dossiers du registre payait ce
    délai plusieurs fois par passe d'alertes.

    #8377 : un clone **déclaré** (dépôt de référence, miroir de relecteur)
    n'est pas tenu à jour par un minuteur ; un gel poussé après son dernier
    fetch y est absent et la porte restait « inconclusive ». Après le balayage
    local, un fetch borné de la tête exacte est tenté dans les clones déclarés
    (`declared_repo_paths`) et dans `extra_paths`, puis la sonde locale
    reprend. Le SHA exact décide : un clone qui ne l'obtient pas ne change
    rien au doute. La borne de #2851 tient : le réseau n'est touché que sur
    un gel réellement absent, une fois par clone et par tête."""
    from ... import db as db_mod, registry

    frozen = str(frozen or "").strip()
    if not frozen:
        return "", ""
    # #5404 : une passe à blanc ne sonde pas les clones (cinq balayages git par
    # `ameesh alerts`) ; la vraie passe seule conclut.
    if db_mod.is_dry_pass(db):
        return "", ""
    # #2786 : un gel qui ne nomme pas un commit hexadécimal (`HEAD`, une
    # branche) n'est jamais résolu dans le clone de l'hôte, qui lirait une
    # tête que personne n'a gelée (#2712) ; la lecture reste en doute.
    if not plan_git.commit_id(frozen):
        return "", ""
    candidates = []
    assignee = str((item or {}).get("assignee") or "").strip()
    try:
        if assignee:
            candidates.append((registry.get(db, assignee) or {}).get("cwd") or "")
    except Exception:  # noqa: BLE001 - registre illisible : les autres pistes
        pass
    declared: list[str] = []
    try:
        # #6984 : le dépôt du projet et les clones que l'hôte déclare pour lui
        # (`packet_watch`, `release`). Sur un hôte sans `radar`, la porte et la
        # lecture d'auteurs n'avaient aucune piste et rendaient un doute.
        declared = declared_repo_paths(cfg, item)
        candidates.extend(declared)
    except Exception:  # noqa: BLE001 - pas de réglage radar : les autres pistes
        pass
    try:
        rows = registry.overview(db) if overview is None else overview
        candidates.extend(str(row.get("cwd") or "") for row in rows)
    except Exception:  # noqa: BLE001 - registre illisible : les autres pistes
        pass
    candidates.extend(extra_paths or ())
    try:
        candidates.append(os.getcwd())
    except OSError:
        pass
    seen = set()
    for path in candidates:
        path = os.path.expanduser(str(path or "").strip())
        if not path or not os.path.isdir(path):
            continue
        try:
            # #6984 : un miroir bare est un dépôt lisible par SHA ; il n'a
            # simplement pas d'arbre de travail (`git_toplevel` le sautait).
            root = _TOPLEVELS.get(path) or canon_mod.git_repository(path)
        except Exception:  # noqa: BLE001 - pas un dépôt : piste suivante
            root = None
        if root:
            _TOPLEVELS[path] = root
        if not root or root in seen:
            continue
        seen.add(root)
        try:
            commit = plan_git.local_commit(root, frozen)
        except Exception:  # noqa: BLE001 - commit illisible : piste suivante
            continue
        if commit:
            return root, commit
    # #8377 : le gel peut avoir été poussé après le dernier fetch du clone
    # déclaré. La lecture tente le SHA exact sur l'origine de ce clone, puis
    # re-sonde ses objets locaux. `extra_paths` vient d'une marque de gel et
    # d'un clone canon : même confiance, même borne.
    # #2851 : sous une échéance de balayage (passe d'alertes), le fetch ne
    # prend que le temps qui reste ; une échéance épuisée laisse le doute
    # d'avant, sans ajouter un délai réseau à la passe.
    deadline = None
    timeout = plan_git.FETCH_FROZEN_TIMEOUT_S
    try:
        from ... import review_authors
        sweep = review_authors.active_sweep()
        if sweep is not None:
            deadline = sweep.deadline
            timeout = min(timeout, max(0.0, deadline.remaining()))
    except Exception:  # noqa: BLE001 - pas de balayage lisible : borne fixe
        pass
    if timeout <= 0.0:
        return "", ""
    branch = str((item or {}).get("branch") or "")
    fetched: set[str] = set()
    for path in list(declared) + list(extra_paths or ()):
        path = os.path.expanduser(str(path or "").strip())
        if not path or not os.path.isdir(path):
            continue
        try:
            root = _TOPLEVELS.get(path) or canon_mod.git_repository(path)
        except Exception:  # noqa: BLE001 - pas un dépôt : piste suivante
            root = None
        if not root or root in fetched:
            continue
        fetched.add(root)
        try:
            if not plan_git.fetch_frozen(root, frozen, branch,
                                         timeout=timeout, deadline=deadline):
                continue
            commit = plan_git.local_commit(root, frozen)
        except Exception:  # noqa: BLE001 - fetch ou sonde échoués : doute
            continue
        if commit:
            return root, commit
    return "", ""


def _doubtful_files(paths) -> list:
    """Les chemins d'un diff lu mais inclassable, tous sensibles (doute) : la
    politique manque, pas le diff, et les motifs de secours de la porte
    (`merge_queue.CRITICAL_SCOPE`) doivent encore y voir SQL, la sécurité ou la
    prod (revue #2394 : un doute à un avis ne tait pas un chemin critique)."""
    return [{"path": str(path), "class": SENSITIVE, "rule": None}
            for path in paths or () if str(path or "")]


def _light_reviews(canons) -> tuple[int, str]:
    """Le plancher d'avis d'un lot léger, au même commit que la politique.

    `reviews.light_reviews` du canon (#2642) est lu par le lecteur strict
    `mechanics`, jamais recopié ici : la porte de fusion et `paquet-candidats`
    lisent la classe, donc le même plancher que la désignation. Rend
    `(plancher, problème)` : 0 sans document mécanique (canon antérieur, ou
    canon en fichiers de travail sans commit exact — la transition bornée à la
    PR home qui le pose à 1), mais un document présent et illisible rend un
    problème que l'appelant traduit en doute, jamais en zéro rassurant.
    """
    from ... import mechanics
    value = 0
    for canon in canons or ():
        for source in getattr(canon, "sources", ()) or ():
            if (getattr(source, "mode", "") != "git" or not source.repo
                    or not source.commit or getattr(source, "prefix", "")):
                continue
            try:
                value = max(value, mechanics.light_reviews_at(source.repo,
                                                              source.commit))
            except mechanics.MechanicsAbsent:
                continue
            except mechanics.MechanicsError as exc:
                return value, str(exc)
    return value, ""


def _paused_min_hours(canons) -> int:
    """#6990 : le seuil de repli d'une famille en pause, au même commit.

    `reviews.paused_family_min_hours` est une **permission**, pas un plancher :
    elle n'est ouverte que si tous les canons lisibles la déclarent positive ;
    le plus long délai l'emporte, et un canon sans la clé rend 0 (aucun repli).
    Une lecture impossible laisse 0 sans rendre la classe douteuse : le
    plancher léger porte déjà le diagnostic d'un document illisible ; ici,
    l'absence de preuve ne s'accorde jamais.
    """
    from ... import mechanics
    paused = None
    enabled = None
    for canon in canons or ():
        for source in getattr(canon, "sources", ()) or ():
            if (getattr(source, "mode", "") != "git" or not source.repo
                    or not source.commit or getattr(source, "prefix", "")):
                continue
            try:
                declared = int(mechanics.paused_family_min_hours_at(
                    source.repo, source.commit))
            except (mechanics.MechanicsAbsent, mechanics.MechanicsError):
                declared = 0
            if declared <= 0:
                enabled = False
            elif enabled is None:
                enabled = True
            paused = declared if paused is None else max(paused, declared)
    return int(paused or 0) if enabled else 0


def _review_flags(canons) -> tuple[bool, bool, str]:
    """Les drapeaux d'avis du canon compilé, au même commit que la classe (#2726).

    `reviews.exclude_author_family` et `reviews.distinct_families` sont lus par
    le lecteur strict `mechanics` : la porte de fusion et le train les
    appliquent, ils ne sont pas recopiés ici. Le plus strict l'emporte entre
    canons : une exclusion demandée par un canon s'applique, et une double
    famille n'est levée que si tous les documents la lèvent. Rend
    `(exclude, distinct, problème)` : sans document mécanique (canon
    antérieur), le repli est le comportement historique (pas d'exclusion de
    famille, deux familles distinctes) ; un document présent et illisible rend
    un problème que l'appelant traduit en doute, jamais en repli rassurant.
    """
    from ... import mechanics
    exclude, distinct = False, None
    for canon in canons or ():
        for source in getattr(canon, "sources", ()) or ():
            if (getattr(source, "mode", "") != "git" or not source.repo
                    or not source.commit or getattr(source, "prefix", "")):
                continue
            try:
                declared_exclude, declared_distinct = mechanics.review_flags_at(
                    source.repo, source.commit)
            except mechanics.MechanicsAbsent:
                continue
            except mechanics.MechanicsError as exc:
                return True, True, str(exc)
            exclude = exclude or declared_exclude
            distinct = declared_distinct if distinct is None else distinct or declared_distinct
    return exclude, True if distinct is None else distinct, ""


def _train_reviews(federation, project: Optional[str], paths
                   ) -> tuple[int, dict, int, dict, str]:
    """Le nombre d'avis déclaré par chemin (`train_reviews`, PR85).

    Lu dans le **même document** que la politique de classe, donc au même
    commit : la désignation au gel, la porte de fusion et `paquet-candidats`
    lisent le même nombre (#2696, canon §7). Le maximum des règles applicables
    l'emporte ; un avis déclaré 2 sur un chemin léger ne reclasse pas le
    chemin, il exige le second avis.

    Rend aussi la lecture par chemin (#3542) : `nommés` porte, pour chaque
    chemin changé, le plus grand nombre d'une règle qui le **nomme** (un motif
    autre que `**`), et `attrape-tout` le plus grand nombre d'une règle `**`.
    La porte de fusion fait foi du nombre d'une règle qui nomme le chemin ; un
    `**` couvre tous les chemins sans en nommer aucun, il ne peut donc pas
    abaisser le plancher critique.

    #6990 : `repli` porte, pour chaque chemin changé, `{count, keyed}` — le
    plus grand nombre de règles qui le couvrent, et si **toutes** les règles de
    ce nombre déclarent `paused_family_reviews: 1`. Un chemin dont une règle
    au compte maximal ne l'accorde pas n'ouvre jamais le repli, et une règle
    mal formée rend un problème, jamais un accord muet.

    Un bloc absent (canon antérieur) ou un projet absent du bloc ne disent
    rien : 0, sans doute. Un bloc ou une règle illisible rend un problème que
    `class_of_paths` traduit en doute, jamais en zéro rassurant.
    """
    if not isinstance(federation, dict):
        return 0, {}, 0, {}, ""
    policies = federation.get("review_policies")
    if not isinstance(policies, dict):
        return 0, {}, 0, {}, ""
    block = policies.get("train_reviews")
    if block is None:
        return 0, {}, 0, {}, ""
    if not isinstance(block, dict) \
            or block.get("schema") != "ameesh-train-reviews-policy/1":
        return 0, {}, 0, {}, "review_policies.train_reviews: unknown schema"
    projects = block.get("projects")
    if not isinstance(projects, dict):
        return 0, {}, 0, {}, "review_policies.train_reviews.projects: not a mapping"
    declaration = projects.get(project)
    if declaration is None:
        return 0, {}, 0, {}, ""     # ce canon ne déclare pas les avis de ce projet
    rules = declaration.get("rules") if isinstance(declaration, dict) else None
    if not isinstance(rules, list):
        return 0, {}, 0, {}, ("review_policies.train_reviews.projects.%s.rules: not a list"
                              % project)
    wanted = [str(path) for path in paths or () if str(path or "")]
    value = 0
    pairs = []
    matched: dict[str, list[tuple[int, bool]]] = {path: [] for path in wanted}
    for index, rule in enumerate(rules):
        where = ("review_policies.train_reviews.projects.%s.rules[%d]"
                 % (project, index))
        if (not isinstance(rule, dict)
                or not {"paths", "reviews"} <= set(rule)
                or set(rule) - {"paths", "reviews", "paused_family_reviews"}):
            return 0, {}, 0, {}, "%s: expected {paths, reviews}" % where
        count = rule["reviews"]
        if type(count) is not int or count not in (1, 2):
            return 0, {}, 0, {}, "%s.reviews: expected 1 or 2" % where
        paused = rule.get("paused_family_reviews", 0)
        if type(paused) is not int or paused not in (0, 1) or paused > count:
            return 0, {}, 0, {}, ("%s.paused_family_reviews: expected 0 or 1, "
                                  "at most reviews" % where)
        patterns = rule["paths"]
        if (not isinstance(patterns, list) or not patterns
                or any(not isinstance(p, str) or not p.strip() for p in patterns)):
            return 0, {}, 0, {}, "%s.paths: nonempty strings required" % where
        try:
            compiled = tuple(review_mod.compile_glob(pattern) for pattern in patterns)
        except re.error as exc:
            return 0, {}, 0, {}, "%s.paths: invalid pattern (%s)" % (where, exc)
        hits = [path for path in wanted if any(rx.fullmatch(path) for rx in compiled)]
        if hits:
            value = max(value, count)
        for path in hits:
            matched[path].append((count, paused >= 1))
        pairs.append((patterns, count))
    try:
        named, wide = review_mod.declared_reviews(pairs, wanted)
    except re.error as exc:     # déjà validé ci-dessus : jamais un repli muet
        return 0, {}, 0, {}, ("review_policies.train_reviews.projects.%s.rules:"
                              " invalid pattern (%s)" % (project, exc))
    repli = {}
    for path, entries in matched.items():
        top = max((entry[0] for entry in entries), default=0)
        repli[path] = {"count": top,
                       "keyed": bool(entries) and all(
                           keyed for count, keyed in entries if count == top)}
    return value, named, wide, repli, ""


def _paused_eligible(files, named, repli, wide, light, project) -> bool:
    """#6990 : le repli de pause couvre-t-il **tous** les chemins changés ?

    Même lecture que la porte de fusion (`merge_queue._named_verdicts`) : une
    règle qui nomme le chemin fait foi du compte ; un `**` ne l'abaisse jamais ;
    un chemin critique explicite (`critical: true` du canon) ou un chemin
    critique non nommé garde deux avis. Le repli n'est ouvert que si chaque
    chemin à deux avis tombe sous une règle nommante à deux avis qui l'accorde
    (`paused_family_reviews: 1`). Un `**` accordant peut relever le compte sans
    l'abaisser ; un `**` non accordant interdit le repli sur tous les chemins.
    """
    from ... import merge_queue
    if not files:
        return False
    for entry in files:
        path = str(entry.get("path") or "")
        if not path:
            return False
        declared = repli.get(path) or {}
        count = int(declared.get("count") or 0)
        keyed = bool(declared.get("keyed"))
        floor = (int(light or 0) if str(entry.get("class") or "") == LIGHT
                 else merge_queue.SENSITIVE_REVIEWS)
        effective = max(floor, count, int(wide or 0))
        if entry.get("critical") is True:
            return False
        if named.get(path) is None and project in ("", "ameesh") \
                and merge_queue._entry_critical(entry):
            return False
        if effective <= 1:
            continue
        if named.get(path) is None or count != 2 or not keyed:
            return False
    return True


def class_of_paths(canons, project: Optional[str], paths) -> dict:
    """La classe des `paths` pour `project`, lue dans tous les canons.

    Rend `{class, why, files, policy_ref, doubt, project, light_reviews,
    train_reviews, train_reviews_paths, train_reviews_wide,
    exclude_author_family, distinct_families}` ; une politique
    illisible, un projet que **aucun** canon
    ne déclare (sans repli déclaré) ou des chemins inclassables rendent
    `sensitive` avec `doubt` — jamais une classe rassurante par défaut. Un
    canon qui déclare d'autres projets sans repli ne dit rien de celui-ci : il
    est ignoré, pas compté comme un doute. `light_reviews` est le plancher
    d'avis de la classe légère (#2642), lu au même commit ; la classe reste
    `light`, le plancher ne reclasse pas. `train_reviews` est le plus grand
    nombre d'avis déclaré par chemin (`train_reviews`, #2696) : la porte et
    `paquet-candidats` lisent le même nombre que la désignation au gel.
    `train_reviews_paths` porte le nombre des seules règles qui **nomment** un
    chemin changé et `train_reviews_wide` le nombre d'une règle `**` (#3542) :
    la porte fait foi du premier, et n'oppose son plancher critique qu'aux
    chemins qu'aucune règle ne nomme ; `**` ne l'abaisse jamais.
    `exclude_author_family` et `distinct_families` sont les drapeaux compilés
    du canon (#2726) : la porte exclut la famille d'un auteur et la double
    famille au compte d'avis requis au lieu de supposer un repli.
    `project` permet à la porte de n'appliquer ses motifs de secours qu'au
    projet ameesh, dont ils décrivent les chemins (#2696, cas pilote Nexlink).
    """
    canons = tuple(canons or ())
    light_reviews, light_problem = _light_reviews(canons)
    paused_min_hours = _paused_min_hours(canons)
    exclude_author_family, distinct_families, flags_problem = _review_flags(canons)
    train_reviews = 0
    train_named: dict = {}
    train_wide = 0
    paused_ok = paused_min_hours > 0
    if light_problem:
        return {"class": SENSITIVE, "files": _doubtful_files(paths),
                "policy_ref": "", "doubt": True, "project": project or "",
                "light_reviews": light_reviews, "train_reviews": 0,
                "train_reviews_paths": {}, "train_reviews_wide": 0,
                "exclude_author_family": True, "distinct_families": True,
                "why": "review light floor unreadable: %s" % light_problem}
    if flags_problem:
        return {"class": SENSITIVE, "files": _doubtful_files(paths),
                "policy_ref": "", "doubt": True, "project": project or "",
                "light_reviews": light_reviews, "train_reviews": 0,
                "train_reviews_paths": {}, "train_reviews_wide": 0,
                "exclude_author_family": True, "distinct_families": True,
                "why": "review flags unreadable: %s" % flags_problem}
    worst, why, files, ref = LIGHT, "", [], ""
    critical_paths = set()
    files_by_path = {}
    covered = False
    for canon in canons or ():
        root = str(getattr(canon, "root", "") or "")
        federation = getattr(canon, "federation", None)
        policy, problems = review_mod.policy_from_federation(federation, project)
        errors = [p for p in problems if p[1] == "error"]
        if errors and all(p[0] == review_mod.UNKNOWN_PROJECT for p in errors):
            # Ce canon ne couvre pas ce projet : sa politique n'en parle pas.
            continue
        if errors:
            return {"class": SENSITIVE, "files": _doubtful_files(paths),
                    "policy_ref": _ref(canon), "doubt": True,
                    "project": project or "",
                    "light_reviews": light_reviews,
                    "train_reviews": train_reviews,
                    "train_reviews_paths": train_named,
                    "train_reviews_wide": train_wide,
                    "exclude_author_family": exclude_author_family,
                    "distinct_families": distinct_families,
                    "why": "review policy unreadable (%s): %s"
                           % (root or "canon", errors[0][2])}
        covered = True
        try:
            result = review_mod.classify(policy, paths)
        except review_mod.ReviewError as exc:
            return {"class": SENSITIVE, "files": _doubtful_files(paths),
                    "policy_ref": _ref(canon), "doubt": True,
                    "project": project or "",
                    "light_reviews": light_reviews,
                    "train_reviews": train_reviews,
                    "train_reviews_paths": train_named,
                    "train_reviews_wide": train_wide,
                    "exclude_author_family": exclude_author_family,
                    "distinct_families": distinct_families,
                    "why": "cannot classify the change: %s" % exc}
        declared, declared_named, declared_wide, declared_repli, declared_problem = \
            _train_reviews(federation, project,
                           [entry["path"] for entry in result["files"]])
        if declared_problem:
            return {"class": SENSITIVE, "files": _doubtful_files(paths),
                    "policy_ref": _ref(canon), "doubt": True,
                    "project": project or "",
                    "light_reviews": light_reviews,
                    "train_reviews": train_reviews,
                    "train_reviews_paths": train_named,
                    "train_reviews_wide": train_wide,
                    "exclude_author_family": exclude_author_family,
                    "distinct_families": distinct_families,
                    "why": "review train counts unreadable (%s): %s"
                           % (root or "canon", declared_problem)}
        train_reviews = max(train_reviews, declared)
        train_wide = max(train_wide, declared_wide)
        for path, count in declared_named.items():
            train_named[path] = max(train_named.get(path, 0), count)
        if paused_ok:
            paused_ok = _paused_eligible(
                result["files"], declared_named, declared_repli,
                max(train_wide, declared_wide), light_reviews, project)
        if not ref:
            ref = _ref(canon)
        critical_paths.update(entry["path"] for entry in result["files"]
                              if entry.get("critical") is True)
        for entry in result["files"]:
            previous = files_by_path.get(entry["path"])
            if previous is None or RANK[entry["class"]] > RANK[previous["class"]]:
                files_by_path[entry["path"]] = entry
        # #2374 : un diff entièrement léger garde ses chemins. Sans eux, la
        # porte des avis (et l'ouverture de la relecture après fusion) ne peut
        # pas constater un chemin critique que le canon a classé `light`.
        if not files or RANK[result["class"]] > RANK[worst]:
            worst, files = result["class"], result["files"]
            why = "policy of %s" % (root or "canon")
    if not covered:
        return {"class": SENSITIVE, "files": _doubtful_files(paths), "policy_ref": "",
                "doubt": True, "project": project or "", "light_reviews": light_reviews,
                "train_reviews": 0,
                "train_reviews_paths": {}, "train_reviews_wide": 0,
                "exclude_author_family": exclude_author_family,
                "distinct_families": distinct_families,
                "why": "project %r is not declared by any canon (no fallback policy)"
                       % (project,)}
    # Le maximum du lot ne suffit pas : une exception de la porte (Markdown
    # léger) doit lire la classe la plus haute de chaque fichier, tous canons.
    files = [files_by_path[entry["path"]] for entry in files]
    for entry in files:
        if entry["path"] in critical_paths:
            entry["critical"] = True
    return {"class": worst, "why": why, "files": files, "policy_ref": ref,
            "doubt": False, "project": project or "", "light_reviews": light_reviews,
            "train_reviews": train_reviews,
            "train_reviews_paths": train_named,
            "train_reviews_wide": train_wide,
            "exclude_author_family": exclude_author_family,
            "distinct_families": distinct_families,
            # #6990 : le repli d'une famille en pause ne s'ouvre que si le
            # canon le déclare (seuil) et si toutes les règles à deux avis du
            # diff l'accordent ; la porte l'exige, jamais ne le suppose.
            "paused_family_min_hours": paused_min_hours if paused_ok else 0,
            "paused_family_reviews": 1 if paused_ok else 0}


def of_lot(db, lot: int, *, cfg=None, item: Optional[dict] = None,
           repo: Optional[str] = None, base: Optional[str] = None,
           head: Optional[str] = None, milestones: Optional[list] = None,
           canons=None, base_sha: Optional[str] = None) -> dict:
    """La classe du lot `lot` (`_of_lot`) et le plancher d'avis : celui posé
    par un pilote (#3183, `review_floor`) et celui d'une baisse d'exigence du
    canon (#3554, `canon_lowering`). `reviews_floor` ne reclasse jamais, il
    relève le compte de `merge_queue.required_verdicts` pour tous ses
    lecteurs (porte, désignation au gel, `paquet-candidats`)."""
    from ... import review_floor
    out = _of_lot(db, lot, cfg=cfg, item=item, repo=repo, base=base, head=head,
                  milestones=milestones, canons=canons, base_sha=base_sha)
    return review_floor.apply(out, db, lot, cfg=cfg)


def _of_lot(db, lot: int, *, cfg=None, item: Optional[dict] = None,
            repo: Optional[str] = None, base: Optional[str] = None,
            head: Optional[str] = None, milestones: Optional[list] = None,
            canons=None, base_sha: Optional[str] = None) -> dict:
    """La classe du lot `lot` ; ne lève jamais (tout doute rend `sensitive`).

    `item` évite une lecture de la base ; `repo`, `base` et `head` sont ceux
    que l'appelant a déjà résolus (la file de fusion connaît la tête gelée et
    le dépôt du clone). `base_sha` est la révision exacte de la cible quand
    l'appelant l'a déjà lue (la file de fusion à l'admission, #2318) : `base`
    reste son nom dans la trace, et le diff se lit depuis ce commit — une ref
    peut bouger entre la lecture et la classification. `milestones` et
    `canons` (liste ou lecteur différé) réutilisent les lectures groupées de
    l'appelant. Rend aussi `files`, `policy_ref`, `target`, `frozen_sha`,
    `why` et `doubt` (vrai quand la classe vient d'une lecture impossible, pas
    d'une politique), `light_reviews` (le plancher d'avis d'un lot léger,
    #2642), `train_reviews` avec `project` (le barème par chemin et le
    projet qui décide du repli de la porte, #2696) et les drapeaux compilés
    `exclude_author_family` / `distinct_families` (#2726) pour la trace, et,
    sur un lot du canon qui touche sa politique, `canon_lowering` (#3554) avec
    `reviews_floor=2` sur une baisse d'exigence. `paused_family_min_hours`
    (seuil compilé) et `paused_family_reviews` (1 quand toutes les règles à
    deux avis du diff accordent le repli, #6990) sont absents sur un doute :
    la porte les lit par `.get` et n'ouvre alors aucun repli.
    """
    out: dict = {"lot": int(lot), "class": SENSITIVE, "why": "", "files": [],
                 "policy_ref": "", "repo": repo or "", "target": base or "",
                 "base_sha": "", "frozen_sha": head or "", "doubt": True,
                 "project": "", "exclude_author_family": False,
                 "distinct_families": True}
    row = item if item is not None else work.get(db, lot)
    if row is None:
        out["why"] = "lot #%d not found" % lot
        return out
    out["project"] = str(row.get("app") or "")
    reason = release_reason(row)
    if reason:
        out.update({"class": RELEASE, "why": reason, "doubt": False})
        return out
    if not repo:
        repo = repository(cfg, row)
    if not repo:
        # #8377 : un hôte sans bloc `radar` (le profil d'un exécuteur, par
        # exemple) déclare le clone de l'app par `packet_watch`/`release` ;
        # sans cette lecture, la classe rendait « no repository known » et un
        # doute, alors que le dépôt déclaré portait le gel. Le chemin n'est
        # qu'une piste : la sonde et le SHA exact décident.
        try:
            for path in declared_repo_paths(cfg, dict(row or {})):
                try:
                    found = canon_mod.git_repository(
                        os.path.expanduser(str(path or "").strip()))
                except Exception:  # noqa: BLE001 - pas un dépôt : piste suivante
                    found = None
                if found:
                    repo = found
                    break
        except Exception:  # noqa: BLE001 - configuration illisible : doute
            pass
    out["repo"] = repo or ""
    if not repo:
        out["why"] = "no repository known for the lot"
        return out
    fetched = False
    if not head:
        freeze = plan_git.latest_freeze(work.milestones(db, lot) if milestones is None
                                        else milestones)
        if not freeze or not str(freeze.get("sha") or "").strip():
            out["why"] = "lot #%d is not frozen" % lot
            return out
        frozen = str(freeze["sha"]).strip()
        # #2786 : jamais de ref symbolique résolue ici (le `HEAD` d'un autre
        # clone a classé/fermé le mauvais commit, #2712).
        if not plan_git.commit_id(frozen):
            out["why"] = ("the freeze %r is not a commit id (the last freeze must "
                          "name the full commit)" % (frozen[:24],))
            return out
        # #8377/#2851 : la première sonde est locale. `_commit` sur un clone
        # partiel réveille le promisor (~24 s) avant de rendre l'absence ;
        # `local_commit` lit les objets seuls, puis le fetch explicite borné
        # ci-dessous décide. Le SHA exact reste la preuve.
        head = plan_git.local_commit(repo, frozen)
        if not head:
            # #8377 : le clone déclaré n'est pas tenu à jour par un minuteur ;
            # un gel poussé après son dernier fetch y est absent. La lecture
            # rapatrie la tête exacte avant de conclure au doute, puis relit
            # le commit — jamais un autre objet. Seul un dépôt **déclaré** est
            # fetché (le lot dit « dépôt déclaré ») : un arbre de passage ne
            # fait pas de réseau pour un SHA qui n'est pas le sien.
            declared_roots: set[str] = set()
            try:
                for path in declared_repo_paths(cfg, dict(row or {})):
                    try:
                        root = canon_mod.git_repository(
                            os.path.expanduser(str(path or "").strip()))
                    except Exception:  # noqa: BLE001 - piste illisible
                        root = None
                    if root:
                        declared_roots.add(os.path.realpath(root))
            except Exception:  # noqa: BLE001 - configuration illisible : doute
                declared_roots = set()
            if os.path.realpath(repo) in declared_roots:
                try:
                    fetched = plan_git.fetch_frozen(
                        repo, frozen, str(row.get("branch") or ""),
                        timeout=plan_git.FETCH_FROZEN_TIMEOUT_S)
                    head = plan_git.local_commit(repo, frozen) if fetched else None
                except (canon_mod.GitError, canon_mod.GitDeadline):
                    head = None
        if not head:
            out["why"] = "the freeze %s is not a commit of %s" % (frozen[:12], repo)
            return out
    out["frozen_sha"] = head
    # La cible résolue à l'atterrissage (celle du projet, ou `origin/HEAD`) peut
    # être `release/*` sans que la ligne du lot le dise : l'axe release se lit
    # sur elle aussi, normalisée (revue #544 r1). Mais quand l'appelant nomme
    # déjà la base (commit de cible frais, cible du paquet), elle seule fait
    # foi : relire `origin/HEAD` d'un clone pour la surclasser rendait
    # « release » un lot visant `main` (#2464, clone radar figé sur une release
    # périmée).
    landing = None if base else default_base(cfg, row, repo)
    if not base:
        base = landing
    out["target"] = base or ""
    out["base_sha"] = str(base or "")
    reason = release_reason(row, base)
    if reason:
        out.update({"class": RELEASE, "why": reason, "doubt": False})
        return out
    # #3068 : une cible que l'appelant n'a pas nommée (vue `work show`,
    # stagnation) se lit sur `origin/<cible>` avant la branche locale, comme la
    # file (#2207) : dans le clone partagé des agents, `main` local n'avance
    # pas, et le diff depuis lui rapportait au lot tout ce qui a été fusionné
    # depuis (#2955 léger affiché sensible, 60 fichiers au lieu de 3).
    revision = base_sha
    if not revision and landing:
        # #8377 B1 (cx2) : la base ne dépend pas du fetch de la tête fait dans
        # cet appel. Une tête déjà locale (rapatriée par `repo_for_freeze`, la
        # prévalidation ou une lecture précédente) n'autorise pas à lire
        # `origin/<cible>` resté en arrière : le diff rendrait au lot les
        # fusions déjà entrées dans la cible et pourrait le surclasser. La
        # cible publiée est donc relue à chaque classification ; la ref
        # partagée n'est pas déplacée et la lecture reste bornée
        # (`review_authors.TARGET_REFRESH_TIMEOUT`). Une forge muette laisse
        # la ref locale faire foi, comme avant. La base **nommée** par
        # l'appelant reste la sienne (#2464/#2505) : elle n'est jamais réécrite.
        revision = _refreshed_base(repo, base)
    revision = revision or (_landing_ref(repo, base) if landing else base)
    if not revision:
        out["why"] = "no target branch: freeze the lot or name its target"
        return out
    out["base_sha"] = str(revision)
    try:
        paths = canon_mod.git_range_paths(repo, revision, head)
    except canon_mod.GitError as exc:
        out["why"] = "cannot read the diff %s..%s: %s" % (revision, head[:12], exc)
        return out
    if not paths:
        out.update({"class": LIGHT, "why": "no file changed since %s" % revision,
                    "doubt": False})
        return out
    # #3554 : un diff du canon qui touche la politique (federation.yaml,
    # processus/mecanique.yaml, agents/**) est comparé aux politiques compilées
    # base/tête ; une baisse d'exigence relève le compte requis à deux avis.
    # Le lecteur est paresseux : hors de ces chemins, il ne lit rien.
    # #10318 : la conclusion est réglée par le journal du lot (la mesure datée
    # de la désignation fait foi, un doute journalisé tient) : la porte et le
    # quorum lisent la même conclusion pour un même gel, quel que soit l'hôte.
    from ... import canon_lowering
    lowering = canon_lowering.settled_for_lot(cfg, db, lot, repo, revision,
                                              head, paths)
    if lowering is not None and lowering.floor:
        out["reviews_floor"] = max(int(out.get("reviews_floor") or 0),
                                   lowering.floor)
        out["reviews_floor_by"] = "canon-policy-lowering"
        out["canon_lowering"] = lowering.to_dict()
    if canons is None:
        canons = work.configured_canons(cfg)
    elif callable(canons):
        canons = canons()
    if not canons:
        out["files"] = _doubtful_files(paths)
        out["why"] = "no readable canon: review policy unknown"
        return out
    result = class_of_paths(canons, row.get("app"), paths)
    out.update(result)
    out["why"] = "%s; %d file(s) since %s" % (result.get("why") or "policy",
                                              len(paths), revision)
    return out
