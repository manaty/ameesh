# SPDX-License-Identifier: AGPL-3.0-only
"""#9939 — familles de modèle exclues d'un lot, déclarées par le pilote.

Un lot confidentiel peut interdire certaines familles de modèle à sa
relecture (constat #9935 : « DeepSeek est exclu pour ce lot confidentiel »).
Jusqu'ici cette exclusion ne vivait que dans une note libre : la désignation
automatique du gel ne la lisait pas, remettait la famille exclue dans le
siège, et la porte de fusion pouvait compter son avis.

La déclaration est une ligne **réservée** du journal du lot,
`reviews-exclude: deepseek,claude — <motif>`, écrite par la commande
`ameesh work reviewer <lot> --exclude-family …`. Comme le plancher d'avis
(#3183), elle porte une preuve structurée (`work_item_events.evidence`) :
aucune note libre ne peut donc poser une exclusion, même en copiant le texte.
La dernière ligne authentique fait foi ; `reviews-exclude: none` la retire.

Les lecteurs sont la désignation au gel (`review_designation_activation`) et
la porte de fusion (`merge_queue.review_gate`) : la famille exclue n'est
jamais désignée, et un avis de cette famille ne compte pas. Le **nombre**
d'avis requis ne change pas (canon §2) : l'exclusion ne réduit jamais le
plancher, elle retire seulement des familles du vivier. Une exclusion qui
laisse moins de familles que d'avis requis produit donc une attente explicite
(jamais une admission implicite).
"""
from __future__ import annotations

import json
import re
from typing import Iterable, Optional

from ameesh import work_lifecycle as lifecycle

from . import storage, work

#: le préfixe réservé de la ligne de journal
PREFIX = "reviews-exclude:"
#: la preuve structurée d'une ligne écrite par `set_families` (colonne
#: `work_item_events.evidence`, 0452) ; sans elle, la ligne ne compte pas
EVIDENCE_SCHEMA = "ameesh-review-exclusion/1"
#: un nom de famille de modèle : minuscules, chiffres, tiret et souligné
_FAMILY = re.compile(r"[a-z0-9][a-z0-9_-]*")
#: le texte qui retire toutes les exclusions
_NONE = frozenset()


class ExclusionError(ValueError):
    """Déclaration refusée : le module ne devine pas, il refuse avec sa cause."""


def is_note(text) -> bool:
    """Vrai pour une ligne qui se présente comme une exclusion de famille."""
    return str(text or "").lstrip().lower().startswith(PREFIX)


def parse(text) -> Optional[frozenset]:
    """Les familles d'une ligne réservée, ou None si elle est illisible.

    Une ligne vide, `none` ou `-` retire toutes les exclusions et rend
    l'ensemble vide. Un nom hors du motif est illisible : la ligne ne compte
    pas (le doute ne retire personne).
    """
    value = str(text or "").strip()
    if not value.lower().startswith(PREFIX):
        return None
    rest = value[len(PREFIX):].strip()
    if " — " in rest:
        rest = rest.split(" — ", 1)[0].strip()
    if rest.lower() in ("", "none", "-"):
        return _NONE
    parts = [part.strip().lower() for part in rest.split(",")]
    if not parts or any(not part or not _FAMILY.fullmatch(part) for part in parts):
        return None
    return frozenset(parts)


def line(families: Iterable[str], reason: str = "") -> str:
    """La ligne de journal d'une déclaration, dans la forme lue par `parse`."""
    names = sorted({str(value or "").strip().lower() for value in families or ()
                    if str(value or "").strip()})
    text = "%s %s" % (PREFIX, ",".join(names) or "none")
    why = " ".join(str(reason or "").split())
    if why:
        text += " — " + why
    return text


def of_lot(db, lot: int, *, cfg=None) -> dict:
    """L'exclusion courante du lot : `{families, actor, at_ts, note}`.

    Seule compte une ligne **authentifiée** : écrite par `set_families`, elle
    porte la preuve structurée `evidence` (même schéma, mêmes familles, même
    acteur) que les écritures à texte libre du journal ne remplissent jamais.
    Les lignes se lisent dans l'ordre du journal : la dernière authentique
    fait foi. Lève si le journal est illisible : l'appelant décide (la
    désignation et la porte échouent fermées). `cfg` est gardé pour les
    appelants."""
    rows = storage.of(db).work.events_noted(PREFIX, 0.0, ids=[int(lot)]) or []
    current = {"families": (), "actor": "", "at_ts": None, "note": ""}
    for row in sorted(rows, key=lambda item: int((item or {}).get("id") or 0)):
        families = parse((row or {}).get("note"))
        actor = str((row or {}).get("actor") or "").strip()
        if families is None or not _authentic(db, (row or {}).get("evidence"),
                                             families, actor):
            continue
        current.update(families=tuple(sorted(families)), actor=actor,
                       at_ts=(row or {}).get("created_ts"),
                       note=str((row or {}).get("note") or ""))
    return current


def families(db, lot: int, *, cfg=None) -> frozenset:
    """Les familles exclues du lot (lecture stricte : lève si illisible)."""
    return frozenset(of_lot(db, lot, cfg=cfg)["families"])


def _authentic(db, evidence, families: frozenset, actor: str) -> bool:
    """Vrai si `evidence` est la preuve écrite par `set_families` pour cette ligne.

    Un renommage réécrit l'acteur de la ligne, jamais la preuve ; les deux
    graphies d'une même fiche du registre sont le même acteur (#4299)."""
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return False
    if not isinstance(evidence, dict) or evidence.get("schema") != EVIDENCE_SCHEMA:
        return False
    try:
        declared = frozenset(str(value or "").strip().lower()
                             for value in evidence.get("families") or ())
    except TypeError:
        return False
    if declared != frozenset(families) or not actor:
        return False
    stored = str(evidence.get("actor") or "")
    if stored == actor:
        return True
    try:
        return storage.of(db).agents.same_identity(stored, actor)
    except Exception:  # noqa: BLE001 - une identité illisible ne prouve rien
        return False


def _known_families(db, cfg) -> tuple:
    """Les familles déclarées par le canon compilé (lecture stricte)."""
    from . import review_lot

    try:
        return tuple(str(value or "").strip().lower()
                     for value in review_lot.compiled_families(db, cfg)
                     if str(value or "").strip())
    except review_lot.FamiliesError as exc:
        raise ExclusionError(
            "the canon model families cannot be read: %s" % exc) from exc


def set_families(cfg, db, lot: int, families: Iterable[str], *,
                 reason: str = "", actor: Optional[str] = None,
                 complete: bool = True) -> dict:
    """Pose (ou retire, ensemble vide) l'exclusion de familles du lot.

    Gestes réservés à la même autorité que le plancher d'avis : humain,
    orchestrateur ou agent de conception déclaré. Les familles sont validées
    contre le canon compilé : une faute de frappe ne peut pas faire croire à
    une exclusion qui ne s'appliquera jamais, et exclure **toutes** les
    familles est refusé (aucun avis indépendant ne serait possible).

    Rend `{lot, families, previous, actor, changed}` ; `changed` est vrai dès
    qu'une ligne est écrite. Sur un lot gelé, la désignation en cours est
    rejouée par `designate` : un siège de la famille exclue est retiré de la
    colonne et remplacé par une famille encore éligible, ou l'attente est
    journalisée. Le travail de désignation reste hors de la transaction de la
    déclaration : la ligne est un fait acquis même si la reprise échoue.
    """
    names = []
    for value in families or ():
        text = str(value or "").strip().lower()
        if not text:
            raise ExclusionError("empty model family")
        if not _FAMILY.fullmatch(text):
            raise ExclusionError("invalid model family %r" % (value,))
        if text not in names:
            names.append(text)
    names = tuple(sorted(names))
    who = work.corrector(cfg, db, actor, what="review family exclusion",
                         history=False)
    item = work.get(db, lot)
    if item is None:
        raise work.WorkError("lot %s not found" % lot)
    if item["state"] in lifecycle.COMPLETED:
        raise work.WorkError("lot %s is %s: no family exclusion to set"
                             % (lot, item["state"]))
    if storage.is_remote(db):
        raise work.WorkError(
            "review family exclusion refused: a mediated session cannot write "
            "it; the pilot sets it from its own host")
    known = _known_families(db, cfg)
    unknown = sorted(set(names) - set(known))
    if unknown:
        raise work.WorkError(
            "review family exclusion refused: unknown model family(ies) %s "
            "(the canon declares %s)"
            % (", ".join(unknown), ", ".join(known) or "none"))
    if names and set(known) <= set(names):
        raise work.WorkError(
            "review family exclusion refused: excluding every declared model "
            "family leaves no independent review possible")
    previous = of_lot(db, lot, cfg=cfg)
    changed = tuple(sorted(previous["families"])) != names
    text = line(names, reason)
    evidence = {"schema": EVIDENCE_SCHEMA, "families": list(names), "actor": who}
    if changed:
        with db.transaction() as tx:
            # Le verrou de la ligne du lot sérialise avec `add_milestone` (qui
            # le prend avant d'insérer un gel et de lire la désignation) : un
            # gel concurrent lit la déclaration écrite ici ou la reprise qui
            # suit voit son jalon achevé, jamais un gel sans l'exclusion.
            tx.execute("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                       (int(lot),))
            tx.execute("INSERT INTO work_item_events (work_item_id, state, note,"
                       " actor, evidence) VALUES (%s, %s, %s, %s, %s::jsonb)",
                       (int(lot), lifecycle.phase(item), text, who,
                        json.dumps(evidence)))
            tx.execute("UPDATE work_items SET updated_at = now() WHERE id = %s",
                       (int(lot),))
    out = {"lot": int(lot), "families": names,
           "previous": tuple(previous["families"]), "actor": who,
           "changed": bool(changed)}
    if complete:
        # #9939 : une exclusion levée rend ses familles au vivier. Leurs
        # sièges absents de la colonne (retirés par l'exclusion) ne doivent
        # pas être relus comme des retraits manuels à la reprise.
        released = tuple(sorted(set(previous["families"]) - set(names)))
        out["designation"] = _complete_designation(cfg, db, int(lot),
                                                   released=released)
    return out


def _complete_designation(cfg, db, lot: int, *, released=()):
    """Rejoue la désignation du dernier gel, sans écrire quand elle n'existe pas.

    Un lot non gelé rend `unfrozen` sans écriture ; un hôte qui ne lit pas de
    canon (désignation automatique absente) ne rejoue rien. `released` nomme
    les familles dont l'exclusion vient d'être levée (#9939).
    """
    from . import review_designation_activation as activation

    if not activation.enabled(cfg):
        return None
    return activation.designate(cfg, db, int(lot), released=released)
