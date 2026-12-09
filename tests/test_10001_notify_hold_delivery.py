# SPDX-License-Identifier: AGPL-3.0-only
"""#10001 : un gel en cours de passe ne renvoie pas les alertes déjà livrées.

Le gel de #9994 coupe une passe au point de passage suivant : les envois déjà
partis sont bien dans `Notifier.state`, mais la passe n'atteint plus
`leave_shared_state`. Au thaw, l'état partagé ne connaît donc pas ces
livraisons et l'alerte repart. Témoins :

* une livraison faite avant le gel est écrite dans l'état partagé (registre
  `notified`, canaux du document `active`) avant le rendu du bail, et le
  miroir local la porte aussi ;
* après un thaw valide, la passe suivante recharge cet état et ne renvoie
  pas l'alerte (`_already_notified`, `_retry` sans canal en attente) ;
* même chose pour une alerte locale coupée pendant la partie locale : le
  miroir local suffit, sans connexion à la base ;
* l'écriture de règlement n'est pas une nouvelle action : sans livraison,
  aucune écriture n'est ajoutée par le gel (couvert aussi par #9994).
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from ameesh import notify

from .support import PgTestCase


def ncfg():
    return notify.parse_config({
        "routes": {"human:owner": ["ntfy"]},
        "channels": {"ntfy": {"url": "https://ntfy.example", "topic": "t"}},
    })


def ncfg_two_channels():
    return notify.parse_config({
        "routes": {"human:owner": ["ntfy", "desktop"]},
        "channels": {"ntfy": {"url": "https://ntfy.example", "topic": "t"}},
    })


def freeze_payload():
    return {"frozen": True, "actor": "smichea", "reason": "schema cut-over",
            "changed_at": "2026-12-07T22:00:00Z"}


def thaw_payload():
    return {"frozen": False, "actor": "smichea", "reason": "cut-over done",
            "changed_at": "2026-12-07T22:30:00Z"}


def write_json(path, payload):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)


_REAL_SLEEP = time.sleep


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        _REAL_SLEEP(0.01)
    return False


ALERT = {"type": "dead_runner", "agent": "mty-amh-impl-03",
         "host": "ameesh-agents-1", "since": 1796000000,
         "detail": "runner lost"}


class FakeSender:
    """Un canal qui livrerait sans réseau ; il garde les envois observés."""

    def __init__(self, sent):
        self.sent = sent

    def send(self, channel, message):
        self.sent.append((channel.name, message))


def entry(key, now):
    return {"alert": dict(ALERT), "key": key, "raised_ts": now,
            "human": "human:owner", "source": "test", "status": "envoi",
            "channels": {"ntfy": {"ok": False, "attempts": 0, "error": None}}}


class HoldDeliveryStateTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE notify_state")
        self.dir = tempfile.mkdtemp(prefix="10001-", dir=self.tmp)
        self.cfg = dataclasses.replace(self.cfg, host="agents-10001",
                                       state_dir=self.dir)
        self.hold = os.path.join(self.tmp, "writer-freeze")
        self.path = notify.state_path(self.cfg)
        self.key = notify.key_of(ALERT)

    @contextlib.contextmanager
    def patched(self, *, connect=True, run_pass=None, run_local=None):
        patches = [
            mock.patch.object(notify.Notifier, "run_pass",
                              mock.Mock(return_value=[]) if run_pass is None
                              else run_pass),
            mock.patch.object(notify.Notifier, "run_local_pass",
                              mock.Mock(return_value=[]) if run_local is None
                              else run_local),
            mock.patch.object(notify.db_mod, "require_schema"),
            mock.patch.object(notify.migrations, "require_compatible_writer"),
        ]
        if connect:
            patches.append(mock.patch.object(notify.db_mod, "connect",
                                             return_value=self.db))
        else:
            patches.append(mock.patch.object(
                notify.db_mod, "connect",
                side_effect=AssertionError("database access during the cut")))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            yield

    def once(self):
        return notify.cmd_notify(self.cfg, ncfg(), notify.build_parser().parse_args(
            ["--once", "--hold-file", self.hold, "--hold-strict"]))

    def test_a_delivery_before_the_freeze_is_saved_and_not_resent(self):
        write_json(self.hold, thaw_payload())
        sent = []
        seen = {}

        def first_pass(notifier, db, current=None, thresholds=None, only=None):
            seen["notifier"] = notifier
            notifier.sender = FakeSender(sent)
            item = entry(self.key, time.time())
            notifier.state["active"][self.key] = item
            notifier._attempt(item, "raised", time.time())
            self.assertEqual(len(sent), 1)
            self.assertTrue(notifier.delivery_dirty)
            write_json(self.hold, freeze_payload())
            self.assertTrue(wait_until(notifier.hold_watch.tripped))
            return []

        with self.patched(run_pass=first_pass):
            self.assertEqual(self.once(), 0)
        self.assertEqual(len(sent), 1)
        # Le gel a écrit l'état acquis avant de rendre le bail.
        shared = notify.load_shared_state(self.db)
        self.assertIsNotNone(shared)
        self.assertTrue(shared["notified"])
        self.assertTrue(shared["active"][self.key]["channels"]["ntfy"]["ok"])
        local = notify.load_state(self.path)
        self.assertTrue(local["notified"])
        self.assertTrue(local["active"][self.key]["channels"]["ntfy"]["ok"])
        # L'écriture a précédé le rendu : le bail est déjà rendu, la preuve
        # de vie peut annoncer la quiescence.
        self.assertIsNone(
            notify.storage.of(self.db).notify_liveness.state_lease("alerts"))
        self.assertFalse(seen["notifier"].delivery_dirty)

        # Après thaw, la passe recharge cet état et ne renvoie pas l'alerte.
        def second_pass(notifier, db, current=None, thresholds=None, only=None):
            notifier.sender = FakeSender(sent)
            item = notifier.state["active"][self.key]
            self.assertTrue(notifier._already_notified(item, "human:owner"))
            notifier._retry(item, "raised", time.time())
            return []

        write_json(self.hold, thaw_payload())
        with self.patched(run_pass=second_pass):
            self.assertEqual(self.once(), 0)
        self.assertEqual(len(sent), 1)

    def test_a_local_delivery_before_the_freeze_is_saved_and_not_resent(self):
        write_json(self.hold, thaw_payload())
        sent = []

        def first_local(notifier):
            notifier.sender = FakeSender(sent)
            item = entry(self.key, time.time())
            notifier.state["active"][self.key] = item
            notifier._attempt(item, "raised", time.time())
            self.assertEqual(len(sent), 1)
            self.assertTrue(notifier.delivery_dirty)
            write_json(self.hold, freeze_payload())
            self.assertTrue(wait_until(notifier.hold_watch.tripped))
            return []

        def shared_forbidden(notifier, db, current=None, thresholds=None, only=None):
            self.fail("the shared part must not run after a local freeze")

        with self.patched(connect=False, run_pass=shared_forbidden,
                          run_local=first_local):
            self.assertEqual(self.once(), 0)
        self.assertEqual(len(sent), 1)
        # Aucune connexion : le miroir local est la preuve qui survit au thaw.
        local = notify.load_state(self.path)
        self.assertTrue(local["notified"])
        self.assertTrue(local["active"][self.key]["channels"]["ntfy"]["ok"])

        def second_local(notifier):
            notifier.sender = FakeSender(sent)
            item = notifier.state["active"][self.key]
            self.assertTrue(notifier._already_notified(item, "human:owner"))
            notifier._retry(item, "raised", time.time())
            return []

        write_json(self.hold, thaw_payload())
        with self.patched(run_pass=mock.Mock(return_value=[]),
                          run_local=second_local):
            self.assertEqual(self.once(), 0)
        self.assertEqual(len(sent), 1)


class FreezeWatch:
    """Guetteur de gel pilotable par le test (#10001 B)."""

    def __init__(self):
        self.value = False

    def tripped(self):
        return self.value


class CutResolutionTest(unittest.TestCase):
    """#10001 B : deux résolutions dans la même passe, un gel entre les deux.

    Les boucles de résolution (`run_pass`, `_local_resolutions`) retirent
    l'entrée de `active` avant `_resolved`, qui se tait quand le gel est vu.
    Depuis #10001, l'état coupé est écrit au gel : sans ce retour, la seconde
    résolution serait effacée de l'état persisté et ne partirait jamais après
    le thaw.
    """

    def test_the_second_resolution_cut_by_the_freeze_survives(self):
        sent = []
        notifier = notify.Notifier(mock.Mock(host="agents-10001"), ncfg(),
                                   sender=FakeSender(sent))
        watch = FreezeWatch()
        notifier.hold_watch = watch
        now = time.time()
        first_key, second_key = "cut-first", "cut-second"
        items = {}
        for key in (first_key, second_key):
            item = entry(key, now)
            item["channels"]["ntfy"].update(ok=True, attempts=1)
            items[key] = item
            notifier.state["active"][key] = item
        # Comme `_local_resolutions` : la clé retirée est un tombstone de fusion.
        notifier.local_resolved_keys.add(second_key)

        # Première résolution : elle part. Le gel tombe avant la seconde.
        del notifier.state["active"][first_key]
        notifier._resolved(first_key, items[first_key], now)
        self.assertEqual(len(sent), 1)
        self.assertTrue(notifier.delivery_dirty)
        watch.value = True
        del notifier.state["active"][second_key]
        notifier._resolved(second_key, items[second_key], now)

        # La seconde n'est pas partie ; elle reste dans l'état coupé que le
        # gel vient d'écrire (document partagé et miroir local).
        self.assertEqual(len(sent), 1)
        self.assertIs(notifier.state["active"].get(second_key), items[second_key])
        self.assertNotIn(second_key, notifier.state["resolved"])
        self.assertNotIn(second_key, notifier.local_resolved_keys)
        persisted = json.loads(json.dumps(notifier.state))
        self.assertIn(second_key, persisted["active"])

        # Thaw : la passe suivante la résout, une seule fois.
        watch.value = False
        del notifier.state["active"][second_key]
        notifier._resolved(second_key, items[second_key], now + 1)
        self.assertEqual(len(sent), 2)
        self.assertIn(second_key, notifier.state["resolved"])


class TrippingSender:
    """Livre le premier envoi puis fait tomber le gel : le suivant est refusé."""

    def __init__(self, sent, watch):
        self.sent = sent
        self.watch = watch

    def send(self, channel, message):
        self.sent.append((channel.name, message))
        self.watch.value = True


class HoldRefusedTest(unittest.TestCase):
    """#10001 B : un envoi refusé par le gel n'est pas un essai.

    `_send` refuse le canal suivant quand le gel tombe pendant la passe. Cet
    état coupé est désormais persisté : compter ce refus userait le canal
    (abandon au dernier essai), ouvrirait un repli sans échec réel, et
    marquerait parti un signal avatar qui n'est jamais sorti.
    """

    def test_a_send_refused_by_the_freeze_does_not_consume_an_attempt(self):
        sent = []
        notifier = notify.Notifier(mock.Mock(host="agents-10001"),
                                   ncfg_two_channels())
        watch = FreezeWatch()
        notifier.hold_watch = watch
        notifier.sender = TrippingSender(sent, watch)
        now = time.time()
        key = notify.key_of(ALERT)
        item = entry(key, now)
        item["channels"] = {
            "ntfy": {"ok": False, "attempts": 0, "error": None},
            "desktop": {"ok": False, "attempts": 0, "error": None},
        }
        notifier.state["active"][key] = item

        notifier._attempt(item, "raised", now)

        # Le premier canal a livré ; le second a été refusé par le gel, sans
        # essai consommé ni erreur enregistrée.
        self.assertEqual([name for name, _ in sent], ["ntfy"])
        self.assertTrue(item["channels"]["ntfy"]["ok"])
        self.assertEqual(item["channels"]["desktop"]["attempts"], 0)
        self.assertIsNone(item["channels"]["desktop"].get("error"))
        self.assertTrue(notifier.delivery_dirty)

    def test_the_avatar_signal_refused_by_the_freeze_is_not_marked_sent(self):
        sent = []
        notifier = notify.Notifier(mock.Mock(host="agents-10001"), ncfg(),
                                   sender=FakeSender(sent))
        watch = FreezeWatch()
        notifier.hold_watch = watch
        watch.value = True
        now = time.time()
        item = entry(notify.key_of(ALERT), now)
        item.update(status="avatar", signal_ts=None)

        notifier._signal_direct([item], "human:owner", now)

        self.assertIsNone(item.get("signal_ts"))
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
