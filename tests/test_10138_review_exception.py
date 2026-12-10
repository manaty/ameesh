# SPDX-License-Identifier: AGPL-3.0-only
"""#10138 — exception de relecture signée par l'owner, appliquée par la porte."""
from __future__ import annotations

import types
import unittest
from unittest import mock

from ameesh import decisions, merge_queue, review_exception, review_lot, work

HEAD = "a" * 40
OTHER = "b" * 40
T = 1792812000.0
H = 3600.0
FAMILIES = ("claude", "codex", "deepseek")
UNTIL = "2026-10-24T19:20:00Z"   # T + 16 h
OPTIONS = [{"key": "a", "label": "un avis + CI complète"}, {"key": "b", "label": "deux avis"}]


def question(lot=7, sha=HEAD, reviews=1, after="codex", grant="a", until=UNTIL):
    return ("Admettre le lot sur un avis ?\n"
            "review-exception/1 lot=%s sha=%s reviews=%s after=%s grant=%s until=%s\n"
            % (lot, sha, reviews, after, grant, until))


class ParseTest(unittest.TestCase):

    def test_no_declaration_is_none(self):
        self.assertIsNone(review_exception.parse("une question", OPTIONS))

    def test_exact_declaration(self):
        rule = review_exception.parse(question(), OPTIONS)
        self.assertEqual((rule["lot"], rule["sha"], rule["after"], rule["grant"]),
                         (7, HEAD, "codex", ("a",)))

    def test_inexact_declarations_raise(self):
        for bad in (question(reviews=0), question(grant="z"), question(grant="a,a"),
                    question(sha="abc"), question(until="2026-10-21"),
                    question() + question()):
            with self.subTest(bad=bad), self.assertRaises(review_exception.ExceptionError):
                review_exception.parse(bad, OPTIONS)

    def test_request_is_bound_to_its_lot_and_a_short_window(self):
        self.assertTrue(review_exception.validate_request(question(), OPTIONS, 7, now=T))
        with self.assertRaises(review_exception.ExceptionError):
            review_exception.validate_request(question(), OPTIONS, 8, now=T)
        with self.assertRaises(review_exception.ExceptionError):
            review_exception.validate_request(question(), OPTIONS, 7, now=T + 30 * H)
        with self.assertRaises(review_exception.ExceptionError):
            review_exception.validate_request(question(until="2026-11-30T00:00:00Z"),
                                              OPTIONS, 7, now=T)


class OfLotTest(unittest.TestCase):

    def view(self, **over):
        base = {"id": 249585, "lot": 7, "state": "answered", "needs_signature": True,
                "question": question(), "options": OPTIONS,
                "answer": {"option": "a"}}
        base.update(over)
        return base

    def read(self, view, *, valid=True, current=True, frozen=HEAD):
        rows = [{"id": view["id"]}]
        fake = types.SimpleNamespace(decisions=types.SimpleNamespace(
            for_work_item=lambda lot: rows))
        current_effect = None if current else decisions.DecisionError("replaced")
        with mock.patch.object(review_exception.storage, "of", return_value=fake), \
                mock.patch.object(decisions, "view_of", return_value=view), \
                mock.patch.object(decisions, "verify_proof",
                                  return_value=(valid, "" if valid else "unsigned")), \
                mock.patch.object(decisions, "require_current",
                                  side_effect=current_effect):
            return review_exception.of_lot(object(), 7, frozen, now=T)

    def test_a_signed_granted_answer_on_the_frozen_head(self):
        evidence = self.read(self.view())
        self.assertEqual((evidence["decision"], evidence["family"]), (249585, "codex"))

    def test_every_missing_proof_refuses(self):
        cases = {
            "unsigned": dict(valid=False),
            "replaced": dict(current=False),
            "other head": dict(frozen=OTHER),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.read(self.view(), **kwargs))
        views = {
            "pending": self.view(state="pending"),
            "no signature required": self.view(needs_signature=False),
            "other option": self.view(answer={"option": "b"}),
            "other lot": self.view(lot=8),
            "expired": self.view(question=question(until="2026-10-24T03:00:00Z")),
            "malformed": self.view(question=question(grant="z")),
        }
        for name, view in views.items():
            with self.subTest(name):
                self.assertIsNone(self.read(view))


class ProseDecisionTest(unittest.TestCase):
    """B de mty-amh-impl-11 (gel 4d048d74) : témoin fidèle de la décision
    d'origine #249585, signée mais rédigée en prose, sans déclaration."""

    #: texte exact de `ameesh decide show 249585` (question et options)
    PROSE = "Réinscription du serveur de pages manaty-its (lot #10135, PR manaty/nexlink#5049, tête gelée 8406757489a4). C'est le dernier bloquant de ton admission manaty-its : le serveur f142146b a perdu ses clés d'origine à la recréation de son volume le 07/12, et le hub refuse ses clés actuelles.\nLe correctif est une migration SQL additive (827). page_host_server_register reprend un membre serveur RÉVOQUÉ, en pending, avec ses clés actuelles. Des clés changées sans révocation restent refusées, comme un serveur retiré. L'activation ne passe que par une enveloppe admin. Rollback 827_restore.sql, tests SQL 62 verts selon l'auteur (claude2).\nLe canon exige, pour du SQL, deux avis de deux familles autres que celle de l'auteur (claude) : deepseek (mty-nxl-rel-01, désigné) et codex. Codex est en pause budget jusqu'au 10/12 07:28Z. Sans exception, l'admission attend demain matin.\na) Exception pour ce seul lot : avis deepseek + CI SQL complète du paquet avant fusion, avis codex dû après fusion (correctif prioritaire s'il est bloquant), sur le modèle du repli #213032 a. Puis release, prod (sous ton go) et geste bureau #10134.\nb) Attendre l'avis codex (reprise le 10/12 07:28Z), sans exception."
    OPTIONS_249585 = [
        {"key": "a",
         "label": "exception : avis deepseek + CI SQL avant fusion, avis codex après fusion"},
        {"key": "b", "label": "attendre l'avis codex demain"}]
    #: tête gelée réelle de #10135 (gel #52617)
    HEAD_10135 = "8406757489a48d0e4e0657438cf29f24b3cf21dd"

    def patched(self):
        view = {"id": 249585, "lot": 10135, "state": "answered",
                "needs_signature": True, "question": self.PROSE,
                "options": self.OPTIONS_249585, "answer": {"option": "a"}}
        fake = types.SimpleNamespace(decisions=types.SimpleNamespace(
            for_work_item=lambda lot: [{"id": 249585}]))
        return (mock.patch.object(review_exception.storage, "of", return_value=fake),
                mock.patch.object(decisions, "view_of", return_value=view),
                mock.patch.object(decisions, "verify_proof", return_value=(True, "")),
                mock.patch.object(decisions, "require_current"))

    def test_a_signed_prose_decision_lowers_nothing(self):
        self.assertIsNone(review_exception.parse(self.PROSE, self.OPTIONS_249585))
        a, b, c, d = self.patched()
        with a, b, c as proof, d:
            self.assertIsNone(review_exception.of_lot(
                object(), 10135, self.HEAD_10135, now=T))
        proof.assert_not_called()   # sans déclaration, la preuve n'est même pas lue

    def test_the_gate_keeps_two_reviews_on_the_real_head(self):
        a, b, c, d = self.patched()
        marks = [{"id": 1, "kind": "frozen", "sha": self.HEAD_10135, "actor": "author",
                  "at_ts": T - 4 * H},
                 {"id": 2, "kind": "verdict", "sha": self.HEAD_10135,
                  "actor": "r2", "verdict": "ok", "at_ts": T - H}]
        with a, b, c, d, mock.patch.object(merge_queue, "_exact_verdict_receipt",
                                           return_value={}):
            out = merge_queue.review_gate(
                types.SimpleNamespace(), marks, self.HEAD_10135,
                klass=GateExceptionTest.KLASS,
                item={"id": 10135, "app": "nexlink", "assignee": "author",
                      "state": "qa"},
                families=FAMILIES,
                family_of=lambda name: {"author": "claude", "r2": "deepseek"}.get(name, ""),
                record=False, packet=True, now=T)
        self.assertFalse(out["ok"], out["why"])
        self.assertEqual(out["required"], 2)
        self.assertNotIn("exception", out)


class GateExceptionTest(unittest.TestCase):

    KLASS = {"class": "sensitive", "doubt": False,
             "files": [{"path": "supabase/migrations/0827.sql", "class": "sensitive"}],
             "train_reviews": 2,
             "train_reviews_paths": {"supabase/migrations/0827.sql": 2},
             "train_reviews_wide": 0}
    EVIDENCE = {"schema": review_exception.SCHEMA, "decision": 249585, "option": "a",
                "family": "codex", "until": T + 16 * H, "required": 2, "admitted": 1}

    def marks(self, actor="r2", verdict="ok"):
        return [{"id": 1, "kind": "frozen", "sha": HEAD, "actor": "author",
                 "at_ts": T - 4 * H},
                {"id": 3, "kind": "verdict", "sha": HEAD, "actor": actor,
                 "verdict": verdict, "at_ts": T - H}]

    def gate(self, klass=None, *, actor="r2", verdict="ok", evidence="yes",
             record=False, packet=True, note_error=None):
        value = self.EVIDENCE if evidence == "yes" else evidence
        with mock.patch.object(review_exception, "of_lot", return_value=value), \
                mock.patch.object(merge_queue, "_exact_verdict_receipt", return_value={}), \
                mock.patch.object(work, "note", side_effect=note_error) as noted:
            out = merge_queue.review_gate(
                types.SimpleNamespace(), self.marks(actor=actor, verdict=verdict), HEAD,
                klass=self.KLASS if klass is None else klass,
                item={"id": 7, "app": "nexlink", "assignee": "author", "state": "qa"},
                families=FAMILIES,
                family_of=lambda name: {"author": "claude", "r2": "deepseek",
                                        "cx1": "codex"}.get(name, ""),
                record=record, packet=packet, now=T)
        return out, noted

    def test_one_independent_ok_is_admitted_in_a_packet(self):
        out, noted = self.gate(record=True)
        self.assertTrue(out["ok"], out["why"])
        self.assertEqual(out["required"], 1)
        self.assertEqual(out["exception"]["decision"], 249585)
        noted.assert_called_once()
        self.assertIn(review_exception.PREFIX, noted.call_args.args[2])

    def test_without_a_signed_exception_two_reviews_stay_due(self):
        out, _ = self.gate(evidence=None)
        self.assertFalse(out["ok"])
        self.assertEqual(out["required"], 2)

    def test_a_direct_merge_keeps_both_reviews(self):
        for packet in (False, None):
            with self.subTest(packet=packet):
                out, noted = self.gate(packet=packet, record=True)
                self.assertFalse(out["ok"])
                self.assertIn("reserved to a packet admission", out["why"])
                noted.assert_not_called()

    def test_a_blocked_verdict_is_never_lifted(self):
        out, _ = self.gate(verdict="blocked")
        self.assertFalse(out["ok"])

    def test_a_production_floor_is_never_lowered(self):
        out, _ = self.gate(klass=dict(self.KLASS, production_reviews_floor=2))
        self.assertFalse(out["ok"])
        self.assertNotIn("exception", out)

    def test_the_remaining_review_must_stay_independent(self):
        out, _ = self.gate(actor="author")
        self.assertFalse(out["ok"])

    def test_an_unrecorded_exception_refuses(self):
        out, _ = self.gate(record=True, note_error=work.WorkError("db"))
        self.assertFalse(out["ok"])
        self.assertIn("could not be recorded", out["why"])


class GateFamilyTest(GateExceptionTest):
    """B2 et P2 de rel-01 sur le gel da539fdc."""

    def test_after_equal_to_the_remaining_review_family_is_refused(self):
        # r2 est deepseek : une exception qui nomme deepseek pour l'après
        # fusion ferait valoir l'avis d'avant fusion deux fois.
        with mock.patch.object(self, "EVIDENCE", dict(self.EVIDENCE, family="deepseek")):
            out, noted = self.gate(record=True)
        self.assertFalse(out["ok"])
        self.assertEqual(out["required"], 2)
        self.assertIn("also the family of the remaining review", out["exception_refused"])
        noted.assert_not_called()

    def test_a_normal_class_keeps_the_remaining_review_independent(self):
        # P2 : l'abaissement à un avis ne rend pas la classe permissive ; un
        # avis de la famille de l'auteur ne suffit pas, drapeau canon absent.
        klass = dict(self.KLASS, **{"class": "normal"})
        with mock.patch.object(review_exception, "of_lot", return_value=self.EVIDENCE), \
                mock.patch.object(merge_queue, "_exact_verdict_receipt", return_value={}), \
                mock.patch.object(work, "note"):
            out = merge_queue.review_gate(
                types.SimpleNamespace(), self.marks(actor="c2"), HEAD, klass=klass,
                item={"id": 7, "app": "nexlink", "assignee": "author", "state": "qa"},
                families=FAMILIES,
                family_of=lambda name: {"author": "claude", "c2": "claude"}.get(name, ""),
                record=False, packet=True, now=T)
        self.assertEqual(out.get("required"), 1, out)
        self.assertFalse(out["ok"], out["why"])


class AfterMergeTest(unittest.TestCase):

    def ops_with(self, text):
        return types.SimpleNamespace(
            events_noted=lambda prefix, since, ids: (
                [{"note": text}] if prefix == review_exception.PREFIX else []))

    def test_a_verified_mark_opens_the_named_family_review(self):
        text = review_exception.note(GateExceptionTest.EVIDENCE, HEAD.upper())
        proven = {"schema": review_exception.SCHEMA, "freeze": HEAD, "decision": 249585,
                  "option": "a", "family": "codex", "required": 2, "admitted": 1}
        with mock.patch.object(review_exception, "verified", return_value=proven) as check:
            claims = review_lot._fallback_claims(self.ops_with(text), 7, object())
        self.assertEqual(len(claims), 1)
        self.assertEqual((claims[0]["freeze"], claims[0]["family"], claims[0]["decision"]),
                         (HEAD, "codex", 249585))
        self.assertEqual(check.call_args.args[2]["decision"], 249585)

    def test_a_forged_mark_counts_for_nothing(self):
        # B1 : une note écrite par un agent, sans décision signée qui la couvre.
        forged = review_exception.note(dict(GateExceptionTest.EVIDENCE, family="deepseek"),
                                       HEAD)
        with mock.patch.object(review_exception, "verified", return_value=None):
            self.assertEqual(review_lot._fallback_claims(self.ops_with(forged), 7, object()),
                             [])
        # sans base, aucune marque d'exception n'est même relue
        self.assertEqual(review_lot._fallback_claims(self.ops_with(forged), 7), [])

    def test_verified_rebuilds_the_family_from_the_signed_decision(self):
        view = {"id": 249585, "lot": 7, "state": "answered", "needs_signature": True,
                "question": question(after="codex"), "options": OPTIONS,
                "answer": {"option": "a"}}
        fake = types.SimpleNamespace(decisions=types.SimpleNamespace(
            for_work_item=lambda lot: [{"id": 249585}]))
        mark = {"schema": review_exception.SCHEMA, "freeze": HEAD, "decision": 249585,
                "family": "deepseek"}
        with mock.patch.object(review_exception.storage, "of", return_value=fake), \
                mock.patch.object(decisions, "view_of", return_value=view), \
                mock.patch.object(decisions, "verify_proof", return_value=(True, "")), \
                mock.patch.object(decisions, "require_current"):
            proven = review_exception.verified(object(), 7, mark, now=T + 40 * H)
            self.assertEqual(proven["family"], "codex")   # jamais celle de la note
            self.assertIsNone(review_exception.verified(
                object(), 7, dict(mark, freeze=OTHER), now=T))
            self.assertIsNone(review_exception.verified(
                object(), 7, dict(mark, decision=1), now=T))
            self.assertIsNone(review_exception.verified(object(), 8, mark, now=T))
        with mock.patch.object(review_exception.storage, "of", return_value=fake), \
                mock.patch.object(decisions, "view_of", return_value=view), \
                mock.patch.object(decisions, "verify_proof", return_value=(False, "x")), \
                mock.patch.object(decisions, "require_current"):
            self.assertIsNone(review_exception.verified(object(), 7, mark, now=T))

    def test_the_body_names_the_owner_exception(self):
        body = review_lot.body_of(
            {"id": 7, "title": "migration"}, 7, klass={"class": "sensitive"},
            merged_sha=HEAD, fallback={"family": "codex", "decision": 249585})
        self.assertIn("exception de relecture signée par l'owner", body)
        self.assertIn("famille **codex**", body)


class AfterMergeMissionTest(unittest.TestCase):
    """B ameesh-dev3 (gel #52644) : un `ok` d'avant fusion de la famille
    `after`, que la porte a écarté faute de reçu, ne dispense pas la mission."""

    def setUp(self):
        from . import test_6990_paused_family_fallback as t6990
        self.case = t6990.AfterMergeTest("test_without_the_mark_no_review_is_opened")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.ops.noted = [{"work_item_id": self.case.LOT, "note":
                                review_exception.note(GateExceptionTest.EVIDENCE,
                                                      t6990.HEAD)}]
        proven = {"schema": review_exception.SCHEMA, "freeze": t6990.HEAD,
                  "decision": 249585, "option": "a", "family": "codex",
                  "required": 2, "admitted": 1}
        patch = mock.patch.object(review_exception, "verified", return_value=proven)
        patch.start()
        self.addCleanup(patch.stop)
        self.t = t6990

    def test_a_pre_merge_ok_of_the_after_family_does_not_dispense(self):
        self.case.verdict("r1", self.t.T - self.t.H)     # deepseek, avis admis
        self.case.verdict("cx1", self.t.T)               # codex sans reçu exact
        out = review_lot.open_after_merge(
            types.SimpleNamespace(), lot=self.case.LOT,
            klass={"class": "sensitive", "why": "policy of ameesh"},
            merged_sha=self.t.HEAD)
        self.assertTrue(out["created"], out)
        self.assertFalse(out["already_reviewed"], out)
        self.assertEqual(out["fallback"]["family"], "codex")
        (item,) = self.case.ops.added
        self.assertIn("famille nommée par l'exception owner** — codex", item["body"])
        self.assertNotIn("la famille en pause", item["body"])


class GuardDeliveryAfterMissionTest(unittest.TestCase):
    """B ameesh-dev3 (gel #52653) : la clôture d'une mission de famille nommée
    n'accepte qu'un verdict rendu après la création de la mission."""

    def guard(self, at_ts, created_ts=T):
        from . import test_6990_paused_family_fallback as t6990
        from ameesh import lot_class
        lot = t6990.AfterMergeTest.LOT
        item = {"id": 9, "issue_ref": review_lot.ref_of(lot), "created_ts": created_ts}
        rows = [{"id": 1, "kind": "verdict", "actor": "cx1", "verdict": "ok",
                 "sha": t6990.HEAD, "at_ts": at_ts}]
        with mock.patch.object(review_lot, "requirement_of", return_value={
                "schema": review_lot.MARK_SCHEMA, "source": lot, "sha": t6990.HEAD,
                "required": 1, "author": "a1", "author_family": "deepseek",
                "families": ["codex"]}), \
                mock.patch.object(work, "get",
                                  return_value={"id": lot, "assignee": "a1", "app": "ameesh"}), \
                mock.patch.object(work, "milestones", return_value=rows), \
                mock.patch.object(review_lot, "_repo_of_agent", return_value=""), \
                mock.patch.object(lot_class, "repository", return_value=""), \
                mock.patch.object(merge_queue, "verdict_family", return_value="codex"):
            return review_lot.guard_delivery(None, item)

    def test_a_verdict_from_before_the_mission_does_not_close_it(self):
        with self.assertRaises(work.WorkError):
            self.guard(T - 100)

    def test_the_verdict_given_for_the_mission_closes_it(self):
        self.assertEqual(self.guard(T + 100)["accepted"], ["cx1"])


if __name__ == "__main__":
    unittest.main()
