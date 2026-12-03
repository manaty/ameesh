# SPDX-License-Identifier: AGPL-3.0-only
"""#9727 — le Docker sans root du compte ne gèle plus le ménage.

Les conteneurs du Docker sans root vivent dans un espace de noms utilisateur
distinct : `/proc/<pid>/{cwd,fd,maps}` est illisible au même uid et le ménage
gardait les worktrees. Le processus n'est plus un doute en soi (descendant du
`rootlesskit` du compte, ou cgroup `docker.service` / `docker-<id>.scope`) ;
mais ses montages sont lus sur la socket Docker du compte et chaque
`Mounts[].Source` compte comme chemin détenu. Socket absente ou illisible :
le doute reste, rien n'est supprimé.
"""
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401
from ameesh.platform import process as P

#: cgroup réel du rootlesskit du compte (unité docker.service de l'utilisateur)
DOCKER_SERVICE = ("/user.slice/user-1001.slice/user@1001.service/app.slice/"
                  "docker.service")


class FakeProc(unittest.TestCase):
    """Un /proc de test : chaque pid a stat/status/comm/cmdline/cgroup."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(P, "PROC", self.tmp.name).start()
        mock.patch.object(P, "_proc_ok", return_value=True).start()
        mock.patch.object(P, "executor_processes", return_value={}).start()
        mock.patch.object(P, "service_managers", return_value=frozenset()).start()

    def proc(self, pid, *, ppid=1, name="ameesh", cgroup="", uid=None):
        root = self.root / str(pid)
        root.mkdir()
        uid = os.getuid() if uid is None else uid
        (root / "status").write_text(
            "Name:\t%s\nState:\tS\nPPid:\t%s\nUid:\t%s\n"
            % (name, ppid, "\t".join([str(uid)] * 4)))
        # champ 3 (état), champ 4 (ppid), puis 18 champs, dont starttime
        (root / "stat").write_text(
            "%s (%s) " % (pid, name)
            + " ".join(["S", str(ppid)] + ["0"] * 17 + ["1234"]))
        (root / "comm").write_text(name + "\n")
        (root / "cmdline").write_bytes(b"/venv/bin/ameesh\0run\0")
        (root / "cgroup").write_text("0::%s\n" % (cgroup or "/user.slice/x.service"))
        (root / "fd").mkdir()

    def scan(self, containers):
        with mock.patch.object(P, "_link", side_effect=PermissionError("non-dumpable")), \
                mock.patch.object(P, "docker_containers", return_value=containers):
            return P.user_paths()

    def scan_error(self, error):
        with mock.patch.object(P, "_link", side_effect=PermissionError("non-dumpable")), \
                mock.patch.object(P, "docker_containers", side_effect=error):
            return P.user_paths()


class RootlessProcessTest(FakeProc):
    def test_a_rootlesskit_tree_without_containers_is_not_a_doubt(self):
        self.proc(10, ppid=1, name="rootlesskit", cgroup=DOCKER_SERVICE)
        self.proc(20, ppid=10, name="containerd-shim")
        self.proc(21, ppid=20, name="containerd")
        procs = self.scan([])
        self.assertEqual(procs.doubt(), "")
        self.assertEqual(procs.unreadable, [])
        self.assertEqual(procs.holders(str(self.root)), [])

    def test_a_foreign_rootlesskit_stays_a_doubt_with_an_empty_docker_list(self):
        """B cx1 #9727 : `rootlesskit` est générique (podman, bricolage) ; sous
        le même uid, il ne prouve pas le démon Docker. Une socket qui répond
        une liste vide ne blanchit pas son descendant."""
        self.proc(10, ppid=1, name="rootlesskit", cgroup="/user.slice/x.service")
        self.proc(20, ppid=10, name="podman", cgroup="/user.slice/x.service")
        procs = self.scan([])
        self.assertIn("20 podman", " ".join(procs.unreadable))
        self.assertIn("process(es) of the user unreadable", procs.doubt())

    def test_a_container_scope_not_listed_stays_a_doubt(self):
        """B cx1 #9727 : un scope `docker-<id>` ne suffit pas si l'API ne
        recense pas ce conteneur (démarré après la liste) : le doute reste."""
        group = "/user.slice/user-1001.slice/docker-abc.scope"
        self.proc(30, ppid=1, name="kind", cgroup=group)
        procs = self.scan([])
        self.assertIn("30 kind", " ".join(procs.unreadable))

    def test_a_container_process_is_matched_by_its_scope_id(self):
        """B cx1 #9727 : un processus reparenté dans le scope d'un conteneur
        RECENSÉ est écarté, même sans ascendant conteneur."""
        group = "/user.slice/user-1001.slice/docker-abc.scope"
        self.proc(31, ppid=1, name="worker", cgroup=group)
        procs = self.scan([{"id": "abc", "pid": 999, "name": "web", "sources": []}])
        self.assertEqual(procs.unreadable, [])
        self.assertEqual(procs.doubt(), "")

    def test_a_mount_under_a_worktree_is_a_holder(self):
        worktree = self.root / "worktree"
        worktree.mkdir()
        self.proc(10, ppid=1, name="rootlesskit", cgroup=DOCKER_SERVICE)
        self.proc(20, ppid=10, name="containerd-shim")
        procs = self.scan([{"pid": 20, "name": "web",
                            "sources": [str(worktree)]}])
        self.assertEqual(procs.doubt(), "")
        self.assertEqual(procs.holders(str(worktree)),
                         ["20 docker:web"])

    def test_a_mount_above_the_worktree_holds_it(self):
        """B cx1 #9727 : un bind d'un ANCÊTRE du worktree le tient aussi
        (`/home/.../work` monté → worktree `work/lot-x`), sinon le processus
        Docker est écarté et le ménage retire lot-x sous le conteneur."""
        work = self.root / "work"
        worktree = work / "lot-x"
        worktree.mkdir(parents=True)
        self.proc(10, ppid=1, name="rootlesskit", cgroup=DOCKER_SERVICE)
        self.proc(20, ppid=10, name="containerd-shim")
        procs = self.scan([{"pid": 20, "name": "web", "sources": [str(work)]}])
        self.assertEqual(procs.holders(str(worktree)), ["20 docker:web"])
        self.assertEqual(procs.holders(str(work)), ["20 docker:web"])
        # le recouvrement s'arrête à la frontière du chemin, pas au préfixe
        self.assertEqual(procs.holders(str(self.root / "work2")), [])

    def test_an_ordinary_path_above_the_worktree_is_not_a_holder(self):
        """B cx1 #9727 : le recouvrement ne vaut que pour un montage — un cwd
        ou un exe au-dessus du worktree ne le retient pas."""
        work = self.root / "work"
        work.mkdir()
        scan = P.UserPaths()
        scan.paths[os.path.realpath(work)] = "42 ameesh"
        self.assertEqual(scan.holders(str(work / "lot-x")), [])
        scan.mounts[os.path.realpath(work)] = "20 docker:web"
        self.assertEqual(scan.holders(str(work / "lot-x")), ["20 docker:web"])

    def test_an_absent_socket_keeps_the_doubt(self):
        self.proc(10, ppid=1, name="rootlesskit", cgroup=DOCKER_SERVICE)
        self.proc(20, ppid=10, name="containerd-shim")
        procs = self.scan(None)
        self.assertTrue(any(row.startswith("20 containerd-shim") for row in procs.unreadable))
        self.assertIn("process(es) of the user unreadable", procs.doubt())

    def test_an_unreadable_socket_keeps_the_doubt(self):
        self.proc(10, ppid=1, name="rootlesskit", cgroup=DOCKER_SERVICE)
        self.proc(20, ppid=10, name="containerd-shim")
        procs = self.scan_error(P.DockerUnavailable("docker socket", "refused"))
        self.assertTrue(any(row.startswith("20 containerd-shim") for row in procs.unreadable))
        self.assertTrue(procs.doubt())

    def test_a_reparented_container_process_is_matched_by_its_container_pid(self):
        # le shim n'a plus rootlesskit pour parent : son cgroup est la preuve,
        # et l'init du conteneur (30) reste dans la chaîne de parents.
        group = "/user.slice/user-1001.slice/docker-abc.scope"
        self.proc(30, ppid=1, name="kind", cgroup=group + "/init.scope")
        self.proc(31, ppid=30, name="containerd",
                  cgroup=group + "/system.slice/containerd.service")
        procs = self.scan([{"pid": 30, "name": "kind", "sources": []}])
        self.assertEqual(procs.doubt(), "")
        self.assertEqual(procs.unreadable, [])

    def test_an_unreadable_socket_is_a_doubt_even_without_a_process(self):
        # un conteneur peut monter un worktree sans qu'aucun processus ne soit
        # lisible ici (uid intérieur) : la socket est la seule preuve.
        procs = self.scan_error(P.DockerUnavailable("docker socket", "refused"))
        self.assertEqual(procs.unreadable, [])
        self.assertIn("docker socket unreadable", procs.doubt())

    def test_a_process_outside_rootless_docker_stays_a_doubt(self):
        self.proc(42, ppid=1, name="ameesh")
        with mock.patch.object(P, "docker_containers", return_value=None):
            with mock.patch.object(P, "_link", side_effect=PermissionError("no")):
                procs = P.user_paths()
        self.assertEqual(len(procs.unreadable), 1)
        self.assertTrue(procs.unreadable[0].startswith("42 ameesh ["))
        self.assertIn("42 ameesh", procs.doubt())

    def test_an_unreadable_process_carries_what_reads_without_root(self):
        """#9727 : le prochain blocage est identifiable après coup — stat
        (comm, ppid, starttime), cgroup et uid restent lisibles sans root."""
        group = "/user.slice/user-1001.slice/ameesh-role-issues.service"
        self.proc(42, ppid=7, name="notify", cgroup=group)
        with mock.patch.object(P, "docker_containers", return_value=None):
            with mock.patch.object(P, "_link", side_effect=PermissionError("no")):
                procs = P.user_paths()
        self.assertEqual(len(procs.unreadable), 1)
        row = procs.unreadable[0]
        self.assertTrue(row.startswith("42 notify ["), row)
        for field in ("comm=notify", "ppid=7", "start=", "cgroup=" + group,
                      "uid=%d" % os.getuid()):
            self.assertIn(field, row)
        self.assertIn(row, procs.doubt())

    def test_a_hidden_stat_leaves_the_pid_and_name(self):
        """#9727 : hidepid refuse `stat` aussi ; le détail reste le pid et le
        nom déjà lus, sans rien inventer."""
        self.proc(42, ppid=7, name="notify")
        (self.root / "42" / "stat").unlink()
        with mock.patch.object(P, "docker_containers", return_value=None):
            with mock.patch.object(P, "_link", side_effect=PermissionError("no")):
                procs = P.user_paths()
        self.assertEqual(procs.unreadable, ["42 notify"])
        self.assertEqual(procs.doubt(),
                         "process(es) of the user unreadable: 42 notify")

    def test_the_holders_doubt_carries_the_same_snapshot(self):
        """#9727 : `platform.holders` (worktree_holders) dit aussi de quoi
        identifier le processus illisible dans l'alerte et le relevé."""
        self.proc(42, ppid=7, name="notify", cgroup="/user.slice/x.service")
        detail = P._doubt_proc(42, os.getuid(), lambda: set())
        self.assertTrue(detail.startswith("42 notify ["), detail)
        self.assertIn("ppid=7", detail)
        self.assertIn("cgroup=/user.slice/x.service", detail)


class DockerSocketTest(unittest.TestCase):
    """La lecture de l'API Docker du compte (socket simulée)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.socket_path = os.path.join(self.tmp.name, "docker.sock")
        Path(self.socket_path).write_text("")
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(P, "_docker_socket_path",
                          return_value=self.socket_path).start()

    def test_a_chunked_body_is_decoded(self):
        payload = b'{"Id":"abc","Names":["/web"]}'
        body = (("%x\r\n" % len(payload)).encode() + payload
                + b"\r\n0\r\n\r\n")
        self.assertEqual(P._dechunk(body), payload)

    def test_running_containers_and_their_mounts_are_read(self):
        def get(_socket, url, _timeout):
            if url == "/containers/json":
                return 200, [{"Id": "abc", "Names": ["/web"]}]
            if url == "/containers/abc/json":
                return 200, {"State": {"Running": True, "Restarting": False,
                                       "Pid": 123},
                             "Mounts": [{"Type": "bind",
                                         "Source": "/home/ameesh/work/wt"},
                                        {"Type": "tmpfs", "Source": ""},
                                        {"Type": "volume",
                                         "Source": "/var/lib/docker/volumes/x/_data"}]}
            raise AssertionError(url)
        with mock.patch.object(P, "_http_json_unix", side_effect=get):
            rows = P.docker_containers()
        self.assertEqual(rows, [{
            "id": "abc", "pid": 123, "name": "web",
            "sources": ["/home/ameesh/work/wt",
                        "/var/lib/docker/volumes/x/_data"]}])

    def inspect(self, detail):
        def get(_socket, url, _timeout):
            if url == "/containers/json":
                return 200, [{"Id": "abc", "Names": ["/web"]}]
            if url == "/containers/abc/json":
                return 200, detail
            raise AssertionError(url)
        with mock.patch.object(P, "_http_json_unix", side_effect=get):
            return P.docker_containers()

    def test_a_confirmed_stopped_container_is_not_read(self):
        rows = self.inspect({
            "State": {"Running": False, "Restarting": False, "Pid": 0},
            "Mounts": [{"Type": "bind", "Source": "/home/ameesh/work/wt"}]})
        self.assertEqual(rows, [])

    def test_an_incomplete_inspect_is_a_doubt_never_a_negative_proof(self):
        """B cx2 #9727 : un inspect partiel ne prouve pas qu'un worktree est
        libre ; tout champ nécessaire manquant ou incohérent garde le doute."""
        running = {"Running": True, "Restarting": False, "Pid": 123}
        cases = {
            "State absent": {"Mounts": []},
            "State not an object": {"State": [], "Mounts": []},
            "Running absent": {"State": {"Pid": 123}, "Mounts": []},
            "Running not boolean": {"State": {"Running": "yes", "Pid": 123},
                                    "Mounts": []},
            "Pid absent": {"State": {"Running": True}, "Mounts": []},
            "running with Pid 0": {"State": {"Running": True, "Pid": 0},
                                   "Mounts": []},
            "stopped with a live Pid": {"State": {"Running": False,
                                                   "Restarting": False,
                                                   "Pid": 123}, "Mounts": []},
            "restarting without a Pid": {"State": {"Running": False,
                                                    "Restarting": True,
                                                    "Pid": 0}, "Mounts": []},
            "Mounts absent": {"State": running},
            "Mounts not a list": {"State": running, "Mounts": {}},
            "mount not an object": {"State": running, "Mounts": ["x"]},
            "mount without type": {"State": running,
                                   "Mounts": [{"Source": "/x"}]},
            "bind without Source": {"State": running,
                                    "Mounts": [{"Type": "bind"}]},
            "bind with a relative Source": {"State": running,
                                            "Mounts": [{"Type": "bind",
                                                        "Source": "work/wt"}]},
            "volume with an empty Source": {"State": running,
                                            "Mounts": [{"Type": "volume",
                                                        "Source": ""}]},
            "unknown mount type": {"State": running,
                                   "Mounts": [{"Type": "weird",
                                               "Source": "/x"}]},
        }
        for label, detail in cases.items():
            with self.subTest(label), self.assertRaises(P.DockerUnavailable):
                self.inspect(detail)

    def test_no_socket_is_no_container(self):
        os.unlink(self.socket_path)
        self.assertIsNone(P.docker_containers())

    def test_a_socket_that_refuses_is_a_doubt(self):
        with mock.patch.object(P, "_http_json_unix",
                               side_effect=P.DockerUnavailable("docker socket", "refused")):
            with self.assertRaises(P.DockerUnavailable):
                P.docker_containers()


if __name__ == "__main__":
    unittest.main()
