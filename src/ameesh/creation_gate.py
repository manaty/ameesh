# SPDX-License-Identifier: AGPL-3.0-only
"""#9569 : la création de lots s'arrête sur une attente motivée ou un incident.

Deux gardes, une seule porte :

* **attente motivée du pilote** : une note `hold:` de pilote sur le lot de
  découpage d'un projet suspend le découpage automatique et son repli vers
  l'auditeur jusqu'à sa levée. Une *fenêtre* (`hold: fenêtre : …`, #4235)
  suspend jusqu'à son échéance seulement, comme le repli de #8199 ; un hold
  ordinaire suspend jusqu'à `unhold:`. Cette garde ne vaut que pour le
  découpage : seul l'appelant qui la demande explicitement (`hold_project`)
  y est soumis. La veille GitHub et l'intake ne la lisent pas (#9792) ; ils
  ne subissent que la garde de chute.
* **chute brutale de `work_items`** : le dernier relevé sain (`max(id)` et
  `count(*)`) vit dans `work_creation_gate`, **hors de `work_items`** : un
  TRUNCATE de la file ne l'emporte pas. Une lecture inférieure est un
  incident, pas une file vide ; toute création de lot est refusée
  (découpage, repli, veille GitHub, intake), le pilote est alerté une fois,
  et seul un geste explicite (`ameesh work creation-gate lift`) remet le
  relevé à jour.

La course est fermée sous le verrou de ligne de la porte : `observe` prend
`FOR UPDATE`, toute création qui écrit dans `work_items` prend `FOR SHARE`
et relit l'état dans la même transaction que son INSERT. Le déclencheur SQL
de 0618 refait ce contrôle **à la frontière de la base** : il couvre la
fenêtre entre deux passes (la file est relue à l'écriture) et les écrivains
de la version précédente, qui ne connaissent pas `frozen_at` (N-1, avis B de
mty-amh-impl-11). `refusal` voit la même chute avant l'écriture ; `observe`
la gèle et alerte le pilote. Le relevé initial armé par la migration fait voir
une chute survenue pendant le déploiement à la première passe neuve.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

from . import planned_waits, storage

#: la portée unique : la file de lots du mesh
SCOPE = "work_items"
#: acteur des relevés mécaniques (découpage, veille GitHub, repli capacité)
ACTOR = "ameesh:creation-gate"

_COLUMNS = (
    "scope, max_id, item_count,"
    " extract(epoch from observed_at)::float8 AS observed_ts,"
    " extract(epoch from frozen_at)::float8 AS frozen_ts,"
    " frozen_max_id, frozen_count, reason,"
    " extract(epoch from alerted_at)::float8 AS alerted_ts,"
    " extract(epoch from lifted_at)::float8 AS lifted_ts,"
    " lifted_by")


class CreationRefused(ValueError):
    """Une création de lot est refusée par la porte (#9569)."""


#: Noms de contrainte des refus levés par le déclencheur de 0618, à la
#: frontière de la base (avis B de mty-amh-impl-11). Un `DbError` se classe
#: par `constraint`, jamais par son texte (contrat de `ameesh.db`).
DB_REFUSALS = ("work_creation_gate_frozen", "work_creation_gate_fallen")


def is_db_refusal(exc) -> bool:
    """L'erreur vient-elle de la porte de création (déclencheur SQL) ?"""
    return getattr(exc, "constraint", None) in DB_REFUSALS


def applies(db) -> bool:
    """La porte s'applique-t-elle à cette connexion ?

    Une vraie base (connexion ou transaction) : un double de test sans SQL
    n'a ni file ni porte, et ne doit pas être refusé faute de pouvoir lire.
    """
    return (not storage.is_remote(db)
            and callable(getattr(db, "query", None))
            and callable(getattr(db, "transaction", None)))


def _when(ts) -> str:
    if ts is None:
        return "?"
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _one_line(text) -> str:
    return " ".join(str(text or "").split())[:300]


def _reading(db) -> tuple[int, int]:
    """Le relevé courant de la file : `(max(id), count(*))`."""
    row = db.query(
        "SELECT coalesce(max(id), 0) AS max_id, count(*)::bigint AS item_count"
        "  FROM work_items")[0]
    return int(row["max_id"]), int(row["item_count"])


def _row(db, *, lock: str | None = None) -> dict | None:
    """La ligne de la porte ; `lock` vaut `"share"` ou `"update"`.

    Une création prend `share` dans sa transaction d'INSERT : le gel
    (`update`) attend qu'elle commite, et elle relit l'état sous le verrou.
    """
    sql = "SELECT %s FROM work_creation_gate WHERE scope = %%s" % _COLUMNS
    if lock == "share":
        sql += " FOR SHARE"
    elif lock == "update":
        sql += " FOR UPDATE"
    elif lock is not None:
        raise ValueError("unknown creation gate lock: %r" % (lock,))
    rows = db.query(sql, (SCOPE,))
    return dict(rows[0]) if rows else None


def _state(row: dict | None) -> dict:
    row = dict(row or {})
    frozen = row.get("frozen_ts") is not None
    return {
        "scope": row.get("scope") or SCOPE,
        "frozen": frozen,
        "max_id": int(row.get("max_id") or 0),
        "item_count": int(row.get("item_count") or 0),
        "observed_ts": row.get("observed_ts"),
        "frozen_ts": row.get("frozen_ts"),
        "frozen_max_id": (None if row.get("frozen_max_id") is None
                          else int(row["frozen_max_id"])),
        "frozen_count": (None if row.get("frozen_count") is None
                         else int(row["frozen_count"])),
        "reason": str(row.get("reason") or ""),
        "alerted_ts": row.get("alerted_ts"),
        "lifted_ts": row.get("lifted_ts"),
        "lifted_by": str(row.get("lifted_by") or ""),
    }


def message(state: dict) -> str:
    """Le refus, clair pour un agent comme pour un humain."""
    return (
        "creation refused: work_items fell from %d (max id %d) to %d (max id %d)"
        " — this is an incident, not an empty queue. No lot is created (decoupage,"
        " GitHub watch, intake) until a pilot lifts the freeze:"
        " `ameesh work creation-gate lift --reason \"…\"`. The last sound reading"
        " was taken at %s."
        % (state["item_count"], state["max_id"], state.get("frozen_count") or 0,
           state.get("frozen_max_id") or 0, _when(state.get("observed_ts"))))


def fallen_message(state: dict, current_max: int, current_count: int) -> str:
    """Le refus d'une file tombée sous le dernier relevé, avant le gel écrit.

    `refusal` la voit dans la transaction de la création ; `observe` écrit le
    gel et alerte le pilote à la passe suivante (ou à la création suivante,
    qui relève avant d'écrire)."""
    return (
        "creation refused: work_items fell from %d (max id %d) to %d (max id %d)"
        " — this is an incident, not an empty queue. No lot is created (decoupage,"
        " GitHub watch, intake); the gate freezes and alerts the pilot, who lifts"
        " it only after the base is restored:"
        " `ameesh work creation-gate lift --reason \"…\"`."
        % (state["item_count"], state["max_id"], current_count, current_max))


def status(db) -> dict:
    """L'état de la porte (gel, dernier relevé, levée), sans écrire."""
    return _state(_row(db))


def describe(state: dict) -> str:
    """L'état de la porte en une ligne lisible (CLI et rapports)."""
    if state.get("frozen"):
        return (
            "creation frozen since %s: work_items fell from %d (max id %d) to %d"
            " (max id %d); pilot alert %s. Lift: ameesh work creation-gate lift"
            " --reason \"…\"" % (
                _when(state.get("frozen_ts")), state["item_count"],
                state["max_id"], state.get("frozen_count") or 0,
                state.get("frozen_max_id") or 0,
                ("sent " + _when(state.get("alerted_ts")))
                if state.get("alerted_ts") else "pending"))
    if not state.get("observed_ts") and not state.get("lifted_ts"):
        return ("creation open: no reading yet (the next decoupage or GitHub"
                " watch pass records work_items)")
    text = ("creation open: last reading %d item(s), max id %d, taken %s"
            % (state["item_count"], state["max_id"],
               _when(state.get("observed_ts"))))
    if state.get("lifted_ts"):
        text += "; last lift %s by %s" % (_when(state.get("lifted_ts")),
                                          state.get("lifted_by") or "?")
    return text


def project_hold(db, project: str, *, cfg=None, now: float | None = None) -> dict | None:
    """L'attente motivée du pilote qui suspend le découpage de `project`.

    Rend le hold (avec `until` pour une fenêtre non échue) ou None. La lecture
    est celle du journal ciblé (`active_holds`, même autorité que le débit) :
    un hold de pilote ordinaire suspend jusqu'à sa levée, une fenêtre dont
    l'échéance est passée ne suspend plus (le repli reprend, #8199), une
    fenêtre non échue suspend jusqu'à son échéance.

    Une autorité illisible lève `CreationRefused` : dans le doute, on ne
    crée pas (le contraire laisserait passer un lot sous un hold).
    """
    from .file_decoupage import is_sentinel_lot, source_of

    try:
        rows = storage.of(db).work.by_source(source_of(project))
        # #10708 : un enfant qui aurait hérité de la source exacte n'est pas
        # la sentinelle : le hold du pilote se lit sur la vraie sentinelle.
        rows = [row for row in rows if is_sentinel_lot(db, row)]
    except Exception as exc:  # noqa: BLE001 - la porte ne devine pas
        raise CreationRefused(
            "creation gate: the split lot of %s cannot be read (%s)"
            % (project, _one_line(exc))) from exc
    if not rows:
        return None
    latest = rows[-1]  # by_source rend l'ordre des ids : le plus récent cycle
    try:
        events = list(storage.of(db).progress.lot_hold_events(
            [int(latest["id"])], planned_waits.HOLD_NOTE_PATTERNS))
        holds = planned_waits.active_holds(db, events, cfg=cfg, strict=True)
    except Exception as exc:  # noqa: BLE001 - autorité illisible : on refuse
        raise CreationRefused(
            "creation gate: the pilot hold on the split lot #%d of %s cannot be"
            " read (%s)" % (int(latest["id"]), project, _one_line(exc))) from exc
    entry = holds.get(int(latest["id"])) or {}
    pilots = [hold for hold in entry.values() if hold.get("pilot")]
    if not pilots:
        return None
    now = time.time() if now is None else float(now)
    # #8199 : toutes les retenues de pilote sont des fenêtres échues : elles
    # ne tiennent plus le repli, et ne suspendent donc plus le découpage.
    if planned_waits.expired_window(entry, now, events=events) is not None:
        return None
    for hold in pilots:
        window, _due = planned_waits.observation_for_hold(hold)
        if window is None:
            return dict(hold)
    opened = planned_waits.open_window(entry, now, events=events)
    chosen = max(pilots, key=lambda hold: float(hold.get("since") or 0.0))
    out = dict(chosen)
    if opened is not None:
        out["until"] = opened
    return out


def hold_message(project: str, hold: dict) -> str:
    by = str(hold.get("by") or "?").strip()
    note = _one_line(hold.get("note"))
    since = _when(hold.get("since"))
    until = hold.get("until")
    tail = ("until %s" % _when(until)) if until else "until it is lifted"
    return (
        "creation suspended: the pilot %s holds the split lot of %s %s"
        " (hold since %s: %s)" % (by, project, tail, since, note))


def refusal(db, *, hold_project: str | None = None, cfg=None,
            now: float | None = None, lock: str | None = None) -> str | None:
    """La raison du refus, ou None : gel global, puis attente du découpage.

    Le gel de chute couvre toute création (découpage, repli, veille GitHub,
    intake). L'attente motivée du pilote ne suspend que le découpage
    automatique et son repli : elle n'est lue que sur demande explicite
    (`hold_project`, le projet dont le lot de découpage est tenu), jamais par
    la veille GitHub ni par l'intake (#9792).

    `lock` est passé à la lecture de la porte (`"share"` ou `"update"`) ;
    une lecture d'aperçu n'en prend aucun."""
    try:
        row = _row(db, lock=lock)
    except Exception as exc:  # noqa: BLE001 - porte illisible : on refuse
        return ("creation refused: the creation gate cannot be read (%s);"
                " fail closed until it is readable" % _one_line(exc))
    if row is not None:
        if row.get("frozen_ts") is not None:
            return message(_state(row))
        # Avis B de mty-amh-impl-11 : lire seulement `frozen_at` laissait
        # passer une création entre deux passes d'observation. La file est donc
        # relue ici, dans la transaction de la création (sous le verrou `share`
        # quand `assert_clear` l'appelle) ; le déclencheur SQL refait le même
        # contrôle à l'INSERT pour tout écrivain, y compris N-1.
        state = _state(row)
        try:
            current_max, current_count = _reading(db)
        except Exception as exc:  # noqa: BLE001 - porte illisible : on refuse
            return ("creation refused: work_items cannot be read (%s);"
                    " fail closed until it is readable" % _one_line(exc))
        if current_max < state["max_id"] or current_count < state["item_count"]:
            return fallen_message(state, current_max, current_count)
    if hold_project:
        try:
            hold = project_hold(db, hold_project, cfg=cfg, now=now)
        except CreationRefused as exc:
            return str(exc)
        if hold:
            return hold_message(hold_project, hold)
    return None


def assert_clear(db, *, hold_project: str | None = None, cfg=None,
                 now: float | None = None, share: bool = True) -> None:
    """Refuse si la porte est gelée, ou si le découpage est tenu.

    Le gel de chute vaut pour toute création. L'attente du pilote n'est lue
    que par le découpage automatique et son repli, qui passent `hold_project`
    (#9792).

    `share=True` (le défaut) prend `FOR SHARE` dans la transaction de
    création ; `share=False` prend `FOR UPDATE` (une passe qui gèle). Une
    lecture d'aperçu passe par `refusal`, sans verrou."""
    why = refusal(db, hold_project=hold_project, cfg=cfg, now=now,
                  lock="share" if share else "update")
    if why:
        raise CreationRefused(why)


def _journal(db, kind: str, state: dict, *, actor: str, reason: str = "") -> None:
    from . import events
    try:
        events.record(db, kind, SCOPE, project=None, actor=actor, reason=reason,
                      max_id=state.get("max_id"), item_count=state.get("item_count"),
                      frozen_max_id=state.get("frozen_max_id"),
                      frozen_count=state.get("frozen_count"),
                      frozen_ts=state.get("frozen_ts"))
    except Exception:  # noqa: BLE001 - la trace ne défait pas le gel
        pass


def _alert(db, cfg, listing, state: dict) -> None:
    """Alerte le pilote une fois par épisode : courrier d'agent, idempotent.

    La clé d'idempotence porte l'instant du gel : une passe concurrente ou
    rejouée ne dépose pas un second courrier. Sans pilote lisible, rien n'est
    marqué : la passe suivante réessaie (le gel reste visible dans
    `ameesh_events` et dans `status`)."""
    from . import canon as canon_mod, mail, registry, sous_utilisation

    names: list[str] = []
    try:
        rows = list(listing) if listing is not None else registry.overview(db)
        canons = canon_mod.load_configured(cfg) if cfg is not None else []
        names = sous_utilisation.alert_orchestrators(cfg, db, rows, canons=canons)
    except Exception:  # noqa: BLE001 - sans destinataire, la passe réessaiera
        names = []
    if not names:
        return
    body = (
        "%s\n\nExpected: restore the base (or prove the drop was intended), then"
        " `ameesh work creation-gate lift --reason \"…\"`. Until then every lot"
        " creation is refused, including the GitHub watch and the auditor fallback."
        % message(state))
    sent = 0
    for name in names:
        try:
            mail.send(
                db, "ameesh", name, body, kind="event",
                idempotency_key="work-creation-gate-%d-%d"
                                % (int(state.get("frozen_ts") or 0),
                                   int(state.get("max_id") or 0)),
                payload={"work_creation_gate": {
                    "frozen": True, "max_id": state.get("max_id"),
                    "item_count": state.get("item_count"),
                    "frozen_max_id": state.get("frozen_max_id"),
                    "frozen_count": state.get("frozen_count"),
                    "frozen_ts": state.get("frozen_ts")}})
            sent += 1
        except Exception:  # noqa: BLE001 - une remise rate se réessaie
            continue
    if names and sent < len(names):
        return  # au moins un pilote n'a pas reçu : la passe suivante réessaie
    try:
        with db.transaction() as tx:
            tx.execute(
                "UPDATE work_creation_gate SET alerted_at = to_timestamp(%s)"
                " WHERE scope = %s AND alerted_at IS NULL",
                (time.time(), SCOPE))
    except Exception:  # noqa: BLE001 - une marque ratée ne défait pas le gel
        pass


def observe(db, *, now: float | None = None, cfg=None, listing=None,
            actor: str = ACTOR) -> dict:
    """Relève `work_items` et gèle la création sur une chute.

    Rend l'état de la porte, avec `new` quand ce passage a ouvert l'incident.
    Le gel et le relevé sont écrits sous `FOR UPDATE`; une création qui tient
    `FOR SHARE` ne peut donc pas se glisser entre la lecture et l'écriture.
    """
    now = time.time() if now is None else float(now)
    cfg = cfg if cfg is not None else getattr(db, "cfg", None)
    new_freeze = False
    with db.transaction() as tx:
        # La ligne existe avant le verrou : deux passes concurrentes en
        # créent une seule, la seconde ne fait rien sous le conflit.
        tx.execute(
            "INSERT INTO work_creation_gate (scope, max_id, item_count, observed_at)"
            " VALUES (%s, 0, 0, to_timestamp(%s))"
            " ON CONFLICT (scope) DO NOTHING", (SCOPE, now))
        row = _row(tx, lock="update")
        if row is None:  # pragma: no cover - la ligne vient d'être insérée
            raise RuntimeError("work_creation_gate row missing after insert")
        state = _state(row)
        if not state["frozen"]:
            current_max, current_count = _reading(tx)
            if (current_max < state["max_id"]
                    or current_count < state["item_count"]):
                reason = ("work_items fell from %d (max id %d) to %d (max id %d)"
                          % (state["item_count"], state["max_id"],
                             current_count, current_max))
                tx.execute(
                    "UPDATE work_creation_gate"
                    "   SET frozen_at = to_timestamp(%s), frozen_max_id = %s,"
                    "       frozen_count = %s, reason = %s, alerted_at = NULL"
                    " WHERE scope = %s AND frozen_at IS NULL",
                    (now, current_max, current_count, reason, SCOPE))
                state.update(frozen=True, frozen_ts=now, frozen_max_id=current_max,
                             frozen_count=current_count, reason=reason, alerted_ts=None)
                new_freeze = True
                _journal(tx, "creation.frozen", state, actor=actor,
                         reason=reason)
            else:
                tx.execute(
                    "UPDATE work_creation_gate"
                    "   SET max_id = %s, item_count = %s, observed_at = to_timestamp(%s)"
                    " WHERE scope = %s",
                    (current_max, current_count, now, SCOPE))
                state.update(max_id=current_max, item_count=current_count,
                             observed_ts=now)
    if state["frozen"] and (new_freeze or state.get("alerted_ts") is None):
        _alert(db, cfg, listing, state)
    return dict(state, new=new_freeze)


def lift(db, *, actor, reason, cfg=None) -> dict:
    """Lève le gel : geste de pilote, avec sa raison, journalisé.

    Le relevé repart de la file **telle qu'elle est à la levée** : sans cela,
    la passe suivante verrait le même écart et gèlerait de nouveau.
    """
    from . import events, work

    cfg = cfg if cfg is not None else getattr(db, "cfg", None)
    who = work.corrector(cfg, db, actor, what="creation gate lift",
                         history=False)
    text = " ".join(str(reason or "").split())
    if not text:
        raise CreationRefused(
            "creation gate lift: a reason is required (what proves the drop was"
            " intended or is restored)")
    now = time.time()
    current_max, current_count = _reading(db)
    with db.transaction() as tx:
        tx.execute(
            "INSERT INTO work_creation_gate (scope, max_id, item_count, observed_at)"
            " VALUES (%s, %s, %s, to_timestamp(%s))"
            " ON CONFLICT (scope) DO NOTHING", (SCOPE, current_max, current_count, now))
        row = _row(tx, lock="update")
        was_frozen = row is not None and row.get("frozen_ts") is not None
        tx.execute(
            "UPDATE work_creation_gate"
            "   SET max_id = %s, item_count = %s, observed_at = to_timestamp(%s),"
            "       frozen_at = NULL, frozen_max_id = NULL, frozen_count = NULL,"
            "       reason = '', alerted_at = NULL, lifted_at = to_timestamp(%s),"
            "       lifted_by = %s"
            " WHERE scope = %s",
            (current_max, current_count, now, now, who, SCOPE))
        events.record(tx, "creation.lifted", SCOPE, project=None, actor=who,
                      reason=text, max_id=current_max, item_count=current_count,
                      was_frozen=was_frozen)
    return {"changed": was_frozen, "lifted_by": who, "max_id": current_max,
            "item_count": current_count}
