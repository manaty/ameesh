# SPDX-License-Identifier: AGPL-3.0-only
"""#11708 (#11705 A2, canon §4) : plafond de lots ouverts par projet.

Le plafond est un réglage de projet du canon compilé
(`projects.<projet>.open_lots_cap` de `processus/mecanique.yaml`) : aucune
valeur n'est écrite ici, aucun client n'est nommé (§7). Sans plafond déclaré,
ou sans canon lisible, rien n'est refusé : aucun plafond n'est supposé, comme
le seuil du panier (#2584).

La porte est tenue **dans la transaction d'écriture** du lot, par le stockage
(`PostgresWork.add`, `backlog_add`, et `backlog_basket_add` quand la ligne
ouvre un panier), sous un verrou consultatif par projet : deux créations
concurrentes ne franchissent jamais le plafond à deux. Tous les chemins de
création passent par ces écritures : `work add` (suites `--parent-lot`
comprises), la file d'amélioration, le lot que le veilleur GitHub ouvre d'un
ticket, l'auditeur, le découpage et les créateurs mécaniques.

Les véhicules (porteurs de paquet `integration/**`, titre horaire ; releases
`release/**`, lot `source = release`) ne comptent pas et ne sont jamais
refusés.

Au plafond, une création passe seulement avec une **exception typée** dont la
preuve est relue, puis attachée au journal du lot créé :

* `panne` : une alerte liée (`panne:alert:<app>/<type>/<key>`, ligne
  ouverte de `app_alerts` du projet) ou un incident lié
  (`panne:incident:<lot>`, lot `bug` ouvert du projet) ;
  un créateur mécanique de panne (incident CI, empreinte §16, relevé nocturne,
  dérive de déploiement) prouve par sa propre source (`panne_source`), qui
  doit être exactement celle du lot créé ;
* `blocked` : le lot bloqué d'un autre projet (`blocked:<lot>`, lot d'un
  projet autre que celui du plafond, à l'état `blocked` ou `waiting_human` —
  le lot Nexlink bloqué du canon §4, sans nom de projet écrit ici, §7) ;
* `owner` : une décision de l'owner signée (`owner:<décision>`, réponse
  signée, preuve revérifiée, non remplacée, posée sur le projet du plafond)
  dont l'option choisie et signée **est** la création : son libellé est
  exactement `open-lot:<projet> <titre du lot>`, sans autre mot (revue
  #11708 : une portée structurée, et le choix de cette option est l'accord
  explicite ; « refuser open-lot:… » ou une décision sur un autre sujet ne
  prouvent rien). Le libellé est couvert par la signature
  (`answer_digest`). Une décision ne sert qu'une création. ameesh n'a pas de courrier signé distinct : la
  décision signée (`ameesh decide`) est ce message.

Une preuve qui existe ne suffit pas (revue #11708) : l'énoncé du lot créé
(titre ou corps) la cite — `#<lot>`, `#<décision>`, `<app>/<type>/<key>` —,
comme le canon §4 le demande (« nommées dans l'énoncé avec leur preuve »).
Une référence sans rapport avec la création ne passe donc pas.

Sans exception, rien n'est créé : la demande entre au **panier de
débordement** (`work_open_cap_overflow`, une ligne par demande, rejouée sans
doublon) et le refus dit le plafond, le compte, les exceptions et l'entrée.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import creation_gate

#: les exceptions admises au plafond, avec la forme de leur preuve
KINDS = ("panne", "blocked", "owner")
#: les états d'un lot qui ne compte plus (livré, fusionné, fermé)
CLOSED_STATES = ("delivered", "merged", "promoted", "closed")

EXCEPTIONS_HELP = (
    "--cap-exception panne:alert:<app>/<type>/<key> | panne:incident:<lot>"
    " (outage) ; blocked:<lot> (blocked lot of another project) ; owner:<decision>"
    " (signed owner decision)")

#: les lots de release par leur source (préparation, passation) : véhicules
RELEASE_SOURCE_PREFIXES = ("release-preflight:", "release-handoff:")

#: le marqueur de portée d'une option qui demande une création au plafond
OPEN_LOT_MARKER = "open-lot:"

_LOT = re.compile(r"^#?([0-9]+)$")


class CapError(ValueError):
    """Une exception de plafond mal formée ou dont la preuve ne tient pas."""


class OpenLotsCapExceeded(creation_gate.CreationRefused):
    """Le projet est au plafond et la création n'a pas d'exception (#11708).

    Sous-classe du refus de la porte : les appelants qui savent déjà qu'une
    création peut être refusée (#9569) le traitent sans code nouveau."""

    def __init__(self, project: str, cap: int, count: int, entry: int | None = None):
        self.project, self.cap, self.count, self.entry = project, cap, count, entry
        super().__init__(message(project, cap, count, entry))


@dataclass(frozen=True)
class CapException:
    """Une exception au plafond et sa preuve typée."""

    kind: str
    ref: str

    def label(self) -> str:
        return "%s:%s" % (self.kind, self.ref)


def message(project: str, cap: int, count: int, entry: int | None = None) -> str:
    text = ("creation refused: project %s has %d open lot(s), cap %d (canon §4,"
            " vehicles excluded). Exceptions, with a typed proof attached to the"
            " lot: %s." % (project, count, cap, EXCEPTIONS_HELP))
    if entry is not None:
        text += (" No lot was created: the request is entry #%d of the overflow"
                 " basket (`ameesh work overflow`)." % int(entry))
    else:
        text += " No lot was created."
    return text


def cap_for(cfg, project: str) -> int | None:
    """Le plafond déclaré du projet, sinon None (aucun n'est supposé)."""
    project = str(project or "").strip()
    if cfg is None or not project or not getattr(cfg, "canon", ""):
        return None
    from . import mechanics
    try:
        return mechanics.configured(cfg).open_lots_cap(project)
    except Exception:  # noqa: BLE001 - canon illisible : aucun plafond supposé
        return None


def is_vehicle(*, branch="", title="", source="") -> bool:
    """Un véhicule (paquet, release) : hors du compte, jamais refusé."""
    from . import packet_composition, packet_guard
    branch = str(branch or "").strip()
    if branch and (packet_guard.is_packet_branch(branch)
                   or packet_guard.branch_of(branch).startswith("release/")):
        return True
    source = str(source or "").strip()
    if source == "release" or source.startswith(RELEASE_SOURCE_PREFIXES):
        return True
    return packet_composition.is_carrier(branch=branch, title=title)


def count_open(db, project: str) -> int:
    """Les lots ouverts du projet, véhicules exclus."""
    rows = db.query(
        "SELECT branch, title, source FROM work_items"
        " WHERE app = %s AND state <> ALL(%s)",
        (project, list(CLOSED_STATES)))
    return sum(1 for row in rows
               if not is_vehicle(branch=row.get("branch"), title=row.get("title"),
                                 source=row.get("source")))


def parse(text) -> CapException | None:
    """`--cap-exception` : `panne:alert:…`, `panne:incident:N`, `blocked:N`,
    `owner:N`. Vide : None. La preuve `source:` est réservée aux créateurs
    mécaniques (`panne_source`), jamais donnée à la main."""
    text = str(text or "").strip()
    if not text:
        return None
    kind, _, ref = text.partition(":")
    kind, ref = kind.strip().lower(), ref.strip()
    if kind not in KINDS or not ref:
        raise CapError("cap exception %r: expected %s" % (text, EXCEPTIONS_HELP))
    if kind == "panne":
        what, _, value = ref.partition(":")
        if what not in ("alert", "incident") or not value.strip():
            raise CapError("cap exception %r: panne:alert:<app>/<type>/<key> or"
                           " panne:incident:<lot>" % text)
        if what == "incident" and not _LOT.match(value.strip()):
            raise CapError("cap exception %r: panne:incident:<lot number>" % text)
        return CapException("panne", "%s:%s" % (what, value.strip()))
    if not _LOT.match(ref):
        raise CapError("cap exception %r: %s:<number>" % (text, kind))
    return CapException(kind, _LOT.match(ref).group(1))


def panne_source(source: str) -> CapException | None:
    """L'exception d'un créateur mécanique de panne : sa propre source."""
    source = " ".join(str(source or "").split())
    return CapException("panne", "source:" + source) if source else None


def _cites(statement: str, ref: str, *, number: bool = True) -> bool:
    """L'énoncé cite la preuve : `#<n>` (numéro entier), sinon le texte tel quel."""
    statement = str(statement or "")
    if number:
        return re.search(r"#%d(?![0-9])" % int(ref), statement) is not None
    return str(ref) in statement


def _require_cited(statement: str, ref: str, label: str, *, number: bool = True) -> None:
    if not _cites(statement, ref, number=number):
        raise CapError("cap exception %s: the lot statement (title or body) does not"
                       " cite %s%s (canon §4: the proof is named in the statement)"
                       % (label, "#" if number else "", ref))


def _fold(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def owner_option_label(project: str, title: str) -> str:
    """Le libellé exact de l'option qui demande la création au plafond."""
    return "%s%s %s" % (OPEN_LOT_MARKER, str(project or "").strip(),
                        " ".join(str(title or "").split()))


def owner_option_requests(label: str, *, project: str, title: str) -> bool:
    """Le libellé de l'option signée est exactement la création de `title`
    dans `project` (`open-lot:<projet> <titre>`, espaces et casse ignorés) :
    aucun autre mot, donc ni refus ni condition."""
    if not _fold(title) or not str(project or "").strip():
        return False
    return _fold(label) == _fold(owner_option_label(project, title))


def _owner_decision_used(db, ref: str) -> int | None:
    """Le lot déjà ouvert sur cette décision owner au plafond, sinon None."""
    rows = db.query(
        "SELECT work_item_id FROM work_item_events WHERE note LIKE %s LIMIT 1",
        ("open lots cap exception (owner:%d,%%" % int(ref),))
    return int(rows[0]["work_item_id"]) if rows else None


def _lot(db, ident: int) -> dict | None:
    rows = db.query("SELECT id, type, app, state FROM work_items WHERE id = %s",
                    (int(ident),))
    return dict(rows[0]) if rows else None


def verify(db, exception: CapException, *, source: str = "", project: str = "",
           statement: str = "", title: str = "") -> str:
    """Relit la preuve et son lien avec la création (projet, citation dans
    l'énoncé `statement`) ; rend la ligne de journal du lot, sinon `CapError`."""
    from . import work_lifecycle
    kind, ref = exception.kind, exception.ref
    project = str(project or "").strip()
    if kind == "panne":
        what, _, value = ref.partition(":")
        if what == "source":
            if not value or value != " ".join(str(source or "").split()):
                raise CapError("cap exception panne: the outage source %r is not the"
                               " source of the lot" % value)
            return "outage, mechanical source %s" % value
        if what == "incident":
            lot = _lot(db, int(value.lstrip("#")))
            if lot is None:
                raise CapError("cap exception panne: incident lot #%s not found" % value)
            if lot["type"] != "bug" or lot["state"] in CLOSED_STATES:
                raise CapError("cap exception panne: lot #%s is not an open incident"
                               " (bug)" % value)
            if str(lot.get("app") or "").strip() != project:
                raise CapError("cap exception panne: incident #%s is not an outage of"
                               " project %s" % (value, project))
            _require_cited(statement, lot["id"], "panne")
            return "outage, linked incident #%d" % int(lot["id"])
        if what == "alert":
            parts = value.split("/", 2)
            if len(parts) != 3 or not all(part.strip() for part in parts):
                raise CapError("cap exception panne: alert <app>/<type>/<key>")
            rows = db.query(
                "SELECT app, type, key FROM app_alerts"
                " WHERE app = %s AND type = %s AND key = %s AND resolved_at IS NULL",
                tuple(parts))
            if not rows:
                raise CapError("cap exception panne: no open alert %s" % value)
            if parts[0].strip() != project:
                raise CapError("cap exception panne: alert %s is not an outage of"
                               " project %s" % (value, project))
            _require_cited(statement, value, "panne", number=False)
            return "outage, linked alert %s" % value
        raise CapError("cap exception panne: unknown proof %r" % ref)
    if kind == "blocked":
        lot = _lot(db, int(ref))
        if lot is None:
            raise CapError("cap exception blocked: lot #%s not found" % ref)
        app = str(lot.get("app") or "").strip()
        if not app or app == project:
            raise CapError("cap exception blocked: lot #%s is not a lot of another"
                           " project" % ref)
        if lot["state"] not in (work_lifecycle.BLOCKED, work_lifecycle.WAITING_HUMAN):
            raise CapError("cap exception blocked: lot #%s is not blocked (state %s)"
                           % (ref, lot["state"]))
        _require_cited(statement, lot["id"], "blocked")
        return "blocked lot #%d of project %s" % (int(lot["id"]), app)
    if kind == "owner":
        from . import decisions
        view = decisions.get(db, int(ref))
        if view is None:
            raise CapError("cap exception owner: decision #%s not found" % ref)
        answer = view.get("answer") or {}
        if view.get("state") != "answered" or answer.get("channel") != "signed":
            raise CapError("cap exception owner: decision #%s has no signed answer" % ref)
        if not str(answer.get("by") or "").startswith("human:"):
            raise CapError("cap exception owner: decision #%s was not answered by a"
                           " human" % ref)
        if str(view.get("project") or "").strip() != project:
            raise CapError("cap exception owner: decision #%s does not concern project"
                           " %s" % (ref, project))
        _require_cited(statement, ref, "owner")
        option = answer.get("option")
        label = next((str(o.get("label") or "") for o in view.get("options") or ()
                      if option and o.get("key") == option), "")
        if not owner_option_requests(label, project=project, title=title):
            raise CapError(
                "cap exception owner: the signed option of decision #%s is not this"
                " creation (its label must be exactly %r, nothing else; ask:"
                " ameesh decide ask --option 'a=%s' ...)"
                % (ref, owner_option_label(project, title),
                   owner_option_label(project, title)))
        used = _owner_decision_used(db, ref)
        if used is not None:
            raise CapError("cap exception owner: decision #%s already opened lot #%d"
                           % (ref, used))
        ok, why = decisions.verify_proof(db, view)
        if not ok:
            raise CapError("cap exception owner: decision #%s: %s" % (ref, why))
        try:
            decisions.require_current(db, view)
        except Exception as exc:  # noqa: BLE001 - autorité remplacée : refus
            raise CapError("cap exception owner: decision #%s: %s" % (ref, exc)) from None
        return "owner request, signed decision #%d by %s" % (int(ref), answer["by"])
    raise CapError("cap exception: unknown kind %r" % kind)


def resolve(cfg, db, *, project: str, exception=None, branch="", title="",
            source="", body="") -> dict | None:
    """La garde à passer au stockage, ou None (pas de plafond, véhicule).

    Une exception fournie est relue ici, avant l'écriture : une preuve qui ne
    tient pas refuse (`CapError`) même sous le plafond — on ne garde pas une
    fausse preuve au journal."""
    if is_vehicle(branch=branch, title=title, source=source):
        return None
    if not creation_gate.applies(db):
        return None  # double de test sans SQL, connexion médiée : aucune file lue
    cap = cap_for(cfg, project)
    if cap is None:
        return None
    if isinstance(exception, str):
        exception = parse(exception)
    proof = (verify(db, exception, source=source, project=project,
                    statement="%s\n%s" % (title or "", body or ""), title=title)
             if exception is not None else None)
    return {"project": str(project).strip(), "cap": int(cap),
            "exception": exception.label() if exception is not None else None,
            "proof": proof}


#: le verrou consultatif du plafond d'un projet (transaction d'écriture)
LOCK_SQL = ("SELECT pg_advisory_xact_lock(hashtextextended("
            "current_schema() || ':open-lots-cap:' || %s, 0))")


def check_in_tx(tx, guard: dict | None) -> None:
    """Sous le verrou du projet, refuse la création au plafond sans exception.

    Appelé par le stockage dans la transaction de l'INSERT. La preuve déjà
    relue (`resolve`) est journalisée par l'appelant sur le lot créé."""
    if not guard:
        return
    tx.query(LOCK_SQL, (guard["project"],))
    label = str(guard.get("exception") or "")
    if label.startswith("owner:"):
        # une décision, une création : relu sous le verrou du projet
        used = _owner_decision_used(tx, label.partition(":")[2])
        if used is not None:
            raise CapError("cap exception owner: decision #%s already opened lot #%d"
                           % (label.partition(":")[2], used))
    count = count_open(tx, guard["project"])
    if count >= int(guard["cap"]) and not guard.get("exception"):
        raise OpenLotsCapExceeded(guard["project"], int(guard["cap"]), count)


def journal_note(guard: dict | None) -> str | None:
    """La ligne de journal de l'exception, attachée au lot créé."""
    if not guard or not guard.get("exception"):
        return None
    return ("open lots cap exception (%s, cap %d): %s"
            % (guard["exception"], int(guard["cap"]), guard.get("proof") or ""))


def overflow(db, *, project: str, title: str, body: str = "", type: str = "evolution",  # noqa: A002
             source: str = "", issue_ref: str | None = None,
             parent_lot: int | None = None, actor: str = "", cap: int,
             count: int) -> int:
    """Dépose la demande refusée au panier de débordement ; rend l'entrée.

    Une demande rejouée (même projet, titre et source, entrée non reprise)
    compte une tentative de plus au lieu d'une seconde ligne."""
    reason = "open lots cap %d reached (%d open)" % (int(cap), int(count))
    rows = db.query(
        "INSERT INTO work_open_cap_overflow"
        " (project, title, body, type, source, issue_ref, parent_lot, actor, cap,"
        "  open_count, reason)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (project, md5(title || chr(10) || source))"
        "   WHERE promoted_item_id IS NULL"
        " DO UPDATE SET attempts = work_open_cap_overflow.attempts + 1,"
        "   last_at = now(), open_count = excluded.open_count,"
        "   reason = excluded.reason"
        " RETURNING id",
        (project, " ".join(str(title or "").split()), body or "", type or "evolution",
         " ".join(str(source or "").split()), issue_ref or None,
         None if parent_lot is None else int(parent_lot), actor or "", int(cap),
         int(count), reason))
    return int(rows[0]["id"])


def entries(db, *, project: str | None = None, open_only: bool = True,
            limit: int = 100) -> list[dict]:
    """Les entrées du panier de débordement, les plus anciennes d'abord."""
    where, args = [], []
    if project:
        where.append("project = %s")
        args.append(project)
    if open_only:
        where.append("promoted_item_id IS NULL")
    sql = ("SELECT id, project, title, type, source, issue_ref, parent_lot, actor,"
           " cap, open_count, reason, attempts,"
           " extract(epoch from created_at)::float8 AS created_ts,"
           " extract(epoch from last_at)::float8 AS last_ts, promoted_item_id"
           " FROM work_open_cap_overflow")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id LIMIT %s"
    args.append(int(limit))
    return [dict(row) for row in db.query(sql, tuple(args))]
