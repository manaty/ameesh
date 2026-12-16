# SPDX-License-Identifier: AGPL-3.0-only
"""#7624 — complete in-flight review seats after an audited canon move.

Runs after canon sync, before the ordinary unavailable/capacity recovery.
The journal keys each successful check to its exact freeze and policy sources;
another host or a restarted runner does not resend acquired review requests.
#7941 : un constat (attente, échec terminal, échec transitoire après la borne)
est clé par gel, jamais par signature du canon — une nouvelle époque ne
renvoie pas le même avis au pilote.
"""
from __future__ import annotations

import hashlib
import json
import re

from . import mail, registry, review_designation_activation as act
from . import storage, work_lifecycle as lifecycle

CURSOR = "review-canon-refresh.cursor"
PREFIX = "review-canon-refresh:"
#: #10608 : clé de réconciliation du quorum d'un lot `validated` — la porte
#: des avis est relue quand la désignation, les sièges ou le canon changent ;
#: une porte ouverte est mémorisée par cette clé pour ne pas relire Git à
#: chaque passe du contrôle du canon.
QUORUM_PREFIX = PREFIX + "quorum:"
#: #7941 : un échec transitoire de complétion ne fait alerter qu'après ce
#: nombre de passes ; les passes antérieures ne laissent qu'une ligne d'essai.
TRANSIENT_NOTICE_AFTER = 3
#: une issue finale du gel : le contrôle de politique est clos pour cette
#: signature du canon (`checked:`), aucun courrier au pilote.
RESOLVED_STATES = frozenset(("designated", "manual", "none", "carried"))


def _refs(cfg, db, project):
    errors = []
    refs = [str(loaded.source or "%s@%s" % (source.repo, commit))
            for source, commit, loaded in act.policy_sources(cfg, db, project, errors)]
    if not refs:
        raise act.NoCanon("; ".join(errors) or "no readable review policy")
    return refs


def _recorded_policy(db, lot, freeze) -> str:
    """The policy ref of this freeze's current designation mark, or "".

    The mark is written with the canon source read at designation time
    (`policy_ref`), so it is the exact reference to compare with the policy
    sources of the refresh pass. A carried mark or an old writer may not name
    one: the caller treats that as a move and keeps the pre-#8265 behaviour.
    """
    try:
        effective = act._effective_mark(
            db, int(lot), int(freeze["id"]),
            since_ts=float((freeze or {}).get("at_ts") or 0.0))
    except Exception:  # noqa: BLE001 - an unreadable journal is not a proof
        return ""
    if effective is None:
        return ""
    return str((effective[2] or {}).get("policy_ref") or "")


#: the exact canon commit inside a policy ref (`<checkout>@<commit>:<file>`)
_REF_COMMIT = re.compile(r"@([0-9a-f]{40}|[0-9a-f]{64}):")


def _ref_commit(ref) -> str:
    found = _REF_COMMIT.search(str(ref or ""))
    return found.group(1) if found else ""


def _policy_moved(result, refs, recorded: str) -> bool:
    """Did the audited canon change since the freeze's designation (#8265)?

    The comparison is on the canon commit, never on the checkout path: two
    hosts of the mesh may hold the same canon at different paths, and a path
    difference alone is not a policy publication.
    """
    current = {str(ref) for ref in refs or ()}
    commits = {_ref_commit(ref) for ref in current}
    commits.discard("")

    def moved(ref) -> bool:
        commit = _ref_commit(ref)
        if commit and commits:
            return commit not in commits
        return str(ref or "") not in current

    if recorded:
        return moved(recorded)
    # No mark before the pass: the refresh may itself have written the first
    # designation. Its policy ref says whether that read is the current one.
    return moved((result or {}).get("policy_ref"))


def _record(cfg, db, item, freeze, prefix, result, *, refs=(), recorded_policy=""):
    """A successful check per canon signature, an alert at most once per freeze.

    #7662 : a `stale` result means the designation moved under the read, not
    that the policy failed: nothing is written, so the next pass re-reads it.

    #7941 : le constat ne se répète plus à chaque époque du canon. Un succès
    reste clé par signature (`checked:`) : la politique doit être relue quand
    elle bouge. Une attente, un échec terminal (cible disparue à la forge) et
    un échec transitoire après la borne sont clés **par gel**, sans signature :
    le pilote reçoit un seul courrier par gel, quel que soit le nombre de
    signatures publiées ensuite.

    #8265 : une attente n'alerte que si la politique du canon a réellement
    changé depuis la désignation du gel. À politique inchangée, le gel a déjà
    envoyé son avis « Designation at freeze incomplete » ; le contrôle ne le
    double pas d'un « canon policy changed » qui serait faux. La désignation
    reste rejouée à chaque passe : la capacité peut revenir.
    """
    lot = int(item["id"])
    state = str(result.get("state") or "")
    if state == "stale":
        # #7662 : un gel ou un siège a bougé pendant la complétion du
        # plancher : la désignation lue n'est plus la courante, ce n'est pas
        # un échec de la politique. Aucune note, aucun courrier au pilote et
        # pas de clé `checked:` — la passe suivante relit ce lot.
        return
    if state == act.rd.WAITING and not _policy_moved(result, refs, recorded_policy):
        # #8265 : le gel a déjà son avis d'attente (capacité, provenance) ;
        # à politique inchangée, un second courrier au pilote serait un faux
        # « canon policy changed ». Rien n'est écrit : la désignation reste
        # rejouée à la passe suivante, où la capacité peut être revenue.
        return
    freeze_prefix = "%s%d:%d:" % (PREFIX, lot, freeze["id"])
    checked = prefix + "checked:"
    why = result.get("why") or "review seats complete"
    terminal = bool(result.get("terminal"))
    threads = []
    with db.transaction() as tx:
        if not act._lock_current_freeze(tx, lot, freeze):
            return
        journal = storage.of(tx).work
        if state in RESOLVED_STATES:
            if journal.events_noted(checked, 0.0, ids=[lot]):
                return
            journal.note(lot, item["state"],
                         "%s canon policy rechecked: %s; %s"
                         % (checked, state, why), act.SENDER)
            return
        if state == act.rd.WAITING:
            # Une attente de capacité est une désignation valide : elle est
            # réessayée à chaque passe (la capacité peut revenir) mais
            # n'alerte qu'une fois pour ce gel, pas à chaque époque du canon.
            key = freeze_prefix + "waiting:"
        elif terminal:
            key = freeze_prefix + "terminal:"
        else:
            attempts_key = freeze_prefix + "attempt:"
            attempts = len(journal.events_noted(attempts_key, 0.0, ids=[lot]) or ())
            key = freeze_prefix + "transient:"
            if attempts + 1 < TRANSIENT_NOTICE_AFTER:
                # Silencieux jusqu'à la borne : une forge ou un fetch qui
                # échoue une fois ne doit pas alarmer le pilote.
                journal.note(lot, item["state"],
                             "%s attempt %d/%d: %s"
                             % (attempts_key, attempts + 1,
                                TRANSIENT_NOTICE_AFTER, why), act.SENDER)
                return
        if not journal.events_noted(key, 0.0, ids=[lot]):
            text = "%s canon policy rechecked: %s; %s" % (key, state, why)
            journal.note(lot, item["state"], text, act.SENDER)
            notify = act._notify(cfg, tx, str(item.get("app") or ""),
                                 registry.overview(tx))
            if notify:
                # #10611 : avis de suivi sans geste immédiat — le pilote le
                # lit à son tour suivant, sans réveil (même mécanique que
                # #10453).
                mail.send(tx, act.SENDER, notify,
                          "Lot #%d: canon policy changed; reviewer completion needs "
                          "attention on freeze #%s (%s). %s" % (
                              lot, freeze["id"], freeze["sha"], text),
                          work_item_id=str(lot), payload={"info": True},
                          after_commit=threads)
        if terminal and not journal.events_noted(checked, 0.0, ids=[lot]):
            # Un échec terminal ne redevient pas lisible en relisant la même
            # époque : la signature est marquée close, une nouvelle époque du
            # canon rejouera la lecture (sans nouveau courrier).
            journal.note(lot, item["state"],
                         "%s canon policy rechecked: unavailable; %s"
                         % (checked, why), act.SENDER)
    act._drain(db, threads)


def _quorum_digest(cfg, db, lot, freeze, item, refs) -> str:
    """#10608 : empreinte des faits dont dépend la porte d'un lot validé.

    Le gel, tous les jalons, les champs de la ligne lus par la porte, la
    marque de désignation effective (son id, son type, l'état, le compte
    requis et la référence de politique qu'elle a lue), le plancher d'avis et
    les familles exclues du lot, la décision de production signée liée au lot
    et la signature du canon relu. Une réécriture de désignation, une
    exclusion, un plancher, une décision de prod ou une publication du canon
    change la clé ; une note quelconque non.
    """
    num = int(lot)
    try:
        effective = act._effective_mark(
            db, num, int(freeze["id"]),
            since_ts=float((freeze or {}).get("at_ts") or 0.0))
    except Exception:  # noqa: BLE001 - journal illisible : clé courante quand même
        effective = None
    mark = ""
    if effective:
        payload = effective[2] if len(effective) > 2 else {}
        payload = payload if isinstance(payload, dict) else {}
        mark = "|".join(str(value or "") for value in (
            effective[0], effective[1], payload.get("state"),
            payload.get("required"), payload.get("policy_ref")))
    from . import review_exclusion, review_floor
    try:
        production_floor = review_floor.production_decision_floor(db, num)
    except Exception as exc:  # noqa: BLE001 - une lecture ratée ne se mémorise pas
        production_floor = "unreadable:%s:%s" % (
            type(exc).__name__, str(exc)[:120])
    try:
        floor = review_floor.of_lot(db, num, cfg=cfg)
        floor_state = [floor.get("floor"), floor.get("human_floor")]
    except Exception as exc:  # noqa: BLE001 - idem, clé distincte de l'absente
        floor_state = "unreadable:%s:%s" % (type(exc).__name__, str(exc)[:120])
    try:
        exclusions = sorted(
            str(value) for value in review_exclusion.families(db, num, cfg=cfg))
    except Exception as exc:  # noqa: BLE001
        exclusions = "unreadable:%s:%s" % (type(exc).__name__, str(exc)[:120])
    try:
        marks = storage.of(db).work.milestones(num, None)
        mark_sig = sorted(
            [str(m.get("id") or ""), str(m.get("kind") or ""),
             str(m.get("sha") or ""), str(m.get("actor") or ""),
             str(m.get("verdict") or ""), str(m.get("at_ts") or ""),
             bool(m.get("annulled"))]
            for m in (marks or ()))
    except Exception as exc:  # noqa: BLE001
        mark_sig = "unreadable:%s:%s" % (type(exc).__name__, str(exc)[:120])
    reviewers = sorted(str(name or "").strip()
                       for name in (item.get("reviewers") or ())
                       if str(name or "").strip())
    gate_item = {key: item.get(key) for key in (
        "id", "app", "type", "assignee", "package_id", "branch",
        "branch_target", "pr_ref", "reviewer", "reviewers")}
    raw = json.dumps({"refs": list(refs or ()),
                      "freeze": [freeze.get("id"), str(freeze.get("sha") or "")],
                      "marks": mark_sig, "mark": mark,
                      "item": gate_item, "reviewers": reviewers,
                      "production_floor": production_floor,
                      "floor": floor_state, "exclusions": exclusions},
                     sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _reconcile_validated(cfg, db, lot, item, freeze, refs) -> dict:
    """#10608 : relit la porte d'un lot `validated` et le rend à `qa` si perdue.

    Appelé à chaque passage du contrôle du canon pour les lots validés (y
    compris ceux déjà marqués `checked:`, pour rattraper les lots existants).
    Une porte ouverte est mémorisée par l'empreinte de `_quorum_digest` ; une
    porte définitivement refusée fait redescendre le lot sous verrou
    (`reconcile_validated_quorum`), une porte illisible ou `None` n'est pas
    mémorisée et sera relue. Ne touche jamais un quorum encore valide, même
    avec un siège en surplus (#4851).
    """
    current = storage.of(db).work.get(int(lot)) or {}
    if str(current.get("state") or "") != lifecycle.VALIDATED:
        return {"lot": int(lot), "demoted": False}
    digest = _quorum_digest(cfg, db, lot, freeze, current, refs)
    prefix = "%s%d:%d:%s:" % (QUORUM_PREFIX, int(lot), int(freeze["id"]), digest)
    # #10645 : la note s'écrit `prefix + "checked: …"` (sans espace) ; la forme
    # avec espace, écrite de 5427fa84e à ce correctif, reste lue pour les lots
    # déjà notés.
    noted = storage.of(db).work.events_noted
    if (noted(prefix + "checked:", 0.0, ids=[int(lot)])
            or noted(prefix + " checked:", 0.0, ids=[int(lot)])):
        return {"lot": int(lot), "demoted": False, "checked": True}
    result = storage.of(db).work.reconcile_validated_quorum(int(lot))
    if result.get("demoted"):
        return result
    if result.get("gate_ok") is True:
        try:
            storage.of(db).work.note(
                int(lot), lifecycle.VALIDATED,
                "%schecked: review gate open (validated quorum kept)" % prefix,
                act.SENDER)
        except Exception:  # noqa: BLE001 - la porte reste ouverte au prochain contrôle
            pass
    return result


def after_sync(cfg, db, *, limit=act.RETRY_LIMIT):
    """Fair bounded scan of frozen lots, including members already in a packet.

    A policy publication can raise the gate even when the former designation
    was final. Keep that designation and complete only its missing seats.
    Failed reads remain retryable; an explicit notice goes to the pilot.

    #10608 : un lot `validated` est ensuite réconcilié avec sa vraie porte —
    y compris quand son contrôle de politique est déjà marqué `checked:` —
    pour qu'une désignation réécrite qui fait perdre le quorum (correcteur
    exclu, famille exclue, siège remplacé) rende le lot à `qa` et son siège
    dû visible. Un quorum encore ouvert reste `validated`.
    """
    out = {"examined": 0, "refreshed": 0, "demoted": 0, "errors": []}
    cursor = act._read_cursor(cfg, CURSOR)
    try:
        def rows(after):
            return db.query(
                "SELECT w.id, w.state, w.app FROM work_items w"
                " WHERE w.state IN (%s, %s) AND w.id > %s"
                " AND EXISTS (SELECT 1 FROM work_item_milestones m"
                " WHERE m.work_item_id = w.id AND m.kind = 'frozen')"
                " ORDER BY w.id LIMIT %s",
                (lifecycle.QA, lifecycle.VALIDATED, after, max(0, int(limit))))
        pending = rows(cursor)
        if not pending and cursor:
            pending = rows(0)
        sources = {}
        for item in pending:
            lot = int(item["id"])
            out["examined"] += 1
            cursor = lot
            freeze = None
            try:
                freeze = act._latest_freeze(db, lot)
                if not freeze:
                    continue
                project = str(item.get("app") or "")
                if project not in sources:
                    sources[project] = _refs(cfg, db, project)
                refs = sources[project]
                signature = hashlib.sha256("\n".join([project, *refs]).encode()).hexdigest()
                prefix = "%s%d:%d:%s:" % (PREFIX, lot, freeze["id"], signature)
                before_state = str(item.get("state") or "")
                result_state = ""
                if not storage.of(db).work.events_noted(prefix + "checked:", 0.0, ids=[lot]):
                    recorded_policy = _recorded_policy(db, lot, freeze)
                    result = act.designate(cfg, db, lot, freeze=freeze, refresh_policy=True)
                    result_state = str((result or {}).get("state") or "")
                    fresh = storage.of(db).work.get(lot) or item
                    _record(cfg, db, fresh, freeze, prefix, result,
                            refs=refs, recorded_policy=recorded_policy)
                    if result_state != "stale":
                        out["refreshed"] += 1
                    if (before_state == lifecycle.VALIDATED
                            and str(fresh.get("state") or "") == lifecycle.QA):
                        out["demoted"] += 1
                else:
                    fresh = storage.of(db).work.get(lot) or item
                if result_state in ("stale", "unavailable", "unfrozen"):
                    continue
                if str(fresh.get("state") or "") == lifecycle.VALIDATED:
                    reconciled = _reconcile_validated(cfg, db, lot, fresh, freeze, refs)
                    if reconciled.get("demoted"):
                        out["demoted"] += 1
            except Exception as exc:  # one lot never prevents the next one
                out["errors"].append("#%d: %s: %s" % (lot, type(exc).__name__, str(exc)[:160]))
                if freeze:
                    try:
                        _record(cfg, db, item, freeze,
                                "%s%d:%d:unavailable:" % (PREFIX, lot, freeze["id"]),
                                {"state": "unavailable", "why": str(exc)[:200]})
                    except Exception:
                        pass  # a pilot notice must not stop the fair scan
        act._write_cursor(cfg, CURSOR, cursor)
    except Exception as exc:  # canon sync must survive an unreadable queue
        out["errors"].append("%s: %s" % (type(exc).__name__, str(exc)[:160]))
    return out
