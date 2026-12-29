# SPDX-License-Identifier: AGPL-3.0-only
"""#11408 — signature de programme : déclaration, couverture, catégorie."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock
import unittest

from ameesh import decisions, programme

NOW = 1_800_000_000
OPTIONS = [{"key": "a", "label": "Signer"}, {"key": "b", "label": "Refuser"}]
CFG = SimpleNamespace(project_planning={"acme": {"programme": True}})


def until(hours=24):
    return datetime.fromtimestamp(NOW + hours * 3600, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def question(features="paiement,profil", hours=24, project="acme"):
    return ("Programme T1\nprogramme/1 project=%s programme=t1 features=%s "
            "grant=a until=%s" % (project, features, until(hours)))


class DeclarationTest(unittest.TestCase):
    def test_exact_line_is_parsed(self):
        rule = programme.parse_declaration(question(), OPTIONS)
        self.assertEqual(rule["features"], ("paiement", "profil"))
        self.assertEqual(rule["grant"], ("a",))
        self.assertIsNone(programme.parse_declaration("Une question", OPTIONS))

    def test_inexact_lines_are_refused(self):
        for value in (question() * 2,
                      question().replace("grant=a", "grant=z"),
                      question().replace("grant=a", "grant=a,a"),
                      question(features="paiement,paiement"),
                      question(features="Paiement"),
                      question().replace("until=", "until=2026-13-01T00:00:00Z x=")):
            with self.subTest(value=value), self.assertRaises(programme.ProgrammeError):
                programme.parse_declaration(value, OPTIONS)

    def test_request_validates_project_switch_and_deadline(self):
        self.assertIsNotNone(programme.validate_request(CFG, question(), OPTIONS, "acme", now=NOW))
        off = SimpleNamespace(project_planning={})
        bad = SimpleNamespace(project_planning={"acme": {"programme": "yes"}})
        for cfg, q, project in ((CFG, question(), "other"),
                                (off, question(), "acme"),
                                (bad, question(), "acme"),
                                (CFG, question(hours=-1), "acme")):
            with self.subTest(q=q, project=project), self.assertRaises(programme.ProgrammeError):
                programme.validate_request(cfg, q, OPTIONS, project, now=NOW)
        misplaced = [dict(OPTIONS[0], label=question()), OPTIONS[1]]
        with self.assertRaisesRegex(programme.ProgrammeError, "question only"):
            programme.validate_request(CFG, "Programme", misplaced, "acme", now=NOW)

    def test_project_without_setting_is_unchanged(self):
        self.assertFalse(programme.enabled(SimpleNamespace(project_planning={}), "acme"))
        self.assertFalse(programme.enabled(SimpleNamespace(), "acme"))
        self.assertTrue(programme.enabled(CFG, "acme"))


def view(**kw):
    base = {"id": 9001, "state": "answered", "needs_signature": True, "project": "acme",
            "question": question(), "options": OPTIONS, "answer": {"option": "a"}}
    base.update(kw)
    return base


class SignaturesTest(unittest.TestCase):
    def read(self, v, *, valid=True, current=True, now=NOW):
        effect = None if current else decisions.DecisionError("replaced")
        with mock.patch.object(programme, "_project_rows", return_value=[{}]), \
                mock.patch.object(decisions, "view_of", return_value=v), \
                mock.patch.object(decisions, "verify_proof", return_value=(valid, "")), \
                mock.patch.object(decisions, "require_current", side_effect=effect):
            return programme.signatures(object(), "acme", now=now)

    def test_signed_granted_current_answer_counts(self):
        self.assertEqual(self.read(view())[0]["features"], ["paiement", "profil"])

    def test_every_doubt_is_dropped(self):
        cases = {"unsigned proof": (view(), dict(valid=False)),
                 "replaced": (view(), dict(current=False)),
                 "refused option": (view(answer={"option": "b"}), {}),
                 "pending": (view(state="pending"), {}),
                 "no signature": (view(needs_signature=False), {}),
                 "other project": (view(project="other"), {}),
                 "deadline passed": (view(), dict(now=NOW + 25 * 3600))}
        for name, (v, kw) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.read(v, **kw), [])


class CoverageTest(unittest.TestCase):
    SIGN = {"decision": 9001, "option": "a", "programme": "t1",
            "features": ["paiement"], "until": NOW + 3600}

    def cover(self, item, *, signs=(SIGN,), attached=("paiement",), cfg=CFG):
        with mock.patch.object(programme, "signatures", return_value=list(signs)), \
                mock.patch.object(programme, "_features_of",
                                  side_effect=lambda db, it, p, f: [x for x in f if x in attached]):
            return programme.coverage(cfg, object(), item, now=NOW)

    def test_listed_feature_is_covered(self):
        out = self.cover({"id": 1, "app": "acme"})
        self.assertTrue(out["covered"])
        self.assertEqual((out["feature"], out["decision"]), ("paiement", 9001))

    def test_feature_outside_the_list_is_not_covered(self):
        out = self.cover({"id": 1, "app": "acme"}, attached=("export",))
        self.assertFalse(out["covered"])
        self.assertIn("new signature", out["reason"])

    def test_no_signature_or_project_off_is_not_covered(self):
        self.assertFalse(self.cover({"id": 1, "app": "acme"}, signs=())["covered"])
        self.assertFalse(self.cover({"id": 1, "app": "acme"},
                                    cfg=SimpleNamespace(project_planning={}))["covered"])
        self.assertFalse(self.cover({"id": 1, "app": ""})["covered"])

    def test_unreadable_coverage_is_a_doubt(self):
        with mock.patch.object(programme, "signatures", side_effect=NotImplementedError):
            out = programme.coverage(CFG, object(), {"id": 1, "app": "acme"}, now=NOW)
        self.assertFalse(out["covered"])


class CategoryTest(unittest.TestCase):
    COVERED = {"covered": True, "programme": "t1", "decision": 9001}

    def test_covered_lot_needs_an_owner_category(self):
        with self.assertRaisesRegex(programme.ProgrammeError, "goes to the pilot"):
            programme.require_category(self.COVERED, None, lot=5)
        programme.require_category(self.COVERED, "donnees", lot=5)
        programme.require_category({"covered": False}, None, lot=5)

    def test_category_is_one_of_the_list(self):
        self.assertEqual(programme.check_category(" Prod "), "prod")
        self.assertIsNone(programme.check_category(""))
        with self.assertRaises(programme.ProgrammeError):
            programme.check_category("design")


if __name__ == "__main__":
    unittest.main()


# --- porte de staging ----------------------------------------------------------

import hashlib  # noqa: E402

from ameesh import staging_migrations as sm  # noqa: E402

MIGRATION = "supabase/migrations/0042_rename.sql"
RESTORE = "supabase/migrations/0042_rename_restore.sql"
TEST = "tests/test_0042_restore.py"
COVERED = {"covered": True, "decision": 9001, "programme": "t1", "feature": "paiement"}


def policy(declarations):
    return dict(sm.load_policy(), declarations=declarations)


class StagingGateTest(unittest.TestCase):
    def gate(self, sql, *, cover=COVERED, declaration=None, files=None):
        data = sql.encode()
        entry = {"checksum": hashlib.sha256(data).hexdigest(), "lot": 77,
                 "reversible": True, "restore": RESTORE, "restore_test": TEST}
        entry.update(declaration or {})
        tree = {RESTORE: b"alter table t rename column b to a;",
                TEST: ("apply %s then %s and compare the schema"
                       % (MIGRATION.rsplit("/", 1)[1], RESTORE.rsplit("/", 1)[1])).encode()}
        tree.update(files or {})
        seen = []

        def programme_cover(lot):
            seen.append(lot)
            return cover

        result = sm.check(MIGRATION, data, policy({MIGRATION: entry}),
                          read_file=lambda p: tree.get(p, b""),
                          signed_decision=lambda *a, **k: False,
                          programme_cover=programme_cover)
        return result, seen

    def refused(self, sql, pattern, **kw):
        with self.assertRaisesRegex(sm.Refused, pattern):
            self.gate(sql, **kw)

    def test_reversible_migration_of_a_covered_lot_passes(self):
        result, seen = self.gate("alter table t rename column a to b;")
        self.assertEqual(result.programme["decision"], 9001)
        self.assertEqual(seen, [77])

    def test_rewritten_data_keeps_the_own_decision(self):
        self.refused("update t set a = 1;", "not reversible.*rewrites")

    def test_right_removed_on_an_existing_object_keeps_the_own_decision(self):
        self.refused("revoke select on t from anon;", "not reversible.*rights")

    def test_grant_on_an_existing_object_keeps_the_own_decision(self):
        self.refused("alter table t rename column a to b; grant select on t to anon;",
                     "grants on an object not created here")

    def test_lot_outside_the_list_or_past_deadline_is_not_covered(self):
        for reason in ("lot is not attached to a listed feature",
                       "no valid signed programme for acme"):
            with self.subTest(reason):
                self.refused("alter table t rename column a to b;", "not covered",
                             cover={"covered": False, "reason": reason})

    def test_declaration_must_prove_the_restore_and_its_test(self):
        sql = "alter table t rename column a to b;"
        self.refused(sql, "reversible: true", declaration={"reversible": None})
        self.refused(sql, "restore.sql required", files={RESTORE: b""})
        self.refused(sql, "restore_test", files={TEST: b"an unrelated test"})

    def test_without_programme_reader_the_gate_is_unchanged(self):
        data = b"alter table t rename column a to b;"
        declared = policy({MIGRATION: {
            "checksum": hashlib.sha256(data).hexdigest(), "lot": 77,
            "reversible": True, "restore": RESTORE, "restore_test": TEST}})
        with self.assertRaises(sm.Refused) as caught:
            sm.check(MIGRATION, data, declared, read_file=lambda p: b"x",
                     signed_decision=lambda *a, **k: False)
        self.assertNotIn("programme", str(caught.exception))


# --- de bout en bout : demande, signature, couverture, choix du pilote ---------

import dataclasses  # noqa: E402
import os  # noqa: E402
import time  # noqa: E402

from ameesh import authority, registry, signing, work, work_subjects  # noqa: E402

from .test_l124_decisions import ALICE, _Base  # noqa: E402


class EndToEndTest(_Base):
    def setUp(self):
        super().setUp()
        self.cfg = dataclasses.replace(self.cfg, project_planning={"acme": {"programme": True}})
        self.now = time.time()
        for slug in ("paiement", "export"):
            work_subjects.add(self.db, slug, slug.title(), project="acme")
        self.covered = work.add(self.db, title="Paiement GCash", app="acme", assignee="dev1")
        self.outside = work.add(self.db, title="Export CSV", app="acme", assignee="dev1")
        self.signing_lot = work.add(self.db, title="Programme T1 : signature", app="acme")
        work_subjects.attach(self.db, self.covered["id"], "paiement")
        work_subjects.attach(self.db, self.outside["id"], "export")

    def sign(self, hours=24):
        registry.upsert(self.db, "alice", harness="other", host=self.cfg.host)
        private, public, _ = signing.write_keypair(os.path.join(self.tmp, "cles"), "alice")
        authority.register_key(self.db, "alice", signing.read_public(public), role="owner")
        stamp = datetime.fromtimestamp(self.now + hours * 3600, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        view = self.ask(lot=str(self.signing_lot["id"]),
                        question="Programme T1\nprogramme/1 project=acme programme=t1 "
                                 "features=paiement grant=a until=%s" % stamp,
                        options=["a=signer", "b=refuser"])
        self.assertTrue(view["needs_signature"])
        self.answer(view["id"], "a", key_path=private)
        return view["id"]

    def test_signed_programme_covers_listed_features_only(self):
        lot = work.get(self.db, self.covered["id"])
        self.assertFalse(programme.coverage(self.cfg, self.db, lot, now=self.now)["covered"])
        decision = self.sign()
        cover = programme.coverage(self.cfg, self.db, lot, now=self.now)
        self.assertEqual((cover["covered"], cover["decision"]), (True, decision))
        outside = programme.coverage(self.cfg, self.db, work.get(self.db, self.outside["id"]),
                                     now=self.now)
        self.assertFalse(outside["covered"])
        later = programme.coverage(self.cfg, self.db, lot, now=self.now + 25 * 3600)
        self.assertFalse(later["covered"])

    def test_owner_question_on_a_covered_lot_needs_a_category(self):
        self.sign()
        with self.assertRaisesRegex(decisions.DecisionError, "goes to the pilot"):
            self.ask(lot=str(self.covered["id"]))
        view = self.ask(lot=str(self.covered["id"]), category="donnees")
        self.assertEqual(decisions.get(self.db, view["id"])["category"], "donnees")
        # hors liste : rien ne change
        self.ask(lot=str(self.outside["id"]))

    def test_pilot_choice_is_recorded_and_reported(self):
        self.sign()
        out = programme.record(self.cfg, self.db, self.covered["id"], reason="option a",
                               actor=ALICE, now=self.now)
        self.assertEqual(out["programme"], "t1")
        with self.assertRaises(work.WorkError):
            programme.record(self.cfg, self.db, self.outside["id"], reason="x",
                             actor=ALICE, now=self.now)
        # une note libre du même préfixe ne compte pas
        work.note(self.db, self.covered["id"], "pilot-choice: forged", actor="dev1")
        weeks = programme.report(self.db, project="acme", since_ts=self.now - 3600,
                                 now=self.now + 60)["weeks"]
        choices = [c for w in weeks.values() for c in w["pilot_choices"]]
        self.assertEqual([c["reason"] for c in choices], ["option a"])
