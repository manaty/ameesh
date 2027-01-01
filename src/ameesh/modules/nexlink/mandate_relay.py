# SPDX-License-Identifier: AGPL-3.0-only
"""Le mandat signé de l'avatar délégué, relevé chez Nexlink, et la liste des
signatures déléguées publiée chiffrée à l'owner (#11711, A1 de #11706).

Même transport que les réponses signées (A3, #11667, ``decision_answers``) :
l'application Nexlink garde le réglage chiffré pour ameesh ; ameesh le
**relève** (aucune connexion entrante), le vérifie et l'applique
(``mandates.apply``), puis publie un accusé. Nexlink ne peut ni forger (clé
d'appareil, opération ``mandate-set``), ni modifier (reçu signé), ni rejouer
(nonce consommé, ``seq`` strictement croissant, ``exp`` ≤ 15 min), ni
élargir (familles bornées par le canon).

**Réglage scellé** (clair pour le hub ; c'est tout ce qu'il garde), chiffré
pour la **clé de réponse d'ameesh** (la même que A3 : même ``kid``, même code
d'enrôlement ``ameesh decide device answer-key show``) ::

    {"v": 1, "mandate_id": <uuid>, "approver": "human:…", "kid": <uuid>,
     "nonce": <b64 12 o>, "ciphertext": <b64 ct||tag>, "wrap": <b64>}

* CEK 32 o, AES-256-GCM, ``AAD = "1|<mandate_id>|mandate-setting|<approver>|<kid>"`` ;
* ``wrap`` : comme A3 (``wrapToX25519``, contexte ``{kid, gen 1}``) ;
* clair : ``{"v": 1, "kind": "mandate-setting", "receipt": {…}}`` — un reçu
  ``ameesh-receipt/1`` de nature ``mandate`` (``receipts._MANDATE_FIELDS``),
  dont ``request.approver`` est l'``approver`` de l'enveloppe.

**Transport** : ``GET /mesh/alerts/mandates`` (même HMAC que ``POST
/mesh/alerts``) → ``{"mandates": [scellés…]}`` ; puis ``POST
/mesh/alerts/mandates/<mandate_id>/result`` ``{"result": "applied"|"refused",
"code": <code>, "seq": <seq appliqué ou null>}``.

**Codes** (liste fermée) : ``applied``, ``replay``, ``stale_seq``, ``family``,
``expired``, ``revoked_authenticator``, ``operation``, ``format``,
``unreadable``. ``mandate_id`` déjà appliqué avec le même reçu : ``applied``
(rien n'est réappliqué) ; avec un autre : ``replay``.

**Liste des signatures déléguées** : une enveloppe ``kind=delegation`` par
signature, sur ``POST /mesh/alerts``, chiffrée aux clés de l'owner comme le
fil des décisions (``decision_feed``) ; ``alert_id = uuid5(NAMESPACE,
"delegation:<decision>")``, ``subject_id`` celui de la décision,
``AAD = "v|alert_id|occurred_at|delegation|subject_id|signed"`` ; clair ::

    {"kind": "delegation", "subject_id": …, "decision": N, "option": "a",
     "date": <iso utc>, "motif": "…", "signer": "bureau",
     "approver": "human:…", "family": "courante"|"staging-additive", "lot": N}
"""
from __future__ import annotations

import json
import re
import uuid

from . import alerts, decision_answers, decision_feed

MANDATE_V = 1
KIND = "mandate-setting"
DELEGATION_KIND = "delegation"
DELEGATION_STATE = "signed"
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "ameesh:delegation-feed:v1")
#: réglages traités au plus par passage (le reste au suivant)
MAX_PER_PASS = 20
#: signatures déléguées publiées au plus par passage, et leur fenêtre
DELEGATIONS_PER_PASS = 20
DELEGATIONS_WINDOW_S = 7 * 86400.0
MAX_PLAINTEXT = 64 * 1024
APPLIED = "applied"
REFUSED = "refused"
CODES = ("applied", "replay", "stale_seq", "family", "expired",
         "revoked_authenticator", "operation", "format", "unreadable")
_CODE_MAP = {
    "iat_future": "expired", "ttl": "expired",
    "revoked_authenticator": "revoked_authenticator",
    "unknown_authenticator": "revoked_authenticator",
    "foreign_authenticator": "revoked_authenticator",
    "unknown_approver": "revoked_authenticator", "canon_ref": "revoked_authenticator",
    "facade_refused": "operation", "kind": "format",
}
_ENVELOPE_KEYS = frozenset({"v", "mandate_id", "approver", "kid", "nonce",
                            "ciphertext", "wrap"})
_PLAIN_KEYS = frozenset({"v", "kind", "receipt"})
_HUMAN_RE = re.compile(r"^human:[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class MandateRelayError(ValueError):
    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


def mandate_aad(mandate_id: str, approver: str, kid: str) -> bytes:
    return ("%d|%s|%s|%s|%s" % (MANDATE_V, mandate_id, KIND, approver, kid)).encode("utf-8")


def seal(public: bytes, *, mandate_id: str, receipt: dict, cek: bytes | None = None,
         nonce: bytes | None = None, ephemeral_private: bytes | None = None,
         wrap_nonce: bytes | None = None) -> dict:
    """Ce que fait l'application (tests et vecteurs ; ameesh ne scelle pas)."""
    kid = decision_answers.key_id(public)
    approver = receipt["request"]["approver"]
    plain = json.dumps({"v": MANDATE_V, "kind": KIND, "receipt": receipt},
                       ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")).encode("utf-8")
    cek = alerts.new_cek() if cek is None else bytes(cek)
    nonce, sealed = alerts.seal_content(cek, plain, mandate_aad(mandate_id, approver, kid),
                                        nonce=nonce)
    wrapped = alerts.wrap_to_x25519(public, alerts.WrapContext(kid, decision_answers.KEY_GEN),
                                    cek, ephemeral_private=ephemeral_private,
                                    nonce=wrap_nonce)
    return {"v": MANDATE_V, "mandate_id": mandate_id, "approver": approver, "kid": kid,
            "nonce": alerts.b64e(nonce), "ciphertext": alerts.b64e(sealed),
            "wrap": alerts.b64e(wrapped)}


def open_mandate(private: bytes, envelope) -> dict:
    """Déchiffre et contrôle un réglage scellé ; rend ``{mandate_id,
    approver, receipt}``. MandateRelayError sinon (rien n'est appliqué)."""
    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_KEYS:
        raise MandateRelayError("format", "sealed mandate: fields %s expected"
                                % sorted(_ENVELOPE_KEYS))
    if envelope["v"] != MANDATE_V:
        raise MandateRelayError("format", "sealed mandate: version %d expected" % MANDATE_V)
    kid = decision_answers.key_id(decision_answers.public_of(private))
    if envelope["kid"] != kid:
        raise MandateRelayError("format", "sealed mandate for key %s, not ameesh's answer "
                                "key %s" % (envelope["kid"], kid))
    approver = envelope["approver"]
    if not isinstance(approver, str) or not _HUMAN_RE.fullmatch(approver):
        raise MandateRelayError("format", "sealed mandate: approver human:<id> expected")
    try:
        mandate_id = str(uuid.UUID(str(envelope["mandate_id"])))
        cek = alerts.unwrap_from_x25519(
            private, alerts.WrapContext(kid, decision_answers.KEY_GEN),
            alerts.b64d(envelope["wrap"]))
        plain = alerts.open_content(cek, alerts.b64d(envelope["nonce"]),
                                    alerts.b64d(envelope["ciphertext"]),
                                    mandate_aad(mandate_id, approver, kid))
    except Exception as exc:  # noqa: BLE001 - InvalidTag, ValueError…
        raise MandateRelayError("format", "sealed mandate undecryptable (%s)"
                                % type(exc).__name__) from None
    if len(plain) > MAX_PLAINTEXT:
        raise MandateRelayError("format", "sealed mandate too large")
    try:
        data = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise MandateRelayError("format", "sealed mandate: invalid JSON") from None
    if not isinstance(data, dict) or set(data) != _PLAIN_KEYS:
        raise MandateRelayError("format", "mandate: fields %s expected" % sorted(_PLAIN_KEYS))
    if data["v"] != MANDATE_V or data["kind"] != KIND or not isinstance(data["receipt"], dict):
        raise MandateRelayError("format", "mandate: %s v%d expected" % (KIND, MANDATE_V))
    request = data["receipt"].get("request")
    if not isinstance(request, dict) or request.get("approver") != approver:
        raise MandateRelayError("format", "the receipt is signed for another approver")
    return {"mandate_id": mandate_id, "approver": approver, "receipt": data["receipt"]}


def code_of(code) -> str:
    code = _CODE_MAP.get(code, code)
    return code if code in CODES else "format"


def _outcome(mandate_id, code, reason="", seq=None) -> dict:
    code = code_of(code)
    return {"mandate_id": mandate_id, "result": APPLIED if code == APPLIED else REFUSED,
            "code": code, "seq": seq if code == APPLIED else None, "reason": reason}


def apply(cfg, db, private: bytes, envelope, *, by: str = "nexlink-mandates",
          now: float | None = None) -> dict:
    """Ouvre, vérifie et applique UN réglage scellé. Une erreur de base
    remonte, rien n'est inscrit : le pli sera relevé de nouveau."""
    from ... import mandates
    mandate_id = envelope.get("mandate_id") if isinstance(envelope, dict) else None
    try:
        opened = open_mandate(private, envelope)
    except MandateRelayError as exc:
        return _outcome(mandate_id, exc.code, str(exc))
    try:
        row = mandates.apply(cfg, db, opened["receipt"], by=by,
                             mandate_id=opened["mandate_id"], now=now)
    except mandates.MandateError as exc:
        return _outcome(opened["mandate_id"], exc.code, str(exc))
    return _outcome(opened["mandate_id"], APPLIED,
                    "already applied" if row.get("replayed") else "", int(row["seq"]))


def result_body(outcome: dict) -> dict:
    return {"result": outcome["result"], "code": code_of(outcome.get("code")),
            "seq": outcome.get("seq")}


# --------------------------------------------------------------------------
# liste des signatures déléguées
# --------------------------------------------------------------------------

def delegation_alert_id(decision_id: int) -> str:
    return str(uuid.uuid5(NAMESPACE, "delegation:%d" % int(decision_id)))


def delegation_aad(alert_id: str, occurred_at: str, subject_id: str,
                   version: int = alerts.ENVELOPE_V) -> bytes:
    return ("%d|%s|%s|%s|%s|%s" % (int(version), alert_id, occurred_at, DELEGATION_KIND,
                                   subject_id, DELEGATION_STATE)).encode("utf-8")


def delegation_content(entry: dict, occurred_at: str) -> dict:
    return {"kind": DELEGATION_KIND, "subject_id": decision_feed.subject_id(entry["decision"]),
            "decision": int(entry["decision"]), "option": entry.get("option"),
            "date": occurred_at, "motif": entry.get("motif") or "",
            "signer": entry.get("signer"), "approver": entry.get("approver"),
            "family": entry.get("family"), "lot": entry.get("lot")}


def delegation_envelope(entry: dict, keys: dict, *, iso_utc, cek: bytes | None = None,
                        nonce: bytes | None = None, ephemeral_private: bytes | None = None,
                        wrap_nonce: bytes | None = None) -> dict | None:
    """L'enveloppe d'une signature déléguée, chiffrée aux clés de l'owner ;
    None sans clé active (jamais d'enveloppe sans contenu)."""
    active = keys.get("keys") or []
    if not active:
        return None
    ident = delegation_alert_id(entry["decision"])
    subject = decision_feed.subject_id(entry["decision"])
    occurred_at = iso_utc(float(entry.get("date") or 0))
    cek = alerts.new_cek() if cek is None else bytes(cek)
    plain = json.dumps(delegation_content(entry, occurred_at), ensure_ascii=False,
                       sort_keys=True, separators=(",", ":")).encode("utf-8")
    nonce, sealed = alerts.seal_content(cek, plain, delegation_aad(ident, occurred_at, subject),
                                        nonce=nonce)
    wraps = []
    for key in active:
        wrapped = alerts.wrap_to_x25519(key["public_key"],
                                        alerts.WrapContext(keys["account_id"], key["gen"]),
                                        cek, ephemeral_private=ephemeral_private,
                                        nonce=wrap_nonce)
        wraps.append({"key_id": key["key_id"], "gen": key["gen"],
                      "wrap": alerts.b64e(wrapped)})
    return {"v": alerts.ENVELOPE_V, "alert_id": ident, "severity": "normal",
            "occurred_at": occurred_at, "kind": DELEGATION_KIND, "subject_id": subject,
            "state": DELEGATION_STATE, "ciphertext": alerts.b64e(sealed),
            "nonce": alerts.b64e(nonce), "wraps": wraps}
