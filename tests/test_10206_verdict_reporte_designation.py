# SPDX-License-Identifier: AGPL-3.0-only
"""#10206 : un verdict `ok` reporté sur la tête tient son siège à la désignation.

Constat nexlink #6625 (10/12) : la porte venait de valider la tête gelée
`e3eb0a86` avec l'avis `ok` de codex reporté la veille (`ff9d8315c3a8` ->
`e3eb0a86`, 09/12 08:50), mais le gel a annoncé « 1 missing … families
without an available reviewer: codex » : le verdict comptait pour la porte,
pas pour la désignation, qui ne couvrait un siège que par un siège manuel ou
automatique du même gel. La famille codex était en pause au gel ; son avis,
lui, était bien sur la tête.

Le témoin : le même `ok` porté par un jalon `verdict` de la tête gelée (note
du report) et par son reçu de provenance, la famille du relecteur en pause au
gel. La désignation doit compter le siège, ne plus annoncer la famille
manquante, et ne pas redemander l'avis déjà rendu. Un `blocked` dernier ne
couvre rien ; un `ok` après un `blocked` couvre.
"""
from __future__ import annotations

from ameesh import registry, work
from ameesh.work_reviewers import designated

from .test_2487_designation_carry import _Fixture, _git


class _VerdictSeatFixture(_Fixture):
    """Un avis sur la tête gelée, écrit comme un report l'écrit (#2442)."""

    def verdict_on_head(self, actor: str, verdict: str = "ok", *,
                        sha: str | None = None) -> dict:
        mark = work.milestone(
            self.db, self.lot, "verdict", sha=sha or self.repo.reviewed,
            actor=actor, verdict=verdict, repo=self.repo.root,
            note="verdict carried: alignment of the reviewed head")
        # #2928 : la porte sensible ne compte que les verdicts à reçu exact.
        harness = str((registry.get(self.db, actor) or {}).get("harness") or "")
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            ("milestone:%d" % int(mark["id"]), sha or self.repo.reviewed,
             actor, "s-" + harness, "t", harness, self.lot))
        return mark

    def freeze(self, sha: str):
        """Le gel sur le dépôt du témoin : les contrôles lisent ce commit."""
        outcome: dict = {}
        row = work.milestone(self.db, self.lot, "frozen", sha=sha,
                             actor="author", outcome=outcome,
                             repo=self.repo.root)
        return row, outcome

    def pause(self, name: str = "rev2") -> None:
        """La famille de `name` n'a plus de relecteur disponible au gel."""
        self.db.execute(
            "UPDATE agent_registry SET operator_paused = true WHERE name = %s",
            (name,))


class VerdictSeatTest(_VerdictSeatFixture):
    """Le verdict `ok` de la tête couvre son siège, report compris."""

    def test_a_carried_ok_covers_its_paused_family(self):
        self.verdict_on_head("rev2")
        self.pause("rev2")

        _, outcome = self.freeze(self.repo.reviewed)

        self.assertEqual(outcome["state"], "designated", outcome)
        self.assertEqual(outcome["missing"], 0, outcome)
        self.assertEqual({row["name"] for row in outcome["reviewers"]},
                         {"rev1", "rev2"}, outcome)
        self.assertIn("already covered by a verdict", outcome["why"], outcome)
        self.assertNotIn("families without an available reviewer: codex",
                         outcome["why"], outcome)
        # L'avis de rev2 est déjà sur la tête : seul rev1 est sollicité.
        self.assertEqual([row["recipient"] for row in self.mailbox()], ["rev1"])
        self.assertEqual(set(designated(work.get(self.db, self.lot))),
                         {"rev1", "rev2"})

    def test_the_gate_and_the_designation_count_the_same_carried_ok(self):
        # La tête porte les deux avis `ok` ; codex (rev2) est en pause au gel.
        self.verdict_on_head("rev2")
        self.verdict_on_head("rev1")
        self.pause("rev2")
        gate = self.gate(self.repo.reviewed)
        self.assertTrue(gate["ok"], gate["why"])

        _, outcome = self.freeze(self.repo.reviewed)

        self.assertEqual(outcome["state"], "designated", outcome)
        self.assertEqual(outcome["missing"], 0, outcome)
        self.assertEqual({row["name"] for row in outcome["reviewers"]},
                         {"rev1", "rev2"}, outcome)
        # Les deux avis sont déjà rendus : aucune demande ne part.
        self.assertEqual(self.mailbox(), [])

    def test_a_correctors_ok_does_not_mask_an_independent_same_family_ok(self):
        # B impl-11 : rev1 (claude), relecteur désigné du premier gel, a rendu
        # `ok` puis poussé un petit correctif produit : la porte l'exclut par
        # son nom (correcteur) et sa famille pour son delta, mais elle compte
        # rev3 (claude), indépendant, déjà `ok` sur la tête, et rev5 (deepseek).
        # La désignation ne doit pas dédupliquer claude sur rev1 avant le
        # filtre des noms : elle annoncerait un siège manquant que la porte
        # tient pour couvert.
        _, first = self.freeze(self.repo.reviewed)
        self.assertEqual(first["state"], "designated", first)
        _git(self.repo.root, "switch", "-q", "lot/9-x")
        head = self.repo.commit("src/ameesh/lot_fix.py", "fix\n", "small fix")
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            ("commit:" + head, head, "rev1", "s-claude", "t", "claude", self.lot))
        for name, harness in (("rev3", "claude"), ("rev5", "deepseek")):
            registry.upsert(self.db, name, harness=harness, host=self.cfg.host,
                            cwd=self.repo.root, status="idle")
            self.db.execute(
                "UPDATE agent_registry SET team = 'ameesh', capabilities ="
                " ARRAY['read','report-drift','propose'], roles ="
                " ARRAY['implementation'] WHERE name = %s", (name,))
        self.verdict_on_head("rev1", sha=head)
        self.verdict_on_head("rev2", sha=head)
        self.verdict_on_head("rev3", sha=head)
        self.verdict_on_head("rev5", sha=head)
        self.pause("rev3")
        self.db.execute("DELETE FROM agent_mailbox")
        gate = self.gate(head)
        self.assertTrue(gate["ok"], gate["why"])

        _, outcome = self.freeze(head)

        self.assertEqual(outcome["state"], "designated", outcome)
        self.assertEqual(outcome["missing"], 0, outcome)
        # rev1 reste correcteur : son nom ne redevient pas siège. rev3, déjà
        # `ok` sur la tête, couvre claude sans être redésigné ni relancé.
        self.assertEqual({row["name"] for row in outcome["reviewers"]},
                         {"rev2", "rev3", "rev5"}, outcome)
        self.assertIn("already covered by a verdict", outcome["why"], outcome)
        self.assertNotIn("families without an available reviewer: claude",
                         outcome["why"], outcome)
        self.assertEqual(self.mailbox(), [])

    def test_a_blocked_last_verdict_covers_no_seat(self):
        self.verdict_on_head("rev2")
        self.verdict_on_head("rev2", "blocked")
        self.verdict_on_head("rev1")
        self.pause("rev2")

        _, outcome = self.freeze(self.repo.reviewed)

        self.assertEqual(outcome["state"], "waiting", outcome)
        self.assertEqual(outcome["missing"], 1, outcome)
        self.assertIn("families without an available reviewer: codex",
                      outcome["why"], outcome)
        # Aucune demande de relecture ne part : rev1 a rendu son avis, rev2
        # n'a pas couvert son siège. L'attente peut notifier le pilote.
        self.assertEqual([row["recipient"] for row in self.mailbox()
                          if row["recipient"] in {"rev1", "rev2"}], [])

    def test_an_ok_after_a_blocked_verdict_covers_the_seat(self):
        self.verdict_on_head("rev2", "blocked")
        self.verdict_on_head("rev2")
        self.pause("rev2")

        _, outcome = self.freeze(self.repo.reviewed)

        self.assertEqual(outcome["state"], "designated", outcome)
        self.assertEqual(outcome["missing"], 0, outcome)
        self.assertIn("rev2", {row["name"] for row in outcome["reviewers"]})
        self.assertEqual([row["recipient"] for row in self.mailbox()], ["rev1"])
