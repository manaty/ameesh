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

import threading
import unittest
from unittest import mock

from ameesh import db as db_mod
from ameesh import mail, registry, work
from ameesh.runner import AgentWorker, Runner

from .support import PgTestCase, scaled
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

    # -- les réponses corrélées (B relecteur impl-11) ---------------------
    def _reply(self, body=None, request=900001, sender="r1",
               recipient="author", **kwargs):
        return mail.send(
            self.db, sender, recipient,
            body if body is not None else
            "#%d relecture, tête %s : verdict blocked enregistré. B sur le "
            "contrôle d'autorité." % (self.lot, self.frozen),
            kind="reply", in_reply_to=request, **kwargs)

    def test_une_reponse_ecrite_apres_le_gel_est_info_et_garde_son_fil(self):
        # B impl-11 : une réponse corrélée portait un verdict bloquant sans
        # passer par la classification ; déposée après le gel B, elle restait
        # active et réveillait l'auteur pour une tête remplacée.
        self._block()
        old = self.frozen
        self._freeze_next("next")
        message = self._reply("#%d relecture, tête %s : verdict blocked "
                              "enregistré." % (self.lot, old))
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertEqual(row["in_reply_to"], 900001)
        self.assertEqual(row["payload"]["verdict_superseded_by_freeze"],
                         self._freeze_id())
        self.assertEqual(mail.unread_active(self.db, "author"), [])

    def test_une_reponse_en_boite_avant_le_gel_est_balayee(self):
        # Le balayage du gel examine déjà les réponses : la réponse classée
        # avant le gel B reçoit la marque, sans perdre son fil.
        message = self._reply()
        self._block()
        self.assertEqual(mail.passive_reason(self._row(message)), "")
        self._freeze_next()
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertEqual(row["in_reply_to"], 900001)
        self.assertEqual(row["payload"]["verdict_superseded_by_freeze"],
                         self._freeze_id())

    def test_une_reponse_sur_la_tete_courante_reste_active(self):
        self._block()
        message = self._reply()
        row = self._row(message)
        self.assertEqual(row["in_reply_to"], 900001)
        self.assertEqual(mail.passive_reason(row), "")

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

    # -- la course entre l'envoi et le gel (B relecteur impl-11) ----------
    def _thread(self, name, target):
        """Lance `target(connexion)` dans un fil ; rend fil, résultat, erreurs."""
        result: dict = {}
        errors: list = []

        def run():
            conn = self.connect()
            try:
                result["value"] = target(conn)
            except BaseException as exc:  # noqa: BLE001 - rendu au fil principal
                errors.append(exc)
            finally:
                conn.close()

        thread = threading.Thread(target=run, name=name, daemon=True)
        thread.start()
        return thread, result, errors

    def _freeze_on(self, conn, head):
        return work.milestone(conn, self.lot, "frozen", sha=head,
                              actor="author", on_frozen=_NoDesignation(),
                              after_commit=[])

    def _freeze_short(self, head):
        """Gel borné : il ne doit pas passer tant qu'un envoi tient le lot."""
        conn = self.connect()
        try:
            with conn.transaction() as tx:
                tx.execute("SET LOCAL lock_timeout = '500ms'")
                return self._freeze_on(tx, head)
        finally:
            conn.close()

    def _body(self, head):
        return ("#%d relecture, tête %s : verdict blocked enregistré."
                % (self.lot, head))

    def _locked_send(self, conn, body):
        """Envoi qui échoue si le lot est tenu : prouve qu'il attend le gel."""
        with conn.transaction() as tx:
            tx.execute("SET LOCAL lock_timeout = '500ms'")
            return mail.send(tx, "r1", "author", body, kind="notify",
                             thread=False)

    def _locked_reply(self, conn, body, request=900002):
        """Réponse corrélée qui échoue si le lot est tenu (B impl-11)."""
        with conn.transaction() as tx:
            tx.execute("SET LOCAL lock_timeout = '500ms'")
            return mail.send(tx, "r1", "author", body, kind="reply",
                             in_reply_to=request, thread=False)

    def test_un_envoi_commence_avant_le_gel_ne_lui_echappe_pas(self):
        # L'envoi classifie sur A puis s'arrête avant l'insertion. Le gel B ne
        # peut ni balayer ni committer avant lui : sans le verrou du lot, B
        # aurait balayé une boîte vide et l'envoi aurait inséré actif après.
        self._block()
        head_a = self.frozen
        self._advance("next")
        head_b = self.frozen
        entered, release = threading.Event(), threading.Event()
        real = mail.superseded_block_verdict

        def paused(db, row, *, carried=(), lock=False):
            found = real(db, row, carried=carried, lock=lock)
            if lock and threading.current_thread().name == "sender-9886":
                entered.set()
                self.assertTrue(release.wait(scaled(10.0)))
            return found

        def send(conn):
            return mail.send(conn, "r1", "author", self._body(head_a),
                             kind="notify", thread=False)

        sender = None
        with mock.patch.object(mail, "superseded_block_verdict", paused):
            try:
                sender, sent, errors = self._thread("sender-9886", send)
                self.assertTrue(entered.wait(scaled(10.0)),
                                "l'envoi n'a pas pris le verrou du lot")
                with self.assertRaises(db_mod.DbError) as caught:
                    self._freeze_short(head_b)
                self.assertEqual(caught.exception.sqlstate, "55P03")
            finally:
                release.set()
                if sender is not None:
                    sender.join(scaled(10.0))
        self.assertFalse(sender.is_alive())
        self.assertEqual(errors, [])
        self._freeze_on(self.db, head_b)
        row = self._row(sent["value"])
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertEqual(row["payload"]["verdict_superseded_by_freeze"],
                         self._freeze_id())

    def test_une_reponse_commencee_avant_le_gel_ne_lui_echappe_pas(self):
        # Même course que l'envoi ordinaire, sur le chemin `send_reply` : la
        # réponse classifie sur A puis s'arrête avant son insertion ; le gel B
        # doit l'attendre et la balayer, jamais insérer actif après coup.
        self._block()
        head_a = self.frozen
        self._advance("next")
        head_b = self.frozen
        entered, release = threading.Event(), threading.Event()
        real = mail.superseded_block_verdict

        def paused(db, row, *, carried=(), lock=False):
            found = real(db, row, carried=carried, lock=lock)
            if lock and threading.current_thread().name == "replier-9886":
                entered.set()
                self.assertTrue(release.wait(scaled(10.0)))
            return found

        def send(conn):
            return mail.send(conn, "r1", "author", self._body(head_a),
                             kind="reply", in_reply_to=900002, thread=False)

        sender = None
        with mock.patch.object(mail, "superseded_block_verdict", paused):
            try:
                sender, sent, errors = self._thread("replier-9886", send)
                self.assertTrue(entered.wait(scaled(10.0)),
                                "la réponse n'a pas pris le verrou du lot")
                with self.assertRaises(db_mod.DbError) as caught:
                    self._freeze_short(head_b)
                self.assertEqual(caught.exception.sqlstate, "55P03")
            finally:
                release.set()
                if sender is not None:
                    sender.join(scaled(10.0))
        self.assertFalse(sender.is_alive())
        self.assertEqual(errors, [])
        self._freeze_on(self.db, head_b)
        row = self._row(sent["value"])
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertEqual(row["in_reply_to"], 900002)

    def test_une_reponse_apres_le_balayage_lit_le_nouveau_gel(self):
        # Le gel B a balayé la boîte et tient encore sa transaction : la
        # réponse doit attendre son commit et classer sur B, sans perdre son
        # fil. Sans verrou, elle lisait A et insérait actif après le balayage.
        self._block()
        head_a = self.frozen
        self._advance("next")
        head_b = self.frozen
        swept, release = threading.Event(), threading.Event()
        real = mail.reconcile_pending_verdict_mail

        def paused(db, item_id, extra_recipients=(), *, carried=()):
            result = real(db, item_id, extra_recipients, carried=carried)
            if threading.current_thread().name == "freezer-9886":
                swept.set()
                self.assertTrue(release.wait(scaled(10.0)))
            return result

        def freeze(conn):
            return self._freeze_on(conn, head_b)

        def send(conn):
            return self._locked_reply(conn, self._body(head_a))

        freezer = None
        freeze_errors: list = []
        with mock.patch.object(mail, "reconcile_pending_verdict_mail", paused):
            try:
                freezer, _frozen, freeze_errors = self._thread(
                    "freezer-9886", freeze)
                self.assertTrue(swept.wait(scaled(10.0)),
                                "le gel n'a pas balayé la boîte")
                sender, _sent, errors = self._thread("replier-9886", send)
                sender.join(scaled(10.0))
                self.assertFalse(sender.is_alive())
                self.assertEqual(len(errors), 1, errors)
                self.assertIsInstance(errors[0], db_mod.DbError)
                self.assertEqual(errors[0].sqlstate, "55P03")
            finally:
                release.set()
                if freezer is not None:
                    freezer.join(scaled(10.0))
        self.assertEqual(freeze_errors, [])
        message = mail.send(self.db, "r1", "author", self._body(head_a),
                            kind="reply", in_reply_to=900002, thread=False)
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertEqual(row["in_reply_to"], 900002)

    def test_un_envoi_apres_le_balayage_lit_le_nouveau_gel(self):
        # Le gel B a balayé la boîte et tient encore sa transaction ; l'envoi
        # doit attendre son commit et classer sur B. Sans verrou, il lisait A
        # et insérait actif après le balayage.
        self._block()
        head_a = self.frozen
        self._advance("next")
        head_b = self.frozen
        swept, release = threading.Event(), threading.Event()
        real = mail.reconcile_pending_verdict_mail

        def paused(db, item_id, extra_recipients=(), *, carried=()):
            result = real(db, item_id, extra_recipients, carried=carried)
            if threading.current_thread().name == "freezer-9886":
                swept.set()
                self.assertTrue(release.wait(scaled(10.0)))
            return result

        def freeze(conn):
            return self._freeze_on(conn, head_b)

        def send(conn):
            return self._locked_send(conn, self._body(head_a))

        freezer = None
        freeze_errors: list = []
        with mock.patch.object(mail, "reconcile_pending_verdict_mail", paused):
            try:
                freezer, _frozen, freeze_errors = self._thread(
                    "freezer-9886", freeze)
                self.assertTrue(swept.wait(scaled(10.0)),
                                "le gel n'a pas balayé la boîte")
                sender, _sent, errors = self._thread("sender-9886", send)
                sender.join(scaled(10.0))
                self.assertFalse(sender.is_alive())
                self.assertEqual(len(errors), 1, errors)
                self.assertIsInstance(errors[0], db_mod.DbError)
                self.assertEqual(errors[0].sqlstate, "55P03")
            finally:
                release.set()
                if freezer is not None:
                    freezer.join(scaled(10.0))
        self.assertEqual(freeze_errors, [])
        message = mail.send(self.db, "r1", "author", self._body(head_a),
                            kind="notify", thread=False)
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertEqual(row["payload"]["verdict_superseded_by_freeze"],
                         self._freeze_id())

    def test_un_envoi_au_retour_vers_la_tete_du_verdict_redevient_actif(self):
        # B courant : l'envoi de A classifie en information. Le gel de retour
        # A restaure les courriers dans sa transaction ; l'envoi ne doit pas
        # insérer son `info` après cette restauration.
        self._block()
        head_a = self.frozen
        self._advance("next")
        head_b = self.frozen
        self._freeze_on(self.db, head_b)
        entered, release = threading.Event(), threading.Event()
        real = mail.superseded_block_verdict

        def paused(db, row, *, carried=(), lock=False):
            found = real(db, row, carried=carried, lock=lock)
            if lock and threading.current_thread().name == "sender-9886":
                entered.set()
                self.assertTrue(release.wait(scaled(10.0)))
            return found

        def send(conn):
            return mail.send(conn, "r1", "author", self._body(head_a),
                             kind="notify", thread=False)

        sender = None
        with mock.patch.object(mail, "superseded_block_verdict", paused):
            try:
                sender, sent, errors = self._thread("sender-9886", send)
                self.assertTrue(entered.wait(scaled(10.0)),
                                "l'envoi n'a pas pris le verrou du lot")
                with self.assertRaises(db_mod.DbError) as caught:
                    self._freeze_short(head_a)
                self.assertEqual(caught.exception.sqlstate, "55P03")
            finally:
                release.set()
                if sender is not None:
                    sender.join(scaled(10.0))
        self.assertFalse(sender.is_alive())
        self.assertEqual(errors, [])
        row = self._row(sent["value"])
        self.assertEqual(mail.passive_reason(row), "info")
        self._freeze_on(self.db, head_a)
        row = self._row(sent["value"])
        self.assertEqual(mail.passive_reason(row), "")
        self.assertNotIn("info", row["payload"])
        self.assertNotIn(mail.SUPERSEDED_BY_FREEZE, row["payload"])

    def test_un_envoi_apres_le_retour_vers_la_tete_du_verdict_reste_actif(self):
        # Le gel de retour A a balayé et restauré, mais n'a pas committé :
        # l'envoi doit attendre et lire A. Sans verrou, il lisait B et
        # insérait `info` après la restauration, sans réveil.
        self._block()
        head_a = self.frozen
        self._advance("next")
        head_b = self.frozen
        self._freeze_on(self.db, head_b)
        swept, release = threading.Event(), threading.Event()
        real = mail.reconcile_pending_verdict_mail

        def paused(db, item_id, extra_recipients=(), *, carried=()):
            result = real(db, item_id, extra_recipients, carried=carried)
            if threading.current_thread().name == "freezer-9886":
                swept.set()
                self.assertTrue(release.wait(scaled(10.0)))
            return result

        def freeze(conn):
            return self._freeze_on(conn, head_a)

        def send(conn):
            return self._locked_send(conn, self._body(head_a))

        freezer = None
        freeze_errors: list = []
        with mock.patch.object(mail, "reconcile_pending_verdict_mail", paused):
            try:
                freezer, _frozen, freeze_errors = self._thread(
                    "freezer-9886", freeze)
                self.assertTrue(swept.wait(scaled(10.0)),
                                "le gel n'a pas balayé la boîte")
                sender, _sent, errors = self._thread("sender-9886", send)
                sender.join(scaled(10.0))
                self.assertFalse(sender.is_alive())
                self.assertEqual(len(errors), 1, errors)
                self.assertIsInstance(errors[0], db_mod.DbError)
                self.assertEqual(errors[0].sqlstate, "55P03")
            finally:
                release.set()
                if freezer is not None:
                    freezer.join(scaled(10.0))
        self.assertEqual(freeze_errors, [])
        message = mail.send(self.db, "r1", "author", self._body(head_a),
                            kind="notify", thread=False)
        row = self._row(message)
        self.assertEqual(mail.passive_reason(row), "")
        self.assertNotIn("info", row["payload"])
        self.assertNotIn(mail.SUPERSEDED_BY_FREEZE, row["payload"])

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


class MidTurnRuleTest(unittest.TestCase):
    """#9886 : la marque `info` n'efface pas la L514 ; seul le verdict
    requalifié perd son passage en cours de tour. L'avis de réassignation
    (#5006) porte `info` ET `reassigned` par construction : il reste remis
    au point sûr du tour, sinon l'ancien assigné ne l'apprend qu'à la fin."""

    def test_un_avis_de_reassignation_info_reste_en_cours_de_tour(self):
        row = {"payload": {"info": True, "reassigned": {"lot": 1}},
               "kind": "notify", "body": ""}
        self.assertTrue(mail.mid_turn(row))

    def test_un_verdict_requalifie_info_n_interrompt_plus(self):
        row = {"payload": {"info": True, "verdict": True,
                           mail.SUPERSEDED_BY_FREEZE: 12},
               "kind": "notify", "body": ""}
        self.assertFalse(mail.mid_turn(row))


if __name__ == "__main__":
    unittest.main()
