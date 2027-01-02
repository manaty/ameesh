# SPDX-License-Identifier: AGPL-3.0-only
"""Accepted roadmap Project definitions and their revision history."""
from __future__ import annotations

import json
from collections import Counter

from . import canon as cards
from . import roadmap_project_lock


def _text(value):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value.strip()


def _project_key(canon, name):
    if not _text(name):
        raise ValueError("expected a project identifier")
    origin, sep, local = name.partition("/")
    if not sep:
        origin, local = canon.id, name
    if not cards.CANON_ID_RE.fullmatch(origin) or not cards.PACKAGE_ID_RE.fullmatch(local):
        raise ValueError("invalid project identifier %r" % name)
    return origin + "/" + local


def _previous_card(canon, key, revision):
    """Resolve a removed predecessor at an explicitly pinned, accepted ancestor."""
    parsed = cards.split_ref(_text(revision))
    if not parsed or canon.member_of(revision) is None:
        return False
    _, member, path, commit = parsed
    source = next((s for s in canon.sources if s.member == member), None)
    if not source or source.mode != "git":
        return False
    prefix = source.prefix + "/" if source.prefix else ""
    if not path.startswith(prefix):
        return False
    relative = path[len(prefix):]
    if not cards._interesting(relative) or not cards.in_scope(relative, canon.scopes.get(member)):
        return False
    if not cards.git_contains(source.repo, commit, source.commit):
        return False
    blob = cards.git_read(source.repo, commit, path)
    if blob is None:
        return False
    try:
        block = cards.split_frontmatter(blob[:cards.FRONTMATTER_MAX].decode("utf-8"))
        data = cards.load_yaml(block) if block else None
    except (UnicodeDecodeError, cards.YamlError):
        return False
    return isinstance(data, dict) and data.get("type") == "Project" and (
        canon.id + "/" + str(data.get("id")) == key)


def _definition(canon, card, counts):
    raw = card.data
    local = _text(raw.get("id"))
    if not local or not cards.PACKAGE_ID_RE.fullmatch(local):
        raise ValueError("id must be an explicit local identifier (letters, digits, ., _, -)")
    if counts[local] != 1:
        raise ValueError("duplicate Project id %r" % local)
    key = _project_key(canon, local)
    result = {"id": key}
    for field in ("title", "outcome", "acceptance_criterion"):
        value = _text(raw.get(field))
        if not value:
            raise ValueError("%s must be a nonempty string" % field)
        result[field] = value
    beneficiaries = raw.get("beneficiaries")
    if not isinstance(beneficiaries, list) or not beneficiaries or not all(
            _text(person) for person in beneficiaries):
        raise ValueError("beneficiaries must be a nonempty list of strings")
    result["beneficiaries"] = [person.strip() for person in beneficiaries]
    responsible = canon.resolve_human(_text(raw.get("responsible")))
    if not responsible:
        raise ValueError("responsible must resolve to a unique human Member in this canon")
    result["responsible"] = responsible
    if "execution_project" in raw:
        execution_project = _text(raw["execution_project"])
        if not execution_project or not cards.NAME_RE.fullmatch(execution_project):
            raise ValueError("execution_project must be a project identifier")
        result["execution_project"] = execution_project
    for field in ("first_milestone", "target"):
        if field not in raw or raw[field] is None:
            continue
        value = _text(raw[field])
        if not value:
            raise ValueError("%s must be a nonempty string" % field)
        if len(value) > 200 or "\n" in value or "\r" in value:
            raise ValueError("%s must be one line of at most 200 characters" % field)
        result[field] = value
    if "delegates" in raw:
        delegates = raw["delegates"]
        if not isinstance(delegates, dict) or set(delegates) - {"links", "dates"}:
            raise ValueError("delegates must contain only links and dates lists")
        result["delegates"] = {}
        for gesture, principals in delegates.items():
            if not isinstance(principals, list):
                raise ValueError("delegates.%s must be a list" % gesture)
            resolved = []
            for principal in principals:
                principal = _text(principal)
                if principal and principal.startswith("human:"):
                    canonical = canon.resolve_human(principal)
                elif principal and principal.startswith("agent:"):
                    agent = canon.agent(principal[len("agent:"):])
                    canonical = "agent:" + agent.title if agent else None
                else:
                    canonical = None
                if not canonical:
                    raise ValueError("delegates.%s contains an unresolved or invalid principal" % gesture)
                if canonical in resolved:
                    raise ValueError("delegates.%s contains a duplicate principal" % gesture)
                resolved.append(canonical)
            result["delegates"][gesture] = resolved
    for field in ("products", "documents"):
        refs = raw.get(field, [])
        if not isinstance(refs, list):
            raise ValueError("%s must be a list of typed references" % field)
        result[field] = []
        for item in refs:
            if not isinstance(item, dict) or set(item) - {"type", "ref", "revision"} or (
                    not _text(item.get("type")) or not _text(item.get("ref"))
                    or ("revision" in item and not _text(item["revision"]))):
                raise ValueError("%s expects {type, ref, revision?}" % field)
            result[field].append({name: value.strip() for name, value in item.items()})
    for field in ("related_projects", "predecessors"):
        refs = raw.get(field, [])
        if not isinstance(refs, list):
            raise ValueError("%s must be a list of project identifiers" % field)
        result[field] = []
        for item in refs:
            pinned = field == "predecessors" and isinstance(item, dict)
            if pinned and set(item) != {"id", "revision"}:
                raise ValueError("a pinned predecessor needs id and revision")
            target = _project_key(canon, item["id"] if pinned else item)
            if target == key:
                raise ValueError("%s contains this Project's own identifier" % field)
            if pinned:
                if not _previous_card(canon, target, item["revision"]):
                    raise ValueError("invalid predecessor revision for %s" % target)
            elif target.startswith(canon.id + "/") and counts[target.split("/", 1)[1]] != 1:
                raise ValueError("%s: unresolved local Project %s" % (field, target))
            result[field].append({"id": target, "revision": item["revision"]} if pinned else target)
    return result


def _compile(canon):
    counts = Counter(_text(p.data.get("id")) for p in canon.roadmap_projects)
    definitions, findings = [], []
    for card in canon.roadmap_projects:
        try:
            definition = _definition(canon, card, counts)
        except ValueError as exc:
            findings.append(cards.Finding(
                "project-invalid", cards.ERROR, str(exc), path=card.path, member=card.member,
                roadmap_project=_text(card.data.get("id")) or card.path,
                untrusted=card.untrusted))
        else:
            definitions.append((card, definition))
    return definitions, findings


def validate(canon):
    return _compile(canon)[1]


def document_findings(db, canon):
    """#10194: milestones whose card document this canon revision no longer lists.

    DB-aware, next to `agent_names.conflicts`: a warning per milestone, tied to
    its Project, which blocks neither the canon nor any agent. The milestone
    keeps its recorded reference; `lifecycle.read` marks it `document_missing`.
    """
    from . import roadmap_project_lifecycle as lifecycle
    definitions = {definition["id"]: (card, definition)
                   for card, definition in _compile(canon)[0]}
    if not definitions:
        return []
    rows = db.query(
        "SELECT project_id, decision->'data' AS data FROM roadmap_project_events "
        "WHERE project_id = ANY(%s) AND decision->>'operation' = 'milestone' "
        "AND decision->'data' ? 'document' ORDER BY project_id, version",
        (sorted(definitions),))
    findings = []
    for row in rows:
        card, definition = definitions[row["project_id"]]
        milestone = row["data"]
        if lifecycle.document_matches(milestone["document"], definition["documents"]):
            continue
        findings.append(cards.Finding(
            "project-milestone-document-missing", cards.WARNING,
            "milestone %s references %s %s, which this card revision no longer lists"
            % (milestone["id"], milestone["document"]["type"], milestone["document"]["ref"]),
            path=card.path, member=card.member, roadmap_project=definition["id"],
            untrusted=card.untrusted))
    return findings


def sync_accepted(tx, canon):
    """The caller holds the canon registry lock and has verified the complete snapshot."""
    definitions, findings = _compile(canon)
    if findings or canon.untrusted or not canon.sources:
        return
    old = {row["id"]: row for row in tx.query(
        "SELECT id, revision, definition, active FROM roadmap_projects WHERE canon=%s",
        (canon.id,))}
    seen = set()
    changes = []
    for card, definition in definitions:
        key = definition["id"]
        seen.add(key)
        previous = old.get(key)
        # card.ref pins the whole member commit. Unrelated commits must leave
        # the applicable Project revision usable by clients holding that revision.
        if previous is None or not previous["active"] or previous["definition"] != definition:
            changes.append((key, card.ref, definition, True))
    sources = {s.member: s for s in canon.sources}
    for key, previous in old.items():
        if not previous["active"] or key in seen:
            continue
        _, member, path, commit = cards.split_ref(previous["revision"])
        # A membership or scope change can remove a card at an unchanged member SHA.
        source = sources.get(member)
        prefix = source.prefix + "/" if source and source.prefix else ""
        if (source and source.commit != commit and path.startswith(prefix)
                and cards.in_scope(path[len(prefix):], canon.scopes.get(member))):
            revision = cards.make_ref(canon, member, path, source.commit)
        else:
            root = canon.sources[0]
            revision = cards.make_ref(canon, root.member, "federation.yaml", root.commit)
        changes.append((key, revision, previous["definition"], False))
    for key, revision, definition, active in changes:
        # Same key as the link guard and change_link (#9768): a link proposal
        # and a canonical revision change are ordered, so a link records a
        # revision that was current when it was written.
        roadmap_project_lock.acquire(tx, key)
        payload = json.dumps(definition, ensure_ascii=False)
        tx.execute(
            "INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active)"
            " VALUES (%s,%s,%s,%s,%s::jsonb,%s) ON CONFLICT (id) DO UPDATE SET"
            " revision=EXCLUDED.revision, definition=EXCLUDED.definition, active=EXCLUDED.active",
            (key, canon.id, key.split("/", 1)[1], revision, payload, active))
        tx.execute(
            "INSERT INTO roadmap_project_revisions (project_id, revision, definition, active)"
            " VALUES (%s,%s,%s::jsonb,%s)", (key, revision, payload, active))


_COLUMNS = "id, canon, local_id, revision, definition, active"


def _flatten(row):
    return {**row["definition"], **{k: v for k, v in row.items() if k != "definition"}}


def get_definition(db, project_id):
    rows = db.query(f"SELECT {_COLUMNS} FROM roadmap_projects WHERE id=%s", (project_id,))
    return _flatten(rows[0]) if rows else None


def list_definitions(db, project_ids=None):
    sql = f"SELECT {_COLUMNS} FROM roadmap_projects WHERE active"
    params = ()
    if project_ids is not None:
        sql += " AND id IN (SELECT jsonb_array_elements_text(%s::jsonb))"
        params = (json.dumps(list(project_ids)),)
    return [_flatten(row) for row in db.query(sql + " ORDER BY id", params)]


def definition_history(db, project_id):
    return [_flatten(row) for row in db.query(
        "SELECT revision, definition, active, recorded_at::text AS recorded_at"
        " FROM roadmap_project_revisions WHERE project_id=%s ORDER BY ordinal", (project_id,))]
