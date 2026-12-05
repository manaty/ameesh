# SPDX-License-Identifier: AGPL-3.0-only
"""#9777 / #9801 — effort humain déduit des traces : contrat de stockage (0641, 0644)."""
from __future__ import annotations

import abc
from typing import Optional, Sequence

#: conservation du détail par personne (spec #7034 §11), en mois glissants
RETENTION_MONTHS = 12


class HumanEffort(abc.ABC):
    """Les tables `human_effort` (détail par personne) et
    `human_effort_aggregates` (sans le nom). L'heure est celle de la base :
    deux hôtes dont les horloges diffèrent purgent les mêmes lignes. Tout
    passe par les fonctions SECURITY DEFINER de l'administrateur (#9801) : la
    conservation (`RETENTION_MONTHS`) y est écrite en dur, à l'identique."""

    @abc.abstractmethod
    def installed(self) -> bool:
        """La frontière de l'administrateur (deploy/sql/role-human-effort.sql) est
        posée : ses fonctions existent. Sans elle, rien n'est collecté, purgé
        ni lu (#9801)."""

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
    def profile(self, *, person: Optional[str] = None,
                project: Optional[str] = None) -> dict:
        """Le détail conservé d'UNE personne (d'un projet si `project`), lu
        par la base pour la connexion qui appelle (#9801) : qui lit est le
        rôle de connexion enrôlé (`human_effort_people`), jamais un argument.
        `person` vide : soi-même. Une autre personne : seulement pour un
        `project` dont l'appelant est le responsable. Tout autre cas lève une
        `DbError` d'état `42501` avant toute lecture. Rend `person`,
        `project`, `viewer`, `cutoff` et `rows` (`lot`, `day`, `project`,
        `team`, `lot_type`, `minutes`, `traces`, `bounded`). Une ligne plus
        ancienne que la conservation n'est jamais rendue. Aucune opération
        ne rend plusieurs personnes."""

    @abc.abstractmethod
    def aggregates(self) -> list[dict]:
        """La table anonyme : `team`, `lot_type`, `month` (ISO), `minutes`,
        `entries`."""
