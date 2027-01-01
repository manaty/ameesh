# SPDX-License-Identifier: AGPL-3.0-only
"""#11693 (récidive de #11292) : la borne de la garde d'époque couvre la
réservation de redémarrage.

`check_epoch` lance `pilot_gesture.gate`, qui attend la reprise d'un rôle
réservé à cet hôte au plus `election.RESTART_RESERVE_S` (240 s depuis #4253).
Une borne `EPOCH_CHECK_TIMEOUT` plus courte coupe cette attente : le délai
dépassé sort en `PaquetAutoError`, rc 1 du tic et lot d'empreinte §16
(h-20270101-09, époque 719 → 721 entre les deux tentatives).
"""
from pathlib import Path
import subprocess
import unittest
from unittest import mock

from tests.test_3807_paquet_auto import paquet_auto as auto
from ameesh import election, pilot_gesture

#: import de l'interpréteur du projet, connexion et lectures sous charge
MARGE_S = 30


class EpochCheckTimeoutTest(unittest.TestCase):
    def test_borne_au_dessus_de_la_reservation_de_redemarrage(self):
        self.assertGreaterEqual(auto.EPOCH_CHECK_TIMEOUT,
                                election.RESTART_RESERVE_S + MARGE_S)

    def test_check_epoch_passe_la_borne_a_l_enfant(self):
        with mock.patch.object(auto, 'project_python', return_value='python'), \
             mock.patch.object(auto, 'run_command', return_value=subprocess
                               .CompletedProcess([], 0, b'', b'')) as run, \
             mock.patch.dict(auto.os.environ, {'AMEESH_ROLE': 'composer'}):
            auto.check_epoch(11693, Path('.'))
        self.assertGreater(run.call_args.kwargs['timeout'],
                           election.RESTART_RESERVE_S)

    def test_attente_de_reprise_bornee_par_la_reservation(self):
        # l'attente de `_await_reclaim` ne dépasse pas ce que la réservation
        # laisse : c'est elle, et non plus la borne du sous-processus, qui
        # arrête la garde
        now = [0.0]
        sleeps = []

        def sleep(s):
            sleeps.append(s)
            now[0] += s

        left = election.RESTART_RESERVE_S
        with mock.patch.object(pilot_gesture, '_lineage',
                               return_value={'live': False}), \
             mock.patch('ameesh.role_handover_pg.restart_reservation',
                        return_value={'host': 'h', 'left_s': left}):
            pilot_gesture._await_reclaim(None, 'composeur', 'h',
                                         sleep=sleep, clock=lambda: now[0])
        self.assertAlmostEqual(sum(sleeps), left)
        self.assertLess(sum(sleeps), auto.EPOCH_CHECK_TIMEOUT)


if __name__ == '__main__':
    unittest.main()
