# SPDX-License-Identifier: AGPL-3.0-only
"""#10925 : déclaration renumérotée rattachée au lot porteur d'une décision signée.

Cas Nexlink release/11ex : le train a renuméroté 851-853 (lots 10538/10541)
et 857-858 (lot 10535) ; les décisions owner signées #262861 (851, lot 10905),
#262862 (852+853, lot 10906) et #263287 (857/858, lot 10920) portent sur ces
migrations. La déclaration renumérotée peut :
- changer `lot` vers le lot porteur de la décision signée qui couvre la même
  migration (même SQL, même checksum après renumérotation déterministe), la
  décision étant vérifiée par `signed_decision(decision, lot, option)` ;
- recevoir les champs trigger `rejects_previous_writes` et
  `previous_writes_justification` absents de la déclaration gelée.
Tout autre changement de cœur reste refusé, et sans décision valide le
changement de lot est refusé. Un changement de SQL/checksum, une décision qui
ne couvre pas le lot ou l'option, ou un champ gelé modifié refusent aussi.
"""
from __future__ import annotations

import os
import tempfile
import unittest

from ameesh import staging_migrations as sm

from .test_10710_train_declarations import (
    POLICY, _commit_tree, _declaration, _member, _policy, _train_commit,
    _write_tree)
from .test_l160b_radar import _git

SUP = "supabase/migrations"
ROLLBACK = "supabase/rollback"


class RenumberedCarrierDecisionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.repo = os.path.join(self.temp.name, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.name", "test")
        _git(self.repo, "config", "user.email", "test@localhost")
        self.base_files = {"README.md": "base\n"}
        self.base = self.commit(self.base_files, [], "base")

    def commit(self, files, parents, message="fixture"):
        return _commit_tree(self.repo, _write_tree(self.repo, files), parents,
                            message)

    def inventory(self, sha, paths, verifier):
        return sm.inventory(sm.GitTree(self.repo, sha), paths,
                            signed_decision=verifier)

    def test_851_comment_renumbered_declaration_follows_signed_decision_lot(self):
        old_sql = "-- 852 — alertes du mesh par organisation\nDROP TABLE public.legacy_alert_keys;\n"
        new_sql = "-- 851 — alertes du mesh par organisation\nDROP TABLE public.legacy_alert_keys;\n"
        old_path, new_path = (SUP + "/852_mesh_org_alert_keys.sql",
                              SUP + "/851_mesh_org_alert_keys.sql")
        old_restore, new_restore = (ROLLBACK + "/852_restore.sql",
                                    ROLLBACK + "/851_restore.sql")
        frozen_entry = _declaration(old_sql, 10538, old_restore)
        member_files = dict(self.base_files, **{
            old_path: old_sql,
            old_restore: "-- restore 852\n",
            POLICY: _policy({old_path: frozen_entry}),
        })
        frozen = self.commit(member_files, [self.base], "member 10538")
        train_files = dict(self.base_files, **{
            new_path: new_sql,
            new_restore: "-- restore 851\n",
            POLICY: _policy({
                new_path: _declaration(new_sql, 10538, new_restore)}),
        })
        train = _train_commit(
            self.repo, _write_tree(self.repo, train_files), self.base,
            [_member(10538, frozen)], [(10538, 852, 851)],
            [(old_path, new_path, 10538), (old_restore, new_restore, 10538)])

        def head_with(declaration, sql=new_sql):
            files = dict(self.base_files, **{
                new_path: sql,
                new_restore: "-- restore 851\n",
                POLICY: _policy({new_path: declaration}),
            })
            return self.commit(files, [train], "declaration 10905")

        approved = (262861, 10905, "a")
        calls = []

        def verifier(identifier, lot, option):
            calls.append((identifier, lot, option))
            return (identifier, lot, option) == approved

        valid = dict(_declaration(new_sql, 10905, new_restore),
                     decision=262861, approval_option="a")
        report = self.inventory(head_with(valid), [new_path], verifier)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(report["files"][0]["renumbered_from"], old_path)
        self.assertIn(approved, calls)
        self.assertTrue(all(call == approved for call in calls))

        # Sans décision : le changement de lot vers 10905 est refusé.
        calls.clear()
        no_decision = _declaration(new_sql, 10905, new_restore)
        refused = self.inventory(head_with(no_decision), [new_path], verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("signed owner decision", refused["files"][0]["reason"])
        self.assertEqual(calls, [])

        # Décision qui ne couvre pas ce lot (autre migration/checksum) : refus.
        calls.clear()
        other_decision = dict(_declaration(new_sql, 10905, new_restore),
                              decision=42, approval_option="a")
        refused = self.inventory(head_with(other_decision), [new_path], verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("not authorized by signed owner decision 42",
                      refused["files"][0]["reason"])
        self.assertIn((42, 10905, "a"), calls)

        # Option non signée : la décision ne couvre pas l'option déclarée.
        wrong_option = dict(valid, approval_option="b")
        refused = self.inventory(head_with(wrong_option), [new_path], verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("not authorized by signed owner decision 262861",
                      refused["files"][0]["reason"])

        # Décision valide mais SQL/checksum étranger à la migration gelée.
        changed = "-- 851 — autre migration\nDROP TABLE public.other;\n"
        refused = self.inventory(
            head_with(dict(_declaration(changed, 10905, new_restore),
                           decision=262861, approval_option="a"), sql=changed),
            [new_path], verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("renumbered SQL differs from the carrier lot's frozen declaration",
                      refused["files"][0]["reason"])

        # Tout autre changement de cœur (restore choisi hors renumérotation)
        # reste refusé.
        tampered = dict(valid, restore=ROLLBACK + "/999_restore.sql")
        refused = self.inventory(head_with(tampered), [new_path], verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("frozen declaration", refused["files"][0]["reason"])

        # Une décision valide sur le nouveau lot mais gardée avec l'ancien lot
        # ne satisfait pas la décision du lot porteur.
        old_lot = dict(_declaration(new_sql, 10538, new_restore),
                       decision=262861, approval_option="a")
        refused = self.inventory(head_with(old_lot), [new_path], verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("signed owner agreement attached to carrier lot required",
                      refused["files"][0]["reason"])

    def test_852_853_share_signed_decision_and_add_trigger_fields(self):
        old_sql_852 = ("-- 862 — webhooks sortants\n"
                       "CREATE TRIGGER guard BEFORE UPDATE ON public.t "
                       "FOR EACH ROW EXECUTE FUNCTION public.f();\n"
                       "ALTER TABLE public.t ENABLE ROW LEVEL SECURITY;\n")
        new_sql_852 = old_sql_852.replace("862", "852")
        old_sql_853 = ("-- 863 — fournisseurs\n"
                       "ALTER TABLE public.channel_webhooks DROP CONSTRAINT "
                       "IF EXISTS channel_webhooks_provider_shape;\n")
        new_sql_853 = old_sql_853.replace("863", "853")
        old_852, new_852 = (SUP + "/862_channel_outgoing_webhooks.sql",
                            SUP + "/852_channel_outgoing_webhooks.sql")
        old_853, new_853 = (SUP + "/863_channel_webhook_providers.sql",
                            SUP + "/853_channel_webhook_providers.sql")
        old_r852, new_r852 = (ROLLBACK + "/862_restore.sql",
                              ROLLBACK + "/852_restore.sql")
        old_r853, new_r853 = (ROLLBACK + "/863_restore.sql",
                              ROLLBACK + "/853_restore.sql")
        member_files = dict(self.base_files, **{
            old_852: old_sql_852,
            old_853: old_sql_853,
            old_r852: "-- restore 862\n",
            old_r853: "-- restore 863\n",
            POLICY: _policy({
                old_852: _declaration(old_sql_852, 10541, old_r852),
                old_853: _declaration(old_sql_853, 10541, old_r853),
            }),
        })
        frozen = self.commit(member_files, [self.base], "member 10541")
        train_files = dict(self.base_files, **{
            new_852: new_sql_852,
            new_853: new_sql_853,
            new_r852: "-- restore 852\n",
            new_r853: "-- restore 853\n",
            POLICY: _policy({
                new_852: _declaration(new_sql_852, 10541, new_r852),
                new_853: _declaration(new_sql_853, 10541, new_r853),
            }),
        })
        train = _train_commit(
            self.repo, _write_tree(self.repo, train_files), self.base,
            [_member(10541, frozen)],
            [(10541, 862, 852), (10541, 863, 853)],
            [(old_852, new_852, 10541), (old_853, new_853, 10541),
             (old_r852, new_r852, 10541), (old_r853, new_r853, 10541)])

        def head_with(declarations):
            files = dict(self.base_files, **{
                new_852: new_sql_852,
                new_853: new_sql_853,
                new_r852: "-- restore 852\n",
                new_r853: "-- restore 853\n",
                POLICY: _policy(declarations),
            })
            return self.commit(files, [train], "declarations 10906")

        approved = (262862, 10906, "a")
        calls = []

        def verifier(identifier, lot, option):
            calls.append((identifier, lot, option))
            return (identifier, lot, option) == approved

        valid_852 = dict(_declaration(new_sql_852, 10906, new_r852),
                         decision=262862, approval_option="a",
                         rejects_previous_writes=True,
                         previous_writes_justification=(
                             "Le trigger refuse de déplacer un webhook vers un "
                             "autre canal."))
        valid_853 = dict(_declaration(new_sql_853, 10906, new_r853),
                         decision=262862, approval_option="a")
        report = self.inventory(head_with({new_852: valid_852, new_853: valid_853}),
                                [new_852, new_853], verifier)
        self.assertTrue(report["allowed"], report)
        by_path = {row["path"]: row for row in report["files"]}
        self.assertEqual(by_path[new_852]["renumbered_from"], old_852)
        self.assertEqual(by_path[new_853]["renumbered_from"], old_853)
        self.assertIn(approved, calls)
        self.assertTrue(all(call == approved for call in calls))

        # Sans décision, les deux changements de lot sont refusés.
        calls.clear()
        no_decision_852 = dict(_declaration(new_sql_852, 10906, new_r852),
                               rejects_previous_writes=True,
                               previous_writes_justification="justification")
        no_decision_853 = _declaration(new_sql_853, 10906, new_r853)
        refused = self.inventory(
            head_with({new_852: no_decision_852, new_853: no_decision_853}),
            [new_852, new_853], verifier)
        self.assertFalse(refused["allowed"])
        for row in refused["files"]:
            self.assertIn("signed owner decision", row["reason"])
        self.assertEqual(calls, [])

        # Une décision sur une autre migration (lot 10906 non couvert par
        # #262861) est refusée pour 853, tandis que 852 reste accepté.
        other_lot_decision = dict(valid_853, decision=262861)
        refused = self.inventory(
            head_with({new_852: valid_852, new_853: other_lot_decision}),
            [new_852, new_853], verifier)
        by_path = {row["path"]: row for row in refused["files"]}
        self.assertTrue(by_path[new_852]["allowed"], refused)
        self.assertFalse(by_path[new_853]["allowed"])
        self.assertIn("not authorized by signed owner decision 262861",
                      by_path[new_853]["reason"])

        # Les champs trigger de 852 restent requis même avec la décision.
        missing_trigger = dict(_declaration(new_sql_852, 10906, new_r852),
                               decision=262862, approval_option="a")
        refused = self.inventory(
            head_with({new_852: missing_trigger, new_853: valid_853}),
            [new_852, new_853], verifier)
        by_path = {row["path"]: row for row in refused["files"]}
        self.assertFalse(by_path[new_852]["allowed"])
        self.assertIn("rejects_previous_writes",
                      by_path[new_852]["reason"])

    def test_directory_857_858_and_unchanged_859(self):
        sql_857 = (
            "CREATE OR REPLACE FUNCTION public.google_directory_set_role(p_account uuid)\n"
            "RETURNS text LANGUAGE plpgsql SECURITY DEFINER AS $$\n"
            "BEGIN RETURN 'ok'; END $$;\n"
            "REVOKE ALL ON FUNCTION public.google_directory_set_role(uuid)\n"
            "  FROM PUBLIC, anon, authenticated;\n"
            "GRANT EXECUTE ON FUNCTION public.google_directory_set_role(uuid)\n"
            "  TO service_role;\n")
        sql_858 = (
            "CREATE FUNCTION public.google_directory_invalidate_role_request()\n"
            "RETURNS trigger LANGUAGE plpgsql AS $$\n"
            "BEGIN NEW.directory_pending_role := NULL; RETURN NEW; END $$;\n"
            "CREATE TRIGGER google_directory_invalidate_role_request\n"
            "BEFORE UPDATE OF role_kind ON public.page_members\n"
            "FOR EACH ROW EXECUTE FUNCTION public.google_directory_invalidate_role_request();\n"
            "CREATE OR REPLACE FUNCTION public.google_directory_set_role(p_account uuid)\n"
            "RETURNS text LANGUAGE plpgsql SECURITY DEFINER AS $$\n"
            "BEGIN RETURN 'new'; END $$;\n"
            "REVOKE ALL ON FUNCTION public.google_directory_set_role(uuid)\n"
            "  FROM PUBLIC, anon, authenticated;\n"
            "GRANT EXECUTE ON FUNCTION public.google_directory_set_role(uuid)\n"
            "  TO service_role;\n")
        old_sql_859 = "-- 868 guard\nALTER TABLE public.legacy DROP CONSTRAINT legacy_guard;\n"
        new_sql_859 = "-- 859 guard\nALTER TABLE public.legacy DROP CONSTRAINT legacy_guard;\n"
        old_857, new_857 = (SUP + "/860_google_directory_role_requests.sql",
                            SUP + "/857_google_directory_role_requests.sql")
        old_858, new_858 = (SUP + "/866_google_directory_role_invalidation.sql",
                            SUP + "/858_google_directory_role_invalidation.sql")
        old_859, new_859 = (SUP + "/868_google_directory_replica_guard.sql",
                            SUP + "/859_google_directory_replica_guard.sql")
        old_r857, new_r857 = (ROLLBACK + "/860_restore.sql",
                              ROLLBACK + "/857_restore.sql")
        old_r858, new_r858 = (ROLLBACK + "/866_restore.sql",
                              ROLLBACK + "/858_restore.sql")
        old_r859, new_r859 = (ROLLBACK + "/868_restore.sql",
                              ROLLBACK + "/859_restore.sql")
        member_files = dict(self.base_files, **{
            old_857: sql_857, old_858: sql_858, old_859: old_sql_859,
            old_r857: "-- restore 860\n", old_r858: "-- restore 866\n",
            old_r859: "-- restore 868\n",
            POLICY: _policy({
                old_857: _declaration(sql_857, 10535, old_r857),
                old_858: _declaration(sql_858, 10535, old_r858),
                old_859: _declaration(old_sql_859, 10535, old_r859),
            }),
        })
        frozen = self.commit(member_files, [self.base], "member 10535")
        train_files = dict(self.base_files, **{
            new_857: sql_857, new_858: sql_858, new_859: new_sql_859,
            new_r857: "-- restore 857\n", new_r858: "-- restore 858\n",
            new_r859: "-- restore 859\n",
            POLICY: _policy({
                new_857: _declaration(sql_857, 10535, new_r857),
                new_858: _declaration(sql_858, 10535, new_r858),
                new_859: _declaration(new_sql_859, 10535, new_r859),
            }),
        })
        train = _train_commit(
            self.repo, _write_tree(self.repo, train_files), self.base,
            [_member(10535, frozen)],
            [(10535, 860, 857), (10535, 866, 858), (10535, 868, 859)],
            [(old_857, new_857, 10535), (old_858, new_858, 10535),
             (old_859, new_859, 10535), (old_r857, new_r857, 10535),
             (old_r858, new_r858, 10535), (old_r859, new_r859, 10535)])

        def head_with(declarations):
            files = dict(self.base_files, **{
                new_857: sql_857, new_858: sql_858, new_859: new_sql_859,
                new_r857: "-- restore 857\n", new_r858: "-- restore 858\n",
                new_r859: "-- restore 859\n",
                POLICY: _policy(declarations),
            })
            return self.commit(files, [train], "declarations 10920")

        approved = (263287, 10920, "a")
        calls = []

        def verifier(identifier, lot, option):
            calls.append((identifier, lot, option))
            return (identifier, lot, option) == approved

        valid_857 = dict(_declaration(sql_857, 10920, new_r857),
                         decision=263287, approval_option="a")
        valid_858 = dict(_declaration(sql_858, 10920, new_r858),
                         decision=263287, approval_option="a",
                         rejects_previous_writes=False,
                         previous_writes_justification=(
                             "Le trigger efface une proposition en attente sans "
                             "refuser l'écriture."))
        unchanged_859 = _declaration(new_sql_859, 10535, new_r859)
        report = self.inventory(
            head_with({new_857: valid_857, new_858: valid_858,
                       new_859: unchanged_859}),
            [new_857, new_858, new_859], verifier)
        self.assertTrue(report["allowed"], report)
        by_path = {row["path"]: row for row in report["files"]}
        self.assertEqual(by_path[new_858]["renumbered_from"], old_858)
        self.assertEqual(by_path[new_859]["renumbered_from"], old_859)
        self.assertIn(approved, calls)
        self.assertTrue(all(call == approved for call in calls))

        # Sans décision, les lots porteurs 10920 de 857 et 858 sont refusés.
        calls.clear()
        refused = self.inventory(
            head_with({
                new_857: _declaration(sql_857, 10920, new_r857),
                new_858: dict(_declaration(sql_858, 10920, new_r858),
                              rejects_previous_writes=False,
                              previous_writes_justification="justification"),
                new_859: unchanged_859,
            }), [new_857, new_858, new_859], verifier)
        by_path = {row["path"]: row for row in refused["files"]}
        self.assertFalse(by_path[new_857]["allowed"])
        self.assertFalse(by_path[new_858]["allowed"])
        self.assertIn("signed owner decision", by_path[new_857]["reason"])
        self.assertIn("signed owner decision", by_path[new_858]["reason"])
        self.assertTrue(by_path[new_859]["allowed"])
        self.assertEqual(calls, [])

        # Décision sur une autre migration (857) : 857 refusée, 858 acceptée.
        refused = self.inventory(
            head_with({
                new_857: dict(valid_857, decision=262861),
                new_858: valid_858,
                new_859: unchanged_859,
            }), [new_857, new_858, new_859], verifier)
        by_path = {row["path"]: row for row in refused["files"]}
        self.assertFalse(by_path[new_857]["allowed"])
        self.assertIn("not authorized by signed owner decision 262861",
                      by_path[new_857]["reason"])
        self.assertTrue(by_path[new_858]["allowed"])

        # Les champs trigger de 858 restent requis, même avec la décision.
        refused = self.inventory(
            head_with({
                new_857: valid_857,
                new_858: dict(_declaration(sql_858, 10920, new_r858),
                              decision=263287, approval_option="a"),
                new_859: unchanged_859,
            }), [new_857, new_858, new_859], verifier)
        by_path = {row["path"]: row for row in refused["files"]}
        self.assertFalse(by_path[new_858]["allowed"])
        self.assertIn("rejects_previous_writes", by_path[new_858]["reason"])

    def test_existing_trigger_fields_stay_fixed_on_renumbered_declaration(self):
        old_sql = ("-- 900 guard\nCREATE TRIGGER guard BEFORE UPDATE ON public.t "
                   "FOR EACH ROW EXECUTE FUNCTION public.f();\n")
        new_sql = old_sql.replace("900", "899")
        old_path, new_path = (SUP + "/900_guard.sql", SUP + "/899_guard.sql")
        old_restore, new_restore = (ROLLBACK + "/900_restore.sql",
                                    ROLLBACK + "/899_restore.sql")
        frozen_decl = dict(_declaration(old_sql, 1, old_restore),
                           rejects_previous_writes=False,
                           previous_writes_justification="gelée")
        member_files = dict(self.base_files, **{
            old_path: old_sql, old_restore: "-- restore 900\n",
            POLICY: _policy({old_path: frozen_decl}),
        })
        frozen = self.commit(member_files, [self.base], "member 1")
        train_decl = dict(_declaration(new_sql, 1, new_restore),
                          rejects_previous_writes=False,
                          previous_writes_justification="gelée")
        train_files = dict(self.base_files, **{
            new_path: new_sql, new_restore: "-- restore 899\n",
            POLICY: _policy({new_path: train_decl}),
        })
        train = _train_commit(
            self.repo, _write_tree(self.repo, train_files), self.base,
            [_member(1, frozen)], [(1, 900, 899)],
            [(old_path, new_path, 1), (old_restore, new_restore, 1)])

        def head_with(declaration):
            files = dict(self.base_files, **{
                new_path: new_sql, new_restore: "-- restore 899\n",
                POLICY: _policy({new_path: declaration}),
            })
            return self.commit(files, [train], "declaration")

        def verifier(*args):
            return True

        report = self.inventory(head_with(train_decl), [new_path], verifier)
        self.assertTrue(report["allowed"], report)
        changed = dict(train_decl, previous_writes_justification="modifiée")
        refused = self.inventory(head_with(changed), [new_path], verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("frozen declaration", refused["files"][0]["reason"])
        flipped = dict(train_decl, rejects_previous_writes=True,
                       decision=42, approval_option="a")
        refused = self.inventory(head_with(flipped), [new_path], verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("frozen declaration", refused["files"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
