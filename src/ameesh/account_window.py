# SPDX-License-Identifier: AGPL-3.0-only
"""#3779 — suivre la fenêtre courte du fournisseur, par compte de forfait.

Codex (forfait ChatGPT) n'expose qu'un bucket hebdomadaire dans
`account/rateLimits/read` (`codex`, 10080 min). Le fournisseur applique en plus
un **bucket de rafale / concurrence non documenté, au niveau du compte** :
plusieurs sessions du même compte reçoivent 429 sur la première requête d'un
tour alors que la jauge hebdomadaire est très loin de son plafond, sans
`retry-after` ni en-tête `x-ratelimit` lisible (openai/codex#41702,
holon-run/holon#3369). Les agents réessaient alors chacun de leur côté et
entretiennent la rafale.

Ce module rend cette limite **visible et partagée** :

* `record_rate_limit` journalise un 429 dans `account_rate_events`
  (migration 0491), clé `(harness, account)` — le compte logique, le même nom
  sur tous les hôtes du réservoir ;
* `state` relit les 429 des 15 dernières minutes et calcule un **cooldown de
  compte** : 4 min après le premier refus, doublé à chaque refus supplémentaire
  de la fenêtre, plafonné à 15 min. Tous les agents du compte s'arrêtent, pas
  seulement le fautif ;
* `claim_start` admet **atomiquement** un début de tour : sous le verrou
  consultatif du compte, il relit le cooldown, l'écart depuis le dernier début
  et le plafond de tours actifs, puis **ouvre le tour** (`begin_turn`), pose sa
  place active (`account_turn_slots`, harnais et compte effectifs) et journalise
  le début (`account_turn_starts`) dans la même transaction. Deux agents qui se
  présentent ensemble ne peuvent donc pas dépasser le plafond ni l'écart, même
  avec un écart nul ;
* `reason` reste le pré-contrôle lisible (choix et affichage) ; il refuse un
  nouveau tour quand le cooldown court, quand l'écart minimal depuis le
  dernier début n'est pas écoulé, ou quand le nombre de places actives du
  compte atteint `max_concurrent` (2 pour un compte de forfait Codex ; l'écart
  de 30 s est le levier principal : cinq débuts en 90 s suffisaient à voir des
  429 même avec un seul tour actif). Une place porte le harnais et le compte
  **effectifs** du tour : un agent Claude/DeepSeek qui emprunte Codex compte
  dans le plafond Codex. Le bail vivant est relu au registre central
  (`agent_registry.status = 'running'`, **bail vivant**), donc cross-hôtes ;
* `rows`/`format` nourrissent `ameesh accounts list` : la « jauge de fenêtre
  courte » demandée par le témoin du lot.

#5783 — la garde par défaut ne vise QUE les comptes de forfait : le bucket de
rafale modélisé est celui d'un abonnement ChatGPT, pas d'une clé d'API
facturée au token. Un profil `type: api_key_env` garde la journalisation des
429 et le cooldown partagé, mais part sans plafond ni écart (`max_concurrent`
et `min_start_gap_s` à 0) tant que son profil ne les déclare pas ; une
surcharge explicite reste souveraine, dans les deux sens. Le refus porte une
raison distincte (`account window: …`), écrite telle quelle dans
`status_text`, pour qu'un lecteur ne la confonde pas avec une pause budget.

Aucun secret ne transite : seuls le nom du compte, celui de l'agent, l'hôte et
le texte d'erreur du fournisseur (borné) sont écrits. Un backend de stockage
sans ce domaine (exécuteur médié d'avant le contrat) est ignoré : la garde
retombe sur le comportement d'avant, jamais sur une erreur de tour.
"""
from __future__ import annotations

import dataclasses
import re
import time

from . import storage

#: Harnais dont le fournisseur applique un bucket court non exposé. Un harnais
#: absent n'est jamais ralenti par ce module.
SHORT_WINDOW_HARNESSES = ("codex",)

#: Défauts d'admission par harnais, surchargeables par le profil de compte
#: (`max_concurrent`, `min_start_gap_s`). Codex : 2 tours actifs au plus, et
#: 30 s entre deux débuts de tour — cinq débuts en 90 s suffisaient à produire
#: des 429 même avec un seul tour actif (#41702, relevé #3779). #5783 : ces
#: valeurs ne valent que pour un compte de forfait (`config_dir`, connexion
#: ChatGPT) ; une clé d'API mesurée n'a pas ce bucket et part sans garde.
DEFAULT_MAX_ACTIVE = {"codex": 2}
DEFAULT_MIN_START_GAP_S = {"codex": 30.0}

#: Types de profil portant un forfait (connexion / abonnement). Les autres
#: (`api_key_env`, clé mesurée) n'ont pas le bucket de rafale du forfait.
PLAN_KINDS = ("config_dir",)

#: Fenêtre d'observation des 429 (15 min).
BURST_WINDOW_S = 900.0
#: Cooldown de base après un 429, et plafond de l'escalade.
COOLDOWN_BASE_S = 240.0
COOLDOWN_MAX_S = 900.0
#: Longueur maximale du texte d'erreur conservé (jamais une invite).
DETAIL_MAX = 500

#: Genres acceptés par la table (miroir du CHECK de la migration 0491).
RATE_LIMITED = "rate_limited"


def _log(message: str) -> None:
    from .runner import log_async
    log_async(message)


def _api(db):
    """Le domaine partagé, ou None (base absente, backend médié sans contrat)."""
    if db is None:
        return None
    try:
        return getattr(storage.of(db), "account_windows", None)
    except Exception:  # noqa: BLE001 - lecture facultative, jamais fatale
        return None


def enabled(harness: str | None) -> bool:
    """Ce harnais suit-il la fenêtre courte ?"""
    return (harness or "") in SHORT_WINDOW_HARNESSES


def _defaults_apply(profile) -> bool:
    """Le profil sans surcharge reçoit-il les défauts du harnais ?

    #5783 : seulement un compte de forfait (`config_dir`). Un profil
    `api_key_env` (clé mesurée) part sans garde par défaut. Sans profil
    (harnais d'avant L30, `(default)` synthétique, affichage d'un compte non
    déclaré), on garde le défaut historique : c'est un compte de forfait.
    """
    if profile is None:
        return True
    return getattr(profile, "kind", "config_dir") in PLAN_KINDS


def max_active(harness: str, profile=None) -> int:
    """Le plafond de tours simultanés du compte (0 = pas de garde).

    Le profil de compte (`accounts.Profile`) peut le régler (`max_concurrent`,
    `None` = défaut du harnais ; 0 = garde désactivée). #5783 : sans surcharge,
    le défaut ne vaut que pour un compte de forfait ; une clé d'API mesurée
    n'a aucun plafond par défaut.
    """
    value = getattr(profile, "max_concurrent", None) if profile is not None else None
    if value is not None:
        return int(value)
    if not _defaults_apply(profile):
        return 0
    return int(DEFAULT_MAX_ACTIVE.get(harness or "", 0) or 0)


def min_start_gap(harness: str, profile=None) -> float:
    """L'écart minimal entre deux débuts de tour du compte, en secondes.

    Surchargeable par le profil (`min_start_gap_s` ; 0 = pas d'écart). #5783 :
    sans surcharge, le défaut ne vaut que pour un compte de forfait ; une clé
    d'API mesurée n'a aucun écart par défaut.
    """
    value = getattr(profile, "min_start_gap_s", None) if profile is not None else None
    if value is not None:
        return float(value)
    if not _defaults_apply(profile):
        return 0.0
    return float(DEFAULT_MIN_START_GAP_S.get(harness or "", 0.0) or 0.0)


def guarded(harness: str, profile=None) -> bool:
    """Ce compte a-t-il un plafond ou un écart à tenir ? (#5783)"""
    return max_active(harness, profile) > 0 or min_start_gap(harness, profile) > 0


def _blank(harness: str, account: str, profile=None) -> dict:
    return {
        "harness": harness,
        "account": account,
        "active": [],
        "active_count": 0,
        "max_active": max_active(harness, profile),
        "min_start_gap_s": min_start_gap(harness, profile),
        "last_start_at": None,
        "next_start_at": None,
        "recent_429": 0,
        "last_429_at": None,
        "last_agent": None,
        "last_host": None,
        "last_detail": None,
        "cooldown_s": 0.0,
        "cooldown_until": None,
        "source": "unavailable",
    }


def cooldown_for(count: int) -> float:
    """La durée du cooldown après `count` refus dans la fenêtre (escalade)."""
    if count <= 0:
        return 0.0
    return min(COOLDOWN_MAX_S, COOLDOWN_BASE_S * (2 ** max(0, min(count, 8) - 1)))


def state(db, harness: str, account: str, now: float | None = None,
          exclude_agent: str | None = None, profile=None) -> dict:
    """L'état de fenêtre courte d'un compte logique.

    `exclude_agent` retire l'appelant du compte des tours actifs : un agent qui
    se voit déjà `running` ne se bloque pas lui-même (choix d'avant tour).
    `profile` porte les seuils du compte (`max_concurrent`,
    `min_start_gap_s`) ; absent = défauts du harnais.
    """
    now = time.time() if now is None else float(now)
    out = _blank(harness, account, profile)
    if not enabled(harness):
        out["source"] = "not-tracked"
        return out
    api = _api(db)
    if api is None:
        return out
    try:
        # #5783 : ni plafond ni écart (clé d'API par défaut) — inutile de lire
        # les places et les débuts ; le cooldown des 429, lui, reste lu.
        if out["max_active"] > 0:
            rows = api.active(harness, account) or []
            out["active"] = [
                {"name": row.get("name"), "host": row.get("host"),
                 "status_since_ts": row.get("status_since_ts")}
                for row in rows if row.get("name") != exclude_agent
            ]
            out["active_count"] = len(out["active"])
        recent = api.recent(harness, account, BURST_WINDOW_S) or {}
        out["recent_429"] = int(recent.get("count") or 0)
        out["last_429_at"] = recent.get("last_at_ts")
        out["last_agent"] = recent.get("last_agent")
        out["last_host"] = recent.get("last_host")
        out["last_detail"] = recent.get("last_detail")
        out["cooldown_s"] = cooldown_for(out["recent_429"])
        if out["last_429_at"] is not None and out["cooldown_s"] > 0:
            out["cooldown_until"] = float(out["last_429_at"]) + out["cooldown_s"]
        # #3779 : l'écart entre deux débuts se lit sur le journal des débuts,
        # que le statut `running` ne suffit pas à donner (un tour fini change
        # `status_since`).
        if out["min_start_gap_s"] > 0:
            last_start = api.last_start(harness, account) or {}
            out["last_start_at"] = last_start.get("last_at_ts")
            if out["last_start_at"] is not None:
                out["next_start_at"] = (float(out["last_start_at"])
                                        + out["min_start_gap_s"])
        out["source"] = "journal"
    except Exception as exc:  # noqa: BLE001 - état illisible : pas de garde, jamais d'échec
        _log("[account_window] %s/%s state unreadable (%s)"
             % (harness, account, exc))
    return out


def _moment(ts: float | None) -> str:
    if not ts:
        return "?"
    return time.strftime("%H:%M", time.localtime(float(ts)))


def _delay(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return "%ds" % int(round(seconds))
    minutes = int(round(seconds / 60.0))
    if minutes < 60:
        return "%d min" % minutes
    hours, minutes = divmod(minutes, 60)
    return "%d h %02d" % (hours, minutes) if minutes else "%d h" % hours


def _reason_from_state(st: dict, now: float) -> str:
    """La raison de pause déduite d'un état déjà lu (aucune E/S).

    #5783 : le préfixe `account window:` est distinct de celui d'une pause
    budget (`budget : `) ; `ameesh show` et `status_text` le portent tel quel,
    et un lecteur machine n'a pas à lire le message générique « compte ou
    budget indisponible ». Les sous-chaînes historiques (`short-window
    cooldown`, `next turn in`, `n/m concurrent turns`) restent là : des
    `status_text` déjà écrits les portent, et les reconnaisseurs les lisent.
    """
    account = st.get("account") or "?"
    if st.get("cooldown_until") and float(st["cooldown_until"]) > now:
        return ("account window: short-window cooldown until %s (in %s; %d provider "
                "429 in %s, shared burst bucket, #3779; account %s)" % (
                    _moment(st["cooldown_until"]),
                    _delay(float(st["cooldown_until"]) - now),
                    st["recent_429"], _delay(BURST_WINDOW_S), account))
    if st.get("max_active") and st["active_count"] >= st["max_active"]:
        others = ", ".join(str(row.get("name") or "?") for row in st["active"][:3])
        # L'écart de départ peut courir en même temps que le plafond : on le
        # donne avec lui, comme « 2/2 active, next start in 12 s ».
        suivant = ""
        if st.get("next_start_at") and float(st["next_start_at"]) > now:
            suivant = ", next start in %s" % _delay(
                float(st["next_start_at"]) - now)
        return ("account window: %d/%d concurrent turns%s (provider burst bucket "
                "shared by sessions, #3779; account %s%s)" % (
                    st["active_count"], st["max_active"], suivant, account,
                    "; running: %s" % others if others else ""))
    if st.get("next_start_at") and float(st["next_start_at"]) > now:
        return ("account window: next turn in %s (start gap %.0fs between turns, "
                "#3779; last start %s; account %s)" % (
                    _delay(float(st["next_start_at"]) - now),
                    float(st.get("min_start_gap_s") or 0.0),
                    _moment(st.get("last_start_at")), account))
    return ""


#: #3876 : les trois raisons de `_reason_from_state` (cooldown, écart de
#: début, plafond de tours). Toutes durent au plus `COOLDOWN_MAX_S` : un agent
#: ainsi retenu reste un relecteur, sa prochaine admission lira le courrier.
#: #5783 : le préfixe `account window:` s'ajoute aux formes déjà persistées
#: (`account <nom>: …`), qui restent reconnues tant qu'un `status_text` ancien
#: est en base.
_SHORT_WINDOW = re.compile(
    r"(?:account window\b"
    r"|account [^:]*: (?:short-window cooldown until |next turn in "
    r"|\d+/\d+ concurrent turns ))", re.IGNORECASE)


def is_short_window(text: str) -> bool:
    """La raison de pause est-elle celle de la fenêtre courte (#3779) ?

    Lue par la désignation des relecteurs (#3876) : une pause de quelques
    minutes du compte ne retire pas l'agent des candidats, contrairement à
    une pause de jauge (seuil du compte, overage), qui dure des heures."""
    return bool(_SHORT_WINDOW.match(str(text or "").strip()))


def lift_at(st: dict, now: float) -> float | None:
    """#3218 : l'instant (epoch) où la garde déduite de `st` se lève d'elle-même,
    ou None (aucune garde, ou plafond de tours : il se lève à la fin d'un
    autre tour, que rien ne date d'avance)."""
    for key in ("cooldown_until", "next_start_at"):
        if st.get(key) and float(st[key]) > now:
            return float(st[key])
    return None


def reason_and_lift(db, harness: str, account: str, now: float | None = None,
                    exclude_agent: str | None = None, profile=None
                    ) -> tuple[str, float | None]:
    """`reason`, et l'instant où elle se lève (`lift_at`) : l'exécuteur se
    réveille à cet instant plutôt qu'au sondage suivant (#3218)."""
    now = time.time() if now is None else float(now)
    if not enabled(harness) or not account:
        return "", None
    st = state(db, harness, account, now=now, exclude_agent=exclude_agent,
               profile=profile)
    why = _reason_from_state(st, now)
    return why, (lift_at(st, now) if why else None)


def reason(db, harness: str, account: str, now: float | None = None,
           exclude_agent: str | None = None, profile=None) -> str:
    """La raison de pause de fenêtre courte, ou '' (aucune garde).

    Le cooldown et l'écart de début RETARDENT le prochain tour ; ils ne
    coupent jamais un tour en cours (`reason` n'est lu qu'avant `begin_turn`).
    """
    return reason_and_lift(db, harness, account, now=now,
                           exclude_agent=exclude_agent, profile=profile)[0]


@dataclasses.dataclass(frozen=True)
class Admission:
    """Issue de `claim_start` : le tour peut partir, et a-t-il déjà été ouvert ?

    `ok=False` : refus (cooldown, écart, plafond) ou `begin_turn` refusé.
    `begun=True` : le statut `running` a été posé DANS la transaction
    d'admission (donc la place est visible des autres runners dès le commit).
    `begun=False` avec `ok=True` : aucune garde n'a pu être posée (harnais non
    suivi, base indisponible) — l'appelant ouvre le tour par le chemin normal.
    `retry_at` (#3218) : l'instant où le refus se lève (`lift_at`), s'il est daté.
    """

    ok: bool = True
    reason: str = ""
    begun: bool = False
    begin_failed: bool = False
    retry_at: float | None = None


def claim_start(db, harness: str, account: str | None, host: str, agent: str,
                profile=None, begin=None) -> Admission:
    """Admission ATOMIQUE d'un début de tour, place active comprise.

    Sous le verrou consultatif du compte, relit le cooldown, l'écart depuis le
    dernier début et le nombre de places actives du compte **effectif**, puis
    **ouvre le tour** (`begin(tx)`, le `begin_turn` de l'exécuteur), pose sa
    place (`account_turn_slots`, harnais et compte effectifs) et journalise le
    début dans la même transaction. La place est donc visible des autres
    runners dès le commit : deux agents qui se présentent ensemble ne peuvent
    pas tous deux passer sous le plafond, même avec `min_start_gap_s = 0`.

    `begin` reçoit la transaction et rend vrai si le bail permet d'ouvrir le
    tour. Sans `begin` (outil ou test), le journal des débuts et la place sont
    écrits ; la place ne compte que si le bail du registre est vivant.

    #5783 : un compte sans garde (`max_active == 0` et écart nul, défaut d'une
    clé d'API mesurée) ne pose ni place ni début — le cooldown des 429 est
    quand même relu sous le verrou, puis le tour est ouvert par le chemin
    normal (`begun=False`). Cela évite d'écrire deux lignes par tour pour un
    compte qui peut servir une centaine d'agents.

    Fail-open si le journal est indisponible (base absente, backend médié sans
    contrat) : `Admission()` sans `begun`, l'appelant ouvre le tour par le
    chemin normal et la garde locale de l'agent (#1270) reste. Un tour refusé
    ici n'a pas commencé.
    """
    if not enabled(harness) or not account:
        # #3779 (avis cx2) : un tour sous un harnais non suivi — le retour
        # d'un emprunt Codex sous Claude/DeepSeek — doit remplacer la place de
        # l'agent. Sinon `begin_turn` le remet `running` et `active()` recompte
        # l'ancienne place Codex, saturant faussement le plafond. Pas de
        # journal ni de verrou : ce harnais n'a ni écart ni plafond à tenir.
        if db is not None and not storage.is_remote(db) and agent:
            api = _api(db)
            if api is not None:
                try:
                    api.start(harness, account or "", host or "", agent,
                              slot_only=True)
                except Exception as exc:  # noqa: BLE001 - garde locale seule
                    _log("[%s] short-window slot not replaced (%s)" % (agent, exc))
        return Admission()
    if db is None or storage.is_remote(db) or not hasattr(db, "transaction"):
        return Admission()
    try:
        with db.transaction() as tx:
            tx.query("select pg_advisory_xact_lock(hashtext(%s))",
                     ("ameesh-account:%s:%s" % (harness, account),))
            st = state(tx, harness, account, exclude_agent=agent, profile=profile)
            now = time.time()
            why = _reason_from_state(st, now)
            if why:
                return Admission(False, why, retry_at=lift_at(st, now))
            if not guarded(harness, profile):
                # #5783 : aucune place à tenir ni écart à journaliser ; le
                # cooldown vient d'être relu, l'appelant ouvre le tour.
                return Admission()
            begun = False
            if begin is not None:
                if not begin(tx):
                    return Admission(False,
                                     "lease lost or agent stopped before the turn",
                                     begin_failed=True)
                begun = True
            api = _api(tx)
            if api is not None:
                api.start(harness, account, host or "", agent or "")
            return Admission(True, begun=begun)
    except Exception as exc:  # noqa: BLE001 - journal en panne : garde locale seule
        _log("[%s] short-window admission unreadable (%s)" % (agent, exc))
    return Admission()


def record_rate_limit(db, harness: str, account: str | None, host: str,
                      agent: str, detail: str | None = None) -> None:
    """Journalise un 429 du fournisseur pour le compte logique.

    Best-effort : un journal indisponible ne change pas l'issue du tour ; le
    cooldown local de l'agent (#1270) reste la première garde.
    """
    if not enabled(harness) or not account:
        return
    api = _api(db)
    if api is None:
        return
    texte = " ".join(str(detail or "").split())[:DETAIL_MAX] or None
    try:
        api.record(harness, account, host or "", agent or "", RATE_LIMITED, texte)
    except Exception as exc:  # noqa: BLE001 - le journal ne casse jamais un tour
        _log("[%s] short-window 429 not recorded (%s)" % (agent, exc))


def record_server_refusal(db, harness: str, account: str | None, host: str,
                          agent: str, detail: str | None = None) -> None:
    """Journalise un refus fournisseur d'une clé serveur sans compte d'agent.

    #9659 : le palier DeepSeek d'un tour sandbox ne porte pas de compte de
    forfait, mais son quota est partagé par tous les tours du relais. Même
    journal et même escalade que `record_rate_limit`, sans la garde
    `enabled(harness)` : le cooldown est relu par l'admission du palier.
    Best-effort, comme le journal des comptes.
    """
    api = _api(db)
    if api is None:
        return
    texte = " ".join(str(detail or "").split())[:DETAIL_MAX] or None
    try:
        api.record(harness, account or "", host or "", agent or "", RATE_LIMITED, texte)
    except Exception as exc:  # noqa: BLE001 - le journal ne casse jamais un tour
        _log("[%s] server %s refusal not recorded (%s)" % (agent, harness, exc))


def server_cooldown_until(db, harness: str, account: str | None,
                          now: float | None = None) -> float:
    """Fin du cooldown partagé d'une clé serveur, 0 si aucun (#9659).

    Lecture best-effort : un journal indisponible rend 0 (le palier reste
    disponible) ; l'appelant garde ses autres gardes (clé, santé, modèle).
    """
    api = _api(db)
    if api is None:
        return 0.0
    now = time.time() if now is None else float(now)
    try:
        recent = api.recent(harness, account or "", BURST_WINDOW_S) or {}
        count = int(recent.get("count") or 0)
        last = recent.get("last_at_ts")
        if count <= 0 or last is None:
            return 0.0
        until = float(last) + cooldown_for(count)
        return until if until > now else 0.0
    except Exception as exc:  # noqa: BLE001 - lecture facultative, jamais fatale
        _log("[%s] server %s cooldown unreadable (%s)" % (account, harness, exc))
        return 0.0


def record_start(db, harness: str, account: str | None, host: str,
                 agent: str) -> None:
    """Journalise le début d'un tour du compte logique (#3779).

    Best-effort : le début reste valable même si le journal est indisponible ;
    l'écart entre deux débuts est alors seulement celui du `status_since`.
    """
    if not enabled(harness) or not account:
        return
    api = _api(db)
    if api is None:
        return
    try:
        api.start(harness, account, host or "", agent or "")
    except Exception as exc:  # noqa: BLE001 - le journal ne casse jamais un tour
        _log("[%s] short-window turn start not recorded (%s)" % (agent, exc))


def rows(db, accounts_rows: list[dict], now: float | None = None,
         profiles=None) -> list[dict]:
    """Une ligne de fenêtre courte par compte codex, pour `accounts list`.

    `profiles` : `{harness: [accounts.Profile]}` (la configuration de l'hôte),
    pour lire les seuils surchargés (`max_concurrent`, `min_start_gap_s`) et le
    type du profil (#5783 : une clé d'API mesurée affiche « no cap » et garde
    la seule jauge des 429/cooldown).
    """
    now = time.time() if now is None else float(now)
    lookup: dict[tuple[str, str], object] = {}
    for harness, items in (profiles or {}).items():
        for profile in items:
            lookup[(harness, profile.name)] = profile
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for row in accounts_rows or ():
        harness = str(row.get("harness") or "")
        account = str(row.get("account") or "")
        if not enabled(harness) or (harness, account) in seen:
            continue
        seen.add((harness, account))
        st = state(db, harness, account, now=now,
                   profile=lookup.get((harness, account)))
        out.append({
            "key": "%s-short-window" % harness,
            "harness": harness,
            "account": account,
            "active": st["active_count"],
            "max_active": st["max_active"],
            "min_start_gap_s": st["min_start_gap_s"],
            "last_start_at": st["last_start_at"],
            "next_start_at": st["next_start_at"],
            "recent_429": st["recent_429"],
            "last_429_at": st["last_429_at"],
            "last_agent": st["last_agent"],
            "last_host": st["last_host"],
            "cooldown_until": st["cooldown_until"],
            "cooldown_s": st["cooldown_s"],
            "source": st["source"],
        })
    return out


def format_rows(rows: list[dict], now: float | None = None) -> list[str]:
    """Les lignes lisibles de la jauge courte (sans préfixe d'en-tête)."""
    now = time.time() if now is None else float(now)
    lines: list[str] = []
    for row in rows or ():
        plafond = int(row.get("max_active") or 0)
        bits = (["%d/%d turn active" % (int(row.get("active") or 0), plafond)]
                if plafond else ["no cap"])
        gap = float(row.get("min_start_gap_s") or 0.0)
        if gap > 0:
            bits.append("start gap %.0fs" % gap)
        next_start = row.get("next_start_at")
        if next_start and float(next_start) > now:
            bits.append("next start in %s" % _delay(float(next_start) - now))
        bits.append("%d 429 in %s" % (int(row.get("recent_429") or 0),
                                      _delay(BURST_WINDOW_S)))
        until = row.get("cooldown_until")
        if until and float(until) > now:
            bits.append("cooldown %s until %s" % (
                _delay(float(until) - now), _moment(float(until))))
        elif until:
            bits.append("cooldown expired at %s" % _moment(float(until)))
        last = row.get("last_429_at")
        if last:
            bits.append("last %s%s" % (
                _moment(float(last)),
                " by %s" % row["last_agent"] if row.get("last_agent") else ""))
        lines.append("  %-9s %-14s %-18s %s" % (
            row.get("harness"), row.get("account"),
            row.get("key") or "%s-short-window" % row.get("harness"),
            "; ".join(bits)))
    return lines


def doctor_lines(cfg, db) -> list[str]:
    """#5783 : `ameesh doctor` — un compte codex plafonné servi par plus
    d'agents que `max_concurrent`.

    Le garde-fou de #3779 est passé inaperçu au déploiement de la 1.26 : un
    compte de forfait qui sert huit agents est plafonné à deux tours actifs.
    Le doctor le dit (avertissement, jamais un KO : c'est un réglage, pas une
    panne). Les agents sont comptés sur le compte que leur session a choisi
    (`agent_registry.session_account`) ; une clé d'API sans surcharge a
    `max_active == 0` et n'est donc jamais signalée.
    """
    if db is None:
        return []
    try:
        from . import accounts as accounts_mod
        declared = accounts_mod.parse(getattr(cfg, "accounts", None) or {})
    except Exception:  # noqa: BLE001 - une lecture ne casse pas le doctor
        return []
    items = declared.get("codex") or []
    if not items:
        return []
    try:
        rows = db.query(
            "SELECT session_account, count(*) AS n FROM agent_registry"
            " WHERE harness = 'codex' AND status NOT IN ('stopped', 'dead')"
            " GROUP BY session_account") or []
    except Exception:  # noqa: BLE001 - un doctor sans base le dit ailleurs
        return []
    counts = {str(row.get("session_account") or ""): int(row.get("n") or 0)
              for row in rows}
    # Un seul compte codex déclaré : les agents sans compte de session (session
    # oubliée, nouvel agent) le prendront à leur prochain tour ; on les compte
    # avec lui. Plusieurs comptes : chacun ne répond que de ses sessions.
    seul = len(items) == 1
    lines: list[str] = []
    for profile in items:
        cap = max_active("codex", profile)
        if cap <= 0:
            continue
        served = counts.get(profile.name, 0) + (counts.get("", 0) if seul else 0)
        if served <= cap:
            continue
        gap = min_start_gap("codex", profile)
        lines.append(
            "warning — codex/%s is used by %d agents but max_concurrent=%d%s "
            "(#3779): turns wait for a free slot; raise the profile limits or "
            "split the account" % (
                profile.name, served, cap,
                ", min_start_gap_s=%.0fs" % gap if gap else ""))
    return lines
