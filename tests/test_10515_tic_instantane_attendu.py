# SPDX-License-Identifier: AGPL-3.0-only
"""#10515 (récidive de #10237) : une tête regelée à la main (correction en
avant) dont l'instantané de composition n'est pas encore enregistré attend le
tic suivant pendant `SNAPSHOT_GRACE` ; passé ce délai, ou sans horodatage de
gel, l'absence reste un échec du tic."""
from unittest import mock

from tests.test_3845_paquet_horaire import HEAD, NOW, Base, carrier, ph


def frozen(at):
    row = carrier()
    row["freeze"]["declared"]["at_ts"] = at
    return row


class SnapshotPendingTest(Base):
    def setUp(self):
        super().setUp()
        unreadable = ph.HoraireError("composition de x illisible sur %s" % HEAD[:12])
        for name, value in (("publication_mode", mock.Mock(return_value="strict")),
                            ("merged_head", mock.Mock(return_value=None)),
                            ("ci_status", mock.Mock(return_value={})),
                            ("run_for", mock.Mock(return_value=None)),
                            ("contract_result_at", mock.Mock(side_effect=unreadable))):
            patcher = mock.patch.object(ph, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_fresh_forward_fix_waits_for_its_snapshot(self):
        row = frozen(NOW - 5 * 60)
        result = ph.publish(self.ctx, row)
        self.assertIn("instantané attendu", result)
        self.assertIn("il y a 5 min", result)
        self.assertFalse(any("ci" in call and "run" in call for call in self.shell.calls))

    def test_unreadable_after_grace_still_fails(self):
        row = frozen(NOW - ph.SNAPSHOT_GRACE)
        with self.assertRaisesRegex(ph.HoraireError, "illisible"):
            ph.publish(self.ctx, row)

    def test_unreadable_without_freeze_time_still_fails(self):
        with self.assertRaisesRegex(ph.HoraireError, "illisible"):
            ph.publish(self.ctx, carrier())
