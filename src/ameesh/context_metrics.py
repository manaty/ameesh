# SPDX-License-Identifier: AGPL-3.0-only
"""Compteurs de contexte normalisés — contrat ``ameesh-context/1`` (CTX-02a).

Ce module porte les **conventions de comptage par harnais** du contrat
``ameesh-context/1`` (docs/design/ctx-01-compteurs-contexte.md, §2.2 et §5.3)
et les accumule pour un tour :

* ``C_last`` : entrée du dernier appel du **fil principal**, cache lu et écrit
  compris quand le harnais les sépare (Claude) ; l'entrée seule quand le cache
  y est déjà inclus (Codex) ;
* ``C_peak`` : entrée maximale d'un appel du fil principal pendant le tour
  (#6044) ; c'est le pic réellement atteint, qui reste lisible quand une
  compaction native a fait retomber ``C_last`` après coup. Sans compaction et
  pour des appels croissants, ``C_peak == C_last`` ;
* ``O_last`` : sortie du dernier appel, distincte de ``O`` (sortie du tour) ;
* ``R_turn`` : entrées cumulées du tour, cache **lu** compris, cache **écrit**
  exclu (c'est une écriture, pas une relecture) ;
* ``R_session`` : cumul des ``R_turn`` de la session, à partir d'un point de
  départ fourni par l'appelant (le grand livre) ;
* ``series`` (#6433) : série par étape du fil principal (``steps``,
  ``C_first``, ``dC_max`` et son rang) pour les harnais qui publient l'usage de
  chaque appel ; additive, elle ne remplace aucune mesure principale ;
* le cache lu et écrit, les sous-agents mesurés à part, la déduplication des
  blocs d'un même appel et des mises à jour cumulatives.

**Observation seule.** Rien ici ne décide d'une rotation, ne change le seuil
legacy de 150 000, ni n'écrit au grand livre ou en SQL. Les fonctions
historiques d'``adapters`` (``usage_tokens``, ``reread_tokens``,
``context_tokens``) gardent exactement leurs valeurs ; elles prennent
seulement leur lecture des champs dans :func:`usage_fields`, pour qu'une seule
table de clés serve aux deux chemins. Les tailles textuelles sont réduites
par les adaptateurs à des entiers ; aucun contenu de prompt ou de résultat
n’est conservé par ce module.

Absence et qualité (contrat §2.4) : une valeur absente vaut ``None`` avec une
raison, jamais ``0``. Un ``0`` réel reste une mesure. Les qualités sont
``measured``, ``derived``, ``fallback``, ``partial`` et ``unknown`` ; le nom du
modèle peut en plus être ``requested`` quand seul le lancement le nomme, jamais
une mesure runtime (§3.1).

Conventions retenues (§2.2) :

===============  =================  ================  ==========================
Harnais          entrée             cache lu          cache écrit
===============  =================  ================  ==========================
Claude           ``input_tokens``   ``cache_read_…``  ``cache_creation_…``
Codex            ``input_tokens``   ``cached_input…``  —
                 (cache **inclus**) (sous-ensemble)
DeepSeek (dsh)   ``inputTokens``    ``cacheReadTokens`` —
ACP              ``used`` puis      ``cacheReadTokens`` —
                 ``inputTokens``    (0 dans le pont)
===============  =================  ================  ==========================

Le pont ACP publie ``output_tokens: 0`` faute de champ de sortie : pour ACP,
un zéro de sortie n'est **pas** une mesure d'``O_last`` (contrat §2.2).
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

SCHEMA = "ameesh-context/1"
#: révision du contrat publiée avec la politique du tour (CTX-01 r10, #11123 :
#: défaut de plafond Codex à 100 k ; même schéma, même mesure).
CONTRACT_REVISION = 10

#: qualités du contrat §2.4
MEASURED = "measured"
DERIVED = "derived"
FALLBACK = "fallback"
PARTIAL = "partial"
UNKNOWN = "unknown"
QUALITIES = (MEASURED, DERIVED, FALLBACK, PARTIAL, UNKNOWN)
#: ordre de confiance pour préférer une source à une autre sans additionner
#: deux mesures du même tour (CTX-02).
_QUALITY_RANK = {MEASURED: 5, DERIVED: 4, PARTIAL: 3, FALLBACK: 2, UNKNOWN: 1}
#: le nom **demandé** au lancement n'est pas une mesure runtime (§3.1) ; cette
#: qualité ne s'applique qu'au nom du modèle, jamais à un compteur.
REQUESTED = "requested"
#: qualités admises pour le modèle effectif : les mesures, plus ``requested``
MODEL_QUALITIES = QUALITIES + (REQUESTED,)

#: provenances d'une mesure
SOURCE_STREAM = "stream"
SOURCE_JOURNAL = "journal"
SOURCE_TOTAL = "total"
SOURCE_LEDGER = "ledger"

#: raisons publiées avec une valeur absente ou partielle. Elles sont stables :
#: un consommateur peut les compter, pas les traduire en décision.
REASON_NO_CALL = "no_call"
REASON_NO_MEASURE = "no_measure"
REASON_CONTEXT_UNKNOWN = "context_unknown"
REASON_INPUT_UNKNOWN = "input_unknown"
REASON_OUTPUT_UNKNOWN = "output_unknown"
REASON_CACHE_READ_UNKNOWN = "cache_read_unknown"
REASON_CACHE_WRITE_UNKNOWN = "cache_write_unknown"
REASON_NO_CACHE_WRITE = "harness_without_cache_write"
REASON_UNQUALIFIED_CACHE_WRITE = "unqualified_cache_write"
REASON_CUMULATIVE_BASELINE_UNKNOWN = "cumulative_baseline_unknown"
REASON_CUMULATIVE_DECREASED = "cumulative_decreased"
REASON_TOTAL_INPUT_UNKNOWN = "total_input_unknown"
REASON_TOTAL_OUTPUT_UNKNOWN = "total_output_unknown"
REASON_TOTAL_CACHE_READ_UNKNOWN = "total_cache_read_unknown"
REASON_NO_TOTAL = "no_total_measure"
REASON_TURN_INTERRUPTED = "turn_interrupted"
REASON_TURN_NOT_MEASURED = "turn_not_measured"
REASON_SESSION_BASELINE_UNKNOWN = "session_baseline_unknown"
REASON_NO_SESSION = "no_session"
REASON_SESSION_MISMATCH = "session_mismatch"
REASON_CALL_ID_UNKNOWN = "call_id_unknown"
REASON_CALL_BOUND_REACHED = "call_bound_reached"
#: #6433 : la série par étape n'a pas de croissance positive mesurable, ou
#: pas deux appels successifs pour en calculer une. Une croissance absente
#: n'est pas `0` : la valeur reste `null` avec sa raison.
REASON_NO_GROWTH = "no_growth"
REASON_NO_SUCCESSIVE_CALLS = "no_successive_calls"
#: #6433 : le harnais ne publie pas l'usage de chaque appel dans son flux
#: (Codex exec) ; le nombre d'étapes n'est alors pas mesuré, jamais supposé `0`.
REASON_NO_STEP_STREAM = "no_step_stream"
#: #4870 : une collecte de tour perdue (worker mort, réparation par un autre)
#: laisse un trou dans `R_session` ; la base reste inconnue, jamais un total
#: supposé reconstruit.
REASON_COLLECTION_LOST = "collection_lost"

#: #5148 : relevé du journal de session Codex pour ``C_last``/``O_last``. Ces
#: motifs disent **pourquoi** le journal n'a rien donné ; une valeur absente
#: reste ``null`` avec ``context_unknown`` (ou ``output_unknown``), jamais 0.
REASON_JOURNAL_MISSING = "journal_missing"
REASON_JOURNAL_UNREADABLE = "journal_unreadable"
REASON_TURN_NOT_IN_JOURNAL = "turn_not_in_journal"
REASON_LAST_USAGE_MISSING = "last_token_usage_missing"
#: #6044 : un appel du tour existe mais son contexte est illisible (pas de
#: ``last_token_usage``, ou ni entrée ni cache). Le pic connu est alors un
#: minorant, et une frontière de compaction peut tomber sur cet appel.
REASON_CALL_USAGE_UNKNOWN = "call_usage_unknown"

#: une valeur de flux est un entier positif ; au-delà, un flux pathologique ne
#: fait pas grossir la mémoire du tour (contrat §2.2, budget de performance).
MAX_CALLS = 10_000

#: noms de harnais reconnus, y compris les clés de format de flux
_HARNESS_ALIASES = {
    "claude": "claude",
    "claude-stream-json": "claude",
    "codex": "codex",
    "codex-json": "codex",
    "deepseek": "deepseek",
    "dsh": "deepseek",
    "dsh-json": "deepseek",
    "acp": "acp",
    "acp-json": "acp",
}


CONTENT_COUNT_KEYS = ("tool_calls", "tool_output_chars", "tool_output_max_chars",
                      "tool_output_chars_by_tool", "assistant_chars", "steps",
                      "context_first_chars")
TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:/-]{0,127}$")
MAX_TOOL_NAMES = 128


def text_chars(content) -> int:
    """Count textual model-facing blocks, never stringify metadata or images."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(block["text"]) for block in content
                   if isinstance(block, Mapping) and block.get("type") == "text"
                   and isinstance(block.get("text"), str))
    return 0


def stream_counts(harness: str, event: Mapping) -> dict:
    """Reduce a raw event to sizes and tool identities; retain no content."""
    kind = event.get("type")
    counts = {}
    if harness == "claude" and not event.get("parent_tool_use_id"):
        message = event.get("message") or {}
        blocks = message.get("content") or []
        if kind == "assistant" and isinstance(blocks, list):
            # Claude repeats usage/message ids across separately emitted blocks.
            # Ephemeral fingerprints distinguish those blocks without retaining text.
            counts["assistants"] = [
                ((str(message["id"]), hashlib.sha256(b["text"].encode()).hexdigest())
                 if message.get("id") else None, len(b["text"]))
                for b in blocks if isinstance(b, Mapping) and b.get("type") == "text"
                and isinstance(b.get("text"), str)]
            counts["starts"] = [(b.get("id"), b.get("name")) for b in blocks
                                if isinstance(b, Mapping) and b.get("type") == "tool_use"]
        elif kind == "user" and isinstance(blocks, list):
            counts["results"] = [(b.get("tool_use_id"), text_chars(b.get("content")))
                                 for b in blocks if isinstance(b, Mapping)
                                 and b.get("type") == "tool_result"]
    elif harness == "codex" and kind == "item.completed":
        item = event.get("item") or {}
        counts["step"] = 1
        if item.get("type") == "agent_message":
            counts["assistants"] = [(item.get("id"), text_chars(item.get("text")))]
        elif "aggregated_output" in item or "result" in item:
            name = item.get("tool") or item.get("name") or item.get("type")
            counts["starts"] = [(item.get("id"), name)]
            result = item.get("aggregated_output", item.get("result"))
            if isinstance(result, Mapping):
                result = result.get("content")
            counts["results"] = [(item.get("id"), text_chars(result))]
    elif harness == "deepseek":
        if kind == "status" and event.get("phase") == "step_end":
            counts["step"] = 1
        elif kind == "text":
            counts["assistants"] = [(None, text_chars(event.get("text")))]
        elif kind == "tool_call":
            counts["starts"] = [(event.get("callId"), event.get("tool"))]
        elif kind == "tool_result":
            counts["results"] = [(event.get("callId"), text_chars(event.get("result")))]
    return counts


class ContextMetricsError(ValueError):
    """Un appel de l'API de normalisation est invalide."""


def _token(usage: Mapping | None, *keys: str) -> int | None:
    """Première clé numérique de ``usage`` parmi ``keys``, bornée à zéro.

    Même lecture que l'historique ``adapters.usage_tokens`` : la première clé
    présente et lisible gagne, une valeur illisible ou booléenne est ignorée.
    ``None`` quand aucune clé ne porte de mesure (jamais ``0`` par défaut).
    """
    if not isinstance(usage, Mapping):
        return None
    for key in keys:
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return max(int(value), 0)
    return None


@dataclass(frozen=True)
class UsageFields:
    """Les quatre champs d'usage d'un événement, avant convention de harnais."""

    input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None

    def to_dict(self) -> dict:
        return {
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
        }


def usage_fields(usage: Mapping | None) -> UsageFields:
    """Lit les champs d'usage bruts, sans les confondre avec zéro.

    C'est la source unique des clés : ``adapters.usage_tokens`` garde son
    contrat historique (absence = 0) en reprenant ces champs, tandis que le
    contrat ``ameesh-context/1`` les publie en ``None`` et raison.
    """
    return UsageFields(
        input_tokens=_token(usage, "input_tokens", "inputTokens"),
        cache_read_tokens=_token(
            usage, "cache_read_input_tokens", "cached_input_tokens", "cacheReadTokens"),
        cache_write_tokens=_token(usage, "cache_creation_input_tokens"),
        output_tokens=_token(usage, "output_tokens", "outputTokens"),
    )


@dataclass(frozen=True)
class Convention:
    """Comment un harnais compte le cache (contrat §2.2)."""

    harness: str
    #: l'entrée inclut déjà le cache lu (Codex) : ne jamais l'additionner
    input_includes_cache: bool = False
    #: le harnais publie un champ d'écriture de cache (Claude)
    publishes_cache_write: bool = False
    #: l'écriture de cache appartient à ``C_last`` (Claude), jamais à ``R_turn``
    cache_write_in_context: bool = False
    #: un zéro de sortie n'est pas une mesure (pont ACP)
    output_zero_unknown: bool = False


CONVENTIONS = {
    "claude": Convention("claude", input_includes_cache=False,
                         publishes_cache_write=True,
                         cache_write_in_context=True),
    "codex": Convention("codex", input_includes_cache=True),
    "deepseek": Convention("deepseek"),
    "acp": Convention("acp", output_zero_unknown=True),
}


def convention(harness: str | None) -> Convention:
    """La convention d'un harnais ; un harnais inconnu suit le cas générique.

    Le cas générique est celui de DeepSeek/Claude pour l'entrée (champs
    séparés) mais sans écriture de cache : un harnais non qualifié qui en
    publierait une est marqué ``unqualified_cache_write`` plutôt qu'agrégé
    silencieusement (contrat §2.2).
    """
    key = str(harness or "").strip().lower()
    key = _HARNESS_ALIASES.get(key, key)
    return CONVENTIONS.get(key, Convention(key or "unknown"))


def _reasons(*groups: tuple[str, ...]) -> tuple[str, ...]:
    """Union ordonnée des raisons, sans doublon."""
    out: list[str] = []
    for group in groups:
        for reason in group:
            if reason and reason not in out:
                out.append(reason)
    return tuple(out)


@dataclass(frozen=True)
class Measure:
    """Une valeur publiée : valeur, qualité, raisons, granularité et source.

    ``granularity`` vaut ``call`` (un appel), ``turn`` (une remise de fin de
    tour, Codex exec), ``session`` (cumul de session) ou ``mixed``. ``source``
    dit d'où vient la mesure (flux, journal, total cumulé, grand livre).
    """

    value: int | None = None
    quality: str = UNKNOWN
    reasons: tuple[str, ...] = ()
    granularity: str = "call"
    source: str = SOURCE_STREAM

    @property
    def known(self) -> bool:
        return self.value is not None

    def degraded(self, reason: str) -> "Measure":
        """La même valeur, marquée incomplète par un motif de tour."""
        if self.value is None:
            return Measure(None, UNKNOWN, _reasons(self.reasons, (reason,)),
                           self.granularity, self.source)
        quality = self.quality if self.quality in (PARTIAL, UNKNOWN) else PARTIAL
        return Measure(self.value, quality, _reasons(self.reasons, (reason,)),
                       self.granularity, self.source)

    def to_dict(self) -> dict:
        return {
            "value": self.value,
            "quality": self.quality,
            "reasons": list(self.reasons),
            "granularity": self.granularity,
            "source": self.source,
        }


def _aggregate_granularity(measures: list[Measure]) -> str:
    kinds = {measure.granularity for measure in measures}
    return kinds.pop() if len(kinds) == 1 else ("mixed" if kinds else "call")


def _aggregate_source(measures: list[Measure]) -> str:
    sources = {measure.source for measure in measures}
    return sources.pop() if len(sources) == 1 else ("mixed" if sources else "none")


def _sum_measures(measures: list[Measure], *, missing_reason: str) -> Measure:
    """Somme de mesures : valeur partielle si une composante manque.

    Une somme dont toutes les composantes sont inconnues reste ``None`` : on
    ne publie pas ``0`` à la place d'une absence (contrat §2.4).
    """
    if not measures:
        return Measure(None, UNKNOWN, (missing_reason,), "call", "none")
    known = [measure for measure in measures if measure.value is not None]
    reasons = _reasons(*(measure.reasons for measure in measures
                         if measure.quality not in (MEASURED, DERIVED)))
    if not known:
        return Measure(None, UNKNOWN, reasons or (missing_reason,),
                       _aggregate_granularity(measures),
                       _aggregate_source(measures))
    value = sum(int(measure.value) for measure in known)
    degraded = any(measure.quality not in (MEASURED, DERIVED)
                   for measure in measures)
    return Measure(value, PARTIAL if degraded else MEASURED, reasons,
                   _aggregate_granularity(measures),
                   _aggregate_source(measures))


@dataclass(frozen=True)
class CallMeasure:
    """Les mesures d'UN appel au modèle, dans la convention de son harnais."""

    usage: UsageFields
    c_last: Measure
    o_last: Measure
    reread: Measure
    cache_read: Measure
    cache_write: Measure


def call_measure(harness: str | None, usage: Mapping | None, *,
                 source: str = SOURCE_STREAM,
                 call_id: str | None = None) -> CallMeasure:
    """Normalise l'usage d'un appel selon la convention du harnais.

    ``C_last`` inclut le cache lu et, pour Claude, le cache écrit ; ``R_turn``
    n'inclut jamais le cache écrit. Codex ne fait jamais ``input + cached`` :
    son entrée contient déjà le cache. Une clé absente rend la valeur ``None``
    avec une raison, sauf pour la relecture où la partie connue est publiée
    ``partial`` (une somme partielle reste une information nommée).
    """
    conv = convention(harness)
    fields = usage_fields(usage)

    # ACP : `used` est l'entrée du dernier usage_update ; le pont publie déjà
    # `inputTokens`, mais le contrat nomme `used` en premier.
    input_tokens = fields.input_tokens
    if conv.harness == "acp":
        used = _token(usage, "used")
        if used is not None:
            input_tokens = used

    cache_read = fields.cache_read_tokens
    cache_write = fields.cache_write_tokens
    output = fields.output_tokens

    # -- C_last ---------------------------------------------------------
    c_value: int | None
    c_quality: str
    c_reasons: tuple[str, ...] = ()
    if conv.input_includes_cache:
        if input_tokens is not None:
            c_value, c_quality = input_tokens, MEASURED
        elif cache_read is not None:
            # max(entrée, cache) avec l'entrée manquante : repli nommé
            c_value, c_quality = cache_read, FALLBACK
            c_reasons = (REASON_INPUT_UNKNOWN,)
        else:
            c_value, c_quality = None, UNKNOWN
            c_reasons = (REASON_CONTEXT_UNKNOWN,)
        if cache_write is not None:
            c_reasons = _reasons(c_reasons, (REASON_UNQUALIFIED_CACHE_WRITE,))
            c_quality = PARTIAL if c_value is not None else UNKNOWN
    else:
        if input_tokens is None:
            c_value, c_quality = None, UNKNOWN
            c_reasons = (REASON_CONTEXT_UNKNOWN,)
        elif cache_read is None:
            c_value, c_quality = None, UNKNOWN
            c_reasons = (REASON_CACHE_READ_UNKNOWN,)
        elif conv.cache_write_in_context and cache_write is None:
            c_value, c_quality = None, UNKNOWN
            c_reasons = (REASON_CACHE_WRITE_UNKNOWN,)
        else:
            c_value = input_tokens + cache_read
            if conv.cache_write_in_context:
                c_value += int(cache_write or 0)
            c_quality = MEASURED
            if cache_write is not None and not conv.cache_write_in_context:
                c_reasons = (REASON_UNQUALIFIED_CACHE_WRITE,)
                c_quality = PARTIAL

    # -- R_turn (relecture de l'appel) ---------------------------------
    r_value: int | None
    r_quality: str
    r_reasons: tuple[str, ...] = ()
    if conv.input_includes_cache:
        if input_tokens is not None:
            r_value, r_quality = input_tokens, MEASURED
        elif cache_read is not None:
            r_value, r_quality = cache_read, FALLBACK
            r_reasons = (REASON_INPUT_UNKNOWN,)
        else:
            r_value, r_quality = None, UNKNOWN
            r_reasons = (REASON_CONTEXT_UNKNOWN,)
    elif input_tokens is None:
        r_value, r_quality = None, UNKNOWN
        r_reasons = (REASON_INPUT_UNKNOWN,)
    elif cache_read is None:
        # la partie connue est publiée, explicitement partielle
        r_value, r_quality = input_tokens, PARTIAL
        r_reasons = (REASON_CACHE_READ_UNKNOWN,)
    else:
        r_value, r_quality = input_tokens + cache_read, MEASURED

    if conv.harness == "claude" and call_id is None:
        r_reasons = _reasons(r_reasons, (REASON_CALL_ID_UNKNOWN,))
        r_quality = PARTIAL if r_value is not None else UNKNOWN

    # -- O_last ---------------------------------------------------------
    if output is None:
        o_value, o_quality, o_reasons = None, UNKNOWN, (REASON_OUTPUT_UNKNOWN,)
    elif conv.output_zero_unknown and output == 0:
        o_value, o_quality, o_reasons = None, UNKNOWN, (REASON_OUTPUT_UNKNOWN,)
    else:
        o_value, o_quality, o_reasons = output, MEASURED, ()

    # -- cache lu et écrit ---------------------------------------------
    if cache_read is None:
        cr_value, cr_quality = None, UNKNOWN
        cr_reasons: tuple[str, ...] = (REASON_CACHE_READ_UNKNOWN,)
    else:
        cr_value, cr_quality, cr_reasons = cache_read, MEASURED, ()

    if conv.publishes_cache_write:
        if cache_write is None:
            cw_value, cw_quality = None, UNKNOWN
            cw_reasons = (REASON_CACHE_WRITE_UNKNOWN,)
        else:
            cw_value, cw_quality, cw_reasons = cache_write, MEASURED, ()
    else:
        cw_value, cw_quality = 0, DERIVED
        cw_reasons = (REASON_NO_CACHE_WRITE,)
        if cache_write is not None:
            cw_reasons = _reasons(cw_reasons, (REASON_UNQUALIFIED_CACHE_WRITE,))

    return CallMeasure(
        usage=fields,
        c_last=Measure(c_value, c_quality, c_reasons, "call", source),
        o_last=Measure(o_value, o_quality, o_reasons, "call", source),
        reread=Measure(r_value, r_quality, r_reasons, "call", source),
        cache_read=Measure(cr_value, cr_quality, cr_reasons, "call", source),
        cache_write=Measure(cw_value, cw_quality, cw_reasons, "call", source),
    )


class TurnNormalizer:
    """Accumule les compteurs d'un tour, fil principal et sous-agents séparés.

    Le normalisateur est volontairement **hors décision** : il ne lit aucun
    seuil et ne rend pas de verdict de rotation. Il est remis à zéro à chaque
    tour (l'appelant en crée un neuf) ; ``session_reread`` porte le cumul des
    tours précédents de la même session, tel que le grand livre le connaît.

    Déduplication : un appel est identifié par ``call_id`` quand le flux en
    publie un. Des blocs répétés du même message (Claude répète l'usage sur
    chaque bloc) sont ainsi comptés une fois ; une mise à jour du même appel
    remplace la mesure précédente au lieu de s'y ajouter. Sans ``call_id``,
    chaque événement est un appel distinct — l'information manque, elle est
    nommée ``call_id_unknown`` pour Claude.

    Codex : ``turn.completed`` publie un cumul de **fil**, pas un tour. On le
    remet via :meth:`total`, qui travaille en delta à partir d'un point de
    départ (:meth:`baseline` ou ``cumulative``). Le flux ``codex exec --json``
    ne publie pas d'usage d'appel : le ``last_token_usage`` du journal de
    session se remet via :meth:`journal_call`, qui alimente ``C_last`` et
    ``O_last`` **sans** entrer dans ``R_turn`` ni dans les caches cumulés (le
    journal ne publie qu'un appel, pas le tour). :meth:`journal_unavailable`
    nomme le motif d'un journal muet ; la source de ``R_turn`` reste choisie
    automatiquement : un cumul observé remplace la somme des appels, jamais
    les deux additionnés.
    """

    def __init__(self, harness: str | None, *, session: str | None = None,
                 turn: str | None = None, model: str | None = None,
                 mode: str | None = None, role: str | None = None,
                 source: str = SOURCE_STREAM, session_reread: int | None = None,
                 session_reread_quality: str = MEASURED,
                 session_reread_reasons: Iterable[str] = (),
                 cumulative: Mapping | None = None,
                 reread_source: str = "auto", max_calls: int = MAX_CALLS,
                 context_first_chars: int | None = None):
        if reread_source not in ("auto", "calls", "totals"):
            raise ContextMetricsError(
                "reread_source must be auto, calls or totals")
        if session_reread_quality not in QUALITIES:
            raise ContextMetricsError(
                "session_reread_quality must be one of %s" % ", ".join(QUALITIES))
        self.convention = convention(harness)
        self.harness = self.convention.harness
        self.session = str(session) if session else None
        self.turn = str(turn) if turn else None
        self.model = model
        #: provenance du nom : ``requested`` tant que le flux n'a pas annoncé
        #: le modèle effectif, ``measured`` après cette annonce (§3.1). Un nom
        #: de lancement n'est jamais publié comme une mesure runtime.
        self.model_quality = REQUESTED if model else UNKNOWN
        self.mode = mode
        self.role = role
        self.source = source
        self.session_reread = session_reread
        #: qualité et raisons de la base ``R_session`` : une base partielle
        #: (trou dans un tour précédent) ne devient jamais ``measured`` après
        #: l'ajout d'un tour complet (#4870, B cx1). ``None`` = inconnue.
        self.session_reread_quality = session_reread_quality
        self.session_reread_reasons = tuple(str(r) for r in
                                            (session_reread_reasons or ()))
        self.reread_source = reread_source
        self.max_calls = max(1, int(max_calls))
        self._calls: list[CallMeasure] = []
        self._subcalls: list[CallMeasure] = []
        #: #5148 : dernier appel lu au journal Codex (hors flux), et motif
        #: d'absence du journal. Le premier alimente C_last/O_last seulement.
        self._journal_call: CallMeasure | None = None
        #: #6044 : pic des contextes du tour lu au journal Codex (le journal
        #: porte chaque appel, pas seulement le dernier). Il alimente C_peak.
        self._journal_peak: Measure | None = None
        #: #6044 : un appel du tour sans contexte lisible rend le pic partiel
        #: (minorant) et ses raisons sont publiées avec C_peak.
        self._journal_peak_partial = False
        self._journal_peak_reasons: tuple[str, ...] = ()
        self._journal_reason: str | None = None
        #: #9852 : cumul des appels du tour lu au journal Codex. Il complète
        #: ``R_turn``/``O``/``cache_read`` quand le flux n'a pas de point de
        #: départ cumulé (``cumulative_baseline_unknown``) ; ce n'est jamais
        #: additionné à un total de flux déjà mesuré.
        self._journal_totals: dict[str, Measure] | None = None
        self._index: dict[tuple[bool, str], int] = {}
        self._content_counts = dict.fromkeys(CONTENT_COUNT_KEYS, 0)
        self._content_counts["tool_output_chars_by_tool"] = {}
        if self.harness not in ("claude", "codex", "deepseek"):
            # Les tailles de flux ne sont lues que pour ces trois harnais ;
            # la consigne composée par le runner, elle, est mesurée pour tous.
            self._content_counts = dict.fromkeys(CONTENT_COUNT_KEYS)
        self._content_counts["context_first_chars"] = context_first_chars
        self._tool_names = {}
        self._result_ids = set()
        self._assistant_sizes = {}
        self._stream_steps = 0
        self._count = 0
        self._duplicates = 0
        self._replaced = 0
        self._dropped = 0
        self._session_mismatch = False
        self._interrupted = False
        self._finished: dict | None = None
        self._totals_seen = False
        self._total_observations = 0
        self._cumulative: dict[str, int | None] = {
            "input": None, "cache_read": None, "output": None}
        self._total = {
            "reread": {"value": 0, "known": 0, "missing": False, "reasons": []},
            "output": {"value": 0, "known": 0, "missing": False, "reasons": []},
            "cache_read": {"value": 0, "known": 0, "missing": False, "reasons": []},
        }
        if cumulative is not None:
            self.baseline(cumulative)

    # -- alimentation ---------------------------------------------------
    def baseline(self, usage: Mapping | None) -> "TurnNormalizer":
        """Fixe le cumul de fil Codex **avant** le tour, sans le compter."""
        fields = usage_fields(usage)
        self._cumulative = {
            "input": fields.input_tokens,
            "cache_read": fields.cache_read_tokens,
            "output": fields.output_tokens,
        }
        return self

    def call(self, usage: Mapping | None, call_id: str | None = None, *,
             subagent: bool = False, source: str | None = None) -> "TurnNormalizer":
        """Ajoute l'usage d'un appel (ou met à jour le même ``call_id``)."""
        self._ensure_open()
        if not isinstance(usage, Mapping):
            raise ContextMetricsError("a call usage must be a mapping")
        if self._session_mismatch:
            return self
        measure = call_measure(self.harness, usage, source=source or self.source,
                               call_id=call_id)
        key: tuple[bool, str] | None = None
        if call_id is not None and str(call_id) != "":
            key = (bool(subagent), str(call_id))
        target = self._subcalls if subagent else self._calls
        if key is not None and key in self._index:
            position = self._index[key]
            previous = target[position]
            if previous == measure:
                self._duplicates += 1
                return self
            target[position] = measure
            self._replaced += 1
            return self
        if self._count >= self.max_calls:
            self._dropped += 1
            return self
        target.append(measure)
        if key is not None:
            self._index[key] = len(target) - 1
        self._count += 1
        return self

    def total(self, usage: Mapping | None) -> "TurnNormalizer":
        """Ajoute un cumul de fil (Codex) et n'en retient que le **delta**.

        Sans point de départ connu, le premier cumul ne peut pas être attribué
        au tour : ``R_turn``/``O`` restent inconnus avec
        ``cumulative_baseline_unknown``, puis le cumul suivant donne un delta
        valide. Un fil neuf se déclare avec ``cumulative={...: 0}``.
        """
        self._ensure_open()
        if not isinstance(usage, Mapping):
            raise ContextMetricsError("a total usage must be a mapping")
        if self._session_mismatch:
            return self
        fields = usage_fields(usage)
        self._totals_seen = True
        self._total_observations += 1

        def take(kind: str, key: str, value: int | None, missing_reason: str) -> None:
            slot = self._total[kind]
            if value is None:
                slot["missing"] = True
                if missing_reason not in slot["reasons"]:
                    slot["reasons"].append(missing_reason)
                return
            base = self._cumulative.get(key)
            if base is None:
                slot["missing"] = True
                if REASON_CUMULATIVE_BASELINE_UNKNOWN not in slot["reasons"]:
                    slot["reasons"].append(REASON_CUMULATIVE_BASELINE_UNKNOWN)
            else:
                delta = int(value) - int(base)
                if delta < 0:
                    # un cumul qui recule (fil repris, autre fil) ne compte
                    # pas négativement ; le tour reste partiel et le dit
                    slot["missing"] = True
                    if REASON_CUMULATIVE_DECREASED not in slot["reasons"]:
                        slot["reasons"].append(REASON_CUMULATIVE_DECREASED)
                else:
                    slot["value"] += delta
                    slot["known"] += 1
            self._cumulative[key] = int(value)

        take("reread", "input", fields.input_tokens, REASON_TOTAL_INPUT_UNKNOWN)
        take("output", "output", fields.output_tokens, REASON_TOTAL_OUTPUT_UNKNOWN)
        take("cache_read", "cache_read", fields.cache_read_tokens,
             REASON_TOTAL_CACHE_READ_UNKNOWN)
        return self

    def observe(self, parsed: Mapping | None) -> "TurnNormalizer":
        """Ajoute les mesures d'un événement déjà analysé par un adaptateur.

        Seuls ``call_usage``/``subagent_call_usage`` (usage d'un appel) et
        ``usage_total`` (cumul de fil) sont comptés. Pour Codex, un
        ``usage`` sans ``call_usage`` est le cumul de ``turn.completed`` ; pour
        les autres harnais, ``usage`` est un agrégat de tour et n'est pas un
        appel : il est ignoré (jamais compté comme un appel).

        Le ``model`` annoncé par le flux est le modèle **effectif** : il
        remplace le nom demandé au lancement et sa qualité devient
        ``measured``. Sans annonce, le nom garde sa provenance ``requested``.
        """
        self._ensure_open()
        if not isinstance(parsed, Mapping):
            return self
        self._observe_sizes(parsed.get("content_counts"))
        announced_model = parsed.get("model")
        if isinstance(announced_model, str) and announced_model.strip():
            self.model = announced_model.strip()
            self.model_quality = MEASURED
        session = parsed.get("session")
        if session:
            session = str(session)
            if self.session is None:
                self.session = session
            elif session != self.session:
                # un relevé d'une autre session n'est ni reporté ni additionné
                self._session_mismatch = True
        call = parsed.get("call_usage")
        sub = parsed.get("subagent_call_usage")
        if isinstance(call, Mapping):
            self.call(call, parsed.get("call_id"))
        if isinstance(sub, Mapping):
            self.call(sub, parsed.get("call_id"), subagent=True)
        total = parsed.get("usage_total")
        if isinstance(total, Mapping):
            self.total(total)
        elif not isinstance(call, Mapping) and not isinstance(sub, Mapping) \
                and self.harness == "codex" \
                and isinstance(parsed.get("usage"), Mapping):
            self.total(parsed["usage"])
        return self

    def _observe_sizes(self, counts) -> None:
        if not isinstance(counts, Mapping):
            return
        values = self._content_counts
        self._stream_steps += counts.get("step", 0)
        for identity, size in counts.get("assistants", ()):
            previous = self._assistant_sizes.get(identity, 0) if identity else 0
            values["assistant_chars"] += max(0, size - previous)
            if identity and len(self._assistant_sizes) < self.max_calls:
                self._assistant_sizes[identity] = max(size, previous)
        for identity, name in counts.get("starts", ()):
            if not identity or identity not in self._tool_names:
                values["tool_calls"] += 1
            if identity and len(self._tool_names) < self.max_calls:
                self._tool_names[identity] = name if isinstance(name, str) \
                    and TOOL_NAME_RE.fullmatch(name) else "unknown"
        for identity, size in counts.get("results", ()):
            if identity and identity in self._result_ids:
                continue
            if identity and len(self._result_ids) < self.max_calls:
                self._result_ids.add(identity)
            name = self._tool_names.get(identity, "unknown")
            by_tool = values["tool_output_chars_by_tool"]
            if name not in by_tool and len(by_tool) >= MAX_TOOL_NAMES:
                name = "other"
            by_tool[name] = by_tool.get(name, 0) + size
            if not identity or identity not in self._tool_names:
                values["tool_calls"] += 1
            values["tool_output_chars"] += size
            values["tool_output_max_chars"] = max(values["tool_output_max_chars"], size)

    # -- journal de session Codex (#5148) --------------------------------
    def journal_call(self, usage: Mapping | None, *,
                     peak_usage: Mapping | None = None,
                     peak_partial: bool = False,
                     peak_reasons: Iterable[str] = ()) -> "TurnNormalizer":
        """Le dernier appel du fil principal, lu au journal Codex.

        ``codex exec --json`` ne publie pas d'usage d'appel : le journal de
        session du fil porte le ``last_token_usage`` du dernier ``token_count``.
        Cette mesure est un appel réel, mais **seul** : elle alimente
        ``C_last``/``O_last`` et n'entre ni dans ``R_turn`` (cumul du tour) ni
        dans les caches cumulés, qui restent mesurés par le flux. Un appel de
        flux, s'il existe, reste prioritaire — jamais les deux additionnés.

        #6044 : ``peak_usage`` porte le ``last_token_usage`` du **plus gros**
        appel du tour, également lu au journal. Il alimente ``C_peak`` : une
        compaction native peut faire retomber le dernier contexte, et le pic
        d'avant reste alors la mesure qui compte. ``usage`` peut être ``None``
        quand seul le pic est lisible ; le motif d'absence du dernier appel est
        publié par :meth:`journal_unavailable`.

        ``peak_partial`` et ``peak_reasons`` viennent du journal quand un appel
        du tour existe sans contexte lisible : le maximum des valeurs connues
        est alors un **minorant**, publié ``partial`` avec sa raison, jamais
        présenté comme une mesure complète.
        """
        self._ensure_open()
        if self._session_mismatch:
            return self
        self._journal_peak_partial = bool(peak_partial)
        self._journal_peak_reasons = tuple(
            str(reason) for reason in (peak_reasons or ()) if reason)
        if self._journal_peak_partial and not self._journal_peak_reasons:
            self._journal_peak_reasons = (REASON_CALL_USAGE_UNKNOWN,)
        if isinstance(peak_usage, Mapping):
            self._journal_peak = call_measure(
                self.harness, peak_usage, source=SOURCE_JOURNAL).c_last
        if not isinstance(usage, Mapping):
            return self
        self._journal_call = call_measure(self.harness, usage,
                                          source=SOURCE_JOURNAL)
        if self._journal_peak is None:
            # un seul appel lisible : le pic est ce dernier appel
            self._journal_peak = self._journal_call.c_last
        return self

    def journal_turn_total(self, usage: Mapping | None, *,
                           partial: bool = False,
                           reasons: Iterable[str] = ()) -> "TurnNormalizer":
        """Le cumul **des appels du tour** lu au journal Codex (#9852).

        ``codex exec --json`` publie un cumul de fil dont le point de départ
        manque souvent : ``R_turn`` restait alors inconnu avec
        ``cumulative_baseline_unknown`` sur tous les tours Codex. Le journal
        porte déjà la somme des ``last_token_usage`` du tour (#7494, ``usage_total``
        dans :meth:`cost.CostBook.codex_turn_last_call_usage`) ; c'est un
        cumul de tour, sans base à retrancher, qui alimente ``R_turn``,
        ``O`` et le cache lu. Il ne complète jamais un total de flux déjà
        mesuré (priorité au flux, jamais d'addition) et n'entre pas dans
        ``C_last``/``C_peak`` : ces mesures restent au dernier appel et au pic
        du journal.

        ``partial`` et ``reasons`` viennent du journal quand un appel du tour
        est illisible : la somme est alors un minorant nommé, jamais présentée
        comme complète.
        """
        self._ensure_open()
        if self._session_mismatch or not isinstance(usage, Mapping):
            return self
        measure = call_measure(self.harness, usage, source=SOURCE_JOURNAL)
        values = {
            "reread": measure.reread,
            "output": measure.o_last,
            "cache_read": measure.cache_read,
        }
        extra = tuple(str(reason) for reason in (reasons or ()) if reason)
        if partial and not extra:
            extra = (REASON_CALL_USAGE_UNKNOWN,)
        self._journal_totals = {
            name: Measure(
                value.value,
                PARTIAL if (partial and value.value is not None) else value.quality,
                _reasons(value.reasons, extra), "turn", value.source)
            for name, value in values.items()
        }
        return self

    def journal_unavailable(self, reason: str | None = None) -> "TurnNormalizer":
        """Nomme le motif d'un journal Codex muet pour ce tour (#5148).

        ``C_last`` et ``O_last`` restent ``None`` avec ``context_unknown`` (ou
        ``output_unknown``) et ce motif distinct : ``journal_missing``,
        ``journal_unreadable``, ``turn_not_in_journal``,
        ``last_token_usage_missing`` ou ``no_call``. La mesure d'un tour
        précédent n'est jamais reprise.
        """
        self._ensure_open()
        self._journal_reason = str(reason) if reason else REASON_NO_CALL
        return self

    # -- sortie ---------------------------------------------------------
    def live_reread(self) -> dict:
        """Les relectures à cet instant du tour, sans clore le normalisateur.

        ``R_turn`` et ``R_session`` portent ``None`` si la mesure manque (jamais
        ``0``), et tous deux si un relevé vient d'une autre session ;
        ``base`` est le cumul des tours précédents. Le verdict reste à
        l'appelant : le normalisateur ne lit aucun seuil.
        """
        if self._session_mismatch:
            return {"R_turn": None, "R_session": None, "base": None}
        principal = self._principal_measures()
        return {"R_turn": principal["R_turn"].value,
                "R_session": principal["R_session"].value,
                "base": self.session_reread}

    def finish(self, *, interrupted: bool = False) -> dict:
        """Clôt le tour et rend l'observation ``ameesh-context/1``.

        Idempotent : un second appel rend le même document sans additionner
        deux fois ``R_turn`` au cumul de session.
        """
        if self._finished is not None:
            return self._finished
        self._interrupted = bool(interrupted)
        principal = self._principal_measures()
        subagents = self._subagent_measures()
        if self._dropped:
            # la borne a écarté des appels : le dernier appel retenu n'est plus
            # forcément le dernier du tour, et les sommes sont des minorants.
            principal = {key: value.degraded(REASON_CALL_BOUND_REACHED)
                         for key, value in principal.items()}
            subagents = {key: value.degraded(REASON_CALL_BOUND_REACHED)
                         for key, value in subagents.items()}
        if self._interrupted:
            principal = {key: value.degraded(REASON_TURN_INTERRUPTED)
                         for key, value in principal.items()}
            subagents = {key: value.degraded(REASON_TURN_INTERRUPTED)
                         for key, value in subagents.items()}
        if self._session_mismatch:
            principal = {key: value.degraded(REASON_SESSION_MISMATCH)
                         for key, value in principal.items()}
            subagents = {key: value.degraded(REASON_SESSION_MISMATCH)
                         for key, value in subagents.items()}

        r_turn = principal["R_turn"]
        if self.session is not None and not self._session_mismatch \
                and r_turn.value is not None and self.session_reread is not None:
            # La base garde la qualité du cumul : un tour partiel laisse la
            # session partielle pour les tours suivants du même normalisateur.
            self.session_reread_quality = MEASURED if (
                self.session_reread_quality in (MEASURED, DERIVED)
                and r_turn.quality in (MEASURED, DERIVED)) else PARTIAL
            self.session_reread_reasons = _reasons(
                self.session_reread_reasons, r_turn.reasons)
            self.session_reread += int(r_turn.value)

        series = self._series_measures()
        all_measures = list(principal.values())
        if self._subcalls:
            all_measures += [value for key, value in subagents.items()
                             if key != "calls"]
        partial = any(measure.quality in (PARTIAL, UNKNOWN)
                      for measure in all_measures) \
            or bool(self._dropped) or self._session_mismatch or self._interrupted
        reasons = _reasons(*(measure.reasons for measure in all_measures))
        if self._dropped:
            reasons = _reasons(reasons, (REASON_CALL_BOUND_REACHED,))

        core = ("C_last", "C_peak", "O_last", "R_turn", "R_session", "O")
        sub_core = ("C_last", "O_last", "R_turn", "O")
        self._finished = {
            "schema": SCHEMA,
            "harness": self.harness,
            "model": self.model,
            "model_quality": self.model_quality,
            "mode": self.mode,
            "role": self.role,
            "session": self.session,
            "turn": self.turn,
            "source": self.source,
            "partial": partial,
            "measures": {key: principal[key].to_dict() for key in core},
            # #6433 : série par étape du fil principal (additive). Elle se lit
            # sur le flux seulement ; le journal Codex ne porte pas la
            # chronologie complète des appels.
            "series": series,
            "cache": {
                "read_tokens": principal["cache_read_tokens"].to_dict(),
                "write_tokens": principal["cache_write_tokens"].to_dict(),
                "input_includes_read": self.convention.input_includes_cache,
                "write_in_context": self.convention.cache_write_in_context,
                "write_in_reread": False,
            },
            "subagents": {
                "calls": len(self._subcalls),
                **{key: subagents[key].to_dict() for key in sub_core},
                "cache": {
                    "read_tokens": subagents["cache_read_tokens"].to_dict(),
                    "write_tokens": subagents["cache_write_tokens"].to_dict(),
                },
            },
            "counts": {
                **self._content_counts,
                "steps": (len(self._calls) if self.harness == "claude" else
                          self._stream_steps if self.harness in ("codex", "deepseek")
                          else None),
                "calls": len(self._calls),
                "subagent_calls": len(self._subcalls),
                "journal_calls": 1 if self._journal_call is not None else 0,
                "totals": self._total_observations,
                "duplicates": self._duplicates,
                "replaced": self._replaced,
                "dropped": self._dropped,
            },
            "reasons": list(reasons),
            "finished": True,
        }
        return self._finished

    # -- interne --------------------------------------------------------
    def _ensure_open(self) -> None:
        if self._finished is not None:
            raise ContextMetricsError("the turn is already finished")

    def _reread_source(self) -> str:
        if self.reread_source != "auto":
            return self.reread_source
        return "totals" if self._totals_seen else "calls"

    def _principal_measures(self) -> dict[str, Measure]:
        source = self._reread_source()
        c_last = self._last_call_measure("c_last", REASON_CONTEXT_UNKNOWN)
        o_last = self._last_call_measure("o_last", REASON_OUTPUT_UNKNOWN)
        if source == "totals":
            r_turn = self._total_measure("reread")
            output = self._total_measure("output", missing_reason=REASON_NO_MEASURE)
            cache_read = self._total_measure("cache_read")
        else:
            r_turn = _sum_measures([call.reread for call in self._calls],
                                   missing_reason=REASON_NO_CALL)
            output = _sum_measures([call.o_last for call in self._calls],
                                   missing_reason=REASON_NO_CALL)
            cache_read = _sum_measures([call.cache_read for call in self._calls],
                                       missing_reason=REASON_NO_CALL)
        # #9852 : le cumul du tour lu au journal Codex ne remplace une mesure
        # de flux que s'il est plus complet (jamais les deux additionnés).
        r_turn = self._prefer_journal_total("reread", r_turn)
        output = self._prefer_journal_total("output", output)
        cache_read = self._prefer_journal_total("cache_read", cache_read)
        cache_write = self._cache_write_measure()
        return {
            "C_last": c_last,
            "C_peak": self._peak_measure(self._calls),
            "O_last": o_last,
            "R_turn": r_turn,
            "R_session": self._session_measure(r_turn),
            "O": output,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
        }

    def _prefer_journal_total(self, name: str, current: Measure) -> Measure:
        """Remplace un total de flux absent ou moins complet par celui du journal.

        Le flux reste prioritaire à qualité égale ; le journal ne sert que
        lorsque sa mesure est meilleure (tour Codex sans point de départ
        cumulé, flux interrompu avant son total). Les deux ne sont jamais
        additionnés.
        """
        total = (self._journal_totals or {}).get(name)
        if total is None:
            return current
        if current.value is not None and (
                total.value is None
                or _QUALITY_RANK.get(current.quality, 0)
                >= _QUALITY_RANK.get(total.quality, 0)):
            return current
        if total.value is None and current.value is None:
            return Measure(None, current.quality,
                           _reasons(current.reasons, total.reasons),
                           current.granularity, current.source)
        return total

    def _peak_measure(self, calls: list[CallMeasure]) -> Measure:
        """#6044 : le plus gros contexte d'appel du tour, fil principal.

        Le pic se lit sur chaque appel retenu (flux) et sur le relevé du
        journal Codex, sans jamais additionner les deux. Une composante
        inconnue ne fabrique pas un pic : si aucune valeur n'est lisible, la
        mesure reste ``None`` avec ses raisons ; sinon elle est ``partial``
        tant qu'une composante manque (le pic est alors un minorant nommé).
        """
        measures = [call.c_last for call in calls]
        if self._journal_peak is not None:
            measures.append(self._journal_peak)
        if not measures:
            reasons = _reasons((REASON_CONTEXT_UNKNOWN,),
                               (self._journal_reason,)
                               if self._journal_reason is not None else (),
                               self._journal_peak_reasons)
            if self._journal_reason is not None or self._journal_peak_reasons:
                return Measure(None, UNKNOWN, reasons, "call", SOURCE_JOURNAL)
            return Measure(None, UNKNOWN, (REASON_NO_CALL,), "call", "none")
        known = [measure.value for measure in measures
                 if measure.value is not None]
        reasons = _reasons(*(measure.reasons for measure in measures
                             if measure.quality not in (MEASURED, DERIVED)),
                           self._journal_peak_reasons)
        if self._journal_peak is not None and self._journal_reason is not None:
            # Un appel du journal est illisible : le pic connu est un minorant.
            reasons = _reasons(reasons, (self._journal_reason,))
        if not known:
            return Measure(None, UNKNOWN, reasons or (REASON_CONTEXT_UNKNOWN,),
                           _aggregate_granularity(measures),
                           _aggregate_source(measures))
        quality = PARTIAL if (self._journal_peak_partial or reasons or any(
            measure.quality not in (MEASURED, DERIVED)
            for measure in measures)) else MEASURED
        return Measure(max(known), quality, reasons,
                       _aggregate_granularity(measures),
                       _aggregate_source(measures))

    def _series_measures(self) -> dict:
        """#6433 : série de contexte par étape du **fil principal**.

        ``steps`` compte les appels retenus du fil principal (un ``step_end``
        DeepSeek/ACP, un message Claude dédupliqué), ``C_first`` est le
        contexte du premier appel et ``dC_max`` la plus forte croissance
        positive entre deux appels successifs, avec ``dC_max_rank`` = rang
        1-based de l'appel qui la termine. Une baisse (compaction) n'est pas
        une croissance : elle ne concourt pas, et sans croissance positive la
        valeur reste ``null`` avec ``no_growth``. Une mesure d'appel inconnue
        rend la croissance ``partial`` (minorant nommé), jamais devinée.

        Le journal Codex n'entre pas : il ne porte pas la chronologie des
        appels, seulement le pic du tour. Un tour Codex sans appel de flux
        (``codex exec``) laisse ``steps`` inconnu avec ``no_step_stream``, pas
        ``0`` : le journal prouve des appels que le flux n'a pas comptés. Un
        tour interrompu, borné en mémoire ou d'une autre session laisse
        ``dC_max`` minorant, comme ``C_peak``.
        """
        calls = self._calls
        if not calls and self.harness == "codex":
            unknown = Measure(None, UNKNOWN, (REASON_NO_STEP_STREAM,),
                              "call", "none")
            growth = unknown
            if self._interrupted:
                growth = growth.degraded(REASON_TURN_INTERRUPTED)
            if self._session_mismatch:
                growth = growth.degraded(REASON_SESSION_MISMATCH)
            return {
                "steps": None,
                "C_first": unknown.to_dict(),
                "dC_max": growth.to_dict(),
                "dC_max_rank": None,
            }
        c_first = calls[0].c_last if calls else Measure(
            None, UNKNOWN, (REASON_NO_CALL,), "call", "none")
        growth, rank = self._max_growth(calls)
        if self._dropped:
            growth = growth.degraded(REASON_CALL_BOUND_REACHED)
        if self._interrupted:
            growth = growth.degraded(REASON_TURN_INTERRUPTED)
        if self._session_mismatch:
            growth = growth.degraded(REASON_SESSION_MISMATCH)
        return {
            "steps": len(calls),
            "C_first": c_first.to_dict(),
            "dC_max": growth.to_dict(),
            "dC_max_rank": rank,
        }

    def _max_growth(self, calls: list[CallMeasure]) -> tuple[Measure, int | None]:
        """La plus forte croissance positive de ``C_last`` entre appels.

        Le rang rendu est celui de l'appel qui termine la croissance, à partir
        de 1. Une paire dont un contexte est inconnu est sautée et ses raisons
        sont jointes : le maximum connu est alors un minorant (``partial``).
        """
        if len(calls) < 2:
            return (Measure(None, UNKNOWN, (REASON_NO_SUCCESSIVE_CALLS,),
                            "call", "none"), None)
        best = 0
        rank: int | None = None
        winner: tuple[Measure, Measure] | None = None
        missing: list[Measure] = []
        known_pairs = 0
        for index in range(1, len(calls)):
            previous = calls[index - 1].c_last
            current = calls[index].c_last
            if previous.value is None or current.value is None:
                missing.extend(measure for measure in (previous, current)
                               if measure.value is None)
                continue
            known_pairs += 1
            delta = int(current.value) - int(previous.value)
            if delta > best:
                best, rank = delta, index + 1
                winner = (previous, current)
        reasons = _reasons(*(measure.reasons for measure in missing))
        if rank is None:
            if not known_pairs:
                return (Measure(None, UNKNOWN,
                                _reasons((REASON_CONTEXT_UNKNOWN,), reasons),
                                "call",
                                _aggregate_source([call.c_last for call in calls])),
                        None)
            # Contexte stable ou en baisse (compaction) : aucune croissance.
            return (Measure(None, UNKNOWN,
                            _reasons((REASON_NO_GROWTH,), reasons),
                            "call",
                            _aggregate_source([call.c_last for call in calls])),
                    None)
        return (Measure(best, PARTIAL if missing else MEASURED, reasons,
                        "call", _aggregate_source(list(winner))),
                rank)

    def _last_call_measure(self, field: str, unknown_reason: str) -> Measure:
        """C_last/O_last : appel du flux, sinon appel du journal, sinon motif.

        Un appel de flux reste prioritaire (le journal n'est qu'une source de
        remplacement) ; l'appel de journal ne compte pas dans ``R_turn``.
        """
        if self._calls:
            return getattr(self._calls[-1], field)
        if self._journal_call is not None:
            return getattr(self._journal_call, field)
        if self._journal_reason is not None:
            return Measure(None, UNKNOWN,
                           _reasons((unknown_reason,), (self._journal_reason,)),
                           "call", SOURCE_JOURNAL)
        return Measure(None, UNKNOWN, (REASON_NO_CALL,), "call", "none")

    def _subagent_measures(self) -> dict[str, Measure]:
        calls = self._subcalls
        return {
            "C_last": (calls[-1].c_last if calls else
                       Measure(None, UNKNOWN, (REASON_NO_CALL,), "call", "none")),
            "O_last": (calls[-1].o_last if calls else
                       Measure(None, UNKNOWN, (REASON_NO_CALL,), "call", "none")),
            "R_turn": _sum_measures([call.reread for call in calls],
                                    missing_reason=REASON_NO_CALL),
            "O": _sum_measures([call.o_last for call in calls],
                               missing_reason=REASON_NO_CALL),
            "cache_read_tokens": _sum_measures([call.cache_read for call in calls],
                                               missing_reason=REASON_NO_CALL),
            "cache_write_tokens": self._cache_write_measure(calls),
        }

    def _total_measure(self, kind: str, *,
                       missing_reason: str = REASON_NO_TOTAL) -> Measure:
        if not self._totals_seen:
            return Measure(None, UNKNOWN, (missing_reason,), "turn", "none")
        slot = self._total[kind]
        reasons = tuple(slot["reasons"])
        if not slot["known"]:
            return Measure(None, UNKNOWN, reasons or (missing_reason,),
                           "turn", SOURCE_TOTAL)
        quality = PARTIAL if slot["missing"] else MEASURED
        return Measure(slot["value"], quality, reasons, "turn", SOURCE_TOTAL)

    def _cache_write_measure(self,
                             calls: list[CallMeasure] | None = None) -> Measure:
        calls = self._calls if calls is None else calls
        if self.convention.publishes_cache_write:
            if not calls:
                return Measure(None, UNKNOWN, (REASON_NO_CALL,), "call", "none")
            return _sum_measures([call.cache_write for call in calls],
                                 missing_reason=REASON_CACHE_WRITE_UNKNOWN)
        # Un harnais sans champ d'écriture : 0 est structurel (derived), pas
        # une mesure de flux ; un champ inattendu reste non qualifié.
        reasons: tuple[str, ...] = (REASON_NO_CACHE_WRITE,)
        if any(REASON_UNQUALIFIED_CACHE_WRITE in call.cache_write.reasons
               or (call.cache_write.value or 0) != 0 for call in calls):
            reasons = _reasons(reasons, (REASON_UNQUALIFIED_CACHE_WRITE,))
        return Measure(0, DERIVED, reasons, "call",
                       _aggregate_source([call.cache_write for call in calls])
                       if calls else "none")

    def _session_measure(self, r_turn: Measure) -> Measure:
        if self.session is None:
            return Measure(None, UNKNOWN, (REASON_NO_SESSION,), "session", "none")
        if self.session_reread is None:
            return Measure(None, UNKNOWN,
                           _reasons((REASON_SESSION_BASELINE_UNKNOWN,),
                                    self.session_reread_reasons),
                           "session", SOURCE_LEDGER)
        if r_turn.value is None:
            # §2.1 : sans tour mesuré, R_session est null, jamais le seul cumul
            # des tours précédents présenté comme la session courante.
            return Measure(None, UNKNOWN,
                           _reasons((REASON_TURN_NOT_MEASURED,), r_turn.reasons),
                           "session", SOURCE_LEDGER)
        # Une base partielle le reste : la somme est un minorant nommé, jamais
        # un total « measured » parce que le tour courant, lui, est complet.
        quality = MEASURED if (self.session_reread_quality in (MEASURED, DERIVED)
                               and r_turn.quality in (MEASURED, DERIVED)) \
            else PARTIAL
        reasons = _reasons(self.session_reread_reasons, r_turn.reasons)
        return Measure(int(self.session_reread) + int(r_turn.value), quality,
                       reasons, "session", SOURCE_LEDGER)


def normalize_turn(harness: str | None, events, **kwargs) -> dict:
    """Normalise une suite d'événements analysés (commodité pour les tests).

    Chaque élément de ``events`` est un dictionnaire au contrat de
    ``adapters.parse``. Le tour est clôturé en fin d'itération ; ``kwargs``
    sont ceux de :class:`TurnNormalizer`.
    """
    normalizer = TurnNormalizer(harness, **kwargs)
    for event in events:
        normalizer.observe(event)
    return normalizer.finish()
