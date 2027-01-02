# SPDX-License-Identifier: AGPL-3.0-only
"""La porte du gel et du verdict — les jalons qui prouvent une tête relue (#2873).

Le gel (`frozen`) et le verdict (`verdict`) décident qu'une tête a été relue :
leur écriture, leur lecture et la résolution des têtes vivaient dans
`work.py`, la machine à états touchée par presque tous les lots. Elles vivent
ici pour que toute modification de la porte passe par les deux avis déclarés
au canon (§8, arbitrage mesh-design du 20/10/2026, #2872/#2873), sans
surclasser tout `work.py`.

`work.py` réexporte ces noms : les appelants (`ameesh work milestone`, `fire`,
`merge_queue`, la CLI…) ne changent pas. Le déplacement est sans changement
de comportement : mêmes messages, mêmes refus, mêmes traces.
"""
from __future__ import annotations

import os
import re
import sys
from typing import TYPE_CHECKING, Sequence

from . import storage

if TYPE_CHECKING:  # pragma: no cover - annotations seulement
    from .db import Db
    from .work import WorkError

#: les jalons d'un lot : `requested`, `merged`, `closed` et `delivered` sont
#: automatiques (0013, 0026, fermeture #988) ; `frozen`, `verdict`, `fire` et
#: `unfire` se déclarent par la CLI — le feu (`fire`/`unfire`, #1374) par
#: `ameesh work fire` seulement, qui vérifie qu'il porte sur le gel courant
#: (`ameesh.fire`). `reopened` est écrit par `work reopen` seul (#10177).
MILESTONE_KINDS = ("requested", "frozen", "verdict", "fire", "unfire", "merged", "closed",
                   "delivered", "reopened")
MANUAL_KINDS = ("frozen", "verdict", "fire", "unfire")
VERDICTS = ("ok", "blocked")

#: #2674 : un verdict ne compte à la porte (`merge_queue.review_gate`) que
#: s'il nomme la tête relue — un commit complet (40 ou 64 hexadécimaux), ou
#: une abréviation d'au moins 12 caractères **résolue** dans un dépôt (ou,
#: sans dépôt, dans la tête gelée courante). Un avis sans tête ne pouvait
#: jamais compter et laissait le lot des heures en « verdicts-missing ».
REVIEWED_HEAD_MIN = 12
_FULL_HEAD = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_REVIEWED_HEAD = re.compile(r"[0-9a-f]{%d,64}" % REVIEWED_HEAD_MIN)

#: #2786 : un gel écrit nomme un commit complet (40 ou 64 hexadécimaux) —
#: une abréviation hexadécimale d'au moins [`FROZEN_HEAD_MIN`] caractères est
#: résolue **dans le dépôt de l'auteur** et écrite complète. Une ref
#: symbolique (`HEAD`, une branche) est refusée : chaque lecteur la résolvait
#: dans SON clone, et le balayage d'un hôte a passé un lot en `merged` sur le
#: `HEAD` d'un autre arbre que celui gelé (#2712).
FROZEN_HEAD_MIN = REVIEWED_HEAD_MIN
#: #2786 (5) : la ligne machine de la note d'un gel qui dit dans quelles
#: branches d'intégration il n'était pas encore (le balayage y croit la
#: livraison par le contenu, même après une avance rapide).
FREEZE_ABSENT_MARK = "ameesh-freeze-absent:"
#: #2786 : la marque est une preuve machine, jamais une note d'appelant : une
#: ligne fournie par `--note` est retirée avant que le gel n'écrive la sienne
#: (sinon `--note "ameesh-freeze-absent: main"` contournerait le garde #2784).
FREEZE_ABSENT_LINE = re.compile(r"(?m)^[ \t]*ameesh-freeze-absent:[^\n]*(?:\n|$)")
#: #2971 : toute marque machine de la note de gel (`ameesh-freeze-absent`,
#: `ameesh-freeze-unverified`, `ameesh-freeze-unpublished`,
#: `ameesh-freeze-supersedes`, ...) est une preuve du gate, jamais une note
#: d'appelant. Le motif est générique pour couvrir aussi les marques des
#: branches #2962/#2989 : une ligne fournie par `--note` est retirée avant
#: l'écriture, comme `FREEZE_ABSENT_LINE` le fait pour `absent`.
#: #5025 : `ameesh-non-assignee:` est aussi une preuve machine (posée par
#: `work.non_assignee_warning`, imprimée par le CLI) : une ligne fournie par
#: `--note` doit disparaître comme les marques de gel, sinon l'appelant
#: fabrique un avertissement que le gate n'a pas produit.
#: Le motif juge une ligne déjà strippée : `add_milestone` strippe la note
#: finale, donc un blanc de tête (`\v`, `\f`, espace insécable) ne doit pas
#: cacher la marque (#2971, revue impl-05 — même classe que #2989 B).
FREEZE_MACHINE_LINE = re.compile(r"ameesh-(?:freeze-[a-z0-9-]+|non-assignee):")
#: #2989 : la ligne machine d'un gel qui déclare un gel antérieur **remplacé**
#: (un gel fantôme dont le SHA n'existe nulle part, ou un gel devenu objet
#: pendant après un force-push, hors de toute ref — #3399). Elle n'est écrite
#: que par `work milestone frozen --supersedes <id>`, jamais recopiée d'une note
#: d'appelant : la porte ignore alors le gel remplacé, avec la note du nouveau
#: gel comme trace. Sans elle, un gel antérieur absent bloque la provenance
#: (refus fermé de #2924 B5). Le filtre `--note` est celui, générique, de #2971
#: ci-dessus.
FREEZE_SUPERSEDES_MARK = "ameesh-freeze-supersedes:"
FREEZE_SUPERSEDES_RE = re.compile(
    r"(?m)^ameesh-freeze-supersedes:\s*(\d+)\s*$")

#: #2962 : un gel résolu localement mais absent de `origin/<branche>` après
#: rafraîchissement reste accepté (geler puis pousser dans le même tour est
#: permis), mais l'avertissement est explicite dans la sortie et dans la note.
FREEZE_UNPUBLISHED_MARK = "ameesh-freeze-unpublished:"
#: #2962 (exception du gel distant) : aucun dépôt de l'auteur n'est lisible
#: depuis l'hôte. La tête complète est écrite **avec une note**, jamais tenue
#: pour vérifiée : on ne devine pas un commit qu'aucun dépôt ne peut lire.
FREEZE_UNVERIFIED_MARK = "ameesh-freeze-unverified:"


def milestones(db: Db, item_id: int, limit: int = 100) -> list[dict]:
    """Les jalons d'un lot, du plus récent au plus ancien."""
    return storage.of(db).work.milestones(item_id, limit)


def _in_transaction(db: Db) -> bool:
    """True on an open transaction object (psql) or inside a psycopg block."""
    depth = getattr(db, "_depth", None)
    if depth is not None:
        return bool(depth)
    return int(getattr(db, "_tx_depth", 0) or 0) > 0


def frozen_head(db: Db, item_id: int) -> str:
    """Le SHA du dernier gel du lot, en minuscules ("" s'il n'est pas gelé)."""
    from . import plan_git
    freeze = plan_git.latest_freeze(milestones(db, item_id))
    return str((freeze or {}).get("sha") or "").strip().lower()


#: l'ancien nom privé de `work.py` (#2873) : la porte le garde pour ses
#: appelants et les tests qui lisaient la tête gelée.
_frozen_head = frozen_head


def _head_repos(db: Db, item: dict) -> list[str]:
    """Les dépôts où résoudre l'abréviation d'un verdict, sans réseau.

    Le répertoire courant est celui où `ameesh` est lancé (le plus souvent
    l'arbre du relecteur) ; le dépôt du projet vient du radar ; le dossier de
    travail de l'assigné, du registre. Aucun n'est autoritaire (seul `--repo`
    l'est) : une abréviation résolue dans l'un suffit, et l'absence de dépôt
    est dite par le refus."""
    candidates: list = [os.getcwd()]
    try:
        from . import lot_class
        candidates.append(lot_class.repository(getattr(db, "cfg", None), item))
    except Exception:  # noqa: BLE001 - réglages illisibles : pas de dépôt
        pass
    try:
        from . import fire
        candidates.append(fire._repo_of(db, item))
    except Exception:  # noqa: BLE001 - registre illisible : pas de dépôt
        pass
    # #2928 : une tête relue peut vivre dans le dépôt du canon (le cas des
    # lots `canon/**`), pas dans le dépôt du projet. Elle s'y résout, et la
    # preuve #1465 s'y écrit — sans cela le verdict s'écrivait sans reçu et
    # la porte sensible ne pouvait plus le compter.
    try:
        from . import canon as canon_mod
        for entry in canon_mod.configured(getattr(db, "cfg", None)):
            candidates.append(getattr(entry, "path", ""))
    except Exception:  # noqa: BLE001 - canon illisible : pas de dépôt
        pass
    seen: list[str] = []
    for path in candidates:
        path = str(path or "").strip()
        if path and path not in seen and os.path.isdir(path):
            seen.append(path)
    return seen


def _author_repos(db: Db, item: dict) -> list[str]:
    """Les dépôts **de l'auteur** lisibles depuis l'hôte (#2962).

    Seuls comptent le dépôt du projet (radar) et le dossier de travail de
    l'assigné (registre), pas le répertoire courant : `_head_repos` accepte le
    cwd comme lieu de résolution commode, mais il n'est pas la preuve que
    l'auteur peut lire sa propre tête. Un dossier qui existe sans être un
    checkout git n'est pas un dépôt lisible (`fire._checkout`)."""
    candidates: list = []
    try:
        from . import fire
    except Exception:  # noqa: BLE001 - pas de validateur : pas de dépôt
        return []
    try:
        from . import lot_class
        candidates.append(lot_class.repository(getattr(db, "cfg", None), item))
    except Exception:  # noqa: BLE001 - réglages illisibles : pas de dépôt
        pass
    try:
        candidates.append(fire._repo_of(db, item))
    except Exception:  # noqa: BLE001 - registre illisible : pas de dépôt
        pass
    seen: list[str] = []
    for path in candidates:
        where = fire._checkout(str(path or "").strip())
        if where and where not in seen:
            seen.append(where)
    return seen


def _proof_repo(db: Db, item: dict, sha: str,
                repo: str | None = None) -> str | None:
    """Le dépôt où `sha` se résout, pour la preuve exacte du jalon (#1465/#2928).

    Le répertoire courant d'un relecteur n'est pas celui de la tête relue
    quand elle vit dans un autre dépôt — le dépôt canon, par exemple. Sans ce
    dépôt, `proof_for_current_turn` ne résout pas le commit, n'écrit aucun
    reçu, et la porte sensible refuse désormais ce verdict : la preuve se
    résout donc là où le commit existe. Rend None quand aucun dépôt ne le
    connaît : un verdict de tour managé sera alors refusé (#3104), les autres
    déclarations gardent leur preuve facultative."""
    text = str(sha or "").strip().lower()
    if not text:
        return None
    from . import freeze_checks
    for where in ([repo] if repo else []) + _head_repos(db, item):
        if freeze_checks.commit_in(where, text):
            return where
    return None


def _proposed_head(db: Db, item: dict, frozen: str, repo: str | None = None) -> str:
    """La tête gelée proposée dans un refus, en abréviation valide (12+).

    Un gel ancien peut porter moins de 12 caractères : on le complète dans un
    dépôt quand l'un le connaît, sinon la proposition est vide (le refus dit
    alors de geler de nouveau avec la tête complète)."""
    return _complete_head(db, item, frozen, repo)[:12]


def _complete_head(db: Db, item: dict, frozen: str, repo: str | None = None) -> str:
    """La tête gelée telle quelle si elle a 12+ caractères, sinon le commit
    complet d'un dépôt qui la connaît, sinon "" (aucun `--sha` acceptable)."""
    head = frozen
    if head and len(head) < REVIEWED_HEAD_MIN:
        from . import freeze_checks
        for where in ([repo] if repo else []) + _head_repos(db, item):
            head = freeze_checks.commit_in(where, head) or head
            if len(head) >= REVIEWED_HEAD_MIN:
                break
    return head if len(head) >= REVIEWED_HEAD_MIN else ""


def verdict_sha(db: Db, lot, frozen: str) -> str:
    """#3307 : le `--sha` d'une commande de verdict proposée (reprise, SLO).

    Le SHA du gel est repris tel quel quand `reviewed_head` l'accepte (12+
    caractères) ; un gel historique plus court est complété dans un dépôt qui
    le connaît, sinon la commande proposée ne porterait qu'un `--sha` refusé
    (head-missing) : "" laisse l'appelant écrire `<frozen head>`."""
    head = str(frozen or "").strip().lower()
    if not head or len(head) >= REVIEWED_HEAD_MIN:
        return head
    try:
        from . import work
        item = work.get(db, int(lot)) or {"id": int(lot)}
        return _complete_head(db, item, head)
    except Exception:  # noqa: BLE001 - lot ou dépôt illisible : pas de --sha
        return ""


def _head_refusal(db: Db, item: dict, why: str, *,
                  repo: str | None = None) -> "WorkError":
    """Le refus nommé d'un verdict sans tête, avec la tête gelée proposée."""
    from .work import WorkError
    frozen = frozen_head(db, item["id"])
    proposed = _proposed_head(db, item, frozen, repo)
    if proposed:
        hint = ("the current frozen head is %s: pass it with `--sha %s`"
                % (proposed, proposed))
    elif frozen:
        hint = ("the current frozen head %s is too short to name a commit: freeze "
                "again with the full head" % frozen)
    else:
        hint = ("lot #%d has no frozen head yet: freeze it first "
                "(`ameesh work milestone %d frozen --sha <commit>`)"
                % (item["id"], item["id"]))
    return WorkError("%s; %s" % (why, hint))


def _require_verdict_note(db: Db, item: dict) -> None:
    """#6802 : refuse un OK sans note sur un lot que la classe de revue ne dit
    pas léger. Une classe illisible vaut `sensitive` (jamais rassurante)."""
    from .work import WorkError
    from . import lot_class
    try:
        klass = lot_class.of_lot(db, int(item["id"]), cfg=getattr(db, "cfg", None),
                                 item=item).get("class") or lot_class.DOUBT
    except Exception:  # noqa: BLE001 - classe illisible : doute
        klass = lot_class.DOUBT
    if lot_class.RANK.get(klass, lot_class.RANK[lot_class.DOUBT]) \
            < lot_class.RANK[lot_class.SENSITIVE]:
        return
    raise WorkError(
        "verdict refused (note-missing): an ok on %s lot #%d needs --note naming "
        "the head read, the files or functions checked and the findings (#6802)"
        % (klass, int(item["id"])))


def reviewed_head(db: Db, item: dict, sha: str, *, repo: str | None = None) -> str:
    """Le `sha` d'un verdict, vérifié et **résolu en tête complète** (#3329).

    Un avis ne compte à la porte (`merge_queue.review_gate`) que s'il nomme la
    tête relue : un commit **résolu** — dans `repo` (nommé par `--repo`, alors
    autoritaire), sinon dans le répertoire courant, le dépôt du projet ou celui
    de l'assigné — ou la tête gelée courante. #2962 : un texte de 40
    hexadécimaux n'est plus cru sur parole ; il doit se résoudre comme une
    abréviation, ou nommer exactement la tête gelée (le relecteur peut ne pas
    avoir le dépôt). Un `sha` vide, trop court, non hexadécimal ou non résolu
    est refusé avec la tête gelée proposée : le jalon n'est pas écrit, plutôt
    qu'un avis qui ne pourrait jamais franchir la porte.

    #3329 : le SHA est écrit **complet**. Une abréviation acceptée parce
    qu'elle préfixe la tête gelée était stockée telle quelle ; la demande de CI
    compare au SHA complet du gel et ne comptait alors aucun avis (cas réel :
    17614, `b2b895887a26`). Une abréviation résolue dans un dépôt rend le
    commit complet de ce dépôt ; une abréviation de la tête gelée rend la tête
    gelée elle-même. Le refus, lui, ne stocke rien."""
    text = str(sha or "").strip().lower()
    if not text:
        raise _head_refusal(
            db, item,
            "verdict refused (head-missing): a verdict must name the reviewed head — "
            "the full commit id, or an abbreviation of at least %d hex characters "
            "resolved in a repository (`--sha`)" % REVIEWED_HEAD_MIN)
    if not _REVIEWED_HEAD.fullmatch(text):
        raise _head_refusal(
            db, item,
            "verdict refused (head-missing): --sha %r is not a commit id: give the full "
            "head, or an abbreviation of at least %d hex characters (`--sha`)"
            % (sha, REVIEWED_HEAD_MIN), repo=repo)
    from . import freeze_checks
    # #2962 : une tête **complète** n'est plus crue sur parole. Elle vaut
    # quand elle nomme exactement la tête gelée courante (même si aucun dépôt
    # local ne la porte : la tête gelée fait foi, et `--repo` ne peut pas
    # l'effacer), sinon il faut un dépôt qui la résolve.
    full = bool(_FULL_HEAD.fullmatch(text))
    frozen = frozen_head(db, item["id"])
    if full and frozen == text:
        return text
    if repo:
        commit = freeze_checks.commit_in(repo, text)
        if commit:
            return commit
        raise _head_refusal(
            db, item,
            "verdict refused (head-unresolved): %s does not name a commit of %s"
            % (text, repo), repo=repo)
    for where in _head_repos(db, item):
        commit = freeze_checks.commit_in(where, text)
        if commit:
            return commit
    if not full and frozen.startswith(text):
        # #3329 : la tête gelée fait foi, et c'est **elle** qu'on écrit : une
        # abréviation stockée ne serait comptée par aucune demande de CI.
        return frozen
    raise _head_refusal(
        db, item,
        "verdict refused (head-unresolved): %s does not resolve to a commit here and "
        "does not name the current frozen head; pass --repo <clone> pointing to "
        "the repository holding this commit" % text, repo=repo)


def _freeze_refusal_target(repo: str, item: dict, refreshed: dict | None = None) -> str:
    """La cible du lot lue dans `repo` (`branch_target`, puis le dépôt), ou ''.

    #2786 : le clone est rafraîchi avant de lire la cible publiée — un
    `origin/<branche>` périmé ferait accepter un gel déjà livré (avis cx1)."""
    from . import plan_git
    cache = refreshed if refreshed is not None else {}
    try:
        # aucun remote : rien à rafraîchir, la cible locale fait foi. Le
        # premier fetch (origin) précède la résolution : une cible qui n'existe
        # qu'à la forge (`origin/HEAD`, `origin/main`) doit être lisible.
        if plan_git._out(repo, "remote"):
            plan_git.refresh_clone(repo, "", cache)
    except Exception:  # noqa: BLE001 - forge illisible : la cible reste lisible
        pass
    target = str((item or {}).get("branch_target") or "").strip()
    if not target:
        try:
            target = str(plan_git.declared_target(repo) or "").strip()
        except Exception:  # noqa: BLE001 - réglage illisible : cible inconnue
            target = ""
    if not target:
        try:
            target = str(plan_git.default_target(repo) or "").strip()
        except Exception:  # noqa: BLE001 - cible par défaut illisible
            target = ""
    if not target:
        return ""
    try:
        if plan_git._out(repo, "remote"):
            # la cible peut nommer un autre remote : rafraîchi à son tour
            plan_git.refresh_clone(repo, target, cache)
    except Exception:  # noqa: BLE001 - forge illisible : la cible reste lisible
        pass
    try:
        # la ref publiée (origin/<branche>), rafraîchie, fait foi
        return str(plan_git.published_target(repo, target) or target)
    except Exception:  # noqa: BLE001 - pas de remote : la cible reste lisible
        return target


def _refuse_freeze_already_in_target(repo: str, item: dict, full: str,
                                     refreshed: dict | None = None) -> None:
    """#2786 (4) : refuser un gel qui n'a aucun commit propre.

    Un gel déjà ancêtre de la cible au moment où il est posé ne prouvera
    jamais une livraison (cas #2784 : un ancien commit d'un autre lot, déjà
    dans `main`, gelé sans branche ni commit propre). La cible illisible ne
    conclut pas : le balayage la traitera en doute."""
    from . import plan_git
    from .work import WorkError
    target = _freeze_refusal_target(repo, item, refreshed)
    if not target:
        return
    try:
        target_commit = plan_git._commit(repo, target)
        if target_commit is None:
            return
        if plan_git._is_ancestor(repo, full, target):
            lot = int((item or {}).get("id") or 0)
            same = str(target_commit).strip().lower() == full.strip().lower()
            reason = (
                "the frozen head %s equals target %s: base == head, empty diff"
                % (full, target) if same else
                "the frozen head %s is already an ancestor of %s: no own commit, "
                "base == head (empty range)" % (full, target))
            raise WorkError(
                "freeze refused (already-in-target, empty-diff): %s in %s — no "
                "review is due; push the lot's commit and freeze its head (#2784), "
                "or for a production/delivery lot close it with its delivery proof: "
                "ameesh work close %s --delivered --sha %s; for notes only, close "
                "the lot as done: ameesh work close %s --done (#11828)"
                % (reason, repo, lot, full, lot))
    except WorkError:
        raise
    except Exception:  # noqa: BLE001 - cible illisible : le balayage tranchera
        return


def _freeze_absent_marker(db: Db, item: dict, full: str, repo: str | None,
                          refreshed: dict | None = None) -> str:
    """La ligne machine des branches où `full` n'était pas au gel (#2786 (5)).

    Le balayage y lira une preuve de livraison même après une avance rapide ;
    sans elle (gel antérieur), il retombe sur l'instant du jalon. N'est écrite
    que quand un dépôt de l'auteur porte le commit et que la cible **publiée a
    été lue après rafraîchissement** ; une forge illisible ou un fetch refusé
    n'écrit aucune marque d'absence (avis cx1), le balayage doutera plutôt
    que de deviner."""
    from . import freeze_checks, plan_git
    where = ""
    for candidate in ([repo] if repo else []) + _head_repos(db, item):
        if candidate and freeze_checks.commit_in(candidate, full):
            where = candidate
            break
    if not where:
        return ""
    try:
        tips = plan_git.integration_tips(where, refreshed=refreshed)
        if tips is None:            # forge non lue : aucune preuve d'absence
            return ""
        absent = sorted(name for name, tip in tips.items()
                        if not plan_git._is_ancestor(where, full, tip))
    except Exception:  # noqa: BLE001 - refs illisibles : pas de marque
        return ""
    if not absent:
        return ""
    return "ameesh-freeze-absent: " + " ".join(absent[:8])


def _freeze_repo_slug(db: Db, item: dict, full: str,
                      repo: str | None) -> str:
    """Le dépôt GitHub qui porte `full` (#6735), ou "".

    Le premier dépôt connu qui porte le commit (même ordre que la marque
    d'absence) ; une origine qui n'est pas un dépôt GitHub ne nomme rien."""
    from . import freeze_checks
    from . import review_designation_activation as activation
    for candidate in ([repo] if repo else []) + _head_repos(db, item):
        if candidate and freeze_checks.commit_in(candidate, full):
            return activation._configured_origin(candidate)
    return ""


def _unwatched_repo_refusal(db: Db, item: dict, slug: str) -> str:
    """Le refus nommé d'un gel dont la tête vit dans un dépôt que le veilleur
    CI ne suivra pas (#9819).

    Le veilleur suit les dépôts de `github.projects`, les compagnons déclarés
    hors paquet (`radar.projects.<p>.packets = false`) et ceux que des lots
    ouverts gèlent (marque `ameesh-freeze-repo`). Un gel dans un autre dépôt
    (une fourche, un dépôt sans lien) ne produirait ni ligne `ci_runs` ni
    courrier de fin de CI : l'auteur ne serait jamais réveillé. Le doute qui
    n'a pas de dépôt de projet déclaré ne refuse pas (rien à comparer)."""
    from . import lot_class, migrations, packet_guard, plan_github, radar
    cfg = getattr(db, "cfg", None)
    wanted = migrations.repo_key(slug)
    app = str((item or {}).get("app") or "").strip()
    if cfg is None or not wanted or not app:
        return ""
    try:
        own = plan_github.settings_of(cfg).repo_for(app)
    except Exception:  # noqa: BLE001 - réglages illisibles : pas de preuve
        return ""
    if not own:
        return ""
    own = migrations.repo_key(own)
    if wanted == own:
        return ""
    try:
        if packet_guard.outside_packets(wanted, cfg):
            return ""  # un lot du canon n'a pas de CI
        if lot_class._is_companion_slug(cfg, item, wanted):
            return ""
        declared = {str(url or "").strip().lower()
                    for url in plan_github.settings_of(cfg).projects.values()}
        if wanted in declared:
            return ""
        for project in radar.settings_of(cfg).projects.values():
            if (not getattr(project, "packets", True)
                    and str(getattr(project, "github", "") or "").strip().lower()
                    == wanted):
                return ""
    except Exception:  # noqa: BLE001 - un doute ne fabrique pas de refus
        return ""
    return ("freeze refused (ci-repo-not-watched): the frozen head lives in %s, "
            "which is neither the repository of project %s (%s) nor a companion "
            "repository the CI watcher follows (#9819): the end of CI would never "
            "wake the author. Freeze from %s, or declare the companion "
            "(`radar.projects.<p>` with `github` and `packets: false`)."
            % (wanted, app, own, own))


def _freeze_unpublished(db: Db, item: dict, full: str, repo: str | None,
                        refreshed: dict | None = None, *, where: str = "") -> str:
    """La ligne d'avertissement d'un gel absent de `origin/<branche>` (#2962).

    Le gel **n'est pas refusé** : geler puis pousser dans le même tour reste
    permis. Mais la tête n'est lisible par les autres hôtes qu'une fois la
    branche poussée ; le gel de #2914 sur 66a06cf0, jamais poussé, a envoyé
    une désignation sur une tête que personne ne pouvait lire. Le clone est
    rafraîchi avant la lecture (même cache `refreshed` que la marque #2786) ;
    une forge illisible ou un fetch refusé n'écrit rien, on ne devine pas.
    `where` est le dépôt qui a résolu la tête (rendu par `freeze_head`)."""
    from . import freeze_checks, plan_git
    branch = str((item or {}).get("branch") or "").strip()
    if not branch or not full:
        return ""
    holder = str(where or "").strip()
    if not holder:
        for candidate in ([repo] if repo else []) + _head_repos(db, item):
            if candidate and freeze_checks.commit_in(candidate, full):
                holder = candidate
                break
    if not holder:
        return ""
    try:
        if plan_git._out(holder, "remote", "get-url", "origin") is None:
            return ""                      # rien de publié à comparer
        cache = refreshed if refreshed is not None else {}
        if plan_git.refresh_clone(holder, "", cache).get("origin"):
            return ""                      # forge illisible : pas de devinette
        if plan_git._commit(holder, "refs/remotes/origin/" + branch) is None:
            detail = "branch not published"
        elif not plan_git._is_ancestor(holder, full, "refs/remotes/origin/" + branch):
            detail = "not in the published branch"
        else:
            return ""                      # la tête est publiée : rien à dire
    except Exception:  # noqa: BLE001 - refs illisibles : pas d'avertissement
        return ""
    return ("%s %s is not in origin/%s after refresh (%s); push the lot branch "
            "(freezing before pushing in the same turn stays allowed)"
            % (FREEZE_UNPUBLISHED_MARK, full[:12], branch, detail))


def _freeze_unresolved(text: str, repo: str | None = None) -> str:
    """Le refus nommé d'une tête de gel qu'aucun dépôt ne résout (#2962).

    Même message pour une abréviation et pour un commit complet : la tête
    complète n'est pas crue sur parole, elle doit être lisible quelque part.
    Le `repo` nommé est autoritaire ; hors `--repo`, le refus nomme les lieux
    où l'auteur peut geler."""
    if repo:
        return ("freeze refused (head-unresolved): %s does not name a commit of %s; "
                "freeze from the lot's worktree or pass --repo <the repository "
                "holding the commit>" % (text, repo))
    return ("freeze refused (head-unresolved): %s does not resolve to a commit "
            "in the author's repository (current directory, project repository, "
            "assignee's worktree); freeze from the lot's worktree or pass --repo "
            "<the repository holding the commit>" % text)


def _canon_review_coverage(db: Db, item: dict, sha: str, repo: str) -> str:
    """#5216 : refuse le gel d'un lot du canon qui perd un nombre d'avis ; rend
    la note d'une mesure incomplète. Tête non lue sur l'hôte : rien à mesurer."""
    from . import canon_review_coverage, lot_class
    from .work import WorkError
    cfg = getattr(db, "cfg", None)
    if not repo or not lot_class._canon_lot(item, lot_class.canon_clones(cfg))[0]:
        return ""
    refused, unmeasured = canon_review_coverage.for_freeze(
        cfg, repo, str(item.get("branch_target") or ""), sha)
    if refused:
        raise WorkError("freeze refused (canon-review-count): %s — declare the "
                        "count under review_policies.train_reviews (`ameesh canon "
                        "check`, #5191)" % "; ".join(refused))
    if unmeasured:
        return "canon-review-coverage: not measured: %s" % "; ".join(unmeasured)
    return ""


def _canon_host_versions(db: Db, item: dict, sha: str, repo: str) -> None:
    """#11850 : refuse le gel d'un lot du canon dont la tête ajoute une clé
    qu'un hôte inscrit ne lit pas encore (son lecteur strict refuserait tout
    le document, signature comprise). Cible illisible : sans base, toute clé
    datée de la tête est jugée introduite."""
    from . import canon_host_versions, canon_lowering, lot_class, plan_git
    from .work import WorkError
    cfg = getattr(db, "cfg", None)
    if not repo or not lot_class._canon_lot(item, lot_class.canon_clones(cfg))[0]:
        return
    try:
        target = (str(item.get("branch_target") or "")
                  or plan_git.default_target(repo) or "")
        _ref, tip = canon_lowering._revision(repo, target)
        base = canon_lowering._merge_base(repo, tip, sha) if tip else ""
    except Exception:  # noqa: BLE001 - cible illisible : base vide, tout jugé
        base = ""
    refused = canon_host_versions.for_freeze(db, repo, base, sha)
    if refused:
        raise WorkError("freeze refused (canon-key-unknown-to-host): %s" % refused)


#: #5562 : identité et dates figées du commit de fusion d'essai mesuré pour le
#: bloc des règles. Même arbre, même message, même commit : deux gels de la
#: même fusion n'écrivent qu'un objet pendant, que git élague ensuite.
_MERGE_IDENTITY = {
    "GIT_AUTHOR_NAME": "ameesh canon", "GIT_AUTHOR_EMAIL": "canon@ameesh.invalid",
    "GIT_AUTHOR_DATE": "@0 +0000",
    "GIT_COMMITTER_NAME": "ameesh canon", "GIT_COMMITTER_EMAIL": "canon@ameesh.invalid",
    "GIT_COMMITTER_DATE": "@0 +0000",
}


def _canon_merge_commit(root: str, target: str, head: str, deadline) -> tuple[str, str]:
    """#5562 : `(commit, pourquoi)` de la fusion d'essai de `head` dans `target`.

    `git merge-tree --write-tree` écrit l'arbre de la fusion sans toucher au
    working tree ; `commit-tree` en fait un commit **sans parent** (contenu
    figé, identité et date fixes) que `canon.load` lit comme une révision.
    Objet pendant : aucune ref ne le nomme, git l'élague. Un conflit, un arbre
    illisible ou une échéance ne sont pas des erreurs de la garde : la fusion
    n'est simplement pas mesurable (`commit` vide, `pourquoi` le dit)."""
    from . import canon as canon_mod
    proc = canon_mod._git(root, "merge-tree", "--write-tree", target, head,
                          deadline=deadline)
    if proc.returncode == 1:
        return "", "merge with the target conflicts"
    if proc.returncode != 0:
        text = proc.stderr.decode("utf-8", "replace").strip() \
            or "git merge-tree rc=%d" % proc.returncode
        return "", "merge with the target unreadable: %s" % text[:200]
    lines = proc.stdout.decode("utf-8", "replace").splitlines()
    tree = lines[0].strip() if lines else ""
    if not tree:
        return "", "merge with the target rendered no tree"
    made = canon_mod._git(root, "commit-tree", tree, "-m",
                          "ameesh canon rules-block merge", env_extra=_MERGE_IDENTITY,
                          deadline=deadline)
    commit = made.stdout.decode("utf-8", "replace").strip() if made.returncode == 0 else ""
    if not commit:
        text = made.stderr.decode("utf-8", "replace").strip() \
            or "git commit-tree rc=%d" % made.returncode
        return "", "merge result unreadable: %s" % text[:200]
    return commit, ""


def _canon_rules_block(db: Db, item: dict, sha: str, repo: str) -> str:
    """#5556/#5562 : refuse le gel d'un lot du canon dont la fusion avec la
    cible coupe le bloc des règles (`process-rules-block-too-long`) ; rend sinon
    la note qui donne la marge en octets, lue par l'auteur au gel et par le
    relecteur sur le jalon.

    Le canon n'a pas de CI : sans ce contrôle, la limite n'était vérifiée qu'à
    `canon check`, à la synchro et au placement, donc après fusion (home#248,
    43 octets de trop). #5562 : la tête seule ne suffit pas — deux lots du canon
    sous la limite, partis d'une cible plus ancienne, la coupent une fois
    fusionnés. On mesure donc la **fusion d'essai** de la tête avec la cible
    courante (celle que le gel vient de rafraîchir), pas la tête seule. Une
    cible déjà coupée ne refuse pas un lot qui ne l'aggrave pas : le manque
    (`over`, diagnostics compris) se compare. Mesure impossible (canon
    illisible, délai, fusion en conflit) : la note le dit, le gel n'attend pas ;
    une tête coupée reste alors jugée contre sa base, comme avant."""
    from . import canon as canon_mod, canon_lowering, lot_class, plan_git
    from .deadline import Deadline
    from .work import WorkError
    cfg = getattr(db, "cfg", None)
    canon_lot, clone = lot_class._canon_lot(item, lot_class.canon_clones(cfg)) \
        if repo else (False, None)
    if not canon_lot:
        return ""
    deadline = Deadline(canon_lowering.BUDGET_S)

    def measure(where: str, ref: str):
        loaded = canon_mod.load(where, ref=ref, deadline=deadline)
        if not loaded.readable:
            raise canon_mod.CanonError("canon unreadable at %s in %s" % (ref[:12], where))
        return canon_mod.process_block(loaded)

    # revue qa-01 : la tête se mesure d'abord dans `repo`, le dépôt où le gel
    # l'a résolue (un clone d'auteur distinct, home#248) ; le clone configuré
    # n'est qu'un repli. La cible, la fusion et la base se lisent dans le même
    # dépôt que la tête.
    roots = [repo] + ([clone] if clone and clone != repo else [])
    head, root, failures = None, "", []
    for where in roots:
        try:
            head, root = measure(where, sha), where
            break
        except Exception as exc:  # noqa: BLE001 - le gel n'attend pas une mesure cassée
            failures.append((str(exc) or type(exc).__name__)[:200])
    if not root:
        return "canon-rules-block: not measured: %s" % "; ".join(failures)
    if head is None:
        return ""

    # La cible courante. Une cible implicite se résout comme le dépôt la
    # déclare, jamais par le repli `HEAD` de `_revision` (le lot lui-même,
    # revue cx3 B1) : sans cible nommée, rien n'est fusionné.
    target, tip, why = "", "", "target not resolved"
    try:
        target = str(item.get("branch_target") or "") \
            or plan_git.default_target(root, deadline=deadline) or ""
        ref, tip = canon_lowering._revision(root, target, deadline) if target \
            else ("", "")
        if not tip:
            why = "target not resolved"
        elif ref == "HEAD":
            tip, why = "", "target unresolved (only HEAD)"
    except Exception as exc:  # noqa: BLE001 - cible illisible : pas de mesure
        tip, why = "", "target unreadable: %s" % (str(exc) or type(exc).__name__)[:160]

    merged = None
    if tip:
        try:
            merged_commit, why = _canon_merge_commit(root, tip, sha, deadline)
            if merged_commit:
                merged = measure(root, merged_commit)
                why = "" if merged is not None else "no rules block in the merge"
        except Exception as exc:  # noqa: BLE001 - fusion illisible : pas de mesure
            merged, why = None, "merge result unreadable: %s" % (
                str(exc) or type(exc).__name__)[:160]

    label = target or "the target"
    if merged is not None:
        if not merged.cut:
            head_note = ("; head alone: %s" % head.line()) if head.cut else ""
            return ("canon-rules-block: %s (merge result of %s into %s%s)"
                    % (merged.line(), sha[:12], label, head_note))
        target_block = None
        try:
            target_block = measure(root, tip)
        except Exception:  # noqa: BLE001 - cible illisible : aucune exemption
            target_block = None
        # Le manque (`over`, diagnostics compris) se compare, pas les octets de
        # règles — un diagnostic de plus coupe davantage à règles égales
        # (revue docs-01 #5556). Une cible déjà coupée et non aggravée passe.
        if target_block is not None and target_block.cut \
                and merged.over <= target_block.over:
            return ("canon-rules-block: %s (already cut at the target, %d bytes "
                    "over: not grown)" % (merged.line(), target_block.over))
        raise WorkError(
            "freeze refused (process-rules-block-too-long): %s — merging head %s "
            "into %s cuts the rules block (head alone: %s); a brief on the oldest "
            "served version loses the end of the rules; shorten the cards: %s "
            "(`ameesh canon check`, #5556/#5562)"
            % (merged.line(), sha[:12], label, head.line(), merged.cards))

    # Fusion non mesurable (conflit, cible absente, lecture cassée) : la tête
    # seule est jugée comme avant, et la note dit ce qui n'a pas été mesuré.
    if not head.cut:
        return "canon-rules-block: %s (%s)" % (head.line(), why)
    # Tête coupée : l'exemption ne vaut que contre la VRAIE cible. Une cible
    # introuvable ou illisible n'exempte rien : le gel est refusé.
    base_block = None
    if tip:
        try:
            base = canon_lowering._merge_base(root, tip, sha, deadline)
            if base and base != sha:
                base_block = measure(root, base)
        except Exception:  # noqa: BLE001 - base illisible : aucune exemption
            base_block = None
    # revue docs-01 : le manque (`over`, diagnostics compris) se compare, pas
    # les octets de règles — un diagnostic de plus coupe davantage à règles égales
    if base_block is not None and base_block.cut and head.over <= base_block.over:
        return ("canon-rules-block: %s (already cut at the base, %d bytes over: "
                "not grown)" % (head.line(), base_block.over))
    raise WorkError("freeze refused (process-rules-block-too-long): %s — a brief "
                    "on the oldest served version loses the end of the rules; "
                    "shorten the cards: %s (`ameesh canon check`, #5556/#5562)"
                    % (head.line(), head.cards))


def freeze_head(db: Db, item: dict, sha: str, *, repo: str | None = None,
                refreshed: dict | None = None,
                outcome: dict | None = None) -> str:
    """La tête d'un gel, écrite en commit complet (#2786, #2962).

    Un gel est une tête **immuable** : il ne peut nommer qu'un commit
    complet (40 ou 64 hexadécimaux), ou une abréviation hexadécimale d'au
    moins [`FROZEN_HEAD_MIN`] caractères, résolue ici — dans `repo` quand
    `--repo` le nomme (alors autoritaire), sinon dans le répertoire courant,
    le dépôt du projet ou le dossier de travail de l'assigné — et rendue
    complète pour être écrite. Tout le reste est refusé : une ref symbolique
    (`HEAD`, une branche) n'est jamais résolue, parce que chaque lecteur la
    résoudrait dans SON clone et que le balayage d'un autre arbre passerait
    le lot en `merged` sur un commit que personne n'a relu (#2712).

    #2962 : un SHA complet doit lui aussi se résoudre dans `repo` ou dans
    [`_head_repos`], pas seulement avoir 40 caractères hexadécimaux. Une
    tête que personne ne peut lire n'est pas un gel : elle a déjà envoyé une
    désignation sur un commit introuvable (#2914, 66a06cf0). **Décision pour
    le gel distant** — quand *aucun dépôt de l'auteur* n'est lisible depuis
    l'hôte (ni le dépôt du projet, ni le dossier de l'assigné), on **accepte**
    la tête complète **avec la note `ameesh-freeze-unverified`** : refuser
    ferait dépendre un gel d'un clone que l'hôte n'a pas, et la note dit
    exactement ce qui n'a pas été vérifié. C'est la seule exception ; dès
    qu'un dépôt de l'auteur est lisible, un SHA complet absent de tous les
    dépôts est refusé `head-unresolved`. Le répertoire courant ne fait jamais
    cette preuve (#2989 N2) : un clone de relecteur non fetché refuserait une
    tête valide ; seuls le dépôt du projet et le dossier de l'assigné
    (`_author_repos`) comptent.

    (4) : quand le dépôt de l'auteur est lisible, un commit déjà ancêtre de
    la cible **publiée rafraîchie** est refusé — il n'a aucun commit propre
    et ne prouverait aucune livraison (#2784). `refreshed` est le cache de
    fetch partagé avec [`_freeze_absent_marker`] et [`_freeze_unpublished`]
    pour un même gel. `outcome` (facultatif) reçoit le dépôt qui a résolu la
    tête ou la marque `unverified` : l'appelant en tire la note, sans
    redemander au disque. Le `sha` rendu est le commit complet à stocker."""
    from .work import WorkError
    text = str(sha or "").strip().lower()
    from . import freeze_checks
    if not text:
        raise WorkError(
            "freeze refused (head-missing): a freeze must name the frozen commit — "
            "the full 40-hex commit id, or an abbreviation of at least %d hex "
            "characters resolved in the author's repository (`--sha`)"
            % FROZEN_HEAD_MIN)
    if not _REVIEWED_HEAD.fullmatch(text):
        raise WorkError(
            "freeze refused (head-missing): --sha %r is not a commit id — a symbolic "
            "ref (HEAD, a branch) is never resolved for a freeze: resolve it first "
            "(`git rev-parse <ref>`) and pass the full commit id, or an abbreviation "
            "of at least %d hex characters (`--sha`)" % (sha, FROZEN_HEAD_MIN))
    if repo:
        resolved = freeze_checks.commit_in(repo, text)
        if not resolved or not resolved.lower().startswith(text):
            raise WorkError(_freeze_unresolved(text, repo))
        full = resolved.lower()
        if outcome is not None:
            outcome["repo"] = repo
        _refuse_freeze_already_in_target(repo, item, full, refreshed)
        return full
    candidates = _head_repos(db, item)
    for where in candidates:
        resolved = freeze_checks.commit_in(where, text)
        if resolved and resolved.lower().startswith(text):
            full = resolved.lower()
            if outcome is not None:
                outcome["repo"] = where
            _refuse_freeze_already_in_target(where, item, full, refreshed)
            return full
    if _FULL_HEAD.fullmatch(text):
        # #2962, exception du gel distant : aucun dépôt de l'auteur n'est
        # lisible, on ne peut pas prouver l'absence. La note `unverified` est
        # écrite par `milestone` ; on ne prétend pas que la tête est vérifiée.
        # #2989 N2 (revue dev2) : seuls le dépôt du projet et le dossier de
        # l'assigné font preuve d'absence — le cwd d'un relecteur peut être un
        # clone non fetché, il ne prouve rien.
        authors = _author_repos(db, item)
        if not authors:
            if outcome is not None:
                outcome["unverified"] = True
            return text
    raise WorkError(_freeze_unresolved(text))


def verify_recorded(db: Db, item_id: int, row: dict, sha: str, *, supersedes=()) -> dict:
    """#7353: a CLI success requires the exact journalled freeze and marks."""
    from .work import WorkError
    expected_id = int(row.get("id") or 0)
    try:
        recorded = next((mark for mark in milestones(db, item_id, None)
                         if int(mark.get("id") or 0) == expected_id), None)
    except Exception as exc:  # journal unavailable: never announce success
        raise WorkError("freeze not confirmed in journal for lot #%d: journal "
                        "unreadable; inspect the lot before retrying" % item_id) from exc
    required = {int(value) for value in supersedes or ()}
    actual = {int(value) for value in FREEZE_SUPERSEDES_RE.findall(
        str((recorded or {}).get("note") or ""))}
    if (not expected_id or not recorded or recorded.get("kind") != "frozen"
            or recorded.get("sha") != sha or not required.issubset(actual)):
        raise WorkError(
            "freeze not confirmed in journal for lot #%d at %s "
            "(milestone #%d, expected supersedes %s); do not treat static "
            "checks as a recorded freeze; inspect the lot before retrying"
            % (item_id, sha[:12], expected_id, sorted(required)))
    return recorded


def _carried_verdict_pairs(plan: dict | None) -> tuple[tuple[str, str], ...]:
    """#9886 : les couples `(acteur, tête)` des blocages que le report #2442
    s'apprête à copier sur la tête gelée, d'après le plan lu avant le gel.

    Le plan est une lecture préalable (`would_carry`) : la copie n'existe pas
    encore quand le courrier de la tête remplacée est requalifié. Sans ces
    couples, un blocage reporté perdrait son réveil (B mty-amh-impl-12)."""
    pairs: list[tuple[str, str]] = []
    for entry in (plan or {}).get("carried") or ():
        if str((entry or {}).get("verdict") or "") != "blocked":
            continue
        actor = str((entry or {}).get("actor") or "").strip()
        head = str((entry or {}).get("from") or "").strip()
        if actor and head and (actor, head) not in pairs:
            pairs.append((actor, head))
    return tuple(pairs)


def milestone(
    db: Db,
    item_id: int,
    kind: str,
    *,
    sha: str = "",
    actor: str = "",
    verdict: str | None = None,
    note: str = "",
    on_frozen=None,
    after_commit: list | None = None,
    outcome: dict | None = None,
    repo: str | None = None,
    supersedes: Sequence[int] | int | None = None,
    defer_designation: bool = False,
) -> dict:
    """Déclare un jalon que la machine à états ne peut pas déduire.

    `frozen` (la branche est gelée pour la revue), `verdict` (`ok` ou
    `blocked`, avec le `sha` relu), et `fire`/`unfire` (le feu du pilote et son
    retrait, #1374) sont les seuls déclarés : `requested`, `merged`, `closed`
    et `delivered` sont écrits automatiquement (transitions, fermeture et
    livraison hors cible : 0013, 0026, #988), les déclarer à la main serait un
    mensonge sur la frise.

    `verdict` (#2674, #2962) exige une tête relue : le `sha` est vérifié par
    [`reviewed_head`] avant toute écriture — un commit **résolu** dans un
    dépôt (ou `repo`), ou la tête gelée courante. Un texte complet de 40
    hexadécimaux n'est plus accepté sur parole. Sans résolution, le jalon est
    refusé avec la tête gelée courante proposée ; un avis qui ne peut pas
    compter à la porte n'est plus accepté en silence. `repo` (facultatif) est
    le dépôt nommé par `--repo`, où la tête doit alors se résoudre.
    Dans un tour managé (#3104), le verdict exige aussi sa preuve exacte :
    une tête gelée sans commit lisible ou une identité de provenance invalide
    refuse le verdict avant toute écriture, avec la cause et le remède.

    `frozen` (#2786, #2962) exige une tête **immuable** : le `sha` est vérifié
    par [`freeze_head`] avant toute écriture — commit complet **résolu** dans
    un dépôt (ou `repo`), ou abréviation hexadécimale d'au moins 12 caractères
    résolue dans le dépôt de l'auteur et alors écrite complète ; une ref
    symbolique (`HEAD`, une branche) est refusée, parce que chaque lecteur la
    résoudrait dans son propre clone. Un gel distant, sans aucun dépôt de
    l'auteur lisible, écrit la tête complète avec la note
    [`FREEZE_UNVERIFIED_MARK`]. Un gel résolu mais absent de
    `origin/<branche>` après rafraîchissement est accepté avec la note
    [`FREEZE_UNPUBLISHED_MARK`] (geler puis pousser dans le même tour).

    Le gel entre en `qa` depuis `intake` (par `build`) ou `build` avant la
    désignation (#3467). Les transitions, leur journal et le jalon sont
    atomiques. Un lot épinglé à un Process conserve son état (#3489) ;
    le jalon et la désignation sont enregistrés sans transition implicite.
    Un gel ne lève pas un état bloqué ou terminal.

    `supersedes` (#2989, #3399) nomme un ou des gels antérieurs du même lot que
    ce gel **remplace** ; la note reçoit alors la ligne machine
    [`FREEZE_SUPERSEDES_MARK`]. La lecture des auteurs (`review_authors`) garde
    les auteurs **connus** d'un gel remplacé dont le commit n'est plus contenu
    par une ref, et ne laisse plus bloquer ses seuls inconnus : c'est la
    réparation d'un gel fantôme (un SHA erroné écrit avant la validation de la
    CLI) ou d'un gel devenu objet pendant après un force-push (#3399). Le
    remplacement est refusé si le SHA nommé est encore **contenu par une ref
    locale ou distante** d'un dépôt connu : la marque ne vaut que pour un
    fantôme prouvé, et un gel encore accessible ne s'efface pas. Un objet
    seulement présent dans l'ODB, hors de toute ref, n'est plus un refus
    (#3399). Une ligne de note fournie par l'appelant est retirée : la marque
    ne se contourne pas. Seul `frozen` accepte `supersedes`.

    `on_frozen` (facultatif, #1617) : le callback du gel, appelé dans la
    transaction du jalon `frozen` avec `(tx, milestone, after_commit)`. Il
    laisse `after_commit` recevoir les écritures de fil différées
    (`mail.send(..., after_commit=…)`) ; c'est **l'appelant** qui vide la liste
    après le COMMIT qu'il tient (celui du `with` interne sur une connexion
    racine, celui de sa propre transaction si l'appel est imbriqué : un `with`
    imbriqué ne commite pas).

    Absent (le défaut), le gel **active la désignation automatique des
    relecteurs** (#2447) quand l'hôte lit un canon et que l'appel tient sa
    transaction : le hook de `review_designation_activation` est installé, et
    la liste `after_commit` créée ici est vidée après le COMMIT interne. Sur
    une transaction déjà ouverte, l'appelant garde la main : il fournit son
    hook et sa liste, comme le contrat #1617 l'exige. Un callback explicite
    l'emporte toujours (témoins, reprise hors hook).

    `outcome` (facultatif) reçoit la forme de la désignation du gel par défaut,
    pour le message de la CLI. Avant d'installer ce hook, un gel dont la tête
    est couverte par un report de verdicts (#2442) est reconnu par
    `verdict_carry.would_carry` : la désignation s'abstient alors et garde les
    relecteurs reportés, sans courrier (#2487). Le plan est lu **avant** la
    transaction du jalon. Sur une connexion racine, aucune lecture réseau
    ne se fait dans cette transaction. Un appel imbriqué reste dans la
    transaction de l'appelant, y compris ses lectures préparatoires Git/forge
    (dont l'inférence de branche) : l'appelant doit préférer la connexion
    racine s'il exige de ne tenir aucun verrou pendant ces lectures.

    Un regel de la **même tête** (#5481) ne redésigne pas : le hook garde les
    relecteurs et les avis acquis, sans courrier, et le lot reste `validated`
    (un regel du même SHA ne peut pas invalider un quorum rendu sur ce SHA).

    `defer_designation` (#5481) : le gel n'installe pas le hook de désignation.
    L'appelant (la CLI) fait d'abord le report des verdicts (`verdict_carry`)
    puis, s'il refuse, désigne réellement. Ainsi un regel d'adaptation de test
    n'écrit jamais aux relecteurs avant que le report ait été évalué. Le
    `outcome` reçoit alors `deferred=True` ; un gel de la même tête garde son
    hook propre, indépendant de ce drapeau.

    Le feu ne s'écrit pas ici sans contrôle : `ameesh.fire.give` vérifie qu'il
    porte sur le gel courant, et `ameesh.fire.withdraw` qu'un feu est actif.
    """
    from .work import WorkError, get
    if kind not in MILESTONE_KINDS:
        raise WorkError("unknown milestone: %r (%s)" % (kind, ", ".join(MILESTONE_KINDS)))
    if kind not in MANUAL_KINDS:
        raise WorkError(
            "milestone %s is automatic (lot transition or closing): only %s "
            "are declared by hand" % (kind, ", ".join(MANUAL_KINDS)))
    if kind == "verdict":
        if verdict not in VERDICTS:
            raise WorkError("missing or unknown verdict: %r (%s)"
                            % (verdict, ", ".join(VERDICTS)))
    elif verdict is not None:
        raise WorkError("a verdict only makes sense for the `verdict` milestone")
    if on_frozen is not None and kind != "frozen":
        raise WorkError("a freeze callback only makes sense for the `frozen` milestone")
    inferred_branch = None
    #: #7892 : porteurs ouverts déjà poussés dont ce gel retire le lot ; la
    #: note le dit (avertissement de l'auteur) et le pilote est prévenu après
    #: le COMMIT, dans le même geste. Aucun refus : un regel est souvent le
    #: correctif d'un rouge.
    packet_matches: list[dict] = []
    replaced: list[int] = []
    if supersedes is not None:
        if kind != "frozen":
            raise WorkError("--supersedes only makes sense for the `frozen` milestone")
        values = [supersedes] if isinstance(supersedes, int) else list(supersedes)
        for value in values:
            try:
                freeze_id = int(value)
            except (TypeError, ValueError):
                raise WorkError("--supersedes expects a freeze milestone id, got %r"
                                % (value,))
            if freeze_id <= 0:
                raise WorkError("--supersedes expects a freeze milestone id, got %r"
                                % (value,))
            if freeze_id not in replaced:
                replaced.append(freeze_id)
    item = get(db, item_id)
    if item is None:
        raise WorkError("lot %s not found" % item_id)
    if kind == "frozen":
        # #10165 : la session de rôle d'un agent ne regèle pas un lot qui a sa
        # propre session chez cet agent ; le gel (et la branche qu'il infère)
        # appartient à cette session.
        from .work import role_session_write_refusal
        refusal = role_session_write_refusal(db, item, "freeze")
        if refusal:
            raise WorkError(refusal)
    # #2971 : `--note` ne fournit aucune preuve machine de gel. Le retrait est
    # fait ici, avant les marques que le gate ajoute lui-même, pour que
    # `unverified`/`unpublished` (#2962) et `supersedes` (#2989) restent
    # écrites par le gate et ne soient jamais effacées par un appelant.
    # #2971 (revue impl-05) : `add_milestone` strippe la note finale. Un filtre
    # ligne à ligne sur `^[ \t]*` laissait donc une ligne machine précédée d'un
    # blanc Unicode (`\v`, `\f`, espace insécable) devenir valide après ce
    # strip ; retirer une autre ligne pouvait aussi l'exposer. On juge chaque
    # ligne sur sa forme strippée — exactement celle que la lecture verra — puis
    # on strippe l'ensemble : aucune marque fournie par `--note` ne survit.
    note = "\n".join(
        line for line in str(note or "").splitlines()
        if not FREEZE_MACHINE_LINE.match(line.strip())).strip()
    if kind == "verdict":
        # #2674 : refuser à l'écriture un avis qui ne nomme pas la tête relue.
        sha = reviewed_head(db, item, sha, repo=repo)
    elif kind == "frozen":
        # #2786 : écrire une tête immuable, jamais une ref que chaque lecteur
        # résoudrait dans son clone. Le cache de fetch est partagé avec la
        # marque (5) : la cible publiée n'est rafraîchie qu'une fois.
        refreshed: dict = {}
        freeze_info: dict = {}
        sha = freeze_head(db, item, sha, repo=repo, refreshed=refreshed,
                          outcome=freeze_info)
        from . import freeze_branch
        freeze_branch.guard_ownership(db, item, sha,
                                      branch=str(item.get("branch") or "").strip(),
                                      repo=repo or str(freeze_info.get("repo") or ""))
        # #6161 : ne pas laisser un gel validé invisible au composeur.
        if not str(item.get("branch") or "").strip():
            from . import freeze_branch
            from .work import is_detached
            inferred_branch, branch_warning = freeze_branch.published_branch(
                repo or str(freeze_info.get("repo") or ""), sha, item_id=item_id)
            if inferred_branch and is_detached(
                    storage.of(db), item_id, inferred_branch):
                branch_warning = (freeze_branch.missing_warning(item_id)
                                  + " (published branch explicitly detached)")
                inferred_branch = None
            if inferred_branch:
                freeze_branch.guard_ownership(db, item, sha, branch=inferred_branch,
                                              repo=repo or str(freeze_info.get("repo") or ""))
                item = dict(item, branch=inferred_branch)
            elif branch_warning:
                note = (note + "\n" if note else "") + branch_warning
        if (not str(item.get("branch") or "").strip()
                and (repo or freeze_info.get("repo"))):
            from . import freeze_checks
            if freeze_checks.changed_paths(
                    db.cfg, item, repo or str(freeze_info.get("repo") or ""), sha) == []:
                raise WorkError(
                    "freeze refused (notes-only): no own branch and no delta; "
                    "close lot #%s as done with its notes instead of freezing; "
                    "for a production/delivery lot close it with its delivery "
                    "proof: ameesh work close %s --delivered --sha %s"
                    % (item_id, item_id, sha))
        # #3589 : un lot empilé sur un parent ouvert ne gèle pas des copies
        # de la tête gelée de ce parent (même patch-id, tête absente) : le
        # refus donne le `git rebase --onto` exact. Lecture seule, avant
        # toute écriture ; un doute (dépôt, cible, patch-id) ne refuse pas.
        from . import freeze_stack
        freeze_stack.guard(
            db, item, sha, repo=repo or str(freeze_info.get("repo") or ""),
            target=str(item.get("branch_target") or ""))
        # #7760 : un lot démarré sur la tête gelée d'un lot validé qu'il
        # chevauche (dépendance déclarée) ne gèle pas une base antérieure à
        # cette tête : le gel prouve le démarrage sur la tête relue.
        freeze_stack.guard_start_base(
            db, item, sha, repo=repo or str(freeze_info.get("repo") or ""))
        # #5216 : le canon n'a pas de CI ; le contrôle de `canon check` (#5191)
        # refuse ici le lot qui laisse un chemin non léger sans nombre d'avis.
        coverage_note = _canon_review_coverage(
            db, item, sha, repo or str(freeze_info.get("repo") or ""))
        if coverage_note:
            note = (note + "\n" if note else "") + coverage_note
        # #11850 : une clé nouvelle attend les hôtes inscrits qui la lisent.
        _canon_host_versions(db, item, sha, repo or str(freeze_info.get("repo") or ""))
        # #5556 : la marge du bloc des règles, montrée avant fusion ; un bloc
        # coupé à la tête gelée est refusé ici, pas découvert au brief.
        rules_note = _canon_rules_block(
            db, item, sha, repo or str(freeze_info.get("repo") or ""))
        if rules_note:
            note = (note + "\n" if note else "") + rules_note
        # #7892 : un gel ou un regel d'une unité d'un porteur ouvert déjà
        # poussé la sort du paquet à la recomposition (#4581). L'auteur lit
        # l'avertissement dans la sortie du gel (la ligne machine de la note)
        # et le pilote reçoit le courrier après le COMMIT. Une lecture
        # impossible ne change jamais le gel : l'incertitude ne fabrique pas
        # d'avis.
        try:
            from . import freeze_packet
            packet_matches = freeze_packet.pushed_carriers(
                db, item_id, sha, repo=repo or str(freeze_info.get("repo") or ""))
            if packet_matches:
                note = (note + "\n" if note else "") + "\n".join(
                    freeze_packet.note_lines(item_id, sha, packet_matches))
        except Exception:  # noqa: BLE001 - le gel est la preuve ; l'avis est au mieux
            packet_matches = []
        # (5) : la marque des branches où le gel était absent, pour que le
        # balayage ne confonde pas une livraison (avance rapide) avec un gel
        # déjà dans la cible. C'est une preuve machine : une ligne fournie par
        # l'appelant (`--note`) est ignorée et refaite ici (#2786, avis dev4).
        # #2989/#3399 : la marque de remplacement est écrite ici, après le
        # filtre générique de #2971 qui a déjà retiré toute marque fournie par
        # `--note` (blanc de tête compris). `replaced` ne porte que des gels
        # fantômes (SHA absent) ou devenus objets pendants après un force-push
        # (présents dans l'ODB mais hors de toute ref locale et distante),
        # vérifiés ci-dessous.
        if replaced:
            # #2989 : la déclaration ne vaut que pour un gel antérieur du même
            # lot (la ligne machine est écrite ici, jamais recopiée).
            prior = {int(row.get("id") or 0): row
                     for row in milestones(db, item_id, None)}
            from . import freeze_checks, plan_git
            known = ([repo] if repo else []) + _head_repos(db, item)
            for freeze_id in replaced:
                row = prior.get(freeze_id)
                if row is None or row.get("kind") != "frozen":
                    raise WorkError(
                        "--supersedes %s: not a prior `frozen` milestone of lot #%d"
                        % (freeze_id, item_id))
                replaced_sha = str(row.get("sha") or "").strip()
                # #2989 (N1 de la revue dev2) : la marque ne vaut que pour un
                # fantôme **prouvé**. #3399 : la présence de l'objet dans l'ODB
                # n'est pas une preuve d'accessibilité — un force-push laisse le
                # commit hors de toute ref. On refuse tant qu'une ref locale ou
                # **distante** d'un dépôt connu le contient encore (le refus
                # fermé B5 garde sa force pour un gel accessible) ; sinon le
                # remplacement est permis.
                if not replaced_sha:
                    continue
                for where in known:
                    if not where or not freeze_checks.commit_in(where, replaced_sha):
                        continue
                    why: list[str] = []
                    reachable = plan_git.ref_reachable(
                        where, replaced_sha, why=why)
                    if reachable is None:
                        # #3835 : un délai n'est pas un dépôt cassé ; le refus
                        # le dit et n'invite pas à purger des refs pour rien.
                        if why and why[0] == "timeout":
                            raise WorkError(
                                "--supersedes %s: freeze %s is present in %s but "
                                "its accessibility could not be established: the "
                                "ref reachability check timed out after %gs — "
                                "cannot prove it is out of every ref; retry once "
                                "the repository answers (a freeze that may still "
                                "be accessible is never replaced, #2989/#3399)"
                                % (freeze_id, replaced_sha[:12], where,
                                   plan_git.REACHABLE_TIMEOUT_S))
                        raise WorkError(
                            "--supersedes %s: freeze %s is present in %s and its "
                            "refs cannot be read (%s) — cannot prove it is out of "
                            "every ref; refusing to replace a freeze that may still "
                            "be accessible (#2989/#3399)"
                            % (freeze_id, replaced_sha[:12], where,
                               why[0] if why else "unreadable"))
                    if reachable:
                        raise WorkError(
                            "--supersedes %s: freeze %s is still reachable from a "
                            "ref of %s — only a freeze absent from every known "
                            "repository or kept out of every ref after a force-push "
                            "(a proven ghost) can be replaced (#2989/#3399)"
                            % (freeze_id, replaced_sha[:12], where))
                    # #3399 B1 : une ref **distante** non rapatriée (tag, branche
                    # hors du refspec de fetch) ne se voit pas localement. On lit
                    # l'annonce de chaque remote ; preuve impossible = refus.
                    remotes = [
                        name for name in plan_git._git_remotes(where)
                        if plan_git._out(where, "remote", "get-url", name)]
                    for remote in remotes:
                        distant = plan_git.remote_reachable(
                            where, replaced_sha, remote)
                        if distant is None:
                            raise WorkError(
                                "--supersedes %s: freeze %s is present in %s but "
                                "the remote refs of %s cannot be verified — cannot "
                                "prove it is out of every ref; refusing to replace "
                                "a freeze that may still be accessible "
                                "(#2989/#3399)"
                                % (freeze_id, replaced_sha[:12], where, remote))
                        if distant:
                            raise WorkError(
                                "--supersedes %s: freeze %s is still reachable "
                                "from a remote ref of %s (%s) — only a freeze "
                                "absent from every known repository or kept out of "
                                "every ref after a force-push (a proven ghost) can "
                                "be replaced (#2989/#3399)"
                                % (freeze_id, replaced_sha[:12], where, remote))
            note = (note + "\n" if note else "") + "\n".join(
                "%s %d" % (FREEZE_SUPERSEDES_MARK, freeze_id)
                for freeze_id in replaced)
        # #2962 : un gel distant sans dépôt d'auteur lisible est écrit avec sa
        # note ; un gel résolu mais pas encore poussé n'est pas refusé, mais
        # l'avertissement `freeze-unpublished` est explicite (note et sortie).
        if freeze_info.get("unverified"):
            note = ((note + "\n" if note else "")
                    + "%s no repository of the author is readable from this host; "
                      "%s is written unverified (freeze from the lot's worktree or "
                      "pass --repo)" % (FREEZE_UNVERIFIED_MARK, sha[:12]))
        else:
            warning = _freeze_unpublished(
                db, item, sha, repo, refreshed,
                where=str(freeze_info.get("repo") or ""))
            if warning:
                note = (note + "\n" if note else "") + warning
        marker = _freeze_absent_marker(db, item, sha, repo, refreshed)
        if marker:
            note = (note + "\n" if note else "") + marker
        # #6735 : le dépôt GitHub de la tête, pour qu'un gel ultérieur d'un
        # autre dépôt du même lot ne lise pas celui-ci dans son propre clone.
        # #9819 : un gel dans un dépôt que le veilleur CI ne suit pas est
        # refusé nommément — sans ligne `ci_runs`, la fin de CI ne réveillerait
        # jamais l'auteur (cas #9808, manaty-its).
        from . import review_authors
        slug = _freeze_repo_slug(db, item, sha, repo)
        if slug:
            refusal = _unwatched_repo_refusal(db, item, slug)
            if refusal:
                raise WorkError(refusal)
            note = ((note + "\n" if note else "")
                    + "%s %s" % (review_authors.FREEZE_REPO_MARK, slug))
        # #11818 : une sortie signée sur une tête antérieure reste valable sur
        # cette tête si le range-diff prouve le contenu inchangé (renumérotation
        # pure ou conflit résolu des deux côtés près). Le report est journalisé
        # dans la note du gel (ligne machine, avec décision, deux têtes, bases
        # et empreinte du range-diff) ; une différence non admise refuse le gel
        # avec la ligne exacte et demande une nouvelle signature sur cette tête.
        from . import review_provenance_exit
        carried_reports = review_provenance_exit.reports_at_freeze(
            db, item, sha, repo=repo or str(freeze_info.get("repo") or ""),
            cfg=getattr(db, "cfg", None))
        if carried_reports:
            note = ((note + "\n" if note else "")
                    + "\n".join(review_provenance_exit.report_lines(
                        carried_reports)))
    # #1465 : un gel ou un verdict déclaré dans un tour managé emporte la
    # preuve exacte de son origine (acteur, session, tour, harnais, sha
    # complet). Hors tour (orchestrateur, humain), le jalon s'écrit sans
    # preuve : l'origine reste inconnue, jamais devinée par proximité.
    # #2928 : la preuve se résout dans le dépôt qui porte la tête (le canon
    # pour un lot `canon/**`), pas seulement dans le répertoire courant.
    from . import review_provenance
    try:
        proof = review_provenance.proof_for_current_turn(
            db, actor=actor, sha=sha, cwd=_proof_repo(db, item, sha, repo),
            required=kind == "verdict" and bool(os.environ.get("AMEESH_TURN_ID", "").strip()))
    except review_provenance.ProvenanceError as exc:
        raise WorkError("verdict refused (provenance-missing): %s" % exc) from exc
    # #6802 : dans un tour managé, un OK sans note sur un lot sensible
    # (release, ou classe douteuse) est refusé : la note porte la lecture
    # (tête lue, fichiers, constats), seule trace qui survit à la session.
    if (kind == "verdict" and verdict == "ok" and not note
            and os.environ.get("AMEESH_TURN_ID", "").strip()):
        _require_verdict_note(db, item)
    if proof and not actor:
        actor = proof["actor"]
    if kind == "frozen":
        # #5006 : un gel par un agent qui n'est plus l'assigné est signalé
        # dans la note du jalon (et la sortie), jamais refusé.
        from .work import non_assignee_warning
        stranger = non_assignee_warning(getattr(db, "cfg", None), db, item, actor)
        if stranger:
            note = (note + "\n" if note else "") + stranger
    drain: list | None = None
    prepared = None
    same_head = False
    carried_pairs: tuple[tuple[str, str], ...] = ()
    carry_repo = ((os.path.abspath(repo) if repo else str(freeze_info.get("repo") or ""))
                  if kind == "frozen" else "")
    previous = None
    if kind == "frozen":
        # #5481 : un regel qui nomme exactement la tête déjà gelée ne remet
        # pas le quorum en jeu et ne redésigne pas. La lecture est bornée et
        # ne fait jamais perdre le gel. Le raccourci ne vaut que s'il a quelque
        # chose à garder (désignation acquise ou dispense) et si aucun siège
        # vivant n'attend encore un verdict sur cette tête (#4582) ; la
        # décision et ses lectures vivent dans la désignation.
        from . import review_designation_activation as activation
        try:
            previous = activation.same_head_settled(
                db, getattr(db, "cfg", None), item_id, sha, item)
        except Exception:  # noqa: BLE001 - lecture ratée : gel normal
            previous = None
        same_head = previous is not None
    if kind == "frozen" and on_frozen is None:
        from . import review_designation_activation as activation
        cfg = getattr(db, "cfg", None)
        if activation.enabled(cfg) and not _in_transaction(db):
            if same_head:
                on_frozen = activation.same_head_hook(outcome, previous=previous)
            elif defer_designation:
                # #5481 : ne pas désigner avant que le report des verdicts
                # (#2442) ait été évalué. Quand le plan du report couvre la
                # tête, le hook n'écrit que la marque gardée (aucun courrier)
                # et évite la lecture préparée. Sinon la désignation attend :
                # la CLI exécute le report juste après le gel et ne désigne
                # qu'après son refus. Le refus #3742 (familles impossibles)
                # reste un fait du gel : la lecture préparée et le hook de
                # contrôle le portent sur ce chemin différé.
                plan = activation.carried_plan(cfg, db, item_id, sha,
                                               repo=carry_repo or None)
                carried_pairs = _carried_verdict_pairs(plan)
                carried = (plan if plan and not plan.get("refused") else None)
                if carried:
                    on_frozen = activation.hook(cfg, outcome, carried=carried)
                else:
                    target = activation.prepare_target(cfg, db, item, sha,
                                                         hint=carry_repo)
                    activation.prefetch_freeze_objects(db, item, target, sha)
                    prepared = activation.prepare_for_freeze(
                        cfg, db, item, sha, target=target, actor=actor, proof=proof)
                    on_frozen = activation.freeze_check_hook(cfg, outcome,
                                                             prepared=prepared)
            else:
                # #2487 : un gel réaligné dont les verdicts vont être reportés
                # n'appelle pas de nouvelle désignation. Le plan est lu avant
                # la transaction du jalon (lectures git/réseau hors verrou).
                # #5481 : le rapport lit le dépôt fourni au gel (`--repo`),
                # sinon un hôte sans réglage radar rend `no-repository`.
                plan = activation.carried_plan(cfg, db, item_id, sha,
                                               repo=carry_repo or None)
                carried_pairs = _carried_verdict_pairs(plan)
                # Un plan partiel (certains verdicts reportables, d'autres non,
                # #4582) ne fait pas s'abstenir : la désignation tourne pour les
                # sièges manquants, et ses relecteurs reportés ne sont pas relancés.
                carried = (plan if plan and not plan.get("refused") else None)
                reported = [str((entry or {}).get("actor") or "").strip()
                            for entry in (plan or {}).get("carried") or ()
                            if str((entry or {}).get("actor") or "").strip()]
                # #3250: a locally present head does not certify a fresh target.
                # Pin the exact published target before taking the lot's lock.
                target = (None if carried else
                          activation.prepare_target(cfg, db, item, sha,
                                                    hint=carry_repo))
                # #3836 : la désignation lit les gels antérieurs du lot dans la
                # transaction du jalon ; ses objets absents se rapatrient ici, hors
                # transaction. Un `git fetch` de forge dans la transaction laissait
                # la session `idle in transaction` sept minutes, verrous tenus.
                if not carried:
                    activation.prefetch_freeze_objects(db, item, target, sha)
                    # #3948 : la lecture des auteurs (dont `_carried_from_previous`
                    # sur tous les gels antérieurs) prend >120 s sur un lot comme
                    # #3889 ; la faire dans la transaction du jalon la laissait
                    # `idle in transaction` au-delà de la garde de 180 s, qui
                    # tuait la connexion. Toute la lecture passe ici.
                    prepared = activation.prepare_for_freeze(
                        cfg, db, item, sha, target=target, actor=actor, proof=proof)
                on_frozen = activation.hook(cfg, outcome, carried=carried,
                                            target=target, prepared=prepared,
                                            reported=reported)
            if on_frozen is not None and after_commit is None:
                after_commit = []
                drain = after_commit
    if inferred_branch:
        from . import freeze_branch
        on_frozen = freeze_branch.attach_hook(item_id, inferred_branch, sha, actor, on_frozen)
    if kind == "frozen":
        # Relire la propriété après les lectures réseau, dans la transaction
        # du jalon : un lot associé entre-temps ne doit pas être emprunté.
        following = on_frozen
        def ownership_hook(tx, milestone, after_commit):
            from . import freeze_branch
            freeze_branch.guard_ownership(
                tx, item, sha, branch=str(item.get("branch") or "").strip(),
                exclude_freeze_id=int(milestone["id"]))
            if following is not None:
                following(tx, milestone, after_commit)
        on_frozen = ownership_hook
        # #9886 : le gel remplace la tête des verdicts cités. Le courrier
        # encore non remis à l'auteur qui rapporte un tel verdict devient une
        # information, dans la transaction du jalon : un gel visible sans sa
        # requalification n'existe pas. Un retour A→B→A réactive le courrier ;
        # les blocages que le report #2442 s'apprête à copier sur la nouvelle
        # tête (`carried_pairs`) restent actifs malgré la copie encore absente.
        # L'acteur du gel est l'auteur qui vient de regeler ; l'assigné est
        # couvert par la fonction.
        mail_following = on_frozen
        def reconcile_mail_hook(tx, milestone, after_commit):
            from . import mail as mail_mod
            mail_mod.reconcile_pending_verdict_mail(
                tx, item_id,
                extra_recipients=(milestone.get("actor") or "",),
                carried=carried_pairs)
            if mail_following is not None:
                mail_following(tx, milestone, after_commit)
        on_frozen = reconcile_mail_hook
    row = storage.of(db).work.add_milestone(
        item_id, kind, sha=sha.strip(), actor=actor, verdict=verdict, note=note.strip(),
        on_frozen=on_frozen, after_commit=after_commit, proof=proof)
    if drain is not None:
        # the internal `with` has committed: the readable thread can leave now
        for record in drain:
            record(db.cfg, db)
    if kind == "verdict" and verdict == "blocked":
        # #9886 : un courrier de verdict peut précéder son jalon (ordre
        # inverse du geste courant). Si un gel, même antérieur au jalon, a
        # remplacé sa tête, il devient une information maintenant — et
        # redevient actif si cette tête est la tête courante. Un échec de
        # cette requalification ne défait pas le verdict écrit.
        try:
            from . import mail as mail_mod
            mail_mod.reconcile_pending_verdict_mail(
                db, item_id, extra_recipients=(actor or "",))
        except Exception as exc:  # noqa: BLE001 - le verdict est écrit
            print("warning: superseded verdict mail not marked: %s" % exc,
                  file=sys.stderr)
        # #11420 (§17) : sous `chained_sublots`, un bloquant sur une base dont
        # des sous-lots sont démarrés réveille son agent sur la base d'abord.
        try:
            from . import feature_chain
            feature_chain.wake_on_blocking(db, item, sha)
        except Exception as exc:  # noqa: BLE001 - le verdict est écrit
            print("warning: chained base wake not sent: %s" % exc, file=sys.stderr)
    if kind == "frozen":
        # #7892 : le pilote apprend, dans le geste de gel, que la recomposition
        # va sortir ce membre du paquet (#4581). Au mieux : un courrier refusé
        # ne défait pas le gel, la note machine en garde la trace pour lui.
        if packet_matches:
            try:
                from . import freeze_packet
                freeze_packet.notify_pilots(db, item, sha.strip(), packet_matches,
                                            actor=actor or "")
            except Exception:  # noqa: BLE001 - le gel est écrit ; l'avis se répare
                pass
        # #3641 : un regel de véhicule ne reporte pas silencieusement les
        # déclarations d'atterrissage de ses unités (SLO `verdict_merge`
        # fantôme). On prévient le déclarant, sous verrou, et la déclaration
        # reste : le signal stale revient et le pilote renouvelle. Jamais
        # d'échec du gel pour ce courrier.
        try:
            from . import work_dependencies
            work_dependencies.warn_landings_after_freeze(
                db, item_id, sha.strip(), actor=actor or "")
        except Exception:  # noqa: BLE001 - le gel est écrit ; l'avis se répare
            pass
        # #4173 : l'empreinte du lot est raffinée par le diff réel de la tête
        # gelée. Jamais d'échec du gel pour elle (`work footprint --refresh`).
        # #5221 : le diff se lit dans le dépôt qui a résolu la tête gelée ; le
        # clone déclaré du projet (ameesh-packets) n'a souvent ni la branche
        # ni le commit du lot. Gel distant `unverified` : clone déclaré.
        try:
            from . import work_footprints
            work_footprints.refresh(db, getattr(db, "cfg", None), item_id,
                                    actor=actor or "ameesh", head=sha.strip(),
                                    repo=repo or freeze_info.get("repo") or None)
        except Exception as exc:  # noqa: BLE001 - le gel est écrit ; l'empreinte se refait
            print("warning: footprint not refreshed from the frozen head: %s "
                  "(`ameesh work footprint %s --refresh`)" % (exc, item_id), file=sys.stderr)
        # #11409 (§17) : la signature que la porte de staging exigera est
        # demandée au gel, en même temps que les avis. Jamais d'échec du gel :
        # sans elle, le lot n'est pas candidat (motif staging-signature).
        try:
            from . import migration_signature
            migration_signature.request_at_freeze(
                getattr(db, "cfg", None), db, item, sha.strip(),
                repo=repo or freeze_info.get("repo") or None, actor=actor or "")
        except Exception as exc:  # noqa: BLE001 - le gel est écrit ; la demande se refait
            print("warning: staging signature not requested at freeze: %s "
                  "(`ameesh decide ask --lot %s` citing the migration)" % (exc, item_id),
                  file=sys.stderr)
        # #11417 (§17) : sous `chained_sublots`, le gel réveille le même agent
        # sur le sous-lot suivant de la fonctionnalité, avec la tête gelée et
        # la commande de branche empilée. Jamais d'échec du gel pour lui.
        try:
            from . import feature_chain
            feature_chain.wake_at_freeze(db, item, sha.strip())
        except Exception as exc:  # noqa: BLE001 - le gel est écrit ; la prise reste offerte
            print("warning: chained sub-lot wake not sent: %s" % exc, file=sys.stderr)
    if carry_repo and outcome is not None:
        # #10579 : la CLI reporte après le gel ; sans `--repo`, elle lit le
        # dépôt où le gel a résolu sa tête (le crochet de désignation a déjà
        # réécrit `outcome`), pas seulement le clone radar.
        outcome["carry_repo"] = carry_repo
    return row
