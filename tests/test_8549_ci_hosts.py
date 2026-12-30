# SPDX-License-Identifier: AGPL-3.0-only
"""#8549 — parts d'un paquet pesées par la vitesse de l'hôte et routées par étiquette.

Sur h-10 et h-11 (runs 46263017075, 46269383939), toutes les parts partent à
t0 et les hôtes CI sont saturés ; à estimation égale une part dure 20-25 min
sur ameesh-ci-1 et 30-37 min sur ci-2/ci-3. Avec `AMEESH_CI_HOSTS`, le plan
d'un paquet ou d'une release donne à chaque pilote la même proportion des
places de chaque hôte, pèse ses parts par la vitesse de leur place et publie
l'étiquette d'hôte de chaque part (`<pilote>_hosts`). Sans la variable, ou
hors paquet/release, le plan est celui d'avant. Témoins sans base.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import pathlib
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "tests.yml"
NOW = datetime.datetime(2026, 11, 29, 15, 0, tzinfo=datetime.timezone.utc)


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = _load("test_plan_8549", "test-plan.py")

HOSTS = json.dumps({"ameesh-ci-1": {"runners": 8, "speed": 1.0},
                    "ameesh-ci-2": {"runners": 8, "speed": 0.66},
                    "ameesh-ci-3": {"runners": 8, "speed": 0.66}})


class HostSlotsTest(unittest.TestCase):
    def test_slots_fastest_first(self):
        slots, why = plan.host_slots(HOSTS)
        self.assertEqual(why, "")
        self.assertEqual(len(slots), 24)
        self.assertEqual(slots[:8], [("ameesh-ci-1", 1.0)] * 8)
        self.assertEqual({s for s in slots[8:]}, {("ameesh-ci-2", 0.66), ("ameesh-ci-3", 0.66)})

    def test_empty_is_silent(self):
        self.assertEqual(plan.host_slots(""), ([], ""))
        self.assertEqual(plan.host_slots(None), ([], ""))

    def test_off_is_a_silent_kill_switch(self):
        for raw in ("off", " OFF "):
            with self.subTest(raw=raw):
                self.assertEqual(plan.host_slots(raw), ([], ""))

    def test_unreadable_value_is_refused(self):
        for raw in ("{", "[]", "{}", '{"a": 1}',
                    '{"a\\"]": {"runners": 8, "speed": 1}}',
                    '{"a": {"runners": 0, "speed": 1}}',
                    '{"a": {"runners": true, "speed": 1}}',
                    '{"a": {"runners": 8, "speed": 0}}',
                    '{"a": {"runners": 8, "speed": true}}',
                    '{"a": {"runners": 8, "speed": NaN}}',
                    '{"a": {"runners": 8}}'):
            with self.subTest(raw=raw):
                slots, why = plan.host_slots(raw)
                self.assertEqual(slots, [])
                self.assertIn("AMEESH_CI_HOSTS unreadable", why)


class DealAndSplitTest(unittest.TestCase):
    def test_each_driver_gets_the_same_share_of_each_host(self):
        slots, _ = plan.host_slots(HOSTS)
        dealt = plan.deal_slots(slots, {"psycopg": 12, "psql": 12})
        for driver in ("psql", "psycopg"):
            hosts = [h for h, _ in dealt[driver]]
            self.assertEqual({h: hosts.count(h) for h in hosts},
                             {"ameesh-ci-1": 4, "ameesh-ci-2": 4, "ameesh-ci-3": 4})
            self.assertEqual([s for _, s in dealt[driver]],
                             sorted((s for _, s in dealt[driver]), reverse=True))

    def test_equal_speeds_give_the_previous_split(self):
        weighed = {f"m{i}": float(1 + (i * 7) % 13) for i in range(60)}
        self.assertEqual(plan.split_by_speed(weighed, [1.0] * 6), plan.parts.split(weighed, 6))

    def test_heavier_parts_on_faster_slots(self):
        weighed = {f"m{i}": 10.0 for i in range(120)}
        speeds = [1.0] * 4 + [0.66] * 8
        content = plan.split_by_speed(weighed, speeds)
        self.assertEqual(sorted(m for c in content for m in c), sorted(weighed))
        loads = [sum(weighed[m] for m in c) for c in content]
        self.assertGreater(min(loads[:4]), max(loads[4:]))
        # 1 200 s of work: 100 s per part on a 0.66 slot is ~152 s; weighed,
        # the slowest part ends near 1 200 / (4 + 8 × 0.66) ≈ 129 s
        walls = [load / speed for load, speed in zip(loads, speeds)]
        self.assertLess(max(walls), 140.0)


class MakePlanTest(unittest.TestCase):
    def setUp(self):
        mods = plan.parts.modules()
        contract = plan.read_list(plan.ALWAYS_FILE, mods)
        self.state = {
            "map": {"commit": "c" * 40, "generated": NOW.isoformat(), "age_h": 0.0,
                    "used": True, "problem": "", "stale": False},
            "sure": True, "phase2_safe": True, "lot_safe": True, "phase2_why": "",
            "unsure": [], "untested": [], "unknown_blocks": [], "foundation": [],
            "changed": 1, "always": [], "contract": list(contract),
            "classes": {m: ["P3", ""] for m in mods}}

    def _plan(self, event, **kw):
        # explicit refs: a CI pull request sets GITHUB_BASE_REF/GITHUB_HEAD_REF
        kw.setdefault("base_ref", "")
        kw.setdefault("head_ref", "")
        # Le job `plan` lit `AMEESH_CI_PRIO` dans son environnement : les
        # témoins de routage se placent dans le pool, sauf mention contraire.
        kw.setdefault("priority", True)
        nature = {"version_only": False, "docs_only": False, "why": "", "files": []}
        with mock.patch.object(plan, "classify", return_value=dict(self.state)), \
                mock.patch.object(plan, "nature", return_value=nature):
            return plan.make_plan(event, {}, NOW, contract_policy=None, **kw)

    @staticmethod
    def _modules(p, driver):
        return sorted(m for part in p["parts"][driver] for m in part["modules"])

    def test_package_parts_are_routed_and_keep_every_module(self):
        ref = "refs/heads/integration/paquet-h-20261129-12"
        before = self._plan("push", ref=ref)
        after = self._plan("push", ref=ref, hosts=HOSTS)
        self.assertTrue(after["routing"]["routed"])
        out = plan.outputs(after)
        for driver in ("psql", "psycopg"):
            with self.subTest(driver=driver):
                self.assertEqual(self._modules(after, driver), self._modules(before, driver))
                ps = after["parts"][driver]
                self.assertEqual(len(ps), len(before["parts"][driver]))
                hosts = json.loads(out[f"{driver}_hosts"])
                self.assertEqual(hosts, {str(p["part"]): p["host"] for p in ps})
                # one host per part up to the three hosts: the part count
                # follows the measured weight of the contract (#11557)
                self.assertLessEqual(set(hosts.values()),
                                     {"ameesh-ci-1", "ameesh-ci-2", "ameesh-ci-3"})
                self.assertEqual(len(set(hosts.values())), min(len(ps), 3))
                # the heaviest part at host speed beats equal parts on a slow host
                routed = max(p["estimate_s"] / p["speed"] for p in ps)
                equal = max(p["estimate_s"] for p in before["parts"][driver]) / 0.66
                self.assertLess(routed, equal * 0.9)
        self.assertIn("host routing (#8549, variable), psql", plan.summary(after))

    def test_release_pr_is_routed(self):
        p = self._plan("pull_request", base_ref="main", head_ref="release/1.40", hosts=HOSTS)
        self.assertTrue(p["routing"]["routed"])

    def test_other_runs_keep_equal_parts(self):
        for kw in ({"ref": "refs/heads/lot/1500-x", "hosts": HOSTS},
                   {"ref": "refs/heads/integration/p", "psql_full": True, "hosts": HOSTS},
                   {"ref": "refs/heads/integration/p", "hosts": ""}):
            with self.subTest(kw=kw):
                p = self._plan("push", **kw)
                out = plan.outputs(p)
                for driver, ps in p["parts"].items():
                    self.assertFalse(any("host" in part for part in ps))
                    self.assertEqual(out[f"{driver}_hosts"], "{}")

    def test_committed_hosts_file_is_read_when_the_variable_is_empty(self):
        p = self._plan("push", ref="refs/heads/integration/p",
                       hosts_file=plan.HOSTS_FILE)
        self.assertTrue(p["routing"]["routed"])
        self.assertEqual(p["routing"]["source"], "file")
        hosts = json.loads(plan.outputs(p)["psql_hosts"])
        committed = set(json.loads(plan.HOSTS_FILE.read_text())["hosts"])
        self.assertLessEqual(set(hosts.values()), committed)
        self.assertEqual(len(set(hosts.values())),
                         min(len(p["parts"]["psql"]), len(committed)))

    def test_variable_overrides_the_committed_file(self):
        p = self._plan("push", ref="refs/heads/integration/p", hosts=HOSTS,
                       hosts_file=plan.HOSTS_FILE)
        self.assertTrue(p["routing"]["routed"])
        self.assertEqual(p["routing"]["source"], "variable")

    def test_priority_off_never_weights_even_the_committed_file(self):
        p = self._plan("push", ref="refs/heads/integration/p",
                       hosts_file=plan.HOSTS_FILE, priority=False)
        self.assertIn("priority pool off", p["routing"]["why"])
        self.assertFalse(p["routing"]["routed"])
        for driver, ps in p["parts"].items():
            with self.subTest(driver=driver):
                self.assertFalse(any("host" in part for part in ps))

    def test_off_kill_switch_beats_the_committed_file(self):
        p = self._plan("push", ref="refs/heads/integration/p", hosts="off",
                       hosts_file=plan.HOSTS_FILE)
        self.assertNotIn("routing", p)
        for driver, ps in p["parts"].items():
            with self.subTest(driver=driver):
                self.assertFalse(any("host" in part for part in ps))

    def test_main_push_is_never_routed_off_the_fleet(self):
        # #11077 : la poussée main est hébergée hors pool ; elle ne prend ni
        # étiquette d'hôte ni place de paquet, même interrupteur allumé.
        ref = "refs/heads/main"
        for priority in (True, False):
            p = self._plan("push", ref=ref, hosts=HOSTS, priority=priority)
            self.assertFalse(p["routing"]["routed"])
            self.assertNotIn("calibration", p["routing"])
            for driver, ps in p["parts"].items():
                with self.subTest(driver=driver, priority=priority):
                    self.assertFalse(any("host" in part for part in ps))

    def test_too_few_runners_keep_equal_parts(self):
        few = json.dumps({"ameesh-ci-1": {"runners": 8, "speed": 1.0}})
        p = self._plan("push", ref="refs/heads/integration/p", hosts=few)
        self.assertFalse(p["routing"]["routed"])
        self.assertIn("8 runner(s) for 24 parts", p["routing"]["why"])
        self.assertIn("host routing (#8549): AMEESH_CI_HOSTS: 8 runner(s)", plan.summary(p))

    def test_fallback_plan_has_no_host(self):
        p = plan.fallback_plan("push", "boom", ref="refs/heads/integration/p")
        out = plan.outputs(p)
        self.assertEqual(out["psql_hosts"], "{}")
        self.assertEqual(out["psycopg_hosts"], "{}")


class HostsFileTest(unittest.TestCase):
    def test_committed_file_has_three_hosts_and_24_slots(self):
        spec, why = plan.hosts_from_file(plan.HOSTS_FILE)
        self.assertEqual(why, "")
        slots, why = plan.host_slots(spec)
        self.assertEqual(why, "")
        self.assertEqual(len(slots), 24)
        self.assertEqual({host for host, _ in slots},
                         {"ameesh-ci-1", "ameesh-ci-2", "ameesh-ci-3"})
        # #10064 : le 0,95 de #10060 était faux ; à 0,95, les parts de ci-2
        # (EPYC 7401P, PSI cpu 75,5 %) durent 31,8-38,1 min contre 16,8-25,8
        # sur les EPYC 7402P de ci-1/ci-3. Le quotient « secondes de tests /
        # mur » de #10060 ne mesure pas la vitesse : les tests ralentissent
        # avec l'hôte. Retour à 0,5, la valeur de #10055 ; h-13 montre que 0,95
        # met ci-2 au mur ; ces valeurs sont remesurées quand le placement des
        # VM change (docs/EXPLOITATION.md).
        # #10163 : ci-3 passe sur EPYC 7401P le 09/12 ; à 1,0, ses parts durent
        # 48-57 min (psql 5/12 à l'échéance) contre 24-30 sur ci-1 : 0,5,
        # comme ci-2 sur le même CPU.
        # #10175 : rallumée le 11/12, ci-3 revient sur EPYC 7402P ; à 0,5, ses
        # parts finissent en 10-17 min et l'hôte reste vide (run 48901377181,
        # mur 50 min) : 1,0, comme ci-1.
        # #10361 : h-06 (run 48960060684, sans fenêtre carte, mur 35,1 min)
        # mesure ci-2 à 0,57 et ci-3 à 0,85 de ci-1 ; à 1,0, ci-3 est
        # surchargée.
        # #10385 : rallumée le 12/12, ci-2 revient sur EPYC 7402P ; à 0,57,
        # ses parts durent 15,6-17,6 min contre 28-30 (h-10, run
        # 49034010361) : 0,9.
        # #10571 : le plan recalibre seul depuis le dernier paquet routé
        # (run 49438553069 : ci-1/ci-2 sur 7401P, ci-3 sur 7402P) et ce
        # fichier devient le repli : 0,741 / 0,776 / 1,0.
        expected = {"ameesh-ci-1": 0.741, "ameesh-ci-2": 0.776, "ameesh-ci-3": 1.0}
        for host, speed in slots:
            self.assertEqual(speed, expected[host])

    def test_missing_or_unreadable_file_never_routes(self):
        self.assertEqual(plan.hosts_from_file("/nonexistent/hotes.json"), ("", ""))
        with mock.patch.object(pathlib.Path, "read_text", return_value="{broken"):
            spec, why = plan.hosts_from_file(plan.HOSTS_FILE)
        self.assertEqual(spec, "")
        self.assertIn("unreadable", why)


class WorkflowTest(unittest.TestCase):
    def test_plan_reads_the_variable_and_publishes_the_hosts(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("AMEESH_CI_HOSTS: ${{ vars.AMEESH_CI_HOSTS }}", text)
        self.assertIn("AMEESH_CI_PRIO: ${{ vars.AMEESH_CI_PRIO }}", text)
        for driver in ("psql", "psycopg"):
            self.assertIn(f"{driver}_hosts: ${{{{ steps.plan.outputs.{driver}_hosts }}}}", text)
            line = next(l for l in text.splitlines()
                        if f"{driver}_hosts" in l and l.lstrip().startswith("runs-on:"))
            self.assertIn("github.ref == 'refs/heads/main'", line)


if __name__ == "__main__":
    unittest.main()
