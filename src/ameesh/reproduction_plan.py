# SPDX-License-Identifier: AGPL-3.0-only
"""R3 (étude #6308 révisée par #10381, décisions owner #254265 a et #222968 a).

Un **plan de reproduction structuré** est déposé sur un lot de défaut par
`ameesh work reproduction-plan <lot>` : symptôme, témoin négatif (test),
périmètre (fichiers) et tête. Il ne contient **aucun texte libre** : chaque
champ a une forme bornée et vérifiée, et le plan entier est refusé s'il est
incomplet.

Le plan est une **observation**, jamais une autorisation ni une condition de
porte : il ne débloque ni ne retient un gel, un avis, un paquet ou une
fusion. La tranche 1 de l'étude (#222968 a) reste en observation seule :
aucune admission, aucune réparation automatique, aucun `repair_execution.py`.

Le plan est écrit dans `work_item_events.evidence` (la preuve structurée déjà
introduite par #10147), pas dans une note libre : la note n'est qu'un index
`reproduction-plan:<digest>`. Un lecteur ne retient que le dernier événement
portant le schéma `ameesh-reproduction-plan/1` ; un plan incomplet est compté
à part et n'est **jamais** converti en plan valide.

Deux lecteurs le consomment :

* `ameesh repair-report` publie la couverture A6 : lots de défaut créés dans
  la fenêtre qui portent un plan complet, sur le total de ces lots ;
* `ameesh debit` rappelle, sans jamais bloquer (`--check` inchangé, aucun
  ajout aux attentes), les lots de défaut ouverts qui n'ont pas de plan
  complet. Un seul rappel par lot.

Le dépôt se fait sur un lot `type='bug'` uniquement ; un lot d'évolution est
refusé avant toute écriture.

#11145 (A8) : la complétude du plan R3 exige désormais la preuve R4
(`repair_proof`) — rouge sur l'arbre de base puis vert sur l'arbre gelé — pour
le **gel courant** et le plan courant. `is_complete(evidence, proof,
freeze_sha)` et `complete(...)` l'exigent ; le gel `freeze_sha` est obligatoire
et jamais déduit de la preuve elle-même (un regel ne peut pas passer pour
courant). `validate(evidence)` seul garde la validation du schéma du plan là
où elle est nécessaire (dépôt, couverture A6, classement d'une preuve). Le
rappel d'un lot gelé nomme `ameesh work repair-proof` quand la preuve manque,
sans jamais retenir le gel, un avis, un paquet ou une fusion (canon §3,
observation seule).
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterable, Mapping
from typing import Any

from . import storage

SCHEMA = "ameesh-reproduction-plan/1"
#: préfixe de la note-index ; la preuve structurée est la colonne `evidence`
NOTE_PREFIX = "reproduction-plan:"
#: la sortie du témoin négatif : rouge sur la tête, vert après le correctif
WITNESS_EXPECTATION = "fail-before-pass-after"

#: les symptômes nommés par la commande ; aucun texte libre n'entre dans le
#: plan, un cas non nommé reste une évolution de schéma, pas une chaîne libre.
KINDS = ("crash", "error", "wrong-result", "timeout", "regression",
         "missing", "performance", "security")

MAX_SCOPE = 200
MAX_PATH = 300
MAX_REF = 200
#: 40 hexadécimaux (SHA-1) ou 64 (SHA-256), jamais une ref symbolique
_HEAD_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
#: un composant de chemin de dépôt, relatif et sans joker
_PATH_PART = r"[A-Za-z0-9_.-]+"
_PATH_RE = re.compile(r"(?:%s/)*%s\Z" % (_PATH_PART, _PATH_PART))
#: un nœud de test unittest : `tests/test_x.py` ou `tests/test_x.py::Classe::test`
_TEST_PATH = r"tests/(?:%s/)*%s\.py" % (_PATH_PART, _PATH_PART)
_TEST_RE = re.compile(_TEST_PATH + r"(?:::[A-Za-z0-9_]+){0,8}\Z")
#: une référence de symptôme structurée, jamais une phrase
_TEST_REF_RE = re.compile(r"test:" + _TEST_PATH + r"(?:::[A-Za-z0-9_]+){0,8}\Z")
_KEY_REF_RE = re.compile(r"(?:alert|signal):[A-Za-z0-9][A-Za-z0-9_.:/#-]{0,199}\Z")
_ISSUE_REF_RE = re.compile(r"issue:#[1-9][0-9]{0,9}\Z")


class ReproductionPlanError(ValueError):
    """Un plan refusé, avec les champs fautifs ; aucun texte n'y est recopié."""


def canonical(plan: Mapping[str, Any]) -> str:
    """La forme canonique du plan (digest stable, ordre des clés fixe)."""
    return json.dumps(dict(plan), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def digest(plan: Mapping[str, Any]) -> str:
    """Le digest court qui indexe la note ; la preuve reste la colonne JSON."""
    return hashlib.sha256(canonical(plan).encode("utf-8")).hexdigest()[:12]


def _decoded(evidence: Any) -> Any:
    """Une preuve JSON lue par psycopg (dict) ou par le pilote psql (str)."""
    if isinstance(evidence, str):
        try:
            return json.loads(evidence)
        except ValueError:
            return None
    return evidence


def _path(value: Any) -> str:
    if not isinstance(value, str):
        raise ReproductionPlanError("scope: un chemin texte est requis")
    text = value.strip()
    if text.startswith("./"):
        text = text[2:]
    if not text or len(text) > MAX_PATH:
        raise ReproductionPlanError(
            "scope: un chemin relatif de 1 à %d caractères est requis" % MAX_PATH)
    if text.startswith("/") or "\\" in text or any(ch in text for ch in "*?[]"):
        raise ReproductionPlanError(
            "scope: chemin relatif au dépôt attendu, sans joker ni absolu : %r"
            % text)
    if not _PATH_RE.fullmatch(text):
        raise ReproductionPlanError("scope: chemin relatif invalide : %r" % text)
    parts = text.split("/")
    if any(part in (".", "..") for part in parts):
        raise ReproductionPlanError("scope: chemin hors du dépôt refusé : %r" % text)
    return text


def _test(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > MAX_PATH or not _TEST_RE.fullmatch(text):
        raise ReproductionPlanError(
            "témoin négatif: un nœud de test sous tests/ est requis "
            "(tests/test_x.py ou tests/test_x.py::Classe::test)")
    path = text.split("::", 1)[0]
    if any(part in (".", "..") for part in path.split("/")):
        raise ReproductionPlanError(
            "témoin négatif: chemin de test hors du dépôt refusé : %r" % text)
    return text


def _ref(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > MAX_REF:
        raise ReproductionPlanError(
            "symptôme: référence structurée requise (test:<nœud>, alert:<clé>, "
            "signal:<clé> ou issue:#N), jamais un texte libre")
    if _TEST_REF_RE.fullmatch(text):
        _test(text[len("test:"):])
        return text
    if _KEY_REF_RE.fullmatch(text) or _ISSUE_REF_RE.fullmatch(text):
        return text
    raise ReproductionPlanError(
        "symptôme: référence structurée requise (test:<nœud>, alert:<clé>, "
        "signal:<clé> ou issue:#N), jamais un texte libre")


def _head(value: Any) -> str:
    text = value.strip().lower() if isinstance(value, str) else ""
    if not text or not _HEAD_RE.fullmatch(text):
        raise ReproductionPlanError(
            "tête: un commit complet de 40 ou 64 hexadécimaux est requis, "
            "jamais une ref symbolique")
    return text


def build_plan(*, lot: int, symptom_kind: str, witness: str, scope: Iterable[str],
               head: str, symptom_ref: str | None = None) -> dict[str, Any]:
    """Construit et valide le plan ; lève `ReproductionPlanError` s'il manque
    un champ ou si une forme est libre.

    `symptom_ref` a un défaut structuré (`test:<témoin>`) : le plan reste
    complet sans ajouter de texte à la main.
    """
    if isinstance(lot, bool) or not isinstance(lot, int) or lot <= 0:
        raise ReproductionPlanError("lot: un identifiant de lot positif est requis")
    if symptom_kind not in KINDS:
        raise ReproductionPlanError(
            "symptôme: type %r inconnu (attendu : %s)"
            % (symptom_kind, ", ".join(KINDS)))
    test = _test(witness)
    paths: list[str] = []
    for value in scope:
        path = _path(value)
        if path not in paths:
            paths.append(path)
    if not paths:
        raise ReproductionPlanError("périmètre: au moins un fichier est requis")
    if len(paths) > MAX_SCOPE:
        raise ReproductionPlanError(
            "périmètre: au plus %d fichiers" % MAX_SCOPE)
    ref = _ref(symptom_ref if symptom_ref is not None else "test:" + test)
    plan = {
        "schema": SCHEMA,
        "lot": lot,
        "symptom": {"kind": symptom_kind, "ref": ref},
        "negative_witness": {"test": test, "expect": WITNESS_EXPECTATION},
        "scope": sorted(paths),
        "head": _head(head),
    }
    errors = validate(plan)
    if errors:
        raise ReproductionPlanError("; ".join(errors))
    return plan


#: sentinelle : aucun contexte de preuve fourni, validation du plan seul
_NO_PROOF = object()


def _proof_errors(evidence: Any, proof: Any,
                  freeze_sha: str | None) -> list[str]:
    """Les erreurs de preuve R4 d'un plan R3 : seule une preuve probante
    (rouge sur la base puis vert sur le gel) rend le plan complet.

    Import différé de `repair_proof` : `repair_proof.classify` valide le plan
    par le schéma seul (`validate` sans preuve), ce qui casse la dépendance
    circulaire entre les deux modules.
    """
    from . import repair_proof
    current = str(freeze_sha or "").strip().lower()
    if not current:
        # le gel courant est un contexte de l'appelant, jamais celui que la
        # preuve se déclare : accepter son propre gel masquerait un regel.
        return ["preuve: gel courant requis (un gel explicite, jamais celui "
                "de la preuve)"]
    raw = _decoded(proof)
    plan = _decoded(evidence)
    state = repair_proof.classify(raw, freeze_sha=current, plan=plan)
    if state == repair_proof.PROVEN:
        return []
    if state == repair_proof.ABSENT:
        return ["preuve: absente (rouge sur l'arbre de base puis vert sur "
                "l'arbre gelé requis)"]
    if state == repair_proof.STALE:
        return ["preuve: périmée (gel ou plan changé depuis la preuve)"]
    if state == repair_proof.NOT_PROVEN:
        return ["preuve: non probante (témoin vert avant le correctif)"]
    if state == repair_proof.RED_AFTER:
        return ["preuve: rouge après (le témoin échoue sur l'arbre gelé)"]
    if state == repair_proof.INCONCLUSIVE:
        return ["preuve: non concluante (jeux impossibles ou base repliée)"]
    return ["preuve: %s" % state]


def validate(evidence: Any, proof: Any = _NO_PROOF,
             freeze_sha: str | None = None) -> list[str]:
    """Les erreurs du plan, vide s'il est complet et conforme au schéma.

    Tolère les champs additifs d'une version future (N-1), mais refuse un
    schéma inconnu, un champ requis absent ou une forme libre.

    Avec `proof=...` (même `None`), exige en plus la preuve R4 probante pour
    ce plan et le gel `freeze_sha` : le plan R3 n'est alors « complet » que
    rouge sur l'arbre de base puis vert sur l'arbre gelé (#11145).
    """
    plan = _decoded(evidence)
    if not isinstance(plan, Mapping):
        return ["plan: objet JSON attendu"]
    errors: list[str] = []
    if plan.get("schema") != SCHEMA:
        errors.append("schema: %r attendu" % SCHEMA)
        # un schéma inconnu ne se valide pas champ par champ : le lecteur N-1
        # rend le plan non couvert, sans deviner sa forme.
        return errors
    lot = plan.get("lot")
    if isinstance(lot, bool) or not isinstance(lot, int) or lot <= 0:
        errors.append("lot: identifiant positif requis")
    symptom = plan.get("symptom")
    if not isinstance(symptom, Mapping):
        errors.append("symptôme: objet {kind, ref} requis")
    else:
        if symptom.get("kind") not in KINDS:
            errors.append("symptôme: kind inconnu")
        try:
            _ref(symptom.get("ref"))
        except ReproductionPlanError as exc:
            errors.append(str(exc))
    witness = plan.get("negative_witness")
    if not isinstance(witness, Mapping):
        errors.append("témoin négatif: objet {test, expect} requis")
    else:
        try:
            _test(witness.get("test"))
        except ReproductionPlanError as exc:
            errors.append(str(exc))
        if witness.get("expect") != WITNESS_EXPECTATION:
            errors.append("témoin négatif: expect %r attendu" % WITNESS_EXPECTATION)
    scope = plan.get("scope")
    if not isinstance(scope, (list, tuple)) or not scope:
        errors.append("périmètre: liste d'au moins un fichier requise")
    else:
        if len(scope) > MAX_SCOPE:
            errors.append("périmètre: au plus %d fichiers" % MAX_SCOPE)
        seen: set[str] = set()
        for value in scope:
            try:
                path = _path(value)
            except ReproductionPlanError as exc:
                errors.append(str(exc))
                continue
            if path in seen:
                errors.append("périmètre: doublon %r" % path)
            seen.add(path)
    try:
        _head(plan.get("head"))
    except ReproductionPlanError as exc:
        errors.append(str(exc))
    if not errors and proof is not _NO_PROOF:
        errors.extend(_proof_errors(plan, proof, freeze_sha))
    return errors


def is_complete(evidence: Any, proof: Any = None,
                freeze_sha: str | None = None) -> bool:
    """Le plan est-il complet au sens R3/A8 ?

    Schéma valide **et** preuve R4 probante (rouge sur l'arbre de base puis
    vert sur l'arbre gelé) pour le plan courant et le gel courant
    `freeze_sha`, qui est obligatoire (#11145). Un plan seul, une preuve
    absente, périmée ou d'un autre gel ne sont pas complets ; le schéma seul
    se lit par `validate(evidence)`.
    """
    return not validate(evidence, proof=proof, freeze_sha=freeze_sha)


def complete(evidence: Any, proof: Any = None,
             freeze_sha: str | None = None) -> bool:
    """Alias explicite de `is_complete` : plan R3 complet avec preuve A8."""
    return is_complete(evidence, proof, freeze_sha)


def proof_errors(evidence: Any, proof: Any = None,
                 freeze_sha: str | None = None) -> list[str]:
    """Les erreurs empêchant le plan d'être complet avec cette preuve."""
    return validate(evidence, proof=proof, freeze_sha=freeze_sha)


def latest_for(db, ids: Iterable[int]) -> dict[int, Any]:
    """Le dernier plan déposé par lot, `{lot: evidence}` (preuves brutes).

    Une lecture par lot, bornée aux identifiants fournis ; seuls les
    événements portant le schéma R3 sont lus. Un lot sans plan n'apparaît
    pas. Une preuve illisible reste dans le résultat : `validate` la refuse,
    le lecteur la compte comme incomplète au lieu de l'ignorer.
    """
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
    return {int(row["work_item_id"]): row.get("evidence") for row in rows or ()}


def coverage(rows: Iterable[Mapping[str, Any]],
             total: int | None = None) -> dict[str, Any] | None:
    """La couverture A6 sur des lignes `{work_item_id, evidence}`.

    `total` est le nombre de lots de défaut de la cohorte (lecture SQL) ; les
    lignes doivent en couvrir exactement `total`, sinon la lecture est
    incomplète et la couverture reste inconnue (`None`) plutôt que fausse.
    """
    rows = list(rows or ())
    expected = len(rows) if total is None else int(total)
    if expected != len(rows):
        return None
    with_plan = 0
    incomplete = 0
    for row in rows:
        evidence = row.get("evidence")
        if evidence is None:
            continue
        if validate(evidence):
            incomplete += 1
        else:
            with_plan += 1
    couverture = (round(100.0 * with_plan / expected, 1)
                  if expected else None)
    return {"lots": expected, "avec_plan": with_plan,
            "incomplets": incomplete, "couverture_pct": couverture}


# #10525 : le rappel du débit n'était vu par aucun auteur (0/17 au bilan du
# 14/12). La commande, avec ses champs, est donc rappelée là où l'auteur
# regarde : le corps d'un lot de défaut créé, la sortie de son gel et le
# courrier de fusion qu'il reçoit. Jamais un refus : un rappel illisible
# n'écrit rien et ne retient rien (R3, étude boucle-auto-reparation l.153).
#: la marque qui rend le rappel du corps idempotent
COMMAND = "ameesh work reproduction-plan"


def command_hint(lot: int | str | None = None) -> str:
    """La commande de dépôt, champs nommés, pour le lot (ou `<id>`)."""
    return ("%s %s --symptom-kind <%s> --witness tests/<fichier>.py::<Classe>::"
            "<test rouge avant le correctif> --scope <fichier corrigé> "
            "--head <parent du commit de correctif>"
            % (COMMAND, lot if lot not in (None, "") else "<id>", "|".join(KINDS)))


def creation_body(body: str | None, type_: str | None) -> str:
    """Le corps d'un lot créé : un lot de défaut porte la commande de dépôt
    (une fois) ; tout autre type garde son corps inchangé."""
    text = body or ""
    if type_ != "bug" or COMMAND in text:
        return text
    hint = ("Plan de reproduction (R3, observation, ne bloque rien) : `%s`"
            % command_hint())
    return "%s\n\n%s" % (text.rstrip(), hint) if text.strip() else hint


def missing_reminder(db, lot: int, item: Mapping[str, Any] | None = None) -> str:
    """Le rappel d'un lot de défaut sans plan complet ou, une fois gelé, sans
    preuve A8 probante ; vide sinon.

    Vide aussi pour un lot d'un autre type ou une lecture impossible : le
    rappel n'est jamais une condition ni une erreur du geste qui le montre.
    """
    try:
        ident = int(lot)
        if item is None or "type" not in item:
            from . import work
            item = work.get(db, ident)
        if not item or item.get("type") != "bug":
            return ""
        plan = latest_for(db, [ident]).get(ident)
        if validate(plan):
            return ("lot de défaut #%d sans plan de reproduction complet (R3, "
                    "non bloquant) : `%s`" % (ident, command_hint(ident)))
        # #11145 : un lot de défaut gelé sans preuve R4 probante rappelle la
        # preuve manquante ; avant le gel, aucune preuve n'est possible.
        from . import repair_proof
        return repair_proof.missing_reminder(db, ident, item)
    except Exception:  # noqa: BLE001 - un rappel n'est jamais fatal
        return ""


def proof_reminder(db, lot: int,
                   item: Mapping[str, Any] | None = None) -> str:
    """Le rappel de la preuve A8 manquante d'un lot gelé (vide sinon)."""
    from . import repair_proof
    return repair_proof.missing_reminder(db, lot, item)


def note_for(plan: Mapping[str, Any]) -> str:
    """La note-index du plan : un digest, jamais le contenu libre."""
    return "%s%s (tête %s)" % (NOTE_PREFIX, digest(plan),
                               str(plan.get("head") or "")[:12])


def deposit(db, item: Mapping[str, Any], plan: Mapping[str, Any],
            *, actor: str) -> dict[str, Any]:
    """Dépose le plan sur un lot de défaut, sous sa preuve structurée.

    L'écriture passe par l'écrivain système `note_evidence` (#10147) : la
    colonne `evidence` n'est jamais remplie par une note libre. Le plan est
    validé de nouveau ici, et le lot du plan doit être celui qui le reçoit.
    """
    if not isinstance(item, Mapping) or "id" not in item:
        raise ReproductionPlanError("lot: objet de lot requis")
    if item.get("type") != "bug":
        raise ReproductionPlanError(
            "lot #%s: type %r — un plan de reproduction ne se dépose que sur "
            "un lot de défaut (`type=bug`)" % (item.get("id"), item.get("type")))
    errors = validate(plan)
    if errors:
        raise ReproductionPlanError("plan incomplet: " + "; ".join(errors))
    if int(plan.get("lot") or 0) != int(item["id"]):
        raise ReproductionPlanError(
            "lot: le plan nomme #%s, pas #%s" % (plan.get("lot"), item["id"]))
    text = note_for(plan)
    ident = int(item["id"])
    # Idempotence lue sur la preuve, pas sur le texte de la note : une note
    # libre portant le même index ne doit pas empêcher le dépôt, et un plan
    # identique ne crée pas une seconde ligne. Une course entre deux dépôts
    # ne produit qu'un doublon de même digest, sans effet sur la couverture.
    existing = _decoded(latest_for(db, [ident]).get(ident))
    if isinstance(existing, Mapping) and digest(existing) == digest(plan):
        return {"note": text, "digest": digest(plan), "unchanged": True}
    storage.of(db).work.note_evidence(
        ident, str(item.get("state") or ""), text, actor or "",
        dict(plan))
    return {"note": text, "digest": digest(plan), "unchanged": False}


def _git_head() -> str:
    proc = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                          text=True)
    value = (proc.stdout or "").strip().lower()
    if proc.returncode != 0 or not _HEAD_RE.fullmatch(value):
        raise ReproductionPlanError(
            "tête: --head est requis (aucun commit lisible dans le répertoire "
            "courant : %s)" % ((proc.stderr or "").strip()[:160] or "git indisponible"))
    return value


def add_parser(sub, func):
    p = sub.add_parser(
        "reproduction-plan",
        help=("déposer le plan de reproduction structuré d'un lot de défaut "
              "(symptôme, témoin négatif, périmètre, tête ; observation seule, "
              "R3 de l'étude #6308)"),
        epilog="Aucun champ libre : le plan est refusé s'il est incomplet. "
               "Il ne bloque ni gel, ni avis, ni paquet ; `ameesh "
               "repair-report` publie sa couverture et `ameesh debit` le "
               "rappelle aux lots de défaut qui n'en ont pas.")
    p.add_argument("id", type=int)
    p.add_argument("--symptom-kind", required=True, choices=KINDS,
                   help="le type de symptôme observé")
    p.add_argument("--symptom-ref", default=None, metavar="REF",
                   help=("référence structurée du symptôme (test:<nœud>, "
                         "alert:<clé>, signal:<clé>, issue:#N) ; par défaut "
                         "test:<témoin>"))
    p.add_argument("--witness", required=True, metavar="TEST",
                   help="le témoin négatif : un nœud de test sous tests/ qui "
                        "échoue sur la tête et passe après le correctif")
    p.add_argument("--scope", required=True, action="append", metavar="PATH",
                   help="un fichier du périmètre (répétable, relatif au dépôt)")
    p.add_argument("--head", default=None, metavar="SHA",
                   help="la tête où le témoin a été observé (défaut : HEAD du "
                        "répertoire courant)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--actor", default="")
    p.set_defaults(func=func)
    return p


def run(cfg, db, args) -> int:
    from . import work

    item = work.get(db, args.id)
    if item is None:
        raise ReproductionPlanError("lot %s introuvable" % args.id)
    if item.get("type") != "bug":
        raise ReproductionPlanError(
            "lot #%s: type %r — un plan de reproduction ne se dépose que sur "
            "un lot de défaut (`type=bug`)" % (args.id, item.get("type")))
    before = latest_for(db, [args.id]).get(int(args.id))
    plan = build_plan(
        lot=int(args.id),
        symptom_kind=args.symptom_kind,
        symptom_ref=args.symptom_ref,
        witness=args.witness,
        scope=args.scope or (),
        head=args.head or _git_head(),
    )
    written = deposit(db, item, plan, actor=args.actor or "")
    before_plan = _decoded(before)
    replaced = (isinstance(before_plan, Mapping)
                and digest(before_plan) != written["digest"])
    if args.json:
        print(json.dumps({
            "schema": "ameesh-reproduction-plan-deposit/1",
            "lot": int(args.id),
            "plan": plan,
            "note": written["note"],
            "replaced": replaced,
            "unchanged": written["unchanged"],
        }, ensure_ascii=False, indent=2))
        return 0
    state = ("déjà déposé" if written["unchanged"]
             else "remplacé" if replaced else "déposé")
    print("lot #%d: plan de reproduction %s (tête %s)"
          % (args.id, state, plan["head"][:12]))
    print("  symptôme : %s via %s" % (plan["symptom"]["kind"],
                                      plan["symptom"]["ref"]))
    print("  témoin   : %s (%s)" % (plan["negative_witness"]["test"],
                                    WITNESS_EXPECTATION))
    print("  périmètre: %s" % ", ".join(plan["scope"]))
    print("  note     : %s" % written["note"])
    return 0


