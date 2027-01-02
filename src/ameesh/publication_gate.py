# SPDX-License-Identifier: AGPL-3.0-only
"""#11829 : un lot de publication ne passe « delivered » que quand la version
publiée l'atteste (point 3 de #11827, cas nexlink #10112 : le bump fusionné
le 09/12 sans build, les téléphones restés sur la version du 22/11).

Un lot de publication nomme le composant publiable qu'il doit mettre en
production (`projects.<projet>.publishables`, canon, #11827) :

* dans son énoncé, par une ligne seule ``Publication : <composant>`` ;
* ou par une note ``publication: <composant>`` (`ameesh work note`), qui
  remplace la déclaration de l'énoncé ; ``publication lifted: <raison>`` la
  lève. La dernière marque fait foi.

`work.close_merged` consulte [`check`] sous le verrou du lot, quelle que soit
la voie du constat, comme la porte de production (#3022) :

* lot sans déclaration : rien n'est lu, la fermeture suit son cours ;
* lot déclaré : le contenu gelé du lot doit être entré dans la branche du
  composant publiée (`origin/<branche>`, `plan_git.probe`) ; la version
  attendue est la première version de cette branche qui le contient (le
  commit d'entrée s'il change la version, sinon un changement de version qui
  en descend) ; la version publiée (`publication_watch.published_version`)
  doit l'atteindre (`publication_watch.reached`) ou égaler une version qui le
  contient. Sinon le lot reste ouvert, « en attente de publication ».

La version publiée est lue par une commande ou une URL (jusqu'à
`publication_watch.READ_TIMEOUT_S`) : jamais sous le verrou. `close_merged`
la lit avant sa transaction ([`prefetch`]) et la passe à [`check`] ; une
déclaration apparue ou changée entre les deux retient jusqu'au passage
suivant. Toute lecture impossible (composant inconnu, canon, git, commande,
URL) retient : elle n'autorise jamais une fermeture (§3 : non concluant n'est
pas une preuve).
"""
from __future__ import annotations

import re

#: la marque d'un lot de publication, et sa levée explicite
_MARK = re.compile(r"^publication\s*:\s*(\S+)\s*$", re.I)
_LIFT = re.compile(r"^publication\s+lifted\s*:", re.I)
#: la déclaration de l'énoncé : une ligne seule, un nom de composant (label)
_DECLARED = re.compile(r"^\s*(?:\*\*)?Publication(?:\*\*)?\s*:\s*(?:\*\*)?\s*"
                       r"([A-Za-z0-9][A-Za-z0-9_.-]*?)(?:\*\*)?\s*\.?\s*$",
                       re.I | re.M)
#: motifs donnés au stockage (`Progress.lot_hold_events`), syntaxe commune
#: `re` / ARE PostgreSQL ; le filtre exact reste ici
NOTE_PATTERNS = (r"^publication\s*:", _LIFT.pattern)


def declared(body) -> str:
    """Le composant que l'énoncé déclare publier, ou ""."""
    found = _DECLARED.search(str(body or ""))
    return found.group(1) if found else ""


def marking(events, body="") -> dict | None:
    """La déclaration en vigueur : l'énoncé, puis les notes dans l'ordre
    d'écriture, la dernière l'emportant. Rend `{component, by, since}`."""
    name = declared(body)
    current = {"component": name, "by": "", "since": None} if name else None
    for event in events or ():
        text = str(event.get("note") or "").strip()
        if _LIFT.match(text):
            current = None
            continue
        found = _MARK.match(text)
        if found:
            current = {"component": found.group(1), "by": str(event.get("actor") or ""),
                       "since": event.get("created_ts")}
    return current


def read_marking(st, item: dict) -> dict | None:
    """La déclaration d'un lot ; le journal n'est lu que par motifs."""
    lot = int(item["id"])
    events = st.progress.lot_hold_events([lot], NOTE_PATTERNS)
    return marking((e for e in events if int(e["work_item_id"]) == lot),
                   item.get("body") or "")


def _component(item: dict, name: str, cfg):
    """Le composant déclaré au canon du projet du lot ; MechanicsError sinon."""
    from . import mechanics
    project = str(item.get("app") or "").strip()
    if not project:
        raise mechanics.MechanicsError("the lot has no project (app)")
    declared_ = mechanics.configured(cfg).publishables(project)
    for component in (declared_.components if declared_ else ()):
        if component.name == name:
            return component
    raise mechanics.MechanicsError("component %r is not a publishable of %s"
                                   % (name, project))


def prefetch(st, item: dict, *, repo: str | None = None, cfg=None) -> dict:
    """La version publiée du composant que le lot déclare, lue hors verrou.

    Rend `{}` pour un lot sans déclaration (ou au journal illisible : [`check`]
    le relit et retient), sinon `{composant: version}` ou `{composant:
    Exception}` ; une erreur reste une retenue dans [`check`]."""
    from . import prod_gate, publication_watch
    try:
        mark = read_marking(st, item)
    except Exception:  # noqa: BLE001 — check relit le journal et retient
        return {}
    if mark is None:
        return {}
    name = mark["component"]
    try:
        component = _component(item, name, cfg)
        checkout = prod_gate._repository(item, repo, cfg)
        return {name: publication_watch.published_version(component, cwd=checkout)}
    except Exception as exc:  # noqa: BLE001 — l'erreur retient, dans check
        return {name: exc}


def _retention(motif: str, mark: dict | None, item: dict, *,
               what: str = "publication") -> dict:
    mark = mark or {}
    return {"what": what, "motif": motif,
            "by": mark.get("by") or str(item.get("assignee") or ""),
            "since": mark.get("since"), "component": mark.get("component") or ""}


def _short(exc) -> str:
    return "%s: %s" % (type(exc).__name__, " ".join(str(exc).split())[:160])


def _base(repo: str, landed: str, ref: str) -> str | None:
    """Le commit de `ref` d'où part le lot : la bifurcation du commit d'entrée
    `landed` avec la ligne principale d'avant son entrée. Un lot entré en
    avance rapide part du parent de `landed` (au pire, une version du lot est
    prise pour antérieure : le lot reste retenu, jamais attesté à tort)."""
    from . import publication_watch as pw
    mainline = pw._git(repo, "rev-list", "--first-parent", ref, "--not", landed).split()
    after = set(pw._git(repo, "rev-list", "--ancestry-path",
                        "%s..%s" % (landed, ref)).split())
    entered = [sha for sha in mainline if sha in after]
    entry = landed
    if entered:
        oldest = entered[-1]
        parents = pw._git(repo, "rev-list", "--parents", "-n", "1", oldest).split()[1:]
        if parents and parents[0] != landed:
            entry = oldest
    parents = pw._git(repo, "rev-list", "--parents", "-n", "1", entry).split()[1:]
    if not parents:
        return None
    if entry == landed:
        return parents[0]
    return pw._git(repo, "merge-base", landed, parents[0]).strip() or None


def containing_versions(repo: str, landed: str, ref: str, component) -> tuple[str, ...]:
    """Les versions de `ref` qui contiennent le commit `landed`, la plus
    ancienne d'abord : celle de `landed` et celles des commits du fichier de
    version qui en descendent, hors la version d'où part le lot (`_base`).
    `publication_watch.Unreadable` si git échoue."""
    from . import publication_watch as pw
    base = _base(repo, landed, ref)
    before = None
    if base is not None:
        try:
            before = pw.version_at(repo, base, component)
        except pw.Unreadable:
            before = None                  # fichier de version absent avant le lot
    rows = pw._git(repo, "log", "--reverse", "--ancestry-path", "--format=%H",
                   "-n", str(pw.HISTORY_LIMIT), "%s..%s" % (landed, ref), "--",
                   component.main.path).split()
    out = []
    for sha in (landed, *rows):
        try:
            value = pw.version_at(repo, sha, component)
        except pw.Unreadable:
            continue
        if value != before and value not in out:
            out.append(value)
    return tuple(out)


def check(st, item: dict, *, sha: str = "", repo: str | None = None, cfg=None,
          published: dict | None = None) -> dict:
    """La porte de publication d'un lot à fermer.

    Rend `{"retention": dict | None, "proof": dict | None}` comme
    `prod_gate.check` : une retenue (`what: publication`) refuse la
    fermeture ; `proof` (`{component, branch, published, expected, landed}`)
    dit quelle version publiée atteste le lot. `published` : le résultat de
    [`prefetch`] ; sans lui (relevé à blanc, hors verrou) la version publiée
    est lue ici."""
    from . import plan_git, prod_gate, publication_watch as pw
    from .canon import CanonError, GitError
    from . import work as work_mod
    try:
        mark = read_marking(st, item)
    except Exception as exc:  # noqa: BLE001 — l'erreur retient, elle n'ouvre pas
        return {"retention": _retention(
            "déclaration de publication illisible (%s)" % _short(exc), None, item),
            "proof": None}
    if mark is None:
        return {"retention": None, "proof": None}
    name = mark["component"]
    head = "publication de %s" % name
    try:
        component = _component(item, name, cfg)
    except CanonError as exc:          # MechanicsError comprise : aucun repli
        return {"retention": _retention("%s : composant inconnu (%s), fermeture refusée"
                                        % (head, _short(exc)), mark, item),
                "proof": None}
    if published is None:
        published = prefetch(st, item, repo=repo, cfg=cfg)
    if name not in published:
        return {"retention": _retention("%s : déclaration changée depuis la lecture de la "
                                        "version publiée, relue au passage suivant" % head,
                                        mark, item), "proof": None}
    version = published[name]
    if isinstance(version, BaseException):
        return {"retention": _retention("%s : version publiée illisible (%s)"
                                        % (head, _short(version)), mark, item),
                "proof": None}
    waiting = "%s : en attente de publication (publiée %s)" % (head, version)
    lot = int(item["id"])
    try:
        marks = st.progress.lot_milestones([lot])
        freeze = plan_git.latest_freeze([m for m in marks if int(m["work_item_id"]) == lot])
        frozen = plan_git.full_commit_id((freeze or {}).get("sha")) if freeze else None
        if freeze is not None and not frozen:
            raise ValueError("freeze without a readable commit")
        candidate = frozen or plan_git.full_commit_id(sha)
        if not candidate:
            return {"retention": _retention("%s, aucun commit du lot à y chercher" % waiting,
                                            mark, item), "proof": None}
        checkout = prod_gate._repository(item, repo, cfg)
        ref = prod_gate._production_ref(checkout, component.branch)
        if ref is None:
            raise plan_git.MergeProbeError("branch %s not found in %s"
                                           % (component.branch, checkout))
        found = plan_git.probe(checkout, candidate, ref, lot=lot)
        if not found["merged"]:
            return {"retention": _retention("%s, %s pas encore sur %s" % (
                waiting, candidate[:12], component.branch), mark, item), "proof": None}
        landed = found["ref"] or candidate
        versions = containing_versions(checkout, landed, ref, component)
    except (plan_git.MergeProbeError, GitError, work_mod.WorkError, pw.Unreadable,
            ValueError) as exc:
        return {"retention": _retention("%s, version attendue non lue (%s)"
                                        % (waiting, _short(exc)), mark, item),
                "proof": None}
    if not versions:
        return {"retention": _retention(
            "%s, aucune version de %s ne contient encore %s : changement de version "
            "attendu" % (waiting, component.branch, landed[:12]), mark, item),
            "proof": None}
    for expected in versions:
        if pw.reached(version, expected):
            return {"retention": None, "proof": {
                "component": name, "branch": component.branch, "published": version,
                "expected": expected, "landed": landed}}
    return {"retention": _retention("%s, attendue %s (%s sur %s)" % (
        waiting, versions[0], landed[:12], component.branch), mark, item), "proof": None}


def proof_text(proof: dict) -> str:
    """La mention de la note de fusion d'un lot de publication."""
    return ("publication attestée : %s publiée %s, atteint %s (%s sur %s)"
            % (proof["component"], proof["published"], proof["expected"],
               str(proof["landed"])[:12], proof["branch"]))
