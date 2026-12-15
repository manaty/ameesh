# SPDX-License-Identifier: AGPL-3.0-only
"""#9833: ordered N-step routes and closure on external evidence."""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import threading
import time
import unittest
from unittest import mock

from . import support
from .support import PgTestCase
from ameesh import db as db_mod, decisions, plan_github, registry, storage, work
from ameesh import validation_deadlines as vd


def ts(value):
    return dt.datetime.fromisoformat(value).timestamp()


class RouteTest(PgTestCase):
    def setUp(self):
        super().setUp()
        registry.upsert(self.db, "requester", harness="codex", host=self.cfg.host,
                        chantier="acme")
        self.db.execute("UPDATE agent_registry SET responsible = 'human:owner'"
                        " WHERE name = 'requester'")
        self.cfg = dataclasses.replace(self.cfg, project_planning={"acme": {"validations": {
            "owner": "human:owner", "owner_timezone": "UTC",
            "domains": {"ready": [
                {"human": "human:tpm", "timezone": "UTC"},
                {"human": "human:po", "timezone": "UTC", "after": "4h"},
                {"human": "human:owner", "timezone": "UTC", "after": "1d"},
            ]}}}})
        self.lot = work.add(self.db, title="Route fixture", assignee="requester", app="acme")
        work.move(self.db, self.lot["id"], "build")
        self.now = ts("2026-10-29T09:00:00+00:00")

    def ask(self, **kwargs):
        return decisions.ask(self.cfg, self.db, requester="requester",
                             lot=str(self.lot["id"]), question="Accept the specification?",
                             options=["a=Accept", "b=Revise"], domain="ready",
                             now=self.now, **kwargs)

    def test_three_step_route_has_one_deadline_per_step(self):
        view = self.ask(due_ts=self.now + 60)
        self.assertEqual(view["validation"]["steps"], 3)
        due1 = self.now + 60
        self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 61),
                         [{"id": view["id"], "status": "escalated"}])
        current = decisions.get(self.db, view["id"], self.now + 62)
        self.assertEqual(current["owner"], "human:po")
        self.assertEqual(current["due_ts"], due1 + 4 * 3600)
        self.assertEqual(current["validation"]["step"], 1)
        self.assertEqual(vd.sweep(self.cfg, self.db, now=due1 + 4 * 3600 - 1), [])
        self.assertEqual(vd.sweep(self.cfg, self.db, now=due1 + 4 * 3600),
                         [{"id": view["id"], "status": "escalated"}])
        current = decisions.get(self.db, view["id"], due1 + 4 * 3600 + 1)
        self.assertEqual(current["owner"], "human:owner")
        self.assertEqual(current["due_ts"], due1 + 4 * 3600 + 86400)
        self.assertEqual(current["validation"]["step"], 2)
        self.assertEqual(vd.sweep(self.cfg, self.db, now=due1 + 4 * 3600 + 86400 + 1), [])
        tpm = [r["kind"] for r in
               storage.of(self.db).decisions.validation_history(person="human:tpm")]
        po = [r["kind"] for r in
              storage.of(self.db).decisions.validation_history(person="human:po")]
        owner = [r["kind"] for r in
                 storage.of(self.db).decisions.validation_history(person="human:owner")]
        self.assertEqual(tpm, ["requested", "missed"])
        self.assertEqual(po, ["requested", "missed"])
        self.assertEqual(owner, ["requested"])

    def test_route_never_skips_a_step_even_when_very_late(self):
        view = self.ask(due_ts=self.now + 60)
        late = self.now + 10 * 86400
        self.assertEqual(vd.sweep(self.cfg, self.db, now=late),
                         [{"id": view["id"], "status": "escalated"}])
        self.assertEqual(decisions.get(self.db, view["id"], late)["owner"], "human:po")
        self.assertEqual(vd.sweep(self.cfg, self.db, now=late),
                         [{"id": view["id"], "status": "escalated"}])
        self.assertEqual(decisions.get(self.db, view["id"], late)["owner"], "human:owner")
        self.assertEqual(vd.sweep(self.cfg, self.db, now=late), [])
        steps = [r["facts"].get("step") for r in
                 storage.of(self.db).decisions.validation_history(person="human:tpm")]
        self.assertEqual(steps, [None, 0])

    def test_answer_at_a_step_cancels_the_following_steps(self):
        view = self.ask(due_ts=self.now + 60)
        vd.sweep(self.cfg, self.db, now=self.now + 61)
        decisions.answer(self.cfg, self.db, view["id"], "a", human="human:po",
                         channel="cli", now=self.now + 62)
        self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10 * 86400), [])
        self.assertEqual(
            storage.of(self.db).decisions.validation_history(person="human:owner"), [])
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["by"], "human:po")

    def test_late_answer_before_the_sweep_still_records_the_miss(self):
        view = self.ask(due_ts=self.now + 60)
        decisions.answer(self.cfg, self.db, view["id"], "a", human="human:tpm",
                         channel="cli", now=self.now + 61)
        events = storage.of(self.db).decisions.validation_history(person="human:tpm")
        self.assertEqual([e["kind"] for e in events],
                         ["requested", "missed", "late_response"])
        self.assertEqual(events[1]["facts"]["answered_late_by"], "human:tpm")
        self.assertEqual(events[1]["facts"]["step"], 0)

    def test_invalid_route_is_refused_before_any_request(self):
        self.cfg.project_planning["acme"]["validations"]["domains"]["ready"] = [
            {"human": "human:tpm", "timezone": "UTC"},
            {"human": "human:po", "timezone": "UTC", "after": "soon"},
        ]
        with self.assertRaises(decisions.DecisionError):
            self.ask(due_ts=self.now + 60)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])
        self.cfg.project_planning["acme"]["validations"]["domains"]["ready"] = [
            {"human": "human:tpm", "timezone": "UTC", "after": "1d"},
        ]
        with self.assertRaises(decisions.DecisionError):
            self.ask(due_ts=self.now + 60)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])


class ExternalEvidenceTest(PgTestCase):
    def setUp(self):
        super().setUp()
        registry.upsert(self.db, "requester", harness="codex", host=self.cfg.host,
                        chantier="acme")
        self.db.execute("UPDATE agent_registry SET responsible = 'human:owner'"
                        " WHERE name = 'requester'")
        self.cfg = dataclasses.replace(self.cfg, project_planning={"acme": {"validations": {
            "owner": "human:owner", "owner_timezone": "UTC",
            "external_evidence": {
                "enabled": True,
                "repos": ["acme/web"],
                "shared_logins": ["shared-agent"],
                "domains": {"ready": {
                    "labels": ["ready", "approved"],
                    "markers": ["Approved"],
                    "identities": {"gh-tpm": "human:tpm",
                                   "gh-owner": "human:owner"},
                }},
            },
            "domains": {"ready": [{"human": "human:tpm", "timezone": "UTC"}]}}}})
        self.lot = work.add(self.db, title="Evidence fixture", assignee="requester",
                            app="acme", issue_ref="acme/web#42")
        work.move(self.db, self.lot["id"], "build")
        self.now = time.time()
        # Evidence must be created after the request (DB-stamped `created_ts`).
        self.evidence_ts = None
        self.spec = {"connector": "github", "kind": "label", "repo": "acme/web",
                     "issue": 42, "label": "ready", "option": "a"}

    def ask(self, *, external=None, domain="ready", **kwargs):
        view = decisions.ask(self.cfg, self.db, requester="requester",
                             lot=str(self.lot["id"]), question="Is the change ready?",
                             options=["a=Approve", "b=Revise"], domain=domain,
                             now=self.now, external=external, **kwargs)
        self.evidence_ts = int(float(view["created_ts"])) + 2
        return view

    @staticmethod
    def _iso(when):
        return dt.datetime.fromtimestamp(float(when), dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def label_payload(*labels):
        return {"html_url": "https://github.com/acme/web/issues/42",
                "labels": [{"name": name} for name in labels]}

    def label_event(self, login, label="ready", event="labeled", ident=1,
                    created_at=None):
        return {"id": ident, "event": event, "actor": {"login": login},
                "label": {"name": label},
                "created_at": (self._iso(self.evidence_ts)
                               if created_at is None else created_at)}

    def comment(self, login, body,
                url="https://github.com/acme/web/issues/42#issuecomment-9",
                created_at=None, updated_at=None):
        data = {"user": {"login": login}, "body": body, "html_url": url}
        if created_at is not None or self.evidence_ts is not None:
            data["created_at"] = (self._iso(self.evidence_ts)
                                  if created_at is None else created_at)
        if updated_at is not None:
            data["updated_at"] = updated_at
        return data

    def github(self, *, labels=("ready",), events=(), comments=()):
        def read(cfg, path):
            if "/events" in path:
                return list(events)
            if "/comments" in path:
                return list(comments)
            return self.label_payload(*labels)
        return mock.patch("ameesh.github_cli.read_path", side_effect=read)

    def test_label_by_a_configured_validator_closes_once_with_its_evidence(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        self.assertIsNone(registry.get(self.db, "gh-tpm"))
        with self.github(labels=("Ready",),
                         events=[self.label_event("gh-tpm")]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10),
                             [{"id": view["id"], "status": "external"}])
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 20), [])
        current = decisions.get(self.db, view["id"], self.now + 20)
        self.assertEqual(current["state"], "answered")
        self.assertEqual(current["answer"]["channel"], "external")
        self.assertEqual(current["answer"]["option"], "a")
        self.assertEqual(current["answer"]["by"],
                         "external:github:label:gh-tpm")
        self.assertEqual(current["answer"]["evidence"]["human"], "human:tpm")
        self.assertEqual(current["answer"]["evidence"]["url"],
                         "https://github.com/acme/web/issues/42")
        self.assertEqual(current["answer"]["evidence"]["predicate_sha256"],
                         vd.external_digest(self.spec))
        events = storage.of(self.db).decisions.validation_history(
            person="external:github:label:gh-tpm")
        self.assertEqual([e["kind"] for e in events].count("external_closed"), 1)
        self.assertIsNotNone(storage.of(self.db).decisions.reply_for(
            view["id"], sender="ameesh"))

    def test_label_applied_by_an_unconfigured_actor_does_not_close(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        with self.github(events=[self.label_event("gh-random")]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        events = storage.of(self.db).decisions.validation_history(
            person="external:github")
        self.assertEqual([e["kind"] for e in events], ["external_checked"])
        self.assertEqual(events[0]["facts"]["result"], "false")

    def test_label_must_be_admitted_by_the_project(self):
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=dict(self.spec, label="not-admitted"),
                     due_ts=self.now + 3600)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

    def test_requester_cannot_name_the_evidence_author(self):
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "author": "gh-tpm", "marker": "Approved",
                "option": "a"}
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=spec, due_ts=self.now + 3600)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

    def test_comment_by_an_unconfigured_login_does_not_close(self):
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "marker": "Approved", "option": "a"}
        view = self.ask(external=spec, due_ts=self.now + 3600)
        with self.github(comments=[self.comment("gh-random", "Approved")]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

    def test_false_predicate_changes_nothing_and_is_journaled(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        with self.github(labels=()):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        events = storage.of(self.db).decisions.validation_history(
            person="external:github")
        self.assertEqual([e["kind"] for e in events], ["external_checked"])
        self.assertEqual(events[0]["facts"]["result"], "false")

    def test_unavailable_predicate_is_factual_and_does_not_close(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        with mock.patch("ameesh.github_cli.read_path",
                        side_effect=plan_github.GithubRateLimited(
                            "/repos/acme/web/issues/42")):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        events = storage.of(self.db).decisions.validation_history(
            person="external:github")
        self.assertEqual(events[0]["facts"]["result"], "unavailable:rate-limited")
        self.assertNotIn("token", json.dumps(events))

    def test_approval_comment_closes_with_the_comment_url(self):
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "marker": "Approved", "option": "a"}
        view = self.ask(external=spec, due_ts=self.now + 3600)
        comments = [self.comment("gh-tpm", "Looks good\nApproved\n")]
        with self.github(comments=comments):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10),
                             [{"id": view["id"], "status": "external"}])
        current = decisions.get(self.db, view["id"])
        self.assertEqual(current["answer"]["evidence"]["url"],
                         "https://github.com/acme/web/issues/42#issuecomment-9")
        self.assertEqual(current["answer"]["by"], "external:github:gh-tpm")
        self.assertEqual(current["answer"]["evidence"]["human"], "human:tpm")

    def test_approval_comment_after_the_first_five_pages_is_found(self):
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "marker": "Approved", "option": "a"}
        view = self.ask(external=spec, due_ts=self.now + 3600)

        def read(cfg, path):
            if "/comments" in path:
                page = int(path.rsplit("page=", 1)[1])
                if page <= 5:
                    return [self.comment("gh-random", "Not approved")
                            for _ in range(100)]
                if page == 6:
                    return [self.comment("gh-tpm", "Approved")]
                return []
            return self.label_payload()

        with mock.patch("ameesh.github_cli.read_path", side_effect=read):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10),
                             [{"id": view["id"], "status": "external"}])
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["by"],
                         "external:github:gh-tpm")

    def test_old_label_event_cannot_close_a_new_request(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        old = self._iso(float(view["created_ts"]) - 3600)
        with self.github(labels=("ready",),
                         events=[self.label_event("gh-tpm", created_at=old)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        events = storage.of(self.db).decisions.validation_history(
            person="external:github")
        self.assertEqual([e["kind"] for e in events], ["external_checked"])
        self.assertEqual(events[0]["facts"]["result"], "false")

    def test_old_approval_comment_cannot_close_a_new_request(self):
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "marker": "Approved", "option": "a"}
        view = self.ask(external=spec, due_ts=self.now + 3600)
        old = self._iso(float(view["created_ts"]) - 3600)
        with self.github(comments=[self.comment("gh-tpm", "Approved",
                                                created_at=old)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

    def test_editing_an_old_comment_does_not_make_it_new_evidence(self):
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "marker": "Approved", "option": "a"}
        view = self.ask(external=spec, due_ts=self.now + 3600)
        old = self._iso(float(view["created_ts"]) - 3600)
        with self.github(comments=[self.comment(
                "gh-tpm", "Approved", created_at=old,
                updated_at=self._iso(self.evidence_ts))]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

    def test_label_event_without_a_readable_timestamp_is_not_evidence(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        with self.github(labels=("ready",),
                         events=[self.label_event("gh-tpm",
                                                  created_at="not-a-date")]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

    def test_comment_marker_must_be_admitted_by_the_project(self):
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "marker": "LGTM", "option": "a"}
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=spec, due_ts=self.now + 3600)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

    def test_external_predicate_must_match_the_work_items_issue(self):
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=dict(self.spec, issue=7), due_ts=self.now + 3600)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

    def test_external_predicate_requires_a_work_item_issue(self):
        self.lot = work.add(self.db, title="No issue fixture", assignee="requester",
                            app="acme")
        work.move(self.db, self.lot["id"], "build")
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=self.spec, due_ts=self.now + 3600)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

    def two_step_route(self):
        self.cfg.project_planning["acme"]["validations"]["domains"]["ready"] = [
            {"human": "human:tpm", "timezone": "UTC"},
            {"human": "human:po", "timezone": "UTC", "after": "1h"},
        ]
        self.cfg.project_planning["acme"]["validations"]["external_evidence"][
            "domains"]["ready"]["identities"]["gh-po"] = "human:po"

    def test_comment_before_its_author_was_solicited_does_not_close(self):
        self.two_step_route()
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "marker": "Approved", "option": "a"}
        view = self.ask(external=spec, due_ts=self.now + 60)
        early = self._iso(float(view["created_ts"]) + 2)
        with self.github(comments=[self.comment("gh-po", "Approved",
                                                created_at=early)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        with self.github(comments=[self.comment("gh-po", "Approved",
                                                created_at=early)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 61),
                             [{"id": view["id"], "status": "escalated"}])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        late = self._iso(self.now + 120)
        with self.github(comments=[self.comment("gh-po", "Approved",
                                                created_at=late)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 130),
                             [{"id": view["id"], "status": "external"}])
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["by"],
                         "external:github:gh-po")

    def test_label_before_its_author_was_solicited_does_not_close(self):
        self.two_step_route()
        view = self.ask(external=self.spec, due_ts=self.now + 60)
        early = self._iso(float(view["created_ts"]) + 2)
        with self.github(labels=("ready",),
                         events=[self.label_event("gh-po", created_at=early)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        with self.github(labels=("ready",),
                         events=[self.label_event("gh-po", created_at=early)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 61),
                             [{"id": view["id"], "status": "escalated"}])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        late = self._iso(self.now + 120)
        with self.github(labels=("ready",),
                         events=[self.label_event("gh-po", created_at=late)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 130),
                             [{"id": view["id"], "status": "external"}])
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["by"],
                         "external:github:label:gh-po")

    def test_shared_or_agent_login_is_refused_by_config(self):
        domains = self.cfg.project_planning["acme"]["validations"]["external_evidence"]
        domains["domains"]["ready"]["identities"]["shared-agent"] = "human:tpm"
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=self.spec, due_ts=self.now + 3600)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

    def test_external_evidence_is_refused_when_disabled_or_signed(self):
        self.cfg.project_planning["acme"]["validations"].pop("external_evidence")
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=self.spec, due_ts=self.now + 3600)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])
        self.cfg.project_planning["acme"]["validations"]["external_evidence"] = {
            "enabled": True,
            "shared_logins": [],
            "domains": {"ready": {
                "labels": ["ready"],
                "identities": {"gh-tpm": "human:tpm", "gh-owner": "human:owner"}}}}
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=self.spec, due_ts=self.now + 3600, needs_signature=True)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

    def test_external_requires_a_configured_domain_route(self):
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=self.spec, due_ts=self.now + 3600, domain="other")
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

    def test_only_a_solicited_human_can_close_after_escalation(self):
        view = self.ask(external=self.spec, due_ts=self.now + 60)
        early = self._iso(self.now + 2)
        with self.github(events=[self.label_event("gh-owner",
                                                  created_at=early)]):
            # The owner is configured but only reaches the route at escalation;
            # a label applied before that point proves nothing.
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 61),
                             [{"id": view["id"], "status": "escalated"}])
        self.assertEqual(decisions.get(self.db, view["id"], self.now + 62)["state"],
                         "pending")
        late = self._iso(self.now + 63)
        with self.github(events=[self.label_event("gh-owner",
                                                  created_at=late)]):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 70),
                             [{"id": view["id"], "status": "external"}])
        self.assertEqual(decisions.get(self.db, view["id"], self.now + 71)["state"],
                         "answered")

    def test_human_race_closes_once_and_opens_a_typed_followup(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)

        def human_wins(cfg, spec, **kwargs):
            connection = db_mod.connect(self.cfg)
            try:
                decisions.answer(self.cfg, connection, view["id"], "b",
                                 human="human:tpm", channel="cli", now=self.now + 5)
            finally:
                connection.close()
            return vd._evidence_result(
                true=True, url="https://github.com/acme/web/issues/42",
                actor="external:github:label:gh-tpm", human="human:tpm",
                detail="label `ready`", payload_digest="a" * 64)

        with mock.patch.object(vd, "evaluate_external", side_effect=human_wins):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        current = decisions.get(self.db, view["id"], self.now + 10)
        self.assertEqual(current["answer"]["by"], "human:tpm")
        self.assertEqual(current["answer"]["option"], "b")
        followup = storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(self.spec))
        self.assertIsNotNone(followup)
        self.assertEqual(decisions.get(self.db, followup)["state"], "pending")
        self.assertIn("Conflicting late external evidence",
                      decisions.get(self.db, followup)["question"])

    def test_agreeing_late_evidence_is_journaled_without_a_followup(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)

        def human_wins(cfg, spec, **kwargs):
            connection = db_mod.connect(self.cfg)
            try:
                decisions.answer(self.cfg, connection, view["id"], "a",
                                 human="human:tpm", channel="cli", now=self.now + 5)
            finally:
                connection.close()
            return vd._evidence_result(
                true=True, url="https://github.com/acme/web/issues/42",
                actor="external:github:label:gh-tpm", human="human:tpm",
                detail="label `ready`", payload_digest="a" * 64)

        with mock.patch.object(vd, "evaluate_external", side_effect=human_wins):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["option"], "a")
        self.assertIsNone(storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(self.spec)))
        kinds = [e["kind"] for e in storage.of(self.db).decisions.validation_history(
            person="external:github:label:gh-tpm")]
        self.assertIn("external_agree", kinds)

    def test_late_contradictory_evidence_opens_a_followup_after_human_close(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        decisions.answer(self.cfg, self.db, view["id"], "b", human="human:tpm",
                         channel="cli", now=self.now + 5)
        with self.github(events=[self.label_event("gh-tpm")]):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["option"], "b")
        followup = storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(self.spec))
        self.assertIsNotNone(followup)
        probe = [e for e in storage.of(self.db).decisions.validation_history(
            person="external:github:label:gh-tpm") if e["kind"] == "external_probe"]
        self.assertEqual(len(probe), 1)

    def test_contradictory_evidence_after_thirty_days_still_opens_a_followup(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        decisions.answer(self.cfg, self.db, view["id"], "b", human="human:tpm",
                         channel="cli", now=self.now + 5)
        later = self.now + 31 * 86400
        with self.github(events=[self.label_event("gh-tpm")]):
            vd.sweep(self.cfg, self.db, now=later)
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["option"], "b")
        followup = storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(self.spec))
        self.assertIsNotNone(followup)
        self.assertIn("Conflicting late external evidence",
                      decisions.get(self.db, followup)["question"])

    def test_two_hosts_cannot_close_twice(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        barrier = threading.Barrier(2)
        results, errors = [], []

        def read(cfg, path, **_kw):
            if "/events" in path:
                return [self.label_event("gh-tpm")]
            return self.label_payload("ready")

        def run():
            connection = db_mod.connect(self.cfg)
            try:
                barrier.wait(10)
                results.extend(vd.sweep(self.cfg, connection, now=self.now + 10))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
            finally:
                connection.close()

        # Le patch est global au module : posé une seule fois dans le thread
        # principal, il est retiré après le join borné des deux threads, au lieu
        # de s'entrelacer dans chaque thread et de fuiter (test_l860).
        with mock.patch("ameesh.github_cli.read_path", side_effect=read):
            threads = [threading.Thread(target=run, daemon=True) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sum(1 for result in results if result["status"] == "external"), 1)
        current = decisions.get(self.db, view["id"], self.now + 10)
        self.assertEqual(current["state"], "answered")
        closed = [e for e in storage.of(self.db).decisions.validation_history(
            person="external:github:label:gh-tpm") if e["kind"] == "external_closed"]
        self.assertEqual(len(closed), 1)

    def test_withdrawn_request_is_not_probed_for_late_evidence(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        decisions.withdraw(self.cfg, self.db, view["id"], requester="requester",
                           now=self.now + 5)
        with self.github(events=[self.label_event("gh-tpm")]):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "withdrawn")
        self.assertIsNone(storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(self.spec)))
        probes = [e for e in storage.of(self.db).decisions.validation_history(
            person="external:github:label:gh-tpm") if e["kind"] == "external_probe"]
        self.assertEqual(probes, [])

    def test_predicate_refuses_credentials_and_unknown_values(self):
        bad = dict(self.spec, token="ghp_secret")
        with self.assertRaises(decisions.DecisionError) as caught:
            self.ask(external=bad, due_ts=self.now + 3600)
        self.assertNotIn("ghp_secret", str(caught.exception))
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=dict(self.spec, option="z"), due_ts=self.now + 3600)
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=dict(self.spec, repo="../../etc/passwd"),
                     due_ts=self.now + 3600)

    def test_trace_carries_the_proof_but_no_secret(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        body = storage.of(self.db).decisions.get(view["id"])["body"]
        self.assertIn("label `ready`", body)
        self.assertNotIn("token", body.lower())
        self.assertNotIn("ghp_", body)
        public = json.dumps(decisions.get(self.db, view["id"]))
        self.assertIn("\"label\": \"ready\"", public)
        self.assertNotIn("token", public.lower())
        self.assertNotIn("ghp_", public)
        with self.github(events=[self.label_event("gh-tpm")]):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        events = json.dumps(storage.of(self.db).decisions.validation_history(
            person="external:github:label:gh-tpm"))
        self.assertNotIn("token", events.lower())
        self.assertNotIn("ghp_", events)
        self.assertIn("https://github.com/acme/web/issues/42", events)


if __name__ == "__main__":
    unittest.main()
