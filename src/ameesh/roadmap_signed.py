# SPDX-License-Identifier: AGPL-3.0-only
"""Owner-signed decisions that verify a roadmap link or make a delegated date effective (#9747).

The answered option of an `ameesh decide` decision signed by an owner key must
name, in its label, the scope clause of the exact content it approves:

    roadmap-verify:<project>#<proposal version>@<sha256>
    roadmap-date:<project>#<event version>@<sha256>

The content strings below are recomputed by the SQL guards of migration 0635
from the inserted row; both sides must stay byte-identical. Python checks the
Ed25519 proof and supersession (the database cannot); SQL checks the answer,
the consumed owner approval and the clause, and records the signer.
"""
from __future__ import annotations

import hashlib

from . import decisions

DECISION_OPTION_HINT = "the answered option's label must contain the clause %s"


class SignedDecisionError(ValueError):
    """The cited decision does not authorize this exact change."""


def _scope(kind, project_id, version, content):
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return "roadmap-%s:%s#%d@%s" % (kind, project_id, int(version), digest)


def link_content(project_id, proposal):
    """The proposal being verified: its version, revision, author, target and canon."""
    lot = proposal.get("lot_id")
    content = "|".join((
        "ameesh-roadmap-verify/1", project_id, str(int(proposal["version"])), proposal["revision"],
        proposal["relation"], "package" if lot is None else "lot",
        str(lot) if lot is not None else proposal["package_id"],
        proposal.get("package_canon") or "", proposal["actor"]))
    # #9802: a phase attachment is part of what the owner verifies. Proposals
    # written before the column existed keep their original clause byte for byte.
    if proposal.get("milestone"):
        content += "|" + proposal["milestone"]
    return content


def link_scope(project_id, proposal):
    return _scope("verify", project_id, proposal["version"], link_content(project_id, proposal))


def date_content(project_id, version, decision):
    data = decision.get("data") or {}
    date = data.get("date") if isinstance(data.get("date"), dict) else {}
    return "|".join(str(part) for part in (
        "ameesh-roadmap-date/1", project_id, int(version), decision.get("revision") or "",
        decision["actor"], decision["operation"], data.get("milestone") or "",
        data.get("proposal") or "", date.get("precision") or "", date.get("value") or "",
        date.get("start") or "", date.get("end") or ""))


def date_scope(project_id, version, decision):
    return _scope("date", project_id, version, date_content(project_id, version, decision))


def check(db, decision_id, scope):
    """Return the decision ID once its signed, current answer approves exactly `scope`."""
    if type(decision_id) is not int or decision_id <= 0:
        raise SignedDecisionError("a signed owner decision ID is required; " + DECISION_OPTION_HINT % scope)
    view = decisions.get(db, decision_id)
    if view is None:
        raise SignedDecisionError("decision #%d not found" % decision_id)
    answer = view.get("answer") or {}
    if view.get("state") != "answered" or not view.get("needs_signature"):
        raise SignedDecisionError("decision #%d is not an answered signed decision" % decision_id)
    labels = [str(o.get("label") or "") for o in view.get("options") or ()
              if isinstance(o, dict) and o.get("key") == answer.get("option")]
    if len(labels) != 1 or scope not in labels[0].split():
        raise SignedDecisionError("decision #%d does not approve this change: %s"
                                  % (decision_id, DECISION_OPTION_HINT % scope))
    try:
        decisions.require_current(db, view)
    except decisions.DecisionError as exc:
        raise SignedDecisionError("decision #%d: %s" % (decision_id, exc)) from exc
    ok, why = decisions.verify_proof(db, view)
    if not ok:
        raise SignedDecisionError("decision #%d: answer without a valid owner proof: %s"
                                  % (decision_id, why))
    return decision_id
