# SPDX-License-Identifier: AGPL-3.0-only
"""Connecteurs d'action (spec §7.3) : le seul endroit où ameesh touche le monde.

Un connecteur déclare :

* `name` : son nom, celui de la colonne `actions.connector` ;
* `dedupe` : `guaranteed` si le système externe déduplique sur la clé
  d'idempotence (une nouvelle tentative de la MÊME action est alors sans
  risque de doublon), `none` sinon ;
* `timeout` : au-delà, la porte considère l'issue inconnue ;
* `classify(operation, args)` : la classe par défaut d'une opération (la
  classe déclarée dans le canon prime) ;
* `execute(action, idempotency_key)` : l'effet ; la clé est TOUJOURS
  l'`action_id`. Renvoie une `Outcome` : `confirmed`, `failed` (échec
  CERTAIN, aucun effet) ou `unknown`. Dans le doute : `unknown`, jamais
  `failed`. Un échec de transport ANTÉRIEUR à l'écriture de la requête
  (résolution de nom, connexion refusée ou expirée, poignée de main TLS)
  lève `NotSentError` : la porte le règle `failed` (« not sent »), donc
  rejouable avec la même clé ;
* `reconcile(action)` : retrouve l'issue par une lecture ; `None` =
  introuvable, une `Outcome` `unknown` = lue mais rien de certain (son
  détail dit pourquoi) : la décision revient à un humain. Même règle
  qu'`execute` : `confirmed` sur preuve, `failed` sur échec certain.

La porte (`ameesh.actions`) appelle `execute` seulement après avoir écrit
`launched` en base ; une exception autre que `NotSentError`, un délai
dépassé ou une perte de connexion pendant l'appel donnent `unknown`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol, runtime_checkable

ACTION_CLASSES = ("read", "reversible", "irreversible", "costly")
#: gravité croissante : une classe demandée ne peut que relever celle du connecteur
SEVERITY = {"read": 0, "reversible": 1, "irreversible": 2, "costly": 3}
OUTCOMES = ("confirmed", "failed", "unknown")
DEDUPE = ("guaranteed", "none")
DEFAULT_TIMEOUT = 60.0


class ConnectorError(RuntimeError):
    """Connecteur inconnu ou mal configuré (jamais une issue d'action)."""


class NotSentError(RuntimeError):
    """Échec certain AVANT l'écriture de la requête : rien n'a été envoyé.

    Le connecteur la lève quand la résolution de nom, la connexion (refusée
    ou expirée) ou la poignée de main TLS échoue avant le premier octet de la
    requête : aucun effet n'a pu se produire. La porte règle alors la tentative
    `failed` avec le détail « not sent », libère une réservation et autorise
    `action retry <id> --standing` sous le MÊME `action_id`.

    Ne jamais la lever après l'écriture de la requête : un délai de lecture,
    une réponse perdue ou toute autre exception restent `unknown`, car l'effet
    peut avoir eu lieu. (Ce n'est pas une `ConnectorError` : ce n'est ni un
    connecteur inconnu ni une configuration invalide.)
    """

    #: code public de l'échec certain avant envoi (surface 1.8, #8342)
    code = "not-sent"


@dataclass(frozen=True)
class Action:
    """Ce que le connecteur voit d'une action : son identité, rien d'autre."""

    action_id: str
    project: str
    connector: str
    operation: str
    target: str
    args: dict
    action_class: str
    amount: Optional[int] = None
    currency: Optional[str] = None
    policy_version: str = "1"
    attempt: int = 0
    work_item: Optional[int] = None
    #: #7865 : description de la dépense, copiée dans l'action (jamais lue du
    #: connecteur comme une autorisation ; la porte décide sur la ligne)
    recurrence: str = "once"
    spend_provider: str = ""
    spend_purpose: str = ""


@dataclass(frozen=True)
class Outcome:
    """Issue d'un appel ou d'une réconciliation."""

    state: str
    external_ref: Optional[str] = None
    detail: str = ""
    extra: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.state not in OUTCOMES:
            raise ConnectorError("outcome unknown to the protocol: %r (%s)"
                                 % (self.state, ", ".join(OUTCOMES)))

    @classmethod
    def confirmed(cls, external_ref: Optional[str] = None, detail: str = "") -> "Outcome":
        return cls("confirmed", external_ref, detail)

    @classmethod
    def failed(cls, detail: str, external_ref: Optional[str] = None) -> "Outcome":
        return cls("failed", external_ref, detail)

    @classmethod
    def unknown(cls, detail: str, external_ref: Optional[str] = None) -> "Outcome":
        return cls("unknown", external_ref, detail)


@runtime_checkable
class Connector(Protocol):
    name: str
    dedupe: str

    def classify(self, operation: str, args: dict) -> str: ...

    def execute(self, action: Action, idempotency_key: str) -> Outcome: ...

    def reconcile(self, action: Action) -> Optional[Outcome]: ...


@dataclass(frozen=True)
class ModuleConnector:
    """An installed connector keeps its provider when the registry changes."""
    provider: str
    inner: Connector

    @property
    def name(self):
        return self.inner.name

    @property
    def dedupe(self):
        return self.inner.dedupe

    @property
    def timeout(self):
        return timeout_of(self.inner)

    def classify(self, operation, args):
        return self.inner.classify(operation, args)

    def execute(self, action, idempotency_key):
        return self.inner.execute(action, idempotency_key)

    def reconcile(self, action):
        return self.inner.reconcile(action)


def timeout_of(connector) -> float:
    value = getattr(connector, "timeout", None)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def check(connector) -> None:
    """Refuse un objet qui ne respecte pas le protocole (avant toute écriture)."""
    if (not isinstance(connector, Connector)
            or any(not callable(getattr(connector, method, None))
                   for method in ("classify", "execute", "reconcile"))):
        raise ConnectorError("object %r: not a connector (name, dedupe, classify, execute, "
                             "reconcile)" % (connector,))
    if getattr(connector, "dedupe", None) not in DEDUPE:
        raise ConnectorError("connector %s: dedupe %r (guaranteed or none)"
                             % (getattr(connector, "name", "?"), getattr(connector, "dedupe", None)))


#: action connectors served by the core itself; every other name comes from the
#: module registry (the development module declares `git-merge`, L100 T1 #4382)
CORE_NAMES = ("shell-noop",)

#: Historical names kept for callers; the CLI resolves installed module names
#: through the registry rather than fixing this list as parser choices.
NAMES = ("shell-noop", "git-merge")


def get(name: str, **options) -> Connector:
    """Instancie un connecteur d'action : le cœur (`shell-noop`) ou un
    fournisseur de module lu par le registre (`git-merge`, module `dev`)."""
    if name in CORE_NAMES:
        from .shell_noop import ShellNoopConnector
        return ShellNoopConnector(**options)
    from ..modules import registry
    found = registry.action_connectors()
    entry = found.get(name)
    if entry is None:
        raise ConnectorError("unknown connector: %r (module connector is not installed; known: %s)"
                             % (name, ", ".join(sorted([*CORE_NAMES, *found]))))
    _provider, connector = entry
    instance = connector(**options)
    check(instance)
    if instance.name != name:
        raise ConnectorError("module connector %r declares name %r" % (name, instance.name))
    if name == "git-merge":
        return instance  # Existing development API and aliases remain stable.
    return ModuleConnector(_provider, instance)
