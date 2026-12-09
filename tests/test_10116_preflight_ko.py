# SPDX-License-Identifier: AGPL-3.0-only
"""#10116 — préflight staging : cause du ko et retour récent d'un hôte.

Incident du 09/12/2026 : le préflight de staging 2.13.7 a conclu `ko` sur
ameesh-agents-1 six secondes après le retour de la VM ; le journal ne portait
que « echec du preflight », sans la raison `echec_agent` de vm.sh, et les
exécuteurs n'étaient pas encore relancés. Les tests de ce module couvrent les
deux moitiés du correctif :

* `staging.sh` garde la sortie de `verifier`, en extrait une cause bornée et
  expurgée, et réessaie un hôte d'agents dont le retour est récent ;
* `vm.sh agents retour-recent` nomme ce retour (HH:MM UTC) depuis
  `host_lifecycle`, prises ouvertes.

Le banc d'intégration du staging (test_1155_staging) exerce la boucle de
réessai et un ko persistant ; ici, la lecture du retour et l'extraction de la
cause sont vérifiées sans base ni VM.
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy/mise-a-jour"
VM = DEPLOY / "vm.sh"
STAGING = DEPLOY / "staging.sh"


def extraire_fonction(texte: str, nom: str) -> str:
    debut = texte.index("%s() {" % nom)
    fin = texte.index("\n}\n", debut) + 3
    return texte[debut:fin]


def code_retour_recent() -> str:
    """Le python embarqué de `retour_recent_agents`, sans le shell autour."""
    texte = VM.read_text(encoding="utf-8")
    bloc = texte[texte.index("retour_recent_agents() {"):]
    return bloc.split("python_agents -c '", 1)[1].split(
        "' \"$HOTE_AGENTS\" \"$seuil\"", 1)[0]


class RetourRecentTest(unittest.TestCase):
    """La lecture de `host_lifecycle` décide seule du retour récent."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ameesh-10116-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        paquet = self.root / "ameesh"
        paquet.mkdir()
        (paquet / "__init__.py").write_text("")
        (paquet / "config.py").write_text(
            "def load():\n    return object()\n")
        # Base factice : les lignes viennent de FAKE_DB_ROWS ; une erreur
        # déclarée simule la base illisible (code 3, jamais « récent »).
        (paquet / "db.py").write_text(
            "import json, os\n"
            "class Conn:\n"
            "    def __init__(self, lignes): self.lignes = lignes\n"
            "    def query(self, sql, params):\n"
            "        assert 'host_lifecycle' in sql, sql\n"
            "        return self.lignes\n"
            "    def close(self): pass\n"
            "def connect(cfg):\n"
            "    if os.environ.get('FAKE_DB_ERREUR'):\n"
            "        raise RuntimeError('base injoignable')\n"
            "    return Conn(json.loads(os.environ.get('FAKE_DB_ROWS', '[]')))\n")
        self.code = code_retour_recent()

    def lire(self, lignes, *, seuil=900, erreur=False):
        env = dict(os.environ, PYTHONPATH=str(self.root),
                   FAKE_DB_ROWS=json.dumps(lignes))
        env.pop("FAKE_DB_ERREUR", None)
        if erreur:
            env["FAKE_DB_ERREUR"] = "1"
        return subprocess.run(
            [sys.executable, "-c", self.code, "ameesh-agents-1", str(seuil)],
            env=env, capture_output=True, text=True, timeout=60)

    def ligne(self, mode="returning", ouvert=True, age=6.0, stamp=None):
        if stamp is None:
            stamp = datetime.datetime(
                2026, 12, 9, 5, 31, tzinfo=datetime.timezone.utc).timestamp()
        return {"mode": mode, "claims_open": ouvert, "age_s": age,
                "updated_ts": stamp}

    def test_un_retour_recent_nomme_l_heure_utc(self):
        p = self.lire([self.ligne()])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "05:31\n")

    def test_available_avec_prises_ouvertes_est_un_retour_recent(self):
        p = self.lire([self.ligne(mode="available", age=120.0)])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "05:31\n")

    def test_un_retour_trop_ancien_n_est_pas_recent(self):
        p = self.lire([self.ligne(age=901.0)])
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "")
        # Le seuil est un argument : le même âge redevient récent à 1200 s.
        p = self.lire([self.ligne(age=901.0)], seuil=1200)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "05:31\n")

    def test_prises_fermees_ou_drainage_ne_sont_pas_un_retour_recent(self):
        for ligne in (self.ligne(ouvert=False),
                      self.ligne(mode="draining"),
                      self.ligne(mode="lost")):
            with self.subTest(ligne=ligne):
                p = self.lire([ligne])
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(p.stdout, "")

    def test_une_ligne_absente_ou_incomplete_ne_conclut_pas(self):
        for lignes in ([], [self.ligne(age=None)],
                       [{"mode": "returning", "claims_open": True, "age_s": 6.0}]):
            with self.subTest(lignes=lignes):
                p = self.lire(lignes)
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(p.stdout, "")

    def test_une_base_illisible_rend_non_concluant(self):
        p = self.lire([], erreur=True)
        self.assertEqual(p.returncode, 3, p.stderr)

    def test_le_seuil_est_valide_et_transmis(self):
        fonction = extraire_fonction(VM.read_text(encoding="utf-8"),
                                     "retour_recent_agents")
        # Stub : le dernier argument est le seuil ; aucune base lue.
        script = fonction + ("\npython_agents() { printf '%s\\n' \"${@: -1}\"; }\n"
                             "retour_recent_agents\n")
        for valeur, attendu in (("123", "123"), ("0", "900"),
                                ("-1", "900"), ("abc", "900"), ("", "900")):
            with self.subTest(valeur=valeur):
                env = dict(os.environ, HOTE_AGENTS="ameesh-agents-1",
                           STAGING_RETOUR_RECENT_S=valeur)
                p = subprocess.run(["bash", "-c", script], env=env,
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(p.stdout.strip(), attendu)


class ResumePreflightTest(unittest.TestCase):
    """La trace d'un ko porte une cause bornée, sans secret ni journalctl."""

    def setUp(self):
        self.texte = STAGING.read_text(encoding="utf-8")
        self.fonction = extraire_fonction(self.texte, "resume_preflight")

    def resume(self, sortie):
        p = subprocess.run(
            ["bash", "-c", self.fonction + '\nresume_preflight "$1"\n',
             "banc", sortie],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.rstrip("\n")

    def test_un_echec_agent_donne_la_persona_et_la_raison(self):
        sortie = (
            "== ameesh-agents-1\n"
            "== alpha\n"
            "alpha : unité inactive ou journal inaccessible — journalctl --user "
            "-u ameesh-runner-agent@alpha.service -n 50 (utilisateur ameesh sur "
            "root@10.77.0.3)\n"
            "beta : bail absent, étranger ou expiré, ou preuve illisible — "
            "journalctl --user -u ameesh-runner-agent@beta.service -n 50\n"
            "contrôles en échec\n")
        detail = self.resume(sortie)
        self.assertIn("alpha : unité inactive ou journal inaccessible", detail)
        self.assertIn("beta : bail absent", detail)
        self.assertNotIn("journalctl", detail)

    def test_sans_echec_agent_la_derniere_etape_est_nommee(self):
        detail = self.resume(
            "== code installé sur ameesh-agents-1\n"
            "relevé du code impossible\n"
            "contrôles en échec\n")
        self.assertIn("code installé sur ameesh-agents-1", detail)
        self.assertIn("relevé du code impossible", detail)
        self.assertNotIn("contrôles en échec", detail)

    def test_le_texte_est_expurge_et_borne(self):
        detail = self.resume(
            "== alpha\nbail absent — postgresql://u:secret@db/x refuse "
            "Bearer abc.def et Basic dXNlcjpwYXNz " + "x" * 1000 + "\n")
        self.assertIn("<dsn>", detail)
        self.assertIn("<credentials>", detail)
        self.assertNotIn("secret", detail)
        self.assertNotIn("abc.def", detail)
        self.assertNotIn("dXNlcjpwYXNz", detail)
        self.assertLessEqual(len(detail), 200)

    def test_l_expurgation_reprend_celle_de_public_reason(self):
        # Mêmes règles que public_reason (#6761) : un identifiant porté par un
        # en-tête d'autorisation ne doit pas survivre dans la trace.
        for entete in ("Bearer eyJhbGciOi.eyJzdWIi.sig",
                       "basic dXNlcjpwYXNz"):
            with self.subTest(entete=entete):
                detail = self.resume("== alpha\nbail absent — %s\n" % entete)
                self.assertIn("<credentials>", detail)
                self.assertNotIn(entete.split()[1], detail)


class CablageTest(unittest.TestCase):
    def test_staging_transmet_le_seuil_et_ne_sonde_que_les_vm_d_agents(self):
        texte = STAGING.read_text(encoding="utf-8")
        self.assertIn('STAGING_RETOUR_RECENT_S="$STAGING_RETOUR_RECENT_S"',
                      texte)
        self.assertIn('preflight_retour=$(exec_hote "$nom" retour-recent',
                      texte)
        self.assertIn('[ "$(mode_de "$nom")" = agents ]', texte)
        self.assertIn('resume_preflight "$preflight_sortie"', texte)
        # #10116 (B1) : la reprise est bornée par $SECONDS, jamais par un
        # nombre d'essais calculé à l'avance.
        self.assertIn('preflight_debut=$SECONDS', texte)
        self.assertNotIn('PREFLIGHT_ESSAIS', texte)

    def test_vm_sh_dispatche_retour_recent(self):
        texte = VM.read_text(encoding="utf-8")
        self.assertIn("retour-recent) retour_recent_agents ;;", texte)
        self.assertIn("redemarrer|controler|verifier|retour-recent|installer", texte)
        self.assertIn("FROM host_lifecycle WHERE host = %s", texte)


if __name__ == "__main__":
    unittest.main()
