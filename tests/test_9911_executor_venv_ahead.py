# SPDX-License-Identifier: AGPL-3.0-only
"""#9911 : un exécutant de staging dont le venv DESCEND du dernier passage
achevé de sa clé (staging posé par un autre chemin, fenêtre bureau du 06/12,
f663 après e041) n'est pas « en retard » ; un venv ancêtre l'est toujours."""
import unittest

from ameesh import staging_watch

NOW = 1_800_000_000.0
PASS = "e04111948c0b" + "0" * 28          # dernier passage achevé de la clé
AHEAD = "f663f60"                          # venv lancé, descendant de PASS
BEHIND = "abc1234"                         # venv ancêtre de PASS


def descends(ancestor, descendant):
    return (ancestor[:7], descendant[:7]) == (PASS[:7], AHEAD)


def record(live, *, id=10, host="h1"):
    return ("mesh-staging", dict(
        id=id, data=dict(state="completed", sha=PASS, host=host,
                         notify="mesh-design",
                         executor_venv=dict(running=live, live=live))))


def tick(live, *, id=11, host="h2"):
    return {("mesh-staging", host): dict(
        id=id, ts=NOW, data=dict(
            key="mesh-staging", host=host, role="mesh-design",
            candidates=["h1", "h2"],
            executor_venv=dict(running=live, live=live)))}


class VenvAheadTest(unittest.TestCase):
    def findings(self, records, ticks=None, *, with_descends=True):
        return staging_watch.executor_version_findings(
            records, now=NOW, ticks=ticks,
            descends=descends if with_descends else None)

    def test_candidate_tick_ahead_of_the_pass_is_silent(self):
        self.assertEqual(self.findings([record(PASS[:7])], tick(AHEAD)), [])

    def test_pass_host_tick_ahead_of_the_pass_is_silent(self):
        ticks = tick(AHEAD, host="h1")
        self.assertEqual(self.findings([record(PASS[:7])], ticks), [])

    def test_older_venv_still_speaks(self):
        alert, = self.findings([record(PASS[:7])], tick(BEHIND))
        self.assertEqual(alert["host"], "h2")
        self.assertIn(BEHIND, alert["detail"])

    def test_doubt_keeps_the_alert(self):
        alert, = self.findings([record(PASS[:7])], tick(AHEAD),
                               with_descends=False)
        self.assertIn(AHEAD, alert["detail"])

    def test_descends_error_keeps_the_alert(self):
        def broken(*_):
            raise OSError("git absent")
        alerts = staging_watch.executor_version_findings(
            [record(PASS[:7])], now=NOW, ticks=tick(AHEAD), descends=broken)
        self.assertEqual(len(alerts), 1)


if __name__ == "__main__":
    unittest.main()
