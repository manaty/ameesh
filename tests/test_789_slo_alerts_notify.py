# SPDX-License-Identifier: AGPL-3.0-only
"""#789 tranche 2 : livraison Notifier et résumés owner (canon §16).

Extrait de `test_789_slo_alerts` (#10253) : ce qui part au Notifier (P1,
responsable nommé, urgence), les anciens résumés SLO de l'owner, les lots
illisibles et le lot rendu.
"""
from __future__ import annotations

import json
import os
import time
from unittest import mock

from ameesh import exploitation, notify, registry, slo, work
from ameesh.storage.postgres.operations import Operations

from .support import FAKEBIN
from .test_789_slo_alerts import HEURE, _Base, _seuils

FAKE_NOTIFY_SEND = os.path.join(FAKEBIN, "notify-send")


class NotifyLivreTest(_Base):
    """B1 (#1035 R1) : la livraison RÉELLE par le Notifier — depuis #2395,
    aucun `slo_breach` n'est poussé à l'owner (canon §9, décision owner 18/10),
    même un P1 et même si son type est configuré ; le courrier d'agent porte
    l'urgence du P1, et la clé de dédoublonnage change quand le niveau monte."""

    def setUp(self):
        super().setUp()
        self.desk = os.path.join(self.tmp, "desktop-789-%s.log" % self._testMethodName)
        self.logs: list = []
        self.now = time.time()

    def notifier(self, **raw):
        raw.setdefault("default", ["desktop"])
        raw.setdefault("default_human", "human:owner")
        return notify.Notifier(
            self.cfg, notify.parse_config(raw), None, log=self.logs.append,
            clock=lambda: self.now,
            sender=notify.Sender(env={
                # #3042 : le canal desktop suit l'OS ; le faux binaire doit
                # couvrir les deux backends du banc (Linux notify-send, macOS
                # osascript), qui journalisent tous deux argv dans `desk`.
                "AMEESH_NOTIFY_SEND_BIN": FAKE_NOTIFY_SEND,
                "AMEESH_OSASCRIPT_BIN": FAKE_NOTIFY_SEND,
                "AMEESH_FAKE_NOTIFY_LOG": self.desk,
                "PATH": os.environ.get("PATH", "")}))

    def desktop(self):
        if not os.path.exists(self.desk):
            return []
        with open(self.desk, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def payload(self, recipient):
        rows = self.db.query("SELECT payload FROM agent_mailbox WHERE recipient = %s"
                             " ORDER BY id DESC LIMIT 1", (recipient,))
        self.assertTrue(rows, "aucun courrier pour %s" % recipient)
        return rows[0]["payload"] or {}

    def p1(self):
        self.db.execute("UPDATE work_items SET priority = 1 WHERE id = %s",
                        (self.lot["id"],))
        self.age(50 * 60)
        alerts = [a for a in self.slo() if a["critical"]]
        self.assertEqual(len(alerts), 1, alerts)
        return alerts

    def test_p1_jamais_livre_a_l_owner_meme_type_hors_notify_types(self):
        alerts = self.p1()
        records = self.notifier(types=["long_turn"]).run_pass(self.db, current=alerts)
        raised = [r for r in records if r["event"] == "raised" and r["type"] == "slo_breach"]
        self.assertEqual(raised, [])
        self.assertEqual(self.desktop(), [])

    def test_slo_breach_configure_ne_livre_pas_a_l_owner(self):
        self.age(1.5 * HEURE)
        alerts = self.slo()
        self.assertFalse(alerts[0]["critical"])
        records = self.notifier(types=["long_turn"]).run_pass(self.db, current=alerts)
        self.assertEqual([r for r in records if r["event"] == "raised"], [])
        self.assertEqual(self.desktop(), [])
        records = self.notifier(types=["long_turn", "slo_breach"]).run_pass(
            self.db, current=alerts)
        raised = [r for r in records if r["event"] == "raised"]
        self.assertEqual([(r["type"], r["human"], r["delivery"]) for r in raised],
                         [("slo_breach", None, "sans_destinataire")])
        self.assertEqual(self.desktop(), [])

    def test_slo_breach_part_a_un_responsable_nomme(self):
        # Un humain explicitement responsable n'est pas l'owner : il reçoit
        # toujours l'alerte ; seule la route par défaut vers l'owner est close.
        self.db.execute("UPDATE agent_registry SET responsible = 'human:pilote'"
                        " WHERE name = 'dev1'")
        self.age(1.5 * HEURE)
        records = self.notifier(types=["slo_breach"]).run_pass(
            self.db, current=self.slo())
        raised = [r for r in records if r["event"] == "raised"]
        self.assertEqual([(r["human"], r["source"], r["delivery"]) for r in raised],
                         [("human:pilote", "agent", "envoyee")])
        self.assertEqual(len(self.desktop()), 1)

    def test_courrier_agent_urgent_pour_un_p1_et_ordinaire_sinon(self):
        self.p1()
        # #7634 : le rôle `avatar` se résout au canon ; le banc déclare ici
        # `bureau` comme avatar de l'humain visé.
        with mock.patch.object(notify.avatars, "from_canons",
                               return_value={"human:owner": "bureau"}):
            self.notifier(types=["long_turn"]).run_pass(self.db, current=self.slo())
        self.assertTrue(self.payload("bureau").get("urgent"))
        self.db.execute("UPDATE agent_mailbox SET delivered_at = now()")
        self.db.execute("DELETE FROM agent_mailbox")
        self.db.execute("UPDATE work_items SET priority = 2 WHERE id = %s",
                        (self.lot["id"],))
        self.age(1.5 * HEURE)
        self.notifier(types=["long_turn"]).run_pass(self.db, current=self.slo())
        self.assertNotIn("urgent", self.payload("dev1"))

    def test_resolution_slo_ancienne_ne_part_pas_a_l_owner(self):
        # #2395 : une entrée persistée par l'ancienne politique (livraison ou
        # résolution en vol vers l'owner) n'est ni retentée ni résolue vers
        # lui ; elle s'arrête sans envoi.
        alert = {"type": "slo_breach", "agent": "dev1", "lot": self.lot["id"],
                 "since": 1000.0, "value": 600, "threshold": 900,
                 "detail": "work item: step late", "critical": True,
                 "targets": ["owner"], "reason": "build_quiet/level-3"}
        notifier = self.notifier(types=["slo_breach"])
        notifier.state["active"]["old"] = {
            "alert": alert, "human": "human:owner", "source": "defaut",
            "status": "envoi", "raised_ts": 1000.0,
            "channels": {"desktop": {"ok": True, "attempts": 1, "error": None}}}
        notifier.state["resolved"]["oldr"] = {
            "alert": alert, "human": "human:owner", "source": "defaut",
            "status": "envoi", "raised_ts": 1000.0,
            "channels": {"desktop": {"ok": False, "attempts": 0, "error": None}}}
        records = notifier.run_pass(self.db, current=[])
        self.assertFalse([r for r in records if r["delivery"] == "envoyee"])
        self.assertEqual(self.desktop(), [])

    def test_ancien_resume_slo_owner_n_est_pas_envoye(self):
        # #2395 B1 : un bucket de résumé persisté par l'ancienne politique
        # (`human:owner`, raised slo_breach) ne part pas au desktop owner ; il
        # est filtré, pas seulement les entrées active/resolved.
        notifier = self.notifier(types=["slo_breach"])
        notifier.state["summary"]["human:owner"] = {
            "raised": {"slo_breach": 1}, "resolved": 0, "attempts": 0}
        records = notifier.run_pass(self.db, current=[])
        self.assertEqual([r for r in records if r["event"] == "summary"], [])
        self.assertEqual(self.desktop(), [])
        self.assertEqual(notifier.state["summary"], {})

    def test_ancien_resume_owner_garde_les_autres_types(self):
        # le filtrage est ciblé : les autres alertes du même bucket owner
        # restent rendues (sans le slo_breach).
        notifier = self.notifier(types=["slo_breach"])
        notifier.state["summary"]["human:owner"] = {
            "raised": {"slo_breach": 1, "stopped_with_mail": 2},
            "resolved": 0, "attempts": 0}
        records = notifier.run_pass(self.db, current=[])
        resumes = [r for r in records if r["event"] == "summary"]
        self.assertEqual(len(resumes), 1)
        self.assertIn("2 stopped_with_mail", resumes[0]["text"])
        self.assertNotIn("slo_breach", resumes[0]["text"])
        self.assertEqual(len(self.desktop()), 1)
        self.assertNotIn("slo_breach", self.desktop()[0][-1])
        self.assertEqual(notifier.state["summary"], {})

    def test_ancien_resume_owner_sans_type_ne_part_pas(self):
        # Un compte de résolutions de l'ancien format ne porte pas le type :
        # impossible de garantir l'absence de slo_breach, donc il ne part pas
        # vers l'owner (règle owner 18/10).
        notifier = self.notifier(types=["slo_breach"])
        notifier.state["summary"]["human:owner"] = {
            "raised": {}, "resolved": 1, "attempts": 0}
        records = notifier.run_pass(self.db, current=[])
        self.assertEqual([r for r in records if r["event"] == "summary"], [])
        self.assertEqual(self.desktop(), [])
        self.assertEqual(notifier.state["summary"], {})

    def test_cle_de_dedoublonnage_change_avec_le_niveau(self):
        self.age(1.5 * HEURE)
        bas = self.slo()[0]
        self.age(2.5 * HEURE)
        haut = self.slo()[0]
        self.assertEqual((bas["reason"], haut["reason"]),
                         ("intake_started/level-1", "intake_started/level-2"))
        self.assertNotEqual(notify.key_of(bas), notify.key_of(haut))


class LotIllisibleTest(_Base):
    """#1107 (n2 P3 de #1035) : un lot illisible n'éteint plus les alertes.

    Un instant qui n'en est pas un fait lever `float()` dans le lecteur partagé
    (`stagnation.describe`) ; sans garde, ce seul lot faisait tomber **toute**
    la passe d'alertes. Le lot fautif est signalé (`lot_unreadable`), sans
    horodatage inventé ; les lots sains gardent leurs alertes. La ligne
    malformée est injectée à la lecture (`open_lots_activity`) : le calcul des
    jalons, de l'attente et du SLO reste le vrai."""

    def _illisible(self, malsain, **champs):
        vrai = Operations.open_lots_activity

        def lire(this, limit):
            return [dict(row, **champs) if int(row["id"]) == int(malsain["id"]) else row
                    for row in vrai(this, limit)]
        return mock.patch.object(Operations, "open_lots_activity", lire)

    def _lots(self):
        self.age(1.5 * HEURE)                           # lot sain, en retard
        # #540 : dev1 a déjà un lot non démarré, un second irait à la file
        # d'équipe (sans assigné) ; le lot illisible a donc son propre agent,
        # pour vérifier que le signal va bien à l'assigné.
        registry.upsert(self.db, "dev3", harness="claude", host=self.cfg.host)
        malsain = work.add(self.db, title="lot illisible", assignee="dev3")
        self.age(1.5 * HEURE, lot=malsain)
        return malsain

    def _alertes(self, malsain, **champs):
        with self._illisible(malsain, **champs):
            # 7 h plus tard : les deux lots sont aussi stagnants (seuil 6 h)
            return exploitation.alerts(self.cfg, self.db, now=self.now + 7 * HEURE,
                                       **_seuils(orchestrators_declared=["orch"]))

    def _verifie(self, alerts, malsain, valeur, slo):
        par_type = lambda t: [a["lot"] for a in alerts if a["type"] == t]
        self.assertEqual(par_type("slo_breach"), slo)
        self.assertEqual(par_type("stale_lot"), [self.lot["id"]])
        signaux = [a for a in alerts if a["type"] == "lot_unreadable"]
        self.assertEqual([a["lot"] for a in signaux], [malsain["id"]])  # un seul signal
        self.assertEqual(signaux[0]["agent"], "dev3")
        self.assertIsNone(signaux[0]["since"])           # aucun instant inventé
        self.assertIn("ValueError", signaux[0]["detail"])
        self.assertIn(valeur, signaux[0]["detail"])
        # un type d'alerte non enregistré ferait tomber le tri d'`alerts()`
        self.assertIn("lot_unreadable", exploitation.ALERT_TYPES)
        self.assertIn("lot_unreadable", notify.TYPE_LABELS)

    def test_created_ts_malforme(self):
        malsain = self._lots()
        alerts = self._alertes(malsain, created_ts="pas-un-instant")
        self._verifie(alerts, malsain, "pas-un-instant", [self.lot["id"]])

    def test_last_activity_ts_malforme(self):
        malsain = self._lots()
        alerts = self._alertes(malsain, last_activity_ts="jamais")
        # le SLO ne lit pas `last_activity_ts` : le lot garde son échéance
        self._verifie(alerts, malsain, "jamais", [self.lot["id"], malsain["id"]])


class AttributionRendueTest(_Base):
    """#3424 : un lot créé déjà assigné puis rendu à la file ne redevient pas
    « jamais assigné » — `signal_assigned` reste conclu à la création et
    l'alerte de niveau 3 « reassign it now » ne part pas (#3223)."""

    def test_lot_rendu_ne_leve_pas_signal_assigned(self):
        work.move(self.db, self.lot["id"], "build")
        work.return_to_queue(self.db, self.lot["id"], actor="dev1")
        work.move(self.db, self.lot["id"], "qa")
        self.assertIsNone(work.get(self.db, self.lot["id"])["assignee"])
        self.age(4 * HEURE)
        self.now = time.time()
        alerts = self.slo()
        self.assertEqual([a for a in alerts if a["step"] == "signal_assigned"], [])
