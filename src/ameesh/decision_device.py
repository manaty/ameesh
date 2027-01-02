# SPDX-License-Identifier: AGPL-3.0-only
"""#11666 (cadrage #11664, A2) : la clé d'appareil de décision de l'owner.

Le téléphone porte une clé P-256 à lui (façade `device-es256` du registre
`authenticators`), dédiée aux décisions : ni nouvelle clé owner, ni copie de
la clé du PC.

* Opérations nommées : une entrée `device-es256` du canon porte
  `operations: [decision-sign]` ou `[decision-sign, mandate-set]` (rangée
  dans la colonne `accord_operations` du registre, sans migration). Un
  authentificateur sans l'opération ne signe jamais l'objet correspondant ;
  `decision-sign-key` (clé owner, provenance :
  `decisions.decision_operation`) n'est JAMAIS admise sur un appareil, elle
  reste à la seule clé owner du PC. `ameesh decide device enroll` enrôle par
  défaut `decision-sign` et accepte `--operations decision-sign,mandate-set`
  pour la même clé (#11865 : ajouter `mandate-set` à une clé déjà enrôlée
  sous #11666 passe par la même commande, avec une nouvelle preuve).
* Preuve d'enrôlement : l'entrée cite `enrollment_decision: <id>`, une
  décision ameesh répondue `enroll`, signée par l'owner lui-même avec sa clé
  owner ACTUELLE (`ameesh decide <id> enroll --key …` ; preuve revérifiée par
  `decisions.verify_proof`), dont la question porte exactement la ligne
  `decision-device/1 approver=… credential=… fingerprint=sha256:<hex>
  operations=<op>[,<op>…]` de CETTE clé et de ces opérations. Une ligne
  d'avant #11865 (sans `operations=`) ne prouve que `decision-sign`. Sans
  elle, `receipts._apply_authenticators` refuse l'entrée en dur (constat
  d'erreur au journal de synchronisation) : ni ajout ni modification,
  l'authentificateur reste tel qu'il était.
* Révocation : `ameesh decide device revoke <empreinte>` révoque aussitôt au
  registre (sans la clé d'appareil), puis ouvre la PR du canon qui retire
  l'entrée de la fiche Member (`device-revoke/<empreinte>-<credential>`, fusion par le
  circuit du canon). Une empreinte ainsi révoquée n'est jamais réenrôlée par
  la synchronisation, même tant que le canon la porte encore. Une signature non
  encore consommée est refusée : la vérification relit la ligne ACTIVE.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

from . import storage

MARKER = "decision-device/1"
OPERATION = "decision-sign"
OPERATION_KEY = "decision-sign-key"
#: #11711 (A1 de #11706) : régler le mandat de l'avatar délégué (reçu
#: `mandate`) ; enrôlement prouvé exigé comme pour decision-sign
OPERATION_MANDATE = "mandate-set"
#: les seules opérations qu'une clé d'appareil peut porter
DEVICE_OPERATIONS = frozenset({OPERATION, OPERATION_MANDATE})
FACADE = "device-es256"
OPTION_ENROLL = "enroll"
OPTION_REFUSE = "refuse"
#: motif de révocation écrit par `revoke` (et lui seul) : bloque le réenrôlement
REVOKED_REASON = "clé d'appareil de décision révoquée (decide device revoke)"

_LINE_RE = re.compile(
    r"^decision-device/1 approver=(?P<approver>human:[A-Za-z0-9][A-Za-z0-9._-]{0,63})"
    r" credential=(?P<credential>[A-Za-z0-9_:.=-]{1,1024})"
    r" fingerprint=sha256:(?P<fingerprint>[0-9a-f]{64})"
    r"(?: operations=(?P<operations>[a-z][a-z0-9-]*(?:,[a-z][a-z0-9-]*)*))?$")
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


def _operation_list(operations) -> list:
    """Les opérations d'enrôlement, normalisées (défaut : decision-sign)."""
    if operations is None:
        operations = [OPERATION]
    if isinstance(operations, str):
        operations = [part.strip() for part in operations.split(",") if part.strip()]
    try:
        ops = normalize_operations(FACADE, list(operations))
    except (TypeError, ValueError) as exc:
        raise DeviceError("operations: %s" % exc) from None
    if not ops:
        raise DeviceError("operations: at least one operation expected")
    return ops


def declaration(approver: str, credential_id: str, fp: str,
                operations=None) -> str:
    ops = _operation_list(operations)
    return "%s approver=%s credential=%s fingerprint=sha256:%s operations=%s" % (
        MARKER, approver, credential_id, fp, ",".join(ops))


def question(approver: str, credential_id: str, fp: str,
             operations=None) -> str:
    ops = _operation_list(operations)
    label = "opération" if len(ops) == 1 else "opérations"
    return ("Enrôler la clé d'appareil (device-es256, %s %s) de %s ? Vérifiez que "
            "l'empreinte affichée sur le téléphone est exactement sha256:%s.\n%s"
            % (label, ", ".join(ops), approver, fp,
               declaration(approver, credential_id, fp, ops)))


OPTIONS = ["%s=Enrôler cette clé d'appareil (empreinte vérifiée sur le téléphone)"
           % OPTION_ENROLL,
           "%s=Ne pas enrôler" % OPTION_REFUSE]


def parse_declaration(text) -> dict | None:
    """La ligne `decision-device/1` de la question ; None sans elle.
    DeviceError si elle est inexacte ou répétée (jamais une preuve). Une
    ligne sans `operations=` (avant #11865) prouve `decision-sign` seulement ;
    les opérations nommées sont rendues triées dans `operations`."""
    lines = [line.strip() for line in str(text or "").splitlines()
             if line.strip().startswith(MARKER)]
    if not lines:
        return None
    if len(lines) > 1:
        raise DeviceError("%s declared more than once" % MARKER)
    match = _LINE_RE.fullmatch(lines[0])
    if not match:
        raise DeviceError("%s line unreadable" % MARKER)
    rule = match.groupdict()
    raw = rule.pop("operations")
    if raw is None:
        rule["operations"] = [OPERATION]
    else:
        try:
            rule["operations"] = normalize_operations(FACADE, raw.split(","))
        except ValueError as exc:
            raise DeviceError("%s operations: %s" % (MARKER, exc)) from None
    return rule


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


def revoked_refusal(db, *, approver: str, fp: str) -> str | None:
    """Raison du refus si cette empreinte `device-es256` a été révoquée, sinon
    None. Indépendant des opérations déclarées par l'entrée du canon : une
    clé révoquée n'est jamais réenrôlée, même si la fiche ne porte plus
    `operations` (champ retiré ou version antérieure)."""
    if _revoked_before(db, approver, fp):
        return ("fingerprint sha256:%s was revoked (decide device revoke): never "
                "re-enrolled, enroll a new device key" % fp)
    return None


def enrollment_refusal(db, *, approver: str, credential_id: str, fp: str,
                       decision_id, operations=()) -> str | None:
    """None si la décision `decision_id` prouve l'enrôlement de CETTE clé
    (approbateur, credential, empreinte exacts) pour les `operations`
    demandées (celles de l'entrée du canon ; absentes = aucune vérification) ;
    sinon la raison du refus."""
    from . import decisions
    if type(decision_id) is not int or decision_id <= 0:
        return "no enrollment_decision cited (signed decision %s expected)" % MARKER
    refusal = revoked_refusal(db, approver=approver, fp=fp)
    if refusal:
        return refusal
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
    declared = set(rule.get("operations") or ())
    missing = sorted(set(operations or ()) - declared)
    if missing:
        return ("enrollment decision #%d proves operations %s, not %s, for %s %s "
                "sha256:%s" % (decision_id, ", ".join(sorted(declared)) or "none",
                               ", ".join(missing), approver, credential_id, fp))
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
    if operation not in DEVICE_OPERATIONS:
        return "operation %s is not a device signature" % operation
    if operation not in (row.get("accord_operations") or ()):
        return "the canon names no %s on this device key" % operation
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


def revoked_rows(db, fp: str) -> list[dict]:
    """Lignes `device-es256` de cette empreinte déjà révoquées par
    `decide device revoke` : candidates au nouveau essai de retrait du canon
    après un échec de PR (un second `revoke` ne retrouve aucune ligne active)."""
    fp = normalize_fingerprint(fp)
    out = []
    for row in storage.of(db).authenticators.registered(
            approver=None, include_revoked=True):
        if row.get("facade") != FACADE or row.get("key_fingerprint") != fp:
            continue
        if row.get("revoked_ts") is None or row.get("revoked_reason") != REVOKED_REASON:
            continue
        out.append({"id": int(row["id"]), "approver": row["approver"],
                    "credential_id": row["credential_id"],
                    "canon": row.get("canon") or ""})
    return out


# --------------------------------------------------------------------------
# retrait du canon (revue ameesh-cx2 : la révocation est durable)
# --------------------------------------------------------------------------

def card_without(text: str, credential_id: str) -> str | None:
    """La fiche Member `text` sans l'entrée `credential_id` de sa liste
    `authenticators` ; None si elle n'y est pas. La seule clé réécrite est
    `authenticators` (liste JSON, valide en YAML) ; le reste du frontmatter
    est relu et doit être identique, sinon DeviceError (rien n'est écrit)."""
    from . import canon as canon_mod
    try:
        front = canon_mod.split_frontmatter(text)
        data = canon_mod.load_yaml(front) if front is not None else None
    except Exception as exc:  # noqa: BLE001 - YamlError et apparentés
        raise DeviceError("member card unreadable: %s" % exc) from exc
    entries = data.get("authenticators") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise DeviceError("member card without an authenticators list")
    keep = [e for e in entries
            if not (isinstance(e, dict) and e.get("credential_id") == credential_id)]
    if len(keep) == len(entries):
        return None
    lines = text.split("\n")
    end = next((i for i in range(1, len(lines))
                if lines[i].rstrip("\r \t") in ("---", "...")), None)
    keys = [i for i in range(1, end or 0) if lines[i].startswith("authenticators:")]
    if end is None or len(keys) != 1:
        raise DeviceError("member card: one top-level authenticators key expected")
    start = keys[0]
    stop = start + 1
    while stop < end and (not lines[stop].strip() or lines[stop][0] in " \t-"):
        stop += 1
    while stop - 1 > start and not lines[stop - 1].strip():
        stop -= 1
    out = lines[:start] + ["authenticators: %s" % json.dumps(keep, ensure_ascii=False)] \
        + lines[stop:]
    result = "\n".join(out)
    try:
        again = canon_mod.load_yaml(canon_mod.split_frontmatter(result))
    except Exception as exc:  # noqa: BLE001
        raise DeviceError("member card rewrite unreadable: %s" % exc) from exc
    if again != dict(data, authenticators=keep):
        raise DeviceError("member card rewrite would change other keys: edit it by hand")
    return result


def _run(argv, *, cwd=None, stdin=None) -> str:
    proc = subprocess.run(argv, cwd=cwd, input=stdin, capture_output=True, text=True,
                          timeout=120)
    if proc.returncode != 0:
        raise DeviceError("%s failed: %s" % (" ".join(argv[:3]),
                                              (proc.stderr or proc.stdout).strip()[:300]))
    return proc.stdout.strip()


def _card_of(cfg, approver: str, credential_id: str):
    """(source, fiche) de la fiche Member qui déclare `credential_id`, ou None."""
    from . import canon as canon_mod
    title = approver.split(":", 1)[-1]
    for canon in canon_mod.load_configured(cfg):
        for member in canon.members:
            if member.title != title or not isinstance(member.authenticators, list):
                continue
            if not any(isinstance(e, dict) and e.get("credential_id") == credential_id
                       for e in member.authenticators):
                continue
            source = next((s for s in canon.sources if s.member == member.fiche.member
                           and s.mode == "git"), None)
            if source is not None:
                return source, member.fiche
    return None


def removal_branch(fp: str, credential_id: str) -> str:
    """Branche du retrait d'UNE entrée : empreinte et credential (revue cx2 :
    deux credentials d'une même clé ont chacun leur branche et leur PR)."""
    return "device-revoke/%s-%s" % (
        fp[:16], hashlib.sha256(credential_id.encode("utf-8")).hexdigest()[:8])


def propose_canon_removal(cfg, revoked: dict, fp: str, *, run=_run) -> dict:
    """Ouvre la PR du canon qui retire l'entrée révoquée de la fiche Member
    (branche `removal_branch(empreinte, credential)` depuis la révision
    canonique) ;
    la fusion suit le circuit du canon, jamais cette commande."""
    found = _card_of(cfg, revoked["approver"], revoked["credential_id"])
    if found is None:
        return {"status": "absent"}
    source, fiche = found
    remote, _, base = source.rev.partition("/")
    if not base:
        raise DeviceError("canonical revision %s is not a remote branch" % source.rev)
    branch = removal_branch(fp, revoked["credential_id"])
    run(["git", "-C", source.repo, "fetch", "--quiet", remote, base])
    tree = tempfile.mkdtemp(prefix="device-revoke-", dir=os.environ.get("TMPDIR"))
    try:
        run(["git", "-C", source.repo, "worktree", "add", "--quiet", "--detach", tree,
             "%s/%s" % (remote, base)])
        path = os.path.join(tree, fiche.path)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        new = card_without(text, revoked["credential_id"])
        if new is None:
            return {"status": "absent"}
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(new)
        title = ("#11666 %s : retrait de la clé d'appareil de décision révoquée "
                 "(sha256:%s)" % (fiche.path, fp[:16]))
        run(["git", "-C", tree, "commit", "--quiet", "-m", title, "--", fiche.path])
        # Reprise idempotente (revue ameesh-cx2) : un essai précédent a pu
        # pousser la branche puis échouer à créer la PR. La branche dédiée à
        # cette empreinte porte déjà le retrait : on la réutilise sans
        # réécrire son historique (un second push non fast-forward échouerait).
        remote_branch = run(["git", "-C", source.repo, "ls-remote", "--heads", remote,
                             "refs/heads/" + branch])
        if remote_branch:
            run(["git", "-C", source.repo, "fetch", "--quiet", remote,
                 "refs/heads/%s:refs/remotes/%s/%s" % (branch, remote, branch)])
            shown = run(["git", "-C", source.repo, "show",
                         "%s/%s:%s" % (remote, branch, fiche.path)])
            if card_without(shown, revoked["credential_id"]) is not None:
                raise DeviceError(
                    "branch %s already exists and still carries the key entry" % branch)
        else:
            run(["git", "-C", tree, "push", "--quiet", remote,
                 "HEAD:refs/heads/" + branch])
        body = ("Clé d'appareil de décision %s (%s, sha256:%s) révoquée au registre "
                "par `ameesh decide device revoke` ; cette PR retire son entrée de la "
                "fiche pour que canon_sync ne la voie plus.\n"
                % (revoked["credential_id"], revoked["approver"], fp))
        try:
            url = run(["gh", "pr", "create", "--head", branch, "--base", base,
                       "--title", title, "--body-file", "-"], cwd=tree, stdin=body)
        except DeviceError as exc:
            # La PR a pu naître malgré l'erreur (réponse perdue) : on relit
            # l'état de la forge avant d'abandonner.
            try:
                listed = run(["gh", "pr", "list", "--head", branch, "--state", "open",
                              "--json", "url", "--limit", "1"], cwd=tree)
                found = json.loads(listed or "[]")
            except (DeviceError, ValueError):
                found = []
            if not (isinstance(found, list) and found and isinstance(found[0], dict)
                    and isinstance(found[0].get("url"), str)):
                raise exc
            url = found[0]["url"]
        return {"status": "proposed", "branch": branch, "pr": url, "path": fiche.path}
    finally:
        subprocess.run(["git", "-C", source.repo, "worktree", "remove", "--force", tree],
                       capture_output=True, timeout=60)
        shutil.rmtree(tree, ignore_errors=True)


# --------------------------------------------------------------------------
# commandes : ameesh decide device enroll|revoke
# --------------------------------------------------------------------------

USAGE = ("usage: ameesh decide device enroll --public-key B64 --credential-id ID "
         "[--operations decision-sign,mandate-set] [--human human:NAME] "
         "(--lot ID | --new-lot TITLE) [--json]\n"
         "        ameesh decide device revoke <sha256 fingerprint> [--json]\n"
         "        ameesh decide device answer-key (init|show) --key-file PATH "
         "--human human:NAME [--canon ID] [--json]")


def _enroll_owner(cfg, db, *, requester: str, lot: str | None) -> str | None:
    """L'owner humain visé par la décision d'enrôlement, résolu comme le fait
    `decisions.ask` (fiche du plan, responsable de l'agent, defaut, humain
    unique) — jamais l'utilisateur Unix du processus, qui vaut `human:ameesh`
    sur un hôte d'agent. None si aucune source ne le détermine."""
    from . import assignments, decisions, registry
    requester_row = registry.get(db, requester)
    item = {}
    if lot is not None:
        try:
            item = assignments.resolve_lot(db, lot)
        except assignments.AssignmentError as exc:
            raise DeviceError(str(exc)) from exc
        if item is None:
            raise DeviceError("work item %s not found" % lot)
    owner, _source = decisions.resolve_owner(cfg, db, requester_row, item)
    return owner


def cmd_enroll(cfg, argv: list[str]) -> int:
    from . import db as db_mod, decisions, identity
    parser = argparse.ArgumentParser(prog="ameesh decide device enroll")
    parser.add_argument("--public-key", required=True,
                        help="device P-256 public key (base64url, SEC1 or COSE_Key)")
    parser.add_argument("--credential-id", required=True, help="device credential id")
    parser.add_argument("--human", default=None,
                        help="the key's human (human:NAME); default: the owner of the "
                             "lot/decision (resolved like the request itself)")
    parser.add_argument("--operations", default=None,
                        help="comma-separated device operations, e.g. "
                             "decision-sign,mandate-set (default: decision-sign)")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--lot", default=None)
    target.add_argument("--new-lot", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    fp = fingerprint(args.public_key)
    operations = _operation_list(args.operations)
    db = db_mod.open_db(cfg)
    try:
        binding = identity.resolve_binding(cfg, db)
        if not binding.ok:
            raise DeviceError("unbound requester (%s)" % (binding.reason or "no identity"))
        human = args.human
        if human:
            if not human.startswith("human:"):
                human = "human:" + human
        else:
            human = _enroll_owner(cfg, db, requester=binding.name, lot=args.lot)
            if not human:
                raise DeviceError(
                    "cannot determine the decision owner: pass --human human:NAME")
        view = decisions.ask(
            cfg, db, requester=binding.name,
            question=question(human, args.credential_id, fp, operations),
            options=OPTIONS, lot=args.lot, new_lot=args.new_lot, recommend=None,
            needs_signature=True, key_provenance=True)
    finally:
        db.close()
    entry = {"facade": FACADE, "credential_id": args.credential_id,
             "public_key": args.public_key, "operations": operations,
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
    fp = normalize_fingerprint(args.fingerprint)
    db = db_mod.open_db(cfg)
    try:
        rows = revoke(db, fp, by=decisions.current_human())
        retried = False
        if not rows:
            # #11666 (revue cx2/docs-01) : si le retrait du canon a échoué
            # après la révocation du registre, un nouvel appel ne trouve plus
            # de ligne active ; les lignes déjà révoquées par cette commande
            # restent candidates au retrait jusqu'à ce qu'il aboutisse.
            rows = revoked_rows(db, fp)
            retried = bool(rows)
    finally:
        db.close()
    # le registre est révoqué d'abord (effet immédiat) ; le canon ensuite
    failed = False
    for row in rows:
        try:
            row["canon"] = propose_canon_removal(cfg, row, fp)
        except (DeviceError, OSError, subprocess.SubprocessError) as exc:
            row["canon"] = {"status": "error", "error": str(exc)}
            failed = True
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 1 if failed else 0
    if not rows:
        print("no active device key with this fingerprint (already revoked or unknown)")
        return 0
    for row in rows:
        if retried:
            print("device key already revoked #%d %s %s; retrying canon removal"
                  % (row["id"], row["approver"], row["credential_id"]))
        else:
            print("revoked #%d %s %s: no further decision signature is accepted"
                  % (row["id"], row["approver"], row["credential_id"]))
        canon = row["canon"]
        if canon["status"] == "proposed":
            print("canon: removal proposed in %s (%s): merged by the canon's review, "
                  "then canon sync stops seeing it" % (canon["pr"], canon["path"]))
        elif canon["status"] == "absent":
            print("canon: the entry is no longer in the canon")
        else:
            print("canon: removal NOT proposed (%s): remove the entry from the member's "
                  "card by hand; it is never re-enrolled meanwhile" % canon["error"],
                  file=sys.stderr)
    return 1 if failed else 0


def cmd_answer_key(cfg, argv: list[str]) -> int:
    """#11667 : la clé de réponse d'ameesh et le code d'enrôlement, portés par
    le canal de notification qui relève les réponses signées sur l'appareil
    (`answer_key_command` de son fournisseur, lu par le registre des
    modules : le cœur ne nomme aucun module)."""
    from .modules import registry as modules_registry
    for kind in modules_registry.notify_channel_kinds():
        provider = modules_registry.notify_channel(kind)
        command = getattr(provider, "answer_key_command", None)
        if callable(command):
            try:
                return command(argv)
            except ValueError as exc:
                raise DeviceError(str(exc)) from exc
    raise DeviceError("no notification channel module fetches device-signed answers "
                      "(answer-key unavailable in this profile)")


def main(cfg, argv: list[str]) -> int:
    commands = {"enroll": cmd_enroll, "revoke": cmd_revoke, "answer-key": cmd_answer_key}
    if not argv or argv[0] not in commands:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        return commands[argv[0]](cfg, argv[1:])
    except DeviceError as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 1
