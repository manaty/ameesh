# SPDX-License-Identifier: AGPL-3.0-only
"""L165 (EP5) — install the mechanical role timers on a candidate host.

The packet composer, the GitHub watch, the CI watches and the alert delivery
are code. Their timers are installed on **every candidate host** of an elected
role; only the host that holds the live lease runs the command, through
``ameesh role run``. This module renders those user units and can install,
check or remove them.

#3383: the alert delivery (owner pushes, decision requests, agent briefs) was
left in the full ``ameesh-notify`` service, whose routes lived on one host
only (``pc-smichea``): when it was off, nothing was pushed (three times on
2026-10-24). The ``alerts`` pass is now a role timer too; a candidate that
cannot push to the role's responsible (and ``notify.default_human``) through
a remote channel (ntfy, slack, or nexlink with a usable fallback, #3536)
does not install the timer and reports the gap as an advisory warning
(#3402: the missing secret is not a failure, still less a deploy failure).

#3568: that warning was not enough when the *lease holder* was a host without
a route: the `alerts` timer exists only on route-capable candidates, so none
of them ran it and the owner was silent (2026-10-25, agents-1 holder without
ntfy, agents-2 standby with one). The `alerts` service now declares
``--pass alerts``: :mod:`ameesh.role_run` reads the route each candidate
publishes with its standing (``role_standings.notify_ok``) and runs the pass
on the holder when it can push, otherwise on the first candidate that can.
The delivery is elected by route, not only by the lease; the lease itself is
unchanged and a host without a route can still hold it (#3402).

The role carried by default is ``mesh-design``: it is already elected on
several hosts and its lease is the one that moves when a host stops. The
GitHub watcher named by the canon (``mty-amh-docs-01``) remains the recipient
of the intake mail; only the mechanical collection is elected.

Two consequences are made explicit instead of silent:

* the project→repository mappings of the canon's ``github_watch`` cards are
  completed in the host's ``github.projects`` when ``--install`` runs (a backup
  is kept, an existing mapping is never overwritten). The remaining settings
  (workflows, base, exclude_terms) are the operator's; when neither the host
  nor the canon declares a project, ``ci`` and ``issues`` are refused rather
  than left running every minute and reading nothing — the failure that #3327
  recurses on. ``--check`` fails on that gap, naming the missing project;
* when the timers are installed, the full ``ameesh-notify`` service skips the
  passes they carry (``--skip issues,github-watch,ci,alerts``) by a drop-in:
  the same GitHub work must not be done by both the service and the role timer
  (double reading), two delivery states must not push the same alert twice,
  and every other pass — take, budget handoff, WIP sweep — is kept by
  default. ``alerts`` is skipped only where its timer is installed.

#3854: the hourly packet tick of #3845 (``scripts/paquet-horaire.py``) is a
role timer too, under the same ``mesh-design`` lease. Its unit keeps the name
of ``deploy/systemd/ameesh-paquet-horaire.{service,timer}`` so a copy made by
hand is replaced, not doubled; it needs the dedicated clone declared in
``paquet-horaire.env``, and a candidate without it reports the gap as an
advisory warning, like the alerts route.

#5748: the release tick (``ameesh release tick``: the canon cutoffs and the
packet watch, #2448, #3364) is a role timer too. Since #5015 a host declares
``release.role``/``packet_watch.role`` and the tick fences itself under
``role run --pass release``, but ``ameesh-release.timer`` was posed by hand on
one host only: the elected takeover moved the lease, not the timer (agents-1,
04/11, holder of ``mesh-design`` without the unit). The unit keeps the name of
``deploy/systemd/ameesh-release.{service,timer}`` so a hand copy is replaced,
not doubled. It is planned only on a host whose configuration names this
role: a legacy host-pinned cutter (no ``role``) is neither rewritten nor
removed here, its migration stays a gesture of the bureau.

#5863: the auditor's short pass (``docs/AUDITEUR.md``) is woken by a mail from
``ameesh``. Its timer was posed by hand on the candidates of the ``auditeur``
role (24/10, #3371), every three hours (``00/3:15``) while the canon card says
every hour, and nothing compared it with a versioned unit. ``role timers
--role auditeur`` now renders it: one pass, ``auditeur-court``, hourly at :15
on the wall clock, under ``role run auditeur`` (only the lease holder mails).
The unit keeps the name of the hand copy, ``ameesh-auditeur-court``, so the
staging replaces it instead of doubling it. #10186 adds the nightly
reference-table publication, ``ameesh-estimates``, under the same role lease;
neither pass touches the notifier drop-in, which belongs to the observation
role. A mesh without an ``auditeur`` role installs nothing.

#6643: the hourly timer no longer mails blindly. It runs ``ameesh auditor
tick`` under the same lease; the tick skips the pass when no mail arrived
since the previous one, ``debit --check`` is 0, no deadline falls in the hour
and no head or gate changed (freeze, merge, CI, staging), and journals the
skip as an ``auditor.pass`` event without a mail (no turn is opened). A read
error plays the pass; only a played pass mails the auditor.

#11707 (canon §4): steering is on events only. The hourly short pass is no
longer planned; ``--install`` stops and removes ``ameesh-auditeur-court``
where it is posed and ``--check`` names it while it remains. The auditor's
only weekly cadence is ``ameesh-auditeur-hebdo`` (Mondays 06:00Z, ``ameesh
auditor hebdo``): three figures to the owner, one ``info`` mail per ISO week.

#6777: the daily impact-map measurement (``carte.yml``) is a role timer too.
GitHub starts its cron six to eight hours late, outside the measurement
window [00:00, 07:00)Z; the hand-posed ``ameesh-carte.timer`` of #6157 was
never installed on the candidates, so every scheduled run skipped and the map
stayed stale. ``carte`` dispatches ``carte.yml`` (``planifie=true``) at 01:00Z
from the lease holder, and the workflow guard still decides to measure
(freshness, packet, window). The unit keeps the hand name ``ameesh-carte`` so
a hand copy is replaced, not doubled.

The units are user units, like ``ameesh-release.timer``. This module never
runs ``systemctl`` during rendering; ``--install``/``--remove``/``--check``
do, unless ``--no-apply`` is given.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config as config_mod
from . import db as db_mod
from . import fingerprints
from . import plan_github
from . import registry
from .roles import AUDITOR_ROLES, DESIGN_ROLES

#: #7661 : le rôle d'observation n'est plus un nom de persona. L'agent dont la
#: fiche déclare le rôle de conception (`conception`/`design`, lus au registre
#: que `canon sync` projette de la carte) porte les passes mécaniques EP5. Un
#: mesh sans ce rôle n'installe rien et ne lève aucune alerte de rôle manquant.
#: (repris de `sous_utilisation.DESIGN_ROLES` pour ne pas importer tout le
#: module au chargement)
OBSERVATION_ROLES = DESIGN_ROLES
#: installed layout of the command, as the systemd units spell it
DEFAULT_BIN = "%h/.local/share/ameesh/venv/bin/ameesh"
#: override for tests and isolated hosts
SYSTEMD_DIR_ENV = "AMEESH_SYSTEMD_DIR"
#: the longest wait between two ticks of an observation timer. The witness of
#: #3327 is a takeover in less than five minutes; the passes keep their own
#: cadence (persisted cursors for the watch, the configured interval for the
#: projection), so a 90 s wake-up does not multiply GitHub calls.
MAX_OBSERVATION_INTERVAL_S = 90
#: systemd accepts ``OnUnitActiveSec=90s`` but not a bare float
_MIN_INTERVAL_S = 60
#: #3383: the alert delivery keeps the cadence of the full service it
#: replaces (``notify --interval 30``); a decision request is pushed within a
#: tick of the holder, whatever host the owner's post is.
ALERTS_INTERVAL_S = 30
#: the passes the full service always leaves to the role timers (#3327)
_OBSERVATION_PASSES = ("issues", "github-watch", "ci")
#: #4172: the backlog coherence pass closes deterministic findings and sends
#: one digest per project. A six-hour cadence is enough: a closure is a
#: backlog hygiene gesture, not a race, and the digest is idempotent.
COHERENCE_INTERVAL_S = 6 * 3600

#: #3854: the hourly packet tick (#3845), a tick every ten minutes; the script
#: composes at most one carrier per hour and otherwise follows the open one
PAQUET_PASS = "paquet-horaire"
PAQUET_UNIT = "ameesh-paquet-horaire"
PAQUET_INTERVAL_S = 600
PAQUET_ENV = "~/.config/ameesh/paquet-horaire.env"
PAQUET_SCRIPT = "scripts/paquet-horaire.py"
PAQUET_DESCRIPTION = "ameesh paquet horaire sans agent (#3845)"

#: #5748: the release tick under the elected role (#2448, #5015); 60 s with a
#: 180 s role lease is a takeover within five minutes (deploy/systemd unit)
RELEASE_PASS = "release"
RELEASE_UNIT = "ameesh-release"
RELEASE_INTERVAL_S = 60
RELEASE_DESCRIPTION = "ameesh release at the compiled canon cutoffs (#2448)"

#: #6777: the daily impact-map measurement dispatch. GitHub starts the
#: carte.yml cron six to eight hours late every day, outside the measurement
#: window [00:00, 07:00)Z; the hand-posed host timer of #6157 was never
#: installed on the candidates, so the schedule always skipped. The dispatch
#: now leaves at 01:00Z from the elected role; the workflow guard
#: (scripts/carte-fenetre.py) remains the only place that decides to measure.
#: The unit keeps the name of the hand copy so `role timers` replaces it,
#: never doubles it.
CARTE_PASS = "carte"
CARTE_UNIT = "ameesh-carte"
CARTE_INTERVAL_S = 24 * 3600
CARTE_CALENDAR = "*-*-* 01:00:00 UTC"
CARTE_DESCRIPTION = "ameesh — impact-map measurement dispatch in its window (#6777)"

NOCTURNE_PASS = "psql-nocturne"
NOCTURNE_INTERVAL_S = 24 * 3600
NOCTURNE_CALENDAR = "*-*-* 01:47:00 UTC"
NOCTURNE_DESCRIPTION = "ameesh — daily psql dispatch in its window (#7483)"
#: #11381: packets run only the psql contract; the night run alone covers the
#: pilot list. After the window (06Z) and its last jobs (07Z), the watch opens
#: a root-cause lot for the pilot on a red night, and one on a missing night.
NOCTURNE_WATCH_PASS = "psql-nocturne-watch"
NOCTURNE_WATCH_UNIT = "ameesh-psql-nocturne-watch"
NOCTURNE_WATCH_CALENDAR = "*-*-* 07:15:00 UTC"
NOCTURNE_WATCH_DESCRIPTION = "ameesh — red or missing psql night → root-cause lot (#11381)"

#: #7865: le balayage des dépenses pré-déléguées doit passer AVANT la bascule
#: du jour UTC, sinon le jour suivant peut être facturé alors que la
#: projection dépassait déjà le plafond. Une fois par jour, sous le bail élu
#: (le même que le paquet) : chaque candidat porte la minuterie, seul le
#: titulaire exécute. Un arrêt en échec sort en 1 et a déjà été escaladé au
#: responsable du grant par `spend.sweep` (fil + journal systemd).
SPEND_PASS = "spend-sweep"
SPEND_UNIT = "ameesh-spend-sweep"
SPEND_INTERVAL_S = 24 * 3600
SPEND_CALENDAR = "*-*-* 23:30:00 UTC"
SPEND_DESCRIPTION = "ameesh — daily spend sweep before the UTC day rolls (#7865)"

#: #5863: the auditor's short pass, every hour as the canon card says; :15 on
#: the wall clock, the minute of the hand copy it replaces.
#: #7661: `AUDITOR_ROLE` is the ROLE class token (what a card declares), not a
#: persona name; the holder is resolved by its card, under any name.
#: #7792: the token is the one in `roles.py`; the unit and mail names stay the
#: same, they are derived from it.
AUDITOR_ROLE = AUDITOR_ROLES[0]
AUDITOR_PASS = AUDITOR_ROLE + "-court"
AUDITOR_UNIT = "ameesh-" + AUDITOR_PASS
AUDITOR_INTERVAL_S = 3600
AUDITOR_CALENDAR = "*-*-* *:15:00"
AUDITOR_DESCRIPTION = "ameesh — auditor short pass, hourly, under the elected role lease (#5863)"
AUDITOR_MAIL = ("Passage court (chaque heure). Consigne : ameesh/docs/%s.md, à jour."
                % AUDITOR_ROLE.upper())
#: #6643: the unit runs `ameesh auditor tick`, not the blind mail. `vm.sh`
#: probes this attribute with the CLI it is about to control: a rollback to a
#: CLI that predates it re-poses the unit with that CLI before checking it,
#: instead of judging N's unit stale under N-1 (and turning the rollback red).
AUDITOR_TICK = True

#: #11707 (canon §4, cadrage #11705) : pilotage sur événement seulement. Le
#: passage horaire ci-dessus n'est plus planifié : ses unités, déjà posées sur
#: les candidats, sont arrêtées et retirées par `--install` et signalées par
#: `--check`. Les noms restent (clé du courrier de passe, sonde de `vm.sh`).
RETIRED_UNITS = (AUDITOR_UNIT,)
#: #11707 : la seule cadence qui reste à l'auditeur hors des nuits : les trois
#: chiffres du lundi à l'owner (`ameesh auditor hebdo`), un courrier `info`
#: par semaine ISO. La passe n'ouvre ni tour ni lot.
WEEKLY_PASS = AUDITOR_ROLE + "-hebdo"
WEEKLY_UNIT = "ameesh-" + WEEKLY_PASS
WEEKLY_INTERVAL_S = 7 * 24 * 3600
WEEKLY_CALENDAR = "Mon *-*-* 06:00:00 UTC"
WEEKLY_DESCRIPTION = ("ameesh — auditor weekly figures to the owner, under the "
                      "elected role lease (#11707)")

#: #10186: la table de référence (L157b) reste le passage de l'auditeur, mais
#: le maillage n'a plus à attendre un tour d'agent pour la publier : la fiche
#: Agent qui déclare `auditeur` porte aussi cette minuterie quotidienne, et
#: seul le détenteur du bail vivant exécute la passe (`role run` l'authentifie
#: par `AMEESH_ROLE` + `AMEESH_LEASE_EPOCH`). Un maillage dont les lots
#: tournent hors ameesh déclare donc son auditeur au canon et reçoit la table
#: sans grant d'acteur système. Une passe par nuit, pas davantage (L157b).
ESTIMATES_PASS = "estimates"
ESTIMATES_UNIT = "ameesh-estimates"
ESTIMATES_INTERVAL_S = 24 * 3600
ESTIMATES_CALENDAR = "*-*-* 02:20:00 UTC"
ESTIMATES_DESCRIPTION = ("ameesh — nightly reference-table publication, under "
                         "the auditor's role lease (#10186)")

#: #10400 : la passe quotidienne A12 de l'auditeur (étude #6308, U18). Une
#: synthèse par fenêtre, déposée dans le journal par `ameesh repair-sweep`
#: sous le bail ; 03:30Z, après la table de référence et avant le jour. La
#: passe est en observation seule : elle n'ouvre aucun lot et ne répare rien.
SWEEP_PASS = "repair-sweep"
SWEEP_UNIT = "ameesh-repair-sweep"
SWEEP_INTERVAL_S = 24 * 3600
SWEEP_CALENDAR = "*-*-* 03:30:00 UTC"
SWEEP_DESCRIPTION = ("ameesh — daily A12 synthesis, under the auditor's role "
                     "lease (#10400)")


class TimerError(RuntimeError):
    """The timers cannot be rendered or installed (actionable message)."""


@dataclass(frozen=True)
class TimerSpec:
    """One mechanical pass and the unit that wakes it under the role lease."""

    name: str
    only: str
    interval_s: int
    description: str
    #: non-empty when this pass cannot run on this host (missing settings)
    blocked: str = ""
    detail: str = ""
    #: #3402: blocked for a missing secret (the owner's notify route): reported,
    #: never a failure of --check or --install (canon §3, absent credential)
    advisory: bool = False

    @property
    def unit(self) -> str:
        if self.name == PAQUET_PASS:
            return PAQUET_UNIT
        if self.name == RELEASE_PASS:
            return RELEASE_UNIT
        if self.name == AUDITOR_PASS:
            return AUDITOR_UNIT
        if self.name == WEEKLY_PASS:
            return WEEKLY_UNIT
        if self.name == CARTE_PASS:
            return CARTE_UNIT
        if self.name == NOCTURNE_PASS:
            return "ameesh-psql-nocturne"
        if self.name == NOCTURNE_WATCH_PASS:
            return NOCTURNE_WATCH_UNIT
        if self.name == SPEND_PASS:
            return SPEND_UNIT
        if self.name == ESTIMATES_PASS:
            return ESTIMATES_UNIT
        if self.name == SWEEP_PASS:
            return SWEEP_UNIT
        return "ameesh-role-%s" % self.name

    @property
    def service(self) -> str:
        return self.unit + ".service"

    @property
    def timer(self) -> str:
        return self.unit + ".timer"

    def as_json(self) -> dict:
        return {
            "name": self.name,
            "unit": self.unit,
            "only": self.only,
            "interval_s": self.interval_s,
            "description": self.description,
            "blocked": self.blocked,
            "detail": self.detail,
            "advisory": self.advisory,
        }


def _clamp_interval(seconds, *, default: int) -> int:
    try:
        value = int(float(seconds))
    except (TypeError, ValueError):
        value = default
    return max(_MIN_INTERVAL_S, min(MAX_OBSERVATION_INTERVAL_S, value))


def _watch_declarations(cfg, log=None):
    """The canon's ``github_watch`` cards: projects, repositories, cadences.

    The cards are the shared source of truth for the watched repositories;
    a host without the local ``github`` key can still collect them. A canon
    that cannot be read is a gap to report, never a silent empty watch.
    """
    try:
        from . import canon, github_watch
        declarations = github_watch.subscriptions(canon.load_configured(cfg), log)
    except Exception as exc:  # noqa: BLE001 - a declaration error is a gap, not a crash
        return [], "canon github_watch unreadable: %s" % " ".join(str(exc).split())[:200]
    if not declarations:
        return [], "no github_watch declaration in the canon"
    return list(declarations), ""


def _config_path(cfg) -> Path:
    raw = str(getattr(cfg, "config_path", "") or "").strip()
    if not raw:
        raise TimerError("no configuration file is loaded (AMEESH_CONFIG or "
                         "~/.config/ameesh/config.json): cannot sync github.projects")
    return Path(raw).expanduser()


def _sync_path(cfg) -> Path:
    """Write the github key where it is inherited from, not into a profile.

    A profile (#1466) replaces a top-level key as a whole. Adding ``github``
    to a profile that did not declare it would shadow the base's ``host``,
    ``interval``, ``workflows`` and ``base``; the edit therefore goes to the
    inherited base file when the profile leaves ``github`` out.
    """
    path = _config_path(cfg)
    base = str(getattr(cfg, "config_base", "") or "").strip()
    if not base:
        return path
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TimerError("profile configuration unreadable: %s: %s" % (path, exc)) from None
    if isinstance(profile, dict) and "github" not in profile:
        return Path(base).expanduser()
    return path


def _config_bytes(path: Path) -> tuple[bytes, int]:
    """Read a host configuration without following a link, and its mode."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise TimerError("configuration file not found: %s" % path) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise TimerError("configuration is not a regular file: %s" % path)
    if info.st_uid != os.geteuid():
        raise TimerError("configuration is not owned by this user: %s" % path)
    if info.st_mode & 0o022:
        raise TimerError("configuration is writable by group or others: %s" % path)
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def _atomic_config_write(path: Path, data: bytes, mode: int) -> None:
    candidate = path.with_name("." + path.name + ".role-timers.tmp")
    fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(candidate, path)
    finally:
        candidate.unlink(missing_ok=True)


@contextlib.contextmanager
def _config_lock(path: Path):
    """Verrou exclusif partagé par les écrivains de la configuration de l'hôte.

    #8109 : convention `<config>.lock`, prise pour tout le cycle
    relire-modifier-remplacer par ce module comme par le helper de staging
    (`deploy/mise-a-jour/canon-executant.py`). Fermer le descripteur rend le
    verrou ; un fichier de verrou non privé est refusé, jamais suivi.
    """
    verrou = path.with_name(path.name + ".lock")
    try:
        handle = os.open(verrou, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                         | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise TimerError("configuration lock unreadable: %s: %s"
                         % (verrou, exc.strerror or "?")) from None
    try:
        info = os.fstat(handle)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o022):
            raise TimerError(
                "configuration lock is not a private regular file: %s" % verrou)
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def sync_github_projects(cfg, declarations) -> dict:
    """Add the canon-watched projects missing from the host's ``github`` key.

    A candidate host used to be configured by hand; the canon's
    ``github_watch`` cards name every watched project and repository. Adding
    only a missing ``project: owner/repo`` entry is deterministic, never
    overwrites an existing project, and is backed up before the rewrite. The
    base/workflows settings stay the operator's: this is a repository mapping,
    not a full configuration copy.

    The read-modify-write runs under the configuration lock (#8109): a
    concurrent canon pin update is serialized, never overwritten.
    """
    wanted = {}
    for item in declarations or ():
        project = str(getattr(item, "project", "") or "").strip()
        repo = str(getattr(item, "repo", "") or "").strip()
        if project and repo and project.casefold() not in {key.casefold() for key in wanted}:
            wanted[project] = repo
    if not wanted:
        return {"added": [], "conflicts": [], "path": ""}
    path = _sync_path(cfg)
    with _config_lock(path):
        return _sync_github_projects_locked(path, wanted)


def _sync_github_projects_locked(path: Path, wanted: dict) -> dict:
    raw, mode = _config_bytes(path)
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TimerError("configuration is not valid JSON: %s: %s" % (path, exc)) from None
    if not isinstance(document, dict):
        raise TimerError("configuration is not a JSON object: %s" % path)
    github = document.setdefault("github", {})
    if github is None:
        github = document["github"] = {}
    if not isinstance(github, dict):
        raise TimerError("`github` is not an object in %s" % path)
    projects = github.setdefault("projects", {})
    if projects is None:
        projects = github["projects"] = {}
    if not isinstance(projects, dict):
        raise TimerError("`github.projects` is not an object in %s" % path)
    existing = {str(key).casefold(): key for key in projects}
    added, conflicts = [], []
    for project, repo in wanted.items():
        key = existing.get(project.casefold())
        if key is not None:
            current = projects[key]
            current_repo = current.get("repo") if isinstance(current, dict) else current
            if isinstance(current_repo, str) and current_repo.strip().casefold() != repo.casefold():
                conflicts.append({"project": key, "kept": current_repo.strip(), "repo": repo})
            continue
        projects[project] = repo
        existing[project.casefold()] = project
        added.append({"project": project, "repo": repo})
    if not added:
        return {"added": [], "conflicts": conflicts, "path": str(path)}
    backup = path.with_name(path.name + ".role-timers.bak")
    if backup.is_symlink() or (backup.exists() and not backup.is_file()):
        raise TimerError("backup path is not a regular file: %s" % backup)
    if backup.exists():
        backup.unlink()
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        os.fchmod(stream.fileno(), 0o600)
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    _atomic_config_write(path, text.encode("utf-8"), mode)
    return {"added": added, "conflicts": conflicts, "path": str(path)}


def candidates(row: dict) -> list[str]:
    """The hosts declared as candidates of ``row`` (elected role)."""
    return [str(value) for value in (row.get("candidats") or ())]


def is_candidate(row: dict, host: str) -> bool:
    """May this host carry the role's timers? Never touches configuration."""
    if str(row.get("releve") or "") == "election":
        return host in candidates(row)
    return str(row.get("host") or "") == host


def declared_roles(row: dict) -> list:
    """The roles the agent's card declares, read on its registry row (#7661).

    ``canon sync`` copies ``roles:``/``role:`` from the Agent card onto the
    registry row; a timer reads no canon checkout (#3327 B/P1), so that
    projection is the declaration it sees. An unreadable value declares no
    role, never a guessed one."""
    from . import sous_utilisation
    return sous_utilisation.row_roles(row or {})


def has_declared_role(row: dict, roles) -> bool:
    """Does the agent's card declare one of ``roles`` (#7661)?"""
    from . import sous_utilisation
    return sous_utilisation.row_has_role(row or {}, roles)


def _role_set(roles) -> set:
    from . import sous_utilisation
    return {sous_utilisation._canonical(role) for role in roles or ()}


def _auditor_roles() -> tuple:
    return AUDITOR_ROLES


def _has_role_in(declared, wanted) -> bool:
    """Une liste de rôles déclarés nomme-t-elle l'un des ``wanted`` ?"""
    return bool(_role_set(declared) & _role_set(wanted))


def is_observation(row: dict) -> bool:
    """Does this agent's card declare the design/observation role?"""
    return has_declared_role(row, OBSERVATION_ROLES)


def is_auditor(row: dict) -> bool:
    """Does this agent's card declare the auditor role? The pass is carried by
    the role, not by an agent named ``auditeur`` (#7661)."""
    return has_declared_role(row, _auditor_roles())


def role_holders(db, roles) -> list:
    """Registry names whose card declares one of ``roles``, sorted.

    Used to resolve a role token (``auditeur``) or the default observation
    role without assuming a persona name. An unreadable registry is an empty
    list: nothing is guessed."""
    try:
        rows = list(registry.overview(db) or [])
    except Exception:  # noqa: BLE001 - un registre illisible ne devine rien
        return []
    return sorted(row["name"] for row in rows
                  if row.get("name") and has_declared_role(row, roles))


#: the secrets file the role units load after ``env`` (see render_service)
NOTIFY_ENV = "~/.config/ameesh/notify.env"


def unit_env(path: str | None = None) -> dict:
    """The environment of a role unit: this process's, then ``notify.env``.

    ``EnvironmentFile`` semantics, enough for a check: ``KEY=VALUE`` lines,
    comments and blank lines ignored, one pair of surrounding quotes removed.
    A missing file is the optional ``EnvironmentFile=-`` of the unit. Values
    are never printed.
    """
    return dict(os.environ, **_env_file(path or NOTIFY_ENV))


def _env_file(path: str) -> dict:
    """The ``KEY=VALUE`` pairs of an ``EnvironmentFile`` (empty when absent)."""
    env = {}
    try:
        text = Path(os.path.expanduser(path)).read_text(encoding="utf-8")
    except OSError:
        return env
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key.strip()] = value
    return env


def paquet_reach(path: str | None = None, *, git=None) -> tuple[str, str]:
    """#3854: ``(blocked, detail)`` for the hourly packet tick on this host.

    The unit runs the script of a dedicated clone (``AMEESH_PAQUET_REPO`` in
    ``paquet-horaire.env``), advanced on ``origin/<target>`` before each tick.
    Without that file, that clone, or the script on the target (#3845 not
    landed, clone behind), the tick would fail every ten minutes: the pass is
    blocked instead. Empty strings when it can run. The path must be absolute:
    systemd reads ``EnvironmentFile`` literally (no ``~``, no working
    directory). ``origin/<target>`` is what the tick runs, so it is read first;
    the work tree only answers when git cannot.
    """
    target_path = Path(os.path.expanduser(path or PAQUET_ENV))
    if not target_path.is_file():
        return ("%s missing" % (path or PAQUET_ENV),
                "declare AMEESH_PAQUET_REPO, the dedicated clone of the project "
                "(see EXPLOITATION, Pose automatique)")
    # the file alone: the unit does not inherit this shell's environment
    env = _env_file(str(target_path))
    repo = (env.get("AMEESH_PAQUET_REPO") or "").strip()
    if not repo:
        return ("AMEESH_PAQUET_REPO missing",
                "declare it in %s (see EXPLOITATION, Pose automatique)"
                % (path or PAQUET_ENV))
    if any(ch.isspace() for ch in repo):
        return ("AMEESH_PAQUET_REPO contains whitespace", repr(repo))
    if not repo.startswith("/"):
        return ("AMEESH_PAQUET_REPO is not an absolute path",
                "%r: systemd reads paquet-horaire.env literally" % repo)
    root = Path(repo)
    if not (root / ".git").exists():
        return ("AMEESH_PAQUET_REPO is not a git clone", repo)
    target = (env.get("AMEESH_PAQUET_TARGET") or "main").strip() or "main"
    run = git or (lambda *args: subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30))
    try:
        found = run("cat-file", "-e", "origin/%s:%s" % (target, PAQUET_SCRIPT))
    except (OSError, subprocess.SubprocessError):
        found = None
    if found is not None and found.returncode == 0:
        return "", repo
    if found is None and (root / PAQUET_SCRIPT).is_file():
        return "", repo
    return ("%s absent from the clone" % PAQUET_SCRIPT,
            "%s on origin/%s: #3845 not landed, or the clone is behind "
            "(git -C %s pull --ff-only)" % (repo, target, repo))


def release_reach(cfg, role: str):
    """#5748: ``(blocked, detail)`` of the release tick for ``role``, or None.

    None when neither ``release.role`` nor ``packet_watch.role`` names
    ``role``: a host-pinned (legacy) cutter is not this module's to rewrite or
    remove (#3364: disabling it stops the packet watch). Otherwise the
    configuration is validated as the tick does before it takes its lease
    (roles that disagree, a release block that cannot run); a gap is advisory,
    like the alerts route: a host setting, never a failed staging (§3).
    """
    release = getattr(cfg, "release", None) or {}
    watch = getattr(cfg, "packet_watch", None) or {}
    if not isinstance(release, dict) or not isinstance(watch, dict):
        return None
    release_role = str(release.get("role") or "").strip()
    watch_role = str(watch.get("role") or "").strip()
    if role not in (release_role, watch_role):
        return None
    if release_role and watch_role and release_role != watch_role:
        return ("release.role and packet_watch.role disagree",
                "%s vs %s: the tick refuses both; declare the same elected role"
                % (release_role, watch_role))
    from . import packet_watch, release_cutoff
    try:
        release_cutoff.projects(cfg)
        packet_watch.projects(cfg)
    except (release_cutoff.ReleaseError, packet_watch.WatchError) as exc:
        return ("release configuration refused",
                " ".join(str(exc).split())[:300])
    return ("", "ameesh release tick under %s (cutoffs and packet watch)" % role)


def notify_reach(cfg, *, responsible=None, env: dict | None = None) -> tuple[list[str], str]:
    """#3383: the humans the alerts timer must push to, or the gap.

    The holder pushes on its own routes, whichever candidate it is. The
    humans required are the role's responsible and ``notify.default_human``;
    each needs, through ``channels_for`` (an empty route excludes, #3007), a
    remote push channel (``ntfy``, ``slack``, ``nexlink``) whose secret
    resolves in the unit's environment; a ``nexlink`` channel whose crypto or
    secret is missing is covered by its configured fallback (#3536).
    ``desktop`` (the holder's graphical session) and ``app`` (nothing pushed)
    do not count. Any gap is named; a candidate that would hold the lease and
    push nothing is the silence #3383 reports.
    """
    from . import notify as notify_mod
    try:
        ncfg = notify_mod.parse_config(getattr(cfg, "notify", None))
    except notify_mod.NotifyConfigError as exc:
        return [], "invalid notify configuration: %s" % " ".join(str(exc).split())[:200]
    required = []
    for value in (responsible, ncfg.default_human):
        human = notify_mod.normalize_human(value)
        if human and human not in required:
            required.append(human)
    if not required:
        return [], "no human to reach: neither a responsible of the role nor notify.default_human"
    env = unit_env() if env is None else env
    gaps = []
    for human in required:
        channels = ncfg.channels_for(human)
        if not channels:
            gaps.append("%s has no route on this host" % human)
            continue
        problems = [notify_mod.remote_push_problem(channel, env, ncfg=ncfg)
                    for channel in channels]
        if all(problems):
            gaps.append("%s has no usable remote push (%s): %s"
                        % (human, ", ".join(notify_mod.remote_push_kinds()),
                           "; ".join(problems)))
    if gaps:
        return [], " ".join("; ".join(gaps).split())[:400]
    return required, ""


#: the exact description of the alerts unit, shared by `plan` and the
#: election's readiness check so a unit left from another card is detected
ALERTS_DESCRIPTION = "ameesh — alert delivery under the elected role lease (#3383)"

#: #4114: the role an installed alerts unit runs, read from its `ExecStart`
#: #11710: the resident form places `--loop S` between `--pass alerts` and `--`
_ALERTS_SERVICE_ROLE = re.compile(
    r"^ExecStart=.*\brole run (\S+) --pass alerts (?:--loop \S+ )?-- ",
    re.MULTILINE)


def alerts_service_role(content: str) -> str:
    """The role an installed ``ameesh-role-alerts.service`` runs, ``""`` if none.

    #4114: there is one alerts unit per host, rendered for the role that
    carries the pass there (``mesh-design`` by default). The election
    evaluates every elected role on the host, so the role being evaluated is
    not necessarily the one the unit was rendered for; the unit's own role is
    the only one whose template can be compared with it.
    """
    match = _ALERTS_SERVICE_ROLE.search(str(content or ""))
    return match.group(1) if match else ""


def alerts_timer_gap(*, role: str, directory: Path | None = None,
                     bin_path: str = DEFAULT_BIN, apply: bool = True) -> str:
    """#3575: why the alerts pass will not run on this host, ``""`` when it will.

    `election._notify_reach` publishes `notify_ok` per standing, and the
    delegate is chosen from those standbys: a route without a timer elects a
    host that never runs the pass, while another routed, equipped candidate
    waits. The check accepts no stale unit either: an `alerts` service
    rendered before `--pass alerts` (#3568) would stand by on every delegate.

    #4114: the unit is compared with the template of the role **it names**,
    not of `role` (the role being evaluated). The pass is global and the unit
    is unique per host: comparing with the evaluated role made every role but
    the installed one (auditeur, orchestrateur) read a false "out of date"
    and publish `notify_ok=false` with an `--install` advice that changed
    nothing.

    ``apply=False`` checks the files only (the install path and the tests);
    the published readiness uses the live ``systemctl --user`` state. Any
    local gap is returned as a sentence, never raised: the caller reports it
    in `notify_diagnostic` without making the role ineligible (#3402).
    """
    if not str(role or "").strip():
        return ("the role name is unknown: cannot check its ameesh-role-alerts"
                ".timer")
    directory = systemd_dir() if directory is None else Path(directory)
    spec = TimerSpec("alerts", "alerts", ALERTS_INTERVAL_S, ALERTS_DESCRIPTION)
    try:
        current = (directory / spec.service).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ("the alerts pass would not run here: %s is missing "
                "(ameesh role timers --install)" % spec.service)
    except OSError as exc:
        return "the alerts pass cannot be checked: %s" % exc
    carried = alerts_service_role(current)
    if not carried or current != render_service(spec, role=carried,
                                                bin_path=bin_path):
        return ("the alerts pass would not run here: %s is out of date "
                "(ameesh role timers --install)" % spec.service)
    try:
        current_timer = (directory / spec.timer).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ("the alerts pass would not run here: %s is missing "
                "(ameesh role timers --install)" % spec.timer)
    except OSError as exc:
        return "the alerts pass cannot be checked: %s" % exc
    if current_timer != render_timer(spec):
        return ("the alerts pass would not run here: %s is out of date "
                "(ameesh role timers --install)" % spec.timer)
    if not apply:
        return ""
    try:
        if _systemctl("is-enabled", "--quiet", spec.timer,
                      timeout=5.0).returncode != 0:
            return ("the alerts pass would not run here: %s is not enabled "
                    "(ameesh role timers --install)" % spec.timer)
        if _systemctl("is-active", "--quiet", spec.timer,
                      timeout=5.0).returncode != 0:
            return ("the alerts pass would not run here: %s is not active "
                    "(systemctl --user start %s)" % (spec.timer, spec.timer))
        reason = stalled(spec.timer)
        if reason:
            return "the alerts pass would not run here: %s" % reason
    except TimerError as exc:
        return "the alerts pass cannot be checked: %s" % exc
    return ""


def plan(*, host: str, role: str, row: dict, settings, watch_intervals,
         watch_error: str = "", expected_projects=None, notify_humans=None,
         notify_error: str = "", paquet=None, fingerprint_intervals=(),
         fingerprint_error: str = "", release=None, roles=None) -> dict:
    """The timers this host should run, without touching the filesystem.

    ``row`` is the role's ``agent_registry`` row: an elected role is a
    candidate only when the host is in ``candidats``; a pinned role only on
    its host. A non-candidate gets no units at all. ``expected_projects`` is
    the canon's ``{project: repo}`` mapping; a project missing from the local
    ``github.projects`` is reported, never silently ignored. ``notify_humans``
    and ``notify_error`` come from :func:`notify_reach`: without a remote push
    to every required human, the ``alerts`` pass is blocked (#3383).
    ``paquet`` is the ``(blocked, detail)`` of :func:`paquet_reach`; ``None``
    leaves the hourly packet tick out of the plan (#3854), as does a role whose
    card does not declare the design role (#7661).
    ``fingerprint_intervals`` are the cadences of the canon's ``fingerprints``
    cards (#3885): at least one declaration installs the pass; none installs
    nothing, and an unreadable declaration is reported blocked.
    ``release`` is the ``(blocked, detail)`` of :func:`release_reach`; ``None``
    leaves the release tick out of the plan (#5748).
    A card declaring the auditor role carries its weekly figures (#11707,
    which retired the hourly short pass of #5863) and the nightly
    reference-table publication (#10186).
    ``roles`` overrides the roles read on ``row`` (tests, callers holding the
    card); the default reads the projection ``canon sync`` wrote, never a name.
    """
    declared = candidates(row)
    candidate = is_candidate(row, host)
    declared_roles_ = declared_roles(row) if roles is None else list(roles)
    auditor = _has_role_in(declared_roles_, _auditor_roles())
    report = {
        "schema": "ameesh-role-timers/1",
        "host": host,
        "role": role,
        "releve": str(row.get("releve") or ""),
        "candidates": declared,
        "candidate": candidate,
        "observation": _has_role_in(declared_roles_, OBSERVATION_ROLES),
        "auditor": auditor,
        "timers": [],
        "missing_projects": [],
    }
    if not candidate:
        return report
    if auditor:
        report["timers"] = [
            # #11707 : plus de passage horaire ; le relevé du lundi seulement.
            TimerSpec(WEEKLY_PASS, WEEKLY_PASS, WEEKLY_INTERVAL_S,
                      WEEKLY_DESCRIPTION).as_json(),
            # #10186 : la table de référence (L157b) se publie chaque nuit sous
            # le même bail ; le maillage n'attend plus un tour d'auditeur.
            TimerSpec(ESTIMATES_PASS, ESTIMATES_PASS, ESTIMATES_INTERVAL_S,
                      ESTIMATES_DESCRIPTION).as_json(),
            # #10400 : la passe quotidienne A12 (U18/R7) publie la synthèse de
            # U1 et le regroupement des alertes sans lot sous le même bail ;
            # observation seule, une synthèse par fenêtre.
            TimerSpec(SWEEP_PASS, SWEEP_PASS, SWEEP_INTERVAL_S,
                      SWEEP_DESCRIPTION).as_json(),
        ]
        return report
    observation = report["observation"]
    local = {str(name).casefold() for name in
             (getattr(settings, "projects", None) or {})}
    report["missing_projects"] = [
        {"project": str(name), "repo": str(repo)}
        for name, repo in (expected_projects or {}).items()
        if str(name).casefold() not in local]

    reported = []
    watch = tuple(float(value) for value in (watch_intervals or ()))
    if watch:
        interval = _clamp_interval(min(watch), default=900)
        reported.append(TimerSpec(
            "github-watch", "github-watch", interval,
            "ameesh — GitHub watch under the elected role lease (EP5)"))
    else:
        reported.append(TimerSpec(
            "github-watch", "github-watch", 90,
            "ameesh — GitHub watch under the elected role lease (EP5)",
            blocked="no watched repository", detail=watch_error or "no github_watch declaration"))

    projects = getattr(settings, "projects", None) or {}
    if projects:
        configured = getattr(settings, "interval", None) or 900
        reported.append(TimerSpec(
            "issues", "issues", _clamp_interval(configured, default=900),
            "ameesh — GitHub issue projection under the elected role lease (EP5)"))
        reported.append(TimerSpec(
            "ci", "ci", _MIN_INTERVAL_S,
            "ameesh — CI watches under the elected role lease (EP5)"))
    else:
        detail = ("github.projects is missing from this host's configuration; "
                  "copy the github key of the observer (see EXPLOITATION, "
                  "Minuteries de rôle)")
        for name, description in (
                ("issues", "ameesh — GitHub issue projection under the elected role lease (EP5)"),
                ("ci", "ameesh — CI watches under the elected role lease (EP5)")):
            reported.append(TimerSpec(
                name, name, _MIN_INTERVAL_S, description,
                blocked="github.projects missing on this host", detail=detail))

    description = ALERTS_DESCRIPTION
    if fingerprint_error:
        reported.append(TimerSpec(
            "fingerprints", "fingerprints", _MIN_INTERVAL_S,
            "ameesh — failure fingerprints under the elected role lease (#3885)",
            blocked=fingerprint_error))
    elif fingerprint_intervals:
        reported.append(TimerSpec(
            "fingerprints", "fingerprints",
            _clamp_interval(min(float(v) for v in fingerprint_intervals), default=60),
            "ameesh — failure fingerprints under the elected role lease (#3885)"))
    if notify_error or not notify_humans:
        reported.append(TimerSpec(
            "alerts", "alerts", ALERTS_INTERVAL_S, description,
            blocked=notify_error or "no human to reach on this host",
            detail=("the lease holder pushes on its own routes: declare the notify "
                    "key (the owner's ntfy route, secrets in notify.env) as on the "
                    "other candidates (see EXPLOITATION, Alertes poussées)"),
            advisory=True))
    else:
        reported.append(TimerSpec(
            "alerts", "alerts", ALERTS_INTERVAL_S, description,
            detail="reaches %s" % ", ".join(notify_humans)))
    # #4172: backlog coherence, under the pilot's elected lease (like the
    # packet tick): it closes lots, which is a pilot-side hygiene gesture, not
    # an auditor's. It needs no GitHub key: without a clone it still finds
    # duplicates and contradictions, and says the git checks "non vérifié".
    # #7661: "pilot-side" is the design role declared on the card.
    if observation:
        reported.append(TimerSpec(
            "coherence", "coherence", COHERENCE_INTERVAL_S,
            "ameesh — backlog coherence pass under the elected role lease (#4172)"))
        # #7865: le balayage des dépenses précède la bascule UTC ; sans lui le
        # jour suivant peut être facturé au-delà du plafond projeté.
        reported.append(TimerSpec(
            SPEND_PASS, SPEND_PASS, SPEND_INTERVAL_S, SPEND_DESCRIPTION))
    # #6777: the daily impact-map dispatch, under the same elected lease as the
    # packet tick. `github.projects` names the repositories; the workflow guard
    # (scripts/carte-fenetre.py) remains the only judge of a measurement.
    if observation and projects:
        reported.append(TimerSpec(
            CARTE_PASS, CARTE_PASS, CARTE_INTERVAL_S, CARTE_DESCRIPTION))
        reported.append(TimerSpec(
            NOCTURNE_PASS, NOCTURNE_PASS, NOCTURNE_INTERVAL_S, NOCTURNE_DESCRIPTION))
        reported.append(TimerSpec(
            NOCTURNE_WATCH_PASS, NOCTURNE_WATCH_PASS, NOCTURNE_INTERVAL_S,
            NOCTURNE_WATCH_DESCRIPTION))
    if paquet is not None and observation:
        blocked, detail = paquet
        # #3854: a missing clone is a host setting, not a negative result (§3)
        reported.append(TimerSpec(
            PAQUET_PASS, PAQUET_PASS, PAQUET_INTERVAL_S, PAQUET_DESCRIPTION,
            blocked=blocked, detail=detail, advisory=bool(blocked)))
    if release is not None:
        blocked, detail = release
        reported.append(TimerSpec(
            RELEASE_PASS, RELEASE_PASS, RELEASE_INTERVAL_S, RELEASE_DESCRIPTION,
            blocked=blocked, detail=detail, advisory=bool(blocked)))
    report["timers"] = [item.as_json() for item in reported]
    return report


def _check_bin(bin_path: str) -> str:
    value = (bin_path or "").strip()
    if not value:
        raise TimerError("an ameesh binary path is required")
    if any(ch.isspace() for ch in value) or "\n" in value:
        raise TimerError("the ameesh binary path must not contain whitespace: %r" % value)
    return value


def resident(spec: TimerSpec) -> bool:
    """#11710: is this pass a short observation pass served by a resident loop?

    Short observation passes (`github-watch`, `issues`, `ci`, `alerts`,
    `fingerprints`) run in a resident `notify --interval … --only …` loop
    under `role run --loop`, re-reading the role entitlement before each
    pass; the long cadences (coherence, daily/weekly) keep their oneshot
    timer. This removes the repeated per-pass process launches on the
    governance host without changing the lease gate.
    """
    return spec.interval_s <= MAX_OBSERVATION_INTERVAL_S


def render_service(spec: TimerSpec, *, role: str, bin_path: str = DEFAULT_BIN) -> str:
    """The service that runs one pass under ``role run``.

    #3568: the `alerts` pass declares itself (`--pass alerts`) so the wrapper
    can hand it to a candidate that proves a remote route when the lease
    holder cannot push; the other passes stay bound to the holder alone.
    #11710: a short observation pass is a resident loop (`Type=simple`) with
    the lease re-read before each pass; a long-cadence pass stays oneshot.
    """
    if spec.name == PAQUET_PASS:
        return render_paquet_service(role=role, bin_path=bin_path)
    if spec.name == RELEASE_PASS:
        return render_release_service(bin_path=bin_path)
    if spec.name == AUDITOR_PASS:
        return render_auditor_service(role=role, bin_path=bin_path)
    if spec.name == WEEKLY_PASS:
        return render_weekly_service(role=role, bin_path=bin_path)
    if spec.name == ESTIMATES_PASS:
        return render_estimates_service(role=role, bin_path=bin_path)
    if spec.name == SWEEP_PASS:
        return render_sweep_service(role=role, bin_path=bin_path)
    if spec.name == CARTE_PASS:
        return render_carte_service(role=role, bin_path=bin_path)
    if spec.name == NOCTURNE_PASS:
        return render_dispatch_service(
            role=role, bin_path=bin_path, description=NOCTURNE_DESCRIPTION,
            command="psql-nocturne dispatch", comment="#7483: UTC guard in workflow and each psql part.")
    if spec.name == NOCTURNE_WATCH_PASS:
        return render_dispatch_service(
            role=role, bin_path=bin_path, description=NOCTURNE_WATCH_DESCRIPTION,
            command="psql-nocturne watch",
            comment="#11381: exits 1 if a night cannot be read or its lot not written.")
    if spec.name == SPEND_PASS:
        return render_dispatch_service(
            role=role, bin_path=bin_path, description=SPEND_DESCRIPTION,
            command="action spend sweep",
            comment="#7865: exits 1 if a stop fails, after escalating it to the grant approver.")
    delegated = " --pass alerts" if spec.name == "alerts" else ""
    # #4172: the coherence pass may walk many lots of several projects; the
    # other passes are single ticks and keep the tighter bound.
    timeout = "30min" if spec.name == "coherence" else "10min"
    if resident(spec):
        return "\n".join((
            "# generated by `ameesh role timers` — do not edit; rerun the command",
            "[Unit]",
            "Description=%s" % spec.description,
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "EnvironmentFile=%h/.config/ameesh/env",
            "EnvironmentFile=-%h/.config/ameesh/notify.env",
            "ExecStart=%s role run %s%s --loop 15 -- %s notify --interval %d "
            "--only %s --role-lease %s"
            % (_check_bin(bin_path), role, delegated, _check_bin(bin_path),
               spec.interval_s, spec.only, role),
            "Restart=on-failure",
            "RestartSec=10",
            "NoNewPrivileges=yes",
            "",
        ))
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "[Unit]",
        "Description=%s" % spec.description,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=%h/.config/ameesh/env",
        # the same optional secrets as ameesh-notify (GH_TOKEN=… when gh has
        # no session, webhook tokens): a timer is not a login shell
        "EnvironmentFile=-%h/.config/ameesh/notify.env",
        "ExecStart=%s role run %s%s -- %s notify --once --only %s"
        % (_check_bin(bin_path), role, delegated, _check_bin(bin_path), spec.only),
        "TimeoutStartSec=%s" % timeout,
        "NoNewPrivileges=yes",
        "",
    ))


def render_paquet_service(*, role: str, bin_path: str = DEFAULT_BIN) -> str:
    """#3854: the unit of ``deploy/systemd/ameesh-paquet-horaire.service``.

    The tick reads everything in the database and the forge; it runs the
    script of the target (lesson #3767), so the clone is advanced first and a
    clone that does not advance has no tick. The interpreter is the one of
    the venv that carries ``bin_path``; since #4473 its ``ameesh`` library is
    also the clone's (``PYTHONPATH=<clone>/src``), never the installed one: a
    host rolled back to an older version must not make the target's script
    import an older library.

    #6128: the advance is a ``fetch`` then a ``merge --ff-only`` on the named
    remote ref, never a ``pull``. ``pull`` merges ``FETCH_HEAD`` after its own
    fetch, and a pilot composition fetching in the same clone at that instant
    can leave two heads there (``fatal: Cannot fast-forward to multiple
    branches``), which loses the tick.
    """
    binary = _check_bin(bin_path)
    python = binary.rsplit("/", 1)[0] + "/python" if "/" in binary else "python3"
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "# #3845: composition, ci-full and removal of a red unit, without an agent;",
        "# only the holder of the %s lease ticks (`role run`)." % role,
        "[Unit]",
        "Description=%s" % PAQUET_DESCRIPTION,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "CacheDirectory=ameesh/paquet-auto",
        "CacheDirectoryMode=0700",
        "Environment=TMPDIR=%C/ameesh/paquet-auto",
        "Environment=PATH=%h/.local/bin:/opt/node/bin:/usr/local/bin:/usr/bin:/bin",
        "Environment=AMEESH_PAQUET_TARGET=main",
        # #7661: the pilot named to the packet script is the resolved holder of
        # the design role, never a fixed persona name.
        "Environment=AMEESH_PAQUET_PILOT=%s" % role,
        "EnvironmentFile=%h/.config/ameesh/env",
        "EnvironmentFile=-%h/.config/ameesh/release.env",
        "EnvironmentFile=%s" % PAQUET_ENV.replace("~", "%h", 1),
        # #6128: two steps, and the merge names the remote ref. `git pull`
        # reads FETCH_HEAD after its own fetch; a concurrent fetch in the same
        # clone makes it two heads ("Cannot fast-forward to multiple
        # branches"), so the pre-step would lose the tick.
        "ExecStartPre=/usr/bin/git -C ${AMEESH_PAQUET_REPO} fetch --tags --force --quiet "
        "origin ${AMEESH_PAQUET_TARGET}",
        "ExecStartPre=/usr/bin/git -C ${AMEESH_PAQUET_REPO} merge --ff-only --quiet "
        "origin/${AMEESH_PAQUET_TARGET}",
        "# #4473: the script AND its `ameesh` library come from the clone; the",
        "# installed venv only supplies the interpreter (and the `role run` gate).",
        "ExecStart=%s role run %s -- /usr/bin/env PYTHONPATH=${AMEESH_PAQUET_REPO}/src "
        "%s ${AMEESH_PAQUET_REPO}/%s tick "
        "--repo ${AMEESH_PAQUET_REPO} --target ${AMEESH_PAQUET_TARGET} "
        "--pilot ${AMEESH_PAQUET_PILOT}" % (binary, role, python, PAQUET_SCRIPT),
        # #5696: exit 3 = stale code, an expected refusal, neither "failed" nor alert
        # #6272: exit 5 = packet red by its content (contract, unit test, freeze
        # check, client types), already mailed to the pilot, not a composer
        # failure and no §16 fingerprint lot.
        "SuccessExitStatus=3 5",
        # a composition (local tests included) is bounded to three hours by the script
        "TimeoutStartSec=4h",
        "NoNewPrivileges=yes",
        "",
    ))


def render_release_service(*, bin_path: str = DEFAULT_BIN) -> str:
    """#5748: the unit of ``deploy/systemd/ameesh-release.service``.

    The command fences itself: with ``release.role`` (or ``packet_watch.role``)
    declared, ``ameesh release tick`` runs under ``role run --pass release``
    and a standby candidate exits 0 without a host operation (#5015).

    #11052: the release pass runs ci_parts, prevalidation and train checks
    that write large temporary trees. They belong in the unit's own on-disk
    cache directory, cleaned around each pass, never in the shared /tmp.
    """
    binary = _check_bin(bin_path)
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "# #5748: on every candidate of the elected role; the tick fences itself",
        "# (`role run --pass release`), a standby candidate exits 0.",
        "[Unit]",
        "Description=%s" % RELEASE_DESCRIPTION,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "CacheDirectory=ameesh/release",
        "CacheDirectoryMode=0700",
        "Environment=TMPDIR=%C/ameesh/release",
        "Environment=PATH=%h/.local/bin:/opt/node/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=%h/.config/ameesh/env",
        "EnvironmentFile=-%h/.config/ameesh/release.env",
        "UnsetEnvironment=PYTHONPATH",
        "ExecStartPre=-/usr/bin/find %C/ameesh/release -mindepth 1 -delete",
        "ExecStart=%s release tick" % binary,
        "ExecStopPost=-/usr/bin/find %C/ameesh/release -mindepth 1 -delete",
        # #5450: room for the staging fallback and its rollback, below 12 h
        "TimeoutStartSec=11h30min",
        "TimeoutStopSec=5min",
        "NoNewPrivileges=yes",
        "",
    ))


def render_auditor_service(*, role: str, bin_path: str = DEFAULT_BIN) -> str:
    """#5863/#6643: the tick that decides whether the short pass is woken.

    The tick runs under the role's lease, reads the mesh state and mails the
    role only when something moved.  It is the ``ameesh`` of the venv that
    carries ``bin_path``; the message goes to the role's agent, as the hand
    copy did.
    """
    binary = _check_bin(bin_path)
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "# #5863/#6643: on every candidate of the %s role; only the lease holder"
        " ticks, and it mails only on a played pass." % role,
        "[Unit]",
        "Description=%s" % AUDITOR_DESCRIPTION,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=%h/.config/ameesh/env",
        "ExecStart=%s role run %s -- %s auditor tick" % (binary, role, binary),
        # the tick reads the debit and the decisions; keep room for a slow base
        "TimeoutStartSec=10min",
        "NoNewPrivileges=yes",
        "",
    ))


def render_weekly_service(*, role: str, bin_path: str = DEFAULT_BIN) -> str:
    """#11707: the auditor's three Monday figures to the owner (canon §4).

    Under the role's live lease; the mail carries a per-week idempotency key,
    so a takeover or a catch-up (``Persistent=true``) never sends twice. The
    pass mails the owner ``info`` only: it wakes no agent and opens no lot.
    """
    binary = _check_bin(bin_path)
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "# #11707: on every candidate of the %s role; only the live lease holder"
        " sends the weekly figures, once per ISO week." % role,
        "[Unit]",
        "Description=%s" % WEEKLY_DESCRIPTION,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=%h/.config/ameesh/env",
        "ExecStart=%s role run %s -- %s auditor hebdo" % (binary, role, binary),
        "TimeoutStartSec=10min",
        "NoNewPrivileges=yes",
        "",
    ))


def render_estimates_service(*, role: str, bin_path: str = DEFAULT_BIN) -> str:
    """#10186: the nightly publication of the reference table (L157b).

    The pass stays the auditor's: ``role run`` authenticates it with the
    role's live lease (``AMEESH_ROLE`` + ``AMEESH_LEASE_EPOCH``), and the
    publisher gate accepts only a declared auditor role, never a system
    actor. A mesh whose lots run outside ameesh therefore declares its
    auditor on an Agent card and gets the table published at cadence.
    """
    binary = _check_bin(bin_path)
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "# #10186: on every candidate of the %s role; only the live lease holder"
        " publishes, once a night (L157b)." % role,
        "[Unit]",
        "Description=%s" % ESTIMATES_DESCRIPTION,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=%h/.config/ameesh/env",
        "ExecStart=%s role run %s -- %s work estimates --publish"
        % (binary, role, binary),
        # the pass reads up to 1000 delivered lots and replays the month's
        # engine cases; keep room for a slow base without holding the lease
        # fence longer than the pass itself.
        "TimeoutStartSec=30min",
        "NoNewPrivileges=yes",
        "",
    ))


def render_sweep_service(*, role: str, bin_path: str = DEFAULT_BIN) -> str:
    """#10400: the daily A12 synthesis under the auditor's live lease.

    The pass is the auditor's (U18/R7): ``role run`` authenticates it with
    ``AMEESH_ROLE`` + ``AMEESH_LEASE_EPOCH``, and the sweep's write is fenced
    by ``pilot_gesture`` at the synthesis transaction. It reads U1 and the
    no-lot alerts, writes at most one synthesis per window, and opens no lot.
    """
    binary = _check_bin(bin_path)
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "# #10400: on every candidate of the %s role; only the live lease holder"
        " writes the daily A12 synthesis (observation only)." % role,
        "[Unit]",
        "Description=%s" % SWEEP_DESCRIPTION,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=%h/.config/ameesh/env",
        "ExecStart=%s role run %s -- %s repair-sweep"
        % (binary, role, binary),
        # U1 plus the bounded alert pages: a slow base must not hold the lease
        # fence longer than the pass itself.
        "TimeoutStartSec=15min",
        "NoNewPrivileges=yes",
        "",
    ))


def render_carte_service(*, role: str, bin_path: str = DEFAULT_BIN) -> str:
    """#6777: the unit of ``deploy/systemd/ameesh-carte.service``.

    The dispatch leaves at 01:00Z, inside the measurement window, from the
    holder of the role's lease only. It is a ``workflow_dispatch`` of
    ``carte.yml`` (``planifie=true``) for the repositories of
    ``github.projects``; the workflow guard decides whether to measure
    (freshness, packet, window), so this unit never duplicates that decision.
    """
    binary = _check_bin(bin_path)
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "# #6777: on every candidate of the %s role; only the lease holder" % role,
        "# dispatches carte.yml. The measurement decision stays in the workflow",
        "# guard (`scripts/carte-fenetre.py`).",
        "[Unit]",
        "Description=%s" % CARTE_DESCRIPTION,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=%h/.config/ameesh/env",
        # `GH_TOKEN` lives in notify.env on the headless candidates; a timer is
        # not a login shell and `gh` may have no local session there.
        "EnvironmentFile=-%h/.config/ameesh/notify.env",
        "ExecStart=%s role run %s -- %s carte dispatch" % (binary, role, binary),
        "TimeoutStartSec=5min",
        "NoNewPrivileges=yes",
        "",
    ))


def render_dispatch_service(*, role: str, bin_path: str, description: str,
                            command: str, comment: str) -> str:
    """A daily elected command (workflow dispatch or spend sweep) on the lease only."""
    binary = _check_bin(bin_path)
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "# On every candidate of the %s role; only the lease holder dispatches." % role,
        "# " + comment,
        "[Unit]",
        "Description=%s" % description,
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=%h/.config/ameesh/env",
        # `GH_TOKEN` lives in notify.env on the headless candidates; a timer is
        # not a login shell and `gh` may have no local session there.
        "EnvironmentFile=-%h/.config/ameesh/notify.env",
        "ExecStart=%s role run %s -- %s %s" % (binary, role, binary, command),
        "TimeoutStartSec=5min",
        "NoNewPrivileges=yes",
        "",
    ))


def render_timer(spec: TimerSpec) -> str:
    """The timer that wakes ``render_service``; bounded for the takeover."""
    if spec.name in (CARTE_PASS, NOCTURNE_PASS, NOCTURNE_WATCH_PASS, SPEND_PASS, SWEEP_PASS):
        description, calendar = {
            CARTE_PASS: ("ameesh impact-map dispatch in its window (#6777)",
                         CARTE_CALENDAR),
            NOCTURNE_PASS: (NOCTURNE_DESCRIPTION, NOCTURNE_CALENDAR),
            NOCTURNE_WATCH_PASS: (NOCTURNE_WATCH_DESCRIPTION, NOCTURNE_WATCH_CALENDAR),
            SPEND_PASS: (SPEND_DESCRIPTION, SPEND_CALENDAR),
            SWEEP_PASS: (SWEEP_DESCRIPTION, SWEEP_CALENDAR),
        }[spec.name]
        return "\n".join((
            "# generated by `ameesh role timers` — do not edit; rerun the command",
            "[Unit]",
            "Description=" + description,
            "",
            "[Timer]",
            "OnCalendar=%s" % calendar,
            "AccuracySec=1min",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ))
    if spec.name == AUDITOR_PASS:
        # #5863: the wall clock, so a takeover keeps the same minute
        return "\n".join((
            "# generated by `ameesh role timers` — do not edit; rerun the command",
            "[Unit]",
            "Description=ameesh auditor short pass, hourly (#5863)",
            "",
            "[Timer]",
            "OnCalendar=%s" % AUDITOR_CALENDAR,
            "AccuracySec=1min",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ))
    if spec.name == WEEKLY_PASS:
        # #11707: the Monday wall clock, so a takeover keeps the same slot;
        # Persistent=true catches up a host that was off (the mail is keyed
        # by ISO week: a catch-up after a send writes nothing).
        return "\n".join((
            "# generated by `ameesh role timers` — do not edit; rerun the command",
            "[Unit]",
            "Description=ameesh auditor weekly figures, Mondays (#11707)",
            "",
            "[Timer]",
            "OnCalendar=%s" % WEEKLY_CALENDAR,
            "AccuracySec=1min",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ))
    if spec.name == ESTIMATES_PASS:
        # #10186: the nightly wall clock, so a takeover keeps the same slot;
        # Persistent=true catches up a host that was off, once (the pass is
        # content-addressed: an unchanged table writes nothing).
        return "\n".join((
            "# generated by `ameesh role timers` — do not edit; rerun the command",
            "[Unit]",
            "Description=ameesh reference-table publication, nightly (#10186)",
            "",
            "[Timer]",
            "OnCalendar=%s" % ESTIMATES_CALENDAR,
            "AccuracySec=1min",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ))
    if spec.name == RELEASE_PASS:
        # #2448: the cadence of deploy/systemd/ameesh-release.timer
        return "\n".join((
            "# generated by `ameesh role timers` — do not edit; rerun the command",
            "[Unit]",
            "Description=ameesh release tick (compiled canon cutoffs, #2448)",
            "",
            "[Timer]",
            "OnActiveSec=1min",
            "OnUnitActiveSec=%ds" % RELEASE_INTERVAL_S,
            "AccuracySec=1s",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ))
    if spec.name == PAQUET_PASS:
        # #3845: on the wall clock, so every candidate ticks at the same minutes
        return "\n".join((
            "# generated by `ameesh role timers` — do not edit; rerun the command",
            "[Unit]",
            "Description=ameesh paquet horaire, tic (#3845)",
            "",
            "[Timer]",
            "OnCalendar=*:0/10",
            "AccuracySec=30s",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ))
    delay = min(20, max(1, spec.interval_s // 10))
    # #5853: OnActiveSec, never OnBootSec. A restart of user@ re-activates the
    # timer long after boot: OnBootSec is already elapsed and the service has
    # no activation under the new manager for OnUnitActiveSec to count from,
    # so the timer stays "elapsed" for good (Persistent= only covers OnCalendar).
    return "\n".join((
        "# generated by `ameesh role timers` — do not edit; rerun the command",
        "[Unit]",
        "Description=ameesh — %s, every %d s (EP5)" % (spec.name, spec.interval_s),
        "",
        "[Timer]",
        "OnActiveSec=2min",
        "OnUnitActiveSec=%ds" % spec.interval_s,
        "RandomizedDelaySec=%ds" % delay,
        "Persistent=true",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ))


def dropin_skips(report: dict) -> tuple[str, ...]:
    """The passes the full service leaves to this host's role timers.

    The three observation passes always (#3327: a blocked one reads nothing
    in the service either, the check names it); ``alerts`` only when its timer
    is installed here — otherwise the service keeps delivering (#3383).
    """
    installed = {item["name"] for item in report.get("timers") or ()
                 if not item.get("blocked")}
    return _OBSERVATION_PASSES + (("alerts",) if "alerts" in installed else ())


def render_notify_dropin(bin_path: str = DEFAULT_BIN,
                         skip: tuple = _OBSERVATION_PASSES) -> str:
    """Exclude the role-timer passes from the full notifier.

    The role timers carry ``issues``, ``github-watch``, ``ci`` and, where a
    route exists, ``alerts``; the full service keeps every other pass,
    including the ``take`` work that nothing else runs (auto-take, budget
    handoff, WIP sweep). An exclusion is safer than an allow-list: a new pass
    is kept by default.
    """
    return "\n".join((
        "# generated by `ameesh role timers` — %s carried by the role timers;"
        % ", ".join(skip),
        "# the full service keeps every other pass (take, budget handoff, WIP sweep)",
        "[Service]",
        "ExecStart=",
        "ExecStart=%s notify --interval 30 --skip %s"
        % (_check_bin(bin_path), ",".join(skip)),
        "",
    ))


def systemd_dir(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    env = os.environ.get(SYSTEMD_DIR_ENV)
    if env:
        return Path(env).expanduser()
    return Path(os.path.expanduser("~")) / ".config" / "systemd" / "user"


def _write(path: Path, content: str) -> bool:
    """Atomically write ``content``; return True when the bytes changed."""
    try:
        if path.read_text(encoding="utf-8") == content:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    candidate = path.with_name("." + path.name + ".tmp")
    candidate.write_text(content, encoding="utf-8")
    os.chmod(candidate, 0o644)
    os.replace(candidate, path)
    return True


def _systemctl(*args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True,
                              text=True, timeout=timeout)
    except FileNotFoundError:
        raise TimerError("systemctl is not available; use --no-apply to write "
                         "the units only") from None


def stalled(timer: str) -> str:
    """#5853: why an active ``timer`` will never fire again, or empty.

    ``is-active`` is true for an elapsed timer: one left with no next
    elapse (``SubState=elapsed``, or waiting with neither a realtime nor a
    monotonic deadline) is as silent as a stopped one. Restarting it gives
    ``OnActiveSec=`` a fresh base. Unreadable properties are not a finding.
    """
    result = _systemctl("show", "-p", "SubState", "-p", "NextElapseUSecRealtime",
                        "-p", "NextElapseUSecMonotonic", timer, timeout=5.0)
    if result.returncode != 0:
        return ""
    props = dict(line.partition("=")[::2]
                 for line in (result.stdout or "").splitlines() if "=" in line)
    state = props.get("SubState", "").strip()
    no_next = (props.get("NextElapseUSecRealtime", "").strip() in ("", "0", "n/a")
               and props.get("NextElapseUSecMonotonic", "").strip()
               in ("", "0", "infinity"))
    if state == "elapsed" or (state == "waiting" and no_next):
        return ("%s is active but has no next elapse (%s); rearm it: "
                "systemctl --user restart %s" % (timer, state, timer))
    return ""


def _apply(action: str, timers: list[str]) -> None:
    result = _systemctl("daemon-reload")
    if result.returncode != 0:
        raise TimerError("systemctl --user daemon-reload failed: %s"
                         % (result.stderr or result.stdout).strip()[:300])
    if action == "install":
        for timer in timers:
            result = _systemctl("enable", "--now", timer)
            if result.returncode != 0:
                raise TimerError("systemctl --user enable --now %s failed: %s"
                                 % (timer, (result.stderr or result.stdout).strip()[:300]))
            # #5853: `enable --now` leaves an elapsed timer elapsed
            if stalled(timer):
                result = _systemctl("restart", timer)
                if result.returncode != 0:
                    raise TimerError("systemctl --user restart %s failed: %s"
                                     % (timer, (result.stderr or result.stdout).strip()[:300]))


def _notify_unit(path: Path) -> bool:
    return (path / "ameesh-notify.service").is_file()


def _owns_dropin(report: dict) -> bool:
    """#5863: the notifier drop-in belongs to the observation role only.
    #7661: the verdict is the declared role on the card (`auditor` in the
    report), never the role token or a persona name."""
    return not report.get("auditor")


def install(report: dict, *, directory: Path, bin_path: str = DEFAULT_BIN,
            apply: bool = True, out=None, db=None) -> dict:
    """Write the units of a candidate host and enable the timers.

    A blocked pass is reported and left without units; existing units of a
    blocked pass are removed so a timer cannot stay green while reading
    nothing. Returns the same report with ``installed``/``blocked`` lists.

    #7933: with ``db``, also reconciles the elected-role watch units of this
    candidate (``watch.reconcile_host``). A host that joins the candidates
    therefore gets the watch timer from its ordinary deployment gesture, with
    no second ``watch enable``; the watch row still comes from `enable` once.
    The reconciliation is best effort: a database that cannot serve the watch
    rows (N-1 schema during an upgrade, missing grant) never fails the
    deployment gesture; the failure is named in ``watch_error`` and
    ``check`` stays strict, since it could not prove the watch.
    """
    out = out or (lambda _line: None)
    if not report.get("candidate"):
        return dict(report, installed=[], removed=[], applied=False)
    directory.mkdir(parents=True, exist_ok=True)
    installed, removed = [], []
    timers = []
    for item in report.get("timers") or []:
        spec = TimerSpec(item["name"], item["only"], int(item["interval_s"]),
                         item["description"], item.get("blocked") or "",
                         item.get("detail") or "")
        service = directory / spec.service
        timer = directory / spec.timer
        if spec.blocked:
            if spec.name == RELEASE_PASS:
                # #3364: never cut the release timer, it carries the packet
                # watch; a refused configuration is reported, the unit kept
                continue
            if apply:
                _systemctl("disable", "--now", spec.timer)
            for path in (service, timer):
                if path.exists():
                    path.unlink()
                    removed.append(path.name)
            continue
        if _write(service, render_service(spec, role=report["role"], bin_path=bin_path)):
            installed.append(spec.service)
            out("wrote %s" % spec.service)
        if _write(timer, render_timer(spec)):
            installed.append(spec.timer)
            out("wrote %s" % spec.timer)
        timers.append(spec.timer)

    if report.get("auditor"):
        # #11707 : les unités du passage horaire retiré sont arrêtées et
        # retirées ; sans ce geste, l'hôte déjà posé le garderait.
        removed.extend(_remove_retired(directory, apply=apply))

    # the notifier drop-in belongs to the role timers only: a watch timer does
    # not carry the github-watch/issues/ci passes and must not silence them.
    role_timers = list(timers)
    watch_error = ""
    if db is not None:
        # #7933 : la pose des minuteries de rôle est le geste de déploiement
        # de chaque candidat ; elle réconcilie aussi les veilles des rôles
        # élus, sinon un hôte qui rejoint les candidats resterait sans
        # émetteur jusqu'à un `ameesh watch enable` manuel.
        from . import watch as watch_mod
        try:
            watched = watch_mod.reconcile_host(report["host"], db,
                                               directory=str(directory),
                                               bin_path=bin_path)
        except Exception as exc:  # noqa: BLE001 - see the comment below
            # #5947: la réconciliation est un complément de la pose. Une base
            # qui ne sert pas les lignes de veille (schéma N-1 pendant une
            # montée, droit manquant) ne doit pas faire échouer le déploiement
            # de l'hôte : la ligne nomme l'échec, et `--check` reste rouge
            # puisqu'il ne peut alors pas prouver la veille.
            watch_error = ("%s: %s" % (type(exc).__name__, exc)).strip()[:300]
            watched = {"installed": [], "timers": []}
            out("warning: elected-role watch units not reconciled: %s" % watch_error)
        for name in watched["installed"]:
            installed.append(name)
            out("wrote %s" % name)
        timers.extend(watched["timers"])

    dropin = directory / "ameesh-notify.service.d" / "10-role-timers.conf"
    if not _owns_dropin(report):
        pass
    elif role_timers and _notify_unit(directory):
        if _write(dropin, render_notify_dropin(bin_path, dropin_skips(report))):
            installed.append(str(dropin.relative_to(directory)))
    elif dropin.exists():
        # no role timer runs here (or the full service disappeared): limiting
        # the notifier to alerts would silence GitHub and CI altogether
        dropin.unlink()
        removed.append(str(dropin.relative_to(directory)))

    applied = False
    if apply and timers:
        _apply("install", timers)
        applied = True
        # #11710 : les services résidents démarrent tout de suite ; la minuterie
        # les relance si besoin (un `start` sur un service déjà actif est sans
        # effet, il ne crée pas de seconde instance).
        for item in report.get("timers") or []:
            if item.get("blocked"):
                continue
            spec = TimerSpec(item["name"], item["only"], int(item["interval_s"]),
                             item["description"], item.get("blocked") or "",
                             item.get("detail") or "")
            if resident(spec):
                _systemctl("start", spec.service)
        if _owns_dropin(report) and _notify_unit(directory):
            active = _systemctl("is-active", "--quiet", "ameesh-notify.service")
            if active.returncode == 0:
                _systemctl("try-restart", "ameesh-notify.service")
    result = dict(report, installed=installed, removed=removed, applied=applied)
    if watch_error:
        result["watch_error"] = watch_error
    return result


def _retired_files(directory: Path) -> list:
    return [directory / (unit + suffix) for unit in RETIRED_UNITS
            for suffix in (".timer", ".service") if (directory / (unit + suffix)).exists()]


#: `systemctl is-active` states of a unit that still runs or may fire again
_RUNNING_STATES = ("active", "activating", "reloading")


def _retired_running(timer: str) -> bool:
    """#11707: is the retired ``timer`` still active in systemd, with or
    without its unit file (a unit loaded before its file was removed keeps
    firing until it is stopped)?"""
    result = _systemctl("is-active", timer, timeout=5.0)
    return (result.stdout or "").strip() in _RUNNING_STATES


def _remove_retired(directory: Path, *, apply: bool) -> list:
    """#11707: stop and remove the units of a retired pass; their names.

    With ``apply``, each retired timer is stopped and disabled, even when its
    files are already gone, and must no longer be active before any file is
    removed: a failed stop raises and keeps the files, so the next ``--check``
    and ``--install`` still see and retry it. A failed ``daemon-reload``
    raises too."""
    files = _retired_files(directory)
    if apply:
        for unit in RETIRED_UNITS:
            timer = unit + ".timer"
            if not files and not _retired_running(timer):
                continue
            stop = _systemctl("stop", timer)
            _systemctl("disable", timer)
            if _retired_running(timer):
                raise TimerError(
                    "%s: retired pass still active after stop (%s); its files "
                    "are kept, rerun `ameesh role timers --install`"
                    % (timer, ((stop.stderr or stop.stdout or "").strip()
                               or "exit %s" % stop.returncode)[:200]))
    for path in files:
        path.unlink()
    if apply and files:
        reload = _systemctl("daemon-reload")
        if reload.returncode != 0:
            raise TimerError("daemon-reload failed after removing the retired pass "
                             "(%s)" % ((reload.stderr or "").strip()[:200]
                                       or "exit %s" % reload.returncode))
    return [path.name for path in files]


def check(report: dict, *, directory: Path, apply: bool = True,
          bin_path: str = DEFAULT_BIN, db=None) -> list[str]:
    """Problems that would leave the observation silent on this host.

    Also detects a unit left over from another configuration (cadence, role or
    binary): a green timer that runs an old command is the same silence as a
    missing one, so the operator has to rerun ``--install``.

    #7933: with ``db``, also checks the elected-role watch units this
    candidate must carry (files, then their systemd state). A candidate with
    no watch unit would stand by while the lease holder has no emitter.
    """
    if not report.get("candidate"):
        return []
    problems = []
    for item in report.get("missing_projects") or []:
        problems.append("github.projects lacks %s (%s); rerun `ameesh role timers "
                        "--install` to add it" % (item["project"], item["repo"]))
    for item in report.get("timers") or []:
        spec = TimerSpec(item["name"], item["only"], int(item["interval_s"]),
                         item["description"], item.get("blocked") or "",
                         item.get("detail") or "")
        if spec.blocked:
            if not item.get("advisory"):
                problems.append("%s: %s — %s" % (spec.name, item["blocked"], item["detail"]))
            continue
        expected = {spec.service: render_service(spec, role=report["role"],
                                                 bin_path=bin_path),
                    spec.timer: render_timer(spec)}
        for name, content in expected.items():
            path = directory / name
            if not path.is_file():
                problems.append("%s: missing %s" % (spec.name, name))
            elif path.read_text(encoding="utf-8") != content:
                problems.append("%s: %s is out of date; rerun `ameesh role timers --install`"
                                % (spec.name, name))
        if apply and (directory / spec.timer).is_file():
            pause_hint = (
                "; to hold packets use `scripts/paquet-horaire.py pause --until <deadline> "
                "--reason <why>` "
                "(bounded pause, #4361; leave the timer active), never systemctl stop; "
                "to restore it: systemctl --user enable --now ameesh-paquet-horaire.timer"
                if spec.name == PAQUET_PASS else "")
            enabled = _systemctl("is-enabled", "--quiet", spec.timer)
            if enabled.returncode != 0:
                problems.append("%s: %s is not enabled%s" % (spec.name, spec.timer, pause_hint))
            active = _systemctl("is-active", "--quiet", spec.timer)
            if active.returncode != 0:
                problems.append("%s: %s is not active%s" % (spec.name, spec.timer, pause_hint))
            else:
                reason = stalled(spec.timer)
                if reason:
                    problems.append("%s: %s" % (spec.name, reason))
            if resident(spec):
                alive = _systemctl("is-active", "--quiet", spec.service)
                if alive.returncode != 0:
                    problems.append("%s: %s is not active (resident pass loop, #11710)"
                                    % (spec.name, spec.service))
    if db is not None:
        from . import watch as watch_mod
        try:
            watched = watch_mod.check_host(report["host"], db,
                                           directory=str(directory),
                                           bin_path=bin_path)
        except Exception as exc:  # noqa: BLE001 - a control that cannot read
            # #5947: les lignes de veille illisibles ne peuvent pas prouver la
            # pose : c'est un écart nommé, pas un plantage du contrôle entier.
            detail = ("%s: %s" % (type(exc).__name__, exc)).strip()[:300]
            watched = {"problems": ["watch of the elected roles: unreadable watch "
                                    "storage: %s" % detail],
                       "timers": []}
        problems.extend(watched["problems"])
        if apply:
            for agent, timer in watched["timers"]:
                if not (directory / timer).is_file():
                    continue  # already named as missing above
                enabled = _systemctl("is-enabled", "--quiet", timer)
                if enabled.returncode != 0:
                    problems.append("watch of %s: %s is not enabled" % (agent, timer))
                active = _systemctl("is-active", "--quiet", timer)
                if active.returncode != 0:
                    problems.append("watch of %s: %s is not active" % (agent, timer))
                else:
                    reason = stalled(timer)
                    if reason:
                        problems.append("watch of %s: %s" % (agent, reason))
    if report.get("auditor"):
        for path in _retired_files(directory):
            problems.append("%s: retired pass still installed (#11707); rerun "
                            "`ameesh role timers --role %s --install`"
                            % (path.name, report["role"]))
        if apply:
            # #11707 : une unité chargée sans fichier tire encore ; seul
            # systemd le dit.
            for unit in RETIRED_UNITS:
                if _retired_running(unit + ".timer"):
                    problems.append("%s.timer: retired pass still active in systemd "
                                    "(#11707); rerun `ameesh role timers --role %s "
                                    "--install`" % (unit, report["role"]))
    dropin = directory / "ameesh-notify.service.d" / "10-role-timers.conf"
    has_timer = any(not item.get("blocked") for item in report.get("timers") or ())
    if has_timer and _owns_dropin(report) and _notify_unit(directory):
        if not dropin.is_file():
            problems.append("ameesh-notify.service: missing the --skip drop-in; "
                            "GitHub would be read twice")
        elif dropin.read_text(encoding="utf-8") != render_notify_dropin(
                bin_path, dropin_skips(report)):
            problems.append("ameesh-notify.service: the --skip drop-in is out of "
                            "date; rerun `ameesh role timers --install`")
    return problems


def paquet_pause_note(db, report: dict, path: str | None = None, *,
                      now: float | None = None) -> str:
    """#4361: the active pause of the hourly packet tick, as a warning.

    The pause (``paquet-horaire.py pause``) keeps the timer active, so
    ``--check`` stays green; it is named here so a staging return check does
    not read a silent tick as healthy. Empty when there is no pause, no
    packet pass, or the log cannot be read (never a failure).
    """
    if not any(item.get("name") == PAQUET_PASS and not item.get("blocked")
               for item in report.get("timers") or ()):
        return ""
    from . import packet_pause
    env = _env_file(os.path.expanduser(path or PAQUET_ENV))
    target = (env.get("AMEESH_PAQUET_TARGET") or "main").strip() or "main"
    try:
        data = packet_pause.active(db, project="ameesh", target=target, now=now)
    except Exception:  # noqa: BLE001 - a log read never fails the check
        return ""
    if not data:
        return ""
    return "%s: %s (timer active, ticks skip)" % (PAQUET_PASS, packet_pause.describe(data))


def warnings(report: dict) -> list[str]:
    """Passes blocked for a missing secret: reported, never a failure (#3402).

    Without the owner's notify route, a candidate cannot push the alerts.
    Under canon §3, that missing credential is not a negative result. It
    must not fail ``--check``, nor therefore ``vm.sh agents controler``,
    which would roll a staging deploy back. The gap stays visible here, and
    through ``notify_undeliverable`` while a decision is pending.
    """
    if not report.get("candidate"):
        return []
    return ["%s: %s — %s" % (item["name"], item["blocked"], item["detail"])
            for item in report.get("timers") or []
            if item.get("blocked") and item.get("advisory")]


def remove(report: dict, *, directory: Path, apply: bool = True) -> dict:
    """Remove the role timers and their notifier drop-in."""
    if not report.get("candidate"):
        return dict(report, removed=[], applied=False)
    removed = []
    names = []
    for item in report.get("timers") or []:
        if item["name"] == RELEASE_PASS:
            # #3364: retiring the cutter is removing the `release` block,
            # never disabling the timer that carries the packet watch
            continue
        spec = TimerSpec(item["name"], item["only"], int(item["interval_s"]),
                         item["description"])
        names.append(spec.timer)
        if apply:
            _systemctl("disable", "--now", spec.timer)
        for path in (directory / spec.service, directory / spec.timer):
            if path.exists():
                path.unlink()
                removed.append(path.name)
    if report.get("auditor"):
        removed.extend(_remove_retired(directory, apply=apply))
    dropin_dir = directory / "ameesh-notify.service.d"
    dropin = dropin_dir / "10-role-timers.conf"
    if _owns_dropin(report) and dropin.exists():
        dropin.unlink()
        removed.append(str(dropin.relative_to(directory)))
        try:
            dropin_dir.rmdir()
        except OSError:
            pass
    applied = False
    if apply and names:
        _systemctl("daemon-reload")
        applied = True
        if _owns_dropin(report) and _notify_unit(directory):
            active = _systemctl("is-active", "--quiet", "ameesh-notify.service")
            if active.returncode == 0:
                _systemctl("try-restart", "ameesh-notify.service")
    return dict(report, removed=removed, applied=applied)


def _print_report(report: dict, out=sys.stdout) -> None:
    if not report.get("candidate"):
        print("%s: not a candidate of role %s on this host (%s)"
              % (report["host"], report["role"],
                 "elected: " + ", ".join(report.get("candidates") or ())
                 if report.get("releve") == "election" else "pinned role"),
              file=out)
        return
    for item in report.get("timers") or []:
        state = ("BLOCKED: %s — %s" % (item["blocked"], item["detail"])
                 if item.get("blocked") else "every %d s" % item["interval_s"])
        print("%-14s %s" % (item["name"], state), file=out)
    for item in report.get("missing_projects") or []:
        print("missing project: %s (%s)" % (item["project"], item["repo"]), file=out)
    if report.get("installed"):
        print("installed: %s" % ", ".join(report["installed"]), file=out)
    if report.get("removed"):
        print("removed: %s" % ", ".join(report["removed"]), file=out)


def _run_action(args, report: dict, *, db) -> int:
    """Check, install, remove or print ``report`` as the arguments ask."""
    directory = systemd_dir(args.systemd_dir)
    if args.check:
        problems = check(report, directory=directory, apply=not args.no_apply,
                         bin_path=args.bin, db=db)
        notes = warnings(report)
        paused = paquet_pause_note(db, report) if report.get("observation") else ""
        if paused:
            notes.append(paused)
        if args.json:
            print(json.dumps(dict(report, problems=problems, warnings=notes),
                             ensure_ascii=False, sort_keys=True))
        elif problems:
            for problem in problems + ["warning: %s" % note for note in notes]:
                print("role timers: %s" % problem, file=sys.stderr)
        else:
            for note in notes:
                print("role timers: warning: %s" % note, file=sys.stderr)
            print("%s: role timers OK (%d pass(es))"
                  % (report["host"], len(report.get("timers") or ())))
        return 1 if problems else 0
    if args.remove:
        result = remove(report, directory=directory, apply=not args.no_apply)
    elif args.install:
        result = install(report, directory=directory, bin_path=args.bin,
                         apply=not args.no_apply, db=db,
                         out=(lambda _line: None) if args.json else print)
    else:
        result = report
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        _print_report(result)
    if args.install:
        status = 0
        for item in result.get("timers") or []:
            if item.get("blocked"):
                print("role timers: %s%s not installed: %s — %s"
                      % ("warning: " if item.get("advisory") else "",
                         item["name"], item["blocked"], item["detail"]),
                      file=sys.stderr)
                if not item.get("advisory"):
                    status = 1
        for item in result.get("missing_projects") or []:
            print("role timers: github.projects lacks %s (%s); add it or rerun "
                  "without --no-sync" % (item["project"], item["repo"]),
                  file=sys.stderr)
            status = 1
        for item in (result.get("github_sync") or {}).get("conflicts") or []:
            print("role timers: github.projects.%s maps to %s, the canon says %s; "
                  "kept the local value" % (item["project"], item["kept"], item["repo"]),
                  file=sys.stderr)
            status = 1
        return status
    return 0


def _resolve_role(db, requested: str | None) -> tuple[str | None, int]:
    """L'agent dont la fiche porte le rôle demandé (#7661), ou ``(None, code)``.

    Un nom d'agent au registre l'emporte (rétrocompatibilité des unités) ;
    sinon le mot est un rôle (`auditeur`, `conception`…) résolu en son unique
    porteur. Sans `--role`, le rôle d'observation par défaut est cherché sur
    les fiches : un mesh qui n'en déclare pas n'installe rien (code 0), un
    porteur unique est pris, plusieurs exigent un choix explicite. Rien n'est
    inventé depuis un titre de persona."""
    if requested:
        if registry.get(db, requested) is not None:
            return requested, 0
        holders = role_holders(db, [requested])
        if len(holders) == 1:
            return holders[0], 0
        if len(holders) > 1:
            print("role timers: several agents declare the %s role: %s; choose "
                  "one with --role" % (requested, ", ".join(holders)),
                  file=sys.stderr)
            return None, 2
        wanted = _role_set([requested])
        if wanted & _role_set(tuple(_auditor_roles()) + OBSERVATION_ROLES):
            print("role timers: no %s role on this mesh, nothing to do" % requested)
            return None, 0
        print("role timers: unknown role %s (no agent_registry row and no card "
              "declares it)" % requested, file=sys.stderr)
        return None, 2
    holders = role_holders(db, OBSERVATION_ROLES)
    if len(holders) == 1:
        return holders[0], 0
    if not holders:
        print("role timers: no observation role on this mesh, nothing to do")
        return None, 0
    print("role timers: several agents declare the observation role: %s; choose "
          "one with --role" % ", ".join(holders), file=sys.stderr)
    return None, 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ameesh role timers")
    parser.add_argument("--role", default=None,
                        help="agent whose card carries the role (default: the "
                             "unique agent declaring the observation role)")
    parser.add_argument("--bin", default=DEFAULT_BIN,
                        help="ameesh binary in the units (default: %(default)s)")
    parser.add_argument("--systemd-dir", default=None,
                        help="user systemd directory (default: ~/.config/systemd/user)")
    parser.add_argument("--install", action="store_true", help="write and enable the timers")
    parser.add_argument("--check", action="store_true", help="verify the timers; exit 1 on a gap")
    parser.add_argument("--remove", action="store_true", help="stop and remove the timers")
    parser.add_argument("--no-apply", action="store_true",
                        help="write/read the files only, no systemctl")
    parser.add_argument("--no-sync", action="store_true",
                        help="do not add canon-watched projects missing from the "
                             "host's github.projects")
    parser.add_argument("--json", action="store_true", help="one JSON object")
    args = parser.parse_args(argv)
    if sum(bool(value) for value in (args.install, args.check, args.remove)) > 1:
        parser.error("choose at most one of --install, --check, --remove")
    cfg = config_mod.load()
    try:
        db = db_mod.connect(cfg)
    except db_mod.DbError as exc:
        print("role timers: %s" % exc, file=sys.stderr)
        return 1
    try:
        try:
            name, code = _resolve_role(db, args.role)
        except Exception as exc:  # noqa: BLE001 - database error is a real failure
            print("role timers: cannot read role %s: %s" % (args.role, exc), file=sys.stderr)
            return 1
        if name is None:
            return code
        try:
            row = registry.get(db, name)
        except Exception as exc:  # noqa: BLE001 - database error is a real failure
            print("role timers: cannot read role %s: %s" % (name, exc), file=sys.stderr)
            return 1
        if row is None:
            print("role timers: unknown role %s (no agent_registry row)" % name,
                  file=sys.stderr)
            return 2
        declared = declared_roles(row)
        observation = _has_role_in(declared, OBSERVATION_ROLES)
        auditor = _has_role_in(declared, _auditor_roles())
        host = str(getattr(cfg, "host", "") or "")
        if not host:
            print("role timers: this host has no name (AMEESH_HOST or config host)",
                  file=sys.stderr)
            return 2
        # #3327 B/P1: a non-candidate must not read the canon, rewrite the
        # host configuration (sync) or touch a backup. Check candidacy first.
        if not is_candidate(row, host):
            report = plan(host=host, role=name, row=row, settings=None,
                          watch_intervals=(), roles=declared)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            else:
                _print_report(report)
            return 0
        if auditor:
            # #5863: the auditor's pass reads neither GitHub nor the notify routes
            report = plan(host=host, role=name, row=row, settings=None,
                          watch_intervals=(), roles=declared)
            return _run_action(args, report, db=db)
        try:
            settings = plan_github.settings_of(cfg)
        except plan_github.SettingsError as exc:
            print("role timers: invalid github configuration: %s" % exc, file=sys.stderr)
            return 2
        declarations, watch_error = _watch_declarations(
            cfg, lambda text: print("role timers: %s" % text, file=sys.stderr))
        intervals = sorted({float(item.interval) for item in declarations})
        expected = {}
        for item in declarations:
            expected.setdefault(str(item.project), str(item.repo))
        sync = None
        if args.install and not args.no_sync and declarations:
            sync = sync_github_projects(cfg, declarations)
            if sync["added"]:
                cfg = config_mod.load()
                try:
                    settings = plan_github.settings_of(cfg)
                except plan_github.SettingsError as exc:
                    raise TimerError("configuration invalid after adding projects: %s"
                                     % exc) from None
        humans, notify_error = notify_reach(cfg, responsible=row.get("responsible"))
        fingerprint_sources, fingerprint_error = fingerprints.declarations_of_config(
            cfg, lambda text: print("role timers: %s" % text, file=sys.stderr))
        fingerprint_intervals = sorted(
            {float(item.interval) for item in fingerprint_sources})
        report = plan(host=host, role=name,
                      row=row, settings=settings, watch_intervals=intervals,
                      watch_error=watch_error, expected_projects=expected,
                      notify_humans=humans, notify_error=notify_error,
                      paquet=paquet_reach() if observation else None,
                      fingerprint_intervals=fingerprint_intervals,
                      fingerprint_error=fingerprint_error,
                      release=release_reach(cfg, name), roles=declared)
        if sync is not None:
            report["github_sync"] = sync
        return _run_action(args, report, db=db)
    except TimerError as exc:
        print("role timers: %s" % exc, file=sys.stderr)
        return 1
    except OSError as exc:
        print("role timers: %s" % exc, file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
