# SPDX-License-Identifier: AGPL-3.0-only
"""#11284 : la sonde de quiescence suivie par l'exécuteur suit la release.

La sonde épingle `expected_sha256` pointait dans le clone dédié de staging,
figé à son commit de clone (1.61.0) pendant quarante jours : une correction de
`quiescence-staging.sh` restait lettre morte et l'ancienne sonde refusait un
hôte burst idle-drained. Après chaque passe `completed`, l'exécuteur avance le
clone dédié au commit déployé et ré-épingle les entrées `expected_sha256` de ce
clone dans la même transaction (échec d'écriture : clone restauré), garde
d'empreinte conservée. Témoins : avance du clone et de l'épingle, refus sans
mutation, sonde hors clone intacte, et alerte de dérive de l'épingle.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import staging_executor, staging_watch
from tests import test_4880_staging_executor as fixture


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
               GIT_CONFIG_NOSYSTEM="1", HOME=repo)
    return subprocess.run(["git", "-C", repo, *args], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ProbeRefreshTest(unittest.TestCase):
    """Un clone dédié à deux releases et la configuration de l'exécutant."""

    PROBE = "deploy/mise-a-jour/quiescence-staging.sh"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="11284-sonde-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "clone"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / self.PROBE).parent.mkdir(parents=True)
        (self.repo / self.PROBE).write_text("#!/bin/sh\n# old probe\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "old")
        self.old = _git(self.repo, "rev-parse", "HEAD")
        (self.repo / self.PROBE).write_text("#!/bin/sh\n# new probe\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "new")
        self.new = _git(self.repo, "rev-parse", "HEAD")
        # Le clone est resté sur l'ancienne release, la nouvelle est un objet
        # du clone (comme un fetch récent) : c'est l'état du 28/12.
        _git(self.repo, "checkout", "-q", "--detach", self.old)
        self.probe = self.repo / self.PROBE
        self.config = self.root / "staging-executor.json"
        self.pin_old = hashlib.sha256(b"#!/bin/sh\n# old probe\n").hexdigest()
        self.pin_new = hashlib.sha256(b"#!/bin/sh\n# new probe\n").hexdigest()
        self.options = dict(
            key="mesh", project="test", role="mesh-design",
            candidates=["host-a", "host-b"], repo=str(self.repo),
            bascule_env=str(self.root / "bascule.env"), github="o/r",
            config_path=str(self.config),
            quiescence_probe=[str(self.probe)],
            expected_sha256={str(self.probe): self.pin_old})
        self.write_config(self.options["expected_sha256"])

    def write_config(self, pins):
        data = dict(self.options, expected_sha256=pins)
        data.pop("config_path", None)
        self.config.write_text(json.dumps(data, indent=2) + "\n")
        self.config.chmod(0o600)

    def pins(self):
        return json.loads(self.config.read_text())["expected_sha256"]

    def test_le_clone_et_l_epingle_suivent_la_release(self):
        """Témoin rouge avant correctif : le clone reste au commit ancien et
        l'épingle ne suit pas la release."""
        result = staging_executor.refresh_probe(
            self.options, str(self.repo), self.new)
        self.assertEqual(result["state"], "installed")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), self.new)
        self.assertEqual(self.probe.read_text(), "#!/bin/sh\n# new probe\n")
        self.assertEqual(self.pins()[str(self.probe)], self.pin_new)

    def test_une_sonde_deja_sur_la_release_ne_change_rien(self):
        self.assertEqual(staging_executor.refresh_probe(
            self.options, str(self.repo), self.new)["state"], "installed")
        before = self.config.read_bytes()
        result = staging_executor.refresh_probe(
            self.options, str(self.repo), self.new)
        self.assertEqual(result["state"], "current")
        self.assertEqual(self.config.read_bytes(), before)

    def test_un_clone_sale_ou_divergent_refuse_sans_mutation(self):
        (self.repo / "dirty").write_text("x")
        result = staging_executor.refresh_probe(
            self.options, str(self.repo), self.new)
        self.assertEqual(result["state"], "refused")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), self.old)
        self.assertEqual(self.pins()[str(self.probe)], self.pin_old)
        (self.repo / "dirty").unlink()
        _git(self.repo, "checkout", "-q", "--orphan", "other")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "elsewhere")
        result = staging_executor.refresh_probe(
            self.options, str(self.repo), self.new)
        self.assertEqual(result["state"], "refused")
        self.assertIn("fast-forward", result.get("reason", ""))
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"),
                         _git(self.repo, "rev-parse", "other"))
        self.assertEqual(self.pins()[str(self.probe)], self.pin_old)

    def test_un_commit_refuse_par_la_forge_ne_bouge_rien(self):
        """Le commit lu au journal partagé (tick, standby, repin-probe) passe
        `forge_ci` avant toute mutation : une ligne `completed` forgée vers
        une branche non relue ne fait ni avancer le clone ni ré-épingler."""
        with mock.patch.object(staging_executor, "forge_ci",
                               return_value=("CI not green", None)) as forge:
            result = staging_executor.refresh_probe(
                self.options, str(self.repo), self.new,
                verify=staging_executor.forge_verifier(
                    self.options, str(self.repo)))
        self.assertEqual(result["state"], "refused")
        self.assertEqual(result["step"], "forge")
        forge.assert_called_once_with(str(self.repo), "o/r", self.new)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), self.old)
        self.assertEqual(self.pins()[str(self.probe)], self.pin_old)
        with mock.patch.object(staging_executor, "forge_ci",
                               return_value=(None, "CI green")):
            result = staging_executor.refresh_probe(
                self.options, str(self.repo), self.new,
                verify=staging_executor.forge_verifier(
                    self.options, str(self.repo)))
        self.assertEqual(result["state"], "installed")
        self.assertEqual(self.pins()[str(self.probe)], self.pin_new)

    def test_un_clone_deja_avance_mais_epingle_ancienne_est_repinne(self):
        """Le geste manuel du bureau (clone avancé sans épingle) est réparé."""
        _git(self.repo, "checkout", "-q", "--detach", self.new)
        result = staging_executor.refresh_probe(
            self.options, str(self.repo), self.new)
        self.assertEqual(result["state"], "installed")
        self.assertEqual(self.pins()[str(self.probe)], self.pin_new)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), self.new)

    def test_un_echec_d_ecriture_restaure_le_clone(self):
        from unittest import mock
        with mock.patch.object(staging_executor, "_write_probe_config",
                               side_effect=OSError(28, "disque plein")):
            result = staging_executor.refresh_probe(
                self.options, str(self.repo), self.new)
        self.assertEqual(result["state"], "refused")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), self.old)
        self.assertEqual(self.probe.read_text(), "#!/bin/sh\n# old probe\n")
        self.assertEqual(self.pins()[str(self.probe)], self.pin_old)

    def test_une_sonde_hors_du_clone_est_laissee_intacte(self):
        outside = self.root / "sonde-externe.sh"
        outside.write_text("#!/bin/sh\n# externe\n")
        options = dict(self.options, quiescence_probe=[str(outside)],
                       expected_sha256={str(outside): _sha256(outside)})
        before = self.config.read_bytes()
        result = staging_executor.refresh_probe(
            options, str(self.repo), self.new)
        self.assertEqual(result["state"], "outside-repo")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), self.old)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(_sha256(outside), hashlib.sha256(
            b"#!/bin/sh\n# externe\n").hexdigest())

    def test_les_autres_epingles_et_le_mode_sont_conserves(self):
        other = "/opt/venv/bin/python"
        options = dict(self.options, expected_sha256=dict(
            self.options["expected_sha256"], **{other: "a" * 64}))
        self.write_config(options["expected_sha256"])
        result = staging_executor.refresh_probe(
            options, str(self.repo), self.new)
        self.assertEqual(result["state"], "installed")
        self.assertEqual(self.pins(), {
            str(self.probe): self.pin_new, other: "a" * 64})
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.config.read_text())["project"], "test")

    def test_probe_status_compare_le_clone_et_l_epingle(self):
        status = staging_executor.probe_status(self.options)
        self.assertEqual(status["in_repo"], True)
        self.assertEqual(status["clone_head"], self.old)
        self.assertEqual(status["expected"], self.pin_old)
        self.assertEqual(status["actual"], self.pin_old)
        staging_executor.refresh_probe(self.options, str(self.repo), self.new)
        options = dict(self.options, expected_sha256={
            str(self.probe): self.pin_new})
        status = staging_executor.probe_status(options)
        self.assertEqual(status["clone_head"], self.new)
        self.assertEqual(status["actual"], self.pin_new)

    def test_doctor_signale_l_ecart_puis_se_tait(self):
        self.assertEqual(staging_executor.doctor_lines(str(self.config)), [])
        with mock.patch.object(staging_executor, "deployed_commit",
                               return_value=self.new):
            lines = staging_executor.doctor_lines(str(self.config),
                                                  db=object())
        self.assertEqual(len(lines), 1)
        self.assertIn("staging", lines[0])
        self.assertIn("clone", lines[0])
        staging_executor.refresh_probe(self.options, str(self.repo), self.new)
        aligned = dict(self.options, expected_sha256={
            str(self.probe): self.pin_new})
        self.write_config(aligned["expected_sha256"])
        with mock.patch.object(staging_executor, "deployed_commit",
                               return_value=self.new):
            self.assertEqual(staging_executor.doctor_lines(
                str(self.config), db=object()), [])


class ProbeDriftAlertTest(unittest.TestCase):
    SHA = "a" * 40
    NOW = 1_800_000_000.0

    def alert(self, probe, *, deployed=SHA, host="h1", descends=None):
        records = [("mesh", dict(id=5, data=dict(
            state="completed", sha=deployed, host=host,
            notify="mesh-design"))) ]
        return staging_watch.executor_probe_findings(
            records, now=self.NOW, descends=descends,
            ticks={("mesh", host): dict(
                id=6, ts=self.NOW,
                data=dict(key="mesh", host=host, role="mesh-design",
                          candidates=["h1", "h2"], probe=probe))})

    def test_un_clone_ou_une_epingle_en_ecart_alerte(self):
        probe = {"in_repo": True, "path": "/clone/deploy/x.sh",
                 "clone_head": "b" * 40, "expected": "1" * 64,
                 "actual": "2" * 64}
        alert, = self.alert(probe)
        self.assertEqual(alert["type"], "staging_executor_stale")
        self.assertEqual(alert["host"], "h1")
        self.assertIn("quiescence probe", alert["detail"])
        self.assertIn("clone", alert["detail"])

    def test_une_sonde_a_la_release_est_silencieuse(self):
        probe = {"in_repo": True, "path": "/clone/deploy/x.sh",
                 "clone_head": self.SHA, "expected": "1" * 64,
                 "actual": "1" * 64}
        self.assertEqual(self.alert(probe), [])

    def test_une_sonde_hors_clone_n_alerte_pas(self):
        probe = {"in_repo": False, "path": "/autre/sonde.sh",
                 "clone_head": "b" * 40, "expected": "1" * 64,
                 "actual": "1" * 64}
        self.assertEqual(self.alert(probe), [])

    def test_un_clone_en_avance_sur_le_dernier_deploiement_n_alerte_pas(self):
        probe = {"in_repo": True, "path": "/clone/deploy/x.sh",
                 "clone_head": "b" * 40, "expected": "1" * 64,
                 "actual": "1" * 64}
        self.assertEqual(self.alert(probe, descends=lambda a, d: True), [])
        self.assertEqual(len(self.alert(probe, descends=lambda a, d: False)), 1)

    def test_un_tick_anterieur_a_la_passe_completee_est_ignore(self):
        probe = {"in_repo": True, "path": "/clone/deploy/x.sh",
                 "clone_head": "b" * 40, "expected": "1" * 64,
                 "actual": "1" * 64}
        records = [("mesh", dict(id=7, data=dict(
            state="completed", sha=self.SHA, host="h1")))]
        self.assertEqual(staging_watch.executor_probe_findings(
            records, now=self.NOW, ticks={("mesh", "h1"): dict(
                id=6, ts=self.NOW, data=dict(
                    key="mesh", host="h1", role="mesh-design",
                    candidates=["h1"], probe=probe))}), [])


class ProbePublishTest(unittest.TestCase):
    NOW = 1_800_000_000.0

    def call(self, events, probe, probe_refresh=None):
        events.recent_type.return_value = []
        options = dict(key="mesh", role="mesh-design",
                       candidates=["h1", "h2"], repo="/clone",
                       quiescence_probe=["/clone/deploy/x.sh"])
        refresh = {"probe": probe_refresh} if probe_refresh else {}
        with mock.patch.object(staging_executor.storage, "of",
                               return_value=mock.Mock(events=events)), \
                mock.patch.object(staging_executor, "executor_venv",
                                  return_value={"running": "a", "live": "a"}), \
                mock.patch.object(staging_executor, "canon_commit",
                                  return_value="c" * 40), \
                mock.patch.object(staging_executor, "probe_status",
                                  return_value=probe):
            staging_executor.publish_sequence_readiness(
                object(), types.SimpleNamespace(host="h2"), options, None,
                {}, refresh=refresh)
        return events.record.call_args.args[3]

    def test_le_tick_publie_l_etat_de_la_sonde_et_son_repin(self):
        probe = {"in_repo": True, "path": "/clone/deploy/x.sh",
                 "clone_head": "b" * 40, "expected": "1" * 64,
                 "actual": "2" * 64}
        payload = self.call(mock.Mock(), probe, {"state": "refused",
                                                 "reason": "clone has local changes"})
        self.assertEqual(payload["probe"], probe)
        self.assertEqual(payload["probe_refresh"]["state"], "refused")


class ProbeStandbyTest(unittest.TestCase):
    SHA = "a" * 40

    def test_un_candidat_au_repos_suit_la_sonde_et_garde_un_refus(self):
        tmp = tempfile.TemporaryDirectory(prefix="11284-standby-")
        self.addCleanup(tmp.cleanup)
        options = dict(
            key="mesh", role="mesh-design", repo="/clone", github="o/r",
            candidates=["h1", "h2"],
            quiescence_probe=["/clone/deploy/mise-a-jour/quiescence-staging.sh"],
            config_path=os.path.join(tmp.name, "staging.json"),
            venv_update=dict(venv="/v", package="/p", work=tmp.name,
                             python="/usr/bin/python3"))
        cfg = types.SimpleNamespace(host="h2")
        refused = {"state": "refused", "reason": "clone has local changes"}
        with mock.patch.object(staging_executor, "deployed_commit",
                               return_value=self.SHA), \
                mock.patch.object(staging_executor, "executor_venv",
                                  return_value={"running": "aaaaaaa",
                                                "live": "aaaaaaa"}), \
                mock.patch.object(staging_executor, "refresh_canon",
                                  return_value={"state": "current"}), \
                mock.patch.object(staging_executor, "refresh_probe",
                                  return_value=refused) as refresh:
            evidence = staging_executor.prepare_standby(None, cfg, options)
            self.assertEqual(evidence["probe"], refused)
            self.assertEqual(refresh.call_args.args, (options, "/clone",
                                                      self.SHA))
            # Un refus est réessayé après le délai de standby, pas à chaque tick.
            self.assertEqual(
                staging_executor.prepare_standby(None, cfg, options), {})
            self.assertEqual(refresh.call_count, 1)

    def test_la_passe_completee_repinne_la_sonde(self):
        case = fixture.ExecutorTest(
            "test_attested_foreign_run_allows_next_attempt")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.foreign, case.attested = [], []
        case.cfg.canon, case.cfg.canon_ref = "", ""
        records = []
        original = case.record

        def record(kind, key, project, data):
            records.append(dict(data))
            return original(kind, key, project, data)
        staging_executor.storage.of.return_value.events.record = record
        refreshed = {"state": "installed", "from": "1111111",
                     "to": "aaaaaaa"}
        with mock.patch.object(staging_executor, "refresh_probe",
                               return_value=refreshed) as probe, \
                mock.patch.object(staging_executor, "refresh_venv",
                                  return_value={"state": "installed"}), \
                mock.patch.object(staging_executor, "executor_venv",
                                  return_value={"running": "a", "live": "a"}):
            result = staging_executor.tick(case.db, case.cfg, case.options)
        self.assertEqual(result["state"], "completed")
        probe.assert_called_once()
        self.assertEqual(probe.call_args.args[2], "a" * 40)
        self.assertEqual(records[-1]["probe_refresh"], refreshed)

    def test_la_commande_repin_probe_rend_le_resultat(self):
        options = dict(repo="/clone")
        # #5180 : `main` installe la garde Popen de l'environnement de
        # l'exécutant ; le test ne doit pas laisser ce patch global derrière lui.
        with mock.patch("ameesh.platform.child_environment.install"), \
                mock.patch.object(staging_executor, "startup_problem",
                               return_value=None), \
                mock.patch.object(staging_executor, "settings",
                                  return_value=options), \
                mock.patch.object(staging_executor, "refresh_probe",
                                  return_value={"state": "installed"}) as refresh, \
                mock.patch("sys.stdout", new=io.StringIO()) as out:
            code = staging_executor.main([
                "--config", "/config.json", "repin-probe", "a" * 40])
        self.assertEqual(code, 0)
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.args, (options, "/clone", "a" * 40))
        self.assertIsNotNone(refresh.call_args.kwargs.get("verify"))
        self.assertIn('"installed"', out.getvalue())


if __name__ == "__main__":
    unittest.main()
