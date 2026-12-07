# SPDX-License-Identifier: AGPL-3.0-only
"""Dormant runner selection and real S1/S3 + supervisor subprocess path."""
import os
import signal
import threading
import time
import sys
import unittest
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import canon, registry, runner, runner_sandbox as runtime, sandbox_workspace
from ameesh.sandbox_turn import SandboxTurn
from ameesh.storage.postgres import sandbox as s1, turn_admission as s3
from . import test_sandbox_canon as card_fixture
from . import test_4872_turn_admission as admission_fixture
from .support import PgTestCase


class SelectionTest(card_fixture.SandboxCase):
    def test_no_card_and_unavailable_sync_keep_legacy(self):
        self.commit()
        loaded, _ = self.load(trusted=True)
        worker = self.worker()
        worker.name = 'ghost-ephemeral'
        worker.fail_turn = mock.Mock()
        with mock.patch.object(canon, 'load_configured', return_value=[loaded]), \
                mock.patch.object(runtime, '_pinned_canon', side_effect=AssertionError('not opt-in')):
            self.assertIsNone(runtime.dispatch(worker, {}))
        worker.fail_turn.assert_not_called()

    def test_no_block_needs_neither_sync_state_nor_pinned_commit(self):
        self.write('agents/contoso-reviewer.md', card_fixture.agent_card().split('sandbox:')[0] + '---\n')
        self.commit()
        loaded, _ = self.load(trusted=True)
        with mock.patch.object(canon, 'load_configured', return_value=[loaded]), \
                mock.patch.object(runtime, '_pinned_canon', side_effect=AssertionError('not opt-in')):
            self.assertIsNone(runtime.select(self.worker()))

    def test_local_card_edit_cannot_bypass_a_still_pinned_sandbox_block(self):
        self.commit()
        pinned, _ = self.load(trusted=True)
        self.write('agents/contoso-reviewer.md', card_fixture.agent_card().split('sandbox:')[0] + '---\n')
        self.commit()
        local, _ = self.load(trusted=True)
        state = dict(last_good_commit=pinned.sources[0].commit, checked_ts=time.time(), status='ok')
        worker = self.worker()
        worker.fail_turn = mock.Mock()
        with mock.patch.object(canon, 'load_configured', return_value=[local]), \
                mock.patch.object(runtime, '_pinned_canon', return_value=(pinned, state, pinned.sources[0].commit)), \
                mock.patch.object(runtime.account_turn, 'for_turn', return_value=NS(billing_account='provider', reserve_usd=2)), \
                mock.patch.object(runtime, 'run', return_value=True) as run:
            self.assertTrue(runtime.dispatch(worker, {}))
        run.assert_called_once()

    def test_unloadable_canon_without_declaration_keeps_legacy(self):
        with mock.patch.object(canon, 'load_configured', return_value=[]):
            self.assertIsNone(runtime.select(self.worker()))

    def test_select_loads_the_canon_once(self):
        # #5163 : select() passe sa liste à _pinned_canon(), qui ne relit plus
        # le canon (~0,2 s) pour chaque tour legacy.
        self.write('agents/contoso-reviewer.md', card_fixture.agent_card().split('sandbox:')[0] + '---\n')
        self.commit()
        loaded, _ = self.load(trusted=True)
        calls = []

        def load(cfg):
            calls.append(cfg)
            return [loaded]

        with mock.patch.object(canon, 'load_configured', side_effect=load), \
                mock.patch.object(runtime.canon_sync, 'state',
                                  side_effect=RuntimeError('sync unavailable')):
            self.assertIsNone(runtime.select(self.worker()))
        self.assertEqual(1, len(calls))

    def test_pinned_canon_without_a_list_still_reads_the_canon(self):
        # grant_valid() garde une lecture fraîche : la liste reste optionnelle.
        self.commit()
        loaded, _ = self.load(trusted=True)
        state = dict(last_good_commit=loaded.sources[0].commit,
                     checked_ts=time.time(), status='ok')
        with mock.patch.object(canon, 'load_configured', return_value=[loaded]) as load, \
                mock.patch.object(runtime.canon_sync, 'state', return_value=state):
            got, got_state, pinned = runtime._pinned_canon(self.worker())
        self.assertIs(got, loaded)
        self.assertIs(got_state, state)
        self.assertEqual(loaded.sources[0].commit, pinned)
        load.assert_called_once()

    def worker(self):
        return NS(cfg=NS(canon=True), name='contoso-reviewer', db=object(),
                  runner=NS(host='contoso-stg-reviewers'), _canon_id=lambda: None)

    def dispatch(self):
        self.commit()
        loaded, _ = self.load(trusted=True)
        worker = self.worker()
        worker.fail_turn = mock.Mock()
        state = dict(last_good_commit=loaded.sources[0].commit, checked_ts=time.time(), status='ok')
        with mock.patch.object(canon, 'load_configured', return_value=[loaded]), \
             mock.patch.object(runtime.canon_sync, 'state', return_value=state), \
             mock.patch.object(runtime.account_turn, 'for_turn', return_value=NS(billing_account='provider', reserve_usd=2)), \
             mock.patch.object(runtime, 'run', return_value=True) as run:
            result = runtime.dispatch(worker, {})
        return worker, result, run

    def test_no_block_keeps_legacy_path_without_opening_sandbox_turn(self):
        self.write('agents/contoso-reviewer.md', card_fixture.agent_card().split('sandbox:')[0] + '---\n')
        worker, result, run = self.dispatch()
        self.assertIsNone(result)
        run.assert_not_called()
        worker.fail_turn.assert_not_called()

    def test_admitted_profile_selects_sandbox(self):
        worker, result, run = self.dispatch()
        self.assertTrue(result)
        self.assertTrue(run.call_args.args[2][0].ok)
        worker.fail_turn.assert_not_called()

    def test_unreadable_block_refuses_instead_of_falling_back(self):
        self.write('agents/contoso-reviewer.md', card_fixture.agent_card().split('sandbox:')[0] + 'sandbox: broken\n---\n')
        worker, result, run = self.dispatch()
        self.assertFalse(result)
        run.assert_not_called()
        self.assertIn('profile-refused', worker.fail_turn.call_args.args[0])

    def test_revoked_profile_refuses_instead_of_falling_back(self):
        self.write('agents/contoso-reviewer.md', card_fixture.agent_card(status='revoked'))
        worker, result, run = self.dispatch()
        self.assertFalse(result)
        run.assert_not_called()

    def test_missing_host_sandbox_is_a_named_refusal(self):
        self.write('hotes/contoso-stg-reviewers.md', card_fixture.host_card().split('  sandbox:')[0] + '---\n')
        worker, result, run = self.dispatch()
        self.assertFalse(result)
        run.assert_not_called()
        self.assertIn('profile-refused', worker.fail_turn.call_args.args[0])

    def test_resynchronization_revocation_invalidates_admitted_grant(self):
        worker, _, run = self.dispatch()
        admitted = run.call_args.args[2][0]
        self.write('agents/contoso-reviewer.md', card_fixture.agent_card(status='revoked'))
        pinned = self.commit()
        loaded, _ = self.load(trusted=True)
        state = dict(status='ok', checked_ts=time.time(), last_good_commit=pinned)
        with mock.patch.object(runtime, '_pinned_canon', return_value=(loaded, state, pinned)):
            self.assertFalse(runtime.grant_valid(worker, admitted))

    def test_missing_or_unscoped_relay_credentials_are_refused(self):
        worker = self.worker()
        worker.runner.runner_id = 'owner'
        worker.epoch = 7
        row = dict(turn_id='turn', deadline_ts=time.time()+60)
        with self.assertRaises(s1.Refusal):
            runtime.credentials(worker, row)
        valid = runtime.SandboxCredentials('https://relay.example.test', 'private-token',
            runtime.relay.Identity('executor', worker.runner.host, worker.name, 'owner', 7,
                                    turn='turn', expires_ts=time.time()+30))
        worker.runner.sandbox_credentials_for = lambda *args: valid
        self.assertIs(runtime.credentials(worker, row), valid)
        for claims in (replace(valid.identity, turn=None), replace(valid.identity, turn='other'),
                       replace(valid.identity, lease_epoch=8),
                       replace(valid.identity, expires_ts=time.time()+120)):
            worker.runner.sandbox_credentials_for = lambda *args: replace(valid, identity=claims)
            with self.assertRaises(s1.Refusal):
                runtime.credentials(worker, row)


@unittest.skipUnless(sys.platform.startswith("linux"),
                     "signalling a sandbox process group is Linux (killpg EPERM on macOS)")
class RunnerSandboxTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for table in ('tranche_relay_requests', 'sandbox_results', 'sandbox_turns', 'tranche_events',
                      'tranche_reservations', 'tranche_limits', 'account_reservations',
                      'account_budgets', 'turn_costs', 'spend_pending'):
            self.db.execute('delete from ' + table)
        from ameesh import storage
        storage.of(self.db).budgets.account_put('provider', 100, actor='human:t')
        s3.tranche_create(self.db, 'migration', 'project', 50, starts_at='2026-01-01',
                          actor='human:t', admitted_ref='decision:1')
        self.envelope = admission_fixture.TurnAdmissionTest.snapshot(self)
        self.worker = NS(db=self.db, name='agent', epoch=7,
                         cfg=NS(host='host', state_dir=os.path.join(self.state, 'cfg-state')),
                         runner=NS(host='host', runner_id='owner', dry_run=False, lock=threading.Lock(), turns=0),
                         agent=dict(harness='deepseek', model='model', spent_usd=0), lease_deadline=time.time()+3600,
                         state_dir=self.state, lock=threading.Lock(), proc=None, pgid=None,
                         lease_lost=threading.Event(), stopping=threading.Event(), stop_requested=threading.Event(),
                         preempt_gen=0, _preempt_lock=threading.Lock(), preempting=threading.Event(),
                         _marqueurs_durables=lambda value: value, _compta_travail=None,
                         _spend_key=lambda start, marker: 'opaque-key', fail_turn=mock.Mock(),
                         _consume_scheduled_wake=mock.Mock(), _livre_courrier=mock.Mock(),
                         _open_turn_resource=mock.Mock(), _close_turn_resource=mock.Mock(),
                         _preempt_monitor=lambda done: done.wait())
        def marker(start, kind, model, **kwargs):
            self.worker._compta_travail = registry.pending_spend_begin(self.db, 'agent', start, kind, model, **kwargs)
            return True
        self.worker._compta_marque = marker
        self.worker._annule_tour_avant_lancement = mock.Mock()
        def stop():
            if self.worker.lease_lost.is_set() and self.worker.pgid:
                os.killpg(self.worker.pgid, signal.SIGTERM)
                return True
            return False
        self.worker.kill_if_stop_requested = stop
        self.admitted = NS(**{k: v for k, v in self.envelope.items() if k in (
            'profile_ref', 'profile_digest', 'placement_ref', 'placement_digest', 'canon_ref',
            'image_digest', 'provider', 'namespace', 'limits')})
        self.admitted.image = 'registry/reviewer@sha256:' + 'a'*64
        self.admitted.image_digest = self.admitted.image.split('@')[1]
        self.admitted.profile = 'profile'
        self.admitted.model = 'canon-model'
        self.admitted.limits.update(model=self.admitted.model, model_source={
            'profile_ref': self.admitted.profile_ref, 'canon_ref': self.admitted.canon_ref})
        self.admitted.tranche = 'migration'
        self.admitted.active_deadline_seconds = 120
        self.admitted.ttl_seconds_after_finished = 3600
        self.admitted.limits.update(turns=1, tool_calls=10, max_attempts=2, job_seconds=120)
        self.host = NS(title='host', policy=NS(sandbox=canon.SandboxPlacement(
            'kubernetes', '/private/unused', 'default', self.admitted.image, ['profile'], 10,
            'decision:1', canon.SandboxJob(120, 0, 3600, False))))
        self.account = NS(name='test', billing_account='provider', reserve_usd=2)
        self.spec = dict(turn_id='turn-key', kind='mail', prompt='review', rows=[dict(
            id=21, sender='requester', created_ts=time.time(), payload=dict(
                schema='ameesh-sandbox-request/1', scope=self.envelope['scope']))])

    def run_sandbox(self, lose_lease=False, grant_valid=True, credential_epoch=None):
        original = SandboxTurn.start
        children = []
        def start(adapter, spec, **kwargs):
            kwargs['provider_factory'] = 'tests.sandbox_runner_provider:CompletingProvider'
            child = original(adapter, spec, **kwargs)
            children.append(child.process)
            if lose_lease:
                self.db.execute("update agent_registry set lease_owner='replacement', lease_epoch=8 where name='agent'")
                self.worker.lease_lost.set()
            return child
        self.worker.runner.sandbox_credentials_for = lambda agent, owner, epoch, turn, deadline: runtime.SandboxCredentials(
            'https://relay.example.test', 'private-session-token', runtime.relay.Identity(
                'test', 'host', agent, owner, epoch if credential_epoch is None else credential_epoch,
                turn=turn, expires_ts=time.time()+30))
        with mock.patch.object(SandboxTurn, 'start', start), \
             mock.patch.object(runtime, 'grant_valid', return_value=grant_valid), \
             mock.patch.object(runtime, 'source', return_value=dict(
                 release='test', commit='a'*40, contract='ameesh-sandbox/1')):
            result = runtime.run(self.worker, self.spec, (self.admitted, self.host, self.account))
        return result, children

    def assert_cancelled_and_prompt_restored(self):
        self.assertEqual(self.db.query('select state from sandbox_turns')[0]['state'], 'cancelled')
        row = self.db.query("select status, pending_prompt, current_prompt from agent_registry where name='agent'")[0]
        self.assertEqual((row['status'], row['pending_prompt'], row['current_prompt']),
                         ('queued', 'retry this request', None))
        self.assertFalse(self.db.query('select * from spend_pending'))
        self.assertFalse(self.db.query('select * from sandbox_results'))

    def pending_prompt(self):
        self.db.execute("update agent_registry set pending_prompt='retry this request' where name='agent'")

    def test_invalid_issued_claims_close_admitted_intent_without_a_job(self):
        self.pending_prompt()
        result, children = self.run_sandbox(credential_epoch=999)
        self.assertFalse(result)
        self.assertFalse(children)
        self.assert_cancelled_and_prompt_restored()

    def test_failed_relay_admission_closes_intent_before_job(self):
        self.pending_prompt()
        self.admitted.limits['relay_admission'] = True
        with mock.patch.object(runtime, 'admit_relay', side_effect=s1.Refusal('profile-refused')) as admit:
            result, children = self.run_sandbox()
        admit.assert_called_once()
        self.assertFalse(result)
        self.assertFalse(children)
        self.assert_cancelled_and_prompt_restored()

    def test_context_rewrite_failure_after_admission_closes_intent(self):
        self.pending_prompt()
        original = runtime.turn_context.write
        count = 0
        def write(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise OSError('cannot rewrite')
            return original(*args, **kwargs)
        with mock.patch.object(runtime.turn_context, 'write', side_effect=write):
            result, children = self.run_sandbox()
        self.assertFalse(result)
        self.assertFalse(children)
        self.assert_cancelled_and_prompt_restored()

    def test_start_failure_closes_intent(self):
        self.pending_prompt()
        with mock.patch.object(runtime, 'kubernetes_provider'), \
                mock.patch('ameesh.sandbox_turn.SupervisorChild', side_effect=OSError('cannot spawn')):
            result, children = self.run_sandbox()
        self.assertFalse(result)
        self.assertFalse(children)
        self.assert_cancelled_and_prompt_restored()

    def test_getpgid_failure_closes_intent_and_stops_child(self):
        self.pending_prompt()
        with mock.patch.object(runtime.os, 'getpgid', side_effect=OSError('no process group')):
            result, children = self.run_sandbox()
        self.assertFalse(result)
        self.assertIsNotNone(children[0].returncode)
        self.assert_cancelled_and_prompt_restored()

    def test_preemption_restart_and_host_withdrawal_observe_remote_deletion(self):
        # Exercise the real stop entry point after a real supervisor has bound
        # its Job, before it can publish its success. Each fresh test fixture
        # provides a new admitted turn.
        self.pending_prompt()
        original = SandboxTurn.step
        events = []
        def step(adapter):
            event, outcome = original(adapter)
            events.append(event['kind'])
            if event['kind'] == 'bound':
                for reason in ('preemption', 'restart requested', 'the host is withdrawing: drain'):
                    self.worker.resident = None
                    self.worker.terminate = mock.Mock(side_effect=AssertionError('killed before delete'))
                    self.assertTrue(runner.AgentWorker.stop_group_now(self.worker, reason, grace=1))
            return event, outcome
        with mock.patch.object(SandboxTurn, 'step', step):
            result, children = self.run_sandbox()
        self.assertFalse(result)
        self.assertIn('cancelled', events)
        self.assertNotIn('result', events)
        self.assertIsNotNone(children[0].returncode)
        self.assert_cancelled_and_prompt_restored()

    def test_broken_supervisor_transport_can_observe_cancel_under_the_same_lease(self):
        self.pending_prompt()
        original = SandboxTurn.step
        broken = False
        def step(adapter):
            nonlocal broken
            event, outcome = original(adapter)
            if not broken and event['kind'] == 'bound':
                broken = True
                adapter.close()
                raise RuntimeError('transport lost after bind')
            return event, outcome
        with mock.patch.object(SandboxTurn, 'step', step):
            result, children = self.run_sandbox()
        self.assertFalse(result)
        self.assertEqual(len(children), 2)
        self.assertTrue(all(child.returncode is not None for child in children))
        self.assert_cancelled_and_prompt_restored()

    def test_one_end_to_end_turn_uses_s1_receipt_and_never_generic_end_turn(self):
        with mock.patch.object(registry, 'end_turn', side_effect=AssertionError('generic close forbidden')):
            result, children = self.run_sandbox()
        self.assertTrue(result, self.worker.fail_turn.call_args)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertEqual(self.db.query('select state from sandbox_turns')[0]['state'], 'succeeded')
        limits = self.db.query('select limits from sandbox_turns')[0]['limits']
        self.assertEqual(limits['model'], 'canon-model')
        self.assertEqual(limits['model_source'], {'profile_ref': self.admitted.profile_ref,
                                                  'canon_ref': self.admitted.canon_ref})
        self.assertEqual(len(self.db.query('select * from sandbox_results')), 1)
        self.assertEqual(self.db.query("select turns from agent_registry where name='agent'")[0]['turns'], 1)
        self.assertFalse(self.db.query('select * from spend_pending'))
        self.worker._livre_courrier.assert_called_once_with(self.spec)
        self.assertEqual(self.worker.runner.turns, 1)

    def test_builder_admission_marks_the_job_spec(self):
        # #9724 : the admitted role reaches the JobSpec handed to the provider;
        # the provider then decides the workspace/result mounts from it.
        self.admitted.role = 'builder'
        self.host.policy.sandbox.workspace = canon.SandboxVolume(
            'turn-workspace', '/workspace', 'turns/{turn_id}/workspace')
        self.host.policy.sandbox.result = canon.SandboxVolume(
            'turn-result', '/run/ameesh/result', 'turns/{turn_id}/result')
        roles = []
        original = SandboxTurn.start

        def capture(adapter, spec, **kwargs):
            roles.append(spec.role)
            return original(adapter, spec, **kwargs)

        with mock.patch.object(sandbox_workspace, 'prepare',
                               return_value={'turn_id': 'turn-key'}), \
                mock.patch.object(sandbox_workspace, 'issue',
                                  return_value=('amsw1.' + 'A' * 43, None)), \
                mock.patch.object(SandboxTurn, 'start', capture):
            result, children = self.run_sandbox()
        self.assertTrue(result, self.worker.fail_turn.call_args)
        self.assertEqual(roles, ['builder'])
        self.assertEqual(len(children), 1)

    def test_builder_spool_is_the_relay_directory_not_the_result_root(self):
        # #9725 : the relay reads <cfg.state_dir>/sandbox-workspace; the result
        # root stays under the agent's own state_dir. Both must differ, or the
        # result is removed with the spool.
        self.admitted.role = 'builder'
        self.host.policy.sandbox.workspace = canon.SandboxVolume(
            'turn-workspace', '/workspace', 'turns/{turn_id}/workspace')
        self.host.policy.sandbox.result = canon.SandboxVolume(
            'turn-result', '/run/ameesh/result', 'turns/{turn_id}/result')
        workspaces = []
        original = SandboxTurn.start

        def capture(adapter, spec, **kwargs):
            workspaces.append(kwargs['provider_options'].get('workspace'))
            return original(adapter, spec, **kwargs)

        with mock.patch.object(sandbox_workspace, 'prepare',
                               return_value={'turn_id': 'turn-key'}), \
                mock.patch.object(sandbox_workspace, 'issue',
                                  return_value=('amsw1.' + 'A' * 43, None)), \
                mock.patch.object(SandboxTurn, 'start', capture):
            result, children = self.run_sandbox()
        self.assertTrue(result, self.worker.fail_turn.call_args)
        workspace = workspaces[0]
        self.assertEqual(workspace['spool'],
                         os.path.join(self.worker.cfg.state_dir, 'sandbox-workspace'))
        self.assertEqual(workspace['root'],
                         os.path.join(self.worker.state_dir, 'sandbox-workspace'))
        self.assertNotEqual(workspace['spool'], workspace['root'])

    def test_lease_loss_signals_supervisor_and_never_closes_replacement(self):
        result, children = self.run_sandbox(lose_lease=True)
        self.assertFalse(result)
        self.assertEqual(children[0].returncode, -signal.SIGTERM)
        row = self.db.query("select lease_owner, turns from agent_registry where name='agent'")[0]
        self.assertEqual((row['lease_owner'], row['turns']), ('replacement', 0))
        self.assertFalse(self.db.query('select * from sandbox_results'))
        self.worker._livre_courrier.assert_not_called()

    def test_revocation_fences_and_cleans_before_accepting_a_result(self):
        result, children = self.run_sandbox(grant_valid=False)
        self.assertFalse(result)
        self.assertIsNotNone(children[0].returncode)
        self.assertEqual(self.db.query('select state from sandbox_turns')[0]['state'], 'cancelled')
        self.assertFalse(self.db.query('select * from sandbox_results'))
        self.assertFalse(self.db.query('select * from spend_pending'))

    def test_missing_scoped_issuer_refuses_before_reserving_or_launching(self):
        with mock.patch.object(runtime, 'source', return_value=dict(
                release='test', commit='a'*40, contract='ameesh-sandbox/1')):
            result = runtime.run(self.worker, self.spec, (self.admitted, self.host, self.account))
        self.assertFalse(result)
        self.worker.fail_turn.assert_called_once_with('sandbox refused: profile-refused', 'profile-refused')
        self.assertFalse(self.db.query('select * from sandbox_turns'))
        self.assertFalse(self.db.query('select * from account_reservations'))
