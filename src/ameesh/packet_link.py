# SPDX-License-Identifier: AGPL-3.0-only
"""#2443 — persister le paquet d'une unité, sans lire le manifeste.

Un paquet (§11 bis/§12) est une branche `integration/**` portée par un lot
ordinaire (le « porteur »). Sa composition est une suite de commits de fusion
de première parente, chacun portant un trailer `ameesh-work: <lot>`. Jusqu'ici
`work show` et `sync-merges` ne connaissaient cette appartenance que par un
manifeste markdown (`reviews/**`) ou par le corps du porteur : le premier ne
la retrouvait qu'en le relisant, le second ignorait une unité dont le gel
d'origine verdict n'était pas un jalon `frozen` (#2366).

    ameesh work packet record <porteur> [--repo D] [--base SHA] [--head REF]
                              [--expect-pushed SHA]
    ameesh work packet show <lot|porteur> [--json]

`record` relit les commits de composition du dépôt (trailers, jamais le
manifeste), capture le gel effectif de chaque unité au même instant, et écrit
la liaison dans `work_packet_members` (migration 0465). `work show` et
`sync-merges` lisent ensuite cette table : le premier affiche le paquet, le
second ferme une unité quand le commit de composition est entré dans la cible
(`plan_git.probe`, revert #1825 compris) et que le gel courant de l'unité n'a
pas bougé depuis la composition.

#4501 : un enregistrement ne remplace jamais le manifeste d'une tête poussée
différente de la sienne. La tête poussée protégée `F` est le dernier gel
déclaré, ou la tête de branche vue en avance après ce gel (relevé partagé,
avant son propre gel) ; une composition `H != F` n'est écrite que si
`--expect-pushed F` le dit — le composeur qui détient la tête poussée ; un
second composeur, dont la lecture de la branche précède la poussée du premier,
s'abstient.

`record` ne touche pas au dépôt : aucune référence, aucun commit. Il refuse
avant d'écrire si le dépôt n'est pas celui du porteur, si l'intervalle
`base..head` est incohérent, si un trailer nomme un lot inconnu, ou si la
branche du porteur n'est pas `integration/**`.
"""
from __future__ import annotations

import re

from . import packet_head, plan_git, storage, work
from .db import DbError


class PacketLinkError(RuntimeError):
    """Composition illisible ou incohérente : rien n'est écrit."""


#: le trailer d'une unité (même forme que `scripts/paquet-compose.py`, #2157)
TRAILER = re.compile(r"(?im)^[ \t>*-]*ameesh-work[ \t]*:[ \t]*#?(\d+)[ \t]*$")
#: une branche de paquet
PACKET_PREFIX = "integration/"


def _commit(repo: str, ref: str) -> str | None:
    return plan_git._commit(repo, ref)


def _text(value) -> str:
    return str(value or "").strip()


def compositions(repo: str, base: str, head: str) -> tuple[list[dict], str, str]:
    """Les unités de composition entre `base` et `head`.

    Lit la première parente de `base..head` : chaque commit de fusion portant
    un/des trailer(s) `ameesh-work` est une unité ; sa tête composée est le
    second parent. Un commit de fusion sans trailer (mise à jour depuis la
    cible) n'est pas une unité. Un lot recomposé dans le même paquet garde sa
    place et prend le commit de composition le plus récent (le dernier dans
    l'ordre de composition).

    Rend `(units, base_sha, head_sha)` ; `units` : `work_item_id`, `unit_sha`,
    `source_sha`. Aucune unité : `PacketLinkError`.
    """
    base_sha, head_sha = _commit(repo, base), _commit(repo, head)
    if base_sha is None:
        raise PacketLinkError("base %r not found in %s" % (base, repo))
    if head_sha is None:
        raise PacketLinkError("head %r not found in %s" % (head, repo))
    if plan_git._git(repo, "merge-base", "--is-ancestor", base_sha,
                     head_sha).returncode != 0:
        raise PacketLinkError("base %s is not an ancestor of head %s"
                              % (base_sha[:12], head_sha[:12]))
    log = plan_git._out(
        repo, "log", "--first-parent", "--merges", "--reverse",
        "--format=%H%x1f%P%x1f%B%x1e", "%s..%s" % (base_sha, head_sha)) or ""
    units: dict[int, dict] = {}
    for record in log.split("\x1e"):
        record = record.strip()
        if not record:
            continue
        commit, _sep, rest = record.partition("\x1f")
        parents, _sep, body = rest.partition("\x1f")
        parents = parents.split()
        if not commit or len(parents) < 2:
            continue
        source = parents[1]
        for match in TRAILER.finditer(body):
            lot = int(match.group(1))
            units[lot] = {"work_item_id": lot, "unit_sha": commit, "source_sha": source}
    if not units:
        raise PacketLinkError(
            "no composition unit between %s and %s: no first-parent merge commit "
            "carries an `ameesh-work:` trailer" % (base_sha[:12], head_sha[:12]))
    return list(units.values()), base_sha, head_sha


def _target(repo: str, package: dict, explicit: str | None) -> str:
    """La cible de lecture : `--target`, sinon celle du porteur, sinon celle du
    dépôt ; publiée (`origin/…`) quand elle existe, comme les relevés."""
    target = _text(explicit) or _text(package.get("branch_target"))
    if not target:
        target = plan_git.default_target(repo) or ""
    if not target:
        raise PacketLinkError("no target: set --target, the carrier's target, "
                              "or `git config %s` in %s" % (plan_git.TARGET_GIT_KEY, repo))
    if _commit(repo, target) is None:
        raise PacketLinkError("target %r not found in %s (no fetch is done)"
                              % (target, repo))
    return plan_git.published_target(repo, target)


def _effective_freeze(db, lot: int, repo: str, target: str) -> str:
    """Le gel effectif de l'unité (déclaré ou d'origine verdict), résolu en
    commit complet quand le dépôt le connaît ; vide sinon (#1756, #2366)."""
    try:
        candidate = plan_git.freeze_candidate(
            work.milestones(db, lot), repo=repo, target=target)
    except Exception as exc:  # noqa: BLE001 - un gel illisible n'est pas une preuve
        raise PacketLinkError("lot #%d: effective freeze unreadable: %s" % (lot, exc)) from exc
    sha = plan_git.commit_id(candidate.get("sha"))
    if not sha:
        return ""
    return _commit(repo, sha) or sha


def _declared_freeze(db, lot: int, repo: str) -> tuple[str, float]:
    """La tête du dernier jalon `frozen` du lot et son instant ; vide sinon
    (#4501).

    C'est la tête que `paquet-auto.py` gèle juste après l'avoir poussée ; un
    `verdict` (même favorable) n'est pas une poussée et ne protège rien.
    """
    freeze = plan_git.latest_freeze(work.milestones(db, lot))
    sha = plan_git.commit_id((freeze or {}).get("sha"))
    if not sha:
        return "", 0.0
    return (_commit(repo, sha) or sha), float((freeze or {}).get("at_ts") or 0)


def _protected_pushed_head(db, package: dict, repo: str) -> str:
    """La tête poussée qu'un enregistrement ne remplace pas sans le dire.

    Le gel déclaré protège la tête poussée ; une tête de branche **vue en
    avance après ce gel** (`branch_head`, relevé de la forge) la remplace,
    même avant son propre gel : c'est une poussée plus récente, observation
    que la base partage entre les clones (le composeur d'un autre clone ne lit
    qu'une réf distante périmée). Lecture initiale : la relecture qui fait foi
    est faite sous le verrou du porteur par `record_packet` (#4501).
    """
    frozen, frozen_ts = _declared_freeze(db, int(package["id"]), repo)
    return packet_head.protected_head(
        frozen, frozen_ts, package.get("branch_head"),
        package.get("branch_head_ts") or 0)


def record(db, package_id: int, *, repo: str | None = None, base: str | None = None,
           head: str = "HEAD", branch: str | None = None, target: str | None = None,
           expect_pushed: str | None = None,
           composition_owner: str = "", composition_epoch: int = 0,
           composition_text: str | None = None, composer: str = "",
           actor: str = "", dry_run: bool = False, cfg=None) -> dict:
    """Enregistre la composition du paquet `package_id` ; rend le compte rendu.

    Le dépôt est vérifié comme celui du porteur (`work.lot_repository` /
    `work._checkout`, qui lit l'`origin`) : une composition d'un autre dépôt ne
    peut pas être attachée au porteur. `base` : par défaut la base commune
    entre `head` et la cible. Aucune écriture si `dry_run`.

    #4501 : un enregistrement ne remplace jamais le manifeste d'une tête
    poussée différente de la sienne. Un porteur dont la tête poussée est `F`
    (dernier gel, ou tête vue en avance après ce gel) n'accepte une tête
    `H != F` que si `expect_pushed` vaut `F` — le composeur qui détient cette
    tête le dit explicitement ; un second composeur, dont la lecture de la
    branche précède la poussée du premier, est refusé avant toute écriture.

    #9689 : sans bail propre (`composition_owner`), l'enregistrement prend
    le bail du porteur (#6563) dans sa propre transaction, ou le prouve :
    voir `_claim_carrier`.
    """
    if bool(composition_owner) != bool(composition_epoch):
        raise PacketLinkError("packet snapshot requires both composer owner and epoch")
    if composition_text is not None and not composition_owner:
        raise PacketLinkError("composition text requires a composer lease")
    package = work.get(db, package_id)
    if package is None:
        raise PacketLinkError("packet carrier #%s not found" % package_id)
    package_branch = _text(branch) or _text(package.get("branch"))
    if not package_branch.startswith(PACKET_PREFIX):
        raise PacketLinkError(
            "packet carrier #%s has branch %r: a package is a lot on an "
            "`integration/**` branch" % (package_id, package_branch or ""))
    declared_branch = _text(package.get("branch"))
    if not declared_branch:
        # #3905 : sans branche déclarée, `packet_reviews.is_vehicle` lit le
        # porteur comme un lot ordinaire ; son gel compte alors les auteurs de
        # toutes les unités et refuse toute famille (h-35 #3879). `--branch`
        # seul n'écrit que les membres : la branche se pose d'abord.
        raise PacketLinkError(
            "packet carrier #%s has no declared branch: associate it first "
            "(`ameesh work branch %s %s`), or its freeze reads it as an "
            "ordinary lot" % (package_id, package_id, package_branch))
    if _text(branch) and _text(branch) != declared_branch:
        raise PacketLinkError(
            "packet carrier #%s is on %s, not %s: correct the carrier's branch "
            "first (`ameesh work branch %s %s`)"
            % (package_id, declared_branch, _text(branch), package_id, declared_branch))
    # L165 (EP4) : l'enregistrement d'une composition de paquet est un geste du
    # pilote hors base (les unités seront fermées et le paquet poussé). Le bail
    # élu est vérifié avant les lectures du dépôt, puis journalisé dans la
    # transaction de l'écriture.
    from . import pilot_gesture
    fence = pilot_gesture.gate(cfg, db, "packet", "packet record #%d" % int(package_id),
                               project=(package.get("app") or None))
    try:
        slug = work.lot_repository(package, cfg)
    except work.WorkError as exc:
        raise PacketLinkError(str(exc)) from exc
    try:
        top = work._checkout(slug, repo, cfg)
    except work.WorkError as exc:
        raise PacketLinkError(str(exc)) from exc
    target_ref = _target(top, package, target)
    head_sha = _commit(top, head)
    if head_sha is None:
        raise PacketLinkError("head %r not found in %s" % (head, top))
    # La tête enregistrée doit appartenir à la branche du porteur : lier la
    # composition d'une autre branche au mauvais paquet ne se rattrape pas.
    # La ref LOCALE d'abord (une ref distante peut être périmée après un
    # rebasage ou une publication partielle) ; une tête en avance sur la ref
    # est admise (le composeur peut enregistrer avant de pousser), une tête en
    # retard ne l'est pas.
    tip = _commit(top, "refs/heads/" + package_branch)
    if tip is None:
        tip = _commit(top, "refs/remotes/origin/" + package_branch)
    if tip is not None and plan_git._git(
            top, "merge-base", "--is-ancestor", tip, head_sha).returncode != 0:
        raise PacketLinkError(
            "head %s is not on the carrier's branch %s (tip %s): run the "
            "record from the package worktree, or pass --head/--branch"
            % (head_sha[:12], package_branch, tip[:12]))
    # #4501 : le porteur est sur une tête poussée F (gelée, ou vue en avance
    # après un gel). Un enregistrement de H != F est une recomposition qui
    # remplace la composition de F ; seul le composeur qui détient F (il l'a
    # poussée, ou il l'a lue comme tête distante au départ) le déclare par
    # `expect_pushed`. Sans cela, on n'écrase pas le manifeste d'une tête
    # qu'un autre composeur a poussée — témoin h-12 du 29/10 : le tic a rejoué
    # un porteur dont la ci-full tournait, et ses 9 unités locales ont
    # remplacé les 27 de c68edfb. Cette lecture-ci est un refus rapide : la
    # relecture sous le verrou du porteur, dans la transaction de
    # `record_packet`, fait foi (un gel peut avancer entre les deux).
    frozen = _protected_pushed_head(db, package, top)
    expected = _text(expect_pushed)
    if frozen and not packet_head.same_commit(frozen, head_sha) \
            and not (expected and packet_head.same_commit(expected, frozen)):
        raise PacketLinkError(packet_head.refusal(
            int(package_id), frozen, head_sha, expected))
    if base is None:
        # Une recomposition garde la base de la composition précédente : si la
        # cible a été fusionnée dans le paquet entre-temps, `merge-base` aurait
        # avancé et les unités déjà composées sortiraient de l'intervalle.
        # Une base enregistrée n'est reprise que si la tête enregistrée est
        # encore ancêtre de `head` : le paquet a seulement grandi. Un paquet
        # recomposé sur une cible plus récente garde l'ancienne base pour
        # ancêtre, mais `base..head` traverserait alors la première parente de
        # la cible, dont les fusions de paquets portent aussi `ameesh-work:` :
        # la base commune fait foi.
        try:
            previous_members = memberships(db, package_ids=[int(package_id)])
        except DbError as exc:
            raise PacketLinkError(
                "recorded packet compositions unreadable (migration 0465 applied?): %s"
                % exc) from exc
        for member in previous_members:
            previous = _text(member.get("base_sha"))
            previous_head = _text(member.get("head_sha"))
            if previous and previous_head and _commit(top, previous) \
                    and _commit(top, previous_head) \
                    and plan_git._git(top, "merge-base", "--is-ancestor", previous_head,
                                      head_sha).returncode == 0:
                base = previous
                break
    if base is None:
        base = plan_git._out(top, "merge-base", head_sha, target_ref) or ""
        if not base:
            raise PacketLinkError("no common base between head %s and target %s"
                                  % (head_sha[:12], target_ref))
    units, base_sha, head_sha = compositions(top, base, head_sha)
    known = []
    for unit in units:
        lot = int(unit["work_item_id"])
        if work.get(db, lot) is None:
            raise PacketLinkError(
                "composition trailer names lot #%d, which does not exist: nothing "
                "written" % lot)
        unit["frozen_sha"] = _effective_freeze(db, lot, top, target_ref)
        known.append(unit)
    report = {"package": int(package_id), "branch": package_branch,
              "base": base_sha, "head": head_sha, "target": target_ref,
              "units": known, "dry_run": bool(dry_run), "recorded": False}
    if dry_run:
        return report
    note = ("packet composition recorded: %d unit(s) %s..%s (branch %s)"
            % (len(known), base_sha[:12], head_sha[:12], package_branch))
    snapshot = None
    if composition_owner:
        from . import packet_composition, packet_red, packet_snapshot
        manifest = composition_text
        if manifest is None:  # Compatibility with historical committed manifests.
            path = packet_red.manifest_name(package_branch)
            manifest_file = plan_git._git(top, "show", "%s:%s" % (head_sha, path))
            manifest = (manifest_file.stdout.decode("utf-8")
                        if manifest_file.returncode == 0 else None)
        if manifest is None:
            raise PacketLinkError("packet snapshot: composition manifest missing")
        previous = packet_snapshot.exact(db, repository=slug,
            target=target_ref, package_id=int(package_id), branch=package_branch,
            head=head_sha)
        if previous and (previous["payload"]["units"] != known
                         or previous["payload"]["manifest"] != manifest):
            raise PacketLinkError("packet snapshot: exact head has different composition")
        snapshot_payload = (previous["payload"] if previous else
                            packet_snapshot.payload(db, known, manifest))
        snapshot = dict(
            repository=slug, target=packet_snapshot.target_name(target_ref),
            package_id=int(package_id), branch=package_branch,
            head_sha=head_sha, base_sha=base_sha,
            payload=snapshot_payload, actor=actor,
            lease_key=packet_composition.key(package.get("app") or "", int(package_id)),
            lease_owner=composition_owner, lease_epoch=int(composition_epoch))
    try:
        with db.transaction() as tx:
            if fence is not None:
                fence.hold(tx)
            report["members"] = storage.of(tx).work.record_packet(
                int(package_id), branch=package_branch, base_sha=base_sha,
                head_sha=head_sha, units=known, note=note, actor=actor,
                expect_pushed=expected or None)
            if not composition_owner:
                # #9689 : le bail du porteur est pris (ou prouvé) dans la
                # transaction même de l'écriture, jamais lu avant elle ; après
                # `record_packet`, dont les refus (#4501) gardent la main.
                report["lease"] = _claim_carrier(tx, package, int(package_id),
                                                 _text(composer), actor)
            # Check the composer lease after acquiring the carrier row lock:
            # a blocked membership write must not outlive its lease.
            if snapshot is not None:
                report["snapshot"] = storage.of(tx).work.record_packet_snapshot(**snapshot)
    except DbError as exc:
        raise PacketLinkError("packet composition not recorded: %s" % exc) from exc
    report["recorded"] = True
    return report


#: #9689 : durée du bail pris par un enregistrement sans bail ; elle couvre
#: la poussée qui suit une composition à la main (le tic, refusé, reprend au
#: passage suivant).
RECORD_LEASE_TTL_S = 900


def record_owner(actor: str = "") -> str:
    """Le propriétaire du bail d'un enregistrement à la main : stable par
    acteur et hôte, pour que les unités successives renouvellent le même bail."""
    import getpass
    import socket
    who = _text(actor)
    if not who:
        try:
            who = getpass.getuser()
        except (KeyError, OSError):
            who = "inconnu"
    return "packet-record:%s@%s" % (who, socket.gethostname())


def _claim_carrier(tx, package: dict, package_id: int, composer: str,
                   actor: str) -> dict:
    """#9689 : sérialise l'enregistrement avec le bail du porteur.

    Témoin h-20261202-06 (#9687) : le tic tenait le bail pendant ses contrats
    (7c408eda7577) ; une composition à la main a été enregistrée puis poussée
    (36b9a992c87c), et la ci-full du tic a été refusée (« the ref moved »).

    Dans la transaction de l'écriture :

    * `composer` (enfant d'un détenteur, `AMEESH_COMPOSITION_OWNER`) : le bail
      vivant doit être le sien, relu `FOR SHARE` — sinon refus ;
    * sinon, le bail est **pris** (ou renouvelé) au nom de `record_owner` pour
      `RECORD_LEASE_TTL_S` : un autre détenteur vivant refuse l'écriture, et
      le tic qui voudrait composer ensuite voit le porteur tenu pendant la
      poussée. Une lecture préalable ne suffirait pas (prise du bail entre la
      lecture et l'écriture).
    """
    from . import packet_composition
    key = packet_composition.key(_text(package.get("app")), package_id)
    if composer:
        rows = tx.query(
            "SELECT owner FROM merge_locks WHERE target = %s AND owner IS NOT NULL"
            " AND expires_at > clock_timestamp() FOR SHARE", (key,))
        owner = _text(rows[0]["owner"]) if rows else ""
        if owner != composer:
            raise PacketLinkError(
                "packet carrier #%d: composer %s does not hold the composition "
                "lease (%s): nothing written"
                % (package_id, composer, owner or "lease not held"))
        return {"owner": owner, "taken": False}
    owner = record_owner(actor)
    epoch = storage.of(tx).work.land_lock(key, owner, RECORD_LEASE_TTL_S)
    if epoch is None:
        rows = tx.query("SELECT owner FROM merge_locks WHERE target = %s", (key,))
        holder = _text(rows[0]["owner"]) if rows else ""
        raise PacketLinkError(
            "packet carrier #%d is being composed by %s (live lease, #6563): "
            "nothing written; let that composition finish, or recompose through "
            "`paquet-auto`, never by hand on the same branch"
            % (package_id, holder or "another composer"))
    return {"owner": owner, "epoch": int(epoch), "taken": True,
            "ttl_s": RECORD_LEASE_TTL_S}


def memberships(db, *, item_ids=None, package_ids=None) -> list[dict]:
    """Les liaisons lues en base (voir `WorkItems.packet_members`, #2443)."""
    return storage.of(db).work.packet_members(item_ids=item_ids,
                                              package_ids=package_ids)


def for_item(db, item_id: int) -> list[dict]:
    """Les paquets enregistrés pour une unité, les plus récents d'abord."""
    return memberships(db, item_ids=[int(item_id)])


def describe(member: dict) -> str:
    """Une ligne lisible d'appartenance, sans manifeste."""
    return "#%s %s (unit %s, base %s)" % (
        member.get("package_id"), member.get("package_branch") or "?",
        (member.get("unit_sha") or "")[:12], (member.get("base_sha") or "")[:12])
