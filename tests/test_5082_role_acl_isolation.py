# SPDX-License-Identifier: AGPL-3.0-only
"""Le verrou des contrats couvre la classe et se libère au cleanup."""
import ast
import pathlib
import unittest

from .role_acl import ADMIN_DATABASES, serialize_module_writers, serialize_role_acl
from .support import PgTestCase


def lock_holders(db, database, nom="ameesh-test-role-public-acl") -> list[int]:
    """Porteurs du verrou dans `database` (le verrou est propre à une base)."""
    return [row["pid"] for row in db.query(
        "SELECT l.pid FROM pg_locks l JOIN pg_database d ON l.database = d.oid "
        "WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1 "
        "AND d.datname = %s "
        "AND (l.classid::bigint << 32 | l.objid::bigint) = "
        "hashtextextended(%s, 0)", (database, nom))]


class RoleAclIsolationTest(PgTestCase):
    def test_lock_survives_statements_and_setup_failure(self):
        class Fixture:
            cfg = self.cfg
            cleanups = []

            @classmethod
            def addClassCleanup(cls, cleanup):
                cls.cleanups.append(cleanup)

        probe = self.connect()
        self.addCleanup(probe.close)
        try:
            with self.assertRaisesRegex(RuntimeError, "échec simulé"):
                guard = serialize_role_acl(Fixture)
                # Les scripts sont lancés sur d'autres connexions ; une requête
                # terminée sur la connexion de classe ne doit pas lever la garde.
                self.db.query("SELECT 1")
                self.assertIn(guard.pid, lock_holders(probe, guard.database))
                raise RuntimeError("échec simulé de setUpClass")
        finally:
            for cleanup in reversed(Fixture.cleanups):
                cleanup()
        # Pas de nouvel essai de verrou : une autre classe en file le prend
        # dès la libération, seule compte la session de cette garde.
        self.assertNotIn(guard.pid, lock_holders(probe, guard.database))

    def test_module_writers_guard_is_taken_on_common_admin_database(self):
        """#11293 : le verrou des rôles figés vaut pour toute la grappe.

        `ameesh_canon_sync` est global à la grappe : deux workers aux bases
        jetables différentes (#6803) ne se sérialisent que si le verrou est
        pris sur la base d'administration commune (#8481).
        """
        class Fixture:
            cfg = self.cfg
            cleanups = []

            @classmethod
            def addClassCleanup(cls, cleanup):
                cls.cleanups.append(cleanup)

        probe = self.connect()
        self.addCleanup(probe.close)
        try:
            guard = serialize_module_writers(Fixture)
            self.assertIn(guard.database, ADMIN_DATABASES)
            self.assertIn(guard.pid, lock_holders(
                probe, guard.database, "ameesh-role-module-writers"))
        finally:
            for cleanup in reversed(Fixture.cleanups):
                cleanup()
        self.assertNotIn(guard.pid, lock_holders(
            probe, guard.database, "ameesh-role-module-writers"))


class RoleContractGuardCoverageTest(unittest.TestCase):
    """#8481 : la classe du contrat exécuteur prend la garde des ACL.

    `role-executor.sql` audite toutes les bases du cluster (`pg_database`) et
    la classe pose des `GRANT ... TO PUBLIC` temporaires. Quand le plan découpe
    une classe lourde entre les processus d'une part, deux instances de
    `RoleExecutorTest` intercalaient le GRANT de l'une avec l'audit de l'autre :
    le contrat voyait la base de l'autre instance et échouait (CI 46167715827,
    psql 9/12). `serialize_role_acl` est la garde commune des classes de
    contrat ; ce témoin fige son appel, avant toute mutation d'ACL.
    """

    def test_role_executor_takes_the_guard_before_any_acl(self):
        source = pathlib.Path(__file__).with_name("test_l56_role_executor.py")
        arbre = ast.parse(source.read_text(encoding="utf-8"))
        classe = next((noeud for noeud in arbre.body
                       if isinstance(noeud, ast.ClassDef)
                       and noeud.name == "RoleExecutorTest"), None)
        self.assertIsNotNone(classe, "RoleExecutorTest introuvable")
        setup = next((noeud for noeud in classe.body
                      if isinstance(noeud, ast.FunctionDef)
                      and noeud.name == "setUpClass"), None)
        self.assertIsNotNone(setup, "RoleExecutorTest.setUpClass introuvable")
        gardes = [noeud for noeud in ast.walk(setup)
                  if isinstance(noeud, ast.Call)
                  and isinstance(noeud.func, ast.Name)
                  and noeud.func.id == "serialize_role_acl"]
        self.assertEqual(len(gardes), 1,
                         "RoleExecutorTest.setUpClass doit appeler "
                         "serialize_role_acl(cls) exactement une fois")
        self.assertEqual(len(gardes[0].args), 1)
        self.assertEqual(ast.unparse(gardes[0].args[0]), "cls")

        def mutation(noeud: ast.Call) -> bool:
            if isinstance(noeud.func, ast.Name):
                return noeud.func.id == "_create_database"
            if isinstance(noeud.func, ast.Attribute):
                return noeud.func.attr in ("execute", "migrate", "run_script")
            return False

        mutations = [noeud.lineno for noeud in ast.walk(setup)
                     if isinstance(noeud, ast.Call) and mutation(noeud)]
        self.assertTrue(mutations, "aucune mutation d'ACL trouvée dans setUpClass")
        self.assertLess(gardes[0].lineno, min(mutations),
                        "la garde doit précéder la création de la base et les "
                        "GRANT/REVOKE de la classe")

    @staticmethod
    def _classe(nom_fichier, nom_classe):
        source = pathlib.Path(__file__).with_name(nom_fichier)
        arbre = ast.parse(source.read_text(encoding="utf-8"))
        classe = next((noeud for noeud in arbre.body
                       if isinstance(noeud, ast.ClassDef)
                       and noeud.name == nom_classe), None)
        if classe is None:
            raise AssertionError("%s introuvable dans %s" % (nom_classe, nom_fichier))
        return classe

    @staticmethod
    def _appels(noeud, nom):
        return [appel for appel in ast.walk(noeud)
                if isinstance(appel, ast.Call)
                and isinstance(appel.func, ast.Name)
                and appel.func.id == nom]

    def test_rejeu_roles_prend_le_verrou_des_roles_figes_avant_la_base(self):
        """#11293 : RejeuRolesTest crée et détruit `ameesh_canon_sync`."""
        classe = self._classe("test_7986_rejeu_roles.py", "RejeuRolesTest")
        setup = next((noeud for noeud in classe.body
                      if isinstance(noeud, ast.FunctionDef)
                      and noeud.name == "setUpClass"), None)
        self.assertIsNotNone(setup, "RejeuRolesTest.setUpClass introuvable")
        gardes = self._appels(setup, "serialize_module_writers")
        self.assertEqual(len(gardes), 1)
        self.assertEqual(len(gardes[0].args), 1)
        self.assertEqual(ast.unparse(gardes[0].args[0]), "cls")
        creations = self._appels(setup, "_create_database")
        self.assertTrue(creations)
        self.assertLess(gardes[0].lineno, min(c.lineno for c in creations),
                        "la garde doit précéder la création de la base jetable")

    def test_rejeu_roles_prend_la_garde_acl_avant_les_roles_figes(self):
        """#11415 : les contrats rejoués auditent `pg_database`, comme test_l56.

        Sans la garde des ACL PUBLIC, le GRANT CREATE temporaire de
        RoleExecutorTest sur sa base jetable faisait échouer
        `role-superviseur.sql` (CI 52523521750, psql 3/12). L'ordre est celui de
        test_l56 (ACL puis rôles figés), sinon les deux classes s'interbloquent.
        """
        classe = self._classe("test_7986_rejeu_roles.py", "RejeuRolesTest")
        setup = next((noeud for noeud in classe.body
                      if isinstance(noeud, ast.FunctionDef)
                      and noeud.name == "setUpClass"), None)
        self.assertIsNotNone(setup, "RejeuRolesTest.setUpClass introuvable")
        acl = self._appels(setup, "serialize_role_acl")
        self.assertEqual(len(acl), 1,
                         "RejeuRolesTest.setUpClass doit appeler "
                         "serialize_role_acl(cls) exactement une fois")
        self.assertEqual([ast.unparse(a) for a in acl[0].args], ["cls"])
        figes = self._appels(setup, "serialize_module_writers")
        self.assertEqual(len(figes), 1)
        self.assertLess(acl[0].lineno, figes[0].lineno,
                        "la garde des ACL précède celle des rôles figés")

    def test_l56_prend_le_verrou_des_roles_figes_sur_la_base_commune(self):
        """#11293 : le contrat exécuteur détruit `ameesh_canon_sync` sous garde."""
        classe = self._classe("test_l56_role_executor.py", "RoleExecutorTest")
        nom = "test_module_writer_role_contract_and_executor_separation"
        methode = next((noeud for noeud in classe.body
                        if isinstance(noeud, ast.FunctionDef)
                        and noeud.name == nom), None)
        self.assertIsNotNone(methode, "test du contrat module writers introuvable")
        gardes = [noeud for noeud in ast.walk(methode)
                  if isinstance(noeud, ast.With)
                  and any(
                      isinstance(item.context_expr, ast.Call)
                      and isinstance(item.context_expr.func, ast.Name)
                      and item.context_expr.func.id == "module_writers_lock"
                      and [ast.unparse(a) for a in item.context_expr.args]
                      == ["self.cfg"]
                      for item in noeud.items)]
        self.assertEqual(len(gardes), 1,
                         "le test doit prendre module_writers_lock(self.cfg)")
