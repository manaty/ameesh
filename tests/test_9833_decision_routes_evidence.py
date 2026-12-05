# SPDX-License-Identifier: AGPL-3.0-only
"""#9833: ordered N-step routes and closure on external evidence."""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import threading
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
            "external_evidence": True,
            "domains": {"ready": [{"human": "human:tpm", "timezone": "UTC"}]}}}})
        self.lot = work.add(self.db, title="Evidence fixture", assignee="requester",
                            app="acme")
        work.move(self.db, self.lot["id"], "build")
        self.now = ts("2026-10-29T09:00:00+00:00")
        self.spec = {"connector": "github", "kind": "label", "repo": "acme/web",
                     "issue": 42, "label": "ready", "option": "a"}

    def ask(self, *, external=None, **kwargs):
        return decisions.ask(self.cfg, self.db, requester="requester",
                             lot=str(self.lot["id"]), question="Is the change ready?",
                             options=["a=Approve", "b=Revise"], domain="ready",
                             now=self.now, external=external, **kwargs)

    @staticmethod
    def label_payload(*labels):
        return {"html_url": "https://github.com/acme/web/issues/42",
                "labels": list(labels)}

    def test_label_closes_once_with_its_evidence_and_no_enrolled_validator(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        self.assertIsNone(registry.get(self.db, "smichea"))
        with mock.patch("ameesh.github_cli.read_path",
                        return_value=self.label_payload(
                            {"name": "Ready", "id": 7, "url": "https://api/acme/label"})):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10),
                             [{"id": view["id"], "status": "external"}])
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 20), [])
        current = decisions.get(self.db, view["id"], self.now + 20)
        self.assertEqual(current["state"], "answered")
        self.assertEqual(current["answer"]["channel"], "external")
        self.assertEqual(current["answer"]["option"], "a")
        self.assertEqual(current["answer"]["by"], "external:github:label:Ready")
        self.assertEqual(current["answer"]["evidence"]["url"],
                         "https://github.com/acme/web/issues/42")
        self.assertEqual(current["answer"]["evidence"]["predicate_sha256"],
                         vd.external_digest(self.spec))
        events = storage.of(self.db).decisions.validation_history(
            person="external:github:label:Ready")
        self.assertEqual([e["kind"] for e in events].count("external_closed"), 1)
        self.assertIsNotNone(storage.of(self.db).decisions.reply_for(
            view["id"], sender="ameesh"))

    def test_false_predicate_changes_nothing_and_is_journaled(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        with mock.patch("ameesh.github_cli.read_path",
                        return_value=self.label_payload()):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        events = storage.of(self.db).decisions.validation_history(
            person="external:github")
        self.assertEqual([e["kind"] for e in events], ["external_checked"])
        self.assertEqual(events[0]["facts"]["result"], "false")

    def test_unavailable_predicate_is_factual_and_does_not_close(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        with mock.patch("ameesh.github_cli.read_path",
                        side_effect=plan_github.GithubRateLimited("/repos/acme/web/issues/42")):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        events = storage.of(self.db).decisions.validation_history(
            person="external:github")
        self.assertEqual(events[0]["facts"]["result"], "unavailable:rate-limited")
        self.assertNotIn("token", json.dumps(events))

    def test_approval_comment_closes_with_the_comment_url(self):
        spec = {"connector": "github", "kind": "comment", "repo": "acme/web",
                "issue": 42, "author": "smichea", "marker": "Approved", "option": "a"}
        view = self.ask(external=spec, due_ts=self.now + 3600)
        comments = [{"user": {"login": "smichea"}, "body": "Looks good\nApproved\n",
                     "html_url": "https://github.com/acme/web/issues/42#issuecomment-9"}]
        with mock.patch("ameesh.github_cli.read_path", return_value=comments):
            self.assertEqual(vd.sweep(self.cfg, self.db, now=self.now + 10),
                             [{"id": view["id"], "status": "external"}])
        current = decisions.get(self.db, view["id"])
        self.assertEqual(current["answer"]["evidence"]["url"],
                         "https://github.com/acme/web/issues/42#issuecomment-9")
        self.assertEqual(current["answer"]["by"], "external:github:smichea")

    def test_human_race_closes_once_and_opens_a_typed_followup(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)

        def human_wins(cfg, spec):
            connection = db_mod.connect(self.cfg)
            try:
                decisions.answer(self.cfg, connection, view["id"], "b",
                                 human="human:tpm", channel="cli", now=self.now + 5)
            finally:
                connection.close()
            return vd._evidence_result(
                true=True, url="https://github.com/acme/web/issues/42",
                actor="external:github:label:ready", detail="label `ready`",
                payload_digest="a" * 64)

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

    def test_late_contradictory_evidence_opens_a_followup_after_human_close(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        decisions.answer(self.cfg, self.db, view["id"], "b", human="human:tpm",
                         channel="cli", now=self.now + 5)
        with mock.patch("ameesh.github_cli.read_path",
                        return_value=self.label_payload({"name": "ready", "id": 7})):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["option"], "b")
        followup = storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(self.spec))
        self.assertIsNotNone(followup)
        probe = [e for e in storage.of(self.db).decisions.validation_history(
            person="external:github:label:ready") if e["kind"] == "external_probe"]
        self.assertEqual(len(probe), 1)

    def test_agreeing_late_evidence_is_journaled_without_a_followup(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)

        def human_wins(cfg, spec):
            connection = db_mod.connect(self.cfg)
            try:
                decisions.answer(self.cfg, connection, view["id"], "a",
                                 human="human:tpm", channel="cli", now=self.now + 5)
            finally:
                connection.close()
            return vd._evidence_result(
                true=True, url="https://github.com/acme/web/issues/42",
                actor="external:github:label:ready", detail="label `ready`",
                payload_digest="a" * 64)

        with mock.patch.object(vd, "evaluate_external", side_effect=human_wins):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["option"], "a")
        self.assertIsNone(storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(self.spec)))
        kinds = [e["kind"] for e in storage.of(self.db).decisions.validation_history(
            person="external:github:label:ready")]
        self.assertIn("external_agree", kinds)

    def test_withdrawn_request_is_not_probed_for_late_evidence(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        decisions.withdraw(self.cfg, self.db, view["id"], requester="requester",
                           now=self.now + 5)
        with mock.patch("ameesh.github_cli.read_path",
                        return_value=self.label_payload({"name": "ready", "id": 7})):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "withdrawn")
        self.assertIsNone(storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(self.spec)))
        probes = [e for e in storage.of(self.db).decisions.validation_history(
            person="external:github:label:ready") if e["kind"] == "external_probe"]
        self.assertEqual(probes, [])

    def test_two_hosts_cannot_close_twice(self):
        view = self.ask(external=self.spec, due_ts=self.now + 3600)
        barrier = threading.Barrier(2)
        results, errors = [], []

        def run():
            connection = db_mod.connect(self.cfg)
            try:
                barrier.wait(10)
                with mock.patch("ameesh.github_cli.read_path",
                                return_value=self.label_payload({"name": "ready", "id": 7})):
                    results.extend(vd.sweep(self.cfg, connection, now=self.now + 10))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
            finally:
                connection.close()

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
            person="external:github:label:ready") if e["kind"] == "external_closed"]
        self.assertEqual(len(closed), 1)

    def test_external_evidence_is_refused_when_disabled_or_signed(self):
        self.cfg.project_planning["acme"]["validations"].pop("external_evidence")
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=self.spec, due_ts=self.now + 3600)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])
        self.cfg.project_planning["acme"]["validations"]["external_evidence"] = True
        with self.assertRaises(decisions.DecisionError):
            self.ask(external=self.spec, due_ts=self.now + 3600, needs_signature=True)
        self.assertEqual(decisions.pending(self.db, now=self.now), [])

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
        with mock.patch("ameesh.github_cli.read_path",
                        return_value=self.label_payload({"name": "ready", "id": 7})):
            vd.sweep(self.cfg, self.db, now=self.now + 10)
        events = json.dumps(storage.of(self.db).decisions.validation_history(
            person="external:github:label:ready"))
        self.assertNotIn("token", events.lower())
        self.assertNotIn("ghp_", events)
        self.assertIn("https://github.com/acme/web/issues/42", events)


if __name__ == "__main__":
    unittest.main()
