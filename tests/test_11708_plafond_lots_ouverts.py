# SPDX-License-Identifier: AGPL-3.0-only
"""#11708 (#11705 A2, canon §4) — plafond de lots ouverts par projet.

Témoins : au plafond (réglage du canon, ici 10), la 11e création est refusée
par chaque chemin (`work add` et sa CLI, lot ouvert d'un ticket GitHub, suite
`--parent-lot`, file d'amélioration, ouverture d'un panier, découpage) ; le
refus dit le plafond, le compte et les exceptions, et la demande entre au
panier de débordement, jamais comme lot. Chaque exception (panne, lot Nexlink
bloqué, décision signée de l'owner) passe seulement avec sa preuve, journalisée
sur le lot. Les véhicules (paquets, releases) ne comptent pas.
"""
from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from ameesh import backlog, creation_gate, mechanics, mesh_cli, open_lots_cap, work
from ameesh import file_decoupage as fd
from tests.test_l1616_mechanics import MECHANICS

from .support import PgTestCase

CAP = 10


def _doc(block: str):
    return mechanics.compile_document(
        MECHANICS.replace("projects: {}", "projects:\n" + block))


class CanonSettingTest(unittest.TestCase):
    def test_declared_cap_is_compiled_per_project(self):
        doc = _doc("  ameesh:\n    open_lots_cap: 10\n")
        self.assertEqual(doc.open_lots_cap("ameesh"), 10)
        self.assertIsNone(doc.open_lots_cap("nexlink"))

    def test_absent_cap_is_never_assumed(self):
        self.assertIsNone(_doc("  ameesh:\n    timezone: UTC\n").open_lots_cap("ameesh"))

    def test_invalid_cap_is_refused(self):
        for value in ("0", "-1", "dix", "2.5", "true"):
            with self.subTest(value=value), self.assertRaises(mechanics.MechanicsError):
                _doc("  ameesh:\n    open_lots_cap: %s\n" % value)

    def test_no_canon_no_cap(self):
        self.assertIsNone(open_lots_cap.cap_for(None, "ameesh"))
        self.assertIsNone(open_lots_cap.cap_for(mock.Mock(canon=""), "ameesh"))


class ParseTest(unittest.TestCase):
    def test_typed_proofs(self):
        self.assertEqual(open_lots_cap.parse("panne:incident:#12"),
                         open_lots_cap.CapException("panne", "incident:#12"))
        self.assertEqual(open_lots_cap.parse("panne:alert:ameesh/ci/run-1"),
                         open_lots_cap.CapException("panne", "alert:ameesh/ci/run-1"))
        self.assertEqual(open_lots_cap.parse("blocked:#42"),
                         open_lots_cap.CapException("blocked", "42"))
        self.assertEqual(open_lots_cap.parse("owner:7"),
                         open_lots_cap.CapException("owner", "7"))
        self.assertIsNone(open_lots_cap.parse(""))

    def test_malformed_or_mechanical_proofs_are_refused(self):
        for text in ("panne", "panne:source:x", "panne:incident:abc", "blocked:x",
                     "owner:", "capacite:1", "owner:decision"):
            with self.subTest(text=text), self.assertRaises(open_lots_cap.CapError):
                open_lots_cap.parse(text)


class CapTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.cap = mock.patch.object(open_lots_cap, "cap_for",
                                     side_effect=lambda cfg, project:
                                     CAP if project == "ameesh" else None)
        self.cap.start()
        self.addCleanup(self.cap.stop)

    def lot(self, title, **kw):
        kw.setdefault("app", "ameesh")
        kw.setdefault("actor", "test")
        kw.setdefault("cfg", self.cfg)
        return work.add(self.db, title=title, **kw)

    def fill(self, n=CAP):
        return [self.lot("lot %d" % i) for i in range(n)]

    def count(self):
        return int(self.db.query(
            "SELECT count(*) AS n FROM work_items WHERE app = 'ameesh'")[0]["n"])

    def overflow(self):
        return open_lots_cap.entries(self.db, project="ameesh")

    def assertRefused(self, caught, entry=True):
        text = str(caught.exception)
        self.assertIn("creation refused: project ameesh has %d open lot(s), cap %d"
                      % (CAP, CAP), text)
        for kind in ("panne:alert:", "panne:incident:", "blocked:<lot>",
                     "owner:<decision>"):
            self.assertIn(kind, text)
        if entry:
            self.assertRegex(text, r"entry #\d+ of the overflow basket")

    def notes(self, ident):
        return [row["note"] for row in work.events(self.db, int(ident), limit=None)]

    # -- la 11e création, par chaque chemin ---------------------------------
    def test_eleventh_work_add_is_refused_into_the_overflow_basket(self):
        self.fill()
        with self.assertRaises(work.WorkError) as caught:
            self.lot("la onzième", source="constat", body="détail")
        self.assertRefused(caught)
        self.assertEqual(self.count(), CAP)
        entries = self.overflow()
        self.assertEqual([(e["title"], e["source"], e["cap"], e["open_count"])
                          for e in entries], [("la onzième", "constat", CAP, CAP)])
        # rejouée, la même demande compte une tentative, pas une seconde entrée
        with self.assertRaises(work.WorkError):
            self.lot("la onzième", source="constat")
        self.assertEqual([e["attempts"] for e in self.overflow()], [2])

    def test_under_the_cap_creation_is_unchanged(self):
        self.fill(CAP - 1)
        self.lot("la dixième")
        self.assertEqual(self.count(), CAP)
        self.assertEqual(self.overflow(), [])

    def test_closed_lots_and_other_projects_do_not_count(self):
        lots = self.fill()
        work.close(self.db, int(lots[0]["id"]), abandoned=True, note="test",
                   actor="test", force="test")
        self.lot("autre projet", app="nexlink")
        self.lot("la place libérée")
        with self.assertRaises(work.WorkError):
            self.lot("la suivante")

    def test_suite_lot_is_refused(self):
        parent = self.fill()[0]
        with self.assertRaises(work.WorkError) as caught:
            self.lot("suite", parent_lot=int(parent["id"]))
        self.assertRefused(caught)
        self.assertEqual(self.overflow()[0]["parent_lot"], int(parent["id"]))

    def test_cli_and_github_ticket_lots_are_refused(self):
        self.fill()
        for extra in ((), ("--issue-ref", "manaty/ameesh#9001")):
            with self.subTest(extra=extra):
                code, out, err = self._cli(
                    "work", "add", "--title", "ticket %s" % (extra or "cli",),
                    "--app", "ameesh", "--estimate", "30m", "--actor", "test", *extra)
                self.assertNotEqual(code, 0, out)
                self.assertIn("cap %d" % CAP, err)
                self.assertIn("overflow basket", err)
        self.assertEqual(self.count(), CAP)
        self.assertEqual([e["issue_ref"] for e in self.overflow()],
                         [None, "manaty/ameesh#9001"])
        code, out, _err = self._cli("work", "overflow", "--project", "ameesh")
        self.assertEqual(code, 0)
        self.assertIn("ticket cli", out)
        self.assertIn("cap %d, %d open" % (CAP, CAP), out)

    def test_backlog_lot_and_basket_opening_are_refused(self):
        self.fill()
        with self.assertRaises(backlog.BacklogError) as caught:
            backlog.add(self.db, title="amélioration", expected_value="gain",
                        value_score=60, app="ameesh", actor="auditeur", cfg=self.cfg,
                        estimate="30m")
        self.assertRefused(caught)
        rule = backlog.Rules(lot_min_value=30, timezone="UTC", commit="c" * 40)
        with mock.patch.object(backlog, "rules", return_value=rule), \
                self.assertRaises(backlog.BacklogError):
            backlog.add(self.db, title="N1 : défaut mineur", expected_value="gain",
                        value_score=10, app="ameesh", actor="relecteur", cfg=self.cfg,
                        estimate="30m")
        self.assertEqual(self.count(), CAP)
        self.assertEqual(len(self.overflow()), 2)

    def test_line_on_an_open_basket_is_never_refused(self):
        self.fill(CAP - 1)
        rule = backlog.Rules(lot_min_value=30, timezone="UTC", commit="c" * 40)
        with mock.patch.object(backlog, "rules", return_value=rule):
            first = backlog.add(self.db, title="N1", expected_value="gain",
                                value_score=10, app="ameesh", actor="relecteur",
                                cfg=self.cfg, estimate="30m", chantier="c1")
            second = backlog.add(self.db, title="N2", expected_value="gain",
                                 value_score=10, app="ameesh", actor="relecteur",
                                 cfg=self.cfg, chantier="c1")
        self.assertTrue(first["basket_opened"])
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(self.count(), CAP)

    def test_decoupage_is_refused_by_the_gate(self):
        self.fill()
        item = mock.Mock(idle=["a"], wakeable=["a"])
        with mock.patch("ameesh.alert_briefs.project_pilots", return_value=[]), \
                mock.patch.object(fd, "body_of", return_value="corps"), \
                mock.patch.object(fd, "_losses", return_value=[]), \
                self.assertRaises(creation_gate.CreationRefused):
            fd._create(self.cfg, self.db, "ameesh", item, 0.0, 0.0, listing=[],
                       canons=[], actor="ameesh")
        self.assertEqual(self.count(), CAP)

    # -- les exceptions, seulement avec leur preuve -------------------------
    def test_outage_incident_proof(self):
        lots = self.fill()
        ident = int(lots[0]["id"])
        self.db.execute("UPDATE work_items SET type = 'bug' WHERE id = %s", (ident,))
        item = self.lot("correctif de panne #%d" % ident,
                        cap_exception="panne:incident:%d" % ident)
        self.assertIn("open lots cap exception (panne:incident:%d, cap %d): outage,"
                      " linked incident #%d" % (ident, CAP, ident),
                      self.notes(item["id"]))
        # un lot qui n'est pas un incident ouvert ne prouve rien
        with self.assertRaises(work.WorkError) as caught:
            self.lot("pas un incident #%d" % int(lots[1]["id"]),
                     cap_exception="panne:incident:%d" % int(lots[1]["id"]))
        self.assertIn("not an open incident", str(caught.exception))
        # revue #11708 : l'incident doit être cité dans l'énoncé
        with self.assertRaises(work.WorkError) as caught:
            self.lot("sans rapport", body="correctif #%d0" % ident,
                     cap_exception="panne:incident:%d" % ident)
        self.assertIn("does not cite #%d" % ident, str(caught.exception))
        # ... et être une panne du projet créé
        other = self.lot("panne ailleurs", app="nexlink", type="bug")
        with self.assertRaises(work.WorkError) as caught:
            self.lot("suite de #%d" % int(other["id"]),
                     cap_exception="panne:incident:%d" % int(other["id"]))
        self.assertIn("not an outage of project ameesh", str(caught.exception))
        self.assertEqual(self.count(), CAP + 1)

    def test_outage_alert_proof(self):
        self.fill()
        with self.assertRaises(work.WorkError):
            self.lot("alerte inconnue ameesh/ci/k1",
                     cap_exception="panne:alert:ameesh/ci/k1")
        self.db.execute(
            "INSERT INTO app_alerts (app, type, key, text, recipient) VALUES"
            " ('ameesh', 'ci', 'k1', 'rouge', 'pilote'),"
            " ('ameesh', 'ci', 'k2', 'rouge', 'pilote'),"
            " ('nexlink', 'ci', 'k3', 'rouge', 'pilote')")
        self.db.execute("UPDATE app_alerts SET resolved_at = now() WHERE key = 'k2'")
        item = self.lot("alerte connue", body="panne ameesh/ci/k1",
                        cap_exception="panne:alert:ameesh/ci/k1")
        self.assertTrue(any("linked alert ameesh/ci/k1" in note
                            for note in self.notes(item["id"])))
        # revue #11708 : non citée, résolue ou d'un autre projet : refusée
        for title, ref, why in (
                ("sans citation", "ameesh/ci/k1", "does not cite ameesh/ci/k1"),
                ("résolue ameesh/ci/k2", "ameesh/ci/k2", "no open alert"),
                ("ailleurs nexlink/ci/k3", "nexlink/ci/k3",
                 "not an outage of project ameesh")):
            with self.subTest(ref=ref), \
                    self.assertRaises(work.WorkError) as caught:
                self.lot(title, cap_exception="panne:alert:" + ref)
            self.assertIn(why, str(caught.exception))

    def test_mechanical_outage_source_must_be_the_lot_source(self):
        self.fill()
        ref = "ci-incident:manaty/ameesh:123"
        item = self.lot("incident CI", type="bug", source=ref,
                        cap_exception=open_lots_cap.panne_source(ref))
        self.assertTrue(any("mechanical source %s" % ref in note
                            for note in self.notes(item["id"])))
        with self.assertRaises(work.WorkError):
            self.lot("autre source", source="constat",
                     cap_exception=open_lots_cap.panne_source(ref))

    def test_blocked_nexlink_lot_proof(self):
        lots = self.fill()
        nexlink = self.lot("lot nexlink bloqué", app="nexlink")
        ident = int(nexlink["id"])
        # revue #11708 : un lot ouvert d'un autre projet qui n'est pas bloqué
        # ne prouve rien
        with self.assertRaises(work.WorkError) as caught:
            self.lot("déblocage de #%d" % ident, cap_exception="blocked:%d" % ident)
        self.assertIn("is not blocked (state intake)", str(caught.exception))
        self.db.execute("UPDATE work_items SET state = 'blocked' WHERE id = %s",
                        (ident,))
        item = self.lot("déblocage de #%d" % ident, cap_exception="blocked:%d" % ident)
        self.assertTrue(any("blocked lot #%d of project nexlink" % ident in note
                            for note in self.notes(item["id"])))
        # bloqué, mais non cité dans l'énoncé : sans rapport
        with self.assertRaises(work.WorkError) as caught:
            self.lot("autre sujet", cap_exception="blocked:%d" % ident)
        self.assertIn("does not cite #%d" % ident, str(caught.exception))
        with self.assertRaises(work.WorkError) as caught:
            self.lot("même projet #%d" % int(lots[0]["id"]),
                     cap_exception="blocked:%d" % int(lots[0]["id"]))
        self.assertIn("not a lot of another project", str(caught.exception))

    def test_signed_owner_decision_proof(self):
        self.fill()
        signed = {"id": 77, "state": "answered", "project": "ameesh",
                  "options": [{"key": "a", "label": "open-lot:ameesh demande #77"},
                              {"key": "b",
                               "label": "refuser open-lot:ameesh demande #77"}],
                  "answer": {"channel": "signed", "by": "human:owner", "option": "a"}}

        def attempt(view, title, proof=(True, ""), **kw):
            with mock.patch("ameesh.decisions.get", return_value=view), \
                    mock.patch("ameesh.decisions.verify_proof", return_value=proof), \
                    mock.patch("ameesh.decisions.require_current", return_value=None):
                return self.lot(title, cap_exception="owner:77", **kw)

        unsigned = dict(signed, answer={"channel": "chat", "by": "human:owner",
                                        "option": "a"})
        with self.assertRaises(work.WorkError) as caught:
            attempt(unsigned, "demande #77")
        self.assertIn("no signed answer", str(caught.exception))
        # revue #11708 : une décision signée sans rapport ne passe pas
        with self.assertRaises(work.WorkError) as caught:
            attempt(signed, "autre sujet")
        self.assertIn("does not cite #77", str(caught.exception))
        for project in ("nexlink", None):
            with self.subTest(project=project), \
                    self.assertRaises(work.WorkError) as caught:
                attempt(dict(signed, project=project), "demande #77")
            self.assertIn("does not concern project ameesh", str(caught.exception))
        # l'option signée doit demander CETTE création : marqueur et titre exact
        refused = dict(signed, answer=dict(signed["answer"], option="b"))
        for view, title in ((refused, "demande #77"), (signed, "autre titre #77"),
                            (dict(signed, options=[{"key": "a",
                                                    "label": "oui demande #77"}]),
                             "demande #77")):
            with self.subTest(title=title), \
                    self.assertRaises(work.WorkError) as caught:
                attempt(view, title)
            self.assertIn("is not this creation", str(caught.exception))
        with self.assertRaises(work.WorkError):
            attempt(signed, "demande #77", proof=(False, "key revoked since"))
        self.assertEqual(self.count(), CAP)
        item = attempt(signed, "Demande  #77")
        self.assertTrue(any("signed decision #77 by human:owner" in note
                            for note in self.notes(item["id"])))
        # une décision, une création
        with self.assertRaises(work.WorkError) as caught:
            attempt(signed, "demande #77")
        self.assertIn("decision #77 already opened lot #%d" % int(item["id"]),
                      str(caught.exception))

    def test_owner_option_marker_is_exact(self):
        ok = open_lots_cap.owner_option_requests
        self.assertTrue(ok(" Open-lot:ameesh  Titre X ", project="ameesh",
                           title="titre  x"))
        # revue #11708 : le libellé est la création, sans autre mot
        for label in ("refuser open-lot:ameesh Titre X",
                      "open-lot:ameesh Titre X : non",
                      "oui open-lot:ameesh Titre X",
                      "open-lot:ameesh-dev Titre X",
                      "reopen-lot:ameesh Titre X",
                      "open-lot:ameesh Titre"):
            with self.subTest(label=label):
                self.assertFalse(ok(label, project="ameesh", title="Titre X"))
        self.assertFalse(ok("open-lot:ameesh ", project="ameesh", title=""))
        self.assertEqual(open_lots_cap.owner_option_label("ameesh", " a  b "),
                         "open-lot:ameesh a b")

    # -- les véhicules -------------------------------------------------------
    def test_vehicles_are_excluded_from_the_count_and_never_refused(self):
        self.fill(CAP - 1)
        self.db.execute(
            "INSERT INTO work_items (type, app, title, state, branch, source) VALUES"
            " ('evolution', 'ameesh', 'paquet', 'qa', 'integration/paquet-h-1', ''),"
            " ('evolution', 'ameesh', 'release', 'qa', 'release/2.0.0', ''),"
            " ('evolution', 'ameesh', 'go', 'intake', NULL, 'release'),"
            " ('evolution', 'ameesh', 'pré', 'intake', NULL,"
            "  'release-preflight:ameesh:2.0.0'),"
            " ('evolution', 'ameesh', 'passe', 'intake', NULL,"
            "  'release-handoff:ameesh:2.0.0')")
        self.assertEqual(open_lots_cap.count_open(self.db, "ameesh"), CAP - 1)
        self.lot("la dixième")
        self.assertTrue(open_lots_cap.is_vehicle(branch="integration/paquet-h-2"))
        self.assertIsNone(open_lots_cap.resolve(
            self.cfg, self.db, project="ameesh", branch="integration/paquet-h-2",
            title="Paquet", source=""))

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("ameesh.config.load", return_value=self.cfg), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = mesh_cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()


if __name__ == "__main__":
    unittest.main()
