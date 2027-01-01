# SPDX-License-Identifier: AGPL-3.0-only
"""Les réponses signées sur le téléphone, relevées chez Nexlink (#11667).

Lot A3 « signer » du cadrage #11664 (mesh-design, 2027-01-01). L'owner
choisit dans l'application Nexlink ; le téléphone signe avec sa clé
d'appareil (`device-es256`, opération `decision-sign`, enrôlée par #11666)
un reçu `ameesh-receipt/1` de nature `decision` ; l'application chiffre la
réponse pour la **clé de réponse d'ameesh** (X25519, pas la clé de l'owner) ;
le hub la garde sans pouvoir la lire ; ameesh la **relève** (aucune
connexion entrante), la vérifie (`decisions.answer(…, receipt=…)`), l'applique,
puis rend un code court. L'enveloppe `answered` (A1) part au passage suivant
du fil des décisions.

Nexlink ne peut ni forger (aucune clé d'appareil), ni modifier (l'empreinte
de la réponse est recalculée depuis la vue courante), ni rejouer (nonce
consommé par `decision:<id>`, décision déjà répondue, `exp` ≤ 15 min).

**Clé de réponse** : 32 octets X25519, fichier 0600 (`answer_key_file` du
canal), tiré une fois (`ameesh decide device answer-key init`, jamais
réécrit ; en production : go owner, nouveau secret §10). Son identifiant,
au bit près (même schéma que les identifiants de A1) ::

    KEY_NAMESPACE = uuid5(NAMESPACE_URL, "ameesh:decision-answer-key:v1")
    kid = uuid5(KEY_NAMESPACE, hex(sha256(answer_key 32 o)))

L'application lit `kid` dans le code d'enrôlement ; elle n'a pas à le
recalculer (vecteur : `tests/fixtures/decision-receipt-vectors.json`).

**Code d'enrôlement** (affiché en texte, et en QR si `qrencode` est là) ::

    {"v": 1, "approver": "human:…", "canon": "…", "answer_key": <b64 32 o>,
     "kid": <uuid>}

**Réponse scellée** (claire pour le hub ; c'est tout ce qu'il garde) ::

    {"v": 1, "answer_id": <uuid>, "subject_id": <subject_id A1>, "kid": <uuid>,
     "nonce": <b64 12 o>, "ciphertext": <b64 ct||tag>, "wrap": <b64>}

* CEK 32 o, AES-256-GCM, ``AAD = "1|<answer_id>|decision-answer|<subject_id>|<kid>"`` ;
* ``wrap = wrapToX25519(answer_key, {recipientAccountId: kid, recipientGen: 1,
  sujet meshAlert 5 / 255d5ab8-… / 1}, CEK)`` — la fonction Nexlink, inchangée ;
* clair : ``{"v": 1, "kind": "decision-answer", "decision_id": N, "text": …,
  "receipt": {…}}`` — le texte exact (clé d'option ou réponse libre).

**Transport** : ``GET /mesh/alerts/answers`` (même HMAC que ``POST
/mesh/alerts``) → ``{"answers": [scellées…]}`` ; puis ``POST
/mesh/alerts/answers/<answer_id>/result`` ``{"answer_id": <answer_id>,
"result": "applied"|"refused", "code": <code court>}``. ``answer_id`` répète
l'id du chemin (#11733) : le HMAC v1 couvre le corps, pas le chemin ; le hub
refuse un corps sans ``answer_id`` ou dont l'``answer_id`` diffère du chemin,
un résultat signé ne se rejoue donc pas sous une autre réponse.

**Codes** (liste fermée, note mesh-design du 01/01 11:22) : ``applied``,
``replay``, ``expired``, ``digest_mismatch``, ``superseded``, ``closed``,
``revoked_authenticator``, ``operation``, ``format``. Pli illisible, kid
étranger ou chiffré altéré : ``format`` ; ``subject_id`` ou reçu sur une autre
décision : ``digest_mismatch``.

**Idempotence** (même note, point b) : ``answer_id`` est lié pour toujours,
pour tout le mesh, à l'empreinte du pli et à son résultat dans
``decision_device_answers`` (migration 0675, jamais purgée) ; une réponse
appliquée y est inscrite dans la transaction de la clôture (et ``answer_id``
entre dans sa preuve), un refus seul. Même ``answer_id``, même pli : le
résultat gardé, rien n'est réappliqué. Même ``answer_id``, autre pli (autre
décision, autre approbateur), ou même nonce sous un autre ``answer_id`` :
``replay``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid

from . import alerts, decision_feed

ANSWER_V = 1
KIND = "decision-answer"
KEY_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "ameesh:decision-answer-key:v1")
KEY_GEN = 1
#: réponses traitées au plus par passage (le reste au suivant)
MAX_PER_PASS = 20
#: plafond du texte clair d'une réponse (reçu + texte), en octets
MAX_PLAINTEXT = 64 * 1024
APPLIED = "applied"
REFUSED = "refused"
#: codes rendus au hub (liste fermée confirmée par mesh-design)
CODES = ("applied", "replay", "expired", "digest_mismatch", "superseded", "closed",
         "revoked_authenticator", "operation", "format")
#: codes internes (reçus, décisions) → code du contrat ; le reste → format
_CODE_MAP = {
    "iat_future": "expired", "overdue": "expired",
    "decision_mismatch": "digest_mismatch",
    "unknown_authenticator": "revoked_authenticator",
    "foreign_authenticator": "revoked_authenticator",
    "unknown_approver": "revoked_authenticator", "canon_ref": "revoked_authenticator",
    "facade_refused": "operation",
}
_ENVELOPE_KEYS = frozenset({"v", "answer_id", "subject_id", "kid", "nonce",
                            "ciphertext", "wrap"})
_PLAIN_KEYS = frozenset({"v", "kind", "decision_id", "text", "receipt"})
_CODE_RE = re.compile(r"^[a-z_]{1,40}$")


class AnswerError(ValueError):
    """Réponse scellée illisible ou refusée ; `code` est le code court."""

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


# --------------------------------------------------------------------------
# clé de réponse d'ameesh
# --------------------------------------------------------------------------

def public_of(private: bytes) -> bytes:
    alerts._crypto()
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return X25519PrivateKey.from_private_bytes(bytes(private)).public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw)


def key_id(public: bytes) -> str:
    return str(uuid.uuid5(KEY_NAMESPACE, hashlib.sha256(bytes(public)).hexdigest()))


def init_key(path: str) -> bytes:
    """Tire la clé de réponse dans `path` (0600, créé exclusivement) ; ne
    réécrit JAMAIS une clé existante (FileExistsError). Rend la clé publique."""
    alerts._crypto()
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (Encoding, NoEncryption,
                                                              PrivateFormat)
    private = X25519PrivateKey.generate().private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(alerts.b64e(private) + "\n")
    return public_of(private)


def load_key(path: str) -> bytes:
    """La clé privée de réponse ; refuse un fichier lisible par d'autres."""
    mode = os.stat(path).st_mode
    if mode & 0o077:
        raise AnswerError("key", "answer key %s: mode %o, 0600 expected" % (path, mode & 0o777))
    with open(path, encoding="ascii") as handle:
        raw = alerts.b64d(handle.read().strip())
    if len(raw) != 32:
        raise AnswerError("key", "answer key %s: 32 bytes expected" % path)
    return raw


def enrollment_code(approver: str, canon: str, public: bytes) -> dict:
    return {"v": ANSWER_V, "approver": approver, "canon": canon or "",
            "answer_key": alerts.b64e(public), "kid": key_id(public)}


def qr(text: str) -> str | None:
    """Le QR du code en caractères (`qrencode`), ou None s'il manque."""
    tool = shutil.which("qrencode")
    if not tool:
        return None
    proc = subprocess.run([tool, "-t", "UTF8", "-o", "-"], input=text, text=True,
                          capture_output=True, timeout=10)
    return proc.stdout if proc.returncode == 0 else None


# --------------------------------------------------------------------------
# réponse scellée
# --------------------------------------------------------------------------

def _context(kid: str) -> alerts.WrapContext:
    return alerts.WrapContext(kid, KEY_GEN)


def answer_aad(answer_id: str, subject_id: str, kid: str) -> bytes:
    return ("%d|%s|%s|%s|%s" % (ANSWER_V, answer_id, KIND, subject_id, kid)).encode("utf-8")


def seal(public: bytes, *, answer_id: str, decision_id: int, text: str, receipt: dict,
         cek: bytes | None = None, nonce: bytes | None = None,
         ephemeral_private: bytes | None = None, wrap_nonce: bytes | None = None) -> dict:
    """Ce que fait l'application (tests et vecteurs ; ameesh ne scelle pas)."""
    kid = key_id(public)
    subject = decision_feed.subject_id(decision_id)
    plain = json.dumps({"v": ANSWER_V, "kind": KIND, "decision_id": int(decision_id),
                        "text": text, "receipt": receipt}, ensure_ascii=False,
                       sort_keys=True, separators=(",", ":")).encode("utf-8")
    cek = alerts.new_cek() if cek is None else bytes(cek)
    nonce, sealed = alerts.seal_content(cek, plain, answer_aad(answer_id, subject, kid),
                                        nonce=nonce)
    wrapped = alerts.wrap_to_x25519(public, _context(kid), cek,
                                    ephemeral_private=ephemeral_private, nonce=wrap_nonce)
    return {"v": ANSWER_V, "answer_id": answer_id, "subject_id": subject, "kid": kid,
            "nonce": alerts.b64e(nonce), "ciphertext": alerts.b64e(sealed),
            "wrap": alerts.b64e(wrapped)}


def open_answer(private: bytes, envelope) -> dict:
    """Déchiffre et contrôle la forme d'une réponse scellée ; rend le clair
    `{decision_id, text, receipt}`. AnswerError sinon (rien n'est appliqué)."""
    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_KEYS:
        raise AnswerError("format", "sealed answer: fields %s expected"
                          % sorted(_ENVELOPE_KEYS))
    if envelope["v"] != ANSWER_V:
        raise AnswerError("format", "sealed answer: version %d expected" % ANSWER_V)
    public = public_of(private)
    kid = key_id(public)
    if envelope["kid"] != kid:
        raise AnswerError("format", "sealed answer for key %s, not ameesh's answer key %s"
                          % (envelope["kid"], kid))
    try:
        answer_id = str(uuid.UUID(str(envelope["answer_id"])))
        subject = str(uuid.UUID(str(envelope["subject_id"])))
        cek = alerts.unwrap_from_x25519(private, _context(kid),
                                        alerts.b64d(envelope["wrap"]))
        plain = alerts.open_content(cek, alerts.b64d(envelope["nonce"]),
                                    alerts.b64d(envelope["ciphertext"]),
                                    answer_aad(answer_id, subject, kid))
    except Exception as exc:  # noqa: BLE001 - InvalidTag, ValueError…
        raise AnswerError("format", "sealed answer undecryptable (%s)"
                          % type(exc).__name__) from None
    if len(plain) > MAX_PLAINTEXT:
        raise AnswerError("format", "sealed answer too large")
    try:
        data = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise AnswerError("format", "sealed answer: invalid JSON") from None
    if not isinstance(data, dict) or set(data) != _PLAIN_KEYS:
        raise AnswerError("format", "answer: fields %s expected" % sorted(_PLAIN_KEYS))
    if data["v"] != ANSWER_V or data["kind"] != KIND:
        raise AnswerError("format", "answer: %s v%d expected" % (KIND, ANSWER_V))
    decision_id = data["decision_id"]
    if type(decision_id) is not int or decision_id <= 0:
        raise AnswerError("format", "answer: decision_id expected")
    if decision_feed.subject_id(decision_id) != subject:
        raise AnswerError("digest_mismatch", "answer for decision #%d under another "
                          "subject" % decision_id)
    if not isinstance(data["text"], str) or not isinstance(data["receipt"], dict):
        raise AnswerError("format", "answer: text and receipt expected")
    request = data["receipt"].get("request")
    if not isinstance(request, dict) or request.get("decision_id") != decision_id:
        raise AnswerError("digest_mismatch", "the receipt signs another decision")
    return {"answer_id": answer_id, "decision_id": decision_id, "text": data["text"],
            "receipt": data["receipt"]}


def code_of(code) -> str:
    """Le code court du contrat pour un code interne (jamais hors liste)."""
    code = _CODE_MAP.get(code, code)
    return code if code in CODES else "format"


def fingerprint(envelope: dict) -> str:
    """L'empreinte du pli tel que relevé (lie answer_id à son contenu)."""
    return hashlib.sha256(json.dumps(envelope, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _kept_proof(view: dict | None) -> dict:
    answer = (view or {}).get("answer") or {}
    proof = answer.get("proof") or {}
    return proof if proof.get("signed_by") == "device" else {}


def _outcome(answer_id, decision, code, reason="") -> dict:
    code = code_of(code)
    return {"answer_id": answer_id, "decision": decision,
            "result": APPLIED if code == APPLIED else REFUSED, "code": code,
            "reason": reason}


def _stored(row: dict, answer_id: str, ident: int, mark: str) -> dict:
    """Le résultat d'un answer_id déjà inscrit : le même pour le même pli,
    `replay` pour tout autre."""
    if row["fingerprint"] != mark:
        return _outcome(answer_id, ident, "replay",
                        "answer %s already used for another sealed answer" % answer_id)
    return dict(_outcome(answer_id, int(row["decision_id"]), row["code"]),
                reason="already processed")


def _decide(cfg, db, opened: dict, approver: str, mark: str, *, now) -> dict:
    """Vérifie et applique un pli ouvert dont l'answer_id n'est pas inscrit."""
    from ... import decisions
    ident, receipt, answer_id = (opened["decision_id"], opened["receipt"],
                                 opened["answer_id"])
    kept = _kept_proof(decisions.get(db, ident, now))
    kept_request = (kept.get("receipt") or {}).get("request") or {}
    if kept_request.get("nonce") and kept_request.get("nonce") == (
            receipt.get("request") or {}).get("nonce"):
        return _outcome(answer_id, ident, "replay",
                        "receipt already applied under answer %s" % kept.get("answer_id"))
    try:
        decisions.answer(cfg, db, ident, opened["text"], human=approver, channel="signed",
                         now=now, receipt=receipt,
                         ledger={"answer_id": answer_id, "fingerprint": mark})
    except decisions.DeviceAnswerRefused as exc:
        return _outcome(answer_id, ident, exc.code, str(exc))
    except decisions.DecisionError as exc:
        return _outcome(answer_id, ident, "format", str(exc))
    return _outcome(answer_id, ident, APPLIED)


def apply(cfg, db, private: bytes, envelope, *, now: float | None = None) -> dict:
    """Ouvre, vérifie et applique UNE réponse scellée. Rend
    `{answer_id, result, code, decision, reason}` avec un code du contrat.
    Une erreur de base remonte, rien n'est inscrit : le pli sera relevé de
    nouveau."""
    from ... import storage
    answer_id = envelope.get("answer_id") if isinstance(envelope, dict) else None
    try:
        opened = open_answer(private, envelope)
    except AnswerError as exc:
        return _outcome(answer_id, None, exc.code, str(exc))
    answer_id, ident = opened["answer_id"], opened["decision_id"]
    approver = (opened["receipt"].get("request") or {}).get("approver")
    if not isinstance(approver, str) or not approver.startswith("human:"):
        return _outcome(answer_id, ident, "format", "receipt without approver")
    store = storage.of(db).decisions
    mark = fingerprint(envelope)
    row = store.device_answer(answer_id)
    if row is not None:
        return _stored(row, answer_id, ident, mark)
    outcome = _decide(cfg, db, opened, approver, mark, now=now)
    if outcome["result"] == APPLIED:
        return outcome      # inscrit dans la transaction de la clôture
    if not store.record_device_answer(answer_id, fingerprint=mark, decision_id=ident,
                                      approver=approver, result=REFUSED,
                                      code=outcome["code"], reason=outcome["reason"]):
        # inscrit entre-temps (autre passe, ou la réponse appliquée qui a
        # gagné) : c'est ce résultat qui vaut
        row = store.device_answer(answer_id)
        if row is not None:
            return _stored(row, answer_id, ident, mark)
    return outcome


def result_body(outcome: dict) -> dict:
    """Le corps signé de ``POST /mesh/alerts/answers/<answer_id>/result`` :
    ``answer_id`` (celui du chemin) est dans le corps, seul couvert par le
    HMAC v1 (#11733)."""
    return {"answer_id": outcome["answer_id"], "result": outcome["result"],
            "code": code_of(outcome.get("code"))}


# --------------------------------------------------------------------------
# commande : ameesh decide device answer-key init|show
# --------------------------------------------------------------------------

def cmd_answer_key(argv: list[str]) -> int:
    """#11667 : la clé X25519 de réponse d'ameesh (les réponses signées sur le
    téléphone lui sont chiffrées) et le code d'enrôlement que l'application
    lit. `init` tire la clé (0600, jamais réécrite : nouveau secret, go owner
    en production) ; `show` réaffiche le code."""
    parser = argparse.ArgumentParser(prog="ameesh decide device answer-key")
    parser.add_argument("action", choices=("init", "show"))
    parser.add_argument("--key-file", required=True,
                        help="the answer key file (the nexlink channel's answer_key_file)")
    parser.add_argument("--human", required=True, help="the owner (human:NAME)")
    parser.add_argument("--canon", default="", help="canon of the device key ('' = default)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    human = args.human if args.human.startswith("human:") else "human:" + args.human
    path = os.path.expanduser(args.key_file)
    try:
        if args.action == "init":
            public = init_key(path)
        else:
            public = public_of(load_key(path))
    except FileExistsError:
        raise AnswerError("key", "%s already exists: an answer key is never "
                          "overwritten (answer-key show)" % path) from None
    except (OSError, ValueError) as exc:
        raise AnswerError("key", "answer key: %s" % exc) from exc
    code = enrollment_code(human, args.canon, public)
    text = json.dumps(code, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if args.json:
        print(json.dumps(code, ensure_ascii=False, indent=2))
        return 0
    if args.action == "init":
        print("answer key created in %s (0600): set answer_key_file and answers: true on "
              "the nexlink channel" % path)
    print("enrollment code (read by the Nexlink app):\n%s" % text)
    picture = qr(text)
    if picture:
        print(picture)
    return 0
