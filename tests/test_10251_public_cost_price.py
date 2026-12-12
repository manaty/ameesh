# SPDX-License-Identifier: AGPL-3.0-only
"""#10251 (manaty/ameesh#7343) — tarifer un tour depuis un flux public.

`ameesh.public.cost.price` rend, pour un flux fourni par l'appelant, le même
montant et les mêmes jetons que `CostBook.turn_usage` sur le même flux écrit
dans l'état d'un agent : les deux passent par le même cœur
(`cost._price_turn`). Le prix public ne lit ni l'état d'un agent ni la base.
"""
from __future__ import annotations

import builtins
import inspect
import json
import os
import unittest
from unittest import mock

from ameesh import cost, public
from ameesh.public import cost as public_cost

from .test_7665_module_contract import frozen_signature, signature_breaks
from .test_cost import Sandbox, write

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SURFACE = json.load(open(os.path.join(ROOT, "docs", "api",
                                      "module-contract-v1.surface.json"),
                         encoding="utf-8"))

SESSION = "5b1f0c1e-7d0a-4c55-9a51-2f4e0c3b9d11"
THREAD = "01a1df02-f182-7fa3-ac6b-75b955293004"
STARTED = 1_800_000_000.0
ENDED = STARTED + 600


def _claude_call(ident: str, **usage) -> dict:
    return {"type": "assistant", "session_id": SESSION,
            "message": {"id": ident, "usage": usage}}


def _event(payload: dict) -> dict:
    return {"type": "event_msg", "payload": payload}


def _tokens(input_tokens: int, cached: int, output: int) -> dict:
    return {"input_tokens": input_tokens, "cached_input_tokens": cached,
            "output_tokens": output}


def _token(last: dict, total: dict) -> dict:
    return _event({"type": "token_count",
                   "info": {"last_token_usage": last, "total_token_usage": total}})


class EqualityTest(Sandbox, unittest.TestCase):
    """Même flux, même prix : public et `CostBook.turn_usage`."""

    def core(self, harness: str, model: str, events: list, **kw):
        # un agent par appel : le flux du bac à sable s'écrit en ajout
        self.agents = getattr(self, "agents", 0) + 1
        name = "a%d-%s" % (self.agents, harness)
        self.agent(name, harness, model)
        marker = {"type": cost.TURN_MARKER, "ts": kw.get("started", STARTED)}
        self.write_events(name, marker, *events)
        return self.book().turn_usage(
            name, 1, session=kw.get("session"), model=model,
            ended=kw.get("ended", ENDED), started=kw.get("started", STARTED),
            service_tier=kw.get("service_tier"))

    def assertSame(self, harness: str, model: str, events: list,
                   stream: list | None = None, **kw) -> public_cost.PricedTurn:
        expected = self.core(harness, model, events, **kw)
        got = public_cost.price(
            stream if stream is not None else events, harness=harness,
            model=model, session=kw.get("session"),
            started=kw.get("started", STARTED), ended=kw.get("ended", ENDED),
            service_tier=kw.get("service_tier"), prices={})
        self.assertAlmostEqual(got.usd, round(expected.usd, 6), places=9)
        for field in ("input_tokens", "cached_input_tokens", "output_tokens",
                      "cache_write_tokens", "model", "harness", "service_tier",
                      "void_reason", "price_fallback"):
            with self.subTest(field):
                self.assertEqual(getattr(got, field), getattr(expected, field))
        return got

    # -- Claude ---------------------------------------------------------
    def test_claude_complete_turn(self):
        got = self.assertSame("claude", "claude-opus-5-5", [
            _claude_call("m1", input_tokens=10, output_tokens=5),
            {"type": "result", "session_id": SESSION, "total_cost_usd": 0.42,
             "usage": {"input_tokens": 10, "output_tokens": 5,
                       "cache_read_input_tokens": 300,
                       "cache_creation_input_tokens": 40}},
        ], session=SESSION)
        self.assertEqual((got.usd, got.cache_write_tokens), (0.42, 40))
        self.assertEqual(got.session, SESSION)

    def test_claude_interrupted_turn_is_priced_call_by_call(self):
        got = self.assertSame("claude", "claude-opus-5-5", [
            _claude_call("m1", input_tokens=1000, output_tokens=200,
                         cache_read_input_tokens=5000,
                         cache_creation_input_tokens=800,
                         cache_creation={"ephemeral_1h_input_tokens": 300}),
            # le même message répété sur un second bloc : compté une fois
            _claude_call("m1", input_tokens=1000, output_tokens=200,
                         cache_read_input_tokens=5000,
                         cache_creation_input_tokens=800,
                         cache_creation={"ephemeral_1h_input_tokens": 300}),
            _claude_call("m2", input_tokens=50, output_tokens=70),
        ], session=SESSION)
        self.assertGreater(got.usd, 0)
        self.assertEqual(got.input_tokens, 1050)

    def test_claude_subagent_results_are_excluded(self):
        got = self.assertSame("claude", "claude-sonnet-5-5", [
            {"type": "result", "session_id": SESSION, "parent_tool_use_id": "t1",
             "total_cost_usd": 9.0, "usage": {"input_tokens": 999, "output_tokens": 9}},
            {"type": "result", "session_id": SESSION, "total_cost_usd": 0.3,
             "usage": {"input_tokens": 20, "output_tokens": 4}},
        ], session=SESSION)
        self.assertEqual((got.usd, got.input_tokens), (0.3, 20))

    def test_claude_prompt_tier_low_and_high(self):
        small = self.assertSame("claude", "claude-haiku-5-5", [
            _claude_call("m1", input_tokens=1000, output_tokens=100)])
        large = self.assertSame("claude", "claude-haiku-5-5", [
            _claude_call("m1", input_tokens=200_000, output_tokens=100)])
        self.assertLess(small.usd / 1100, large.usd / 200_100)

    # -- Codex ----------------------------------------------------------
    def test_codex_complete_turn_and_service_tier(self):
        events = [{"type": "thread.started", "thread_id": THREAD},
                  {"type": "turn.completed",
                   "usage": _tokens(12_000, 8_000, 900)}]
        standard = self.assertSame("codex", "gpt-6.1-sol", events, session=THREAD)
        fast = self.assertSame("codex", "gpt-6.1-sol", events, session=THREAD,
                               service_tier="fast")
        self.assertEqual(standard.input_tokens, 12_000)
        self.assertEqual(fast.service_tier, "fast")
        self.assertGreater(fast.usd, standard.usd)

    def test_codex_interrupted_turn_reads_the_journal_events(self):
        journal = [
            _token(_tokens(100, 0, 10), _tokens(5_000, 1_000, 400)),
            _event({"type": "task_started", "started_at": STARTED + 5}),
            _token(_tokens(3_000, 2_000, 100), _tokens(8_000, 3_000, 500)),
            _token(_tokens(4_000, 3_500, 200), _tokens(12_000, 6_500, 700)),
        ]
        folder = os.path.join(self.codex, "2027", "01", "15")
        os.makedirs(folder, exist_ok=True)
        write(os.path.join(folder, "rollout-2027-01-15T00-00-00-%s.jsonl" % THREAD),
              *journal)
        flux = [{"type": "thread.started", "thread_id": THREAD}]
        got = self.assertSame("codex", "gpt-6.1-sol", flux, stream=flux + journal,
                              session=THREAD)
        # delta du cumul du fil sur la fenêtre du tour, jamais zéro
        self.assertEqual((got.input_tokens, got.cached_input_tokens,
                          got.output_tokens), (7_000, 5_500, 300))
        self.assertGreater(got.usd, 0)

    def test_codex_interrupted_turn_without_journal_stays_at_zero(self):
        flux = [{"type": "thread.started", "thread_id": THREAD}]
        got = self.assertSame("codex", "gpt-6.1-sol", flux, session=THREAD)
        self.assertEqual(got.usd, 0.0)

    def test_codex_resident_turn(self):
        got = self.assertSame("codex", "gpt-6.1-sol", [
            {"type": "resident.turn",
             "usage": {"input_tokens": 2_000, "cache_read_input_tokens": 6_000,
                       "output_tokens": 300}},
            {"type": "turn.completed", "usage": _tokens(99_999, 0, 9)},
        ], session=THREAD)
        self.assertEqual((got.input_tokens, got.cached_input_tokens), (8_000, 6_000))

    # -- DeepSeek, barème ----------------------------------------------
    def test_deepseek_off_peak_hours(self):
        steps = [{"type": "status", "phase": "step_end",
                  "usage": {"inputTokens": 50_000, "cacheReadTokens": 10_000,
                            "outputTokens": 2_000}}]
        prices = []
        for hour in range(0, 24, 3):
            moment = 1_799_971_200.0 + hour * 3600   # minuit UTC + heures
            prices.append(self.assertSame("deepseek", "deepseek-v4-pro", steps,
                                          started=moment, ended=moment + 60).usd)
        self.assertGreater(len(set(prices)), 1)

    def test_unknown_model_is_billed_at_the_family_maximum(self):
        call = [_claude_call("m1", input_tokens=1_000, output_tokens=100)]
        unknown = self.assertSame("claude", "claude-unreleased-9", call)
        family = cost.max_price_of(cost.DEFAULT_PRICES, "claude")
        self.assertAlmostEqual(unknown.usd, (1_000 * family[0] + 100 * family[2]) / 1e6)
        none = self.assertSame("codex", "", [
            {"type": "turn.completed", "usage": _tokens(1_000, 0, 100)}])
        self.assertGreater(none.usd, 0)
        # harnais sans famille au barème : maximum du barème, marqué
        steps = [{"type": "status", "phase": "step_end",
                  "usage": {"inputTokens": 1_000, "outputTokens": 100}}]
        foreign = self.assertSame("kimi", "kimi-k3", steps)
        self.assertTrue(foreign.price_fallback)
        self.assertGreater(foreign.usd, 0)

    def test_provider_ledger_turn_needs_the_database(self):
        with self.assertRaises(cost.CostError):
            public_cost.price([{"type": "dsh.provider-ledger", "turn_id": "t1"}],
                              harness="deepseek", model="deepseek-v4-pro",
                              prices={}, turn="t1")


class PurityTest(unittest.TestCase):
    """Sans état local ni base : aucun fichier n'est ouvert."""

    def test_price_opens_no_file_and_no_database(self):
        def refuse(*args, **kwargs):
            raise AssertionError("price() opened %r" % (args[:1],))

        flux = [{"type": "event_msg",
                 "payload": {"type": "task_started", "started_at": STARTED}},
                _token(_tokens(100, 0, 10), _tokens(100, 0, 10))]
        with mock.patch.object(builtins, "open", refuse), \
                mock.patch.object(cost, "CostBook", refuse), \
                mock.patch.object(cost.storage, "of", refuse):
            got = public_cost.price(flux, harness="codex", model="gpt-6.1-sol",
                                    started=STARTED, ended=ENDED, prices={})
        self.assertEqual(got.input_tokens, 100)

    def test_baseline_and_resume(self):
        flux = [{"type": "result", "session_id": SESSION, "total_cost_usd": 1.5,
                 "usage": {"input_tokens": 1_000, "output_tokens": 10}}]
        fresh = public_cost.price(flux, harness="claude", model="claude-opus-5-5",
                                  prices={}, ended=ENDED)
        chained = public_cost.price(flux, harness="claude", model="claude-opus-5-5",
                                    prices={}, ended=ENDED,
                                    baseline={"session": SESSION, "cum_usd": 1.2})
        resumed = public_cost.price(flux, harness="claude", model="claude-opus-5-5",
                                    prices={}, ended=ENDED, resumed=True)
        self.assertEqual(fresh.usd, 1.5)
        self.assertAlmostEqual(chained.usd, 0.3, places=6)
        self.assertLess(resumed.usd, 1.5)       # au barème sur les jetons du tour

    def test_an_injected_schedule_and_a_prices_document(self):
        flux = [_claude_call("m1", input_tokens=1_000_000, output_tokens=0)]
        mapping = public_cost.price(flux, harness="claude", model="claude-x",
                                    prices={"claude-x": [2.0, 0.2, 8.0]})
        self.assertEqual((mapping.usd, mapping.price_fallback), (2.0, None))
        document = cost.price_schedule(path="", now=0)
        from_doc = public_cost.price(flux, harness="claude",
                                     model="claude-opus-5-5", prices=document)
        defaults = public_cost.price(flux, harness="claude",
                                     model="claude-opus-5-5", prices={})
        self.assertEqual(from_doc, defaults)
        with self.assertRaises(ValueError):
            public_cost.price(flux, harness="claude", model="m",
                              prices={"m": [1, "x"]})

    def test_the_record_is_closed_and_json_ready(self):
        got = public_cost.price([], harness="claude", model="claude-opus-5-5",
                                prices={}, turn="t-1")
        self.assertEqual(json.loads(json.dumps(got.as_dict())), got.as_dict())
        self.assertEqual(list(got.as_dict()),
                         SURFACE["python"]["cost"]["records"]["PricedTurn"])
        self.assertEqual(got.turn, "t-1")


class SurfaceTest(unittest.TestCase):
    spec = SURFACE["python"]["cost"]

    def test_the_public_surface_exports_pricing_only(self):
        self.assertIs(public.cost, public_cost)
        self.assertIn("cost", public.__all__)
        self.assertEqual(sorted(public_cost.__all__), ["PricedTurn", "price"])
        self.assertEqual(self.spec["module"], "ameesh.public.cost")
        for name, frozen in self.spec["signatures"].items():
            with self.subTest(name):
                self.assertEqual(signature_breaks(
                    frozen_signature(frozen),
                    inspect.signature(getattr(public_cost, name))), [])


if __name__ == "__main__":
    unittest.main()
