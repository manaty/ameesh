# SPDX-License-Identifier: AGPL-3.0-only
"""#4880: a durable staging request, carried by an elected service.

The service runs on every configured candidate, outside agent turns. Only
the current role holder may start an attempt. A shared execution lease keeps
an old holder and its replacement from overlapping. After an interrupted
attempt, a site-supplied quiescence probe MUST prove the old execution and
its remote operations stopped before another attempt can start.

#5500: the shared database is writable by every agent under the same role,
so a request read there is untrusted input. Two activation conditions close
on doubt: nothing read or run may be writable by another account, and the
requested commit's CI is read at the forge itself, never from the database.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

from ameesh import canon as canon_mod, role_run, staging_wake, staging_watch, storage

EVENT = "staging.request"
#: One attempt's worktree is named after its run, so the tree kept after a
#: lost lease can be found and removed once the stop is proved (#4898 N3).
WORKTREE_PREFIX = "ameesh-release-staging-"
#: #5500: the forge is read anonymously (public repository, no new secret).
FORGE_API = "https://api.github.com"
#: Every refusal of the forge check starts with this prefix.
CI_REFUSAL = "forge CI: "
#: Anonymous quota is 60 requests/h per address: a refused request is read
#: again at most this often, while the timer passes every minute.
CI_RECHECK_S = 300
#: The required aggregate of ameesh (decision #128512).
TESTS_WORKFLOW = ".github/workflows/tests.yml"
#: Runs of these events judge the commit; schedule and workflow_run runs
#: only carry the branch head's SHA.
_GATING_EVENTS = ("push", "pull_request", "pull_request_target")
_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
#: Every fingerprint refusal starts with this prefix (#5665).
FINGERPRINT_REFUSAL = "fingerprint: "
#: #9685: a host interpreter change that cannot be rebuilt is named this way.
INTERPRETER_REFUSAL = "interpreter: "
#: #6761: every refusal of the sequence's own configuration starts here.
SEQUENCE_REFUSAL = "sequence config: "
#: #10423: a burst agent VM with a committed power-on that does not answer
#: ssh yet is waited for, never refused, until its bound: the power-on
#: instant plus the larger of its last measured wake delay and this default
#: (the adapter's `wake_delay_s`, study #5900 §7).
WAKE_WAIT_DEFAULT_S = 900.0
WAKE_WAIT = "quiescence access: waiting for the power-on of "
#: #10462: a burst agent VM whose stop request is pending (ssh already closed
#: by the drain, provider stop not settled) is waited for the same way, until
#: the request's creation plus this bound: the settled stop then makes it
#: `off` (#9984), and past the bound an unreachable host is refused again.
STOP_WAIT_DEFAULT_S = 900.0
STOP_WAIT = "quiescence access: waiting for the stop of "
#: #6761: the variables `config.load` reads as the DSN, in its priority order.
DSN_SOURCES = ("AMEESH_DSN", "AGENT_MESH_DSN",
               "AMEESH_DATABASE_URL", "AGENT_MESH_DATABASE_URL")
#: #6761: the preparation publishes its probe in the shared log for
#: observation only (no election reads it); the take-time probe is the guard
#: (one minute timer).
SEQUENCE_EVENT = "staging.executor"
#: #6761: the probe's result is republished at most this often; a change is
#: published at once, so the observation follows the failure.
SEQUENCE_REPORT_S = 300.0
#: The probe's default python, as in quiescence-staging.sh.
PROBE_PYTHON = ".local/share/ameesh/venv/bin/python"
#: #5743: a stable venv that only carries launchers (bascule.py) holds this
#: marker; its live version is the target of the sibling link `venv-courant`.
BASCULE_LAUNCHERS = ".bascule-lanceurs"
BASCULE_CURRENT = "venv-courant"
#: #6776: terminal states of a request never taken: its start deadline
#: passed, or the pilot or the office cancelled it.
EXPIRED = "expired"
CANCELLED = "cancelled"
#: #9567: a commit's request that ended this way is never re-emitted by a
#: submit; only `resume` reopens it, same request, under the execution lease.
SETTLED = ("failed", EXPIRED, CANCELLED)


class RequestSettled(RuntimeError):
    """#9567: the commit's request failed, was blocked or cancelled: one
    request per commit, the next release pass names it instead of a new one."""
    def __init__(self, request: dict):
        self.request = request
        reason = (request.get("reason") or request.get("last_blocked_reason")
                  or request.get("blocked_reason") or "")
        super().__init__(
            "staging request %s for %s ended %s%s: no new request for this "
            "commit; resume it once the cause is fixed "
            "(python -m ameesh.staging_executor --config … resume %s --reason …)"
            % (request.get("request"), str(request.get("sha") or "")[:12],
               request.get("state"), " (%s)" % public_reason(reason) if reason else "",
               request.get("request")))


class ExecutionLease(role_run._AlertsLease):
    """Reuse the deadline, renewal and process-group guards of role passes."""
    def __init__(self, db, role, host, key):
        super().__init__(db, role, host)
        self.key = "staging-execution:" + key
        self.owner = "staging-execution:%s:%s" % (host, uuid.uuid4().hex)


def settings(path: str) -> dict:
    data = json.loads(Path(path).read_text())
    candidates = data.get("candidates", [])
    if (not isinstance(candidates, list) or not all(
            isinstance(host, str) and host.strip() for host in candidates)
            or len(set(candidates)) < 2):
        raise ValueError("staging requires at least two declared candidates")
    for field in ("key", "project", "role", "repo", "bascule_env", "github"):
        if not isinstance(data.get(field), str) or not data[field].strip():
            raise ValueError("staging configuration missing " + field)
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", data["key"]):
        raise ValueError("invalid staging execution key")
    if not _SLUG.fullmatch(data["github"]):
        raise ValueError("github must be owner/repo")
    if not isinstance(data.get("arguments", []), list) or not all(
            isinstance(arg, str) for arg in data.get("arguments", [])):
        raise ValueError("staging arguments must be an argv list")
    probe = data.get("quiescence_probe")
    if probe is not None and (not isinstance(probe, list) or not probe
                              or not all(isinstance(arg, str) for arg in probe)):
        raise ValueError("quiescence_probe must be a nonempty argv list")
    # #5665: optional expected SHA256 per fingerprinted path; absent, the
    # fingerprints are only recorded.
    expected = data.get("expected_sha256", {})
    if not isinstance(expected, dict) or not all(
            isinstance(path, str) and os.path.isabs(path)
            and isinstance(digest, str) and _SHA256.fullmatch(digest)
            for path, digest in expected.items()):
        raise ValueError("expected_sha256 must map absolute paths to SHA256 digests")
    for key, default in (("timeout_s", staging_watch.STAGING_FALLBACK_S),
                         ("start_timeout_s", 300),
                         # #5450: the return step is bounded by its own
                         # duration and by the service unit's TimeoutStartSec.
                         ("return_timeout_s", 1800),
                         ("service_timeout_s", 41400)):
        value = float(data.get(key, default))
        if not math.isfinite(value) or value <= 0:
            raise ValueError(key + " must be finite and positive")
        data[key] = value
    # #7164: the executor's own venv follows the commits it deploys. Every
    # path is absolute; the block is optional (absent: never updated, and
    # `staging_executor_stale` says so).
    update = data.get("venv_update")
    if update is not None:
        if not isinstance(update, dict) or not all(
                isinstance(update.get(field), str)
                and os.path.isabs(update[field])
                for field in ("venv", "package", "work")):
            raise ValueError("venv_update needs absolute venv, package and work")
        python = update.setdefault("python", "/usr/bin/python3")
        if not isinstance(python, str) or not os.path.isabs(python):
            raise ValueError("venv_update python must be an absolute path")
    # #5500: the file itself is guarded; never a path named inside it.
    data["config_path"] = os.path.abspath(path)
    return data


# -- #5500: activation conditions -------------------------------------------

def _owners() -> set:
    """The executing account; root is trusted anyway (system directories)."""
    return {os.geteuid(), 0}


def _entry_problem(path: str, st, owners) -> str | None:
    if st.st_uid not in owners:
        return "%s owned by uid %d" % (path, st.st_uid)
    # A link's own mode means nothing; its target is checked separately.
    if not stat.S_ISLNK(st.st_mode) and st.st_mode & 0o022:
        return "%s writable by group or others (mode %o)" % (
            path, stat.S_IMODE(st.st_mode))
    return None


def path_problem(path: str, *, missing_ok: bool = False) -> str | None:
    """The path, its resolved target and every parent of both: owned by the
    executing account (or root), writable by neither group nor others."""
    owners = _owners()
    seen = set()
    for candidate in (os.path.abspath(path), os.path.realpath(path)):
        current = candidate
        while True:
            if current not in seen:
                seen.add(current)
                try:
                    st = os.lstat(current)
                except FileNotFoundError:
                    if not missing_ok:
                        return "%s missing" % current
                    st = None
                except OSError as exc:
                    return "%s unreadable (%s)" % (current, exc.strerror or exc)
                problem = st is not None and _entry_problem(current, st, owners)
                if problem:
                    return problem
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
    return None


def tree_problem(root: str, _visited: set | None = None) -> str | None:
    """`path_problem` for root, then every entry below it, links included:
    a link to a folder has its whole target tree checked too."""
    problem = path_problem(root)
    if problem:
        return problem
    visited = set() if _visited is None else _visited
    visited.add(os.path.realpath(root))
    owners = _owners()
    targets = set()

    def fail(exc):
        raise exc
    try:
        for top, dirs, files in os.walk(root, onerror=fail):
            for name in dirs + files:
                entry = os.path.join(top, name)
                st = os.lstat(entry)
                problem = _entry_problem(entry, st, owners)
                if problem:
                    return problem
                if stat.S_ISLNK(st.st_mode):
                    targets.add(os.path.realpath(entry))
    except OSError as exc:
        return "%s unreadable (%s)" % (getattr(exc, "filename", None) or root,
                                       exc.strerror or exc)
    for target in sorted(targets):
        if os.path.isdir(target):
            if target in visited:
                continue
            problem = tree_problem(target, visited)
        else:
            # A dangling link in a source tree runs nothing; its parent is kept.
            problem = path_problem(target, missing_ok=True)
        if problem:
            return problem
    return None


def _program(argv0: str, env: dict) -> str | None:
    if os.path.isabs(argv0):
        return argv0
    return shutil.which(argv0, path=env.get("PATH", ""))


def _config_dirs() -> list:
    """The folders of the ameesh configuration (with its base and profiles)."""
    from ameesh import config
    explicit = next((os.environ[name] for name in ("AMEESH_CONFIG", "AGENT_MESH_CONFIG")
                     if os.environ.get(name)), "")
    paths = ([explicit] if explicit else
             [config.DEFAULT_CONFIG, config.LEGACY_CONFIG])
    return [os.path.dirname(config._expand(path)) for path in paths]


def startup_problem(config_path: str) -> str | None:
    """Before any configuration is read: the code that runs and its settings."""
    package = os.path.dirname(os.path.abspath(__file__))
    for root in (sys.prefix, package):
        problem = tree_problem(root)
        if problem:
            return "code: " + problem
    problem = path_problem(sys.executable)
    if problem:
        return "interpreter: " + problem
    for folder in [os.path.dirname(os.path.abspath(config_path))] + _config_dirs():
        if folder == os.path.dirname(os.path.abspath(config_path)) or os.path.isdir(folder):
            problem = tree_problem(folder)
            if problem:
                return "configuration: " + problem
    return None


def activation_problem(options: dict, env: dict) -> str | None:
    """#5500: the guard before every sequence, closed on doubt.

    The clone, the code, the configuration, BASCULE_ENV, the quiescence
    probe and every program launched (git, bash, the PATH they resolve
    through) belong to the executing account (or root) and are writable by
    no other account, parent folders included."""
    problem = startup_problem(options["config_path"])
    if problem:
        return problem
    problem = tree_problem(str(Path(options["repo"]).resolve()))
    if problem:
        return "clone: " + problem
    problem = path_problem(options["bascule_env"])
    if problem:
        return "BASCULE_ENV: " + problem
    for folder in env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []:
        if not folder:
            return "PATH: empty entry (the current folder)"
        if not os.path.isabs(folder):
            return "PATH: relative entry %s" % folder
        problem = path_problem(folder, missing_ok=True)
        if problem:
            return "PATH: " + problem
    programs = ["git", "bash"]
    probe = options.get("quiescence_probe") or []
    if probe:
        programs.append(probe[0])
        # An argument naming an existing file is a script the probe runs.
        programs += [arg for arg in probe[1:] if os.path.isabs(arg)
                     and os.path.exists(arg)]
    for name in programs:
        program = _program(name, env)
        if not program:
            return "program not found: %s" % name
        problem = path_problem(program)
        if problem:
            return "program: " + problem
    return None


# -- #6761: the sequence's configuration, transmitted and proved --------------

#: A DSN quoted in an error message is never published, password or not: the
#: alert only has to name the base's host and database through `mask_dsn`.
_DSN_TEXT = re.compile(r"\bpostgres(?:ql)?://\S+", re.I)


def public_reason(value, limit: int = 300) -> str:
    """A bounded, redacted one-line reason for the shared request (#6761).

    The sequence names its own error; the executor only bounds and redacts it:
    no DSN, no password, no credential assignment reaches the request or the
    alert mail. An empty value stays empty, so the snapshot keeps no field.
    """
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    text = _DSN_TEXT.sub("<dsn>", text)
    from .activity import redact
    return redact(text)[:limit]


def sequence_config(cfg, env) -> dict:
    """Pin the executor's own configuration in the sequence's environment.

    #6761: the sequence and its children resolve the base the executor loaded,
    whatever the unit's ambient environment:
    * the path of the file actually read (`cfg.config_path`) is passed as
      `AMEESH_CONFIG`, so a profile or a non-default file keeps working even
      when the unit does not export anything;
    * the DSN's *source* is passed by name (`AMEESH_SEQUENCE_DSN`), never its
      value: `staging.sh` keeps only that variable instead of discarding the
      inherited DSN, and hands it to its transient units by name.

    Returns the public provenance recorded with the request: file path and
    source name only, plus the masked DSN that identifies the base.
    """
    from . import config as config_mod
    path = getattr(cfg, "config_path", "") or ""
    if path and os.path.isfile(path):
        env["AMEESH_CONFIG"] = os.path.abspath(path)
        source = "file"
    else:
        # No file was read: do not let a stale alias of the unit's
        # environment pick another one for the sequence.
        env.pop("AMEESH_CONFIG", None)
        source = "default"
    env.pop("AGENT_MESH_CONFIG", None)
    dsn_source = next((name for name in DSN_SOURCES if env.get(name)), "")
    # `staging.sh` has always dropped the DSN of an inherited environment.
    # Only the variable the executor names is a deliberate transmission; every
    # other alias is removed so `config.load` cannot silently pick another.
    for name in DSN_SOURCES:
        if name != dsn_source:
            env.pop(name, None)
    if dsn_source:
        env["AMEESH_SEQUENCE_DSN"] = dsn_source
        source += ":env:" + dsn_source
    else:
        env.pop("AMEESH_SEQUENCE_DSN", None)
    return {"path": env.get("AMEESH_CONFIG", ""), "source": source,
            "dsn": config_mod.mask_dsn(cfg.dsn), "schema": cfg.schema or ""}


#: #6761: the shell files that hold the staging topology (same rule as
#: `staging.sh` and `quiescence-staging.sh`).
_TOPOLOGY_ENVS = ("bascule-a1.env", "bascule-a2.env", "bascule-agents-3.env")
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SSH_TARGET = re.compile(r"[A-Za-z0-9_.@:-]+")
#: #6761: an unreachable staging target costs at most this long before the
#: preparation closes on doubt.
QUIESCENCE_SSH_TIMEOUT_S = 10.0


def _bascule_values(path: str) -> dict:
    """Simple `NAME=value` assignments of a private shell environment file.

    #6761: the topology is read, never sourced: a writable file must not turn
    the preparation probe into running another account's shell. A value that
    needs the shell (command substitution, concatenation) stays literal and
    the topology check refuses it as unreadable, closed on doubt.
    """
    values = {}
    with open(path, encoding="utf-8") as stream:
        for raw in stream:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            name, sep, value = line.partition("=")
            name = name.strip()
            if not sep or not _VARIABLE.fullmatch(name):
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[name] = value
    return values


def _topology_targets(env, options, topology=None):
    """The staging topology's SSH targets, its declared absents and `ssh`.

    Mirrors `quiescence-staging.sh`: `HOTES_STAGING` from BASCULE_ENV, or the
    three per-VM files plus `SERVEUR_SSH`/`VM`. `QUIESCENCE_*` overrides are
    read from the unit's environment and from the file, like the probe does.
    #7662: the host names and their roles come from the canon's Host cards;
    a composed topology takes the server's name and the number of agent VMs
    from `topology`, never from a host name compiled here.
    Returns `(targets, absent, ssh, problem)`; a `problem` is a named refusal.
    """
    path = options.get("bascule_env") or env.get("BASCULE_ENV") or ""
    if not path:
        return [], set(), "ssh", "BASCULE_ENV absent"
    problem = path_problem(path)
    if problem:
        return [], set(), "ssh", "BASCULE_ENV: " + problem
    try:
        values = _bascule_values(path)
    except OSError as exc:
        return [], set(), "ssh", "BASCULE_ENV unreadable (%s)" % type(exc).__name__
    merged = dict(env)
    merged.update(values)
    declared = (merged.get("HOTES_STAGING") or "").strip()
    parsed = []
    if declared:
        for entry in declared.split():
            host, sep, target = entry.partition("=")
            if not sep or not host or not target:
                return [], set(), "ssh", "HOTES_STAGING: entree invalide %r" % entry
            parsed.append((host, target))
        if topology is not None and topology.hosts:
            unknown = sorted({host for host, _target in parsed} - set(topology.hosts))
            if unknown:
                return ([], set(), "ssh", "HOTES_STAGING: hôte(s) hors du canon %s"
                        % ", ".join(unknown))
    else:
        if topology is None or not topology.hosts or topology.server is None:
            return ([], set(), "ssh", "aucun hôte de staging déclaré au canon "
                    "(ni HOTES_STAGING ni topologie du canon)")
        directory = os.path.dirname(os.path.abspath(path))
        entries = []
        for name in _TOPOLOGY_ENVS:
            sub_path = os.path.join(directory, name)
            problem = path_problem(sub_path, missing_ok=True)
            if problem:
                return [], set(), "ssh", "%s: %s" % (name, problem)
            try:
                sub = _bascule_values(sub_path)
            except OSError:
                continue
            host, target = sub.get("HOTE_AGENTS", ""), sub.get("AGENTS_SSH", "")
            if host and target:
                entries.append((host, target))
        server = merged.get("SERVEUR_SSH") or (
            "root@" + merged["VM"] if merged.get("VM") else "")
        if len(entries) < len(topology.agents) or not server:
            return ([], set(), "ssh", "topologie illisible (ni HOTES_STAGING ni "
                    "bascule-*.env et SERVEUR_SSH complets)")
        entries.append((topology.server, server))
        parsed = entries
    effective = []
    for host, target in parsed:
        override = "QUIESCENCE_SSH_" + re.sub(r"[^A-Za-z0-9]", "_", host).upper()
        target = merged.get(override) or target
        if target not in ("poste", "local"):
            if not _SSH_TARGET.fullmatch(target) or target.startswith("-"):
                return [], set(), "ssh", "cible ssh invalide pour %s" % host
        effective.append((host, target))
    absent = set((merged.get("QUIESCENCE_ABSENTS") or "").split())
    ssh = merged.get("QUIESCENCE_SSH") or "ssh"
    return effective, absent, ssh, None


class WakeWait(str):
    """#10423: a quiescence access that only waits for committed power-ons.

    The text names the hosts; `until` is the earliest bound among them,
    past which the host is no longer waited for and an unreachable host is
    the urgent refusal again."""

    until: float

    def __new__(cls, text, until):
        value = super().__new__(cls, text)
        value.until = float(until)
        return value


def quiescence_access_problem(env, options, topology=None, off=None,
                              waking=None, stopping=None) -> str | None:
    """#6761: the quiescence probe will reach every staging target, or refuse.

    A candidate that cannot deploy, or cannot prove a previous execution
    stopped, refuses the take by name (#6532: AG1 took the request while
    `quiescence-staging.sh` could not reach the mesh server). The preparation
    checks the same SSH targets here, before any request is taken; hosts the
    sequence never touches (`QUIESCENCE_ABSENTS`) and the workstation without
    a target are not blocking, exactly as in the proof itself. #7662: the
    workstation is the canon's `workstation`, never a compiled host name.
    #9984: `off` maps a burst host the VM adapter really stopped to the proof
    reason; such a host is unreachable by design and is not a refusal, while
    every other unreachable host still is.
    #10423: `waking` maps a burst host whose power-on the adapter committed
    to the bound of that wait; such a host that does not answer yet is a
    `WakeWait`, returned only when every other target answered.
    #10462: `stopping` maps a burst host whose stop request is pending to the
    bound of that wait, and is a `WakeWait` the same way.
    """
    targets, absent, ssh, problem = _topology_targets(env, options, topology)
    if problem:
        return "quiescence access: " + problem
    workstation = topology.workstation if topology is not None else None
    off = off or {}
    waking = waking or {}
    stopping = stopping or {}
    waiting = {}
    halting = {}
    to_check = [(host, target) for host, target in targets
                if host not in absent and host not in off
                and host != workstation and target not in ("poste", "local")]
    if not to_check:
        return None
    # #5500: the preparation runs only a program no other account can rewrite.
    program = _program(ssh, env)
    if not program:
        return "quiescence access: ssh not found (%s)" % ssh
    problem = path_problem(program)
    if problem:
        return "quiescence access: ssh: " + problem
    for host, target in to_check:
        try:
            done = subprocess.run(
                [program, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                 target, "true"], env=dict(env), capture_output=True,
                text=True, timeout=QUIESCENCE_SSH_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as exc:
            if host in waking:
                waiting[host] = waking[host]
                continue
            if host in stopping:
                halting[host] = stopping[host]
                continue
            return ("quiescence access: %s unreachable (%s)"
                    % (host, public_reason(exc, 120)))
        if done.returncode != 0:
            if host in waking:
                waiting[host] = waking[host]
                continue
            if host in stopping:
                halting[host] = stopping[host]
                continue
            detail = public_reason(
                (done.stderr or done.stdout or "").strip().splitlines()[-1]
                if (done.stderr or done.stdout or "").strip() else "", 120)
            return ("quiescence access: %s unreachable (exit %s%s)"
                    % (host, done.returncode,
                       (": " + detail) if detail else ""))
    if waiting:
        until = min(list(waiting.values()) + list(halting.values()))
        return WakeWait("%s%s (power-on committed, waited until %s)" % (
            WAKE_WAIT, ", ".join(sorted(waiting)),
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))), until)
    if halting:
        until = min(halting.values())
        return WakeWait("%s%s (stop requested, waited until %s)" % (
            STOP_WAIT, ", ".join(sorted(halting)),
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))), until)
    return None


def staging_off_hosts(db, canons, topology) -> dict:
    """#9984: {host: reason} of the burst agent VMs the adapter stopped.

    Only the canon's agent VMs are considered; `staging_off_reason` keeps
    every doubt on the required side. A read failure returns {}: the caller
    then checks the targets and refuses as before."""
    from . import host_release
    out = {}
    for host in getattr(topology, "agents", ()):
        try:
            reason = host_release.staging_off_reason(None, db, host, canons=canons)
        except Exception:  # noqa: BLE001 - doubt is not a proof
            reason = None
        if reason:
            out[host] = reason
    return out


def staging_waking_hosts(db, canons, topology, *, now=None) -> dict:
    """#10423: {host: bound} of the burst agent VMs being powered on.

    The adapter commits `poweron_at` before its provider command and clears
    it once the host answers (#51971): while it is set, a VM that refuses
    ssh is booting, not missing. The wait is bounded by the power-on instant
    plus the larger of the last measured wake delay and
    `WAKE_WAIT_DEFAULT_S`; past it, or on any unreadable evidence, the host
    is absent from the map and an unreachable host is refused as before."""
    from . import host_idle, resources
    from .storage.postgres.vm_adapter import Queue
    agents = list(getattr(topology, "agents", ()) or ())
    if not agents:
        return {}
    moment = time.time() if now is None else now
    try:
        classes, _costs = host_idle.capacities(canons, agents)
    except Exception:  # noqa: BLE001 - an unreadable class waits for nothing
        return {}
    queue = Queue(db)
    out = {}
    for host in agents:
        if classes.get(host) != "burst":
            continue
        try:
            row = queue.poweron(host)
        except Exception:  # noqa: BLE001 - doubt waits for nothing
            continue
        if not row:
            continue
        started = resources.finite_float(row.get("poweron_ts"))
        measured = resources.finite_float(row.get("wake_delay_s"))
        if started is None:
            continue
        until = started + max(measured or 0.0, WAKE_WAIT_DEFAULT_S)
        if started <= moment + 60.0 and moment < until:
            out[host] = until
    return out


def staging_stopping_hosts(db, canons, topology, *, now=None) -> dict:
    """#10462: {host: bound} of the burst agent VMs whose stop is pending.

    The burst drain closes ssh, then the adapter settles the provider stop
    (`idle-drained` request `pending`, about five minutes): in between the
    host is neither answering nor `off` (#9984). It is waited for while the
    lifecycle is `draining` toward `idle-drained` with claims closed, no wake
    requested, no power-on committed and the pending stop request of the
    current generation and release epoch, bounded by that request's creation
    plus `STOP_WAIT_DEFAULT_S`. Anything else, or unreadable evidence, waits
    for nothing: an unreachable host is refused as before."""
    from . import host_idle, resources, storage
    from .storage.postgres.vm_adapter import Queue
    agents = list(getattr(topology, "agents", ()) or ())
    if not agents:
        return {}
    moment = time.time() if now is None else now
    try:
        classes, _costs = host_idle.capacities(canons, agents)
    except Exception:  # noqa: BLE001 - an unreadable class waits for nothing
        return {}
    queue = Queue(db)
    out = {}
    for host in agents:
        if classes.get(host) != "burst":
            continue
        try:
            control = storage.of(db).host_lifecycle.get(host)
            if (not control or str(control.get("mode") or "") != "draining"
                    or control.get("release_state") != "idle-drained"
                    or control.get("claims_open")
                    or control.get("return_requested_ts") is not None
                    or queue.powering(host)):
                continue
            rows = queue.pending_all(host)
        except Exception:  # noqa: BLE001 - doubt waits for nothing
            continue
        for row in rows or ():
            if (row.get("state") != "idle-drained"
                    or row.get("generation") != control.get("generation")
                    or row.get("release_epoch") != control.get("release_epoch")):
                continue
            created = resources.finite_float(row.get("created_ts"))
            if created is None:
                continue
            until = created + STOP_WAIT_DEFAULT_S
            if created <= moment + 60.0 and moment < until:
                out[host] = until
    return out


def sequence_problem(cfg, env, options=None) -> str | None:
    """#6761: the sequence resolves the executor's base, or a named refusal.

    The very `config.load` and `db.connect` of `staging_watch` run here, in the
    executor's own process, with the environment the sequence will receive
    (uid included: the service's account). A configuration that does not load,
    a base that cannot be reached, or another base than the executor's own is
    closed on doubt: nothing is taken, no run is opened, and the request stays
    pending for another candidate. With `options`, the quiescence probe's
    staging accesses are checked too.
    """
    from . import config as config_mod
    from . import db as db_mod
    try:
        resolved = config_mod.load(env=dict(env), register_credentials=False)
    except SystemExit as exc:
        return "unresolvable (%s)" % public_reason(exc, 200)
    except Exception as exc:  # noqa: BLE001 - unreadable config is a refusal
        return "unresolvable (%s: %s)" % (type(exc).__name__,
                                          public_reason(exc, 180))
    # #6761: an empty dsn is a named refusal, never the local socket. AG1's
    # config.json carries an empty `dsn`; the executor lived on the unit's
    # AMEESH_DSN while its sequence fell back to /var/run/postgresql.
    if not str(cfg.dsn or "").strip():
        return ("empty dsn in the executor's configuration "
                "(the local socket is never a base)")
    if not str(resolved.dsn or "").strip():
        return ("unresolvable (empty dsn; the local socket is never a base)")
    expected = (config_mod.mask_dsn(cfg.dsn), cfg.schema or "")
    actual = (config_mod.mask_dsn(resolved.dsn), resolved.schema or "")
    if actual != expected:
        return ("different base (%s, schema %s; executor %s, schema %s)"
                % (actual[0], actual[1], expected[0], expected[1]))
    try:
        connection = db_mod.connect(resolved, writer=False)
        try:
            connection.query("select 1 as sequence_probe")
            if options is None:
                return None
            try:
                canons = canon_mod.load_configured(resolved)
                topology = canon_mod.staging_topology(canons[:1])
            except Exception:  # noqa: BLE001 - an unreadable canon declares no host
                canons = ()
                topology = canon_mod.StagingTopology()
            off = staging_off_hosts(connection, canons, topology) if topology else {}
            waking = (staging_waking_hosts(connection, canons, topology)
                      if topology else {})
            stopping = (staging_stopping_hosts(connection, canons, topology)
                        if topology else {})
            return quiescence_access_problem(env, options, topology, off,
                                             waking, stopping)
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001 - unreachable is a refusal
        return "unreachable (%s)" % public_reason(db_mod.explain(exc), 200)


def publish_sequence_readiness(db, cfg, options, problem, descriptor, *,
                               refresh=None) -> None:
    """#6761: publish the preparation's verdict for observation only.

    Every candidate runs the timer, holder or not. No election reads the
    newest event: the guard is the live `sequence_problem` before the take.
    The event is rate-limited; a changed verdict is published at once, and a
    recovery removes the reason on the next pass.
    #7259: it also carries `executor_venv`, the version this tick runs: the
    alerts pass reads it after an install, which no completed pass records
    until the next staging. A changed version is published at once too.
    #7750: `refresh` carries the standby preparation's outcome (`venv` and
    `canon`) and `canon_ref` the canon copy this host reads, so a candidate
    that never completes a pass is still visible to both alert families.
    #11284: `probe` carries the probe's clone head and pin against its file,
    and `probe_refresh` the standby or pass repin outcome.
    """
    object_name = "staging-executor:%s:%s" % (options.get("role") or "", cfg.host)
    ready = problem is None
    refresh = refresh or {}
    try:
        version = executor_venv(options)
        canon_ref = canon_commit(cfg)
        probe = probe_status(options)
        payload = {"key": options.get("key") or "",
                   "role": options.get("role") or "",
                   "host": cfg.host, "ready": ready,
                   "diagnostic": "" if ready else public_reason(problem),
                   "candidates": list(options.get("candidates") or []),
                   "config": descriptor, "executor_venv": version,
                   "canon_ref": canon_ref}
        if probe:
            payload["probe"] = probe
        if refresh.get("venv") is not None:
            payload["venv_refresh"] = refresh["venv"]
        if refresh.get("canon") is not None:
            payload["canon_refresh"] = refresh["canon"]
        if refresh.get("probe") is not None:
            payload["probe_refresh"] = refresh["probe"]
        rows = storage.of(db).events.recent_type(
            SEQUENCE_EVENT, 1, 1, object=object_name)
        previous = (rows[0].get("data") or {}) if rows else {}
        fresh = bool(rows) and time.time() - float(rows[0].get("ts") or 0) \
            < SEQUENCE_REPORT_S
        if (previous.get("ready") == ready and fresh
                and previous.get("executor_venv") == version
                and previous.get("canon_ref") == canon_ref
                and previous.get("probe") == payload.get("probe")
                and previous.get("venv_refresh") == payload.get("venv_refresh")
                and previous.get("canon_refresh") == payload.get("canon_refresh")
                and previous.get("probe_refresh") == payload.get("probe_refresh")):
            return
        storage.of(db).events.record(SEQUENCE_EVENT, object_name, None, payload)
    except Exception as exc:  # noqa: BLE001 - the refusal itself remains
        print("ameesh: staging preparation not published: %s"
              % type(exc).__name__, file=sys.stderr)


# -- #5665: fingerprints of the probe and its notifier ------------------------

def _sha256(path: str) -> str:
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_sha256(root: str) -> str:
    """One digest of a package: every file's relative path and SHA256, sorted
    (bytecode caches excluded: they are rebuilt from the sources)."""
    import hashlib
    lines = []

    def fail(exc):
        raise exc
    for top, dirs, files in os.walk(root, onerror=fail):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            path = os.path.join(top, name)
            lines.append("%s\0%s\n" % (os.path.relpath(path, root), _sha256(path)))
    return hashlib.sha256("".join(sorted(lines)).encode("utf-8")).hexdigest()


def _sourced_literal(path: str, name: str) -> tuple:
    """(value or None, problem) of `name` in a file the probe sources.

    The literal shell forms that set it (`NAME=…`, `export`, `readonly`,
    `declare -x`, `typeset -x`) and `unset NAME` (or `unset -v NAME`) are
    applied in file order; the value is "" when the last operation clears
    the name, None when the file never names it. Any other active line
    naming it is a refusal: an unrecognized shell form could set or clear
    the variable without us seeing it, and only a plain literal is accepted
    (an expansion could name anything). A comment line is inert."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, "%s unreadable (%s)" % (path, getattr(exc, "strerror", None) or exc)
    escaped = re.escape(name)
    assignment = re.compile(
        r"\s*(?:(?:export|readonly)\s+|(?:declare|typeset)(?:\s+-[A-Za-z]+)*\s+)?"
        r"%s=(.*)" % escaped)
    unset = re.compile(r"\s*unset(?:\s+-v)?\s+%s\s*" % escaped)
    mention = re.compile(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % escaped)
    value = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = assignment.fullmatch(line)
        if match:
            raw = match.group(1).strip()
            quoted = len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\""
            if quoted:
                raw = raw[1:-1]
            # #7185 : « ~ » n'est développé par le shell qu'en tête d'un mot
            # non cité ou après « : » dans une affectation ; ailleurs (TMPDIR
            # d'agent `.menage/tmp/<agent>~<id>`) c'est un caractère littéral.
            tilde_expands = not quoted and (raw.startswith("~") or ":~" in raw)
            if tilde_expands or not re.fullmatch(r"[A-Za-z0-9_./+:@%~-]*", raw):
                return None, "%s in %s is not a plain path" % (name, path)
            value = raw
        elif unset.fullmatch(line):
            # `unset` in the sourced file removes even the unit's value: the
            # probe then falls back to its python and package.
            value = ""
        elif mention.search(line):
            return None, "%s in %s is not a recognized assignment" % (name, path)
    return value, None


def _notifier(options: dict, env: dict) -> tuple:
    """([files], [packages], problem): what the probe's alert runs.

    QUIESCENCE_NOTIFIER (the unit's environment, overridden by BASCULE_ENV
    which the probe sources), otherwise the probe's python and the `ameesh`
    package of its venv; a stable venv of launchers stands for its live
    version (#5743), as in quiescence-staging.sh."""
    value = env.get("QUIESCENCE_NOTIFIER") or None
    sourced, problem = _sourced_literal(options["bascule_env"], "QUIESCENCE_NOTIFIER")
    if problem:
        return [], [], problem
    if sourced is not None:
        value = sourced or None
    if value:
        program = _program(value, env)
        if not program or not os.path.isfile(program):
            return [], [], "notifier not found: %s" % value
        return [program], [], None
    home = env.get("HOME") or os.path.expanduser("~")
    python = env.get("QUIESCENCE_PYTHON") or os.path.join(home, PROBE_PYTHON)
    venv = os.path.dirname(os.path.dirname(os.path.abspath(python)))
    if os.path.isfile(os.path.join(venv, BASCULE_LAUNCHERS)):
        # #5743: the stable venv's python is a launcher and its lib/ holds no
        # package; the probe runs the live version's python, as resolved here.
        current = os.path.join(os.path.dirname(venv), BASCULE_CURRENT)
        if not os.path.islink(current):
            return [], [], "notifier: no live venv (%s)" % current
        venv = os.path.realpath(current)
        python = os.path.join(venv, "bin", "python")
        if not os.path.isfile(python):
            return [], [], "notifier: live venv incomplete (%s)" % python
    import glob
    packages = sorted(glob.glob(os.path.join(
        venv, "lib", "python3*", "site-packages", "ameesh")))
    if len(packages) != 1 or not os.path.isdir(packages[0]):
        return [], [], "notifier package ameesh not found once in %s" % venv
    return [python], packages, None


def fingerprints(options: dict, env: dict) -> tuple:
    """#5665: ({path: sha256}, problem) before a sequence, closed on doubt.

    The probe program, every absolute script it receives, the notifier (or
    the python and the `ameesh` package it imports), each read in full; a
    package's whole tree is guarded, not only its root. An unreadable or
    writable file, a `QUIESCENCE_NOTIFIER` form that is not a recognized
    literal, or a digest other than one declared in `expected_sha256`, is a
    refusal before any host operation."""
    probe = options.get("quiescence_probe") or []
    files, packages = [], []
    if probe:
        program = _program(probe[0], env)
        if not program:
            return {}, "probe not found: %s" % probe[0]
        files.append(program)
        files += [arg for arg in probe[1:] if os.path.isabs(arg)
                  and os.path.isfile(arg)]
        notifier, packages, problem = _notifier(options, env)
        if problem:
            return {}, problem
        files += notifier
    found = {}
    for path in files + packages:
        # #5669: the package's files are imported too; its root and parents
        # alone would let another account write the code that runs.
        problem = tree_problem(path) if path in packages else path_problem(path)
        if problem:
            return {}, problem
        try:
            found[os.path.realpath(path)] = (
                _tree_sha256(path) if path in packages else _sha256(path))
        except OSError as exc:
            return {}, "%s unreadable (%s)" % (
                getattr(exc, "filename", None) or path, exc.strerror or exc)
    for path, digest in sorted(options.get("expected_sha256", {}).items()):
        actual = found.get(os.path.realpath(path))
        if actual is None:
            return found, "%s expected but not run" % path
        if actual != digest:
            return found, "%s is %s, expected %s" % (path, actual, digest)
    return found, None


class ForgeUnreadable(RuntimeError):
    pass


def canon_commit(cfg) -> str:
    """#5727: the commit of this host's default canon, '' when unresolved.

    Read by object name only (`rev-parse`, no hook nor fsmonitor), as the
    canon loader does; never a refusal: the field is evidence, not a gate."""
    from ameesh import canon
    path = getattr(cfg, "canon", "")
    try:
        # #11166: the VM adapter reads its canon from a bare mirror.
        repo = canon.git_repository(path) if path else None
        if not repo:
            return ""
        for rev in ([cfg.canon_ref] if getattr(cfg, "canon_ref", "")
                    else ["origin/main", "origin/HEAD"]):
            commit = canon.git_commit(repo, rev)
            if commit:
                return commit
    except canon.GitError:
        pass
    return ""


#: #7053: the remote head is fetched here first; the read ref only moves to
#: it once the check is green, so a refused head is never read.
CANON_CANDIDATE_REF = "refs/ameesh/staging-canon-candidate"


def refresh_canon(cfg) -> dict:
    """#7053: bring this host's canon copy to its remote head, check first.

    Only a remote-tracking revision (`origin/main` by default) moves; a
    pinned `canon_ref` stays. The head is fetched into a candidate ref,
    loaded and validated at that commit (`canon check` errors), then the
    read ref is swapped in one compare-and-swap `update-ref`, fast-forward
    only. Any refusal leaves the copy unchanged and is returned, never
    raised: the record carries it to the alert."""
    from ameesh import canon
    path = getattr(cfg, "canon", "")
    rev = getattr(cfg, "canon_ref", "") or "origin/main"
    try:
        repo = canon.git_toplevel(path) if path else None
        if not repo:
            return {"state": "absent"}
        remote, _, branch = rev.partition("/")
        remotes = (canon._git_out(repo, "remote") or "").split()
        if remote not in remotes or not branch or branch.startswith("-"):
            return {"state": "pinned", "ref": rev}
        tracking = "refs/remotes/%s/%s" % (remote, branch)
        old = canon.git_commit(repo, tracking) or ""
        # `--refmap=`: the remote's configured refspec must not move the
        # read ref along with the candidate (opportunistic update).
        proc = canon._git(repo, "fetch", "--quiet", "--no-tags", "--refmap=",
                          "--no-write-fetch-head", "--", remote,
                          "+refs/heads/%s:%s" % (branch, CANON_CANDIDATE_REF),
                          timeout=canon.FETCH_TIMEOUT)
        if proc.returncode != 0:
            error = proc.stderr.decode("utf-8", "replace").strip()
            return {"state": "refused", "from": old, "reason": "fetch: " + (
                error.splitlines()[0][:200] if error else "code %d" % proc.returncode)}
        new = canon.git_commit(repo, CANON_CANDIDATE_REF) or ""
        if not new:
            return {"state": "refused", "from": old, "reason": "fetched head unreadable"}
        if new == old:
            return {"state": "current", "from": old}
        if old and not canon.git_contains(repo, old, new):
            return {"state": "refused", "from": old, "to": new,
                    "reason": "not a fast-forward"}
        errors = canon.errors(canon.validate(canon.load(path, ref=new)))
        if errors:
            return {"state": "refused", "from": old, "to": new,
                    "reason": "canon check: %d error(s), first %s"
                    % (len(errors), errors[0].code)}
        proc = canon._git(repo, "update-ref", "-m",
                          "ameesh staging canon refresh (#7053)", tracking, new, old)
        if proc.returncode != 0:
            return {"state": "refused", "from": old, "to": new,
                    "reason": "update-ref: read ref moved during the check"}
        return {"state": "installed", "from": old, "to": new}
    except canon.GitError as exc:
        return {"state": "refused", "reason": "git: %s" % str(exc)[:200]}


#: #7164: the stable venv of the dedicated account when no `venv_update`
#: block names it (the unit's `ExecStart`).
EXECUTOR_VENV = ".local/share/ameesh/venv"
#: #7164: one derived operator package per deployed commit, under `work`;
#: this link names the last one installed, the base of the next derivation.
VENV_PACKAGE_CURRENT = "paquet-courant"
VENV_LOCK = "requirements-staging.lock"
VENV_WHEELHOUSE = "wheelhouse"
VENV_MANIFEST = "manifeste.json"
#: #7164: each step builds at most a venv offline; generous but bounded.
VENV_STEP_TIMEOUT_S = 900
#: #7164 review B2: the state of a refresh under way in the terminal record.
VENV_REFRESH_RUNNING = "running"
#: #7750: a candidate that never holds the role never completes a pass; it
#: still follows the last deployment on every tick. A failed preparation is
#: retried after this delay, never once a minute.
STANDBY_RETRY_S = 900.0
#: #7750: the canon copy of a candidate follows its remote at most this often.
STANDBY_CANON_S = 300.0
#: #7750: local trace of the last standby preparation, under `work`.
STANDBY_STATE = "standby-refresh.json"
#: #7750: how far back a completed pass is looked up for the deployed commit.
DEPLOYED_HISTORY = 100
#: #7750: standby worktrees stay apart from the retained attempt trees.
STANDBY_WORKTREE_PREFIX = "ameesh-staging-standby-"
#: #9685: the worktree used to rebuild a live venv on a new host interpreter.
INTERPRETER_WORKTREE_PREFIX = "ameesh-staging-interp-"


def _venv_path(options) -> str:
    update = options.get("venv_update") or {}
    return update.get("venv") or str(Path.home() / EXECUTOR_VENV)


def _venv_name(path: str) -> str:
    name = os.path.basename(os.path.normpath(path))
    return name[len("venv-"):] if name.startswith("venv-") else ""


def _venv_commit(name: str) -> str:
    """#9685: the commit prefix of a version, without its build suffix.

    A venv rebuilt on an updated host interpreter keeps the commit but adds
    `-<interpreter7>` to its directory name (`venv-<sha7>-<interpreter7>`);
    every reader that reasons about the deployed commit compares this prefix,
    while the full name still names one concrete, immutable directory."""
    return name.split("-", 1)[0] if isinstance(name, str) else ""


def _live_build(options) -> str:
    """#9685: the full version directory `venv-courant` names, or ""."""
    try:
        return _venv_name(os.readlink(os.path.join(
            os.path.dirname(_venv_path(options)), BASCULE_CURRENT)))
    except OSError:
        return ""


def _interpreter_digest(python: str) -> tuple:
    """#9685: (resolved base interpreter, its SHA256) or ("", "") if unreadable."""
    resolved = os.path.realpath(python)
    try:
        return resolved, _sha256(resolved)
    except OSError:
        return resolved, ""


def executor_venv(options) -> dict:
    """#7164: the version this process runs and the one its venv now names.

    `running` is read from this interpreter (`sys.prefix`), `live` from the
    `venv-courant` link that the next timer pass starts on; both are commit
    prefixes (#9685 strips a build suffix so the stale alert keeps comparing
    the deployed commit). `build` is the full live directory name, the one
    that identifies a concrete venv. Evidence only: an unreadable value is
    empty, never a refusal."""
    running_build = _venv_name(str(Path(sys.prefix).resolve()))
    live_build = _live_build(options)
    return {"running": _venv_commit(running_build),
            "live": _venv_commit(live_build), "build": live_build}


def deployed_commit(db, key: str) -> str:
    """#7750: the newest commit a completed pass of this key deployed."""
    rows = storage.of(db).events.recent_type(
        EVENT, 60, DEPLOYED_HISTORY, object="staging-request:" + key)
    for row in rows:
        data = row.get("data") or {}
        sha = data.get("sha")
        if (data.get("state") == "completed" and isinstance(sha, str)
                and re.fullmatch(r"[0-9a-f]{40}", sha)):
            return sha
    return ""


def _standby_state(options) -> dict:
    try:
        data = json.loads((Path(options["venv_update"]["work"])
                           / STANDBY_STATE).read_text())
    except (KeyError, OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _standby_save(options, state: dict) -> None:
    try:
        path = Path(options["venv_update"]["work"]) / STANDBY_STATE
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(state, sort_keys=True))
        os.replace(temporary, path)
    except (KeyError, OSError):
        pass


def _standby_venv_recent(options, sha: str) -> bool:
    item = _standby_state(options).get("venv")
    return (isinstance(item, dict) and item.get("sha") == sha
            and item.get("state") not in (None, "installed", "current", "ahead")
            and isinstance(item.get("ts"), (int, float))
            and 0 <= time.time() - item["ts"] < STANDBY_RETRY_S)


def _standby_remember_venv(options, sha: str, result: dict) -> None:
    state = _standby_state(options)
    state["venv"] = {"sha": sha, "ts": time.time(),
                     "state": result.get("state"),
                     "step": result.get("step"),
                     "reason": public_reason(result.get("reason"))}
    _standby_save(options, state)


def _standby_canon_due(options) -> bool:
    item = _standby_state(options).get("canon")
    return not (isinstance(item, dict) and isinstance(item.get("ts"), (int, float))
                and 0 <= time.time() - item["ts"] < STANDBY_CANON_S)


def _standby_remember_canon(options, result: dict) -> None:
    state = _standby_state(options)
    state["canon"] = {"ts": time.time(), "state": result.get("state"),
                      "ref": result.get("to") or result.get("ref") or ""}
    _standby_save(options, state)


def _git_ancestor(repo: str, older: str, newer: str) -> bool:
    try:
        return subprocess.run(
            ["git", "-C", repo, "merge-base", "--is-ancestor", older, newer],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _fetch_origin(repo: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "fetch", "--quiet", "--no-tags", "origin"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "fetch: " + type(exc).__name__
    if proc.returncode == 0:
        return None
    lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
    return "fetch: " + public_reason(
        lines[-1] if lines else "code %d" % proc.returncode, 200)


def _git_capture(repo: str, *args, timeout: int = 60) -> tuple:
    """#11284: (stdout bytes or None, named error) of one bounded git call."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "git: " + type(exc).__name__
    if proc.returncode != 0:
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        return None, public_reason(
            lines[-1] if lines else "code %d" % proc.returncode, 200)
    return proc.stdout, None


def _under_repo(path: str, repo: str) -> str | None:
    """#11284: the path's relative name inside the clone, None when outside."""
    base = os.path.realpath(repo)
    candidate = os.path.realpath(path)
    if candidate == base or not candidate.startswith(base + os.sep):
        return None
    return os.path.relpath(candidate, base)


def _probe_program(options: dict, env: dict | None = None) -> str | None:
    probe = options.get("quiescence_probe") or []
    if not probe:
        return None
    return _program(probe[0], env if env is not None else os.environ)


def _probe_pin(options: dict, path: str) -> str:
    expected = options.get("expected_sha256") or {}
    for key in (path, os.path.realpath(path)):
        if key in expected and isinstance(expected[key], str):
            return expected[key]
    return ""


def probe_status(options: dict, env: dict | None = None) -> dict:
    """#11284: the pinned probe against the dedicated clone it lives in.

    Evidence for the drift alert, never a refusal: the alert compares the
    clone head with the deployed commit and the declared pin with the file's
    actual digest. A probe outside the clone is reported but not managed."""
    program = _probe_program(options, env)
    if not program:
        return {}
    repo = options.get("repo") or ""
    path = os.path.abspath(program)
    if not repo or _under_repo(path, repo) is None:
        return {"in_repo": False, "path": path}
    head_raw, _problem = _git_capture(
        repo, "rev-parse", "--verify", "--quiet", "HEAD", timeout=30)
    head = head_raw.decode("utf-8", "replace").strip() if head_raw else ""
    expected = _probe_pin(options, path)
    try:
        actual = _sha256(path) if os.path.isfile(path) else ""
    except OSError:
        actual = ""
    return {"in_repo": True, "path": path, "clone_head": head,
            "expected": expected, "actual": actual}


def doctor_lines(path: str | None = None, *, db=None) -> list[str]:
    """#11284: warning lines when this account's pinned probe lags its release.

    Read-only and local: only a staging-executor configuration readable by
    this account with a probe inside the clone is judged. A clone that is
    unreadable (another account's private folder) is left silent, and a clone
    ahead of the last completed pass is not drift."""
    config = os.path.expanduser(
        path or "~/.config/ameesh/staging-executor.json")
    if not os.path.isfile(config):
        return []
    try:
        options = settings(config)
    except (OSError, ValueError) as exc:
        return ["staging    : warning: %s unreadable (%s)" % (
            config, type(exc).__name__)]
    status = probe_status(options)
    if not status.get("in_repo"):
        return []
    head = status.get("clone_head") or ""
    if not head:
        return []
    expected = status.get("expected") or ""
    actual = status.get("actual") or ""
    cause = []
    deployed = ""
    if db is not None:
        try:
            deployed = deployed_commit(db, options.get("key") or "")
        except Exception:  # noqa: BLE001 - a reading never breaks the doctor
            deployed = ""
    if (deployed and head != deployed
            and not _git_ancestor(str(options.get("repo") or ""),
                                  deployed, head)):
        cause.append("clone at %s while %s was deployed"
                     % (head[:12], deployed[:12]))
    if expected and expected != actual:
        cause.append("pin %s differs from probe file %s"
                     % (expected[:12], actual[:12] or "missing"))
    if not cause:
        return []
    return ["staging    : warning: quiescence probe stale (%s); the executor "
            "repins it on its next tick or pass (#11284), or run "
            "repin-probe" % "; ".join(cause)]


def _write_probe_config(path: str, payload: bytes) -> None:
    """#11284: replace the executor configuration in one atomic rename."""
    mode = stat.S_IMODE(os.stat(path).st_mode)
    folder = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(prefix=".staging-executor.", dir=folder)
    try:
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        os.replace(temporary, path)
        temporary = ""
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def forge_verifier(options: dict, repo: str):
    """#11284: the forge check of a commit not executed by this pass.

    `deployed_commit` is read from the shared log: before the clone moves or
    a pin changes, the commit must pass `forge_ci` as a request does (#5500),
    the same gate as the standby venv route (#7750)."""
    def verify(sha: str) -> str | None:
        slug = options.get("github")
        if not slug:
            return "no forge configured to verify %s" % sha[:12]
        refusal, _evidence = forge_ci(repo, slug, sha)
        return refusal
    return verify


def refresh_probe(options: dict, repo: str, sha: str, *,
                  verify=None) -> dict:
    """#11284: `_refresh_probe`, whose surprises are a refusal, never raised."""
    try:
        return _refresh_probe(options, repo, sha, verify=verify)
    except Exception as exc:  # noqa: BLE001 - the pass is already completed
        return {"state": "refused", "to": str(sha or "")[:7],
                "reason": "executor error: " + type(exc).__name__}


def _refresh_probe(options: dict, repo: str, sha: str, *,
                   verify=None) -> dict:
    """#11284: advance the dedicated clone and repin the probe with it.

    The probe of `quiescence_probe` lives in the executor's dedicated clone;
    its `expected_sha256` pin was kept by hand and stayed on a frozen clone
    for forty days (#11284). After a deployment, move the clone to the
    deployed commit (clean tree, fast-forward or equal only; an already newer
    clone is left alone) and rewrite the `expected_sha256` entries under the
    clone from the commit's own objects, in one atomic write of the private
    configuration. A failed configuration write restores the previous clone
    commit. The pin guard remains active: an on-disk modification is still
    refused by `fingerprints`. `verify(sha)`, when given, returns a refusal
    or None and runs before any mutation: a commit read from the shared log
    is forge-checked first (`forge_verifier`)."""
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return {"state": "refused", "reason": "invalid commit"}
    probe = options.get("quiescence_probe") or []
    if not probe:
        return {"state": "unconfigured"}
    program = _probe_program(options)
    if not program:
        return {"state": "unconfigured",
                "reason": "probe not found: %s" % probe[0]}
    if _under_repo(program, repo) is None:
        return {"state": "outside-repo", "path": program}
    config_path = options.get("config_path")
    if not config_path:
        return {"state": "unconfigured", "reason": "no config_path"}
    try:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {"state": "refused",
                "reason": "configuration unreadable: " + (
                    getattr(exc, "strerror", None) or type(exc).__name__)}
    if not isinstance(data, dict):
        return {"state": "refused", "reason": "configuration is not an object"}
    expected = data.get("expected_sha256")
    if expected is None:
        expected = {}
    if not isinstance(expected, dict) or not all(
            isinstance(key, str) and os.path.isabs(key)
            and isinstance(value, str) and _SHA256.fullmatch(value)
            for key, value in expected.items()):
        return {"state": "refused", "reason": "expected_sha256 invalid"}
    commit, _problem = _git_capture(
        repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}", timeout=30)
    if commit is None:
        problem = _fetch_origin(repo)
        if problem:
            return {"state": "refused", "to": sha[:7], "step": "fetch",
                    "reason": problem}
        commit, _problem = _git_capture(
            repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}",
            timeout=30)
    if commit is None:
        return {"state": "refused", "to": sha[:7],
                "reason": "commit unreadable"}
    if commit.decode("utf-8", "replace").strip() != sha:
        return {"state": "refused", "to": sha[:7],
                "reason": "commit does not resolve to %s" % sha[:12]}
    head_raw, _problem = _git_capture(
        repo, "rev-parse", "--verify", "--quiet", "HEAD", timeout=30)
    if head_raw is None:
        return {"state": "refused", "to": sha[:7],
                "reason": "clone HEAD unreadable"}
    head = head_raw.decode("utf-8", "replace").strip()
    status, problem = _git_capture(
        repo, "status", "--porcelain", timeout=60)
    if status is None:
        return {"state": "refused", "to": sha[:7],
                "reason": "clone status: " + (problem or "unreadable")}
    if status.strip():
        return {"state": "refused", "to": sha[:7],
                "reason": "clone has local changes"}
    if head != sha and not _git_ancestor(repo, head, sha):
        if _git_ancestor(repo, sha, head):
            return {"state": "ahead", "from": head[:7], "to": sha[:7]}
        return {"state": "refused", "from": head[:7], "to": sha[:7],
                "reason": "not a fast-forward from %s" % head[:7]}
    targets = {}
    for key in sorted(expected):
        rel = _under_repo(key, repo)
        if rel is not None:
            targets[key] = rel
    probe_rel = _under_repo(program, repo)
    digests = {}
    for rel in sorted(set(targets.values()) | {probe_rel}):
        blob, problem = _git_capture(
            repo, "cat-file", "-p", "%s:%s" % (sha, rel), timeout=60)
        if blob is None:
            return {"state": "refused", "to": sha[:7],
                    "reason": "%s missing in %s: %s" % (
                        rel, sha[:7], problem or "unreadable")}
        digests[rel] = hashlib.sha256(blob).hexdigest()
    pins = dict(expected)
    changed = 0
    for key, rel in targets.items():
        if pins[key] != digests[rel]:
            pins[key] = digests[rel]
            changed += 1
    moved = head != sha
    if not moved and not changed:
        return {"state": "current", "from": head[:7]}
    if verify is not None:
        refusal = verify(sha)
        if refusal:
            return {"state": "refused", "from": head[:7], "to": sha[:7],
                    "step": "forge", "reason": public_reason(refusal, 200)}
    payload = None
    if changed:
        data["expected_sha256"] = pins
        payload = (json.dumps(data, ensure_ascii=False, indent=2)
                   + "\n").encode("utf-8")
    if moved:
        out, problem = _git_capture(
            repo, "checkout", "--quiet", "--detach", sha, timeout=60)
        if out is None:
            return {"state": "refused", "from": head[:7], "to": sha[:7],
                    "step": "checkout", "reason": problem or "checkout failed"}
    if payload is not None:
        try:
            _write_probe_config(config_path, payload)
        except Exception as exc:  # noqa: BLE001 - restore the clone first
            restored = True
            if moved:
                back, _problem = _git_capture(
                    repo, "checkout", "--quiet", "--detach", head, timeout=60)
                restored = back is not None
            reason = "configuration write: " + (
                getattr(exc, "strerror", None) or type(exc).__name__)
            if not restored:
                reason += "; clone restore failed"
            return {"state": "refused", "from": head[:7], "to": sha[:7],
                    "step": "config", "reason": public_reason(reason, 200)}
    result = {"state": "installed", "from": head[:7], "to": sha[:7]}
    if changed:
        result["pins"] = changed
    return result


def _prepare_standby_venv(options, sha: str) -> dict:
    """#7750: sealed, forge-checked, forward-only route for a standby tick."""
    update = options["venv_update"]
    repo = str(Path(options["repo"]).resolve())
    version = sha[:7]
    live = executor_venv(options)["live"]
    if not live:
        return {"state": "refused", "to": version,
                "reason": "live venv unreadable (%s)"
                % os.path.join(os.path.dirname(update["venv"]), BASCULE_CURRENT)}
    if _git_ancestor(repo, sha, live):
        return {"state": "ahead", "from": live, "to": version}
    problem = _fetch_origin(repo)
    if problem:
        return {"state": "refused", "to": version, "step": "fetch",
                "reason": problem}
    if _git_ancestor(repo, sha, live):
        return {"state": "ahead", "from": live, "to": version}
    if not _git_ancestor(repo, live, sha):
        return {"state": "refused", "from": live, "to": version,
                "reason": "not a fast-forward from venv-" + live}
    refusal, _evidence = forge_ci(repo, options["github"], sha)
    if refusal:
        return {"state": "refused", "from": live, "to": version,
                "step": "forge", "reason": refusal}
    from ameesh import release_cutoff
    try:
        folder, tree = release_cutoff._worktree(
            repo, sha, prefix=STANDBY_WORKTREE_PREFIX)
    except Exception as exc:  # noqa: BLE001 - a preparation never raises
        return {"state": "refused", "from": live, "to": version,
                "step": "worktree",
                "reason": public_reason(type(exc).__name__ + ": " + str(exc))}
    try:
        return refresh_venv(options, repo, tree, sha)
    finally:
        release_cutoff._drop_worktree(repo, folder, tree)


def prepare_standby(db, cfg, options) -> dict:
    """#7750: keep a candidate ready between two passes.

    #7164 refreshed the executor's own venv and canon copy only after a
    `completed` pass. A candidate that never holds the role never runs one:
    it stayed on the version installed by the operator, and an election
    would have served an older reader and an older canon. Every tick of a
    candidate that does not hold the role now follows the last completed
    deployment of its key, forward only,
    through the same forge CI and sealed route; the canon copy follows once
    the new venv is the one running. A refusal is recorded and retried later,
    never raised. Returns the evidence for the `staging.executor` event."""
    evidence = {}
    target = deployed_commit(db, options["key"])
    if not target:
        return evidence
    if options.get("quiescence_probe"):
        # #11284: the probe pin follows the last completed deployment too; a
        # refused repin is retried after the standby delay, not every tick.
        state = _standby_state(options)
        item = state.get("probe")
        recent = (
            isinstance(item, dict) and item.get("sha") == target
            and item.get("state") not in (None, "installed", "current",
                                          "ahead", "unconfigured",
                                          "outside-repo")
            and isinstance(item.get("ts"), (int, float))
            and 0 <= time.time() - item["ts"] < STANDBY_RETRY_S)
        if not recent:
            result = refresh_probe(
                options, options["repo"], target,
                verify=forge_verifier(options, options["repo"]))
            state["probe"] = {"sha": target, "ts": time.time(),
                              "state": result.get("state"),
                              "reason": public_reason(result.get("reason"))}
            _standby_save(options, state)
            if result.get("state") not in (None, "current", "ahead",
                                           "unconfigured", "outside-repo"):
                evidence["probe"] = result
    version = executor_venv(options)
    running, live = version.get("running") or "", version.get("live") or ""
    if not options.get("venv_update"):
        # #7750: an unmanaged venv never follows the deployment; the tick
        # says so, and the alert names the missing block instead of leaving
        # the standby silent.
        if not (live and target.startswith(live)):
            evidence["venv"] = {"state": "unconfigured", "to": target[:7]}
        return evidence
    current = bool(live and target.startswith(live))
    if not current and not _standby_venv_recent(options, target):
        result = _prepare_standby_venv(options, target)
        _standby_remember_venv(options, target, result)
        if result.get("state") not in (None, "current", "ahead"):
            evidence["venv"] = result
    # Only the code that runs can judge a canon, and only once its own venv
    # is the deployed one: a moved link is read by the next tick, and the old
    # reader may refuse a new descriptor for reasons the canon does not own.
    if (current and running and live and running == live
            and _standby_canon_due(options)):
        result = refresh_canon(cfg)
        _standby_remember_canon(options, result)
        if result.get("state") != "current":
            evidence["canon"] = result
    return evidence


def _venv_step(argv, *, cwd=None) -> str | None:
    """Run one bounded step; its last named error, None when it succeeded."""
    try:
        proc = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=VENV_STEP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return "timed out after %d s" % VENV_STEP_TIMEOUT_S
    except OSError as exc:
        return exc.strerror or type(exc).__name__
    if proc.returncode == 0:
        return None
    lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
    return public_reason(lines[-1] if lines else "code %d" % proc.returncode, 200)


def refresh_venv(options, repo: str, tree: str, sha: str, *,
                 force: bool = False) -> dict:
    """#7164: `_refresh_venv`, whose surprises are a refusal, never raised."""
    try:
        return _refresh_venv(options, repo, tree, sha, force=force)
    except Exception as exc:  # noqa: BLE001 - the pass is already completed
        return {"state": "refused", "to": sha[:7],
                "reason": "executor error: " + type(exc).__name__}


def _refresh_venv(options, repo: str, tree: str, sha: str, *,
                  force: bool = False) -> dict:
    """#7164: bring the executor's own venv to the commit it just deployed.

    The sealed route of DEPLOIEMENT-HOTE-AGENTS (#5711), from this account's
    clone and the deployed tree, never the package index: derive the operator
    package of `sha` from the last installed one (only the ameesh wheel is
    rebuilt), produce its sealed manifest, `bascule.py preparer` with the four
    locked options, `activer`, then a launch check on the new venv; a failed
    check is a `retour`. Forward only: a live version that is not an ancestor
    of `sha` is left alone. Never raised: the record carries the outcome.

    #9685: `force=True` rebuilds the same commit on the current host
    interpreter, under the build-qualified version `<sha7>-<interpreter7>`,
    even though `venv-courant` already names that commit. A patch upgrade of
    `/usr/bin/python3.x` changes the bytes behind the venv's `bin/python`
    symlink and invalidates the sealed manifest and the executor's
    `expected_sha256` pins; the new directory keeps the running process on its
    own concrete path (no in-place change) and `activer` repins the configs."""
    update = options.get("venv_update")
    if not update:
        return {"state": "unconfigured"}
    venv, work, python = update["venv"], update["work"], update["python"]
    live_build = executor_venv(options).get("build") or ""
    live = _venv_commit(live_build)
    version = sha[:7]
    if force:
        interpreter, digest = _interpreter_digest(python)
        if not digest:
            return {"state": "refused", "from": live, "to": version,
                    "reason": "interpreter unreadable (%s)" % interpreter}
        version = "%s-%s" % (sha[:7], digest[:7])
    if not force and live and sha.startswith(live):
        return {"state": "current", "from": live}
    if not live:
        return {"state": "refused", "reason": "live venv unreadable (%s)"
                % os.path.join(os.path.dirname(venv), BASCULE_CURRENT)}
    try:
        base_sha = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", "--quiet",
             "--end-of-options", live + "^{commit}"], capture_output=True,
            text=True, timeout=30).stdout.strip()
        forward = bool(base_sha) and subprocess.run(
            ["git", "-C", repo, "merge-base", "--is-ancestor", base_sha, sha],
            capture_output=True, timeout=30).returncode == 0
        ahead = bool(base_sha) and subprocess.run(
            ["git", "-C", repo, "merge-base", "--is-ancestor", sha, base_sha],
            capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"state": "refused", "from": live,
                "reason": "git: " + type(exc).__name__}
    if not forward:
        # #7750: a venv manually moved ahead of the last deployment is not a
        # backward move; it is left alone instead of being reported as stale.
        if ahead:
            return {"state": "ahead", "from": live, "to": version}
        return {"state": "refused", "from": live, "to": version,
                "reason": "not a fast-forward from venv-" + live}
    tools = os.path.join(tree, "deploy", "mise-a-jour")
    current = os.path.join(work, VENV_PACKAGE_CURRENT)
    package = os.path.join(work, "paquet-" + version)
    lock = os.path.join(package, VENV_LOCK)
    wheelhouse = os.path.join(package, VENV_WHEELHOUSE)
    manifest = os.path.join(package, VENV_MANIFEST)
    # The last installed package first; the operator package next, so a
    # package redone by hand after a dependency change (the derivation of
    # the last one then fails) is taken without removing anything.
    bases = [os.path.realpath(current)] if os.path.isdir(current) else []
    if update["package"] not in bases:
        bases.append(update["package"])
    failure = None
    for base in bases:
        if os.path.lexists(package) and os.path.realpath(package) != base:
            shutil.rmtree(package, ignore_errors=True)
        steps = []
        if not os.path.isdir(package):
            steps.append(("derive", [
                python, "-I", os.path.join(tools, "venv-staging.py"), "deriver",
                "--clone", repo, "--sha", sha,
                "--lock", os.path.join(base, VENV_LOCK),
                "--wheelhouse", os.path.join(base, VENV_WHEELHOUSE),
                "--python", python, "--output", package]))
        steps.append(("manifest", [
            python, "-I", os.path.join(tools, "venv-staging.py"), "produire",
            "--clone", repo, "--sha", sha, "--lock", lock,
            "--wheelhouse", wheelhouse, "--python", python, "--scelle",
            "--version", version, "--output", manifest]))
        failure = None
        for step, argv in steps:
            error = _venv_step(argv)
            if error:
                failure = {"state": "refused", "from": live, "to": version,
                           "step": step, "reason": error}
                break
        if failure is None:
            break
    if failure is not None:
        return failure
    # #7212: the switch re-pins the config this executor actually reads; a
    # caller without one (older callers, tests) keeps the previous argv.
    activate = [python, "-I", os.path.join(tools, "bascule.py"),
                "activer", "--venv", venv, "--version", version,
                "--precedent", live_build]
    if options.get("config_path"):
        activate += ["--staging-config", options["config_path"]]
    steps = [
        ("prepare", [python, "-I", os.path.join(tools, "bascule.py"),
                     "preparer", "--venv", venv, "--src", tree,
                     "--version", version, "--python", python,
                     "--lock", lock, "--wheelhouse", wheelhouse,
                     "--manifeste", manifest, "--verificateur",
                     os.path.join(tools, "venv-staging.py")]),
        ("activate", activate),
    ]
    for step, argv in steps:
        error = _venv_step(argv)
        if error:
            return {"state": "refused", "from": live, "to": version,
                    "step": step, "reason": error}
    # The next timer pass starts the new venv: prove it launches the
    # executor first, through the link that pass reads.
    error = _venv_step([os.path.join(os.path.dirname(venv), BASCULE_CURRENT,
                                     "bin", "python"), "-I", "-m",
                        "ameesh.staging_executor", "--help"])
    if error:
        retour = [python, "-I", os.path.join(tools, "bascule.py"),
                  "retour", "--venv", venv]
        if options.get("config_path"):
            retour += ["--staging-config", options["config_path"]]
        back = _venv_step(retour)
        return {"state": "rolled back" if back is None else "refused",
                "from": live, "to": version, "step": "launch",
                "reason": error if back is None
                else "%s; retour: %s" % (error, back)}
    # The package becomes the base of the next derivation; older ones go.
    link = current + ".tmp"
    try:
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(os.path.basename(package), link)
        os.replace(link, current)
        for name in os.listdir(work):
            path = os.path.join(work, name)
            if (name.startswith("paquet-") and name != VENV_PACKAGE_CURRENT
                    and path not in (package, base)):
                shutil.rmtree(path, ignore_errors=True)
    except OSError as exc:
        return {"state": "installed", "from": live, "to": version,
                "note": "package link: " + (exc.strerror or type(exc).__name__)}
    return {"state": "installed", "from": live, "to": version}


def interpreter_drift(options) -> dict:
    """#9685: the live venv interpreter pins changed by a host upgrade.

    A patch upgrade of `/usr/bin/python3.x` changes the bytes behind the live
    venv's `bin/python` symlink; the sealed manifest and `expected_sha256`
    then describe the old binary, although no byte of the venv moved. Returns
    {} when there is nothing to rebuild, otherwise the live build, the current
    base interpreter and the pinned paths that changed.

    Closed on doubt: a mismatch is a drift only for a pin that names the live
    (or stable) venv's `bin/python`, is still a symlink to the configured base
    interpreter, and passes the same ownership guard as `fingerprints`. Any
    other mismatch keeps the ordinary fingerprint refusal."""
    update = options.get("venv_update")
    if not isinstance(update, dict):
        return {}
    python = update.get("python")
    expected = options.get("expected_sha256")
    if not isinstance(python, str) or not isinstance(expected, dict) or not expected:
        return {}
    build = _live_build(options)
    if not build:
        return {}
    base = os.path.dirname(_venv_path(options))
    live_dir = os.path.realpath(os.path.join(base, "venv-" + build))
    stable_dir = os.path.realpath(_venv_path(options))
    interpreter, digest = _interpreter_digest(python)
    if not digest:
        return {}
    changed = []
    for path, previous in sorted(expected.items()):
        if not isinstance(path, str) or os.path.basename(path) != "python":
            continue
        holder = os.path.dirname(os.path.dirname(os.path.abspath(path)))
        if os.path.realpath(holder) not in (live_dir, stable_dir):
            continue
        if (not os.path.islink(path)
                or os.path.realpath(path) != interpreter
                or previous == digest):
            continue
        problem = path_problem(path)
        if problem:
            return {}
        changed.append((path, previous))
    if not changed:
        return {}
    # The rebuild repins every entry of the live venv. Only an
    # interpreter-only drift may reach it: a probe, package or script pin
    # that also differs is a real surprise, left to the ordinary refusal.
    changed_paths = {path for path, _ in changed}
    for path, previous in sorted(expected.items()):
        if path in changed_paths:
            continue
        try:
            real = os.path.realpath(path)
            actual = (_tree_sha256(real) if os.path.isdir(real)
                      else _sha256(real))
        except OSError:
            return {}
        if actual != previous:
            return {}
    return {"build": build, "interpreter": interpreter, "sha256": digest,
            "previous": changed[0][1], "paths": [path for path, _ in changed]}


def rebuild_interpreter(options, drift: dict) -> dict:
    """#9685: rebuild the live commit's venv on the current base interpreter.

    The same sealed route as #7164, forced under the build-qualified version
    `venv-<sha7>-<interpreter7>`; the running process keeps its own concrete
    directory, and `activer` repins the configuration. Never raised: the
    outcome names the refused step."""
    update = options.get("venv_update")
    if not isinstance(update, dict):
        return {"state": "refused", "reason": "venv_update is not configured"}
    live = _venv_commit(drift.get("build") or "")
    if not live:
        return {"state": "refused", "reason": "live venv unreadable"}
    repo = str(Path(options.get("repo") or "").resolve())
    if not os.path.isdir(repo):
        return {"state": "refused", "from": live,
                "reason": "repo not found (%s)" % repo}
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", "--quiet",
             "--end-of-options", live + "^{commit}"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"state": "refused", "from": live,
                "reason": "git: " + type(exc).__name__}
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return {"state": "refused", "from": live,
                "reason": "live commit not readable (%s)" % live}
    from ameesh import release_cutoff
    try:
        folder, tree = release_cutoff._worktree(
            repo, sha, prefix=INTERPRETER_WORKTREE_PREFIX)
    except Exception as exc:  # noqa: BLE001 - a preparation never raises
        return {"state": "refused", "from": live, "to": sha[:7],
                "step": "worktree",
                "reason": public_reason(type(exc).__name__ + ": " + str(exc))}
    try:
        return refresh_venv(options, repo, tree, sha, force=True)
    finally:
        try:
            release_cutoff._drop_worktree(repo, folder, tree)
        except Exception:  # noqa: BLE001 - the kept tree is not the outcome
            pass


def forge_runs(slug: str, sha: str) -> list:
    """The workflow runs of one exact commit, read anonymously at the forge."""
    url = "%s/repos/%s/actions/runs?head_sha=%s&per_page=100" % (FORGE_API, slug, sha)
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ameesh-staging-executor"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ForgeUnreadable("HTTP %d" % exc.code) from exc
    except (OSError, ValueError) as exc:
        raise ForgeUnreadable(type(exc).__name__) from exc
    runs = body.get("workflow_runs") if isinstance(body, dict) else None
    if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
        raise ForgeUnreadable("unexpected response")
    if int(body.get("total_count") or 0) > len(runs):
        raise ForgeUnreadable("more than %d runs" % len(runs))
    return runs


def forge_jobs(slug: str, run_id) -> list:
    """The jobs of one workflow run, read anonymously at the forge.

    Closed by default: a missing, malformed, inconsistent or truncated
    listing is unreadable, never a partial proof of the parts."""
    if type(run_id) is not int or run_id <= 0:
        raise ForgeUnreadable("invalid run id")
    url = ("%s/repos/%s/actions/runs/%d/jobs?per_page=100&filter=latest"
           % (FORGE_API, slug, run_id))
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ameesh-staging-executor"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ForgeUnreadable("HTTP %d" % exc.code) from exc
    except (OSError, ValueError) as exc:
        raise ForgeUnreadable(type(exc).__name__) from exc
    jobs = body.get("jobs") if isinstance(body, dict) else None
    count = body.get("total_count") if isinstance(body, dict) else None
    if (not isinstance(jobs, list) or type(count) is not int
            or count != len(jobs) or not all(isinstance(job, dict) for job in jobs)):
        raise ForgeUnreadable("unexpected response")
    if count >= 100:
        raise ForgeUnreadable("job list may be truncated")
    return jobs


def _jobs_verdict(tests: dict, jobs, sha: str) -> str | None:
    """#11562: the parts judgement of a completed `tests` run.

    The same classification as the merge gate (`radar.conclusion_result`,
    canon §3 and decision #128512): a negative job (`FAILURE`) always
    removes the proof; a non-conclusive job (cancelled, skipped, neutral,
    optional) never does; the required aggregate `tests` itself must have
    concluded green. The aggregate names and `tests` rule are shared with
    the release gate (`release_cutoff._aggregates`)."""
    from ameesh import radar, release_cutoff
    if not isinstance(jobs, list) or not jobs or not all(
            isinstance(job, dict) and isinstance(job.get("name"), str)
            and job["name"] and isinstance(job.get("status"), str)
            for job in jobs):
        return "tests of %s without readable jobs" % sha[:12]
    classified = [(job, radar.conclusion_result(job.get("status"), job.get("conclusion")))
                  for job in jobs]
    aggregates = {job["name"] for job in release_cutoff._aggregates({"jobs": jobs})}
    if not aggregates:
        return "tests of %s without aggregate job" % sha[:12]
    for job, result in classified:
        if result == radar.CI_NEGATIVE_RESULT:
            return "red %s (%s)" % (
                job["name"], tests.get("html_url") or tests.get("id"))
        if job["name"] in aggregates and result != radar.CI_GREEN_RESULT:
            return "tests of %s aggregate %s %s" % (
                sha[:12], job["name"],
                job.get("conclusion") or job.get("status"))
    return None


def run_verdict(runs: list, sha: str, *, packet: bool = False,
                jobs_of=None, slug: str = "") -> str | None:
    """None when the exact commit is green, else the refusal.

    The latest run of the required aggregate (`tests`) must prove its parts
    (`_jobs_verdict`) and no gating workflow's latest run may be negative
    (same `radar.conclusion_result` classification as the merge gate). A
    packet head must have been judged by its PR's full suite
    (`ci-full-<sha>`)."""
    from ameesh import radar
    latest = {}
    for run in runs:
        if run.get("head_sha") != sha or run.get("event") not in _GATING_EVENTS:
            continue
        path = str(run.get("path") or "").partition("@")[0]
        if path not in latest or int(run.get("id") or 0) > int(latest[path].get("id") or 0):
            latest[path] = run
    for path in sorted(latest):
        run = latest[path]
        if radar.conclusion_result(run.get("status"),
                                   run.get("conclusion")) == radar.CI_NEGATIVE_RESULT:
            return "red %s (%s)" % (run.get("name") or path, run.get("html_url") or run.get("id"))
    tests = latest.get(TESTS_WORKFLOW)
    if tests is None:
        return "no tests run for %s" % sha[:12]
    if packet and (tests.get("event") != "pull_request"
                   or "ci-full-" + sha not in str(tests.get("display_title") or "")):
        return "packet head %s without its full PR suite" % sha[:12]
    if tests.get("status") != "completed":
        return "tests of %s still %s" % (sha[:12], tests.get("status"))
    result = radar.conclusion_result(tests.get("status"), tests.get("conclusion"))
    if result == radar.CI_GREEN_RESULT:
        return None
    if result == radar.CI_NEGATIVE_RESULT:
        return "tests of %s %s" % (sha[:12], tests.get("conclusion"))
    jobs = (jobs_of or forge_jobs)(slug, tests.get("id"))
    return _jobs_verdict(tests, jobs, sha)


def forge_ci(repo: str, slug: str, sha: str, *, runs_of=None, jobs_of=None) -> tuple:
    """#5500: (refusal or None, evidence) for the requested commit.

    The canon's §11 bis: the commit's own green CI, or the tree of a green
    packet PR head (`release_cutoff.packet_head`: same tree, no conflict
    resolution), or that head when the merge only adds validated cutoff
    landings to it (`release_cutoff.packet_release_head`, #8544). A
    `[skip ci]` release commit inherits its first parent, as in
    `release_cutoff.commit_is_green`; a landing merge never does.
    Commit structure is read in the guarded clone, CI only at the forge."""
    from ameesh import release_cutoff
    runs_of = runs_of or forge_runs
    jobs_of = jobs_of or forge_jobs
    current = sha
    refusal = None
    try:
        for _ in range(32):
            own = run_verdict(runs_of(slug, current), current,
                              jobs_of=jobs_of, slug=slug)
            if own is None:
                return None, "CI green on %s" % current
            refusal = refusal or own
            head = release_cutoff.packet_head(repo, current)
            if head and run_verdict(runs_of(slug, head), head, packet=True,
                                    jobs_of=jobs_of, slug=slug) is None:
                return None, "tree of %s is green packet head %s" % (current, head)
            # #8544: the packet was merged on a cutoff landing, so the trees
            # differ by the release commit only. The PR head's full suite is
            # the same proof as above; `packet_release_head` proves the delta
            # is release content (validated landings, no conflict resolution).
            head = release_cutoff.packet_release_head(repo, current)
            if head and run_verdict(runs_of(slug, head), head, packet=True,
                                    jobs_of=jobs_of, slug=slug) is None:
                return None, "release delta of %s over green packet head %s" % (
                    current, head)
            if (release_cutoff._landing_release(repo, current)
                    or not release_cutoff._release_commit(repo, current)):
                return CI_REFUSAL + refusal, ""
            parent = release_cutoff._out(repo, "rev-parse", "--verify", current + "^1")
            if not re.fullmatch(r"[0-9a-f]{40}", parent):
                return CI_REFUSAL + "release parent unreadable", ""
            current = parent
    except ForgeUnreadable as exc:
        return CI_REFUSAL + "unreadable (%s)" % exc, ""
    return CI_REFUSAL + "release chain too long", ""


def _record(db, key, data, *, lease):
    # A stale executor must never overwrite its successor's shared request.
    # Recheck and journal in the SAME transaction under the execution lock.
    if lease.remaining() <= 0:
        raise RuntimeError("staging execution lease expired before journal write")
    # The CAS below also renews the server expiry. Measure from before the
    # call, and extend the local monotonic deadline from the same instant:
    # otherwise a slow preparation renews in the database without surviving
    # its own local deadline (#4898 N1).
    started = time.monotonic()
    with db.transaction() as tx:
        st = storage.of(tx)
        epoch = st.work.land_lock(lease.key, lease.owner, lease.ttl, epoch=lease.epoch)
        if epoch != lease.epoch:
            raise RuntimeError("staging execution lease lost before journal write")
        if not lease.note_renewed(epoch, started):
            raise RuntimeError("staging execution lease expired before journal write")
        return st.events.record(EVENT, "staging-request:" + key, None, data)


def _worktree_prefix(run) -> str:
    return WORKTREE_PREFIX + str(run) + "-"


def _retained_trees(repo: str, run) -> list[tuple[str, str]]:
    """The kept worktrees of an attempt run, as (folder, worktree)."""
    if not run:
        return []
    prefix = _worktree_prefix(run)
    base = os.path.dirname(os.path.abspath(repo)) or tempfile.gettempdir()
    try:
        entries = list(os.scandir(base))
    except OSError:
        return []
    found = []
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        found.append((entry.path, os.path.join(entry.path, "worktree")))
    return found


def _drop_retained(repo: str, run) -> None:
    """Remove the worktrees an attempt kept when its execution lease was lost.

    The caller has already proved the old execution stopped (the quiescence
    probe), so no process can still be using them. An absent tree is not an
    error: the attempt may have died before creating it.
    """
    from ameesh import release_cutoff
    for folder, tree in _retained_trees(repo, run):
        release_cutoff._drop_worktree(repo, folder, tree)


def latest(db, key):
    rows = storage.of(db).events.recent_type(
        EVENT, 60, 1, object="staging-request:" + key)
    return rows[0]["data"] if rows else None


def start_expired(request: dict, now: float | None = None) -> bool:
    """#6776: a pending request past its start deadline is never taken.

    The deadline only judges a request no attempt started: a running one
    carries the deployment's own deadline, judged by staging_watch."""
    deadline = request.get("deadline")
    return (request.get("state") == "pending"
            and isinstance(deadline, (int, float)) and not isinstance(deadline, bool)
            and (time.time() if now is None else now) >= deadline)


def _terminal(request: dict, state: str, **fields) -> dict:
    """A terminal snapshot; the last refusal stays apart from the outcome."""
    data = dict(request, state=state, **fields)
    blocked = data.pop("blocked_reason", None)
    if blocked:
        data["last_blocked_reason"] = blocked
    return data


def _expire(db, key, request, *, lease) -> dict:
    data = _terminal(request, EXPIRED, expired_at=time.time(),
                     reason="start deadline exceeded")
    _record(db, key, data, lease=lease)
    return data


def cancel(db, cfg, options, request_id, *, reason, actor):
    """#6776: cancel a pending request, journaled with its actor and reason.

    Same guard as submit (the executor configuration and the shared
    execution lease). A running request is refused: a sequence is never
    killed from here, only stopped by its own monitor."""
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("cancel requires a reason")
    if not str(actor or "").strip():
        raise ValueError("cancel requires an actor")
    lease = ExecutionLease(db, options["role"], cfg.host, options["key"])
    if lease.acquire() is None:
        raise RuntimeError("staging execution busy; request not cancelled")
    try:
        current = latest(db, options["key"])
        if not current or current.get("request") != request_id:
            raise RuntimeError("not the current staging request: " + request_id)
        state = current.get("state")
        if state == "running":
            raise RuntimeError("staging request running: a sequence is never "
                               "killed; not cancelled")
        if state != "pending":
            raise RuntimeError("staging request already terminal: " + str(state))
        data = _terminal(current, CANCELLED, cancelled_at=time.time(),
                         cancelled_by=actor, reason=reason)
        _record(db, options["key"], data, lease=lease)
        return data
    finally:
        lease.release()


def submit(db, cfg, options, sha, *, included=()):
    """Queue a commit without executing any host operation in this process."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("submit requires an exact commit")
    lease = ExecutionLease(db, options["role"], cfg.host, options["key"])
    if lease.acquire() is None:
        raise RuntimeError("staging execution busy; request not replaced")
    try:
        previous = latest(db, options["key"])
        if previous and previous["state"] in ("pending", "running"):
            if previous["sha"] == sha:
                blocked = str(previous.get("blocked_reason") or "")
                if blocked:
                    # #6520: a blocked request is not a queued handoff. The
                    # release must name the blocker, never report "rien à
                    # corriger" from a normal submit return.
                    raise RuntimeError("staging request blocked: " + blocked)
                return previous
            if not previous.get("blocked_reason"):
                raise RuntimeError("an unfinished staging request already exists")
        if previous and previous["sha"] == sha and previous["state"] in SETTLED:
            # #9567: a failed, blocked or cancelled attempt of this commit is
            # the alarm; the next release pass must not emit another one and
            # deploy the moment a preflight turns green. Only an expiry no
            # candidate ever took is reopened here, as the same request.
            if (previous["state"] != EXPIRED or previous.get("run")
                    or previous.get("last_blocked_reason")):
                raise RequestSettled(previous)
            return _reopen(db, options, previous, lease=lease)
        data = _queued(previous, options, sha, included, uuid.uuid4().hex)
        _record(db, options["key"], data, lease=lease)
        return data
    finally:
        lease.release()


def _queued(previous, options, sha, included, request_id) -> dict:
    """A pending request, with what the previous attempt leaves to settle."""
    data = dict(request=request_id, sha=sha, state="pending",
                included=[int(lot) for lot in included], notify=options["role"],
                deadline=time.time() + options.get("start_timeout_s", 300))
    if previous and previous["state"] not in ("completed", "partial"):
        if previous.get("run"):
            data.update(previous_host=previous["host"], previous_run=previous["run"])
        elif previous.get("previous_run"):
            data.update(previous_host=previous["previous_host"],
                        previous_run=previous["previous_run"])
        # #5450: an unproved stop's units are settled by the next attempt,
        # before its quiescence probe; their pid must survive a new submit.
        for field in ("unit_pid", "return_pid", "return_recovery"):
            if previous.get(field):
                data[field] = previous[field]
        blocked = previous.get("blocked_reason") or previous.get("last_blocked_reason")
        if previous.get("return_recovery") and blocked:
            data["blocked_reason"] = blocked
    return data


def _reopen(db, options, previous, *, lease, **fields) -> dict:
    """#9567: the same request, pending again with a fresh start deadline;
    the previous attempt's run still requires its quiescence proof."""
    data = _queued(previous, options, previous["sha"], previous.get("included") or (),
                   previous["request"])
    data.update(fields, reopened_at=time.time(),
                reopened=int(previous.get("reopened") or 0) + 1)
    _record(db, options["key"], data, lease=lease)
    return data


def resume(db, cfg, options, request_id, *, reason, actor):
    """#9567: reopen the current settled request, traced, never a new one.

    Same guard as submit and cancel: the execution lease. Only the current
    request, and only once it ended failed, expired or cancelled."""
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("resume requires a reason")
    if not str(actor or "").strip():
        raise ValueError("resume requires an actor")
    lease = ExecutionLease(db, options["role"], cfg.host, options["key"])
    if lease.acquire() is None:
        raise RuntimeError("staging execution busy; request not resumed")
    try:
        current = latest(db, options["key"])
        if not current or current.get("request") != request_id:
            raise RuntimeError("not the current staging request: " + request_id)
        if current.get("state") not in SETTLED:
            raise RuntimeError("staging request not settled: " + str(current.get("state")))
        return _reopen(db, options, current, lease=lease, resumed_by=actor,
                       resume_reason=reason)
    finally:
        lease.release()


def _wake_snapshot_states(db, run: str) -> set:
    try:
        rows = storage.of(db).events.recent_type(
            staging_watch.EVENT, 1, 50, object="staging-run:" + run)
    except Exception:  # noqa: BLE001 - absent proof is handled by the fallback
        return set()
    out = set()
    for row in rows or ():
        data = row.get("data") if isinstance(row, dict) else None
        if isinstance(data, dict) and data.get("state"):
            out.add(str(data["state"]))
    return out


def _wake_named_error(db, run: str) -> str:
    try:
        rows = storage.of(db).events.recent_type(
            staging_watch.EVENT, 1, 1, object="staging-run:" + run)
    except Exception:  # noqa: BLE001
        return ""
    if not rows:
        return ""
    data = rows[0].get("data") if isinstance(rows[0], dict) else None
    if isinstance(data, dict):
        return public_reason(data.get("reason"))
    return ""


def _wake_fail(db, host, wake, sha, *, run, started, timeout, notify,
               reason, code=None, now=None) -> dict:
    """Terminal failed wake + a failed sequence snapshot for the alert."""
    at = float(time.time() if now is None else now)
    failed = staging_wake.update(
        db, host, wake, state="failed", now=at,
        reason=public_reason(reason) or "reveil staging en echec",
        exit=code, finished_ts=at, run=run, outcome="failed")
    # staging.sh publishes its own terminal failure when it can. Without one
    # (crash, refused start, invalid proof), the existing staging_interrupted
    # alert needs this bounded failed snapshot of the same run.
    if not (_wake_snapshot_states(db, run) & {"failed", "unattested"}):
        try:
            staging_watch.record(db, {
                "run": run, "sha": sha, "state": "failed",
                "started": float(started),
                "deadline": float(started) + float(timeout),
                "notify": notify,
                "hosts": {host: {"stage": "reveil", "verdict": "ko",
                                 "since": float(started)}},
                "reason": public_reason(reason) or "reveil staging en echec",
            })
        except Exception:  # noqa: BLE001 - the failed wake remains the proof
            pass
    return failed


def _wake_complete(db, cfg, host, target, wake, proof, *, run, now):
    """Merge the wake proof into the target attestation, or close superseded."""
    from ameesh import release_cutoff
    topology = release_cutoff.staging_topology_of(cfg)
    if not getattr(topology, "hosts", ()):
        raise staging_wake.WakeProofError("topologie staging illisible")
    current = staging_wake.current_target(db, host, topology=topology)
    if current is None:
        # L'hote n'est plus reporte : une attestation plus recente le prouve
        # deja actif. Aucune nouvelle preuve n'est fabriquee.
        return staging_wake.update(
            db, host, wake, state="done", now=now,
            outcome="deja_atteste", finished_ts=now, run=run)
    if current.get("sha") != target.get("sha"):
        return staging_wake.update(
            db, host, wake, state="failed", now=now,
            outcome="superseded", finished_ts=now, run=run,
            reason="cible staging changee (%s)" % str(current.get("sha") or "")[:12])
    _merged, event_id = staging_wake.complete_attestation(
        db, current, host, proof, topology=topology, now=now)
    return staging_wake.update(
        db, host, wake, state="done", now=now, outcome="attested",
        attestation_event=event_id, finished_ts=now, run=run)


def _wake_tick(db, cfg, options, env, lease, execution,
               sequence_settings) -> dict | None:
    """One wake request at a time, only when no staging/release is busy."""
    pending = staging_wake.pending_requests(db)
    if not pending:
        return None
    busy = staging_wake.release_busy(cfg, db)
    if busy:
        return {"state": "waiting", "reason": busy,
                "wake": pending[0].get("host")}
    elected = role_run.live(db, options["role"])
    if not elected["held"] or elected.get("holder") != cfg.host:
        return {"state": "standby", "reason": "role changed"}
    wake = pending[0]
    host = str(wake["host"])
    sha = str(wake["sha"]).lower()
    from ameesh import release_cutoff
    topology = release_cutoff.staging_topology_of(cfg)
    target = staging_wake.current_target(db, host, topology=topology)
    if target is None or target.get("sha") != sha:
        failed = staging_wake.update(
            db, host, wake, state="failed", now=time.time(),
            outcome="superseded", finished_ts=time.time(),
            reason="cible staging absente ou changee")
        return {"state": "wake_failed", "host": host, "sha": sha,
                "outcome": "superseded", "wake_state": failed.get("state")}
    # #10765 : une demande liee a une preuve partielle devient caduque quand
    # une nouvelle sequence publie une autre attestation du meme commit qui
    # reporte encore l'hote (il n'a pas ete reveille) : on la solde sans
    # reveil. Si l'hote revient vraiment, l'adaptateur rearmera une demande
    # sur la nouvelle preuve (ensure_request compare proof_event).
    seen_proof = wake.get("proof_event")
    target_proof = staging_wake.target_event_id(target)
    if (seen_proof is not None and target_proof is not None
            and seen_proof != target_proof):
        failed = staging_wake.update(
            db, host, wake, state="failed", now=time.time(),
            outcome="superseded", finished_ts=time.time(),
            reason="preuve d'attestation remplacee")
        return {"state": "wake_failed", "host": host, "sha": sha,
                "outcome": "superseded", "wake_state": failed.get("state")}
    # #6761: same configuration refusal as a normal staging request; the
    # pending wake stays queued for a later tick.
    if sequence_settings is None:
        sequence_settings = sequence_config(cfg, env)
    failure = sequence_problem(cfg, env, options)
    if failure:
        return {"state": "waiting",
                "reason": SEQUENCE_REFUSAL + str(failure), "wake": host}
    problem = activation_problem(options, env)
    if problem:
        return {"state": "blocked", "reason": "unsafe activation: " + problem,
                "wake": host}
    prints, problem = fingerprints(options, env)
    if problem:
        return {"state": "blocked", "reason": FINGERPRINT_REFUSAL + problem,
                "wake": host}
    now = time.time()
    repo = str(Path(options["repo"]).resolve())
    timeout = float(options.get("timeout_s", staging_watch.STAGING_FALLBACK_S))
    run_id = uuid.uuid4().hex
    # Best effort fetch: the target commit is already in the clone (it was
    # attested), the host runtime may be a newer main commit to prove.
    try:
        subprocess.run(["git", "-C", repo, "fetch", "--no-tags", "origin"],
                       check=False, timeout=60, stdout=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    from ameesh import host_release
    reading = None
    try:
        reading = host_release._fresh_reading(cfg, db, host, now=now)
    except Exception:  # noqa: BLE001 - unreadable runtime means run staging
        reading = None
    runtime = str((reading or {}).get("ameesh_commit") or "").strip().lower()
    if runtime and staging_wake.commit_id(runtime):
        if sha.startswith(runtime) or runtime.startswith(sha):
            try:
                proof = staging_wake.active_proof(sha, runtime)
                wake = staging_wake.update(
                    db, host, wake, state="running", now=now, run=run_id,
                    started=now, deadline=now + timeout, execution=lease.owner,
                    outcome="", proof_event=staging_wake.target_event_id(target))
                done = _wake_complete(
                    db, cfg, host, target, wake, proof, run=run_id,
                    now=time.time())
                return {"state": "wake_done", "host": host, "sha": sha,
                        "outcome": done.get("outcome"),
                        "wake_state": done.get("state")}
            except Exception as exc:  # noqa: BLE001 - fail closed with alert
                _wake_fail(db, host, wake, sha, run=run_id, started=now,
                           timeout=timeout, notify=options["role"],
                           reason="hote deja a la cible : " + (
                               str(exc) if isinstance(
                                   exc, staging_wake.WakeProofError)
                               else type(exc).__name__))
                return {"state": "wake_failed", "host": host, "sha": sha,
                        "outcome": "deja_a_jour"}
        if _git_ancestor(repo, sha, runtime):
            # Ne jamais retrograder un runtime descendant de la cible : pas
            # de staging, pas d'attestation fabriquee a un sha inferieur.
            done = staging_wake.update(
                db, host, wake, state="done", now=now,
                runtime_commit=runtime, outcome="descendant",
                finished_ts=now,
                proof_event=staging_wake.target_event_id(target))
            return {"state": "wake_done", "host": host, "sha": sha,
                    "outcome": "descendant",
                    "wake_state": done.get("state")}
    try:
        wake = staging_wake.update(
            db, host, wake, state="running", now=now, run=run_id,
            started=now, deadline=now + timeout, execution=lease.owner,
            outcome="", reason="",
            proof_event=staging_wake.target_event_id(target))
    except Exception:
        # The request itself may already have moved (failed stale); do not
        # launch a host operation on an untracked wake.
        return {"state": "waiting", "reason": "wake state not running",
                "wake": host}
    folder, tree = release_cutoff._worktree(
        repo, sha, prefix=_worktree_prefix(run_id))
    journal = os.path.join(
        os.path.expanduser("~"), ".local", "state", "ameesh", "mise-a-jour",
        "reveil-%s.jsonl" % run_id)
    drop = True
    try:
        parent = os.path.dirname(journal)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        from .platform.child_environment import execution_transport
        child_env = execution_transport(dict(env))
        for key in ("AMEESH_TURN_ID", "STAGING_RUN_ID", "STAGING_PREVIOUS_RUN",
                    "STAGING_PREVIOUS_HOST"):
            child_env.pop(key, None)
        child_env["STAGING_RUN_ID"] = run_id
        child_env["STAGING_JOURNAL"] = journal
        started = float(wake.get("started") or now)
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))
        monitor = staging_watch.Monitor(db, run_id, fallback=wake)
        try:
            problem = tree_problem(tree)
            if problem:
                raise staging_wake.WakeProofError(
                    "unsafe activation: worktree: " + problem)
            argv = ["bash", str(Path(tree) / options.get(
                "script", "deploy/mise-a-jour/staging.sh")),
                "--reveil", host, sha]
            code, lost = role_run._run_under_lease(
                argv, child_env, lease, execution, watch=False,
                monitor=monitor.check, interval=staging_watch.WATCH_INTERVAL_S,
                stop_grace=staging_watch.STOP_GRACE_S)
        except Exception as exc:  # noqa: BLE001 - before any host mutation
            reason = (str(exc) if isinstance(exc, staging_wake.WakeProofError)
                      else "reveil staging : " + type(exc).__name__)
            _wake_fail(db, host, wake, sha, run=run_id, started=started,
                       timeout=timeout, notify=options["role"], reason=reason)
            return {"state": "wake_failed", "host": host, "sha": sha,
                    "outcome": "failed"}
        stop_reason = getattr(execution, "stop_reason", None)
        if isinstance(stop_reason, str) and stop_reason:
            monitor.stop(stop_reason)
            _wake_fail(db, host, wake, sha, run=run_id, started=started,
                       timeout=timeout, notify=options["role"],
                       reason=public_reason(stop_reason), code=code)
            return {"state": "wake_failed", "host": host, "sha": sha,
                    "outcome": "failed"}
        if lost:
            drop = False
            return {"state": "waiting", "reason": "execution lease lost",
                    "wake": host}
        if code == staging_watch.BUSY and not _wake_snapshot_states(db, run_id):
            # Another sequence won the shared start: requeue, no alert.
            requeued = staging_wake.update(
                db, host, wake, state="pending", now=time.time(),
                reason="another staging sequence running", run=None,
                started=None, deadline=None, execution=None, exit=None,
                finished_ts=None, outcome="")
            return {"state": "waiting", "reason": "another staging sequence running",
                    "wake": host, "wake_state": requeued.get("state")}
        if code == 0:
            try:
                proof = staging_wake.read_proof(
                    journal, host, sha, since=since)
                done = _wake_complete(
                    db, cfg, host, target, wake, proof, run=run_id,
                    now=time.time())
            except Exception as exc:  # noqa: BLE001 - no proof, no claims
                reason = (str(exc) if isinstance(
                    exc, staging_wake.WakeProofError)
                    else "preuve de reveil : " + type(exc).__name__)
                _wake_fail(db, host, wake, sha, run=run_id, started=started,
                           timeout=timeout, notify=options["role"],
                           reason=reason, code=code)
                return {"state": "wake_failed", "host": host, "sha": sha,
                        "outcome": "failed"}
            if done.get("state") == "failed":
                return {"state": "wake_failed", "host": host, "sha": sha,
                        "outcome": done.get("outcome"),
                        "wake_state": done.get("state")}
            return {"state": "wake_done", "host": host, "sha": sha,
                    "outcome": done.get("outcome"),
                    "wake_state": done.get("state")}
        reason = _wake_named_error(db, run_id)
        if not reason:
            reason = _wake_journal_error(journal, host)
        _wake_fail(db, host, wake, sha, run=run_id, started=started,
                   timeout=timeout, notify=options["role"],
                   reason=reason or ("staging.sh --reveil exit %s" % code),
                   code=code)
        return {"state": "wake_failed", "host": host, "sha": sha,
                "outcome": "failed"}
    finally:
        if drop:
            try:
                release_cutoff._drop_worktree(repo, folder, tree)
            except Exception:  # noqa: BLE001 - tree cleanup is best effort
                pass


def _wake_journal_error(path: str, host: str) -> str:
    try:
        with open(path, encoding="utf-8") as stream:
            lines = stream.read().splitlines()
    except OSError:
        return ""
    reason = ""
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("hote") != host:
            continue
        if row.get("verdict") == "ko" and row.get("detail"):
            reason = public_reason(row.get("detail"))
    return reason


def _readiness_heartbeat(db, cfg, options, problem, descriptor,
                         stop: threading.Event,
                         period: float | None = None) -> None:
    """#11716: republish the readiness every report period until `stop`.

    `publish_sequence_readiness` already rate-limits an unchanged verdict to
    one event per SEQUENCE_REPORT_S and never raises."""
    period = SEQUENCE_REPORT_S if period is None else period
    while not stop.wait(max(1.0, period)):
        publish_sequence_readiness(db, cfg, options, problem, descriptor)


def tick(db, cfg, options) -> dict:
    """Attempt one shared request on the elected, credentialed candidate."""
    host = cfg.host
    if host not in options["candidates"]:
        return {"state": "standby", "reason": "not a candidate"}
    # #7750: a candidate that never holds the role never completes a pass.
    # Prepare its own venv and canon copy from the last completed deployment
    # before any election decision, so a takeover never serves an older
    # reader; a no-op when the candidate is already current. The role holder
    # keeps the previous path — it goes straight to a request and refreshes
    # after its pass — so a wheel build never delays a deployment.
    before = role_run.live(db, options["role"])
    holder = bool(before["held"] and before.get("holder") == host)
    refresh = {} if holder else prepare_standby(db, cfg, options)
    # #6761: the sequence's configuration is proved on EVERY candidate, holder
    # or not: the preparation publishes its verdict for observation, and the
    # probe below refuses this take if it fails. It runs the same
    # `config.load`/`db.connect` as `staging_watch`, with the environment the
    # sequence will receive.
    from .platform.child_environment import execution_transport
    timeout = options.get("timeout_s", staging_watch.STAGING_FALLBACK_S)
    env = execution_transport(dict(os.environ, BASCULE_ENV=options["bascule_env"],
                                   STAGING_TIMEOUT_S=str(timeout)))
    sequence_settings = sequence_config(cfg, env)
    sequence_failure = sequence_problem(cfg, env, options)
    publish_sequence_readiness(db, cfg, options, sequence_failure,
                               sequence_settings, refresh=refresh)
    elected = role_run.live(db, options["role"])
    if not elected["held"] or elected.get("holder") != host:
        return {"state": "standby", "reason": "another role holder"}
    lease = ExecutionLease(db, options["role"], host, options["key"])
    if lease.acquire() is None:
        return {"state": "standby", "reason": "execution still leased"}
    execution = role_run._AlertsExecution(lease)
    execution.start()
    # ONE renewal loop covers the whole attempt: the pre-launch phase (probe,
    # fetch, merge-base, regression read, worktree) as well as the child.
    # Without it, a fetch or worktree slower than the 45 s local deadline was
    # reported as a lost lease although the database lease stayed fresh
    # (#4898 N1). The child runs with `watch=False`: a second loop renewing
    # the same epoch would race this one for nothing.
    renewal_stop = threading.Event()
    renewal = None
    heartbeat = None
    attempt_id = 0
    try:
        renewal = threading.Thread(target=role_run._watch_alerts_lease,
                                   args=(lease, execution, renewal_stop),
                                   name="staging-lease", daemon=True)
        renewal.start()
        # #11716: a timer tick is a oneshot service; while this attempt runs
        # (a rolling restart can wait a whole drain bound per runner), systemd
        # starts no other tick, and the staging-components report read a
        # stale tick although the executor was alive. The attempt keeps
        # publishing its readiness, on the same stop event as the renewal.
        heartbeat = threading.Thread(
            target=_readiness_heartbeat,
            args=(db, cfg, options, sequence_failure, sequence_settings,
                  renewal_stop),
            name="staging-readiness", daemon=True)
        heartbeat.start()
        request = latest(db, options["key"])
        if not request or request["state"] not in ("pending", "running"):
            wake_result = _wake_tick(
                db, cfg, options, env, lease, execution, sequence_settings)
            return wake_result if wake_result is not None else {"state": "idle"}
        def blocked(reason):
            if not execution.lost.is_set():
                _record(db, options["key"], dict(
                    request, blocked_reason=reason, notify=options["role"],
                    sequence_config=sequence_settings), lease=lease)
            return {"state": "blocked", "reason": reason}
        # Read again under the shared lease: a role change at acquisition
        # cannot authorize a new attempt under a stale election result.
        elected = role_run.live(db, options["role"])
        if not elected["held"] or elected.get("holder") != host:
            return {"state": "standby", "reason": "role changed"}
        # #10423: a burst VM being powered on is waited for, bounded by its
        # wake delay (#10462: one whose stop is pending, by the stop bound):
        # the pending request stays a live handoff (no blocked
        # reason, no urgent alert). Its start deadline is carried past that
        # bound by one ordinary start window (B ameesh-cx2, ameesh-dev3): the
        # first tick after the bound still takes the request if the host
        # answers, or names the urgent refusal before the expiry if it does
        # not.
        if (isinstance(sequence_failure, WakeWait)
                and request.get("state") == "pending"
                and time.time() < sequence_failure.until):
            from . import resources
            window = resources.finite_float(options.get("start_timeout_s"))
            carried = sequence_failure.until + (
                window if window is not None and window > 0 else 300.0)
            deadline = request.get("deadline")
            if (isinstance(deadline, (int, float))
                    and not isinstance(deadline, bool)):
                deadline = max(float(deadline), carried)
            else:
                deadline = carried
            waiting = dict(request, deadline=deadline,
                           waiting_reason=str(sequence_failure))
            waiting.pop("blocked_reason", None)
            if waiting != request and not execution.lost.is_set():
                _record(db, options["key"], waiting, lease=lease)
            return {"state": "waiting", "reason": str(sequence_failure)}
        # The wait, if any, is over: its reason is not carried further.
        request = dict(request)
        request.pop("waiting_reason", None)
        # #6776: past its start deadline, a pending request is terminal,
        # blocked or not: no candidate takes it, even after a takeover.
        if start_expired(request):
            return _expire(db, options["key"], request, lease=lease)
        # #6761: a sequence that cannot resolve the executor's own base never
        # takes the request: a named refusal, no run, and the request stays
        # pending for another candidate. The refusal is also what the alerts
        # pass names, instead of a generic "reprise refusée".
        if sequence_failure:
            reason = SEQUENCE_REFUSAL + sequence_failure
            if request.get("blocked_reason") == reason:
                return {"state": "blocked", "reason": reason}
            return blocked(reason)
        # #5500: nothing below may read or run what another account can
        # write. A refusal alerts the pilot (staging_interrupted) and makes
        # no host operation, not even the recovery of a previous attempt.
        problem = activation_problem(options, env)
        if problem:
            reason = "unsafe activation: " + problem
            if request.get("blocked_reason") == reason:
                return {"state": "blocked", "reason": reason}
            return blocked(reason)
        # #9685: a patch upgrade of the host interpreter changes the bytes
        # behind the live venv's bin/python symlink without touching the venv.
        # Its sealed manifest and our expected_sha256 pins then describe the
        # old binary, and every request would be refused as a fingerprint
        # surprise. Rebuild the live commit's venv on the current interpreter
        # (a new build-qualified directory, never an in-place change), re-read
        # the repinned configuration, then fingerprint normally. A failed
        # rebuild is a named refusal, urgent like any blocked request.
        drift = interpreter_drift(options)
        if drift:
            if not options.get("config_path"):
                return blocked(INTERPRETER_REFUSAL + "host interpreter "
                               "changed; no config_path to repin it")
            outcome = rebuild_interpreter(options, drift)
            request = dict(request, interpreter_refresh=dict(
                drift, result=outcome))
            if outcome.get("state") != "installed":
                reason = (INTERPRETER_REFUSAL + "host interpreter changed; "
                          "rebuild %s: %s"
                          % (outcome.get("step") or outcome.get("state") or "?",
                             outcome.get("reason") or "unknown"))
                if request.get("blocked_reason") == reason:
                    return {"state": "blocked", "reason": reason}
                return blocked(public_reason(reason, 400))
            try:
                options = settings(options["config_path"])
            except (OSError, ValueError) as exc:
                return blocked(INTERPRETER_REFUSAL + "rebuild installed but "
                               "the repinned configuration is unreadable: "
                               + type(exc).__name__)
        # #11284: the pinned quiescence probe follows the last deployed
        # commit, not the frozen checkout it was first installed from. Repin
        # before fingerprinting so the sequence runs the current probe.
        repo = str(Path(options["repo"]).resolve())
        deployed = deployed_commit(db, options["key"])
        if deployed and options.get("quiescence_probe"):
            outcome = refresh_probe(options, repo, deployed,
                                    verify=forge_verifier(options, repo))
            if outcome.get("state") == "installed" and options.get("config_path"):
                try:
                    options = settings(options["config_path"])
                except (OSError, ValueError):
                    pass
        # #5665: the probe and its notifier, read and fingerprinted before
        # any host operation; recorded in the attempt.
        prints, problem = fingerprints(options, env)
        if problem:
            reason = FINGERPRINT_REFUSAL + problem
            if request.get("blocked_reason") == reason:
                return {"state": "blocked", "reason": reason}
            return blocked(reason)
        # Every record of this pass carries them, the probe's refusal too.
        # #5727: so does the commit of the canon this host reads, compared
        # with the agents' canon by the alerts pass.
        # #7164: and the version this executor runs, read by the same pass.
        request = dict(request, fingerprints=prints, canon_ref=canon_commit(cfg),
                       executor_venv=executor_venv(options))
        # #6520 second review: tie the request to this execution before the
        # long preparation below (host operations, fetch, worktree), so a
        # reader can tell a pending handoff this host is working on from a
        # foreign lease, and a blocked request (which keeps state pending)
        # never proves live staging.
        if request.get("execution") != lease.owner:
            request = dict(request, execution=lease.owner)
            _record(db, options["key"], request, lease=lease)
        # #5450: a previous stop that could not prove its workstation units
        # stopped left their pid in the request. Settle them before any other
        # host operation; the kept worktree stays until they are proved gone.
        guard_pid = request.get("unit_pid") or request.get("return_pid")
        if isinstance(guard_pid, int) and guard_pid > 0:
            from ameesh import release_cutoff as _release_cutoff
            note, settled = _release_cutoff._settle_poste_units(
                guard_pid, lambda seconds: time.sleep(seconds))
            if not settled:
                return blocked("previous stop not proved: "
                               + (note or "workstation units unreadable"))
            request = dict(request)
            request.pop("unit_pid", None)
            request.pop("return_pid", None)
        env.pop("AMEESH_TURN_ID", None)
        # Only this attempt names its run and a proved-stopped predecessor;
        # never a value inherited from the unit's environment (review qa-01).
        env.pop("STAGING_RUN_ID", None)
        env.pop("STAGING_PREVIOUS_RUN", None)
        env.pop("STAGING_PREVIOUS_HOST", None)
        if request["state"] == "running" or request.get("previous_run"):
            probe = options.get("quiescence_probe")
            if not probe:
                return blocked("quiescence probe missing")
            env.update(STAGING_PREVIOUS_HOST=request.get("previous_host") or request["host"],
                       STAGING_PREVIOUS_RUN=request.get("previous_run") or request["run"])
            # The probe itself is bounded by the same execution watchdog.
            # It must inspect remote operations too, never just a local PID.
            code, lost = role_run._run_under_lease(probe, env, lease, execution,
                                                   watch=False)
            if code or lost:
                return blocked("old execution not proved stopped")
            # #5450: a supervisor killed before its bounded return leaves the
            # return state in the kept tree. The next tick must not drop it
            # and restart silently: it mails the manual fallback and keeps the
            # guard, as the pilot's arbitration requires.
            from ameesh import release_cutoff as _release_cutoff
            for run in (request.get("run"), request.get("previous_run")):
                for _folder, tree in _retained_trees(repo, run):
                    if not os.path.isfile(os.path.join(
                            tree, _release_cutoff.STAGING_RETURN_STATE)):
                        continue
                    # One mail per interrupted return, not one per timer pass.
                    if request.get("return_recovery"):
                        return {"state": "blocked",
                                "reason": request.get("blocked_reason")
                                or "retour apres arret interrompu"}
                    # #11285 : une etape `redemarrer` interrompue reprend
                    # d'elle-meme (redemarrage idempotent, aucun retour
                    # previous-sha) des que l'ancienne execution est prouvee
                    # arretee ; un echec garde la garde et remet la marche
                    # manuelle au pilote, comme le retour.
                    etat_arret = _release_cutoff._return_state(tree)
                    if etat_arret.get("step") == "redemarrer":
                        retour_env = dict(env)
                        for cle in ("STAGING_RUN_ID", "STAGING_PREVIOUS_RUN",
                                    "STAGING_PREVIOUS_HOST"):
                            retour_env.pop(cle, None)
                        retour_env["STAGING_TIMEOUT_S"] = str(timeout)
                        retour = _release_cutoff._return_after_stop(
                            tree, request["sha"], env=retour_env,
                            budget=_release_cutoff._return_budget(
                                float(request.get("started") or time.time()),
                                timeout_s=float(options.get(
                                    "return_timeout_s",
                                    _release_cutoff.STAGING_RETURN_TIMEOUT_S)),
                                service_timeout_s=float(options.get(
                                    "service_timeout_s",
                                    _release_cutoff.STAGING_SERVICE_TIMEOUT_S))))
                        if retour.get("ok") and retour.get("drop"):
                            continue
                        reason = ("reprise du redemarrage apres arret non "
                                  "conclue: "
                                  + (retour.get("note")
                                     or "unites de l'hote non prouvees")
                                  + "; sources kept")
                        if not retour.get("ok") and not retour.get("mailed"):
                            if db is not None:
                                _release_cutoff._manual_return_mail(
                                    db, tree, request.get("notify"),
                                    retour.get("note"))
                        enregistre = dict(
                            request, blocked_reason=reason,
                            return_recovery=True)
                        if retour.get("pid"):
                            enregistre["return_pid"] = retour["pid"]
                        _record(db, options["key"], enregistre, lease=lease)
                        if not retour.get("drop"):
                            note = reason + "; unites de l'hote non prouvees"
                            return {"state": "blocked",
                                    "reason": note,
                                    "run": request.get("run")}
                        return {"state": "blocked", "reason": reason,
                                "run": request.get("run")}
                    remise = _release_cutoff._manual_return_mail(
                        db, tree, request.get("notify"),
                        "superviseur interrompu avant la fin du retour")
                    if remise:
                        reason = ("retour apres arret interrompu: marche manuelle "
                                  "remise au pilote; sources kept")
                    else:
                        # #7792 B : le motif consigné ne peut pas affirmer une
                        # remise qui n'a pas eu lieu ; l'alerte
                        # `staging_interrupted` reprend ce texte.
                        reason = ("retour apres arret interrompu: marche manuelle "
                                  "NON remise (aucun destinataire ou envoi en "
                                  "echec); alerte staging_interrupted, sources kept")
                    _record(db, options["key"],
                            dict(request, blocked_reason=reason,
                                 return_recovery=True), lease=lease)
                    return {"state": "blocked", "reason": reason}
            # The stop is proved: the trees kept by the interrupted attempt
            # can be removed now (#4898 N3). Only after this proof, never
            # before, since the old process may still be writing in them.
            for run in (request.get("run"), request.get("previous_run")):
                _drop_retained(repo, run)
        if not Path(options["bascule_env"]).is_file():
            return blocked("candidate deployment access missing")
        # #4885: a sequence launched by another path (by hand, synchronous
        # release, another host) holds no execution lease. Its shared
        # progress does: wait for it, without host operation. staging.sh
        # repeats the check atomically when it starts (exit BUSY).
        # A late run still blocks: its deadline proves no stop.
        previous = request.get("previous_run") or request.get("run")
        rows = storage.of(db).events.latest_type(
            staging_watch.EVENT, 60, staging_watch.LIMIT)
        from ameesh import release_cutoff
        attested = storage.of(db).events.latest_type(
            release_cutoff.STAGING_EVENT, 60, staging_watch.LIMIT)
        others = staging_watch.in_flight(
            rows, exempt={previous} if previous else (), attested=attested)
        reason = ("staging history truncated; exclusivity unobservable"
                  if len(rows) >= staging_watch.LIMIT else
                  "another staging sequence running: " + ", ".join(others)
                  if others else None)
        if reason:
            if request.get("blocked_reason") == reason:
                return {"state": "blocked", "reason": reason}
            return blocked(reason)
        sha = request["sha"]
        subprocess.run(["git", "-C", repo, "fetch", "--no-tags", "origin"],
                       check=True, timeout=60, stdout=subprocess.DEVNULL)
        # Resolve the requested commit in the candidate's dedicated clone.
        # A missing commit or one outside the declared target is a refusal.
        subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", sha,
                        options.get("target", "origin/main")], check=True,
                       timeout=30, stdout=subprocess.DEVNULL)
        # #5500: the requested commit's CI, read at the forge before any
        # root operation. A refusal is read again at most every
        # CI_RECHECK_S (anonymous quota); the request stays queued.
        checked = request.get("ci_checked")
        if (str(request.get("blocked_reason") or "").startswith(CI_REFUSAL)
                and isinstance(checked, (int, float))
                and 0 <= time.time() - checked < CI_RECHECK_S):
            return {"state": "blocked", "reason": request["blocked_reason"]}
        refusal, ci_evidence = forge_ci(repo, options["github"], sha)
        if refusal:
            if not execution.lost.is_set():
                _record(db, options["key"], dict(
                    request, blocked_reason=refusal, ci_checked=time.time(),
                    notify=options["role"]), lease=lease)
            return {"state": "blocked", "reason": refusal}
        from ameesh import release_cutoff, staging_pending
        project = release_cutoff.ProjectRelease(name=options["project"], repo=repo)
        if staging_pending.regressions(project, sha, db=db):
            return blocked("candidate would roll back active content")
        # #6776: the preparation above may outlast the deadline.
        if start_expired(request):
            return _expire(db, options["key"], request, lease=lease)
        queued = request
        attempt = dict(request, state="running", host=host, run=uuid.uuid4().hex,
                       started=time.time(), notify=options["role"],
                       deadline=time.time() + timeout, ci=ci_evidence,
                       # #6761: the configuration this attempt's sequence
                       # resolves (path and source name only, never a secret).
                       sequence_config=sequence_settings,
                       # #6520: the live lease this attempt runs under, so a
                       # reader can tell its staging from an orphan lease
                       # without borrowing a terminal request's commit.
                       execution=lease.owner)
        attempt.pop("blocked_reason", None)
        attempt.pop("ci_checked", None)
        attempt.pop("previous_host", None)
        attempt.pop("previous_run", None)
        attempt.pop("unit_pid", None)
        attempt.pop("return_pid", None)
        attempt.pop("return_recovery", None)
        attempt_id = _record(db, options["key"], attempt, lease=lease)
        request = attempt
        env["STAGING_RUN_ID"] = attempt["run"]
        # An immutable worktree of the requested commit is prepared by the
        # existing release primitive, and removed only after the child ends.
        # Its name carries the run, so a tree kept after a lost lease is
        # found by the recovery that proves the old stop.
        folder, tree = release_cutoff._worktree(
            repo, sha, prefix=_worktree_prefix(attempt["run"]))
        drop = True
        busy_reason_path = os.path.join(folder, "staging-busy-reason")
        env["STAGING_BUSY_REASON"] = busy_reason_path
        # #5450: the same lateness verdict as the independent alerts pass; the
        # attempt's own started/deadline pair is the no-heartbeat fallback.
        monitor = staging_watch.Monitor(db, attempt["run"], fallback=attempt)
        try:
            # #5500: the tree comes from the guarded clone; check it again
            # before running its script. No host operation happened yet:
            # the request is queued again, as for a refused start.
            problem = tree_problem(tree)
            if problem:
                request = queued
                return blocked("unsafe activation: worktree: " + problem)
            argv = ["bash", str(Path(tree) / options.get(
                "script", "deploy/mise-a-jour/staging.sh")),
                    *options.get("arguments", [])]
            if attempt.get("included"):
                argv += ["--lots", " ".join(str(lot) for lot in attempt["included"])]
            argv.append(sha)
            code, lost = role_run._run_under_lease(
                argv, env, lease, execution, watch=False,
                monitor=monitor.check, interval=staging_watch.WATCH_INTERVAL_S,
                stop_grace=staging_watch.STOP_GRACE_S)
            reason = getattr(execution, "stop_reason", None)
            if isinstance(reason, str) and reason:
                # A monitored stop is recorded as failed. The launcher does
                # not attempt the current host's rollback inside the grace
                # (its rolling restart cannot fit); the TERM trap traces the
                # open step and mails the manual rollback. Never claim a
                # rollback without a `retour ok` trace.
                # #5450: `halt` stops the local group, never the workstation's
                # transient units (`poste-maj-staging-<pid>-*`), which run
                # from this worktree. A terminal state releases the shared
                # start and the finally block deletes the tree: both must wait
                # for a proved quiescence, as in the synchronous path. If the
                # stop is not proved, keep the sources and the request running
                # with the guard that keeps every later start behind the
                # quiescence probe.
                drop = False
                pid = getattr(execution, "pgid", None)
                note = ""
                if isinstance(pid, int) and pid > 0:
                    note, drop = release_cutoff._settle_poste_units(
                        pid, lambda seconds: time.sleep(seconds))
                if not drop:
                    guard = ("staging stop not proved: "
                             + (note.strip("; ") or "workstation units unreadable")
                             + "; sources kept, next attempt requires quiescence")
                    _record(db, options["key"],
                            dict(attempt, blocked_reason=guard,
                                 unit_pid=pid), lease=lease)
                    return {"state": "blocked", "reason": guard,
                            "run": attempt["run"]}
                # #5450: with the units quiescent, the return of the current
                # host is a new bounded step run here, outside the killed
                # group. The guard and the worktree stay until it ends; a
                # failed or timed-out return is the manual fallback's job.
                drop = False
                retour = release_cutoff._return_after_stop(
                    tree, sha, env=env,
                    budget=release_cutoff._return_budget(
                        float(attempt.get("started") or time.time()),
                        timeout_s=float(options.get(
                            "return_timeout_s",
                            release_cutoff.STAGING_RETURN_TIMEOUT_S)),
                        service_timeout_s=float(options.get(
                            "service_timeout_s",
                            release_cutoff.STAGING_SERVICE_TIMEOUT_S))))
                drop = retour["drop"]
                if not drop:
                    guard = ("retour apres arret non conclu: "
                             + (retour["note"] or "workstation units unreadable")
                             + "; sources kept, next attempt requires quiescence")
                    _record(db, options["key"],
                            dict(attempt, blocked_reason=guard,
                                 return_pid=retour.get("pid")), lease=lease)
                    return {"state": "blocked", "reason": guard,
                            "run": attempt["run"]}
                remise = True
                if not retour["ok"] and not retour["mailed"]:
                    remise = release_cutoff._manual_return_mail(
                        db, tree, attempt.get("notify"),
                        retour["note"])
                monitor.stop(reason)
                result = dict(attempt, state="failed", exit=code, reason=reason)
                if not remise:
                    # #7792 B : l'échec porte la non-remise, pas la trace
                    # locale seule ; l'alerte `staging_interrupted` la relaie.
                    result["manual_return_unmailed"] = True
                    result["reason"] = ("%s ; marche manuelle NON remise "
                                        "(aucun destinataire ou envoi en echec)"
                                        % (reason or "echec"))
                if note:
                    result["unit_note"] = note
                if retour["note"]:
                    result["return_note"] = retour["note"]
                _record(db, options["key"], result, lease=lease)
                return result
            if lost:
                # A workstation's transient unit may outlive the bash group.
                # Keep its sources until quiescence is proved on recovery.
                drop = False
                request = attempt
                return blocked("execution lease lost")
            proofs = storage.of(db).events.recent_type(
                staging_watch.EVENT, 60, 1, object="staging-run:" + attempt["run"])
            terminal = proofs[0]["data"]["state"] if proofs else None
            # #6761: the sequence's own last named error, bounded and
            # redacted, so the failed request and its alert name the cause
            # instead of a generic "reprise refusée".
            named = public_reason(
                (proofs[0]["data"] or {}).get("reason")) if proofs else ""
            if code == staging_watch.BUSY and terminal is None:
                # Refused before any host operation (shared start or local
                # flock): the request is queued again, not failed.
                request = queued
                try:
                    reason = Path(busy_reason_path).read_text(encoding="utf-8")
                except OSError:
                    reason = "another staging sequence running"
                return blocked(reason or "another staging sequence running")
            if code == 0 and terminal not in ("completed", "partial"):
                # The last snapshot publication can fail after a successful
                # sequence. The shared attestation written by actif.py is
                # then the terminal proof; without it the alerts pass would
                # raise a false staging_interrupted (#4898 N2).
                attested = storage.of(db).events.recent_type(
                    release_cutoff.STAGING_EVENT, 60, 20,
                    object="staging:" + sha)
                tardives = [
                    row for row in attested
                    if int(row.get("id") or 0) > int(attempt_id or 0)
                    and (row.get("data") or {}).get("sha") == sha]
                if tardives:
                    # #10564 : une preuve partielle ne devient jamais un
                    # `completed` ; au mieux l'etat `partial`.
                    terminal = (
                        "completed"
                        if any(not staging_watch._attestation_partielle(
                            row.get("data") or {}) for row in tardives)
                        else "partial")
            result = dict(attempt, state=terminal if code == 0 and terminal in ("completed", "partial") else "failed",
                          exit=code)
            # #6761: a stale reason from an earlier attempt must not speak for
            # this one; only the sequence's own last error names the failure.
            result.pop("reason", None)
            if code != 0 and named:
                result["reason"] = named
            # #7053: a completed pass is quiescent: the canon copy moves to
            # its checked remote head now, and the record names the commit
            # it reads afterwards (the alert compares that one).
            if result["state"] == "completed":
                result["canon_refresh"] = refresh_canon(cfg)
                result["canon_ref"] = canon_commit(cfg)
                # #7164 review B2: the venv refresh below takes minutes; the
                # terminal record says it is under way, so the alerts pass
                # does not read the old version as a missed update meanwhile.
                if options.get("venv_update"):
                    result["venv_refresh"] = {"state": VENV_REFRESH_RUNNING,
                                              "started": time.time()}
            _record(db, options["key"], result, lease=lease)
            # #7164: the executor's venv follows the deployed commit, from
            # the same tree, after the terminal record (the build may take
            # minutes; the request's outcome must not wait for it). A second
            # record carries the outcome and the version now live.
            # #11284: the pinned quiescence probe's clone and pin follow the
            # deployed commit the same way, in the same pass.
            if result["state"] == "completed" and not execution.lost.is_set():
                result = dict(result,
                              probe_refresh=refresh_probe(options, repo, sha),
                              venv_refresh=refresh_venv(
                                  options, repo, tree, sha),
                              executor_venv=executor_venv(options))
                try:
                    if not execution.lost.is_set():
                        _record(db, options["key"], result, lease=lease)
                except RuntimeError:
                    # The terminal record stands; only this evidence is lost,
                    # and the next pass reads the version again.
                    pass
            return result
        finally:
            if drop:
                release_cutoff._drop_worktree(repo, folder, tree)
    except Exception as exc:
        # Preserve an interrupted attempt for recovery, and make pre-launch
        # errors visible now rather than waiting for its deadline.
        if 'request' in locals() and request and not execution.lost.is_set():
            _record(db, options["key"], dict(request,
                    blocked_reason="executor error: " + type(exc).__name__,
                    notify=options["role"]), lease=lease)
        raise
    finally:
        renewal_stop.set()
        if renewal is not None:
            renewal.join()
        if heartbeat is not None:
            heartbeat.join()
        execution.close()
        lease.release()


def _actor() -> str:
    """Who cancels: the agent named by the environment, else the local account."""
    import getpass
    name = os.environ.get("AGENT_MAIL_NAME")
    return "agent:%s" % name if name else "cli:%s" % getpass.getuser()


def main(argv=None):
    from .platform.child_environment import install
    install()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tick")
    submit_p = commands.add_parser("submit")
    submit_p.add_argument("sha")
    cancel_p = commands.add_parser("cancel")
    cancel_p.add_argument("request")
    cancel_p.add_argument("--reason", required=True)
    resume_p = commands.add_parser("resume")
    resume_p.add_argument("request")
    resume_p.add_argument("--reason", required=True)
    repin_p = commands.add_parser("repin-probe")
    repin_p.add_argument("sha")
    args = parser.parse_args(argv)
    # #5500: whatever this process creates (the attempt's worktree) must
    # pass the guard: never group or other writable.
    os.umask(0o022)
    if args.command == "tick":
        from .platform.child_environment import harden
        if not harden():
            return 1
    if args.command in ("tick", "repin-probe"):
        # #5500: refuse before reading a configuration another account
        # could have written; the pilot sees the request time out.
        problem = startup_problem(args.config)
        if problem:
            print("ameesh: staging executor refused: unsafe activation: " + problem,
                  file=sys.stderr)
            return 1
    from ameesh import config, db as db_mod
    options = settings(args.config)
    if args.command == "repin-probe":
        # #11284: operator gesture to repin the probe now, without a pass.
        result = refresh_probe(
            options, options["repo"], args.sha,
            verify=forge_verifier(options, options["repo"]))
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result.get("state") in (
            "refused", "failed", "blocked", "unconfigured", "outside-repo") else 0
    cfg = config.load()
    conn = db_mod.connect(cfg)
    try:
        if args.command == "submit":
            result = submit(conn, cfg, options, args.sha)
        elif args.command == "cancel":
            result = cancel(conn, cfg, options, args.request,
                            reason=args.reason, actor=_actor())
        elif args.command == "resume":
            result = resume(conn, cfg, options, args.request,
                            reason=args.reason, actor=_actor())
        else:
            result = tick(conn, cfg, options)
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result.get("state") in ("failed", "blocked") else 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
