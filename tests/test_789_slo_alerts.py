# SPDX-License-Identifier: AGPL-3.0-only
"""#789 tranche 2 : l'alerte `slo_breach` (canon §9).

`exploitation.alerts()` mesure les étapes du §9 sur les lots ouverts et lève
une alerte par `(lot, étape, niveau)` ; `alert_briefs` l'adresse au niveau
atteint — 1× l'assigné, 2× le pilote, 3× le bureau et l'auditeur, l'owner en
plus pour un P1. Un lot en attente planifiée (dépendance ouverte) n'est pas en
retard : il est tu.

#10253 : ce module garde la base partagée (`_Base`, `HEURE`, `_seuils`,
`_GIT_DEV1`) importée par d'autres modules de test, et les tests du cœur de
l'alerte et des briefs. Les paquets et la CI, les portes et attentes, et la
livraison Notifier vivent dans `test_789_slo_alerts_paquet`,
`test_789_slo_alerts_gate` et `test_789_slo_alerts_notify`.
"""
from __future__ import annotations

import os
import time

from ameesh import (alert_briefs, exploitation, notify, registry, storage, work,
                    work_dependencies)

from .support import PgTestCase

HEURE = 3600.0


def _seuils(**kw):
    args = exploitation.build_parser().parse_args(["alerts"])
    out = exploitation.thresholds(args)
    out.update(kw)
    return out


#: #2739 : les dépôts du banc doivent committer sous une identité d'agent ; le
#: runner impose `ameesh-dev3` dans l'environnement, qui écraserait la config
#: locale du dépôt. Sans identité d'agent, la porte ne peut pas attribuer la
#: plage gelée et refuse en échec fermé.
_GIT_DEV1 = dict(os.environ, GIT_AUTHOR_NAME="dev1",
                 GIT_AUTHOR_EMAIL="dev1@ameesh.invalid",
                 GIT_COMMITTER_NAME="dev1", GIT_COMMITTER_EMAIL="dev1@ameesh.invalid")


class _Base(PgTestCase):
    def setUp(self):
        super().setUp()
        for name in ("orch", "dev1", "bureau", "auditeur"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)
        # #7661 : l'auditeur se lit sur sa déclaration (ici la projection du
        # registre, sans canon chargé), jamais sur le nom de la persona.
        self.db.execute("UPDATE agent_registry SET roles = ARRAY['auditeur']"
                        " WHERE name = 'auditeur'")
        # #3036 : un brief n'est plus déposé à un destinataire sans bail
        # vivant ; ces agents simulent un runner qui les tient (régime normal).
        self.db.execute("UPDATE agent_registry SET lease_owner = 'runner-' || name,"
                        " lease_expires_at = now() + interval '1 hour'")
        # le lot reste en intake : « prêt, pas démarré » — l'étape qui court
        self.lot = work.add(self.db, title="un lot SLO", assignee="dev1")
        self.now = time.time()

    def age(self, seconds, lot=None):
        """Le lot est prêt (`created_at`) depuis `seconds`."""
        self.db.execute(
            "UPDATE work_items SET created_at = now() - make_interval(secs => %s)"
            " WHERE id = %s", (float(seconds), (lot or self.lot)["id"]))

    def slo(self, **kw):
        kw.setdefault("orchestrators_declared", ["orch"])
        return [a for a in exploitation.alerts(self.cfg, self.db, now=self.now,
                                               **_seuils(**kw))
                if a["type"] == "slo_breach"]

    def start(self, since_s=None):
        """Le lot démarre (build) ; `since_s` recule la transition."""
        work.move(self.db, self.lot["id"], "build")
        if since_s is not None:
            self.db.execute(
                "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
                " WHERE work_item_id = %s AND state = 'build'",
                (float(since_s), self.lot["id"]))

    def qa(self, verdict_s=3000.0):
        """Le lot passe en qa avec un verdict `ok` posé il y a `verdict_s`."""
        work.move(self.db, self.lot["id"], "build")
        work.move(self.db, self.lot["id"], "qa")
        # #3986 : le scénario de fusion part d'un gel déclaré avant le GO.
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, actor)"
            " VALUES (%s, 'frozen', now() - make_interval(secs => %s), 'dev1')",
            (self.lot["id"], float(verdict_s) + 1))
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, actor, verdict)"
            " VALUES (%s, 'verdict', now() - make_interval(secs => %s), 'rel', 'ok')",
            (self.lot["id"], float(verdict_s)))
        self.now = time.time()

    def qa_at(self, verdict_ts, *, created_s=7200.0, lot=None):
        """qa avec un verdict `ok` à l'instant absolu `verdict_ts` (#2335).

        Les autres étapes restent tenues : création `created_s` avant le
        verdict, build 30 min après la création (cible 1 h)."""
        lot = self.lot if lot is None else lot
        work.move(self.db, lot["id"], "build")
        work.move(self.db, lot["id"], "qa")
        created = float(verdict_ts) - float(created_s)
        self.db.execute("UPDATE work_items SET created_at = to_timestamp(%s)"
                        " WHERE id = %s", (created, lot["id"]))
        self.db.execute(
            "UPDATE work_item_events SET created_at = to_timestamp(%s)"
            " WHERE work_item_id = %s AND state = 'build'",
            (created + 1800.0, lot["id"]))
        # #3986 : un GO destiné à la fusion suppose un gel déclaré avant
        # le verdict ; sans lui, le geste dû reste le gel par l'assigné.
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, actor)"
            " VALUES (%s, 'frozen', to_timestamp(%s), 'dev1')",
            (lot["id"], float(verdict_ts) - 1))
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, actor, verdict)"
            " VALUES (%s, 'verdict', to_timestamp(%s), 'rel', 'ok')",
            (lot["id"], float(verdict_ts)))
        self.now = float(verdict_ts)

    def packet(self, body="", *, branch="integration/paquet-test", head=None):
        """Un porteur de paquet ouvert (#2335) : branche `integration/**`."""
        carrier = work.add(self.db, title="porteur de paquet test", body=body,
                           branch=branch, actor="test")
        if head:
            self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                            (head, carrier["id"]))
        return carrier

    def briefs(self, alert):
        listing = [{"name": n, "team": ""} for n in ("dev1", "orch", "bureau", "auditeur")]
        # #7634 : le rôle `avatar` du moteur SLO se résout au canon ; ici
        # l'avatar de l'humain visé est `bureau`, comme avant le lot.
        return alert_briefs.briefs(alert, listing, orchestrator_names=("orch",),
                                   auditor_names=("auditeur",),
                                   avatar_names=("bureau",))


class AlerteTest(_Base):
    def test_intake_reporte_ne_reprend_pas_les_jours_avant_le_debut(self):
        from ameesh.plan import day_start_ts
        self.age(8 * 24 * HEURE)
        self.db.execute("UPDATE work_items SET planned_start = '2026-10-19' WHERE id = %s",
                        (self.lot["id"],))
        planned = day_start_ts("2026-10-19")
        # Une origine ancienne, comme les lots reportés #114/#65/#313.
        self.db.execute("UPDATE work_items SET created_at = to_timestamp(%s) WHERE id = %s",
                        (planned - 8 * 24 * HEURE, self.lot["id"]))
        for offset, levels in ((-1, []), (180, []), (3600, [1]), (10800, [3])):
            with self.subTest(offset=offset):
                self.now = planned + offset
                alerts = [a for a in self.slo() if a["step"] == "intake_started"]
                self.assertEqual([a["level"] for a in alerts], levels)

    def test_niveau_1_assigne(self):
        self.age(1.5 * HEURE)
        alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["targets"], a["reason"]) for a in alerts],
                         [("intake_started", 1, ["assignee"], "intake_started/level-1")])
        alert = alerts[0]
        self.assertEqual((alert["lot"], alert["agent"], alert["critical"], alert["urgent"]),
                         (self.lot["id"], "dev1", False, False))
        self.assertEqual(alert["threshold"], 3600)
        self.assertAlmostEqual(alert["value"], 1.5 * HEURE - 3600, delta=5)
        self.assertIn("slo_breach", exploitation.ALERT_TYPES)
        self.assertIn("slo_breach", notify.TYPE_LABELS)
        self.assertIn("slo_breach", alert_briefs.BRIEFED_TYPES)

    def test_niveau_2_pilote(self):
        self.age(2.5 * HEURE)
        alerts = self.slo()
        self.assertEqual([(a["level"], a["targets"]) for a in alerts],
                         [(2, ["pilot"])])
        self.assertEqual(alerts[0]["orchestrators"], ["orch"])

    def test_niveau_2_ne_prend_pas_un_assigneur_pour_pilote(self):
        # #1982 : l'historique L94 (agents ayant confié des lots) ne fait pas
        # un pilote — l'heuristique `history=True` briefait des agents de
        # chantier sans mandat ; le niveau 2 vise le rôle (déclaré ou canon).
        registry.upsert(self.db, "dist", harness="claude", host=self.cfg.host)
        registry.upsert(self.db, "dev2", harness="claude", host=self.cfg.host)
        autre = work.add(self.db, title="à distribuer")
        work.assign(self.db, int(autre["id"]), "dev2", actor="dist")
        self.assertIn("dist", storage.of(self.db).operations.assigners(
            since_s=30 * 24 * HEURE))
        self.age(2.5 * HEURE)
        alerts = self.slo()
        self.assertEqual([(a["level"], a["targets"]) for a in alerts],
                         [(2, ["pilot"])])
        self.assertEqual(alerts[0]["orchestrators"], ["orch"])

    def test_p1_niveau_3_bureau_auditeur_et_urgent(self):
        self.db.execute("UPDATE work_items SET priority = 1 WHERE id = %s",
                        (self.lot["id"],))
        self.age(50 * 60)
        alerts = self.slo()
        self.assertEqual(len(alerts), 1, alerts)
        alert = alerts[0]
        self.assertEqual((alert["level"], alert["targets"]),
                         (3, ["avatar", "auditeur"]))
        self.assertEqual(alert["threshold"], 900)          # délai court du P1
        self.assertTrue(alert["critical"])
        self.assertTrue(alert["urgent"])

    def test_etape_tenue_sans_alerte(self):
        self.age(60)
        self.assertEqual(self.slo(), [])

    def test_attente_planifiee_exclue(self):
        bloqueur = work.add(self.db, title="bloqueur")
        work_dependencies.add(self.db, self.lot["id"], bloqueur["id"], actor="test")
        self.age(4 * HEURE)
        self.assertEqual(self.slo(), [])

    def test_build_immobile_sous_hold_de_pilote_ne_signale_pas(self):
        # #4704 (à vérifier) : une garde volontairement immobile (#4696) suit
        # le hold « fenêtre » (#4235) ; sans cela, `build_quiet` alerterait
        # toutes les heures sur un lot que son pilote a parqué exprès.
        self.start(since_s=8 * HEURE)
        work.note(self.db, self.lot["id"], "hold: fenêtre 0518 du 30/10 10:30Z",
                  actor="human:pilote")
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s AND note LIKE 'hold:%%'",
            (8 * HEURE, self.lot["id"]))
        self.now = time.time()
        self.assertEqual([a for a in self.slo() if a["step"] == "build_quiet"], [])

    def test_lot_reserve_a_un_executant_externe_ne_signale_pas_assigned(self):
        # #4704, témoin de bout en bout : un lot né réservé au bureau n'a
        # jamais d'`assignee` ; en build, « signalé → assigné » est conclue à
        # la réservation (création), aucune alerte SLO ne part.
        registry.upsert(self.db, "bureau_ext", harness="codex",
                        host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET mode = 'externe', responsible ="
            " 'human:proprio', lease_owner = NULL WHERE name = 'bureau_ext'")
        lot = work.add(self.db, title="fenêtre 0518", external_executor="bureau_ext",
                       actor="human:proprio", cfg=self.cfg, priority=1)
        # signalé et né réservé il y a 2 h ; en build depuis 30 min.
        self.db.execute(
            "UPDATE work_items SET created_at = now() - make_interval(secs => %s)"
            " WHERE id = %s", (2 * HEURE, lot["id"]))
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s AND state = 'intake'",
            (2 * HEURE, lot["id"]))
        work.move(self.db, lot["id"], "build")
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s AND state = 'build'",
            (1800.0, lot["id"]))
        self.now = time.time()
        alerts = [a for a in self.slo() if a["lot"] == lot["id"]]
        self.assertEqual([(a["step"], a["level"]) for a in alerts], [])

    def test_executeur_externe_travail_fait_puis_levee_est_a_clore(self):
        """#8163 : le lot #8158 du 23/11 — né réservé, travail fait et vérifié,
        réservation levée à 17:20Z. L'horloge repart de la levée, et le lot est
        signalé « to close », jamais « unassigned »."""
        registry.upsert(self.db, "bureau_ext", harness="codex",
                        host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET mode = 'externe', responsible ="
            " 'human:proprio', lease_owner = NULL WHERE name = 'bureau_ext'")
        lot = work.add(self.db, title="prod 11cb", external_executor="bureau_ext",
                       actor="human:proprio", cfg=self.cfg, priority=1)
        # créé il y a 2 h, réservé au bureau.
        self.db.execute(
            "UPDATE work_items SET created_at = now() - make_interval(secs => %s)"
            " WHERE id = %s", (2 * HEURE, lot["id"]))
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s AND state = 'intake'",
            (2 * HEURE, lot["id"]))
        # travail fait il y a 40 min, réservation levée il y a 20 min.
        work.note(self.db, lot["id"],
                  "FAIT. API, web and media-worker deployed; smoke green",
                  actor="bureau_ext")
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s AND note LIKE 'FAIT%%'",
            (40 * 60.0, lot["id"]))
        work.set_external_executor(self.db, lot["id"], None,
                                   actor="human:proprio", cfg=self.cfg,
                                   clear=True)
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s AND note LIKE 'external executor cleared%%'",
            (20 * 60.0, lot["id"]))
        self.now = time.time()
        alerts = [a for a in self.slo() if a["lot"] == lot["id"]]
        self.assertEqual(
            [(a["step"], a["level"], a["targets"]) for a in alerts],
            [("intake_started", 1, ["pilot", "avatar", "auditeur"])])
        alert = alerts[0]
        self.assertTrue(alert["external_done"])
        self.assertEqual(alert["external_was"], "bureau_ext")
        self.assertIn("to close", alert["detail"])
        # 20 min après la levée (cible P1 15 min), pas 2 h depuis la création.
        self.assertAlmostEqual(alert["since"], self.now - 20 * 60, delta=10)
        out = self.briefs(alert)
        self.assertEqual(sorted(out), ["auditeur", "bureau", "orch"])
        for text in out.values():
            self.assertIn("to close", text)
            self.assertNotIn("unassigned", text)
        self.assertNotIn("unassigned", out["orch"])
        self.assertNotIn("reassign it now", out["orch"])

    def test_bloquant_fusionne_le_delai_part_de_la_levee(self):
        # #2551 : #2198/#2498 — un lot assigné depuis 13 h mais retenu par
        # #2184 ne doit pas escalader au niveau 3 à la seconde où le bloqueur
        # fusionne : la mesure d'intake part de la fusion.
        bloqueur = work.add(self.db, title="bloqueur", assignee="human:proprio")
        work_dependencies.add(self.db, self.lot["id"], bloqueur["id"], actor="test")
        self.age(13 * HEURE)
        self.assertEqual(self.slo(), [])
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s",
                        (bloqueur["id"],))
        merged = time.time()
        self.now = merged + 60
        self.assertEqual(self.slo(), [])
        self.now = merged + 1.5 * HEURE
        alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["targets"]) for a in alerts],
                         [("intake_started", 1, ["assignee"])])
        self.assertAlmostEqual(alerts[0]["since"], merged, delta=5)
        self.assertAlmostEqual(alerts[0]["value"], 1800, delta=5)

    def test_bloquant_clos_le_delai_part_de_la_cloture(self):
        # #2551 : la fermeture d'un prérequis (abandon, remplacement) le rend
        # non bloquant, comme la fusion : le délai part de sa clôture.
        bloqueur = work.add(self.db, title="bloqueur", assignee="human:proprio")
        work_dependencies.add(self.db, self.lot["id"], bloqueur["id"], actor="test")
        self.age(13 * HEURE)
        self.assertEqual(self.slo(), [])
        work.close(self.db, bloqueur["id"], abandoned=True, actor="test")
        closed = time.time()
        self.now = closed + 60
        self.assertEqual(self.slo(), [])
        self.now = closed + 1.5 * HEURE
        alerts = self.slo()
        self.assertEqual([(a["step"], a["level"]) for a in alerts],
                         [("intake_started", 1)])
        self.assertAlmostEqual(alerts[0]["since"], closed, delta=5)

    def test_etapes_tenues_puis_verdict_recent(self):
        # créé il y a 4 h, démarré 30 min plus tard, verdict ok il y a 5 min :
        # aucune étape en dépassement, seule la fusion reste à faire
        self.age(4 * HEURE)
        self.start(3.5 * HEURE)
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s",
                        (self.lot["id"],))
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, actor, verdict)"
            " VALUES (%s, 'verdict', now() - interval '5 minutes', 'rel', 'ok')",
            (self.lot["id"],))
        self.assertEqual(self.slo(), [])


class BriefsTest(_Base):
    def test_niveau_1_assigne_seul(self):
        self.age(1.5 * HEURE)
        out = self.briefs(self.slo()[0])
        self.assertEqual(sorted(out), ["dev1"])
        self.assertIn("SLO breach, level 1", out["dev1"])
        self.assertIn("late by 30 min (target 1 h)", out["dev1"])
        self.assertIn("ameesh work note %d" % self.lot["id"], out["dev1"])

    def test_niveau_2_pilote_seul(self):
        self.age(2.5 * HEURE)
        out = self.briefs(self.slo()[0])
        self.assertEqual(sorted(out), ["orch"])
        self.assertIn("pilot: reassign", out["orch"])
        self.assertIn("late by 1 h 30 (target 1 h)", out["orch"])

    def test_niveau_3_bureau_et_auditeur(self):
        self.db.execute("UPDATE work_items SET priority = 1 WHERE id = %s",
                        (self.lot["id"],))
        self.age(50 * 60)
        out = self.briefs(self.slo()[0])
        self.assertEqual(sorted(out), ["auditeur", "bureau"])
        self.assertIn("bureau or auditor", out["bureau"])
        for text in out.values():
            self.assertIn("late by 35 min (target 15 min)", text)
        # #2395 : le texte annonce la vraie cible, pas une notification owner.
        self.assertIn("bureau and the auditor chase the pilot", out["bureau"])
        self.assertIn("no SLO delay is notified to the owner", out["bureau"])

    def test_executeur_externe_travail_fait_est_a_clore(self):
        """#8163 : la réservation est levée après une note de travail fait ;
        le lot n'est pas « unassigned » et le geste est la clôture, pas une
        réassignation — même au niveau 3."""
        base = {"type": "slo_breach", "lot": self.lot["id"], "agent": None,
                "step": "intake_started",
                "step_label": "lot ready (intake) → started (build)",
                "level": 1, "value": 1200, "threshold": 900,
                "targets": ["pilot"], "critical": False, "waiting": {},
                "external_done": True, "external_was": "bureau"}
        out = self.briefs(base)
        self.assertEqual(sorted(out), ["orch"])
        text = out["orch"]
        self.assertIn("to close", text)
        self.assertIn("close it now", text)
        self.assertIn("ameesh work close %d" % self.lot["id"], text)
        self.assertNotIn("unassigned", text)
        self.assertNotIn("reassign it now", text)

        # Au niveau 3, les destinataires changent, jamais le geste.
        high = dict(base, level=3, targets=["avatar", "auditeur"])
        out = self.briefs(high)
        self.assertEqual(sorted(out), ["auditeur", "bureau"])
        for text in out.values():
            self.assertIn("to close", text)
            self.assertNotIn("unassigned", text)
            self.assertNotIn("reassign it now", text)
