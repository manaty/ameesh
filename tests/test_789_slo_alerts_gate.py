# SPDX-License-Identifier: AGPL-3.0-only
"""#789 tranche 2 : portes d'avis, holds et attentes (canon §2, §9).

Extrait de `test_789_slo_alerts` (#10253) : la porte des avis lue avec le
dépôt du gel, les attentes de porteur et de décision, le retour d'attente
humaine et le renouvellement de l'observation de la porte.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
from unittest import mock

from ameesh import (alert_briefs, decisions, exploitation, lot_class, merge_queue,
                    notify, registry, storage, work, work_dependencies)

from .test_789_slo_alerts import HEURE, _Base, _GIT_DEV1, _seuils


class ReviewGateRepositoryTest(_Base):
    """#2559 : la porte des avis se lit avec le dépôt du gel retrouvé sur
    l'hôte qui lit le lot (pas seulement par ses réglages radar). Un premier
    avis sur un chemin critique ne fait pas le GO, et l'alerte GO → merge ne
    part pas."""

    def _frozen_repo(self) -> tuple[str, str]:
        """Un dépôt avec un commit de base puis la tête gelée qui touche
        `src/ameesh/db.py` (SQL, deux avis). Rend `(repo, sha)`, lecture Git
        réelle sans réseau."""
        base = tempfile.mkdtemp(prefix="ameesh-slo-2559-")
        self.addCleanup(subprocess.run, ["rm", "-rf", base])
        repo = os.path.join(base, "repo")
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        # #2739 : le committer doit être un agent pour que la porte lise la
        # plage gelée sans inventer d'auteur ; l'assigné du lot est `dev1`.
        for key, value in (("user.email", "dev1@ameesh.invalid"), ("user.name", "dev1")):
            subprocess.run(["git", "-C", repo, "config", key, value], check=True)
        os.makedirs(os.path.join(repo, "docs"))
        with open(os.path.join(repo, "docs", "notes.md"), "w") as fh:
            fh.write("base\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "base"], check=True,
                       env=_GIT_DEV1)
        subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "lot"], check=True)
        os.makedirs(os.path.join(repo, "src", "ameesh"))
        with open(os.path.join(repo, "src", "ameesh", "db.py"), "w") as fh:
            fh.write("# critique\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "gel"], check=True,
                       env=_GIT_DEV1)
        sha = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"],
                             check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", repo, "checkout", "-q", "main"], check=True)
        return repo, sha

    def _freeze_and_qa(self, lot, sha, *, verdict_s=3000.0):
        """Le lot passe en qa, gelé sur `sha`, avec un verdict `ok` ancien."""
        work.move(self.db, lot["id"], "build")
        work.move(self.db, lot["id"], "qa")
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor)"
            " VALUES (%s, 'frozen', now() - make_interval(secs => 4000), %s, 'dev1')",
            (lot["id"], sha))
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor, verdict)"
            " VALUES (%s, 'verdict', now() - make_interval(secs => %s), %s, 'cx', 'ok')",
            (lot["id"], float(verdict_s), sha))

    def test_depot_du_gel_retrouve_par_un_autre_agent_local(self):
        """Le dépôt n'est pas dans le radar de l'hôte : le dossier de travail
        d'un agent du registre qui contient le commit suffit (#2559)."""
        repo, sha = self._frozen_repo()
        registry.upsert(self.db, "orch", harness="claude", host=self.cfg.host,
                        cwd=repo)
        item = work.get(self.db, self.lot["id"])
        self.assertFalse((registry.get(self.db, "dev1") or {}).get("cwd"))
        self.assertEqual(lot_class.repo_for_freeze(self.db, self.cfg, item, sha),
                         (os.path.realpath(repo), sha))

    def test_le_gel_abrege_est_resolu_avant_la_classe(self):
        """#2564 : `repo_for_freeze` rend le SHA complet, et `of_lot` reçoit ce
        SHA — jamais le préfixe saisi dans le jalon de gel."""
        repo, sha = self._frozen_repo()
        registry.upsert(self.db, "orch", harness="claude", host=self.cfg.host,
                        cwd=repo)
        registry.upsert(self.db, "cx", harness="codex", host=self.cfg.host)
        item = work.get(self.db, self.lot["id"])
        self.assertEqual(lot_class.repo_for_freeze(self.db, self.cfg, item, sha[:12]),
                         (os.path.realpath(repo), sha))
        marks = [{"kind": "frozen", "sha": sha[:12], "actor": "dev1", "at_ts": 1},
                 {"kind": "verdict", "sha": sha[:12], "actor": "cx", "verdict": "ok",
                  "at_ts": 2}]
        with mock.patch("ameesh.lot_class.of_lot", wraps=lot_class.of_lot) as classe:
            gate = merge_queue.review_gate_for_item(self.db, self.cfg, item, marks)
        self.assertIsNotNone(gate)
        self.assertEqual(classe.call_args.kwargs["head"], sha)

    def test_une_passe_sur_deux_lots_lit_le_registre_une_fois(self):
        """#2564 : la porte est interrogée pour chaque lot en attente de
        fusion, mais `registry.overview` n'est lu qu'une fois par passe."""
        repo, sha = self._frozen_repo()
        registry.upsert(self.db, "orch", harness="claude", host=self.cfg.host,
                        cwd=repo)
        registry.upsert(self.db, "cx", harness="codex", host=self.cfg.host)
        lots = [self.lot, work.add(self.db, title="un second lot SLO",
                                   assignee="dev1")]
        for lot in lots:
            self._freeze_and_qa(lot, sha)
        self.now = time.time()
        listing = storage.of(self.db).operations.listing()
        calls = []
        real = registry.overview

        def counting(db):
            calls.append(db)
            return real(db)

        with mock.patch("ameesh.registry.overview", side_effect=counting), \
                mock.patch("ameesh.exploitation._review_gate_open",
                           wraps=exploitation._review_gate_open) as gate_open:
            exploitation._slo_breaches(self.cfg, self.db, listing, now=self.now)
        self.assertEqual(gate_open.call_count, 2)
        self.assertEqual(len(calls), 1)

    def test_un_avis_sur_chemin_critique_ne_fait_pas_le_go(self):
        """Un avis indépendant sur `db.py` ne suffit pas : la porte exige deux
        familles, la ligne GO → merge ne part pas, et le doute n'est pas
        nécessaire (dépôt du gel lisible)."""
        repo, sha = self._frozen_repo()
        registry.upsert(self.db, "orch", harness="claude", host=self.cfg.host,
                        cwd=repo)
        registry.upsert(self.db, "cx", harness="codex", host=self.cfg.host)
        self.age(2 * HEURE)
        self.start(1.5 * HEURE)
        work.move(self.db, self.lot["id"], "qa")
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor)"
            " VALUES (%s, 'frozen', now() - make_interval(secs => 4000), %s, 'dev1')",
            (self.lot["id"], sha))
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha, actor, verdict)"
            " VALUES (%s, 'verdict', now() - make_interval(secs => 3000), %s, 'cx', 'ok')",
            (self.lot["id"], sha))
        self.now = time.time()
        marks = storage.of(self.db).progress.lot_milestones([self.lot["id"]])
        row = work.get(self.db, self.lot["id"])
        gate = merge_queue.review_gate_for_item(self.db, self.cfg, row, marks)
        self.assertIsNotNone(gate, "le dépôt du gel doit être retrouvé")
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["required"], 2)
        cache = {}
        self.assertFalse(exploitation._review_gate_open(
            self.cfg, self.db, row, marks, {"verdict_required": True},
            gate_cache=cache))
        self.assertEqual(self.slo(gate_cache=cache), [])

    def test_main_local_en_retard_ne_rajoute_pas_un_avis(self):
        """Un changement SQL déjà sur origin/main n'appartient plus au lot."""
        repo, merged = self._frozen_repo()
        subprocess.run(["git", "-C", repo, "update-ref", "refs/remotes/origin/main",
                        merged], check=True)
        subprocess.run(["git", "-C", repo, "checkout", "-q", "lot"], check=True)
        with open(os.path.join(repo, "docs", "notes.md"), "a") as fh:
            fh.write("suite\n")
        subprocess.run(["git", "-C", repo, "commit", "-qam", "notes"], check=True,
                       env=_GIT_DEV1)
        sha = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"],
                             check=True, capture_output=True, text=True).stdout.strip()
        registry.upsert(self.db, "orch", harness="claude", host=self.cfg.host,
                        cwd=repo)
        registry.upsert(self.db, "cx", harness="codex", host=self.cfg.host)
        row = dict(work.get(self.db, self.lot["id"]), branch_target="main")
        # #2928 : un avis sensible ne compte que sur son reçu exact, lu sur le
        # vrai jalon ; l'avis est donc posé en base avant d'être relu.
        mark = work.milestone(self.db, self.lot["id"], "verdict", sha=sha,
                              actor="cx", verdict="ok", repo=repo)
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            ("milestone:%d" % int(mark["id"]), sha, "cx", "s-codex", "t",
             "codex", self.lot["id"]))
        marks = [{"kind": "frozen", "sha": sha, "actor": "dev1", "at_ts": 1},
                 {"kind": "verdict", "id": int(mark["id"]), "sha": sha,
                  "actor": "cx", "verdict": "ok", "at_ts": 2}]
        gate = merge_queue.review_gate_for_item(self.db, self.cfg, row, marks)
        self.assertIsNotNone(gate)
        self.assertEqual(gate["required"], 1)
        self.assertTrue(gate["ok"], gate["why"])


class AttentePorteurTest(_Base):
    """#2231 : quand le blocage n'est pas chez le porteur (attente de paquet,
    lot `blocked`), l'alerte vise le pilote/le composeur et ne prescrit ni
    relance ni réassignation du porteur. L'horloge GO → merge ne part qu'une
    fois tous les avis requis acquis sur la tête gelée."""

    def test_attente_paquet_vise_le_pilote(self):
        self.qa(verdict_s=50 * 60)
        alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["targets"]) for a in alerts],
                         [("verdict_merge", 1, ["pilot"])])
        alert = alerts[0]
        self.assertEqual((alert["waiting"] or {}).get("what"), "merge")
        self.assertEqual(alert["orchestrators"], ["orch"])
        out = self.briefs(alert)
        self.assertEqual(sorted(out), ["orch"])
        self.assertIn("merge vehicle/package", out["orch"])
        self.assertIn("do not reassign or nudge its holder", out["orch"])
        self.assertNotIn("ameesh work assign", out["orch"])

    def test_attente_paquet_niveau_3_pousse_le_pilote(self):
        self.qa(verdict_s=100 * 60)
        alerts = self.slo()
        self.assertEqual([(a["level"], a["targets"]) for a in alerts],
                         [(3, ["pilot", "avatar", "auditeur"])])
        out = self.briefs(alerts[0])
        self.assertEqual(sorted(out), ["auditeur", "bureau", "orch"])
        for text in out.values():
            self.assertIn("merge vehicle/package", text)
            self.assertIn("push the pilot/composer", text)
            self.assertNotIn("reassign it now", text)

    def test_fusion_canon_vise_le_pilote(self):
        """#9755 : une branche `canon/…` cible manaty/home, qu'un paquet ameesh
        ne porte pas ; le pilote du projet fusionne (canon §2). Le bureau
        `externe` n'est pas nommé : son courrier resterait non remis."""
        self.qa(verdict_s=50 * 60)
        work.set_branch(self.db, self.lot["id"], "canon/2511-test")
        with mock.patch("ameesh.canon_merge_notice.pilot", return_value="orch"), \
                mock.patch("ameesh.canon_merge_notice.avatar_reachable",
                           return_value=False):
            alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["targets"]) for a in alerts],
                         [("verdict_merge", 1, ["pilot"])])
        alert = alerts[0]
        self.assertEqual((alert["waiting"] or {}).get("what"), "merge")
        self.assertTrue((alert["waiting"] or {}).get("canon"))
        self.assertFalse((alert["waiting"] or {}).get("avatar_reachable"))
        # #7795 : le dépôt nommé au brief est lu à la configuration, pas compilé.
        alert = dict(alert, canon_repo="manaty/home")
        out = self.briefs(alert)
        self.assertEqual(sorted(out), ["orch"])
        self.assertIn("merge it directly", out["orch"])
        self.assertIn("manaty/home", out["orch"])
        self.assertIn("gh pr merge", out["orch"])
        self.assertNotIn("push the pilot/composer", out["orch"])
        self.assertNotIn("include it in the next package", out["orch"])

    def test_fusion_canon_niveau_3_avec_avatar_reveillable(self):
        """#9755 : au triple, le pilote fusionne, l'avatar réveillable reçoit
        sa copie et l'auditeur veille ; le composeur de paquets n'est pas
        nommé."""
        self.qa(verdict_s=100 * 60)
        work.set_branch(self.db, self.lot["id"], "canon/2511-test")
        with mock.patch("ameesh.canon_merge_notice.pilot", return_value="orch"), \
                mock.patch("ameesh.canon_merge_notice.avatar_reachable",
                           return_value=True):
            alerts = self.slo()
        self.assertEqual([(a["level"], a["targets"]) for a in alerts],
                         [(3, ["pilot", "avatar", "auditeur"])])
        out = self.briefs(alerts[0])
        self.assertEqual(sorted(out), ["auditeur", "bureau", "orch"])
        for text in out.values():
            self.assertIn("merge it directly", text)
            self.assertIn("gh pr merge", text)
            self.assertNotIn("push the pilot/composer", text)

    def test_fusion_canon_vise_le_pilote_du_canon_hors_equipe(self):
        """#9755 (relecture cx2) : quand l'assigné et le pilote du canon sont
        de projets différents, l'escalade nomme le pilote du canon, jamais un
        pilote de l'équipe de l'assigné."""
        self.qa(verdict_s=50 * 60)
        work.set_branch(self.db, self.lot["id"], "canon/2511-test")
        with mock.patch("ameesh.canon_merge_notice.pilot", return_value="orch2"), \
                mock.patch("ameesh.canon_merge_notice.avatar_reachable",
                           return_value=False):
            alerts = self.slo()
        [alert] = alerts
        self.assertEqual(alert["targets"], ["pilot"])
        self.assertEqual((alert["waiting"] or {}).get("canon_pilot"), "orch2")
        listing = [
            {"name": "dev1", "team": "", "projects": ["projet-a"]},
            {"name": "orch", "team": "", "projects": ["projet-a"]},
            {"name": "orch2", "team": "", "projects": ["canon-projet"]},
            {"name": "bureau", "team": ""},
            {"name": "auditeur", "team": ""},
        ]
        out = alert_briefs.briefs(
            alert, listing, orchestrator_names=("orch", "orch2"),
            auditor_names=("auditeur",), avatar_names=("bureau",))
        self.assertEqual(sorted(out), ["orch2"])
        self.assertIn("merge it directly", out["orch2"])
        self.assertIn("gh pr merge", out["orch2"])

    def test_fusion_canon_replie_sur_l_avatar_joignable(self):
        """#9755 : le pilote du canon est une session externe (non
        réveillable) ; l'escalade se replie sur l'avatar joignable, jamais sur
        un pilote de l'équipe de l'assigné."""
        self.qa(verdict_s=50 * 60)
        work.set_branch(self.db, self.lot["id"], "canon/2511-test")
        with mock.patch("ameesh.canon_merge_notice.pilot", return_value="orch2"), \
                mock.patch("ameesh.canon_merge_notice.avatar_reachable",
                           return_value=True):
            alerts = self.slo()
        [alert] = alerts
        self.assertEqual(alert["targets"], ["pilot"])
        listing = [
            {"name": "dev1", "team": "", "projects": ["projet-a"]},
            {"name": "orch", "team": "", "projects": ["projet-a"]},
            {"name": "orch2", "team": "", "projects": ["canon-projet"],
             "mode": "externe"},
            {"name": "bureau", "team": ""},
            {"name": "auditeur", "team": ""},
        ]
        out = alert_briefs.briefs(
            alert, listing, orchestrator_names=("orch", "orch2"),
            auditor_names=("auditeur",), avatar_names=("bureau",))
        self.assertIn("bureau", out)
        self.assertNotIn("orch", out)
        self.assertIn("merge it directly", out["bureau"])
        self.assertIn("gh pr merge", out["bureau"])

    def test_fusion_canon_sans_pilote_ne_devine_pas_l_equipe(self):
        """#9755 (relecture cx2) : pilote du canon vide, hors registre ou rôle
        illisible, aucun pilote n'est déduit de l'équipe de l'assigné. Le
        relais joignable prend le geste — avatar seulement si la passe SLO le
        dit réveillable, l'auditeur sinon."""
        self.qa(verdict_s=50 * 60)
        work.set_branch(self.db, self.lot["id"], "canon/2511-test")
        listing = [
            {"name": "dev1", "team": "", "projects": ["projet-a"]},
            {"name": "orch", "team": "", "projects": ["projet-a"]},
            {"name": "bureau", "team": ""},
            {"name": "auditeur", "team": ""},
        ]
        cases = (
            ("vide", lambda: mock.patch("ameesh.canon_merge_notice.pilot",
                                        return_value="")),
            ("hors registre", lambda: mock.patch("ameesh.canon_merge_notice.pilot",
                                                 return_value="fantome")),
            ("illisible", lambda: mock.patch(
                "ameesh.canon_merge_notice.pilot",
                side_effect=RuntimeError("canon illisible"))),
        )
        for label, pilot_patch in cases:
            for reachable in (False, True):
                with self.subTest(label=label, avatar_reachable=reachable), \
                        pilot_patch(), \
                        mock.patch("ameesh.canon_merge_notice.avatar_reachable",
                                   return_value=reachable):
                    [alert] = self.slo()
                    out = alert_briefs.briefs(
                        alert, listing, orchestrator_names=("orch",),
                        auditor_names=("auditeur",), avatar_names=("bureau",))
                    self.assertNotIn("orch", out)
                    self.assertIn("auditeur", out)
                    if reachable:
                        self.assertIn("bureau", out)
                        self.assertIn("merge it directly", out["bureau"])
                    else:
                        self.assertNotIn("bureau", out)
                        self.assertIn("merge it directly", out["auditeur"])

    def test_fusion_canon_saute_l_avatar_non_reveillable(self):
        """#9755 : quand le bureau est une session externe (non réveillable),
        la cible du niveau 3 est le pilote et l'auditeur — jamais l'avatar.

        `test_9755_canon_merge_notice` prouve qu'une session `mode = externe`
        rend `avatar_reachable` faux ; ce test prouve la cible qui en découle,
        le registre de ce module ne déclarant aucun avatar au canon."""
        self.qa(verdict_s=100 * 60)
        work.set_branch(self.db, self.lot["id"], "canon/2511-test")
        with mock.patch("ameesh.canon_merge_notice.pilot", return_value="orch"), \
                mock.patch("ameesh.canon_merge_notice.avatar_reachable",
                           return_value=False):
            alerts = self.slo()
        [alert] = alerts
        self.assertEqual((alert["level"], alert["targets"]),
                         (3, ["pilot", "auditeur"]))
        self.assertNotIn("avatar", alert["targets"])
        out = self.briefs(alert)
        self.assertEqual(sorted(out), ["auditeur", "orch"])
        for text in out.values():
            self.assertNotIn("avatar: merge", text)

    def test_lot_bloque_vise_le_pilote(self):
        self.qa(verdict_s=50 * 60)
        work.move(self.db, self.lot["id"], "blocked",
                  note="attente d'un 2e avis hors DeepSeek/Claude (Codex 22/10)")
        self.now = time.time()
        alerts = self.slo()
        self.assertEqual([(a["step"], a["targets"]) for a in alerts],
                         [("verdict_merge", ["pilot"])])
        self.assertEqual((alerts[0]["waiting"] or {}).get("what"), "unblock")
        out = self.briefs(alerts[0])
        self.assertIn("`blocked`", out["orch"])
        self.assertIn("unblock", out["orch"])
        self.assertNotIn("reassign it now", out["orch"])

    def test_premier_avis_ne_fait_pas_le_go(self):
        self.qa(verdict_s=50 * 60)
        with mock.patch("ameesh.merge_queue.review_gate_for_item",
                        return_value={"ok": False, "cached": True}) as gate:
            self.assertEqual(self.slo(), [])
            self.assertTrue(gate.call_args.kwargs["cache_only"])
        with mock.patch("ameesh.merge_queue.review_gate_for_item",
                        return_value={"ok": True, "cached": True}):
            alerts = self.slo()
        self.assertEqual([(a["step"], a["targets"]) for a in alerts],
                         [("verdict_merge", ["pilot"])])

    def test_gate_unknown_keeps_alert_without_recomputing_authors(self):
        self.qa(verdict_s=50 * 60)
        with mock.patch("ameesh.merge_queue.review_gate") as full_gate:
            self.assertEqual(len(self.slo()), 1)
            full_gate.assert_not_called()

    def test_classe_douteuse_ne_tait_pas_l_alerte(self):
        self.qa(verdict_s=50 * 60)
        klass = {"class": "sensitive", "doubt": True, "frozen_sha": "", "repo": None}
        with mock.patch("ameesh.lot_class.of_lot", return_value=klass):
            self.assertEqual(len(self.slo()), 1)


    def test_unblock_outside_verdict_merge_keeps_the_assignee_text(self):
        # The brief follows `_slo_targets`: outside `verdict_merge` the targets
        # stay the assignee's, so the text is not the pilot's.
        alert = {"lot": self.lot["id"], "level": 1, "step": "signal_assigned",
                 "waiting": {"what": "unblock"}, "agent": "dev1",
                 "value": 5400, "threshold": 3600}
        text = alert_briefs._slo_breach(alert)
        self.assertIn("assignee: act on it", text)
        self.assertNotIn("do not reassign its holder", text)

    def test_niveau_1_dit_que_seul_un_hold_de_pilote_arrete_le_slo(self):
        """#3274 : la retenue de l'assigné n'éteint que `sans_tour` (24 h) ;
        l'horloge SLO ne s'arrête que sur un hold de pilote (#1664). Sans cette
        précision, l'assigné croyait avoir parqué le lot et l'escalade
        surprenait."""
        alert = {"lot": self.lot["id"], "level": 1, "step": "intake_started",
                 "waiting": {}, "agent": "dev1", "value": 5400, "threshold": 3600}
        text = alert_briefs._slo_breach(alert)
        self.assertIn("assignee: act on it", text)
        self.assertIn('ameesh work note %d "hold: <reason>"' % self.lot["id"], text)
        self.assertIn("only postpones the `sans_tour` reminder for 24 h", text)
        self.assertIn("does not suspend this SLO clock", text)
        self.assertIn("only a pilot's hold does", text)


class AttenteDecisionTest(_Base):
    """#2378 : un lot `waiting_human` à demande de décision ouverte attend son
    décideur. Non échue, c'est une attente prévue (aucune alerte) ; échue,
    l'alerte vise le pilote et prescrit de vérifier l'échéance avec le
    demandeur, jamais de réassigner le porteur ni de relancer l'owner (canon
    §9). Sans demande, rien ne change."""

    def ask(self, due_in_s=2 * HEURE):
        view = decisions.ask(self.cfg, self.db, requester="dev1",
                             question="Quel critère pour la porte des avis ?",
                             options=["a=union", "b=par auteur"],
                             lot=str(self.lot["id"]), due_ts=time.time() + due_in_s)
        self.now = time.time()
        return view

    def expire(self, view, ago_s=10 * 60):
        """La demande est échue depuis `ago_s` (l'échéance passe en base)."""
        self.db.execute(
            "UPDATE agent_mailbox SET payload = jsonb_set(payload, '{decision,due_ts}',"
            " to_jsonb(%s::float8)) WHERE id = %s",
            (time.time() - ago_s, view["id"]))
        self.now = time.time()

    def test_demande_ouverte_non_echue_tait_l_alerte(self):
        self.qa(verdict_s=100 * 60)
        self.assertEqual([a["level"] for a in self.slo()], [3])
        view = self.ask()
        self.assertEqual(work.get(self.db, self.lot["id"])["state"], "waiting_human")
        self.assertEqual(self.slo(), [])
        self.assertEqual([a for a in exploitation.alerts(self.cfg, self.db, now=self.now,
                                                          **_seuils(stale_lot_s=60))
                          if a["type"] == "stale_lot" and a.get("lot") == self.lot["id"]],
                         [])
        wait = stagnation_wait(self.db, self.lot, self.now)
        self.assertEqual((wait["what"], wait["decision"]), ("decision", view["id"]))
        self.assertIn("decision #%d" % view["id"], work_dependencies.wait_label(wait))

    def test_demande_echue_vise_le_pilote_sans_reassignation(self):
        self.qa(verdict_s=100 * 60)
        view = self.ask()
        self.expire(view)
        alerts = self.slo()
        self.assertEqual([(a["step"], a["level"], a["targets"]) for a in alerts],
                         [("verdict_merge", 3, ["pilot", "avatar", "auditeur"])])
        waiting = alerts[0]["waiting"]
        self.assertEqual((waiting["what"], waiting["decision"]), ("decision", view["id"]))
        out = self.briefs(alerts[0])
        self.assertEqual(sorted(out), ["auditeur", "bureau", "orch"])
        for text in out.values():
            self.assertIn("decision #%d" % view["id"], text)
            self.assertIn("check the deadline with the requester", text)
            self.assertNotIn("remind the decider", text)
            self.assertIn("deadline", text)
            self.assertNotIn("reassign it now", text)
            self.assertNotIn("ameesh work assign", text)

    def test_demande_echue_niveau_1_vise_le_pilote(self):
        self.qa(verdict_s=50 * 60)
        self.expire(self.ask())
        alerts = self.slo()
        self.assertEqual([(a["level"], a["targets"]) for a in alerts], [(1, ["pilot"])])
        out = self.briefs(alerts[0])
        self.assertEqual(sorted(out), ["orch"])
        self.assertIn("pilot: the lot is `waiting_human` on decision", out["orch"])
        self.assertIn("do not reassign its holder", out["orch"])

    def test_waiting_human_sans_demande_inchange(self):
        # ligne antérieure à L233 : `work.move` refuserait la transition
        self.qa(verdict_s=50 * 60)
        self.db.execute("UPDATE work_items SET state = 'waiting_human' WHERE id = %s",
                        (self.lot["id"],))
        self.now = time.time()
        alerts = self.slo()
        self.assertEqual([(a["level"], a["targets"]) for a in alerts], [(1, ["assignee"])])
        self.assertNotIn("decision", alerts[0]["waiting"])
        self.assertIn("assignee: act on it", self.briefs(alerts[0])["dev1"])


def stagnation_wait(db, lot, now):
    from ameesh import stagnation
    row = work.get(db, lot["id"])
    return stagnation.describe(db, [row], now=now)[int(lot["id"])]["planned_wait"]


class RetourAttenteHumaineTest(_Base):
    """#2916 : au retour en intake après une décision owner, le délai intake
    repart de ce retour. Les quatre alertes de niveau 3 du 21/10 venaient de
    lots sortis de `waiting_human` : leur porteur reprenait le travail, une
    réattribution aurait cassé ce tour."""

    def answer_after_two_days(self):
        """Le lot attend une décision owner 2 jours, puis elle est rendue."""
        held_s = 2 * 24 * HEURE
        self.age(held_s)
        view = decisions.ask(self.cfg, self.db, requester="dev1",
                             question="Quel critère pour la porte des avis ?",
                             options=["a=union", "b=par auteur"],
                             lot=str(self.lot["id"]))
        self.assertEqual(work.get(self.db, self.lot["id"])["state"], "waiting_human")
        # la demande a tenu le lot depuis son début (journal)
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s AND state = 'waiting_human'",
            (float(held_s) - 60.0, self.lot["id"]))
        result = decisions.answer(self.cfg, self.db, view["id"], "a",
                                 human="human:alice", channel="cli")
        self.assertEqual(work.get(self.db, self.lot["id"])["state"], "intake")
        self.assertEqual(result["lot"]["state"], "intake")
        return time.time()

    def test_retour_en_intake_repart_de_la_decision(self):
        answered = self.answer_after_two_days()
        for offset, levels in ((300, []), (3660, [1])):
            with self.subTest(offset=offset):
                self.now = answered + offset
                alerts = [a for a in self.slo() if a["step"] == "intake_started"]
                self.assertEqual([a["level"] for a in alerts], levels)

    def test_hold_de_pilote_repart_de_la_levee(self):
        # #2916/#1225 : le cas réel nexlink #1225 — un lot parqué deux jours
        # sous un hold de pilote ne demande pas de réattribution à la levée.
        self.age(2 * 24 * HEURE)
        work.note(self.db, self.lot["id"], "hold: attente des gestes owner",
                  actor="human:pilote")
        # la retenue date du début du lot (journal)
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s AND note LIKE 'hold:%%'",
            (2 * 24 * HEURE - 60.0, self.lot["id"]))
        self.now = time.time()
        self.assertEqual([a for a in self.slo() if a["step"] == "intake_started"], [])
        lifted = time.time()
        work.note(self.db, self.lot["id"], "unhold: gestes owner faits",
                  actor="human:pilote")
        for offset, levels in ((300, []), (3660, [1])):
            with self.subTest(offset=offset):
                self.now = lifted + offset
                alerts = [a for a in self.slo() if a["step"] == "intake_started"]
                self.assertEqual([a["level"] for a in alerts], levels)


class GateObservationRenewalTest(_Base):
    """#7350 B1: the producer refills observations; the CLI never does."""

    def test_notifier_fills_and_renews_expired_gate_cli_only_observes(self):
        from ameesh import plan_git
        self.qa(verdict_s=50 * 60)
        # Cache timestamps round to milliseconds; keep this frozen clock exact.
        self.now = float(int(self.now))
        head, base = "a" * 40, "b" * 40
        self.db.execute("UPDATE work_item_milestones SET sha = %s "
                        "WHERE work_item_id = %s", (head, self.lot["id"]))
        state = notify.empty_state()
        notifier = notify.Notifier(
            self.cfg, notify.parse_config({}), state, dry_run=True,
            clock=lambda: self.now, only=frozenset({"alerts"}),
            log=lambda _message: None)
        klass = {"class": "sensitive", "frozen_sha": head,
                 "repo": "/fixture", "files": [{"path": "src/ameesh/db.py"}]}
        args = exploitation.build_parser().parse_args(["alerts", "--json"])
        with mock.patch.object(lot_class, "repo_for_freeze", return_value=("/fixture", head)), \
                mock.patch.object(lot_class, "default_base", return_value="origin/main"), \
                mock.patch.object(merge_queue, "_class_base", return_value="origin/main"), \
                mock.patch.object(plan_git, "_commit", return_value=base), \
                mock.patch.object(lot_class, "of_lot", return_value=klass), \
                mock.patch.object(merge_queue.time, "time", side_effect=lambda: self.now), \
                mock.patch.object(merge_queue, "review_gate", return_value={"ok": False}) as full:
            notifier.run_pass(self.db, thresholds=_seuils(orchestrators_declared=["orch"]))
            key = str(self.lot["id"])
            self.assertIn(key, state["gates"])
            self.assertFalse(state["gates"][key]["ok"])
            first = state["gates"][key]["at"]
            self.assertEqual(full.call_count, 1)
            notifier.run_pass(self.db, thresholds=_seuils(orchestrators_declared=["orch"]))
            self.assertEqual(full.call_count, 1, "fresh observations are reused")
            self.now += merge_queue.GATE_CACHE_TTL_S + 1
            notifier.run_pass(self.db, thresholds=_seuils(orchestrators_declared=["orch"]))
            self.assertEqual(full.call_count, 2, "the producer must refill after TTL")
            self.assertGreater(state["gates"][key]["at"], first)
            self.assertEqual(self.slo(gate_cache=state["gates"]), [])
            before = dict(state["gates"][key])
            with mock.patch.object(exploitation.db_mod, "connect", return_value=self.db), \
                    mock.patch.object(self.db, "close"), \
                    mock.patch.object(notify, "load_shared_state", return_value=state), \
                    mock.patch.object(notify, "save_shared_state") as save, \
                    mock.patch("sys.stdout"):
                self.assertEqual(exploitation.cmd_alerts(self.cfg, args), 0)
                self.assertEqual(full.call_count, 2)
                self.assertEqual(state["gates"][key], before)
                # The same holds for an expired observation in the CLI:
                # only the lease holder may renew it later.
                self.now += merge_queue.GATE_CACHE_TTL_S + 1
                self.assertEqual(exploitation.cmd_alerts(self.cfg, args), 0)
                self.assertEqual(full.call_count, 2)
                self.assertEqual(state["gates"][key], before)
                save.assert_not_called()
