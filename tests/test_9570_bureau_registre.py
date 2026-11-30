# SPDX-License-Identifier: AGPL-3.0-only
"""#9570 — une identité du canon n'est plus réinscrite par la seule synchro de
son hôte (suite (b) de l'incident #9565).

Cas réel : `agent_registry` vidée le 29/11 à 17:27Z ; les runners des VM se
sont réinscrits, mais la ligne de `bureau` (admis sur pc-smichea seulement,
poste éteint) n'est revenue que le lendemain. Entre-temps `agent-mail send
bureau` était refusé et la passe release (staging_handoff) sortait en rc 1.

Témoins, sur le canon d'exemple (`ouvrier` admis sur `banc` seulement) :
la synchro d'`atelier` réinscrit `ouvrier` chez `banc`, jamais réclamable
d'ici ; celle de `banc` l'évalue ensuite ; une ligne existante n'est jamais
touchée ; un courrier vers l'identité absente est mis en file ; le
staging_handoff l'accepte ; doctor la signale.
"""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from ameesh import canon as canon_mod
from ameesh import canon_sync, mail, registry, storage, undeliverable
from ameesh import release_cutoff as rc

from .test_canon import _CanonDbCase


class ReinscriptionTest(_CanonDbCase):
    def row(self, name: str) -> dict | None:
        rows = self.db.query(
            "SELECT host, cwd, responsible, canon_ref, lease_epoch, placement_ok, "
            "placement_diagnostic FROM agent_registry WHERE name = %s", (name,))
        return rows[0] if rows else None

    def test_une_vm_reinscrit_l_identite_absente_chez_son_hote(self):
        self.assertIsNone(self.row("ouvrier"))
        report = self.sync("atelier")
        self.assertEqual(self.actions(report)["ouvrier"], "réinscrit")
        row = self.row("ouvrier")
        self.assertEqual(row["host"], "banc")
        self.assertIs(row["placement_ok"], False)
        self.assertIn('not claimable until "ameesh canon sync" runs on banc',
                      row["placement_diagnostic"])
        self.assertEqual(row["responsible"], "human:bruno")
        self.assertIsNone(row["cwd"])
        self.assertTrue(row["canon_ref"].startswith("canon:agents/ouvrier.md@"))
        # jamais réclamable, ni depuis atelier, ni depuis banc avant sa synchro
        for host in ("atelier", "banc"):
            self.assertNotIn("ouvrier", [r["name"] for r in registry.claimable(
                self.db, host, require_responsible=False)])
        # une seconde synchro d'atelier ne la réécrit pas
        self.assertNotIn("ouvrier", self.actions(self.sync("atelier")))
        # la synchro de banc l'évalue et la rend réclamable chez lui
        self.assertEqual(self.actions(self.sync("banc"))["ouvrier"], "mis à jour")
        row = self.row("ouvrier")
        self.assertEqual((row["host"], row["placement_ok"]), ("banc", True))
        self.assertIn("ouvrier", [r["name"] for r in registry.claimable(
            self.db, "banc", require_responsible=False)])

    def test_une_ligne_existante_n_est_jamais_touchee(self):
        self.sync("banc")
        self.db.execute("UPDATE agent_registry SET cwd = '/banc/travail' "
                        "WHERE name = 'ouvrier'")
        before = self.row("ouvrier")
        self.assertNotIn("ouvrier", self.actions(self.sync("atelier")))
        after = self.row("ouvrier")
        for key in ("host", "cwd", "placement_ok", "placement_diagnostic", "lease_epoch"):
            self.assertEqual(after[key], before[key], key)

    def test_doctor_signale_l_identite_absente(self):
        canons = [self.load()]
        absent = dict(canon_sync.absent_from_registry(self.db, canons))
        self.assertEqual(absent, {"orchestre": ["atelier"], "relecteur": ["atelier"],
                                  "ouvrier": ["banc"]})
        self.sync("atelier")
        self.assertEqual(canon_sync.absent_from_registry(self.db, canons), [])


class CourrierEtHandoffTest(_CanonDbCase):
    def plain_cfg(self):
        return types.SimpleNamespace(host="atelier", humans="", radar={})

    def test_courrier_vers_une_identite_du_canon_absente_mis_en_file(self):
        canons = [self.load()]
        with mock.patch("ameesh.work.configured_canons", return_value=canons):
            notes = undeliverable.check_send(self.plain_cfg(), self.db, sender="orchestre",
                                             dest="ouvrier")
            self.assertTrue(any("ouvrier is declared in the canon but absent from the "
                                "registry: message queued" in n for n in notes), notes)
            with self.assertRaises(undeliverable.Refused) as ctx:
                undeliverable.check_send(self.plain_cfg(), self.db, sender="orchestre",
                                         dest="ouvrir")
            self.assertIn("not in the registry (unknown agent)", str(ctx.exception))

    def test_courrier_a_un_alias_lu_apres_la_reinscription(self):
        """B cx2 #239436 : un envoi à l'alias d'une identité absente est rangé
        sous son nom primaire, et lu une fois la synchro de son hôte passée."""
        path = os.path.join(self.root, "agents", "ouvrier.md")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write(text.replace("team: acme-web\n", "team: acme-web\naliases: [ouvrier-b]\n", 1))
        canons = [self.load()]
        with mock.patch.object(canon_mod, "configured",
                               return_value=("acme",)), \
                mock.patch.object(canon_mod, "from_config_all", return_value=canons):
            with mock.patch("ameesh.work.configured_canons", return_value=canons):
                primary: list = []
                undeliverable.check_send(self.plain_cfg(), self.db, sender="orchestre",
                                         dest="ouvrier-b", primary=primary)
                self.assertEqual(primary, ["ouvrier"])   # substitué par la CLI
            mail.send(self.db, "orchestre", "ouvrier-b", "Lot 12 : à reprendre demain.")
            stored = self.db.query("SELECT recipient FROM agent_mailbox "
                                   "WHERE body = 'Lot 12 : à reprendre demain.'")
            self.assertEqual([r["recipient"] for r in stored], ["ouvrier"])
        self.sync("atelier")                       # réinscription par une VM
        self.assertEqual([m["body"] for m in mail.unread(self.db, "ouvrier-b")],
                         ["Lot 12 : à reprendre demain."])
        self.sync("banc")                          # puis la synchro de son hôte
        self.assertEqual([m["body"] for m in mail.unread(self.db, "ouvrier")],
                         ["Lot 12 : à reprendre demain."])

    def alias_ouvrier(self, root: str, title: str = "ouvrier") -> None:
        path = os.path.join(root, "agents", "ouvrier.md")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        text = text.replace("team: acme-web\n", "team: acme-web\naliases: [ouvrier-b]\n", 1)
        if title != "ouvrier":
            text = text.replace("title: ouvrier\n", "title: %s\n" % title, 1)
            placement = os.path.join(root, "placements", "ouvrier-banc.md")
            with open(placement, encoding="utf-8") as f:
                card = f.read()
            with open(placement, "w", encoding="utf-8") as f:
                f.write(card.replace("agent: ouvrier\n", "agent: %s\n" % title, 1))
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def refused_everywhere(self, canons, body: str) -> None:
        """Ni accepté (`check_send`, `canonical_handoff`), ni routé (`mail.send`)."""
        with mock.patch("ameesh.work.configured_canons", return_value=canons):
            with self.assertRaises(undeliverable.Refused):
                undeliverable.check_send(self.plain_cfg(), self.db, sender="orchestre",
                                         dest="ouvrier-b")
        with mock.patch.object(rc.canon_mod, "load_configured", return_value=canons):
            with self.assertRaisesRegex(rc.ReleaseError, "not a registered agent"):
                rc.canonical_handoff(self.plain_cfg(), self.db, "ouvrier-b")
        with mock.patch.object(canon_mod, "configured", return_value=("acme",)), \
                mock.patch.object(canon_mod, "from_config_all", return_value=canons):
            mail.send(self.db, "orchestre", "ouvrier-b", body)
        stored = self.db.query("SELECT recipient FROM agent_mailbox WHERE body = %s", (body,))
        self.assertEqual([r["recipient"] for r in stored], ["ouvrier-b"])
        # garde serveur d'un dépôt médié
        from ameesh.mediated_executor import scope
        with self.assertRaises(scope.ScopeError):
            self.scope_send(canons, "ouvrier-b")

    def test_titre_non_admis_et_alias_admis_jamais_route(self):
        """B dev3 #49293 : « ouvrier-b » est le TITRE d'une fiche non admise
        (canon A) et l'ALIAS de la fiche admise ouvrier (canon B)."""
        self.alias_ouvrier(self.root)
        other = self.example_copy()
        path = os.path.join(other, "agents", "ouvrier.md")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write(text.replace("title: ouvrier\n", "title: ouvrier-b\n", 1))
        os.remove(os.path.join(other, "placements", "ouvrier-banc.md"))
        canons = [self.load(), canon_mod.load(other, untrusted=True)]
        self.assertIsNone(canon_sync.declared_identity(canons, "ouvrier-b", self.db))
        self.assertIsNone(canon_sync.declared_identity(canons[::-1], "ouvrier-b", self.db))
        self.refused_everywhere(canons, "Titre ou alias : ambigu.")

    def test_alias_ambigu_entre_deux_canons_jamais_route(self):
        """B cx2 #239451 : deux canons, le même alias pour deux identités absentes."""
        self.alias_ouvrier(self.root)
        other = self.example_copy()
        self.alias_ouvrier(other, title="ouvrier-deux")
        canons = [self.load(), canon_mod.load(other, untrusted=True)]
        self.assertIsNone(canon_sync.declared_identity(canons, "ouvrier-b", self.db))
        self.refused_everywhere(canons, "Alias ambigu : pour qui ?")

    def test_primaire_deja_inscrit_a_une_autre_identite_jamais_route(self):
        """B dev3 #239457 : le titre est inscrit au registre sans cet alias."""
        self.alias_ouvrier(self.root)
        registry.upsert(self.db, "ouvrier", harness="codex", host="atelier", cwd="/autre")
        canons = [self.load()]
        self.assertIsNone(canon_sync.declared_identity(canons, "ouvrier-b", self.db))
        self.refused_everywhere(canons, "Pas pour l'homonyme.")

    def scope_send(self, canons, recipient: str) -> dict:
        """La garde serveur d'un `mailbox.send` médié (scope.py), canon du serveur."""
        from ameesh.mediated_executor import scope
        rules = scope.HostScopeRules(self.db)
        kw = {"recipient": recipient}
        with mock.patch.object(canon_mod, "configured", return_value=("acme",)), \
                mock.patch.object(canon_mod, "load_configured", return_value=canons):
            rules._apply_mailbox_send(None, kw, None)
        return kw

    def test_envoi_mediee_a_une_identite_absente_livre_apres_synchro(self):
        """B cx2 #239622 : la garde serveur met en file sous le primaire, alias
        compris ; un nom inconnu, ambigu ou homonyme reste refusé."""
        from ameesh.mediated_executor import scope
        self.alias_ouvrier(self.root)
        canons = [self.load()]
        for name in ("ouvrier", "ouvrier-b"):
            kw = self.scope_send(canons, name)
            self.assertEqual(kw["recipient"], "ouvrier")
            storage.of(self.db).mailbox.send(
                "orchestre", kw["recipient"], "Via %s." % name, host=None, kind="notify",
                payload=None, work_item_id=None, signature=None, signature_key=None,
                signed_payload=None, nonce=None, created_us=None, expires_us=None)
        with self.assertRaises(scope.ScopeError):
            self.scope_send(canons, "ouvrir")
        other = self.example_copy()
        self.alias_ouvrier(other, title="ouvrier-deux")
        with self.assertRaises(scope.ScopeError):
            self.scope_send(canons + [canon_mod.load(other, untrusted=True)], "ouvrier-b")
        self.sync("atelier")
        self.sync("banc")
        self.assertEqual(sorted(m["body"] for m in mail.unread(self.db, "ouvrier")),
                         ["Via ouvrier-b.", "Via ouvrier."])

    def test_garde_serveur_refuse_l_homonyme_inscrit(self):
        from ameesh.mediated_executor import scope
        self.alias_ouvrier(self.root)
        registry.upsert(self.db, "ouvrier", harness="codex", host="atelier", cwd="/autre")
        with self.assertRaises(scope.ScopeError):
            self.scope_send([self.load()], "ouvrier-b")

    def test_alerte_du_courrier_en_attente_dit_la_reinscription(self):
        alert = {"type": "mail_undeliverable", "agent": "ouvrier", "value": 2,
                 "senders": ["orchestre"], "threshold": 3600, "reason": "canon"}
        text = undeliverable.brief_text(alert)
        self.assertIn("declared in the canon but absent from the registry", text)
        self.assertIn("ameesh canon sync", text)
        self.assertNotIn("misspelled", text)

    def test_staging_handoff_accepte_l_identite_du_canon_absente(self):
        canons = [self.load()]
        with mock.patch.object(rc.canon_mod, "load_configured", return_value=canons):
            self.assertEqual(rc.canonical_handoff(self.plain_cfg(), self.db, "ouvrier"),
                             "ouvrier")
            with self.assertRaisesRegex(rc.ReleaseError, "not a registered agent"):
                rc.canonical_handoff(self.plain_cfg(), self.db, "ouvrir")


if __name__ == "__main__":
    unittest.main()
