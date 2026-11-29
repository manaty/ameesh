# SPDX-License-Identifier: AGPL-3.0-only
"""#8540 : un lot enrôlé dans un paquet de train en CI n'est pas `qa_merge`.

Témoin du 29/11 à 09:15Z : #8528 (Nexlink, docs) était l'unique membre du
paquet du train `nexlink:develop` en CI (révision 1212, tête 9e79365a,
enrôlement 07:09Z, reçu `packet` de la ligne de file) ; `debit --check`
sortait 2 en le classant « en attente du paquet » et prescrivait de relancer
le pilote pour le paquet de 12:00. L'adhésion se lit au reçu `packet` de la
file (#3560), jamais dans une note de journal ; la phase centrale du document
du train dit si le porteur porte encore.

Un train `paused` (CI rouge, interaction), `draining` (issue terminale
seulement), `invalidated`, `landed` ou `empty` ne porte plus ses membres : leur
ligne `qa_merge` revient, comme pour un porteur en retenue (#7445). Une ligne
de file éjectée, sans reçu `packet`, d'une autre génération ou d'une autre tête
gelée ne prouve pas l'adhésion au paquet examiné.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from ameesh import debit, registry, storage, work

from .support import PgTestCase

T = 1794186000.0            # 2026-11-09 01:00:00Z
H = 3600.0
SHA = "a" * 40
OTHER = "b" * 40
GENERATION = 546


def mark(ident, freeze_id, names):
    return "review-designation:%d:%d: %s" % (
        ident, freeze_id,
        json.dumps({"reviewers": [{"name": n} for n in names]}))


def qa_row(report, lot):
    return next(row for row in report["qa"] if row["lot"] == lot)


def kinds(report):
    return [(row["lot"], row["kind"]) for row in report["slow_waits"]]


class TrainPacketTest(PgTestCase):
    """Le train est un porteur ouvert tant que sa phase porte encore."""

    def setUp(self):
        super().setUp()
        # PgTestCase tronque les lots et leurs dépendances ; les trains, la
        # file et les baux sont des tables indépendantes du même schéma.
        self.db.execute(
            "TRUNCATE integration_trains, integration_train_fires,"
            " integration_train_queue_receipts, merge_queue, merge_locks")
        for name, harness in (("auteur", "deepseek"), ("relecteur", "claude")):
            registry.upsert(self.db, name, harness=harness, host=self.cfg.host)
        self.lot = work.add(self.db, title="membre du train nexlink",
                            assignee="auteur", app="nexlink",
                            branch="agent/auteur-8528", branch_target="develop",
                            actor="auteur")
        self.lot_id = int(self.lot["id"])
        for state in ("build", "qa"):
            work.move(self.db, self.lot_id, state, actor="auteur")
        self.db.execute(
            "INSERT INTO work_item_milestones"
            " (id, work_item_id, kind, at, sha, actor, verdict, note)"
            " VALUES (8540001, %s, 'frozen', to_timestamp(%s), %s, 'auteur',"
            " NULL, '')", (self.lot_id, T - 6 * H, SHA))
        self.db.execute(
            "INSERT INTO work_item_milestones"
            " (id, work_item_id, kind, at, sha, actor, verdict, note)"
            " VALUES (8540002, %s, 'verdict', to_timestamp(%s), %s,"
            " 'relecteur', 'ok', '')", (self.lot_id, T - 5 * H, SHA))
        self.db.execute(
            "INSERT INTO work_item_events"
            " (work_item_id, state, note, actor, created_at)"
            " VALUES (%s, 'qa', %s, 'ameesh', to_timestamp(%s))",
            (self.lot_id, mark(self.lot_id, 8540001, ["relecteur"]),
             T - 6 * H))
        self.db.execute(
            "INSERT INTO merge_locks (target, owner, epoch, expires_at)"
            " VALUES ('nexlink:develop', NULL, 1, NULL)")
        self.phase = "ci"
        self.member_sha = SHA
        self.member_generation = GENERATION
        self.write_train()
        self.write_queue()

    def write_train(self, *, phase=None, document=None):
        if phase is not None:
            self.phase = phase
        if document is None:
            document = {
                "schema": "ameesh-train/1",
                "source": "github.com/manaty/nexlink",
                "target": "develop",
                "phase": self.phase,
                "revision": 1212,
                "started_ts": T,
                "plan": {
                    "id": "e" * 64,
                    "base": OTHER,
                    "head": "c" * 40,
                    "created_ts": T,
                    "members": [{
                        "work_item_id": self.lot_id,
                        "branch": "agent/auteur-8528",
                        "generation": self.member_generation,
                        "frozen_sha": self.member_sha,
                        "frozen_id": 8540001,
                    }],
                },
            }
        self.db.execute(
            "INSERT INTO integration_trains (target_key, revision, document)"
            " VALUES ('nexlink:develop', 1212, %s::jsonb)"
            " ON CONFLICT (target_key) DO UPDATE"
            " SET revision = excluded.revision, document = excluded.document",
            (json.dumps(document),))

    def write_queue(self, *, state="queued", packet=True,
                    generation=GENERATION, sha=SHA):
        self.db.execute(
            "INSERT INTO merge_queue"
            " (work_item_id, target, frozen_sha, state, source, queued_by,"
            "  frozen_id, generation)"
            " VALUES (%s, 'develop', %s, %s, 'github.com/manaty/nexlink',"
            "         'train:runner', 8540001, %s)"
            " ON CONFLICT (work_item_id) DO UPDATE"
            " SET target = excluded.target, frozen_sha = excluded.frozen_sha,"
            "     state = excluded.state, source = excluded.source,"
            "     generation = excluded.generation, frozen_id = excluded.frozen_id",
            (self.lot_id, sha, state, generation))
        if packet:
            self.db.execute(
                "INSERT INTO integration_train_queue_receipts"
                " (work_item_id, generation, frozen_id, kind)"
                " VALUES (%s, %s, 8540001, 'packet')"
                " ON CONFLICT (work_item_id, generation, kind) DO NOTHING",
                (self.lot_id, generation))
        else:
            self.db.execute(
                "DELETE FROM integration_train_queue_receipts"
                " WHERE work_item_id = %s", (self.lot_id,))

    def read(self):
        return debit.read(self.db, cfg=self.cfg, now=T, wait_s=2 * H,
                          jobs=False, canons=[])

    def test_membre_du_train_en_ci_n_est_pas_qa_merge(self):
        report = self.read()
        self.assertNotIn((self.lot_id, "qa_merge"), kinds(report))
        row = qa_row(report, self.lot_id)
        self.assertEqual(row["in_packet"], GENERATION)
        self.assertEqual(row["in_train"], "nexlink:develop")
        self.assertEqual(report["totals"]["in_packet"], 1)
        self.assertEqual(report["slow_waits"], [])

    def test_les_phases_qui_portent_encore_gardent_le_membre(self):
        for phase in ("composing", "publishing", "ci-intent", "ci", "ready",
                      "promoting"):
            with self.subTest(phase=phase):
                self.write_train(phase=phase)
                report = self.read()
                self.assertNotIn((self.lot_id, "qa_merge"), kinds(report))
                self.assertEqual(qa_row(report, self.lot_id)["in_train"],
                                 "nexlink:develop")

    def test_les_phases_terminales_rendent_la_ligne(self):
        # #7445 : un porteur en retenue ne porte plus ses membres ; un train
        # en pause l'est aussi (CI rouge ou interaction, aucun paquet ne part).
        for phase in ("paused", "draining", "invalidated", "landed", "empty"):
            with self.subTest(phase=phase):
                self.write_train(phase=phase)
                report = self.read()
                self.assertIn((self.lot_id, "qa_merge"), kinds(report))
                self.assertNotIn("in_packet", qa_row(report, self.lot_id))
                self.assertNotIn("in_train", qa_row(report, self.lot_id))

    def test_un_membre_ejecte_de_la_file_ne_porte_plus(self):
        self.write_queue(state="ejected")
        report = self.read()
        self.assertIn((self.lot_id, "qa_merge"), kinds(report))
        self.assertNotIn("in_packet", qa_row(report, self.lot_id))

    def test_une_ligne_de_file_sans_recu_packet_n_est_pas_un_train(self):
        # #3560 : `packet_allocated` est le reçu typé ; une note ou une ligne
        # de file ordinaire ne prouve pas l'enrôlement.
        self.write_queue(packet=False)
        report = self.read()
        self.assertIn((self.lot_id, "qa_merge"), kinds(report))
        self.assertNotIn("in_packet", qa_row(report, self.lot_id))

    def test_une_autre_generation_ou_tete_ne_prouve_pas_l_adhesion(self):
        self.member_generation = GENERATION + 1
        self.write_train()
        report = self.read()
        self.assertIn((self.lot_id, "qa_merge"), kinds(report))

        self.member_generation = GENERATION
        self.member_sha = OTHER
        self.write_train()
        report = self.read()
        self.assertIn((self.lot_id, "qa_merge"), kinds(report))

    def test_une_lecture_des_trains_en_echec_laisse_la_ligne_revenir(self):
        ops = storage.of(self.db).work
        with mock.patch.object(type(ops), "train_states",
                               side_effect=RuntimeError("train table down")):
            report = self.read()
        self.assertIn((self.lot_id, "qa_merge"), kinds(report))
        self.assertNotIn("in_packet", qa_row(report, self.lot_id))
        self.assertTrue(any("integration trains unreadable" in text
                            for text in report["unreadable"]), report["unreadable"])

    def test_un_plan_sans_membre_ou_sans_phase_ne_prouve_rien(self):
        for document in ({"phase": "ci"},
                         {"phase": "ci", "plan": {"members": [{"work_item_id":
                          self.lot_id}]}},
                         {"plan": {"members": [{"work_item_id": self.lot_id,
                                                "generation": GENERATION,
                                                "frozen_sha": SHA}]}}):
            with self.subTest(document=sorted(document)):
                self.write_train(document=document)
                report = self.read()
                self.assertIn((self.lot_id, "qa_merge"), kinds(report))


if __name__ == "__main__":
    unittest.main()
