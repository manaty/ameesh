# SPDX-License-Identifier: AGPL-3.0-only
"""#11795 : compatibilité du paquet ameesh installé avec le canon du mesh.

Le canon déclare la version qu'il exige dans
`extensions.ameesh.requires_ameesh` de `federation.yaml` (spécificateur
PEP 440). Un exécuteur dont le paquet installé ne satisfait pas cette exigence
refuse toute attribution — lots, propositions de relecture, file
d'amélioration — avant qu'un élément ne lui soit attribué, avec un motif
visible (journal de l'exécuteur, journal des refus L165 sur les éléments).
Absent : aucun refus, comportement historique. Illisible : le doute refuse
(jamais une exigence devinée satisfaite).
"""
from __future__ import annotations

from . import canon as canon_mod
from . import pep440


def installed_version() -> str:
    """Version du paquet ameesh réellement exécuté (`ameesh --version`)."""
    from . import version as package_version
    return package_version()


def _declared(canon) -> tuple[str, str]:
    """`(spécificateur, problème)` d'un canon lu ou d'un objet de test."""
    if hasattr(canon, "requires_ameesh") or hasattr(canon, "requires_ameesh_error"):
        spec = getattr(canon, "requires_ameesh", "")
        problem = getattr(canon, "requires_ameesh_error", "")
        return (spec if isinstance(spec, str) else "",
                problem if isinstance(problem, str) else "")
    # Objet de test sans les champs du Canon : la forme publique
    # `extensions.ameesh.requires_ameesh` de la fédération fait foi.
    federation = getattr(canon, "federation", None)
    if isinstance(federation, dict):
        extensions = federation.get("extensions")
        ameesh = extensions.get(canon_mod.SCOPE_KEY) \
            if isinstance(extensions, dict) else None
        if isinstance(ameesh, dict) and ameesh.get(canon_mod.REQUIRES_AMEESH_KEY) is not None:
            return canon_mod.parse_requires_ameesh(
                ameesh.get(canon_mod.REQUIRES_AMEESH_KEY))
    return "", ""


def refusal_for_canons(canons, *, installed: str | None = None) -> dict | None:
    """Motif de refus d'attribution, ou None si chaque canon est satisfait."""
    version = installed_version() if installed is None else str(installed)
    for canon in canons or ():
        spec_text, problem = _declared(canon)
        if problem:
            ident = str(getattr(canon, "id", "") or "")
            return {
                "reason": "version",
                "detail": "canon requires_ameesh is unreadable%s: %s"
                          % (" (canon %s)" % ident if ident else "", problem),
                "installed": version,
                "required": spec_text or None,
            }
        if not spec_text:
            continue
        ident = str(getattr(canon, "id", "") or "")
        try:
            spec = pep440.SpecifierSet(spec_text)
            candidate = pep440.Version(version)
        except pep440.InvalidSpecifier as exc:
            return {
                "reason": "version",
                "detail": "canon requires_ameesh is invalid%s: %s"
                          % (" (canon %s)" % ident if ident else "", exc),
                "installed": version,
                "required": spec_text,
            }
        except pep440.InvalidVersion:
            return {
                "reason": "version",
                "detail": "installed ameesh version %r is not a PEP 440 version; "
                          "canon requires_ameesh %r" % (version, spec_text),
                "installed": version,
                "required": spec_text,
            }
        if not spec.contains(candidate):
            return {
                "reason": "version",
                "detail": "installed ameesh %s does not satisfy canon "
                          "requires_ameesh %r%s"
                          % (version, spec_text,
                             " (canon %s)" % ident if ident else ""),
                "installed": version,
                "required": spec_text,
            }
    return None


def refusal(cfg, *, installed: str | None = None) -> dict | None:
    """Motif de refus pour les canons configurés de `cfg`, ou None."""
    if cfg is None:
        return None
    canons = canon_mod.load_configured(cfg)
    return refusal_for_canons(canons, installed=installed)
