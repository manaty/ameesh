#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Générateur et vérificateur de clés SSH authorized_keys par session (#6883).

Part préparable du lot bureau #6883 (décision owner #211859 option a) :
l'outil ne lit ni n'écrit aucun fichier d'hôte, ne manipule aucune clé privée
et ne contient aucun hôte ni aucune adresse du mesh. Le geste réel reste au
bureau, avec la prise du lot et le runbook
`docs/ops/cles-ssh-par-session.md`.

Entrée : un fichier JSON de configuration (public uniquement) :

    {
      "sessions": [
        {"session": "session-bg",
         "public_key": "ssh-ed25519 AAAA… commentaire",
         "from": ["203.0.113.10"]}
      ],
      "shared_keys": [
        "ssh-ed25519 AAAA… ancienne-cle-partagee"
      ]
    }

* `session` : nom court ([A-Za-z0-9][A-Za-z0-9._-]{0,63}), unique ;
* `public_key` : clé publique nue, une ligne (`type base64 [commentaire]`) ;
  une clé privée, des options ou un saut de ligne sont refusés ;
* `from` : une adresse IP ou un réseau CIDR, ou une liste de ceux-ci ; au
  moins une origine est exigée et le préfixe `from="…"` est toujours émis ;
* `shared_keys` (optionnel) : clé(s) partagée(s) présentes sur l'hôte et à
  retirer en dernier, après l'essai des deux clés de session. Omettre la clé
  sur un hôte qui ne l'a jamais portée.

Chaque ligne produite est :

    from="<origine>[,<origine>…]" <type> <base64> ameesh-session:<session>

Commandes (sortie sur la sortie standard ; aucune écriture) :

    authorized-keys-sessions.py generate --config CFG
        Les lignes des clés de session, dans l'ordre de la configuration.

    authorized-keys-sessions.py generate --config CFG --current FICHIER \\
        --phase add|final|rollback
        Le contenu complet d'authorized_keys à installer atomiquement :
          add      ajoute/remplace les clés de session, garde la clé partagée
                   et toutes les autres lignes telles quelles ;
          final    retire la clé partagée — seulement si les clés de session
                   sont déjà toutes présentes et exactes (l'ancienne clé est
                   gardée jusqu'à l'essai des deux nouvelles) ;
          rollback remet l'ancienne clé partagée (depuis la configuration)
                   et retire les clés de session ; les autres lignes restent.
        Les commentaires et les clés hors périmètre sont conservés octet pour
        octet.

    authorized-keys-sessions.py verify --config CFG --current FICHIER \\
        [--expect original|partial|testing|final|rollback] [--json]
        Compare l'existant à la cible et sort 0 seulement si l'état est
        cohérent (et, avec --expect, s'il est celui attendu) :
          original   aucune clé de session, clé partagée présente (ou aucune
                     clé partagée configurée) ;
          partial    une partie des clés de session seulement ;
          testing    toutes les clés de session exactes, clé partagée encore
                     présente : c'est la fenêtre d'essai et de retour arrière ;
          final      toutes les clés de session exactes, clé partagée retirée ;
          drift      écart : ligne de session modifiée/dupliquée, clé
                     partagée retirée avant les clés de session, commentaire
                     géré inconnu, clé partagée partiellement retirée.
        Une clé partagée retirée trop tôt ou une ligne de session altérée
        sortent 1 ; `rollback` est un alias de `original` pour --expect.

    authorized-keys-sessions.py fingerprints --config CFG [--json]
        Empreintes SHA256 (jamais les clés) et origines, pour le reçu du
        bureau et la comparaison avec les journaux sshd.

Limites : le vérificateur contrôle la forme et l'ordre (clé partagée en
dernier, retour arrière possible), pas la réussite des connexions ; les essais
d'accès et le refus depuis une autre origine sont dans le runbook et dans
l'essai à blanc `authorized-keys-sessions-dry-run.sh`. L'outil n'ajoute que
`from="…"` : ni `restrict`, ni commande forcée, ni autre option.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import dataclasses
import hashlib
import ipaddress
import json
import re
import struct
import sys
from pathlib import Path

COMMENT_PREFIX = "ameesh-session:"
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
KEY_TYPES = frozenset({
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
})
KEY_TYPE_PREFIXES = ("ssh-", "ecdsa-", "sk-")


class ConfigError(ValueError):
    """Configuration ou transition refusée ; rien n'a été écrit."""


@dataclasses.dataclass(frozen=True)
class PublicKey:
    key_type: str
    blob_b64: str
    blob: bytes
    comment: str
    fingerprint: str
    text: str


@dataclasses.dataclass(frozen=True)
class Session:
    name: str
    key: PublicKey
    origins: tuple[str, ...]

    @property
    def line(self) -> str:
        origins = ",".join(self.origins)
        return (f'from="{origins}" {self.key.key_type} '
                f'{self.key.blob_b64} {COMMENT_PREFIX}{self.name}')


@dataclasses.dataclass(frozen=True)
class SharedKey:
    raw: str
    key: PublicKey


@dataclasses.dataclass(frozen=True)
class Config:
    sessions: tuple[Session, ...]
    shared_keys: tuple[SharedKey, ...]

    @property
    def session_names(self) -> frozenset[str]:
        return frozenset(session.name for session in self.sessions)

    @property
    def session_materials(self) -> frozenset[tuple[str, str]]:
        return frozenset((s.key.key_type, s.key.blob_b64) for s in self.sessions)

    @property
    def shared_materials(self) -> frozenset[tuple[str, str]]:
        return frozenset((s.key.key_type, s.key.blob_b64) for s in self.shared_keys)


@dataclasses.dataclass(frozen=True)
class KeyLine:
    raw: str
    options: str
    key_type: str
    blob: str
    comment: str

    @property
    def material(self) -> tuple[str, str]:
        return (self.key_type, self.blob)

    @property
    def managed_session(self) -> str | None:
        if self.comment.startswith(COMMENT_PREFIX):
            return self.comment[len(COMMENT_PREFIX):]
        return None


@dataclasses.dataclass
class Scan:
    lines: list[str]
    state: str
    reasons: list[str]
    session_status: dict[str, str]
    session_counts: dict[str, int]
    shared_counts: list[int]


def _control_free(value: str) -> bool:
    return all(ord(char) >= 32 and ord(char) != 127 for char in value)


def _decode_wire_strings(blob: bytes) -> list[bytes]:
    fields = []
    pos = 0
    while pos < len(blob):
        if pos + 4 > len(blob):
            raise ConfigError("blob de clé publique tronqué")
        length = struct.unpack(">I", blob[pos:pos + 4])[0]
        pos += 4
        if pos + length > len(blob):
            raise ConfigError("blob de clé publique tronqué")
        fields.append(blob[pos:pos + length])
        pos += length
    return fields


def parse_public_key(raw: object, where: str) -> PublicKey:
    """Valide une clé publique nue ; refuse options, clé privée et injection."""
    if not isinstance(raw, str):
        raise ConfigError(f"{where}: clé publique attendue (chaîne)")
    if "PRIVATE KEY" in raw or raw.strip().startswith("-----"):
        raise ConfigError(f"{where}: clé privée refusée, seule une clé publique est admise")
    if not _control_free(raw):
        raise ConfigError(f"{where}: caractère de contrôle dans la clé publique")
    line = raw.strip()
    if not line:
        raise ConfigError(f"{where}: clé publique vide")
    parts = line.split(None, 2)
    if len(parts) < 2:
        raise ConfigError(f"{where}: clé publique incomplète")
    key_type, blob_b64 = parts[0], parts[1]
    comment = parts[2] if len(parts) == 3 else ""
    if key_type not in KEY_TYPES:
        raise ConfigError(
            f"{where}: type de clé non admis {key_type!r} "
            "(clé publique nue sans options attendue)")
    if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", blob_b64):
        raise ConfigError(f"{where}: base64 de clé publique invalide")
    try:
        blob = base64.b64decode(blob_b64, validate=True)
    except (ValueError, binascii.Error):
        raise ConfigError(f"{where}: base64 de clé publique invalide") from None
    if base64.b64encode(blob).decode("ascii") != blob_b64:
        raise ConfigError(f"{where}: base64 de clé publique non canonique")
    fields = _decode_wire_strings(blob)
    if not fields or fields[0] != key_type.encode("ascii"):
        raise ConfigError(f"{where}: le blob ne correspond pas au type de clé")
    if len(fields) < 2 or any(not field for field in fields[1:]):
        raise ConfigError(f"{where}: blob de clé publique incomplet")
    fingerprint = "SHA256:" + base64.b64encode(
        hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return PublicKey(key_type, blob_b64, blob, comment, fingerprint,
                     f"{key_type} {blob_b64}")


def parse_authorized_line(raw: str) -> KeyLine | None:
    """Une ligne de clé authorized_keys, ou None si vide/commentaire/illisible."""
    stripped = raw.strip()
    if not stripped or stripped.startswith("#"):
        return None
    first = stripped.split(None, 1)[0]
    options = ""
    if first in KEY_TYPES or first.startswith(KEY_TYPE_PREFIXES):
        rest = stripped
    else:
        # Les options authorized_keys peuvent contenir des espaces entre
        # guillemets (command="…") : on s'arrête au premier blanc hors quotes.
        quote = False
        escaped = False
        end = None
        for index, char in enumerate(stripped):
            if escaped:
                escaped = False
                continue
            if quote:
                if char == "\\":
                    escaped = True
                elif char == '"':
                    quote = False
                continue
            if char == '"':
                quote = True
            elif char.isspace():
                end = index
                break
        if quote or end is None:
            return None
        options = stripped[:end]
        rest = stripped[end:].lstrip()
    parts = rest.split(None, 2)
    if len(parts) < 2:
        return None
    key_type, blob = parts[0], parts[1]
    comment = parts[2] if len(parts) == 3 else ""
    if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", blob):
        return None
    try:
        decoded = base64.b64decode(blob, validate=True)
    except (ValueError, binascii.Error):
        return None
    if base64.b64encode(decoded).decode("ascii") != blob:
        return None
    try:
        fields = _decode_wire_strings(decoded)
    except ConfigError:
        return None
    if not fields or fields[0] != key_type.encode("ascii", "replace"):
        return None
    return KeyLine(raw, options, key_type, blob, comment)


def _parse_origins(value: object, where: str) -> tuple[str, ...]:
    if isinstance(value, str):
        tokens = value.split(",")
    elif isinstance(value, list) and value:
        tokens = []
        for item in value:
            if not isinstance(item, str):
                raise ConfigError(f"{where}: chaque origine doit être une chaîne")
            if "," in item:
                raise ConfigError(
                    f"{where}: une origine par entrée (ou une liste), pas de virgule")
            tokens.append(item)
    else:
        raise ConfigError(f"{where}: au moins une adresse d'origine est exigée")
    origins: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if any(ord(char) < 32 or ord(char) == 127 for char in token):
            raise ConfigError(f"{where}: caractère de contrôle dans l'adresse d'origine")
        token = token.strip()
        if not token:
            raise ConfigError(f"{where}: adresse d'origine vide")
        if not _control_free(token) or any(c in token for c in ' "\\,'):
            raise ConfigError(f"{where}: adresse d'origine invalide")
        if "%" in token:
            raise ConfigError(f"{where}: zone IPv6 refusée dans l'adresse d'origine")
        try:
            if "/" in token:
                ipaddress.ip_network(token, strict=False)
            else:
                ipaddress.ip_address(token)
        except ValueError:
            raise ConfigError(
                f"{where}: adresse d'origine invalide {token!r} "
                "(IP ou réseau CIDR attendu)") from None
        if token not in seen:
            seen.add(token)
            origins.append(token)
    if not origins:
        raise ConfigError(f"{where}: au moins une adresse d'origine est exigée")
    return tuple(origins)


def _parse_shared_key(value: object, where: str) -> SharedKey:
    if not isinstance(value, str):
        raise ConfigError(f"{where}: clé partagée attendue (chaîne)")
    if "PRIVATE KEY" in value or value.strip().startswith("-----"):
        raise ConfigError(f"{where}: clé privée refusée, seule une clé publique est admise")
    if not _control_free(value):
        raise ConfigError(f"{where}: caractère de contrôle dans la clé partagée")
    line = value.strip()
    parsed = parse_authorized_line(line)
    if parsed is None:
        raise ConfigError(f"{where}: ligne authorized_keys invalide")
    if parsed.key_type not in KEY_TYPES:
        raise ConfigError(f"{where}: type de clé non admis {parsed.key_type!r}")
    if parsed.comment.startswith(COMMENT_PREFIX):
        raise ConfigError(f"{where}: le commentaire réservé {COMMENT_PREFIX} est refusé")
    bare = f"{parsed.key_type} {parsed.blob}" + (
        f" {parsed.comment}" if parsed.comment else "")
    key = parse_public_key(bare, where)
    return SharedKey(line, key)


def load_config(path: str | Path) -> Config:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"configuration illisible: {exc}") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise ConfigError("configuration JSON invalide") from None
    if not isinstance(data, dict):
        raise ConfigError("configuration: objet JSON attendu")
    unknown = set(data) - {"sessions", "shared_keys"}
    if unknown:
        raise ConfigError(f"configuration: champ(s) inconnu(s) {sorted(unknown)}")
    raw_sessions = data.get("sessions")
    if not isinstance(raw_sessions, list) or not raw_sessions:
        raise ConfigError("configuration: au moins une session est exigée")
    sessions: list[Session] = []
    names: set[str] = set()
    materials: set[tuple[str, str]] = set()
    for index, item in enumerate(raw_sessions):
        where = f"sessions[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: objet attendu")
        allowed = {"session", "public_key", "from"}
        unknown = set(item) - allowed
        if unknown:
            raise ConfigError(f"{where}: champ(s) inconnu(s) {sorted(unknown)}")
        missing = allowed - set(item)
        if missing:
            raise ConfigError(f"{where}: champ(s) manquant(s) {sorted(missing)}")
        name = item["session"]
        if not isinstance(name, str) or not SESSION_RE.fullmatch(name):
            raise ConfigError(
                f"{where}: nom de session invalide (lettres, chiffres, . _ -, "
                "64 caractères au plus)")
        if name in names:
            raise ConfigError(f"{where}: session en double {name!r}")
        key = parse_public_key(item["public_key"], f"{where}.public_key")
        material = (key.key_type, key.blob_b64)
        if material in materials:
            raise ConfigError(
                f"{where}: même clé publique que la session précédente ; "
                "une clé par session est exigée")
        origins = _parse_origins(item["from"], f"{where}.from")
        names.add(name)
        materials.add(material)
        sessions.append(Session(name, key, origins))
    raw_shared = data.get("shared_keys", [])
    if not isinstance(raw_shared, list):
        raise ConfigError("configuration: shared_keys doit être une liste")
    shared: list[SharedKey] = []
    seen_shared: set[tuple[str, str]] = set()
    for index, item in enumerate(raw_shared):
        parsed = _parse_shared_key(item, f"shared_keys[{index}]")
        material = (parsed.key.key_type, parsed.key.blob_b64)
        if material in materials:
            raise ConfigError(
                f"shared_keys[{index}]: une clé partagée ne peut pas être "
                "aussi une clé de session")
        if material in seen_shared:
            raise ConfigError(f"shared_keys[{index}]: clé partagée en double")
        seen_shared.add(material)
        shared.append(parsed)
    return Config(tuple(sessions), tuple(shared))


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _is_managed_raw(raw: str) -> bool:
    stripped = raw.strip()
    return bool(stripped) and not stripped.startswith("#") and COMMENT_PREFIX in stripped


def scan_current(config: Config, text: str) -> Scan:
    lines = text.splitlines()
    session_by_material = {
        (s.key.key_type, s.key.blob_b64): s for s in config.sessions}
    shared_by_material = {
        (s.key.key_type, s.key.blob_b64): index
        for index, s in enumerate(config.shared_keys)}
    counts = {s.name: 0 for s in config.sessions}
    mismatched: set[str] = set()
    duplicated: set[str] = set()
    reasons: list[str] = []
    shared_counts = [0 for _ in config.shared_keys]
    for number, raw in enumerate(lines, 1):
        parsed = parse_authorized_line(raw)
        if parsed is None:
            if _is_managed_raw(raw):
                reasons.append(f"malformed-managed-line:ligne {number}")
            continue
        material = parsed.material
        managed = parsed.managed_session
        if material in session_by_material:
            session = session_by_material[material]
            counts[session.name] += 1
            if managed is not None and managed != session.name:
                reasons.append(f"managed-comment-conflict:{managed}")
            if raw.strip() != session.line:
                mismatched.add(session.name)
        elif material in shared_by_material:
            shared_counts[shared_by_material[material]] += 1
            if managed is not None:
                reasons.append(f"managed-comment-conflict:{managed}")
        elif managed is not None:
            if managed in config.session_names:
                reasons.append(f"managed-comment-conflict:{managed}")
            else:
                reasons.append(f"unknown-session:{managed}")
    for session in config.sessions:
        if counts[session.name] > 1:
            duplicated.add(session.name)
            reasons.append(f"session-duplicate:{session.name}")
        elif session.name in mismatched:
            reasons.append(f"session-line-mismatch:{session.name}")
    status: dict[str, str] = {}
    for session in config.sessions:
        if counts[session.name] == 0:
            status[session.name] = "absent"
        elif counts[session.name] > 1 or session.name in duplicated:
            status[session.name] = "duplicate"
        elif session.name in mismatched:
            status[session.name] = "mismatch"
        else:
            status[session.name] = "ok"
    all_ok = all(value == "ok" for value in status.values())
    none_present = all(counts[s.name] == 0 for s in config.sessions)
    shared_present = sum(1 for count in shared_counts if count > 0)
    shared_total = len(config.shared_keys)
    if reasons:
        state = "drift"
    elif all_ok:
        if shared_present == 0:
            state = "final"
        elif shared_present == shared_total:
            state = "testing"
        else:
            reasons.append("shared-partial")
            state = "drift"
    else:
        if 0 < shared_present < shared_total:
            reasons.append("shared-partial")
            state = "drift"
        elif shared_total and shared_present == 0:
            reasons.append("shared-removed-before-sessions")
            state = "drift"
        elif none_present:
            state = "original"
        else:
            state = "partial"
    return Scan(lines, state, _unique(reasons), status, counts, shared_counts)


def analyze(config: Config, text: str) -> Scan:
    return scan_current(config, text)


def _render_lines(config: Config, scan: Scan, phase: str) -> list[str]:
    session_materials = config.session_materials
    shared_materials = config.shared_materials
    shared_present: set[tuple[str, str]] = set()
    kept: list[str] = []
    for raw in scan.lines:
        parsed = parse_authorized_line(raw)
        managed_marker = _is_managed_raw(raw)
        if parsed is None:
            if managed_marker:
                continue
            kept.append(raw)
            continue
        material = parsed.material
        if parsed.managed_session is not None:
            continue
        if material in session_materials:
            continue
        if material in shared_materials and phase == "final":
            continue
        if material in shared_materials:
            shared_present.add(material)
        kept.append(raw)
    out = list(kept)
    if phase in ("add", "final"):
        out.extend(session.line for session in config.sessions)
    elif phase == "rollback":
        for shared in config.shared_keys:
            material = (shared.key.key_type, shared.key.blob_b64)
            if material not in shared_present:
                out.append(shared.raw)
                shared_present.add(material)
    else:
        raise ConfigError(f"phase inconnue: {phase}")
    return out


def render(config: Config, current_text: str, phase: str) -> str:
    scan = scan_current(config, current_text)
    if phase == "add":
        repairable = tuple(
            reason for reason in scan.reasons
            if reason.startswith(("session-line-mismatch:", "session-duplicate:")))
        other = [reason for reason in scan.reasons if reason not in repairable]
        if other:
            raise ConfigError(
                "ajout refusé, écart à examiner : " + ", ".join(other) +
                " ; voir verify ou --phase rollback")
    elif phase == "final":
        if scan.state not in ("testing", "final") or scan.reasons:
            detail = ", ".join(scan.reasons) if scan.reasons else scan.state
            raise ConfigError(
                "retrait de la clé partagée refusé: les clés de session doivent "
                "toutes être présentes et exactes, et la clé partagée encore "
                f"présente ou déjà retirée ({detail}) ; l'ancienne clé reste "
                "jusqu'à l'essai des deux nouvelles")
    elif phase != "rollback":
        raise ConfigError(f"phase inconnue: {phase}")
    lines = _render_lines(config, scan, phase)
    return "\n".join(lines) + ("\n" if lines else "")


def session_lines(config: Config) -> str:
    return "".join(session.line + "\n" for session in config.sessions)


def _next_action(scan: Scan) -> str:
    return {
        "original": ("generate --phase add pour ajouter les clés de session ; "
                     "garder la clé partagée"),
        "partial": ("generate --phase add pour compléter les clés de session ; "
                    "garder la clé partagée"),
        "testing": ("tester chaque clé de session depuis son origine ; garder "
                    "la clé partagée jusqu'à la réussite des deux essais, puis "
                    "generate --phase final"),
        "final": ("cible atteinte : vérifier l'accès de chaque session et le "
                  "refus de l'ancienne clé partagée"),
        "drift": ("écart à corriger : voir les raisons ; en cas de doute, "
                  "generate --phase rollback"),
    }[scan.state]


def _report(config: Config, scan: Scan) -> dict:
    missing = [s.name for s in config.sessions
               if scan.session_status[s.name] == "absent"]
    replace = [s.name for s in config.sessions
               if scan.session_status[s.name] in ("mismatch", "duplicate")]
    return {
        "state": scan.state,
        "reasons": scan.reasons,
        "sessions": [
            {
                "session": session.name,
                "state": scan.session_status[session.name],
                "from": list(session.origins),
                "fingerprint": session.key.fingerprint,
            }
            for session in config.sessions
        ],
        "add": missing,
        "replace": replace,
        "shared_present": sum(1 for count in scan.shared_counts if count > 0),
        "shared_total": len(config.shared_keys),
        "next": _next_action(scan),
    }


def _format_report(config: Config, scan: Scan) -> str:
    report = _report(config, scan)
    lines = [f"état: {scan.state}"]
    if scan.reasons:
        lines.append("raisons: " + ", ".join(scan.reasons))
    lines.append("clés de session:")
    for session in config.sessions:
        lines.append(
            f"  {session.name}: {scan.session_status[session.name]} "
            f"{session.key.fingerprint} "
            f"from={','.join(session.origins)}")
    lines.append("ajouts: " + (", ".join(report["add"]) if report["add"] else "aucun"))
    lines.append("remplacements: " + (
        ", ".join(report["replace"]) if report["replace"] else "aucun"))
    lines.append(
        "clés partagées à retirer en dernier: "
        f"{report['shared_present']}/{report['shared_total']} présente(s)")
    lines.append(f"prochaine étape: {report['next']}")
    return "\n".join(lines) + "\n"


def _fingerprints(config: Config, as_json: bool) -> str:
    entries = [
        {
            "session": session.name,
            "fingerprint": session.key.fingerprint,
            "from": list(session.origins),
        }
        for session in config.sessions
    ]
    shared = [
        {"fingerprint": key.key.fingerprint,
         "comment": key.key.comment,
         "state": "à retirer en dernier"}
        for key in config.shared_keys
    ]
    if as_json:
        return json.dumps({"sessions": entries, "shared_keys": shared},
                          ensure_ascii=False, sort_keys=True) + "\n"
    lines = [
        f"{entry['session']}\t{entry['fingerprint']}\t"
        f"from={','.join(entry['from'])}"
        for entry in entries
    ]
    for item in shared:
        lines.append(
            f"partagée:{item['comment'] or '(sans commentaire)'}\t"
            f"{item['fingerprint']}\t{item['state']}")
    return "\n".join(lines) + ("\n" if lines else "")


def _read_current(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"authorized_keys illisible: {exc}") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Génère et vérifie des clés authorized_keys par session "
                    "(from=), sans jamais lire de clé privée ni écrire de fichier.")
    sub = parser.add_subparsers(dest="command", required=True)

    generate = sub.add_parser(
        "generate", help="lignes des clés de session, ou fichier complet par phase")
    generate.add_argument("--config", required=True)
    generate.add_argument("--current")
    generate.add_argument("--phase", choices=("add", "final", "rollback"))

    verify = sub.add_parser(
        "verify", help="compare un authorized_keys existant à la cible")
    verify.add_argument("--config", required=True)
    verify.add_argument("--current", required=True)
    verify.add_argument(
        "--expect", choices=("original", "partial", "testing", "final", "rollback"))
    verify.add_argument("--json", action="store_true")

    fingerprints = sub.add_parser(
        "fingerprints", help="empreintes SHA256 des clés configurées, jamais les clés")
    fingerprints.add_argument("--config", required=True)
    fingerprints.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command == "generate":
            if args.phase and not args.current:
                raise ConfigError(
                    "--phase exige --current (ou omettre --phase pour les seules "
                    "lignes de session)")
            if args.current:
                phase = args.phase or "add"
                output = render(config, _read_current(args.current), phase)
            else:
                output = session_lines(config)
            sys.stdout.write(output)
            return 0
        if args.command == "verify":
            current = _read_current(args.current)
            scan = analyze(config, current)
            if args.json:
                sys.stdout.write(json.dumps(
                    _report(config, scan), ensure_ascii=False,
                    sort_keys=True) + "\n")
            else:
                sys.stdout.write(_format_report(config, scan))
            expected = "original" if args.expect == "rollback" else args.expect
            if expected is not None:
                return 0 if scan.state == expected else 1
            return 0 if scan.state != "drift" else 1
        if args.command == "fingerprints":
            sys.stdout.write(_fingerprints(config, args.json))
            return 0
    except ConfigError as exc:
        sys.stderr.write(f"authorized-keys-sessions.py: {exc}\n")
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
