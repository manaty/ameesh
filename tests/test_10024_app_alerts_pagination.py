# SPDX-License-Identifier: AGPL-3.0-only
"""#10024 : découverte paginée des alertes applicatives ouvertes.

Constat (manaty/ameesh#7278) : `ameesh notify list` n'exposait ni filtre de
type ni continuation ; au-delà des 500 lignes du défaut, un consommateur qui a
perdu une clé ne pouvait pas retrouver l'épisode ouvert. Ces témoins couvrent
la page bornée (`--type`, `--limit`, `--cursor`), la traversée complète de plus
de 500 épisodes, la frontière stable quand une ligne est résolue entre deux
pages, l'enveloppe JSON (`complete`/`next_cursor`) sans casser la sortie
historique, et la lecture seule.
"""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

from ameesh import app_alerts, config

from .support import PgTestCase

APP = "fictive24"
OTHER = "autre24"
HUMAN = "human:alice"
KIND = "triage_stalled"
KIND2 = "intake_down"


class PaginationTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("DELETE FROM app_alerts")

    def insert_rows(self, count: int, *, app: str = APP, kind: str = KIND,
                    recipient: str = HUMAN) -> None:
        self.db.execute(
            "INSERT INTO app_alerts (app, type, key, recipient, text, raised_by)"
            " SELECT %s, %s, 'k' || lpad(g::text, 4, '0'), %s, 'stalled', 'test'"
            " FROM generate_series(1, {}) g".format(count),
            (app, kind, recipient))

    def insert_late(self, *, episode: int = 7, route: str = "triage-team") -> None:
        self.db.execute(
            "INSERT INTO app_alerts (app, type, key, route, episode, text, raised_at)"
            " VALUES (%s, %s, 'late', %s, %s, 'late episode',"
            " clock_timestamp() + interval '1 minute')",
            (APP, KIND2, route, episode))

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        opened = mock.patch("ameesh.db.open_db", return_value=self.db)
        closed = mock.patch.object(self.db, "close")
        with mock.patch.object(config, "load", return_value=self.cfg), \
                opened, closed, \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = app_alerts.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def traverse(self, **kwargs):
        """Toute la suite des pages, rendue en une liste de lignes."""
        seen, cursor = [], None
        while True:
            result = app_alerts.page(self.db, cursor=cursor, **kwargs)
            seen.extend(result["alerts"])
            if result["complete"]:
                return seen, result
            cursor = result["next_cursor"]

    def test_le_defaut_et_le_json_non_pagine_ne_changent_pas(self):
        self.insert_rows(501)
        self.assertEqual(len(app_alerts.listing(self.db)), 500)
        self.assertEqual(len(app_alerts.listing(self.db, limit=None)), 501)
        result = app_alerts.page(self.db, app=APP)
        self.assertEqual((len(result["alerts"]), result["complete"]),
                         (500, False))
        self.assertTrue(result["next_cursor"].startswith("v1."))
        code, out, err = self.run_cli("list", "--json")
        self.assertEqual(code, 0, err)
        rows = json.loads(out)
        self.assertIsInstance(rows, list)
        self.assertEqual(len(rows), 500)
        # --type filtre sans changer la forme historique de la sortie
        code, out, err = self.run_cli("list", "--app", APP, "--type", KIND,
                                      "--json")
        self.assertEqual(code, 0, err)
        self.assertIsInstance(json.loads(out), list)
        code, out, err = self.run_cli("list", "--app", APP)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(out.splitlines()), 500)

    def test_traversee_complete_au_dela_de_500(self):
        self.insert_rows(520)
        self.insert_late()
        self.insert_rows(3, app=OTHER)
        sizes, keys, cursor = [], [], None
        while True:
            result = app_alerts.page(self.db, app=APP, kind=KIND, limit=137,
                                     cursor=cursor)
            sizes.append(len(result["alerts"]))
            keys.extend(row["key"] for row in result["alerts"])
            if result["complete"]:
                self.assertIsNone(result["next_cursor"])
                break
            self.assertTrue(result["next_cursor"])
            cursor = result["next_cursor"]
        self.assertEqual(sizes, [137, 137, 137, 109])
        self.assertEqual(len(keys), 520)
        self.assertEqual(len(set(keys)), 520)
        # sans filtre de type, l'épisode tardif ferme la traversée et garde
        # sa clé, sa route et son identité d'épisode
        seen, last = self.traverse(app=APP, limit=200)
        self.assertEqual(len(seen), 521)
        self.assertTrue(last["complete"])
        self.assertEqual(seen[-1]["key"], "late")
        self.assertEqual((seen[-1]["type"], seen[-1]["route"],
                          int(seen[-1]["episode"])),
                         (KIND2, "triage-team", 7))
        self.assertEqual({row["app"] for row in seen}, {APP})

    def test_type_et_app_filtrent_la_page(self):
        self.insert_rows(3)
        self.insert_rows(2, kind=KIND2)
        self.insert_rows(4, app=OTHER)
        result = app_alerts.page(self.db, app=APP, kind=KIND)
        self.assertEqual([row["key"] for row in result["alerts"]],
                         ["k0001", "k0002", "k0003"])
        self.assertTrue(result["complete"])
        self.assertIsNone(result["next_cursor"])
        self.assertEqual(len(app_alerts.page(self.db, app=APP)["alerts"]), 5)
        self.assertEqual(len(app_alerts.page(self.db)["alerts"]), 9)

    def test_frontiere_stable_lignes_resolues_entre_deux_pages(self):
        # même raised_at pour tous : la clé entière (raised_at, app, type, key)
        # porte l'ordre, la frontière ne dépend pas d'un timestamp distinct
        self.db.execute(
            "INSERT INTO app_alerts (app, type, key, recipient, text, raised_at)"
            " SELECT %s, %s, 'b' || lpad(g::text, 3, '0'), %s, 'x',"
            " '2026-01-01 00:00:00+00'::timestamptz"
            " FROM generate_series(1, 12) g", (APP, KIND, HUMAN))
        first = app_alerts.page(self.db, app=APP, kind=KIND, limit=4)
        self.assertEqual([row["key"] for row in first["alerts"]],
                         ["b001", "b002", "b003", "b004"])
        # entre les pages : une ligne après la frontière est résolue, une
        # autre déjà lue aussi, et un nouvel épisode tardif est levé
        self.db.execute(
            "UPDATE app_alerts SET resolved_at = clock_timestamp()"
            " WHERE app = %s AND type = %s AND key IN ('b003', 'b006')",
            (APP, KIND))
        self.db.execute(
            "INSERT INTO app_alerts (app, type, key, recipient, text,"
            " raised_at, episode) VALUES (%s, %s, 'b013', %s, 'new',"
            " '2026-01-01 00:00:01+00', 2)", (APP, KIND, HUMAN))
        seen = [row["key"] for row in first["alerts"]]
        cursor = first["next_cursor"]
        while cursor is not None:
            result = app_alerts.page(self.db, app=APP, kind=KIND, limit=4,
                                     cursor=cursor)
            seen.extend(row["key"] for row in result["alerts"])
            cursor = result["next_cursor"]
        self.assertEqual(seen, ["b001", "b002", "b003", "b004",
                                "b005", "b007", "b008", "b009",
                                "b010", "b011", "b012", "b013"])
        self.assertEqual(len(seen), len(set(seen)))

    def test_all_inclut_les_resolues_dans_la_page(self):
        self.insert_rows(3)
        self.db.execute(
            "UPDATE app_alerts SET resolved_at = clock_timestamp()"
            " WHERE app = %s AND type = %s AND key = 'k0002'", (APP, KIND))
        self.assertEqual(
            len(app_alerts.page(self.db, app=APP)["alerts"]), 2)
        self.assertEqual(
            len(app_alerts.page(self.db, app=APP, open_only=False)["alerts"]), 3)

    def test_cli_json_pagine_type_et_continuation(self):
        self.insert_rows(4)
        self.insert_rows(2, kind=KIND2)
        self.insert_rows(4, app=OTHER)
        code, out, err = self.run_cli("list", "--app", APP, "--type", KIND,
                                      "--limit", "3", "--json")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual((doc["limit"], doc["complete"]), (3, False))
        self.assertEqual(len(doc["alerts"]), 3)
        self.assertTrue(doc["next_cursor"].startswith("v1."))
        keys = [row["key"] for row in doc["alerts"]]
        while doc["next_cursor"] is not None:
            code, out, err = self.run_cli(
                "list", "--app", APP, "--type", KIND,
                "--cursor", doc["next_cursor"], "--json")
            self.assertEqual(code, 0, err)
            doc = json.loads(out)
            self.assertTrue(doc["complete"])
            self.assertEqual([row["type"] for row in doc["alerts"]],
                             [KIND] * len(doc["alerts"]))
            keys.extend(row["key"] for row in doc["alerts"])
        self.assertEqual(keys, ["k0001", "k0002", "k0003", "k0004"])

    def test_cli_texte_annonce_complete_ou_tronquee(self):
        self.insert_rows(5)
        code, out, err = self.run_cli("list", "--app", APP, "--limit", "2")
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("truncated: 2 application alert(s)", lines[-1])
        cursor = lines[-1].rsplit("--cursor ", 1)[1]
        code, out, err = self.run_cli("list", "--app", APP, "--limit", "10",
                                      "--cursor", cursor)
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(lines[-1], "complete: 3 application alert(s)")
        # le mode historique n'ajoute aucune ligne d'état
        code, out, err = self.run_cli("list", "--app", APP)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(out.splitlines()), 5)

    def test_curseur_ou_limite_invalide_refusee(self):
        self.insert_rows(3)
        for argv in (("--cursor", "nope"), ("--cursor", "v1.@@@"),
                     ("--limit", "0"), ("--limit", "%d" % (app_alerts.PAGE_MAX + 1))):
            code, out, err = self.run_cli("list", *argv)
            self.assertEqual(code, 2, (argv, code, out, err))
            self.assertIn("ameesh notify list:", err)
        self.assertEqual(len(app_alerts.listing(self.db)), 3)

    def test_la_traversee_ne_livre_ni_ne_resout_rien(self):
        self.insert_rows(3)
        before = self.db.query(
            "SELECT count(*) AS rows, count(resolved_at) AS resolved"
            " FROM app_alerts")
        with mock.patch.object(app_alerts, "deliverer",
                               side_effect=AssertionError("aucune livraison")):
            seen, _ = self.traverse(app=APP, limit=2)
        self.assertEqual(len(seen), 3)
        after = self.db.query(
            "SELECT count(*) AS rows, count(resolved_at) AS resolved"
            " FROM app_alerts")
        self.assertEqual(after, before)
        self.assertEqual(after[0]["resolved"], 0)


if __name__ == "__main__":
    unittest.main()
