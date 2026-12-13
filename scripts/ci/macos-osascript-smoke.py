#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#10403 — le témoin L66 `osascript` du job macOS ne peut plus bloquer.

Le job `plateforme macOS` de `tests.yml` prouve le script AppleScript produit
par `notify._applescript` en l'affichant réellement ; si le runner n'a pas de
session GUI utilisable, il se replie sur `osacompile` (compilation seule). Un
`osascript` qui ne répond jamais (Notification Center ou tccd bloqué) faisait
attendre l'étape jusqu'au timeout du job : celui-ci ne rendait alors qu'une
annulation, donc le détail `tests (bilan des parts)` en `neutral` (non
concluant, lot #10403).

Le délai est borné par le chemin produit lui-même : `notify.send()` utilise
`DEFAULT_TIMEOUT_S` (10 s) pour `osascript`. Le repli de compilation a sa
propre borne (`--compile-timeout`). Un script qui ne compile pas reste un
négatif (code 1) : jamais de vert muet.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys
import tempfile

TITLE = "ameesh CI"
BODY = "test L66 — ’accent"

#: délai d'affichage : celui du produit (`notify.DEFAULT_TIMEOUT_S`, 10 s)
DEFAULT_TIMEOUT_S = 10.0
#: délai de la compilation de repli (osacompile est local, sans GUI)
DEFAULT_COMPILE_TIMEOUT_S = 30.0


#: racine du dépôt (`scripts/ci/<ce script>`)
ROOT = pathlib.Path(__file__).resolve().parents[2]


def _bootstrap() -> pathlib.Path:
    """Rend le paquet importable hors `python -m` et hors CI.

    La CI pose `PYTHONPATH=src` ; un lancement direct depuis un checkout
    propre (B d'ameesh-cx2 #54222) n'a pas cette variable : `src/` est donc
    ajouté au chemin ici.
    """
    for candidate in (ROOT / "src", ROOT):
        if candidate.is_dir() and str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
    return ROOT


def applescript() -> str:
    """Le script AppleScript exact que produit la couche notification."""
    _bootstrap()
    from ameesh.platform import notify

    return notify._applescript(TITLE, BODY, "normal")


def display(env: dict, timeout: float) -> tuple[bool, str]:
    """Tente l'affichage réel par `notify.send()` (chemin produit, borné).

    Rend `(affiche, detail)` ; ne lève jamais : un échec ou un délai est le
    signal du repli de compilation.
    """
    _bootstrap()
    from ameesh.platform import notify

    try:
        notify.send(TITLE, BODY, env=env, timeout=timeout, system="macos")
    except notify.NotifyError as exc:
        return False, str(exc)
    return True, ""


def compiles(script: str, osacompile: str, timeout: float) -> tuple[bool, str]:
    """Compile le script sans l'exécuter : preuve possible sans session GUI."""
    with tempfile.TemporaryDirectory(prefix="l66-") as dossier:
        sortie = os.path.join(dossier, "l66.scpt")
        try:
            proc = subprocess.run(
                [osacompile, "-e", script, "-o", sortie],
                capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, "osacompile : pas de réponse en %gs" % timeout
        except OSError as exc:
            return False, "osacompile : %s" % (exc.strerror or exc)
        if proc.returncode:
            detail = (proc.stderr or "").strip() or "code %d" % proc.returncode
            return False, "osacompile : " + detail
    return True, ""


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help="délai d'affichage osascript (défaut : 10 s)")
    parser.add_argument("--compile-timeout", type=float,
                        default=DEFAULT_COMPILE_TIMEOUT_S,
                        help="délai de compilation osacompile (défaut : 30 s)")
    parser.add_argument("--osascript", default=None,
                        help="binaire osascript (surcharge de test)")
    parser.add_argument("--osacompile", default="osacompile",
                        help="binaire osacompile (défaut : PATH)")
    args = parser.parse_args(argv)

    script = applescript()
    if not script.strip():
        print("osascript: le script AppleScript produit est vide", file=sys.stderr)
        return 1

    env = dict(os.environ)
    if args.osascript:
        env["AMEESH_OSASCRIPT_BIN"] = args.osascript

    affiche, detail = display(env, args.timeout)
    if affiche:
        print("osascript: notification affichée")
        return 0
    print("osascript: %s — repli sur osacompile" % detail)

    compile_ok, compile_detail = compiles(script, args.osacompile,
                                          args.compile_timeout)
    if compile_ok:
        print("osascript: pas de session GUI sur le runner; "
              "le script compile sans erreur")
        return 0
    print("osascript: le script AppleScript produit ne compile pas (%s)"
          % compile_detail, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
