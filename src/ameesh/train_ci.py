# SPDX-License-Identifier: AGPL-3.0-only
"""Exact-workflow CI evidence for an immutable integration train (#1467).

The required workflows/jobs are explicit project contracts, verified at
qualification. No aggregate green status, skipped job, or another branch's
run can stand in for complete CI. This adapter does not poll or rerun.
"""
from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
import json
import re
from urllib.parse import quote

from . import land, resolutions
from .train import PublicationRefused, SuiteRefused, TrainError, digest, identity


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
            self.workflows = items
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
            raise TrainError("cannot read exact train CI evidence")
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
        self.verify(plan)
        for workflow in self._due(plan):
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

    def _runs(self, plan, workflow):
        """Les runs exacts de ce workflow pour la tête et l'événement du plan."""
        name = quote(workflow.path.rsplit("/", 1)[-1], safe="")
        path = ("actions/workflows/%s/runs?head_sha=%s&event=%s&per_page=100"
                % (name, plan["head"], workflow.event))
        return [r for page in self._api(path) for r in page.get("workflow_runs", ())
                if r.get("head_sha") == plan["head"]
                and _same_branch(r, workflow, plan)
                and r.get("path") == workflow.path and r.get("event") == workflow.event]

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
                # A newer attempt invalidates the old run's evidence. A cancelled
                # run supplies no outcome and never asks for an automatic rerun.
                # #7971: several runs of the same due workflow (a manual backup
                # dispatch) are all owed: the newest carries the verdict, but
                # the target is not released while any of them still runs.
                if any(other.get("status") != "completed" for other in runs):
                    pending = True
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
        status = "absent" if absent else "pending" if pending else "red" if red else "green"
        proof = dict(head=plan["head"], tree=plan["tree"],
                     complete=not absent and not pending,
                     status=status, workflows=evidence)
        if doc_only:
            proof["doc_only"] = True
        return proof
