# SPDX-License-Identifier: AGPL-3.0-only
"""#3845 : paquet horaire déclenché par minuterie (scripts/paquet-horaire.py).

Le tic est piloté par une fausse coquille : aucune base, aucune forge. Les
témoins : rien n'est créé sans lot prêt ni pendant une réservation ; une
composition propre pose « verdict non requis » et demande la ci-full ; une
résolution laisse ce geste au pilote ; un rouge attribué à une seule unité la
retire et recompose une fois, en écrivant à son auteur ; un rouge non concluant
ne retire rien ; le porteur est créé avec son estimation (garde L157 de la
vraie CLI) ; une tentative morte (arrêt, échec) est reprise sur le même
porteur, bornée, puis signalée une fois.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "paquet_horaire", ROOT / "scripts" / "paquet-horaire.py")
ph = importlib.util.module_from_spec(SPEC)
sys.modules["paquet_horaire"] = ph
SPEC.loader.exec_module(ph)

HEAD = "a" * 40
HEAD2 = "b" * 40
ZONE = ph.ZoneInfo("Europe/Paris")
NOW = datetime(2026, 10, 27, 10, 25, tzinfo=ZONE).timestamp()

MANIFEST = """# Paquet

## Composition (2 unités)

| unité | lot(s) | source | commit | note |
|---|---|---|---|---|
| 1 | #3801 | `035249f490d2` | `035249f49` | composition |
| 2 | #3807 | `6f5d44e941c4` | `6f5d44e94` | composition |
"""
RESOLVED = MANIFEST.replace("| 1 | #3801 | `035249f490d2` | `035249f49` | composition |",
                            "| 1 | #3779, #3755 | `404177ae7c83` | `51762f6fa8b1` | résolution |")

#: #7691, cas h-04 (run 44027465689) : #3801 devine u1 (#7629), mais le rouge
#: apparaît à u2 (#7654) et u4 (#7634). Les commits sont les têtes cumulées
#: (`base + u1`, …) que le rejeu des préfixes doit suivre.
H04_MANIFEST = """# Paquet

## Composition (4 unités, 4 lots)

| unité | lot(s) | source | commit | note |
|---|---|---|---|---|
| 1 | #7629 | `111111111111` | `111111111111` | composition |
| 2 | #7654 | `222222222222` | `222222222222` | composition |
| 3 | #7659 | `333333333333` | `333333333333` | composition |
| 4 | #7634 | `444444444444` | `444444444444` | composition |
"""
T2179 = "tests.test_2179_attribution.T.test_2179"
T4572 = "tests.test_4572_attribution.T.test_4572"
T5035 = "tests.test_5035_attribution.T.test_5035"
H04_TESTS = (T2179, T4572, T5035)


def _logical(cmd, input_text):
    """#7091 : un texte passé par l'entrée standard (« - ») est relu à sa
    place, pour que les tests lisent la commande telle qu'elle porte."""
    if input_text is None or "-" not in cmd[1:]:
        return list(cmd)
    cmd = list(cmd)
    cmd[cmd.index("-", 1)] = input_text
    return cmd


class FakeShell:
    def __init__(self):
        self.calls: list[list[str]] = []
        #: #7091 : argv réellement passés (sans substitution de stdin).
        self.argvs: list[list[str]] = []
        self.mails: list[tuple[str, str]] = []
        self.lists: dict[str, list] = {}
        self.items: dict[int, dict] = {}
        self.ci: dict[int, dict] = {}
        self.agents: list[dict] = []
        self.auto_out = "manifeste reviews/x.md : tête %s\n" % HEAD
        self.auto_rc = 0
        #: #6891 : codes successifs de `paquet-auto` (le dernier se répète).
        self.auto_rcs: list[int] = []
        self.added: list[list[str]] = []
        self.clock = NOW
        #: #4506 : la tête gelée est-elle un ancêtre de origin/<cible> ?
        self.ancestor = False
        #: #6665 : une recomposition réussie regèle le porteur sur une tête
        #: neuve ; `None` garde la tête gelée (composition sans effet).
        self.recomposed_head: str | None = None
        #: #6933 : `work reviewer --no-verdict` refusé à l'acteur
        self.refuse_waiver = False
        self.waiver_rc: tuple[int, str] | None = None
        #: #8247 : clôture refusée (rc, sortie, erreur), ou course exacte d'un
        #: autre acteur qui a déjà clos le lot avant l'appel.
        self.close_rc: tuple[int, str, str] | None = None
        self.close_already = False
        #: #8247 : le porteur est clos par un autre acteur pendant la
        #: composition (avant la fin de `paquet-auto`).
        self.close_on_auto = False
        #: #9971 : réponse de `ci run` (rc, sortie, erreur) ; None = acceptée
        self.ci_run: tuple[int, str, str] | None = None

    def run(self, cmd, *, cwd=None, input_text=None, timeout=0):
        self.argvs.append(list(cmd))
        if cmd[0] == "agent-mail":
            self.calls.append(list(cmd))
            self.mails.append((cmd[2], input_text))
            return ph.Result(0)
        cmd = _logical(cmd, input_text)
        self.calls.append(cmd)
        if cmd[0] == "gh":
            # #5696 : forge illisible par défaut, le relevé d'ameesh fait foi
            return ph.Result(1, "", "gh absent du banc")
        if cmd[0] == "git":
            if "ls-remote" in cmd:
                return ph.Result(0, "%s\trefs/heads/integration/paquet-h-20261027-03\n" % HEAD)
            if "merge-base" in cmd and "--is-ancestor" in cmd:
                return ph.Result(0 if self.ancestor else 1)
            return ph.Result(0)
        if cmd[0] == "ameesh":
            args = cmd[1:]
            if args[:1] == ["list"]:
                return ph.Result(0, json.dumps(self.agents))
            if args[:2] == ["work", "list"]:
                state = args[args.index("--state") + 1] if "--state" in args else ""
                return ph.Result(0, json.dumps(self.lists.get(state, [])))
            if args[:2] == ["work", "add"]:
                self.added.append(args)
                return ph.Result(0, "lot #4000 created in intake: x\n")
            if args[:2] == ["work", "show"]:
                if int(args[2]) not in self.items:
                    # #6538 : un lot inconnu du banc échoue comme `work show`
                    return ph.Result(1, "", "lot #%s not found\n" % args[2])
                return ph.Result(0, json.dumps(self.items[int(args[2])]))
            if args[:2] == ["work", "reviewer"] and "--no-verdict" in args:
                if self.refuse_waiver:
                    return ph.Result(1, "", "error: designation refused: %s is neither a "
                                     "human, an orchestrator nor a design agent\n"
                                     % args[args.index("--actor") + 1])
                if self.waiver_rc:
                    return ph.Result(self.waiver_rc[0], "", self.waiver_rc[1])
            if args[:2] == ["ci", "run"] and self.ci_run is not None:
                return ph.Result(*self.ci_run)
            if args[:2] == ["ci", "status"]:
                return ph.Result(0, json.dumps(self.ci.get(int(args[2]), {"runs": []})))
            if args[:2] == ["work", "note"]:
                item = self.items.get(int(args[2]))
                if item is not None:
                    self.clock += 1
                    item.setdefault("events", []).append(
                        {"note": args[3], "created_ts": self.clock})
            if args[:2] == ["work", "close"]:
                if self.close_already:
                    item = self.items.get(int(args[2]))
                    if item is not None:
                        item["state"] = "closed"
                        item["close_reason"] = "abandoned"
                    return ph.Result(1, "", "error: lot %s already closed: "
                                     "nothing to close\n" % args[2])
                if self.close_rc:
                    return ph.Result(*self.close_rc)
            return ph.Result(0, "ok\n")
        if str(cmd[1]).endswith("paquet-auto.py"):
            if self.close_on_auto:
                carrier_id = int(cmd[cmd.index("--carrier") + 1])
                item = self.items.get(carrier_id)
                if item is not None:
                    item["state"] = "closed"
                    item["close_reason"] = "abandoned"
            rc = self.auto_rcs.pop(0) if self.auto_rcs else self.auto_rc
            if self.recomposed_head and "--keep-composition" in cmd and rc == 0:
                for item in self.items.values():
                    if item.get("freeze"):
                        item["freeze"] = {"declared": {"sha": self.recomposed_head}}
            return ph.Result(rc, self.auto_out)
        raise AssertionError("commande inattendue : %r" % cmd)

    def ran(self, *prefix) -> list[list[str]]:
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)
                or (len(c) > 1 and c[1:1 + len(prefix)] == list(prefix))]


def carrier(lot=4000, *, sha=HEAD, notes=(), title="Paquet horaire h-20261027-04 — x",
            source="paquet-horaire (#3845), minuterie", created=NOW - 600):
    return {"id": lot, "app": "ameesh", "title": title, "source": source,
            "state": "qa", "branch": "integration/paquet-h-20261027-04",
            "branch_target": "main", "created_ts": created, "assignee": "mesh-design",
            "freeze": {"declared": {"sha": sha}} if sha else {},
            "events": [{"note": n} for n in notes]}


def red_run(*, attribution=True, best=(3801,), status="failure", part="psycopg 1/8"):
    test = "tests.test_x.T.test_a"
    run = {"run_id": "77", "head_sha": HEAD, "status": status, "url": "u",
           "failures": [{"test": test, "part": part, "inherited": False}]}
    if attribution:
        run["attribution"] = {"status": "ok", "tests": [{
            "test": test, "status": "probable",
            "units": [{"lot": lot, "best": 4} for lot in best]
            + [{"lot": 3807, "best": 1}]}]}
    return run


def h04_run():
    """#7691 : trois rouges, tous attribués par #3801 à u1 (#7629)."""
    failures = [{"test": test, "part": "psycopg 1/8", "inherited": False}
                for test in H04_TESTS]
    return {"run_id": "44027465689", "head_sha": HEAD, "status": "failure",
            "url": "u", "failures": failures,
            "attribution": {"status": "ok", "tests": [{
                "test": test, "status": "probable",
                "units": [{"lot": 7629, "best": 4}, {"lot": 7654, "best": 2},
                          {"lot": 7634, "best": 1}]} for test in H04_TESTS]}}



class FakeLease:
    """#5941 : le bail de composition d'un banc sans base."""

    def __init__(self, *, owner="paquet-horaire:hote:42:abc", acquired=True,
                 holder=""):
        self.owner = owner
        self.acquired = acquired
        self.holder = holder
        self.epoch = 1 if acquired else None
        self.released = 0
        self.closed = False

    def acquire(self):
        if self.acquired:
            self.epoch = 1
        return self.acquired

    def release(self):
        if self.epoch is not None:
            self.released += 1
        self.epoch = None
        return True

    def describe(self):
        return self.holder or self.owner

    def close(self):
        self.closed = True


class Base(unittest.TestCase):
    def setUp(self):
        self.shell = FakeShell()
        self.ctx = ph.Context(repo=ROOT, target="main", project="ameesh",
                              pilot="mesh-design", actor="mesh-design",
                              shell=self.shell, python="python3", now=NOW,
                              contract_publication="legacy",
                              zone=ZONE)
        self._saved = (ph.ready_lots, ph.manifest_at, ph.replay_locally,
                       ph.auto.composition_holder)
        self.ready = [3801, 3807]
        self.manifest = MANIFEST
        self.replay = ""
        ph.ready_lots = lambda ctx: list(self.ready)
        ph.manifest_at = lambda ctx, item, sha: self.manifest
        ph.replay_locally = lambda ctx, sha, tests: self.replay
        # #4329 : le verrou de composition est lu dans le `.git` du checkout ;
        # les témoins du tic le remplacent pour ne pas dépendre du dépôt réel
        # (guest de prévalidation sans histoire, safe.directory, etc.). Les
        # témoins du verrou le patchent explicitement dans leur with.
        ph.auto.composition_holder = lambda repo, name: None

    def tearDown(self):
        (ph.ready_lots, ph.manifest_at, ph.replay_locally,
         ph.auto.composition_holder) = self._saved


class SnapshotManifestTest(Base):
    """#7478: exercise the actual hourly reader, not the Base rendering stub."""

    def setUp(self):
        super().setUp()
        ph.manifest_at = self._saved[1]
        self.receipt = {"id": 7, "payload": {"manifest": MANIFEST}}

    def test_publish_without_git_manifest_reads_exact_snapshot_and_requests_ci(self):
        from ameesh import packet_snapshot
        row = carrier()
        self.shell.items[row["id"]] = row
        with mock.patch.object(packet_snapshot, "lookup", return_value=self.receipt) as lookup, \
             mock.patch.object(ph.auto, "git", side_effect=AssertionError("no Git manifest")):
            result = ph.publish(self.ctx, row)
        self.assertIn("ci-full demandée", result)
        self.assertEqual(HEAD, lookup.call_args.kwargs["head"])
        self.assertEqual(row["branch"], lookup.call_args.kwargs["branch"])
        self.assertEqual(self.ctx.target, lookup.call_args.kwargs["target"])
        self.assertEqual(row["id"], lookup.call_args.kwargs["package_id"])
        self.assertTrue(any("fetch" in call for call in self.shell.calls))

    def test_contract_result_without_git_manifest_uses_exact_head_tree(self):
        from ameesh import packet_snapshot, packet_contract_proof
        proof = {"result": {"state": "green"}}
        with mock.patch.object(packet_snapshot, "lookup", return_value=self.receipt), \
             mock.patch.object(ph.auto, "git", side_effect=AssertionError("no Git manifest")), \
             mock.patch.object(self.ctx, "git", return_value=ph.Result(0, "c" * 40)), \
             mock.patch.object(packet_contract_proof, "read", return_value=proof) as read:
            self.assertEqual(proof, ph.contract_result_at(self.ctx, carrier(), HEAD))
        read.assert_called_once_with(carrier(), head=HEAD, tree="c" * 40, target="main")

    def test_snapshot_failure_is_an_hourly_error_without_git_fallback(self):
        from ameesh import packet_snapshot
        for error in (packet_snapshot.SnapshotError("ambiguous"), ph.auto.InputError("missing")):
            with self.subTest(error=type(error).__name__), \
                 mock.patch.object(ph.auto, "composition_text", side_effect=error):
                with self.assertRaisesRegex(ph.HoraireError, "composition.*illisible"):
                    ph.manifest_at(self.ctx, carrier(), HEAD)

    def test_historical_git_rendering_remains_readable_on_snapshot_absence(self):
        from ameesh import packet_snapshot
        with mock.patch.object(packet_snapshot, "lookup", return_value=None), \
             mock.patch.object(ph.auto, "git", return_value=subprocess.CompletedProcess(
                 [], 0, stdout=MANIFEST.encode(), stderr=b"")) as git:
            self.assertEqual(MANIFEST, ph.manifest_at(self.ctx, carrier(), HEAD))
        self.assertIn("show", git.call_args.args)


class RecomposeCloneTest(Base):
    """#4562 : la recomposition n'écrit pas dans le clone d'un agent."""

    def test_recomposition_refuse_le_dossier_de_travail_d_un_agent(self):
        self.shell.items[4000] = carrier()
        self.shell.agents = [{"name": "mty-amh-impl-02", "host": self.ctx.host,
                              "cwd": str(ROOT)}]
        with self.assertRaisesRegex(ph.InputError, "dossier de travail"):
            ph.pilot_recompose(self.ctx, 4000, [], [])
        self.assertFalse([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)])


class AliveTest(unittest.TestCase):
    """#4501 : la vie d'une tentative se lit au pid, jamais à la commande."""

    def test_pid_vivant_sous_un_autre_nom_que_le_script(self):
        # h-12 du 29/10 : la recomposition tournait sous `scripts/.h12-tick.py`,
        # donc sans « paquet-horaire » dans sa ligne de commande ; le tic l'a
        # jugée morte et a recomposé le même porteur en parallèle.
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        ctx = ph.Context(repo=ROOT, target="main", project="ameesh",
                         pilot="mesh-design", actor="mesh-design",
                         shell=FakeShell(), python="python3")
        self.assertTrue(ctx.alive(proc.pid))
        self.assertFalse(ctx.alive(999999999))

    def test_zombie_ou_pid_disparu_n_est_pas_vivant(self):
        proc = subprocess.Popen(["true"])
        pid = proc.pid
        proc.wait()
        self.assertFalse(ph.Context(repo=ROOT, target="main", project="ameesh",
                                    pilot="mesh-design", actor="mesh-design",
                                    shell=FakeShell(), python="python3").alive(pid))


class ComposeTest(Base):
    def test_rien_sans_lot_pret(self):
        self.ready = []
        self.assertIn("aucun lot prêt", ph.tick(self.ctx))
        self.assertEqual(self.shell.ran("work", "add"), [])

    def test_abandon_sans_ci_libere_le_creneau_avec_un_nom_unique(self):
        for reason in ("abandoned", "superseded"):
            with self.subTest(reason=reason):
                self.shell.lists[""] = [dict(carrier(lot=3990), state="closed",
                                             close_reason=reason, created_ts=NOW - 60)]
                self.shell.items[4000] = carrier()
                self.shell.ci[3990] = {"runs": [{"status": "cancelled"}]}
                self.assertIn("ci-full demandée", ph.tick(self.ctx))
                self.assertIn("integration/paquet-h-20261027-05", self.shell.added[-1])

    def test_abandon_avec_ci_active_garde_le_creneau(self):
        self.shell.lists[""] = [dict(carrier(lot=3990), state="closed",
                                     close_reason="abandoned", created_ts=NOW - 60)]
        for status in ("running", "queued", "pending", "in_progress", None):
            self.shell.ci[3990] = {"runs": [{"status": status, "head_sha": HEAD2}]}
            self.assertIn("déjà créé", ph.tick(self.ctx))
        self.assertEqual(self.shell.added, [])

    def test_abandon_ci_illisible_ne_compose_pas(self):
        self.shell.lists[""] = [dict(carrier(lot=3990), state="closed",
                                     close_reason="abandoned", created_ts=NOW - 60)]
        with mock.patch.object(ph, "ci_status", side_effect=ph.HoraireError("CI illisible")):
            with self.assertRaisesRegex(ph.HoraireError, "CI illisible"):
                ph.tick(self.ctx)
        self.assertEqual(self.shell.added, [])

    def test_nouveau_nom_de_paquet_deja_verrouille(self):
        # #4329 : un paquet-auto lancé à la main tient le verrou du nom que le
        # tic allait prendre : rien n'est créé.
        with mock.patch.object(ph.auto, "composition_holder",
                               return_value=(self.ctx.host, 4321)):
            self.assertIn("composition en cours (%s:4321)" % self.ctx.host,
                          ph.tick(self.ctx))
        self.assertEqual(self.shell.ran("work", "add"), [])

    def test_porteur_fusionne_dans_l_heure_libere_le_creneau(self):
        # #4171 (décision #154026 a) : fusion vue → le suivant se compose
        # sans attendre l'heure suivante.
        for state, reason in (("merged", ""), ("promoted", ""), ("delivered", ""), ("closed", "delivered")):
            row = dict(carrier(lot=3990), state=state, close_reason=reason,
                       created_ts=NOW - 60)
            self.assertFalse(ph.slot_served([row], NOW, ZONE, "ameesh", "main"), state)
        self.shell.lists[""] = [dict(carrier(lot=3990), state="delivered", created_ts=NOW - 60)]
        self.shell.items[4000] = carrier()
        self.assertIn("ci-full demandée", ph.tick(self.ctx))
        self.assertEqual(len(self.shell.ran("work", "add")), 1)

    def test_sans_fusion_vue_le_creneau_reste_consomme(self):
        # #4171 (b) : l'heure reste le rythme minimum ; seul un porteur dont la
        # fusion est vue libère le créneau, tout autre état le garde.
        for state, reason in (("intake", ""), ("build", ""), ("qa", ""), ("blocked", ""),
                              ("waiting_human", ""), ("closed", "abandoned"),
                              ("closed", "superseded"), ("closed", "")):
            row = dict(carrier(lot=3990), state=state, close_reason=reason,
                       created_ts=NOW - 60)
            self.assertTrue(ph.slot_served([row], NOW, ZONE, "ameesh", "main"),
                            (state, reason))
        # un porteur de l'heure précédente ne consomme pas le créneau courant
        old = dict(carrier(lot=3990), state="closed", close_reason="abandoned",
                   created_ts=ph.hour_start(NOW, ZONE) - 1)
        self.assertFalse(ph.slot_served([old], NOW, ZONE, "ameesh", "main"))

    def test_enchainement_epoque_perimee_ne_compose_pas(self):
        # #4171 (a) : le créneau libéré par une fusion vue ne lève pas la
        # garde d'époque de #4113 (paquet-auto.check_epoch) : bail périmé →
        # rien de poussé, ni gel ni ci-full, échec signalé au pilote.
        self.shell.lists[""] = [dict(carrier(lot=3990), state="delivered", created_ts=NOW - 60)]
        self.ctx.epoch = 279
        self.shell.auto_rc = 1
        self.shell.auto_out = ("paquet-auto : composition interrompue avant la prochaine "
                               "opération : époque du bail 279 périmée\n")
        with self.assertRaises(ph.HoraireError):
            ph.tick(self.ctx)
        self.assertEqual(self.shell.ran("ci", "run"), [])
        self.assertEqual(self.shell.ran("work", "reviewer"), [])
        notes = [c[c.index("note") + 2] for c in self.shell.ran("work", "note")]
        self.assertTrue(any(n.startswith(ph.MARK_ATTEMPT) and "epoque=279" in n
                            for n in notes), notes)
        self.assertTrue(any(n.startswith(ph.MARK_FAILED) for n in notes), notes)
        self.assertIn("époque", self.shell.mails[-1][1])

    def test_porteur_ouvert_dans_l_heure_reserve_la_cible(self):
        self.shell.lists["qa"] = [carrier(lot=3990, created=NOW - 60)]
        self.shell.lists[""] = [carrier(lot=3990, created=NOW - 60)]
        self.shell.items[3990] = carrier(lot=3990, created=NOW - 60)
        ph.tick(self.ctx)
        self.assertTrue(ph.slot_served(self.shell.lists[""], NOW, ZONE, "ameesh", "main"))
        self.assertEqual(self.shell.ran("work", "add"), [])

    def test_reservation_par_un_autre_porteur(self):
        manual = carrier(lot=3999, title="h-33 manuel", source="mesh-design")
        self.shell.lists["qa"] = [manual]
        self.assertIn("réservée par #3999", ph.tick(self.ctx))
        self.assertEqual(self.shell.ran("work", "add"), [])
        self.assertFalse([c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)])

    def test_composition_propre_verdict_non_requis_et_ci_full(self):
        self.shell.items[4000] = carrier()
        self.assertIn("ci-full demandée", ph.tick(self.ctx))
        add = self.shell.ran("work", "add")[0]
        self.assertIn("integration/paquet-h-20261027-04", add)
        self.assertEqual(add[add.index("--title") + 1][:31], "Paquet horaire h-20261027-04 — ")
        # #4667 : le corps du porteur ne cite pas le script par son chemin —
        # l'empreinte d'intake inférée de cette citation le faisait naître libre.
        self.assertNotIn("scripts/paquet-horaire.py", add[add.index("--body") + 1])
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        self.assertNotIn("--force", auto)
        # #4581 : une composition neuve n'est pas une recomposition ; elle ne
        # reprend pas une composition précédente.
        self.assertNotIn("--keep-composition", auto)
        self.assertTrue(self.shell.ran("work", "reviewer", "4000", "--no-verdict"))
        ci = self.shell.ran("ci", "run", "4000", "--full")[0]
        self.assertEqual(ci[ci.index("--sha") + 1], HEAD)
        self.assertIn(ph.MARK_CI + HEAD, ph.marks(self.shell.items[4000]))
        self.assertEqual(self.shell.mails[-1][0], "mesh-design")

    def test_ci_full_reportee_par_quota_github_non_concluante(self):
        # #9971 : la garde #6649 refuse la lecture (exit 75) ; le tic ne
        # pose pas `ci demandée`, n'échoue pas, et le suivant redemande.
        self.shell.items[4000] = carrier()
        self.shell.ci_run = (1, "", (
            "ameesh ci run: gh api repos/manaty/ameesh/branches/x: exit code 75: "
            "GitHub core rate limit exhausted: polling deferred until 13:15:09Z "
            "(non-conclusive)"))
        self.assertIn("reportée, quota GitHub", ph.tick(self.ctx))
        self.assertTrue(self.shell.ran("ci", "run", "4000", "--full"))
        self.assertNotIn(ph.MARK_CI + HEAD, ph.marks(self.shell.items[4000]))

    def test_ci_full_deja_rouge_avant_le_releve_ne_fait_pas_echouer_le_tic(self):
        # #10215 : run conclu rouge à 10:58:51, listé par `ci status` à
        # 10:58:56 ; entre les deux, `ci run` refuse et le tic sortait en rc 1.
        self.shell.items[4000] = carrier()
        self.shell.ci_run = (1, "", (
            "ameesh ci run: lot #4000: 1 request(s) already ran on PR #7331 for "
            "4ddb65b80244 (base dee8ccefa4e9), none green (failure): --force to "
            "request the CI again (explicit resumption of a red or cancelled run)"))
        self.assertIn("déjà conclue non verte", ph.tick(self.ctx))
        self.assertNotIn(ph.MARK_CI + HEAD, ph.marks(self.shell.items[4000]))
        # le relevé rattrapé : le tic suivant suit le rouge sans redemander
        self.shell.ci[4000] = {"runs": [red_run(best=(3801, 3807))]}
        self.shell.argvs.clear(); self.shell.calls.clear()
        self.assertIn("rouge consigné", ph.tick(self.ctx))
        self.assertEqual(self.shell.ran("ci", "run"), [])

    def test_ci_full_refusee_hors_quota_reste_une_panne(self):
        self.shell.items[4000] = carrier()
        self.shell.ci_run = (1, "", "ameesh ci run: refus inattendu")
        with self.assertRaisesRegex(ph.HoraireError, "ci-full #4000 : rc 1"):
            ph.tick(self.ctx)

    def test_verdict_deja_pose_n_est_pas_redemande(self):
        # #6933 : la pose automatique du véhicule (#4109) a déjà mis « verdict
        # non requis » ; le tic ne le redemande pas et demande la ci-full.
        self.shell.items[4000] = dict(carrier(), reviewer="-none", reviewers=["-none"])
        self.assertIn("ci-full demandée", ph.tick(self.ctx))
        self.assertEqual(self.shell.ran("work", "reviewer"), [])
        self.assertTrue(self.shell.ran("ci", "run", "4000", "--full"))

    def test_composeur_delegue_sans_le_geste_ne_fait_pas_echouer_le_tic(self):
        # #6933 : un composeur délégué (§12) n'a pas `--no-verdict` ; le refus
        # est consigné, laissé au pilote, et la ci-full part quand même.
        self.shell.items[4000] = carrier()
        self.shell.refuse_waiver = True
        self.ctx.actor = "mty-amh-impl-01"
        self.assertIn("ci-full demandée", ph.tick(self.ctx))
        self.assertTrue(self.shell.ran("ci", "run", "4000", "--full"))
        left = [n for n in ph.marks(self.shell.items[4000])
                if n.startswith(ph.MARK_WAIVE_LEFT + HEAD)]
        self.assertEqual(len(left), 1, left)
        self.assertIn("laissé au pilote", self.shell.mails[-1][1])

    def test_dispense_laissee_au_pilote_une_seule_note_par_tete(self):
        # revue ameesh-dev3 : une reprise sur la même tête (ci run en échec,
        # MARK_CI non posé) ne réécrit pas la note.
        self.shell.items[4000] = carrier()
        self.shell.refuse_waiver = True
        self.ctx.actor = "mty-amh-impl-01"
        for _ in range(2):
            ph.publish(self.ctx, self.shell.items[4000])
        left = [n for n in ph.marks(self.shell.items[4000])
                if n.startswith(ph.MARK_WAIVE_LEFT + HEAD)]
        self.assertEqual(len(left), 1, left)

    def test_dispense_posee_entre_lecture_et_refus(self):
        # #6926 : la pose automatique arrive après la lecture du porteur ; la
        # relecture après le refus la voit, aucune note de renvoi au pilote.
        self.shell.items[4000] = carrier()
        stale = dict(self.shell.items[4000])
        self.shell.items[4000].update(reviewer="-none", reviewers=["-none"])
        self.shell.refuse_waiver = True
        self.ctx.actor = "mty-amh-impl-01"
        self.assertIn("ci-full demandée", ph.publish(self.ctx, stale))
        self.assertTrue(self.shell.ran("work", "reviewer", "4000", "--no-verdict"))
        self.assertFalse([n for n in ph.marks(self.shell.items[4000])
                          if n.startswith(ph.MARK_WAIVE_LEFT)])
        self.assertIn("déjà posé", self.shell.mails[-1][1])

    def test_autre_echec_du_verdict_reste_un_echec(self):
        self.shell.items[4000] = carrier()
        self.shell.waiver_rc = (1, "error: verdict not required refused: lot 4000 "
                                   "carries a current blocked verdict\n")
        with self.assertRaises(ph.HoraireError):
            ph.tick(self.ctx)
        self.assertEqual(self.shell.ran("ci", "run"), [])

    def test_courriers_nomment_l_expediteur(self):
        # revue mty-amh-impl-04 : `role run` retire AGENT_MAIL_NAME ; sans
        # --from, agent-mail refuse (« unbound sender »).
        self.shell.items[4000] = carrier()
        ph.tick(self.ctx)
        mails = [c for c in self.shell.calls if c[0] == "agent-mail"]
        self.assertTrue(mails)
        for cmd in mails:
            self.assertEqual(cmd[cmd.index("--from") + 1], "mesh-design")
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        self.assertEqual(auto[auto.index("--from") + 1], "mesh-design")

    def test_resolution_laisse_le_verdict_au_pilote(self):
        self.manifest = RESOLVED
        self.shell.items[4000] = carrier()
        ph.tick(self.ctx)
        self.assertEqual(self.shell.ran("work", "reviewer"), [])
        self.assertTrue(self.shell.ran("ci", "run", "4000", "--full"))
        self.assertIn("#1979", self.shell.mails[-1][1])

    def test_composition_vide_clot_le_porteur(self):
        self.shell.auto_out = "aucune unité composée : #3801 (conflit)\n"
        self.shell.items[4000] = carrier()
        self.assertIn("rien composé", ph.tick(self.ctx))
        self.assertTrue(self.shell.ran("work", "close", "4000", "--abandoned"))
        self.assertEqual(self.shell.ran("ci", "run"), [])

    def test_porteur_vide_clos_pendant_la_composition_ne_le_reclot_pas(self):
        # #8247 : le pilote a clos le porteur pendant que `paquet-auto`
        # composait (cas de #8240) ; la fin de composition relit l'état, ne
        # renvoie ni courrier ni `work close` sur un lot clos, et ne lève pas
        # (aucun lot d'empreinte §16).
        self.shell.auto_out = "aucune unité composée : #3801 (conflit)\n"
        self.shell.items[4000] = carrier()
        self.shell.close_on_auto = True
        self.assertIn("porteur déjà clos", ph.tick(self.ctx))
        self.assertEqual(self.shell.ran("work", "close"), [])
        self.assertFalse([c for c in self.shell.calls if c[0] == "agent-mail"])

    def test_porteur_vide_clos_entre_relecture_et_cloture_conclut_propre(self):
        # #8247 : course exacte de #8240 — l'état relu juste avant la clôture
        # est encore ouvert, puis un autre acteur clos le lot avant `work
        # close`. Le refus « already closed » est confirmé par une seconde
        # relecture : le tic conclut proprement, sans §16.
        self.shell.auto_out = "aucune unité composée : #3801 (conflit)\n"
        self.shell.items[4000] = carrier()
        self.shell.close_already = True
        out = ph.tick(self.ctx)
        self.assertIn("rien composé", out)
        self.assertTrue(any("pendant la clôture" in line for line in self.ctx.log),
                        self.ctx.log)

    def test_porteur_vide_cloture_refusee_sans_etat_clos_reste_un_echec(self):
        # #8247 : un refus de clôture qui n'est pas une course (le porteur
        # reste ouvert à la relecture) reste un échec : le lot d'empreinte §16
        # garde son sens.
        self.shell.auto_out = "aucune unité composée : #3801 (conflit)\n"
        self.shell.items[4000] = carrier()
        self.shell.close_rc = (1, "", "error: database is down\n")
        with self.assertRaisesRegex(ph.HoraireError, "clôture du porteur vide"):
            ph.tick(self.ctx)

    def test_porteur_vide_diagnostic_et_courrier_avant_cloture(self):
        self.shell.auto_out = (
            "tests unité #3801 : ROUGE (1 modules) — modules : tests.test_unite"
            " — journal local : /state/test-logs/series-rouge.log\n"
            "FAIL: test_rouge (tests.test_unite.Test)\nAssertionError: rouge\n"
            + "détail de trace\n" * 37
            + "FAILED (failures=1)\n"
            + "recomposition\n" * 5
            + "écarté #3801 : rouge\naucune unité composée\n")
        self.shell.items[4000] = carrier()
        original = self.shell.run
        closed = False

        def run(cmd, **kwargs):
            nonlocal closed
            if cmd[:3] == ["ameesh", "work", "close"]:
                closed = True
            if cmd[0] == "agent-mail" and closed:
                return ph.Result(1, "", "lot #4000 already closed")
            return original(cmd, **kwargs)

        self.shell.run = run
        self.assertIn("rien composé", ph.tick(self.ctx))
        self.assertTrue(closed)
        diagnostic = next(c for c in self.shell.ran("work", "note", "4000")
                          if "tests.test_unite" in c[4])
        for line in self.shell.auto_out.splitlines():
            self.assertIn(line, diagnostic[4])
            self.assertIn(line, self.shell.mails[-1][1])
        calls = self.shell.calls
        mail = next(c for c in calls if c[0] == "agent-mail")
        close = self.shell.ran("work", "close", "4000")[0]
        self.assertLess(calls.index(diagnostic), calls.index(mail))
        self.assertLess(calls.index(mail), calls.index(close))


class TargetRedTest(Base):
    """#10013 : une cible rouge en ci-full attend le correctif qui la reverdit."""

    def red(self, *, concluded=NOW - 60):
        return [{
            "repo": "manaty/ameesh", "branch": "main", "run_id": "99",
            "head_sha": "f" * 40, "workflow": "tests", "concluded_ts": concluded,
            "url": "u",
            "failures": [{"test": "tests.test_5925_vm_adapter.T.test_real_stop_evidence",
                          "module": "test_5925_vm_adapter",
                          "status": "echec"}],
        }]

    def payload(self, *, fixer_ready=False, freeze=NOW - 60):
        fixer = {"work_item": 3801,
                 "state": "validated" if fixer_ready else "qa",
                 "ready": fixer_ready,
                 "files": ["tests/test_5925_vm_adapter.py"],
                 "frozen_sha": "c" * 40,
                 "freeze": {"declared": {"sha": "c" * 40, "at_ts": freeze}}}
        other = {"work_item": 3807, "state": "validated", "ready": True,
                 "files": ["src/ameesh/other.py"],
                 "freeze": {"declared": {"sha": "d" * 40, "at_ts": NOW - 60}}}
        return {"ready": ([3801] if fixer_ready else []) + [3807],
                "candidates": [fixer, other]}

    def test_cible_rouge_attend_le_correctif_en_qa(self):
        self.ready = [3807]
        self.ctx.target_red = self.red
        self.ctx.candidates_cache = self.payload()
        out = ph.tick(self.ctx)
        self.assertIn("cible rouge", out)
        self.assertIn("#3801", out)
        self.assertIn("test_5925", out)
        self.assertEqual([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)], [])
        self.assertEqual(self.shell.ran("work", "add"), [])

    def test_cible_rouge_en_cours_attend_aussi(self):
        # Un rouge déjà relevé sur une exécution encore en cours compte : la
        # borne part de sa première lecture, pas d'une conclusion absente.
        self.ready = [3807]
        self.ctx.target_red = lambda: [dict(self.red(concluded=0)[0],
                                            first_seen_ts=NOW - 60)]
        self.ctx.candidates_cache = self.payload()
        out = ph.tick(self.ctx)
        self.assertIn("cible rouge", out)
        self.assertIn("#3801", out)
        self.assertEqual([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)], [])

    def test_cible_rouge_bornee_puis_compose(self):
        # Le correctif est en qa mais son gel et le rouge dépassent la borne :
        # la composition reprend sans lui (défaut de la base, §3).
        self.ready = [3807]
        self.shell.items[4000] = carrier()
        old = NOW - 2 * ph.TARGET_RED_WAIT_S
        self.ctx.target_red = lambda: self.red(concluded=old)
        self.ctx.candidates_cache = self.payload(freeze=old)
        out = ph.tick(self.ctx)
        self.assertIn("ci-full demandée", out)
        self.assertEqual(len(self.shell.ran("work", "add")), 1)

    def test_cible_rouge_correctif_pret_est_inclus(self):
        # « ou l'inclure s'il est prêt » : le correctif revalidé entre dans le
        # paquet, qui peut alors reverdir la cible.
        self.ready = [3801, 3807]
        self.shell.items[4000] = carrier()
        self.ctx.target_red = self.red
        self.ctx.candidates_cache = self.payload(fixer_ready=True)
        out = ph.tick(self.ctx)
        self.assertIn("ci-full demandée", out)
        body = self.shell.added[-1][self.shell.added[-1].index("--body") + 1]
        self.assertIn("#3801", body)

    def test_cible_rouge_correctif_sans_fichiers_precalcules(self):
        # #10013 : `paquet-candidats` ne lit les fichiers modifiés que des
        # lots prêts (#3256 C) ; le diff du correctif en qa est lu à sa tête
        # pour savoir s'il touche le test en échec.
        self.ready = [3807]
        self.ctx.target_red = self.red
        payload = self.payload()
        payload.update(clone="/clone", base="e" * 40)
        payload["candidates"][0]["files"] = []
        self.ctx.candidates_cache = payload
        run = self.ctx.git

        def git(*args, **kw):
            if "diff" in args:
                return ph.Result(0, "tests/test_5925_vm_adapter.py\n")
            return run(*args, **kw)
        with mock.patch.object(self.ctx, "git", side_effect=git):
            out = ph.tick(self.ctx)
        self.assertIn("cible rouge", out)
        self.assertIn("#3801", out)
        self.assertEqual([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)], [])

    def test_diff_du_candidat_non_pret_part_de_la_base_du_paquet(self):
        payload = self.payload()
        payload.update(clone="/clone", base="e" * 40)
        entry = payload["candidates"][0]
        entry["files"] = []
        with mock.patch.object(
                self.ctx, "git",
                return_value=ph.Result(0, "tests/test_5925_vm_adapter.py\n")) as git:
            touched = ph.candidate_touches(
                self.ctx, payload, entry, ["tests/test_5925_vm_adapter.py"])
        self.assertEqual(touched, ["tests/test_5925_vm_adapter.py"])
        args = git.call_args.args
        self.assertEqual(args[0], "-C")
        self.assertEqual(args[1], "/clone")
        self.assertIn("%s...%s" % ("e" * 40, "c" * 40), args)

    def test_lecture_du_rouge_ne_garde_que_le_depot_de_la_cible(self):
        # `ci.main_red` rend les `main` de tous les dépôts ; seule celle du
        # clone du projet désigne la cible, avec ses tests en échec.
        from ameesh import ci, storage
        runs = [{"repo": "manaty/ameesh", "run_id": 11, "concluded_ts": NOW - 60},
                {"repo": "manaty/nexlink", "run_id": 22, "concluded_ts": NOW - 60}]
        store = mock.Mock()
        store.ci.failures.return_value = [
            {"test": "tests.test_x.T.test_a", "module": "tests.test_x",
             "status": "echec"}]
        with mock.patch.object(ph, "_connect", return_value=mock.Mock()), \
             mock.patch.object(ci, "main_red", return_value=runs), \
             mock.patch.object(storage, "of", return_value=store):
            found = ph.read_target_red("main", repo="manaty/ameesh")
        self.assertEqual([run["run_id"] for run in found], [11])
        self.assertEqual(found[0]["failures"][0]["module"], "tests.test_x")
        store.ci.failures.assert_called_once_with("manaty/ameesh", 11)

    def test_chemin_du_module_au_format_reel_de_la_ci(self):
        # #10013 (B relecture) : `test-parts.py` écrit le module **nu** ; le
        # fichier est `tests/<module>.py` (cf. ci-flow.py). Les autres formes
        # restent lues, et l'identifiant du test sert de repli.
        self.assertEqual(ph.test_file_path("test_5925_vm_adapter"),
                         "tests/test_5925_vm_adapter.py")
        self.assertEqual(ph.test_file_path("tests.test_x"), "tests/test_x.py")
        self.assertEqual(ph.test_file_path("tests/test_x.py"), "tests/test_x.py")
        self.assertEqual(ph.test_file_path("", "tests.test_x.C.test_a"),
                         "tests/test_x.py")
        self.assertEqual(ph.test_file_path("", "T.test_a"), "")


class CompositionLockTest(Base):
    """#5941 : le verrou unique, pris après la liste et relu sous le verrou."""

    def test_verrou_pris_apres_la_liste_et_porteur_relu_dessous(self):
        order = []
        lease = FakeLease()
        self.ctx.composition = lambda: order.append("bail") or lease
        ph.ready_lots = lambda ctx: order.append("candidats") or [3801]
        fresh = carrier(lot=4444, title="Paquet horaire h-20261027-09 — autre")
        fresh["branch"] = "integration/paquet-h-20261027-09"
        calls = {"n": 0}

        def recent(ctx):
            calls["n"] += 1
            order.append("recent%d" % calls["n"])
            return [] if calls["n"] == 1 else [fresh]

        with mock.patch.object(ph, "recent_lots", side_effect=recent):
            out = ph.tick(self.ctx)
        self.assertEqual(order, ["recent1", "candidats", "bail", "recent2"])
        self.assertIn("déjà créé", out)
        self.assertEqual(self.shell.ran("work", "add"), [])
        self.assertEqual(lease.released, 1)
        self.assertTrue(lease.closed)

    def test_verrou_tenu_par_un_autre_composeur_aucun_porteur(self):
        lease = FakeLease(acquired=False, holder="mty-amh-impl-01:123")
        self.ctx.composition = lambda: lease
        out = ph.tick(self.ctx)
        self.assertIn("composition en cours (mty-amh-impl-01:123)", out)
        self.assertEqual(self.shell.ran("work", "add"), [])
        self.assertTrue(lease.closed)

    def test_le_tic_transmet_son_bail_au_work_add(self):
        lease = FakeLease()
        self.ctx.composition = lambda: lease
        self.shell.items[4000] = carrier()
        ph.tick(self.ctx)
        add = self.shell.ran("work", "add")[0]
        self.assertEqual(add[add.index("--composition-owner") + 1], lease.owner)
        self.assertEqual(lease.released, 1)
        self.assertTrue(lease.closed)

    def test_refus_du_work_add_arrete_sans_pousser(self):
        lease = FakeLease()
        self.ctx.composition = lambda: lease
        refusal = ph.HoraireError(
            "création du porteur : rc 1 : error: composition in progress (autre:1): "
            "no new packet carrier")
        with mock.patch.object(ph, "_create_carrier", side_effect=refusal):
            out = ph.tick(self.ctx)
        self.assertIn("composition en cours : rien de plus créé", out)
        self.assertFalse([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)])
        self.assertEqual(lease.released, 1)

    def test_bail_rendu_avant_la_composition(self):
        # Le bail ne couvre que la décision et la création : le garder
        # pendant paquet-auto le ferait expirer avant le second porteur
        # d'une paire parallèle (#5941).
        lease = FakeLease()
        self.ctx.composition = lambda: lease
        seen = []

        def attempt(*_args, **_kw):
            seen.append(lease.epoch)
            return "composé"

        with mock.patch.object(ph, "attempt", side_effect=attempt):
            ph.tick(self.ctx)
        self.assertEqual(seen, [None])
        self.assertEqual(lease.released, 1)

    def test_le_corps_porte_le_groupe_et_le_premier(self):
        # B1 cx3 : la paire reste reconnaissable même si l'arrêt tombe entre
        # la création et la note de journal.
        first = carrier()
        first["body"] = "Paquet parallèle #3256 C (1/2) : groupe=101."
        self.assertEqual(ph.carrier_group(first), [101])
        second = carrier()
        second["body"] = ("Paquet parallèle #3256 C (2/2) : groupe=102 "
                          "premier=#4001.")
        self.assertEqual(ph.carrier_group(second), [102])
        self.assertEqual(ph.second_peer(second), 4001)

    def test_echec_du_second_porteur_compose_le_premier(self):
        # B1 cx3 : un échec du second `work add` ne bloque pas le premier
        # porteur ; il est composé dans la même passe.
        lease = FakeLease()
        self.ctx.composition = lambda: lease
        calls = []

        def create(ctx, name, group, **_kw):
            calls.append(name)
            if len(calls) > 1:
                raise ph.HoraireError("second porteur : panne passagère")
            return 4000

        attempted = []
        with mock.patch.object(ph, "parallel_decision",
                               return_value={"enabled": True}), \
                mock.patch.object(ph, "parallel_partition",
                                  return_value={"first": [101], "second": [102]}), \
                mock.patch.object(ph, "_create_carrier", side_effect=create), \
                mock.patch.object(ph, "attempt",
                                  side_effect=lambda ctx, carrier, name, this:
                                  attempted.append(carrier) or "composé"):
            out = ph.compose(self.ctx, [])
        self.assertEqual(attempted, [4000])
        self.assertIn("porteur suivant non créé", out)
        self.assertEqual(lease.released, 1)

    def test_deux_porteurs_sans_note_sont_suivis_pas_reserves(self):
        # B1 cx3 : deux porteurs créés avant leurs notes (arrêt brutal) ne
        # laissent pas la cible « réservée » : le corps suffit à les apparier.
        first = carrier(lot=4001, title="Paquet horaire h-20261027-09 — a")
        first["branch"] = "integration/paquet-h-20261027-09"
        first["body"] = "Paquet parallèle #3256 C (1/2) : groupe=101."
        second = carrier(lot=4002, title="Paquet horaire h-20261027-10 — b")
        second["branch"] = "integration/paquet-h-20261027-10"
        second["body"] = ("Paquet parallèle #3256 C (2/2) : groupe=102 "
                          "premier=#4001.")
        self.ctx.parallel = SimpleNamespace(max_paquets=2)
        self.shell.lists["qa"] = [first, second]
        self.shell.items = {4001: first, 4002: second}
        with mock.patch.object(ph, "follow",
                               side_effect=lambda ctx, item: "#%d" % item["id"]):
            out = ph.tick(self.ctx)
        self.assertIn("#4001", out)
        self.assertIn("#4002", out)
        self.assertNotIn("réservée", out)


class FollowTest(Base):
    def open_carrier(self, **kw):
        item = carrier(notes=(ph.MARK_CI + HEAD,), **kw)
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        return item

    def test_porteur_relu_clos_n_est_ni_publie_ni_recompose(self):
        # #8247 : une ligne lue ouverte peut être clos avant `work show` ; le
        # suivi s'arrête proprement au lieu de publier ou recomposer un lot clos.
        item = carrier()
        item["state"] = "closed"
        item["close_reason"] = "abandoned"
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        self.assertIn("porteur clos (abandoned)", ph.tick(self.ctx))
        self.assertEqual([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)], [])
        self.assertEqual(self.shell.ran("ci", "run"), [])
        self.assertEqual(self.shell.ran("work", "add"), [])

    def test_validated_carrier_with_ci_running_prevents_another_composition(self):
        item = self.open_carrier()
        item["state"] = "validated"
        self.shell.lists["qa"] = []
        self.shell.lists["validated"] = [item]
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        self.assertIn("en cours", ph.tick(self.ctx))
        self.assertFalse(self.shell.ran("work", "add"))

    def test_porteur_cree_non_tente_relance_au_tic_suivant(self):
        # B1 auditeur : un arrêt entre la création et `attempt` ne laisse pas
        # le porteur « sans gel ni tentative » réserver la cible pour toujours.
        item = carrier(sha="", created=NOW - 600)
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        ph.tick(self.ctx)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]
        self.assertTrue(auto, "aucune composition relancée")
        marks = ph.marks(self.shell.items[4000])
        self.assertTrue(any(mark.startswith(ph.MARK_ATTEMPT + "composition")
                            for mark in marks), marks)

    def test_porteur_avec_une_ancienne_tentative_et_sans_gel_relance(self):
        # `pending` ne rend rien quand une tentative a un `base` non vide et
        # que le porteur n'a plus de gel : `follow` doit lancer la composition.
        item = carrier(sha="", created=NOW - 600,
                       notes=("paquet-horaire: tentative composition n=1 base=%s "
                              "par=hote:1" % HEAD,))
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        out = ph.tick(self.ctx)
        self.assertNotIn("sans gel ni tentative", out)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]
        self.assertTrue(auto, "aucune composition relancée")

    def test_ci_en_cours_rien(self):
        self.open_carrier()
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        self.assertIn("en cours", ph.tick(self.ctx))

    def test_suivi_sans_membre_bouge_ne_lit_pas_la_liste_prete(self):
        # N relecture #10013 : la liste prête (fetch, worktree, candidats) n'est
        # lue que si un membre de la composition a bougé depuis sa source.
        self.open_carrier()
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        original = ph.ready_lots
        calls = []

        def counted(ctx):
            calls.append(1)
            return original(ctx)
        with mock.patch.object(ph, "ready_lots", side_effect=counted):
            ph.tick(self.ctx)
        self.assertEqual(calls, [])

    def test_composition_vivante_compte_comme_en_cours(self):
        # #4329 : le tick suit un porteur dont une composition lancée hors du
        # tic tient le verrou : ni publication, ni ci-full, ni recomposition.
        self.open_carrier()
        with mock.patch.object(ph.auto, "composition_holder",
                               return_value=(self.ctx.host, 4321)):
            out = ph.tick(self.ctx)
        self.assertIn("composition en cours (%s:4321)" % self.ctx.host, out)
        self.assertEqual(self.shell.ran("ci", "run"), [])
        self.assertEqual(self.shell.ran("work", "reviewer"), [])

    def test_membre_revalide_annule_et_recompose_a_sa_nouvelle_tete(self):
        # #10013 : le membre #3801 a été regelé et revalidé pendant la ci-full.
        # La composition gelée ne porte plus sa tête : le tic annule le run
        # devenu inutile et recompose au même passage avec sa nouvelle tête.
        self.open_carrier()
        self.manifest = MANIFEST
        self.ready = [3801, 3807]
        self.shell.items[3801] = {
            "id": 3801, "state": "validated",
            "freeze": {"declared": {"sha": HEAD2, "at_ts": NOW - 60}}}
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        ph.tick(self.ctx)
        cancel = self.shell.ran("ci", "cancel", "4000", "--all")
        self.assertEqual(len(cancel), 1, self.shell.calls)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        self.assertIn("--force", auto)
        # #10957 : la recomposition part au même tic, le pilote est informé
        # sans réveil (--info).
        mails = list(zip([x for x in self.shell.calls
                          if x[0] == "agent-mail"], self.shell.mails))
        self.assertTrue(any("--info" in argv and "membre(s) revalidé(s)" in body
                            for argv, (_to, body) in mails), mails)
        self.assertEqual(auto[auto.index("--keep-composition") + 1], HEAD)
        self.assertEqual(auto[auto.index("--refresh") + 1], "3801")
        self.assertNotIn("--exclude", auto)
        notes = ph.marks(self.shell.items[4000])
        self.assertTrue(any(n.startswith(ph.MARK_ATTEMPT + "recomposition n=1 base=%s"
                                         % HEAD) and "refresh=3801" in n
                            for n in notes), notes)

    def test_membre_revalide_sur_ci_annulee_recompose_au_tic(self):
        # #10013 (incident -07) : la ci-full est annulée pour un membre regelé.
        # Un run annulé est non concluant ; le tic recompose au même passage
        # avec la nouvelle tête au lieu d'attendre le pilote.
        self.open_carrier()
        self.manifest = MANIFEST
        self.ready = [3801, 3807]
        self.shell.items[3801] = {
            "id": 3801, "state": "validated",
            "freeze": {"declared": {"sha": HEAD2, "at_ts": NOW - 60}}}
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="cancelled")]}
        ph.tick(self.ctx)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]
        self.assertEqual(len(auto), 1, self.shell.calls)
        self.assertEqual(auto[0][auto[0].index("--refresh") + 1], "3801")
        self.assertEqual(self.shell.ran("ci", "cancel", "4000", "--all"), [])

    def test_membre_regle_pendant_la_composition_est_repris(self):
        # #10013 : un gel posé pendant la composition (après la création du
        # porteur, avant le gel du porteur) n'est pas dans la composition lue ;
        # la borne est le début de la composition, pas le gel du porteur.
        item = self.open_carrier()
        item["freeze"]["declared"]["at_ts"] = NOW - 60
        self.manifest = MANIFEST
        self.ready = [3801, 3807]
        self.shell.items[3801] = {
            "id": 3801, "state": "validated",
            "freeze": {"declared": {"sha": HEAD2, "at_ts": NOW - 300}}}
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        ph.tick(self.ctx)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]
        self.assertEqual(len(auto), 1, self.shell.calls)
        self.assertEqual(auto[0][auto[0].index("--refresh") + 1], "3801")

    def test_membre_regelee_pas_encore_pret_ne_recompose_pas(self):
        # #10013 : une nouvelle tête pas encore prête n'est pas devinée ; le
        # tic attend son gel prêt avant de recomposer avec elle.
        self.open_carrier()
        self.manifest = MANIFEST
        self.ready = [3807]
        self.shell.items[3801] = {
            "id": 3801, "state": "qa",
            "freeze": {"declared": {"sha": HEAD2, "at_ts": NOW - 60}}}
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        out = ph.tick(self.ctx)
        self.assertIn("en cours", out)
        self.assertEqual(self.shell.ran("ci", "cancel", "4000", "--all"), [])
        self.assertFalse([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)])

    def test_rouge_deterministe_retire_et_recompose_une_fois(self):
        self.open_carrier()
        self.shell.items[3801] = {"id": 3801, "assignee": "mty-amh-impl-02"}
        self.shell.ci[4000] = {"runs": [red_run()]}
        self.shell.recomposed_head = HEAD2
        ph.tick(self.ctx)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        self.assertIn("--force", auto)
        self.assertEqual(auto[auto.index("--exclude") + 1], "3801")
        # #4581 : la recomposition reprend les membres de la composition
        # précédente (la tête gelée rouge), moins l'unité exclue.
        self.assertEqual(auto[auto.index("--keep-composition") + 1], HEAD)
        # #4201 : la recomposition automatique dit son vrai motif au manifeste.
        self.assertEqual(auto[auto.index("--exclude-reason") + 1],
                         ph.EXCLUDE_CI_FULL_REASON)
        self.assertIn("ci-full rouge attribuée", ph.EXCLUDE_CI_FULL_REASON)
        self.assertIn("mty-amh-impl-02", [to for to, _ in self.shell.mails])
        notes = ph.marks(self.shell.items[4000])
        self.assertTrue(any(n.startswith(ph.MARK_ATTEMPT + "recomposition n=1 base=%s"
                                         % HEAD) for n in notes))
        # la recomposition est republiée : ci-full sur la nouvelle tête
        run = self.shell.ran("ci", "run", "4000", "--full")
        self.assertEqual([c[c.index("--sha") + 1] for c in run], [HEAD2])

    def test_lot_retire_repasse_en_build_avec_sa_trace(self):
        # #4028 : le lot retiré porte sa trace (paquet, porteur, run, tests) et
        # repasse en build : correctif dû par l'assigné jusqu'au regel.
        self.open_carrier()
        self.shell.items[3801] = {"id": 3801, "assignee": "mty-amh-impl-02"}
        self.shell.ci[4000] = {"runs": [red_run()]}
        ph.tick(self.ctx)
        move = self.shell.ran("work", "move", "3801", "build")
        self.assertEqual(len(move), 1)
        trace = move[0][move[0].index("--note") + 1]
        self.assertTrue(trace.startswith(ph.MARK_EXCLUDED + "h-20261027-04 porteur=#4000 "
                                         "run=77 tests=tests.test_x.T.test_a"))
        self.assertEqual(move[0][move[0].index("--actor") + 1], "mesh-design")
        # #4043 : le retrait ne consomme pas de boucle d'auteur
        self.assertIn("--package-exclusion", move[0])
        self.assertEqual(self.shell.ran("work", "move", "3807"), [])

    def test_red_of_old_source_preserves_a_new_freeze_and_its_state(self):
        item = self.open_carrier()
        item["freeze"]["declared"]["at_ts"] = NOW - 600
        # #10013 : la tête neuve n'est pas encore prête ; le cas « revalidé »
        # est traité plus haut (recomposition avec `--refresh`). Ici le lot
        # reste écarté et son nouveau gel est conservé (#7271).
        self.ready = [3807]
        unit = {"id": 3801, "assignee": "mty-amh-impl-02", "state": "validated",
                "freeze": {"declared": {"sha": HEAD2, "at_ts": NOW - 100}}}
        self.shell.items[3801] = unit
        self.shell.ci[4000] = {"runs": [red_run()]}
        ph.tick(self.ctx)
        self.assertEqual(self.shell.ran("work", "move", "3801"), [])
        self.assertEqual(unit["state"], "validated")
        self.assertEqual(ph.frozen_sha(unit), HEAD2)
        self.assertFalse([body for to, body in self.shell.mails
                          if to == "mty-amh-impl-02"])
        self.assertTrue(any("gel courant=%s conservé" % HEAD2 in note
                            for note in ph.marks(unit)))
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        self.assertEqual(auto[auto.index("--exclude") + 1], "3801")
        self.assertEqual(auto[auto.index("--keep-composition") + 1], HEAD)

    def test_freeze_without_timestamp_still_needs_correction(self):
        self.shell.items[3801] = {"id": 3801, "state": "qa",
            "freeze": {"declared": {"sha": "035249f490d2" + "0" * 28}}}
        self.assertTrue(ph.exclude(self.ctx, 3801, 4000, "h-test", "77", [],
                                   packet_frozen_at=NOW - 600))
        self.assertEqual(len(self.shell.ran("work", "move", "3801", "build")), 1)

    def test_no_current_freeze_does_not_hide_the_due_correction(self):
        self.shell.items[3801] = {"id": 3801, "state": "qa"}
        self.assertTrue(ph.exclude(self.ctx, 3801, 4000, "h-test", "77", [],
                                   packet_frozen_at=NOW - 600))
        self.assertEqual(len(self.shell.ran("work", "move", "3801", "build")), 1)

    def test_remise_source_different_from_covered_freeze_still_needs_correction(self):
        item = self.open_carrier()
        item["freeze"]["declared"]["at_ts"] = NOW - 600
        self.shell.items[3801] = {"id": 3801, "state": "validated",
            "assignee": "author", "freeze": {"declared": {
                "sha": HEAD2, "at_ts": NOW - 1200}}}
        # The manifest carries the remise SHA, whereas the lot stays frozen
        # on its covered branch head (HEAD2); no new freeze took place.
        self.shell.ci[4000] = {"runs": [red_run()]}
        ph.tick(self.ctx)
        self.assertEqual(len(self.shell.ran("work", "move", "3801", "build")), 1)
        self.assertTrue([body for to, body in self.shell.mails if to == "author"])

    def test_resolution_unit_does_not_preserve_unchanged_member_freezes(self):
        self.manifest = RESOLVED
        item = self.open_carrier()
        item["freeze"]["declared"]["at_ts"] = NOW - 600
        for lot in (3779, 3755):
            self.shell.items[lot] = {"id": lot, "state": "validated",
                "assignee": "author", "freeze": {"declared": {
                    "sha": HEAD2, "at_ts": NOW - 1200}}}
        ph.recompose(self.ctx, item, red_run(),
                     ph.Verdict(True, [3779, 3755], ["tests.test_x.T.test_a"], ""))
        for lot in (3779, 3755):
            self.assertEqual(len(self.shell.ran("work", "move", str(lot), "build")), 1)

    def test_missing_packet_freeze_time_does_not_prove_a_new_freeze(self):
        self.shell.items[3801] = {"id": 3801, "state": "qa",
            "freeze": {"declared": {"sha": HEAD2, "at_ts": NOW}}}
        self.assertTrue(ph.exclude(self.ctx, 3801, 4000, "h-test", "77", []))
        self.assertEqual(len(self.shell.ran("work", "move", "3801", "build")), 1)

    def test_unreadable_current_freeze_does_not_abort_exclusion(self):
        self.assertTrue(ph.exclude(self.ctx, 3801, 4000, "h-test", "77", [],
                                   packet_frozen_at=NOW - 600))
        self.assertEqual(len(self.shell.ran("work", "move", "3801", "build")), 1)

    def test_transition_refusee_laisse_la_trace_en_note(self):
        self.open_carrier()
        self.shell.items[3801] = {"id": 3801, "assignee": "mty-amh-impl-02"}
        self.shell.ci[4000] = {"runs": [red_run()]}
        run = self.shell.run

        def refuse(cmd, **kw):
            if cmd[:3] == ["ameesh", "work", "move"]:
                self.shell.calls.append(list(cmd))
                return ph.Result(1, "qa → build loop exhausted (3)")
            return run(cmd, **kw)
        self.shell.run = refuse
        ph.tick(self.ctx)
        self.assertTrue(any(n.startswith(ph.MARK_EXCLUDED + "h-20261027-04 porteur=#4000")
                            for n in ph.marks(self.shell.items[3801])))
        # la recomposition n'est pas retenue par le refus
        self.assertTrue([c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)])

    def test_rouge_apres_recomposition_ne_retire_plus(self):
        item = self.open_carrier()
        item["events"].append({"note": ph.MARK_ATTEMPT + "recomposition n=1 base=%s "
                               "par=autre:1 run=70 sans=3755" % HEAD2})
        self.shell.ci[4000] = {"runs": [red_run()]}
        self.assertIn("épuisé", ph.tick(self.ctx))
        self.assertFalse([c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)])
        self.assertTrue(any(n.startswith(ph.MARK_RED + "77") for n in ph.marks(item)))
        # consigné une fois : le tic suivant ne réécrit pas au pilote
        mails = len(self.shell.mails)
        ph.tick(self.ctx)
        self.assertEqual(len(self.shell.mails), mails)

    def test_rouge_ambigu_situe_sur_les_prefixes_est_retire(self):
        # #11870 : une égalité #3801 n'arrête plus le retrait ; le rejeu des
        # préfixes (ici rouge dès u1, vert sur la base) désigne l'unité.
        self.manifest = MANIFEST.replace("## Composition",
                                         "Base : main `%s`\n\n## Composition" % ("c" * 40))
        ph.replay_locally = lambda ctx, sha, tests: (
            "vert en local (1 test(s))" if sha == "c" * 40 else "")
        self.open_carrier()
        self.shell.ci[4000] = {"runs": [red_run(best=(3801, 3807))]}
        ph.tick(self.ctx)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        self.assertEqual(auto[auto.index("--exclude") + 1], "3801")
        self.assertEqual(auto[auto.index("--exclude-reason") + 1],
                         ph.EXCLUDE_CI_FULL_PREFIX_REASON)

    def test_vert_en_local_non_concluant(self):
        self.open_carrier()
        self.replay = "vert en local (1 test(s)) : rouge non reproduit"
        self.shell.ci[4000] = {"runs": [red_run()]}
        self.assertIn("vert en local", ph.tick(self.ctx))
        self.assertFalse([c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)])


class PrefixSituationTest(Base):
    """#7691 : la ci-full rouge situe l'unité sur les préfixes (#4217).

    Le rejeu sur la tête ne désigne personne : elle contient déjà toutes les
    unités, donc les tests y rougissent quelle que soit la fautive. La
    première unité où chaque test apparaît est la seule à retirer — l'unité
    devinée par #3801 ne l'est que si ce rejeu la désigne.
    """

    def open_h04(self):
        item = carrier(notes=(ph.MARK_CI + HEAD,))
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        for lot in (7629, 7654, 7659, 7634):
            self.shell.items[lot] = {"id": lot, "assignee": "auteur-%d" % lot}
        self.shell.ci[4000] = {"runs": [h04_run()]}
        self.shell.recomposed_head = HEAD2
        return item

    def test_les_unites_portent_leur_commit_de_prefixe(self):
        units = ph.composition_units(H04_MANIFEST)
        self.assertEqual([unit.lots for unit in units],
                         [[7629], [7654], [7659], [7634]])
        self.assertEqual([unit.commit for unit in units],
                         ["111111111111", "222222222222",
                          "333333333333", "444444444444"])

    def test_h04_u1_verte_n_est_pas_retiree_u2_et_u4_le_sont(self):
        self.manifest = H04_MANIFEST
        self.open_h04()
        calls = []

        def replay(ctx, sha, tests):
            tests = list(tests)
            calls.append((sha, tests))
            if sha == HEAD:
                return ph.Replay("red", failed=tuple(tests))
            if sha == "222222222222":
                return ph.Replay("red", failed=(T2179,))
            if sha == "444444444444":
                return ph.Replay("red", failed=tuple(
                    test for test in tests if test in (T4572, T5035)))
            return ph.Replay("green", "vert en local (1 test(s)) : rouge non reproduit")

        ph.replay_locally = replay
        ph.tick(self.ctx)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        excluded = [auto[i + 1] for i, arg in enumerate(auto) if arg == "--exclude"]
        self.assertEqual(excluded, ["7654", "7634"])
        self.assertNotIn("7629", excluded)
        reasons = [auto[i + 1] for i, arg in enumerate(auto)
                   if arg == "--exclude-reason"]
        self.assertEqual(reasons, [ph.EXCLUDE_CI_FULL_PREFIX_REASON] * 2)
        self.assertIn("ci-full rouge située sur les préfixes", reasons[0])
        self.assertEqual(auto[auto.index("--keep-composition") + 1], HEAD)
        # u1 (devinée par #3801) et u3 restent dans le paquet : ni retrait, ni
        # courrier, ni trace d'exclusion.
        for lot in (7629, 7659):
            self.assertEqual(self.shell.ran("work", "move", str(lot)), [])
            self.assertNotIn("auteur-%d" % lot, [to for to, _ in self.shell.mails])
        # u2 et u4, les premières unités où les tests apparaissent, sortent.
        for lot in (7654, 7634):
            self.assertEqual(
                len(self.shell.ran("work", "move", str(lot), "build")), 1)
            self.assertIn("auteur-%d" % lot, [to for to, _ in self.shell.mails])
        # rejeu de la tête, puis préfixes dans l'ordre ; un test situé n'est
        # plus rejoué aux préfixes suivants.
        self.assertEqual([sha for sha, _ in calls],
                         [HEAD, "111111111111", "222222222222",
                          "333333333333", "444444444444"])
        self.assertEqual(calls[1][1], list(H04_TESTS))
        self.assertEqual(calls[2][1], list(H04_TESTS))
        self.assertEqual(calls[3][1], [T4572, T5035])
        self.assertEqual(calls[4][1], [T4572, T5035])

    def test_vert_sur_tous_les_prefixes_instable_ne_retire_rien(self):
        self.manifest = H04_MANIFEST
        item = self.open_h04()

        def replay(ctx, sha, tests):
            if sha == HEAD:
                return ph.Replay("red", failed=tuple(tests))
            return ph.Replay("green", "vert en local (1 test(s)) : rouge non reproduit")

        ph.replay_locally = replay
        out = ph.tick(self.ctx)
        self.assertIn("rouge consigné", out)
        self.assertIn("instable", out)
        self.assertFalse([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)])
        self.assertEqual(self.shell.ran("work", "move"), [])
        self.assertTrue(any(n.startswith(ph.MARK_RED + "44027465689")
                            for n in ph.marks(item)))

    def test_prefixe_non_concluant_ne_retire_rien_et_previent(self):
        self.manifest = H04_MANIFEST
        item = self.open_h04()

        def replay(ctx, sha, tests):
            if sha == HEAD:
                return ph.Replay("red", failed=tuple(tests))
            if sha == "222222222222":
                return ph.Replay("inconclusive", "délai dépassé")
            return ph.Replay("green", "vert en local (1 test(s)) : rouge non reproduit")

        ph.replay_locally = replay
        out = ph.tick(self.ctx)
        self.assertIn("rouge consigné", out)
        self.assertIn("préfixe 2", out)
        self.assertFalse([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)])
        self.assertEqual(self.shell.ran("work", "move"), [])
        self.assertTrue(any(n.startswith(ph.MARK_RED + "44027465689")
                            for n in ph.marks(item)))
        self.assertIn("mesh-design", [to for to, _ in self.shell.mails])

    def test_test_vert_sur_la_tete_ne_situe_pas_son_prefixe(self):
        """B #42915 : la ci-full nomme A et B, la tête ne rougit que A.

        B rougit au préfixe u1 puis u3 le corrige : la tête le passe. Le
        situer quand même retirerait u1 sans rouge sur la tête ; seuls les
        tests confirmés rouges sur la tête sont situés.
        """
        self.manifest = H04_MANIFEST
        self.open_h04()
        run = {
            "run_id": "44027465690", "head_sha": HEAD, "status": "failure",
            "url": "u",
            "failures": [{"test": test, "part": "psycopg 1/8",
                          "inherited": False} for test in (T2179, T4572)],
            "attribution": {"status": "ok", "tests": [{
                "test": test, "status": "probable",
                "units": [{"lot": 7629, "best": 4},
                          {"lot": 7654, "best": 1}]}
                for test in (T2179, T4572)]}}
        self.shell.ci[4000] = {"runs": [run]}
        calls = []

        def replay(ctx, sha, tests):
            tests = list(tests)
            calls.append((sha, tests))
            if sha == HEAD:
                # B a rougi en ci-full, mais la tête le passe (instable).
                return ph.Replay("red", failed=(T2179,))
            if sha == "111111111111":
                # u1 casse B, que u3 corrige plus loin dans l'empilement.
                if T4572 in tests:
                    return ph.Replay("red", failed=(T4572,))
                return ph.Replay("green", "vert en local (1 test(s)) : rouge "
                                 "non reproduit")
            if sha == "222222222222":
                return ph.Replay("red", failed=(T2179,))
            return ph.Replay("green", "vert en local (1 test(s)) : rouge non "
                             "reproduit")

        ph.replay_locally = replay
        ph.tick(self.ctx)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        excluded = [auto[i + 1] for i, arg in enumerate(auto) if arg == "--exclude"]
        # u2 seule est désignée ; u1 (où B a rougi avant d'être corrigé) reste.
        self.assertEqual(excluded, ["7654"])
        self.assertNotIn("7629", excluded)
        self.assertEqual(self.shell.ran("work", "move", "7629"), [])
        self.assertNotIn("auteur-7629", [to for to, _ in self.shell.mails])
        self.assertEqual(len(self.shell.ran("work", "move", "7654", "build")), 1)
        # B n'est pas passé aux préfixes : seul A y est situé.
        self.assertEqual([sha for sha, _ in calls],
                         [HEAD, "111111111111", "222222222222"])
        self.assertEqual(calls[0][1], [T2179, T4572])
        self.assertEqual(calls[1][1], [T2179])
        self.assertEqual(calls[2][1], [T2179])
        pilot = [text for to, text in self.shell.mails if to == "mesh-design"]
        self.assertTrue(any("instable" in text and T4572 in text
                            for text in pilot), pilot)


class RedHeadPublishTest(Base):
    """#6665 (récidive de #6565) : `publish` ne redemande jamais une ci-full
    déjà terminée non verte sur la tête gelée ; le rouge suit son chemin."""

    def frozen_without_mark(self, *notes):
        item = carrier(notes=notes)
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        return item

    def test_tete_rouge_sans_marque_ne_redemande_pas_la_ci(self):
        # h-06 (#6658) : la marque « ci demandée » manque (arrêt entre la
        # demande et la marque) ; le tic sortait en rc 1 sur le refus de `ci run`.
        item = self.frozen_without_mark()
        self.shell.ci[4000] = {"runs": [red_run(best=(3801, 3807))]}
        out = ph.tick(self.ctx)
        self.assertIn("rouge consigné", out)
        self.assertEqual(self.shell.ran("ci", "run"), [])
        self.assertIn(ph.MARK_CI + HEAD, ph.marks(item))
        self.assertTrue(any(n.startswith(ph.MARK_RED + "77") for n in ph.marks(item)))
        # le tic suivant ne redit rien au pilote et ne redemande rien
        mails = len(self.shell.mails)
        ph.tick(self.ctx)
        self.assertEqual(len(self.shell.mails), mails)
        self.assertEqual(self.shell.ran("ci", "run"), [])

    def test_tete_rouge_deterministe_sans_marque_recompose(self):
        self.frozen_without_mark()
        self.shell.items[3801] = {"id": 3801, "assignee": "mty-amh-impl-02"}
        self.shell.ci[4000] = {"runs": [red_run()]}
        self.shell.recomposed_head = HEAD2
        ph.tick(self.ctx)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]
        self.assertEqual(len(auto), 1)
        self.assertEqual(auto[0][auto[0].index("--exclude") + 1], "3801")
        run = self.shell.ran("ci", "run", "4000", "--full")
        self.assertEqual([c[c.index("--sha") + 1] for c in run], [HEAD2])

    def test_recomposition_sans_tete_neuve_bornee(self):
        # la reprise republie la même tête rouge : une recomposition au plus,
        # puis rouge consigné — jamais de `ci run` refusé, jamais de boucle.
        item = self.frozen_without_mark()
        self.shell.items[3801] = {"id": 3801, "assignee": "mty-amh-impl-02"}
        self.shell.ci[4000] = {"runs": [red_run()]}
        out = ph.tick(self.ctx)
        self.assertIn("épuisé", out)
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]
        self.assertEqual(len(auto), 1)
        self.assertEqual(self.shell.ran("ci", "run"), [])
        self.assertTrue(any(n.startswith(ph.MARK_RED + "77") for n in ph.marks(item)))

    def test_ci_en_cours_ou_absente_demande_ordinaire(self):
        self.frozen_without_mark()
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        ph.tick(self.ctx)
        self.assertEqual(len(self.shell.ran("ci", "run", "4000", "--full")), 1)

    def test_lecture_ci_impossible_garde_la_demande_ordinaire(self):
        self.frozen_without_mark()
        run = self.shell.run

        def unreadable(cmd, **kw):
            if cmd[:3] == ["ameesh", "ci", "status"]:
                self.shell.calls.append(list(cmd))
                return ph.Result(1, "", "base indisponible")
            return run(cmd, **kw)
        self.shell.run = unreadable
        ph.tick(self.ctx)
        self.assertEqual(len(self.shell.ran("ci", "run", "4000", "--full")), 1)


class EstimateGuardTest(Base):
    """B1 : la commande de création passe la vraie garde de `ameesh work add`."""

    def test_creation_passe_la_garde_l157_pour_un_agent(self):
        from ameesh import estimates, mesh_cli
        self.shell.items[4000] = carrier()
        ph.tick(self.ctx)
        args = mesh_cli.build_parser().parse_args(self.shell.added[0])
        self.assertEqual(args.actor, "mesh-design")
        saved = estimates.is_agent
        estimates.is_agent = lambda db, actor: True  # mesh-design est au registre
        try:
            minutes = estimates.parse(args.estimate) if args.estimate else None
            self.assertFalse(estimates.check(None, args.actor, minutes))
            with self.assertRaises(estimates.EstimateError):  # le témoin mord
                estimates.check(None, args.actor, None)
        finally:
            estimates.is_agent = saved
        self.assertEqual(minutes, 50)
        self.assertIn("#11809", args.estimate_source)


class ResumeTest(Base):
    """B2 : arrêt ou échec entre deux gestes, reprise sur le même porteur."""

    def unfrozen(self, *notes, created=NOW - 3600):
        item = carrier(sha="", created=created)
        item["events"] = [{"note": n, "created_ts": NOW - 3000 + i}
                          for i, n in enumerate(notes)]
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        return item

    def autos(self):
        return [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]

    def test_porteur_sans_tentative_repris(self):
        self.unfrozen()
        def frozen(cmd, _orig=self.shell.run, **kw):
            out = _orig(cmd, **kw)
            if "paquet-auto.py" in " ".join(cmd):
                self.shell.items[4000]["freeze"] = {"declared": {"sha": HEAD}}
            return out
        self.shell.run = frozen
        self.assertIn("ci-full demandée", ph.tick(self.ctx))
        # aucune marque : paquet-auto n'a jamais tourné, tentative 1 sans --force
        self.assertNotIn("--force", self.autos()[0])
        self.assertIn(ph.MARK_ATTEMPT + "composition n=1 base=-",
                      " ".join(ph.marks(self.shell.items[4000])))
        self.assertEqual(self.shell.ran("work", "add"), [])

    def test_porteur_tout_juste_cree_attend(self):
        self.unfrozen(created=NOW - 30)
        self.assertIn("en cours", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])

    def test_paquet_auto_refuse_une_composition_vivante_sans_echec(self):
        # #4329 : le refus « composition en cours » (rc 3) n'est pas un échec
        # de composition : aucune marque d'échec, aucun courrier.
        item = self.unfrozen()
        self.shell.auto_rc = ph.auto.IN_PROGRESS_RC
        self.shell.auto_out = "paquet-auto : composition en cours (hote:1)\n"
        out = ph.tick(self.ctx)
        self.assertIn("composition en cours", out)
        notes = ph.marks(item)
        self.assertTrue(notes)
        self.assertFalse([n for n in notes if n.startswith(ph.MARK_FAILED)])
        self.assertEqual(self.shell.mails, [])

    def test_pause_relue_avant_poussee_non_decomptee(self):
        # #5084 : la pause posée pendant la tentative l'arrête avant la
        # poussée ; ni échec décompté ni courrier, une marque non concluante
        item = self.unfrozen()
        self.shell.auto_rc = ph.auto.PAUSED_RC
        self.shell.auto_out = "paquet-auto : pause posée pendant la tentative\n"
        out = ph.tick(self.ctx)
        self.assertIn("pause", out)
        self.assertEqual(self.autos()[0][self.autos()[0].index("--pause-project") + 1],
                         "ameesh")
        notes = ph.marks(item)
        self.assertFalse([n for n in notes if n.startswith(ph.MARK_FAILED)])
        [fenced] = [n for n in notes if n.startswith(ph.MARK_FENCED)]
        self.assertTrue(ph.FENCED_RE.match(fenced))
        self.assertTrue(ph.attempts(item)[-1].fenced)
        self.assertEqual(self.shell.mails, [])

    def test_tentative_vivante_sur_cet_hote_attend(self):
        self.ctx.alive = lambda pid: True
        self.unfrozen(ph.MARK_ATTEMPT + "composition n=1 base=- par=%s:99" % self.ctx.host)
        self.assertIn("en cours", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])

    def test_tentative_vivante_sous_un_autre_nom_de_script_attend(self):
        # #4501 : le pid de la tentative est vivant mais sa ligne de commande
        # ne nomme pas `paquet-horaire` (h-12 : `scripts/.h12-tick.py`) ; le
        # tic ne recompose pas le même porteur.
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        item = carrier(notes=(ph.MARK_ATTEMPT
                              + "composition n=1 base=%s par=%s:%d"
                              % (HEAD, self.ctx.host, proc.pid),))
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        self.assertIn("en cours", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])

    def test_ci_full_en_cours_sur_la_tete_gelee_suspend_la_reprise(self):
        # #4501 : la tentative est morte, mais la tête poussée (gelée) est sous
        # ci-full ; un second composeur ne recompose pas par-dessus.
        self.ctx.alive = lambda pid: False
        item = carrier(notes=(ph.MARK_ATTEMPT + "composition n=1 base=%s par=%s:99"
                              % (HEAD, self.ctx.host),))
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        out = ph.tick(self.ctx)
        self.assertIn("ci-full en cours", out)
        self.assertEqual(self.autos(), [])
        self.assertEqual(self.shell.ran("ci", "run"), [])

    def test_ci_full_en_cours_sur_la_tete_de_branche_vue_suspend_la_reprise(self):
        # #4501 : une poussée plus récente, pas encore gelée (fenêtre entre
        # `push` et `frozen`), est déjà sous CI ; la reprise attend.
        self.ctx.alive = lambda pid: False
        item = carrier(notes=(ph.MARK_ATTEMPT + "composition n=1 base=%s par=%s:99"
                              % (HEAD, self.ctx.host),))
        item["branch_head"] = HEAD2
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        self.shell.ci[4000] = {"runs": [dict(red_run(), head_sha=HEAD2,
                                             status="running")]}
        out = ph.tick(self.ctx)
        self.assertIn("ci-full en cours", out)
        self.assertEqual(self.autos(), [])

    def test_recomposition_du_pilote_refusee_pendant_une_ci_full(self):
        self.shell.items[4000] = carrier()
        self.shell.ci[4000] = {"runs": [dict(red_run(), status="running")]}
        with self.assertRaisesRegex(ph.InputError, "ci-full en cours"):
            ph.pilot_recompose(self.ctx, 4000, [], [])
        self.assertEqual(self.autos(), [])

    def test_tentative_morte_sur_cet_hote_reprise(self):
        self.ctx.alive = lambda pid: False
        item = self.unfrozen(
            ph.MARK_ATTEMPT + "composition n=1 base=- par=%s:99" % self.ctx.host)
        self.shell.auto_rc = 1
        with self.assertRaises(ph.HoraireError):
            ph.tick(self.ctx)
        self.assertIn("--force", self.autos()[0])
        notes = ph.marks(item)
        self.assertIn(ph.MARK_FAILED + "composition n=2 base=- rc=1", notes)
        # l'échec consigné est repris au tic suivant, sans attendre de délai
        self.shell.auto_rc = 0
        ph.tick(self.ctx)
        tried = [n for n in ph.marks(item) if n.startswith(ph.MARK_ATTEMPT)]
        self.assertIn("composition n=3", tried[-1])

    def test_autre_hote_attend_le_delai(self):
        item = self.unfrozen(ph.MARK_ATTEMPT + "composition n=1 base=- par=autre:9")
        self.assertIn("en cours", ph.tick(self.ctx))
        item["events"][0]["created_ts"] = NOW - ph.ATTEMPT_STALE - 1
        self.shell.auto_out = "aucune unité composée\n"
        self.assertIn("rien composé", ph.tick(self.ctx))
        self.assertEqual(len(self.autos()), 1)

    def test_autre_hote_epoque_ancienne_reprise_au_tic_suivant(self):
        # #4087 : h-46, tentative d'agents-2 (époque 277), bail passé à 279
        self.ctx.epoch = 279
        self.unfrozen(ph.MARK_ATTEMPT + "composition n=1 base=- par=autre:9 epoque=277")
        self.shell.auto_out = "aucune unité composée\n"
        self.assertIn("rien composé", ph.tick(self.ctx))
        auto = self.autos()[0]
        self.assertIn("--force", auto)
        tried = [n for n in ph.marks(self.shell.items[4000])
                 if n.startswith(ph.MARK_ATTEMPT)]
        self.assertTrue(tried[-1].startswith(ph.MARK_ATTEMPT + "composition n=2 "))
        self.assertTrue(tried[-1].endswith(" epoque=279"))

    def test_autre_hote_meme_epoque_reste_en_cours(self):
        self.ctx.epoch = 279
        item = self.unfrozen(
            ph.MARK_ATTEMPT + "composition n=1 base=- par=autre:9 epoque=279")
        item["events"][0]["created_ts"] = NOW - ph.ATTEMPT_STALE - 1
        self.assertIn("en cours", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])

    def test_autre_hote_sans_epoque_du_tic_attend_le_delai(self):
        self.unfrozen(ph.MARK_ATTEMPT + "composition n=1 base=- par=autre:9 epoque=277")
        self.assertIn("en cours", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])

    def test_meme_hote_pid_vivant_malgre_l_epoque(self):
        self.ctx.epoch = 279
        self.ctx.alive = lambda pid: True
        self.unfrozen(ph.MARK_ATTEMPT + "composition n=1 base=- par=%s:99 epoque=277"
                      % self.ctx.host)
        self.assertIn("en cours", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])

    def test_marque_recomposition_avec_epoque_relue(self):
        found = ph.attempts({"events": [{"note": ph.MARK_ATTEMPT + "recomposition n=1 "
                                         "base=%s par=autre:9 run=77 sans=3801,3807 "
                                         "epoque=12" % HEAD}]})
        self.assertEqual((found[0].run_id, found[0].exclude, found[0].epoch),
                         ("77", [3801, 3807], 12))

    def test_epoque_du_bail_lue_a_l_environnement(self):
        with mock.patch.dict(os.environ, {"AMEESH_LEASE_EPOCH": "279"}):
            self.assertEqual(ph.lease_epoch(), 279)
        with mock.patch.dict(os.environ, {"AMEESH_LEASE_EPOCH": "x"}):
            self.assertEqual(ph.lease_epoch(), 0)

    def test_reprise_epuisee_signalee_une_fois(self):
        notes = []
        for n in range(1, ph.MAX_ATTEMPTS + 1):
            notes += [ph.MARK_ATTEMPT + "composition n=%d base=- par=autre:9" % n,
                      ph.MARK_FAILED + "composition n=%d base=- rc=1" % n]
        self.unfrozen(*notes)
        self.assertIn("épuisée", ph.tick(self.ctx))
        self.assertEqual(self.autos(), [])
        self.assertEqual(len(self.shell.mails), 1)
        self.assertIn("épuisée, déjà signalée", ph.tick(self.ctx))
        self.assertEqual(len(self.shell.mails), 1)

    def test_recomposition_interrompue_reprise_sans_reecrire_aux_auteurs(self):
        item = carrier(notes=(ph.MARK_CI + HEAD,))
        item["events"] = [{"note": ph.MARK_CI + HEAD, "created_ts": NOW - 900},
                          {"note": ph.MARK_ATTEMPT + "recomposition n=1 base=%s par=autre:9 "
                           "run=77 sans=3801" % HEAD, "created_ts": NOW - 800},
                          {"note": ph.MARK_FAILED + "recomposition n=1 base=%s rc=1" % HEAD,
                           "created_ts": NOW - 700}]
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        self.shell.ci[4000] = {"runs": [red_run()]}
        self.shell.recomposed_head = HEAD2
        ph.tick(self.ctx)
        auto = self.autos()[0]
        self.assertIn("--force", auto)
        self.assertEqual(auto[auto.index("--exclude") + 1], "3801")
        # #4581 : une reprise de recomposition garde la même composition de
        # départ, sans réadmettre les lots prêts entre-temps.
        self.assertEqual(auto[auto.index("--keep-composition") + 1], HEAD)
        self.assertIn(ph.MARK_ATTEMPT + "recomposition n=2 base=%s" % HEAD,
                      " ".join(ph.marks(item)))
        self.assertNotIn("mty-amh-impl-02", [to for to, _ in self.shell.mails])
        self.assertFalse(any(n.startswith(ph.MARK_RED) for n in ph.marks(item)))


class ClassifyTest(unittest.TestCase):
    def test_cas(self):
        self.assertTrue(ph.classify(red_run()).deterministic)
        self.assertEqual(ph.classify(red_run()).lots, [3801])
        self.assertFalse(ph.classify(red_run(status="cancelled")).deterministic)
        self.assertFalse(ph.classify(red_run(part="job")).deterministic)
        self.assertFalse(ph.classify(red_run(attribution=False)).deterministic)
        inherited = red_run()
        inherited["failures"][0]["inherited"] = True
        self.assertFalse(ph.classify(inherited).deterministic)

    def test_unites_du_manifeste(self):
        units = ph.composition_units(RESOLVED)
        self.assertEqual([u.resolution for u in units], [True, False])
        self.assertEqual(units[0].lots, [3779, 3755])

    def test_heure_locale(self):
        start = ph.hour_start(NOW, ZONE)
        self.assertEqual(datetime.fromtimestamp(start, ZONE).minute, 0)
        self.assertLessEqual(NOW - start, 3600)


class BestWeightTest(unittest.TestCase):
    """`best` est un poids (#3801), pas un booléen."""

    def run_with(self, *weights):
        run = red_run()
        run["attribution"]["tests"][0]["units"] = [
            {"lot": 3801 + i, "best": w} for i, w in enumerate(weights)]
        return ph.classify(run)

    def test_poids_distincts_un_seul_meilleur(self):
        verdict = self.run_with(4, 2, 1)
        self.assertTrue(verdict.deterministic)
        self.assertEqual(verdict.lots, [3801])

    def test_egalite_et_preuve_faible(self):
        self.assertFalse(self.run_with(4, 4).deterministic)
        self.assertIn("faible", self.run_with(2, 1).why)


class FreshTest(unittest.TestCase):
    """Revue cx2 : un clone qui n'est pas à la tête exacte de la cible n'écrit rien."""

    def ctx(self, local, remote, *, fetch_rc=0, dirty=""):
        calls = []

        class Git:
            def run(self, cmd, **kw):
                calls.append(cmd)
                if "fetch" in cmd:
                    return ph.Result(fetch_rc, "", "réseau" if fetch_rc else "")
                if "rev-parse" in cmd:
                    return ph.Result(0, (local if cmd[-1] == "HEAD^{commit}" else remote) + "\n")
                if "status" in cmd:
                    return ph.Result(0, dirty)
                raise AssertionError(cmd)
        return ph.Context(repo=ROOT, target="main", project="ameesh", pilot="p",
                          actor="p", shell=Git(), zone=ZONE), calls

    def test_tete_exacte(self):
        ctx, _ = self.ctx(HEAD, HEAD)
        ph.check_fresh(ctx)

    def test_refus(self):
        for kw in ({"local": HEAD, "remote": HEAD2}, {"local": HEAD, "remote": HEAD, "fetch_rc": 1},
                   {"local": HEAD, "remote": HEAD, "dirty": " M scripts/paquet-horaire.py"}):
            ctx, _ = self.ctx(**kw)
            with self.assertRaises(ph.HoraireError):
                ph.check_fresh(ctx)

    def test_main_refuse_sans_aucun_geste(self):
        saved = (ph.check_fresh, ph.tick, ph.align_schema, ph.read_pause)
        ph.read_pause = lambda project, target, **kw: None
        ticked = []
        def stale(ctx):
            raise ph.Stale("code périmé")
        ph.check_fresh, ph.tick = stale, lambda ctx: ticked.append(ctx) or "x"
        ph.align_schema = lambda ctx: ticked.append("schéma")
        try:
            # #5696 (B dev3) : aucune alerte réelle depuis un banc ; le code
            # périmé sort en 3 (refus attendu), sans alerte
            # canon simulé (N dev3) : sans AMEESH_CONFIG, `_zone` sortirait en 1
            with mock.patch.dict(os.environ, {}, clear=False), \
                    mock.patch.object(ph, "_zone", return_value=(ZONE, mock.Mock())), \
                    mock.patch.object(ph, "alert_tick") as alert:
                self.assertEqual(ph.main(["tick", "--repo", str(ROOT)]), ph.STALE_RC)
        finally:
            ph.check_fresh, ph.tick, ph.align_schema, ph.read_pause = saved
        self.assertEqual(ticked, [])
        self.assertEqual(alert.call_count, 0)


class SchemaTest(unittest.TestCase):
    """#4075 : le tic pose les migrations additives de la tête avant tout geste ;
    un refus nomme les migrations, ouvre un lot d'empreinte et écrit au pilote
    et au bureau, une fois par empreinte."""

    ADDITIVE = "0499_operator_pause_until: additive\n"

    def ctx(self, read=(0, ""), apply=(0, "1 migration(s) applied\n"), *,
            dry_run=False, created=True):
        calls, mails = [], []

        class Sh:
            def run(self, cmd, input_text=None, **kw):
                if cmd[0] == "agent-mail":
                    calls.append(cmd)
                    mails.append((cmd[2], cmd, input_text))
                    return ph.Result(0)
                calls.append(_logical(cmd, input_text))
                if cmd[0] == "ameesh":
                    return ph.Result(0, json.dumps({"created": created, "lot": 4100}))
                if cmd[-1] == "--dry-run":
                    rc, out = read
                else:
                    # #5097 : une suite de réponses pour les essais successifs
                    rc, out = apply.pop(0) if isinstance(apply, list) else apply
                return ph.Result(rc, out, "")
        ctx = ph.Context(repo=ROOT, target="main", project="ameesh", pilot="mesh-design",
                         actor="mesh-design", shell=Sh(), python="python3", zone=ZONE,
                         dry_run=dry_run)
        return ctx, calls, mails

    def test_a_jour_une_seule_lecture(self):
        ctx, calls, mails = self.ctx(read=(0, "schema up to date: no migration to apply\n"))
        ph.align_schema(ctx)
        self.assertEqual([c[-1] for c in calls], ["--dry-run"])
        self.assertEqual((ctx.log, mails), ([], []))

    def test_pose_additive_depuis_le_src_du_clone(self):
        ctx, calls, mails = self.ctx(read=(0, self.ADDITIVE))
        ph.align_schema(ctx)
        self.assertEqual(calls[1][:2], ["python3", "-c"])
        self.assertEqual(calls[1][3:], [str(ROOT / "src"), "--additive-only"])
        self.assertTrue(any("0499_operator_pause_until" in line for line in ctx.log))
        self.assertEqual(mails, [])

    def test_non_additive_jamais_posee(self):
        ctx, calls, mails = self.ctx(read=(0, self.ADDITIVE + "0500_x: NOT additive — drop column\n"))
        with self.assertRaises(ph.HoraireError) as caught:
            ph.align_schema(ctx)
        self.assertNotIn("--additive-only", [c[-1] for c in calls])
        self.assertIn("0500_x", str(caught.exception))
        self.assertEqual([m[0] for m in mails], ["mesh-design", "bureau"])

    def test_droit_ddl_absent_nomme_et_alerte(self):
        ctx, calls, mails = self.ctx(
            read=(0, self.ADDITIVE),
            apply=(1, "migration failed: permission denied for table work_items\n"))
        with self.assertRaises(ph.HoraireError) as caught:
            ph.align_schema(ctx)
        text = str(caught.exception)
        self.assertIn("0499_operator_pause_until", text)
        self.assertIn("droit DDL", text)
        fingerprint = [c for c in calls if c[0] == "ameesh"][0]
        self.assertEqual(fingerprint[1:4], ["work", "fingerprint", "open"])
        self.assertIn("paquet-horaire:schema:droit-ddl:0499_operator_pause_until", fingerprint)
        self.assertEqual([m[0] for m in mails], ["mesh-design", "bureau"])
        self.assertIn("4100", mails[0][1])
        self.assertIn("droit DDL", mails[0][2])

    def test_cause_notee_dans_le_lot(self):
        # #5097 : le lot d'empreinte porte la cause, pas seulement le courrier.
        ctx, calls, _ = self.ctx(read=(0, self.ADDITIVE),
                                 apply=(1, "migration failed: syntax error at or near x\n"))
        with self.assertRaises(ph.HoraireError):
            ph.align_schema(ctx)
        note = [c for c in calls if c[:3] == ["ameesh", "work", "note"]]
        self.assertEqual(len(note), 1)
        self.assertEqual(note[0][3], "4100")
        self.assertIn("syntax error at or near x", note[0][4])

    def test_verrou_passager_second_essai(self):
        ctx, calls, mails = self.ctx(read=(0, self.ADDITIVE), apply=[
            (1, "canceling statement due to lock timeout\n"),
            (0, "1 migration(s) applied\n")])
        ph.align_schema(ctx)
        self.assertEqual([c[-1] for c in calls].count("--additive-only"), 2)
        self.assertEqual(mails, [])
        self.assertTrue(any("posée" in line for line in ctx.log))

    def test_verrou_deux_fois_empreinte_verrou(self):
        ctx, calls, mails = self.ctx(read=(0, self.ADDITIVE), apply=[
            (1, "canceling statement due to lock timeout\n")] * 2)
        with self.assertRaises(ph.HoraireError) as caught:
            ph.align_schema(ctx)
        self.assertIn("lock_timeout", str(caught.exception))
        self.assertEqual([c[-1] for c in calls].count("--additive-only"), 2)
        fingerprint = [c for c in calls if c[1:4] == ["work", "fingerprint", "open"]][0]
        self.assertIn("paquet-horaire:schema:verrou:0499_operator_pause_until", fingerprint)
        self.assertEqual([m[0] for m in mails], ["mesh-design", "bureau"])

    def test_empreinte_deja_ouverte_aucun_courrier(self):
        ctx, _, mails = self.ctx(read=(0, self.ADDITIVE), apply=(1, "permission denied"),
                                 created=False)
        with self.assertRaises(ph.HoraireError):
            ph.align_schema(ctx)
        self.assertEqual(mails, [])

    def test_essai_lit_seulement(self):
        ctx, calls, mails = self.ctx(read=(0, self.ADDITIVE), dry_run=True)
        ph.align_schema(ctx)
        self.assertEqual([c[-1] for c in calls], ["--dry-run"])
        self.assertEqual(mails, [])

    def test_code_reel_charge_le_src_donne(self):
        # Le code passé à `-c` importe `ameesh.cli` depuis argv[1] ; `--help`
        # n'exécute jamais `migrate` (cli.main), donc aucune base n'est lue.
        proc = subprocess.run([sys.executable, "-I", "-c", ph.MIGRATE_CODE,
                               str(ROOT / "src"), "--help"],
                              capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("agent-mail migrate", proc.stdout)


class GitIdentityTest(unittest.TestCase):
    """#3916 : un HOME sans .gitconfig, la composition commite quand même."""

    def test_main_pose_l_identite_du_pilote(self):
        saved = (ph.check_fresh, ph.tick, ph.align_schema, ph.read_pause)
        ph.read_pause = lambda project, target, **kw: None
        seen = []
        ph.check_fresh = ph.align_schema = lambda ctx: None
        ph.tick = lambda ctx: seen.append(
            (os.environ.get("GIT_AUTHOR_NAME"),
             os.environ.get("GIT_COMMITTER_EMAIL"))) or "x"
        # La CI n'a pas de canon compilé (config vide) : le fuseau est simulé,
        # comme check_fresh et tick, pour ne tester que l'identité posée.
        from ameesh import config as config_mod, mechanics
        zone = mock.Mock(timezone="Europe/Paris")
        try:
            with mock.patch.dict(os.environ, {}, clear=False), \
                    mock.patch.object(config_mod, "load", lambda *a, **k: {}), \
                    mock.patch.object(mechanics, "configured", lambda *a, **k: zone):
                for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                            "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
                    os.environ.pop(key, None)
                self.assertEqual(ph.main(["tick", "--repo", str(ROOT),
                                          "--pilot", "pilote-x"]), 0)
        finally:
            ph.check_fresh, ph.tick, ph.align_schema, ph.read_pause = saved
        self.assertEqual(seen, [("pilote-x", "pilote-x@ameesh.invalid")])

    def test_commit_sans_gitconfig(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {}, clear=False):
            home = Path(tmp) / "home"
            home.mkdir()
            repo = Path(tmp) / "repo"
            for key in list(os.environ):
                if key.startswith("GIT_"):
                    os.environ.pop(key)
            os.environ.update({"HOME": str(home), "XDG_CONFIG_HOME": str(home),
                               "GIT_CONFIG_NOSYSTEM": "1",
                               "EMAIL": "", "GIT_CONFIG_GLOBAL": os.devnull})
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            env = ph.pose_git_identity("pilote-x")
            done = subprocess.run(
                ["git", "-C", str(repo), "-c", "user.useConfigOnly=true",
                 "commit", "-q", "--allow-empty", "-m", "témoin"],
                capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            who = subprocess.run(
                ["git", "-C", str(repo), "log", "-1", "--format=%an <%ae> / %cn <%ce>"],
                capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(env["GIT_COMMITTER_NAME"], "pilote-x")
        self.assertEqual(who, "pilote-x <pilote-x@ameesh.invalid> / "
                              "pilote-x <pilote-x@ameesh.invalid>")


class ExcludeOptionTest(unittest.TestCase):
    def test_paquet_auto_accepte_exclude(self):
        parsed = []
        original = ph.auto.compose_packet
        ph.auto.compose_packet = lambda args: parsed.append(args.exclude) or 0
        try:
            rc = ph.auto.main(["--name", "h-x", "--carrier", "9",
                               "--exclude", "3801", "--exclude", "3755"])
        finally:
            ph.auto.compose_packet = original
        self.assertEqual(rc, 0)
        self.assertEqual(parsed, [[3801, 3755]])

    def test_paquet_auto_accepte_exclude_reason_apparie(self):
        # #4201 : --exclude-reason est répétable et suit l'ordre des --exclude.
        parsed = []
        original = ph.auto.compose_packet
        ph.auto.compose_packet = lambda args: parsed.append(
            (args.exclude, args.exclude_reason)) or 0
        try:
            rc = ph.auto.main([
                "--name", "h-x", "--carrier", "9",
                "--exclude", "3801", "--exclude-reason", "B de relecture",
                "--exclude", "3755", "--exclude-reason", "rouge local"])
        finally:
            ph.auto.compose_packet = original
        self.assertEqual(rc, 0)
        self.assertEqual(parsed, [([3801, 3755],
                                   ["B de relecture", "rouge local"])])

    def test_paquet_auto_courrier_avec_expediteur(self):
        seen = []
        original = ph.auto.run_command
        ph.auto.run_command = lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, b"", b"")
        try:
            ph.auto.send_mail("mesh-design", 9, "corps", "mesh-design")
            ph.auto.send_mail("mesh-design", 9, "corps")
        finally:
            ph.auto.run_command = original
        self.assertEqual(seen[0][-2:], ["--from", "mesh-design"])
        self.assertNotIn("--from", seen[1])

    def test_paquet_auto_expediteur_par_defaut_le_role(self):
        parsed = []
        original = ph.auto.compose_packet
        ph.auto.compose_packet = lambda args: parsed.append(args.sender) or 0
        env = {k: v for k, v in os.environ.items() if k != "AGENT_MAIL_NAME"}
        env["AMEESH_ROLE"] = "mesh-design"
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                ph.auto.main(["--name", "h-x", "--carrier", "9"])
            ph.auto.main(["--name", "h-x", "--carrier", "9", "--from", "x"])
        finally:
            ph.auto.compose_packet = original
        self.assertEqual(parsed, ["mesh-design", "x"])



class LongTextStdinTest(Base):
    """#7091 : la projection des contrats de h-20261112-06 dépassait 128 Kio
    (MAX_ARG_STRLEN) ; passée en argv, `ameesh work note` mourait en E2BIG
    et chaque tentative du paquet échouait après la passe des contrats."""

    BIG = "paquet-auto: contrats\n" + "x" * (200 * 1024)
    LIMIT = 128 * 1024

    def assert_argv_bounded(self):
        for argv in self.shell.argvs:
            for arg in argv:
                self.assertLess(len(arg.encode()), self.LIMIT, argv[:4])

    def test_note_de_plus_de_200_kio_par_stdin(self):
        self.shell.items[4000] = carrier()
        self.ctx.note(4000, self.BIG)
        [argv] = self.shell.argvs
        self.assertEqual(argv, ["ameesh", "work", "note", "4000", "-",
                                "--actor", "mesh-design"])
        self.assertEqual(self.shell.items[4000]["events"][-1]["note"], self.BIG)
        self.assert_argv_bounded()

    def test_retrait_du_paquet_et_alerte_par_stdin(self):
        run = self.shell.run

        def opened(cmd, **kw):
            if cmd[1:4] == ["work", "fingerprint", "open"]:
                self.shell.argvs.append(list(cmd))
                return ph.Result(0, json.dumps({"created": True, "lot": 4100}))
            return run(cmd, **kw)

        self.shell.run = opened
        ph.alert_once(self.ctx, "k", "titre", "tick", self.BIG)
        tests = ["tests.test_x.T.test_%d" % i for i in range(20000)]
        ph.exclude(self.ctx, 3801, 4000, "h-20261112-06", "77", tests)
        [move] = self.shell.ran("work", "move", "3801", "build")
        self.assertIn(tests[-1], move[move.index("--note") + 1])
        [note] = self.shell.ran("work", "note")
        self.assertEqual(note[4], self.BIG)
        self.assert_argv_bounded()

    def test_paquet_auto_note_du_porteur_par_stdin(self):
        auto = ph.auto
        with mock.patch.object(auto, "run_command",
                               return_value=subprocess.CompletedProcess([], 0, b"", b"")) as run:
            said = auto.note_carrier(ROOT, 4000, self.BIG)
        self.assertEqual(said, "note du porteur #4000 écrite")
        self.assertEqual(run.call_args.args[0], ["ameesh", "work", "note", "4000", "-"])
        self.assertEqual(run.call_args.kwargs["input_text"], self.BIG)
        with mock.patch.object(auto, "run_command",
                               side_effect=OSError(7, "Argument list too long")):
            said = auto.note_carrier(ROOT, 4000, "x")
        self.assertIn("non écrite", said)


if __name__ == "__main__":
    unittest.main()
