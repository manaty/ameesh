# SPDX-License-Identifier: AGPL-3.0-only
"""#9886 — un verdict bloquant livré après le regel de sa tête ne réveille plus.

Mesure de l'auditeur (nuit 05→06/12) : des courriers « verdict blocked on
<sha> » déposés sur une tête A restaient en attente (37 à 41 min) et étaient
livrés après le gel d'une tête B. Ils ouvraient alors un tour de 3,5 min pour
rien : A n'était plus la tête gelée, son verdict ne comptait plus.

La règle : un verdict `blocked` dont le courrier cite une tête remplacée par
un gel (sha différent, verdict antérieur) est déposé ou requalifié en
**information** — lu au tour suivant, sans réveil — et porte la marque
« superseded by freeze #n ». Le gel le fait dans sa transaction (les messages
déjà en boîte), et le dépôt le fait pour un courrier écrit après le gel. Un
blocage **reporté** sur la nouvelle tête (#2442) reste actif, comme un
courrier urgent, humain, adressé au pilote, ou un verdict sur la tête gelée
courante.
"""
from __future__ import annotations

import unittest

from ameesh import mail, registry, work
from ameesh.runner import AgentWorker, Runner

from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture


class _NoDesignation:
    """Le hook de gel des témoins : aucune désignation, aucun courrier."""

    def __call__(self, tx, milestone, threads):
        return None


class SupersededVerdictMailTest(_ActivationFixture, PgTestCase):
    def setUp(self):
        super().setUp()
        _mark, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)

    # -- helpers ----------------------------------------------------------
    def _advance(self, text="next"):
        self.repo.write("src/ameesh/mail.py", text + "\n")
        self.frozen = self.repo.commit(text)
        self.receipts(commits=[self.frozen])

    def _block(self, actor="r1", sha=None):
        mark = work.milestone(
            self.db, self.lot, "verdict", sha=sha or self.frozen, actor=actor,
            verdict="blocked", repo=self.repo.root, after_commit=[])
        return mark

    def _mail(self, body=None, sender="r1", recipient="author", **kwargs):
        return mail.send(
            self.db, sender, recipient,
            body if body is not None else
            "#%d relecture, tête %s : verdict blocked enregistré. B sur le "
            "contrôle d'autorité." % (self.lot, self.frozen),
            kind="notify", **kwargs)

    def _row(self, message_id):
        return self.db.query(
            "SELECT * FROM agent_mailbox WHERE id = %s", (int(message_id),))[0]

    def _freeze_next(self, text="next"):
        self._advance(text)
        _mark, out = self.freeze(hook=_NoDesignation())
        return out

    # -- le défaut mesuré -------------------------------------------------
    def test_verdict_sur_une_tete_regelee_devient_info_sans_tour(self):
        message = self._mail()
        self._block()
        self.assertEqual(mail.passive_reason(self._row(message)), "")
        self._freeze_next()
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertEqual(row["payload"]["verdict_superseded_by_freeze"],
                         self._freeze_id())
        self.assertIn("superseded by freeze #%d" % self._freeze_id(),
                      mail.passive_label(row))
        # Aucun tour : le courrier n'est pas actif et `peek` ne le voit plus.
        self.assertEqual(mail.unread_active(self.db, "author"), [])
        runner, worker = self._worker()
        self.assertIsNone(worker.pick())
        # … mais il reste lisible au tour suivant, avec sa marque.
        texte = mail.prompt_for(self.db, [row], kind="mail")[0]
        self.assertIn("information, no action expected", texte)
        self.assertIn("superseded by freeze #%d" % self._freeze_id(), texte)
        self.assertIn("verdict blocked enregistré", texte)

    def test_un_verdict_sur_la_tete_courante_reveille_toujours(self):
        message = self._mail()
        self._block()
        row = self._row(message)
        self.assertIsNone(mail.superseded_block_verdict(self.db, row))
        self.assertEqual(mail.passive_reason(row), "")
        runner, worker = self._worker()
        spec = worker.pick()
        self.assertIsNotNone(spec)
        self.assertEqual(spec["kind"], "mail")
        self.assertIn(int(message), spec["ids"])
        self.assertNotIn("superseded by freeze", spec["prompt"])

    def test_un_regel_de_la_meme_tete_ne_supersede_pas(self):
        message = self._mail()
        self._block()
        # Même tête gelée à nouveau : le verdict reste acquis (#5481).
        self.freeze(hook=_NoDesignation())
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "")
        self.assertIsNone(mail.superseded_block_verdict(self.db, row))

    def test_un_courrier_ecrit_apres_le_gel_est_info_des_le_depot(self):
        self._block()
        old = self.frozen
        self._freeze_next("next")
        message = self._mail("#%d relecture, tête %s : verdict blocked "
                             "enregistré." % (self.lot, old))
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertEqual(row["payload"]["verdict_superseded_by_freeze"],
                         self._freeze_id())
        self.assertIn("superseded by freeze #%d" % self._freeze_id(),
                      mail.passive_label(row))

    def test_urgent_ou_humain_n_est_jamais_requalifie(self):
        self._block()
        old = self.frozen
        self._freeze_next("next")
        body = "#%d relecture, tête %s : verdict blocked enregistré." % (self.lot, old)
        urgent = self._mail(body, payload={"urgent": True})
        human = self._mail(body, payload={"human": True})
        for message in (urgent, human):
            row = self._row(message)
            self.assertEqual(mail.passive_reason(row), "")
            self.assertIsNone(mail.superseded_block_verdict(self.db, row))

    def test_le_courrier_au_pilote_garde_son_reveil(self):
        self._block()
        old = self.frozen
        self._freeze_next("next")
        message = self._mail(
            "#%d relecture, tête %s : verdict blocked enregistré."
            % (self.lot, old), recipient="pilot")
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "")
        self.assertIsNone(mail.superseded_block_verdict(self.db, row))

    def test_un_verdict_bloque_reporté_n_est_pas_périmé(self):
        self._block()
        old = self.frozen
        self._freeze_next("next")
        # Le report #2442 recopie le blocage sur la nouvelle tête après le
        # gel : le courrier de la tête remplacée n'est pas une information
        # périmée, le blocage est encore la tête gelée.
        work.milestone(
            self.db, self.lot, "verdict", sha=self.frozen, actor="r1",
            verdict="blocked", repo=self.repo.root, after_commit=[],
            note="verdict carried: alignment test")
        message = self._mail("#%d relecture, tête %s : verdict blocked "
                             "enregistré." % (self.lot, old))
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "")
        self.assertIsNone(mail.superseded_block_verdict(self.db, row))

    def test_la_tete_revenue_au_verdict_reactive_le_courrier(self):
        # B mty-amh-impl-11 : gel A, verdict bloquant A, gel B, puis retour
        # à A. A est de nouveau la tête courante : le blocage est actif et
        # son courrier, requalifié au gel B, doit être réactivé.
        message = self._mail()
        self._block()
        head_a = self.frozen
        self._freeze_next("next")
        self.assertEqual(mail.passive_reason(self._row(message)), "info")
        self.frozen = head_a
        self.freeze(hook=_NoDesignation())
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "")
        self.assertNotIn("info", row["payload"])
        self.assertNotIn("verdict_superseded_by_freeze", row["payload"])
        self.assertIsNone(mail.superseded_block_verdict(self.db, row))

    def test_un_courrier_en_boite_survit_au_report_du_gel(self):
        # B mty-amh-impl-12 : dans la transaction du gel B, la copie
        # « verdict carried » n'existe pas encore. Le plan du report, lu
        # avant le gel, garde le courrier actif ; une fois la copie écrite,
        # il le reste.
        message = self._mail()
        self._block()
        old = self.frozen
        self._freeze_next("next")
        self.assertEqual(mail.passive_reason(self._row(message)), "info")
        result = mail.reconcile_pending_verdict_mail(
            self.db, self.lot, extra_recipients=("author",),
            carried=(("r1", old),))
        self.assertEqual(result["restored"], [int(message)])
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "")
        self.assertNotIn("verdict_superseded_by_freeze", row["payload"])
        work.milestone(
            self.db, self.lot, "verdict", sha=self.frozen, actor="r1",
            verdict="blocked", repo=self.repo.root, after_commit=[],
            note="verdict carried: alignment test")
        self.assertEqual(mail.passive_reason(self._row(message)), "")
        self.assertIsNone(mail.superseded_block_verdict(
            self.db, self._row(message)))

    def test_le_plan_du_report_nomme_les_blocages_a_conserver(self):
        from ameesh.freeze_gate import _carried_verdict_pairs
        head_a, head_b = "a" * 40, "b" * 40
        plan = {"carried": [
            {"actor": "r1", "verdict": "blocked", "from": head_a},
            {"actor": "r2", "verdict": "ok", "from": head_b},
        ]}
        self.assertEqual(_carried_verdict_pairs(plan), (("r1", head_a),))
        self.assertEqual(_carried_verdict_pairs(None), ())

    # -- le tour ----------------------------------------------------------
    def _freeze_id(self):
        return int(self.db.query(
            "SELECT id FROM work_item_milestones WHERE work_item_id = %s"
            " AND kind = 'frozen' ORDER BY id DESC LIMIT 1", (self.lot,))[0]["id"])

    def _worker(self):
        runner = Runner(self.cfg, self.db, once=True)
        runner.mail_batch = 0.0
        runner.event_coalesce = 0.0
        lease = registry.claim(self.db, "author", runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, "author"), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return runner, worker


if __name__ == "__main__":
    unittest.main()
