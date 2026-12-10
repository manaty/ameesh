# SPDX-License-Identifier: AGPL-3.0-only
"""#10068 : borner les destinataires e-mail d'une approbation permanente.

La cible d'un envoi est `email:<to+cc, minuscules, dédoublonnés, triés,
séparés par des virgules>` (#9680). Un motif `targets` ne sait pas dire
« chaque adresse est dans ces domaines » : `email:*@exemple.com` couvre aussi
`email:client@autre.example,will@exemple.com`. Un grant peut désormais porter
`recipient_domains` : chaque adresse to et cc doit avoir, après son dernier
`@`, un domaine exact de la liste. La décision est prise dans
`ameesh_standing_covers`, sous le verrou de `ameesh_standing_reserve` ; une
cible non e-mail ou malformée n'est jamais couverte, et le grant est refusé à
l'enregistrement si ses motifs `targets` ne sont pas tous `email:`.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from ameesh import actions, actions_cli, jcs, receipts
from ameesh import db as db_mod

from .test_actions import (AGENT, ALICE, POLICY, STANDING_LIMITS,
                           ActionsBase)
from .test_receipts import standing
from .webauthn_soft import make_request

#: le connecteur et l'opération des grants de ces tests (le bac à sable
#: `shell-noop` ne fait aucun geste réel)
CONNECTOR = "shell-noop"
OPERATION = "refund"
CLASS = "costly"
CURRENCY = "EUR"
TARGETS = ["acme.example", "partner.example", "internal.example"]


class RecipientDomainsTest(ActionsBase):
    def register(self, **overrides) -> int:
        """Enregistre un grant signé ; rend son id."""
        value = standing(**overrides)
        receipt = self.alice.receipt(make_request(ALICE, standing=value))
        verdict, grant = receipts.register_standing(
            self.db, receipt, POLICY, registered_by="porte", limits=STANDING_LIMITS)
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertIsNotNone(grant)
        return int(grant)

    def propose_email(self, target: str, **kwargs) -> dict:
        kwargs.setdefault("project", "demo")
        kwargs.setdefault("args", {"subject": "bonjour", "n": 1})
        return actions.propose(
            self.db, self.noop, operation=OPERATION, proposed_by=AGENT,
            target=target, amount=30, currency=CURRENCY, **kwargs)

    def bound(self, action: dict) -> dict:
        return actions.approve(self.db, action["action_id"], None, standing=True, by="porte")

    def refused_no_cover(self, action: dict) -> None:
        with self.assertRaises(actions.ActionError) as ctx:
            self.bound(action)
        self.assertEqual(ctx.exception.code, actions.NO_COVER)

    def reserve_direct(self, grant: int, action: dict, amount: int = 30):
        """La réservation SQL, sans passer par le pré-filtre de lecture :
        c'est le chemin qui recontrôle la couverture SOUS le verrou."""
        return receipts.standing_reserve(
            self.db, grant, action["action_id"], amount, connector=CONNECTOR,
            operation=OPERATION, action_class=CLASS, currency=CURRENCY)

    def count_grants(self) -> int:
        return int(self.db.query("SELECT count(*) AS n FROM standing_approvals")[0]["n"])

    # -- couverture --------------------------------------------------------
    def test_une_adresse_hors_des_domaines_n_est_pas_couverte(self) -> None:
        # (1) le cas du constat : `%`/`*` couvrirait aussi le client externe
        grant = self.register(recipient_domains=["acme.example"])
        action = self.propose_email(
            "email:client@example.com,will@acme.example")
        self.refused_no_cover(action)
        # et la porte SQL, sous le verrou, refuse aussi : le pré-filtre seul
        # ne décide pas
        self.assertIsNone(self.reserve_direct(grant, action))

    def test_toutes_les_adresses_dans_les_domaines_declares(self) -> None:
        # (2) deux domaines différents, toutes les adresses couvertes
        grant = self.register(recipient_domains=TARGETS)
        action = self.propose_email(
            "email:a@acme.example,b@partner.example")
        bound = self.bound(action)
        self.assertEqual((bound["state"], bound["auth_kind"], bound["auth_grant_id"]),
                         ("approved", "standing", grant))
        reserved = self.reserve_direct(grant, action)
        self.assertIsNotNone(reserved)
        self.assertEqual(int(reserved["standing_id"]), grant)

    def test_une_adresse_hors_liste_non_couverte(self) -> None:
        # (3) des domaines déclarés, une adresse hors liste
        grant = self.register(recipient_domains=TARGETS)
        action = self.propose_email(
            "email:a@acme.example,c@outside.example")
        self.refused_no_cover(action)
        self.assertIsNone(self.reserve_direct(grant, action))

    def test_casse_sous_domaine_et_suffixe(self) -> None:
        # (4a) le domaine se compare sans tenir compte de la casse
        self.register(recipient_domains=["acme.example"])
        self.assertEqual(
            self.bound(self.propose_email("email:Alice@ACME.EXAMPLE"))["state"],
            "approved")
        # (4b) un sous-domaine n'est pas le domaine
        self.refused_no_cover(
            self.propose_email("email:a@sub.acme.example"))
        # (4c) un suffixe ne passe pas non plus
        self.refused_no_cover(
            self.propose_email("email:a@acme.example.evil.com"))

    def test_cible_malformee_non_couverte(self) -> None:
        # (5) toute cible que la contrainte ne sait pas lire échoue fermée
        grant = self.register(recipient_domains=["acme.example"])
        for target in (
                "email:",                                  # aucun destinataire
                "email:a@acme.example,",               # élément vide
                "email:,a@acme.example",               # élément vide
                "email:not-an-email",                       # pas de @
                "email:@acme.example",                 # partie locale vide
                "email:a@@acme.example",               # deux @
                "email:a@",                                 # domaine vide
                "email:a@acme.example, b@acme.example",  # espace
        ):
            with self.subTest(target=target):
                action = self.propose_email(target)
                self.refused_no_cover(action)
                self.assertIsNone(self.reserve_direct(grant, action))

    def test_grant_sans_contrainte_inchange(self) -> None:
        # (6) liste vide ou absente = comportement d'avant : aucune borne
        grant = self.register()
        row = receipts.get_standing(self.db, grant)
        self.assertEqual(row["recipient_domains"], [])
        self.assertEqual(
            self.bound(self.propose_email(
                "email:client@example.com,will@anywhere.example"))["state"],
            "approved")
        # et le grant reste lisible par la liste, sans contrainte affichée
        self.assertEqual(receipts.list_standing(self.db)[0]["recipient_domains"], [])

    def test_contrainte_ne_couvre_jamais_une_cible_non_email(self) -> None:
        # (7 bis) la contrainte sur une cible non e-mail ne retombe pas sur
        # `targets` : elle ne couvre jamais
        grant = self.register(recipient_domains=["acme.example"])
        action = self.propose_email("canal:equipe")
        self.refused_no_cover(action)
        self.assertIsNone(self.reserve_direct(grant, action))

    def test_action_absente_non_couverte(self) -> None:
        # une action inconnue de `actions` n'a pas de cible à comparer : un
        # grant borné ne la couvre pas, même sans cible déclarée
        grant = self.register(recipient_domains=["acme.example"])
        self.assertIsNone(receipts.standing_reserve(
            self.db, grant, actions.new_action_id(), 30, connector=CONNECTOR,
            operation=OPERATION, action_class=CLASS, currency=CURRENCY))

    def test_domaines_normalises_en_minuscules(self) -> None:
        grant = self.register(recipient_domains=["ACME.EXAMPLE"])
        row = receipts.get_standing(self.db, grant)
        self.assertEqual(row["recipient_domains"], ["acme.example"])
        self.assertEqual(
            self.bound(self.propose_email("email:a@acme.example"))["state"],
            "approved")

    # -- enregistrement ----------------------------------------------------
    def refused_standing(self, **overrides) -> tuple:
        value = standing(**overrides)
        receipt = self.alice.receipt(make_request(ALICE, standing=value))
        verdict, grant = receipts.register_standing(
            self.db, receipt, POLICY, registered_by="porte", limits=STANDING_LIMITS)
        self.assertFalse(verdict.ok, verdict.reason)
        self.assertIsNone(grant)
        return verdict

    def test_enregistrement_refuse_contrainte_malformee(self) -> None:
        # (7) forme refusée à l'enregistrement, nonce non consommé, aucun grant
        for domains in (
                [""],
                ["*.acme.example"],
                ["@acme.example"],
                ["a,b.com"],
                ["contoso example.com"],
                ["acme.example", "ACME.example"],  # doublon par casse
                [1],
        ):
            with self.subTest(domains=domains):
                verdict = self.refused_standing(recipient_domains=domains)
                self.assertEqual(verdict.code, receipts.FORMAT)
                self.assertIn("recipient_domains", verdict.reason)
                self.assertEqual(self.count_grants(), 0)
        self.assertEqual(
            self.db.query("SELECT count(*) AS n FROM mesh_consumed_nonces")[0]["n"], 0)

    def test_enregistrement_refuse_cible_non_email(self) -> None:
        # (7) une contrainte de destinataires ne se replie pas sur un motif
        # de cible non e-mail
        verdict = self.refused_standing(
            recipient_domains=["acme.example"], targets=["repo:o/r"])
        self.assertEqual(verdict.code, receipts.FORMAT)
        self.assertIn("email:", verdict.reason)
        self.assertEqual(self.count_grants(), 0)

    def test_enregistrement_accepte_une_cible_email(self) -> None:
        grant = self.register(recipient_domains=["acme.example"],
                              targets=["email:*"])
        row = receipts.get_standing(self.db, grant)
        self.assertEqual(row["targets"], ["email:*"])
        self.assertEqual(row["recipient_domains"], ["acme.example"])

    # -- compatibilité N-1 -------------------------------------------------
    def test_ancienne_signature_sans_colonne_reste_sans_borne(self) -> None:
        """L'écrivain N-1 (signature à 26 arguments, sans la colonne) écrit
        un grant qui ne borne aucun destinataire : le défaut `[]` garde le
        comportement d'avant, jamais un élargissement muet."""
        value = standing()
        receipt = self.alice.receipt(make_request(ALICE, standing=value))
        verdict = receipts.verify_receipt(self.db, receipt, POLICY, kind="standing")
        self.assertTrue(verdict.ok, verdict.reason)
        parsed = receipts.parse_receipt(receipt)
        request = parsed.request
        rows = self.db.query(
            "SELECT ameesh_standing_register_spend(%s::text, %s::text, %s::text, "
            "%s::bigint, %s::text, %s::text, %s::jsonb, %s::text, %s::bigint, "
            "%s::text, %s::bigint, %s::bigint, %s::bigint, %s::integer, %s::text, "
            "%s::text, %s::text, %s::boolean, %s::jsonb, %s::text, %s::text, "
            "%s::bigint, %s::bigint, %s::jsonb, %s::jsonb, %s::integer) AS id",
            (ALICE, request["nonce"], verdict.challenge, verdict.authenticator_id,
             jcs.dumps(parsed.document), value["connector"],
             jcs.dumps(value["operations"]), value["class"], value["max_amount"],
             value["currency"], request["exp"], request["iat"], value["until"], 120,
             "ancien-ecrivain", "any", "", False, "[]", "", "", 0, 0, "[]", "[]", 24))
        grant = int(rows[0]["id"])
        self.assertEqual(receipts.get_standing(self.db, grant)["recipient_domains"], [])
        action = self.propose_email("email:client@example.com,will@anywhere.example")
        self.assertIsNotNone(self.reserve_direct(grant, action))

    # -- validation SQL de l'enregistrement --------------------------------
    def test_sql_refuse_contrainte_malformee_et_cible_non_email(self) -> None:
        """La validation Python est la première ; la fonction SQL refuse
        aussi un domaine malformé ou un motif `targets` non e-mail, avant de
        consommer le nonce — un écrivain direct ne contourne pas la règle."""
        value = standing()
        receipt = self.alice.receipt(make_request(ALICE, standing=value))
        verdict = receipts.verify_receipt(self.db, receipt, POLICY, kind="standing")
        self.assertTrue(verdict.ok, verdict.reason)
        parsed = receipts.parse_receipt(receipt)
        request = parsed.request
        sql = (
            "SELECT ameesh_standing_register_spend(%s::text, %s::text, %s::text, "
            "%s::bigint, %s::text, %s::text, %s::jsonb, %s::text, %s::bigint, "
            "%s::text, %s::bigint, %s::bigint, %s::bigint, %s::integer, %s::text, "
            "%s::text, %s::text, %s::boolean, %s::jsonb, %s::text, %s::text, "
            "%s::bigint, %s::bigint, %s::jsonb, %s::jsonb, %s::integer, %s::jsonb) AS id")
        base = (ALICE, request["nonce"], verdict.challenge, verdict.authenticator_id,
                jcs.dumps(parsed.document), value["connector"],
                jcs.dumps(value["operations"]), value["class"], value["max_amount"],
                value["currency"], request["exp"], request["iat"], value["until"], 120,
                "sql-direct", "any", "", False)
        for targets, domains, code in (
                ("[]", '["*.acme.example"]', "invalid"),
                ('["repo:o/r"]', '["acme.example"]', "scope")):
            with self.subTest(targets=targets, domains=domains):
                with self.assertRaises(db_mod.DbError) as caught:
                    self.db.query(sql, base + (targets, "", "", 0, 0, "[]", "[]", 24,
                                               domains))
                self.assertIn("ameesh_standing_recipients [%s]" % code,
                              str(caught.exception))
        self.assertEqual(self.count_grants(), 0)


class RollbackRecipientDomainsTest(ActionsBase):
    """B de relecture : le retour arrière ne rouvre jamais un grant borné.

    `0657_restore.sql` perd la colonne `recipient_domains` ; un grant qui
    portait la borne couvrirait alors n'importe quel destinataire. Le script
    le révoque donc AVANT le drop. Le test applique le script sur un schéma
    migré (classe à part : le schéma de la classe est bien rétabli en N-1) et
    vérifie qu'il ne couvre plus rien, alors qu'un grant sans borne garde sa
    couverture.
    """

    def register(self, **overrides) -> int:
        value = standing(**overrides)
        receipt = self.alice.receipt(make_request(ALICE, standing=value))
        verdict, grant = receipts.register_standing(
            self.db, receipt, POLICY, registered_by="porte", limits=STANDING_LIMITS)
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertIsNotNone(grant)
        return int(grant)

    def propose_email(self, target: str) -> dict:
        return actions.propose(
            self.db, self.noop, operation=OPERATION, proposed_by=AGENT,
            target=target, amount=30, currency=CURRENCY, project="demo",
            args={"subject": "bonjour", "n": 1})

    def covers(self, grant: int, action: dict) -> bool:
        rows = self.db.query(
            "SELECT ameesh_standing_covers(%s, %s) AS ok",
            (grant, action["action_id"]))
        return bool(rows[0]["ok"])

    def test_le_retour_arriere_revoque_le_grant_borne(self) -> None:
        bounded = self.register(recipient_domains=["acme.example"],
                                targets=["email:*"])
        unbounded = self.register(targets=["email:*"])
        action = self.propose_email("email:will@acme.example")
        self.assertTrue(self.covers(bounded, action))
        self.assertTrue(self.covers(unbounded, action))

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        restore = os.path.join(
            root, "src/ameesh/migrations/rollback/0657_restore.sql")
        with open(restore, encoding="utf-8") as fh:
            self.db.script(fh.read())

        rows = self.db.query(
            "SELECT id, revoked_at, revoked_by FROM standing_approvals")
        states = {int(row["id"]): row for row in rows}
        self.assertIsNotNone(states[bounded]["revoked_at"])
        self.assertEqual(states[bounded]["revoked_by"], "rollback-0657")
        self.assertIsNone(states[unbounded]["revoked_at"])
        self.assertFalse(self.covers(bounded, action))
        self.assertTrue(self.covers(unbounded, action))
        self.assertEqual(
            self.db.query(
                "SELECT count(*) AS n FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = 'standing_approvals' "
                "AND column_name = 'recipient_domains'", (self.schema,))[0]["n"], 0)


class RecipientDomainsCliTest(unittest.TestCase):
    def test_cli_compose_la_contrainte(self):
        directory = tempfile.mkdtemp(prefix="ameesh-10068-")
        out = os.path.join(directory, "grant.json")
        parser = actions_cli.build_parser()
        args = parser.parse_args([
            "action", "standing", "request", "--approver", ALICE,
            "--connector", CONNECTOR, "--operation", OPERATION,
            "--class", "costly", "--until", "2030-01-01",
            "--target", "email:*",
            "--recipient-domain", "ACME.example",
            "--recipient-domain", "partner.example",
            "--requested-by", "agent:bureau", "--out", out])
        self.assertEqual(args.recipient_domain, ["ACME.example", "partner.example"])
        self.assertEqual(args.func(None, args), 0)
        with open(out, encoding="utf-8") as fh:
            request = json.load(fh)
        self.assertEqual(receipts.check_request(request), "standing")
        self.assertEqual(request["standing"]["recipient_domains"],
                         ["acme.example", "partner.example"])

    def test_cli_refuse_un_domaine_malforme(self):
        parser = actions_cli.build_parser()
        args = parser.parse_args([
            "action", "standing", "request", "--approver", ALICE,
            "--connector", CONNECTOR, "--operation", OPERATION,
            "--class", "costly", "--until", "2030-01-01",
            "--recipient-domain", "*.acme.example",
            "--requested-by", "agent:bureau"])
        self.assertEqual(args.func(None, args), 1)


if __name__ == "__main__":
    unittest.main()
