# SPDX-License-Identifier: AGPL-3.0-only
"""#5863: the auditor's short pass is posed by `ameesh role timers --role auditeur`.

Constat (AG2, 05/11) : `~/.config/systemd/user/ameesh-auditeur-court.timer`
portait `OnCalendar=*-*-* 00/3:15:00`, posé à la main (24/10, #3371) et sans
unité versionnée, alors que la carte canon de l'auditeur dit « un passage court
chaque heure ». Témoins : un candidat du rôle `auditeur` reçoit l'unité sous le
nom de la copie manuelle (remplacée, pas doublée), chaque heure à :15, sous
`role run auditeur` ; #10186 y ajoute la publication nocturne de la table de
référence (même rôle, même bail) ; #10400 y ajoute la synthèse quotidienne A12
(même rôle, même bail, observation seule) ; ce rôle ne touche pas au drop-in
du notificateur ; un maillage sans rôle `auditeur` n'installe rien.

#11707 (canon §4, pilotage sur événement) : le passage horaire est retiré ;
la pose arrête et supprime `ameesh-auditeur-court`, `--check` le signale tant
qu'il reste, et le relevé du lundi (`ameesh-auditeur-hebdo`) prend sa place.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ameesh import role_timers, watch


def row(candidates=("agents-a", "agents-b")):
    return {"name": "auditeur", "roles": ["auditeur"], "releve": "election",
            "host": "agents-a", "candidats": list(candidates)}


def plan(host="agents-a"):
    return role_timers.plan(host=host, role="auditeur", row=row(),
                            settings=None, watch_intervals=())


class PlanTest(unittest.TestCase):
    def test_a_candidate_gets_the_auditor_passes(self):
        report = plan()
        self.assertEqual([item["name"] for item in report["timers"]],
                         ["auditeur-hebdo", "estimates", "repair-sweep"])
        self.assertEqual([item["unit"] for item in report["timers"]],
                         ["ameesh-auditeur-hebdo", "ameesh-estimates",
                          "ameesh-repair-sweep"])
        self.assertEqual(report["timers"][0]["interval_s"], 7 * 86400)
        self.assertEqual(report["timers"][1]["interval_s"], 86400)
        self.assertEqual(report["timers"][2]["interval_s"], 86400)

    def test_a_non_candidate_gets_nothing(self):
        self.assertEqual(plan(host="poste")["timers"], [])


class RenderTest(unittest.TestCase):
    def test_the_weekly_timer_is_on_monday_morning(self):
        spec = role_timers.TimerSpec("auditeur-hebdo", "auditeur-hebdo", 7 * 86400, "d")
        timer = role_timers.render_timer(spec)
        self.assertIn("OnCalendar=Mon *-*-* 06:00:00 UTC\n", timer)
        self.assertNotIn(":15:00", timer)
        self.assertIn("Persistent=true", timer)

    def test_the_weekly_service_sends_the_figures_under_its_lease(self):
        spec = role_timers.TimerSpec("auditeur-hebdo", "auditeur-hebdo", 7 * 86400, "d")
        service = role_timers.render_service(spec, role="auditeur")
        self.assertIn(
            "ExecStart=%h/.local/share/ameesh/venv/bin/ameesh role run auditeur -- "
            "%h/.local/share/ameesh/venv/bin/ameesh auditor hebdo\n", service)
        self.assertNotIn("auditor tick", service)
        self.assertNotIn(role_timers.AUDITOR_MAIL, service)


class InstallTest(unittest.TestCase):
    def test_the_hourly_pass_is_removed_and_the_dropin_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "ameesh-auditeur-court.timer").write_text(
                "[Timer]\nOnCalendar=*-*-* 00/3:15:00\n", encoding="utf-8")
            (directory / "ameesh-notify.service").write_text("[Service]\n", encoding="utf-8")
            dropin = directory / "ameesh-notify.service.d" / "10-role-timers.conf"
            dropin.parent.mkdir()
            dropin.write_text("observation role\n", encoding="utf-8")
            report = plan()
            result = role_timers.install(report, directory=directory, apply=False)
            self.assertEqual(sorted(p.name for p in directory.glob("ameesh-auditeur-*")),
                             ["ameesh-auditeur-hebdo.service", "ameesh-auditeur-hebdo.timer"])
            self.assertIn("ameesh-auditeur-court.timer", result["removed"])
            self.assertEqual(dropin.read_text(), "observation role\n")
            self.assertEqual(role_timers.check(report, directory=directory, apply=False), [])
            role_timers.remove(report, directory=directory, apply=False)
            self.assertFalse((directory / "ameesh-auditeur-hebdo.timer").exists())
            self.assertEqual(dropin.read_text(), "observation role\n")

    def test_a_leftover_hourly_unit_fails_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            report = plan()
            role_timers.install(report, directory=directory, apply=False)
            (directory / "ameesh-auditeur-court.timer").write_text(
                "[Timer]\nOnCalendar=*-*-* *:15:00\n", encoding="utf-8")
            problems = role_timers.check(report, directory=directory, apply=False)
            self.assertEqual(len(problems), 1)
            self.assertIn("ameesh-auditeur-court.timer: retired pass", problems[0])
            role_timers.install(report, directory=directory, apply=False)
            self.assertEqual(role_timers.check(report, directory=directory, apply=False), [])


class RetiredUnitSystemdTest(unittest.TestCase):
    """#11707 (B mty-amh-impl-11) : le retrait du passage horaire est prouvé
    par systemd, pas seulement par l'absence de ses fichiers."""

    TIMER = "ameesh-auditeur-court.timer"

    def fake(self, *, stays_active=False, reload_rc=0):
        state = {"active": True}
        calls = []

        def systemctl(*args, timeout=30.0):
            calls.append(args)
            if args[0] == "is-active":
                return SimpleNamespace(returncode=0 if state["active"] else 3,
                                       stdout="active\n" if state["active"]
                                       else "inactive\n", stderr="")
            if args[0] == "stop" and not stays_active:
                state["active"] = False
            if args[0] == "daemon-reload":
                return SimpleNamespace(returncode=reload_rc, stdout="",
                                       stderr="reload refused" if reload_rc else "")
            return SimpleNamespace(returncode=1 if stays_active else 0, stdout="",
                                   stderr="Access denied" if stays_active else "")
        return mock.patch.object(role_timers, "_systemctl", side_effect=systemctl), calls

    def test_a_failed_stop_raises_and_keeps_the_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            leftover = directory / self.TIMER
            leftover.write_text("[Timer]\n", encoding="utf-8")
            patch, _calls = self.fake(stays_active=True)
            with patch, self.assertRaises(role_timers.TimerError) as caught:
                role_timers._remove_retired(directory, apply=True)
            self.assertIn("still active", str(caught.exception))
            self.assertTrue(leftover.exists())

    def test_a_unit_loaded_without_its_file_is_stopped_and_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            patch, calls = self.fake()
            with patch:
                report = plan()
                self.assertTrue(any("still active in systemd" in problem
                                    for problem in role_timers.check(
                                        report, directory=directory, apply=True)))
                self.assertEqual(role_timers._remove_retired(directory, apply=True), [])
            self.assertIn(("stop", self.TIMER), calls)
            self.assertNotIn(("daemon-reload",), calls)

    def test_a_failed_daemon_reload_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / self.TIMER).write_text("[Timer]\n", encoding="utf-8")
            patch, _calls = self.fake(reload_rc=1)
            with patch, self.assertRaises(role_timers.TimerError) as caught:
                role_timers._remove_retired(directory, apply=True)
            self.assertIn("daemon-reload", str(caught.exception))


class MainTest(unittest.TestCase):
    def run_main(self, registry_row, argv):
        db = mock.Mock()
        with mock.patch.object(role_timers.config_mod, "load",
                               return_value=SimpleNamespace(host="agents-a")), \
                mock.patch.object(role_timers.db_mod, "connect", return_value=db), \
                mock.patch.object(role_timers.registry, "get", return_value=registry_row), \
                mock.patch.object(role_timers.plan_github, "settings_of") as settings, \
                mock.patch.object(watch, "reconcile_host",
                                  return_value={"installed": [], "timers": [],
                                                "agents": []}):
            # #7933: `role timers --install` also reconciles the elected-role
            # watch units, which read the watch storage; this fake database
            # has none. The test is about the auditor pass, not the watch units.
            status = role_timers.main(argv)
        return status, settings

    def test_a_mesh_without_auditor_installs_nothing(self):
        status, _ = self.run_main(None, ["--role", "auditeur", "--install", "--no-apply"])
        self.assertEqual(status, 0)

    def test_the_auditor_role_reads_no_github(self):
        with tempfile.TemporaryDirectory() as tmp:
            status, settings = self.run_main(
                row(), ["--role", "auditeur", "--install", "--no-apply",
                        "--systemd-dir", tmp])
            self.assertEqual(status, 0)
            settings.assert_not_called()
            self.assertTrue((Path(tmp) / "ameesh-auditeur-hebdo.timer").is_file())
            self.assertFalse((Path(tmp) / "ameesh-auditeur-court.timer").exists())


if __name__ == "__main__":
    unittest.main()
