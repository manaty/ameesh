# SPDX-License-Identifier: AGPL-3.0-only
"""#11870 : paquet rouge — retrait seul des unités désignées, doute au pilote.

h-20270102-04 : la ci-full rougit sur un test à égalité entre deux unités
(#3801) ; le tic consigne, écrit une fois au pilote, et personne ne recompose
pendant 20 min. Témoins : un rouge attribué (bissection des préfixes ou
fichier du test propre à une seule unité) retire l'unité et recompose sans
elle, même si un autre test reste douteux ; un rouge ambigu ne recompose pas,
prévient le pilote en urgent, et la veille du tic release le relance toutes
les 5 min jusqu'au geste.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from tests import test_3845_paquet_horaire as base
from ameesh import packet_red_relaunch as relaunch

ph = base.ph
HEAD = base.HEAD
NOW = base.NOW
TA = "tests.test_x.T.test_a"
TB = "tests.test_y.T.test_b"
MANIFEST = base.MANIFEST.replace("## Composition", "Base : main `%s`\n\n## Composition"
                                 % ("c" * 40))


def two_red_run():
    """TA attribué à #3801 ; TB à égalité entre #3801 et #3807."""
    return {"run_id": "88", "head_sha": HEAD, "status": "failure", "url": "u",
            "failures": [{"test": test, "part": "psycopg 1/8", "inherited": False}
                         for test in (TA, TB)],
            "attribution": {"status": "ok", "tests": [
                {"test": TA, "status": "probable",
                 "units": [{"lot": 3801, "best": 4}, {"lot": 3807, "best": 1}]},
                {"test": TB, "status": "probable",
                 "units": [{"lot": 3801, "best": 4}, {"lot": 3807, "best": 4}]}]}}


class RedRecomposeTest(base.Base):
    def open_carrier(self, run):
        item = base.carrier(notes=(ph.MARK_CI + HEAD,))
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        for lot in (3801, 3807):
            self.shell.items[lot] = {"id": lot, "assignee": "auteur-%d" % lot}
        self.shell.ci[4000] = {"runs": [run]}
        self.shell.recomposed_head = base.HEAD2
        return item

    def autos(self):
        return [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]

    def test_classify_garde_le_doute_a_part(self):
        verdict = ph.classify(two_red_run())
        self.assertTrue(verdict.deterministic)
        self.assertEqual((verdict.lots, verdict.tests, verdict.ambiguous),
                         ([3801], [TA], [TB]))
        only_tie = base.red_run(best=(3801, 3807))
        verdict = ph.classify(only_tie)
        self.assertFalse(verdict.deterministic)
        self.assertEqual(verdict.ambiguous, [TA])
        self.assertIn("2 unités à égalité", verdict.why)

    def test_situe_avant_un_prefixe_non_concluant_reste_retire(self):
        """TA rougit dès u1 ; u2 ne conclut pas pour TB : TA garde sa preuve,
        #3801 est retiré et recomposé, TB est le doute dit au pilote."""
        self.manifest = MANIFEST
        self.open_carrier(two_red_run())

        def replay(ctx, sha, tests):
            if sha == HEAD:
                return ph.Replay("red", failed=tuple(tests))
            if sha == "035249f49":
                return ph.Replay("red", failed=(TA,))
            if sha == "6f5d44e94":
                return ph.Replay("inconclusive", "délai dépassé")
            raise AssertionError(sha)

        ph.replay_locally = replay
        ph.tick(self.ctx)
        autos = self.autos()
        self.assertEqual(len(autos), 1)
        excluded = [autos[0][i + 1] for i, a in enumerate(autos[0]) if a == "--exclude"]
        self.assertEqual(excluded, ["3801"])
        pilot = [body for to, body in self.shell.mails if to == "mesh-design"]
        self.assertTrue(any("sans unité attribuée" in body and TB in body
                            for body in pilot))

    def test_doute_sur_un_test_n_empeche_pas_le_retrait_situe(self):
        self.manifest = MANIFEST
        self.open_carrier(two_red_run())

        def replay(ctx, sha, tests):
            if sha == HEAD:
                return ph.Replay("red", failed=tuple(tests))
            if sha == "035249f49":
                return ph.Replay("red", failed=(TA,))
            # TB ne rougit qu'en tête : vert sur tous les préfixes (instable)
            return ph.Replay("green", "vert en local (1 test(s))")

        ph.replay_locally = replay
        ph.tick(self.ctx)
        autos = self.autos()
        self.assertEqual(len(autos), 1)
        self.assertEqual(autos[0][autos[0].index("--exclude") + 1], "3801")
        self.assertNotIn("3807", autos[0])
        self.assertIn("auteur-3801", [to for to, _ in self.shell.mails])
        self.assertNotIn("auteur-3807", [to for to, _ in self.shell.mails])
        pilot = [body for to, body in self.shell.mails if to == "mesh-design"]
        self.assertTrue(any("instable" in body and TB in body for body in pilot))
        self.assertEqual(len(self.shell.ran("work", "move", "3801", "build")), 1)
        run = self.shell.ran("ci", "run", "4000", "--full")
        self.assertEqual([c[c.index("--sha") + 1] for c in run], [base.HEAD2])

    def test_ambigu_rouge_des_la_base_ne_designe_pas_la_premiere_unite(self):
        self.manifest = MANIFEST
        self.open_carrier(base.red_run(best=(3801, 3807)))
        shas = []

        def replay(ctx, sha, tests):
            shas.append(sha)
            return ph.Replay("red", failed=tuple(tests))   # rouge partout, base comprise

        ph.replay_locally = replay
        self.assertIn("rouge consigné", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.shell.ran("work", "move"), [])
        self.assertIn("c" * 40, shas)

    def test_ambigu_situe_a_la_premiere_unite_vert_sur_la_base_est_retire(self):
        self.manifest = MANIFEST
        self.open_carrier(base.red_run(best=(3801, 3807)))

        def replay(ctx, sha, tests):
            if sha == "c" * 40:
                return ph.Replay("green", "vert en local (1 test(s))")
            return ph.Replay("red", failed=tuple(tests))

        ph.replay_locally = replay
        ph.tick(self.ctx)
        autos = self.autos()
        self.assertEqual(autos[0][autos[0].index("--exclude") + 1], "3801")

    def test_prefixes_non_concluants_fichier_propre_a_une_unite(self):
        self.manifest = MANIFEST
        self.open_carrier(base.red_run(best=(3801, 3807)))
        run = self.shell.run

        def git(cmd, **kw):
            if cmd[0] == "git" and "diff" in cmd and "--name-only" in cmd:
                self.shell.calls.append(list(cmd))
                changed = {"035249f49": "src/a.py\n",
                           "6f5d44e94": "src/b.py\ntests/test_x.py\n"}[cmd[-1]]
                return ph.Result(0, changed)
            return run(cmd, **kw)

        self.shell.run = git

        def replay(ctx, sha, tests):
            if sha == HEAD:
                return ph.Replay("red", failed=tuple(tests))
            return ph.Replay("inconclusive", "délai dépassé")

        ph.replay_locally = replay
        ph.tick(self.ctx)
        autos = self.autos()
        self.assertEqual(len(autos), 1)
        self.assertEqual(autos[0][autos[0].index("--exclude") + 1], "3807")
        self.assertEqual(autos[0][autos[0].index("--exclude-reason") + 1],
                         ph.EXCLUDE_CI_FULL_FILE_REASON)
        author = [body for to, body in self.shell.mails if to == "auteur-3807"]
        self.assertTrue(author and "fichier du test" in author[0])

    def test_rouge_ambigu_pilote_en_urgent_sans_recomposition(self):
        self.manifest = MANIFEST
        item = self.open_carrier(base.red_run(best=(3801, 3807)))

        def replay(ctx, sha, tests):
            if sha == HEAD:
                return ph.Replay("red", failed=tuple(tests))
            return ph.Replay("inconclusive", "délai dépassé")

        ph.replay_locally = replay
        out = ph.tick(self.ctx)
        self.assertIn("rouge consigné", out)
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.shell.ran("work", "move"), [])
        sends = [c for c in self.shell.argvs if c[:2] == ["agent-mail", "send"]
                 and c[2] == "mesh-design"]
        self.assertEqual(len(sends), 1)
        self.assertIn("--urgent", sends[0])
        marks = [n for n in ph.marks(item) if n.startswith(ph.MARK_RED + "77")]
        self.assertEqual(len(marks), 1)
        red = relaunch.episode([{"id": 1, "note": marks[0], "created_ts": NOW}])
        self.assertEqual((red["sha"], red["pilot"], red["run"]),
                         (HEAD, "mesh-design", "77"))
        # consigné une fois : le tic suivant ne réécrit pas, la veille relance
        ph.tick(self.ctx)
        self.assertEqual(len([c for c in self.shell.argvs
                              if c[:2] == ["agent-mail", "send"]]), 1)

    def test_instable_seul_reste_urgent_la_tete_reste_rouge(self):
        self.manifest = MANIFEST
        item = self.open_carrier(base.red_run())

        def replay(ctx, sha, tests):
            if sha == HEAD:
                return ph.Replay("red", failed=tuple(tests))
            return ph.Replay("green", "vert en local (1 test(s))")

        ph.replay_locally = replay
        ph.tick(self.ctx)
        self.assertEqual(self.autos(), [])
        self.assertTrue(any(relaunch.episode([{"id": 1, "note": n}])
                            for n in ph.marks(item)))

    def test_echec_de_job_sans_test_reste_un_courrier_simple(self):
        item = self.open_carrier(base.red_run(part="job"))
        ph.tick(self.ctx)
        sends = [c for c in self.shell.argvs if c[:2] == ["agent-mail", "send"]]
        self.assertEqual(len(sends), 1)
        self.assertNotIn("--urgent", sends[0])
        self.assertFalse(any(relaunch.episode([{"id": 1, "note": n}])
                             for n in ph.marks(item)))


    def test_ecarte_par_la_base_n_est_pas_reattribue_par_son_fichier(self):
        """B #278586 : TA (égalité) situé à u1 mais rouge sur la base ; u2 ne
        conclut pas pour TB. Le fichier de TA, changé par la seule u2, ne
        désigne pas #3807 : aucun retrait, doute au pilote."""
        self.manifest = MANIFEST
        run = two_red_run()
        run["attribution"]["tests"] = [
            {"test": TA, "status": "probable",
             "units": [{"lot": 3801, "best": 4}, {"lot": 3807, "best": 4}]},
            {"test": TB, "status": "probable",
             "units": [{"lot": 3801, "best": 4}, {"lot": 3807, "best": 1}]}]
        self.open_carrier(run)
        git_run = self.shell.run

        def git(cmd, **kw):
            if cmd[0] == "git" and "diff" in cmd and "--name-only" in cmd:
                self.shell.calls.append(list(cmd))
                changed = {"035249f49": "src/a.py\n",
                           "6f5d44e94": "src/b.py\ntests/test_x.py\n"}[cmd[-1]]
                return ph.Result(0, changed)
            return git_run(cmd, **kw)

        self.shell.run = git

        def replay(ctx, sha, tests):
            if sha in (HEAD, "c" * 40):
                return ph.Replay("red", failed=tuple(tests))
            if sha == "035249f49":
                return ph.Replay("red", failed=(TA,))
            if sha == "6f5d44e94":
                return ph.Replay("inconclusive", "délai dépassé")
            raise AssertionError(sha)

        ph.replay_locally = replay
        self.assertIn("rouge consigné", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.shell.ran("work", "move"), [])
        self.assertNotIn("auteur-3807", [to for to, _ in self.shell.mails])


class ConstantsTest(unittest.TestCase):
    def test_script_et_veille_lisent_la_meme_marque(self):
        self.assertEqual(relaunch.MARK_RED, ph.MARK_RED)
        self.assertEqual(relaunch.TAKEN_PREFIX, ph.RED_TAKEN_PREFIX)
        self.assertEqual(relaunch.RELAUNCH_S, ph.RED_RELAUNCH_S)
        self.assertEqual(relaunch.ATTEMPT_PREFIX, ph.MARK_ATTEMPT)


SHA = "d" * 40


def red_note(run="91", sha=SHA, pilot="mesh-design"):
    return (ph.MARK_RED + "%s : préfixe 1 (#1) non concluant : délai%s"
            % (run, ph.RED_AMBIGUOUS_TAG % (sha, pilot)))


class RelaunchTest(unittest.TestCase):
    """La veille du tic release (chaque minute) : relance toutes les 5 min."""

    def setUp(self):
        self.sent = []
        self.noted = []
        self.events = [{"id": 10, "note": "paquet-horaire: ci demandée " + SHA,
                        "created_ts": NOW - 3600},
                       {"id": 11, "note": red_note(), "created_ts": NOW - 400}]
        self.row = {"id": 4000, "branch": "integration/paquet-h-x", "frozen_sha": SHA}
        self.runs = [{"run_id": "91", "head_sha": SHA, "status": "failure"}]

    def tick(self, now):
        def note(db, carrier, text, actor=""):
            self.noted.append(text)
            self.events.append({"id": len(self.events) + 100, "note": text,
                                "created_ts": now})
        with mock.patch.object(relaunch.work, "events_noted",
                               lambda db, c, p, s: list(self.events)), \
                mock.patch.object(relaunch.work, "note", note):
            return relaunch.watch(None, None, SimpleNamespace(name="ameesh"),
                                  now=now, carriers=[self.row],
                                  runs_of=lambda carrier: self.runs,
                                  send=lambda *a: self.sent.append(a))

    def test_relance_urgente_toutes_les_cinq_minutes_jusqu_au_geste(self):
        out = self.tick(NOW)
        self.assertEqual([r.get("action") for r in out], ["relaunched"])
        recipient, body, payload, carrier = self.sent[0]
        self.assertEqual((recipient, carrier), ("mesh-design", 4000))
        self.assertTrue(payload["urgent"])
        self.assertIn("relance 1", body)
        # une minute plus tard : rien ; cinq minutes après la relance : relance 2
        self.assertEqual(self.tick(NOW + 60), [])
        self.assertEqual(len(self.sent), 1)
        self.tick(NOW + 300)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("relance 2", self.sent[1][1])

    def test_marque_recente_attend_cinq_minutes(self):
        self.events[-1]["created_ts"] = NOW - 120
        self.assertEqual(self.tick(NOW), [])

    def test_recomposition_arrete_la_relance(self):
        self.events.append({"id": 12, "note": ph.MARK_ATTEMPT + "recomposition n=1",
                            "created_ts": NOW - 100})
        self.assertEqual(self.tick(NOW), [])

    def test_prise_en_main_explicite_arrete_la_relance(self):
        self.events.append({"id": 12, "note": ph.RED_TAKEN_PREFIX + "je bissecte",
                            "created_ts": NOW - 100})
        self.assertEqual(self.tick(NOW), [])

    def test_ci_full_redemandee_ou_run_relance_arrete_la_relance(self):
        self.events.append({"id": 12, "note": "ci-label applied pr=1 label=x sha=%s "
                            "base=e" % SHA, "created_ts": NOW - 100})
        self.assertEqual(self.tick(NOW), [])
        self.events.pop()
        self.runs = [{"run_id": "91", "head_sha": SHA, "status": "running"}]
        self.assertEqual(self.tick(NOW), [])

    def test_ancien_run_de_la_tete_n_est_pas_un_geste(self):
        """B #278586 : un run de la même tête antérieur à la marque ne coupe
        pas la relance ; un run créé après la marque la coupe."""
        self.runs = [{"run_id": "91", "head_sha": SHA, "status": "failure",
                      "created_ts": NOW - 900},
                     {"run_id": "90", "head_sha": SHA, "status": "success",
                      "created_ts": NOW - 3000, "first_seen_ts": NOW - 2990}]
        self.assertEqual([r.get("action") for r in self.tick(NOW)], ["relaunched"])
        self.runs.insert(0, {"run_id": "92", "head_sha": SHA, "status": "failure",
                             "created_ts": NOW - 50})
        self.assertEqual(self.tick(NOW + 300), [])
        # instant illisible : rien inventé, la relance continue
        self.runs[0] = {"run_id": "92", "head_sha": SHA, "status": "failure"}
        self.assertEqual([r.get("action") for r in self.tick(NOW + 300)], ["relaunched"])

    def test_gel_deplace_ou_rouge_sans_marque_ne_relance_pas(self):
        self.row["frozen_sha"] = "e" * 40
        self.assertEqual(self.tick(NOW), [])
        self.row["frozen_sha"] = SHA
        self.events.append({"id": 12, "note": ph.MARK_RED + "92 : échec de job sans test",
                            "created_ts": NOW - 350})
        self.assertEqual(self.tick(NOW), [])

    def test_envoi_rate_sans_note_retente(self):
        def boom(*a):
            raise RuntimeError("relais")
        with mock.patch.object(relaunch.work, "events_noted",
                               lambda db, c, p, s: list(self.events)):
            out = relaunch.watch(None, None, SimpleNamespace(name="ameesh"), now=NOW,
                                 carriers=[self.row], runs_of=lambda c: self.runs,
                                 send=boom)
        self.assertEqual(out[0]["result"], "not-delivered")


class TickHookTest(unittest.TestCase):
    def test_le_tic_release_passe_par_la_relance(self):
        import tempfile
        from ameesh import packet_automerge, packet_watch
        from tests.test_2601_packet_watch import Hourly, at, cfg_with
        rows = [{"project": "ameesh", "result": "packet-red-relaunch",
                 "carrier": 4000, "action": "relaunched"}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(packet_watch, "check",
                                  return_value={"project": "ameesh", "result": "grace"}), \
                mock.patch.object(packet_automerge, "watch", return_value=[]), \
                mock.patch.object(relaunch, "watch", return_value=rows) as hook:
            out = packet_watch.tick(cfg_with(tmp), None, now=at(4, 5),
                                    rules_of=lambda name: Hourly(), gh="gh")
        hook.assert_called_once()
        self.assertEqual(out[-1]["action"], "relaunched")


if __name__ == "__main__":
    unittest.main()
