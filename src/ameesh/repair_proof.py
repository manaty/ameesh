# SPDX-License-Identifier: AGPL-3.0-only
"""R4 (étude #6308 révisée par #10381, décisions owner #254265 a et #222968 a).

La **preuve avant/après** liée au plan de reproduction R3 (A8). Sur un lot de
défaut qui porte un plan complet et un gel, `ameesh work repair-proof <lot>`
joue le témoin négatif du plan deux fois :

* **rouge avant** : sur l'arbre de base **enregistré au gel** (le champ
  `base` de la marque de désignation de ce gel, lu en lecture seule par
  `recorded_base`), le fichier du témoin étant pris dans l'arbre gelé — un
  témoin ajouté par le correctif n'existe pas encore sur la base. La base
  est le départ du delta relu (#6365) ; une cible qui a corrigé le défaut
  entre le départ de la branche et le gel peut donner une fausse preuve.
  Base illisible : repli sur `merge-base(<cible>, tête gelée)`, marqué
  « base repliée » ; une telle preuve est **non concluante**, jamais
  probante : ce n'est pas l'arbre que le gel a relu ;
* **vert après** : le même témoin sur l'arbre gelé.

Chaque jeu rend `rouge`, `vert` ou `non-concluant` (chargement impossible,
aucun test exécuté, tout sauté, délai dépassé) ; un non-concluant reste
distinct et n'est jamais converti. La preuve est `probante` seulement sur
rouge avant puis vert après ; `non-probante` si le témoin est déjà vert
avant ; `rouge-apres` si le témoin échoue encore sur l'arbre gelé.

La preuve est écrite dans `work_item_events.evidence` (#10147), sous le schéma
`ameesh-repair-proof/1`, avec la tête gelée, la base et le digest du plan
qu'elle prouve. Le lecteur (`classify`) la dit **périmée** quand le lot a été
regelé sur une autre tête ou que son plan a changé depuis : l'arbre prouvé
n'est plus l'arbre courant.

**Aucune condition de fusion** : la preuve est une observation. Absente,
périmée ou non concluante, elle est comptée en A8 par `ameesh repair-report`
et ne retient jamais ni gel, ni avis, ni paquet, ni fusion ; aucun module de
porte ne la lit. Le relecteur ne rejoue rien (§3) : il lit la preuve.
Tranche 1 : aucune admission, aucune réparation automatique.

#11145 (A8, décision owner #264433 a) : le plan R3 n'est « complet » qu'avec
cette preuve probante (`reproduction_plan.complete`) ; le gel d'un lot de
défaut rappelle la preuve manquante à l'auteur (`missing_reminder`) ; le
rapport A8 publie en plus la part des lots qui ont un plan et une preuve
probante (`lots_avec_plan`, `part_preuves_probantes_pct`). La preuve reste
une observation : elle ne retient ni gel, ni avis, ni paquet, ni fusion.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from typing import Any

from . import reproduction_plan, storage

SCHEMA = "ameesh-repair-proof/1"
#: préfixe de la note-index ; la preuve structurée est la colonne `evidence`
NOTE_PREFIX = "repair-proof:"

RED = "rouge"
GREEN = "vert"
INCONCLUSIVE = "non-concluant"
RUN_STATES = (RED, GREEN, INCONCLUSIVE)

PROVEN = "probante"
NOT_PROVEN = "non-probante"        # témoin vert avant : il ne prouve rien
RED_AFTER = "rouge-apres"          # le témoin échoue encore sur l'arbre gelé
VERDICTS = (PROVEN, NOT_PROVEN, RED_AFTER, INCONCLUSIVE)
#: lecture seulement : la preuve ne porte plus sur l'arbre ou le plan courant
STALE = "perimee"
ABSENT = "absente"

DEFAULT_TIMEOUT_S = 600
#: les marques de désignation d'un gel (`review-designation:<lot>:<gel>: {…}`)
#: et de continuation, lues ici par leur seul texte : R4 n'importe aucun
#: module de porte. Leur charge JSON porte `base` (#6365).
MARK_PREFIXES = ("review-designation:", "review-designation-continued:")
FALLBACK_REASON = "base repliée"
_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

#: la commande de dépôt de la preuve, rappelée à l'auteur au gel (#11145)
COMMAND = "ameesh work repair-proof"


def command_hint(lot: int | str | None = None) -> str:
    """La commande de preuve A8 pour le lot (ou `<id>`)."""
    return "%s %s" % (COMMAND, lot if lot not in (None, "") else "<id>")

#: le jeu d'un témoin, exécuté dans l'arbre préparé ; il n'écrit que son
#: résultat JSON et ne lit que le nom du témoin.
_RUNNER = r'''
import io, json, sys, unittest
name, out = sys.argv[1], sys.argv[2]
def dump(payload):
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
loader = unittest.TestLoader()
try:
    suite = loader.loadTestsFromName(name)
except Exception as exc:
    dump({"loaded": False, "reason": type(exc).__name__})
    sys.exit(0)
def flat(node):
    for test in node:
        if isinstance(test, unittest.TestSuite):
            yield from flat(test)
        else:
            yield test
if getattr(loader, "errors", None) or any(
        type(t).__name__ in ("_FailedTest", "ModuleImportFailure")
        for t in flat(suite)):
    dump({"loaded": False, "reason": "load-error"})
    sys.exit(0)
result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
dump({"loaded": True, "ran": result.testsRun,
      "failures": len(result.failures), "errors": len(result.errors),
      "skipped": len(result.skipped),
      "unexpected_successes": len(result.unexpectedSuccesses)})
'''


class RepairProofError(ValueError):
    """Une preuve impossible à établir (plan, gel ou arbre manquant)."""


def dotted(witness: str) -> str:
    """`tests/test_x.py::Classe::test` → `tests.test_x.Classe.test`."""
    path, _, rest = witness.partition("::")
    module = path[:-3].replace("/", ".")
    return ".".join([module] + [part for part in rest.split("::") if part])


def run_state(outcome: Mapping[str, Any] | None) -> tuple[str, str]:
    """`(état, motif)` d'un jeu du témoin ; le doute est non concluant."""
    if not isinstance(outcome, Mapping):
        return INCONCLUSIVE, "aucun résultat"
    if outcome.get("timeout"):
        return INCONCLUSIVE, "délai dépassé"
    if not outcome.get("loaded"):
        return INCONCLUSIVE, "témoin non chargé (%s)" % (outcome.get("reason") or "?")
    ran = int(outcome.get("ran") or 0)
    skipped = int(outcome.get("skipped") or 0)
    if ran <= 0 or ran <= skipped:
        return INCONCLUSIVE, "aucun test exécuté"
    bad = (int(outcome.get("failures") or 0) + int(outcome.get("errors") or 0)
           + int(outcome.get("unexpected_successes") or 0))
    return (RED, "%d échec(s)" % bad) if bad else (GREEN, "%d test(s) verts" % ran)


def verdict(before: str, after: str, *, fallback: bool = False) -> str:
    """La preuve d'après les deux jeux : seul rouge puis vert est probant.

    Sur une base repliée (aucune base lisible au gel), la preuve est non
    concluante quels que soient les jeux."""
    if fallback or INCONCLUSIVE in (before, after):
        return INCONCLUSIVE
    if before == GREEN:
        return NOT_PROVEN
    if after == RED:
        return RED_AFTER
    return PROVEN


def _decoded(evidence: Any) -> Any:
    if isinstance(evidence, str):
        try:
            return json.loads(evidence)
        except ValueError:
            return None
    return evidence


def classify(proof: Any, *, freeze_sha: str | None, plan: Any) -> str:
    """L'état A8 d'un lot : verdict de sa dernière preuve, `perimee` si le
    lot a été regelé ou son plan changé depuis, `absente` sans preuve.

    Une preuve illisible est non concluante, jamais probante."""
    proof = _decoded(proof)
    if proof is None:
        return ABSENT
    if not isinstance(proof, Mapping) or proof.get("schema") != SCHEMA \
            or proof.get("verdict") not in VERDICTS:
        return INCONCLUSIVE
    base = proof.get("base") if isinstance(proof.get("base"), Mapping) else {}
    fallback = base.get("fallback") is not False
    current = str(freeze_sha or "").strip().lower()
    proved = str((proof.get("freeze") or {}).get("sha") or "").strip().lower()
    if not current or proved != current:
        return STALE
    plan = _decoded(plan)
    # validation du plan seul (schéma) : la preuve est classée ici, et
    # `reproduction_plan.is_complete(plan, proof=...)` rappellerait `classify`
    # (dépendance circulaire, #11145).
    if reproduction_plan.validate(plan) \
            or reproduction_plan.digest(plan) != proof.get("plan_digest"):
        return STALE
    if fallback:
        # une base repliée (ou non dite) n'est jamais l'arbre du gel
        return INCONCLUSIVE
    return str(proof["verdict"])


def counts(rows: Iterable[Mapping[str, Any]],
           total: int | None = None) -> dict[str, Any] | None:
    """Les compteurs A8 sur des lignes `{proof, freeze_sha, plan}`, une par lot
    de défaut de la cohorte ; une lecture partielle reste inconnue (`None`)."""
    rows = list(rows or ())
    if total is not None and int(total) != len(rows):
        return None
    tally = {state: 0 for state in VERDICTS + (STALE, ABSENT)}
    lots_avec_plan = 0
    probantes_sur_plans = 0
    for row in rows:
        state = classify(row.get("proof"), freeze_sha=row.get("freeze_sha"),
                         plan=row.get("plan"))
        tally[state] += 1
        # #11145 : la part A8 se mesure sur les lots qui portent un plan R3
        # au schéma complet, pas sur la seule cohorte entière ; la preuve
        # probante exige déjà le gel courant et le plan courant.
        if not reproduction_plan.validate(row.get("plan")):
            lots_avec_plan += 1
            if state == PROVEN:
                probantes_sur_plans += 1
    part = (round(100.0 * probantes_sur_plans / lots_avec_plan, 1)
            if lots_avec_plan else None)
    return {"lots": len(rows), "probantes": tally[PROVEN],
            "non_probantes": tally[NOT_PROVEN], "rouges_apres": tally[RED_AFTER],
            "non_concluants": tally[INCONCLUSIVE], "perimees": tally[STALE],
            "sans_preuve": tally[ABSENT], "lots_avec_plan": lots_avec_plan,
            "probantes_sur_plans": probantes_sur_plans,
            "part_preuves_probantes_pct": part}


# -- établir la preuve -------------------------------------------------------

def _git(repo: str, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                          text=True)
    if check and proc.returncode != 0:
        raise RepairProofError("git %s : %s" % (
            args[0], (proc.stderr or "").strip()[:200] or "échec"))
    return (proc.stdout or "").strip()


def play(tree: str, witness: str, *, timeout_s: float,
         python: str | None = None) -> dict[str, Any]:
    """Joue le témoin dans `tree` ; rend le résultat brut du jeu."""
    with tempfile.TemporaryDirectory(prefix="repair-proof-run-") as scratch:
        runner = os.path.join(scratch, "runner.py")
        out = os.path.join(scratch, "result.json")
        with open(runner, "w", encoding="utf-8") as fh:
            fh.write(_RUNNER)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [os.path.join(tree, "src"), tree]
            + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
        try:
            subprocess.run([python or sys.executable, runner, dotted(witness), out],
                           cwd=tree, env=env, capture_output=True,
                           timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return {"timeout": True}
        try:
            with open(out, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"loaded": False, "reason": "no-result"}


def establish(repo: str, *, witness: str, base: str, frozen: str,
              timeout_s: float = DEFAULT_TIMEOUT_S, player=play) -> dict[str, Any]:
    """Prépare l'arbre de base (témoin pris dans l'arbre gelé) et l'arbre
    gelé dans des worktrees détachés, y joue le témoin, puis les retire."""
    path = witness.split("::", 1)[0]
    scratch = tempfile.mkdtemp(prefix="repair-proof-")
    trees = {"before": os.path.join(scratch, "before"),
             "after": os.path.join(scratch, "after")}
    added = []
    try:
        for key, commit in (("before", base), ("after", frozen)):
            _git(repo, "worktree", "add", "--detach", "--quiet", trees[key], commit)
            added.append(trees[key])
        content = subprocess.run(["git", "-C", repo, "show", "%s:%s" % (frozen, path)],
                                 capture_output=True)
        if content.returncode != 0:
            raise RepairProofError("témoin %s absent de l'arbre gelé %s"
                                   % (path, frozen[:12]))
        target = os.path.join(trees["before"], path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(content.stdout)
        runs = {}
        for key in ("before", "after"):
            raw = player(trees[key], witness, timeout_s=timeout_s)
            state, reason = run_state(raw)
            runs[key] = {"state": state, "reason": reason,
                         "result": {k: raw.get(k) for k in (
                             "loaded", "ran", "failures", "errors", "skipped",
                             "unexpected_successes", "timeout") if k in raw}}
        return runs
    finally:
        for tree in added:
            _git(repo, "worktree", "remove", "--force", tree, check=False)
        shutil.rmtree(scratch, ignore_errors=True)


def build_proof(*, lot: int, plan: Mapping[str, Any], freeze: Mapping[str, Any],
                base: str, base_source: str, fallback: bool,
                runs: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    before = runs["before"]["state"]
    after = runs["after"]["state"]
    return {
        "schema": SCHEMA,
        "lot": int(lot),
        "plan_digest": reproduction_plan.digest(plan),
        "witness": plan["negative_witness"]["test"],
        "freeze": {"id": int(freeze.get("id") or 0),
                   "sha": str(freeze.get("sha") or "").lower()},
        "base": {"sha": base.lower(), "source": base_source,
                 "fallback": bool(fallback)},
        "before": dict(runs["before"]),
        "after": dict(runs["after"]),
        "verdict": verdict(before, after, fallback=fallback),
        "python": "%d.%d.%d" % sys.version_info[:3],
    }


def note_for(proof: Mapping[str, Any]) -> str:
    return "%s%s (gel %s, base %s%s)" % (
        NOTE_PREFIX, proof["verdict"], proof["freeze"]["sha"][:12],
        proof["base"]["sha"][:12],
        ", " + FALLBACK_REASON if proof["base"].get("fallback") else "")


def recorded_base(db, lot: int, freeze_id: int) -> str | None:
    """La base enregistrée au gel `freeze_id` du lot, ou None si illisible.

    Lecture seule des marques de désignation de **ce** gel (la plus récente
    décide), par leur texte : `target_tip` (#10413, la pointe de la cible
    figée par la première marque du gel, `frozen_target_tip`), sinon `base`,
    sinon `risk_trace.base` (le début du delta, marques antérieures). Seul un
    commit complet est une base ; une marque illisible ne fournit rien."""
    from . import review_designation_pg
    tip = review_designation_pg.frozen_target_tip(db, lot, freeze_id)
    if tip:
        return tip
    patterns = ["%s%d:%d:%%" % (prefix, int(lot), int(freeze_id))
                for prefix in MARK_PREFIXES]
    rows = db.query(
        "SELECT note FROM work_item_events WHERE work_item_id = %s"
        " AND (note LIKE %s OR note LIKE %s) ORDER BY id DESC",
        (int(lot), patterns[0], patterns[1]))
    for row in rows or ():
        _, separator, payload = str(row.get("note") or "").partition(": ")
        if not separator:
            continue
        try:
            mark = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(mark, Mapping):
            continue
        trace = mark.get("risk_trace") if isinstance(mark.get("risk_trace"),
                                                     Mapping) else {}
        for value in (mark.get("base"), trace.get("base")):
            text = str(value or "").strip().lower()
            if _FULL_SHA.fullmatch(text):
                return text
    return None


def latest_for(db, lot: int) -> Any:
    rows = db.query(
        "SELECT evidence FROM work_item_events WHERE work_item_id = %s"
        " AND evidence IS NOT NULL AND evidence->>'schema' = %s"
        " ORDER BY id DESC LIMIT 1", (int(lot), SCHEMA))
    return _decoded(rows[0]["evidence"]) if rows else None


def latest_for_ids(db, ids: Iterable[int]) -> dict[int, Any]:
    """La dernière preuve de chaque lot, `{lot: evidence}` en une lecture."""
    idents = sorted({int(ident) for ident in ids})
    if not idents:
        return {}
    rows = db.query(
        """
        SELECT DISTINCT ON (e.work_item_id)
               e.work_item_id, e.evidence
          FROM work_item_events e
         WHERE e.work_item_id = ANY(string_to_array(%s, ',')::bigint[])
           AND e.evidence IS NOT NULL
           AND e.evidence->>'schema' = %s
         ORDER BY e.work_item_id, e.id DESC
        """,
        (",".join(str(ident) for ident in idents), SCHEMA),
    )
    return {int(row["work_item_id"]): _decoded(row.get("evidence"))
            for row in rows or ()}


def _latest_freeze(db, lot: int) -> dict[str, Any] | None:
    from . import plan_git
    row = plan_git.latest_freeze(storage.of(db).work.milestones(int(lot), None) or [])
    if not row or not plan_git.full_commit_id(row.get("sha")):
        return None
    return {"id": int(row["id"]), "sha": plan_git.full_commit_id(row["sha"])}


def latest_freeze(db, lot: int) -> dict[str, Any] | None:
    """Le dernier gel complet du lot (`{id, sha}`), ou None."""
    return _latest_freeze(db, lot)


def missing_reminder(db, lot: int,
                     item: Mapping[str, Any] | None = None) -> str:
    """Le rappel de preuve A8 manquante pour un lot de défaut gelé.

    Vide si le lot n'est pas un défaut, s'il n'a pas de plan R3 complet (le
    rappel du plan appartient à `reproduction_plan`) ou s'il n'est pas encore
    gelé (aucune preuve n'est alors possible). Un gel sans preuve probante
    pour le plan courant nomme `ameesh work repair-proof <lot>`, sans jamais
    retenir le gel ni rien bloquer ; une lecture impossible ne rappelle rien.
    """
    try:
        ident = int(lot)
        if item is None or "type" not in item:
            from . import work
            item = work.get(db, ident)
        if not item or item.get("type") != "bug":
            return ""
        plan = _decoded(reproduction_plan.latest_for(db, [ident]).get(ident))
        if reproduction_plan.validate(plan):
            return ""
        freeze = latest_freeze(db, ident)
        if freeze is None:
            return ""
        proof = latest_for(db, ident)
        if reproduction_plan.complete(plan, proof, freeze["sha"]):
            return ""
    except Exception:  # noqa: BLE001 - un rappel n'est jamais fatal
        return ""
    return ("lot de défaut #%d sans preuve A8 probante (rouge sur la base puis "
            "vert sur le gel %s, observation non bloquante) : `%s`"
            % (ident, freeze["sha"][:12], command_hint(ident)))


def add_parser(sub, func):
    p = sub.add_parser(
        "repair-proof",
        help=("jouer le témoin du plan de reproduction avant/après sur un lot "
              "de défaut gelé et déposer la preuve A8 (observation seule, R4 "
              "de l'étude #6308)"),
        epilog="Rouge sur l'arbre de base, vert sur l'arbre gelé : probante. "
               "Absente, périmée ou non concluante, la preuve ne retient ni "
               "gel, ni avis, ni paquet, ni fusion ; `ameesh repair-report` "
               "la compte en A8.")
    p.add_argument("id", type=int)
    p.add_argument("--repo", default=".",
                   help="le dépôt où lire les arbres (défaut : répertoire courant)")
    p.add_argument("--remote", default="origin",
                   help="le dépôt distant de la cible, pour le seul repli "
                        "(base illisible au gel : preuve non concluante)")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                   metavar="S", help="délai par jeu du témoin")
    p.add_argument("--json", action="store_true")
    p.add_argument("--actor", default="")
    p.set_defaults(func=func)
    return p


def run(cfg, db, args, *, player=play) -> int:
    from . import work

    item = work.get(db, args.id)
    if item is None:
        raise RepairProofError("lot %s introuvable" % args.id)
    if item.get("type") != "bug":
        raise RepairProofError(
            "lot #%s: type %r — la preuve A8 porte sur un lot de défaut "
            "(`type=bug`)" % (args.id, item.get("type")))
    plan = _decoded(reproduction_plan.latest_for(db, [args.id]).get(int(args.id)))
    if reproduction_plan.validate(plan):
        raise RepairProofError(
            "lot #%s: aucun plan de reproduction complet — `ameesh work "
            "reproduction-plan` d'abord (la preuve joue son témoin)" % args.id)
    freeze = _latest_freeze(db, args.id)
    if freeze is None:
        raise RepairProofError("lot #%s: aucun gel — la preuve porte sur "
                               "l'arbre gelé" % args.id)
    repo = os.path.abspath(args.repo)
    base = recorded_base(db, int(args.id), freeze["id"])
    fallback = base is None
    if fallback:
        target = (item.get("branch_target") or "main").strip() or "main"
        ref = "%s/%s" % (args.remote, target)
        base = _git(repo, "merge-base", ref, freeze["sha"])
        source = "repli:merge-base:" + ref
    else:
        source = "gel:%d" % freeze["id"]
    runs = establish(repo, witness=plan["negative_witness"]["test"], base=base,
                     frozen=freeze["sha"], timeout_s=args.timeout, player=player)
    proof = build_proof(lot=int(args.id), plan=plan, freeze=freeze, base=base,
                        base_source=source, fallback=fallback, runs=runs)
    storage.of(db).work.note_evidence(
        int(args.id), str(item.get("state") or ""), note_for(proof),
        args.actor or "", proof)
    if args.json:
        print(json.dumps(proof, ensure_ascii=False, indent=2))
        return 0
    print("lot #%d: preuve %s (gel %s, base %s%s)" % (
        args.id, proof["verdict"], freeze["sha"][:12], base[:12],
        " — " + FALLBACK_REASON + ", non concluante" if fallback else ""))
    for key, label in (("before", "avant"), ("after", "après")):
        print("  %-5s : %s — %s" % (label, runs[key]["state"], runs[key]["reason"]))
    print("  témoin : %s" % proof["witness"])
    return 0
