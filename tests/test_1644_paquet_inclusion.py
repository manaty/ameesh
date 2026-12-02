# SPDX-License-Identifier: AGPL-3.0-only
"""#1644 — contrôle d'inclusion d'un paquet §12 avant le feu.

Le banc monte un dépôt git jetable qui reproduit les cas du constat : un lot
composé et présent, un lot composé puis reverté sans note, un lot composé puis
adapté (contenu partiel), un lot retiré et consigné au manifeste, et un lot
admis mais jamais composé. Aucune base, aucun réseau : git local seulement.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
# le banc charge le script et sa bibliothèque depuis le même arbre (#4473)
sys.path.insert(0, str(REPO / "src"))
from ameesh import contract_fragments as cf  # noqa: E402


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


inclusion = _load("test_paquet_inclusion_1644", "paquet-inclusion.py")

MANIFEST = """\
# Paquet de test — manifeste de composition

## 0. Admissions de la coupure (liste attendue)

- #100 — admission pilote 05:17
- #200 — route 14/10 23:16
- #300 — admission pilote 05:43
- #400 — admission pilote 06:03
- #500 — admission pilote 05:51

## 2. Composition (ordre, tête source, commit)

| # | lot(s) | tête source | commit | note |
|---|---|---|---|---|
| 1 | #100 | `{src100}` | `{c100}` |  |
| 2 | #200 | `{src200}` | `{c200}` |  |
| 3 | #300 | `{src300}` | `{c300}` |  |
| 4 | #400 | `{src400}` | `{c400}` |  |

## 4. Retraits (exclusions)

| Lot | Échecs | Commits retirés (revert) |
|---|---|---|
| #400 | témoin rouge | `{r400}` |
"""


class PaquetInclusionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="paquet-inclusion-")
        self.addCleanup(self.tmp.cleanup)
        self.repo = pathlib.Path(self.tmp.name) / "depot"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "banc")
        self.git("config", "user.email", "banc@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.write("base.txt", "ligne1\nligne2\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")

        self.src100 = self.lot_file("100", "cent.txt", "alpha\nbeta\n")
        self.c100 = self.merge("100")
        self.src200 = self.lot_file("200", "deux.txt", "gamma\ndelta\n")
        self.c200 = self.merge("200")
        self.r200 = self.revert(self.c200)

        self.src300 = self.lot_file("300", "trois.txt", "epsilon\nzeta\n")
        self.c300 = self.merge("300")
        # adaptation tardive : la ligne « zeta » du lot est réécrite
        self.write("trois.txt", "epsilon\neta\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "adaptation du lot 300")

        self.src400 = self.lot_file("400", "quatre.txt", "iota\nkappa\n")
        self.c400 = self.merge("400")
        self.r400 = self.revert(self.c400)
        self.head = self.rev("HEAD")

        self.manifest = pathlib.Path(self.tmp.name) / "manifeste.md"
        self.write_manifest()
        self.ready_empty = pathlib.Path(self.tmp.name) / "prets-vide.txt"
        self.ready_empty.write_text("", encoding="utf-8")

    # -- helpers -----------------------------------------------------------
    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["git", "-C", str(self.repo), *args], capture_output=True
        )
        if check and proc.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} a échoué : "
                f"{proc.stderr.decode('utf-8', 'replace')}"
            )
        return proc

    def rev(self, ref: str) -> str:
        return self.git("rev-parse", ref).stdout.decode().strip()

    def write(self, name: str, content: str) -> None:
        (self.repo / name).write_text(content, encoding="utf-8")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.rev("HEAD")

    def lot_file(self, lot: str, name: str, content: str) -> str:
        self.git("switch", "-q", "-c", f"lot/{lot}", "main")
        self.write(name, content)
        head = self.commit(f"#{lot} : {name}")
        self.git("switch", "-q", "main")
        return head

    def merge(self, lot: str) -> str:
        self.git("merge", "-q", "--no-ff", "-m",
                 f"#{lot}: compose sur le paquet\n\nameesh-work: {lot}",
                 f"lot/{lot}")
        return self.rev("HEAD")

    def revert(self, merge: str) -> str:
        self.git("revert", "-m", "1", "--no-edit", merge)
        return self.rev("HEAD")

    def write_manifest(self, c100: str | None = None) -> None:
        self.manifest.write_text(
            MANIFEST.format(
                src100=self.src100[:12], c100=(c100 or self.c100)[:12],
                src200=self.src200[:12], c200=self.c200[:12],
                src300=self.src300[:12], c300=self.c300[:12],
                src400=self.src400[:12], c400=self.c400[:12],
                r400=self.r400[:12],
            ),
            encoding="utf-8",
        )

    def namespace(self, expected=(), expected_file=(), excused=(),
                  ready=(), ready_file=None, strict=False, head=None,
                  manifest=None, no_expected=False, no_ready=False):
        if ready_file is None:
            # Depuis #2464, le contrôle exige toujours la liste calculée : le
            # cas par défaut du banc est « aucun lot prêt » (fichier vide).
            ready_file = [str(self.ready_empty)]
        return inclusion.argparse.Namespace(
            manifest=str(manifest or self.manifest),
            head=head or self.head,
            repo=str(self.repo),
            expected=list(expected),
            expected_file=list(expected_file),
            excused=list(excused),
            excused_file=[],
            ready=list(ready),
            ready_file=list(ready_file),
            json=False,
            strict=strict,
            no_expected=no_expected,
            no_ready=no_ready,
        )

    def control(self, *extra: str):
        argv = [
            "--manifest", str(self.manifest),
            "--head", self.head,
            "--repo", str(self.repo),
            "--ready-file", str(self.ready_empty),
            *extra,
        ]
        return inclusion.main(argv)

    # -- tests -------------------------------------------------------------
    def test_omission_absente_du_manifeste_et_contenu_reverte(self) -> None:
        self.assertEqual(self.control(), 1)

    def test_rapport_distingue_les_cas(self) -> None:
        code, payload = inclusion.run(self.namespace())
        self.assertEqual(code, 1)
        manquants = {item["lot"] for item in payload["omissions"]}
        self.assertEqual(manquants, {500})  # admis, absent du manifeste
        retires = {item["lot"] for item in payload["removed"]}
        self.assertEqual(retires, {200})    # composé puis reverté sans note
        self.assertNotIn(400, manquants)    # retrait consigné au manifeste
        contenus = {item["lot"]: item["verdict"] for item in payload["contents"]}
        self.assertEqual(contenus[100], "présent")
        self.assertEqual(contenus[300], "partiel")
        verdicts = {entry["lots"][0]: entry["verdict"] for entry in payload["entries"]}
        self.assertEqual(verdicts[100], "présent")
        self.assertEqual(verdicts[200], "absent")
        self.assertEqual(verdicts[300], "partiel")
        self.assertEqual(verdicts[400], "absent")

    def test_strict_compte_le_partiel_comme_defaut(self) -> None:
        code, payload = inclusion.run(self.namespace(strict=True))
        self.assertEqual(code, 1)
        self.assertTrue(any("#300" in error for error in payload["errors"]))

    def test_liste_attendue_par_option_prime_sur_le_manifeste(self) -> None:
        code, payload = inclusion.run(self.namespace(expected=[100, 300]))
        self.assertEqual(payload["expected"], [100, 300])
        self.assertEqual(payload["expected_source"], "options")
        self.assertEqual(code, 1)  # le contenu du lot 300 est partiel
        self.assertEqual(payload["omissions"], [])
        self.assertEqual([item["lot"] for item in payload["removed"]], [200])

    def test_aucune_omission_quand_le_retrait_est_consigne(self) -> None:
        _code, payload = inclusion.run(self.namespace(expected=[400]))
        exclusions = {item["lot"] for item in payload["exclusions"]}
        self.assertIn(400, exclusions)
        self.assertEqual(payload["omissions"], [])

    def test_mention_faible_ne_leve_pas_l_omission(self) -> None:
        # Prose sous « Retraits » qui cite #500 sans le retirer (paquet 11h :
        # « retour de radar.py à l'état #1333 ») : l'omission reste bloquante.
        with self.manifest.open("a", encoding="utf-8") as handle:
            handle.write("\nRetour des tests à l'état #500, conservé.\n")
        code, payload = inclusion.run(self.namespace(expected=[500]))
        self.assertEqual(code, 1)
        self.assertEqual([item["lot"] for item in payload["omissions"]], [500])
        self.assertIn("mention faible", payload["omissions"][0]["reason"])

    def test_fichier_attendu_lisible(self) -> None:
        fichier = pathlib.Path(self.tmp.name) / "attendus.txt"
        fichier.write_text(
            "# commentaire\n100  admission pilote\n300, 400\n", encoding="utf-8"
        )
        code, payload = inclusion.run(
            self.namespace(expected_file=[str(fichier)])
        )
        self.assertEqual(payload["expected"], [100, 300, 400])
        self.assertEqual(code, 1)

    def test_commit_inconnu_est_un_defaut(self) -> None:
        self.write_manifest(c100="0" * 12)
        code, payload = inclusion.run(self.namespace())
        self.assertEqual(code, 1)
        self.assertTrue(any(entry["verdict"] == "commit_inconnu"
                            for entry in payload["entries"]))

    def test_trailer_absent_stoppe_avant_la_ci(self) -> None:
        # #4240 : un merge de lot sans trailer `ameesh-work:` est un défaut
        # bloquant du contrôle d'inclusion, avant la CI complète (constat du
        # paquet Nexlink 229 : détecté au gel, après une CI annulée).
        self.git("switch", "-q", "-c", "lot/601", "main")
        self.write("sixcentun.txt", "six cent un\n")
        source = self.commit("#601 : six cent un")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m",
                 "#601: compose sans trailer", "lot/601")
        head = self.rev("HEAD")
        manifest = self.manifest_simple(601, source, head)
        code, payload = inclusion.run(
            self.namespace(expected=[601], head=head, manifest=manifest)
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            [(item["lot"], item["commit"][:12])
             for item in payload["trailers_missing"]],
            [(601, head[:12])],
        )
        self.assertTrue(any("sans trailer" in error
                            for error in payload["errors"]))
        texte = inclusion.render(payload)
        self.assertIn("TRAILERS DE COMPOSITION MANQUANTS", texte)
        self.assertIn("`ameesh-work: 601`", texte)
        # Le message corrigé, à arbre identique, lève le défaut : c'est le
        # geste que le composeur doit faire avant de demander la CI.
        self.git("commit", "--amend", "-q", "-m",
                 "#601: compose\n\nameesh-work: 601")
        fixed = self.rev("HEAD")
        manifest = self.manifest_simple(601, source, fixed)
        code, payload = inclusion.run(
            self.namespace(expected=[601], head=fixed, manifest=manifest)
        )
        self.assertEqual(code, 0, payload["errors"])
        self.assertEqual(payload["trailers_missing"], [])

    def test_json_et_sortie_texte(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "paquet-inclusion.py"),
             "--manifest", str(self.manifest), "--head", self.head,
             "--repo", str(self.repo), "--json",
             "--ready-file", str(self.ready_empty)],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["schema"], "ameesh-paquet-inclusion/1")
        self.assertTrue(payload["errors"])
        texte = inclusion.render(payload)
        self.assertIn("INCLUSIONS MANQUANTES", texte)
        self.assertIn("#500", texte)

    def test_suppression_seule_n_est_pas_binaire(self) -> None:
        self.git("switch", "-q", "-c", "lot/600", "main")
        self.write("base.txt", "ligne1\n")
        source = self.commit("#600 : retire une ligne")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m",
                 "#600: compose\n\nameesh-work: 600", "lot/600")
        head = self.rev("HEAD")
        manifest = self.manifest_simple(600, source, head)
        code, payload = inclusion.run(
            self.namespace(expected=[600], head=head, manifest=manifest)
        )
        self.assertEqual(code, 0)
        entry = payload["entries"][0]
        self.assertEqual(entry["verdict"], "présent")
        self.assertTrue(all(check["verdict"] != "binaire"
                            for check in entry["paths"]))

    def test_sans_liste_attendue_le_controle_est_refuse(self) -> None:
        # La liste prête contrôle les omissions de lots prêts, pas les
        # admissions : sauter ce second contrôle reste explicite (#1655 N1),
        # même quand la liste calculée est fournie.
        self.ecrire_manifeste_sans_admissions()
        with self.assertRaises(inclusion.InputError) as caught:
            inclusion.run(self.namespace())
        self.assertIn("--no-expected", str(caught.exception))
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "paquet-inclusion.py"),
             "--manifest", str(self.manifest), "--head", self.head,
             "--repo", str(self.repo),
             "--ready-file", str(self.ready_empty)],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--no-expected", proc.stderr)

    def test_sans_liste_attendue_option_no_expected(self) -> None:
        self.ecrire_manifeste_sans_admissions()
        code, payload = inclusion.run(self.namespace(no_expected=True))
        self.assertEqual(code, 0)
        self.assertIsNone(payload["expected_source"])
        rapport = inclusion.render(payload)
        self.assertIn("NON effectué", rapport)
        self.assertIn("--no-expected", rapport)

    def test_admissions_en_table_ne_sont_pas_une_composition(self) -> None:
        # Une section d'admissions en tableau est la liste attendue, même si
        # ses colonnes s'appellent « lot » et « commit » : elle ne doit pas
        # être lue comme une composition (#1655 N2).
        manifest = pathlib.Path(self.tmp.name) / "manifeste-admissions.md"
        manifest.write_text(
            textwrap.dedent(
                """\
                # Manifeste

                ## 0. Admissions de la coupure

                | Lot | Commit | Note |
                |---|---|---|
                | #100 | `{c100}` | admission pilote |
                | #500 | — | routé, jamais composé |

                ## 2. Composition

                | # | lot(s) | tête source | commit | note |
                |---|---|---|---|---|
                | 1 | #100 | `{src100}` | `{c100}` |  |
                """
            ).format(src100=self.src100[:12], c100=self.c100[:12]),
            encoding="utf-8",
        )
        code, payload = inclusion.run(self.namespace(manifest=manifest))
        self.assertEqual(payload["expected"], [100, 500])
        self.assertEqual(payload["expected_source"], "section du manifeste")
        self.assertEqual(payload["composed"], [100])  # 500 n'est pas composée
        self.assertEqual([item["lot"] for item in payload["omissions"]], [500])
        self.assertEqual(code, 1)

    def test_ecartes_table_with_reason_explains_a_ready_lot(self) -> None:
        # #2404 : « Écartés (ce véhicule) » est la forme que le composeur
        # écrit ; un motif non vide est une explication forte.
        manifest = pathlib.Path(self.tmp.name) / "manifeste-ecartes.md"
        manifest.write_text(
            self.manifest_simple(100, self.src100, self.c100).read_text(encoding="utf-8")
            + textwrap.dedent(
                """
                ## Écartés (ce véhicule)

                | lot | motif |
                |---|---|
                | #500 | conflit à préparer, paquet suivant |
                """
            ),
            encoding="utf-8",
        )
        code, payload = inclusion.run(
            self.namespace(expected=[100], ready=[500], manifest=manifest)
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["ready_omissions"], [])
        self.assertIn(500, {item["lot"] for item in payload["exclusions"]})
        self.assertEqual(payload["ecartes"], {"500": "conflit à préparer, paquet suivant"})

    def test_ecarte_without_reason_does_not_lift_omission(self) -> None:
        manifest = pathlib.Path(self.tmp.name) / "manifeste-ecartes-vide.md"
        manifest.write_text(
            self.manifest_simple(100, self.src100, self.c100).read_text(encoding="utf-8")
            + textwrap.dedent(
                """
                ## Écartés (ce véhicule)

                | lot | motif |
                |---|---|
                | #500 |  |
                """
            ),
            encoding="utf-8",
        )
        code, payload = inclusion.run(
            self.namespace(expected=[100], ready=[500], manifest=manifest)
        )
        self.assertEqual(code, 1)
        self.assertEqual([item["lot"] for item in payload["ready_omissions"]], [500])
        self.assertIn("sans motif", payload["ready_omissions"][0]["reason"])

    def test_ready_file_is_checked_without_admissions(self) -> None:
        manifest = self.manifest_simple(100, self.src100, self.c100)
        ready_file = pathlib.Path(self.tmp.name) / "prets.txt"
        ready_file.write_text("# commentaire\n#100  prêt\n500\n#501\n", encoding="utf-8")
        code, payload = inclusion.run(
            self.namespace(ready_file=[str(ready_file)], manifest=manifest,
                           no_expected=True)
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["expected_source"], None)
        self.assertEqual(payload["ready_source"], "options")
        self.assertEqual(payload["ready"], [100, 500, 501])
        self.assertEqual([item["lot"] for item in payload["ready_omissions"]], [500, 501])
        self.assertIn("#100", inclusion.render(payload))
        self.assertIn("lot prêt ni composé ni écarté", payload["ready_omissions"][0]["reason"])

    def test_ready_list_is_required(self) -> None:
        manifest = self.manifest_simple(100, self.src100, self.c100)
        with self.assertRaises(inclusion.InputError) as caught:
            inclusion.run(self.namespace(expected=[100], manifest=manifest,
                                         ready_file=[]))
        self.assertIn("--ready", str(caught.exception))

    def test_no_ready_is_refused(self) -> None:
        # #2464 : une recomposition a utilisé --no-ready et laissé passer
        # #2384, prêt depuis 14:29, absent du manifeste sans ligne « écarté ».
        manifest = self.manifest_simple(100, self.src100, self.c100)
        with self.assertRaises(inclusion.InputError) as caught:
            inclusion.run(self.namespace(expected=[100], manifest=manifest,
                                         no_ready=True))
        message = str(caught.exception)
        self.assertIn("--no-ready est refusé", message)
        self.assertIn("#2384", message)
        self.assertIn("--ready-file", message)

    def test_no_ready_is_refused_by_the_cli(self) -> None:
        manifest = self.manifest_simple(100, self.src100, self.c100)
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "paquet-inclusion.py"),
             "--manifest", str(manifest), "--head", self.head,
             "--repo", str(self.repo), "--expected", "100", "--no-ready"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--no-ready est refusé", proc.stderr)
        self.assertIn("#2384", proc.stderr)

    def test_ready_list_required_by_the_cli(self) -> None:
        manifest = self.manifest_simple(100, self.src100, self.c100)
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "paquet-inclusion.py"),
             "--manifest", str(manifest), "--head", self.head,
             "--repo", str(self.repo), "--expected", "100"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("aucune liste de lots prêts", proc.stderr)

    def test_ready_lot_composed_is_not_an_omission(self) -> None:
        manifest = self.manifest_simple(100, self.src100, self.c100)
        code, payload = inclusion.run(
            self.namespace(expected=[100], ready=[100], manifest=manifest)
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["ready_omissions"], [])

    def test_weak_prose_under_ecartes_stays_weak(self) -> None:
        manifest = pathlib.Path(self.tmp.name) / "manifeste-ecartes-faible.md"
        manifest.write_text(
            self.manifest_simple(100, self.src100, self.c100).read_text(encoding="utf-8")
            + "\n## Écartés\n\nLe lot #500 repassera au paquet suivant.\n",
            encoding="utf-8",
        )
        code, payload = inclusion.run(
            self.namespace(expected=[100], ready=[500], manifest=manifest)
        )
        self.assertEqual(code, 1)
        self.assertEqual([item["lot"] for item in payload["ready_omissions"]], [500])
        self.assertIn("mention faible", payload["ready_omissions"][0]["reason"])

    def test_ecarte_reference_in_reason_stays_weak(self) -> None:
        # Relecture cx2 B1 : « - #500 dépend de #600. » sous « Écartés » ne
        # fait pas de #600 un lot écarté ; seul #500 est le sujet de la ligne.
        manifest = pathlib.Path(self.tmp.name) / "manifeste-ecartes-ref.md"
        manifest.write_text(
            self.manifest_simple(100, self.src100, self.c100).read_text(encoding="utf-8")
            + "\n## Écartés (ce véhicule)\n\n- #500 dépend de #600.\n",
            encoding="utf-8",
        )
        code, payload = inclusion.run(
            self.namespace(expected=[100], ready=[600], manifest=manifest,
                           no_ready=False)
        )
        self.assertEqual(code, 1)
        self.assertEqual([item["lot"] for item in payload["ready_omissions"]], [600])
        self.assertNotIn("600", payload["explained"])
        self.assertEqual(payload["ecartes"].get("500"), "dépend de #600.")
        self.assertIn("600", payload["weak"])

    def test_retrait_reference_in_reason_stays_weak(self) -> None:
        # Même règle dans la branche EXPLAIN_RE (retrait/revert/report).
        manifest = pathlib.Path(self.tmp.name) / "manifeste-retraits-ref.md"
        manifest.write_text(
            self.manifest_simple(100, self.src100, self.c100).read_text(encoding="utf-8")
            + "\n## Retraits\n\n- #500 retiré, dépend de #600.\n",
            encoding="utf-8",
        )
        code, payload = inclusion.run(
            self.namespace(expected=[100, 500], ready=[500, 600],
                           manifest=manifest, no_ready=False)
        )
        self.assertEqual(code, 1)
        self.assertEqual([item["lot"] for item in payload["ready_omissions"]], [600])
        self.assertIn("500", payload["explained"])
        self.assertNotIn("600", payload["explained"])
        self.assertIn("600", payload["weak"])

    def test_empty_ready_file_is_a_valid_source(self) -> None:
        # Relecture cx2 B2 : une source fournie mais vide dit « aucun lot
        # prêt » ; elle ne doit pas être confondue avec l'absence de source.
        manifest = self.manifest_simple(100, self.src100, self.c100)
        ready_file = pathlib.Path(self.tmp.name) / "prets-vide.txt"
        ready_file.write_text("# aucun lot prêt\n", encoding="utf-8")
        code = inclusion.main([
            "--manifest", str(manifest), "--head", self.head,
            "--repo", str(self.repo), "--expected", "100",
            "--ready-file", str(ready_file),
        ])
        self.assertEqual(code, 0)
        _code, payload = inclusion.run(
            self.namespace(expected=[100], ready_file=[str(ready_file)],
                           manifest=manifest, no_ready=False)
        )
        self.assertEqual(payload["ready"], [])
        self.assertEqual(payload["ready_source"], "options")
        self.assertEqual(payload["ready_omissions"], [])

    def test_missing_ready_file_is_invalid_input(self) -> None:
        # Relecture cx2 B3 : un export retiré (inventaire incomplet) n'est pas
        # une liste vide ; l'inclusion doit s'arrêter en entrée invalide.
        manifest = self.manifest_simple(100, self.src100, self.c100)
        missing = pathlib.Path(self.tmp.name) / "prets-absent.txt"
        with self.assertRaises(inclusion.InputError) as caught:
            inclusion.run(
                self.namespace(expected=[100], ready_file=[str(missing)],
                               manifest=manifest, no_ready=False)
            )
        self.assertIn("illisible", str(caught.exception))

    def test_commit_sans_delta_est_vide(self) -> None:
        # Remise fraîche sans delta : le paquet 11h réel en produit quatre.
        self.git("switch", "-q", "-c", "lot/700", "main")
        self.git("commit", "-q", "--allow-empty",
                 "-m", "#700 : remise fraîche sans delta")
        source = self.rev("HEAD")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m",
                 "#700: compose\n\nameesh-work: 700", "lot/700")
        head = self.rev("HEAD")
        manifest = self.manifest_simple(700, source, source)
        code, payload = inclusion.run(
            self.namespace(expected=[700], head=head, manifest=manifest)
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["entries"][0]["verdict"], "vide")
        self.assertTrue(any("#700" in warning and "vide" in warning
                            for warning in payload["warnings"]))
        code, payload = inclusion.run(
            self.namespace(expected=[700], head=head, manifest=manifest,
                           strict=True)
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("#700" in error and "vide" in error
                            for error in payload["errors"]))

    def test_changement_de_mode_seul_n_est_pas_binaire(self) -> None:
        # Un commit qui ne change que le bit exécutable n'émet aucun hunk :
        # ce n'est pas un binaire, et il ne doit pas faire un faux défaut
        # sous --strict (#1655 N1).
        self.git("switch", "-q", "-c", "lot/900", "main")
        self.write("neuf.sh", "#!/bin/sh\necho ok\n")
        self.commit("#900 : ajoute le script")
        (self.repo / "neuf.sh").chmod(0o755)
        source = self.commit("#900 : rend le script exécutable")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m",
                 "#900: compose\n\nameesh-work: 900", "lot/900")
        head = self.rev("HEAD")
        manifest = self.manifest_simple(900, source, source)
        code, payload = inclusion.run(
            self.namespace(expected=[900], strict=True, head=head,
                           manifest=manifest)
        )
        self.assertEqual(code, 0)
        entry = payload["entries"][0]
        self.assertEqual(entry["verdict"], "présent")
        self.assertTrue(all(check["verdict"] != "binaire"
                            for check in entry["paths"]))
        self.assertEqual([check["added"] for check in entry["paths"]], [0])

    def test_fichier_nouveau_et_vide_n_est_pas_binaire(self) -> None:
        # Un commit qui AJOUTE un fichier vide (statut A) n'émet ni hunk ni
        # en-tête ---/+++ (aucun blob parent) : le chemin est absent de
        # parse_added. Ce n'est pas un binaire, et il ne doit pas faire un
        # faux défaut sous --strict (#1684).
        self.git("switch", "-q", "-c", "lot/970", "main")
        (self.repo / "vide.txt").write_text("", encoding="utf-8")
        source = self.commit("#970 : ajoute un fichier vide")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m",
                 "#970: compose\n\nameesh-work: 970", "lot/970")
        head = self.rev("HEAD")
        manifest = self.manifest_simple(970, source, source)
        code, payload = inclusion.run(
            self.namespace(expected=[970], strict=True, head=head,
                           manifest=manifest)
        )
        self.assertEqual(code, 0)
        entry = payload["entries"][0]
        self.assertEqual(entry["verdict"], "présent")
        check = entry["paths"][0]
        self.assertEqual(check["verdict"], "identique")
        self.assertEqual(check["added"], 0)

    def test_fichier_vide_disparu_de_la_tete_reste_absent(self) -> None:
        # Le même ajout vide, mais la tête ne porte plus le fichier : le delta
        # vide ne doit pas masquer la disparition (#1684).
        self.git("switch", "-q", "-c", "lot/971", "main")
        (self.repo / "vide.txt").write_text("", encoding="utf-8")
        source = self.commit("#971 : ajoute un fichier vide")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m",
                 "#971: compose\n\nameesh-work: 971", "lot/971")
        self.git("rm", "-q", "vide.txt")
        head = self.commit("retrait du fichier vide")
        manifest = self.manifest_simple(971, source, source)
        code, payload = inclusion.run(
            self.namespace(expected=[971], head=head, manifest=manifest)
        )
        self.assertEqual(code, 1)
        entry = payload["entries"][0]
        self.assertEqual(entry["verdict"], "absent")
        self.assertEqual([c["verdict"] for c in entry["paths"]], ["absent"])

    def test_binaire_remplace_par_du_texte_reste_binaire(self) -> None:
        # Le diff d'un binaire n'a ni hunk ni en-tête ---/+++ : le chemin est
        # absent de parse_added. La comparaison des blobs le distingue d'un
        # changement de mode seul, même quand le nouveau contenu est du texte
        # (#1655 N1).
        self.git("switch", "-q", "-c", "lot/960", "main")
        (self.repo / "mix.dat").write_bytes(b"MIX\0\x01\n")
        self.commit("#960 : ajoute un binaire")
        self.write("mix.dat", "desormais du texte\n")
        source = self.commit("#960 : remplace le binaire par du texte")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m",
                 "#960: compose\n\nameesh-work: 960", "lot/960")
        head = self.rev("HEAD")
        manifest = self.manifest_simple(960, source, source)
        code, payload = inclusion.run(
            self.namespace(expected=[960], head=head, manifest=manifest)
        )
        self.assertEqual(code, 0)
        entry = payload["entries"][0]
        self.assertEqual(entry["verdict"], "partiel")
        self.assertEqual([check["verdict"] for check in entry["paths"]],
                         ["binaire"])

    def test_ligne_ajoutee_commencant_par_deux_plus(self) -> None:
        # Une ligne ajoutée « ++ … » produit une ligne de diff « +++ … » :
        # elle ne doit pas être prise pour un en-tête de fichier (#1655 N3).
        self.git("switch", "-q", "-c", "lot/800", "main")
        self.write("huit.txt", "++ entete en apparence\nsimple\n")
        source = self.commit("#800 : ajoute une ligne ++")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m",
                 "#800: compose\n\nameesh-work: 800", "lot/800")
        # la ligne « ++ » est retirée à la tête : elle doit être vue manquante
        self.write("huit.txt", "simple\n")
        head = self.commit("retrait de la ligne ++")
        manifest = self.manifest_simple(800, source, source)
        code, payload = inclusion.run(
            self.namespace(expected=[800], head=head, manifest=manifest)
        )
        self.assertEqual(code, 0)
        check = payload["entries"][0]["paths"][0]
        self.assertEqual(check["added"], 2)
        self.assertEqual(check["verdict"], "partiel")
        self.assertEqual(check["missing_sample"], ["++ entete en apparence"])

    def test_titre_qui_nie_les_admissions_est_exclu(self) -> None:
        # « Pas d'admission » (élision sans espace) nie les admissions comme
        # « aucune admission » : ses lots ne sont pas la liste attendue.
        for titre in ("Pas d'admission à la coupure", "Pas d’admissions",
                      "Aucune admission", "Sans section d'admissions"):
            manifest = pathlib.Path(self.tmp.name) / "manifeste-negation.md"
            manifest.write_text(
                f"# Manifeste\n\n## {titre}\n\n- #900\n", encoding="utf-8"
            )
            self.assertEqual(inclusion.parse_manifest(manifest).admissions, [],
                             titre)

    def test_ready_export_names_error_lots_without_inventing_ids(self) -> None:
        # #3813 : les nombres d'un motif ne sont jamais relus comme des ids.
        ready = pathlib.Path(self.tmp.name) / "prets-erreurs.txt"
        ready.write_text(
            "# paquet-candidats main f444955b2eeb code 6d89c0aeca21\n"
            "# prêts\n#100\n#200  prêt\n"
            "# erreurs\n"
            "!3506 : freeze #3506 du 26/10 20:35Z introuvable, 4096 essais\n",
            encoding="utf-8",
        )
        ids, errors = inclusion.read_ready_file(ready)
        self.assertEqual(ids, [100, 200])
        self.assertEqual(list(errors), [3506])
        self.assertIn("20:35Z", errors[3506])

    def test_ready_error_lot_absent_from_manifest_is_an_exclusion(self) -> None:
        # Témoin h-31 v4 : #3506 en erreur, absent du manifeste, n'est pas une
        # recopie manuelle ni une omission : il est consigné écarté et le
        # paquet des autres lots passe (#3813).
        ready = pathlib.Path(self.tmp.name) / "prets-erreurs.txt"
        ready.write_text(
            "# paquet-candidats main f444955b2eeb code 6d89c0aeca21\n"
            "# prêts\n#100\n# erreurs\n"
            "!3506 : cannot read the review gate: provenance unknown\n",
            encoding="utf-8",
        )
        manifest = self.manifest_simple(100, self.src100, self.c100)
        code, payload = inclusion.run(self.namespace(
            expected=[100, 3506], manifest=manifest, ready_file=[str(ready)]))
        self.assertEqual(code, 0, payload["errors"])
        self.assertEqual(payload["ready_errors"],
                         {"3506": "cannot read the review gate: provenance unknown"})
        exclusions = {item["lot"]: item for item in payload["exclusions"]}
        self.assertIn(3506, exclusions)
        self.assertIn("cannot read the review gate", exclusions[3506]["reason"])
        self.assertEqual(payload["omissions"], [])

    def test_ready_error_lot_composed_is_a_blocking_defect(self) -> None:
        # Témoin h-31 v3 : une unité que la liste calculée dit en erreur est
        # un défaut bloquant, même si son contenu semble présent (#3813).
        ready = pathlib.Path(self.tmp.name) / "prets-erreurs.txt"
        ready.write_text(
            "# prêts\n#100\n# erreurs\n"
            "!3506 : cannot read the review gate: provenance unknown\n",
            encoding="utf-8",
        )
        manifest = pathlib.Path(self.tmp.name) / "manifeste-v3.md"
        manifest.write_text(
            "# Manifeste v3\n\n"
            "| # | lot(s) | tête source | commit | note |\n"
            "|---|---|---|---|---|\n"
            "| 1 | #100 | `%s` | `%s` |  |\n"
            "| 2 | #3506 | `%s` | `%s` |  |\n"
            % (self.src100[:12], self.c100[:12],
               self.src100[:12], self.c100[:12]),
            encoding="utf-8",
        )
        code, payload = inclusion.run(self.namespace(
            expected=[100], manifest=manifest, ready_file=[str(ready)]))
        self.assertEqual(code, 1)
        self.assertTrue(any(
            "#3506" in error and "en erreur" in error
            for error in payload["errors"]), payload["errors"])

    def test_ready_error_line_without_motive_is_invalid_input(self) -> None:
        ready = pathlib.Path(self.tmp.name) / "prets-casse.txt"
        ready.write_text("!3506\n", encoding="utf-8")
        with self.assertRaises(inclusion.InputError):
            inclusion.read_ready_file(ready)

    def test_ready_error_lot_also_ready_is_invalid_input(self) -> None:
        ready = pathlib.Path(self.tmp.name) / "prets-casse.txt"
        ready.write_text("#3506\n!3506 : porte illisible\n", encoding="utf-8")
        with self.assertRaises(inclusion.InputError):
            inclusion.read_ready_file(ready)

    # -- #8395 : pliage du contrat ----------------------------------------
    def test_a_contract_fold_commit_explains_the_rewritten_paths(self) -> None:
        """Le composeur replie en-tête et fragment : le lot n'est pas amputé."""
        self.git("switch", "-q", "-c", "lot/500", "main")
        (self.repo / "docs/api/module-contract-v1.d").mkdir(
            parents=True, exist_ok=True)
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.11, 1 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n")
        self.write("docs/api/module-contract-v1.d/500.md",
                   "adds: a read; it is additive to {previous}.\n\n"
                   "## Demo\n\nThe body.\n")
        source = self.commit("#500 : contrat")
        self.git("switch", "-q", "main")
        merge = self.merge("500")
        # le commit de pliage du composeur : en-tête réécrit, fragment retiré
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.12, 2 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n"
                   "Revision 1.12 adds a read; it is additive to 1.11.\n\n"
                   "## Demo\n\nThe body.\n")
        (self.repo / "docs/api/module-contract-v1.d/500.md").unlink()
        fold = self.commit("contrat module v1 : révisions 1.12 (#500) attribuées")
        self.head = self.rev("HEAD")
        manifest = self.manifest_simple(500, source, merge)
        manifest.write_text(
            manifest.read_text(encoding="utf-8")
            + "\n## Contrat module v1\n\n"
            + "- Révisions attribuées : 1.12 (#500, fragment).\n"
            + "- Commit de composition : `%s` (en-tête, surface et "
              "`CONTRACT_VERSION` alignés ; fragments retirés).\n" % fold,
            encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(expected=[500],
                                                   manifest=manifest))
        self.assertEqual(rc, 0, payload["errors"])
        entry = payload["entries"][0]
        self.assertEqual(entry["verdict"], "présent")
        self.assertIn("replié", {check["verdict"] for check in entry["paths"]})
        self.assertFalse(payload["removed"])
        # sans la section, le même arbre est signalé : l'en-tête du lot manque
        # sous la tête et seule la lecture du paquet peut l'expliquer
        bare = self.manifest_simple(500, source, merge)
        rc, payload = inclusion.run(self.namespace(expected=[500], manifest=bare))
        self.assertEqual(payload["entries"][0]["verdict"], "partiel")
        self.assertTrue(
            any("#500" in warning and "partiel" in warning
                for warning in payload["warnings"]), payload["warnings"])

    def test_a_fold_commit_exempts_only_the_lines_it_rewrote(self) -> None:
        """B1 (#8395) : une ligne du lot hors en-tête reste exigée à la tête."""
        (self.repo / "src/ameesh/public").mkdir(parents=True, exist_ok=True)
        (self.repo / "docs/api/module-contract-v1.d").mkdir(
            parents=True, exist_ok=True)
        self.write("src/ameesh/public/__init__.py",
                   'CONTRACT_VERSION = "1.11"\n\n__all__ = []\n')
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.11, 1 January 2026**.\n")
        self.commit("base contrat")
        self.git("switch", "-q", "-c", "lot/501", "main")
        self.write("src/ameesh/public/__init__.py",
                   'CONTRACT_VERSION = "1.11"\n\n'
                   'reviewed_feature = True\n\n__all__ = []\n')
        self.write("docs/api/module-contract-v1.d/501.md",
                   "adds: a read; it is additive to {previous}.\n")
        source = self.commit("#501 : lecture publique")
        self.git("switch", "-q", "main")
        merge = self.merge("501")
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.12, 2 January 2026**.\n\n"
                   "Revision 1.12 adds a read; it is additive to 1.11.\n")
        self.write("src/ameesh/public/__init__.py",
                   'CONTRACT_VERSION = "1.12"\n\n'
                   'reviewed_feature = True\n\n__all__ = []\n')
        (self.repo / "docs/api/module-contract-v1.d/501.md").unlink()
        fold = self.commit("contrat module v1 : révisions 1.12 (#501)")
        # une unité suivante perd la ligne ajoutée par le lot hors en-tête
        self.write("src/ameesh/public/__init__.py",
                   'CONTRACT_VERSION = "1.12"\n\n__all__ = []\n')
        self.head = self.commit("composition : perte de reviewed_feature")
        manifest = self.manifest_simple(501, source, merge)
        manifest.write_text(
            manifest.read_text(encoding="utf-8")
            + "\n## Contrat module v1\n\n"
            + "- Révisions attribuées : 1.12 (#501, fragment).\n"
            + "- Commit de composition : `%s`.\n" % fold,
            encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(expected=[501],
                                                   manifest=manifest))
        self.assertEqual(rc, 1)
        entry = payload["entries"][0]
        checks = {check["path"]: check for check in entry["paths"]}
        public = checks["src/ameesh/public/__init__.py"]
        self.assertEqual(public["verdict"], "absent", public)
        self.assertIn("reviewed_feature = True",
                      " ".join(public["missing_sample"]))
        self.assertEqual(
            checks["docs/api/module-contract-v1.d/501.md"]["verdict"], "replié")

    def test_a_cited_fold_commit_touching_other_files_is_refused(self) -> None:
        """cx2 (#8395) : un commit cité qui retire du contenu hors contrat
        ne vaut pas exemption."""
        (self.repo / "docs/api/module-contract-v1.d").mkdir(
            parents=True, exist_ok=True)
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.11, 1 January 2026**.\n")
        self.write("feature.py", "reviewed_feature = True\n")
        base = self.commit("base")
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.12, 2 January 2026**.\n")
        self.write("feature.py", "")
        cited = self.commit("faux pliage")
        self.head = cited
        manifest = self.manifest_simple(7, base, base)
        manifest.write_text(
            manifest.read_text(encoding="utf-8")
            + "\n## Contrat module v1\n\n"
            + "- Révisions attribuées : 1.12 (#7, fragment).\n"
            + "- Commit de composition : `%s`.\n" % cited,
            encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(expected=[7],
                                                   manifest=manifest))
        self.assertEqual(rc, 1)
        self.assertTrue(
            any("hors du contrat module v1" in error
                for error in payload["errors"]), payload["errors"])

    def test_a_fold_commit_must_keep_the_fragment_sections(self) -> None:
        """#8395 : une section du fragment perdue au pliage est refusée."""
        self.git("switch", "-q", "-c", "lot/502", "main")
        (self.repo / "docs/api/module-contract-v1.d").mkdir(
            parents=True, exist_ok=True)
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.11, 1 January 2026**.\n")
        self.write("docs/api/module-contract-v1.d/502.md",
                   "adds: a read; it is additive to {previous}.\n\n"
                   "## Demo\n\nThe body.\n")
        source = self.commit("#502 : contrat")
        self.git("switch", "-q", "main")
        merge = self.merge("502")
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.12, 2 January 2026**.\n\n"
                   "Revision 1.12 adds a read; it is additive to 1.11.\n")
        (self.repo / "docs/api/module-contract-v1.d/502.md").unlink()
        fold = self.commit("contrat module v1 : révisions 1.12 (#502)")
        self.head = self.rev("HEAD")
        manifest = self.manifest_simple(502, source, merge)
        manifest.write_text(
            manifest.read_text(encoding="utf-8")
            + "\n## Contrat module v1\n\n"
            + "- Révisions attribuées : 1.12 (#502, fragment).\n"
            + "- Commit de composition : `%s`.\n" % fold,
            encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(expected=[502],
                                                   manifest=manifest))
        self.assertEqual(rc, 1)
        self.assertTrue(
            any("ligne(s) pliée(s) absente(s) du contrat" in error
                for error in payload["errors"]), payload["errors"])

    def test_a_delete_only_lot_is_not_absent(self) -> None:
        """B2 (#8395) : un lot qui ne fait que retirer des lignes reste
        présent quand une autre unité touche ensuite le fichier."""
        self.write("feature.py", "keep = 1\nremove = 2\n")
        self.commit("base feature")
        self.git("switch", "-q", "-c", "lot/503", "main")
        self.write("feature.py", "keep = 1\n")
        source = self.commit("#503 : retire remove")
        self.git("switch", "-q", "main")
        merge = self.merge("503")
        self.write("feature.py", "keep = 1\nother = 3\n")
        self.head = self.commit("autre unité touche feature.py")
        manifest = self.manifest_simple(503, source, merge)
        rc, payload = inclusion.run(self.namespace(expected=[503],
                                                   manifest=manifest))
        self.assertEqual(rc, 0, payload["errors"])
        entry = payload["entries"][0]
        self.assertEqual(entry["verdict"], "présent")
        check = {item["path"]: item for item in entry["paths"]}["feature.py"]
        self.assertEqual(check["verdict"], "adapté", check)

    def test_a_legacy_paragraph_cannot_be_deleted_by_the_fold(self) -> None:
        """B1 legacy (#8395) : supprimer un paragraphe n'est pas le renuméroter."""
        (self.repo / "docs/api").mkdir(parents=True, exist_ok=True)
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.11, 1 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n")
        self.commit("base contrat 1.11")
        self.git("switch", "-q", "-c", "lot/504", "main")
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.12, 2 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n"
                   "Revision 1.12 adds reviewed_feature (#504); it is additive "
                   "to 1.11.\n")
        source = self.commit("#504 : ancien format")
        self.git("switch", "-q", "main")
        merge = self.merge("504")
        # faux pliage : en-tête 1.13, paragraphe du lot entièrement supprimé
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.13, 3 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n")
        fold = self.commit("faux pliage legacy")
        self.head = self.rev("HEAD")
        manifest = self.manifest_simple(504, source, merge)
        manifest.write_text(
            manifest.read_text(encoding="utf-8")
            + "\n## Contrat module v1\n\n"
            + "- Révisions attribuées : 1.13 (#504, révision écrite).\n"
            + "- Commit de composition : `%s`.\n" % fold,
            encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(expected=[504],
                                                   manifest=manifest))
        self.assertEqual(rc, 1)
        self.assertTrue(
            any("sans réécriture correspondante" in error
                or "absente de la liste des révisions" in error
                for error in payload["errors"]), payload["errors"])

    def test_a_legacy_paragraph_is_renumbered_and_kept(self) -> None:
        """B1 legacy (#8395) : une renumérotation légitime est acceptée."""
        (self.repo / "docs/api").mkdir(parents=True, exist_ok=True)
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.11, 1 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n")
        self.commit("base contrat 1.11")
        self.git("switch", "-q", "-c", "lot/505", "main")
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.12, 2 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n"
                   "Revision 1.13 adds reviewed_feature (#505); it is additive "
                   "to 1.12.\n")
        source = self.commit("#505 : ancien format")
        self.git("switch", "-q", "main")
        merge = self.merge("505")
        # le pliage renumérote le paragraphe 1.13 → 1.12, référence 1.12 → 1.11
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.12, 3 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n"
                   "Revision 1.12 adds reviewed_feature (#505); it is additive "
                   "to 1.11.\n")
        fold = self.commit("contrat module v1 : révisions 1.12 (#505)")
        self.head = self.rev("HEAD")
        manifest = self.manifest_simple(505, source, merge)
        manifest.write_text(
            manifest.read_text(encoding="utf-8")
            + "\n## Contrat module v1\n\n"
            + "- Révisions attribuées : 1.12 (#505, révision écrite).\n"
            + "- Commit de composition : `%s`.\n" % fold,
            encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(expected=[505],
                                                   manifest=manifest))
        self.assertEqual(rc, 0, payload["errors"])
        self.assertEqual(payload["entries"][0]["verdict"], "présent")

    def test_a_fold_commit_cannot_remove_a_section_line(self) -> None:
        """N (#8395) : une ligne de section qui ressemble à une révision n'est
        pas dans la liste des révisions et ne peut pas être exemptée."""
        (self.repo / "docs/api").mkdir(parents=True, exist_ok=True)
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.11, 1 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n\n"
                   "## Compatibility\n\n"
                   "Revision 1.8 adds `ameesh.public.connectors`; it is "
                   "additive to 1.7.\n")
        self.commit("base contrat 1.11")
        self.git("switch", "-q", "-c", "lot/506", "main")
        (self.repo / "docs/api/module-contract-v1.d").mkdir(
            parents=True, exist_ok=True)
        self.write("docs/api/module-contract-v1.d/506.md",
                   "adds: a read; it is additive to {previous}.\n")
        source = self.commit("#506 : fragment")
        self.git("switch", "-q", "main")
        merge = self.merge("506")
        # faux pliage : la ligne de section disparaît, la révision est ajoutée
        self.write("docs/api/module-contract-v1.md",
                   "Contract revision: **1.12, 2 January 2026**.\n\n"
                   "Revision 1.11 adds eleven (#11); it is additive to 1.10.\n"
                   "Revision 1.12 adds a read; it is additive to 1.11.\n\n"
                   "## Compatibility\n\n")
        (self.repo / "docs/api/module-contract-v1.d/506.md").unlink()
        fold = self.commit("contrat module v1 : révisions 1.12 (#506)")
        self.head = self.rev("HEAD")
        manifest = self.manifest_simple(506, source, merge)
        manifest.write_text(
            manifest.read_text(encoding="utf-8")
            + "\n## Contrat module v1\n\n"
            + "- Révisions attribuées : 1.12 (#506, fragment).\n"
            + "- Commit de composition : `%s`.\n" % fold,
            encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(expected=[506],
                                                   manifest=manifest))
        self.assertEqual(rc, 1)
        self.assertTrue(
            any("hors de la liste des révisions" in error
                for error in payload["errors"]), payload["errors"])

    def test_a_stacked_lot_amending_a_folded_fragment_is_not_blocking(self) -> None:
        """#9662 : deux lots empilés modifient le même fragment ; le pliage le
        supprime et le second lot n'est pas cité dans la révision attribuée.
        Le fragment supprimé n'est pas une omission : la ligne réécrite est
        « partiel » (à lire), jamais « absent » (bloquant)."""
        base_contract = (
            "Contract revision: **1.15, 1 December 2026**.\n\n"
            "Revision 1.14 adds fourteen (#14); it is additive to 1.13.\n"
            "Revision 1.15 adds fifteen (#15); it is additive to 1.14.\n\n"
            "## Body\n\n"
            "<!-- contract-revision-sections: the packet composer folds "
            "sections here -->\n\n"
            "End.\n")
        surface = (
            '{\n  "schema": "ameesh-module-contract-surface/1",\n'
            '  "contract": "1.15",\n'
            '  "document": "docs/api/module-contract-v1.md"\n}\n')
        version = (
            '"""Public contract surfaces."""\n\n'
            '#: revision of the written contract served by this package\n'
            'CONTRACT_VERSION = "1.15"\n')
        (self.repo / "docs/api/module-contract-v1.d").mkdir(parents=True)
        (self.repo / "src/ameesh/public").mkdir(parents=True)
        self.write("docs/api/module-contract-v1.md", base_contract)
        self.write("docs/api/module-contract-v1.surface.json", surface)
        self.write("src/ameesh/public/__init__.py", version)
        self.commit("base contrat 1.15")

        self.git("switch", "-q", "-c", "lot/500", "main")
        self.write("docs/api/module-contract-v1.d/500.md",
                   "adds: first line of the read; it is additive to "
                   "{previous}.\nsecond line of the read, unchanged.\n\n"
                   "## Demo\n\nThe demo body.\n")
        self.write("code500.txt", "v1\n")
        source500 = self.commit("#500 : fragment")
        self.git("switch", "-q", "main")
        merge500 = self.merge("500")

        # le second lot est empilé sur le premier et amende son fragment
        self.git("switch", "-q", "-c", "lot/600", "lot/500")
        self.write("docs/api/module-contract-v1.d/500.md",
                   "adds: first line of the read; it is additive to "
                   "{previous}.\nsecond line of the read, rewritten.\n"
                   "a third line added by the stacked lot.\n\n"
                   "## Demo\n\nThe demo body.\n")
        self.write("code600.txt", "v2\n")
        source600 = self.commit("#600 : correction du fragment")
        self.git("switch", "-q", "main")
        merge600 = self.merge("600")

        fragments = cf.read_fragments(self.repo)
        fold = cf.plan_fold(base_contract, base_contract, surface, version,
                            fragments, {}, [500, 600], "2026-12-02")
        changed = cf.apply_fold(self.repo, fold)
        self.assertEqual(sorted(changed), [
            "docs/api/module-contract-v1.d/500.md",
            "docs/api/module-contract-v1.md",
            "docs/api/module-contract-v1.surface.json",
            "src/ameesh/public/__init__.py",
        ])
        self.git("add", "-A")
        self.git("commit", "-q", "-m",
                 "contrat module v1 : révisions 1.16 (#500) attribuées")
        fold_commit = self.rev("HEAD")
        self.head = fold_commit
        manifest = pathlib.Path(self.tmp.name) / "manifeste-500-600.md"
        manifest.write_text(
            textwrap.dedent(
                """\
                # Manifeste

                | # | lot(s) | tête source | commit | note |
                |---|---|---|---|---|
                | 1 | #500 | `{s500}` | `{m500}` |  |
                | 2 | #600 | `{s600}` | `{m600}` |  |

                ## Contrat module v1

                - Révisions attribuées : 1.16 (#500, fragment).
                - Commit de composition : `{fold}`.
                """
            ).format(s500=source500[:12], m500=merge500[:12],
                     s600=source600[:12], m600=merge600[:12],
                     fold=fold_commit),
            encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(
            expected=[500, 600], manifest=manifest))
        self.assertEqual(rc, 0, payload["errors"])
        verdicts = {entry["lots"][0]: entry["verdict"]
                    for entry in payload["entries"]}
        self.assertEqual(verdicts[500], "partiel", payload["entries"])
        self.assertEqual(verdicts[600], "présent", payload["entries"])
        checks = {check["path"]: check
                  for check in payload["entries"][0]["paths"]}
        check = checks["docs/api/module-contract-v1.d/500.md"]
        self.assertEqual(check["verdict"], "partiel", check)
        self.assertIn("second line of the read, unchanged",
                      " ".join(check["missing_sample"]))
        self.assertIn("fichier retiré par le pliage", check["note"])
        self.assertTrue(
            any("#500" in warning and "partiel" in warning
                for warning in payload["warnings"]), payload["warnings"])
        # sans la section de pliage, la disparition du fragment reste absente
        bare = pathlib.Path(self.tmp.name) / "manifeste-500-600-nu.md"
        bare.write_text(
            manifest.read_text(encoding="utf-8").split(
                "\n## Contrat module v1")[0] + "\n", encoding="utf-8")
        rc, payload = inclusion.run(self.namespace(
            expected=[500, 600], manifest=bare))
        self.assertEqual(rc, 1)
        verdicts = {entry["lots"][0]: entry["verdict"]
                    for entry in payload["entries"]}
        self.assertEqual(verdicts[500], "absent")

    # -- helpers de banc ---------------------------------------------------
    def ecrire_manifeste_sans_admissions(self) -> None:
        self.manifest.write_text(
            textwrap.dedent(
                """\
                # Manifeste sans section d'admissions

                | # | lot(s) | tête source | commit | note |
                |---|---|---|---|---|
                | 1 | #100 | `%s` | `%s` |  |
                """
            ) % (self.src100[:12], self.c100[:12]),
            encoding="utf-8",
        )

    def manifest_simple(self, lot: int, source: str, commit: str) -> pathlib.Path:
        """Manifeste à une entrée de composition, sans liste d'admissions."""
        manifest = pathlib.Path(self.tmp.name) / f"manifeste-{lot}.md"
        manifest.write_text(
            textwrap.dedent(
                """\
                # Manifeste

                | # | lot(s) | tête source | commit | note |
                |---|---|---|---|---|
                | 1 | #%d | `%s` | `%s` |  |
                """
            ) % (lot, source[:12], commit[:12]),
            encoding="utf-8",
        )
        return manifest


if __name__ == "__main__":
    unittest.main()
