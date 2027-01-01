# SPDX-License-Identifier: AGPL-3.0-only
"""Release at the canon cutoffs, without an agent (#2448, canon §11 bis/§14).

At each compiled cutoff (`mechanics.cutoffs`, 11:00/23:00 Europe/Paris when the
canon declares them), the tool takes `B`: the target head when its CI is green,
otherwise the most recent green first-parent commit (a release `[skip ci]`
commit inherits its first parent's state). It writes the version and the
release notes generated from the packet manifests on `V`, a `[skip ci]` child
of `B`, tags `V`, lands it as a fast-forward or a merge `M = merge(main, V)`,
publishes the GitHub release, then runs the scripted staging sequence
(`deploy/mise-a-jour/staging.sh`) on the **tag** (never the main head) under a
single-operator lock and reports the result to the owner.

#9861 (owner decision #244975 a): when the canon declares
`release.trigger: packet-merge`, there is no cutoff. The slot is the newest
packet merge on the target's first-parent line; the tick releases it once the
target head is green, no packet holds the target lease, and no newer packet
merged within `release.debounce_seconds`. A red or running head waits for its
CI (never a release of an older green commit), and is never "missed".

No parameter is hard-coded: the calendar, the target and the staging script
come from the compiled canon and the host configuration. A missing mechanics
document is refused (never a fallback), like every connected consumer of
`ameesh.mechanics`.

State is local (`<state_dir>/release/state.json`) and the durable facts are the
tag and the staging attestation: a retry after a crash reconciles them instead
of publishing a second version. The attestation is also mirrored as a compact
`ameesh_events` event (#3981), so a sequence run from a VM — where `actif.py`
runs on `HOTE_OUTILS` — is read by the poste without ssh. The target merge
lease (`land.lock_key`) is held during the whole gesture, so a packet cannot
move the target while the release commit and the staging run are in progress.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as _dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import uuid

from . import canon as canon_mod
from . import client_privacy
from . import config
from . import land
from . import mail
from . import mechanics
from . import plan_github
from . import radar
from . import staging_watch
from . import storage
from . import work

#: schema of the JSON report and of the durable state
SCHEMA = "ameesh-release-cutoff/1"
#: default window after a cutoff during which a tick may still run it
WINDOW_S = 1800.0
#: #5450: global fallback of a launcher without heartbeat (11 h), below the
#: 12 h between two cutoffs. The service unit is bounded 30 min later.
STAGING_TIMEOUT_S = staging_watch.STAGING_FALLBACK_S
#: #6020: bound on the bureau's staging attestation before an announcement
#: (pilot decision, 06/11 03:50Z: 4 h)
ATTESTATION_TIMEOUT_S = 4 * 3600.0
#: after a staging stop, how long the workstation's transient units
#: (`poste-maj-staging-<pid>-*`, restart and rollback, #3039) may finish before
#: they are stopped: they run from the release worktree (#3049)
STAGING_UNIT_GRACE_S = 600.0
#: pause between two reads of those units
STAGING_UNIT_POLL_S = 5.0
#: after SIGTERM to a stopped staging group, before SIGKILL. The launcher
#: traces the open host/step and mails the manual rollback inside this grace;
#: it does not attempt a rolling restart that cannot fit.
STAGING_KILL_GRACE_S = staging_watch.STOP_GRACE_S
#: last bounded read of the staging output once its units are settled: a
#: survivor may still hold the pipe (`systemd-run --pipe`)
STAGING_DRAIN_S = 10.0
#: #5450: after a monitored stop, the return of the current host is a new
#: bounded step run by the supervisor that survived the group kill. The 11 h
#: fallback leaves 30 min before the units' 11 h 30 TimeoutStartSec.
STAGING_RETURN_TIMEOUT_S = 1800.0
#: below this remaining time the return is not attempted (manual fallback)
STAGING_RETURN_MIN_S = 60.0
#: TimeoutStartSec of ameesh-release*.service and ameesh-staging.service
STAGING_SERVICE_TIMEOUT_S = 41400.0
#: state file written by the launcher's TERM trap, inside the kept worktree
STAGING_RETURN_STATE = ".retour-apres-arret"
#: default target lease duration, the same as the train and the merge queue
LOCK_TTL_S = land.LOCK_TTL_S
#: default bounded wait for the target lease (a packet CI may run 45 min)
LOCK_WAIT_S = 3600.0
#: a release tag created at or after the cutoff means that cutoff was released
TAG_MARGIN_S = 120.0
#: a cutoff older than this is not worth a "missed" report: the next one is due
MISSED_REPORT_S = 6 * 3600.0
#: version file of a project
VERSION_FILE = "pyproject.toml"
#: release notes of a version
NOTES_DIR = "docs/versions"
#: staging attestation of the installed source
ATTESTATION_DIR = "mise-a-jour"
# #4786: the release commit builds its own assets (wheel, pin files,
# SHA256SUMS), like it runs its own staging.sh; a commit without these files
# (another project, a version before #4778) publishes no asset.
ASSETS_SCRIPT = "deploy/mise-a-jour/construction-runtime.py"
ASSETS_SOURCES = (ASSETS_SCRIPT, "deploy/mise-a-jour/runtime-release.py",
                  "deploy/mise-a-jour/runtime-pins.txt",
                  "deploy/mise-a-jour/runtime-build-pins.txt")
ASSETS_SUMS = "SHA256SUMS"
ASSETS_TIMEOUT_S = 1800.0
#: #3981 : the shared form of the attestation, in the append-only event log.
#: `actif.py` may run on HOTE_OUTILS (a VM) when the launcher has no venv/DB;
#: the event is what the poste reads without ssh. The window is the durability
#: the proof needs: an older attestation no longer proves the active content.
STAGING_EVENT = "staging.attested"
STAGING_EVENT_DAYS = 60
STAGING_EVENT_LIMIT = 1000
#: staging hosts (canon §14) are NOT named here: the sequence is read from the
#: `staging` block of the canon's Host cards (#7662), the agent VMs always
#: proved, the server and the workstation reportable. The core keeps only the
#: rules; `actif.py` (deploy/) carries the same sequence for the launcher.
_VERSION_LINE = re.compile(r'^version\s*=\s*"([^"\s]+)"\s*$', re.MULTILINE)
_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_PACKAGE_MERGE = re.compile(
    r"^Merge pull request #(\d+) from [^/\s]+/(integration/[^\s]+)\s*$")
_PR_MERGE = re.compile(r"^Merge pull request #(\d+) from [^/\s]+/([^\s]+)\s*$")
#: #11019: GitHub writes a squash- or rebase-merged PR as `<title> (#N)`
_SQUASH_MERGE = re.compile(r"\(#(\d+)\)\s*$")
_LOT_BRANCH = re.compile(r"^lot/(\d+)(?:-|$)")
_LOT_REF = re.compile(r"(?<![\w/])#(\d{1,7})(?![\w])")
_TRAILER = re.compile(r"(?im)^[ \t>*-]*ameesh-work[ \t]*:[ \t]*#?(\d+)[ \t]*$")
#: #2692: prefixes GitHub adds to a full-suite job on a packet head — the
#: packet gate's caller job and the flow check runs of tests.yml. A required
#: job is matched exactly or under one of these, never by a loose suffix.
#: #3530 : le check du flux L161c (`tests (flux) <part>`) figure aussi dans la
#: liste des jobs de l'API ; il double le job de la part, il n'est pas un job.
_PACKET_CALLER_PREFIX = "suite complète du paquet / "
_FLUX_CHECK_PREFIX = "tests (flux) "
_JOB_PREFIXES = (_PACKET_CALLER_PREFIX, _FLUX_CHECK_PREFIX)


def _is_flow_check(name) -> bool:
    """#3530 : un check du flux L161c (`tests (flux) <part>`), pas un job.

    Le préfixe d'appel du portier (`suite complète du paquet / …`) peut le
    précéder quand la suite tourne en workflow réutilisable."""
    text = str(name or "")
    if text.startswith(_PACKET_CALLER_PREFIX):
        text = text[len(_PACKET_CALLER_PREFIX):]
    return text.startswith(_FLUX_CHECK_PREFIX)


def _bare_job_name(name: str) -> str:
    """The job name without GitHub's packet-caller and flow prefixes (#2692)."""
    for prefix in _JOB_PREFIXES:
        name = name.removeprefix(prefix)
    return name


class ReleaseError(RuntimeError):
    """A release cannot proceed; the message says what is missing."""


class TransientReleaseError(ReleaseError):
    """A read, push or lock was transient: retry at the next tick."""


class ReleaseBusy(TransientReleaseError):
    """Another operator (or another host) holds the release/staging lock."""


# --------------------------------------------------------------------------
# versions, cutoffs: pure functions
# --------------------------------------------------------------------------

def version_tuple(text: str) -> tuple[int, int, int]:
    match = _SEMVER.fullmatch(str(text or "").strip())
    if not match:
        raise ReleaseError("%r is not a MAJOR.MINOR.PATCH version" % text)
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def version_text(triple: tuple[int, int, int]) -> str:
    return "%d.%d.%d" % triple


def bump_patch(triple: tuple[int, int, int]) -> tuple[int, int, int]:
    return triple[0], triple[1], triple[2] + 1


def bump_minor(triple: tuple[int, int, int]) -> tuple[int, int, int]:
    return triple[0], triple[1] + 1, 0


def next_version(current: str, *, bump: str = "level",
                 floor: str = "patch") -> str:
    """The next version from the `version-level.py` floor (L158).

    `current` is the version already in `pyproject.toml` at the released
    commit (it may be an untagged version bump left by a crashed run). `bump`
    is `level` (the content's floor, the pilot's rule for #2448) or `patch`
    (an explicit override). A `major` floor is never published automatically:
    it needs the owner's go (CONTRIBUTING.md, "Numérotation des versions").
    """
    triple = version_tuple(current)
    if floor == "major":
        raise ReleaseError("a major version needs the owner's go (content is major)")
    if floor == "unknown":
        raise ReleaseError("the content's version level is unknown "
                           "(scripts/version-level.py): no release")
    if bump == "patch":
        return version_text(bump_patch(triple))
    if bump != "level":
        raise ReleaseError("version_bump: level | patch expected, got %r" % bump)
    if floor == "minor":
        return version_text(bump_minor(triple))
    return version_text(bump_patch(triple))


_RANK = {"patch": 0, "minor": 1, "major": 2}


def version_level(previous: str, version: str) -> str:
    """The level a version takes from the previous one: patch, minor or major."""
    old, new = version_tuple(previous), version_tuple(version)
    if new[0] != old[0]:
        return "major"
    if new[1] != old[1]:
        return "minor"
    return "patch"


def validate_version(previous: dict | None, version: str, floor: str,
                     bump: str, *, major_go: bool = False) -> None:
    """Refuse a version below the content's floor (B4), whatever chose it.

    `next_version` validates the computed path; an explicit `--version` or an
    untagged version bump read from `main` bypassed that check before this.
    A major floor always needs the owner's go, unknown is never guessed.
    """
    triple = version_tuple(version)
    if previous is not None:
        if triple <= version_tuple(previous["version"]):
            raise ReleaseError("version %s is not greater than the previous tag %s"
                               % (version, previous["tag"]))
    if floor == "unknown":
        raise ReleaseError("the content's version level is unknown "
                           "(scripts/version-level.py): no release")
    if previous is not None and version_level(previous["version"], version) == "major":
        if not major_go:
            raise ReleaseError("a major version needs the owner's go")
        # #9742: the signed go names this exact version (`major_go_view`).
        if version_tuple(version) != (version_tuple(previous["version"])[0] + 1, 0, 0):
            raise ReleaseError("a major version is the next X.0.0 (%s after %s)"
                               % (version, previous["version"]))
        return
    if floor == "major":
        raise ReleaseError("a major version needs the owner's go (content is major)")
    if bump != "level":
        # Explicit `version_bump=patch` is an operator override; a major
        # version is refused above, and unknown is never guessed.
        return
    if previous is not None and _RANK[version_level(previous["version"], version)] \
            < _RANK[floor]:
        raise ReleaseError("version %s is below the content's %s floor"
                           % (version, floor))


def version_at(repo: str, ref: str) -> str:
    proc = _git(repo, "show", "%s:%s" % (ref, VERSION_FILE), check=True)
    match = _VERSION_LINE.search(proc.stdout or "")
    if not match:
        raise ReleaseError("no version line in %s at %s" % (VERSION_FILE, ref[:12]))
    return match.group(1)


def cutoff_slot(rules, now: float) -> tuple[float, str]:
    """The last compiled cutoff at or before `now`, and its `HH:MM` label."""
    at = rules.cutoff(now)
    local = _dt.datetime.fromtimestamp(at, rules.zone())
    label = local.strftime("%H:%M")
    if label not in rules.cutoffs:
        raise ReleaseError("compiled cutoff %s is not in the declared list" % label)
    return at, label


#: #9861: first-parent commits read back to find the newest packet merge
PACKET_SCAN = 200
#: #9969: the subject of the commit `train_git.compose` lands on the target
TRAIN_SUBJECT = "Integration train"


def packet_trigger(rules) -> bool:
    """#9861: the compiled canon releases on each packet merge, not at cutoffs."""
    return bool(getattr(rules, "on_packet_merge", False))


#: #11019: the journal marks that tie a packet carrier (work item) to its PR.
#: Only `integration/paquet*` branches are packet vehicles: an integration
#: release branch or a lot branch is never one, and the repository is checked
#: before a PR number is trusted.
_PACKET_VEHICLE_SQL = """
    SELECT w.id AS carrier_id, w.branch, w.branch_head, w.issue_ref,
           e.id AS event_id, e.note,
           coalesce((SELECT m.sha
                       FROM work_item_milestones m
                      WHERE m.work_item_id = w.id
                        AND m.kind = 'merged'
                        AND m.sha <> ''
                        AND NOT m.annulled
                        AND NOT agent_mesh_merged_annulled(m.work_item_id, m.at)
                      ORDER BY m.at DESC, m.id DESC
                      LIMIT 1), '') AS merged_sha
      FROM work_items w
      JOIN work_item_events e ON e.work_item_id = w.id
     WHERE w.branch LIKE %s
       AND (e.note LIKE %s OR e.note LIKE %s OR e.note LIKE %s
            OR e.note LIKE %s OR e.note LIKE %s OR e.note LIKE %s)
     ORDER BY e.id
"""
_PACKET_VEHICLE_PARAMS = (
    "integration/paquet%",
    "auto-merge armed %pr=%",
    "auto-merge merged %pr=%",
    "auto-merge not-armed %pr=%",
    "ci-label reserve %pr=%",
    "ci-label applied %pr=%",
    "ci-label released %pr=%",
)
_PACKET_NOTE_PREFIX = re.compile(
    r"^(?:auto-merge\s+[a-z-]+|ci-label\s+[a-z]+)\s")
_PACKET_NOTE_PR = re.compile(r"(?:^|\s)pr=(\d+)\b")
_PACKET_NOTE_REPO = re.compile(
    r"(?:^|\s)repo=([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\b")
_PACKET_NOTE_SHA = re.compile(r"(?:^|\s)sha=([0-9a-f]{40})\b")
_PACKET_NOTE_COMMIT = re.compile(r"(?:^|\s)commit=([0-9a-f]{40})\b")
_PACKET_MERGED_PREFIX = re.compile(r"^auto-merge merged\s")
_FULL_GIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_ISSUE_REPO = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#\d+$")


def _packet_note_marker(note: str) -> tuple[int, str, str, str] | None:
    """#11019: `(pr, repo, sha, commit)` of a packet carrier journal mark, if any.

    Only the fixed marker prefix is read: free prose after `: ` or ` — ` can
    never make a note look like a packet vehicle. `commit` is the merge
    commit on the target, present only on `auto-merge merged …` marks."""
    text = str(note or "").strip()
    if not text or not _PACKET_NOTE_PREFIX.match(text):
        return None
    marker = re.split(r"\s+—\s+|:\s", text, maxsplit=1)[0]
    pr = _PACKET_NOTE_PR.search(marker)
    if not pr:
        return None
    repo = _PACKET_NOTE_REPO.search(marker)
    sha = _PACKET_NOTE_SHA.search(marker)
    commit = (_PACKET_NOTE_COMMIT.search(marker)
              if _PACKET_MERGED_PREFIX.match(text) else None)
    return (int(pr.group(1)), (repo.group(1) if repo else "").lower(),
            (sha.group(1) if sha else "").lower(),
            (commit.group(1) if commit else "").lower())


def _packet_vehicles(db, repository: str) -> dict[int, dict]:
    """#11019: packet PR number -> `{pr, branch, head, merged_shas}` in the registry.

    The carrier is a work item whose branch is `integration/paquet*`; its PR
    is the one pinned by its merge/CI marks (`auto-merge … pr=N`,
    `ci-label … pr=N`). A mark without `repo=` (older `ci-label` notes) is
    attributed by its mirror ticket `issue_ref` (`owner/repo#N`), never
    guessed from the PR number alone. The repository filter is mandatory: the
    same PR number in another repository is not this project's packet.

    `merged_shas` is the proof of merge: the effective `merged` milestone SHA
    of the carrier (the commit where its branch landed in the target), plus
    the `commit=` of an `auto-merge merged` mark when present. B (cx2, gel
    57774): a subject `(#N)` alone is never proof — the detected commit SHA
    must equal one of these merge SHAs."""
    from .db import DbError
    repository = str(repository or "").strip().lower()
    if db is None or not repository:
        return {}
    try:
        rows = db.query(_PACKET_VEHICLE_SQL, _PACKET_VEHICLE_PARAMS)
    except DbError as exc:
        raise TransientReleaseError("packet vehicles unreadable: %s" % exc) from exc
    carriers: dict[int, dict] = {}
    for row in rows or ():
        carrier_id = int(row.get("carrier_id") or 0)
        if not carrier_id:
            continue
        entry = carriers.setdefault(carrier_id, {
            "branch": "", "branch_head": "", "repo": "", "issue_repo": "",
            "events": [], "merged_shas": set(),
        })
        branch = str(row.get("branch") or "").strip()
        if branch and not entry["branch"]:
            entry["branch"] = branch
        head = str(row.get("branch_head") or "").strip().lower()
        if head and not entry["branch_head"]:
            entry["branch_head"] = head
        merged_sha = str(row.get("merged_sha") or "").strip().lower()
        if _FULL_GIT_SHA.fullmatch(merged_sha):
            entry["merged_shas"].add(merged_sha)
        issue = _ISSUE_REPO.match(str(row.get("issue_ref") or "").strip())
        if issue and not entry["issue_repo"]:
            entry["issue_repo"] = issue.group(1).lower()
        parsed = _packet_note_marker(row.get("note"))
        if not parsed:
            continue
        pr, repo, sha, commit = parsed
        if repo and not entry["repo"]:
            entry["repo"] = repo
        if commit:
            entry["merged_shas"].add(commit)
        entry["events"].append((int(row.get("event_id") or 0), pr, sha))
    out: dict[int, dict] = {}
    for entry in carriers.values():
        repo = entry["repo"] or entry["issue_repo"]
        branch = entry["branch"]
        if repo != repository or not branch:
            continue
        head = entry["branch_head"]
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            shas = sorted((event_id, sha) for event_id, _pr, sha in entry["events"]
                          if re.fullmatch(r"[0-9a-f]{40}", sha))
            head = shas[-1][1] if shas else ""
        merged_shas = frozenset(entry["merged_shas"])
        for event_id, pr, _sha in sorted(entry["events"]):
            out[pr] = {"pr": pr, "branch": branch, "head": head,
                       "merged_shas": merged_shas}
    return out


def last_packet_merge(repo: str, ref: str, patterns=(), *, db=None,
                      repository: str = "") -> dict | None:
    """#9861: `{sha, at, pr}` of the newest packet merge on `ref`'s first parent.

    `at` is the merge commit's committer time: GitHub writes the merge instant
    there. A release landing or a direct incident commit after it is not a
    packet and does not move the slot. `patterns`: the release model's own
    packet merge subjects (group 1: the PR number), besides GitHub's. #9969:
    a train commit (`TRAIN_SUBJECT`, promoted as is by `train_git`) is the
    packet merge of a project whose packets land as trains: no PR, `pr` None.

    #11019: a squash- or rebase-merged packet is `<title> (#N)`. Its PR number
    is trusted only when the registry knows N as a packet carrier of this
    repository (`repository` or the clone's GitHub origin) AND the candidate
    commit SHA equals that carrier's recorded merge SHA (its effective
    `merged` milestone, or an `auto-merge merged … commit=` proof): a later
    ordinary commit whose subject happens to cite `(#N)` has another SHA and
    is skipped, never taken for a new packet merge."""
    listing = _out(repo, "log", "--first-parent", "-n", str(PACKET_SCAN),
                   "--format=%H %ct %s", ref)
    vehicles: dict[int, dict] | None = None

    def known_vehicles() -> dict[int, dict]:
        nonlocal vehicles
        if vehicles is None:
            slug = str(repository or "").strip()
            if not slug:
                from . import packet_snapshot
                slug = packet_snapshot.repository_name(repo)
            vehicles = _packet_vehicles(db, slug)
        return vehicles

    for line in listing.splitlines():
        sha, _, rest = line.partition(" ")
        stamp, _, subject = rest.partition(" ")
        if not stamp.isdigit():
            continue
        if subject.strip() == TRAIN_SUBJECT:
            return {"sha": sha, "at": float(stamp), "pr": None}
        for pattern in (_PACKAGE_MERGE, *patterns):
            match = pattern.match(subject)
            if match:
                return {"sha": sha, "at": float(stamp), "pr": int(match.group(1))}
        match = _SQUASH_MERGE.search(subject)
        if match and db is not None:
            pr = int(match.group(1))
            vehicle = known_vehicles().get(pr)
            if vehicle and sha in (vehicle.get("merged_shas") or ()):
                return {"sha": sha, "at": float(stamp), "pr": pr}
    return None


def packet_label(merge: dict) -> str:
    """#9969: the slot label of a packet merge: its PR, or the train commit."""
    if merge.get("pr") is None:
        return "train %s" % merge["sha"][:9]
    return "paquet #%d" % merge["pr"]


def _merge_patterns(project: "ProjectRelease") -> tuple:
    """#9861: the packet merge subjects a release model declares
    (`PACKET_MERGE_PATTERNS` of its provider); none for the core."""
    provider = release_provider(project.model)
    return tuple(getattr(provider, "PACKET_MERGE_PATTERNS", ()) or ())


def release_slot(project: "ProjectRelease", rules, now: float, *,
                 fetched: bool = False, db=None) -> tuple[float, str]:
    """The slot a release is cut for: a compiled cutoff, or the newest packet
    merge under `release.trigger: packet-merge` (#9861). No packet merge in
    reach gives `(0.0, "")`, never a guessed instant."""
    if not packet_trigger(rules):
        return cutoff_slot(rules, now)
    ref = "%s/%s" % (project.remote, project.target)
    if not fetched:
        fetch(project.repo, project.remote, project.target)
    merge = last_packet_merge(project.repo, ref, _merge_patterns(project),
                              db=db, repository=getattr(project, "github", ""))
    if merge is None:
        return 0.0, ""
    return merge["at"], packet_label(merge)


def release_in_progress(cfg) -> bool:
    """#9861: another process of this host holds the release lock right now."""
    path = os.path.join(cfg.state_dir, "release", "release.lock")
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def cutoff_date(at: float, rules) -> str:
    return _dt.datetime.fromtimestamp(at, rules.zone()).strftime("%d/%m/%Y")


def cutoff_iso(at: float, rules) -> str:
    return _dt.datetime.fromtimestamp(at, rules.zone()).isoformat()


def due(rules, now: float, state: dict, window_s: float = WINDOW_S, *,
        slot: tuple[float, str] | None = None) -> dict | None:
    """`{at, label}` when this tick must run, None when nothing is due.

    A cutoff outside its window is never run late: the head would no longer be
    the head of the cutoff. The caller records the miss and says so once.

    #9861: under `packet-merge`, `slot` is the newest packet merge
    (`release_slot`). It is due once `release.debounce_seconds` passed
    without a newer merge, and never missed: the content waits for its
    release, whatever the delay.
    """
    if packet_trigger(rules):
        if slot is None:
            raise ReleaseError("packet-merge trigger: the packet slot is required")
        at, label = slot
        if at <= 0 or float(state.get("last_cutoff") or 0) >= at:
            return None
        if now - at < float(getattr(rules, "release_debounce_seconds", 0) or 0):
            return None
        return {"at": at, "label": label, "missed": False}
    at, label = slot or cutoff_slot(rules, now)
    if float(state.get("last_cutoff") or 0) >= at:
        return None
    if now < at:
        return None
    if now - at > float(window_s):
        if now - at > MISSED_REPORT_S:
            return None
        return {"at": at, "label": label, "missed": True}
    return {"at": at, "label": label, "missed": False}


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------

def state_path(cfg) -> str:
    return os.path.join(cfg.state_dir, "release", "state.json")


def load_state(cfg) -> dict:
    path = state_path(cfg)
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return {"schema": SCHEMA, "projects": {}}
    except (OSError, ValueError) as exc:
        # A corrupt local state never blocks a release: the durable facts are
        # the tag and the attestation, which the next plan re-reads.
        raise ReleaseError("release state unreadable (%s): %s" % (path, exc)) from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA \
            or not isinstance(data.get("projects"), dict):
        raise ReleaseError("release state has an unknown schema: %s" % path)
    return data


def save_state(cfg, state: dict) -> None:
    path = state_path(cfg)
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    fd, temporary = tempfile.mkstemp(prefix="state.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def project_state(state: dict, project: str) -> dict:
    return (state.setdefault("projects", {}).setdefault(project, {}))


@contextlib.contextmanager
def _locked(path: str):
    """One release at a time on this host; a dead process drops the lock."""
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ReleaseBusy("another release holds %s" % path) from exc
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# --------------------------------------------------------------------------
# git / GitHub plumbing
# --------------------------------------------------------------------------

def _git(repo: str, *args: str, check: bool = False, timeout: float = 120.0,
         input_text: str | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args], input=input_text, capture_output=True,
            text=True, timeout=timeout,
            env=dict(os.environ if env is None else env, GIT_TERMINAL_PROMPT="0"))
    except subprocess.TimeoutExpired as exc:
        raise TransientReleaseError("git %s timed out" % " ".join(args[:2])) from exc
    except OSError as exc:
        raise ReleaseError("git %s: %s" % (" ".join(args[:2]), exc)) from exc
    if check and proc.returncode != 0:
        detail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
        raise ReleaseError("git %s: %s" % (" ".join(args[:3]), detail or "failed"))
    return proc


def _out(repo: str, *args: str, timeout: float = 120.0) -> str:
    # #9866 : ne retirer que les fins de ligne. `str.strip()` traite aussi
    # `\x1f` et `\x1e` comme des espaces (catégorie Unicode de ces contrôles) :
    # le dernier commit d'un `git log --format=...%x1f...%x1e` sans corps
    # perdait ses séparateurs, donc le dernier paquet de la plage.
    return (_git(repo, *args, timeout=timeout).stdout or "").strip("\n")


#: #10267: the directories the ameesh services put on their PATH for `node`
#: (deploy/systemd/ameesh-release*.service); an interactive shell (a bureau's
#: `cutoff --force`) may lack them.
NODE_DIRS = ("/opt/node/bin",)
NODE_HINT = ("not on PATH nor in %s; set AMEESH_NODE to its path"
             % ", ".join(NODE_DIRS))


def node_program() -> str | None:
    """#10267: the `node` of a repository's JS planner: `AMEESH_NODE` when set
    (an explicit path, else None), else the PATH, else `NODE_DIRS`. None is
    for the caller to name ("node introuvable"), never an OSError of the
    planner reported as an unavailable plan."""
    explicit = os.environ.get("AMEESH_NODE", "").strip()
    if explicit:
        ok = os.path.isfile(explicit) and os.access(explicit, os.X_OK)
        return explicit if ok else None
    return (shutil.which("node")
            or shutil.which("node", path=os.pathsep.join(NODE_DIRS)))


#: #10679: a concurrent fetch updated the target between our ref read and
#: our update; the values are the ref, the current commit and the expected one.
_LOCK_REF_RACE = re.compile(
    r"cannot lock ref '([^']+)': is at ([0-9a-fA-F]+) but expected ([0-9a-fA-F]+)")
#: real fetch reference conflicts, kept permanent
_FETCH_CONFLICT_MARKERS = ("[rejected]", "would clobber", "non-fast-forward")


def _fetch_lock_race_recovered(repo: str, remote: str, target: str,
                               output: str) -> bool:
    """#10679: a concurrent fetch in the same clone already moved the target ref.

    When another fetch wins the ref update, this fetch exits with ``cannot
    lock ref '<ref>': is at X but expected Y``. If every lock error names the
    fetched target remote-tracking ref, that ref is now at X (the recovered
    value), no `.lock` file remains, and X fast-forwards Y, the fetch's
    outcome holds and the caller may continue. Any other lock error stays
    transient, never a permanent reference conflict.
    """
    matches = _LOCK_REF_RACE.findall(output)
    if not matches or output.count("cannot lock ref") != len(matches):
        return False
    ref = "refs/remotes/%s/%s" % (remote, target)
    for locked, current, expected in matches:
        if locked != ref:
            return False
        lock = _git(repo, "rev-parse", "--git-path", locked + ".lock")
        if lock.returncode:
            return False
        lock_path = (lock.stdout or "").strip()
        if not lock_path:
            return False
        if not os.path.isabs(lock_path):
            lock_path = os.path.join(repo, lock_path)
        if os.path.exists(lock_path):
            return False
        proc = _git(repo, "rev-parse", "--verify", "%s^{commit}" % locked)
        if proc.returncode or (proc.stdout or "").strip() != current:
            return False
        if not is_ancestor(repo, expected, current):
            return False
    return True


def fetch(repo: str, remote: str, target: str, *, tag_prefix: str = "") -> None:
    """Fetch `target`, reconciling the tags a release model says may move.

    #8503: `tag_prefix` is the release model's tag convention (`release-` for
    Nexlink, none for the core semver engine), never a core constant. A
    non-empty prefix adds a forced refspec, so a tag moved on the remote is
    updated locally and the move is traced. Without it, `git fetch --tags`
    keeps its usual refusal of a moved tag.

    #10679: a concurrent fetch losing the ref update race (`cannot lock ref`)
    is retried once when the target ref already holds the recovered
    fast-forward value, and stays transient otherwise; a stale recovered
    ref is never accepted without a successful retry.
    """
    if not isinstance(tag_prefix, str):
        raise ReleaseError("release fetch: tag prefix must be a string")
    prefix = tag_prefix.strip()
    if prefix and re.search(r"[\s:*?\[\]\\]", prefix):
        raise ReleaseError("release fetch: tag prefix is not literal: %r" % (tag_prefix,))

    def cutoff_tags():
        result = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)",
                      "refs/tags/%s*" % prefix)
        if result.returncode:
            raise ReleaseError("git list %s tags: %s"
                               % (prefix, (result.stderr or "failed").strip()))
        return dict(line.split(" ", 1) for line in result.stdout.splitlines())

    before = cutoff_tags() if prefix else {}
    forced = ["+refs/tags/%s*:refs/tags/%s*" % (prefix, prefix)] if prefix else []
    failure = None
    for attempt in (0, 1):
        proc = _git(repo, "fetch", "--tags", "--prune", remote, *forced,
                    "+refs/heads/%s:refs/remotes/%s/%s" % (target, remote, target),
                    timeout=300.0)
        if not proc.returncode:
            failure = None
            break
        output = " ".join((proc.stderr or proc.stdout or "").split())
        detail = output[-1000:]
        message = "git fetch %s: %s" % (remote, detail or "failed")
        lowered = output.lower()
        if any(marker in lowered for marker in _FETCH_CONFLICT_MARKERS):
            failure = (True, message)
            break
        if ("cannot lock ref" in lowered and attempt == 0
                and _fetch_lock_race_recovered(repo, remote, target, output)):
            # Retry: only a successful fetch proves the ref is fresh, never
            # the older X a concurrent fetch may have written (Y < X < Z).
            continue
        failure = (False, message)
        break
    after = cutoff_tags() if prefix else {}
    for ref, old in before.items():
        new = after.get(ref)
        if new and old != new:
            print("tag fetch: %s moved %s -> %s" % (ref, old, new), file=sys.stderr)
    if failure is not None:
        permanent, message = failure
        if permanent:
            raise ReleaseError("release fetch reference conflict: " + message)
        raise TransientReleaseError(message)


def commit_of(repo: str, ref: str) -> str:
    proc = _git(repo, "rev-parse", "--verify", "%s^{commit}" % ref)
    if proc.returncode:
        raise ReleaseError("%s is not a commit in %s" % (ref, repo))
    return (proc.stdout or "").strip()


def is_ancestor(repo: str, ancestor: str, descendant: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def tags(repo: str, target: str) -> list[dict]:
    """`[{version, tag, commit, at}]`, reachable from `target`, newest first."""
    out = []
    listing = _out(repo, "tag", "--merged", target, "--list", "v*")
    for tag in listing.splitlines():
        tag = tag.strip()
        match = _TAG.fullmatch(tag)
        if not match:
            continue
        commit = _git(repo, "rev-parse", "--verify", "%s^{commit}" % tag)
        if commit.returncode:
            continue
        stamp = _git(repo, "for-each-ref", "--format=%(taggerdate:unix)",
                     "refs/tags/%s" % tag)
        try:
            at = float((stamp.stdout or "").strip() or 0)
        except ValueError:
            at = 0.0
        out.append({"version": version_text(tuple(int(n) for n in match.groups())),
                    "tag": tag, "commit": (commit.stdout or "").strip(), "at": at})
    return sorted(out, key=lambda row: version_tuple(row["version"]), reverse=True)


def latest_tag(repo: str, target: str) -> dict | None:
    rows = tags(repo, target)
    return rows[0] if rows else None


def recent_tag(repo: str, target: str, cutoff: float, now: float) -> dict | None:
    """A tag created at/after the cutoff: that cutoff was already released.

    This is the durable idempotency fact: a crash after the tag push, a second
    release host, or a manual release just before the tick all reconcile the
    same version instead of publishing another one.
    """
    for row in tags(repo, target):
        if cutoff - TAG_MARGIN_S <= row["at"] <= now + TAG_MARGIN_S:
            return row
    return None


def remote_tag(repo: str, remote: str, tag: str) -> str | None:
    """The commit a remote tag names (its peeled line for an annotated tag).

    `ls-remote` is read without a refspec: filtering on `refs/tags/T` drops
    `refs/tags/T^{}`, and the unpeeled line is the tag object, not the commit
    (B3). The commit is what `git rev-parse T^{commit}` gives locally.
    """
    proc = _git(repo, "ls-remote", "--tags", remote, timeout=120.0)
    if proc.returncode:
        detail = " ".join((proc.stderr or proc.stdout or "").split())[-200:]
        raise TransientReleaseError("git ls-remote %s: %s" % (remote, detail))
    peeled = ""
    plain = ""
    for line in (proc.stdout or "").splitlines():
        sha, _, name = line.partition("\t")
        if name == "refs/tags/%s^{}" % tag:
            peeled = sha
        elif name == "refs/tags/%s" % tag:
            plain = sha
    return peeled or plain or None


def github_slug(project: "ProjectRelease") -> str:
    if project.github:
        return project.github
    url = _out(project.repo, "remote", "get-url", project.remote)
    match = re.search(r"github\.com[:/]([^/]+/[^/\s]+?)(?:\.git)?$", url.strip())
    if not match:
        raise ReleaseError("cannot read the GitHub repository of %s (set release.projects.%s.github)"
                           % (project.name, project.name))
    return match.group(1)


#: #3186 : durée de vie de la lecture des checks requis de la cible (une
#: coupure lit plusieurs commits ; la protection ne change pas entre eux)
REQUIRED_TTL_S = 300.0
_REQUIRED: dict = {}


def required_checks(project: "ProjectRelease") -> tuple | None:
    """#3186 (décision owner #128512) : les checks requis de la cible, lus à
    la forge (protection et rulesets, `fire.required_checks`) — les agrégats
    dont la release exige une conclusion. Une cible sans protection n'en a
    aucun. Relus au plus toutes les `REQUIRED_TTL_S`.

    Une lecture impossible est passagère, comme celle de la CI ; un refus de
    droits prouvé (403, #2344) rend None : un identifiant sans droits est un
    non concluant (§3), il ne retient pas la release, qui lit alors la tête
    sans requis connus et le dit dans son rapport."""
    from . import fire, land, packet_automerge
    slug = github_slug(project)
    key = (slug, project.target)
    now = time.monotonic()
    cached = _REQUIRED.get(key)
    if cached is not None and now - cached[0] < REQUIRED_TTL_S:
        return cached[1]
    try:
        pairs = tuple(fire.required_checks(slug, project.target, None,
                                           gh=packet_automerge.gh_of(plan_github.Gh())))
    except land.ForbiddenLandError:
        pairs = None
    except (land.LandError, plan_github.GithubError) as exc:
        raise TransientReleaseError("required checks of %s unreadable: %s"
                                    % (project.target, exc)) from exc
    _REQUIRED[key] = (now, pairs)
    return pairs


def ci_reading(project: "ProjectRelease", sha: str) -> dict:
    """Exact CI, with ameesh's required aggregate (#3244, decision #128512).

    A workflow's conclusion includes optional jobs. For ameesh, `tests`
    must itself complete successfully; other jobs block only on FAILURE.
    Other workflows and external checks retain their existing policy.

    #3186 : les checks requis de la cible y sont lus par leur nom, pour tous
    les projets : un agrégat requis jamais conclu est une preuve absente
    (`unconcluded`, relancé une fois par `rerun_head`) et un workflow
    facultatif annulé reste non concluant ; a failed read is transient.
    """
    target = radar.Project(name=project.name, repo=project.repo, target=project.target,
                           github=project.github)
    required = required_checks(project)
    try:
        reading = radar.commit_ci(target, sha, required=required or ())
        if required is None:
            reading["required_unread"] = True
        if project.name != "ameesh":
            return declared_inconclusive(project, sha, reading)
        suite = suite_reading(project, sha)
        run = _suite_attempt(suite)
        aggregate_ok = run is not None and _aggregate_success(run)
        # These workflows are reclassified job by job below, including the
        # separate macOS suite (#3198). Its unfinished rollup must not block
        # a successful tests aggregate; a job FAILURE still blocks below.
        managed = {"tests", "paquet", "macos"}
        # #3530 : un check « tests (flux) » double le job de la part ; ses
        # non concluants ne se consignent pas deux fois. Un flux **négatif**
        # reste une preuve (le publisher peut avoir écrit `fin=echec` avant
        # que le job ne soit annulé) : il n'est jamais filtré.
        negative = [name for name in reading.get("negative", ())
                    if name not in managed]
        pending = [name for name in reading.get("pending", ())
                   if name not in managed and not _is_flow_check(name)]
        inconclusive = [name for name in reading.get("inconclusive", ())
                        if name not in managed and not _is_flow_check(name)]
        # B3 d'impl-04 (#3186) : le filtre vise les rollups reclassés job par
        # job, pas un check requis rouge — celui d'une autre suite que la
        # tentative lue ci-dessous resterait sinon masqué.
        negative += [name for name in reading.get("required_negative", ())
                     if name not in negative]
        # #5627 : le run de chaque non concluant, pour un lot par run (et
        # non par check) ; un nom de workflow lu au rollup va à son dernier run.
        runs_of: dict = {}
        by_workflow: dict = {}
        for row in suite.get("runs", ()):
            workflow = row.get("workflow") or ""
            if workflow and (workflow not in by_workflow
                             or int(row["id"]) > int(by_workflow[workflow]["id"])):
                by_workflow[workflow] = row
        # #9894 : un workflow de mesure ou de maintenance (carte, disque CI)
        # dont le run retenu par le rollup (`events` de radar.commit_ci, la
        # dernière activité — jamais le plus grand identifiant, avis B
        # d'impl-11) a été lancé à la main ou par sa planification, hors des
        # requis et sans run `push` sur la tête : en cours, il ne retient pas
        # la release (§3, check facultatif en attente) et n'ouvre aucun lot ;
        # il reste nommé dans `manual_pending`. Un rouge garde sa classe ; un
        # workflow de la suite relancé à la main (run `push` sur la tête)
        # attend toujours ; un événement inconnu attend aussi.
        required_names = {str(value if isinstance(value, str) else value[0])
                          for value in (required or ())}
        pushed = {row.get("workflow") for row in suite.get("runs", ())
                  if row.get("event") == "push"}
        events = reading.get("events") or {}
        manual = {workflow for workflow, event in events.items()
                  if event in ("workflow_dispatch", "schedule")
                  and workflow not in pushed and workflow not in required_names}
        manual_pending = [name for name in pending if name in manual]
        pending = [name for name in pending if name not in manual]
        for name in inconclusive:
            if name in by_workflow:
                runs_of[name] = _run_ref(by_workflow[name])
        for attempt in _suite_runs(suite, run):
            for job in attempt["jobs"]:
                label = "%s (%s; %s)" % (
                    job["name"], job["conclusion"] or job["status"], attempt["url"])
                if _job_negative(job):
                    negative.append(label)
                elif _is_flow_check(job.get("name")):
                    # #3530 : doublon non concluant/en attente du job de la
                    # part, déjà lu ; jamais un second lot de correction.
                    continue
                elif _job_inconclusive(job):
                    inconclusive.append(label)
                    runs_of[label] = _run_ref(attempt)
        if not aggregate_ok:
            # Never silently reject an absent/cancelled aggregate with empty
            # diagnostic lists, and never let an older green redeem it.
            pending.append("suite complète : agrégat tests non validé%s" % (
                " (%s)" % run["url"] if run else " (tentative absente)"))
        # #3186 : un requis jamais conclu (`unconcluded`) reste une preuve
        # absente, même hors des workflows reclassés ici.
        acceptable = bool(aggregate_ok and not negative and not pending
                          and not reading.get("missing") and not reading.get("unconcluded"))
        return dict(reading, green=acceptable, acceptable=acceptable,
                    negative=negative, pending=pending, inconclusive=inconclusive,
                    inconclusive_runs=runs_of, manual_pending=manual_pending)
    except plan_github.GithubError as exc:
        raise TransientReleaseError("CI of %s unreadable: %s" % (sha[:12], exc)) from exc


#: #10265 : le titre d'annotation par lequel un job déclare lui-même son
#: échec non concluant (`::warning title=inconclusive::…` avant de sortir en
#: erreur : historique shallow, identifiant absent). GitHub ne rend qu'une
#: conclusion `failure` ; un code de sortie seul ne se lit pas sans ambiguïté
#: (`tsc` sort en 2 sur une erreur de type), la déclaration vient du check.
INCONCLUSIVE_ANNOTATION = "inconclusive"


def _job_declares_inconclusive(gh, slug: str, job: dict) -> bool:
    """#10265 : le job échoué porte l'annotation déclarée. Le check run se lit
    par le `check_run_url` du job, validé contre le dépôt (comme `ci_disk`) :
    l'identifiant du job n'est pas celui du check run (B d'ameesh-dev3)."""
    match = re.fullmatch(r"https://api\.github\.com/repos/%s/check-runs/(\d+)" % re.escape(slug),
                         str(job.get("check_run_url") or ""))
    if not match:
        return False
    notes = plan_github._json(gh, ["api", "repos/%s/check-runs/%s/annotations?per_page=100"
                                   % (slug, match.group(1))])
    if not isinstance(notes, list):
        raise plan_github.GithubError("check run %s: unreadable annotations" % match.group(1))
    return any(isinstance(note, dict)
               and str(note.get("title") or "").strip().lower() == INCONCLUSIVE_ANNOTATION
               for note in notes)


#: #10265 (B cx2 #251844): job conclusions that need no declaration; any
#: other (failure, timed_out, cancelled, action_required…) must declare it.
_PASSING_JOB = ("success", "skipped", "neutral")
#: bound of the job pages read for one run (100 jobs a page)
_JOB_PAGES = 20


def _run_jobs_all(gh, slug: str, run_id: int) -> list:
    """#10265 (B cx2 #251844): every job of the run, all pages read.

    A failed job on a later page must never be missed: the pages are read
    until `total_count` jobs are seen; a short, inconsistent or over-long
    listing is an unreadable CI (transient), never a partial verdict."""
    jobs, total = [], None
    for page in range(1, _JOB_PAGES + 1):
        data = plan_github._json(gh, ["api", "repos/%s/actions/runs/%d/jobs?per_page=100&page=%d"
                                      % (slug, run_id, page)])
        rows = (data or {}).get("jobs") if isinstance(data, dict) else None
        count = data.get("total_count") if isinstance(data, dict) else None
        if not isinstance(rows, list) or type(count) is not int \
                or not all(isinstance(job, dict) for job in rows):
            raise plan_github.GithubError("run %d: unreadable jobs" % run_id)
        if total is None:
            total = count
        elif count != total:
            raise plan_github.GithubError("run %d: jobs changed while read" % run_id)
        jobs += rows
        if len(jobs) >= total:
            break
        if not rows:
            raise plan_github.GithubError("run %d: %d of %d jobs read"
                                          % (run_id, len(jobs), total))
    if total is None or len(jobs) != total:
        raise plan_github.GithubError("run %d: %d of %s jobs read"
                                      % (run_id, len(jobs), total))
    return jobs


def declared_inconclusive(project: "ProjectRelease", sha: str, reading: dict) -> dict:
    """#10265 (canon §3) : un workflow rouge dont chaque job échoué déclare
    lui-même un résultat non concluant passe de `negative` à `inconclusive`.

    Cas : le Docs gate de Nexlink sort en 2 sur un historique shallow ; la
    coupe le prenait pour un rouge prouvé et retombait sur l'ancien vert. Un
    check requis rouge ou un échec sans la déclaration reste négatif ; une
    lecture ratée est passagère, comme celle de la CI."""
    negative = [name for name in reading.get("negative", ())
                if name not in (reading.get("required_negative") or ())]
    if not negative:
        return reading
    slug = github_slug(project)
    gh = plan_github.Gh()
    try:
        suite = radar.commit_suite(radar.Project(name=project.name, repo=project.repo,
                                                 target=project.target,
                                                 github=project.github), sha, gh=gh)
        declared = []
        for name in negative:
            runs = [run for run in suite.get("runs", ())
                    if run.get("workflow") == name and run.get("conclusion") == "failure"]
            if not runs:
                continue
            ok = True
            for run in runs:
                jobs = [job for job in _run_jobs_all(gh, slug, int(run["id"]))
                        if str(job.get("conclusion") or "").lower() not in _PASSING_JOB]
                if not jobs or not all(_job_declares_inconclusive(gh, slug, job)
                                       for job in jobs):
                    ok = False
                    break
            if ok:
                declared.append(name)
    except (plan_github.GithubError, KeyError, TypeError, ValueError) as exc:
        raise TransientReleaseError("CI of %s unreadable: %s" % (sha[:12], exc)) from exc
    if not declared:
        return reading
    out = dict(reading)
    out["negative"] = [name for name in reading["negative"] if name not in declared]
    out["failed"] = [name for name in reading.get("failed", ()) if name not in declared]
    out["inconclusive"] = sorted(set(reading.get("inconclusive", ())) | set(declared))
    out["declared_inconclusive"] = sorted(declared)
    out["acceptable"] = bool(reading.get("runs") and not reading.get("pending")
                             and not out["negative"] and not reading.get("missing")
                             and not reading.get("unconcluded"))
    return out


def _run_ref(run: dict) -> dict:
    """#5627 : le run d'un non concluant, tel que le lot de correction le cite."""
    return {"id": int(run["id"]), "url": run.get("url") or "",
            "workflow": run.get("workflow") or "", "conclusion": run.get("conclusion") or ""}


def suite_reading(project: "ProjectRelease", sha: str) -> dict:
    """The runs and jobs of the exact head (#2692); a failed read is transient."""
    target = radar.Project(name=project.name, repo=project.repo, target=project.target,
                           github=project.github)
    try:
        suite = radar.commit_suite(target, sha)
        # Reuse the host's declared full-suite tolerances (#566), rather
        # than inferring continue-on-error from a green workflow rollup.
        # #3535 : le check du flux L161c double le job de sa part ; son nom
        # porte `tests (flux) ` — retiré avant le match, comme le préfixe
        # d'appel du portier, pour qu'une part tolérée ne rougisse pas la
        # tête par son flux.
        for run in suite.get("runs", ()):
            if run.get("workflow") not in ("tests", "paquet"):
                continue
            for job in run["jobs"]:
                name = _bare_job_name(job["name"])
                job["tolerated"] = any(radar._job_matches(pattern, name)
                                       for pattern in project.suite_tolerated)
        return suite
    except plan_github.GithubError as exc:
        raise TransientReleaseError("CI jobs of %s unreadable: %s" % (sha[:12], exc)) from exc


def _release_commit(repo: str, sha: str) -> bool:
    """A `[skip ci]` release commit inherits its first parent's CI state."""
    message = _git(repo, "log", "-1", "--format=%B", sha).stdout or ""
    return "[skip ci]" in message and ("ameesh-release:" in message
                                       or message.lstrip().startswith("release:"))


def _landing_release(repo: str, sha: str) -> bool:
    """A release landing merge M = merge(main, V), with two parents."""
    message = _git(repo, "log", "-1", "--format=%B", sha).stdout or ""
    if "ameesh-release:" not in message or not message.lstrip().startswith("release:"):
        return False
    parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).stdout.split()
    return len(parents) == 3


def reading_is_green(reading: dict) -> bool:
    """#3085 : la tête est verte pour la release quand elle l'est strictement,
    ou quand chaque check a conclu sans qu'aucun ne soit négatif.

    Un job sauté, annulé pour quota ou une panne de démarrage ne démontre pas
    un défaut : il se consigne (le plan le cite et un lot de correction
    s'ouvre) et ne retient pas la release. Un check encore en cours, un rouge
    prouvé, un préfixe requis absent ou une tête sans aucun check ne sont
    jamais verts (`acceptable` est alors faux). Une lecture sans clé
    `acceptable` garde l'ancien sens strict.

    #3186 (décision owner #128512) : un run terminé sans avoir conclu
    lui-même (`unconcluded` : annulé, expiré, démarrage raté) est une preuve
    absente, pas un non concluant — `acceptable` est faux et la tête ne
    l'est pas ; `rerun_head` relance ce run une fois."""
    if reading.get("green"):
        return True
    if "acceptable" in reading:
        return bool(reading.get("acceptable"))
    return False


def ci_state_text(reading: dict | None) -> str:
    """#3641 : l'état réel de la CI de la tête, pour les rapports de coupe.

    #2692 ne laissait hériter qu'une tête **en cours** ; #3633 étend
    l'héritage d'arbre à une tête rouge, annulée ou absente. Le rapport ne
    peut donc plus écrire « en cours » par défaut : il nomme ce qui a été lu,
    et la preuve d'arbre reste citée à part.
    """
    if not reading:
        return "absente"
    if reading_is_green(reading):
        return "verte"
    if reading.get("negative") or reading.get("required_negative"):
        return "rouge"
    if reading.get("pending"):
        return "en cours"
    if reading.get("unconcluded"):
        return "non conclue"
    if reading.get("missing"):
        return "absente"
    if reading.get("inconclusive"):
        return "non concluante"
    if reading.get("failed"):
        return "rouge"
    if not reading.get("runs", 1):
        return "absente"
    return "non verte"


def commit_is_green(repo: str, project: "ProjectRelease", sha: str,
                    reading: dict | None = None) -> bool:
    """The exact commit is green; a non-green release commit inherits its chain.

    The exact CI reading always wins, including on a landing merge M: content
    re-validated green on M is green (B1). Only a commit whose exact CI is not
    green may inherit, and a landing merge never inherits: its first parent is
    the red main, its published green content is found through the tag
    (last_green). The chain is followed iteratively through `[skip ci]` release
    commits, with no fixed depth: a long series of red-landing releases must
    stay green as a chain.

    #3085 : une lecture `acceptable` (tous les checks ont conclu, aucun
    négatif) vaut le vert ; voir `reading_is_green`.
    """
    seen = set()
    current = sha
    first = True
    while current and current not in seen:
        seen.add(current)
        current_reading = reading if first else None
        first = False
        current_reading = (ci_reading(project, current)
                           if current_reading is None else current_reading)
        if reading_is_green(current_reading):
            return True
        if _landing_release(repo, current):
            return False
        if not _release_commit(repo, current):
            return False
        parent = _git(repo, "rev-parse", "--verify", "%s^1" % current)
        if parent.returncode:
            return False
        current = (parent.stdout or "").strip()
    return False


def _latest_green_tag(repo: str, head: str, project: "ProjectRelease") -> str | None:
    """The highest reachable release tag whose first parent is green."""
    latest = latest_tag(repo, head)
    if not latest or not _release_commit(repo, latest["commit"]):
        return None
    if not is_ancestor(repo, latest["commit"], head):
        return None
    parent = _git(repo, "rev-parse", "--verify", "%s^1" % latest["commit"])
    if parent.returncode:
        return None
    if commit_is_green(repo, project, (parent.stdout or "").strip()):
        return latest["commit"]
    return None


def _release_on_green_tree(repo: str, project: "ProjectRelease", candidates, reference):
    """#3641 : la plus récente release dont le parent porte une preuve d'arbre.

    Une coupe sur une tête rouge à arbre vert crée V sur M (`[skip ci]`) ; la
    coupe suivante doit repartir de V, déjà taguée, et non du vert antérieur
    B (sinon `staging_pending.regressions(B)` retient le paquet suivant et le
    tag existe déjà). On rejoue la preuve d'arbre sur le parent M de V contre
    la référence verte B : mêmes gardes de contenu que #2692/#3633. Rend le
    candidat `(release, parent, lecture du parent, lecture de la release)`, ou
    None."""
    if not reference:
        return None
    for candidate in candidates:
        release, merge, reading, _own = candidate
        if tree_green(repo, project, merge, reference, reading=reading) is not None:
            return candidate
    return None


def last_green(repo: str, head: str, project: "ProjectRelease", limit: int = 100,
               *, evidence: dict | None = None) -> str | None:
    """The green content of the history, without a release-chain cap.

    A red landing merge `M = merge(main, V)` names the published green content
    as its second parent; the latest release tag is then the base (B1). A
    landing merge whose own CI is green is the green content itself, also for
    a red child of it. A landing merge is recognised directly, so any number of
    successive red cutoffs works. Without a landing merge, only a truly green
    first-parent commit is accepted; if none is found the caller refuses (N5).

    #3641 : un commit de release `V` posé sur une tête rouge dont l'arbre est
    celui d'une tête de paquet verte (#3633) est le vert le plus récent. Son
    propre CI est absente (`[skip ci]`) et son parent M est rouge ; sans cette
    reconnaissance, la coupe suivante sautait V et repartait de B.

    `evidence` reçoit la lecture du vert retenu et, quand c'est une release sur
    arbre vert, `tree_reference` : le vert B dont la suite a prouvé l'arbre de
    M. La coupe part de V, mais la preuve de suite se rejoue contre B.
    """
    cursor = head
    candidates: list[tuple[str, str, dict, dict]] = []
    for _ in range(limit):
        reading = ci_reading(project, cursor)
        if commit_is_green(repo, project, cursor, reading=reading):
            chosen = _release_on_green_tree(repo, project, candidates, cursor)
            if chosen is not None:
                if evidence is not None:
                    evidence.update(chosen[3])
                    # #3641 : la référence de suite de `tree_green` est le
                    # vert qui a prouvé l'arbre de M, jamais la release V
                    # elle-même (sans suite) ; la coupe, elle, part de V.
                    evidence["tree_reference"] = cursor
                return chosen[0]
            if evidence is not None:
                evidence.update(reading)
            return cursor
        if _landing_release(repo, cursor):
            # Exact CI first: a re-validated landing is green content, never
            # an inheritance from its red first parent.
            reference = _latest_green_tag(repo, head, project)
            chosen = _release_on_green_tree(repo, project, candidates, reference)
            if chosen is not None:
                if evidence is not None:
                    evidence["tree_reference"] = reference
                return chosen[0]
            return reference
        if _release_commit(repo, cursor):
            parent = _git(repo, "rev-parse", "--verify", "%s^1" % cursor)
            if not parent.returncode:
                merge = (parent.stdout or "").strip()
                if merge and packet_head(repo, merge) is not None:
                    candidates.append(
                        (cursor, merge, ci_reading(project, merge), reading))
        parent = _git(repo, "rev-parse", "--verify", "%s^1" % cursor)
        if parent.returncode:
            break
        cursor = (parent.stdout or "").strip()
    return None


#: the bound of one `version-level.py level` run (#8455: a few dozen seconds
#: once its runs are memoized, 300 s before)
VERSION_LEVEL_TIMEOUT_S = 300.0


def version_floor(repo: str, since: str, target: str) -> tuple[str, str]:
    """The `version-level.py` floor of the range, or `unknown`."""
    script = os.path.join(repo, "scripts", "version-level.py")
    # The operator checkout can lag behind its fetched target. Use the
    # candidate's analyzer (including CLI refactor support), not that checkout.
    source = _git(repo, "show", "%s:scripts/version-level.py" % target)
    if source.returncode:
        return "unknown", "scripts/version-level.py absent at %s" % target
    try:
        launcher = ("import sys; __file__ = sys.argv.pop(1); "
                    "exec(compile(sys.stdin.read(), __file__, 'exec'))")
        proc = subprocess.run([sys.executable, "-c", launcher, script,
                               "level", since, target], input=source.stdout,
                              capture_output=True, text=True, cwd=repo,
                              timeout=VERSION_LEVEL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # #8455: said as such, not as a bare `unknown` level.
        return "unknown", "version-level.py: %d s timeout exceeded" % VERSION_LEVEL_TIMEOUT_S
    except OSError as exc:
        return "unknown", "version-level.py: %s" % exc
    if proc.returncode != 0:
        return "unknown", " ".join((proc.stderr or proc.stdout or "").split())[-300:]
    text = (proc.stdout or "").strip()
    head, _, why = text.partition(":")
    head = head.strip()
    if head not in ("major", "minor", "patch"):
        return "unknown", text[:300]
    return head, why.strip()


# --------------------------------------------------------------------------
# #9742: a subject that opens a major version (décision owner #242966 a)
# --------------------------------------------------------------------------

#: the scope clause the signed `go` option names: one exact version
MAJOR_SCOPE = "release-major:%s@%s"
MAJOR_GO_OPTION = "go"
MAJOR_HOLD_OPTION = "hold"


class MajorGoPending(ReleaseError):
    """The cutoff carries a lot of a major subject: it waits for the go."""


#: #9836: the gesture that puts a subject's major floor in the registry
MAJOR_DECLARE = "ameesh work subject major %s --major %d --lot %d --app %s"


def major_floors(db, project: "ProjectRelease") -> tuple:
    """#9836: the project's major floors, `((slug, major, lot), ...)`, read in
    the registry (`work_subjects.major`, 0646) by whichever host runs the
    cutoff — never from that host's configuration alone.

    A `major_subjects` entry of the host configuration must be in the
    registry, same major and lot: otherwise the cutoff refuses, loudly,
    naming the gesture (the 05/12 cutoff ran on a host without the key and
    1.88.0/1.89.0 shipped in 1.x). Without a registry (`db is None`, a test
    or a preview), only the configuration is known.
    """
    configured = tuple(project.major_subjects)
    if db is None:
        return configured
    registry = {str(row["slug"]): (str(row["slug"]), int(row["major"]), int(row["major_lot"]))
                for row in storage.of(db).work.major_subjects(project=project.name)}
    for slug, major, lot in configured:
        declared = registry.get(slug)
        if declared is None:
            raise ReleaseError(
                "release.projects.%s.major_subjects.%s is only in this host's "
                "configuration: the other release hosts would cut %s without its "
                "floor; declare it in the registry (%s): no release"
                % (project.name, slug, project.name,
                   MAJOR_DECLARE % (slug, major, lot, project.name)))
        if declared != (slug, major, lot):
            raise ReleaseError(
                "subject %s: the host configuration says %d.0.0 on lot #%d, the "
                "registry %d.0.0 on lot #%d: no release"
                % (slug, major, lot, declared[1], declared[2]))
    return tuple(registry[slug] for slug in sorted(registry))


def unsettled_subjects(db, project: "ProjectRelease", lots, unsettled) -> None:
    """#9836: refuse the cutoff when its range carries a lot of an
    `unsettled` subject (`major_unsettled`: created before 0646, its major
    floor neither declared in the registry nor settled with `--none`).

    Between the deployment of 0646 and the declaration gesture, such a floor
    may still live only in one host's configuration: a host without the key
    would cut 1.x (the 05/12 incident). The refusal is the registry's, so it
    holds on every host that can take the release lease.
    """
    carried = {int(lot) for lot in lots}
    work_store = storage.of(db).work
    held = []
    for row in unsettled:
        hit = sorted(carried & {int(item["id"]) for item in
                                work_store.subject_items(subject_id=int(row["id"]))})
        if hit:
            held.append("%s (%s)" % (row["slug"], ", ".join("#%d" % n for n in hit)))
    if held:
        raise ReleaseError(
            "subject(s) %s carry lots in the range but their major floor is not "
            "settled in the registry (created before 0646): declare it (%s) or "
            "settle it without one (ameesh work subject major <subject> --none "
            "--app %s): no release"
            % ("; ".join(held),
               "ameesh work subject major <subject> --major N --lot L --app %s"
               % project.name, project.name))


def subject_major(db, project: "ProjectRelease", lots, previous_version: str,
                  majors=None) -> dict | None:
    """The first subject with a major floor (`major_floors`) with a lot in the
    range, if its major is not released yet: `{"slug", "major", "lot",
    "lots", "reason"}`.

    A subject whose major is already the previous tag's (2.x after 2.0.0)
    raises nothing: its remaining lots arrive in 2.x.
    """
    if majors is None:
        majors = major_floors(db, project)
    released = version_tuple(previous_version)[0]
    open_majors = [row for row in majors if row[1] > released]
    if not open_majors or not lots:
        # 2.x after 2.0.0: the subject's remaining lots need no registry.
        return None
    if db is None:
        raise ReleaseError("major_subjects configured but no registry to read the "
                           "subjects: no release")
    carried = {int(lot) for lot in lots}
    work_store = storage.of(db).work
    for slug, major, anchor in open_majors:
        if major != released + 1:
            raise ReleaseError("subject %s opens %d.0.0, not the next major after %s"
                               % (slug, major, previous_version))
        rows = work_store.subjects(project=project.name, slug=slug)
        if not rows:
            raise ReleaseError("major subject %s is not a subject of %s"
                               % (slug, project.name))
        members = {int(row["id"]) for row in
                   work_store.subject_items(subject_id=int(rows[0]["id"]))}
        hit = sorted(carried & members)
        if hit:
            return {"slug": slug, "major": major, "lot": anchor, "lots": hit,
                    "reason": "subject %s: lot(s) %s in the range force %d.0.0"
                              % (slug, ", ".join("#%d" % n for n in hit), major)}
    return None


def major_go_view(db, project: "ProjectRelease", version: str, decision_id) -> int:
    """Check one signed owner go for `version`; its id, else ReleaseError.

    Answered, current, signed, option `go`, and the signed label of that
    option names `release-major:<project>@<version>` (the options are part
    of the signed document, as `stable_channel.check_first_decision`).
    """
    from . import decisions
    scope = MAJOR_SCOPE % (project.name, version)
    view = decisions.get(db, int(decision_id))
    if view is None:
        raise ReleaseError("decision #%s not found" % decision_id)
    answer = view.get("answer") or {}
    if view.get("state") != "answered" or answer.get("option") != MAJOR_GO_OPTION:
        raise ReleaseError("decision #%s does not answer %r" % (decision_id, MAJOR_GO_OPTION))
    if view.get("project") != project.name:
        raise ReleaseError("decision #%s is for project %s"
                           % (decision_id, view.get("project")))
    labels = [str(o.get("label") or "") for o in view.get("options") or ()
              if isinstance(o, dict) and o.get("key") == MAJOR_GO_OPTION]
    if len(labels) != 1 or scope not in labels[0].split():
        raise ReleaseError("decision #%s: its signed %r option does not name %s"
                           % (decision_id, MAJOR_GO_OPTION, scope))
    try:
        decisions.require_current(db, view)
    except decisions.DecisionError as exc:
        raise ReleaseError("decision #%s: %s" % (decision_id, exc)) from exc
    ok, why = decisions.verify_proof(db, view)
    if not ok:
        raise ReleaseError("decision #%s: owner go without a valid proof: %s"
                           % (decision_id, why))
    return int(decision_id)


def _names_scope(view: dict, scope: str) -> bool:
    return any(isinstance(o, dict) and o.get("key") == MAJOR_GO_OPTION
               and scope in str(o.get("label") or "").split()
               for o in view.get("options") or ())


#: a refused or held go is asked again after this delay (half a 12 h cutoff
#: period: the next cutoff asks, the ticks of the same window do not)
MAJOR_ASK_AGAIN_S = 6 * 3600
#: #9861: open and recent closed requests read to find a go filed away from
#: the subject's anchor lot (the anchor was delivered meanwhile)
MAJOR_SCAN = 500


def _major_views(db, subject: dict, scope: str) -> list[dict]:
    """#9861: every request naming `scope`, on the anchor lot or elsewhere.

    A go asked on a substitute lot (anchor delivered, 05/12: #9742) or filed
    by hand on another lot (#9860) is found by its signed scope, so a tick
    never files a second request next to a pending one.
    """
    from . import decisions
    store = storage.of(db).decisions
    rows = list(store.for_work_item(str(subject["lot"])))
    rows += list(store.pending(limit=MAJOR_SCAN)) + list(store.history(limit=MAJOR_SCAN))
    views, seen = [], set()
    for row in rows:
        view = decisions.view_of(row)
        if int(view["id"]) in seen or not _names_scope(view, scope):
            continue
        seen.add(int(view["id"]))
        views.append(view)
    return views


def _major_request_lot(db, project: "ProjectRelease", subject: dict,
                       version: str) -> dict:
    """#9861: where the go request is filed: the anchor lot while it is open,
    otherwise a new decision lot under it (a delivered or closed lot takes no
    request: "nothing to link")."""
    anchor = work.get(db, int(subject["lot"]))
    if anchor is not None and anchor["state"] not in work.MERGED_STATES \
            and anchor["state"] != "closed":
        return {"lot": str(subject["lot"])}
    return {"new_lot": "Release %s %s : go owner signé (sujet %s, ancre #%s %s)"
                       % (project.name, version, subject["slug"], subject["lot"],
                          anchor["state"] if anchor else "absente"),
            "parent_lot": str(subject["lot"])}


def major_go(cfg, db, project: "ProjectRelease", subject: dict, version: str, *,
             ask: bool = True, now: float | None = None) -> int:
    """The signed go of `version`, read by its scope (anchor lot first); without
    one, the request is filed once (idempotent on the scope) and the cutoff
    waits (`MajorGoPending`). #9861: a delivered anchor gets the request on a
    new decision lot under it."""
    from . import decisions
    scope = MAJOR_SCOPE % (project.name, version)
    views = _major_views(db, subject, scope)
    refused = []
    for view in sorted(views, key=lambda v: -int(v["id"])):
        if view.get("state") != "answered":
            continue
        try:
            return major_go_view(db, project, version, view["id"])
        except ReleaseError as exc:
            refused.append(str(exc))
    pending = [view for view in views if view.get("state") == "pending"]
    if pending:
        raise MajorGoPending("%s %s waits for the owner's signed go (decision #%s, %s)"
                             % (project.name, version, pending[0]["id"], subject["reason"]))
    now = time.time() if now is None else now
    # A `hold` (or a refused go) is asked again at a later cutoff, never
    # twice for the same one: the tick runs several times in its window.
    recent = [view for view in views
              if now - float(view.get("closed_ts") or view.get("created_ts") or 0)
              < MAJOR_ASK_AGAIN_S]
    if recent:
        raise MajorGoPending("%s %s: no valid owner go yet (%s)"
                             % (project.name, version,
                                "; ".join(refused) or "request closed without a go"))
    if not ask:
        raise MajorGoPending("%s %s waits for the owner's signed go (%s)"
                             % (project.name, version, subject["reason"]))
    try:
        request = decisions.ask(
            cfg, db, requester=work.SYSTEM_SENDER,
            **_major_request_lot(db, project, subject, version),
            needs_signature=True, recommend=MAJOR_GO_OPTION,
            category="publication",
            why=("la première coupure qui porte un lot du sujet %s ouvre la majeure"
                 % subject["slug"]),
            question=("Coupure %s : elle porte %s. Publier %s (tag v%s, staging) ? "
                      "Sans go, la coupure attend ; les suivantes restent des %d.x."
                      % (project.name, subject["reason"], version, version, subject["major"])),
            options=["%s=publier %s %s" % (MAJOR_GO_OPTION, version, scope),
                     "%s=attendre la coupure suivante" % MAJOR_HOLD_OPTION])
    except decisions.DecisionError as exc:
        # e.g. the anchor lot is closed: said, never a crashed tick.
        raise MajorGoPending("%s %s waits for the owner's signed go; the request on "
                             "lot #%s was refused: %s"
                             % (project.name, version, subject["lot"], exc)) from exc
    raise MajorGoPending("%s %s waits for the owner's signed go (decision #%s requested, %s)"
                         % (project.name, version, request.get("id"), subject["reason"]))


# --------------------------------------------------------------------------
# notes generated from the merged packets
# --------------------------------------------------------------------------

_PACKAGE_HEADING = re.compile(r"^##+\s+(admissions?|composition|écart|ecart|exclu|retrait)",
                              re.I)
_TABLE_LOT = re.compile(r"^\|\s*#?(\d{1,7})\s*\|(.*)\|\s*$")
_BULLET_LOT = re.compile(r"^[-*]\s*#?(\d{1,7})\b(.*)$")
_EXCLUDED_HEADING = re.compile(r"^##+\s+.*(écart|ecart|exclu|retrait|report)", re.I)


def _clean(text: str, limit: int = 400) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _lots_in(text: str) -> list[int]:
    return [int(number) for number in _LOT_REF.findall(text)]


def _excluded_reason(reason: str) -> bool:
    """A row of the "Écartés" table that is not an exclusion after all."""
    import unicodedata
    lowered = unicodedata.normalize("NFKD", re.sub(r"[`*_]", "", reason.lower()))
    lowered = "".join(char for char in lowered if not unicodedata.combining(char))
    return not any(marker in lowered for marker in
                   ("non retire", "pas une omission", "bien compose",
                    "deja merged", "already merged", "deja fusionne"))


def _cells(line: str) -> list[str]:
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|")):
        return []
    return [cell.strip() for cell in stripped.strip("|").split("|")]


def parse_manifest(text: str) -> dict:
    """Included/excluded lots of a packet manifest (`reviews/integration-*.md`)."""
    included: set[int] = set()
    excluded: list[tuple[int, str]] = []
    section = ""
    for line in text.splitlines():
        if line.startswith("#"):
            section = line.lstrip("#").strip()
            continue
        stripped = line.strip()
        cells = _cells(stripped)
        if _EXCLUDED_HEADING.match("## " + section):
            if len(cells) >= 2:
                row_lots = _lots_in(cells[0])
                reason = _clean(cells[1])
                if row_lots and _excluded_reason(reason):
                    excluded.extend((lot, reason) for lot in row_lots)
                continue
            match = _BULLET_LOT.match(stripped)
            if match:
                row_lots = [int(match.group(1))] + _lots_in(match.group(2))
                reason = _clean(match.group(2).lstrip(" :—-"))
                if _excluded_reason(reason):
                    excluded.extend((lot, reason) for lot in row_lots)
            continue
        if section.lower().startswith("composition"):
            # | unité | lot(s) | source | commit | note |
            if len(cells) >= 2:
                included.update(_lots_in(cells[1]))
            continue
        # Admissions are prose; the Composition table names the lots
        # actually carried, without picking up lots cited in a note column.
    return {"included": sorted(included), "excluded": excluded}


def _manifest_for(repo: str, target: str, package: str) -> str:
    """The manifest path of a merged packet, read at the target commit."""
    name = package.split("/", 1)[-1]
    base = name if name.startswith("integration-") else "integration-" + name
    for candidate in ("reviews/%s.md" % base, "reviews/%s.md" % name):
        if _git(repo, "cat-file", "-e", "%s:%s" % (target, candidate)).returncode == 0:
            return candidate
    listing = _out(repo, "ls-tree", "-r", "--name-only", target, "reviews/")
    for path in listing.splitlines():
        if path.endswith(".md") and name in os.path.basename(path):
            return path
    return ""


def _manifest_text(repo: str, target: str, path: str) -> str:
    if not path:
        return ""
    proc = _git(repo, "show", "%s:%s" % (target, path))
    return proc.stdout or "" if proc.returncode == 0 else ""


@dataclasses.dataclass
class Packet:
    pr: int
    branch: str
    package: str
    units: list[int]
    manifest: str
    excluded: list[tuple[int, str]]
    note: str = ""


def _composition_cited_lots(message: str) -> set[int]:
    """Lots explicitly cited by a composition commit message.

    `ameesh-work:` trailers are the structured citation. A manual merge may
    only carry the conventional subject `composition : #N <sha>`: its leading
    `#N` refs cite the composed lots, never the note after `(` or an em dash
    (that is prose; #2813, #7560).
    """
    text = message or ""
    cited = {int(number) for number in _TRAILER.findall(text)}
    first = text.splitlines()[0] if text else ""
    match = re.match(r"^composition\s*:[ \t]*(.*)$", first, re.I)
    if match:
        header = re.split(r"[—–(]|\s+-\s+", match.group(1), maxsplit=1)[0]
        cited.update(int(number) for number in _LOT_REF.findall(header))
    return cited


def _member_composition_merge(repo: str, sha: str, units: set[int]) -> bool:
    """#11567: a forward composition merge of a member's correction.

    The commit must cite at least one composed lot (trailer or `composition :`
    header) and every cited lot must already be a unit of the receipt `units`.
    The merge prose never adds a lot: it only has to agree with the receipt.
    #11686: the correction may touch more than `tests/` (§11 bis review).
    """
    message = _git(repo, "log", "-1", "--format=%B", sha)
    if message.returncode != 0:
        return False
    cited = _composition_cited_lots(message.stdout or "")
    return bool(cited) and cited <= units


def _in_place_corrections(repo: str, ancestor: str, head: str,
                          units: set[int] | None = None) -> int:
    """Number of in-place corrections between an ancestor receipt and the
    delivered head, or 0 when the receipt cannot be carried to `head`.

    Plain commits citing no composition (neither an `ameesh-work:` trailer
    nor a `composition :` header), or (#11567) a forward composition merge of
    a lot already a unit of the receipt. #10700 accepted test-only
    corrections (§3); #11686: §11 bis lets the review correct the packet on
    the spot, `src/` included (v2.61.0).

    What proves an unmarked commit is a correction: a lot enters a packet
    only through a composition commit, and the composer always marks it
    (trailer or header, the same markers `_composition_cited_lots` reads).
    An unmarked commit can change the packet's content, never its units, so
    the receipted lots are still the ones delivered; the note counts such
    commits so the notes say the head moved past the receipt. A single-parent
    commit carrying either marker is a composition (a squashed or rebased
    one), even of a receipted lot: it moves a source head, so the receipt is
    no longer exact.
    """
    if not ancestor or not head or ancestor == head:
        return 0
    if _git(repo, "merge-base", "--is-ancestor", ancestor, head).returncode != 0:
        return 0
    commits = [line for line in _out(repo, "rev-list", "--reverse",
                                     "%s..%s" % (ancestor, head)).splitlines()
               if line.strip()]
    receipt_units = {int(unit) for unit in (units or ())}
    for sha in commits:
        parents = _out(repo, "rev-list", "--parents", "-n", "1", sha).split()
        if len(parents) == 3:
            if not _member_composition_merge(repo, sha, receipt_units):
                return 0
            continue
        if len(parents) != 2:
            return 0
        message = _git(repo, "log", "-1", "--format=%B", sha)
        if message.returncode != 0 or _composition_cited_lots(message.stdout or ""):
            return 0
    return len(commits)


def _ancestral_receipts(repo: str, head: str,
                        receipts: list[dict]) -> list[tuple[int, int, dict]]:
    """Ancestor receipts of `head`, nearest first."""
    candidates: list[tuple[int, int, dict]] = []
    for receipt in receipts:
        ancestor = str(receipt.get("head_sha") or "")
        if not ancestor or ancestor == head:
            continue
        if _git(repo, "merge-base", "--is-ancestor", ancestor, head).returncode != 0:
            continue
        count = _out(repo, "rev-list", "--count", "%s..%s" % (ancestor, head)).strip()
        try:
            distance = int(count)
        except ValueError:
            continue
        candidates.append((distance, int(receipt.get("id") or 0), receipt))
    return sorted(candidates, key=lambda row: (row[0], -row[1]))


def _inherited_receipt(repo: str, head: str,
                       ancestors: list[tuple[int, int, dict]]) -> tuple[dict | None, int]:
    """Nearest ancestor receipt whose composition still holds at `head`, and
    the number of in-place corrections since it."""
    for _distance, _ident, receipt in ancestors:
        units = {
            int(unit["work_item_id"])
            for unit in (receipt.get("payload") or {}).get("units") or ()
            if isinstance(unit, dict) and unit.get("work_item_id") is not None
        }
        corrections = _in_place_corrections(repo, str(receipt["head_sha"]), head, units)
        if corrections:
            return receipt, corrections
    return None, 0


def packets_between(repo: str, since: str, target: str, *, db=None,
                    target_branch: str | None = None,
                    repository: str = "") -> tuple[list[Packet], list[dict]]:
    """Packets and direct lot merges merged on the first-parent chain.

    ``target`` is the revision the range ends at (often a release commit);
    ``target_branch`` is the carrier's target as recorded in packet receipts.
    Passing a caller connection (``db``) reuses it for every packet instead of
    opening one per merge. #11019: a squash-merged packet is recognized by its
    PR number matched against the packet carriers known in the registry."""
    from . import packet_snapshot
    explicit_repository = str(repository or "").strip()
    slug = explicit_repository or packet_snapshot.repository_name(repo)
    snapshot_kwargs = ({"repository": explicit_repository}
                       if explicit_repository and db is not None else {})
    log = _out(repo, "log", "--first-parent", "--reverse", "--format=%H%x1f%s%x1f%b%x1e",
               "%s..%s" % (since, target))
    packets: list[Packet] = []
    direct: list[dict] = []
    vehicles: dict[int, dict] | None = None
    seen_packets: set = set()
    for record in log.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, subject, body = parts
        match = _PACKAGE_MERGE.match(subject)
        vehicle = None
        if not match:
            # A package merged outside the GitHub API still names its branch
            # in the merge subject (work merge-pr, incident vehicle).
            local = re.search(r"(integration/[^\s]+)", subject)
            if local and subject.startswith("Merge"):
                match = types.SimpleNamespace(group=lambda n, value=local: value)
                pr, branch = 0, local.group(1)
            else:
                match = None
                squash = _SQUASH_MERGE.search(subject)
                if squash and db is not None:
                    if vehicles is None:
                        vehicles = _packet_vehicles(db, slug)
                    number = int(squash.group(1))
                    vehicle = vehicles.get(number)
                    if vehicle and sha in (vehicle.get("merged_shas") or ()):
                        pr, branch = number, vehicle["branch"]
                    else:
                        vehicle = None
        if match or vehicle:
            if vehicle:
                key = (pr, branch)
                if key in seen_packets:
                    continue
                seen_packets.add(key)
                carrier_head = vehicle.get("head") or ""
            else:
                if isinstance(match, types.SimpleNamespace):
                    pr, branch = 0, match.group(1)
                else:
                    pr, branch = int(match.group(1)), match.group(2)
                key = (pr, branch) if pr else branch
                if key in seen_packets:
                    continue
                seen_packets.add(key)
                # A merge's second parent is the carrier head actually delivered.
                parent = _git(repo, "rev-parse", "--verify", sha + "^2")
                carrier_head = parent.stdout.strip() if parent.returncode == 0 else ""
            receipt = packet_snapshot.lookup(
                db=db, checkout=repo, head=carrier_head, branch=branch,
                target=target_branch, **snapshot_kwargs) \
                if carrier_head else None
            ancestors: list[tuple[int, int, dict]] = []
            corrections = 0
            if receipt is None and carrier_head:
                # #10700/#11686: an in-place correction pushed after the
                # receipted head keeps the exact composition, with no new
                # receipt at the corrected head. A receipt at the ancestor head proves it; an
                # exact receipt or manifest is still required, never merge prose.
                receipts = packet_snapshot.branch_receipts(
                    db=db, checkout=repo, branch=branch, target=target_branch,
                    **snapshot_kwargs)
                ancestors = _ancestral_receipts(repo, carrier_head, receipts)
                receipt, corrections = _inherited_receipt(repo, carrier_head, ancestors)
            note = ""
            if receipt:
                # #7560: exact composition is authoritative. Merge prose can
                # cite tooling lots (auto-merge #2813) that did not ship here.
                parsed = parse_manifest(receipt["payload"]["manifest"])
                units = sorted({unit["work_item_id"]
                                for unit in receipt["payload"]["units"]})
                manifest = "packet-snapshot:%d" % receipt["id"]
                if corrections:
                    note = ("%d in-place correction%s after the receipted head %s"
                            % (corrections, "" if corrections == 1 else "s",
                               str(receipt["head_sha"])[:12]))
            elif ancestors:
                # #10700: an ancestor receipt exists but the head moved by a
                # composition the receipt does not hold, with no exact receipt. A manifest left
                # in the tree may be stale; do not announce it as exact.
                units = []
                manifest = ""
                parsed = {"included": [], "excluded": []}
                note = ("exact composition missing at head %s "
                        "(delta since receipt composes another unit)"
                        % carrier_head[:12])
            else:
                # Historical packets have no structured composition receipt:
                # their committed manifest is the only authority. Without one,
                # signal the missing exact composition; never turn merge prose
                # (auto-merge #2813) into delivered lots.
                manifest = _manifest_for(repo, sha, branch)
                parsed = parse_manifest(_manifest_text(repo, sha, manifest))
                if parsed["included"]:
                    units = sorted(parsed["included"])
                else:
                    units = []
                    note = ("exact composition missing at head %s"
                            % carrier_head[:12] if carrier_head else
                            "exact composition missing (carrier head unreadable)")
            packets.append(Packet(pr=pr, branch=branch, package=branch.split("/", 1)[-1],
                                  units=units, manifest=manifest,
                                  excluded=parsed["excluded"], note=note))
            continue
        match = _PR_MERGE.match(subject)
        if not match:
            continue
        pr, branch = int(match.group(1)), match.group(2)
        lots = sorted({int(n) for n in _LOT_BRANCH.findall(branch)}
                      | {int(n) for n in _TRAILER.findall(body)})
        if lots:
            direct.append({"pr": pr, "branch": branch, "lots": lots,
                           "subject": subject, "sha": sha})
    return packets, direct


def lots_between(repo: str, since: str, target: str, *, db=None,
                 target_branch: str | None = None,
                 repository: str = "") -> list[int]:
    """#9699: the lots a release carries, read from the first-parent chain.

    Packets and direct merges as in the notes, plus the lots of the commits
    the integration train composes itself (``Integration train`` subject,
    ``ameesh-work:`` trailers, see ``train_git``): a project whose packets
    land as train commits, not as GitHub PR merges, would otherwise carry
    no lot at all.
    """
    kwargs = {"db": db, "target_branch": target_branch}
    if repository:
        kwargs["repository"] = repository
    packets, direct = packets_between(repo, since, target, **kwargs)
    lots = {lot for packet in packets for lot in packet.units}
    lots.update(lot for row in direct for lot in row["lots"])
    log = _out(repo, "log", "--first-parent", "--format=%s%x1f%b%x1e",
               "%s..%s" % (since, target))
    for record in log.split("\x1e"):
        subject, _sep, body = record.strip("\n").partition("\x1f")
        if subject.strip() == TRAIN_SUBJECT:
            lots.update(int(n) for n in _TRAILER.findall(body))
    return sorted(lots)


def migrations_between(repo: str, since: str, target: str) -> list[str]:
    names = _out(repo, "diff", "--name-only", "%s..%s" % (since, target),
                 "--", "src/ameesh/migrations")
    return sorted({os.path.basename(name) for name in names.splitlines()
                   if name.endswith(".sql")
                   and os.path.dirname(name) == "src/ameesh/migrations"})


def staging_migration_guard(project_name: str, repo: str, sha: str, paths,
                            *, cfg=None, db=None, allow_deferrals=False) -> dict:
    """Blocking staging-migration guard on a frozen candidate tree (#11044).

    Evaluates the single applicator guard, `staging_migrations
    .check_inventory` (the function `ameesh staging-migrations` and the
    ameesh staging preflight call), on the exact frozen paths: declarations
    in `.ameesh/staging-migrations.json`, file sums, frozen restores, trigger
    fields and signed owner decisions (`approved_sha256` included). A decision
    still pending is not answered and therefore refused by the same guard.
    A refusal raises `ReleaseError` naming every refused migration and the
    missing declaration, restore, proof or decision; a proof-store outage
    raises `TransientReleaseError` so nothing is tagged without a verdict.
    """
    if not paths:
        return {"schema": "ameesh-staging-migration-check/1", "sha": sha,
                "allowed": True, "files": []}
    from . import staging_migrations
    from .db import DbError
    try:
        report = staging_migrations.check_inventory(
            repo, sha, project_name, list(paths), cfg=cfg, connection=db,
            **({"allow_deferrals": True} if allow_deferrals else {}))
    except (staging_migrations.Refused, UnicodeError) as exc:
        raise ReleaseError("staging migrations refused before tag: %s" % exc) from exc
    except DbError as exc:
        raise TransientReleaseError(
            "staging migration proof store unreadable: %s" % exc) from exc
    if not report.get("allowed"):
        details = []
        for row in report.get("files") or []:
            if isinstance(row, dict) and row.get("allowed") is False:
                path = row.get("path") or "migration"
                reason = row.get("reason") or row.get("classification") or "refused"
                reason = str(reason)
                details.append(reason if reason.startswith(path) or path == "migration"
                               else "%s: %s" % (path, reason))
        raise ReleaseError("staging migrations refused before tag: "
                           + ("; ".join(details) or "inventory refused"))
    return report


def generate_notes(*, project: "ProjectRelease", repo: str, since: str, target: str,
                   version: str, cutoff_label: str, cutoff_at: float, rules,
                   previous: dict | None, floor: str, floor_reason: str,
                   packets: list[Packet], direct: list[dict], migrations: list[str],
                   runs: list[str] | None = None,
                   version_bump: str = "level") -> tuple[str, list[int], list[tuple[int, str]]]:
    """The markdown notes of a release, generated from the merged packets.

    #9953: reasons and lines copied from the registry go through the client
    privacy guard of `target` (a reason citing a client is masked)."""
    public = client_privacy.PublicText.at(repo, target)
    included: set[int] = set()
    excluded: list[tuple[int, str]] = []
    for packet in packets:
        included.update(packet.units)
        excluded.extend(packet.excluded)
    for row in direct:
        included.update(row["lots"])
    by_lot: dict[int, str] = {}
    for lot, reason in excluded:
        if lot in included:
            continue
        if lot not in by_lot or len(reason) > len(by_lot[lot]):
            by_lot[lot] = reason
    excluded = sorted(by_lot.items())
    previous_text = ("%s (%s)" % (previous["version"], previous["tag"])
                     if previous else "the initial release")
    date = cutoff_date(cutoff_at, rules)
    kind = "Release"
    if previous:
        old_version = version_tuple(previous["version"])
        new_version = version_tuple(version)
        if new_version[:2] == old_version[:2]:
            kind = "Patch release"
    lines = [
        "%s at the %s cut of %s (build/beta rhythm, canon §11 bis, "
        "hourly batches home#94). It brings %d packet%s (%d lot%s) "
        "and %d direct lot merge%s since %s, up to `%s`."
        % (kind, cutoff_label, date, len(packets), "" if len(packets) == 1 else "s",
           len(included), "" if len(included) == 1 else "s",
           len(direct), "" if len(direct) == 1 else "s", previous_text, target[:12]),
        "",
    ]
    if migrations:
        lines += ["Migrations: %s." % ", ".join("`%s`" % name for name in migrations), ""]
    if floor == "minor" and version_bump == "level":
        lines += ["**Version level** : the content since the previous tag is `minor` "
                  "(version-level.py: %s); the number above follows that floor."
                  % _clean(floor_reason, 500), ""]
    elif floor == "minor":
        lines += ["**Version level** : the content since the previous tag is `minor` "
                  "(version-level.py: %s). The number above is a patch chosen by an "
                  "explicit `version_bump=patch` override; the auditor can read this "
                  "note as the reason." % _clean(floor_reason, 500), ""]
    elif floor in ("major", "unknown"):
        lines += ["**Version level** : the content's floor is `%s` "
                  "(version-level.py: %s); no automatic release."
                  % (floor, _clean(floor_reason, 500)), ""]
    if packets:
        lines += ["**Packets**"]
        for packet in packets:
            lots = ", ".join("#%d" % lot for lot in packet.units) or "(units not named)"
            manifest = " — manifest `%s`" % packet.manifest if packet.manifest else ""
            label = " (PR #%d)" % packet.pr if packet.pr else ""
            note = getattr(packet, "note", "")
            note = " — %s" % note if note else ""
            lines.append("- %s%s: %s%s%s"
                         % (packet.package, label, lots, manifest, note))
        lines.append("")
    if direct:
        lines += ["**Direct lot merges**"]
        for row in direct:
            lines.append("- PR #%d (`%s`): %s"
                         % (row["pr"], row["branch"],
                            ", ".join("#%d" % lot for lot in row["lots"])))
        lines.append("")
    if included:
        lines += ["**Included lots**", ", ".join("#%d" % lot for lot in sorted(included)), ""]
    if excluded:
        lines += ["**Excluded at this cut** (from the merged packet manifests)",
                  "", "| lot | reason |", "|---|---|"]
        for lot, reason in excluded[:120]:
            if public.unreadable or public.cites(reason):
                reason = "reason masked (client name, #9953)"
            lines.append("| #%d | %s |" % (lot, _clean(reason).replace("|", "\\|")))
        lines.append("")
    if runs:
        lines += ["**Validation** : " + "; ".join(runs), ""]
    lines += [
        "**Release commit** : version and notes only, `[skip ci]`; the code is the "
        "green target head named above.",
        "",
    ]
    return public.lines("\n".join(lines)).rstrip() + "\n", sorted(included), excluded


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

def _staging_rights(project: str, raw) -> tuple:
    """#7372: parse the standing staging rights of a release project.

    Each entry is `{"gesture": "root", "beneficiary": "bureau",
    "host": …, "lot": 7372, "decision": <id>, "option": "a",
    "expires": "YYYY-MM-DD"}`. The lot is the signed scope of the decision.
    The decision is only a reference here; the guard re-reads it (answered,
    signed, not withdrawn or superseded) and checks the answered option, its
    project, and the signed grant's gesture, beneficiary, host and expiry
    against this entry before any use (#7372 B2). An invalid entry is refused
    at configuration time, never silently ignored.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ReleaseError("release.projects.%s.staging_rights: a list is required" % project)
    out = []
    for index, item in enumerate(raw):
        where = "release.projects.%s.staging_rights[%d]" % (project, index)
        if not isinstance(item, dict):
            raise ReleaseError("%s: an object is required" % where)
        unknown = set(item) - {"gesture", "beneficiary", "host", "lot",
                               "decision", "option", "expires"}
        if unknown:
            raise ReleaseError("%s: unknown key(s) %s" % (where, ", ".join(sorted(unknown))))
        gesture = item.get("gesture")
        if not isinstance(gesture, str) or not gesture.strip():
            raise ReleaseError("%s.gesture is required" % where)
        beneficiary = item.get("beneficiary")
        if not isinstance(beneficiary, str) or not beneficiary.strip():
            raise ReleaseError("%s.beneficiary is required" % where)
        host = item.get("host")
        if not isinstance(host, str) or not host.strip():
            raise ReleaseError("%s.host is required" % where)
        lot = item.get("lot")
        if not isinstance(lot, int) or isinstance(lot, bool) or lot <= 0:
            raise ReleaseError("%s.lot: a positive integer is required" % where)
        decision = item.get("decision")
        if (not isinstance(decision, int) or isinstance(decision, bool) or decision <= 0):
            raise ReleaseError("%s.decision: a positive integer is required" % where)
        option = item.get("option")
        if not isinstance(option, str) or not option.strip():
            raise ReleaseError("%s.option is required" % where)
        expires = item.get("expires")
        if not isinstance(expires, str):
            raise ReleaseError("%s.expires: an ISO date is required" % where)
        try:
            _dt.date.fromisoformat(expires)
        except ValueError as exc:
            raise ReleaseError("%s.expires: an ISO date is required (%s)" % (where, exc)) from exc
        out.append({"gesture": gesture.strip().lower(),
                    "beneficiary": beneficiary.strip().lower(),
                    "host": host.strip(), "lot": lot, "decision": decision,
                    "option": option.strip(), "expires": expires})
    return tuple(out)


#: Release models the core itself implements. Any other model must be
#: provided by an installed module through the Module interface (#7663); the
#: bare profile has no such module and refuses the model.
CORE_RELEASE_MODELS = ("semver",)


def release_provider(model):
    """The module provider of a release model, or ``None`` for the core.

    The core never imports a release implementation: the provider is the
    module object declared in ``RELEASE_MODELS`` and returned lazily by the
    registry. A non-core model with no installed provider is a configuration
    error, never a silent fallback to the semver engine."""
    if model in CORE_RELEASE_MODELS:
        return None
    from .modules import registry
    provider = registry.release_model(model)
    if provider is None:
        raise ReleaseError("release model %r is not provided by an installed module"
                           % (model,))
    return provider


def project_tag_prefix(project) -> str:
    """The tag prefix of the project's release model (#10669).

    The provider owns its tag convention (`release-` for Nexlink, none for
    the core semver engine); the cutoff fetch and the coverage observer read
    the same value, so no client convention is compiled in the core.
    """
    model = getattr(project, "model", "semver")
    provider = release_provider(model)
    if provider is None:
        return ""
    declare = getattr(provider, "tag_prefix", None)
    if not callable(declare):
        raise ReleaseError("release model %r does not declare its tag prefix" % model)
    prefix = declare()
    if not isinstance(prefix, str):
        raise ReleaseError("release model %r tag prefix must be a string" % model)
    return prefix


def default_report(cfg) -> str:
    """#7795 : le destinataire par défaut d'un rapport de release.

    Les humains déclarés à l'hôte (`humans`) d'abord, sinon le premier Member
    du canon par défaut : un nom de personne ne se compile pas dans le cœur.
    Un profil nu n'a aucun destinataire (chaîne vide)."""
    humans = [h.strip() for h in str(getattr(cfg, "humans", "") or "").split(",")
              if h.strip()]
    if humans:
        return humans[0]
    try:
        canons = canon_mod.load_configured(cfg)
    except Exception:  # noqa: BLE001 - un canon illisible ne nomme personne
        canons = []
    members = sorted(member.title for member in canons[0].members) if canons else []
    return members[0] if members else ""


_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _major_subjects(project: str, raw) -> tuple:
    """#9742: `{"<subject slug>": {"major": N, "lot": L}}` -> ((slug, N, L), ...).

    `major` is the version the subject's first lot opens (N.0.0); `lot` is the
    work item the signed go is asked and read on.
    """
    if raw in (None, {}):
        return ()
    if not isinstance(raw, dict):
        raise ReleaseError("release.projects.%s.major_subjects: an object is required"
                           % project)
    rows = []
    for slug, entry in sorted(raw.items(), key=lambda item: str(item[0])):
        where = "release.projects.%s.major_subjects.%s" % (project, slug)
        if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
            raise ReleaseError("%s: a subject slug is required" % where)
        if not isinstance(entry, dict) or set(entry) != {"major", "lot"}:
            raise ReleaseError("%s: {\"major\": N, \"lot\": L} expected" % where)
        major, lot = entry["major"], entry["lot"]
        if type(major) is not int or major < 1 or type(lot) is not int or lot < 1:
            raise ReleaseError("%s: major and lot are positive integers" % where)
        rows.append((slug, major, lot))
    return tuple(rows)


@dataclasses.dataclass(frozen=True)
class ProjectRelease:
    name: str
    repo: str
    target: str = "main"
    remote: str = "origin"
    staging: str = "deploy/mise-a-jour/staging.sh"
    staging_executor: str = ""
    report: str = ""
    github: str = ""
    window_s: float = WINDOW_S
    staging_timeout_s: float = STAGING_TIMEOUT_S
    lock_ttl_s: float = LOCK_TTL_S
    lock_wait_s: float = LOCK_WAIT_S
    version_bump: str = "level"
    suite_tolerated: tuple = ()
    model: str = "semver"
    #: #6020: Nexlink staging handed to this agent (the bureau): the cutoff
    #: tags and reports, the agent applies migrations and dispatches staging,
    #: then attests (`ameesh release attest`, #6020); no staging credential here.
    staging_handoff: str = ""
    attestation_timeout_s: float = ATTESTATION_TIMEOUT_S
    #: #7372: standing owner root rights of the bureau, per host. Each entry
    #: names the gesture, beneficiary, decision, approved option and expiry;
    #: the decision is re-read and its signed grant checked at each use
    #: (answered, signed, not withdrawn or superseded), so a revocation takes
    #: effect on the next pass, without a release. Nothing client-specific is
    #: compiled here: the gesture, beneficiary, host, lot, decision and date
    #: come from the configuration.
    staging_rights: tuple = ()
    #: #7666: this project publishes the weekly stable channel at the tick
    #: (`ameesh.stable_channel`); off by default, nothing client-specific here
    stable_channel: bool = False
    #: #9742 (décision owner #242966 a): subjects whose lots force a major
    #: floor, `(slug, major, anchor lot)`; nothing client-specific here, the
    #: slug, the major and the lot carrying the go come from the configuration.
    major_subjects: tuple = ()
    #: #7662: the staging sequence read from the canon Host cards. Empty on a
    #: bare profile (never a default host), filled by `with_staging_topology`
    #: where a canon is available.
    staging_topology: canon_mod.StagingTopology = dataclasses.field(
        default_factory=canon_mod.StagingTopology)

    @classmethod
    def from_config(cls, cfg, name: str, entry: dict) -> "ProjectRelease":
        if not isinstance(entry, dict):
            raise ReleaseError("release.projects.%s: an object is required" % name)
        unknown = set(entry) - {"repo", "target", "remote", "staging", "report",
                                "github", "window_s", "staging_timeout_s", "staging_executor",
                                "lock_ttl_s", "lock_wait_s", "version_bump", "model",
                                "staging_handoff", "attestation_timeout_s", "staging_rights",
                                "stable_channel", "major_subjects"}
        if unknown:
            raise ReleaseError("release.projects.%s: unknown key(s) %s"
                               % (name, ", ".join(sorted(unknown))))
        repo = entry.get("repo")
        if not isinstance(repo, str) or not repo.strip():
            raise ReleaseError("release.projects.%s.repo is required" % name)
        repo = os.path.abspath(os.path.expanduser(repo))
        target = entry.get("target", "main")
        if not isinstance(target, str) or not target.strip():
            raise ReleaseError("release.projects.%s.target is required" % name)
        report = entry.get("report")
        if report is None:
            report = default_report(cfg)
        model = entry.get("model", "semver")
        provider = release_provider(model)
        if provider is not None:
            validate = getattr(provider, "validate_project", None)
            if validate is not None:
                validate(name, entry, target)
        handoff = entry.get("staging_handoff", "")
        if handoff and (provider is None
                        or not getattr(provider, "SUPPORTS_HANDOFF", False)
                        or not isinstance(handoff, str)
                        or not config.NAME_RE.fullmatch(handoff)):
            raise ReleaseError("release.projects.%s.staging_handoff: an agent name, "
                               "a module release model with handoff only" % name)
        if handoff:
            # #6039 N4: canonicalize an alias as early as the configuration,
            # without the registry (which the tick reads before any tag).
            handoff = canonical_handoff(cfg, None, handoff)
        rights = _staging_rights(name, entry.get("staging_rights", []))
        majors = _major_subjects(name, entry.get("major_subjects", {}))
        if majors and model not in CORE_RELEASE_MODELS:
            raise ReleaseError("release.projects.%s.major_subjects: semver model only" % name)
        stable = entry.get("stable_channel", False)
        if not isinstance(stable, bool) or (stable and model not in CORE_RELEASE_MODELS):
            raise ReleaseError("release.projects.%s.stable_channel: a boolean, semver model only"
                               % name)
        elected_role = ((getattr(cfg, "release", None) or {}).get("role")
                        or (getattr(cfg, "packet_watch", None) or {}).get("role"))
        executor = entry.get("staging_executor")
        if (elected_role and model in CORE_RELEASE_MODELS
                and (not isinstance(executor, str) or not executor.strip())):
            raise ReleaseError("release.projects.%s.staging_executor is required under an "
                               "elected role: synchronous staging can restart its pilot" % name)
        bump = entry.get("version_bump", "level")
        if bump not in ("level", "patch"):
            raise ReleaseError("release.projects.%s.version_bump: level | patch" % name)
        def number(key, default):
            value = entry.get(key, default)
            try:
                value = float(value)
            except (TypeError, ValueError) as exc:
                raise ReleaseError("release.projects.%s.%s: a positive number is required"
                                   % (name, key)) from exc
            if not value > 0:
                raise ReleaseError("release.projects.%s.%s: a positive number is required"
                                   % (name, key))
            return value
        staging = str(entry.get("staging", "deploy/mise-a-jour/staging.sh"))
        if os.path.isabs(staging):
            raise ReleaseError("release.projects.%s.staging must be relative to repo" % name)
        suite_project = radar.settings_of(cfg).projects.get(name)
        tolerated = radar._suite_jobs_of(
            suite_project, ".github/workflows/tests.yml", "full_suite_tolerated") or ()
        return cls(
            name=name, repo=repo, target=target.strip(), remote=str(entry.get("remote", "origin")),
            staging=staging,
            staging_executor=str(entry.get("staging_executor") or ""),
            report=str(report), github=str(entry.get("github", "") or ""),
            window_s=number("window_s", WINDOW_S),
            staging_timeout_s=number("staging_timeout_s", STAGING_TIMEOUT_S),
            lock_ttl_s=number("lock_ttl_s", LOCK_TTL_S),
            lock_wait_s=number("lock_wait_s", LOCK_WAIT_S), version_bump=bump,
            suite_tolerated=tolerated, model=model, staging_handoff=handoff or "",
            staging_rights=rights, stable_channel=stable, major_subjects=majors,
            attestation_timeout_s=number("attestation_timeout_s", ATTESTATION_TIMEOUT_S))


def canonical_handoff(cfg, db, name: str) -> str:
    """#6039 N4: the canonical agent of `staging_handoff`.

    The configuration may spell an alias; the tick compares the attestation's
    bound author with this name and sends the report to it, so both must use
    the primary registry name. Without a database the canon's aliases are
    resolved best-effort (a listing must not fail on an unreadable canon);
    with the tick's database an unknown name is refused before any tag."""
    from . import registry
    from .agent_names import resolve
    from .db import DbError
    try:
        canonical = resolve(name, db=db, cfg=cfg,
                            operation="release.staging_handoff")
    except (canon_mod.CanonError, OSError):
        # The tick reads the canon again for its calendar; keep the spelling
        # here, and the registry check below still refuses an unknown name.
        canonical = name
    except ValueError as exc:
        raise ReleaseError("release.projects.staging_handoff: ambiguous agent %r: %s"
                           % (name, exc)) from exc
    except DbError as exc:
        raise TransientReleaseError("release staging_handoff unreadable: %s" % exc) from exc
    if db is not None and canonical:
        try:
            known = registry.get(db, canonical)
        except DbError as exc:
            raise TransientReleaseError("release staging_handoff unreadable: %s" % exc) from exc
        if known is None:
            # #9570 : une identité du canon momentanément absente du registre
            # (poste de son hôte éteint après un vidage) n'est pas un nom
            # inconnu : le lot d'attestation et le rapport l'attendent.
            from . import canon_sync
            declared = canon_sync.declared_identity(_configured_canons(cfg), canonical, db)
            if declared:
                return declared
            raise ReleaseError(
                "release.projects.staging_handoff: %r is not a registered agent; the "
                "attestation author and the report recipient must be one known agent"
                % name)
    return canonical


def _configured_canons(cfg) -> list:
    """The configured canons, or [] when unreadable (never raises)."""
    try:
        return canon_mod.load_configured(cfg) if cfg is not None else []
    except Exception:  # noqa: BLE001 - an unreadable canon declares nobody
        return []


def child_credentials(project) -> frozenset[str]:
    """Credentials needed by the selected release model's guarded child."""
    model = getattr(project, "model", "semver")
    if model in CORE_RELEASE_MODELS:
        return frozenset()
    return release_provider(model).child_credentials(project)


def projects(cfg) -> dict[str, ProjectRelease]:
    block = getattr(cfg, "release", None) or {}
    if not isinstance(block, dict):
        raise ReleaseError("release: an object is required")
    unknown = set(block) - {"host", "role", "projects", "default_project"}
    if unknown:
        raise ReleaseError("release: unknown key(s) %s" % ", ".join(sorted(unknown)))
    host = block.get("host")
    role = block.get("role")
    if role is not None and (not isinstance(role, str) or not role.strip()):
        raise ReleaseError("release.role: a non-empty role name is required")
    if not role and host and str(host) != cfg.host:
        return {}
    default = block.get("default_project")
    if default is not None and (not isinstance(default, str) or not default.strip()):
        raise ReleaseError("release.default_project: a non-empty project name is required")
    declared = block.get("projects") or {}
    if not isinstance(declared, dict):
        raise ReleaseError("release.projects: an object is required")
    return {name: ProjectRelease.from_config(cfg, name, entry)
            for name, entry in sorted(declared.items())}


def default_project(cfg) -> str:
    """The project a release command without ``--project`` works on (#7813).

    The host configuration must name it (``release.default_project``). A sole
    project under ``release.projects`` is deliberately not inferred: the old
    commands defaulted to one client project, and silently choosing the only
    project of the host could write that client's release for another one
    (#7813 B2). Without the explicit key, the caller passes ``--project``.
    """
    declared = projects(cfg)
    block = getattr(cfg, "release", None) or {}
    configured = block.get("default_project") if isinstance(block, dict) else None
    if configured is not None:
        configured = configured.strip()
        if configured not in declared:
            raise ReleaseError(
                "release.default_project %r is not declared under release.projects"
                % configured)
        return configured
    if not declared:
        raise ReleaseError("--project is required: release.projects declares no project "
                           "on this host")
    raise ReleaseError("--project is required: release.default_project is not set")


def staging_topology_of(cfg) -> canon_mod.StagingTopology:
    """#7662: the staging sequence declared by the canon's Host cards.

    Only the default canon (the mesh's, L42) declares it: another configured
    canon must not add hosts to the sequence. A missing or unreadable canon
    gives the empty sequence, never a fallback to a known host: the bare
    profile has no staging host at all. Callers that need to deploy refuse on
    an empty sequence (`run_staging`)."""
    try:
        canons = canon_mod.load_configured(cfg)
        return canon_mod.staging_topology(canons[:1])
    except Exception:  # noqa: BLE001 - an unreadable canon declares no host
        return canon_mod.StagingTopology()


def with_staging_topology(cfg, project: ProjectRelease) -> ProjectRelease:
    """The project carrying the canon's staging sequence (#7662).

    A configuration whose canon declares no host never wipes a sequence the
    project already carries (a caller may pass one explicitly, as the tests
    do); production projects start empty, so a bare canon stays bare."""
    topology = staging_topology_of(cfg)
    current = getattr(project, "staging_topology", None)
    if not topology.hosts and current is not None and current.hosts:
        return project
    return dataclasses.replace(project, staging_topology=topology)


# --------------------------------------------------------------------------
# mechanics / plan
# --------------------------------------------------------------------------

def compiled_rules(cfg, project: str):
    """The compiled mechanics of the applied canon; absent is a refusal."""
    canons = canon_mod.load_configured(cfg)
    if not canons:
        raise ReleaseError("no readable canon: the release calendar is unavailable")
    root = canons[0]
    source = next((src for src in root.sources if src.mode == "git" and src.commit), None)
    if source is None:
        raise ReleaseError("the canon is not a git source: the release calendar is unavailable")
    try:
        rules = mechanics.load(source.repo, source.commit, project)
    except mechanics.MechanicsAbsent as exc:
        raise ReleaseError("processus/mecanique.yaml is absent from the canon at %s "
                           "(the release calendar cannot be compiled)" % source.commit[:12]) from exc
    except mechanics.MechanicsError as exc:
        raise ReleaseError("the compiled canon mechanics are unusable: %s" % exc) from exc
    return rules, source


@dataclasses.dataclass
class Plan:
    project: ProjectRelease
    rules: object
    canon_commit: str
    cutoff_at: float
    cutoff_label: str
    head: str
    ci: dict
    green: bool
    last_green: str | None
    base: str
    current_version: str
    previous: dict | None
    version: str
    floor: str
    floor_reason: str
    packets: list[Packet]
    direct: list[dict]
    migrations: list[str]
    included: list[int]
    excluded: list[tuple[int, str]]
    notes: str
    # N4: the base carries the previous tag's exact tree, nothing to release.
    empty: bool = False
    #: #6152: the release version already naming the chosen base (a manual
    #: cutoff tagged it); the slot is skipped, no tag or branch is produced.
    skipped: str | None = None
    #: #6243: the frozen candidate `skipped` is empty — nothing to publish,
    #: no tag ever existed — not a base a release already names.
    skipped_empty: bool = False
    #: #2692: the target head's CI is not green (#3633: red, cancelled, absent
    #: or in progress), but its tree is the packet head's green content; the
    #: evidence (head, runs) or None.
    tree_green: dict | None = None
    #: #3291: this green candidate would discard content already active.
    kept_active: dict[str, str] = dataclasses.field(default_factory=dict)
    #: #9742: the signed owner decision that opened this major version.
    major_go: int | None = None
    #: #9742: a preview (`ask=False`) of a major still waiting for its go:
    #: why; `execute` never gets such a plan (it raises MajorGoPending).
    major_waiting: str | None = None


def same_tree(repo: str, left: str, right: str) -> bool:
    """Both commits carry the same tree (no content between them)."""
    trees = [_git(repo, "rev-parse", "--verify", "%s^{tree}" % ref) for ref in (left, right)]
    if any(tree.returncode for tree in trees):
        return False
    return trees[0].stdout.strip() == trees[1].stdout.strip()


def _packet_merge_head(repo: str, sha: str) -> str | None:
    """The head a package merge integrated, before any tree comparison.

    A package merge `M = merge(main, H)` names the packet branch's head as its
    second parent. Only the merge subject and the parent count are read here;
    `packet_head` then requires the same tree, `packet_release_head` a
    release-only delta (#8544).
    """
    subject = _out(repo, "log", "-1", "--format=%s", sha)
    if not _PACKAGE_MERGE.match(subject):
        return None
    parents = _out(repo, "rev-list", "--parents", "-n", "1", sha).split()
    return parents[2] if len(parents) == 3 else None


def packet_head(repo: str, sha: str) -> str | None:
    """The head a packet merge integrated, when the merge carries its tree.

    A packet merge `M = merge(main, H)` has the packet head as second parent
    (`H`). A conflict resolution makes M's tree differ from H's: the CI of H
    then proves nothing about the merged content and no proof is inherited
    (#2692). A fast-forward has no merge commit (and its exact CI is H's).
    """
    head = _packet_merge_head(repo, sha)
    return head if head is not None and same_tree(repo, sha, head) else None


def _clean_merge_tree(repo: str, target: str, head: str) -> str | None:
    """The tree of the clean merge of `head` into `target`, or None (#8544).

    `merge-tree --write-tree` writes the resulting tree object into a scratch
    store: the release clone's object database is left untouched (L230), as
    `verdict_carry` and `radar.trial_merge` do. The merge attributes are read
    from the target's tree, as a merge into that branch would read them.
    """
    objects = _out(repo, "rev-parse", "--path-format=absolute", "--git-path",
                   "objects")
    if not objects:
        return None
    scratch = tempfile.mkdtemp(prefix="ameesh-release-delta-")
    try:
        env = dict(os.environ, GIT_OBJECT_DIRECTORY=scratch,
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
        proc = _git(repo, "-c", "attr.tree=%s" % target, "merge-tree",
                    "--write-tree", "--no-messages", target, head, env=env)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if proc.returncode:
        return None
    tree = (proc.stdout or "").strip()
    return tree if re.fullmatch(r"[0-9a-f]{40}", tree) else None


def packet_release_head(repo: str, sha: str) -> str | None:
    """#8544: the PR head of a packet merge whose delta is only release content.

    A packet composed before a cutoff landing and merged onto it carries the
    landing's version and notes in its tree: `packet_head` refuses it (the
    trees differ) and its own push CI is still running, so the staging
    candidate used to fall back to the previous landing. The merged content is
    still the green PR head plus release metadata. That is proved, not
    assumed: every commit between the head and the merge must be a validated
    cutoff landing (message and content, manaty/home#173 — the same predicate
    the packet auto-merge uses), and the merge's tree must be exactly the
    clean merge of that landing and the tested head. A conflict resolution or
    an amended merge is therefore refused even when it only rewrites a file
    the landing also touched (B of ameesh-cx2, #8544).

    Read-only and incidental: the cutoff's own rule (`commit_is_green`,
    `last_green`, `tree_green`) is unchanged. Returns the head, or None.
    """
    head = _packet_merge_head(repo, sha)
    if head is None or same_tree(repo, sha, head):
        return None
    from . import packet_automerge
    listing = _git(repo, "rev-list", "--parents", "%s..%s" % (head, sha))
    if listing.returncode:
        return None
    found = False
    for line in (listing.stdout or "").splitlines():
        row = line.split()
        if not row or row[0] == sha:
            continue
        if len(row) < 2 or not packet_automerge._cutoff_commit(repo, row[0]):
            return None
        found = True
    parent = _out(repo, "rev-parse", "--verify", "%s^1" % sha)
    if not found or not re.fullmatch(r"[0-9a-f]{40}", parent):
        return None
    expected = _clean_merge_tree(repo, parent, head)
    own = _out(repo, "rev-parse", "--verify", "%s^{tree}" % sha)
    return head if expected and expected == own else None


def packet_release_green(repo: str, project: "ProjectRelease", sha: str) -> bool:
    """#8544: a packet merge whose only delta over its green PR head is release.

    The exact CI of the merge may still be running (a push run), but its code
    is the head's: the PR head's own CI proves it, and the delta is the
    validated release metadata of `packet_release_head`.
    """
    head = packet_release_head(repo, sha)
    return head is not None and commit_is_green(repo, project, head)


def _same_job(required: str, actual: str) -> bool:
    """A job the target ran, as the packet head names it.

    GitHub surfaces a reusable workflow's jobs under the caller job
    (`suite complète du paquet / …`) and the flow check runs under
    `tests (flux) …`: only those two known prefixes are accepted, so a
    similarly named unrelated job never stands in for a required one.
    """
    return actual == required or any(actual == prefix + required
                                     for prefix in _JOB_PREFIXES)


def _job_success(job: dict) -> bool:
    return job.get("status") == "completed" and job.get("conclusion") == "success"


def _job_waiting(job: dict) -> bool:
    """#3530 : un job encore en cours (`in_progress`, `queued`, …) attend ;
    ce n'est pas un résultat non concluant et il n'ouvre aucun lot avant la
    fin du run ou le délai du job."""
    return str(job.get("status") or "").strip().lower() != "completed"


def _job_inconclusive(job: dict) -> bool:
    """A job that neither succeeded nor was skipped by its `if:` (#3244).

    On every push to main, `version number`, `lecteurs de la doc` and
    `autre système de fichiers` are skipped by design: the aggregate decides
    whether they were due, so they are neither consigned nor reopened.
    #3530 : un job encore en cours attend ; il n'est pas consigné."""
    if _job_waiting(job):
        return False
    tolerated = job.get("tolerated", False)
    return not _job_success(job) and job.get("conclusion") != "skipped" and not tolerated


def _aggregate_success(run: dict) -> bool:
    """The stable aggregate certifies its dependencies, regardless of macOS."""
    aggregates = _aggregates(run)
    return bool(aggregates) and all(_job_success(job) for job in aggregates)


def _aggregates(run: dict) -> list[dict]:
    # tests.yml deliberately publishes a distinct context on manual runs.
    return [job for job in run.get("jobs", ())
            if job["name"] in ("tests", "tests (dispatch)",
                               "suite complète du paquet / tests")]


def _suite_attempt(suite: dict) -> dict | None:
    """Latest suite attempt, including failures, never an auxiliary run.

    A skipped tests run on ci-macos has no jobs. A coverage-only packet
    porter publishes no aggregate. Neither replaces the actual suite.
    An unfinished/aborted tests attempt still supersedes an older green,
    even if its aggregate has not been created yet.
    """
    runs = [run for run in suite.get("runs", ())
            if run.get("workflow") in ("tests", "paquet")
            and run.get("conclusion") != "skipped"
            and (run.get("workflow") == "tests"
                 or any(job["name"].startswith("suite complète du paquet / ")
                        for job in run.get("jobs", ())))]
    return max(runs, key=lambda row: int(row["id"]), default=None)


def _suite_runs(suite: dict, attempt: dict | None) -> list[dict]:
    """Latest jobs, plus failures not repaired by a newer job success.

    A cancelled or unfinished retry supplies no evidence that an earlier
    failure was fixed. Historical runs contribute only those failures,
    never successful jobs a newer suite omitted from its proof.
    """
    latest = {}
    for run in suite.get("runs", ()):
        if run.get("conclusion") == "skipped":
            continue
        workflow = run.get("workflow")
        if workflow not in latest or int(run["id"]) > int(latest[workflow]["id"]):
            latest[workflow] = run
    auxiliaries = [run for run in latest.values()
                   if run is not attempt and not _aggregates(run)
                   and (attempt is None or run.get("workflow") != attempt.get("workflow"))]
    selected = ([attempt] if attempt is not None else []) + auxiliaries

    def source(run, job):
        workflow, name = run.get("workflow"), job["name"]
        if workflow in ("tests", "paquet"):
            workflow = "tests"
            name = _bare_job_name(name)
            if name == "tests (dispatch)":
                name = "tests"
        return workflow, name

    repaired = set()
    for run in sorted(suite.get("runs", ()), key=lambda row: int(row["id"]), reverse=True):
        if run.get("conclusion") == "skipped":
            continue
        failures = [job for job in run.get("jobs", ())
                    if _job_negative(job) and source(run, job) not in repaired]
        if run not in selected and failures:
            selected.append(dict(run, jobs=failures))
        groups = {}
        for job in run.get("jobs", ()):
            groups.setdefault(source(run, job), []).append(job)
        repaired.update(key for key, jobs in groups.items() if all(_job_success(job) for job in jobs))
    return selected


def _job_negative(job: dict) -> bool:
    # A workflow's success never hides a failing required job. Only the
    # configured tolerance attested by suite_reading exempts a job.
    return job.get("conclusion") == "failure" and not job.get("tolerated", False)


def _full_suite_run(suite: dict) -> dict | None:
    """The run of a commit that carries the target's full suite.

    Use the same latest attempt as ci_reading: an older successful matrix
    cannot redeem a newer failed attempt. A run without a successful
    `tests` aggregate certifies nothing. The workflow
    itself may be unfinished or cancelled because of an optional job.
    """
    run = _suite_attempt(suite)
    if run is None or not _aggregate_success(run):
        return None
    if any(_job_negative(job) for evidence in _suite_runs(suite, run) for job in evidence["jobs"]):
        return None
    return run


def _suite_proof(reference: dict, candidate: dict) -> dict | None:
    """The candidate proves the target's full suite, job by job.

    Every job that ran green in the target's full-suite run must exist on the
    candidate under the same name (a caller/flow prefix is allowed). Its
    `tests` aggregate must complete successfully; other jobs may be non
    conclusive, but a non-tolerated FAILURE always blocks (#3244). The suite is re-read on
    the last green commit, so a packet that changes the job set (a workflow
    edit, a reduced matrix) inherits nothing: it needs its own green target CI. Returns
    `{reference_run, runs}` when the proof holds, else None.
    """
    reference_run = _full_suite_run(reference)
    if reference_run is None:
        return None
    # Only the jobs that actually ran prove the target's suite. A job skipped
    # on the target (a doc lane, a version lane) executed nothing: its absence
    # on the packet head is not a hole, and a tolerated failure certifies
    # nothing either.
    required = {}
    for job in reference_run["jobs"]:
        if job["conclusion"] == "success" and not job.get("tolerated", False):
            name = job["name"]
            if name.startswith("suite complète du paquet / "):
                name = name[len("suite complète du paquet / "):]
            required["tests" if name == "tests (dispatch)" else name] = "success"
    attempt = _full_suite_run(candidate)
    if attempt is None:
        return None
    candidates = [(run, job) for run in _suite_runs(candidate, attempt)
                  for job in run.get("jobs") or ()]
    if any(_job_negative(job) for run, job in candidates):
        return None
    proof_runs: dict[int, dict] = {}
    for name, conclusion in required.items():
        hits = [(run, job) for run, job in candidates
                if not job.get("tolerated", False)
                and (_same_job(name, job["name"])
                     or (name == "tests" and job in _aggregates(run)))]
        if not hits:
            return None
        for run, job in hits:
            proof_runs[int(run["id"])] = run
    if not proof_runs:
        return None
    return {"reference_run": reference_run,
            "runs": [proof_runs[key] for key in sorted(proof_runs)]}


def _run_evidence(run: dict) -> dict:
    """The durable identity of a run cited by the notes and the report."""
    return {"id": run["id"], "url": run["url"], "workflow": run["workflow"],
            "event": run["event"], "jobs": len(run["jobs"]),
            "inconclusive": ["%s (%s)" % (job["name"], job["conclusion"] or job["status"])
                             for job in run["jobs"] if _job_inconclusive(job)]}


def tree_green(repo: str, project: "ProjectRelease", sha: str, reference: str | None,
               reading: dict | None = None) -> dict | None:
    """#2692: the head's tree is content a green packet head validated.

    The packet merge must carry the packet head's exact tree (no conflict
    resolution), that head must be green, and its jobs must prove the same
    full suite as the target's last green commit. Returns the evidence or
    None; a read failure stays transient.

    #3633 (décision owner #141353 a, 26/10/2026) : la CI propre de la tête
    n'entre plus en compte. Rouge, annulée, absente ou en cours, une tête dont
    l'arbre est celui d'une tête de paquet entièrement verte vaut verte pour
    la coupe — le contenu a déjà passé la suite complète, et le critère se
    calcule sans jugement (canon §7, §11 bis). Avant, seule une tête encore en
    cours héritait.
    """
    own = ci_reading(project, sha) if reading is None else reading
    if own.get("green"):
        return None
    if not reference or reference == sha:
        return None
    head = packet_head(repo, sha)
    if head is None:
        return None
    head_reading = ci_reading(project, head)
    if not head_reading.get("green"):
        return None
    candidate = suite_reading(project, head)
    # The target's suite is read on its last green commit; a release commit
    # inherits its first parent's content and has no run of its own.
    cursor = reference
    for _ in range(4):
        proof = _suite_proof(suite_reading(project, cursor), candidate)
        if proof is not None:
            tree = _out(repo, "rev-parse", "--verify", "%s^{tree}" % sha)
            return {"head": head, "tree": tree, "reference": cursor,
                    "reference_run": _run_evidence(proof["reference_run"]),
                    "runs": [_run_evidence(run) for run in proof["runs"]]}
        # A failed match on a tested commit is final: an older, smaller
        # suite cannot certify the current target's required jobs.
        if not _release_commit(repo, cursor):
            break
        parent = _out(repo, "rev-parse", "--verify", "%s^1" % cursor)
        if not parent:
            break
        cursor = parent
    return None


def tree_proof_text(head: str, proof: dict) -> str:
    """The validation line cited in the release notes (SHA and run, #2692)."""
    runs = ", ".join(run["url"] or "run %s" % run["id"] for run in proof["runs"])
    reference = proof["reference_run"]
    caveats = ["%s: %s" % (run["url"], ", ".join(run["inconclusive"]))
               for run in proof["runs"] if run.get("inconclusive")]
    return ("tree of %s equals packet head %s, whose full suite (same jobs as the "
            "target's green %s) is green: %s%s"
            % (head[:12], proof["head"][:12], proof["reference"][:12], runs,
               "; reference run %s" % reference["url"] if reference.get("url") else "")
            + ("; non concluants: " + "; ".join(caveats) if caveats else ""))


def finish_notes(repo: str, base: str, notes: str, *, go, version: str,
                 floor_reason: str, checked) -> str:
    """Les ajouts du plan aux notes (go d'une majeure, checks non concluants),
    puis la garde #9953 de `base` sur le texte entier (revue dev3 : le motif
    d'une majeure et les noms de checks ne passaient pas par la garde)."""
    if go is not None:
        notes += ("\n\n## Version majeure\n\n%s : go signé de l'owner, décision #%d "
                  "(%s).\n" % (version, go, _clean(floor_reason, 300)))
    for checked_sha, checked_reading in checked:
        if checked_reading.get("inconclusive"):
            notes += ("\n\n## Checks non concluants (non bloquants, règle owner du 23/10)\n\n"
                      "Sur le commit %s : %s. Aucun n'est un rouge prouvé ; ils sont "
                      "consignés pour correction.\n"
                      % (checked_sha[:12], ", ".join(checked_reading["inconclusive"])))
    return client_privacy.PublicText.at(repo, base).lines(notes)


def build_plan(cfg, project: ProjectRelease, *, now: float,
               version: str | None = None, db=None, state=None,
               ask: bool = True, slot: tuple[float, str] | None = None) -> Plan:
    """`ask=False` (#9742): a preview, without side effect — a major still
    waiting for the owner's go is returned with `major_waiting`, never
    requested. `slot` (#9861): the slot the caller already settled."""
    provider = release_provider(project.model)
    if provider is not None:
        return provider.plan(cfg, project, now=now, version=version, state=state)
    rules, source = compiled_rules(cfg, project.name)
    cutoff_at, cutoff_label = slot or release_slot(project, rules, now, db=db)
    fetch(project.repo, project.remote, project.target)
    head = commit_of(project.repo, "%s/%s" % (project.remote, project.target))
    reading = ci_reading(project, head)
    green = commit_is_green(project.repo, project, head, reading=reading)
    tree_proof = None
    base_reading = reading
    if not green:
        base_reading = {}
        green_commit = last_green(project.repo, head, project, evidence=base_reading)
        # #2692: a packet merge whose tree is the green packet head's content
        # is green — #3633 : whatever the target's own CI says (décision
        # owner #141353 a).
        # #3641 : V (release sur tête rouge à arbre vert) est la base de
        # coupe, mais la suite se prouve contre le vert B qui a validé l'arbre
        # de sa tête M — V n'a pas de suite propre.
        tree_reference = base_reading.get("tree_reference") or green_commit
        tree_proof = tree_green(project.repo, project, head, tree_reference,
                                reading=reading)
        if tree_proof is not None:
            green, green_commit = True, head
    else:
        green_commit = head
    base = green_commit or head
    from . import staging_pending
    active = staging_pending.regressions(project, base, db=db)
    if active:
        current = version_at(project.repo, next(iter(active.values())))
        return Plan(project=project, rules=rules, canon_commit=source.commit,
                    cutoff_at=cutoff_at, cutoff_label=cutoff_label, head=head, ci=reading,
                    green=green, last_green=green_commit, base=base,
                    current_version=current, previous=None, version=current,
                    floor="patch", floor_reason="keep the newer active content",
                    packets=[], direct=[], migrations=[], included=[], excluded=[],
                    notes="", empty=True, kept_active=active)
    current = version_at(project.repo, base)
    previous = latest_tag(project.repo, base)
    if previous and version_tuple(current) < version_tuple(previous["version"]):
        raise ReleaseError("the target %s is behind its tag %s: refusing to release"
                           % (base[:12], previous["tag"]))
    if previous and same_tree(project.repo, previous["commit"], base):
        # N4: a red main whose last green is already tagged (or a main with
        # nothing merged since the tag) is a no-op, never an empty release.
        return Plan(project=project, rules=rules, canon_commit=source.commit,
                    cutoff_at=cutoff_at, cutoff_label=cutoff_label, head=head, ci=reading,
                    green=green, last_green=green_commit, base=base,
                    current_version=current, previous=previous,
                    version=previous["version"], floor="patch",
                    floor_reason="nothing new since %s" % previous["tag"],
                    packets=[], direct=[], migrations=[], included=[], excluded=[],
                    notes="", empty=True)
    floor, floor_reason = ("patch", "no previous tag")
    if previous:
        floor, floor_reason = version_floor(project.repo, previous["tag"], base)
    if floor == "unknown":
        # #8455: the report and the mail say why (a timeout, an error).
        raise ReleaseError("the content's version level is unknown (%s): no release"
                           % _clean(floor_reason, 300))
    go = None
    waiting = None
    subject = None
    # #9836: the floors are the registry's, whichever host holds the lease;
    # a subject whose floor is not settled yet holds every host's cutoff.
    majors = major_floors(db, project) if previous else ()
    unsettled = (storage.of(db).work.major_unsettled(project=project.name)
                 if previous and db is not None else [])
    if majors or unsettled:
        lots = lots_between(project.repo, previous["commit"], base, db=db,
                            target_branch=project.target)
        unsettled_subjects(db, project, lots, unsettled)
        if majors:
            subject = subject_major(db, project, lots, previous["version"],
                                    majors=majors)
    if subject is not None:
        # #9742: the subject's first cutoff is its major, on the owner's go.
        floor, floor_reason = "major", subject["reason"]
        major = version_text((subject["major"], 0, 0))
        if version is not None and version != major:
            raise ReleaseError("subject %s: this cutoff is %s, not %s"
                               % (subject["slug"], major, version))
        version = major
        try:
            go = major_go(cfg, db, project, subject, version, now=now, ask=ask)
        except MajorGoPending as exc:
            if ask:
                raise
            waiting = str(exc)
        validate_version(previous, version, floor, project.version_bump, major_go=True)
    elif version is None:
        if previous and version_tuple(current) > version_tuple(previous["version"]):
            # An untagged version bump left by a crashed run: keep it only if
            # it still satisfies the floor of the content it carries.
            if project.version_bump == "level" \
                    and _RANK[version_level(previous["version"], current)] \
                    < _RANK.get(floor, 0):
                version = next_version(previous["version"], bump="level", floor=floor)
            else:
                validate_version(previous, current, floor, project.version_bump)
                version = current
        else:
            version = next_version(current, bump=project.version_bump, floor=floor)
    else:
        validate_version(previous, version, floor, project.version_bump)
    version_tuple(version)
    since = previous["commit"] if previous else base
    packets, direct = packets_between(project.repo, since, base, db=db,
                                      target_branch=project.target)
    migrations = migrations_between(project.repo, since, base)
    notes, included, excluded = generate_notes(
        project=project, repo=project.repo, since=since, target=base, version=version,
        cutoff_label=cutoff_label, cutoff_at=cutoff_at, rules=rules, previous=previous,
        floor=floor, floor_reason=floor_reason, packets=packets, direct=direct,
        migrations=migrations,
        runs=[tree_proof_text(head, tree_proof)] if tree_proof else None,
        version_bump=project.version_bump)
    # #3085 : un résultat non concluant ne retient pas la release ; il est
    # cité dans les notes et un lot de correction s'ouvre (règle owner 23/10).
    checked = [(head, reading)]
    if base != head:
        checked.append((base, base_reading))
    notes = finish_notes(project.repo, base, notes, go=go, version=version,
                         floor_reason=floor_reason, checked=checked)
    return Plan(project=project, rules=rules, canon_commit=source.commit,
                cutoff_at=cutoff_at, cutoff_label=cutoff_label, head=head, ci=reading,
                green=green, last_green=green_commit, base=base, current_version=current,
                previous=previous, version=version, floor=floor, floor_reason=floor_reason,
                packets=packets, direct=direct, migrations=migrations,
                included=included, excluded=excluded, notes=notes,
                tree_green=tree_proof, major_go=go, major_waiting=waiting)


# --------------------------------------------------------------------------
# release commit, tag, GitHub release
# --------------------------------------------------------------------------

#: #5627 : les notes de lot qui tracent une annulation **volontaire** d'un
#: run. Le portier de paquet écrit la première (`ci._cancel_runs`) ; un
#: opérateur ou le pilote qui annule à la main consigne la seconde, motif
#: compris : `ameesh work note <lot> "ci-cancel: run <id> — <motif>"`.
CANCEL_TRACES = ("packet portier: cancel run ", "ci-cancel: run ")
#: #5627 : la fenêtre de relecture de ces notes (une release relit la veille)
CANCEL_TRACE_WINDOW_S = 14 * 86400


def deliberate_cancel(db, run_id: int, *, now: float | None = None) -> str:
    """#5627 : la trace d'une annulation volontaire du run `run_id`, ou "".

    Une note du portier compte si elle dit la demande partie (`requested`) ;
    une note `ci-cancel:` compte si elle porte un motif après le numéro. Un
    autre run dont le numéro commence pareil ne compte pas. Une lecture
    impossible rend "" : le lot s'ouvre, mieux vaut un doublon qu'un suivi
    perdu."""
    ops = storage.of(db).work
    since = (time.time() if now is None else now) - CANCEL_TRACE_WINDOW_S
    number = str(int(run_id))
    for prefix in CANCEL_TRACES:
        try:
            rows = ops.events_noted(prefix, since) or ()
        except Exception:  # noqa: BLE001 - sans lecture, aucune annulation prouvée
            continue
        for row in rows:
            note = str(row.get("note") or "")
            # A porter note may contain several independent cancel results.
            entries = (note.split("; ") if prefix == CANCEL_TRACES[0] else [note])
            matched = False
            for entry in entries:
                marker = prefix if entry.startswith(prefix) else "cancel run "
                match = re.fullmatch(re.escape(marker + number) + r"(?!\d)(.*)", entry)
                if not match:
                    continue
                rest = match.group(1)
                if prefix == CANCEL_TRACES[0]:
                    matched = rest.rstrip().endswith(" requested")
                else:
                    matched = bool(rest.strip(" \t:;,.-—–"))
                if matched:
                    break
            if not matched:
                continue
            return "lot #%s, %s : %s" % (row.get("work_item_id") or "?",
                                         row.get("actor") or "?", " ".join(note.split())[:200])
    return ""


def correction_groups(plan: "Plan", db=None) -> list:
    """#5627 : les non concluants de la tête regroupés par run.

    Un groupe `{run, checks, cancelled}` par run (le run cité, ses checks) ;
    un non concluant dont le run est inconnu (statut de commit, application
    externe) reste seul dans son groupe (`run` None), comme avant. Un run
    annulé dont l'annulation est tracée (`deliberate_cancel`) porte la trace
    dans `cancelled` : il n'ouvre aucun lot, il est cité dans le rapport."""
    runs = plan.ci.get("inconclusive_runs") or {}
    groups: dict = {}
    for text in plan.ci.get("inconclusive") or ():
        run = runs.get(text)
        key = ("run", int(run["id"])) if run else ("check", text)
        group = groups.setdefault(key, {"run": run, "checks": [], "cancelled": ""})
        group["checks"].append(text)
    out = list(groups.values())
    if db is not None:
        for group in out:
            run = group["run"]
            if run and str(run.get("conclusion") or "").lower() == "cancelled":
                group["cancelled"] = deliberate_cancel(db, run["id"])
    return out


def _cancel_deviation(plan: "Plan", groups) -> list:
    """#5627 : les lignes de rapport des runs annulés volontairement."""
    return ["tête %s: run %s (%s) annulé volontairement (%s) — non concluants "
            "non consignés en lot : %s"
            % (plan.head[:12], group["run"]["id"], group["run"].get("workflow") or "?",
               group["cancelled"], ", ".join(group["checks"]))
            for group in groups or () if group.get("cancelled")]


def _open_correction(db, project: "ProjectRelease", plan: "Plan", groups=None):
    """#3085 : ouvre le lot de correction d'un check non concluant qui n'a pas
    retenu la release (règle owner du 23/10). Suivi seulement : la release
    n'en dépend pas, et un échec d'écriture ne la défait pas.
    #3209 : un lot par check tant qu'il est ouvert, clé partagée avec le
    paquet (`radar.nonconclusive_source`) ; une nouvelle occurrence y est notée.
    #5627 : un lot par **run** (la liste de ses checks), clé du workflow
    (`nonconclusive:<app>:run:<workflow>`) dès deux checks — un check seul
    garde la clé partagée de #3209 ; un run annulé volontairement
    (`deliberate_cancel`) n'ouvre rien, il est cité dans le rapport."""
    from . import work
    out = []
    for group in correction_groups(plan, db) if groups is None else groups:
        if group.get("cancelled"):
            continue
        run = group["run"]
        try:
            if run is None or len(group["checks"]) == 1:
                # un check seul garde la clé du check, partagée avec le paquet
                # (#3209) : un run à une ligne est déjà un lot par run.
                text = group["checks"][0]
                out.append(work.add_or_note(
                    db,
                    title="CI non concluante sur %s@%s : corriger %s"
                          % (project.name, plan.head[:12], text),
                    type="bug", priority=2, app=project.name,
                    source=radar.nonconclusive_source(project.name, text),
                    occurrence=("de nouveau non concluant sur la tête %s releasée en %s : %s"
                                % (plan.head[:12], plan.version, text)),
                    body=("Le check suivant n'a pas conclu (ni vert ni négatif) sur la "
                          "tête %s releasée en %s : %s.\n\nRègle owner du 23/10 (canon home "
                          "§3) : un résultat non concluant ne bloque pas la release ; il se "
                          "consigne et ouvre ce lot de correction. Rejouer ou réparer le "
                          "check, sans refaire la release. Tant que ce lot est ouvert, les "
                          "occurrences suivantes y sont notées."
                          % (plan.head, plan.version, text)),
                    actor="ameesh"))
                continue
            workflow = run.get("workflow") or "run %s" % run["id"]
            checks = "\n".join("- %s" % text for text in group["checks"])
            out.append(work.add_or_note(
                db,
                title="CI non concluante sur %s@%s : corriger %s (run %s, %d check(s))"
                      % (project.name, plan.head[:12], workflow, run["id"],
                         len(group["checks"])),
                type="bug", priority=2, app=project.name,
                source=radar.nonconclusive_source(project.name, "run:%s" % workflow),
                occurrence=("de nouveau non concluant sur la tête %s releasée en %s : "
                            "run %s (%s), %d check(s) :\n%s"
                            % (plan.head[:12], plan.version, run["id"],
                               run.get("conclusion") or "?", len(group["checks"]), checks)),
                body=("Le run %s (%s, %s) n'a pas conclu (ni vert ni négatif) sur la "
                      "tête %s releasée en %s. Checks non concluants :\n%s\n\nRègle owner "
                      "du 23/10 (canon home §3) : un résultat non concluant ne bloque pas "
                      "la release ; il se consigne et ouvre ce lot de correction, un par "
                      "run (#5627). Rejouer ou réparer le run, sans refaire la release. "
                      "Tant que ce lot est ouvert, les runs suivants du même workflow y "
                      "sont notés. Une annulation volontaire se trace par une note "
                      "`ci-cancel: run <id> — <motif>` : elle n'ouvre alors aucun lot."
                      % (run["id"], workflow, run.get("url") or "?", plan.head, plan.version,
                         checks)),
                actor="ameesh"))
        except Exception:  # noqa: BLE001 - la release est écrite, le lot est un suivi
            continue
    return out


def _unconcluded_deviation(plan: "Plan", reruns) -> list:
    """#3186 : les lignes d'écart d'une tête dont un agrégat requis n'a jamais
    conclu, ou dont les checks requis n'ont pas pu être lus (403)."""
    out = []
    if plan.ci.get("required_unread"):
        out.append("checks requis de %s illisibles (droits refusés) : agrégat requis "
                   "jamais conclu non détecté sur la tête %s (décision owner #128512)"
                   % (plan.project.target, plan.head[:12]))
    rows = plan.ci.get("unconcluded") or ()
    if rows:
        out.append("tête %s: agrégat(s) requis jamais conclu(s) (%s) — preuve absente, "
                   "tête non verte (décision owner #128512) ; %s"
                   % (plan.head[:12], ", ".join(row.get("check") or "?" for row in rows),
                      radar.describe_reruns(reruns) or "aucune relance"))
    return out


def rerun_head(project: "ProjectRelease", plan: "Plan") -> list:
    """#3186 (décision owner #128512 du 23/10) : les runs de la tête terminés
    sans avoir conclu (`plan.ci["unconcluded"]`) sont relancés une fois
    (`radar.rerun_unconcluded`) ; la release de cette coupure prend le dernier
    vert, la coupure suivante trouve la preuve. Une relance impossible est
    rapportée, elle ne retient ni ne défait la release."""
    rows = plan.ci.get("unconcluded") or ()
    if not rows:
        return []
    try:
        slug = github_slug(project)
        return radar.rerun_unconcluded(
            slug, plan.head, [(row.get("check") or "?", radar.actions_run_id(slug, row))
                              for row in rows],
            gh=plan_github.Gh())
    except (ReleaseError, plan_github.GithubError, OSError) as exc:
        return [{"check": row.get("check") or "?", "run": row.get("databaseId"),
                 "result": "error", "detail": "rerun unavailable: %s" % exc}
                for row in rows]


def _worktree(repo: str, sha: str, *, prefix: str = "ameesh-release-") -> tuple[str, str]:
    folder = tempfile.mkdtemp(prefix=prefix, dir=os.path.dirname(repo) or None)
    path = os.path.join(folder, "worktree")
    proc = _git(repo, "worktree", "add", "--detach", path, sha)
    if proc.returncode:
        shutil.rmtree(folder, ignore_errors=True)
        detail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
        raise ReleaseError("git worktree add: %s" % (detail or "failed"))
    return folder, path


def _drop_worktree(repo: str, folder: str, path: str) -> None:
    _git(repo, "worktree", "remove", "--force", path)
    _git(repo, "worktree", "prune")
    shutil.rmtree(folder, ignore_errors=True)


def _write_version(path: str, version: str) -> None:
    file = os.path.join(path, VERSION_FILE)
    with open(file, encoding="utf-8") as stream:
        text = stream.read()
    replaced, count = _VERSION_LINE.subn('version = "%s"' % version, text, count=1)
    if count != 1:
        raise ReleaseError("no version line in %s" % VERSION_FILE)
    with open(file, "w", encoding="utf-8") as stream:
        stream.write(replaced)


def _write_notes(path: str, version: str, notes: str) -> None:
    folder = os.path.join(path, NOTES_DIR)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "%s.md" % version), "w", encoding="utf-8") as stream:
        stream.write(notes)


def _release_env(author: str = "ameesh release") -> dict:
    """One command-local identity for version commits, landing merges and tags."""
    return dict(os.environ,
                GIT_AUTHOR_NAME=author, GIT_AUTHOR_EMAIL="release@ameesh.invalid",
                GIT_COMMITTER_NAME=author, GIT_COMMITTER_EMAIL="release@ameesh.invalid")


def _commit(path: str, message: str, *, author: str = "ameesh release") -> str:
    proc = subprocess.run(["git", "-C", path, "commit", "--no-verify", "-q", "-m", message],
                          capture_output=True, text=True, env=_release_env(author), timeout=120.0)
    if proc.returncode:
        detail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
        raise ReleaseError("git commit: %s" % (detail or "failed"))
    return _out(path, "rev-parse", "HEAD")


def create_version_commit(project: ProjectRelease, plan: Plan, *, cfg=None, db=None) -> str:
    """Create (or reconcile) the version commit V on B, without pushing.

    V only changes `pyproject.toml` and the generated notes. It is the commit
    the tag names and the one staging deploys; when `main` is red it stays off
    `main` until the landing merge `M` (see `land_release`).
    """
    head = plan.base
    current = version_at(project.repo, head)
    # A crashed run may have left V and its local tag: reuse that exact commit
    # instead of creating a second one (the tag then names the same tree).
    tag = "v%s" % plan.version
    existing = _git(project.repo, "rev-parse", "--verify", "refs/tags/%s^{commit}" % tag)
    if existing.returncode == 0:
        sha = (existing.stdout or "").strip()
        parent = _git(project.repo, "rev-parse", "--verify", "%s^1" % sha)
        if (parent.returncode == 0 and (parent.stdout or "").strip() == head
                and version_at(project.repo, sha) == plan.version):
            return sha
    notes_path = "%s/%s.md" % (NOTES_DIR, plan.version)
    has_notes = _git(project.repo, "cat-file", "-e",
                     "%s:%s" % (head, notes_path)).returncode == 0
    if version_tuple(current) == version_tuple(plan.version) and has_notes:
        return head
    folder, worktree = _worktree(project.repo, head)
    try:
        if version_tuple(current) != version_tuple(plan.version):
            _write_version(worktree, plan.version)
        _write_notes(worktree, plan.version, plan.notes)
        files = [VERSION_FILE, notes_path]
        from . import roadmap_release
        roadmap_path = os.path.join(worktree, roadmap_release.ROADMAP)
        if os.path.isfile(roadmap_path):
            with open(roadmap_path, encoding="utf-8") as stream:
                page = stream.read()
            names = None
            summaries = []
            try:
                from . import work_projects
                names = {name for name in work_projects.known_projects(cfg, db)
                         if name.casefold() != project.name.casefold()}
            except Exception:
                pass  # No private registry: every free-text summary is internal.
            for lot in sorted(set(plan.included)):
                try:
                    from . import storage
                    marks = storage.of(db).work.milestones(lot, limit=None)
                    freeze = next(m for m in marks if m.get('kind') == 'frozen')
                    match = re.search(r'(?m)^public-summary:\s*(.+?)\s*$', freeze.get('note') or '')
                    summary = roadmap_release.safe_summary(match.group(1), names) if match else None
                except Exception:
                    summary = None
                if summary:
                    summaries.append(summary)
            since = plan.previous['commit'] if plan.previous else plan.base
            commands = []
            try:
                before = _out(project.repo, 'show', since + ':src/ameesh/mesh_cli.py')
                after = _out(project.repo, 'show', plan.base + ':src/ameesh/mesh_cli.py')
                commands = sorted(roadmap_release.parser_commands(after) - roadmap_release.parser_commands(before))
            except Exception:
                pass
            date = _dt.datetime.fromtimestamp(plan.cutoff_at, plan.rules.zone()).strftime('%Y-%m-%d')
            new_migrations = _out(project.repo, 'diff', '--diff-filter=A', '--name-only',
                                  since + '..' + plan.base, '--', 'src/ameesh/migrations')
            migration_names = [os.path.basename(path) for path in new_migrations.splitlines()
                               if os.path.dirname(path) == 'src/ameesh/migrations']
            line = roadmap_release.render(plan.version, date, migration_names, summaries,
                                          len(set(plan.included)) - len(summaries), commands)
            with open(roadmap_path, 'w', encoding='utf-8') as stream:
                stream.write(roadmap_release.insert(page, line))
            files.append(roadmap_release.ROADMAP)
            with open(os.path.join(worktree, notes_path), 'a', encoding='utf-8') as stream:
                stream.write('\n[Roadmap](../../site/docs/roadmap.md#generated-release-entries)\n')
        _git(worktree, "add", *files)
        message = ("release: %s (coupure de %s du %s ; %d paquets, %d lots) [skip ci]\n\n"
                   "ameesh-release: %s"
                   % (plan.version, plan.cutoff_label,
                      cutoff_date(plan.cutoff_at, plan.rules),
                      len(plan.packets), len(plan.included), plan.version))
        commit = _commit(worktree, message)
    finally:
        _drop_worktree(project.repo, folder, worktree)
    return commit


def _ensure_local_tag(project: ProjectRelease, release_sha: str, version: str) -> str:
    tag = "v%s" % version
    local = _git(project.repo, "rev-parse", "--verify", "refs/tags/%s^{commit}" % tag)
    if local.returncode == 0:
        if (local.stdout or "").strip() != release_sha:
            remote = remote_tag(project.repo, project.remote, tag)
            if remote is None:
                # A local tag left by a crashed run, never published: recreate
                # it on this attempt's V instead of blocking forever.
                _git(project.repo, "tag", "-d", tag)
            else:
                raise ReleaseError("tag %s already exists on %s, not on the release commit %s"
                                   % (tag, (local.stdout or "").strip()[:12],
                                      release_sha[:12]))
        else:
            remote = remote_tag(project.repo, project.remote, tag)
            if remote and remote != release_sha:
                raise ReleaseError("tag %s exists on the remote at %s, not at %s"
                                   % (tag, remote[:12], release_sha[:12]))
            return tag
    remote = remote_tag(project.repo, project.remote, tag)
    if remote:
        if remote != release_sha:
            raise ReleaseError("tag %s exists on the remote at %s, not at %s"
                               % (tag, remote[:12], release_sha[:12]))
        fetched = _git(project.repo, "fetch", "--quiet", project.remote,
                       "refs/tags/%s:refs/tags/%s" % (tag, tag), timeout=120.0)
        if fetched.returncode:
            detail = " ".join((fetched.stderr or fetched.stdout or "").split())[-200:]
            raise TransientReleaseError("remote tag %s not fetched: %s" % (tag, detail))
        local = _git(project.repo, "rev-parse", "--verify", "refs/tags/%s^{commit}" % tag)
        if local.returncode or (local.stdout or "").strip() != release_sha:
            raise ReleaseError("tag %s fetched on another commit than %s"
                               % (tag, release_sha[:12]))
        return tag
    proc = subprocess.run(
        ["git", "-C", project.repo, "tag", "-a", tag, "-m", "ameesh %s" % version,
         release_sha], capture_output=True, text=True, env=_release_env(), timeout=120.0)
    if proc.returncode:
        detail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
        raise ReleaseError("git tag: %s" % (detail or "failed"))
    return tag


def _landing_merge(project: ProjectRelease, plan: Plan, release_sha: str,
                   main: str) -> str:
    """M = merge(main, V), with `[skip ci]`, or a named refusal."""
    folder, worktree = _worktree(project.repo, main)
    try:
        # Git requires an identity even with --no-commit (#3527).
        merged = _git(worktree, "merge", "--no-ff", "--no-commit", release_sha,
                      env=_release_env())
        if merged.returncode:
            _git(worktree, "merge", "--abort")
            detail = " ".join((merged.stderr or merged.stdout or "").split())[-300:]
            raise ReleaseError("the landing merge of %s on %s conflicts: %s"
                               % (release_sha[:12], main[:12], detail))
        if _git(worktree, "diff", "--cached", "--quiet").returncode == 0:
            raise ReleaseError("the landing merge of %s on %s carries no change"
                               % (release_sha[:12], main[:12]))
        message = ("release: %s landing (coupure de %s du %s) [skip ci]\n\n"
                   "ameesh-release: %s"
                   % (plan.version, plan.cutoff_label,
                      cutoff_date(plan.cutoff_at, plan.rules), plan.version))
        return _commit(worktree, message)
    finally:
        _drop_worktree(project.repo, folder, worktree)


def land_release(project: ProjectRelease, plan: Plan, release_sha: str,
                 version: str) -> dict:
    """Land V (or M = merge(main, V)) and the tag in one atomic push.

    No force, ever: a target that moved is a transient refusal, retried once
    by the caller. The tag names V, the green content; `main` may carry a
    landing merge M when the cutoff head was red.
    """
    fetch(project.repo, project.remote, project.target)
    main = commit_of(project.repo, "%s/%s" % (project.remote, project.target))
    landing = release_sha if main == plan.base else _landing_merge(
        project, plan, release_sha, main)
    tag = _ensure_local_tag(project, release_sha, version)
    spec = ["%s:refs/heads/%s" % (landing, project.target), "refs/tags/%s" % tag]
    proc = _git(project.repo, "push", "--atomic", "--no-verify", project.remote, *spec,
                timeout=300.0)
    if proc.returncode:
        detail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
        # Never leave an unpublished local tag behind: the next attempt must
        # be able to build its own atomic transaction.
        if remote_tag(project.repo, project.remote, tag) is None:
            _git(project.repo, "tag", "-d", tag)
        raise TransientReleaseError("atomic push of %s and %s refused: %s"
                                    % (landing[:12], tag, detail))
    return {"landing": landing, "tag": tag}


def _remove_tree(path: str) -> None:
    """Remove a build tree, read-only entries included (assets are 0444)."""
    def writable(function, name, _info):
        os.chmod(os.path.dirname(name) or ".", 0o700)
        with contextlib.suppress(OSError):
            os.chmod(name, 0o700)
        function(name)
    with contextlib.suppress(OSError):
        shutil.rmtree(path, onerror=writable)


def _verify_sums(folder: str) -> list[str]:
    """The asset paths of `folder`, once SHA256SUMS names and matches each."""
    import hashlib
    listed = {}
    with open(os.path.join(folder, ASSETS_SUMS), encoding="ascii") as stream:
        for line in stream:
            digest, sep, name = line.rstrip("\n").partition("  ")
            if (not sep or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or name in ("", ".", "..", ASSETS_SUMS) or "/" in name or name in listed):
                raise ReleaseError("SHA256SUMS: unreadable line")
            listed[name] = digest
    present = sorted(name for name in os.listdir(folder) if name != ASSETS_SUMS)
    if present != sorted(listed):
        raise ReleaseError("SHA256SUMS does not name exactly the built assets")
    for name in present:
        with open(os.path.join(folder, name), "rb") as stream:
            if hashlib.sha256(stream.read()).hexdigest() != listed[name]:
                raise ReleaseError("SHA256SUMS does not match %s" % name)
    return [os.path.join(folder, name) for name in present + [ASSETS_SUMS]]


def build_release_assets(project: ProjectRelease, sha: str, folder: str) -> list[str]:
    """Build and verify the release assets of `sha` in `folder` (#4786).

    `[]` when the commit carries no asset build; ReleaseError on a failure.
    `folder` is private and its ancestors must not be group/world writable
    (construction-runtime.py refuses them).
    """
    if not sha or any(_git(project.repo, "cat-file", "-e", "%s:%s" % (sha, path)).returncode
                      for path in ASSETS_SOURCES):
        return []
    # the whole directory of the commit: the script loads its siblings
    tools = os.path.join(folder, "outils")
    os.mkdir(tools, 0o700)
    archive = os.path.join(folder, "outils.tar")
    proc = _git(project.repo, "archive", "--format=tar", "-o", archive, sha,
                os.path.dirname(ASSETS_SCRIPT))
    if proc.returncode:
        raise ReleaseError("%s unreadable in %s" % (os.path.dirname(ASSETS_SCRIPT), sha[:12]))
    import tarfile
    with tarfile.open(archive) as tar:
        tar.extractall(tools, filter="data")
    output = os.path.join(folder, "actifs")
    try:
        proc = subprocess.run(
            [sys.executable, "-I", os.path.join(tools, ASSETS_SCRIPT),
             "--assets", "--clone", os.path.abspath(project.repo), "--sha", sha,
             "--output", output],
            capture_output=True, text=True, timeout=ASSETS_TIMEOUT_S, cwd=folder)
    except subprocess.TimeoutExpired as exc:
        raise ReleaseError("asset build timed out after %ss" % ASSETS_TIMEOUT_S) from exc
    except OSError as exc:
        raise ReleaseError("asset build could not start: %s" % exc) from exc
    if proc.returncode:
        detail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
        raise ReleaseError("asset build failed: %s" % (detail or proc.returncode))
    try:
        return _verify_sums(output)
    except OSError as exc:
        raise ReleaseError("assets unreadable: %s" % exc) from exc


def ensure_github_release(project: ProjectRelease, tag: str, version: str,
                          notes: str, sha: str = "",
                          deviations: list | None = None) -> bool:
    """Create the GitHub release if absent; True when it exists afterwards.

    The assets of `sha` (#4786) are built, verified and attached at creation.
    An asset failure is a deviation, never a held release: the release is
    created without them, and the handoff refuses a release without assets.
    An existing release is left as it is.
    """
    slug = github_slug(project)
    try:
        gh = plan_github.Gh()
        code, _out_text, _err = gh.run(["release", "view", tag, "-R", slug])
        if code == 0:
            return True
        folder = tempfile.mkdtemp(prefix="ameesh-release-notes-")
        path = os.path.join(folder, "notes.md")
        work = None
        try:
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(notes)
            assets = []
            try:
                # under HOME: /tmp or a 0775 ~/.cache fails the build's refusal
                # of group/world-writable parents
                work = tempfile.mkdtemp(prefix=".ameesh-actifs-",
                                        dir=os.path.expanduser("~"))
                assets = build_release_assets(project, sha, work)
            except (ReleaseError, OSError) as exc:
                if deviations is not None:
                    deviations.append("release %s sans actifs : %s" % (tag, exc))
            code, out, err = gh.run(["release", "create", tag, "-R", slug, "--verify-tag",
                                     "--title", "ameesh %s" % version,
                                     "--notes-file", path, *assets])
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            if work is not None:
                _remove_tree(work)
    except plan_github.GithubError as exc:
        raise TransientReleaseError("GitHub release %s: %s" % (tag, exc)) from exc
    if code == 0:
        return True
    if "already exists" in (err or out or "").lower():
        return True
    detail = " ".join((err or out or "").split())[-300:]
    raise TransientReleaseError("GitHub release %s not created: %s" % (tag, detail))


# --------------------------------------------------------------------------
# staging
# --------------------------------------------------------------------------

def attestation_path(sha: str) -> str:
    # `actif.py` names its file with the first 12 characters of the commit.
    return os.path.join(os.path.expanduser("~"), ".local", "state", "ameesh",
                        ATTESTATION_DIR, "actif-%s.json" % sha[:12])


def topology_for(db=None, topology=None) -> canon_mod.StagingTopology:
    """The staging sequence to judge a proof with.

    Explicit `topology` wins (the release path passes the project's); otherwise
    the database's own configuration is read (#7662), and no readable canon
    means no host at all — never a fallback to a named host."""
    if topology is not None:
        return topology
    cfg = getattr(db, "cfg", None)
    return staging_topology_of(cfg) if cfg is not None else canon_mod.StagingTopology()


def read_attestation(sha: str, db=None, topology=None) -> dict | None:
    """The durable attestation of `sha`, if present and complete.

    Two sources, the same proof: the local file (the complete one `actif.py`
    writes, with the emission ledger) and the shared `ameesh_events` event
    (#3981, compact), which makes a sequence run from a VM visible to the
    poste. The most complete one wins and is written back locally, so
    `attestation_path` and the local readers (`staging_pending`) keep their
    file. `db=None` keeps the local-only behaviour (dry runs, tests).

    Complete = the canon's staging sequence (#7662): every host required, save
    the reportable ones explicitly reported absent (`reportes`, #3848). A
    reported poste does not make the VMs inactive; `maybe_staging` reruns the
    sequence only on the poste, so it catches up when it is back. A local
    file primes only when it proves every host (no report); a local proof
    with a reported host lets a more complete shared event of the same SHA
    win, exactly as before the sequence came from the canon.
    """
    topology = topology_for(db, topology)
    if not topology.hosts:
        return None
    local = _read_attestation_file(sha, topology)
    # le fichier local est la preuve COMPLETE : il porte aussi l'etat
    # d'emission (cle de courrier). Seul un fichier qui couvre toute la
    # sequence prime ; avec un report, l'evenement partage plus complet du
    # meme SHA peut gagner.
    if local is not None and len(local.get("hotes") or {}) == len(topology.hosts):
        return local
    best = local
    best_id = None
    for item in stored_attestations(db, sha, with_ids=True):
        event_id, data = item if isinstance(item, tuple) else (None, item)
        if not _attestation_valid(data, sha, topology):
            continue
        if best is None or len(data.get("hotes") or {}) > len(best.get("hotes") or {}):
            best, best_id = data, event_id
    if best is None:
        return None
    if best is not local:
        try:
            # #9845: the local copy names the shared event it is; without it
            # the activation view keeps the copy against its own event.
            _write_attestation_file(
                dict(best, evenement_id=best_id)
                if isinstance(best_id, int) and not isinstance(best_id, bool)
                else best)
        except OSError:
            # the proof is still returned; only the local cache is missing
            pass
    return best


def _attestation_valid(data, sha: str, topology=None) -> bool:
    """The shape and the commit checks of an attestation (file or event)."""
    if not isinstance(data, dict):
        return False
    # #10564 : une attestation partielle nomme les hotes non attestes ; elle
    # ne prouve jamais la sequence complete, meme si elle porte tous les hotes.
    if (data.get("partiel") or "non_attestes" in data
            or data.get("reveilles")):
        return False
    stored_sha = data.get("sha")
    if not isinstance(stored_sha, str) or stored_sha[:len(sha)] != sha[:len(sha)]:
        return False
    topology = topology_for(None, topology)
    if not topology.hosts:
        return False
    hosts = data.get("hotes")
    reportes = data.get("reportes") or {}
    if not isinstance(hosts, dict) or not isinstance(reportes, dict):
        return False
    if any(not topology.reports(host, detail)
           for host, detail in reportes.items()):
        return False
    if set(hosts) != set(topology.required(reportes)):
        return False
    for host, detail in hosts.items():
        if not isinstance(detail, dict):
            return False
        actif = str(detail.get("actif") or "").lower()
        if not actif or not (sha.startswith(actif) or actif.startswith(sha)):
            return False
    for host, detail in reportes.items():
        if not isinstance(detail, dict) or not str(detail.get("raison") or "").strip():
            return False
    return True


def partial_attestation_valid(data, sha: str, topology=None) -> bool:
    """#10564 : forme d'une attestation *partielle* (jamais une preuve complète).

    Une partielle nomme ses hôtes actifs prouvés, ses reportés et ses non
    attestés (ko ou hors séquence) ; elle doit dire pourquoi elle est
    partielle : au moins un non-attesté ou un reporté en réveil non vérifié
    (`reveilles`, VM burst dont la preuve d'arrêt a été perdue pendant la
    séquence). Elle n'est lue que par le rattrapage de réveil, jamais par
    `read_attestation` / `_attestation_valid`.
    """
    if not isinstance(data, dict) or not data.get("partiel"):
        return False
    stored_sha = data.get("sha")
    if not isinstance(stored_sha, str) or stored_sha[:len(sha)] != sha[:len(sha)]:
        return False
    topology = topology_for(None, topology)
    if not topology.hosts:
        return False
    hosts = data.get("hotes")
    reportes = data.get("reportes")
    non_attestes = data.get("non_attestes")
    if (not isinstance(hosts, dict) or not isinstance(reportes, dict)
            or not isinstance(non_attestes, dict)):
        return False
    parts = (set(hosts), set(reportes), set(non_attestes))
    if parts[0] & parts[1] or parts[0] & parts[2] or parts[1] & parts[2]:
        return False
    if parts[0] | parts[1] | parts[2] != set(topology.hosts):
        return False
    for host, detail in hosts.items():
        if not isinstance(detail, dict):
            return False
        actif = str(detail.get("actif") or "").lower()
        if not actif or not (sha.startswith(actif) or actif.startswith(sha)):
            return False
    for host, detail in reportes.items():
        if not isinstance(detail, dict) or not str(detail.get("raison") or "").strip():
            return False
        if not topology.reports(host, detail):
            return False
    for host, detail in non_attestes.items():
        if not isinstance(detail, dict):
            return False
        if str(detail.get("etat") or "") not in ("ko", "non-atteste"):
            return False
        if not str(detail.get("raison") or "").strip():
            return False
    reveilles = data.get("reveilles")
    if reveilles is None:
        reveilles = []
    if not isinstance(reveilles, list) or any(
            not isinstance(host, str) for host in reveilles):
        return False
    if len(set(reveilles)) != len(reveilles):
        return False
    from .host_release import STAGING_OFF_MARKER
    for host in reveilles:
        if host not in reportes or host not in getattr(topology, "burst", ()):
            return False
        if not str((reportes.get(host) or {}).get("raison") or "").strip().startswith(
                STAGING_OFF_MARKER):
            return False
    if not non_attestes and not reveilles:
        return False
    return True


def _read_attestation_file(sha: str, topology=None) -> dict | None:
    path = attestation_path(sha)
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except (FileNotFoundError, OSError, ValueError):
        return None
    return data if _attestation_valid(data, sha, topology) else None


def _write_attestation_file(data: dict) -> str:
    """Materialise a shared attestation under the local state (0600, atomic)."""
    path = attestation_path(str(data["sha"]))
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".actif-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return path


def stored_attestations(db, sha: str | None = None, *, strict: bool = False,
                        with_ids: bool = False) -> list:
    """The shared staging proofs of `ameesh_events`, newest first (#3981).

    A read failure never removes the local proof: the caller falls back to the
    file. Explicit gestures use `strict=True` to report an unreadable history.
    `object` is the exact commit key `actif.py` writes; without `sha`,
    every recent staging proof is returned (the active-content view).
    `with_ids` (#9845): `(event id, data)` pairs, the id being the order proof
    of a VM controls re-read.
    """
    if db is None:
        if strict:
            raise ReleaseError("staging attestation history unreadable: no database")
        return []
    key = "staging:%s" % sha if sha and len(sha) == 40 else None
    try:
        rows = storage.of(db).events.recent_type(
            STAGING_EVENT, STAGING_EVENT_DAYS, STAGING_EVENT_LIMIT, object=key)
    except Exception as exc:  # noqa: BLE001 — local-proof callers keep their fallback
        if strict:
            raise ReleaseError("staging attestation history unreadable: %s" % exc) from exc
        return []
    out = []
    for row in rows or ():
        data = row.get("data") if isinstance(row, dict) else None
        if isinstance(data, dict):
            out.append((row.get("id"), data) if with_ids else data)
    return out


def staging_journal(day: str | None = None) -> str:
    day = day or _dt.date.today().isoformat()
    return os.path.join(os.path.expanduser("~"), ".local", "state", "ameesh",
                        ATTESTATION_DIR, "staging-%s.jsonl" % day)


def read_journal(since: str = "") -> list[dict]:
    """The staging events of this run (the journal is daily, `since` UTC ISO)."""
    path = staging_journal()
    out = []
    try:
        with open(path, encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if since and str(row.get("ts") or "") < since:
                    continue
                out.append(row)
    except FileNotFoundError:
        return []
    return out


def staging_summary(events: list[dict], sha: str, topology=None) -> list[dict]:
    """Last event per host of this run, with the rollback evidence.

    Hosts are listed in the canon's staging order (#7662), never in the order
    the journal happened to write them."""
    by_host: dict[str, list[dict]] = {}
    for row in events:
        if str(row.get("sha") or "")[:len(sha)] != sha[:len(sha)]:
            continue
        host = str(row.get("hote") or "")
        if host:
            by_host.setdefault(host, []).append(row)
    topology = topology_for(None, topology)
    out = []
    for host in topology.hosts:
        rows = by_host.get(host, [])
        if not rows:
            continue
        last = rows[-1]
        rollback = next((row for row in rows
                         if row.get("etape") == "retour" and row.get("verdict") == "ok"), None)
        out.append({"host": host, "step": last.get("etape"), "verdict": last.get("verdict"),
                    "detail": _clean(last.get("detail"), 300),
                    "rollback": bool(rollback)})
    return out


def _kill_group(proc, sig=signal.SIGTERM) -> None:
    """Kill the process group of a timed-out staging run (its ssh children)."""
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError):
        pass


_UNIT_LIVE = frozenset({"active", "activating", "deactivating", "reloading", "refreshing"})


def _systemctl(*args: str, timeout: float = 30) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _poste_units(pid: int) -> list[str] | None:
    """Live transient workstation units started by the staging run `pid`.

    `staging.sh` names them `poste-maj-staging-$$-<gesture>`; `$$` is the pid
    of the bash started here. The systemd manager runs them, not this process
    group: killing the run leaves them running (#3049). None when their state
    is unreadable; [] without systemctl, where staging.sh starts none.
    """
    if shutil.which("systemctl") is None:
        return []
    proc = _systemctl("list-units", "--all", "--plain", "--no-legend", "--type=service",
                      "poste-maj-staging-%d-*" % pid)
    if proc is None or proc.returncode:
        return None
    units = []
    for line in proc.stdout.splitlines():
        fields = line.split()
        if fields and not fields[0].endswith(".service"):
            fields = fields[1:]  # status bullet of some systemd versions
        if len(fields) >= 3 and fields[2] in _UNIT_LIVE:
            units.append(fields[0])
    return units


def _settle_poste_units(pid: int, wait, grace_s: float | None = None) -> tuple[str, bool]:
    """Let a timed-out run's workstation units end before the worktree goes.

    A restart cut in the middle can leave the executors stopped, so the units
    get `grace_s` to finish on their own; past it they are stopped. `wait`
    pauses between two reads and keeps draining the staging output, which a
    unit started with `--pipe` holds. Returns the note for the report and
    whether the worktree may be dropped: only once no unit is seen alive,
    never on an unreadable state.
    """
    units = _poste_units(pid)
    if units == []:
        return "", True
    if grace_s is None:
        grace_s = STAGING_UNIT_GRACE_S
    seen = set(units or ())
    deadline = time.monotonic() + grace_s
    while units != [] and time.monotonic() < deadline:
        wait(STAGING_UNIT_POLL_S)
        units = _poste_units(pid)
        seen.update(units or ())
    names = ", ".join(sorted(seen)) or "poste-maj-staging-%d-*" % pid
    if units == []:
        return "; workstation unit(s) %s ended before the worktree was dropped" % names, True
    _systemctl("stop", "poste-maj-staging-%d-*" % pid, timeout=180)
    alive = _poste_units(pid)
    if alive == []:
        return ("; workstation unit(s) %s still running after %ss, stopped: "
                "the workstation may be half restarted" % (names, grace_s)), True
    return ("; workstation unit(s) %s %s after %ss and a stop: worktree kept, "
            "check the workstation"
            % (", ".join(alive) if alive else names,
               "still running" if alive else "in an unreadable state", grace_s)), False


def _return_budget(started: float, *, timeout_s: float = STAGING_RETURN_TIMEOUT_S,
                   service_timeout_s: float = STAGING_SERVICE_TIMEOUT_S,
                   now: float | None = None) -> float:
    """#5450: how long the return may take before TimeoutStartSec kills us."""
    at = time.time() if now is None else float(now)
    return min(float(timeout_s),
               float(started) + float(service_timeout_s) - at - 60.0)


def _return_state(tree: str) -> dict:
    """Read the state the launcher's TERM trap left in the kept worktree."""
    try:
        with open(os.path.join(tree, STAGING_RETURN_STATE), encoding="utf-8") as fh:
            fields = fh.readline().rstrip("\n").split("\t")
    except OSError:
        return {}
    if len(fields) < 6:
        return {}
    return dict(zip(("host", "step", "precedent", "outil", "journal", "sha"),
                    fields))


def _return_after_stop(tree: str, sha: str, *, env: dict, budget: float) -> dict:
    """#5450: run the bounded return left by a stopped staging sequence.

    The caller has killed the launcher's group and proved its workstation
    units quiescent; this step runs in its own session, so the stop grace no
    longer bounds it. The caller keeps the staging guard and the worktree
    until it ends. `drop` is False when the return's own workstation units
    are not proved stopped: the guard must then stay, as for any stop.
    """
    state = os.path.join(tree, STAGING_RETURN_STATE)
    if not os.path.isfile(state):
        return {"ran": False, "ok": True, "note": "", "mailed": False,
                "drop": True, "pid": None}
    # #11285 : une etape `redemarrer` interrompue reprend le redemarrage (pas
    # un retour previous-sha) ; le script porte les deux gestes, le libelle
    # des notes et de la marche manuelle suit l'etape.
    libelle = ("reprise" if _return_state(tree).get("step") == "redemarrer"
               else "retour")
    if budget < STAGING_RETURN_MIN_S:
        return {"ran": False, "ok": False,
                "note": "%s non tente: %ss restantes avant TimeoutStartSec"
                        % (libelle, round(budget)), "mailed": False, "drop": True,
                "pid": None}
    script = os.path.join(tree, "deploy", "mise-a-jour", "staging.sh")
    if not os.path.isfile(script):
        return {"ran": False, "ok": False,
                "note": "%s non tente: %s absent" % (libelle, script),
                "mailed": False, "drop": True, "pid": None}
    log = tempfile.TemporaryFile(mode="w+")
    try:
        proc = subprocess.Popen(
            ["bash", script, "--retour-sur-arret", state, sha],
            env=env, start_new_session=True, stdout=log,
            stderr=subprocess.STDOUT, text=True)
        timed_out = False
        try:
            proc.wait(timeout=budget)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc, signal.SIGTERM)
            proc.wait(timeout=min(30.0, budget))
        # The return may have handed a rolling restart to a transient unit
        # (`systemd-run --wait`); never conclude before it stopped.
        note, settled = _settle_poste_units(proc.pid, time.sleep)
        if timed_out or proc.poll() is None:
            _kill_group(proc, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10.0)
        try:
            log.seek(0)
            output = log.read()
        except OSError:
            output = ""
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10.0)
        note, settled = _settle_poste_units(proc.pid, time.sleep)
        output = ""
    except OSError as exc:
        return {"ran": False, "ok": False,
                "note": "%s non lance: %s" % (libelle, exc), "mailed": False,
                "drop": True, "pid": None}
    finally:
        log.close()
    tail = " | ".join((output or "").strip().splitlines()[-2:])[:300]
    if timed_out:
        return {"ran": True, "ok": False,
                "note": ("%s apres arret: depassement de la borne (%ss)%s%s"
                         % (libelle, round(budget),
                            (": " + tail) if tail else "", note)),
                "mailed": False, "drop": settled, "pid": proc.pid}
    ok = proc.returncode == 0
    return {"ran": True, "ok": ok,
            "note": ("%s apres arret: %s%s%s"
                     % (libelle,
                        "ok" if ok else "echec (code %s)" % proc.returncode,
                        (": " + tail) if tail else "", note)),
            # The return step mails the manual fallback itself on a normal
            # failure; a signal kill (no mail) leaves it to the supervisor.
            "mailed": (not ok) and ("marche manuelle remise au pilote"
                                    in (output or "")),
            "drop": settled, "pid": proc.pid}


def _role_recipient(db, roles) -> tuple[str, str]:
    """#7792 : premier porteur déclaré d'un rôle, lu sur la projection `roles`
    du registre (celle que `canon sync` écrit de la fiche Agent). Le motif
    d'absence est rendu, jamais effacé : un lecteur ne devine pas un nom."""
    try:
        from . import registry, sous_utilisation
        holders = sous_utilisation.declared_holders([], registry.overview(db), roles)
    except Exception as exc:  # noqa: BLE001 - le motif est rendu à l'appelant
        return "", "lecture des rôles impossible (%s)" % exc
    if not holders:
        return "", "aucun porteur déclaré"
    return holders[0], ""


def _return_recipient(db, notify: str | None) -> tuple[str, str]:
    """#7792 B : qui reçoit la marche manuelle du retour de staging.

    La demande (`notify`) d'abord, puis le porteur déclaré du rôle de
    conception, puis celui du rôle orchestrateur. Sans porteur, le motif est
    rendu : l'état bloqué que l'appelant consigne porte alors l'alerte
    `staging_interrupted` de `ameesh alerts`, et la trace est écrite au
    journal du staging par `_manual_return_mail`."""
    if notify:
        return notify, ""
    from .roles import DESIGN_ROLES, ORCHESTRATOR_ROLES
    reasons = []
    for roles in (DESIGN_ROLES, ORCHESTRATOR_ROLES):
        holder, why = _role_recipient(db, roles)
        if holder:
            return holder, ""
        reasons.append("%s : %s" % (roles[0], why))
    return "", "; ".join(reasons)


def _manual_return_trace(state: dict, text: str) -> None:
    """#7792 B : une marche manuelle non remise laisse une trace nommée.

    Elle est écrite au journal du staging que le lanceur a gardé, et sur la
    sortie d'erreur ; `_manual_return_mail` ne rend donc jamais `False` en
    silence."""
    print("release: " + text, file=sys.stderr)
    path = state.get("journal") or ""
    if not path:
        return
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (stamp, text))
    except OSError:
        pass


def _manual_return_mail(db, tree: str, notify: str | None, reason: str) -> bool:
    """#5450: the manual fallback when the bounded return did not conclude.

    #7792: `notify` absent désigne le porteur déclaré du rôle de conception,
    puis celui du rôle orchestrateur ; sans porteur, la trace est écrite au
    journal du staging et l'état bloqué consigné par l'appelant porte l'alerte
    `staging_interrupted`. Aucun nom de persona n'est inventé, et un échec
    n'est jamais silencieux."""
    state = _return_state(tree)
    notify, why = _return_recipient(db, notify)
    if not notify:
        _manual_return_trace(
            state, "marche manuelle non remise : %s" % (why or "destinataire absent"))
        return False
    host = state.get("host") or "?"
    step = state.get("step") or "?"
    precedent = state.get("precedent") or "previous-sha"
    action = "reprise" if step == "redemarrer" else "retour"
    outil = state.get("outil") or (
        "le redemarrage de l'hote" if action == "reprise" else "le retour de l'hote")
    journal = state.get("journal") or "journal du staging"
    sha = state.get("sha") or ""
    subject = "staging #5450 : %s apres arret non conclu sur %s" % (
        "reprise du redemarrage" if action == "reprise" else action, host)
    detail = reason or (
        "La reprise du redemarrage n'a pas conclu." if action == "reprise"
        else "Le retour automatique n'a pas conclu.")
    if action == "reprise":
        body = ("Le staging %s a ete arrete par la surveillance de progression sur %s, "
                "etape %s. %s L'hote peut rester a mi-parcours (redemarrage interrompu, "
                "version precedente %s enregistree). Remise manuelle : %s, puis controler. "
                "Trace : %s"
                % (sha[:9] or "?", host, step, detail, precedent, outil, journal))
    else:
        body = ("Le staging %s a ete arrete par la surveillance de progression sur %s, "
                "etape %s. %s L'hote peut rester a mi-parcours (version precedente %s). "
                "Remise manuelle : %s, puis controler. Trace : %s"
                % (sha[:9] or "?", host, step, detail, precedent, outil, journal))
    try:
        from . import work
        mail.send(db, work.SYSTEM_SENDER, notify,
                  "%s\n\n%s" % (subject, body), kind="event",
                  payload={"urgent": True, "staging": {"sujet": subject}})
        return True
    except Exception as exc:  # noqa: BLE001 - la trace et l'alerte restent
        _manual_return_trace(
            state, "marche manuelle non remise à %s : %s" % (notify, exc))
        return False


def _staging_env(timeout_s: float, *, run: str | None = None) -> dict:
    """#4885: every synchronous sequence gets a fresh run id; an inherited
    STAGING_RUN_ID would exempt a concurrent run of the same id from the
    shared exclusive start. #5450: the launcher names that fresh id, so the
    release can monitor the sequence it started. STAGING_PREVIOUS_RUN stays
    the operator's lever after a proved stop (docs/DEPLOIEMENT-HOTE-AGENTS.md)."""
    env = dict(os.environ, STAGING_TIMEOUT_S=str(timeout_s))
    env.pop("STAGING_RUN_ID", None)
    if run:
        env["STAGING_RUN_ID"] = run
    from .platform.child_environment import execution_transport
    return execution_transport(env)


def run_staging(project: ProjectRelease, release_sha: str, included: list[int],
                *, state_dir: str, timeout_s: float | None = None,
                db=None) -> dict:
    """Run `staging.sh` from a worktree of the release commit, under its lock."""
    topology = getattr(project, "staging_topology", None)
    if topology is None or not topology.hosts:
        raise ReleaseError(
            "no staging host declared in the canon: the `staging` block of the "
            "Host cards is required (a bare profile has no implicit host)")
    if project.staging_executor:
        from . import config, staging_executor
        if db is None:
            raise TransientReleaseError("elected staging requires the shared database")
        options = staging_executor.settings(os.path.expanduser(project.staging_executor))
        if options["project"] != project.name:
            raise ReleaseError("staging executor configuration belongs to another project")
        try:
            request = staging_executor.submit(db, config.load(), options, release_sha,
                                             included=included)
        except staging_executor.RequestSettled as exc:
            # #9567: this commit's request failed, was blocked or cancelled:
            # it stays the alarm. No new request at each pass, so a preflight
            # turning green never deploys behind the operator's back.
            raise ReleaseBusy(_staging_busy_text(project, db, str(exc))) from exc
        except RuntimeError as exc:
            # #6520: an execution lease held by the executor that is already
            # running *this* release's request is a normal handoff, not a
            # conflict: say so instead of alarming "aucun tag" on a tagged
            # cutoff. Any other unfinished request stays a named refusal.
            pending = None
            try:
                pending = staging_executor.latest(db, options["key"])
            except Exception:  # noqa: BLE001 - a diagnostic read never masks it
                pending = None
            lease = (_staging_execution_holder(db, options)
                     if isinstance(pending, dict) else None)
            sequences = (_staging_sequences(db)
                         if isinstance(pending, dict)
                         and not pending.get("execution") else None)
            if (isinstance(pending, dict)
                    and pending.get("sha") == release_sha
                    and _staging_request_active(
                        pending, lease, sequences,
                        start_timeout_s=options.get("start_timeout_s"))):
                return {"exit": 75, "queued": True, "duration_s": 0.0, "log": "",
                        "summary": [], "attestation": None,
                        "request": pending.get("request"),
                        "request_state": pending.get("state"),
                        "request_host": pending.get("host", "")}
            raise ReleaseBusy(_staging_busy_text(project, db, str(exc))) from exc
        blocked = str((request or {}).get("blocked_reason") or "")
        if blocked:
            # #6520: submit returns the previous request unchanged for the
            # same commit, lease free or not. A blocked one is not a queued
            # handoff: name the blocker instead of a "rien à corriger".
            raise ReleaseBusy(_staging_busy_text(
                project, db, "staging request blocked: " + blocked))
        return {"exit": 75, "queued": True, "duration_s": 0.0, "log": "",
                "summary": [], "attestation": None,
                "request": request.get("request"),
                "request_state": request.get("state"),
                "request_host": request.get("host", "")}
    relative = project.staging
    if os.path.isabs(relative):
        relative = os.path.relpath(relative, project.repo)
    folder, worktree = _worktree(project.repo, release_sha)
    drop = True
    try:
        script = os.path.join(worktree, relative)
        if not os.path.isfile(script):
            raise ReleaseError("staging script absent at %s in the release commit"
                               % project.staging)
        args = ["bash", script]
        if included:
            args += ["--lots", " ".join(str(lot) for lot in included)]
        args.append(release_sha)
        log_dir = os.path.join(state_dir, "release")
        os.makedirs(log_dir, mode=0o700, exist_ok=True)
        log_path = os.path.join(log_dir, "staging-%s.log" % release_sha[:9])
        started = time.time()
        duration = timeout_s or project.staging_timeout_s
        run = uuid.uuid4().hex
        since_iso = _dt.datetime.fromtimestamp(started, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # #5450: the same lateness verdict as the independent alerts pass. The
        # request-like fallback judges the run before its first snapshot and a
        # launcher that publishes no heartbeat; the fixed 11 h bound is only
        # that fallback.
        monitor = staging_watch.Monitor(
            db, run, fallback=dict(run=run, sha=release_sha, state="running",
                                   started=started, deadline=started + duration,
                                   hosts={}, notify=""))
        with open(log_path, "w", encoding="utf-8") as log:
            try:
                proc = subprocess.Popen(args, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True,
                                        env=_staging_env(duration, run=run),
                                        start_new_session=True)
            except OSError as exc:
                raise ReleaseError("staging could not start: %s" % exc) from exc
            read = {"output": None, "partial": None}
            output = None
            reason = None
            try:
                while True:
                    try:
                        output, _ = proc.communicate(
                            timeout=staging_watch.WATCH_INTERVAL_S)
                        break
                    except subprocess.TimeoutExpired as exc:
                        read["partial"] = exc.output or read["partial"]
                        reason = monitor.check()
                        if reason:
                            break
            except BaseException:
                # An unexpected failure must not drop the worktree under a
                # live launcher: the unit bound remains the last resort.
                drop = False
                raise
            if reason:
                def wait(seconds):
                    # a bounded read: a unit started with `--pipe` keeps the
                    # pipe open after the group is dead (#3049)
                    if read["output"] is not None:
                        time.sleep(seconds)
                        return
                    try:
                        read["output"], _ = proc.communicate(timeout=seconds)
                    except subprocess.TimeoutExpired as again:
                        read["partial"] = again.output or read["partial"]

                # `communicate` kills bash only; the sequence's ssh/vm.sh
                # children would survive and keep the worktree/flock. Kill
                # the whole session started for this run, then wait for it.
                # The launcher's TERM trap traces the open host/step and
                # mails the manual rollback inside STAGING_KILL_GRACE_S; it
                # never claims a rollback it did not finish (#5450).
                _kill_group(proc, signal.SIGTERM)
                wait(STAGING_KILL_GRACE_S)
                if read["output"] is None:
                    _kill_group(proc, signal.SIGKILL)
                # the restart/rollback units of the workstation outlive
                # the group and run from this worktree (#3049)
                note, drop = _settle_poste_units(proc.pid, wait)
                if drop:
                    # #5450: the return is a new bounded step run here, outside
                    # the killed group, with the guard and worktree still held.
                    # The manual fallback is sent only when this step could not
                    # conclude (its own failure path already mails). An
                    # exception keeps the tree: `drop` only becomes true again
                    # once the return proves its own units stopped.
                    drop = False
                    retour = _return_after_stop(
                        worktree, release_sha,
                        env=_staging_env(duration, run=run),
                        budget=_return_budget(started))
                    note += retour["note"]
                    drop = retour["drop"]
                    if not retour["ok"] and not retour["mailed"]:
                        if db is not None:
                            _manual_return_mail(db, worktree, None,
                                                retour["note"])
                if read["output"] is None:
                    wait(STAGING_DRAIN_S)
                if read["output"] is None:
                    # still held by a survivor: keep what was read, reap bash
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=STAGING_DRAIN_S)
                text = (read["output"] if read["output"] is not None
                        else read["partial"])
                if isinstance(text, bytes):
                    text = text.decode("utf-8", "replace")
                log.write(text or "")
                if drop:
                    # The stop is proved (units settled, bounded return ended):
                    # the supervisor publishes the terminal that releases the
                    # shared guard.
                    monitor.stop(reason)
                    garde = ""
                else:
                    # #5450: never publish `failed` while the workstation units
                    # or the return are unproved. The launcher's `running`
                    # snapshot keeps `staging_watch.in_flight` blocking: no
                    # manual or elected start may run from a kept worktree.
                    # The operator proves the stop, then resumes with
                    # STAGING_PREVIOUS_RUN.
                    garde = (" ; garde partagee laissee running : arret ou retour "
                             "non prouve, reprise apres preuve operateur "
                             "(STAGING_PREVIOUS_RUN)")
                raise TransientReleaseError(
                    "staging stopped after %ss: %s (log %s)%s%s"
                    % (round(time.time() - started), reason, log_path, note, garde))
            log.write(output or "")
        return {"exit": proc.returncode, "duration_s": round(time.time() - started, 1),
                "log": log_path,
                "output_tail": "\n".join((output or "").splitlines()[-20:]),
                "summary": staging_summary(read_journal(since_iso), release_sha,
                                           topology),
                "attestation": read_attestation(release_sha, db, topology)}
    finally:
        if drop:
            _drop_worktree(project.repo, folder, worktree)


# --------------------------------------------------------------------------
# report / execute
# --------------------------------------------------------------------------

def _report_body(project: ProjectRelease, plan: Plan | None, *, result: str,
                 version: str, tag: str, release_sha: str, staging: dict | None,
                 deviations: list[str], previous: dict | None,
                 cutoff_at: float, cutoff_label: str, rules,
                 landing_sha: str = "") -> str:
    lines = ["Release %s — coupure %s du %s"
             % (version, cutoff_label, cutoff_date(cutoff_at, rules))]
    head = plan.head if plan else release_sha
    lines.append("Commit %s (tête %s), tag %s." % (release_sha[:12], head[:12], tag))
    if landing_sha and landing_sha != release_sha:
        lines.append("Atterrissage sur %s: commit de fusion %s."
                     % (project.target, landing_sha[:12]))
    if plan:
        lines.append("Paquets: %s." % (", ".join("%s (#%d)" % (packet.package, packet.pr)
                                                 for packet in plan.packets) or "aucun"))
        lines.append("Lots inclus: %s." % (", ".join("#%d" % lot for lot in plan.included)
                                           or "aucun"))
    if plan and plan.excluded:
        lines.append("Lots écartés: %s." % ", ".join(
            "#%d (%s)" % (lot, reason) for lot, reason in plan.excluded[:30]))
    if previous:
        lines.append("Avant: %s (tag %s, commit %s)."
                     % (previous["version"], previous["tag"], previous["commit"][:12]))
    lines.append("Après: %s (commit %s)." % (version, release_sha[:12]))
    if plan and plan.tree_green:
        proof = plan.tree_green
        lines.append("CI tête: %s ; arbre identique à la tête de paquet %s, "
                     "suite complète verte (preuve %s)."
                     % (ci_state_text(plan.ci), proof["head"][:12], ", ".join(
                         run["url"] or "run %s" % run["id"] for run in proof["runs"])))
    elif plan and plan.ci:
        state = "verte" if reading_is_green(plan.ci) else "non verte"
        caveat = (" ; non concluants %s" % ", ".join(plan.ci["inconclusive"])
                  if plan.ci.get("inconclusive") else "")
        last = (" ; dernier vert %s" % plan.last_green[:12]
                if not reading_is_green(plan.ci) and plan.last_green else "")
        lines.append("CI tête: %s%s%s." % (state, caveat, last))
    if staging and staging.get("queued"):
        lines.append("Staging: en cours — demande %s (%s%s) remise à l'exécutant ; "
                     "l'attestation suivra."
                     % (staging.get("request") or "?",
                        staging.get("request_state") or "pending",
                        ", hôte %s" % staging["request_host"]
                        if staging.get("request_host") else ""))
    elif staging:
        lines.append("Staging: sortie %s en %ss (journal %s)."
                     % (staging.get("exit"), staging.get("duration_s"), staging.get("log")))
        for row in staging.get("summary") or []:
            lines.append("  - %s: %s %s%s" % (row["host"], row["step"], row["verdict"],
                                             " (retour effectué)" if row["rollback"] else ""))
        # #7365 : un hôte reporté n'est pas un hôte déployé. Le rapport le
        # nomme, avec sa raison et le tag manqué, pour que le geste de
        # rattrapage soit déclaré à chaque coupure ; le poste, lui, se met à
        # jour à son retour (droit root §10 pour un serveur sans accès root).
        reportes = (staging.get("attestation") or {}).get("reportes") or {}
        catchups = staging.get("catchups") or {}
        rights = staging.get("rights") or {}
        workstation = getattr(project, "staging_topology", None)
        workstation = workstation.workstation if workstation is not None else None
        for host, detail in sorted(reportes.items()):
            raison = " ".join(str((detail or {}).get("raison") or "absent").split())
            suite = ("mise à jour à son retour" if host == workstation
                     else "rattrapage requis, jamais en dessous (§14)")
            declared = (catchups.get(host) if isinstance(catchups, dict) else None)
            if isinstance(declared, dict):
                suite += (" ; dernier geste déclaré (trace, non prouvé) : commit %s "
                          "(%s, %s, par %s)"
                          % (str(declared.get("sha") or "")[:12],
                             declared.get("result") or "?",
                             declared.get("date") or "date inconnue",
                             declared.get("actor") or "auteur inconnu"))
            elif host != workstation:
                right = (rights.get(host) if isinstance(rights, dict) else None)
                if isinstance(right, dict):
                    if right.get("expired"):
                        state = "expiré le %s" % right.get("expires")
                    elif right.get("active"):
                        state = "actif jusqu'au %s" % right.get("expires")
                    else:
                        state = "retiré : %s" % (right.get("why") or "inconnu")
                    suite += (" ; aucun geste déclaré (droit #%d %s)"
                              % (right.get("decision"), state))
            lines.append("  - %s: REPORTÉ (%s) — non déployé au tag %s ; %s"
                         % (host, raison, tag, suite))
        if staging.get("error"):
            lines.append("  erreur: %s" % staging["error"])
        if staging.get("attestation"):
            lines.append("  attestation: %s" % attestation_path(release_sha))
    if deviations:
        lines += ["Écarts:", *["- %s" % text for text in deviations]]
    lines.append("")
    return "\n".join(lines)


def report_recipients(cfg, db, project: ProjectRelease) -> list[str]:
    """#4219 : the configured recipient, plus the project's pilot.

    The default recipient is the first human, whose mail no agent reads: the
    1.27.0 cutoff report (staging never run) sat undelivered until the pilot
    happened to look. The pilot comes from the shared rule
    (`alert_briefs.project_pilots`, the one base failures use); an unreadable
    role keeps the configured recipient alone."""
    # #7795 : un profil nu n'a pas de destinataire compilé ; le projet
    # construit directement hors configuration retombe sur le canon.
    recipients = [project.report or default_report(cfg)]
    recipients = [name for name in recipients if name]
    try:
        from . import alert_briefs, registry
        pilots = alert_briefs.project_pilots(project.name, list(registry.overview(db)),
                                             cfg=cfg, db=db)
    except Exception:  # noqa: BLE001 - no readable pilot: the configured recipient
        pilots = []
    if pilots and pilots[0] not in recipients:
        recipients.append(pilots[0])
    return recipients


def send_report(cfg, db, project: ProjectRelease, body: str, payload: dict,
                *, urgent: bool = False, info: bool = False,
                also: tuple = (), also_info: bool = False,
                only=None) -> dict[str, bool]:
    """Mail a release report and write it in the project's own thread.

    #6014: the mailbox alone left a missed cutoff invisible in the project's
    thread: the default thread project is the *sender's* (ameesh), so the
    report only reached the ameesh thread. The project is explicit here, with
    the same commit-then-record order as `notify._send_module_brief`: a
    thread failure never loses the delivered message. `also` (#6020) adds
    recipients in copy, such as the agent a staging is handed to.

    #6039 N5: returns the delivery result **per recipient**. The function
    catches a mail failure so a report never undoes a release, but a caller
    that hands staging over must know whether its recipient got the message;
    a `None` would make a failed send look reported.

    #10453: `info` marks a report that asks no gesture (release done, staging
    queued, nothing new, retried next tick): the recipient reads it at its
    next turn without being woken. An urgent report is never passive.
    #10957: `info` applies to the project's report recipients (report + pilot);
    # a recipient in `also` is woken (the staging handoff asks that agent a
    # gesture) unless `also_info=True` keeps that copy passive too.
    #11488: `only`, when given, restricts delivery to the named recipients so
    # a partially delivered notice retries the missing ones alone.
    """
    from . import fil
    payload = dict(payload or {})
    normal = report_recipients(cfg, db, project)
    also_set = {name for name in also if name}
    extra = [name for name in also_set if name not in normal]
    targets = normal + extra
    if only is not None:
        allowed = {name for name in only if name}
        targets = [name for name in targets if name in allowed]
    delivered: dict[str, bool] = {}
    for recipient in targets:
        # #10957 (relecture ameesh-cx2) : le rôle actif de `also` prime sur le
        # rapport quand les deux listes se recouvrent (bureau aussi pilote ou
        # rapport configuré) ; `also_info=True` rend la copie passive à part.
        flags = ({"urgent": True} if urgent else
                 {"info": True} if info and (recipient not in also_set or also_info)
                 else {})
        message_payload = {**payload, **flags}
        try:
            # The thread write is explicit below, in the release project:
            # `mail.send` would otherwise derive the sender's project.
            message_id = mail.send(db, work.SYSTEM_SENDER, recipient, body, kind="event",
                                   payload=message_payload, thread=False)
        except Exception as exc:  # a report failure never undoes a release
            delivered[recipient] = False
            print("release: report not delivered to %s: %s" % (recipient, exc),
                  file=sys.stderr)
            continue
        delivered[recipient] = True
        try:
            fil.record(cfg, db, sender=work.SYSTEM_SENDER, recipients=[recipient],
                       text=body, project=project.name, mailbox_ids=[message_id],
                       meta={"kind": "event"})
        except Exception as exc:  # fil.record never raises; keep the report path safe
            print("release: thread entry not written for %s: %s" % (project.name, exc),
                  file=sys.stderr)
    return delivered


#: #11584: witness of Release notices already delivered, per version, kind
#: and recipient. Kinds:
#: - `info`: informative notice (cutoff done, staging in progress/transient);
#: - `refused`: urgent refusal alert from `release._report_error`;
#: - `failure`: final urgent staging failure alert from `finish()`.
#: Each kind has its own witness: an informative notice or an earlier refusal
#: never masks the final staging failure, which is due to every recipient.
RELEASE_NOTICES_KEY = "release_notices"
RELEASE_NOTICES_KEEP = 16
RELEASE_NOTICE_KINDS = ("info", "refused", "failure")


def _notice_kind(kind: str | None) -> str:
    name = str(kind or "").strip().lower()
    if name in RELEASE_NOTICE_KINDS:
        return name
    if name == "urgent":
        return "refused"
    return "info"


def notice_recipients_done(slot: dict, version: str,
                           kind: str = "info") -> list[str]:
    """#11584: recipients already served a notice of `kind` for `version`."""
    entries = slot.get(RELEASE_NOTICES_KEY)
    if not isinstance(entries, dict):
        return []
    entry = entries.get(str(version or ""))
    if not isinstance(entry, dict):
        return []
    names = entry.get(_notice_kind(kind))
    if not isinstance(names, list):
        return []
    return [str(name) for name in names if name]


def notice_attempted(slot: dict, version: str, kind: str = "info") -> bool:
    """#11589: whether a notice of `kind` was attempted for `version`.

    A total delivery failure records an empty witness list: unlike a missing
    entry (a legacy announcement from before the witness existed), it stays
    retryable.
    """
    entries = slot.get(RELEASE_NOTICES_KEY)
    if not isinstance(entries, dict):
        return False
    entry = entries.get(str(version or "").strip())
    if not isinstance(entry, dict):
        return False
    return isinstance(entry.get(_notice_kind(kind)), list)


def mark_notice_attempt(slot: dict, version: str, kind: str = "info") -> None:
    """#11589: keep the trace of an attempted notice before any delivery."""
    version = str(version or "").strip()
    if version in ("", "?"):
        return
    entries = slot.setdefault(RELEASE_NOTICES_KEY, {})
    if not isinstance(entries, dict):
        entries = {}
        slot[RELEASE_NOTICES_KEY] = entries
    entry = entries.setdefault(version, {})
    if not isinstance(entry, dict):
        entry = {}
        entries[version] = entry
    field = _notice_kind(kind)
    if not isinstance(entry.get(field), list):
        entry[field] = []


def release_notice_missing(cfg, db, project: ProjectRelease, slot: dict,
                           version: str, kind: str = "info"
                           ) -> list[str] | None:
    """#11584: recipients not yet served this version's notice of `kind`.

    `None` when the version is unknown (empty or `?`): deduplication is then
    impossible, and the caller must fall back to a direct, unrecorded send.
    """
    version = str(version or "").strip()
    if version in ("", "?"):
        return None
    served = set(notice_recipients_done(slot, version, kind))
    return [name for name in report_recipients(cfg, db, project)
            if name not in served]


def record_release_notice(slot: dict, version: str, recipients,
                          kind: str = "info") -> None:
    """#11584: keep the delivery witness, capped to the latest versions."""
    version = str(version or "").strip()
    names = [str(name) for name in recipients if name]
    if version in ("", "?") or not names:
        return
    entries = slot.setdefault(RELEASE_NOTICES_KEY, {})
    if not isinstance(entries, dict):
        entries = {}
        slot[RELEASE_NOTICES_KEY] = entries
    entry = entries.setdefault(version, {})
    if not isinstance(entry, dict):
        entry = {}
        entries[version] = entry
    field = _notice_kind(kind)
    known = entry.get(field)
    if not isinstance(known, list):
        known = []
    for name in names:
        if name not in known:
            known.append(name)
    entry[field] = known
    while len(entries) > RELEASE_NOTICES_KEEP:
        del entries[next(iter(entries))]


def send_release_notice(cfg, db, project: ProjectRelease, state: dict,
                        slot: dict, version: str, body: str, report: dict,
                        *, urgent: bool = False, info: bool = False,
                        kind: str | None = None
                        ) -> tuple[object, list[str]]:
    """#11584: one Release notice per version, kind and recipient.

    The witness lives in the project's slot (`release_notices`) and records
    the recipients actually served, only after `send_report` reports them
    delivered. Each kind (`info`, `refused`, `failure`) has its own witness:
    an informative notice or an earlier refusal never masks the final staging
    failure alert, which is sent to every recipient who has not received that
    kind yet. A later notice of the same kind and version only retries the
    missing recipients through `only`; it never repeats a delivered notice,
    including after a partial delivery. `kind` defaults to `refused` for an
    urgent notice and `info` otherwise.
    """
    version = str(version or "").strip()
    kind = _notice_kind(kind if kind is not None
                        else ("refused" if urgent else "info"))
    if version in ("", "?"):
        return send_report(cfg, db, project, body, report,
                           urgent=urgent, info=info), []
    targets = report_recipients(cfg, db, project)
    if not targets:
        return send_report(cfg, db, project, body, report,
                           urgent=urgent, info=info), []
    served = set(notice_recipients_done(slot, version, kind))
    missing = [name for name in targets if name not in served]
    if not missing:
        return {}, []
    kwargs = {}
    if served:
        kwargs["only"] = missing
    mark_notice_attempt(slot, version, kind)
    save_state(cfg, state)
    result = send_report(cfg, db, project, body, report,
                         urgent=urgent, info=info, **kwargs)
    if isinstance(result, dict):
        delivered = [name for name in missing if result.get(name)]
    else:
        # A test double or an older sender without a per-recipient result:
        # the attempted recipients are considered served.
        delivered = list(missing)
    if delivered:
        record_release_notice(slot, version, delivered, kind)
        save_state(cfg, state)
    pending = [name for name in targets
               if name not in set(notice_recipients_done(slot, version, kind))]
    return result, pending


#: #11589: reconciliation memory (per version) and update notices. A second
#: pass on an already tagged cutoff must not repeat the release mail; only an
#: explicit change (staging relaunched/resumed, notes regenerated) is mailed,
#: and then as an update.
RECONCILIATIONS_KEY = "reconciliations"
RECONCILIATION_NOTICES_KEY = "reconciliation_notices"
RECONCILIATION_KEEP = 16


def _notes_fingerprint(notes: str) -> str:
    return hashlib.sha256((notes or "").encode("utf-8")).hexdigest()[:16]


def _known_reconciliation(slot: dict, version: str) -> dict:
    entries = slot.get(RECONCILIATIONS_KEY)
    if not isinstance(entries, dict):
        return {}
    entry = entries.get(str(version or "").strip())
    return entry if isinstance(entry, dict) else {}


def _remember_reconciliation(slot: dict, version: str, meta: dict) -> None:
    version = str(version or "").strip()
    if version in ("", "?"):
        return
    entries = slot.get(RECONCILIATIONS_KEY)
    if not isinstance(entries, dict):
        entries = {}
        slot[RECONCILIATIONS_KEY] = entries
    entry = entries.get(version)
    if not isinstance(entry, dict):
        entry = {}
    for key in ("tag", "sha", "notes", "staging_request", "staging_done"):
        if key in meta:
            entry[key] = meta[key]
    entries[version] = entry
    while len(entries) > RECONCILIATION_KEEP:
        victim = next(key for key in entries if key != version)
        del entries[victim]


def _legacy_announced(slot: dict, version: str, report: dict, at: float) -> bool:
    """#11589: an announcement recorded before the #11584 witness existed.

    Old code set `staging_queued_request`/`cutoff` and `last_release` before
    mailing the single notice. No witness entry (not even an empty attempt)
    means that notice already left: adopt it rather than sending it again
    when the new code reconciles the same tag.
    """
    version = str(version or "").strip()
    if version in ("", "?"):
        return False
    if notice_attempted(slot, version, "info"):
        return False
    if notice_recipients_done(slot, version, "info"):
        return False
    last = slot.get("last_release")
    if isinstance(last, dict):
        if (str(last.get("version") or "") == version
                and str(last.get("tag") or "") == str(report.get("tag") or "")
                and str(last.get("sha") or "") == str(report.get("release_sha") or "")):
            return True
    return bool(slot.get("staging_queued_cutoff") == at
                and slot.get("staging_queued_request")
                and (not isinstance(last, dict)
                     or str(last.get("version") or "") == version))


def _notice_update_entry(slot: dict, version: str) -> dict:
    entries = slot.get(RECONCILIATION_NOTICES_KEY)
    if not isinstance(entries, dict):
        return {}
    entry = entries.get(str(version or "").strip())
    return entry if isinstance(entry, dict) else {}


def _update_prefix(report: dict, changes: list[str]) -> str:
    return ("Mise à jour de la release %s — réconciliation du tag %s : %s.\n\n"
            % (report.get("version", "?"), report.get("tag", "?"),
               "; ".join(changes)))


def _remember_update_intent(slot: dict, version: str, report: dict,
                            changes: list[str]) -> dict:
    """#11589: persist the update intent before any delivery.

    A new change set (signature) resets the served recipients; retrying the
    same signature keeps them so only the missing recipients are mailed.
    """
    version = str(version or "").strip()
    signature = "%s|%s" % (report.get("tag") or "", ";".join(changes))
    entries = slot.get(RECONCILIATION_NOTICES_KEY)
    if not isinstance(entries, dict):
        entries = {}
        slot[RECONCILIATION_NOTICES_KEY] = entries
    entry = entries.get(version)
    if not isinstance(entry, dict) or entry.get("signature") != signature:
        entry = {"signature": signature, "changes": list(changes), "recipients": []}
        entries[version] = entry
    while len(entries) > RECONCILIATION_KEEP:
        victim = next(key for key in entries if key != version)
        del entries[victim]
    return entry


def send_reconciliation_update(cfg, db, project: ProjectRelease, state: dict,
                               slot: dict, report: dict, body: str,
                               changes: list[str]) -> dict:
    """#11589: mail an explicit update once per version and change set.

    The witness is separate from the release notice: the first notice stays
    the release's one announcement, while a reconciliation that really
    changed something (staging relaunched or resumed, notes regenerated)
    says so as an update. A partial delivery retries only the missing
    recipients for the same change set.

    Delivery strategy (relecture #60752): the pending update is written to
    disk before the first send, so a total delivery failure or a crash before
    the witness leaves the intent readable on the next pass after reload and
    the update resumes. The witness is written only after a successful send;
    an interruption between the send and that write repeats the update on
    recovery (at-least-once, bounded to the crash window) rather than losing
    it, and the body marks it as an update, never as a second release notice.
    """
    version = str(report.get("version") or "").strip()
    if version in ("", "?"):
        return send_report(cfg, db, project, body, report, urgent=False, info=True)
    if not changes:
        return {}
    entry = _remember_update_intent(slot, version, report, changes)
    served = [str(name) for name in (entry.get("recipients") or []) if name]
    targets = report_recipients(cfg, db, project)
    missing = [name for name in targets if name not in set(served)]
    if not missing:
        return {}
    # Persist the pending intent (with its change set) before any send.
    save_state(cfg, state)
    kwargs = {"only": missing} if served else {}
    result = send_report(cfg, db, project, body, report, urgent=False, info=True,
                         **kwargs)
    if isinstance(result, dict):
        delivered = [name for name in missing if result.get(name)]
    else:
        delivered = list(missing)
    if delivered:
        entry["recipients"] = served + [name for name in delivered
                                         if name not in served]
        # The update carries the whole report and serves as the release notice
        # for a recipient the first one never reached.
        record_release_notice(slot, version, delivered, "info")
        save_state(cfg, state)
    return result


def prepare_reconciliation(cfg, db, project: ProjectRelease, report: dict,
                           state: dict, state_slot: dict, staging: dict | None,
                           at: float) -> dict | None:
    """#11589: classify a reconciled pass (first, unchanged, update).

    A reconciliation of an already announced tag with the same commit and the
    same staging request is a no-change pass: it is written to the JSON report
    and no new mail leaves. A real change is recorded as an explicit update.
    """
    if report.get("result") != "reconciled" \
            and not isinstance(report.get("reconciliation"), dict):
        return None
    meta = report.get("reconciliation")
    meta = dict(meta) if isinstance(meta, dict) else {}
    version = str(report.get("version") or meta.get("version") or "").strip()
    tag = str(meta.get("tag") or report.get("tag") or "")
    sha = str(meta.get("release_sha") or report.get("release_sha") or "")
    meta.update(tag=tag, release_sha=sha)
    if version in ("", "?"):
        report["reconciliation"] = meta
        return meta
    known = _known_reconciliation(state_slot, version)
    prior_announced = any(notice_recipients_done(state_slot, version, kind)
                          for kind in RELEASE_NOTICE_KINDS) \
        or _legacy_announced(state_slot, version, report, at)
    changes = [str(change) for change in (meta.get("changes") or []) if change]
    notes_regenerated = bool(meta.get("notes_regenerated"))
    notes_fp = str(meta.get("notes") or "")
    if notes_regenerated:
        if known.get("notes") != notes_fp \
                and "notes de version régénérées" not in changes:
            changes.append("notes de version régénérées")
    current_request = None
    if staging and staging.get("queued"):
        current_request = str(staging.get("request") or "") or None
    done = bool(staging and not staging.get("queued")
                and staging.get("exit") is not None
                and staging.get("exit") == 0)
    if "staging_request" in known:
        previous_request = known.get("staging_request") or None
    elif state_slot.get("staging_queued_cutoff") == at:
        previous_request = state_slot.get("staging_queued_request") or None
    elif isinstance(state_slot.get("last_staging"), dict) \
            and state_slot["last_staging"].get("queued"):
        previous_request = state_slot["last_staging"].get("request") or None
    else:
        previous_request = None
    if current_request and prior_announced \
            and previous_request != current_request:
        if previous_request:
            change = "staging repris (demande %s)" % current_request
        else:
            change = "staging lancé (demande %s)" % current_request
        if change not in changes:
            changes.append(change)
    elif meta.get("staging_launched") and prior_announced \
            and not known.get("staging_done"):
        change = "staging repris" if previous_request else "staging lancé"
        if change not in changes:
            changes.append(change)
    if db is not None:
        pending = _notice_update_entry(state_slot, version)
        pending_changes = [str(change) for change in (pending.get("changes") or [])
                           if change]
        if pending_changes:
            served = {str(name) for name in (pending.get("recipients") or [])
                      if name}
            targets = report_recipients(cfg, db, project)
            if any(name not in served for name in targets):
                # Resume a pending update (total failure, or crash before its
                # witness was written): keep its change set ahead of any new
                # change detected in this pass.
                prior_announced = True
                changes = pending_changes + [change for change in changes
                                             if change not in pending_changes]
    meta.update({
        "tag": tag, "release_sha": sha,
        "version": version,
        "already_announced": prior_announced,
        "changed": bool(changes),
        "changes": changes,
        "state": ("update" if prior_announced and changes
                  else "unchanged" if prior_announced else "first"),
        "notes": notes_fp,
        "notes_regenerated": notes_regenerated,
        "staging_request": (current_request if current_request is not None
                            else previous_request),
        "staging_done": done,
    })
    report["reconciliation"] = meta
    deviations = report.setdefault("deviations", [])
    reconciled_line = "reconciled an existing tag created at/after the cutoff"
    if report.get("result") == "reconciled" and reconciled_line not in deviations:
        deviations.insert(0, reconciled_line)
    for change in changes:
        line = ("mise à jour : %s" % change) if prior_announced else change
        if line not in deviations:
            deviations.append(line)
    _remember_reconciliation(state_slot, version, meta)
    if prior_announced and changes:
        # The pending intent lands in the same state write as the
        # reconciliation memory, before finish() mails anything.
        _remember_update_intent(state_slot, version, report, changes)
    if db is not None and _legacy_announced(state_slot, version, report, at):
        recipients = report_recipients(cfg, db, project)
        if recipients:
            record_release_notice(state_slot, version, recipients, "info")
            save_state(cfg, state)
    return meta


def write_report(cfg, project: ProjectRelease, report: dict) -> str:
    folder = os.path.join(cfg.state_dir, "release", "reports")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    stamp = _dt.datetime.fromtimestamp(report["cutoff_at"]).strftime("%Y%m%d-%H%M")
    path = os.path.join(folder, "%s-%s.json" % (report["version"], stamp))
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return path


def _acquire_target(db, project: ProjectRelease) -> tuple[str, str, int]:
    """Wait, bounded, for the target lease shared with the train (#2446).

    A packet CI may hold it for tens of minutes; never force, never share an
    epoch. The owner is unique to this release, so the holder can be told
    apart in `merge_locks`.
    """
    key = land.lock_key(project, project.target)
    owner = "release:" + uuid.uuid4().hex
    deadline = time.monotonic() + project.lock_wait_s
    while True:
        epoch = storage.of(db).work.land_lock(key, owner, project.lock_ttl_s)
        if epoch is not None:
            return key, owner, epoch
        if time.monotonic() >= deadline:
            raise ReleaseBusy("target lease %s still held after %ss"
                              % (key, int(project.lock_wait_s)))
        time.sleep(5.0)


@contextlib.contextmanager
def packet_lease(db, project: ProjectRelease):
    """#9861 (review #51223): one attempt at the target lease, held for the
    `with` block, never waited for in a tick. Yields `{held, holder, key,
    owner, epoch}`: `held` False with `holder` when a packet holds it (the
    tick waits, nothing consumed); without a database there is no lease and
    `held` is True."""
    if db is None:
        yield {"held": True, "holder": None, "key": None, "owner": None, "epoch": None}
        return
    key = land.lock_key(project, project.target)
    owner = "release:" + uuid.uuid4().hex
    epoch = storage.of(db).work.land_lock(key, owner, project.lock_ttl_s)
    if epoch is None:
        holder = storage.of(db).work.land_holder(key) or {}
        yield {"held": False, "holder": holder.get("owner"), "key": key,
               "owner": None, "epoch": None}
        return
    try:
        yield {"held": True, "holder": None, "key": key, "owner": owner, "epoch": epoch}
    finally:
        # freed again after an early unlock (landing) is a no-op at this epoch
        storage.of(db).work.land_unlock(key, owner, epoch)


def execute(cfg, db, project: ProjectRelease, *, now: float | None = None,
            force: bool = False, no_staging: bool = False,
            version: str | None = None, force_reason=None, force_authorize=None) -> dict:
    """One release attempt; the report is the durable answer."""
    now = time.time() if now is None else float(now)
    state = load_state(cfg)
    state_slot = project_state(state, project.name)
    # #8182: a GitHub quota rejection stores the reset plus a margin. Every
    # tick before it is a quiet no-op; no engine call, no new alert.
    wait_until = float(state_slot.get("quota_wait_until") or 0.0)
    if not force and wait_until > now:
        return {"schema": SCHEMA, "result": "waiting-quota",
                "project": project.name, "resume_at": wait_until,
                "completed_at": now}
    provider = release_provider(project.model)
    if provider is not None:
        options = dict(now=now, force=force, no_staging=no_staging, version=version)
        if force_reason is not None:
            options.update(force_reason=force_reason, force_authorize=force_authorize)
        return provider.execute(cfg, db, project, **options)
    rules, source = compiled_rules(cfg, project.name)
    project = with_staging_topology(cfg, project)
    if packet_trigger(rules):
        gate = _packet_gate(cfg, db, project, rules, now=now, force=force,
                            state=state, state_slot=state_slot)
        if "result" in gate:
            return gate
        lock = os.path.join(cfg.state_dir, "release", "release.lock")
        with _locked(lock), packet_lease(db, project) as lease:
            if not lease["held"]:
                return {"trigger": "packet-merge", "result": "waiting-packet",
                        "cutoff_at": gate["at"], "label": gate["label"],
                        "packet_merge": gate["merge"], "holder": lease["holder"]}
            # review #51223: the first gate read the holder before the lock; a
            # packet may have merged since. The slot and the head are selected
            # again under the lease, which the release keeps until it lands.
            gate = _packet_gate(cfg, db, project, rules, now=now, force=force,
                                state=state, state_slot=state_slot, leased=True)
            if "result" in gate:
                return gate
            return _execute_locked(cfg, db, project, now=now, force=force,
                                   no_staging=no_staging, version=version,
                                   at=gate["at"], label=gate["label"], rules=rules,
                                   source=source, state=state, state_slot=state_slot,
                                   packet_merge=gate["merge"], lease=lease,
                                   packet_head=gate["head"])
    at, label = cutoff_slot(rules, now)
    if not force and float(state_slot.get("last_cutoff") or 0) >= at:
        return {"result": "already-recorded", "cutoff_at": at, "label": label}
    due_slot = due(rules, now, state_slot, project.window_s)
    if not force and due_slot is None:
        return {"result": "not-due", "cutoff_at": at, "label": label}
    if not force and due_slot and due_slot.get("missed"):
        fetch(project.repo, project.remote, project.target)
        if recent_tag(project.repo, "%s/%s" % (project.remote, project.target), at, now):
            # This cutoff's tag is published (staging lock or crash after the
            # push): reconcile it late, never report "nothing published".
            due_slot = dict(due_slot, missed=False)
    if not force and due_slot and due_slot.get("missed"):
        state_slot["last_cutoff"] = at
        state_slot["last_result"] = "missed"
        state_slot["last_label"] = label
        save_state(cfg, state)
        report = {"schema": SCHEMA, "result": "missed", "cutoff_at": at, "label": label,
                  "project": project.name, "canon_commit": source.commit,
                  "completed_at": time.time(),
                  "message": "cutoff missed: the tick started more than %ss after it"
                             % int(project.window_s)}
        failure = state_slot.get("last_error")
        failure_at = float(state_slot.get("last_error_at") or 0)
        detail = ""
        if failure and at <= failure_at <= now:
            report["attempt_error"] = failure
            report["message"] = "cutoff failed in its window: %s" % failure
            detail = " Échec pendant la fenêtre : %s." % failure
        if db is not None:
            send_report(cfg, db, project, "Release %s NON faite : coupure %s du %s manquée "
                        "(démarrage hors fenêtre de %ss). Rien n'a été publié ni déployé."
                        % (project.name, label, cutoff_date(at, rules),
                           int(project.window_s)) + detail, report, urgent=True)
        return report

    lock = os.path.join(cfg.state_dir, "release", "release.lock")
    with _locked(lock):
        return _execute_locked(cfg, db, project, now=now, force=force,
                               no_staging=no_staging, version=version, at=at,
                               label=label, rules=rules, source=source, state=state,
                               state_slot=state_slot)


def _packet_gate(cfg, db, project: ProjectRelease, rules, *, now: float, force: bool,
                 state: dict, state_slot: dict, leased: bool = False) -> dict:
    """#9861: `{at, label}` when the newest packet merge is to be released now,
    otherwise the quiet report of why this tick waits.

    Nothing is consumed by a wait: the debounce, a packet holding the target
    lease (its CI is running: the release follows its merge) and the head's
    CI are read again at the next tick. A merge already inside the latest tag
    is recorded once; a tag created after it and still inside the window is
    reconciled like a cutoff's (crash after the push). `leased`: read under
    the target lease, which this release holds (review #51223).
    """
    fetch(project.repo, project.remote, project.target)
    ref = "%s/%s" % (project.remote, project.target)
    merge = last_packet_merge(project.repo, ref, _merge_patterns(project),
                              db=db, repository=getattr(project, "github", ""))
    if merge is None:
        return {"result": "not-due", "trigger": "packet-merge",
                "reason": "no packet merge on %s" % project.target}
    at, label = merge["at"], packet_label(merge)
    base = {"trigger": "packet-merge", "cutoff_at": at, "label": label,
            "packet_merge": merge["sha"]}
    slot = {"at": at, "label": label, "merge": merge["sha"],
            "head": commit_of(project.repo, ref)}
    if force:
        return slot
    if float(state_slot.get("last_cutoff") or 0) >= at:
        return dict(base, result="already-recorded")
    latest = latest_tag(project.repo, ref)
    if latest and is_ancestor(project.repo, merge["sha"], latest["commit"]):
        if latest["at"] >= at - TAG_MARGIN_S and now - latest["at"] <= project.window_s:
            return slot
        # #10743 : the tag exists, but a staging that never proved it (busy
        # window expired, crash, ...) must be reconciled, never consumed as
        # already-released. Returning the slot sends the tag through the
        # normal reconciliation path, which runs or waits for staging.
        if not _staging_attested(project, latest["commit"], db=db):
            return slot
        state_slot["last_cutoff"] = at
        state_slot["last_result"] = "already-released"
        state_slot["last_label"] = label
        save_state(cfg, state)
        return dict(base, result="already-released", tag=latest["tag"])
    if due(rules, now, state_slot, slot=(at, label)) is None:
        debounce = float(getattr(rules, "release_debounce_seconds", 0) or 0)
        return dict(base, result="debounce", resume_at=at + debounce)
    if db is not None and not leased:
        holder = storage.of(db).work.land_holder(land.lock_key(project, project.target))
        if holder:
            return dict(base, result="waiting-packet", holder=holder.get("owner"))
    return slot


def packet_head_wait(cfg, db, project: ProjectRelease, *, head: str, reading: dict,
                     at: float, label: str, state: dict, state_slot: dict,
                     started: float, canon_commit: str, version: str | None) -> dict:
    """#9861: the target head is not green itself (nor by its packet's tree):
    no release of an older green commit. A running CI waits quietly; a proven
    red is reported once per head, and the next merge or a green rerun
    releases. Shared with the release models (Nexlink, review #51223)."""
    reading = reading or {}
    red = bool(reading.get("negative") or reading.get("required_negative")
               or reading.get("failed"))
    report = {"schema": SCHEMA, "trigger": "packet-merge",
              "result": "refused-red" if red else "waiting-ci",
              "project": project.name, "target_head": head,
              "cutoff_at": at, "label": label, "ci": reading,
              "started_at": started, "completed_at": time.time(),
              "canon_commit": canon_commit}
    if not red or state_slot.get("last_red_head") == head:
        return report
    state_slot["last_red_head"] = head
    save_state(cfg, state)
    report["report_path"] = write_report(cfg, project, dict(report, version=version))
    if db is not None:
        send_report(cfg, db, project,
                    "Release %s en attente : la tête %s de %s est rouge (CI %s) après "
                    "la fusion du %s. Aucun tag, aucun déploiement ; la release part "
                    "dès que la tête est verte."
                    % (project.name, head[:12], project.target,
                       ci_state_text(reading), label), report, urgent=True)
    return report


def _execute_locked(cfg, db, project: ProjectRelease, *, now: float, force: bool,
                    no_staging: bool, version: str | None, at: float, label: str,
                    rules, source, state: dict, state_slot: dict,
                    packet_merge: str | None = None, lease: dict | None = None,
                    packet_head: str | None = None) -> dict:
    """The body of a release, under the local lock and the target lease.

    #9861 (review #51223): under `packet-merge`, `lease` is the target lease
    taken before the slot was selected; it is renewed, not taken again, to
    land, and a refused push does not consume the slot (the next tick
    retries the same packet)."""
    started = time.time()
    # Durable reconciliation: a tag created at/after the cutoff means that
    # cutoff was already released (manual release, second host, crash).
    fetch(project.repo, project.remote, project.target)
    target_head = commit_of(project.repo, "%s/%s" % (project.remote, project.target))
    recent_ref = "%s/%s" % (project.remote, project.target)
    recent = None if force else recent_tag(project.repo, recent_ref, at, now)
    if recent and packet_merge and not is_ancestor(project.repo, packet_merge,
                                                   recent["commit"]):
        # #9861: a tag from just before the merge is not this slot's release
        recent = None
    if recent:
        release_sha, version_out = recent["commit"], recent["version"]
        from . import staging_pending
        active = staging_pending.regressions(project, release_sha, db=db)
        if active:
            return _kept_active(cfg, db, project, state, state_slot, at, label,
                                release_sha, active, source.commit)
        older = [row for row in tags(project.repo, release_sha)
                 if row["tag"] != recent["tag"]]
        previous = older[0] if older else None
        notes_path = "%s/%s.md" % (NOTES_DIR, version_out)
        notes = (_git(project.repo, "show", "%s:%s" % (release_sha, notes_path)).stdout
                 or "") if _git(project.repo, "cat-file", "-e",
                                "%s:%s" % (release_sha, notes_path)).returncode == 0 else ""
        since = previous["commit"] if previous else release_sha
        packets, direct = packets_between(project.repo, since, release_sha, db=db,
                                          target_branch=project.target)
        migrations = migrations_between(project.repo, since, release_sha)
        included = sorted({lot for packet in packets for lot in packet.units}
                          | {lot for row in direct for lot in row["lots"]})
        notes_regenerated = not notes
        if notes_regenerated:
            notes, included, _ = generate_notes(
                project=project, repo=project.repo, since=since, target=release_sha,
                version=version_out, cutoff_label=label, cutoff_at=at, rules=rules,
                previous=previous, floor="patch", floor_reason="reconciled release",
                packets=packets, direct=direct, migrations=migrations,
                version_bump=project.version_bump)
        reconciled = ["reconciled an existing tag created at/after the cutoff"]
        ensure_github_release(project, recent["tag"], version_out, notes,
                              release_sha, reconciled)
        staging = (None if no_staging else
                   _staging_step(project, release_sha, included, cfg.state_dir, db=db))
        staging_launched = bool(
            staging and not staging.get("queued") and not staging.get("skipped")
            and staging.get("exit") == 0)
        report = {"schema": SCHEMA, "result": "reconciled", "project": project.name,
                  "version": version_out, "tag": recent["tag"],
                  "release_sha": release_sha, "target_head": target_head,
                  "cutoff_at": at, "label": label, "canon_commit": source.commit,
                  "previous": previous, "staging": staging,
                  "started_at": started,
                  "deviations": reconciled,
                  "reconciliation": {
                      "tag": recent["tag"], "release_sha": release_sha,
                      "version": version_out,
                      "notes": _notes_fingerprint(notes),
                      "notes_regenerated": notes_regenerated,
                      "staging_launched": staging_launched}}
        return finish(cfg, db, project, report, state, state_slot, at, label, rules,
                      previous, None, staging, no_staging)

    plan = build_plan(cfg, project, now=now, version=version, db=db, slot=(at, label))
    # #3186 : un run de la tête jamais conclu n'est pas une preuve ; il est
    # relancé une fois, la release suit le dernier vert.
    reruns = rerun_head(project, plan)
    if packet_head and plan.head != packet_head:
        # a commit outside the packet train moved the target under the lease:
        # read again at the next tick, nothing consumed
        return {"schema": SCHEMA, "trigger": "packet-merge", "result": "head-moved",
                "project": project.name, "cutoff_at": at, "label": label,
                "target_head": plan.head, "selected_head": packet_head,
                "completed_at": time.time()}
    # review #51223 B3: without any green ancestor the base is the head
    # itself; the head's own proof (or its packet's tree) is what is checked
    if packet_trigger(rules) and not force and not plan.kept_active \
            and (plan.base != plan.head or not plan.green):
        return packet_head_wait(cfg, db, project, head=plan.head, reading=plan.ci,
                                at=at, label=label, state=state, state_slot=state_slot,
                                started=started, canon_commit=plan.canon_commit,
                                version=plan.version)
    if plan.kept_active:
        return _kept_active(cfg, db, project, state, state_slot, at, label,
                            plan.base, plan.kept_active, plan.canon_commit)
    if not plan.green and not plan.last_green:
        state_slot["last_cutoff"] = at
        state_slot["last_result"] = "refused-no-green"
        state_slot["last_label"] = label
        state_slot.pop("last_error", None)
        state_slot.pop("last_error_key", None)
        report = {"schema": SCHEMA, "result": "refused-no-green",
                  "project": project.name, "version": plan.version,
                  "target_head": plan.head, "cutoff_at": at, "label": label,
                  "ci": plan.ci, "started_at": started,
                  "deviations": ["no green first-parent commit: nothing to tag"]
                  + _unconcluded_deviation(plan, reruns),
                  "canon_commit": plan.canon_commit}
        if reruns:
            report["reruns"] = reruns
        report["completed_at"] = time.time()
        report["duration_s"] = round(report["completed_at"] - started, 1)
        report["report_path"] = write_report(cfg, project, report)
        save_state(cfg, state)
        if db is not None:
            send_report(cfg, db, project,
                        "Release %s NON faite : aucune tête verte sur %s à la coupure "
                        "%s (tête %s, CI %s). Aucun tag, aucun déploiement."
                        % (plan.version, project.target, label, plan.head[:12],
                           "verte" if plan.ci.get("green") else "non verte"),
                        report, urgent=True)
        return report

    if plan.empty:
        state_slot["last_cutoff"] = at
        state_slot["last_result"] = "nothing-new"
        state_slot["last_label"] = label
        state_slot.pop("last_error", None)
        state_slot.pop("last_error_key", None)
        report = {"schema": SCHEMA, "result": "nothing-new", "project": project.name,
                  "version": plan.version, "tag": plan.previous["tag"],
                  "release_sha": plan.previous["commit"], "target_head": plan.head,
                  "base": plan.base, "cutoff_at": at, "label": label, "ci": plan.ci,
                  "started_at": started,
                  "deviations": ["nothing new since %s: no tag, no staging"
                                 % plan.previous["tag"]]
                  + _unconcluded_deviation(plan, reruns),
                  "canon_commit": plan.canon_commit}
        if reruns:
            report["reruns"] = reruns
        report["completed_at"] = time.time()
        report["duration_s"] = round(report["completed_at"] - started, 1)
        report["report_path"] = write_report(cfg, project, report)
        save_state(cfg, state)
        if db is not None:
            send_report(cfg, db, project,
                        "Release non faite à la coupure %s : rien de nouveau depuis %s "
                        "(base %s, tête %s, CI %s). Aucun tag, aucun déploiement."
                        % (label, plan.previous["tag"], plan.base[:12], plan.head[:12],
                           "verte" if reading_is_green(plan.ci) else "non verte"),
                        report, info=True)
        return report

    deviations = _unconcluded_deviation(plan, reruns)
    # #5627 : lu avant la release (citée dans ses notes), écrit après elle
    groups = correction_groups(plan, db) if plan.ci.get("inconclusive") else []
    consigned = [text for group in groups if not group.get("cancelled")
                 for text in group["checks"]]
    if consigned:
        deviations.append(
            "tête %s: checks non concluants non bloquants (%s) — consignés, lot de "
            "correction ouvert" % (plan.head[:12], ", ".join(consigned)))
    deviations += _cancel_deviation(plan, groups)
    if plan.tree_green:
        deviations.append(
            "tête %s: CI %s, arbre identique à la tête de paquet %s "
            "(suite complète verte, %s)"
            % (plan.head[:12], ci_state_text(plan.ci), plan.tree_green["head"][:12],
               ", ".join(run["url"] or "run %s" % run["id"]
                         for run in plan.tree_green["runs"])))
    elif not plan.green:
        deviations.append("tête %s non verte: release sur le dernier commit vert %s"
                          % (plan.head[:12], plan.base[:12]))
    migration_paths = ["src/ameesh/migrations/" + name for name in plan.migrations]
    if migration_paths:
        try:
            staging_migration_guard(project.name, project.repo, plan.base,
                                    migration_paths, cfg=cfg, db=db)
        except TransientReleaseError:
            raise
        except ReleaseError as exc:
            state_slot["last_cutoff"] = at
            state_slot["last_result"] = "refused-staging-migrations"
            state_slot["last_label"] = label
            state_slot["last_error"] = str(exc)
            state_slot["last_error_cutoff"] = at
            state_slot["last_error_at"] = time.time()
            report = {"schema": SCHEMA, "result": "refused-staging-migrations",
                      "project": project.name, "version": plan.version,
                      "target_head": plan.head, "base": plan.base,
                      "cutoff_at": at, "label": label,
                      "migrations": plan.migrations,
                      "canon_commit": plan.canon_commit, "ci": plan.ci,
                      "started_at": started, "deviations": [str(exc)]}
            report["completed_at"] = time.time()
            report["duration_s"] = round(report["completed_at"] - started, 1)
            report["report_path"] = write_report(cfg, project, report)
            save_state(cfg, state)
            if db is not None:
                send_report(cfg, db, project,
                            "Release %s NON faite : la garde staging-migrations refuse "
                            "l'arbre candidat %s sur %s à la coupure %s. %s Aucun tag "
                            "publié, aucune remise au staging ; corriger les déclarations "
                            "ou décisions manquantes puis relancer le pilote."
                            % (plan.version, plan.base[:12], project.target, label, exc),
                            report, urgent=True)
            return report
    version_sha = create_version_commit(project, plan, cfg=cfg, db=db)
    push_error = None
    landed = None
    if lease is not None and lease["epoch"] is not None:
        key, owner = lease["key"], lease["owner"]
        epoch = storage.of(db).work.land_lock(key, owner, project.lock_ttl_s,
                                              epoch=lease["epoch"])
    elif lease is None and db is not None:
        key, owner, epoch = _acquire_target(db, project)
    else:
        key = owner = epoch = None
    if lease is not None and lease["epoch"] is not None and epoch is None:
        # never landed without the lease: a packet may hold the target now
        push_error = TransientReleaseError(
            "target lease %s lost before landing (expired, taken by a packet)" % key)
    try:
        if push_error is None:
            try:
                landed = land_release(project, plan, version_sha, plan.version)
            except TransientReleaseError:
                # One recomputation, as the pilot asked; a second refusal is a
                # report, never a force.
                try:
                    landed = land_release(project, plan, version_sha, plan.version)
                except TransientReleaseError as exc:
                    push_error = exc
    finally:
        if epoch is not None:
            storage.of(db).work.land_unlock(key, owner, epoch)
    if push_error is not None and packet_merge:
        # review #51223: a transient refusal (lease lost, target moved) is
        # retried with the same packet at the next tick, said once per head
        state_slot["last_result"] = "refused-push"
        state_slot["last_label"] = label
        report = {"schema": SCHEMA, "trigger": "packet-merge", "result": "refused-push",
                  "project": project.name, "version": plan.version,
                  "release_sha": version_sha, "target_head": plan.head,
                  "cutoff_at": at, "label": label, "canon_commit": plan.canon_commit,
                  "ci": plan.ci, "started_at": started, "retry": True,
                  "deviations": [str(push_error)], "completed_at": time.time()}
        if state_slot.get("last_push_refused_head") == plan.head:
            save_state(cfg, state)
            return report
        state_slot["last_push_refused_head"] = plan.head
        report["report_path"] = write_report(cfg, project, report)
        save_state(cfg, state)
        if db is not None:
            send_report(cfg, db, project,
                        "Release %s non landée sur %s (%s) : la poussée a été refusée. "
                        "Aucun tag publié ; le créneau n'est pas consommé, la release "
                        "est retentée au prochain tic. %s"
                        % (plan.version, project.target, label, push_error), report,
                        info=True)
        return report
    if push_error is not None:
        state_slot["last_cutoff"] = at
        state_slot["last_result"] = "refused-push"
        state_slot["last_label"] = label
        state_slot.pop("last_error", None)
        state_slot.pop("last_error_key", None)
        report = {"schema": SCHEMA, "result": "refused-push", "project": project.name,
                  "version": plan.version, "release_sha": version_sha,
                  "target_head": plan.head, "cutoff_at": at, "label": label,
                  "canon_commit": plan.canon_commit, "ci": plan.ci,
                  "started_at": started, "deviations": [str(push_error)]}
        report["completed_at"] = time.time()
        report["duration_s"] = round(report["completed_at"] - started, 1)
        report["report_path"] = write_report(cfg, project, report)
        save_state(cfg, state)
        if db is not None:
            send_report(cfg, db, project,
                        "Release %s NON landée : deux refus de la poussée atomique sur "
                        "%s à la coupure %s. Aucun tag n'a été publié ; le commit de "
                        "version local %s reste réutilisable. %s"
                        % (plan.version, project.target, label, version_sha[:12],
                           push_error), report, urgent=True)
        return report
    tag = landed["tag"]
    fetch(project.repo, project.remote, project.target)
    ensure_github_release(project, tag, plan.version, plan.notes, version_sha, deviations)
    if consigned and db is not None:
        # #3085 : la release est publiée ; le suivi du non concluant s'ouvre
        # après elle, il ne la retient ni ne la défait.
        _open_correction(db, project, plan, groups)
    # Staging deploys the tag's commit V (the green content), never the main
    # head; `origin/main` now contains the landing merge M when main was red.
    staging = (None if no_staging else
               _staging_step(project, version_sha, plan.included, cfg.state_dir, db=db))
    if plan.floor != "patch":
        deviations.append("version level %s: %s" % (plan.floor, plan.floor_reason[:300]))
    report = {"schema": SCHEMA, "result": "released", "project": project.name,
              "version": plan.version, "tag": tag, "release_sha": version_sha,
              "landing_sha": landed["landing"], "target_head": plan.head,
              "base": plan.base,
              "cutoff_at": at, "label": label,
              "canon_commit": plan.canon_commit, "floor": plan.floor,
              "floor_reason": plan.floor_reason, "previous": plan.previous,
              "packets": [dataclasses.asdict(packet) for packet in plan.packets],
              "direct": plan.direct, "included": plan.included,
              "excluded": plan.excluded, "migrations": plan.migrations,
              "notes": plan.notes, "staging": staging, "started_at": started,
              "tree_green": plan.tree_green,
              "deviations": deviations}
    if reruns:
        report["reruns"] = reruns
    return finish(cfg, db, project, report, state, state_slot, at, label, rules,
                  plan.previous, plan, staging, no_staging)


def _kept_active(cfg, db, project, state, slot, at, label, candidate, active,
                 canon_commit):
    """Durable no-op: a cutoff never rolls staging back (#3291).

    #10453 (review cx2 on 278767b8b428): a candidate that is merely **older**
    (an ancestor of every active host's commit) asks no gesture and is
    reported passively. A candidate that **diverges** from an active host
    (neither contains the other), or whose ancestry cannot be read, is a
    real block: this path tags nothing, deploys nothing and consumes the
    slot, so its report keeps waking the recipient."""
    divergent = _divergent_hosts(project, candidate, active)
    report = {"schema": SCHEMA, "result": "kept-active", "project": project.name,
              "cutoff_at": at, "label": label, "candidate": candidate,
              "active": active, "divergent": divergent,
              "canon_commit": canon_commit,
              "completed_at": time.time(),
              "deviations": ["candidate does not contain the active hosts' content; "
                             "no tag, no staging"]}
    slot.update(last_cutoff=at, last_result="kept-active", last_label=label)
    save_state(cfg, state)
    report["report_path"] = write_report(cfg, project, dict(report, version="kept-active"))
    if db is not None:
        if divergent:
            send_report(cfg, db, project,
                        "Coupure %s : actif conservé, candidate %s divergente du "
                        "staging actif (%s). Aucun tag, aucun déploiement, créneau "
                        "consommé : un geste est dû." % (
                            label, candidate[:12],
                            ", ".join("%s %s" % (host, str(sha)[:12])
                                      for host, sha in sorted(divergent.items()))),
                        report)
        else:
            send_report(cfg, db, project,
                        "Coupure %s : actif conservé, candidate %s plus ancienne que "
                        "le staging actif. Aucun tag, aucun déploiement."
                        % (label, candidate[:12]), report, info=True)
    return report


def _divergent_hosts(project, candidate: str, active) -> dict:
    """#10453: the active hosts whose commit does not contain `candidate`.

    The candidate is merely older on a host when it is an ancestor of that
    host's active commit; otherwise (diverging histories, unreadable commit
    or ancestry) the host is divergent — doubt keeps the wake-up."""
    out = {}
    for host, sha in (active or {}).items():
        try:
            result = _git(project.repo, "merge-base", "--is-ancestor",
                          candidate, str(sha))
            older = result.returncode == 0
        except Exception:  # noqa: BLE001 - an unreadable ancestry is doubt
            older = False
        if not older:
            out[host] = sha
    return out


def _staging_step(project: ProjectRelease, release_sha: str, included: list[int],
                  state_dir: str, db=None) -> dict:
    """Run staging; a lock conflict retries, a timeout is reported as a gap."""
    from . import staging_pending
    if staging_pending.regressions(project, release_sha, db=db):
        raise ReleaseError("staging candidate would roll back active content (#3291)")
    try:
        result = maybe_staging(project, release_sha, included, state_dir, db=db)
    except ReleaseBusy:
        raise
    except TransientReleaseError as exc:
        return {"exit": None, "duration_s": 0.0, "log": "", "summary": [],
                "attestation": None, "error": str(exc)}
    if result.get("queued"):
        # #6520: the elected executor owns the sequence and its request is a
        # normal handoff, not a lock conflict. The tag is durable; the next
        # tick reconciles it and waits for the attestation.
        result["exit"] = None
        return result
    if result.get("exit") == 75:
        # staging.sh's single-operator lock, or its exclusive shared start
        # (#4885): another sequence is running, on any path or host. Not a
        # release failure; the next tick reconciles the tag and retries.
        raise ReleaseBusy(_staging_busy_text(
            project, db, "staging is running (code 75, single-operator lock)"))
    return result


def staging_local_host() -> str:
    """The host `staging.sh` runs on, by its own rule (#3848): HOTE_LOCAL,
    otherwise AMEESH_HOST / AGENT_MESH_HOST, otherwise the config `host`,
    otherwise the short hostname."""
    for name in ("HOTE_LOCAL", "AMEESH_HOST", "AGENT_MESH_HOST"):
        value = os.environ.get(name, "").strip()
        if value:
            return value.lower()
    path = (os.environ.get("AMEESH_CONFIG") or os.environ.get("AGENT_MESH_CONFIG")
            or os.path.expanduser("~/.config/ameesh/config.json"))
    try:
        with open(path, encoding="utf-8") as stream:
            host = json.load(stream).get("host")
    except (OSError, ValueError, AttributeError):
        host = None
    if isinstance(host, str) and host.strip():
        return host.strip().lower()
    return os.uname().nodename.split(".")[0].lower()


def cutoff_tag(project: ProjectRelease, cutoff_at: float, now: float) -> dict | None:
    """#6520: the tag a cutoff already published, read before any alarm."""
    try:
        return recent_tag(project.repo, "%s/%s" % (project.remote, project.target),
                          cutoff_at, now)
    except Exception:  # noqa: BLE001 - a diagnostic read never masks the error
        return None


def _tags_by_commit(project: ProjectRelease) -> dict:
    """The known tags by commit, for naming a staging holder's version."""
    try:
        rows = tags(project.repo, "%s/%s" % (project.remote, project.target))
    except Exception:  # noqa: BLE001 - a diagnostic read never masks the error
        return {}
    out = {}
    for row in rows:
        out.setdefault(row["commit"], row)
    return out


def _staging_execution_holder(db, options: dict) -> dict | None:
    """The live execution lease of an elected staging key, or None."""
    try:
        return storage.of(db).work.land_holder("staging-execution:" + options["key"])
    except Exception:  # noqa: BLE001 - a diagnostic read never masks a refusal
        return None


def _staging_request_active(request: dict | None, lease: dict | None,
                            sequences: dict | None = None, *,
                            start_timeout_s: float | None = None,
                            now: float | None = None) -> bool:
    """Whether a shared staging request proves live staging (#6520 review).

    A terminal or blocked request never does: its commit must not be lent to
    a lease an orphan execution still holds, and a blocked staging must stay
    an alarm. A queued handoff is active before any attempt; once a lease is
    held, the request counts only if the attempt recorded that execution
    (#6520 second review), so a foreign execution is never mistaken for the
    cutoff's staging.

    #6584: an older writer (N-1) does not write the request's `execution`
    field. A running request without it is not inactive by default: the live
    shared sequence of its own run, on the same commit and host, is the proof
    (#4880 log). The lease, when held, must name that same host.

    #6992: the executor holds the lease while it prepares (probe, fetch,
    # forge check, worktree) and writes `running` only after that; the shared
    # sequence log is empty for longer still. An N-1 pending request still
    # inside its own start deadline, or an N-1 running request younger than
    # the executor's start window (`start_timeout_s`) on the lease holder's
    # host, is that attempt before its first proof. Past those bounds, or on
    # another host, no sequence means no proof: a real orphan lease is still
    # alarmed.
    """
    if not isinstance(request, dict):
        return False
    if str(request.get("blocked_reason") or ""):
        return False
    state = str(request.get("state") or "")
    owner = str((lease or {}).get("owner") or "")
    execution = str(request.get("execution") or "")
    if state == "pending":
        if not lease:
            return True
        if execution:
            return bool(owner) and execution == owner
        # #6992: the N-1 writer records neither `execution` nor `host` before
        # its attempt. A pending request inside the start deadline it was
        # submitted with is the handoff the lease holder is preparing; past
        # the deadline it is no proof at all.
        deadline = request.get("deadline")
        moment = time.time() if now is None else now
        return (bool(owner) and isinstance(deadline, (int, float))
                and not isinstance(deadline, bool)
                and moment <= deadline)
    if state == "running":
        if execution:
            return bool(owner) and execution == owner
        # N-1 writer: attach the request to the lease by host and run, else
        # to the in-flight sequence alone. The expiry is not read here.
        run = str(request.get("run") or "")
        sequence = (sequences or {}).get(run) if run else None
        request_host = str(request.get("host") or "")
        if not sequence:
            # #6992: the start window of the lease holder's own attempt. The
            # settings reader always fills `start_timeout_s`; a caller that
            # omits it keeps the pre-#6992 rule (no window, no proof).
            owner_bits = owner.split(":")
            lease_host = owner_bits[1] if len(owner_bits) > 2 else ""
            started = request.get("started")
            window = float(start_timeout_s or 0.0)
            moment = time.time() if now is None else now
            return (window > 0 and bool(request_host)
                    and lease_host == request_host
                    and isinstance(started, (int, float))
                    and not isinstance(started, bool)
                    and 0 <= moment - started <= window)
        if str(sequence.get("sha") or "") != str(request.get("sha") or ""):
            return False
        sequence_host = str(sequence.get("host") or "")
        if request_host and sequence_host and request_host != sequence_host:
            return False
        if owner:
            owner_bits = owner.split(":")
            lease_host = owner_bits[1] if len(owner_bits) > 2 else ""
            if not request_host or lease_host != request_host:
                return False
        return True
    return False


def _staging_sequences(db) -> dict:
    """The live shared sequences by run (#6584); a diagnostic read only."""
    if db is None:
        return {}
    try:
        rows = storage.of(db).events.latest_type(
            staging_watch.EVENT, 60, staging_watch.LIMIT)
        return staging_watch.in_flight(rows)
    except Exception:  # noqa: BLE001 - a diagnostic read never blocks a report
        return {}


def staging_holders(project: ProjectRelease, db) -> list[dict]:
    """#6520: the live holders of the staging door, named for the report.

    Diagnostics only, never a guard: the elected execution lease
    (`merge_locks`), its shared request, then the shared sequence log. A
    holder a reader cannot see is not invented; the caller says so.

    A lease is only that request's staging when the running request records
    the same execution (new attempts) — a terminal or foreign request never
    lends its commit to an orphan lease (#6520 review). #6584: an N-1 request
    without `execution` is attached by its host and live run instead, and a
    live sequence merges into the entry it proves rather than being dropped.
    #6992: before its first sequence, that request is active for the
    executor's start window, so the attempt's first seconds are reported as
    staging, not as an orphan lease.
    """
    if db is None:
        return []
    holders: list[dict] = []
    sequences = _staging_sequences(db)
    run_leases: dict[str, str] = {}

    def add(holder: dict) -> None:
        if not holder:
            return
        for existing in holders:
            if (existing.get("execution") != holder.get("execution")
                    or existing.get("host") != holder.get("host")):
                continue
            # A blocked request is named aside: a live sequence never proves
            # that blocked handoff itself (#6520).
            if existing.get("blocked_reason") or holder.get("blocked_reason"):
                break
            # #6584: only the same commit may merge; a sequence of another
            # release keeps its own entry and never lends its activity.
            if (holder.get("sha") and existing.get("sha")
                    and holder["sha"] != existing["sha"]):
                break
            if holder.get("active") and not existing.get("active"):
                existing["active"] = True
            if (holder.get("state") == "running"
                    and existing.get("state") in ("", "held", "pending")):
                existing["state"] = "running"
            for field in ("sha", "started", "version", "tag", "expires_at",
                          "lease"):
                if not existing.get(field) and holder.get(field):
                    existing[field] = holder[field]
            return
        holders.append(holder)

    if project.staging_executor:
        try:
            from . import staging_executor
            options = staging_executor.settings(os.path.expanduser(project.staging_executor))
            if options.get("project") == project.name:
                request = staging_executor.latest(db, options["key"]) or {}
                lease = _staging_execution_holder(db, options)
                owner = str((lease or {}).get("owner") or "")
                owner_bits = owner.split(":")
                owner_host = owner_bits[1] if len(owner_bits) > 2 else ""
                owner_execution = owner_bits[2] if len(owner_bits) > 2 else ""
                state = str(request.get("state") or "")
                sha = str(request.get("sha") or "")
                request_host = str(request.get("host") or "")
                request_run = str(request.get("run") or "")
                # #10851: the lease execution names the holder across
                # pending → running → held; the attempt's run changes.
                request_bits = str(request.get("execution") or "").split(":")
                request_lease = request_bits[2] if len(request_bits) > 2 else ""
                lease_execution = owner_execution if lease else ""
                if request_run and request_lease:
                    run_leases[request_run] = request_lease
                active = _staging_request_active(
                    request, lease, sequences,
                    start_timeout_s=options.get("start_timeout_s"))
                if active:
                    add({"kind": "elected", "active": True,
                         "host": request_host or (owner_host if lease else ""),
                         "execution": request_run or (owner_execution if lease else ""),
                         "lease": lease_execution or request_lease,
                         "sha": sha, "state": state,
                         "expires_at": str((lease or {}).get("expires_at") or "")})
                else:
                    # A lease that no active request of its execution owns is
                    # an orphan (or a foreign operation): name it, and never
                    # borrow a terminal or blocked request's commit.
                    if lease:
                        add({"kind": "elected", "active": False,
                             "host": owner_host, "execution": owner_execution,
                             "lease": owner_execution,
                             "sha": "", "state": "held",
                             "expires_at": str(lease.get("expires_at") or "")})
                    if state in ("pending", "running") and sha:
                        # The request is named aside, with the reason that
                        # keeps it inactive, so a blocked handoff is not
                        # silently covered by a foreign lease.
                        add({"kind": "elected", "active": False,
                             "host": request_host, "execution": request_run,
                             "sha": sha, "state": state,
                             "blocked_reason": str(request.get("blocked_reason") or "")})
        except Exception:  # noqa: BLE001 - a diagnostic read never blocks a report
            pass
    for run, data in sequences.items():
        add({"kind": "sequence", "active": True,
             "host": str(data.get("host") or ""),
             "execution": run, "sha": str(data.get("sha") or ""),
             "lease": run_leases.get(run, ""),
             "state": "running", "started": data.get("started")})
    by_commit = _tags_by_commit(project)
    for holder in holders:
        row = by_commit.get(holder.get("sha"))
        if row:
            holder["version"] = row["version"]
            holder["tag"] = row["tag"]
    return holders


def staging_holder_text(holder: dict) -> str:
    """One holder, with the facts the operator needs to name it."""
    parts = []
    if holder.get("host"):
        parts.append("hôte %s" % holder["host"])
    if holder.get("execution"):
        parts.append("exécution %s" % holder["execution"])
    if holder.get("tag"):
        parts.append("version %s (%s)" % (holder.get("version"), holder["tag"]))
    elif holder.get("sha"):
        parts.append("commit %s" % str(holder["sha"])[:12])
    if holder.get("state"):
        parts.append("état %s" % holder["state"])
    if holder.get("blocked_reason"):
        parts.append("bloqué : %s" % holder["blocked_reason"])
    if holder.get("active") is False:
        parts.append("activité non prouvée")
    if holder.get("expires_at"):
        parts.append("bail jusqu'à %s" % holder["expires_at"])
    return ", ".join(parts) or "détenteur inconnu"


def staging_holders_text(holders: list[dict]) -> str:
    return " ; ".join(staging_holder_text(holder) for holder in holders) \
        or "détenteur inconnu"


def _staging_busy_text(project: ProjectRelease, db, text: str) -> str:
    """Name the staging door's holder in a busy refusal (#6520)."""
    try:
        holders = staging_holders(project, db)
    except Exception:  # noqa: BLE001 - a diagnostic read never masks the refusal
        holders = []
    if holders:
        return "%s (détenteur : %s)" % (text, staging_holders_text(holders))
    return text


def _staging_attestation_complete(attestation: dict | None, topology) -> bool:
    """Whether a durable attestation covers the whole staging sequence.

    Un poste reporte ne prouve pas le staging complet : relancer le met a jour
    au commit actif a son retour, jamais en dessous (#3848). Lancee ailleurs
    que sur le poste, la sequence le reporterait encore : relancer referait
    migrations, controles et sondes des VM deja au commit, pour rien. Un
    serveur sans acces root reporte ne justifie pas de relancer : il n'a
    aucun runner, la prochaine release le reprendra s'il redevient joignable.
    """
    poste = topology.workstation
    return bool(attestation and (poste is None
                                 or poste not in (attestation.get("reportes") or {})
                                 or staging_local_host() != poste))


def _staging_attested(project: ProjectRelease, release_sha: str, db=None) -> bool:
    """#10743: whether staging already holds a durable proof of `release_sha`.

    An unreadable proof is never a proof: the caller keeps the cutoff open and
    reconciles through the normal staging path."""
    try:
        topology = getattr(project, "staging_topology", None) or topology_for(db)
        attestation = read_attestation(release_sha, db, topology)
    except Exception:  # noqa: BLE001 - doubt keeps the slot open
        return False
    return _staging_attestation_complete(attestation, topology)


def maybe_staging(project: ProjectRelease, release_sha: str, included: list[int],
                  state_dir: str, db=None) -> dict:
    topology = getattr(project, "staging_topology", None) or topology_for(db)
    attestation = read_attestation(release_sha, db, topology)
    if _staging_attestation_complete(attestation, topology):
        return {"exit": 0, "duration_s": 0.0, "log": "", "summary": [],
                "attestation": attestation, "skipped": "already attested"}
    return run_staging(project, release_sha, included, state_dir=state_dir, db=db)


def finish(cfg, db, project: ProjectRelease, report: dict, state: dict,
           state_slot: dict, at: float, label: str, rules, previous: dict | None,
           plan: Plan | None, staging: dict | None, no_staging: bool) -> dict:
    """Write the durable report, mail the owner, record the cutoff."""
    result = report.get("result")
    queued = bool(staging and staging.get("queued"))
    meta = prepare_reconciliation(cfg, db, project, report, state, state_slot,
                                  staging, at)
    if staging is not None:
        # #7372 : le rapport de coupure nomme le dernier geste de rattrapage
        # déclaré et le droit owner qui le couvre ; une lecture illisible
        # laisse le rapport tel quel, sans jamais retenir la coupure.
        from . import staging_deferred
        try:
            staging_deferred.annotate(db, project, staging)
        except Exception:  # noqa: BLE001 - a trace read never blocks a report
            pass
    # #4219 : a skipped staging is not a successful one. A release is tagged
    # AND deployed to staging (canon §11 bis), and not deployed is not done
    # (§5): `--no-staging` is written down and the report goes out urgent.
    report["staging_ok"] = bool(staging and staging.get("exit") == 0)
    report["staging_pending"] = queued
    if no_staging:
        report["staging_skipped"] = "--no-staging"
    report["completed_at"] = time.time()
    if isinstance(report.get("started_at"), (int, float)):
        report["duration_s"] = round(report["completed_at"] - report["started_at"], 1)
    path = write_report(cfg, project, report)
    report["report_path"] = path
    if queued:
        # #6520: the tag is durable, the elected executor owns the sequence.
        # The cutoff is not recorded as finished until the attestation lands,
        # so the next tick reconciles it; the info is mailed once per request.
        request = str(staging.get("request") or "")
        informed = (state_slot.get("staging_queued_request") == request
                    and state_slot.get("staging_queued_cutoff") == at)
        state_slot["staging_queued_request"] = request
        state_slot["staging_queued_cutoff"] = at
        state_slot["last_label"] = label
        state_slot["last_result"] = result
        state_slot.pop("last_error", None)
        state_slot.pop("last_error_key", None)
        state_slot["last_release"] = {"version": report.get("version", ""),
                                      "tag": report.get("tag", ""),
                                      "sha": report.get("release_sha", ""),
                                      "at": time.time()}
        state_slot["last_staging"] = {key: staging.get(key) for key in
                                      ("exit", "duration_s", "log", "skipped")}
        state_slot["last_staging"].update(queued=True, request=request)
        save_state(cfg, state)
        if db is not None:
            # #11584: one notice per version and recipient; a partial delivery
            # retries only the missing recipients even after `informed`.
            changes = (list(meta.get("changes") or [])
                       if isinstance(meta, dict) else [])
            update_due = bool(changes and meta.get("already_announced"))
            missing = release_notice_missing(cfg, db, project, state_slot,
                                             report.get("version", ""), "info")
            if update_due:
                # #11589: an unchanged reconciliation stays silent; a real
                # change (staging relaunched, notes regenerated) is an
                # explicit update, never a second release announcement.
                body = _report_body(project, plan, result=result,
                                    version=report.get("version", "?"),
                                    tag=report.get("tag", "?"),
                                    release_sha=report.get("release_sha", "?"),
                                    staging=staging,
                                    deviations=report.get("deviations") or [],
                                    previous=previous, cutoff_at=at,
                                    cutoff_label=label, rules=rules,
                                    landing_sha=report.get("landing_sha", ""))
                body += ("\n\nCoupure %s faite : tag %s sur %s ; staging en cours, "
                         "rien à corriger et aucun second tag ne sera posé."
                         % (report.get("version", "?"), report.get("tag", "?"),
                            str(report.get("release_sha") or "?")[:12]))
                body += "\n\nRapport JSON: %s" % path
                send_reconciliation_update(cfg, db, project, state, state_slot,
                                           report, _update_prefix(report, changes) + body,
                                           changes)
            elif not informed or missing:
                body = _report_body(project, plan, result=result,
                                    version=report.get("version", "?"),
                                    tag=report.get("tag", "?"),
                                    release_sha=report.get("release_sha", "?"),
                                    staging=staging,
                                    deviations=report.get("deviations") or [],
                                    previous=previous, cutoff_at=at,
                                    cutoff_label=label, rules=rules,
                                    landing_sha=report.get("landing_sha", ""))
                body += ("\n\nCoupure %s faite : tag %s sur %s ; staging en cours, "
                         "rien à corriger et aucun second tag ne sera posé."
                         % (report.get("version", "?"), report.get("tag", "?"),
                            str(report.get("release_sha") or "?")[:12]))
                body += "\n\nRapport JSON: %s" % path
                send_release_notice(cfg, db, project, state, state_slot,
                                    report.get("version", ""), body, report,
                                    urgent=False, info=True)
        return report
    # #11487 : la coupure de ce créneau a déjà été annoncée (« staging en
    # cours ») ; l'avis final n'en est que la répétition (le courrier « Staging
    # actif » du même commit porte les hôtes et le geste de rattrapage, #10017).
    # #11584: the per-version witness below decides what is still due.
    state_slot["last_cutoff"] = at
    state_slot["last_label"] = label
    state_slot["last_result"] = result
    state_slot.pop("last_error", None)
    state_slot.pop("last_error_key", None)
    state_slot.pop("staging_queued_request", None)
    state_slot.pop("staging_queued_cutoff", None)
    state_slot["last_release"] = {"version": report.get("version", ""),
                                  "tag": report.get("tag", ""),
                                  "sha": report.get("release_sha", ""),
                                  "at": time.time()}
    if staging is not None:
        state_slot["last_staging"] = {key: staging.get(key) for key in
                                      ("exit", "duration_s", "log", "skipped")}
    save_state(cfg, state)
    if db is not None:
        body = _report_body(project, plan, result=result,
                            version=report.get("version", "?"),
                            tag=report.get("tag", "?"),
                            release_sha=report.get("release_sha", "?"),
                            staging=staging, deviations=report.get("deviations") or [],
                            previous=previous, cutoff_at=at, cutoff_label=label,
                            rules=rules, landing_sha=report.get("landing_sha", ""))
        if no_staging:
            body += ("\n\nStaging: non lancé (--no-staging). La release n'est pas "
                     "active en staging (§5, §14) : lancer la séquence staging de %s."
                     % str(report.get("release_sha") or "?")[:12])
        body += "\n\nRapport JSON: %s\nJournal de staging: %s" % (
            path, (staging or {}).get("log", "—"))
        # #10453: a release tagged and active in staging asks no gesture.
        urgent = not report["staging_ok"] or result == "refused-red"
        version = report.get("version", "")
        changes = (list(meta.get("changes") or [])
                   if isinstance(meta, dict) else [])
        update_due = bool(changes and meta.get("already_announced"))
        if update_due:
            # #11589: the update carries the change explicitly; an urgent
            # failure keeps its own alert and still names the update.
            body = _update_prefix(report, changes) + body
        kind = "failure" if urgent else "info"
        missing = release_notice_missing(cfg, db, project, state_slot,
                                         version, kind)
        if update_due and not urgent:
            send_reconciliation_update(cfg, db, project, state, state_slot,
                                       report, body, changes)
        elif missing is not None and not missing:
            # #11487 / #11584 : un seul avis par version, par type et par
            # destinataire ; l'échec final garde son propre témoin.
            print("release: %s final notice not mailed, already served (%s) "
                  "(report %s)" % (report.get("version", "?"), kind, path),
                  file=sys.stderr)
        else:
            # #11584: the final staging failure has its own witness, distinct
            # from earlier refusals and informative notices; an unknown
            # version (missing or `?`) falls back to an unrecorded send.
            send_release_notice(cfg, db, project, state, state_slot,
                                version, body, report, urgent=urgent,
                                info=not urgent, kind=kind)
    return report
