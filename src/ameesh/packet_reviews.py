# SPDX-License-Identifier: AGPL-3.0-only
"""#2766 — les avis d'un véhicule de paquet se lisent par lot membre.

Le canon §12 compose un paquet sur une branche `integration/**` : chaque lot
membre entre par son commit de composition, après ses propres avis sur sa tête
gelée. Le paquet lui-même ne porte que la composition (manifeste, résolutions
de conflit) et le §11 bis dit « verdicts acquis : ni gel répété, ni second avis
sur delta ».

La porte de fusion (`merge_queue.review_gate`) classait pourtant le diff gelé
du **paquet entier** : une migration portée par un membre rendait le véhicule
« sensible » à deux avis, alors que le membre les avait déjà. Ce module rend la
lecture propre au véhicule :

* les **membres** sont les lots qui ont déclaré un atterrissage sur le
  véhicule (`work_landings`, #1945) et ceux que nomment les commits de
  composition (`ameesh-work: <lot>`, #2157) ; un lot sans avis sur sa tête
  gelée refuse le véhicule ;
* le **delta propre** du véhicule est l'écart de ses commits à la fusion
  automatique de leurs parents : une résolution de conflit (même recopiant un
  parent), un chemin ramené à sa version de base, un manifeste, une
  adaptation. Un commit de composition qui ne fait qu'apporter le contenu d'un
  membre n'y figure pas ; une adaptation de test ou un manifeste n'exige aucun
  avis (§11 bis) ;
* la classe de ce delta, et elle seule, fixe le nombre d'avis dus sur la tête
  du paquet. Sans delta propre, aucun avis de véhicule n'est dû.

Tout doute (dépôt illisible, membre non gelé, source de composition qui ne
contient pas sa tête gelée) refuse : la lecture ne suppose jamais qu'un avis
acquis couvre un contenu qu'elle ne sait pas nommer. Une tête gelée déjà
fusionnée sur la cible (ancêtre de la base du paquet ou de l'arbre composé,
cas d'un paquet fusionné en squash) accepte sa source composée dès lors que
celle-ci n'ajoute rien au-delà de cette tête (#11024).
"""
from __future__ import annotations

import re
from typing import Optional

from . import packet_close, plan_git, storage, work

#: un chemin de test : son adaptation de composition n'exige aucun avis (§11 bis)
_TEST = re.compile(
    r"(^|/)(tests?|__tests__|spec)/|"
    r"(^|/)test_[^/]*\.py$|(^|/)[^/]*_test\.py$|"
    r"\.(?:test|spec)\.(?:[cm]?[jt]sx?)$")
#: les entrées du plan de CI (`tests/parts/`) ne sont pas des tests qu'on
#: adapte : elles décident quels modules tournent, donc elles se relisent
#: (§8 ameesh : scripts/test*, ci* sensibles ; #2792).
_CI_PLAN = re.compile(r"(^|/)tests/parts(/|$)")


class VehicleError(RuntimeError):
    """La lecture du véhicule est impossible : la porte refuse, elle ne devine pas."""


def is_vehicle(row) -> bool:
    """La ligne est-elle un véhicule de paquet (branche `integration/**`) ?"""
    from . import packet_guard

    try:
        branch = row.get("branch") if hasattr(row, "get") else row["branch"]
    except (KeyError, TypeError, AttributeError):
        return False
    return packet_guard.is_packet_branch(branch)


# --------------------------------------------------------------------------
# les membres
# --------------------------------------------------------------------------

def _landing_members(db, vehicle: int) -> list[dict]:
    """Les lots qui ont déclaré un atterrissage sur ce véhicule (#1945).

    Lecture directe de `work_landings` : la déclaration est un fait de base,
    pas un texte libre. Une base illisible ne prouve aucun membre — l'appelant
    gardera alors la lecture historique, jamais un véhicule vide rassurant.
    """
    if db is None:
        return []
    try:
        # #7650 : `work_landings` est une table du module `dev`.
        rows = storage.of(db).work_dependencies.landings_on_vehicle(vehicle)
    except Exception:  # noqa: BLE001 - base illisible : aucun membre lu
        return []
    found = []
    for row in rows or ():
        try:
            lot = int(row["work_item_id"])
        except (KeyError, TypeError, ValueError):
            continue
        # `pinned_sha` est le gel DU VÉHICULE au moment de la déclaration, pas
        # la source composée du membre : la tête du membre se lit en base.
        if lot and lot != int(vehicle):
            found.append({"lot": lot, "source": ""})
    return found


def _fetch_head(repo: str, sha: str) -> bool:
    """Rapatrie la tête exacte du véhicule depuis la forge du clone (#3416).

    Le clone du radar n'est frais que de son dernier fetch : une branche
    d'intégration poussée depuis n'y est pas, et `git log base..head` rendait
    « cannot read the composition history » alors que la composition existait
    (h-12, #3414). Le geste est celui de #3147, déjà employé pour les gels
    antérieurs : demander le seul SHA à `origin`, sans déplacer de ref et sans
    écrire `FETCH_HEAD`, borné par `FETCH_TIMEOUT`. Un SHA abrégé ne se demande
    pas, un dépôt sans forge n'en a pas, et une forge qui ne sert pas l'objet
    laisse l'absence — que l'appelant refuse.
    """
    text = plan_git.full_commit_id(sha)
    try:
        if plan_git.local_commit(repo, sha):
            return True
    except Exception:  # noqa: BLE001 - dépôt illisible : aucune récupération
        return False
    if not text:
        return False
    try:
        forge = plan_git.forge_remote(repo)
        if forge is None:
            return False
        proc = plan_git._git(
            repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
            "--", forge, text, timeout=plan_git.FETCH_TIMEOUT)
    except Exception:  # noqa: BLE001 - forge injoignable : absence
        return False
    if proc.returncode != 0:
        return False
    try:
        return bool(plan_git.local_commit(repo, text))
    except Exception:  # noqa: BLE001 - lecture impossible : absence
        return False


def _trailer_members(repo: str, base: str, head: str, vehicle: int) -> list[dict]:
    """Les lots nommés par les commits de composition (`ameesh-work: <lot>`).

    Chaque fusion de composition a le membre en second parent (#2157) : c'est
    la source composée, jamais une ref mobile. Un message qui nomme plusieurs
    lots (paquet du train #1467) ne dit pas quel fichier va à quel lot : sa
    source est le commit lui-même, et `own_changes` compare ses chemins à tous
    ses parents — le contenu d'un membre y est donc reconnu, seule une
    résolution qui diffère de tous les parents reste propre.

    #3416 : la tête gelée est rapatriée avant la lecture. Un clone en retard ne
    doit pas retenir un paquet vert tant que personne ne l'a fetché.
    """
    if not _fetch_head(repo, head):
        raise VehicleError("cannot read the composition history %s..%s: the frozen "
                           "head is not in the repository after an exact fetch"
                           % (base[:12], head[:12]))
    log = plan_git._out(repo, "log", "--first-parent", "--format=%H",
                        "%s..%s" % (base, head))
    if log is None:
        raise VehicleError("cannot read the composition history %s..%s"
                           % (base[:12], head[:12]))
    found = []
    for sha in log.split():
        parents_text = plan_git._out(repo, "rev-list", "--parents", "-n", "1", sha)
        if parents_text is None:
            raise VehicleError("cannot read the parents of composition commit %s"
                               % sha[:12])
        parents = parents_text.split()[1:]
        message = plan_git._out(repo, "log", "-1", "--format=%B", sha)
        if message is None:
            raise VehicleError("cannot read the message of composition commit %s"
                               % sha[:12])
        lots = []
        for match in plan_git.WORK_TRAILER_RE.finditer(message):
            try:
                lot = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if lot and lot != int(vehicle) and lot not in lots:
                lots.append(lot)
        for lot in lots:
            source = parents[1] if len(lots) == 1 and len(parents) >= 2 else sha
            found.append({"lot": lot, "source": source})
    return found


def members(db, repo: str, base: str, head: str, vehicle: int) -> list[dict]:
    """Les membres du véhicule, dédoublonnés : `[{lot, source}]`.

    Les déclarations d'atterrissage et les trailers de composition se
    complètent : le premier vient de la base, les seconds du contenu composé.
    Un lot qui n'a qu'une déclaration garde une source vide ; `need` lira sa
    tête gelée. Le véhicule ne se cite jamais lui-même.
    """
    vehicle = int(vehicle)
    found: dict[int, dict] = {}
    for entry in _landing_members(db, vehicle):
        found.setdefault(entry["lot"], {"lot": entry["lot"], "source": ""})
    try:
        trailers = _trailer_members(repo, base, head, vehicle)
    except VehicleError:
        raise
    except Exception as exc:  # noqa: BLE001 - lecture git imprévue : doute
        raise VehicleError("cannot read the composition members: %s" % exc) from exc
    for entry in trailers:
        current = found.setdefault(entry["lot"], {"lot": entry["lot"], "source": ""})
        if not current["source"] and entry["source"]:
            current["source"] = entry["source"]
    return sorted(found.values(), key=lambda entry: entry["lot"])


# --------------------------------------------------------------------------
# le delta propre
# --------------------------------------------------------------------------

def _changed(repo: str, base: str, tip: str) -> list[str]:
    text = plan_git._out(repo, "diff", "--name-only", base, tip)
    if text is None:
        raise VehicleError("cannot read the changed paths %s..%s"
                           % (base[:12], tip[:12]))
    return [path for path in text.splitlines() if path]


def _is_review_free(path: str) -> bool:
    """Un chemin que la composition ne soumet à aucun avis (§11 bis).

    Une adaptation de test et le manifeste du paquet disent l'état de la
    composition, pas un contenu relu : ils ne rouvrent pas la relecture. Une
    entrée de `tests/parts/` n'est pas une adaptation de test : elle pilote la
    CI (§8), elle reste un delta à relire (#2792).
    """
    if _CI_PLAN.search(path):
        return False
    return bool(_TEST.search(path)) or bool(packet_close.MANIFEST.match(path))


def _merge_own_paths(repo: str, parents: list, sha: str) -> list[str]:
    """Le delta propre d'un commit de fusion, vide s'il est mécanique.

    Une fusion **propre** n'ajoute que ce que la fusion automatique ne donne
    pas : les chemins dont l'entrée diffère de son arbre attendu. Une
    fusion **en conflit** ajoute les chemins en conflit même quand la
    résolution recopie un parent à l'identique : choisir un camp est un
    jugement, la ligne choisie n'a pas été relue. Une union pure des deux camps
    reste mécanique (#2496) et n'exige aucun avis. Au-delà de deux parents,
    faute d'arbre automatique attendu, le véhicule est refusé : un delta vide
    ne doit jamais couvrir une fusion qu'on ne sait pas rejouer.
    """
    from . import packet_candidates

    if len(parents) == 2:
        merged = packet_candidates.merge_tree(repo, parents[0], parents[1])
        if merged["state"] == "error":
            raise VehicleError("cannot read the automatic merge of %s: %s"
                               % (sha[:12], merged.get("detail") or "no tree"))
        conflicts = set(merged.get("files") or ())
        if conflicts:
            try:
                mechanical = packet_candidates.mechanical_union(
                    repo, parents[0], parents[1], sha) == ""
            except Exception:  # noqa: BLE001 - preuve indisponible : jugement
                mechanical = False
            if mechanical:
                return []
        # L'arbre attendu détecte aussi le contenu entrant supprimé et les
        # changements de mode ; comparer seulement aux parents les masque.
        # Les chemins conflictuels restent propres quel que soit le choix.
        expected = str(merged.get("tree") or "")
        actual = plan_git._out(repo, "rev-parse", "--verify", "-q",
                               sha + "^{tree}") or ""
        if not expected or not actual or not plan_git._out(
                repo, "rev-parse", "--verify", "-q", expected + "^{tree}"):
            raise VehicleError("cannot read the merge trees of %s" % sha[:12])
        return sorted(conflicts | set(_changed(repo, expected, actual)))
    raise VehicleError("cannot verify octopus merge %s: compose with two-parent merges"
                       % sha[:12])


def contract_fold(db, vehicle: int, row, repo: str, head: str) -> Optional[str]:
    """#8417 : le commit de pliage du contrat du véhicule, s'il est vérifié.

    Décision du pilote sur le N4 de la relecture de #8395 : le commit simple
    par lequel le composeur plie les fragments du contrat module v1 n'est pas
    un delta propre quand (1) c'est le commit cité au manifeste du paquet,
    (2) le contrôle de pliage de `paquet-inclusion` passe sur lui (commit
    simple, ancêtre, contenu identique au numéro et à la dernière référence
    additive près) et (3) il ne touche que le contrat, sa surface,
    `CONTRACT_VERSION` et les fragments cités. Rend son SHA complet ; None
    sinon, et alors le commit reste un delta propre : un manifeste illisible ou
    un pliage non vérifiable ne dispense de rien.
    """
    from . import packet_snapshot, review_contract_fold

    branch = str((row or {}).get("branch") or "").strip()
    head = plan_git._commit(repo, head) if head else None
    if not branch.startswith("integration/") or not head:
        return None
    # `integration/paquet-<nom>` → `reviews/integration-paquet-<nom>.md`
    # (même dérivation que `paquet-auto.manifest_rel`).
    rel = "reviews/%s.md" % branch.replace("/", "-", 1)
    try:
        text = packet_snapshot.text(
            db=db, checkout=repo, head=head, branch=branch,
            package_id=int(vehicle),
            fallback=lambda: plan_git._out(repo, "show", "%s:%s" % (head, rel)))
        if not text:
            return None
        commit, _errors = review_contract_fold.verified_fold_commit(
            repo, head, text)
    except Exception:  # noqa: BLE001 - pliage illisible : il reste propre
        return None
    return commit


def own_changes(repo: str, base: str, head: str, sources,
                fold: str | None = None) -> dict:
    """Le delta que le véhicule ajoute au-delà de ses membres.

    `sources` sont les têtes gelées des membres. Les commits du véhicule sont
    ceux de `base..head` qui ne sont pas déjà dans un membre. Un commit de
    fusion est lu par `_merge_own_paths` (conflits et écarts à la fusion
    automatique, choix d'un parent compris) ; un commit simple (manifeste,
    adaptation) est propre pour tout son diff. Rend `{paths, commits}` ; les
    chemins de test et de manifeste sont retirés, et un commit n'est retenu
    que s'il contribue au moins un chemin propre.

    #8417 : `fold` est le commit de pliage du contrat que `contract_fold` a
    vérifié sur le manifeste du véhicule. Comme une fusion mécanique, il n'est
    pas un delta propre ; tout autre commit simple reste propre pour tout son
    diff.
    """
    args = ["rev-list", "--topo-order", "--reverse", "%s..%s" % (base, head)]
    sources = [str(source) for source in (sources or ()) if source]
    if sources:
        args += ["--not"] + sources
    listing = plan_git._out(repo, *args)
    if listing is None:
        raise VehicleError("cannot read the vehicle commits %s..%s"
                           % (base[:12], head[:12]))
    paths: list[str] = []
    commits: list[str] = []
    for sha in listing.split():
        parents_text = plan_git._out(repo, "rev-list", "--parents", "-n", "1", sha)
        if parents_text is None:
            raise VehicleError("cannot read the parents of vehicle commit %s"
                               % sha[:12])
        parents = parents_text.split()[1:]
        if not parents:
            continue
        if fold and sha == fold and len(parents) == 1:
            continue
        changed = (_merge_own_paths(repo, parents, sha) if len(parents) >= 2
                   else _changed(repo, parents[0], sha))
        changed = sorted({path for path in changed if not _is_review_free(path)})
        if not changed:
            continue
        commits.append(sha)
        for path in changed:
            if path not in paths:
                paths.append(path)
    return {"paths": sorted(paths), "commits": commits}


def designation_changes(db, vehicle: int, row, repo: str, base: str, head: str,
                        *, target: str | None = None) -> Optional[dict]:
    """Le delta propre à désigner au gel d'un véhicule, ou None.

    None quand la ligne n'est pas un véhicule, ou quand aucun membre n'est
    lisible : la désignation garde alors le diff gelé entier. Une déclaration
    sans source composée ni gel est ignorée ; un membre composé sans tête
    gelée lève, car ses avis acquis ne peuvent pas être nommés.

    `target` est la cible épinglée de la lecture (à défaut la borne `base`,
    qui appartient à sa ligne) : elle sert à résoudre le gel effectif d'un
    membre, comme au lien du paquet (#7716).
    """
    if not is_vehicle(row):
        return None
    found = members(db, repo, base, head, int(vehicle))
    if not found:
        return None
    sources = []
    for entry in found:
        _member_row, _marks, freeze = _member_freeze(
            db, entry["lot"], declared_only=not entry.get("source"),
            repo=repo, target=target or base)
        if freeze is None:
            continue
        frozen = plan_git._commit(repo, freeze["sha"])
        if not frozen:
            raise VehicleError("constituent #%d: frozen head %s is not a commit of the "
                               "repository" % (int(entry["lot"]), freeze["sha"][:12]))
        sources.append(frozen)
    return own_changes(repo, base, head, sources,
                       fold=contract_fold(db, vehicle, row, repo, head))


# --------------------------------------------------------------------------
# la porte du véhicule
# --------------------------------------------------------------------------

def _member_freeze(db, lot: int, *, declared_only: bool = False,
                   repo: str | None = None, target: str | None = None) -> tuple:
    """`(row, marks, freeze)` du membre ; une simple intention peut attendre.

    Le gel du membre est son gel **effectif** (#7716) : celui que
    `packet_link` enregistre dans `work_packet_members` et que `work show`
    affiche — `freeze_candidate` (gel déclaré ou, à défaut, tête du dernier
    avis favorable), jamais le seul dernier jalon `frozen`. Un gel déclaré
    périmé sous un verdict plus récent ne doit pas faire compter au véhicule
    les commits déjà relus du membre (delta propre faux, désignation refusée).

    Sans source composée ni gel, le landing ne permet d'attribuer aucun
    contenu au membre. On l'ignore sans soustraire de commits au delta propre
    du véhicule. Un membre composé sans gel reste refusé (#2775).

    B/P2 (#224424) : `None` est réservé aux intentions **sans tête ni avis**
    (`no-verdict`). Un candidat refusé par la lecture — `blocked-verdict`,
    `freeze-after-verdict`, avis sans commit — lève, même pour un landing
    déclaré : l'ignorer retirerait le membre de la porte du véhicule et son
    blocage ne serait plus appliqué (#2775 ne couvre que l'intention vide).
    """
    row = work.get(db, int(lot))
    if row is None:
        raise VehicleError("constituent #%d is not a work item" % int(lot))
    marks = work.milestones(db, int(lot))
    try:
        candidate = plan_git.freeze_candidate(marks, repo=repo, target=target)
    except Exception as exc:  # noqa: BLE001 - un gel illisible n'est pas une preuve
        raise VehicleError("constituent #%d: effective freeze unreadable: %s"
                           % (int(lot), exc)) from exc
    sha = plan_git.commit_id(candidate.get("sha"))
    if sha:
        return row, marks, dict(candidate, sha=sha)
    causes = list(candidate.get("causes") or ())
    if declared_only and causes and all(cause == "no-verdict" for cause in causes):
        return row, marks, None
    raise VehicleError("constituent #%d has no frozen head: compose a reviewed lot"
                       " (%s)" % (int(lot), ", ".join(causes) or "no freeze"))


def _ancestor(repo: str, tip: str, base: str) -> bool:
    proc = plan_git._git(repo, "merge-base", "--is-ancestor", tip, base)
    if proc.returncode not in (0, 1):
        raise VehicleError("cannot compare %s and %s: git merge-base rc=%d"
                           % (tip[:12], base[:12], proc.returncode))
    return proc.returncode == 0


def _source_within_frozen(repo: str, frozen: str, source: str) -> bool:
    """La source déjà fusionnée n'ajoute-t-elle rien au-delà de la tête gelée ?

    #11024 : un paquet fusionné en squash sur la cible laisse la tête gelée du
    constituant sur un commit de la cible (ancêtre de la base du paquet ou de
    l'arbre composé) et sa source composée sur l'ancien commit de branche, qui
    n'en est ni ancêtre ni descendant. La fusion de la source dans la tête
    gelée doit rendre exactement l'arbre de la tête gelée : toute divergence,
    conflit ou lecture impossible refuse (un contenu non relu ne se cache pas
    derrière une source écartée du delta propre).
    """
    from . import packet_candidates

    try:
        tree = plan_git._out(repo, "rev-parse", "--verify", "-q",
                             "%s^{tree}" % frozen)
        merged = packet_candidates.merge_tree(repo, frozen, source)
    except Exception:  # noqa: BLE001 - lecture git illisible : refus
        return False
    return bool(tree) and merged.get("state") == "clean" \
        and merged.get("tree") == tree


def _stack_order(repo: str, prepared: list) -> list:
    """Les membres préparés, chaque prédécesseur empilé avant ses successeurs.

    `prepared` est rangé par numéro de lot. Un membre dont la tête gelée est
    ancêtre de celle d'un autre est lu avant lui, quels que soient leurs
    numéros (#3516) : sa tête admise doit déjà couvrir la provenance héritée
    quand la porte du successeur la lit. Entre membres sans lien d'ascendance,
    l'ordre des numéros reste celui de la lecture. Deux têtes identiques ne se
    précèdent pas.
    """
    heads = [item["frozen"] for item in prepared]
    before = {index: set() for index in range(len(prepared))}
    for later, head in enumerate(heads):
        for earlier, other in enumerate(heads):
            if other != head and _ancestor(repo, other, head):
                before[later].add(earlier)
    ordered: list = []
    done: set = set()
    while len(ordered) < len(prepared):
        # Une ascendance stricte n'a pas de cycle : un membre prêt existe.
        index = min(i for i in before if i not in done and before[i] <= done)
        done.add(index)
        ordered.append(prepared[index])
    return ordered


def _packet_base(db, vehicle: int, repo: str, head: str, target: str) -> tuple[str, str]:
    """La base enregistrée de la composition du véhicule, prouvée sur la cible.

    Rend `(cible, commit)` ; `("", "")` quand la composition n'est pas lisible,
    ne correspond pas à cette tête, ou que sa base n'est pas **prouvée sur la
    cible** que l'appelant a résolue. La base de `work_packet_members` est la
    seule lecture qui ne dépende pas de la fraîcheur d'une ref du checkout de
    la porte (#3091) : un `origin/main` en retard y ajoutait au diff du membre
    les commits que la cible avait gagnés depuis la composition, et un membre
    léger devenait sensible.

    #3091 (verdict bloquant cx1) : un enregistrement n'est pas une preuve à
    lui seul. `packet_link.record --base X` accepte tout ancêtre de la tête ;
    prendre X comme borne ferait sortir de la relecture les commits du
    véhicule qui le précèdent (X ajoutant un workflow sensible, par exemple).
    La base n'est donc retenue que si elle est **contenue dans la cible**
    résolue par l'appelant (`base == cible` ou ancêtre de la cible). Une cible
    en retard ne prouve rien d'une base plus récente : on garde alors la base
    de l'appelant, jamais une borne devinée.
    """
    if db is None:
        return "", ""
    target = plan_git._commit(repo, target) if target else None
    if not target:
        return "", ""
    try:
        # #7650 : `work_packet_members` est une table du module `dev`.
        rows = storage.of(db).work.packet_member_heads(vehicle)
    except Exception:  # noqa: BLE001 - base ou schéma illisible : repli
        return "", ""
    head = str(head or "").strip().lower()
    for row in rows or ():
        row = row or {}
        sha = str(row.get("base_sha") or "").strip()
        if not sha:
            continue
        try:
            base = plan_git._commit(repo, sha)
            if not base:
                continue
            recorded = str(row.get("head_sha") or "").strip()
            composed = plan_git._commit(repo, recorded) if recorded else None
            if composed and head and composed != head \
                    and not _ancestor(repo, composed, head):
                continue
            if head and base != head and not _ancestor(repo, base, head):
                continue
            # #3091 : la seule preuve qui compte est l'appartenance de cette
            # base à la cible résolue par l'appelant.
            if base != target and not _ancestor(repo, base, target):
                continue
        except Exception:  # noqa: BLE001 - comparaison git illisible : repli
            continue
        return str(row.get("package_target") or "").strip(), base
    return "", ""


def need(db, vehicle: int, row, marks, repo: str, base: str, head: str,
         cfg=None, canons=None, record: bool = False) -> Optional[dict]:
    """Ce que la porte du véhicule `vehicle` doit exiger, ou None.

    None quand la ligne n'est pas un véhicule, ou quand aucun membre n'est
    lisible : la porte garde alors sa lecture historique (le diff gelé entier),
    jamais un véhicule vide qui passerait sans preuve.

    Sinon rend `{ok, required, klass, why, members, own_paths}`. `ok` vaut
    False dès qu'un membre manque d'avis sur sa tête gelée ou que sa source
    composée ne contient pas cette tête ; `ok` vaut True avec `required == 0`
    quand le véhicule n'a aucun delta propre ; sinon `ok` vaut None et
    `required`/`klass` décrivent le delta propre à relire.

    #6990 : `record` descend aux portes des membres. La porte du véhicule qui
    admet pour fusionner (file de fusion, feu) l'ouvre, pour que la preuve
    d'un repli de famille en pause soit écrite sur la tête du membre avant la
    fusion du paquet ; la lecture de plan de CI et les candidats la laissent
    fermée (B/P1 auditeur, 11/11 21:42). Le contexte `packet=True` descend
    aussi : un membre n'est admis que par l'admission d'un paquet, dont la
    suite complète est la seconde barrière du repli (#213032 a, B1 cx1 du
    12/11 16:10).

    #3091 : la base de la composition est lue dans `work_packet_members`, pas
    dans la ref `origin/<cible>` du checkout de la porte. Cette ref peut être
    en retard ; elle ajoutait alors au diff d'un membre les commits que la
    cible avait gagnés depuis sa branche (dont des chemins sensibles) et
    reclassait un membre léger en sensible. La base enregistrée n'est prise
    comme borne que si elle est prouvée sur la cible passée par l'appelant
    (`base`, résolue en commit) : sinon c'est cette cible qui fait foi. Le
    membre est classé depuis le point où sa branche part de la base du paquet
    (`merge-base`), et le delta propre du véhicule depuis cette même base.
    """
    if not is_vehicle(row):
        return None
    vehicle = int(vehicle)
    # #3091 : la base du paquet, quand la composition l'a enregistrée ET que
    # cette base est contenue dans la cible que l'appelant a résolue.
    packet_target, packet_base = _packet_base(db, vehicle, repo, head, base)
    anchor = packet_base or base
    try:
        found = members(db, repo, anchor, head, vehicle)
    except VehicleError as exc:
        return {"ok": False, "required": None, "klass": None,
                "why": str(exc), "members": [], "own_paths": []}
    if not found:
        return None
    total = len(found)
    frozen_sources = []
    production_cache = {}
    admitted_sources = []
    constituents = []
    prepared = []
    for entry in found:
        lot = int(entry["lot"])
        try:
            member_row, member_marks, freeze = _member_freeze(
                db, lot, declared_only=not entry.get("source"),
                repo=repo, target=base)
        except VehicleError as exc:
            return {"ok": False, "required": None, "klass": None,
                    "why": str(exc), "members": found, "own_paths": []}
        if freeze is None:
            continue
        frozen = plan_git._commit(repo, freeze["sha"])
        if not frozen:
            return {"ok": False, "required": None, "klass": None,
                    "why": "constituent #%d: frozen head %s is not a commit of the "
                           "repository" % (lot, freeze["sha"][:12]),
                    "members": found, "own_paths": []}
        composed = bool(entry.get("source"))
        source = entry.get("source") or frozen
        resolved = plan_git._commit(repo, source)
        if not resolved:
            return {"ok": False, "required": None, "klass": None,
                    "why": "constituent #%d: composed source %s is not a commit of the "
                           "repository" % (lot, str(source)[:12]),
                    "members": found, "own_paths": []}
        try:
            in_vehicle = resolved == head or _ancestor(repo, resolved, head)
            contains = in_vehicle and (resolved == frozen
                                       or _ancestor(repo, frozen, resolved))
            # #11024 : tête gelée déjà portée par la cible (paquet fusionné en
            # squash) ou par l'arbre composé. La source composée d'origine,
            # elle, n'en est ni ancêtre ni descendante.
            merged_on_target = (_ancestor(repo, frozen, anchor)
                                or _ancestor(repo, frozen, head))
        except VehicleError as exc:
            return {"ok": False, "required": None, "klass": None,
                    "why": str(exc), "members": found, "own_paths": []}
        if not in_vehicle:
            if not composed or merged_on_target:
                # Une déclaration d'atterrissage peut précéder la composition :
                # ce lot n'est simplement pas encore dans CE véhicule.
                continue
            return {"ok": False, "required": None, "klass": None,
                    "why": "constituent #%d: composed source %s is not in the vehicle "
                           "head %s" % (lot, resolved[:12], head[:12]),
                    "members": found, "own_paths": []}
        already_merged = False
        if not contains:
            if not (merged_on_target
                    and _source_within_frozen(repo, frozen, resolved)):
                return {"ok": False, "required": None, "klass": None,
                        "why": "constituent #%d: composed source %s does not carry its "
                               "frozen head %s" % (lot, resolved[:12], frozen[:12]),
                        "members": found, "own_paths": []}
            already_merged = True
        prepared.append({"entry": entry, "lot": lot, "row": member_row,
                         "marks": member_marks, "frozen": frozen,
                         "covered_source": resolved if already_merged else ""})
    # #3516 : les portes se lisent dans l'ordre de l'empilement, pas des
    # numéros. Un prédécesseur de numéro supérieur, lu trop tard, ne couvrait
    # pas encore les commits que son successeur hérite de lui.
    try:
        prepared = _stack_order(repo, prepared)
    except VehicleError as exc:
        return {"ok": False, "required": None, "klass": None,
                "why": str(exc), "members": found, "own_paths": []}
    for item in prepared:
        entry, lot, frozen = item["entry"], item["lot"], item["frozen"]
        member_row, member_marks = item["row"], item["marks"]
        # L'avis du membre se lit sur SA tête gelée et SA classe, pas sur le
        # diff du paquet (#2766).
        try:
            from . import lot_class, merge_queue

            # #2931 : le dépôt de la porte (`merge-pr`) est un `git init` qui
            # n'expose que `refs/ameesh/merge-pr/{target,head}` — le
            # `branch_target` textuel (`origin/main`) ne s'y résout pas. La
            # tête de cible déjà lue pour la composition est passée comme
            # révision exacte : la classe et la lecture des auteurs et
            # correcteurs (#2726/#2739) se font sur elle, pour tout membre,
            # même sans cible explicite (sans elle, la base était vide et la
            # preuve d'indépendance sautée).
            #
            # #3091 : quand la composition a enregistré sa base, la classe du
            # membre se lit depuis le point où SA branche part de cette base,
            # jamais depuis la ref de cible du checkout (qui peut être en
            # retard). Un membre parti d'une base plus ancienne n'hérite donc
            # pas des commits de la cible gagnés depuis.
            if packet_base:
                member_base = (plan_git._out(repo, "merge-base", packet_base, frozen)
                               or packet_base)
            else:
                member_base = plan_git._commit(repo, base) or base
            klass = lot_class.of_lot(db, lot, cfg=cfg, item=member_row, repo=repo,
                                     head=frozen, milestones=member_marks,
                                     canons=canons,
                                     base=packet_target or base,
                                     base_sha=member_base)
            gate = merge_queue.review_gate(db, member_marks, frozen, repo=repo,
                                           klass=klass, item=member_row, cfg=cfg,
                                           admitted_heads=tuple(admitted_sources),
                                           production_cache=production_cache,
                                           record=record, packet=True)
        except Exception as exc:  # noqa: BLE001 - lecture impossible : refus
            return {"ok": False, "required": None, "klass": None,
                    "why": "constituent #%d: cannot read its review gate: %s"
                           % (lot, exc), "members": found, "own_paths": []}
        if not gate.get("ok"):
            return {"ok": False, "required": None, "klass": None,
                    "why": "constituent #%d: %s" % (lot, gate.get("why") or "no review"),
                    "members": found, "own_paths": []}
        # A waived/no-review gate can open without reading provenance. It
        # covers its vehicle delta, but cannot attest inherited authors.
        if gate.get("attribution_read"):
            admitted_sources.append(frozen)
        frozen_sources.append(frozen)
        # #11024 : la source d'un constituant déjà fusionné sur la cible est
        # l'ancien commit de branche (squash) ; prouvée sans apport au-delà de
        # la tête gelée, elle ne doit pas réapparaître comme delta du véhicule.
        if item.get("covered_source"):
            frozen_sources.append(item["covered_source"])
        constituents.append(entry)
    total = len(constituents)
    if not total:
        return None
    try:
        # #3091 : le delta propre se lit depuis la base du paquet, pas depuis
        # une ref de cible périmée du checkout de la porte : les commits que
        # la cible a gagnés depuis ne sont pas le delta du véhicule.
        start = plan_git._out(repo, "merge-base", anchor, head)
        if not start:
            raise VehicleError("cannot read merge-base(%s, %s)"
                               % (anchor[:12], head[:12]))
        own = own_changes(repo, start, head, frozen_sources,
                          fold=contract_fold(db, vehicle, row, repo, head))
    except VehicleError as exc:
        return {"ok": False, "required": None, "klass": None, "why": str(exc),
                "members": found, "own_paths": []}
    if not own["paths"]:
        return {"ok": True, "required": 0, "klass": None, "members": found,
                "own_paths": [], "admitted_heads": admitted_sources, "production_cache": production_cache,
                "why": ("%d constituent(s) reviewed on their frozen "
                                         "head(s); no proper vehicle delta" % total)}
    try:
        from . import lot_class

        canons = canons if canons is not None else work.configured_canons(cfg)
        klass = lot_class.class_of_paths(canons, str((row or {}).get("app") or ""),
                                         own["paths"])
        # #3183 : le plancher posé par le pilote sur le véhicule s'exige sur
        # son delta propre ; les membres portent le leur sur leur tête.
        from . import merge_queue, review_floor

        klass = review_floor.apply(dict(klass), db, vehicle, cfg=cfg)

        required = merge_queue.required_verdicts(klass)
    except Exception as exc:  # noqa: BLE001 - classe illisible : refus
        return {"ok": False, "required": None, "klass": None,
                "why": "vehicle class unreadable: %s" % exc, "members": found,
                "own_paths": own["paths"]}
    return {"ok": None, "required": required, "klass": klass, "members": found,
            "own_paths": own["paths"], "commits": own["commits"],
            "admitted_heads": admitted_sources, "production_cache": production_cache,
            "why": "proper delta: %d path(s)" % len(own["paths"])}
