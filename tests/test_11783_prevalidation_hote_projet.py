# SPDX-License-Identifier: AGPL-3.0-only
"""#11783 : défauts de `ameesh work prevalidate` (hôte, refus, projet).

`--host` absent prend le premier hôte déclaré au canon, le refus `no-vm`
nomme les hôtes admis, et `--project` absent prend l'application du lot.
Aucune VM, aucune base : canon, plan et run sont remplacés par leurs témoins.
"""
from __future__ import annotations

import argparse
import json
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
    values = {"lot": 11783, "sha": A, "plan": "/a/plan.json", "host": "vm1",
              "profile": "", "base": "", "repo": "/depot", "canon_repo": "",
              "canon_commit": B, "project": "ameesh", "published_ref": "",
              "remote": "origin", "json": False}
    values.update(over)
    return SimpleNamespace(**values)


REPORT = {"ok": True, "lot": 11783, "sha": A, "modules": ["test_a"],
          "seconds": 1, "host": "vm1", "causes": []}


class RefusNommeLesHotesAdmis(unittest.TestCase):
    def test_refus_no_vm_nomme_l_hote_admis(self):
        with self.assertRaises(pv.PrevalidationError) as caught:
            pv.validate(lot=11783, plan_path="plan.json", head=A,
                        host="ameesh-agents-2",
                        params=SimpleNamespace(hosts=("ameesh-agents-3",)))
        self.assertEqual(caught.exception.cause, "no-vm")
        self.assertIn("ameesh-agents-3", str(caught.exception))
        self.assertIn("ameesh-agents-2", str(caught.exception))

    def test_refus_no_vm_nomme_tous_les_hotes_admis(self):
        with self.assertRaises(pv.PrevalidationError) as caught:
            pv.validate(lot=11783, plan_path="plan.json", head=A,
                        host="pc-smichea",
                        params=SimpleNamespace(
                            hosts=("ameesh-agents-2", "ameesh-agents-3")))
        why = str(caught.exception)
        self.assertIn("ameesh-agents-2", why)
        self.assertIn("ameesh-agents-3", why)


class DefautsDeLaCommande(unittest.TestCase):
    def test_parse_sans_host_ni_project(self):
        got = parser().parse_args(["prevalidate", "11783", "--sha", A])
        self.assertEqual(got.host, "")
        self.assertEqual(got.project, "")

    def test_host_absent_prend_le_premier_hote_du_canon(self):
        params = SimpleNamespace(hosts=("ameesh-agents-3", "ameesh-agents-2"),
                                 plan_script=None)
        with mock.patch.object(pv, "load_parameters",
                               return_value=(None, params)), \
                mock.patch.object(pv, "validate",
                                  return_value=dict(REPORT)) as validate, \
                mock.patch.object(pv, "record"):
            with redirect_stdout(StringIO()):
                code = pv.run(None, None, args(host=""))
        self.assertEqual(code, 0)
        self.assertEqual(validate.call_args.kwargs["host"], "ameesh-agents-3")

    def test_host_explicite_reste_respecte(self):
        params = SimpleNamespace(hosts=("ameesh-agents-3", "ameesh-agents-2"),
                                 plan_script=None)
        with mock.patch.object(pv, "load_parameters",
                               return_value=(None, params)), \
                mock.patch.object(pv, "validate",
                                  return_value=dict(REPORT)) as validate, \
                mock.patch.object(pv, "record"):
            with redirect_stdout(StringIO()):
                code = pv.run(None, None, args(host="ameesh-agents-2"))
        self.assertEqual(code, 0)
        self.assertEqual(validate.call_args.kwargs["host"], "ameesh-agents-2")

    def test_host_absent_sans_hote_declare_refuse_nommement(self):
        params = SimpleNamespace(hosts=(), plan_script=None)
        out = StringIO()
        with mock.patch.object(pv, "load_parameters",
                               return_value=(None, params)), \
                mock.patch.object(pv, "validate") as validate, \
                redirect_stdout(out):
            code = pv.run(None, None, args(host="", json=True))
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["causes"], ["no-vm"])
        self.assertIn("hôte", payload["why"])
        validate.assert_not_called()

    def test_project_absent_prend_l_app_du_lot(self):
        cleanup = tempfile.mkdtemp(prefix="carte-11783-")
        prepared = mock.Mock(path="/arbre/plan.json", tree="/arbre", base=B)
        params = SimpleNamespace(hosts=("vm1",), plan_script=None)
        with mock.patch.object(pv, "load_parameters",
                               return_value=(None, params)) as load_params, \
                mock.patch.object(pv, "validate",
                                  return_value=dict(REPORT)) as validate, \
                mock.patch.object(pv, "record"), \
                mock.patch.object(calls, "_repo_slug", return_value="manaty/ameesh"), \
                mock.patch.object(calls, "map_for",
                                  return_value=(os.path.join(cleanup, "carte.json.gz"),
                                                cleanup)), \
                mock.patch.object(calls, "prepare",
                                  return_value=prepared) as prepare, \
                mock.patch.object(calls, "target_base", return_value=B), \
                mock.patch("ameesh.work.get",
                           return_value={"id": 11783, "app": "nexlink"}):
            with redirect_stdout(StringIO()):
                code = pv.run(None, object(),
                              args(plan="", project="", host="ameesh-agents-3"))
        self.assertEqual(code, 0)
        self.assertEqual(load_params.call_args.args[2], "nexlink")
        self.assertEqual(prepare.call_args.kwargs["project"], "nexlink")
        self.assertEqual(validate.call_args.kwargs["project"], "nexlink")
        self.assertFalse(os.path.exists(cleanup))

    def test_project_explicite_ne_lit_pas_l_app_du_lot(self):
        params = SimpleNamespace(hosts=("vm1",), plan_script=None)
        with mock.patch.object(pv, "load_parameters",
                               return_value=(None, params)) as load_params, \
                mock.patch.object(pv, "validate",
                                  return_value=dict(REPORT)) as validate, \
                mock.patch.object(pv, "record"), \
                mock.patch("ameesh.work.get") as get:
            with redirect_stdout(StringIO()):
                code = pv.run(None, object(), args(project="ameesh",
                                                   host="ameesh-agents-3"))
        self.assertEqual(code, 0)
        self.assertEqual(load_params.call_args.args[2], "ameesh")
        self.assertEqual(validate.call_args.kwargs["project"], "ameesh")
        get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
