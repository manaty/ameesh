# SPDX-License-Identifier: AGPL-3.0-only
"""#10702 : un delta limité aux champs de décision owner de la déclaration staging garde les avis.

Constat claude2 #259316 sur Nexlink #10690 : la tête gelée n'ajoutait que
`rejects_previous_writes` et `previous_writes_justification` à l'entrée 856 de
`.ameesh/staging-migrations.json`, sans toucher au SQL ni à son `checksum` ;
le report refusait pourtant. Les relectures (#55891, #55892) ont montré que ces
champs ne sont pas reportables : la porte fait confiance au booléen (true→false
retire l'exigence de signature owner), au restore (fichier non relu choisi par
déclaration) et au lot. Seuls `decision` et `approval_option` changent sans
revue : la porte revérifie la décision owner signée. Témoins : l'ajout ou le
changement de decision/approval_option d'une entrée existante de même chemin
SQL et de même checksum reporte les avis favorables ; un changement de SQL, de
checksum, de lot, de restore, de refus d'écriture antérieure ou de sa
justification reste dû, comme l'ajout ou le retrait d'une entrée, un changement
de `schema`/`exceptions`, ou une retouche transitoire du checksum ou du SQL."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import unittest

from ameesh import registry, verdict_carry, work

from .support import PgTestCase
from . import test_2442_verdict_carry as bench
from .test_2442_verdict_carry import Repo, _git

POLICY = ".ameesh/staging-migrations.json"
SQL = "supabase/migrations/856_hosting_source_cleanup.sql"
ROLLBACK = "supabase/rollback/856_restore.sql"
SQL_TEXT = "CREATE TRIGGER t AFTER UPDATE ON x FOR EACH ROW EXECUTE FUNCTION f();\n"


def _put(root, path, text):
    full = os.path.join(root, path)
    os.makedirs(os.path.dirname(full) or root, exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)
    _git(root, "add", path)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _policy(entry=None, **extra):
    return dict({"schema": "ameesh-staging-migrations/1",
                 "declarations": {SQL: entry if entry is not None else {
                     "checksum": _sha(SQL_TEXT), "lot": 10690,
                     "restore": ROLLBACK}}}, **extra)


def _write_policy(root, policy):
    _put(root, POLICY, json.dumps(policy, indent=2, ensure_ascii=False) + "\n")


class DeclarationFieldsTest(unittest.TestCase):
    """Le delta `reviewed..frozen` ne touche que la déclaration, sans toucher au SQL."""

    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.cleanup)
        self.root = self.repo.root
        _git(self.root, "switch", "-q", "lot/9-x")
        _put(self.root, SQL, SQL_TEXT)
        _put(self.root, ROLLBACK, "-- restore\n")
        self.policy = _policy()
        _write_policy(self.root, self.policy)
        _git(self.root, "commit", "-q", "-m", "reviewed declaration")
        self.reviewed = _git(self.root, "rev-parse", "HEAD")

    def commit(self, policy, message="c"):
        _write_policy(self.root, policy)
        _git(self.root, "commit", "-q", "-m", message)
        return _git(self.root, "rev-parse", "HEAD")

    def carriable(self, frozen):
        return verdict_carry._carriable(self.root, self.reviewed, frozen,
                                        self.repo.t1)

    def refused(self, frozen, *needles):
        ok, why, adaptation = self.carriable(frozen)
        self.assertFalse(ok, why)
        self.assertFalse(adaptation)
        for needle in needles:
            self.assertIn(needle, why)
        return why

    def test_trigger_declaration_fields_are_not_a_mechanical_adaptation(self):
        # Ajouter les champs de trigger modifie ce que la porte tient pour
        # acquis : la relecture doit vérifier le corps de la fonction appelée.
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL].update(
            rejects_previous_writes=False,
            previous_writes_justification="Le trigger ouvre le dossier ; il ne refuse rien.")
        self.refused(self.commit(policy), "differs outside a test or a conflict",
                     verdict_carry._DECLARATION_PROOF)

    def test_true_to_false_trigger_declaration_is_refused(self):
        # Témoin négatif des relectures : true→false retire l'exigence de
        # décision owner signée sans toucher SQL ni checksum.
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL].update(
            rejects_previous_writes=True,
            previous_writes_justification="Le trigger refuse les écritures antérieures.",
            decision=259316, approval_option="a")
        self.reviewed = self.commit(policy, "reviewed trigger declaration")
        policy = copy.deepcopy(policy)
        policy["declarations"][SQL].update(
            rejects_previous_writes=False,
            previous_writes_justification="Le trigger ne refuse plus rien.")
        self.refused(self.commit(policy), "differs outside a test or a conflict",
                     verdict_carry._DECLARATION_PROOF)

    def test_restore_and_lot_changes_are_refused(self):
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL]["restore"] = "supabase/rollback/856_other_restore.sql"
        self.refused(self.commit(policy), "differs outside a test or a conflict",
                     verdict_carry._DECLARATION_PROOF)
        _git(self.root, "reset", "-q", "--hard", self.reviewed)
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL]["lot"] = 10702
        self.refused(self.commit(policy), "differs outside a test or a conflict",
                     verdict_carry._DECLARATION_PROOF)

    def test_adding_decision_and_approval_option_is_an_adaptation(self):
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL].update(decision=259316, approval_option="a")
        ok, why, adaptation = self.carriable(self.commit(policy))
        self.assertTrue(ok and adaptation, why)
        self.assertIn("1 declarative declaration change(s)", why)

    def test_decision_fields_in_two_commits_are_an_adaptation(self):
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL]["decision"] = 259316
        policy["declarations"][SQL]["approval_option"] = "a"
        first = self.commit(policy, "decision")
        policy = copy.deepcopy(policy)
        policy["declarations"][SQL]["decision"] = 42
        policy["declarations"][SQL]["approval_option"] = "b"
        second = self.commit(policy, "decision updated")
        ok, why, adaptation = self.carriable(second)
        self.assertTrue(ok and adaptation, why)
        self.assertIn("2 commit(s) proved", why)
        self.assertTrue(first != second)

    def test_a_checksum_change_is_refused(self):
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL]["checksum"] = "0" * 64
        policy["declarations"][SQL]["decision"] = 42
        policy["declarations"][SQL]["approval_option"] = "a"
        self.refused(self.commit(policy), "differs outside a test or a conflict",
                     verdict_carry._DECLARATION_PROOF)

    def test_an_sql_change_is_refused(self):
        _put(self.root, SQL, SQL_TEXT + "-- changed\n")
        _git(self.root, "commit", "-q", "-m", "sql changed")
        self.refused(_git(self.root, "rev-parse", "HEAD"),
                     "differs outside a test or a conflict")
        # Le changement de SQL et son checksum mis à jour restent dus ensemble.
        _git(self.root, "reset", "-q", "--hard", self.reviewed)
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL]["checksum"] = _sha(SQL_TEXT + "-- changed\n")
        _put(self.root, SQL, SQL_TEXT + "-- changed\n")
        self.refused(self.commit(policy), "differs outside a test or a conflict")

    def test_an_added_or_removed_declaration_entry_is_refused(self):
        other = "supabase/migrations/857_other.sql"
        policy = copy.deepcopy(self.policy)
        policy["declarations"][other] = {
            "checksum": "a" * 64, "lot": 10691,
            "restore": "supabase/rollback/857_restore.sql"}
        self.refused(self.commit(policy), "differs outside a test or a conflict",
                     verdict_carry._DECLARATION_PROOF)
        _git(self.root, "reset", "-q", "--hard", self.reviewed)
        policy = copy.deepcopy(self.policy)
        policy["declarations"] = {}
        self.refused(self.commit(policy), "differs outside a test or a conflict",
                     verdict_carry._DECLARATION_PROOF)

    def test_a_deleted_declaration_file_is_refused_with_the_proof_mark(self):
        _git(self.root, "rm", "-q", POLICY)
        _git(self.root, "commit", "-q", "-m", "delete declaration")
        self.refused(_git(self.root, "rev-parse", "HEAD"),
                     "differs outside a test or a conflict", verdict_carry._DECLARATION_PROOF)

    def test_schema_exceptions_and_unknown_entry_field_are_not_declarative(self):
        cases = []
        policy = copy.deepcopy(self.policy)
        policy["schema"] = "other/2"
        cases.append(policy)
        policy = copy.deepcopy(self.policy)
        policy["exceptions"] = {"additive": []}
        cases.append(policy)
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL]["future_field"] = "changed"
        cases.append(policy)
        for policy in cases:
            with self.subTest(policy=policy):
                frozen = self.commit(policy)
                self.refused(frozen, "differs outside a test or a conflict",
                             verdict_carry._DECLARATION_PROOF)
                _git(self.root, "reset", "-q", "--hard", self.reviewed)

    def test_a_transient_checksum_change_then_restore_is_refused(self):
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL]["checksum"] = "0" * 64
        self.commit(policy, "wrong checksum")
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL].update(
            decision=42, approval_option="a")
        frozen = self.commit(policy, "declarative fields")
        self.refused(frozen, "neither a test adaptation")

    def test_a_transient_sql_change_then_restore_is_refused(self):
        _put(self.root, SQL, SQL_TEXT + "-- temporary\n")
        _git(self.root, "commit", "-q", "-m", "wrong sql")
        _put(self.root, SQL, SQL_TEXT)
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL].update(decision=42, approval_option="a")
        frozen = self.commit(policy, "restored sql and declarative fields")
        self.refused(frozen, "neither a test adaptation")

    def test_a_declarative_commit_with_a_test_adaptation_is_accepted(self):
        _put(self.root, "tests/test_lot.py", "assert 2\n")
        policy = copy.deepcopy(self.policy)
        policy["declarations"][SQL].update(decision=42, approval_option="a")
        frozen = self.commit(policy)
        ok, why, adaptation = self.carriable(frozen)
        self.assertTrue(ok and adaptation, why)
        self.assertIn("1 test file(s) changed", why)
        self.assertIn("1 declarative declaration change(s)", why)

    def test_the_rules_of_declarative_change(self):
        before = json.dumps(_policy()).encode()
        after = json.dumps(_policy(dict(_policy()["declarations"][SQL], decision=42,
                                        approval_option="a"))).encode()
        self.assertTrue(verdict_carry._declarative_change(before, after))
        self.assertTrue(verdict_carry._declarative_change(before, before))
        self.assertFalse(verdict_carry._declarative_change(None, after))
        self.assertFalse(verdict_carry._declarative_change(before, b"{not json"))
        for changed in (
                _policy(dict(_policy()["declarations"][SQL], checksum="0" * 64)),
                _policy(dict(_policy()["declarations"][SQL], lot=10702)),
                _policy(dict(_policy()["declarations"][SQL],
                             restore="supabase/rollback/856_other_restore.sql")),
                _policy(dict(_policy()["declarations"][SQL],
                             rejects_previous_writes=False,
                             previous_writes_justification="x")),
                _policy(dict(_policy()["declarations"][SQL], extra=1)),
                _policy(extra=1)):
            self.assertFalse(verdict_carry._declarative_change(
                before, json.dumps(changed).encode()), changed)
        # Retirer decision/approval_option reste déclaratif (la porte staging
        # refusera l'application s'il manque une décision requise) ; retirer
        # le restore, non.
        with_decision = copy.deepcopy(_policy())
        with_decision["declarations"][SQL].update(decision=42, approval_option="a")
        self.assertTrue(verdict_carry._declarative_change(
            json.dumps(with_decision).encode(), before))
        self.assertFalse(verdict_carry._declarative_change(
            before, json.dumps(_policy({"checksum": _sha(SQL_TEXT), "lot": 10690})).encode()))
        # Changer seulement la justification d'un trigger relu reste dû.
        reviewed_trigger = copy.deepcopy(_policy())
        reviewed_trigger["declarations"][SQL].update(
            rejects_previous_writes=False, previous_writes_justification="lu")
        moved_trigger = copy.deepcopy(reviewed_trigger)
        moved_trigger["declarations"][SQL]["previous_writes_justification"] = "autre"
        self.assertFalse(verdict_carry._declarative_change(
            json.dumps(reviewed_trigger).encode(), json.dumps(moved_trigger).encode()))
        # Un champ inconnu inchangé reste admis ; seul un champ déclaratif bouge.
        with_future = copy.deepcopy(_policy())
        with_future["declarations"][SQL]["future"] = {"kept": True}
        moved = copy.deepcopy(with_future)
        moved["declarations"][SQL].update(decision=42, approval_option="a")
        self.assertTrue(verdict_carry._declarative_change(
            json.dumps(with_future).encode(), json.dumps(moved).encode()))
        # Deux entrées, l'une déclarative, l'autre non : refus.
        second = "supabase/migrations/857_other.sql"
        two = copy.deepcopy(_policy())
        two["declarations"][second] = {"checksum": "a" * 64, "lot": 1,
                                       "restore": "r/857_restore.sql"}
        two_changed = copy.deepcopy(two)
        two_changed["declarations"][second]["checksum"] = "b" * 64
        self.assertFalse(verdict_carry._declarative_change(
            json.dumps(two).encode(), json.dumps(two_changed).encode()))
        # Entrée non-objet ou checksum absent : refus.
        self.assertFalse(verdict_carry._declarative_change(
            json.dumps(_policy("bad")).encode(), json.dumps(_policy("other")).encode()))
        no_sum = _policy()
        del no_sum["declarations"][SQL]["checksum"]
        self.assertFalse(verdict_carry._declarative_change(
            json.dumps(no_sum).encode(), json.dumps(no_sum).encode()))

    def test_an_old_declaration_refusal_is_retried_once(self):
        old = (verdict_carry.NOT_CARRIED + " " + self.reviewed[:12] + " → "
               + self.repo.t1[:12] + ": landing the frozen head would not land the "
               "reviewed content: the merge results differ; not an adaptation either: "
               + POLICY + " differs outside a test or a conflict; generated check "
               "#7323: generated declaration absent or invalid on trusted head — "
               "verdicts are due on the frozen head (#2442)")
        self.assertFalse(verdict_carry._decided([old], self.reviewed, self.repo.t1))
        current = old.replace(
            "; generated check #7323:",
            "; " + verdict_carry._DECLARATION_PROOF + " may change; generated check #7323:")
        self.assertTrue(verdict_carry._decided([current], self.reviewed, self.repo.t1))
        # Un refus d'un autre chemin de produit reste définitif.
        other = old.replace(POLICY, "src/ameesh/other.py")
        self.assertTrue(verdict_carry._decided([other], self.reviewed, self.repo.t1))


class DeclarationCarryTest(PgTestCase):
    """Bout en bout : l'avis favorable se reporte, le blocage reste dû."""

    verdict = bench.CarryTest.verdict
    freeze = bench.CarryTest.freeze
    carry = bench.CarryTest.carry
    on = bench.CarryTest.on
    gate = bench.CarryTest.gate
    notes = bench.CarryTest.notes

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        for name, harness in (("author", "deepseek"), ("rev1", "claude"), ("rev2", "codex")):
            registry.upsert(cls.db, name, harness=harness, host="pc")

    def setUp(self) -> None:
        bench.CarryTest.setUp(self)
        root = self.repo.root
        _git(root, "switch", "-q", "lot/9-x")
        _put(root, SQL, SQL_TEXT)
        _put(root, ROLLBACK, "-- restore\n")
        _write_policy(root, _policy())
        _git(root, "commit", "-q", "-m", "reviewed declaration")
        self.reviewed = _git(root, "rev-parse", "HEAD")
        work.milestone(self.db, self.lot, "frozen", sha=self.reviewed, actor="author")

    def frozen_with(self, **fields):
        policy = _policy()
        policy["declarations"][SQL].update(fields)
        _write_policy(self.repo.root, policy)
        _git(self.repo.root, "commit", "-q", "-m", "declarative fields")
        return _git(self.repo.root, "rev-parse", "HEAD")

    def test_ok_verdicts_follow_declarative_fields_and_open_the_gate(self):
        self.verdict("rev1", self.reviewed)
        self.verdict("rev2", self.reviewed)
        frozen = self.frozen_with(decision=259316, approval_option="a")
        self.freeze(frozen)
        result = self.carry()
        self.assertEqual(result["result"], "carried", result)
        self.assertIn("declarative declaration change(s)",
                      result["adaptations"][self.reviewed])
        carried = self.on(frozen)
        self.assertEqual(sorted(m["actor"] for m in carried), ["rev1", "rev2"])
        self.assertTrue(self.gate(frozen)["ok"])

    def test_a_blocking_verdict_does_not_follow_declarative_fields(self):
        self.verdict("rev1", self.reviewed)
        self.verdict("rev2", self.reviewed, "blocked")
        frozen = self.frozen_with(decision=42, approval_option="a")
        self.freeze(frozen)
        result = self.carry()
        self.assertEqual([e["actor"] for e in result["carried"]], ["rev1"])
        self.assertEqual([e["why"] for e in result["refused"]],
                         [verdict_carry.NOT_OK_ADAPTATION])
        self.assertEqual([m["actor"] for m in self.on(frozen)], ["rev1"])
        self.assertFalse(self.gate(frozen)["ok"])


if __name__ == "__main__":
    unittest.main()
