# SPDX-License-Identifier: AGPL-3.0-only
"""#10676 — la sortie tracée quand la provenance #2924 rend deux familles impossibles.

Depuis #10671, une famille reportée d'un gel antérieur (#2924) reste ajoutée à
tous les deltas de commit. Quand elle y laisse moins de `required` familles
éligibles, le gel, la désignation et la porte échouent **fermé**
(`review_deltas.IMPOSSIBLE_PROVENANCE`) au lieu de réduire le besoin à un avis.
La décision pilote du 16/12 12:19 (#10671) nomme deux sorties :

(a) une **réécriture réelle** par une seule famille : le contenu reporté ne
    survit plus, la lecture des auteurs ne rend plus la famille reportée ;
(b) une **décision tracée**, codée ici.

La décision (b) vise une tête **exacte** (SHA de 40 caractères) et **un seul
gel**, nommé explicitement (B d'ameesh-cx2 sur f49f8418f puis e5675ce7c) :

* `current` — le gel courant de la tête, par son identifiant (un gel déjà
  écrit, dont la porte reste fermée) ;
* `next` — le **prochain** gel écrit après l'autorisation, s'il porte cette
  tête. C'est la voie normale : le gel #10671 refuse une tête impossible, la
  décision se pose donc avant son gel, regel d'une tête déjà gelée compris.

`covered_freeze` lit ce lien sur les jalons ; le gel la lit pour le gel qu'il
va écrire, la porte pour le gel courant. Une autre tête, ou un gel suivant de
la même tête, n'en hérite jamais. Elle ne lève que l'impossibilité :
le delta retrouve la borne #10062 (familles de la politique moins celles de
ses auteurs), donc **toutes** les familles éligibles doivent avoir rendu leur
avis ; aucune famille éligible ne laisse la porte fermée. Ce n'est jamais un
plancher silencieux à un avis : sans décision, la porte reste fermée.

Deux formes, selon la classe du diff :

* lot hors SQL et droits : le **geste du pilote**, ligne réservée du journal
  `provenance-exit: <sha> — <motif>` écrite par `ameesh work reviewer <lot>
  --provenance-exit <sha> --exit-freeze next|current --reason …` avec sa
  preuve structurée (même autorité
  que le plancher d'avis, #3183) ; une note libre du même préfixe ne compte
  jamais ;
* lot SQL ou droits (canon §2, deux familles : droits SQL, secrets, paiement,
  prod réelle), et tout doute de classe : une décision **signée** de l'owner
  (`ameesh decide`) dont la question porte la ligne exacte

      provenance-exit/1 lot=<id> sha=<tête, 40 hex> freeze=<id|next> grant=<options>

  répondue, signée (preuve revérifiée), non remplacée, option accordée. Le
  geste d'un agent n'y suffit pas.

Un geste posé par un auteur ou un correcteur de la tête ne vaut rien : on ne
tranche pas sa propre provenance.
"""
from __future__ import annotations

import json
import re
from typing import Iterable, Mapping, Optional

from ameesh import work_lifecycle as lifecycle

from . import storage, work

#: le préfixe réservé de la ligne de journal du geste pilote
PREFIX = "provenance-exit:"
#: la preuve structurée d'une ligne écrite par `record` (`work_item_events.evidence`)
EVIDENCE_SCHEMA = "ameesh-provenance-exit/1"
#: la déclaration d'une décision signée (question de `ameesh decide`)
DECLARATION = "provenance-exit/1"
SCHEMA = "ameesh-provenance-exit-reading/1"

_SHA = re.compile(r"[0-9a-f]{40}")
LINE = re.compile(
    r"(?m)^\s*provenance-exit/1 lot=(\d+) sha=([0-9a-f]{40}) "
    r"freeze=(\d+|next) grant=([A-Za-z0-9_,-]+)\s*$")
#: les deux cibles d'une autorisation
CURRENT, NEXT = "current", "next"


class ExitError(ValueError):
    """Déclaration refusée : le module ne devine pas, il refuse avec sa cause."""


def _sha(value) -> str:
    return str(value or "").strip().lower()


def is_note(text) -> bool:
    """Vrai pour une ligne qui se présente comme une sortie de provenance."""
    return str(text or "").lstrip().lower().startswith(PREFIX)


def line(sha: str, reason: str, target: str = "") -> str:
    """La ligne de journal du geste, dans la forme lue par `parse`."""
    head = _sha(sha) + (" " + target if target else "")
    return "%s %s — %s" % (PREFIX, head, " ".join(str(reason or "").split()))


def parse(text) -> Optional[str]:
    """La tête nommée par une ligne réservée, ou None si elle est illisible."""
    value = str(text or "").strip()
    if not value.lower().startswith(PREFIX):
        return None
    rest = value[len(PREFIX):].strip()
    words = rest.split(" — ", 1)[0].split()
    sha = words[0].lower() if words else ""
    return sha if _SHA.fullmatch(sha) else None


def exits(lot=None, sha=None, *, target: str = NEXT) -> str:
    """Les deux sorties nommées dans un refus (porte, gel, désignation).

    Sans lot ni tête (désignation, qui ne les connaît pas), la forme reste
    complète et renvoie au refus de la porte ou du gel pour la commande."""
    text = ("exit: (a) a real rewrite by a single family (the carried content no "
            "longer survives in the head), or (b) a traced decision on this exact "
            "head and one freeze, honoured only once every eligible family has "
            "reviewed")
    if lot is None or not _sha(sha):
        return text + (" (pilot gesture, or a signed owner decision for a SQL or "
                       "rights lot; the gate or freeze refusal gives the command)")
    head = _sha(sha)
    freeze = "next" if target == NEXT else str(target)
    return text + (": the pilot's `ameesh work reviewer %s --provenance-exit %s "
                   "--exit-freeze %s --reason …`, or for a SQL or rights lot "
                   "(canon §2) a signed owner decision carrying `%s lot=%s sha=%s "
                   "freeze=%s grant=<options>`"
                   % (lot, head, CURRENT if target != NEXT else NEXT,
                      DECLARATION, lot, head, freeze))


# --- classe : geste pilote ou décision signée -------------------------------

def signature_required(klass) -> bool:
    """La classe exige-t-elle une décision signée (canon §2, deux familles) ?

    Vrai pour un chemin SQL ou de sécurité (droits, identité, clés, secrets,
    décisions), pour un plancher de production réelle, et pour tout doute :
    classe illisible, plancher illisible, aucun chemin, ou un chemin déclaré
    critique par le canon dont le domaine n'est pas prouvé hors SQL et droits
    (seuls les motifs prod/infra/porte d'ameesh le prouvent). Faux seulement
    quand le besoin de deux avis vient de chemins prouvés hors de ces domaines
    (porte de fusion, déploiement, plancher pilote).
    """
    from . import merge_queue
    if not isinstance(klass, Mapping):
        return True
    if (klass.get("doubt") or klass.get("reviews_floor_unreadable")
            or klass.get("production_reviews_floor")):
        return True
    files = klass.get("files") or ()
    if not files:
        return True
    sql, security, prod = merge_queue.CRITICAL_SCOPE[:3]
    for entry in files:
        path = str((entry or {}).get("path") or "")
        if path and (sql.search(path) or security.search(path)):
            return True
        if (entry or {}).get("critical") is True and not (path and prod.search(path)):
            return True
    return False


def _klass_of(cfg, db, lot: int, sha: str, repo=None) -> Optional[dict]:
    from . import lot_class
    try:
        item = work.get(db, int(lot))
        reading = lot_class.of_lot(db, int(lot), cfg=cfg, item=item, repo=repo,
                                   head=sha)
    except Exception:  # noqa: BLE001 - classe illisible : doute, signature due
        return None
    return dict(reading) if isinstance(reading, Mapping) else None


# --- lien au gel ---------------------------------------------------------------

def _freeze_rows(freezes) -> list:
    """Les gels non annulés `(id, at_ts, sha)`, par identifiant croissant."""
    rows = []
    for mark in freezes or ():
        mark = mark or {}
        if mark.get("annulled") or (mark.get("kind") not in (None, "frozen")):
            continue
        try:
            rows.append((int(mark.get("id") or 0), float(mark.get("at_ts") or 0.0),
                         _sha(mark.get("sha"))))
        except (TypeError, ValueError):
            continue
    return sorted(rows)


def latest_freeze_id(freezes) -> int:
    """Le dernier gel écrit (0 sans gel) : la borne d'une autorisation `next`."""
    rows = _freeze_rows(freezes)
    return rows[-1][0] if rows else 0


def covered_freeze(binding: Mapping, freezes, sha) -> Optional[int]:
    """Le seul gel qu'une autorisation couvre, ou None (B cx2).

    `binding` vaut `{target: current, freeze: id}` (ce gel exact, s'il porte
    la tête) ou `{target: next, after_freeze: id}` (le premier gel écrit
    après `id`, s'il porte la tête) ; pour une décision, `{target: next,
    after_ts: t}` borne par l'instant de la demande. Un gel suivant de la même
    tête n'est jamais couvert : il demande une nouvelle autorisation."""
    sha = _sha(sha)
    rows = _freeze_rows(freezes)
    target = str((binding or {}).get("target") or "")
    try:
        if target == CURRENT:
            wanted = int(binding.get("freeze"))
            return wanted if any(row[0] == wanted and row[2] == sha
                                 for row in rows) else None
        if target == NEXT:
            if binding.get("after_ts") is not None:
                when = float(binding["after_ts"])
                later = sorted((row for row in rows if row[1] > when),
                               key=lambda row: (row[1], row[0]))
            else:
                bound = int(binding.get("after_freeze") or 0)
                later = [row for row in rows if row[0] > bound]
    except (TypeError, ValueError):
        return None
    else:
        if target == NEXT and later and later[0][2] == sha:
            return later[0][0]
    return None


# --- lectures ----------------------------------------------------------------

def _authentic(db, evidence, sha: str, actor: str) -> bool:
    """La preuve écrite par `record` pour cette ligne (même tête, même acteur)."""
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return False
    if not isinstance(evidence, dict) or evidence.get("schema") != EVIDENCE_SCHEMA:
        return False
    if _sha(evidence.get("sha")) != sha or not actor:
        return False
    if not str(evidence.get("reason") or "").strip():
        return False
    stored = str(evidence.get("actor") or "")
    if stored == actor:
        return True
    try:
        return storage.of(db).agents.same_identity(stored, actor)
    except Exception:  # noqa: BLE001 - une identité illisible ne prouve rien
        return False


def gestures(db, lot: int, sha: str) -> list:
    """Les gestes pilotes authentiques sur la tête `sha`, du plus ancien au
    plus récent : `{actor, reason, at_ts, id}`. Lève si le journal est
    illisible (l'appelant échoue fermé)."""
    sha = _sha(sha)
    rows = storage.of(db).work.events_noted(PREFIX, 0.0, ids=[int(lot)]) or []
    out = []
    for row in sorted(rows, key=lambda item: int((item or {}).get("id") or 0)):
        row = row or {}
        actor = str(row.get("actor") or "").strip()
        if parse(row.get("note")) != sha:
            continue
        evidence = row.get("evidence")
        if not _authentic(db, evidence, sha, actor):
            continue
        if isinstance(evidence, str):
            evidence = json.loads(evidence)
        out.append({"actor": actor, "reason": str(evidence.get("reason") or ""),
                    "at_ts": row.get("created_ts"), "id": row.get("id"),
                    "binding": {key: evidence.get(key) for key in
                                ("target", "freeze", "after_freeze")}})
    return out


def parse_declaration(question, options=()) -> Optional[dict]:
    """La déclaration d'une question de décision, None sans déclaration ;
    lève si elle est présente mais inexacte."""
    text = str(question or "")
    if DECLARATION not in text:
        return None
    matches = list(LINE.finditer(text))
    if len(matches) != 1 or text.count(DECLARATION) != 1:
        raise ExitError("one exact %s declaration required" % DECLARATION)
    lot, sha, freeze, grant = matches[0].groups()
    keys = {str(option.get("key")) for option in options or ()}
    granted = grant.split(",")
    if len(set(granted)) != len(granted) or any(k not in keys for k in granted):
        raise ExitError("%s grant names an unknown or repeated option" % DECLARATION)
    return {"lot": int(lot), "sha": sha, "grant": tuple(granted),
            "freeze": NEXT if freeze == NEXT else int(freeze)}


def validate_request(question, options, lot) -> Optional[dict]:
    """À la demande (`decide ask`) : déclaration exacte et même lot ; rendue,
    elle exige la signature de la réponse.

    #10784 : `decision` ne lit la déclaration que dans la question ; posée
    dans une option, elle serait signée sans jamais compter. Refusée ici, à la
    création, avec sa cause ; les décisions déjà signées ne sont pas relues."""
    for option in options or ():
        texts = [v for v in (option or {}).values() if isinstance(v, str)]
        if any(DECLARATION in text for text in texts):
            raise ExitError(
                "%s declaration found in option %r: it is read from the question "
                "only; put the exact line `%s lot=<id> sha=<40 hex> freeze=<id|next> "
                "grant=<options>` on its own line in the question, options "
                "carrying only their answer" % (DECLARATION, option.get("key"),
                                                DECLARATION))
    rule = parse_declaration(question, options)
    if rule is None:
        return None
    if rule["lot"] != int(lot):
        raise ExitError("%s lot differs from the decision's lot" % DECLARATION)
    return rule


def decision(db, lot: int, sha: str, *, now: float, freeze_id=None,
             freezes=()) -> Optional[dict]:
    """La décision signée qui accorde la sortie sur la tête `sha`, ou None.

    Toute décision du lot portant une déclaration est relue ; une déclaration
    illisible ou une preuve invalide est écartée, sans masquer une autre
    décision valide. Avec `freeze_id`, seule une décision liée à ce gel
    compte (`freeze=<id>` exact, ou `freeze=next` : le premier gel écrit
    après la demande)."""
    from . import decisions
    sha = _sha(sha)
    for row in storage.of(db).decisions.for_work_item(str(int(lot))):
        view = decisions.view_of(row, now)
        try:
            rule = parse_declaration(view.get("question"), view.get("options") or ())
        except ExitError:
            continue
        if rule is None or rule["lot"] != int(lot) or rule["sha"] != sha:
            continue
        if str(view.get("lot") or "") != str(int(lot)):
            continue
        if view.get("state") != "answered" or not view.get("needs_signature"):
            continue
        if rule["freeze"] == NEXT:
            binding = {"target": NEXT, "after_ts": view.get("created_ts")}
        else:
            binding = {"target": CURRENT, "freeze": rule["freeze"]}
        if freeze_id is not None and covered_freeze(
                binding, freezes, sha) != int(freeze_id):
            continue
        option = (view.get("answer") or {}).get("option")
        if option not in rule["grant"]:
            continue
        try:
            decisions.require_current(db, view)
        except decisions.DecisionError:
            continue
        valid, _why = decisions.verify_proof(db, view)
        if not valid:
            continue
        return {"decision": int(view["id"]), "option": option,
                "actor": str((view.get("answer") or {}).get("by")
                             or view.get("owner") or "")}
    return None


def of_head(db, lot: int, sha: str, *, freeze, freezes, klass=None, cfg=None,
            repo=None, authors: Iterable[str] = (), now: float) -> Optional[dict]:
    """La sortie (b) sur le gel `freeze` (`{id}`) de la tête `sha`, ou None.

    `freezes` sont les jalons de gel du lot (`{id, at_ts, sha}`, le gel lu
    compris) : seule une autorisation liée à ce gel (`covered_freeze`) compte.

    Rend `{schema, sha, applies, kind, actor, reason, decision, why}` :
    `applies` dit si l'impossibilité est levée pour cette tête. Un geste
    pilote sur un lot SQL ou droits, ou posé par un auteur/correcteur de la
    tête, est rendu avec `applies=False` et sa cause : la porte la nomme.
    `klass` est la classe déjà lue (porte) ; sans elle, elle est lue ici et
    une lecture impossible exige la signature. Lève si le journal ou les
    décisions sont illisibles : l'appelant échoue fermé.
    """
    sha = _sha(sha)
    try:
        freeze_id = int((freeze or {}).get("id"))
    except (TypeError, ValueError):
        return None
    if not _SHA.fullmatch(sha) or db is None:
        return None
    signed = decision(db, lot, sha, now=now, freeze_id=freeze_id,
                      freezes=freezes)
    if signed is not None:
        return {"schema": SCHEMA, "sha": sha, "applies": True, "kind": "decision",
                "actor": signed["actor"], "reason": "", "decision": signed["decision"],
                "freeze": freeze_id,
                "why": "signed owner decision #%d" % signed["decision"]}
    found = [row for row in gestures(db, lot, sha)
             if covered_freeze(row["binding"], freezes, sha) == freeze_id]
    if not found:
        return None
    excluded = {str(name or "").strip().lower() for name in authors or ()
                if str(name or "").strip()}
    kept = [row for row in found if row["actor"].lower() not in excluded]
    if not kept:
        last = found[-1]
        return {"schema": SCHEMA, "sha": sha, "applies": False, "kind": "pilot",
                "actor": last["actor"], "reason": last["reason"], "decision": None,
                "why": ("provenance exit by %s not applied: an author or corrector "
                        "of the head does not decide its own provenance"
                        % last["actor"])}
    last = kept[-1]
    if klass is None:
        klass = _klass_of(cfg, db, lot, sha, repo=repo)
    if signature_required(klass):
        return {"schema": SCHEMA, "sha": sha, "applies": False, "kind": "pilot",
                "actor": last["actor"], "reason": last["reason"], "decision": None,
                "why": ("provenance exit by %s not applied: this lot touches SQL, "
                        "rights or real production, or its class is in doubt "
                        "(canon §2, two families): a signed owner decision "
                        "(`%s lot=%s sha=%s`) is required, not an agent's gesture"
                        % (last["actor"], DECLARATION, lot, sha))}
    return {"schema": SCHEMA, "sha": sha, "applies": True, "kind": "pilot",
            "actor": last["actor"], "reason": last["reason"], "decision": None,
            "freeze": freeze_id,
            "why": "pilot decision by %s: %s" % (last["actor"], last["reason"])}


# --- écriture ----------------------------------------------------------------

def record(cfg, db, lot: int, sha: str, *, reason: str, target: str,
           actor: Optional[str] = None) -> dict:
    """Le geste pilote (b) : journalise acteur, tête et motif, avec sa preuve.

    Même autorité que le plancher d'avis (humain, orchestrateur ou agent de
    conception déclaré). La tête doit être exacte (40 hex) et le motif
    présent ; `target` nomme le seul gel couvert : `current` (le dernier gel
    écrit, qui doit porter cette tête) ou `next` (le prochain gel écrit, voie
    normale puisque le gel refuse la tête impossible). L'assigné du lot ne
    tranche pas sa propre provenance. Le geste
    n'ouvre rien seul : la porte ne l'applique que sur cette tête, quand
    toutes les familles éligibles ont relu, et jamais à un lot SQL ou droits
    (décision signée due). Rend `{lot, sha, actor, reason, changed}`.
    """
    head = _sha(sha)
    if not _SHA.fullmatch(head):
        raise work.WorkError("provenance exit refused: the exact head (40 hex "
                             "characters) is required, not %r" % (sha,))
    why = " ".join(str(reason or "").split())
    if not why:
        raise work.WorkError("provenance exit refused: --reason is required (the "
                             "decision is traced with its motive)")
    if target not in (CURRENT, NEXT):
        raise work.WorkError("provenance exit refused: name the freeze it "
                             "covers, --exit-freeze next (the next freeze of "
                             "this head) or current (its current freeze)")
    who = work.corrector(cfg, db, actor, what="provenance exit", history=False)
    item = work.get(db, lot)
    if item is None:
        raise work.WorkError("lot %s not found" % lot)
    if item["state"] in lifecycle.COMPLETED:
        raise work.WorkError("lot %s is %s: no provenance exit to record"
                             % (lot, item["state"]))
    if storage.is_remote(db):
        raise work.WorkError(
            "provenance exit refused: a mediated session cannot write it; the "
            "pilot records it from its own host")
    if str(item.get("assignee") or "").strip().lower() == who.strip().lower():
        raise work.WorkError("provenance exit refused: the lot's assignee does "
                             "not decide its own provenance")
    evidence = {"schema": EVIDENCE_SCHEMA, "sha": head, "actor": who,
                "reason": why, "target": target}
    with db.transaction() as tx:
        # Le verrou de la ligne du lot sérialise avec l'écriture d'un gel : la
        # borne lue ici est celle que le prochain gel dépassera.
        tx.execute("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                   (int(lot),))
        freezes = [row for row in (work.milestones(tx, int(lot)) or [])
                   if row.get("kind") == "frozen"]
        latest = latest_freeze_id(freezes)
        if target == CURRENT:
            rows = _freeze_rows(freezes)
            if not rows or rows[-1][2] != head:
                raise work.WorkError(
                    "provenance exit refused: the lot's current freeze is not "
                    "head %s; use --exit-freeze next to cover its next freeze"
                    % head[:12])
            evidence["freeze"] = latest
            label = "freeze#%d" % latest
        else:
            evidence["after_freeze"] = latest
            label = "next-freeze"
        tx.execute("INSERT INTO work_item_events (work_item_id, state, note,"
                   " actor, evidence) VALUES (%s, %s, %s, %s, %s::jsonb)",
                   (int(lot), lifecycle.phase(item), line(head, why, label),
                    who, json.dumps(evidence)))
        tx.execute("UPDATE work_items SET updated_at = now() WHERE id = %s",
                   (int(lot),))
    return {"lot": int(lot), "sha": head, "actor": who, "reason": why,
            "target": target, "freeze": evidence.get("freeze"),
            "after_freeze": evidence.get("after_freeze"), "changed": True}
