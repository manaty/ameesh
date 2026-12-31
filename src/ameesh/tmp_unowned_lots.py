# SPDX-License-Identifier: AGPL-3.0-only
"""#11618 — un `tmp_unowned` de plus de 7 jours ouvre un lot déterministe.

Un dossier de la racine temporaire gérée sans fichier de propriétaire de ce
mesh n'est jamais supprimé (#2326). Son constat `tmp_unowned` reste visible
dans `ameesh alerts`, mais aucun agent ne le porte : l'auditeur le lit à sa
passe sans geste sur ces répertoires. Passé 7 jours (`first_seen`, porté par
`since`), un lot est ouvert :

* `source` et `unique_ref` sont l'empreinte stable de `(hôte, chemin)` : un
  seul lot par chemin et par hôte, même après plusieurs passes ou une
  reprise ;
* l'assigné est un agent vivant présent sur l'hôte du chemin (l'agent nommé
  par le constat d'abord s'il est vivant sur cet hôte, sinon le premier nom
  stable) ; sans agent vivant sur l'hôte, aucun lot n'est ouvert et le brief
  retombe sur le bureau (`alert_briefs`) ;
* le corps du lot porte la commande d'inspection, la règle « sauver puis
  retirer » et la branche `preserve/<hôte>/<nom>` pour un worktree avant
  `git worktree remove` (jamais `--force`) ;
* la ligne `gone` de la passe de ménage (ou la disparition de l'alerte dans
  le notificateur) clôt le lot `done` avec sa note ;
* aucune suppression automatique n'est ajoutée (#2326 inchangé) et aucun
  courrier n'est adressé à l'owner.
"""
from __future__ import annotations

import hashlib
import os
import shlex
import time

from . import storage, work
from .work import WorkError

#: âge à partir duquel un `tmp_unowned` ouvre un lot (7 jours)
THRESHOLD_S = 7 * 24 * 3600.0
#: borne du titre d'un lot (même horizon que les autres titres mécaniques)
MAX_TITLE = 200
#: préfixe des sources / références durables
SOURCE_PREFIX = "tmp_unowned"


def _text(value, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _utc(value) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(value)))
    except (TypeError, ValueError, OverflowError):
        return "—"


def fingerprint(host, path) -> str:
    """Empreinte stable du chemin sur un hôte (jamais de données brutes)."""
    raw = "%s\0%s" % (str(host or ""), str(path or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def source_for(alert: dict) -> str:
    """Identité durable d'un constat `tmp_unowned` : hôte + empreinte du chemin."""
    if not isinstance(alert, dict):
        return ""
    host = _text(alert.get("host"), 120)
    path = str(alert.get("path") or "").strip()
    if not host or not path:
        return ""
    return "%s:%s:%s" % (SOURCE_PREFIX, host, fingerprint(host, path))


def _since(alert: dict):
    value = alert.get("since") if isinstance(alert, dict) else None
    if value is None:
        value = alert.get("first_seen") if isinstance(alert, dict) else None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def age_s(alert: dict, now: float | None = None) -> float:
    """Âge du constat depuis `first_seen` (`since`), 0 si inconnu."""
    since = _since(alert)
    if since is None:
        return 0.0
    now = time.time() if now is None else float(now)
    return max(0.0, now - since)


def is_due(alert: dict, now: float | None = None) -> bool:
    """Le constat a-t-il dépassé 7 jours (`first_seen`) ?"""
    if not isinstance(alert, dict) or alert.get("type") not in (None, "tmp_unowned"):
        return False
    if not alert.get("host") or not alert.get("path"):
        return False
    since = _since(alert)
    if since is None:
        return False
    now = time.time() if now is None else float(now)
    return now - since >= THRESHOLD_S


def _unavailable(row: dict, closed: set) -> bool:
    """Un agent du registre ne porte pas un constat s'il ne peut pas agir.

    Mêmes preuves que `alert_briefs._unavailable` (retiré, hôte aux claims
    fermés, arrêté/mort, bail non vivant), plus le mode `externe` : une
    session humaine n'est pas l'agent d'exécution présent sur l'hôte.
    """
    if not isinstance(row, dict):
        return True
    if row.get("retired_ts") is not None:
        return True
    if str(row.get("mode") or "") == "externe":
        return True
    host = str(row.get("host") or "")
    if host and host in closed:
        return True
    if str(row.get("status") or "") in ("stopped", "dead"):
        return True
    if "lease_live" in row and not row.get("lease_live"):
        return True
    return False


def host_agents(listing, host: str, *, closed=(), preferred=None) -> list[str]:
    """Les agents vivants présents sur `host`, dans l'ordre déterministe.

    L'agent nommé par le constat (`preferred`) passe d'abord s'il est vivant
    sur cet hôte ; les autres suivent par nom croissant.
    """
    host = str(host or "")
    closed_set = set(closed or ())
    names = []
    for row in listing or ():
        if not isinstance(row, dict):
            continue
        if str(row.get("host") or "") != host:
            continue
        if _unavailable(row, closed_set):
            continue
        name = str(row.get("name") or "").strip()
        if name:
            names.append(name)
    names = sorted(set(names))
    preferred = str(preferred or "").strip()
    if preferred and preferred in names:
        names.remove(preferred)
        names.insert(0, preferred)
    return names


def pick_agent(listing, host: str, *, closed=(), preferred=None) -> str | None:
    """L'agent vivant de l'hôte du chemin, ou None (repli bureau)."""
    names = host_agents(listing, host, closed=closed, preferred=preferred)
    return names[0] if names else None


def _closed_hosts(db) -> set:
    try:
        from . import alert_briefs
        return alert_briefs.claims_closed_hosts(db)
    except Exception:  # noqa: BLE001 — une lecture en échec ne ferme rien
        return set()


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


def inspection_command(alert: dict) -> str:
    command = str((alert or {}).get("command") or "").strip()
    if command:
        return command
    path = str((alert or {}).get("path") or "")
    return "ls -la -- %s" % shlex.quote(path) if path else "ls -la"


def preserve_branch(host: str, path: str) -> str:
    """Branche de sauvegarde `preserve/<hôte>/<nom>` d'un worktree."""
    name = os.path.basename(str(path or "").rstrip("/")) or "worktree"
    try:
        from . import housekeeping_archive
        return "preserve/%s/%s" % (
            housekeeping_archive._branch_part(host, "host"),
            housekeeping_archive._branch_part(name, "worktree"))
    except Exception:  # noqa: BLE001 — nom simple, jamais bloquant
        safe_host = str(host or "host").replace("/", "-") or "host"
        safe_name = name.replace("/", "-") or "worktree"
        return "preserve/%s/%s" % (safe_host, safe_name)


def brief_text(alert: dict) -> str:
    """Texte du brief/constat : inspection, règle de sauvegarde, worktree."""
    path = _text(alert.get("path"), 400)
    host = _text(alert.get("host"), 120) or "?"
    command = inspection_command(alert)
    branch = preserve_branch(alert.get("host") or "", alert.get("path") or "")
    lines = [
        "Temporary directory without owner file of this mesh on host %s: %s."
        % (host, path),
    ]
    lot = alert.get("lot")
    if lot is not None:
        try:
            lot_id = int(lot)
        except (TypeError, ValueError):
            lot_id = None
        if lot_id:
            lines.append("Follow-up lot #%d is assigned to you." % lot_id)
    lines += [
        "Inspect it with: %s" % command,
        "Rule: save then remove (sauver puis retirer) — save any useful work "
        "before moving or removing it; automatic deletion stays forbidden "
        "(#2326).",
        "If it holds a Git worktree: push any unpushed work to branch %s "
        "before `git worktree remove` (never `--force`)." % branch,
        "Once the directory is gone, the housekeeping `gone` line closes the "
        "lot.",
    ]
    return " ".join(lines)


def _title(alert: dict) -> str:
    host = _text(alert.get("host"), 120) or "hôte inconnu"
    path = _text(alert.get("path"), MAX_TITLE)
    title = "tmp_unowned : %s sur %s (sans propriétaire depuis plus de 7 jours)" % (
        path, host)
    return title[:MAX_TITLE]


def _body(alert: dict, source: str) -> str:
    path = str(alert.get("path") or "")
    host = str(alert.get("host") or "")
    branch = preserve_branch(host, path)
    lines = [
        "Lot déterministe du constat `tmp_unowned` (#11618).",
        "",
        "Hôte : %s" % (_text(host, 120) or "—"),
        "Chemin : %s" % (path or "—"),
        "Premier constat : %s" % _utc(_since(alert)),
        "Commande d'inspection : %s" % inspection_command(alert),
        "Empreinte stable (source) : `%s`" % source,
        "",
        "Règle « sauver puis retirer » : inspecter d'abord avec la commande "
        "ci-dessus ; sauvegarder tout travail utile avant de déplacer ou de "
        "retirer le répertoire. Aucune suppression automatique (#2326) : le "
        "ménage ne supprime jamais un dossier sans fichier de propriétaire de "
        "ce mesh.",
        "Si le répertoire contient un worktree Git : pousser le travail non "
        "poussé sur la branche `%s` avant de retirer le worktree avec "
        "`git worktree remove` (jamais `--force`)." % branch,
        "",
        "Ce lot n'est créé qu'une fois par chemin sur cet hôte ; la ligne "
        "`gone` de la passe de ménage le clôt automatiquement.",
    ]
    return "\n".join(lines)


def _is_open(row: dict) -> bool:
    return str(row.get("state") or "") not in tuple(work.COMPLETED)


def _find_existing(db, source: str, ref: str | None = None, *,
                   strict: bool = False) -> dict | None:
    ref = ref if ref is not None else source
    try:
        row = storage.of(db).work.by_unique_ref(ref)
    except Exception:  # noqa: BLE001 — lecture de repli
        if strict:
            raise
        row = None
    if row is not None:
        return row
    if not source:
        return None
    try:
        rows = list(storage.of(db).work.by_source(source))
    except Exception:  # noqa: BLE001
        if strict:
            raise
        rows = []
    if not rows:
        return None
    open_row = next((item for item in rows if _is_open(item)), None)
    return open_row or rows[-1]


def ensure_lot(db, alert: dict, *, listing=None, closed_hosts=None, cfg=None,
               now: float | None = None, actor: str = work.SYSTEM_SENDER,
               log=None) -> dict | None:
    """Ouvre (ou retrouve) le lot durable du constat, s'il est dû.

    Rend `{lot, created, assignee, source}` ou None : constat trop jeune,
    sans hôte/chemin, ou hôte sans agent vivant (le brief retombe au bureau).
    Idempotent : `unique_ref` dérivée de `(hôte, chemin)` rend le
    lot existant, même clos, après une interruption ou une seconde passe.
    """
    if not isinstance(alert, dict) or alert.get("type") not in (None, "tmp_unowned"):
        return None
    if not is_due(alert, now):
        return None
    source = source_for(alert)
    if not source:
        return None
    existing = _find_existing(db, source)
    if existing is not None:
        return {"lot": int(existing["id"]), "created": False,
                "assignee": existing.get("assignee") or "", "source": source}
    if listing is None:
        try:
            listing = storage.of(db).operations.listing()
        except Exception as exc:  # noqa: BLE001 — pas de lot sans registre lisible
            if log is not None:
                log("[tmp_unowned] listing unreadable, no lot for %s (%s)"
                    % (source, type(exc).__name__))
            return None
    closed = _closed_hosts(db) if closed_hosts is None else set(closed_hosts)
    host = str(alert.get("host") or "")
    candidates = host_agents(listing, host, closed=closed,
                             preferred=alert.get("agent"))
    if not candidates:
        if log is not None:
            log("[tmp_unowned] no live agent on host %s: no lot for %s"
                % (host or "?", source))
        return None
    app = _project_for(db, alert, cfg)
    body = _body(alert, source)
    title = _title(alert)
    for assignee in candidates:
        try:
            item = work.add(
                db, title=title, type="evolution", source=source, app=app,
                body=body, assignee=assignee, priority=2, actor=actor,
                cfg=cfg, footprint=[], impact=None, unique_ref=source,
                note="constat tmp_unowned de plus de 7 jours (#11618)")
        except WorkError as exc:
            # Assigné refusé (tenue budget, pause opérateur, retiré entre la
            # lecture et l'écriture) : essayer l'agent vivant suivant de
            # l'hôte ; sans candidat, le brief retombe au bureau.
            if log is not None:
                log("[tmp_unowned] assignee %s refused for %s: %s"
                    % (assignee, source, _text(exc, 160)))
            continue
        except Exception as exc:  # noqa: BLE001 — la passe ne tombe pas
            if log is not None:
                log("[tmp_unowned] lot not created for %s: %s"
                    % (source, _text(exc, 160)))
            return None
        return {"lot": int(item["id"]), "created": not item.get("existing"),
                "assignee": item.get("assignee") or assignee, "source": source}
    return None


def resolve_lot(db, alert: dict | None = None, *, host: str | None = None,
                path: str | None = None, note: str = "", now=None,
                actor: str = work.SYSTEM_SENDER, log=None) -> str:
    """Clôt le lot durable encore ouvert, une seule fois.

    Rend `closed` si cet appel l'a clos, `terminal` s'il n'y a rien à faire
    (absent, déjà clos), `retry` si une lecture ou la clôture a échoué.
    """
    alert = dict(alert) if isinstance(alert, dict) else {}
    if host is not None:
        alert["host"] = host
    if path is not None:
        alert["path"] = path
    lot_id = None
    if alert.get("lot") is not None:
        try:
            lot_id = int(alert.get("lot"))
        except (TypeError, ValueError):
            lot_id = None
    if lot_id is None:
        source = source_for(alert)
        if not source:
            return "terminal"
        # #11618 (relecture) : sans `lot` lié, la recherche par source fait
        # partie de la clôture durable ; une lecture en échec doit être
        # retentée, jamais confondue avec « pas de lot » (`terminal`).
        try:
            existing = _find_existing(db, source, strict=True)
        except Exception as exc:  # noqa: BLE001 — lecture en échec, à retenter
            if log is not None:
                log("[tmp_unowned] lot for %s unreadable: %s"
                    % (source, type(exc).__name__))
            return "retry"
        if existing is None:
            return "terminal"
        lot_id = int(existing["id"])
    if lot_id <= 0:
        return "terminal"
    try:
        item = work.get(db, lot_id)
    except Exception as exc:  # noqa: BLE001 — lecture en échec, à retenter
        if log is not None:
            log("[tmp_unowned] lot #%s unreadable: %s"
                % (lot_id, type(exc).__name__))
        return "retry"
    if item is None or not _is_open(item):
        return "terminal"
    if not note:
        note = ("constat tmp_unowned disparu (hôte %s, chemin %s) : ligne gone "
                "de la passe" % (_text(alert.get("host"), 120) or "—",
                                 _text(alert.get("path"), 400) or "—"))
    try:
        work.close(db, lot_id, done=True, note=note, actor=actor)
    except WorkError as exc:
        try:
            current = work.get(db, lot_id)
        except Exception:  # noqa: BLE001
            current = None
        if current is not None and not _is_open(current):
            return "terminal"
        if log is not None:
            log("[tmp_unowned] lot #%d not closed: %s" % (lot_id, _text(exc, 160)))
        return "retry"
    except Exception as exc:  # noqa: BLE001 — la notification continue
        if log is not None:
            log("[tmp_unowned] lot #%d not closed: %s" % (lot_id, _text(exc, 160)))
        return "retry"
    return "closed"


def resolve_for_source(db, host: str, path: str, *, note: str = "",
                       actor: str = work.SYSTEM_SENDER, log=None) -> str:
    """Clôt le lot du chemin `path` sur `host` (ligne `gone` de la passe)."""
    return resolve_lot(db, host=host, path=path, note=note, actor=actor, log=log)
