# SPDX-License-Identifier: AGPL-3.0-only
"""#10256 — un tour achevé sans aucun jeton (harnais qui sort 0 sur un compte
sans crédit) ne solde pas son courrier : ses messages non passifs (demandes,
alertes, désignations) redeviennent non lus, signalés « re-livrés » ; de même
quand l'usage du tour est absent ; un tour qui a consommé des jetons solde
comme avant.
"""
from __future__ import annotations

import dataclasses
import json
import os
import unittest
from unittest import mock

from ameesh import adapters, auth_failure, mail, registry
from ameesh.runner import AgentWorker, Runner

from .support import FAKEBIN, PgTestCase

ZERO = json.dumps({"input_tokens": 0, "output_tokens": 0})
#: le tour de l'incident (impl-11, 10/12 22:14) : `turn.failed` 401 sans
#: usage ni réponse, sortie 0 ; refus du compte fournisseur
ECHEC_MUET = {"AMEESH_TEST_TURN_FAILED":
              "workspace routing discovery unauthorized (401)",
              "AMEESH_TEST_EXIT": "0"}


class ZeroTokenTurnTest(PgTestCase):
    def _worker(self, name: str, harness: str = "codex"):
        cfg = dataclasses.replace(self.cfg, interrupt_senders=())
        runner = Runner(cfg, self.db, once=True)
        runner.event_coalesce = 0.0
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, harness, cwd=cwd)
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return worker

    def _compte_sain(self):
        """La sentinelle rend le compte codex sain (fin du blocage 401)."""
        auth_failure.report(self.db, self.cfg.host, "codex", "", "healthy",
                            source="sentinel")

    def _env(self, **extra):
        env = {"AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log}
        env.update(extra)
        return mock.patch.dict(os.environ, env, clear=False)

    def test_zero_token_turn_requeues_its_request(self):
        worker = self._worker("vide")
        rid = mail.send(self.db, "orch", "vide", "Review request: lot #1",
                        kind="request")
        spec = worker.pick()
        self.assertEqual(spec["ids"], [rid])
        with self._env(**ECHEC_MUET):
            self.assertFalse(worker.run_turn(spec))
        row = mail.get(self.db, rid)
        self.assertIsNone(row["delivered_ts"])
        self.assertEqual(row["status"], "pending")
        self.assertTrue(mail.maybe_redelivered(row))
        self._compte_sain()
        # le tour suivant, qui consomme des jetons, la reçoit « re-livrée »
        # et la solde
        spec = worker.pick()
        self.assertEqual(spec["ids"], [rid])
        self.assertIn("re-delivered", spec["prompt"])
        with self._env():
            self.assertTrue(worker.run_turn(spec))
        self.assertIsNotNone(mail.get(self.db, rid)["delivered_ts"])
        self.assertEqual(mail.unread(self.db, "vide"), [])

    def test_zero_token_turn_requeues_non_passive_kinds_only(self):
        worker = self._worker("alerte")
        aid = mail.send(self.db, "slo", "alerte", "SLO alert: lot #2 late")
        rid = mail.send(self.db, "orch", "alerte", "Review request: lot #2",
                        kind="request")
        pid = mail.send(self.db, "orch", "alerte", "copy for information",
                        payload={"info": True})
        spec = worker.pick()
        self.assertEqual(sorted(spec["ids"]), sorted([aid, rid, pid]))
        with self._env(**ECHEC_MUET):
            worker.run_turn(spec)
        self._compte_sain()
        for mid in (aid, rid):
            row = mail.get(self.db, mid)
            self.assertIsNone(row["delivered_ts"], mid)
            self.assertTrue(mail.maybe_redelivered(row), mid)
        # le passif n'ouvre pas de tour et n'est pas compté par la mesure :
        # il reste remis, hors de la remise en attente
        self.assertIsNotNone(mail.get(self.db, pid)["delivered_ts"])
        spec = worker.pick()
        self.assertIn(aid, spec["ids"])
        self.assertIn(rid, spec["ids"])

    def test_silent_exit_zero_is_not_an_effective_turn(self):
        # harnais qui sort 0 sans aucun événement : le tour n'est pas effectif
        # pour le worker (échec rapide, L48 : retombée puis arrêt de la
        # série), sa demande repart en attente ; deux tours de suite, sans
        # que la demande soit jamais soldée
        worker = self._worker("muet0")
        rid = mail.send(self.db, "orch", "muet0", "Review request: lot #5",
                        kind="request")
        for tour in (1, 2):
            spec = worker.pick()
            self.assertEqual(spec["ids"], [rid], tour)
            worker.fast_failure = False
            with self._env(AMEESH_TEST_CODEX_SILENT="1"):
                self.assertFalse(worker.run_turn(spec), tour)
            self.assertTrue(worker.fast_failure, tour)
            row = mail.get(self.db, rid)
            self.assertIsNone(row["delivered_ts"], tour)
            self.assertEqual(row["status"], "pending", tour)
            self.assertTrue(mail.maybe_redelivered(row), tour)
        # un harnais qui répond ensuite la solde
        spec = worker.pick()
        with self._env():
            self.assertTrue(worker.run_turn(spec))
        self.assertIsNotNone(mail.get(self.db, rid)["delivered_ts"])

    def test_claude_error_result_without_call_requeues_its_request(self):
        # un refus fournisseur Claude avant tout appel au modèle : `result`
        # `is_error` non vide, usage nul ; son texte est le canal d'erreur du
        # CLI, pas une réponse : la demande repart en attente
        worker = self._worker("refus-claude", harness="claude")
        rid = mail.send(self.db, "orch", "refus-claude",
                        "Review request: lot #6", kind="request")
        spec = worker.pick()
        with self._env(AMEESH_TEST_CLAUDE_NO_CALL="1", AMEESH_TEST_IS_ERROR="1",
                       AMEESH_TEST_RESULT="Claude AI usage limit reached",
                       AMEESH_TEST_EXIT="1"):
            self.assertFalse(worker.run_turn(spec))
        row = mail.get(self.db, rid)
        self.assertIsNone(row["delivered_ts"])
        self.assertEqual(row["status"], "pending")
        self.assertTrue(mail.maybe_redelivered(row))

    def test_claude_result_alone_is_not_a_model_answer(self):
        # B cx2 #252055 : un `result` non `is_error`, non vide et hors
        # signatures de refus, sans aucun message de l'assistant, à 0/0 : le
        # récapitulatif du CLI ne prouve aucun appel au modèle
        worker = self._worker("resultat-seul", harness="claude")
        rid = mail.send(self.db, "orch", "resultat-seul",
                        "Review request: lot #8", kind="request")
        spec = worker.pick()
        with self._env(AMEESH_TEST_CLAUDE_NO_CALL="1",
                       AMEESH_TEST_RESULT="Done: everything is in order."):
            worker.run_turn(spec)
        row = mail.get(self.db, rid)
        self.assertIsNone(row["delivered_ts"])
        self.assertTrue(mail.maybe_redelivered(row))

    def test_model_message_provenance(self):
        # B cx2 #252055 : l'adaptateur ne marque `model_message` que sur un
        # message du modèle du fil principal, jamais sur le `result` du CLI
        claude = adapters.ClaudeStream()
        self.assertNotIn("model_message", claude.parse_event(
            {"type": "result", "result": "Done", "is_error": False}))
        self.assertEqual(claude.parse_event(
            {"type": "assistant", "parent_tool_use_id": None,
             "message": {"content": [{"type": "text", "text": "ok"}]}}
        )["model_message"], "ok")
        self.assertNotIn("model_message", claude.parse_event(
            {"type": "assistant", "parent_tool_use_id": "outil-1",
             "message": {"content": [{"type": "text", "text": "sous-agent"}]}}))
        self.assertNotIn("model_message", claude.parse_event(
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t", "name": "x", "input": {}}]}}))
        self.assertEqual(adapters.CodexStream().parse_event(
            {"type": "item.completed",
             "item": {"type": "agent_message", "text": "ok"}})["model_message"], "ok")

    def test_provider_error_text_as_answer_requeues_its_request(self):
        # auditeur (11/12), témoin négatif : un harnais qui sort 0 avec, pour
        # seule « réponse », le texte d'erreur de crédit ou 401 re-livre
        for nom, texte in (
                ("credit", "You exceeded your current quota, please check "
                           "your plan and billing details"),
                ("auth401", "401 Unauthorized: Your authentication token has "
                            "expired. Please try refreshing it.")):
            worker = self._worker("texte-" + nom)
            rid = mail.send(self.db, "orch", "texte-" + nom,
                            "Review request: lot #7", kind="request")
            spec = worker.pick()
            with self._env(AMEESH_TEST_CODEX_USAGE=ZERO,
                           AMEESH_TEST_MESSAGES=json.dumps([texte])):
                self.assertFalse(worker.run_turn(spec), nom)
            row = mail.get(self.db, rid)
            self.assertIsNone(row["delivered_ts"], nom)
            self.assertEqual(row["status"], "pending", nom)
            self.assertTrue(mail.maybe_redelivered(row), nom)

    def test_other_failure_without_token_requeues_its_mail(self):
        # B dev3 #53394 : un échec générique du harnais, 0/0 sans réponse du
        # modèle, re-livre aussi ses messages non passifs (alerte comprise) ;
        # le worker le cadence comme tout échec (L48), sans boucle serrée
        worker = self._worker("panne")
        aid = mail.send(self.db, "slo", "panne", "SLO alert: lot #4 late")
        rid = mail.send(self.db, "orch", "panne", "Review request: lot #4",
                        kind="request")
        spec = worker.pick()
        with self._env(AMEESH_TEST_TURN_FAILED="stream closed before any answer"):
            self.assertFalse(worker.run_turn(spec))
        for mid in (aid, rid):
            row = mail.get(self.db, mid)
            self.assertIsNone(row["delivered_ts"], mid)
            self.assertTrue(mail.maybe_redelivered(row), mid)

    def test_core_interruption_without_token_requeues_any_kind(self):
        # B dev3 #53394 : coupé par le cœur à 0/0, une alerte non passive
        # repart en attente comme la demande (#7673 ne remettait que celle-ci)
        worker = self._worker("coupe")
        aid = mail.send(self.db, "slo", "coupe", "SLO alert: lot #8 late")
        rid = mail.send(self.db, "orch", "coupe", "Review request: lot #8",
                        kind="request")
        spec = worker.pick()
        with self._env(AMEESH_TEST_CODEX_SILENT="1"), \
                mock.patch.object(worker, "_core_interruption",
                                  return_value="runner shutdown"):
            self.assertFalse(worker.run_turn(spec))
        for mid in (aid, rid):
            row = mail.get(self.db, mid)
            self.assertIsNone(row["delivered_ts"], mid)
            self.assertTrue(mail.maybe_redelivered(row), mid)

    def test_absent_measure_requeues_its_request(self):
        worker = self._worker("muet")
        rid = mail.send(self.db, "orch", "muet", "Review request: lot #3",
                        kind="request")
        spec = worker.pick()
        # comptabilité du tour non écrite (en échec ou suspendue), et aucune
        # réponse du modèle au flux du tour
        with self._env(AMEESH_TEST_CODEX_SILENT="1"), \
                mock.patch.object(AgentWorker, "_compta_ecrit",
                                  return_value=False):
            worker.run_turn(spec)
        row = mail.get(self.db, rid)
        self.assertIsNone(row["delivered_ts"])
        self.assertTrue(mail.maybe_redelivered(row))

    def test_absent_measure_with_answer_settles_its_request(self):
        # B dev3 #53422 (P2) : mesure absente, mais le flux du tour porte une
        # réponse du modèle : effectif (le critère excepte aussi ce cas)
        worker = self._worker("muet-repond")
        rid = mail.send(self.db, "orch", "muet-repond", "question",
                        kind="request")
        spec = worker.pick()
        with self._env(), \
                mock.patch.object(AgentWorker, "_compta_ecrit",
                                  return_value=False):
            worker.run_turn(spec)
        self.assertIsNotNone(mail.get(self.db, rid)["delivered_ts"])

    def test_resident_answer_proves_a_zero_token_turn(self):
        # B dev3 #53422 : un résident à usage non natif (ACP, Codex
        # app-server) écrit au flux un JSON-RPC brut sans message lisible ;
        # sa réponse vient du pilote (`TurnResult.final`)
        from types import SimpleNamespace
        from ameesh import resident
        worker = self._worker("resident")
        worker._turn_id = "turn-r"
        rp = SimpleNamespace(driver=SimpleNamespace(protocol="acp"))
        worker._resident_usage_final(
            rp, resident.TurnResult(status=resident.COMPLETED, final="ok",
                                    usage={}))
        worker._turn_tokens = ("turn-r", 0, 0, False)
        self.assertEqual(worker._zero_token_turn({"turn_id": "turn-r"}), "")
        # sans réponse, en échec, ou un texte de refus : sans effet
        for fin in (
                resident.TurnResult(status=resident.COMPLETED, final="",
                                    usage={}),
                resident.TurnResult(status=resident.FAILED, final="ok",
                                    error="boom", usage={}),
                resident.TurnResult(status=resident.COMPLETED,
                                    final="You exceeded your current quota",
                                    usage={})):
            worker._resident_usage_final(rp, fin)
            self.assertEqual(worker._zero_token_turn({"turn_id": "turn-r"}),
                             "turn without any token", fin)
        # la réponse d'un autre tour n'est pas celle de ce tour
        worker._resident_usage_final(
            rp, resident.TurnResult(status=resident.COMPLETED, final="ok",
                                    usage={}))
        worker._turn_tokens = ("turn-s", 0, 0, False)
        self.assertEqual(worker._zero_token_turn({"turn_id": "turn-s"}),
                         "turn without any token")

    def test_mediated_executor_keeps_its_outcome(self):
        worker = self._worker("relais")
        worker._turn_tokens = None
        with mock.patch.object(worker.runner, "mediated", True, create=True):
            self.assertEqual(worker._zero_token_turn({"turn_id": "t"}), "")

    def test_turn_with_tokens_settles_its_request(self):
        worker = self._worker("plein")
        rid = mail.send(self.db, "orch", "plein", "question", kind="request")
        spec = worker.pick()
        with self._env():
            self.assertTrue(worker.run_turn(spec))
        self.assertIsNotNone(mail.get(self.db, rid)["delivered_ts"])
        self.assertEqual(mail.unread(self.db, "plein"), [])

    def test_zero_usage_without_answer_requeues_its_request(self):
        # B cx2 #251977 : un événement d'usage à 0/0 sans réponse finale ne
        # prouve pas la lecture ; le tour achevé (sortie 0) n'est pas effectif
        worker = self._worker("nul")
        rid = mail.send(self.db, "orch", "nul", "Review request: lot #5",
                        kind="request")
        spec = worker.pick()
        with self._env(AMEESH_TEST_CODEX_USAGE=ZERO, AMEESH_TEST_MESSAGES="[]"):
            worker.run_turn(spec)
        row = mail.get(self.db, rid)
        self.assertIsNone(row["delivered_ts"])
        self.assertTrue(mail.maybe_redelivered(row))

    def test_measured_zero_with_answer_settles_its_request(self):
        # un fil repris au cumul inchangé (ou un banc sans compteur) rend 0
        # jeton, mais son flux porte une réponse finale non vide : effectif
        worker = self._worker("repris")
        rid = mail.send(self.db, "orch", "repris", "question", kind="request")
        spec = worker.pick()
        with self._env(AMEESH_TEST_CODEX_USAGE=ZERO):
            self.assertTrue(worker.run_turn(spec))
        self.assertIsNotNone(mail.get(self.db, rid)["delivered_ts"])
        self.assertEqual(mail.unread(self.db, "repris"), [])

    def test_measure_of_another_turn_is_not_used(self):
        worker = self._worker("autre")
        worker._turn_tokens = ("turn-old", 0, 0, False)
        # la mesure d'un autre tour n'est pas celle de ce tour : usage absent
        self.assertEqual(worker._zero_token_turn({"turn_id": "turn-new"}),
                         "turn without any token measure")
        self.assertEqual(worker._zero_token_turn({"turn_id": "turn-old"}),
                         "turn without any token")
        worker._turn_tokens = None
        self.assertEqual(worker._zero_token_turn({"turn_id": "turn-old"}),
                         "turn without any token measure")
        worker._turn_tokens = ("turn-old", 0, 3, True)
        self.assertEqual(worker._zero_token_turn({"turn_id": "turn-old"}), "")
        # 0 mesuré, mais le flux du tour a rendu un usage ou une réponse
        worker._turn_tokens = ("turn-old", 0, 0, True)
        self.assertEqual(worker._zero_token_turn({"turn_id": "turn-old"}), "")


if __name__ == "__main__":
    unittest.main()
