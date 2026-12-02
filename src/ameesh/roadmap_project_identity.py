# SPDX-License-Identifier: AGPL-3.0-only
"""Resolve a portfolio caller from a bound mesh session or an accepted Member card."""
from __future__ import annotations

import os

from . import canon, canon_sync, decisions, identity, resident_queue, work


def _accepted_canons(cfg, db, canon_id):
    snapshots = [canon.from_config(cfg, entry=entry) for entry in canon.configured(cfg)]
    canon.check_identities(snapshots)
    selected = [s for s in snapshots if canon_id is None or s.id == canon_id]
    if not selected:
        raise ValueError("no configured canon for this portfolio identity")
    for snapshot in selected:
        if (not snapshot.readable or snapshot.untrusted or not snapshot.sources
                or any(f.severity == canon.ERROR or f.code == "member-absent"
                       for f in snapshot.load_findings)):
            raise ValueError("cannot verify a Member against an incomplete canon")
        accepted = canon_sync.last_applied(db, snapshot.state_key)
        root = snapshot.sources[0]
        if (not accepted or accepted["root_member"] != root.member
                or accepted["root_commit"] != root.commit or any(
                    not s.commit or accepted["commits"].get(s.member) != s.commit
                    for s in snapshot.sources)):
            raise ValueError("Member identity requires the synchronized canon revision")
    return selected


def actor(cfg, db, explicit, *, canon_id=None):
    """Return a verified human:<id> or the primary name of the bound agent."""
    try:
        candidate = work.milestone_actor(cfg, db, explicit, what="portfolio decision")
    except work.WorkError as exc:
        raise ValueError(str(exc)) from exc
    if candidate != work.UNKNOWN_ACTOR and not candidate.startswith("human:"):
        bound = identity.require_bound(cfg, db, what="portfolio decision")
        if bound.name != candidate:
            raise ValueError("portfolio actor differs from the bound session")
        return bound.name

    proof = decisions.human_account_proof(cfg, db)
    user, sep, host = proof.rpartition("@")
    if not sep or not user or not host or host == "?" or decisions.agent_session_reason(cfg, db):
        raise ValueError("portfolio operation requires a verified human account or bound agent")
    # local_account() has a getpass fallback for display. For authorization
    # the operating system must actually resolve the UID (never consult $USER).
    try:
        import pwd
        unix_user = pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, OSError) as exc:
        raise ValueError("cannot verify the local Unix account") from exc
    if unix_user != user:
        raise ValueError("portfolio account differs from the local Unix account")

    matches = set()
    unmatched = set()
    for snapshot in _accepted_canons(cfg, db, canon_id):
        for member in snapshot.members:
            name = "human:" + member.title
            verified = resident_queue.verify_human(name, member.local_accounts, user=user, host=host)
            if verified.verified and snapshot.resolve_human(name) == name:
                matches.add(name)
            else:
                unmatched.add(name)
    if len(matches) != 1 or matches & unmatched:
        raise ValueError("local account must resolve to one unambiguous human Member")
    human = matches.pop()
    if explicit and candidate != human:
        raise ValueError("portfolio actor differs from the verified human Member")
    return human
