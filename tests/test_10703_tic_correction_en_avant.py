# SPDX-License-Identifier: AGPL-3.0-only
"""#10703 (récidive de #10515) : une correction en avant poussée à la main sur
un paquet et regelée n'a jamais d'instantané de composition. Passé
`SNAPSHOT_GRACE`, le tic la laisse au pilote (note et courrier une fois par
tête) au lieu de sortir en rc 1 ; une tête sans composition lisible en amont,
ou une fusion, reste un échec."""
from unittest import mock

from tests.test_3845_paquet_horaire import HEAD, HEAD2, NOW, Base, carrier, ph

BASE = "c" * 40


def frozen(at, notes=()):
    row = carrier(notes=notes)
    row["freeze"]["declared"]["at_ts"] = at
    return row


class ForwardFixTest(Base):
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

    def history(self, parents, readable):
        """`parents` : sha -> liste de parents ; `readable` : têtes composées."""
        def git(*args, timeout=0):
            if args[:3] == ("rev-list", "--parents", "-n"):
                sha = args[4]
                return ph.Result(0, " ".join([sha, *parents.get(sha, [])]) + "\n")
            return ph.Result(0)

        def composition(repo, head, name, **kw):
            if head in readable:
                return "## Composition\n"
            raise ph.auto.InputError("composition illisible à la tête %s" % head)
        self.enterContext(mock.patch.object(self.ctx, "git", side_effect=git))
        self.enterContext(mock.patch.object(ph.auto, "composition_text",
                                            side_effect=composition))

    def test_forward_fix_after_grace_left_to_pilot_once(self):
        self.history({HEAD: [HEAD2], HEAD2: [BASE]}, {BASE})
        row = frozen(NOW - ph.SNAPSHOT_GRACE - 600)
        result = ph.publish(self.ctx, row)
        self.assertIn("correction en avant", result)
        self.assertIn(BASE[:12], result)
        notes = [c for c in self.shell.calls if c[1:3] == ["work", "note"]]
        self.assertEqual(1, len(notes))
        self.assertTrue(notes[0][4].startswith(ph.MARK_FORWARD + HEAD))
        self.assertEqual(1, len(self.shell.mails))
        self.assertFalse(any(c[1:3] == ["ci", "run"] for c in self.shell.calls))
        # tic suivant : marque présente, ni note ni courrier de plus
        again = frozen(NOW - ph.SNAPSHOT_GRACE - 600, notes=[notes[0][4]])
        self.shell.calls.clear()
        ph.publish(self.ctx, again)
        self.assertFalse(any(c[1:3] == ["work", "note"] for c in self.shell.calls))
        self.assertEqual(1, len(self.shell.mails))

    def test_undelivered_mail_leaves_no_mark_and_retries(self):
        """B cx2/dev3 : courrier non livré, aucune marque ; le tic suivant
        réessaie."""
        self.history({HEAD: [HEAD2], HEAD2: [BASE]}, {BASE})
        row = frozen(NOW - ph.SNAPSHOT_GRACE - 600)
        with mock.patch.object(self.ctx, "mail", return_value=False) as mail:
            result = ph.publish(self.ctx, row)
            self.assertIn("correction en avant", result)
            self.assertFalse(any(c[1:3] == ["work", "note"] for c in self.shell.calls))
            ph.publish(self.ctx, row)
            self.assertEqual(2, mail.call_count)

    def test_merge_above_composition_still_fails(self):
        self.history({HEAD: [BASE, HEAD2]}, {BASE})
        with self.assertRaisesRegex(ph.HoraireError, "illisible"):
            ph.publish(self.ctx, frozen(NOW - ph.SNAPSHOT_GRACE - 600))

    def test_no_readable_composition_upstream_still_fails(self):
        self.history({HEAD: [HEAD2], HEAD2: [BASE]}, set())
        with self.assertRaisesRegex(ph.HoraireError, "illisible"):
            ph.publish(self.ctx, frozen(NOW - ph.SNAPSHOT_GRACE - 600))


if __name__ == "__main__":
    import unittest
    unittest.main()
