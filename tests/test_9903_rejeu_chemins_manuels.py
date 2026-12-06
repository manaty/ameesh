# SPDX-License-Identifier: AGPL-3.0-only
"""#9903 — rejeu des contrats de rôle après les migrations hors staging/poste.

N de l'auditeur sur #9897 : sans défaut EXECUTE, une fonction révoquée de
PUBLIC posée par un `ameesh migrate` hors de `staging.sh`/`poste.sh` resterait
inaccessible à l'exécutant jusqu'au rejeu.

Témoins :
- `installer-serveur.sh` et `basculer-mesh.sh copier` enchaînent
  `ameesh.droits_roles` juste après leur `ameesh migrate`, sans masquer son
  code (pas de tube), avec le nom de l'exécutant configuré ;
- le StatefulSet Kubernetes dit pourquoi il n'a rien à rejouer ;
- la marche manuelle (fenêtre non additive, rollback) nomme le geste.
"""
from __future__ import annotations

import os
import unittest

from tests.support import REPO


def _read(*parts: str) -> str:
    with open(os.path.join(REPO, *parts), encoding="utf-8") as fh:
        return fh.read()


class ManualMigrationReplayTest(unittest.TestCase):
    def _after_migrate(self, text: str, migrate: str) -> str:
        start = text.index(migrate)
        lines = text[start:].splitlines()
        # première ligne exécutée après celle du migrate (commentaires sautés)
        for line in lines[1:]:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") \
                    and not stripped.startswith("printf -v role_executor"):
                return stripped
        self.fail("rien après %r" % migrate)

    def test_installer_serveur_replays_after_migrate(self):
        text = _read("deploy", "serveur", "installer-serveur.sh")
        nxt = self._after_migrate(text, 'runuser -l ameesh -c "ameesh migrate"')
        self.assertIn("-m ameesh.droits_roles --sql-dir $SRC/deploy/sql", nxt)
        self.assertIn("AMEESH_EXECUTOR_ROLE=$role_executor", nxt)
        self.assertNotIn("|", nxt)

    def test_basculer_mesh_replays_after_migrate(self):
        text = _read("deploy", "serveur", "basculer-mesh.sh")
        nxt = self._after_migrate(
            text, "runuser -l ameesh -c 'ameesh migrate && ameesh doctor'")
        self.assertIn(
            "-m ameesh.droits_roles --sql-dir /opt/ameesh/src/deploy/sql", nxt)
        self.assertIn("AMEESH_EXECUTOR_ROLE=", nxt)
        self.assertNotIn("| tail", nxt)
        self.assertIn('"${ROLE_EXECUTOR:-ameesh_executor}"', text)

    def test_k8s_and_manual_window_documented(self):
        self.assertIn("rien à rejouer ici (#9903)",
                      _read("deploy", "k8s", "statefulset.yaml"))
        doc = _read("docs", "DEPLOIEMENT-HOTE-AGENTS.md")
        self.assertIn("rejeu des contrats obligatoire\n(#9903)", doc)
        self.assertIn("`ameesh.droits_roles`", doc)


if __name__ == "__main__":
    unittest.main()
