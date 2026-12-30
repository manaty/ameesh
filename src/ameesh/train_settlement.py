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
fait déjà écrit : une erreur est rendue, jamais levée, et ne défait rien ;
`withheld`, `refrozen`, `refused` et `already` ne sont pas des erreurs.
"""
from __future__ import annotations

from . import merge_queue, storage, work


class Members:
    def __init__(self, db, *, target: str, actor: str = work.SYSTEM_SENDER):
        self.db, self.target, self.actor = db, target, actor

    def landed(self, plan: dict, *, path: str | None = None) -> list[str]:
        """Close each plan member at the promoted head; return errors."""
        head = str(plan.get("head") or "")
        target = merge_queue._remote_branch(plan.get("target") or "") or self.target
        errors: list[str] = []
        for member in plan.get("members") or ():
            if not isinstance(member, dict) or member.get("work_item_id") is None:
                continue
            lot = int(member["work_item_id"])
            try:
                result = work.deliver(
                    self.db, lot, connector=work.merge_connector(),
                    evidence={"seen": "the integration train of %s" % target,
                              "sha": head, "pr": None},
                    actor=self.actor, frozen_id=member.get("frozen_id"), repo=path)
            except Exception as exc:  # noqa: BLE001 - the promotion stays written
                errors.append("lot #%s not closed: %s: %s" % (
                    lot, type(exc).__name__, str(exc)[:200]))
                continue
            if not isinstance(result, dict) or result.get("result") == "error":
                detail = (result.get("detail") if isinstance(result, dict)
                          else "unexpected result %r" % (result,))
                errors.append("lot #%s not closed: %s" % (lot, detail or "error"))
                continue
            item = result.get("item")
            if item is None:
                try:
                    item = work.get(self.db, lot)
                except Exception:  # noqa: BLE001 - queue marking is best effort
                    item = None
            if isinstance(item, dict) and item.get("state") in work.MERGED_STATES:
                trouble = self._queue_landed(member, head, target, lot)
                if trouble:
                    errors.append(trouble)
        return errors

    def _queue_landed(self, member: dict, head: str, target: str, lot: int) -> str:
        """Mark the member's queue entry landed on the exact promoted commit."""
        entry = (member.get("generation"), member.get("target"),
                 member.get("frozen_id"), member.get("frozen_sha"))
        try:
            storage.of(self.db).work.queue_update(
                lot, state="landed", reason="merged", landing_sha=head,
                note="integration train of %s: landed" % target,
                actor=self.actor, entry=entry)
        except Exception as exc:  # noqa: BLE001 - the lot closure already stands
            return "lot #%s queue entry not marked landed: %s: %s" % (
                lot, type(exc).__name__, str(exc)[:200])
        return ""
