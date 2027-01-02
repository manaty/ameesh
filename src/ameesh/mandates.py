# SPDX-License-Identifier: AGPL-3.0-only
"""#11711 (A1 de #11706) : le mandat signé de l'avatar délégué.

L'approbateur (l'humain de l'avatar signataire délégué, §10) règle depuis son
téléphone l'état de son mandat par un reçu `mandate` (façade `device-es256`,
opération `mandate-set` nommée par le canon sur la clé) :
``{state: actif|suspendu, families, not_after, seq}``.

* Le reçu ne fait que restreindre ou rétablir DANS les bornes du canon : une
  famille hors du canon (`extensions.ameesh.delegated_decision_signer.
  families`, défaut `DEFAULT_FAMILIES`) ou inconnue est refusée.
* `seq` strictement croissant par approbateur, sous verrou : un reçu de seq
  égal ou inférieur est refusé (`stale_seq`), si bien qu'une suspension ne
  peut être écrasée par un réglage arrivé en retard. Le nonce est consommé
  dans la transaction qui inscrit le mandat (`avatar_mandates`, 0679).
* `delegation_refusal` est lu à CHAQUE signature déléguée, sur la base
  partagée : suspendu, échu, famille retirée ou état illisible → refus clair.
  Sans mandat inscrit, le canon seul vaut (actif, toutes ses familles).
* `state_snapshot` rend l'état effectif complet (familles retenues, familles
  permises par le canon, `seq`) publié scellé à l'owner (#11865,
  `mandate_relay.state_envelope`) ; un refus `stale_seq` porte ce même état
  courant comme indice non authentifié (transmis en clair par le hub) pour
  que l'appareil relise le `seq` et en choisisse un supérieur : l'enveloppe
  scellée `mandate-state` reste l'autorité.
"""
from __future__ import annotations

import hashlib
import time

from . import receipts, storage
from . import decision_device as _decision_device

#: familles de délégation ameesh : migration additive de staging (§10) et
#: décision courante marquée délégable par le pilote (#11513)
FAMILY_STAGING = "staging-additive"
FAMILY_COURANTE = "courante"
DEFAULT_FAMILIES = (FAMILY_STAGING, FAMILY_COURANTE)
KNOWN_FAMILIES = frozenset(DEFAULT_FAMILIES)

ACTIF, SUSPENDU = receipts.MANDATE_STATES

#: codes stables d'un refus d'application (rendus à Nexlink dans l'accusé)
APPLIED = "applied"
FORMAT = "format"
FAMILY = "family"
STALE_SEQ = "stale_seq"
REPLAY = "replay"
UNREADABLE = "unreadable"


#: champs publics de l'état d'un mandat (#11865 : publiés scellés à l'owner
#: et rendus dans l'accusé `stale_seq`)
PUBLIC_STATE_FIELDS = ("approver", "state", "families", "not_after", "seq",
                       "canon_families")


class MandateError(ValueError):
    """Mandat refusé ou état illisible (raison lisible, `code` stable)."""

    def __init__(self, code: str, reason: str, *, current: dict | None = None):
        super().__init__(reason)
        self.code = code
        #: état courant (champs publics), indice non authentifié, quand un
        #: refus `stale_seq` le rapporte ; l'enveloppe scellée fait autorité
        self.current = current


def canon_families(cfg) -> tuple[str, ...]:
    """Les familles que le canon permet de déléguer ; MandateError si le
    canon est illisible ou la liste invalide (doute → aucune délégation)."""
    from . import decisions
    try:
        section = decisions.delegated_signer_section(cfg)
    except decisions.DecisionError as exc:
        raise MandateError(UNREADABLE, str(exc)) from exc
    families = section.get("families", list(DEFAULT_FAMILIES))
    if (not isinstance(families, list) or len(set(families)) != len(families)
            or any(f not in KNOWN_FAMILIES for f in families)):
        raise MandateError(UNREADABLE, "canon delegated_decision_signer.families: "
                           "distinct families among %s expected" % sorted(KNOWN_FAMILIES))
    return tuple(families)


def receipt_fingerprint(receipt) -> str:
    """Empreinte du reçu tel que reçu (JCS), liée au mandate_id."""
    parsed = receipts.parse_receipt(receipt)
    return hashlib.sha256(receipts.jcs.canonicalize(parsed.document)).hexdigest()


def _policy() -> receipts.Policy:
    return receipts.Policy(allow_facades=frozenset({receipts.MANDATE_FACADE}),
                           max_ttl=receipts.MANDATE_MAX_TTL)


def public_state(snapshot: dict) -> dict:
    """Les champs publics d'un instantané d'état (sans `occurred_ts`)."""
    return {key: snapshot[key] for key in PUBLIC_STATE_FIELDS}


def _epoch(value):
    """`not_after` lu en base (numeric -> float) rendu entier s'il l'est : le
    clair scellé est haché en JCS (`1767225600`, jamais `1767225600.0`)."""
    if value is None:
        return None
    number = float(value)
    return int(number) if number.is_integer() else number


def _state_snapshot(approver: str, row: dict | None, allowed: tuple[str, ...]) -> dict:
    """L'état effectif depuis la ligne courante `row` (ou None : canon seul),
    avec `occurred_ts` l'instant d'application (0.0 sans mandat inscrit) :
    la date d'un état reste stable d'une passe de publication à l'autre."""
    if row is None:
        return {"approver": approver, "state": ACTIF, "families": list(allowed),
                "not_after": None, "seq": 0, "canon_families": list(allowed),
                "occurred_ts": 0.0}
    families = row.get("families")
    if row.get("state") not in (ACTIF, SUSPENDU) or not isinstance(families, list):
        raise MandateError(UNREADABLE, "mandate state unreadable (seq %s)" % row.get("seq"))
    return {"approver": approver, "state": row["state"],
            "families": [f for f in families if f in allowed],
            "not_after": _epoch(row.get("not_after")), "seq": int(row["seq"]),
            "canon_families": list(allowed),
            "occurred_ts": float(row.get("applied_ts") or 0.0)}


def state_snapshot(cfg, db, approver: str) -> dict:
    """#11865 : l'état effectif du mandat de `approver` à publier scellé à
    l'owner (et à rapporter sur `stale_seq`) : champs publics
    (`PUBLIC_STATE_FIELDS`) et `occurred_ts` (stable, lu à la ligne courante).
    MandateError(UNREADABLE) si le canon ou la base ne se lisent pas."""
    allowed = canon_families(cfg)
    try:
        row = storage.of(db).decisions.mandate_current(approver)
    except Exception as exc:  # base, table ou droit : l'état est illisible
        raise MandateError(UNREADABLE, "mandate state unreadable: %s"
                           % type(exc).__name__) from exc
    return _state_snapshot(approver, row, allowed)


def apply(cfg, db, receipt, *, by: str, mandate_id: str | None = None,
          now: float | None = None) -> dict:
    """Vérifie et inscrit un reçu `mandate`. Rend la ligne inscrite (avec
    `replayed`: vrai si ce mandate_id était déjà appliqué avec ce même reçu).
    MandateError (code stable) sinon ; rien n'est inscrit ni consommé."""
    try:
        parsed = receipts.parse_receipt(receipt)
    except receipts.ReceiptError as exc:
        raise MandateError(FORMAT, "mandate receipt refused: %s" % exc) from exc
    if parsed.kind != "mandate":
        raise MandateError(FORMAT, "receipt of kind %s, mandate expected" % parsed.kind)
    request = parsed.request
    fingerprint = receipt_fingerprint(receipt)
    allowed = canon_families(cfg)
    outside = sorted(set(request["families"]) - set(allowed))
    if outside:
        raise MandateError(FAMILY, "families %s outside the canon (allowed: %s)"
                           % (", ".join(outside), ", ".join(allowed) or "none"))
    approver = request["approver"]
    with db.transaction() as tx:
        store = storage.of(tx).decisions
        store.mandate_lock(approver)
        if mandate_id is not None:
            known = store.mandate_by_id(mandate_id)
            if known is not None:
                if known["fingerprint"] != fingerprint:
                    raise MandateError(REPLAY, "mandate %s already processed with another "
                                       "receipt" % mandate_id)
                return dict(known, replayed=True)
        current = store.mandate_current(approver)
        if current is not None and int(request["seq"]) <= int(current["seq"]):
            snapshot = _state_snapshot(approver, current, allowed)
            raise MandateError(STALE_SEQ, "mandate seq %d refused: seq %d already applied "
                               "(a later setting never overwrites a newer one)"
                               % (request["seq"], current["seq"]),
                               current=public_state(snapshot))
        verdict = receipts.verify_receipt(
            tx, receipt, _policy(), kind="mandate", expect_decision="approve",
            consume_by=by, expected_operation=_decision_device.OPERATION_MANDATE,
            now=now)
        if not verdict.ok:
            raise MandateError(REPLAY if verdict.code == receipts.REPLAY else verdict.code,
                               "mandate receipt refused: %s" % verdict.reason)
        if not store.mandate_record(
                approver=approver, seq=int(request["seq"]), state=request["state"],
                families=list(request["families"]), not_after=request["not_after"],
                nonce=request["nonce"], fingerprint=fingerprint,
                credential_id=parsed.credential_id, mandate_id=mandate_id, applied_by=by):
            raise MandateError(REPLAY, "mandate seq %d or id %s already recorded"
                               % (request["seq"], mandate_id))
        row = store.mandate_current(approver)
    return dict(row, replayed=False)


def effective(cfg, db, approver: str) -> dict:
    """L'état du mandat de `approver` à l'instant : {state, families,
    not_after, seq} (seq 0 = aucun mandat inscrit : le canon seul).
    MandateError(UNREADABLE) si le canon ou la base ne se lisent pas."""
    snapshot = state_snapshot(cfg, db, approver)
    return {k: snapshot[k] for k in ("state", "families", "not_after", "seq")}


def delegation_refusal(cfg, db, approver: str | None, family: str,
                       now: float | None = None, *, lock: bool = False) -> str | None:
    """None si le mandat de `approver` couvre une signature déléguée de
    `family` à l'instant ; sinon la raison claire du refus. `lock` (dans la
    transaction qui signe) : relu sous le verrou partagé du mandat, qui
    sérialise avec `apply` (verrou exclusif) — une suspension en cours
    d'application est attendue puis vue, jamais manquée."""
    if not approver:
        return "delegation refused: no approver for the delegated signer"
    try:
        if lock:
            storage.of(db).decisions.mandate_lock_shared(approver)
        state = effective(cfg, db, approver)
    except MandateError as exc:
        return "delegation refused: %s" % exc
    except Exception as exc:  # verrou ou lecture impossibles : même refus
        return "delegation refused: mandate state unreadable: %s" % type(exc).__name__
    moment = time.time() if now is None else float(now)
    if state["state"] != ACTIF:
        return "delegation refused: mandate of %s suspended (seq %d)" % (
            approver, state["seq"])
    if state["not_after"] is not None and float(state["not_after"]) <= moment:
        return "delegation refused: mandate of %s expired (seq %d)" % (
            approver, state["seq"])
    if family not in state["families"]:
        return "delegation refused: family %s not delegated by %s (seq %d)" % (
            family, approver, state["seq"])
    return None


def _human(name) -> str | None:
    name = str(name or "").strip()
    return None if not name else name if name.startswith("human:") else "human:" + name


#: longueur du motif publié (première ligne de la question)
MOTIF_MAX = 200


def delegated_signatures(db, *, since_ts: float, until_ts: float | None = None) -> list[dict]:
    """#11711 (point 5) : les signatures déléguées (§10) de [since, until[,
    de la plus ancienne à la plus récente : ``{decision, option, date, motif,
    signer, approver, family, lot}``. Lues au journal des gestes réservés
    (approbation consommée signée `delegated`) et à la décision répondue."""
    from . import decisions, reserved_gestures
    until = time.time() + 1 if until_ts is None else float(until_ts)
    journal = reserved_gestures.journal(db, since_ts=float(since_ts), until_ts=until)
    out = []
    for gesture in journal["gestures"]:
        if (gesture.get("kind") != "decision"
                or gesture.get("signed_by") != decisions.SIGNED_BY_DELEGATED
                or not gesture.get("decision")):
            continue
        view = decisions.get(db, int(gesture["decision"])) or {}
        answer = view.get("answer") or {}
        question = str(view.get("question") or "").strip().splitlines()
        mark = decisions.delegable_mark(db, view) if view.get("id") else None
        out.append({
            "decision": int(gesture["decision"]),
            "option": answer.get("option"),
            "date": gesture.get("ts"),
            "motif": (question[0] if question else "")[:MOTIF_MAX],
            "signer": gesture.get("agent"),
            "approver": _human(gesture.get("approver")),
            "family": FAMILY_COURANTE if mark is not None else FAMILY_STAGING,
            "lot": view.get("lot"),
        })
    out.sort(key=lambda e: (float(e["date"] or 0), e["decision"]))
    return out
