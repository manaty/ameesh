# SPDX-License-Identifier: AGPL-3.0-only
"""#11377 : la sonde locale de l'hôte du contrôleur est publiée et relue.

Constat (2.54.0) : la sonde locale n'était publiée que par le passage
``staging-components --reconcile`` des VM ; l'hôte du contrôleur, hors de la
séquence staging, ne l'a pas, et son login limité ne peut écrire aucun
événement (garde 0567). Même publiée, sa sonde était ignorée : seuls les
hôtes de la séquence étaient relus. ``adapter-reinstall`` restait donc « non
concluant : sonde locale seule, non publiée par l'hôte » et retenait des holds.
"""
from types import SimpleNamespace
import unittest
from unittest import mock

from ameesh import component_probes as cp
from ameesh import component_report as cr
from ameesh import deployed_components as dc
from ameesh import runner, storage

from .test_10479_couverture_composants import (
    ACTIVE, B, HOSTS, NOW, REAL, FakeEvents, History, obs, pair)


def fiche(name, *, kind=None, tags=None):
    return SimpleNamespace(title=name, tags=tags or [],
                           staging=SimpleNamespace(order=10, kind=kind)
                           if kind else None)


def canon(*hosts):
    by_name = {host.title: host for host in hosts}
    return SimpleNamespace(hosts=list(hosts), host=by_name.get)


CANONS = [canon(fiche("vm-1", kind="agents", tags=["agents"]),
                fiche("ctl", tags=["controleur"]),
                fiche("nue"))]


def probe_host(registry, host_class, repo=None):
    return [cp.ProbeReading(c.name, c.proof, identity="v2.29.4",
                            fingerprint="f" * 64)
            for c in registry.for_host_class(host_class)
            if c.proof == "fingerprint"]


class ClasseDuControleur(unittest.TestCase):
    def test_registry_class_tag_names_the_controller_host(self):
        self.assertEqual("controleur", cp.host_class_of(
            CANONS, "ctl", classes=REAL.host_classes()))
        # une classe que seul le registre nomme sert aussi d'étiquette
        registry_only = canon(fiche("x", tags=["inventee"]))
        self.assertIsNone(cp.host_class_of([registry_only], "x"))
        self.assertEqual("inventee", cp.host_class_of(
            [registry_only], "x", classes={"inventee"}))
        self.assertIsNone(cp.host_class_of(
            CANONS, "nue", classes=REAL.host_classes()))

    def test_registry_lists_its_classes(self):
        self.assertIn("controleur", REAL.host_classes())
        self.assertIn("agents", REAL.host_classes())


class SondeHorsSequence(unittest.TestCase):
    def published(self, host_class="controleur", host="ctl"):
        events = FakeEvents()
        events.now = NOW - 60
        cr.publish_probe(events, cr.probe_payload(host, host_class, REAL, {
            "adapter-reinstall": obs("v2.29.4", fingerprint="f" * 64,
                                     version="2.29.4"),
            "adapter-catchup": obs("v2.29.4", fingerprint="f" * 64)}),
            now=NOW - 60)
        topology = {entry.name: entry for entry in HOSTS}
        return cr.shared_observations(
            events.recent_type(cr.PROBE_EVENT, 1, 10), REAL, topology, now=NOW)

    def test_controller_probe_is_read_at_its_published_class(self):
        shared = self.published()
        # #11374 : adapter-catchup est aussi porté par la classe controleur
        self.assertEqual({"adapter-reinstall", "adapter-catchup"},
                         set(shared["ctl"]))

    def test_unknown_published_class_proves_nothing(self):
        self.assertEqual({}, self.published(host_class="inventee"))

    def test_sequence_host_keeps_its_topology_class(self):
        # vm-1 publie « controleur » : sa fiche dit agents, elle l'emporte
        shared = self.published(host="vm-1")
        self.assertEqual({"adapter-catchup"}, set(shared["vm-1"]))

    def test_published_helper_is_up_to_date_from_another_host(self):
        report = cr.collect(
            REAL, lambda: (ACTIVE, ()),
            lambda: ({("ctl", "vm-adapter"): obs(B[:12])}, {}), History(),
            hosts=HOSTS, now=NOW, shared=self.published(),
            local=("vm-1", {}))
        helper = pair(report, "ctl", "adapter-reinstall")
        self.assertEqual(dc.UP_TO_DATE, helper.state, helper.detail)
        self.assertTrue(helper.required)


class PublicationSeule(unittest.TestCase):
    def run_publish(self, host, *, now=NOW):
        events = FakeEvents()
        events.now = now
        with mock.patch.object(storage, "of",
                               return_value=SimpleNamespace(events=events)), \
                mock.patch.object(cp, "repository", return_value=None):
            result = cr.publish_local(object(), SimpleNamespace(host=host),
                                      now=now, canons=CANONS, registry=REAL,
                                      probe_host=probe_host)
        return result, events.rows

    def test_controller_host_publishes_its_class_and_readings(self):
        result, rows = self.run_publish("ctl")
        self.assertTrue(result)
        self.assertEqual(1, len(rows))
        self.assertEqual("staging-components:ctl", rows[0]["object"])
        self.assertEqual("controleur", rows[0]["data"]["class"])
        self.assertEqual({"adapter-reinstall", "adapter-catchup"},
                         set(rows[0]["data"]["readings"]))

    def test_sequence_host_is_left_to_its_reconcile_pass(self):
        self.assertEqual((None, []), self.run_publish("vm-1"))

    def test_host_without_class_publishes_nothing(self):
        self.assertEqual((None, []), self.run_publish("nue"))
        self.assertEqual((None, []), self.run_publish(""))


class ExecuteurPublie(unittest.TestCase):
    def process(self, **fields):
        process = object.__new__(runner.Runner)
        process.cfg = SimpleNamespace(host="ctl")
        process.db = object()
        process.__dict__.update(fields)
        return process

    def test_runner_publishes_through_a_scoped_connection(self):
        with mock.patch("ameesh.migrations.require_compatible_writer"), \
                mock.patch("ameesh.scoped_db.ScopedDb") as scoped, \
                mock.patch.object(cr, "publish_local",
                                  return_value=True) as publish:
            self.assertTrue(self.process().component_probe_once(now=NOW))
        publish.assert_called_once_with(scoped.return_value,
                                        mock.ANY, now=NOW)
        scoped.return_value.close.assert_called_once_with()

    def test_mediated_runner_publishes_nothing(self):
        with mock.patch("ameesh.migrations.require_compatible_writer"), \
                mock.patch.object(cr, "publish_local") as publish:
            self.assertIsNone(self.process(mediated=True).component_probe_once())
        publish.assert_not_called()

    def test_failure_is_never_fatal(self):
        with mock.patch("ameesh.migrations.require_compatible_writer"), \
                mock.patch("ameesh.scoped_db.ScopedDb"), \
                mock.patch.object(cr, "publish_local",
                                  side_effect=RuntimeError("refusé")), \
                mock.patch.object(runner, "log_async") as journal:
            self.assertIsNone(self.process().component_probe_once())
        self.assertIn("not published", journal.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
