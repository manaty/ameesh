# SPDX-License-Identifier: AGPL-3.0-only
"""#11829 (point 3 de #11827, cas nexlink #10112) : un lot de publication ne
passe « delivered » que quand la version publiée de son composant contient
sa fusion. La fusion du bump sans build laisse le lot ouvert, « en attente
de publication » ; la version publiée qui l'atteint le ferme. Un lot sans
déclaration n'est pas affecté ; toute lecture impossible retient."""
from __future__ import annotations

import json
import os
import stat
import unittest
from unittest import mock

from ameesh import mechanics, plan_git, publication_gate as gate, storage, work

from .test_canon import git
from .test_l1616_mechanics import MECHANICS
from .test_plan import _PlanDb

CANON = MECHANICS.replace("projects: {}", """projects:
  nexlink:
    publishables:
      components:
        mobile:
          kind: mobile-app
          main: {path: app.json, json: expo.version}
          published: {command: [%s]}""")


class DeclarationTest(unittest.TestCase):
    def test_l_enonce_declare_une_ligne_seule(self):
        self.assertEqual(gate.declared("Bump.\nPublication : mobile\nTests."), "mobile")
        self.assertEqual(gate.declared("**Publication :** mobile."), "mobile")
        # de la prose n'est pas une déclaration
        self.assertEqual(gate.declared("Publication : après la release du 12"), "")
        self.assertEqual(gate.declared("La publication : mobile suivra"), "")

    def test_la_derniere_marque_fait_foi_et_la_levee_l_efface(self):
        self.assertEqual(gate.marking([], "Publication : mobile")["component"], "mobile")
        events = [{"note": "publication: desktop", "actor": "pilote", "created_ts": 2.0}]
        self.assertEqual(gate.marking(events, "Publication : mobile"),
                         {"component": "desktop", "by": "pilote", "since": 2.0})
        events.append({"note": "publication lifted: aucun build attendu", "actor": "pilote"})
        self.assertIsNone(gate.marking(events, "Publication : mobile"))
        self.assertIsNone(gate.marking([{"note": "publication: prévue jeudi soir"}]))


class PublicationGateTest(_PlanDb):
    """Un dépôt `main`, une version dans `app.json`, une version publiée lue
    par une commande (un fichier du banc)."""

    def setUp(self) -> None:
        super().setUp()
        self.register("orchestrateur", "claude")
        tmp = self.make_tmp()
        self.repo = os.path.join(tmp, "nexlink")
        os.makedirs(self.repo)
        self.published_file = os.path.join(tmp, "published.json")
        script = os.path.join(tmp, "published-version")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\ncat %s\n" % self.published_file)
        os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR)
        self.set_published("1.7.1")
        git(self.repo, "init", "-q", "-b", "main")
        self.bump_file("1.7.1", "initial")
        self.publish()
        doc = mechanics.compile_document(CANON % json.dumps(script))
        patcher = mock.patch.object(mechanics, "configured", return_value=doc)
        self.configured = patcher.start()
        self.addCleanup(patcher.stop)

    def set_published(self, version: str) -> None:
        with open(self.published_file, "w", encoding="utf-8") as fh:
            fh.write(version + "\n")

    def bump_file(self, version: str, message: str) -> str:
        with open(os.path.join(self.repo, "app.json"), "w", encoding="utf-8") as fh:
            json.dump({"expo": {"version": version}}, fh)
        return self.commit(message)

    def commit(self, message: str, path: str | None = None) -> str:
        if path:
            with open(os.path.join(self.repo, path), "a", encoding="utf-8") as fh:
                fh.write(message + "\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def publish(self) -> None:
        git(self.repo, "update-ref", "refs/remotes/origin/main", "main")

    def lot(self, name: str, *, body: str = "", bump: str | None = None) -> dict:
        """Un lot gelé sur sa branche, fusionné dans main (--no-ff), en `qa`."""
        git(self.repo, "checkout", "-q", "-b", "lot/%s" % name, "main")
        sha = (self.bump_file(bump, name) if bump
               else self.commit(name, path="%s.txt" % name))
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "paquet %s" % name, "lot/%s" % name)
        self.publish()
        item = work.add(self.db, title=name, app="nexlink", body=body)
        for state in ("build", "qa"):
            work.move(self.db, item["id"], state)
        storage.of(self.db).work.add_milestone(
            item["id"], "frozen", sha=sha, actor="ouvrier", verdict=None,
            note="ameesh-freeze-absent: main")
        return item

    def run_sync(self, **kw) -> dict:
        report = plan_git.sync_merges(self.db, self.repo, target="main", **kw)
        return {r["work_item"]: r for r in report["results"]}

    def test_le_bump_fusionne_sans_build_reste_en_attente_de_publication(self):
        item = self.lot("bump", body="Version 1.7.2.\nPublication : mobile", bump="1.7.2")
        dry = self.run_sync(dry_run=True)[item["id"]]
        self.assertEqual((dry["result"], dry["retention"]["what"]),
                         ("would-withhold", "publication"))
        result = self.run_sync()[item["id"]]
        self.assertEqual((result["result"], result["retention"]["what"]),
                         ("withheld", "publication"), result)
        self.assertIn("en attente de publication (publiée 1.7.1), attendue 1.7.2",
                      result["detail"])
        self.assertEqual(work.get(self.db, item["id"])["state"], "qa")
        # le build publié atteste le lot : livré, la note le dit
        self.set_published("1.7.2")
        self.assertEqual(self.run_sync()[item["id"]]["result"], "merged")
        self.assertEqual(work.get(self.db, item["id"])["state"], "delivered")
        merged = [m for m in work.milestones(self.db, item["id"]) if m["kind"] == "merged"]
        self.assertIn("publication attestée : mobile publiée 1.7.2, atteint 1.7.2",
                      merged[0]["note"])

    def test_un_lot_sans_declaration_n_est_pas_affecte(self):
        self.configured.side_effect = AssertionError("canon read for an undeclared lot")
        item = self.lot("ordinaire", bump="1.7.2")
        self.assertEqual(self.run_sync()[item["id"]]["result"], "merged")
        self.assertEqual(work.get(self.db, item["id"])["state"], "delivered")

    def test_une_version_deja_publiee_n_atteste_pas_un_lot_qui_la_suit(self):
        """Un lot de fonctionnalité sur 1.7.1 déjà publiée : aucune version ne
        le contient tant que la branche ne change pas de version ; le bump qui
        suit, une fois publié, l'atteste."""
        item = self.lot("fonction", body="Publication : mobile")
        result = self.run_sync()[item["id"]]
        self.assertEqual(result["result"], "withheld")
        self.assertIn("aucune version de main ne contient encore", result["detail"])
        self.bump_file("1.7.2", "bump 1.7.2")
        self.publish()
        self.assertEqual(self.run_sync()[item["id"]]["result"], "withheld")
        self.set_published("1.8.0")          # plus récente : atteint 1.7.2
        self.assertEqual(self.run_sync()[item["id"]]["result"], "merged")

    def test_une_lecture_impossible_retient(self):
        item = self.lot("muet", body="Publication : mobile", bump="1.7.2")
        os.remove(self.published_file)       # la commande échoue
        result = self.run_sync()[item["id"]]
        self.assertEqual((result["result"], result["retention"]["what"]),
                         ("withheld", "publication"))
        self.assertIn("version publiée illisible", result["detail"])
        inconnu = self.lot("inconnu", body="Publication : desktop", bump="1.7.3")
        result = self.run_sync()[inconnu["id"]]
        self.assertEqual(result["result"], "withheld")
        self.assertIn("composant inconnu", result["detail"])

    def test_la_note_declare_et_la_levee_rend_la_fermeture_ordinaire(self):
        item = self.lot("note", bump="1.7.2")
        work.note(self.db, item["id"], "publication: mobile", actor="orchestrateur")
        self.assertEqual(self.run_sync()[item["id"]]["result"], "withheld")
        work.note(self.db, item["id"], "publication lifted: correctif serveur, aucun build",
                  actor="orchestrateur")
        self.assertEqual(self.run_sync()[item["id"]]["result"], "merged")

    def test_toute_voie_de_constat_est_gardee_et_la_lecture_precede_le_verrou(self):
        item = self.lot("pr", body="Publication : mobile", bump="1.7.2")
        self.set_published("1.7.2")
        head = git(self.repo, "rev-parse", "main")
        # une déclaration apparue après la lecture hors verrou retient
        with mock.patch.object(gate, "prefetch", return_value={}):
            done = work.close_merged(self.db, item["id"], sha=head, actor="sync",
                                     source="sync-github", repo=self.repo)
        self.assertEqual(done["result"], "withheld")
        self.assertIn("déclaration changée", done["detail"])
        done = work.close_merged(self.db, item["id"], sha=head, actor="sync",
                                 source="sync-github", repo=self.repo)
        self.assertEqual(done["result"], "merged")

    def test_contenu_absent_de_la_branche_du_composant(self):
        item = self.lot("absent", body="Publication : mobile", bump="1.7.2")
        self.set_published("1.7.2")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "main~1")
        done = gate.check(storage.of(self.db), work.get(self.db, item["id"]),
                          repo=self.repo)
        self.assertIn("pas encore sur main", done["retention"]["motif"])


class MediatedPathTest(unittest.TestCase):
    """B de mty-amh-impl-11 (6e830e036fb5) : la porte est sautée sur une
    connexion médiée ; la voie ne livre rien pour autant, la fermeture d'une
    fusion y est refusée par le contrat (`work.close_merged`, opérations
    refusées : suivi de livraison réservé aux runners du mesh), avant tout
    appel réseau. Si le contrat l'admettait un jour, ce test tombe."""

    def test_un_executeur_medie_ne_livre_pas_un_lot_de_publication(self):
        from ameesh.mediated_executor import contract as C
        from .exec_fake import make_db
        db = make_db()
        with self.assertRaises(C.NotSupportedRemotely):
            db.contract.get("work.close_merged")
        item = {"id": 7, "state": "qa", "app": "nexlink", "assignee": "dev",
                "body": "Publication : mobile"}
        with mock.patch.object(work, "get", return_value=item):
            with self.assertRaises(C.NotSupportedRemotely):
                work.close_merged(db, 7, sha="a" * 40, actor="sync")
        self.assertEqual(db.transport.ops(), [])


if __name__ == "__main__":
    unittest.main()
