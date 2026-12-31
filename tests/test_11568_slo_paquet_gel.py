# SPDX-License-Identifier: AGPL-3.0-only
"""#11568 : un lot déjà composé dans un paquet ouvert ou fusionné n'est pas
compté en retard `freeze-not-head`.

Le 30/12 à 22:52Z, #11557 (gel 4feb1495, tête publiée 3f5761fad par le
correctif de témoin du pilote) a reçu une escalade SLO niveau 2
`freeze-not-head` une minute après la fusion de son paquet #11565 (PR #8544)
alors qu'il en était l'unité : instantané de composition enregistré sur
e7652a88 puis correction en avant au pilote 404dc3072 notée au paquet.

Témoin : lot validé, gel ≠ tête publiée, unité d'un paquet dont la PR est en
CI puis fusionnée → aucune brèche SLO, aucun courrier. Les autres cas restent :
PR close sans fusion, composition retirée ou regel après composition.
"""
from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace
from unittest import mock

from ameesh import (exploitation, forge_packets, land, mail, notify,
                    planned_waits, registry, storage, work)

from .test_4572_slo_candidate_cause import _SloBase

ENV_GIT = dict(os.environ, GIT_AUTHOR_NAME="dev1",
               GIT_AUTHOR_EMAIL="dev1@ameesh.invalid",
               GIT_COMMITTER_NAME="dev1", GIT_COMMITTER_EMAIL="dev1@ameesh.invalid",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")


def git(repo, *args):
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                          text=True, env=ENV_GIT)
    if proc.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(args), proc.stderr))
    return proc.stdout.strip()


def write_commit(repo, path, text, message):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as stream:
        stream.write(text)
    git(repo, "add", path)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


class PaquetGelTest(_SloBase):
    """Un paquet ouvert composé sur le gel, puis corrigé en avant au pilote."""

    BRANCH = "lot/4572-x"
    PACKAGE_BRANCH = "integration/paquet-test"

    def setUp(self):
        super().setUp()
        # Le notificateur ne remet qu'à un bail vivant et connaît le rôle
        # auditeur par la fiche : même régime que `_Base`.
        self.db.execute("UPDATE agent_registry SET roles = ARRAY['auditeur']"
                        " WHERE name = 'auditeur'")
        # `listing()` lit le bail avec l'horloge de la base : un bail vivant
        # pour elle et pour l'instant du témoin (`GO + 6 h`).
        self.db.execute(
            "UPDATE agent_registry SET lease_owner = 'runner-' || name,"
            " lease_expires_at = clock_timestamp() + interval '2 days'")
        p80 = mock.patch.object(exploitation, "_ci_suite_p80", return_value=None)
        p80.start()
        self.addCleanup(p80.stop)
        gate = mock.patch.object(exploitation, "_review_gate_open",
                                 return_value=True)
        gate.start()
        self.addCleanup(gate.stop)
        # Le chemin forge existant ne voit pas de PR ouverte dans ce témoin :
        # c'est le contrôle #11568 qui lit l'état de la PR porteuse.
        vehicle = mock.patch.object(forge_packets, "vehicle", return_value={})
        vehicle.start()
        self.addCleanup(vehicle.stop)
        slug = mock.patch("ameesh.work.lot_repository", return_value="o/x")
        slug.start()
        self.addCleanup(slug.stop)
        # Le témoin isole la preuve en base (composition + correction en
        # avant) : pas de lecture de trailers Git du porteur.
        attach = mock.patch.object(planned_waits, "packet_attachments",
                                   return_value={})
        attach.start()
        self.addCleanup(attach.stop)

        root = os.path.join(self.tmp, "repo")
        os.makedirs(root, exist_ok=True)
        git(root, "init", "-q", "-b", "main")
        write_commit(root, "f", "base\n", "base")
        git(root, "checkout", "-q", "-b", self.BRANCH)
        self.frozen = write_commit(root, "g", "x\n", "gel")
        self.published = write_commit(root, "h", "y\n", "correctif du témoin")
        git(root, "checkout", "-q", "main")
        self.base = git(root, "rev-parse", "HEAD")
        git(root, "checkout", "-q", "-b", "autre", "main")
        self.other = write_commit(root, "z", "z\n", "autre gel")
        git(root, "checkout", "-q", "main")
        git(root, "checkout", "-q", "-b", self.PACKAGE_BRANCH, "main")
        git(root, "merge", "-q", "--no-ff", self.frozen,
            "-m", "composition : #%d %s\n\nameesh-work: %d"
            % (int(self.lot["id"]), self.frozen, int(self.lot["id"])))
        self.composition = git(root, "rev-parse", "HEAD")
        # La correction du pilote : fusion à la main de la nouvelle tête de
        # l'unité au-dessus de la composition enregistrée.
        git(root, "merge", "-q", "--no-ff", self.published,
            "-m", "composition : #%d %s\n\nameesh-work: %d"
            % (int(self.lot["id"]), self.published, int(self.lot["id"])))
        self.forward = git(root, "rev-parse", "HEAD")
        git(root, "update-ref", "refs/remotes/origin/main", self.base)
        git(root, "update-ref", "refs/remotes/origin/" + self.BRANCH,
            self.published)
        self.repo = root
        registry.upsert(self.db, "dev1", harness="claude", host=self.cfg.host,
                        cwd=root)
        self.db.execute(
            "UPDATE work_item_milestones SET sha = %s"
            " WHERE work_item_id = %s AND kind IN ('frozen', 'verdict')",
            (self.frozen, self.lot["id"]))
        self.db.execute("UPDATE work_items SET branch_head = %s WHERE id = %s",
                        (self.published, self.lot["id"]))

        self.vehicle = work.add(
            self.db, title="porteur de paquet test",
            branch=self.PACKAGE_BRANCH, app="ameesh", actor="test")
        storage.of(self.db).work.record_packet(
            int(self.vehicle["id"]), branch=self.PACKAGE_BRANCH,
            base_sha=self.base, head_sha=self.composition,
            units=[{"work_item_id": int(self.lot["id"]),
                    "unit_sha": self.composition,
                    "source_sha": self.frozen, "frozen_sha": self.frozen}],
            note="packet composition recorded", actor="orch")
        self.db.execute(
            "UPDATE work_packet_members SET recorded_at = to_timestamp(%s)"
            " WHERE package_id = %s", (self.GO - 60, int(self.vehicle["id"])))
        self.db.execute(
            "UPDATE work_items SET branch_head = %s, branch_head_at = to_timestamp(%s)"
            " WHERE id = %s",
            (self.forward, self.GO, int(self.vehicle["id"])))
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor)"
            " VALUES (%s, 'frozen', to_timestamp(%s), %s, 'orch')",
            (int(self.vehicle["id"]), self.GO, self.forward))
        work.move(self.db, int(self.vehicle["id"]), "build")
        work.move(self.db, int(self.vehicle["id"]), "qa")
        work.note(
            self.db, int(self.vehicle["id"]),
            "paquet-horaire: correction en avant au pilote %s"
            " (composition lue sur %s)" % (self.forward, self.composition[:12]),
            actor="orch")
        # L'état de la PR porteuse relu à l'envoi (forge simulée au niveau de
        # `land._gh`, commun au code d'avant et d'après le correctif).
        self.pr_state = "OPEN"
        self.pr_head = self.forward
        self.gh_calls = []
        gh = mock.patch.object(land, "_gh", side_effect=self._gh)
        gh.start()
        self.addCleanup(gh.stop)

    def _gh(self, args, timeout=30.0):
        self.gh_calls.append(list(args))
        if args[:2] == ["pr", "list"]:
            rows = [{"number": 9, "state": self.pr_state,
                     "headRefName": self.PACKAGE_BRANCH,
                     "headRefOid": self.pr_head, "baseRefName": "main",
                     "createdAt": "2026-10-17T03:00:00Z",
                     "statusCheckRollup": [{"status": "IN_PROGRESS"}]}]
            return SimpleNamespace(returncode=0, stdout=json.dumps(rows),
                                   stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="unexpected gh")

    def merge_vehicle(self):
        self.pr_state = "MERGED"
        work.move(self.db, int(self.vehicle["id"]), "merged")

    def alerts(self, **kw):
        return self.alert(now=self.GO + 6 * 3600.0, **kw)

    def mails(self):
        return self.db.query(
            "SELECT id FROM agent_mailbox WHERE payload->>'lot' = %s",
            (str(self.lot["id"]),))

    def deliver(self, alerts):
        notifier = notify.Notifier(
            self.cfg, notify.parse_config({"default": []}),
            sender=object(), log=lambda text: None)
        with mock.patch.object(mail, "send", return_value=1) as send, \
                mock.patch.object(notify.fil, "record",
                                  return_value="thread") as thread:
            notifier._brief_agents(self.db, alerts, None, self.now)
        return send, thread

    # -- témoin -----------------------------------------------------------
    def test_paquet_en_ci_puis_fusionne_sans_breche_ni_courrier(self):
        self.assertEqual(self.alerts(), [])
        self.assertEqual(len(self.gh_calls), 1)
        first = self.gh_calls[0]
        self.assertEqual(first[first.index("--head") + 1], self.PACKAGE_BRANCH)
        self.assertEqual(first[first.index("--state") + 1], "all")
        self.merge_vehicle()
        self.assertEqual(self.alerts(), [])
        # La PR est relue à chaque envoi : la seconde passe a vu la fusion.
        self.assertEqual(len(self.gh_calls), 2)
        self.assertEqual(self.mails(), [])

    def test_envoi_apres_fusion_ne_delivre_pas_un_instantane_freeze_not_head(self):
        # Un instantané pris avant la fusion (ici forcé en neutralisant la
        # preuve à la génération) ne part pas : le notificateur relit l'état
        # de la PR porteuse juste avant la remise.
        with mock.patch.object(forge_packets, "carried_unit", return_value=None):
            snapshot = self.alerts()
        self.assertEqual(len(snapshot), 1, snapshot)
        self.assertEqual(
            (snapshot[0]["waiting"] or {}).get("candidate", {}).get("code"),
            "freeze-not-head")
        self.merge_vehicle()
        calls = len(self.gh_calls)
        send, thread = self.deliver(snapshot)
        send.assert_not_called()
        thread.assert_not_called()
        self.assertGreater(len(self.gh_calls), calls)

    # -- les autres preuves restent --------------------------------------
    def test_instantane_de_composition_courant_supprime_la_breche(self):
        # La composition enregistrée est la tête courante du porteur (celle
        # de sa PR) : aucune note de correction en avant n'est nécessaire.
        self.db.execute(
            "UPDATE work_packet_members SET head_sha = %s WHERE package_id = %s",
            (self.published, int(self.vehicle["id"])))
        self.pr_head = self.published
        self.db.execute(
            "UPDATE work_items SET branch_head = %s WHERE id = %s",
            (self.published, int(self.vehicle["id"])))
        self.db.execute(
            "UPDATE work_item_milestones SET sha = %s"
            " WHERE work_item_id = %s AND kind = 'frozen'",
            (self.published, int(self.vehicle["id"])))
        self.db.execute(
            "DELETE FROM work_item_events WHERE work_item_id = %s"
            " AND note LIKE 'paquet-horaire: correction%%'",
            (int(self.vehicle["id"]),))
        self.assertEqual(self.alerts(), [])

    def test_pr_close_sans_fusion_garde_la_breche(self):
        self.pr_state = "CLOSED"
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual((alerts[0]["waiting"] or {}).get("candidate", {}).get("code"),
                         "freeze-not-head")

    def test_composition_retiree_garde_la_breche(self):
        # Une recomposition non enregistrée au-dessus d'une autre tête ne
        # porte plus l'unité : le snapshot périmé ne tait pas l'alerte.
        self.db.execute(
            "DELETE FROM work_item_events WHERE work_item_id = %s"
            " AND note LIKE 'paquet-horaire: correction%%'",
            (int(self.vehicle["id"]),))
        self.merge_vehicle()
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual((alerts[0]["waiting"] or {}).get("candidate", {}).get("code"),
                         "freeze-not-head")

    def test_tete_fraiche_pr_divergente_garde_la_breche(self):
        # Tête locale périmée = composition enregistrée A ; la PR porteuse a
        # fusionné une autre tête B sans preuve de continuité de A vers B.
        # La tête fraîche de la PR seule prouve : une tête locale ancienne
        # ne tait pas l'alerte d'une unité retirée.
        self.db.execute(
            "UPDATE work_items SET branch_head = %s, branch_head_at ="
            " to_timestamp(%s) WHERE id = %s",
            (self.composition, self.GO, int(self.vehicle["id"])))
        self.db.execute(
            "UPDATE work_item_milestones SET sha = %s WHERE work_item_id = %s"
            " AND kind = 'frozen'",
            (self.composition, int(self.vehicle["id"])))
        self.pr_head = self.published
        self.merge_vehicle()
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual((alerts[0]["waiting"] or {}).get("candidate", {}).get("code"),
                         "freeze-not-head")

    def test_ancienne_note_vers_tete_historique_garde_la_breche(self):
        # La tête locale observée et la note de correction pointent encore
        # vers l'ancien sommet du porteur (forward) ; la PR porte désormais
        # published, qu'aucune chaîne de notes ne prouve. La note historique
        # ne doit pas taire la brèche.
        self.pr_head = self.published
        self.merge_vehicle()
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual((alerts[0]["waiting"] or {}).get("candidate", {}).get("code"),
                         "freeze-not-head")

    def test_regel_apres_composition_garde_la_breche(self):
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor)"
            " VALUES (%s, 'frozen', to_timestamp(%s), %s, 'dev1')",
            (self.lot["id"], self.GO + 10, self.other))
        self.db.execute(
            "INSERT INTO work_item_milestones"
            " (work_item_id, kind, at, sha, actor, verdict)"
            " VALUES (%s, 'verdict', to_timestamp(%s), %s, 'rel', 'ok')",
            (self.lot["id"], self.GO + 11, self.other))
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual((alerts[0]["waiting"] or {}).get("candidate", {}).get("code"),
                         "freeze-not-head")


class CarrierStateTest(_SloBase):
    """La lecture fraîche de la PR porteuse couvre fusion et fermeture."""

    def gh(self, rows, rc=0):
        calls = []

        def run(args):
            calls.append(args)
            return SimpleNamespace(returncode=rc, stdout=json.dumps(rows),
                                   stderr="")
        run.calls = calls
        return run

    def test_etat_frais_lit_les_pr_fusionnees_et_closes(self):
        merged = {"number": 9, "state": "MERGED",
                  "headRefName": "integration/paquet-9-x",
                  "headRefOid": "c" * 40, "baseRefName": "main",
                  "createdAt": "2026-11-07T03:00:00Z",
                  "statusCheckRollup": [{"status": "COMPLETED",
                                         "conclusion": "SUCCESS"}]}
        closed = dict(merged, state="CLOSED")
        for row, expected in ((merged, "MERGED"), (closed, "CLOSED")):
            gh = self.gh([row])
            found = forge_packets.carrier_state(
                "o/x", "integration/paquet-9-x", gh=gh, cache={})
            self.assertEqual(found.get("state"), expected)
            self.assertEqual(found.get("number"), 9)
            self.assertIn("--state", gh.calls[0])
            self.assertEqual(gh.calls[0][gh.calls[0].index("--state") + 1], "all")

    def test_aucune_pr_ou_forge_illisible(self):
        gh = self.gh([])
        self.assertEqual(
            forge_packets.carrier_state("o/x", "integration/paquet-9-x",
                                        gh=gh, cache={}).get("state"), "")
        gh = self.gh([], rc=1)
        self.assertIn("unreadable",
                      forge_packets.carrier_state("o/x", "integration/paquet-9-x",
                                                  gh=gh, cache={}))


if __name__ == "__main__":
    import unittest
    unittest.main()
