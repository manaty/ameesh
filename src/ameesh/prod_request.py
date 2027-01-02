# SPDX-License-Identifier: AGPL-3.0-only
"""#11406 : la demande de prod quotidienne (canon §17).

À l'heure locale déclarée par `projects.<projet>.prod_request`, la version la
plus récente attestée en staging et en avance sur la branche de prod reçoit sa
demande de go owner : un lot « prod <projet> <version> : go owner » et sa
décision prod-go/1. Ce module ne signe, ne fusionne ni ne déploie rien : le go
reste à l'owner, l'exécution à l'exécutant de staging du projet.

Le cœur (`decide`) est pur : une horloge et des faits lus ailleurs, un plan
en sortie. Un jour se ferme par un seul constat (`EVENT`), demande déposée ou
motif d'absence ; un second passage le même jour ne dépose rien, et un hôte
éteint à l'heure dite rattrape au premier passage (le créneau échu le plus
récent, jamais un créneau supposé).

Remplacement et reprise : une seule demande prod-go/1 reste ouverte par
projet. La demande précédente d'un même demandeur est remplacée par
`decisions.ask(supersedes=<id>)` : le retrait de l'ancienne, le dépôt de la
nouvelle et le constat du jour sont une seule transaction, sous le verrou du
projet prod-go/1. Le lien est structuré des deux côtés : la nouvelle décision
porte `supersedes` vers l'ancienne, dont le retrait porte
`withdrawn.replaced_by` vers la nouvelle. Une interruption ne laisse ni deux
demandes ouvertes, ni un jour clos sans demande, ni une demande sans constat.
Une demande en attente d'un autre demandeur ne peut être retirée que par
celui-ci : la passe la lui demande (une fois, clé d'idempotence) et ne dépose
rien tant qu'elle reste ouverte.

Lot de go remplacé (#11467) : le lot d'une version dépassée est fermé avec un
renvoi `superseded_by` vers le lot de la nouvelle, tout de suite s'il ne porte
aucune demande, au dépôt de la nouvelle s'il en porte une (retirée avec
`replaced_by`) ; jamais quand l'owner a déjà répondu.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

#: le constat d'un jour, un par projet et par créneau (`object` = day_key) ;
#: le type d'événement suit la contrainte `ameesh_events_type_check`
EVENT = "prod.request.day"

#: les motifs d'absence de demande (critère 4 du lot)
NOTHING_NEW = "rien de nouveau"
INCIDENT = "incident de prod en cours"
NEGATIVE = "test négatif sur la version"
REASONS = (NOTHING_NEW, INCIDENT, NEGATIVE)
#: #11806 : la branche de production n'est pas encore ancêtre de la tête de
#: release et aucun merge pinned n'a pu être préparé avant le go
PRODUCTION_ANCESTRY = "production pas ancêtre de la tête de release"


class ProdRequestError(RuntimeError):
    """The release head is not ready for a production go."""


def day_key(project: str, day: str) -> str:
    return "prod-request:%s:%s" % (project, day)


def slot(setting, now: float) -> tuple[float, str]:
    """Le créneau échu le plus récent : (instant, jour local ISO).

    Avant l'heure du jour, c'est celui de la veille : le rattrapage d'un hôte
    éteint à l'heure dite, jamais une demande avant l'heure."""
    tz = ZoneInfo(setting.timezone)
    hour, minute = (int(part) for part in setting.time.split(":"))
    local = datetime.fromtimestamp(now, tz)
    day = local.date()
    at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    if at.timestamp() > now:
        day = day - timedelta(days=1)
        at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    return at.timestamp(), day.isoformat()


@dataclass(frozen=True)
class Candidate:
    """Une version attestée en staging, en avance sur la branche de prod."""

    version: str
    sha: str
    lot: int | None = None
    key: tuple = ()
    #: la preuve d'attestation lue (`attested_versions` du modèle de release)
    proof: dict = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class Facts:
    """Ce que la passe a lu ; rien n'y est supposé."""

    candidates: tuple[Candidate, ...] = ()
    #: demandes prod-go/1 en attente du projet : {"id", "sha", "version"}
    pending: tuple[dict, ...] = ()
    #: incident de prod en cours (texte), sinon None
    incident: str | None = None
    #: test négatif par version : {version: texte}
    negative: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Plan:
    """`off` (aucun réglage), `done` (jour fermé), `skip` (motif), `ask`."""

    action: str
    day: str = ""
    reason: str = ""
    detail: str = ""
    candidate: Candidate | None = None
    replaces: tuple[int, ...] = ()

    def line(self, project: str) -> str:
        """La ligne du bilan pour ce jour."""
        if self.action == "ask":
            text = "%s %s : demande de prod %s" % (project, self.day,
                                                   self.candidate.version)
            if self.replaces:
                text += ", remplace %s" % ", ".join("#%d" % i for i in self.replaces)
            return text
        if self.action == "skip":
            return "%s %s : pas de demande de prod, %s%s" % (
                project, self.day, self.reason, " (%s)" % self.detail if self.detail else "")
        return "%s %s : %s" % (project, self.day, self.action)


def decide(setting, now: float, closed_days, facts: Facts) -> Plan:
    """Le plan du créneau échu ; `closed_days` : les jours déjà constatés."""
    if setting is None:
        return Plan("off")
    _, day = slot(setting, now)
    if day in set(closed_days or ()):
        return Plan("done", day)
    if facts.incident:
        return Plan("skip", day, INCIDENT, facts.incident)
    if not facts.candidates:
        return Plan("skip", day, NOTHING_NEW, "aucune version attestée en avance sur la prod")
    newest = max(facts.candidates, key=lambda c: c.key or (c.version,))
    if newest.version in facts.negative:
        return Plan("skip", day, NEGATIVE, "%s : %s" % (newest.version,
                                                        facts.negative[newest.version]),
                    candidate=newest)
    same = [p for p in facts.pending if p.get("sha") == newest.sha]
    if same:
        return Plan("skip", day, NOTHING_NEW, "demande #%d déjà ouverte pour %s"
                    % (int(same[0]["id"]), newest.version), candidate=newest)
    older = tuple(sorted(int(p["id"]) for p in facts.pending))
    return Plan("ask", day, candidate=newest, replaces=older)


# --------------------------------------------------------------------------
# lecture des faits et dépôt (la passe réelle)
# --------------------------------------------------------------------------
#: titre d'un incident de prod ouvert du projet (« incident prod … »)
INCIDENT_TITLE = re.compile(r"^\s*incident\s+(?:de\s+)?prod\b", re.I)
#: la note de l'exécutant de staging qui donne les révisions servies, sur le lot de go
ROLLBACK_NOTE = re.compile(r"(?:^|\s)(rollback=[^\s.,;][^\s]*)", re.I)
#: la note qui demande ces révisions, posée une fois sur le lot de go
ROLLBACK_ASKED = "prod-request: révisions servies demandées"


def go_ref(project: str, version: str) -> str:
    """La clé d'idempotence du lot de go (gabarit du lot manuel #11405)."""
    return "prod-go-%s-%s" % (project, version)


def closed_days(db, project: str, day: str) -> tuple[str, ...]:
    from . import storage
    rows = storage.of(db).events.recent_type(EVENT, 3, 5, object=day_key(project, day))
    return (day,) if rows else ()


def pending_requests(db, project: str, now: float) -> tuple[dict, ...]:
    """Les demandes prod-go/1 en attente du projet : {id, sha, version, requester}."""
    from . import decisions, prod_go
    out = []
    for view in decisions.pending(db, now):
        if view.get("project") != project:
            continue
        try:
            rule = prod_go.parse(view.get("question"), view.get("options") or ())
        except prod_go.ProdGoError:
            continue
        if rule and rule["project"] == project:
            out.append({"id": int(view["id"]), "sha": rule["sha"],
                        "version": rule["version"].removeprefix("release-"),
                        "requester": view.get("requester"), "lot": view.get("lot")})
    return tuple(out)


def asked_on(db, item, sha: str, now: float) -> tuple[int, str] | None:
    """La demande prod-go/1 de ce commit déjà portée par le lot de go, retirée
    exceptée : (id, état). Une réponse, signée ou non, ferme la question."""
    from . import decisions, prod_go, storage
    for row in storage.of(db).decisions.for_work_item(str(item["id"])):
        view = decisions.view_of(row, now)
        if view["state"] == "withdrawn":
            continue
        try:
            rule = prod_go.parse(view.get("question"), view.get("options") or ())
        except prod_go.ProdGoError:
            continue
        if rule and rule["sha"] == sha:
            return int(view["id"]), str(view["state"])
    return None


def open_incident(db, project: str) -> str | None:
    from . import work
    for state in work.OPEN_STATES:
        for item in work.storage.of(db).work.items(state=state, assignee=None, limit=1000):
            if (item.get("app") == project and item.get("type") == "bug"
                    and INCIDENT_TITLE.match(str(item.get("title") or ""))):
                return "lot #%d : %s" % (int(item["id"]), item.get("title"))
    return None


def candidates(release, provider, db, branch: str) -> tuple[Candidate, ...]:
    """Les versions attestées en staging dont le commit manque à la prod."""
    from . import release_cutoff as rc
    reader = getattr(provider, "attested_versions", None)
    if reader is None:
        return ()
    rc.fetch(release.repo, release.remote, branch, tag_prefix=provider.tag_prefix())
    prod = "refs/remotes/%s/%s" % (release.remote, branch)
    tags = provider.release_tags(release)
    # une version sautée n'est jamais ancêtre de la prod : seules comptent les
    # versions plus récentes que la dernière déjà en prod
    served = [provider.version_key(v) for v, sha in tags.items()
              if rc.is_ancestor(release.repo, sha, prod)]
    floor = max(served) if served else None
    ahead = {version: sha for version, sha in tags.items()
             if (floor is None or provider.version_key(version) > floor)
             and not rc.is_ancestor(release.repo, sha, prod)}
    out = []
    for proof in reader(release, db, ahead):
        out.append(Candidate(proof["version"], proof["sha"], proof["lot"],
                             key=tuple(provider.version_key(proof["version"])), proof=proof))
    return tuple(out)


def _git_checkout(repo: str) -> bool:
    if not repo or not os.path.isdir(repo):
        return False
    from . import release_cutoff as rc
    return rc._git(repo, "rev-parse", "--git-dir").returncode == 0


def resolve_release_head(release, provider, candidate: Candidate) -> Candidate:
    """#11806: read the release branch head when it carries the attested tree.

    A pinned-main merge advances the release branch without changing its
    tree; the branch head is then the production head while the attestation
    stays bound to the same content."""
    if not _git_checkout(release.repo):
        return candidate
    hook = getattr(provider, "release_head", None)
    if not callable(hook):
        return candidate
    from . import release_cutoff as rc
    try:
        head = hook(release, candidate.version, candidate.sha)
    except Exception as exc:  # noqa: BLE001 — unreadable head refuses, never guesses
        raise ProdRequestError(str(exc)) from exc
    if not head or head == candidate.sha:
        return candidate
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ProdRequestError("release head is not a full commit SHA: %r" % (head,))
    if not rc.same_tree(release.repo, candidate.sha, head):
        raise ProdRequestError(
            "release branch head %s differs from the attested tree %s"
            % (head[:12], candidate.sha[:12]))
    return replace(candidate, sha=head)


def prepare_production_head(release, provider, candidate: Candidate, branch: str) -> str:
    """#11806: the final head a prod-go must name.

    When the production branch is already an ancestor this is the candidate
    head. Otherwise the release model prepares the pinned-main merge and the
    final head must contain the production branch with the attested tree;
    without that preparation the request is refused."""
    if not _git_checkout(release.repo):
        return candidate.sha
    from . import release_cutoff as rc, prod_go
    try:
        production = prod_go.production_commit(release.repo, release.remote, branch)
    except prod_go.ProdGoError as exc:
        raise ProdRequestError(str(exc)) from exc
    if rc.is_ancestor(release.repo, production, candidate.sha):
        return candidate.sha
    hook = getattr(provider, "pin_production_head", None)
    if not callable(hook):
        raise ProdRequestError(
            "production branch %s (%s) is not an ancestor of release head %s"
            % (branch, production[:12], candidate.sha[:12]))
    try:
        final = hook(release, candidate.version, candidate.sha, branch, production)
    except Exception as exc:  # noqa: BLE001 — a failed preparation refuses the go
        raise ProdRequestError(str(exc)) from exc
    if not isinstance(final, str) or not re.fullmatch(r"[0-9a-f]{40}", final):
        raise ProdRequestError("prepared release head is not a full commit SHA")
    if not rc.is_ancestor(release.repo, production, final):
        raise ProdRequestError(
            "prepared release head %s does not contain production branch %s"
            % (final[:12], branch))
    if not rc.same_tree(release.repo, candidate.sha, final):
        raise ProdRequestError(
            "merge pinned %s changes the attested tree; new staging attestation required"
            % branch)
    return final


def negative_tests(release, candidate: Candidate | None) -> dict:
    from . import release_cutoff as rc
    if candidate is None:
        return {}
    reading = rc.ci_reading(release, candidate.sha)
    # les tests de la version : ses parts de CI (statuts de commit) et ses
    # checks requis ; jamais une porte de prod (« Release owner decision » est
    # rouge jusqu'au go demandé ici)
    negative = sorted(set(reading.get("required_negative") or ())
                      | {name for name, result in (reading.get("statuses") or {}).items()
                         if result == "failed"})
    return {candidate.version: ", ".join(negative)} if negative else {}


def served_revisions(db, lot: int) -> str | None:
    """La ligne `rollback=` notée sur le lot de go, la plus récente ; jamais supposée."""
    from . import work
    found = None
    for row in work.events_noted(db, lot, ""):
        note = str(row.get("note") or "")
        match = ROLLBACK_NOTE.search(note)
        if (match and not note.startswith(ROLLBACK_ASKED)
                and (row.get("actor") or work.SYSTEM_SENDER) != work.SYSTEM_SENDER):
            found = match.group(1)
    return found


def migration_lines(release, provider, sha: str, base: str) -> list[str]:
    from . import staging_migrations
    required = provider.migration_requirements(release, sha, base)
    rows = {}
    for target, items in sorted(required.items()):
        for item in items:
            rows.setdefault(item["name"], (item, []))[1].append(target)
    lines = []
    for name, (item, targets) in sorted(rows.items()):
        sql = subprocess.run(
            ["git", "-C", release.repo, "show",
             "%s:supabase/migrations/%s.sql" % (sha, name)],
            capture_output=True, check=True, timeout=30).stdout.decode("utf-8", "replace")
        kind = staging_migrations.classify(sql).kind
        lines.append("- %s (%s) sha256 %s, classe %s"
                     % (name, "+".join(targets), item["checksum"], kind))
    return lines


#: la ligne canon d'appartenance d'un commit de train à ses lots (#2157)
WORK_LINE = re.compile(r"^ameesh-work: (\d+)$", re.M)


def change_lines(release, sha: str, base: str, limit: int = 30,
                 db=None) -> tuple[list[str], int]:
    """Ce que la version change, une ligne par lot : « #<lot> <titre> » lus
    aux lignes `ameesh-work:` des fusions de train (#11467 : leur sujet,
    « Integration train », ne dit pas ce qu'on signe) ; un commit sans ces
    lignes garde son sujet, quel qu'il soit : rien de ce qu'on signe n'est
    masqué (B de mty-amh-impl-11 sur 9599ace8bca9)."""
    from . import release_cutoff as rc, work
    raw = rc._out(release.repo, "log", "--first-parent", "--format=%s%x1f%b%x1e",
                  "%s..%s" % (base, sha))
    commits = [c.strip("\n").split("\x1f", 1) for c in raw.split("\x1e") if c.strip()]
    subjects, shown, seen = [], [], set()
    for subject, body in ((c[0], c[1] if len(c) > 1 else "") for c in commits):
        subjects.append(subject)
        lots = [int(i) for i in WORK_LINE.findall(body)]
        if not lots:
            shown.append(subject)
            continue
        for lot in lots:
            if lot in seen:
                continue
            seen.add(lot)
            item = work.get(db, lot) if db is not None else None
            title = " ".join(str((item or {}).get("title") or "").split())
            shown.append(("#%d %s" % (lot, title)).rstrip())
    lines = ["- %s" % s for s in shown[:limit]]
    if len(shown) > limit:
        lines.append("- … %d de plus" % (len(shown) - limit))
    return lines, len(subjects)


def question(project: str, branch: str, candidate: Candidate, *, changes, ahead,
             migrations, rollback, until: float, replaces=()) -> str:
    proof = candidate.proof
    attested = proof.get("attested_ts")
    stamp = (datetime.fromtimestamp(attested, timezone.utc).strftime("%d/%m %H:%MZ")
             if attested else "?")
    runs = ", ".join("%s run %s" % item for item in sorted((proof.get("runs") or {}).items()))
    staged = ", ".join("%s:%s:%s…" % (m["target"], m["version"], m["checksum"][:12])
                       for m in proof.get("migrations") or ()) or "aucune"
    lines = ["Mise en prod de %s release-%s (%s), %d commits en avance sur %s."
             % (project, candidate.version, candidate.sha, ahead, branch),
             "Demande de prod quotidienne (#11406, canon §17), déposée par l'outil.",
             "", "Ce que la version change :", *(changes or ["- (aucun sujet lisible)"]),
             "", "Migrations absentes de %s :" % branch, *(migrations or ["- aucune"]),
             "", "Drapeaux qui restent éteints : aucun relevé outillé ; voir les notes "
             "de version.",
             "", "Preuves de staging : attesté par %s le %s (lot #%s, note %s) ; %s ; "
             "migrations staging %s." % (proof.get("actor") or "?", stamp, candidate.lot,
                                         proof.get("event"), runs or "?", staged)]
    if replaces:
        if len(replaces) == 1:
            replaced = "Remplace la demande #%d (supersedes, retrait atomique" % replaces[0]
        else:
            replaced = "Remplace les demandes %s (retraits atomiques" % ", ".join(
                "#%d" % i for i in replaces)
        lines += ["", replaced + " ; une seule demande ouverte par projet)."]
    lines += ["",
              "prod-go/1 project=%s sha=%s version=release-%s deploy=a migrations=%s "
              "merge=a until=%s" % (project, candidate.sha, candidate.version,
                                    "a" if migrations else "-",
                                    datetime.fromtimestamp(until, timezone.utc)
                                    .strftime("%Y-%m-%dT%H:%M:%SZ")),
              rollback]
    return "\n".join(lines)


def go_lot(db, release, provider, project: str, candidate: Candidate) -> int:
    """Le lot « prod <projet> <version> : go owner », créé une fois (clé `go_ref`).

    Réservé à l'exécutant de staging du projet (`staging_handoff`), comme le
    lot d'attestation : l'exécution lui reste, la décision à l'owner."""
    from . import storage, work
    ref = go_ref(project, candidate.version)
    existing = work.existing_by_unique_ref(db, ref)
    if existing is not None:
        return int(existing["id"])
    assignee, executor = provider._handoff_holder(db, release.staging_handoff)
    with db.transaction() as tx:
        tx.query("SELECT pg_advisory_xact_lock(hashtextextended(lower(%s), 0))", (ref,))
        existing = work.existing_by_unique_ref(tx, ref)
        if existing is not None:
            return int(existing["id"])
        created = storage.of(tx).work.add(
            type="evolution", source="release", app=project,
            title="prod %s %s : go owner" % (project, candidate.version),
            body="Demande de prod quotidienne (#11406) : go owner de release-%s (%s), "
                 "attestée en staging au lot #%s. Exécution par %s après go signé."
                 % (candidate.version, candidate.sha, candidate.lot,
                    release.staging_handoff),
            issue_ref=None, workstream=None, assignee=assignee, budget_usd=None,
            priority=1, actor=work.SYSTEM_SENDER, unique_ref=ref,
            note="created by the daily prod request (#11406)",
            external_executor=executor, footprint=[])
    return int(created["id"])


def close_replaced(cfg, db, release, provider, project: str, candidate: Candidate,
                   lot: int, *, requester: str, now: float,
                   replaced_by: int | None = None) -> list[int]:
    """#11467 : ferme les lots de go encore ouverts d'une version plus ancienne
    que `candidate` (`candidates` ne retient plus qu'elle), avec un renvoi
    `superseded_by` vers `lot`.

    Un lot sans demande en attente se ferme tout de suite (il attendait par
    exemple sa note rollback=). Un lot qui en porte une n'est fermé qu'avec
    `replaced_by`, la nouvelle demande : la sienne est d'abord retirée avec
    ce lien. Un lot dont une demande a reçu réponse reste ouvert : la réponse
    de l'owner est à l'exécutant, pas à la passe. Rend les lots fermés."""
    from . import decisions, storage, work
    tags = getattr(provider, "release_tags", None)
    if tags is None or not candidate.key:
        return []
    keys = [go_ref(project, version) for version in tags(release)
            if tuple(provider.version_key(version)) < candidate.key]
    closed = []
    for old in sorted(storage.of(db).work.by_unique_refs(keys) if keys else (),
                      key=lambda row: int(row["id"])):
        if int(old["id"]) == lot or old.get("state") not in work.OPEN_STATES:
            continue
        views = [decisions.view_of(row, now)
                 for row in storage.of(db).decisions.for_work_item(str(old["id"]))]
        if any(v["state"] not in ("pending", "withdrawn") for v in views):
            continue
        pending = [v for v in views if v["state"] == "pending"]
        # seul son demandeur retire une demande : celle d'un autre garde le lot
        if pending and (replaced_by is None
                        or any(v.get("requester") != requester for v in pending)):
            continue
        for view in pending:
            decisions.withdraw(cfg, db, int(view["id"]), requester=requester,
                               why="remplacée par la demande de %s (#11467)"
                                   % candidate.version,
                               now=now, replaced_by=replaced_by)
        work.close(db, int(old["id"]), superseded_by=lot, actor=work.SYSTEM_SENDER,
                   note="lot de go remplacé par #%d (%s, version plus récente "
                        "attestée en staging ; #11467)" % (lot, candidate.version))
        closed.append(int(old["id"]))
    return closed


def record(db, project: str, plan: Plan, **data) -> None:
    from . import storage
    storage.of(db).events.record(EVENT, day_key(project, plan.day), project,
                                 dict(data, day=plan.day, action=plan.action,
                                      reason=plan.reason, detail=plan.detail,
                                      line=plan.line(project)))


def run_project(cfg, db, release, doc, *, now: float, provider=None,
                apply: bool = True) -> dict:
    """Une passe pour un projet ; renvoie le constat (rien n'est signé ni déployé).

    `apply=False` (`--plan`) : le plan seul, sans lot, demande ni constat."""
    from . import decisions, mail, prod_go, release_cutoff as rc, work
    name = release.name
    setting = doc.prod_request(name)
    if setting is None:
        return {"project": name, "action": "off"}
    _, day = slot(setting, now)
    if closed_days(db, name, day):
        return {"project": name, "action": "done", "day": day}
    branch = doc.production_branch(name)
    provider = provider or rc.release_provider(release.model)
    incident = open_incident(db, name)
    found = () if incident else candidates(release, provider, db, branch)
    if found and apply:
        index = max(range(len(found)), key=lambda i: found[i].key)
        try:
            resolved = resolve_release_head(release, provider, found[index])
        except ProdRequestError as exc:
            refused = Plan("skip", day, PRODUCTION_ANCESTRY, str(exc),
                           candidate=found[index])
            record(db, name, refused, version=found[index].version)
            return {"project": name, "action": "skip", "day": day,
                    "line": refused.line(name), "refused": True}
        if resolved.sha != found[index].sha:
            found = tuple(resolved if i == index else item
                          for i, item in enumerate(found))
    newest = max(found, key=lambda c: c.key) if found else None
    facts = Facts(candidates=found, pending=pending_requests(db, name, now),
                  incident=incident,
                  negative=negative_tests(release, newest) if newest else {})
    plan = decide(setting, now, (), facts)
    if plan.action == "ask":
        previous = work.existing_by_unique_ref(db, go_ref(name, plan.candidate.version))
        asked = asked_on(db, previous, plan.candidate.sha, now) if previous else None
        if previous is not None and (previous.get("state") in work.TERMINAL or asked):
            # l'owner a déjà été saisi pour cette version : rien de nouveau
            plan = Plan("skip", day, NOTHING_NEW, "lot #%d de %s : %s"
                        % (int(previous["id"]), plan.candidate.version,
                           "demande #%d %s" % asked if asked else "déjà fermé"),
                        candidate=plan.candidate)
    if not apply:
        return {"project": name, "action": plan.action, "day": day, "plan": True,
                "line": plan.line(name)}
    if plan.action == "skip":
        record(db, name, plan, version=plan.candidate.version if plan.candidate else None)
        return {"project": name, "action": "skip", "day": day, "line": plan.line(name)}
    candidate = plan.candidate
    # le demandeur est le destinataire des rapports de release du projet
    requester = release.report
    if not requester:
        raise ValueError("release.projects.%s.report: no requester for the prod request"
                         % name)
    try:
        final_sha = prepare_production_head(release, provider, candidate, branch)
    except ProdRequestError as exc:
        refused = Plan("skip", day, PRODUCTION_ANCESTRY, str(exc), candidate=candidate)
        record(db, name, refused, version=candidate.version)
        return {"project": name, "action": "skip", "day": day,
                "line": refused.line(name), "refused": True}
    if final_sha != candidate.sha:
        candidate = replace(candidate, sha=final_sha)
    lot = go_lot(db, release, provider, name, candidate)
    close_replaced(cfg, db, release, provider, name, candidate, lot,
                   requester=requester, now=now)
    rollback = served_revisions(db, lot)
    if rollback is None:
        # garde du lot : la révision de retour arrière n'est jamais supposée
        asked = work.events_noted(db, lot, ROLLBACK_ASKED)
        if not asked:
            text = ("%s : noter sur ce lot la ligne rollback=<service>:<révision>,... des "
                    "révisions servies en prod de %s (lecture Cloud Run) ; la demande "
                    "de go part dès cette note." % (ROLLBACK_ASKED, name))
            # courrier d'abord, clé d'idempotence : une interruption entre le
            # courrier et la note rejoue le même courrier, jamais un doublon
            mail.send(db, work.SYSTEM_SENDER, release.staging_handoff, text,
                      work_item_id=str(lot),
                      idempotency_key="prod-request-rollback:%d" % lot)
            work.note(db, lot, text, actor=work.SYSTEM_SENDER)
        return {"project": name, "action": "wait-rollback", "day": day, "lot": lot}
    base = "refs/remotes/%s/%s" % (release.remote, branch)
    changes, ahead = change_lines(release, candidate.sha, base, db=db)
    migrations = migration_lines(release, provider, candidate.sha, base)
    until = now + prod_go.max_hours(cfg) * 3600 - 300
    why = "remplacée par la demande de %s (#11406)" % candidate.version
    # Le retrait des demandes précédentes, le dépôt de la nouvelle et le
    # constat du jour sont UNE transaction, sous le verrou du projet prod-go/1
    # (le même que `decisions.ask`) : une interruption avant le commit ne
    # laisse ni jour clos sans demande, ni demande sans jour, ni deux
    # demandes ouvertes ; une interruption après commit laisse les trois.
    with db.transaction() as tx:
        tx.query("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                 ("prod-go/1:%s" % name,))
        if closed_days(tx, name, day):
            return {"project": name, "action": "done", "day": day}
        current = pending_requests(tx, name, now)
        same = [p for p in current if p.get("sha") == candidate.sha]
        withdrawn = []
        if same:
            # une demande pour ce commit est apparue entre la lecture et le
            # verrou : ne pas en doubler le dépôt ; retirer seulement nos
            # demandes d'une autre version (hygiène « une seule ouverte »)
            for old in sorted((p for p in current
                               if p.get("requester") == requester
                               and p.get("sha") != candidate.sha),
                              key=lambda p: int(p["id"])):
                decisions.withdraw(cfg, tx, int(old["id"]), requester=requester,
                                   why=why, now=now, replaced_by=int(same[0]["id"]))
                withdrawn.append(int(old["id"]))
            closed = close_replaced(cfg, tx, release, provider, name, candidate, lot,
                                    requester=requester, now=now,
                                    replaced_by=int(same[0]["id"]))
            done = Plan("skip", day, NOTHING_NEW,
                        "demande #%d déjà ouverte pour %s"
                        % (int(same[0]["id"]), candidate.version), candidate=candidate)
            record(tx, name, done, version=candidate.version, withdrawn=withdrawn,
                   closed=closed)
            return {"project": name, "action": "skip", "day": day,
                    "line": done.line(name)}
        own = sorted((p for p in current if p.get("requester") == requester),
                     key=lambda p: int(p["id"]))
        foreign = [p for p in current if p.get("requester") != requester]
        if foreign:
            # Seul le demandeur titulaire peut retirer sa demande : lui écrire
            # (clé d'idempotence : un seul courrier par demande et version) et
            # ne rien déposer tant qu'elle reste ouverte. Le jour n'est pas
            # clos : le passage suivant, une fois le retrait fait, déposera.
            # Nos propres demandes d'une autre version sont retirées au passage
            # (une seule demande ouverte par projet).
            for old in own:
                decisions.withdraw(cfg, tx, int(old["id"]), requester=requester,
                                   why=why, now=now)
                withdrawn.append(int(old["id"]))
            for old in sorted(foreign, key=lambda p: int(p["id"])):
                holder = str(old.get("requester") or "")
                if holder:
                    mail.send(
                        tx, work.SYSTEM_SENDER, holder,
                        "Demande de prod #%d (%s) encore ouverte pour %s ; %s (%s) est "
                        "attestée en staging et la remplace (une seule demande ouverte "
                        "par projet). Retirez-la (ameesh decide withdraw %d) ou déposez "
                        "la demande pour %s ; la passe quotidienne (#11406) ne crée "
                        "aucune seconde demande et reprendra dès son retrait."
                        % (int(old["id"]), old.get("version"), name, candidate.version,
                           candidate.sha, int(old["id"]), candidate.version),
                        work_item_id=(str(old.get("lot")) if old.get("lot") is not None
                                      else None),
                        idempotency_key="prod-request-replace:%s:%d:%s"
                                        % (name, int(old["id"]), candidate.sha))
            pending_ids = sorted(int(p["id"]) for p in foreign)
            holders = ", ".join(sorted({str(p.get("requester") or "?")
                                        for p in foreign}))
            line = ("%s %s : remplacement en attente, demande(s) %s encore ouverte(s) "
                    "chez %s ; retrait demandé"
                    % (name, day, ", ".join("#%d" % i for i in pending_ids), holders))
            return {"project": name, "action": "wait-holder", "day": day,
                    "pending": pending_ids, "withdrawn": withdrawn, "line": line}
        # Aucune demande étrangère ouverte : la plus récente des nôtres est
        # remplacée par la nouvelle via `supersedes` (retrait atomique dans
        # ask) ; les éventuelles autres, impossibles sous la porte, sont
        # retirées avant le dépôt dans la même transaction.
        primary = own[-1] if own else None
        for old in own[:-1]:
            decisions.withdraw(cfg, tx, int(old["id"]), requester=requester,
                               why=why, now=now)
            withdrawn.append(int(old["id"]))
        replaced = sorted({*[int(p["id"]) for p in own], *withdrawn})
        plan = Plan("ask", day, candidate=candidate, replaces=tuple(replaced))
        text = question(name, branch, candidate, changes=changes, ahead=ahead,
                        migrations=migrations, rollback=rollback, until=until,
                        replaces=tuple(replaced))
        ask_kwargs = dict(
            requester=requester, question=text, lot=str(lot),
            options=("a=go complet : migrations, déploiement et fusion de release-%s"
                     % candidate.version, "b=pas de prod"),
            recommend="a", why="version la plus récente attestée en staging",
            urgent=True, due_ts=until, needs_signature=True, now=now)
        if primary is not None:
            ask_kwargs["supersedes"] = int(primary["id"])
        view = decisions.ask(cfg, tx, **ask_kwargs)
        closed = close_replaced(cfg, tx, release, provider, name, candidate, lot,
                                requester=requester, now=now, replaced_by=int(view["id"]))
        evidence = dict(withdrawn=replaced, closed=closed)
        if primary is not None:
            evidence["supersedes"] = int(primary["id"])
        record(tx, name, plan, version=candidate.version, lot=lot,
               decision=view.get("id"), **evidence)
        return {"project": name, "action": "ask", "day": day, "lot": lot,
                "decision": view.get("id"), "line": plan.line(name)}


def run(cfg, db, *, now: float | None = None, project: str | None = None,
        apply: bool = True) -> list[dict]:
    """La passe de tous les projets de release du canon ; un projet en erreur
    n'arrête pas les autres et le dit."""
    from . import mechanics, release_cutoff as rc
    now = time.time() if now is None else float(now)
    doc = mechanics.configured(cfg)
    out = []
    for name, release in sorted(rc.projects(cfg).items()):
        if project is not None and name != project:
            continue
        try:
            out.append(run_project(cfg, db, release, doc, now=now, apply=apply))
        except Exception as exc:  # noqa: BLE001 — rapporté, rejoué au tour suivant
            out.append({"project": name, "action": "error",
                        "error": "%s: %s" % (type(exc).__name__, exc)})
    return out


def render(results) -> list[str]:
    lines = []
    for row in results:
        text = row.get("line") or "%s %s : %s" % (row.get("project"), row.get("day", ""),
                                                  row.get("action"))
        if row.get("action") == "wait-rollback":
            text += " (lot #%s : révisions servies demandées)" % row.get("lot")
        if row.get("action") == "error":
            text += " (%s)" % row.get("error")
        lines.append(("plan : " if row.get("plan") else "") + text)
    return lines
