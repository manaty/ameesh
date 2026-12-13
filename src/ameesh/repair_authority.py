# SPDX-License-Identifier: AGPL-3.0-only
"""R5 (étude #6308 révisée par #10381, décisions owner #254265 a et #222968 a).

Le **lecteur A7** — autorité liée au contenu exact — bâti sur les jalons déjà
écrits, sans nouveau champ d'avis :

* le **SHA gelé** fait office de digest (§6) ;
* le **verdict** est déjà lié à la tête gelée par son jalon
  (`work_item_milestones`, kind `verdict`) ; un réalignement mécanique #2442
  recopie le dernier verdict de chaque relecteur sur la nouvelle tête, donc un
  report réussi reste lié au gel courant ; un regel sans report laisse au
  contraire le verdict sur une autre tête ;
* l'**empreinte du diff** est la source `diff` de `work_item_footprints`
  (#4173), rafraîchie au gel par le diff réel de la tête gelée. Le lecteur ne
  prend ni l'estimation d'intake ni le périmètre manuel pour un diff.

R5 n'ajoute que la **comparaison** de cette empreinte au `scope` du plan de
reproduction R3 (#10397), sur les lots de défaut de la cohorte :

* `avis sur la tête gelée` : chaque relecteur dont le dernier verdict nomme la
  tête gelée ; le geste est alors couvert par le digest ;
* `diff changé après avis` : au moins un dernier verdict nomme une autre tête
  que le dernier gel ; le contenu autorisé a changé sans nouvel avis ;
* `diff hors du périmètre du plan` : un chemin du diff n'est pas couvert par le
  `scope` du plan.

Les deux mesures sont indépendantes : un avis peut être lié au gel et le diff
hors du périmètre ; un lot sans plan garde donc un `gestes_avec_digest`
mesuré, mais son périmètre reste inconnu. Un refus n'autorise rien : seul un
lot dont tous les derniers verdicts liés au gel sont `ok` compte dans
`gestes_avec_digest` (#10424). `gestes_hors_scope` compte la même population
que `diffs_changes_apres_avis` plus `diffs_hors_perimetre`, plan ou non.

Un lot **sans plan complet** reste inconnu (`sans-plan`, `plan-incomplet`),
jamais zéro : rien ne dit quel périmètre était autorisé. Un lot sans gel, sans
avis, ou dont l'empreinte `diff` n'est pas celle de la tête gelée reste
également inconnu pour la mesure concernée.

Aucune écriture, aucune admission, aucune réparation automatique, aucune
condition de porte : ce module est un lecteur de la tranche 1 (observation
seule, #222968 a). Il ne remplace ni la revue ni ses gardes.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from . import reproduction_plan

#: Tête gelée couverte par au moins un verdict, et diff dans le plan.
DANS_PERIMETRE = "dans-perimetre"
#: Le dernier gel n'est pas la tête du dernier verdict : diff changé après avis.
DIFF_CHANGE = "diff-change-apres-avis"
#: L'empreinte du diff sort du `scope` du plan.
HORS_PERIMETRE = "hors-perimetre"
#: Aucun plan R3 lisible pour ce lot : périmètre inconnu.
SANS_PLAN = "sans-plan"
#: Un plan R3 existe mais il est incomplet : périmètre inconnu.
PLAN_INCOMPLET = "plan-incomplet"
#: Aucun jalon de gel : pas de digest.
SANS_GEL = "sans-gel"
#: Aucun jalon de verdict exploitable : pas d'avis.
SANS_AVIS = "sans-avis"
#: L'empreinte `diff` manque ou ne porte pas la tête gelée : comparaison
#: de périmètre inconnue (mais l'avis peut rester lié).
PORTEE_INCONNUE = "portee-inconnue"

STATES = (DANS_PERIMETRE, DIFF_CHANGE, HORS_PERIMETRE, SANS_PLAN,
          PLAN_INCOMPLET, SANS_GEL, SANS_AVIS, PORTEE_INCONNUE)

#: Les états où A7 est mesuré (« A7 n'est plus inconnu ») : l'avis est lié au
#: gel, ou le contenu a changé après avis. Le périmètre n'est comparé que si
#: l'avis est lié ; un diff changé après avis est déjà hors portée.
MEASURED = (DANS_PERIMETRE, DIFF_CHANGE, HORS_PERIMETRE)

#: Un chemin du plan couvre un fichier du diff : même règle que
#: `work_footprints.overlaps` (#4173) pour un fichier sous un dossier.
WHOLE_REPOSITORY = "."


def _decoded(value: Any) -> Any:
    """Une preuve JSON lue par psycopg (objet) ou par le pilote psql (texte)."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _items(value: Any) -> list[Any] | None:
    """Une liste JSON lue par psycopg (liste) ou par psql (texte JSON).

    `None` signifie « pas de ligne » : l'inconnue, jamais une liste vide
    inventée. Une valeur d'une autre forme est aussi inconnue.
    """
    decoded = _decoded(value)
    if decoded is None:
        return None
    if isinstance(decoded, (list, tuple)):
        return list(decoded)
    return None


def _sha(value: Any) -> str:
    return str(value or "").strip().lower()


def covers(scope: str, path: str) -> bool:
    """Le `scope` du plan couvre-t-il ce chemin du diff ?

    Même règle que `work_footprints.overlaps` : un chemin égal, ou un fichier
    sous un dossier du périmètre. Le marqueur `.` (dépôt entier) couvre tout.
    """
    scope = str(scope or "").strip()
    path = str(path or "").strip()
    if not scope or not path:
        return False
    return (scope == WHOLE_REPOSITORY or path == scope
            or path.startswith(scope + "/"))


def paths_outside(plan: Mapping[str, Any] | Any,
                  paths: Iterable[Any]) -> list[str]:
    """Les chemins du diff que le `scope` du plan ne couvre pas, triés.

    Une liste vide est une mesure réelle : le diff reste dans le périmètre.
    Un plan incomplet ne devrait pas être passé ici ; il ne couvre rien.
    """
    plan = _decoded(plan)
    scope = []
    if isinstance(plan, Mapping) and not reproduction_plan.validate(plan):
        scope = [str(path) for path in plan.get("scope") or ()]
    outside = []
    for value in paths or ():
        path = str(value or "").strip()
        if path and not any(covers(item, path) for item in scope):
            outside.append(path)
    return sorted(set(outside))


def latest_verdicts(value: Any) -> list[Mapping[str, Any]]:
    """Les verdicts fournis par le lecteur SQL — déjà le dernier de chaque
    relecteur — et exploitables (SHA non vide)."""
    found = []
    for entry in _items(value) or ():
        if not isinstance(entry, Mapping):
            continue
        if not _sha(entry.get("sha")):
            continue
        found.append(entry)
    return found


def facts(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """Les faits A7 d'un lot, chacun `None` quand sa pièce manque.

    Le dernier gel, le dernier plan et les derniers verdicts par relecteur
    sont lus jusqu'à l'instant du relevé. `tied` est l'avis lié à la tête
    gelée (le digest), `granted` ce même avis quand aucun refus n'en fait
    partie (tous `ok`) ; `outside` la sortie du `scope` du plan. Les deux se
    mesurent séparément : un lot sans plan peut avoir un avis lié, mais son
    périmètre reste inconnu (`lots_sans_plan`). L'état suit la première pièce
    manquante, pour que le rapport dise *pourquoi* A7 est inconnu.
    """
    if not isinstance(row, Mapping):
        row = {}
    plan = _decoded(row.get("plan"))
    plan_complete = (plan is not None
                     and reproduction_plan.is_complete(plan))
    freeze = _sha(row.get("freeze_sha"))
    verdicts = latest_verdicts(row.get("verdicts"))
    tied = None
    if freeze and verdicts:
        tied = not any(_sha(entry.get("sha")) != freeze for entry in verdicts)
    # #10424 : un verdict `blocked` lié au gel reste lié, mais n'autorise rien.
    granted = None if tied is None else bool(
        tied and all(str(entry.get("verdict") or "").strip().lower() == "ok"
                     for entry in verdicts))
    paths = _items(row.get("diff_paths"))
    heads = [_sha(head) for head in (_items(row.get("diff_heads")) or ())
             if _sha(head)]
    scope_known = bool(plan_complete and freeze and verdicts
                       and paths is not None and heads == [freeze])
    outside = bool(paths_outside(plan, paths)) if scope_known else None
    if plan is None:
        state = SANS_PLAN
    elif not plan_complete:
        state = PLAN_INCOMPLET
    elif not freeze:
        state = SANS_GEL
    elif not verdicts:
        state = SANS_AVIS
    elif tied is False:
        state = DIFF_CHANGE
    elif not scope_known:
        state = PORTEE_INCONNUE
    elif outside:
        state = HORS_PERIMETRE
    else:
        state = DANS_PERIMETRE
    return {"state": state, "plan_complete": plan_complete, "freeze": freeze,
            "tied": tied, "granted": granted,
            "changed": (None if tied is None else not tied),
            "scope_known": scope_known, "outside": outside}


def classify(row: Mapping[str, Any] | None) -> str:
    """L'état A7 d'un lot (la première pièce manquante, sinon le constat)."""
    return facts(row)["state"]


def counts(rows: Sequence[Mapping[str, Any]] | None,
           total: int | None = None) -> dict[str, Any] | None:
    """Les compteurs A7 sur une ligne par lot de défaut de la cohorte.

    Une lecture partielle (`total` différent du nombre de lignes) reste
    inconnue : `None`, jamais un zéro. Le dénominateur est la cohorte, pas la
    seule liste des lots lisibles.
    """
    rows = list(rows or ())
    if total is not None and int(total) != len(rows):
        return None
    found = [facts(row) for row in rows]
    tally = Counter(entry["state"] for entry in found)
    return {
        "lots": len(rows),
        "lots_a7_lus": sum(tally[state] for state in MEASURED),
        "gestes_avec_digest": sum(1 for entry in found
                                  if entry["granted"] is True),
        # #10424 : même population que `diffs_changes_apres_avis`, y compris
        # les lots sans plan ou au plan incomplet dont le diff a changé.
        "gestes_hors_scope": sum(1 for entry in found
                                 if entry["changed"] is True
                                 or entry["state"] == HORS_PERIMETRE),
        "diffs_changes_apres_avis": sum(1 for entry in found
                                         if entry["changed"] is True),
        "diffs_hors_perimetre": tally[HORS_PERIMETRE],
        "lots_sans_plan": tally[SANS_PLAN],
        "plans_incomplets": tally[PLAN_INCOMPLET],
        "lots_sans_gel": tally[SANS_GEL],
        "lots_sans_avis": tally[SANS_AVIS],
        "portees_inconnues": tally[PORTEE_INCONNUE],
    }
