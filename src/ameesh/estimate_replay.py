# SPDX-License-Identifier: AGPL-3.0-only
"""Rapport de biais du moteur d'estimation : rejeu à l'aveugle du mois écoulé.

  ameesh work estimates --bias [--json]      (lecture, le corpus du moment)
  ameesh work estimates --publish            (passage quotidien : `engine.replay`)

Spec #7034 §4 (« le module garde la mesure de son propre biais ») et §10,
critère 3 (lot #9776) : les lots livrés des `WINDOW_DAYS` derniers jours sont
rejoués **à l'aveugle** — pour chacun, le moteur (#9771) n'est nourri que des
lots livrés avant sa création, l'instant où le module l'estime (`work add`,
§5) ; le lot lui-même et tout ce qui a été livré après sa demande sont donc
absents. On mesure, par grandeur :

* la **couverture du p80** : la part des lots estimés dont la valeur réelle
  est au plus le p80 annoncé (cible : `COVERAGE_TARGET`) ;
* l'**erreur médiane** : la médiane du facteur d'erreur du p50,
  `max(p50 / réel, réel / p50)` (×1 = juste ; symétrique : une sous-estimation
  de moitié et une surestimation du double pèsent ×2 toutes deux). Les
  valeurs sont planchées à `FLOOR_MINUTES` pour qu'une mesure nulle ne rende
  pas le facteur infini.

Les grandeurs rejouées sont l'effort et le délai du moteur (§1) et la
**durée écoulée du travail** (`elapsed` : début mesuré → fin), la grandeur
que mesurent les estimations faites à la main (L157 : temps écoulé du début
à la fusion). La comparaison à l'humain se fait sur cette grandeur, sur les
mêmes lots : ceux qui portent une estimation posée à la main avant le début
(ni tardive, ni proposée par la table de référence) et une estimation du
moteur.

Un lot sans valeur réelle pour une grandeur (trou de mesure) n'entre pas
dans sa couverture ; un lot pour lequel le moteur n'avait pas assez de
données (`insufficient`) est compté à part, jamais couvert ni découvert en
silence. Le **critère** (couverture ≥ 70 % en effort et en délai, erreur
médiane du moteur meilleure que celle des estimations à la main) est rendu
tel quel, avec ses écarts : le seuil n'est pas ajusté.

Module **pur** : les cas sont donnés (adaptateur :func:`cases`), l'horloge
est un paramètre ; seuls des agrégats sont rendus (aucun lot ni profil
humain nommé, #7034 §8).
"""
from __future__ import annotations

import bisect
import math

from . import estimation_engine as engine

#: le schéma du rapport
SCHEMA = "ameesh-estimate-replay/1"

#: la fenêtre rejouée : le mois écoulé
WINDOW_DAYS = 30

#: §10, critère 3 : couverture minimale du p80
COVERAGE_TARGET = 0.70

#: plancher des valeurs comparées, en minutes (facteur d'erreur fini)
FLOOR_MINUTES = 1.0

#: le corpus du moteur : les derniers lots livrés (`estimates.HISTORY_LIMIT`,
#: celui de `work estimate` et de la table publiée)
HISTORY = 1000

#: la première lecture du rejeu ; doublée tant qu'elle ne couvre pas la
#: fenêtre et, avant chacun de ses lots, son corpus (`read`)
READ_LIMIT = 4 * HISTORY

#: les grandeurs rejouées ; `elapsed` est la grandeur des estimations à la main
METRICS = ("effort", "delay", "elapsed")

#: les grandeurs du critère de couverture (celles du moteur, §1)
CRITERION_METRICS = ("effort", "delay")

#: l'estimateur de la table de référence : une estimation machine
_REFERENCE_ESTIMATOR = "reference"

_DAY = 86400.0


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def error_factor(estimate, actual) -> float:
    """Le facteur d'erreur symétrique, planché à `FLOOR_MINUTES`."""
    est = max(float(estimate), FLOOR_MINUTES)
    real = max(float(actual), FLOOR_MINUTES)
    return max(est / real, real / est)


def _rounded(value, digits: int = 3):
    return None if value is None else round(float(value), digits)


def case(observation: dict, row: dict) -> dict:
    """Un cas du rejeu : l'observation du moteur (`work_estimate.observation`)
    et, depuis la ligne `estimate_history`, la création (l'instant de
    l'estimation à l'aveugle), la durée écoulée réelle et l'estimation faite à
    la main en vigueur au début (None si absente, tardive ou machine)."""
    created = _number(row.get("created_ts"))
    started = _number(row.get("started_ts"))
    finished = _number(row.get("merged_ts"))
    elapsed = None
    if started is not None and finished is not None:
        elapsed = max(0.0, (finished - started) / 60.0)
    hand = _number(row.get("estimate_minutes"))
    if hand is not None and (hand <= 0 or row.get("late")
                             or str(row.get("estimate_by") or "")
                             == _REFERENCE_ESTIMATOR):
        hand = None
    return {"observation": observation, "created_ts": created,
            "elapsed_minutes": elapsed, "hand_minutes": hand}


def _elapsed_view(item: dict) -> dict:
    """L'observation dont le délai est la durée écoulée du travail : le moteur
    en rend le p50/p80 par le même repli que le délai."""
    obs = dict(item["observation"])
    obs["delay_minutes"] = item["elapsed_minutes"]
    obs["stages"] = {}
    return obs


def _summary(entries: list) -> dict:
    """Couverture du p80, erreur médiane et sens de l'erreur d'une grandeur."""
    estimated = [e for e in entries if e["p50"] is not None]
    covered = sum(1 for e in estimated if e["actual"] <= e["p80"])
    factors = [error_factor(e["p50"], e["actual"]) for e in estimated]
    return {"lots": len(entries), "estimated": len(estimated),
            "insufficient": len(entries) - len(estimated),
            "covered": covered,
            "coverage_p80": (_rounded(covered / len(estimated), 4)
                             if estimated else None),
            "median_error": _rounded(engine.quantile(factors, 0.5)),
            "under": sum(1 for e in estimated if e["p50"] < e["actual"]),
            "over": sum(1 for e in estimated if e["p50"] > e["actual"])}


def _delivered(cases_) -> list:
    """Les cas livrés, du plus ancien au plus récent."""
    items = [c for c in cases_ if c["observation"].get("delivered_ts") is not None]
    items.sort(key=lambda c: (float(c["observation"]["delivered_ts"]),
                              str(c["observation"].get("lot"))))
    return items


def coverage(cases_, *, now, window_days: int = WINDOW_DAYS,
             history: int = HISTORY) -> dict:
    """Ce que des cas lus en partie (les plus récents) couvrent du rejeu :
    `reaches_before` dit qu'un lot lu est livré avant la fenêtre (elle est
    donc lue en entier) ; `short_history` compte les lots de la fenêtre dont
    le corpus remonterait au-delà des cas lus (revue #51001)."""
    start = float(now) - float(window_days) * _DAY
    stamps = [float(c["observation"]["delivered_ts"]) for c in _delivered(cases_)]
    short = 0
    for c in cases_:
        delivered = c["observation"].get("delivered_ts")
        if delivered is None or not start <= float(delivered) <= float(now):
            continue
        if c["created_ts"] is not None and bisect.bisect_left(
                stamps, c["created_ts"]) < history:
            short += 1
    return {"reaches_before": bool(stamps) and stamps[0] < start,
            "short_history": short}


def replay(cases_, *, now, window_days: int = WINDOW_DAYS,
           min_samples: int = engine.MIN_SAMPLES, history: int = HISTORY,
           complete: bool = True) -> dict:
    """Le rapport `ameesh-estimate-replay/1` des lots livrés dans la fenêtre
    `[now − window_days, now]`. Chacun est estimé comme le moteur l'aurait
    fait à sa création : sur les `history` derniers lots livrés strictement
    avant elle (le corpus de `work estimate`), jamais sur lui-même ni sur un
    lot livré après sa demande. `complete` dit si les cas couvrent tout
    l'historique livré ; sinon, un lot dont le corpus aurait dû remonter
    au-delà des cas lus est compté dans `short_history`, une fenêtre que les
    cas lus ne couvrent pas est dite `window_truncated`, et le critère n'est
    pas mesurable (revue #51001 : jamais atteint sur un échantillon tronqué)."""
    now = float(now)
    start = now - float(window_days) * _DAY
    items = _delivered(cases_)
    stamps = [float(c["observation"]["delivered_ts"]) for c in items]
    targets = [c for c in items if start <= float(c["observation"]["delivered_ts"]) <= now]
    # un seul modèle par grandeur ; chaque estimation borne ses groupes à la
    # fenêtre de livraison du lot (`delivered_since`/`delivered_before`)
    model = engine.build([c["observation"] for c in items], min_samples=min_samples)
    elapsed_model = engine.build([_elapsed_view(c) for c in items],
                                 min_samples=min_samples)

    per_metric = {name: [] for name in METRICS}
    paired = []
    no_creation = 0
    reach = coverage(items, now=now, window_days=window_days, history=history)
    short_history = 0 if complete else reach["short_history"]
    window_truncated = not complete and not reach["reaches_before"]
    for item in targets:
        created = item["created_ts"]
        if created is None:
            no_creation += 1
            continue
        cut = bisect.bisect_left(stamps, created)
        window = {"delivered_since": stamps[cut - history] if cut > history else None,
                  "delivered_before": created}
        obs = item["observation"]
        # sans titre ni énoncé : les lots similaires ne changent aucun quantile
        target = engine.target_key({key: obs.get(key) for key in
                                    ("lot", "project", "type", "size", "profile")})
        body = model.estimate(target, **window)
        elapsed_body = elapsed_model.estimate(target, **window)
        for name, metric, actual in (
                ("effort", body["effort"], obs.get("effort_minutes")),
                ("delay", body["delay"], obs.get("delay_minutes")),
                ("elapsed", elapsed_body["delay"], item["elapsed_minutes"])):
            if actual is None:
                continue
            per_metric[name].append({"p50": metric["p50"], "p80": metric["p80"],
                                     "actual": float(actual)})
        engine_p50 = elapsed_body["delay"]["p50"]
        if (item["hand_minutes"] is not None and item["elapsed_minutes"] is not None
                and engine_p50 is not None):
            paired.append((engine_p50, item["hand_minutes"], item["elapsed_minutes"]))

    metrics = {name: _summary(per_metric[name]) for name in METRICS}
    hand = {
        "metric": "elapsed", "lots": len(paired),
        "engine_median_error": _rounded(engine.quantile(
            [error_factor(e, a) for e, _h, a in paired], 0.5)),
        "hand_median_error": _rounded(engine.quantile(
            [error_factor(h, a) for _e, h, a in paired], 0.5)),
        "hand_coverage": None}
    if paired:
        # la part des lots finis dans l'estimation à la main, en regard du p80
        hand["hand_coverage"] = _rounded(
            sum(1 for _e, h, a in paired if a <= h) / len(paired), 4)
    hand["engine_better"] = (None if not paired else
                             hand["engine_median_error"] < hand["hand_median_error"])
    return {"schema": SCHEMA, "window_days": int(window_days),
            "from_ts": round(start, 3), "to_ts": round(now, 3),
            "min_samples": int(min_samples), "blind_cutoff": "created",
            "history": int(history), "lots": len(targets),
            "no_creation": no_creation, "short_history": short_history,
            "window_truncated": window_truncated,
            "metrics": metrics, "hand": hand,
            "criterion": criterion(metrics, hand,
                                   truncated=bool(short_history or window_truncated))}


def criterion(metrics: dict, hand: dict, *, truncated: bool = False) -> dict:
    """§10, critère 3, rendu tel quel : couverture ≥ `COVERAGE_TARGET` en
    effort et en délai, erreur médiane du moteur meilleure que celle des
    estimations à la main. `None` = non mesurable (aucun lot, ou des cas lus
    `truncated`) ; chaque écart est écrit dans `gaps`."""
    gaps = []
    coverage_ok = True
    for name in CRITERION_METRICS:
        value = metrics[name]["coverage_p80"]
        if value is None:
            if coverage_ok:
                coverage_ok = None
            gaps.append("%s: no lot estimated (p80 coverage not measurable)" % name)
        elif value < COVERAGE_TARGET:
            coverage_ok = False
            gaps.append("%s: p80 coverage %.0f%% < %.0f%%"
                        % (name, value * 100, COVERAGE_TARGET * 100))
    error_ok = hand["engine_better"]
    if error_ok is None:
        gaps.append("no lot with both a hand estimate and an engine estimate")
    elif not error_ok:
        gaps.append("median error ×%.2f (engine) not better than ×%.2f (hand)"
                    % (hand["engine_median_error"], hand["hand_median_error"]))
    if truncated:
        gaps.append("delivered lots read truncated: the window or a lot's history "
                    "is incomplete (criterion not measurable)")
    met = (None if truncated or coverage_ok is None or error_ok is None
           else bool(coverage_ok and error_ok))
    return {"coverage_target": COVERAGE_TARGET, "coverage_ok": coverage_ok,
            "error_ok": error_ok, "met": met, "gaps": gaps}


# --------------------------------------------------------------------------
# adaptateur (lecture seule) et texte
# --------------------------------------------------------------------------

def cases(rows, observations) -> list[dict]:
    """Les cas : une ligne `estimate_history` et son observation, dans le
    même ordre."""
    return [case(obs, row) for obs, row in zip(observations, rows)]


def read(db, *, now: float, limit: int = READ_LIMIT,
         window_days: int = WINDOW_DAYS, history: int = HISTORY) -> tuple:
    """`(lignes, observations, complete)` : les derniers lots livrés du
    maillage (`estimate_history`) et leurs observations
    (`work_estimate.observations`, sans requérant : aucun profil humain
    lisible, #7034 §8). Lecture seule.

    Revue #51001 : la lecture commence à `limit` lots et double tant qu'elle
    ne couvre ni tout l'historique livré (`complete`) ni la fenêtre et le
    corpus de chacun de ses lots (`coverage`) ; aucun lot de la fenêtre n'est
    perdu en silence."""
    from . import storage, work_estimate

    limit = max(1, int(limit))
    while True:
        rows = storage.of(db).work.estimate_history(app=None, limit=limit)
        observations = work_estimate.observations(db, limit=limit, rows=rows)
        complete = len(rows) < limit
        if complete:
            return rows, observations, True
        reach = coverage(cases(rows, observations), now=now,
                         window_days=window_days, history=history)
        if reach["reaches_before"] and not reach["short_history"]:
            return rows, observations, False
        limit *= 2


def report(db, *, now: float, limit: int = READ_LIMIT) -> dict:
    """Le rapport sur le corpus du moment : à jour à chaque lot livré."""
    rows, observations, complete = read(db, now=now, limit=limit)
    return replay(cases(rows, observations), now=now, complete=complete)


def _pct(value) -> str:
    return "—" if value is None else "%.0f%%" % (float(value) * 100)


def _factor(value) -> str:
    return "—" if value is None else "×%.2f" % float(value)


def _verdict(value) -> str:
    return {True: "yes", False: "NO", None: "not measurable"}[value]


def format_report(rep: dict) -> str:
    out = ["estimation bias: blind replay of the lots delivered in the last %d day(s) — "
           "%d lot(s); engine fed only with the lots delivered before each lot's "
           "creation (min %d per group)" % (rep["window_days"], rep["lots"],
                                            rep["min_samples"])]
    out.append("  %-8s %5s %9s %12s %8s %12s %6s %5s" % (
        "", "LOTS", "ESTIMATED", "INSUFFICIENT", "P80 COV", "MEDIAN ERR", "UNDER",
        "OVER"))
    for name in METRICS:
        m = rep["metrics"][name]
        out.append("  %-8s %5d %9d %12d %8s %12s %6d %5d" % (
            name, m["lots"], m["estimated"], m["insufficient"], _pct(m["coverage_p80"]),
            _factor(m["median_error"]), m["under"], m["over"]))
    hand = rep["hand"]
    out.append("hand estimates (elapsed start → end, same %d lot(s)): median error "
               "engine %s · hand %s · hand estimate held %s"
               % (hand["lots"], _factor(hand["engine_median_error"]),
                  _factor(hand["hand_median_error"]), _pct(hand["hand_coverage"])))
    crit = rep["criterion"]
    out.append("criterion (#7034 §10.3): p80 coverage ≥ %.0f%% %s · error better than "
               "hand %s · met %s" % (crit["coverage_target"] * 100,
                                     _verdict(crit["coverage_ok"]),
                                     _verdict(crit["error_ok"]), _verdict(crit["met"])))
    for gap in crit["gaps"]:
        out.append("  gap: %s" % gap)
    if rep.get("window_truncated"):
        out.append("  window not read in full (older lots of the window not read)")
    if rep.get("short_history"):
        out.append("  %d lot(s) replayed on a shorter history than the engine's "
                   "(older lots not read)" % rep["short_history"])
    if rep.get("no_creation"):
        out.append("  %d lot(s) without a creation date, not replayed" % rep["no_creation"])
    return "\n".join(out)
