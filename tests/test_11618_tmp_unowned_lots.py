# SPDX-License-Identifier: AGPL-3.0-only
"""#11618 — un `tmp_unowned` de plus de 7 jours ouvre un lot déterministe.

Avant 7 jours, rien ne change (aucun lot, aucun brief). Au-delà, un seul lot
par chemin et par hôte, assigné à un agent vivant de l'hôte du chemin, avec
la commande d'inspection, la règle « sauver puis retirer » et la branche
`preserve/` pour un worktree. La ligne `gone` de la passe (ou la disparition
de l'alerte dans le notificateur) clôt le lot ; sans agent vivant sur l'hôte,
le brief retombe sur le bureau.
"""
from __future__ import annotations

import dataclasses
import os
import time
import unittest

from ameesh import alert_briefs, registry, storage, tmp_unowned_lots, work
from ameesh import housekeeping as menage

from .test_l38_notify import _Base
from .test_l73_housekeeping import _Cfg, _write


def _alert(path="/tmp/vieux-sans-proprietaire", host="pc", since=None, **extra):
    out = {
        "schema": "ameesh-alert/1", "type": "tmp_unowned", "agent": None,
        "since": since, "value": 1234, "threshold": 0,
        "detail": "%s (1234 bytes) has no owner file of this mesh" % path,
        "host": host, "path": path,
        "command": "ls -la -- %s" % path,
    }
    out.update(extra)
    return out


class TmpUnownedLotsTest(_Base):
    def setUp(self):
        super().setUp()
        self.listing = None

    def register_live(self, name="dev1", host="pc"):
        registry.upsert(self.db, name, harness="claude", host=host)
        self.db.execute(
            "UPDATE agent_registry SET team = 'ameesh', lease_owner = %s,"
            " lease_expires_at = now() + interval '1 hour'"
            " WHERE name = %s", ("runner-" + name, name))

    def lots(self):
        return list(self.db.query("SELECT * FROM work_items ORDER BY id"))

    def mails(self, name):
        return self.db.query(
            "SELECT body, kind, payload FROM agent_mailbox"
            " WHERE recipient = %s ORDER BY id", (name,))

    def test_moins_de_7_jours_aucun_lot_ni_brief(self):
        self.register_live()
        alert = _alert(host="pc", since=self.now - 2 * 86400.0)
        notifier = self.notifier(self.ncfg())
        self.assertEqual(self.passe(notifier, [alert]), [])
        self.assertEqual(self.lots(), [])
        self.assertEqual(self.mails("dev1"), [])
        # brief direct : rien avant le seuil, comme le routage d'aujourd'hui
        listing = storage.of(self.db).operations.listing()
        self.assertEqual(alert_briefs.briefs(
            alert, listing, now=self.now), {})

    def test_plus_de_7_jours_un_seul_lot_meme_apres_deux_passes(self):
        self.register_live("dev1", "pc")
        old_since = self.now - 8 * 86400.0
        alert = _alert(host="pc", since=old_since)
        cfg = dataclasses.replace(self.cfg, project="ameesh")
        notifier = self.notifier(self.ncfg(), cfg=cfg)
        self.passe(notifier, [alert])
        first = self.lots()
        self.assertEqual(len(first), 1)
        lot = first[0]
        self.assertEqual(lot["type"], "evolution")
        self.assertEqual(lot["priority"], 2)
        self.assertEqual(lot["assignee"], "dev1")
        self.assertEqual(lot["app"], "ameesh")
        self.assertEqual((lot["state"], lot["branch"]), ("intake", None))
        self.assertEqual(
            lot["source"], tmp_unowned_lots.source_for(alert))
        self.assertEqual(lot["unique_ref"], lot["source"])
        body = lot["body"] or ""
        self.assertIn("ls -la -- %s" % alert["path"], body)
        self.assertIn("sauver puis retirer", body)
        self.assertIn("preserve/", body)
        self.assertIn("git worktree remove", body)
        self.assertIn("--force", body)
        self.assertEqual(work.get(self.db, int(lot["id"]))["state"], "intake")
        # une seconde passe du même constat ne crée ni second lot ni second brief
        self.now += 3600.0
        self.passe(notifier, [_alert(host="pc", since=old_since)])
        self.assertEqual(len(self.lots()), 1)
        mails = self.mails("dev1")
        self.assertEqual(len(mails), 1, mails)
        self.assertIn("ls -la", mails[0]["body"])
        self.assertIn("preserve/", mails[0]["body"])
        self.assertIn("#%d" % int(lot["id"]), mails[0]["body"])

    def test_chemin_gone_clot_le_lot(self):
        self.register_live("dev1", "pc")
        alert = _alert(host="pc", since=self.now - 8 * 86400.0)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        [lot] = self.lots()
        self.now += 60.0
        self.passe(notifier, [])
        closed = work.get(self.db, int(lot["id"]))
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["close_reason"], "done")
        notes = self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s"
            " ORDER BY id", (int(lot["id"]),))
        self.assertTrue(any("tmp_unowned" in (row["note"] or "")
                            for row in notes), notes)
        # seconde passe : déjà clos, aucun nouvel effet
        self.now += 60.0
        self.passe(notifier, [])
        self.assertEqual(work.get(self.db, int(lot["id"]))["state"], "closed")

    def test_empreinte_dedouble_par_hote(self):
        self.register_live("dev1", "h1")
        self.register_live("dev2", "h2")
        notifier = self.notifier(self.ncfg())
        path = "/tmp/meme-chemin"
        self.passe(notifier, [
            _alert(path=path, host="h1", since=self.now - 8 * 86400.0),
            _alert(path=path, host="h2", since=self.now - 8 * 86400.0),
        ])
        lots = self.lots()
        self.assertEqual(len(lots), 2)
        self.assertEqual({row["assignee"] for row in lots}, {"dev1", "dev2"})
        self.assertNotEqual(lots[0]["source"], lots[1]["source"])

    def test_hote_sans_agent_vivant_retombe_sur_le_bureau(self):
        # un seul agent, sur un autre hôte : pas d'éligible pour « pc »
        self.register_live("ailleurs", "autre")
        alert = _alert(host="pc", since=self.now - 8 * 86400.0)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        self.assertEqual(self.lots(), [])
        listing = storage.of(self.db).operations.listing()
        self.assertEqual(alert_briefs.briefs(
            alert, listing, avatar_names=("bureau",),
            desk_names=("bureau",), now=self.now), {})
        # bureau présent (externe) : le brief part au fil du bureau
        registry.upsert(self.db, "bureau", harness="claude", host="hub")
        self.db.execute("UPDATE agent_registry SET mode = 'externe' "
                        "WHERE name = 'bureau'")
        listing = storage.of(self.db).operations.listing()
        out = alert_briefs.briefs(
            alert, listing, avatar_names=("bureau",),
            desk_names=("bureau",), now=self.now)
        self.assertEqual(set(out), {"thread:bureau"})
        self.assertIn("host pc", out["thread:bureau"])
        self.assertIn("sauver puis retirer", out["thread:bureau"])

    def test_passe_de_menage_cree_puis_clot_sur_gone(self):
        self.register_live("dev1", "pc")
        cfgl = _Cfg(self.tmp)
        pol = menage.Policy()
        troot = menage.tmp_root(cfgl, pol)
        menage._ensure_root(troot)
        root = os.path.join(troot, "vieux-sans-proprietaire")
        _write(os.path.join(root, "notes.txt"), 100)
        # première passe : le constat est jeune, aucun lot
        menage.run_pass(cfgl, self.db, pol, host="pc", actor="t",
                        now=time.time())
        self.assertEqual(self.lots(), [])
        # le constat date de plus de 7 jours : la passe suivante ouvre le lot
        old = time.time() - 8 * 86400.0
        self.db.execute(
            "UPDATE housekeeping_log SET data = jsonb_set(data,"
            " '{first_seen}', %s::jsonb) WHERE path = %s AND kind = 'tmp'",
            (str(old), root))
        menage.run_pass(cfgl, self.db, pol, host="pc", actor="t",
                        now=time.time())
        lots = self.lots()
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0]["assignee"], "dev1")
        self.assertIn("sauver puis retirer", lots[0]["body"] or "")
        # la disparition du dossier écrit la ligne `gone` et clôt le lot
        import shutil
        shutil.rmtree(root)
        menage.run_pass(cfgl, self.db, pol, host="pc", actor="t",
                        now=time.time() + 60)
        closed = work.get(self.db, int(lots[0]["id"]))
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["close_reason"], "done")

    def test_la_cle_de_l_alerte_ignore_le_lot_rattache(self):
        from ameesh import notify
        alert = _alert(host="pc", since=1000.0)
        self.assertEqual(notify.key_of(dict(alert, lot=42)),
                         notify.key_of(alert))
        self.assertEqual(notify.key_of(dict(alert, lot=42)),
                         notify.key_of(dict(alert, lot=43)))


if __name__ == "__main__":
    unittest.main()
