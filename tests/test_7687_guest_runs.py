# SPDX-License-Identifier: AGPL-3.0-only
"""#7687 (C5 of #6002): a lending host counts its live guest offload jobs.

A lending host runs jobs offloaded from other hosts. Each job is witnessed
twice: by its `ameesh-offload-shell` process, alive from the SSH session's
start, and by its transient `ameesh-job-<id>.slice`, alive from the first
phase (an orphan). The `guest` runs interface publishes their count in the
host measure, so the automatic drain and the `idle-drained` proof know the
host's runs instead of staying unknown forever (#4147, #4148, #5905); a live
job is never turned into a proven zero.
"""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import canon as canon_mod, config, host_idle, host_release, resources
from ameesh.storage.postgres import hosts as pg_hosts

from .support import REPO, PgTestCase
from .test_l43_perimetre_hote import HOST as CARD_HOST, _Canons, codes, host

NOW = 100000.0

#: where systemd nests an offload job slice in a user manager
USER_BASE = os.path.join("user.slice", "user-1002.slice", "user@1002.service")
#: the installed shell and its forced command (deploy/guest/install.sh)
SHELL_PATH = "/usr/local/lib/ameesh-guest/ameesh-offload-shell"


def write(path: str, text: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def proc_entry(root: str, pid: str, *argv: str) -> str:
    """One fake `/proc/<pid>/cmdline` (NUL-separated argv, as the kernel)."""
    path = os.path.join(root, pid)
    os.makedirs(path)
    with open(os.path.join(path, "cmdline"), "wb") as fh:
        fh.write(b"\0".join(arg.encode() for arg in argv) + b"\0")
    return path


def shell(proc_root: str, pid: int = 4242) -> str:
    """A live offload shell, exactly as the forced command runs it."""
    return proc_entry(proc_root, str(pid), "/usr/bin/python3", "-I",
                      SHELL_PATH, "--config", "/etc/ameesh-guest/offload.json")


def job_slice(root: str, name: str, *, populated: bool | None = True,
              base: str = "") -> str:
    """A fake job slice; `populated=None` leaves `cgroup.events` unreadable."""
    path = os.path.join(root, base, *resources.GUEST_JOB_PARTS, name)
    os.makedirs(path)
    if populated is None:
        # a directory where the file is expected: open() fails whatever the uid
        os.makedirs(os.path.join(path, "cgroup.events"))
    else:
        write(os.path.join(path, "cgroup.events"),
              "populated %d\nfrozen 0\n" % int(populated))
    return path


class GuestJobsTest(unittest.TestCase):
    """Two witnesses of a live job: its offload shell and its populated slice."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "cgroup")
        self.proc = os.path.join(self.tmp.name, "proc")
        os.makedirs(self.root)
        os.makedirs(self.proc)
        # PID 1 makes the fake table a complete one (a table without it is a
        # hidden one: hidepid, a container's own namespace)
        proc_entry(self.proc, "1", "/sbin/init")
        self.addCleanup(self.tmp.cleanup)

    def scan(self) -> int | None:
        return resources.guest_jobs(self.root, proc_root=self.proc)

    # -- the shell covers the job's whole life ------------------------------

    def test_no_job_is_a_known_zero(self):
        self.assertEqual(self.scan(), 0)

    def test_a_shell_is_a_live_job_before_its_first_slice(self):
        # B1/B3 of the review: checkout and the cache-lock wait happen before
        # executor.open(); the shell exists, the slice does not
        shell(self.proc)
        self.assertEqual(self.scan(), 1)

    def test_every_shell_counts(self):
        shell(self.proc, 4242)
        shell(self.proc, 4243)
        self.assertEqual(self.scan(), 2)

    def test_a_process_that_merely_names_the_shell_is_not_one(self):
        # a job's own command line may contain the path: only a whole argument
        # whose basename is the installed shell is a shell
        proc_entry(self.proc, "500", "/bin/sh", "-c",
                   "grep %s /etc/passwd" % SHELL_PATH)
        proc_entry(self.proc, "501", "/usr/bin/python3", "-c",
                   "print('%s')" % SHELL_PATH)
        self.assertEqual(self.scan(), 0)

    # -- the slice covers an orphan whose shell died -------------------------

    def test_a_populated_slice_is_a_live_job_without_a_shell(self):
        job_slice(self.root, "ameesh-job-20261117_054411_1639f9.slice")
        self.assertEqual(self.scan(), 1)

    def test_a_job_slice_in_a_user_manager_counts_too(self):
        job_slice(self.root, "ameesh-job-20261117_054411_1639f9.slice",
                  base=USER_BASE)
        self.assertEqual(self.scan(), 1)

    def test_the_larger_witness_wins(self):
        shell(self.proc)
        job_slice(self.root, "ameesh-job-a.slice")
        self.assertEqual(self.scan(), 1)
        shell(self.proc, 4243)
        self.assertEqual(self.scan(), 2)
        job_slice(self.root, "ameesh-job-b.slice")
        self.assertEqual(self.scan(), 2)
        job_slice(self.root, "ameesh-job-c.slice")
        self.assertEqual(self.scan(), 3)

    def test_an_empty_slice_neither_proves_nor_hides_a_job(self):
        # no age guess: a job between phases is covered by its shell
        job_slice(self.root, "ameesh-job-x.slice", populated=False)
        self.assertEqual(self.scan(), 0)
        shell(self.proc)
        self.assertEqual(self.scan(), 1)

    # -- an unreadable source is never a zero -------------------------------

    def test_a_hidden_process_table_is_unknown(self):
        hidden = os.path.join(self.tmp.name, "hidden")
        proc_entry(hidden, "2", "kthreadd")
        self.assertIsNone(resources.guest_jobs(self.root, proc_root=hidden))

    def test_a_missing_process_table_is_unknown(self):
        self.assertIsNone(resources.guest_jobs(
            self.root, proc_root=os.path.join(self.tmp.name, "no-proc")))

    def test_an_unreadable_cmdline_is_unknown(self):
        os.makedirs(os.path.join(self.proc, "600", "cmdline"))
        self.assertIsNone(self.scan())

    def test_a_process_gone_since_the_listing_is_not_a_hidden_shell(self):
        # #8563: an entry listed then gone (ENOENT) exited; the reading on
        # ameesh-agents-3 turned unknown after each job because of it
        os.makedirs(os.path.join(self.proc, "601"))
        self.assertEqual(self.scan(), 0)

    def test_a_process_exiting_during_the_read_is_not_a_hidden_shell(self):
        # #8563: a /proc entry whose task is being reaped reads ESRCH
        self._failing_cmdline(ProcessLookupError(3, "No such process"))
        self.assertEqual(self.scan(), 0)

    def test_a_refused_cmdline_stays_unknown(self):
        # #8563: only a vanished process is skipped; a refusal may hide one
        self._failing_cmdline(PermissionError(13, "Permission denied"))
        self.assertIsNone(self.scan())

    def test_a_gone_process_keeps_a_live_shell_counted(self):
        shell(self.proc)
        os.makedirs(os.path.join(self.proc, "601"))
        self.assertEqual(self.scan(), 1)

    def _failing_cmdline(self, error: OSError) -> None:
        proc_entry(self.proc, "602", "sleep")
        target = os.path.join(self.proc, "602", "cmdline")
        real_open = open

        def fake_open(path, *args, **kwargs):
            if path == target:
                raise error
            return real_open(path, *args, **kwargs)

        patcher = mock.patch("builtins.open", fake_open)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_unreadable_user_slice_is_unknown(self):
        # cx2's probe: a `user.slice` that cannot be listed used to vanish and
        # let the scan return a false zero
        write(os.path.join(self.root, "user.slice"), "")
        self.assertIsNone(self.scan())

    def test_a_positive_shell_count_survives_an_unreadable_cgroup_tree(self):
        shell(self.proc)
        write(os.path.join(self.root, "user.slice"), "")
        self.assertEqual(self.scan(), 1)

    def test_an_unreadable_slice_is_unknown(self):
        job_slice(self.root, "ameesh-job-x.slice", populated=None)
        self.assertIsNone(self.scan())
        shell(self.proc)  # the positive count is kept: the drain needs it
        self.assertEqual(self.scan(), 1)

    def test_a_container_process_table_cannot_witness_the_host(self):
        # a runner in a container sees its own /proc: a zero there would hide
        # every guest job of the host, so the measure stays unknown
        shell(self.proc)
        with mock.patch.object(resources.platform, "in_container", return_value=True):
            self.assertIsNone(resources.guest_jobs(self.root))
            self.assertEqual(
                resources.guest_jobs(self.root, proc_root=self.proc), 1)

    def test_slices_of_another_kind_are_ignored(self):
        parent = os.path.join(self.root, *resources.GUEST_JOB_PARTS)
        os.makedirs(parent)
        os.makedirs(os.path.join(parent, "ameesh-job-x.scope"))
        os.makedirs(os.path.join(parent, "ameesh-runner@x.service"))
        write(os.path.join(parent, "ameesh-job-file.slice"), "")
        self.assertEqual(self.scan(), 0)

    # -- the measure and the installed guest stay in step --------------------

    def test_the_reading_publishes_the_count(self):
        order = []

        def count():
            order.append("jobs")
            return 3

        def shell():
            order.append("shell")
            return "ab" * 32, 2

        with mock.patch.object(resources, "guest_jobs", side_effect=count), \
                mock.patch.object(resources, "guest_shell_measure",
                                  side_effect=shell), \
                mock.patch.object(resources, "runner_cgroups", return_value=[]):
            out = resources.sample("vm", now=NOW)
        self.assertEqual(out["guest_jobs"], 3)
        # #8553 (B de cx2): the same reading carries the installed shell
        self.assertEqual(out["guest_shell"], "ab" * 32)
        # #9585: and the protocol it speaks, from the same file read
        self.assertEqual(out["guest_shell_protocol"], 2)
        # #8553 (B de cx2 sur 9dec45c6): the digest is read before the count,
        # so a job started under the old shell before an install is seen by
        # the count that follows; the other order could pair a fresh count
        # with the new digest across an install.
        self.assertEqual(order, ["shell", "jobs"])

    def test_the_installed_shell_digest_is_the_file_content(self):
        # #8553 (B de cx2): the proof is the file itself, not a version word
        path = write(os.path.join(self.tmp.name, "install", "ameesh-offload-shell"),
                     "the shell\n")
        self.assertEqual(resources.guest_shell_digest(path),
                         __import__("hashlib").sha256(b"the shell\n").hexdigest())
        # no installed shell: an empty string, never None (not "unknown")
        self.assertEqual(resources.guest_shell_digest(self.root + "-absent"), "")
        # unreadable: unknown, so a drain never turns it into a zero
        self.assertIsNone(resources.guest_shell_digest(self.tmp.name))
        with mock.patch.object(resources.platform, "in_container", return_value=True):
            self.assertIsNone(resources.guest_shell_digest())

    def test_the_protocol_comes_from_the_same_read_as_the_digest(self):
        # #9585: an install between the digest and the protocol must not pair
        # the old shell with the new protocol; one read answers both.
        path = write(os.path.join(self.tmp.name, "install", "ameesh-offload-shell"),
                     "SHELL_PROTOCOL = 2\nrest\n")
        digest, protocol = resources.guest_shell_measure(path)
        self.assertEqual(digest, __import__("hashlib").sha256(
            b"SHELL_PROTOCOL = 2\nrest\n").hexdigest())
        self.assertEqual(protocol, 2)
        self.assertEqual(resources.guest_shell_protocol(path), 2)
        # a shell from before the lease declares no protocol; never guessed
        old = write(os.path.join(self.tmp.name, "old", "ameesh-offload-shell"),
                    "the N-1 shell\n")
        self.assertEqual(resources.guest_shell_protocol(old), None)
        # absent or unreadable: unknown, never the current protocol
        self.assertIsNone(resources.guest_shell_protocol(self.root + "-absent"))
        self.assertIsNone(resources.guest_shell_protocol(self.tmp.name))

    def test_the_installed_shell_path_is_the_installs_one(self):
        self.assertEqual(resources.GUEST_SHELL_PATH, SHELL_PATH)

    def test_the_shell_marker_is_the_installed_one(self):
        # a rename in the install would make every real host prove a false zero
        for path in ("deploy/guest/install.sh",
                     "deploy/mise-a-jour/guest-runtime.py"):
            with open(os.path.join(REPO, path), encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn(resources.GUEST_SHELL, text, path)

    def test_the_release_shell_speaks_the_lease_protocol(self):
        # #9585: the digest tolerance is only safe while this release's shell
        # speaks at least the lease protocol; a breaking change raises
        # `LEASE_PROTOCOL` (a plain bump of `SHELL_PROTOCOL` is not enough).
        from ameesh.platform import offload_shell
        self.assertGreaterEqual(offload_shell.SHELL_PROTOCOL,
                                offload_shell.LEASE_PROTOCOL)

    def test_the_slice_names_are_the_shell_ones(self):
        from ameesh.platform import offload_shell
        name, _scope = offload_shell.unit_names("20261117-054411-1639f9")
        self.assertTrue(name.startswith(resources.GUEST_JOB_PREFIX))
        self.assertTrue(name.endswith(resources.GUEST_JOB_SUFFIX))
        self.assertEqual(os.path.dirname(resources.slice_path(name)),
                         os.path.join(*resources.GUEST_JOB_PARTS))


def reading(**extra):
    out = dict(sampled_ts=NOW, turns_in_progress=0, cpu_count=8,
               mem_total_bytes=16000, mem_available_bytes=12000, app_cpu=0.25,
               cgroup={'container': False, 'limits_readable': True})
    out.update(extra)
    return out


def footprint(guest_jobs="absent", *, sampled_ts=NOW, runs_declared=None):
    """An idle burst footprint, as `host_idle.project` builds it."""
    current = reading()
    if guest_jobs != "absent":
        current["guest_jobs"] = guest_jobs
    if sampled_ts != NOW:
        current["sampled_ts"] = sampled_ts
    agent = dict(name='worker', host='vm', status='idle', lease_live=True,
                 session_lot_state=None, actionable_lots=0, unread=0,
                 passive_unread=0, status_since_ts=7000, last_turn_ts=7000)
    history = [dict(current, sampled_ts=t) for t in range(7600, int(NOW) + 1, 60)]
    if sampled_ts != NOW:
        history = []
    return host_idle.project(current, history, [agent], [], now=NOW,
                             runs_declared=runs_declared)


def blockers(out):
    control = {"host": "vm", "requested_ts": NOW - 600}
    cfg = config.Config(resource_interval=60, host_release_settle=1,
                        host_release_drain_bound=3600)
    out = dict(out, baseline_guard=False)
    return (host_release.auto_drain_blocker(out, None, hook="/hook"),
            host_release.release_blocker(control, [], reading(sampled_ts=NOW - 10),
                                         footprint=out, cfg=cfg, now=NOW))


class ProjectionTest(unittest.TestCase):
    """`runs` is an observation: only a fresh, typed count is a zero."""

    def test_a_fresh_zero_is_a_known_zero(self):
        out = footprint(0, runs_declared=("guest", "Host card"))
        self.assertEqual(out['state'], 'idle')
        self.assertEqual(out['runs'], 0)
        self.assertEqual(host_release.runs_evidence(out),
                         (True, 0, "runs_interface: guest (Host card)"))
        self.assertEqual(blockers(out), (None, None))

    def test_live_jobs_block_the_drain_and_the_release(self):
        out = footprint(2, runs_declared=("guest", "Host card"))
        self.assertEqual(out['runs'], 2)
        drain, release = blockers(out)
        self.assertTrue(drain.startswith("2 declared run(s)"), drain)
        self.assertTrue(release.startswith("2 declared run(s)"), release)

    def test_a_missing_count_stays_unknown(self):
        out = footprint("absent", runs_declared=("guest", "Host card"))
        self.assertIsNone(out['runs'])
        self.assertIn("aucune mesure fraîche", out['runs_source'])
        drain, release = blockers(out)
        self.assertTrue(drain.startswith("declared runs unknown"), drain)
        self.assertTrue(release.startswith("declared runs unknown"), release)

    def test_a_stale_reading_stays_unknown(self):
        out = footprint(0, sampled_ts=NOW - 3600,
                        runs_declared=("guest", "Host card"))
        self.assertIsNone(out['runs'])
        self.assertIn("aucune mesure fraîche", out['runs_source'])

    def test_an_ill_typed_or_negative_count_stays_unknown(self):
        for count in (True, False, -1, 1.0, "0", [0]):
            with self.subTest(count=count):
                out = footprint(count, runs_declared=("guest", "Host card"))
                self.assertIsNone(out['runs'])

    def test_none_ignores_the_guest_measure(self):
        # a `none` card is refused on a lending host by the canon; when one
        # reaches the projection, it keeps its own declared zero (the
        # `runs_interface` precedence never downgrades a `guest` card)
        out = footprint(3, runs_declared=("none", "Host card"))
        self.assertEqual(out['runs'], 0)

    def test_an_undeclared_host_keeps_the_placeholder_source(self):
        out = footprint(0, runs_declared=None)
        self.assertFalse(host_release.runs_evidence(out)[0])
        self.assertIn("aucune interface", out['runs_source'])

    def test_a_lending_host_without_the_interface_stays_unknown(self):
        out = footprint(0, runs_declared=(host_idle.RUNS_LENDING, "Host card"))
        self.assertFalse(host_release.runs_evidence(out)[0])
        self.assertIn("travaux déportés non comptés", out['runs_source'])


def canon_of(*values, title="vm"):
    return NS(hosts=[NS(title=title, policy=NS(runs_interface=v)) for v in values])


class InterfaceTest(unittest.TestCase):
    """Which interface a host declares, and what may not downgrade it."""

    def declared(self, values=(), configured=None):
        cfg = config.Config(runs_interfaces={CARD_HOST: configured}
                            if configured else {})
        return host_idle.runs_interface(cfg, [canon_of(*values, title=CARD_HOST)],
                                        CARD_HOST)

    def test_a_guest_card_declares_the_count(self):
        self.assertEqual(self.declared(("guest",)),
                         (host_idle.RUNS_GUEST, "Host card"))

    def test_the_configuration_adds_guest(self):
        self.assertEqual(self.declared((), "guest"),
                         (host_idle.RUNS_GUEST, "configuration"))
        self.assertEqual(self.declared(("none",), "guest"),
                         (host_idle.RUNS_GUEST, "configuration"))

    def test_a_guest_card_is_never_downgraded_to_none(self):
        self.assertEqual(self.declared(("guest",), "none"),
                         (host_idle.RUNS_GUEST, "Host card"))

    def test_a_guest_card_beside_another_one_declares_nothing(self):
        for other in ("none", host_idle.RUNS_LENDING):
            with self.subTest(other=other):
                self.assertEqual(self.declared(("guest", other)), (None, None))

    def test_the_configuration_resolves_a_lending_card_to_guest_or_not(self):
        self.assertEqual(self.declared((host_idle.RUNS_LENDING,), "guest"),
                         (host_idle.RUNS_GUEST, "configuration"))
        self.assertEqual(self.declared((host_idle.RUNS_LENDING,)),
                         (host_idle.RUNS_LENDING, "Host card"))
        self.assertEqual(self.declared((host_idle.RUNS_LENDING,), "none"),
                         (host_idle.RUNS_LENDING, "Host card"))

    def test_an_invalid_card_refuses_even_beside_a_guest_one(self):
        self.assertEqual(self.declared(("guest", host_idle.RUNS_INVALID)),
                         (None, None))
        self.assertEqual(self.declared((host_idle.RUNS_INVALID,), "guest"),
                         (None, None))


class CanonTest(_Canons, unittest.TestCase):
    """The Host card: `guest` is the only counting interface of a lender."""

    def load(self, value: str | None, *, lending=True, name="t"):
        extra = ("  runs_interface: %s\n" % value) if value else ""
        if lending:
            extra += ("  lend:\n    cpu_max: 2\n    memory_max: 9GiB\n"
                      "    disk_max: 40GiB\n")
        text = host("bob", harnesses=("codex",), resources_yaml=extra)
        return canon_mod.load(self.acme(name=name, host_text=text), default=False)

    def check(self, value, *, lending=True, name="t"):
        loaded = self.load(value, lending=lending, name=name)
        found = canon_mod.validate(loaded)
        return (loaded.host(CARD_HOST).policy.runs_interface,
                "host-policy-invalid" in codes(found, canon_mod.ERROR),
                any("lending host" in f.message for f in found))

    def test_guest_is_accepted_on_a_lending_card(self):
        self.assertEqual(self.check("guest", name="g1"), ("guest", False, False))
        self.assertIsNotNone(self.load("guest", name="g2").host(CARD_HOST).policy.lend)

    def test_none_is_refused_on_a_lending_card_and_kept_lending(self):
        interface, error, lending_message = self.check("none")
        self.assertEqual(interface, host_idle.RUNS_LENDING)
        self.assertTrue(error)
        self.assertTrue(lending_message)

    def test_a_lending_card_without_the_key_stays_lending(self):
        self.assertEqual(self.check(None), (host_idle.RUNS_LENDING, False, False))

    def test_an_invalid_value_is_kept_invalid(self):
        self.assertEqual(self.check("journal"),
                         (host_idle.RUNS_INVALID, True, False))

    def test_an_unknown_value_is_refused_on_a_plain_host_too(self):
        self.assertEqual(self.check("journal", lending=False),
                         (host_idle.RUNS_INVALID, True, False))


class StorageTest(PgTestCase):
    """The count travels with the reading, and the supervisor may read it."""

    def test_guest_jobs_roundtrips_with_the_reading(self):
        store = pg_hosts.Hosts(self.db)
        store.record({"host": "vm-guest", "guest_jobs": 2})
        self.assertEqual(store.latest("vm-guest")["guest_jobs"], 2)
        store.record({"host": "vm-guest"})
        self.assertIsNone(store.latest("vm-guest")["guest_jobs"])

    def test_the_installed_shell_digest_roundtrips_with_the_reading(self):
        # #8553 (B de cx2): the drain reads the digest from the same sample
        store = pg_hosts.Hosts(self.db)
        store.record({"host": "vm-guest", "guest_shell": "cd" * 32})
        self.assertEqual(store.latest("vm-guest")["guest_shell"], "cd" * 32)
        store.record({"host": "vm-guest"})
        self.assertIsNone(store.latest("vm-guest")["guest_shell"])

    def test_the_installed_shell_protocol_roundtrips_with_the_reading(self):
        # #9585: the drain tolerates a neighbouring release's shell from the
        # protocol of the same reading; a reading without it leaves NULL.
        store = pg_hosts.Hosts(self.db)
        store.record({"host": "vm-guest", "guest_shell": "cd" * 32,
                      "guest_shell_protocol": 2})
        latest = store.latest("vm-guest")
        self.assertEqual(latest["guest_shell_protocol"], 2)
        store.record({"host": "vm-guest", "guest_shell": "cd" * 32})
        self.assertIsNone(store.latest("vm-guest")["guest_shell_protocol"])

    def test_a_job_started_before_the_install_is_in_the_same_reading(self):
        # B #49330 (cx2) : le croisement précis. L'ancienne coquille lance son
        # job entre la lecture de l'empreinte et celle du compte, puis
        # `install.sh` pose la coquille de cette release. L'empreinte est lue
        # la première : le compte qui suit voit le job, le relevé le porte, et
        # le drain le refuse. Dans l'ordre inverse, le relevé aurait dit
        # « zéro job + nouvelle empreinte ».
        digest = "ab" * 32
        state = {"job": False}

        def read_shell():
            state["job"] = True             # the old job starts...
            return digest, 2                # ...then install.sh replaces the shell

        with mock.patch.object(resources, "guest_shell_measure",
                               side_effect=read_shell), \
                mock.patch.object(resources, "guest_jobs",
                                  side_effect=lambda: 1 if state["job"] else 0), \
                mock.patch.object(resources, "runner_cgroups", return_value=[]):
            reading = resources.sample("vm-guest", now=NOW)
        self.assertEqual(reading["guest_shell"], digest)
        self.assertEqual(reading["guest_shell_protocol"], 2)
        self.assertEqual(reading["guest_jobs"], 1)
        pg_hosts.Hosts(self.db).record(reading)
        from ameesh import storage
        from ameesh.storage import interface as storage_interface
        with self.assertRaises(storage_interface.GuestDrainDeferred) as caught:
            storage.of(self.db).host_lifecycle.drain("vm-guest", actor="test")
        self.assertIn("live guest job", str(caught.exception))

    def test_the_supervisor_contract_includes_guest_jobs(self):
        with open(os.path.join(REPO, "deploy", "sql", "role-superviseur.sql"),
                  encoding="utf-8") as fh:
            sql = re.sub(r"--[^\n]*", "", fh.read())
        block = re.search(r"\('host_resources', ARRAY\[(.*?)\]\)", sql, re.S).group(1)
        self.assertIn("guest_jobs", set(re.findall(r"'(\w+)'", block)))
        # #8553: the digest is readable by the supervisor too, not a secret
        self.assertIn("guest_shell", set(re.findall(r"'(\w+)'", block)))
        # #9585: so is the protocol, a number, from the same reading
        self.assertIn("guest_shell_protocol", set(re.findall(r"'(\w+)'", block)))

    def test_the_migration_is_additive(self):
        with open(os.path.join(REPO, "src", "ameesh", "migrations",
                               "0589_guest_jobs.sql"), encoding="utf-8") as fh:
            sql = re.sub(r"--[^\n]*", "", fh.read()).lower()
        statements = [s.strip() for s in sql.split(";") if s.strip()]
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].startswith(
            "alter table host_resources add column if not exists guest_jobs"), statements)


if __name__ == "__main__":
    unittest.main()
