# SPDX-License-Identifier: AGPL-3.0-only
"""#11148 : A4 corrèle un signal à la version attestée à son observation.

Bilan #7771 : 375 signaux sur 376 sortaient « version différente » parce que
la corrélation lisait la version active au relevé (`now=at`) et le seul
journal staging du jour. Témoins : l'historique des attestations par hôte
(`history_view`), la vue à un instant (`active_at`), la corrélation à
`observed_at` (`correlate_at_observation`), le journal lu sur toute la
fenêtre (`journal_view`), et le rapport A4 qui les raccorde. Aucune
attestation à l'instant, ou aucune date d'observation : `inconnu`, jamais une
corrélation par défaut.
"""
from __future__ import annotations

import datetime
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ameesh import release_cutoff, repair_correlation as rc, repair_report

from tests import support  # noqa: F401  (L142 : environnement isolé)
from tests.support import PgTestCase

OLD = "a" * 40
NEW = "b" * 40
NEXT = "c" * 40
HOST = "ameesh-agents-1"
HOST2 = "ameesh-agents-2"
END = datetime.datetime(2026, 11, 8, 12, 0,
                        tzinfo=datetime.timezone.utc).timestamp()
DAY = 86400.0


def iso(stamp: float) -> str:
    return datetime.datetime.fromtimestamp(
        stamp, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def entry(sha: str, at: float) -> dict:
    return {"sha": sha, "absent": False, "at": at,
            "attestation": "actif-%s.json" % sha[:12]}


#: OLD attesté il y a quatre jours, NEW depuis hier.
HISTORY = {HOST: [entry(OLD, END - 4 * DAY), entry(NEW, END - DAY)]}


def signal(observed: float | None, revision: str = OLD) -> dict:
    data = {"environment": "staging", "hote": HOST,
            "observed_version": revision}
    if observed is not None:
        data["observed_at"] = iso(observed)
    return data


def ligne(at: float, *, sha: str, etape: str = "sante",
          verdict: str = "ok", host: str = HOST) -> dict:
    return {"ts": iso(at), "hote": host, "sha": sha, "precedent": None,
            "etape": etape, "verdict": verdict}


def ascend(observe: str, actif: str) -> bool:
    return (observe, actif) in {(OLD, NEW), (OLD, NEXT), (NEW, NEXT)}


class ActiveAtTest(unittest.TestCase):
    def test_derniere_attestation_a_l_instant_ou_avant(self):
        self.assertEqual(rc.active_at(HISTORY, END - 2 * DAY)[HOST]["sha"], OLD)
        self.assertEqual(rc.active_at(HISTORY, END - DAY)[HOST]["sha"], NEW)
        self.assertEqual(rc.active_at(HISTORY, END)[HOST]["sha"], NEW)

    def test_avant_toute_attestation_l_hote_est_absent(self):
        self.assertEqual(rc.active_at(HISTORY, END - 5 * DAY), {})

    def test_vue_active_d_une_entree_par_hote_acceptee(self):
        view = {HOST: entry(NEW, END - DAY)}
        self.assertEqual(rc.active_at(view, END)[HOST]["sha"], NEW)
        self.assertEqual(rc.active_at(view, END - 2 * DAY), {})

    def test_entrees_illisibles_ignorees(self):
        self.assertEqual(rc.active_at(None, END), {})
        self.assertEqual(rc.active_at({HOST: ["x", {"at": "?"}]}, END), {})


class CorrelateAtObservationTest(unittest.TestCase):
    def test_version_active_a_l_observation_et_non_au_releve(self):
        """Le cas du bilan : la version a changé depuis l'observation."""
        report = rc.correlate_at_observation(
            signal(END - 2 * DAY), HISTORY, is_ancestor=ascend)
        self.assertEqual(report["verdict"], rc.VERSION_ACTIVE)
        self.assertEqual(report["observe_a"], iso(END - 2 * DAY))
        # la corrélation au relevé, elle, rendait une autre relation
        latest = rc.correlate(signal(END - 2 * DAY), rc.active_at(HISTORY, END),
                              now=END, is_ancestor=ascend)
        self.assertEqual(latest["verdict"], rc.VERSION_ANTERIEURE)

    def test_signal_d_apres_le_deploiement(self):
        report = rc.correlate_at_observation(
            signal(END - 3600, revision=NEW), HISTORY)
        self.assertEqual(report["verdict"], rc.VERSION_ACTIVE)

    def test_aucune_attestation_a_l_instant_inconnu(self):
        report = rc.correlate_at_observation(signal(END - 5 * DAY), HISTORY)
        self.assertEqual(report["verdict"], rc.INCONNU)
        self.assertEqual(report["hotes"][0]["raison"], "attestation absente")

    def test_sans_date_d_observation_inconnu_jamais_par_defaut(self):
        for observed in (None, "hier"):
            data = signal(None)
            if observed is not None:
                data["observed_at"] = observed
            report = rc.correlate_at_observation(data, HISTORY)
            self.assertEqual(report["verdict"], rc.INCONNU)
            self.assertEqual(report["raison"],
                             "date d'observation absente ou illisible")
            self.assertIsNone(report["observe_a"])
            self.assertEqual(report["schema"], rc.SCHEMA)

    def test_attestation_perimee_a_l_instant(self):
        report = rc.correlate_at_observation(
            signal(END - 2 * DAY), HISTORY, max_age_s=DAY)
        self.assertEqual(report["verdict"], rc.INCONNU)
        self.assertIn("périmée", report["hotes"][0]["raison"])

    def test_passage_en_cours_a_l_observation_inconnu(self):
        """Un passage vers NEXT commencé avant l'observation la rend douteuse."""
        journal = [ligne(END - 2 * DAY - 600, sha=NEXT, etape="copie")]
        report = rc.correlate_at_observation(
            signal(END - 2 * DAY), HISTORY, journal=journal)
        self.assertEqual(report["verdict"], rc.INCONNU)
        self.assertIn(NEXT, report["hotes"][0]["raison"])

    def test_journal_posterieur_a_l_observation_ignore(self):
        journal = [ligne(END - DAY - 600, sha=NEW, etape="copie"),
                   ligne(END - 600, sha=NEXT, etape="copie")]
        report = rc.correlate_at_observation(
            signal(END - 2 * DAY), HISTORY, journal=journal)
        self.assertEqual(report["verdict"], rc.VERSION_ACTIVE)

    def test_flotte_par_hote_a_l_instant(self):
        history = dict(HISTORY)
        history[HOST2] = [entry(NEW, END - 3 * DAY)]
        report = rc.correlate_at_observation(
            signal(END - 2 * DAY), history, hosts=[HOST, HOST2],
            is_ancestor=ascend)
        self.assertEqual(report["verdict"], rc.MIXTE)
        verdicts = {r["hote"]: r["verdict"] for r in report["hotes"]}
        self.assertEqual(verdicts, {HOST: rc.VERSION_ACTIVE,
                                    HOST2: rc.VERSION_ANTERIEURE})


    def test_attestation_anterieure_au_journal_lu_inconnue(self):
        """Relecture du 25/12 : A à J-8, passage vers B à J-7,5 non lu."""
        history = {HOST: [entry(OLD, END - 8 * DAY)]}
        report = rc.correlate_at_observation(
            signal(END - 6 * DAY), history, journal=[],
            journal_since=END - 7 * DAY)
        self.assertEqual(report["verdict"], rc.INCONNU)
        self.assertEqual(report["hotes"][0]["raison"],
                         "journal staging non lu depuis l'attestation")
        # journal lu depuis l'attestation : le passage la contredit
        journal = [ligne(END - 7.5 * DAY, sha=NEW, etape="copie",
                         verdict="echec")]
        report = rc.correlate_at_observation(
            signal(END - 6 * DAY), history, journal=journal,
            journal_since=END - 9 * DAY)
        self.assertEqual(report["verdict"], rc.INCONNU)
        self.assertIn("échec", report["hotes"][0]["raison"])
        # sans passage dans le journal couvert, A est bien la version active
        report = rc.correlate_at_observation(
            signal(END - 6 * DAY), history, journal=[],
            journal_since=END - 9 * DAY)
        self.assertEqual(report["verdict"], rc.VERSION_ACTIVE)


class ViewsTest(unittest.TestCase):
    def test_historique_garde_chaque_attestation(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home, ".local", "state", "ameesh", "mise-a-jour")
            folder.mkdir(parents=True)
            for sha, at in ((OLD, END - 4 * DAY), (NEW, END - DAY)):
                Path(folder, "actif-%s.json" % sha[:12]).write_text(json.dumps({
                    "sha": sha, "date": iso(at),
                    "hotes": {HOST: {"actif": sha}}}), encoding="utf-8")
            shared = [{"sha": NEW, "date": iso(END - DAY),
                       "hotes": {HOST: {"actif": NEW}}},
                      {"sha": NEXT, "date": iso(END - 3600),
                       "hotes": {HOST2: {"actif": NEXT}},
                       "reportes": {HOST: {"raison": "poste éteint"}}}]
            with mock.patch.dict(os.environ, {"HOME": home}), \
                    mock.patch.object(release_cutoff, "stored_attestations",
                                      return_value=shared):
                history = rc.history_view()
        # la même preuve lue en fichier et en événement compte une fois
        self.assertEqual([(e["sha"], e["absent"]) for e in history[HOST]],
                         [(OLD, False), (NEW, False), (None, True)])
        self.assertEqual([e["sha"] for e in history[HOST2]], [NEXT])
        self.assertEqual(rc.active_at(history, END - 2 * DAY)[HOST]["sha"], OLD)
        self.assertTrue(rc.active_at(history, END)[HOST]["absent"])

    def test_journal_lu_sur_toute_la_fenetre(self):
        with tempfile.TemporaryDirectory() as home:
            def path(day=None):
                return os.path.join(home, "staging-%s.jsonl" % day)
            rows = {
                "2026-11-05": [ligne(END - 3 * DAY, sha=OLD),
                               ligne(END - 4 * DAY, sha=OLD)],
                "2026-11-07": [ligne(END - DAY, sha=NEW)],
                "2026-11-08": [ligne(END + 60, sha=NEXT)],
            }
            for day, lines in rows.items():
                with open(path(day), "w", encoding="utf-8") as stream:
                    for row in lines:
                        stream.write(json.dumps(row) + "\n")
                    stream.write("pas du json\n")
            with mock.patch.object(release_cutoff, "staging_journal",
                                   side_effect=path):
                got = rc.journal_view(iso(END - 3 * DAY - 60), iso(END))
                inverted = rc.journal_view(iso(END), iso(END - DAY))
        self.assertEqual([row["ts"] for row in got],
                         [iso(END - 3 * DAY), iso(END - DAY)])
        self.assertEqual(inverted, [])

    def test_debut_reel_du_journal(self):
        self.assertEqual(rc.journal_start(iso(END - 14 * DAY), iso(END)),
                         END - 14 * DAY)
        # tronqué à JOURNAL_JOURS_MAX jours : minuit du premier jour lu
        start = rc.journal_start(iso(END - 400 * DAY), iso(END))
        self.assertEqual(iso(start), "2026-09-10T00:00:00Z")
        self.assertIsNone(rc.journal_start(iso(END), iso(END - DAY)))
        self.assertIsNone(rc.journal_start("hier", iso(END)))

    def test_journal_borne_en_jours(self):
        days = []
        with mock.patch.object(release_cutoff, "staging_journal",
                               side_effect=lambda day=None: days.append(day)
                               or "/nonexistent/%s" % day):
            rc.journal_view(iso(END - 400 * DAY), iso(END))
        self.assertEqual(len(days), rc.JOURNAL_JOURS_MAX)
        self.assertEqual(days[-1], "2026-11-08")


class ReportTest(unittest.TestCase):
    """Le rapport A4 corrèle chaque alerte à son instant d'observation."""

    def build(self, rows, active):
        return repair_report.build(
            project="ameesh", at=END, start=END - 7 * DAY, end=END,
            cohort=None, alerts=[], occurrences=None, open_duplicates=None,
            duplicate_links=None, qa_returns=None, staging=[],
            signal_alerts=rows, active=active, journal=[],
            is_ancestor=ascend)

    def counters(self, report):
        return next(entry for entry in report["capabilities"]
                    if entry["id"] == "A4")["counters"]

    def row(self, key: str, revision: str, observed: float) -> dict:
        return {"cle": key, "hote": HOST, "revision": revision,
                "version_observee": "", "depuis": None, "cree": observed}

    def test_build_journal_couvert_depuis_la_fenetre_par_defaut(self):
        history = {HOST: [entry(OLD, END - 8 * DAY)]}
        report = self.build([self.row("1" * 64, OLD, END - 6 * DAY)], history)
        self.assertEqual(self.counters(report)["correlations_raisons"],
                         {"aucune attestation utilisable : journal staging "
                          "non lu depuis l'attestation": 1})
        report = repair_report.build(
            project="ameesh", at=END, start=END - 7 * DAY, end=END,
            cohort=None, alerts=[], occurrences=None, open_duplicates=None,
            duplicate_links=None, qa_returns=None, staging=[],
            signal_alerts=[self.row("1" * 64, OLD, END - 6 * DAY)],
            active=history, journal=[], journal_since=END - 14 * DAY)
        self.assertEqual(self.counters(report)["correlations_par_verdict"],
                         {"version-active": 1})

    def test_alertes_correlees_a_leur_observation(self):
        report = self.build([self.row("1" * 64, OLD, END - 2 * DAY),
                             self.row("2" * 64, NEW, END - 3600),
                             self.row("3" * 64, OLD, END - 5 * DAY)], HISTORY)
        a4 = self.counters(report)
        self.assertEqual(a4["correlations_par_verdict"],
                         {"inconnu": 1, "version-active": 2})
        self.assertEqual(a4["signaux_correles"], 2)


class ReportDatabaseTest(PgTestCase):
    """Le relevé réel lit l'historique partagé et corrèle à l'observation."""

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE ameesh_events, ameesh_events_pruned")

    def insert(self, kind, obj, data, created):
        self.db.execute(
            "INSERT INTO ameesh_events (type, object, project, data, created_at)"
            " VALUES (%s, %s, 'ameesh', %s::jsonb, to_timestamp(%s))",
            (kind, obj, json.dumps(data), created))

    def attested(self, sha, created):
        self.insert("staging.attested", "staging:" + sha,
                    {"schema": "ameesh-staging-actif/1", "sha": sha,
                     "date": iso(created), "hotes": {HOST: {"actif": sha}},
                     "reportes": {}}, created)

    def test_read_correle_a_la_version_de_l_observation(self):
        self.attested(OLD, END - 4 * DAY)
        self.attested(NEW, END - DAY)
        self.insert("alert.raised", "alert:slo_breach",
                    {"alert": "slo_breach", "key": "1" * 64, "host": HOST,
                     "revision": OLD}, END - 2 * DAY)
        self.insert("alert.raised", "alert:slo_breach",
                    {"alert": "slo_breach", "key": "2" * 64, "host": HOST,
                     "revision": OLD}, END - 5 * DAY)
        calls = {}

        def journal(since="", until=""):
            calls["journal"] = (since, until)
            return []

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(release_cutoff, "attestation_path",
                                  return_value=os.path.join(folder, "x.json")), \
                mock.patch.object(rc, "journal_view", side_effect=journal), \
                mock.patch.object(rc, "active_view",
                                  side_effect=AssertionError("vue au relevé")):
            report = repair_report.read(
                self.db, project="ameesh", now=END,
                start=repair_report.iso_z(END - 7 * DAY),
                end=repair_report.iso_z(END))
        # le journal couvre aussi la fraîcheur d'une attestation d'avant la
        # fenêtre (relecture du 25/12)
        self.assertEqual(calls["journal"],
                         (repair_report.iso_z(END - 14 * DAY),
                          repair_report.iso_z(END)))
        a4 = next(entry for entry in report["capabilities"]
                  if entry["id"] == "A4")["counters"]
        # l'alerte d'avant-hier tournait sur OLD ; celle d'il y a cinq jours
        # précède toute attestation : inconnue, jamais « différente »
        self.assertEqual(a4["correlations_par_verdict"],
                         {"inconnu": 1, "version-active": 1})
        self.assertEqual(a4["correlations_raisons"],
                         {"aucune attestation utilisable : attestation absente": 1})


if __name__ == "__main__":
    unittest.main()
