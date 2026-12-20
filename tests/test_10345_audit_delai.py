# SPDX-License-Identifier: AGPL-3.0-only
"""#10345 : un délai client au rejeu d'un contrat de rôle n'est pas un refus.

Le staging 2.18.0 s'est arrêté à 03:46Z sur « contrat de role refuse par
l'audit apres les migrations » (staging.sh, rc 7) alors que la cause était
`role-roadmap-portfolio.sql : psql: client timeout exceeded (35.0s)` sous
pression (charge 1 min 17,88 sur AG2). Aucun droit n'avait dérivé : le message
a lancé une fausse piste de dérive de GRANT.

Ce témoin vérifie que :

* un délai client est rejoué une fois avec une borne serveur plus longue, et
  le rejeu passe s'il répond (installation possible) ;
* deux délais rendent « audit non concluante : délai », jamais « refusé » ;
* un vrai refus d'audit arrête toujours, sans nouvel essai ;
* le refus prime sur le non-concluant quand plusieurs contrats sont rejoués ;
* la séquence staging et poste.sh séparent les codes 7 (refus), 8 (délai) et
  9 (outil/base indisponible), avec un message propre.
"""
from __future__ import annotations

import dataclasses
import os
import subprocess
import unittest
from unittest import mock

from ameesh import db as db_mod, droits_roles

from .support import REPO

STAGING = os.path.join(REPO, "deploy", "mise-a-jour", "staging.sh")
POSTE = os.path.join(REPO, "deploy", "mise-a-jour", "poste.sh")
SQL = os.path.join(REPO, "deploy", "sql")
ITEM = next(item for item in droits_roles.REPLAYS
            if item.role_script == "role-roadmap-portfolio.sql")
TIMEOUT = "psql: client timeout exceeded (35.0s), query aborted"


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as stream:
        return stream.read()


@dataclasses.dataclass
class _Cfg:
    """Le minimum de Config que `_attempt` lit ou remplace."""

    statement_timeout_ms: float = 30000.0


class _FakeDriver:
    """Pilote psql simulé : une issue par tentative, cfgs conservées."""

    outcomes: list[str] = []
    cfgs: list = []

    def __init__(self, cfg):
        type(self).cfgs.append(cfg)
        if type(self).outcomes and type(self).outcomes[0] == "init-unavailable":
            type(self).outcomes.pop(0)
            raise db_mod.Unavailable("psql not found in PATH")

    def _run(self, args):
        outcome = type(self).outcomes.pop(0)
        if outcome == "timeout":
            raise db_mod.ClientTimeout(TIMEOUT)
        if outcome == "unavailable":
            raise db_mod.Unavailable("psql could not start: boom")
        if outcome == "server-timeout":
            # #10901 : sortie réelle du journal AG2 03:45:14Z, psql verbose
            return subprocess.CompletedProcess(
                args=args, returncode=3, stdout="",
                stderr="psql:role-roadmap-portfolio.sql:14: ERROR:  57014: "
                       "canceling statement due to statement timeout\n"
                       "LOCATION:  ProcessInterrupts, postgres.c:3365\n")
        if outcome == "lock-timeout":
            return subprocess.CompletedProcess(
                args=args, returncode=3, stdout="",
                stderr="psql:role-roadmap-portfolio.sql:14: ERREUR:  55P03: "
                       "annulation de la requête à cause du délai d'attente du verrou\n")
        if outcome == "refusal-verbose":
            return subprocess.CompletedProcess(
                args=args, returncode=3, stdout="",
                stderr="psql:role-roadmap-portfolio.sql:30: ERROR:  P0001: "
                       "missing SELECT on roadmap_portfolios.owner\n")
        if outcome == "refusal":
            return subprocess.CompletedProcess(
                args=args, returncode=3, stdout="",
                stderr="ERROR: missing SELECT on roadmap_portfolios.owner\n")
        return subprocess.CompletedProcess(
            args=args, returncode=0,
            stdout="roadmap-portfolio: table access policies active", stderr="")

    def close(self) -> None:
        pass


class DelaiRejeuTest(unittest.TestCase):
    """Le contrat est rejoué une fois au délai, et nommé non concluant ensuite."""

    def setUp(self) -> None:
        _FakeDriver.outcomes = []
        _FakeDriver.cfgs = []
        patcher = mock.patch.object(droits_roles.db_mod, "PsqlDriver", _FakeDriver)
        patcher.start()
        self.addCleanup(patcher.stop)

    def replay(self, *outcomes: str, **options):
        _FakeDriver.outcomes = list(outcomes)
        # cfg factice : statement_timeout_ms porte la borne, comme la vraie.
        return droits_roles.replay(_Cfg(), SQL, ITEM, retry_pause=0, **options)

    def test_delai_puis_succes_rejoue_avec_une_borne_plus_longue(self):
        code, verdict = self.replay("timeout", "ok")
        self.assertEqual(code, 0, verdict)
        self.assertEqual(len(_FakeDriver.cfgs), 2, "deux tentatives attendues")
        self.assertGreater(_FakeDriver.cfgs[1].statement_timeout_ms,
                           _FakeDriver.cfgs[0].statement_timeout_ms)
        self.assertIn("second essai", verdict)
        # le premier essai reste une borne de 30 s : le succès du second suffit
        self.assertEqual(_FakeDriver.cfgs[0].statement_timeout_ms, 30000.0)

    def test_deux_delais_rendent_audit_non_concluante(self):
        code, verdict = self.replay("timeout", "timeout")
        self.assertEqual(code, 3, verdict)
        self.assertIn("audit non concluante", verdict)
        self.assertIn("délai", verdict)
        self.assertIn("deux essais", verdict)
        self.assertNotIn("refuse", verdict)

    def test_le_second_essai_peut_revenir_a_la_borne_demandee(self):
        code, verdict = self.replay("timeout", "ok", retry_timeout_ms=120000)
        self.assertEqual(code, 0, verdict)
        self.assertEqual(_FakeDriver.cfgs[1].statement_timeout_ms, 120000)

    def test_un_refus_reel_n_est_pas_rejoue(self):
        code, verdict = self.replay("refusal")
        self.assertEqual(code, 1, verdict)
        self.assertIn("refuse", verdict)
        self.assertEqual(len(_FakeDriver.cfgs), 1,
                         "un refus de droit ne se rejoue pas")

    def test_outil_indisponible_n_est_pas_rejoue(self):
        code, verdict = self.replay("init-unavailable")
        self.assertEqual(code, 2, verdict)
        self.assertEqual(len(_FakeDriver.cfgs), 1, "un seul essai")

        _FakeDriver.cfgs = []
        code, verdict = self.replay("unavailable")
        self.assertEqual(code, 2, verdict)
        self.assertEqual(len(_FakeDriver.cfgs), 1, "un seul essai")

    def test_main_refus_prime_sur_un_delai(self):
        codes = {"role-executor.sql": 3, "role-roadmap-portfolio.sql": 1}

        def faux_replay(cfg, sql_dir, item):
            return codes[item.role_script], "verdict " + item.role_script

        with mock.patch.object(droits_roles, "replay", side_effect=faux_replay), \
                mock.patch.object(droits_roles.config, "load", return_value=object()):
            code = droits_roles.main(["--sql-dir", SQL, "--only", "role-executor.sql",
                                      "--only", "role-roadmap-portfolio.sql"])
        self.assertEqual(code, 1)

    def test_main_delai_seul_rend_trois(self):
        with mock.patch.object(droits_roles, "replay",
                               return_value=(3, "audit non concluante : délai")), \
                mock.patch.object(droits_roles.config, "load", return_value=object()):
            code = droits_roles.main(["--sql-dir", SQL, "--only", "role-executor.sql"])
        self.assertEqual(code, 3)


class DelaiServeurTest(unittest.TestCase):
    """#10901 : un délai serveur (57014, 55P03) sur rc=3 n'est pas un refus."""

    setUp = DelaiRejeuTest.setUp
    replay = DelaiRejeuTest.replay

    def test_statement_timeout_puis_succes(self):
        code, verdict = self.replay("server-timeout", "ok")
        self.assertEqual(code, 0, verdict)
        self.assertEqual(len(_FakeDriver.cfgs), 2)
        self.assertGreaterEqual(_FakeDriver.cfgs[1].statement_timeout_ms, 60000.0)

    def test_deux_statement_timeouts_rendent_non_concluant(self):
        code, verdict = self.replay("server-timeout", "server-timeout")
        self.assertEqual(code, droits_roles.NON_CONCLUSIVE, verdict)
        self.assertIn("audit non concluante", verdict)
        self.assertIn("57014", verdict)
        self.assertNotIn("refuse", verdict)

    def test_lock_timeout_en_locale_traduite(self):
        code, verdict = self.replay("lock-timeout", "lock-timeout")
        self.assertEqual(code, droits_roles.NON_CONCLUSIVE, verdict)
        self.assertIn("55P03", verdict)

    def test_refus_verbose_reste_un_refus(self):
        code, verdict = self.replay("refusal-verbose")
        self.assertEqual(code, droits_roles.REFUSED, verdict)
        self.assertEqual(len(_FakeDriver.cfgs), 1)

    def test_delai_serveur_puis_refus_rend_le_refus(self):
        code, verdict = self.replay("server-timeout", "refusal")
        self.assertEqual(code, droits_roles.REFUSED, verdict)


class PsqlClientTimeoutTest(unittest.TestCase):
    """Le pilote psql lève `ClientTimeout`, que `replay` sait nommer."""

    def test_le_pilote_leve_client_timeout(self):
        driver = object.__new__(db_mod.PsqlDriver)
        driver._args = ["sleep", "5"]
        driver.env = dict(os.environ)
        driver._client_timeout = 0.1
        with self.assertRaises(db_mod.ClientTimeout) as caught:
            driver._run([])
        self.assertIn("client timeout exceeded", str(caught.exception))
        # la sous-classe reste attrapée par les `except Unavailable` existants
        self.assertIsInstance(caught.exception, db_mod.Unavailable)


class SequenceTest(unittest.TestCase):
    """La séquence distingue refus, délai et indisponibilité, avant installation."""

    def setUp(self) -> None:
        self.staging = _read(STAGING)
        self.poste = _read(POSTE)

    def remote(self) -> str:
        debut = self.staging.index("migrer_depuis_vm() {")
        body = self.staging[self.staging.index("<<'REMOTE'\n", debut):]
        return body[:body.index("\nREMOTE\n")]

    def test_staging_traduit_les_trois_codes(self):
        remote = self.remote()
        self.assertIn('-m ameesh.droits_roles --sql-dir "$d/deploy/sql" || {', remote)
        self.assertIn("1) exit 7 ;;", remote)
        self.assertIn("3) exit 8 ;;", remote)
        self.assertIn("*) exit 9 ;;", remote)

    def test_staging_nomme_le_delai_avant_l_installation(self):
        refus = self.staging.index('elif [ "$rc_migrer" = 8 ]')
        self.assertLess(refus, self.staging.index("# --- sequence par hote"))
        bloc = self.staging[refus:self.staging.index('elif [ "$rc_migrer" != 0 ]', refus)]
        self.assertIn("audit non concluante", bloc)
        self.assertIn("délai", bloc)
        self.assertIn("exit 1", bloc)
        # l'indisponibilité a aussi son message, distinct du délai
        indispo = self.staging.index('elif [ "$rc_migrer" = 9 ]')
        bloc9 = self.staging[indispo:self.staging.index('elif [ "$rc_migrer" != 0 ]', indispo)]
        self.assertIn("non concluante", bloc9)
        self.assertIn("exit 1", bloc9)

    def test_poste_distingue_le_non_concluant_du_refus(self):
        self.assertIn('roles_non_concluante=$rc_roles', self.poste)
        self.assertIn('if [ "$roles_non_concluante" = 3 ]', self.poste)
        self.assertIn("non concluante : délai", self.poste)
        # le refus garde son message et son arrêt
        self.assertIn("contrats de rôle refusés par l'audit", self.poste)

    def test_le_module_documente_les_codes(self):
        doc = droits_roles.__doc__ or ""
        self.assertIn("3 the audit did not conclude", doc)
        self.assertIn("A refusal wins", doc)


if __name__ == "__main__":
    unittest.main()
