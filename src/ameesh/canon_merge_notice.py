# SPDX-License-Identifier: AGPL-3.0-only
"""#9755 : au GO d'un lot de canon, un courrier de fusion à un fusionneur joignable.

Le canon (§2, doctrine des PR de `manaty/home`) donne la fusion d'une PR de
canon au **pilote du projet**, ou au bureau (§10). Le bureau est souvent une
session `externe` sur le poste de l'humain : l'exécuteur ne peut pas la
réveiller, et un courrier déposé dans sa boîte y reste non remis (constat du
04/12 : les avis de #9733 ont attendu plus de deux heures, aucun courrier
« fusionner » n'était parti au GO).

Ce module envoie donc, une fois par tête gelée, le geste de fusion au premier
fusionneur **réveillable** : le pilote du projet d'abord, puis l'avatar déclaré
au canon (ou la route configurée de l'humain) seulement s'il est un agent que
l'exécuteur peut réveiller. Une session `externe` n'est jamais choisie pour ce
geste : sa copie reste lisible dans le fil du lot, sans courrier de plus.

L'avis est une **suite** de la transition `qa → validated`, jamais sa
condition : une lecture ou un envoi raté ne défait pas le GO ; il laisse une
note au lot, et l'escalade SLO `verdict_merge` garde le relais.
"""
from __future__ import annotations

from typing import Iterable

#: clé de la charge utile et préfixe de la clé d'idempotence du courrier
PAYLOAD_KEY = "canon_merge"
IDEMPOTENCY_PREFIX = "canon-merge"


def _cfg(db):
    return getattr(db, "cfg", None)


def _rows(db, listing=None) -> list:
    """Les lignes de registre, lues une seule fois par l'appelant si fournies."""
    if listing is not None:
        return [dict(row) for row in listing if (row or {}).get("name")]
    try:
        from . import storage
        return [dict(row) for row in storage.of(db).operations.listing()
                if (row or {}).get("name")]
    except Exception:  # noqa: BLE001 - registre illisible : aucun destinataire prouvé
        return []


def _by_name(rows: Iterable) -> dict:
    return {str(row.get("name")): row for row in rows or () if row.get("name")}


def _closed_hosts(db) -> set:
    """Les hôtes dont les claims sont fermés (même lecture que les briefs)."""
    try:
        from . import alert_briefs
        return alert_briefs.claims_closed_hosts(db)
    except Exception:  # noqa: BLE001 - une lecture ratée ne ferme pas un hôte
        return set()


def _human(cfg) -> str | None:
    """L'humain dont l'avatar peut fusionner (la route humaine du mesh)."""
    try:
        from . import notify
        return notify.parse_config(getattr(cfg, "notify", None) or {}).default_human
    except Exception:  # noqa: BLE001 - sans route humaine, aucun avatar
        return None


def _avatar_names(cfg, rows: list, project: str | None = None) -> list:
    """Les agents qui portent la route humaine : avatar déclaré, puis route
    configurée. Aucun nom n'est deviné hors de ces deux sources."""
    human = _human(cfg)
    if not human:
        return []
    try:
        from . import avatars
        names = []
        declared = avatars.configured(cfg).get(human)
        if declared:
            names.append(str(declared))
        for name in avatars.configured_desks(cfg, human, rows, project):
            if name not in names:
                names.append(str(name))
        return names
    except Exception:  # noqa: BLE001 - canon illisible : aucun avatar
        return []


def _wakeable(row: dict | None, closed: set) -> bool:
    """L'agent peut-il être réveillé par l'exécuteur pour ce geste ?

    Une ligne absente, retirée, arrêtée ou en pause ne l'est pas. Une session
    `externe` (0030) ne l'est jamais : elle lit son courrier par son propre
    script, au mieux des heures plus tard — c'est exactement le défaut que
    #9755 corrige. Un hôte aux claims fermés ne prendra pas de tour non plus.
    Aucun bail n'est exigé : un agent `execute` au repos reste réveillable par
    un courrier `event` (L125), contrairement à une session externe.
    """
    if not row:
        return False
    if row.get("retired_ts") is not None:
        return False
    mode = str(row.get("mode") or "").strip()
    if mode == "externe":
        return False
    status = str(row.get("status") or "").strip()
    if status in ("stopped", "dead", "error", "paused", "off"):
        return False
    if row.get("operator_paused"):
        return False
    host = str(row.get("host") or "")
    if host and host in closed:
        return False
    try:
        from . import review_designation
        if review_designation.is_budget_pause(row) \
                or review_designation.is_blocked_pause(row):
            return False
    except Exception:  # noqa: BLE001 - une pause illisible ne bloque pas le choix
        pass
    return True


def pilot(cfg, db) -> str:
    """Le pilote du projet du canon, lu au canon (`train_canon`), ou ""."""
    if cfg is None:
        return ""
    try:
        from . import train_canon
        reader = train_canon.canon_pilot_of(cfg)
        return str(reader(db) or "").strip()
    except Exception:  # noqa: BLE001 - rôle illisible : l'avatar peut prendre
        return ""


def avatar_reachable(cfg, db, listing=None, *, project: str | None = None) -> bool:
    """Un avatar de la route humaine est-il réveillable maintenant ?

    Sert à l'escalade SLO `verdict_merge` (#9755) : une cible non réveillable
    est sautée plutôt que de laisser le lot sans destinataire.
    """
    rows = _rows(db, listing)
    closed = _closed_hosts(db)
    by_name = _by_name(rows)
    for name in _avatar_names(cfg, rows, project):
        if _wakeable(by_name.get(name), closed):
            return True
    return False


def merger(cfg, db, item: dict, listing=None) -> tuple[str, str]:
    """`(nom, rôle)` du premier fusionneur réveillable, ou `("", "")`.

    Le pilote du projet d'abord : la doctrine du canon le nomme explicitement,
    et c'est un agent de l'exécuteur. L'avatar ne prend le geste que s'il est
    réveillable ; le bureau `externe` est donc sauté.
    """
    rows = _rows(db, listing)
    by_name = _by_name(rows)
    closed = _closed_hosts(db)
    canon_pilot = pilot(cfg, db)
    if canon_pilot and _wakeable(by_name.get(canon_pilot), closed):
        return canon_pilot, "pilot"
    for name in _avatar_names(cfg, rows, str((item or {}).get("app") or "") or None):
        if _wakeable(by_name.get(name), closed):
            return name, "avatar"
    return "", ""


def merge_command(item: dict, sha: str, repo: str = "") -> str:
    """La commande du canon, liée à la tête gelée (jamais `--admin`/`--force`)."""
    branch = str((item or {}).get("branch") or "").strip()
    parts = ["gh pr merge", branch]
    if repo:
        parts += ["--repo", repo]
    parts += ["--merge", "--match-head-commit", sha]
    return " ".join(parts)


def _repo(cfg, freeze: dict | None) -> str:
    """Le dépôt de la PR : la marque du gel d'abord, le clone du canon sinon."""
    try:
        from . import review_authors
        slug = review_authors.freeze_repository(freeze)
    except Exception:  # noqa: BLE001 - marque illisible
        slug = ""
    if slug:
        return slug
    if cfg is None:
        return ""
    try:
        from .modules import registry
        dev = registry.get("dev")
        clones = dev.canon_clones(cfg) if dev is not None else ()
        slugs = sorted({str(origin) for _path, origin in clones if origin})
    except Exception:  # noqa: BLE001 - clones illisibles
        return ""
    # Un seul dépôt de canon lisible : il est celui de la PR. Plusieurs sans
    # marque de gel : aucun nom n'est deviné (le brief restera générique).
    return slugs[0] if len(slugs) == 1 else ""


def _body(item: dict, sha: str, repo: str, command: str, role: str) -> str:
    title = str(item.get("title") or "")
    branch = str(item.get("branch") or "")
    where = (" in %s" % repo) if repo else ""
    who = ("the project pilot" if role == "pilot"
           else "the avatar (reachable for this gesture)")
    return (
        "Lot #%d \"%s\" has its review GO on head %s (canon lot%s, branch `%s`).\n"
        "You are %s: merge the canon PR now, at that exact head.\n"
        "  %s\n"
        "No ameesh package carries this PR (canon §2). Do not merge another "
        "head, never use --admin or --force: the GO and its ok verdicts are "
        "bound to the frozen head. The SLO escalation keeps the relay if this "
        "gesture is not done in time."
        % (int(item["id"]), title, sha, where, branch, who, command))


def _warn(db, lot: int, text: str) -> None:
    try:
        from . import work
        work.note(db, int(lot), text, actor=work.SYSTEM_SENDER, once=True)
    except Exception:  # noqa: BLE001 - la note ratée ne retient rien
        pass


def notify(db, lot: int) -> list[str]:
    """Dépose le courrier de fusion au GO d'un lot de canon.

    Rend les destinataires avertis. Idempotent par `(lot, tête gelée,
    destinataire)` : une relecture de la transition ou une passe de reprise ne
    renvoie pas le même geste. Un lot sans fusionneur réveillable laisse une
    note au lot une seule fois ; l'escalade SLO reste le relais.
    """
    from . import plan_git, stagnation, work

    lot = int(lot)
    try:
        item = work.get(db, lot)
    except Exception:  # noqa: BLE001 - lot illisible : rien à annoncer
        return []
    if not item or item.get("state") != "validated":
        return []
    if not stagnation.canon_target(item):
        return []
    branch = str(item.get("branch") or "").strip()
    if not branch.startswith(stagnation.CANON_BRANCH_PREFIX):
        return []
    try:
        marks = work.milestones(db, lot, limit=None)
        freeze = plan_git.latest_freeze(marks)
    except Exception:  # noqa: BLE001 - journal illisible : aucun SHA à lier
        return []
    sha = str((freeze or {}).get("sha") or "").strip()
    if not sha:
        return []
    cfg = _cfg(db)
    name, role = merger(cfg, db, item)
    if not name:
        _warn(db, lot,
              "canon merge notice: no wakeable canon merger for the GO at %s "
              "(the project pilot or a reachable avatar merges, canon §2); the "
              "SLO verdict_merge escalation keeps the relay" % sha[:12])
        return []
    repo = _repo(cfg, freeze)
    command = merge_command(item, sha, repo)
    key = "%s:%d:%s:%s" % (IDEMPOTENCY_PREFIX, lot, sha, name)
    try:
        from . import mail
        mail.send(db, work.SYSTEM_SENDER, name,
                  _body(item, sha, repo, command, role),
                  kind="event", work_item_id=str(lot),
                  payload={PAYLOAD_KEY: {"lot": lot, "sha": sha, "branch": branch,
                                         "repo": repo, "role": role,
                                         "command": command}},
                  idempotency_key=key)
    except Exception as exc:  # noqa: BLE001 - le GO est écrit ; l'avis se répare
        _warn(db, lot, "canon merge notice not delivered to %s: %s "
                       "(the SLO verdict_merge escalation keeps the relay)"
              % (name, exc))
        return []
    return [name]
