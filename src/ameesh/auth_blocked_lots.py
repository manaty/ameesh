# SPDX-License-Identifier: AGPL-3.0-only
"""#10847 — rattacher chaque épisode `auth_blocked` à un lot de suivi.

Un `auth_blocked` demande un geste humain (reconnexion device-auth ou commande
de connexion) ; sans lot, l'épisode reste visible dans les alertes mais ne
laisse aucune trace de suivi exploitable par la boucle d'auto-réparation.

Une identité durable par **cause** (`exploitation.alert_cause_key`, sans
l'instant d'épisode, ni `lot`, ni `title`) sert de `source` au lot :

* un seul lot ouvert par cause : les passes suivantes, les acquittements et
  les réblocages courts de l'hystérésis #10331 réutilisent ce lot, sans en
  créer un par battement ;
* le lot est assigné à l'humain responsable (jamais à un agent : la
  reconnexion est un geste physique, aucun jeton n'est lu ni copié) ;
* à la résolution effective de l'alerte (une seule fois, après l'événement
  `alert.resolved`), une intention durable de clôture est écrite dans l'état
  de notification puis reprise à chaque passe jusqu'à ce que le lot soit clos
  `done` avec une note de résolution explicite ;
* un nouvel épisode après clôture ouvre un lot de récidive qui cite le
  précédent dans son titre et son corps ;
* aucun événement historique n'est réécrit : seuls les nouveaux
  `alert.raised` / `alert.resolved` portent le `lot` du suivi ; une levée
  dont le lot n'a pas pu être créé attend la passe suivante, et l'écriture
  d'un événement déjà présent pour la même clé et le même lot est idempotente
  après une interruption ;
* chaque lot porte l'identité durable de son épisode (`unique_ref`, dérivée
  de la cause, de la clé de notification et de `since`) : une reprise après
  arrêt avant sauvegarde de l'état retrouve le lot déjà créé, même clos, sans
  ouvrir de fausse récidive ni doubler la paire d'événements.

Aucune migration : `work_items.source` (index 0492) et le `data` JSONB des
événements suffisent. Les écritures sont sérialisées par un verrou consultatif
sur la source, comme les empreintes (#3607).
"""
from __future__ import annotations

import hashlib
import time

from . import exploitation, storage, work
from .work import WorkError

#: borne du titre d'un lot (même horizon que les autres titres mécaniques)
MAX_TITLE = 200


def source_for(alert: dict) -> str:
    """L'identité durable de la cause d'une alerte `auth_blocked` bornée R2."""
    if not isinstance(alert, dict):
        return ""
    clean = {key: value for key, value in alert.items()
             if key not in ("lot", "title")}
    clean["type"] = "auth_blocked"
    return exploitation.alert_cause_key(clean) or "auth_blocked"


def episode_ref(alert: dict, key: str | None = None) -> str:
    """#10847 : identité durable d'un épisode, portée par le lot (`unique_ref`).

    Une récidive de la même cause a la même clé de notification ; l'instant
    `since` distingue les épisodes. Le hachage borne la clé et la sépare des
    autres usages de `unique_ref`. Relue par le magasin à la création, elle
    rend le lot déjà créé pour cet épisode même après une interruption qui
    n'aurait pas sauvegardé l'état de notification."""
    if key is None:
        from . import notify as notify_mod
        key = notify_mod.key_of(alert)
    source = source_for(alert)
    since = alert.get("since") if isinstance(alert, dict) else None
    try:
        since_token = "%.6f" % float(since) if since is not None else ""
    except (TypeError, ValueError):
        since_token = repr(since)
    digest = hashlib.sha256(
        ("%s|%s|%s" % (source, key, since_token)).encode("utf-8")).hexdigest()
    return "auth_blocked:episode:" + digest


def _text(value, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _utc(value) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(value)))
    except (TypeError, ValueError, OverflowError):
        return "—"


def _target(alert: dict) -> str:
    harness = _text(alert.get("harness"), 80) or "harnais inconnu"
    account = _text(alert.get("account"), 120)
    return "%s/%s" % (harness, account) if account else harness


def _title(alert: dict, previous_id: int | None = None) -> str:
    host = _text(alert.get("host"), 120) or "hôte inconnu"
    title = "auth_blocked : reconnecter %s sur %s" % (_target(alert), host)
    if previous_id is not None:
        suffix = " (récidive de #%d)" % int(previous_id)
        room = max(1, MAX_TITLE - len(suffix))
        title = title[:room].rstrip() + suffix
    return title[:MAX_TITLE]


def _body(alert: dict, source: str, previous: dict | None = None) -> str:
    lines = [
        "Suivi automatique de l'alerte `auth_blocked` (#10847).",
        "",
        "Cause : `%s`" % source,
        "Agent : %s" % (_text(alert.get("agent"), 160) or "—"),
        "Hôte : %s" % (_text(alert.get("host"), 120) or "—"),
        "Harnais / compte : %s" % _target(alert),
        "Depuis : %s" % _utc(alert.get("since")),
    ]
    detail = _text(alert.get("detail"), 800)
    if detail:
        lines += ["Détail : %s" % detail]
    lines += [
        "",
        "Reconnexion physique : un humain reconnecte le compte (device-auth ou",
        "commande de connexion rappelée par l'alerte). Aucun jeton n'est lu ni",
        "copié par un agent. Ce lot n'appelle aucun développement : l'alerte se",
        "lève dès qu'un compte sain est de nouveau choisi, et le lot est alors",
        "clos automatiquement avec sa note de résolution.",
    ]
    if previous is not None:
        closed = previous.get("closed_ts")
        when = " (clos le %s)" % _utc(closed) if closed is not None else ""
        lines += ["", "Récidive du lot #%d%s : même cause, nouvel épisode "
                      "d'authentification." % (int(previous["id"]), when)]
    return "\n".join(lines)


def _human_for(alert: dict, router=None, cfg=None) -> str | None:
    if router is not None:
        try:
            human, _source = router.resolve(alert)
            if isinstance(human, str) and human.startswith("human:"):
                return human
        except Exception:  # noqa: BLE001 — un routage illisible ne crée pas de lot
            pass
    value = alert.get("responsible")
    if isinstance(value, str):
        value = value.strip()
        if value.startswith("human:"):
            return value
    return None


def _project_for(db, alert: dict, cfg) -> str:
    value = str((alert or {}).get("project") or "").strip()
    if value:
        return value
    agent = str((alert or {}).get("agent") or "").strip()
    cfg = cfg if cfg is not None else getattr(db, "cfg", None)
    if agent and cfg is not None:
        try:
            from . import work_projects
            value = work_projects.agent_project(cfg, db, agent) or ""
        except Exception:  # noqa: BLE001 — projet inconnu, pas bloquant
            value = ""
    if value:
        return value
    return str(getattr(cfg, "project", "") or "").strip()


def _is_open(row: dict) -> bool:
    return str(row.get("state") or "") not in tuple(work.COMPLETED)


def ensure_lot(db, alert: dict, *, cfg=None, router=None, human: str | None = None,
               actor: str = work.SYSTEM_SENDER, now=None, log=None,
               closing: set[int] | None = None,
               episode: str | None = None) -> dict | None:
    """Rattache `alert` à son lot de suivi ouvert, ou en ouvre un.

    Rend `{lot, created, recurrence_of, source}` ; `None` si aucun humain
    responsable n'est joignable (rien n'est inventé). Sous verrou
    consultatif sur la source, un seul lot ouvert existe par cause. Un lot
    dont la clôture est en attente (`closing`, intention durable #10847)
    n'est jamais réutilisé : le nouvel épisode ouvre une récidive explicite.
    Chaque lot porte l'identité durable de son épisode (`unique_ref`, #10847) :
    un appel rejoué après une interruption rend ce lot, même clos, au lieu
    d'ouvrir une fausse récidive ; la référence d'épisode est cherchée en
    premier, avant tout réemploi d'un lot ouvert de la même cause.
    """
    if not isinstance(alert, dict) or alert.get("type") != "auth_blocked":
        return None
    source = source_for(alert)
    if not source:
        return None
    try:
        closing_ids = {int(value) for value in (closing or ())}
    except (TypeError, ValueError):
        closing_ids = set()
    human = human or _human_for(alert, router=router, cfg=cfg)
    if not human:
        if log is not None:
            log("[auth_blocked] no responsible human: follow-up lot not created "
                "for %s" % source)
        return None
    app = _project_for(db, alert, cfg)
    ref = episode or episode_ref(alert)
    with db.transaction() as tx:
        tx.query("SELECT pg_advisory_xact_lock(hashtextextended(lower(%s), 0))",
                 (source,))
        # #10847 : l'épisode déjà matérialisé (même si son lot est clos) prime
        # sur tout lot ouvert de la même cause : une reprise après interruption
        # ne doit jamais réutiliser le lot d'une récidive plus récente.
        existing = storage.of(tx).work.by_unique_ref(ref)
        if existing is not None:
            return {"lot": int(existing["id"]), "created": False,
                    "recurrence_of": None, "source": source}
        rows = list(storage.of(tx).work.by_source(source))
        open_row = next((row for row in rows
                         if _is_open(row) and int(row["id"]) not in closing_ids),
                        None)
        if open_row is not None:
            locked = storage.of(tx).work.lock(int(open_row["id"]))
            if locked is not None and _is_open(locked):
                return {"lot": int(locked["id"]), "created": False,
                        "recurrence_of": None, "source": source}
        previous = rows[-1] if rows else None
        previous_id = int(previous["id"]) if previous is not None else None
        recurrence = previous is not None and (
            not _is_open(previous) or previous_id in closing_ids)
        item = work._human_followup_lot(
            tx, title=_title(alert, previous_id if recurrence else None),
            source=source, app=app, body=_body(
                alert, source, previous if recurrence else None),
            assignee=human, priority=2, actor=actor, cfg=cfg,
            unique_ref=ref,
            note=("récidive du lot #%d (alerte auth_blocked close)" % previous_id
                  if recurrence else
                  "alerte auth_blocked rattachée à un lot de suivi (#10847)"))
        if item.get("existing"):
            # #10847 : l'épisode avait déjà son lot (interruption avant la
            # sauvegarde de l'état) ; c'est le même épisode, pas une récidive.
            return {"lot": int(item["id"]), "created": False,
                    "recurrence_of": None, "source": source}
        return {"lot": int(item["id"]), "created": True,
                "recurrence_of": previous_id if recurrence else None,
                "source": source}


def resolve_lot(db, alert: dict, *, now=None, actor: str = work.SYSTEM_SENDER,
                log=None) -> str:
    """Clôt le lot de suivi d'un épisode résolu, une seule fois.

    Rend un état explicite pour la reprise durable (#10847) :
    `closed` si cet appel a clos le lot, `terminal` si le lot est déjà clos
    ou absent (ou l'alerte sans lot), `retry` si la lecture ou la clôture a
    échoué et doit être retentée. Une erreur est journalisée, jamais
    fatale à la passe de notification.
    """
    if not isinstance(alert, dict) or alert.get("type") != "auth_blocked":
        return "terminal"
    try:
        lot_id = int(alert.get("lot"))
    except (TypeError, ValueError):
        return "terminal"
    if lot_id <= 0:
        return "terminal"
    try:
        item = work.get(db, lot_id)
    except Exception as exc:  # noqa: BLE001 — lecture en échec, à retenter
        if log is not None:
            log("[auth_blocked] follow-up lot #%s unreadable: %s"
                % (lot_id, type(exc).__name__))
        return "retry"
    if item is None or not _is_open(item):
        return "terminal"
    note = ("alerte auth_blocked résolue (cause %s, agent %s, hôte %s)"
            % (_text(alert.get("cause_key") or source_for(alert), 200),
               _text(alert.get("agent"), 160) or "—",
               _text(alert.get("host"), 120) or "—"))
    try:
        work.close(db, lot_id, done=True, note=note, actor=actor)
    except WorkError as exc:
        # course avec une clôture manuelle : le lot est déjà terminal
        try:
            current = work.get(db, lot_id)
        except Exception:  # noqa: BLE001
            current = None
        if current is not None and not _is_open(current):
            return "terminal"
        if log is not None:
            log("[auth_blocked] follow-up lot #%d not closed: %s"
                % (lot_id, _text(exc, 160)))
        return "retry"
    except Exception as exc:  # noqa: BLE001 — la notification continue
        if log is not None:
            log("[auth_blocked] follow-up lot #%d not closed: %s"
                % (lot_id, _text(exc, 160)))
        return "retry"
    return "closed"
