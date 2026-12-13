# SPDX-License-Identifier: AGPL-3.0-only
"""#10414 — la preuve d'arbre qualifié tolère les atterrissages de coupure.

Constat du 13/12 : `tests [main]` rejouait la suite complète après chaque
fusion de paquet (`different_tree`), parce que le commit d'atterrissage de la
coupure précédente (`release: X [skip ci]`, version, notes) arrive sur `main`
après la composition du paquet. §12 : ces seuls commits ne changent pas le
contenu testé. La preuve les lit dans un vrai dépôt git (temporaire) :

* une fusion dont l'ancienne `main` n'a avancé que par un atterrissage est
  réutilisée, l'atterrissage nommé ;
* un atterrissage de coupure en fusion (#10416, `M = merge(main, V)`,
  `release_cutoff`) est toléré : son delta se lit contre sa première parente ;
* un commit de code, un atterrissage sans `ameesh-release:`, une ligne de
  `pyproject.toml` autre que la version, une résolution de fusion qui glisse
  du code, qui ne change que le mode d'un fichier (#10417) ou une autre
  tête gardent la suite complète ;
* l'agrégat nomme le run et les atterrissages ; le job lit l'historique.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import tempfile
import unittest

from ameesh import canon

REPO = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "tests.yml"


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


proof_5729 = _load("test_5729_for_10414", "tests/test_5729_qualified_tree.py")
#: le même module que les aides de #5729 (une seule classe `ProofError`)
qualified = proof_5729.qualified
agregat = proof_5729.agregat

PYPROJECT = '[project]\nname = "x"\nversion = "1.0.0"\n'
RELEASE = "release: 1.0.1 (coupure) [skip ci]\n\nameesh-release: 1.0.1\n"


class Depot:
    """Un dépôt git temporaire : base, tête de paquet, main, fusion."""

    def __init__(self, root: str):
        self.root = root
        self.env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@x",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@x",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        self.git("init", "-q", "-b", "main")
        self.write("pyproject.toml", PYPROJECT)
        self.write("src/a.py", "A = 1\n")
        self.commit("base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", self.root, *args], check=True,
                              capture_output=True, text=True,
                              env=self.env).stdout.strip()

    def write(self, name: str, text: str) -> None:
        path = pathlib.Path(self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def executable(self, name: str) -> None:
        os.chmod(pathlib.Path(self.root) / name, 0o755)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def packet(self) -> str:
        self.git("checkout", "-q", "-b", "integration/p", self.base)
        self.write("src/b.py", "B = 2\n")
        head = self.commit("#1 : lot du paquet")
        self.git("checkout", "-q", "main")
        return head

    def landing(self, message: str = RELEASE, version: str = "1.0.1",
                extra: dict | None = None) -> str:
        self.write("pyproject.toml", PYPROJECT.replace("1.0.0", version))
        self.write("docs/versions/%s.md" % version, "# %s\n" % version)
        for name, text in (extra or {}).items():
            self.write(name, text)
        return self.commit(message)

    def landing_merge(self, message: str = RELEASE, version: str = "1.0.1",
                      extra: dict | None = None,
                      tweak: dict | None = None) -> str:
        """V sur la base, atterrie en fusion M = merge(main, V) (#8544).

        Même forme que `PacketMergeFixture.landing_merge` : une cible rouge
        reçoit V par une fusion d'atterrissage. `extra` change V ; `tweak`
        change la résolution de la fusion elle-même.
        """
        branch = "release-%s" % version
        self.git("checkout", "-q", "-b", branch, self.base)
        self.write("pyproject.toml", PYPROJECT.replace("1.0.0", version))
        self.write("docs/versions/%s.md" % version, "# %s\n" % version)
        for name, text in (extra or {}).items():
            self.write(name, text)
        self.commit(message)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "--no-commit", branch)
        for name, text in (tweak or {}).items():
            self.write(name, text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def merge(self, head: str, *, tweak: dict | None = None,
              chmod: str = "") -> str:
        self.git("merge", "-q", "--no-ff", "--no-commit", head)
        for name, text in (tweak or {}).items():
            self.write(name, text)
        if chmod:
            self.executable(chmod)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Merge pull request #2 from integration/p")
        return self.git("rev-parse", "HEAD")


class LandingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.depot = Depot(self.tmp.name)
        self.head = self.depot.packet()

    def between(self, sha: str, head: str | None = None):
        return qualified.landing_between(self.depot.git, sha, head or self.head)

    def refus(self, sha: str, head: str | None = None) -> str:
        with self.assertRaises(qualified.ProofError) as ctx:
            self.between(sha, head)
        return str(ctx.exception)

    def test_un_atterrissage_de_coupure_est_tolere(self):
        landing = self.depot.landing()
        sha = self.depot.merge(self.head)
        self.assertNotEqual(self.depot.git("rev-parse", sha + "^{tree}"),
                            self.depot.git("rev-parse", self.head + "^{tree}"))
        self.assertEqual(self.between(sha), [landing])

    def test_un_atterrissage_de_coupure_en_fusion_est_tolere(self):
        # #10416 : la coupure atterrit par M = merge(main, V) (release_cutoff,
        # même forme que PacketMergeFixture.landing_merge). Chaque commit est
        # lu contre sa première parente, comme `_cutoff_commit` : la fusion
        # et le commit de version qu'elle porte sont des atterrissages.
        landing = self.depot.landing_merge()
        version = self.depot.git("rev-parse", landing + "^2")
        self.assertEqual(len(self.depot.git("rev-list", "--parents", "-n", "1",
                                            landing).split()), 3)
        sha = self.depot.merge(self.head)
        self.assertNotEqual(self.depot.git("rev-parse", sha + "^{tree}"),
                            self.depot.git("rev-parse", self.head + "^{tree}"))
        self.assertEqual(sorted(self.between(sha)), sorted([version, landing]))

    def test_une_fusion_d_atterrissage_qui_glisse_du_code(self):
        # Le code n'est pas dans V mais dans la résolution de M : le delta de
        # la fusion contre sa première parente le refuse.
        self.depot.landing_merge(tweak={"src/c.py": "C = 3\n"})
        sha = self.depot.merge(self.head)
        self.assertEqual(self.refus(sha), "landing_touches_code")

    def test_une_resolution_qui_altere_un_atterrissage_en_fusion(self):
        # #10414 garde sa reproduction exacte : l'atterrissage en fusion
        # arrive dans l'arbre poussé au blob de `main`, pas à celui d'une
        # résolution.
        self.depot.landing_merge()
        sha = self.depot.merge(self.head, tweak={
            "pyproject.toml": PYPROJECT.replace("1.0.0", "9.9.9")})
        self.assertEqual(self.refus(sha), "landing_not_reproduced")

    def test_un_commit_de_code_sur_main_garde_la_suite(self):
        self.depot.landing()
        self.depot.write("src/a.py", "A = 3\n")
        self.depot.commit("#3 : fusion hors paquet")
        sha = self.depot.merge(self.head)
        self.assertEqual(self.refus(sha), "landing_touches_code")

    def test_un_atterrissage_sans_marque_de_release(self):
        self.depot.landing(message="bump version\n")
        sha = self.depot.merge(self.head)
        self.assertEqual(self.refus(sha), "landing_not_release")

    def test_pyproject_autre_que_la_version(self):
        self.depot.landing(extra={"pyproject.toml": PYPROJECT.replace(
            "1.0.0", "1.0.1") + "dependencies = []\n"})
        sha = self.depot.merge(self.head)
        self.assertEqual(self.refus(sha), "landing_not_version")

    def test_une_resolution_de_fusion_qui_glisse_du_code(self):
        self.depot.landing()
        sha = self.depot.merge(self.head, tweak={"src/b.py": "B = 9\n"})
        self.assertEqual(self.refus(sha), "landing_touches_code")

    def test_une_resolution_qui_change_la_version(self):
        # B ameesh-cx2 #54292 : une ligne de version valide, mais pas celle
        # de `main` : l'arbre poussé n'est ni testé ni atterri, suite due.
        self.depot.landing()
        sha = self.depot.merge(self.head, tweak={
            "pyproject.toml": PYPROJECT.replace("1.0.0", "9.9.9")})
        self.assertEqual(self.refus(sha), "landing_not_reproduced")

    def test_une_resolution_qui_perd_une_note(self):
        self.depot.landing()
        sha = self.depot.merge(self.head, tweak={
            "docs/versions/1.0.1.md": "# autre\n"})
        self.assertEqual(self.refus(sha), "landing_not_reproduced")

    def test_une_resolution_qui_ne_change_que_le_mode(self):
        # #10417 : même blob que `main`, mode 100644 -> 100755 : l'arbre
        # poussé n'est pas l'arbre atterri, la suite reste due.
        self.depot.landing()
        sha = self.depot.merge(self.head, chmod="pyproject.toml")
        self.assertEqual(self.depot.git("rev-parse", sha + ":pyproject.toml"),
                         self.depot.git("rev-parse", "HEAD^1:pyproject.toml"))
        self.assertEqual(self.refus(sha), "landing_not_reproduced")

    def test_un_paquet_qui_ne_change_que_le_mode_d_un_atterrissage(self):
        self.depot.git("checkout", "-q", "integration/p")
        self.depot.executable("pyproject.toml")
        head = self.depot.commit("#5 : mode de pyproject")
        self.depot.git("checkout", "-q", "main")
        self.depot.landing()
        sha = self.depot.merge(head)
        self.assertEqual(self.refus(sha, head=head),
                         "landing_touched_by_packet")

    def test_un_paquet_qui_touche_un_fichier_d_atterrissage(self):
        # le paquet change `pyproject.toml` hors de la version : la fusion
        # combine les deux côtés, le fichier poussé n'est plus celui de main
        self.depot.git("checkout", "-q", "integration/p")
        self.depot.write("pyproject.toml", "# entête du paquet\n" + PYPROJECT)
        head = self.depot.commit("#4 : pyproject dans le paquet")
        self.depot.git("checkout", "-q", "main")
        self.depot.landing()
        sha = self.depot.merge(head)
        self.assertEqual(self.refus(sha, head=head),
                         "landing_touched_by_packet")

    def test_une_autre_tete_ou_un_commit_non_fusion(self):
        self.depot.landing()
        sha = self.depot.merge(self.head)
        self.assertEqual(self.refus(sha, head=self.depot.base),
                         "landing_other_head")
        self.assertEqual(self.refus(self.depot.git("rev-parse", "HEAD^1")),
                         "landing_not_merge")

    def test_aucun_atterrissage(self):
        self.depot.write("docs/versions/x.md", "x\n")
        self.depot.commit("doc")
        self.depot.git("reset", "-q", "--hard", self.depot.base)
        sha = self.depot.merge(self.head)
        self.assertEqual(self.refus(sha), "landing_none")


class QualifyLandingTest(unittest.TestCase):
    """La décision pure : arbre différent, atterrissage prouvé ou refusé."""

    def table(self):
        return proof_5729.routes(**{
            "/repos/%s/git/commits/%s" % (proof_5729.SLUG, proof_5729.HEAD): {
                "sha": proof_5729.HEAD, "tree": {"sha": "e" * 40}}})

    def test_arbre_different_et_atterrissage_reutilise(self):
        seen = []

        def landing(head):
            seen.append(head)
            return ["d" * 40]

        result = proof_5729.qualify(get=proof_5729.FakeAPI(self.table()).get,
                                    landing=landing)
        self.assertTrue(result["reuse"])
        self.assertEqual(seen, [proof_5729.HEAD])
        self.assertEqual(result["reason"], "qualified_packet_tree_with_landing")
        self.assertEqual(result["landing"], "d" * 40)
        self.assertEqual(result["head_tree"], "e" * 40)
        self.assertIn("atterrissage(s) de coupure " + "d" * 40,
                      qualified._detail(result))
        self.assertIn("atterrissages de coupure",
                      qualified._summary(result, proof_5729.SLUG,
                                         proof_5729.SERVER))

    def test_atterrissage_refuse_ou_en_panne(self):
        def refuse(head):
            raise qualified.ProofError("landing_touches_code")

        def panne(head):
            raise subprocess.CalledProcessError(128, "git")

        get = proof_5729.FakeAPI(self.table()).get
        self.assertEqual(proof_5729.qualify(get=get, landing=refuse)["reason"],
                         "landing_touches_code")
        self.assertEqual(proof_5729.qualify(get=get, landing=panne)["reason"],
                         "landing_unreadable")
        self.assertEqual(proof_5729.qualify(get=get,
                                            landing=lambda head: [])["reason"],
                         "different_tree")

    def test_arbre_identique_ne_lit_pas_les_atterrissages(self):
        def jamais(head):
            raise AssertionError("arbre égal : aucune lecture d'atterrissage")

        result = proof_5729.qualify(landing=jamais)
        self.assertEqual(result["reason"], "qualified_packet_tree")
        self.assertNotIn("landing", result)

    def test_le_run_tests_vert_reste_exige(self):
        table = self.table()
        table["/repos/%s/actions/runs/%d" % (proof_5729.SLUG,
                                             proof_5729.RUN_ID)] = \
            proof_5729.tests_run(conclusion="failure")
        result = proof_5729.qualify(get=proof_5729.FakeAPI(table).get,
                                    landing=lambda head: ["d" * 40])
        self.assertEqual(result["reason"], "run_not_green")


class AgregatLandingTest(unittest.TestCase):
    def classify(self, **over):
        values = dict(event="push", ref="refs/heads/main", plan="success",
                      version="skipped", version_only="false",
                      docs_only="false", doc_readers="skipped",
                      psycopg="skipped", psycopg_parts="[]", psql="skipped",
                      psql_parts="[]", qualified="true",
                      qualified_packet="7515", qualified_head="c" * 40,
                      qualified_tree="b" * 40, qualified_run="49000",
                      qualified_landing="d" * 40)
        values.update(over)
        return agregat.classify(**values)

    def test_atterrissage_et_run_nommes(self):
        result = self.classify()
        self.assertEqual(result["state"], agregat.GREEN)
        self.assertEqual(result["qualified"]["landing"], ["d" * 40])
        self.assertEqual(result["qualified"]["run"], "49000")

    def test_atterrissage_illisible_rougit(self):
        result = self.classify(qualified_landing="pas-un-sha")
        self.assertEqual(result["state"], agregat.RED)


class WorkflowLandingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = canon.load_yaml(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def test_la_qualification_lit_l_historique(self):
        job = self.jobs["qualification"]
        checkout = next(step for step in job["steps"]
                        if str(step.get("uses", "")).startswith(
                            "actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertIn("landing", job["outputs"])
        self.assertIn("run", job["outputs"])

    def test_l_agregat_recoit_run_et_atterrissages(self):
        run = "\n".join(str(step.get("run", ""))
                        for step in self.jobs["tests"]["steps"])
        self.assertIn("--qualified-run", run)
        self.assertIn("--qualified-landing", run)


if __name__ == "__main__":
    unittest.main()
