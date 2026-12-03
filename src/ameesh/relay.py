# SPDX-License-Identifier: AGPL-3.0-only
"""Relais de modèle du serveur du mesh (lot L111, étude de l'exécuteur médié §5).

Un appareil prêté (Nexlink Compute) fait tourner un agent payé au token sans
jamais détenir la clé du fournisseur : son harnais appelle le **relais**, sur
le serveur du mesh, avec un **jeton de session** court ; le relais vérifie le
jeton, le modèle et le budget, ajoute la vraie clé et transmet le flux.

    POST /api/exec/v1/llm/deepseek/v1/messages   jeton de session — le tour
    GET  /api/exec/v1/llm/deepseek/v1/models     jeton de session — modèles admis

**Format.** `dsh` (0.2.0-rc.2) parle le protocole *Messages* (compatible
Anthropic : `POST {base}/v1/messages`, clé dans `x-api-key`, flux SSE
`message_start` … `message_delta` … `message_stop`), PAS le
`chat/completions` d'OpenAI qu'envisageait l'étude. Il lit l'URL de base dans
`DEEPSEEK_BASE_URL` et la clé dans `DEEPSEEK_API_KEY` (l'environnement de
lancement prime sur le magasin d'identifiants de `$DSH_HOME`) : vérifié par
essai réel, voir EXPLOITATION.md. Le relais vers l'API officielle vise
`https://api.deepseek.com/anthropic`.

**Contrat, dans l'ordre de traitement :**

1. *Jeton* : `x-api-key` (ou `Authorization: Bearer`) est un jeton de
   session ; `TokenVerifier.verify_token(jeton) -> Identity` (enrôlement et
   émission : L110 ; ici une interface et un bouchon `StaticTokens`). Le
   vérificateur refuse un jeton échu, révoqué ou dont le bail n'est plus
   courant. Échec → 401.
2. *Débit* : seau à jetons par agent (requêtes par minute) et nombre de flux
   simultanés par agent bornés → 429 avec `Retry-After`.
3. *Taille* : `Content-Length` obligatoire et borné (413 sans lecture), JSON
   objet seul (400).
4. *Modèle* : `model` doit être admis pour l'agent et l'hôte
   (`ModelPolicy.refusal`) : la politique `models` de la fiche Host (motifs)
   ∩ le modèle de la persona (défaut du descripteur s'il n'en déclare pas) →
   403. `max_tokens` est plafonné.
5. *Budget* (L70, `budget_limits`) : avant chaque requête, la dépense payée au
   token est relue (plafonds du mesh par heure et par jour, plafonds de
   l'agent, `budget_usd_per_day` de la persona) ; atteint → 402 ; dépense
   illisible → 503 (fail-closed).
6. *Clé* : lue dans les secrets du serveur (`ServerSecrets` : fichier privé
   0600 ou variable de l'environnement du service), **jamais dans le
   canon** ; elle ne figure dans aucune réponse ni aucun journal.
7. *Flux* : la réponse du fournisseur est recopiée telle quelle, ligne à
   ligne, au fil de l'eau ; seuls `content-type` et `request-id` sont
   repris de ses en-têtes.
8. *Mesure* : l'usage que renvoie le fournisseur (`input_tokens`,
   `cache_read_input_tokens`, `cache_creation_input_tokens`, `output_tokens`,
   modèle réel) est relevé dans le flux et écrit dans `turn_costs` avec
   `source = 'relay'`, l'agent, le tour et le bail (`executor`,
   `lease_owner`, `lease_epoch`) : c'est la ligne qui fait foi au plafond.
   Un flux coupé avant le relevé final est compté par excès (fail-closed).
   Une écriture en échec garde la dépense en mémoire, comptée au plafond et
   réessayée à la requête suivante.

Le relais est un module **séparé** : `Relay.handle(handler)` traite une
requête sur n'importe quel `BaseHTTPRequestHandler`, pour être monté sous
`/api/exec/v1/llm/` par le serveur de l'API d'exécuteur (L108) ; en
attendant, `python -m ameesh.relay serve` le sert seul (voir `main`).

Côté appareil, `apply_turn_env` pose au lancement de chaque tour l'URL du
relais et un jeton court dans l'environnement du harnais — jamais sur disque.
"""
from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import http.client
import importlib
import json
import logging
import math
import os
import re
import stat
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Protocol

from . import cost as cost_mod
from . import storage

log = logging.getLogger("ameesh.relay")

#: préfixe des routes du relais dans l'API d'exécuteur
PREFIX = "/api/exec/v1/llm/"

#: fin effective d'un tour médié : le jeton de tour est la seule preuve
END_PATH = PREFIX + "turn/end"

#: fournisseurs relayés : nom de route → (harnais du grand livre, amont par défaut)
PROVIDERS = {
    "plan": {"harness": "codex",
             "upstream": "https://chatgpt.com/backend-api/codex",
             "upstream_env": "AMEESH_RELAY_PLAN_UPSTREAM"},
    "deepseek": {"harness": "deepseek",
                 "upstream": "https://api.deepseek.com/anthropic",
                 "upstream_env": "AMEESH_RELAY_DEEPSEEK_UPSTREAM",
                 "key_env": "DEEPSEEK_API_KEY",
                 "key_file_env": "AMEESH_RELAY_DEEPSEEK_KEY_FILE"},
    "api_key": {"harness": "codex", "upstream": "https://api.openai.com/v1",
                "upstream_env": "AMEESH_RELAY_OPENAI_UPSTREAM",
                "key_env": "OPENAI_API_KEY", "key_file_env": "AMEESH_RELAY_OPENAI_KEY_FILE"},
}

#: côté appareil : variables du harnais qui portent l'URL du relais et le jeton
HARNESS_ENV = {
    "deepseek": {"provider": "deepseek", "base_url": "DEEPSEEK_BASE_URL",
                 "key": "DEEPSEEK_API_KEY"},
}

#: en-têtes du client recopiés vers le fournisseur (tout le reste est retiré :
#: identifiants de l'appareil, télémétrie, cookies…)
FORWARD_HEADERS = ("anthropic-version", "anthropic-beta")
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"

DEFAULT_MAX_BODY = 32 * 1024 * 1024
DEFAULT_MAX_TOKENS = 65536
DEFAULT_RATE_PER_MINUTE = 120
DEFAULT_CONCURRENCY = 2
DEFAULT_UPSTREAM_TIMEOUT = 300.0
#: plafond d'une réponse non-flux lue en entier (corps JSON, erreurs)
MAX_BUFFERED_RESPONSE = 8 * 1024 * 1024
#: plafond d'une réponse en flux (octets recopiés)
DEFAULT_MAX_STREAM = 256 * 1024 * 1024

# Separate from CLI accounts: this key belongs to the relay service.
CREDENTIAL_ACCOUNT = "relay"
AUTH_BLOCKED = "relay_auth_blocked"

_TURN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


# ==========================================================================
# identité : le jeton de session (L110)
# ==========================================================================

@dataclass(frozen=True)
class Identity:
    """Ce que prouve un jeton de session : quel exécuteur, quel hôte, quel
    agent, sous quel bail, pour quel tour (facultatif)."""

    executor: str
    host: str
    agent: str
    lease_owner: str
    lease_epoch: int
    turn: str | None = None
    expires_ts: float | None = None


class TokenError(Exception):
    """Jeton absent, inconnu, échu, révoqué ou bail périmé (→ 401)."""


class TokenVerifier(Protocol):
    def verify_token(self, token: str) -> Identity:
        """L'identité portée par ce jeton, ou `TokenError`.

        Contrat pour L110 : rejeter un jeton échu ou révoqué, et un jeton dont
        le bail (agent, owner, epoch) n'est plus le bail courant de l'agent."""


class StaticTokens:
    """Bouchon de `TokenVerifier` (tests, banc) : jeton → identité, en mémoire."""

    def __init__(self, tokens: dict | None = None, clock: Callable[[], float] = time.time):
        self.tokens = dict(tokens or {})
        self.clock = clock

    def verify_token(self, token: str) -> Identity:
        identity = self.tokens.get(token or "")
        if identity is None:
            raise TokenError("jeton inconnu")
        if identity.expires_ts is not None and identity.expires_ts <= self.clock():
            raise TokenError("jeton échu")
        return identity


class ExecutorTokens:
    """`TokenVerifier` sur l'identité des exécuteurs (L110), monté par
    `ameesh serve` : le jeton est vérifié par `identity.verify_token`
    (`kind="session"` : échu, révoqué, bail perdu ou epoch changé → refus),
    puis le bail est relu en base (`lease_owner`, même agent, même epoch,
    owner de cet exécuteur, vivant) : c'est cet owner qui est inscrit au
    grand livre.

    `verify(token) -> Principal` lève `AuthError` ; `lease(principal) ->
    owner | None`."""

    def __init__(self, verify: Callable[[str], object],
                 lease: Callable[[object], str | None]):
        self._verify = verify
        self._lease = lease

    def verify_token(self, token: str) -> Identity:
        from .mediated_executor.interfaces import AuthError
        try:
            principal = self._verify(token)
        except AuthError as exc:
            raise TokenError(exc.code) from None
        if getattr(principal, "kind", None) != "session" or not principal.agent:
            raise TokenError("jeton de session attendu")
        owner = self._lease(principal)
        if not owner:
            raise TokenError("bail du jeton de session terminé")
        return Identity(executor=principal.executor_id, host=principal.host,
                        agent=principal.agent, lease_owner=owner,
                        lease_epoch=int(principal.epoch),
                        expires_ts=principal.expires_ts or None)


# ==========================================================================
# modèles admis
# ==========================================================================

class ModelPolicy(Protocol):
    def refusal(self, identity: Identity, model: str) -> str:
        """'' si `model` est admis pour cet agent sur cet hôte, sinon la raison."""

    def admitted(self, identity: Identity) -> list[str]:
        """Les motifs de modèles admis (pour `GET /v1/models`)."""

    def daily_usd(self, identity: Identity) -> float | None:
        """`budget_usd_per_day` de la persona, ou None."""


class StaticPolicy:
    """Politique en mémoire : `{agent: [motifs]}` (tests, banc)."""

    def __init__(self, models: dict, daily: dict | None = None):
        self.models = {k: list(v) for k, v in models.items()}
        self.daily = dict(daily or {})

    def admitted(self, identity: Identity) -> list[str]:
        return list(self.models.get(identity.agent) or [])

    def refusal(self, identity: Identity, model: str) -> str:
        patterns = self.admitted(identity)
        if model and any(fnmatch.fnmatchcase(model, p) for p in patterns):
            return ""
        return "modèle %s non admis pour %s (admis : %s)" % (
            model or "absent", identity.agent, ", ".join(patterns) or "aucun")

    def daily_usd(self, identity: Identity) -> float | None:
        return self.daily.get(identity.agent)


class CanonPolicy:
    """Politique tirée du canon : persona ∩ politique `models` de la fiche Host.

    * la persona et l'hôte doivent exister dans le canon, le harnais de la
      persona doit être celui du fournisseur relayé, et le placement ne doit
      violer aucune règle de l'hôte (`canon.placement_violations`) ;
    * modèle admis = le modèle de la persona (sinon le défaut du descripteur
      du harnais), s'il passe aussi les motifs `policy.models` de l'hôte.

    `canon` est un appelable qui rend le canon courant (relu à chaud par le
    serveur) : la politique suit le canon approuvé, jamais une déclaration de
    l'appareil.
    """

    def __init__(self, canon: Callable[[], object], harness: str = "deepseek"):
        self.canon = canon
        self.harness = harness

    def _lookup(self, identity: Identity):
        from . import canon as canon_mod
        current = self.canon()
        persona = next((a for a in getattr(current, "agents", []) or []
                        if a.title == identity.agent), None)
        host = next((h for h in getattr(current, "hosts", []) or []
                     if h.title == identity.host), None)
        if persona is None:
            return None, None, "persona %s absente du canon" % identity.agent
        if host is None:
            return None, None, "hôte %s absent du canon" % identity.host
        if (persona.harness or "") != self.harness:
            return None, None, "persona %s : harnais %s, pas %s" % (
                identity.agent, persona.harness or "non déclaré", self.harness)
        # le placement est jugé avec le modèle que l'exécuteur passera
        # vraiment (celui de la persona, sinon le défaut du descripteur, L60)
        effective = {"harness": persona.harness, "provider": persona.provider,
                     "model": self._persona_model(persona) or None,
                     "credential_mode": persona.credential_mode}
        violations = canon_mod.placement_violations(effective, host)
        if violations:
            return None, None, "; ".join(violations)
        return persona, host, ""

    def _persona_model(self, persona) -> str:
        if persona.model:
            return persona.model
        # même défaut que l'exécuteur (L60) : celui du descripteur du harnais
        from . import harnesses
        descriptor = harnesses.get(self.harness)
        return descriptor.default_of("model") if descriptor is not None else ""

    def admitted(self, identity: Identity) -> list[str]:
        persona, host, problem = self._lookup(identity)
        if problem:
            return []
        model = self._persona_model(persona)
        patterns = host.policy.models
        if not model:
            return []
        if patterns is not None and not any(fnmatch.fnmatchcase(model, p) for p in patterns):
            return []
        return [model]

    def refusal(self, identity: Identity, model: str) -> str:
        persona, host, problem = self._lookup(identity)
        if problem:
            return problem
        admitted = self.admitted(identity)
        if model and model in admitted:
            return ""
        return "modèle %s non admis pour %s sur %s (admis : %s)" % (
            model or "absent", identity.agent, identity.host, ", ".join(admitted) or "aucun")

    def daily_usd(self, identity: Identity) -> float | None:
        persona, _host, problem = self._lookup(identity)
        if problem or persona is None:
            return None
        return persona.budget_usd_per_day


# ==========================================================================
# secrets du serveur
# ==========================================================================

class SecretError(Exception):
    """Clé du fournisseur indisponible sur le serveur (→ 503)."""


class ServerSecrets:
    """La clé d'un fournisseur, lue côté serveur seulement.

    Ordre : fichier privé nommé par `AMEESH_RELAY_<FOURNISSEUR>_KEY_FILE`
    (mode 0600 exigé, comme `api_key_env`/`key_file` des comptes), sinon la
    variable de l'environnement **du service** (`DEEPSEEK_API_KEY`). Jamais le
    canon, jamais la base. Relue à chaque requête : une rotation de clé prend
    effet sans redémarrage.
    """

    def __init__(self, environ: dict | None = None):
        self.environ = os.environ if environ is None else environ

    def key(self, provider: str) -> str:
        spec = PROVIDERS.get(provider)
        if spec is None:
            raise SecretError("fournisseur inconnu")
        path = (self.environ.get(spec["key_file_env"]) or "").strip()
        if path:
            try:
                info = os.stat(path)
                if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                    raise SecretError("fichier de clé lisible par d'autres (chmod 600)")
                with open(path, encoding="utf-8") as fh:
                    value = fh.read().strip()
            except OSError as exc:
                raise SecretError("fichier de clé illisible (%s)" % exc.strerror) from None
        else:
            value = (self.environ.get(spec["key_env"]) or "").strip()
        if not value:
            raise SecretError("clé du fournisseur absente du serveur")
        return value


# ==========================================================================
# mesure de l'usage
# ==========================================================================

@dataclass
class Usage:
    model: str = ""
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    output_tokens: int = 0
    #: le relevé final (`message_delta`, ou corps complet) a été vu
    complete: bool = False
    #: le début (`message_start`, ou corps complet) a été vu
    started: bool = False
    #: caractères produits vus dans le flux (diagnostic, pas une borne de jetons)
    produced_chars: int = 0

    @property
    def billed_input(self) -> int:
        """Jetons d'entrée au tarif plein : l'écriture de cache est comptée
        comme de l'entrée (DeepSeek n'a pas de tarif d'écriture distinct)."""
        return self.input_tokens + self.cache_creation_tokens


def _int(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, number)


class UsageMeter:
    """Relève l'usage dans les événements du protocole Messages.

    `message_start.message.usage` porte l'entrée (et le cache) ;
    `message_delta.usage` porte la sortie **cumulée** (et, chez certains
    fournisseurs, l'entrée répétée) : on garde le maximum de chaque compteur.
    """

    def __init__(self, requested_model: str):
        self.usage = Usage(model=requested_model)

    def _absorb(self, usage: dict) -> None:
        if not isinstance(usage, dict):
            return
        u = self.usage
        u.input_tokens = max(u.input_tokens, _int(usage.get("input_tokens")))
        u.cache_read_tokens = max(u.cache_read_tokens, _int(usage.get("cache_read_input_tokens")))
        u.cache_creation_tokens = max(u.cache_creation_tokens,
                                      _int(usage.get("cache_creation_input_tokens")))
        u.output_tokens = max(u.output_tokens, _int(usage.get("output_tokens")))

    def event(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if kind == "message_start":
            message = data.get("message") or {}
            if isinstance(message, dict):
                if message.get("model"):
                    self.usage.model = str(message["model"])[:200]
                self._absorb(message.get("usage") or {})
            self.usage.started = True
        elif kind == "message_delta":
            usage = data.get("usage") or {}
            self._absorb(usage)
            self.usage.complete = self.usage.complete or self._has_output(usage)
        elif kind == "content_block_delta":
            delta = data.get("delta") or {}
            if isinstance(delta, dict):
                for key in ("text", "thinking", "partial_json"):
                    value = delta.get(key)
                    if isinstance(value, str):
                        self.usage.produced_chars += len(value)

    def sse_line(self, line: bytes) -> None:
        """Une ligne du flux SSE (`data: {...}`)."""
        if not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            return
        try:
            self.event(json.loads(payload))
        except ValueError:
            return

    def body(self, raw: bytes) -> None:
        """Une réponse complète (requête sans flux)."""
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if isinstance(data, dict):
            if data.get("model"):
                self.usage.model = str(data["model"])[:200]
            usage = data.get("usage") or {}
            self._absorb(usage)
            self.usage.started = True
            self.usage.complete = self._has_output(usage)

    @staticmethod
    def _has_output(usage) -> bool:
        """A final event without a valid output count is not a usage report."""
        return (isinstance(usage, dict) and type(usage.get("output_tokens")) is int
                and usage["output_tokens"] >= 0)


class ResponsesUsageMeter(UsageMeter):
    """Measure the final Responses event without changing its streamed bytes."""

    def __init__(self, model: str):
        super().__init__(model)
        self.terminal_seen = False

    def event(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        if data.get('type') == 'error':
            self.terminal_seen = True
            return
        if data.get('type') not in ('response.completed', 'response.incomplete', 'response.failed'):
            return
        self.terminal_seen = True
        response = data.get('response')
        if not isinstance(response, dict):
            return
        self._response(response)

    def _response(self, response):
        if response.get('model'):
            self.usage.model = str(response['model'])[:200]
        usage = response.get('usage')
        if not isinstance(usage, dict):
            return
        self.usage.output_tokens = max(self.usage.output_tokens, _int(usage.get('output_tokens')))
        details = usage.get('input_tokens_details')
        cached = 0
        total = usage.get('input_tokens')
        if (isinstance(details, dict) and type(total) is int and total >= 0
                and type(details.get('cached_tokens')) is int
                and 0 <= details['cached_tokens'] <= total):
            cached = details['cached_tokens']
            self.usage.cache_read_tokens = max(self.usage.cache_read_tokens, cached)
        # Responses includes cached tokens in input_tokens, whereas the ledger
        # records full-price and cached input separately.
        self.usage.input_tokens = max(self.usage.input_tokens,
                                      _int(usage.get('input_tokens')) - cached)
        self.usage.started |= type(usage.get('input_tokens')) is int and usage['input_tokens'] >= 0
        self.usage.complete |= self._has_output(usage)

    def body(self, raw: bytes) -> None:
        try:
            response = json.loads(raw)
        except ValueError:
            return
        if isinstance(response, dict):
            self._response(response)


def price_usage(usage: Usage, harness: str, prices: dict, started: float | None = None,
                ended: float | None = None) -> float:
    """Coût en dollars : barème × jetons ; un modèle inconnu du barème est
    facturé au majorant de sa famille (0019 §3, fail-closed). #513 : une
    requête entièrement en heures creuses (`started` à `ended`) paie le prix
    creux de son modèle."""
    model = usage.model or ""
    triplet = prices[model] if model in prices else cost_mod.max_price_of(prices, harness)
    if model in prices:
        triplet = cost_mod.period_price(prices, model, started, ended) or triplet
    return (usage.billed_input * triplet[0] + usage.cache_read_tokens * triplet[1]
            + usage.output_tokens * triplet[2]) / 1_000_000.0


def settle(usage: Usage, request_bytes: int, max_tokens: int) -> Usage:
    """L'usage à facturer, complété par excès quand le flux a été coupé.

    Sans relevé d'entrée : un jeton pour trois octets de requête. Sans relevé
    final de sortie : le plafond demandé, sans réduire un compteur observé
    supérieur. Le texte reçu ne borne ni les jetons Unicode ni la génération
    facturée en amont après une déconnexion de l'appareil.
    """
    out = dataclasses.replace(usage)
    if not out.started:
        out.input_tokens = max(out.input_tokens, int(math.ceil(request_bytes / 3.0)))
    if not out.complete:
        out.output_tokens = max(out.output_tokens, max_tokens)
    return out


# ==========================================================================
# débit
# ==========================================================================

class Limiter:
    """Seau à jetons par agent (requêtes/minute) et flux simultanés par agent."""

    def __init__(self, per_minute: int, concurrency: int,
                 clock: Callable[[], float] = time.monotonic):
        self.per_minute = max(1, int(per_minute))
        self.concurrency = max(1, int(concurrency))
        self.clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}
        self._active: dict[str, int] = {}

    def take(self, key: str) -> float:
        """0 si la requête passe, sinon le délai conseillé (secondes)."""
        with self._lock:
            now = self.clock()
            tokens, at = self._buckets.get(key, (float(self.per_minute), now))
            tokens = min(float(self.per_minute), tokens + (now - at) * self.per_minute / 60.0)
            if tokens < 1.0:
                self._buckets[key] = (tokens, now)
                return (1.0 - tokens) * 60.0 / self.per_minute
            self._buckets[key] = (tokens - 1.0, now)
            return 0.0

    def enter(self, key: str) -> bool:
        with self._lock:
            if self._active.get(key, 0) >= self.concurrency:
                return False
            self._active[key] = self._active.get(key, 0) + 1
            return True

    def leave(self, key: str) -> None:
        with self._lock:
            left = self._active.get(key, 0) - 1
            if left > 0:
                self._active[key] = left
            else:
                self._active.pop(key, None)


# ==========================================================================
# le relais
# ==========================================================================

@dataclass
class RelayConfig:
    upstreams: dict = dataclasses.field(default_factory=dict)
    max_body: int = DEFAULT_MAX_BODY
    max_tokens: int = DEFAULT_MAX_TOKENS
    rate_per_minute: int = DEFAULT_RATE_PER_MINUTE
    concurrency: int = DEFAULT_CONCURRENCY
    upstream_timeout: float = DEFAULT_UPSTREAM_TIMEOUT
    max_stream: int = DEFAULT_MAX_STREAM
    #: #9725 : spool des bundles de workspace (relay et coureur sur le même
    #: hôte et le même utilisateur) ; vide = `<state_dir>/sandbox-workspace`.
    workspace_spool: str = ""

    @classmethod
    def from_env(cls, environ: dict | None = None) -> "RelayConfig":
        env = os.environ if environ is None else environ

        def number(name: str, default, kind=int):
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            try:
                value = kind(raw)
            except ValueError:
                raise SystemExit("%s : nombre attendu" % name) from None
            if value <= 0:
                raise SystemExit("%s : valeur strictement positive attendue" % name)
            return value

        upstreams = {name: (env.get(spec["upstream_env"]) or spec["upstream"]).rstrip("/")
                     for name, spec in PROVIDERS.items()}
        return cls(upstreams=upstreams,
                   max_body=number("AMEESH_RELAY_MAX_BODY", DEFAULT_MAX_BODY),
                   max_tokens=number("AMEESH_RELAY_MAX_TOKENS", DEFAULT_MAX_TOKENS),
                   rate_per_minute=number("AMEESH_RELAY_RATE", DEFAULT_RATE_PER_MINUTE),
                   concurrency=number("AMEESH_RELAY_CONCURRENCY", DEFAULT_CONCURRENCY),
                   upstream_timeout=number("AMEESH_RELAY_UPSTREAM_TIMEOUT",
                                           DEFAULT_UPSTREAM_TIMEOUT, float),
                   max_stream=number("AMEESH_RELAY_MAX_STREAM", DEFAULT_MAX_STREAM),
                   workspace_spool=(env.get("AMEESH_WORKSPACE_SPOOL") or "").strip())


class Refused(Exception):
    """Refus d'une requête : statut HTTP, type d'erreur (format Messages), raison."""

    def __init__(self, status: int, kind: str, message: str, retry_after: float = 0.0):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        self.retry_after = retry_after


class _SandboxFallback(Exception):
    """The plan failed before the relay exposed a response to the Job."""


def check_upstream(url: str) -> None:
    """HTTPS exigé, sauf boucle locale (faux fournisseur des essais)."""
    parts = urllib.parse.urlsplit(url)
    loopback = parts.hostname in ("127.0.0.1", "::1", "localhost")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("URL d'amont invalide : %s" % url)
    if parts.scheme != "https" and not loopback:
        raise ValueError("amont en clair hors boucle locale refusé : %s" % url)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("URL d'amont : ni identifiants, ni requête, ni fragment")


class Relay:
    """Le relais : vérifie, borne, transmet, mesure, enregistre.

    `db` : connexion `ameesh.db` (grand livre, plafonds) ; `cfg` : la
    configuration de l'hôte serveur (`budget_usd_per_hour`…, défauts des
    plafonds du mesh). L'amont est une URL par fournisseur
    (`RelayConfig.upstreams`) : le faux fournisseur local des essais.
    """

    def __init__(self, *, verifier: TokenVerifier, policy: ModelPolicy, db, cfg,
                 secrets: ServerSecrets | None = None, config: RelayConfig | None = None,
                 prices: dict | None = None, budget_cache=None,
                 paid_harnesses: Callable[[], tuple] | None = None):
        from . import budget as budget_mod
        self.verifier = verifier
        self.policy = policy
        self.plan_policy = (CanonPolicy(policy.canon, harness="codex")
                            if isinstance(policy, CanonPolicy) else policy)
        self.db = db
        self.cfg = cfg
        self.secrets = secrets or ServerSecrets()
        self.config = config or RelayConfig.from_env()
        for url in self.config.upstreams.values():
            check_upstream(url)
        #: #9725 : le spool est un dossier de CET hôte ; le coureur y dépose le
        #: bundle du tour et le relais le sert une fois.  Un relais sans
        #: `state_dir` (banc) le reçoit par `AMEESH_WORKSPACE_SPOOL`.
        state_dir = str(getattr(cfg, "state_dir", "") or "")
        self.workspace_spool = self.config.workspace_spool or (
            os.path.join(state_dir, "sandbox-workspace") if state_dir else "")
        self.prices = prices if prices is not None else cost_mod.load_prices(
            os.environ.get("AMEESH_PRICES"))
        self.budget_cache = budget_cache or budget_mod.Cache()
        self.paid_harnesses = paid_harnesses or cost_mod.paid_harnesses_of
        self.limiter = Limiter(self.config.rate_per_minute, self.config.concurrency)
        self._db_lock = threading.Lock()
        #: dépenses mesurées dont l'écriture a échoué : comptées au plafond et
        #: réécrites à la requête suivante (jamais perdues tant que le
        #: processus vit)
        self._unrecorded: list[dict] = []

    # -- entrée -------------------------------------------------------------
    def handle(self, handler: BaseHTTPRequestHandler) -> None:
        """Traite une requête dont le chemin commence par `PREFIX`."""
        from . import db as db_mod
        identity = None
        slot = False
        seat = None
        seat_watch = None
        seat_timer = None
        try:
            if (handler.command == 'POST' and
                    urllib.parse.urlsplit(handler.path).path == PREFIX + 'sandbox/admit'):
                self._sandbox_admit(handler)
                return
            if (handler.command == 'POST' and
                    urllib.parse.urlsplit(handler.path).path == PREFIX + 'sandbox/v1/responses'):
                self._sandbox_responses(handler)
                return
            if (handler.command == 'POST' and
                    urllib.parse.urlsplit(handler.path).path == END_PATH):
                self._relay_end(handler)
                return
            # The existing DeepSeek Messages relay already serves a sandbox
            # turn token (amsb1.); #9659 only fences it on the admitted tier.
            # A session/plan token keeps the legacy route below.
            from . import sandbox_relay
            if (handler.command == 'POST'
                    and (urllib.parse.urlsplit(handler.path).path.rstrip('/')
                         == PREFIX + 'deepseek/v1/messages')
                    and self._request_token(handler).startswith(sandbox_relay.PREFIX)):
                self._sandbox_messages(handler)
                return
            if (handler.command == 'GET'
                    and urllib.parse.urlsplit(handler.path).path.startswith(
                        PREFIX + 'workspace/')):
                self._workspace_bundle(handler)
                return
            provider, rest = self._route(handler)
            from . import migrations
            try:
                # GET /models only reads policy/credential health; POST writes costs.
                if handler.command != "GET":
                    with self._db_lock:
                        migrations.require_compatible_writer(self.db)
            except db_mod.DbError as exc:
                log.error("relay writer admission refused (%s)", type(exc).__name__)
                raise Refused(503, "api_error", "relay schema compatibility unavailable") from None
            grant = self._plan_grant(handler) if provider == "plan" else None
            identity = grant.identity if grant else self._authenticate(handler, tier=provider)
            wait = self.limiter.take(identity.agent)
            if wait:
                raise Refused(429, "rate_limit_error", "débit du relais dépassé", wait)
            if handler.command == "GET":
                self._check_credentials(provider)
                self._models(handler, identity)
                return
            raw = self._read_body(handler)
            body = self._parse(raw)
            model = body.get("model")
            if not isinstance(model, str) or not model:
                raise Refused(400, "invalid_request_error", "champ model absent")
            try:
                model_policy = self.plan_policy if provider == "plan" else self.policy
                reason = model_policy.refusal(identity, model)
            except Exception as exc:  # canon illisible : rien n'est admis
                log.error("relais : politique illisible (%s)", type(exc).__name__)
                raise Refused(503, "api_error", "politique des modèles illisible") from None
            if reason:
                log.warning("relais : refus de modèle (%s, %s) : %s",
                            identity.agent, identity.host, reason)
                raise Refused(403, "permission_error", reason)
            cap = self.config.max_tokens
            token_field = "max_output_tokens" if provider == "plan" else "max_tokens"
            asked = body.get(token_field)
            if provider != "plan" and (not isinstance(asked, int) or asked <= 0 or asked > cap):
                body[token_field] = cap
            elif provider == "plan" and asked is not None and (type(asked) is not int or asked <= 0 or asked > cap):
                raise Refused(400, "invalid_request_error", "invalid max_output_tokens")
            self._check_budget(identity, provider)
            if provider != "plan":
                self._check_credentials(provider)
            if not self.limiter.enter(identity.agent):
                raise Refused(429, "rate_limit_error", "trop de flux simultanés pour cet agent", 1.0)
            slot = True
            account_id = None
            if grant:
                from . import accounts, mediated_plan_auth, mediated_relay_grants
                from .mediated_relay_heartbeat import SeatHeartbeat
                auth = handler.headers.get('authorization') or ''
                token = auth[7:].strip()
                try:
                    profiles = mediated_plan_auth.usable_accounts(self.cfg, grant.responsible)
                    with self._db_lock:
                        grant, generation, digest = mediated_relay_grants.begin_plan_request(
                            self.db, token, cfg=self.cfg, probed=profiles)
                except TokenError:
                    raise Refused(401, "authentication_error", "jeton refusé") from None
                if digest is None:
                    provider = 'api_key'
                    self._check_budget(identity, provider)
                    self._check_credentials(provider)
                    try:
                        key = self.secrets.key(provider)
                    except SecretError:
                        raise Refused(503, 'api_error', 'relais indisponible') from None
                else:
                    seat = (digest, generation)
                    def renew_seat():
                        connection = db_mod.connect(self.cfg)
                        try:
                            return mediated_relay_grants.heartbeat_plan_request(connection, digest, generation,
                                                                                 ttl=grant.seat_ttl_seconds)
                        finally:
                            connection.close()
                    seat_watch = SeatHeartbeat(renew=renew_seat, ttl=grant.seat_ttl_seconds)
                    seat_watch.__enter__()
                    seat_timer = threading.Timer(max(0, grant.identity.expires_ts - time.time()), seat_watch._interrupt)
                    seat_timer.daemon = True
                    seat_timer.start()
                    try:
                        key, account_id = mediated_plan_auth.credentials(
                            accounts.profiles(self.cfg, "codex"), grant.responsible, grant.account_name)
                    except (mediated_plan_auth.PlanAuthError, accounts.AccountError):
                        raise Refused(503, "api_error", "plan account unavailable") from None
            else:
                try:
                    key = self.secrets.key(provider)
                except SecretError as exc:
                    log.error("relais : %s", exc)
                    raise Refused(503, "api_error", "relais indisponible (clé du serveur)") from None
            self._forward(handler, identity, provider, rest, body, key, len(raw),
                          account_id=account_id, account_name=grant.account_name if grant and provider == 'plan' else None,
                          seat_watch=seat_watch)
        except Refused as exc:
            self._error(handler, exc)
        except db_mod.DbError:
            log.exception('mediated relay database unavailable')
            self._error(handler, Refused(503, 'api_error', 'relay unavailable'))
        finally:
            if seat_timer is not None:
                seat_timer.cancel()
            if seat_watch is not None:
                seat_watch.__exit__(None, None, None)
            if seat is not None:
                try:
                    with self._db_lock:
                        mediated_relay_grants.end_plan_request(self.db, *seat, ttl=grant.seat_ttl_seconds)
                except Exception:
                    log.exception('could not finish mediated plan seat lease')
            if slot and identity is not None:
                self.limiter.leave(identity.agent)

    # -- étapes -------------------------------------------------------------
    def _sandbox_responses(self, handler):
        from . import accounts, mediated_plan_auth, migrations, sandbox_relay
        from . import db as db_mod
        from .storage.postgres import turn_admission
        auth = handler.headers.get('authorization') or ''
        token = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
        if not token.startswith(sandbox_relay.PREFIX):
            raise Refused(401, 'authentication_error', 'sandbox token required')
        try:
            with self._db_lock:
                migrations.require_compatible_writer(self.db)
                admission = sandbox_relay.Tokens(self.db).verify_plan_admission(token)
                policy = sandbox_relay.admitted_policy(self.cfg, admission)
                tier, account = sandbox_relay.selected(self.db, admission, policy)
        except TokenError:
            raise Refused(403, 'permission_error', 'sandbox admission refused') from None
        except db_mod.DbError:
            raise Refused(503, 'api_error', 'sandbox admission unavailable') from None
        if tier not in ('plan', 'api_key'):
            raise Refused(403, 'permission_error', 'sandbox tier mismatch')
        identity = admission.identity
        marker = None
        slot = False
        upstream_attempted = False
        try:
            with self._db_lock:
                marker = turn_admission.relay_begin(self.db, identity)
            if not marker:
                raise TokenError('sandbox request marker unavailable')
            raw = self._read_body(handler)
            body = self._parse(raw)
            if body.get('model') != admission.model:
                raise Refused(403, 'permission_error', 'sandbox model differs from admission')
            asked = body.get('max_output_tokens')
            if asked is not None and (type(asked) is not int or asked <= 0 or asked > self.config.max_tokens):
                raise Refused(400, 'invalid_request_error', 'invalid max_output_tokens')
            wait = self.limiter.take(identity.agent)
            if wait or not self.limiter.enter(identity.agent):
                raise Refused(429, 'rate_limit_error', 'sandbox rate limit', wait or 1.0)
            slot = True

            def fallback(reason):
                if (not policy.allow_paid_fallback or 'plan' not in policy.order
                        or 'api_key' not in policy.order
                        or policy.order.index('api_key') <= policy.order.index('plan')):
                    raise TokenError('sandbox fallback not authorized')
                key = sandbox_relay.api_key_for_admission(self.cfg, admission)
                available = self._openai_model_available(admission.model, key)
                with self._db_lock:
                    sandbox_relay.fallback_to_api(self.db, admission, policy, marker, reason,
                                                  api_available=lambda _: available)
                return key

            def before_response(request_id, status, response_body):
                unavailable = False
                if tier == 'plan' and response_body:
                    try:
                        document = json.loads(response_body)
                        error = document.get('error') if isinstance(document, dict) else None
                        unavailable = isinstance(error, dict) and error.get('code') == 'plan_unavailable'
                    except (ValueError, UnicodeError):
                        pass
                if tier == 'plan' and (status == 429 or unavailable):
                    if status == 429:
                        from . import account_window
                        with self._db_lock:
                            account_window.record_rate_limit(self.db, 'codex', account,
                                                             identity.host, identity.agent,
                                                             'relay plan rate limit')
                    raise _SandboxFallback('rate_limit' if status == 429 else 'plan_unavailable')
                with self._db_lock:
                    sandbox_relay.mark_response_started(self.db, admission, tier, request_id)

            if tier == 'plan':
                try:
                    key, account_id = mediated_plan_auth.credentials(
                        accounts.profiles(self.cfg, 'codex'), admission.responsible, account)
                except (mediated_plan_auth.PlanAuthError, accounts.AccountError):
                    key, account_id = fallback('plan_unavailable'), None
                    tier, account = 'api_key', None
            else:
                key, account_id = sandbox_relay.api_key_for_admission(self.cfg, admission), None
            if tier == 'api_key':
                self._check_budget(identity, tier)
            try:
                upstream_attempted = True
                self._forward(handler, identity, tier, 'v1/responses', body, key, len(raw),
                              account_id=account_id, account_name=account,
                              relay_request_id=marker, before_response=before_response)
            except (_SandboxFallback, Refused) as exc:
                if tier != 'plan' or (isinstance(exc, Refused) and exc.status != 502):
                    raise
                reason = str(exc) if isinstance(exc, _SandboxFallback) else 'connection'
                key = fallback(reason)
                tier, account = 'api_key', None
                self._check_budget(identity, tier)
                self._forward(handler, identity, tier, 'v1/responses', body, key, len(raw),
                              relay_request_id=marker, before_response=before_response)
        except (TokenError, db_mod.DbError, turn_admission.Refusal, Refused) as exc:
            # An error response is also an exposed byte. If the selection can
            # no longer be fenced, close silently instead of enabling a replay.
            if marker is None:
                handler.close_connection = True
                return
            try:
                with self._db_lock:
                    sandbox_relay.mark_response_started(self.db, admission, tier, marker)
            except (TokenError, db_mod.DbError):
                handler.close_connection = True
                return
            if not upstream_attempted:
                self._record(identity, tier, Usage(model=admission.model), identity.turn, None,
                             relay_request=marker, account_name=account)
            if isinstance(exc, Refused):
                raise
            raise Refused(503, 'api_error', 'sandbox relay unavailable') from None
        finally:
            if slot:
                self.limiter.leave(identity.agent)

    def _sandbox_messages(self, handler):
        """The DeepSeek tier of a live sandbox turn, in its own protocol.

        No Responses <-> Messages translation: the Job runs a Messages harness
        and calls the existing server relay with its amsb1. turn bearer. The
        selection is fixed at admission; an exhaustion here ends the turn.
        """
        from . import account_window, migrations, sandbox_relay
        from . import db as db_mod
        from .storage.postgres import turn_admission
        token = self._request_token(handler)
        if not token.startswith(sandbox_relay.PREFIX):
            raise Refused(401, 'authentication_error', 'sandbox token required')
        try:
            with self._db_lock:
                migrations.require_compatible_writer(self.db)
                admission = sandbox_relay.Tokens(self.db).verify_plan_admission(token)
                policy = sandbox_relay.admitted_policy(self.cfg, admission)
                tier, account = sandbox_relay.selected(self.db, admission, policy)
        except TokenError:
            raise Refused(403, 'permission_error', 'sandbox admission refused') from None
        except db_mod.DbError:
            raise Refused(503, 'api_error', 'sandbox admission unavailable') from None
        if tier != 'deepseek' or account is not None:
            raise Refused(403, 'permission_error', 'sandbox tier mismatch')
        identity = admission.identity
        marker = None
        slot = False
        upstream_attempted = False
        model = ''
        try:
            with self._db_lock:
                marker = turn_admission.relay_begin(self.db, identity)
            if not marker:
                raise TokenError('sandbox request marker unavailable')
            raw = self._read_body(handler)
            body = self._parse(raw)
            model = body.get('model')
            if not isinstance(model, str) or not model:
                raise Refused(400, 'invalid_request_error', 'champ model absent')
            if model != admission.model:
                raise Refused(403, 'permission_error', 'sandbox model differs from admission')
            try:
                reason = self.policy.refusal(identity, model)
            except Exception:
                raise Refused(503, 'api_error', 'politique des modèles illisible') from None
            if reason:
                raise Refused(403, 'permission_error', reason)
            asked = body.get('max_tokens')
            if type(asked) is not int or asked <= 0 or asked > self.config.max_tokens:
                body['max_tokens'] = self.config.max_tokens
            self._check_budget(identity, 'deepseek')
            wait = self.limiter.take(identity.agent)
            if wait or not self.limiter.enter(identity.agent):
                raise Refused(429, 'rate_limit_error', 'sandbox rate limit', wait or 1.0)
            slot = True
            self._check_credentials('deepseek')
            try:
                key = self.secrets.key('deepseek')
            except SecretError:
                raise Refused(503, 'api_error', 'relais indisponible (clé du serveur)') from None

            def before_response(request_id, status, response_body):
                detail = ''
                if status in (402, 429) and response_body:
                    try:
                        document = json.loads(response_body)
                        error = document.get('error') if isinstance(document, dict) else None
                        detail = (error.get('message') if isinstance(error, dict)
                                  else str(error or ''))
                    except (ValueError, UnicodeError):
                        detail = response_body[:500].decode('utf-8', 'replace')
                with self._db_lock:
                    if status in (402, 429):
                        # A quota/rate refusal is shared by every turn of the
                        # server key: the next admission must skip the tier,
                        # not send another turn into the same wall.
                        account_window.record_server_refusal(
                            self.db, 'deepseek', CREDENTIAL_ACCOUNT, identity.host,
                            identity.agent, detail)
                    sandbox_relay.mark_response_started(self.db, admission, 'deepseek', request_id)

            upstream_attempted = True
            self._forward(handler, identity, 'deepseek', 'v1/messages', body, key, len(raw),
                          relay_request_id=marker, before_response=before_response)
        except (TokenError, db_mod.DbError, turn_admission.Refusal, Refused) as exc:
            # An error response is also an exposed byte: fence the turn before
            # letting it be retried, exactly like the Responses route.
            if marker is None:
                handler.close_connection = True
                return
            try:
                with self._db_lock:
                    sandbox_relay.mark_response_started(self.db, admission, 'deepseek', marker)
            except (TokenError, db_mod.DbError):
                handler.close_connection = True
                return
            if not upstream_attempted:
                self._record(identity, 'deepseek', Usage(model=admission.model),
                             identity.turn, None, relay_request=marker,
                             account_name=None)
            if isinstance(exc, Refused):
                raise
            raise Refused(503, 'api_error', 'sandbox relay unavailable') from None
        finally:
            if slot:
                self.limiter.leave(identity.agent)

    def _sandbox_admit(self, handler):
        """Select server-side from the live turn; disclose no account or tier."""
        from . import migrations, sandbox_relay, mediated_plan_auth, mediated_relay_policy
        from . import db as db_mod
        token = self._request_token(handler)
        if not token.startswith(sandbox_relay.PREFIX):
            raise Refused(401, 'authentication_error', 'sandbox token required')
        if self._parse(self._read_body(handler)) != {}:
            raise Refused(400, 'invalid_request_error', 'empty admission object required')
        try:
            with self._db_lock:
                migrations.require_compatible_writer(self.db)
                admission = sandbox_relay.Tokens(self.db).verify_plan_admission(token)
            policy = sandbox_relay.admitted_policy(self.cfg, admission)
            if not policy:
                raise TokenError('sandbox policy unavailable')

            # Credential refresh and upstream probes must not block other requests.
            probed = (mediated_plan_auth.usable_accounts(self.cfg, admission.responsible)
                      if 'plan' in policy.order else [])
            # Probe before the selection transaction: the adapter must not take
            # the relay lock or the turn's connection while select_once holds
            # them (it would deadlock on the non-reentrant lock). A policy that
            # cannot select the tier pays no probe.
            deepseek = ('deepseek' in policy.order
                        and self._sandbox_deepseek_available(admission))

            class ApiProbeNeeded(Exception):
                pass

            def choose(api_available):
                with self._db_lock:
                    return sandbox_relay.select_once(
                        self.db, admission, policy,
                        select_plan=lambda tx, responsible, agent: mediated_plan_auth.select_account(
                            tx, self.cfg, responsible, agent, probed=probed),
                        deepseek_available=lambda: deepseek,
                        api_available=api_available)

            def need_probe(_):
                raise ApiProbeNeeded()

            try:
                selection = choose(need_probe)
            except ApiProbeNeeded:
                available = False
                try:
                    key = sandbox_relay.api_key_for_admission(self.cfg, admission)
                    available = self._openai_model_available(admission.model, key)
                except TokenError:
                    pass
                selection = choose(lambda _: available)
        except TokenError:
            raise Refused(403, 'permission_error', 'sandbox admission refused') from None
        except db_mod.DbError:
            raise Refused(503, 'api_error', 'sandbox admission unavailable') from None
        if not selection:
            raise Refused(503, 'api_error', 'sandbox relay unavailable')
        tier = selection[0]
        payload = json.dumps({'route': mediated_relay_policy.tier_route(tier),
                              'protocol': mediated_relay_policy.tier_protocol(tier)}).encode()
        handler.send_response(200)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Content-Length', str(len(payload)))
        handler.send_header('Cache-Control', 'no-store')
        handler.end_headers()
        handler.wfile.write(payload)

    def _sandbox_deepseek_available(self, admission) -> bool:
        """Fail closed: a sandbox turn never selects a tier it cannot serve.

        The DeepSeek tier reuses the server's existing Messages relay and key.
        It is skipped unless the admitted model is admitted by the server's
        DeepSeek policy (a Codex model must reach `api_key`, not fail on the
        wrong upstream), the key is present, its credential is not recorded
        failing, and no shared 402/429 cooldown is open.
        """
        from . import account_window, cost as cost_mod
        from . import db as db_mod
        # A model admitted for the agent/host is not necessarily served by
        # DeepSeek: the family check is distinct from the server policy, so a
        # GPT model authorized by the general policy still reaches api_key.
        model = str(admission.model or "").strip().lower()
        if (not model or not any(model.startswith(prefix)
                                 for prefix in cost_mod.PRICE_FAMILY['deepseek'])):
            return False
        try:
            if self.policy.refusal(admission.identity, admission.model):
                return False
        except Exception:
            return False
        try:
            self.secrets.key('deepseek')
        except SecretError:
            return False
        try:
            self._check_credentials('deepseek')
        except (Refused, db_mod.DbError):
            return False
        try:
            # One shared connection: this read must serialize with every
            # other user, or it can run inside select_once's transaction.
            with self._db_lock:
                until = account_window.server_cooldown_until(
                    self.db, 'deepseek', CREDENTIAL_ACCOUNT)
        except Exception:
            return False
        return until <= time.time()

    def _check_credentials(self, provider: str) -> None:
        from . import db as db_mod
        try:
            with self._db_lock:
                row = storage.of(self.db).credentials.health(
                    self.cfg.host, PROVIDERS[provider]["harness"]).get(CREDENTIAL_ACCOUNT)
        except db_mod.DbError:
            raise Refused(503, "api_error", "server credential health unavailable") from None
        if row and row.get("state") == "failing":
            raise Refused(503, AUTH_BLOCKED,
                          "Relay server credential failing; waiting for a healthy server probe")

    def _auth_failed(self, provider: str, key: str, status: int) -> None:
        from . import db as db_mod, sentinel
        try:
            with self._db_lock:
                storage.of(self.db).credentials.report(
                    self.cfg.host, PROVIDERS[provider]["harness"], CREDENTIAL_ACCOUNT,
                    "failing", reason="upstream authentication refused (HTTP %d)" % status,
                    source="relay", fingerprint=sentinel._digest(key))
        except db_mod.DbError:
            raise Refused(503, "api_error", "server credential health unavailable") from None
        raise Refused(503, AUTH_BLOCKED,
                      "Relay server credential refused; waiting for a healthy server probe")

    def _route(self, handler) -> tuple[str, str]:
        path = urllib.parse.urlsplit(handler.path).path
        if not path.startswith(PREFIX):
            raise Refused(404, "not_found_error", "route inconnue")
        provider, _, rest = path[len(PREFIX):].partition("/")
        if provider not in PROVIDERS:
            raise Refused(404, "not_found_error", "fournisseur inconnu")
        if provider == "api_key":
            raise Refused(404, "not_found_error", "route inconnue")
        rest = rest.rstrip("/")
        if provider == "plan" and handler.command == "POST" and rest == "v1/responses":
            return provider, rest
        if provider != "plan" and handler.command == "POST" and rest == "v1/messages":
            return provider, rest
        if provider != "plan" and handler.command == "GET" and rest == "v1/models":
            return provider, rest
        # `/v1/files` n'est pas relayé : les fichiers téléversés vivraient
        # sous la clé du serveur, partagée entre appareils ; dsh retombe sur
        # les images en ligne (base64) quand la résolution d'un fichier échoue.
        raise Refused(404, "not_found_error", "route non relayée")

    @staticmethod
    def _request_token(handler) -> str:
        """The bearer a Messages/Responses client presents (dsh uses x-api-key)."""
        token = (handler.headers.get("x-api-key") or "").strip()
        if token:
            return token
        auth = handler.headers.get("authorization") or ""
        return auth[7:].strip() if auth.lower().startswith("bearer ") else ""

    def _authenticate(self, handler, *, tier=None) -> Identity:
        # Static helper: callers may drive this method on a minimal fake.
        token = Relay._request_token(handler)
        if not token:
            raise Refused(401, "authentication_error", "jeton de session absent")
        try:
            # Narrow mediated grants are never handed to the legacy session
            # verifier and cannot be replayed against a different tier.
            from . import mediated_relay_grants
            if token.startswith(mediated_relay_grants.PREFIX):
                if tier not in mediated_relay_grants.TIERS:
                    raise TokenError("relay tier required")
                with self._db_lock:
                    return mediated_relay_grants.verify(self.db, token, tier=tier).identity
            return self.verifier.verify_token(token)
        except TokenError as exc:
            raise Refused(401, "authentication_error", "jeton refusé (%s)" % exc) from None

    @staticmethod
    def _bearer(handler) -> str:
        """The Authorization bearer only; no ``x-api-key`` or query fallback."""
        auth = handler.headers.get("authorization") or ""
        return auth[7:].strip() if auth.lower().startswith("bearer ") else ""

    def _plan_grant(self, handler):
        from . import mediated_relay_grants
        token = self._bearer(handler)
        try:
            with self._db_lock:
                return mediated_relay_grants.verify(self.db, token, tier="plan")
        except TokenError:
            raise Refused(401, "authentication_error", "jeton refusé") from None

    def _relay_end(self, handler):
        """Release the plan seat on the effective end of a mediated run (#9674).

        The opaque turn bearer is the only accepted proof: ``run_ref`` is
        never read, so a forged or replayed signal cannot release another
        run's grant.  ``revoke`` keeps the first ``revoked_at``; a repeated
        call is therefore idempotent and leaves the registry proof unchanged.
        """
        from . import mediated_relay_grants, migrations
        from . import db as db_mod
        token = self._bearer(handler)
        if not mediated_relay_grants.is_token(token):
            raise Refused(401, "authentication_error", "jeton de tour absent ou invalide")
        # An empty body is required: a run_ref in the request is not a proof
        # and must not even be parsed.
        length = handler.headers.get("content-length")
        if handler.headers.get("transfer-encoding"):
            handler.close_connection = True
            raise Refused(400, "invalid_request_error", "corps vide attendu")
        if length is not None:
            text = length.strip()
            if not text.isdigit() or int(text) != 0:
                handler.close_connection = True
                raise Refused(400, "invalid_request_error", "corps vide attendu")
        try:
            with self._db_lock:
                migrations.require_compatible_writer(self.db)
                grant = mediated_relay_grants.revoke(self.db, token)
        except TokenError:
            raise Refused(401, "authentication_error", "jeton de tour refusé") from None
        except db_mod.DbError:
            log.error("relais : fin de tour médié indisponible (schéma ou base)")
            raise Refused(503, "api_error", "fin de tour indisponible") from None
        if grant is None:
            # A syntactically valid but unknown bearer frees nothing, and is
            # not reported as a successful release.
            raise Refused(401, "authentication_error", "jeton de tour inconnu")
        log.info("relais : fin de tour médié (%s, %s)", grant["agent"], grant["tier"])
        handler.send_response(204)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    def _workspace_bundle(self, handler) -> None:
        """#9725 : sert le bundle d'un tour builder, une fois, au pod producteur.

        Le jeton `amsw1.` est consommé par la vérification (rejeu impossible) et
        son identité doit nommer le MÊME tour que le chemin ; le spool local est
        supprimé même si le transfert échoue.  Rien n'est lu d'un autre tour.
        """
        from . import db as db_mod, sandbox_workspace
        split = urllib.parse.urlsplit(handler.path)
        route = re.compile(re.escape(PREFIX) + r"workspace/([^/]+)/bundle\Z")
        match = route.fullmatch(split.path)
        if (not match or split.query or split.fragment
                or match.group(1) in (".", "..")):
            raise Refused(404, "not_found_error", "route workspace inconnue")
        turn_id = match.group(1)
        token = self._bearer(handler)
        try:
            with self._db_lock:
                identity = sandbox_workspace.Tokens(self.db).verify(token)
        except TokenError:
            raise Refused(403, "permission_error", "jeton workspace refusé") from None
        except db_mod.DbError:
            log.error("relais : vérification du jeton workspace indisponible")
            raise Refused(503, "api_error", "workspace indisponible") from None
        if identity.turn != turn_id:
            raise Refused(403, "permission_error", "jeton workspace d'un autre tour")
        if not self.workspace_spool:
            raise Refused(503, "api_error", "spool workspace non configuré")
        try:
            sandbox_workspace.serve(handler, self.workspace_spool, turn_id)
        except sandbox_workspace.WorkspaceError as exc:
            if exc.code == "workspace-spool-unavailable":
                raise Refused(503, "api_error", "spool workspace indisponible") from None
            raise Refused(404, "not_found_error", "bundle workspace introuvable") from None
        log.info("relais : bundle workspace servi (%s, %s)", identity.agent, turn_id)

    def _read_body(self, handler) -> bytes:
        length = handler.headers.get("content-length")
        if length is None or not length.strip().isdigit():
            raise Refused(411, "invalid_request_error", "Content-Length obligatoire")
        size = int(length)
        if size > self.config.max_body:
            handler.close_connection = True
            raise Refused(413, "request_too_large",
                          "requête de %d octets (plafond %d)" % (size, self.config.max_body))
        raw = handler.rfile.read(size)
        if len(raw) != size:
            raise Refused(400, "invalid_request_error", "corps incomplet")
        return raw

    @staticmethod
    def _parse(raw: bytes) -> dict:
        try:
            body = json.loads(raw)
        except ValueError:
            raise Refused(400, "invalid_request_error", "corps JSON attendu") from None
        if not isinstance(body, dict):
            raise Refused(400, "invalid_request_error", "objet JSON attendu")
        return body

    def _check_budget(self, identity: Identity, provider: str) -> None:
        """Plafonds L70 et budget de la persona ; fail-closed."""
        from . import budget as budget_mod
        from . import db as db_mod
        self._flush_unrecorded()
        try:
            with self._db_lock:
                limits = self.budget_cache.limits(self.cfg, self.db)
                paid = tuple(self.paid_harnesses())
                harness = PROVIDERS[provider]["harness"]
                agent_limits = {a: dict(v) for a, v in limits.agents.items()}
                daily_policy = self.plan_policy if harness == 'codex' else self.policy
                daily = daily_policy.daily_usd(identity)
                if daily and daily > 0:
                    mine = agent_limits.setdefault(identity.agent, {})
                    mine[86400] = min(mine.get(86400, daily), daily)
                book = cost_mod.CostBook(state_dir="", db=self.db,
                                         tools={identity.agent: harness},
                                         hourly_usd=limits.per_hour, daily_usd=limits.per_day,
                                         agent_limits=agent_limits)
                reason = book.over(identity.agent, paid_harnesses=paid, pace=False)
                if not reason and self._unrecorded:
                    reason = self._over_with_unrecorded(book, identity, paid)
        except (db_mod.DbError, cost_mod.CostError, budget_mod.BudgetError) as exc:
            log.error("relais : dépense illisible (%s) : refus", " ".join(str(exc).split())[:200])
            raise Refused(503, "api_error", "dépense illisible : relais fermé") from None
        if reason:
            raise Refused(402, "budget_exceeded", reason)

    def _over_with_unrecorded(self, book, identity: Identity, paid) -> str:
        pending_all = sum(r["usd"] for r in self._unrecorded)
        pending_mine = sum(r["usd"] for r in self._unrecorded if r["agent"] == identity.agent)
        # #8347 : le plafond de la racine couvre la lignée ; la dépense pas
        # encore écrite de ses clones compte donc avant de rendre la main.
        lineage = book.lineage_of(identity.agent) if book.agent_limits else {}
        if lineage.get("broken"):
            return ("lignée budget illisible : %s ; relais fermé"
                    % (lineage.get("error") or "lignée incomplète"))
        root = (lineage.get("root") or identity.agent) if lineage else identity.agent
        names = {str(m.get("agent")) for m in lineage.get("members") or ()
                 if m.get("agent")}
        if not names:
            names = {identity.agent}
        pending_lineage = sum(r["usd"] for r in self._unrecorded
                              if str(r["agent"]) in names)
        for window, cap in ((3600, book.hourly_usd), (86400, book.daily_usd)):
            if cap and cap > 0 and book.paid_spent(paid, window) + pending_all >= cap:
                return "budget du mesh atteint (dépense non encore écrite comprise)"
        for window, cap in (book.agent_limits.get(identity.agent) or {}).items():
            if not (cap and cap > 0):
                continue
            if root == identity.agent:
                # #8347 : le plafond de la racine couvre la lignée, la dépense
                # non écrite des clones compte donc aussi avant de rendre la main.
                depense = book.paid_spent(paid, window, tuple(sorted(names)))
                label = ("la lignée %s" % root if len(names) > 1
                         else "l'agent %s" % identity.agent)
                en_attente = pending_lineage
            else:
                depense = book.paid_spent(paid, window, identity.agent)
                label = "agent %s" % identity.agent
                en_attente = pending_mine
            if depense + en_attente >= cap:
                return "budget de %s atteint (dépense non encore écrite comprise)" % label
        if root != identity.agent:
            for window, cap in (book.agent_limits.get(root) or {}).items():
                if cap and cap > 0 and (
                        book.paid_spent(paid, window, tuple(sorted(names)))
                        + pending_lineage) >= cap:
                    return ("budget de la lignée %s atteint (dépense non encore "
                            "écrite comprise)" % root)
        return ""

    def _models(self, handler, identity: Identity) -> None:
        data = [{"type": "model", "id": m, "display_name": m}
                for m in self.policy.admitted(identity)]
        payload = json.dumps({"data": data, "has_more": False}).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(payload)

    # -- transmission -------------------------------------------------------
    def _connection(self, url: str) -> http.client.HTTPConnection:
        parts = urllib.parse.urlsplit(url)
        kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        return kind(parts.hostname, parts.port, timeout=self.config.upstream_timeout)

    def _openai_model_available(self, model: str, key: str) -> bool:
        """Check this credential can see the exact model; failures deny fallback."""
        if not isinstance(model, str) or not model.strip():
            return False
        base = self.config.upstreams['api_key']
        prefix = urllib.parse.urlsplit(base).path.rstrip('/')
        path = prefix + '/models/' + urllib.parse.quote(model, safe='')
        conn = self._connection(base)
        try:
            conn.request('GET', path, headers={'Authorization': 'Bearer ' + key,
                                               'Accept': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                return False
            data = response.read(65537)
            if len(data) > 65536:
                return False
            document = json.loads(data)
            return isinstance(document, dict) and document.get('id') == model
        except (OSError, http.client.HTTPException, ValueError, UnicodeError):
            return False
        finally:
            conn.close()

    def _forward(self, handler, identity: Identity, provider: str, rest: str, body: dict,
                 key: str, request_bytes: int, *, account_id: str | None = None,
                 account_name: str | None = None, before_response=None,
                 relay_request_id: str | None = None, seat_watch=None) -> None:
        base = self.config.upstreams[provider]
        target = urllib.parse.urlsplit(base)
        prefix = target.path.rstrip("/")
        # même règle que dsh : un `/v1` final de la base est réutilisé
        path = (prefix + "/responses" if provider in ("plan", "api_key") else
                (prefix[:-3] if prefix.endswith("/v1") else prefix) + "/" + rest)
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "Accept": "text/event-stream" if body.get("stream") else "application/json",
                   "Accept-Encoding": "identity",
                   "x-api-key": key,
                   "anthropic-version": DEFAULT_ANTHROPIC_VERSION}
        for name in FORWARD_HEADERS:
            value = handler.headers.get(name)
            if value:
                headers[name] = value
        if provider in ("plan", "api_key"):
            headers.pop("x-api-key")
            headers.pop("anthropic-version")
            for name in FORWARD_HEADERS:
                headers.pop(name, None)
            headers["Authorization"] = "Bearer " + key
            if provider == "plan":
                headers["ChatGPT-Account-Id"] = account_id
        meter = (ResponsesUsageMeter if provider in ("plan", "api_key") else UsageMeter)(str(body.get("model") or ""))
        started = time.time()
        turn = identity.turn or self._turn_header(handler)
        session = (handler.headers.get("x-deepseek-harness-session-id") or "").strip()
        session = session if _TURN_RE.match(session or "-") else ""
        relay_request = relay_request_id
        if identity.turn and relay_request is None:
            from .storage.postgres.turn_admission import relay_begin, Refusal
            from . import db as db_mod
            try:
                with self._db_lock:
                    relay_request = relay_begin(self.db, identity)
            except (Refusal, db_mod.DbError):
                raise Refused(503, "api_error", "turn accounting unavailable") from None
        conn = self._connection(base)
        reached = False
        status = 0
        response_accepted = False
        try:
            try:
                if seat_watch is not None:
                    conn.connect()
                    if not seat_watch.attach(conn.sock):
                        raise Refused(503, 'seat_unavailable', 'plan seat lease lost', 1)
                conn.request("POST", path, body=payload, headers=headers)
                response = conn.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                log.warning("relais : amont injoignable (%s)", type(exc).__name__)
                raise Refused(502, "api_error", "fournisseur injoignable") from None
            reached = True
            status = response.status
            ctype = response.getheader("content-type") or "application/json"
            streaming = status == 200 and ctype.startswith("text/event-stream")
            raw = None
            if not streaming:
                raw = response.read(MAX_BUFFERED_RESPONSE + 1)
                if provider not in ("plan", "api_key") and (status == 401 or (status == 403 and upstream_auth_error(raw))):
                    self._auth_failed(provider, key, status)
            if before_response is not None:
                before_response(relay_request, status, raw)
            response_accepted = True
            handler.send_response(status)
            handler.send_header("Content-Type", ctype)
            request_id = response.getheader("request-id")
            if request_id and len(request_id) < 200:
                handler.send_header("request-id", request_id)
            handler.send_header("Cache-Control", "no-store")
            if streaming:
                handler.send_header("Connection", "close")
                handler.close_connection = True
                handler.end_headers()
                self._pipe_stream(handler, response, meter)
            else:
                if len(raw) > MAX_BUFFERED_RESPONSE:
                    raw = raw[:MAX_BUFFERED_RESPONSE]
                    handler.close_connection = True
                if status == 200:
                    meter.body(raw)
                handler.send_header("Content-Length", str(len(raw)))
                handler.end_headers()
                try:
                    handler.wfile.write(raw)
                except OSError:
                    pass
        finally:
            conn.close()
            if reached and status == 200 and response_accepted:
                field = "max_output_tokens" if provider in ("plan", "api_key") else "max_tokens"
                billed = settle(meter.usage, request_bytes, int(body.get(field) or self.config.max_tokens))
                self._record(identity, provider, billed, turn, session or None,
                             started=started, relay_request=relay_request, account_name=account_name)

    def _pipe_stream(self, handler, response, meter: UsageMeter) -> None:
        sent = 0
        disconnected = False
        while True:
            try:
                line = response.readline(1024 * 1024 + 1)
            except (OSError, http.client.HTTPException):
                break
            if not line:
                break
            sent += len(line)
            if sent > self.config.max_stream:
                log.warning("relais : flux tronqué au plafond (%d octets)", self.config.max_stream)
                break
            meter.sse_line(line)
            try:
                handler.wfile.write(line)
                if line in (b"\n", b"\r\n"):
                    handler.wfile.flush()
            except OSError:
                # l'appareil a coupé : on arrête l'amont ; l'usage vu est
                # facturé par excès (`settle`)
                disconnected = True
                break
        if isinstance(meter, ResponsesUsageMeter) and not meter.terminal_seen and not disconnected:
            try:
                # Close any incomplete upstream event before emitting our own.
                handler.wfile.write(b'\n\nevent: error\ndata: {"type":"error",'
                                    b'"code":"stream_interrupted",'
                                    b'"message":"Upstream stream interrupted"}\n\n')
            except OSError:
                pass
        try:
            handler.wfile.flush()
        except OSError:
            pass

    @staticmethod
    def _turn_header(handler) -> str | None:
        value = (handler.headers.get("x-ameesh-turn") or "").strip()
        return value if value and _TURN_RE.match(value) else None

    # -- grand livre --------------------------------------------------------
    def _record(self, identity: Identity, provider: str, usage: Usage, turn: str | None,
                session: str | None, started: float | None = None,
                relay_request: str | None = None, account_name: str | None = None) -> None:
        harness = PROVIDERS[provider]["harness"]
        row = {"agent": identity.agent, "harness": harness, "turn": turn,
               "model": usage.model or None, "session": session,
               "usd": (0.0 if provider == 'plan' else
                       round(price_usage(usage, harness, self.prices, started, time.time()), 6)),
               "account": account_name,
               "input_tokens": usage.billed_input,
               "cached_input_tokens": usage.cache_read_tokens,
               "output_tokens": usage.output_tokens,
               "executor": identity.executor, "lease_owner": identity.lease_owner,
               "lease_epoch": int(identity.lease_epoch), "turn_id": identity.turn,
               "relay_request": relay_request}
        if not self._write(row):
            self._unrecorded.append(row)
            log.error("relais : dépense de %s non écrite (%.6f $) : gardée en mémoire",
                      identity.agent, row["usd"])

    def _write(self, row: dict) -> bool:
        from . import db as db_mod
        try:
            with self._db_lock:
                with self.db.transaction() as tx:
                    if row.get("relay_request"):
                        markers = tx.query('select state from tranche_relay_requests'
                                           ' where id = %s and turn_id = %s for update',
                                           (row['relay_request'], row['turn_id']))
                        if not markers:
                            raise db_mod.DbError('relay accounting marker missing')
                        if markers[0]['state'] == 'recorded':
                            return True
                    storage.of(tx).turn_costs.insert(
                        agent=row["agent"], harness=row["harness"], turn=row["turn"],
                        model=row["model"], session=row["session"], usd=row["usd"],
                        input_tokens=row["input_tokens"],
                        cached_input_tokens=row["cached_input_tokens"],
                        output_tokens=row["output_tokens"], cum_usd=None, cum_input_tokens=None,
                        cum_cached_input_tokens=None, cum_output_tokens=None,
                        account=row.get("account"),
                        source="relay", executor=row["executor"],
                        lease_owner=row["lease_owner"], lease_epoch=row["lease_epoch"],
                        turn_id=row.get("turn_id"), relay_call_id=row.get("relay_request"))
                    if row.get("relay_request"):
                        tx.execute("update tranche_relay_requests set state = 'recorded',"
                                   " recorded_at = clock_timestamp() where id = %s and turn_id = %s",
                                   (row["relay_request"], row["turn_id"]))
            return True
        except db_mod.DbError:
            return False

    def _flush_unrecorded(self) -> None:
        while self._unrecorded:
            if not self._write(self._unrecorded[0]):
                return
            self._unrecorded.pop(0)

    # -- erreurs ------------------------------------------------------------
    @staticmethod
    def _error(handler, exc: Refused) -> None:
        error = {"type": exc.kind, "message": exc.message}
        if exc.kind == 'seat_unavailable':
            error['code'] = 'seat_unavailable'
        payload = json.dumps({"type": "error", "error": error},
                             ensure_ascii=False).encode("utf-8")
        try:
            handler.send_response(exc.status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Cache-Control", "no-store")
            # le corps d'une requête refusée n'est pas toujours lu : la
            # connexion ne doit pas resservir (sinon il serait lu comme une
            # requête suivante)
            handler.send_header("Connection", "close")
            handler.close_connection = True
            if exc.retry_after:
                handler.send_header("Retry-After", str(max(1, int(math.ceil(exc.retry_after)))))
            handler.end_headers()
            handler.wfile.write(payload)
        except OSError:
            pass


# ==========================================================================
# serveur autonome (en attendant le montage dans `ameesh serve`, L108)
# ==========================================================================

def upstream_auth_error(raw: bytes) -> bool:
    """A 403 alone may be model permission; classify only a bounded JSON error."""
    from . import auth_failure
    try:
        error = json.loads(raw[:65536]).get("error")
    except (ValueError, AttributeError):
        return False
    if not isinstance(error, dict):
        return False
    return error.get("type") in ("authentication_error", "invalid_api_key") or bool(
        auth_failure.classify(str(error.get("message") or "")[:600]))


def credential_ready(base_url: str, token: str, harness: str) -> bool:
    """Read the server's verdict, never provider credentials on the device."""
    from . import db as db_mod
    from .storage.remote.http import HttpTransport
    spec = HARNESS_ENV.get(harness)
    if spec is None:
        return True
    transport = HttpTransport(base_url)
    path = transport.parts.path.rstrip("/") + "/" + spec["provider"] + "/v1/models"
    response = transport._once("GET", path, None, {"x-api-key": token})
    if response.status == 200 and isinstance(response.body, dict) \
            and isinstance(response.body.get("data"), list):
        return True
    error = response.body.get("error") if isinstance(response.body, dict) else None
    if response.status == 503 and isinstance(error, dict) and error.get("type") == AUTH_BLOCKED:
        return False
    raise db_mod.Unavailable("relay credential status unavailable (HTTP %d)" % response.status)


def probe_credentials(cfg, db, *, environ=None, transport=None, now=None) -> list[dict]:
    """Recover relay failures on a positively authenticated server key.

    Called by the credential sentinel. No request without a configured relay
    key and an existing failure; no model generation. The conditional write
    preserves a failure recorded during the probe, as in L226. The sentinel
    timer spaces attempts by PERIOD_S; an unchanged key also waits that long
    after the last refusal, so a transient 401 can recover without rotation.
    """
    from . import balance, sentinel
    env = os.environ if environ is None else environ
    spec = PROVIDERS["deepseek"]
    if not env.get(spec["key_env"]) and not env.get(spec["key_file_env"]):
        return []
    credentials = storage.of(db).credentials
    current = credentials.health(cfg.host, "deepseek").get(CREDENTIAL_ACCOUNT)
    if not current or current.get("state") != "failing":
        return []
    row = {"host": cfg.host, "harness": "deepseek", "account": CREDENTIAL_ACCOUNT,
           "state": "failing", "previous": "failing", "reason": current.get("reason") or ""}
    secrets = ServerSecrets(env)
    try:
        key = secrets.key("deepseek")
        fingerprint = sentinel._digest(key)
        probe_time = time.time() if now is None else now
        # A rotated key may be checked immediately. Without proof of rotation,
        # wait one sentinel interval after the most recent authentication error.
        if (not current.get("failing_fingerprint")
                or fingerprint == current["failing_fingerprint"]) and \
                probe_time < float(current.get("last_failure_ts") or 0) + sentinel.PERIOD_S:
            return [row]
        source = balance.DeepSeekBalance(env=dict(env, DEEPSEEK_API_KEY=key), transport=transport)
        if not source.fetch() or secrets.key("deepseek") != key:
            return [row]
    except (SecretError, balance.BalanceError):
        return [row]
    result = credentials.report(
        cfg.host, "deepseek", CREDENTIAL_ACCOUNT, "healthy",
        reason="relay key authenticated by server balance probe", source="sentinel",
        expect_failures=int(current.get("failures") or 0))
    if not (result or {}).get("skipped"):
        row.update(state="healthy", reason="relay key authenticated by server balance probe")
    return [row]

class RelayHandler(BaseHTTPRequestHandler):
    server_version = "ameesh-relay"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, format, *args) -> None:  # noqa: A002 (signature de http.server)
        # jamais d'en-tête ni de corps : la méthode, le chemin et le statut
        log.info("%s %s", self.address_string(), format % args)

    def do_POST(self) -> None:
        self.server.relay.handle(self)

    def do_GET(self) -> None:
        if urllib.parse.urlsplit(self.path).path == "/api/exec/v1/llm/health":
            payload = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.server.relay.handle(self)


class RelayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, relay: Relay, address: tuple[str, int]):
        super().__init__(address, RelayHandler)
        self.relay = relay


def make_server(relay: Relay, bind: str = "127.0.0.1:0") -> RelayHTTPServer:
    host, _, port = bind.rpartition(":")
    return RelayHTTPServer(relay, (host or "127.0.0.1", int(port or 0)))


def load_verifier(spec: str) -> TokenVerifier:
    """`module:objet` : un objet qui a `verify_token`, ou une fabrique sans argument."""
    module_name, _, attr = spec.partition(":")
    if not module_name or not attr:
        raise SystemExit("AMEESH_RELAY_VERIFIER : forme module:objet attendue")
    target = getattr(importlib.import_module(module_name), attr)
    if not hasattr(target, "verify_token"):
        target = target()
    if not hasattr(target, "verify_token"):
        raise SystemExit("AMEESH_RELAY_VERIFIER : l'objet n'a pas de verify_token")
    return target


def load_relay_verifier(db, spec: str) -> TokenVerifier:
    """Le vérificateur du relais autonome (`serve`) : celui de
    `AMEESH_RELAY_VERIFIER`, **composé** avec le fencing sandbox.

    `AMEESH_RELAY_VERIFIER` désigne le vérificateur de bail (L110) ; les
    jetons de tour sandbox (`amsb1.`) et le refus d'un jeton de bail pour un
    agent sandbox sont ajoutés par la même composition que le serveur médié
    (`sandbox_relay.compose`, #5140) : un seul point pour les deux entrées du
    relais (#5217). Sans elle, le relais autonome refuserait les jetons
    sandbox ou accepterait un jeton de bail sans fencing."""
    from . import sandbox_relay
    return sandbox_relay.compose(db, load_verifier(spec))


def main(argv: list[str] | None = None) -> int:
    from .platform.child_environment import install
    install()
    parser = argparse.ArgumentParser(prog="python -m ameesh.relay",
                                     description="Relais de modèle du serveur du mesh (L111).")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_serve = sub.add_parser("serve", help="servir le relais seul")
    p_serve.add_argument("--bind", default=os.environ.get("AMEESH_RELAY_BIND", "127.0.0.1:8787"))
    args = parser.parse_args(argv)
    from .platform.child_environment import harden
    if not harden():
        return 1
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    spec = (os.environ.get("AMEESH_RELAY_VERIFIER") or "").strip()
    if not spec:
        print("relais : aucun vérificateur de jeton (AMEESH_RELAY_VERIFIER=module:objet, "
              "fourni par l'enrôlement des exécuteurs, L110) : refus de démarrer",
              file=sys.stderr)
        return 2
    from . import config as config_mod
    from . import db as db_mod, migrations
    cfg = config_mod.load()
    try:
        db = db_mod.connect(cfg)
    except migrations.IncompatibleSchema as exc:  # #4976 : refus nommé, sans trace
        print("relais de modèle : %s" % exc, file=sys.stderr)
        return 1
    policy = CanonPolicy(_canon_loader(cfg))
    verifier = load_relay_verifier(db_mod.connect(cfg), spec)
    relay = Relay(verifier=verifier, policy=policy, db=db, cfg=cfg)
    server = make_server(relay, args.bind)
    print("relais de modèle sur %s:%d" % server.server_address[:2], file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def _canon_loader(cfg) -> Callable[[], object]:
    """Le canon approuvé du serveur, relu au plus toutes les 30 s."""
    from . import canon as canon_mod
    state = {"at": 0.0, "canon": None}
    lock = threading.Lock()

    def current():
        with lock:
            if state["canon"] is None or time.monotonic() - state["at"] > 30.0:
                # canon approuvé (branche de confiance) : jamais les fichiers
                # de travail ni une déclaration de l'appareil
                state["canon"] = canon_mod.from_config(cfg)
                state["at"] = time.monotonic()
            return state["canon"]
    return current


# ==========================================================================
# côté appareil : l'environnement du harnais au lancement du tour
# ==========================================================================

class RelayTurnError(Exception):
    """Le tour ne peut pas être relayé (jeton indisponible) : il n'est pas lancé."""


#: source de jetons de session de l'exécuteur médié (L109/L110) :
#: `(agent, owner, epoch, turn_id) -> jeton`. None : pas de jeton → pas de tour.
SessionTokenSource = Callable[[str, str, int, str], str]
_token_source: SessionTokenSource | None = None


def set_session_token_source(source: SessionTokenSource | None) -> None:
    """Branche la source de jetons de session (exécuteur médié)."""
    global _token_source
    _token_source = source


def relay_url(environ: dict | None = None) -> str:
    """URL de base du relais pour cet exécuteur, ou '' (exécuteur non médié).

    `AMEESH_RELAY_URL` explicite, sinon `AMEESH_EXEC_URL` + `/api/exec/v1/llm`.
    """
    env = os.environ if environ is None else environ
    explicit = (env.get("AMEESH_RELAY_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    exec_url = (env.get("AMEESH_EXEC_URL") or "").strip().rstrip("/")
    return exec_url + "/api/exec/v1/llm" if exec_url else ""


def turn_env(harness: str, base_url: str, token: str) -> dict:
    """Les variables du harnais pour un tour relayé : URL du relais et jeton."""
    spec = HARNESS_ENV.get(harness)
    if spec is None:
        raise RelayTurnError("harnais %s non relayé" % harness)
    return {spec["base_url"]: base_url.rstrip("/") + "/" + spec["provider"],
            spec["key"]: token}


def apply_turn_env(env: dict, harness: str, *, agent: str, owner: str, epoch: int,
                   turn_id: str, environ: dict | None = None) -> bool:
    """Pose l'URL du relais et un jeton de session neuf dans `env` (le seul
    environnement du processus du harnais) ; rien n'est écrit sur disque.

    Faux : exécuteur non médié (aucune URL de relais) ou harnais non relayé,
    `env` inchangé. Lève `RelayTurnError` quand le tour DOIT passer par le
    relais mais qu'aucun jeton n'est disponible : jamais de repli sur une clé
    locale. Toute clé de fournisseur héritée est retirée de `env`.
    """
    base = relay_url(environ)
    if not base or harness not in HARNESS_ENV:
        return False
    for spec in HARNESS_ENV.values():
        env.pop(spec["key"], None)
        env.pop(spec["base_url"], None)
    if _token_source is None:
        raise RelayTurnError("exécuteur médié sans source de jeton de session")
    try:
        token = _token_source(agent, owner, int(epoch), turn_id)
    except Exception as exc:  # la source est un client HTTP : toute panne refuse le tour
        raise RelayTurnError("jeton de session indisponible (%s)" % type(exc).__name__) from None
    if not token:
        raise RelayTurnError("jeton de session vide")
    env.update(turn_env(harness, base, token))
    return True


if __name__ == "__main__":
    sys.exit(main())
