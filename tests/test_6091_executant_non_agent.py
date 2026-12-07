# SPDX-License-Identifier: AGPL-3.0-only
"""#6091 (manaty/ameesh#4642, écart 4) : un exécutant externe non-agent (le
serveur Contoso) se déclare avec un responsable humain, se réserve comme un agent
externe, et n'est jamais confondu avec un agent réveillable."""
from __future__ import annotations

import json
import threading
from unittest import mock

from ameesh import backlog, registry, storage, work

from .test_l119_backlog import HEURE, _Base


class ExecutantNonAgentTest(_Base):
    def declare(self, name="system:contoso", responsible="human:proprio", **kw):
        kw.setdefault("actor", "human:proprio")
        return work.declare_external_executor(
            self.db, name, responsible, cfg=self.cfg, **kw)

    def reserve(self, title="geste contoso", executor="system:contoso", **kw):
        item = work.add(self.db, title=title, app="nexlink",
                        external_executor=executor, actor="human:proprio",
                        cfg=self.cfg, **kw)
        # L165 laisse un lot tout juste créé à qui l'a créé (5 min).
        self.db.execute("UPDATE work_items SET created_at = created_at"
                        " - make_interval(secs => %s) WHERE id = %s",
                        (HEURE, item["id"]))
        return work.get(self.db, item["id"])

    # -- déclaration ---------------------------------------------------------
    def test_un_systeme_declare_se_reserve_et_n_est_pas_un_agent(self):
        row = self.declare(note="adaptateur Contoso du backlog")
        self.assertEqual(row["name"], "system:contoso")
        self.assertEqual(row["responsible"], "human:proprio")
        self.assertEqual(row["note"], "adaptateur Contoso du backlog")
        self.assertIsNone(row.get("retired_at"))
        # Jamais un agent : rien dans le registre, rien de réveillable.
        self.assertIsNone(registry.get(self.db, "system:contoso"))
        self.assertFalse(registry.wakeable(self.db, self.cfg, "system:contoso")[0])
        # Le système est réservable, pas attribuable.
        lot = self.reserve()
        self.assertEqual(lot["external_executor"], "system:contoso")
        self.assertIsNone(lot["assignee"])
        with self.assertRaises(work.WorkError) as raised:
            work.assign(self.db, lot["id"], "system:contoso")
        self.assertIn("reserved to system:contoso", str(raised.exception))
        self.assertIn("not assignable", str(raised.exception))
        with self.assertRaises(work.WorkError) as raised:
            work.delegate(self.db, lot["id"], "system:contoso", within="30m",
                          actor="human:proprio", cfg=self.cfg)
        self.assertIn("reserved to system:contoso", str(raised.exception))
        # L165 ne le prend pas ; la levée ne le rend pas prenable dans la
        # minute (#8375) : elle est un passage de main, pas une nouvelle
        # demande. Sans preuve de livraison, il revient à la file après la
        # fenêtre de clôture.
        self.agent("claude1", team="nexlink")
        self.assertNotIn(lot["id"],
                         [i["id"] for i in storage.of(self.db).work.unassigned_lots(10)])
        self.assertEqual(self.take(), [])
        work.set_external_executor(self.db, lot["id"], None, actor="human:proprio",
                                   cfg=self.cfg, clear=True)
        self.assertEqual(self.take(), [])
        self.db.execute(
            "UPDATE work_item_events SET created_at = created_at"
            " - make_interval(secs => %s) WHERE work_item_id = %s",
            (backlog.EXTERNAL_RELEASE_GRACE_S + 60, lot["id"]))
        self.assertEqual([t["item"]["id"] for t in self.take()], [lot["id"]])

    def test_un_systeme_non_declare_est_refuse_et_dit_comment_faire(self):
        with self.assertRaises(work.WorkError) as raised:
            work.add(self.db, title="geste contoso", app="nexlink",
                     external_executor="system:contoso", actor="human:proprio",
                     cfg=self.cfg)
        self.assertIn("not declared", str(raised.exception))
        self.assertIn("--declare system:contoso", str(raised.exception))
        self.assertIn("--responsible human:<id>", str(raised.exception))
        lot = work.add(self.db, title="lot", app="nexlink")
        with self.assertRaises(work.WorkError) as raised:
            work.set_external_executor(self.db, lot["id"], "system:contoso",
                                       actor="human:proprio", cfg=self.cfg)
        self.assertIn("not declared", str(raised.exception))

    def test_redeclare_meme_responsable_idempotent_autre_refuse(self):
        self.declare(note="première note")
        row = self.declare(note="note corrigée")
        self.assertEqual(row["responsible"], "human:proprio")
        self.assertEqual(row["note"], "note corrigée")
        self.assertEqual(len(work.external_executors(self.db)), 1)
        with self.assertRaises(work.WorkError) as raised:
            self.declare(responsible="human:autre")
        self.assertIn("already declared with responsible human:proprio",
                      str(raised.exception))
        self.assertEqual(work.external_executors(self.db)[0]["responsible"],
                         "human:proprio")

    def test_noms_et_responsables_invalides(self):
        for bad in ("contoso", "system:", "system:deux mots", "system:-x",
                    "system:" + "a" * 65):
            with self.subTest(name=bad):
                with self.assertRaises(work.WorkError):
                    self.declare(name=bad)
        with self.assertRaises(work.WorkError) as raised:
            self.declare(responsible="bureau")
        self.assertIn("is a human (human:<id>)", str(raised.exception))
        # Un nom nu d'humain déjà résolu en base est normalisé.
        self.agent("bureau", responsible="human:proprio")
        row = self.declare(name="system:relais", responsible="proprio")
        self.assertEqual(row["responsible"], "human:proprio")

    def test_retrait_sans_toucher_aux_lots_deja_reserves(self):
        self.declare()
        lot = self.reserve()
        retired = work.retire_external_executor(
            self.db, "system:contoso", actor="human:proprio", cfg=self.cfg)
        self.assertIsNotNone(retired.get("retired_at"))
        self.assertEqual(work.get(self.db, lot["id"])["external_executor"],
                         "system:contoso")
        # Plus de nouvelle réservation, ni déclaration ressuscitée.
        with self.assertRaises(work.WorkError) as raised:
            self.reserve(title="second geste")
        self.assertIn("was retired", str(raised.exception))
        with self.assertRaises(work.WorkError) as raised:
            self.declare()
        self.assertIn("was retired", str(raised.exception))
        # La levée reste possible sur le lot existant.
        work.set_external_executor(self.db, lot["id"], None, actor="human:proprio",
                                   cfg=self.cfg, clear=True)
        self.assertIsNone(work.get(self.db, lot["id"])["external_executor"])
        # Le retrait est idempotent ; un nom inconnu est refusé.
        again = work.retire_external_executor(
            self.db, "system:contoso", actor="human:proprio", cfg=self.cfg)
        self.assertEqual(again["name"], "system:contoso")
        with self.assertRaises(work.WorkError):
            work.retire_external_executor(self.db, "system:autre",
                                          actor="human:proprio", cfg=self.cfg)
        # La déclaration retirée reste lisible pour la trace.
        self.assertEqual([r["name"] for r in work.external_executors(
            self.db, include_retired=True)], ["system:contoso"])
        self.assertEqual(work.external_executors(self.db), [])

    def _course_retrait(self, action):
        """#6091 (B cx1) : le retrait commite APRÈS la lecture active mais
        AVANT l'écriture du lot. La relecture `SELECT … FOR SHARE` de la
        transaction d'écriture doit voir le retrait et refuser sans rien
        écrire. `action(db)` est la réservation (création ou pose)."""
        self.declare()
        lue = threading.Event()
        reprendre = threading.Event()
        vrai = work.check_external_executor
        resultat = {}

        def check_puis_attendre(db, executor, *, cfg=None):
            out = vrai(db, executor, cfg=cfg)
            lue.set()
            reprendre.wait(timeout=60)
            return out

        db1, db2 = self.connect(), self.connect()

        def reserver():
            try:
                resultat["out"] = action(db1)
            except Exception as exc:  # noqa: BLE001 - rendu au test
                resultat["refus"] = exc

        def retirer():
            try:
                if not lue.wait(timeout=60):
                    resultat["retrait"] = "lecture non atteinte"
                    return
                resultat["retrait"] = work.retire_external_executor(
                    db2, "system:contoso", actor="human:proprio", cfg=self.cfg)
            except Exception as exc:  # noqa: BLE001 - rendu au test
                resultat["retrait"] = exc
            finally:
                reprendre.set()

        try:
            with mock.patch.object(work, "check_external_executor",
                                   side_effect=check_puis_attendre):
                threads = [threading.Thread(target=reserver),
                           threading.Thread(target=retirer)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=90)
                self.assertFalse(any(thread.is_alive() for thread in threads))
        finally:
            db1.close()
            db2.close()
        self.assertIn("refus", resultat, resultat)
        self.assertIn("was retired before", str(resultat["refus"]))
        self.assertIsNone(resultat.get("out"))
        self.assertIsNotNone(resultat.get("retrait"))

    def test_course_retrait_pendant_la_creation_refusee_sans_lot(self):
        self._course_retrait(lambda db: work.add(
            db, title="geste contoso", app="nexlink",
            external_executor="system:contoso", actor="human:proprio", cfg=self.cfg))
        rows = self.db.query("SELECT count(*) AS n FROM work_items"
                             " WHERE title = %s", ("geste contoso",))
        self.assertEqual(int(rows[0]["n"]), 0)

    def test_course_retrait_pendant_la_reservation_refusee(self):
        lot = work.add(self.db, title="lot à réserver", app="nexlink",
                       actor="human:proprio", cfg=self.cfg)
        self._course_retrait(lambda db: work.set_external_executor(
            db, lot["id"], "system:contoso", actor="human:proprio", cfg=self.cfg))
        self.assertIsNone(work.get(self.db, lot["id"])["external_executor"])

    def test_les_agents_externes_existants_ne_changent_pas(self):
        self.agent("bureau", harness="codex", responsible="human:proprio")
        self.db.execute("UPDATE agent_registry SET mode = 'externe'"
                        " WHERE name = 'bureau'")
        lot = work.add(self.db, title="geste bureau", app="nexlink",
                       external_executor="bureau", actor="human:proprio",
                       cfg=self.cfg)
        self.assertEqual(lot["external_executor"], "bureau")
        self.assertIsNone(storage.of(self.db).external_executors.get("bureau"))
        # Un `system:…` déclaré n'entre pas dans le registre, et un agent
        # `execute` reste refusé comme exécutant externe.
        self.declare()
        with self.assertRaises(work.WorkError) as raised:
            work.add(self.db, title="lot", app="nexlink",
                     external_executor="bureau2", actor="human:proprio",
                     cfg=self.cfg)
        self.assertIn("not in the registry", str(raised.exception))

    # -- CLI -----------------------------------------------------------------
    def test_cli_declare_liste_et_retire(self):
        proc = self.mesh("work", "external-executor", "--declare", "system:contoso",
                         "--responsible", "human:proprio", "--note", "Contoso",
                         "--actor", "human:proprio", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["name"], "system:contoso")
        self.assertEqual(out["responsible"], "human:proprio")
        self.assertEqual(out["note"], "Contoso")
        proc = self.mesh("work", "external-executor", "--list")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("system:contoso", proc.stdout)
        self.assertIn("human:proprio", proc.stdout)
        proc = self.mesh("work", "external-executor", "--list", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r["name"] for r in json.loads(proc.stdout)],
                         ["system:contoso"])
        proc = self.mesh("work", "external-executor", "--retire", "system:contoso",
                         "--actor", "human:proprio")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("retired", proc.stdout)
        proc = self.mesh("work", "external-executor", "--list")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no declared non-agent external executor", proc.stdout)
        proc = self.mesh("work", "external-executor", "--list",
                         "--include-retired", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r["name"] for r in json.loads(proc.stdout)],
                         ["system:contoso"])

    def test_cli_reserve_et_clear_un_systeme(self):
        self.declare()
        proc = self.mesh("work", "add", "--title", "geste contoso", "--app", "agence-x",
                         "--new-project", "--external-executor", "system:contoso",
                         "--actor", "human:proprio")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("executor : system:contoso (external, reserved; not assigned",
                      proc.stdout)
        lot_id = int(proc.stdout.split("#")[1].split()[0])
        item = work.get(self.db, lot_id)
        self.assertEqual(item["external_executor"], "system:contoso")
        self.assertIsNone(item["assignee"])
        proc = self.mesh("work", "show", str(lot_id))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("non-agent system, responsible human:proprio", proc.stdout)
        proc = self.mesh("work", "external-executor", str(lot_id), "--clear",
                         "--actor", "human:proprio")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("external executor cleared", proc.stdout)
        self.assertIsNone(work.get(self.db, lot_id)["external_executor"])

    def test_cli_garde_les_gestes_separes(self):
        proc = self.mesh("work", "external-executor", "--declare", "system:contoso")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--responsible", proc.stderr)
        proc = self.mesh("work", "external-executor", "--declare", "system:contoso",
                         "--responsible", "human:proprio",
                         "--retire", "system:contoso")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("two different gestures", proc.stderr)
        proc = self.mesh("work", "external-executor", "--list", "12")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--list goes alone", proc.stderr)
        proc = self.mesh("work", "external-executor",
                         "--responsible", "human:proprio")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--responsible/--note go with --declare", proc.stderr)
