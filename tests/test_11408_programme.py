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


# --- porte de staging (canon §17.5) -------------------------------------------

import hashlib  # noqa: E402

from ameesh import staging_migrations as sm  # noqa: E402

MIGRATION = "supabase/migrations/0042_change.sql"
RESTORE = "supabase/migrations/0042_change_restore.sql"


class StagingGateTest(unittest.TestCase):
    """La signature couvre les migrations additives, que la porte admet déjà
    sans décision propre ; une migration seulement réversible, ou qui réécrit
    des données ou retire un droit, garde sa décision propre."""

    def gate(self, sql):
        data = sql.encode()
        policy = dict(sm.load_policy(), declarations={MIGRATION: {
            "checksum": hashlib.sha256(data).hexdigest(), "lot": 77,
            "restore": RESTORE}})
        return sm.check(MIGRATION, data, policy,
                        read_file=lambda p: b"alter table t rename column b to a;",
                        signed_decision=lambda *a, **k: False)

    def test_additive_migration_needs_no_own_decision(self):
        self.assertEqual(self.gate("create table t2 (id bigint primary key);").kind,
                         "additive")

    def test_reversible_only_or_rewriting_or_revoking_keeps_the_own_decision(self):
        for sql in ("alter table t rename column a to b;",
                    "alter table t alter column a set not null;",
                    "update t set a = 1;",
                    "revoke select on t from anon;"):
            with self.subTest(sql), self.assertRaisesRegex(
                    sm.Refused, "signed owner agreement"):
                self.gate(sql)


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

    def test_major_go_on_a_covered_lot_uses_the_publication_category(self):
        from ameesh import release_cutoff, storage
        self.sign()
        project = release_cutoff.ProjectRelease(name="acme", repo="/nonexistent")
        subject = {"slug": "paiement", "lot": self.covered["id"],
                   "reason": "paiement", "major": 2}
        with self.assertRaises(release_cutoff.MajorGoPending):
            release_cutoff.major_go(self.cfg, self.db, project, subject, "2.0.0",
                                    now=self.now)
        rows = storage.of(self.db).decisions.pending(limit=20)
        self.assertEqual(len(rows), 1)
        view = decisions.view_of(rows[0], self.now)
        self.assertIn("Coupure acme", view["question"])
        self.assertEqual(view["category"], "publication")
        self.assertTrue(view["needs_signature"])

    def test_adoption_owner_question_on_a_covered_lot_uses_the_depense_category(self):
        from types import SimpleNamespace
        from ameesh import harness_adoption
        self.sign()
        report = SimpleNamespace(
            harness="deepseek", from_version="0.2.0", to_version="0.2.1",
            conclusion="better", quality_regression=False, evaluation_lot=1,
            projected_7d_usd=12.5)
        decision = harness_adoption.Decision("owner", "higher", "price is higher")
        view = harness_adoption._ask_owner(
            self.cfg, self.db, work.get(self.db, self.covered["id"]), report,
            decision, requester="orch")
        self.assertEqual(view["category"], "depense")

    def test_repair_plan_carries_its_category_on_a_covered_lot(self):
        from ameesh import repair_triage
        self.sign()
        common = dict(key="plan-1", project="acme", environment="staging",
                      lot=self.covered["id"], question="Autoriser la réparation ?",
                      options=(("approve", "Autoriser"), ("refuse", "Refuser")),
                      approve="approve", signals=("rs1_" + "a" * 32,))
        with self.assertRaisesRegex(repair_triage.RepairDecisionError, "goes to the pilot"):
            repair_triage.file_plan_decision(
                self.cfg, self.db, repair_triage.RepairPlan(**common),
                requester="orch", now=self.now)
        plan = repair_triage.RepairPlan(**common, category="donnees")
        self.assertNotEqual(plan.digest(), repair_triage.RepairPlan(**common).digest())
        out = repair_triage.file_plan_decision(
            self.cfg, self.db, plan, requester="orch", now=self.now)
        self.assertTrue(out["created"])
        self.assertEqual(out["decision"]["category"], "donnees")

    def test_late_followup_keeps_the_original_category_on_a_covered_lot(self):
        from ameesh import storage, validation_deadlines as vd
        self.sign()
        cfg = dataclasses.replace(self.cfg, project_planning={"acme": {
            "programme": True,
            "validations": {"owner": "human:owner", "owner_timezone": "UTC",
                            "domains": {"ready": [
                                {"human": "human:tpm", "timezone": "Asia/Manila"},
                                {"human": "human:po", "timezone": "Europe/Paris"}]}}}})
        view = decisions.ask(
            cfg, self.db, requester="orch", lot=str(self.covered["id"]),
            question="Accepter la spécification ?", options=["a=Accepter", "b=Réviser"],
            domain="ready", category="donnees", due_ts=self.now + 60, now=self.now)
        vd.sweep(cfg, self.db, now=self.now + 61)
        decisions.answer(cfg, self.db, view["id"], "a", human="human:po",
                         channel="cli", now=self.now + 62)
        late = decisions.answer(cfg, self.db, view["id"], "b", human="human:tpm",
                                channel="cli", now=self.now + 63)
        self.assertEqual(late["relation"], "contradicts")
        followup = decisions.get(self.db, late["followup"], self.now + 64)
        self.assertEqual(followup["category"], "donnees")
        self.assertEqual(followup["state"], "pending")

    def _ready_cfg(self, **extra):
        validations = {"owner": "human:owner", "owner_timezone": "UTC",
                       "domains": {"ready": [
                           {"human": "human:tpm", "timezone": "Asia/Manila"},
                           {"human": "human:po", "timezone": "Europe/Paris"}]}}
        validations.update(extra)
        return dataclasses.replace(self.cfg, project_planning={"acme": {
            "programme": True, "validations": validations}})

    def test_late_response_of_a_historical_decision_after_signature(self):
        from ameesh import validation_deadlines as vd
        cfg = self._ready_cfg()
        # demande initiale avant la signature : aucune catégorie
        view = decisions.ask(
            cfg, self.db, requester="orch", lot=str(self.covered["id"]),
            question="Accepter la spécification ?", options=["a=Accepter", "b=Réviser"],
            domain="ready", due_ts=self.now + 60, now=self.now)
        self.assertIsNone(view["category"])
        self.assertFalse(programme.coverage(
            cfg, self.db, work.get(self.db, self.covered["id"]), now=self.now)["covered"])
        self.sign()
        self.assertTrue(programme.coverage(
            cfg, self.db, work.get(self.db, self.covered["id"]), now=self.now)["covered"])
        vd.sweep(cfg, self.db, now=self.now + 61)
        decisions.answer(cfg, self.db, view["id"], "a", human="human:po",
                         channel="cli", now=self.now + 62)
        late = decisions.answer(cfg, self.db, view["id"], "b", human="human:tpm",
                                channel="cli", now=self.now + 63)
        self.assertEqual(late["relation"], "contradicts")
        self.assertFalse(late.get("followup_pending"))
        self.assertIn("followup", late)
        followup = decisions.get(self.db, late["followup"], self.now + 64)
        self.assertEqual(followup["state"], "pending")
        self.assertIsNone(followup["category"])
        self.assertEqual(followup["historical_followup_of"], view["id"])
        # une nouvelle question sur le lot couvert exige toujours une catégorie
        with self.assertRaisesRegex(decisions.DecisionError, "goes to the pilot"):
            decisions.ask(cfg, self.db, requester="orch",
                          lot=str(self.covered["id"]), question="Autre question ?",
                          domain="ready", now=self.now + 65)
        # la voie historique ne sert pas à contourner la catégorie : sans
        # contradiction consignée, ni avec une question libre
        with self.assertRaisesRegex(decisions.DecisionError, "late contradiction"):
            decisions.ask(cfg, self.db, requester="orch",
                          lot=str(self.covered["id"]), question="Autre question ?",
                          domain="ready", historical_followup_of=view["id"],
                          now=self.now + 66)
        evidence = followup["historical_evidence"]
        self.assertTrue(evidence.startswith("response:"))
        with self.assertRaisesRegex(decisions.DecisionError, "late contradiction"):
            decisions.ask(cfg, self.db, requester="orch",
                          lot=str(self.covered["id"]), question="Autre question ?",
                          options=list(vd.FOLLOWUP_OPTIONS), domain="ready",
                          historical_followup_of=view["id"],
                          historical_evidence=evidence, now=self.now + 66)
        # la même contradiction ne rouvre pas un second suivi
        with self.assertRaisesRegex(decisions.DecisionError, "already has"):
            decisions.ask(cfg, self.db, requester="orch",
                          lot=str(self.covered["id"]), question=followup["question"],
                          options=list(vd.FOLLOWUP_OPTIONS), domain="ready",
                          historical_followup_of=view["id"],
                          historical_evidence=evidence, now=self.now + 66)
        categorized = decisions.ask(cfg, self.db, requester="orch",
                                    lot=str(self.covered["id"]),
                                    question="Question catégorisée ?",
                                    options=["a=Oui", "b=Non"], domain="ready",
                                    category="donnees", due_ts=self.now + 200,
                                    now=self.now + 67)
        decisions.answer(cfg, self.db, categorized["id"], "a", human="human:tpm",
                         channel="cli", now=self.now + 68)
        with self.assertRaisesRegex(decisions.DecisionError, "without category"):
            decisions.ask(cfg, self.db, requester="orch",
                          lot=str(self.covered["id"]),
                          question="Conflicting late response to decision #%d: b"
                                   % categorized["id"],
                          domain="ready", historical_followup_of=categorized["id"],
                          now=self.now + 69)

    def test_late_response_of_a_historical_decision_after_feature_attach(self):
        from ameesh import validation_deadlines as vd
        cfg = self._ready_cfg()
        self.sign()
        late_lot = work.add(self.db, title="Profil", app="acme")
        self.assertFalse(programme.coverage(cfg, self.db, late_lot, now=self.now)["covered"])
        view = decisions.ask(
            cfg, self.db, requester="orch", lot=str(late_lot["id"]),
            question="Accepter la spécification ?", options=["a=Accepter", "b=Réviser"],
            domain="ready", due_ts=self.now + 60, now=self.now)
        self.assertIsNone(view["category"])
        work_subjects.attach(self.db, late_lot["id"], "paiement")
        self.assertTrue(programme.coverage(
            cfg, self.db, work.get(self.db, late_lot["id"]), now=self.now)["covered"])
        vd.sweep(cfg, self.db, now=self.now + 61)
        decisions.answer(cfg, self.db, view["id"], "a", human="human:po",
                         channel="cli", now=self.now + 62)
        late = decisions.answer(cfg, self.db, view["id"], "b", human="human:tpm",
                                channel="cli", now=self.now + 63)
        self.assertFalse(late.get("followup_pending"))
        followup = decisions.get(self.db, late["followup"], self.now + 64)
        self.assertEqual(followup["state"], "pending")
        self.assertIsNone(followup["category"])
        self.assertEqual(followup["historical_followup_of"], view["id"])

    def test_historical_followup_requires_a_recorded_contradiction(self):
        from ameesh import validation_deadlines as vd
        cfg = self._ready_cfg()
        view = decisions.ask(
            cfg, self.db, requester="orch", lot=str(self.covered["id"]),
            question="Accepter la spécification ?", options=["a=Accepter", "b=Réviser"],
            domain="ready", due_ts=self.now + 60, now=self.now)
        decisions.answer(cfg, self.db, view["id"], "a", human="human:tpm",
                         channel="cli", now=self.now + 5)
        self.sign()
        # aucune réponse tardive ni preuve externe consignée : la question
        # exacte d'un suivi, une clé forgée, ne suffisent pas
        import hashlib
        forged = "response:" + hashlib.sha256(b"human:tpm\0b").hexdigest()
        for key in (forged, "external_contradiction:" + "0" * 64, "missed:0"):
            with self.assertRaisesRegex(decisions.DecisionError, "historical_followup_of"):
                decisions.ask(
                    cfg, self.db, requester="orch", lot=str(self.covered["id"]),
                    question="Conflicting late response to decision #%d: b" % view["id"],
                    options=list(vd.FOLLOWUP_OPTIONS), domain="ready",
                    historical_followup_of=view["id"], historical_evidence=key,
                    now=self.now + 10)
        with self.assertRaisesRegex(decisions.DecisionError, "historical_followup_of"):
            decisions.ask(
                cfg, self.db, requester="orch", lot=str(self.covered["id"]),
                question="Autre question ?", domain="ready",
                historical_evidence=forged, now=self.now + 10)

    def test_late_external_followup_of_a_historical_decision_after_coverage(self):
        from ameesh import storage, validation_deadlines as vd
        cfg = self._ready_cfg(external_evidence={
            "enabled": True, "repos": ["acme/web"], "shared_logins": [],
            "domains": {"ready": {"labels": ["ready"], "markers": ["Approved"],
                                  "identities": {"gh-tpm": "human:tpm"}}}})
        self.db.execute("UPDATE work_items SET issue_ref = %s WHERE id = %s",
                        ("acme/web#42", self.covered["id"]))
        spec = {"connector": "github", "kind": "label", "repo": "acme/web",
                "issue": 42, "label": "ready", "option": "a"}
        view = decisions.ask(
            cfg, self.db, requester="orch", lot=str(self.covered["id"]),
            question="La preuve est-elle prête ?", options=["a=Approuver", "b=Réviser"],
            domain="ready", external=spec, due_ts=self.now + 3600, now=self.now)
        self.assertIsNone(view["category"])
        decisions.answer(cfg, self.db, view["id"], "b", human="human:tpm",
                         channel="cli", now=self.now + 5)
        self.sign()
        closed = decisions.get(self.db, view["id"], self.now + 6)
        result = {"true": True, "url": "https://github.com/acme/web/issues/42",
                  "actor": "external:github:label:gh-tpm", "human": "human:tpm",
                  "detail": "label `ready`", "payload_digest": "a" * 64}
        out = vd.late_external(cfg, decisions, self.db, closed,
                               result=result, now=self.now + 10)
        self.assertFalse(out.get("followup_pending"))
        self.assertIn("followup", out)
        followup = decisions.get(self.db, out["followup"], self.now + 11)
        self.assertEqual(followup["state"], "pending")
        self.assertIsNone(followup["category"])
        self.assertEqual(followup["historical_followup_of"], view["id"])
        self.assertIsNotNone(storage.of(self.db).decisions.validation_followup_id(
            view["id"], response_key="external:" + vd.external_digest(closed["external"])))
