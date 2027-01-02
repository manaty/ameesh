# SPDX-License-Identifier: AGPL-3.0-only
"""#11795 : identité et capacités publiées du paquet ameesh installé.

`ameesh capabilities --json` rend un document `ameesh-capabilities/1` :

* `version` : la version du paquet installé (`ameesh.version()`), celle que
  compare `requires_ameesh` ;
* `sha` : le commit de l'installation (`venv-<commit>` ou `direct_url.json`),
  chaîne vide quand il est inconnu — jamais deviné ;
* `capabilities` : les capacités nommées que cette version promet à un mesh
  consommateur (triées, stables) ;
* `schemas` : les identifiants des schémas JSON versionnés publiés par les
  surfaces publiques de cette version (triés).

Lecture pure, sans base ni secret : le document est identique d'un appel à
l'autre sur la même installation (aucun horodatage).
"""
from __future__ import annotations

from . import process_identity

SCHEMA = "ameesh-capabilities/1"

#: Capacités déclarées par le paquet. Noms stables : un consommateur les
#: interroge par présence, jamais par comparaison de version seule.
CAPABILITIES = (
    "account-budget",
    "canon",
    "canon-snapshot",
    "capabilities",
    "host-capabilities",
    "host-placement",
    "migrate-dry-run",
    "module-contract-v1",
    "prices",
    "public-fixture",
    "requires-ameesh",
    "reservations",
)

#: Schémas JSON versionnés publiés par les surfaces publiques documentées
#: (contrat module v1, `docs/api/`, `docs/schemas/`).
PUBLISHED_SCHEMAS = (
    "ameesh-account-budget/1",
    "ameesh-account-profiles/1",
    "ameesh-agent-observation/1",
    "ameesh-agent-observations/1",
    "ameesh-agents/1",
    "ameesh-canon-snapshot/1",
    "ameesh-capabilities/1",
    "ameesh-deferral/1",
    "ameesh-host-ack/1",
    "ameesh-host-state/1",
    "ameesh-migrate-dry-run/1",
    "ameesh-portfolio-gantt/1",
    "ameesh-portfolio/1",
    "ameesh-prices/1",
    "ameesh-project-decision/1",
    "ameesh-reservations/1",
    "ameesh-responder/1",
    "ameesh-roadmap/1",
    "ameesh-turn-observation/1",
    "ameesh-voice-call/1",
)


def installed_version() -> str:
    from . import version as package_version
    return package_version()


def document() -> dict:
    """Le document `ameesh-capabilities/1` de cette installation."""
    return {
        "schema": SCHEMA,
        "version": installed_version(),
        "sha": process_identity.installed_commit(),
        "capabilities": list(CAPABILITIES),
        "schemas": list(PUBLISHED_SCHEMAS),
    }
