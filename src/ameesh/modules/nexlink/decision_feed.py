# SPDX-License-Identifier: AGPL-3.0-only
"""Les décisions ameesh de l'owner publiées chiffrées vers Nexlink (#11665).

Lot A1 « voir » du cadrage #11664 (mesh-design, 2027-01-01) : l'application
Nexlink de l'owner liste ses décisions ameesh et en affiche le texte complet
sans que le hub Nexlink lise ce texte. Même cryptographie que les alertes du
mesh (:mod:`ameesh.modules.nexlink.alerts`, ``x25519-hkdf-sha256-aes-256-gcm``,
clés de ``GET /mesh/alerts/keys``), même transport signé HMAC ; la route est
propre aux décisions, pour ne pas toucher au DTO des alertes (#3537 refuse
tout champ inconnu).

**États publiés** (un par décision, son état courant) :

* ``pending`` — en attente, échéance non passée ;
* ``expired`` — en attente, échéance passée (« échue ») ;
* ``answered`` — répondue (signée ou non) ;
* ``superseded`` — retirée au profit d'une autre (``withdrawn.replaced_by``)
  ou répondue puis remplacée (``superseded_by``) ;
* ``withdrawn`` — retirée sans remplacement, ou close sans réponse.

**Enveloppe** (claire : c'est tout ce que le hub stocke et liste) ::

    POST /mesh/decisions
    {"v": 1, "type": "decision", "envelope_id": <uuid v5>,
     "state": "pending"|…, "occurred_at": "…Z",
     "ciphertext": <base64 ct||tag>, "nonce": <base64 12 o>,
     "wraps": [{"key_id": …, "gen": …, "wrap": …}]}

Ni numéro de décision, ni demandeur, ni lot, ni texte en clair. Sans clé
active : ``{"content_free": true}`` à la place du chiffré et des wraps.

**Idempotence** : ``envelope_id = UUIDv5(NAMESPACE_URL,
"ameesh:decision-feed:v1:<id>:<state>")`` ; c'est aussi
``X-Mesh-Idempotency-Key``. ``occurred_at`` se lit dans la décision (création,
échéance ou clôture), jamais à l'horloge : une réémission après panne produit
la même identité, le même AAD, et le hub la déduplique.

**Contenu chiffré** (JSON UTF-8, clés triées, séparateurs compacts) ::

    {"v": 1, "kind": "ameesh-decision-feed", "state": …, "due_ts": …,
     "replaced_by": <id>|null, "owner": …, "project": …, "lot_title": …,
     "recommend": …, "why": …, "urgent": …, "needs_signature": …,
     "view": {…}}

``view`` porte exactement ce que lit ``decisions.answer_document`` (id,
requester, lot, question, options, created_ts, supersedes,
supersedes_option, repair_plan {key, digest}, champs de somme) : l'appli
reconstruit le document signé par le même algorithme ; les vecteurs
``tests/fixtures/decision-answer-vectors.json`` en sont le contrat au bit
près. AAD du contenu : ``"1|decision|<envelope_id>|<occurred_at>|<state>"``.

Aucune signature ici (lots A2, A3).
"""
from __future__ import annotations

import json
import time
import uuid

from . import alerts

#: route du hub propre aux décisions (sous-lot Nexlink N1)
FEED_PATH = "/mesh/decisions"
ENVELOPE_TYPE = "decision"
FEED_KIND = "ameesh-decision-feed"
FEED_V = 1
STATES = ("pending", "expired", "answered", "superseded", "withdrawn")
#: une décision close n'est publiée que dans cette fenêtre (pas de
#: rattrapage de tout l'historique au premier passage)
CLOSED_WINDOW_S = 7 * 86400.0
#: envois au plus par canal et par passage (le reste au passage suivant)
MAX_PER_PASS = 20
_ID_NAMESPACE = "ameesh:decision-feed:v1:%d:%s"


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


def envelope_id(decision_id: int, state: str) -> str:
    if state not in STATES:
        raise ValueError("unknown decision feed state: %r" % (state,))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, _ID_NAMESPACE % (int(decision_id), state)))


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
    return {"v": FEED_V, "kind": FEED_KIND, "state": state,
            "due_ts": view.get("due_ts"), "replaced_by": replaced_by(view),
            "owner": view.get("owner"), "project": view.get("project"),
            "lot_title": view.get("lot_title"), "recommend": view.get("recommend"),
            "why": view.get("why"), "urgent": bool(view.get("urgent")),
            "needs_signature": bool(view.get("needs_signature")),
            "view": signing_view(view)}


def content_plaintext(view: dict, state: str) -> bytes:
    return json.dumps(content(view, state), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def content_aad(ident: str, occurred_at: str, state: str) -> bytes:
    return ("%d|%s|%s|%s|%s" % (FEED_V, ENVELOPE_TYPE, ident, occurred_at,
                                state)).encode("utf-8")


def envelope(view: dict, state: str, keys: dict, *, iso_utc) -> dict:
    """L'enveloppe claire d'un état de décision (chiffrée s'il y a une clé)."""
    ident = envelope_id(view["id"], state)
    occurred_at = iso_utc(occurred_ts(view, state))
    out = {"v": FEED_V, "type": ENVELOPE_TYPE, "envelope_id": ident,
           "state": state, "occurred_at": occurred_at}
    active = keys.get("keys") or []
    if not active:
        out["content_free"] = True
        return out
    cek = alerts.new_cek()
    nonce, sealed = alerts.seal_content(cek, content_plaintext(view, state),
                                        content_aad(ident, occurred_at, state))
    wraps = []
    for key in active:
        wrapped = alerts.wrap_to_x25519(key["public_key"],
                                        alerts.WrapContext(keys["account_id"], key["gen"]),
                                        cek)
        wraps.append({"key_id": key["key_id"], "gen": key["gen"],
                      "wrap": alerts.b64e(wrapped)})
    out.update({"ciphertext": alerts.b64e(sealed), "nonce": alerts.b64e(nonce),
                "wraps": wraps})
    return out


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
