# SPDX-License-Identifier: AGPL-3.0-only
"""#10019 : le doute d'un processus illisible ne bloque plus les autres agents.

Constat : un `git` d'un tour Codex, non dumpable, retenait TOUS les worktrees
prêts de l'hôte (3,9 GiB, alerte disque). La règle fail-closed est conservée
pour l'agent dont le runner est le parent vérifié ; un processus illisible
d'un AUTRE agent ne retient plus le worktree jugé. Un détenteur
constaté (cwd, fd) reste rapporté quel que soit son agent ; un processus hors
service de runner, ou dont la chaîne de parents ne rejoint pas le MainPID
vérifié, reste un doute global. L'unité d'exécuteur peut porter un ancien nom
(alias du registre) : les deux noms sont résolus avant comparaison, et une
résolution impossible garde le doute global (fail-closed).
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401
from ameesh import housekeeping as hk
from ameesh import registry, storage, work
from ameesh.platform import process as P

from .support import PgTestCase
from .test_l73_housekeeping import _Cfg, _age_tree, _git, _repo


def _status(pid: int, ppid: int, name: str) -> str:
    return ("Name:\t%s\nState:\tS\nPPid:\t%d\nUid:\t%s\n"
            % (name, ppid, "\t".join([str(os.getuid())] * 4)))


def _stat(pid: int, ppid: int, start: int = 1234) -> str:
    # champs à partir de l'état : ppid en index 1, starttime en index 19
    return "%d (%s) " % (pid, "x") + " ".join(
        ["S", str(ppid)] + ["0"] * 17 + [str(start)])


class ProcTree:
    """Un /proc minimal : statut, stat, cgroup, comm et argv lisibles."""

    def __init__(self, root: str):
        self.root = Path(root)

    def add(self, pid: int, ppid: int, cgroup: str, name: str = "git",
            argv=("git", "status"), start: int = 1234) -> int:
        base = self.root / str(pid)
        base.mkdir()
        (base / "status").write_text(_status(pid, ppid, name))
        (base / "stat").write_text(_stat(pid, ppid, start))
        (base / "cgroup").write_text("0::%s\n" % cgroup)
        (base / "comm").write_text(name + "\n")
        (base / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        return pid

    def pids(self):
        return sorted(path.name for path in self.root.iterdir() if path.is_dir())


def _identity(pid: int, group: str):
    return P._executor_identity(pid, group)


def _resolver(mapping=None):
    """Un résolveur d'alias de test ; un nom hors table est intraduisible."""
    table = dict(mapping or {"alpha": "alpha", "beta": "beta"})

    def resolve(name):
        if name not in table:
            raise LookupError("unknown agent spelling: %s" % name)
        return table[name]

    return resolve


class RunnerAgentTest(unittest.TestCase):
    """La preuve d'appartenance : cgroup d'unité + MainPID vérifié parent."""

    group = ("/user.slice/user-1001.slice/user@1001.service/ameesh.slice/"
             "ameesh-agents.slice/ameesh-runner-agent@alpha.service")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tree = ProcTree(temporary.name)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(P, "PROC", temporary.name).start()
        mock.patch.object(P, "_proc_ok", return_value=True).start()
        mock.patch.object(P, "DOUBT_RETRIES", 0).start()
        mock.patch.object(P, "service_managers", return_value=frozenset()).start()

    def test_the_unit_under_the_agents_slice_names_the_agent(self):
        self.assertEqual(P._runner_agent(self.group), "alpha")
        self.assertEqual(P._runner_agent(self.group + "/runner/turn-abc"), "alpha")
        self.assertEqual(P._runner_agent(
            "/user.slice/x/ameesh-role-issues.service"), "")
        self.assertEqual(P._runner_agent(""), "")
        # une unité imbriquée plus bas ne prend pas le dessus
        self.assertEqual(P._runner_agent(
            self.group + "/ameesh-runner-agent@beta.service"), "alpha")

    def test_a_descendant_of_the_verified_main_pid_belongs_to_the_agent(self):
        self.tree.add(91, 1, self.group, name="ameesh")
        self.tree.add(92, 91, self.group, name="git")
        identities = {91: _identity(91, self.group)}
        self.assertIsNotNone(identities[91])
        self.assertEqual(P._verified_runner_agent(92, lambda: identities), "alpha")

    def test_an_orphan_or_another_cgroup_proves_nothing(self):
        self.tree.add(91, 1, self.group, name="ameesh")
        self.tree.add(92, 1, self.group, name="git")           # orphelin
        identities = {91: _identity(91, self.group)}
        self.assertEqual(P._verified_runner_agent(92, lambda: identities), "")
        other = ("/user.slice/user-1001.slice/user@1001.service/ameesh.slice/"
                 "ameesh-agents.slice/ameesh-runner-agent@beta.service")
        self.tree.add(93, 91, other, name="git")               # cgroup déplacé
        self.assertEqual(P._verified_runner_agent(93, lambda: identities), "")
        (Path(P.PROC) / "92" / "stat").write_text(_stat(92, 1))
        (Path(P.PROC) / "93" / "cgroup").write_text("0::%s\n" % other)
        self.assertEqual(P._verified_runner_agent(93, lambda: identities), "")

    def test_a_reused_main_pid_proves_nothing(self):
        self.tree.add(91, 1, self.group, name="ameesh", start=9999)
        self.tree.add(92, 91, self.group, name="git")
        stale = {91: ("1234", self.group)}
        self.assertEqual(P._verified_runner_agent(92, lambda: stale), "")


class HoldersAgentScopeTest(unittest.TestCase):
    """`holders` : un processus illisible d'un autre agent ne répond pas."""

    group = ("/user.slice/user-1001.slice/user@1001.service/ameesh.slice/"
             "ameesh-agents.slice/ameesh-runner-agent@alpha.service")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tree = ProcTree(temporary.name)
        self.worktree = Path(temporary.name, "worktree")
        self.worktree.mkdir()
        # le MainPID porte l'interpréteur du runner : son enfant `git` n'est
        # donc pas le « child in its unit » exempté par #5223, et reste un
        # processus illisible à juger.
        self.tree.add(91, 1, self.group, name="ameesh",
                      argv=("/venv/bin/python", "/venv/bin/ameesh", "run"))
        self.tree.add(92, 91, self.group, name="git")
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(P, "PROC", temporary.name).start()
        mock.patch.object(P, "_proc_ok", return_value=True).start()
        mock.patch.object(P, "_psutil", return_value=None).start()
        mock.patch.object(P, "DOUBT_RETRIES", 0).start()
        mock.patch.object(P, "service_managers", return_value=frozenset()).start()
        identities = {91: _identity(91, self.group)}
        mock.patch.object(P, "executor_processes", return_value=identities).start()

        def listing(path):
            if path == temporary.name:
                return ["91", "92"]
            if path == str(Path(temporary.name, "92", "fd")):
                raise PermissionError("non-dumpable")
            return []

        def readlink(path):
            if path.endswith("/92/cwd"):
                raise PermissionError("non-dumpable")
            if path.endswith("/91/cwd"):
                return "/outside"
            raise PermissionError("non-dumpable")

        mock.patch.object(P.os, "listdir", side_effect=listing).start()
        mock.patch.object(P.os, "readlink", side_effect=readlink).start()

    def test_another_agents_unreadable_process_is_not_a_doubt(self):
        self.assertEqual(P.holders(str(self.worktree), agent="beta",
                                   resolve=_resolver()), [])

    def test_the_same_agent_keeps_the_fail_closed_doubt(self):
        with self.assertRaises(P.HoldersUnreadable) as caught:
            P.holders(str(self.worktree), agent="alpha", resolve=_resolver())
        self.assertIn("92", str(caught.exception))

    def test_without_a_resolver_an_other_agent_stays_a_global_doubt(self):
        # #10019 B (#52131) : sans résolution, on ne peut pas prouver que le
        # processus appartient à un autre agent ; le doute reste global.
        with self.assertRaises(P.HoldersUnreadable):
            P.holders(str(self.worktree), agent="beta")

    def test_an_alias_unit_belongs_to_the_same_agent_and_its_other_agent(self):
        # L'unité d'exécuteur porte un ancien nom (alias du registre) ;
        # comparer les noms bruts ferait passer le propre exécuteur de l'agent
        # pour celui d'un autre et lèverait le doute (fail-open).
        alias = self.group.replace("@alpha.service", "@ameesh-dev2.service")
        for pid in ("91", "92"):
            (Path(P.PROC) / pid / "cgroup").write_text("0::%s\n" % alias)
        identities = {91: _identity(91, alias)}
        self.assertIsNotNone(identities[91])
        resolve = _resolver({"ameesh-dev2": "alpha", "alpha": "alpha",
                             "beta": "beta"})
        with mock.patch.object(P, "executor_processes", return_value=identities):
            with self.assertRaises(P.HoldersUnreadable):
                P.holders(str(self.worktree), agent="alpha", resolve=resolve)
            self.assertEqual(P.holders(str(self.worktree), agent="beta",
                                       resolve=resolve), [])

    def test_an_unresolvable_alias_keeps_the_global_doubt(self):
        alias = self.group.replace("@alpha.service", "@ameesh-dev2.service")
        for pid in ("91", "92"):
            (Path(P.PROC) / pid / "cgroup").write_text("0::%s\n" % alias)
        identities = {91: _identity(91, alias)}
        self.assertIsNotNone(identities[91])

        def broken(name):
            raise RuntimeError("registry unreadable")

        with mock.patch.object(P, "executor_processes", return_value=identities):
            with self.assertRaises(P.HoldersUnreadable):
                P.holders(str(self.worktree), agent="beta", resolve=broken)

    def test_an_unknown_agent_keeps_the_global_doubt(self):
        with self.assertRaises(P.HoldersUnreadable):
            P.holders(str(self.worktree))

    def test_an_observed_holder_of_another_agent_still_blocks(self):
        def readlink(path):
            if path.endswith("/92/cwd"):
                return str(self.worktree)
            if path.endswith("/91/cwd"):
                return "/outside"
            raise PermissionError("non-dumpable")

        with mock.patch.object(P.os, "readlink", side_effect=readlink):
            found = P.holders(str(self.worktree), agent="beta",
                              resolve=_resolver())
        self.assertEqual([row["why"] for row in found], ["working directory"])

    def test_the_psutil_fallback_keeps_the_agent_scope(self):
        # #5185 : dans l'exécuteur protégé, psutil refuse sa propre sonde et
        # `holders` repasse par /proc ; le repli doit garder l'agent, sinon le
        # processus Codex non dumpable rebloque tous les worktrees.
        class Denied:
            class AccessDenied(Exception):
                pass

            def Process(self, pid):
                raise self.AccessDenied("protected executor")

        with mock.patch.object(P, "_psutil", return_value=Denied()):
            self.assertEqual(P.holders(str(self.worktree), agent="beta",
                                       resolve=_resolver()), [])
            with self.assertRaises(P.HoldersUnreadable):
                P.holders(str(self.worktree), agent="alpha",
                          resolve=_resolver())

    def test_the_user_paths_scan_carries_the_agent_of_each_doubt(self):
        with mock.patch.object(P, "_zombie", return_value=False), \
                mock.patch.object(P, "_link", side_effect=PermissionError("x")), \
                mock.patch.object(P, "docker_containers", return_value=None), \
                mock.patch.object(P.os, "lstat",
                                  return_value=mock.Mock(st_uid=os.getuid())):
            scan = P.user_paths(resolve=_resolver())
            global_scan = P.user_paths()
        self.assertEqual(len(scan.unreadable), 1)
        self.assertEqual(scan.unreadable_agents, ["alpha"])
        self.assertIn("92", scan.doubt("alpha"))
        self.assertEqual(scan.doubt("beta"), "")
        self.assertIn("92", scan.doubt())
        # sans résolveur, un autre agent ne se blanchit pas : doute global
        self.assertIn("92", global_scan.doubt("beta"))

    def test_an_alias_spelling_in_the_scan_stays_with_its_agent(self):
        scan = P.UserPaths(resolve=_resolver({"ameesh-dev2": "alpha",
                                              "alpha": "alpha", "beta": "beta"}))
        scan.unreadable.append("92 git")
        scan.unreadable_agents.append("ameesh-dev2")
        self.assertIn("92", scan.doubt("alpha"))
        self.assertEqual(scan.doubt("beta"), "")
        # alias intraduisible : le doute redevient global
        unknown = P.UserPaths()
        unknown.unreadable.append("92 git")
        unknown.unreadable_agents.append("ameesh-dev2")
        self.assertIn("92", unknown.doubt("alpha"))

    def test_an_unaligned_scan_keeps_the_global_doubt(self):
        # un relevé dont la liste des agents ne suit pas `unreadable` (bâti à
        # la main, ou par un futur chemin) ne blanchit personne : doute global.
        scan = P.UserPaths()
        scan.unreadable.append("92 git")
        self.assertIn("92", scan.doubt("beta"))

    def test_the_worktree_pass_names_the_worktrees_agent(self):
        seen = []

        def holders(path, allow=(), agent="", resolve=None):
            seen.append((os.path.basename(path), agent))
            return (agent == "alpha", hk.HOLDERS_UNREADABLE if agent == "alpha" else "")

        row = {"id": 1, "path": str(self.worktree), "agent": "alpha", "lot": None,
               "status": "active", "created_ts": time.time() - 3 * 86400}
        store = mock.Mock()
        store.housekeeping.worktrees.return_value = [row]
        with mock.patch.object(hk.storage, "of", return_value=store), \
                mock.patch.object(hk, "worktree_holders", side_effect=holders):
            hk._worktree_pass(object(), "pc", dry_run=True, protected=set(),
                              now=time.time())
        self.assertEqual(seen[0], ("worktree", "alpha"))


class AgentScopedHousekeepingTest(PgTestCase):
    """Le passage réel : le doute d'alpha ne retient pas le lot de beta."""

    group = ("/user.slice/user-1001.slice/user@1001.service/ameesh.slice/"
             "ameesh-agents.slice/ameesh-runner-agent@alpha.service")

    def setUp(self):
        super().setUp()
        for table in ("housekeeping_log", "managed_worktrees", "host_resources"):
            self.db.execute("DELETE FROM " + table)
        sandbox = tempfile.TemporaryDirectory(dir=self.tmp)
        self.addCleanup(sandbox.cleanup)
        self.root = sandbox.name
        system_tmp = os.path.join(self.root, "system-tmp")
        os.mkdir(system_tmp)
        patch = mock.patch.dict(os.environ, AMEESH_SYSTEM_TMP=system_tmp)
        patch.start()
        self.addCleanup(patch.stop)
        self.store = storage.of(self.db).housekeeping
        self.cfgl = _Cfg(self.state)
        self.main = _repo(self.root)
        for agent in ("alpha", "beta"):
            registry.upsert(self.db, agent, harness="codex", host="pc")
        self.policy = hk.Policy(worktree_roots=(self.root,), artifacts=(), deps=False)

    def _ended_worktree(self, agent: str):
        lot = work.add(self.db, title="ended-" + agent, assignee=agent,
                       app="ameesh")["id"]
        path = os.path.join(self.root, "wt-" + agent)
        branch = "lot/%s-%s" % (lot, agent)
        _git("worktree", "add", "-q", path, "-b", branch, cwd=self.main)
        work.close(self.db, lot, abandoned=True)
        self.store.register_worktree(host="pc", path=path,
                                     repo=hk.common_dir(self.main), agent=agent,
                                     lot=str(lot), turn_id="t" * 32,
                                     branch=branch, head="")
        self.db.execute("UPDATE managed_worktrees SET created_at = now() - interval '3 days'"
                        " WHERE path = %s", (path,))
        _age_tree(path, 3 * 86400)
        return path

    def test_the_resolver_reads_a_registry_alias(self):
        # L'unité d'exécuteur porte l'ancien nom ; le résolveur du passage le
        # ramène au primaire, et refuse un nom absent du registre.
        self.db.execute("UPDATE agent_registry SET aliases = ARRAY['ameesh-dev2']"
                        " WHERE name = 'alpha'")
        resolve = hk._worktree_agent_resolver(self.db)
        self.assertEqual(resolve("ameesh-dev2"), "alpha")
        self.assertEqual(resolve("alpha"), "alpha")
        self.assertEqual(resolve("beta"), "beta")
        with self.assertRaises(LookupError):
            resolve("ameesh-unknown")

    def test_another_agents_runner_doubt_does_not_block_this_lot(self):
        alpha = self._ended_worktree("alpha")
        beta = self._ended_worktree("beta")
        doubt = hk.HOLDERS_UNREADABLE + ": 92 git"

        def holders(path, allow=(), agent="", resolve=None):
            return (True, doubt) if agent == "alpha" else (False, "")

        with mock.patch.object(hk, "worktree_holders", side_effect=holders):
            report = hk.run_pass(self.cfgl, self.db, self.policy, host="pc",
                                 actor="test", now=time.time(),
                                 dry_run=True, artifact_scan=False)
        plans = {row["path"]: row for row in report["plan"] if row.get("path")}
        self.assertIn(doubt, plans[alpha]["detail"])
        self.assertNotIn(doubt, plans[beta]["detail"])
        self.assertEqual(plans[alpha]["action"], "attend")


if __name__ == "__main__":
    unittest.main()
