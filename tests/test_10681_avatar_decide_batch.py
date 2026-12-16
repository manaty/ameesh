# SPDX-License-Identifier: AGPL-3.0-only
"""#10681 : l'avatar exécute les choix groupés explicites de la conversation,
reçus par décision (preuves et reçus unitaires), sous mandat decision-sign
existant ou accords individuels par référence, en s'arrêtant au premier refus."""
from __future__ import annotations

import contextlib
import io
import os
import unittest
from unittest import mock

from ameesh import decisions, receipts, storage
from ameesh.decisions import DecisionError

from .test_7684_connecteur_journal import DecisionGrantBase
from .test_l124_decisions import ALICE, BOB

AVATAR = "bureau"


class ParseBatchTest(unittest.TestCase):
    def test_parse_batch_choices_exige_go_batch_et_paires_ordonnees(self):
        self.assertEqual(decisions.parse_batch_choices("go batch 12=a 34=b"),
                         [(12, "a"), (34, "b")])
        self.assertEqual(decisions.parse_batch_choices("  GO BATCH #12=a, 34=b\n"),
                         [(12, "a"), (34, "b")])
        self.assertEqual(decisions.parse_batch_choices("go batch 12=a 34=b 56=c 78=d"),
                         [(12, "a"), (34, "b"), (56, "c"), (78, "d")])
        for text in (
                "12=a 34=b",
                "go 12 a",
                "go batch",
                "go batch 12",
                "go batch 12=a 34",
                "go batch 12=a demain",
                "go batch 12=oui, attendre",
                "go batch 12=a 12=b",
                "go batch 12=a?",
                "go batch 12=a 0=b"):
            with self.subTest(text=text):
                with self.assertRaises(DecisionError):
                    decisions.parse_batch_choices(text)

    def test_refus_au_dela_de_la_bornes(self):
        text = "go batch " + " ".join("%d=a" % i for i in range(1, decisions.MAX_BATCH + 1))
        self.assertEqual(len(decisions.parse_batch_choices(text)), decisions.MAX_BATCH)
        with self.assertRaises(DecisionError):
            decisions.parse_batch_choices(text + " %d=a" % (decisions.MAX_BATCH + 1))

    def test_decision_go_choice_lit_une_seule_option_exacte(self):
        view = {"id": 7, "lot": 3,
                "options": [{"key": "a", "label": "oui"}, {"key": "b", "label": "non"}]}
        self.assertEqual(receipts.decision_go_choice(view, "go 7 a"), "a")
        self.assertEqual(receipts.decision_go_choice(view, "go #7 oui"), "a")
        for text in ("go 7 a b", "go 7 demain", "go 7 a ?", "go 8 a", "attends 7 a",
                     "go 7"):
            with self.subTest(text=text):
                self.assertIsNone(receipts.decision_go_choice(view, text))


class BatchBase(DecisionGrantBase):
    def ask_many(self, count, **kw):
        views = []
        for index in range(count):
            kw.setdefault("question", "Choix groupé #%d ?" % (index + 1))
            kw.setdefault("options", ["a=oui", "b=non"])
            views.append(self.ask(**kw))
        return views

    def journal(self, text, *, author=ALICE, agent=AVATAR):
        entry = storage.of(self.db).conversations.append(
            agent=agent, session=None, turn=None, kind="human_message", author=author,
            text=text, truncated=False, meta={}, event_id=None, project="ameesh",
            lot=None, thread_text=None)
        return {"agent": agent, "seq": int(entry["seq"])}

    def run_batch(self, *, grant=None, message=None, accords=(), key=True, **kw):
        return decisions.batch(
            self.cfg, self.db, human=ALICE, agent=AVATAR,
            key_path=self.private if key else None, grant=grant, message=message,
            accords=accords, **kw)

    def grant_count(self):
        return self.db.query("SELECT count(*) AS n FROM standing_approvals")[0]["n"]


class MandateBatchTest(BatchBase):
    def test_batch_sous_mandat_existant_signe_chaque_decision(self):
        first, second = self.ask_many(2)
        verdict, grant_id = self.grant()
        self.assertTrue(verdict.ok, verdict.reason)
        before = self.grant_count()
        message = self.journal("go batch %d=a %d=b" % (first["id"], second["id"]))
        result = self.run_batch(grant=grant_id, message=message)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["mode"], "grant")
        self.assertEqual(result["ordered"],
                         [{"decision": first["id"], "option": "a"},
                          {"decision": second["id"], "option": "b"}])
        self.assertEqual(self.grant_count(), before)
        answers = [decisions.get(self.db, first["id"])["answer"],
                   decisions.get(self.db, second["id"])["answer"]]
        self.assertEqual([(a["option"], a["by"], a["channel"], a["signer"]["by"])
                          for a in answers],
                         [("a", ALICE, "signed", "avatar"),
                          ("b", ALICE, "signed", "avatar")])
        approvals = [a["proof"]["approval_id"] for a in answers]
        self.assertEqual(len(set(approvals)), 2)
        for view, row, position in (
                (first, answers[0], 0), (second, answers[1], 1)):
            accord = row["signer"]["accord"]
            self.assertEqual(accord["grant"], grant_id)
            self.assertEqual(accord["batch"]["position"], position)
            self.assertEqual(accord["batch"]["count"], 2)
            self.assertEqual(accord["batch"]["digest"], result["list_digest"])
            self.assertEqual(accord["batch"]["message"], message)
            self.assertTrue(decisions.verify_proof(self.db, decisions.get(self.db,
                                                                          view["id"]))[0])
            proof = row["proof"]
            self.assertEqual(proof["standing"]["grant"], grant_id)
            self.assertTrue(storage.of(self.db).grants.live_reservations(
                proof["standing"]["key"]))
        # l'ordre et les options exacts du message sont ceux exécutés
        self.assertEqual(decisions.get(self.db, first["id"])["answer"]["text"], "a")
        self.assertEqual(decisions.get(self.db, second["id"])["answer"]["text"], "b")

    def test_ordre_du_message_et_options_exactes(self):
        first, second = self.ask_many(2)
        verdict, grant_id = self.grant()
        self.assertTrue(verdict.ok, verdict.reason)
        message = self.journal("go batch %d=b %d=a" % (first["id"], second["id"]))
        result = self.run_batch(grant=grant_id, message=message)
        self.assertTrue(result["ok"], result)
        self.assertEqual([decisions.get(self.db, first["id"])["answer"]["option"],
                          decisions.get(self.db, second["id"])["answer"]["option"]],
                         ["b", "a"])

    def test_message_non_explicite_ou_etranger_refuse_sans_reponse(self):
        first, second = self.ask_many(2)
        verdict, grant_id = self.grant()
        self.assertTrue(verdict.ok, verdict.reason)
        cases = [
            ("go batch %d=oui %d=b" % (first["id"], second["id"]), {}),
            ("go batch %d=b %d=b" % (first["id"], first["id"]), {}),
            ("go batch %d=b %d=inconnu" % (first["id"], second["id"]), {}),
            ("go batch %d=b %d=b ?" % (first["id"], second["id"]), {}),
            ("go batch %d=b %d=b" % (first["id"], second["id"]), {"author": BOB}),
            ("go batch %d=b %d=b" % (first["id"], second["id"]),
             {"agent": "autre-avatar"}),
        ]
        for text, kw in cases:
            with self.subTest(text=text, kw=kw):
                if kw.get("agent"):
                    entry = storage.of(self.db).conversations.append(
                        agent=kw["agent"], session=None, turn=None, kind="human_message",
                        author=ALICE, text=text, truncated=False, meta={},
                        event_id=None, project="ameesh", lot=None, thread_text=None)
                    ref = {"agent": kw["agent"], "seq": int(entry["seq"])}
                else:
                    ref = self.journal(text, **kw)
                with self.assertRaises(DecisionError):
                    self.run_batch(grant=grant_id, message=ref)
                self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")
                self.assertEqual(decisions.get(self.db, second["id"])["state"], "pending")

    def test_message_trop_ancien_refuse(self):
        first = self.ask_many(1)[0]
        verdict, grant_id = self.grant()
        self.assertTrue(verdict.ok, verdict.reason)
        message = self.journal("go batch %d=a" % first["id"])
        self.db.execute("UPDATE conversation_log SET created_at = now() - interval '25 hours' "
                        "WHERE agent = %s AND seq = %s", (AVATAR, message["seq"]))
        with self.assertRaises(DecisionError):
            self.run_batch(grant=grant_id, message=message)
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")

    def test_aucun_mandat_implicite_et_grant_refuse(self):
        first = self.ask_many(1)[0]
        message = self.journal("go batch %d=a" % first["id"])
        before = self.grant_count()
        with self.assertRaises(DecisionError) as caught:
            self.run_batch(grant=999, message=message)
        self.assertIn("never creates a mandate", str(caught.exception))
        self.assertEqual(self.grant_count(), before)
        # un mandat d'une autre operation ou d'un autre humain ne couvre pas
        verdict, grant_id = self.grant()
        self.assertTrue(verdict.ok, verdict.reason)
        self.db.execute("UPDATE standing_approvals SET approver = %s WHERE id = %s",
                        (BOB, grant_id))
        with self.assertRaises(DecisionError):
            self.run_batch(grant=grant_id, message=message)
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")

    def test_decision_cle_ou_provenance_jamais_couverte_par_grant(self):
        first = self.ask_many(1, key_provenance=True)[0]
        verdict, grant_id = self.grant()
        self.assertTrue(verdict.ok, verdict.reason)
        message = self.journal("go batch %d=a" % first["id"])
        with self.assertRaises(DecisionError) as caught:
            self.run_batch(grant=grant_id, message=message)
        self.assertIn("owner key or a provenance", str(caught.exception))
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")

    def test_arret_sur_refus_les_reponses_unitaires_deja_faites_restent(self):
        first, second, third = self.ask_many(3)
        verdict, grant_id = self.grant()
        self.assertTrue(verdict.ok, verdict.reason)
        # la deuxième décision est déjà close autrement : refus au milieu
        self.answer(second["id"], "a", key_path=self.private)
        message = self.journal("go batch %d=a %d=b %d=a"
                               % (first["id"], second["id"], third["id"]))
        result = self.run_batch(grant=grant_id, message=message)
        self.assertFalse(result["ok"])
        self.assertEqual([r["decision"] for r in result["results"]], [first["id"]])
        self.assertEqual(result["stopped"]["decision"], second["id"])
        self.assertEqual(result["stopped"]["position"], 1)
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "answered")
        self.assertEqual(decisions.get(self.db, second["id"])["answer"]["option"], "a")
        self.assertEqual(decisions.get(self.db, third["id"])["state"], "pending")

    def test_sans_cle_refuse(self):
        first = self.ask_many(1)[0]
        verdict, grant_id = self.grant()
        self.assertTrue(verdict.ok, verdict.reason)
        message = self.journal("go batch %d=a" % first["id"])
        with self.assertRaises(DecisionError):
            self.run_batch(grant=grant_id, message=message, key=False)
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")


class AccordBatchTest(BatchBase):
    def test_accords_individuels_par_reference_dans_l_ordre(self):
        first, second = self.ask_many(2)
        go_first = self.mandate("go %d a" % first["id"])
        go_second = self.mandate("go %d b" % second["id"])
        result = self.run_batch(accords=[go_first, go_second])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["mode"], "accords")
        self.assertEqual(result["ordered"],
                         [{"decision": first["id"], "option": "a"},
                          {"decision": second["id"], "option": "b"}])
        answers = [decisions.get(self.db, first["id"])["answer"],
                   decisions.get(self.db, second["id"])["answer"]]
        for view, answer_, ref, position in (
                (first, answers[0], go_first, 0),
                (second, answers[1], go_second, 1)):
            accord = answer_["signer"]["accord"]
            self.assertEqual((accord["agent"], accord["seq"]),
                             (AVATAR, ref["seq"]))
            self.assertEqual(accord["batch"]["position"], position)
            self.assertEqual(accord["batch"]["count"], 2)
            self.assertEqual(accord["batch"]["digest"], result["list_digest"])
            self.assertEqual(answer_["by"], ALICE)
            self.assertEqual(answer_["signer"]["by"], "avatar")
            self.assertTrue(decisions.verify_proof(
                self.db, decisions.get(self.db, view["id"]))[0])
        claims = self.db.query("SELECT agent, seq, kind, ref FROM accord_claims "
                               "ORDER BY seq")
        self.assertEqual([(c["agent"], c["seq"], c["kind"]) for c in claims],
                         [(AVATAR, go_first["seq"], "decision"),
                          (AVATAR, go_second["seq"], "decision")])
        # rejouer le même batch est idempotent : aucune seconde signature
        approvals = self.db.query("SELECT count(*) AS n FROM mesh_approvals")[0]["n"]
        replay = self.run_batch(accords=[go_first, go_second])
        self.assertTrue(replay["ok"])
        self.assertTrue(all(row["replayed"] for row in replay["results"]))
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM mesh_approvals")[0]["n"],
                         approvals)

    def test_accord_individuel_doit_nommer_une_seule_option_exacte(self):
        first = self.ask_many(1)[0]
        outcome = self.mandate("go %d a b" % first["id"])
        with self.assertRaises(DecisionError):
            self.run_batch(accords=[outcome])
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")
        # une question n'est pas un accord
        question = self.mandate("go %d a ?" % first["id"])
        with self.assertRaises(DecisionError):
            self.run_batch(accords=[question])
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")

    def test_accord_etranger_ou_d_une_autre_session_refuse(self):
        first = self.ask_many(1)[0]
        foreign = self.mandate("go %d a" % first["id"])  # AVATAR journal, human ALICE
        bob_go = self.journal("go %d a" % first["id"], author=BOB)
        other_agent = self.journal("go %d a" % first["id"], agent="autre-avatar")
        for ref in (bob_go, other_agent):
            with self.subTest(ref=ref):
                with self.assertRaises(DecisionError):
                    self.run_batch(accords=[ref])
                self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")
        # le même accord ne couvre pas deux décisions ni ne se cite deux fois
        second = self.ask_many(1)[0]
        with self.assertRaises(DecisionError):
            self.run_batch(accords=[foreign, foreign])
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")
        self.assertEqual(decisions.get(self.db, second["id"])["state"], "pending")

    def test_message_go_sans_identifiant_de_decision_refuse(self):
        first = self.ask_many(1)[0]
        go = self.mandate("go a %d" % first["id"])
        with self.assertRaises(DecisionError):
            self.run_batch(accords=[go])
        self.assertEqual(decisions.get(self.db, first["id"])["state"], "pending")


class SessionGuardTest(BatchBase):
    def test_batch_avatar_garde_les_controles_de_session(self):
        with mock.patch.object(decisions, "agent_session_reason", return_value=None):
            with self.assertRaises(DecisionError):
                decisions.batch_avatar(self.cfg, self.db)
        with mock.patch.object(decisions, "agent_session_reason", return_value="agent"), \
                mock.patch.dict(os.environ, {"AGENT_MAIL_NAME": AVATAR}):
            with mock.patch.object(decisions, "avatar_human", return_value=None):
                with self.assertRaises(DecisionError):
                    decisions.batch_avatar(self.cfg, self.db)
            with mock.patch.object(decisions, "avatar_human", return_value=ALICE):
                self.assertEqual(decisions.batch_avatar(self.cfg, self.db),
                                 (ALICE, AVATAR))

    def test_cli_batch_relie_grant_message_et_accords(self):
        fake = mock.MagicMock()
        fake.close.return_value = None
        result = {"ok": True, "ordered": [], "list_digest": "x" * 64, "results": [],
                  "mode": "grant", "agent": AVATAR, "human": ALICE}
        with mock.patch.object(decisions, "_open", return_value=fake), \
                mock.patch.object(decisions, "batch_avatar",
                                  return_value=(ALICE, AVATAR)), \
                mock.patch.object(decisions, "batch", return_value=result) as ran:
            with contextlib.redirect_stdout(io.StringIO()):
                code = decisions.cmd_batch(self.cfg, [
                    "--key", self.private, "--grant", "7", "--message", "bureau#4"])
            self.assertEqual(code, 0)
            kwargs = ran.call_args.kwargs
            self.assertEqual(kwargs["grant"], 7)
            self.assertEqual(kwargs["message"], {"agent": AVATAR, "seq": 4})
            self.assertEqual(kwargs["accords"], [])
        with mock.patch.object(decisions, "_open", return_value=fake), \
                mock.patch.object(decisions, "batch_avatar",
                                  return_value=(ALICE, AVATAR)), \
                mock.patch.object(decisions, "batch", return_value=result) as ran:
            with contextlib.redirect_stdout(io.StringIO()):
                code = decisions.cmd_batch(self.cfg, [
                    "--key", self.private, "--accord", "bureau#2", "--accord", "bureau#3"])
            self.assertEqual(code, 0)
            self.assertEqual(ran.call_args.kwargs["accords"],
                             [{"agent": AVATAR, "seq": 2}, {"agent": AVATAR, "seq": 3}])
            self.assertIsNone(ran.call_args.kwargs["grant"])
        with self.assertRaises(DecisionError):
            decisions.cmd_batch(self.cfg, ["--key", self.private, "--grant", "7"])
        with self.assertRaises(DecisionError):
            decisions.cmd_batch(self.cfg, ["--key", self.private,
                                           "--grant", "7", "--message", "bureau#4",
                                           "--accord", "bureau#2"])
