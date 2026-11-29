# SPDX-License-Identifier: AGPL-3.0-only
"""Pilote Postgres : rapports de prévalidation au gel (`prevalidation_reports`,
0450, #1770).

L'écriture est une instruction unique : elle a lieu APRÈS le run distant, hors
de toute transaction, pour ne tenir aucun verrou pendant que la VM exécute la
sélection. Le rapport enregistré est une preuve, pas un verdict."""
from __future__ import annotations

import json
from typing import Sequence

from ....storage import interface
from .schema import DevDomain

#: colonnes relues, la durée relative en secondes pour la lecture
COLUMNS = """
    work_item_id, head_sha, base_sha, card_commit, schema, outcome, ok, causes, report,
    extract(epoch from recorded_at)::float8 AS recorded_ts
"""


class PrevalidationReports(DevDomain, interface.PrevalidationReports):

    def record(self, report: dict) -> None:
        if not isinstance(report, dict):
            raise ValueError("rapport de prévalidation attendu : objet")
        lot = report.get("lot")
        head = str(report.get("sha") or "")
        if not isinstance(lot, int) or isinstance(lot, bool) or lot <= 0 or not head:
            raise ValueError("rapport sans clé (lot, tête) : %r" % (report.get("lot"),))
        self.db.execute(
            """
            INSERT INTO prevalidation_reports
                (work_item_id, head_sha, base_sha, card_commit, schema, outcome, ok,
                 causes, report)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
            ON CONFLICT (work_item_id, head_sha) DO UPDATE
               SET base_sha = excluded.base_sha,
                   card_commit = excluded.card_commit,
                   schema = excluded.schema,
                   outcome = excluded.outcome,
                   ok = excluded.ok,
                   causes = excluded.causes,
                   report = excluded.report,
                   recorded_at = now()
            """,
            (int(lot), head, str(report.get("base") or ""),
             str(report.get("card") or ""), str(report.get("schema") or ""),
             str(report.get("outcome") or ""), bool(report.get("ok")),
             json.dumps(list(report.get("causes") or ()), ensure_ascii=False),
             json.dumps(report, ensure_ascii=False, allow_nan=False, sort_keys=True)))

    def report(self, work_item_id: int, head_sha: str) -> dict | None:
        rows = self.db.query(
            "SELECT %s FROM prevalidation_reports WHERE work_item_id = %%s"
            " AND head_sha = %%s AND outcome <> 'waiting-host'" % COLUMNS,
            (int(work_item_id), str(head_sha)))
        return rows[0] if rows else None

    def latest(self, work_item_id: int) -> dict | None:
        rows = self.db.query(
            "SELECT %s FROM prevalidation_reports WHERE work_item_id = %%s"
            " AND outcome <> 'waiting-host'"
            " ORDER BY recorded_at DESC, head_sha LIMIT 1" % COLUMNS,
            (int(work_item_id),))
        return rows[0] if rows else None

    def open_demand(self, work_item_id: int, head_sha: str, *, waiting_until: float,
                    hosts: Sequence[str] = ()) -> None:
        """#8537 : ligne `waiting-host` de la demande, bornée par l'échéance appelante.

        Elle ne remplace jamais un rapport final : rejouer une tête déjà
        couverte n'a pas besoin de réveil, et un processus interrompu ne doit
        pas effacer la preuve précédente. Une ligne `waiting-host` d'un appel
        précédent est, elle, réécrite."""
        lot = int(work_item_id)
        head = str(head_sha or "")
        if lot <= 0 or not head:
            raise ValueError("demande sans clé (lot, tête): %r" % (work_item_id,))
        named = [str(host) for host in hosts or ()]
        payload = {"schema": "ameesh-prevalidation/1",
                   "host": named[0] if named else "",
                   "waiting_until": float(waiting_until)}
        causes = ["hôte de prévalidation arrêté : attente"]
        self.db.execute(
            """
            INSERT INTO prevalidation_reports
                (work_item_id, head_sha, base_sha, card_commit, schema, outcome, ok,
                 causes, report)
            VALUES (%s, %s, '', '', 'ameesh-prevalidation/1', 'waiting-host', false,
                    %s::jsonb, %s::jsonb)
            ON CONFLICT (work_item_id, head_sha) DO UPDATE
               SET outcome = 'waiting-host', ok = false, causes = excluded.causes,
                   report = excluded.report, recorded_at = now()
               WHERE prevalidation_reports.outcome = 'waiting-host'
            """,
            (lot, head, json.dumps(causes, ensure_ascii=False),
             json.dumps(payload, ensure_ascii=False, sort_keys=True)))

    def close_demand(self, work_item_id: int, head_sha: str) -> None:
        """#8537 : lève la demande `waiting-host` ; un rapport final n'est jamais touché."""
        self.db.execute(
            "DELETE FROM prevalidation_reports"
            " WHERE work_item_id = %s AND head_sha = %s"
            " AND outcome = 'waiting-host'",
            (int(work_item_id), str(head_sha or "")))

    def due_demands(self, now: float, limit: int = 100) -> list[dict]:
        """#8537 : demandes vivantes (lot en qa, tête toujours gelée, borne future).

        La table du module est qualifiée par `ModuleDb` ; `work_items` et
        `work_item_milestones` restent les tables noyau. Une tête regelée
        depuis, un lot sorti de la validation ou une demande expirée ne
        réveillent plus."""
        return list(self.db.query(
            "SELECT p.work_item_id, w.app, p.head_sha,"
            " (p.report->>'waiting_until')::float8 AS waiting_until"
            " FROM prevalidation_reports p"
            " JOIN work_items w ON w.id = p.work_item_id"
            " JOIN LATERAL (SELECT m.sha FROM work_item_milestones m"
            "   WHERE m.work_item_id = w.id AND m.kind = 'frozen'"
            "   ORDER BY m.at DESC, m.id DESC LIMIT 1) f ON true"
            " WHERE p.outcome = 'waiting-host'"
            "   AND w.state = 'qa'"
            "   AND f.sha = p.head_sha"
            "   AND jsonb_typeof(p.report->'waiting_until') = 'number'"
            "   AND (p.report->>'waiting_until')::float8 > %s"
            " ORDER BY (p.report->>'waiting_until')::float8, p.work_item_id"
            " LIMIT %s",
            (float(now), int(limit))) or ())

    def failures_since(self, work_item_id: int, seconds: float,
                       limit: int = 500) -> list[dict]:
        return list(self.db.query(
            "SELECT work_item_id, head_sha, report FROM prevalidation_reports"
            " WHERE work_item_id <> %s AND NOT ok"
            " AND outcome <> 'waiting-host'"
            " AND recorded_at > now() - make_interval(secs => %s)"
            " AND jsonb_typeof(report->'failed') = 'array'"
            " AND report->'failed' <> '[]'::jsonb"
            " ORDER BY recorded_at DESC, work_item_id LIMIT %s",
            (int(work_item_id), float(seconds), int(limit))) or ())
