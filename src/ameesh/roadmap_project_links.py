# SPDX-License-Identifier: AGPL-3.0-only
"""Explicit project links to execution lots and canonical WorkPackages."""
from __future__ import annotations

from . import agent_names, roadmap_project_lifecycle as lifecycle, roadmap_signed
from .storage.postgres import roadmap_project_links as store


class LinkError(ValueError):
    """The requested attachment is invalid or has changed since the caller read it."""


#: Card fields that form the contract a lot is attached under. Planning notes
#: (`first_milestone`, `target`) are included so a card rewrite that changes
#: the announced scope is visible to an attachment made under the old revision.
CONTRACT_FIELDS = ("outcome", "acceptance_criterion", "first_milestone", "target")


def _reason(reason):
    if not isinstance(reason, str) or not reason.strip() or "\x00" in reason:
        raise LinkError("reason must be a nonempty string")
    return reason.strip()


def _lot_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise LinkError("expected a positive lot ID")
    digits = str(value)
    if not digits.isascii() or not digits.isdigit() or len(digits) > 19:
        raise LinkError("expected a positive lot ID")
    value = int(digits)
    if not 0 < value < 2**63:
        raise LinkError("expected a positive lot ID")
    return value


def _same_agent(db, recorded, actor):
    """#9655 : the journal keeps the spelling of its time; a rename keeps the author."""
    return recorded == actor or (
        agent_names.resolve(recorded, db=db, operation="roadmap.project.link.replay")
        == agent_names.resolve(actor, db=db, operation="roadmap.project.link.replay"))


def open_canon(current, attached):
    """The open attachment a detach or verify addresses: the target's current
    canon when it is attached, else the single attachment left under a former
    canon. `portfolio scope` resolves it the same way (#9747)."""
    if current in attached:
        return current
    if not attached:
        raise LinkError("link is absent")
    if len(attached) > 1:
        raise LinkError("ambiguous attachment across former package canons")
    return attached[0]


def change_link(db, project_id, *, target_kind, target_id, relation, action, actor,
                expected_revision, expected_version, request_id, binding_id=None,
                signed_decision=None, milestone=None, approval=None, reason=None):
    """Record one change and return its receipt. Retries return the original receipt.

    The caller supplies the bound actor, current canon revision and link_version
    from its read. A request ID is unique within the project's link journal.
    `verify` turns a proposed attachment into a verified one. The responsible
    human or a human link delegate applies it with `signed_decision`: an
    owner-signed decision whose answered option names the clause
    `roadmap_signed.link_scope` of that proposal (#9747). A bound agent
    declared in `delegates.links` applies it with `approval` (the responsible
    human or a human link delegate, the instant and the external reference)
    and its active L41 binding; no signed decision is then used (#9898).
    Exactly one of the two authorizations verifies, and only `verify`.
    `attach` on an open link is a re-attachment to the project's newer canonical
    revision and requires `reason`; it preserves the link's milestone (an
    omitted milestone keeps the existing one, a different one is refused) and
    an agent cannot re-attach a verified link.
    """
    if action not in ("attach", "detach", "verify") or relation not in ("contribution", "prerequisite"):
        raise LinkError("expected attach/detach/verify and contribution/prerequisite")
    if reason is not None:
        reason = _reason(reason)
        if action != "attach":
            raise LinkError("a reason only accompanies a reattachment to a new revision")
    if target_kind not in ("lot", "package"):
        raise LinkError("expected a lot or package")
    if not all(isinstance(s, str) and s.strip()
               for s in (project_id, request_id, expected_revision, actor)):
        raise LinkError("project, actor, request ID and project revision are required")
    if actor.startswith("agent:"):
        actor = actor.removeprefix("agent:")
    if type(expected_version) is not int or expected_version < 0:
        raise LinkError("expected a nonnegative integer link version")
    if action == "verify":
        if (signed_decision is None) == (approval is None):
            raise LinkError("exactly one of a signed decision or an approval reference is "
                            "required to verify")
    elif signed_decision is not None or approval is not None:
        raise LinkError("a signed decision or an approval reference is only to verify a proposed link")
    if approval is not None:
        try:
            approval = lifecycle.approval_reference(approval)
        except lifecycle.LifecycleError as exc:
            raise LinkError(str(exc)) from exc
    if milestone is not None:
        if (not isinstance(milestone, str) or not milestone.strip()
                or "\x00" in milestone):
            raise LinkError("milestone must be a nonempty string")
        milestone = milestone.strip()
        if len(milestone) > 200:
            raise LinkError("milestone ID is too long")
        if action != "attach":
            raise LinkError("only an attachment names a milestone")
    lot_id = package_id = None
    if target_kind == "lot":
        target_id = lot_id = _lot_id(target_id)
    elif isinstance(target_id, str) and target_id.strip():
        package_id = target_id
    else:
        raise LinkError("expected a WorkPackage ID")

    with db.transaction() as tx:
        project = store.lock_project(tx, project_id)
        if not project:
            raise LinkError("project unavailable")
        previous = store.history(tx, project_id, request_id)
        if previous:
            receipt = previous[0]
            command = (expected_revision, expected_version + 1, action, relation, target_kind, target_id,
                       signed_decision, approval)
            if (not _same_agent(tx, receipt["actor"], actor)
                    or command != tuple(receipt[k] for k in ("revision", "version", "action",
                                                             "relation", "target_kind", "target_id",
                                                             "signed_decision", "approval"))
                    or (action == "attach" and (
                        receipt.get("reason") != reason
                        or (milestone is not None and receipt.get("milestone") != milestone)
                        or (reason is None and receipt.get("milestone") != milestone)))):
                raise LinkError("request ID already used for a different change")
            return receipt
        if not project["active"] or project["revision"] != expected_revision:
            raise LinkError("project withdrawn or revision changed")
        definition = project["definition"]
        human = actor.startswith("human:")
        principal = actor if human else "agent:" + actor.removeprefix("agent:")
        delegates = definition.get("delegates", {}).get("links", [])
        delegated = principal in delegates or (not human and any(
            delegate.startswith("agent:") and _same_agent(tx, delegate[6:], actor)
            for delegate in delegates))
        if actor != definition.get("responsible") and not delegated:
            raise LinkError("project link requires the responsible or a declared delegate")
        if action == "verify":
            if human:
                if approval is not None:
                    raise LinkError("a human link verification is signed, not an approval reference")
            else:
                if signed_decision is not None:
                    # #9747 / #9898 : the signed decision is the storage
                    # owner's gesture; an agent never uses it.
                    raise LinkError("an agent verifies a proposed link with an approval reference; "
                                    "a signed decision is applied by the responsible human from the "
                                    "storage-owner connection")
                allowed = {definition.get("responsible")}
                allowed.update(delegate for delegate in delegates
                               if isinstance(delegate, str) and delegate.startswith("human:"))
                if approval["human"] not in allowed:
                    raise LinkError("the approval reference must name the project's responsible "
                                    "human or a human link delegate")
        if not human and (type(binding_id) is not int or binding_id <= 0):
            raise LinkError("project link requires an active L41 session binding")
        if store.version(tx, project_id) != expected_version:
            raise LinkError("project links changed since the last read")
        if action == "attach" and milestone is not None:
            known = {item["id"] for item in lifecycle.read(tx, project_id)["milestones"]}
            if milestone not in known:
                raise LinkError("unknown project milestone %s" % milestone)
        targets = store.target(tx, target_kind, target_id)
        if not targets or (action == "attach" and not targets[0]["present"]):
            raise LinkError("target unavailable")
        canon = targets[0]["canon"]
        attached = store.attached_canons(tx, project_id, relation, lot_id, package_id)
        reattach = False
        prior_milestone = None
        if action == "attach":
            if canon in attached:
                prior = store.latest_state(tx, project_id, relation, lot_id, package_id, canon)
                if prior is None or prior["revision"] == expected_revision:
                    raise LinkError("link already attached")
                if reason is None:
                    raise LinkError("re-attaching a link to a new revision requires a reason")
                if not human and prior["verification"] == "verified":
                    raise LinkError("agent cannot re-attach a verified link")
                if milestone is not None and milestone != prior.get("milestone"):
                    raise LinkError("a re-attachment keeps the link's milestone")
                reattach = True
                prior_milestone = prior.get("milestone")
            elif reason is not None:
                raise LinkError("a reason only accompanies a reattachment to a new revision")
        if action == "attach" and target_kind == "package" and targets[0]["canon_ambiguous"]:
            # The package's NULL canon means its declaring host's default.
            # With known but diverging defaults, recording NULL would make the
            # attachment invisible wherever the default resolves to a canon.
            # With no recorded default id anywhere, NULL is the shared value.
            raise LinkError("default canon unresolved for WorkPackage %s: recorded hosts "
                            "disagree; synchronise this host's default canon before attaching"
                            % package_id)
        if action in ("detach", "verify"):
            canon = open_canon(canon, attached)
        if action in ("verify", "detach"):
            previous_state = store.latest_state(tx, project_id, relation, lot_id, package_id, canon)
            if action == "verify" and (not previous_state or previous_state["action"] != "attach"
                                       or previous_state["verification"] != "proposed"):
                raise LinkError("link is not awaiting verification")
            if (action == "verify" and previous_state
                    and previous_state["revision"] != expected_revision):
                raise LinkError("project revision changed since the proposal; "
                                "re-attach with a reason before verifying")
            if action == "verify" and human:
                try:
                    roadmap_signed.check(tx, signed_decision,
                                         roadmap_signed.link_scope(project_id, previous_state))
                except roadmap_signed.SignedDecisionError as exc:
                    raise LinkError(str(exc)) from exc
            if action == "detach" and not human and previous_state and previous_state["verification"] == "verified":
                raise LinkError("agent cannot detach a verified link")
        effective_milestone = None
        if action == "attach":
            effective_milestone = prior_milestone if reattach else milestone
        elif action == "verify" and previous_state:
            effective_milestone = previous_state.get("milestone")
        # #9898 : only the agent's approval path journals a delegated event.
        event_delegated = action == "verify" and not human
        return store.append(tx, project_id, expected_version + 1, request_id, expected_revision,
                            action, relation, lot_id, package_id, canon, actor,
                            "verified" if human or action == "verify" else "proposed", binding_id,
                            signed_decision, effective_milestone,
                            approval=approval if event_delegated else None,
                            delegated=event_delegated, reason=reason)


def _path(row):
    is_package = row["package_id"] is not None
    return {"target_kind": "package" if is_package else "lot",
            "target_id": row["package_id"] if is_package else row["direct_id"],
            "relation": row["relation"], "packages": row["path"],
            "verification": row["verification"], "milestone": row.get("milestone"),
            "attached_revision": row.get("attached_revision"),
            "scope_gap": list(row.get("scope_gap") or [])}


def _definition_at(db, project_id, revision, cache):
    key = (project_id, revision)
    if key not in cache:
        rows = db.query(
            "SELECT definition FROM roadmap_project_revisions"
            " WHERE project_id=%s AND revision=%s ORDER BY ordinal DESC LIMIT 1",
            (project_id, revision))
        cache[key] = rows[0]["definition"] if rows else None
    return cache[key]


def _contract_gap(attached, current):
    """Contract fields differing between two definitions.

    An unavailable attached revision is doubt: every contract field is listed,
    so a validation is refused until the link is re-attached under a reason.
    """
    if attached is None:
        return list(CONTRACT_FIELDS)
    return [field for field in CONTRACT_FIELDS
            if attached.get(field) != current.get(field)]


def _annotate_scope(db, rows):
    """Attach each row's contract gap between its attachment revision and now."""
    ids = sorted({row["project_id"] for row in rows
                  if row.get("project_id") is not None})
    current = {}
    if ids:
        for row in db.query(
                "SELECT id, revision, definition FROM roadmap_projects"
                " WHERE id = ANY(%s::text[])", (ids,)):
            current[row["id"]] = row
    cache = {}
    for row in rows:
        row["scope_gap"] = []
        project = current.get(row.get("project_id"))
        attached = row.get("attached_revision")
        if (attached is not None and project is not None
                and attached != project["revision"]):
            row["scope_gap"] = _contract_gap(
                _definition_at(db, row["project_id"], attached, cache),
                project["definition"])
    return rows


def blocking_scope_gaps(db, project_id, current_revision, current_definition):
    """Open attachments whose contract changed since the revision they quote."""
    cache = {}
    gaps = []
    for row in store.open_attachments(db, project_id):
        if row["revision"] == current_revision:
            continue
        fields = _contract_gap(
            _definition_at(db, project_id, row["revision"], cache),
            current_definition)
        if fields:
            is_package = row["package_id"] is not None
            gaps.append({"target_kind": "package" if is_package else "lot",
                         "target_id": row["package_id"] if is_package else row["lot_id"],
                         "relation": row["relation"],
                         "attached_revision": row["revision"],
                         "scope_gap": fields})
    return gaps


def project_work(db, project_id):
    """List a lot once in each role it holds, preserving every attachment path.

    A lot can contribute to the project and also be an explicit prerequisite.
    Detaching one relation leaves the other in place.
    """
    rows = _annotate_scope(db, store.work_rows(db, [project_id], active_only=False))
    if not rows:
        raise LinkError("project unavailable")
    groups = {"contribution": {}, "prerequisite": {}}
    links = []
    for row in rows:
        if row["relation"] is None:
            continue
        path = _path(row)
        if not path["packages"]:
            link = {key: path[key] for key in ("target_kind", "target_id", "relation", "verification",
                                               "milestone", "attached_revision", "scope_gap")}
            if row["package_kind"]:
                link["package_kind"] = row["package_kind"]
            links.append(link)
        lot = row["lot_id"]
        if lot is not None:
            lots = groups[row["relation"]]
            item = lots.setdefault(lot, {"id": lot, "title": row["title"], "state": row["state"],
                                         "paths": [], "milestones": [],
                                         "attached_revisions": [], "scope_gap": []})
            item["paths"].append(path)
            if path["milestone"] is not None and path["milestone"] not in item["milestones"]:
                item["milestones"].append(path["milestone"])
            if (path["attached_revision"] is not None
                    and path["attached_revision"] not in item["attached_revisions"]):
                item["attached_revisions"].append(path["attached_revision"])
            for field in path["scope_gap"]:
                if field not in item["scope_gap"]:
                    item["scope_gap"].append(field)
    for role in ("contribution", "prerequisite"):
        for item in groups[role].values():
            milestones = item["milestones"]
            item["milestone"] = milestones[0] if len(milestones) == 1 else None
            revisions = item["attached_revisions"]
            item["attached_revision"] = revisions[0] if len(revisions) == 1 else None
            item["scope_gap"] = [field for field in CONTRACT_FIELDS
                                 if field in item["scope_gap"]]
    return {"link_version": rows[0]["version"], "links": links,
            "lots": list(groups["contribution"].values()),
            "prerequisites": list(groups["prerequisite"].values())}


def affected_projects(db, lot_id, *, project_ids=None):
    """Read the active projects and explicit/derived paths affected by a visible lot."""
    rows = _annotate_scope(db, store.work_rows(db, project_ids, active_only=True,
                                               lot_id=_lot_id(lot_id)))
    projects = {}
    for row in rows:
        project = projects.setdefault(row["project_id"], {"project_id": row["project_id"],
                                                          "relations": [], "paths": [],
                                                          "attached_revisions": [],
                                                          "scope_gap": []})
        if row["relation"] not in project["relations"]:
            project["relations"].append(row["relation"])
        path = _path(row)
        project["paths"].append(path)
        if (path["attached_revision"] is not None
                and path["attached_revision"] not in project["attached_revisions"]):
            project["attached_revisions"].append(path["attached_revision"])
        for field in path["scope_gap"]:
            if field not in project["scope_gap"]:
                project["scope_gap"].append(field)
    for project in projects.values():
        project["scope_gap"] = [field for field in CONTRACT_FIELDS
                                if field in project["scope_gap"]]
    return list(projects.values())


def portfolio_work(db, project_ids):
    """Execution identities for counts across the selected projects, separated by role."""
    rows = store.work_rows(db, project_ids, active_only=True)
    ids = {"contribution": set(), "prerequisite": set()}
    for row in rows:
        if row["lot_id"] is not None:
            ids[row["relation"]].add(row["lot_id"])
    return {"lots": sorted(ids["contribution"]), "prerequisites": sorted(ids["prerequisite"])}


def link_history(db, project_id):
    """Ordered accepted changes with the canon revision, bound actor and UTC instant."""
    return store.history(db, project_id)
