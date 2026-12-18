# SPDX-License-Identifier: AGPL-3.0-only
"""#10413 (R4, N de #10398, décision mesh-design #254612 b) : la pointe de la
cible au gel est écrite dans la marque de désignation et lue en priorité par
la preuve A8.

La base de la preuve était le début du delta relu (#6365). Une cible qui a
corrigé le défaut entre le départ de la branche et le gel donnait alors un
« rouge avant » trompeur : la pointe de la cible au gel le rend vert, la
preuve n'est plus probante.
"""
from __future__ import annotations

import io
import json
import tempfile
from contextlib import redirect_stdout
from types import SimpleNamespace

from ameesh import registry, storage, work
from ameesh import repair_proof as rpf
from ameesh import reproduction_plan as rp
from ameesh import review_designation as rd
from ameesh import review_designation_activation as activation
from ameesh import review_designation_pg as pg

from .support import PgTestCase
from .test_10398_repair_proof import WITNESS, ToyRepo, plan
from .test_2447_review_designation_activation import _ActivationFixture
from .test_6661_risk_trace import BASE, FAMILIES, SHA_A, inputs, policy

TIP = "e" * 40


class MarkTest(PgTestCase):
    """Le port tracé joint la pointe au gel écrit ; la marque la garde."""

    def setUp(self):
        super().setUp()
        for name, harness in (("r1", "claude"), ("r2", "codex"), ("pilot", "claude")):
            registry.upsert(self.db, name, harness=harness, host=self.cfg.host,
                            status="idle")

    def designate(self, tip: str) -> dict:
        lot = int(work.add(self.db, title="pointe au gel", app="ameesh")["id"])
        storage.of(self.db).work.add_milestone(
            lot, "frozen", sha=SHA_A, actor="author", verdict=None, note="")
        found = policy("sensitive", required=2, policy_required=2)
        port = activation._TracedPort(pg.PgPort(self.db),
                                      activation.risk_trace(inputs(found)),
                                      target_tip=tip)
        rd.apply({"id": lot, "state": "build", "title": "t", "app": "ameesh"},
                 families=FAMILIES, policy=found.rules, paths=["src/ameesh/x.py"],
                 port=port, freeze_sha=SHA_A,
                 authors=[{"name": "author", "family": "deepseek"}],
                 candidates=[rd.Candidate("r1", "claude"), rd.Candidate("r2", "codex")],
                 risk=found.risk, base=BASE, policy_ref=found.ref,
                 notify="pilot", required=found.required)
        notes = [row["note"] for row in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s ORDER BY id",
            (lot,)) if str(row["note"]).startswith(pg.MARK_PREFIX)]
        return lot, json.loads(notes[-1].partition(": ")[2])

    def test_la_marque_garde_la_pointe_et_le_debut_du_delta(self):
        lot, mark = self.designate(TIP)
        self.assertEqual(mark["target_tip"], TIP)
        self.assertEqual(mark["base"], BASE)
        freeze_id = mark["freeze"]["id"]
        self.assertEqual(rpf.recorded_base(self.db, lot, freeze_id), TIP)

    def test_sans_pointe_la_marque_reste_celle_d_avant(self):
        lot, mark = self.designate("")
        self.assertNotIn("target_tip", mark)
        self.assertEqual(rpf.recorded_base(self.db, lot, mark["freeze"]["id"]), BASE)


class FrozenTipTest(_ActivationFixture, PgTestCase):
    """Avis cx2 et dev3 sur 81fcb831152c : la pointe est figée par la première
    marque du gel et réutilisée par la redésignation, la continuation d'un
    regel et le reseat, même quand la cible a avancé entre-temps."""

    def mark_of(self, note):
        return json.loads(note.partition(": ")[2])

    def advance_target(self):
        """La cible avance (un autre lot fusionné) sans toucher la tête du lot."""
        current = self.repo.git("rev-parse", "--abbrev-ref", "HEAD")
        self.repo.git("checkout", "-q", "-b", "cible", self.base)
        self.repo.write("src/ameesh/autre.py", "autre\n")
        advanced = self.repo.commit("autre lot")
        self.repo.git("checkout", "-q", current)
        self.db.execute("UPDATE work_items SET branch_target = %s WHERE id = %s",
                        (advanced, self.lot))
        return advanced

    def freeze_id(self):
        return int(self.mark_of(self.marks()[-1])["freeze"]["id"])

    def test_premiere_marque_porte_la_pointe_du_gel(self):
        _, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)
        self.assertEqual(self.mark_of(self.marks()[-1])["target_tip"], self.base)
        self.assertEqual(rpf.recorded_base(self.db, self.lot, self.freeze_id()),
                         self.base)

    def test_redesignation_apres_avancement_garde_la_pointe(self):
        self.freeze()
        freeze_id = self.freeze_id()
        before = len(self.marks())
        advanced = self.advance_target()
        activation.designate(self.cfg, self.db, self.lot, force=True)
        marks = self.marks()
        self.assertGreater(len(marks), before, "la redésignation écrit sa marque")
        latest = self.mark_of(marks[-1])
        self.assertEqual(latest["freeze"]["id"], freeze_id)
        self.assertEqual(latest["target_tip"], self.base)
        self.assertNotEqual(latest["target_tip"], advanced)
        self.assertEqual(rpf.recorded_base(self.db, self.lot, freeze_id), self.base)

    def test_reseat_garde_la_pointe(self):
        self.freeze()
        freeze_id = self.freeze_id()
        advanced = self.advance_target()
        # le commit direct de `_reseat` (hors `_TracedPort`) passe au port la
        # pointe relue à ce passage : le port garde celle figée au gel
        freeze = {"id": freeze_id, "sha": self.frozen}
        pg.PgPort(self.db).commit(
            self.lot, freeze=dict(freeze, target_tip=advanced), required=1,
            state=rd.DESIGNATED, reviewers=[{"name": "r1", "family": "claude"}],
            missing=0, why="covered",
            authors=(), policy_ref="canon@x", force=True)
        self.assertEqual(self.mark_of(self.marks()[-1])["target_tip"], self.base)

    def test_continuation_d_un_regel_porte_la_pointe(self):
        self.freeze()
        self.repo.write("src/ameesh/mail.py", "head2\n")
        self.frozen = self.repo.commit("head2")
        self.receipts()
        second = work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                                actor="author", on_frozen=lambda *a: {},
                                after_commit=[])
        out = activation.designate(self.cfg, self.db, self.lot,
                                   freeze={"id": int(second["id"]),
                                           "sha": str(second["sha"])})
        self.assertTrue(out.get("continued"), out)
        continued = [note for note in self.notes()
                     if note.startswith(pg.continued_mark_prefix(self.lot))]
        self.assertEqual(pg.continued_mark_of(continued[-1])["target_tip"], self.base)
        # la preuve A8 lit la continuation seule de ce gel
        self.assertEqual(rpf.recorded_base(self.db, self.lot, int(second["id"])),
                         self.base)


class ProofTest(PgTestCase):
    """La preuve A8 jouée sur la pointe : une cible déjà corrigée ne prouve rien."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = ToyRepo(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def proof(self, *, tip: str) -> dict:
        lot = work.add(self.db, title="défaut", app="ameesh", type="bug",
                       actor="auteur")["id"]
        rp.deposit(self.db, work.get(self.db, lot),
                   plan(lot, head=self.repo.base, witness=WITNESS), actor="auteur")
        freeze_id = self.db.query(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, note)"
            " VALUES (%s, 'frozen', %s, 'test', '') RETURNING id",
            (lot, self.repo.fixed))[0]["id"]
        work.note(self.db, lot, pg._mark_note(
            lot, freeze_id, state="designated", required=1, reviewers=(),
            missing=0, why="", authors=(), policy_ref="canon@x",
            sha=self.repo.fixed, base=self.repo.base, target_tip=tip),
            actor="ameesh")
        out = io.StringIO()
        args = SimpleNamespace(id=lot, repo=self.repo.root, remote="origin",
                               timeout=120, json=True, actor="auteur")
        with redirect_stdout(out):
            self.assertEqual(rpf.run(None, self.db, args), 0)
        return json.loads(out.getvalue())

    def test_cible_deja_corrigee_au_gel_non_probante(self):
        # le delta part de `base` (rouge), mais la cible au gel porte déjà le
        # correctif : la preuve joue la pointe, verte avant
        payload = self.proof(tip=self.repo.fixed)
        self.assertEqual(payload["base"]["sha"], self.repo.fixed)
        self.assertFalse(payload["base"]["fallback"])
        self.assertEqual(payload["before"]["state"], rpf.GREEN)
        self.assertEqual(payload["verdict"], rpf.NOT_PROVEN)

    def test_cible_encore_fautive_au_gel_probante(self):
        payload = self.proof(tip=self.repo.base)
        self.assertEqual(payload["verdict"], rpf.PROVEN)
