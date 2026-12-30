# SPDX-License-Identifier: AGPL-3.0-only
"""#11542 : livrer les membres d'un train sur la tête qu'il vient de promouvoir.

Le train pousse sa tête directement sur la cible, sans PR : la file de fusion
ne voit jamais passer les membres, et un balayage de branche peut ne pas les
voir (clone absent, branche déjà supprimée, ou seulement plus tard). Chaque
membre restait donc `validated`/`qa` — visible en `qa_merge` — jusqu'à ce
balayage.

Comme la file qui ferme elle-même le lot qu'elle atterrit (#5459), le train
livre chaque membre sur le SHA qu'il a promu, par `work.deliver` (`git-merge`,
constat observé), sous les mêmes gardes (`close_merged` : gel concurrent,
porte de production, critère d'acceptation, relecture §2). La promotion est un
fait déjà écrit : une erreur est rendue, jamais levée, et ne défait rien.

La livraison est **durable** : le moteur garde chaque membre non soldé dans
`settlement_pending` de l'état du train tant que `work.deliver` n'a pas rendu
`merged`/`already` (ou que le lot n'a pas été livré par une autre voie). Un
échec temporaire, un `withheld` (critère, retenue) ou un `refused` n'efface
pas l'entrée : elle est reprise aux passes suivantes, y compris après la
composition d'un nouveau paquet. Les promotions déjà en phase `landed` avant
le déploiement de ce correctif sont enrôlées à la première passe.
"""
from __future__ import annotations

import time

from . import merge_queue, storage, work


class Members:
    def __init__(self, db, *, target: str, actor: str = work.SYSTEM_SENDER):
        self.db, self.target, self.actor = db, target, actor

    def reconcile(self, entries, *, path: str | None = None,
                  now: float | None = None) -> tuple[list[dict], list[str]]:
        """Une passe de livraison sur les entrées en attente.

        Rend `(restantes, erreurs_nouvelles)`. Une entrée reste tant que le
        lot n'est pas soldé ; une erreur n'est rapportée que si elle apparaît
        ou change, pour ne pas répéter le même courrier à chaque passage.
        """
        stamp = float(now) if now is not None else time.time()
        remaining: list[dict] = []
        errors: list[str] = []
        for raw in entries or ():
            if not isinstance(raw, dict):
                continue
            entry = dict(raw)
            outcome, detail = self._settle(entry, path=path)
            if outcome == "settled":
                continue
            if outcome == "terminal":
                errors.append(detail)
                continue
            first = not entry.get("attempts")
            previous = entry.get("last_error")
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["last_ts"] = stamp
            entry["last_error"] = detail
            if first or detail != previous:
                errors.append(detail)
            remaining.append(entry)
        return remaining, errors

    def landed(self, plan: dict, *, path: str | None = None,
               now: float | None = None) -> list[str]:
        """Compatibilité : solder directement les membres d'un plan."""
        entries = []
        head = str(plan.get("head") or "")
        target = merge_queue._remote_branch(plan.get("target") or "") or self.target
        for member in plan.get("members") or ():
            if not isinstance(member, dict) or member.get("work_item_id") is None:
                continue
            entries.append(dict(lot=int(member["work_item_id"]),
                                generation=member.get("generation"),
                                target=target,
                                queue_target=member.get("target"),
                                frozen_id=member.get("frozen_id"),
                                frozen_sha=member.get("frozen_sha") or "",
                                head=head, plan=plan.get("id")))
        _remaining, errors = self.reconcile(entries, path=path, now=now)
        return errors

    def _settle(self, entry: dict, *, path: str | None) -> tuple[str, str]:
        raw_lot = entry.get("lot", entry.get("work_item_id"))
        try:
            lot = int(raw_lot)
        except (TypeError, ValueError):
            return "terminal", "train member entry has no lot identifier"
        head = str(entry.get("head") or "")
        target = (merge_queue._remote_branch(entry.get("target") or "")
                  or merge_queue._remote_branch(self.target) or self.target)
        if not head:
            return "terminal", "lot #%s not closed: promoted head missing" % lot
        try:
            item = work.get(self.db, lot)
        except Exception as exc:  # noqa: BLE001 - temporary read failure is retried
            return "retry", "lot #%s not closed: %s: %s" % (
                lot, type(exc).__name__, str(exc)[:200])
        if item is None:
            return "terminal", "lot #%s not closed: lot not found" % lot
        state = str(item.get("state") or "")
        if state in work.MERGED_STATES:
            trouble = self._queue_landed(entry, head, target, lot)
            return ("retry", trouble) if trouble else ("settled", "")
        try:
            result = work.deliver(
                self.db, lot, connector=work.merge_connector(),
                evidence={"seen": "the integration train of %s" % target,
                          "sha": head, "pr": None},
                actor=self.actor, frozen_id=entry.get("frozen_id"), repo=path)
        except Exception as exc:  # noqa: BLE001 - the promotion stays written
            return "retry", "lot #%s not closed: %s: %s" % (
                lot, type(exc).__name__, str(exc)[:200])
        if not isinstance(result, dict):
            return "retry", "lot #%s not closed: unexpected result %r" % (lot, result)
        name = result.get("result")
        item = result.get("item")
        if isinstance(item, dict):
            state = str(item.get("state") or "")
        if name in ("merged", "already") or state in work.MERGED_STATES:
            if state not in work.MERGED_STATES:
                try:
                    fresh = work.get(self.db, lot)
                except Exception:  # noqa: BLE001
                    fresh = None
                if isinstance(fresh, dict):
                    state = str(fresh.get("state") or "")
            if state in work.MERGED_STATES:
                trouble = self._queue_landed(entry, head, target, lot)
                return ("retry", trouble) if trouble else ("settled", "")
        detail = result.get("detail") or result.get("error") or ""
        if name == "refused" and state == "closed":
            return "terminal", "lot #%s not closed: %s" % (lot, detail or name)
        if name == "withheld":
            retention = result.get("retention") if isinstance(result.get("retention"), dict) else {}
            motif = retention.get("motif") or detail or "closure withheld"
            return "retry", "lot #%s not closed: closure withheld: %s" % (lot, motif)
        if name in ("refused", "refrozen", "error") or result.get("error"):
            return "retry", "lot #%s not closed: %s" % (lot, detail or name or "error")
        return "retry", "lot #%s not closed: %s" % (
            lot, detail or "unknown result %r" % (name,))

    def _queue_landed(self, member: dict, head: str, target: str, lot: int) -> str:
        """Mark the member's queue entry landed on the exact promoted commit."""
        raw_lot = member.get("lot", member.get("work_item_id"))
        target_lot = int(raw_lot if raw_lot is not None else lot)
        entry = (member.get("generation"),
                 member.get("queue_target", member.get("target")),
                 member.get("frozen_id"), member.get("frozen_sha"))
        try:
            storage.of(self.db).work.queue_update(
                target_lot, state="landed", reason="merged", landing_sha=head,
                note="integration train of %s: landed" % target,
                actor=self.actor, entry=entry)
        except Exception as exc:  # noqa: BLE001 - the lot closure already stands
            return "lot #%s queue entry not marked landed: %s: %s" % (
                lot, type(exc).__name__, str(exc)[:200])
        return ""
