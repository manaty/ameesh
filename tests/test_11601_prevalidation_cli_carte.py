# SPDX-License-Identifier: AGPL-3.0-only
"""#11601 : la prévalidation explicite relit la carte du gel.

Un plan écrit à la main par ``scripts/test-plan.py plan`` sans ``--map``
concluait toujours ``card-missing`` (cas #11595, #11539, #11486, sur une
VM d’agents), alors que l'artefact ``carte`` de la cible était publié et
que la prévalidation automatique du gel le lisait. Sans ``--plan``, la
commande calcule le plan avec ``map_for`` comme le gel. Aucune VM, aucun
réseau : la carte, l'arbre et le run sont remplacés par leurs témoins.
"""
from __future__ import annotations

import argparse
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from ameesh import prevalidation as pv
from ameesh import prevalidation_calls as calls

A = "a" * 40
B = "b" * 40


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    pv.add_parsers(root.add_subparsers(), func=None)
    return root


def args(**over) -> SimpleNamespace:
    values = {"lot": 11601, "sha": A, "plan": "", "host": "vm1", "profile": "",
              "base": "", "repo": "/depot", "canon_repo": "", "canon_commit": B,
              "project": "ameesh", "published_ref": "", "remote": "origin",
              "json": False}
    values.update(over)
    return SimpleNamespace(**values)


REPORT = {"ok": True, "lot": 11601, "sha": A, "modules": ["test_a"],
          "seconds": 1, "host": "vm1", "causes": []}


class PlanOptionnel(unittest.TestCase):
    def test_plan_absent_accepte_par_la_commande(self):
        got = parser().parse_args(["prevalidate", "11601", "--sha", A, "--host", "vm1"])
        self.assertEqual(got.plan, "")


class CarteDuGel(unittest.TestCase):
    def setUp(self):
        self.cleanup = tempfile.mkdtemp(prefix="carte-11601-")
        self.prepared = mock.Mock(path="/arbre/plan.json", tree="/arbre", base=B)
        patches = [
            mock.patch.object(pv, "load_parameters",
                              return_value=(None, SimpleNamespace(plan_script=None))),
            mock.patch.object(pv, "validate", return_value=dict(REPORT)),
            mock.patch.object(pv, "record"),
            mock.patch.object(calls, "_repo_slug", return_value="manaty/ameesh"),
            mock.patch.object(calls, "map_for",
                              return_value=(os.path.join(self.cleanup, "carte.json.gz"),
                                            self.cleanup)),
            mock.patch.object(calls, "prepare", return_value=self.prepared),
            mock.patch.object(calls, "target_base", return_value=B),
            mock.patch("ameesh.work.get", return_value={"id": 11601}),
        ]
        self.mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.validate, self.map_for, self.prepare = (
            self.mocks[1], self.mocks[4], self.mocks[5])

    def run_cli(self, **over) -> int:
        with redirect_stdout(StringIO()):
            return pv.run(None, object(), args(**over))

    def test_sans_plan_la_carte_du_gel_est_passee_au_plan(self):
        self.assertEqual(self.run_cli(), 0)
        self.map_for.assert_called_once_with("manaty/ameesh", "/depot")
        self.assertEqual(self.prepare.call_args.kwargs["map_path"],
                         os.path.join(self.cleanup, "carte.json.gz"))
        got = self.validate.call_args.kwargs
        self.assertEqual((got["plan_path"], got["repo"], got["base"]),
                         ("/arbre/plan.json", "/arbre", B))
        self.prepared.close.assert_called_once_with()
        self.assertFalse(os.path.exists(self.cleanup), "carte téléchargée non nettoyée")

    def test_plan_explicite_inchange(self):
        self.assertEqual(self.run_cli(plan="/a/plan.json", base="c" * 40), 0)
        self.map_for.assert_not_called()
        self.prepare.assert_not_called()
        got = self.validate.call_args.kwargs
        self.assertEqual((got["plan_path"], got["repo"]), ("/a/plan.json", "/depot"))

    def test_arbre_et_carte_nettoyes_meme_sur_refus(self):
        self.validate.side_effect = pv.PrevalidationError("run-red", "rouge")
        self.assertEqual(self.run_cli(), 1)
        self.prepared.close.assert_called_once_with()
        self.assertFalse(os.path.exists(self.cleanup))


if __name__ == "__main__":
    unittest.main()
