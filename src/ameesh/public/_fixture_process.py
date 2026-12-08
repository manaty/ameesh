# SPDX-License-Identifier: AGPL-3.0-only
"""A Process lot prepared at a given stage by the public fixture (#10058, manaty/ameesh#7299).

Private implementation of :meth:`ameesh.public.fixture.Fixture.process_lot`.
The lot is created and pinned by the documented public sequence, run as the
installed executables: ``ameesh work add`` then ``ameesh module <name> adopt``
(the first pin, ``work.adopt_workflow``: no approval, no revision transfer).
That sequence reaches the card's ``initial`` stage only.

A module test often needs the lot further along the card, at a stage whose
real predecessors require proofs (freezes, reviews, deliveries) the test does
not own.  For a non-initial stage, and only on the fixture's disposable
database, this module then moves the pinned lot to that stage and to the core
the stage projects, and journals one line saying so — the precedent of the
agent states ``canon_stale``/``spend_ambiguous``.  The line is not a registry
receipt (no ``command_id``, no evidence): it moves the journal's optimistic
version like any write, so the next real command expects it.  The SQL stays
here, inside the core package; the consumer writes no core table.

What is never done here: no verifier is installed or replaced, no revision is
transferred (``transfer_revision`` still needs the exact approval), and a stage
whose core releases the lot (``merged``, ``promoted``, ``delivered``,
``closed``) is refused — those carry side effects (milestones, migration
reservation, wake of dependants) that only a real transition writes.
"""
from __future__ import annotations

import dataclasses
import json

from .. import canon as canon_mod
from .. import config as config_mod
from .. import pipeline_cli, process_registry, registry, work
from .. import work_lifecycle as lifecycle
from ._fixture_states import StateNotReached

#: schema of the report :meth:`Fixture.process_lot` returns
REPORT_SCHEMA = "ameesh-fixture-process-lot/1"
#: journal note prefix of the fixture-only stage write
NOTE_PREFIX = "fixture: stage prepared"


def prepare(fixture, db, module: str, *, project: str, assignee: str,
            lot_type: str, stage, title: str) -> dict:
    """Create, pin and (for a non-initial stage) place one lot; return the report.

    Everything that can be refused from the card or the registry is refused
    before the first write, so a refusal leaves no lot behind.
    """
    agent = registry.get(db, assignee)
    if agent is None:
        raise StateNotReached(
            "assignee %s is not registered: declare it in the canon and run "
            "`canon sync`, or call agent() first" % assignee)
    if agent.get("status") in ("stopped", "dead"):
        raise StateNotReached("assignee %s is out of service (%s)"
                              % (assignee, agent.get("status")))
    card_ref, spec = _card(fixture, module)
    if lot_type not in tuple(spec.types):
        raise StateNotReached("pipeline-type: type %r is not covered by the card "
                              "(types: %s)" % (lot_type, ", ".join(spec.types)))
    target = spec.initial if stage is None else stage
    core = _stage_core(spec, target)
    lot = _add(fixture, project=project, assignee=assignee, lot_type=lot_type,
               title=title)
    adopted = _cli_json(fixture, "module %s adopt" % module,
                        "module", module, "adopt", str(lot),
                        env={"AGENT_MAIL_NAME": assignee})
    if adopted.get("workflow_ref") != card_ref:
        raise StateNotReached("lot %s was pinned on %r, not on the card %r"
                              % (lot, adopted.get("workflow_ref"), card_ref))
    prepared = target != adopted.get("workflow_stage")
    if prepared:
        _place(db, lot, target, core, assignee)
    report = dataclasses.asdict(process_registry.registry_state(db, lot))
    if report.get("workflow_stage") != target:
        raise StateNotReached("lot %s is at stage %r, not %r"
                              % (lot, report.get("workflow_stage"), target))
    report.update({"schema": REPORT_SCHEMA, "lot": lot, "module": module,
                   "project": project, "assignee": assignee, "type": lot_type,
                   "initial": spec.initial, "prepared": prepared})
    return report


def _card(fixture, module: str):
    """The module's Pipeline card reference and its compiled first revision.

    The same resolution as ``ameesh module <name> adopt``: the configured
    canon's valid Pipeline card of that name, compiled from its git object.
    """
    cfg = config_mod.load(env=fixture.env())
    for loaded in canon_mod.load_configured(cfg):
        for pipeline in getattr(loaded, "pipelines", None) or ():
            if pipeline.name == module and pipeline.valid:
                try:
                    _name, spec, _encoding = pipeline_cli.pipeline_at(
                        pipeline.fiche.ref, cfg=cfg)
                except work.WorkError as exc:
                    raise StateNotReached("the Pipeline card of %s is unreadable: %s"
                                          % (module, exc)) from None
                return pipeline.fiche.ref, spec
    raise StateNotReached("no valid Pipeline card named %s in the fixture canon: "
                          "write it with canon() and run `canon sync`" % module)


def _stage_core(spec, stage: str) -> str:
    """The core ``stage`` projects; a released core is refused."""
    if stage not in tuple(spec.statuses()):
        raise StateNotReached("stage %r is not declared by the card (stages: %s)"
                              % (stage, ", ".join(spec.statuses())))
    core = str(spec.core_of(stage))
    if core in lifecycle.COMPLETED or core in process_registry.RELEASED_CORES:
        raise StateNotReached(
            "stage %s projects the released core %s: reach it with a real "
            "transition from a prepared earlier stage" % (stage, core))
    return core


def _add(fixture, *, project, assignee, lot_type, title) -> int:
    added = _cli_json(fixture, "work add",
                      "work", "add", "--title", title, "--app", project,
                      "--new-project", "--assignee", assignee, "--estimate", "1h",
                      "--type", lot_type, "--json", "--actor", assignee)
    try:
        lot = int(added["lot"]["id"])
    except (KeyError, TypeError, ValueError):
        raise StateNotReached("work add returned no lot: %r" % (added,)) from None
    if added["lot"].get("assignee") != assignee:
        # The core keeps at most one not-started lot per agent (#540): the new
        # lot went to the team queue, and only its assignee may adopt it.
        raise StateNotReached(
            "work add left lot %s unassigned: %s already has a lot not started "
            "(at most one per agent); use another assignee or move that lot on"
            % (lot, assignee))
    return lot


def _cli_json(fixture, label, *args, env=None):
    done = fixture.cli(*args, env=env)
    if done.returncode != 0:
        raise StateNotReached("%s refused (exit %d): %s" % (
            label, done.returncode,
            ((done.stderr or "") + (done.stdout or "")).strip()[-600:]))
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise StateNotReached("%s printed no JSON document: %s"
                              % (label, (done.stdout or "")[-300:])) from None


def _place(db, lot: int, stage: str, core: str, actor: str) -> None:
    """Move the pinned lot to ``stage`` and its core, with one journal line."""
    current = process_registry.registry_state(db, lot)
    note = ("%s: %s (core %s) on %s@%s, no transition or receipt"
            % (NOTE_PREFIX, stage, core, current.workflow_ref, current.workflow_version))
    with db.transaction() as tx:
        rows = tx.query("SELECT workflow_stage FROM work_items"
                        " WHERE id = %s FOR UPDATE", (lot,))
        if not rows or rows[0]["workflow_stage"] != current.workflow_stage:
            raise StateNotReached("lot %s moved while it was prepared" % lot)
        tx.execute(
            "UPDATE work_items SET state = %s, workflow_stage = %s,"
            "       started_at = CASE WHEN %s IN ('build', 'qa')"
            "                         THEN coalesce(started_at, now()) ELSE started_at END,"
            "       updated_at = now()"
            " WHERE id = %s", (core, stage, core, lot))
        tx.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor,"
            "                              workflow_stage, workflow_version)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (lot, core, note, actor, stage, int(current.workflow_version)))
