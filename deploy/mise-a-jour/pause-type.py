#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#9573 : classer la pause lisible au registre (`ameesh show --json`).

Sort « budget », « sommeil », « opérateur » ou rien (aucune pause). Une pause
budgétaire est un plafond de dépense ; le sommeil automatique du découpage
(#3256 §2.3) est l'état sain d'une feuille de route épuisée ; une pause
opérateur est le seul geste humain qui doit encore signaler l'hôte comme non
vérifié (#7717).

La raison du sommeil est reconnue par la même forme exacte que
`file_decoupage.is_sleep_reason` (#4525) : une raison humaine qui y
ressemblerait, sans la sentinelle complète, reste une pause opérateur. Ce
fichier est volontairement autonome (ni base, ni import d'ameesh) : les
scripts de mise à jour l'appellent avec le python de l'hôte, avant toute
installation.
"""
from __future__ import annotations

import json
import re
import sys

#: Même expression que `file_decoupage.SLEEP_REASON_RE` (#4525) ; le test du
#: lot la compare à la constante Python pour qu'elles ne divergent pas.
SLEEP_REASON_RE = re.compile(r"^roadmap\s*:\s*épuisée\s+(\S+)\s+\(#3256\s+§2\.3\)$")


def classify(row: dict | None) -> str:
    """« budget », « sommeil », « opérateur » ou "" pour un objet `show`."""
    row = row or {}
    budget = (row.get("paused_on_budget")
              or (row.get("status") == "blocked"
                  and (row.get("status_text") or "").startswith("budget : ")))
    if budget:
        return "budget"
    if row.get("operator_paused"):
        reason = str(row.get("operator_pause_reason") or "").strip()
        return "sommeil" if SLEEP_REASON_RE.match(reason) else "opérateur"
    return ""


def main() -> int:
    try:
        row = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        row = {}
    print(classify(row if isinstance(row, dict) else {}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
