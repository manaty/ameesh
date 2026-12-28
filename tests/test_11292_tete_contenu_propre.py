# SPDX-License-Identifier: AGPL-3.0-only
"""#11292 (récidive de #11271) : une tête de paquet portée par un contenu
propre hors composition (fusion adaptée du pilote, #10517) n'est ni recomposée
ni republiée par le tic horaire : elle est laissée au pilote, une fois par
tête, sans paquet-auto relancé ni lot d'empreinte §16.

Cas h-20261228-06 : la fusion 9c99fa6989b7 (adaptation d'un test par
mesh-design) diffère de la fusion propre de ses parents ; le tic avait déjà
consigné les tentatives n=1 (rc 3) et n=2 (rc 2, refus #10517).
"""
from __future__ import annotations

from unittest import mock

from tests.test_3845_paquet_horaire import (
    HEAD, HEAD2, MANIFEST, NOW, Base, carrier, ph)

BASE = "c" * 40
COMMIT = "9c99fa6989b7" + "1" * 28
MERGE = "d" * 40
TARGET_PARENT = "e" * 40


def manifest_with_base(base=BASE):
    return "Base : main `%s`\n\n%s" % (base, MANIFEST)


class TeteContenuPropreTest(Base):
    def setUp(self):
        super().setUp()
        self.manifest = manifest_with_base()

    def failed_attempts(self):
        return [
            "paquet-horaire: tentative composition n=1 base=%s par=ameesh-agents-2:123"
            % HEAD,
            "paquet-horaire: échec composition n=1 base=%s rc=3" % HEAD,
            "paquet-horaire: tentative recomposition n=2 base=%s par=ameesh-agents-2:456 "
            "run=contracts-proof sans=" % HEAD,
            "paquet-horaire: échec recomposition n=2 base=%s rc=2" % HEAD,
        ]

    def test_tete_manuelle_laissee_au_pilote_sans_paquet_auto(self):
        """Témoin #11292 : une tête à contenu propre est laissée au pilote au
        lieu de relancer une tentative (ni paquet-auto, ni ci-full, ni rc 1)."""
        row = carrier(notes=self.failed_attempts())
        self.shell.items[row["id"]] = row
        with mock.patch.object(
                ph.auto, "forward_commits",
                return_value=[(COMMIT, "composition : #11283 f88955833234")]):
            got = ph.follow(self.ctx, row)
            self.assertIn("contenu propre", got)
            self.assertIn("laissée au pilote", got)
            self.assertIn(HEAD[:12], got)
            self.assertFalse([c for c in self.shell.calls
                              if "paquet-auto.py" in " ".join(c)])
            self.assertFalse([c for c in self.shell.calls
                              if c[1:3] == ["ci", "run"]])
            mails = [c for c in self.shell.calls if c[0] == "agent-mail"]
            self.assertEqual(1, len(mails))
            self.assertIn("contenu propre", self.shell.mails[0][1])
            notes = [c for c in self.shell.calls if c[1:3] == ["work", "note"]]
            self.assertTrue(any(note[4].startswith(
                ph.MARK + "contenu propre au pilote " + HEAD) for note in notes))
            # tic suivant : ni nouvelle note ni nouveau courrier, rien de relancé
            self.shell.calls.clear()
            again = ph.follow(self.ctx, row)
            self.assertIn("contenu propre", again)
            self.assertFalse([c for c in self.shell.calls
                              if "paquet-auto.py" in " ".join(c)])
            self.assertEqual(1, len(self.shell.mails))
            self.assertFalse([c for c in self.shell.calls
                              if c[1:3] == ["work", "note"]])

    def test_courrier_non_livre_garde_posee_notification_reessayee(self):
        """B #59170 : la garde durable est posée même si le courrier échoue ;
        l'accusé de notification n'est posé qu'après livraison, et le tic
        suivant réessaie le courrier."""
        row = carrier(notes=self.failed_attempts())
        self.shell.items[row["id"]] = row
        with mock.patch.object(
                ph.auto, "forward_commits",
                return_value=[(COMMIT, "composition : #11283 f88955833234")]), \
                mock.patch.object(self.ctx, "mail", return_value=False) as mail:
            got = ph.follow(self.ctx, row)
            self.assertIn("contenu propre", got)
            notes = [c[4] for c in self.shell.calls
                     if c[1:3] == ["work", "note"]]
            self.assertTrue(any(note.startswith(ph.MARK_MANUAL + HEAD)
                                for note in notes))
            self.assertFalse(any(note.startswith(ph.MARK_NOTIFIED + HEAD)
                                 for note in notes))
            ph.follow(self.ctx, row)
            self.assertEqual(2, mail.call_count)
        with mock.patch.object(
                ph.auto, "forward_commits",
                return_value=[(COMMIT, "composition : #11283 f88955833234")]), \
                mock.patch.object(self.ctx, "mail", return_value=True) as mail:
            again = ph.follow(self.ctx, row)
            self.assertIn("contenu propre", again)
            self.assertEqual(1, mail.call_count)
            notes = [c[4] for c in self.shell.calls
                     if c[1:3] == ["work", "note"]]
            self.assertTrue(any(note.startswith(ph.MARK_NOTIFIED + HEAD)
                                for note in notes))
        with mock.patch.object(
                ph.auto, "forward_commits",
                return_value=[(COMMIT, "composition : #11283 f88955833234")]), \
                mock.patch.object(self.ctx, "mail", return_value=True) as mail:
            ph.follow(self.ctx, row)
            self.assertEqual(0, mail.call_count)

    def test_mise_a_jour_propre_de_la_cible_reste_publiee(self):
        """Une fusion propre de la cible sur la branche n'est pas un contenu
        propre : le tic publie la tête comme avant."""
        row = carrier()
        self.shell.items[row["id"]] = row

        def git(*args, timeout=0):
            if args[:1] == ("rev-list",) and "--parents" in args:
                return ph.Result(0, "%s %s %s\n" % (MERGE, HEAD, TARGET_PARENT))
            if args[:1] == ("merge-base",) and "--is-ancestor" in args:
                return ph.Result(0 if args[2] == TARGET_PARENT else 1)
            return ph.Result(0)

        with mock.patch.object(
                ph.auto, "forward_commits",
                return_value=[(MERGE, "Merge origin/main")]), \
                mock.patch.object(ph.auto, "_merge_has_own_content",
                                  return_value=False), \
                mock.patch.object(ph, "refreshed_members", return_value={}), \
                mock.patch.object(ph, "publish", return_value="#4000 : publiée") as pub, \
                mock.patch.object(self.ctx, "git", side_effect=git):
            got = ph.follow(self.ctx, row)
        self.assertEqual("#4000 : publiée", got)
        pub.assert_called_once()

    def test_fusion_a_contenu_propre_laissee_au_pilote(self):
        """Même si son second parent est dans la cible, une fusion dont
        l'arbre diffère de la fusion propre de ses parents est un contenu
        propre : laissée au pilote."""
        row = carrier(notes=self.failed_attempts())
        self.shell.items[row["id"]] = row

        def git(*args, timeout=0):
            if args[:1] == ("rev-list",) and "--parents" in args:
                return ph.Result(0, "%s %s %s\n" % (COMMIT, HEAD, TARGET_PARENT))
            if args[:1] == ("merge-base",) and "--is-ancestor" in args:
                return ph.Result(0 if args[2] == TARGET_PARENT else 1)
            return ph.Result(0)

        with mock.patch.object(
                ph.auto, "forward_commits",
                return_value=[(COMMIT, "composition : #11283 f88955833234")]), \
                mock.patch.object(ph.auto, "_merge_has_own_content",
                                  return_value=True), \
                mock.patch.object(self.ctx, "git", side_effect=git):
            got = ph.follow(self.ctx, row)
        self.assertIn("contenu propre", got)
        self.assertIn("laissée au pilote", got)
        self.assertFalse([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)])

    def test_apres_composition_rc_contenu_propre_sans_echec(self):
        """Le refus #10517 (commit hors composition) n'est pas une panne du
        composeur : ni HoraireError, ni empreinte §16 ; la tête est laissée au
        pilote."""
        row = carrier()
        self.shell.items[row["id"]] = row
        rc = getattr(ph.auto, "FORWARD_COMMITS_RC", 9)
        text = ("paquet-auto : integration/paquet-h-20261228-06 porte 1 commit(s) "
                "hors des unités composées : 9c99fa6989b7 « composition : #11283 "
                "f88955833234 » ; une recomposition les perdrait (#10517).")
        with mock.patch.object(
                ph.auto, "forward_commits",
                return_value=[(COMMIT, "composition : #11283 f88955833234")]):
            got = ph.after_compose(
                self.ctx, row["id"], "h-20261228-06",
                ph.Result(rc, "", text),
                ph.Attempt(ph.RECOMPOSITION, 2, HEAD, run_id=ph.TARGET_RUN))
        self.assertIn("contenu propre", got)
        self.assertIn("laissée au pilote", got)
        self.assertFalse([c for c in self.shell.calls
                          if c[:3] == ["ameesh", "work", "fingerprint"]])
        mails = [c for c in self.shell.calls if c[0] == "agent-mail"]
        self.assertEqual(1, len(mails))
        self.assertIn("contenu propre", self.shell.mails[0][1])
        notes = [c for c in self.shell.calls if c[1:3] == ["work", "note"]]
        self.assertTrue(any(note[4].startswith(
            ph.MARK + "contenu propre au pilote " + HEAD) for note in notes))

    def test_apres_composition_show_illisible_garde_durable(self):
        """B #59162 : même si `show` échoue, la garde liée à la tête refusée
        est écrite et le tic suivant ne relance pas la tentative."""
        rc = getattr(ph.auto, "FORWARD_COMMITS_RC", 9)
        text = ("paquet-auto : integration/paquet-h-20261228-06 porte 1 commit(s) "
                "hors des unités composées : 9c99fa6989b7 « composition » (#10517).")
        got = ph.after_compose(
            self.ctx, 4000, "h-20261228-06", ph.Result(rc, "", text),
            ph.Attempt(ph.RECOMPOSITION, 2, HEAD, run_id=ph.TARGET_RUN))
        self.assertIn("contenu propre", got)
        notes = [c[4] for c in self.shell.calls if c[1:3] == ["work", "note"]]
        guard = [note for note in notes if note.startswith(ph.MARK_MANUAL + HEAD)]
        self.assertEqual(1, len(guard))
        self.assertTrue(any(note.startswith(ph.MARK_NOTIFIED + HEAD)
                            for note in notes))
        self.assertEqual(1, len(self.shell.mails))
        row = carrier(notes=notes)
        self.shell.items[row["id"]] = row
        self.shell.calls.clear()
        again = ph.follow(self.ctx, row)
        self.assertIn("contenu propre", again)
        self.assertIn("laissée au pilote", again)
        self.assertFalse([c for c in self.shell.calls
                          if "paquet-auto.py" in " ".join(c)])
        self.assertFalse([c for c in self.shell.calls
                          if c[1:3] == ["ci", "run"]])
        self.assertEqual(1, len(self.shell.mails))

    def test_apres_composition_manifeste_illisible_garde_durable(self):
        """B #59162 : un manifeste illisible ne laisse pas MARK_FAILED seule ;
        la garde durable empêche pending/resume de relancer au tic suivant."""
        row = carrier()
        self.shell.items[row["id"]] = row
        rc = getattr(ph.auto, "FORWARD_COMMITS_RC", 9)
        text = ("paquet-auto : integration/paquet-h-20261228-06 porte 1 commit(s) "
                "hors des unités composées : 9c99fa6989b7 « composition » (#10517).")
        with mock.patch.object(
                ph, "manifest_at",
                side_effect=ph.HoraireError("composition illisible")):
            got = ph.after_compose(
                self.ctx, row["id"], "h-20261228-06", ph.Result(rc, "", text),
                ph.Attempt(ph.RECOMPOSITION, 2, HEAD, run_id=ph.TARGET_RUN))
            self.assertIn("contenu propre", got)
            notes = [c for c in self.shell.calls if c[1:3] == ["work", "note"]]
            guard = [note[4] for note in notes
                     if note[4].startswith(ph.MARK_MANUAL + HEAD)]
            self.assertEqual(1, len(guard))
            self.assertEqual(1, len(self.shell.mails))
            self.shell.calls.clear()
            again = ph.follow(self.ctx, row)
            self.assertIn("contenu propre", again)
            self.assertIn("laissée au pilote", again)
            self.assertFalse([c for c in self.shell.calls
                              if "paquet-auto.py" in " ".join(c)])
            self.assertEqual(1, len(self.shell.mails))

    def test_apres_composition_courrier_en_echec_puis_livre_retente(self):
        """B #59170 : sans manifeste lisible, si le courrier échoue la garde
        durable est posée mais pas l'accusé ; les tics suivants réessaient le
        courrier jusqu'à livraison, puis arrêtent."""
        row = carrier()
        self.shell.items[row["id"]] = row
        rc = getattr(ph.auto, "FORWARD_COMMITS_RC", 9)
        text = ("paquet-auto : integration/paquet-h-20261027-04 porte 1 commit(s) "
                "hors des unités composées : 9c99fa6989b7 « composition » (#10517).")
        with mock.patch.object(
                ph, "manifest_at",
                side_effect=ph.HoraireError("composition illisible")):
            with mock.patch.object(self.ctx, "mail", return_value=False) as mail:
                got = ph.after_compose(
                    self.ctx, row["id"], "h-20261027-04",
                    ph.Result(rc, "", text),
                    ph.Attempt(ph.RECOMPOSITION, 2, HEAD, run_id=ph.TARGET_RUN))
                self.assertIn("laissé au pilote", got)
                notes = [c[4] for c in self.shell.calls
                         if c[1:3] == ["work", "note"]]
                self.assertTrue(any(note.startswith(ph.MARK_MANUAL + HEAD)
                                    for note in notes))
                self.assertFalse(any(note.startswith(ph.MARK_NOTIFIED + HEAD)
                                     for note in notes))
                self.assertEqual(1, mail.call_count)
                self.shell.calls.clear()
                again = ph.follow(self.ctx, row)
                self.assertIn("laissée au pilote", again)
                self.assertEqual(2, mail.call_count)
                self.assertFalse([c for c in self.shell.calls
                                  if "paquet-auto.py" in " ".join(c)])
                self.assertFalse([c for c in self.shell.calls
                                  if c[1:3] == ["work", "note"]
                                  and c[4].startswith(ph.MARK_NOTIFIED)])
            with mock.patch.object(self.ctx, "mail", return_value=True) as mail:
                self.shell.calls.clear()
                again = ph.follow(self.ctx, row)
                self.assertIn("laissée au pilote", again)
                self.assertEqual(1, mail.call_count)
                notes = [c[4] for c in self.shell.calls
                         if c[1:3] == ["work", "note"]]
                self.assertTrue(any(note.startswith(ph.MARK_NOTIFIED + HEAD)
                                    for note in notes))
        with mock.patch.object(self.ctx, "mail", return_value=True) as mail:
            ph.follow(self.ctx, row)
            self.assertEqual(0, mail.call_count)

    def test_apres_composition_branche_distante_avancee_garde_tete_refusee(self):
        """B #59162 : la garde est liée à la tête distante effectivement
        refusée (au-delà de this.base), et follow la reconnaît même quand le
        gel du lot pointe encore sur l'ancienne tête."""
        row = carrier()
        self.shell.items[row["id"]] = row
        rc = getattr(ph.auto, "FORWARD_COMMITS_RC", 9)
        text = ("paquet-auto : integration/paquet-h-20261027-04 porte 1 commit(s) "
                "hors des unités composées : 9c99fa6989b7 « composition » (#10517).")
        with mock.patch.object(ph, "remote_branch_head", return_value=HEAD2), \
                mock.patch.object(
                    ph.auto, "forward_commits",
                    return_value=[(COMMIT, "composition : #11283 f88955833234")]):
            got = ph.after_compose(
                self.ctx, row["id"], "h-20261027-04",
                ph.Result(rc, "", text),
                ph.Attempt(ph.RECOMPOSITION, 2, HEAD, run_id=ph.TARGET_RUN))
            self.assertIn("contenu propre", got)
            notes = [c for c in self.shell.calls if c[1:3] == ["work", "note"]]
            self.assertTrue(any(note[4].startswith(ph.MARK_MANUAL + HEAD2)
                                for note in notes))
            self.assertFalse(any(note[4].startswith(ph.MARK_MANUAL + HEAD)
                                 for note in notes))
            self.shell.calls.clear()
            again = ph.follow(self.ctx, row)
            self.assertIn("contenu propre", again)
            self.assertIn(HEAD2[:12], again)
            self.assertFalse([c for c in self.shell.calls
                              if "paquet-auto.py" in " ".join(c)])
            self.assertEqual(1, len(self.shell.mails))

    def test_paquet_auto_rend_le_code_dedie(self):
        dedicated = getattr(ph.auto, "FORWARD_COMMITS_RC", None)
        self.assertIsNotNone(dedicated)
        error = getattr(ph.auto, "ForwardCommits", None)
        self.assertIsNotNone(error)
        with mock.patch.object(ph.auto, "compose_packet",
                               side_effect=error("hors composition")):
            code = ph.auto.main(["--name", "banc", "--carrier", "1"])
        self.assertEqual(code, dedicated)
        for other in (0, 1, 2, ph.auto.IN_PROGRESS_RC, ph.auto.PAUSED_RC,
                      ph.auto.COMPOSITION_RED_RC, ph.auto.TARGET_MOVED_RC,
                      ph.auto.CARRIER_CLOSED_RC, ph.auto.PUBLISH_REFUSED,
                      ph.auto.BRANCH_MOVED_RC):
            self.assertNotEqual(dedicated, other)


if __name__ == "__main__":
    import unittest
    unittest.main()
