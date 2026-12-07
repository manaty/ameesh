# SPDX-License-Identifier: AGPL-3.0-only
"""#9953 — un texte du registre recopié au dépôt public passe par la garde #9934.

Le composeur (corps de PR de paquet) et la release (notes, docs/releases,
release GitHub) recopient des titres et des motifs de lots. Le registre n'est
pas public, le dépôt l'est : un titre qui cite un client y rougit la garde
``scripts/garde-confidentialite-clients.py`` (paquet h-20261207-04). Ces
textes sont lus ici avec les empreintes du dépôt publié : un titre qui cite un
client devient « lot #N », une autre ligne citante est remplacée par
:data:`MASKED_LINE`. La composition et la release continuent.

Le dépôt sans garde (ni script ni fichier d'empreintes) n'est pas filtré,
comme sa CI. Une garde incomplète (un seul des deux fichiers) ou illisible ne
peut rien vérifier : tous les titres deviennent « lot #N » et toute ligne du
texte publié est masquée, sauf celles que l'appelant déclare sûres (gabarit
sans contenu du registre). Jamais de citation muette (revue impl-11 sur
32fade67).
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile

GUARD = os.path.join("scripts", "garde-confidentialite-clients.py")
PRINTS = os.path.join("tests", "client_fingerprints.txt")

MASKED_LINE = "(ligne masquée : nom de client, #9953)"


def _load_guard(path: str):
    spec = importlib.util.spec_from_file_location("garde_confidentialite_9953", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PublicText:
    """Les textes publiables d'un dépôt, selon ses empreintes de clients."""

    def __init__(self, root: str):
        self.scanner = None
        #: motif d'une garde présente mais illisible ("" : lisible ou absente)
        self.unreadable = ""
        guard = os.path.join(str(root), GUARD)
        prints = os.path.join(str(root), PRINTS)
        present = [os.path.isfile(guard), os.path.isfile(prints)]
        if not any(present):
            return                        # dépôt sans garde : non filtré
        if not all(present):
            self.unreadable = "garde incomplète : %s absent" % (
                GUARD if not present[0] else PRINTS)
            return
        try:
            module = _load_guard(guard)
            self.scanner = module.Scanner(module.Fingerprints.load(prints))
        except Exception as exc:  # noqa: BLE001 - garde illisible : on masque
            self.unreadable = str(exc) or type(exc).__name__

    @classmethod
    def at(cls, repo: str, rev: str) -> "PublicText":
        """La garde et les empreintes de `rev` (la release lit la cible, le
        checkout de l'opérateur peut être en retard, comme version-level.py)."""
        with tempfile.TemporaryDirectory(prefix="garde-9953-") as root:
            def git(*args):
                return subprocess.run(["git", "-C", str(repo), *args],
                                      capture_output=True)
            if git("rev-parse", "-q", "--verify", "%s^{commit}" % rev).returncode:
                public = cls(root)
                public.unreadable = "révision %r illisible" % rev
                return public
            for rel in (GUARD, PRINTS):
                spec = "%s:%s" % (rev, rel.replace(os.sep, "/"))
                if git("cat-file", "-e", spec).returncode:
                    continue          # absent : `cls(root)` dit sans garde ou incomplète
                path = os.path.join(root, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as handle:
                    handle.write(git("show", spec).stdout)
            return cls(root)

    def cites(self, text: str) -> bool:
        return self.scanner is not None and bool(self.scanner.scan_text(str(text or "")))

    def title(self, lot: int, title: str) -> str:
        """Le titre, ou « lot #N » s'il cite un client (ou garde illisible)."""
        if not str(title or "").strip():
            return title
        if self.unreadable or self.cites(title):
            return "lot #%d" % lot
        return title

    def lines(self, text: str, safe=()) -> str:
        """Le texte, chaque ligne qui cite un client remplacée par MASKED_LINE.

        Garde illisible ou incomplète : toute ligne non vide est masquée, sauf
        celles de `safe` (lignes du gabarit de l'appelant, sans texte du
        registre)."""
        # découpe de la garde (`splitlines` : CR, U+2028… sont des fins de
        # ligne), rendue en `\n` ; la fin de ligne finale est gardée (N #9955)
        text = str(text)
        lines = text.splitlines()
        tail = "\n" if text.splitlines(keepends=True)[-1:] != lines[-1:] else ""
        if self.unreadable:
            keep = {str(line) for line in safe}
            return "\n".join(line if not line.strip() or line in keep else MASKED_LINE
                             for line in lines) + tail
        if self.scanner is None or not self.cites(text):
            return text
        # la garde lit ligne à ligne, puis par paires (nom coupé par la fin
        # de ligne) : une paire citante perd ses deux lignes
        for _ in range(len(lines)):
            numbers = self.scanner.scan_text("\n".join(lines))
            if not numbers:
                break
            for number in numbers:
                pair = not self.cites(lines[number - 1])
                lines[number - 1] = MASKED_LINE
                if pair and number < len(lines):
                    lines[number] = MASKED_LINE
        return "\n".join(lines) + tail
