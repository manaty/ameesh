# SPDX-License-Identifier: AGPL-3.0-only
"""#4880: independent detection of an interrupted staging sequence."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from ameesh import alert_briefs, exploitation, notify, staging_watch
from tests import test_1155_staging as fixture


def row(ident=1, run="run-a", state="running", **extra):
    data = dict(run=run, sha="a" * 40, started=100, deadline=200,
                state=state, notify="pilot", hosts={
                    "vm-1": {"stage": "sante", "verdict": "ok"}})
    data.update(extra)
    return dict(id=ident, data=data)


def request_row(ident, request, *, sha="a" * 40, state="failed", **extra):
    data = dict(request=request, sha=sha, state=state, notify="pilot")
    data.update(extra)
    return dict(id=ident, object="staging-request:mesh", data=data)


def beating(now, *, ident=1, progress=None, beat=None, deadline=None, runners=20):
    """A #5425 snapshot: 1800 s turn cap, 900 s margin, one active host."""
    budget = 900 + runners * 1800
    return row(ident, deadline=107300, beat=now if beat is None else beat,
               progress=now if progress is None else progress,
               silence_s=900, stall_s=2700, hosts={"vm-1": {
                   "stage": "redemarrer", "verdict": "en-cours", "since": 100,
                   "deadline": deadline or 100 + budget}})


def attestation_row(ident, controles, sha='b' * 40, project='ameesh'):
    return dict(id=ident, object='staging:%s' % sha, project=project,
                data=dict(sha=sha, hotes={}, reportes={},
                          controles_vm=controles))


class VmChecksTest(unittest.TestCase):
    """#9623: root VM controls behind the deployed commit, from the shared log."""

    def test_retard_leve_une_alerte_par_hote_concerne(self):
        hotes = {
            'ameesh-agents-1': {
                'verdict': 'retard',
                'detail': 'health.py: retard (installé c9deda1d, attendu d91d96e7)',
                'lots': ['#9577'],
                'fichiers': {
                    '/opt/ameesh-vm-adapter/checks/health.py': {
                        'verdict': 'retard', 'lots': ['#9577', '#9600']}}},
            'ameesh-agents-2': {'verdict': 'ok', 'detail': ''},
        }
        lien = [{'lot': '#9577', 'hotes': ['ameesh-agents-1'],
                 'fichiers': ['/opt/ameesh-vm-adapter/checks/health.py']}]
        found = staging_watch.vm_checks_findings(
            [attestation_row(4, {'verdict': 'retard', 'hotes': hotes,
                                 'lots_inactifs': lien, 'lots_complets': True})])
        self.assertEqual(len(found), 1)
        alerte = found[0]
        self.assertEqual(alerte['type'], 'vm_checks_stale')
        self.assertEqual(alerte['hosts'], ['ameesh-agents-1'])
        self.assertEqual(alerte['lots'], ['#9577', '#9600'])
        self.assertEqual(alerte['lots_inactifs'], lien)
        self.assertIn('health.py', alerte['detail'])
        self.assertIn('#9577', alerte['detail'])
        self.assertIn('#9600', alerte['detail'])
        self.assertIn('No lot touching these files is active', alerte['detail'])
        self.assertIn('canon §5', alerte['detail'])
        self.assertIn('b' * 12, alerte['detail'])
        self.assertIn('Operator with root on the host', alerte['detail'])
        self.assertIn('not withheld', alerte['detail'])

    def test_liste_bornee_est_dite_dans_l_alerte(self):
        hotes = {'ameesh-agents-1': {'verdict': 'retard', 'lots': ['#9577']}}
        found = staging_watch.vm_checks_findings(
            [attestation_row(4, {'verdict': 'retard', 'hotes': hotes,
                                 'lots_complets': False})])
        self.assertEqual(found[0]['lots'], ['#9577'])
        self.assertIn('incomplete', found[0]['detail'])

    def test_ok_absent_et_sans_champ_ne_levent_rien(self):
        self.assertEqual(staging_watch.vm_checks_findings(
            [attestation_row(5, {'verdict': 'ok', 'hotes': {}})]), [])
        self.assertEqual(staging_watch.vm_checks_findings(
            [attestation_row(5, {'verdict': 'absent', 'hotes': {}})]), [])
        self.assertEqual(staging_watch.vm_checks_findings(
            [dict(id=5, data=dict(sha='b' * 40, hotes={}))]), [])

    def test_une_attestation_plus_recente_resout_le_retard(self):
        retard = attestation_row(9, {'verdict': 'retard', 'hotes': {
            'ameesh-agents-1': {'verdict': 'retard'}}})
        self.assertEqual(len(staging_watch.vm_checks_findings([retard])), 1)
        # Le journal n'est pas trie : l'id le plus grand fait foi.
        self.assertEqual(staging_watch.vm_checks_findings(
            [retard, attestation_row(4, {'verdict': 'ok', 'hotes': {}})]),
            staging_watch.vm_checks_findings([retard]))
        self.assertEqual(staging_watch.vm_checks_findings(
            [attestation_row(10, {'verdict': 'ok', 'hotes': {}}), retard]), [])

    def test_une_attestation_partielle_ne_choisit_pas_le_dernier_verdict(self):
        """#10564 : une preuve partielle ne masque pas un retard complet."""
        retard = attestation_row(9, {'verdict': 'retard', 'hotes': {
            'ameesh-agents-1': {'verdict': 'retard'}}})
        partielle = attestation_row(10, {'verdict': 'ok', 'hotes': {}})
        partielle['data']['partiel'] = True
        partielle['data']['non_attestes'] = {
            'ameesh-agents-2': {'raison': 'ko', 'etat': 'ko'}}
        self.assertEqual(len(staging_watch.vm_checks_findings([retard, partielle])), 1)

    def test_alerts_relaie_le_retard_du_journal_partage(self):
        store = mock.Mock()
        store.events.latest_type.side_effect = (
            lambda kind, days, limit: [attestation_row(7, {
                'verdict': 'retard',
                'hotes': {'ameesh-agents-1': {'verdict': 'retard'}}})]
            if kind == 'staging.attested' else [])
        store.events.recent_type.return_value = []
        with mock.patch.object(staging_watch.storage, 'of', return_value=store):
            out = staging_watch.alerts(object(), now=1000.0, cfg=None)
        self.assertEqual([a['type'] for a in out], ['vm_checks_stale'])

    def test_type_brief_et_libelle_enregistres(self):
        self.assertIn('vm_checks_stale', exploitation.ALERT_TYPES)
        self.assertIn('vm_checks_stale', alert_briefs.BRIEFED_TYPES)
        self.assertIn('vm_checks_stale', notify.TYPE_LABELS)
        brief = alert_briefs.briefs(
            {'type': 'vm_checks_stale', 'detail': 'copies root en retard'},
            [], orchestrator_names=('pilote',))
        self.assertEqual(brief, {'pilote': 'copies root en retard'})


class LivenessTest(unittest.TestCase):
    def test_three_hosts_of_twenty_runners_progressing_is_never_late(self):
        # Beyond the old fixed 7200 s and the snapshot's own deadline, each
        # runner taking a full turn: a real rolling restart is not an alert.
        hosts, runners, cap = 3, 20, 1800
        started = 100
        for tick in range(hosts * runners):
            now = started + (tick + 1) * cap
            snapshot = beating(now, ident=tick + 1, progress=now - cap + 1,
                               deadline=now + 900 + runners * cap)
            snapshot["data"]["deadline"] = started + 7200
            self.assertEqual(staging_watch.findings([snapshot], now=now), [], tick)

    def test_frozen_step_without_heartbeat_is_reported_before_the_fixed_deadline(self):
        frozen = beating(1000)
        self.assertEqual(staging_watch.findings([frozen], now=1899), [])
        finding, = staging_watch.findings([frozen], now=1900)
        self.assertLess(1900, frozen["data"]["deadline"])
        self.assertIn("ni battement ni progrès depuis 15 min", finding["detail"])
        self.assertIn("vm-1: redemarrer/en-cours depuis 00:01:40Z", finding["detail"])
        self.assertEqual((finding["value"], finding["threshold"]), (900, 900))

    def test_live_launcher_without_progress_is_seen(self):
        stuck = beating(5000, beat=7699, progress=5000)
        self.assertEqual(staging_watch.findings([stuck], now=7699), [])
        finding, = staging_watch.findings([beating(5000, beat=7700)], now=7700)
        self.assertIn("lanceur vivant, aucun progrès depuis 45 min", finding["detail"])

    def test_past_its_host_budget_a_live_launcher_gets_only_the_margin(self):
        past = beating(5000, beat=5900, progress=5000, deadline=5500)
        finding, = staging_watch.findings([past], now=5900)
        self.assertEqual(finding["threshold"], 900)
        # still progressing, past the budget: no alert
        self.assertEqual(staging_watch.findings(
            [beating(5900, deadline=5500)], now=5900), [])

    def test_a_launcher_older_than_the_heartbeat_keeps_its_fixed_deadline(self):
        self.assertEqual(staging_watch.findings([row()], now=199), [])
        finding, = staging_watch.findings([row()], now=201)
        self.assertIn("délai dépassé", finding["detail"])

    def test_record_keeps_liveness_fields_and_refuses_a_non_finite_one(self):
        written = []
        store = mock.Mock()
        store.events.record = lambda *args: written.append(args[-1]) or 1
        with mock.patch.object(staging_watch.storage, "of", return_value=store):
            staging_watch.record(object(), beating(150)["data"])
            data = written[0]
            self.assertEqual(data["beat"], 150)
            self.assertEqual(data["hosts"]["vm-1"]["since"], 100.0)
            self.assertEqual(data["hosts"]["vm-1"]["deadline"], 36900 + 100.0)
            with self.assertRaises(ValueError):
                staging_watch.record(object(), dict(beating(150)["data"],
                                                    beat=float("nan")))

    def test_expired_request_alerts_and_cancelled_does_not(self):
        # #6776: the requester learns of the expiry; a cancel is a gesture.
        expired = request_row(5, "r1", state="expired", deadline=200,
                              last_blocked_reason="forge CI: pending")
        found = staging_watch.request_findings([expired], now=1000)
        self.assertEqual(len(found), 1)
        self.assertIn("expirée", found[0]["detail"])
        self.assertIn("forge CI: pending", found[0]["detail"])
        cancelled = request_row(5, "r1", state="cancelled", deadline=200)
        self.assertEqual(staging_watch.request_findings([cancelled], now=1000), [])

    def test_running_request_past_its_deadline_follows_its_sequence(self):
        request = request_row(5, "r1", state="running", run="run-a", deadline=200)
        healthy = beating(1000)
        self.assertEqual(staging_watch.request_findings(
            [request], now=1000, sequences=[healthy]), [])
        self.assertEqual(len(staging_watch.request_findings(
            [request], now=1900, sequences=[healthy])), 1)
        self.assertEqual(len(staging_watch.request_findings(
            [request], now=1000, sequences=[row()])), 1)


class MonitorTest(unittest.TestCase):
    """#5450: the single stop verdict, on a simulated clock.

    No sleep: every check gets its instant, and the reader is the run's own
    latest snapshot. The launchers only run `check()` periodically.
    """

    def setUp(self):
        self.latest = None
        patch = mock.patch.object(
            staging_watch, "latest_snapshot",
            side_effect=lambda db, run: self.latest)
        patch.start()
        self.addCleanup(patch.stop)

    def monitor(self, *, fallback=None, after_s=900):
        return staging_watch.Monitor(object(), "run-a",
                                     fallback=fallback, after_s=after_s)

    def snapshot(self, *, now, progress=None, beat=None):
        budget = 900 + 20 * 1800
        return dict(run="run-a", sha="a" * 40, state="running", started=0,
                    deadline=107300, beat=now if beat is None else beat,
                    progress=now if progress is None else progress,
                    silence_s=900, stall_s=2700, hosts={"vm-1": {
                        "stage": "redemarrer", "verdict": "en-cours",
                        "since": 100, "deadline": 100 + budget}})

    def test_a_slow_progressing_sequence_is_never_stopped(self):
        monitor = self.monitor()
        started = 100
        # Three hosts x twenty runners, one full turn each: beyond the old
        # 7200 s bound, and beyond a single host budget.
        for tick in range(3 * 20):
            now = started + (tick + 1) * 1800
            self.latest = self.snapshot(now=now)
            self.assertIsNone(monitor.check(now=now), tick)

    def test_a_frozen_sequence_is_stopped_after_the_alert_delay(self):
        monitor = self.monitor()
        self.latest = self.snapshot(now=1000)
        self.assertIsNone(monitor.check(now=1900))   # first late verdict
        self.assertIsNone(monitor.check(now=2799))   # 14 min 59 s later
        self.assertIn("ni battement ni progrès", monitor.check(now=2800))

    def test_a_recovering_sequence_restarts_the_alert_delay(self):
        monitor = self.monitor()
        self.latest = self.snapshot(now=1000)
        self.assertIsNone(monitor.check(now=1900))
        self.latest = self.snapshot(now=2000, progress=2000, beat=2000)
        self.assertIsNone(monitor.check(now=2000))
        self.latest = self.snapshot(now=2000, progress=2000, beat=2000)
        self.assertIsNone(monitor.check(now=5000))   # new first late verdict
        self.assertIsNone(monitor.check(now=5899))
        self.assertIn("ni battement ni progrès", monitor.check(now=5900))

    def test_a_launcher_without_heartbeat_is_bounded_by_the_fallback(self):
        # An older launcher publishes no beat/progress: the snapshot's own
        # 11 h deadline is the fallback, then the same operator delay.
        monitor = self.monitor()
        self.latest = dict(run="run-a", sha="a" * 40, state="running",
                           started=0, deadline=int(staging_watch.STAGING_FALLBACK_S),
                           hosts={})
        self.assertIsNone(monitor.check(now=39599))
        self.assertIsNone(monitor.check(now=39600))  # first late verdict
        self.assertIsNone(monitor.check(now=40499))
        self.assertIn("délai dépassé", monitor.check(now=40500))

    def test_the_request_fallback_judges_before_the_first_snapshot(self):
        monitor = self.monitor(fallback=dict(
            run="run-a", sha="a" * 40, state="running", started=100,
            deadline=200, hosts={}))
        self.assertIsNone(monitor.check(now=199))
        self.assertIsNone(monitor.check(now=200))
        self.assertIsNone(monitor.check(now=1099))
        self.assertIn("délai dépassé", monitor.check(now=1100))

    def test_stop_records_the_reason_and_does_not_invent_a_success(self):
        written = []
        store = mock.Mock()
        store.events.record = lambda *args: written.append(args[-1]) or 1
        self.latest = self.snapshot(now=1000)
        with mock.patch.object(staging_watch.storage, "of", return_value=store):
            self.monitor().stop("délai dépassé : figé")
        self.assertEqual(written[0]["state"], "failed")
        self.assertEqual(written[0]["reason"], "délai dépassé : figé")


class HeartbeatScriptTest(unittest.TestCase):
    """The bash side: the snapshot, and a beat that dies with its launcher."""
    ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]

    def script(self):
        return (self.ROOT / "deploy/mise-a-jour/staging.sh").read_text()

    def bloc(self, debut, fin):
        source = self.script()
        return source[source.index(debut):source.index(fin, source.index(debut))]

    def harness(self, folder, tail, **env):
        import os
        import subprocess
        source = "\n".join([
            "set -euo pipefail",
            'JOURNAL=$D/j; SUIVI_RUN=r; SHA=aaa; PRECEDENT=',
            'SUIVI_DEBUT=$(date +%s); SUIVI_DELAI=7200',
            'NOTIF_STAGING=p; DEPUIS=2000-01-01T00:00:00Z; SUIVI_COURANTE=$D/c; SUIVI_PROGRES=$D/p',
            'SUIVI_SILENCE_S=900; SUIVI_PLAFOND_TOUR_S=1800; SUIVI_BASE_HOTE_S=900',
            'SUIVI_RUNNERS_DEFAUT=20; SUIVI_BATTEMENT_S=${BEAT:-120}; SUIVI_SUIVI=$D/out',
            'SUIVI_PY=x; touch "$JOURNAL"',
            'py_sequence() { shift; printf "%s\\n" "$1" >> "$SUIVI_SUIVI"; }',
            self.bloc("valider_battement() {", "if [ \"$POSTE_ABSENT\" = 1 ]; then\n  printf"),
            self.bloc("trace() {", "\n# --- gestes par hote"),
            tail])
        return subprocess.run(["bash", "-c", source], capture_output=True, text=True,
                              timeout=30, env=dict(os.environ, D=folder, **env))

    def snapshots(self, folder):
        import json
        from pathlib import Path
        out = Path(folder) / "out"
        return [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []

    def test_step_published_with_its_start_and_host_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = self.harness(folder, """
debut_etape vm-1 redemarrer
printf '3\\n' > "$SUIVI_PROGRES"
publier_suivi running
printf '{"ts":"%s","hote":"vm-1","etape":"redemarrer","verdict":"ko","sha":"aaa"}\\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$JOURNAL"
publier_suivi failed
""")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            first, signalled, closed = self.snapshots(folder)
        step = first["hosts"]["vm-1"]
        self.assertEqual((step["stage"], step["verdict"]), ("redemarrer", "en-cours"))
        self.assertEqual(step["deadline"] - step["since"], 900 + 20 * 1800)
        # before any runner signal, the unsignalled restart is judged by its budget
        self.assertEqual(first["stall_s"], 900 + 20 * 1800)
        self.assertEqual(signalled["stall_s"], 2700)
        self.assertEqual(signalled["hosts"]["vm-1"]["deadline"] - step["since"], 900 + 3 * 1800)
        self.assertEqual(closed["hosts"]["vm-1"]["verdict"], "ko")
        self.assertNotIn("deadline", closed["hosts"]["vm-1"])
        self.assertGreater(first["beat"], 0)

    def test_preflight_is_not_an_installation(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = self.harness(folder, """
trace vm-1 verifier ok
trace vm-2 verifier ok
publier_suivi running
trace vm-1 installer ok
debut_etape vm-1 redemarrer
""")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            before, after = self.snapshots(folder)
        # #5691: the preflight verdict says the host answered, not that the
        # target was installed.
        self.assertIs(before["hosts"]["vm-1"]["installed"], False)
        self.assertIs(before["hosts"]["vm-2"]["installed"], False)
        self.assertIs(after["hosts"]["vm-1"]["installed"], True)
        self.assertIs(after["hosts"]["vm-2"]["installed"], False)

    def test_a_rollback_clears_the_installed_marker(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = self.harness(folder, """
trace vm-1 installer ok
publier_suivi running
trace vm-1 redemarrer ko
trace vm-1 retour ok
trace vm-1 controle-retour ok
publier_suivi failed
""")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            installed, rolled_back = self.snapshots(folder)
        self.assertIs(installed["hosts"]["vm-1"]["installed"], True)
        self.assertEqual(rolled_back["hosts"]["vm-1"]["stage"],
                         "controle-retour")
        # `retour ok` reinstalled the previous version: the target is no
        # longer installed, and the later control does not undo that.
        self.assertIs(rolled_back["hosts"]["vm-1"]["installed"], False)

    def test_a_failed_rollback_clears_the_installed_marker(self):
        # #5706: `retour ko` leaves the host in an unknown state (the previous
        # version is not proved reinstalled either): `installed` must not stay
        # true and let the alert count the host as up to date.
        with tempfile.TemporaryDirectory() as folder:
            proc = self.harness(folder, """
trace vm-1 installer ok
publier_suivi running
trace vm-1 redemarrer ko
trace vm-1 retour ko
publier_suivi failed
""")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            installed, failed_rollback = self.snapshots(folder)
        self.assertIs(installed["hosts"]["vm-1"]["installed"], True)
        self.assertEqual(failed_rollback["hosts"]["vm-1"]["stage"], "retour")
        self.assertEqual(failed_rollback["hosts"]["vm-1"]["verdict"], "ko")
        self.assertIs(failed_rollback["hosts"]["vm-1"]["installed"], False)

    def test_backup_budget_covers_the_three_dumps_with_one_runner(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = self.harness(folder, """
debut_etape poste sauvegarde
printf '1\\n' > "$SUIVI_PROGRES"
publier_suivi running
""")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            snapshot = self.snapshots(folder)[-1]
        step = snapshot["hosts"]["poste"]
        # #5682 : serveur (9060) + rapatriement (3600) + ancienne base (3600),
        # plus 60 s de marge.
        self.assertEqual(step["deadline"] - step["since"], 9060 + 3600 + 3600 + 60)
        self.assertEqual(snapshot["stall_s"], 9060 + 3600 + 3600 + 60)

    def test_closed_step_keeps_its_start_in_the_journal(self):
        import json
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            proc = self.harness(folder, """
debut_etape vm-1 redemarrer
printf 'vm-1\\tredemarrer\\t1000\\t0\\n' > "$SUIVI_COURANTE"
trace vm-1 redemarrer ok "fini"
publier_suivi completed
""")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            journal = [json.loads(line) for line in
                       (Path(folder) / "j").read_text().splitlines()]
            self.assertEqual(journal[0]["started"], 1000)
            closed = self.snapshots(folder)[-1]["hosts"]["vm-1"]
        self.assertEqual((closed["stage"], closed["verdict"]), ("redemarrer", "ok"))
        self.assertEqual(closed["since"], 1000)

    def test_invalid_beat_interval_is_refused_before_any_publication(self):
        from pathlib import Path
        # #5450: the floor is 1 s; a tiny positive value is still a tight loop.
        for value in ("0", "-1", "0.5", "0.999", "1e-9", "abc", "nan", "inf"):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as folder:
                    proc = self.harness(folder, "echo tail", BEAT=value)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn("STAGING_BATTEMENT_S invalide", proc.stderr)
                    self.assertFalse((Path(folder) / "out").exists())
                    self.assertNotIn("tail", proc.stdout)

    def test_beat_interval_of_one_second_and_above_is_accepted(self):
        for value in ("1", "1.5"):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as folder:
                    proc = self.harness(folder, "echo valid", BEAT=value)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "valid")

    @unittest.skipUnless(__import__("pathlib").Path("/proc/self/stat").exists(),
                         "requires /proc (Linux)")
    def test_beat_refuses_a_zombie_launcher(self):
        import os
        import time as clock
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        try:
            limit = clock.monotonic() + 5
            while clock.monotonic() < limit:
                try:
                    stat = (__import__("pathlib").Path("/proc/%d/stat" % pid)).read_text()
                except OSError:
                    self.fail("zombie disappeared before the check")
                if stat.rsplit(")", 1)[1].split()[0] == "Z":
                    break
                clock.sleep(0.05)
            else:
                self.fail("child did not become a zombie")
            with tempfile.TemporaryDirectory() as folder:
                proc = self.harness(folder, """
if lanceur_vivant "$ZPID"; then echo alive; else echo dead; fi
if lanceur_vivant $$; then echo self-alive; fi
""", ZPID=str(pid))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.split(), ["dead", "self-alive"])
        finally:
            os.waitpid(pid, 0)

    def test_beat_runs_then_stops_before_the_final_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = self.harness(folder, """
lancer_battement
sleep 2.5
arreter_battement
publier_suivi completed
""", BEAT="1")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            states = [snap["state"] for snap in self.snapshots(folder)]
        self.assertGreaterEqual(states.count("running"), 1)
        self.assertEqual(states[-1], "completed")
        self.assertEqual(states.count("completed"), 1)

    def test_beat_stops_with_a_killed_launcher(self):
        import os
        import signal
        import time as clock
        with tempfile.TemporaryDirectory() as folder:
            proc = self.harness(folder, """
lancer_battement
printf '%s\\n' "$SUIVI_BATTEMENT_PID" > "$D/pid"
sleep 1.5
kill -KILL $$
""", BEAT="1")
            self.assertEqual(proc.returncode, -signal.SIGKILL)
            beat = int((__import__("pathlib").Path(folder) / "pid").read_text())
            limit = clock.monotonic() + 10
            while clock.monotonic() < limit:
                # an orphan may stay a zombie under this harness's reaper
                try:
                    stat = (__import__("pathlib").Path("/proc/%d/stat" % beat)).read_text()
                except OSError:
                    break
                if stat.rsplit(")", 1)[1].split()[0] == "Z":
                    break
                clock.sleep(0.2)
            else:
                self.fail("beat outlived its launcher")
            before = len(self.snapshots(folder))
            clock.sleep(2.2)
            self.assertEqual(len(self.snapshots(folder)), before,
                             "beat kept publishing after its launcher died")

    def test_every_staged_host_step_begins_published(self):
        source = self.script()
        for stage in ("installer", "role", "redemarrer", "timers", "controler", "sante"):
            self.assertIn('debut_etape "$nom" ' + stage, source)
        # #9909 : l'appel des VM d'agents porte aussi FENETRE_NON_ADDITIVE.
        self.assertRegex(source, r'STAGING_PROGRES="\$SUIVI_PROGRES"[^;]*"\$VM_SH" agents')
        vm = (self.ROOT / "deploy/mise-a-jour/vm.sh").read_text()
        self.assertEqual(vm.count('signaler_progres "${#restantes[@]}"'), 2)


class WatchTest(unittest.TestCase):
    def test_fixed_deadline_survives_launcher_loss_and_reports_each_host(self):
        rows = [row(), row(2, hosts={
            "vm-1": {"stage": "sante", "verdict": "ok"},
            "vm-2": {"stage": "installer", "verdict": "ok"}})]
        self.assertEqual(staging_watch.findings(rows, now=199), [])
        finding, = staging_watch.findings(rows, now=201)
        self.assertTrue(finding["urgent"])
        self.assertEqual(finding["orchestrators"], ["pilot"])
        self.assertIn("vm-1: sante/ok", finding["detail"])
        self.assertIn("vm-2: installer/ok", finding["detail"])
        routed = alert_briefs.briefs(finding, [dict(name="pilot", status="idle", lease_live=True)],
                                     orchestrator_names=["pilot"])
        self.assertEqual(list(routed), ["pilot"])
        self.assertIn("vm-1: sante/ok", routed["pilot"])

    def test_alert_says_when_only_the_preflight_ran(self):
        failed = row(1, state="failed", hosts={
            "vm-1": {"stage": "verifier", "verdict": "ok", "installed": False},
            "vm-2": {"stage": "verifier", "verdict": "ok", "installed": False},
            # §14: a deferred workstation is not a host awaiting installation.
            "pc-smichea": {"stage": "absent", "verdict": "reporte",
                           "installed": False},
            # the run's own closing step is not a host either
            "sequence": {"stage": "sequence", "verdict": "ok",
                         "installed": False}})
        finding, = staging_watch.findings([failed], now=150)
        self.assertIn("0 installé(s) sur 2 hôte(s)", finding["detail"])
        self.assertIn("préflight seul", finding["detail"])

    def test_alert_counts_a_partially_installed_run(self):
        failed = row(1, state="failed", hosts={
            "vm-1": {"stage": "sante", "verdict": "ko", "installed": True},
            "vm-2": {"stage": "verifier", "verdict": "ok", "installed": False}})
        finding, = staging_watch.findings([failed], now=150)
        self.assertIn("1 installé(s) sur 2 hôte(s)", finding["detail"])
        self.assertIn("1 pas installé(s)", finding["detail"])

    def test_alert_reports_a_rollback_apart_from_a_preflight(self):
        failed = row(1, state="failed", hosts={
            "vm-1": {"stage": "controle-retour", "verdict": "ok",
                     "installed": False},
            "vm-2": {"stage": "verifier", "verdict": "ok", "installed": False}})
        finding, = staging_watch.findings([failed], now=150)
        self.assertIn("0 installé(s) sur 2 hôte(s)", finding["detail"])
        self.assertIn("retour arrière effectué", finding["detail"])
        self.assertNotIn("préflight seul", finding["detail"])

    def test_alert_names_each_rollback_outcome(self):
        # #5706: a passed control proves the rollback, a failed control leaves
        # it applied but unverified, and a failed `retour` is its own outcome.
        failed = row(1, state="failed", hosts={
            "vm-1": {"stage": "controle-retour", "verdict": "ok",
                     "installed": False},
            "vm-2": {"stage": "controle-retour", "verdict": "ko",
                     "installed": False},
            # An older snapshot could still carry the target as installed on a
            # failed rollback: that uncertain state never counts as installed.
            "vm-3": {"stage": "retour", "verdict": "ko", "installed": True}})
        detail = staging_watch.findings([failed], now=150)[0]["detail"]
        self.assertIn("0 installé(s) sur 3 hôte(s)", detail)
        self.assertIn("1 retour arrière effectué", detail)
        self.assertIn("1 retour appliqué mais non vérifié", detail)
        self.assertIn("1 retour en échec", detail)
        self.assertNotIn("1 installé(s)", detail)

    def test_a_control_failure_is_not_a_completed_rollback(self):
        failed = row(1, state="failed", hosts={
            "vm-1": {"stage": "controle-retour", "verdict": "ko",
                     "installed": False}})
        detail = staging_watch.findings([failed], now=150)[0]["detail"]
        self.assertIn("retour appliqué mais non vérifié", detail)
        self.assertNotIn("retour arrière effectué", detail)

    def test_an_applied_rollback_without_its_control_is_unverified(self):
        failed = row(1, state="failed", hosts={
            "vm-1": {"stage": "retour", "verdict": "ok",
                     "installed": False}})
        detail = staging_watch.findings([failed], now=150)[0]["detail"]
        self.assertIn("retour appliqué mais non vérifié", detail)
        self.assertNotIn("retour arrière effectué", detail)

    def test_alert_never_counts_the_poste_pseudo_host(self):
        failed = row(1, state="failed", hosts={
            "vm-1": {"stage": "sante", "verdict": "ok", "installed": True},
            "poste": {"stage": "migrations", "verdict": "en-cours",
                      "installed": False}})
        finding, = staging_watch.findings([failed], now=150)
        self.assertIn("1 installé(s) sur 1 hôte(s)", finding["detail"])

    def test_a_disabled_rollback_is_not_a_preflight_only_run(self):
        failed = row(1, state="failed", hosts={
            "vm-1": {"stage": "retour", "verdict": "desactive",
                     "installed": False}})
        finding, = staging_watch.findings([failed], now=150)
        self.assertIn("installation commencée, aucune preuve",
                      finding["detail"])
        self.assertNotIn("préflight seul", finding["detail"])

    def test_failure_immediate_and_only_later_completed_retry_resolves(self):
        failed = row(2, state="failed")
        self.assertEqual(len(staging_watch.findings([failed], now=150)), 1)
        old_success = row(1, run="old", state="completed")
        self.assertEqual(len(staging_watch.findings([old_success, failed], now=150)), 1)
        new_success = row(3, run="new", state="completed", sha="b" * 40)
        self.assertEqual(staging_watch.findings([failed, new_success], now=250), [])

    def test_a_monitored_stop_keeps_its_overdue_reason_in_the_alert(self):
        failed = row(2, state="failed", reason="délai dépassé : figé")
        finding, = staging_watch.findings([failed], now=150)
        self.assertIn("délai dépassé : figé", finding["detail"])

    def test_a_failed_request_keeps_its_overdue_reason(self):
        alert, = self.alerts(requests=[
            request_row(1, "old", reason="délai dépassé : figé")])
        self.assertIn("délai dépassé : figé", alert["detail"])

    def test_partial_subset_keeps_other_host_failure_until_completed(self):
        failed = row(1, state="failed", hosts={
            "vm-2": {"stage": "installer", "verdict": "ko"}})
        partial = row(2, run="subset", state="partial", sha="b" * 40,
                      hosts={"vm-1": {"stage": "sante", "verdict": "ok"}})
        self.assertEqual(len(staging_watch.findings([failed, partial], now=250)), 1)
        completed = row(3, run="full", state="completed", sha="c" * 40)
        self.assertEqual(staging_watch.findings([failed, partial, completed], now=250), [])
        completed["data"]["notify"] = "other-pilot"
        self.assertEqual(len(staging_watch.findings([failed, partial, completed], now=250)), 1)

    def test_unattested_success_is_not_a_completed_run(self):
        self.assertEqual(len(staging_watch.findings(
            [row(state="unattested")], now=150)), 1)
        for state in ("completed", "partial"):
            self.assertEqual(staging_watch.findings([row(state=state)], now=250), [])

    def test_attestation_before_unattested_terminal_settles_only_its_run(self):
        running = row(2, run="run-a", state="running", sha="a" * 40)
        terminal = row(4, run="run-a", state="unattested", sha="a" * 40)
        proof = dict(id=3, data=dict(sha="a" * 40))
        self.assertEqual(staging_watch.findings([running, terminal], now=250,
                                                attested=[proof]), [])
        for other in (dict(id=1, data=dict(sha="a" * 40)),
                      dict(id=3, data=dict(sha="b" * 40))):
            self.assertEqual(len(staging_watch.findings(
                [running, terminal], now=250, attested=[other])), 1)
        self.assertEqual(len(staging_watch.findings(
            [terminal], now=250, attested=[proof])), 1)

    def test_partial_attestation_does_not_settle_failed_run_or_request(self):
        """#10564 : une preuve partielle peut omettre l'hote en echec ; elle
        solde un run en vol mais jamais un echec ni une demande en attente."""
        failed = row(2, state="failed", sha="a" * 40)
        partial = dict(id=3, data=dict(
            sha="a" * 40, partiel=True,
            non_attestes={"vm-2": {"raison": "ko", "etat": "ko"}}))
        complete = dict(id=4, data=dict(sha="a" * 40))
        self.assertEqual(len(staging_watch.findings(
            [failed], now=250, attested=[partial])), 1)
        self.assertEqual(staging_watch.findings(
            [failed], now=250, attested=[complete]), [])
        request = request_row(1, "old", sha="a" * 40)
        self.assertEqual(len(staging_watch.request_findings(
            [request], now=250, attested=[partial])), 1)
        self.assertEqual(staging_watch.request_findings(
            [request], now=250, attested=[complete]), [])
        running = row(2, run="run-a", state="running", sha="a" * 40)
        self.assertEqual(staging_watch.in_flight(
            [running], attested=[partial]), {})

    def test_local_writer_imports_without_platform_shadowing(self):
        import os
        import subprocess
        import sys
        from pathlib import Path
        source = (Path(__file__).resolve().parents[1] / 'deploy/mise-a-jour/staging.sh').read_text()
        function = source.split('py_sequence() {', 1)[1].split('\n# #3981', 1)[0]
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            venv = Path(folder)
            (venv / 'bin').mkdir()
            (venv / 'bin/python').symlink_to(sys.executable)
            command = 'py_sequence() {' + function + '\npy_sequence "$SUIVI_PY" --help'
            proc = subprocess.run(['bash', '-c', command], capture_output=True, text=True,
                                  env=dict(os.environ, OUTILS_DISTANTS='0', VENV=str(venv),
                                           DEPOT=str(root), SUIVI_PY=str(root / 'src/ameesh/staging_watch.py')))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('public staging snapshot', proc.stdout)

    def test_record_drops_private_fields_and_validates_deadline(self):
        with mock.patch.object(staging_watch.storage, "of") as factory:
            data = row()["data"]
            data["secret"] = "must never persist"
            data["hosts"]["vm-1"]["output"] = "private output"
            staging_watch.record(None, data)
            saved = factory.return_value.events.record.call_args.args[3]
            self.assertNotIn("secret", saved)
            self.assertNotIn("output", saved["hosts"]["vm-1"])
            for deadline in (99, float("inf"), float("nan")):
                with self.assertRaises(ValueError):
                    staging_watch.record(None, dict(data, deadline=deadline))

    def test_record_keeps_only_a_boolean_installed_marker(self):
        with mock.patch.object(staging_watch.storage, "of") as factory:
            for value, expected in ((True, True), (False, False),
                                    ("yes", None), (1, None)):
                with self.subTest(value=value):
                    data = row()["data"]
                    data["hosts"]["vm-1"]["installed"] = value
                    staging_watch.record(None, data)
                    saved = factory.return_value.events.record.call_args.args[3]
                    if expected is None:
                        self.assertNotIn("installed", saved["hosts"]["vm-1"])
                    else:
                        self.assertIs(saved["hosts"]["vm-1"]["installed"],
                                      expected)

    def test_truncated_history_cannot_resolve_existing_alerts(self):
        with mock.patch.object(staging_watch.storage, "of") as factory:
            factory.return_value.events.latest_type.return_value = [row()] * staging_watch.LIMIT
            with self.assertRaisesRegex(RuntimeError, "truncated"):
                staging_watch.alerts(None, now=250)

    def alerts(self, *, sequence=(), attested=(), requests=(), now=250):
        newest = {}
        for item in requests:
            key = item["object"]
            if key not in newest or item["id"] > newest[key]["id"]:
                newest[key] = item
        with mock.patch.object(staging_watch.storage, "of") as factory:
            factory.return_value.events.latest_type.side_effect = [
                list(sequence), list(attested), list(newest.values())]
            factory.return_value.events.recent_type.return_value = list(requests)
            return staging_watch.alerts(None, now=now)

    def test_later_successful_request_on_new_commit_settles_old_failure(self):
        self.assertEqual(self.alerts(requests=[
            request_row(2, "new", sha="b" * 40, state="completed"),
            request_row(1, "old")]), [])

    def test_later_partial_does_not_mask_an_earlier_failure(self):
        alert, = self.alerts(requests=[
            request_row(2, "subset", sha="b" * 40, state="partial"),
            request_row(1, "old")])
        self.assertTrue(alert["urgent"])
        self.assertIn("request old", alert["detail"])
        self.assertIn("ultérieure", alert["detail"])
        self.assertEqual(alert["reason"], "staging-request:mesh")

    def test_blocked_request_is_kept_behind_a_later_partial(self):
        alert, = self.alerts(requests=[
            request_row(2, "subset", sha="b" * 40, state="partial"),
            request_row(1, "blocked", state="pending",
                        blocked_reason="candidate deployment access missing")])
        self.assertIn("candidate deployment access missing", alert["detail"])

    def test_attestation_settles_a_request_whose_publication_failed(self):
        self.assertEqual(self.alerts(
            attested=[dict(id=2, data=dict(sha="a" * 40))],
            requests=[request_row(1, "old")]), [])

    def test_running_snapshot_is_not_interrupted_when_the_commit_is_attested(self):
        running = row(2, run="run-a", state="running", sha="a" * 40)
        attested = [dict(id=3, data=dict(sha="a" * 40))]
        self.assertEqual(staging_watch.findings([running], now=201,
                                                attested=attested), [])
        # An attestation older than the snapshot proves nothing about this run.
        self.assertEqual(len(staging_watch.findings(
            [running], now=201, attested=[dict(id=1, data=dict(sha="a" * 40))])), 1)

    def test_request_is_observable_even_if_launcher_dies_before_first_step(self):
        alert, = self.alerts(
            requests=[request_row(1, "request-a", state="pending", deadline=200)],
            now=201)
        self.assertTrue(alert["urgent"])
        self.assertIn("deadline exceeded", alert["detail"])

    def test_a_request_line_is_judged_by_its_newest_snapshot(self):
        pending = request_row(1, "same-request", state="pending", deadline=300)
        running = request_row(2, "same-request", state="running", deadline=7200)
        # The initial pending line expires at 300 s, the running one at the
        # deployment timeout: the same request must not alert at 1000 s.
        self.assertEqual(self.alerts(requests=[running, pending], now=1000), [])
        late = request_row(2, "same-request", state="running", deadline=900)
        alert, = self.alerts(requests=[late, pending], now=1000)
        self.assertIn("deadline exceeded", alert["detail"])
        # A partial terminal snapshot supersedes the late running one.
        partial = request_row(3, "same-request", state="partial", deadline=900)
        self.assertEqual(self.alerts(requests=[partial, late, pending], now=1000), [])

    def test_busy_key_escalates_history_instead_of_blinding_alerts(self):
        completed = request_row(204, "new", sha="b" * 40, state="completed")
        old = [request_row(i, "old-%d" % i, sha="c" * 40, state="partial")
               for i in range(1, 204)]
        rows = [completed] + old
        calls = []

        def recent(kind, days, limit, object=None):
            calls.append(limit)
            return rows[:limit]

        with mock.patch.object(staging_watch.storage, "of") as factory:
            factory.return_value.events.latest_type.side_effect = [
                [], [], [completed]]
            factory.return_value.events.recent_type.side_effect = recent
            self.assertEqual(staging_watch.alerts(None, now=250), [])
        self.assertEqual(calls, [staging_watch.HISTORY_LIMIT,
                                 staging_watch.HISTORY_LIMIT * 2])


class HostRepairTest(unittest.TestCase):
    """#5558: a failure is settled host by host by later descendant runs."""

    OK = {"stage": "sante", "verdict": "ok"}
    DEFERRED = {"stage": "absent", "verdict": "reporte"}
    VMS = ("ameesh-agents-1", "ameesh-agents-2", "ameesh-agents-3",
           "manaty-mesh-1")

    @staticmethod
    def descends(ancestor, descendant):
        return (ancestor, descendant) in {("a" * 40, "b" * 40),
                                          ("a" * 40, "a" * 40)}

    def failed(self, hosts):
        return row(1, run="failed-run", state="failed", hosts=hosts)

    def later(self, ident, hosts, *, sha="b" * 40, state="partial"):
        return row(ident, run="later-%d" % ident, state=state, sha=sha,
                   notify="executor", hosts=hosts)

    def test_partial_run_with_workstation_deferred_clears_the_failure(self):
        failed = self.failed({"ameesh-agents-1": self.OK,
                              "ameesh-agents-2": {"stage": "controler",
                                                  "verdict": "ko"}})
        later = self.later(2, dict({vm: self.OK for vm in self.VMS},
                                   **{"pc-smichea": self.DEFERRED}))
        self.assertEqual(staging_watch.findings(
            [failed, later], now=250, descends=self.descends), [])
        request = request_row(3, "r1", run="failed-run")
        self.assertEqual(staging_watch.request_findings(
            [request], now=250, sequences=[failed, later],
            descends=self.descends), [])

    def test_failure_on_the_workstation_is_cleared_once_it_is_deferred(self):
        failed = self.failed({"pc-smichea": {"stage": "redemarrer",
                                             "verdict": "ko"}})
        later = self.later(2, {"ameesh-agents-1": self.OK,
                               "pc-smichea": self.DEFERRED})
        self.assertEqual(staging_watch.findings(
            [failed, later], now=250, descends=self.descends), [])

    def test_unrepaired_host_keeps_the_alert(self):
        failed = self.failed({"vm-2": {"stage": "installer", "verdict": "ko"}})
        later = self.later(2, {"vm-1": self.OK,
                               "vm-2": {"stage": "sante", "verdict": "ko"}})
        self.assertEqual(len(staging_watch.findings(
            [failed, later], now=250, descends=self.descends)), 1)
        request = request_row(3, "r1", run="failed-run")
        self.assertEqual(len(staging_watch.request_findings(
            [request], now=250, sequences=[failed, later],
            descends=self.descends)), 1)
        # the host repaired by a second later run settles it
        again = self.later(4, {"vm-2": self.OK})
        self.assertEqual(staging_watch.findings(
            [failed, later, again], now=250, descends=self.descends), [])

    def test_non_descendant_or_earlier_run_does_not_clear(self):
        failed = self.failed({"vm-1": {"stage": "installer", "verdict": "ko"}})
        other = self.later(2, {"vm-1": self.OK}, sha="c" * 40)
        self.assertEqual(len(staging_watch.findings(
            [failed, other], now=250, descends=self.descends)), 1)
        earlier = dict(self.later(0, {"vm-1": self.OK}))
        self.assertEqual(len(staging_watch.findings(
            [failed, earlier], now=250, descends=self.descends)), 1)

    def test_failure_before_any_host_needs_a_healthy_later_host(self):
        failed = self.failed({})
        deferred_only = self.later(2, {"pc-smichea": self.DEFERRED})
        self.assertEqual(len(staging_watch.findings(
            [failed, deferred_only], now=250, descends=self.descends)), 1)
        healthy = self.later(3, {"vm-1": self.OK})
        self.assertEqual(staging_watch.findings(
            [failed, deferred_only, healthy], now=250,
            descends=self.descends), [])

    @staticmethod
    def git(repo, *args):
        import subprocess
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c",
             "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
             *args], check=True, capture_output=True, text=True).stdout.strip()

    def test_installed_layout_proves_ancestry_in_the_deployment_clone(self):
        """The sealed venv's site-packages is not a repository: the clone
        beside the venv (`~/.local/share/ameesh/src`) proves the ancestry."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            clone = root / "src"
            clone.mkdir()
            self.git(clone, "init", "-q")
            self.git(clone, "commit", "-q", "--allow-empty", "-m", "a")
            old = self.git(clone, "rev-parse", "HEAD")
            self.git(clone, "commit", "-q", "--allow-empty", "-m", "b")
            new = self.git(clone, "rev-parse", "HEAD")
            (root / "venv-1234567").mkdir()
            with mock.patch.object(staging_watch.sys, "prefix",
                                   str(root / "venv-1234567")):
                repos = staging_watch.ancestry_repos()
            self.assertEqual(repos[0], str(clone.resolve()))
            staging_watch._DESCENDS.clear()
            descends = staging_watch.git_descends(repos)
            self.assertTrue(descends(old, new))
            self.assertFalse(descends(new, old))
            failed = row(1, run="failed-run", state="failed", sha=old,
                         hosts={"vm-1": {"stage": "installer", "verdict": "ko"}})
            later = self.later(2, {"vm-1": self.OK,
                                   "pc-smichea": self.DEFERRED}, sha=new)
            self.assertEqual(staging_watch.findings(
                [failed, later], now=250, descends=descends), [])
            # without the deployment clone, nothing proves it: alert kept
            staging_watch._DESCENDS.clear()
            self.assertEqual(len(staging_watch.findings(
                [failed, later], now=250,
                descends=staging_watch.git_descends([str(root / "venv-1234567")]))), 1)
            # a proof is cached, a refusal is not
            self.assertTrue(descends(old, new))
            with mock.patch("ameesh.canon.git_contains") as contains:
                self.assertTrue(descends(old, new))
            contains.assert_not_called()
        staging_watch._DESCENDS.clear()

    def test_declared_clone_comes_first_and_alerts_use_the_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            # The checkout under test need not have an origin (or even be a
            # Git checkout); discovery of the package repository is separate.
            with mock.patch("ameesh.migrations.package_repo",
                            return_value="example/project"), \
                    mock.patch("ameesh.migrations.checkout_for",
                               return_value=folder) as checkout:
                repos = staging_watch.ancestry_repos(cfg="cfg")
            checkout.assert_called_once_with("example/project", "cfg")
            self.assertEqual(repos[0], folder)
        with mock.patch.object(staging_watch.storage, "of") as factory, \
                mock.patch.object(staging_watch, "ancestry_repos",
                                  return_value=[]) as found:
            events = factory.return_value.events
            events.latest_type.return_value = []
            staging_watch.alerts(None, now=250, cfg="cfg")
        found.assert_called_once_with("cfg")

    def test_a_failed_request_names_the_consigned_reason_and_the_exit(self):
        request = request_row(3, "r1", exit=1,
                              reason="installer ko postgres://user:secret@db/x")
        finding, = staging_watch.request_findings(
            [request], now=250, sequences=[], descends=lambda a, b: False)
        self.assertIn("failed (exit 1): installer ko", finding["detail"])
        self.assertNotIn("reprise refusée", finding["detail"])

    def test_a_failed_request_without_a_reason_says_so(self):
        request = request_row(3, "r1", exit=2)
        finding, = staging_watch.request_findings(
            [request], now=250, sequences=[], descends=lambda a, b: False)
        self.assertIn("failed (exit 2) (aucune erreur nommée)", finding["detail"])

    def test_a_blocked_request_names_the_blocked_reason(self):
        request = request_row(3, "r1", state="pending",
                              blocked_reason="sequence config: different base")
        finding, = staging_watch.request_findings(
            [request], now=250, sequences=[], descends=lambda a, b: False)
        self.assertIn("blocked: sequence config: different base",
                      finding["detail"])
        self.assertNotIn("reprise refusée", finding["detail"])


class AlertGroupTest(unittest.TestCase):
    """#5693: one alert per descending line of failures, hosts still to repair."""

    A, B, C = "a" * 40, "b" * 40, "c" * 40
    KO = {"stage": "installer", "verdict": "ko"}
    OK = {"stage": "sante", "verdict": "ok"}

    @classmethod
    def descends(cls, ancestor, descendant):
        return ancestor == descendant or (ancestor, descendant) in {
            (cls.A, cls.B), (cls.B, cls.C), (cls.A, cls.C)}

    def failed(self, ident, run, sha, hosts, **extra):
        return row(ident, run=run, sha=sha, state="failed", hosts=hosts,
                   **extra)

    def test_a_failed_retry_joins_the_alert_of_the_newest_failure(self):
        # The witness: A failed on vm-2, B descends and fails at preflight.
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO}, started=100)
        b = self.failed(2, "run-b", self.B, {}, started=150, deadline=1200)
        finding, = staging_watch.findings(
            [a, b], now=250, descends=self.descends)
        self.assertEqual(finding["run"], "run-b")
        self.assertEqual(finding["since"], 100)
        self.assertEqual(finding["reason"], "run-a")
        self.assertIn("run-a", finding["detail"])
        self.assertIn("run-b", finding["detail"])
        self.assertIn("vm-2: installer/ko", finding["detail"])
        self.assertIn("hôtes non réparés", finding["detail"])
        self.assertIn("vm-2", finding["hosts"])

    def test_a_newer_run_does_not_renew_the_alert_identity(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO}, started=100)
        b = self.failed(2, "run-b", self.B, {}, started=150, deadline=1200)
        alone, = staging_watch.findings(
            [a], now=250, descends=self.descends)
        joined, = staging_watch.findings(
            [a, b], now=250, descends=self.descends)
        self.assertEqual((joined["since"], joined["reason"]),
                         (alone["since"], alone["reason"]))
        self.assertNotEqual(joined["run"], alone["run"])

    def test_a_repaired_first_failure_hands_the_alert_to_the_next_one(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO}, started=100)
        b = self.failed(2, "run-b", self.B, {"vm-3": self.KO}, started=150,
                        deadline=1200)
        c = row(3, run="run-c", sha=self.C, state="partial",
                hosts={"vm-2": self.OK})
        finding, = staging_watch.findings(
            [a, b, c], now=250, descends=self.descends)
        self.assertEqual(finding["run"], "run-b")
        self.assertEqual(finding["since"], 150)
        self.assertEqual(finding["reason"], "run-b")
        self.assertEqual(set(finding["hosts"]), {"vm-3"})

    def test_a_same_commit_retry_joins_the_alert_too(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO})
        b = self.failed(2, "run-b", self.A, {"vm-3": self.KO})
        finding, = staging_watch.findings(
            [a, b], now=250, descends=self.descends)
        self.assertEqual(finding["run"], "run-b")
        self.assertIn("run-a", finding["detail"])
        self.assertEqual(set(finding["hosts"]), {"vm-2", "vm-3"})

    def test_the_union_of_unrepaired_hosts_is_kept(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO})
        b = self.failed(2, "run-b", self.B, {"vm-3": self.KO})
        c = self.failed(3, "run-c", self.C, {"vm-4": self.KO})
        finding, = staging_watch.findings(
            [a, b, c], now=250, descends=self.descends)
        self.assertEqual(finding["run"], "run-c")
        self.assertEqual(set(finding["hosts"]), {"vm-2", "vm-3", "vm-4"})
        for name in ("run-a", "run-b", "run-c"):
            self.assertIn(name, finding["detail"])

    def test_a_running_retry_keeps_the_alert_of_the_failure_it_replaces(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO})
        b = row(2, run="run-b", sha=self.B, state="running", started=200,
                deadline=1200, hosts={"vm-1": {"stage": "migrations",
                                               "verdict": "ok"}})
        finding, = staging_watch.findings(
            [a, b], now=250, descends=self.descends)
        self.assertEqual(finding["run"], "run-b")
        self.assertIn("run-a", finding["detail"])
        self.assertIn("vm-2", finding["hosts"])

    def test_a_different_scope_is_a_different_alert(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO})
        b = self.failed(2, "run-b", self.B, {}, notify="other-pilot")
        found = staging_watch.findings([a, b], now=250,
                                       descends=self.descends)
        self.assertEqual({finding["run"] for finding in found},
                         {"run-a", "run-b"})

    def test_a_non_descendant_failure_is_a_different_alert(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO})
        b = self.failed(2, "run-b", "d" * 40, {})
        found = staging_watch.findings([a, b], now=250,
                                       descends=self.descends)
        self.assertEqual({finding["run"] for finding in found},
                         {"run-a", "run-b"})

    def test_a_later_repaired_failure_does_not_absorb_the_older_one(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO})
        b = self.failed(2, "run-b", self.B, {"vm-3": self.KO})
        c = row(3, run="run-c", sha=self.C, state="partial",
                hosts={"vm-3": self.OK})
        finding, = staging_watch.findings(
            [a, b, c], now=250, descends=self.descends)
        self.assertEqual(finding["run"], "run-a")
        self.assertEqual(set(finding["hosts"]), {"vm-2"})

    def test_a_completed_retry_still_settles_the_whole_line(self):
        a = self.failed(1, "run-a", self.A, {"vm-2": self.KO})
        b = self.failed(2, "run-b", self.B, {})
        c = row(3, run="run-c", sha=self.C, state="completed")
        self.assertEqual(staging_watch.findings(
            [a, b, c], now=250, descends=self.descends), [])


class BoundsTest(unittest.TestCase):
    """#5450: the global bound, the operator delay and the unit bound agree."""

    ROOT = Path(__file__).resolve().parents[1]

    def test_global_bound_and_units_do_not_overlap_the_next_cutoff(self):
        from ameesh import release_cutoff
        self.assertEqual(staging_watch.STAGING_FALLBACK_S, 11 * 3600)
        self.assertEqual(release_cutoff.STAGING_TIMEOUT_S,
                         staging_watch.STAGING_FALLBACK_S)
        self.assertLess(staging_watch.STAGING_FALLBACK_S
                        + staging_watch.STOP_AFTER_ALERT_S, 12 * 3600)
        for name in ("ameesh-release.service", "ameesh-release-nexlink.service",
                     "ameesh-staging.service"):
            text = (self.ROOT / "deploy/systemd" / name).read_text()
            self.assertIn("TimeoutStartSec=11h30min", text, name)
            self.assertIn("TimeoutStopSec=5min", text, name)
        script = (self.ROOT / "deploy/mise-a-jour/staging.sh").read_text()
        self.assertIn("SUIVI_DELAI=${STAGING_TIMEOUT_S:-39600}", script)

    def test_executor_default_is_the_global_fallback(self):
        import json
        from ameesh import staging_executor
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "staging.json"
            path.write_text(json.dumps({
                "key": "mesh", "project": "ameesh", "role": "pilot",
                "candidates": ["a", "b"], "repo": folder, "github": "o/r",
                "bascule_env": str(Path(folder) / "bascule.env")}))
            self.assertEqual(staging_executor.settings(str(path))["timeout_s"],
                             staging_watch.STAGING_FALLBACK_S)


class KilledSequenceTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.StagingTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
    def test_progress_outage_after_start_does_not_interrupt_hosts(self):
        (self.fixture.state / 'scenario').write_text('suivi-off-after-start\n')
        proc = self.fixture.run_staging()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('suivi staging indisponible', proc.stderr)
        calls = (self.fixture.state / 'calls.log').read_text()
        self.assertIn('host=ameesh-agents-3 action=redemarrer', calls)

    def test_kill_after_first_host_is_seen_without_launcher(self):
        (self.fixture.state / 'scenario').write_text('kill=ameesh-agents-2:installer\n')
        proc = self.fixture.run_staging()
        self.assertEqual(proc.returncode, -9, proc.stderr)
        import json
        rows = [dict(id=i+1, data=json.loads(line)) for i, line in enumerate(
            (self.fixture.state / 'staging-snapshots.jsonl').read_text().splitlines())]
        self.assertEqual(rows[-1]['data']['state'], 'running')
        first = rows[-1]['data']['hosts']['ameesh-agents-1']
        self.assertEqual((first['stage'], first['verdict']), ('sante', 'ok'))
        self.assertGreater(first['since'], 0)
        # #5425: the killed step is published, with its start
        killed = rows[-1]['data']['hosts']['ameesh-agents-2']
        self.assertEqual((killed['stage'], killed['verdict']), ('installer', 'en-cours'))
        alerts = staging_watch.findings(rows, now=rows[-1]['data']['deadline'] + 1)
        self.assertEqual(len(alerts), 1)


if __name__ == '__main__':
    unittest.main()
