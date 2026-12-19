# SPDX-License-Identifier: AGPL-3.0-only
"""Exact-workflow CI evidence for an immutable integration train (#1467).

The required workflows/jobs are explicit project contracts, verified at
qualification. No aggregate green status, skipped job, or another branch's
run can stand in for complete CI. This adapter does not poll or rerun.
"""
from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote

from . import land, resolutions
from .train import (DispatchNotSent, PublicationRefused, SuiteRefused, TrainError,
                    digest, identity)


#: #10823 : le délai d'un job GitHub sans `timeout-minutes`.
GITHUB_JOB_TIMEOUT_MINUTES = 360
#: #10823 (B ameesh-cx2) : bornes garanties par GitHub, pas supposées. Un
#: job reste au plus 24 h en file avant d'échouer ; un run entier (file et
#: attentes comprises) est annulé après 35 jours.
JOB_QUEUE_MINUTES = 24 * 60
WORKFLOW_RUN_MAX_MINUTES = 35 * 24 * 60
#: #10823 : la taille maximale d'une matrice GitHub (matrice dynamique).
GITHUB_MATRIX_MAX = 256


_MAX_PARALLEL_CHOICE = re.compile(r"\$\{\{[^{}|]*&&\s*([1-9][0-9]*)\s*\|\|\s*([1-9][0-9]*)\s*\}\}")


def _matrix_waves(job, name, path):
    """#10823 : combien de vagues successives une matrice peut faire.

    La taille est statique (produit des listes, plus `include`) ou, si elle
    est dynamique, le plafond GitHub. La capacité des runners n'est pas
    lisible (B ameesh-cx2) : sans `max-parallel`, les entrées peuvent passer
    une à une. Avec, `cond && N || M` vaut le plus petit ; toute autre
    expression compte pour 1."""
    strategy = job.get("strategy")
    if strategy is None:
        return 1
    if not isinstance(strategy, dict):
        raise TrainError("unreadable strategy of job %s in %s" % (name, path))
    limit = strategy.get("max-parallel", 1)
    if isinstance(limit, str):
        # `cond && N || M` (N non nul) vaut N ou M : le plus petit borne.
        both = _MAX_PARALLEL_CHOICE.fullmatch(limit)
        limit = min(int(both.group(1)), int(both.group(2))) if both else 1
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        limit = 1
    matrix, size = strategy.get("matrix"), None
    if isinstance(matrix, dict):
        size = 1
        for key, values in matrix.items():
            if key in ("include", "exclude"):
                continue
            if not isinstance(values, list):
                size = None
                break
            size *= len(values)
        if size is not None and "include" in matrix:
            size = (size + len(matrix["include"])
                    if isinstance(matrix["include"], list) else None)
        if size is not None and "exclude" in matrix \
                and not isinstance(matrix["exclude"], list):
            size = None
    size = GITHUB_MATRIX_MAX if size is None else max(1, min(size, GITHUB_MATRIX_MAX))
    return -(-size // limit)


def _slurp_unsupported(proc) -> bool:
    """#2295 : le gh 2.45 de l'hôte ne connaît pas `--slurp`."""
    return "unknown flag: --slurp" in ((proc.stderr or "") + (proc.stdout or ""))


def _json_pages(proc) -> list:
    """#2295 : pages concaténées de `gh api --paginate` sans `--slurp`.

    Chaque page doit être un objet JSON, comme les pages slurpées que rend
    `_api` (l'appelant lit `page.get(...)`).
    """
    text, pages, at = proc.stdout or "", [], 0
    decoder = json.JSONDecoder()
    while True:
        while at < len(text) and text[at].isspace():
            at += 1
        if at >= len(text):
            return pages
        try:
            page, at = decoder.raw_decode(text, at)
        except ValueError as exc:
            raise TrainError("cannot read exact train CI evidence: %s" % exc) from exc
        if not isinstance(page, dict):
            raise TrainError("cannot read exact train CI evidence: unexpected page")
        pages.append(page)


def _same_branch(run, workflow, plan):
    """The run belongs to the pushed packet.

    #2446: a reusable workflow has no separate ``workflow_call`` run in the
    API; its jobs live in the caller's run (a ``push`` here), whose branch is
    the packet branch. The exact ``head_sha``, the audited ``path`` and the
    event already bind the run; a direct ``workflow_call`` contract (not used
    by ameesh) keeps the exact branch check unless GitHub labels it as the
    caller's branch.
    """
    if run.get("head_branch") == plan["branch"]:
        return True
    return workflow.event == "workflow_call" and isinstance(run.get("head_branch"), str)


@dataclass(frozen=True)
class Workflow:
    path: str
    jobs: tuple[str, ...]
    event: str = "push"
    #: #2446: the reusable workflow called by this caller run. Its execution
    #: evidence is the caller run's push (jobs prefixed by the caller job),
    #: never a separate `tests.yml?event=workflow_call` run, which does not
    #: exist in the GitHub API. Empty for a direct workflow run.
    called: str = ""
    # Reviewed Git blobs that make the job list a *complete* suite: the
    # workflow itself, its called workflows and its selection/planning code.
    # A workflow-changing lot needs a newly audited contract, never a green
    # job with the same display name and different execution conditions.
    sources: tuple[tuple[str, str], ...] = ()
    #: #3098: the repository file that declares these pins and jobs. The
    #: installed module is a release snapshot; the target's base commit is
    #: reviewed and landed code, so its own declared pins and jobs are the
    #: reference for a packet head (see `versioned_contract`). Empty for a
    #: contract that pins nothing.
    pins_at: str = ""

    def __post_init__(self):
        if self.event not in ("push", "workflow_dispatch", "workflow_call"):
            raise ValueError("train CI event: push | workflow_dispatch | workflow_call")
        if not self.path.startswith(".github/workflows/") or not self.path.endswith((".yml", ".yaml")):
            raise ValueError("explicit workflow path expected")
        if self.called and (not self.called.startswith(".github/workflows/")
                            or not self.called.endswith((".yml", ".yaml"))):
            raise ValueError("explicit called workflow path expected")
        if not self.jobs or len(set(self.jobs)) != len(self.jobs):
            raise ValueError("distinct required executable jobs expected")
        paths = [path for path, _ in self.sources]
        if self.path not in paths or len(set(paths)) != len(paths):
            raise ValueError("audited source blobs including the workflow expected")
        if self.called and self.called not in paths:
            raise ValueError("called workflow must be part of the audited sources")
        for path, blob in self.sources:
            if not re.fullmatch(r"[\w./-]+", path) or any(
                    part in ("", ".", "..") for part in path.split("/")):
                raise ValueError("repository-relative audited source path expected")
            if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", blob):
                raise ValueError("full audited source blob expected")
        if self.pins_at and (not re.fullmatch(r"[\w./-]+", self.pins_at) or any(
                part in ("", ".", "..") for part in self.pins_at.split("/"))):
            raise ValueError("repository-relative contract pin path expected")


#: #2503: the identified plumbing jobs every lot suite carries. A reusable
#: caller exposes its jobs as ``<caller> / <job>``; only these exact names —
#: read from the audited `lot-plan.yml` / `lot-status.yml` — are excluded
#: from the execution proof. A test job that merely starts with ``lot-`` (or
#: with a plumbing caller's name) is required.
DUE_PLUMBING = (
    "lot-plan",
    "lot-plan / Due parts of the change set",
    "lot-plan / Announce the due parts still missing a status",
    "lot-plan-retry",
    "lot-plan-retry / Due parts of the change set",
    "lot-plan-retry / Announce the due parts still missing a status",
    "lot-pending",
    "lot-status",
)

#: #2503: jobs a suite may legitimately leave skipped on a packet dispatch,
#: scoped to the suite that declares them. A name carries no exception on its
#: own: `changed-paths` classifies a develop push (backend-suite),
#: `github-bridge` needs a develop dispatch recipe (compute), and the hosted
#: desktop matrix only exists when `CI_HOSTED_DESKTOP` is `on`
#: (desktop-suite). The matrix legs are named explicitly so a new leg is
#: required rather than silently tolerated; a whole skipped matrix is exposed
#: by the API with the unexpanded name (`Desktop suite (${{ matrix.os }})`).
DUE_SUITE_TOLERATED = {
    ".github/workflows/backend-suite.yml": ("changed-paths",),
    ".github/workflows/compute.yml": ("github-bridge",),
    ".github/workflows/desktop-suite.yml": ("Desktop suite (${{ matrix.os }})",
                                           "Desktop suite (windows-latest)",
                                           "Desktop suite (macos-latest)"),
}

#: #7936: the reusable `qualified-tree` workflow (#5456) that every Nexlink
#: lot suite calls only runs on a push to `develop`: a packet dispatch sees
#: the caller job skipped by design. The exact caller name is tolerated on a
#: dispatch only — a push, where the job must run to prove the tree, keeps it
#: required, and no other name starting with it is exempt. A failure is never
#: tolerated: the job stays in the outcome check below, so a red one names its
#: suite, and a cancelled run is refused before this point.
DUE_DISPATCH_TOLERATED = ("qualified-tree",)


def _plumbing_job(name, context):
    """An identified plumbing job of the suite publishing `context`."""
    return name in DUE_PLUMBING or name in (
        "lot-pending / Lot status (%s)" % context,
        "lot-status / Lot status (%s)" % context)


def _dispatch_tolerated_job(name, event):
    """#7936: a job the suite skips by design on a packet dispatch."""
    return event == "workflow_dispatch" and name in DUE_DISPATCH_TOLERATED


def _tolerated_job(name, path, context, event):
    """An identified plumbing job, or a skip-by-design job of *this* suite."""
    return (_dispatch_tolerated_job(name, event)
            or _plumbing_job(name, context)
            or name in DUE_SUITE_TOLERATED.get(path, ()))


@dataclass(frozen=True)
class DueWorkflow:
    """A suite selected by the repository's own due-parts selector (#2503).

    The 23 Nexlink suites are not frozen by the contract: the selector names
    the `lot/<suite>` parts the integrated change set makes due, and the run's
    own jobs (minus the identified plumbing jobs and the skip-by-design jobs
    of this suite) are the proof.
    """

    path: str
    context: str
    event: str = "workflow_dispatch"

    def __post_init__(self):
        if not self.path.startswith(".github/workflows/") \
                or not self.path.endswith((".yml", ".yaml")):
            raise ValueError("explicit workflow path expected")
        if not re.fullmatch(r"lot/[A-Za-z0-9_-]+", self.context):
            raise ValueError("lot/<suite> context expected")
        if self.event != "workflow_dispatch":
            raise ValueError("a due part is a dispatched suite")


def audited_sources(workflows):
    if not workflows:
        raise TrainError("complete audited CI contract required")
    sources = {}
    for workflow in workflows:
        for path, blob in workflow.sources:
            if path in sources and sources[path] != blob:
                raise TrainError("conflicting audited CI source contracts")
            sources[path] = blob
    return sources


class _SuiteStillRunning(Exception):
    """#7967: un run terminé refuse sa suite, mais un autre run dû court encore.

    Interne au lecteur : le drain attend la fin de tous les runs dus (autres
    workflows et runs plus anciens d'un même workflow, #7971) avant de
    conclure, pour ne pas lancer la CI du paquet suivant par-dessus celle-ci.
    """


class _NotStatic(Exception):
    """A contract expression outside the statically readable subset (#3108)."""


#: #3108: bound on the jobs a static contract expression may produce.
_MAX_STATIC_JOBS = 4096


def _contract_call(text, path):
    """The ``Workflow(...)`` call a contract module declares for one path.

    Read as a syntax tree, never executed: the base commit is landed code, but
    the train does not run the target's contract to learn what it should check.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise TrainError("the base contract cannot be read: %s" % exc) from exc
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "Workflow":
            continue
        keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        if "path" not in keywords or "sources" not in keywords:
            continue
        try:
            declared_path = ast.literal_eval(keywords["path"])
        except (ValueError, SyntaxError):
            continue
        if declared_path == path:
            return keywords
    return None


def _declared_pins(keywords, path):
    """The ``sources`` literal one contract call declares.

    Only a full literal is accepted; anything else refuses by name below.
    """
    try:
        sources = ast.literal_eval(keywords["sources"])
    except (ValueError, SyntaxError):
        raise TrainError("the base contract pins malformed sources: %s" % path) from None
    if not isinstance(sources, (tuple, list)) or not sources or not all(
            isinstance(item, (tuple, list)) and len(item) == 2
            and all(isinstance(part, str) for part in item) for item in sources):
        raise TrainError("the base contract pins malformed sources: %s" % path)
    pins = {}
    for pin_path, pin_blob in sources:
        if not re.fullmatch(r"[\w./-]+", pin_path) or any(
                part in ("", ".", "..") for part in pin_path.split("/")):
            raise TrainError("the base contract pins a malformed source path: %s"
                             % pin_path)
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", pin_blob):
            raise TrainError("the base contract pins a malformed blob: %s" % pin_path)
        if pin_path in pins and pins[pin_path] != pin_blob:
            raise TrainError("the base contract pins %s twice differently" % pin_path)
        pins[pin_path] = pin_blob
    return pins


def _static_items(value):
    """The iterable values a static contract expression may unpack."""
    if isinstance(value, (tuple, list, range)):
        return value
    raise _NotStatic()


def _static_comprehension(node, names):
    """One ``range``-bound comprehension of the static jobs expression."""
    if len(node.generators) != 1:
        raise _NotStatic()
    generator = node.generators[0]
    if generator.is_async or generator.ifs or not isinstance(generator.target, ast.Name):
        raise _NotStatic()
    scope = dict(names or {})
    produced = 0
    for value in _static_items(_static_value(generator.iter, names)):
        produced += 1
        if produced > _MAX_STATIC_JOBS:
            raise _NotStatic()
        scope[generator.target.id] = value
        yield _static_value(node.elt, scope)


def _static_value(node, names=None):
    """Read one allowlisted expression of a contract's ``Workflow(...)`` call.

    #3108: a contract declares its job matrix with comprehensions
    (``*("psycopg %d/8" % n for n in range(1, 9))``). The train must know the
    expanded names without executing the base commit's module, so only
    constants, tuples/lists, star unpacking, single ``range`` comprehensions
    and ``%`` formatting are read; anything else raises ``_NotStatic`` and is
    refused at the call site.
    """
    if isinstance(node, ast.Constant) and (isinstance(node.value, str)
                                           or type(node.value) is int):
        return node.value
    if isinstance(node, ast.Name) and names is not None and node.id in names:
        return names[node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        values = []
        for element in node.elts:
            if isinstance(element, ast.Starred):
                values.extend(_static_items(_static_value(element.value, names)))
            else:
                values.append(_static_value(element, names))
            if len(values) > _MAX_STATIC_JOBS:
                raise _NotStatic()
        return tuple(values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _static_value(node.left, names) % _static_value(node.right, names)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
            and node.func.id == "range" and not node.keywords:
        arguments = [_static_value(argument, names) for argument in node.args]
        if not arguments or len(arguments) > 3 \
                or not all(type(argument) is int for argument in arguments) \
                or len(range(*arguments)) > _MAX_STATIC_JOBS:
            raise _NotStatic()
        return range(*arguments)
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
        return tuple(_static_comprehension(node, names))
    raise _NotStatic()


def _declared_jobs(keywords, path):
    """The expanded ``jobs`` literal one contract call declares (#3108).

    The installed module supplied the whole job list before: a base that
    re-pinned a workflow and added a job was only read at the next deployment,
    so the new job stayed unrequired for a release window. The base commit is
    reviewed, landed code; its declared jobs are read statically (never
    executed) and added to the installed set at read time. A job the base
    removed stays required by the installed set: that floor does not shrink
    before a deployment.
    """
    node = keywords.get("jobs")
    if node is None:
        raise TrainError("the base contract does not declare the audited jobs: %s" % path)
    try:
        jobs = _static_value(node)
    except (_NotStatic, ArithmeticError, LookupError, TypeError, ValueError):
        raise TrainError("the base contract declares jobs that cannot be read "
                         "statically: %s" % path) from None
    if not isinstance(jobs, tuple) or not jobs or not all(
            isinstance(job, str) and job for job in jobs) or len(set(jobs)) != len(jobs):
        raise TrainError("the base contract declares malformed jobs: %s" % path)
    return jobs


def versioned_contract(repo, base, workflows):
    """#3098/#3108: the base contract's pins and jobs, else installed.

    The installed module is the executed contract: its paths are the ones this
    engine knows and its jobs are a floor. Its blobs are a snapshot of the
    release, though, and a packet that changes a shared CI source re-pins the
    target's own contract file when it lands (the CI-unblock lane, canon
    §11 bis). Until the next deploy the installed blobs are stale, so every
    cut would fail until the release lands; the base commit is reviewed,
    landed code and is the reference for the packet head. A packet that moves
    a source under the base pins is still refused.

    #3098 relecture cx2 : la base peut épingler une source que la version
    installée ne connaît pas encore (le paquet qui l'a ajoutée a atterri par
    « déblocage CI »). Toutes les sources déclarées par la base sont donc
    vérifiées et rendues immuables pour la tête ; s'arrêter aux seules sources
    installées laisserait la tête déplacer une épingle de la base sans refus.

    #3108 : les jobs déclarés par la base s'ajoutent à ceux du module installé.
    Un job ajouté par un workflow ré-épinglé est ainsi exigé dès la coupure
    suivante, sans attendre le déploiement ; un job retiré reste exigé par
    l'ensemble installé (plancher), donc une baisse du contrat n'est pas
    exploitable avant la release.
    """
    installed = audited_sources(workflows)
    installed_jobs = {workflow.path: workflow.jobs for workflow in workflows}
    if not any(getattr(workflow, "pins_at", "") for workflow in workflows):
        return installed, installed_jobs
    if not base:
        raise TrainError("the base commit is required to read the versioned CI contract")
    versioned = {}
    jobs = {path: tuple(names) for path, names in installed_jobs.items()}
    for workflow in workflows:
        if not getattr(workflow, "pins_at", ""):
            continue
        proc = resolutions._run(repo, "show", "%s:%s" % (base, workflow.pins_at))
        if proc.returncode:
            # Bootstrap: a base that predates the versioned contract keeps the
            # installed pins and jobs, exactly as before #3098. A base commit
            # absent from the clone is not a bootstrap: fail closed rather than
            # fall back to the release snapshot.
            probe = resolutions._run(repo, "cat-file", "-e", "%s^{commit}" % base)
            if probe.returncode:
                raise TrainError("the base commit cannot be read for the versioned CI contract")
            continue
        keywords = _contract_call(resolutions._text(proc), workflow.path)
        if keywords is None:
            raise TrainError("the base contract does not declare the audited workflow: %s"
                             % workflow.path)
        declared = _declared_pins(keywords, workflow.path)
        declared_jobs = _declared_jobs(keywords, workflow.path)
        own = [path for path, _blob in workflow.sources]
        missing = sorted(set(own) - set(declared))
        if missing:
            raise TrainError("the base contract no longer pins the audited sources: %s"
                             % ", ".join(missing))
        for path in sorted(declared):
            proc = resolutions._run(repo, "ls-tree", base, "--", path)
            fields = resolutions._text(proc).strip().split()
            if proc.returncode or len(fields) != 4 or fields[0] not in ("100644", "100755") \
                    or fields[1] != "blob" or fields[2] != declared[path] or fields[3] != path:
                raise TrainError("the base contract pins %s differently from its tree" % path)
            if path in versioned and versioned[path] != declared[path]:
                raise TrainError("conflicting versioned audited CI sources: %s" % path)
            versioned[path] = declared[path]
        merged = list(jobs.get(workflow.path, ()))
        for name in declared_jobs:
            if name not in merged:
                merged.append(name)
        jobs[workflow.path] = tuple(merged)
    installed.update(versioned)
    return installed, jobs


def versioned_sources(repo, base, workflows):
    """#3098: the pins declared at the target's base commit, else installed."""
    return versioned_contract(repo, base, workflows)[0]


def contract_digest(workflows):
    """The stable identity of a CI contract for the packet reservation.

    A static tuple is digested over all of its workflows. A dynamic contract
    (#2503) supplies `digest()`: the required set varies per packet, but the
    reservation binds the shared audited contract, never the due subset of one
    plan.
    """
    digest_method = getattr(workflows, "digest", None)
    if callable(digest_method):
        return digest_method()
    # #3098: `pins_at` is where the blobs are versioned, not part of the
    # audited execution contract: the digest (and a reservation made with it)
    # must not change when only the pin location is declared.
    return digest([{key: value for key, value in asdict(workflow).items()
                    if key != "pins_at"} for workflow in workflows])


def parts_cache(cfg):
    """#2503: the on-disk due-parts proof cache of this host, if it has state."""
    from . import ci_parts
    return ci_parts.cache_dir(cfg)


def _job_match(required, actual):
    """Priority of an API job name against a required suite job, or None.

    GitHub exposes a reusable workflow's jobs in the caller run. Depending on
    the caller and the API representation, the name is exact, prefixed by the
    caller job (`suite complète du paquet / psql 4/16`), or surfaced through
    the part's check-run name (`tests (flux) psql 4/16`). The exact name wins;
    an ambiguous match at the same priority is refused by the caller.
    """
    if not isinstance(actual, str):
        return None
    if actual == required:
        return 0
    if actual.endswith(" / " + required):
        return 1
    if actual.endswith(" " + required):
        return 2
    return None


def required_job(name, jobs):
    """The single job proving a required name, or an empty/ambiguous list."""
    best, found = None, []
    for job in jobs:
        priority = _job_match(name, job.get("name"))
        if priority is None:
            continue
        if best is None or priority < best:
            best, found = priority, [job]
        elif priority == best:
            found.append(job)
    return found


def called_workflow(run, workflow, plan):
    """True when the caller run references the audited called workflow at head."""
    refs = run.get("referenced_workflows")
    if not isinstance(refs, list):
        raise TrainError("caller run does not name its audited reusable workflow")
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        path, sha = ref.get("path"), ref.get("sha")
        if not isinstance(path, str) or not isinstance(sha, str):
            continue
        base, _, pinned = path.rpartition("@")
        if base != workflow.called and not base.endswith("/" + workflow.called):
            continue
        if pinned == plan["head"] and sha == plan["head"]:
            return True
    raise TrainError("caller run does not name the audited reusable workflow at the exact head")


def _verify_sources(path, plan, workflows):
    """The audited sources the publication gate must find at the train head.

    A dynamic contract (#2503) supplies the sources of the parts this plan
    makes due; its undued suites are not executed, so their files are not
    part of this packet's proof. A versioned static contract reads the base
    commit's own pins (#3098), never the installed release snapshot.
    """
    sources_for = getattr(workflows, "sources_for", None)
    if callable(sources_for):
        return sources_for(plan, repo=path)
    if any(getattr(workflow, "pins_at", "") for workflow in workflows):
        return versioned_sources(path, plan.get("base", ""), workflows)
    return audited_sources(workflows)


def verify_local(path, plan, workflows):
    """Check commit objects before a publication can trigger push CI.

    The worktree and remote default branch are not execution evidence for
    this commit. Check the object type too: a symlink is not a workflow file.
    A dynamic contract (#2503) supplies the sources of the parts this plan
    makes due; its undued suites are not executed, so their files are not
    part of this packet's proof.
    """
    sources = _verify_sources(path, plan, workflows)
    for source, blob in sorted(sources.items()):
        proc = resolutions._run(path, "ls-tree", plan["head"], "--", source)
        fields = resolutions._text(proc).strip().split()
        if proc.returncode or len(fields) != 4 or fields[0] not in ("100644", "100755") \
                or fields[1:] != ["blob", blob, source]:
            raise PublicationRefused("full-suite source differs from audited CI contract: %s"
                                     % source)
    due_for = getattr(workflows, "due_for", None)
    if callable(due_for):
        # The suite's own workflow is the reviewed project code, not a frozen
        # blob: the run and its jobs are the proof. It must exist at the head
        # the branch will publish.
        for workflow in due_for(plan, repo=path):
            proc = resolutions._run(path, "ls-tree", plan["head"], "--", workflow.path)
            fields = resolutions._text(proc).strip().split()
            if proc.returncode or len(fields) != 4 or fields[0] not in ("100644", "100755") \
                    or fields[1] != "blob" or fields[3] != workflow.path:
                raise PublicationRefused("due suite workflow missing at the train head: %s"
                                         % workflow.path)


def _source_entry(path, commit, source):
    """The exact tree value of one audited source at ``commit``.

    Returns the blob id for a regular file, ``None`` when the path is absent,
    and a tuple for any other object (symlink, tree, submodule) that can never
    equal an audited blob. A Git read failure raises ``TrainError``; the
    caller of :func:`deferred_source_member` treats it as no attribution,
    never as a named culprit.
    """
    proc = resolutions._run(path, "ls-tree", commit, "--", source)
    fields = resolutions._text(proc).strip().split()
    if proc.returncode:
        raise TrainError("cannot read audited CI source %s at %s" % (source, commit[:12]))
    if not fields:
        return None
    if len(fields) != 4 or fields[3] != source:
        raise TrainError("malformed audited CI source entry: %s" % source)
    if fields[0] not in ("100644", "100755") or fields[1] != "blob":
        return (fields[0], fields[1], fields[2], fields[3])
    return fields[2]


def _merge_base(path, base, tip):
    """The reviewed common ancestor of a member's freeze and the packet base."""
    proc = resolutions._run(path, "merge-base", base, tip)
    value = resolutions._text(proc)
    if proc.returncode or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        raise TrainError("cannot read the merge base of a train member")
    return value


def _source_member(path, base, source, final, rows, transports=()):
    """The member whose own delta introduced ``final`` for ``source``.

    Only exact tree values are compared: the member's merge base against its
    frozen head, and a qualified transport's base against its head. A member
    that changes the source and a later one that restores the audited blob
    never reaches this function (the final tree already complies). Several
    members carrying the same change are all culprits; the first in lot order
    is named, and the next composition names the remaining one if it stays.
    """
    found = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        frozen = row.get("frozen_sha")
        if not isinstance(frozen, str):
            return None
        try:
            fork = _merge_base(path, base, frozen)
            before = _source_entry(path, fork, source)
            after = _source_entry(path, frozen, source)
        except TrainError:
            return None
        if after != before and after == final:
            found.append(row)
    for receipt in transports or ():
        if not isinstance(receipt, dict):
            continue
        head, transport_base = receipt.get("head"), receipt.get("base")
        admission = receipt.get("admission")
        if not isinstance(head, str) or not isinstance(transport_base, str) \
                or not isinstance(admission, (list, tuple)):
            continue
        row = next((candidate for candidate in rows
                    if isinstance(candidate, dict)
                    and digest(identity(candidate)) == digest(list(admission))), None)
        if row is None:
            continue
        try:
            before = _source_entry(path, transport_base, source)
            after = _source_entry(path, head, source)
        except TrainError:
            return None
        if after != before and after == final:
            found.append(row)
    if not found:
        return None
    return min(found, key=lambda row: (int(row["work_item_id"]),
                                       str(row.get("frozen_sha") or "")))


def _deferral_reason(source, row):
    frozen = str(row.get("frozen_sha") or "")[:12]
    return ("source CI auditée %s différente du contrat audité à la tête composée "
            "(lot #%s, gel %s) : un changement de workflow/sélecteur exige la voie "
            "de déblocage CI et un contrat audité à jour (canon §11 bis) ; lot "
            "différé seul, le train continue avec les autres lots"
            % (source, row.get("work_item_id"), frozen))


def _attribution_sources(path, plan, workflows):
    """#8305: the audited pins, read before resolving the head's due suites.

    A dynamic contract's ``sources_for`` resolves the due parts of the head;
    a head that changes the selector itself makes that resolution refuse
    (the selector differs from its audited commit), so using it for
    attribution would name nobody. The optional ``audited_sources`` method
    exposes the same pins without touching the head's suites. Publication
    keeps using ``sources_for`` unchanged.
    """
    pinned = getattr(workflows, "audited_sources", None)
    if callable(pinned):
        return pinned(repo=path, base=plan.get("base", ""))
    return _verify_sources(path, plan, workflows)


def deferred_source_member(path, plan, workflows, rows):
    """#8305: the single lot a packet composition must defer, with its reason.

    The final composed tree is checked first, with the exact publication
    sources: a compliant tree is accepted even when an intermediate member
    changed a source and a later one restored it. On a mismatch, only a
    member whose own delta (or qualified transport) introduced the final
    value is named; an inherited base mismatch, a mechanical main sync and
    any unreadable Git value name no culprit. ``None`` leaves the existing
    publication gate untouched, so the attribution can never lower it.
    """
    try:
        sources = _attribution_sources(path, plan, workflows)
        if not isinstance(sources, dict) or not sources:
            return None
        base, head = plan.get("base"), plan.get("head")
        if not isinstance(base, str) or not isinstance(head, str):
            return None
        sync = plan.get("sync")
        sync_head = sync.get("head") if isinstance(sync, dict) else None
        mismatched = []
        for source, expected in sorted(sources.items()):
            if not isinstance(source, str) or not isinstance(expected, str):
                return None
            value = _source_entry(path, head, source)
            if value == expected:
                continue
            # An inherited mismatch is not a member's doing: the base is
            # already outside the audited contract, so deferring one member
            # would not make this packet publishable.
            if _source_entry(path, base, source) != expected:
                continue
            # The mechanical main sync is not a member either.
            if isinstance(sync_head, str) \
                    and _source_entry(path, sync_head, source) != expected:
                continue
            mismatched.append((source, value))
        for source, value in mismatched:
            row = _source_member(path, base, source, value, rows,
                                 plan.get("transports") or ())
            if row is not None:
                return row, _deferral_reason(source, row)
    except Exception:  # noqa: BLE001 - an unreadable Git value names no culprit
        # The publication gate re-reads the same exact objects before any
        # remote effect; this preflight only attributes a deferral.
        return None
    return None


# ---------------------------------------------------------------------------
# #10599 : contrôle de confidentialité déclaré par projet, avant publication
# ---------------------------------------------------------------------------

#: Project guard conventions accepted when no explicit ``TrustedCheck`` is
#: declared by the contract object.  A project contract should declare its
#: check; the conventions keep older test/contract tuples usable.  These are
#: paths, never client names or fingerprints: the fingerprints and the guard
#: script are read from the trusted base commit, never from the candidate.
_AMEESH_GUARD = (
    "scripts/garde-confidentialite-clients.py",
    "tests/client_fingerprints.txt",
)
_JS_GUARD = (
    "scripts/client-confidentiality-guard.mjs",
    "scripts/client-confidentiality.fingerprints",
)


@dataclass(frozen=True)
class TrustedCheck:
    """#10599 : un contrôle de confiance déclaré par un projet.

    ``files`` sont lus au **commit de base** du train et copiés dans un
    répertoire temporaire : le code candidat (garde, empreintes modifiées ou
    supprimées à la tête) n'est jamais exécuté sur le gestionnaire. ``argv``
    reçoit le contenu candidat comme donnée, dans un worktree détaché de la
    tête. Espaces réservés : ``{trusted}`` (copie temporaire des fichiers de
    base), ``{root}`` (worktree candidat), ``{base}``, ``{head}``,
    ``{range}`` (``base..head``), ``{python}``, ``{node}``.

    Sortie 0 = vert, 1 = rouge (findings lisibles), autre = preuve
    incomplète : aucun lot n'est alors attribué.
    """

    name: str
    files: tuple[str, ...]
    argv: tuple[str, ...]
    timeout: int = 120

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("trusted check name expected")
        if not isinstance(self.files, (tuple, list)) or not self.files:
            raise ValueError("trusted check files expected")
        for path in self.files:
            if (not isinstance(path, str) or not path or path.startswith("/")
                    or any(part in ("", ".", "..") for part in path.split("/"))):
                raise ValueError("trusted check files: repository-relative paths expected")
        if (not isinstance(self.argv, (tuple, list)) or not self.argv
                or not all(isinstance(arg, str) and arg for arg in self.argv)):
            raise ValueError("trusted check argv expected")
        if type(self.timeout) is not int or self.timeout <= 0:
            raise ValueError("trusted check timeout must be positive")


def trusted_checks(workflows) -> tuple:
    """#10599 : les contrôles de confiance déclarés par le contrat du projet.

    Les déclarations invalides sont conservées telles quelles : le contrôle
    les refuse en « preuve incomplète » au lieu de laisser passer un vert
    muet. Un objet sans déclaration (mock de banc) ne vaut pas déclaration.
    """
    def declared_of(holder):
        value = getattr(holder, "trusted_checks", ())
        if callable(value):
            try:
                value = value()
            except TypeError:
                value = ()
        if isinstance(value, (tuple, list)):
            return list(value)
        if isinstance(value, TrustedCheck):
            return [value]
        return []

    found = declared_of(workflows)
    if not found:
        try:
            items = list(workflows or ())
        except TypeError:
            items = []
        for workflow in items:
            found.extend(declared_of(workflow))
    return tuple(found)


def _git_text(repo, *args, what="git read"):
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TrainError("%s failed: %s" % (what, exc)) from exc
    if proc.returncode:
        detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
        raise TrainError("%s failed: %s" % (what, detail[-200:]))
    return proc.stdout


def _git_ok(repo, *args) -> bool:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _check_argv(check, *, trusted, root, base, head):
    values = {
        "trusted": trusted,
        "root": root,
        "base": base,
        "head": head,
        "range": "%s..%s" % (base, head),
        "python": sys.executable or "python3",
        "node": shutil.which("node") or "node",
    }
    try:
        return [part.format(**values) for part in check.argv]
    except (KeyError, IndexError, ValueError) as exc:
        raise TrainError("trusted check %s argv: %s" % (check.name, exc)) from exc


def _conventional_check(repo, base):
    """Convention de secours quand le contrat ne déclare pas de contrôle."""
    try:
        out = _git_text(repo, "ls-tree", "-r", "--name-only", base,
                        what="trusted check tree").decode("utf-8", "replace")
    except TrainError:
        return None
    names = {line.strip() for line in out.splitlines() if line.strip()}
    if all(path in names for path in _AMEESH_GUARD):
        return TrustedCheck(
            name="confidentialite",
            files=_AMEESH_GUARD,
            argv=("{python}", "{trusted}/" + _AMEESH_GUARD[0], "--root", "{root}",
                  "--fingerprints", "{trusted}/" + _AMEESH_GUARD[1],
                  "--commits", "{range}"),
        )
    if all(path in names for path in _JS_GUARD):
        return TrustedCheck(
            name="confidentialite",
            files=_JS_GUARD,
            argv=("{node}", "{trusted}/" + _JS_GUARD[0],
                  "--messages", "{range}"),
        )
    return None


def _copy_trusted(repo, base, check, trusted):
    for rel in check.files:
        spec = "%s:%s" % (base, rel)
        data = _git_text(repo, "show", spec, what="trusted check file %s" % rel)
        target = os.path.join(trusted, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(data)


def _run_check(check, *, repo, trusted, worktree, base, head):
    """Joue le contrôle de confiance ; rend ``(code, sortie)`` lisible."""
    argv = _check_argv(check, trusted=trusted, root=worktree, base=base, head=head)
    env = {"PATH": os.environ.get("PATH") or os.defpath,
           "HOME": os.path.dirname(trusted), "TMPDIR": os.path.dirname(trusted),
           "LC_ALL": "C", "LANG": "C"}
    if os.environ.get("LD_LIBRARY_PATH"):
        env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
    try:
        proc = subprocess.run(argv, cwd=worktree, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=check.timeout)
    except FileNotFoundError:
        return 2, "interpréteur ou commande absente : %s" % argv[0]
    except subprocess.TimeoutExpired:
        return 2, "contrôle %s expiré après %d s" % (check.name, check.timeout)
    except OSError as exc:
        return 2, "contrôle %s impossible : %s" % (check.name, exc)
    output = (proc.stderr or b"").decode("utf-8", "replace")
    output += "\n" + (proc.stdout or b"").decode("utf-8", "replace")
    if proc.returncode not in (0, 1):
        return 2, output.strip()[-400:] or "code %d" % proc.returncode
    return proc.returncode, output


_FINDING_COMMIT = re.compile(
    r"^commit\s+([0-9a-f]{7,64})(?:\s+message)?:(\d+)$")
_FINDING_ANNOTATION = re.compile(
    r"\s+\((?:chemin|fingerprint[^)]*|(?:cs:)?[0-9a-f]{6,64})\)$")


def _path_fingerprint(path):
    """Empreinte affichable d'un chemin, sans jamais recopier le chemin brut."""
    return hashlib.sha256(
        ("ameesh-privacy-path:" + str(path)).encode("utf-8", "surrogateescape")
    ).hexdigest()[:12]


def _masked_path(path, line):
    """Diagnostic public d'un chemin sensible : empreinte et ligne, pas le nom."""
    label = "chemin %s" % _path_fingerprint(path)
    return "%s:%d" % (label, line) if line > 0 else "%s (chemin)" % label


def _mask_sensitive_finding_displays(findings, sensitive_paths):
    """Masque tout affichage d'un chemin signalé comme sensible."""
    for finding in findings:
        if finding["kind"] == "path" and finding["value"] in sensitive_paths:
            finding["display"] = _masked_path(finding["value"], finding["line"])


def _parse_findings(output):
    """Normalise les findings des gardes projet (sans jamais relire un nom).

    Rend une liste de dicts ``kind`` (``path`` | ``commit``), ``value``,
    ``line``, ``display``. Les chemins signalés comme sensibles par la garde
    (finding de chemin, ou ``:path``) sont remplacés par une empreinte dans
    ``display`` avant toute raison ou journal ; ``value`` reste le chemin brut
    pour l'attribution Git. Les lignes d'en-tête et les sorties de texte libre
    ne sont pas des findings.
    """
    raw_findings = []
    for raw in str(output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        path_only = False
        if line.endswith(" (chemin)"):
            line = line[:-len(" (chemin)")]
            path_only = True
        else:
            line = _FINDING_ANNOTATION.sub("", line)
        match = _FINDING_COMMIT.fullmatch(line)
        if match:
            sha, number = match.group(1), int(match.group(2))
            raw_findings.append(dict(kind="commit", value=sha, line=number))
            continue
        if ":" in line and not path_only:
            path, _, number = line.rpartition(":")
            if number.isdigit() and path and not path.endswith(":"):
                raw_findings.append(dict(kind="path", value=path, line=int(number)))
                continue
            if number == "path" and path and not path.endswith(":"):
                raw_findings.append(dict(kind="path", value=path, line=0))
                continue
        if path_only and line:
            raw_findings.append(dict(kind="path", value=line, line=0))
    sensitive = {f["value"] for f in raw_findings
                 if f["kind"] == "path" and f["line"] == 0}
    findings = []
    for finding in raw_findings:
        if finding["kind"] == "commit":
            display = "commit %s:%d" % (finding["value"][:12], finding["line"])
        elif finding["value"] in sensitive:
            display = _masked_path(finding["value"], finding["line"])
        elif finding["line"] > 0:
            display = "%s:%d" % (finding["value"], finding["line"])
        else:
            display = "%s (chemin)" % finding["value"]
        finding["display"] = display
        findings.append(finding)
    return findings


def _member_ranges(repo, plan, rows):
    """Delta propre de chaque membre : ``lot -> {tip, start, commits, paths}``.

    Un transport qualifié porte sa propre base (`receipt["base"]`) et sa tête
    (`receipt["head"]`) : sa plage et son diff sont `base..head` du transport,
    jamais ceux des membres précédents. Un membre ordinaire part de son
    ancêtre commun avec la base du train. Lecture illisible : ``{}``.
    """
    receipts = []
    for receipt in plan.get("transports") or ():
        if isinstance(receipt, dict) and isinstance(receipt.get("head"), str) \
                and isinstance(receipt.get("base"), str) \
                and isinstance(receipt.get("admission"), (list, tuple)):
            receipts.append(receipt)
    ranges = {}
    for row in rows:
        if not isinstance(row, dict):
            return {}
        lot = row.get("work_item_id")
        if type(lot) is not int:
            return {}
        wanted = list(identity(row))
        receipt = next((candidate for candidate in receipts
                        if digest(list(candidate["admission"])) == digest(wanted)),
                       None)
        if receipt is not None:
            tip, start = receipt["head"], receipt["base"]
        else:
            tip = row.get("frozen_sha")
            if not isinstance(tip, str) \
                    or not _git_ok(repo, "cat-file", "-e", tip + "^{commit}"):
                return {}
            try:
                start = _merge_base(repo, plan.get("base", ""), tip)
            except TrainError:
                return {}
        if not _git_ok(repo, "cat-file", "-e", start + "^{commit}"):
            return {}
        try:
            commit_out = _git_text(repo, "rev-list", "%s..%s" % (start, tip),
                                   what="trusted check member commits")
            diff_out = _git_text(repo, "diff", "--name-only", "-z", "--no-renames",
                                 start, tip, what="trusted check member diff")
        except TrainError:
            return {}
        commits = [line.strip() for line in
                   commit_out.decode("ascii", "replace").splitlines() if line.strip()]
        paths = {name.decode("utf-8", "surrogateescape")
                 for name in diff_out.split(b"\0") if name}
        ranges[lot] = dict(tip=tip, start=start, commits=commits, paths=paths)
    return ranges


def _blame_commit(repo, head, path, line):
    if line <= 0:
        return ""
    try:
        out = _git_text(repo, "blame", "--porcelain", "-L", "%d,%d" % (line, line),
                        head, "--", path, what="trusted check blame")
    except TrainError:
        return ""
    first = out.decode("ascii", "replace").split(" ", 1)[0].strip()
    return first if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", first) else ""


def _path_added_commit(repo, base, head, path):
    try:
        out = _git_text(repo, "log", "--diff-filter=A", "--format=%H",
                        "%s..%s" % (base, head), "--", path,
                        what="trusted check path history")
    except TrainError:
        return ""
    lines = [line.strip() for line in out.decode("ascii", "replace").splitlines()
             if line.strip()]
    return lines[0] if lines else ""


def _commit_owners(sha, commits):
    return [lot for lot, values in commits.items()
            if any(commit.startswith(sha) for commit in values)]


def _is_ancestor(repo, sha, base):
    return bool(sha) and _git_ok(repo, "merge-base", "--is-ancestor", sha, base)


def _privacy_verdict(repo, plan, workflows, rows, *, check=None, log=None):
    """#10599 : attribue les findings de confidentialité aux membres du train.

    Une tête verte ne nomme personne. Un rouge est attribué au delta exact du
    membre (fichier changé et ligne blâmée dans sa plage, ou commit de sa
    plage ``start..tip``) ; un finding hérité de la base, un fichier de sync
    ou une preuve incomplète (garde illisible, fichier absent de la base) ne
    nomment personne. Aucun nom de client n'est relu ni journalisé.
    """
    if not isinstance(rows, (list, tuple)) or not rows:
        return {"faults": {}, "why": "", "status": "green"}
    rows = list(rows)
    base, head = plan.get("base"), plan.get("head")
    if not isinstance(base, str) or not isinstance(head, str):
        return {"faults": {}, "why": "", "status": "green"}
    repo_path = os.fspath(repo) if isinstance(repo, (str, os.PathLike)) else repo
    checks = ((check,) if check is not None else trusted_checks(workflows))
    if not checks:
        if isinstance(repo_path, (str, bytes)) and os.path.isdir(repo_path):
            found = _conventional_check(repo_path, base)
            checks = (found,) if found is not None else ()
        if not checks:
            return {"faults": {}, "why": "", "status": "green"}
    for item in checks:
        if not isinstance(item, TrustedCheck):
            return {"faults": {}, "why": "contrôle de confiance invalide",
                    "status": "incomplete"}
    # Chemins réels : la garde Node compare `process.argv[1]` à
    # `import.meta.url` (chemin résolu) ; un TMPDIR symbolique ferait sauter
    # son `main` en silence avec un code 0.
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="ameesh-train-check-"))
    worktrees = []
    head_root = base_root = None
    try:
        ranges = _member_ranges(repo_path, plan, rows)
        if len(ranges) != len(rows):
            return {"faults": {}, "why": "delta d'un membre illisible",
                    "status": "incomplete"}
        commits = {lot: info["commits"] for lot, info in ranges.items()}
        paths = {lot: info["paths"] for lot, info in ranges.items()}
        for index, item in enumerate(checks):
            trusted = os.path.join(tmp, "trusted-%d" % index)
            os.makedirs(trusted)
            try:
                _copy_trusted(repo_path, base, item, trusted)
            except TrainError as exc:
                return {"faults": {}, "why": "preuve incomplète : %s" % exc,
                        "status": "incomplete"}
            if head_root is None:
                head_root = os.path.join(tmp, "head")
                head_add = subprocess.run(
                    ["git", "-C", str(repo_path), "worktree", "add", "--detach",
                     "--quiet", head_root, head],
                    capture_output=True, timeout=120)
                if head_add.returncode:
                    return {"faults": {}, "why": "worktree de la tête impossible",
                            "status": "incomplete"}
                worktrees.append(head_root)
            rc, output = _run_check(item, repo=repo_path, trusted=trusted,
                                    worktree=head_root, base=base, head=head)
            if rc == 0:
                continue
            if rc != 1:
                return {"faults": {}, "why": "preuve incomplète : %s" % output,
                        "status": "incomplete"}
            findings = _parse_findings(output)
            if not findings:
                return {"faults": {}, "why": "rouge sans finding lisible",
                        "status": "incomplete"}
            # Base déjà fautive : la base n'est relue qu'après un rouge, et
            # ses findings sont hérités, jamais attribués à un membre.
            if base_root is None:
                base_root = os.path.join(tmp, "base")
                base_add = subprocess.run(
                    ["git", "-C", str(repo_path), "worktree", "add", "--detach",
                     "--quiet", base_root, base],
                    capture_output=True, timeout=120)
                if base_add.returncode:
                    return {"faults": {}, "why": "worktree de la base impossible",
                            "status": "incomplete"}
                worktrees.append(base_root)
            base_rc, base_output = _run_check(
                item, repo=repo_path, trusted=trusted, worktree=base_root,
                base=base, head=base)
            if base_rc not in (0, 1):
                return {"faults": {}, "why": "preuve incomplète (base) : %s"
                        % base_output, "status": "incomplete"}
            base_findings = _parse_findings(base_output) if base_rc == 1 else []
            sensitive_paths = {f["value"] for f in findings + base_findings
                               if f["kind"] == "path" and f["line"] == 0}
            _mask_sensitive_finding_displays(findings, sensitive_paths)
            inherited = {(f["kind"], f["value"], f["line"])
                         for f in base_findings}
            blamed = {}
            unattributed = []
            for finding in findings:
                key = (finding["kind"], finding["value"], finding["line"])
                # Un finding de contenu (ligne > 0) n'est jamais classé
                # hérité sur le seul triplet : le lot a pu remplacer la
                # citation par une autre au même numéro de ligne. C'est
                # `git blame` qui tranche la provenance de la ligne.
                if finding["kind"] == "path" and finding["line"] == 0 \
                        and key in inherited:
                    continue
                if finding["kind"] == "commit":
                    owners = _commit_owners(finding["value"], commits)
                    if not owners:
                        # Message d'un commit hors des plages des membres (sync,
                        # intégration) : aucun membre ne l'a écrit.
                        if not _is_ancestor(repo_path, finding["value"], base):
                            unattributed.append(finding["display"])
                        continue
                    blamed.setdefault(min(owners), []).append(finding["display"])
                    continue
                path = finding["value"]
                owners = sorted(lot for lot, changed in paths.items()
                                if path in changed)
                if not owners:
                    # Fichier non touché par un membre : finding hérité de la
                    # base ou apporté par le sync mécanique de main.
                    continue
                line = finding["line"]
                if line > 0:
                    blame = _blame_commit(repo_path, head, path, line)
                    if not blame:
                        return {"faults": {}, "why": "blame illisible : %s"
                                % _masked_path(path, line), "status": "incomplete"}
                    mapped = [lot for lot in _commit_owners(blame, commits)
                              if lot in owners] or _commit_owners(blame, commits)
                    if mapped:
                        blamed.setdefault(min(mapped), []).append(finding["display"])
                    elif _is_ancestor(repo_path, blame, base):
                        # La ligne vient de la base : hérité, pas membre.
                        continue
                    else:
                        unattributed.append(finding["display"])
                    continue
                added = _path_added_commit(repo_path, base, head, path)
                mapped = [lot for lot in _commit_owners(added, commits)
                          if lot in owners] or _commit_owners(added, commits)
                if mapped:
                    blamed.setdefault(min(mapped), []).append(finding["display"])
                elif added and _is_ancestor(repo_path, added, base):
                    continue
                elif not added and _git_ok(repo_path, "cat-file", "-e",
                                           "%s:%s" % (base, path)):
                    continue
                elif len(owners) == 1:
                    blamed.setdefault(owners[0], []).append(finding["display"])
                else:
                    unattributed.append(finding["display"])
            if unattributed:
                return {"faults": {}, "why": "findings non attribuables : %s"
                        % ", ".join(unattributed[:5]), "status": "unattributable"}
            if blamed:
                if log is not None:
                    log("contrôle de confiance %s : %s"
                        % (item.name, ", ".join(
                            "#%s (%d)" % (lot, len(items))
                            for lot, items in sorted(blamed.items()))))
                return {"faults": blamed, "why": "", "status": "faults"}
        return {"faults": {}, "why": "", "status": "green"}
    except Exception as exc:  # noqa: BLE001 - un contrôle illisible ne nomme personne
        return {"faults": {}, "why": "preuve incomplète : %s: %s"
                % (type(exc).__name__, str(exc)[:200]), "status": "incomplete"}
    finally:
        for root in worktrees:
            try:
                subprocess.run(["git", "-C", str(repo_path), "worktree", "remove",
                                "--force", root], capture_output=True, timeout=120)
            except (OSError, subprocess.SubprocessError):
                pass
        shutil.rmtree(tmp, ignore_errors=True)


def privacy_check_faults(path, plan, workflows, rows, *, check=None, log=None):
    """#10599 : ``(faults, why)`` du contrôle de confidentialité du train.

    ``faults`` associe l'identifiant de lot aux findings normalisés (chemin ou
    commit), jamais le nom du client. ``why`` est vide pour un vert ou des
    findings hérités de la base (aucun lot nommé) ; il décrit une preuve
    incomplète ou un rouge non attribuable, qui ne retire alors aucun lot.
    """
    verdict = _privacy_verdict(path, plan, workflows, rows, check=check, log=log)
    if verdict["status"] in ("faults", "unattributable"):
        return verdict["faults"], verdict["why"] if verdict["status"] == "unattributable" else ""
    if verdict["status"] == "incomplete":
        return {}, verdict["why"]
    return {}, ""


def _privacy_reason(check_name, row, findings):
    frozen = str(row.get("frozen_sha") or "")[:12]
    sample = ", ".join(findings[:3])
    more = " (+%d)" % (len(findings) - 3) if len(findings) > 3 else ""
    return ("contrôle de confidentialité (%s) rouge à la tête composée "
            "(lot #%s, gel %s) : %d signalement(s) [%s%s] ; lot différé seul, "
            "le train continue avec les autres lots"
            % (check_name, row.get("work_item_id"), frozen, len(findings),
               sample, more))


def privacy_preflight(path, plan, workflows, rows, *, check=None, log=None):
    """#10599 : prévol du train ; rend ``(row, reason, status)``.

    Seul un rouge attribuable nomme un lot (``row`` non nul). Une preuve
    incomplète ou un finding hérité ne nomme personne ; un rouge non
    attribuable nomme personne et n'est pas un vert (``status`` le dit).
    """
    verdict = _privacy_verdict(path, plan, workflows, rows, check=check, log=log)
    if verdict["status"] != "faults":
        return None, verdict["why"], verdict["status"]
    faults = verdict["faults"]
    row = min((r for r in rows if r.get("work_item_id") in faults),
              key=lambda r: (int(r["work_item_id"]), str(r.get("frozen_sha") or "")))
    names = ((check.name,) if check is not None else
             tuple(item.name for item in trusted_checks(workflows)) or
             ("confidentialite",))
    return row, _privacy_reason(names[0], row, faults[row["work_item_id"]]), "faults"


def deferred_privacy_member(path, plan, workflows, rows):
    """#10599 : le lot à différer par le prévol de confidentialité, ou None."""
    verdict = _privacy_verdict(path, plan, workflows, rows)
    if verdict["status"] != "faults":
        return None
    faults = verdict["faults"]
    row = min((r for r in rows if r.get("work_item_id") in faults),
              key=lambda r: (int(r["work_item_id"]), str(r.get("frozen_sha") or "")))
    checks = trusted_checks(workflows)
    name = checks[0].name if checks else "confidentialite"
    return row, _privacy_reason(name, row, faults[row["work_item_id"]])


class GitHub:
    def __init__(self, slug: str, workflows, *, gh=land._gh, repo=None, cache=None):
        from . import radar
        if not radar._GITHUB_RE.fullmatch(slug) or not workflows:
            raise ValueError("repository and complete required workflow contract expected")
        if callable(getattr(workflows, "resolve", None)):
            # #2503: a dynamic contract selects its due suites per plan; there
            # is no static 23-suite tuple to freeze or de-duplicate.
            self.workflows = workflows
        else:
            items = tuple(workflows)
            if not items:
                raise ValueError("repository and complete required workflow contract expected")
            if len({w.path for w in items}) != len(items):
                raise ValueError("duplicate workflow contract")
            # #10599: keep a tuple subclass that carries the project-declared
            # trusted checks; a plain tuple stays a plain tuple.
            self.workflows = (workflows if trusted_checks(workflows)
                              else items)
        self.slug, self.gh = slug, gh
        #: #2503: the private train clone and the due-parts proof cache. A
        #: static contract ignores both; a dynamic contract resolves its due
        #: suites from the repository's own selector at each plan.
        self.repo, self.cache = repo, cache
        #: #3108: the base contract's jobs do not depend on the head; a long
        #: packet CI must not re-read the base contract at every poll.
        self._jobs_cache = None

    def _due(self, plan):
        """The workflows this plan makes due (all of a static contract)."""
        resolve = getattr(self.workflows, "resolve", None)
        if not callable(resolve):
            return tuple(self.workflows)
        if not self.repo:
            raise TrainError("dynamic CI contract requires the train repository")
        return resolve(plan, repo=self.repo, cache=self.cache)

    def _sources(self, plan):
        """The audited sources of the parts this plan actually executes."""
        sources_for = getattr(self.workflows, "sources_for", None)
        if callable(sources_for):
            if not self.repo:
                raise TrainError("dynamic CI contract requires the train repository")
            return sources_for(plan, repo=self.repo, cache=self.cache)
        if any(getattr(workflow, "pins_at", "") for workflow in self.workflows):
            if not self.repo:
                # Read-only previews and unit contracts without a clone can
                # only read the installed snapshot; the runner always hands
                # its private clone, where the base pins are available.
                return audited_sources(self.workflows)
            return versioned_sources(self.repo, plan.get("base", ""), self.workflows)
        return audited_sources(self.workflows)

    def _required_jobs(self, plan):
        """#3108: the installed jobs plus the jobs the base contract declares.

        The installed module is a release snapshot: a workflow re-pinned at the
        base may add a job this engine does not know yet. The base commit is
        reviewed, landed code, so its declared jobs are required at the packet
        head immediately; the installed jobs stay a floor, so a job the base
        removed is still required until the next deployment. A static contract
        without a clone keeps the installed snapshot, like `_sources`.
        """
        base = plan.get("base", "")
        cached = self._jobs_cache
        if cached is not None and cached[0] == base:
            return cached[1]
        if callable(getattr(self.workflows, "resolve", None)):
            jobs = {}
        elif self.repo and any(getattr(workflow, "pins_at", "")
                               for workflow in self.workflows):
            jobs = versioned_contract(self.repo, base, self.workflows)[1]
        else:
            jobs = {workflow.path: workflow.jobs for workflow in self.workflows}
        self._jobs_cache = (base, jobs)
        return jobs

    def _api(self, path):
        proc = self.gh(["api", "--paginate", "--slurp", "repos/%s/%s" % (self.slug, path)])
        if proc.returncode and _slurp_unsupported(proc):
            # #2295 : sans --slurp, `--paginate` concatène les pages JSON.
            proc = self.gh(["api", "--paginate", "repos/%s/%s" % (self.slug, path)])
            if not proc.returncode:
                return _json_pages(proc)
        if proc.returncode:
            # #10691 : la cause de gh (jeton, quota, réseau) reste lisible.
            why = " ".join((proc.stderr or proc.stdout or "").split())[:300]
            raise TrainError("cannot read exact train CI evidence%s"
                             % (": gh exit %s, %s" % (proc.returncode, why) if why else ""))
        return land._json(proc, "train CI API", list)

    def verify(self, plan):
        """Verify the audited execution contract at this exact train head.

        In particular, changing a matrix or making an executable step
        conditional cannot be covered by the old list of green job names.
        This is read-only and performed before dispatch and before using CI.
        A long packet CI re-reads the same plan; the successful check of an
        exact (head, base) is remembered on the contract, never re-fetched per
        poll. The base is part of the key: the due set, its sources and its
        jobs are resolved against it (#2503, #3098, #3108), so a changed base
        is a new proof.
        """
        verified = getattr(self.workflows, "verified_heads", None)
        key = (plan["head"], plan["base"]) if verified is not None else None
        if verified is not None and key in verified:
            return
        for path, blob in sorted(self._sources(plan).items()):
            pages = self._api("contents/%s?ref=%s" % (quote(path, safe="/"), plan["head"]))
            if len(pages) != 1 or not isinstance(pages[0], dict) \
                    or pages[0].get("type") != "file" or pages[0].get("sha") != blob:
                raise TrainError("full-suite source differs from audited CI contract: %s" % path)
        for workflow in self._due(plan):
            if not isinstance(workflow, DueWorkflow):
                continue
            pages = self._api("contents/%s?ref=%s"
                              % (quote(workflow.path, safe="/"), plan["head"]))
            if len(pages) != 1 or not isinstance(pages[0], dict) \
                    or pages[0].get("type") != "file":
                raise TrainError("due suite workflow missing at the train head: %s"
                                 % workflow.path)
        if verified is not None:
            verified.add(key)

    def start(self, plan):
        """Called once, after durable ci-intent. Push contracts need no dispatch.

        On an interrupted multi-workflow dispatch, the remaining workflows
        are absent and the train waits. It never repeats an uncertain call.
        The pilot can reconcile absent runs before a bounded recovery.
        """
        try:
            self.verify(plan)
            due = self._due(plan)
        except TrainError as exc:
            # #10691 : aucun `workflow run` n'est encore parti ; l'Engine
            # rejoue ce dispatch au lieu d'attendre des runs absents.
            raise DispatchNotSent("train CI not dispatched: %s" % exc) from exc
        for workflow in due:
            if workflow.event != "workflow_dispatch":
                continue
            proc = self.gh(["workflow", "run", workflow.path, "--repo", self.slug,
                            "--ref", plan["branch"], "-f", "expected_sha=" + plan["head"]])
            if proc.returncode:
                raise TrainError("train dispatch failed or uncertain: %s" % workflow.path)

    def owes_runs(self, plan):
        """#8541 : ce plan attend-il un run ? Faux pour un doc seule prouvé.

        Un paquet doc seule (#8175) ne dispatche rien : aucun événement
        `ci-terminal` ne réveillera le service. L'Engine lit alors sa preuve
        dans la même passe au lieu d'attendre le créneau suivant."""
        if self._due(plan):
            return True
        doc_only = getattr(self.workflows, "doc_only", None)
        return not (callable(doc_only) and doc_only(plan))

    def run_bound_minutes(self, plan):
        """#10823 : la durée maximale prouvée d'un run dû, en minutes, à la tête.

        Lu dans le clone du train, à la tête poussée, jamais une constante
        (canon §3). Un workflow dure au plus son plus long chemin `needs`
        (B cx2 sur 7ca756588669) : chaque job y coûte sa file garantie
        (`JOB_QUEUE_MINUTES`) plus son `timeout-minutes` (défaut GitHub 360),
        autant de fois que sa matrice a de vagues possibles, et un appel
        réutilisable local la borne du workflow appelé. Les workflows dus
        courent en parallèle : la borne est le plus grand, plafonnée par la
        durée maximale d'un run GitHub (`WORKFLOW_RUN_MAX_MINUTES`). Une valeur non
        entière positive (expression comprise), un cycle, un `needs` inconnu,
        un workflow illisible ou un appel hors dépôt lèvent : sans borne
        démontrée, rien n'est libéré."""
        if not self.repo:
            raise TrainError("run bound requires the train repository")
        try:
            import yaml
        except ImportError as exc:
            raise TrainError("run bound requires PyYAML") from exc
        paths = set()
        for workflow in self._due(plan):
            paths.add(workflow.path)
            if getattr(workflow, "called", ""):
                paths.add(workflow.called)
        if not paths:
            raise TrainError("run bound without a due workflow")
        bounds = {}

        def workflow_bound(path, stack):
            if path in bounds:
                return bounds[path]
            if path in stack:
                raise TrainError("reusable workflow cycle at %s" % path)
            text = _git_text(self.repo, "show", "%s:%s" % (plan["head"], path),
                             what="workflow at the train head")
            try:
                document = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise TrainError("unreadable workflow %s: %s" % (path, exc)) from exc
            jobs = document.get("jobs") if isinstance(document, dict) else None
            if not isinstance(jobs, dict) or not jobs:
                raise TrainError("workflow without jobs: %s" % path)
            done = {}

            def job_bound(name, chain):
                if name in done:
                    return done[name]
                if name in chain:
                    raise TrainError("needs cycle at job %s in %s" % (name, path))
                job = jobs.get(name)
                if not isinstance(job, dict):
                    raise TrainError("unknown or unreadable job %s in %s" % (name, path))
                needs = job.get("needs", [])
                needs = [needs] if isinstance(needs, str) else needs
                if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
                    raise TrainError("unreadable needs of job %s in %s" % (name, path))
                before = max([job_bound(n, chain | {name}) for n in needs] or [0])
                uses = job.get("uses")
                if uses is not None:
                    if not isinstance(uses, str) or not uses.startswith("./.github/workflows/"):
                        raise TrainError("job %s in %s calls a workflow outside the "
                                         "repository: no readable timeout" % (name, path))
                    own = workflow_bound(uses[2:], stack | {path})
                else:
                    minutes = job.get("timeout-minutes", GITHUB_JOB_TIMEOUT_MINUTES)
                    if isinstance(minutes, bool) or not isinstance(minutes, int) \
                            or minutes <= 0:
                        raise TrainError("invalid timeout-minutes for job %s in %s: %r"
                                         % (name, path, minutes))
                    own = JOB_QUEUE_MINUTES + minutes
                done[name] = before + own * _matrix_waves(job, name, path)
                return done[name]

            bounds[path] = max(job_bound(name, frozenset()) for name in jobs)
            return bounds[path]

        return min(WORKFLOW_RUN_MAX_MINUTES,
                   max(workflow_bound(path, frozenset()) for path in sorted(paths)))

    def _runs(self, plan, workflow):
        """Les runs exacts de ce workflow pour la tête et l'événement du plan."""
        name = quote(workflow.path.rsplit("/", 1)[-1], safe="")
        path = ("actions/workflows/%s/runs?head_sha=%s&event=%s&per_page=100"
                % (name, plan["head"], workflow.event))
        return [r for page in self._api(path) for r in page.get("workflow_runs", ())
                if r.get("head_sha") == plan["head"]
                and _same_branch(r, workflow, plan)
                and r.get("path") == workflow.path and r.get("event") == workflow.event]

    def cancel(self, plan, *, dispatch_unsent=False):
        """Cancel exact nonterminal runs; False until they are observable and stopped."""
        waiting = False
        for workflow in self._due(plan):
            runs = self._runs(plan, workflow)
            # Both push and dispatch runs can appear asynchronously.
            if not runs and (workflow.event != "workflow_dispatch" or not dispatch_unsent):
                waiting = True
            for run in runs:
                if run.get("status") == "completed":
                    continue
                run_id = run.get("id")
                if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
                    raise TrainError("cannot cancel train run without an exact id")
                proc = self.gh(["run", "cancel", str(run_id), "--repo", self.slug])
                if proc.returncode:
                    raise TrainError("train CI cancellation failed or uncertain")
                waiting = True
        return not waiting

    def _unfinished(self, plan, workflows):
        """#7967: un workflow dû a-t-il encore un run non terminal ?

        Un run absent compte comme non terminé : le train l'attend déjà et la
        prochaine lecture le verra. Un workflow peut porter plusieurs runs
        (dispatch manuel de secours en plus de celui du train) : aucun n'est
        ignoré, car conclure sur le seul plus récent libérerait la cible
        pendant qu'un run plus ancien court encore. Seul un ensemble
        entièrement terminal autorise un refus définitif."""
        for workflow in workflows:
            runs = self._runs(plan, workflow)
            if not runs:
                return True
            if any(run.get("status") != "completed" for run in runs):
                return True
        return False

    def _refuse(self, plan, remaining, waiting, message):
        """#7967: refuse une suite sur un run terminé, sans chevaucher une CI.

        Un job requis sauté sur un run `completed` prouve que cette tête ne
        sera jamais verte : c'est terminal. Mais si un autre run dû court
        encore, invalider maintenant lancerait la CI du paquet suivant
        par-dessus celle-ci (canon §11 bis) : on attend sa fin, et la lecture
        suivante conclura."""
        if not waiting and not self._unfinished(plan, remaining):
            raise SuiteRefused(message)
        raise _SuiteStillRunning()

    def read(self, plan):
        self.verify(plan)
        evidence, pending, red, absent = [], False, False, False
        #: #10823 : un run dû existe et n'est pas terminé.
        running = False
        #: #10691 : un run, quel qu'il soit, existe pour un workflow dû.
        ran = False
        due = self._due(plan)
        # #8175 : une liste due vide n'est acceptée que si le contrat a prouvé
        # le diff doc seule dans `resolve` ; la preuve est portée à part pour
        # que le plan ne se lise pas « CI verte » sans dire pourquoi.
        doc_only = not due and callable(getattr(self.workflows, "doc_only", None)) \
            and self.workflows.doc_only(plan)
        if not due and not doc_only:
            # Un contrat dynamique qui ne rend aucune part due doit prouver le
            # diff doc seule (#8175) ; sinon une sélection vide serait un vert
            # sans preuve, jamais un paquet sans CI.
            raise TrainError("empty due part set without a doc-only proof")
        try:
            for position, workflow in enumerate(due):
                remaining = due[position + 1:]
                runs = self._runs(plan, workflow)
                if not runs:
                    absent = True
                    continue
                ran = True
                # A newer attempt invalidates the old run's evidence. A cancelled
                # run supplies no outcome and never asks for an automatic rerun.
                # #7971: several runs of the same due workflow (a manual backup
                # dispatch) are all owed: the newest carries the verdict, but
                # the target is not released while any of them still runs.
                if any(other.get("status") != "completed" for other in runs):
                    pending = running = True
                    continue
                run = max(runs, key=lambda r: (int(r["id"]), int(r.get("run_attempt", 1))))
                attempt = int(run.get("run_attempt", 1))
                if run.get("conclusion") not in ("success", "failure"):
                    self._refuse(plan, remaining, pending or absent,
                                 "complete CI interrupted or cancelled: no culpable lot proved")
                if getattr(workflow, "called", ""):
                    # #2446: the reusable workflow has no `workflow_call` run of
                    # its own; the caller push must reference it at this exact
                    # head, and its called jobs are read below.
                    try:
                        called_workflow(run, workflow, plan)
                    except TrainError as exc:
                        # #7971: sur un run `completed`, les workflows appelés
                        # sont une preuve figée de l'API (`actions/runs` comme
                        # la liste des runs la portent pour un run appelant,
                        # vert ou rouge) : un nom absent ou différent ne
                        # changera plus. C'est donc un refus terminal de la
                        # suite, pas une lecture passagère qui draine.
                        self._refuse(plan, remaining, pending or absent, str(exc))
                jobs = [j for page in self._api("actions/runs/%s/attempts/%s/jobs?per_page=100"
                                                % (run["id"], attempt)) for j in page.get("jobs", ())]
                if isinstance(workflow, DueWorkflow):
                    # #2503: the suite is not frozen; every job it actually ran
                    # that is not an identified plumbing job, or a skip-by-design
                    # job of this suite, must be green. A job the API does not
                    # name cannot be proved, and a name alone never exempts it.
                    for job in jobs:
                        if not isinstance(job.get("name"), str):
                            self._refuse(plan, remaining, pending or absent,
                                         "due suite job without a name: %s" % workflow.path)
                    required = [job for job in jobs
                                if not _tolerated_job(job["name"], workflow.path,
                                                      workflow.context, workflow.event)]
                    if not required:
                        self._refuse(plan, remaining, pending or absent,
                                     "due suite has no executable job: %s" % workflow.path)
                    for job in required:
                        if job.get("status") != "completed" \
                                or job.get("conclusion") not in ("success", "failure"):
                            self._refuse(plan, remaining, pending or absent,
                                         "required suite job missing, skipped or interrupted")
                    # A tolerated job is tolerated when *skipped by design*; if it
                    # actually ran and failed, the run is red and this suite is the
                    # faulty one (N2): a generic conclusion mismatch would hide it.
                    # A failed plumbing job (status publisher, plan guard) is no
                    # test outcome: it names no lot and is left to the mismatch
                    # check below (#2550).
                    failed = any(job.get("conclusion") == "failure" for job in jobs
                                 if not _plumbing_job(job["name"], workflow.context))
                else:
                    failed = False
                    for required in self._required_jobs(plan).get(workflow.path, workflow.jobs):
                        found = required_job(required, jobs)
                        if len(found) != 1 or found[0].get("status") != "completed" \
                                or found[0].get("conclusion") not in ("success", "failure"):
                            # Success of the workflow with a skipped or ambiguous
                            # required job cannot prove that this suite actually ran.
                            self._refuse(plan, remaining, pending or absent,
                                         "required full-suite job missing, skipped or interrupted")
                        failed = failed or found[0]["conclusion"] == "failure"
                if failed != (run["conclusion"] == "failure"):
                    # A red run with no proved failing job (an ancillary failure
                    # for a static suite) names no culpable lot; nor is a failed
                    # required job hidden behind a successful workflow.
                    self._refuse(plan, remaining, pending or absent,
                                 "workflow conclusion does not prove full-suite job outcome")
                red = red or failed
                evidence.append(dict(workflow=workflow.path, run=run["id"], attempt=attempt,
                                     conclusion=run["conclusion"],
                                     jobs=[dict(id=j["id"], name=j.get("name"),
                                                conclusion=j.get("conclusion")) for j in jobs]))
        except _SuiteStillRunning:
            # Un refus terminal est prouvé mais un run dû court encore : la
            # passe suivante relira et conclura (jamais deux CI de paquet).
            pending = True
            # #10823 (B ameesh-dev3) : un refus différé par un seul workflow
            # absent ne court pas ; seul un run non terminal retient la cible.
            # Les workflows après le refus ne sont pas lus : leur absence
            # aussi est relevée, pour que la borne s'applique.
            for workflow in due:
                runs = self._runs(plan, workflow)
                absent = absent or not runs
                running = running or any(run.get("status") != "completed"
                                         for run in runs)
        status = "absent" if absent else "pending" if pending else "red" if red else "green"
        proof = dict(head=plan["head"], tree=plan["tree"],
                     complete=not absent and not pending,
                     status=status, workflows=evidence,
                     # #10823 : `absent` masque un run dû encore en cours.
                     pending=running)
        if doc_only:
            proof["doc_only"] = True
        if absent and not ran:
            # #10691 : aucun workflow dû n'a de run pour cette tête ; `absent`
            # seul dit seulement qu'il en manque un.
            proof["no_run"] = True
        return proof
