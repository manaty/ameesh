# SPDX-License-Identifier: AGPL-3.0-only
"""#789 tranche 2 : paquets, véhicules et lecture de la CI (canon §9, §11 bis, §12).

Extrait de `test_789_slo_alerts` (#10253) : l'horloge GO → merge d'un lot dans
un paquet, les exclusions et les sorties de véhicule, et la lecture du vert de
la CI sur la tête gelée exacte (`CIHeadTest`).
"""
from __future__ import annotations

import datetime
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import (exploitation, packet_guard, planned_waits, registry, slo,
                    stagnation, storage, work, work_dependencies)

from .test_789_slo_alerts import HEURE, _Base, _GIT_DEV1


class PaquetTest(_Base):
    """#2335 : un paquet en cours est une attente planifiée, et l'horloge
    GO → fusion ne part qu'au premier créneau de paquet après le GO. #2919 :
    cible p80 du paquet sur le chemin normal, aucune escalade propre pour une
    unité de paquet ouvert."""

    GO = datetime.datetime(2026, 10, 17, 23, 5, tzinfo=datetime.timezone.utc).timestamp()

    def setUp(self):
        super().setUp()
        # Le banc ne vide pas `ci_runs` ; chaque témoin de p80 part d'une
        # mesure propre (les runs d'un test ne comptent pas dans le suivant).
        self.db.execute("TRUNCATE ci_test_failures, ci_runs")

    def test_lot_dans_un_paquet_ouvert_est_une_attente_planifiee(self):
        self.qa_at(self.GO)
        self.packet(body="unités : #%d @ abcdef0 #999999 @ cafebabe" % self.lot["id"])
        self.now = self.GO + 75 * 60
        self.assertEqual(self.slo(), [])
        rows = storage.of(self.db).operations.open_lots_activity(None)
        described = stagnation.describe(self.db, rows, now=self.now, open_items=rows)
        info = described[self.lot["id"]]
        self.assertEqual((info["planned_wait"] or {}).get("what"), "packet")
        self.assertEqual((info["waiting"] or {}).get("what"), "packet")
        self.assertIn("packet merge", info["waiting"]["label"])
        self.assertIn("packet merge", work_dependencies.wait_label(info["planned_wait"]))
        self.assertIsNone(info["stale"])

    def test_porteur_sans_liste_lie_par_les_trailers(self):
        # #2599 : le corps des porteurs h-2300/h-0100 n'a pas la liste
        # « #N <tête> » ; les trailers des commits de composition lient
        # l'unité au paquet, et le SLO est tu.
        self.qa_at(self.GO)
        carrier = self.packet(body="aucune liste d'unités dans ce corps")
        with mock.patch.object(planned_waits, "packet_attachments",
                               return_value={carrier["id"]: {self.lot["id"]}}):
            self.now = self.GO + 75 * 60
            self.assertEqual(self.slo(), [])
            rows = storage.of(self.db).operations.open_lots_activity(None)
            described = stagnation.describe(self.db, rows, now=self.now, open_items=rows)
        info = described[self.lot["id"]]
        self.assertEqual((info["planned_wait"] or {}).get("what"), "packet")
        self.assertIn("packet merge", info["waiting"]["label"])
        self.assertIsNone(info["stale"])

    def test_composition_en_base_sans_clone_tait_le_slo_jusqu_au_retrait(self):
        self.qa_at(self.GO)
        head, source = "b" * 40, "a" * 40
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor)"
            " VALUES (%s, 'frozen', to_timestamp(%s), %s, 'dev1')",
            (self.lot["id"], self.GO - 1, source))
        self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                        (source, self.lot["id"]))
        self.db.execute("UPDATE work_item_milestones SET sha = %s"
                        " WHERE work_item_id = %s AND kind = 'verdict'",
                        (source, self.lot["id"]))
        carrier = self.packet(body="composition enregistrée sans manifeste", head=head)
        reader = storage.of(self.db).work

        def record(units):
            reader.record_packet(
                carrier["id"], branch="integration/paquet-test",
                base_sha="c" * 40, head_sha=head, units=units,
                note=slo.PACKET_COMPOSITION_NOTE + "units (branch integration/paquet-test)",
                actor="orch")

        unit = {"work_item_id": self.lot["id"], "unit_sha": "d" * 40,
                "source_sha": source, "frozen_sha": source}
        self.now = self.GO + 8 * HEURE
        # No Git evidence and no explicit landing declaration: database only.
        with mock.patch.object(planned_waits, "packet_attachments", return_value={}):
            record([unit])
            # #5470 : l'enregistrement daté sur l'horloge simulée ; le gel de
            # l'adaptation ci-dessous lui est postérieur, hors grâce #5206.
            self.db.execute("UPDATE work_packet_members SET recorded_at = to_timestamp(%s)"
                            " WHERE package_id = %s", (self.GO - 60, carrier["id"]))
            self.assertEqual(self.slo(), [])
            # #4111: packet record precedes the branch-head sweep.
            self.db.execute("UPDATE work_items SET branch_head = NULL WHERE id = %s",
                            (carrier["id"],))
            self.assertEqual(self.slo(), [])
            self.db.execute(
                "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor)"
                " VALUES (%s, 'frozen', to_timestamp(%s), %s, 'orch')",
                (carrier["id"], self.GO, "e" * 40))
            self.assertIn(self.lot["id"], [a["lot"] for a in self.slo()])
            self.db.execute("UPDATE work_item_milestones SET sha = %s"
                            " WHERE work_item_id = %s AND kind = 'frozen'",
                            (head, carrier["id"]))
            self.assertEqual(self.slo(), [])
            # A later observed adaptation must not be hidden by that record.
            self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                            ("e" * 40, carrier["id"]))
            self.assertIn(self.lot["id"], [a["lot"] for a in self.slo()])
            self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                            (head, carrier["id"]))
            record([])
            # #4369 : la sortie est notée au journal de l'unité ; datée avant
            # l'instant du banc, elle laisse l'alerte revenir.
            self._backdate_exit(self.GO + HEURE)
            self.assertIn(self.lot["id"], [a["lot"] for a in self.slo()])
            record([unit])
            self.assertEqual(self.slo(), [])
            work.close(self.db, carrier["id"], abandoned=True, actor="orch")
            self.assertIn(self.lot["id"], [a["lot"] for a in self.slo()])

    def _backdate_exit(self, at):
        self.db.execute(
            "UPDATE work_item_events SET created_at = to_timestamp(%s)"
            " WHERE note LIKE %s",
            (float(at), "%" + slo.VEHICLE_EXIT_MARK + "%"))

    def test_unite_en_vehicule_puis_retiree_repart_de_la_sortie(self):
        # #4369, cas #4284 dans le paquet Nexlink 233 : membre d'une
        # composition enregistrée et ouverte, le lot est à l'étape
        # « véhicule » (aucune alerte d'unité, la CI du paquet tourne) ;
        # retiré par la recomposition, il revient à `verdict_merge`, mais le
        # temps passé dans le véhicule ne compte pas : pas de saut au ×3.
        self.qa_at(self.GO)
        head, source = "b" * 40, "a" * 40
        self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                        (source, self.lot["id"]))
        self.db.execute("UPDATE work_item_milestones SET sha = %s"
                        " WHERE work_item_id = %s AND kind IN ('frozen', 'verdict')",
                        (source, self.lot["id"]))
        carrier = self.packet(body="composition enregistrée", head=head)
        reader = storage.of(self.db).work
        other = work.add(self.db, title="autre unité", assignee="dev1")

        def record(units):
            reader.record_packet(
                carrier["id"], branch="integration/paquet-test",
                base_sha="c" * 40, head_sha=head, units=units,
                note=slo.PACKET_COMPOSITION_NOTE + "units (branch integration/paquet-test)",
                actor="orch")

        unit = {"work_item_id": self.lot["id"], "unit_sha": "d" * 40,
                "source_sha": source, "frozen_sha": source}
        with mock.patch.object(planned_waits, "packet_attachments", return_value={}):
            record([unit])
            self.now = self.GO + 3 * HEURE
            self.assertEqual(self.slo(), [])
            rows = storage.of(self.db).operations.open_lots_activity(None)
            info = stagnation.describe(self.db, rows, now=self.now,
                                       open_items=rows)[self.lot["id"]]
            self.assertEqual((info["planned_wait"] or {}).get("what"), "packet")
            self.assertEqual(info["planned_wait"]["vehicle"], carrier["id"])
            # Recomposition sans le lot (il a fait rougir la CI du paquet).
            record([{"work_item_id": other["id"], "unit_sha": "f" * 40,
                     "source_sha": "e" * 40, "frozen_sha": "e" * 40}])
            # Une seule ligne, sur le porteur ; le journal des unités reste muet.
            notes = [ev["note"] for ev in storage.of(self.db).progress.lot_events(
                [carrier["id"], self.lot["id"], other["id"]])
                if slo.VEHICLE_EXIT_MARK in ev["note"]]
            self.assertEqual(len(notes), 1, notes)
            self.assertTrue(notes[0].endswith(
                "%s#%d" % (slo.VEHICLE_EXIT_MARK, self.lot["id"])), notes)
            self._backdate_exit(self.now)
            self.now += 10 * 60
            self.assertEqual([a for a in self.slo() if a["lot"] == self.lot["id"]], [])
            # Avis cx2 (B/P2) : le porteur fusionne ou se ferme sans l'unité ;
            # sa sortie reste lue, l'horloge ne recule pas au GO.
            work.close(self.db, carrier["id"], abandoned=True, actor="orch")
            self.now += 10 * 60
            self.assertEqual([a for a in self.slo() if a["lot"] == self.lot["id"]], [])
            self.now += 25 * 60
            alerts = [a for a in self.slo() if a["lot"] == self.lot["id"]]
        self.assertEqual([(a["step"], a["level"]) for a in alerts],
                         [("verdict_merge", 1)], alerts)
        self.assertAlmostEqual(alerts[0]["vehicle_exit_ts"], self.GO + 3 * HEURE, delta=1)
        for text in self.briefs(alerts[0]).values():
            self.assertIn("left its packet at recomposition", text)
            self.assertNotIn("reassign it now", text)

    def test_queue_removal_restarts_verdict_merge_clock(self):
        self.qa_at(self.GO)
        work.note(self.db, self.lot["id"], "merge queue: taken out (red)", actor="orch")
        self.db.execute(
            "UPDATE work_item_events SET created_at = to_timestamp(%s)"
            " WHERE work_item_id = %s AND note = %s",
            (self.GO + 60 * 60, self.lot["id"], "merge queue: taken out (red)"))
        self.now = self.GO + 74 * 60
        alerts = [a for a in self.slo() if a["lot"] == self.lot["id"]
                  and a.get("step") == "verdict_merge"]
        self.assertEqual(alerts, [])

    def test_vehicle_exits_lit_la_derniere_sortie_des_notes_de_composition(self):
        # #4369 : un composeur qui rejoue le paquet pas à pas « retire » puis
        # remet les unités ; seule la dernière sortie compte, et une unité
        # revenue dans le véhicule est tue par son appartenance, pas par ceci.
        note = slo.PACKET_COMPOSITION_NOTE + "1 unit(s) a..b (branch x)"
        events = [
            {"note": note + slo.VEHICLE_EXIT_MARK + "#12, #34", "created_ts": 100.0},
            {"note": note, "created_ts": 150.0},
            {"note": note + slo.VEHICLE_EXIT_MARK + "#34", "created_ts": 200.0},
            {"note": "hold: removed: #56", "created_ts": 300.0},
        ]
        self.assertEqual(slo.vehicle_exits(events), {12: 100.0, 34: 200.0})

    def test_composition_perimee_ne_tait_pas_le_slo(self):
        self.qa_at(self.GO)
        head, source = "b" * 40, "a" * 40
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor)"
            " VALUES (%s, 'frozen', to_timestamp(%s), %s, 'dev1')",
            (self.lot["id"], self.GO - 1, source))
        self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                        (source, self.lot["id"]))
        self.db.execute("UPDATE work_item_milestones SET sha = %s"
                        " WHERE work_item_id = %s AND kind = 'verdict'",
                        (source, self.lot["id"]))
        carrier = self.packet(head=head)
        storage.of(self.db).work.record_packet(
            carrier["id"], branch="integration/paquet-test", base_sha="c" * 40,
            head_sha=head, units=[{"work_item_id": self.lot["id"],
                                  "unit_sha": "d" * 40, "source_sha": source}],
            note="packet composition recorded", actor="orch")
        self.now = self.GO + 8 * HEURE
        with mock.patch.object(planned_waits, "packet_attachments", return_value={}):
            for changed in (carrier, self.lot):
                with self.subTest(changed=changed["id"]):
                    self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                                    ("e" * 40, changed["id"]))
                    if changed is self.lot:
                        self.db.execute("UPDATE work_item_milestones SET sha = %s"
                                        " WHERE work_item_id = %s AND kind = 'frozen'",
                                        ("e" * 40, self.lot["id"]))
                        self.db.execute("UPDATE work_item_milestones SET sha = %s"
                                        " WHERE work_item_id = %s AND kind = 'verdict'",
                                        ("e" * 40, self.lot["id"]))
                    self.assertIn(self.lot["id"], [a["lot"] for a in self.slo()])
                    self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                                    (head if changed is carrier else source, changed["id"]))

    def test_membre_d_un_vehicule_ouvert_ne_leve_pas_le_slo_et_revient_s_il_est_retire(self):
        # #2837 : la composition se lit sur un clone du registre quand l'hôte
        # n'a pas les réglages radar ; l'unité d'un véhicule ouvert est tue,
        # et une recomposition qui la retire rend l'alerte.
        self.qa_at(self.GO)
        repo = tempfile.mkdtemp(prefix="paquet-2837-")
        self.addCleanup(shutil.rmtree, repo, True)

        def git(*args):
            return subprocess.run(
                ["git", "-C", repo, *args], check=True, capture_output=True,
                text=True, env=_GIT_DEV1).stdout.strip()

        git("init", "-q", "-b", "main")
        with open(os.path.join(repo, "README"), "w", encoding="utf-8") as fh:
            fh.write("base\n")
        git("add", "README")
        git("commit", "-q", "-m", "base")
        git("checkout", "-q", "-b", "integration/paquet-test")
        with open(os.path.join(repo, "note"), "w", encoding="utf-8") as fh:
            fh.write("member\n")
        git("add", "note")
        git("commit", "-q", "-m", "vehicule : #%d abcdef0\n\nameesh-work: %d"
            % (self.lot["id"], self.lot["id"]))
        carrier = self.packet(body="composition sans liste",
                              head=git("rev-parse", "HEAD"))
        registry.upsert(self.db, "dev1", harness="claude", host=self.cfg.host,
                        cwd=repo)
        self.now = self.GO + 125 * 60
        self.assertEqual(self.slo(), [])
        # Recomposition sans le lot : le trailer disparaît, l'alerte revient.
        git("checkout", "-q", "-b", "observed", "main")
        with open(os.path.join(repo, "note"), "w", encoding="utf-8") as fh:
            fh.write("other\n")
        git("add", "note")
        git("commit", "-q", "-m",
            "vehicule : #999999 abcdef0\n\nameesh-work: 999999")
        self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                        (git("rev-parse", "HEAD"), carrier["id"]))
        self.assertEqual([a["lot"] for a in self.slo()], [self.lot["id"]])

    def test_lot_exclu_en_prose_reste_signale_meme_avec_trailers(self):
        # #2599 : un lot cité en prose n'est pas attaché ; même quand la
        # lecture des trailers rend d'autres unités, son alerte reste due.
        self.qa_at(self.GO)
        exclu = work.add(self.db, title="exclu du paquet", assignee="dev1")
        self.qa_at(self.GO, lot=exclu)
        carrier = self.packet(body="paquet ; #%d exclu (verdict manquant)"
                              % exclu["id"])
        with mock.patch.object(planned_waits, "packet_attachments",
                               return_value={carrier["id"]: {self.lot["id"]}}):
            self.now = self.GO + 125 * 60
            alerts = self.slo()
        self.assertEqual([a["lot"] for a in alerts], [exclu["id"]], alerts)
        self.assertEqual(alerts[0]["step"], "verdict_merge")

    def test_lot_exclu_en_prose_reste_signale(self):
        # B1 (relecture dev7) : un lot seulement cité (« exclu », « garder »)
        # n'est pas transporté ; son alerte ne doit pas être tue par le
        # porteur. Seule une unité nommée avec sa tête l'est.
        self.qa_at(self.GO)
        exclu = work.add(self.db, title="exclu du paquet", assignee="dev1")
        self.qa_at(self.GO, lot=exclu)
        self.packet(body="unités : #%d @ abcdef0 ; #%d exclu (verdict manquant)"
                    % (self.lot["id"], exclu["id"]))
        self.now = self.GO + 125 * 60         # 01:10, après le créneau 00:00
        alerts = self.slo()
        self.assertEqual([a["lot"] for a in alerts], [exclu["id"]], alerts)
        self.assertEqual(alerts[0]["step"], "verdict_merge")
        self.assertIn("pilot", alerts[0]["targets"])

    def test_non_inclus_avant_le_creneau_ne_signale_rien(self):
        # GO 23:05, premier créneau 00:00 : à 00:20, 20 min < cible 30 min.
        self.qa_at(self.GO)
        self.packet(body="unités : #999999 @ cafebabe")
        self.now = self.GO + 75 * 60          # 00:20
        self.assertEqual(self.slo(), [])

    def test_non_inclus_creneau_manque_signale_au_niveau_1(self):
        # 01:10 : le créneau 00:00 est passé et la cible de 30 min est
        # dépassée ; c'est le pilote qui porte la fusion dans le paquet.
        self.qa_at(self.GO)
        self.packet(body="unités : #999999 @ cafebabe")
        self.now = self.GO + 125 * 60         # 01:10
        alerts = self.slo()
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual(alerts[0]["step"], "verdict_merge")
        self.assertGreaterEqual(alerts[0]["level"], 1)
        self.assertIn("pilot", alerts[0]["targets"])

    def test_les_mentions_en_prose_ne_sont_pas_des_unites(self):
        # Les quatre faux positifs réels de la relecture dev7 : un lot cité
        # dans une phrase (« exclu », « garder ») n'est pas transporté.
        rows = [{"id": i, "state": "qa"} for i in (2203, 1976, 2062, 1024)]
        carrier = {"id": 9001, "state": "qa", "branch": "integration/paquet-test",
                   "body": "Paquet ; #2203 exclu ; #1976 admis mais exclu du paquet ; "
                           "Périmètre enregistré au lot #2062 ; garder #1024."}
        self.assertEqual(planned_waits.packet_waits(rows, rows + [carrier]), {})

    def test_cadence_du_canon_sans_porteur_observe(self):
        # B2 (relecture dev7) : entre deux paquets (porteur précédent fusionné,
        # suivant pas encore ouvert), la cadence déclarée au canon s'applique
        # quand même ; l'horloge ne repart pas du GO.
        class Cadence:
            @staticmethod
            def next_packet(at):
                return float(at) + 3600.0
        with mock.patch.object(exploitation, "_packet_calendar", return_value=Cadence()):
            self.assertEqual(exploitation._packet_slot(
                None, self.GO, "ameesh", observed=False), self.GO + 3600.0)

    def test_creneau_horaire_utc_seulement_si_paquet_observe(self):
        self.assertEqual(exploitation._packet_slot(
            None, self.GO, "ameesh", observed=True), self.GO + 55 * 60)
        self.assertIsNone(exploitation._packet_slot(
            None, self.GO, "ameesh", observed=False))

    def _ci_run(self, minutes, *, run_id):
        """Une suite complète conclue autour de `GO`, pour le p80 mesuré."""
        self.db.execute(
            "INSERT INTO ci_runs (repo, run_id, head_sha, branch, event, base,"
            " status, url, first_seen_at, concluded_at)"
            " VALUES ('manaty/ameesh', %s, %s, 'integration/paquet-test', 'push',"
            " 'main', 'success', 'u', to_timestamp(%s), to_timestamp(%s))",
            (run_id, "0" * 40, self.GO - 600.0,
             self.GO - 600.0 + float(minutes) * 60.0))

    def _ci_on_head(self, head, at, *, status="success", workflow="tests.yml",
                    run_id=None):
        """Une exécution suivie sur la tête `head`, conclue à `at` (#3341).

        `status='running'` laisse `concluded_at` nul (CI encore en cours)."""
        if not hasattr(self, "_ci_seq"):
            self._ci_seq = 0
        self._ci_seq += 1
        self.db.execute(
            "INSERT INTO ci_runs (repo, run_id, head_sha, branch, event, base,"
            " work_item_id, status, url, workflow, first_seen_at, concluded_at)"
            " VALUES ('manaty/ameesh', %s, %s, 'lot/3341-slo-test', 'pull_request',"
            " 'main', %s, %s, 'u', %s, to_timestamp(%s), to_timestamp(%s))",
            (int(run_id or self._ci_seq), head, self.lot["id"], status, workflow,
             float(at) - 60.0, None if status == "running" else float(at)))

    def _outside_packet(self, head, *, priority=1):
        """Lot hors paquet déclaré (#2919/#3341), la tête de branche `head`.

        Le jalon de gel n'est pas posé : `lot_steps` retombe sur la tête de
        branche que l'exception nomme ; le gel exact et ses témoins sont
        couverts par `CIHeadTest`."""
        if priority is not None:
            self.db.execute("UPDATE work_items SET priority = %s WHERE id = %s",
                            (priority, self.lot["id"]))
        self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                        (head, self.lot["id"]))
        packet_guard.declare(self.db, self.lot["id"], "incident",
                             "cible rouge", head, actor="dev1")

    def _packet_ci_on_head(self, carrier, head, *, status="running", run_id=None,
                           workflow="tests.yml"):
        """#3487 : une exécution de la CI du paquet, sur sa tête."""
        if not hasattr(self, "_packet_ci_seq"):
            self._packet_ci_seq = 900000
        self._packet_ci_seq += 1
        self.db.execute(
            "INSERT INTO ci_runs (repo, run_id, head_sha, branch, event, base,"
            " work_item_id, status, url, workflow, first_seen_at, concluded_at)"
            " VALUES ('manaty/ameesh', %s, %s, %s, 'push', 'main', %s, %s, 'u',"
            " %s, to_timestamp(%s), to_timestamp(%s))",
            (int(run_id or self._packet_ci_seq), head,
             str(carrier.get("branch") or "integration/paquet-test"),
             carrier["id"], status, workflow, self.now - 60.0,
             None if status == "running" else self.now))

    def _return_to_build(self, at, *, qa_at=None, package_exclusion=False):
        """#3487 : le lot quitte qa pour build à `at` (transition datée)."""
        if qa_at is not None:
            self.db.execute(
                "UPDATE work_item_events SET created_at = to_timestamp(%s)"
                " WHERE id = (SELECT max(id) FROM work_item_events"
                "             WHERE work_item_id = %s AND state = 'qa')",
                (float(qa_at), self.lot["id"]))
        work.move(self.db, self.lot["id"], "build", package_exclusion=package_exclusion)
        self.db.execute(
            "UPDATE work_item_events SET created_at = to_timestamp(%s)"
            " WHERE id = (SELECT max(id) FROM work_item_events"
            "             WHERE work_item_id = %s AND state = 'build')",
            (float(at), self.lot["id"]))
        self.now = float(at)

    def test_hors_paquet_le_vert_de_la_ci_fixe_le_depart(self):
        # #3341 : GO à 23:05, CI verte à 23:45 (40 min). L'horloge P1 (15 min)
        # part du vert : silence à 23:59, niveau 1 à 00:01 — pas à 23:20
        # pendant que la CI tourne encore.
        self.qa_at(self.GO)
        head = "d" * 40
        self._outside_packet(head)
        green = self.GO + 40 * 60
        self._ci_on_head(head, green)
        self.now = self.GO + 54 * 60
        self.assertEqual([a for a in self.slo() if a["step"] == "verdict_merge"], [])
        self.now = self.GO + 56 * 60
        alerts = [a for a in self.slo() if a["step"] == "verdict_merge"]
        self.assertEqual([(a["level"], a["threshold"]) for a in alerts], [(1, 900)])
        self.assertAlmostEqual(alerts[0]["since"], green, delta=1)
        self.assertEqual(alerts[0]["value"], 16 * 60 - 15 * 60)

    def test_hors_paquet_vert_avant_le_go_part_du_go(self):
        # Témoin : la CI verte avant le GO ne fait pas remonter le départ ;
        # l'horloge reste celle d'aujourd'hui (15 min après le GO en P1).
        self.qa_at(self.GO)
        head = "a" * 40
        self._outside_packet(head)
        self._ci_on_head(head, self.GO - 20 * 60)
        self.now = self.GO + 14 * 60
        self.assertEqual([a for a in self.slo() if a["step"] == "verdict_merge"], [])
        self.now = self.GO + 16 * 60
        alerts = [a for a in self.slo() if a["step"] == "verdict_merge"]
        self.assertEqual([(a["level"], a["threshold"]) for a in alerts], [(1, 900)])
        self.assertAlmostEqual(alerts[0]["since"], self.GO, delta=1)

    def test_hors_paquet_ci_absente_ne_fait_pas_partir_l_horloge(self):
        # Témoin : sans exécution suivie sur la tête gelée, pas de vert, pas
        # d'horloge — aucune alerte `verdict_merge`, même deux heures après.
        self.qa_at(self.GO)
        self._outside_packet("c" * 40)
        self.now = self.GO + 2 * HEURE
        self.assertEqual([a for a in self.slo() if a["step"] == "verdict_merge"], [])

    def test_hors_paquet_ci_rouge_ne_fait_pas_partir_l_horloge(self):
        # Témoin : une CI rouge sur la tête gelée ne fait pas partir l'horloge ;
        # l'alerte GO → fusion ne doit pas réclamer la fusion avant un vert.
        self.qa_at(self.GO)
        head = "e" * 40
        self._outside_packet(head)
        self._ci_on_head(head, self.GO + 20 * 60, status="failure")
        self.now = self.GO + 2 * HEURE
        self.assertEqual([a for a in self.slo() if a["step"] == "verdict_merge"], [])

    def test_hors_paquet_ci_en_cours_ne_fait_pas_partir_l_horloge(self):
        # Témoin : la CI tourne encore (conclue à `None`) — l'horloge attend.
        self.qa_at(self.GO)
        head = "f" * 40
        self._outside_packet(head)
        self._ci_on_head(head, self.GO + 10 * 60, status="running")
        self.now = self.GO + 2 * HEURE
        self.assertEqual([a for a in self.slo() if a["step"] == "verdict_merge"], [])

    def test_hors_paquet_le_vert_d_une_autre_tete_ne_compte_pas(self):
        # La tête gelée exacte : un vert sur une autre tête ne prouve rien.
        self.qa_at(self.GO)
        head = "1" * 40
        self._outside_packet(head)
        self._ci_on_head("2" * 40, self.GO + 20 * 60)
        self.now = self.GO + 2 * HEURE
        self.assertEqual([a for a in self.slo() if a["step"] == "verdict_merge"], [])

    def test_unite_de_paquet_mesuree_contre_le_p80_sans_alerte(self):
        # #2919 : la cible est le p80 réel de la CI du paquet (7 jours) ; la
        # ligne est mesurée, jamais alertée (aucune cible d'escalade propre).
        self.qa_at(self.GO)
        self.packet(body="unités : #%d @ abcdef0" % self.lot["id"])
        for run_id, minutes in enumerate((10, 20, 30, 40), start=1):
            self._ci_run(minutes, run_id=run_id)
        self.now = self.GO + 75 * 60
        calls = []
        real = slo.lot_steps

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return real(*args, **kwargs)

        with mock.patch.object(exploitation, "_project_github",
                               return_value="manaty/ameesh"), \
                mock.patch.object(slo, "lot_steps", side_effect=spy):
            self.assertEqual(self.slo(), [])
        packet_calls = [kw for kw in calls if kw.get("packet")]
        self.assertEqual(len(packet_calls), 1, calls)
        # [600, 1200, 1800, 2400] : p80 interpolé à 2040 s.
        self.assertEqual(packet_calls[0]["p80_s"], 2040.0)

    def test_chemin_normal_p1_p80_40_min_pas_d_alerte_puis_niveau_1(self):
        # Témoin du N auditeur (#2919) : P1, GO courant hors paquet ouvert,
        # p80 40 min ; 20 min après le créneau → tenu, 41 min → niveau 1.
        self.qa_at(self.GO)
        self.db.execute("UPDATE work_items SET priority = 1 WHERE id = %s",
                        (self.lot["id"],))
        # Un porteur ouvert observe la cadence : le créneau est 00:00 ; le lot
        # n'y est pas, il garde donc l'escalade du chemin normal.
        self.packet(body="unités : #999999 @ cafebabe")
        for run_id, minutes in enumerate((20, 40, 40, 40), start=1):
            self._ci_run(minutes, run_id=run_id)
        with mock.patch.object(exploitation, "_project_github",
                               return_value="manaty/ameesh"):
            self.now = self.GO + 75 * 60          # 00:20, 20 min après le créneau
            self.assertEqual(self.slo(), [])
            self.now = self.GO + 96 * 60          # 00:41, 41 min après le créneau
            alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["threshold"]) for a in alerts],
                         [("verdict_merge", 1, 2400)])
        self.assertIn("pilot", alerts[0]["targets"])

    def test_chemin_normal_p1_sans_mesure_garde_le_repli_30_min(self):
        # Témoin cx2 (#15024) : P1 normal sans mesure CI → repli 30 min, pas
        # la cible P1 de 15 min (réservée à une exception déclarée).
        self.qa_at(self.GO)
        self.db.execute("UPDATE work_items SET priority = 1 WHERE id = %s",
                        (self.lot["id"],))
        self.packet(body="unités : #999999 @ cafebabe")
        with mock.patch.object(exploitation, "_project_github",
                               return_value="manaty/ameesh"):
            self.now = self.GO + 75 * 60          # 00:20, 20 min après le créneau
            self.assertEqual(self.slo(), [])
            self.now = self.GO + 96 * 60          # 00:41, 41 min après le créneau
            alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["threshold"]) for a in alerts],
                         [("verdict_merge", 1, 1800)])
        self.assertIn("pilot", alerts[0]["targets"])

    def test_exception_p1_garde_15_min_depuis_le_go(self):
        # Hors paquet déclaré : la cible de table (15 min en P1) court depuis
        # le GO quand la CI était déjà verte avant lui, sans le report au
        # créneau de paquet.
        self.qa_at(self.GO)
        head = "c" * 40
        self._outside_packet(head)
        self._ci_on_head(head, self.GO - 10 * 60)
        self.now = self.GO + 16 * 60
        alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["threshold"]) for a in alerts],
                         [("verdict_merge", 1, 900)])
        self.assertEqual(alerts[0]["since"], self.GO)
        self.assertEqual(alerts[0]["value"], 60)

    def test_exception_dans_un_paquet_suit_la_cadence_du_paquet(self):
        # #3487, cas réel #3449 dans h-15 (#3461) : une exception déclarée
        # pour la tête ne sort plus du paquet qui porte réellement le lot. Le
        # lot n'attend que la CI du paquet : l'horloge part du créneau (#2335)
        # et suit le repli 30 min ; aucune alerte ne prescrit une
        # réassignation. La CI propre du lot était verte avant le GO, elle ne
        # date plus rien (#3341 ne s'applique qu'hors paquet).
        self.qa_at(self.GO)
        head = "a" * 40
        self._outside_packet(head)                  # P1, comme #3449
        self._ci_on_head(head, self.GO - 10 * 60)
        carrier = self.packet(body="unités : #%d @ %s" % (self.lot["id"], head),
                              head=head)
        self._packet_ci_on_head(carrier, head, status="running", run_id=700001)
        # 00:26, 26 min après le créneau de 00:00 : dans le repli de 30 min,
        # comme l'alerte de 03:22Z (21 min après le créneau de 03:00). La ligne
        # P1 du paquet n'a pas de colonne critique : 30 min, pas 15.
        self.now = self.GO + 81 * 60
        self.assertEqual(self.slo(), [])
        # 3× le repli après le créneau : le niveau 3 est dû, et il nomme le
        # paquet et sa CI au lieu de réassigner le porteur.
        self.now = self.GO + 3 * HEURE
        alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["threshold"], a["targets"])
                          for a in alerts],
                         [("verdict_merge", 3, 1800,
                           ["pilot", "avatar", "auditeur"])])
        alert = alerts[0]
        self.assertEqual((alert["waiting"] or {}).get("what"), "packet")
        self.assertEqual((alert["waiting"] or {}).get("vehicle"), carrier["id"])
        self.assertEqual((alert["waiting"] or {}).get("ci", {}).get("state"),
                         "running")
        out = self.briefs(alert)
        self.assertEqual(sorted(out), ["auditeur", "bureau", "orch"])
        for text in out.values():
            self.assertIn("#%d" % carrier["id"], text)
            self.assertIn("run 700001", text)
            self.assertIn("do not reassign or nudge its holder", text)
            self.assertNotIn("reassign it now", text)

    def test_8155_ci_lue_sur_la_tete_composee_du_porteur(self):
        # #8155, cas #7678 : la tête relevée du porteur date d'avant la
        # recomposition ; la CI tourne sur la tête composée, poussée ensuite.
        # Le brief dit « running » et nomme le rouge, pas « not started ».
        self.qa_at(self.GO)
        head, composed = "a" * 40, "c" * 40
        self._outside_packet(head)
        self._ci_on_head(head, self.GO - 10 * 60)
        carrier = self.packet(body="unités : #%d @ %s" % (self.lot["id"], head),
                              head=head)
        self.now = self.GO + 3 * HEURE
        self._packet_ci_on_head(carrier, composed, status="running", run_id=700101,
                                workflow="mobile-android-release.yml")
        self._packet_ci_on_head(carrier, composed, status="failure", run_id=700102,
                                workflow="host-rust.yml")
        # La tête actuelle de la branche du porteur, lue à la forge.
        seen = []

        def reader(db, cfg, row, *, cache):
            seen.append(int(row["id"]))
            return lambda branch: ("sha", composed)
        with mock.patch.object(exploitation, "_carrier_head_reader", reader):
            alerts = self.slo()
        self.assertIn(int(carrier["id"]), seen)
        self.assertEqual([a["step"] for a in alerts], ["verdict_merge"])
        ci = alerts[0]["waiting"]["ci"]
        self.assertEqual((ci["state"], ci["head_sha"]), ("red", composed))
        for text in self.briefs(alerts[0]).values():
            self.assertNotIn("not started", text)
            self.assertIn("host-rust.yml", text)
            self.assertIn("mobile-android-release.yml", text)

    def test_hors_paquet_nomme_le_geste_de_fusion_directe(self):
        # #11275 : un lot relu hors paquet (exception déclarée, aucun porteur)
        # a une voie déterministe (canon §2 : feu puis fusion directe
        # --match-head-commit) ; le niveau 3 nomme ce geste, jamais une
        # réassignation générique sans issue.
        self.qa_at(self.GO)
        head = "b" * 40
        self._outside_packet(head)                  # P1 : cible 15 min
        self._ci_on_head(head, self.GO - 10 * 60)   # vert avant le GO
        self.now = self.GO + 46 * 60
        alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["targets"]) for a in alerts],
                         [("verdict_merge", 3, ["avatar", "auditeur"])])
        self.assertIsNone(alerts[0]["waiting"])
        exc = alerts[0]["packet_exception"]
        self.assertEqual((exc["exception"], exc["sha"], exc["reason"],
                          exc["fire_active"]),
                         ("incident", head, "cible rouge", False))
        self.assertIn("gh pr merge --merge --match-head-commit %s" % head,
                      alerts[0]["detail"])
        out = self.briefs(alerts[0])
        self.assertEqual(sorted(out), ["auditeur", "bureau"])
        for text in out.values():
            self.assertIn("declared packet exception `incident`", text)
            self.assertIn("gh pr merge --merge --match-head-commit %s" % head, text)
            self.assertIn("ameesh work fire %d --sha %s" % (self.lot["id"], head), text)
            self.assertNotIn("reassign it now", text)

    def test_hors_paquet_niveau_3_nomme_le_feu_actif(self):
        # #11275 : quand le feu couvre déjà la tête gelée, la cause SLO le dit
        # et le geste reste la fusion directe du feu au vert.
        self.qa_at(self.GO)
        head = "b" * 40
        self._outside_packet(head)
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor)"
            " VALUES (%s, 'fire', to_timestamp(%s), %s, 'orch')",
            (self.lot["id"], self.GO, head))
        self._ci_on_head(head, self.GO - 10 * 60)
        self.now = self.GO + 46 * 60
        alerts = self.slo()
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0]["packet_exception"]["fire_active"])
        self.assertIn("fire active on that head", alerts[0]["detail"])
        for text in self.briefs(alerts[0]).values():
            self.assertIn("fire active on %s" % head, text)
            self.assertIn("gh pr merge --merge --match-head-commit %s" % head, text)

    def test_retour_en_build_quitte_le_go_et_repart_sur_le_correctif(self):
        # #3487, cas auditeur #3450 : un lot relu, revenu en build avec un
        # correctif dû, sort de « review GO → merge ». L'étape du correctif
        # repart du retour en build ; son niveau 3 ne réassigne pas le porteur.
        self.qa_at(self.GO)
        self._return_to_build(self.GO + 30 * 60, qa_at=self.GO)
        # 46 min après le GO : l'ancienne horloge GO → merge aurait déjà
        # dépassé sa cible (30 min) ; il n'en reste aucune ligne.
        self.now = self.GO + 46 * 60
        self.assertEqual([a for a in self.slo() if a["step"] == "verdict_merge"], [])
        # 3× la cible du correctif (2 h) après le retour : niveau 3, geste sur
        # le correctif, jamais une réassignation du porteur.
        self.now = self.GO + 30 * 60 + 6 * HEURE
        all_alerts = self.slo()
        alerts = [a for a in all_alerts if a["step"] == "blocked_freeze"]
        self.assertEqual([(a["level"], a["targets"], a["returned"]) for a in alerts],
                         [(3, ["avatar", "auditeur"], True)])
        self.assertEqual([a for a in all_alerts if a["step"] == "build_quiet"], [])
        out = self.briefs(alerts[0])
        self.assertEqual(sorted(out), ["auditeur", "bureau"])
        for text in out.values():
            self.assertIn("returning to build", text)
            self.assertIn("do not reassign the holder", text)
            self.assertNotIn("reassign it now", text)
            self.assertNotIn("ameesh work assign", text)

    def test_retire_d_un_paquet_attend_le_correctif_puis_le_regel(self):
        # #4028, cas #3986 dans h-42 : retiré du paquet pour un test négatif,
        # le lot repasse en build (paquet-horaire). Il attend le correctif de
        # son assigné ; le niveau 3 ne demande plus de l'inclure au paquet.
        self.qa_at(self.GO)
        self._return_to_build(self.GO + 30 * 60, qa_at=self.GO)
        self.now = self.GO + 30 * 60 + 6 * HEURE
        alerts = [a for a in self.slo() if a["level"] == 3]
        self.assertEqual([a["step"] for a in alerts], ["blocked_freeze"])
        self.assertEqual(alerts[0]["waiting"]["what"], "fix")
        self.assertEqual(alerts[0]["waiting"]["who"], self.lot["assignee"])
        for text in self.briefs(alerts[0]).values():
            self.assertNotIn("include it in the next package", text)
        # Regel après l'exclusion : le GO est caduc, le lot revient en qa et
        # n'attend plus le correctif.
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, actor, sha)"
            " VALUES (%s, 'frozen', to_timestamp(%s), 'dev', %s)",
            (self.lot["id"], self.now, "e" * 40))
        work.move(self.db, self.lot["id"], "qa")
        rows = storage.of(self.db).operations.open_lots_activity(None)
        info = stagnation.describe(self.db, rows, now=self.now,
                                   open_items=rows)[self.lot["id"]]
        self.assertNotEqual(info["waiting"]["what"], "fix")

    def test_exclusion_a_la_limite_des_boucles_repasse_en_build(self):
        # #4043 (relecture #4028, cas #3961) : à loops == MAX_QA_LOOPS, un
        # renvoi d'auteur est refusé, mais le retrait d'un paquet n'est pas
        # une boucle : le lot repasse en build avec sa trace, loops inchangé,
        # et attend le correctif ; le niveau 3 ne réclame plus son inclusion.
        self.qa_at(self.GO)
        self.db.execute("UPDATE work_items SET loops = %s WHERE id = %s",
                        (work.MAX_QA_LOOPS, self.lot["id"]))
        with self.assertRaises(work.WorkError):
            work.move(self.db, self.lot["id"], "build")
        self._return_to_build(self.GO + 30 * 60, qa_at=self.GO, package_exclusion=True)
        item = work.get(self.db, self.lot["id"])
        self.assertEqual((item["state"], int(item["loops"])),
                         ("build", work.MAX_QA_LOOPS))
        self.now = self.GO + 30 * 60 + 6 * HEURE
        alerts = [a for a in self.slo() if a["level"] == 3]
        self.assertEqual([a["step"] for a in alerts], ["blocked_freeze"])
        self.assertEqual(alerts[0]["waiting"]["what"], "fix")
        for text in self.briefs(alerts[0]).values():
            self.assertNotIn("include it in the next package", text)

    def test_ci_du_paquet_verte_seulement_si_tous_les_workflows_le_sont(self):
        # #3487 (avis cx3) : un workflow vert n'efface pas un autre en cours ou
        # rouge sur la même tête ; l'état nommé est le plus actionnable.
        head = "a" * 40
        carrier = self.packet(body="unités : #999999 @ cafebabe", head=head)
        wait = {"vehicle": carrier["id"], "head": head}
        st = storage.of(self.db)
        self._packet_ci_on_head(carrier, head, status="running", run_id=710001,
                                workflow="tests.yml")
        self._packet_ci_on_head(carrier, head, status="success", run_id=710002,
                                workflow="ui.yml")
        ci = exploitation._packet_ci(st, wait)
        self.assertEqual((ci["state"], ci["run_id"]), ("running", 710001))
        self._packet_ci_on_head(carrier, head, status="failure", run_id=710003,
                                workflow="tests.yml")
        ci = exploitation._packet_ci(st, wait)
        self.assertEqual((ci["state"], ci["run_id"]), ("red", 710003))
        self._packet_ci_on_head(carrier, head, status="success", run_id=710004,
                                workflow="tests.yml")
        ci = exploitation._packet_ci(st, wait)
        self.assertEqual((ci["state"], ci["workflows"]), ("green", 2))

    def test_exception_d_une_autre_tete_ne_sort_pas_du_paquet(self):
        # Une exception ne couvre que sa tête : le nouveau gel reste dans le
        # paquet, mesuré au p80 et sans alerte.
        self.qa_at(self.GO)
        head = "b" * 40
        self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                        (head, self.lot["id"]))
        self.packet(body="unités : #%d @ %s" % (self.lot["id"], head))
        packet_guard.declare(self.db, self.lot["id"], "incident",
                             "ancienne tête", "a" * 40, actor="dev1")
        self.now = self.GO + 125 * 60
        with mock.patch.object(exploitation, "_project_github",
                               return_value="manaty/ameesh"):
            self.assertEqual(self.slo(), [])


class CIHeadTest(unittest.TestCase):
    """#3341 : la lecture du vert de la CI sur la tête gelée exacte.

    `_ci_green_on_head` est le seul lecteur : il rend l'instant de conclusion
    de la dernière exécution verte de chaque workflow, ou None sans vert. Une
    CI rouge, en cours, annulée, absente ou lue sur une autre tête ne prouve
    rien.
    """

    class _Ci:
        def __init__(self, rows=None, error=None):
            self.rows = rows or []
            self.error = error

        def for_lot(self, lot, limit):
            if self.error is not None:
                raise self.error
            return self.rows

    class _St:
        def __init__(self, rows=None, error=None):
            self.ci = CIHeadTest._Ci(rows, error)

    @staticmethod
    def _run(head, status, at, *, run_id=1, workflow="tests.yml", attempt=1):
        return {"repo": "manaty/ameesh", "run_id": run_id, "head_sha": head,
                "status": status, "concluded_ts": at, "run_attempt": attempt,
                "workflow": workflow}

    def test_le_gel_prime_sur_la_tete_de_branche(self):
        head = "a" * 40
        marks = [{"kind": "frozen", "sha": head[:12], "at_ts": 1}]
        row = {"id": 1, "branch_head": "b" * 40}
        self.assertEqual(exploitation._ci_green_on_head(
            self._St([self._run(head, "success", 120.0)]), row, marks), 120.0)
        # Le vert de la tête de branche ne vaut pas pour le gel exact.
        self.assertIsNone(exploitation._ci_green_on_head(
            self._St([self._run("b" * 40, "success", 120.0)]), row, marks))

    def test_sans_gel_la_tete_de_branche_de_l_exception(self):
        head = "c" * 40
        row = {"id": 1, "branch_head": head}
        self.assertEqual(exploitation._ci_green_on_head(
            self._St([self._run(head, "success", 240.0)]), row, []), 240.0)
        # Un jalon de gel symbolique ne prouve aucune tête : la branche fait foi.
        self.assertEqual(exploitation._ci_green_on_head(
            self._St([self._run(head, "success", 240.0)]), row,
            [{"kind": "frozen", "sha": "HEAD", "at_ts": 1}]), 240.0)

    def test_dernier_essai_du_workflow_l_emporte(self):
        # Une relance verte après un premier rouge : la dernière exécution du
        # workflow dit le vert (une nouvelle exécution, pas un rerun).
        head = "d" * 40
        rows = [self._run(head, "failure", 60.0, run_id=1),
                self._run(head, "success", 180.0, run_id=2)]
        self.assertEqual(exploitation._ci_green_on_head(
            self._St(rows), {"id": 1, "branch_head": head}, []), 180.0)

    def test_une_ci_rouge_en_cours_ou_annulee_ne_prouve_pas_le_vert(self):
        head = "e" * 40
        for status in ("failure", "running", "cancelled", "superseded"):
            with self.subTest(status=status):
                rows = [self._run(head, "success", 60.0, run_id=1),
                        self._run(head, status, 120.0, run_id=2)]
                self.assertIsNone(exploitation._ci_green_on_head(
                    self._St(rows), {"id": 1, "branch_head": head}, []))

    def test_un_workflow_annule_n_est_pas_masque_par_un_autre_vert(self):
        # B1 (#3341, relecture cx1) : chaque workflow retenu doit être vert et
        # conclu. Un succès de `tests.yml` ne vaut pas un vert si `sql.yml` est
        # annulé sur la même tête.
        head = "7" * 40
        rows = [self._run(head, "success", 100.0, run_id=1, workflow="tests.yml"),
                self._run(head, "cancelled", 200.0, run_id=2, workflow="sql.yml")]
        self.assertIsNone(exploitation._ci_green_on_head(
            self._St(rows), {"id": 1, "branch_head": head}, []))
        rows[1] = self._run(head, "success", 200.0, run_id=2, workflow="sql.yml")
        self.assertEqual(exploitation._ci_green_on_head(
            self._St(rows), {"id": 1, "branch_head": head}, []), 200.0)

    def test_un_nouveau_run_prime_sur_un_ancien_run_relance(self):
        # B2 (#3341, relecture cx1) : l'attempt est local au run_id. Un ancien
        # run_id=1 relancé (attempt=2, vert) ne doit pas masquer le nouveau
        # run_id=2 (attempt=1, encore en cours) : la chronologie est le run_id.
        head = "8" * 40
        rows = [self._run(head, "success", 100.0, run_id=1, attempt=2),
                self._run(head, "running", None, run_id=2, attempt=1)]
        self.assertIsNone(exploitation._ci_green_on_head(
            self._St(rows), {"id": 1, "branch_head": head}, []))
        rows[1] = self._run(head, "success", 200.0, run_id=2, attempt=1)
        self.assertEqual(exploitation._ci_green_on_head(
            self._St(rows), {"id": 1, "branch_head": head}, []), 200.0)

    def test_deux_workflows_le_vert_est_la_derniere_conclusion(self):
        head = "f" * 40
        rows = [self._run(head, "success", 100.0, run_id=1, workflow="tests.yml"),
                self._run(head, "success", 300.0, run_id=2, workflow="sql.yml")]
        self.assertEqual(exploitation._ci_green_on_head(
            self._St(rows), {"id": 1, "branch_head": head}, []), 300.0)
        rows[1] = self._run(head, "running", None, run_id=2, workflow="sql.yml")
        self.assertIsNone(exploitation._ci_green_on_head(
            self._St(rows), {"id": 1, "branch_head": head}, []))

    def test_lecture_en_echec_ou_tete_absente_ne_prouve_rien(self):
        self.assertIsNone(exploitation._ci_green_on_head(
            self._St(error=RuntimeError("db")), {"id": 1, "branch_head": "a" * 40}, []))
        self.assertIsNone(exploitation._ci_green_on_head(
            self._St([self._run("a" * 40, "success", 60.0)]),
            {"id": 1, "branch_head": ""}, []))
