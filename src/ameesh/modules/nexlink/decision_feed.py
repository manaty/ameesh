# SPDX-License-Identifier: AGPL-3.0-only
"""Les décisions ameesh de l'owner publiées chiffrées vers Nexlink (#11665).

Lot A1 « voir » du cadrage #11664 (mesh-design, 2027-01-01) : l'application
Nexlink de l'owner liste ses décisions ameesh et en affiche le texte complet
sans que le hub Nexlink lise ce texte. Contrat figé avec le hub N1 (#11668,
manaty/nexlink ``agent/mesh-decisions-see`` 3c29cda9305a) : une décision est
une enveloppe du canal mesh-alerts, même route, même signature HMAC, même
cryptographie que les alertes (:mod:`ameesh.modules.nexlink.alerts`).

**États publiés** (un par décision, son état courant) :

* ``pending`` — en attente, échéance non passée ;
* ``expired`` — en attente, échéance passée (« échue ») ;
* ``answered`` — répondue (signée ou non) ;
* ``superseded`` — retirée au profit d'une autre (``withdrawn.replaced_by``)
  ou répondue puis remplacée (``superseded_by``) ;
* ``withdrawn`` — retirée sans remplacement, ou close sans réponse.

**Enveloppe** (claire : c'est tout ce que le hub stocke et liste) ::

    POST /mesh/alerts
    {"v": 1, "alert_id": <uuid v5>, "severity": "urgent"|"normal",
     "occurred_at": "…Z", "kind": "decision", "subject_id": <uuid v5>,
     "state": "pending"|…, "ciphertext": <base64 ct||tag>,
     "nonce": <base64 12 o>, "wraps": [{"key_id": …, "gen": …, "wrap": …}]}

``subject_id = UUIDv5(NAMESPACE, "decision:<id>")`` relie les états d'une
même vie de décision ; ``alert_id = UUIDv5(NAMESPACE, "decision:<id>:<state>")`` est
la clé d'idempotence (``X-Mesh-Idempotency-Key``). ``NAMESPACE =
UUIDv5(NAMESPACE_URL, "ameesh:decision-feed:v1")``. Après n réouvertures,
``:r<n>`` est inséré après l’identifiant pour chaque vie n ≥ 1. Le numéro se retrouve par
force brute depuis ``subject_id`` : accepté (mesh-design, 2027-01-01), ce
n'est pas du contenu ; texte, options et demandeur restent chiffrés.

**Jamais sans clé** : le hub garde la première enveloppe acceptée par
``alert_id`` ; une enveloppe ``content_free`` empêcherait pour toujours la
version chiffrée du même état. Sans clé active, rien n'est envoyé ni marqué :
la décision attend une clé (relecture #11665, mty-amh-impl-11).

``occurred_at`` se lit dans la décision (création, échéance ou clôture),
jamais à l'horloge : une réémission après panne produit la même identité, le
même AAD, et le hub la déduplique.

**Contenu chiffré** (JSON UTF-8, clés triées, séparateurs compacts) ::

    {"kind": "decision", "subject_id": …, "state": …, "due_ts": …,
     "replaced_by": <id>|null, "owner": …, "project": …, "lot_title": …,
     "recommend": …, "why": …, "urgent": …, "needs_signature": …,
     "view": {…}}

``view`` porte exactement ce que lit ``decisions.answer_document`` (id,
requester, lot, question, options, created_ts, supersedes,
supersedes_option, repair_plan {key, digest}, champs de somme) : l'appli
reconstruit le document signé par le même algorithme ; les vecteurs
``tests/fixtures/decision-answer-vectors.json`` en sont le contrat au bit
près. Chiffré de plus de 128 Kio en base64 (le hub répond 413) : jamais
coupé, le contenu devient ``{"kind", "subject_id", "state", "too_large":
true, "id", "requester", "lot", "due_ts"}`` sans ``view``.

AAD du contenu : ``alerts.decision_content_aad`` =
``"1|<alert_id>|<occurred_at>|decision|<subject_id>|<state>"``.

Aucune signature ici (lots A2, A3).
"""
from __future__ import annotations

import json
import time
import uuid

from . import alerts

KIND = "decision"
FEED_V = alerts.ENVELOPE_V
STATES = ("pending", "expired", "answered", "superseded", "withdrawn")
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "ameesh:decision-feed:v1")
#: plafond du chiffré en base64 (hub : `MAX_CIPHERTEXT`, 413 au-delà)
MAX_CIPHERTEXT_B64 = 128 * 1024
#: une décision close n'est publiée que dans cette fenêtre (pas de
#: rattrapage de tout l'historique au premier passage)
CLOSED_WINDOW_S = 7 * 86400.0
#: envois au plus par canal et par passage (le reste au passage suivant)
MAX_PER_PASS = 20


def feed_state(view: dict, now: float | None = None) -> str | None:
    """L'état publié d'une vue de décision, ou ``None`` (non publiée)."""
    now = time.time() if now is None else float(now)
    state = view.get("state")
    if state == "pending":
        due = view.get("due_ts")
        return "expired" if due is not None and now >= float(due) else "pending"
    if state == "answered":
        return "superseded" if view.get("superseded_by") is not None else "answered"
    if state == "withdrawn":
        withdrawn = view.get("withdrawn") or {}
        return "superseded" if isinstance(withdrawn, dict) and \
            withdrawn.get("replaced_by") is not None else "withdrawn"
    if state == "closed":
        return "withdrawn"
    return None


def replaced_by(view: dict) -> int | None:
    withdrawn = view.get("withdrawn")
    if isinstance(withdrawn, dict) and withdrawn.get("replaced_by") is not None:
        return int(withdrawn["replaced_by"])
    if view.get("superseded_by") is not None:
        return int(view["superseded_by"])
    return None


def _identity(decision_id: int, life: int = 0) -> str:
    life = int(life)
    if life < 0:
        raise ValueError("negative decision life")
    base = "decision:%d" % int(decision_id)
    return base if life == 0 else "%s:r%d" % (base, life)


def subject_id(decision_id: int, life: int = 0) -> str:
    return str(uuid.uuid5(NAMESPACE, _identity(decision_id, life)))


def alert_id(decision_id: int, state: str, life: int = 0) -> str:
    if state not in STATES:
        raise ValueError("unknown decision feed state: %r" % (state,))
    return str(uuid.uuid5(NAMESPACE, "%s:%s" % (_identity(decision_id, life), state)))


def occurred_ts(view: dict, state: str) -> float:
    """L'instant de l'état, lu dans la décision (stable d'une passe à l'autre)."""
    if state == "pending":
        return float(view.get("created_ts") or 0.0)
    if state == "expired":
        return float(view.get("due_ts") or view.get("created_ts") or 0.0)
    return float(view.get("closed_ts") or view.get("created_ts") or 0.0)


def signing_view(view: dict) -> dict:
    """Le sous-ensemble de la vue que lit ``decisions.answer_document``."""
    from ... import decisions
    out = {"id": int(view["id"]), "requester": view.get("requester"),
           "lot": view.get("lot"), "question": view.get("question") or "",
           "options": [dict(o) for o in view.get("options") or []],
           "created_ts": view.get("created_ts")}
    if view.get("supersedes") is not None:
        out["supersedes"] = view["supersedes"]
        out["supersedes_option"] = view.get("supersedes_option")
    plan = view.get("repair_plan")
    if isinstance(plan, dict) and plan.get("key") and plan.get("digest"):
        out["repair_plan"] = {"key": plan["key"], "digest": plan["digest"]}
    for key, value in view.items():
        if isinstance(key, str) and key.lower() in decisions.SIGNED_CHECKSUM_FIELDS:
            out[key] = value
    return out


def content(view: dict, state: str) -> dict:
    return {"kind": KIND, "subject_id": subject_id(view["id"], view.get("proof_reopen_count", 0)), "state": state,
            "due_ts": view.get("due_ts"), "replaced_by": replaced_by(view),
            "owner": view.get("owner"), "project": view.get("project"),
            "lot_title": view.get("lot_title"), "recommend": view.get("recommend"),
            "why": view.get("why"), "urgent": bool(view.get("urgent")),
            "needs_signature": bool(view.get("needs_signature")),
            "view": signing_view(view)}


def too_large_content(view: dict, state: str) -> dict:
    return {"kind": KIND, "subject_id": subject_id(view["id"], view.get("proof_reopen_count", 0)), "state": state,
            "too_large": True, "id": int(view["id"]),
            "requester": view.get("requester"), "lot": view.get("lot"),
            "due_ts": view.get("due_ts")}


def _json(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def envelope(view: dict, state: str, keys: dict, *, iso_utc,
             cek: bytes | None = None, nonce: bytes | None = None,
             ephemeral_private: bytes | None = None,
             wrap_nonce: bytes | None = None) -> dict | None:
    """L'enveloppe claire d'un état de décision, chiffrée ; ``None`` sans clé
    active (jamais de ``content_free`` pour une décision). ``cek``, ``nonce``,
    ``ephemeral_private`` et ``wrap_nonce`` ne servent qu'aux vecteurs."""
    active = keys.get("keys") or []
    if not active:
        return None
    ident = alert_id(view["id"], state, view.get("proof_reopen_count", 0))
    subject = subject_id(view["id"], view.get("proof_reopen_count", 0))
    occurred_at = iso_utc(occurred_ts(view, state))
    aad = alerts.decision_content_aad(ident, occurred_at, subject, state)
    cek = alerts.new_cek() if cek is None else bytes(cek)
    nonce, sealed = alerts.seal_content(cek, _json(content(view, state)), aad,
                                        nonce=nonce)
    if len(alerts.b64e(sealed)) > MAX_CIPHERTEXT_B64:
        nonce, sealed = alerts.seal_content(cek, _json(too_large_content(view, state)),
                                            aad, nonce=nonce)
    wraps = []
    for key in active:
        wrapped = alerts.wrap_to_x25519(key["public_key"],
                                        alerts.WrapContext(keys["account_id"], key["gen"]),
                                        cek, ephemeral_private=ephemeral_private,
                                        nonce=wrap_nonce)
        wraps.append({"key_id": key["key_id"], "gen": key["gen"],
                      "wrap": alerts.b64e(wrapped)})
    return {"v": FEED_V, "alert_id": ident,
            "severity": "urgent" if view.get("urgent") else "normal",
            "occurred_at": occurred_at, "kind": KIND, "subject_id": subject,
            "state": state, "ciphertext": alerts.b64e(sealed),
            "nonce": alerts.b64e(nonce), "wraps": wraps}


def events(views, now: float | None = None) -> list[tuple[dict, str]]:
    """``(vue, état)`` à publier : les décisions en attente, et les closes
    depuis moins de ``CLOSED_WINDOW_S``. Une par décision, son état courant."""
    now = time.time() if now is None else float(now)
    out, seen = [], set()
    for view in views:
        ident = int(view["id"])
        if ident in seen:
            continue
        state = feed_state(view, now)
        if state is None:
            continue
        if state not in ("pending", "expired"):
            if now - occurred_ts(view, state) > CLOSED_WINDOW_S:
                continue
        seen.add(ident)
        out.append((view, state))
    return out
