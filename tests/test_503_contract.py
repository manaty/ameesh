# SPDX-License-Identifier: AGPL-3.0-only
"""#11557 : transverse contract of the agent-host deployment shell.

The full `tests.test_503_agent_host` suite keeps all 115 fake-SSH cases in
the complete suite and CI; this module exposes the small cross-cutting
subset that packet prevalidation can finish inside its pass. Each method is
the original test, with its original fixture and assertions.
"""
from __future__ import annotations

import unittest

from tests import test_503_agent_host as host_tests


class DeploymentShellContractTest(unittest.TestCase):
    """Fail-closed arguments, literal environment and proven restart order."""

    SSH_PID = host_tests.AgentHostTest.SSH_PID
    BORNE_BANC_DIRECT = host_tests.AgentHostTest.BORNE_BANC_DIRECT

    def setUp(self):
        host_tests.AgentHostTest.setUp(self)
        # #11557 : l'isolement du banc remplace HOME par un dossier vide ; sur
        # un checkout d'un autre compte (guest de prévalidation), git refuse
        # alors le dépôt pour « dubious ownership » avant même vm.sh. Le
        # dossier du snapshot est déclaré sûr pour le seul shell enfant.
        index = int(self.env.get('GIT_CONFIG_COUNT', '0') or 0)
        self.env.update({
            'GIT_CONFIG_COUNT': str(index + 1),
            'GIT_CONFIG_KEY_%d' % index: 'safe.directory',
            'GIT_CONFIG_VALUE_%d' % index: str(host_tests.ROOT),
        })

    run_vm = host_tests.AgentHostTest.run_vm
    _processus_venv = host_tests.AgentHostTest._processus_venv
    _arreter = staticmethod(host_tests.AgentHostTest._arreter)
    units = host_tests.AgentHostTest.units
    gestes = host_tests.AgentHostTest.gestes

    test_missing_runner_env_fails_before_any_execution = (
        host_tests.AgentHostTest.test_missing_runner_env_fails_before_any_execution)
    test_systemd_supplies_literal_environment = (
        host_tests.AgentHostTest.test_systemd_supplies_literal_environment)
    test_restart_stops_proves_then_starts = (
        host_tests.AgentHostTest.test_restart_stops_proves_then_starts)
    test_moved_agent_is_skipped_before_restart = (
        host_tests.AgentHostTest.test_moved_agent_is_skipped_before_restart)
    test_stop_bounds_are_validated = (
        host_tests.AgentHostTest.test_stop_bounds_are_validated)
    test_mode_refuses_unsupported_action = (
        host_tests.AgentHostTest.test_mode_refuses_unsupported_action)


class SharedLeaseContractTest(unittest.TestCase):
    """Restart and check share one lease predicate; its window is validated."""

    test_shared_criterion_for_restart_and_check = (
        host_tests.SharedLeasePredicateTest.test_shared_criterion_for_restart_and_check)
    test_bail_window_refuses_invalid_values = (
        host_tests.SharedLeasePredicateTest.test_bail_window_refuses_invalid_values)


if __name__ == '__main__':
    unittest.main()
