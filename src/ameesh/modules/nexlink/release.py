# SPDX-License-Identifier: AGPL-3.0-only
"""Nexlink cutoff state machine (#3529): no production gesture, no polling loop.

Every mutation is preceded by durable intent. An ambiguous workflow dispatch
is reconciled by its exact SHA/ref/time; it is never blindly dispatched twice.
"""
from __future__ import annotations

import contextlib
import datetime
import dataclasses
import hashlib
import subprocess
import sys
import time
import urllib.request
import urllib.error
import json
import math
import os
import re

from ... import release_cutoff as rc
from . import ATTEST_PREFIX, INVENTORY_PREFIX, RESERVED_PREFIXES, SKIP_PREFIX

#: #7663: the Module provider contract read by the core through the registry.
#: A module release model may use the durable preview state (a frozen candidate
#: the next tick settles) and accepts the generic `staging_handoff` option.
STATEFUL = True
SUPPORTS_HANDOFF = True

# #6020: the real sequence (release-11ac … release-11as, after release/11z)
# counts its letters like spreadsheet columns: 11z → 11aa, 11az → 11ba; the
# number only moves by an explicit `--version`. #6039: one or more lowercase
# letters, with no three-letter ceiling (11zzz → 11aaaa); sorting compares
# the letter count before the letters, which is the column order.
_VERSION = re.compile(r"^([1-9][0-9]*)([a-z]+)$")
#: the existing Nexlink tags are `release-<version>`
TAG_PREFIX = "release-"
# Closed lists: host configuration cannot substitute a production workflow or
# pass deployment inputs. CI uses the existing frozen-head integration contract.
STAGING_WORKFLOWS = ("deploy-api.yml", "deploy-web.yml", "deploy-media-worker.yml")
STAGING_SERVICES = dict(zip(STAGING_WORKFLOWS,
    ("nexlink-api-staging", "nexlink-web-staging", "nexlink-media-worker-staging")))
STAGING_DATABASES = {"hub": "krbuozsvvodmrpixdinc", "content": "ewvfhdihqgoipmsblaed"}
# #3640: a Nexlink packet lands on develop as
# `Merge #3654 « Nexlink package 180 on develop — … » (integration/paquet-180-nexlink)`;
# GitHub's own subject (`Merge pull request #N from owner/integration/…`) is
# read by release_cutoff.
_PACKET_MERGE = re.compile(r"^Merge #(\d+) « .* » \((integration/[^\s()]+)\)\s*$")
#: #9861: read by `release_cutoff.release_slot` under `release.trigger:
#: packet-merge`, the slot being the newest packet merge on develop
PACKET_MERGE_PATTERNS = (_PACKET_MERGE,)
#: #10155: a release landing is the commit that carries the version and its
#: notes from the frozen candidate to the published tag (canon §12: "version,
#: notes"). Compiled for this model: the desktop version pair, whose files are
#: content-checked below (only the version fields may move), and the release
#: notes, docs by construction. Other release content (site pages, site
#: release entries such as `releases.ts`, store texts, the mobile config) is
#: not a version line and keeps its own CI.
LANDING_VERSION_FILES = ("desktop/package.json", "desktop/package-lock.json")
LANDING_NOTES_PREFIX = "docs/releases/"
#: a desktop version is a plain semver, optional pre-release/build suffixes
_DESKTOP_VERSION = re.compile(
    r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


def ci_plan(project, pending):
    """Use the release tree's own planner, dry-run only, never its polling loop."""
    node = rc.node_program()
    if node is None:
        # #10267: named, never the planner's OSError (bureau `cutoff --force`)
        raise rc.ReleaseError("Nexlink final-tree CI plan: node introuvable; "
                              + rc.NODE_HINT)
    folder, path = rc._worktree(project.repo, pending["sha"])
    try:
        program = ("import { main } from './scripts/ci/release-top-dispatch.mjs'; "
                   "process.exitCode = await main(process.argv.slice(1), {log: () => {}});")
        proc = subprocess.run([node, "--input-type=module", "-e", program, "--",
                               "--head", pending["sha"], "--ref", pending["integration"],
                               "--base", pending["main"], "--sql-anchor", pending["main"],
                               "--dry-run"], cwd=path, capture_output=True, text=True,
                              timeout=60)
        if proc.returncode:
            raise rc.ReleaseError("Nexlink final-tree CI planner refused: " + proc.stderr[-500:])
        report = json.loads(proc.stdout)
        if (report.get("schema") != "nexlink-release-top-dispatch/1" or report.get("blocked")
                or report.get("head") != pending["sha"]
                or report.get("ref") != pending["integration"]):
            raise rc.ReleaseError("Nexlink final-tree CI plan is invalid or blocked")
        selected = []
        anchors = {row["context"]: row for row in report["anchor"]}
        for context in report["due"]:
            if not re.fullmatch(r"lot/[a-z][a-z0-9-]*", context):
                raise rc.ReleaseError("Invalid Nexlink CI context")
            stem = context.removeprefix("lot/")
            if stem.startswith(("deploy-", "promote-", "sync-secrets-")) or "prod" in stem:
                raise rc.ReleaseError("Deployment workflow refused in CI plan")
            row = {"workflow": stem + ".yml"}
            if context in anchors:
                anchor = anchors[context]
                if (anchor["input"] not in ("landing_target", "migration_target")
                        or anchor["sha"] != pending["main"]):
                    raise rc.ReleaseError("Invalid SQL landing anchor")
                row["anchor_input"] = anchor["input"]
            selected.append(row)
        limit = report["maxInflight"]
        if type(limit) is not int or limit < 1:
            raise rc.ReleaseError("Invalid Nexlink CI concurrency limit")
        return {"parts": selected, "max_inflight": limit}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError) as exc:
        # #10265 (bureau #251794): name the cause (#10267: `node` itself is
        # resolved above, a missing one is named before this point).
        raise rc.ReleaseError("Nexlink final-tree CI plan unavailable: %s"
                              % " ".join(str(exc).split())[:200]) from exc
    finally:
        rc._drop_worktree(project.repo, folder, path)


def validate_staging(project, sha, workflow):
    from ...canon import load_yaml, YamlError
    if workflow not in STAGING_SERVICES:
        raise rc.ReleaseError("Staging workflow is not in the closed list or YAML unavailable")
    text = rc._git(project.repo, "show", sha + ":.github/workflows/" + workflow,
                   check=True).stdout
    try:
        doc = load_yaml(text)
        if doc.get("env", {}).get("SERVICE") != STAGING_SERVICES[workflow]:
            raise rc.ReleaseError("Staging workflow service differs from the closed staging list")
        dispatch = doc.get("on", doc.get(True, {})).get("workflow_dispatch")
        if dispatch is not None:
            allowed_inputs = {"test_only", "always_on"}
            for name, entry in (dispatch.get("inputs") or {}).items():
                if (name not in allowed_inputs or entry.get("type") != "boolean"
                        or entry.get("default") is not False):
                    raise rc.ReleaseError("Staging dispatch input could select another target")
        deploys = 0
        for job in doc["jobs"].values():
            if "uses" in job:
                raise rc.ReleaseError("Reusable deployment workflow is refused")
            if job.get("env", {}).get("SERVICE", STAGING_SERVICES[workflow]) != STAGING_SERVICES[workflow]:
                raise rc.ReleaseError("Job overrides the closed staging service")
            if "environment" in job:
                if job["environment"] != "staging":
                    raise rc.ReleaseError("Deployment environment must be literal staging")
                deploys += 1
            for step in job.get("steps", []):
                if step.get("env", {}).get("SERVICE", STAGING_SERVICES[workflow]) != STAGING_SERVICES[workflow]:
                    raise rc.ReleaseError("Step overrides the closed staging service")
                account = step.get("with", {}).get("service_account")
                if account and (account != "${{ vars.GCP_STAGING_DEPLOYER_SA }}"
                                or job.get("environment") != "staging"):
                    raise rc.ReleaseError("Deployment account must be the staging deployer")
        if not deploys:
            raise rc.ReleaseError("No staging deployment job in workflow")
    except (AttributeError, TypeError, KeyError, YamlError) as exc:
        raise rc.ReleaseError("Malformed staging workflow") from exc


def staging_jobs(project, sha, workflow):
    """#6020: the display names of the frozen workflow's staging deploy jobs.

    A green run whose deploy job was skipped (`test_only`) deployed nothing:
    the attestation must show each of these jobs successful. A name built
    from an expression cannot be matched and is refused."""
    from ...canon import load_yaml, YamlError
    validate_staging(project, sha, workflow)
    text = rc._git(project.repo, "show", sha + ":.github/workflows/" + workflow,
                   check=True).stdout
    try:
        names = [str(job.get("name") or key) for key, job in load_yaml(text)["jobs"].items()
                 if job.get("environment") == "staging"]
    except (AttributeError, TypeError, KeyError, YamlError) as exc:
        raise rc.ReleaseError("Malformed staging workflow") from exc
    if any("${{" in name for name in names):
        raise rc.ReleaseError("staging deploy job name is an expression: %s" % workflow)
    return names


def version_key(value):
    match = _VERSION.fullmatch(value)
    if not match:
        raise rc.ReleaseError("Nexlink version must be a number and one or more "
                              "lowercase letters")
    return int(match[1]), len(match[2]), match[2]


def next_version(value):
    number, _size, letters = version_key(value)
    letters = list(letters)
    position = len(letters) - 1
    while position >= 0 and letters[position] == "z":
        letters[position] = "a"
        position -= 1
    if position < 0:
        letters.insert(0, "a")
    else:
        letters[position] = chr(ord(letters[position]) + 1)
    value = "%d%s" % (number, "".join(letters))
    version_key(value)
    return value


def branches(project):
    """Published versions: `release/<v>` branches and `release-<v>` tags.

    #6020: the manual cutoffs since 11ac publish a tag without a branch; the
    branch commit wins when both exist, a tag reads its peeled commit.
    """
    proc = rc._git(project.repo, "ls-remote", project.remote, "refs/heads/release/*",
                   "refs/tags/" + TAG_PREFIX + "*", check=True)
    result, tags = {}, {}
    for line in proc.stdout.splitlines():
        sha, ref = line.split()
        if ref.startswith("refs/heads/release/"):
            value = ref.removeprefix("refs/heads/release/")
            if _VERSION.fullmatch(value):
                result[value] = sha
            continue
        value = ref.removeprefix("refs/tags/" + TAG_PREFIX)
        peeled = value.endswith("^{}")
        value = value.removesuffix("^{}")
        if _VERSION.fullmatch(value) and (peeled or value not in tags):
            tags[value] = sha
    for value, sha in tags.items():
        result.setdefault(value, sha)
    return result


def tag_prefix():
    """The tag convention this release model reconciles (#10669).

    #8503: the prefix belongs to the module, not the core. The cutoff fetch
    and the core coverage observer read it here so they reconcile the same
    tags.
    """
    return TAG_PREFIX


def fetch(project, target=None):
    """Fetch a ref, reconciling the `release-*` tags this model may move.

    #8503: the tag convention is Nexlink's (`TAG_PREFIX`); the core's fetch
    receives it as a parameter and names no client.
    """
    rc.fetch(project.repo, project.remote, target or project.target,
             tag_prefix=tag_prefix())


def release_tags(project):
    """The remote `release-*` tags, version -> commit (peeled when annotated).

    The remote is authoritative: a pending resumed on another host must not
    miss the tag because its local tags are stale. `branches` lets a release
    branch win over its tag, and the branch may have received `main` after
    the tag (real 11au case, 07/11: the tag is on develop's head, the branch
    one merge ahead), so the tags are also exposed on their own.
    """
    proc = rc._git(project.repo, "ls-remote", project.remote,
                   "refs/tags/" + TAG_PREFIX + "*", check=True)
    versions = {}
    for line in proc.stdout.splitlines():
        commit, ref = line.split()
        value = ref.removeprefix("refs/tags/" + TAG_PREFIX)
        peeled = value.endswith("^{}")
        value = value.removesuffix("^{}")
        if _VERSION.fullmatch(value) and (peeled or value not in versions):
            versions[value] = commit
    return versions


def tagged_at(project, sha):
    """#6152: `release-*` tag versions naming exactly `sha`."""
    return {value for value, commit in release_tags(project).items() if commit == sha}


#: #7856: the merge candidate of a cutoff, before and after the slot marker.
_LEGACY_CANDIDATE = "Nexlink cutoff: merge pinned main"
_CUTOFF_MARKER = re.compile(r"(?m)^cutoff-at:[ \t]*(\d+)[ \t]*$")


def candidate_names_cutoff(project, commit, version, at):
    """#7856: does the tagged commit itself name this cutoff's slot?

    The pre-#7856 engine wrote a generic subject, so its candidates are
    recognised by that exact subject (the 19/11 `release-11bt` case). New
    candidates carry the version in the subject and the cutoff timestamp in
    a `cutoff-at:` trailer: a manual tag on an ordinary commit, or a
    candidate of another slot, never names this cutoff. The message is
    durable in the tagged commit, not inferred from a clock.
    """
    message = (rc._git(project.repo, "show", "-s", "--format=%B", commit).stdout
               or "")
    lines = message.splitlines()
    subject = lines[0].strip() if lines else ""
    if subject == _LEGACY_CANDIDATE:
        return True
    if subject != "Nexlink cutoff %s: merge pinned main" % version:
        return False
    marker = _CUTOFF_MARKER.search(message)
    return bool(marker and int(marker.group(1)) == int(at))


def cutoff_tag(project, at, now, *, window_s):
    """#7856: the `release-*` tag naming this cutoff's release, or None.

    A Nexlink tag is lightweight: Git keeps no tagger date, and the tag is
    pushed only after the final-tree CI, possibly outside the tick's window.
    It names the merge candidate created by the first in-window tick
    (`merge_candidate`), so that commit's date is the cutoff's own timestamp
    (`%(creatordate)` on a lightweight tag is its commit date). The candidate
    message must also name the slot (see `candidate_names_cutoff`): a manual
    tag on an ordinary commit created in the window, or a candidate of
    another execution, does not reconcile the cutoff. The remote read is
    authoritative: the elected release host may have changed after the tag
    was published.
    """
    remote = release_tags(project)
    if not remote:
        return None
    listing = rc._git(project.repo, "for-each-ref",
                      "--format=%(refname:short) %(objectname) %(creatordate:unix)",
                      "refs/tags/" + TAG_PREFIX + "*")
    found = []
    for line in (listing.stdout or "").splitlines():
        name, _, rest = line.strip().partition(" ")
        commit, _, stamp = rest.partition(" ")
        value = name.removeprefix(TAG_PREFIX)
        if remote.get(value) != commit:
            continue
        try:
            published = float(stamp)
        except ValueError:
            continue
        if not (at - rc.TAG_MARGIN_S <= published
                <= at + float(window_s) + rc.TAG_MARGIN_S
                and published <= now + rc.TAG_MARGIN_S):
            continue
        if not candidate_names_cutoff(project, commit, value, at):
            continue
        found.append({"version": value, "tag": TAG_PREFIX + value,
                      "commit": commit, "at": published})
    return max(found, key=lambda row: version_key(row["version"])) if found else None


def already_cut(project, base, previous):
    """#6152: the version whose release already names `base`, or None.

    A manual cutoff tags develop's head (rel-01, 07/11 09:42Z); the next
    automatic tick would cut the same tree again under the next version
    (11av). A tag on the chosen base is the durable proof; `previous_release
    == base` states the same fact when the release ref is a branch. The
    caller then skips the slot: no tag, no branch, no failure mail.
    """
    tagged = tagged_at(project, base)
    if tagged:
        return max(tagged, key=version_key)
    if previous == base:
        known = branches(project)
        matches = [value for value, sha in known.items() if sha == base]
        if matches:
            return max(matches, key=version_key)
    return None


def _tag_descends_from(project, ancestor, commit, version):
    """#10943: is the remote `release-<version>` commit a descendant?

    The tag commit is fetched when the local object database lacks it (the
    pilot pushes the tag before `release retag` fetches it). If ancestry still
    cannot be verified, an active handoff is presumed a retag and resumes:
    skipping a published pending would delete its pending and integration ref.
    """
    if not (isinstance(ancestor, str) and ancestor and isinstance(commit, str)
            and commit):
        return False
    try:
        if rc._git(project.repo, "cat-file", "-e", ancestor + "^{commit}",
                   check=False).returncode:
            return False
        if rc._git(project.repo, "cat-file", "-e", commit + "^{commit}",
                   check=False).returncode:
            rc._git(project.repo, "fetch", "--no-tags", project.remote,
                    "refs/tags/" + TAG_PREFIX + version, check=False)
            if rc._git(project.repo, "cat-file", "-e", commit + "^{commit}",
                       check=False).returncode:
                return True
        return rc.is_ancestor(project.repo, ancestor, commit)
    except (subprocess.SubprocessError, OSError):
        return True


def pending_already_cut(project, pending):
    """#6152: `(version, empty)` when a frozen candidate must not resume.

    A pending opened before this guard survives in the state (the real 11av
    at 10:00Z, base tagged 11au); resuming it would tag the same tree twice.
    Its own tag is looked up by *version*, not on the base: `publish` tags
    `pending["sha"]`, the merge candidate, which can differ from the base
    (review B/P1). A crash after that push must reconcile, not skip.

    An empty candidate left by an earlier tick has nothing to publish either:
    resuming it would tag an empty release, and a failing CI part can keep it
    pending forever (real 11av, sql-invariant.yml). It closes `skipped`, with
    no tag; the returned flag says so, so the announcement does not claim a
    release that never existed. Its own tag still wins: a published candidate
    reconciles even when empty.
    """
    version = pending.get("version")
    tags = release_tags(project)
    if version in tags:
        # #10943: a handover can leave this host's pending for a version that
        # another host released at its own candidate SHA. Only the tag naming
        # this candidate reconciles. A tag naming another commit supersedes an
        # unpublished pending, but an active handoff whose tag was already
        # pushed on a descendant (the `release retag` gesture, B auditeur on
        # #10943) must resume so the pending reaches retag.
        if tags[version] == pending.get("sha"):
            return None
        if pending.get("handoff") and _tag_descends_from(
                project, pending.get("sha"), tags[version], version):
            return None
        return version, False
    at_base = {value for value, commit in tags.items() if commit == pending["base"]}
    if at_base:
        return max(at_base, key=version_key), False
    if pending.get("previous") == pending["base"]:
        known = branches(project)
        matches = [value for value, sha in known.items()
                   if sha == pending["base"] and value != version]
        if matches:
            return max(matches, key=version_key), False
    if pending.get("empty"):
        return version, True
    return None


def choose_version(project, explicit=None):
    known = branches(project)
    latest = max(known, key=version_key) if known else None
    if latest is None and explicit is None:
        raise rc.ReleaseError("No Nexlink release branch: an explicit initial version is required")
    value = explicit or next_version(latest)
    version_key(value)
    if latest and version_key(value) <= version_key(latest):
        raise rc.ReleaseError("Nexlink version must follow existing release branches")
    return value


def previous_release(project, fallback):
    known = branches(project)
    if not known:
        return fallback
    latest = max(known, key=version_key)
    # A tag-only version was fetched with the target (`fetch` takes --tags).
    if rc._git(project.repo, "ls-remote", "--heads", project.remote,
               "refs/heads/release/" + latest, check=True).stdout.strip():
        fetch(project, "release/" + latest)
    return known[latest]


def included_lots(project, pending, db=None):
    """#9699: lots merged on develop since the previous release, up to the base.

    The first-parent range `previous..base` is what this cutoff adds to
    develop. A read failure returns None: the report is written without
    `included`, an unknown the receipts recompute from `previous..base`
    once the checkout reads again, never an empty list that closes it.
    """
    previous, base = pending.get("previous"), pending.get("base")
    if not (previous and base):
        return None
    from ... import db as database, packet_snapshot
    try:
        return rc.lots_between(project.repo, previous, base, db=db,
                               target_branch=project.target)
    except (rc.ReleaseError, subprocess.SubprocessError, OSError,
            # #9701: a packet receipt read failing proves no lot either.
            packet_snapshot.SnapshotError, database.DbError) as exc:
        print("release: included lots unreadable for %s: %s"
              % (pending.get("version"), exc), file=sys.stderr)
        return None


def packet_head(repo, sha):
    """#3640: the packet head ^2 a develop merge integrated with its exact tree.

    The subject only names a packet merge; the proof is the second parent
    carrying the merge's tree (#2692: a conflict resolution proves nothing).
    """
    subject = rc._out(repo, "log", "-1", "--format=%s", sha)
    if not (_PACKET_MERGE.match(subject) or rc._PACKAGE_MERGE.match(subject)):
        return None
    parents = rc._out(repo, "rev-list", "--parents", "-n", "1", sha).split()
    if len(parents) != 3:
        return None
    head = parents[2]
    return head if rc.same_tree(repo, sha, head) else None


def _latest_runs(suite):
    """The latest attempt of each workflow; a skipped run executed nothing."""
    latest = {}
    for run in suite.get("runs", ()):
        if run.get("conclusion") == "skipped":
            continue
        workflow = run.get("workflow")
        if workflow not in latest or int(run["id"]) > int(latest[workflow]["id"]):
            latest[workflow] = run
    return latest


def tree_green(project, sha, reading):
    """#3640 (décision owner #141353 a, #3633 pour ameesh): develop's head is
    green for the cutoff when its tree is a green packet head's.

    Its own CI does not count (red, cancelled, absent or in progress). The
    packet head must be the merge's ^2 with the same tree, its CI reading
    green, and every workflow that ran on the head must have its latest
    attempt successful on the packet head: Nexlink suites are path-filtered,
    so the head's own workflows are the suite of this content, not the last
    green commit's. A head without any run inherits from the packet head's
    green; the final-tree CI (`ci_plan`) still runs before publishing.
    Returns the evidence or None; a read failure stays transient.
    """
    if rc.reading_is_green(reading):
        return None
    proof = train_proof(project, sha, reading)
    if proof is not None:
        return proof
    head = packet_head(project.repo, sha)
    if head is None:
        return None
    if not rc.reading_is_green(rc.ci_reading(project, head)):
        return None
    proven = _latest_runs(rc.suite_reading(project, head))
    required = _latest_runs(rc.suite_reading(project, sha))
    runs = []
    for workflow in sorted(required):
        run = proven.get(workflow)
        if run is None or run.get("conclusion") != "success":
            return None
        runs.append(run)
    return {"head": head,
            "tree": rc._out(project.repo, "rev-parse", "--verify", "%s^{tree}" % sha),
            "required": sorted(required),
            "runs": [rc._run_evidence(run) for run in runs]}


def train_proof(project, sha, reading):
    """#10265 (canon §11 bis): develop's head is the train commit itself,
    promoted as is (`rc.TRAIN_SUBJECT`), so its packet CI is on that very
    commit: the dispatched suites and their `lot/*` statuses.

    Green when every `lot/*` status is a success (at least one: a doc-only
    train proves nothing here), the latest dispatched run of each due workflow
    is a success, and every other check of the head is proven by those runs or
    not negative (a non-conclusive one, declared or not, is only reported).
    A push run of a proven workflow still running or red does not retain the
    head; a red workflow the train did not run does, as does a missing
    required status. Returns the evidence or None.

    Review cx2 (#251805): the parts the train owed are recomputed with the
    train's own audited selector (`packet_ci`, base = first parent); each due
    part needs its `lot/*` success AND a successful dispatched run of its
    workflow. A due part absent, red or without its run, or a selection that
    cannot be proven, never proves the head.

    #11752: an operational `workflow_dispatch` outside the due workflows
    (provisioning, maintenance) never enters the proof; its infra failure is
    non-conclusive (canon §3) and does not retain the head.
    """
    subject = rc._out(project.repo, "log", "-1", "--format=%s", sha)
    if subject.strip() != rc.TRAIN_SUBJECT:
        return None
    statuses = reading.get("statuses") or {}
    parts = sorted(name for name in statuses if name.startswith("lot/"))
    if not parts or any(statuses[name] != "success" for name in parts):
        return None
    if reading.get("missing"):
        return None
    due = _train_due(project, sha)
    if not due:
        return None
    owed = {workflow for _context, workflow in due}
    suite = rc.suite_reading(project, sha)
    proven = {}
    for run in suite.get("runs", ()):
        workflow = run.get("workflow")
        # #11752 : un workflow_dispatch hors des suites dues (opérations,
        # provisionnement) n'entre jamais dans la preuve du train.
        if workflow not in owed:
            continue
        if run.get("event") != "workflow_dispatch" or run.get("conclusion") == "skipped":
            continue
        if workflow not in proven or int(run["id"]) > int(proven[workflow]["id"]):
            proven[workflow] = run
    if any(run.get("conclusion") != "success" for run in proven.values()):
        return None
    for context, workflow in due:
        if statuses.get(context) != "success" or workflow not in proven:
            return None
    # B d'ameesh-dev3 (#251851) : seul un workflow dû, prouvé par son run
    # dispatché, excuse son push rouge ou en cours ; un dispatch vert hors
    # des parts dues (Docs gate) ne masque jamais son propre push rouge.
    # #11752 : un dispatch opérationnel hors suites (aucun run push rouge ou
    # en cours du même workflow sur la tête) est une panne d'infra non
    # concluante (canon §3) : il ne retient pas la tête.
    blocked = {run.get("workflow") for run in suite.get("runs", ())
               if run.get("event") != "workflow_dispatch"
               and (run.get("conclusion") or "").lower() in ("", "failure")}
    events = reading.get("events") or {}
    operational = {
        workflow for workflow in {run.get("workflow") for run in suite.get("runs", ())
                                  if run.get("event") == "workflow_dispatch"}
        if workflow not in owed and workflow not in blocked
        and events.get(workflow, "workflow_dispatch") == "workflow_dispatch"}
    open_checks = set(reading.get("negative", ())) | set(reading.get("pending", ())) \
        | {row.get("check") for row in reading.get("unconcluded", ())}
    if any(name not in owed and name not in operational
           for name in open_checks if not name.startswith("lot/")):
        return None
    return {"head": sha, "train": True,
            "tree": rc._out(project.repo, "rev-parse", "--verify", "%s^{tree}" % sha),
            "required": parts,
            "runs": [rc._run_evidence(proven[name]) for name in sorted(owed)]}


def _train_due(project, sha):
    """#10265 (review cx2 #251805): `[(context, workflow name)]` of the parts
    the train commit owed, by the train's own audited selector; () when the
    selection cannot be proven (a doc-only train included)."""
    from . import packet_ci
    from ...train import TrainError
    base = rc._out(project.repo, "rev-parse", "--verify", "%s^1" % sha).strip()
    if not base:
        return ()
    try:
        workflows = packet_ci.Nexlink().resolve(
            {"head": sha, "base": base}, repo=project.repo)
    except TrainError:
        return ()
    due = []
    for workflow in workflows:
        text = rc._out(project.repo, "show", "%s:%s" % (sha, workflow.path))
        named = re.search(r"(?m)^name:\s*(.+?)\s*$", text)
        # GitHub names a workflow without `name:` by its path.
        name = named.group(1).strip("'\"") if named else workflow.path
        due.append((workflow.context, name))
    return tuple(due)


def tree_proof_text(sha, proof):
    runs = ", ".join(run["url"] or "run %s" % run["id"] for run in proof["runs"])
    if proof.get("train"):
        return ("train commit %s carries its packet CI, green (%s): %s"
                % (sha[:12], ", ".join(proof["required"]), runs or "no dispatched run"))
    return ("tree of %s equals packet head %s, green on the head's workflows: %s"
            % (sha[:12], proof["head"][:12], runs or "no run on the head"))


def workflow_display_name(project, sha, workflow):
    """The GitHub workflow name of `.github/workflows/<workflow>` at `sha`."""
    text = rc._out(project.repo, "show",
                   "%s:.github/workflows/%s" % (sha, workflow))
    named = re.search(r"(?m)^name:\s*(.+?)\s*$", text)
    return named.group(1).strip("'\"") if named else ".github/workflows/" + workflow


def reused_tree_proof(project, pending):
    """#11861: green runs of the candidate's tree already qualified on develop.

    A cutoff frozen on a develop head green by itself (`head == base`) or by
    its inherited tree proof (`tree_green`) carries the head's tree when
    `main` adds nothing. `tree_green` holds its green runs; a directly green
    head contributes its own latest green runs per workflow. The runs are a
    proof only for the workflows that actually ran green on that same tree:
    the final-tree plan still runs, dropping only those parts (never the SQL
    parts anchored on main). An empty proof is refused (None).
    """
    sha, head, base = pending.get("sha"), pending.get("head"), pending.get("base")
    if not (isinstance(sha, str) and sha and isinstance(head, str) and head
            and head == base):
        return None
    inherited = pending.get("tree_green")
    if isinstance(inherited, dict):
        reference = inherited.get("head") or head
        runs = [dict(row) for row in inherited.get("runs") or ()
                if isinstance(row, dict)]
    else:
        reference, runs = head, None
    if not rc.same_tree(project.repo, sha, reference):
        return None
    tree = inherited.get("tree") if isinstance(inherited, dict) else None
    tree = tree or rc._out(project.repo, "rev-parse", "--verify",
                           "%s^{tree}" % sha).strip()
    if not tree:
        return None
    if runs is None:
        try:
            suite = rc.suite_reading(project, reference)
        except (rc.ReleaseError, subprocess.SubprocessError, OSError):
            return None
        runs = [{"workflow": workflow, "id": run.get("id"),
                 "url": run.get("url")}
                for workflow, run in sorted(_latest_runs(suite).items())
                if workflow and run.get("conclusion") == "success"]
    if not runs:
        return None
    return {"head": reference, "tree": tree, "runs": runs}


def reused_ci_plan(project, pending, parts):
    """#11861: drop from the final-tree plan only parts already proven green.

    The plan itself is kept: it covers every suite due on the main→candidate
    delta and the SQL parts anchored on main. A part is reused only when it
    is not anchored (`anchor_input`) and the same workflow has a green run in
    the head's tree proof. Returns `(remaining_parts, reuse_proof)`; the
    remaining parts keep their planner order, and an empty proof is refused.
    """
    proof = reused_tree_proof(project, pending)
    if proof is None or not parts:
        return list(parts), None
    proven = {str(run.get("workflow") or "") for run in proof["runs"]}
    kept, reused = [], []
    for part in parts:
        workflow = str(part.get("workflow") or "")
        name = workflow_display_name(project, pending["sha"], workflow)
        if part.get("anchor_input") or name not in proven:
            kept.append(part)
        else:
            reused.append((part, name))
    if not reused:
        return list(parts), None
    names = {name for _part, name in reused}
    runs = [dict(run) for run in proof["runs"]
            if str(run.get("workflow") or "") in names]
    if not runs:
        return list(parts), None
    return kept, {"head": proof["head"], "tree": proof["tree"],
                  "workflows": [part["workflow"] for part, _name in reused],
                  "runs": runs}


def snapshot(project, *, fallback=True):
    """`(head, base, main, reading, proof)` of develop. `fallback=False`
    (#9861, review #51223: `packet-merge`): no release of an older green
    commit, `base` is None unless the head is green itself or by its tree."""
    fetch(project)
    fetch(project, "main")
    head = rc.commit_of(project.repo, "%s/develop" % project.remote)
    main = rc.commit_of(project.repo, "%s/main" % project.remote)
    reading = rc.ci_reading(project, head)
    proof = None
    if rc.commit_is_green(project.repo, project, head, reading=reading):
        base = head
    else:
        proof = tree_green(project, head, reading)
        if proof is not None:
            base = head
        elif not fallback:
            return head, None, main, reading, proof
        else:
            base = rc.last_green(project.repo, head, project)
    if base is None:
        raise rc.ReleaseError("Nexlink develop has no green first-parent commit")
    return head, base, main, reading, proof


def plan(cfg, project, *, now, version=None, state=None):
    """Read-only preview; the final merge must still pass its own CI.

    #6243: with the durable `state`, the preview settles the same skip
    `execute` decides before cutting. A frozen candidate the tick would only
    abandon must not be announced as a fresh cut. A candidate from an earlier
    slot is settled *and* the tick still cuts the current slot, so the preview
    keeps that cut and only names the pending.
    """
    rules, source = rc.compiled_rules(cfg, project.name)
    # #9861: a compiled cutoff, or the newest packet merge on develop
    at, label = rc.release_slot(project, rules, now)
    head, base, main, reading, proof = snapshot(project)
    previous = previous_release(project, main)
    skipped = already_cut(project, base, previous)
    skipped_empty = False
    settling = ""
    pending = None
    if state is not None:
        pending = rc.project_state(state, project.name).get("pending_nexlink")
    if pending is not None:
        settle = pending_already_cut(project, pending)
        if settle and float(pending.get("cutoff_at") or 0) >= at:
            skipped, skipped_empty = settle
        elif settle:
            settling = ("Le candidat figé release-%s (créneau %s) sera soldé "
                        "skipped avant la coupe." % (
                            pending.get("version"),
                            pending.get("label") or label))
    value = skipped or choose_version(project, version)
    fresh_empty = (not skipped and (pending is None or bool(settling))
                   and rc.same_tree(project.repo, base, previous)
                   and rc.is_ancestor(project.repo, main, base))
    if fresh_empty:
        # #10051: the tick skips a fresh empty candidate before any branch
        # (`_cut`). Only when it reaches a new cut: a pending it does not
        # settle (active, or carrying its own tag) is resumed, never skipped
        # (B of ameesh-cx2). Only when main is already in base is the merged
        # tree base's own; otherwise the merge may bring a fix from main, and
        # only the tick's merged tree decides.
        skipped, skipped_empty = value, True
    notes = "Merge develop %s + main %s; final-tree CI pending." % (base, main)
    if fresh_empty:
        notes = ("Créneau sauté : coupe vide, develop %s n'apporte rien depuis la "
                 "release précédente ; release-%s non posée, aucune branche ni CI."
                 % (base, value))
    elif skipped:
        if skipped_empty:
            notes = ("Créneau sauté : le candidat figé release-%s est vide, aucun "
                     "contenu nouveau à publier ; aucun tag, aucune branche." % skipped)
        else:
            notes = ("Créneau sauté : la base %s porte déjà release-%s ; aucun tag, "
                     "aucune branche." % (base, skipped))
    elif proof is not None:
        notes += " " + tree_proof_text(head, proof)
    if settling:
        notes = settling + " " + notes
    return rc.Plan(project=project, rules=rules, canon_commit=source.commit,
                   cutoff_at=at, cutoff_label=label, head=head, ci=reading,
                   green=base == head, last_green=base, base=base,
                   current_version="", previous={"commit": main, "release_commit": previous}, version=value,
                   floor="patch", floor_reason="Nexlink release branch sequence",
                   packets=[], direct=[], migrations=[], included=[], excluded=[],
                   notes=notes, empty=rc.same_tree(project.repo, base, previous),
                   tree_green=proof, skipped=skipped, skipped_empty=skipped_empty)


def plan_text(plan):
    """The human dry-run line of this release model (#7663).

    The core prints what the provider returns; it no longer spells the Nexlink
    vocabulary in its own code."""
    if plan.skipped and plan.skipped_empty:
        # #6243: the frozen candidate has nothing to publish (no tag ever).
        return ("créneau sauté : coupe vide, aucun contenu nouveau à publier "
                "(release-%s non posée) — skipped, aucun tag ni branche"
                % plan.skipped)
    if plan.skipped:
        # #6152: a manual cutoff already tagged the base; no second cut.
        return ("créneau sauté : tête déjà coupée en release-%s (%s) — skipped, "
                "aucun tag ni branche" % (plan.skipped, plan.base[:12]))
    return ("Nexlink %s — develop %s + main %s ; CI arbre final à produire%s"
            % (plan.version, plan.base[:12], plan.previous["commit"][:12],
               " ; develop sans delta : le tick saute si l'arbre fusionné avec main "
               "l'est aussi" if plan.empty else ""))


def merge_candidate(project, base, main, *, version="", cutoff_at=None):
    """The final-tree merge; its message names the slot (#7856).

    A tag published after a host handover is reconciled only against durable
    evidence of the cutoff's own execution: the subject carries the version
    and the `cutoff-at:` trailer carries the slot's UTC epoch. Without
    `version` the legacy subject is kept (the tests and old candidates).

    `git merge --no-ff` creates nothing when `main` is already an ancestor of
    `base` ("Already up to date"): the candidate would then be `base` itself,
    an ordinary commit whose message never names the slot, and the next host
    would call a released cutoff missed. The same final tree is therefore
    recorded in a merge commit carrying the message (both parents kept), so
    the tag always lands on durable slot evidence (#7856, B).
    """
    message = _LEGACY_CANDIDATE
    if version:
        message = "Nexlink cutoff %s: merge pinned main" % version
        if cutoff_at is not None:
            message += "\n\ncutoff-at: %d" % int(cutoff_at)
    folder, path = rc._worktree(project.repo, base)
    try:
        proc = rc._git(path, "-c", "user.name=ameesh release", "-c",
                       "user.email=ameesh-release@localhost", "merge", "--no-ff",
                       "--no-edit", "-m", message, main)
        if proc.returncode:
            raise rc.ReleaseError("Nexlink final-tree merge conflicts; resolve before cutoff")
        merged = rc.commit_of(path, "HEAD")
        if merged != base:
            return merged
        tree = (rc._git(path, "rev-parse", "HEAD^{tree}", check=True).stdout
                or "").strip()
        args = ["-c", "user.name=ameesh release", "-c",
                "user.email=ameesh-release@localhost", "commit-tree", tree]
        for parent in [base] + ([main] if main != base else []):
            args += ["-p", parent]
        proc = rc._git(path, *args, "-m", message)
        if proc.returncode:
            raise rc.ReleaseError("Nexlink final-tree candidate could not be recorded")
        return (proc.stdout or "").strip()
    finally:
        rc._drop_worktree(project.repo, folder, path)


def ensure_ref(project, ref, sha, *, slot=None, save=None, version=""):
    """Create only; never overwrite a release or another operator's candidate.

    #10943: the frozen cutoff's integration ref (`slot`/`save`/`version`
    given) is shared across hosts while pending state is local. After a host
    handover the previous host's pushed candidate can stay on the remote with
    no local pending; the next same-version cutoff must not be refused forever.
    An unreleased conflicting candidate is recorded in `abandoned_integration`
    and deleted under its exact SHA lease (`drop_abandoned`) before the frozen
    candidate is pushed. A version already covered by a release branch or tag
    is never touched: the immutable refusal stays.
    """
    proc = rc._git(project.repo, "ls-remote", project.remote, ref, check=True)
    if proc.stdout.strip():
        found = proc.stdout.split()[0]
        if found != sha:
            if slot is None or save is None or not version:
                raise rc.ReleaseError(
                    "immutable ref %s differs from the frozen candidate" % ref)
            if version in branches(project):
                raise rc.ReleaseError(
                    "immutable ref %s differs from the frozen candidate" % ref)
            stale = {"ref": ref.removeprefix("refs/heads/"), "sha": found}
            existing = slot.get("abandoned_integration")
            if existing and existing != stale:
                # #10943 (B cx2): an earlier trace not retired yet is resolved
                # first; if that retry fails the error propagates and this
                # candidate is neither recorded over it nor pushed.
                drop_abandoned(project, slot, save)
            if slot.get("abandoned_integration") != stale:
                slot["abandoned_integration"] = stale
                save()
            outcome = drop_abandoned(project, slot, save)
            if outcome == "moved":
                raise rc.ReleaseError(
                    "immutable ref %s differs from the frozen candidate" % ref)
            if outcome not in ("dropped", "absent"):
                raise rc.ReleaseError(
                    "Nexlink integration ref %s not retired (%s)" % (ref, outcome))
            if outcome == "dropped":
                retired = slot.setdefault("retired_integrations", [])
                retired.append(dict(stale, version=version, at=time.time()))
                del retired[:-10]
                save()
        else:
            return
    rc._git(project.repo, "push", "--force-with-lease=%s:" % ref,
            project.remote, "%s:%s" % (sha, ref), check=True)


#: #8256: a 401 is the API refusing the request before any side effect, so the
#: command did not run and replaying it is safe for a read or a write. On
#: 24/11 the same token answered 401 twice (10:40Z, 22:42Z) and was accepted
#: again seconds later. The waits span ~65 s, longer than both observed
#: refusals, so one tick crosses the flap instead of alarming the pilot and
#: waiting for the next one.
GH_AUTH_RETRY_DELAYS = (2.0, 5.0, 15.0, 40.0)

#: #8358: a 5xx is a transport or forge blip, not an answer. Reads are replayed
#: straight away; a write only once the forge state proves it did not happen,
#: because a write whose response was lost may have been applied. The short
#: exponential waits (1 + 3 + 7 s) cross the blip inside the same tick instead
#: of failing the cutoff and waiting for the next minute.
GH_TRANSIENT_STATUSES = frozenset((500, 502, 503, 504))
GH_TRANSIENT_RETRY_DELAYS = (1.0, 3.0, 7.0)

#: The answer of a write's `reconcile` when the forge state is unreadable or
#: still ambiguous: never replay, the durable intent of the next tick decides.
GH_WRITE_UNKNOWN = object()

#: `gh` verbs whose second word makes the command a read. Anything else is a
#: write, the conservative side for a retry: a read has no side effect.
_GH_READ_VERBS = frozenset(("list", "view", "status", "checks", "diff",
                            "download", "watch"))


def _gh_write(args) -> bool:
    """True when `args` may write at the forge, False for a pure read (#8358)."""
    argv = [str(arg) for arg in args]
    if not argv:
        return True
    if argv[0] == "api":
        # `gh api` is a GET unless a method or a field/input is given.
        return any(arg in ("-X", "--method", "-f", "--field", "-F",
                           "--raw-field", "--input")
                   or arg.startswith(("--method=", "--field="))
                   for arg in argv[1:])
    if len(argv) > 1 and argv[0] in ("run", "pr", "issue", "workflow",
                                     "release", "repo", "search"):
        return argv[1] not in _GH_READ_VERBS
    return True


class _GHWriteRefused(Exception):
    """A write's read-back was itself refused by GitHub (#8358).

    The inner `TransientReleaseError` keeps its `github_refusal`: a secondary
    limit's `Retry-After` must reach `release._quota_wait_until`, never be
    swallowed as an unknown write state.
    """

    def __init__(self, error):
        super().__init__(str(error))
        self.error = error


def _gh_reconcile(reconcile, project, command):
    """The forge's verdict on an ambiguous write, or GH_WRITE_UNKNOWN (#8358)."""
    if reconcile is None:
        return GH_WRITE_UNKNOWN
    try:
        return reconcile()
    except Exception as exc:  # noqa: BLE001 - an unreadable state is not "not done"
        if getattr(exc, "github_refusal", None) is not None:
            raise _GHWriteRefused(exc) from exc
        print("%s: %s: state unreadable after a transient refusal, no replay: %s"
              % (project.name, command, exc), file=sys.stderr, flush=True)
        return GH_WRITE_UNKNOWN


def gh(project, args, *, reconcile=None):
    """One release `gh` call, replaying the transient refusals #8256/#8358.

    #8182: `GH_DEBUG=api` makes gh print the refusal's status, headers and
    body on stderr. The shared quota detector needs the original response (a
    secondary limit's Retry-After is not replayed by /rate_limit); #8256 uses
    the same status to tell a transient authentication refusal from any other
    failure. The command and every HTTP status are journalised; after the
    last attempt the error names both, plus the attempt count.

    A 401 is replayed with the long #8256 backoff: it is refused before any
    effect. A 502/503/504 is replayed with the short exponential wait of
    #8358; a write passes `reconcile`, which returns its output when the
    forge proves the write happened, None when it proves it did not (replay),
    and `GH_WRITE_UNKNOWN` when the state cannot tell (no blind replay). A
    secondary limit is never replayed: its `Retry-After` reaches
    `release._quota_wait_until` through the attached refusal.

    #8358 (review B): when the read-back itself is refused by a secondary
    limit, that inner refusal is the useful answer — it carries the
    `Retry-After` — so it is preserved on the final error instead of being
    flattened into an unknown write state. The mutation is still never
    replayed: the durable intent decides on the next tick.
    """
    command = ("gh " + " ".join(args))[:200]
    write = _gh_write(args)
    auth_attempts = len(GH_AUTH_RETRY_DELAYS)
    transient_attempts = len(GH_TRANSIENT_RETRY_DELAYS)
    auth_used = transient_used = attempt = 0
    reconcile_refusal = reconcile_error = None
    budget = auth_attempts + 1
    runner = rc.plan_github.Gh(env=dict(os.environ, GH_DEBUG="api"))
    while True:
        attempt += 1
        code, out, err = runner.run(args)
        if not code:
            if attempt > 1:
                print("%s: %s: recovered on attempt %d/%d" % (
                    project.name, command, attempt, budget),
                    file=sys.stderr, flush=True)
            return out
        detail = rc.plan_github.gh_error_line(err, out)
        refusal = rc.plan_github.debug_refusal(err)
        status = refusal[0] if refusal is not None else None
        if status == 401 and auth_used < auth_attempts:
            delay = GH_AUTH_RETRY_DELAYS[auth_used]
            auth_used += 1
            budget = auth_attempts + 1
            print("%s: %s: HTTP 401 on attempt %d/%d, retry in %gs: %s" % (
                project.name, command, attempt, budget, delay, detail),
                file=sys.stderr, flush=True)
            time.sleep(delay)
            continue
        if status in GH_TRANSIENT_STATUSES:
            budget = transient_attempts + 1
            if write:
                try:
                    recovered = _gh_reconcile(reconcile, project, command)
                except _GHWriteRefused as refused:
                    reconcile_refusal = refused.error.github_refusal
                    reconcile_error = str(refused.error)
                    print("%s: %s: HTTP %d, read-back refused, no replay: %s"
                          % (project.name, command, status, reconcile_error),
                          file=sys.stderr, flush=True)
                    break
                if recovered is GH_WRITE_UNKNOWN:
                    break
                if isinstance(recovered, str):
                    print("%s: %s: HTTP %d after %d attempt(s), write found "
                          "done: %s" % (project.name, command, status, attempt,
                                        recovered[:80]),
                          file=sys.stderr, flush=True)
                    return recovered
            if transient_used < transient_attempts:
                delay = GH_TRANSIENT_RETRY_DELAYS[transient_used]
                transient_used += 1
                print("%s: %s: HTTP %d on attempt %d/%d, retry in %gs: %s" % (
                    project.name, command, status, attempt,
                    transient_attempts + 1, delay, detail),
                    file=sys.stderr, flush=True)
                time.sleep(delay)
                continue
        if (status == 422 and write and "already exists" in detail.lower()):
            # A replay whose first response was lost can lose the race with
            # GitHub's own duplicate check: the created object is the answer.
            try:
                recovered = _gh_reconcile(reconcile, project, command)
            except _GHWriteRefused as refused:
                reconcile_refusal = refused.error.github_refusal
                reconcile_error = str(refused.error)
                print("%s: %s: HTTP 422, read-back refused, no replay: %s"
                      % (project.name, command, reconcile_error),
                      file=sys.stderr, flush=True)
                break
            if isinstance(recovered, str):
                print("%s: %s: already exists, write found done: %s" % (
                    project.name, command, recovered[:80]),
                    file=sys.stderr, flush=True)
                return recovered
        break
    if status is None:
        text = "Nexlink GitHub operation failed: %s: %s" % (command, detail)
    else:
        text = ("Nexlink GitHub operation failed: %s: HTTP %d after %d "
                "attempt(s): %s" % (command, status, attempt, detail))
    if reconcile_error is not None:
        text += "; the read-back was refused: %s" % reconcile_error
    error = rc.TransientReleaseError(text)
    if reconcile_refusal is not None:
        error.github_refusal = reconcile_refusal
    elif refusal is not None:
        error.github_refusal = refusal
    raise error


def runs(project, workflow, ref, sha):
    payload = gh(project, ["run", "list", "-R", rc.github_slug(project),
                          "--workflow", workflow, "--branch", ref, "--commit", sha,
                          "--event", "workflow_dispatch", "--limit", "100", "--json",
                          "databaseId,headSha,headBranch,event,createdAt,status,conclusion,url"])
    try:
        return json.loads(payload)
    except ValueError as exc:
        raise rc.TransientReleaseError("Nexlink workflow runs unreadable") from exc


def _dispatch_candidates(project, workflow, ref, sha, since):
    """The runs a dispatch could have created, from its durable intent (#3529)."""
    candidates = []
    for row in runs(project, workflow, ref, sha):
        stamp = datetime.datetime.fromisoformat(row["createdAt"].replace("Z", "+00:00"))
        if (row["headSha"] == sha and row["headBranch"] == ref
                and row["event"] == "workflow_dispatch"
                and stamp.timestamp() >= since - 1):
            candidates.append(row)
    return candidates


def workflow_step(project, pending, workflow, *, staging, save, now):
    allowed = STAGING_WORKFLOWS if staging else tuple(
        part["workflow"] for part in pending["ci_parts"])
    if workflow not in allowed:
        raise rc.ReleaseError("workflow is outside the closed staging/CI list")
    if staging:
        validate_staging(project, pending["sha"], workflow)
    # GitHub staging admits release/*; this branch pins the tagged SHA.
    ref = ("release/" + pending["version"]) if staging else pending["integration"]
    ledger = pending.setdefault("dispatches", {})
    key = ("staging/" if staging else "ci/") + workflow
    attempt = ledger.get(key)
    if attempt is None:
        attempt = ledger[key] = {"intent_at": now}
        save()  # before the external side effect, including a timeout
        args = ["workflow", "run", workflow, "-R", rc.github_slug(project), "--ref", ref]
        if not staging:
            args += ["-f", "expected_sha=" + pending["sha"]]
            part = next(part for part in pending["ci_parts"] if part["workflow"] == workflow)
            if part.get("anchor_input"):
                args += ["-f", part["anchor_input"] + "=" + pending["main"]]

        def reconcile():
            # #8358: a dispatch whose response was lost may have run: look for
            # its exact run before resending. No run visible is not proof it
            # did not run (the run list converges), so never replay on zero.
            found = _dispatch_candidates(project, workflow, ref, pending["sha"],
                                         attempt["intent_at"])
            return "1" if len(found) == 1 else GH_WRITE_UNKNOWN

        gh(project, args, reconcile=reconcile)
        attempt["accepted"] = True
        save()
        return False
    candidates = _dispatch_candidates(project, workflow, ref, pending["sha"],
                                      attempt["intent_at"])
    if len(candidates) != 1:
        pending["waiting"] = "%s: %s; reconcile dispatch intent, never resend blindly" % (
            key, "run not visible" if not candidates else "ambiguous runs")
        save()
        return False
    run = candidates[0]
    attempt["run"] = run
    save()
    if run["status"] != "completed":
        return False
    if run["conclusion"] != "success":
        raise rc.ReleaseError("Nexlink %s did not prove success: %s (%s)" %
                              (key, run["conclusion"], run["url"]))
    return True


def _migration_requirements_from_names(project, sha, names):
    required = {"hub": [], "content": []}
    for name in names:
        # Only direct migration files are applied by the staging migrator;
        # rollback helpers and other nested SQL files are not migrations.
        match = re.fullmatch(r"supabase/migrations/([0-9]+)[^/]*\.sql", name)
        if not match:
            continue
        version = int(match[1])
        data = subprocess.run(["git", "-C", project.repo, "show", sha + ":" + name],
                              capture_output=True, check=True, timeout=30).stdout
        content_only = re.search(rb"(?im)^--[ \t]*migrate-target:[ \t]*content[ \t]*$", data) is not None
        row = dict(version=version, name=os.path.basename(name).removesuffix(".sql"),
                   checksum=hashlib.sha256(data).hexdigest())
        if not content_only:
            required["hub"].append(row)
        if version not in (147, 178, 333):
            required["content"].append(row)
    return {target: rows for target, rows in required.items() if rows}


def migration_requirements(project, sha, base):
    """Only migrations in this release delta; old holes are outside this gate.

    Nexlink migrate.sh: hub skips content-only files; content applies every
    migration except its explicit skips (147, 178, 333). Source: #3528 releaser.
    """
    names = rc._git(project.repo, "diff", "--no-renames", "--name-only",
                    "--diff-filter=AM", base, sha, "--", "supabase/migrations",
                    check=True).stdout.splitlines()
    return _migration_requirements_from_names(project, sha, names)


def candidate_migration_requirements(project, sha):
    """Every migration file in the candidate tree, per staging target.

    Used with the live staging ledger to find the real pending inventory of a
    project without ``staging_handoff`` (#11044): ``main`` does not prove
    what staging applied.
    """
    names = rc._git(project.repo, "ls-tree", "-r", "--name-only", sha,
                    "--", "supabase/migrations", check=True).stdout.splitlines()
    return _migration_requirements_from_names(project, sha, names)


# Read-only staging migration ledger access, granted only to this release model.
CHILD_CREDENTIALS = frozenset({"SUPABASE_ACCESS_TOKEN"})
# #11044: how the pre-tag inventory was proven. A snapshot from before this
# proof requirement carries no marker and is never trusted as already guarded.
INVENTORY_LEDGER = "live-ledger"
INVENTORY_PROOF = "complete-inventory"
#: Structured evidence schema of the durable preflight journal (#11044).
INVENTORY_SCHEMA = "ameesh-release-inventory/1"
#: A complete inventory snapshot is valid at most this long before the tag:
#: staging must not change between its read and the tag (#11044).
INVENTORY_MAX_AGE_S = 3600.0
INVENTORY_CLOCK_SKEW_S = 300.0
#: Once requested, the pilot is warned after this long without the proof.
INVENTORY_TIMEOUT_S = 3600.0


def _handoff_expected(project, pending):
    """The handoff recipient of this cutoff: frozen `to`, else configuration.

    A removed configuration leaves a frozen handoff's recipient in force.
    """
    handoff = pending.get("handoff") if isinstance(pending, dict) else None
    if isinstance(handoff, dict) and handoff.get("to"):
        return str(handoff["to"])
    return str(getattr(project, "staging_handoff", "") or "")


def preflight_source(project_name, version):
    """The `source` of the durable preflight lot of one cutoff (#11044)."""
    return "release-preflight:%s:%s" % (project_name, version)


def _handoff_holder(db, name):
    """#11168: who holds a cutoff lot for the staging agent ``name``.

    An ``execute`` agent of the registry (the bureau since the B6 switch,
    #11153) is assigned the lot through ``work.check_assignee``, the single
    gate of assignments: a retired, unwakeable or held agent is refused
    (WorkError, the cutoff reports and retries) rather than given a lot it
    would never work on. Anyone else (an ``externe`` avatar, a human, a
    declared system) keeps the external reservation, checked by
    ``work.check_external_executor``. Returns ``(assignee, external)``."""
    from ... import registry, work
    from ...agent_names import resolve
    canonical = resolve((name or "").strip(), db=db,
                        operation="release.staging_handoff") or name
    row = registry.get(db, canonical) if canonical else None
    if row is not None and (row.get("mode") or "execute") != "externe":
        return work.check_assignee(db, canonical)["assignee"], None
    return None, work.check_external_executor(db, name)


def open_preflight_lot(db, project, pending):
    """The cutoff's durable preflight lot, created once and reserved (#11044).

    It is reserved to the staging agent that reads the staging ledgers and
    signs the complete inventory proof; the cutoff closes it with the cutoff.
    """
    from ... import storage, work
    expected = _handoff_expected(project, pending)
    if not expected:
        raise rc.ReleaseError(
            "no staging handoff agent to reserve the preflight lot of %s %s"
            % (project.name, pending.get("version") or "?"))
    source = preflight_source(project.name, pending["version"])
    assignee, executor = _handoff_holder(db, expected)
    with db.transaction() as tx:
        tx.query("SELECT pg_advisory_xact_lock(hashtextextended(lower(%s), 0))",
                 (source,))
        existing = work.open_with_source(tx, source)
        if existing is not None:
            return int(existing["id"])
        created = storage.of(tx).work.add(
            type="evolution", source=source, app=project.name,
            title="staging %s %s : préflight d'inventaire staging" % (
                project.name, pending["version"]),
            body=("Journal durable de la preuve complète d'inventaire staging "
                  "exigée avant le tag. Demande écrite par la coupure ; preuve "
                  "écrite par %s avec `ameesh release inventory`."
                  % expected),
            issue_ref=None, workstream=None, assignee=assignee, budget_usd=None,
            priority=1, actor=work.SYSTEM_SENDER,
            note="created by the %s cutoff %s; durable preflight lot %s" % (
                project.name, pending["version"],
                "assigned to %s" % assignee if assignee
                else "reserved to external executor %s" % executor),
            external_executor=executor, footprint=[])
    return int(created["id"])


def _append_preflight_event(db, lot_id, note, actor, evidence):
    """Append one structured journal event to the durable preflight lot."""
    from ... import work, work_lifecycle
    item = work.get(db, int(lot_id))
    if item is None:
        raise rc.ReleaseError("staging preflight lot #%s not found" % lot_id)
    with db.transaction() as tx:
        tx.execute("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                   (int(lot_id),))
        rows = tx.query(
            "INSERT INTO work_item_events"
            " (work_item_id, state, note, actor, evidence)"
            " VALUES (%s, %s, %s, %s, %s::jsonb)"
            " RETURNING id, extract(epoch from created_at)::float8 AS created_ts",
            (int(lot_id), work_lifecycle.phase(item), note, actor,
             json.dumps(evidence)))
        tx.execute("UPDATE work_items SET updated_at = now() WHERE id = %s",
                   (int(lot_id),))
    row = rows[0] if isinstance(rows, list) and rows else {}
    return {"id": int(row.get("id") or 0),
            "created_ts": float(row.get("created_ts") or 0)}


def inventory_request_text(project_name, version, pending):
    """The reserved-note text of one inventory request event (#11044)."""
    return "%s%s:%s %s" % (
        INVENTORY_PREFIX, project_name, version,
        json.dumps({"kind": "request", "sha": pending["sha"],
                    "cutoff_at": float(pending["cutoff_at"]),
                    "label": pending.get("label") or ""},
                   sort_keys=True, separators=(",", ":")))


def inventory_text(project_name, version, *, sha, cutoff_at, request_event,
                   targets):
    """The reserved-note text of one complete inventory proof (#11044)."""
    return "%s%s:%s %s" % (
        INVENTORY_PREFIX, project_name, version,
        json.dumps({"kind": "inventory", "sha": sha,
                    "cutoff_at": float(cutoff_at),
                    "request_event": int(request_event),
                    "targets": {target: len(targets[target]["rows"])
                                for target in sorted(targets)}},
                   sort_keys=True, separators=(",", ":")))


def write_inventory_request(db, project, pending, *, lot_id=None):
    """Write the cutoff's inventory request on its durable preflight lot."""
    from ... import work
    if lot_id is None:
        lot_id = open_preflight_lot(db, project, pending)
    evidence = {"schema": INVENTORY_SCHEMA, "kind": "request",
                "project": project.name, "version": pending["version"],
                "sha": pending["sha"], "cutoff_at": float(pending["cutoff_at"]),
                "label": pending.get("label") or "",
                "actor": work.SYSTEM_SENDER}
    written = _append_preflight_event(
        db, int(lot_id),
        inventory_request_text(project.name, pending["version"], pending),
        work.SYSTEM_SENDER, evidence)
    return dict(written, evidence=evidence, actor=work.SYSTEM_SENDER)


def _clean_ledger_rows(rows, target):
    """Validate the complete `schema_migrations` read of one staging target."""
    if not isinstance(rows, list):
        raise rc.ReleaseError("staging migration ledger malformed: " + target)
    cleaned = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise rc.ReleaseError("staging migration ledger malformed: " + target)
        version = row.get("version")
        if isinstance(version, bool) or not isinstance(version, int):
            if isinstance(version, float):
                if not version.is_integer():
                    raise rc.ReleaseError(
                        "staging migration ledger malformed: " + target)
            try:
                version = int(version)
            except (TypeError, ValueError) as exc:
                raise rc.ReleaseError(
                    "staging migration ledger malformed: " + target) from exc
        if version in seen:
            raise rc.ReleaseError(
                "staging migration ledger malformed: duplicate version %s on %s"
                % (version, target))
        seen.add(version)
        name = row.get("name")
        checksum = row.get("checksum")
        if name is None:
            name = ""
        if checksum is None:
            checksum = ""
        if not isinstance(name, str) or not isinstance(checksum, str):
            raise rc.ReleaseError("staging migration ledger malformed: " + target)
        cleaned.append({"version": version, "name": name, "checksum": checksum})
    cleaned.sort(key=lambda row: row["version"])
    return cleaned


def _inventory_digest(targets):
    normalized = {
        target: {"project_ref": targets[target]["project_ref"],
                 "complete": targets[target]["complete"],
                 "rows": targets[target]["rows"]}
        for target in sorted(targets)}
    return hashlib.sha256(_canonical(normalized).encode()).hexdigest()


def inventory(db, project, *, version, sha, actor):
    """Read the complete staging ledgers and sign the pre-tag proof (#11044).

    The staging agent (`staging_handoff`) runs it in answer to a cutoff's
    request on the durable preflight lot. It reads `public.schema_migrations`
    on both staging targets (read-only), records the complete inventories
    bound to project, target identifiers, candidate SHA, cutoff and request,
    and returns the event written. It never modifies staging.
    """
    from ... import work
    from ...db import DbError
    version_key(version)
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise rc.ReleaseError(
            "inventory --sha: the full frozen candidate commit is required")
    expected = str(getattr(project, "staging_handoff", "") or "")
    if not expected:
        raise rc.ReleaseError(
            "%s has no staging_handoff: its cutoff reads the live staging ledger "
            "and needs no inventory proof" % project.name)
    if actor != expected:
        raise rc.ReleaseError(
            "staging inventory is signed by the staging agent %s, not %s"
            % (expected, actor or "?"))
    try:
        lot = work.open_with_source(db, preflight_source(project.name, version))
        if lot is None:
            raise rc.ReleaseError(
                "no open staging inventory request for %s %s at %s; the cutoff "
                "requests it before the tag"
                % (project.name, version, sha[:12]))
        lot_id = int(lot["id"])
        events = work.events_noted(db, lot_id, INVENTORY_PREFIX)
    except (DbError, work.WorkError) as exc:
        raise rc.ReleaseError(
            "staging preflight journal unreadable: %s" % exc) from exc
    requests = []
    latest_request = None
    for row in events:
        parsed = _inventory_event(row, project.name, version)
        if not parsed:
            continue
        kind, evidence, event_actor = parsed
        if kind != "request" or event_actor != work.SYSTEM_SENDER:
            continue
        item = (int(row["id"]), evidence)
        latest_request = item if latest_request is None or item[0] > latest_request[0] else latest_request
        if evidence.get("sha") == sha:
            requests.append(item)
    if not requests:
        raise rc.ReleaseError(
            "no staging inventory request for %s %s at %s on preflight lot #%d"
            % (project.name, version, sha[:12], lot_id))
    request_id, request = max(requests, key=lambda item: item[0])
    if latest_request is not None and latest_request[0] != request_id:
        raise rc.ReleaseError(
            "the latest staging inventory request names %s, not %s"
            % (str(latest_request[1].get("sha") or "?")[:12], sha[:12]))
    cutoff_at = request.get("cutoff_at")
    if (isinstance(cutoff_at, bool)
            or not isinstance(cutoff_at, (int, float))):
        raise rc.ReleaseError(
            "staging inventory request cutoff is unreadable on lot #%d" % lot_id)
    targets = {}
    for target in sorted(STAGING_DATABASES):
        rows = _ledger_query(
            project, target,
            "select version,name,checksum from public.schema_migrations order by version")
        targets[target] = {
            "project_ref": STAGING_DATABASES[target],
            "complete": True,
            "rows": _clean_ledger_rows(rows, target)}
    evidence = {
        "schema": INVENTORY_SCHEMA, "kind": "inventory",
        "project": project.name, "version": version, "sha": sha,
        "cutoff_at": float(cutoff_at), "request_event": int(request_id),
        "actor": actor, "targets": targets, "digest": _inventory_digest(targets)}
    try:
        written = _append_preflight_event(
            db, lot_id,
            inventory_text(project.name, version, sha=sha, cutoff_at=cutoff_at,
                           request_event=request_id, targets=targets),
            actor, evidence)
    except DbError as exc:
        raise rc.ReleaseError(
            "staging preflight journal unavailable: %s" % exc) from exc
    # The signed inventory proof is the holder's work on the preflight lot:
    # record it as the measured start, so the SLO step "ready -> started"
    # stops counting (false P1 alerts on 11fl and 11fn while bureau's proof
    # was already on the lot). `mark_started` writes nothing when the lot
    # already has a measured start or is not assigned to `actor`.
    from ... import estimates, storage
    try:
        storage.of(db).work.mark_started(
            actor, [int(lot_id)],
            estimates.START_NOTE + "staging inventory proof signed by %s" % actor)
    except DbError:
        pass  # the proof is written; a missing start mark only costs an alert
    return dict(written, lot=lot_id, evidence=evidence, targets=targets)


def _event_evidence(row):
    evidence = row.get("evidence")
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return None
    return evidence if isinstance(evidence, dict) else None


def _inventory_event(row, project_name, version):
    """(kind, evidence, actor) of a well-formed inventory journal event, else None."""
    evidence = _event_evidence(row)
    if not evidence:
        return None
    if (evidence.get("schema") != INVENTORY_SCHEMA
            or evidence.get("project") != project_name
            or evidence.get("version") != version
            or evidence.get("kind") not in ("request", "inventory")):
        return None
    actor = str(row.get("actor") or "")
    if not actor or evidence.get("actor") != actor:
        return None
    return str(evidence["kind"]), evidence, actor


def _event_moment(row):
    try:
        return float(row.get("created_ts"))
    except (TypeError, ValueError):
        return None


def _same_moment(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
        return False
    return abs(float(left) - float(right)) <= 1e-6


def _validated_inventory_targets(evidence):
    targets = evidence.get("targets")
    if not isinstance(targets, dict) or set(targets) != set(STAGING_DATABASES):
        raise rc.ReleaseError(
            "staging inventory proof must declare both staging targets %s explicitly"
            % ", ".join(sorted(STAGING_DATABASES)))
    normalized = {}
    rows = {}
    for target in sorted(STAGING_DATABASES):
        entry = targets[target]
        if not isinstance(entry, dict):
            raise rc.ReleaseError(
                "staging inventory proof target %s is malformed" % target)
        if entry.get("complete") is not True:
            raise rc.ReleaseError(
                "staging inventory proof target %s is not marked complete" % target)
        if entry.get("project_ref") != STAGING_DATABASES[target]:
            raise rc.ReleaseError(
                "staging inventory proof target %s identifies project_ref %r, "
                "not the staging project %s"
                % (target, entry.get("project_ref"), STAGING_DATABASES[target]))
        try:
            clean = _clean_ledger_rows(entry.get("rows"), target)
        except rc.ReleaseError as exc:
            raise rc.ReleaseError(
                "staging inventory proof target %s rows unreadable: %s"
                % (target, exc)) from exc
        normalized[target] = {"project_ref": STAGING_DATABASES[target],
                              "complete": True, "rows": clean}
        rows[target] = clean
    digest = evidence.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise rc.ReleaseError(
            "staging inventory proof digest missing or malformed")
    if digest != _inventory_digest(normalized):
        raise rc.ReleaseError(
            "staging inventory proof digest does not match its rows")
    return rows, digest


def _preflight_lot_events(db, project, version):
    from ... import work
    lot = work.open_with_source(db, preflight_source(project.name, version))
    if lot is None:
        return None, []
    lot_id = int(lot["id"])
    return lot_id, work.events_noted(db, lot_id, INVENTORY_PREFIX)


def _proof_metadata(proof):
    return {key: proof[key] for key in (
        "schema", "project", "version", "sha", "cutoff_at", "request_event",
        "snapshot_event", "requested_at", "taken_at", "targets", "digest")
        if key in proof}


def _latest_inventory_request(project, version, events):
    """The latest well-formed cutoff request on the preflight journal (#11044)."""
    from ... import work
    requests = []
    for row in events or ():
        parsed = _inventory_event(row, project.name, version)
        if not parsed:
            continue
        kind, evidence, actor = parsed
        if kind != "request" or actor != work.SYSTEM_SENDER:
            continue
        requests.append((int(row.get("id") or 0), row, evidence))
    if not requests:
        return None
    return max(requests, key=lambda item: item[0])


def _proof_from_events(project, pending, events, *, now):
    """The valid complete inventory proof of `pending` on these events, or None.

    A proof is bound to the latest request for this exact candidate and cutoff;
    the latest proof attempt of the authorized staging agent is the snapshot.
    An authorized attempt that is unreadable, incomplete, stale or superseded
    by a later request raises `ReleaseError` so the cutoff refuses before any
    tag. A proof from another author is never trusted.
    """
    from ... import work
    version = pending["version"]
    expected = _handoff_expected(project, pending)
    if not expected:
        raise rc.ReleaseError("no staging handoff agent for %s %s"
                              % (project.name, version))
    events = sorted(events or (), key=lambda row: int(row.get("id") or 0))
    request = _latest_inventory_request(project, version, events)
    if request is None:
        return None
    request_id, request_row, request_evidence = request
    if (request_evidence.get("sha") != pending["sha"]
            or not _same_moment(request_evidence.get("cutoff_at"),
                                pending["cutoff_at"])):
        # The latest request serves another candidate/cutoff; the caller
        # writes this cutoff's own request before waiting for its proof.
        return None
    request_ts = _event_moment(request_row)
    if request_ts is None:
        raise rc.ReleaseError("staging inventory request event has no timestamp")
    # Every event of the staging agent under the reserved prefix is an answer
    # attempt: an unreadable one is a refusal, never silently ignored.
    attempts = [row for row in events
                if str(row.get("actor") or "") == expected]
    if not attempts:
        return None
    after = [row for row in attempts if int(row.get("id") or 0) > request_id]
    if not after:
        raise rc.ReleaseError(
            "staging inventory proof (event #%d) predates its request (stale)"
            % int(attempts[-1].get("id") or 0))
    snapshot_row = after[-1]
    snapshot_id = int(snapshot_row.get("id") or 0)
    parsed = _inventory_event(snapshot_row, project.name, version)
    if not parsed or parsed[0] != "inventory":
        raise rc.ReleaseError(
            "staging inventory proof (event #%d) is unreadable" % snapshot_id)
    _kind, evidence, _actor = parsed
    if int(evidence.get("request_event") or 0) != request_id:
        raise rc.ReleaseError(
            "staging inventory proof (event #%d) answers request #%s, not the "
            "cutoff's request #%d"
            % (snapshot_id, evidence.get("request_event"), request_id))
    if evidence.get("sha") != pending["sha"]:
        raise rc.ReleaseError(
            "staging inventory proof (event #%d) names candidate %s, not %s"
            % (snapshot_id, str(evidence.get("sha") or "?")[:12],
               pending["sha"][:12]))
    if not _same_moment(evidence.get("cutoff_at"), pending["cutoff_at"]):
        raise rc.ReleaseError(
            "staging inventory proof (event #%d) names another cutoff than %s"
            % (snapshot_id, pending.get("label") or pending["cutoff_at"]))
    rows, digest = _validated_inventory_targets(evidence)
    taken = _event_moment(snapshot_row)
    if taken is None:
        raise rc.ReleaseError("staging inventory proof event has no timestamp")
    if taken + 1e-6 < request_ts:
        raise rc.ReleaseError("staging inventory proof predates its request (stale)")
    if now is not None:
        if taken - float(now) > INVENTORY_CLOCK_SKEW_S:
            raise rc.ReleaseError("staging inventory proof is dated in the future")
        if float(now) - taken > INVENTORY_MAX_AGE_S:
            raise rc.ReleaseError(
                "staging inventory proof is stale: read %.0f s before the tag "
                "(max %.0f s)" % (float(now) - taken, INVENTORY_MAX_AGE_S))
    later = []
    for row in events:
        row_id = int(row.get("id") or 0)
        if row_id <= snapshot_id:
            continue
        actor = str(row.get("actor") or "")
        if actor == expected:
            later.append(row_id)
            continue
        parsed_other = _inventory_event(row, project.name, version)
        if (actor == work.SYSTEM_SENDER and parsed_other
                and parsed_other[0] == "request"):
            later.append(row_id)
    if later:
        raise rc.ReleaseError(
            "staging inventory proof (event #%d) is superseded by a later "
            "preflight event #%d" % (snapshot_id, max(later)))
    return {
        "schema": INVENTORY_SCHEMA, "project": project.name, "version": version,
        "sha": pending["sha"], "cutoff_at": float(pending["cutoff_at"]),
        "request_event": request_id, "snapshot_event": snapshot_id,
        "requested_at": request_ts, "taken_at": taken,
        "targets": {target: STAGING_DATABASES[target]
                    for target in sorted(STAGING_DATABASES)},
        "digest": digest, "rows": rows}


def read_inventory_proof(project, pending, *, db, now=None):
    """The cutoff's validated complete inventory proof, or None if not yet written."""
    from ... import work
    from ...db import DbError
    if db is None:
        raise rc.ReleaseError("staging inventory proof requires the journal database")
    try:
        _lot, events = _preflight_lot_events(db, project, pending["version"])
    except (DbError, work.WorkError) as exc:
        raise rc.TransientReleaseError(
            "staging preflight journal unreadable: %s" % exc) from exc
    return _proof_from_events(project, pending, events, now=now)


def complete_inventory_requirements(project, sha, inventory_rows):
    """Candidate migrations absent from a complete staging inventory (#11044).

    `inventory_rows` maps each staging target to its ledger rows (version,
    name, checksum). A candidate version already applied with another name or
    checksum is a divergence refused before tag, never silently skipped.
    """
    candidates = candidate_migration_requirements(project, sha)
    required = {}
    for target in candidates:
        ledger = {row["version"]: row
                  for row in (inventory_rows.get(target) or ())}
        pending = []
        for row in candidates[target]:
            applied = ledger.get(row["version"])
            if applied is None:
                pending.append(row)
                continue
            if (applied.get("name") != row["name"]
                    or applied.get("checksum") != row["checksum"]):
                raise rc.ReleaseError(
                    "staging migration ledger divergence on %s: version %s is "
                    "applied as %s (%s…), candidate has %s (%s…)"
                    % (target, row["version"], applied.get("name"),
                       str(applied.get("checksum") or "")[:12], row["name"],
                       row["checksum"][:12]))
        if pending:
            required[target] = pending
    return required


def _required_from_payload(migrations):
    """Group the stored pending migration rows by target, or None if malformed."""
    if not isinstance(migrations, list):
        return None
    required = {}
    seen = set()
    for row in migrations:
        if not isinstance(row, dict):
            return None
        target = row.get("target")
        version = row.get("version")
        name = row.get("name")
        checksum = row.get("checksum")
        if (target not in STAGING_DATABASES or isinstance(version, bool)
                or not isinstance(version, int)
                or not isinstance(name, str) or not isinstance(checksum, str)):
            return None
        key = (target, version)
        if key in seen:
            return None
        seen.add(key)
        required.setdefault(target, []).append(
            {"version": version, "name": name, "checksum": checksum})
    return required


def _preflight_valid(project, pending, stored, *, handoff_mode, now=None,
                     enforce_freshness=False):
    """Whether the stored preflight payload is this candidate's complete guard."""
    if not isinstance(stored, dict) or stored.get("staging_migration_guard") is not True:
        return False
    if stored.get("migration_sha") != pending.get("sha"):
        return False
    if _required_from_payload(stored.get("migrations")) is None:
        return False
    if not handoff_mode:
        return stored.get("migration_inventory") == INVENTORY_LEDGER
    if stored.get("migration_inventory") != INVENTORY_PROOF:
        return False
    proof = stored.get("inventory_proof")
    if not isinstance(proof, dict):
        return False
    if (proof.get("schema") != INVENTORY_SCHEMA
            or proof.get("project") != project.name
            or proof.get("version") != pending.get("version")):
        return False
    if not _same_moment(proof.get("cutoff_at"), pending.get("cutoff_at")):
        return False
    sha = proof.get("sha")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return False
    expected_sha = pending.get("inventory_proof_sha") or pending.get("sha")
    if sha != expected_sha:
        return False
    request_event = proof.get("request_event")
    snapshot_event = proof.get("snapshot_event")
    for value in (request_event, snapshot_event):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return False
    if snapshot_event <= request_event:
        return False
    taken = proof.get("taken_at")
    if isinstance(taken, bool) or not isinstance(taken, (int, float)):
        return False
    targets = proof.get("targets")
    if (not isinstance(targets, dict)
            or set(targets) != set(STAGING_DATABASES)
            or any(targets[target] != STAGING_DATABASES[target]
                   for target in STAGING_DATABASES)):
        return False
    digest = proof.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    if enforce_freshness and now is not None:
        if float(now) - float(taken) > INVENTORY_MAX_AGE_S:
            return False
        if float(taken) - float(now) > INVENTORY_CLOCK_SKEW_S:
            return False
    return True


def _inventory_request_body(project, pending, lot_id, request_id):
    expected = _handoff_expected(project, pending)
    command = ("ameesh release inventory --project %s --version %s --sha %s"
               % (project.name, pending["version"], pending["sha"]))
    return (
        "Nexlink %s : inventaire staging complet requis avant le tag de %s "
        "(coupure %s, lot de préflight #%d, demande #%d).\n"
        "Depuis la session de %s : lire les journaux staging hub et content "
        "(lecture seule, sans modifier le staging) puis enregistrer la preuve "
        "complète :\n%s\n"
        "La preuve doit lier le projet, les identifiants des deux cibles, le SHA "
        "candidat et la coupure ; elle n'est valable que %d min après sa lecture "
        "et aucune migration staging ne doit changer entre la lecture et le tag. "
        "Sans preuve fraîche et complète, la coupure refuse de taguer."
        % (pending["version"], str(pending["sha"])[:12],
           pending.get("label") or "?", lot_id, request_id, expected,
           command, int(INVENTORY_MAX_AGE_S // 60)))


def _notice_targets(cfg, db, project, also=None):
    """#11488 B: recipients a report to `project` serves, in send order.

    Mirrors `release_cutoff.send_report`: the project's report recipients
    (configured recipient and pilot), then the staging-handoff copy that
    `_announce` adds when it is called without an explicit `also`."""
    if also is None:
        also = (getattr(project, "staging_handoff", "") or "",)
    names = [name for name in rc.report_recipients(cfg, db, project) if name]
    names += [name for name in also if name]
    return list(dict.fromkeys(names))


def _notice_missing(slot, kind, key, targets):
    """#11488: recipients of this notice state still missing a delivery.

    Each cutoff builds a fresh pending, so a per-pending flag re-sent the
    same notice at every cutoff while nothing had changed: the slot keeps,
    per `kind`, the (release, state) key of the last notice and who got it.
    A new (release, state) key targets every recipient. A partially
    delivered notice keeps only the recipients still missing, so a retry
    serves them without repeating the message to those already served; a
    legacy scalar key equal to this key counts as fully delivered."""
    state = ((slot or {}).get("notices") or {}).get(kind)
    if isinstance(state, dict):
        if state.get("key") != key:
            return list(targets)
        done = set(state.get("delivered") or ())
        return [name for name in targets if name not in done]
    if state == key:
        return []
    return list(targets)


def _notice_recorded(slot, kind, key, targets, sent, delivery):
    """#11488 B: keep per-recipient delivery for this notice state."""
    if slot is None:
        return
    state = (slot.get("notices") or {}).get(kind)
    done = set()
    if isinstance(state, dict) and state.get("key") == key:
        done = set(state.get("delivered") or ())
    if isinstance(delivery, dict):
        done.update(name for name in sent if delivery.get(name))
    slot.setdefault("notices", {})[kind] = {
        "key": key, "delivered": [name for name in targets if name in done]}


def acquire_inventory_proof(cfg, db, project, pending, *, now, save, slot=None):
    """Request or read the cutoff's complete staging inventory proof (#11044).

    Returns {"waiting": True} while the staging agent has not produced a valid
    proof (the request is durable on the preflight lot and announced to it),
    else {"proof": <validated snapshot with rows>}. An unreadable, incomplete
    or stale proof raises `ReleaseError` so no tag is published.
    """
    from ... import work
    from ...db import DbError
    if db is None:
        raise rc.ReleaseError(
            "staging inventory proof requires the journal database")
    expected = _handoff_expected(project, pending)
    if not expected:
        raise rc.ReleaseError(
            "no staging handoff agent for the staging inventory proof of %s %s"
            % (project.name, pending["version"]))
    try:
        lot_id, events = _preflight_lot_events(db, project, pending["version"])
    except (DbError, work.WorkError) as exc:
        raise rc.TransientReleaseError(
            "staging preflight journal unreadable: %s" % exc) from exc
    proof = _proof_from_events(project, pending, events, now=now)
    if proof is not None:
        pending["preflight_lot"] = int(lot_id)
        pending["inventory_proof_sha"] = proof["sha"]
        if isinstance(pending.get("inventory_request"), dict):
            pending["inventory_request"]["proof_event"] = int(proof["snapshot_event"])
        save()
        return {"proof": proof}
    latest = _latest_inventory_request(project, pending["version"], events)
    request_row = None
    if latest is not None:
        _request_id, candidate_row, request_evidence = latest
        if (request_evidence.get("sha") == pending["sha"]
                and _same_moment(request_evidence.get("cutoff_at"),
                                 pending["cutoff_at"])):
            request_row = candidate_row
    state = pending.get("inventory_request")
    if (request_row is None or not isinstance(state, dict)
            or state.get("event") != int(request_row.get("id") or 0)
            or state.get("sha") != pending["sha"]
            or state.get("lot") != lot_id):
        if request_row is not None:
            pending["inventory_request"] = state = {
                "event": int(request_row["id"]), "lot": int(lot_id),
                "version": pending["version"], "sha": pending["sha"],
                "cutoff_at": float(pending["cutoff_at"]),
                "requested_at": _event_moment(request_row) or float(now),
                "reported": False, "overdue_at": None}
        else:
            if lot_id is None:
                try:
                    lot_id = open_preflight_lot(db, project, pending)
                except DbError as exc:
                    raise rc.TransientReleaseError(
                        "staging preflight journal unreadable: %s" % exc) from exc
                except work.WorkError as exc:
                    raise rc.ReleaseError(
                        "staging preflight journal unavailable: %s" % exc) from exc
            try:
                created = write_inventory_request(db, project, pending,
                                                  lot_id=lot_id)
            except DbError as exc:
                raise rc.TransientReleaseError(
                    "staging preflight journal unreadable: %s" % exc) from exc
            pending["inventory_request"] = state = {
                "event": int(created["id"]), "lot": int(lot_id),
                "version": pending["version"], "sha": pending["sha"],
                "cutoff_at": float(pending["cutoff_at"]),
                "requested_at": float(created.get("created_ts") or now),
                "reported": False, "overdue_at": None}
        pending["preflight_lot"] = int(lot_id)
        save()
    elif pending.get("preflight_lot") != lot_id:
        pending["preflight_lot"] = int(lot_id)
        save()
    # #11488 B cx2: per-recipient delivery, kept in the slot across cutoffs
    # (in the request itself without a slot); a partial delivery retries only
    # the recipients still missing, never those already served.
    notice = [pending["version"], pending["sha"]]
    ledger = slot if slot is not None else state
    targets = _notice_targets(cfg, db, project, also=(expected,))
    missing = _notice_missing(ledger, "waiting-inventory", notice, targets)
    if missing:
        delivery = _announce(
            cfg, db, project,
            _inventory_request_body(project, pending, int(lot_id),
                                    int(state["event"])),
            dict(pending, result="waiting-inventory", inventory_request=state),
            urgent=False, info=True, also=(expected,),
            only=missing if missing != targets else None)
        _notice_recorded(ledger, "waiting-inventory", notice, targets, missing,
                         delivery)
        missing = _notice_missing(ledger, "waiting-inventory", notice, targets)
        save()
    if expected not in missing and not state.get("reported"):
        state["reported"] = True
        save()
    if (float(now) >= float(state.get("requested_at") or 0) + INVENTORY_TIMEOUT_S
            and not state.get("overdue_at")):
        state["overdue_at"] = float(now)
        save()
        _announce(
            cfg, db, project,
            "Nexlink %s : preuve d'inventaire staging toujours absente après %d "
            "min (demande #%d, lot #%d, SHA %s). Commande : ameesh release "
            "inventory --project %s --version %s --sha %s"
            % (pending["version"], int(INVENTORY_TIMEOUT_S // 60),
               int(state["event"]), int(lot_id), str(pending["sha"])[:12],
               project.name, pending["version"], pending["sha"]),
            dict(pending, result="inventory-overdue"), urgent=True)
    return {"waiting": True}


def _ledger_query(project, target, sql):
    """Read-only query to the literal staging project, no caller-selected URL."""
    token = os.environ.get("SUPABASE_ACCESS_TOKEN", "")
    if not token:
        try:
            with open(os.path.join(project.repo, ".env"), encoding="utf-8") as stream:
                for line in stream:
                    if line.startswith("SUPABASE_ACCESS_TOKEN="):
                        token = line.split("=", 1)[1].strip().strip("\"'")
                        break
        except FileNotFoundError:
            pass
    if not token:
        raise rc.ReleaseError("staging migration ledger credential unavailable; API dispatch refused")
    request = urllib.request.Request(
        "https://api.supabase.com/v1/projects/" + STAGING_DATABASES[target] + "/database/query",
        data=json.dumps({"query": sql}).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except (OSError, ValueError) as exc:
        raise rc.ReleaseError("staging migration ledger unreadable; API dispatch refused") from exc


def migration_rows(project, target, required):
    if not required:
        return []
    sql = ("select version,name,applied_by,checksum,applied_at from public.schema_migrations "
           "where version in (%s)" % ",".join(str(row["version"]) for row in required))
    return _ledger_query(project, target, sql)


def ledger_versions(project, target):
    """Versions applied on the live staging ledger (proof without handoff)."""
    rows = _ledger_query(project, target,
                         "select version from public.schema_migrations")
    if not isinstance(rows, list):
        raise rc.ReleaseError("staging migration ledger malformed: " + target)
    versions = set()
    for row in rows:
        if not isinstance(row, dict):
            raise rc.ReleaseError("staging migration ledger malformed: " + target)
        try:
            versions.add(int(row.get("version")))
        except (TypeError, ValueError) as exc:
            raise rc.ReleaseError(
                "staging migration ledger malformed: " + target) from exc
    return versions


def live_pending_requirements(project, sha):
    """Candidate migrations not on the live staging ledger, per target.

    Without ``staging_handoff`` the release host reads the staging ledger
    itself: that ledger, not the pinned ``main``, proves which candidate
    migrations are pending (#11044).
    """
    candidates = candidate_migration_requirements(project, sha)
    required = {}
    for target in candidates:
        applied = ledger_versions(project, target)
        pending = [row for row in candidates[target]
                   if row["version"] not in applied]
        if pending:
            required[target] = pending
    return required


def migration_gate(cfg, project, pending):
    evidence = {}
    for target, requirements in migration_requirements(
            project, pending["sha"], pending["main"]).items():
        rows = migration_rows(project, target, requirements)
        if not isinstance(rows, list):
            raise rc.ReleaseError("staging migration ledger malformed: " + target)
        confirmed = []
        for required in requirements:
            matching = [row for row in rows if isinstance(row, dict)
                        and str(row.get("version")) == str(required["version"])]
            if len(matching) != 1:
                raise rc.ReleaseError("staging migration attestation missing: %s on %s" %
                                      (required["name"], target))
            row = matching[0]
            if (row.get("name") != required["name"]
                    or row.get("checksum") != required["checksum"]
                    or not row.get("applied_by") or not row.get("applied_at")):
                raise rc.ReleaseError("staging migration attestation differs: %s on %s" %
                                      (required["name"], target))
            confirmed.append(dict(row, project_ref=STAGING_DATABASES[target]))
        evidence[target] = confirmed
    return evidence


def pr_url(project, slug, head):
    """The URL of the release PR on `main` for `head`, else None (#8358).

    Used before opening, and again as the reconciliation of a `pr create`
    whose 5xx left the creation ambiguous: a created PR is returned, never
    opened twice.
    """
    rows = json.loads(gh(project, ["pr", "list", "-R", slug, "--head", head,
                                  "--base", "main", "--state", "all", "--json", "url"]))
    if not isinstance(rows, list):
        raise rc.TransientReleaseError("Nexlink PR list unreadable")
    for row in rows:
        url = str(row.get("url") or "").strip() if isinstance(row, dict) else ""
        if url:
            return url
    return None


def publish(project, pending):
    sha, tag = pending["sha"], pending["tag"]
    ensure_ref(project, "refs/heads/release/" + pending["version"], sha)
    # #6020: lightweight, like the existing release-11ac … release-11as
    # (orchestrator, 06/11). `remote_tag` reads the peeled commit either way.
    remote = rc.remote_tag(project.repo, project.remote, tag)
    if remote and remote != sha:
        raise rc.ReleaseError("Nexlink release tag already points elsewhere")
    if not remote:
        local = rc._git(project.repo, "rev-parse", "--verify", "refs/tags/" + tag)
        if local.returncode == 0:
            if rc.commit_of(project.repo, tag) != sha:
                raise rc.ReleaseError("Nexlink local tag differs from frozen candidate")
        else:
            rc._git(project.repo, "tag", tag, sha, check=True)
        rc._git(project.repo, "push", project.remote, "refs/tags/" + tag, check=True)
    slug = rc.github_slug(project)
    head = "release/" + pending["version"]
    existing = pr_url(project, slug, head)
    if existing:
        return existing
    return gh(project, ["pr", "create", "-R", slug, "--head", head, "--base", "main",
                        "--title", "Nexlink " + pending["version"], "--body",
                        "Frozen final tree: %s. Staging only; production requires owner go."
                        % sha],
              reconcile=lambda: pr_url(project, slug, head)).strip()

# #6020: staging handed to the bureau (`staging_handoff`). The cutoff runs
# the final-tree CI, tags and reports, then opens one attestation lot
# reserved to that agent (decision of the pilot, 06/11 03:50Z: no table, no
# migration). The bureau applies the migrations, dispatches STAGING_WORKFLOWS
# on release/<v>, then attests with `ameesh release attest`, which writes a
# note under a reserved prefix: `work.note` refuses it, so its journal author
# is the session's bound identity, never an `--actor`. The release host
# reads it, checks each run on GitHub and the migrations against its own Git
# delta, and never reads a staging credential.
_SHA = re.compile(r"^[0-9a-f]{40}$")


def validate_project(name, entry, target):
    """The closed project shape of the Nexlink release model (#7663)."""
    if name != "nexlink" or target != "develop" or "staging" in entry:
        raise rc.ReleaseError("nexlink model requires project nexlink, target develop, "
                              "and its closed staging workflow list (no staging script)")


def child_credentials(project):
    """Credentials needed by this model's guarded child.

    A handoff project leaves the staging credentials with its recipient: the
    release child itself only reads the migration ledger."""
    if getattr(project, "staging_handoff", ""):
        return frozenset()
    return CHILD_CREDENTIALS


def handoff_source(project_name, version):
    """The `source` of the attestation lot of one cutoff."""
    return "release-handoff:%s:%s" % (project_name, version)


def parse_runs(texts):
    """`WORKFLOW=RUN_ID`, exactly one per staging workflow."""
    runs = {}
    for text in texts or ():
        workflow, _, run_id = str(text).partition("=")
        if workflow not in STAGING_WORKFLOWS or not run_id.isdigit() or workflow in runs:
            raise rc.ReleaseError("--run WORKFLOW=RUN_ID expected once for each of %s"
                                  % ", ".join(STAGING_WORKFLOWS))
        runs[workflow] = int(run_id)
    if set(runs) != set(STAGING_WORKFLOWS):
        raise rc.ReleaseError("one run per staging workflow is required: %s"
                              % ", ".join(STAGING_WORKFLOWS))
    return runs


def parse_migrations(texts):
    """`TARGET:VERSION:CHECKSUM`, TARGET among the staging databases.

    #6039: a version alone does not prove the content applied. The bureau
    attests the SHA256 of each migration file of the frozen delta, and the
    release host compares it with its own `migration_requirements`."""
    rows = set()
    for text in texts or ():
        parts = str(text).split(":")
        expected = ("--migration TARGET:VERSION:CHECKSUM expected, TARGET in %s"
                    % ", ".join(sorted(STAGING_DATABASES)))
        if len(parts) != 3:
            raise rc.ReleaseError(expected)
        target, version, checksum = parts
        if (target not in STAGING_DATABASES or not version.isdigit()
                or not re.fullmatch(r"[0-9a-f]{64}", checksum)):
            raise rc.ReleaseError(expected)
        rows.add((target, int(version), checksum))
    return [{"target": target, "version": version, "checksum": checksum}
            for target, version, checksum in sorted(rows)]


def attestation_text(project_name, version, *, sha, runs, migrations):
    return "%s%s:%s %s" % (ATTEST_PREFIX, project_name, version, json.dumps(
        {"sha": sha, "runs": runs, "migrations": migrations}, sort_keys=True,
        separators=(",", ":")))


def skip_text(project_name, version, reason):
    return "%s%s:%s %s" % (SKIP_PREFIX, project_name, version,
                           " ".join(str(reason or "").split())[:300])


def read_decision(project_name, version, note):
    """("attested", data) | ("skipped", reason) | None for another note.

    A malformed attestation of this version is ("malformed", why)."""
    for prefix, kind in ((ATTEST_PREFIX, "attested"), (SKIP_PREFIX, "skipped")):
        head = "%s%s:%s " % (prefix, project_name, version)
        if not (note or "").startswith(head):
            continue
        rest = note[len(head):]
        if kind == "skipped":
            return kind, rest
        try:
            data = json.loads(rest)
            if not isinstance(data, dict) or not _SHA.fullmatch(str(data.get("sha"))):
                raise ValueError("no attested commit")
            parse_runs("%s=%s" % item for item in (data.get("runs") or {}).items())
            parse_migrations("%s:%s:%s" % (row["target"], row["version"],
                                           row.get("checksum") or "")
                             for row in data.get("migrations") or ())
        except (ValueError, rc.ReleaseError, AttributeError, KeyError, TypeError) as exc:
            return "malformed", str(exc) or "malformed attestation"
        return kind, data
    return None


def open_handoff_lot(db, project, pending):
    """The cutoff's attestation lot, created once, reserved to the bureau.

    Written through storage, like the split lot (#3256 A): the reservation
    is the release configuration's (`staging_handoff`), not a session's
    gesture. The advisory lock and the source make a retry find it again."""
    from ... import storage, work
    source = handoff_source(project.name, pending["version"])
    assignee, executor = _handoff_holder(db, project.staging_handoff)
    handoff = pending["handoff"]
    deadline = datetime.datetime.fromtimestamp(float(handoff["deadline"]),
                                               datetime.timezone.utc)
    with db.transaction() as tx:
        tx.query("SELECT pg_advisory_xact_lock(hashtextextended(lower(%s), 0))", (source,))
        existing = work.open_with_source(tx, source)
        if existing is not None:
            return int(existing["id"])
        created = storage.of(tx).work.add(
            type="evolution", source=source, app=project.name,
            title="staging %s %s : attestation (échéance %s)" % (
                project.name, pending["version"], deadline.strftime("%d/%m %H:%MZ")),
            body=handoff["instructions"], issue_ref=None, workstream=None,
            assignee=assignee, budget_usd=None, priority=1,
            actor=work.SYSTEM_SENDER,
            note="created by the %s cutoff %s; %s" % (
                project.name, pending["version"],
                "assigned to %s" % assignee if assignee
                else "reserved to external executor %s" % executor),
            external_executor=executor, footprint=[])
    return int(created["id"])


#: #6020 (B1 cx3): the structured proof of a decision note, written only by
#: `write_decision`; no free-text journal write (`work move --note` …) fills
#: `evidence`, like the review floor (#3183).
DECISION_SCHEMA = "ameesh-release-handoff/1"


def write_decision(db, project_name, version, kind, text, actor):
    """Write a decision note, with its proof, on the open attestation lot."""
    from ... import work, work_lifecycle
    item = work.open_with_source(db, handoff_source(project_name, version))
    if item is None:
        raise rc.ReleaseError("no open attestation lot for %s %s" % (project_name, version))
    evidence = {"schema": DECISION_SCHEMA, "kind": kind, "project": project_name,
                "version": version, "actor": actor}
    with db.transaction() as tx:
        tx.execute("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                   (int(item["id"]),))
        tx.execute("INSERT INTO work_item_events (work_item_id, state, note, actor, evidence)"
                   " VALUES (%s, %s, %s, %s, %s::jsonb)",
                   (int(item["id"]), work_lifecycle.phase(item), text, actor,
                    json.dumps(evidence)))
        tx.execute("UPDATE work_items SET updated_at = now() WHERE id = %s",
                   (int(item["id"]),))
    return int(item["id"])


def decision_authentic(row, project_name, version, kind):
    """The note carries the proof `write_decision` wrote, for its own author."""
    evidence = row.get("evidence")
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return False
    return (isinstance(evidence, dict) and evidence.get("schema") == DECISION_SCHEMA
            and evidence.get("kind") == kind and evidence.get("project") == project_name
            and evidence.get("version") == version
            and evidence.get("actor") == (row.get("actor") or "") and bool(row.get("actor")))


def attested_versions(project, db, versions):
    """#11406: the cutoffs of `versions` ({version: commit}) released on an
    authentic staging attestation of that exact commit.

    Released is the close note `_close` wrote on the attestation lot; the
    attestation is the `write_decision` note of that lot, for the same commit.
    A retagged version (other commit) or an unverified note is never
    attested. Returns [{version, sha, lot, event, actor, runs, migrations,
    attested_ts}]."""
    from ... import work
    out = []
    for version, sha in sorted(versions.items()):
        for item in work.with_source(db, handoff_source(project.name, version), limit=5):
            if str(item.get("state") or "") != "closed":
                continue
            lot = int(item["id"])
            released = "Nexlink %s : released" % version
            if not any(released in str(row.get("note") or "")
                       for row in work.events_noted(db, lot, "done")):
                continue
            proof = None
            for row in work.events_noted(db, lot, ATTEST_PREFIX):
                decision = read_decision(project.name, version, row.get("note"))
                if (decision is None or decision[0] != "attested"
                        or decision[1].get("sha") != sha
                        or not decision_authentic(row, project.name, version, "attested")):
                    continue
                proof = dict(version=version, sha=sha, lot=lot, event=int(row["id"]),
                             actor=str(row.get("actor") or ""),
                             runs=dict(decision[1].get("runs") or {}),
                             migrations=list(decision[1].get("migrations") or ()),
                             attested_ts=_event_moment(row))
            if proof is not None:
                out.append(proof)
                break
    return out


def verify_attestation(project, pending, data, *, cfg=None, db=None, attested_at=None):
    """("ok", evidence) | ("wait", why) | ("reject", why), without credential.

    The migrations due are the pending staging inventory proven before the tag
    from a complete inventory snapshot (#11044); an old delta attestation is
    never an initial proof, and a candidate whose stored preflight carries no
    complete inventory proof is refused.
    """
    sha, version = pending["sha"], pending["version"]
    if data["sha"] != sha:
        return "reject", "attested commit %s is not the frozen candidate %s" % (
            data["sha"][:12], sha[:12])
    stored = pending.get("handoff_preflight")
    if not _preflight_valid(project, pending, stored, handoff_mode=True):
        return "reject", ("no verified complete staging inventory proof for %s %s; "
                          "the cutoff must run its inventory preflight before "
                          "tagging" % (project.name, version))
    required = _required_from_payload(stored.get("migrations"))
    if required is None:
        return "reject", "staging inventory preflight payload unreadable"
    deferred = _required_from_payload(stored.get("deferred_migrations", []))
    if deferred is None:
        return "reject", "deferred staging inventory payload unreadable"
    candidates = candidate_migration_requirements(project, sha)
    for target, rows in list(required.items()) + list(deferred.items()):
        frozen = {row["version"]: row for row in candidates.get(target) or ()}
        for row in rows:
            match = frozen.get(row["version"])
            if (match is None or match.get("name") != row["name"]
                    or match.get("checksum") != row["checksum"]):
                return "reject", ("pending migration %s on %s is not the frozen "
                                  "candidate file" % (row["name"], target))
    post_proof = None
    if deferred:
        if (isinstance(attested_at, bool) or not isinstance(attested_at, (int, float))
                or not math.isfinite(attested_at)):
            return "reject", "attestation note has no valid timestamp"
        proof_pending = dict(pending, sha=pending.get("inventory_proof_sha") or sha)
        try:
            post_proof = read_inventory_proof(project, proof_pending, db=db, now=attested_at)
        except rc.ReleaseError as exc:
            detail = str(exc)
            if detail.startswith("staging inventory proof is stale:"):
                # Its age changes on every pass; a stable cause avoids waking
                # the pilot repeatedly until a new inventory is supplied.
                detail = "staging inventory proof is stale; a fresh inventory is required"
            return "wait", "ALERT: post-staging inventory proof unavailable: %s" % detail
        initial = stored.get("inventory_proof") or {}
        handoff = pending.get("handoff") or {}
        if (not post_proof or post_proof.get("snapshot_event", 0) <= initial.get("snapshot_event", 0)
                or post_proof.get("taken_at", 0) <= handoff.get("at", float("inf"))
                or post_proof.get("taken_at", float("inf")) > attested_at):
            return "wait", "ALERT: a fresh inventory proof after staging handoff is required"
        for target, rows in deferred.items():
            applied = {item["version"] for item in post_proof["rows"][target]}
            for row in rows:
                if row["version"] in applied:
                    return "reject", ("ALERT: deferred migration %s appeared on staging %s"
                                      % (row["name"], target))
        for target, rows in required.items():
            applied = {item["version"]: item for item in post_proof["rows"][target]}
            for row in rows:
                actual = applied.get(row["version"])
                if (not actual or actual.get("name") != row["name"]
                        or actual.get("checksum") != row["checksum"]):
                    return "wait", "ALERT: post-staging inventory does not prove %s on %s" % (row["name"], target)
    attested = {(row["target"], int(row["version"])): row.get("checksum") or ""
                for row in data.get("migrations") or ()}
    for target, rows in required.items():
        for row in rows:
            checksum = attested.get((target, row["version"]))
            if checksum is None:
                return "reject", "migration %s on %s not attested" % (row["name"], target)
            if checksum != row["checksum"]:
                return "reject", ("migration %s on %s: attested content differs from the "
                                  "frozen file (checksum %s…, expected %s…)"
                                  % (row["name"], target, (checksum or "?")[:12],
                                     row["checksum"][:12]))
    slug = rc.github_slug(project)
    evidence = []
    for workflow in STAGING_WORKFLOWS:
        run_id = int(data["runs"][workflow])
        try:
            # B1 impl-03: the frozen workflow is the closed staging one.
            jobs = staging_jobs(project, sha, workflow)
        except rc.TransientReleaseError:
            raise
        except (rc.ReleaseError, subprocess.CalledProcessError) as exc:
            return "reject", "%s at %s is not a staging workflow: %s" % (
                workflow, sha[:12], exc)
        try:
            run = json.loads(gh(project, ["api", "repos/%s/actions/runs/%d" % (slug, run_id)]))
            if not isinstance(run, dict):
                raise ValueError("not a run")
        except rc.TransientReleaseError as exc:
            if "404" in str(exc) or "Not Found" in str(exc):
                return "reject", "run %d (%s) not found" % (run_id, workflow)
            return "wait", "run %d (%s) unreadable: %s" % (run_id, workflow, exc)
        except ValueError:
            return "wait", "run %d (%s) unreadable" % (run_id, workflow)
        path = str(run.get("path") or "").split("@")[0]
        if (path != ".github/workflows/" + workflow or run.get("head_sha") != sha
                or run.get("head_branch") != "release/" + version
                or run.get("event") != "workflow_dispatch"):
            return "reject", "run %d is not %s dispatched on release/%s @ %s" % (
                run_id, workflow, version, sha[:12])
        if run.get("status") != "completed":
            return "wait", "run %d (%s) still %s" % (run_id, workflow, run.get("status"))
        if run.get("conclusion") != "success":
            return "reject", "run %d (%s) concluded %s" % (
                run_id, workflow, run.get("conclusion"))
        # B2 cx3: a green run with its deploy job skipped deployed nothing.
        try:
            listed = json.loads(gh(project, ["api", "repos/%s/actions/runs/%d/jobs?per_page=100"
                                             % (slug, run_id)])).get("jobs") or []
        except (rc.TransientReleaseError, ValueError, AttributeError) as exc:
            return "wait", "jobs of run %d (%s) unreadable: %s" % (run_id, workflow, exc)
        for name in jobs:
            done = [job for job in listed if isinstance(job, dict) and (
                job.get("name") == name or str(job.get("name") or "").startswith(name + " ("))]
            if not done or any(job.get("conclusion") != "success" for job in done):
                return "reject", "run %d (%s): deploy job %s did not succeed (%s)" % (
                    run_id, workflow, name, ", ".join(
                        str(job.get("conclusion")) for job in done) or "absent")
        evidence.append({"workflow": workflow, "id": run_id, "url": run.get("html_url"),
                         "jobs": jobs})
    result = {"runs": evidence, "migrations": data.get("migrations") or []}
    if post_proof:
        result["post_staging_inventory"] = _proof_metadata(post_proof)
        result["deferred_migrations"] = stored.get("deferred_migrations", [])
    return "ok", result


def _announce(cfg, db, project, body, report, *, urgent=True, also=None,
              info=False, also_info=False, only=None):
    if db is None:
        return {}
    recipients = (project.staging_handoff,) if also is None else tuple(also)
    extra = {"only": tuple(only)} if only is not None else {}
    return rc.send_report(cfg, db, project, body, report, urgent=urgent,
                          info=info, also=recipients, also_info=also_info, **extra)


def _handoff_delivered(delivery, recipient) -> bool:
    """#6039 N5: the bureau itself got the report, not merely "a send ran"."""
    return bool(recipient and isinstance(delivery, dict) and delivery.get(recipient))


def staging_migration_preflight(project, pending, required, *, cfg=None, db=None):
    """The applicator's blocking staging-migration guard before the tag (#11044).

    Calls the single guard shared with the applicator,
    `release_cutoff.staging_migration_guard` (which evaluates
    `staging_migrations.check_inventory` on the frozen candidate tree):
    declarations in `.ameesh/staging-migrations.json`, checksums, restores,
    trigger fields and signed owner decisions incl. `approved_sha256`. A
    refused migration raises `rc.ReleaseError` naming it and what is missing;
    a decision still pending is a refusal. `required` is the pending staging
    inventory (from the complete staging inventory proof, #11044), not only
    the delta from `main`; the live staging ledger is still read by the
    applicator.
    """
    if not required:
        return []
    paths = sorted({"supabase/migrations/" + row["name"] + ".sql"
                    for rows in required.values() for row in rows})
    report = rc.staging_migration_guard(
        project.name, project.repo, pending["sha"], paths, cfg=cfg, db=db,
        allow_deferrals=True)
    found = []
    for row in report.get("files") or []:
        if not isinstance(row, dict) or not row.get("path"):
            continue
        item = dict(path=row["path"], checksum=row.get("checksum", ""),
                    classification=row.get("classification", "unknown"),
                    reasons=list(row.get("reasons") or []), warning="")
        if row.get("warnings"):
            item["warnings"] = list(row["warnings"])
        if row.get("deferral") is not None:
            item["deferral"] = row["deferral"]
        found.append(item)
    return found


def _preflight_payload(required, classified, *, inventory=None, proof=None,
                       migration_sha=None):
    deferred = {row["path"]: row for row in classified if row.get("deferral")}
    if deferred and inventory != INVENTORY_PROOF:
        raise rc.ReleaseError("staging deferrals require the complete handoff inventory proof")
    pending_rows = [{"target": target, "version": row["version"],
                     "name": row["name"], "checksum": row["checksum"]}
                    for target, entries in sorted(required.items()) for row in entries]
    payload = {"migration_safety": classified,
               "migrations": [row for row in pending_rows
                              if "supabase/migrations/" + row["name"] + ".sql" not in deferred],
               "deferred_migrations": [dict(row, deferral=deferred[
                   "supabase/migrations/" + row["name"] + ".sql"]["deferral"])
                   for row in pending_rows
                   if "supabase/migrations/" + row["name"] + ".sql" in deferred],
               "staging_migration_guard": True}
    if inventory in (INVENTORY_PROOF, INVENTORY_LEDGER):
        payload["migration_inventory"] = inventory
    if isinstance(migration_sha, str) and _SHA.fullmatch(migration_sha):
        payload["migration_sha"] = migration_sha
    if inventory == INVENTORY_PROOF and isinstance(proof, dict):
        payload["inventory_proof"] = _proof_metadata(proof)
    return payload


def handoff_preflight(project, pending, *, cfg=None, db=None, proof=None,
                      now=None):
    """B1 dev3 / #11044: every check that can refuse a handoff, run before the tag.

    The frozen staging workflows (closed list, deploy jobs) and the pending
    staging migrations through the blocking staging guard; a refusal here
    leaves no tag, no handoff and no orphan cutoff. With `staging_handoff`,
    the pending inventory comes from the staging agent's complete inventory
    proof bound to this candidate and cutoff (never from a Git anchor or an
    old delta attestation). Without handoff, the live staging ledger is read.
    """
    for workflow in STAGING_WORKFLOWS:
        staging_jobs(project, pending["sha"], workflow)
    if _handoff_expected(project, pending):
        if proof is None:
            proof = read_inventory_proof(project, pending, db=db, now=now)
            if proof is None:
                raise rc.ReleaseError(
                    "no complete staging inventory proof for %s %s at %s; the "
                    "cutoff must request `ameesh release inventory` before tagging"
                    % (project.name, pending.get("version") or "?",
                       str(pending.get("sha") or "?")[:12]))
        if not isinstance(proof, dict):
            raise rc.ReleaseError(
                "staging inventory proof unreadable for %s %s"
                % (project.name, pending.get("version") or "?"))
        if (proof.get("schema") != INVENTORY_SCHEMA
                or proof.get("project") != project.name
                or proof.get("version") != pending.get("version")
                or proof.get("sha") != pending.get("sha")
                or not _same_moment(proof.get("cutoff_at"),
                                    pending.get("cutoff_at"))):
            raise rc.ReleaseError(
                "staging inventory proof does not bind %s %s candidate %s at "
                "cutoff %s" % (project.name, pending.get("version") or "?",
                               str(pending.get("sha") or "?")[:12],
                               pending.get("label") or pending.get("cutoff_at")))
        rows = proof.get("rows")
        if not isinstance(rows, dict):
            raise rc.ReleaseError("staging inventory proof has no target rows")
        required = complete_inventory_requirements(project, pending["sha"], rows)
        classified = staging_migration_preflight(project, pending, required,
                                                 cfg=cfg, db=db)
        return _preflight_payload(required, classified,
                                  inventory=INVENTORY_PROOF, proof=proof,
                                  migration_sha=pending["sha"])
    required = live_pending_requirements(project, pending["sha"])
    classified = staging_migration_preflight(project, pending, required,
                                             cfg=cfg, db=db)
    return _preflight_payload(required, classified, inventory=INVENTORY_LEDGER,
                              migration_sha=pending["sha"])


def _json_object(repo, rev, path):
    """The JSON object at `rev:path`, or a refusal naming the path."""
    proc = rc._git(repo, "show", "%s:%s" % (rev, path), check=True)
    try:
        value = json.loads(proc.stdout or "")
    except ValueError as exc:
        raise rc.ReleaseError("%s at %s is not JSON" % (path, rev[:12])) from exc
    if not isinstance(value, dict):
        raise rc.ReleaseError("%s at %s is not a JSON object" % (path, rev[:12]))
    return value


def _canonical(value):
    """#10213: canonical JSON text. Python equality says 1 == True, 0 == False
    and 1 == 1.0; JSON types must stay apart, so `true` turned into `1` is a
    change, not a version bump."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _desktop_version_bump(repo, old, sha):
    """Prove the desktop version pair changed only its version fields.

    `package.json` must keep every other field; `package-lock.json` must keep
    every other node, with its two root version fields (`version` and
    `packages[""].version`) moved to the same value. A dependency, a script,
    a nested package or a lock left behind would be code the frozen
    candidate's CI never tested: it is refused. Returns the new version.
    """
    old_package = _json_object(repo, old, "desktop/package.json")
    new_package = _json_object(repo, sha, "desktop/package.json")
    old_version = old_package.pop("version", None)
    new_version = new_package.pop("version", None)
    for value, rev in ((old_version, old), (new_version, sha)):
        if not isinstance(value, str) or not _DESKTOP_VERSION.fullmatch(value):
            raise rc.ReleaseError(
                "retag landing: desktop/package.json has no valid version at %s"
                % rev[:12])
    if new_version == old_version:
        raise rc.ReleaseError(
            "retag landing: desktop/package.json keeps its frozen version")
    if _canonical(old_package) != _canonical(new_package):
        raise rc.ReleaseError(
            "retag landing: desktop/package.json changes more than its version")
    old_lock = _json_object(repo, old, "desktop/package-lock.json")
    new_lock = _json_object(repo, sha, "desktop/package-lock.json")
    for lock, expected, rev in ((old_lock, old_version, old),
                                (new_lock, new_version, sha)):
        if lock.pop("version", None) != expected:
            raise rc.ReleaseError(
                "retag landing: desktop/package-lock.json root version does not "
                "match desktop/package.json at %s" % rev[:12])
        packages = lock.get("packages")
        root = packages.get("") if isinstance(packages, dict) else None
        if not isinstance(root, dict) or root.pop("version", None) != expected:
            raise rc.ReleaseError(
                "retag landing: desktop/package-lock.json packages[\"\"].version "
                "does not match desktop/package.json at %s" % rev[:12])
    if _canonical(old_lock) != _canonical(new_lock):
        raise rc.ReleaseError(
            "retag landing: desktop/package-lock.json changes more than its version")
    return new_version


def landing_delta(repo, old, sha):
    """The changed paths when `old..sha` is only a release landing, else None.

    `None` leaves the cutoff under the full CI proof. A non-empty list means
    every path of the delta is a release note or the desktop version pair
    (checked field by field): the frozen candidate's own green final tree
    remains the proof of the released code, and no second full CI is needed
    (canon §12: "version, notes").
    """
    proc = rc._git(repo, "diff", "--no-renames", "--name-only", "-z", old, sha,
                   check=True)
    paths = [path for path in (proc.stdout or "").split("\0") if path]
    if not paths:
        return None
    version_files = False
    for path in paths:
        if path.startswith(LANDING_NOTES_PREFIX) and path.endswith(".md"):
            continue
        if path in LANDING_VERSION_FILES:
            version_files = True
            continue
        return None
    if version_files:
        _desktop_version_bump(repo, old, sha)
    return paths


def same_release_content(repo, old, candidate):
    """Compare release candidates after excluding proven landing-only changes.

    Compare trees first, so different merge commits with the same tree are
    identical. A version pair is ignored only after field-level validation by
    landing_delta; malformed or substantive version changes remain content.
    Git failures propagate rather than inventing equality.
    """
    if rc.same_tree(repo, old, candidate):
        return True
    try:
        return bool(landing_delta(repo, old, candidate))
    except rc.ReleaseError as exc:
        # Only a failed version-pair validation is a substantive change. A Git
        # error must still fail closed and remain visible to the caller.
        if str(exc).startswith("retag landing:"):
            return False
        raise


def frozen_ci_evidence(pending, sha):
    """The frozen candidate's final-tree runs, from the durable dispatch ledger.

    A landing delta only moves the version line and the notes, so the
    candidate's full suite still proves the released tree; a second full CI
    would test the same code. The ledger is written before each dispatch and
    updated with its run, so it is the release engine's own proof (the same
    one `failing_ci_parts` reads).

    #11861: a candidate whose tree was already qualified on develop may have
    # reused some plan parts; their tree-proof runs join the dispatched runs.
    """
    evidence = []
    reuse = pending.get("ci_reuse")
    if reuse is not None:
        if (not isinstance(reuse, dict) or pending.get("sha") != sha
                or not isinstance(reuse.get("runs"), list)
                or not reuse.get("runs")):
            raise rc.ReleaseError(
                "retag landing: the reused tree proof is empty or belongs "
                "to another candidate")
        for row in reuse["runs"]:
            if not isinstance(row, dict):
                raise rc.ReleaseError(
                    "retag landing: the reused tree proof is malformed")
            evidence.append({"workflow": row.get("workflow"),
                             "id": row.get("id") or row.get("databaseId"),
                             "url": row.get("url")})
    parts = [part for part in pending.get("ci_parts") or () if isinstance(part, dict)]
    if not parts and not evidence:
        raise rc.ReleaseError(
            "retag landing: the frozen candidate has no final CI plan")
    for part in parts:
        workflow = str(part.get("workflow") or "")
        attempt = (pending.get("dispatches") or {}).get("ci/" + workflow)
        run = attempt.get("run") if isinstance(attempt, dict) else None
        if (not workflow or not isinstance(run, dict)
                or run.get("headSha") != sha
                or run.get("headBranch") != pending.get("integration")
                or run.get("event") != "workflow_dispatch"
                or run.get("status") != "completed"
                or run.get("conclusion") != "success"):
            raise rc.ReleaseError(
                "retag landing: the frozen candidate has no completed green "
                "final CI for %s" % (workflow or "a part"))
        evidence.append({"workflow": workflow,
                         "id": run.get("databaseId") or run.get("id"),
                         "url": run.get("url")})
    return evidence


def retag(cfg, db, project, *, version, sha, reason, actor, now):
    """Adopt an already retagged final tree, with the proof its delta needs.

    Two deltas from the frozen candidate are admitted:

    * a **release landing** (version + notes only, canon §12): the remote
      integration branch may stay on the frozen candidate and no second full
      CI runs — the frozen candidate's own green final tree remains the proof
      (its runs are read from the durable dispatch ledger);
    * any other declared delta (a migration declaration, release docs): the
      integration branch must point at the new SHA and each final-tree part
      must have its own successful run on it.
    """
    reason = str(reason or "").strip()
    if not reason or not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise rc.ReleaseError("retag requires a reason and a full commit SHA")
    with rc._locked(os.path.join(cfg.state_dir, "release", "release.lock")):
        state = rc.load_state(cfg)
        pending = rc.project_state(state, project.name).get("pending_nexlink")
        if not isinstance(pending, dict) or pending.get("version") != version:
            raise rc.ReleaseError("no frozen Nexlink cutoff for this version")
        old = pending.get("sha")
        if not old or not pending.get("main") or not pending.get("integration"):
            raise rc.ReleaseError("pending Nexlink cutoff is incomplete")
        if not pending.get("handoff"):
            raise rc.ReleaseError("retag requires an active staging handoff")
        if pending.get("staging_attestation"):
            raise rc.ReleaseError("cutoff is already attested")
        if release_tags(project).get(version) != sha:
            raise rc.ReleaseError("remote release tag does not point to the requested SHA")
        rc._git(project.repo, "fetch", "--no-tags", project.remote,
                "refs/tags/" + TAG_PREFIX + version, check=True)
        if release_tags(project).get(version) != sha:
            raise rc.ReleaseError("remote release tag moved during verification")
        integration = pending["integration"]
        if rc._git(project.repo, "check-ref-format", "refs/heads/" + integration).returncode:
            raise rc.ReleaseError("invalid integration ref")
        remote_ref = "refs/remotes/%s/%s" % (project.remote, integration)
        rc._git(project.repo, "fetch", "--no-tags", project.remote,
                "+refs/heads/%s:%s" % (integration, remote_ref), check=True)
        if rc.commit_of(project.repo, sha) != sha:
            raise rc.ReleaseError("requested SHA is not a commit")
        if rc._git(project.repo, "merge-base", "--is-ancestor", old, sha).returncode:
            raise rc.ReleaseError("retag must descend from the frozen candidate")
        landing = landing_delta(project.repo, old, sha)
        remote_tip = rc.commit_of(project.repo, remote_ref)
        if landing is not None:
            # #10155: a landing only moves the version and the notes. The
            # branch that the final-tree CI ran on need not move: requiring it
            # at `sha` forced a full CI for a tree the candidate already
            # proves, and §12 excludes landing commits from that rerun.
            if remote_tip not in (old, sha):
                raise rc.ReleaseError(
                    "retag landing: the remote integration branch moved away from "
                    "the frozen candidate")
        elif remote_tip != sha:
            raise rc.ReleaseError(
                "remote integration branch does not point to the requested SHA")
        if landing is None:
            paths = rc._git(project.repo, "diff", "--no-renames", "--name-only", "-z",
                            old, sha, check=True).stdout.split("\0")
            allowed = (".ameesh/staging-migrations.json",)
            bad = [path for path in paths if path and path not in allowed
                   and not path.startswith("docs/releases/")
                   and not path.startswith("website/src/app/releases/")]
            if bad:
                raise rc.ReleaseError(
                    "retag delta contains forbidden paths: " + ", ".join(bad))
        candidate = dict(pending, sha=sha)
        if landing is not None:
            evidence = frozen_ci_evidence(pending, old)
        else:
            plan = ci_plan(project, candidate)
            if not plan.get("parts"):
                raise rc.ReleaseError("retag CI plan is empty")
            evidence = []
            for part in plan["parts"]:
                workflow = part["workflow"]
                rows = [row for row in runs(project, workflow, pending["integration"], sha)
                        if row.get("headSha") == sha
                        and row.get("headBranch") == pending["integration"]
                        and row.get("event") == "workflow_dispatch"]
                rows.sort(key=lambda row: row.get("createdAt", ""), reverse=True)
                if not rows or rows[0].get("status") != "completed" or rows[0].get("conclusion") != "success":
                    raise rc.ReleaseError(
                        "retag CI has no successful final run for " + workflow)
                evidence.append(rows[0])
        stored = pending.get("handoff_preflight")
        if not _preflight_valid(project, pending, stored, handoff_mode=True):
            raise rc.ReleaseError(
                "retag requires the cutoff's complete staging inventory proof")
        requirements = _required_from_payload(
            stored.get("migrations", []) + stored.get("deferred_migrations", []))
        if requirements is None:
            raise rc.ReleaseError(
                "retag: staging inventory preflight payload unreadable")
        proof = stored["inventory_proof"]
        # A re-tag never changes the frozen migration tree (the allowed delta
        # paths exclude supabase/migrations): the cutoff's complete inventory
        # snapshot still proves the pending inventory, and the guard is
        # evaluated again on the new frozen tree (a declaration may change).
        for workflow in STAGING_WORKFLOWS:
            staging_jobs(project, sha, workflow)
        classified = staging_migration_preflight(project, candidate, requirements,
                                                 cfg=cfg, db=db)
        preflight = _preflight_payload(requirements, classified,
                                       inventory=INVENTORY_PROOF, proof=proof,
                                       migration_sha=sha)
        trace = dict(old_sha=old, new_sha=sha, reason=reason, actor=actor, at=now,
                     ci=evidence, landing=landing, integration_tip=remote_tip,
                     migration_requirements=requirements,
                     inventory_proof=_proof_metadata(proof))
        pending["sha"] = sha
        pending["inventory_proof_sha"] = proof["sha"]
        pending["handoff_preflight"] = preflight
        pending.pop("migration_attestation", None)
        # #8477: the handoff was built on the old candidate. A declared re-tag
        # gives the bureau the new head's migrations and command, re-examines
        # the attestations already refused (one of the new head may have been
        # refused before the re-tag) and makes the report due again.
        handoff = pending["handoff"]
        handoff["migrations"] = preflight["migrations"]
        handoff["rejected"] = {}
        handoff["reported"] = False
        handoff.pop("waiting", None)
        handoff["instructions"] = _handoff_instructions(
            project, pending, landing=landing is not None)
        pending.setdefault("retags", []).append(trace)
        rc.save_state(cfg, state)
        report = dict(version=version, **trace)
        landing_note = ""
        if landing is not None:
            landing_note = (
                "Delta d'atterrissage seulement (%s) : la CI de la tête gelée %s "
                "reste la preuve, aucune CI intégrale relancée.%s\n"
                % (", ".join(landing), old[:12],
                   " La branche d'intégration reste sur la tête gelée."
                   if remote_tip == old else
                   " La branche d'intégration pointe déjà sur la nouvelle tête."))
        body = ("Nexlink %s : re-tag déclaré de %s vers %s par %s : %s.\n%s"
                "Remise staging actualisée : les attestations déjà reçues sont "
                "réexaminées sur la nouvelle tête ; la commande ci-dessous remplace "
                "la précédente.\n\n%s"
                % (version, old, sha, actor, reason, landing_note,
                   _handoff_body(pending)))
        delivery = _announce(cfg, db, project, body, report,
                             also=(handoff["to"],))
        if _handoff_delivered(delivery, handoff["to"]):
            handoff["reported"] = True
            rc.save_state(cfg, state)
        return report

def _remember_abandoned_integration(project, slot, save, pending):
    """Record a removed pending's integration ref before the pending is gone.

    #10943: every path that retires `pending_nexlink` after its ref may have
    been pushed keeps `abandoned_integration` durable so `drop_abandoned`
    deletes that ref under its exact lease now or on the next tick. Returns
    the recorded entry, or None when the pending carries no integration ref.
    An earlier trace still unresolved is retired first; if that fails the
    ReleaseError propagates and the caller leaves its pending in place rather
    than overwrite a trace that may still name an orphan ref (B cx2).
    """
    if not isinstance(pending, dict):
        return None
    ref, sha = pending.get("integration"), pending.get("sha")
    if not (isinstance(ref, str) and ref and isinstance(sha, str) and sha):
        return None
    stale = {"ref": ref, "sha": sha}
    existing = slot.get("abandoned_integration")
    if existing and existing != stale:
        drop_abandoned(project, slot, save)
    if existing != stale:
        slot["abandoned_integration"] = stale
        save()
    return stale


def drop_abandoned(project, slot, save):
    """B1 cx3 (gel 34030): the refused cutoff pushed its integration ref but
    no tag, so the next cutoff reuses the version. Delete that ref only while
    it still holds the abandoned candidate (lease); a ref moved by someone
    else stays, and `ensure_ref` refuses it as before.

    Returns the outcome so the pilot's gesture reports the truth: `dropped`
    (the ref named the abandoned candidate and was deleted), `moved` (another
    commit now holds it: nothing was deleted) or `absent` (no candidate was
    recorded, or the ref is already gone). The old callers ignore the value."""
    stale = slot.get("abandoned_integration")
    if not stale:
        return "absent"
    ref = "refs/heads/" + stale["ref"]
    found = rc._git(project.repo, "ls-remote", project.remote, ref, check=True).stdout.split()
    outcome = "absent"
    if found and found[0] == stale["sha"]:
        rc._git(project.repo, "push", "--force-with-lease=%s:%s" % (ref, stale["sha"]),
                project.remote, ":" + ref, check=True)
        outcome = "dropped"
    elif found:
        outcome = "moved"
    slot.pop("abandoned_integration")
    save()
    return outcome


def _record_cutoff(slot, at, label, result):
    """Record the outcome of a cutoff without ever moving the slot backwards.

    The slot names one cutoff: `last_cutoff` with the `last_result` and
    `last_label` of that same cutoff. A candidate older than the recorded
    one (an abandon, a refusal or a late close after a later cutoff was
    recorded) leaves all three alone; its own cutoff, label and trace stay
    in `abandoned_pending`, the durable report or the announcement. Returns
    whether the slot was updated."""
    at = float(at)
    if at < float(slot.get("last_cutoff") or 0):
        return False
    slot.update(last_cutoff=at, last_result=result, last_label=label)
    return True


def _preflight_refused(cfg, db, project, slot, pending, exc, save, now):
    """B1/B2 dev3 (gel 34015): a refused preflight left no tag; the cutoff
    closes as `refused-preflight` so the next one is not held behind it,
    and the pilot reruns this one with `release cutoff --force` once fixed.

    #6039 N8: this message is the only one; it records the error exactly as
    `_report_error` will read it, so the tick's generic report cannot claim
    a pending that this refusal just closed."""
    if isinstance(exc, subprocess.CalledProcessError):
        reason = "git %s failed" % " ".join(map(str, exc.cmd[-2:]))
    elif isinstance(exc, subprocess.TimeoutExpired):
        reason = "git %s timed out" % " ".join(map(str, exc.cmd[-2:]))
    else:
        reason = str(exc) or type(exc).__name__
    # #10943 (B cx2): an earlier trace still unresolved is retired before this
    # refusal records its own ref; if that retry fails the trace is preserved
    # and the pending stays in place for the next tick.
    _close_preflight_lot(db, pending, "préflight refusé avant le tag: %s" % reason)
    _remember_abandoned_integration(project, slot, save, pending)
    _record_cutoff(slot, pending["cutoff_at"], pending.get("label"),
                   "refused-preflight")
    if slot.get("last_candidate", {}).get("sha") == pending.get("sha"):
        inconclusive = isinstance(exc, (subprocess.TimeoutExpired, rc.TransientReleaseError))
        slot["last_candidate"].update(
            result="inconclusive" if inconclusive else "refused-preflight", reason=reason)
    slot.pop("pending_nexlink")
    save()
    try:
        drop_abandoned(project, slot, save)
    except rc.ReleaseError as dropped:  # retried before the next candidate
        print("release: %s" % dropped)
    notice = [pending["version"], reason]
    targets = _notice_targets(cfg, db, project)
    missing = _notice_missing(slot, "refused-preflight", notice, targets)
    if missing:
        delivery = _announce(cfg, db, project,
                             "Nexlink %s : coupure refusée avant le tag (préflight de remise : %s). "
                             "Aucun tag posé ; après correction, `ameesh release cutoff --project %s "
                             "--force`." % (pending["version"], reason, project.name),
                             dict(pending, result="refused-preflight", error=reason),
                             only=missing if missing != targets else None)
        _notice_recorded(slot, "refused-preflight", notice, targets, missing,
                         delivery)
    text = "Nexlink staging handoff preflight: %s" % reason
    slot.update(last_error=text, last_error_cutoff=pending["cutoff_at"],
                last_error_at=now)
    save()
    refused = rc.ReleaseError(text)
    # #6039 N8: the tick's generic `_report_error` reads this marker; the
    # refusal message above is the one and only report of this error.
    refused.already_reported = True
    raise refused from exc


#: Conclusions that prove a dispatched final-tree part is red. The engine
#: re-reads the same run at every tick, so a still-running, cancelled,
#: timed-out, skipped or otherwise non-conclusive part is not proof (canon
#: §3): the pilot never throws the candidate away on it. `startup_failure`
#: is a definitive red (the frozen workflow cannot start), unlike a timeout.
CI_FAILURES = frozenset({"failure", "startup_failure"})


def failing_ci_parts(pending, conclusions=CI_FAILURES):
    """The final-tree parts whose last observed run is conclusively red.

    The durable `dispatches` ledger is the engine's own proof: workflow,
    exact run id, URL and conclusion. A part without a completed failure run
    is not abandoned on, even if the engine cannot get past it. Only a part
    still in the planned `ci_parts` can hold the cutoff: a stale ledger entry
    for a workflow the plan no longer requires is not a reason to abandon."""
    parts = {str(part.get("workflow")) for part in pending.get("ci_parts") or ()
             if isinstance(part, dict)}
    if not parts:
        return []
    failures = []
    for key, attempt in sorted((pending.get("dispatches") or {}).items()):
        if not str(key).startswith("ci/") or not isinstance(attempt, dict):
            continue
        workflow = str(key)[len("ci/"):]
        if workflow not in parts:
            continue
        run = attempt.get("run")
        if not isinstance(run, dict) or str(run.get("status") or "") != "completed":
            continue
        conclusion = str(run.get("conclusion") or "")
        if conclusion not in conclusions:
            continue
        failures.append(dict(workflow=workflow, conclusion=conclusion,
                             run=run.get("databaseId") or run.get("id"),
                             url=str(run.get("url") or "")))
    return failures


def placed_tag(project, pending):
    """The `release-*` version already naming the candidate, or ''.

    Remote tags are authoritative across release hosts: the candidate's own
    tag, or any tag on its exact commit, proves the tree is published, so a
    red-CI abandon would contradict a durable release."""
    known = release_tags(project)
    version = str(pending.get("version") or "")
    if version and version in known:
        return version
    sha = str(pending.get("sha") or "")
    for value, commit in sorted(known.items()):
        if sha and commit == sha:
            return value
    return ""


def staging_in_progress(pending):
    """Why staging owns this cutoff, or '' when it was never handed over."""
    if pending.get("handoff"):
        return "a staging handoff is open"
    if pending.get("staging_attestation"):
        return "a staging attestation was recorded"
    if pending.get("handoff_skipped"):
        return "staging was closed by a pilot skip"
    if pending.get("migration_attestation"):
        return "staging migrations were attested"
    for key in sorted((pending.get("dispatches") or {})):
        if str(key).startswith("staging/"):
            return "a staging dispatch was already started"
    return ""


def abandon(cfg, db, project, *, now, reason, actor, superseded_inconclusive=False):
    """#7567: the pilot's coded way out of a frozen cutoff stuck on red CI.

    The engine re-reads the same failed part at every tick and never rewrites
    a release branch: without this gesture the only exit was editing the
    release state by hand. The refusals are the safety of the gesture: no
    frozen candidate, no *conclusive* red part by default, a tag already
    published, or a staging handover in progress. With superseded_inconclusive,
    a planned completed cancelled/timed_out part and a target head read by
    ls-remote different from the frozen base are required instead of red CI.

    On success the cutoff closes exactly like `_preflight_refused`: the slot
    records `refused-ci` at the candidate's cutoff, the integration ref is
    dropped under lease, `pending_nexlink` is removed, and an
    `abandoned_pending` trace survives for the operator. A durable report is
    written and the release recipients are told. A subsequent
    `ameesh release cutoff --force` re-cuts the slot from the fixed base;
    nothing here tags, branches or stages anything.
    """
    text = " ".join(str(reason or "").split())
    if not text:
        raise rc.ReleaseError("release abandon requires --reason")
    if str(getattr(project, "model", "")) != "nexlink":
        raise rc.ReleaseError("release abandon applies to the nexlink model only")
    with rc._locked(os.path.join(cfg.state_dir, "release", "release.lock")):
        state = rc.load_state(cfg)
        slot = rc.project_state(state, project.name)
        pending = slot.get("pending_nexlink")
        if not isinstance(pending, dict):
            raise rc.ReleaseError("no frozen Nexlink cutoff to abandon")
        version = str(pending.get("version") or "")
        if not (version and pending.get("sha") and pending.get("integration")
                and pending.get("cutoff_at") is not None):
            raise rc.ReleaseError(
                "pending_nexlink is incomplete: refusing to abandon it")
        tagged = placed_tag(project, pending)
        if tagged:
            raise rc.ReleaseError(
                "Nexlink %s cannot be abandoned: release-%s is already tagged"
                % (version, tagged))
        staging = staging_in_progress(pending)
        if staging:
            raise rc.ReleaseError(
                "Nexlink %s cannot be abandoned: %s" % (version, staging))
        failures = failing_ci_parts(pending)
        target_head = None
        if superseded_inconclusive:
            failures = failing_ci_parts(pending, frozenset({"cancelled", "timed_out"}))
            if not failures:
                raise rc.ReleaseError("no planned CI part has a completed cancelled or timed_out run")
            base = str(pending.get("base") or "")
            ref = "refs/heads/" + project.target
            found = rc._git(project.repo, "ls-remote", project.remote, ref, check=True).stdout.split()
            if (not re.fullmatch(r"[0-9a-f]{40}", base) or len(found) != 2
                    or found[1] != ref or not re.fullmatch(r"[0-9a-f]{40}", found[0])):
                raise rc.ReleaseError("cannot prove the frozen base and current target head")
            target_head = found[0]
            if target_head == base:
                raise rc.ReleaseError("target has not advanced since the frozen base")
        if not failures:
            raise rc.ReleaseError(
                "Nexlink %s cannot be abandoned: no CI part is conclusively red "
                "(a running, cancelled, timed-out or skipped part is not proof)"
                % version)
        red = ", ".join(
            "ci/%s run %s%s" % (row["workflow"], row["run"] or "?",
                                " (%s)" % row["url"] if row["url"] else "")
            for row in failures)
        trace = dict(version=version, tag=pending.get("tag"), sha=pending["sha"],
                     base=pending.get("base"), integration=pending.get("integration"),
                     cutoff_at=pending.get("cutoff_at"), label=pending.get("label"),
                     red=red, failures=failures, by=actor, why=text, at=now)
        if superseded_inconclusive:
            trace.update(kind="superseded-inconclusive", runs=failures,
                         target_head=target_head)
        save = lambda: rc.save_state(cfg, state)
        # #10943 (B cx2): an earlier trace still unresolved is retired first;
        # if that retry fails the gesture refuses, leaving the pending and the
        # earlier trace intact rather than overwriting it.
        _close_preflight_lot(db, pending, "coupure abandonnée: %s" % text)
        _remember_abandoned_integration(project, slot, save, pending)
        # An older candidate leaves a later recorded slot intact; its own
        # cutoff and label are kept in the trace below.
        _record_cutoff(slot, pending["cutoff_at"], pending.get("label"),
                       "refused-ci")
        slot["abandoned_pending"] = trace
        if slot.get("last_candidate", {}).get("sha") == pending.get("sha"):
            slot["last_candidate"].update(result="refused-ci", reason=red)
        slot.pop("pending_nexlink")
        save()
        dropped = ""
        moved = False
        outcome = ""
        try:
            outcome = drop_abandoned(project, slot, save)
            moved = outcome == "moved"
        except rc.ReleaseError as exc:  # retried before the next candidate
            dropped = str(exc) or type(exc).__name__
            print("release: %s" % dropped)
        if dropped:
            ref_note = " (retrait à reprendre : %s)" % dropped
        elif moved:
            ref_note = " (déplacée par un tiers : `ensure_ref` la refusera)"
        elif outcome == "absent":
            ref_note = " (déjà absente)"
        else:
            ref_note = ""
        report = {
            "schema": rc.SCHEMA, "result": "refused-ci", "project": project.name,
            "cutoff_at": float(pending["cutoff_at"]), "label": pending.get("label"),
            "completed_at": now, "version": version, "tag": None,
            "release_sha": pending["sha"], "base": pending.get("base"),
            "actor": actor, "reason": text, "failures": failures,
            "abandoned_pending": trace, "message": "cutoff abandoned by %s: %s"
            % (actor, red), "host": str(getattr(cfg, "host", "") or ""),
            "state_path": rc.state_path(cfg),
        }
        try:
            report["report_path"] = rc.write_report(cfg, project, report)
        except OSError as exc:
            print("release: abandon report not written: %s" % exc, file=sys.stderr)
        body = (
            "Nexlink %s : coupure ABANDONNÉE par %s.\n"
            "Parts CI concernées : %s.\n"
            "Raison : %s\n"
            "Aucun tag, aucune branche release, aucun staging ni déploiement n'a "
            "été produit pour ce candidat (sha %s, base %s, créneau %s).\n"
            "La branche %s est retirée sous lease%s.\n"
            "Corriger la cause, puis relancer : ameesh release cutoff --project %s "
            "--force.\n"
            "Trace durable : %s."
            % (version, actor, red, text, pending["sha"][:12],
               (pending.get("base") or "?")[:12], pending.get("label") or "?",
               pending.get("integration"), ref_note,
               project.name, report.get("report_path") or rc.state_path(cfg)))
        delivery = {}
        try:
            delivery = rc.send_report(cfg, db, project, body, report, urgent=True)
        except Exception as exc:  # noqa: BLE001 - the durable trace is already saved
            print("release: abandon report not sent: %s" % exc, file=sys.stderr)
        return dict(report, integration=pending.get("integration"),
                    integration_dropped=not dropped and not moved,
                    integration_moved=moved, drop_error=dropped,
                    delivery=delivery)


def abandon_text(report, project_name):
    """The human line printed after a successful abandon (#7663)."""
    return ("Nexlink %s : coupure abandonnée (%s). Aucun tag, aucun staging ; "
            "branche %s %s. Recoupe : ameesh release cutoff --project %s --force. "
            "Trace : %s."
            % (report["version"],
               ", ".join("ci/%s run %s" % (row["workflow"], row["run"] or "?")
                         for row in report["failures"]),
               report.get("integration") or "?",
               "retirée" if report.get("integration_dropped")
               else ("déplacée par un tiers" if report.get("integration_moved")
                     else "à retirer (%s)" % report.get("drop_error")),
               project_name, report.get("report_path") or "état local"))


def error_body(slot, text, transient):
    """The refusal/transient body of a Nexlink cutoff (#7663).

    A frozen candidate is a resumable state; a closed pending (refused
    preflight, unknown handoff agent) is not, and the body never says it is."""
    if slot.get("pending_nexlink"):
        return ("Coupe Nexlink en attente%s : %s. État de reprise conservé ; "
                "consulter pending_nexlink pour les branches, tags et runs "
                "déjà créés."
                % (" (erreur transitoire)" if transient else "", text))
    return ("Coupe Nexlink NON faite%s : %s. Aucun tag ni déploiement "
            "n'a été posé pour cette coupure ; corriger la cause, puis "
            "la relancer si elle reste due."
            % (" (erreur transitoire)" if transient else "", text))


def pending_version(slot):
    """The version of the frozen candidate a quota wait suspends (#8182).

    The core reads this hook through the release provider, so the state key
    stays in the module that owns it and no client name enters the core
    (#7660). Empty when no candidate is pending."""
    pending = slot.get("pending_nexlink") or {}
    return str(pending.get("version") or "")


def _handoff_body(pending):
    """The durable command sent to the bureau, with its lot when opened."""
    handoff = pending["handoff"]
    body = handoff["instructions"]
    if handoff.get("lot"):
        body += "\nLot d'attestation : #%d." % handoff["lot"]
    if handoff.get("lot_error"):
        body += ("\nLot d'attestation NON ouvert : %s. Corriger staging_handoff ; "
                 "le tic suivant réessaie." % handoff["lot_error"])
    body += _signature_held_text(pending)
    if pending.get("repeat_override"):
        body += "\nRecoupe forcée par %(actor)s : %(reason)s." % pending["repeat_override"]
    return body


def _handoff_instructions(project, pending, *, landing=False):
    """The durable staging command of the frozen candidate (#6020).

    Built again after a declared re-tag (#8477): the bureau receives the new
    head, the migrations recomputed on it and the matching attest command.
    `landing` says the proof is the frozen head's CI (a re-tag over a
    version+notes landing, #10155), not a new final-tree run."""
    rows = pending["handoff_preflight"]["migrations"]
    command = ("ameesh release attest --project %s --version %s --sha %s %s%s"
               % (project.name, pending["version"], pending["sha"],
                  " ".join("--run %s=<id>" % workflow for workflow in STAGING_WORKFLOWS),
                  "".join(" --migration %s:%d:%s"
                          % (row["target"], row["version"], row["checksum"])
                          for row in rows)))
    when = datetime.datetime.fromtimestamp(float(pending["handoff"]["deadline"]),
                                           datetime.timezone.utc)
    if landing:
        proof = ("CI de la tête gelée verte ; delta d'atterrissage (version + notes) "
                 "sans CI relancée")
    elif pending.get("ci_reuse"):
        proof = ("arbre de la tête gelée déjà qualifié sur develop "
                 "(preuve réutilisée, aucune part d'arbre final dispatchée)")
    else:
        proof = "CI de l'arbre final verte"
    apply_commands = ["scripts/migrate.sh %s apply %03d" %
                      ("staging" if row["target"] == "hub" else "content-staging",
                       row["version"]) for row in rows]
    deferred_rows = pending["handoff_preflight"].get("deferred_migrations", [])
    migration_steps = "Appliquer individuellement, sans up :\n" + (
        "\n".join(apply_commands) if apply_commands else "aucune migration à appliquer")
    if deferred_rows:
        migration_steps += "\nReports à ne pas appliquer : " + ", ".join(
            "%s %s" % (row["target"], row["name"]) for row in deferred_rows)
        migration_steps += ("\nAprès application, relever les deux journaux :\n"
                            "ameesh release inventory --project %s --version %s --sha %s"
                            % (project.name, pending["version"],
                               pending.get("inventory_proof_sha") or pending["sha"]))
    instructions = (
        "Nexlink %s : %s, tag %s posé sur %s "
        "(branche release/%s, %s).\n"
        "Staging remis à %s :\n%s\n"
        "Puis lancer %s sur release/%s et attester (depuis la session de %s) :\n%s\n"
        "Sans attestation à %s, annonce au pilote."
        % (pending["version"], proof, pending["tag"], pending["sha"],
           pending["version"],
           pending.get("pr") or "PR à venir", project.staging_handoff, migration_steps,
           ", ".join(STAGING_WORKFLOWS), pending["version"], project.staging_handoff,
           command, when.strftime("%d/%m %H:%MZ")))
    warnings = ["%s: %s %s" % (row.get("path", "migration inventory"),
                                   row.get("classification", "unknown"), row["warning"])
                for row in pending["handoff_preflight"].get("migration_safety", [])
                if row.get("warning")]
    if warnings:
        instructions += "\nSQL advisory (Git delta, not pending inventory):\n" + "\n".join(warnings)
    return instructions


def _handoff_open(cfg, db, project, pending, now, save):
    """Tag published: hand staging over, once, and say what to attest.

    Nothing here may fail before `pending["handoff"]` is saved: the checks
    that can refuse (`handoff_preflight`) ran before the tag (B1 dev3)."""
    rows = pending["handoff_preflight"]["migrations"]
    deadline = now + float(project.attestation_timeout_s)
    # #6039 N5: `reported` is durable after the bureau's delivery, not before:
    # a crash or a caught mail failure between this save and `_announce` is
    # retried by the next tick (`_handoff_reannounce`), without waiting for
    # the deadline notice.
    pending["handoff"] = dict(to=project.staging_handoff, at=now, migrations=rows,
                              deadline=deadline, rejected={}, reported=False)
    pending["handoff"]["instructions"] = _handoff_instructions(project, pending)
    save()
    if db is not None:
        from ... import work
        from ...db import DbError
        try:
            pending["handoff"]["lot"] = open_handoff_lot(db, project, pending)
        except (work.WorkError, DbError) as exc:
            # The tag is out: the wait still runs and the next tick retries.
            pending["handoff"]["lot_error"] = str(exc)
        save()
    # #10957 : le pilote reçoit l'avis pour information (passif) ; le bureau,
    # qui applique le staging et atteste, reste réveillé.
    delivery = _announce(cfg, db, project, _handoff_body(pending),
                         dict(pending, result="waiting-attestation"), urgent=False,
                         info=True, also=(pending["handoff"]["to"],))
    if _handoff_delivered(delivery, pending["handoff"]["to"]):
        pending["handoff"]["reported"] = True
        save()
    return dict(pending, result="waiting-attestation")


def _handoff_reannounce(cfg, db, project, pending, save):
    """#6039 N5: a handoff report is at-least-once, to the bureau itself.

    The tag is already out when the report is built; if the process stops
    between the durable `handoff` save and the send, or `send_report` caught a
    mail failure, the bureau would never receive the attestation command.
    Every tick re-sends it until the delivery map says the recipient got it;
    the deadline notice keeps its own deduplication."""
    handoff = pending["handoff"]
    if handoff.get("reported"):
        return
    recipient = handoff.get("to") or project.staging_handoff
    delivery = _announce(cfg, db, project, _handoff_body(pending),
                         dict(pending, result="waiting-attestation"), urgent=False,
                         info=True, also=(recipient,))
    if _handoff_delivered(delivery, recipient):
        handoff["reported"] = True
        save()


def _handoff_resolution(cfg, db, project, pending, save):
    """The first applicable decision of the attestation lot, or None.

    An attestation whose runs are still running waits, but later notes are
    still read: a skip, or a newer valid attestation, is never held behind it."""
    from ... import work
    handoff = pending["handoff"]
    rejected = handoff.setdefault("rejected", {})
    if db is None:
        return None
    if not handoff.get("lot"):
        handoff["lot"] = open_handoff_lot(db, project, pending)
        handoff.pop("lot_error", None)
        save()
    waiting = None
    for row in work.events_noted(db, handoff["lot"], "release-"):
        event_id, actor = str(row["id"]), str(row.get("actor") or "")
        if event_id in rejected:
            continue
        decision = read_decision(project.name, pending["version"], row.get("note"))
        if decision is None:
            continue
        kind, data = decision
        if not decision_authentic(row, project.name, pending["version"],
                                  "skipped" if kind == "skipped" else "attested"):
            # B1 cx3: same text through another journal write (`move --note`).
            kind, data = "malformed", "note without the proof of ameesh release attest"
        if kind == "skipped":
            return "skipped", dict(event=int(row["id"]), actor=actor, reason=data)
        why = data if kind == "malformed" else ""
        expected_actor = handoff.get("to") or project.staging_handoff
        if not why and actor != expected_actor:
            why = "%s is not the staging agent %s" % (actor or "?", expected_actor)
        if not why:
            verdict, detail = verify_attestation(project, pending, data,
                                                 cfg=cfg, db=db,
                                                 attested_at=_event_moment(row))
            if verdict == "ok":
                return "attested", dict(detail, event=int(row["id"]), actor=actor)
            if verdict == "wait":
                waiting = waiting or detail
                continue
            why = detail
        rejected[event_id] = why
        save()
        _announce(cfg, db, project, "Nexlink %s : attestation de staging (note %s du lot "
                  "#%d) refusée : %s. Corriger puis attester de nouveau."
                  % (pending["version"], event_id, handoff["lot"], why),
                  dict(pending, result="attestation-refused", event=int(row["id"]),
                       message=why))
    if waiting and waiting != handoff.get("waiting") and waiting.startswith("ALERT:"):
        _announce(cfg, db, project, "Nexlink %s : %s" % (pending["version"], waiting),
                  dict(pending, result="waiting-attestation", message=waiting), urgent=True)
    if waiting:
        handoff["waiting"] = waiting
    else:
        handoff.pop("waiting", None)
    save()
    return None


def _handoff_resolution_guarded(cfg, db, project, pending, save):
    """B2 impl-03: a read failure (GitHub, journal, lot) is said once per
    distinct error and never skips the deadline and held-cutoff announcements."""
    from ... import work
    from ...db import DbError
    handoff = pending["handoff"]
    try:
        outcome = _handoff_resolution(cfg, db, project, pending, save)
    except (rc.ReleaseError, work.WorkError, DbError, OSError,
            subprocess.SubprocessError) as exc:
        text = str(exc) or type(exc).__name__
        if handoff.get("error") != text:
            handoff["error"] = text
            save()
            _announce(cfg, db, project, "Nexlink %s : lecture de l'attestation de staging "
                      "en échec : %s. L'attente continue." % (pending["version"], text),
                      dict(pending, result="attestation-unreadable", message=text))
        return None
    if handoff.pop("error", None) is not None:
        save()
    return outcome


def _handoff_waiting(cfg, db, project, pending, at, label, now, save):
    """Bounded wait: the deadline and a held next cutoff are each said once."""
    handoff = pending["handoff"]
    lot = " (lot #%d)" % handoff["lot"] if handoff.get("lot") else ""
    if now >= float(handoff["deadline"]) and not handoff.get("overdue_at"):
        handoff["overdue_at"] = now
        save()
        _announce(cfg, db, project, "Nexlink %s : attestation de staging absente après "
                  "%.1f h (remis à %s le %s%s). Le tag %s reste posé ; la coupure attend."
                  % (pending["version"], (now - float(handoff["at"])) / 3600.0,
                     handoff["to"], datetime.datetime.fromtimestamp(
                         float(handoff["at"]), datetime.timezone.utc).strftime("%d/%m %H:%MZ"),
                     lot, pending["tag"]), dict(pending, result="attestation-overdue"))
    if at > float(pending["cutoff_at"]) and handoff.get("held_cutoff") != at:
        handoff["held_cutoff"] = at
        save()
        _announce(cfg, db, project, "Nexlink : la coupure %s est due, mais %s attend "
                  "l'attestation de staging de %s%s. Décision du pilote : attendre "
                  "(rien à faire), ou passer : ameesh release attest --project %s "
                  "--version %s --skip --reason \"…\" (la coupure %s part alors au tic "
                  "suivant)." % (label, pending["version"], handoff["to"], lot,
                                 project.name, pending["version"], label),
                  dict(pending, result="held-attestation", held_cutoff=at))
        return dict(pending, result="held-attestation")
    return dict(pending, result="waiting-attestation")


def _close_handoff_lot(db, pending, note):
    from ... import work
    lot = (pending.get("handoff") or {}).get("lot")
    if db is None or not lot:
        return
    try:
        work.close(db, int(lot), done=True, note=note, actor=work.SYSTEM_SENDER)
    except work.WorkError as exc:  # already closed by hand: the cutoff still closes
        print("release: attestation lot #%s not closed: %s" % (lot, exc))


def _close_preflight_lot(db, pending, note):
    """Close the cutoff's durable preflight lot with the cutoff (#11044)."""
    from ... import work
    pending = pending if isinstance(pending, dict) else {}
    lot = pending.get("preflight_lot") or (
        pending.get("inventory_request") or {}).get("lot")
    if db is None or not lot:
        return
    try:
        work._close(db, int(lot), done=True, note=note, actor=work.SYSTEM_SENDER,
                    connector="done", release_preflight=True)
    except work.WorkError as exc:  # already closed by hand: the cutoff still closes
        print("release: preflight lot #%s not closed: %s" % (lot, exc))


def _close(cfg, db, project, slot, pending, result, save):
    report = dict(pending, result=result, project=project.name,
                  staging_ok=result == "released", release_sha=pending["sha"],
                  completed_at=time.time())
    if result == "released":
        # #9699: the lots this release delivers, so the mirror tickets can
        # say "Delivered in release X" (github_stage_comments).
        included = included_lots(project, pending, db=db)
        if included is not None:
            report["included"] = included
    _record_cutoff(slot, pending["cutoff_at"], pending.get("label"), result)
    if slot.get("last_candidate", {}).get("sha") == pending.get("sha"):
        slot["last_candidate"]["result"] = result
    slot.pop("pending_nexlink")
    save()
    rc.write_report(cfg, project, report)
    body = "Nexlink %s : %s ; %s" % (pending["version"], result, pending.get("pr"))
    body += _signature_held_text(pending)
    if pending.get("repeat_override"):
        body += " ; recoupe forcée par %(actor)s : %(reason)s" % pending["repeat_override"]
    attestation = pending.get("staging_attestation")
    if attestation:
        body += " ; staging attesté par %s : %s" % (attestation["actor"], ", ".join(
            "%s run %s" % (run["workflow"], run["id"]) for run in attestation["runs"]))
    skipped = pending.get("handoff_skipped")
    if skipped:
        body += " ; staging non attesté, passé par %s (%s)" % (
            skipped["actor"], skipped["reason"] or "sans raison")
    if pending.get("handoff"):
        _close_handoff_lot(db, pending, body)
    _close_preflight_lot(db, pending, body)
    urgent = result == "staging-unattested"
    # #10976: a released/empty close asks the bureau no gesture either.
    _announce(cfg, db, project, body, report, urgent=urgent, info=not urgent,
              also_info=not urgent)
    return report


def _train_pause(db, project, now):
    """The project train paused, as a cause for a missed cutoff (#6014)."""
    if db is None:
        return ""
    key = "%s:%s" % (project.name, project.target)
    try:
        from ... import storage
        state = storage.of(db).work.train_read(key)
    except Exception:  # noqa: BLE001 - a cause is a bonus, never a second failure
        return ""
    if not isinstance(state, dict) or state.get("phase") != "paused":
        return ""
    started = state.get("started_ts") or (state.get("plan") or {}).get("created_ts")
    if started is None:
        return "train %s paused (revision %s)" % (key, state.get("revision"))
    since = datetime.datetime.fromtimestamp(float(started), datetime.timezone.utc)
    age_h = max(0.0, now - float(started)) / 3600.0
    return "train %s paused since %s (%.1f h, revision %s)" % (
        key, since.strftime("%Y-%m-%dT%H:%MZ"), age_h, state.get("revision"))


def _skip_cutoff(cfg, db, project, slot, at, label, source, now, save, *,
                 version, head, base, empty=False):
    """#6152: the base is already a release; skip the slot, never cut it twice.

    A manual cutoff (rel-01, 07/11 09:42Z) tagged develop's head; the 10:00Z
    tick would have cut the same tree again as 11av. The slot is recorded as
    `skipped` (not `missed`), nothing is tagged, branched or dispatched, and
    the short announcement is not a failure report. `empty` names the other
    reason: a frozen candidate with no content to publish, which never had a
    release tag to name.
    """
    # A stale pending skipped after a later slot leaves that slot intact;
    # its own cutoff and label are in the report below.
    # #10943: removing a pending whose integration ref may already be pushed
    # keeps that ref recorded (`abandoned_integration`) and drops it under its
    # exact lease; a failed drop leaves the record for the next tick.
    pending = slot.get("pending_nexlink")
    _close_preflight_lot(db, pending, "créneau sauté : release déjà coupée")
    _remember_abandoned_integration(project, slot, save, pending)
    _record_cutoff(slot, at, label, "skipped")
    slot.pop("pending_nexlink", None)
    save()
    if slot.get("abandoned_integration"):
        try:
            drop_abandoned(project, slot, save)
        except rc.ReleaseError as dropped:  # retried with the next tick
            print("release: %s" % dropped)
    if empty:
        message = ("créneau sauté : coupe vide, aucun contenu nouveau à publier "
                   "(release-%s non posée)" % version)
        tag = None
    else:
        message = "créneau sauté : tête déjà coupée en release-%s" % version
        tag = TAG_PREFIX + version
    report = {
        "schema": rc.SCHEMA, "result": "skipped", "cutoff_at": at, "label": label,
        "project": project.name, "canon_commit": source.commit,
        "completed_at": now, "version": version, "tag": tag, "empty": empty,
        "head": head, "base": base, "message": message,
        "host": str(getattr(cfg, "host", "") or ""),
        "state_path": rc.state_path(cfg),
    }
    rc.write_report(cfg, project, report)
    if db is not None:
        body = ("Nexlink : %s (%s). Aucun tag ni branche créés, aucun "
                "déploiement produit pour ce créneau." % (message, base[:12]))
        rc.send_report(cfg, db, project, body, report, urgent=False, info=True)
    return report


def _reconciled_cutoff(cfg, db, project, slot, at, label, source, now, save, tag):
    """#7856: a published tag closes the cutoff instead of a "missed" alarm.

    State is local to the host and the release tick follows the elected
    `mesh-design` role. A handover after the window (the real 19/11 10:00Z
    cutoff: `release-11bt` tagged at 10:46 by ameesh-agents-1, the role moving
    to ameesh-agents-2 at 10:49:49) lands the tick on a host whose state never
    recorded the slot. The remote tag is the durable fact: record the slot,
    write the report and announce it without urgency, exactly like the semver
    model's `recent_tag` reconciliation. No second tag, no deployment.
    """
    _record_cutoff(slot, at, label, "reconciled")
    slot["last_release"] = {"version": tag["version"], "tag": tag["tag"],
                            "sha": tag["commit"], "at": now}
    slot.pop("last_error", None)
    save()
    when = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
    report = {
        "schema": rc.SCHEMA, "result": "reconciled", "cutoff_at": at,
        "label": label, "project": project.name, "canon_commit": source.commit,
        "completed_at": now, "version": tag["version"], "tag": tag["tag"],
        "release_sha": tag["commit"],
        "message": "cutoff already released by tag %s" % tag["tag"],
        "host": str(getattr(cfg, "host", "") or ""),
        "state_path": rc.state_path(cfg),
    }
    rc.write_report(cfg, project, report)
    if db is not None:
        body = (
            "Nexlink : coupure %s du %s déjà publiée en %s (%s) ; créneau "
            "enregistré, aucun nouveau tag ni déploiement.\n"
            "L'état local de cet hôte ne connaissait pas ce créneau (reprise "
            "après changement d'hôte de la coupe) : aucune coupe manquée."
            % (when.strftime("%H:%MZ"), when.strftime("%d/%m/%Y"), tag["tag"],
               tag["commit"][:12]))
        rc.send_report(cfg, db, project, body, report, urgent=False, info=True)
    return report


def _missed_cutoff(cfg, db, project, slot, at, label, source, now, save):
    """#6014: a due Nexlink cutoff outside its window announces itself once.

    The semver model already did this; the Nexlink model recorded the slot and
    returned in silence. The report goes through `send_report`, which writes
    the project's thread as well as the mailbox, and names the known causes
    (the previous attempt's error, the project train paused, the local state
    and host) instead of a bare "missed".
    """
    failure = slot.get("last_error")
    failure_at = float(slot.get("last_error_at") or 0)
    causes = ["the automatic tick did not start inside its %ss window"
              % int(project.window_s)]
    report = {
        "schema": rc.SCHEMA, "result": "missed", "cutoff_at": at, "label": label,
        "project": project.name, "canon_commit": source.commit,
        "completed_at": now, "window_s": float(project.window_s),
        "host": str(getattr(cfg, "host", "") or ""),
        "state_path": rc.state_path(cfg),
    }
    if failure and at <= failure_at <= now:
        causes.append("the last attempt failed: %s" % failure)
        report["attempt_error"] = failure
    if db is not None:
        train = _train_pause(db, project, now)
        if train:
            causes.append(train)
            report["train"] = train
    report["causes"] = causes
    report["message"] = "; ".join(causes)
    _record_cutoff(slot, at, label, "missed")
    save()
    when = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
    body = (
        "Nexlink : coupure %s du %s MANQUÉE — aucun tag ni déploiement "
        "automatique n'a été produit par le moteur de release.\n"
        "Le tic n'a pas démarré dans sa fenêtre de %ss (état local : %s, hôte %s).\n"
        "Causes connues : %s.\n"
        "Vérifier le minuteur et l'hôte de la coupe nexlink, puis poser le tag "
        "à la main si la version reste à publier."
        % (when.strftime("%H:%MZ"), when.strftime("%d/%m/%Y"),
           int(project.window_s), rc.state_path(cfg), report["host"],
           ", ".join(causes)))
    if db is not None:
        rc.send_report(cfg, db, project, body, report, urgent=True)
    return report


def train_holder(holder) -> bool:
    """#10267: the develop lease is held by a train (`train_store.Ledger`
    owner `train:<runner>`), between two of its landings."""
    return isinstance(holder, str) and holder.startswith("train:")


def _signature_held_candidates(db, project):
    """Snapshot the train's refused signature waits in the release report."""
    if db is None:
        return []
    from functools import partial
    from ... import plan_git, train_candidates
    inventory = train_candidates.Inventory(
        db, project, candidate=partial(plan_git.freeze_candidate,
                                       repo=project.repo, target=project.target))
    rows = inventory.read()["candidates"]
    return [dict(lot=row["work_item_id"], branch=row["branch"],
                 frozen_sha=row["candidate"].get("sha") or "",
                 decisions=[cause for cause in row["causes"]
                            if cause.startswith("retenu : décision #")])
            for row in rows if any(cause.startswith("retenu : décision #")
                                   for cause in row["causes"])]


def _signature_held_text(pending):
    rows = pending.get("signature_held") or []
    text = ("\nLots retenus hors de cette coupe : " + "; ".join(
        "#%s (%s)" % (row["lot"], ", ".join(row["decisions"])) for row in rows) + ".") if rows else ""
    if pending.get("signature_inventory_error"):
        text += "\nInventaire des décisions en attente illisible."
    return text


def _signed_wait_resolved(db, previous):
    """Only a verified owner signature releases an earlier decision wait."""
    from ... import decisions
    for row in previous.get("signature_held") or []:
        for cause in row.get("decisions") or []:
            match = re.search(r"décision #(\d+)", cause)
            if not match:
                continue
            view = decisions.get(db, int(match.group(1)))
            if view and view.get("state") == "answered":
                ok, _ = decisions.verify_proof(db, view)
                if ok:
                    return True
    return False


def _repeat_refusal(cfg, db, project, slot, previous, held, *, at, label,
                    source, now, save, inventory_error=False):
    message = "coupe identique à %s : motif toujours présent (%s)" % (
        previous.get("version") or "?", previous.get("reason") or "aucun contenu nouveau")
    report = dict(schema=rc.SCHEMA, result="skipped", project=project.name,
                  version=previous.get("version") or "unknown", cutoff_at=at,
                  label=label, completed_at=now, canon_commit=source.commit,
                  previous_cut=previous, signature_held=held or previous.get("signature_held") or [],
                  signature_inventory_error=inventory_error,
                  message=message)
    _record_cutoff(slot, at, label, "skipped")
    save()
    rc.write_report(cfg, project, report)
    _announce(cfg, db, project, message + _signature_held_text(report), report,
              urgent=False, info=True, also_info=True)
    return report


def _cut(cfg, db, project, slot, state, rules, source, *, now, at, label, force,
         version, save, force_reason=None, force_authorize=None):
    """Select the base and freeze the candidate of a due slot: `{pending}`,
    or the report of why this tick does not cut.

    #9861 (review #51223): under `packet-merge` the selection runs under the
    develop lease (a packet holding it defers the cut, nothing consumed), the
    slot is read again under it, and only a head green itself (or by its
    packet's tree) is cut: a red or running develop waits, never a release of
    an older green commit (`snapshot` falls back to `last_green`).

    #10267: a train holds the develop lease from one landing to the next
    (#9866: it recomposes at once), so the release never got it after a
    train landed (11/12, 80a86bbf9: `waiting-packet` until a `--force`).
    A train only moves develop by its own promotion, which is the next slot:
    a due, uncut landing is cut beside it, the selection unchanged (head
    green itself or by its packet's tree), its slot read again on the
    selected head (a landing in between waits for its debounce). Any other
    holder still defers.
    """
    packet = rc.packet_trigger(rules) and not force
    beside = False
    with contextlib.ExitStack() as stack:
        if packet:
            lease = stack.enter_context(rc.packet_lease(db, project))
            beside = not lease["held"] and train_holder(lease["holder"])
            if not lease["held"] and not beside:
                return {"trigger": "packet-merge", "result": "waiting-packet",
                        "cutoff_at": at, "label": label, "holder": lease["holder"]}
            at, label = rc.release_slot(project, rules, now, db=db)
            if rc.due(rules, now, slot, project.window_s, slot=(at, label)) is None:
                debounce = float(getattr(rules, "release_debounce_seconds", 0) or 0)
                return {"trigger": "packet-merge", "result": "debounce",
                        "cutoff_at": at, "label": label, "resume_at": at + debounce}
        head, base, main, reading, proof = snapshot(project, fallback=not packet)
        if beside:
            # #10267 (reviews #53788, #53792): without the lease the train may
            # land between `release_slot` and `snapshot`. The slot is the one
            # of the selected head; a newer landing waits for its own debounce.
            merge = rc.last_packet_merge(project.repo, head, PACKET_MERGE_PATTERNS,
                                         db=db, repository=getattr(project, "github", ""))
            moved = (merge["at"], rc.packet_label(merge)) if merge else (0.0, "")
            if moved != (at, label):
                debounce = float(getattr(rules, "release_debounce_seconds", 0) or 0)
                return {"trigger": "packet-merge", "result": "debounce",
                        "cutoff_at": moved[0], "label": moved[1],
                        "resume_at": moved[0] + debounce, "head": head}
        if packet and base != head:
            return rc.packet_head_wait(cfg, db, project, head=head, reading=reading,
                                       at=at, label=label, state=state, state_slot=slot,
                                       started=time.time(), canon_commit=source.commit,
                                       version=None)
        previous = previous_release(project, main)
        skipped = already_cut(project, base, previous)
        if skipped:
            # #6152: never cut a tree a manual (or earlier) cutoff already
            # tagged; the slot is skipped, not missed, before any tag.
            return _skip_cutoff(cfg, db, project, slot, at, label, source,
                                now, save, version=skipped, head=head, base=base)
        try:
            signature_held = _signature_held_candidates(db, project)
            inventory_error = False
        except Exception:
            # This inventory is informational; an unreadable snapshot must not
            # prevent the independently checked release from proceeding.
            signature_held, inventory_error = [], True
        value = choose_version(project, version)
        sha = merge_candidate(project, base, main, version=value, cutoff_at=at)
        last = slot.get("last_candidate")
        override = None
        if last and same_release_content(project.repo, last["sha"], sha):
            resolved = (last.get("result") in ("inconclusive", "refused-preflight") or
                        _signed_wait_resolved(db, last))
            if not resolved:
                if force and (force_reason or "").strip() and callable(force_authorize):
                    try:
                        actor = force_authorize()
                    except Exception as exc:
                        raise rc.ReleaseError("recoupe forcée refusée : %s" % exc) from exc
                    if not actor:
                        raise rc.ReleaseError("recoupe forcée : identité pilote absente")
                    override = dict(actor=actor, reason=force_reason.strip())
                else:
                    return _repeat_refusal(cfg, db, project, slot, last,
                                           signature_held, at=at, label=label,
                                           source=source, now=now, save=save,
                                           inventory_error=inventory_error)
        if rc.same_tree(project.repo, previous, sha):
            # #10051: an empty candidate is skipped here, before its
            # integration branch is pushed or any CI part dispatched. Frozen,
            # the next tick settled it (`pending_already_cut`) and deleted the
            # branch while its runs were still to fetch it (11cu, 11df:
            # "couldn't find remote ref", red runs pausing the train).
            return _skip_cutoff(cfg, db, project, slot, at, label, source,
                                now, save, version=value, head=head, base=base,
                                empty=True)
        previous_pending = slot.get("pending_nexlink")
        if previous_pending is not None:
            _close_preflight_lot(db, previous_pending,
                                 "coupure remplacée par %s" % value)
        _remember_abandoned_integration(project, slot, save, previous_pending)
        pending = slot["pending_nexlink"] = dict(
            schema=rc.SCHEMA, project=project.name,
            version=value, tag=TAG_PREFIX + value, integration="integration/release-" + value,
            head=head, base=base, main=main, sha=sha, cutoff_at=at, label=label,
            previous=previous, empty=rc.same_tree(project.repo, previous, sha),
            canon_commit=source.commit, tree_green=proof, signature_held=signature_held,
            signature_inventory_error=inventory_error,
            repeat_override=override)
        slot["last_candidate"] = dict(sha=sha, version=value, result="pending",
                                      reason="décisions non signées" if signature_held else "aucun contenu nouveau",
                                      signature_held=signature_held, override=override)
        save()
        if previous_pending is not None and slot.get("abandoned_integration"):
            try:
                drop_abandoned(project, slot, save)
            except rc.ReleaseError as dropped:  # retried with the next tick
                print("release: %s" % dropped)
        return {"pending": pending}


def execute(cfg, db, project, *, now, force=False, no_staging=False, version=None,
            force_reason=None, force_authorize=None):
    # #6014: `--no-staging` selects the semver local staging script. The
    # Nexlink model stages only through its closed workflow list, so the flag
    # is ignored here instead of refusing: a host whose elected generic tick
    # still carries the legacy ameesh drop-in can release Nexlink too, and
    # nothing ever *skips* the model's staging.
    with rc._locked(os.path.join(cfg.state_dir, "release", "release.lock")):
        state = rc.load_state(cfg)
        slot = rc.project_state(state, project.name)
        rules, source = rc.compiled_rules(cfg, project.name)
        at, label = rc.release_slot(project, rules, now, db=db)
        save = lambda: rc.save_state(cfg, state)
        # #6039 N4: the handoff name is part of the release configuration;
        # resolve its alias and refuse an unknown agent before any tag, so
        # the attestation actor and the report recipient are the same one.
        if project.staging_handoff:
            project = dataclasses.replace(
                project, staging_handoff=rc.canonical_handoff(
                    cfg, db, project.staging_handoff))
        pending = slot.get("pending_nexlink")
        if (project.staging_handoff and pending is not None and pending.get("handoff")
                and pending["handoff"].get("to") != project.staging_handoff):
            # A frozen cutoff keeps its tag; only its recipient is repaired.
            # A removed configuration leaves the frozen `to` in force.
            pending["handoff"]["to"] = project.staging_handoff
            pending["handoff"]["reported"] = False
            save()
        passed = None
        if pending is not None:
            skip = pending_already_cut(project, pending)
            if skip:
                # #6152: a pending opened before this guard (the real 11av at
                # 10:00Z, base already tagged 11au), or an empty candidate left
                # by an earlier tick, must not resume and tag a tree a release
                # already covers. `_skip_cutoff` records and drops its
                # integration candidate (lease) and records the slot skipped,
                # then a due slot proceeds.
                earlier, empty = skip
                passed = _skip_cutoff(
                    cfg, db, project, slot, pending["cutoff_at"],
                    pending.get("label") or label, source, now, save,
                    version=earlier,
                    head=pending.get("head") or pending["base"],
                    base=pending["base"], empty=empty)
                pending = None
        if pending is not None and pending.get("handoff"):
            _handoff_reannounce(cfg, db, project, pending, save)
            outcome = _handoff_resolution_guarded(cfg, db, project, pending, save)
            if outcome is None:
                return _handoff_waiting(cfg, db, project, pending, at, label, now, save)
            kind, detail = outcome
            if kind == "attested":
                pending["staging_attestation"] = detail
                return _close(cfg, db, project, slot, pending, "released", save)
            # The pilot skipped: this cutoff closes without staging and the due
            # one starts now, even past its window (it was held, not missed).
            pending["handoff_skipped"] = detail
            passed = _close(cfg, db, project, slot, pending, "staging-unattested", save)
            pending = None
        if pending is None:
            if not force and float(slot.get("last_cutoff") or 0) >= at:
                return passed or {"result": "already-recorded", "cutoff_at": at}
            due = rc.due(rules, now, slot, project.window_s, slot=(at, label))
            if not (force or passed) and due is None:
                return {"result": "not-due", "cutoff_at": at}
            if not (force or passed) and due.get("missed"):
                # #7856: a role handover can land the tick on a host whose
                # local state never recorded this cutoff, after another host
                # published its tag. Read the durable fact before alarming;
                # a published tag reconciles the slot, it is not "missed".
                fetch(project)
                published = cutoff_tag(project, at, now,
                                       window_s=project.window_s)
                if published:
                    return _reconciled_cutoff(cfg, db, project, slot, at, label,
                                              source, now, save, published)
                return _missed_cutoff(cfg, db, project, slot, at, label, source,
                                      now, save)
            drop_abandoned(project, slot, save)
            cut = _cut(cfg, db, project, slot, state, rules, source, now=now,
                       at=at, label=label, force=force, version=version, save=save,
                       force_reason=force_reason, force_authorize=force_authorize)
            if "pending" not in cut:
                return cut
            pending = cut["pending"]
        elif version and version != pending["version"]:
            raise rc.ReleaseError("a frozen Nexlink cutoff is already in progress")
        ensure_ref(project, "refs/heads/" + pending["integration"], pending["sha"],
                   slot=slot, save=save, version=pending.get("version") or "")
        fetch(project, pending["integration"])
        if "ci_parts" not in pending:
            planned = ci_plan(project, pending)
            parts, reuse = reused_ci_plan(project, pending, planned["parts"])
            pending["ci_parts"] = parts
            pending["ci_max_inflight"] = planned["max_inflight"]
            if reuse is not None:
                pending["ci_reuse"] = reuse
            save()
        ready = True
        # Honor the release planner's live-parts limit; existing attempts are observed
        # before starting the next wave, without sleeping for their completion.
        active = 0
        for part in pending["ci_parts"]:
            key = "ci/" + part["workflow"]
            if key not in pending.get("dispatches", {}) and active >= pending["ci_max_inflight"]:
                ready = False
                continue
            if not workflow_step(project, pending, part["workflow"],
                                 staging=False, save=save, now=now):
                ready = False
                active += 1
        if not ready:
            return dict(pending, result="waiting-ci")
        if not pending["empty"]:
            stored = pending.get("handoff_preflight")
            handoff_mode = bool(getattr(project, "staging_handoff", "")
                                or pending.get("handoff"))
            guarded = _preflight_valid(project, pending, stored,
                                       handoff_mode=handoff_mode, now=now,
                                       enforce_freshness=True)
            if not guarded:
                try:
                    if handoff_mode:
                        outcome = acquire_inventory_proof(
                            cfg, db, project, pending, now=now, save=save,
                            slot=slot)
                        if outcome.get("waiting"):
                            save()
                            return dict(pending, result="waiting-inventory")
                        proof = outcome["proof"]
                        pending["inventory_proof_sha"] = proof["sha"]
                        pending["handoff_preflight"] = handoff_preflight(
                            project, pending, cfg=cfg, db=db, proof=proof,
                            now=now)
                    else:
                        required = live_pending_requirements(
                            project, pending["sha"])
                        classified = staging_migration_preflight(
                            project, pending, required, cfg=cfg, db=db)
                        pending["handoff_preflight"] = _preflight_payload(
                            required, classified, inventory=INVENTORY_LEDGER,
                            migration_sha=pending["sha"])
                except rc.TransientReleaseError:
                    # #6039 N9: a git timeout or a transient read keeps the
                    # pending for the next tick; it must not close the cutoff in
                    # `refused-preflight` (which would require `--force`).
                    raise
                except subprocess.TimeoutExpired as exc:
                    raise rc.TransientReleaseError(
                        "Nexlink staging handoff preflight unavailable: %s" % exc) from exc
                except (rc.ReleaseError, subprocess.SubprocessError, OSError) as exc:
                    _preflight_refused(cfg, db, project, slot, pending, exc, save, now)
                save()
        pending["pr"] = publish(project, pending)
        save()
        if not pending["empty"] and project.staging_handoff:
            return _handoff_open(cfg, db, project, pending, now, save)
        if not pending["empty"]:
            pending["migration_attestation"] = migration_gate(cfg, project, pending)
            save()
            for workflow in STAGING_WORKFLOWS:
                if not workflow_step(project, pending, workflow, staging=True, save=save, now=now):
                    return dict(pending, result="waiting-staging")
        return _close(cfg, db, project, slot, pending,
                      "empty" if pending["empty"] else "released", save)
