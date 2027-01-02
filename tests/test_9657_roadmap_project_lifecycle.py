# SPDX-License-Identifier: AGPL-3.0-only
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from ameesh import agent_rename, registry, work
from ameesh import roadmap_project_lifecycle as lifecycle
from tests.support import PgTestCase


class ProjectLifecycleTest(PgTestCase):
    owner = "human:jo"
    source = {"kind": "decision", "ref": "record-19", "revision": "2"}
    proof = {"kind": "evidence", "ref": "field-report"}
    rev = "canonical-12"

    def setUp(self):
        super().setUp()
        ident = self._testMethodName
        self.project = "test/" + ident
        self.db.execute(
            "INSERT INTO roadmap_projects (id,canon,local_id,revision,definition,active) "
            """VALUES (%s,'test',%s,%s,'{"responsible":"human:jo","acceptance_criterion":"offline submission"}',true)""",
            (self.project, ident, self.rev))

    def apply(self, operation, data=None, *, actor=None, **kwargs):
        version = self.view()["version"]
        options = dict(actor=actor or self.owner, source=self.source, decision_id="d%d" % version,
                       revision=self.rev, expected_version=version)
        return lifecycle.apply(self.db, self.project, operation=operation, data=data or {},
                               **dict(options, **kwargs))

    def view(self):
        return lifecycle.read(self.db, self.project)

    def milestone(self):
        self.apply("milestone", {"id": "rollout", "title": "Field acceptance", "kind": "acceptance",
                                 "scope": "first sites"})

    def test_proposal_target_forecast_and_precision(self):
        self.milestone()
        unknown = {"precision": "unknown"}
        self.apply("propose-target", {"milestone": "rollout", "date": unknown}, actor="agent:planner")
        self.assertIsNone(self.view()["milestones"][0]["forecast"])
        self.apply("accept-target", {"milestone": "rollout", "proposal": "d1"})
        with self.assertRaisesRegex(lifecycle.LifecycleError, "already accepted"):
            self.apply("accept-target", {"milestone": "rollout", "date": unknown})
        self.assertEqual(self.view()["version"], 3)
        for period in ({"precision": "month", "value": "2027-01"},
                       {"precision": "window", "start": "2027-01-05", "end": "2027-01-22"},
                       {"precision": "day", "value": "2027-01-15"}):
            old = self.view()["milestones"][0]["forecast"]
            event = self.apply("revise-forecast", {"milestone": "rollout", "date": period},
                               reason="new evidence")
            self.assertEqual(event["before"]["milestone"]["forecast"], old)
            self.assertEqual(event["after"]["milestone"]["forecast"], period)
            self.assertEqual(event["source"], self.source)
            self.assertEqual(self.view()["milestones"][0]["initial_target"], unknown)
        self.assertIsNone(self.view()["delivery_milestone"])

    def test_invalid_inputs_are_atomic(self):
        self.milestone()
        for period in ({"precision": "window", "start": "2026-05-01", "end": "2026-04-03"},
                       {"precision": "unknown", "value": "2026-12-01"},
                       {"precision": "day", "value": "2026-02-29"},
                       {"precision": "month", "value": "2026-W06"}):
            with self.subTest(period=period), self.assertRaises(lifecycle.LifecycleError):
                self.apply("accept-target", {"milestone": "rollout", "date": period})
        with self.assertRaises(lifecycle.LifecycleError):
            self.apply("designate", {"next_milestone": "unknown"})
        with self.assertRaises(lifecycle.LifecycleError):
            self.apply("observe", {"milestone": "rollout", "date": "2026-12-12"})
        self.assertEqual(self.view()["version"], 1)

    def test_distribution_observation_acceptance_and_regression(self):
        self.milestone()
        self.apply("designate", {"next_milestone": "rollout", "delivery_milestone": "rollout"})
        self.apply("engage")
        target = {"product": "field", "version": "1.0.9"}
        self.apply("target-version", target)
        self.apply("distribute", dict(target, platform="mobile", date="2026-12-03", proof=self.proof),
                   actor="agent:distribution")
        self.apply("observe", {"milestone": "rollout", "date": "2026-12-04", "proof": self.proof,
                               "outcome": "failed"}, actor="agent:tester")
        view = self.view()
        self.assertEqual((view["state"], view["last_verified"]), ("engaged", "2026-12-04"))
        self.assertEqual(view["milestones"][0]["actual"]["outcome"], "failed")
        self.assertEqual(view["versions"]["accepted"], [])
        delivered = {"product": "field", "version": "1.0.10", "date": "2026-12-06", "proof": self.proof}
        with self.assertRaisesRegex(lifecycle.LifecycleError, "responsible"):
            self.apply("deliver", delivered, actor="human:someone")
        with self.assertRaises(lifecycle.LifecycleError):
            self.apply("deliver", {key: value for key, value in delivered.items() if key != "proof"})
        self.assertEqual(self.view(), view)
        receipt = self.apply("deliver", delivered)
        self.assertEqual(receipt["revision"], self.rev)
        self.assertEqual(receipt["after"]["delivery"]["criterion"], "offline submission")
        self.assertEqual(self.view()["milestones"][0]["actual"]["proof"], self.proof)
        self.assertEqual(self.view()["state"], "delivered")
        with self.assertRaises(lifecycle.LifecycleError):
            self.apply("reopen")
        self.apply("reopen", reason="regression")
        view = self.view()
        self.assertEqual(view["state"], "engaged")
        self.assertEqual(view["history"][-2], receipt)
        self.assertEqual([view["versions"][role][0]["version"]
                          for role in ("targeted", "distributed", "accepted")],
                         ["1.0.9", "1.0.9", "1.0.10"])

    def test_suspend_resume_and_abandon(self):
        for operation in ("resume", "suspend", "reopen"):
            with self.assertRaises(lifecycle.LifecycleError):
                self.apply(operation)
        self.apply("engage")
        self.apply("suspend", reason="field test unavailable")
        self.apply("resume", reason="field test available")
        self.apply("suspend", reason="field test unavailable")
        with self.assertRaises(lifecycle.LifecycleError):
            self.apply("abandon")
        self.apply("abandon", reason="contract cancelled")
        self.assertEqual(self.view()["state"], "abandoned")
        with self.assertRaises(lifecycle.LifecycleError):
            self.apply("resume", reason="field test available")

    def test_exact_replay_and_changed_canon(self):
        receipt = self.apply("engage")
        self.assertEqual(self.apply("engage", expected_version=0, decision_id="d0"), receipt)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "already used"):
            self.apply("engage", expected_version=0, decision_id="d0", reason="different")
        self.db.execute("UPDATE roadmap_projects SET revision='canonical-13' WHERE id=%s", (self.project,))
        with self.assertRaisesRegex(lifecycle.LifecycleError, "canonical revision"):
            self.apply("suspend", reason="field test unavailable")
        self.assertEqual(self.apply("engage", expected_version=0, decision_id="d0"), receipt)
        self.assertEqual(self.view()["history"], [receipt])

    def test_two_decisions_from_the_same_snapshot(self):
        start = threading.Barrier(2)

        def decide(index):
            connection = self.connect()
            try:
                start.wait(timeout=10)
                return lifecycle.apply(connection, self.project, actor=self.owner, revision=self.rev,
                                       expected_version=0, decision_id="race%d" % index, operation="engage",
                                       data={}, source=self.source)["version"]
            except lifecycle.LifecycleError as exc:
                return str(exc)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(decide, (1, 2)))
        self.assertCountEqual(results, [1, "project decisions changed, read the project again"])
        self.assertEqual(len(self.view()["history"]), 1)

    def test_observation_writer_and_append_only_history(self):
        from ameesh import db as db_mod
        role = db_mod.quote_ident(self.schema + "_observer")
        schema = db_mod.quote_ident(self.schema)
        self.milestone()
        self.apply("engage")
        # A transaction-local role and grants are rolled back together.
        with self.assertRaisesRegex(db_mod.DbError, "storage owner"):
            with self.db.transaction() as tx:
                tx.execute("CREATE ROLE %s NOLOGIN" % role)
                tx.execute("GRANT USAGE ON SCHEMA %s TO %s" % (schema, role))
                tx.execute("GRANT SELECT, UPDATE(id) ON roadmap_projects TO %s" % role)
                tx.execute("GRANT SELECT, INSERT ON roadmap_project_events TO %s" % role)
                # #11801 : la validation d'un jalon lit les liens ouverts et
                # l'historique des définitions pour l'écart de périmètre.
                tx.execute("GRANT SELECT ON roadmap_project_link_events,"
                           " roadmap_project_revisions TO %s" % role)
                tx.execute("SET LOCAL ROLE %s" % role)
                options = dict(source=self.source, revision=self.rev)
                day = {"date": "2026-12-10", "proof": self.proof}
                event = lifecycle.apply(tx, self.project, decision_id="observation", operation="observe",
                                        expected_version=2, actor="agent:observer",
                                        data=dict(day, milestone="rollout"), **options)
                self.assertEqual(event["after"]["observation"], day)
                lifecycle.apply(tx, self.project, decision_id="delivery", operation="deliver",
                                expected_version=3, actor=self.owner, data=day, **options)
        self.assertEqual(self.view()["version"], 2)
        with self.assertRaisesRegex(db_mod.DbError, "append-only"):
            self.db.execute("UPDATE roadmap_project_events SET version=version WHERE project_id=%s",
                            (self.project,))
        self.assertEqual(self.view()["state"], "engaged")

    def test_project_can_be_abandoned_before_engagement(self):
        self.apply("abandon", reason="beneficiary withdrew")
        self.assertEqual(self.view()["state"], "abandoned")

    # -- #9655 : the replay follows `ameesh agent rename` -------------------

    def register(self, *names):
        for name in names:
            registry.upsert(self.db, name, host=self.cfg.host, harness="codex")
        spellings = "{%s}" % ",".join(names + ("p9657-beta",))
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = ANY(%s::text[])"
                        " OR aliases && %s::text[]", (spellings, spellings))

    def test_observation_replay_after_agent_rename_returns_the_original_receipt(self):
        self.register("p9657-alpha", "p9657-gamma")
        self.milestone()
        documents = [
            ("observe", {"milestone": "rollout", "date": "2026-12-04", "proof": self.proof}),
            ("distribute", {"product": "field", "version": "1.0.9", "platform": "mobile",
                            "date": "2026-12-03", "proof": self.proof}),
            ("propose-target", {"milestone": "rollout",
                                "date": {"precision": "month", "value": "2027-01"}}),
        ]
        receipts = [(operation, data, self.apply(operation, data, actor="p9657-alpha"))
                    for operation, data in documents]
        with mock.patch.object(work, "corrector", return_value="human:owner"):
            agent_rename.rename(self.cfg, self.db, "p9657-alpha", "p9657-beta", reason="test #9655")
        for operation, data, receipt in receipts:
            version = receipt["version"] - 1
            with self.subTest(operation=operation):
                self.assertEqual(receipt["actor"], "p9657-alpha")
                for actor in ("p9657-beta", "p9657-alpha"):
                    self.assertEqual(self.apply(operation, data, actor=actor, expected_version=version,
                                                decision_id="d%d" % version), receipt)
                with self.assertRaisesRegex(lifecycle.LifecycleError, "already used"):
                    self.apply(operation, data, actor="p9657-gamma", expected_version=version,
                               decision_id="d%d" % version)
        self.assertEqual(self.view()["version"], 4)
