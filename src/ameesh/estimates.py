# SPDX-License-Identifier: AGPL-3.0-only
"""Durée estimée de chaque lot, durée réelle mesurée, écarts (lot L157).

  ameesh work add --title … --estimate 2h [--estimate-source S]
  ameesh work plan <id> --estimate 90m [--estimate-source S]
  ameesh work plan <id> --estimate-clear --source S
  ameesh mail send <agent> "…" --new-lot "titre" --estimate 2h
  ameesh work estimates [--app P] [--json]

Demande du propriétaire (2026-10-11) : « ameesh orchestre des harnais et doit
prévoir la roadmap complète des projets ; il doit toujours estimer le temps
que prennent les tâches, dès la conception des lots ; ensuite l'auditeur
audite le processus d'estimation (qui dépend de l'organisation) et l'ajuste ».

* **Estimation** : une durée en minutes (`90`, `90m`, `2h`, `1h30`, `1,5h`,
  `2d` = 48 h écoulées), sa source et son auteur. Elle est **obligatoire pour
  un lot créé par un agent** (un nom du registre) : sans elle, la création
  est refusée ; pour un humain, c'est un avertissement. Chaque estimation
  posée laisse une ligne d'historique (`work_item_estimates`) ; celle de la
  création est aussi dans la ligne de journal « création ».
* **Effacement** (#9899, `work plan <id> --estimate-clear --source S`) : retire
  l'estimation EN VIGUEUR quand `estimate_source` vaut exactement `S` et que
  l'auteur n'est ni un humain (`human:*`, auteur vide) ni le module. La ligne
  d'historique `kind = 'clear'` garde l'ancienne durée, source, auteur et
  instant ; le lot redevient sans estimation en vigueur. Une ligne
  d'effacement n'est ni une révision humaine ni une estimation au début.
* **Réel** : début = premier passage en build (ou qa), ou premier tour de
  l'agent assigné sur le lot (noté par l'exécuteur), le premier des deux ;
  fin = jalon `merged`. La durée est du temps ÉCOULÉ (horloge murale), comme
  l'estimation.
* **Écarts** (`work estimates`) : sur les lots livrés, le ratio réel/estimé
  (médiane, p80) par type de lot et par auteur d'estimation. L'estimation
  comparée est celle EN VIGUEUR AU DÉBUT du travail ; une estimation posée
  après le début est comptée à part (`tardive`). C'est la matière de
  l'auditeur (docs/AUDITEUR.md), qui ajuste le processus d'estimation.

* **Référence** (L157b, `work estimates --publish`) : l'auditeur publie à
  son passage quotidien une table (médiane et p80 de la durée réelle par
  type, taille, hôte et harnais ; biais de chaque estimateur) ; `work add`
  et `work show` la LISENT pour proposer l'estimation de référence, sans
  calcul ; `estimate_bias` se lit aussi dans cette table. #10186 : la
  minuterie `ameesh-estimates` du rôle auditeur porte la passe à cadence
  (`role run`, bail vivant), au lieu d'attendre un tour d'agent.
* **Profil d'exécutant** (#9770) : le couple modèle + effort de raisonnement
  d'un agent (un profil par personne pour un humain), lu sur le tour
  (`turn_costs.effort`) ou sur l'assignation. Un relecteur garde un profil
  distinct : sa latence et son taux de blocage ne sont pas ceux de l'auteur.
  Voir :func:`profile_key`.

Le JSON de `work estimates` suit le schéma `ameesh-estimates/1` ; la table
publiée, `ameesh-estimate-reference/2` depuis #9774 (la v1 et, sous `engine`,
les tables du moteur par type et par exécutant), la v1 restant lisible.
"""
from __future__ import annotations

import copy
import json
import math
import re
import time
from collections.abc import Mapping

from . import storage
from . import work as work_mod

SCHEMA = "ameesh-estimates/1"
#: lots livrés lus au plus pour les écarts (les plus récents)
HISTORY_LIMIT = 1000
#: au-delà, une estimation est sans doute une faute de frappe (60 jours)
MAX_MINUTES = 60 * 24 * 60
#: ratio réel/estimé au-delà duquel un lot en cours est signalé dépassé
OVERRUN = 1.0

#: #9770 : rôles du canon qui font d'un agent un relecteur (mêmes alias que
#: `review_designation.REVIEWER_ROLES`, sans charger la porte de fusion).
_REVIEWER_ROLES = frozenset(("relecture", "review", "reviewer"))
#: #9770 : suffixe du profil d'un relecteur. Le couple modèle/effort reste
#: lisible ; le rôle sépare sa latence et son taux de blocage de ceux de
#: l'auteur, qui partagent pourtant le même modèle.
REVIEWER_PROFILE_SUFFIX = "#relecture"

_UNITS = {"m": 1, "min": 1, "mn": 1, "h": 60, "d": 1440, "j": 1440}
_RE_SIMPLE = re.compile(r"^(\d+(?:[.,]\d+)?)\s*(m|min|mn|h|d|j)?$")
_RE_HM = re.compile(r"^(\d+)\s*h\s*(\d{1,2})\s*(?:m|min|mn)?$")


class EstimateError(work_mod.WorkError):
    """Estimation refusée (illisible, nulle, manquante pour un agent)."""


def parse(text) -> int:
    """Une durée estimée en minutes (entier > 0) : `90` (minutes), `90m`,
    `2h`, `1h30`, `1,5h`, `2d`/`2j` (jours de 24 h écoulées)."""
    if isinstance(text, bool):
        raise EstimateError("unreadable estimate: %r" % (text,))
    if isinstance(text, (int, float)):
        raw = str(text)
    else:
        raw = str(text or "").strip().lower().replace(" ", "")
    match = _RE_HM.match(raw)
    if match:
        minutes = int(match.group(1)) * 60 + int(match.group(2))
    else:
        match = _RE_SIMPLE.match(raw)
        if not match:
            raise EstimateError("unreadable estimate: %r (90m, 2h, 1h30, 1.5h, 2d — or "
                                "minutes)" % (text,))
        minutes = float(match.group(1).replace(",", ".")) * _UNITS[match.group(2) or "m"]
        minutes = int(round(minutes))
    if minutes <= 0:
        raise EstimateError("zero estimate: %r (give a positive duration)" % (text,))
    if minutes > MAX_MINUTES:
        raise EstimateError("estimate of %s: over 60 days, split the lot"
                            % work_mod.span(minutes * 60))
    return minutes


def label(minutes) -> str:
    """« 45 min », « 2 h », « 1 h 30 », « 2 j 4 h »."""
    return work_mod.span(float(minutes or 0) * 60)


def compact(minutes) -> str:
    """Forme courte pour une colonne : « 45m », « 2h », « 1h30 », « 3j »."""
    minutes = int(round(float(minutes or 0)))
    if minutes < 60:
        return "%dm" % minutes
    if minutes < 1440:
        hours, rest = divmod(minutes, 60)
        return "%dh%02d" % (hours, rest) if rest else "%dh" % hours
    days, rest = divmod(minutes, 1440)
    return "%dd%dh" % (days, rest // 60) if rest >= 60 else "%dd" % days


def history_label(row: dict) -> str:
    """#9899 : une ligne de l'historique des estimations, pour l'affichage.
    Une estimation : « 2 h (dev1) » ; un effacement : « cleared 4 h (source:
    client-backlog-default, by client-agent; by dev5) »."""
    if (row.get("kind") or "human") == "clear":
        return "cleared %s (source: %s, by %s; by %s)" % (
            label(row.get("previous_minutes")),
            row.get("previous_source") or "?",
            row.get("previous_by") or "?",
            row.get("estimated_by") or "?")
    return "%s (%s)" % (label(row.get("minutes")), row.get("estimated_by") or "?")


def ratio_text(ratio) -> str:
    """« ×1,33 »."""
    return "×%s" % ("%.2f" % ratio).rstrip("0").rstrip(".")


# --------------------------------------------------------------------------
# profil de l'exécutant (#9770)
# --------------------------------------------------------------------------

def _profile_field(source, *names):
    """Le premier champ présent et non vide de `source` (mapping ou objet)."""
    if source is None:
        return None
    for name in names:
        if isinstance(source, Mapping):
            value = source.get(name)
        else:
            try:
                value = getattr(source, name)
            except AttributeError:
                continue
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _profile_text(value) -> str:
    """Un réglage de profil, ou `?` : jamais une valeur inventée."""
    if not isinstance(value, str):
        return "?"
    text = value.strip()
    return text or "?"


def _reviewer_roles(value) -> list[str]:
    """Les rôles portés par une colonne `roles` (tableau ou texte)."""
    if isinstance(value, str):
        return [part.strip().lower()
                for part in re.split(r"[,\s]+", value.strip().strip("{}"))
                if part.strip()]
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(part).strip().lower() for part in value if part is not None]
    return []


def _is_reviewer(source) -> bool:
    """Le rôle relecteur, déclaré ou passé par l'appelant (#9770)."""
    value = _profile_field(source, "reviewer")
    if isinstance(value, bool):
        if value:
            return True
    elif value is not None and str(value).strip():
        return True
    role = _profile_field(source, "role")
    if isinstance(role, str) and role.strip().lower() in _REVIEWER_ROLES:
        return True
    roles = _reviewer_roles(_profile_field(source, "roles"))
    return any(role in _REVIEWER_ROLES for role in roles)


def profile_key(source) -> str:
    """La clé du profil d'un exécutant (#9770).

    `source` est une ligne de tour (`turn_costs` : `agent`, `model`, `effort`)
    ou une ligne assignée (registre, `work_items` : `assignee`, `model`,
    `effort`, `roles`) — un mapping ou un objet qui en porte les champs. La
    clé rendue est :

    * `human:<id>` pour un humain (`assignee`/`agent` en `human:…`, ou champ
      `human`) : un profil par personne, jamais un couple modèle/effort ;
    * `modèle/effort` pour un agent (`deepseek-flash/max`, `opus-5.5/medium`) ;
    * `modèle/effort#relecture` pour un relecteur : même modèle et même effort,
      mais un profil distinct, car sa latence et son taux de blocage ne se
      confondent pas avec ceux de l'auteur.

    Un effort absent rend `modèle/?` : un tour historique n'est **jamais**
    reconstitué depuis `agent_registry.effort`, qui est la valeur courante et
    ne prouve pas ce que le tour a reçu. Un modèle absent rend `?/effort`, et
    les deux absents `?/?` : le trou reste visible, jamais une supposition.
    """
    if isinstance(source, str):
        text = source.strip()
        if text.lower().startswith("human:"):
            return _human_key(text)
        return "?/?"

    human = _profile_field(source, "human", "human_id")
    if isinstance(human, bool):
        # Un drapeau `human=True` ne porte pas d'identité : elle vient du
        # champ voisin, sinon le profil reste `human:?` (jamais `human:True`).
        human = ((_profile_field(source, "human_id")
                  or _profile_field(source, "assignee", "agent") or "?")
                 if human else None)
    if human is not None:
        return _human_key(str(human).strip())

    identity = _profile_field(source, "assignee", "agent", "name", "agent_name")
    if isinstance(identity, str) and identity.strip().lower().startswith("human:"):
        return _human_key(identity.strip())

    model = _profile_text(_profile_field(source, "model", "model_effective",
                                         "model_requested"))
    effort = _profile_text(_profile_field(source, "effort", "effort_effective",
                                          "effort_requested"))
    key = "%s/%s" % (model, effort)
    if _is_reviewer(source):
        key += REVIEWER_PROFILE_SUFFIX
    return key


def _human_key(value: str) -> str:
    """`human:<id>` : la forme normalisée, ou `human:?` si l'identité manque."""
    text = value.strip()
    if text.lower().startswith("human:"):
        text = text[6:].strip()
    return "human:%s" % (text or "?")


# --------------------------------------------------------------------------
# qui doit estimer
# --------------------------------------------------------------------------

def is_agent(db, actor: str | None) -> bool:
    """Un agent, pour la règle d'estimation : un nom du registre des agents
    (ni `human:…`, ni « inconnu », ni un nom absent du registre)."""
    from . import registry

    name = (actor or "").strip()
    if not name or ":" in name or name == work_mod.UNKNOWN_ACTOR:
        return False
    try:
        return registry.get(db, name) is not None
    except Exception:  # noqa: BLE001 - registre illisible : la règle n'empêche rien
        return False


REQUIRED = ("estimate required: a lot created by an agent (%s) carries its estimated duration "
            "from creation — %s (90m, 2h, 1h30, 1.5h, 2d)")
MISSING = ("lot without an estimated duration: set one (ameesh work plan %s --estimate 2h) — "
           "every lot carries an estimated duration from creation")


def check(db, actor: str | None, minutes, *, option: str = "--estimate 2h") -> bool:
    """La règle (L157) : sans estimation, un AGENT est refusé
    (EstimateError) ; pour un humain, rend True (avertir : `missing(id)`).
    False si une estimation est donnée. `option` : ce qu'il faut ajouter à
    la commande refusée."""
    if minutes:
        return False
    if is_agent(db, actor):
        raise EstimateError(REQUIRED % (actor, "add %s" % option))
    return True


def missing(item_id) -> str:
    """L'avertissement d'un lot créé sans estimation par un humain."""
    return MISSING % item_id


# --------------------------------------------------------------------------
# écrire
# --------------------------------------------------------------------------

def normalize_source(source) -> str | None:
    """La source d'une estimation, normalisée comme à l'écriture : espaces
    réduits, vide → None. C'est le jeton exact que compare l'effacement
    (#9899)."""
    return " ".join(str(source or "").split()) or None


def set_estimate(db, item_id: int, estimate, *, source: str | None = None,
                 actor: str = "") -> dict:
    """Pose (ou révise) la durée estimée d'un lot non terminé. Rend le lot.
    L'historique (`work_item_estimates`) garde chaque estimation : qui,
    quand, combien, d'où ; l'écart se mesure avec celle du début."""
    minutes = parse(estimate)
    item = work_mod.get(db, item_id)
    if item is None:
        raise EstimateError("lot %s not found" % item_id)
    if item["state"] in work_mod.MERGED_STATES or item["state"] == "closed":
        raise EstimateError("lot %s already %s: its estimate is frozen (the gap is measured "
                            "against the estimate at start)" % (item_id, item["state"]))
    source = normalize_source(source)
    row = storage.of(db).work.set_estimate(item_id, minutes, source=source, actor=actor)
    if row is None:
        raise EstimateError("lot %s finished in the meantime: estimate not set" % item_id)
    return row


def clear_estimate(db, item_id: int, *, source: str | None,
                   actor: str = "") -> dict:
    """#9899 : efface l'estimation EN VIGUEUR d'un lot quand sa source est
    exactement `source` et que son auteur n'est pas un humain.

    La source est le jeton du client : normalisée comme `estimate_source`
    (espaces réduits), elle doit être non vide et égale à la source en
    vigueur. Un auteur vide (le défaut de `work plan` sans `--actor`) ou
    `human:*` est une estimation humaine, jamais effacée ; l'estimation du
    module (`source`/`by` = `module`) ne l'est pas non plus. L'auteur de
    l'appel n'a pas à être l'auteur de l'estimation : un client peut avoir
    changé de nom d'agent, la source exacte est la garde.

    Rend `{item, clear, estimates}` ; lève `EstimateError` SANS RIEN ÉCRIRE
    sur un lot terminé, sans estimation en vigueur, d'une autre source, d'un
    auteur humain, d'une estimation du module, ou sans `source`."""
    normalized = normalize_source(source)
    if not normalized:
        raise EstimateError(
            "clear estimate: --source <source> is required (the exact source of the "
            "estimate in force; nothing was written)")
    result = storage.of(db).work.clear_estimate(
        int(item_id), source=normalized, actor=actor)
    status = result["status"]
    if status == "cleared":
        return {"item": result["item"], "clear": result["clear"],
                "estimates": result["estimates"]}
    if status == "missing":
        raise EstimateError("lot %s not found" % item_id)
    if status == "finished":
        raise EstimateError("lot %s already %s: its estimate is frozen (the gap is measured "
                            "against the estimate at start)" % (item_id, result["state"]))
    if status == "none":
        raise EstimateError("lot %s has no estimate in force: nothing to clear" % item_id)
    if status == "human":
        by = result.get("by") or ""
        if by:
            raise EstimateError("lot %s: the estimate in force is human (by %s): a human "
                                "estimate is never cleared" % (item_id, by))
        raise EstimateError("lot %s: the estimate in force has no author (work plan without "
                            "--actor stores ''): a human estimate is never cleared" % item_id)
    if status == "module":
        raise EstimateError("lot %s: the estimate in force is the module's (source 'module'): "
                            "it is never cleared" % item_id)
    if status == "source":
        current = result.get("source") or "none"
        raise EstimateError("lot %s: source %r does not match the estimate in force (%s): "
                            "nothing was written" % (item_id, normalized, current))
    raise AssertionError("unknown clear status %r" % (status,))


#: #3162 : le début de la ligne de journal du début mesuré (`mark_started`) ;
#: le SLO `intake_started` la lit comme un fait de début.
START_NOTE = "start measured: "


def mark_started(db, agent: str, lots) -> list[int]:
    """L'exécuteur : un tour de `agent` commence sur ces lots. Ceux qui lui
    sont assignés, ouverts et sans début mesuré, reçoivent leur début."""
    ids = sorted({int(str(lot).strip()) for lot in lots or ()
                  if str(lot or "").strip().isdigit()})
    if not ids:
        return []
    return storage.of(db).work.mark_started(
        agent, ids, START_NOTE + "first turn of %s on the lot" % agent)


# --------------------------------------------------------------------------
# lire : un lot
# --------------------------------------------------------------------------

def _f(value):
    return None if value is None else float(value)


def estimate_metric(row) -> str:
    """#10087 : la grandeur d'une estimation en vigueur : `effort` pour le
    module (#9775, l'effort agent mesuré), `duration` pour les autres (du
    début mesuré à la livraison). Une ligne du module sans grandeur lue est
    un effort, comme dans `module_of`."""
    metric = row.get("estimate_metric")
    if not metric and (row.get("estimate_source") or "") == "module":
        metric = "effort"
    return metric or "duration"


def measured(row, duration):
    """#10087 : le réel de même nature que l'estimation : l'effort mesuré
    (`effort_minutes`) pour une estimation d'effort, None tant qu'il n'est
    pas mesuré ; sinon `duration`. Comparer un effort à une durée gonflait
    le biais du module (×19) et faisait des dépassements fictifs."""
    if estimate_metric(row) == "effort":
        return _f(row.get("effort_minutes"))
    return duration


def attach_effort(db, rows: list[dict]) -> list[dict]:
    """#10087 : pose `effort_minutes` (`work_item_measures.agent_minutes`,
    comme le corpus du moteur) sur les lignes `estimate_history` estimées en
    effort ; une lecture, aucune sans telle ligne. L'effort d'un humain est
    un trou (#9777)."""
    ids = [int(row["id"]) for row in rows if estimate_metric(row) == "effort"]
    if not ids:
        return rows
    found = {int(m["work_item_id"]): m for m in storage.of(db).work.measures(ids)}
    for row in rows:
        measure = found.get(int(row["id"]))
        if measure is not None and not str(row.get("assignee") or "").startswith(
                work_mod.HUMAN_PREFIX):
            row["effort_minutes"] = measure.get("agent_minutes")
    return rows


def module_delay(lot: dict) -> tuple | None:
    """#10185 : `(p50, p80)` minutes du délai de l'estimation du module en
    vigueur, ou None. Le délai (demande → livraison) est distinct de l'effort
    (`estimate_minutes`) : il date un lot, l'effort dit sa charge. Une
    estimation humaine, ou une ligne du module sans délai disponible (avant
    0661, ligne écrite par la version précédente, ou délai que le corpus ne
    donne pas), n'en donne pas : l'appelant laisse le lot non daté, jamais un
    effort présenté comme un délai."""
    if (lot.get("estimate_source") or "") != "module":
        return None
    p50 = _f(lot.get("module_delay_minutes"))
    if p50 is None:
        return None
    p80 = _f(lot.get("module_delay_p80_minutes"))
    return p50, (max(p50, p80) if p80 is not None else p50)


def attach_module_delay(db, rows: list[dict]) -> list[dict]:
    """#10185 : pose `module_delay_minutes` / `module_delay_p80_minutes` sur
    les lignes dont l'estimation en vigueur vient du module ; une lecture,
    aucune sans telle ligne. Le délai est celui que `module_estimates`
    résout : la dernière ligne du module, celle qui fait l'estimation en
    vigueur. Un délai absent n'est jamais repris d'une ligne antérieure
    (après une réassignation, c'était celui de l'ancien assigné). Les dates
    (`lot_schedule`, `versions`) lisent ensuite :func:`module_delay`. Une
    ligne déjà attachée (même à None) n'est pas relue : plusieurs vues
    peuvent partager les mêmes lignes."""
    ids = [int(row["id"]) for row in rows
           if (row.get("estimate_source") or "") == "module"
           and "module_delay_minutes" not in row]
    if not ids:
        return rows
    found = {int(m["work_item_id"]): m for m in
             storage.of(db).work.module_estimates(ids)}
    for row in rows:
        if (row.get("estimate_source") or "") != "module" \
                or "module_delay_minutes" in row:
            continue
        module = found.get(int(row["id"])) or {}
        row["module_delay_minutes"] = module.get("delay_minutes")
        row["module_delay_p80_minutes"] = module.get("delay_p80_minutes")
    return rows


def module_of(estimates) -> dict | None:
    """#9775 : la dernière estimation du module dans l'historique du lot
    (`kind = 'module'`), ou None. Rend `{minutes, p80_minutes, metric,
    delay_minutes, delay_p80_minutes, by, at_ts, level, key, samples}` — le
    p50 et le p80 de l'effort, la grandeur estimée, et #10185 le délai
    (demande → livraison), distinct de l'effort ; #10181 le groupe du repli
    retenu, nul sur une ligne d'avant.

    Le délai vient de la dernière ligne du module, celle qui fait l'estimation
    en vigueur : une ligne écrite sans délai (version précédente, ou corpus
    muet) laisse le lot non daté plutôt que de reprendre le délai d'un ancien
    assigné — après une réassignation, c'était le sien. L'effort de la ligne
    ne devient jamais une date."""
    rows = [row for row in (estimates or ())
            if (row.get("kind") or "human") == "module"]
    if not rows:
        return None
    row = rows[-1]
    minutes = int(row["minutes"])
    p80 = int(row.get("p80_minutes") or minutes)
    delay = row.get("delay_minutes")
    delay_p80 = row.get("delay_p80_minutes")
    return {"minutes": minutes, "p80_minutes": max(minutes, p80),
            "metric": row.get("metric") or "effort",
            "delay_minutes": int(delay) if delay is not None else None,
            "delay_p80_minutes": (int(delay_p80)
                                  if delay_p80 is not None else None),
            "by": row.get("estimated_by") or "module",
            "at_ts": _f(row.get("at_ts")),
            "level": row.get("level"), "key": row.get("group_key"),
            "samples": row.get("samples")}


def divergence(v: dict, module: dict | None) -> dict | None:
    """#9775 (spec #7034 §11) : l'écart à afficher en regard quand
    l'estimation humaine sort de l'intervalle p50–p80 du module, ou qu'elle
    est inférieure de plus de 50 % à son p50. None quand il n'y a rien à
    montrer (pas de module, estimation en vigueur venue du module, ou
    estimation humaine dans l'intervalle).

    #10185 : une estimation humaine est une durée de travail (pour les
    dates) ; elle se compare au DÉLAI du module quand celui-ci existe, jamais
    à son effort. Une ligne du module d'avant 0661, sans délai, garde la
    comparaison à son effort (métrique `effort`)."""
    if not module or not v.get("minutes"):
        return None
    if (v.get("source") or "") == "module":
        return None
    human = int(v["minutes"])
    if module.get("delay_minutes") is not None:
        metric = "delay"
        p50 = int(module["delay_minutes"])
        p80 = int(module.get("delay_p80_minutes") or p50)
        p80 = max(p50, p80)
    else:
        metric = module.get("metric") or "effort"
        p50, p80 = int(module["minutes"]), int(module["p80_minutes"])
    if human < 0.5 * p50:
        reason = "below 50% of p50"
    elif human < p50:
        reason = "below p50"
    elif human > p80:
        reason = "above p80"
    else:
        return None
    return {"human_minutes": human, "p50_minutes": p50, "p80_minutes": p80,
            "metric": metric, "reason": reason}


def view(item: dict, *, merged_ts=None, now: float | None = None,
         estimates=None) -> dict:
    """L'estimation et le réel d'un lot, pour `work show`, `progress`, la
    frise, `projects` et les issues :

    `{minutes, metric, source, by, at_ts, started_ts, finished_ts,
    actual_minutes, elapsed_minutes, effort_minutes, ratio, gap_minutes,
    overrun, label}` — `actual_minutes`
    une fois livré (fusion − début), `elapsed_minutes` en cours ; `ratio` =
    réel (ou écoulé) / estimé ; `overrun` : en cours et au-delà de
    l'estimation. Les valeurs inconnues sont None.

    #9775 : avec `estimates` (l'historique `work.estimates`), la vue porte
    `module` (dernière estimation du module) et `divergence` (l'écart à
    afficher en regard, ou None).

    #10087 : `metric` = `effort` (estimation du module) : `ratio` et
    `gap_minutes` comparent à l'effort mesuré (`effort_minutes` du lot,
    sinon None) et `overrun` reste faux.

    #10185 : quand l'estimation en vigueur vient du module, `delay_minutes`
    et `delay_p80_minutes` portent son délai (demande → livraison), distinct
    de l'effort `minutes` ; nuls sinon. Les dates lisent le délai, la charge
    lit l'effort (décision owner #250096)."""
    now = time.time() if now is None else float(now)
    minutes = item.get("estimate_minutes")
    minutes = int(minutes) if minutes else None
    started = _f(item.get("started_ts"))
    finished = _f(merged_ts if merged_ts is not None else item.get("merged_ts"))
    state = item.get("state") or ""
    done = finished is not None or state in work_mod.MERGED_STATES
    actual = elapsed = None
    if started is not None and finished is not None:
        actual = max(0.0, finished - started) / 60.0
    elif started is not None and not done and state != "closed":
        elapsed = max(0.0, now - started) / 60.0
    metric = estimate_metric(item)
    effort = None
    if metric == "effort":
        # #10087 : une estimation d'effort (le module) ne se compare qu'à
        # l'effort mesuré (`effort_minutes`, quand l'appelant le donne),
        # jamais au temps écoulé : ni écart, ni dépassement sans lui.
        effort = measured(item, None)
        real = effort
    else:
        real = actual if actual is not None else elapsed
    ratio = round(real / minutes, 3) if minutes and real is not None else None
    if metric == "effort":
        gap = round(effort - minutes, 1) if minutes and effort is not None else None
    else:
        gap = round(actual - minutes, 1) if minutes and actual is not None else None
    out = {"minutes": minutes, "metric": metric,
           "source": item.get("estimate_source") or None,
           "by": item.get("estimate_by") or None,
           "at_ts": _f(item.get("estimate_ts")), "started_ts": started,
           "finished_ts": finished,
           "actual_minutes": round(actual, 1) if actual is not None else None,
           "elapsed_minutes": round(elapsed, 1) if elapsed is not None else None,
           "effort_minutes": round(effort, 1) if effort is not None else None,
           "ratio": ratio, "gap_minutes": gap,
           "overrun": bool(metric != "effort" and elapsed is not None
                           and ratio is not None and ratio > OVERRUN)}
    out["delay_minutes"] = None
    out["delay_p80_minutes"] = None
    if estimates is not None:
        out["module"] = module_of(estimates)
        out["divergence"] = divergence(out, out["module"])
        if (out.get("source") or "") == "module" and out["module"]:
            # #10185 : le délai du module en vigueur, à côté de son effort.
            out["delay_minutes"] = out["module"].get("delay_minutes")
            out["delay_p80_minutes"] = out["module"].get("delay_p80_minutes")
    out["label"] = describe(out)
    return out


def describe(v: dict) -> str:
    """« estimé 2 h · réel 2 h 40 (+40 min, ×1,33) », « estimé 2 h · en cours
    depuis 1 h 10 », « sans estimation · réel 3 h »."""
    effort = (v.get("metric") or "") == "effort"
    parts = ["estimated %s%s" % (label(v["minutes"]), " of effort" if effort else "")
             if v.get("minutes") else "no estimate"]
    if effort and v.get("effort_minutes") is not None:
        # #10087 : l'écart d'une estimation d'effort est celui de l'effort
        if v.get("actual_minutes") is not None:
            parts.append("actual %s" % label(v["actual_minutes"]))
        text = "effort %s" % label(v["effort_minutes"])
        if v.get("gap_minutes") is not None:
            gap = v["gap_minutes"]
            text += " (%s%s, %s)" % ("+" if gap >= 0 else "−", label(abs(gap)),
                                    ratio_text(v["ratio"]))
        parts.append(text)
    elif v.get("actual_minutes") is not None:
        text = "actual %s" % label(v["actual_minutes"])
        if v.get("gap_minutes") is not None:
            gap = v["gap_minutes"]
            text += " (%s%s, %s)" % ("+" if gap >= 0 else "−", label(abs(gap)),
                                    ratio_text(v["ratio"]))
        parts.append(text)
    elif v.get("elapsed_minutes") is not None:
        text = "in progress for %s" % label(v["elapsed_minutes"])
        if v.get("overrun"):
            text += " (OVERRUN, %s)" % ratio_text(v["ratio"])
        parts.append(text)
    elif v.get("finished_ts") is not None:
        parts.append("actual unknown (start not measured)")
    return " · ".join(parts)


def delay_line(v: dict | None) -> str | None:
    """#10185 : « 6 d p50 · 6 d 3 h p80 (for dates, not load) » — le délai du
    module en vigueur, ou None. Le délai date le lot ; l'effort en vigueur
    (`minutes`) dit sa charge (décision owner #250096)."""
    if not v or v.get("delay_minutes") is None:
        return None
    p80 = v.get("delay_p80_minutes")
    return "%s p50%s (for dates, not load)" % (
        label(v["delay_minutes"]),
        "" if p80 is None else " · %s p80" % label(p80))


def cell(v: dict | None) -> str:
    """La colonne courte de `ameesh projects` : « 1h10/2h », « 2h » (pas
    commencé), « 2h40/2h! » (dépassé), « — » (sans estimation)."""
    if not v:
        return "—"
    real = v.get("actual_minutes")
    if real is None:
        real = v.get("elapsed_minutes")
    if (v.get("metric") or "") == "effort":
        # #10087 : effort contre effort ; sans effort mesuré, le réel reste
        # inconnu (« ?/12m »), jamais une durée face à un effort
        real = v.get("effort_minutes")
        if real is None:
            return "?/%s" % compact(v["minutes"]) if v.get("minutes") else "—"
    if not v.get("minutes"):
        return "%s/?" % compact(real) if real is not None else "—"
    if real is None:
        return compact(v["minutes"])
    return "%s/%s%s" % (compact(real), compact(v["minutes"]),
                        "!" if v.get("ratio") and v["ratio"] > OVERRUN else "")


# --------------------------------------------------------------------------
# lire : les écarts (`ameesh work estimates`)
# --------------------------------------------------------------------------

def quantile(values, q: float) -> float | None:
    """Quantile par interpolation linéaire (médiane : q = 0,5)."""
    data = sorted(float(v) for v in values)
    if not data:
        return None
    pos = (len(data) - 1) * float(q)
    lo, hi = math.floor(pos), math.ceil(pos)
    return round(data[lo] + (data[hi] - data[lo]) * (pos - lo), 3)


def _group(rows: list[dict], key) -> list[dict]:
    groups: dict = {}
    for row in rows:
        groups.setdefault(key(row), []).append(row)
    out = []
    for name, members in groups.items():
        ratios = [m["ratio"] for m in members]
        out.append({"key": name, "lots": len(members),
                    "median": quantile(ratios, 0.5), "p80": quantile(ratios, 0.8),
                    "estimated_minutes": sum(m["estimate_minutes"] for m in members),
                    "actual_minutes": round(sum(m["measured_minutes"] for m in members), 1),
                    "late": sum(1 for m in members if m["late"])})
    out.sort(key=lambda g: (-g["lots"], str(g["key"])))
    return out


def build(rows: list[dict], *, app: str | None = None, now: float | None = None) -> dict:
    """Le rapport `ameesh-estimates/1` depuis les lots livrés
    (`work.estimate_history`)."""
    now = time.time() if now is None else float(now)
    lots, no_estimate, no_start, no_effort = [], [], [], []
    for row in rows:
        if row.get("started_ts") is None:
            no_start.append(int(row["id"]))
            continue
        if not row.get("estimate_minutes"):
            no_estimate.append(int(row["id"]))
            continue
        duration = max(0.0, float(row["merged_ts"]) - float(row["started_ts"])) / 60.0
        # #10087 : le réel de même nature que l'estimation (effort du module)
        # porte `measured_minutes` et `ratio` ; `actual_minutes` reste la
        # durée, que lit la calibration du plan de capacité (B de docs-01).
        real = measured(row, duration)
        if real is None:
            no_effort.append(int(row["id"]))
        estimate = int(row["estimate_minutes"])
        lots.append({
            "id": int(row["id"]), "title": row.get("title") or "",
            "type": row.get("type") or "?", "app": row.get("app") or row.get("workstream")
            or None, "estimate_by": row.get("estimate_by") or work_mod.UNKNOWN_ACTOR,
            "estimate_source": row.get("estimate_source") or None,
            "metric": estimate_metric(row),
            "estimate_minutes": estimate, "actual_minutes": round(duration, 1),
            "measured_minutes": round(real, 1) if real is not None else None,
            "ratio": round(real / estimate, 3) if real is not None else None,
            "late": bool(row.get("late")),
            "revisions": int(row.get("revisions") or 0),
            "merged_ts": round(float(row["merged_ts"]), 3)})
    # les écarts ne comparent que des réels de même nature que l'estimation
    compared = [l for l in lots if l["ratio"] is not None]
    on_time = [l for l in compared if not l["late"]]
    overall = _group([dict(l, all="*") for l in on_time], lambda r: r["all"])
    return {
        "schema": SCHEMA, "generated_ts": round(now, 3), "app": app or None,
        "delivered": len(rows),
        # les lots estimés dès le début : la base de l'ajustement
        "overall": overall[0] if overall else {"key": "*", "lots": 0, "median": None,
                                                "p80": None, "estimated_minutes": 0,
                                                "actual_minutes": 0, "late": 0},
        "by_type": _group(on_time, lambda r: r["type"]),
        "by_author": _group(on_time, lambda r: r["estimate_by"]),
        # estimées après le début du travail : comptées à part
        "late": _group(compared, lambda r: "tardive" if r["late"] else "au début")
        if any(l["late"] for l in compared) else [],
        "revised": sum(1 for l in lots if l["revisions"] > 1),
        "excluded": {"no_estimate": len(no_estimate), "no_start": len(no_start),
                     "no_effort": len(no_effort),
                     "no_estimate_ids": no_estimate[:50], "no_start_ids": no_start[:50],
                     "no_effort_ids": no_effort[:50]},
        "lots": lots,
    }


def report(db, *, app: str | None = None, limit: int = HISTORY_LIMIT,
           now: float | None = None) -> dict:
    rows = storage.of(db).work.estimate_history(app=app, limit=limit)
    return build(attach_effort(db, rows), app=app, now=now)


def _ratio_cell(value) -> str:
    return ratio_text(value) if value is not None else "—"


def format_report(rep: dict) -> str:
    out = []
    o = rep["overall"]
    out.append("actual/estimated gaps%s — %d lot(s) delivered, %d estimated from the start" % (
        " (project %s)" % rep["app"] if rep.get("app") else "", rep["delivered"], o["lots"]))
    if o["lots"]:
        out.append("overall: median %s · p80 %s · estimated %s, actual %s" % (
            _ratio_cell(o["median"]), _ratio_cell(o["p80"]), label(o["estimated_minutes"]),
            label(o["actual_minutes"])))
    for title, rows in (("BY LOT TYPE", rep["by_type"]),
                        ("BY ESTIMATE AUTHOR", rep["by_author"])):
        if not rows:
            continue
        out.append("")
        out.append(title)
        out.append("  %-24s %5s %9s %7s %11s %11s" % ("", "LOTS", "MEDIAN", "P80", "ESTIMATED",
                                                       "ACTUAL"))
        for g in rows:
            out.append("  %-24s %5d %9s %7s %11s %11s" % (
                str(g["key"])[:24], g["lots"], _ratio_cell(g["median"]),
                _ratio_cell(g["p80"]), label(g["estimated_minutes"]),
                label(g["actual_minutes"])))
    late = next((g for g in rep["late"] if g["key"] == "tardive"), None)
    ex = rep["excluded"]
    notes = []
    if late:
        notes.append("%d estimated after the start (median %s), excluded" % (
            late["lots"], _ratio_cell(late["median"])))
    if rep["revised"]:
        notes.append("%d lot(s) re-estimated" % rep["revised"])
    if ex["no_estimate"]:
        notes.append("%d delivered without an estimate" % ex["no_estimate"])
    if ex["no_start"]:
        notes.append("%d without a measured start" % ex["no_start"])
    if ex.get("no_effort"):
        notes.append("%d estimated in effort without a measured effort" % ex["no_effort"])
    if notes:
        out.append("")
        out.append("set aside: " + " · ".join(notes))
    if not o["lots"]:
        out.append("")
        out.append("no delivered lot with an estimate set before the start: nothing to "
                   "compare yet")
    return "\n".join(out)


# --------------------------------------------------------------------------
# table de référence des durées (L157b)
# --------------------------------------------------------------------------
#
# Précision du propriétaire (2026-10-11) : ameesh ne fait AUCUNE analyse des
# lots passés à la demande. L'auditeur, à son passage quotidien, publie la
# table (`ameesh work estimates --publish`) ; `work add` et `work show` la
# LISENT pour proposer l'estimation de référence ; l'alerte `estimate_bias`
# vient de ce passage (le biais est rangé dans la table publiée).

REFERENCE_SCHEMA = "ameesh-estimate-reference/1"
#: #9774 : la table v2, produite par le moteur (`estimation_engine`). Elle
#: garde tous les champs de la v1 (groupes de durée, estimateurs, biais) : la
#: lecture v1 et l'alerte `estimate_bias` n'y voient pas de différence.
REFERENCE_SCHEMA_V2 = "ameesh-estimate-reference/2"
#: les schémas lisibles pendant la transition
REFERENCE_SCHEMAS = (REFERENCE_SCHEMA, REFERENCE_SCHEMA_V2)
#: #4117 : auteur d'une estimation prise dans la table publiée, quand le lot
#: n'a pas d'estimation propre (`work backlog add` d'un panier). Distinct de
#: l'agent qui crée l'élément : le biais par auteur garde la vraie origine.
REFERENCE_ESTIMATOR = "reference"
#: #11663 : pseudo-estimateur des porteurs « Paquet horaire h-… ». Leur
#: estimation est posée d'office par `scripts/paquet-horaire.py`
#: (`CARRIER_ESTIMATE`, constante mesurée une fois) au nom du pilote qui fait
#: tourner le tic : ce n'est pas un jugement du pilote. Le biais est rattaché
#: à l'outil, dont la constante est le seul geste à corriger ; sans cela, ces
#: porteurs (58 % des 466 lots de mesh-design au 01/01, ×0,30) faisaient
#: seuls l'alerte du pilote (×0,45, contre ×1,74 sur ses estimations jugées).
PACKET_ESTIMATOR = "paquet-horaire"
#: un groupe de moins de lots ne sert pas de référence (on remonte d'un cran)
MIN_LOTS = 3
#: ratio réel/estimé médian d'un estimateur hors de cette plage : `estimate_bias`
BIAS_LOW, BIAS_HIGH = 0.5, 2.0
#: #3502 : un biais se range par sens (`under` : l'estimateur sous-estime,
#: `over` : il surestime) et par palier (un doublement du seuil à chaque
#: cran : ×2–×4, ×4–×8, … pour `under`, ×0,5–×0,25, … pour `over`). L'alerte
#: ne repart que si ce couple change : republier la même table ne réveille
#: personne. Le palier est une identité d'épisode, pas un seuil d'alerte.
BIAS_MAX_LEVEL = 10
#: clés des groupes, de la plus fine à la plus large ; la lecture prend le
#: premier groupe d'au moins MIN_LOTS lots
LEVELS = (("type", "size", "host", "harness"), ("type", "size"), ("type",), ())
UNKNOWN = "?"
SIZE_LABELS = {"s": "small", "m": "medium", "l": "large"}


def _level_name(level) -> str:
    return ",".join(level) or "*"


def bias_side(ratio, low: float = BIAS_LOW, high: float = BIAS_HIGH) -> str | None:
    """Le sens d'un biais : `under` (réel > estimation), `over` (réel <
    estimation), ou None dans la plage tolérée / sur une valeur illisible."""
    try:
        value = float(ratio)
    except (TypeError, ValueError):
        return None
    if value > float(high):
        return "under"
    if value < float(low):
        return "over"
    return None


def bias_level(ratio, low: float = BIAS_LOW, high: float = BIAS_HIGH) -> int | None:
    """Le palier d'un biais : 1 au-delà du seuil, puis un cran par doublement
    (×2–×4 = 1, ×4–×8 = 2, … pour `under` ; ×0,5–×0,25 = 1, … pour `over`).
    None sans biais. Borné à `BIAS_MAX_LEVEL` : un ratio nul ou absurde ne
    boucle pas."""
    try:
        value = float(ratio)
    except (TypeError, ValueError):
        return None
    side = bias_side(value, low, high)
    if side is None:
        return None
    level = 1
    if side == "under":
        bound = float(high) * 2.0
        while level < BIAS_MAX_LEVEL and value >= bound:
            level += 1
            bound *= 2.0
    else:
        bound = float(low) / 2.0
        while level < BIAS_MAX_LEVEL and value > 0.0 and value <= bound:
            level += 1
            bound /= 2.0
        if value <= 0.0:
            return BIAS_MAX_LEVEL
    return level


def bias_state(ratio, low: float = BIAS_LOW, high: float = BIAS_HIGH):
    """`(sens, palier)` d'un biais, ou None."""
    side = bias_side(ratio, low, high)
    if side is None:
        return None
    return side, bias_level(ratio, low, high)


def bias_reason(level, tier_since, biased_since) -> str | None:
    """#3502 : la partie de la clé qui nomme l'épisode de palier.

    `bias-level-N` pour un palier supérieur, None pour le palier 1 du premier
    épisode (la clé de niveau 1 d'une table antérieure est ainsi conservée).
    Quand le palier a changé depuis l'entrée en biais, son début (`tier_since`)
    suffixe la raison (`…@<epoch>`) : un retour à un palier déjà vu est un
    nouvel épisode, et ne se confond pas avec la notification du précédent
    (le registre `notified` de `notify` retient 30 jours)."""
    if level is None:
        return None
    token = ""
    try:
        if tier_since is not None and biased_since is not None \
                and float(tier_since) != float(biased_since):
            token = "@%.3f" % float(tier_since)
    except (TypeError, ValueError):
        token = ""
    if level > 1:
        return "bias-level-%d%s" % (level, token)
    return "bias-tier%s" % token if token else None


def estimator_of(row: Mapping) -> str:
    """#11663 : l'auteur d'une estimation pour le biais. Un porteur de paquet
    horaire est estimé par l'outil (`PACKET_ESTIMATOR`), quel que soit le
    pilote enregistré comme `estimate_by` ; sinon `estimate_by`, ou le
    pseudo-auteur « inconnu » (#8130)."""
    from .packet_composition import HOURLY_TITLE_RE
    if HOURLY_TITLE_RE.match(str(row.get("title") or "").strip()):
        return PACKET_ESTIMATOR
    return row.get("estimate_by") or work_mod.UNKNOWN_ACTOR


def is_tool_estimator(name) -> bool:
    """#11663 : l'estimateur est un outil (constante d'un script), pas un
    agent : le geste attendu est de corriger la constante."""
    return name == PACKET_ESTIMATOR


def build_reference(rows: list[dict], agents: dict | None = None, *,
                    now: float | None = None) -> dict:
    """La table `ameesh-estimate-reference/1` depuis les lots livrés
    (`work.estimate_history`) et le registre (`agents` : nom → `{host,
    harness}` de l'assigné). Calcul de l'AUDITEUR (`--publish`), jamais à la
    création d'un lot.

    `groups` : par niveau de `LEVELS`, la médiane et le p80 de la durée réelle
    (fusion − début, en minutes) ; `estimators` : par auteur d'estimation, le
    ratio réel/estimé (médiane, p80) des lots estimés avant le début, le
    réel de même nature que l'estimation (#10087 : l'effort mesuré pour une
    estimation d'effort, lot écarté sans lui) ;
    `bias` : ceux d'au moins MIN_LOTS lots dont la médiane sort de
    ×0,5–×2."""
    now = time.time() if now is None else float(now)
    agents = agents or {}
    lots = []
    for row in rows:
        if row.get("started_ts") is None or row.get("merged_ts") is None:
            continue
        who = agents.get(row.get("assignee") or "") or {}
        actual = max(0.0, float(row["merged_ts"]) - float(row["started_ts"])) / 60.0
        estimate = int(row["estimate_minutes"]) if row.get("estimate_minutes") else None
        lots.append({"type": row.get("type") or UNKNOWN,
                     "size": row.get("change_size") or UNKNOWN,
                     "host": who.get("host") or UNKNOWN,
                     "harness": who.get("harness") or UNKNOWN,
                     "actual": actual, "estimate": estimate,
                     # #10087 : le biais compare l'estimation au réel de
                     # même nature (l'effort mesuré pour le module)
                     "real": measured(row, actual),
                     # #11663 : le porteur de paquet horaire, à l'outil
                     "by": estimator_of(row),
                     "late": bool(row.get("late"))})
    groups = []
    for level in LEVELS:
        buckets: dict = {}
        for lot in lots:
            key = tuple(lot[k] for k in level)
            if UNKNOWN in key:          # une clé inconnue ne fait pas un groupe
                continue
            buckets.setdefault(key, []).append(lot["actual"])
        for key, values in sorted(buckets.items()):
            group = {"level": _level_name(level), "lots": len(values),
                     "median_minutes": quantile(values, 0.5),
                     "p80_minutes": quantile(values, 0.8)}
            group.update(zip(level, key))
            groups.append(group)
    by_author: dict = {}
    for lot in lots:
        # #8130 : « inconnu » est le pseudo-auteur des lots sans
        # `estimate_by` (`work.UNKNOWN_ACTOR`), pas un estimateur : il n'entre
        # pas dans la table des biais et ne reçoit donc aucune alerte.
        if lot["estimate"] and not lot["late"] and lot["real"] is not None \
                and lot["by"] != work_mod.UNKNOWN_ACTOR:
            by_author.setdefault(lot["by"], []).append(lot["real"] / lot["estimate"])
    estimators = []
    for name, ratios in sorted(by_author.items()):
        median = quantile(ratios, 0.5)
        estimators.append({"estimator": name, "lots": len(ratios), "median_ratio": median,
                           "p80_ratio": quantile(ratios, 0.8),
                           "biased": len(ratios) >= MIN_LOTS
                           and not BIAS_LOW <= median <= BIAS_HIGH})
    return {"schema": REFERENCE_SCHEMA, "generated_ts": round(now, 3),
            "delivered": len(rows), "measured": len(lots), "min_lots": MIN_LOTS,
            "bias_range": [BIAS_LOW, BIAS_HIGH], "groups": groups,
            "estimators": estimators,
            "bias": [e for e in estimators if e["biased"]]}


#: #3502 : champs d'épisode ajoutés aux entrées `bias` par `publish` ; ils
#: datent l'alerte, pas le contenu de la table — deux publications dont le
#: contenu est identique (mêmes groupes, mêmes ratios, mêmes comptes) ne
#: diffèrent que par `generated_ts` et ces champs, et n'écrivent pas de ligne.
_BIAS_DATING = ("bias_side", "bias_level", "tier_since", "biased_since")


def _content(body: dict) -> dict:
    """Le contenu d'une table, sans l'horodatage de calcul ni les champs
    d'épisode de ses entrées `bias` (copie profonde : on ne touche pas à
    l'original)."""
    out = copy.deepcopy(body)
    out.pop("generated_ts", None)
    # #9776 : la fenêtre du rejeu glisse avec l'horloge ; seuls ses chiffres
    # font le contenu
    replay = (out.get("engine") or {}).get("replay")
    if isinstance(replay, dict):
        replay.pop("from_ts", None)
        replay.pop("to_ts", None)
    for entry in out.get("bias") or ():
        if isinstance(entry, dict):
            for key in _BIAS_DATING:
                entry.pop(key, None)
    return out


def _date_bias(body: dict, previous: dict | None) -> None:
    """#3502 : date chaque biais d'un épisode plutôt que de la publication.

    `biased_since` est l'entrée dans le biais (même sens, paliers confondus) :
    c'est le `since` de l'alerte, stable d'une republication à l'autre.
    `tier_since` date le couple (sens, palier) courant ; quand il diffère de
    l'entrée en biais, il entre dans la raison de l'alerte (`bias_reason`) :
    un changement de palier, et même un retour à un palier déjà vu, est un
    nouvel épisode. Sans table précédente datée (publication d'une version
    antérieure), le repli est `published_ts` de cette table : la clé de
    niveau 1 déjà posée dans `notify` n'est pas changée au déploiement
    (#3502)."""
    low, high = body.get("bias_range") or (BIAS_LOW, BIAS_HIGH)
    old_body = (previous or {}).get("body") or {}
    old_low, old_high = old_body.get("bias_range") or (BIAS_LOW, BIAS_HIGH)
    old = {e.get("estimator"): e for e in old_body.get("bias") or ()
           if isinstance(e, dict)}
    fallback = (previous or {}).get("published_ts")
    stamp = body.get("generated_ts")
    dated = []
    for entry in body.get("bias") or ():
        entry = dict(entry)
        state = bias_state(entry.get("median_ratio"), low, high)
        before = old.get(entry.get("estimator"))
        before_state = (bias_state(before.get("median_ratio"), old_low, old_high)
                        if before is not None else None)
        side, level = state if state is not None else (None, None)
        before_side = before_state[0] if before_state is not None else None
        if before is not None and side is not None and side == before_side:
            # même sens : l'entrée en biais survit à un changement de palier
            biased_since = (before.get("biased_since") or before.get("tier_since")
                            or fallback or stamp)
            if state == before_state:
                tier_since = (before.get("tier_since") or biased_since)
            else:
                tier_since = stamp
        else:
            tier_since = biased_since = stamp
        entry.update(bias_side=side, bias_level=level,
                     tier_since=tier_since, biased_since=biased_since)
        dated.append(entry)
    body["bias"] = dated


#: #9774 : les tables v2, par type et par exécutant (#7034 §10, critère 1),
#: puis par projet ; chaque ligne porte effort, délai et coût en p50/p80 et
#: l'effectif de chaque grandeur.
ENGINE_TABLES = (("type",), ("type", "profile"), ("project", "type"),
                 ("project", "type", "profile"))
#: lecture v2 : du groupe le plus fin au plus large (le profil d'abord)
_V2_LADDER = (("project", "type", "profile"), ("type", "profile"),
              ("project", "type"), ("type",))
_HUMAN_PREFIX = "human:"


def _private(row: dict) -> bool:
    """#7034 §8 : les performances d'une personne ne sont visibles que d'elle
    et du responsable du projet ; la table publiée est lue par toute
    l'équipe, elle ne porte donc aucun groupe `human:<id>`."""
    return str(row.get("profile") or "").lower().startswith(_HUMAN_PREFIX)


def build_reference_v2(rows: list[dict], agents: dict | None, observations: list[dict], *,
                       mesh: dict | None = None, now: float | None = None,
                       min_samples: int | None = None, replay_cases=None,
                       replay_complete: bool = True) -> dict:
    """La table `ameesh-estimate-reference/2` : la v1 (`build_reference`,
    inchangée) et, sous `engine`, les tables du moteur par type, par type et
    exécutant, par projet et type (`ENGINE_TABLES`). `observations` est le
    corpus du moteur, le même que `work estimate` (`work_estimate.observations`,
    #9773) ; `mesh` dit quel maillage publie (chaque maillage a sa base, donc
    sa table).

    #9776 : `replay_cases` (`estimate_replay.cases`) ajoute `engine.replay`,
    le rapport de biais du rejeu à l'aveugle du mois écoulé."""
    from . import estimation_engine as engine

    body = build_reference(rows, agents, now=now)
    body["schema"] = REFERENCE_SCHEMA_V2
    minimum = engine.MIN_SAMPLES if min_samples is None else int(min_samples)
    model = engine.build(observations, min_samples=minimum)
    tables, private = {}, 0
    for level in ENGINE_TABLES:
        kept = []
        for row in model.table(level):
            if _private(row):
                private += 1
                continue
            kept.append(row)
        tables[",".join(level)] = kept
    body["mesh"] = dict(mesh or {})
    body["engine"] = {"schema": engine.SCHEMA, "min_samples": minimum,
                      "observations": len(model), "levels": list(tables),
                      "tables": tables, "private_groups_omitted": private}
    if replay_cases is not None:
        from . import estimate_replay
        body["engine"]["replay"] = estimate_replay.replay(
            replay_cases, now=body["generated_ts"], min_samples=minimum,
            history=HISTORY_LIMIT, complete=replay_complete)
    return body


def publish(db, *, actor: str = "", now: float | None = None,
            mesh_name: str | None = None, fence=None) -> dict:
    """Le passage de l'auditeur : calcule la table sur les lots livrés et la
    publie (une ligne de `estimate_references`, la plus récente en vigueur).
    Rend `{id, published_by, published_ts, body, unchanged}`.

    #10186 : `fence` est la `pilot_gesture.Gate` d'une commande de rôle. Le
    calcul de la table peut durer (jusqu'à la limite de la minuterie) ; le
    renouvellement du bail, le journal du geste et l'insertion se font donc
    dans **la même transaction**, sous le verrou de la ligne du registre
    (`hold`) : une relève, un arrêt ou une expiration survenus entre le calcul
    et l'écriture font échouer la publication au lieu de laisser l'ancien
    détenteur écraser la table du nouveau. Sans `fence` (session liée ou
    humain), le chemin est inchangé.

    #9774 : la table publiée est la v2 (`REFERENCE_SCHEMA_V2`), propre au
    maillage de la base (`mesh` : identité lue en base, nom donné).

    #3502 : une publication dont le contenu est identique à la table en
    vigueur n'écrit rien (`unchanged`) — republier la même table ne doit ni
    créer une ligne ni relancer les alertes `estimate_bias` ; les biais
    gardent leur date d'épisode.

    #10186 : la passe planifiée (`ameesh-estimates`) ne porte pas `--mesh` ;
    sans nom donné, la publication garde celui de la table en vigueur, sinon
    la minuterie nocturne changerait elle-même l'étiquette du maillage et
    republierait une ligne à chaque nuit."""
    from . import account_claims, estimate_replay, registry

    previous = current_reference(db)
    if mesh_name is None and previous is not None:
        mesh_name = ((previous.get("body") or {}).get("mesh") or {}).get("name")
    # #9776 : une seule lecture, assez longue pour rejouer le mois écoulé ;
    # la table garde les `HISTORY_LIMIT` lots les plus récents (les premiers)
    every, observed, complete = estimate_replay.read(
        db, now=time.time() if now is None else now)
    # sans `seen_by` : aucun profil humain n'est lisible (#7034 §8), ces lots
    # nourrissent les groupes sans profil
    observations = observed[:HISTORY_LIMIT]
    # #10087 : l'effort mesuré de chaque lot, celui du corpus, pour comparer
    # une estimation d'effort à un effort
    effort = {obs.get("lot"): obs.get("effort_minutes") for obs in observations}
    rows = [dict(row, effort_minutes=effort.get(int(row["id"])))
            for row in every[:HISTORY_LIMIT]]
    replay_cases = estimate_replay.cases(every, observed)
    agents = {a["name"]: a for a in registry.overview(db)}
    mesh = {"identity": account_claims.mesh_identity(db),
            "name": " ".join(str(mesh_name or "").split()) or None}
    body = build_reference_v2(rows, agents, observations, mesh=mesh, now=now,
                              replay_cases=replay_cases,
                              replay_complete=complete)
    if previous is not None and _content(previous["body"]) == _content(body):
        return dict(previous, unchanged=True)
    _date_bias(body, previous)
    if fence is None:
        row = storage.of(db).work.publish_reference(body, actor=actor)
    else:
        # #10186 : `hold` renouvelle le bail, vérifie l'époque et journalise le
        # geste sous le verrou de la ligne du registre ; l'insertion qui suit,
        # dans la même transaction, ne peut plus être doublée par une relève.
        with db.transaction() as tx:
            fence.hold(tx)
            row = storage.of(tx).work.publish_reference(body, actor=actor)
    return dict(row, body=body, unchanged=False)


def current_reference(db) -> dict | None:
    """La table en vigueur (simple lecture), ou None ; illisible : None."""
    try:
        row = storage.of(db).work.reference()
    except Exception:  # noqa: BLE001 - table absente ou illisible : pas de référence
        return None
    if not row:
        return None
    body = row.get("body")
    if isinstance(body, (str, bytes)):
        try:
            body = json.loads(body)
        except ValueError:
            return None
    if not isinstance(body, dict) or body.get("schema") not in REFERENCE_SCHEMAS:
        return None
    return dict(row, body=body)


def lookup(body: dict, *, type=None, size=None, host=None, harness=None) -> dict | None:  # noqa: A002
    """Le groupe de référence d'un lot : le plus fin de `LEVELS` dont toutes
    les clés sont connues et qui compte au moins `min_lots` lots. Lecture
    seule, sans calcul."""
    wanted = {"type": type, "size": size, "host": host, "harness": harness}
    minimum = int(body.get("min_lots") or MIN_LOTS)
    for level in LEVELS:
        if any(not wanted[k] for k in level):
            continue
        name = _level_name(level)
        for group in body.get("groups") or ():
            if group.get("level") == name and all(group.get(k) == wanted[k] for k in level) \
                    and int(group.get("lots") or 0) >= minimum:
                return group
    return None


def proposal(db, *, type=None, size=None, assignee=None) -> dict | None:  # noqa: A002
    """L'estimation de référence d'un lot (pour `work add` et `work show`) :
    `{id, median_minutes, p80_minutes, lots, level, …, published_ts,
    published_by}`, ou None (pas de table publiée, aucun groupe assez
    fourni). `id` est celui de la table en vigueur : la source d'une
    estimation automatique la cite (« référence table #N », #4117). Lit la
    table en vigueur et le registre ; aucun calcul sur l'historique."""
    ref = current_reference(db)
    if ref is None:
        return None
    host = harness = None
    if assignee:
        from . import registry
        try:
            agent = registry.get(db, assignee) or {}
        except Exception:  # noqa: BLE001 - registre illisible : groupe plus large
            agent = {}
        host, harness = agent.get("host"), agent.get("harness")
    group = lookup(ref["body"], type=type, size=size, host=host, harness=harness)
    if group is None:
        return None
    return dict(group, id=ref.get("id"), published_ts=ref.get("published_ts"),
                published_by=ref.get("published_by") or None)


def lookup_v2(body: dict, *, project=None, type=None, profile=None) -> dict | None:  # noqa: A002
    """#9774 : l'effort et le délai de référence d'un lot dans une table v2,
    chacun dans le groupe le plus fin de `_V2_LADDER` dont toutes les clés
    sont connues et qui porte assez de valeurs POUR CETTE GRANDEUR (le moteur
    marque `insufficient`). Rend `{effort, delay}` (chacun `{p50, p80,
    samples, level, group}` ou None), ou None : table v1, aucun groupe.
    Lecture seule, sans calcul."""
    engine = body.get("engine") if isinstance(body, dict) else None
    if body.get("schema") != REFERENCE_SCHEMA_V2 or not isinstance(engine, dict):
        return None
    tables = engine.get("tables") or {}
    wanted = {"project": str(project or "").strip().lower() or None,
              "type": str(type or "").strip().lower() or None,
              "profile": str(profile or "").strip() or None}
    out = {}
    for metric in ("effort", "delay"):
        out[metric] = None
        for level in _V2_LADDER:
            if any(not wanted[k] for k in level):
                continue
            name = ",".join(level)
            row = next((r for r in tables.get(name) or ()
                        if all(r.get(k) == wanted[k] for k in level)), None)
            stats = (row or {}).get(metric) or {}
            if row is None or stats.get("insufficient") or stats.get("p50") is None:
                continue
            out[metric] = {"p50": stats["p50"], "p80": stats["p80"],
                           "samples": int(stats.get("samples") or 0), "level": name,
                           "group": {k: wanted[k] for k in level}}
            break
    if out["effort"] is None and out["delay"] is None:
        return None
    return out


def assignee_profile(db, cfg, assignee) -> str | None:
    """#9774 : le profil d'exécutant d'un assigné, pour lire la v2 par
    exécutant — celui de `work estimate` (`work_estimate.assignee_profile`,
    #9773 : `human:<id>`, sinon le couple modèle/effort du registre complété
    par le dernier tour). None : pas d'assigné, assigné inconnu, profil
    incomplet ; la lecture remonte alors aux groupes sans profil."""
    from . import work_estimate

    if not str(assignee or "").strip():
        return None
    try:
        _label, key = work_estimate.assignee_profile(db, cfg, assignee)
    except Exception:  # noqa: BLE001 - assigné illisible : groupes sans profil
        return None
    if not key or UNKNOWN in key.replace("#", "/").split("/") \
            or key == _HUMAN_PREFIX + UNKNOWN:
        return None
    return key


def proposal_v2(db, *, app=None, type=None, profile=None,  # noqa: A002
                assignee=None, cfg=None) -> dict | None:
    """#9774 : la référence v2 d'un lot (`work add`, `work show`) : effort et
    délai p50/p80 avec leur groupe et leur effectif, la table (`id`), sa date,
    son auteur et son maillage ; None sur une table v1 ou sans groupe assez
    fourni. `assignee` donne le profil (`assignee_profile`) quand `profile`
    manque. Lit la table en vigueur et l'assigné ; aucun calcul sur
    l'historique."""
    ref = current_reference(db)
    if ref is None:
        return None
    if profile is None and assignee:
        profile = assignee_profile(db, cfg, assignee)
    found = lookup_v2(ref["body"], project=app, type=type, profile=profile)
    if found is None:
        return None
    return dict(found, id=ref.get("id"), published_ts=ref.get("published_ts"),
                published_by=ref.get("published_by") or None,
                mesh=(ref["body"].get("mesh") or {}).get("name"))


def _v2_part(name: str, part: dict | None) -> str:
    if not part:
        return "%s: too few lots" % name
    where = ", ".join(str(v) for v in part["group"].values())
    return "%s p50 %s · p80 %s (%s, %d lots)" % (
        name, label(part["p50"]), label(part["p80"]), where, part["samples"])


def proposal_v2_label(p: dict | None) -> str:
    """« effort p50 40 min · p80 1 h 30 (ameesh, evolution, 12 lots) ; délai
    p50 … ; table #N du 2026-12-05 par auditeur, maillage manaty »."""
    if not p:
        return "none (no v2 table published, or too few similar lots)"
    when = (time.strftime("%Y-%m-%d", time.gmtime(float(p["published_ts"])))
            if p.get("published_ts") else "?")
    return "%s; %s (table #%s of %s by %s%s)" % (
        _v2_part("effort", p.get("effort")), _v2_part("delay", p.get("delay")),
        p.get("id"), when, p.get("published_by") or "?",
        ", mesh %s" % p["mesh"] if p.get("mesh") else "")


def proposal_label(p: dict | None) -> str:
    """« médiane 25 min · p80 40 min (evolution, moyen, 12 lots ; table du
    2026-10-11 par auditeur) », ou « aucune (…) »."""
    if not p:
        return "none (no published table, or fewer than %d similar lots)" % MIN_LOTS
    keys = [p.get("type"), SIZE_LABELS.get(p.get("size"), p.get("size")), p.get("host"),
            p.get("harness")]
    where = ", ".join(str(k) for k in keys if k) or "all lots"
    when = (time.strftime("%Y-%m-%d", time.gmtime(float(p["published_ts"])))
            if p.get("published_ts") else "?")
    return "median %s · p80 %s (%s, %d lots; table of %s by %s)" % (
        label(p["median_minutes"]), label(p["p80_minutes"]), where, int(p["lots"]), when,
        p.get("published_by") or "?")


def format_published(row: dict) -> str:
    """Le compte rendu de `work estimates --publish`."""
    body = row["body"]
    state = "unchanged" if row.get("unchanged") else "published"
    out = ["reference table #%s %s: %d lot(s) delivered, %d measured, %d group(s)"
           % (row.get("id"), state, body["delivered"], body["measured"],
              len(body["groups"]))]
    if row.get("unchanged"):
        out.append("  identical to the table in force: no new row, no new "
                   "estimate_bias alert")
    for e in body["estimators"]:
        out.append("  %-24s %4d lot(s)  median %s  p80 %s%s" % (
            str(e["estimator"])[:24], e["lots"], _ratio_cell(e["median_ratio"]),
            _ratio_cell(e["p80_ratio"]), "  BIAS (estimate_bias)" if e["biased"] else ""))
    if not body["estimators"]:
        out.append("  no estimator measured (delivered lots estimated before the start)")
    engine = body.get("engine")
    if isinstance(engine, dict):
        mesh = body.get("mesh") or {}
        counts = ", ".join("%s %d" % (level, len(rows))
                           for level, rows in (engine.get("tables") or {}).items())
        out.append("  v2 (%s%s): %d observation(s), min %d sample(s); group(s) by %s%s" % (
            body.get("schema"), ", mesh %s" % mesh["name"] if mesh.get("name") else "",
            engine.get("observations") or 0, engine.get("min_samples") or 0, counts,
            "; %d personal group(s) not published" % engine["private_groups_omitted"]
            if engine.get("private_groups_omitted") else ""))
        if isinstance(engine.get("replay"), dict):
            from . import estimate_replay
            out.extend("  " + line for line in
                       estimate_replay.format_report(engine["replay"]).splitlines())
    return "\n".join(out)
