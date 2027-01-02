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

**État courant du mandat** (#11865) : sur ``POST /mesh/alerts``, une enveloppe
``kind=mandate-state`` par état effectif de l'approbateur, scellée aux clés de
l'owner (un ``wrap`` par clé active, comme la liste des signatures) ; le hub
ne peut ni la forger (HMAC du canal), ni la lire, ni la modifier. Identité et
AAD déterministes :

* ``STATE_NAMESPACE = uuid5(NAMESPACE_URL, "ameesh:mandate-state-feed:v1")`` ;
* ``subject_id = uuid5(STATE_NAMESPACE, "mandate-state:<approver>")`` — stable
  pour toute la vie de l'approbateur ;
* ``alert_id = uuid5(STATE_NAMESPACE, "mandate-state:<approver>:<digest>")``
  où ``digest = sha256(JCS(contenu))`` : clé d'idempotence du hub, elle change
  dès que l'état effectif change (seq, état, familles retenues, fin, familles
  permises par le canon) et reste la même sinon ;
* enveloppe claire ::

    {"v": 1, "alert_id": <uuid v5>, "severity": "normal",
     "occurred_at": "…Z", "kind": "mandate-state", "subject_id": <uuid v5>,
     "state": "actif"|"suspendu", "ciphertext": <base64 ct||tag>,
     "nonce": <base64 12 o>, "wraps": [{"key_id": …, "gen": …, "wrap": …}]}

  ``occurred_at`` est l'instant d'application du mandat courant (``applied_at``
  de la ligne), ou ``1970-01-01T00:00:00Z`` sans mandat inscrit (seq 0) : la
  date d'un état est stable d'une passe à l'autre ;
* clair ::

    {"kind": "mandate-state", "approver": "human:…",
     "state": "actif"|"suspendu", "families": […], "not_after": <epoch|null>,
     "seq": <entier >= 0>, "canon_families": […]}

  ``families`` sont les familles retenues (intersection avec le canon),
  ``canon_families`` celles que le canon permet
  (``delegated_decision_signer.families``, défaut ``staging-additive`` +
  ``courante``), ``not_after`` est l'époque UTC ou ``null``, ``seq`` vaut 0
  quand aucun mandat n'est inscrit. Un nouvel appareil lit cet état, l'affiche
  fidèlement et choisit un ``seq`` strictement supérieur au courant ; le hub
  garde la première enveloppe pour chaque ``alert_id`` (idempotence) ;
* AAD : ``"1|<alert_id>|<occurred_at>|mandate-state|<subject_id>|<state>"``.
  Sans clé active, rien n'est envoyé (jamais de contenu en clair ni de
  ``content_free``) ;
* ``open_state`` ouvre et contrôle une enveloppe côté owner/appareil (vecteurs
  de scellement/ouverture).

Un réglage refusé ``stale_seq`` rapporte en plus l'état courant dans son
accusé : ``{"result": "refused", "code": "stale_seq", "seq": null,
"current": {"approver", "state", "families", "not_after", "seq",
"canon_families"}}`` — l'appareil relit le ``seq`` courant et propose un
``seq`` strictement supérieur, sans écraser un changement concurrent. Ce
``current`` part en clair par le hub et n'est pas authentifié : c'est un
indice, l'appareil fait autorité de l'enveloppe scellée ``mandate-state``
(``open_state``) pour afficher l'état.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid

from . import alerts, decision_answers, decision_feed

MANDATE_V = 1
KIND = "mandate-setting"
DELEGATION_KIND = "delegation"
DELEGATION_STATE = "signed"
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "ameesh:delegation-feed:v1")
STATE_KIND = "mandate-state"
STATE_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "ameesh:mandate-state-feed:v1")
_STATE_STATES = ("actif", "suspendu")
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
_STATE_ENVELOPE_KEYS = frozenset({"v", "alert_id", "severity", "occurred_at",
                                  "kind", "subject_id", "state", "ciphertext",
                                  "nonce", "wraps"})
_STATE_CONTENT_KEYS = frozenset({"kind", "approver", "state", "families",
                                 "not_after", "seq", "canon_families"})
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


def _outcome(mandate_id, code, reason="", seq=None, current=None) -> dict:
    code = code_of(code)
    outcome = {"mandate_id": mandate_id,
               "result": APPLIED if code == APPLIED else REFUSED,
               "code": code, "seq": seq if code == APPLIED else None,
               "reason": reason}
    if current is not None:
        outcome["current"] = current
    return outcome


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
        return _outcome(opened["mandate_id"], exc.code, str(exc),
                        current=getattr(exc, "current", None))
    return _outcome(opened["mandate_id"], APPLIED,
                    "already applied" if row.get("replayed") else "", int(row["seq"]))


def result_body(outcome: dict) -> dict:
    body = {"result": outcome["result"], "code": code_of(outcome.get("code")),
            "seq": outcome.get("seq")}
    if outcome.get("current") is not None:
        body["current"] = outcome["current"]
    return body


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


# --------------------------------------------------------------------------
# état courant du mandat (scellé à l'owner, #11865)
# --------------------------------------------------------------------------

def _content_json(content: dict) -> bytes:
    return json.dumps(content, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def state_subject_id(approver: str) -> str:
    """L'identité stable de l'état du mandat d'un approbateur."""
    return str(uuid.uuid5(STATE_NAMESPACE, "mandate-state:%s" % approver))


def state_digest(content: dict) -> str:
    """Empreinte JCS du contenu clair : elle fixe l'``alert_id``."""
    return hashlib.sha256(_content_json(content)).hexdigest()


def state_alert_id(content: dict) -> str:
    """Clé d'idempotence du hub pour cet état effectif (change avec lui)."""
    approver = str(content["approver"])
    return str(uuid.uuid5(STATE_NAMESPACE, "mandate-state:%s:%s"
                          % (approver, state_digest(content))))


def state_content(snapshot: dict) -> dict:
    """Le clair publié d'un instantané d'état (`mandates.state_snapshot`)."""
    return {"kind": STATE_KIND, "approver": str(snapshot["approver"]),
            "state": snapshot["state"], "families": list(snapshot["families"]),
            "not_after": snapshot["not_after"], "seq": int(snapshot["seq"]),
            "canon_families": list(snapshot["canon_families"])}


def state_aad(alert_id: str, occurred_at: str, subject_id: str, state: str,
              version: int = alerts.ENVELOPE_V) -> bytes:
    """L'AAD d'une enveloppe ``kind=mandate-state`` : lie le chiffré à
    l'approbateur, à l'alerte et à l'état clair."""
    return ("%d|%s|%s|%s|%s|%s" % (int(version), alert_id, occurred_at,
                                    STATE_KIND, subject_id, state)).encode("utf-8")


def state_envelope(snapshot: dict, keys: dict, *, iso_utc,
                   cek: bytes | None = None, nonce: bytes | None = None,
                   ephemeral_private: bytes | None = None,
                   wrap_nonce: bytes | None = None) -> dict | None:
    """L'enveloppe scellée de l'état courant, aux clés actives de l'owner ;
    ``None`` sans clé active (jamais de contenu en clair). ``cek``, ``nonce``,
    ``ephemeral_private`` et ``wrap_nonce`` ne servent qu'aux vecteurs."""
    active = keys.get("keys") or []
    if not active:
        return None
    content = state_content(snapshot)
    ident = state_alert_id(content)
    subject = state_subject_id(content["approver"])
    occurred_at = iso_utc(float(snapshot.get("occurred_ts") or 0.0))
    aad = state_aad(ident, occurred_at, subject, content["state"])
    cek = alerts.new_cek() if cek is None else bytes(cek)
    nonce, sealed = alerts.seal_content(cek, _content_json(content), aad, nonce=nonce)
    wraps = []
    for key in active:
        wrapped = alerts.wrap_to_x25519(key["public_key"],
                                        alerts.WrapContext(keys["account_id"], key["gen"]),
                                        cek, ephemeral_private=ephemeral_private,
                                        nonce=wrap_nonce)
        wraps.append({"key_id": key["key_id"], "gen": key["gen"],
                      "wrap": alerts.b64e(wrapped)})
    return {"v": alerts.ENVELOPE_V, "alert_id": ident, "severity": "normal",
            "occurred_at": occurred_at, "kind": STATE_KIND, "subject_id": subject,
            "state": content["state"], "ciphertext": alerts.b64e(sealed),
            "nonce": alerts.b64e(nonce), "wraps": wraps}


def open_state(private: bytes, envelope, *, account_id: str, gen: int = 1,
               wrap_key_id: str | None = None) -> dict:
    """Ouvre et contrôle une enveloppe ``mandate-state`` côté owner/appareil
    (vecteurs de scellement/ouverture) : rend le clair validé (identité,
    AAD, état, familles). MandateRelayError sinon."""
    if not isinstance(envelope, dict) or set(envelope) != _STATE_ENVELOPE_KEYS:
        raise MandateRelayError("format", "sealed mandate state: fields %s expected"
                                % sorted(_STATE_ENVELOPE_KEYS))
    if envelope["v"] != alerts.ENVELOPE_V:
        raise MandateRelayError("format", "sealed mandate state: version %d expected"
                                % alerts.ENVELOPE_V)
    if envelope["kind"] != STATE_KIND:
        raise MandateRelayError("format", "sealed mandate state: kind %s expected"
                                % STATE_KIND)
    if envelope["severity"] != "normal":
        raise MandateRelayError("format", "sealed mandate state: severity normal expected")
    if envelope["state"] not in _STATE_STATES:
        raise MandateRelayError("format", "sealed mandate state: state %s expected"
                                % " or ".join(_STATE_STATES))
    if not isinstance(envelope["occurred_at"], str):
        raise MandateRelayError("format", "sealed mandate state: occurred_at expected")
    wraps = envelope["wraps"]
    if not isinstance(wraps, list):
        raise MandateRelayError("format", "sealed mandate state: wraps list expected")
    chosen = None
    for wrap in wraps:
        if not isinstance(wrap, dict):
            continue
        try:
            matches = int(wrap.get("gen")) == int(gen)
        except (TypeError, ValueError):
            matches = False
        if matches and (wrap_key_id is None or wrap.get("key_id") == wrap_key_id):
            chosen = wrap
            break
    if chosen is None:
        raise MandateRelayError("format", "sealed mandate state: no wrap for key "
                                "(gen %s%s)" % (gen, ", key_id %s" % wrap_key_id
                                                if wrap_key_id else ""))
    try:
        cek = alerts.unwrap_from_x25519(
            private, alerts.WrapContext(str(account_id), int(gen)),
            alerts.b64d(chosen["wrap"]))
        plain = alerts.open_content(
            cek, alerts.b64d(envelope["nonce"]), alerts.b64d(envelope["ciphertext"]),
            state_aad(envelope["alert_id"], envelope["occurred_at"],
                      envelope["subject_id"], envelope["state"]))
    except Exception as exc:  # noqa: BLE001 - InvalidTag, ValueError…
        raise MandateRelayError("format", "sealed mandate state undecryptable (%s)"
                                % type(exc).__name__) from None
    if len(plain) > MAX_PLAINTEXT:
        raise MandateRelayError("format", "sealed mandate state too large")
    try:
        content = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise MandateRelayError("format", "sealed mandate state: invalid JSON") from None
    if not isinstance(content, dict) or set(content) != _STATE_CONTENT_KEYS:
        raise MandateRelayError("format", "mandate state: fields %s expected"
                                % sorted(_STATE_CONTENT_KEYS))
    if content["kind"] != STATE_KIND:
        raise MandateRelayError("format", "mandate state: kind %s expected" % STATE_KIND)
    approver = content["approver"]
    if not isinstance(approver, str) or not _HUMAN_RE.fullmatch(approver):
        raise MandateRelayError("format", "mandate state: approver human:<id> expected")
    if content["state"] not in _STATE_STATES or content["state"] != envelope["state"]:
        raise MandateRelayError("format", "mandate state: state does not match the envelope")
    for name in ("families", "canon_families"):
        value = content[name]
        if (not isinstance(value, list) or len(set(value)) != len(value)
                or any(not isinstance(f, str) for f in value)):
            raise MandateRelayError("format", "mandate state: %s list of distinct "
                                    "families expected" % name)
    not_after = content["not_after"]
    if not_after is not None and (type(not_after) not in (int, float)):
        raise MandateRelayError("format", "mandate state: not_after epoch or null expected")
    if type(content["seq"]) is not int or content["seq"] < 0:
        raise MandateRelayError("format", "mandate state: seq >= 0 expected")
    if (state_subject_id(approver) != envelope["subject_id"]
            or state_alert_id(content) != envelope["alert_id"]):
        raise MandateRelayError("format", "mandate state: identity does not match its "
                                "content")
    return content
