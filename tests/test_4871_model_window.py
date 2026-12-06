# SPDX-License-Identifier: AGPL-3.0-only
"""CTX-03 (#4871) : fenêtre du modèle effectif et suivi du compactage natif.

Témoins du découpage #4865 (contrat ``ameesh-context/1`` §7.3) : ``modelUsage``
avec auxiliaire en premier, alias, bascule de modèle, ``post_tokens`` absent,
fenêtre ``null``. Depuis #9920 (CTX-03), le chemin de décision legacy lit la
**même** fenêtre que le profil — celle du modèle principal effectif — et une
inconnue reste ``null`` (jamais ``0``, une fenêtre auxiliaire ou celle d'un
modèle précédent).
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from ameesh import context_profile, resident, resident_runner

from tests.test_l75_resident import DriverCase, acp_doc, codex_doc

AUX = {"contextWindow": 200_000}
MAIN = {"contextWindow": 1_000_000}


class ModelUsageTest(unittest.TestCase):
    def test_auxiliary_first_never_gives_the_window(self):
        observed = context_profile.from_model_usage(
            {"claude-haiku-4-5": AUX, "claude-opus-5-5": MAIN},
            announced="claude-opus-5-5")
        self.assertEqual(observed.model_effective, "claude-opus-5-5")
        self.assertEqual(observed.model_quality, "measured")
        self.assertEqual(observed.window_tokens, 1_000_000)
        self.assertEqual(observed.window_quality, "measured")
        self.assertEqual(observed.window_source,
                         context_profile.SOURCE_MODEL_USAGE)
        self.assertEqual(observed.auxiliary_models, ("claude-haiku-4-5",))

    def test_no_announced_model_keeps_the_profile_unknown(self):
        # Une entrée unique peut être un auxiliaire : sans annonce du modèle
        # principal, le contrat interdit de la prendre pour le fil principal.
        observed = context_profile.from_model_usage(
            {"claude-haiku-4-5": AUX}, announced=None)
        self.assertIsNone(observed.model_effective)
        self.assertIsNone(observed.window_tokens)
        self.assertIn(context_profile.REASON_MODEL_UNKNOWN, observed.reasons)

        # Deux entrées sans annonce : le principal est ambigu, pas deviné.
        ambiguous = context_profile.from_model_usage(
            {"claude-haiku-4-5": AUX, "claude-opus-5-5": MAIN})
        self.assertIsNone(ambiguous.model_effective)
        self.assertIsNone(ambiguous.window_tokens)
        self.assertIn(context_profile.REASON_MODEL_AMBIGUOUS, ambiguous.reasons)

    def test_alias_is_resolved_only_by_a_versioned_table(self):
        table = context_profile.AliasTable(
            version=1, entries={"opus": ("claude-opus-5-5",)})
        observed = context_profile.from_model_usage(
            {"claude-haiku-4-5": AUX, "claude-opus-5-5": MAIN},
            announced="opus", aliases=table)
        self.assertEqual(observed.model_effective, "claude-opus-5-5")
        self.assertEqual(observed.model_quality, "derived")
        self.assertEqual(observed.window_tokens, 1_000_000)

    def test_unknown_or_ambiguous_alias_stays_null(self):
        usage = {"claude-opus-5-5": MAIN}
        unknown = context_profile.from_model_usage(usage, announced="opus")
        self.assertIsNone(unknown.model_effective)
        self.assertIsNone(unknown.window_tokens)
        self.assertIn(context_profile.REASON_ALIAS_UNKNOWN, unknown.reasons)

        ambiguous = context_profile.from_model_usage(
            {"a": MAIN, "b": MAIN}, announced="opus",
            aliases=context_profile.AliasTable(
                version=1, entries={"opus": ("a", "b")}))
        self.assertIsNone(ambiguous.model_effective)
        self.assertIsNone(ambiguous.window_tokens)
        self.assertIn(context_profile.REASON_ALIAS_AMBIGUOUS, ambiguous.reasons)

    def test_a_missing_window_is_null_never_zero(self):
        for entry in ({}, {"contextWindow": 0}, {"contextWindow": None},
                      {"contextWindow": "1000000"}):
            observed = context_profile.from_model_usage(
                {"m": entry}, announced="m")
            self.assertIsNone(observed.window_tokens, entry)
            self.assertEqual(observed.window_quality, "unknown", entry)
            self.assertIn(context_profile.REASON_WINDOW_UNKNOWN,
                          observed.reasons, entry)

    def test_announced_model_without_model_usage_keeps_the_window_unknown(self):
        observed = context_profile.from_model_usage(None, announced="m")
        self.assertEqual(observed.model_effective, "m")
        self.assertIsNone(observed.window_tokens)
        self.assertEqual(observed.window_quality, "unknown")


class AdvanceTest(unittest.TestCase):
    def test_same_model_without_metadata_keeps_the_measured_window(self):
        first = context_profile.from_model_usage(
            {"m": MAIN}, announced="m")
        profile = context_profile.advance(None, first)
        again = context_profile.from_model_usage(None, announced="m")
        profile = context_profile.advance(profile, again)
        self.assertEqual(profile.model_effective, "m")
        self.assertEqual(profile.window_tokens, 1_000_000)

    def test_model_switch_invalidates_the_previous_window(self):
        profile = context_profile.advance(
            None, context_profile.from_model_usage({"m": MAIN}, announced="m"))
        switched = context_profile.from_model_usage(None, announced="other")
        profile = context_profile.advance(profile, switched)
        self.assertEqual(profile.model_effective, "other")
        self.assertIsNone(profile.window_tokens)   # never the old model's
        self.assertEqual(profile.window_quality, "unknown")

    def test_new_model_with_a_new_window_uses_the_new_one(self):
        profile = context_profile.advance(
            None, context_profile.from_model_usage({"m": MAIN}, announced="m"))
        switched = context_profile.from_model_usage(
            {"other": {"contextWindow": 400_000}}, announced="other")
        profile = context_profile.advance(profile, switched)
        self.assertEqual(profile.model_effective, "other")
        self.assertEqual(profile.window_tokens, 400_000)


class CompactionTest(unittest.TestCase):
    def test_post_absent_keeps_the_before_and_marks_partial(self):
        got = context_profile.compaction(
            {"compact_metadata": {"trigger": "manual", "pre_tokens": 150_000}})
        self.assertEqual(got.pre_tokens, 150_000)
        self.assertIsNone(got.post_tokens)
        self.assertEqual(got.quality, "partial")
        self.assertEqual(got.context_tokens, 150_000)
        self.assertEqual(got.trigger, "manual")
        self.assertIn(context_profile.REASON_POST_UNKNOWN, got.reasons)

    def test_complete_compaction_is_measured(self):
        got = context_profile.compaction(
            {"compact_metadata": {"pre_tokens": 150_000, "post_tokens": 30_000}})
        self.assertEqual((got.pre_tokens, got.post_tokens), (150_000, 30_000))
        self.assertEqual(got.quality, "measured")
        self.assertEqual(got.context_tokens, 30_000)
        self.assertEqual(got.reasons, ())

    def test_empty_boundary_is_unknown(self):
        got = context_profile.compaction({})
        self.assertIsNone(got.pre_tokens)
        self.assertIsNone(got.post_tokens)
        self.assertIsNone(got.context_tokens)
        self.assertEqual(got.quality, "unknown")

    def test_root_tokens_are_read_too(self):
        got = context_profile.compaction({"preTokens": 12, "postTokens": 3})
        self.assertEqual((got.pre_tokens, got.post_tokens), (12, 3))


class ResidentObservationTest(DriverCase):
    """Le profil observé et la fenêtre de la décision legacy, même preuve."""

    def test_auxiliary_first_is_observed_and_the_legacy_window_is_the_main_one(self):
        usage = json.dumps({"fake-aux": {"contextWindow": 200_000},
                            "fake-model": {"contextWindow": 1_000_000}})
        driver = self.driver(env={"FAKE_CLAUDE_MODEL_USAGE": usage})
        driver.start()
        result = self.wait(driver.send("hello", input_id="in-1"))
        self.assertEqual(result.profile["model_effective"], "fake-model")
        self.assertEqual(result.profile["window_tokens"], 1_000_000)
        self.assertEqual(result.profile["auxiliary_models"], ["fake-aux"])
        self.assertEqual(result.profile["window_source"],
                         context_profile.SOURCE_MODEL_USAGE)
        # #9920 : la décision résidente (L81, `rp.maintenance_due`) lit la
        # fenêtre du principal, pas celle du premier `modelUsage` (R1).
        self.assertEqual(result.usage["context_window"], 1_000_000)

    def test_codex_window_is_tied_to_the_announced_model(self):
        driver = self.driver(codex_doc(), model="gpt-x")
        driver.start()
        result = self.wait(driver.send("hello", input_id="in-1"))
        self.assertEqual(result.profile["model_effective"], "gpt-x")
        self.assertEqual(result.profile["window_tokens"], 258_400)
        self.assertEqual(result.profile["window_source"],
                         context_profile.SOURCE_CODEX)

    def test_acp_window_is_tied_to_the_announced_model(self):
        driver = self.driver(acp_doc(), model="modele-1")
        driver.start()
        result = self.wait(driver.send("hello", input_id="in-1"))
        self.assertEqual(result.profile["model_effective"], "modele-1")
        self.assertEqual(result.profile["window_tokens"], 200_000)
        self.assertEqual(result.profile["window_source"],
                         context_profile.SOURCE_ACP)

    def test_auxiliary_cannot_make_the_resident_decision_compact(self):
        """R1 de bout en bout : à 180 k de contexte, l'auxiliaire à 200 k
        déclencherait une compaction ; la fenêtre du principal (1 M) non."""
        usage = json.dumps({"fake-aux": {"contextWindow": 200_000},
                            "fake-model": {"contextWindow": 1_000_000}})
        driver = self.driver(env={"FAKE_CLAUDE_CONTEXT": "180000",
                                  "FAKE_CLAUDE_MODEL_USAGE": usage})
        driver.start()
        result = self.wait(driver.send("hello", input_id="in-1"))
        rp = resident_runner.ResidentProcess(mock.Mock(), key=(), life_id="l")
        rp.record_turn(result)
        self.assertEqual((rp.context_window, rp.profile_window),
                         (1_000_000, 1_000_000))
        self.assertEqual(rp.maintenance_due(), "")

    def test_resident_discards_old_window_when_new_profile_is_unknown(self):
        rp = resident_runner.ResidentProcess(mock.Mock(), key=(), life_id="l")
        rp.record_turn(resident.TurnResult(status=resident.COMPLETED,
                       usage={"context_tokens": 180_000, "context_window": 200_000}))
        self.assertEqual(rp.maintenance_due(), resident_runner.COMPACT)
        # Ce que le driver publie après une bascule : la clé NULL, pas absente.
        rp.record_turn(resident.TurnResult(status=resident.COMPLETED,
                       usage={"context_tokens": 180_000, "context_window": None},
                       profile={"window_tokens": None}))
        self.assertIsNone(rp.context_window)
        self.assertEqual(rp.maintenance_due(), "")

    def test_a_turn_without_a_known_window_publishes_an_explicit_null(self):
        """Le résident distingue « fenêtre invalidée » (clé NULL) de « tour
        sans usage » (clé absente) : le driver publie toujours la clé."""
        driver = self.driver()
        turn = resident.Turn("in-1")
        driver._turn = turn
        driver._finish(resident.COMPLETED)
        self.assertIn("context_window", turn.result.usage)
        self.assertIsNone(turn.result.usage["context_window"])

    def test_a_model_switch_invalidates_the_window_between_results(self):
        driver = self.driver()
        driver._announced_model = "modele-a"
        driver._on_result({"modelUsage": {"modele-a": MAIN}})
        self.assertEqual(driver._window, 1_000_000)
        self.assertEqual(driver._profile.window_tokens, 1_000_000)
        # Le harnais annonce un autre modèle : la preuve runtime de l'ancien
        # ne survit pas (contrat §3.3), même avant le prochain `result`.
        driver._emit({"type": "system", "subtype": "init"}, {"model": "modele-b"})
        self.assertIsNone(driver._window)
        self.assertIsNone(driver._profile)
        driver._on_result({"modelUsage": {"modele-a": MAIN}})
        self.assertIsNone(driver._window)       # jamais la fenêtre de A
        self.assertIn(context_profile.REASON_ALIAS_UNKNOWN,
                      driver._profile.reasons)
        driver._on_result({"modelUsage": {"modele-b": {"contextWindow": 400_000}}})
        self.assertEqual(driver._window, 400_000)
        self.assertEqual(driver._profile.model_effective, "modele-b")

    def test_no_announced_model_never_takes_a_model_usage_window(self):
        driver = self.driver()
        driver._on_result({"modelUsage": {"aux": AUX, "main": MAIN}})
        self.assertIsNone(driver._window)
        self.assertIn(context_profile.REASON_MODEL_AMBIGUOUS,
                      driver._profile.reasons)
        driver._profile = None
        driver._on_result({"modelUsage": {"aux": AUX}})
        self.assertIsNone(driver._window)
        self.assertIn(context_profile.REASON_MODEL_UNKNOWN,
                      driver._profile.reasons)

    def test_an_announced_model_absent_from_model_usage_gives_no_window(self):
        driver = self.driver()
        driver._announced_model = "main"
        driver._on_result({"modelUsage": {"aux": AUX}})
        self.assertIsNone(driver._window)
        self.assertIn(context_profile.REASON_ALIAS_UNKNOWN,
                      driver._profile.reasons)
        self.assertIn("aux", driver._profile.auxiliary_models)

    def test_a_replayed_compaction_boundary_stays_one_compaction(self):
        driver = self.driver()
        boundary = {"type": "system", "subtype": "compact_boundary",
                    "compact_metadata": {"pre_tokens": 150_000,
                                         "post_tokens": 30_000}}
        driver._on_compact(boundary)
        driver._on_compact(boundary)
        self.assertEqual(driver._compact["count"], 1)
        self.assertEqual((driver._compact["pre"], driver._compact["post"]),
                         (150_000, 30_000))

    def test_compaction_without_post_is_partial(self):
        driver = self.driver(env={"FAKE_CLAUDE_CONTEXT": "150000",
                                  "FAKE_CLAUDE_WINDOW": "1000000",
                                  "FAKE_COMPACT_NO_POST": "1"})
        driver.start()
        result = self.wait(driver.send("/compact", input_id="in-1"))
        self.assertEqual(result.compact["pre"], 150_000)
        self.assertIsNone(result.compact["post"])
        self.assertEqual(result.compact["quality"], "partial")
        self.assertIn(context_profile.REASON_POST_UNKNOWN,
                      result.compact["reasons"])
        self.assertEqual(result.usage["context_tokens"], 150_000)
        self.assertEqual(result.profile["window_tokens"], 1_000_000)


class UsageEventTest(unittest.TestCase):
    def test_profile_and_compact_are_published_next_to_usage(self):
        result = resident.TurnResult(
            status=resident.COMPLETED, session="s1",
            usage={"input_tokens": 3},
            profile={"window_tokens": 1_000_000, "model_effective": "m"},
            compact={"pre": 150_000, "post": None, "quality": "partial"})
        event = resident_runner.usage_event("acp", result, turn="t1")
        self.assertEqual(event["usage"], {"input_tokens": 3})
        self.assertEqual(event["profile"]["window_tokens"], 1_000_000)
        self.assertEqual(event["compact"]["quality"], "partial")


if __name__ == "__main__":
    unittest.main()
