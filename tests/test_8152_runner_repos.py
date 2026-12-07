# SPDX-License-Identifier: AGPL-3.0-only
"""#8152 — coût d'un exécuteur au repos au-delà de 45 agents (manaty/ameesh#6379).

Constat Contoso (1.61.0, 128 agents au repos) : 0,4 cœur et 80 à 100 requêtes/s
sans tour. Au-delà de 45 agents, le pas plafonné à 45 s refait croître les
passes avec le nombre d'agents (2,8 passes/s à 128) ; chaque passe relisait
`schema_non_additive_migrations` et appelait `ameesh_resolve_agent_name`
quatre fois pour le même nom. Banc local (10 agents, pilote psql) : 19,7
requêtes par passe avant ce lot, 14,6 après.

Témoins :

* l'hôte règle le débit de repos (`AMEESH_IDLE_PASSES_PER_S`), à toute
  taille : ni plafond de 45 s ni tiers du bail, sauf `AMEESH_IDLE_POLL_MAX` ;
  sans réglage, le pas est inchangé ; #8168 : le plafond seul lève aussi le
  tiers du bail ;
* la passe garde les noms primaires lus du registre : `resolve` ne refait pas
  la requête dans la passe, et l'oublie après ; #8168 : `registry.get` relit
  un primaire confirmé sans le résolveur SQL ;
* une passe au repos réelle (base de test) ne relit pas le marqueur de schéma
  (partagé 5 s, #5980) et ne paie qu'au plus une résolution du nom par passe.
"""
from __future__ import annotations

import dataclasses
import os
import re
import threading
import time
import types
import unittest
from unittest import mock

from ameesh import agent_names, config as config_mod, db as db_mod, migrations, registry
from ameesh.runner import AgentWorker, Runner

from . import EMPTY_CONFIG
from .support import PgTestCase, scaled


def _runner(agents: int, *, rate: float = 0.0, cap: float = 0.0,
            poll: float = 5.0) -> Runner:
    runner = Runner.__new__(Runner)
    runner.poll = poll
    runner.lock = threading.Lock()
    runner.workers = {"a%03d" % i: object() for i in range(agents)}
    runner.listener = object()
    runner.cfg = types.SimpleNamespace(idle_passes_per_s=rate, idle_poll_max=cap)
    return runner


class DebitDeRepos(unittest.TestCase):
    def test_sans_reglage_le_pas_est_inchange(self):
        self.assertEqual(_runner(30).idle_poll(), 30.0)
        self.assertEqual(_runner(128).idle_poll(), Runner.IDLE_POLL_MAX_S)
        self.assertFalse(_runner(128).idle_pace_set())

    def test_le_debit_de_l_hote_vaut_au_dela_de_45_agents(self):
        runner = _runner(128, rate=0.2)
        self.assertTrue(runner.idle_pace_set())
        self.assertAlmostEqual(runner.idle_poll(), 640.0)
        # l'exécuteur entier : au plus le débit réglé
        self.assertAlmostEqual(128 / runner.idle_poll(), 0.2)

    def test_plafond_de_l_hote(self):
        self.assertEqual(_runner(128, rate=0.2, cap=120.0).idle_poll(), 120.0)
        self.assertEqual(_runner(128, cap=30.0).idle_poll(), 30.0)

    def test_poll_reste_le_plancher(self):
        self.assertEqual(_runner(2, rate=10.0).idle_poll(), 5.0)

    def test_la_config_relue_s_applique(self):
        runner = _runner(128)
        runner.cfg = types.SimpleNamespace(idle_passes_per_s=1.0, idle_poll_max=0.0)
        self.assertEqual(runner.idle_poll(), 128.0)

    def _worker(self, runner, ttl: float) -> AgentWorker:
        worker = AgentWorker.__new__(AgentWorker)
        worker.runner = runner
        patcher = mock.patch.object(AgentWorker, "lease_ttl",
                                    new_callable=mock.PropertyMock, return_value=ttl)
        patcher.start()
        self.addCleanup(patcher.stop)
        return worker

    def test_tiers_du_bail_leve_seulement_par_le_reglage(self):
        self.assertEqual(self._worker(_runner(128), 180)._idle_wait(), 45.0)

    def test_tiers_du_bail_court(self):
        self.assertEqual(self._worker(_runner(128), 90)._idle_wait(), 30.0)

    def test_debit_regle_sans_tiers_du_bail(self):
        # le battement renouvelle seul (#5806) : le débit réglé n'est pas
        # ramené au tiers du bail
        self.assertAlmostEqual(self._worker(_runner(128, rate=0.2), 180)._idle_wait(), 640.0)

    def test_plafond_seul_leve_le_tiers_du_bail(self):
        # #8168 (N2 de #8152) : AMEESH_IDLE_POLL_MAX seul n'est plus ramené au
        # tiers du bail ; le battement renouvelle seul (#5806).
        runner = _runner(128, cap=120.0)
        self.assertTrue(runner.idle_pace_set())
        self.assertEqual(runner.idle_poll(), 120.0)
        self.assertEqual(self._worker(runner, 180)._idle_wait(), 120.0)

    def test_plafond_seul_sous_le_tiers_reste_le_plafond(self):
        self.assertEqual(self._worker(_runner(128, cap=10.0), 180)._idle_wait(), 10.0)

    def test_doublure_sans_reglage(self):
        worker = self._worker(types.SimpleNamespace(poll=3.0), 180)
        self.assertEqual(worker._idle_wait(), 3.0)


class _Horloge:
    """Horloge simulée (#2600) : le temps n'avance que par les attentes."""

    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def monotonic(self):
        return self.t


class _Reveil:
    """`wake` simulé : chaque attente avance l'horloge de son délai ; le
    battement (si actif) repousse l'échéance du bail ; `apres` attentes, un
    réveil ou un drapeau tombe."""

    def __init__(self, worker, horloge, *, battement=True, apres=None, effet=None):
        self.worker, self.horloge = worker, horloge
        self.battement, self.apres, self.effet = battement, apres, effet
        self.attentes = []

    def wait(self, timeout=None):
        self.attentes.append(timeout)
        if self.apres is not None and len(self.attentes) > self.apres:
            return True  # réveil (NOTIFY) arrivé pendant cette attente
        self.horloge.t += timeout
        if self.battement:
            self.worker.lease_deadline = self.horloge.t + self.worker.lease_ttl
        if self.effet is not None and len(self.attentes) == 1:
            self.effet()
        return False


class AttenteMalgreLesRenouvellements(unittest.TestCase):
    """B impl-11 : le pas réglé est tenu même s'il dépasse le bail."""

    TTL = 180.0

    def _worker(self, **reveil):
        worker = AgentWorker.__new__(AgentWorker)
        worker.runner = types.SimpleNamespace(stop=threading.Event(),
                                              draining=threading.Event())
        worker.stopping, worker.lease_lost = threading.Event(), threading.Event()
        worker.clock = _Horloge()
        worker.lease_deadline = worker.clock.t + self.TTL
        patcher = mock.patch.object(AgentWorker, "lease_ttl",
                                    new_callable=mock.PropertyMock, return_value=self.TTL)
        patcher.start()
        self.addCleanup(patcher.stop)
        worker.wake = _Reveil(worker, worker.clock, **reveil)
        return worker

    def test_le_pas_entier_malgre_un_bail_plus_court(self):
        # 128 agents à 0,2 passe/s : 640 s, bail de 180 s renouvelé
        worker = self._worker()
        self.assertFalse(worker._idle_sleep(640.0))
        attentes = worker.wake.attentes
        self.assertAlmostEqual(sum(attentes), 640.0)
        self.assertTrue(all(a <= self.TTL / 3 for a in attentes), attentes)
        self.assertEqual(len(attentes), 11)  # tranches sans requête, une passe

    def test_un_reveil_interrompt(self):
        worker = self._worker(apres=1)
        self.assertTrue(worker._idle_sleep(640.0))
        self.assertEqual(len(worker.wake.attentes), 2)

    def test_bail_echu_sans_battement(self):
        worker = self._worker(battement=False)
        self.assertFalse(worker._idle_sleep(640.0))
        # l'attente s'arrête à l'échéance du bail : la passe la traite
        self.assertAlmostEqual(sum(worker.wake.attentes), self.TTL)

    def test_arret_drainage_perte_de_bail(self):
        for drapeau in ("stop", "draining", "lease_lost", "stopping"):
            worker = self._worker()
            event = (getattr(worker.runner, drapeau) if drapeau in ("stop", "draining")
                     else getattr(worker, drapeau))
            worker.wake.effet = event.set
            self.assertFalse(worker._idle_sleep(640.0), drapeau)
            self.assertEqual(len(worker.wake.attentes), 1, drapeau)


class ConfigDuDebit(unittest.TestCase):
    def _load(self, **env):
        return config_mod.load(env=dict(env, AMEESH_CONFIG=EMPTY_CONFIG))

    def test_defaut(self):
        cfg = self._load()
        self.assertEqual((cfg.idle_passes_per_s, cfg.idle_poll_max), (0.0, 0.0))

    def test_reglage(self):
        cfg = self._load(AMEESH_IDLE_PASSES_PER_S="0.25", AMEESH_IDLE_POLL_MAX="300")
        self.assertEqual((cfg.idle_passes_per_s, cfg.idle_poll_max), (0.25, 300.0))

    def test_valeur_illisible_ou_nulle_garde_le_defaut(self):
        for value in ("abc", "0", "-1", "nan", "inf"):
            cfg = self._load(AMEESH_IDLE_PASSES_PER_S=value, AMEESH_IDLE_POLL_MAX=value)
            self.assertEqual((cfg.idle_passes_per_s, cfg.idle_poll_max), (0.0, 0.0), value)


class ResolutionDansLaPasse(unittest.TestCase):
    def _db(self):
        agents = mock.Mock()
        agents.resolve_name.side_effect = lambda name, operation: name
        return agents

    def test_le_primaire_lu_sert_la_passe(self):
        agents = self._db()
        with mock.patch.object(agent_names.storage, "of",
                               return_value=types.SimpleNamespace(agents=agents)):
            with agent_names.pass_scope():
                agent_names.note_row({"name": "orch"})
                for _ in range(4):
                    self.assertEqual(agent_names.resolve("orch", db=object()), "orch")
                self.assertEqual(agents.resolve_name.call_count, 0)
                # un autre nom n'est pas confirmé
                agent_names.resolve("autre", db=object())
                self.assertEqual(agents.resolve_name.call_count, 1)
            # hors passe : la requête revient (un renommage est vu)
            agent_names.resolve("orch", db=object())
            self.assertEqual(agents.resolve_name.call_count, 2)

    def test_hors_passe_note_row_ne_retient_rien(self):
        agent_names.note_row({"name": "orch"})
        self.assertIsNone(agent_names._PASS_PRIMARIES.get())

    def test_propre_au_fil(self):
        seen = []
        with agent_names.pass_scope():
            agent_names.note_row({"name": "orch"})
            thread = threading.Thread(
                target=lambda: seen.append(agent_names._PASS_PRIMARIES.get()))
            thread.start()
            thread.join()
        self.assertEqual(seen, [None])

    def test_registry_get_confirme_le_primaire(self):
        store = types.SimpleNamespace(agents=mock.Mock())
        store.agents.get.return_value = {"name": "orch"}
        with mock.patch.object(registry.storage, "of", return_value=store):
            with agent_names.pass_scope():
                registry.get(object(), "ancien-nom")
                self.assertEqual(agent_names._PASS_PRIMARIES.get(), {"orch"})

    def test_registry_get_relit_sans_resolveur_apres_le_primaire(self):
        """#8168 (N3 de #8152) : le primaire confirmé de la passe se relit
        directement ; un nom inconnu de la passe repasse par le résolveur."""
        store = types.SimpleNamespace(agents=mock.Mock())
        store.agents.get.return_value = {"name": "orch"}
        store.agents.get_exact.return_value = {"name": "orch"}
        with mock.patch.object(registry.storage, "of", return_value=store):
            with agent_names.pass_scope():
                registry.get(object(), "orch")
                registry.get(object(), "orch")
                registry.get(object(), "inconnu")
        self.assertEqual(store.agents.get.call_args_list,
                         [mock.call("orch"), mock.call("inconnu")])
        self.assertEqual(store.agents.get_exact.call_args_list, [mock.call("orch")])

    def test_registry_get_hors_passe_resout(self):
        store = types.SimpleNamespace(agents=mock.Mock())
        store.agents.get.return_value = {"name": "orch"}
        with mock.patch.object(registry.storage, "of", return_value=store):
            registry.get(object(), "orch")
        self.assertEqual(store.agents.get.call_args_list, [mock.call("orch")])


_RESOLVE = re.compile(r"ameesh_resolve_agent_name\(")


class PasseAuReposReelle(PgTestCase):
    """Une passe au repos réelle : ni marqueur de schéma, et au plus une
    résolution du nom par passe (#8168 : le reste vient du primaire lu)."""

    def test_passe_au_repos(self):
        name = "repos8152"
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, "claude", cwd=cwd)
        runner = Runner(self.cfg, self.db)
        runner.poll = 1.0  # sans écoute : une passe par seconde
        lease = registry.claim(self.db, name, runner.runner_id, 180)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        runner.workers[name] = worker
        passes = []
        enough = threading.Event()
        statements = []
        original_pick = AgentWorker._pick_for_turn
        original_trip = db_mod.TRACE.trip

        def pick(self_):
            passes.append(1)
            if len(passes) >= 4:
                enough.set()
            return original_pick(self_)

        def trip(sql=""):
            original_trip(sql)
            if threading.current_thread() is worker:
                statements.append((len(passes), " ".join(str(sql).split())))

        # #8346 : l'horloge d'admission est figée (TTL d'une heure) : le témoin
        # porte sur le partage, pas sur la durée des passes. Avec le TTL réel
        # de 5 s, trois passes ralenties par la charge de la CI (> 5 s) relisaient
        # le marqueur à bon droit (« 2 not ≤ 1 », nocturne du 27/11).
        with mock.patch.object(AgentWorker, "_pick_for_turn", pick), \
                mock.patch.object(db_mod.TRACE, "trip", trip), \
                mock.patch.object(migrations, "WRITER_ADMISSION_TTL_S", 3600.0):
            self._forget_admissions()
            self.addCleanup(self._forget_admissions)
            worker.start()
            try:
                self.assertTrue(enough.wait(scaled(60)), "four idle passes expected")
            finally:
                runner.stop.set()
                worker.stopping.set()
                worker.wake.set()
                worker.join(30)
        # après la première passe (admission initiale), sur les passes 2 à 4
        steady = [sql for n, sql in statements if 1 <= n < 4]
        self.assertTrue(steady)
        self.assertLessEqual(
            sum("schema_non_additive_migrations" in sql for sql in steady), 1,
            "the idle pass shares the runner's schema admission (5 s)")
        # #8168 : le motif voit désormais le résolveur de `registry.get` (sous
        # forme de sous-requête) ; au plus la première lecture de chaque passe
        # le paie, les suivantes lisent le primaire confirmé.
        par_passe = {}
        for n, sql in statements:
            if 1 <= n < 4 and _RESOLVE.search(sql):
                par_passe[n] = par_passe.get(n, 0) + 1
        self.assertTrue(par_passe, "the pattern must see registry.get's resolver")
        self.assertTrue(all(count <= 1 for count in par_passe.values()), par_passe)

    def _forget_admissions(self):
        """Aucun succès d'une heure ne survit au témoin (cache du processus)."""
        with migrations._WRITER_ADMISSION_LOCK:
            for key in [k for k in migrations._WRITER_ADMISSIONS
                        if k[2] == self.cfg.schema]:
                migrations._WRITER_ADMISSIONS.pop(key, None)

    def test_debit_regle_tenu_par_la_boucle_reelle(self):
        """B impl-11 : bail de 3 s renouvelé par le vrai battement, pas réglé à
        100 s : une seule passe en 8 s (avant : une passe par bail au moins).

        #8346 : le bail suit `scaled` ; le fil du worker renouvelle au tiers
        restant, et 1 s ne couvrait pas un renouvellement sous la charge de la
        nocturne psql (bail perdu, « None != runner »). L'attente reste bien
        en deçà du pas réglé (100 s) : une seule passe."""
        name = "debit8152"
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, "claude", cwd=cwd)
        ttl = scaled(3.0)
        cfg = dataclasses.replace(self.cfg, idle_passes_per_s=0.01, lease_ttl=ttl)
        runner = Runner(cfg, self.db)
        runner.poll = 1.0
        runner.listener = object()  # écoute établie : le pas réglé s'applique
        lease = registry.claim(self.db, name, runner.runner_id, int(ttl))
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        runner.workers[name] = worker
        passes = []
        premiere = threading.Event()
        original_pick = AgentWorker._pick_for_turn

        def pick(self_):
            passes.append(1)
            premiere.set()
            return original_pick(self_)

        with mock.patch.object(AgentWorker, "_pick_for_turn", pick):
            worker.start()
            try:
                self.assertTrue(premiere.wait(scaled(60)), "first idle pass expected")
                # plus de deux baux après la première passe : avant le
                # correctif, au moins une passe de plus
                time.sleep(2 * ttl + 2)
                vivant = registry.get(self.db, name)
            finally:
                runner.stop.set()
                worker.stopping.set()
                worker.wake.set()
                worker.join(30)
                runner.listener = None
        self.assertEqual(len(passes), 1, passes)
        # le bail a bien été renouvelé pendant l'attente (battement)
        self.assertEqual(vivant.get("lease_owner"), runner.runner_id)


if __name__ == "__main__":
    unittest.main()
