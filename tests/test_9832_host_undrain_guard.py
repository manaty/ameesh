# SPDX-License-Identifier: AGPL-3.0-only
"""#9832: `host undrain` has the same authority as `host drain`.

The manual return accepted an explicit actor without checking its role, while
`drain` and `hosts --hold` refuse every session that is neither a human, an
orchestrator nor a design agent. The automatic return (`--for`, the VM
adapter, `reconcile`) does not go through this entry and is unchanged.
"""
import contextlib
import io
from unittest import mock

from ameesh import db as db_mod, host_lifecycle, host_release, registry, storage
from .support import PgTestCase


class HostUndrainGuardTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_lifecycle,host_resources CASCADE")
        self.api = storage.of(self.db)
        registry.upsert(self.db, "dev", harness="codex", host="source",
                        cwd="/work/source")
        self.lease = registry.claim(self.db, "dev", "runner", ttl_seconds=300)
        self.api.hosts.record({"host": "source", "gate_state": "available"})
        self.api.host_lifecycle.drain("source", actor="human:op",
                                      critical=("dev",))

    def run_cli(self, argv, corrector):
        real_connect = db_mod.connect

        def connect(_cfg):
            return real_connect(self.cfg)

        with mock.patch.object(host_lifecycle.config, "load",
                               return_value=self.cfg), \
                mock.patch.object(host_lifecycle.db_mod, "connect",
                                  side_effect=connect), \
                mock.patch.object(host_lifecycle.work, "corrector",
                                  side_effect=corrector):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = host_lifecycle.main(argv)
        return code, out.getvalue()

    def test_an_explicit_agent_actor_is_refused_and_nothing_is_requested(self):
        with self.assertRaises(ValueError) as caught:
            host_lifecycle.undrain(self.cfg, self.db, "source",
                                   actor="mty-amh-impl-05")
        self.assertEqual(str(caught.exception),
                         "undrain: an explicit actor is a human (human:<id>)")
        row = self.api.host_lifecycle.get("source")
        self.assertEqual(row["mode"], "draining")
        self.assertIsNone(row.get("return_requested_ts"))

    def test_the_refusal_is_the_same_as_drain(self):
        with self.assertRaises(ValueError) as undrain_caught:
            host_lifecycle.undrain(self.cfg, self.db, "source",
                                   actor="mty-amh-impl-05")
        with self.assertRaises(ValueError) as drain_caught:
            host_lifecycle.drain(self.cfg, self.db, "source",
                                 actor="mty-amh-impl-05")
        # The gesture names itself; the rule and its wording are identical.
        self.assertEqual(str(undrain_caught.exception).split(": ", 1)[1],
                         str(drain_caught.exception).split(": ", 1)[1])

    def test_an_explicit_human_actor_still_returns_the_host(self):
        row = host_lifecycle.undrain(self.cfg, self.db, "source",
                                     actor="human:smichea")
        self.assertEqual((row["mode"], row["actor"]),
                         ("returning", "human:smichea"))

    def test_a_bound_orchestrator_keeps_its_authority_without_actor(self):
        """The CLI must not turn the session's resolved actor into an explicit
        one: an orchestrator without `--actor` still returns the host."""
        calls = []

        def corrector(_cfg, _db, explicit=None, **_kwargs):
            calls.append(explicit)
            return "mesh-design"

        code, out = self.run_cli(["undrain", "source"], corrector)
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [None])
        row = self.api.host_lifecycle.get("source")
        self.assertEqual((row["mode"], row["actor"]),
                         ("returning", "mesh-design"))

    def test_the_cli_refuses_an_explicit_agent_actor_like_drain(self):
        def corrector(_cfg, _db, explicit=None, **_kwargs):
            self.assertEqual(explicit, "mesh-design")
            return "mesh-design"

        code, out = self.run_cli(
            ["undrain", "source", "--actor", "mesh-design"], corrector)
        self.assertEqual(code, 1)
        self.assertIn("undrain: an explicit actor is a human (human:<id>)", out)
        self.assertEqual(self.api.host_lifecycle.get("source")["mode"],
                         "draining")

    def test_the_automatic_return_does_not_use_the_manual_guard(self):
        """The scanner, `--for` and the adapter call `request_return` directly:
        their non-human actor keeps working."""
        row = host_release.request_return(self.cfg, self.db, "source",
                                          actor="runner-mty-amh-impl-05",
                                          reason="work due: #9721")
        self.assertEqual((row["mode"], row["actor"]),
                         ("returning", "runner-mty-amh-impl-05"))
