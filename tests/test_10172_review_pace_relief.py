# SPDX-License-Identifier: AGPL-3.0-only
"""#10172 (décision owner #249994 a) : relecture d'une famille en pénurie au-delà
du plafond d'allure, jamais au-delà d'un plafond dur ni de l'overage."""
import unittest

from ameesh import review_designation as rd, review_pace_relief as relief
from tests.test_4779_reviewer_profile import agent_row
from tests.test_3292_debit import H, T, event, frozen, item
from tests.test_5430_debit_waiting_mark import waiting_mark, HEAD, FAMILIES

PACE = ("budget : pause (account primary, seven_day 86%% pace) until reset@%d; "
        "all codex accounts at threshold — primary: plan codex seven_day: 86%% used "
        "with 61%% of the window elapsed (pace cap 71%%); " % (T + H)) + relief.PACE_ONLY_MARK
HARD = ("budget : pause (account primary, seven_day 96%% reset) until reset@%d; "
        "all codex accounts at threshold — primary: codex plan seven_day: 96%% used "
        "(overage cap 95%%)" % (T + H))


def registry(text=PACE):
    rows = [agent_row("author", harness="deepseek"), agent_row("reviewer", harness="claude")]
    for name in ("cx1", "cx2"):
        row = agent_row(name, harness="codex", status="blocked")
        row.update(session_account="primary", status_text=text)
        rows.append(row)
    return rows


def lots(count):
    inputs = [(item(i, assignee="author"), frozen(i, i + 100, T - 4 * H, sha=HEAD),
               event(i, i + 200, T - 4 * H, waiting_mark(i, i + 100)))
              for i in range(1, count + 1)]
    return ([i[0] for i in inputs], [i[1] for i in inputs], [i[2] for i in inputs])


class MarkTest(unittest.TestCase):
    def test_pace_only_mark_is_read(self):
        self.assertTrue(relief.is_pace_only(PACE))
        self.assertTrue(relief.is_pace_only(PACE.replace("budget : ", "budget : critical agent: ")))

    def test_hard_cap_or_unmarked_pause_is_not_pace_only(self):
        self.assertFalse(relief.is_pace_only(HARD))
        self.assertFalse(relief.is_pace_only(PACE[:-len(relief.PACE_ONLY_MARK)]))
        self.assertFalse(relief.is_pace_only("paused by operator " + relief.PACE_ONLY_MARK))

    def test_operator_pause_keeps_the_row_out(self):
        row = registry()[-1]
        self.assertTrue(relief.pace_only_row(row))
        self.assertFalse(relief.pace_only_row(dict(row, operator_paused=True)))
        self.assertFalse(relief.pace_only_row(dict(row, status="stopped")))


class StarvedTest(unittest.TestCase):
    def compute(self, count, rows=None):
        items, milestones, events = lots(count)
        return relief.compute(items, milestones, events,
                              registry() if rows is None else rows,
                              families=FAMILIES, now=T)

    def test_three_waiting_lots_starve_the_family(self):
        self.assertEqual(self.compute(3), {"codex": [1, 2, 3]})

    def test_two_lots_are_not_enough(self):
        self.assertEqual(self.compute(2), {})

    def test_a_hard_cap_keeps_the_pace(self):
        rows = registry()
        rows[-1]["status_text"] = HARD
        self.assertEqual(self.compute(3, rows), {})

    def test_an_available_reviewer_of_the_family_ends_the_shortage(self):
        rows = registry() + [agent_row("cx3", harness="codex")]
        self.assertEqual(self.compute(3, rows), {})


class DesignationTest(unittest.TestCase):
    def select(self, relief_families):
        candidates = rd.candidates_from_registry(registry(), project="ameesh",
                                                 families=FAMILIES, relief=relief_families)
        return rd.select(required=2, authors=[{"name": "author", "family": "deepseek"}],
                         candidates=candidates, families=FAMILIES)

    def test_without_shortage_the_paced_family_waits(self):
        result = self.select(())
        self.assertEqual(result["state"], "waiting")

    def test_shortage_designates_a_pace_held_reviewer(self):
        result = self.select(("codex",))
        families = sorted(r["family"] for r in result["reviewers"])
        self.assertEqual(families, ["claude", "codex"])

    def test_shortage_never_designates_past_a_hard_cap(self):
        candidates = rd.candidates_from_registry(registry(HARD), project="ameesh",
                                                 families=FAMILIES, relief=("codex",))
        self.assertFalse(any(c.available for c in candidates if c.family == "codex"))


class MessagesTest(unittest.TestCase):
    def test_only_review_requests_of_owed_lots_are_served(self):
        request = {"id": 1, "kind": "request", "work_item_id": 7,
                   "payload": {"review_designation": {"lot": 7}}}
        other_lot = dict(request, id=2, work_item_id=8)
        author_mail = {"id": 3, "kind": "info", "work_item_id": 7, "payload": {}}
        decision = {"id": 4, "kind": "request", "work_item_id": 7,
                    "payload": {"decision": 1}}
        kept = relief.eligible_messages([request, other_lot, author_mail, decision], {7})
        self.assertEqual([m["id"] for m in kept], [1])

    def test_journal_line_names_the_decision_and_review_date(self):
        meta = relief.journal_meta(agent="cx2", family="codex", account="secondary",
                                   lots=[9, 7], reason=PACE)
        self.assertEqual(meta["action"], relief.JOURNAL_ACTION)
        self.assertEqual(meta["decision"], "#249994")
        self.assertEqual(meta["lots"], [7, 9])
        self.assertEqual(meta["review_by"], "2026-12-17")


from tests.test_l30_accounts import _Base, _codex_rollout  # noqa: E402


class AccountsMarkTest(_Base):
    """`accounts.choose` marque la pause quand l'allure seule retient."""

    def _items(self):
        from ameesh import accounts
        return accounts.parse({"codex": self._codex_comptes()})["codex"]

    def _choose(self, used):
        import time
        from ameesh import accounts, cost
        items = self._items()
        now = time.time()
        for profile in items:
            # 20 % de la fenêtre de 5 h écoulée : rythme 30 %, réserve 10 points
            _codex_rollout(profile.path, used, now + 4 * 3600)
        book = cost.CostBook(state_dir=self.cfg.state_dir, db=self.db)
        return accounts.choose(self.db, self.cfg.host, "codex", items, book, now=now)

    def test_pace_alone_marks_the_pause(self):
        choix = self._choose(40)
        self.assertIsNone(choix.profile)
        self.assertTrue(choix.reason.endswith(relief.PACE_ONLY_MARK), choix.reason)

    def test_a_fixed_cap_never_carries_the_mark(self):
        choix = self._choose(97)
        self.assertIsNone(choix.profile)
        self.assertFalse(choix.reason.endswith(relief.PACE_ONLY_MARK), choix.reason)


class MixedHoldTest(unittest.TestCase):
    """B ameesh-dev3 : un relecteur retenu pour une autre cause que l'allure
    (authentification, pause budget non marquée) garde le rythme."""

    def compute(self, rows):
        items, milestones, events = lots(3)
        return relief.compute(items, milestones, events, rows, families=FAMILIES, now=T)

    def test_an_auth_blocked_reviewer_keeps_the_pace(self):
        rows = registry()
        rows[-2]["status_text"] = "auth_blocked: credential failing"
        self.assertEqual(self.compute(rows), {})

    def test_a_stopped_reviewer_keeps_the_pace(self):
        rows = registry()
        rows[-2].update(status="stopped", status_text="")
        self.assertEqual(self.compute(rows), {})



class RunnerReliefTest(unittest.TestCase):
    """`AgentWorker._pace_relief_plan/_turn` : la continuité de session tient (B ameesh-dev3)."""

    def spec(self, session_account, *, session_harness="codex", pace_only=True,
             starved=None):
        from types import SimpleNamespace
        from unittest import mock
        from ameesh import runner, account_turn, accounts, account_budget, lot_workdir, mechanics
        primary = SimpleNamespace(name="primary")
        worker = SimpleNamespace(
            _budget_fresh=PACE, _compta_en_echec=False, name="cx2",
            agent=registry()[-1], cfg=SimpleNamespace(state_dir="/nonexistent"), db=None,
            _lot_deferred=None, _account=None, _borrowed=None, notes=[],
            current_session=lambda: "session-1" if session_account else None,
            _live_mail=lambda rows: rows,
            _fil_note=lambda text, meta=None: worker.notes.append(meta),
            _courrier_spec=lambda kind, messages: {"kind": kind, "ids": [m["id"] for m in messages]})
        request = {"id": 5, "kind": "request", "work_item_id": 7,
                   "payload": {"review_designation": {"lot": 7}}}
        short = {"codex": [7, 8, 9]} if starved is None else starved
        if callable(short):
            starved_patch = mock.patch.object(relief, "starved", side_effect=short)
        else:
            starved_patch = mock.patch.object(relief, "starved", return_value=short)

        def choose(w, book, pause=True, probe=False, **_):
            w._account = primary
            return ""
        with mock.patch.object(mechanics, "configured", return_value=SimpleNamespace(families=FAMILIES)), \
                starved_patch, \
                mock.patch.object(relief, "review_lots", return_value={7}), \
                mock.patch.object(lot_workdir, "deliverable_unread", return_value=[request]), \
                mock.patch.object(account_turn, "choose", side_effect=choose), \
                mock.patch.object(account_turn, "own_harness", return_value="codex"), \
                mock.patch.object(account_turn, "is_critical", return_value=False), \
                mock.patch.object(account_turn, "session_model", return_value=""), \
                mock.patch.object(account_turn, "session_harness", return_value=session_harness), \
                mock.patch.object(account_turn, "session_account", return_value=session_account), \
                mock.patch.object(accounts, "profiles", return_value=[]), \
                mock.patch.object(accounts, "evaluate",
                                  return_value=SimpleNamespace(ok=False, pace_only=pace_only)), \
                mock.patch.object(account_budget, "reason", return_value=""), \
                mock.patch.object(runner.cost_mod, "CostBook"):
            plan = runner.AgentWorker._pace_relief_plan(worker)
            out = None if plan is None else runner.AgentWorker._pace_relief_turn(worker, plan)
        return out, worker

    def test_same_session_account_serves_the_review_request(self):
        out, worker = self.spec("primary")
        self.assertEqual(out, {"kind": "mail", "ids": [5],
                               "pace_relief": {"family": "codex",
                                               "starved": [7, 8, 9],
                                               "reason": PACE}})
        self.assertEqual(worker.notes, [])

    def test_no_session_serves_the_review_request(self):
        out, _worker = self.spec(None)
        self.assertEqual(out["ids"], [5])

    def test_a_stale_shortage_does_not_open_the_turn(self):
        calls = iter([{"codex": [7, 8, 9]}, {}])
        out, worker = self.spec("primary", starved=lambda *args, **kwargs: next(calls))
        self.assertIsNone(out)
        self.assertIsNone(worker._account)
        self.assertEqual(worker.notes, [])

    def test_the_counter_note_names_the_served_lots(self):
        from ameesh import runner
        out, worker = self.spec("primary")
        rows = [{"id": 5, "kind": "request", "work_item_id": 7},
                {"id": 6, "kind": "request", "work_item_id": 8}]
        runner.AgentWorker._pace_relief_note(worker, out["pace_relief"], rows)
        self.assertEqual([meta["lots"] for meta in worker.notes], [[7, 8]])
        self.assertEqual(worker.notes[0]["action"], relief.JOURNAL_ACTION)
        self.assertEqual(worker.notes[0]["account"], "primary")

    def test_session_on_another_account_keeps_the_pause(self):
        out, worker = self.spec("secondary")
        self.assertIsNone(out)
        self.assertIsNone(worker._account)
        self.assertEqual(worker.notes, [])

    def test_session_under_another_harness_keeps_the_pause(self):
        out, _worker = self.spec("primary", session_harness="claude")
        self.assertIsNone(out)

    def test_past_the_relief_cap_keeps_the_pause(self):
        out, _worker = self.spec("primary", pace_only=False)
        self.assertIsNone(out)


class LaunchCounterTest(unittest.TestCase):
    """#10231 : le compteur du tour d'exception n'est écrit qu'au lancement
    effectif, jamais à la composition du spec ni sur une réservation refusée."""

    def test_the_note_is_written_when_the_harness_starts(self):
        from types import SimpleNamespace
        from unittest import mock
        from ameesh import runner
        worker = SimpleNamespace(
            name="cx2", db=None, epoch=1,
            runner=SimpleNamespace(runner_id="r1"),
            _preparation_phase=object(), _launches=0,
            _courrier_lance=False,
            _remise_incertaine=lambda ids, livres: None,
            _account=SimpleNamespace(name="primary"))
        worker._pace_relief_note = mock.Mock()
        plan = {"family": "codex", "starved": [7, 8, 9], "reason": PACE}
        spec = {"jeton": "t", "ids": [5],
                "rows": [{"id": 5, "work_item_id": 7}],
                "pace_relief": plan}
        with mock.patch.object(runner.mail, "deliver", return_value=[5]):
            runner.AgentWorker._livre_courrier(worker, spec)
        worker._pace_relief_note.assert_called_once_with(plan, spec["rows"])

    def test_a_refused_reservation_writes_no_counter_line(self):
        import threading
        from types import SimpleNamespace
        from unittest import mock
        from ameesh import runner
        note = mock.Mock()
        worker = SimpleNamespace(
            name="cx2", db=None, epoch=1,
            runner=SimpleNamespace(
                runner_id="r1", draining=threading.Event(),
                restart_for_stale=False, gate_holds=lambda: False,
                host_pressure=lambda: {}, dry_run=False),
            _with_turn_id=lambda spec: spec,
            _budget_courrier=lambda: 20000,
            _retard_avant=lambda: 0,
            _reservation_ttl=lambda spec: 60,
            _held_by_pressure=lambda pression: False,
            _servir=lambda ids: None,
            _pace_relief_note=note)
        plan = {"family": "codex", "starved": [7, 8, 9], "reason": PACE}
        spec = {"kind": "mail", "candidats": [{"id": 5}],
                "rows": [{"id": 5}], "pace_relief": plan}
        with mock.patch.object(runner.mail, "prompt_for",
                               return_value=("", [], 0)), \
                mock.patch.object(runner.mail, "reserve", return_value=[]):
            self.assertFalse(runner.AgentWorker._run_guarded_turn(worker, spec))
        note.assert_not_called()


from tests.test_8552_sonde_courrier import ProbeMailBase, PROBE  # noqa: E402


class PickGuardsTest(ProbeMailBase):
    """B ameesh-dev5 (gel #53048) : le tour d'exception passe par les gardes
    du flux normal — sonde de retour (#8552), déplacement de conversation
    (#7050) — avant de servir la demande de relecture."""

    def relief_worker(self):
        from unittest import mock
        _runner, worker = self.worker()
        request = {"id": 0, "kind": "request", "work_item_id": 7,
                   "payload": {"review_designation": {"lot": 7}}}
        plan = {"messages": [request], "family": "codex", "starved": [7, 8, 9],
                "reason": PACE}
        served = []

        def turn(p):
            served.append(p)
            return {"kind": "mail", "ids": [0], "relief": True}
        for name, value in (("budget_ok", lambda: False),
                            ("_pace_relief_plan", lambda: plan),
                            ("_pace_relief_turn", turn)):
            patcher = mock.patch.object(worker, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        return worker, served

    def test_relief_turn_is_served_after_the_guards(self):
        self.returning()
        self.open_claims()
        worker, served = self.relief_worker()
        spec = worker.pick()
        self.assertIsNotNone(spec)
        self.assertTrue(spec.get("relief"))
        self.assertEqual(spec["ids"], [0])
        self.assertEqual(len(served), 1)

    def test_probe_return_window_holds_the_relief_turn(self):
        self.ordinary()
        self.returning()
        worker, served = self.relief_worker()
        self.probe()
        self.assertTrue(worker.probe_return_window())
        self.assertIsNone(worker.pick())
        self.assertEqual(served, [])

    def test_conversation_move_holds_the_relief_turn(self):
        from unittest import mock
        self.returning()
        self.open_claims()
        worker, served = self.relief_worker()
        with mock.patch.object(worker, "_conversation_move_open", lambda: True):
            self.assertIsNone(worker.pick())
        self.assertEqual(served, [])

    def test_host_not_ready_holds_the_relief_turn(self):
        from unittest import mock
        self.returning()
        self.open_claims()
        worker, served = self.relief_worker()
        with mock.patch.object(worker, "host_ready", lambda: False):
            self.assertIsNone(worker.pick())
        self.assertEqual(served, [])


if __name__ == "__main__":
    unittest.main()
