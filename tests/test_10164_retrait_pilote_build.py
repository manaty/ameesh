# SPDX-License-Identifier: AGPL-3.0-only
"""#10164 : le lot retiré d'un paquet repasse en build, sous `ameesh role run`.

Constat du 09/12 : #10116, retiré du paquet h-20261209-07 par la
recomposition du pilote, restait `validated`. Deux causes : la recomposition
du pilote n'appelait pas `exclude()`, et `exclude()` passait par `ameesh work
move --package-exclusion`, que `work.corrector` refuse à une session non liée
(`role run` retire AGENT_MAIL_NAME, B de mty-amh-docs-01). Témoins :

- `move_excluded` déplace le lot en processus, sans AGENT_MAIL_NAME, sous le
  rôle : `validated` → build, sans boucle d'auteur, trace et acteur gardés ;
- un état hors revue est rendu comme motif, jamais levé ; un lot déjà en build
  est un geste fait ;
- `exclude()` (tic et pilote) passe par ce geste quand il est câblé, jamais
  par la CLI ; un refus laisse la trace en note.
"""
from __future__ import annotations

import os
import re
import unittest
from unittest import mock

from tests.support import PgTestCase
from tests.test_3845_paquet_horaire import HEAD, MANIFEST, NOW, ph
from tests.test_4237_paquet_reprise import HoraireBase, carrier


IDENTITY_KEYS = ("AGENT_MAIL_NAME", "AMEESH_RUNNER_ID", "AGENT_MESH_RUNNER_ID",
                 "AMEESH_LEASE_EPOCH", "AGENT_MESH_LEASE_EPOCH", "AMEESH_ROLE",
                 "AMEESH_ROLE_HOST", "AMEESH_LEASE_OWNER",
                 "AMEESH_ALERT_ORCHESTRATORS")


class _KeepOpen:
    """La connexion du banc survit à la fermeture de `move_excluded`."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def close(self):
        pass


class MoveExcludedTest(PgTestCase):
    """Le geste en processus garde l'autorité du pilote (B #250019)."""

    def setUp(self) -> None:
        super().setUp()
        from ameesh import registry
        slug = re.sub(r"[^a-z0-9]+", "-", self._testMethodName.lower()).strip("-")
        self.role = ("r-" + slug)[:32]
        registry.upsert(self.db, self.role, harness="claude", host="h1",
                        cwd=self.tmp, status="idle")
        self.db.execute(
            "UPDATE agent_registry SET releve = 'election', candidats = ARRAY[%s, %s] "
            " WHERE name = %s", ("h1", "h2", self.role))
        self.db.execute("DELETE FROM host_holds")
        self.db.execute("DELETE FROM host_lifecycle")
        lease = registry.claim(self.db, self.role, "runner-h1", 600, host="h1")
        self.epoch = int(lease["lease_epoch"])

    def _lot(self, state: str) -> int:
        return self.db.query(
            "INSERT INTO work_items (title, state) VALUES (%s, %s) RETURNING id",
            ("retiré du paquet", state))[0]["id"]

    def _move(self, lot: int, *, actor: str | None = None, **env) -> str:
        values = {k: v for k, v in os.environ.items() if k not in IDENTITY_KEYS}
        values.update({k: str(v) for k, v in env.items()})
        with mock.patch.dict(os.environ, values, clear=True):
            return ph.move_excluded(lot, ph.MARK_EXCLUDED + "h-x porteur=#4000 run=pilote",
                                    actor=actor or self.role,
                                    connect=lambda: _KeepOpen(self.db),
                                    load_config=lambda: self.cfg)

    def _under_role(self, lot: int, **extra) -> str:
        env = {"AMEESH_ROLE": self.role, "AMEESH_LEASE_EPOCH": self.epoch,
               "AMEESH_ALERT_ORCHESTRATORS": self.role}
        env.update(extra)
        return self._move(lot, **env)

    def _state(self, lot: int) -> str:
        from ameesh import work
        return work.get(self.db, lot)["state"]

    def test_role_sous_son_bail_renvoie_en_build_sans_session_liee(self):
        from ameesh import work
        lot = self._lot("validated")
        self.assertEqual(self._under_role(lot), "")
        item = work.get(self.db, lot)
        self.assertEqual((item["state"], int(item["loops"])), ("build", 0))
        event = work.events(self.db, lot)[0]
        self.assertTrue(event["note"].startswith(ph.MARK_EXCLUDED + "h-x porteur=#4000"))
        self.assertEqual(event["actor"], self.role)
        # le geste est journalisé sous le bail du rôle
        receipts = self.db.query(
            "SELECT 1 FROM ameesh_events WHERE type = 'pilot.gesture' AND object = %s "
            "AND data->>'ref' = %s", ("agent:" + self.role, "package exclusion #%d" % lot))
        self.assertEqual(len(receipts), 1)

    def test_deja_en_build_est_un_geste_fait(self):
        self.assertEqual(self._under_role(self._lot("build")), "")

    def test_etat_hors_revue_rendu_comme_motif(self):
        lot = self._lot("blocked")
        self.assertIn("not in qa", self._under_role(lot))
        self.assertEqual(self._state(lot), "blocked")

    def test_role_d_epoque_perimee_refuse(self):
        lot = self._lot("validated")
        self.assertIn("refused", self._under_role(lot, AMEESH_LEASE_EPOCH=self.epoch + 7))
        self.assertEqual(self._state(lot), "validated")

    def test_role_sans_epoque_refuse(self):
        lot = self._lot("validated")
        self.assertIn("AMEESH_LEASE_EPOCH",
                      self._move(lot, AMEESH_ROLE=self.role,
                                 AMEESH_ALERT_ORCHESTRATORS=self.role))
        self.assertEqual(self._state(lot), "validated")

    def test_acteur_autre_que_le_role_refuse(self):
        lot = self._lot("validated")
        self.assertIn("is not the role",
                      self._move(lot, actor="mesh-design", AMEESH_ROLE=self.role,
                                 AMEESH_LEASE_EPOCH=self.epoch,
                                 AMEESH_ALERT_ORCHESTRATORS="mesh-design"))
        self.assertEqual(self._state(lot), "validated")

    def test_role_non_pilote_refuse(self):
        lot = self._lot("validated")
        self.assertIn("neither an orchestrator nor a design agent",
                      self._move(lot, AMEESH_ROLE=self.role,
                                 AMEESH_LEASE_EPOCH=self.epoch))
        self.assertEqual(self._state(lot), "validated")

    def test_session_liee_non_pilote_refusee(self):
        # l'agent lié lance `recompose --exclude` sans AMEESH_ROLE : l'autorité
        # de la CLI (`work.corrector`) s'applique, refus, lot inchangé
        lot = self._lot("validated")
        why = self._move(lot, AGENT_MAIL_NAME=self.role, AMEESH_RUNNER_ID="runner-h1",
                         AMEESH_LEASE_EPOCH=self.epoch)
        self.assertIn("package exclusion refused", why)
        self.assertEqual(self._state(lot), "validated")

    def test_session_non_liee_au_nom_d_un_agent_refusee(self):
        lot = self._lot("validated")
        self.assertIn("unbound session", self._move(lot, actor="mesh-design"))
        self.assertEqual(self._state(lot), "validated")

    def test_humain_nomme_renvoie_en_build(self):
        lot = self._lot("qa")
        self.assertEqual(self._move(lot, actor="human:smichea"), "")
        self.assertEqual(self._state(lot), "build")


class ExcludeWiringTest(HoraireBase):
    def setUp(self):
        super().setUp()
        self.moved: list[tuple[int, str]] = []
        self.refusal = ""

        def mover(lot, trace):
            self.moved.append((lot, trace))
            return self.refusal

        self.ctx.exclusion_move = mover
        self.ctx.epoch = 0
        item = carrier(sha=HEAD, created=NOW - 3600)
        item["events"] = [{"note": ph.MARK_CI + HEAD, "created_ts": NOW - 3000}]
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        self.shell.items[3801] = {"id": 3801, "state": "validated"}
        # la tête recomposée ne porte plus #3801 (B docs-01 #52887)
        self.after = MANIFEST.replace(
            "| 1 | #3801 | `035249f490d2` | `035249f49` | composition |\n", "")
        ph.manifest_at = (lambda ctx, item, sha:
                          self.manifest if sha == HEAD else self.after)

    def test_retrait_du_pilote_par_le_geste_en_processus(self):
        self.shell.recomposed_head = "f" * 40
        ph.pilot_recompose(self.ctx, 4000, [3801], ["test_5947 rouge"])
        self.assertEqual([lot for lot, _ in self.moved], [3801])
        self.assertIn("run=pilote motif=test_5947 rouge : ", self.moved[0][1])
        self.assertEqual(self.shell.ran("work", "move"), [])

    def _interrupted(self, *, frozen: str, extra=()):
        """Tentative du pilote marquée (pid d'un autre hôte, périmée), puis gel."""
        self.marked = NOW - ph.ATTEMPT_STALE - 600
        self.packet_at = self.marked - 3600
        item = self.shell.items[4000]
        item["events"] = [
            {"note": ph.MARK_CI + HEAD, "created_ts": NOW - 3000},
            {"note": ph.MARK_ATTEMPT + "recomposition n=1 base=%s par=agents-9:7 "
             "run=pilote sans=3801 gel=%.3f motifs=[\"rouge\"]"
             % (HEAD, self.packet_at),
             "created_ts": self.marked}, *extra]
        item["freeze"] = {"declared": {"sha": frozen, "at_ts": self.marked + 60}}
        return item

    def _trace_on_move(self):
        def mover(lot, trace):
            # un refus n'écrit rien ; exclude() pose alors la trace en note
            self.moved.append((lot, trace))
            if self.refusal:
                return self.refusal
            self.shell.items[lot].setdefault("events", []).append(
                {"note": trace, "created_ts": NOW})
            self.shell.items[lot]["state"] = "build"
            return ""
        self.ctx.exclusion_move = mover

    def test_processus_mort_apres_publication_le_tic_finalise(self):
        # B cx2 : recomposition publiée (tête regelée), processus mort avant
        # la boucle ; le tic suivant renvoie le lot en build, une seule fois
        self._trace_on_move()
        item = self._interrupted(frozen="f" * 40)
        ph.settle_pilot_exclusions(self.ctx, item)
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual([lot for lot, _ in self.moved], [3801])
        self.assertIn("run=pilote motif=rouge : ", self.moved[0][1])

    def test_follow_finalise_une_reprise_achevee(self):
        self._trace_on_move()
        item = self._interrupted(frozen="f" * 40)
        ph.follow(self.ctx, item)
        self.assertEqual([lot for lot, _ in self.moved], [3801])

    def test_tentative_interrompue_sans_tete_neuve_n_est_pas_finalisee(self):
        item = self._interrupted(frozen=HEAD)
        item["freeze"] = {"declared": {"sha": HEAD, "at_ts": self.marked - 60}}
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(self.moved, [])

    def test_gel_anterieur_a_la_marque_n_est_pas_finalise(self):
        item = self._interrupted(frozen="f" * 40)
        item["freeze"]["declared"]["at_ts"] = self.marked - 1
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(self.moved, [])

    def test_porteur_clos_sans_tete_neuve_pas_de_retrait(self):
        item = self._interrupted(frozen=HEAD)
        item["state"] = "merged"
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(self.moved, [])

    def test_marque_porte_le_gel_du_paquet(self):
        item = self._interrupted(frozen="f" * 40)
        self.assertEqual(ph.attempts(item)[-1].packet_frozen_at, self.packet_at)

    def test_refus_transitoire_rejoue_puis_deplace(self):
        # B cx2 : un refus écrit la trace en note, le lot reste en revue ; le
        # tic suivant rejoue le déplacement
        self._trace_on_move()
        item = self._interrupted(frozen="f" * 40)
        self.refusal = "base : connexion perdue"
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(self.shell.items[3801]["state"], "validated")
        self.refusal = ""
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(self.shell.items[3801]["state"], "build")
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(len(self.moved), 2)

    def test_refus_persistant_borne(self):
        self._trace_on_move()
        item = self._interrupted(frozen="f" * 40)
        self.refusal = "lot 3801 refusé"
        for _ in range(ph.MAX_ATTEMPTS + 2):
            ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(len(self.moved), ph.MAX_ATTEMPTS)
        self.assertTrue(any("laissé au pilote" in line for line in self.ctx.log))

    def test_lot_regele_avant_la_demande_du_pilote_conserve(self):
        # B cx2 : regel du lot après le gel du paquet mais avant la marque du
        # pilote ; la garde #7271 compare au gel du paquet de départ
        self._trace_on_move()
        item = self._interrupted(frozen="f" * 40)
        self.shell.items[3801]["freeze"] = {"declared": {
            "sha": "c" * 40, "at_ts": self.packet_at + 60}}
        ph.settle_pilot_exclusions(self.ctx, item)
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(self.moved, [])
        self.assertEqual(self.shell.items[3801]["state"], "validated")
        kept = [n for n in ph.marks(self.shell.items[3801]) if " conservé " in n]
        self.assertEqual(len(kept), 1, kept)

    def test_tentative_posterieure_qui_garde_le_lot_ne_le_retire_pas(self):
        # B docs-01 #52887 : la tentative du pilote échoue sans publier ; une
        # tentative d'un autre run, repartie de la même base, publie une tête
        # qui garde #3801 : aucun retour en build
        self._trace_on_move()
        item = self._interrupted(frozen="f" * 40)
        item["events"].append(
            {"note": ph.MARK_ATTEMPT + "recomposition n=1 base=%s par=agents-9:8 "
             "run=membre-revalide sans= epoque=289" % HEAD,
             "created_ts": self.marked + 30})
        self.after = MANIFEST
        ph.settle_pilot_exclusions(self.ctx, item)
        ph.follow(self.ctx, item)
        self.assertEqual(self.moved, [])
        self.assertEqual(self.shell.items[3801]["state"], "validated")
        self.assertTrue(any("#3801 encore dans le paquet gelé" in line
                            for line in self.ctx.log), self.ctx.log)

    def test_manifeste_illisible_reporte_le_retrait(self):
        item = self._interrupted(frozen="f" * 40)

        def unreadable(ctx, item, sha):
            raise ph.HoraireError("manifeste absent")
        with mock.patch.object(ph, "manifest_at", unreadable):
            ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(self.moved, [])
        self.assertTrue(any("retraits du pilote reportés" in line
                            for line in self.ctx.log), self.ctx.log)

    def test_manifeste_mal_forme_reporte_le_retrait(self):
        # B docs-01 #52906 : sans section `## Composition`, paquet-auto lève
        # son InputError ; le tic reporte au lieu de sortir en échec
        item = self._interrupted(frozen="f" * 40)
        self.after = "# Paquet\n\nsans composition\n"
        ph.settle_pilot_exclusions(self.ctx, item)
        self.assertEqual(self.moved, [])
        self.assertTrue(any("retraits du pilote reportés" in line
                            for line in self.ctx.log), self.ctx.log)

    def test_refus_laisse_la_trace_en_note(self):
        self.refusal = "lot 3801 is in blocked"
        self.assertTrue(ph.exclude(self.ctx, 3801, 4000, "h-x", "77", ["t.a"]))
        notes = ph.marks(self.shell.items[3801])
        self.assertTrue(any(n.startswith(ph.MARK_EXCLUDED + "h-x porteur=#4000 run=77 "
                                         "tests=t.a") for n in notes), notes)
        self.assertIn("#3801 non repassé en build : lot 3801 is in blocked", self.ctx.log)


if __name__ == "__main__":
    unittest.main()
