# SPDX-License-Identifier: AGPL-3.0-only
"""#11743 : une empreinte tenue par un lot en build sans commit depuis 2 h,
ou par un lot en hold ou réveil daté, ne retient plus un lot démarrable."""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import canon, plan, planned_waits, slo, storage, sous_utilisation, work
from ameesh import work_footprints as fp
from ameesh.storage.postgres.work import WorkItems

from .test_4173_empreinte import _Empreintes

HEURE = 3600.0
PATH = "src/ameesh/backlog.py"


class _Dormante(_Empreintes):
    def pair(self, *, app="nexlink", path=PATH, occupant="occupant"):
        premier = self.lot(occupant, app=app)
        second = self.lot("voisin qui attend", app=app, priority=1)
        self.footprint(premier, path)
        self.footprint(second, path)
        self.give(premier, "human:proprio")
        return premier, second

    def validate(self, item, sha="a" * 40):
        storage.of(self.db).work.add_milestone(
            int(item["id"]), "frozen", sha=sha, actor="test", verdict=None, note="")
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (item["id"],))
        return sha

    def build(self, item, *, hours=3.0, branch_head=False):
        self.db.execute(
            "UPDATE work_items SET state = 'build', started_at = now() - make_interval(secs => %s),"
            " updated_at = now() - make_interval(secs => %s),"
            " branch_head_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id = %s",
            (hours * HEURE, hours * HEURE, bool(branch_head), int(item["id"])))

    def turn(self, item, *, hours=0.0):
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, work_item_id, started_at, recorded_at)"
            " VALUES ('dev1', 'claude', %s, now() - make_interval(secs => %s),"
            " now() - make_interval(secs => %s))",
            (int(item["id"]), hours * HEURE, hours * HEURE))

    def taken(self, limit=20):
        return [row["id"] for row in storage.of(self.db).work.unassigned_lots(limit)]

    def notes(self, item):
        return [row["note"] for row in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s ORDER BY id",
            (int(item["id"]),))]

    def row(self, item):
        rows = storage.of(self.db).operations.open_lots_activity(None)
        return next((row for row in rows if int(row["id"]) == int(item["id"])), None)

    def blockers(self, second):
        """Les quatre chemins de décision pour `second` : les deux lectures
        d'attente et, en amont, le SQL de la prise (via `taken`/`assign`)."""
        lots = storage.of(self.db).operations.open_lots_activity(None)
        item = next((row for row in lots if int(row["id"]) == int(second["id"])), None)
        assert item is not None, "lot %s absent des lots ouverts" % second["id"]
        paths: dict = {}
        for row in storage.of(self.db).work_footprints.for_items(
                [int(row["id"]) for row in lots]):
            paths.setdefault(int(row["work_item_id"]), []).append(str(row["path"]))
        slo_ids = sorted({int(row["id"]) for row in slo.footprint_blockers(
            item, lots, paths, released=fp.non_blocking_open_lots(self.db))})
        su = sous_utilisation.footprint_blockers(self.db, [item], lots)
        su_ids = sorted({int(row["id"]) for row in su.get(int(second["id"]), ())})
        return slo_ids, su_ids

    def assert_released(self, premier, second, path=PATH):
        self.assertIn(second["id"], self.taken())
        slo_ids, su_ids = self.blockers(second)
        self.assertNotIn(premier["id"], slo_ids)
        self.assertNotIn(premier["id"], su_ids)
        work.assign(self.db, second["id"], "human:autre", actor="test")
        self.assertEqual(work.get(self.db, second["id"])["assignee"], "human:autre")
        occupant_notes = self.notes(premier)
        started_notes = self.notes(second)
        self.assertTrue(any(
            "#%d" % second["id"] in note and path in note
            for note in occupant_notes), occupant_notes)
        self.assertTrue(any(
            "#%d" % premier["id"] in note and path in note
            for note in started_notes), started_notes)
        self.assertTrue(any("not blocking" in note for note in started_notes))
        self.assertTrue(any(
            "rebase" in note and "delta" in note for note in occupant_notes))
        self.assertEqual(fp.paths_of(self.db, premier["id"]), [path])

    def assert_retained(self, premier, second):
        self.assertNotIn(second["id"], self.taken())
        slo_ids, su_ids = self.blockers(second)
        self.assertIn(premier["id"], slo_ids)
        self.assertIn(premier["id"], su_ids)
        with self.assertRaises(work.WorkError) as ctx:
            work.assign(self.db, second["id"], "human:autre", actor="test")
        self.assertIn("footprint overlaps", str(ctx.exception))
        self.assertIsNone(work.get(self.db, second["id"])["assignee"])


class EmpreinteDormanteTest(_Dormante):
    def test_build_dormant_libere_les_quatre_chemins_et_avertit_les_deux_lots(self):
        premier, second = self.pair()
        self.build(premier)
        self.assert_released(premier, second)

    def test_build_avec_commit_recent_retient(self):
        premier, second = self.pair()
        self.build(premier, branch_head=True)
        self.assert_retained(premier, second)

    def test_build_avec_tour_recent_retient(self):
        premier, second = self.pair()
        self.build(premier)
        self.turn(premier)
        self.assert_retained(premier, second)

    def test_build_debute_ou_reprend_recemment_avec_vieille_tete_retient(self):
        # B de mty-amh-impl-11 : un lot repris en build garde son empreinte,
        # même si sa tête de branche (et son dernier tour) datent de plus de
        # 2 h ; le début ou la reprise effective compte comme activité.
        for column in ("started_at", "updated_at"):
            with self.subTest(column=column):
                app = "nexlink-" + column
                premier, second = self.pair(app=app)
                self.build(premier)
                self.db.execute(
                    "UPDATE work_items SET branch_head_at = now() - interval '3 hours'"
                    " WHERE id = %s", (int(premier["id"]),))
                self.db.execute(
                    "UPDATE work_items SET " + column + " = now() WHERE id = %s",
                    (int(premier["id"]),))
                self.assert_retained(premier, second)

    def test_hold_actif_libere(self):
        premier, second = self.pair()
        work.note(self.db, premier["id"],
                  "hold: attente owner : signer le go", actor="human:proprio")
        self.assert_released(premier, second)

    def test_hold_leve_rebloque(self):
        premier, second = self.pair()
        work.note(self.db, premier["id"],
                  "hold: attente owner : signer le go", actor="human:proprio")
        self.assertIn(second["id"], self.taken())
        work.note(self.db, premier["id"], "unhold: go owner reçu",
                  actor="human:proprio")
        self.assert_retained(premier, second)

    def test_reveil_date_libere(self):
        premier, second = self.pair()
        self.db.execute("UPDATE work_items SET wake_at = now() + interval '2 hours'"
                        " WHERE id = %s", (premier["id"],))
        self.assert_released(premier, second)

    def test_reveil_echu_retient(self):
        premier, second = self.pair()
        self.db.execute("UPDATE work_items SET wake_at = now() - interval '1 hour'"
                        " WHERE id = %s", (premier["id"],))
        self.assert_retained(premier, second)

    def test_auto_empilement_du_valide_seul(self):
        premier, second = self.pair()
        self.validate(premier)
        self.assertIn(second["id"], self.taken())
        row = WorkItems(self.db).assign(
            second["id"], "claude1", current=None, note="t", actor="t",
            ready_only=True)
        self.assertIsNotNone(row)
        edges = storage.of(self.db).work_dependencies.for_items([second["id"]])
        self.assertIn(int(premier["id"]), {int(edge["blocker_id"]) for edge in edges})
        self.assertTrue(any(
            "Dependency added: lot #%d" % premier["id"] in note
            for note in self.notes(second)))

    def test_auto_empilement_du_valide_avec_un_autre_occupant_reste_bloque(self):
        for state in ("qa", "build", "intake"):
            with self.subTest(state=state):
                app = "nexlink-" + state
                valide = self.lot("validé", app=app)
                autre = self.lot("occupant %s" % state, app=app)
                second = self.lot("second", app=app, priority=1)
                for item in (valide, autre):
                    self.footprint(item, PATH)
                self.footprint(second, PATH)
                self.give(valide, "human:proprio")
                self.give(autre, "human:proprio")
                self.validate(valide)
                if state != "intake":
                    self.db.execute("UPDATE work_items SET state = %s WHERE id = %s",
                                    (state, int(autre["id"])))
                self.assertNotIn(second["id"], self.taken())
                self.assertIsNone(WorkItems(self.db).assign(
                    second["id"], "claude1", current=None, note="t", actor="t",
                    ready_only=True))
                with self.assertRaises(work.WorkError) as ctx:
                    work.assign(self.db, second["id"], "human:autre", actor="test")
                self.assertIn("#%d" % autre["id"], str(ctx.exception))
                self.assertEqual(
                    storage.of(self.db).work_dependencies.for_items([second["id"]]), [])

    def test_affichage_file_donne_le_footprint_et_non_start(self):
        premier, second = self.pair()
        rows = plan.annotate(self.db, [work.get(self.db, second["id"])],
                             now=time.time())
        detail = rows[0]["waiting_for"]
        self.assertEqual(detail["what"], "footprint")
        self.assertEqual(detail["label"],
                         "footprint of #%d (#3185)" % premier["id"])
        from ameesh import stagnation
        self.assertEqual(stagnation.legacy(detail), "fusion")

    def test_un_lot_dans_un_paquet_ouvert_reste_bloquant(self):
        premier, second = self.pair()
        self.build(premier)
        paquet = self.lot("porteur du paquet", branch="integration/paquet-11743")
        self.db.execute(
            "INSERT INTO work_packet_members(package_id, work_item_id,"
            " package_branch, base_sha, head_sha, unit_sha, source_sha,"
            " frozen_sha, recorded_by)"
            " VALUES (%s, %s, 'integration/paquet-11743', %s, %s, %s, '', %s, 'test')",
            (paquet["id"], premier["id"], "a" * 40, "b" * 40, "c" * 40,
             "c" * 40))
        self.assertNotIn(second["id"], self.taken())
        with self.assertRaises(work.WorkError):
            work.assign(self.db, second["id"], "human:autre", actor="test")
        work.close(self.db, paquet["id"], abandoned=True, actor="test")
        self.assertIn(second["id"], self.taken())


class CoutLectureTest(_Dormante):
    def test_les_holds_sont_lus_en_une_passe_sans_relire_le_canon_par_auteur(self):
        # B de l'auditeur : active_holds_for ne relit ni le canon ni le
        # registre par auteur de hold (chemin chaud de la prise, du plan et
        # du SLO).
        premier, _ = self.pair()
        for name in ("agent-un", "agent-deux", "agent-trois"):
            self.agent(name)
            work.note(self.db, int(premier["id"]), "hold: attente CI " + name,
                      actor=name)
        work.note(self.db, int(premier["id"]),
                  "hold: attente owner : signer le go", actor="human:proprio")
        with mock.patch.object(canon, "load_configured", wraps=canon.load_configured) as read, \
                mock.patch.object(planned_waits, "_human_agent_rows",
                                  wraps=planned_waits._human_agent_rows) as agents_read:
            holds = fp.active_holds_for(self.db, [int(premier["id"])])
        self.assertEqual(len(holds.get(int(premier["id"]), [])), 4)
        self.assertEqual(agents_read.call_count, 1)
        self.assertLessEqual(read.call_count, 2)


if __name__ == "__main__":
    unittest.main()
