# SPDX-License-Identifier: AGPL-3.0-only
"""#11342 (récidive de #10703) : une correction d'un membre fusionnée à la
main sur le paquet (« composition : #N sha », sans enregistrement) n'a jamais
d'instantané. Passé `SNAPSHOT_GRACE`, le tic la laisse au pilote comme une
correction en avant, au lieu de sortir en rc 1 ; une fusion qui ne descend
d'aucune unité composée reste un échec."""
from unittest import mock

from tests.test_3845_paquet_horaire import HEAD, HEAD2, NOW, Base, carrier, ph

BASE = "c" * 40
UNIT = "d" * 40
OTHER = "e" * 40
MANIFEST = ("## Composition (1 unité)\n\n| unité | lot(s) | source | commit | note |\n"
            "|---|---|---|---|---|\n"
            "| 1 | #11298 | `%s` | `%s` | composition |\n" % (UNIT[:12], BASE[:9]))


def frozen(at):
    row = carrier()
    row["freeze"]["declared"]["at_ts"] = at
    return row


class MemberAdvanceTest(Base):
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

    def history(self, parents, ancestors):
        """`parents` : sha -> parents ; `ancestors` : (ancêtre, descendant)."""
        def git(*args, timeout=0):
            if args[:3] == ("rev-list", "--parents", "-n"):
                sha = args[4]
                return ph.Result(0, " ".join([sha, *parents.get(sha, [])]) + "\n")
            if args[:2] == ("merge-base", "--is-ancestor"):
                return ph.Result(0 if tuple(args[2:4]) in ancestors else 1)
            return ph.Result(0)

        def composition(repo, head, name, **kw):
            if head == BASE:
                return MANIFEST
            raise ph.auto.InputError("composition illisible à la tête %s" % head)
        self.enterContext(mock.patch.object(self.ctx, "git", side_effect=git))
        self.enterContext(mock.patch.object(ph.auto, "composition_text",
                                            side_effect=composition))

    def test_member_fix_merged_by_hand_left_to_pilot(self):
        # 62611880785 : fusion de c8c2f0737 (composé) et e99db2f8a (fils de
        # la source 79c4d3e45 de l'unité #11298)
        self.history({HEAD: [BASE, HEAD2], HEAD2: [UNIT]}, {(UNIT[:12], HEAD2)})
        result = ph.publish(self.ctx, frozen(NOW - ph.SNAPSHOT_GRACE - 600))
        self.assertIn("correction en avant", result)
        self.assertIn(BASE[:12], result)
        self.assertEqual(1, len(self.shell.mails))
        self.assertFalse(any(c[1:3] == ["ci", "run"] for c in self.shell.calls))

    def test_merge_of_unrelated_branch_still_fails(self):
        self.history({HEAD: [BASE, OTHER]}, set())
        with self.assertRaisesRegex(ph.HoraireError, "illisible"):
            ph.publish(self.ctx, frozen(NOW - ph.SNAPSHOT_GRACE - 600))


if __name__ == "__main__":
    import unittest
    unittest.main()
