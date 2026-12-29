# SPDX-License-Identifier: AGPL-3.0-only
"""#11411 — programme ouvert en une fois, holds typés, levée et bilan."""
import contextlib
from types import SimpleNamespace
from unittest import mock
import unittest

from ameesh import decisions, planned_waits, programme, programme_holds, work

NOW = 1_800_000_000
CFG = SimpleNamespace(project_planning={"acme": {"programme": True}})
OFF = SimpleNamespace(project_planning={})
LOT = {"id": 42, "app": "acme", "state": "build",
       "unique_ref": "programme/1:acme:t1:paiement"}

#: formulations réelles des holds de vague (programme Nexlink, 14 → 29/12)
REAL_WAVE_HOLDS = (
    "hold: attente owner : périmètre vague B/C (décision #255566 a limite à A1–A9) ; "
    "reprise après livraison d'A8 #10497 et décision owner de périmètre",
    "hold: fenêtre : vague B white-label, hors périmètre de #255566 a (A1-A9 "
    "seulement) ; reprise après livraison des lots A et décision owner sur le périmètre",
    "hold: vague C non ouverte, en attente de la décision owner #260041 (ouverture de "
    "C1–C6). #258709 a n'ouvre que la vague B.",
    "hold: attente owner : #259183 b — accepté, mais après la vague B",
    "hold: reprise de la vague B en attente de la livraison A1–A9 et de la décision "
    "owner de périmètre, selon le hold de l’orchestrateur du 2026-12-15 11:0",
    "hold: #10529 reste validé en file pour develop et dépend de #10137 ; travail local "
    "954c40452 propre, publication après fusion de la base.",
    "hold: empilé sur A4 #10493 (non fusionné) ; regel et numéro de migration contigu "
    "après la fusion d'A4",
    "hold: tranche suivante après fusion de la précédente",
    "hold: après le lot #10494",
    "hold: after lot 10494 merges",
)


class FormulationTest(unittest.TestCase):
    def test_real_wave_holds_are_recognised(self):
        for text in REAL_WAVE_HOLDS:
            with self.subTest(text=text):
                self.assertIsNotNone(programme_holds.wave_of(text))
                self.assertIsNone(programme_holds.cause_of(text))

    def test_typed_causes(self):
        for text, kind in (("hold: décision #261018 a signée, attente du découpage", "decision"),
                           ("hold: décision owner #259183 en attente", "decision"),
                           ("hold: decision #12", "decision"),
                           ("hold: dépense #77 (GPU)", "depense"),
                           ("hold: depense #77", "depense")):
            with self.subTest(text=text):
                self.assertEqual(programme_holds.cause_of(text)["kind"], kind)
        self.assertIsNone(programme_holds.cause_of("hold: attente de #261018"))
        self.assertIsNone(programme_holds.cause_of("hold: décision attendue"))

    def test_ordinary_waits_are_not_waves(self):
        for text in ("hold: attente des verdicts de codex3 sur la tête gelée 237d7f54a377",
                     "hold: gel de f768bd840149 en cours de contrôles statiques",
                     "hold: le gel reste sans réponse après 45 secondes",
                     "hold: attente des verdicts sur le gel e3f65baabd1e (rebase après "
                     "#10505, demandés à 18:34Z)"):
            with self.subTest(text=text):
                self.assertIsNone(programme_holds.wave_of(text))

    def test_classify(self):
        self.assertEqual(programme_holds.classify("hold: STOP incident"), "stop")
        self.assertEqual(programme_holds.classify(REAL_WAVE_HOLDS[0]), "wave")
        self.assertEqual(programme_holds.classify("hold: dépense #3"), "depense")
        self.assertEqual(programme_holds.classify("hold: attente avis"), "other")


class CheckHoldTest(unittest.TestCase):
    def check(self, text, *, cfg=CFG, item=LOT, pilot=True, decision=None):
        decision = {"id": 9, "state": "pending"} if decision is None else decision
        with mock.patch.object(work, "get", return_value=item), \
                mock.patch.object(decisions, "get",
                                  return_value=decision or None), \
                mock.patch.object(programme, "coverage",
                                  return_value={"covered": False}):
            return programme_holds.check_hold(cfg, object(), 42, text, pilot=pilot,
                                              now=NOW)

    def test_real_wave_holds_are_refused_with_the_gesture(self):
        for text in REAL_WAVE_HOLDS:
            for pilot in (True, False):
                with self.subTest(text=text, pilot=pilot), \
                        self.assertRaisesRegex(work.WorkError, "dependenc.*twin lot"):
                    self.check(text, pilot=pilot)

    def test_typed_cause_does_not_cover_a_wave(self):
        for text in ("hold: décision #9 — après le lot 123",
                     "hold: décision #9 de périmètre vague B",
                     "hold: dépense #9 ; tranche suivante ensuite"):
            for pilot in (True, False):
                with self.subTest(text=text, pilot=pilot), \
                        self.assertRaisesRegex(work.WorkError, "even after a typed cause"):
                    self.check(text, pilot=pilot)

    def test_pilot_hold_needs_a_typed_cause(self):
        with self.assertRaisesRegex(work.WorkError, "typed cause"):
            self.check("hold: attente owner : périmètre")
        self.assertIsNone(self.check("hold: décision #9 sur le périmètre"))
        self.assertIsNone(self.check("hold: dépense #9"))
        self.assertIsNone(self.check("hold: STOP incident prod"))

    def test_assignee_wake_hold_stays_allowed(self):
        self.assertIsNone(self.check("hold: attente des verdicts sur 36aa6587ec40",
                                     pilot=False))

    def test_cited_decision_must_be_pending(self):
        with self.assertRaisesRegex(work.WorkError, "answered"):
            self.check("hold: décision #9", decision={"id": 9, "state": "answered"})
        with self.assertRaisesRegex(work.WorkError, "not found"):
            self.check("hold: décision #9", decision={})

    def test_project_without_setting_is_unchanged(self):
        for text in REAL_WAVE_HOLDS + ("hold: attente owner",):
            with self.subTest(text=text):
                self.assertIsNone(self.check(text, cfg=OFF))
                self.assertIsNone(self.check(text, cfg=SimpleNamespace()))

    def test_lot_outside_the_programme_is_unchanged(self):
        other = dict(LOT, unique_ref=None)
        self.assertIsNone(self.check(REAL_WAVE_HOLDS[0], item=other))

    def test_covered_lot_is_a_programme_lot(self):
        other = dict(LOT, unique_ref=None)
        with mock.patch.object(work, "get", return_value=other), \
                mock.patch.object(programme, "coverage", return_value={"covered": True}), \
                self.assertRaises(work.WorkError):
            programme_holds.check_hold(CFG, object(), 42, REAL_WAVE_HOLDS[0],
                                       pilot=True, now=NOW)

    def test_write_path_calls_the_guard(self):
        with mock.patch.object(work, "claims_pilot", return_value=False), \
                mock.patch.object(programme_holds, "check_hold",
                                  side_effect=work.WorkError("refused")) as guard, \
                self.assertRaisesRegex(work.WorkError, "refused"):
            work.check_wait_note(CFG, object(), "dev", REAL_WAVE_HOLDS[0], item_id=42)
        guard.assert_called_once()


def event(ident, note, actor, *, state="build", ts=0.0):
    return {"id": ident, "work_item_id": 42, "state": state, "note": note,
            "actor": actor, "created_ts": NOW + ts}


def pilots(who):
    return who in ("pilote", "human:owner")


class SystemLiftTest(unittest.TestCase):
    def active(self, events):
        with mock.patch.object(planned_waits, "lift_authority",
                               return_value=pilots):
            return planned_waits.active_holds(object(), events).get(42) or {}

    def test_system_lift_removes_only_holds_citing_the_decision(self):
        events = [event(1, "hold: décision #9 périmètre", "pilote"),
                  event(2, "hold: dépense #10 GPU", "dev", ts=1),
                  event(3, programme_holds.lift_text(9, "answered"), work.SYSTEM_SENDER,
                        ts=2)]
        self.assertEqual(sorted(self.active(events)), ["dev"])
        self.assertEqual(sorted(self.active(events[:2])), ["dev", "pilote"])

    def test_forged_lift_by_another_actor_keeps_its_old_meaning(self):
        events = [event(1, "hold: décision #9", "pilote"),
                  event(2, "unhold: décision #9 answered", "dev", ts=1)]
        self.assertEqual(sorted(self.active(events)), ["pilote"])


class FakeTx:
    def __init__(self, store):
        self.store = store

    def transaction(self):
        return contextlib.nullcontext(self)


class LiftAnsweredTest(unittest.TestCase):
    """Levée automatique sur une décision simulée."""

    def run_lift(self, decision_state, *, holds=None, ids=None):
        hold_events = holds or [event(1, "hold: décision #9 périmètre", "pilote")]
        written = []
        work_port = SimpleNamespace(
            events_noted=lambda prefix, since: [e for e in hold_events
                                                if e["note"].startswith(prefix)
                                                and e["created_ts"] >= since],
            lock=lambda lot: {"id": lot, "state": "build"},
            note=lambda lot, state, text, actor: written.append((lot, state, text, actor)))
        store = SimpleNamespace(work=work_port, progress=SimpleNamespace(
            lot_hold_events=lambda ids_, patterns: hold_events + [
                event(100 + i, w[2], w[3], ts=10 + i) for i, w in enumerate(written)]))
        db = FakeTx(store)
        with mock.patch("ameesh.storage.of", return_value=store), \
                mock.patch("ameesh.storage.is_remote", return_value=False), \
                mock.patch.object(decisions, "get",
                                  return_value={"id": 9, "state": decision_state}), \
                mock.patch.object(planned_waits, "lift_authority", return_value=pilots):
            out = programme_holds.lift_answered(CFG, db, decisions_ids=ids, now=NOW)
            remaining = planned_waits.active_holds(db, store.progress.lot_hold_events(
                [42], ())).get(42) or {}
        return out, written, remaining

    def test_answer_lifts_the_hold(self):
        out, written, remaining = self.run_lift("answered", ids=[9])
        self.assertEqual(out, [{"lot": 42, "decision": 9, "state": "answered"}])
        self.assertEqual(written[0][3], work.SYSTEM_SENDER)
        self.assertTrue(written[0][2].startswith("unhold: décision #9 answered"))
        self.assertEqual(remaining, {})

    def test_pending_decision_keeps_the_hold(self):
        out, written, remaining = self.run_lift("pending")
        self.assertEqual((out, written), ([], []))
        self.assertEqual(sorted(remaining), ["pilote"])

    def test_second_pass_writes_nothing(self):
        holds = [event(1, "hold: décision #9", "pilote"),
                 event(2, programme_holds.lift_text(9, "answered"), work.SYSTEM_SENDER,
                       ts=1)]
        out, written, _ = self.run_lift("answered", holds=holds)
        self.assertEqual((out, written), ([], []))

    def test_old_hold_is_lifted_when_its_decision_is_answered(self):
        old = [event(1, "hold: décision #9 périmètre", "pilote", ts=-40 * 86400)]
        out, written, remaining = self.run_lift("answered", holds=old, ids=[9])
        self.assertEqual(out, [{"lot": 42, "decision": 9, "state": "answered"}])
        self.assertEqual(written[0][3], work.SYSTEM_SENDER)
        self.assertEqual(remaining, {})

    def test_old_hold_is_lifted_when_sweep_scans_without_decision_ids(self):
        old = [event(1, "hold: décision #9 périmètre", "pilote", ts=-40 * 86400)]
        out, written, remaining = self.run_lift("answered", holds=old)
        self.assertEqual(out, [{"lot": 42, "decision": 9, "state": "answered"}])
        self.assertEqual(written[0][3], work.SYSTEM_SENDER)
        self.assertEqual(remaining, {})

    def test_answer_hook_never_fails_the_answer(self):
        with mock.patch.object(programme_holds, "lift_answered",
                               side_effect=RuntimeError("down")):
            warning = decisions._lift_typed_holds(CFG, object(), {"id": 9}, "")
        self.assertIn("next sweep", warning)

    def test_sweep_is_throttled(self):
        programme_holds._last_sweep[0] = 0.0
        with mock.patch.object(programme_holds, "lift_answered",
                               return_value=[]) as lift:
            programme_holds.sweep(CFG, object(), now=NOW)
            programme_holds.sweep(CFG, object(), now=NOW + 60)
        self.assertEqual(lift.call_count, 1)


class ReportTest(unittest.TestCase):
    def test_intervals_and_causes(self):
        events = [event(1, "hold: vague B après A1-A9", "pilote"),
                  event(2, "unhold: vague ouverte", "pilote", ts=3600 * 10),
                  event(3, "hold: décision #9", "pilote", ts=3600 * 11),
                  event(4, programme_holds.lift_text(9, "answered"), work.SYSTEM_SENDER,
                        ts=3600 * 13),
                  event(5, "hold: attente avis", "dev", ts=3600 * 14),
                  event(6, "", "dev", state="qa", ts=3600 * 15)]
        spans = programme_holds.hold_intervals(events, allowed=pilots, now=NOW + 3600 * 20)
        hours = {programme_holds.classify(s["note"]): (s["until"] - s["since"]) / 3600
                 for s in spans}
        self.assertEqual(hours, {"wave": 10.0, "decision": 2.0, "other": 1.0})

    def test_automatic_transition_keeps_a_pilot_hold(self):
        events = [event(1, "hold: décision #9", "pilote"),
                  event(2, "", "ameesh", state="qa", ts=3600)]
        spans = programme_holds.hold_intervals(events, allowed=pilots, now=NOW + 7200)
        self.assertEqual([(s["until"] - s["since"]) / 3600 for s in spans], [2.0])


class DependsTest(unittest.TestCase):
    def test_depends_are_features_of_the_programme(self):
        self.assertEqual(programme_holds.parse_depends(["b=a", "c=a,b"], ["a", "b", "c"]),
                         {"b": ["a"], "c": ["a", "b"]})
        for value in (["b"], ["b=z"], ["a=a"], ["=a"]):
            with self.subTest(value=value), self.assertRaises(work.WorkError):
                programme_holds.parse_depends(value, ["a", "b"])


class OpenProgrammeTest(unittest.TestCase):
    """Une commande, tous les lots ; un second passage ne crée rien."""

    def setUp(self):
        self.lots = {}          # unique_ref -> lot
        self.subjects = {}
        self.attached = {}
        self.links, self.deps = set(), set()

        def add(db, **kw):
            ref = kw["unique_ref"]
            if ref in self.lots:
                return dict(self.lots[ref], existing=True)
            lot = {"id": 500 + len(self.lots), "title": kw["title"], "unique_ref": ref}
            self.lots[ref] = lot
            return dict(lot)

        def subject_add(db, slug, title, *, project, actor):
            self.subjects[slug] = {"id": len(self.subjects) + 1, "slug": slug,
                                   "title": title, "project": project}
            return self.subjects[slug], True

        def attach(db, lot, slug, *, actor):
            self.attached.setdefault(self.subjects[slug]["id"], set()).add(lot)

        def link(db, a, b, kind, *, actor):
            new = (a, b, kind) not in self.links
            self.links.add((a, b, kind))
            return new

        def dep(db, a, b, *, actor):
            new = (a, b) not in self.deps
            self.deps.add((a, b))
            return new

        store = SimpleNamespace(work=SimpleNamespace(
            subject_items=lambda subject_id: [{"id": i} for i in
                                              self.attached.get(subject_id, ())]))
        sign = {"decision": 9001, "programme": "t1", "features": ["paiement", "profil"],
                "option": "a", "until": NOW + 3600}
        self.patches = [
            mock.patch.object(decisions, "get",
                              return_value={"id": 9001, "project": "acme", "lot": "77"}),
            mock.patch.object(programme, "signatures", return_value=[sign]),
            mock.patch.object(work, "get", return_value={"id": 77}),
            mock.patch.object(work, "add", side_effect=add),
            mock.patch("ameesh.work_subjects.find",
                       side_effect=lambda db, slug, project: self.subjects.get(slug)),
            mock.patch("ameesh.work_subjects.add", side_effect=subject_add),
            mock.patch("ameesh.work_subjects.attach", side_effect=attach),
            mock.patch("ameesh.work_dependencies.add_link", side_effect=link),
            mock.patch("ameesh.work_dependencies.add", side_effect=dep),
            mock.patch("ameesh.storage.of", return_value=store),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def open(self, cfg=CFG):
        return programme_holds.open_programme(cfg, object(), 9001,
                                              depends=["profil=paiement"],
                                              actor="pilote", now=NOW)

    def test_one_command_opens_every_feature_with_links_and_no_hold(self):
        out = self.open()
        self.assertEqual([e["feature"] for e in out["lots"]], ["paiement", "profil"])
        self.assertTrue(all(e["created"] for e in out["lots"]))
        paiement, profil = (e["lot"] for e in out["lots"])
        self.assertEqual(self.links, {(paiement, 77, "part_of"), (profil, 77, "part_of")})
        self.assertEqual(self.deps, {(profil, paiement)})
        self.assertEqual(sorted(self.lots),
                         ["programme/1:acme:t1:paiement", "programme/1:acme:t1:profil"])

    def test_second_pass_creates_no_duplicate(self):
        first = self.open()
        second = self.open()
        self.assertEqual([e["lot"] for e in first["lots"]],
                         [e["lot"] for e in second["lots"]])
        self.assertFalse(any(e["created"] for e in second["lots"]))
        self.assertEqual(len(self.lots), 2)
        self.assertEqual(len(self.links), 2)
        self.assertEqual(len(self.deps), 1)

    def test_project_without_setting_is_refused(self):
        with self.assertRaisesRegex(work.WorkError, "does not enable"):
            self.open(cfg=OFF)
        self.assertEqual(self.lots, {})

    def test_unsigned_programme_is_refused(self):
        with mock.patch.object(programme, "signatures", return_value=[]), \
                self.assertRaisesRegex(work.WorkError, "not a valid signed"):
            self.open()


if __name__ == "__main__":
    unittest.main()
