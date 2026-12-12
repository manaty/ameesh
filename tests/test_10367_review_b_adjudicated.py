# SPDX-License-Identifier: AGPL-3.0-only
"""#10367 — la clôture d'une relecture après fusion lit les constats tranchés.

Un B dont le relecteur est retiré bloquait la clôture pour toujours : la
garde ne comptait que le dernier verdict de chaque relecteur et exigeait le
`ok` du **même** relecteur après le correctif. Le constat est désormais lu
dans le journal #6669 :

* `refuted` ne bloque plus quand le relecteur a quitté le registre (un
  retrait par un relecteur actif exige une adjudication authentifiée à son
  nom) ;
* `confirmed` avec correctif est levé quand le relecteur ne peut plus rendre
  son verdict (retiré ou absent du registre) et qu'un `ok` postérieur d'un
  relecteur de la **même famille** est rendu sur une révision qui **contient
  le correctif** : un `ok` sur l'ancienne tête ne prouve rien, même après la
  fusion (#254295). Le correctif est prouvé dans la ligne relue ou fusionné
  avant cet `ok` (jalon `merged`, jamais `%ct`, #54106) ; l'`ok` rendu sur la
  révision corrigée compte dans le quorum.

La famille reste l'unité de la mission due (#6990/#10138) : un avis d'une
autre famille ne remplace jamais la famille nommée, et un relecteur présent
garde la règle du même relecteur. Un `confirmed` sans correctif ou un
`undecided` laisse le blocage en vigueur.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import (lot_class, merge_queue, plan_git, registry, review_finding,
                    review_lot, work)

from .support import PgTestCase

SHA = "a" * 40
CORRECTION = "c" * 40
LATER = "d" * 40
OTHER = "b" * 40
T = 1_760_000_000.0


class GuardFindingTest(unittest.TestCase):
    """La décision de levée, sans base : résolutions, retrait et familles."""

    LOT = 10318

    def resolution(self, milestone_id=1, *, state="confirmed",
                   basis="correction", correction_sha=CORRECTION,
                   witness=SHA, independent=True,
                   withdrawn_by="", adjudicator="") -> dict:
        return {int(milestone_id): {
            "milestone_id": int(milestone_id),
            "witness_sha": witness,
            "state": state,
            "basis": basis,
            "correction_sha": correction_sha,
            "independent": independent,
            "withdrawn_by": withdrawn_by,
            "adjudicator": adjudicator,
        }}

    def guard(self, verdicts, *, resolutions=None, retired=(), absent=(),
              author_family="deepseek", required=1, families=(),
              created_ts=0.0, repo="", evidence=None, ancestors=()):
        rows = []
        for index, entry in enumerate(verdicts, 1):
            actor, kind = entry[0], entry[1]
            at = entry[2] if len(entry) > 2 else T + index
            sha = entry[3] if len(entry) > 3 else SHA
            rows.append({"id": index, "kind": "verdict", "actor": actor,
                         "verdict": kind, "sha": sha, "at_ts": at})
        item = {"id": 9, "issue_ref": review_lot.ref_of(self.LOT),
                "created_ts": created_ts}
        source = {"id": self.LOT, "assignee": "a1", "app": "ameesh"}
        family_of = {"r1": "deepseek", "cx1": "codex", "cx2": "codex",
                     "cl1": "claude", "gone": "codex", "a1": "deepseek"}

        def family(_db, mark):
            return family_of.get(str(mark.get("actor") or ""), "")

        def registry_row(_db, name):
            if name in absent:
                return None
            return {"name": name, "harness": family_of.get(name, ""),
                    "retired_ts": T if name in retired else None}

        with mock.patch.object(review_lot, "requirement_of", return_value={
                "schema": review_lot.MARK_SCHEMA, "source": self.LOT,
                "sha": SHA, "required": required, "author": "a1",
                "author_family": author_family,
                "families": list(families)}), \
                mock.patch.object(work, "get", return_value=source), \
                mock.patch.object(work, "milestones", return_value=rows), \
                mock.patch.object(review_lot, "_repo_of_agent", return_value=repo), \
                mock.patch.object(review_lot, "_correction_evidence",
                                  return_value=({"sha": CORRECTION,
                                                 "in_head": True, "at": 0.0}
                                                if evidence is None
                                                else evidence)), \
                mock.patch.object(review_lot, "_git_ancestor",
                                  side_effect=lambda _repo, left, right:
                                  (left, right) in ancestors), \
                mock.patch.object(lot_class, "repository", return_value=""), \
                mock.patch.object(merge_queue, "verdict_family", side_effect=family), \
                mock.patch.object(registry, "get", side_effect=registry_row), \
                mock.patch.object(review_finding, "latest_resolutions",
                                  return_value=resolutions or {}):
            return review_lot.guard_delivery(object(), item)

    # -- constat infirmé --------------------------------------------------

    def test_a_withdrawal_signed_by_the_reviewer_does_not_block(self):
        # #54106 : withdrawn_by libre ne suffit pas ; l'adjudication authentifiée
        # doit porter le nom du relecteur lui-même.
        out = self.guard(
            [("cx1", "blocked", T), ("cx2", "ok", T + 10)],
            resolutions=self.resolution(state="refuted", basis="withdrawal",
                                        correction_sha=None,
                                        withdrawn_by="cx1",
                                        adjudicator="cx1"))
        self.assertEqual(out["accepted"], ["cx2"])

    def test_a_withdrawal_by_the_reviewer_still_leaves_the_verdict_due(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard(
                [("cx1", "blocked", T)],
                resolutions=self.resolution(state="refuted", basis="withdrawal",
                                            correction_sha=None,
                                            withdrawn_by="cx1",
                                            adjudicator="cx1"))
        self.assertNotIn("bloquant", str(caught.exception))
        self.assertIn("0 rendu(s)", str(caught.exception))

    def test_a_refuted_b_of_an_active_reviewer_still_blocks(self):
        # B impl-13 (#54100) : une adjudication `refuted` d'une autre famille
        # n'écarte pas le B d'un relecteur actif, même suivie d'un `ok`.
        with self.assertRaises(work.WorkError) as caught:
            self.guard(
                [("cx1", "blocked", T), ("cl1", "ok", T + 10)],
                resolutions=self.resolution(state="refuted", basis="evidence",
                                            correction_sha=None))
        self.assertIn("bloquant", str(caught.exception))

    def test_a_third_party_cannot_withdraw_an_active_reviewers_b(self):
        # #54106 : un adjudicateur indépendant écrit withdrawn_by=cx1 (texte
        # libre) ; l'adjudication authentifiée est cl1, donc pas de retrait.
        with self.assertRaises(work.WorkError) as caught:
            self.guard(
                [("cx1", "blocked", T), ("cx2", "ok", T + 10)],
                resolutions=self.resolution(state="refuted", basis="withdrawal",
                                            correction_sha=None,
                                            withdrawn_by="cx1",
                                            adjudicator="cl1"))
        self.assertIn("bloquant", str(caught.exception))

    def test_a_refuted_b_lifts_when_the_reviewer_is_gone(self):
        out = self.guard(
            [("cx1", "blocked", T), ("cx2", "ok", T + 10)],
            retired={"cx1"},
            resolutions=self.resolution(state="refuted", basis="evidence",
                                        correction_sha=None))
        self.assertEqual(out["accepted"], ["cx2"])

    # -- correction confirmée, relecteur retiré ---------------------------

    def test_a_retired_reviewer_is_replaced_by_the_same_family(self):
        out = self.guard(
            [("cx1", "blocked", T), ("cx2", "ok", T + 10)],
            retired={"cx1"}, resolutions=self.resolution())
        self.assertEqual(out["accepted"], ["cx2"])

    def test_a_reviewer_absent_from_the_registry_is_replaced_too(self):
        out = self.guard(
            [("gone", "blocked", T), ("cx2", "ok", T + 10)],
            absent={"gone"}, resolutions=self.resolution())
        self.assertEqual(out["accepted"], ["cx2"])

    def test_an_ok_before_the_correction_merge_does_not_lift(self):
        # B d'ameesh-cx2 (#54106) : un `ok` rendu sur une révision qui contient
        # le correctif mais avant sa fusion ne prouve rien (jalon merged).
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10, LATER)],
                       retired={"cx1"},
                       resolutions=self.resolution(),
                       evidence={"sha": CORRECTION, "in_head": False,
                                 "at": T + 20},
                       ancestors={(SHA, LATER), (CORRECTION, LATER)})
        self.assertIn("bloquant", str(caught.exception))

    def test_an_ok_on_the_old_head_after_the_correction_does_not_lift(self):
        # B cx2 #254295 : l'avis porte sur l'ancienne tête ; même rendu après
        # la fusion du correctif, il n'a pas examiné le correctif.
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10)],
                       retired={"cx1"},
                       resolutions=self.resolution(),
                       evidence={"sha": CORRECTION, "in_head": False, "at": T})
        self.assertIn("bloquant", str(caught.exception))

    def test_an_ok_on_a_revision_containing_the_correction_lifts(self):
        out = self.guard(
            [("cx1", "blocked", T), ("cx2", "ok", T + 10, LATER)],
            retired={"cx1"}, resolutions=self.resolution(),
            evidence={"sha": CORRECTION, "in_head": False, "at": T},
            ancestors={(SHA, LATER), (CORRECTION, LATER)})
        self.assertEqual(out["accepted"], ["cx2"])

    def test_a_later_ok_without_the_correction_content_does_not_lift(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10, OTHER)],
                       retired={"cx1"}, resolutions=self.resolution(),
                       evidence={"sha": CORRECTION, "in_head": False, "at": T},
                       ancestors={(SHA, OTHER)})
        self.assertIn("bloquant", str(caught.exception))

    def test_a_correction_already_in_the_reviewed_head_needs_no_date(self):
        # Le correctif est un ancêtre de la tête relue : l'`ok` rendu sur
        # cette tête l'a vu, aucune horloge n'entre en jeu.
        out = self.guard(
            [("cx1", "blocked", T), ("cx2", "ok", T + 10)],
            retired={"cx1"}, resolutions=self.resolution(),
            evidence={"sha": CORRECTION, "in_head": True, "at": 0.0})
        self.assertEqual(out["accepted"], ["cx2"])

    def test_without_any_correction_evidence_the_block_stays(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10)],
                       retired={"cx1"},
                       resolutions=self.resolution(), evidence={})
        self.assertIn("bloquant", str(caught.exception))

    def test_the_replacement_counts_in_the_two_family_quorum(self):
        out = self.guard(
            [("cx1", "blocked", T), ("cx2", "ok", T + 10),
             ("r1", "ok", T + 11)],
            retired={"cx1"}, author_family="claude", required=2,
            resolutions=self.resolution())
        self.assertEqual(sorted(out["accepted"]), ["cx2", "r1"])

    def test_a_later_replacement_counts_in_the_two_family_quorum(self):
        out = self.guard(
            [("cx1", "blocked", T), ("cx2", "ok", T + 10, LATER),
             ("r1", "ok", T + 11)],
            retired={"cx1"}, author_family="claude", required=2,
            resolutions=self.resolution(),
            evidence={"sha": CORRECTION, "in_head": False, "at": T},
            ancestors={(SHA, LATER), (CORRECTION, LATER)})
        self.assertEqual(sorted(out["accepted"]), ["cx2", "r1"])

    def test_a_later_ok_of_the_authors_family_cannot_lift(self):
        # B cx2 #254300 : l'exclusion de la famille de l'auteur vaut avant la
        # levée ; sinon cet `ok` écarte le B et un autre quorum clôt.
        with self.assertRaises(work.WorkError) as caught:
            self.guard(
                [("cx1", "blocked", T), ("cx2", "ok", T + 10, LATER),
                 ("r1", "ok", T + 11), ("cl1", "ok", T + 12)],
                retired={"cx1"}, author_family="codex", required=2,
                resolutions=self.resolution(),
                evidence={"sha": CORRECTION, "in_head": False, "at": T},
                ancestors={(SHA, LATER), (CORRECTION, LATER)})
        self.assertIn("bloquant", str(caught.exception))

    def test_a_later_ok_from_the_author_cannot_lift(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard(
                [("r1", "blocked", T), ("a1", "ok", T + 10, LATER),
                 ("cx2", "ok", T + 11), ("cl1", "ok", T + 12)],
                retired={"r1"}, author_family="deepseek", required=2,
                resolutions=self.resolution(),
                evidence={"sha": CORRECTION, "in_head": False, "at": T},
                ancestors={(SHA, LATER), (CORRECTION, LATER)})
        self.assertIn("bloquant", str(caught.exception))

    # -- ce qui ne lève pas ----------------------------------------------

    def test_an_active_reviewer_keeps_the_block(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10)],
                       resolutions=self.resolution())
        self.assertIn("bloquant", str(caught.exception))

    def test_another_family_does_not_replace_the_retired_reviewer(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cl1", "ok", T + 10)],
                       retired={"cx1"}, resolutions=self.resolution())
        self.assertIn("bloquant", str(caught.exception))

    def test_a_confirmed_finding_without_a_correction_still_blocks(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10)],
                       retired={"cx1"},
                       resolutions=self.resolution(
                           basis="evidence", correction_sha=None))
        self.assertIn("bloquant", str(caught.exception))

    def test_an_undecided_finding_still_blocks(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10)],
                       retired={"cx1"},
                       resolutions=self.resolution(
                           state="undecided", basis="insufficient",
                           correction_sha=None))
        self.assertIn("bloquant", str(caught.exception))

    def test_a_replacement_ok_before_the_block_does_not_lift(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T + 10), ("cx2", "ok", T + 5)],
                       retired={"cx1"}, resolutions=self.resolution())
        self.assertIn("bloquant", str(caught.exception))

    def test_a_replacement_ok_before_the_mission_does_not_lift(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T + 10), ("cx2", "ok", T - 5)],
                       retired={"cx1"}, families=("codex",),
                       created_ts=T, resolutions=self.resolution())
        self.assertIn("bloquant", str(caught.exception))

    def test_a_resolution_for_another_witness_does_not_lift(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10)],
                       retired={"cx1"},
                       resolutions=self.resolution(witness=OTHER))
        self.assertIn("bloquant", str(caught.exception))

    def test_a_non_independent_resolution_does_not_lift(self):
        with self.assertRaises(work.WorkError) as caught:
            self.guard([("cx1", "blocked", T), ("cx2", "ok", T + 10)],
                       retired={"cx1"},
                       resolutions=self.resolution(independent=False))
        self.assertIn("bloquant", str(caught.exception))


class CorrectionEvidenceTest(unittest.TestCase):
    """#54106 : la preuve du correctif est structurelle, jamais `%ct`."""

    def evidence(self, *, full=CORRECTION, ancestors=(), rows=(),
                 wanted=CORRECTION, repo="/repo"):
        db = mock.Mock()
        db.query.return_value = list(rows)

        def ancestor(_repo, left, right):
            return (left, right) in ancestors

        with mock.patch.object(plan_git, "_commit", return_value=full), \
                mock.patch.object(review_lot, "_git_ancestor",
                                  side_effect=ancestor):
            return review_lot._correction_evidence(
                db, {"correction_sha": wanted}, SHA, repo), db

    def test_a_correction_in_the_reviewed_head_needs_no_date(self):
        out, db = self.evidence(ancestors={(CORRECTION, SHA)})
        self.assertTrue(out["in_head"])
        self.assertEqual(out["at"], 0.0)
        db.query.assert_not_called()

    def test_a_correction_merged_after_is_floored_by_the_merged_jalon(self):
        out, _ = self.evidence(ancestors={(SHA, CORRECTION)},
                               rows=[{"at_ts": T}])
        self.assertFalse(out["in_head"])
        self.assertEqual(out["at"], T)

    def test_a_merged_correction_without_a_merged_jalon_proves_nothing(self):
        out, _ = self.evidence(ancestors={(SHA, CORRECTION)}, rows=[])
        self.assertEqual(out, {})

    def test_an_unrelated_commit_proves_nothing(self):
        out, _ = self.evidence()
        self.assertEqual(out, {})

    def test_an_unresolvable_commit_proves_nothing(self):
        out, _ = self.evidence(full=None)
        self.assertEqual(out, {})

    def test_a_correction_needs_a_repository(self):
        out, _ = self.evidence(repo="")
        self.assertEqual(out, {})

    def test_a_short_sha_is_resolved_before_the_proof(self):
        out, _ = self.evidence(wanted=CORRECTION[:12],
                               ancestors={(CORRECTION, SHA)})
        self.assertEqual(out["sha"], CORRECTION)


class GuardFindingPgTest(PgTestCase):
    """Le chemin réel : jalon B, journal 0564, registre retiré, verdict."""

    def test_a_confirmed_correction_of_a_retired_reviewer_is_lifted(self):
        for name, harness in (("author", "deepseek"), ("b1", "codex"),
                              ("cx2", "codex")):
            registry.upsert(self.db, name, harness=harness,
                            host=self.cfg.host, status="idle")
        source = int(work.add(self.db, title="lot source", app="ameesh")["id"])
        self.db.execute("UPDATE work_items SET assignee = 'author' WHERE id = %s",
                        (source,))
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, 'merged', %s, 'ameesh')",
            (source, review_lot.requirement_mark(
                source, required=1, merged_sha=SHA, author="author",
                author_family="deepseek")))
        review = int(work.add(
            self.db, title="relecture après fusion", app="ameesh",
            issue_ref=review_lot.ref_of(source))["id"])
        milestone = int(self.db.query(
            "INSERT INTO work_item_milestones"
            " (work_item_id, kind, sha, actor, verdict, note)"
            " VALUES (%s, 'verdict', %s, 'b1', 'blocked', 'un B')"
            " RETURNING id", (source, SHA))[0]["id"])
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, 'b1', 'session', 'turn', 'codex', %s)",
            ("milestone:%d" % milestone, SHA, source))
        self.db.execute(
            "UPDATE agent_registry SET retired_at = now() WHERE name = 'b1'")
        review_finding.resolve(
            self.db, source, milestone, state="confirmed", basis="correction",
            correction_sha=CORRECTION, adjudicator="human:owner",
            note="correctif livré")
        self.db.execute(
            "INSERT INTO work_item_milestones"
            " (work_item_id, kind, at, sha, actor, verdict)"
            " VALUES (%s, 'verdict', now() + interval '2 seconds', %s,"
            "         'cx2', 'ok')", (source, SHA))
        with mock.patch.object(
                review_lot, "_correction_evidence",
                return_value={"sha": CORRECTION, "in_head": True, "at": 0.0}), \
                mock.patch.object(review_lot, "compiled_families",
                                  return_value=("claude", "codex", "deepseek")):
            out = review_lot.guard_delivery(self.db, work.get(self.db, review))
        self.assertEqual(out["accepted"], ["cx2"])


if __name__ == "__main__":
    unittest.main()
