# SPDX-License-Identifier: AGPL-3.0-only
"""#11277 (voie (c), mesh-design 28/12 05:19) : le bureau ne se réveille pas
pour un brief qu'il reçoit en copie à côté du pilote qui porte le geste.

Inventaire des courriers au bureau qui réveillaient une session longue :
- release/staging informatifs : déjà `info` (#10453, `release_cutoff.report`) ;
- résolutions d'alerte d'avatar : `info` (#11277, `_resolve_avatar`) ;
  `decision_pending`/`decision_overdue` : non envoyées (L124) ;
- dépôts d'avatar de constat d'état : `info` (`notify.AVATAR_INFO_TYPES`,
  `_avatar_passive`) ; un avis d'application (#9928) s'adresse à l'humain et
  garde son signal ;
- copies de brief `review_family_paused`/`train_stuck` : `info` tant qu'un
  autre destinataire vivant porte le geste (`DESK_COPY_INFO_TYPES`).
Gardent le réveil : décisions et échéances (le bureau signe par délégation),
gestes root (`vm_adapter_drift`, `host_release_adapter_stalled`), urgences,
critiques, et le bureau seul destinataire (repli).
"""
from __future__ import annotations

import unittest

from ameesh import alert_briefs

BY_NAME = {
    'mesh-design': dict(name='mesh-design', mode='execute', lease_live=True),
    'bureau': dict(name='bureau', mode='execute', lease_live=True),
}


def quiet(alert, names):
    return alert_briefs.quiet_modes(alert, {n: 'text' for n in names}, BY_NAME,
                                    avatar_names=['bureau'])


class DeskCopyQuietTest(unittest.TestCase):
    def test_copie_au_bureau_sans_reveil_le_pilote_garde_le_sien(self):
        for kind in alert_briefs.DESK_COPY_INFO_TYPES:
            with self.subTest(kind=kind):
                modes = quiet({'type': kind}, ['mesh-design', 'bureau'])
                self.assertEqual(set(modes), {'bureau'})
                self.assertEqual(modes['bureau']['payload'], {'info': True})

    def test_bureau_seul_destinataire_garde_le_reveil(self):
        self.assertEqual(quiet({'type': 'train_stuck'}, ['bureau']), {})

    def test_urgence_et_critique_gardent_le_reveil(self):
        names = ['mesh-design', 'bureau']
        self.assertEqual(quiet({'type': 'train_stuck', 'urgent': True}, names), {})
        self.assertNotIn('bureau',
                         quiet({'type': 'train_stuck', 'critical': True}, names))

    def test_geste_root_du_bureau_hors_liste(self):
        self.assertNotIn('host_release_adapter_stalled',
                         alert_briefs.DESK_COPY_INFO_TYPES)
        self.assertNotIn('bureau', quiet(
            {'type': 'host_release_adapter_stalled'}, ['mesh-design', 'bureau']))


if __name__ == '__main__':
    unittest.main()
