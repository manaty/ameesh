# SPDX-License-Identifier: AGPL-3.0-only
"""#8193 : les sujets de lots (tranche 3 de #8191, issue manaty/ameesh#6403).

Un sujet groupe des lots d'un même projet sous un slug court (`pricing-v2`),
créé par `ameesh work subject add` (table `work_subjects`, 0608). Le lot porte
sa référence dans `work_items.subject_id`, distincte de `workstream` (repli de
projet de la garde des modules, 0363).

Une fiche WorkPackage du canon reste un sujet : `work list --subject <id de
fiche>` rend aussi les lots rattachés à la fiche (`package_id`) ou à ses
enfants (`package_parent`), sans copie de la fiche ni PR canon.
"""
from __future__ import annotations

import re

from . import storage
from .db import Db
from .work import WorkError

#: un slug court : minuscules, chiffres et tirets, sans tiret au bord
SLUG = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
SLUG_MAX = 63


def _unknown(slug: str, project: str | None) -> WorkError:
    where = " in project %s" % project if project else ""
    return WorkError("unknown subject %r%s: create it first with "
                     "\"ameesh work subject add %s --title …\"" % (slug, where, slug))


def check_slug(slug: str) -> str:
    slug = (slug or "").strip()
    if not SLUG.match(slug) or len(slug) > SLUG_MAX:
        raise WorkError("subject slug %r: lowercase letters, digits and inner dashes, "
                        "at most %d characters (e.g. pricing-v2)" % (slug, SLUG_MAX))
    return slug


#: #9790 : borne du rang d'une phase (`--order`), une colonne `integer`
ORDER_MAX = 1_000_000


def check_order(order) -> int | None:
    if order is None:
        return None
    if isinstance(order, bool) or not isinstance(order, int) or not 0 <= order <= ORDER_MAX:
        raise WorkError("--order: an integer from 0 to %d" % ORDER_MAX)
    return order


def add(db: Db, slug: str, title: str, *, project: str, actor: str = "",
        order: int | None = None) -> tuple[dict, bool]:
    """Crée le sujet ; idempotent sur (projet, slug) : (sujet, créé ?).

    #9790 : `order` est le rang de la phase dans le projet ; rejoué sur un
    sujet existant, il le range à ce rang (même rang : rien n'est écrit), pour
    qu'un planificateur externe resynchronise l'ordre de ses jalons."""
    slug = check_slug(slug)
    order = check_order(order)
    title = (title or "").strip()
    if not title:
        raise WorkError("subject %s: --title is required" % slug)
    if not (project or "").strip():
        raise WorkError("subject %s: no project (pass --app <project>)" % slug)
    work = storage.of(db).work
    subject, created = work.subject_add(project.strip(), slug, title, author=actor,
                                        position=order)
    if not created and order is not None and subject.get("position") != order:
        subject = work.subject_set_position(subject["id"], order) or subject
    return subject, created


def find(db: Db, slug: str, *, project: str | None = None) -> dict | None:
    """Le sujet `slug` du projet ; sans projet, le seul sujet de ce slug
    (refus s'il est porté par plusieurs projets)."""
    slug = (slug or "").strip()
    if not project and ":" in slug:
        # `<projet>:<slug>` lève l'ambiguïté là où `--app` n'existe pas (work list)
        project, slug = slug.split(":", 1)
    rows = storage.of(db).work.subjects(project=project or None, slug=slug)
    if len(rows) > 1:
        raise WorkError("subject %s exists in several projects (%s): pass --app, or "
                        "<project>:%s" % (slug, ", ".join(row["project"] for row in rows), slug))
    return rows[0] if rows else None


def get(db: Db, slug: str, *, project: str | None = None) -> dict:
    subject = find(db, slug, project=project)
    if subject is None:
        raise _unknown(slug, project)
    return subject


def list_subjects(db: Db, *, project: str | None = None, open_only: bool = False) -> list[dict]:
    return storage.of(db).work.subjects(project=project or None, open_only=open_only)


def close(db: Db, slug: str, *, project: str | None = None, actor: str = "") -> dict:
    subject = get(db, slug, project=project)
    return storage.of(db).work.subject_close(subject["id"], actor=actor) or subject


def set_major(db: Db, slug: str, major, lot, *, project: str | None = None) -> dict:
    """#9836 : le plancher majeur du sujet, au registre — la majeure `major`
    (N.0.0) que son premier lot ouvre et le lot `lot` du go owner (#9742).

    Lu par la coupure de tout hôte qui tient le bail de release, jamais par la
    seule configuration de l'hôte. Idempotent ; un plancher déjà déclaré n'est
    ni déplacé ni abaissé (refus)."""
    for name, value in (("--major", major), ("--lot", lot)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise WorkError("%s: a positive integer" % name)
    subject = get(db, slug, project=project)
    row = storage.of(db).work.subject_set_major(subject["id"], major, lot)
    if row is None:
        raise WorkError("subject %s already opens %s.0.0 on lot #%s: a declared major "
                        "floor is never moved here" % (subject["slug"], subject.get("major"),
                                                       subject.get("major_lot")))
    return row


def settle_no_major(db: Db, slug: str, *, project: str | None = None) -> dict:
    """#9836 : tranche un sujet créé avant 0646 sans plancher majeur (`--none`) ;
    la coupure qui porte ses lots cesse de refuser. Idempotent ; refus si le
    sujet porte déjà un plancher."""
    subject = get(db, slug, project=project)
    row = storage.of(db).work.subject_settle_no_major(subject["id"])
    if row is None:
        raise WorkError("subject %s already opens %s.0.0 on lot #%s: a declared major "
                        "floor is never removed here" % (subject["slug"], subject.get("major"),
                                                         subject.get("major_lot")))
    return row


def lot_project(item: dict) -> str:
    """Le projet effectif d'un lot pour son sujet : `app`, sinon `workstream`
    (même repli que la garde des modules, 0363) ; '' sans projet."""
    return ((item.get("app") or "").strip()
            or (item.get("workstream") or "").strip())


def for_lot(db: Db, slug: str, *, project: str) -> dict:
    """Le sujet auquel rattacher un lot du projet `project` : connu, ouvert, du
    même projet que le lot. Un lot sans projet n'a pas de sujet : le chercher
    dans tous les projets rattacherait le lot à un sujet d'un autre."""
    project = (project or "").strip()
    if not project:
        raise WorkError("subject %s: the lot has no project (app or workstream); set it "
                        "first (ameesh work set-app)" % slug)
    subject = get(db, slug, project=project)
    if subject["project"] != project:
        raise _unknown(slug, project)
    if subject["state"] != "open":
        raise WorkError("subject %s is closed: reopen is not supported, create another "
                        "subject with \"ameesh work subject add\"" % subject["slug"])
    return subject


def attach(db: Db, item_id: int, slug: str | None, *, actor: str = "") -> dict:
    """Rattache un lot existant au sujet `slug` (None : le détache)."""
    from . import work
    item = work.get(db, item_id)
    if item is None:
        raise WorkError("lot %s not found" % item_id)
    subject = for_lot(db, slug, project=lot_project(item)) if slug else None
    row = storage.of(db).work.subject_attach(
        item_id, subject["id"] if subject else None,
        note="subject: %s" % subject["slug"] if subject else "subject: detached",
        actor=actor)
    if row is None:
        raise WorkError("lot %s not found" % item_id)
    return row


def lots(db: Db, ref: str, *, project: str | None = None) -> tuple[dict, list[dict]]:
    """Les lots du sujet `ref` : un slug de `work subject add`, ou l'id d'une
    fiche WorkPackage du canon (lots de la fiche et de ses enfants). Rend
    (description, lots) ; refus si `ref` n'est ni l'un ni l'autre."""
    ref = (ref or "").strip()
    subject = find(db, ref, project=project)
    card = storage.of(db).packages.get(ref)
    if subject is None and card is None:
        raise _unknown(ref, project)
    rows = storage.of(db).work.subject_items(
        subject_id=subject["id"] if subject else None,
        package_id=card["id"] if card else None)
    described = dict(subject) if subject else {"slug": ref, "title": card.get("title") or ""}
    if card is not None:
        described["package"] = card["id"]
    return described, rows


def filtered(db: Db, ref: str, *, state: str | None = None, assignee: str | None = None,
             limit: int | None = None) -> list[dict]:
    """`work list --subject` : les lots du sujet, avec les filtres de `work list`
    (état, assigné, limite), du plus récemment modifié au plus ancien."""
    from . import work
    from .agent_names import resolve as resolve_agent_name
    _, rows = lots(db, ref)
    if state:
        if state in ("merged", "promoted"):
            rows = [r for r in rows if (r.get("legacy_state") or r["state"]) == state]
        else:
            state = work._canonical_state(state)
            rows = [r for r in rows if r["state"] == state]
    if assignee:
        assignee = resolve_agent_name(assignee, db=db, operation="work.list_items")
        rows = [r for r in rows if r.get("assignee") == assignee]
    rows.sort(key=lambda r: float(r.get("updated_ts") or 0), reverse=True)
    return rows if limit is None else rows[:int(limit)]
