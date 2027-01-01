# SPDX-License-Identifier: AGPL-3.0-only
"""#11666 (cadrage #11664, A2) : la clé d'appareil de décision de l'owner.

Le téléphone porte une clé P-256 à lui (façade `device-es256` du registre
`authenticators`), dédiée aux décisions : ni nouvelle clé owner, ni copie de
la clé du PC.

* Opération nommée : une entrée `device-es256` du canon porte
  `operations: [decision-sign]` (rangée dans la colonne `accord_operations`
  du registre, sans migration). Un authentificateur sans elle ne signe
  jamais une décision ; `decision-sign-key` (clé owner, provenance :
  `decisions.decision_operation`) n'est JAMAIS admise sur un appareil, elle
  reste à la seule clé owner du PC.
* Preuve d'enrôlement : l'entrée cite `enrollment_decision: <id>`, une
  décision ameesh répondue `enroll`, signée par l'owner lui-même avec sa clé
  owner ACTUELLE (`ameesh decide <id> enroll --key …` ; preuve revérifiée par
  `decisions.verify_proof`), dont la question porte exactement la ligne
  `decision-device/1 approver=… credential=… fingerprint=sha256:<hex>` de
  CETTE clé. Sans elle, `receipts._apply_authenticators` refuse l'entrée en
  dur (constat d'erreur au journal de synchronisation) : ni ajout ni
  modification, l'authentificateur reste tel qu'il était.
* Révocation : `ameesh decide device revoke <empreinte>` révoque aussitôt au
  registre (sans la clé d'appareil) ; une empreinte ainsi révoquée n'est
  jamais réenrôlée par la synchronisation, même si le canon la porte encore
  (retrait du canon à faire, rappelé par la commande). Une signature non
  encore consommée est refusée : la vérification relit la ligne ACTIVE.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys

from . import storage

MARKER = "decision-device/1"
OPERATION = "decision-sign"
OPERATION_KEY = "decision-sign-key"
#: les seules opérations qu'une clé d'appareil peut porter
DEVICE_OPERATIONS = frozenset({OPERATION})
FACADE = "device-es256"
OPTION_ENROLL = "enroll"
OPTION_REFUSE = "refuse"
#: motif de révocation écrit par `revoke` (et lui seul) : bloque le réenrôlement
REVOKED_REASON = "clé d'appareil de décision révoquée (decide device revoke)"

_LINE_RE = re.compile(
    r"^decision-device/1 approver=(?P<approver>human:[A-Za-z0-9][A-Za-z0-9._-]{0,63})"
    r" credential=(?P<credential>[A-Za-z0-9_:.=-]{1,1024})"
    r" fingerprint=sha256:(?P<fingerprint>[0-9a-f]{64})$")
_FINGERPRINT_RE = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$")


class DeviceError(ValueError):
    """Enrôlement, révocation ou signature d'appareil refusés (raison lisible)."""


def fingerprint(public_key) -> str:
    """L'empreinte SHA-256 (hex) de la clé publique telle que le registre la
    calcule (`key_fingerprint` : octets de la clé, SEC1 ou COSE_Key)."""
    from . import receipts
    try:
        raw = receipts._b64_lenient(public_key, "public_key")
        receipts.parse_public_key(FACADE, raw)
    except receipts.ReceiptError as exc:
        raise DeviceError("device key: %s" % exc) from exc
    return hashlib.sha256(raw).hexdigest()


def normalize_fingerprint(text) -> str:
    match = _FINGERPRINT_RE.fullmatch(str(text or "").strip().lower())
    if not match:
        raise DeviceError("fingerprint: 64 hex characters (sha256:…) expected, not %r"
                          % (text,))
    return match.group(1)


def declaration(approver: str, credential_id: str, fp: str) -> str:
    return "%s approver=%s credential=%s fingerprint=sha256:%s" % (
        MARKER, approver, credential_id, fp)


def question(approver: str, credential_id: str, fp: str) -> str:
    return ("Enrôler la clé d'appareil de décision (device-es256, opération "
            "decision-sign) de %s ? Vérifiez que l'empreinte affichée sur le téléphone "
            "est exactement sha256:%s.\n%s"
            % (approver, fp, declaration(approver, credential_id, fp)))


OPTIONS = ["%s=Enrôler cette clé d'appareil (empreinte vérifiée sur le téléphone)"
           % OPTION_ENROLL,
           "%s=Ne pas enrôler" % OPTION_REFUSE]


def parse_declaration(text) -> dict | None:
    """La ligne `decision-device/1` de la question ; None sans elle.
    DeviceError si elle est inexacte ou répétée (jamais une preuve)."""
    lines = [line.strip() for line in str(text or "").splitlines()
             if line.strip().startswith(MARKER)]
    if not lines:
        return None
    if len(lines) > 1:
        raise DeviceError("%s declared more than once" % MARKER)
    match = _LINE_RE.fullmatch(lines[0])
    if not match:
        raise DeviceError("%s line unreadable" % MARKER)
    return match.groupdict()


def normalize_operations(facade: str, value) -> list:
    """`operations` d'une entrée du canon : clé d'appareil seulement, sous-
    ensemble de DEVICE_OPERATIONS ; ValueError sinon (l'entrée est invalide)."""
    if value is None:
        return []
    if facade != FACADE:
        raise ValueError("operations: only for a device-es256 key")
    if (not isinstance(value, list) or len(set(map(str, value))) != len(value)
            or any(not isinstance(op, str) for op in value)):
        raise ValueError("operations: list of distinct operations expected")
    if OPERATION_KEY in value:
        raise ValueError("operations: decision-sign-key is never admitted on a device "
                         "key (owner key of the PC only)")
    unknown = sorted(set(value) - DEVICE_OPERATIONS)
    if unknown:
        raise ValueError("operations: %s not admitted on a device key (admitted: %s)"
                         % (", ".join(unknown), ", ".join(sorted(DEVICE_OPERATIONS))))
    return sorted(value)


def _revoked_before(db, approver: str, fp: str) -> bool:
    rows = storage.of(db).authenticators.registered(
        approver=approver, include_revoked=True)
    return any(row.get("facade") == FACADE and row.get("key_fingerprint") == fp
               and row.get("revoked_ts") is not None
               and row.get("revoked_reason") == REVOKED_REASON for row in rows)


def enrollment_refusal(db, *, approver: str, credential_id: str, fp: str,
                       decision_id) -> str | None:
    """None si la décision `decision_id` prouve l'enrôlement de CETTE clé
    (approbateur, credential, empreinte exacts) ; sinon la raison du refus."""
    from . import decisions
    if type(decision_id) is not int or decision_id <= 0:
        return "no enrollment_decision cited (signed decision %s expected)" % MARKER
    if _revoked_before(db, approver, fp):
        return ("fingerprint sha256:%s was revoked (decide device revoke): never "
                "re-enrolled, enroll a new device key" % fp)
    view = decisions.get(db, decision_id)
    if view is None:
        return "enrollment decision #%d not found" % decision_id
    try:
        rule = parse_declaration(view.get("question"))
    except DeviceError as exc:
        return "enrollment decision #%d: %s" % (decision_id, exc)
    if rule is None:
        return "decision #%d is not a %s enrollment" % (decision_id, MARKER)
    if (rule["approver"], rule["credential"], rule["fingerprint"]) != (
            approver, credential_id, fp):
        return ("enrollment decision #%d cites another key (%s %s sha256:%s), not "
                "%s %s sha256:%s" % (decision_id, rule["approver"], rule["credential"],
                                     rule["fingerprint"], approver, credential_id, fp))
    answer = view.get("answer") or {}
    if view.get("state") != "answered" or not view.get("needs_signature"):
        return "enrollment decision #%d is not a signed answered decision" % decision_id
    if answer.get("option") != OPTION_ENROLL:
        return "enrollment decision #%d was not answered %s" % (decision_id, OPTION_ENROLL)
    if answer.get("by") != approver:
        return "enrollment decision #%d answered by %s, not by %s" % (
            decision_id, answer.get("by"), approver)
    if ((answer.get("proof") or {}).get("signed_by") != decisions.SIGNED_BY_OWNER
            or (answer.get("signer") or {}).get("by") != decisions.SIGNED_BY_OWNER):
        return ("enrollment decision #%d not signed by the owner himself with the owner "
                "key (avatar or delegate refused)" % decision_id)
    try:
        decisions.require_current(db, view)
    except decisions.DecisionError as exc:
        return "enrollment decision #%d replaced: %s" % (decision_id, exc)
    valid, why = decisions.verify_proof(db, view)
    if not valid:
        return "enrollment decision #%d: owner signature invalid (%s)" % (decision_id, why)
    return None


def signer_refusal(row: dict | None, operation: str) -> str | None:
    """Porte d'une signature de décision par un appareil : None si la ligne
    ACTIVE `row` peut signer `operation`, sinon la raison."""
    if not row:
        return "device key not enrolled"
    if row.get("revoked_ts") is not None:
        return "device key revoked"
    if row.get("facade") != FACADE:
        return "not a device-es256 key"
    if operation == OPERATION_KEY:
        return ("decision-sign-key (owner key, provenance) is never signed from a "
                "device: owner key of the PC only")
    if operation != OPERATION:
        return "operation %s is not a decision signature" % operation
    if OPERATION not in (row.get("accord_operations") or ()):
        return "the canon names no decision-sign on this device key"
    return None


def check_signer(db, approver: str, credential_id: str, operation: str,
                 canon: str = "") -> dict:
    """La ligne active de la clé d'appareil qui signe une décision, relue à
    l'instant (une révocation refuse toute signature non consommée)."""
    from . import receipts
    row, _code, reason = receipts.active_authenticator(
        db, approver, FACADE, credential_id, canon)
    refusal = reason if row is None else signer_refusal(row, operation)
    if refusal:
        raise DeviceError("device decision signature refused: %s" % refusal)
    return row


def revoke(db, fp: str, *, by: str) -> list[dict]:
    """Révoque aussitôt, sous le verrou du registre, toute ligne active
    `device-es256` de cette empreinte ; rend les lignes révoquées."""
    from . import receipts
    fp = normalize_fingerprint(fp)
    done = []
    with db.transaction() as tx:
        receipts.lock_registry(tx)
        store = storage.of(tx).authenticators
        for row in store.registered(approver=None, include_revoked=False):
            if row.get("facade") != FACADE or row.get("key_fingerprint") != fp:
                continue
            if store.revoke(row["id"], reason=REVOKED_REASON, canon_ref=None):
                done.append({"id": int(row["id"]), "approver": row["approver"],
                             "credential_id": row["credential_id"],
                             "canon": row.get("canon") or "", "by": by})
    return done


# --------------------------------------------------------------------------
# commandes : ameesh decide device enroll|revoke
# --------------------------------------------------------------------------

USAGE = ("usage: ameesh decide device enroll --public-key B64 --credential-id ID "
         "[--human human:NAME] (--lot ID | --new-lot TITLE) [--json]\n"
         "        ameesh decide device revoke <sha256 fingerprint> [--json]")


def cmd_enroll(cfg, argv: list[str]) -> int:
    from . import db as db_mod, decisions, identity
    parser = argparse.ArgumentParser(prog="ameesh decide device enroll")
    parser.add_argument("--public-key", required=True,
                        help="device P-256 public key (base64url, SEC1 or COSE_Key)")
    parser.add_argument("--credential-id", required=True, help="device credential id")
    parser.add_argument("--human", default=None,
                        help="the key's human (human:NAME); default: the decision owner")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--lot", default=None)
    target.add_argument("--new-lot", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    fp = fingerprint(args.public_key)
    db = db_mod.open_db(cfg)
    try:
        binding = identity.resolve_binding(cfg, db)
        if not binding.ok:
            raise DeviceError("unbound requester (%s)" % (binding.reason or "no identity"))
        human = args.human or decisions.current_human()
        if not human.startswith("human:"):
            human = "human:" + human
        view = decisions.ask(
            cfg, db, requester=binding.name, question=question(human, args.credential_id, fp),
            options=OPTIONS, lot=args.lot, new_lot=args.new_lot, recommend=None,
            needs_signature=True, key_provenance=True)
    finally:
        db.close()
    entry = {"facade": FACADE, "credential_id": args.credential_id,
             "public_key": args.public_key, "operations": [OPERATION],
             "enrollment_decision": int(view["id"])}
    if args.json:
        print(json.dumps({"decision": view["id"], "fingerprint": "sha256:" + fp,
                          "canon_entry": entry}, ensure_ascii=False, indent=2))
        return 0
    print("decision #%d opened: the owner compares sha256:%s with the phone, then signs "
          "with the owner key: ameesh decide %d %s --key <owner key>"
          % (view["id"], fp, view["id"], OPTION_ENROLL))
    print("then add to the member's card (authenticators):\n%s"
          % json.dumps(entry, ensure_ascii=False))
    return 0


def cmd_revoke(cfg, argv: list[str]) -> int:
    from . import db as db_mod, decisions
    parser = argparse.ArgumentParser(prog="ameesh decide device revoke")
    parser.add_argument("fingerprint")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    db = db_mod.open_db(cfg)
    try:
        done = revoke(db, args.fingerprint, by=decisions.current_human())
    finally:
        db.close()
    if args.json:
        print(json.dumps(done, ensure_ascii=False, indent=2))
        return 0
    if not done:
        print("no active device key with this fingerprint (already revoked or unknown)")
        return 0
    for row in done:
        print("revoked #%d %s %s: no further decision signature is accepted"
              % (row["id"], row["approver"], row["credential_id"]))
    print("remove the entry from the member's card in the canon (it is never re-enrolled "
          "meanwhile)")
    return 0


def main(cfg, argv: list[str]) -> int:
    if not argv or argv[0] not in ("enroll", "revoke"):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        return (cmd_enroll if argv[0] == "enroll" else cmd_revoke)(cfg, argv[1:])
    except DeviceError as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 1
