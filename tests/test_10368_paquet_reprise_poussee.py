# SPDX-License-Identifier: AGPL-3.0-only
"""#10368 : à la reprise d'une tentative paquet-horaire morte, publier la tête
déjà poussée et consignée au lieu de recomposer.

Constat h-20261212-07 (#10358) : le parent `paquet-horaire` est tué par un
délai après que l'enfant `paquet-auto` a poussé et consigné sa composition
(9572cc797, 14:53Z) ; le tic suivant recomposait et écrasait cette tête au
lieu de finir la publication (gel, « verdict non requis », `ci run --full`).
Témoins : une composition consignée dont la base est la cible courante et la
tête la branche est gelée puis publiée ; une cible avancée, une composition
d'une tentative antérieure, une branche déplacée, une forge illisible ou une
tête testée gardée gardent le comportement d'avant.
"""
from __future__ import annotations

import unittest

from tests.test_3845_paquet_horaire import HEAD, HEAD2, NOW, Base, FakeShell, carrier, ph

BASE = "c" * 40
TARGET2 = "d" * 40
OTHER = "e" * 40
NAME = "h-20261027-04"
BRANCH = "integration/paquet-" + NAME
RECORD = ("packet composition recorded: 2 unit(s) %s..%s (branch %s)"
          % (BASE[:12], HEAD2[:12], BRANCH))
TESTED_REF = ph.auto.TESTED_REF_PREFIX + NAME


class PushedShell(FakeShell):
    """La forge et la cible du tic : tête de branche lue, gel enregistré."""

    def __init__(self):
        super().__init__()
        self.remote = HEAD2
        self.remote_rc = 0
        self.target = BASE
        self.freeze_fail = None
        self.freezes: list[list[str]] = []
        self.object_present = True
        self.fetch_rc = 0

    def run(self, cmd, *, cwd=None, input_text=None, timeout=0):
        if cmd[0] == "git" and "ls-remote" in cmd \
                and any(BRANCH in str(arg) for arg in cmd):
            self.argvs.append(list(cmd))
            self.calls.append(list(cmd))
            if self.remote_rc:
                return ph.Result(self.remote_rc, "", "forge illisible\n")
            if not self.remote:
                return ph.Result(0, "")
            return ph.Result(0, "%s\trefs/heads/%s\n" % (self.remote, BRANCH))
        if cmd[0] == "git" and "cat-file" in cmd:
            self.argvs.append(list(cmd))
            self.calls.append(list(cmd))
            return ph.Result(0 if self.object_present else 1, "", "")
        if cmd[0] == "git" and "fetch" in cmd:
            self.argvs.append(list(cmd))
            self.calls.append(list(cmd))
            return ph.Result(self.fetch_rc, "", "" if not self.fetch_rc
                             else "fetch impossible\n")
        if cmd[0] == "git" and "rev-parse" in cmd \
                and any("origin/main" in str(arg) for arg in cmd):
            self.argvs.append(list(cmd))
            self.calls.append(list(cmd))
            return ph.Result(0, self.target + "\n")
        if cmd[0] == "ameesh" and cmd[1:3] == ["work", "milestone"]:
            self.argvs.append(list(cmd))
            self.calls.append(list(cmd))
            self.freezes.append(list(cmd))
            if self.freeze_fail is not None:
                return ph.Result(self.freeze_fail, "", "freeze refusé\n")
            sha = cmd[cmd.index("--sha") + 1]
            item = self.items.get(int(cmd[3]))
            if item is not None:
                item["freeze"] = {"declared": {"sha": sha, "at_ts": NOW}}
            return ph.Result(0, "milestone frozen added\n")
        return super().run(cmd, cwd=cwd, input_text=input_text, timeout=timeout)


class PushedBase(Base):
    def setUp(self):
        super().setUp()
        self.shell = PushedShell()
        self.ctx.shell = self.shell
        self.ctx.epoch = 289

    def dead(self, *, base=HEAD, frozen=HEAD, n=1, step="recomposition",
             publish="", after=(), attempt_ts=NOW - 3000,
             record_ts=NOW - 2900, frozen_ts=NOW - 2800, record=RECORD):
        """Une tentative morte qui a poussé et consigné `HEAD2` sur `BASE`.

        Le gel du porteur est resté sur `HEAD` (ancienne tête) : c'est le cas
        h-07, où le parent tué n'a pas fait la publication et où l'enfant n'a
        pas posé le gel de sa poussée.
        """
        item = carrier(sha=frozen, created=NOW - 3600)
        item["freeze"]["declared"]["at_ts"] = frozen_ts
        attempt = ("paquet-horaire: tentative %s n=%d base=%s par=agents-1:42 "
                   "epoque=288" % (step, n, base))
        if publish:
            attempt += " publie=" + publish
        notes = [attempt]
        if record:
            notes.append(record)
        notes += list(after)
        events = [{"note": notes[0], "created_ts": attempt_ts}]
        next_ts = record_ts
        for note in notes[1:]:
            events.append({"note": note, "created_ts": next_ts})
            next_ts += 1
        item["events"] = events
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        return item

    def autos(self):
        return [c for c in self.shell.calls
                if len(c) > 1 and str(c[1]).endswith("paquet-auto.py")]

    def ci_run(self):
        runs = self.shell.ran("ci", "run", "4000", "--full")
        return runs[-1] if runs else []

    def ci_sha(self):
        run = self.ci_run()
        return run[run.index("--sha") + 1] if run else ""


class ResumePushedTest(PushedBase):
    def test_tete_poussee_et_consignee_est_gelee_puis_publiee(self):
        item = self.dead()
        out = ph.tick(self.ctx)
        self.assertIn("#4000 : ci-full demandée sur %s" % HEAD2[:12], out)
        self.assertEqual(self.autos(), [], "aucune recomposition ne doit partir")
        self.assertEqual(len(self.shell.freezes), 1)
        frozen = self.shell.freezes[0]
        self.assertEqual(frozen[frozen.index("--sha") + 1], HEAD2)
        self.assertEqual(frozen[frozen.index("--repo") + 1], str(self.ctx.repo))
        self.assertRegex(frozen[frozen.index("--note") + 1], ph.EARLY_PUSH_RE)
        self.assertEqual(self.ci_sha(), HEAD2)
        self.assertEqual(ph.frozen_sha(item), HEAD2)
        self.assertIn(ph.MARK_CI + HEAD2, ph.marks(item))
        self.assertTrue(any(mark.startswith(ph.MARK_PUSHED + HEAD2)
                            for mark in ph.marks(item)))
        self.assertEqual(len(ph.attempts(item)), 1, "aucune tentative consommée")

    def test_gel_de_la_tete_poussee_ne_porte_pas_d_acteur_non_lie(self):
        # #10686 : le tic tourne sous `ameesh role run` (AMEESH_ROLE et époque,
        # sans identité liée) ; `--actor mesh-design` faisait refuser le gel
        # par la garde #2928 (« milestone refused: mesh-design is not a human
        # and this session has no bound agent identity »). Le gel automatique
        # repose le même geste anonyme que `paquet-auto.freeze_carrier`.
        self.dead()
        ph.tick(self.ctx)
        self.assertEqual(len(self.shell.freezes), 1)
        frozen = self.shell.freezes[0]
        self.assertNotIn("--actor", frozen)
        self.assertEqual(frozen[frozen.index("--sha") + 1], HEAD2)
        self.assertEqual(frozen[frozen.index("--repo") + 1], str(self.ctx.repo))
        self.assertEqual(self.ci_sha(), HEAD2)

    def test_tete_deja_gelee_publiee_sans_reposer_le_gel(self):
        item = self.dead(frozen=HEAD2)
        out = ph.tick(self.ctx)
        self.assertIn("ci-full demandée sur %s" % HEAD2[:12], out)
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.ci_sha(), HEAD2)
        self.assertEqual(ph.frozen_sha(item), HEAD2)

    def test_reprise_epuisee_publie_encore_la_tete_poussee(self):
        item = self.dead(n=3)
        out = ph.tick(self.ctx)
        self.assertIn("ci-full demandée sur %s" % HEAD2[:12], out)
        self.assertNotIn("reprise épuisée", out)
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.ci_sha(), HEAD2)

    def test_forge_illisible_ne_recompose_pas_par_dessus(self):
        self.dead()
        self.shell.remote_rc = 1
        out = ph.tick(self.ctx)
        self.assertIn("tête de branche illisible, reprise suspendue", out)
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(self.shell.ran("ci", "run"), [])

    def test_cible_avancee_depuis_la_composition_recompose(self):
        item = self.dead()
        self.shell.target = TARGET2
        ph.tick(self.ctx)
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(len(self.autos()), 1)
        self.assertIn("--force", self.autos()[0])
        self.assertEqual(self.ci_sha(), HEAD)

    def test_composition_d_une_tentative_anterieure_ignoree(self):
        self.dead(record_ts=NOW - 3100)
        ph.tick(self.ctx)
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(len(self.autos()), 1)

    def test_branche_deplacee_depuis_la_composition_recompose(self):
        self.dead()
        self.shell.remote = OTHER
        ph.tick(self.ctx)
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(len(self.autos()), 1)

    def test_branche_absente_recompose(self):
        self.dead()
        self.shell.remote = ""
        ph.tick(self.ctx)
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(len(self.autos()), 1)

    def test_sans_composition_consignee_recompose(self):
        self.dead(record="")
        ph.tick(self.ctx)
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(len(self.autos()), 1)

    def test_tete_testee_gardee_garde_le_chemin_publish(self):
        note = ("%sbase=%s tête=%s réf=%s"
                % (ph.auto.TESTED_MARK, BASE, HEAD2, TESTED_REF))
        item = self.dead(after=[note])
        left = ph.attempts(item)[-1]
        self.assertEqual(ph.resume_pushed(self.ctx, item, left), "")
        self.assertEqual(self.shell.freezes, [])

    def test_tentative_de_publication_morte_ne_prend_pas_ce_chemin(self):
        item = self.dead(publish="%s@%s" % (TESTED_REF, HEAD2))
        left = ph.attempts(item)[-1]
        self.assertEqual(ph.resume_pushed(self.ctx, item, left), "")
        self.assertEqual(self.shell.freezes, [])

    def test_essai_ne_gèle_ni_ne_publie(self):
        self.ctx.dry_run = True
        self.dead()
        out = ph.tick(self.ctx)
        self.assertIn("[essai]", out)
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(self.shell.ran("ci", "run"), [])
        self.assertEqual(self.autos(), [])

    def test_tete_non_recuperable_suspend_sans_recomposer(self):
        self.dead()
        self.shell.object_present = False
        self.shell.fetch_rc = 1
        out = ph.tick(self.ctx)
        self.assertIn("non récupérable, reprise suspendue", out)
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.shell.freezes, [])
        self.assertEqual(self.shell.ran("ci", "run"), [])

    def test_tete_absente_du_clone_est_rapatriee_avant_le_gel(self):
        self.dead()
        self.shell.object_present = False
        ph.tick(self.ctx)
        self.assertTrue([c for c in self.shell.calls
                         if "git" == c[0] and "fetch" in c])
        self.assertEqual(len(self.shell.freezes), 1)
        self.assertEqual(self.ci_sha(), HEAD2)

    def test_gel_refuse_arrete_sans_recomposer(self):
        self.dead()
        self.shell.freeze_fail = 1
        with self.assertRaises(ph.HoraireError):
            ph.tick(self.ctx)
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.shell.ran("ci", "run"), [])


if __name__ == "__main__":
    unittest.main()
