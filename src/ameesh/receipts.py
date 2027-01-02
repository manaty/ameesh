# SPDX-License-Identifier: AGPL-3.0-only
"""Reçus d'approbation `ameesh-receipt/1` (spec §8, R4, R8, R13).

L'autorité d'un humain se **prouve** : un reçu est valide seulement si

1. sa forme est exactement celle de la spec §8.1 (aucun champ inconnu, types
   stricts, JSON sans clé en double) ;
2. la façade est admise par la politique (`ed25519` ne l'est pas par défaut :
   une clé Ed25519 peut dormir sur un hôte d'agents, elle ne fait pas autorité
   humaine) ;
3. il porte sur ce qui est attendu (empreinte d'action, `action_id`,
   décision) ;
4. il n'est pas échu (`exp` > maintenant), `iat` n'est pas dans le futur
   au-delà de la tolérance d'horloge (120 s), et sa durée de vie est bornée ;
5. l'approbateur est connu, et le credential est un authentificateur **actif**
   enrôlé pour CET approbateur et CETTE façade (registre de confiance, copie de
   travail du canon), au niveau exigé ;
6. la preuve vérifie : pour WebAuthn, `clientDataJSON` (type, challenge,
   origine, ni `crossOrigin` ni `topOrigin`), `authenticatorData` (rpIdHash,
   UP, UV, BE/BS) et la signature ES256 ou EdDSA sur
   `authenticatorData ‖ SHA-256(clientDataJSON)` ; pour `ed25519` et
   `device-es256`, la signature sur le challenge lui-même ;
7. son nonce n'a jamais été consommé — et, si on le consomme, la consommation
   est atomique (`INSERT … ON CONFLICT DO NOTHING` sur la clé primaire
   (approver, nonce) de `mesh_consumed_nonces`).

Toute ÉCRITURE qui accorde une autorité (consommation d'un nonce,
enregistrement d'un grant, réservation sur un grant) recontrôle ses échéances
(exp, iat futur, until) EN SQL, dans sa transaction, APRÈS le dernier verrou et
immédiatement avant d'écrire, à l'heure réelle de la base (`clock_timestamp()`) :
une échéance passée pendant l'attente d'un verrou annule toute la transaction
(code EXPIRED ou iat_future). L'inventaire de ces chemins, de leurs verrous et
de leurs contrôles est en tête de `migrations/0011_receipts.sql`.

    challenge = SHA-256("ameesh-approval/1\\0" ‖ JCS(request))
    empreinte = SHA-256("ameesh-action/1\\0" ‖ JCS({action_id, project, connector,
                operation, target, args, amount, currency, policy_version}))

Les heures (`iat`, `exp`, `standing.until`) sont des secondes Unix entières ;
les montants (`amount`, `max_amount`) des entiers en unités mineures (JCS
refuse les nombres non entiers).

Approbations permanentes bornées (§8.3) : un reçu `standing` crée un grant
(`register_standing`) ; son nonce est consommé une fois, à l'enregistrement.
Chaque tentative couverte réserve ensuite son montant (`standing_reserve`,
`standing_cover`) ; une réservation n'est libérée que sur un échec certain
(`standing_release`).

Registre des authentificateurs (§8.2) : il n'est écrit QUE par
`canon_sync.sync_authenticators` — canon lu à sa révision canonique, contrôles
(branche de confiance, monotonie, retard) et écritures dans une transaction,
sous le verrou consultatif du registre (`lock_registry`). L'écriture elle-même
(`_apply_authenticators`) exige le jeton de ce verrou (`RegistryLock`) et
revérifie en SQL (`pg_locks`) que la session le détient : hors de ce chemin,
refus (`RegistryLockError`), rien n'est écrit.

Authentificateurs PAR CANON (L44, décision 0031) : chaque ligne du registre
appartient au canon qui l'a déclarée (`authenticators.canon`, '' = canon par
défaut). Un reçu n'est vérifié que contre les authentificateurs du canon de
l'objet approuvé (`Policy.canon` ; pour une action : `actions.canon`, le canon
de son proposant) ; un authentificateur d'un autre canon est refusé (code
`canon_ref`), même s'il porte la même passkey du même humain. Un grant ne
couvre que les actions du canon de son authentificateur (`standing_cover`,
`actions._covering_grant`).

Le SQL est dans le stockage (spec §10) : `storage.of(db).authenticators`
(registre, verrou), `.grants` (approbations permanentes), `.nonces`
(consommation) ; les fonctions PL/pgSQL appelées et leurs garanties sont
inchangées.
"""
from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import hmac
import os
import re
import time
from dataclasses import dataclass, field

from . import authority, cose, decision_device as _decision_device, jcs, p256, standing_policy, storage
from .db import Db, DbError
from .storage.interface import RegistryLock, RegistryLockError  # noqa: F401 (API publique)
from .storage.postgres import authenticators as _pg_authenticators

RECEIPT_VERSION = "ameesh-receipt/1"
REQUEST_VERSION = 1
APPROVAL_DOMAIN = b"ameesh-approval/1\x00"
ACTION_DOMAIN = b"ameesh-action/1\x00"

FACADES = ("webauthn", "ed25519", "device-es256")
#: façades admises par défaut pour une autorité humaine (spec §8.1)
HUMAN_FACADES = frozenset({"webauthn", "device-es256"})
LEVELS = ("standard", "eleve")
DECISIONS = ("approve", "deny")
#: décisions d'un reçu de DÉFI DE CONNEXION (L232d, lot #366) : la vue privée
#: ne s'ouvre que sur assertion (`view`), puis l'humain signe `done` (il a
#: terminé le parcours fournisseur) ou `cancel`. Aucun code, aucune URL ni
#: condensat de l'un ou l'autre n'entre dans la demande signée.
LOGIN_DECISIONS = ("view", "done", "cancel")
#: champs qu'un appelant peut lier dans `expected_login` (le reste du reçu
#: n'est jamais cru sur parole)
LOGIN_BINDING_FIELDS = ("login_id", "host", "provider", "account", "scope", "exp")
#: #7119 (D1) : champs qu'un appelant lie dans `expected_attach` — tous, pour
#: consommer (un grant d'attach ne vaut que pour CET agent, CET hôte, CE tenant
#: et CET appareil)
ATTACH_BINDING_FIELDS = ("attach_id", "agent", "host", "tenant", "device_key", "exp")
#: #11667 (A3 de #11664) : champs qu'un appelant lie dans `expected_decision` —
#: tous, recalculés par `decisions` depuis la vue COURANTE de la décision
DECISION_BINDING_FIELDS = ("decision_id", "digest", "option", "requested_by")
#: #11667 : la seule façade d'un reçu de décision (clé d'appareil de l'owner)
DECISION_FACADE = "device-es256"
#: #11667 : durée de vie maximale d'un reçu de décision (contrat N2↔A3, 15 min)
DECISION_MAX_TTL = 900
#: #11711 (A1 de #11706) : reçu `mandate` — le mandat de l'avatar délégué,
#: signé par la clé d'appareil (device-es256, opération mandate-set)
MANDATE_FACADE = DECISION_FACADE
MANDATE_MAX_TTL = 900
MANDATE_STATES = ("actif", "suspendu")
MANDATE_DIGEST_FIELDS = ("approver", "state", "families", "not_after", "seq")
ACTION_CLASSES = ("read", "reversible", "irreversible", "costly")
ACTION_DIGEST_FIELDS = ("action_id", "project", "connector", "operation", "target",
                        "args", "amount", "currency", "policy_version")

DEFAULT_CLOCK_SKEW = 120
DEFAULT_MAX_TTL = 24 * 3600
DEFAULT_MAX_STANDING = 30 * 86400

# drapeaux d'authenticatorData (WebAuthn §6.1)
FLAG_UP, FLAG_UV, FLAG_BE, FLAG_BS, FLAG_AT, FLAG_ED = 0x01, 0x04, 0x08, 0x10, 0x40, 0x80

# codes de refus (stables, pour les programmes ; la raison est pour les humains)
OK = "ok"
FORMAT = "format"
FACADE = "facade_refused"
KIND = "kind"
UNBOUND = "unbound"
ACTION_MISMATCH = "action_mismatch"
LOGIN_MISMATCH = "login_mismatch"
ATTACH_MISMATCH = "attach_mismatch"
#: #11667 : reçu de décision sur une autre décision, option ou demandeur
DECISION_MISMATCH = "decision_mismatch"
#: #11667 : l'authentificateur ne porte pas l'opération decision-sign
OPERATION = "operation"
DIGEST_MISMATCH = "digest_mismatch"
DECISION = "decision"
EXPIRED = "expired"
NOT_YET = "iat_future"
TTL = "ttl"
UNKNOWN_APPROVER = "unknown_approver"
UNKNOWN_AUTHENTICATOR = "unknown_authenticator"
FOREIGN_AUTHENTICATOR = "foreign_authenticator"
REVOKED = "revoked_authenticator"
LEVEL = "level"
CANON = "canon_ref"
KEY = "key"
POLICY = "policy"
CLIENT_DATA = "client_data"
CLIENT_TYPE = "client_data_type"
CHALLENGE = "challenge_mismatch"
ORIGIN = "origin"
CROSS_ORIGIN = "cross_origin"
AUTH_DATA = "authenticator_data"
RP_ID = "rp_id_mismatch"
USER_PRESENCE = "user_presence"
USER_VERIFICATION = "user_verification"
BACKUP = "backup_eligible"
SIGNATURE = "bad_signature"
REPLAY = "replay"
#: #7631 : reçu par clé fichier (façade ed25519) sous accord journalisé
ACCORD = "accord_ref"
ACCORD_OPERATION = "accord_operation"

_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
_HUMAN_RE = re.compile(r"^human:%s$" % _NAME)
_MEMBER_RE = re.compile(r"^(human|agent):%s$" % _NAME)
_AGENT_RE = re.compile(r"^agent:%s$" % _NAME)
#: #7629 : un motif de cible (dépôt, branche, canal) — `*` et `?` seulement
#: ont un sens ; tout le reste est littéral.
_TARGET_MAX = 256
_CHARTER_LINE_MAX = 512
_CHARTER_VERSION_MAX = 128
_TARGETS_MAX = 64
#: #10068 : un domaine de destinataire e-mail — exact, sans wildcard, une ou
#: plusieurs étiquettes (domaine interne admis). La comparaison est
#: insensible à la casse : le domaine est validé et stocké en minuscules.
_RECIPIENT_DOMAINS_MAX = 64
_RECIPIENT_DOMAIN_MAX = 253
_RECIPIENT_DOMAIN_RE = re.compile(
    r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
_ACTION_ID_RE = re.compile(r"^act_[0-9A-Za-z]{26}$")
_LOGIN_ID_RE = re.compile(r"^lgn_[0-9a-z]{26}$")
_LOGIN_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
_LOGIN_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
_LOGIN_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/+ -]{0,255}$")
_ATTACH_ID_RE = re.compile(r"^att_[0-9a-z]{26}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_CREDENTIAL_RE = re.compile(r"^[A-Za-z0-9_:.=-]{1,1024}$")
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_CANON_REF_RE = re.compile(r"^\S+@([0-9a-f]{40}|[0-9a-f]{64})$")
_COMMIT_RE = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64})$")
_AAGUID_RE = re.compile(r"^[0-9a-f]{32}$")
_B64U_RE = re.compile(r"^[A-Za-z0-9_-]*$")

_RECEIPT_FIELDS = frozenset({"v", "request", "facade", "credential_id", "proof"})
_COMMON_FIELDS = frozenset({"v", "approver", "decision", "summary_digest", "requested_by",
                            "nonce", "iat", "exp"})
_ACTION_FIELDS = _COMMON_FIELDS | {"action_id", "digest"}
#: demande d'un défi de connexion : ni action ni empreinte d'action ; le lien
#: porte l'hôte, le fournisseur, le compte, la portée et l'échéance (le code
#: et l'URL restent dans l'état privé du service, jamais ici)
_LOGIN_FIELDS = _COMMON_FIELDS | {"login_id", "host", "provider", "account", "scope"}
#: #7119 (D1) : grant d'attach — l'agent, son hôte, le tenant ('' sur un hôte
#: dédié) et la clé d'appareil du poste (credential_id d'un authentificateur
#: `device-es256` du même humain) ; ni action ni empreinte d'action
_ATTACH_FIELDS = _COMMON_FIELDS | {"attach_id", "agent", "host", "tenant", "device_key"}
#: #11667 (A3) : réponse à une décision ameesh, signée par la clé d'appareil —
#: `digest` = "sha256:" + decisions.answer_digest(vue, texte, option, humain),
#: `option` = la clé choisie ou null (réponse libre), `summary_digest` = digest
_DECISION_FIELDS = _COMMON_FIELDS | {"decision_id", "digest", "option"}
_OPTION_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_STANDING_FIELDS = _COMMON_FIELDS | {"standing"}
#: #11711 : mandat de l'avatar délégué — `state` actif|suspendu, `families`
#: (familles de décisions déléguées, bornées par le canon à l'application),
#: `not_after` (échéance epoch ou null), `seq` (monotone par approbateur) ;
#: `decision` = approve, `requested_by` = l'approbateur lui-même,
#: `summary_digest` = mandate_digest(request)
_MANDATE_FIELDS = _COMMON_FIELDS | {"state", "families", "not_after", "seq"}
_FAMILY_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
#: #7629 : le bénéficiaire, les cibles et la charte sont OPTIONNELS dans le
#: reçu ; c'est la politique du canon qui décide si leur absence est permise.
#: #7865 : `spend` (facultatif) porte la dimension dépense signée —
#: {max_per_month, max_per_day, providers, purposes} ; sans lui, le grant ne
#: couvre aucune dépense.
#: #10068 : `recipient_domains` (facultatif) borne les destinataires d'une
#: cible `email:` ; absent ou vide = aucune borne.
_STANDING_REQUIRED = frozenset({"connector", "operations", "class", "max_amount",
                                "currency", "until"})
_STANDING_OPTIONAL = frozenset({"beneficiary", "targets", "charter_line",
                                "charter_version", "spend", "recipient_domains"})
_STANDING_KEYS = _STANDING_REQUIRED | _STANDING_OPTIONAL
_SPEND_KEYS = frozenset({"max_per_month", "max_per_day", "providers", "purposes"})
_SPEND_MAX = 64
#: #7631 : `standing.charter` (facultatif, signé) : le cadre de la charte de
#: l'avatar qu'un grant inscrit, {frame, version}
#: #7631 : référence d'accord — l'entrée du journal de conversation (L78) où
#: l'humain a donné son « go » ; facultative, seulement pour une action ou un
#: grant, et signée avec le reste de la demande
_ACCORD_KEYS = frozenset({"agent", "seq"})
_ACCORD_KINDS = ("action", "standing")
_PROOF_FIELDS = {
    "webauthn": (frozenset({"authenticatorData", "clientDataJSON", "signature"}),
                 frozenset({"userHandle"})),
    "ed25519": (frozenset({"signature"}), frozenset()),
    "device-es256": (frozenset({"signature"}), frozenset()),
}


class ReceiptError(ValueError):
    """Reçu, clé ou entrée de registre refusés — toujours avec une raison lisible."""


class DeadlineError(ReceiptError):
    """Échéance dépassée à l'heure RÉELLE de la base, au moment d'écrire.

    Levée par la fonction SQL (`ameesh_receipt_deadlines`, après le dernier
    verrou) : la transaction entière a été annulée. `code` vaut EXPIRED ou
    NOT_YET.
    """

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


#: `ameesh_echeance [code] : raison` (0011_receipts.sql), tel que le rendent
#: les deux pilotes (psql : ligne ERROR ; psycopg : message + CONTEXT, ou
#: CONTEXTE si le serveur parle français)
_DEADLINE_RE = re.compile(
    r"ameesh_echeance \[(expired|iat_future)\] : (.*?)(?:\s+CONTEXTE?\s*:.*)?$", re.S)
#: `ameesh_spend [code] : raison` (0596) — refus de plafond de dépense, stable
_SPEND_RE = re.compile(
    r"ameesh_spend \[(spend_[a-z_]+)\] : (.*?)(?:\s+CONTEXTE?\s*:.*)?$", re.S)


class SpendRefusal(ReceiptError):
    """Un plafond de dépense refuse la réservation, avec un code stable.

    Levée par `ameesh_standing_reserve` (0596) SOUS le verrou du grant : rien
    n'est réservé ni écrit. `code` vaut `spend_daily_cap`,
    `spend_monthly_cap`, `spend_total_cap`, `spend_provider`,
    `spend_purpose`, `spend_currency`, `spend_recurrence`, `spend_amount` ou
    `spend_scope`.
    """

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


def _spend_error(exc: DbError) -> SpendRefusal | None:
    """Le refus de plafond de dépense porté par une erreur SQL, ou None."""
    match = _SPEND_RE.search(str(exc))
    if not match:
        return None
    return SpendRefusal(match.group(1), " ".join(match.group(2).split()))


def _deadline_error(exc: DbError) -> DeadlineError | None:
    """Le refus d'échéance porté par une erreur SQL, ou None."""
    match = _DEADLINE_RE.search(str(exc))
    if not match:
        return None
    return DeadlineError(match.group(1), " ".join(match.group(2).split()))


# --------------------------------------------------------------------------
# encodages
# --------------------------------------------------------------------------

def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(bytes(data)).rstrip(b"=").decode("ascii")


def b64u_decode(text, what: str = "value") -> bytes:
    """base64url sans remplissage, canonique (un seul texte par valeur)."""
    if not isinstance(text, str) or not _B64U_RE.fullmatch(text) or len(text) % 4 == 1:
        raise ReceiptError("%s: unpadded base64url expected" % what)
    try:
        data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ReceiptError("%s: unreadable base64url" % what) from exc
    if b64u_encode(data) != text:
        raise ReceiptError("%s: non-canonical base64url" % what)
    return data


def _b64_lenient(text, what: str) -> bytes:
    """Clé lue dans le canon : base64 ou base64url, remplissage facultatif."""
    if not isinstance(text, str) or not text.strip():
        raise ReceiptError("%s: base64 text expected" % what)
    cleaned = "".join(text.split()).rstrip("=").replace("+", "-").replace("/", "_")
    if not _B64U_RE.fullmatch(cleaned) or len(cleaned) % 4 == 1:
        raise ReceiptError("%s: unreadable base64" % what)
    try:
        return base64.urlsafe_b64decode(cleaned + "=" * (-len(cleaned) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ReceiptError("%s: unreadable base64" % what) from exc


def _int(value, what: str) -> int:
    if type(value) is not int or abs(value) > jcs.MAX_SAFE_INTEGER:
        raise ReceiptError("%s: integer expected (safe range)" % what)
    return value


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


# --------------------------------------------------------------------------
# empreintes
# --------------------------------------------------------------------------

def challenge(request: dict) -> bytes:
    """SHA-256("ameesh-approval/1\\0" ‖ JCS(request)) — 32 octets."""
    try:
        return hashlib.sha256(APPROVAL_DOMAIN + jcs.canonicalize(request)).digest()
    except jcs.JcsError as exc:
        raise ReceiptError("request cannot be canonicalized: %s" % exc) from exc


def mandate_digest(request: dict) -> str:
    """#11711 : « sha256:<hex> » du JCS des champs de `MANDATE_DIGEST_FIELDS`
    (ce que le mandat règle), porté par `summary_digest`."""
    try:
        data = {name: request[name] for name in MANDATE_DIGEST_FIELDS}
        return "sha256:" + hashlib.sha256(jcs.canonicalize(data)).hexdigest()
    except (KeyError, TypeError, jcs.JcsError) as exc:
        raise ReceiptError("mandate cannot be digested: %s" % exc) from exc


def action_digest(fields: dict | None = None, **kwargs) -> str:
    """Empreinte d'une action (spec §7.1), « sha256:<hex> ».

    Exactement les neuf champs de la spec : un champ manquant ou en trop est une
    erreur (une empreinte qui ignorerait un champ ne lierait pas l'approbation à
    ce champ). `amount` et `currency` peuvent valoir None (null en JCS).
    """
    data = dict(fields or {})
    data.update(kwargs)
    missing = set(ACTION_DIGEST_FIELDS) - set(data)
    extra = set(data) - set(ACTION_DIGEST_FIELDS)
    if missing or extra:
        raise ReceiptError("action digest: missing fields %s, extra %s"
                           % (sorted(missing), sorted(extra)))
    if not isinstance(data["args"], dict):
        raise ReceiptError("action digest: args must be a JSON object")
    if data["amount"] is not None:
        if _int(data["amount"], "amount") < 0:
            raise ReceiptError("action digest: negative amount")
    try:
        canonical = jcs.canonicalize(data)
    except jcs.JcsError as exc:
        raise ReceiptError("action digest: %s" % exc) from exc
    return "sha256:" + hashlib.sha256(ACTION_DOMAIN + canonical).hexdigest()


# --------------------------------------------------------------------------
# politique, verdict
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Policy:
    """Ce que le vérificateur exige.

    `rp_id` et `origins` sont obligatoires pour la façade WebAuthn (une origine
    exacte, ex. « https://approve.example.org »). `level='eleve'` exige un
    authentificateur enrôlé au niveau élevé et, en WebAuthn, BE=0.
    `canon_commit`, s'il est posé, exige que la ligne du registre vienne de ce
    commit du canon.
    `canon` (L44, 0031) : le canon de l'objet approuvé — '' pour le canon par
    défaut, l'identifiant du canon sinon. Seuls les authentificateurs déclarés
    par CE canon sont admis ; un authentificateur d'un autre canon ne vaut
    jamais ici (refus `canon_ref`).
    """

    rp_id: str = ""
    origins: tuple = ()
    allow_facades: frozenset = HUMAN_FACADES
    level: str = "standard"
    clock_skew: int = DEFAULT_CLOCK_SKEW
    max_ttl: int = DEFAULT_MAX_TTL
    max_standing: int = DEFAULT_MAX_STANDING
    canon_commit: str = ""
    canon: str = ""

    def __post_init__(self):
        origins = (self.origins,) if isinstance(self.origins, str) else tuple(self.origins or ())
        object.__setattr__(self, "origins", origins)
        object.__setattr__(self, "allow_facades", frozenset(self.allow_facades or ()))
        unknown = self.allow_facades - set(FACADES)
        if unknown:
            raise ReceiptError("unknown facades in the policy: %s" % sorted(unknown))
        if self.level not in LEVELS:
            raise ReceiptError("unknown level: %r (%s)" % (self.level, ", ".join(LEVELS)))
        if self.canon_commit and not _COMMIT_RE.fullmatch(self.canon_commit):
            raise ReceiptError("canon_commit: hexadecimal commit SHA expected")
        if self.canon is None:
            object.__setattr__(self, "canon", "")
        if not isinstance(self.canon, str) or self.canon != self.canon.strip():
            raise ReceiptError("canon: canon identifier (text) expected, '' = default "
                               "canon")


@dataclass(frozen=True)
class ReceiptVerdict:
    """Résultat d'une vérification, à la manière d'`authority.Verdict`.

    `ok` : tout est vérifié (et le nonce consommé si on l'a demandé). `code`
    est stable (constantes du module) ; `reason` est lisible.
    """

    ok: bool
    code: str
    reason: str
    kind: str = ""
    approver: str = ""
    facade: str = ""
    credential_id: str = ""
    authenticator_id: int = 0
    level: str = ""
    decision: str = ""
    action_id: str = ""
    digest: str = ""
    login_id: str = ""
    attach_id: str = ""
    #: #11667 : la décision ameesh dont le reçu signe la réponse (0 sinon)
    decision_id: int = 0
    nonce: str = ""
    challenge: str = ""
    iat: int = 0
    exp: int = 0
    standing: dict | None = None
    flags: dict = field(default_factory=dict)
    consumed: bool = False
    #: #7631 : l'entrée de journal citée ({agent, seq}), vérifiée ; None sans accord
    accord: dict | None = None
    #: #7631 : vrai si le reçu n'est admis que par l'accord journalisé (clé
    #: fichier sur un hôte d'agents, opération nommée par le canon)
    file_key: bool = False

    def __bool__(self) -> bool:
        return self.ok

    @property
    def authority(self) -> bool:
        """Approbation humaine prouvée (décision `approve`)."""
        return self.ok and self.decision == "approve"

    def short(self) -> str:
        if self.ok:
            return "receipt valid: %s by %s (%s)" % (self.decision, self.approver, self.facade)
        return self.reason

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class Receipt:
    """Un reçu dont la FORME est valide (rien n'est encore vérifié)."""

    document: dict
    request: dict
    kind: str
    facade: str
    credential_id: str
    proof: dict
    proof_bytes: dict
    challenge: bytes


# --------------------------------------------------------------------------
# forme
# --------------------------------------------------------------------------

def _check_spend(spend, max_amount: int, currency: str | None) -> None:
    """#7865 : la dimension dépense signée — bornes, périmètre, devise.

    La politique du canon décide si elle est PERMISE (règle de dépense) ;
    cette fonction ne juge que sa FORME, comme le reste du reçu. Une dépense
    a besoin d'une devise et d'un plafond total non nul : elle est de
    l'argent, pas un compteur abstrait.
    """
    if not isinstance(spend, dict) or set(spend) != _SPEND_KEYS:
        raise ReceiptError("standing.spend: {max_per_month, max_per_day, providers, "
                           "purposes} expected")
    month = _int(spend["max_per_month"], "standing.spend.max_per_month")
    day = _int(spend["max_per_day"], "standing.spend.max_per_day")
    if month <= 0:
        raise ReceiptError("standing.spend.max_per_month: integer > 0 expected")
    if day > month:
        raise ReceiptError("standing.spend.max_per_day: at most max_per_month expected")
    if max_amount <= 0:
        raise ReceiptError("standing.spend: a non-zero max_amount (total cap) is required")
    if currency is None:
        raise ReceiptError("standing.spend: a currency is required")
    if month > max_amount:
        raise ReceiptError("standing.spend.max_per_month: above max_amount (%d)" % max_amount)
    for name in ("providers", "purposes"):
        values = spend[name]
        if (not isinstance(values, list) or not values or len(values) > _SPEND_MAX
                or any(not isinstance(item, str) or not _IDENT_RE.fullmatch(item)
                       for item in values)
                or len(set(values)) != len(values)):
            raise ReceiptError("standing.spend.%s: non-empty list of at most %d distinct "
                               "identifiers expected" % (name, _SPEND_MAX))


def _check_standing(standing, iat: int) -> None:
    if not isinstance(standing, dict):
        raise ReceiptError("standing: object expected")
    keys = set(standing)
    missing = _STANDING_REQUIRED - keys
    extra = keys - (_STANDING_KEYS | {"charter"})
    if missing or extra:
        raise ReceiptError("standing: missing fields %s, extra %s"
                           % (sorted(missing), sorted(extra)))
    if "charter" in standing:
        charter = standing["charter"]
        if (not isinstance(charter, dict) or set(charter) != {"frame", "version"}
                or not all(isinstance(charter[k], str) and _IDENT_RE.fullmatch(charter[k])
                           for k in ("frame", "version"))):
            raise ReceiptError("standing.charter: {frame, version} expected (identifiers)")
    if not isinstance(standing["connector"], str) or not _IDENT_RE.fullmatch(standing["connector"]):
        raise ReceiptError("standing.connector invalide")
    operations = standing["operations"]
    if (not isinstance(operations, list) or not operations or len(operations) > 64
            or any(not isinstance(op, str) or not _IDENT_RE.fullmatch(op) for op in operations)
            or len(set(operations)) != len(operations)):
        raise ReceiptError("standing.operations: non-empty list of distinct operations expected")
    if standing["class"] not in ACTION_CLASSES:
        raise ReceiptError("standing.class unknown: %r" % (standing["class"],))
    if _int(standing["max_amount"], "standing.max_amount") < 0:
        raise ReceiptError("standing.max_amount is negative")
    currency = standing["currency"]
    if currency is not None and (not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency)):
        raise ReceiptError("standing.currency: ISO 4217 code (3 capitals) or null expected")
    if standing["max_amount"] > 0 and currency is None:
        raise ReceiptError("standing: a non-zero cap requires a currency")
    if _int(standing["until"], "standing.until") <= iat:
        raise ReceiptError("standing.until must be after iat")
    # #7629 : le bénéficiaire nommé (« agent:<nom> ») ou « avatar » (l'avatar
    # de l'approbateur et ses clones, résolu à l'enregistrement). Absent = pas
    # de bénéficiaire : la politique du canon seule peut l'autoriser.
    beneficiary = standing.get("beneficiary")
    if beneficiary is not None:
        if not isinstance(beneficiary, str):
            raise ReceiptError("standing.beneficiary: \"agent:<id>\" or \"avatar\" expected")
        if beneficiary != "avatar" and not _AGENT_RE.fullmatch(beneficiary):
            raise ReceiptError("standing.beneficiary: \"agent:<id>\" or \"avatar\" expected")
    targets = standing.get("targets")
    if targets is not None:
        if (not isinstance(targets, list) or len(targets) > _TARGETS_MAX
                or any(not isinstance(pattern, str) for pattern in targets)
                or len(set(targets)) != len(targets)):
            raise ReceiptError("standing.targets: list of at most %d distinct patterns expected"
                               % _TARGETS_MAX)
        for pattern in targets:
            if (not pattern or len(pattern) > _TARGET_MAX
                    or any(ord(char) < 32 or ord(char) == 127 for char in pattern)):
                raise ReceiptError("standing.targets: printable patterns of 1 to %d "
                                   "characters expected" % _TARGET_MAX)
    # #10068 : la contrainte de destinataires ne vaut que pour une cible
    # `email:` ; un motif `targets` non e-mail la contredirait, donc le grant
    # est refusé à l'enregistrement. Sans `targets`, il est accepté mais ne
    # couvre jamais une cible non e-mail (la couverture échoue fermée).
    domains = standing.get("recipient_domains")
    if domains is not None:
        if (not isinstance(domains, list) or len(domains) > _RECIPIENT_DOMAINS_MAX
                or any(not isinstance(domain, str) for domain in domains)
                or len({domain.lower() for domain in domains}) != len(domains)):
            raise ReceiptError(
                "standing.recipient_domains: list of at most %d distinct domains expected"
                % _RECIPIENT_DOMAINS_MAX)
        for domain in domains:
            if (not domain or len(domain) > _RECIPIENT_DOMAIN_MAX
                    or not _RECIPIENT_DOMAIN_RE.fullmatch(domain.lower())):
                raise ReceiptError(
                    "standing.recipient_domains: exact domains expected (letters, digits, "
                    "hyphens and dots; no wildcard, @, comma nor space)")
        if any(not pattern.startswith("email:") for pattern in (targets or [])):
            raise ReceiptError(
                "standing.recipient_domains: a grant bounded by recipient domains may "
                "only carry \"email:\" target patterns")
    charter_line = standing.get("charter_line")
    if charter_line is not None:
        if not isinstance(charter_line, str) or len(charter_line) > _CHARTER_LINE_MAX:
            raise ReceiptError("standing.charter_line: text of at most %d characters expected"
                               % _CHARTER_LINE_MAX)
    charter_version = standing.get("charter_version")
    if charter_version is not None:
        if not isinstance(charter_version, str) or len(charter_version) > _CHARTER_VERSION_MAX:
            raise ReceiptError("standing.charter_version: text of at most %d characters expected"
                               % _CHARTER_VERSION_MAX)
    # #7865 : dimension dépense (facultative, signée avec le reste du grant)
    if standing.get("spend") is not None:
        _check_spend(standing["spend"], standing["max_amount"], currency)


def check_request(request) -> str:
    """Valide la forme d'une demande ; renvoie sa nature
    (`action` | `standing` | `login` | `attach` | `decision` | `mandate`)."""
    if not isinstance(request, dict):
        raise ReceiptError("request: object expected")
    keys = set(request)
    if "standing" in keys:
        kind = "standing"
    elif "login_id" in keys:
        kind = "login"
    elif "attach_id" in keys:
        kind = "attach"
    elif "decision_id" in keys:
        kind = "decision"
    elif "seq" in keys:
        kind = "mandate"
    else:
        kind = "action"
    expected = {"standing": _STANDING_FIELDS, "login": _LOGIN_FIELDS,
                "attach": _ATTACH_FIELDS, "decision": _DECISION_FIELDS,
                "mandate": _MANDATE_FIELDS, "action": _ACTION_FIELDS}[kind]
    if "accord" in keys and kind in _ACCORD_KINDS:
        expected = expected | {"accord"}
    if keys != expected:
        raise ReceiptError("request (%s): missing fields %s, extra %s"
                           % (kind, sorted(expected - keys), sorted(keys - expected)))
    if type(request["v"]) is not int or request["v"] != REQUEST_VERSION:
        raise ReceiptError("request.v: %d expected" % REQUEST_VERSION)
    if not isinstance(request["approver"], str) or not _HUMAN_RE.fullmatch(request["approver"]):
        raise ReceiptError("request.approver: \"human:<id>\" expected (an agent never approves)")
    if kind == "login":
        if request["decision"] not in LOGIN_DECISIONS:
            raise ReceiptError("request.decision (login): view, done or cancel expected")
    elif kind in ("decision", "mandate"):
        # #11667 : le choix est dans `option` et dans l'empreinte ; le reçu
        # dit seulement que l'owner approuve CETTE réponse
        if request["decision"] != "approve":
            raise ReceiptError("request.decision (%s): approve expected (the choice "
                               "is signed in the request)" % kind)
    elif request["decision"] not in DECISIONS:
        raise ReceiptError("request.decision: approve or deny")
    if not isinstance(request["summary_digest"], str) or not _DIGEST_RE.fullmatch(request["summary_digest"]):
        raise ReceiptError("request.summary_digest: \"sha256:<hex>\" expected")
    if not isinstance(request["requested_by"], str) or not _MEMBER_RE.fullmatch(request["requested_by"]):
        raise ReceiptError("request.requested_by: \"agent:<id>\" or \"human:<id>\" expected")
    nonce = b64u_decode(request["nonce"], "request.nonce")
    if not 16 <= len(nonce) <= 64:
        raise ReceiptError("request.nonce: at least 128 bits (16 to 64 bytes)")
    iat = _int(request["iat"], "request.iat")
    exp = _int(request["exp"], "request.exp")
    if exp <= iat:
        raise ReceiptError("request.exp must be after iat")
    if kind == "action":
        if not isinstance(request["action_id"], str) or not _ACTION_ID_RE.fullmatch(request["action_id"]):
            raise ReceiptError("request.action_id: \"act_\" + 26 characters expected")
        if not isinstance(request["digest"], str) or not _DIGEST_RE.fullmatch(request["digest"]):
            raise ReceiptError("request.digest: \"sha256:<hex>\" expected")
    elif kind == "login":
        if not isinstance(request["login_id"], str) or not _LOGIN_ID_RE.fullmatch(request["login_id"]):
            raise ReceiptError("request.login_id: \"lgn_\" + 26 characters expected")
        for name in ("host", "provider"):
            value = request[name]
            pattern = _LOGIN_HOST_RE if name == "host" else _IDENT_RE
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise ReceiptError("request.%s: enrolled identifier expected" % name)
        for name in ("account", "scope"):
            value = request[name]
            pattern = _LOGIN_ACCOUNT_RE if name == "account" else _LOGIN_SCOPE_RE
            if not isinstance(value, str) or (value and not pattern.fullmatch(value)):
                raise ReceiptError("request.%s: identifier expected (empty allowed)" % name)
    elif kind == "attach":
        if not isinstance(request["attach_id"], str) or not _ATTACH_ID_RE.fullmatch(
                request["attach_id"]):
            raise ReceiptError("request.attach_id: \"att_\" + 26 characters expected")
        if not isinstance(request["agent"], str) or not _IDENT_RE.fullmatch(request["agent"]):
            raise ReceiptError("request.agent: agent name expected")
        if not isinstance(request["host"], str) or not _LOGIN_HOST_RE.fullmatch(request["host"]):
            raise ReceiptError("request.host: host name expected")
        tenant = request["tenant"]
        if not isinstance(tenant, str) or (tenant and not _IDENT_RE.fullmatch(tenant)):
            raise ReceiptError("request.tenant: identifier expected (empty on a dedicated "
                               "host)")
        device = request["device_key"]
        if not isinstance(device, str) or not _CREDENTIAL_RE.fullmatch(device):
            raise ReceiptError("request.device_key: device credential_id expected")
    elif kind == "decision":
        decision_id = request["decision_id"]
        if type(decision_id) is not int or decision_id <= 0:
            raise ReceiptError("request.decision_id: positive decision number expected")
        if not isinstance(request["digest"], str) or not _DIGEST_RE.fullmatch(request["digest"]):
            raise ReceiptError("request.digest: \"sha256:<hex>\" expected")
        if not _same(request["summary_digest"], request["digest"]):
            raise ReceiptError("request.summary_digest: the answer digest expected")
        option = request["option"]
        if option is not None and (not isinstance(option, str)
                                   or not _OPTION_KEY_RE.fullmatch(option)):
            raise ReceiptError("request.option: option key or null (free answer) expected")
        if exp - iat > DECISION_MAX_TTL:
            raise ReceiptError("request (decision): validity of at most %d s"
                               % DECISION_MAX_TTL)
    elif kind == "mandate":
        _check_mandate(request, iat, exp)
    else:
        _check_standing(request["standing"], iat)
    if "accord" in request:
        _check_accord(request["accord"])
    return kind


def _check_mandate(request: dict, iat: int, exp: int) -> None:
    """#11711 : forme d'un mandat (les familles sont bornées par le canon à
    l'application, `mandates.apply`, pas ici)."""
    if request["state"] not in MANDATE_STATES:
        raise ReceiptError("request.state: %s expected" % " or ".join(MANDATE_STATES))
    families = request["families"]
    if (not isinstance(families, list) or len(families) > 32
            or any(not isinstance(f, str) or not _FAMILY_RE.fullmatch(f) for f in families)
            or len(set(families)) != len(families)):
        raise ReceiptError("request.families: list of distinct family names expected")
    seq = request["seq"]
    if type(seq) is not int or not 0 < seq < 2 ** 62:
        raise ReceiptError("request.seq: positive sequence expected")
    not_after = request["not_after"]
    if not_after is not None and (type(not_after) is not int or not_after <= iat):
        raise ReceiptError("request.not_after: epoch after iat, or null expected")
    if request["requested_by"] != request["approver"]:
        raise ReceiptError("request.requested_by: the approver himself expected (a mandate "
                           "is set by its approver only)")
    if not _same(request["summary_digest"], mandate_digest(request)):
        raise ReceiptError("request.summary_digest: mandate_digest(request) expected")
    if exp - iat > MANDATE_MAX_TTL:
        raise ReceiptError("request (mandate): validity of at most %d s" % MANDATE_MAX_TTL)


def _check_accord(accord) -> None:
    if not isinstance(accord, dict) or set(accord) != _ACCORD_KEYS:
        raise ReceiptError("request.accord: {agent, seq} expected")
    if not isinstance(accord["agent"], str) or not _IDENT_RE.fullmatch(accord["agent"]):
        raise ReceiptError("request.accord.agent: agent name expected")
    if _int(accord["seq"], "request.accord.seq") <= 0:
        raise ReceiptError("request.accord.seq: positive sequence expected")


def parse_receipt(data) -> Receipt:
    """Lit un reçu (dict, ou texte JSON strict) et en valide la forme."""
    if isinstance(data, (str, bytes, bytearray)):
        try:
            data = jcs.loads(data)
        except jcs.JcsError as exc:
            raise ReceiptError("unreadable receipt: %s" % exc) from exc
    if not isinstance(data, dict):
        raise ReceiptError("receipt: JSON object expected")
    keys = set(data)
    if keys != _RECEIPT_FIELDS:
        raise ReceiptError("receipt: missing fields %s, extra %s"
                           % (sorted(_RECEIPT_FIELDS - keys), sorted(keys - _RECEIPT_FIELDS)))
    if data["v"] != RECEIPT_VERSION:
        raise ReceiptError("receipt: version %r expected" % RECEIPT_VERSION)
    facade = data["facade"]
    if facade not in FACADES:
        raise ReceiptError("receipt: unknown facade %r" % (facade,))
    credential_id = data["credential_id"]
    if not isinstance(credential_id, str) or not _CREDENTIAL_RE.fullmatch(credential_id):
        raise ReceiptError("receipt: invalid credential_id")
    kind = check_request(data["request"])
    proof = data["proof"]
    if not isinstance(proof, dict):
        raise ReceiptError("receipt: proof must be an object")
    required, optional = _PROOF_FIELDS[facade]
    keys = set(proof)
    if not required <= keys or keys - required - optional:
        raise ReceiptError("proof (%s): expected fields %s" % (facade, sorted(required | optional)))
    proof_bytes = {name: b64u_decode(proof[name], "proof.%s" % name) for name in sorted(keys)}
    try:
        jcs.dumps(data)  # tout le reçu doit être du JSON canonisable (il est archivé en JCS)
    except jcs.JcsError as exc:
        raise ReceiptError("receipt cannot be canonicalized: %s" % exc) from exc
    return Receipt(
        document=data, request=data["request"], kind=kind, facade=facade,
        credential_id=credential_id, proof=proof, proof_bytes=proof_bytes,
        challenge=challenge(data["request"]),
    )


# --------------------------------------------------------------------------
# clés
# --------------------------------------------------------------------------

def parse_public_key(facade: str, blob: bytes) -> cose.PublicKey:
    """Clé enregistrée → clé prête à vérifier, selon la façade.

    * webauthn : COSE_Key (ES256/P-256 ou EdDSA/Ed25519) ;
    * ed25519 : 32 octets bruts, ou COSE_Key OKP ;
    * device-es256 : point SEC1 (65 octets 04…, 33 octets 02/03…), ou COSE_Key EC2.
    """
    blob = bytes(blob)
    try:
        if facade == "webauthn":
            return cose.parse_cose_key(blob)
        if facade == "ed25519":
            key = cose.ed25519_key(blob) if len(blob) == 32 else cose.parse_cose_key(blob)
            if key.alg != "EdDSA":
                raise ReceiptError("ed25519 facade: Ed25519 key expected")
            return key
        if facade == "device-es256":
            if (len(blob) == 65 and blob[0] == 0x04) or (len(blob) == 33 and blob[0] in (2, 3)):
                return cose.es256_key(p256.decode_point(blob))
            key = cose.parse_cose_key(blob)
            if key.alg != "ES256":
                raise ReceiptError("device-es256 facade: ES256 key expected")
            return key
    except (cose.CborError, p256.P256Error) as exc:
        raise ReceiptError("invalid %s public key: %s" % (facade, exc)) from exc
    raise ReceiptError("unknown facade: %r" % (facade,))


# --------------------------------------------------------------------------
# registre des authentificateurs (lecture)
# --------------------------------------------------------------------------

def list_authenticators(db: Db, *, approver: str | None = None,
                        include_revoked: bool = False, canon: str | None = None) -> list[dict]:
    """Le registre ; `canon` (L44) : les lignes d'un seul canon ('' = canon
    par défaut), None : tous les canons."""
    return storage.of(db).authenticators.registered(approver=approver,
                                                    include_revoked=include_revoked,
                                                    canon=canon)


def canon_label(canon: str | None) -> str:
    """Nom lisible d'un canon du registre ('' : le canon par défaut)."""
    return "canon %s" % canon if canon else "default canon"


def mismatched_authenticators(db: Db, expected, *, include_revoked: bool = False) -> list[dict]:
    """Authentificateurs dont la référence au canon n'est pas celle attendue.

    `expected` : un SHA de commit (chaque ligne doit venir de ce commit), ou un
    dict {(approver, facade, credential_id): canon_ref}. Une ligne ajoutée en
    base hors synchronisation, ou restée d'un ancien canon, ressort ici.
    """
    rows = list_authenticators(db, include_revoked=include_revoked)
    if isinstance(expected, str):
        if not _COMMIT_RE.fullmatch(expected):
            raise ReceiptError("commit expected: hexadecimal SHA (40 or 64 characters)")
        return [row for row in rows if not (row.get("canon_ref") or "").endswith("@" + expected)]
    mapping = dict(expected)
    out = []
    for row in rows:
        key = (row["approver"], row["facade"], row["credential_id"])
        if mapping.get(key) != row.get("canon_ref"):
            out.append(row)
    return out


def _find_authenticator(db: Db, approver: str, facade: str, credential_id: str,
                        canon: str = "") -> tuple[dict | None, str, str]:
    """La ligne ACTIVE de (approbateur, façade, credential) déclarée par
    `canon` (L44 : jamais celle d'un autre canon), ou (None, code, raison)."""
    everywhere = storage.of(db).authenticators.for_approver(approver)
    rows = [row for row in everywhere if (row.get("canon") or "") == canon]
    elsewhere = [row for row in everywhere if (row.get("canon") or "") != canon
                 and row["facade"] == facade and row["credential_id"] == credential_id
                 and row.get("revoked_ts") is None]
    foreign = (None, CANON, (
        "authenticator %s/%s of %s declared by the %s, not by the %s of the approved "
        "object: an authenticator is only valid for its own canon"
        % (facade, credential_id[:16], approver,
           canon_label(elsewhere[0].get("canon")), canon_label(canon)))) if elsewhere else None
    if not rows:
        if foreign:
            return foreign
        return None, UNKNOWN_APPROVER, (
            "approver %s unknown to the trust registry of the %s (no authenticator)"
            % (approver, canon_label(canon)))
    matching = [row for row in rows
                if row["facade"] == facade and row["credential_id"] == credential_id]
    live = [row for row in matching if row.get("revoked_ts") is None]
    if live:
        return live[0], "", ""
    if matching:
        return None, REVOKED, "authenticator %s/%s of %s revoked" % (
            facade, credential_id[:16], approver)
    if foreign:
        return foreign
    other = storage.of(db).authenticators.active_holders(facade, credential_id, canon)
    if other:
        return None, FOREIGN_AUTHENTICATOR, (
            "credential %s/%s is not enrolled for %s (it belongs to another approver)"
            % (facade, credential_id[:16], approver))
    return None, UNKNOWN_AUTHENTICATOR, "no authenticator %s/%s enrolled for %s" % (
        facade, credential_id[:16], approver)


def active_authenticator(db: Db, approver: str, facade: str, credential_id: str,
                         canon: str = "") -> tuple[dict | None, str, str]:
    """La ligne ACTIVE de (approbateur, façade, credential) déclarée par
    `canon`, ou (None, code, raison) — mêmes règles que pour un reçu (#7119 :
    la clé d'appareil d'un grant d'attach)."""
    return _find_authenticator(db, approver, facade, credential_id, canon)


# --------------------------------------------------------------------------
# vérification
# --------------------------------------------------------------------------

def _verify_webauthn(parsed: Receipt, key: cose.PublicKey, policy: Policy,
                     enrolled_level: str) -> tuple[str, str, dict]:
    if not policy.rp_id or not policy.origins:
        return POLICY, "incomplete WebAuthn policy: rp_id and allowed origins required", {}
    auth_data = parsed.proof_bytes["authenticatorData"]
    client_json = parsed.proof_bytes["clientDataJSON"]
    signature = parsed.proof_bytes["signature"]

    try:
        client = jcs.loads(client_json)
    except jcs.JcsError as exc:
        return CLIENT_DATA, "unreadable clientDataJSON: %s" % exc, {}
    if not isinstance(client, dict):
        return CLIENT_DATA, "clientDataJSON: object expected", {}
    if client.get("type") != "webauthn.get":
        return CLIENT_TYPE, "clientDataJSON.type %r: \"webauthn.get\" expected" % (
            client.get("type"),), {}
    try:
        signed_challenge = b64u_decode(client.get("challenge"), "clientDataJSON.challenge")
    except ReceiptError as exc:
        return CHALLENGE, str(exc), {}
    if not hmac.compare_digest(signed_challenge, parsed.challenge):
        return CHALLENGE, "the signed challenge is not the one of this request", {}
    origin = client.get("origin")
    if not isinstance(origin, str) or origin not in policy.origins:
        return ORIGIN, "origin %r not allowed" % (origin,), {}
    if "crossOrigin" in client and client["crossOrigin"] is not False:
        return CROSS_ORIGIN, "clientDataJSON.crossOrigin must be false or absent", {}
    if "topOrigin" in client:
        return CROSS_ORIGIN, "clientDataJSON.topOrigin present: cross-origin context rejected", {}

    if len(auth_data) < 37:
        return AUTH_DATA, "authenticatorData too short", {}
    flags = auth_data[32]
    info = {
        "up": bool(flags & FLAG_UP), "uv": bool(flags & FLAG_UV),
        "be": bool(flags & FLAG_BE), "bs": bool(flags & FLAG_BS),
        "sign_count": int.from_bytes(auth_data[33:37], "big"),
    }
    expected_rp = hashlib.sha256(policy.rp_id.encode("utf-8")).digest()
    if not hmac.compare_digest(auth_data[:32], expected_rp):
        return RP_ID, "rpIdHash differs from SHA-256(%s)" % policy.rp_id, info
    if flags & FLAG_AT:
        return AUTH_DATA, "attestation data in an assertion (AT=1)", info
    if info["bs"] and not info["be"]:
        return AUTH_DATA, "inconsistent flags: BS=1 without BE", info
    if flags & FLAG_ED:
        try:
            extensions, _end = cose.decode(auth_data, 37)
        except cose.CborError as exc:
            return AUTH_DATA, "unreadable extensions: %s" % exc, info
        if not isinstance(extensions, dict):
            return AUTH_DATA, "extensions: CBOR map expected", info
    elif len(auth_data) != 37:
        return AUTH_DATA, "authenticatorData: trailing bytes", info
    if not info["up"]:
        return USER_PRESENCE, "user presence not attested (UP=0)", info
    if not info["uv"]:
        return USER_VERIFICATION, "user not verified (UV=0)", info
    if info["be"] and (policy.level == "eleve" or enrolled_level == "eleve"):
        return BACKUP, "syncable credential (BE=1) rejected at high level", info
    signed = auth_data + hashlib.sha256(client_json).digest()
    if not key.verify(signed, signature):
        return SIGNATURE, "signature %s invalide" % key.alg, info
    return "", "", info


def _verify(db: Db, receipt, policy: Policy | None, *, kind: str | None,
            expected_digest: str | None, expected_action_id: str | None,
            expected_login: dict | None, expect_decision: str | None,
            consume_by: str | None, now: float | None,
            expected_attach: dict | None = None,
            expected_operation: str | None = None,
            expected_decision: dict | None = None) -> tuple[ReceiptVerdict, Receipt | None]:
    policy = policy or Policy()
    moment = time.time() if now is None else float(now)
    ctx: dict = {}

    def refuse(code: str, reason: str) -> tuple[ReceiptVerdict, Receipt | None]:
        return ReceiptVerdict(False, code, reason, **ctx), None

    try:
        parsed = parse_receipt(receipt)
    except ReceiptError as exc:
        return refuse(FORMAT, str(exc))
    request = parsed.request
    ctx.update(
        kind=parsed.kind, approver=request["approver"], facade=parsed.facade,
        credential_id=parsed.credential_id, decision=request["decision"],
        action_id=request.get("action_id", ""), digest=request.get("digest", ""),
        login_id=request.get("login_id", ""), attach_id=request.get("attach_id", ""),
        decision_id=request.get("decision_id", 0), nonce=request["nonce"], challenge=parsed.challenge.hex(),
        iat=request["iat"], exp=request["exp"], standing=request.get("standing"),
    )

    # 1. façade, nature, liaison — #7631 : une clé fichier (ed25519) hors de
    #    la politique n'est admise que sous accord journalisé, pour les
    #    opérations que le canon nomme sur CET authentificateur (étape 3 bis)
    accord = request.get("accord")
    file_key = (parsed.facade == "ed25519" and accord is not None
                and parsed.facade not in policy.allow_facades)
    if parsed.facade not in policy.allow_facades and not file_key:
        return refuse(FACADE, "facade %s not accepted for this authority (accepted: %s)%s"
                      % (parsed.facade, ", ".join(sorted(policy.allow_facades)) or "none",
                         "; a file-key receipt must cite the accord (journal entry)"
                         if parsed.facade == "ed25519" else ""))
    if kind is not None and parsed.kind != kind:
        return refuse(KIND, "receipt of kind %s, %s expected" % (parsed.kind, kind))
    if parsed.kind == "decision" and parsed.facade != DECISION_FACADE:
        # #11667 : une réponse de décision n'est signée que par la clé
        # d'appareil (device-es256, decision-sign) ; la clé owner du PC signe
        # par `ameesh decide --key` (mesh_approvals), jamais par un reçu
        return refuse(FACADE, "a decision receipt is signed by a %s device key only, not %s"
                      % (DECISION_FACADE, parsed.facade))
    if parsed.kind == "mandate":
        # #11711 : un mandat n'est signé que par la clé d'appareil, et ne lie
        # rien d'autre que son propre contenu (seq, état, familles)
        if parsed.facade != MANDATE_FACADE:
            return refuse(FACADE, "a mandate receipt is signed by a %s device key only, "
                          "not %s" % (MANDATE_FACADE, parsed.facade))
        if (expected_decision is not None or expected_digest is not None
                or expected_action_id is not None or expected_login is not None
                or expected_attach is not None):
            return refuse(KIND, "a mandate receipt binds only its own content")
        if expected_operation not in (None, _decision_device.OPERATION_MANDATE):
            return refuse(OPERATION, "a mandate receipt is checked against %s only"
                          % _decision_device.OPERATION_MANDATE)
    if expected_decision is not None:
        if parsed.kind != "decision":
            return refuse(KIND, "expected_decision given for a receipt of kind %s"
                          % parsed.kind)
        if not isinstance(expected_decision, dict) or set(expected_decision) != set(
                DECISION_BINDING_FIELDS):
            return refuse(FORMAT, "expected_decision: %s expected"
                          % list(DECISION_BINDING_FIELDS))
        for name in DECISION_BINDING_FIELDS:
            expected, actual = expected_decision[name], request[name]
            if name == "decision_id":
                same = type(expected) is int and expected == actual
            elif expected is None or actual is None:
                same = expected is None and actual is None
            else:
                same = isinstance(expected, str) and _same(expected, actual)
            if not same:
                return refuse(DIGEST_MISMATCH if name == "digest" else DECISION_MISMATCH,
                              "the receipt signs %s %r, not %r" % (name, actual, expected))
    elif parsed.kind == "decision" and (expected_digest is not None
                                        or expected_action_id is not None
                                        or expected_login is not None
                                        or expected_attach is not None):
        return refuse(KIND, "a decision receipt is bound by expected_decision (decision, "
                            "answer digest, option, requester), not by an action")
    if parsed.kind == "standing" and consume_by:
        return refuse(KIND, "a standing receipt is consumed by registering the grant "
                            "(register_standing), not here")
    if expected_login is not None:
        if parsed.kind != "login":
            return refuse(KIND, "expected_login given for a receipt of kind %s"
                          % parsed.kind)
        if not isinstance(expected_login, dict) or not expected_login:
            return refuse(FORMAT, "expected_login: non-empty object expected")
        unknown = sorted(set(expected_login) - set(LOGIN_BINDING_FIELDS))
        if unknown:
            return refuse(FORMAT, "expected_login: unknown fields %s" % unknown)
        for name in sorted(expected_login):
            expected = expected_login[name]
            if name == "exp":
                if type(expected) is not int or request["exp"] != expected:
                    return refuse(LOGIN_MISMATCH, "the challenge expires at %s, not at %r"
                                  % (request["exp"], expected))
                continue
            actual = request.get(name, "")
            if not isinstance(expected, str) or not _same(expected, actual):
                return refuse(LOGIN_MISMATCH, "the challenge is for %s %r, not %r"
                              % (name, actual, expected))
    elif parsed.kind == "login" and (expected_digest is not None
                                     or expected_action_id is not None):
        return refuse(KIND, "a login receipt is bound by expected_login (host, provider, "
                            "account, expiry), not by an action digest")
    if expected_attach is not None:
        if parsed.kind != "attach":
            return refuse(KIND, "expected_attach given for a receipt of kind %s"
                          % parsed.kind)
        if not isinstance(expected_attach, dict) or not expected_attach:
            return refuse(FORMAT, "expected_attach: non-empty object expected")
        unknown = sorted(set(expected_attach) - set(ATTACH_BINDING_FIELDS))
        if unknown:
            return refuse(FORMAT, "expected_attach: unknown fields %s" % unknown)
        for name in sorted(expected_attach):
            expected = expected_attach[name]
            if name == "exp":
                if type(expected) is not int or request["exp"] != expected:
                    return refuse(ATTACH_MISMATCH, "the grant expires at %s, not at %r"
                                  % (request["exp"], expected))
                continue
            actual = request.get(name, "")
            if not isinstance(expected, str) or not _same(expected, actual):
                return refuse(ATTACH_MISMATCH, "the grant is for %s %r, not %r"
                              % (name, actual, expected))
    elif parsed.kind == "attach" and (expected_digest is not None
                                      or expected_action_id is not None
                                      or expected_login is not None):
        return refuse(KIND, "an attach receipt is bound by expected_attach (agent, host, "
                            "tenant, device), not by an action or a login challenge")
    if consume_by:
        if parsed.kind == "mandate":
            pass  # #11711 : le contenu signé EST ce qui est appliqué
        elif parsed.kind == "decision":
            if expected_decision is None:
                return refuse(UNBOUND, "consuming a decision receipt requires "
                                       "expected_decision recomputed from the current "
                                       "decision (otherwise it would answer any decision)")
        elif parsed.kind == "attach":
            required = set(ATTACH_BINDING_FIELDS)
            if not isinstance(expected_attach, dict) or set(expected_attach) != required:
                return refuse(UNBOUND, "consuming an attach receipt requires expected_attach "
                                       "with %s (otherwise it would open any session)"
                              % sorted(required))
        elif parsed.kind == "login":
            required = {"login_id", "host", "provider", "account", "exp"}
            if not isinstance(expected_login, dict) or not required <= set(expected_login):
                return refuse(UNBOUND, "consuming a login receipt requires expected_login "
                                       "with %s (otherwise it would authorize any challenge)"
                              % sorted(required))
        elif expected_digest is None or expected_action_id is None:
            return refuse(UNBOUND, "consuming a receipt requires the expected digest and "
                                   "action_id (otherwise it would authorize any action)")
    if expected_action_id is not None and request.get("action_id") != expected_action_id:
        return refuse(ACTION_MISMATCH, "the receipt is for %s, not for %s"
                      % (request.get("action_id") or "a grant", expected_action_id))
    if expected_digest is not None and not _same(expected_digest, request.get("digest") or ""):
        return refuse(DIGEST_MISMATCH, "the approved digest is not the action's digest")
    if expect_decision is not None and request["decision"] != expect_decision:
        return refuse(DECISION, "decision %s, %s expected" % (request["decision"], expect_decision))

    # 2. temps
    iat, exp = request["iat"], request["exp"]
    if exp <= moment:
        return refuse(EXPIRED, "receipt expired (%s)" % time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(exp)))
    if iat > moment + policy.clock_skew:
        return refuse(NOT_YET, "iat in the future (beyond %d s of tolerance)" % policy.clock_skew)
    if exp - iat > policy.max_ttl:
        return refuse(TTL, "validity period too long (%d s, maximum %d s)"
                      % (exp - iat, policy.max_ttl))
    if parsed.kind == "standing":
        until = request["standing"]["until"]
        if until <= moment:
            return refuse(EXPIRED, "grant expired (until passed)")
        if until - iat > policy.max_standing:
            return refuse(TTL, "grant too long (%d s, maximum %d s)"
                          % (until - iat, policy.max_standing))

    # 3. registre de confiance — L44 (0031) : celui du canon de l'objet approuvé
    row, code, reason = _find_authenticator(
        db, request["approver"], parsed.facade, parsed.credential_id, policy.canon)
    if row is None:
        return refuse(code, reason)
    ctx.update(authenticator_id=int(row["id"]), level=row["level"])
    if policy.level == "eleve" and row["level"] != "eleve":
        return refuse(LEVEL, "authenticator of level %s, high level required" % row["level"])
    if policy.canon_commit and not (row.get("canon_ref") or "").endswith("@" + policy.canon_commit):
        return refuse(CANON, "authenticator not from the expected canon (%s)" % row.get("canon_ref"))
    try:
        key = parse_public_key(parsed.facade, b64u_decode(row["public_key"], "stored key"))
    except ReceiptError as exc:
        return refuse(KEY, "stored key unusable: %s" % exc)
    if parsed.kind == "decision":
        # #11667 : l'opération decision-sign nommée par le canon sur CETTE clé
        # d'appareil (enrôlement prouvé, #11666) ; decision-sign-key jamais
        refusal = _decision_device.signer_refusal(
            row, expected_operation or _decision_device.OPERATION)
        if refusal:
            return refuse(OPERATION, "device decision signature refused: %s" % refusal)
    elif parsed.kind == "mandate":
        refusal = _decision_device.signer_refusal(row, _decision_device.OPERATION_MANDATE)
        if refusal:
            return refuse(OPERATION, "device mandate signature refused: %s" % refusal)

    # 3 bis. #7631 : opérations nommées par le canon pour la clé fichier
    if file_key:
        allowed = set(row.get("accord_operations") or ())
        if parsed.kind == "standing":
            needed = set(request["standing"]["operations"])
        elif expected_operation is None:
            return refuse(UNBOUND, "a file-key receipt is checked against the operation it "
                                   "approves (expected_operation)")
        else:
            needed = {expected_operation}
        if not allowed:
            return refuse(ACCORD_OPERATION, "the canon accepts no file-key receipt from "
                                            "this authenticator")
        missing = sorted(needed - allowed)
        if missing:
            return refuse(ACCORD_OPERATION, "operation(s) %s not named by the canon for "
                          "a file-key receipt (named: %s)"
                          % (", ".join(missing), ", ".join(sorted(allowed))))

    # 4. preuve
    if parsed.facade == "webauthn":
        code, reason, flags = _verify_webauthn(parsed, key, policy, row["level"])
        ctx["flags"] = flags
        if code:
            return refuse(code, reason)
    elif not key.verify(parsed.challenge, parsed.proof_bytes["signature"]):
        return refuse(SIGNATURE, "signature %s invalide" % key.alg)

    # 4 bis. #7631 : l'accord cité est une entrée du journal de conversation,
    #    écrite par l'approbateur lui-même, avant la signature et récente
    if accord is not None:
        gesture = _gesture_references(db, request, expected_operation, parsed.kind)
        code, reason = check_accord_entry(db, accord, request["approver"], iat, policy,
                                          gesture=gesture, kind=parsed.kind,
                                          ref=parsed.challenge.hex())
        if code:
            return refuse(code, reason)
        ctx.update(accord={"agent": accord["agent"], "seq": accord["seq"]},
                   file_key=file_key)

    # 5. nonce — la consommation recontrôle exp et iat EN SQL, après le
    #    dernier verrou, à l'heure réelle de la base (pas `moment`)
    approver, nonce = request["approver"], request["nonce"]
    if consume_by:
        try:
            consumed = consume_nonce(
                db, approver, nonce, by=consume_by, challenge=parsed.challenge.hex(),
                authenticator_id=int(row["id"]), exp=exp, iat=iat,
                clock_skew=policy.clock_skew)
        except DeadlineError as exc:
            return refuse(exc.code, str(exc))
        if not consumed:
            state = authority.nonce_state(db, approver, nonce)
            if state:
                return refuse(REPLAY, "nonce already consumed (%s)" % state)
            return refuse(REVOKED, "authenticator revoked during verification")
        ctx["consumed"] = True
    else:
        state = authority.nonce_state(db, approver, nonce)
        if state:
            return refuse(REPLAY, "nonce already consumed (%s)" % state)

    return ReceiptVerdict(True, OK, "receipt valid: %s by %s (%s)" % (
        request["decision"], approver, parsed.facade), **ctx), parsed


#: #7631 (B1, 2e tour auditeur) : grammaire FERMÉE. Le message vaut « go »
#: (mot isolé, pas `golang`) suivi SEULEMENT des références du geste signé —
#: identifiant d'action, cible, opération, lot ; connecteur, opérations, mot
#: de mandat ; identifiant de décision, option et libellé — séparées par des
#: espaces ou une ponctuation simple. Tout autre mot refuse l'accord : un
#: report (« demain », « attends », « later »), une négation (« pas »,
#: « don't ») ou une question ne peuvent pas se cacher dans une liste noire.
#: L'opération seule, une autre cible ou un mot hors références ne suffisent
#: jamais.
_GO_RE = re.compile(r"^\s*go(?!\w)(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
#: un mot du message : les références gardent leurs `: / # @ . -` internes ;
#: la ponctuation simple sépare. Le point ou les deux-points finaux d'un jeton
#: sont retirés (N auditeur : « go prod-deploy. » et « go #a-1: » valent la
#: référence seule).
_GO_WORD_RE = re.compile(r"[^\s,;!?()\[\]{}<>\"'`|]+", re.UNICODE)
#: un grant ne s'inscrit que sur un go qui le nomme comme mandat
_MANDATE_WORDS = frozenset({
    "mandat", "mandate", "grant", "standing", "permanent", "permanente",
    "approbation",
})


def _token_key(value) -> str:
    """La forme comparée d'un jeton : casée, sans `#`/`@` de tête."""
    return str(value or "").strip().lstrip("#@").casefold()


def is_go_text(text) -> bool:
    """Le message commence-t-il par le mot « go » (#7631) ?

    Un simple pré-filtre de lecture (#10071) : il ne prouve pas un accord —
    `check_accord_entry` vérifie l'auteur, la date, la grammaire et le geste.
    « goût » n'en est pas un (`_GO_RE` exige une frontière de mot).
    """
    return isinstance(text, str) and _GO_RE.match(text) is not None


def _go_words(text: str) -> list[str]:
    """Les mots du message, casés ; ponctuation simple en séparateurs, point
    final d'un jeton retiré."""
    words: list[str] = []
    for match in _GO_WORD_RE.finditer(text):
        token = _token_key(match.group(0).rstrip(".:"))
        if token:
            words.append(token)
    return words


def _go_tokens(text: str) -> dict[str, int]:
    """Les mots du message (casés), pour `_gesture_match`."""
    return {word: index for index, word in enumerate(_go_words(text))}


def _reference_tokens(value) -> set[str]:
    """Les mots d'une référence de geste (un libellé d'option en a plusieurs)."""
    return set(_go_words(str(value or "")))


def _words_contain(words: list[str], needle: list[str]) -> bool:
    """`needle` apparaît comme une suite CONTIGUË de `words` (pas une
    sous-chaîne : le libellé d'option est comparé mot à mot)."""
    size = len(needle)
    if not size or size > len(words):
        return False
    return any(words[index:index + size] == needle
               for index in range(len(words) - size + 1))


def _gesture_allowed(gesture: dict) -> set[str]:
    """La grammaire fermée : les seuls mots que le go peut porter pour CE
    geste. Aucune autre référence n'est admise."""
    kind = gesture.get("kind")
    allowed: set[str] = set()
    if kind == "action":
        for key in ("action_id", "target", "operation", "lot"):
            allowed |= _reference_tokens(gesture.get(key))
    elif kind == "standing":
        allowed |= _reference_tokens(gesture.get("connector"))
        for value in gesture.get("operations") or ():
            allowed |= _reference_tokens(value)
        allowed |= set(_MANDATE_WORDS)
    elif kind == "decision":
        for key in ("decision_id", "lot"):
            allowed |= _reference_tokens(gesture.get(key))
        for option in gesture.get("options") or ():
            allowed |= _reference_tokens(option.get("key"))
            allowed |= _reference_tokens(option.get("label"))
    else:
        for value in gesture.get("references") or ():
            allowed |= _reference_tokens(value)
    return allowed


def _gesture_references(db: Db, request: dict, expected_operation: str | None,
                        kind: str) -> dict:
    """Le geste signé, sous la forme que `check_accord_entry` confronte au
    message : action (identifiant, cible, opération, lot) ou grant (connecteur,
    opérations).

    Une lecture ratée de l'action ne prouve rien : elle laisse l'identifiant
    signé, qui suffit à rattacher le go ; la cible et l'opération ne sont
    opposées que lorsqu'elles sont connues.
    """
    if kind == "standing":
        standing = request.get("standing") or {}
        return {
            "kind": "standing",
            "connector": str(standing.get("connector") or "").strip(),
            "operations": [str(value).strip() for value in standing.get("operations") or ()
                           if str(value or "").strip()],
        }
    action_id = str(request.get("action_id") or "")
    gesture = {"kind": "action", "action_id": action_id, "operation": "",
               "target": "", "lot": None}
    if action_id:
        try:
            action = storage.of(db).actions.get(action_id, with_receipts=False)
        except Exception:  # noqa: BLE001 - une lecture ratée ne prouve rien
            action = None
        if action:
            gesture["operation"] = str(action.get("operation") or "").strip()
            gesture["target"] = str(action.get("target") or "").strip()
            lot = action.get("work_item")
            gesture["lot"] = str(lot) if lot not in (None, "") else None
    if expected_operation:
        gesture["operation"] = gesture["operation"] or str(expected_operation)
    return gesture


def _gesture_match(gesture: dict, words) -> tuple[bool, list[str]]:
    """(le message nomme le geste, références attendues). Une seule référence
    suffit ; `target` et `operation` vont ensemble, jamais l'un sans l'autre.
    `words` est la suite ordonnée des mots (les doublons comptent : un libellé
    « oui oui » ne se confond pas avec « oui »). La grammaire fermée est
    revérifiée ici : un mot hors références ne nomme pas le geste, même si un
    appelant a omis le contrôle amont.
    """
    words = [str(word) for word in words]
    tokens = set(words)
    tokens.discard("go")
    if tokens - _gesture_allowed(gesture):
        return False, []
    kind = gesture.get("kind")
    expected: list[str] = []
    if kind == "action":
        action_id = str(gesture.get("action_id") or "").strip()
        target = str(gesture.get("target") or "").strip()
        operation = str(gesture.get("operation") or "").strip()
        lot = gesture.get("lot")
        if action_id:
            expected.append(action_id)
            if _token_key(action_id) in tokens:
                return True, expected
        if target and operation:
            expected.append("%s %s" % (target, operation))
            if _token_key(target) in tokens and _token_key(operation) in tokens:
                return True, expected
        if lot not in (None, ""):
            expected.append(str(lot))
            if _token_key(lot) in tokens:
                return True, expected
        return False, expected
    if kind == "standing":
        connector = str(gesture.get("connector") or "").strip()
        operations = [str(value).strip() for value in gesture.get("operations") or ()
                      if str(value or "").strip()]
        if connector:
            expected.append(connector)
        expected.extend(operations)
        expected.append("mandat")
        named = bool(connector and operations)
        named = named and _token_key(connector) in tokens
        named = named and all(_token_key(value) in tokens for value in operations)
        named = named and any(word in tokens for word in _MANDATE_WORDS)
        return named, expected
    if kind == "decision":
        decision_id = str(gesture.get("decision_id") or "").strip()
        option = str(gesture.get("option") or "").strip()
        label = str(gesture.get("option_label") or "").strip()
        options = gesture.get("options") or []
        if decision_id:
            expected.append(decision_id)
        if option:
            expected.append(option)
            if label and label.casefold() != option.casefold():
                expected.append(label)
        if not decision_id or _token_key(decision_id) not in tokens:
            return False, expected
        # une réponse libre n'est rattachée à aucune option : l'owner la signe
        if not option:
            return False, expected
        words = [word for word in words if word != "go"]
        signed = _token_key(option)
        named: set[str] = set()
        for candidate in options:
            key = _token_key(candidate.get("key"))
            if not key:
                continue
            label_words = _go_words(candidate.get("label") or "")
            if key in tokens or (label_words and _words_contain(words, label_words)):
                named.add(key)
        # le go doit désigner UNE option, et ce doit être celle qui est signée
        return named == {signed}, expected
    expected = [str(value) for value in gesture.get("references") or ()]
    return any(_token_key(value) in tokens for value in expected), expected


def gesture_of_action(action: dict) -> dict:
    """Le geste signé d'une action enregistrée (#7631), pour `accord_go`."""
    lot = action.get("work_item")
    return {"kind": "action",
            "action_id": str(action.get("action_id") or "").strip(),
            "operation": str(action.get("operation") or "").strip(),
            "target": str(action.get("target") or "").strip(),
            "lot": str(lot) if lot not in (None, "") else None}


def gesture_of_standing(standing: dict) -> dict:
    """Le geste signé d'un grant permanent (#7631/#7629), pour `accord_go`."""
    return {"kind": "standing",
            "connector": str(standing.get("connector") or "").strip(),
            "operations": [str(value).strip() for value in standing.get("operations") or ()
                           if str(value or "").strip()]}


def accord_go(gesture: dict) -> str:
    """La ligne « go » minimale qui nomme CE geste (#10071).

    Elle ne porte que des références admises par la grammaire fermée : le seul
    identifiant d'action, ou le connecteur, ses opérations et le mot mandat
    (ou l'identifiant de décision et son option). `_gesture_match` revérifie
    la ligne ; une référence absente ou hors grammaire rend "" — mieux vaut
    aucune ligne qu'une ligne refusée. Cette fonction ne prouve aucun accord :
    l'humain doit encore l'écrire dans son journal, et `check_accord_entry`
    le vérifie.
    """
    if not isinstance(gesture, dict):
        return ""
    kind = gesture.get("kind")
    if kind == "action":
        action_id = str(gesture.get("action_id") or "").strip()
        if not action_id:
            return ""
        references = [action_id]
    elif kind == "standing":
        connector = str(gesture.get("connector") or "").strip()
        operations = [str(value).strip() for value in gesture.get("operations") or ()
                      if str(value or "").strip()]
        if not connector or not operations:
            return ""
        references = [connector] + operations + ["mandat"]
    elif kind == "decision":
        decision_id = str(gesture.get("decision_id") or "").strip()
        option = str(gesture.get("option") or "").strip()
        if not decision_id or not option:
            return ""
        references = [decision_id, option]
    else:
        references = [str(value).strip() for value in gesture.get("references") or ()
                      if str(value or "").strip()]
        if not references:
            return ""
    line = " ".join(["go"] + references)
    words = _go_words(line)
    if set(words) - ({"go"} | _gesture_allowed(gesture)):
        return ""
    named, _expected = _gesture_match(gesture, words)
    return line if named else ""


def decision_go_choice(view: dict, text: str) -> str | None:
    """L'option unique qu'un « go » de décision nomme pour CETTE demande.

    Même grammaire fermée que `check_accord_entry` (`_gesture_match`) : la
    décision est nommée, une seule option est désignée, et c'est celle que le
    geste signé porte. None sinon (texte absent, question, option ambiguë ou
    mot hors références). Sert au lot #10681 pour lier les choix à leur
    message avant de signer chaque réponse.
    """
    if not isinstance(text, str) or "?" in text:
        return None
    match = _GO_RE.match(text)
    if not match:
        return None
    words = _go_words(match.group("rest"))
    options = view.get("options") or []
    gesture_options = [{"key": str(o.get("key") or ""),
                        "label": str(o.get("label") or "")} for o in options]
    matched: set[str] = set()
    for option in options:
        key = str(option.get("key") or "")
        gesture = {"kind": "decision",
                   "decision_id": str(view.get("id") or ""),
                   "option": key,
                   "option_label": str(option.get("label") or ""),
                   "options": gesture_options,
                   "lot": view.get("lot")}
        named, _expected = _gesture_match(gesture, words)
        if named:
            matched.add(key)
    return next(iter(matched)) if len(matched) == 1 else None


def check_accord_entry(db: Db, accord: dict, approver: str, iat: int,
                       policy: Policy, *, gesture: dict, kind: str = "",
                       ref: str = "") -> tuple[str, str]:
    """("", "") si l'entrée (agent, seq) du journal L78 porte un accord de
    `approver` rattaché au geste : message humain de confiance, de cet humain,
    commençant par « go » et ne portant QUE les références du geste signé
    (grammaire fermée, voir `_gesture_allowed` et `_gesture_match`) ; écrit au
    plus `clock_skew` après `iat` et au plus `max_ttl` avant. `kind`/`ref` : le
    reçu qui cite l'accord ; un accord déjà cité par un autre geste est
    refusé. Sinon (code, raison) — le refus dit quoi citer.
    """
    where = "%s#%d" % (accord["agent"], accord["seq"])
    entry = storage.of(db).conversations.entry(accord["agent"], accord["seq"])
    if entry is None:
        return ACCORD, "accord %s: no trusted journal entry" % where
    if entry.get("kind") != "human_message" or entry.get("author") != approver:
        return ACCORD, "accord %s: not a message from %s (%s by %s)" % (
            where, approver, entry.get("kind"), entry.get("author"))
    ts = float(entry.get("ts") or 0)
    if ts > iat + policy.clock_skew:
        return ACCORD, "accord %s: written after the signature" % where
    if ts < iat - policy.max_ttl:
        return ACCORD, ("accord %s: older than %d s before the signature (a lasting go "
                        "is a standing approval)" % (where, policy.max_ttl))
    text = str(entry.get("text") or "")
    match = _GO_RE.match(text)
    if not match:
        return ACCORD, ("accord %s: not an explicit go (the human message must start "
                        "with \"go\" and name the gesture)" % where)
    if "?" in text:
        return ACCORD, ("accord %s: a question cannot be an accord (the go is "
                        "affirmative)" % where)
    if not isinstance(gesture, dict):
        return ACCORD, "accord %s: no gesture reference to check" % where
    words = _go_words(match.group("rest"))
    allowed = _gesture_allowed(gesture)
    unknown = [word for word in words if word not in allowed]
    if unknown:
        return ACCORD, ("accord %s: the go carries words outside the gesture references "
                        "(%s); write only \"go\" followed by the references (%s)"
                        % (where, ", ".join(unknown[:5]),
                           ", ".join(sorted(allowed)) or "?"))
    named, expected = _gesture_match(gesture, _go_words(match.group("rest")))
    if not expected:
        return ACCORD, "accord %s: no gesture reference to check" % where
    if not named:
        return ACCORD, ("accord %s: the message names none of the gesture references "
                        "(%s); reply \"go <action id, target and operation, lot, "
                        "mandate, or decision and option>\""
                        % (where, ", ".join(sorted(set(expected)))))
    lot = gesture.get("lot")
    if (lot not in (None, "") and entry.get("lot") not in (None, "")
            and str(entry["lot"]) != str(lot)):
        return ACCORD, "accord %s: written for lot %s, not %s" % (
            where, entry["lot"], lot)
    if kind and ref:
        claim = storage.of(db).authenticators.accord_claim(accord["agent"],
                                                           int(accord["seq"]))
        if claim is not None and (str(claim.get("kind") or ""),
                                  str(claim.get("ref") or "")) != (kind, ref):
            return ACCORD, ("accord %s: already cited by another gesture (%s); a go "
                            "authorizes one receipt" % (where, claim.get("kind") or "?"))
    return "", ""


def claim_accord(db: Db, accord: dict, *, kind: str, ref: str) -> bool:
    """Réclame l'accord (agent, seq) pour le geste (`kind`, `ref`) ; faux si un
    autre geste l'a déjà cité. La clé primaire d'`accord_claims` tranche la
    course entre deux reçus, là où la seule lecture de `check_accord_entry` ne
    prouverait rien."""
    if not isinstance(accord, dict) or "agent" not in accord or "seq" not in accord:
        raise ReceiptError("accord {agent, seq} expected")
    return storage.of(db).authenticators.claim_accord(
        str(accord["agent"]), int(accord["seq"]), str(kind), str(ref))


def verify_receipt(db: Db, receipt, policy: Policy | None = None, *,
                   kind: str | None = "action", expected_digest: str | None = None,
                   expected_action_id: str | None = None,
                   expected_login: dict | None = None,
                   expect_decision: str | None = "approve", consume_by: str | None = None,
                   now: float | None = None,
                   expected_attach: dict | None = None,
                   expected_operation: str | None = None,
                   expected_decision: dict | None = None) -> ReceiptVerdict:
    """Vérifie un reçu ; le consomme (une fois, atomiquement) si `consume_by`.

    Sans `consume_by`, le nonce est seulement contrôlé (non encore consommé) :
    le verdict n'autorise alors rien à lui seul — la porte consomme. Consommer
    exige `expected_digest` ET `expected_action_id` (recalculés par la porte
    depuis l'action, jamais lus dans le reçu) ; pour un reçu de défi de
    connexion (`login`), `expected_login` (login_id, host, provider, account,
    exp — champs de `LOGIN_BINDING_FIELDS`) les remplace : il est recalculé par
    l'appelant depuis SA demande, jamais lu dans le reçu. Pour un grant
    d'attach (#7119), c'est `expected_attach` (tous les champs de
    `ATTACH_BINDING_FIELDS`), recalculé par l'hôte de l'agent.
    `expected_operation` (#7631) : l'opération de l'action approuvée,
    recalculée par la porte ; exigée pour un reçu par clé fichier sous accord.
    `expected_decision` (#11667) : pour un reçu de décision, tous les champs
    de `DECISION_BINDING_FIELDS`, recalculés par `decisions` depuis la vue
    courante (jamais lus dans le reçu) ; `expected_operation` y vaut
    l'opération de la décision (`decision-sign-key` est refusé).
    `kind=None` accepte les cinq natures ; `expect_decision=None` toutes les
    décisions.
    `now` ne règle que les contrôles faits ici : une consommation recontrôle
    exp et iat en SQL, après le dernier verrou, à l'heure réelle de la base
    (`clock_timestamp()`) — un dépassement donne EXPIRED (ou iat_future) et
    rien n'est consommé.
    """
    verdict, _parsed = _verify(
        db, receipt, policy, kind=kind, expected_digest=expected_digest,
        expected_action_id=expected_action_id, expected_login=expected_login,
        expect_decision=expect_decision, consume_by=consume_by, now=now,
        expected_attach=expected_attach, expected_operation=expected_operation,
        expected_decision=expected_decision)
    return verdict


def recheck_decision_receipt(db: Db, receipt, *, expected_decision: dict,
                             consumed_by: str, canon: str = "") -> tuple[bool, str, dict | None]:
    """#11667 : revérifie après coup un reçu de décision DÉJÀ consommé (preuve
    gardée avec la réponse, `decisions.verify_proof`) : forme, liaison à la
    décision, authentificateur encore ACTIF et portant decision-sign,
    signature ES256, et nonce consommé par `consumed_by`. L'échéance n'est pas
    rejouée (le reçu a servi avant elle, à la consommation). Rend
    `(ok, raison, ligne du registre)`."""
    try:
        parsed = parse_receipt(receipt)
    except ReceiptError as exc:
        return False, "receipt unreadable: %s" % exc, None
    request = parsed.request
    if parsed.kind != "decision" or parsed.facade != DECISION_FACADE:
        return False, "not a %s decision receipt" % DECISION_FACADE, None
    for name in DECISION_BINDING_FIELDS:
        if request[name] != expected_decision.get(name):
            return False, "the receipt signs another %s" % name, None
    row, _code, reason = _find_authenticator(
        db, request["approver"], parsed.facade, parsed.credential_id, canon)
    if row is None:
        return False, reason, None
    refusal = _decision_device.signer_refusal(row, _decision_device.OPERATION)
    if refusal:
        return False, refusal, row
    try:
        key = parse_public_key(parsed.facade, b64u_decode(row["public_key"], "stored key"))
    except ReceiptError as exc:
        return False, "stored key unusable: %s" % exc, row
    if not key.verify(parsed.challenge, parsed.proof_bytes["signature"]):
        return False, "invalid %s signature" % key.alg, row
    state = storage.of(db).nonces.state(request["approver"], request["nonce"])
    if not state or state.get("consumed_by") != consumed_by:
        return False, "receipt nonce not consumed by %s" % consumed_by, row
    return True, "", row


def consume_nonce(db: Db, approver: str, nonce: str, *, by: str, exp: int, iat: int,
                  clock_skew: int = DEFAULT_CLOCK_SKEW, challenge: str = "",
                  authenticator_id: int | None = None) -> bool:
    """Consomme (approver, nonce) une seule fois. Faux si déjà consommé.

    Une transaction (fonction `ameesh_receipt_consume`) : si
    `authenticator_id` est donné, l'authentificateur doit être encore actif —
    il est lu sous verrou partagé (`FOR SHARE`), qui sérialise avec sa
    révocation (une révocation en cours est attendue puis vue). Puis, APRÈS
    ce dernier verrou et immédiatement avant l'écriture, les échéances
    SIGNÉES (`exp`, `iat` + `clock_skew`) sont recontrôlées à l'heure réelle
    de la base ; la décision est ensuite l'`INSERT … ON CONFLICT DO NOTHING`
    sur la clé primaire (deux consommations simultanées ne peuvent pas réussir
    toutes les deux), et les échéances sont recontrôlées après lui (il a pu
    attendre une insertion concurrente). Échéance dépassée : DeadlineError,
    rien n'est consommé.
    """
    exp, iat = _int(exp, "exp"), _int(iat, "iat")
    try:
        return storage.of(db).nonces.consume(
            approver, nonce, by=by, challenge=challenge, authenticator_id=authenticator_id,
            exp=exp, iat=iat, clock_skew=clock_skew)
    except DbError as exc:
        deadline = _deadline_error(exc)
        if deadline is not None:
            raise deadline from exc
        raise


# --------------------------------------------------------------------------
# approbations permanentes bornées (§8.3)
# --------------------------------------------------------------------------

def _standing_scope(standing: dict, *, avatar: str | None) -> tuple[dict | None, str]:
    """Colonnes de portée d'un grant (#7629), ou (None, raison du refus).

    `beneficiary` absent = « aucun bénéficiaire » (`any`) : seul
    `Policy.check` a pu l'autoriser. `avatar` = l'avatar de l'approbateur et
    ses clones ; le nom est résolu depuis le canon AVANT l'écriture (le grant
    est immuable, un avatar renommé plus tard n'élargit rien).
    """
    beneficiary = standing.get("beneficiary")
    if beneficiary is None:
        return {"beneficiary_kind": "any", "beneficiary": "",
                "beneficiary_clones": False}, ""
    if beneficiary == "avatar":
        if not avatar:
            return None, ("beneficiary \"avatar\": the approver has no avatar declared "
                          "by the canon")
        return {"beneficiary_kind": "avatar", "beneficiary": "agent:%s" % avatar,
                "beneficiary_clones": True}, ""
    return {"beneficiary_kind": "agent", "beneficiary": beneficiary,
            "beneficiary_clones": False}, ""


def _recipient_domains(standing: dict) -> list[str]:
    """#10068 : les domaines d'un grant, normalisés en minuscules.

    La comparaison de la couverture est insensible à la casse ; le stockage
    et le tri ne gardent qu'une forme canonique. Une valeur non textuelle a
    déjà été refusée par `check_request`."""
    return [domain.lower() for domain in (standing.get("recipient_domains") or [])]


def standing_request(*, approver: str, connector: str, operations, action_class: str,
                     until: int, max_amount: int = 0, currency: str | None = None,
                     beneficiary: str | None = None, targets=(),
                     recipient_domains=(),
                     charter_line: str | None = None, charter_version: str | None = None,
                     charter: dict | None = None, accord: dict | None = None,
                     requested_by: str, ttl: int = 600,
                     now: float | None = None) -> dict:
    """La demande à signer d'une approbation permanente bornée (#7684).

    Même forme que `request` d'une action (`ameesh-receipt/1`), avec
    `standing` au lieu de `action_id`/`digest` ; `check_request` la valide
    avant de la rendre. L'appelant la fait signer par la clé fichier
    (`ameesh receipt sign`) puis l'enregistre (`ameesh action standing
    register`). `accord = {agent, seq}` cite le « go » de l'humain au journal
    quand la clé fichier ne vaut que sous accord (#7631). `charter` est le
    cadre `{frame, version}` de la charte (#7631), distinct de la ligne et de
    la version exigées par le plafond du canon (#7629). `recipient_domains`
    (#10068) borne les destinataires d'une cible `email:` à ces domaines
    exacts ; absent ou vide = aucune borne.
    """
    moment = int(time.time()) if now is None else int(now)
    standing = {"connector": connector, "operations": list(operations),
                "class": action_class, "max_amount": int(max_amount),
                "currency": currency, "until": int(until)}
    if beneficiary is not None:
        standing["beneficiary"] = beneficiary
    if targets:
        standing["targets"] = list(targets)
    if recipient_domains:
        standing["recipient_domains"] = [
            domain.lower() if isinstance(domain, str) else domain
            for domain in recipient_domains]
    if charter_line is not None:
        standing["charter_line"] = charter_line
    if charter_version is not None:
        standing["charter_version"] = charter_version
    if charter is not None:
        standing["charter"] = dict(charter)
    request = {
        "v": REQUEST_VERSION, "approver": approver, "decision": "approve",
        "summary_digest": "sha256:" + authority.hash_artifact(jcs.dumps(standing)),
        "requested_by": requested_by, "nonce": b64u_encode(os.urandom(16)),
        "iat": moment, "exp": moment + int(ttl), "standing": standing,
    }
    if accord is not None:
        request["accord"] = dict(accord)
    check_request(request)
    return request


def register_standing(db: Db, receipt, policy: Policy | None = None, *, registered_by: str,
                      limits: standing_policy.Policy | None = None,
                      avatar: str | None = None,
                      now: float | None = None) -> tuple[ReceiptVerdict, int | None]:
    """Vérifie un reçu `standing` et enregistre le grant ; consomme son nonce.

    Consommation du nonce et insertion du grant sont une seule opération
    (fonction `ameesh_standing_register_spend`), qui recontrôle les échéances
    signées (exp, iat, until) APRÈS le verrou de l'authentificateur, à
    l'heure réelle de la base (`now` ne règle que les contrôles Python) : un
    dépassement donne EXPIRED (ou iat_future), sans nonce consommé ni grant.

    `limits` est la politique du canon (`standing_policy.Policy`) : un grant
    hors durée, hors montant, sans bénéficiaire ou sans charte quand la règle
    l'exige est refusé (`policy`) AVANT toute écriture, nonce compris.
    `avatar` est le nom de l'avatar de l'approbateur dans ce canon, résolu par
    l'appelant ; il sert au bénéficiaire `avatar` (l'avatar et ses clones).
    #10068 : les domaines de destinataires sont validés avec le reçu (forme,
    unicité, cibles `email:` seulement) et écrits dans la même transaction,
    normalisés en minuscules.
    Renvoie (verdict, id du grant).
    """
    policy = policy or Policy()
    limits = limits if limits is not None else standing_policy.empty()
    # #7684 : le plafond de durée est celui du canon (le défaut de 30 jours
    # reste quand aucune règle n'existe, et `limits.check` tranche alors par
    # opération, la règle la plus stricte gagnant). La CLI n'a pas son mot.
    if limits.rules:
        policy = dataclasses.replace(
            policy, max_standing=max(policy.max_standing, limits.max_duration()))
    verdict, parsed = _verify(
        db, receipt, policy, kind="standing", expected_digest=None, expected_action_id=None,
        expected_login=None, expect_decision="approve", consume_by=None, now=now)
    if not verdict.ok or parsed is None:
        return verdict, None
    standing = parsed.request["standing"]
    reason = limits.check(approver=verdict.approver, standing=standing,
                          iat=parsed.request["iat"])
    if reason:
        return dataclasses.replace(verdict, ok=False, code=POLICY,
                                   reason=reason), None
    scope, reason = _standing_scope(standing, avatar=avatar)
    if scope is None:
        return dataclasses.replace(verdict, ok=False, code=POLICY,
                                   reason=reason), None
    # #7865 : un grant de dépense porte l'horizon de la prochaine revue
    # humaine ; il vient du canon, jamais d'une constante cachée.
    spend = standing.get("spend") or {}
    if spend and int(limits.review_horizon_hours or 0) <= 0:
        return dataclasses.replace(
            verdict, ok=False, code=POLICY,
            reason="standing.spend: the canon must compile review_horizon_hours "
                   "(the next human review) with a spend rule"), None
    if verdict.accord is not None and not claim_accord(
            db, verdict.accord, kind="standing", ref=verdict.challenge):
        return dataclasses.replace(
            verdict, ok=False, code=ACCORD,
            reason="accord %s#%d already cited by another gesture: a go authorizes "
                   "one receipt" % (verdict.accord["agent"], verdict.accord["seq"])), None
    try:
        grant_id = storage.of(db).grants.register(
            approver=verdict.approver, nonce=verdict.nonce, challenge=verdict.challenge,
            authenticator_id=verdict.authenticator_id, receipt_json=jcs.dumps(parsed.document),
            connector=standing["connector"], operations_json=jcs.dumps(standing["operations"]),
            action_class=standing["class"], max_amount=standing["max_amount"],
            currency=standing["currency"], exp=parsed.request["exp"],
            iat=parsed.request["iat"], until=standing["until"],
            clock_skew=policy.clock_skew, registered_by=registered_by,
            beneficiary_kind=scope["beneficiary_kind"],
            beneficiary=scope["beneficiary"],
            beneficiary_clones=scope["beneficiary_clones"],
            targets_json=jcs.dumps(standing.get("targets") or []),
            recipient_domains_json=jcs.dumps(_recipient_domains(standing)),
            charter_line=standing.get("charter_line") or "",
            charter_version=standing.get("charter_version") or "",
            max_per_month=int(spend.get("max_per_month") or 0),
            max_per_day=int(spend.get("max_per_day") or 0),
            spend_providers_json=jcs.dumps(spend.get("providers") or []),
            spend_purposes_json=jcs.dumps(spend.get("purposes") or []),
            review_horizon_hours=(int(limits.review_horizon_hours) if spend else 24))
    except DbError as exc:
        deadline = _deadline_error(exc)
        if deadline is None:
            raise
        return dataclasses.replace(verdict, ok=False, code=deadline.code,
                                   reason=str(deadline)), None
    if grant_id is None:
        state = authority.nonce_state(db, verdict.approver, verdict.nonce)
        if state:
            return dataclasses.replace(verdict, ok=False, code=REPLAY,
                                       reason="nonce already consumed (%s)" % state), None
        return dataclasses.replace(verdict, ok=False, code=REVOKED,
                                   reason="authenticator revoked during registration"), None
    return dataclasses.replace(verdict, consumed=True,
                               reason="grant #%d registered" % int(grant_id)), int(grant_id)


def _amount(value) -> int:
    if value is None:
        return 0
    if _int(value, "amount") < 0:
        raise ReceiptError("negative amount")
    return value


def standing_reserve(db: Db, grant_id: int, action_id: str, amount, *, connector: str,
                     operation: str, action_class: str, currency: str | None = None,
                     reserved_by: str | None = None) -> dict | None:
    """Réserve `amount` sur le grant pour la tentative de `action_id`.

    Atomique (fonction `ameesh_standing_reserve`, une transaction) : verrou
    du grant d'abord, puis TOUT est relu et réévalué après le verrou —
    révocation, authentificateur (sous verrou partagé), couverture, puis,
    APRÈS ce dernier verrou et juste avant d'écrire, l'échéance comparée à
    l'heure réelle (`clock_timestamp()`, pas `now()` figé avant l'attente des
    verrous ; un grant échu pendant l'attente annule toute la transaction et
    rend None), cumul + montant <= max — et le lien est inséré.
    La description de l'action (connecteur, opération, classe, devise) est
    OBLIGATOIRE : la couverture est contrôlée dans la même transaction, une
    réservation sur un grant qui ne couvre pas l'action est impossible.
    Idempotente par (grant, action) : une réservation vivante est rendue
    (`reused`) seulement si la description est IDENTIQUE (montant, devise,
    connecteur, opération, classe) ; toute différence lève ReceiptError — un
    refus explicite, jamais un succès silencieux. None = pas de couverture.
    """
    if not isinstance(action_id, str) or not action_id:
        raise ReceiptError("action_id requis")
    value = _amount(amount)
    try:
        reserved = storage.of(db).grants.reserve(
            grant_id, action_id, value, reserved_by=reserved_by, connector=connector,
            operation=operation, action_class=action_class, currency=currency)
    except DbError as exc:
        if _deadline_error(exc) is not None:
            return None             # grant échu à l'heure réelle : rien n'est réservé
        # #7865 : un plafond de dépense refuse NOMMÉMENT, rien n'est écrit ;
        # l'appelant (actions.execute) en fait un refus `spend_*` + escalade.
        spend = _spend_error(exc)
        if spend is not None:
            raise spend from exc
        if "ameesh_standing_reserve" in str(exc):
            raise ReceiptError(str(exc)) from exc
        raise
    if reserved is None:
        return None
    row = dict(reserved)
    row["reused"] = bool(row.get("reused"))
    return row


def standing_release(db: Db, reservation_id: int, *, outcome: str = "failed",
                     reason: str | None = None) -> dict | None:
    """Libère une réservation après un échec CERTAIN de la tentative.

    `outcome` doit valoir `failed` : une issue `unknown` ne libère jamais (le
    paiement a peut-être eu lieu). Une seule libération par réservation ; None
    si elle était déjà libérée ou inconnue.
    """
    if outcome != "failed":
        raise ReceiptError("a reservation is only released on a certain failure "
                           "(failed), not on %r" % (outcome,))
    released = storage.of(db).grants.release(reservation_id, reason)
    return dict(released) if released is not None else None


def standing_cover(db: Db, action: dict, *, reserved_by: str | None = None,
                   only_grant: int | None = None) -> dict | None:
    """Trouve un grant qui couvre l'action et y réserve son montant.

    `action` : action_id, connector, operation, class, amount (facultatif),
    currency (facultatif), proposed_by (bénéficiaire), target (cible),
    canon (facultatif, L44 : '' = canon par défaut).
    Seuls les grants dont l'authentificateur est déclaré par le canon de
    l'action, dont le bénéficiaire couvre `proposed_by` (agent nommé, ou
    avatar et sa lignée de clones) et dont une cible couvre `target` la
    couvrent. #10068 : un grant borné par des domaines de destinataires ne
    couvre une cible `email:` que si CHAQUE adresse est dans un de ces
    domaines ; une cible non e-mail n'est jamais couverte. Une réservation
    vivante existante pour l'action est réutilisée
    en priorité — si elle décrit la même action, sinon ReceiptError
    (`standing_reserve`). None = aucune couverture.

    #7865 : un refus de plafond de dépense sur un candidat n'arrête pas la
    recherche — un autre grant peut encore couvrir l'action. Si AUCUN ne la
    couvre et qu'un plafond a refusé, la dernière `SpendRefusal` est levée
    (refus nommé), au lieu d'un `None` muet.

    `only_grant` (#7684) : ne réserve QUE ce grant, et rend None s'il ne
    couvre pas. Un appelant qui cite un accord ne peut ainsi pas être couvert
    par un autre grant ; aucune autre réservation vivante de l'action ne doit
    exister, sinon ReceiptError (deux accords concurrents).
    """
    action_id = action["action_id"]
    action_class = action.get("class", action.get("action_class"))
    value = _amount(action.get("amount"))
    currency = action.get("currency")
    live = storage.of(db).grants.live_reservations(action_id)
    if only_grant is not None:
        cited = int(only_grant)
        others = [int(row["grant_id"]) for row in live
                  if int(row["grant_id"]) != cited]
        if others:
            raise ReceiptError("action %s already reserved on grant(s) %s, not the "
                               "cited grant #%d"
                               % (action_id, ", ".join("#%d" % g for g in others), cited))
        return standing_reserve(
            db, cited, action_id, value, connector=action["connector"],
            operation=action["operation"], action_class=action_class, currency=currency,
            reserved_by=reserved_by)
    candidates = [int(row["grant_id"]) for row in live]
    # simple PRÉ-FILTRE, sans verrou : la décision (révocation, échéance à
    # l'heure réelle après le dernier verrou, couverture, cumul, plafonds)
    # est refaite par ameesh_standing_reserve pour chaque candidat
    rows = storage.of(db).grants.candidates(
        action["connector"], action["operation"], action_class, value, currency,
        canon=action.get("canon") or "", proposed_by=action.get("proposed_by") or "",
        target=action.get("target") or "", action_id=action_id)
    candidates += [int(row["id"]) for row in rows if int(row["id"]) not in candidates]
    refused: SpendRefusal | None = None
    for grant_id in candidates:
        try:
            reserved = standing_reserve(
                db, grant_id, action_id, value, connector=action["connector"],
                operation=action["operation"], action_class=action_class, currency=currency,
                reserved_by=reserved_by)
        except SpendRefusal as exc:
            refused = exc
            continue
        if reserved:
            return reserved
    if refused is not None:
        raise refused
    return None


def list_standing(db: Db, *, include_inactive: bool = False) -> list[dict]:
    """#7631 : les grants (actifs seulement par défaut), avec leur cadre de
    charte et leur accord, relus du reçu enregistré."""
    rows = storage.of(db).grants.listed(include_inactive=include_inactive)
    for row in rows:
        try:
            request = parse_receipt(row.pop("receipt_json")).request
        except (ReceiptError, TypeError, ValueError):
            request = {}
        row["charter"] = (request.get("standing") or {}).get("charter")
        row["spend"] = (request.get("standing") or {}).get("spend")
        row["accord"] = request.get("accord")
        row["facade"] = row.get("facade") or ""
    return rows


def revoke_standing(db: Db, grant_id: int, *, by: str) -> bool:
    """Révoque un grant (aucune réservation nouvelle ensuite).

    L'appelant a vérifié l'autorité de la révocation (spec §8.3 : un reçu, ou
    une entrée du canon) ; révoquer ne fait que retirer de l'autorité.
    """
    return storage.of(db).grants.revoke(grant_id, by)


def get_standing(db: Db, grant_id: int) -> dict | None:
    return storage.of(db).grants.get(grant_id)


# --------------------------------------------------------------------------
# synchronisation du registre depuis le canon (§8.2)
# --------------------------------------------------------------------------

def _normalize_level(value) -> str:
    if value is None:
        return "standard"
    text = str(value).strip().lower()
    aliases = {"standard": "standard", "eleve": "eleve", "élevé": "eleve", "elevé": "eleve",
               "high": "eleve"}
    if text not in aliases:
        raise ReceiptError("unknown level: %r (standard, eleve)" % (value,))
    return aliases[text]


def _normalize_aaguid(value) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip().lower().replace("-", "")
    if not _AAGUID_RE.fullmatch(text):
        raise ReceiptError("unreadable aaguid: %r" % (value,))
    return "%s-%s-%s-%s-%s" % (text[:8], text[8:12], text[12:16], text[16:20], text[20:])


def _normalize_accord_operations(facade: str, value) -> list:
    """#7631 : opérations pour lesquelles le canon accepte un reçu de CETTE clé
    fichier sous accord journalisé ; absent = aucune (comportement d'avant)."""
    if value is None:
        return []
    if facade != "ed25519":
        raise ReceiptError("accord_operations: only for an ed25519 file key")
    if (not isinstance(value, list) or len(value) > 64
            or any(not isinstance(op, str) or not _IDENT_RE.fullmatch(op) for op in value)
            or len(set(value)) != len(value)):
        raise ReceiptError("accord_operations: list of distinct operations expected")
    return sorted(value)


def _label(approver: str, facade: str, credential_id: str) -> str:
    return "%s/%s/%s" % (approver, facade, credential_id)


#: motifs de révocation écrits par `_apply_authenticators` (et lui seul)
SYNC_REVOCATIONS = ("absent du canon", "clé changée dans le canon")
#: `canon_ref` d'une fiche lue par le canon (L2) : `<membre>:<chemin>@<commit>` ;
#: L42 (0031) : `<canon>/<membre>:<chemin>@<commit>` pour un canon qui n'est pas
#: le canon par défaut (groupes nommés : canon, member, path, commit)
FICHE_REF_RE = re.compile(
    r"^(?:(?P<canon>[A-Za-z0-9][A-Za-z0-9._-]{0,63})/)?(?P<member>[^:/\s]+):"
    r"(?P<path>\S*)@(?P<commit>[0-9a-f]{40}|[0-9a-f]{64})$")


# --------------------------------------------------------------------------
# verrou du registre des authentificateurs (revue L9b : B1, codex3)
# --------------------------------------------------------------------------

#: verrou consultatif TRANSACTIONNEL de toute écriture du registre des
#: authentificateurs : clé du seul registre du schéma (ni du clone, ni de
#: l'hôte), définie une seule fois dans le stockage, pour la prise
#: (`lock_registry`) comme pour le contrôle (`registry_lock_held`) — voir
#: `storage.postgres.authenticators`. Noms gardés ici (alias du pilote).
AUTH_LOCK_NAMESPACE = _pg_authenticators.AUTH_LOCK_NAMESPACE
AUTH_LOCK_SQL = _pg_authenticators.AUTH_LOCK_SQL


def lock_registry(db: Db) -> RegistryLock:
    """Prend le verrou du registre des authentificateurs et rend son jeton.

    À appeler dans une transaction ouverte (`with db.transaction() as tx:`) :
    le verrou tient jusqu'au COMMIT. Hors transaction (autocommit), il serait
    relâché aussitôt et `_apply_authenticators` refuserait le jeton. Réentrant
    dans la même session (`pg_advisory_xact_lock` déjà détenu : accordé)."""
    return storage.of(db).authenticators.lock_registry()


def registry_lock_held(db: Db) -> bool:
    """La session de `db` détient-elle le verrou du registre (pg_locks) ?"""
    return storage.of(db).authenticators.registry_lock_held()


def _revocation_ref(row: dict, wanted: dict | None, member_refs: dict,
                    source_commits: dict | None) -> str | None:
    """Le commit du canon qui constate une révocation (provenance de la ligne
    révoquée) : la fiche du membre lue maintenant, ou, pour un membre absent,
    l'ancien chemin de la fiche au commit lu de sa source. None : inchangé."""
    if wanted is not None:
        return wanted["canon_ref"]
    ref = member_refs.get(row["approver"])
    if ref:
        return ref
    match = FICHE_REF_RE.fullmatch(row.get("canon_ref") or "")
    # L44 (0031) : la ligne est de CE canon (colonne `canon`, seule lue par la
    # synchronisation) ; sa référence garde son préfixe éventuel
    if match and source_commits and _COMMIT_RE.fullmatch(
            str(source_commits.get(match.group("member")) or "")):
        prefix = "%s/" % match.group("canon") if match.group("canon") else ""
        return "%s%s:%s@%s" % (prefix, match.group("member"), match.group("path"),
                               source_commits[match.group("member")])
    return None


def _apply_authenticators(lock: RegistryLock, members: list, *, revoke_absent: bool = True,
                          source_commits: dict | None = None, canon: str = "") -> dict:
    """Met la table `authenticators` en conformité avec le canon lu par ailleurs.

    RÈGLE (revue L9b, codex2/codex3) : écriture INTERNE, jamais un point
    d'entrée. Son seul appelant est `canon_sync._sync_locked` — dans la
    transaction et sous le verrou du registre (`lock_registry`), APRÈS la
    lecture du canon à sa révision canonique et les contrôles de
    `canon_sync` (branche de confiance, monotonie, retard) ; le point
    d'entrée public est `canon_sync.sync_authenticators`. Les tests de L6
    l'appellent par `tests.support.apply_authenticators`, contexte de test
    explicite (verrou pris, sans canon git). Avant toute lecture ou écriture,
    `lock` doit être le jeton de `lock_registry` ET la session de `lock.db`
    doit détenir le verrou (vérifié en SQL dans `pg_locks`) ; sinon
    RegistryLockError, rien n'est écrit. Les écritures passent par `lock.db`.

    `members` : [{"title": "smichea", "canon_ref": "members/smichea.md@<sha>",
    "authenticators": [{facade, credential_id, public_key, aaguid, level,
    canon_ref?, accord_operations?}]}] — `accord_operations` (#7631, clé
    `ed25519` seulement) : opérations admises sous accord journalisé. Le canon est la référence complète : un authentificateur
    actif absent de la liste est révoqué ; un changement de clé révoque
    l'ancienne ligne et en crée une nouvelle. Une révocation est un UPDATE de
    la ligne : elle se sérialise avec les lectures sous verrou partagé (`FOR
    SHARE`) des réservations, des enregistrements de grants et des
    consommations de nonces.

    Une entrée invalide ne retire JAMAIS d'autorité par accident :

    * `members` doit être une liste (sinon ReceiptError, rien n'est écrit) ;
      une liste vide est un canon sans membre : tout est révoqué ;
    * un membre dont `authenticators` n'est pas une liste (absent, null,
      texte, objet…) **ou dont la liste contient UN élément invalide** (pas
      un objet ; façade, credential_id, clé, niveau ou aaguid invalides ;
      entrée **sans référence de commit** `canon_ref` = chemin@SHA ; même
      credential deux fois dans la liste) est GELÉ : constat d'erreur et
      aucune écriture pour ce membre — ni ajout, ni mise à jour, ni
      révocation de ses lignes actives. Une liste partiellement valide n'est
      donc pas appliquée en partie ;
    * seule une liste VALIDE qui omet un credential le révoque ; un membre
      absent de `members` voit ses credentials révoqués — sauf si une entrée
      de membre est illisible (titre invalide) : elle pourrait être ce membre,
      aucune révocation pour absence n'est alors faite ;
    * un credential déclaré par plusieurs membres, ou porté par une entrée
      invalide, n'est ni ajouté ni modifié ni révoqué, chez personne ;
    * `revoke_absent=False` (canon lu en partie : une fiche Member a pu
      échapper à la lecture) : aucune révocation pour absence du canon, comme
      pour une entrée de membre illisible ; une liste valide qui omet un
      credential le révoque toujours.

    Provenance des révocations : une ligne révoquée par la synchronisation
    note le commit du canon qui l'a constatée (`canon_ref` = la fiche du
    membre lue maintenant ; pour un membre absent, son ancien chemin au
    commit lu de sa source, `source_commits` = {membre du canon: commit}). Un
    hôte dont le canon est en retard peut ainsi être reconnu
    (`canon_sync.sync_authenticators`) avant de réactiver ce qui a été retiré.

    Canon (L44, décision 0031) : `canon` est le canon synchronisé ('' = canon
    par défaut, l'identifiant du canon sinon). Seules SES lignes sont lues,
    mises à jour et révoquées — « absent du canon » veut dire absent de CE
    canon : synchroniser A ne révoque jamais un humain, ni une passkey, de B.
    Les lignes ajoutées portent ce canon ; une même passkey déclarée par deux
    canons y a deux lignes, indépendantes.

    Renvoie {"added", "updated", "revoked", "unchanged", "frozen", "errors"}.
    """
    if not isinstance(lock, RegistryLock):
        raise RegistryLockError(
            "authenticator registry write refused: lock token expected "
            "(canon_sync.sync_authenticators) — nothing changed")
    db = lock.db
    try:
        held = registry_lock_held(db)
    except DbError as exc:              # psql : session de la transaction déjà close
        raise RegistryLockError(
            "authenticator registry write refused: registry lock "
            "cannot be checked (%s) — nothing changed" % exc) from exc
    if not held:
        raise RegistryLockError(
            "authenticator registry write refused: the session does not hold "
            "the registry lock (transaction closed, or lock taken outside a "
            "transaction) — nothing changed")
    if not isinstance(members, list):
        raise ReceiptError("members: list of members expected (nothing changed)")
    errors: list[str] = []
    desired: dict[tuple[str, str], dict] = {}
    protected: set[tuple[str, str]] = set()
    claimed: dict[tuple[str, str], int] = {}
    listed: set[str] = set()       # approbateurs lisibles dans le canon
    frozen: set[str] = set()       # approbateurs gelés : aucune écriture
    unreadable = False             # une entrée de membre sans titre lisible
    member_refs: dict[str, str] = {}   # approbateur → fiche Member lue (chemin@SHA)

    for index, member in enumerate(members):
        title = member.get("title") if isinstance(member, dict) else None
        if not isinstance(title, str) or not re.fullmatch(_NAME, title):
            errors.append("member #%d: invalid title %r" % (index, title))
            unreadable = True
            continue
        approver = "human:" + title
        listed.add(approver)
        member_ref = member.get("canon_ref")
        if isinstance(member_ref, str) and _CANON_REF_RE.fullmatch(member_ref):
            member_refs.setdefault(approver, member_ref)
        entries = member.get("authenticators")
        if not isinstance(entries, list):
            errors.append("%s: authenticators must be a list (%s)" % (
                approver, "absent" if "authenticators" not in member
                else type(entries).__name__))
            frozen.add(approver)
            continue
        records: dict[tuple[str, str], dict] = {}
        invalid = False
        for position, entry in enumerate(entries):
            where = "%s, authenticator #%d" % (approver, position)
            if not isinstance(entry, dict):
                errors.append("%s: object expected" % where)
                invalid = True
                continue
            facade = entry.get("facade")
            credential_id = entry.get("credential_id")
            if facade not in FACADES or not isinstance(credential_id, str) \
                    or not _CREDENTIAL_RE.fullmatch(credential_id):
                errors.append("%s: invalid facade or credential_id" % where)
                invalid = True
                continue
            identity = (facade, credential_id)
            claimed[identity] = claimed.get(identity, 0) + 1
            try:
                if identity in records:
                    raise ReceiptError("declared twice in the list")
                canon_ref = entry.get("canon_ref") or member.get("canon_ref")
                if not isinstance(canon_ref, str) or not _CANON_REF_RE.fullmatch(canon_ref):
                    raise ReceiptError("no canon commit reference (path@SHA)")
                raw = _b64_lenient(entry.get("public_key"), "public_key")
                parse_public_key(facade, raw)
                record = {
                    "approver": approver, "facade": facade, "credential_id": credential_id,
                    "public_key": b64u_encode(raw),
                    "key_fingerprint": hashlib.sha256(raw).hexdigest(),
                    "aaguid": _normalize_aaguid(entry.get("aaguid")),
                    "level": _normalize_level(entry.get("level")),
                    "canon_ref": canon_ref,
                    "canon": canon,
                    "accord_operations": _normalize_accord_operations(
                        facade, entry.get("accord_operations")),
                }
                # #11666 : opérations d'une clé d'appareil (decision-sign),
                # rangées dans la même colonne ; jamais avec accord_operations
                try:
                    device_ops = _decision_device.normalize_operations(
                        facade, entry.get("operations"))
                except ValueError as exc:
                    raise ReceiptError(str(exc)) from exc
                if device_ops:
                    record["accord_operations"] = device_ops
            except ReceiptError as exc:
                errors.append("%s (%s): %s" % (where, _label(approver, *identity), exc))
                protected.add(identity)
                invalid = True
                continue
            if facade == _decision_device.FACADE:
                # #11666 : une empreinte device-es256 révoquée n'est jamais
                # réenrôlée, même si l'entrée du canon ne porte plus
                # `operations` (champ retiré ou fiche antérieure) : la ligne
                # révoquée ne bloque pas l'INSERT (index partiel actif).
                revoked = _decision_device.revoked_refusal(
                    db, approver=approver, fp=record["key_fingerprint"])
                if revoked:
                    errors.append("%s (%s): device enrollment refused: %s"
                                  % (where, _label(approver, *identity), revoked))
                    protected.add(identity)
                    continue
            if (set(record["accord_operations"] or ()) & _decision_device.DEVICE_OPERATIONS) \
                    and facade == _decision_device.FACADE:
                # #11666 : refus en dur sans décision owner signée qui cite
                # (#11711 : pour toute opération d'appareil, mandate-set compris)
                # exactement cette empreinte ; l'entrée n'est pas appliquée
                # (ni ajout, ni modification, ni révocation), le reste du
                # membre l'est — une révocation n'attend jamais la preuve.
                refusal = _decision_device.enrollment_refusal(
                    db, approver=approver, credential_id=credential_id,
                    fp=record["key_fingerprint"],
                    decision_id=entry.get("enrollment_decision"),
                    operations=record["accord_operations"])
                if refusal:
                    errors.append("%s (%s): device enrollment refused: %s"
                                  % (where, _label(approver, *identity), refusal))
                    protected.add(identity)
                    continue
            records[identity] = record
        if invalid:
            frozen.add(approver)
            continue
        desired.update(records)

    for identity, count in claimed.items():
        if count > 1:
            errors.append("%s/%s declared %d times in the canon: rejected"
                          % (identity[0], identity[1], count))
            desired.pop(identity, None)
            protected.add(identity)
    # un membre déclaré deux fois, dont une fois invalide : rien de lui non plus
    for identity in [i for i, r in desired.items() if r["approver"] in frozen]:
        desired.pop(identity)
    if unreadable:
        errors.append("unreadable member entry: no revocation for absence from the canon "
                      "during this sync")

    result = {"added": [], "updated": [], "revoked": [], "unchanged": 0,
              "frozen": sorted(frozen), "errors": errors}
    # L44 (0031) : les lignes actives de CE canon seulement
    active = list_authenticators(db, canon=canon)
    store = storage.of(db).authenticators       # écritures par la transaction du jeton
    keep: set[tuple[str, str]] = set()
    for row in active:
        identity = (row["facade"], row["credential_id"])
        label = _label(row["approver"], *identity)
        if identity in protected or row["approver"] in frozen:
            continue
        wanted = desired.get(identity)
        if wanted and wanted["approver"] == row["approver"] \
                and wanted["public_key"] == row["public_key"]:
            keep.add(identity)
            if (wanted["level"], wanted["aaguid"], wanted["canon_ref"],
                    wanted["accord_operations"]) != (
                    row["level"], row.get("aaguid"), row.get("canon_ref"),
                    sorted(row.get("accord_operations") or ())):
                store.update_meta(row["id"], level=wanted["level"],
                                  aaguid=wanted["aaguid"], canon_ref=wanted["canon_ref"],
                                  accord_operations=wanted["accord_operations"])
                result["updated"].append(label)
            else:
                result["unchanged"] += 1
            continue
        if (unreadable or not revoke_absent) and row["approver"] not in listed:
            continue        # son entrée est peut-être celle qu'on n'a pas pu lire
        same = wanted if wanted and wanted["approver"] == row["approver"] else None
        reason = SYNC_REVOCATIONS[1] if same else SYNC_REVOCATIONS[0]
        if store.revoke(row["id"], reason=reason,
                        canon_ref=_revocation_ref(row, same, member_refs, source_commits)):
            result["revoked"].append(label)

    for identity, record in desired.items():
        if identity in keep:
            continue
        added = store.insert(record)
        label = _label(record["approver"], *identity)
        if added:
            result["added"].append(label)
        else:
            errors.append("%s: a concurrent active row already exists" % label)
    return result
