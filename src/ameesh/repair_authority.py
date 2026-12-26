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
  `scope` du plan, ni par le fichier de son témoin négatif.

#11146 (bilan #7771 : 94 % hors portée) distingue un plan trop étroit d'un
vrai débordement. Le fichier du témoin que le plan nomme est couvert : le
plan l'a déclaré, et 18 des 44 lots hors portée du 25/12 ne sortaient que
par lui. Au gel, `scope_reminder` compare l'empreinte `diff` de la tête
gelée au `scope` et donne à l'auteur la commande d'un nouveau dépôt daté,
sans retenir le gel. Le rapport mesure la part hors portée deux fois : avec
le plan déposé au plus tard au gel (`..._au_gel`, avant mise à jour) et avec
le dernier plan (après) ; `plans_elargis_apres_gel` compte les plans trop
étroits ainsi corrigés, `diffs_hors_perimetre` ce qui déborde encore.

Les deux mesures sont indépendantes : un avis peut être lié au gel et le diff
hors du périmètre ; un lot sans plan garde donc un `gestes_avec_digest`
mesuré, mais son périmètre reste inconnu. Un refus n'autorise rien : seul un
lot dont tous les derniers verdicts liés au gel sont `ok` compte dans
`gestes_avec_digest` (#10424). `gestes_hors_scope` compte la même population
que `diffs_changes_apres_avis` plus `diffs_hors_perimetre`, plan ou non.

Un lot **sans plan complet** reste inconnu (`sans-plan`, `plan-incomplet`),
jamais zéro : rien ne dit quel périmètre était autorisé. Depuis #11145, le
dernier plan R3 n'est complet qu'avec sa preuve A8 probante pour le gel
courant (`reproduction_plan.is_complete(plan, proof, freeze_sha)`) : une
preuve absente, périmée ou non probante laisse le plan incomplet et A7
inconnu, sans retenir aucun geste. La mesure « au gel » (#11146, avant mise à
jour) garde la complétude de schéma du plan déposé au plus tard au gel : la
preuve A8 se joue après le gel et ne conditionne pas ce constat. Un lot sans
gel, sans avis, ou dont l'empreinte `diff` n'est pas celle de la tête gelée
reste également inconnu pour la mesure concernée.

Aucune écriture, aucune admission, aucune réparation automatique, aucune
condition de porte : ce module est un lecteur de la tranche 1 (observation
seule, #222968 a). Il ne remplace ni la revue ni ses gardes.
"""
from __future__ import annotations

import json
import shlex
import sys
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


def witness_file(plan: Mapping[str, Any] | Any) -> str:
    """Le fichier du témoin négatif d'un plan (`tests/x.py`), vide sinon."""
    plan = _decoded(plan)
    witness = plan.get("negative_witness") if isinstance(plan, Mapping) else None
    test = witness.get("test") if isinstance(witness, Mapping) else None
    return str(test or "").split("::", 1)[0].strip()


def paths_outside(plan: Mapping[str, Any] | Any,
                  paths: Iterable[Any]) -> list[str]:
    """Les chemins du diff que le plan ne couvre pas, triés.

    Le plan couvre son `scope` et le fichier de son témoin négatif (#11146).
    Une liste vide est une mesure réelle : le diff reste dans le périmètre.
    Un plan incomplet ne devrait pas être passé ici ; il ne couvre rien.
    """
    plan = _decoded(plan)
    scope = []
    if isinstance(plan, Mapping) and not reproduction_plan.validate(plan):
        scope = [str(path) for path in plan.get("scope") or ()]
        scope.append(witness_file(plan))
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
    proof = _decoded(row.get("proof"))
    freeze = _sha(row.get("freeze_sha"))
    plan_schema = (plan is not None and not reproduction_plan.validate(plan))
    # #11145 : la complétude R3 exige la preuve A8 probante pour le gel
    # courant ; un plan seul ou une preuve d'un autre gel ne suffit pas.
    plan_complete = bool(plan_schema and freeze
                         and reproduction_plan.is_complete(plan, proof, freeze))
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
    diff_known = bool(freeze and verdicts and paths is not None
                      and heads == [freeze])
    scope_known = bool(plan_complete and diff_known)
    outside = bool(paths_outside(plan, paths)) if scope_known else None
    state = _state(plan, plan_schema, plan_complete, freeze, verdicts, tied,
                   scope_known, outside)
    # #11146 : le même constat avec le plan déposé au plus tard au gel (avant
    # mise à jour). Une ligne sans cette colonne la laisse inconnue. La mesure
    # « au gel » ne demande que le schéma du plan : la preuve A8 se joue après
    # le gel et ne doit pas effacer ce qu'on mesurait avant la mise à jour.
    before = _decoded(row.get("plan_at_freeze"))
    before_schema = (before is not None
                     and not reproduction_plan.validate(before))
    before_known = bool(before_schema and diff_known)
    before_outside = (bool(paths_outside(before, paths)) if before_known
                      else None)
    state_at_freeze = (_state(before, before_schema, before_schema, freeze,
                              verdicts, tied, before_known, before_outside)
                       if "plan_at_freeze" in row else None)
    return {"state": state, "plan_complete": plan_complete, "freeze": freeze,
            "tied": tied, "granted": granted,
            "changed": (None if tied is None else not tied),
            "scope_known": scope_known, "outside": outside,
            "state_at_freeze": state_at_freeze}


def _state(plan: Any, plan_schema: bool, plan_complete: bool, freeze: str,
           verdicts: list, tied: bool | None, scope_known: bool,
           outside: bool | None) -> str:
    """La première pièce manquante, sinon le constat."""
    if plan is None:
        state = SANS_PLAN
    elif not plan_schema:
        state = PLAN_INCOMPLET
    elif not freeze:
        state = SANS_GEL
    elif not plan_complete:
        # plan lisible mais preuve A8 absente, périmée ou non probante pour
        # ce gel : le plan R3 n'est pas complet, le périmètre reste inconnu.
        state = PLAN_INCOMPLET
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
    return state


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
    before = Counter(entry["state_at_freeze"] for entry in found)
    measured = sum(tally[state] for state in MEASURED)
    measured_before = sum(before[state] for state in MEASURED)
    hors_scope = sum(1 for entry in found
                     if entry["changed"] is True
                     or entry["state"] == HORS_PERIMETRE)
    hors_scope_before = sum(1 for entry in found
                            if entry["changed"] is True
                            or entry["state_at_freeze"] == HORS_PERIMETRE)
    return {
        "lots": len(rows),
        "lots_a7_lus": measured,
        "gestes_avec_digest": sum(1 for entry in found
                                  if entry["granted"] is True),
        # #10424 : même population que `diffs_changes_apres_avis`, y compris
        # les lots sans plan ou au plan incomplet dont le diff a changé.
        "gestes_hors_scope": hors_scope,
        "diffs_changes_apres_avis": sum(1 for entry in found
                                         if entry["changed"] is True),
        "diffs_hors_perimetre": tally[HORS_PERIMETRE],
        "lots_sans_plan": tally[SANS_PLAN],
        "plans_incomplets": tally[PLAN_INCOMPLET],
        "lots_sans_gel": tally[SANS_GEL],
        "lots_sans_avis": tally[SANS_AVIS],
        "portees_inconnues": tally[PORTEE_INCONNUE],
        # la part du bilan #7771 : diff changé après avis ou hors du plan,
        # sur les lots où A7 est lu (au plus 100 %).
        "hors_portee_pct": _pct(tally[DIFF_CHANGE] + tally[HORS_PERIMETRE],
                                measured),
        # #11146 : avant mise à jour, avec le plan déposé au plus tard au gel.
        "lots_a7_lus_au_gel": measured_before,
        "diffs_hors_perimetre_au_gel": before[HORS_PERIMETRE],
        "gestes_hors_scope_au_gel": hors_scope_before,
        "hors_portee_pct_au_gel": _pct(
            before[DIFF_CHANGE] + before[HORS_PERIMETRE], measured_before),
        "plans_elargis_apres_gel": sum(
            1 for entry in found
            if entry["state_at_freeze"] == HORS_PERIMETRE
            and entry["state"] == DANS_PERIMETRE),
    }


def _pct(part: int, whole: int) -> float | None:
    """La part hors portée des lots où A7 est lu ; inconnue sans lot lu."""
    return round(100.0 * part / whole, 1) if whole else None


def scope_reminder(db, lot: int, sha: str) -> str:
    """#11146 : au gel d'un lot de défaut, les chemins du diff de la tête
    gelée hors du plan R3, avec la commande d'un nouveau dépôt daté qui les
    couvre ; vide sinon.

    Un plan trop étroit se corrige par l'auteur ; un vrai débordement reste
    compté hors portée. Jamais un refus ni une erreur du gel : une lecture
    impossible, un lot sans plan R3 lisible ou une empreinte `diff` d'une
    autre tête ne disent rien.
    """
    try:
        ident = int(lot)
        head = _sha(sha)
        from . import storage, work
        item = work.get(db, ident)
        if not head or not item or item.get("type") != "bug":
            return ""
        plan = _decoded(reproduction_plan.latest_for(db, [ident]).get(ident))
        # #11145/#11146 : le rappel de périmètre lit le plan R3 au schéma
        # complet, avant toute preuve A8 (qui se joue après le gel).
        if reproduction_plan.validate(plan):
            return ""
        paths = []
        for line in storage.of(db).work_footprints.for_items([ident]) or ():
            if str(line.get("source") or "") != "diff":
                continue
            if _sha(line.get("head")) != head:
                return ""
            paths.append(str(line.get("path") or ""))
        outside = paths_outside(plan, paths)
        if not outside:
            return ""
        scope = list(plan["scope"])
        for path in outside:
            try:
                scope.append(reproduction_plan._path(path))
            except reproduction_plan.ReproductionPlanError:
                continue
        witness = plan["negative_witness"]["test"]
        ref = plan["symptom"]["ref"]
        command = "%s %d --symptom-kind %s --witness %s%s %s --head %s" % (
            reproduction_plan.COMMAND, ident, plan["symptom"]["kind"],
            shlex.quote(witness),
            "" if ref == "test:" + witness
            else " --symptom-ref %s" % shlex.quote(ref),
            " ".join("--scope %s" % shlex.quote(path)
                     for path in sorted(set(scope))),
            plan["head"])
    except Exception:  # noqa: BLE001 - un rappel n'est jamais fatal
        return ""
    return ("lot de défaut #%d : le diff gelé sort du périmètre du plan R3 "
            "(%s) ; plan trop étroit : redéposer le plan à jour (A7, non "
            "bloquant) : `%s` ; vrai débordement : rien à faire, il reste "
            "compté hors portée" % (ident, ", ".join(outside), command))


def warn_scope(db, lot: int, sha: str, stream=None) -> str:
    """Affiche `scope_reminder` sur la sortie d'erreur du gel."""
    text = scope_reminder(db, lot, sha)
    if text:
        print("warning: %s" % text, file=stream or sys.stderr)
    return text
