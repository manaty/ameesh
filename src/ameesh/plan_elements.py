# SPDX-License-Identifier: AGPL-3.0-only
"""#11734 (A5 de #11705) — éléments de `plan/<projet>/` passés en prod.

Canon §4 : « avancement = éléments du plan en prod », et le relevé du lundi
de l'auditeur (#11707) dit les éléments de la feuille de route passés en prod
dans la semaine et ceux qui restent. Ce module porte la source de ce chiffre :

* **le lien typé** lot → élément (`work_plan_elements`, migration 0678), posé
  au cadrage par ``ameesh plan-elements link <lot> <projet>/<clé>``. Un lot
  sert au plus un élément ; un lot sans lien ne compte pour aucun élément ;
* **les éléments d'un projet**, lus au canon appliqué (commit épinglé de la
  première source Git, comme `mechanics`) : les lignes du tableau de
  ``plan/<projet>/index.md`` (clé : colonne « Clé » si elle existe, sinon
  « # ») et les fiches WorkPackage sous ``plan/<projet>/`` (clé : leur id) ;
* **l'état d'un élément** : en prod quand il a au moins un lot compté et que
  tous ses lots non abandonnés sont actifs au sens du §5, lu par
  `activation.compute` (ameesh : actif en staging attesté, §14 ; livré hors
  cible ; geste à reçu signé). Un lot que rien ne peut mesurer
  (`unmeasured`, ex. un projet sans attestation de prod) n'est pas prouvé
  actif : l'élément reste restant et le relevé le dit « non mesuré ».
  L'instant d'entrée en prod est le plus tardif des instants d'activation de
  ses lots (`activation.activated_at`, sinon la clôture) ; sans date
  lisible, l'élément est en prod mais non daté, jamais compté dans la
  semaine.

Le projet suivi est un paramètre ; aucun nom de client ici (§7). Lecture
seule, sauf la pose et le retrait du lien (une transaction, une ligne de
journal du lot).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time

from . import activation, storage
from . import work_lifecycle as lifecycle

SCHEMA = "ameesh-plan-elements/1"
PLAN_DIR = "plan/%s/"
INDEX = "index.md"
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: en-têtes de la colonne de clé stable, puis du numéro d'ordre (repli)
KEY_HEADERS = ("clé", "cle", "key", "id")
NUMBER_HEADERS = ("#", "n°", "no")
TITLE_HEADERS = ("élément", "element", "item")
NOTE_PREFIX = "plan element:"
WEEK_S = 7 * 86400.0


class PlanElementError(ValueError):
    """Refus lisible (lien invalide, élément inconnu, canon illisible)."""


# -- référence ---------------------------------------------------------------

def parse_ref(text) -> tuple[str, str]:
    """`"nexlink/2"` → `("nexlink", "2")`, sinon PlanElementError."""
    project, sep, key = str(text or "").strip().partition("/")
    if not sep or not PROJECT_RE.match(project) or not KEY_RE.match(key):
        raise PlanElementError(
            "plan element %r: expected <project>/<key> (key of a row of "
            "plan/<project>/index.md or id of a WorkPackage card)" % (text,))
    return project, key


# -- éléments du canon --------------------------------------------------------

def _cells(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|"):
        body = body[:-1]
    return [c.strip() for c in body.split("|")]


def _is_rule(cells) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c or "") for c in cells)


def _column(headers, names) -> int | None:
    low = [h.strip().lower() for h in headers]
    for name in names:
        if name in low:
            return low.index(name)
    return None


def index_elements(text: str) -> dict:
    """`{clé: {"key", "title", "number", "source": "index"}}` du premier
    tableau de `text` qui a une colonne « Élément » et une colonne de clé
    (« Clé ») ou de numéro (« # »). La clé stable l'emporte sur le numéro ;
    une ligne sans clé valide est ignorée."""
    lines = (text or "").splitlines()
    for at in range(len(lines) - 1):
        if not lines[at].lstrip().startswith("|"):
            continue
        headers = _cells(lines[at])
        if not _is_rule(_cells(lines[at + 1])):
            continue
        title_col = _column(headers, TITLE_HEADERS)
        key_col = _column(headers, KEY_HEADERS)
        number_col = _column(headers, NUMBER_HEADERS)
        if title_col is None or (key_col is None and number_col is None):
            continue
        out: dict = {}
        for line in lines[at + 2:]:
            if not line.lstrip().startswith("|"):
                break
            cells = _cells(line)
            cells += [""] * (len(headers) - len(cells))
            number = cells[number_col] if number_col is not None else ""
            key = cells[key_col].strip("`") if key_col is not None else ""
            key = key or number
            if not KEY_RE.match(key or ""):
                continue
            out[key] = {"key": key, "title": cells[title_col], "number": number or None,
                        "source": "index"}
        return out
    return {}


def _canon_source(cfg):
    from . import canon as canon_mod
    canons = canon_mod.load_configured(cfg) if cfg is not None else []
    if not canons or not canons[0].sources:
        raise PlanElementError("no readable canon: plan elements unavailable")
    source = canons[0].sources[0]
    if source.mode != "git" or not source.repo or not source.commit:
        raise PlanElementError("no exact canon commit applied: plan elements unavailable")
    return canons[0], source


def canon_elements(cfg, project: str, *, loaded=None) -> dict:
    """`{"commit", "elements": {clé: élément}}` du plan de `project` au canon
    appliqué. `loaded` : `(canon, source)` déjà lus (tests, appelant qui a
    déjà chargé le canon). Canon illisible : PlanElementError (fail closed)."""
    from . import canon as canon_mod
    if not PROJECT_RE.match(str(project or "")):
        raise PlanElementError("project %r: invalid name" % (project,))
    canon, source = loaded if loaded is not None else _canon_source(cfg)
    prefix = PLAN_DIR % project
    elements: dict = {}
    raw = canon_mod.git_read(source.repo, source.commit,
                             (source.prefix or "") + prefix + INDEX)
    if raw is not None:
        elements.update(index_elements(raw.decode("utf-8", "replace")))
    for package in getattr(canon, "packages", ()) or ():
        fiche = getattr(package, "fiche", None)
        path = str(getattr(fiche, "bundle_path", "") or getattr(fiche, "path", "") or "")
        if not (path.startswith(prefix) or ("/" + prefix) in path):
            continue
        key = str(getattr(package, "id", "") or "")
        if KEY_RE.match(key) and key not in elements:
            elements[key] = {"key": key, "title": getattr(package, "title", "") or "",
                             "number": None, "source": "card"}
    return {"commit": source.commit, "elements": elements}


# -- lien ---------------------------------------------------------------------

def link(db, item_id: int, ref: str, *, actor: str, cfg=None, plan: dict | None = None) -> dict:
    """Pose (ou remplace) le lien du lot vers `ref`, vérifié au canon ; une
    ligne de journal. `plan` : le résultat de `canon_elements` (tests)."""
    project, key = parse_ref(ref)
    cfg = cfg if cfg is not None else getattr(db, "cfg", None)
    plan = plan if plan is not None else canon_elements(cfg, project)
    if key not in (plan.get("elements") or {}):
        known = ", ".join(sorted(plan.get("elements") or ())) or "none"
        raise PlanElementError("plan element %s/%s not found in the canon "
                               "(plan/%s/ @ %s; known keys: %s)"
                               % (project, key, project,
                                  str(plan.get("commit") or "?")[:12], known))
    commit = plan.get("commit")
    commit = commit if re.fullmatch(r"[0-9a-f]{40}", str(commit or "")) else None
    with db.transaction() as tx:
        rows = tx.query("SELECT state FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                        (int(item_id),))
        if not rows:
            raise PlanElementError("lot %s not found" % item_id)
        tx.execute(
            "INSERT INTO work_plan_elements"
            " (work_item_id, project, element, canon_commit, linked_by)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (work_item_id) DO UPDATE SET project = excluded.project,"
            "   element = excluded.element, canon_commit = excluded.canon_commit,"
            "   linked_by = excluded.linked_by, linked_at = now()",
            (int(item_id), project, key, commit, actor or "inconnu"))
        storage.of(tx).work.note(int(item_id), rows[0]["state"],
                                 "%s %s/%s" % (NOTE_PREFIX, project, key),
                                 actor or "inconnu")
    return {"lot": int(item_id), "project": project, "element": key,
            "canon_commit": commit}


def unlink(db, item_id: int, *, actor: str) -> bool:
    """Retire le lien du lot ; False s'il n'en avait pas."""
    with db.transaction() as tx:
        rows = tx.query("SELECT state FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                        (int(item_id),))
        if not rows:
            raise PlanElementError("lot %s not found" % item_id)
        gone = tx.query("DELETE FROM work_plan_elements WHERE work_item_id = %s"
                        " RETURNING project, element", (int(item_id),))
        if not gone:
            return False
        storage.of(tx).work.note(int(item_id), rows[0]["state"],
                                 "%s unlinked (was %s/%s)" % (
                                     NOTE_PREFIX, gone[0]["project"], gone[0]["element"]),
                                 actor or "inconnu")
    return True


def link_rows(db, project: str) -> list:
    """Les liens du projet : `work_item_id`, `element`, `canon_commit`."""
    return list(db.query(
        "SELECT work_item_id, element, canon_commit FROM work_plan_elements"
        " WHERE project = %s ORDER BY element, work_item_id", (project,)) or ())


def links(db, project: str) -> dict:
    """`{clé: [lot id, …]}` des liens du projet."""
    out: dict = {}
    for row in link_rows(db, project):
        out.setdefault(str(row["element"]), []).append(int(row["work_item_id"]))
    return out


def _titles_reader(cfg, project: str):
    """`commit → {clé: titre}` du tableau de `plan/<projet>/index.md` à ce
    commit du canon, None s'il est illisible (mis en cache par commit)."""
    from . import canon as canon_mod
    cache: dict = {}

    def read(commit: str):
        if commit not in cache:
            try:
                _, source = _canon_source(cfg)
                raw = canon_mod.git_read(source.repo, commit, (source.prefix or "")
                                         + PLAN_DIR % project + INDEX)
            except PlanElementError:
                raw = None
            cache[commit] = (None if raw is None else
                             {k: v["title"] for k, v in
                              index_elements(raw.decode("utf-8", "replace")).items()})
        return cache[commit]
    return read


def to_review(row: dict, elements: dict, current_commit, titles_at) -> dict | None:
    """#11734 (mesh-design, 01/01) : un lien posé sur un simple « # » (aucune
    colonne « Clé ») suit la ligne, pas l'élément : si l'owner a réordonné le
    tableau depuis la pose, il désigne un autre élément. Rend `{lot, element,
    was, now}` quand le titre de la ligne au commit de pose diffère du titre
    courant, ou que ce commit est absent ou illisible (rien n'est compté sans
    preuve) ;
    None si le lien tient."""
    key = str(row["element"])
    element = elements.get(key) or {}
    commit = row.get("canon_commit")
    if element.get("source") != "index" or element.get("number") != key:
        return None
    if commit and commit == current_commit:
        return None
    # sans commit de pose (NULL) : aucune preuve que la ligne n'a pas bougé
    old = titles_at(commit) if commit else None
    was = (old or {}).get(key)
    if old is not None and was == element.get("title"):
        return None
    return {"lot": int(row["work_item_id"]), "element": key,
            "was": was if old is not None else None, "now": element.get("title")}


# -- état des éléments ----------------------------------------------------------

def _entered_at(db, item: dict, step: dict, shas: dict, cfg) -> float | None:
    """Instant où le lot est devenu actif, ou None s'il n'est pas lisible."""
    if step.get("step") == activation.ACTIVE:
        sha = shas.get(int(item["id"]))
        if not sha:
            return None
        return activation.activated_at(db, sha, lot=int(item["id"]), cfg=cfg).get("at")
    closed = item.get("closed_ts")
    return float(closed) if closed is not None else None


def assess(element_lots, items: dict, steps: dict, entered: dict) -> dict:
    """L'état d'un élément, en pur calcul.

    `element_lots` : ids des lots liés ; `items` / `steps` / `entered` :
    par id, la ligne du lot, sa vue `activation.step_of` et son instant
    d'activation (ou None). Rend `{lots, counted, pending, unmeasured,
    in_prod, entered_at}` : en prod si au moins un lot est compté et
    qu'aucun lot non abandonné ne reste à activer."""
    counted, pending, unmeasured = [], [], []
    for lot in sorted(set(int(x) for x in element_lots or ())):
        step = steps.get(lot) or {}
        name = step.get("step")
        if name == activation.ABANDONED:
            continue
        if step.get("counted"):
            counted.append(lot)
        else:
            pending.append(lot)
            if name == activation.UNMEASURED:
                unmeasured.append(lot)
    in_prod = bool(counted) and not pending
    at = None
    if in_prod:
        dates = [entered.get(lot) for lot in counted]
        at = max(dates) if dates and all(d is not None for d in dates) else None
    return {"lots": sorted(set(int(x) for x in element_lots or ())), "counted": counted,
            "pending": pending, "unmeasured": unmeasured, "in_prod": in_prod,
            "entered_at": at}


def figure(db, project: str, *, since: float, until: float, cfg=None,
           plan: dict | None = None, titles_at=None) -> dict:
    """Le chiffre 1 du relevé du lundi pour `project`, sur `[since, until)`.

    Les éléments sont ceux du canon appliqué ; un lien vers une clé absente du
    canon (élément retiré, renuméroté) est rendu à part (`stale_links`) et ne
    compte pas. Un lien sur un « # » dont la ligne a changé depuis la pose est
    rendu « à revoir » (`review_links`, `to_review`) et ne compte pas non plus."""
    # le relevé (#11707) appelle sans cfg : celui de la connexion, comme activation
    cfg = cfg if cfg is not None else getattr(db, "cfg", None)
    plan = plan if plan is not None else canon_elements(cfg, project)
    elements = plan.get("elements") or {}
    titles_at = titles_at if titles_at is not None else _titles_reader(cfg, project)
    linked: dict = {}
    review = []
    for row in link_rows(db, project):
        moved = to_review(row, elements, plan.get("commit"), titles_at)
        if moved is not None:
            review.append(moved)
            continue
        linked.setdefault(str(row["element"]), []).append(int(row["work_item_id"]))
    wanted = sorted({lot for key, lots in linked.items() if key in elements for lot in lots})
    items = {}
    for lot in wanted:
        row = storage.of(db).work.get(lot)
        if row is not None and not lifecycle.is_follow_up(row):
            items[lot] = row
    steps = activation.compute(db, list(items.values()), cfg=cfg) if items else {}
    delivered = [i for i, r in items.items() if r.get("state") in lifecycle.DELIVERED]
    shas = (activation.merged_shas(storage.of(db).progress.lot_milestones(delivered))
            if delivered else {})
    entered = {lot: _entered_at(db, items[lot], steps[lot], shas, cfg)
               for lot in items if (steps.get(lot) or {}).get("counted")}
    rows = []
    for key, element in elements.items():
        state = assess([x for x in linked.get(key, ()) if x in items], items, steps, entered)
        rows.append(dict(element, **state))
    in_window = [r["key"] for r in rows if r["in_prod"] and r["entered_at"] is not None
                 and float(since) <= float(r["entered_at"]) < float(until)]
    return {
        "schema": SCHEMA, "project": project, "canon_commit": plan.get("commit"),
        "since": float(since), "until": float(until),
        "total": len(rows),
        "in_prod": [r["key"] for r in rows if r["in_prod"]],
        "entered_prod": in_window,
        "undated": [r["key"] for r in rows if r["in_prod"] and r["entered_at"] is None],
        "remaining": [r["key"] for r in rows if not r["in_prod"]],
        "unlinked": [r["key"] for r in rows if not r["lots"]
                     and r["key"] not in {m["element"] for m in review}],
        "unmeasured": [r["key"] for r in rows if not r["in_prod"] and r["unmeasured"]],
        "stale_links": sorted(k for k in linked if k not in elements),
        "review_links": review,
        "elements": rows,
    }


def line_of(fig: dict) -> str:
    """La ligne du relevé : « Feuille de route <projet> : N passés en prod
    cette semaine (…) ; M restants sur T (…) »."""
    def keys(values):
        return ", ".join(values) if values else "—"
    text = ("Feuille de route %s : %d élément(s) passé(s) en prod dans la semaine (%s) ; "
            "%d restant(s) sur %d (%s)" % (
                fig["project"], len(fig["entered_prod"]), keys(fig["entered_prod"]),
                len(fig["remaining"]), fig["total"], keys(fig["remaining"])))
    extra = []
    if fig.get("unlinked"):
        extra.append("sans lot lié : %s" % keys(fig["unlinked"]))
    if fig.get("unmeasured"):
        extra.append("prod non mesurée : %s" % keys(fig["unmeasured"]))
    revoir = ["#%d → %s" % (r["lot"], r["element"]) for r in fig.get("review_links") or ()]
    revoir += ["→ %s (absent du plan)" % k for k in fig.get("stale_links") or ()]
    if revoir:
        extra.append("lien à revoir : %s" % ", ".join(revoir))
    return text + (" ; " + " ; ".join(extra) if extra else "") + "."


def weekly_line(db, project: str, *, since: float, until: float, cfg=None) -> str:
    """La ligne du relevé du lundi (#11707) pour `project` ; jamais d'exception :
    un plan ou une base illisible est dit dans la ligne, sans chiffre inventé."""
    try:
        return line_of(figure(db, project, since=since, until=until, cfg=cfg))
    except Exception as exc:  # noqa: BLE001 - le relevé part quand même
        return "Feuille de route %s : chiffre illisible (%s: %s)." % (
            project, type(exc).__name__, " ".join(str(exc).split())[:160])


# -- commande -----------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ameesh plan-elements",
        description="#11734: lot → plan/<project>/ element links, and the elements "
                    "in production (canon §4, Monday report figure 1).")
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("link", help="link a lot to <project>/<key> (checked against the canon)")
    pl.add_argument("lot", type=int)
    pl.add_argument("ref")
    pl.add_argument("--actor", default="")
    pu = sub.add_parser("unlink", help="remove a lot's plan element link")
    pu.add_argument("lot", type=int)
    pu.add_argument("--actor", default="")
    ps = sub.add_parser("show", help="elements of a project: in production, remaining")
    ps.add_argument("--project", required=True)
    ps.add_argument("--days", type=float, default=7.0,
                    help="window ending now for 'entered production' (default 7)")
    ps.add_argument("--json", action="store_true")
    return p


def _actor(cfg, db, explicit: str) -> str:
    """`--actor`, sinon l'identité liée de la session (`work.resolve_actor`)."""
    from . import work
    actor, warning = work.resolve_actor(cfg, db, explicit or None)
    if warning:
        print("warning: %s" % warning, file=sys.stderr)
    return actor


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(argv)
    from . import config as config_mod
    from . import db as db_mod
    cfg = config_mod.load()
    db = db_mod.connect(cfg)
    try:
        if args.cmd == "link":
            out = link(db, args.lot, args.ref, actor=_actor(cfg, db, args.actor), cfg=cfg)
            print("lot #%d → %s/%s (canon %s)" % (out["lot"], out["project"], out["element"],
                                                  (out["canon_commit"] or "?")[:12]))
        elif args.cmd == "unlink":
            done = unlink(db, args.lot, actor=_actor(cfg, db, args.actor))
            print("lot #%d: %s" % (args.lot, "unlinked" if done else "no plan element link"))
        else:
            now = time.time()
            fig = figure(db, args.project, since=now - args.days * 86400.0, until=now, cfg=cfg)
            if args.json:
                print(json.dumps(fig, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                print(line_of(fig))
                for row in fig["elements"]:
                    print("  %-12s %-9s lots %s%s" % (
                        row["key"], "en prod" if row["in_prod"] else "restant",
                        ", ".join("#%d" % x for x in row["lots"]) or "—",
                        "  (non mesuré : %s)" % ", ".join("#%d" % x for x in row["unmeasured"])
                        if row["unmeasured"] else ""))
    except PlanElementError as exc:
        print("ameesh plan-elements: %s" % exc, file=sys.stderr)
        return 2
    finally:
        close = getattr(db, "close", None)
        if close:
            close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
