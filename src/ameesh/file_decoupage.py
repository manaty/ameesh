# SPDX-License-Identifier: AGPL-3.0-only
"""#3256 A : remplir la file — le lot de découpage (spec
docs/design/3256-debit-file.md §2, canon §4).

**#11707 (canon §4 signé le 01/01/2027, #275656)** : un agent libre dort ;
aucun lot n'est créé pour occuper un agent ou un forfait. Ce module n'ouvre
donc plus de lot de découpage, n'envoie plus la tâche de sous-usage (#11296),
ni le refus d'une note d'épuisement, ni le repli de l'auditeur (#8388). Un
plan de projet absent (aucune fiche sous `plan/<projet>/`) ou illisible est
l'alerte `roadmap_plan_missing` à l'owner (`plan_alerts`), jamais un lot. Ce
qui suit décrit le lot de découpage encore ouvert d'avant cette règle, lu
jusqu'à sa clôture (sommeil, réveil, note périmée, revue de hold).

Historique. Le 28/10, 32 agents sur une quarantaine étaient au repos, `idle_capacity`
relevait 0 lot démarrable, et aucun rôle n'avait pour tâche de remplir la
file. Ce module était ce geste, déterministe (§7 du canon), joué par la passe
`take` du notifieur :

* **déclencheur** (suivi dans l'état, sans geste depuis #11707) : dans un
  projet, au moins `file.repos_part` des agents réveillables sont au repos et
  le projet n'a aucun lot démarrable, sans interruption depuis `file.repos_s`
  (bloc mécanique du canon, `mechanics`). Bloc absent : rien ne se déclenche ;
* **geste** (retiré, #11707) : un lot `evolution` P1 « Découper la feuille de
  route de <projet> », assigné au pilote du projet (`source` =
  `file-decoupage:<projet>`) ;
* **repli** (retiré, #11707) : l'auditeur recevait un courrier et créait les
  lots une heure après ;
* **feuille de route épuisée** : une note `roadmap: épuisée <projet>` sur le
  lot de découpage ouvert met en sommeil les agents d'exécution au repos du
  projet (pause opérateur posée par `ameesh:file-decoupage`, l'humain
  responsable n'étant que le principal, raison `SLEEP_REASON`, levée
  conditionnelle), jamais un relecteur, un agent critique ni le veilleur
  GitHub désigné du projet (#7476) ; l'alerte
  `roadmap_exhausted` (une par lot, dédoublonnée par le notifieur) prévient
  l'owner ; les hôtes burst sont rendus par le drainage de #3167 B (#4148),
  hors de ce module. Le premier lot démarrable du projet réveille les
  dormeurs. #4525 : une relecture désignée ouverte, ou le dernier relecteur
  disponible d'une famille pendant qu'un gel attend un avis, n'est jamais
  endormi ; le motif d'exemption est journalisé sur le lot de découpage.
  #5129 : un gel arrivé APRÈS la mise en sommeil d'une famille lève le
  mieux classé de cette famille (désignation d'un relecteur) et le
  journalise ici, au lieu de déclarer la famille manquante.
  #4610 : un agent à qui un lot actionnable est attribué, ou qui a reçu un
  courrier non lu de son pilote ou d'un orchestrateur, n'est pas endormi (le
  courrier compte s'il a moins de `file.wake_mail_s`, à défaut `file.repos_s`,
  secondes) ; la pause est levée dès qu'un de ces deux événements arrive,
  avec l'acteur et la raison au journal de la pause. #4619 : la même fenêtre
  de courrier s'applique au sommeil et à la levée, et le journal nomme le lot
  réellement actionnable, pas seulement un lot assigné. #5151 : le sommeil
  nomme aussi au journal les lots attribués qu'une attente planifiée écarte
  (« sleep set aside: <agent>: #N (planned start …) »).
  #7658 : un agent dont la fiche porte un bloc `avatar` n'est jamais endormi :
  son humain le joint par courrier, et un courrier ordinaire ne lèverait pas
  le sommeil (#4610). La pause automatique déjà posée sur un avatar est levée
  à la passe suivante, y compris hors de son équipe ; le motif est journalisé
  sur le lot de découpage, comme pour un relecteur (#4525) ou le veilleur
  GitHub (#7476).
  #6575 : un agent qui doit encore un geste sur un travail engagé n'est pas
  endormi, et le dormeur qui en reçoit un est levé : correction due après un
  verdict bloquant (`due_fixes`, la lecture de `work fixes-owed`), lot ouvert
  qui lui est assigné et membre d'un paquet dont le porteur est ouvert (le
  paquet n'a pas fusionné : son CI peut encore réclamer l'auteur), commande
  `ameesh heavy` qu'il tient sur l'hôte de la passe (les créneaux sont des
  verrous locaux, un autre hôte n'est pas lu ; le motif nomme le créneau,
  jamais la commande, dont l'argv peut porter un secret).
  #6734 : un réveil programmé dû (ou dû dans `WAKE_LEAD_S`) sur un lot
  ouvert de l'agent est aussi un travail engagé : il n'endort pas l'agent et
  lève le dormeur, l'exécuteur délivrant alors le rendez-vous à l'heure.
  #6833 : une relecture demandée sur un artefact hors git (lot sans gel,
  exécutant externe) est enregistrée par une note de lot
  `artifact-review-requested: <agent> sha256:<empreinte>` ; tant qu'aucune
  note `artifact-review-done: <agent> sha256:<empreinte>` ne la suit et que
  le lot reste ouvert, c'est un travail engagé de l'agent cité.
  #8072 : la sonde d'une fenêtre d'hôte ouverte (`return_probe` d'un retour
  `returning` prises fermées, sonde d'un verrou de release vivant) n'est
  jamais endormie, et son sommeil automatique est levé : c'est la seule
  identité qui peut jouer le tour de santé du retour.
* **#4623, la dernière note fait foi** : une note `roadmap: rouverte <projet>`
  postérieure à la dernière `roadmap: épuisée <projet>` désarme le sommeil et
  lève les dormeurs du projet dans la même passe (le geste est journalisé sur
  le lot de découpage, avec l'auteur et la note) ; `roadmap_exhausted` suit la
  même règle. Une note de réouverture antérieure à la dernière note
  d'épuisement ne change rien.

« Au repos » se lit comme `idle_capacity` (#1677 : sans lot actionnable) ;
la durée de 30 min porte sur la condition du projet, suivie dans l'état du
notifieur (`state["queue_fill"]`) : un agent sans lot prend des tours de
courrier toutes les quelques minutes, son dernier tour ne dit pas son repos.

* **#10708, sentinelle et enfants** : seul le lot de découpage porte
  exactement la source `file-decoupage:<projet>` ; un travail issu du
  découpage porte une source enfant distincte,
  `file-decoupage:<projet> #<lot-parent>` (la convention historique), qui
  garde sa filiation sans être pris pour la sentinelle. La sentinelle reste
  un geste du pilote (#4756), jamais pris au repos ; les enfants suivent la
  file commune. `diagnose_split_children` signale les lots existants
  confondus avec la sentinelle et `recover_split_children` les re-source sur
  place, sans toucher au journal ni aux holds. La création par `work.add`
  d'un enfant avec la source exacte d'une sentinelle réelle dérive la source
  enfant de la sentinelle ; une création de sentinelle elle-même (titre du
  découpage ou marque de `_create`) garde toujours sa source exacte, y compris
  après la fermeture de la précédente.
* **#10955, note d'épuisement périmée** : à chaque passe, quand la dernière
  note `roadmap: épuisée <projet>` est contournée par des faits nouveaux, le
  pilote reçoit une alerte `note périmée : #N` (courrier et journal du lot de
  découpage) pour réexaminer sa note. #11120 : seuls les lots **libres**
  (créés sans assignee, démarrables) nés après la note sans y être nommés
  réveillent le pilote ; un lot déjà attribué ou une livraison seule ne le
  réveille pas. Les lots libres observés dans une fenêtre de `STALE_BATCH_S`
  (30 min) sont regroupés en UN courrier qui les liste tous ; la fenêtre
  retient les lots observés libres même s'ils sont attribués avant l'envoi.
  L'état de la feuille de route reste celui du pilote : l'alerte ne rouvre ni
  ne rendort à sa place (un nouveau lot assigné mais non actionnable ne doit
  pas relever le sommeil). #10969 : les véhicules de paquet (source `paquet-horaire`
  #3845, branche `integration/**`, titre de porteur horaire) ne sont ni des
  créations ni des livraisons à réexaminer : ils ne rendent pas la note
  périmée.
* **#11296, #11640** (retirés, #11707) : la tâche bornée « produire N lots
  démarrables » sur forfait sous-utilisé, le refus d'une note d'épuisement
  tant qu'un lot d'intake attend, et la datation d'office d'un hold jusqu'à
  la prochaine tâche de sous-usage.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from . import creation_gate, planned_waits, storage
from . import sous_utilisation as su
from . import work
from . import work_lifecycle as lifecycle
from .agent_pause import FILE_DECOUPAGE_ACTOR as SLEEP_ACTOR

#: identité du lot de découpage d'un projet (un seul ouvert)
SOURCE_PREFIX = "file-decoupage:"
#: #10708 : la sentinelle porte exactement `file-decoupage:<projet>` ; un
#: enfant du découpage porte `file-decoupage:<projet> #<lot-parent>`.
_PROJECT_TOKEN = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
SENTINEL_SOURCE_RE = re.compile(
    r"^" + re.escape(SOURCE_PREFIX) + r"(" + _PROJECT_TOKEN + r")$")
CHILD_SOURCE_RE = re.compile(
    r"^" + re.escape(SOURCE_PREFIX) + r"(" + _PROJECT_TOKEN + r")\s+#(\d+)$")
#: motif Postgres équivalent à `SENTINEL_SOURCE_RE` (debit, empreintes)
SENTINEL_SOURCE_SQL = r"^file-decoupage:[A-Za-z0-9][A-Za-z0-9_.-]*$"
#: marque de création d'une vraie sentinelle (`_create`)
SENTINEL_CREATION_MARK = "created (#3256 A:"
#: préfixe de la note de reprise d'un enfant (#10708)
RECOVERY_NOTE_PREFIX = "split child source recovered:"
#: l'acteur des gestes du découpage (sommeil, repli) ; les deux
#: déclencheurs du repli signent du même acteur, pour que la clé
#: d'idempotence désigne bien le même courrier (#8388).
DECOUPAGE_ACTOR = SLEEP_ACTOR
#: repli de l'auditeur : une heure après le dernier mouvement (§2.2, 3)
FALLBACK_S = 3600.0
#: #8198 : le pilote écrit sa raison sous `hold:` (et la levée sous
#: `unhold:`), et la sentinelle de feuille de route vit dans cette raison :
#: `hold: roadmap: épuisée nexlink — …`. Le préfixe de retenue est donc
#: facultatif devant les deux sentinelles, jamais exigé.
HOLD_WRAPPER = r"(?:(?:un)?hold:\s*)?"
#: #8283 : la raison du hold est souvent une fenêtre d'observation
#: (`planned_waits`, #4235, #6888) : `hold: fenêtre : roadmap: épuisée
#: nexlink …`. Le préfixe de fenêtre, s'il est **immédiatement** suivi de la
#: sentinelle, est donc facultatif lui aussi ; une autre cause avant
#: `roadmap:` (`hold: fenêtre : relecture, roadmap: …`) n'en est pas une.
WINDOW_WRAPPER = (r"(?:(?:fen[êe]tre(?:\s+d['’]observation)?|observation\s+window"
                  r"|observation|window)\s*:\s*)?")
#: les deux conventions, dans cet ordre, pour tous les lecteurs (journal,
#: sommeil, alertes ; le SQL du débit en porte la copie `debit._SENTINEL_SQL_RE`)
SENTINEL_WRAPPER = HOLD_WRAPPER + WINDOW_WRAPPER
#: la note du pilote (§1, « Feuille de route épuisée »)
EXHAUSTED_PREFIX = "roadmap: épuisée"
EXHAUSTED_RE = re.compile(r"^\s*" + SENTINEL_WRAPPER + r"roadmap\s*:\s*épuisée\s+(\S+)",
                          re.IGNORECASE)
#: #4623 : la note qui rouvre la feuille de route ; deux orthographes déclarées
REOPENED_PREFIX = "roadmap: rouverte"
REOPENED_RE = re.compile(r"^\s*" + SENTINEL_WRAPPER + r"roadmap\s*:\s*r(?:é)?ouverte\s+(\S+)",
                         re.IGNORECASE)
#: toutes les notes de feuille de route, lues par un seul filtre : les deux
#: formes sont ensuite départagées par leur ordre dans le journal. Le filtre
#: est celui des deux parseurs ci-dessus et de la requête du débit
#: (`debit._ROADMAP_SQL` : `ltrim(note) ~* '^<SENTINEL_WRAPPER>roadmap\s*:'`) :
#: préfixe de retenue et de fenêtre facultatifs, casse et blancs libres. Un `LIKE 'roadmap:%'`
#: du store, exact et sensible à la casse, ferait diverger le journal (#8198,
#: revue B).
ROADMAP_NOTE_RE = re.compile(r"^\s*" + SENTINEL_WRAPPER + r"roadmap\s*:",
                             re.IGNORECASE)
#: raison de la pause opérateur posée par le sommeil, levée par elle seule
SLEEP_REASON = "roadmap: épuisée %s (#3256 §2.3)"
#: #4623 : raison journalisée à la levée automatique due à une réouverture
REOPEN_REASON = "roadmap: rouverte %s (#3256 §2.3)"
#: #4525 : reconnaissance de CETTE pause, pour l'alerte (une raison humaine qui
#: ressemblerait au texte ne doit pas être prise pour le sommeil automatique) ;
#: le projet est capturé pour retrouver les dormeurs d'un projet sans mesure
SLEEP_REASON_RE = re.compile(r"^roadmap\s*:\s*épuisée\s+(\S+)\s+\(#3256\s+§2\.3\)$")
#: #4623 : marque de la levée journalisée sur le lot de découpage, une fois
#: par note de réouverture
REOPEN_MARK = "sleep lifted: roadmap reopened"
#: #10955 : préfixe de la note d'alerte « note périmée : #N » sur le lot de
#: découpage ; la suite porte l'id de la note d'épuisement et la signature des
#: faits nouveaux. Elle ne commence pas par `roadmap:` : elle ne change ni
#: l'état de la feuille de route ni le hold du pilote.
STALE_NOTE_PREFIX = "exhausted note stale:"
#: #11120 : fenêtre (secondes) de regroupement des lots libres qui rendent une
#: note d'épuisement périmée : un seul courrier les liste au pilote.
STALE_BATCH_S = 1800.0
#: #11120 : clé de l'état du notifieur qui retient la fenêtre par lot de
#: découpage : `{<lot>: {"event": id, "since": ts, "lots": [ids]}}` ; la
#: liste garde les lots libres observés pendant la fenêtre.
STALE_STATE_KEY = "stale_note_alerts"
#: #11120 : lecture de la marque de trace sur le lot de découpage
#: (`exhausted note stale: #<event> d<livrés>-c<créés>`) pour savoir quels
#: lots libres ont déjà été nommés dans une alerte.
_STALE_MARK_RE = re.compile(
    r"^" + re.escape(STALE_NOTE_PREFIX)
    + r"\s+#(\d+)\s+d([0-9_]*)-c([0-9_]*)")
#: #10955 : références de lot `#N` dans une note ; `repo#N` ou `mot#N` n'en
#: est pas une (seul un `#` précédé d'un non-mot, hors `#`, compte) ;
#: `#A/#B` donne bien les deux lots.
LOT_REF_RE = re.compile(r"(?<![\w#])#(\d+)")
#: préfixe de la note d'exemption écrite sur le lot de découpage
SLEEP_EXEMPT_PREFIX = "sleep exempted:"
#: #5149, #6010 : les motifs d'exemption qui tiennent un siège de relecture.
REVIEW_SEAT_WHY = ("designated review pending", "only eligible reviewer")
#: #5129 : préfixe de la levée motivée par un gel qui manque une famille
WAKE_REVIEW_PREFIX = "sleep lifted for review:"
#: #5151 : lots attribués écartés au moment du sommeil, et pourquoi
SLEEP_SET_ASIDE_PREFIX = "sleep set aside:"
#: #4610 : préfixe de la raison de levée automatique, au journal des pauses
SLEEP_LIFT_PREFIX = "automatic sleep lifted:"
#: #4610 : courriers relus par agent pour retrouver le dernier envoi du pilote
#: ou d'un orchestrateur (les plus récents d'abord, `mail.history`)
MAIL_HISTORY_LIMIT = 200
#: #4619 : non-lus actifs relus en plus de l'historique (du plus ancien au plus
#: récent, `mail.unread_active`) : un courrier pertinent plus vieux que les
#: derniers courriers lus ou passifs ne doit pas être masqué. L'opération est
#: au contrat médié (contrairement à `mail.unread`), donc le repli garde la
#: même lecture sur un exécuteur médié.
MAIL_UNREAD_LIMIT = 200
#: #6734 : avance de la levée sur un réveil programmé (`ameesh work wake`,
#: `--wake-at`) : le dormeur est levé un peu avant l'échéance, pour que
#: l'exécuteur la délivre à l'heure (sa relecture des réveils est de 10 s,
#: la passe du notifieur de l'ordre de la minute). La même avance vaut pour
#: le sommeil, sinon l'agent levé serait rendormi avant son rendez-vous.
WAKE_LEAD_S = 120.0
#: #6833 : relecture d'un artefact hors git (dossier d'exécutant externe, lot
#: sans gel), demandée et close par des notes du lot, jamais par courrier.
#: L'empreinte est un sha256 (abrégé à 8 caractères au moins) ; `done` vaut
#: pour la même empreinte (préfixe commun) et la même relecture.
ARTIFACT_REVIEW_PREFIX = "artifact-review-requested:"
ARTIFACT_DONE_PREFIX = "artifact-review-done:"
_ARTIFACT_NOTE_RE = re.compile(
    r"^\S+\s+([A-Za-z0-9_.:@-]+)\s+sha256:([0-9a-fA-F]{8,64})\b")
#: état du notifieur : `{projet: début de la condition}`
STATE_KEY = "queue_fill"
def is_sleep_reason(reason) -> bool:
    """#4525 : la raison est-elle exactement celle du sommeil automatique ?

    L'alerte de pause opérateur s'en sert pour ne pas demander à l'owner de
    mettre fin à une maintenance qui n'a jamais eu lieu, et pour dire que le
    premier lot démarrable lève le sommeil.
    """
    return bool(SLEEP_REASON_RE.match(str(reason or "").strip()))


def project_of_sleep_reason(reason) -> str:
    """#4610 : le projet que porte la raison du sommeil ("" si inconnu)."""
    match = SLEEP_REASON_RE.match(str(reason or "").strip())
    return match.group(1) if match else ""


def source_of(project: str) -> str:
    return SOURCE_PREFIX + project


def sentinel_project(source) -> str | None:
    """Le projet si `source` est exactement la sentinelle
    `file-decoupage:<projet>`, sinon None (#10708 : un enfant ou une vieille
    source suffixée ` #<parent>` n'en est pas une)."""
    match = SENTINEL_SOURCE_RE.match(str(source or ""))
    return match.group(1) if match else None


def is_sentinel_source(source) -> bool:
    return sentinel_project(source) is not None


def child_source_of(project: str, parent_id: int) -> str:
    """Source enfant distincte et fidèle : `file-decoupage:<projet> #<parent>`."""
    return "%s%s #%d" % (SOURCE_PREFIX, project, int(parent_id))


def child_filiation(source) -> tuple[str, int] | None:
    """`(projet, lot-parent)` d'une source enfant, ou None."""
    match = CHILD_SOURCE_RE.match(str(source or ""))
    if not match:
        return None
    return match.group(1), int(match.group(2))


def is_child_lot(item: dict | None) -> bool:
    return child_filiation((item or {}).get("source")) is not None


def is_split_lot(item: dict | None) -> bool:
    """#4756 : un lot de découpage (`file-decoupage:<projet>`) est un geste du
    pilote : hors file d'équipe (#540) à son attribution, jamais pris par un
    exécutant au repos (L165). #10708 : seule la sentinelle exacte, jamais un
    enfant `file-decoupage:<projet> #<parent>` ni une autre source préfixée."""
    return is_sentinel_source((item or {}).get("source"))


def _split_title_prefix(project: str) -> str:
    return "Découper la feuille de route de %s" % project


def _title_is_split(project: str, title) -> bool:
    text = str(title or "")
    prefix = _split_title_prefix(project)
    return text == prefix or text.startswith(prefix + " ")


def is_sentinel_lot(db, item: dict | None) -> bool:
    """#10708 : le lot est-il la vraie sentinelle du projet, et pas un enfant
    qui aurait hérité de sa source exacte ? La sentinelle se reconnaît à sa
    source exacte et à son titre (`title_of`) ou à sa marque de création ;
    un enfant garde un autre titre et une note de création ordinaire."""
    row = item or {}
    project = sentinel_project(row.get("source"))
    if not project:
        return False
    if _title_is_split(project, row.get("title")):
        return True
    note = row.get("creation_note")
    if note is None and db is not None and row.get("id") is not None:
        try:
            rows = db.query(
                "SELECT note FROM work_item_events WHERE work_item_id = %s"
                " ORDER BY id LIMIT 1", (int(row["id"]),))
            note = str(rows[0].get("note") or "") if rows else ""
        except Exception:  # noqa: BLE001 - sans note, le titre décide
            note = ""
    return SENTINEL_CREATION_MARK in str(note or "")


def _sentinel_like_row(row: dict, creation_note: str = "") -> bool:
    project = sentinel_project((row or {}).get("source"))
    if not project:
        return False
    if _title_is_split(project, (row or {}).get("title")):
        return True
    return SENTINEL_CREATION_MARK in str(
        creation_note or (row or {}).get("creation_note") or "")


def _sentinel_parent(child: dict, sentinels: list) -> dict | None:
    """Le parent sentinelle le plus probable d'un enfant confondu (#10708) :
    une référence `#N` citée qui désigne une sentinelle du projet d'abord,
    sinon la dernière sentinelle existant à sa création, sinon la plus
    proche ; None sans sentinelle."""
    if not sentinels:
        return None
    ident = int(child["id"])
    by_id = {int(row["id"]): row for row in sentinels if int(row["id"]) != ident}
    if not by_id:
        return None
    text = " ".join(str(child.get(key) or "")
                    for key in ("title", "body", "creation_note"))
    cited = sorted({int(number) for number in re.findall(r"#(\d+)", text)} & set(by_id))
    if cited:
        return by_id[cited[-1]]
    created = float(child.get("created_ts") or 0.0)
    if created:
        before = [row for row in by_id.values()
                  if float(row.get("created_ts") or 0.0) <= created]
        if before:
            return max(before, key=lambda row: (
                float(row.get("created_ts") or 0.0), int(row["id"])))
    earlier = [row for row in by_id.values() if int(row["id"]) < ident]
    if earlier:
        return max(earlier, key=lambda row: int(row["id"]))
    return min(by_id.values(), key=lambda row: abs(int(row["id"]) - ident))


def diagnose_split_children(db, *, project: str | None = None) -> list[dict]:
    """#10708 : les lots qui portent encore la source exacte d'une sentinelle
    sans en être la sentinelle (enfants confondus), avec leur parent probable
    et la source enfant proposée. Lecture seule."""
    rows = db.query(
        "SELECT id, title, body, state, source, app, assignee,"
        " extract(epoch FROM created_at)::float8 AS created_ts"
        " FROM work_items WHERE source LIKE %s ORDER BY id",
        (SOURCE_PREFIX + "%",))
    candidates = []
    for row in rows or ():
        proj = sentinel_project(row.get("source"))
        if not proj or (project and proj != project):
            continue
        candidates.append(dict(row, project=proj))
    if not candidates:
        return []
    ids = [int(row["id"]) for row in candidates]
    marks = ", ".join(["%s"] * len(ids))
    creation = {}
    for row in db.query(
            "SELECT DISTINCT ON (work_item_id) work_item_id, note"
            " FROM work_item_events WHERE work_item_id IN (" + marks + ")"
            " ORDER BY work_item_id, id", tuple(ids)) or ():
        creation[int(row["work_item_id"])] = str(row.get("note") or "")
    by_project: dict[str, list] = {}
    for row in candidates:
        ident = int(row["id"])
        row["creation_note"] = creation.get(ident, "")
        by_project.setdefault(row["project"], []).append(row)
    out = []
    for proj in sorted(by_project):
        lots = by_project[proj]
        sentinels = [row for row in lots if _sentinel_like_row(row)]
        sentinel_ids = {int(row["id"]) for row in sentinels}
        for row in sorted(lots, key=lambda item: int(item["id"])):
            ident = int(row["id"])
            if ident in sentinel_ids:
                continue
            parent = _sentinel_parent(row, sentinels)
            parent_id = int(parent["id"]) if parent else None
            old_source = str(row.get("source") or "")
            out.append({
                "id": ident,
                "project": proj,
                "title": row.get("title") or "",
                "state": row.get("state") or "",
                "source": old_source,
                "parent": parent_id,
                "parent_title": (parent or {}).get("title") or "",
                "proposed_source": (child_source_of(proj, parent_id)
                                    if parent_id is not None else None),
                "recoverable": parent_id is not None,
            })
    return out


def recover_split_children(db, *, project: str | None = None, dry_run: bool = True,
                           actor: str = DECOUPAGE_ACTOR) -> list[dict]:
    """#10708 : re-source sur place les enfants confondus avec la sentinelle
    (`file-decoupage:<projet> #<parent>`). Seule la colonne `source` change et
    une note de reprise est ajoutée au journal ; les autres événements, les
    holds, les liens et la filiation sont conservés. `dry_run` par défaut."""
    entries = diagnose_split_children(db, project=project)
    out = []
    for entry in entries:
        result = dict(entry)
        if not entry.get("recoverable") or not entry.get("proposed_source"):
            result.update(recovered=False,
                          reason="no parent sentinel of the project")
            out.append(result)
            continue
        if dry_run:
            result.update(recovered=False, dry_run=True)
            out.append(result)
            continue
        with db.transaction() as tx:
            rows = tx.query(
                "SELECT id, state, source FROM work_items WHERE id = %s FOR UPDATE",
                (int(entry["id"]),))
            if not rows:
                result.update(recovered=False, reason="lot no longer exists")
            elif str(rows[0].get("source") or "") != str(entry["source"]):
                result.update(recovered=False,
                              reason="source changed since diagnosis")
            else:
                new_source = str(entry["proposed_source"])
                tx.execute("UPDATE work_items SET source = %s WHERE id = %s",
                           (new_source, int(entry["id"])))
                note = ("%s %s -> %s (parent #%d, filiation and holds preserved)"
                        % (RECOVERY_NOTE_PREFIX, entry["source"], new_source,
                           int(entry["parent"])))
                storage.of(tx).work.note(
                    int(entry["id"]), rows[0].get("state") or "",
                    note, actor)
                result.update(recovered=True, new_source=new_source)
        out.append(result)
    return out


def is_sentinel_creation(project: str, *, title="", note="") -> bool:
    """#10708 : la création se déclare-t-elle elle-même comme la sentinelle ?
    Même reconnaissance que `is_sentinel_lot` : titre du découpage (`title_of`)
    ou marque de création de `_create`."""
    text = str(title or "")
    if _title_is_split(project, text):
        return True
    if text.startswith("Découper la feuille de route"):
        return True
    return SENTINEL_CREATION_MARK in str(note or "")


def normalize_creation_source(db, source: str, *, title="", note="") -> str:
    """#10708 : à la création par `work.add`, distinguer explicitement la
    sentinelle de ses enfants.

    * Une création de sentinelle (titre du découpage ou marque de création de
      `_create`) garde toujours sa source exacte, même après la fermeture de
      la précédente : le cycle sentinelle fermée puis nouvelle sentinelle ne
      produit jamais un enfant prenable ni une sentinelle indiscernable.
    * Un enfant (titre ordinaire, sans marque de sentinelle) qui porte la
      source exacte d'une sentinelle réelle existante reçoit la source enfant
      `file-decoupage:<projet> #<parent>` : il garde sa filiation sans être
      confondu avec la sentinelle.
    * Sans sentinelle réelle portant exactement cette source, la source est
      rendue telle quelle (fixture, sentinelle manuelle, enfant orphelin) :
      un enfant confondu n'est jamais pris pour un parent."""
    project = sentinel_project(source)
    if not project:
        return source
    if is_sentinel_creation(project, title=title, note=note):
        return source
    try:
        rows = list(storage.of(db).work.by_source(source))
    except Exception:  # noqa: BLE001 - lecture impossible : ne renomme pas
        return source
    # `by_source` compare sans la casse ; le parent doit porter exactement la
    # source sentinelle demandée, casse comprise.
    rows = [row for row in rows if str(row.get("source") or "") == source]
    sentinels = [row for row in rows if is_sentinel_lot(db, row)]
    if not sentinels:
        return source
    try:
        parent_id = max(int(row["id"]) for row in sentinels)
    except (KeyError, TypeError, ValueError):
        return source
    return child_source_of(project, parent_id)


def title_of(project: str, count: int) -> str:
    return ("Découper la feuille de route de %s : des lots démarrables pour %d agent(s)"
            % (project, count))


def params(cfg):
    """Le bloc `file` compilé du canon appliqué, ou None (absent, illisible) :
    sans paramètres déclarés, rien ne se déclenche."""
    from . import mechanics
    try:
        return mechanics.configured(cfg).queue_fill
    except Exception:  # noqa: BLE001 - canon illisible : aucun geste supposé
        return None


@dataclass
class Measure:
    project: str
    wakeable: list = field(default_factory=list)
    idle: list = field(default_factory=list)
    startable: list = field(default_factory=list)
    #: #8119 : les paniers de la file d'amélioration que L165 peut prendre
    #: maintenant. Un panier n'est pas un « lot de roadmap » (il n'appelle pas
    #: de découpage), mais il occupe un agent au repos : le sommeil
    #: « feuille de route épuisée » ne doit pas retirer la capacité tant qu'il
    #: attend un preneur (constat du 22/11 : des paniers 6 à 11 h sans
    #: assigné pendant que les exécutants dormaient).
    baskets: list = field(default_factory=list)

    def share(self) -> float:
        return len(self.idle) / len(self.wakeable) if self.wakeable else 0.0

    def to_dict(self) -> dict:
        return {"project": self.project, "wakeable": list(self.wakeable),
                "idle": list(self.idle), "startable": list(self.startable),
                "baskets": list(self.baskets), "share": round(self.share(), 3)}


def wakeable(listing: list, canons, *, configured: bool, closed_hosts=()) -> list:
    """§1 : les agents d'exécution réveillables — mode `execute`, ni
    éphémères, ni arrêtés, ni en pause (budget ou opérateur), ni chat de
    l'owner, ni critiques ou relecteurs (rôles critiques du canon ; un
    verdict inconnu vaut critique, `critical_verdict`). Un agent retiré
    (`retired_ts` : le retrait laisse statut, mode et bail) ou sans exécuteur
    vivant n'est pas une capacité : il diluerait la part au repos.

    #5867 : `closed_hosts` (`host_lifecycle.closed_hosts`) ne sont pas des
    agents réveillables — leur hôte n'ouvrira pas de tour (drainage, hôte
    perdu, porte fermée, pause de l'owner). Les compter diluerait la part au
    repos et le découpage (#5122) créerait des lots pour une capacité absente.

    #7174 : un agent dont la fiche porte le rôle `relecture` n'est pas une
    capacité de feuille de route, même quand aucun avis n'est dû à cet
    instant : un gel peut le désigner à tout moment, et le sommeil
    « feuille de route épuisée » ne doit jamais retirer un siège de relecture
    (§2.3, `AUDITEUR.md` « Capacité au repos »). Le rôle est lu sur la fiche
    (`review_designation.reviewer_role`), pas sur le nom.

    #8199 : un agent dont le `status_text` dit `auth_blocked` (L226b) ne prend
    aucun tour avant le retour d'un compte sain ; il n'est pas une capacité,
    même si son statut est resté `idle`. Une pause courte (marqueur d'échec
    d'un tour, `rate_limited` d'une minute) reste, elle, réveillable (#4491).
    """
    closed = {str(host) for host in (closed_hosts or ())}
    return [row for row in listing
            if exclusion(row, canons, configured=configured,
                         closed_hosts=closed) is None]


def exclusion(row, canons, *, configured: bool, closed_hosts=()) -> str | None:
    """La raison qui écarte `row` de `wakeable`, ou None s'il est réveillable.

    #10507 : le débit dit pourquoi un exécuteur vivant n'est pas compté
    (`critique`, `relecture`…), pour qu'un 0/0 ne se lise pas comme un projet
    sans exécutant. L'ordre des refus est celui de `wakeable` : la première
    raison rencontrée est rendue."""
    from .chat import is_chat_agent
    from . import review_designation as rd
    if row.get("ephemeral"):
        return "éphémère"
    if is_chat_agent(row):
        return "chat"
    if row.get("retired_ts"):
        return "retiré"
    if row.get("host") in {str(host) for host in (closed_hosts or ())}:
        return "hôte fermé"
    if not su._awake_runner(row):
        return "sans exécuteur vivant"
    if (row.get("mode") or "execute") != "execute":
        return "mode %s" % row.get("mode")
    state = su._state(row)
    if state in ("stopped", "paused"):
        return "arrêté" if state == "stopped" else "en pause"
    # #8199 (partie b de #8201) : un agent dont la ligne dit `auth_blocked`
    # (L226b, `status_text` préfixé) ne prend aucun tour tant que le
    # compte n'est pas sain — même si son statut est resté `idle`. Le
    # compter diluerait la part au repos et le découpage ouvrirait des
    # lots pour une capacité qui ne peut pas les porter.
    if str(row.get("status_text") or "").strip().lower().startswith(
            rd.AUTH_BLOCKED_PREFIX):
        return "auth_blocked"
    critical, _unknown = su.critical_verdict(row, canons, configured=configured)
    if critical:
        return "critique"
    if rd.reviewer_role(row):
        return "relecture"
    return None


def measure(listing: list, lots: list, waits: dict, now: float, canons, *,
            configured: bool, footprint: dict | None = None,
            closed_hosts=(), baskets=(), projects=()) -> dict:
    """`{projet: Measure}` pour chaque projet d'au moins un agent réveillable,
    et pour chaque projet de `projects` (#8364).

    Au repos : `idle_agents` (sans lot actionnable, #1677). Démarrable : un
    lot ouvert sans assigné ni exécutant externe, hors file d'amélioration,
    qu'aucune attente planifiée ne retient et que la garde d'empreinte
    n'occupe pas (`split_startable`, #3185/#4699) ; `footprint` est la
    lecture partagée `sous_utilisation.footprint_blockers` (#4717).

    #5867 : `closed_hosts` (`host_lifecycle.closed_hosts`) sortent de la
    capacité — un hôte en drainage ne réveillera personne.

    #8119 : `baskets` (la file d'amélioration prête, `work.backlog`) sont du
    travail pour un agent au repos. Un panier de l'équipe n'appelle pas un
    découpage, mais il interdit le sommeil « feuille de route épuisée » tant
    qu'il attend : sans cela, les dormeurs ne sont jamais candidats à sa
    prise, et il reste sans assigné jusqu'au prochain lot de roadmap.

    #8364 : `projects` (les projets endormis, `sleeping_projects`) reçoivent
    une mesure même sans agent réveillable — les dormeurs sont en pause, donc
    hors de `wakeable`. Sans elle, un projet dont tous les exécutants dorment
    n'aurait ni lot démarrable ni panier, et le premier lot libéré (empreinte,
    prérequis) ne lèverait pas le sommeil. Leur `wakeable` reste vide : la
    condition de découpage (`held`) ne les retient pas."""
    from . import projects as projects_mod
    pool = wakeable(listing, canons, configured=configured,
                    closed_hosts=closed_hosts)
    names = {row["name"] for row in pool}
    idle = {row["name"] for row in su.idle_agents(
        listing, now, 0.0, waiting_free=True, actionable_idle=True,
        closed_hosts=closed_hosts)
        if row["name"] in names}
    startable, _blocked = su.split_startable(su.waiting_project_lots(lots), waits,
                                             footprint)
    out: dict = {project: Measure(project) for project in projects or ()}
    for row in pool:
        for project in projects_mod.agent_projects(row):
            item = out.setdefault(project, Measure(project))
            item.wakeable.append(row["name"])
            if row["name"] in idle:
                item.idle.append(row["name"])
    for lot in startable:
        project = projects_mod.lot_project(lot)
        if project in out:
            out[project].startable.append(int(lot["id"]))
    # #8119 : un panier prêt est du travail prenable par L165 ; il compte
    # dans la condition de sommeil, pas dans le déclencheur de découpage.
    for item in baskets or ():
        project = projects_mod.lot_project(item)
        if project in out:
            out[project].baskets.append(int(item["id"]))
    for item in out.values():
        item.wakeable.sort()
        item.idle.sort()
        item.startable.sort()
        item.baskets.sort()
    return out


def held(measures: dict, since: dict, now: float, part: float, repos_s: float) -> tuple:
    """(projets dont la condition tient depuis `repos_s`, nouvel état).

    Condition : au moins `part` des réveillables au repos ET aucun lot
    démarrable ni panier prenable (#8119 : un panier qui attend un preneur
    occupe la capacité, il ne demande pas un découpage mais interdit le
    sommeil). L'état garde le début de chaque condition en cours ; une
    condition interrompue repart de zéro."""
    state = {}
    due = []
    for project, item in sorted(measures.items()):
        if not item.wakeable or item.startable or item.baskets or item.share() < part:
            continue
        start = float(since[project]) if project in since else now
        state[project] = start
        if now - start >= repos_s:
            due.append(project)
    return due, state


#: états rendus par `roadmap_state`
EXHAUSTED_STATE = "exhausted"
REOPENED_STATE = "reopened"


def _roadmap_order(notes: list) -> list:
    """Les notes dans l'ordre du journal quand il est lisible (#4623).

    Les lignes de `events_noted` portent leur `id`, monotone pour un lot ; une
    liste sans `id` (appel direct, test) garde son ordre d'entrée, qui est
    celui du journal par contrat."""
    rows = list(notes or ())
    if rows and all(row.get("id") is not None for row in rows):
        rows.sort(key=lambda row: int(row.get("id") or 0))
    return rows


def roadmap_notes(db, item_id: int) -> list:
    """Les notes de feuille de route du lot, de la plus ancienne à la plus
    récente (#4623).

    Un seul filtre (`ROADMAP_NOTE_RE`) suffit : les formes épuisée/rouverte
    sont départagées par `roadmap_state`, dans l'ordre du journal (`id`
    d'événement, stable et monotone pour un lot). #8198 : la sentinelle peut
    être écrite dans la raison d'un `hold:`/`unhold:` ; le filtre est celui
    des parseurs et du SQL du débit — casse et blancs libres —, jamais un
    `LIKE` de préfixe exact, qui laisserait le journal (et le sommeil) voir
    moins que le débit (revue B)."""
    rows = [row for row in work.events(db, int(item_id), None) or ()
            if ROADMAP_NOTE_RE.match(str((row or {}).get("note") or ""))]
    return _roadmap_order(rows)


def roadmap_state(notes: list, project: str) -> str | None:
    """L'état de la feuille de route de `project` : `exhausted`, `reopened`,
    ou None sans note qui nomme le projet (#4623).

    `notes` est lue dans l'ordre chronologique et **la dernière note qui nomme
    le projet fait foi** : une réouverture postérieure à la dernière note
    d'épuisement désarme le sommeil, et inversement. C'est ce que le pilote
    attend en notant `roadmap: rouverte <projet>` ; avant #4623, la seule
    présence d'une note d'épuisement rendait le sommeil définitif jusqu'au
    classement du lot de découpage."""
    state = None
    for row in _roadmap_order(notes):
        note = str((row or {}).get("note") or "")
        match = EXHAUSTED_RE.match(note)
        if match and match.group(1).strip(".,;:") == project:
            state = EXHAUSTED_STATE
            continue
        match = REOPENED_RE.match(note)
        if match and match.group(1).strip(".,;:") == project:
            state = REOPENED_STATE
    return state


def exhausted_since(notes: list, project: str) -> float:
    """#6010 : l'instant de la dernière note d'épuisement du projet (0 sans
    note datée) ; les traces d'exemption valent pour cet épuisement-là.

    #6215 : public, partagé avec le débit (`debit._roadmap_verdicts`) : les
    deux lecteurs datent l'épuisement par la même fonction, jamais par une
    copie du filtre."""
    since = 0.0
    for row in _roadmap_order(notes):
        match = EXHAUSTED_RE.match(str((row or {}).get("note") or ""))
        if match and match.group(1).strip(".,;:") == project:
            # #6215 : le journal (`created_ts`) et la lecture SQL du débit
            # (`at_ts`) portent le même instant sous deux noms ; la fonction
            # partagée lit les deux, jamais un tri de notes séparé.
            since = float((row or {}).get("created_ts")
                          or (row or {}).get("at_ts") or 0.0)
    return since


def last_exhausted_note(notes: list, project: str) -> dict | None:
    """#10955 : la dernière note `roadmap: épuisée <projet>` du journal, ou
    None. Même ordre (`id` du journal) et même filtre que `roadmap_state`."""
    found = None
    for row in _roadmap_order(notes):
        match = EXHAUSTED_RE.match(str((row or {}).get("note") or ""))
        if match and match.group(1).strip(".,;:") == project:
            found = row
    return found


def referenced_lots(text) -> list[int]:
    """#10955 : les numéros de lots cités `#N` dans une note, dans l'ordre
    d'apparition et sans doublon. `repo#N` (ticket, décision collée à un mot)
    n'est pas une référence de lot ; un numéro qui ne désigne aucun lot est
    ignoré plus loin par la lecture du lot."""
    out: list[int] = []
    for match in LOT_REF_RE.finditer(str(text or "")):
        ident = int(match.group(1))
        if ident not in out:
            out.append(ident)
    return out


#: #10969 : préfixe de la source de la minuterie des paquets horaires (#3845),
#: un véhicule de paquet même si sa branche `integration/**` manque
HOURLY_PACKET_SOURCE_PREFIX = "paquet-horaire"


def is_packet_vehicle(lot) -> bool:
    """#10969 : le lot est-il un véhicule de paquet ?

    La marque durable est la branche d'un paquet (`integration/**`,
    `packet_guard.is_packet_branch`), comme pour le reste du mesh ; le titre
    ou la branche d'un porteur (`packet_composition.is_carrier`, `Paquet
    horaire h-…`) et la source de la minuterie horaire (#3845,
    `paquet-horaire …`) le reconnaissent aussi. Un lot ordinaire n'en est
    jamais un, même nommé comme condition ou déjà confié dans la note."""
    if not isinstance(lot, dict):
        return False
    from . import packet_composition, packet_guard
    branch = str(lot.get("branch") or "")
    if packet_guard.is_packet_branch(branch):
        return True
    if packet_composition.is_carrier(
            branch=branch, title=str(lot.get("title") or "")):
        return True
    return (str(lot.get("source") or "").strip().lower()
            .startswith(HOURLY_PACKET_SOURCE_PREFIX))


def _delivered_since(db, ident: int, since: float) -> bool:
    """#10955 : le lot `ident` est-il livré depuis `since` ?

    « Livré » se lit sur l'état courant (`delivered`/`merged`/`promoted`, ou
    `closed` avec `delivered`/`done`) puis sur ses jalons non annulés : un
    jalon de livraison postérieur à la note. Les notes postérieures d'un lot
    déjà livré ne comptent pas — ce sont des événements, pas un fait de
    livraison. #10969 : un véhicule de paquet (livraison de paquet, pas un lot
    de travail) ne compte pas. Une lecture en échec ne conclut pas (le doute
    n'accuse pas)."""
    try:
        item = work.get(db, int(ident))
    except Exception:  # noqa: BLE001 - lecture en échec : pas de conclusion
        return False
    if item is None or lifecycle.is_follow_up(item) or is_packet_vehicle(item):
        return False
    state = str(item.get("state") or "")
    reason = str(item.get("close_reason") or "")
    closed_delivered = (state == lifecycle.CLOSED
                        and reason in ("delivered", "done"))
    if state not in lifecycle.DELIVERED and not closed_delivered:
        return False
    kinds = ("closed", "delivered") if closed_delivered else ("merged", "delivered")
    try:
        marks = storage.of(db).work.milestones(int(ident), None) or ()
    except Exception:  # noqa: BLE001 - lecture en échec : pas de conclusion
        return False
    for mark in marks:
        if (mark or {}).get("annulled"):
            continue
        if str((mark or {}).get("kind") or "") not in kinds:
            continue
        if float((mark or {}).get("at_ts") or 0.0) > float(since):
            return True
    return False


def _free_lot(lot) -> bool:
    """#11120 : le lot est-il libre (créé sans assignee, démarrable) ?

    Un lot déjà attribué ou réservé à un exécutant externe n'attend pas un
    preneur : son existence ne réveille pas le pilote. Le prédicat détaillé
    (attentes planifiées, empreinte) reste celui de `measure` (`startable`),
    ce repli ne sert qu'aux appels directs."""
    if not isinstance(lot, dict):
        return False
    if (lot.get("assignee") or "").strip():
        return False
    if (lot.get("external_executor") or "").strip():
        return False
    if lot.get("state") not in lifecycle.ACTIVE:
        return False
    return not su.is_backlog_item(lot)


def stale_exhaustion(db, notes: list, project: str, split: dict,
                     lots: list, *, startable=None) -> dict | None:
    """#10955 : la note d'épuisement de `project` est-elle périmée ?

    La dernière note `roadmap: épuisée <projet>` fait foi par sa date
    (`created_ts`/`at_ts`). Elle est périmée si un lot qu'elle nomme (`#N`)
    a été livré depuis, ou si un lot **libre** du projet (créé sans assignee,
    démarrable ; hors découpage, suivis et véhicules de paquet, #10969) a
    été créé après elle sans y être nommé. #11120 : seuls les lots libres
    créés déclenchent une alerte ; `delivered` reste lu pour mémoire mais ne
    réveille jamais seul (`alert_stale_exhaustion`). `startable` restreint
    `created` aux lots déclarés démarrables par `measure` ; None applique le
    repli `_free_lot`. Rend `{event_id, since, delivered: [...],
    created: [...]}` (listes vides si rien de neuf : la fenêtre observée peut
    encore attendre son échéance) ou None sans note datée. Une note sans date,
    ou une lecture en échec, ne conclut rien."""
    from . import projects as projects_mod
    note_row = last_exhausted_note(notes, project)
    if note_row is None:
        return None
    since = float(note_row.get("created_ts")
                  or note_row.get("at_ts") or 0.0)
    if since <= 0.0:
        return None
    named = referenced_lots(note_row.get("note"))
    named_set = set(named)
    split_id = int(split["id"])
    delivered = [ident for ident in named
                 if ident != split_id and _delivered_since(db, ident, since)]
    startable_set = ({int(i) for i in startable}
                     if startable is not None else None)
    created = []
    for lot in lots or ():
        try:
            ident = int(lot["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if (ident == split_id or ident in named_set
                or lifecycle.is_follow_up(lot) or is_packet_vehicle(lot)
                or projects_mod.lot_project(lot) != project
                or float(lot.get("created_ts") or 0.0) <= since):
            continue
        if startable_set is not None:
            if ident not in startable_set:
                continue
        elif not _free_lot(lot):
            continue
        created.append(ident)
    return {"event_id": int(note_row.get("id") or 0), "since": since,
            "delivered": sorted(delivered), "created": sorted(created)}


def _stale_signature(stale: dict, created=None) -> str:
    """#10955 : signature stable des faits nouveaux d'une note périmée.

    #11120 : `created` peut nommer les lots retenus dans la fenêtre, qui
    diffèrent des créations visibles à cette passe (lot observé libre puis
    attribué avant l'envoi)."""
    lots = (stale.get("created") or ()) if created is None else created
    return "d%s-c%s" % (
        "_".join(str(int(i)) for i in stale.get("delivered") or ()),
        "_".join(str(int(i)) for i in lots))


def _stale_window_lots(entry) -> set[int]:
    """#11120 : lots libres retenus dans une fenêtre en attente."""
    if not isinstance(entry, dict):
        return set()
    out: set[int] = set()
    for raw in entry.get("lots") or ():
        try:
            out.add(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def _stale_alerted_created(db, lot: int, event_id: int) -> set[int]:
    """#11120 : lots déjà nommés dans une alerte pour la note `event_id`.

    La marque de trace garde la signature `d<livrés>-c<créés>` ; les lots
    déjà annoncés ne sont pas répétés dans le courrier suivant. Une lecture
    en échec remonte à l'appelant, qui n'envoie rien (le doute n'accuse pas)."""
    covered: set[int] = set()
    for row in work.events_noted(db, int(lot), STALE_NOTE_PREFIX) or ():
        match = _STALE_MARK_RE.match(str((row or {}).get("note") or ""))
        if not match or int(match.group(1)) != int(event_id):
            continue
        for token in (match.group(3) or "").split("_"):
            if token.isdigit():
                covered.add(int(token))
    return covered


def _stale_pending_drop(state, lot: int) -> None:
    """#11120 : retire la fenêtre en attente de ce lot (rien à annoncer)."""
    if not isinstance(state, dict):
        return
    book = state.get(STALE_STATE_KEY)
    if not isinstance(book, dict):
        return
    book.pop(str(int(lot)), None)
    if not book:
        state.pop(STALE_STATE_KEY, None)


def alert_stale_exhaustion(db, project: str, split: dict, stale: dict, *,
                           listing=(), cfg=None, canons=None,
                           actor: str = DECOUPAGE_ACTOR,
                           state=None, now=None) -> dict | None:
    """#10955 : alerte le pilote `note périmée : #N`, une fois par note et
    par ensemble de lots libres nouveaux.

    #11120 : seuls les lots libres (`created`) réveillent le pilote ; une
    livraison seule ne produit aucun courrier. Les lots libres d'une même
    fenêtre `STALE_BATCH_S` sont regroupés en un seul courrier qui les liste ;
    l'état `state[STALE_STATE_KEY]` garde par lot de découpage le début de la
    fenêtre, la note et les lots observés (`lots`), conservés même s'ils sont
    attribués avant l'envoi. `state=None` (appel direct sans notifieur) agit
    sans attendre.

    Le courrier part vers les pilotes du projet (repli : l'assigné du lot de
    découpage) et une note préfixée `STALE_NOTE_PREFIX` garde la trace sur ce
    lot ; la clé d'idempotence du courrier porte le lot, l'id de la note et
    les lots regroupés. L'état `roadmap:` et le hold ne sont pas touchés : le
    pilote réexamine et rouvre (ou lève) lui-même. Une lecture ou un envoi en
    échec ne marque rien : la passe suivante réessaie."""
    from . import alert_briefs, mail
    lot = int(split["id"])
    event_id = int(stale.get("event_id") or 0)
    try:
        covered = _stale_alerted_created(db, lot, event_id)
    except Exception:  # noqa: BLE001 - lecture en échec : pas de double envoi
        return None
    observed = {int(ident) for ident in stale.get("created") or ()
                if int(ident) not in covered}
    if isinstance(state, dict):
        stamp = time.time() if now is None else float(now)
        book = state.get(STALE_STATE_KEY)
        if not isinstance(book, dict):
            book = {}
            state[STALE_STATE_KEY] = book
        entry = book.get(str(lot))
        if (not isinstance(entry, dict)
                or int(entry.get("event") or -1) != event_id):
            entry = {"event": event_id, "since": stamp, "lots": []}
            book[str(lot)] = entry
        try:
            started = float(entry.get("since"))
        except (TypeError, ValueError):
            started = stamp
        entry["since"] = started
        pending = (_stale_window_lots(entry) | observed) - covered
        if not pending:
            _stale_pending_drop(state, lot)
            return None
        entry["lots"] = sorted(pending)
        if stamp - started < STALE_BATCH_S:
            return None
    else:
        pending = observed
        if not pending:
            return None
    pending = sorted(pending)
    signature = _stale_signature(stale, pending)
    marker = "%s #%d %s" % (STALE_NOTE_PREFIX, event_id, signature)
    text = "; ".join("note périmée : #%d créé après la note" % ident
                     for ident in pending)
    try:
        pilots = sorted({
            str(name).strip()
            for name in alert_briefs.project_pilots(
                project, listing, cfg=cfg, db=db, canons=canons)
            if str(name or "").strip()})
    except Exception:  # noqa: BLE001 - repli sur l'assigné du découpage
        pilots = []
    if not pilots:
        assignee = str((split or {}).get("assignee") or "").strip()
        if assignee:
            pilots = [assignee]
    body = (
        "%s — la note d'épuisement de %s sur le lot de découpage #%d est "
        "périmée. Réexaminez-la sur #%d : notez `%s %s`, levez le hold "
        "(`unhold: <raison>`), ou écrivez une nouvelle note `%s %s` si "
        "l'attente tient encore."
        % (text, project, lot, lot, REOPENED_PREFIX, project,
           EXHAUSTED_PREFIX, project))
    pending_key = "_".join(str(ident) for ident in pending)
    alerted = []
    for name in pilots:
        try:
            sent = mail.send(
                db, actor, name, body, work_item_id=str(lot),
                idempotency_key="file-decoupage-stale-%d-%d-c%s"
                                % (lot, event_id, pending_key))
        except Exception:  # noqa: BLE001 - le journal dira l'échec du courrier
            continue
        if sent is not None:
            alerted.append(name)
    if not alerted:
        return None
    try:
        work.note(db, lot, "%s %s (pilot %s alerted)"
                  % (marker, text, ", ".join(alerted)), actor=actor)
    except Exception:  # noqa: BLE001 - le courrier est parti, la trace ne le défait pas
        pass
    _stale_pending_drop(state, lot)
    return {"lot": lot, "project": project, "pilots": alerted,
            "delivered": list(stale.get("delivered") or ()),
            "created": pending}


def roadmap_transitions(notes: list, project: str) -> list:
    """#8283 : les changements d'état de la route de `project`, dans l'ordre
    du journal : `[(état, instant)]`, `état` valant `exhausted` ou `reopened`.

    Même lecture que `roadmap_state` (la dernière transition est son verdict)
    et même date que `exhausted_since` ; une note répétée dans le même état
    n'est pas une transition. Une note sans date rend l'instant 0.0 : le débit
    la lit comme antérieure à sa fenêtre, sans inventer d'heure."""
    out: list = []
    for row in _roadmap_order(notes):
        note = str((row or {}).get("note") or "")
        state = None
        match = EXHAUSTED_RE.match(note)
        if match and match.group(1).strip(".,;:") == project:
            state = EXHAUSTED_STATE
        else:
            match = REOPENED_RE.match(note)
            if match and match.group(1).strip(".,;:") == project:
                state = REOPENED_STATE
        if state is None or (out and out[-1][0] == state):
            continue
        out.append((state, float((row or {}).get("created_ts")
                                 or (row or {}).get("at_ts") or 0.0)))
    return out


def exhausted(notes: list, project: str) -> bool:
    """La dernière note de feuille de route nommant le projet est-elle
    `roadmap: épuisée <projet>` ? (#4623 : une réouverture postérieure rend
    faux, même si une note d'épuisement plus ancienne figure dans `notes`.)"""
    return roadmap_state(notes, project) == EXHAUSTED_STATE


def sleeping_projects(listing: list) -> set:
    """Les projets dont au moins un agent porte la pause du sommeil (#4623).

    `measure` écarte les agents en pause : sans cette union, un projet dont
    tous les exécutants dorment sortirait de la passe, et la note de
    réouverture ne serait jamais lue."""
    from . import projects as projects_mod
    out = set()
    for row in listing or ():
        if not row.get("operator_paused"):
            continue
        match = SLEEP_REASON_RE.match(
            str(row.get("operator_pause_reason") or "").strip())
        if not match:
            continue
        project = match.group(1)
        if project in projects_mod.agent_projects(row):
            out.add(project)
    return out

def _open_split(db, project: str):
    """Le lot de découpage ouvert du projet, jamais un enfant qui aurait
    hérité de la source exacte (#10708) ; un enfant plus ancien ne bloque pas
    le prochain découpage."""
    source = source_of(project)
    item = work.open_with_source(db, source)
    if item is None or is_sentinel_lot(db, item):
        return item
    found = None
    for state in work.OPEN_STATES:
        for candidate in storage.of(db).work.items(
                state=state, assignee=None, limit=1000) or ():
            if (candidate.get("source") or "") != source:
                continue
            if not is_sentinel_lot(db, candidate):
                continue
            if found is None or int(candidate["id"]) < int(found["id"]):
                found = candidate
    return found

def _owner_of(rows: list) -> str | None:
    owner = su._common_responsible(rows)
    if owner and not str(owner).startswith("human:"):
        owner = "human:%s" % owner
    return owner


def _reviewer_spares(db, project: str, lots: list, listing: list, *,
                     cfg=None, canons=None) -> tuple:
    """#4525 : qui le sommeil doit-il épargner, et pourquoi ?

    Rend `(pending, keep, error)` :

    * `pending` : `{nom minuscule: [ligne de pending_reviews]}`. Une ligne est
      une relecture **désignée ouverte** sur le dernier gel d'un lot ouvert
      (le calcul partagé #3033 : le gel, la désignation et l'absence de
      verdict de ce relecteur sur cette tête) ;
    * `keep` : `{nom: (famille, lot)}` pour le **dernier relecteur
      disponible** d'une famille qui peut encore relire **un gel en attente**.
      Le calcul est fait gel par gel : deux gels peuvent exclure des noms
      différents de la même famille et avoir besoin de relecteurs différents.
      Les lots ouverts en `qa` portent un gel ; les auteurs de ce gel (lus à
      la marque de désignation, `frozen_authors`) et leur famille sont
      inéligibles. Un agent d'une famille dont il ne reste que lui est
      épargné, sinon le sommeil retirerait la famille entière et le gel
      n'aurait plus de relecteur possible (constat #4507 / #4496) ;
    * `error` : la lecture des relectures désignées a échoué. Le sommeil ne
      retire alors personne : le doute ne supprime pas un relecteur.

    Le calcul reste prudent : sans marque de désignation complète, les
    familles d'auteurs sont inconnues et toutes les familles restent
    éligibles ; une lecture de gel en échec ne fait qu'épargner davantage.

    « Dernier relecteur disponible » se lit sur les agents **disponibles** du
    projet (`review_designation.is_available`), pas sur les seuls agents au
    repos : un agent occupé par un lot reste un relecteur possible.
    """
    from . import alert_briefs
    from . import plan_git
    from . import projects as projects_mod
    from . import registry
    from . import review_designation as rd
    from . import review_designation_activation as activation

    try:
        rows = activation.pending_reviews(db)
    except Exception as exc:  # noqa: BLE001 - le doute ne retire pas un relecteur
        return {}, {}, "%s: %s" % (type(exc).__name__, str(exc)[:160])
    pending: dict = {}
    for row in rows or ():
        name = str((row or {}).get("name") or "").strip()
        if name:
            pending.setdefault(name.lower(), []).append(row)

    # Les familles réelles du registre : la politique du canon n'est pas
    # relue ici, un harnais hors politique est simplement épargné en trop.
    families = set()
    for row in listing or ():
        try:
            family = str(registry.live_harness(dict(row)) or "").strip().lower()
        except Exception:  # noqa: BLE001 - une ligne illisible n'est pas une famille
            family = ""
        if family:
            families.add(family)
    try:
        closed = alert_briefs.claims_closed_hosts(db)
    except Exception:  # noqa: BLE001 - hôte inconnu : ne ferme rien
        closed = set()
    # #4779 : un profil de relecture illisible (capacités ou rôles absents du
    # registre) n'est pas une preuve de capacité : l'agent n'entre pas dans le
    # vivier des relecteurs, exactement comme la désignation le refuse. Le
    # doute est borné à cet agent : un seul profil illisible ne rend pas toute
    # l'exemption illisible et ne bloque pas le sommeil des autres (régression
    # test_4610) ; la trace du refus est celle du gel (`prepare`).
    try:
        candidates = [c for c in rd.candidates_from_registry(
            listing or (), project=project, families=families, closed_hosts=closed)
            if c.available and c.family]
    except Exception:  # noqa: BLE001 - pas de vivier : rien à épargner en plus
        candidates = []
    by_name = {c.name: c for c in candidates}
    # Le pilote du projet reçoit l'alerte de capacité, il n'est pas un siège de
    # relecture : la désignation l'exclut (`_candidates`), le sommeil doit donc
    # l'exclure aussi du choix du représentant de famille. Sinon un pilote au
    # nom « max » serait épargné et le vrai relecteur de la famille endormi
    # (B/P2 de la relecture cx2, #4525).
    try:
        pilots = alert_briefs.project_pilots(
            project, listing or (), cfg=cfg, db=db, canons=canons)
    except Exception:  # noqa: BLE001 - rôle illisible : ne retire personne
        pilots = []
    if pilots:
        by_name.pop(pilots[0], None)

    waiting = [lot for lot in lots or ()
               if str((lot or {}).get("state") or "") == "qa"
               and projects_mod.lot_project(lot or {}) == project]
    # Un représentant par (gel, famille), pas un représentant global : deux
    # gels peuvent exclure des noms différents de la même famille (auteurs,
    # correcteurs) et avoir besoin de relecteurs différents. Agréger les noms
    # puis garder le max global laisserait l'un des gels sans relecteur
    # (B/P2 de la relecture cx2, second tour #4525).
    keep: dict = {}
    for lot in waiting:
        lot = lot or {}
        try:
            lot_id = int(lot.get("id"))
        except (TypeError, ValueError):
            continue
        # Une dispense `-none` ou une marque `review-designation-none` dit que
        # ce gel n'attend aucun avis avant fusion (lot léger, #2561/#1979) :
        # le sommeil n'a alors pas de relecteur à épargner pour lui.
        if any(str(name).strip() == "-none" for name in lot.get("reviewers") or ()):
            continue
        try:
            freeze = plan_git.latest_freeze(work.milestones(db, lot_id, None) or ())
            if freeze is None:
                continue
            if work.events_noted(
                    db, lot_id, "review-designation-none:%d:%d:"
                                % (lot_id, int(freeze.get("id") or 0))):
                continue
        except Exception:  # noqa: BLE001 - lecture illisible : le doute épargne
            pass
        try:
            authors = activation.frozen_authors(db, {"id": lot_id})
        except Exception:  # noqa: BLE001 - marque illisible : toutes éligibles
            authors = None
        forbidden_names = {str(lot.get("assignee") or "").strip()} - {""}
        forbidden_families = set()
        for author in authors or ():
            name = str((author or {}).get("name") or "").strip()
            if name:
                forbidden_names.add(name)
            forbidden_families.update(rd.proven_families(author))
        by_family: dict = {}  # famille -> noms éligibles sur CE gel
        for name, candidate in by_name.items():
            if name in forbidden_names or candidate.family in forbidden_families:
                continue
            by_family.setdefault(candidate.family, set()).add(name)
        for family, names in by_family.items():
            # Le nom le plus grand est le représentant stable de la famille
            # pour ce gel : les autres membres peuvent dormir.
            name = max(names)
            keep.setdefault(name, (family, lot_id))
    return pending, keep, None


def artifact_reviews(db, lots) -> list:
    """#6833 : les relectures d'artefact hors git encore ouvertes.

    Un lot à exécutant externe n'a pas de gel : `ameesh work reviewer` n'y
    crée pas de siège, et le courrier de demande cesse de compter dès qu'il
    est lu. La demande est donc une note du lot
    (`ARTIFACT_REVIEW_PREFIX <agent> sha256:<empreinte>`), close par une note
    `ARTIFACT_DONE_PREFIX` postérieure qui cite le même agent et la même
    empreinte (le verdict, noté par le relecteur ou le pilote). Seuls les lots
    ouverts (`lots`) sont lus : un lot clos ferme ses demandes. Une demande
    écrite par l'agent qu'elle cite ne compte pas : nul ne s'exempte seul.

    Rend `[(lot, agent, empreinte)]` dans l'ordre des notes ; une lecture en
    échec lève, l'appelant n'endort alors personne.
    """
    ids = sorted({int(lot["id"]) for lot in lots or () if (lot or {}).get("id")})
    if not ids:
        return []
    st = storage.of(db).work
    asked = st.events_noted(ARTIFACT_REVIEW_PREFIX, 0.0, ids=ids) or ()
    if not asked:
        return []
    done = st.events_noted(ARTIFACT_DONE_PREFIX, 0.0, ids=ids) or ()

    def parsed(row):
        match = _ARTIFACT_NOTE_RE.match(str(row.get("note") or ""))
        if match is None:
            return None
        return match.group(1).lower(), match.group(2).lower()

    closed = []
    for row in done:
        key = parsed(row)
        if key is not None:
            closed.append((int(row["work_item_id"]), int(row["id"]), key))
    out = []
    for row in asked:
        key = parsed(row)
        if key is None:
            continue
        name, digest = key
        if str(row.get("actor") or "").strip().lower() == name:
            continue
        lot = int(row["work_item_id"])
        if any(c_lot == lot and c_id > int(row["id"]) and c_name == name
               and (c_digest.startswith(digest) or digest.startswith(c_digest))
               for c_lot, c_id, (c_name, c_digest) in closed):
            continue
        out.append((lot, name, digest))
    return out


def owed_work(db, names, lots, *, cfg=None, now: float | None = None) -> tuple:
    """#6575 : le travail engagé que chacun de `names` doit encore.

    Rend `({nom: motif}, erreur)`, un motif par agent (le premier trouvé) :

    * `fix owed on #N` : un verdict bloquant attend sa correction
      (`review_designation_activation.due_fixes`, la même lecture que
      `ameesh work fixes-owed`) ;
    * `member #N of open packet #P` : un lot ouvert assigné à l'agent est
      membre enregistré (`work_packet_members`) d'un paquet dont le porteur
      est encore ouvert. Le vert du paquet est à la forge, pas en base : tant
      que le porteur n'a pas fusionné, son CI peut réclamer l'auteur (constat
      #6575 : codex3 endormi alors que le paquet 513 attendait son regel) ;
    * `scheduled wake due on #N (HH:MM UTC)` (#6734) : un lot ouvert assigné
      à l'agent porte un réveil programmé échu ou dû dans `WAKE_LEAD_S`
      (`wake_ts` du relevé). Le sommeil est une pause d'opérateur : sans ce
      motif, l'exécuteur ne délivrait le réveil qu'à la levée suivante,
      étrangère au rendez-vous (dev3 le 10/11 : 12:45 livré 13:59, 14:45
      livré 17:06) ;
    * `artifact review requested on #N (sha256:abcdef12…)` (#6833) : une
      relecture d'artefact hors git demandée à l'agent par note de lot
      (`artifact_reviews`) attend encore son verdict (impl-12 endormi le
      11/11 en relisant le dossier v3 de #6002) ;
    * `packet refusal on #N: <code> (author)` (#6828) : un lot à valider
      assigné à l'agent est refusé au paquet pour une cause côté auteur
      (`freeze-not-head`, `conflict`…), lue par
      `packet_candidates.candidate_refusal` comme l'escalade SLO et le débit
      (#4572). Le composeur ne peut pas le porter : sans ce motif, l'auteur
      était endormi avec son regel dû (impl-03 le 11/11, #6806) ;
    * `heavy job running (slot N)` : l'agent tient un créneau `ameesh heavy`
      sur l'hôte de la passe (`cfg` requis ; un autre hôte n'est pas lisible).
      Le numéro de créneau suffit et ne recopie jamais la commande : son argv
      peut porter un secret, et ce motif finit dans une note partagée.

    Une lecture en échec rend l'erreur : l'appelant n'endort personne (le
    doute épargne, comme #4525). Le créneau heavy illisible n'épargne pas :
    c'est une lecture locale d'appoint, pas la seule source.
    """
    from . import packet_link
    from . import review_designation_activation as activation
    wanted = {str(name).strip().lower(): str(name) for name in names or () if name}
    out: dict = {}
    if not wanted:
        return out, None
    try:
        for row in activation.actionable_fixes(db, cfg=cfg, now=now) or ():
            name = wanted.get(str(row.get("name") or "").strip().lower())
            if name and name not in out:
                out[name] = "fix owed on #%s" % row.get("lot")
        horizon = (time.time() if now is None else float(now)) + WAKE_LEAD_S
        due = sorted((float(lot["wake_ts"]), int(lot["id"]), lot.get("assignee"))
                     for lot in lots or ()
                     if (lot or {}).get("wake_ts") is not None
                     and float(lot["wake_ts"]) <= horizon)
        for wake_ts, lot_id, assignee in due:
            name = wanted.get(str(assignee or "").strip().lower())
            if name and name not in out:
                out[name] = "scheduled wake due on #%d (%s UTC)" % (
                    lot_id, time.strftime("%H:%M", time.gmtime(wake_ts)))
        for lot_id, reviewer, digest in artifact_reviews(db, lots):
            name = wanted.get(reviewer)
            if name and name not in out:
                out[name] = "artifact review requested on #%d (sha256:%s…)" % (
                    lot_id, digest[:8])
        mine = {}
        for lot in lots or ():
            name = wanted.get(str((lot or {}).get("assignee") or "").strip().lower())
            if name and name not in out:
                mine[int(lot["id"])] = name
        if mine:
            from .stagnation import DONE_STATES as done
            for member in packet_link.memberships(db, item_ids=sorted(mine)) or ():
                name = mine.get(int(member.get("work_item_id") or 0))
                if not name or name in out:
                    continue
                if (str(member.get("package_state") or "") in done
                        or member.get("package_merged_sha")):
                    continue
                out[name] = "member #%s of open packet #%s" % (
                    member.get("work_item_id"), member.get("package_id"))
        _author_refusals(db, cfg, lots, wanted, out)
    except Exception as exc:  # noqa: BLE001 - le doute ne retire personne
        return out, "%s: %s" % (type(exc).__name__, str(exc)[:160])
    if cfg is not None and getattr(cfg, "state_dir", None):
        from . import heavy
        try:
            slots = heavy.status(cfg)
        except Exception:  # noqa: BLE001 - lecture d'appoint : n'épargne pas
            slots = []
        for slot in slots:
            name = wanted.get(str(slot.get("agent") or "").strip().lower())
            if slot.get("busy") and name and name not in out:
                out[name] = "heavy job running (slot %s)" % slot.get("slot", "?")
    return out, None


def _author_refusals(db, cfg, lots, wanted: dict, out: dict) -> None:
    """#6828 : ajoute à `out` le refus de paquet côté auteur de chaque agent.

    Seuls les lots à valider (`qa`, `validated`) avec une branche sont lus :
    un lot en cours est déjà du travail actionnable. La lecture est celle de
    `paquet-candidats` (locale, sans fetch) ; une lecture incomplète
    (`unknown`) ou en échec pour un lot ne nomme pas l'auteur débiteur, comme
    le brief SLO, et ne fait pas tomber les autres motifs."""
    from . import packet_candidates, registry
    from . import work_lifecycle as lifecycle
    rows = []
    for lot in lots or ():
        lot = lot or {}
        name = wanted.get(str(lot.get("assignee") or "").strip().lower())
        if (name and name not in out
                and str(lot.get("state") or "") in lifecycle.TO_VALIDATE
                and str(lot.get("branch") or "").strip()):
            rows.append((int(lot["id"]), name, lot))
    if not rows:
        return
    try:
        overview = registry.overview(db)
    except Exception:  # noqa: BLE001 - registre illisible : lecture par lot
        overview = None
    for lot_id, name, lot in sorted(rows, key=lambda row: row[0]):
        if name in out:
            continue
        try:
            cause = packet_candidates.candidate_refusal(
                db, cfg, dict(lot), overview=overview)
        except Exception:  # noqa: BLE001 - cause illisible : personne nommé
            continue
        if cause.get("code") and cause.get("owner") == "author":
            out[name] = "packet refusal on #%d: %s (author)" % (lot_id, cause["code"])


def _journal_exemption(db, split_id, name: str, why: str, *,
                       since_ts: float = 0.0) -> None:
    """Écrit une fois le motif d'exemption sur le lot de découpage (#4525).

    Une note par agent (ou par cause globale), pas une par passage : le motif
    est une trace, pas un journal de boucle. Une trace en échec ne défait pas
    le sommeil.

    #6010 : la trace vaut pour l'épuisement en cours (`since_ts`, l'instant
    de sa note) : un nouvel épuisement la réécrit. Un siège de relecture
    (`REVIEW_SEAT_WHY`) est noté par lot cité : un siège sur un autre gel est
    une autre trace, que `ameesh debit` lit comme l'état de l'agent.
    """
    if split_id is None:
        return
    prefix = "%s %s:" % (SLEEP_EXEMPT_PREFIX, name)
    try:
        noted = work.events_noted(db, int(split_id), prefix, float(since_ts or 0.0))
        if noted and not why.startswith(REVIEW_SEAT_WHY):
            return
        if noted and str(noted[-1].get("note") or "").strip() == "%s %s" % (prefix, why):
            return
        work.note(db, int(split_id), "%s %s" % (prefix, why), actor=SLEEP_ACTOR)
    except Exception:  # noqa: BLE001 - une trace ne bloque jamais le geste
        pass


def _fresh_state(db, names) -> tuple:
    """#4610 : relit l'état des candidats au moment du geste.

    Le relevé de la passe précède de peu le sommeil : un lot attribué, une
    relecture due ou un courrier arrivé entre-temps ne doit pas être ignoré.
    Rend `({nom: ligne}, erreur)` ; une lecture en échec ne fait endormir
    personne (le doute épargne, comme #4525).
    """
    from . import db as db_mod
    wanted = {str(name) for name in names if name}
    if not wanted:
        return {}, None
    try:
        rows = storage.of(db).operations.listing()
    except db_mod.Unavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - le doute ne retire personne
        return {}, "%s: %s" % (type(exc).__name__, str(exc)[:160])
    return {str(row.get("name")): row for row in rows or ()
            if str(row.get("name") or "") in wanted}, None


def _senders(cfg, db, listing, projects, *, canons=None) -> tuple:
    """#4610 : les expéditeurs dont le courrier compte.

    Les orchestrateurs déclarés du registre (`sous_utilisation.alert_orchestrators`,
    rôle du canon ou `AMEESH_ALERT_ORCHESTRATORS`) et les pilotes des projets
    de l'agent (`alert_briefs.project_pilots`) : rien n'est propre à un projet
    ni à un nom en dur. Rend `(noms, erreur)` ; une erreur de lecture invite à
    ne pas endormir, jamais à deviner.
    """
    from . import alert_briefs
    try:
        names = set(su.alert_orchestrators(cfg, db, listing, canons=canons))
    except Exception as exc:  # noqa: BLE001 - rôle illisible : le doute épargne
        return set(), "%s: %s" % (type(exc).__name__, str(exc)[:160])
    for project in projects or ():
        try:
            names.update(alert_briefs.project_pilots(
                project, listing, cfg=cfg, db=db, canons=canons))
        except Exception:  # noqa: BLE001 - les orchestrateurs couvrent le rôle
            continue
    return names, None


def mail_lifters(cfg, db, listing, row, *, canons=None) -> tuple:
    """#4619 : les expéditeurs dont le courrier lève le sommeil de cet agent.

    Même règle que le sommeil et la levée (#4610) : orchestrateurs déclarés et
    pilotes des projets de l'agent. Rend `(noms, erreur)`."""
    from . import projects as projects_mod
    return _senders(cfg, db, listing, projects_mod.agent_projects(row),
                    canons=canons)


def _recent_mail(db, name: str, *, now: float, senders, window_s=None) -> tuple:
    """#4610 : les courriers NON LUS de `senders`, les plus récents d'abord.

    `window_s` borne l'âge (None : aucune borne). Deux lectures se complètent
    (#4619) : `mail.unread_active` montre les non-lus qui ouvrent un tour, du
    plus ancien au plus récent, qu'un flot de courrier lu ou passif plus récent
    ne masque pas ; `mail.history` montre les derniers courriers, qu'un agent en
    sommeil peut accumuler au-delà de `UNREAD_LIMIT` non-lus. L'union est
    dédoublonnée et triée du plus récent au plus ancien. Un message passif
    (copie, accusé) ne réveille pas. Rend `(messages, erreur)` ; une lecture en
    échec n'endort ni ne réveille.
    """
    from . import mail
    rows = []
    try:
        rows.extend(mail.history(db, name, limit=MAIL_HISTORY_LIMIT) or ())
        rows.extend(mail.unread_active(db, name, limit=MAIL_UNREAD_LIMIT) or ())
    except Exception as exc:  # noqa: BLE001 - une lecture en échec n'endort pas
        return [], "%s: %s" % (type(exc).__name__, str(exc)[:160])
    seen = set()
    out = []
    for row in rows:
        key = row.get("id")
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        if row.get("delivered_ts") is not None:
            continue
        if str(row.get("sender") or "").strip() not in senders:
            continue
        if mail.passive_reason(row):
            continue
        if window_s is not None:
            created = row.get("created_ts")
            if created is None or now - float(created) > float(window_s):
                continue
        out.append(row)
    out.sort(key=lambda row: (float(row.get("created_ts") or 0.0),
                              int(row.get("id") or 0)), reverse=True)
    return out, None


def _github_watchers(canons) -> set[tuple[str, str]]:
    """#7476 : les sièges de veille valides, selon le même canon que la remise."""
    from . import github_watch
    return {(sub.agent, sub.project) for sub in github_watch.subscriptions(canons or ())}


def _avatar_agents(canons) -> set[str]:
    """#7658 : les agents dont la fiche porte un bloc `avatar`.

    Le bloc n'est pas persisté au registre : il est lu dans le canon qui
    gouverne l'agent, comme les autres champs de la fiche. Un canon absent ou
    illisible ne produit aucun nom (le sommeil garde alors son comportement
    d'avant) ; un bloc vide (`avatar:` sans valeur) n'est pas un avatar.
    """
    out = set()
    for card in canons or ():
        for agent in getattr(card, "agents", ()) or ():
            fiche = getattr(agent, "fiche", None)
            data = getattr(fiche, "data", None) or {}
            if not data.get("avatar"):
                continue
            name = str(getattr(agent, "title", "") or "").strip()
            if name:
                out.add(name)
    return out


#: #8072 : les sondes d'une fenêtre d'hôte ouverte — la seule identité
#: admise par `ameesh_agent_claims_open` sur un hôte aux prises fermées.
WINDOW_PROBES_SQL = (
    "SELECT return_probe AS name FROM host_lifecycle"
    " WHERE mode = 'returning' AND NOT claims_open AND return_probe IS NOT NULL"
    " UNION SELECT probe AS name FROM host_release_fences")


def window_probes(db) -> tuple:
    """#8072 : `({sondes}, erreur)` des fenêtres d'hôte ouvertes.

    Au R1 du 22/11, le découpeur a mis en pause la sonde du retour d'AG3
    (`probe_agent` de l'adaptateur VM) faute de lot prêt : en pause, elle ne
    prend aucun tour (L87b) et le retour ne peut prouver sa santé. Le contrôle
    `returning` ne ferme pas l'hôte pour `host_lifecycle.closed_hosts` (seuls
    `draining`/`lost` le font) : ses agents restent comptés et endormables.
    Une lecture en échec rend l'erreur : le doute n'endort personne."""
    from . import db as db_mod
    try:
        rows = db.query(WINDOW_PROBES_SQL)
    except db_mod.Unavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - le doute épargne
        return set(), "%s: %s" % (type(exc).__name__, str(exc)[:160])
    return {str(row["name"]) for row in rows or () if row.get("name")}, None


def _sleep(db, project: str, item: Measure, by_name: dict, now: float, *,
           split_id=None, lots=(), listing=(), cfg=None, canons=None,
           mail_window_s=None, waits=None, since_ts: float = 0.0) -> list:
    """Met en sommeil les agents d'exécution au repos du projet (§2.3).

    #4525 : une relecture désignée ouverte n'est jamais endormie, et le dernier
    relecteur disponible d'une famille ne l'est non plus tant qu'un gel du
    projet attend un avis. Le motif est journalisé sur le lot de découpage.

    #4610 : un lot actionnable attribué, ou un courrier non lu récent du pilote
    ou d'un orchestrateur, retient aussi l'agent. L'état est relu au moment du
    geste : le relevé de la passe peut précéder l'attribution ou le courrier.
    """
    #7476 : le veilleur GitHub désigné reste éveillé, même sans entrée récente.
    from . import agent_pause
    out = []
    reason = SLEEP_REASON % project
    watchers = _github_watchers(canons)
    avatars = _avatar_agents(canons)
    pending, keep, unreadable = _reviewer_spares(
        db, project, lots, listing, cfg=cfg, canons=canons)
    if unreadable:
        why = "review exemptions unreadable: %s" % unreadable
        _journal_exemption(db, split_id, "*", why, since_ts=since_ts)
        for name in item.idle:
            out.append({"agent": name, "slept": False, "why": why})
        return out
    fresh, fresh_error = _fresh_state(db, item.idle)
    if fresh_error:
        why = "fresh state unreadable: %s" % fresh_error
        _journal_exemption(db, split_id, "*", why, since_ts=since_ts)
        for name in item.idle:
            out.append({"agent": name, "slept": False, "why": why})
        return out
    owed, owed_error = owed_work(db, item.idle, lots, cfg=cfg, now=now)
    if owed_error:
        why = "owed work unreadable: %s" % owed_error
        _journal_exemption(db, split_id, "*", why, since_ts=since_ts)
        for name in item.idle:
            out.append({"agent": name, "slept": False, "why": why})
        return out
    probes, probes_error = window_probes(db)
    if probes_error:
        why = "host window probes unreadable: %s" % probes_error
        _journal_exemption(db, split_id, "*", why, since_ts=since_ts)
        for name in item.idle:
            out.append({"agent": name, "slept": False, "why": why})
        return out
    for name in item.idle:
        if name in probes:
            why = "probe of an open host window, never slept (#8072)"
            out.append({"agent": name, "slept": False, "why": why})
            _journal_exemption(db, split_id, name, why, since_ts=since_ts)
            continue
        if name in avatars:
            why = "avatar card, never slept (#7658)"
            out.append({"agent": name, "slept": False, "why": why})
            _journal_exemption(db, split_id, name, why, since_ts=since_ts)
            continue
        if (name, project) in watchers:
            why = "designated GitHub watcher for %s (#7476)" % project
            out.append({"agent": name, "slept": False, "why": why})
            _journal_exemption(db, split_id, name, why, since_ts=since_ts)
            continue
        owner = _owner_of([by_name.get(name) or {}])
        if not owner:
            out.append({"agent": name, "slept": False, "why": "no human responsible"})
            continue
        pending_rows = pending.get(name.lower()) or []
        if pending_rows:
            why = ("designated review pending on #%s"
                   % (pending_rows[0].get("lot") or "?"))
            out.append({"agent": name, "slept": False, "why": why})
            _journal_exemption(db, split_id, name, why, since_ts=since_ts)
            continue
        kept = keep.get(name)
        if kept is not None:
            why = ("only eligible reviewer of family %s for pending freeze #%s"
                   % (kept[0], kept[1]))
            out.append({"agent": name, "slept": False, "why": why})
            _journal_exemption(db, split_id, name, why, since_ts=since_ts)
            continue
        row = fresh.get(name) or by_name.get(name) or {}
        if int(row.get("actionable_lots") or 0) > 0:
            # #4619 : `assigned_lot_id` est le lot assigné le plus récemment
            # touché, pas forcément actionnable (prévu plus tard, en attente) ;
            # le journal nomme le lot que l'agent doit réellement prendre.
            lot_id = row.get("actionable_lot_id")
            why = ("assigned actionable lot #%s" % lot_id if lot_id
                   else "actionable work due")
            out.append({"agent": name, "slept": False, "why": why})
            _journal_exemption(db, split_id, name, why, since_ts=since_ts)
            continue
        if owed.get(name):
            why = owed[name]
            out.append({"agent": name, "slept": False, "why": why})
            _journal_exemption(db, split_id, name, why, since_ts=since_ts)
            continue
        if int(row.get("unread") or 0):
            senders, mail_error = mail_lifters(cfg, db, listing, row,
                                               canons=canons)
            if mail_error:
                why = "mail exemptions unreadable: %s" % mail_error
                out.append({"agent": name, "slept": False, "why": why})
                _journal_exemption(db, split_id, name, why, since_ts=since_ts)
                continue
            recent, mail_error = _recent_mail(
                db, name, now=now, senders=senders, window_s=mail_window_s)
            if mail_error:
                why = "mail exemptions unreadable: %s" % mail_error
                out.append({"agent": name, "slept": False, "why": why})
                _journal_exemption(db, split_id, name, why, since_ts=since_ts)
                continue
            if recent:
                age = now - float(recent[0].get("created_ts") or now)
                why = "unread mail from %s (%s)" % (
                    recent[0].get("sender"), su._duration(age))
                out.append({"agent": name, "slept": False, "why": why})
                _journal_exemption(db, split_id, name, why, since_ts=since_ts)
                continue
        try:
            done = agent_pause.change(db, name, paused=True, reason=reason,
                                      actor=SLEEP_ACTOR, principal=owner, now=now)
        except Exception as exc:  # noqa: BLE001 - un agent refusé n'arrête pas les autres
            out.append({"agent": name, "slept": False,
                        "why": "%s: %s" % (type(exc).__name__, str(exc)[:120])})
            continue
        if done.get("changed"):
            aside = set_aside(name, lots, waits or {})
            out.append(dict({"agent": name, "slept": True},
                            **({"set_aside": aside} if aside else {})))
            _journal_set_aside(db, split_id, name, aside)
    return out


def set_aside(name: str, lots, waits: dict) -> list:
    """#5151 : les lots ouverts attribués à `name` qu'une attente planifiée
    écarte au moment du sommeil (`[{lot, why}]`, par numéro) — un pilote y
    voit le P1 daté au lendemain qui n'a pas retenu l'agent."""
    out = []
    for lot in lots or ():
        if str(lot.get("assignee") or "") != name:
            continue
        wait = waits.get(int(lot["id"]))
        if not wait:
            continue
        if wait.get("what") == "scheduled":
            why = "planned start %s" % str(wait.get("start") or "?")[:16]
        else:
            why = "waiting: %s" % (wait.get("what") or "?")
        out.append({"lot": int(lot["id"]), "why": why})
    return sorted(out, key=lambda row: row["lot"])


def _journal_set_aside(db, split_id, name: str, aside: list) -> None:
    """#5151 : nomme au journal du lot de découpage les lots écartés d'un
    agent endormi et leur raison. Une trace en échec ne défait pas le
    sommeil."""
    if split_id is None or not aside:
        return
    try:
        work.note(db, int(split_id), "%s %s: %s" % (
            SLEEP_SET_ASIDE_PREFIX, name,
            "; ".join("#%d (%s)" % (row["lot"], row["why"]) for row in aside)),
            actor=SLEEP_ACTOR)
    except Exception:  # noqa: BLE001 - une trace ne bloque jamais le geste
        pass


def _wake(db, project: str, listing: list, *, reason: str | None = None) -> list:
    """Le premier lot démarrable réveille les dormeurs du projet : seule la
    pause posée par le sommeil est levée (`expect_reason`).

    #4525 : le geste de levée est automatique comme la pose ; l'acteur est
    `ameesh:file-decoupage`, le principal reste l'humain qui portait la pause.
    #4623 : `reason` nomme la cause de la levée (une note de réouverture) ;
    c'est elle qui est journalisée dans l'événement de pause, la reconnaissance
    de la pause restant `SLEEP_REASON`.
    """
    from . import agent_pause
    from . import projects as projects_mod
    sleep_reason = SLEEP_REASON % project
    lift_reason = reason or sleep_reason
    out = []
    for row in listing:
        if not row.get("operator_paused") or row.get("operator_pause_reason") != sleep_reason:
            continue
        if project not in projects_mod.agent_projects(row):
            continue
        owner = (row.get("operator_pause_for") or row.get("operator_pause_by")
                 or _owner_of([row]))
        if not owner:
            continue
        try:
            done = agent_pause.change(db, row["name"], paused=False, reason=lift_reason,
                                      actor=SLEEP_ACTOR, principal=owner,
                                      expect_reason=sleep_reason)
        except Exception:  # noqa: BLE001 - la pause expire d'elle-même (#3961)
            continue
        if done.get("changed"):
            out.append(row["name"])
    return out


def wake_reviewer(db, name: str, project: str, *, family: str = "",
                  for_lot: int | None = None, freeze=None,
                  now: float | None = None) -> dict:
    """#5129 : lève le sommeil d'un relecteur qu'un gel en attente appelle.

    Un gel peut arriver APRÈS la mise en sommeil d'une famille entière : sans
    cette levée, la désignation déclare la famille manquante alors que ses
    relecteurs sont seulement endormis (constat #4971). Seule la pause exacte
    du sommeil automatique de CE projet est levée (`expect_reason`, acteur
    `ameesh:file-decoupage`) : une pause humaine, budgétaire ou d'un autre
    projet n'est jamais touchée. La levée est journalisée une fois sur le lot
    de découpage ouvert, avec le gel qui l'a motivée.

    Rend `{agent, lifted, why}`. Une lecture ou une levée impossible ne lève
    rien et ne lève pas d'exception : la désignation continue d'attendre.
    """
    from . import agent_pause
    from . import registry

    out = {"agent": str(name or ""), "lifted": False, "why": ""}
    try:
        row = registry.get(db, str(name or ""))
    except Exception as exc:  # noqa: BLE001 - le doute ne lève pas une pause
        out["why"] = "%s: %s" % (type(exc).__name__, str(exc)[:120])
        return out
    if not row:
        out["why"] = "unknown agent"
        return out
    if not row.get("operator_paused"):
        out["why"] = "not asleep"
        return out
    reason = str(row.get("operator_pause_reason") or "")
    if (str(row.get("operator_pause_by") or "") != SLEEP_ACTOR
            or project_of_sleep_reason(reason) != project):
        out["why"] = "not the automatic sleep of %s" % project
        return out
    owner = (row.get("operator_pause_for") or row.get("operator_pause_by")
             or _owner_of([row]))
    if not owner:
        out["why"] = "no human principal"
        return out
    freeze_id = int((freeze or {}).get("id") or 0)
    why = ("missing reviewer family %s for freeze #%s of lot #%s (#5129)"
           % (family or "?", freeze_id or "?", for_lot or "?"))
    try:
        done = agent_pause.change(
            db, str(name), paused=False,
            reason="%s %s" % (SLEEP_LIFT_PREFIX, why),
            actor=SLEEP_ACTOR, principal=owner, expect_reason=reason,
            now=now)
    except Exception as exc:  # noqa: BLE001 - la pause reste, le gel attend
        out["why"] = "%s: %s" % (type(exc).__name__, str(exc)[:120])
        return out
    if not done.get("changed"):
        out["why"] = "pause not changed (already lifted or foreign)"
        return out
    out["lifted"] = True
    out["why"] = why
    _journal_review_wake(db, project, str(name), family, freeze_id, for_lot)
    return out


def _journal_review_wake(db, project: str, name: str, family: str,
                         freeze_id: int, lot: int | None = None) -> None:
    """#5129 : journalise une fois la levée sur le lot de découpage.

    Une note par (gel, relecteur), pas une par passage : la levée est un
    geste, pas un journal de boucle. Une trace en échec ne défait pas la
    levée."""
    split = _open_split(db, project)
    if split is None:
        return
    prefix = "%s #%s %s:" % (WAKE_REVIEW_PREFIX, freeze_id, name)
    try:
        if work.events_noted(db, int(split["id"]), prefix):
            return
        work.note(db, int(split["id"]),
                  "%s %s (family %s), freeze #%s of lot #%s (#5129)"
                  % (prefix, name, family or "?", freeze_id or "?", lot or "?"),
                  actor=SLEEP_ACTOR)
    except Exception:  # noqa: BLE001 - une trace ne défait pas la levée
        pass


def _wake_work(db, listing: list, now: float, *, cfg=None, canons=None,
               mail_window_s=None, lots=()) -> list:
    """#4610 : lève le sommeil dès qu'un lot actionnable est attribué à l'agent
    ou qu'un courrier non lu de son pilote ou d'un orchestrateur arrive.

    Le geste est journalisé dans `operator_pause_events` : acteur
    `ameesh:file-decoupage`, principal humain, raison « automatic sleep
    lifted: … » qui nomme la cause. Seule la pause du sommeil automatique est
    levée (`expect_reason`), jamais une pause d'opérateur. Une lecture en
    échec laisse la pause en place : le passage suivant réessaie.

    #4619 : la levée applique la même fenêtre de courrier que le sommeil
    (`mail_window_s`) — sinon un dormeur qui ne lit pas son courrier
    oscillerait entre sommeil et levée à chaque passe.

    #6575 : le travail engagé dû (`owed_work` : correction, paquet ouvert,
    commande heavy ; #6734 : réveil programmé dû) lève aussi le dormeur ; une
    lecture en échec ne lève personne sur ce motif.

    #7658 : la pause automatique d'un avatar est levée à toute passe, même
    s'il a quitté son équipe (`_wake` ne parcourt que les agents du projet) :
    son humain doit pouvoir le joindre par courrier.

    #8072 : de même pour la sonde d'une fenêtre d'hôte ouverte
    (`window_probes`) ; une lecture en échec ne lève personne sur ce motif.
    """
    #7476 : le siège de veille lève aussi un ancien sommeil automatique.
    from . import agent_pause
    woken: dict = {}
    watchers = _github_watchers(canons)
    avatars = _avatar_agents(canons)
    sleepers = [str(row.get("name") or "").strip() for row in listing
                if row.get("operator_paused")
                and is_sleep_reason(str(row.get("operator_pause_reason") or ""))]
    owed = owed_work(db, sleepers, lots, cfg=cfg, now=now)[0] if sleepers else {}
    probes = window_probes(db)[0] if sleepers else set()
    for row in listing:
        name = str(row.get("name") or "").strip()
        reason = str(row.get("operator_pause_reason") or "")
        if not name or not row.get("operator_paused") or not is_sleep_reason(reason):
            continue
        project = project_of_sleep_reason(reason)
        why = None
        if name in probes:
            why = "probe of an open host window, never kept asleep (#8072)"
        elif name in avatars:
            why = "avatar card, never kept asleep (#7658)"
        elif (name, project) in watchers:
            why = "designated GitHub watcher for %s (#7476)" % project
        elif int(row.get("actionable_lots") or 0) > 0:
            # #4619 : le lot assigné le plus récemment touché n'est pas
            # forcément actionnable ; le journal nomme celui qui l'est.
            lot_id = row.get("actionable_lot_id")
            why = ("assigned actionable lot #%s" % lot_id if lot_id
                   else "actionable work due")
        elif owed.get(name):
            why = owed[name]
        elif int(row.get("unread") or 0):
            senders, mail_error = mail_lifters(cfg, db, listing, row,
                                               canons=canons)
            if mail_error:
                continue
            recent, mail_error = _recent_mail(db, name, now=now, senders=senders,
                                              window_s=mail_window_s)
            if mail_error or not recent:
                continue
            why = "unread mail from %s" % recent[0].get("sender")
        if why is None:
            continue
        owner = (row.get("operator_pause_for") or row.get("operator_pause_by")
                 or _owner_of([row]))
        if not owner:
            continue
        try:
            done = agent_pause.change(
                db, name, paused=False,
                reason="%s %s" % (SLEEP_LIFT_PREFIX, why),
                actor=SLEEP_ACTOR, principal=owner, expect_reason=reason)
        except Exception:  # noqa: BLE001 - la pause reste, le prochain passage réessaie
            continue
        if done.get("changed"):
            woken.setdefault(project, []).append(name)
            if name in probes or name in avatars or (name, project) in watchers:
                try:
                    split = _open_split(db, project)
                    if split is not None:
                        _journal_exemption(db, int(split["id"]), name, why)
                except Exception:  # noqa: BLE001 - la trace ne défait pas la levée
                    pass
    return [{"kind": "wake", "project": project, "agents": sorted(names)}
            for project, names in sorted(woken.items())]


def _journal_reopen(db, split_id, project: str, notes: list, woken: list) -> None:
    """Journalise une fois sur le lot de découpage la levée due à la dernière
    note de réouverture (#4623) : auteur et note d'origine, puis dormeurs levés.

    Une note par événement de réouverture (marque préfixée de son `id`), pas
    une par passe ; une trace en échec ne défait pas la levée."""
    note = None
    for row in _roadmap_order(notes):
        match = REOPENED_RE.match(str((row or {}).get("note") or ""))
        if match and match.group(1).strip(".,;:") == project:
            note = row
    if note is None:
        return
    note_id = int(note.get("id") or 0)
    prefix = "%s %s (note #%d)" % (REOPEN_MARK, project, note_id)
    try:
        if work.events_noted(db, int(split_id), prefix):
            return
        lifted = ", ".join(woken) if woken else "no sleeper"
        work.note(db, int(split_id),
                  "%s (actor %s, reason %r; %s)"
                  % (prefix, note.get("actor") or "?", note.get("note") or "", lifted),
                  actor=SLEEP_ACTOR)
    except Exception:  # noqa: BLE001 - une trace ne bloque jamais la levée
        pass


def run(cfg, db, *, now: float | None = None, state: dict | None = None,
        dry_run: bool = False, actor: str = DECOUPAGE_ACTOR,
        listing: list | None = None, canons=None, settings=None) -> list:
    """Une passe : sommeil et réveil (#11707 : plus aucune création). Rend les gestes
    (`{"kind": ..., "project": ...}`) ; `state` (celui du notifieur) garde le
    début des conditions en cours sous `STATE_KEY`."""
    now = time.time() if now is None else float(now)
    state = {} if state is None else state
    settings = params(cfg) if settings is None else settings
    if settings is None:
        state.pop(STATE_KEY, None)
        return []
    if canons is None:
        from . import canon as canon_mod
        try:
            canons = canon_mod.load_configured(cfg) if cfg is not None else []
        except Exception:  # noqa: BLE001
            canons = []
    configured = bool(canons) or cfg is not None
    st = storage.of(db)
    listing = st.operations.listing() if listing is None else listing
    # #9569 : le relevé de la file précède toute création de la passe. Une
    # chute brutale (incident, pas file vide) gèle la création et alerte le
    # pilote ; la passe s'arrête là, sans découpage ni repli, jusqu'à la levée.
    if not dry_run:
        gate = creation_gate.observe(db, now=now, cfg=cfg, listing=listing)
        if gate.get("frozen"):
            return []
    # #5867 : les agents d'un hôte qui ne peut pas ouvrir de tour (drainage,
    # hôte perdu, porte fermée, pause de l'owner) ne sont pas une capacité :
    # les compter ferait créer des lots de découpage pour personne.
    from . import host_lifecycle
    try:
        closed_hosts = host_lifecycle.closed_hosts(db)
    except Exception:  # noqa: BLE001 - une porte illisible ne coupe pas la passe
        closed_hosts = {}
    # #8194 : un suivi ouvert n'est ni un lot démarrable ni un lot en cours
    lots = [lot for lot in st.operations.open_lots_activity(None)
            if not lifecycle.is_follow_up(lot)]
    waits = planned_waits.read(db, lots, now=now) if lots else {}
    # #4717 : le déclencheur de découpage applique la même garde d'empreinte
    # que le débit (#4561) et `idle_capacity` (#4699) — une seule lecture
    # partagée, jamais une copie. Un lot recouvert par un lot en cours n'est
    # pas un lot démarrable offert aux agents au repos.
    footprint = (su.footprint_blockers(db, su.waiting_project_lots(lots), lots)
                 if lots else {})
    # #8119 : la file d'amélioration prête est du travail prenable par L165.
    # Elle ne déclenche pas de découpage, mais elle interdit le sommeil
    # « feuille de route épuisée » tant qu'un panier de l'équipe attend un
    # preneur : sinon les dormeurs ne sont jamais candidats à sa prise.
    try:
        baskets = st.work.backlog(open_only=True, limit=200, ready_only=True) or ()
    except Exception:  # noqa: BLE001 - une file illisible ne change pas le sommeil
        baskets = ()
    # #4623 : un projet dont tous les exécutants dorment n'a pas d'agent
    # réveillable (`measure` écarte les pauses). #8364 : il reçoit quand même
    # sa mesure de lots démarrables et de paniers, sinon le premier lot libéré
    # ne lèverait pas le sommeil et seule une note de réouverture le ferait.
    sleeping = sleeping_projects(listing)
    measures = measure(listing, lots, waits, now, canons, configured=configured,
                       footprint=footprint, closed_hosts=closed_hosts,
                       baskets=baskets, projects=sleeping)
    _due, since = held(measures, state.get(STATE_KEY) or {}, now,
                       settings.repos_part, settings.repos_s)
    state[STATE_KEY] = since
    by_name = {row["name"]: row for row in listing}
    out = []
    # #4610 : la levée sur lot attribué ou courrier ne dépend pas du lot de
    # découpage encore ouvert : elle se fait à chaque passe, pour tous les
    # dormeurs du sommeil automatique.
    if not dry_run:
        out.extend(_wake_work(db, listing, now, cfg=cfg, canons=canons,
                              mail_window_s=settings.mail_window(), lots=lots))
    for project in sorted(measures):
        item = measures[project]
        split = _open_split(db, project)
        verdict = None
        notes = []
        if split is not None:
            split = dict(split)
            if not split.get("created_ts"):
                match = next((lot for lot in lots
                              if int(lot["id"]) == int(split["id"])), None)
                split["created_ts"] = (match or {}).get("created_ts")
            notes = roadmap_notes(db, int(split["id"]))
            verdict = roadmap_state(notes, project)
            if verdict != EXHAUSTED_STATE:
                _stale_pending_drop(state, int(split["id"]))
            # #11577 : un hold de découpage qui cite des lots est relu quand
            # tous ses lots cités sont pris, livrés ou validés : le pilote est
            # réveillé pour servir ou relever le hold.
            if not dry_run:
                try:
                    hold = creation_gate.project_hold(db, project, cfg=cfg, now=now)
                    if not hold:
                        # #11595 : hold levé, son instantané part avec lui
                        (state.get(HOLD_REVIEW_STATE_KEY) or {}).pop(
                            str(split["id"]), None)
                except Exception:  # noqa: BLE001 - porte illisible : pas de revue
                    hold = None
                if hold:
                    try:
                        reviewed = review_hold(
                            db, project, split, hold, listing=listing, cfg=cfg,
                            canons=canons, actor=actor, state=state)
                    except Exception:  # noqa: BLE001 - un courrier ne renverse pas la passe
                        reviewed = None
                    if reviewed:
                        out.append(dict(reviewed, kind="hold_review",
                                        project=project))
        if item.startable or item.baskets or verdict == REOPENED_STATE:
            reason = REOPEN_REASON % project if verdict == REOPENED_STATE else None
            woken = [] if dry_run else _wake(db, project, listing, reason=reason)
            if woken:
                out.append({"kind": "wake", "project": project, "agents": woken})
            if verdict == REOPENED_STATE and not dry_run:
                _journal_reopen(db, int(split["id"]), project, notes, woken)
        if verdict == EXHAUSTED_STATE:
            # #10955 : la note d'épuisement n'est pas un état final ; si un
            # lot libre du projet est né après elle sans y être nommé, le
            # pilote est alerté pour la réexaminer (#11120 : lots libres
            # regroupés sur une fenêtre, jamais une livraison seule ni un lot
            # déjà attribué). L'état roadmap reste le sien : on n'ouvre ni ne
            # rendort ici à sa place.
            if not dry_run:
                try:
                    stale = stale_exhaustion(
                        db, notes, project, split, lots,
                        startable=item.startable)
                    if stale is None:
                        _stale_pending_drop(state, int(split["id"]))
                    else:
                        alert_stale_exhaustion(
                            db, project, split, stale, listing=listing,
                            cfg=cfg, canons=canons, actor=actor,
                            state=state, now=now)
                except Exception:  # noqa: BLE001 - une alerte ne renverse pas la passe
                    pass
            if not item.startable and not item.baskets and item.idle and not dry_run:
                slept = _sleep(db, project, item, by_name, now,
                               split_id=int(split["id"]), lots=lots, listing=listing,
                               cfg=cfg, canons=canons,
                               mail_window_s=settings.mail_window(), waits=waits,
                               since_ts=exhausted_since(notes, project))
                if slept:
                    out.append({"kind": "sleep", "project": project,
                                "lot": int(split["id"]), "agents": slept})
            continue
        # #11707 (canon §4, 01/01/2027) : un agent libre dort. La capacité au
        # repos n'ouvre plus aucun lot (ni découpage, ni repli de l'auditeur) ;
        # un plan de projet absent ou illisible est une alerte à l'owner
        # (`plan_alerts`), jamais un lot.
    return out


def exhausted_projects(db, projects) -> set | None:
    """#8029 : les projets de `projects` dont la route est épuisée, par la même
    règle que `exhausted_alerts` (lot de découpage ouvert, dernière note qui
    nomme le projet). None si une lecture échoue : le doute n'épuise rien."""
    out = set()
    for project in projects:
        try:
            split = _open_split(db, project)
            if split is None:
                continue
            notes = roadmap_notes(db, int(split["id"]))
        except Exception:  # noqa: BLE001 - lecture en échec : aucun verdict
            return None
        if exhausted(notes, project):
            out.add(project)
    return out


#: #10570 : nombre de lots d'intake nommés dans l'alerte `roadmap_exhausted`
EXHAUSTED_INTAKE_LIMIT = 8


def intake_reasons(db, lots: list, project: str, *, exclude=(),
                   now: float | None = None,
                   limit: int = EXHAUSTED_INTAKE_LIMIT) -> tuple[int, str]:
    """#10570 : les lots en intake de `project` et ce qui les retient, pour que
    le pilote d'une feuille de route épuisée voie pourquoi ils ne démarrent
    pas (« #12 assigned to dev0; #15 waits on #3 »). Mêmes lectures que la
    mesure (`planned_waits`, garde d'empreinte partagée) : jamais une copie.
    `exclude` : le lot de découpage lui-même. Rend `(nombre, texte)` ; une
    lecture en échec lève, l'appelant se tait."""
    from . import projects as projects_mod
    intake = sorted((lot for lot in lots
                     if lot.get("state") == lifecycle.REQUESTED
                     and not lifecycle.is_follow_up(lot)
                     and int(lot["id"]) not in {int(i) for i in exclude}
                     and projects_mod.lot_project(lot) == project),
                    key=lambda lot: int(lot["id"]))
    if not intake:
        return 0, ""
    waits = planned_waits.read(db, intake, now=now)
    footprint = su.footprint_blockers(db, su.waiting_project_lots(intake), lots)
    parts = []
    for lot in intake[:limit]:
        ident = int(lot["id"])
        external = (lot.get("external_executor") or "").strip()
        assignee = (lot.get("assignee") or "").strip()
        if external:
            parts.append("#%d reserved for external executor %s" % (ident, external))
        elif ident in waits:
            parts.append(su.waiting_text({ident: waits[ident]}))
        elif assignee:
            parts.append("#%d assigned to %s" % (ident, assignee))
        elif ident in footprint:
            parts.append(su.waiting_text({ident: {
                "what": "footprint",
                "lots": [int(b["id"]) for b in footprint[ident]]}}))
        elif su.is_backlog_item(lot):
            parts.append("#%d is an improvement basket item" % ident)
        else:
            parts.append("#%d has no blocker (startable)" % ident)
    if len(intake) > limit:
        parts.append("…")
    return len(intake), "; ".join(parts)


def exhausted_alerts(db, listing: list) -> list:
    """`roadmap_exhausted` : un lot de découpage ouvert dont la **dernière**
    note de feuille de route est `roadmap: épuisée <projet>` (#4623 : une
    réouverture postérieure retire l'alerte). Une alerte par lot ; le
    notifieur la pousse une fois à l'owner (dédoublonnage par clé) tant
    qu'elle dure."""
    from . import projects as projects_mod
    out = []
    lots = None
    projects = sorted({p for row in listing for p in projects_mod.agent_projects(row)})
    for project in projects:
        try:
            split = _open_split(db, project)
            if split is None:
                continue
            notes = roadmap_notes(db, int(split["id"]))
        except Exception:  # noqa: BLE001 - une lecture en échec ne lève rien
            continue
        if not exhausted(notes, project):
            continue
        rows = [row for row in listing if project in projects_mod.agent_projects(row)]
        #: #10570 : les lots en intake et leur blocage, lus seulement pour un
        #: projet épuisé ; une lecture en échec rend l'action d'avant.
        count, reasons = 0, ""
        try:
            if lots is None:
                lots = [lot for lot in storage.of(db).operations.open_lots_activity(None)
                        if not lifecycle.is_follow_up(lot)]
            count, reasons = intake_reasons(db, lots, project,
                                            exclude=(int(split["id"]),))
        except Exception:  # noqa: BLE001 - le détail ne retient pas l'alerte
            count, reasons = 0, ""
        # #11707 : la tâche `refuse_exhaustion` (#11296) est retirée ; l'alerte
        # part même si des lots d'intake attendent sans preneur, et les nomme.
        if count:
            action = ("Action: %d lot(s) in intake are not started (%s): unblock "
                      "or assign them, add a decision (ameesh decide), or close #%d"
                      % (count, reasons, int(split["id"])))
        else:
            action = ("Action: add roadmap items or a decision (ameesh decide), "
                      "or close #%d" % int(split["id"]))
        out.append(su._alert(
            "roadmap_exhausted", None, None, 1, None,
            "roadmap exhausted for %s: the pilot noted it on split lot #%d; idle "
            "execution agents are asleep until a startable lot, an assigned actionable "
            "lot, or pilot/orchestrator mail arrives, or the pilot notes `%s %s`; "
            "burst hosts are released by the host drain (#3167 B). %s" % (
                project, int(split["id"]), REOPENED_PREFIX, project, action),
            lot=int(split["id"]), project=project,
            responsible=_owner_of(rows)))
    return out


#: #11707 : dossier du plan d'un projet dans le canon (canon §4 : « un lot
#: vient de `plan/<projet>/` validé par l'owner »)
PLAN_DIR = "plan/%s/"


def project_plan(canons, project: str) -> list:
    """#11707 : les fiches WorkPackage du plan de `project`, celles dont le
    chemin (relatif au bundle) est sous `plan/<projet>/`."""
    prefix = PLAN_DIR % project
    out = []
    for canon in canons or ():
        for package in getattr(canon, "packages", ()) or ():
            fiche = getattr(package, "fiche", None)
            path = str(getattr(fiche, "bundle_path", "") or getattr(fiche, "path", "")
                       or "")
            if path.startswith(prefix) or ("/" + prefix) in path:
                out.append(package)
    return out


#: #11707 : documents du plan lus par `(dépôt, commit, dossier)` ; un commit ne
#: change pas, la passe d'alertes ne relit pas git à chaque tour
_PLAN_DOCUMENTS: dict = {}


def _plan_documents(source, project: str) -> list:
    """#11707 (remarque de mty-amh-impl-08) : les fichiers `.md` sous
    `plan/<projet>/` d'une source du canon, au commit exact qu'elle a lu (ou
    dans ses fichiers de travail), quel que soit leur type : une feuille de
    route tenue en une fiche `Index` (tableau) est un plan. Lève `OSError` ou
    `subprocess.CalledProcessError` sur une lecture impossible."""
    import subprocess
    from pathlib import Path
    prefix = (getattr(source, "prefix", "") or "").strip("/")
    rel = "/".join(part for part in (prefix, (PLAN_DIR % project).rstrip("/")) if part)
    commit = getattr(source, "commit", "") or ""
    repo = getattr(source, "repo", "") or getattr(source, "directory", "") or ""
    if getattr(source, "mode", "git") == "git" and commit and repo:
        key = (repo, commit, rel)
        if key not in _PLAN_DOCUMENTS:
            listed = subprocess.run(
                ["git", "-C", repo, "ls-tree", "-r", "--name-only", commit, "--",
                 rel + "/"], capture_output=True, text=True, timeout=30, check=True)
            if len(_PLAN_DOCUMENTS) > 256:
                _PLAN_DOCUMENTS.clear()
            _PLAN_DOCUMENTS[key] = [line for line in listed.stdout.splitlines()
                                    if line.endswith(".md")]
        return list(_PLAN_DOCUMENTS[key])
    base = Path(getattr(source, "directory", "") or "") / (PLAN_DIR % project)
    return sorted(str(p) for p in base.rglob("*.md")) if base.is_dir() else []


def plan_state(canons, project: str) -> tuple[str, str]:
    """#11707 : `("present" | "absent" | "unreadable", détail)` du plan de
    `project` : une fiche WorkPackage chargée ou un document sous
    `plan/<projet>/` d'une source du canon. Une source illisible sans plan
    trouvé ailleurs rend « unreadable »."""
    if project_plan(canons, project):
        return "present", ""
    errors = []
    for canon in canons or ():
        for source in getattr(canon, "sources", ()) or ():
            try:
                if _plan_documents(source, project):
                    return "present", ""
            except Exception as exc:  # noqa: BLE001 - une source illisible est dite
                errors.append("%s: %s" % (getattr(source, "member", "?"),
                                          str(exc)[:120]))
    if errors:
        return "unreadable", "; ".join(errors)
    return "absent", ""


def plan_alerts(db, listing: list, canons, *, canon_error: str | None = None) -> list:
    """#11707 : `roadmap_plan_missing`, une alerte à l'owner par projet dont le
    plan est absent du canon (ni fiche WorkPackage ni document sous
    `plan/<projet>/`, `plan_state`) ou illisible (canon en échec de
    chargement, source illisible). Jamais de lot : le notifieur la pousse une
    fois (dédoublonnage par clé) tant qu'elle dure. Sans canon configuré ni
    erreur de chargement, rien n'est dit : l'absence n'est pas une mesure."""
    from . import projects as projects_mod
    if not canons and not canon_error:
        return []
    out = []
    projects = sorted({p for row in listing for p in projects_mod.agent_projects(row)})
    for project in projects:
        if canon_error:
            why = "unreadable (canon load failed: %s)" % str(canon_error)[:160]
        else:
            state, detail = plan_state(canons, project)
            if state == "present":
                continue
            why = ("unreadable (%s)" % detail if state == "unreadable"
                   else "absent (no document under %s in the canon)"
                   % (PLAN_DIR % project))
        rows = [row for row in listing if project in projects_mod.agent_projects(row)]
        out.append(su._alert(
            "roadmap_plan_missing", None, None, 1, None,
            "plan of %s %s: no lot is opened for idle capacity (canon §4); idle "
            "agents sleep. Action: add the plan cards (%s) or a decision "
            "(ameesh decide)" % (project, why, PLAN_DIR % project),
            project=project, responsible=_owner_of(rows)))
    return out

# --------------------------------------------------------------------------
# #11577 : revue d'un hold de découpage (#11707 : la tâche de sous-usage,
# le refus d'épuisement et les lots d'intake sans preneur de #11296 sont retirés)
# --------------------------------------------------------------------------

#: #11577 : marque, sur le lot de découpage, de la revue de hold envoyée au
#: pilote quand tous les lots cités par le hold sont pris, livrés ou validés.
HOLD_REVIEW_NOTE_PREFIX = "split hold review:"
#: #11595 : état du notifieur, `{lot de découpage: {"key": hold, "waited":
#: [lots cités non résolus à la première lecture du hold]}}`
HOLD_REVIEW_STATE_KEY = "split_hold_waited"
#: #11640 : marque, sur le lot de découpage, de la fenêtre datée posée d'office
#: sur un hold sans lot attendu : `split hold window: <clé du hold> …` avec le
#: réveil armé à l'heure où la tâche de sous-usage peut repartir. Le débit la
#: lit comme une fenêtre d'observation du pilote (#4235).
HOLD_WINDOW_NOTE_PREFIX = "split hold window:"
def _task_pilots(db, project: str, split: dict, *, listing=(), cfg=None,
                 canons=None) -> list:
    """Les pilotes du projet (`alert_briefs.project_pilots`), repli sur
    l'assigné du lot de découpage — la règle de `alert_stale_exhaustion`."""
    from . import alert_briefs
    try:
        pilots = sorted({
            str(name).strip()
            for name in alert_briefs.project_pilots(
                project, listing, cfg=cfg, db=db, canons=canons)
            if str(name or "").strip()})
    except Exception:  # noqa: BLE001 - repli sur l'assigné du découpage
        pilots = []
    if not pilots:
        assignee = str((split or {}).get("assignee") or "").strip()
        if assignee:
            pilots = [assignee]
    return pilots


def _marked(db, lot: int, prefix: str, key: str) -> bool:
    """La marque `<prefix> <key>` est-elle déjà au journal du lot ? Une
    lecture en échec répond oui : le doute n'envoie pas deux fois."""
    wanted = "%s %s" % (prefix, key)
    try:
        events = work.events(db, int(lot), None) or ()
    except Exception:  # noqa: BLE001
        return True
    for row in events:
        note = str((row or {}).get("note") or "")
        if note == wanted or note.startswith(wanted + " "):
            return True
    return False


def _send_task(db, project: str, split: dict, body: str, *, prefix: str,
               key: str, summary: str, listing=(), cfg=None, canons=None,
               actor: str = DECOUPAGE_ACTOR) -> list:
    """Envoie `body` aux pilotes, une fois par `key` (marque au journal du lot
    de découpage et clé d'idempotence du courrier). Rend les pilotes servis."""
    from . import mail
    lot = int(split["id"])
    if _marked(db, lot, prefix, key):
        return []
    alerted = []
    import hashlib
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    idem = "file-decoupage-%s-%d-%s" % (
        re.sub(r"[^a-z]+", "-", prefix.lower()).strip("-"), lot, digest)
    for name in _task_pilots(db, project, split, listing=listing, cfg=cfg,
                             canons=canons):
        try:
            sent = mail.send(db, actor, name, body, work_item_id=str(lot),
                             idempotency_key=idem)
        except ValueError as exc:
            # clé déjà servie avec un autre corps (marque perdue) : déjà envoyé
            if "already used" not in str(exc):
                continue
            sent = 0
        except Exception:  # noqa: BLE001 - la passe suivante réessaie
            continue
        if sent is not None:
            alerted.append(name)
    if not alerted:
        return []
    try:
        work.note(db, lot, "%s %s %s (pilot %s alerted)"
                  % (prefix, key, summary, ", ".join(alerted)), actor=actor)
    except Exception:  # noqa: BLE001 - le courrier est parti
        pass
    return alerted

def _hold_cited_state(db, ident: int, project: str | None = None) -> bool | None:
    """#11577, #11588 : le lot cité `ident` est-il pris, livré ou validé ?
    None s'il n'existe pas (référence étrangère : message, décision) ou s'il
    est réservé à un exécutant externe (#3447 : ce n'est pas un lot à confier,
    il ne retient pas la revue). #11651 : None aussi pour un lot d'un autre
    projet que `project` (hors de ce découpage). Une lecture en échec ne
    conclut pas : False (le doute ne réveille pas)."""
    try:
        item = work.get(db, int(ident))
    except Exception:  # noqa: BLE001 - lecture en échec : pas de conclusion
        return False
    if item is None:
        return None
    if str(item.get("external_executor") or "").strip():
        return None
    if project is not None:
        from . import projects as projects_mod
        other = projects_mod.lot_project(item)
        if other is not None and other != project:
            return None
    if str(item.get("assignee") or "").strip():
        return True
    state = str(item.get("state") or "")
    if state in lifecycle.DELIVERED or state == lifecycle.VALIDATED:
        return True
    if (state == lifecycle.CLOSED
            and str(item.get("close_reason") or "") in ("delivered", "done")):
        return True
    return False


def hold_cited_lots(db, split_id: int, note: str, project: str | None = None
                    ) -> tuple[list[int], list[int]]:
    """#11577, #11588 : `(connus, non résolus)` des lots cités `#N` par un hold
    de découpage. Le lot de découpage lui-même, les références étrangères
    (numéro qui ne désigne aucun lot : message, décision), les lots réservés
    à un exécutant externe (#3447) et, #11651, les lots d'un autre projet que
    `project` (le découpage ne les confie pas) sont ignorés."""
    known: list[int] = []
    pending: list[int] = []
    for ident in referenced_lots(note):
        number = int(ident)
        if number == int(split_id) or number in known:
            continue
        resolved = _hold_cited_state(db, number, project)
        if resolved is None:
            continue
        known.append(number)
        if not resolved:
            pending.append(number)
    return known, pending


def hold_key(hold: dict) -> str:
    """#11595, #11640 : la clé d'un hold de découpage — sa pose et l'empreinte
    de sa note ; un hold reposé ou réécrit porte une autre clé."""
    import hashlib
    note = str((hold or {}).get("note") or "")
    digest = hashlib.sha256(note.encode("utf-8")).hexdigest()[:12]
    return "%d-%s" % (int(float((hold or {}).get("since") or 0.0)), digest)

def review_hold(db, project: str, split: dict, hold: dict, *, listing=(),
                cfg=None, canons=None, actor: str = DECOUPAGE_ACTOR,
                state: dict | None = None) -> dict | None:
    """#11577, #11588 : un hold de découpage qui cite des lots est relu quand
    tous ses lots cités (hors lots réservés à un exécutant externe) sont pris,
    livrés ou validés : le pilote (porteur du lot de découpage) est réveillé
    une fois par hold (`pilote : servir ou relever le hold de #N`, marque
    `hold review:` sur le lot). Le hold lui-même reste au pilote : la passe ne
    le lève ni ne touche à l'état `roadmap:`. Rend le geste ou None.

    #11595 : seuls comptent les lots cités encore non résolus quand le hold
    est lu pour la première fois (instantané sous `HOLD_REVIEW_STATE_KEY` de
    `state`, pris à la passe qui suit le hold). Un lot déjà pris ou livré à
    ce moment décrit la file, le hold ne l'attend pas ; sans lot attendu, pas
    de revue : le hold attend un événement, pas un lot. Un instantané perdu
    est repris à la lecture suivante (le doute ne réveille pas)."""
    if split is None or not hold:
        return None
    lot = int(split["id"])
    note = str(hold.get("note") or "")
    known, pending = hold_cited_lots(db, lot, note, project)
    key = hold_key(hold)
    memo = {} if state is None else state.setdefault(HOLD_REVIEW_STATE_KEY, {})
    entry = memo.get(str(lot))
    if not isinstance(entry, dict) or entry.get("key") != key:
        entry = memo[str(lot)] = {"key": key, "waited": list(pending)}
    waited = [int(ident) for ident in entry.get("waited") or ()
              if int(ident) in known]
    if not waited or any(ident in pending for ident in waited):
        return None
    taken = ", ".join("#%d" % ident for ident in waited)
    body = (
        "Hold de découpage #%d (%s) : les lots cités %s sont tous pris, livrés "
        "ou validés. Le hold n'a plus d'objet : pilote : servir ou relever le "
        "hold de #%d (ameesh work note %d \"unhold: …\")."
        % (lot, project, taken, lot, lot))
    alerted = _send_task(db, project, split, body,
                         prefix=HOLD_REVIEW_NOTE_PREFIX, key=key,
                         summary="%d resolved" % len(waited), listing=listing,
                         cfg=cfg, canons=canons, actor=actor)
    if not alerted:
        return None
    return {"lot": lot, "pilots": alerted, "cited": waited}
