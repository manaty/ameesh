# SPDX-License-Identifier: AGPL-3.0-only
"""#10438 (étude #10426 V4) : lots de déploiement par empreinte hôte × composant."""
import json
from dataclasses import replace
import pathlib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ameesh import canon
from ameesh import component_drift as cd
from ameesh import component_report as cr
from ameesh import deployed_components as dc
from ameesh import mechanics

from .test_l1616_mechanics import MECHANICS

A = "a" * 40   # release précédente
B = "b" * 40   # release active, descend de A
C = "c" * 40   # hors de la lignée (ne contient ni A ni B)
D = "d" * 40   # descend de B (release suivante)
NOW = 2_000_000_000.0
HOUR = 3600.0
DAY = 86400.0

REGISTRY = dc.compile_registry(json.dumps({
    "schema": dc.SCHEMA,
    "components": [
        {"name": "runtime", "host_classes": ["agents"],
         "placement": "staging", "executor": "staging", "proof": "venv-path",
         "evidence": "attestation", "probe": ["/usr/bin/readlink", "/x"]},
        {"name": "adapter", "host_classes": ["agents"], "placement": "root",
         "executor": "bureau", "proof": "venv-path",
         "evidence": "adapter-tick", "probe": ["/usr/bin/readlink", "/y"]},
        {"name": "helper", "host_classes": ["agents"], "placement": "root",
         "executor": "bureau", "proof": "fingerprint",
         "probe": ["/usr/bin/sha256sum", "/usr/local/sbin/h"],
         "source": "deploy/h.py"},
        {"name": "runtime-poste", "host_classes": ["poste"],
         "placement": "poste", "executor": "poste", "proof": "venv-path",
         "evidence": "attestation", "probe": ["/usr/bin/readlink", "/z"]},
        {"name": "runtime-serveur", "host_classes": ["serveur"],
         "placement": "staging", "executor": "staging", "proof": "venv-path",
         "evidence": "attestation", "probe": ["/usr/bin/readlink", "/s"]},
    ]}))


class FakeHistory(cr.History):
    """A ← B ← D ; C ailleurs ; tout autre SHA est hors de l'histoire."""
    parents = {B: A, D: B}

    def resolve(self, prefix):
        hits = [sha for sha in (A, B, C, D) if sha.startswith(prefix)]
        return hits[0] if len(hits) == 1 else None

    def descends(self, ancestor, descendant):
        cursor = descendant
        while cursor:
            if cursor == ancestor:
                return True
            cursor = self.parents.get(cursor)
        return False

    def blob_fingerprint(self, sha, path):
        return {A: "e" * 64, B: "f" * 64, D: "f" * 64}.get(sha)


ACTIVE = cr.Release(B, NOW - 3 * HOUR, 10, "2.27.3")
OLDER = (cr.Release(A, NOW - 2 * DAY, 5, "2.27.2"),)
NEXT = cr.Release(D, NOW - HOUR, 20, "2.28.0")
HOSTS = [cr.HostEntry("vm-1", "agents", "agents", True),
         cr.HostEntry("srv", "server", "serveur", True),
         cr.HostEntry("poste", "workstation", "poste", None)]
#: Deux VM d'agents : chacune a sa sonde locale, et les hôtes sans
#: réconciliateur propre doivent avoir un seul propriétaire.
TWO_AGENTS = [cr.HostEntry("vm-1", "agents", "agents", True),
              cr.HostEntry("vm-2", "agents", "agents", True),
              cr.HostEntry("srv", "server", "serveur", True),
              cr.HostEntry("poste", "workstation", "poste", None)]
BOUNDS = mechanics.DeployedBounds(staging_missed_releases=1,
                                  root_age_seconds=24 * HOUR,
                                  poste_missed_releases=1, staging_catchup_age_seconds=9600)


def obs(identity, **fields):
    return cr.Observation(identity, "test", NOW, **fields)


def report(observations, *, release=ACTIVE, older=OLDER, hosts=HOSTS,
           versions=None, stable=True, now=NOW):
    return cr.build(REGISTRY, hosts, observations, release, FakeHistory(),
                    now=now, releases=older, versions=versions,
                    stable=stable, reason="" if stable else "lecture instable")


def pair_of(rep, host, component):
    return next(p for p in rep.pairs
                if p.host == host and p.component == component)


def plan_of(plans, host, component):
    return next(p for p in plans if p.host == host and p.component == component)


class IdentityTest(unittest.TestCase):
    def test_source_is_host_and_component_without_version(self):
        self.assertEqual(cd.source_for("vm-1", "runtime"),
                         "empreinte:ameesh:deploiement:vm-1:runtime")
        self.assertEqual(cd.source_for("VM-1", "Runtime"),
                         cd.source_for("vm-1", "runtime"))
        self.assertNotIn(A[:12], cd.source_for("vm-1", "runtime"))

    def test_missed_releases_counts_the_consecutive_ones(self):
        rep = report({("vm-1", "runtime"): obs(C)})
        self.assertEqual(cd.missed_releases(
            rep, pair_of(rep, "vm-1", "runtime")), 2)
        rep = report({("vm-1", "runtime"): obs(A)})
        self.assertEqual(cd.missed_releases(
            rep, pair_of(rep, "vm-1", "runtime")), 1)
        rep = report({("vm-1", "runtime"): obs(B)})
        self.assertIsNone(cd.missed_releases(
            rep, pair_of(rep, "vm-1", "runtime")))

    def test_bounds_come_from_the_compiled_canon(self):
        document = mechanics.compile_document(
            MECHANICS + "deployed:\n"
            "  staging_missed_releases: 2\n"
            "  root_age_seconds: 86400\n"
            "  poste_missed_releases: 2\n"
            "  staging_catchup_age_seconds: 9600\n")
        self.assertEqual(document.deployed, mechanics.DeployedBounds(2, 86400, 2, 9600))
        self.assertIsNone(mechanics.compile_document(MECHANICS).deployed)
        for block in ("deployed: {}\n",
                      "deployed:\n  staging_missed_releases: 2\n",
                      "deployed:\n  staging_missed_releases: 0\n"
                      "  root_age_seconds: 86400\n  poste_missed_releases: 2\n"):
            with self.subTest(block=block), \
                    self.assertRaises(mechanics.MechanicsError):
                mechanics.compile_document(MECHANICS + block)


class TopologyTest(unittest.TestCase):
    """Le poste en ligne vient de la dernière attestation, jamais d'un défaut."""

    def hosts(self, attested):
        host = SimpleNamespace(staging=SimpleNamespace(kind="workstation"))
        bundle = SimpleNamespace(host=lambda name: host
                                 if name == "poste" else None)
        topology = SimpleNamespace(hosts=("poste",))
        with patch.object(canon, "staging_topology", return_value=topology):
            return cr.topology_hosts([bundle], attested=attested)

    def test_no_attestation_is_unknown(self):
        self.assertIsNone(self.hosts(None)["poste"].online)

    def test_latest_attestation_names_the_online_poste(self):
        rows = [{"id": 1, "data": {"hotes": {"poste": {}}}},
                {"id": 2, "data": {"hotes": {"autre": {}},
                                   "reportes": {"poste": {"raison": "off"}}}}]
        self.assertFalse(self.hosts(rows)["poste"].online)
        rows = [{"id": 1, "data": {"reportes": {"poste": {"raison": "off"}}}},
                {"id": 2, "data": {"hotes": {"poste": {}}}}]
        self.assertTrue(self.hosts(rows)["poste"].online)


class ActionsTest(unittest.TestCase):
    def assess(self, rep, open_lots=None, *, bounds=BOUNDS, pilot="pilote",
               agents=None):
        return cd.assess(rep, bounds, open_lots=open_lots or {},
                         pilot=pilot, agents=agents or {})

    def test_staging_lot_only_beyond_the_bound(self):
        behind = self.assess(report({("vm-1", "runtime"): obs(C)}))
        plan = plan_of(behind, "vm-1", "runtime")
        self.assertEqual(plan.action, "create")
        self.assertIn("borne 1", plan.reason)
        self.assertEqual(plan.assignee, "pilote")
        self.assertIn("runtime", plan.title)
        # Une seule release manquée reste sous la borne.
        plan = plan_of(self.assess(report({("vm-1", "runtime"): obs(A)})),
                       "vm-1", "runtime")
        self.assertEqual(plan.action, "none")
        self.assertIn("sous la borne", plan.reason)

    def test_bigger_bound_tolerates_more_missed_releases(self):
        rep = report({("vm-1", "runtime"): obs(C)})
        plan = plan_of(self.assess(
            rep, bounds=replace(BOUNDS, staging_missed_releases=2)),
            "vm-1", "runtime")
        self.assertEqual(plan.action, "none")

    def test_root_age_bound(self):
        rep = report({("vm-1", "adapter"): obs(A)})
        plan = plan_of(self.assess(
            rep, bounds=replace(BOUNDS, root_age_seconds=24 * HOUR)),
            "vm-1", "adapter")
        self.assertEqual(plan.action, "none")
        plan = plan_of(self.assess(
            rep, bounds=replace(BOUNDS, root_age_seconds=HOUR),
            agents={"bureau": "externe"}), "vm-1", "adapter")
        self.assertEqual(plan.action, "create")
        self.assertEqual(plan.assignee, "bureau")
        self.assertTrue(plan.externe)

    def test_fingerprint_age_survives_a_new_release(self):
        # L'empreinte e date de A : elle manque B puis D ; l'âge court depuis
        # l'activation de B, pas depuis celle de D.
        rep = report({("vm-1", "helper"): obs(
            "v2.27.2", fingerprint="e" * 64)}, release=NEXT,
            older=(ACTIVE,) + OLDER)
        pair = pair_of(rep, "vm-1", "helper")
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertAlmostEqual(pair.age_s, 3 * HOUR)
        plan = plan_of(self.assess(
            rep, bounds=replace(BOUNDS, root_age_seconds=HOUR)),
            "vm-1", "helper")
        self.assertEqual(plan.action, "create")

    def test_reportable_server_never_gets_a_lot(self):
        rep = report({("srv", "runtime-serveur"): obs(C)})
        self.assertEqual(pair_of(rep, "srv", "runtime-serveur").state,
                         dc.BEHIND)
        plan = plan_of(self.assess(rep), "srv", "runtime-serveur")
        self.assertEqual(plan.action, "none")
        self.assertIn("reportable", plan.reason)
        # Même en ligne : un serveur sans root reste reportable (§14).
        plan = plan_of(self.assess(
            rep, {cd.source_for("srv", "runtime-serveur"): {
                "id": 8, "title": "x", "body": "y", "assignee": None,
                "state": "intake"}}), "srv", "runtime-serveur")
        self.assertEqual(plan.action, "refresh")

    def test_poste_offline_never_gets_a_lot(self):
        offline = [HOSTS[0], HOSTS[1], replace(HOSTS[2], online=False)]
        rep = report({("poste", "runtime-poste"): obs(C)}, hosts=offline)
        self.assertEqual(pair_of(rep, "poste", "runtime-poste").state,
                         dc.BEHIND)
        plan = plan_of(self.assess(rep), "poste", "runtime-poste")
        self.assertEqual(plan.action, "none")
        self.assertIn("éteint", plan.reason)
        online = [HOSTS[0], HOSTS[1], replace(HOSTS[2], online=True)]
        rep = report({("poste", "runtime-poste"): obs(C)}, hosts=online)
        plan = plan_of(self.assess(rep), "poste", "runtime-poste")
        self.assertEqual(plan.action, "create")

    def test_due_soon_goes_to_the_pilot(self):
        due = {("vm-1", "helper"): obs(
            "v2.27.3", fingerprint="9" * 64, expires_at=NOW + HOUR)}
        plan = plan_of(self.assess(report(due)), "vm-1", "helper")
        self.assertEqual(plan.action, "create")
        self.assertEqual(plan.assignee, "pilote")
        self.assertIn("échéance proche", plan.title)
        # Un lot déjà ouvert à l'exécutant repasse au pilote.
        lot = {"id": 7, "title": "ancien", "body": "ancien",
               "assignee": "bureau", "state": "intake"}
        plan = plan_of(self.assess(
            report(due), {cd.source_for("vm-1", "helper"): lot}),
            "vm-1", "helper")
        self.assertEqual(plan.action, "refresh")
        self.assertTrue(plan.reassign)
        self.assertEqual(plan.assignee, "pilote")

    def test_no_duplicate_while_open_and_update_on_new_release(self):
        source = cd.source_for("vm-1", "runtime")
        first = report({("vm-1", "runtime"): obs(C)})
        plan = plan_of(self.assess(first), "vm-1", "runtime")
        lot = {"id": 3, "title": plan.title, "body": plan.body,
               "assignee": plan.assignee, "state": "intake"}
        plan = plan_of(self.assess(first, {source: lot}), "vm-1", "runtime")
        self.assertEqual(plan.action, "none")
        # Une release suivante met à jour le même lot, sans nouvelle empreinte.
        later = report({("vm-1", "runtime"): obs(C)}, release=NEXT,
                       older=(ACTIVE,) + OLDER)
        plan = plan_of(self.assess(later, {source: lot}), "vm-1", "runtime")
        self.assertEqual(plan.action, "refresh")
        self.assertEqual(plan.source, source)
        self.assertIn("2.28.0", plan.title)

    def test_auto_close_only_on_confirmed_up_to_date(self):
        source = cd.source_for("vm-1", "runtime")
        lot = {"id": 4, "title": "x", "body": "y", "assignee": "pilote",
               "state": "intake"}
        up = report({("vm-1", "runtime"): obs(B)})
        plan = plan_of(self.assess(up, {source: lot}), "vm-1", "runtime")
        self.assertEqual(plan.action, "close")
        self.assertEqual(plan.lot, 4)
        self.assertIn("a-jour", plan.reason)
        # Non concluant : le lot reste ouvert, aucune clôture par défaut.
        unknown = report({("vm-1", "runtime"): obs("0123456789ab")})
        plan = plan_of(self.assess(unknown, {source: lot}), "vm-1", "runtime")
        self.assertEqual(plan.action, "none")

    def test_unstable_report_does_nothing(self):
        rep = report({("vm-1", "runtime"): obs(C)}, stable=False)
        self.assertEqual(self.assess(rep), [])
        self.assertEqual(cd.reconcile(FakeStore(), rep, BOUNDS,
                                      pilot="pilote"), [])

    def test_absent_bounds_do_nothing(self):
        rep = report({("vm-1", "runtime"): obs(C)})
        self.assertEqual(self.assess(rep, bounds=None), [])


class OwnershipTest(unittest.TestCase):
    """Une seule vue par paire : aucune bascule create/close entre deux vues."""

    def setUp(self):
        self.rep = report({("vm-1", "runtime"): obs(C),
                           ("vm-2", "runtime"): obs(C)}, hosts=TWO_AGENTS)

    def test_each_pair_has_exactly_one_owner(self):
        owners = {}
        for here in ("vm-1", "vm-2"):
            owned = cd.owned_hosts(self.rep, here)
            self.assertIn(here, owned)
            for pair in self.rep.pairs:
                if pair.host in owned:
                    owners.setdefault(pair.host, set()).add(here)
        self.assertEqual(set(owners), {"vm-1", "vm-2", "srv", "poste"})
        for host, holders in owners.items():
            self.assertEqual(len(holders), 1, host)

    def test_no_current_host_means_no_filter(self):
        # Sans hôte courant, aucune sonde locale n'est lue : tous les passages
        # voient la même preuve partagée, le filtre serait sans objet.
        self.assertIsNone(cd.owned_hosts(self.rep, ""))

    def test_non_agent_host_owns_only_itself(self):
        self.assertEqual(
            cd.owned_hosts(self.rep, "srv"), {"srv"})

    def test_unknown_host_without_reconciler_gets_one_owner(self):
        # Le worker de l'adaptateur publie un hôte hors séquence (kind None) :
        # il ne peut pas porter la minuterie, un seul agent le réconcilie.
        rep = report({("bureau-goal", "runtime"): obs(C)}, hosts=TWO_AGENTS)
        owners = [here for here in ("vm-1", "vm-2")
                  if "bureau-goal" in cd.owned_hosts(rep, here)]
        self.assertEqual(len(owners), 1)

    def test_divergent_views_never_open_then_close_the_same_pair(self):
        # vm-1 voit sa paire en retard par sa sonde locale : le lot s'ouvre.
        store = FakeStore()
        local_behind = report({("vm-1", "runtime"): obs(C),
                               ("vm-2", "runtime"): obs(C)},
                              hosts=TWO_AGENTS)
        actions = cd.reconcile(
            store, local_behind, BOUNDS, pilot="pilote",
            owned=cd.owned_hosts(local_behind, "vm-1"))
        self.assertEqual([a["action"] for a in actions], ["created"])
        source = cd.source_for("vm-1", "runtime")
        self.assertIsNotNone(store.open(source))

        # vm-2 lit la preuve partagée, qui dit vm-1 à jour : elle ne possède
        # pas cette paire et ne doit donc pas clore le lot de vm-1.
        shared_up = report({("vm-1", "runtime"): obs(B),
                            ("vm-2", "runtime"): obs(C)},
                           hosts=TWO_AGENTS)
        cd.reconcile(store, shared_up, BOUNDS, pilot="pilote",
                     owned=cd.owned_hosts(shared_up, "vm-2"))
        self.assertIsNotNone(store.open(source))
        self.assertNotIn(("close", 1), store.calls)

        # La vue locale de vm-1, elle, clôt sur un a-jour confirmé.
        local_up = report({("vm-1", "runtime"): obs(B),
                           ("vm-2", "runtime"): obs(C)},
                          hosts=TWO_AGENTS)
        cd.reconcile(store, local_up, BOUNDS, pilot="pilote",
                     owned=cd.owned_hosts(local_up, "vm-1"))
        self.assertEqual(store.lots[1]["state"], "closed")

        # L'alternance des deux vues ne rouvre rien : un lot par paire, jamais
        # de création/clôture en boucle.
        for _ in range(2):
            cd.reconcile(store, shared_up, BOUNDS, pilot="pilote",
                         owned=cd.owned_hosts(shared_up, "vm-2"))
            cd.reconcile(store, local_up, BOUNDS, pilot="pilote",
                         owned=cd.owned_hosts(local_up, "vm-1"))
        self.assertEqual(len(store.lots), 2)
        self.assertEqual(store.lots[1]["state"], "closed")


class FakeStore:
    """Un magasin de lots en mémoire : aucun accès base."""

    def __init__(self):
        self.lots = {}
        self.calls = []
        self.next_id = 1

    def open(self, source):
        for lot in self.lots.values():
            if lot["source"] == source and lot["state"] in cd.OCCUPIED_STATES:
                return dict(lot)
        return None

    def create(self, plan):
        lot = {"id": self.next_id, "source": plan.source,
               "title": plan.title, "body": plan.body,
               "assignee": plan.assignee, "state": "intake"}
        self.lots[lot["id"]] = lot
        self.next_id += 1
        self.calls.append(("create", lot["id"]))
        return dict(lot)

    def update(self, plan):
        lot = self.lots.get(int(plan.lot))
        if lot is None or lot["state"] not in cd.OCCUPIED_STATES:
            return None
        lot.update(title=plan.title, body=plan.body)
        self.calls.append(("update", lot["id"]))
        return dict(lot)

    def assign(self, plan):
        lot = self.lots[int(plan.lot)]
        lot["assignee"] = plan.assignee
        self.calls.append(("assign", lot["id"]))
        return dict(lot)

    def close(self, plan):
        lot = self.lots[int(plan.lot)]
        lot["state"] = "closed"
        lot["close_note"] = plan.reason
        self.calls.append(("close", lot["id"]))
        return dict(lot)


class ReconcileTest(unittest.TestCase):
    def test_reconcile_creates_refreshes_and_closes(self):
        store = FakeStore()
        first = report({("vm-1", "runtime"): obs(C)})
        actions = cd.reconcile(store, first, BOUNDS, pilot="pilote")
        self.assertEqual([a["action"] for a in actions], ["created"])
        source = cd.source_for("vm-1", "runtime")
        self.assertIsNotNone(store.open(source))
        self.assertEqual(store.calls, [("create", 1)])
        # Même décalage, nouvelle release : mise à jour, aucun doublon.
        later = report({("vm-1", "runtime"): obs(C)}, release=NEXT,
                       older=(ACTIVE,) + OLDER)
        actions = cd.reconcile(store, later, BOUNDS, pilot="pilote")
        self.assertEqual([a["action"] for a in actions], ["refreshed"])
        self.assertEqual(len(store.lots), 1)
        self.assertIn("2.28.0", store.lots[1]["title"])
        # La sonde satisfait la release active : clôture avec preuve.
        up = report({("vm-1", "runtime"): obs(D)}, release=NEXT,
                    older=(ACTIVE,) + OLDER)
        actions = cd.reconcile(store, up, BOUNDS, pilot="pilote")
        self.assertEqual([a["action"] for a in actions], ["closed"])
        self.assertEqual(store.lots[1]["state"], "closed")
        self.assertIn("a-jour", store.lots[1]["close_note"])

    def test_code_lot_up_to_date_is_left_to_its_merge(self):
        # #11638 : un lot livré qui porte une branche n'est jamais clos `done`
        # (work.close le refuse) ; la passe le laisse, sans erreur, et les
        # autres paires continuent.
        store = FakeStore()
        source = cd.source_for("vm-1", "runtime")
        store.lots[7] = {"id": 7, "source": source, "title": "x", "body": "y",
                         "assignee": "pilote", "state": "delivered",
                         "branch": "lot/7-rattrapage"}
        store.lots[8] = {"id": 8, "source": cd.source_for("vm-1", "adapter"),
                         "title": "x", "body": "y", "assignee": "pilote",
                         "state": "intake"}
        up = report({("vm-1", "runtime"): obs(B), ("vm-1", "adapter"): obs(B)})
        actions = cd.reconcile(store, up, BOUNDS, pilot="pilote")
        self.assertEqual([(a["component"], a["action"]) for a in actions],
                         [("adapter", "closed")])
        self.assertEqual(store.lots[7]["state"], "delivered")
        plan = plan_of(cd.assess(up, BOUNDS, open_lots={source: store.lots[7]},
                                 pilot="pilote"), "vm-1", "runtime")
        self.assertEqual(plan.action, "none")
        self.assertIn("branch lot/7-rattrapage", plan.reason)

    def test_dry_run_writes_nothing(self):
        store = FakeStore()
        first = report({("vm-1", "runtime"): obs(C)})
        actions = cd.reconcile(store, first, BOUNDS, pilot="pilote",
                               dry_run=True)
        self.assertEqual([a["action"] for a in actions], ["would-create"])
        self.assertEqual(store.calls, [])
        self.assertIsNone(store.open(cd.source_for("vm-1", "runtime")))

    def test_one_bad_lot_does_not_stop_the_others(self):
        class Refusing(FakeStore):
            def create(self, plan):
                if plan.component == "runtime":
                    raise RuntimeError("refus simulé")
                return super().create(plan)

        store = Refusing()
        rep = report({("vm-1", "runtime"): obs(C),
                      ("vm-1", "adapter"): obs(A)})
        actions = cd.reconcile(store, rep, replace(BOUNDS,
                                                   root_age_seconds=HOUR),
                               pilot="pilote")
        self.assertEqual([a["action"] for a in actions], ["created", "error"])

    def test_unreadable_open_lots_refuse_instead_of_duplicating(self):
        class Broken(FakeStore):
            def open(self, source):
                raise RuntimeError("lecture impossible")

        with self.assertRaises(cd.DriftError):
            cd.reconcile(Broken(), report({("vm-1", "runtime"): obs(C)}),
                         BOUNDS, pilot="pilote")


class WiringTest(unittest.TestCase):
    """Le point d'entrée lit les bornes du canon compilé, jamais un défaut."""

    def setUp(self):
        self.cfg = SimpleNamespace(project="ameesh")
        self.rep = report({("vm-1", "runtime"): obs(C)})

    def test_absent_block_is_observation_only(self):
        with patch.object(mechanics, "configured",
                          return_value=SimpleNamespace(deployed=None)), \
                patch.object(cd, "reconcile") as reconcile:
            outcome = cd.reconcile_from_db(object(), self.cfg, self.rep)
        self.assertIsNone(outcome["bounds"])
        self.assertIn("deployed", outcome["reason"])
        reconcile.assert_not_called()

    def test_present_block_uses_the_compiled_bounds_and_the_pilot(self):
        document = SimpleNamespace(deployed=BOUNDS)
        with patch.object(mechanics, "configured", return_value=document), \
                patch.object(cd, "pilot_of", return_value="pilote"), \
                patch.object(cd, "agents_of", return_value={"bureau": "externe"}), \
                patch.object(cd, "reconcile", return_value=[]) as reconcile:
            outcome = cd.reconcile_from_db(object(), self.cfg, self.rep,
                                           dry_run=True)
        self.assertEqual(outcome["bounds"], BOUNDS.to_dict())
        self.assertEqual(outcome["pilot"], "pilote")
        self.assertTrue(outcome["dry_run"])
        _store, _report, bounds = reconcile.call_args.args
        self.assertEqual(bounds, BOUNDS)
        self.assertEqual(reconcile.call_args.kwargs["pilot"], "pilote")

    def test_current_host_limits_the_gestures_to_its_view(self):
        document = SimpleNamespace(deployed=BOUNDS)
        cfg = SimpleNamespace(project="ameesh", host="vm-1")
        rep = report({("vm-1", "runtime"): obs(C)}, hosts=HOSTS)
        with patch.object(mechanics, "configured", return_value=document), \
                patch.object(cd, "pilot_of", return_value="pilote"), \
                patch.object(cd, "agents_of", return_value={}), \
                patch.object(cd, "reconcile", return_value=[]) as reconcile:
            outcome = cd.reconcile_from_db(object(), cfg, rep)
        # Seule VM d'agents de HOSTS : elle possède sa paire et les hôtes sans
        # réconciliateur propre (serveur, poste).
        self.assertEqual(set(outcome["owned"]), {"vm-1", "srv", "poste"})
        self.assertEqual(reconcile.call_args.kwargs["owned"],
                         {"vm-1", "srv", "poste"})

    def test_unknown_project_refuses_before_writing(self):
        document = SimpleNamespace(deployed=BOUNDS)
        cfg = SimpleNamespace(project="")
        with patch.object(mechanics, "configured", return_value=document), \
                patch.object(cd, "reconcile") as reconcile:
            with self.assertRaises(cd.DriftError):
                cd.reconcile_from_db(object(), cfg, self.rep)
        reconcile.assert_not_called()


class WakeCatchupTest(unittest.TestCase):
    """#10628 : aucun lot de retard au réveil d'un hôte burst avant la fin de
    son rattrapage (constat #10627 : lot P2 ouvert à OnBootSec sur la sonde
    locale encore à l'ancienne version)."""

    def test_waking_host_opens_no_lot_while_catching_up(self):
        store = FakeStore()
        rep = report({("vm-1", "runtime"): obs(C)})
        actions = cd.reconcile(store, rep, BOUNDS, pilot="pilote",
                               waking={"vm-1"})
        self.assertEqual(actions, [])
        self.assertEqual(store.calls, [])
        plan = plan_of(cd.assess(rep, BOUNDS, open_lots={}, pilot="pilote",
                                 waking={"vm-1"}), "vm-1", "runtime")
        self.assertEqual(plan.action, "none")
        self.assertIn("rattrapage de réveil", plan.reason)
        # Rattrapage fini (ou en échec) : la règle commune reprend.
        actions = cd.reconcile(store, rep, BOUNDS, pilot="pilote")
        self.assertEqual([a["action"] for a in actions], ["created"])

    def test_waking_host_keeps_an_open_lot_followed(self):
        store = FakeStore()
        rep = report({("vm-1", "runtime"): obs(C)})
        cd.reconcile(store, rep, BOUNDS, pilot="pilote")
        up = report({("vm-1", "runtime"): obs(B)})
        actions = cd.reconcile(store, up, BOUNDS, pilot="pilote",
                               waking={"vm-1"})
        self.assertEqual([a["action"] for a in actions], ["closed"])

    def wake(self, latest, target, run=None):
        from ameesh import release_cutoff, staging_wake, staging_watch
        cfg = SimpleNamespace(project="ameesh")
        with patch.object(staging_watch, "active_run",
                          return_value=run or {"state": "idle"}), \
                patch.object(release_cutoff, "staging_topology_of",
                          return_value=SimpleNamespace(hosts=("vm-1",))), \
                patch.object(staging_wake, "latest",
                             side_effect=lambda db, host: latest.get(host)), \
                patch.object(staging_wake, "current_target",
                             side_effect=lambda db, host, topology=None:
                             target.get(host)):
            return cd.waking_hosts(object(), cfg, {"vm-1", "vm-2"})

    def test_waking_hosts_reads_the_wake_journal_and_the_attestation(self):
        self.assertEqual(self.wake({"vm-1": {"state": "running", "sha": B}},
                                   {}), {"vm-1"})
        # Reporté burst, demande pas encore créée : rattrapage à venir.
        self.assertEqual(self.wake({}, {"vm-2": {"sha": B}}), {"vm-2"})
        # Rattrapage en échec pour cette preuve : la règle commune reprend.
        self.assertEqual(self.wake({"vm-2": {"state": "failed", "sha": B,
                                             "proof_event": 7}},
                                   {"vm-2": {"sha": B, "event_id": 7}}),
                         frozenset())
        # Même commit, nouvelle génération de preuve : l'échec précédent ne
        # la couvre pas (staging_wake.ensure_request, #10564).
        self.assertEqual(self.wake({"vm-2": {"state": "failed", "sha": B,
                                             "proof_event": 7}},
                                   {"vm-2": {"sha": B, "event_id": 9}}),
                         {"vm-2"})
        # Rattrapage fini : l'hôte n'est plus reporté.
        self.assertEqual(self.wake({"vm-1": {"state": "done", "sha": B}},
                                   {}), frozenset())

    def test_staging_pass_in_progress_on_the_host_is_the_catchup(self):
        # Passage staging ordinaire (sans demande wake) et dernière
        # attestation qui dit encore l'hôte actif : le passage rattrape.
        run = {"state": "active", "run": "r1", "sha": D,
               "hosts": {"vm-1": "installer"}}
        self.assertEqual(self.wake({}, {}, run), {"vm-1"})
        # Un passage qui ne nomme aucun hôte couvre toute la séquence.
        self.assertEqual(self.wake({}, {}, dict(run, hosts={})),
                         {"vm-1", "vm-2"})
        self.assertEqual(self.wake({}, {}, {"state": "unknown"}), frozenset())

    def test_unreadable_wake_state_holds_nothing(self):
        from ameesh import release_cutoff, staging_wake, staging_watch
        with patch.object(staging_watch, "active_run",
                          side_effect=RuntimeError("base")), \
                patch.object(release_cutoff, "staging_topology_of",
                          return_value=SimpleNamespace(hosts=("vm-1",))), \
                patch.object(staging_wake, "latest",
                             side_effect=RuntimeError("base")):
            self.assertEqual(cd.waking_hosts(object(), None, {"vm-1"}),
                             frozenset())

    def test_entry_point_passes_the_waking_hosts(self):
        document = SimpleNamespace(deployed=BOUNDS)
        cfg = SimpleNamespace(project="ameesh", host="vm-1")
        rep = report({("vm-1", "runtime"): obs(C)})
        with patch.object(mechanics, "configured", return_value=document), \
                patch.object(cd, "pilot_of", return_value="pilote"), \
                patch.object(cd, "agents_of", return_value={}), \
                patch.object(cd, "waking_hosts",
                             return_value=frozenset({"vm-1"})) as waking, \
                patch.object(cd, "reconcile", return_value=[]) as reconcile:
            outcome = cd.reconcile_from_db(object(), cfg, rep)
        self.assertEqual(waking.call_args.args[2], {"vm-1"})
        self.assertEqual(reconcile.call_args.kwargs["waking"], {"vm-1"})
        self.assertEqual(outcome["waking"], ["vm-1"])


class PeriodicPassTest(unittest.TestCase):
    """Le passage n'est pas qu'une option manuelle : une minuterie le porte."""

    REPO = pathlib.Path(__file__).resolve().parent.parent

    def test_service_runs_the_probe_reconciliation(self):
        service = (self.REPO / "deploy" / "systemd"
                   / "ameesh-staging-components.service").read_text()
        self.assertIn("Type=oneshot", service)
        self.assertIn("staging-components --reconcile", service)
        # Unité UTILISATEUR d'une VM d'agents (§14) : le venv de l'hôte, jamais
        # celui du serveur reportable.
        self.assertIn("%h/.local/share/ameesh/venv/bin/ameesh", service)
        self.assertNotIn("User=ameesh", service)
        self.assertIn("TimeoutStartSec=", service)

    def test_timer_runs_the_service_periodically(self):
        timer = (self.REPO / "deploy" / "systemd"
                 / "ameesh-staging-components.timer").read_text()
        self.assertIn("OnUnitActiveSec=", timer)
        self.assertIn("Unit=ameesh-staging-components.service", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("WantedBy=timers.target", timer)

    def test_agents_install_enables_the_timer(self):
        # Le passage doit être effectif sur une VM d'agents requise, pas
        # dépendre du serveur sans root reportable (#10438, verdict cx2).
        script = (self.REPO / "deploy" / "mise-a-jour" / "vm.sh").read_text()
        self.assertIn("installer_reconciliation_agents() {", script)
        self.assertIn('if ! installer_reconciliation_agents "$court"', script)
        self.assertIn("deploy/systemd/ameesh-staging-components.service", script)
        self.assertIn("deploy/systemd/ameesh-staging-components.timer", script)
        self.assertIn("systemctl --user enable --now ameesh-staging-components.timer",
                      script)
        self.assertNotIn("deploy/serveur/ameesh-staging-components", script)


if __name__ == "__main__":
    unittest.main()
