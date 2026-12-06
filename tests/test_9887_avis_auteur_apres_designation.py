# SPDX-License-Identifier: AGPL-3.0-only
"""#9887 — l'avis de l'auteur déjà désigné ne rouvre pas un tour vide.

Le gel désigne les relecteurs automatiquement (#1617) : la demande de
désignation est le réveil et porte la tête exacte, la note de gel et les B à
vérifier. L'auteur envoie ensuite son propre avis (« nouvelle tête <sha> »,
« corrigé sur <sha> », « re-frozen at <sha> »…) : arrivé après la livraison de
la demande, il rouvrait un tour sans travail (39 avis, ≥ 48 tours en 24 h).

La règle : un `notify` de l'auteur du contenu gelé à un relecteur désigné dont
le verdict est encore dû sur la dernière tête, qui cite cette tête dans sa
**première ligne** et ne pose pas de question, est déposé en `info` (lu au tour
suivant, sans réveil). `--urgent`, une question, un avis après verdict, une
consigne d'un autre agent et un avis sur une autre tête réveillent comme avant.

La porte de fusion ne change pas : la demande exacte reste déposée sur la tête
gelée et le verdict reste dû (#2442).
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import mail, work
from ameesh.storage.postgres import mailbox as _pg

from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture


class AuthorHeadNoticeTest(_ActivationFixture, PgTestCase):
    """Un lot gelé, la désignation livrée, puis l'avis de l'auteur."""

    def setUp(self):
        super().setUp()
        _mark, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)
        # Le relecteur a déjà été réveillé par la désignation : c'est l'état
        # des 39 cas mesurés (la demande est livrée quand l'avis arrive).
        self.db.execute(
            "UPDATE agent_mailbox SET delivered_at = now()"
            " WHERE work_item_id = %s AND kind = 'request'",
            (str(self.lot),))

    # -- helpers ----------------------------------------------------------
    def _verdict(self, actor, harness, sha, verdict="ok"):
        mark = work.milestone(self.db, self.lot, "verdict", sha=sha,
                              actor=actor, verdict=verdict, repo=self.repo.root,
                              after_commit=[])
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, 't', %s, %s)",
            ("milestone:" + str(int(mark["id"])), sha, actor,
             "s-" + harness, harness, self.lot))

    def _author_note(self, body=None, name="r1", **kwargs):
        return mail.send(
            self.db, "author", name,
            body if body is not None else
            "#%d nouvelle tête %s, branche poussée. Ton B est corrigé."
            % (self.lot, self.frozen),
            kind="notify", work_item_id=str(self.lot), **kwargs)

    def _notifies(self, name="r1"):
        return [m for m in self.mailbox()
                if m["recipient"] == name and m["kind"] == "notify"]

    def _last(self, name="r1"):
        return self._notifies(name)[-1]

    # -- l'avis qui ne fait que doubler la désignation --------------------
    def test_une_annonce_de_la_tete_apres_la_designation_livree_devient_info(self):
        # Forme de l'incident : « nouvelle tête <sha> », sans mot de gel.
        self._author_note("#%d nouvelle tête %s, branche poussée. Votre B "
                          "est corrigé : la configuration est relue."
                          % (self.lot, self.frozen))
        row = self._last()
        self.assertEqual(mail.passive_reason(row), "info")
        self.assertTrue(row["payload"].get("info"))

    def test_la_forme_relecture_nouvelle_tete_gelee_devient_info(self):
        # Autre forme fréquente : « Relecture #lot, nouvelle tête gelée SHA ».
        self._author_note("Relecture #%d, nouvelle tête gelée %s (base %s). "
                          "Ce qui change depuis ton avis : le B est corrigé."
                          % (self.lot, self.frozen, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "info")

    def test_la_forme_anglaise_re_frozen_devient_info(self):
        self._author_note("#%d re-frozen at %s after your B1/B2."
                          % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "info")

    def test_une_annonce_de_gel_garde_la_regle_8118(self):
        # La règle #8118 (ouvrir sur « gel », SHA ailleurs dans le corps)
        # reste reconnue : #9887 élargit, ne rétrécit pas.
        self._author_note("Nouveau gel\n%s, corrigé." % self.frozen)
        self.assertEqual(mail.passive_reason(self._last()), "info")

    def test_je_ne_fusionne_pas_reste_une_annonce(self):
        # « je ne fusionne pas » informe sur l'auteur, ce n'est pas une
        # défense adressée au relecteur.
        self._author_note("#%d nouvelle tête %s ; je ne fusionne pas, le "
                          "pilote s'en charge." % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "info")

    # -- ce qui réveille toujours ----------------------------------------
    def test_une_question_reveille(self):
        # #231383 : une question attend une réponse, même quand elle cite la
        # tête et le gel.
        self._author_note("#%d : sur la tête %s, ton B est-il levé ?"
                          % (self.lot, self.frozen))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_autre_tete_reveille(self):
        other = "b" * 40
        self._author_note("#%d nouvelle tête %s, corrigé" % (self.lot, other))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_tete_citee_apres_la_premiere_ligne_reveille(self):
        # La tête doit être l'objet du message (première ligne), pas une
        # citation au fil d'un long texte.
        self._author_note("Bonjour,\n\nTon B est corrigé sur %s." % self.frozen)
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_un_arret_ou_une_faille_sur_la_tete_reveille(self):
        # B cx2 #51341 : « Sur <sha>, arrête la revue : une faille… » n'est
        # pas une annonce, même avec le SHA en première ligne.
        self._author_note("Sur %s, arrête la revue : une faille vient d'être "
                          "trouvée." % self.frozen[:12])
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_instruction_apres_l_annonce_reveille(self):
        self._author_note("#%d nouvelle tête %s.\nVérifie le B avant de "
                          "fusionner." % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_instruction_sur_la_ligne_de_l_annonce_reveille(self):
        # B cx2 #51341 : l'instruction est sur la première ligne, après le
        # SHA ; l'ancien filtre ne regardait que les lignes suivantes.
        self._author_note("#%d nouvelle tête %s ; vérifie les droits avant "
                          "de rendre ton avis." % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_instruction_au_fil_de_l_annonce_reveille(self):
        # Même hors début de ligne : après une virgule, l'impératif réveille.
        self._author_note("#%d nouvelle tête %s, relis le delta."
                          % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_merci_de_relire_reveille(self):
        # Forme réelle de l'incident (244562) : l'auteur demande la relecture
        # et laisse le reste du message en forme d'annonce.
        self._author_note("#%d nouvelle tête %s. Merci de relire la nouvelle "
                          "tête ; je ne fusionne pas."
                          % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_un_imperatif_inconnu_reveille(self):
        # Le défaut est actif : une phrase qui n'ouvre pas sur une forme
        # déclarative connue réveille, même hors de la liste des verbes.
        self._author_note("#%d nouvelle tête %s. Contrôle les droits."
                          % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_instruction_numerotee_reveille(self):
        # Un numéro de liste ne doit pas servir de préfixe déclaratif à un
        # impératif.
        self._author_note("#%d nouvelle tête %s. 1) contrôle les droits."
                          % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_un_connecteur_suivi_d_une_instruction_reveille(self):
        # B cx2 #51352 : « et consulte » — le connecteur ne blanchit pas le
        # verbe qui suit, hors du vocabulaire fermé du constat.
        self._author_note("#%d nouvelle tête %s et consulte le rapport joint."
                          % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_defense_adressee_apres_l_annonce_reveille(self):
        self._author_note("#%d nouvelle tête %s.\nNe fusionne pas avant mon "
                          "retour." % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_defense_dans_l_annonce_reveille(self):
        self._author_note("#%d nouvelle tête %s — ne fusionne pas encore."
                          % (self.lot, self.frozen[:12]))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_urgent_reste_urgent(self):
        self._author_note(payload={"urgent": True})
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_apres_un_verdict_l_avis_reveille(self):
        # Le siège est fermé sur cette tête : l'avis redevient le dialogue
        # avec l'auteur (B #231383).
        self._verdict("r1", "claude", self.frozen)
        self._author_note()
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_une_consigne_d_un_autre_agent_reveille(self):
        mail.send(self.db, "pilot", "r1",
                  "#%d nouvelle tête %s, priorité avant la coupure"
                  % (self.lot, self.frozen),
                  kind="notify", work_item_id=str(self.lot))
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_un_dialogue_ouvert_par_le_relecteur_reveille(self):
        # B impl-12 #51342 : le relecteur a écrit à l'auteur sur ce lot après
        # la demande ; la réponse de l'auteur, même en forme d'annonce, reste
        # active. Le texte seul ne peut pas distinguer une annonce d'une
        # réponse : l'état le fait.
        mail.send(self.db, "r1", "author",
                  "Branche lot/9887 introuvable sur origin, peux-tu pousser ?",
                  kind="notify", work_item_id=str(self.lot))
        self._author_note("gel %s poussé sur origin, branche lisible."
                          % self.frozen[:12])
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_review_notice_head_se_ferme_apres_un_message_du_relecteur(self):
        box = _pg.Mailbox(self.db)
        self.assertEqual(box.review_notice_head("author", "r1", self.lot),
                         self.frozen)
        mail.send(self.db, "r1", "author", "branche introuvable",
                  kind="notify", work_item_id=str(self.lot))
        self.assertEqual(box.review_notice_head("author", "r1", self.lot), "")

    def test_un_message_du_relecteur_sans_lot_ouvre_aussi_le_dialogue(self):
        # B impl-12 #51353 : `agent-mail send` sans --lot ni #lot laisse
        # work_item_id NULL ; ce courrier fait pourtant partie du dialogue.
        mail.send(self.db, "r1", "author",
                  "Branche lot/9887 introuvable sur origin, peux-tu pousser ?",
                  kind="notify")
        row = self.db.query(
            "SELECT work_item_id FROM agent_mailbox"
            " WHERE sender = 'r1' AND recipient = 'author'"
            " ORDER BY id DESC LIMIT 1")[0]
        self.assertIsNone(row["work_item_id"])
        self._author_note("gel %s poussé sur origin, branche lisible."
                          % self.frozen[:12])
        self.assertEqual(mail.passive_reason(self._last()), "")

    def test_un_message_du_relecteur_sur_un_autre_lot_ne_ferme_pas_le_siege(self):
        other = work.add(self.db, title="Autre lot", app="ameesh",
                         assignee="author")
        mail.send(self.db, "r1", "author", "autre lot",
                  kind="notify", work_item_id=str(other["id"]))
        self._author_note()
        self.assertEqual(mail.passive_reason(self._last()), "info")

    def test_un_humain_ou_le_systeme_reveille(self):
        for sender in ("human:alice", "ameesh"):
            mail.send(self.db, sender, "r1",
                      "#%d nouvelle tête %s" % (self.lot, self.frozen),
                      kind="notify", work_item_id=str(self.lot))
        self.assertEqual([mail.passive_reason(m) for m in self._notifies()],
                         ["", ""])

    def test_un_verdict_entre_la_lecture_et_le_depot_garde_le_reveil(self):
        # Le dépôt relit le siège sous le verrou : le verdict gagne entre la
        # lecture de l'appelant et le dépôt, l'avis reste actif.
        real = _pg.Mailbox.review_notice_head
        calls = []

        def verdict_between(box, sender, recipient, lot):
            head = real(box, sender, recipient, lot)
            calls.append(head)
            if len(calls) == 1:
                self._verdict("r1", "claude", self.frozen)
            return head

        with mock.patch.object(_pg.Mailbox, "review_notice_head",
                               verdict_between):
            self._author_note()
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(mail.passive_reason(self._last()), "")


class DialogueBeforeDesignationTest(_ActivationFixture, PgTestCase):
    """Un message du relecteur antérieur à la demande n'ouvre pas le dialogue."""

    def test_un_message_anterieur_a_la_demande_ne_ferme_pas_le_siege(self):
        # B impl-12 #51342 : seul un message POSTÉRIEUR à la demande de
        # relecture de cette tête compte. Un échange du tour précédent ne doit
        # pas rendre actif l'avis qui suit le gel.
        mail.send(self.db, "r1", "author", "question avant le gel",
                  kind="notify", work_item_id=str(self.lot))
        _mark, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)
        self.db.execute(
            "UPDATE agent_mailbox SET delivered_at = now()"
            " WHERE work_item_id = %s AND kind = 'request'",
            (str(self.lot),))
        mail.send(self.db, "author", "r1",
                  "#%d nouvelle tête %s, branche poussée."
                  % (self.lot, self.frozen),
                  kind="notify", work_item_id=str(self.lot))
        rows = [m for m in self.mailbox()
                if m["recipient"] == "r1" and m["kind"] == "notify"]
        self.assertEqual(mail.passive_reason(rows[-1]), "info")


if __name__ == "__main__":
    unittest.main()
