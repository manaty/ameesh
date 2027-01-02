# SPDX-License-Identifier: AGPL-3.0-only
"""#4173 (manaty/ameesh#3185, volet 3) : l'empreinte d'un lot (fichiers ou
modules qu'il touche) et ses chevauchements dans un même dépôt."""
from __future__ import annotations

import abc
from typing import Sequence


class WorkFootprints(abc.ABC):
    @abc.abstractmethod
    def replace(self, item_id: int, source: str, paths: Sequence[str], *,
                actor: str, head: str | None = None,
                replaces: Sequence[str] = (), unknown: bool = False,
                unless_manual: bool = False) -> dict | None:
        """Remplace, en une transaction, les lignes `source` (et `replaces`)
        du lot par `paths` (normalisés par l'appelant), et journalise une
        ligne si l'empreinte change. None si le lot n'existe pas.

        Rend `{paths, changed, policy}` : l'empreinte entière (toutes
        sources) après l'écriture, si elle a changé, et — avec `unknown` (une
        analyse d'impact inconnue, `paths` vide) — la politique applicable lue
        sous le verrou, qui y pose le marqueur `.` si elle vaut `repository`
        (`open` pour un lot exempté ou dont le diff est connu). Avec
        `unless_manual`, rien n'est écrit si une empreinte manuelle existe
        sous le verrou : rend `{..., skipped: "manual"}`."""

    @abc.abstractmethod
    def for_items(self, item_ids: Sequence[int]) -> list[dict]:
        """Les lignes d'empreinte de ces lots : `work_item_id`, `source`,
        `path`, `head`, `created_by`, `created_ts`."""

    @abc.abstractmethod
    def overlapping(self, item_id: int) -> list[dict]:
        """Les lots du même dépôt (`app`) qui OCCUPENT leur empreinte (ouverts,
        assignés ou démarrés) et la chevauchent avec celle de `item_id` : une
        ligne par paire de chemins, `id`, `state`, `assignee`, `path` (le
        chemin de `item_id`), `other_path`. Même prédicat que la prise."""

    @abc.abstractmethod
    def occupies(self, item_id: int) -> bool:
        """#10366 : le lot OCCUPE-t-il son empreinte ? Même prédicat que la
        prise et `overlapping` ; False pour un lot inconnu."""

    # #11743 : la décision « cette empreinte retient-elle encore ? » lit
    # l'état daté des occupants (réveil, tête de branche, dernier tour) et
    # les retenues actives ; ces lectures sont groupées et bornées.

    @abc.abstractmethod
    def occupant_rows(self) -> list[dict]:
        """Les lots ouverts avec les faits utiles à la décision d'occupation :
        `id, state, assignee, app, type, branch, source, wake_ts,
        branch_head_ts, started_ts, updated_ts`."""

    @abc.abstractmethod
    def hold_candidates(self, item_ids: Sequence[int]) -> list[int]:
        """Les lots parmi `item_ids` dont le journal porte une note ``hold:``
        (préfiltre de `planned_waits.active_holds`)."""

    @abc.abstractmethod
    def last_turns(self, item_ids: Sequence[int]) -> list[dict]:
        """Le dernier tour de chaque lot de `item_ids` dans le grand livre des
        coûts : `[{work_item_id, last_turn_ts}]` (`greatest(started_at,
        recorded_at)`, #11746). Un lot sans tour est absent."""

    @abc.abstractmethod
    def packet_members(self, item_ids: Sequence[int]) -> list[int]:
        """Les lots de `item_ids` gelés dans un paquet ouvert (cible réservée,
        canon §12)."""

    @abc.abstractmethod
    def release(self, item_id: int, *, state: str, assignee: str | None,
                executor: str | None, note: str, actor: str) -> dict | None:
        """#6092 : libère l'occupation du lot sans le clore — il revient en
        `intake` sans assigné (ni délégation), sous le verrou de la garde, si
        son état est encore `state`, son assigné `assignee` et son exécutant
        externe réservé `executor` (CAS, None ou "" : aucun) et s'il
        n'est pas pinné ; la délégation en cours est annulée et `note` part
        au journal, dans la même transaction. Branche, jalons, empreinte et
        réservation d'exécutant externe restent. None si rien n'est écrit."""

    # #4818 (manaty/ameesh#3643) : plafond, politiques et analyses d'impact

    @abc.abstractmethod
    def cap_reached(self, item_id: int) -> dict | None:
        """`{cap, in_flight}` si le dépôt du lot a atteint son plafond de lots
        en vol (le lot lui-même non compté), sinon None."""

    @abc.abstractmethod
    def policies(self, apps: Sequence[str] | None = None) -> dict:
        """`{app: {app, unknown_policy, max_in_flight, shared_paths,
        updated_by, updated_ts}}` des dépôts qui ont une politique posée."""

    @abc.abstractmethod
    def set_policy(self, app: str, *, actor: str, unknown_policy: str | None = None,
                   max_in_flight: int | None = None, clear_cap: bool = False,
                   shared_paths: Sequence[str] | None = None) -> dict:
        """Pose la politique du dépôt sous le verrou de la garde ; un champ
        absent garde sa valeur. Un changement de `unknown_policy` s'applique
        dans la même transaction aux lots ouverts d'empreinte inconnue
        (marqueur `.` posé ou retiré). Rend `{app, before, after, changed,
        lots}`."""

    @abc.abstractmethod
    def record_analysis(self, item_id: int, analysis: dict, *, actor: str) -> dict | None:
        """Écrit la dernière analyse d'impact du lot et sa ligne de journal
        (`analysis["note"]`) dans une transaction ; une reprise au même
        résultat (statut, raison, chemins, devinettes, politique) ne journalise
        rien (#5063) : `logged` le dit. None si le lot n'existe pas."""

    @abc.abstractmethod
    def analyses(self, item_ids: Sequence[int]) -> dict:
        """`{lot: analyse}` (status, reason, paths, weak, policy, elapsed_ms,
        git_calls, attempts, analyzed_by, analyzed_ts)."""

    @abc.abstractmethod
    def claim_unknown(self, *, retry_after_s: float, limit: int,
                      apps: Sequence[str] | None = None) -> list[dict]:
        """Prend (en réécrivant `analyzed_at`) au plus `limit` lots `intake`
        dont la dernière analyse est `unknown` depuis `retry_after_s` : deux
        exécuteurs ne les réanalysent pas ensemble. Rend `[{work_item_id}]`."""

    @abc.abstractmethod
    def unknown_apps(self) -> list[str]:
        """Les dépôts qui ont un lot `intake` à l'analyse inconnue."""

    @abc.abstractmethod
    def refresh_candidates(self, *, limit: int,
                           assignees: Sequence[str] | None = None,
                           after_id: int = 0) -> list[dict]:
        """Les lots occupants qui portent une branche (de ces assignés, avec
        `assignees`), d'identifiant supérieur à `after_id`, par identifiant
        croissant : `id, app, branch, branch_target, assignee, state,
        diff_head, has_diff`."""
