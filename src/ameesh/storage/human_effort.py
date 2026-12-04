# SPDX-License-Identifier: AGPL-3.0-only
"""#9777 — effort humain déduit des traces : contrat de stockage (migration 0641)."""
from __future__ import annotations

import abc
from typing import Optional, Sequence

#: conservation du détail par personne (spec #7034 §11), en mois glissants
RETENTION_MONTHS = 12


class HumanEffort(abc.ABC):
    """Les tables `human_effort` (détail par personne) et
    `human_effort_aggregates` (sans le nom). L'heure est celle de la base :
    deux hôtes dont les horloges diffèrent purgent les mêmes lignes."""

    @abc.abstractmethod
    def collection_enabled(self) -> bool:
        """L'interrupteur de la collecte nominative (`human_effort_settings`) ;
        faux si la ligne manque. Éteint, la base refuse toute écriture dans
        `human_effort` (déclencheur de 0641)."""

    @abc.abstractmethod
    def traces(self, *, days: Optional[int], margin_s: int) -> dict:
        """Les traces humaines rattachées à un lot depuis `since_day` moins
        `margin_s` secondes (le contexte d'une séance commencée la veille).
        `since_day` est le début du jour UTC d'il y a `days` jours ; sans
        `days`, la veille du dernier jour collecté (`human_effort_state`), ou
        la borne de conservation si rien n'a été collecté : une passe
        interrompue reprend où elle s'était arrêtée. Jamais avant la borne de
        conservation. Rend `since_day` (ISO), `cutoff` (ISO, le premier jour
        conservé) et `rows` : `person`, `lot`, `ts` (epoch s), `kind`
        (`journal`, `mail`, `session`), `project`, `team`, `lot_type`. Rien
        n'est écrit."""

    @abc.abstractmethod
    def replace(self, *, since_day: str, rows: Sequence[dict]) -> int:
        """Remplace, en une transaction sérialisée (verrou consultatif), le
        détail des jours `>= since_day` par `rows` (`person`, `lot`, `day`,
        `project`, `team`, `lot_type`, `minutes`, `traces`, `bounded`). Un
        jour antérieur à la conservation n'est jamais écrit : un recalcul ne
        recrée pas un détail purgé. Retient aujourd'hui (UTC) comme dernier
        jour collecté, seulement si `since_day` ne dépasse pas le point de
        reprise (veille du dernier jour collecté, sinon la borne de
        conservation) : une fenêtre plus courte ne saute aucun jour. Rend le
        nombre de lignes écrites."""

    @abc.abstractmethod
    def purge(self) -> dict:
        """Verse dans `human_effort_aggregates` (équipe × type × mois) chaque
        ligne de détail plus ancienne que `RETENTION_MONTHS` mois, puis
        l'efface, en une instruction. Rend `deleted` et `cutoff`."""

    @abc.abstractmethod
    def detail(self, *, person: str, project: Optional[str] = None) -> dict:
        """Le détail conservé d'UNE personne (d'un projet si `project`) :
        `cutoff` et `rows` (`lot`, `day`, `project`, `team`, `lot_type`,
        `minutes`, `traces`, `bounded`). Une ligne plus ancienne que la
        conservation n'est jamais rendue, même si la purge a pris du retard.
        Aucune opération ne rend plusieurs personnes."""

    @abc.abstractmethod
    def aggregates(self) -> list[dict]:
        """La table anonyme : `team`, `lot_type`, `month` (ISO), `minutes`,
        `entries`."""
