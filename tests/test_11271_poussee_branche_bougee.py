# SPDX-License-Identifier: AGPL-3.0-only
"""#11271 — une poussée refusée par le bail n'est pas une panne du composeur.

Constat h-20261227-13 (27/12) : à 22:08, un geste du pilote pousse sur la
branche du paquet #11269 la fusion de la cible (4352a54e) ; à 22:10, le tic
lance la recomposition automatique « cible avancée » avec le bail
`--force-with-lease=…:f35c76d6`. Sa poussée de 22:21 est refusée
`! [rejected] … (stale info)` aux deux essais : `PaquetAutoError`, rc 1, tic
en échec et lot d'empreinte §16 (récidive de #10465). Le tic suivant relit la
branche et repart seul.

Attendu : ce refus sort en `BranchMoved` (`BRANCH_MOVED_RC`) ; le tic le
consigne comme une tentative échouée (reprise inchangée), prévient le pilote
pour information et ne lève pas (ni rc 1 ni empreinte). Un autre refus de
poussée, ou un refus sans bail, reste une panne (rc 1).
"""
from __future__ import annotations

import pathlib
import subprocess
import unittest
from unittest import mock

from tests.test_3807_paquet_auto import paquet_auto as auto
from tests.test_6538_porteur_clos_pendant_tic import FakeShell, hourly

STALE = (
    "To https://github.com/manaty/ameesh.git\n"
    " ! [rejected]            integration/paquet-h-20261227-13 -> "
    "integration/paquet-h-20261227-13 (stale info)\n"
    "error: failed to push some refs to 'https://github.com/manaty/ameesh.git'\n")
REMOTE = (
    " ! [remote rejected] integration/paquet-h-1 -> integration/paquet-h-1 "
    "(fatal error in commit_refs_rules)\n")


def _proc(rc: int, err: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, stdout=b"", stderr=err.encode())


class PushTest(unittest.TestCase):
    def push(self, err: str, lease: str | None):
        with mock.patch.object(auto, "git", return_value=_proc(1, err)), \
                mock.patch("time.sleep"):
            return auto.push_branch(pathlib.Path("."),
                                    "integration/paquet-h-20261227-13",
                                    force_lease=lease)

    def test_bail_perime_est_branch_moved(self):
        with self.assertRaises(auto.BranchMoved) as caught:
            self.push(STALE, "f35c76d6cd9a523ec0b4d8d64d018ed42abd8651")
        self.assertIn("f35c76d6cd9a", str(caught.exception))

    def test_autre_refus_reste_une_panne(self):
        with self.assertRaises(auto.PaquetAutoError) as caught:
            self.push(REMOTE, "f" * 40)
        self.assertNotIsInstance(caught.exception, auto.BranchMoved)

    def test_sans_bail_reste_une_panne(self):
        with self.assertRaises(auto.PaquetAutoError) as caught:
            self.push(STALE, None)
        self.assertNotIsInstance(caught.exception, auto.BranchMoved)

    def test_main_rend_le_code_dedie(self):
        with mock.patch.object(auto, "compose_packet",
                               side_effect=auto.BranchMoved("bougée")):
            code = auto.main(["--name", "banc", "--carrier", "1"])
        self.assertEqual(code, auto.BRANCH_MOVED_RC)
        for other in (0, 1, 2, auto.IN_PROGRESS_RC, auto.PAUSED_RC,
                      auto.COMPOSITION_RED_RC, auto.TARGET_MOVED_RC,
                      auto.CARRIER_CLOSED_RC, auto.PUBLISH_REFUSED):
            self.assertNotEqual(auto.BRANCH_MOVED_RC, other)


class InputShell(FakeShell):
    """FakeShell qui garde aussi l'entrée standard (texte des notes)."""

    def __init__(self, lot):
        super().__init__(lot)
        self.inputs: list[tuple[list[str], str]] = []

    def run(self, cmd, *, cwd=None, input_text=None, timeout=0):
        self.inputs.append((list(cmd), input_text or ""))
        return super().run(cmd, cwd=cwd, input_text=input_text, timeout=timeout)


class HoraireTest(unittest.TestCase):
    def compose(self, rc: int):
        self.shell = InputShell({"id": 11269, "state": "qa"})
        ctx = hourly.Context(
            repo=pathlib.Path("."), target="main", project="ameesh",
            pilot="mesh-design", actor="mesh-design", shell=self.shell,
            python="python3")
        return hourly.after_compose(
            ctx, 11269, "h-20261227-13",
            hourly.Result(rc, "", "paquet-auto : " + STALE),
            hourly.Attempt(hourly.RECOMPOSITION, 1, "f" * 40,
                           run_id=hourly.TARGET_RUN))

    def test_branche_bougee_consignee_sans_lever(self):
        got = self.compose(hourly.auto.BRANCH_MOVED_RC)
        self.assertIn("autre écrivain", got)
        notes = [text for call, text in self.shell.inputs
                 if call[:3] == ["ameesh", "work", "note"]]
        self.assertTrue(any(text.startswith("paquet-horaire: échec recomposition n=1 ")
                            and "rc=%d" % hourly.auto.BRANCH_MOVED_RC in text
                            for text in notes), notes)
        mails = [call for call in self.shell.calls if call[0] == "agent-mail"]
        self.assertTrue(mails)
        self.assertTrue(all("--info" in call for call in mails))
        self.assertFalse([call for call in self.shell.calls
                          if call[:3] == ["ameesh", "work", "fingerprint"]])

    def test_rc_1_reste_une_panne(self):
        with self.assertRaisesRegex(hourly.HoraireError, "paquet-auto rc 1"):
            self.compose(1)


if __name__ == "__main__":
    unittest.main()
