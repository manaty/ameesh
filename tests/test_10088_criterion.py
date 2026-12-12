# SPDX-License-Identifier: AGPL-3.0-only
"""#10088 — un critère d'acceptation déclaré retient la fermeture au-delà de la fusion.

Le canon §5 dit « fait = actif en prod » ; pour ameesh, l'activation se lit sur
le staging. Un lot qui déclare un critère mesurable (« Critère : … ») ne peut
pas être livré sur le seul constat de fusion : `work.close_merged` retient la
clôture jusqu'à une note « critère vérifié : … » postérieure au dernier gel.
Un lot sans critère déclaré garde le comportement d'avant.
"""
from __future__ import annotations

import time
import datetime
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import activation, debit, storage, work

from .support import PgTestCase

SHA = "a" * 40
T = 1_800_000_000.0
H = 3600.0


def active_since(at: float):
    """Le lecteur d'activation d'un commit actif en staging depuis `at`."""
    return lambda sha: {"at": at, "why": ""}


def not_active(sha):
    return {"at": None, "why": "commit fusionné pas encore actif en staging"}


class DeclaredCriterionTest(unittest.TestCase):
    """Le protocole de texte : ce qui est un critère, et ce qui le vérifie."""

    def test_un_critere_est_une_phrase_qui_commence_par_critere(self):
        self.assertEqual(
            work.acceptance_criterion(
                "Pistes : 13 psql. Critère : deux runs consécutifs sous 30 min."),
            "deux runs consécutifs sous 30 min")
        self.assertEqual(
            work.acceptance_criterion(
                "Le correctif est posé. Critère inchangé : deux runs sous 30 min."),
            "deux runs sous 30 min")
        self.assertEqual(
            work.acceptance_criterion("**Critère d'acceptation** : le smoke passe."),
            "le smoke passe")
        self.assertEqual(
            work.acceptance_criterion(
                "Un lot sans mesure.\n\nCritère : le staging atteste le commit."),
            "le staging atteste le commit")
        # le critère s'arrête à la phrase : la suite du corps n'en fait pas
        # partie, et un point interne (v1.2) ne coupe pas.
        self.assertEqual(
            work.acceptance_criterion(
                "Critère : le smoke passe. Puis on fera autre chose."),
            "le smoke passe")
        self.assertEqual(
            work.acceptance_criterion("Critère : l'API v1.2 répond en 200 ms."),
            "l'API v1.2 répond en 200 ms")

    def test_une_prose_qui_n_est_pas_un_critere_ne_compte_pas(self):
        for body in ("", None, "Les critères de sortie sont ailleurs.",
                     "Critère sans deux-points.", "Le corps cite « critère » : non.",
                     "Un critère est une phrase."):
            with self.subTest(body=body):
                self.assertEqual(work.acceptance_criterion(body), "")

    def test_la_verification_est_une_note_explicite(self):
        for note in ("critère vérifié : 2 runs à 28 min",
                     "Critère vérifié : mesure ci-dessus.",
                     "Le point est fait. Critère vérifié: 2 runs."):
            with self.subTest(note=note):
                self.assertTrue(work.CRITERION_VERIFIED_RE.search(note))
        for note in ("critère non vérifié", "critères de sortie",
                     "le critère a été examiné : non"):
            with self.subTest(note=note):
                self.assertFalse(work.CRITERION_VERIFIED_RE.search(note))

    def test_une_note_sans_mesure_ne_constate_rien(self):
        """#10203 : la mesure suit les deux-points, sur la même ligne."""
        self.assertEqual(work.criterion_measure("critère vérifié : 2 runs à 28 min"),
                         "2 runs à 28 min")
        self.assertEqual(work.criterion_measure("**Critère vérifié** : 2 runs."),
                         "2 runs.")
        for note in ("critère vérifié :", "critère vérifié :   ",
                     "critère vérifié : …", "critère vérifié : -",
                     "critère vérifié :\n2 runs", "critère non vérifié : 2 runs"):
            with self.subTest(note=note):
                self.assertEqual(work.criterion_measure(note), "")


class CriterionRetentionTest(PgTestCase):
    def lot(self, body: str, *, actor: str = "dev-a") -> int:
        row = work.add(self.db, title="critère", body=body, app="ameesh")
        work.move(self.db, row["id"], "build")
        return int(row["id"])

    def freeze(self, lot: int) -> None:
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, note)"
            " VALUES (%s, 'frozen', %s, 'test', '')", (lot, SHA))

    def retention(self, lot: int, activated=None, *, sha: str = SHA):
        # par défaut : contenu actif en staging depuis une heure
        activated = activated or active_since(time.time() - H)
        return work.criterion_retention(storage.of(self.db), work.get(self.db, lot),
                                        sha=sha, activated=activated)

    def test_sans_critere_la_fusion_n_est_pas_retenue(self):
        lot = self.lot("Un lot ordinaire, sans mesure.")
        self.assertIsNone(self.retention(lot))

    def test_un_critere_sans_note_retient(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        retention = self.retention(lot)
        self.assertEqual(retention["what"], "criterion")
        self.assertIn("non vérifié", retention["motif"])
        self.assertIn("deux runs", retention["motif"])

    def test_une_note_verifiee_apres_le_gel_leve_la_retenue(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        self.freeze(lot)
        work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
        self.assertIsNone(self.retention(lot))

    def test_une_note_anterieure_au_gel_ne_vaut_pas(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
        self.freeze(lot)
        self.assertEqual(self.retention(lot)["what"], "criterion")

    def test_une_note_vide_ne_leve_pas_la_retenue(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        self.freeze(lot)
        for note in ("critère vérifié :", "critère vérifié : …"):
            work.note(self.db, lot, note, actor="dev-a")
        self.assertEqual(self.retention(lot)["what"], "criterion")

    def test_une_note_anterieure_a_l_activation_ne_vaut_pas(self):
        """Avant la fusion comme entre la fusion et le staging : la note
        précède l'activation, elle ne mesure pas le contenu actif."""
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        self.freeze(lot)
        work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
        retention = self.retention(lot, active_since(time.time() + H))
        self.assertEqual(retention["what"], "criterion")
        self.assertIn("actif en staging depuis", retention["motif"])

    def test_sans_activation_lisible_la_note_ne_vaut_pas(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        self.freeze(lot)
        work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
        for reader in (not_active, None, lambda sha: 1 / 0):
            with self.subTest(reader=reader):
                retention = work.criterion_retention(
                    storage.of(self.db), work.get(self.db, lot), sha=SHA,
                    activated=reader)
                self.assertEqual(retention["what"], "criterion")
                self.assertIn("en attente d'activation staging", retention["motif"])
                # le débit classe encore la ligne comme attente du critère
                self.assertTrue(work.CRITERION_WITHHELD_RE.search(
                    "contenu fusionné, fermeture retenue : " + retention["motif"]))
        retention = work.criterion_retention(
            storage.of(self.db), work.get(self.db, lot), sha="",
            activated=lambda sha: activation.activated_at(self.db, sha))
        self.assertEqual(retention["activation"], "commit de fusion inconnu")

    def test_un_autre_projet_n_attend_pas_le_staging_ameesh(self):
        """B dev3/cx2 : les attestations ne couvrent qu'ameesh ; le lot d'un
        autre projet se libère sur une note mesurée après le gel, sans
        lecteur d'activation, et reste retenu sans mesure."""
        row = work.add(self.db, title="critère", app="nexlink",
                       body="Objectif. Critère : le paiement est redirigé.")
        lot = int(row["id"])
        self.freeze(lot)
        never = mock.Mock(side_effect=AssertionError("staging ameesh lu"))
        work.note(self.db, lot, "critère vérifié :", actor="dev-a")
        retention = self.retention(lot, never)
        self.assertEqual(retention["what"], "criterion")
        self.assertNotIn("staging", retention["motif"])
        work.note(self.db, lot, "critère vérifié : redirection vue", actor="dev-a")
        self.assertIsNone(self.retention(lot, never))
        never.assert_not_called()
        with mock.patch.object(activation, "activated_at",
                               side_effect=AssertionError("staging ameesh lu")):
            done = work.close_merged(self.db, lot, sha=SHA, actor="test")
        self.assertEqual(done["result"], "merged")

    def test_un_regel_apres_la_note_l_invalide(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        self.freeze(lot)
        work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
        self.assertIsNone(self.retention(lot))
        self.freeze(lot)
        self.assertEqual(self.retention(lot)["what"], "criterion")

    def test_un_journal_illisible_retient(self):
        lot = self.lot("Objectif. Critère : deux runs sous 30 min.")
        row = work.get(self.db, lot)
        broken = SimpleNamespace(work=SimpleNamespace(
            events=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("journal"))))
        retention = work.criterion_retention(broken, row, since=0.0, sha=SHA,
                                             activated=active_since(T))
        self.assertEqual(retention["what"], "unreadable")

    def test_close_merged_retient_puis_ferme(self):
        """#10203 : fusion constatée avant le staging, note entre la fusion et
        l'activation, puis note après l'activation qui seule ferme le lot."""
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        self.freeze(lot)
        seen = []

        def reader(db, sha, *, lot=None, cfg=None):
            seen.append(sha)
            return state["reading"]

        state = {"reading": {"at": None, "why": "commit fusionné pas encore actif"
                                                " en staging"}}
        with mock.patch.object(activation, "activated_at", side_effect=reader):
            first = work.close_merged(self.db, lot, sha=SHA, actor="test")
            self.assertEqual(first["result"], "withheld")
            self.assertIn("en attente d'activation staging", first["detail"])
            self.assertEqual(work.get(self.db, lot)["state"], "build")
            self.assertEqual([m for m in work.milestones(self.db, lot)
                              if m["kind"] == "merged"], [])

            work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
            self.assertEqual(work.close_merged(self.db, lot, sha=SHA, actor="test")
                             ["result"], "withheld")
            # le staging devient actif à l'instant de la note : elle ne compte pas
            noted = max(float(e["created_ts"]) for e in work.events(self.db, lot, None)
                        if "critère vérifié" in (e.get("note") or ""))
            state["reading"] = {"at": noted, "why": ""}
            self.assertEqual(work.close_merged(self.db, lot, sha=SHA, actor="test")
                             ["result"], "withheld")
            work.note(self.db, lot, "critère vérifié : 2 runs à 27 min", actor="dev-a")
            done = work.close_merged(self.db, lot, sha=SHA, actor="test")
        self.assertEqual(set(seen), {SHA})
        self.assertEqual(done["result"], "merged")
        row = work.get(self.db, lot)
        self.assertEqual((row["state"], row["legacy_state"]), ("delivered", "merged"))

    def test_un_lot_sans_critere_se_ferme_comme_avant(self):
        lot = self.lot("Un lot ordinaire, sans mesure.")
        done = work.close_merged(self.db, lot, sha=SHA, actor="test")
        self.assertEqual(done["result"], "merged")


class ActivatedAtTest(unittest.TestCase):
    """#10203 : depuis quand le commit fusionné est actif en staging."""

    MERGE = "m" * 40

    def reading(self, current, history, *, contains=True, inactifs=(),
                incomplets=False, ancestors=("x",), holding=()):
        proof = activation.Evidence(ancestors=list(ancestors) if ancestors else None,
                                    repo="/repo", lots_inactifs=set(inactifs),
                                    lots_incomplets=incomplets)
        holding = set(holding)

        def git(repo, *args, stdin=None):
            return "" if args[-1] in holding else None

        with mock.patch.object(activation, "evidence", return_value=proof), \
                mock.patch.object(activation.Evidence, "contains",
                                  return_value=contains), \
                mock.patch.object(activation, "_git", side_effect=git), \
                mock.patch("ameesh.staging_pending.active_hosts",
                           return_value=current), \
                mock.patch("ameesh.staging_pending.host_history",
                           return_value=history):
            return activation.activated_at(None, self.MERGE, lot=7)

    @staticmethod
    def row(sha, at, absent=False):
        return {"sha": None if absent else sha, "absent": absent, "at": at}

    def test_le_debut_de_la_derniere_suite_d_attestations(self):
        history = {"vm1": [self.row("o", T), self.row("n1", T + H),
                           self.row("r", T + 2 * H), self.row("n2", T + 3 * H),
                           self.row("n3", T + 4 * H)],
                   "vm2": [self.row("n1", T + 2.5 * H)]}
        current = {"vm1": history["vm1"][-1], "vm2": history["vm2"][-1],
                   "poste": {"sha": None, "absent": True, "at": T + 5 * H}}
        # un retour arrière (r) recommence la suite : vm1 depuis T+3h
        got = self.reading(current, history, holding={"n1", "n2", "n3"})
        self.assertEqual(got, {"at": T + 3 * H, "why": ""})

    def test_une_absence_recommence_la_suite(self):
        history = {"vm1": [self.row("n1", T), self.row(None, T + H, absent=True),
                           self.row("n2", T + 2 * H)]}
        got = self.reading({"vm1": history["vm1"][-1]}, history,
                           holding={"n1", "n2"})
        self.assertEqual(got["at"], T + 2 * H)

    def test_sans_preuve_pas_d_instant(self):
        current = {"vm1": self.row("n1", T)}
        history = {"vm1": [self.row("n1", T)]}
        cases = {
            "aucune attestation de staging lisible": dict(ancestors=()),
            "pas encore actif": dict(contains=False),
            "copie root ancienne": dict(inactifs=(7,)),
            "attribution des copies root incomplète": dict(incomplets=True),
            "non datée": dict(holding=()),
        }
        for why, kwargs in cases.items():
            with self.subTest(why=why):
                kwargs.setdefault("holding", {"n1"})
                got = self.reading(current, history, **kwargs)
                self.assertIsNone(got["at"])
                self.assertIn(why, got["why"])
        self.assertEqual(activation.activated_at(None, "")["why"],
                         "commit de fusion inconnu")

    @staticmethod
    def root(row, host, verdict, lots=(), complete=True, relu=None):
        sheet = {"verdict": verdict, "lots": list(lots), "lots_complets": complete}
        if relu is not None:
            sheet["relu"] = relu
        return dict(row, controles_vm={"hotes": {host: sheet}})

    def test_une_copie_root_retablie_date_l_activation_de_la_relecture(self):
        # B cx2 : attestation à T1 dont la copie root cache le lot, relecture
        # root concluante à T3 ; l'activation date de T3, jamais de T1
        stale = self.root(self.row("n1", T), "vm1", "retard", lots=("#7",))
        restored = self.root(self.row("n1", T), "vm1", "ok",
                             relu=datetime.datetime.fromtimestamp(
                                 T + 2 * H, datetime.timezone.utc).isoformat())
        got = self.reading({"vm1": restored}, {"vm1": [stale]}, holding={"n1"})
        self.assertEqual(got, {"at": T + 2 * H, "why": ""})

    def test_une_copie_root_perimee_plus_ancienne_coupe_la_suite(self):
        history = {"vm1": [self.row("n1", T),
                           self.root(self.row("n2", T + H), "vm1", "retard",
                                     lots=("#7",)),
                           self.root(self.row("n3", T + 3 * H), "vm1", "ok")]}
        got = self.reading({"vm1": history["vm1"][-1]}, history,
                           holding={"n1", "n2", "n3"})
        self.assertEqual(got["at"], T + 3 * H)

    def test_une_copie_root_qui_cache_un_autre_lot_ne_coupe_rien(self):
        history = {"vm1": [self.root(self.row("n1", T), "vm1", "retard",
                                     lots=("#8",)),
                           self.row("n2", T + H)]}
        got = self.reading({"vm1": history["vm1"][-1]}, history,
                           holding={"n1", "n2"})
        self.assertEqual(got["at"], T)

    def test_une_liste_incomplete_ou_un_retablissement_non_date_ne_prouve_rien(self):
        incomplete = self.root(self.row("n1", T), "vm1", "retard", complete=False)
        history = {"vm1": [self.row("n0", T - H), incomplete]}
        restored = self.root(self.row("n1", T), "vm1", "ok")
        got = self.reading({"vm1": restored}, history, holding={"n0", "n1"})
        self.assertIsNone(got["at"])
        self.assertIn("rétablissement root de vm1 non daté", got["why"])

    def test_une_erreur_ne_prouve_rien(self):
        with mock.patch.object(activation, "evidence",
                               side_effect=RuntimeError("git")):
            got = activation.activated_at(None, self.MERGE)
        self.assertIsNone(got["at"])
        self.assertIn("illisible", got["why"])


class CriterionDebitTest(unittest.TestCase):
    """#10088 : la retenue « critère » est une attente de l'assigné, pas un
    `qa_merge` — le porteur est clos et le contenu est déjà dans la cible."""

    def report(self, *, verified: bool = False) -> dict:
        events = [
            {"work_item_id": 91, "id": 1, "state": "qa", "at_ts": T - 5 * H,
             "actor": "ameesh",
             "note": 'review-designation:91:10: {"reviewers": [{"name": "rev"}]}'},
            {"work_item_id": 91, "id": 2, "state": "validated", "at_ts": T - 4 * H,
             "actor": "ameesh", "note": "qa → validated — review quorum (#4423)"},
            {"work_item_id": 91, "id": 3, "state": "validated", "at_ts": T - 3 * H,
             "actor": "packet:main",
             "note": "contenu fusionné, fermeture retenue : critère d'acceptation "
                     "non vérifié : deux runs consécutifs sous 30 min — main "
                     "(merged abcdef123456)"},
        ]
        if verified:
            events.append({
                "work_item_id": 91, "id": 4, "state": "validated",
                "at_ts": T - 2 * H, "actor": "dev-a",
                "note": "critère vérifié : 2 runs à 28 min"})
        return debit.build(
            items=[{"id": 91, "title": "critère", "app": "ameesh",
                    "assignee": "dev-a", "state": "validated",
                    "body": "Objectif. Critère : deux runs consécutifs sous 30 min."}],
            milestones=[
                {"work_item_id": 91, "id": 10, "kind": "frozen",
                 "at_ts": T - 5 * H, "sha": SHA, "actor": "dev-a",
                 "verdict": None, "note": ""},
                {"work_item_id": 91, "id": 11, "kind": "verdict",
                 "at_ts": T - 4 * H, "sha": SHA, "actor": "rev",
                 "verdict": "ok", "note": ""}],
            events=events, now=T)

    def test_un_lot_a_critere_fusionne_n_attend_pas_le_paquet(self):
        report = self.report()
        waits = [(row["kind"], row["lot"]) for row in report["slow_waits"]]
        self.assertNotIn(("qa_merge", 91), waits)
        self.assertIn(("criterion", 91), waits)
        row = next(row for row in report["slow_waits"]
                   if (row["kind"], row["lot"]) == ("criterion", 91))
        self.assertEqual(row["who"], "dev-a")
        self.assertIn("critère vérifié", row["gesture"])
        self.assertEqual(report["totals"]["slow_waits"], len(report["slow_waits"]))

    def test_une_note_verifiee_leve_l_attente_du_critere(self):
        report = self.report(verified=True)
        waits = [(row["kind"], row["lot"]) for row in report["slow_waits"]]
        self.assertNotIn(("criterion", 91), waits)
        self.assertIn(("qa_merge", 91), waits)

    def test_deux_lots_seul_le_retenu_est_criterion(self):
        """Le lot retenu n'est pas le dernier lu : les jalons et le journal se
        relisent par lot, pas dans les restes de la boucle précédente."""
        events = [
            {"work_item_id": 91, "id": 1, "state": "qa", "at_ts": T - 5 * H,
             "actor": "ameesh",
             "note": 'review-designation:91:10: {"reviewers": [{"name": "rev"}]}'},
            {"work_item_id": 91, "id": 2, "state": "validated",
             "at_ts": T - 4 * H, "actor": "ameesh",
             "note": "qa → validated — review quorum (#4423)"},
            {"work_item_id": 91, "id": 3, "state": "validated",
             "at_ts": T - 3 * H, "actor": "packet:main",
             "note": "contenu fusionné, fermeture retenue : critère d'acceptation "
                     "non vérifié : deux runs — main (merged abcdef123456)"},
            {"work_item_id": 92, "id": 4, "state": "qa", "at_ts": T - 5 * H,
             "actor": "ameesh",
             "note": 'review-designation:92:20: {"reviewers": [{"name": "rev"}]}'},
            {"work_item_id": 92, "id": 5, "state": "validated",
             "at_ts": T - 4 * H, "actor": "ameesh",
             "note": "qa → validated — review quorum (#4423)"},
        ]
        report = debit.build(
            items=[
                {"id": 91, "title": "retenu", "app": "ameesh",
                 "assignee": "dev-a", "state": "validated"},
                # dernier de `by_id` : ses jalons ne doivent pas servir à 91
                {"id": 92, "title": "ordinaire", "app": "ameesh",
                 "assignee": "dev-b", "state": "validated"}],
            milestones=[
                {"work_item_id": 91, "id": 10, "kind": "frozen",
                 "at_ts": T - 5 * H, "sha": SHA, "actor": "dev-a",
                 "verdict": None, "note": ""},
                {"work_item_id": 91, "id": 11, "kind": "verdict",
                 "at_ts": T - 4 * H, "sha": SHA, "actor": "rev",
                 "verdict": "ok", "note": ""},
                {"work_item_id": 92, "id": 20, "kind": "frozen",
                 "at_ts": T - 5 * H, "sha": "b" * 40, "actor": "dev-b",
                 "verdict": None, "note": ""},
                {"work_item_id": 92, "id": 21, "kind": "verdict",
                 "at_ts": T - 4 * H, "sha": "b" * 40, "actor": "rev",
                 "verdict": "ok", "note": ""}],
            events=events, now=T)
        waits = [(row["kind"], row["lot"]) for row in report["slow_waits"]]
        self.assertIn(("criterion", 91), waits)
        self.assertNotIn(("qa_merge", 91), waits)
        self.assertIn(("qa_merge", 92), waits)
        self.assertNotIn(("criterion", 92), waits)


