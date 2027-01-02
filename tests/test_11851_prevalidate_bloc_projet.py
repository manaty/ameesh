# SPDX-License-Identifier: AGPL-3.0-only
"""#11851 : prévalidate lit le bloc du projet et résout le commit du canon.

Le bloc `projects.<p>.prevalidation` remplace le bloc global pour ce projet
(#6915, #8098) ; la commande explicite prend le projet de l'application du lot
(#11783) et, sans `--canon-repo`, résout le commit exact dans les canons
configurés plutôt que dans l'arbre du lot (#11851).
"""
from __future__ import annotations

import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from ameesh import prevalidation as pv

from .test_1770_mechanics_prevalidation import MECHANICS, _Repo
from .test_6915_prevalidation_projet import FEDERATION, _document

A = "a" * 40

REPORT = {"ok": True, "lot": 11851, "sha": A, "modules": ["test_a"],
          "seconds": 1, "host": "ameesh-agents-2", "causes": []}


class BlocProjetTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.canon_repo = _Repo(tmp.name, _document(), FEDERATION)
        self.canon_head = self.canon_repo.git("rev-parse", "HEAD")
        self.lot_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.lot_tmp.cleanup)
        self.lot_repo = _Repo(self.lot_tmp.name, MECHANICS, FEDERATION)

    def _args(self, **over):
        values = {"lot": 11851, "sha": A, "plan": "/plan.json", "host": "",
                  "profile": "", "base": "", "repo": self.lot_tmp.name,
                  "canon_repo": "", "canon_commit": self.canon_head,
                  "project": "", "published_ref": "", "remote": "origin",
                  "json": False}
        values.update(over)
        return SimpleNamespace(**values)

    def test_le_bloc_du_projet_l_emporte_sur_le_bloc_global(self):
        _, block = pv.load_parameters(self.canon_repo.root, self.canon_head,
                                      "nexlink")
        self.assertEqual(block.contracts, ("scripts/test-contracts.txt",))
        self.assertEqual(block.hosts, ("ameesh-agents-2", "ameesh-agents-3"))
        self.assertEqual(block.plan_script, "scripts/ameesh-test-plan.py")
        self.assertIsNone(block.parts_script)
        _, global_block = pv.load_parameters(self.canon_repo.root,
                                             self.canon_head, "ameesh")
        self.assertEqual(global_block.contracts, ("tests/parts/toujours.txt",))
        self.assertEqual(global_block.parts_script, "tools/parts.py")

    def test_prevalidate_lot_nexlink_choisit_ses_contrats_et_resout_le_canon(self):
        captured = {}

        def validate(**kwargs):
            captured.update(kwargs)
            return dict(REPORT)

        cfg = SimpleNamespace(canon=self.canon_repo.root, project="ameesh")
        with mock.patch("ameesh.work.get",
                        return_value={"id": 11851, "app": "nexlink"}), \
                mock.patch.object(pv, "validate", side_effect=validate), \
                mock.patch.object(pv, "record"), \
                redirect_stdout(StringIO()):
            code = pv.run(cfg, object(), self._args())
        self.assertEqual(code, 0)
        self.assertEqual(captured["project"], "nexlink")
        self.assertEqual(captured["params"].contracts,
                         ("scripts/test-contracts.txt",))
        self.assertEqual(captured["params"].hosts,
                         ("ameesh-agents-2", "ameesh-agents-3"))
        self.assertEqual(captured["host"], "ameesh-agents-2")
        # le commit complet est résolu dans le canon configuré, pas dans
        # l'arbre du lot qui ne le porte pas
        self.assertEqual(captured["canon_repo"], self.canon_repo.root)
        self.assertEqual(captured["canon_commit"], self.canon_head)


if __name__ == "__main__":
    unittest.main()
