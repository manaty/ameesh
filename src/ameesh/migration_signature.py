# SPDX-License-Identifier: AGPL-3.0-only
"""#11409 (manaty/ameesh#8424): the staging signature, asked at freeze and
required before integration.

Enabled per project by its frozen staging policy (``sign_at_freeze: true`` in
``.ameesh/staging-migrations.json``); a project without the key keeps the
previous behaviour.

* `ask_sums`: a decision request citing a migration file carries the full
  SHA-256 of that file read at the lot's frozen SHA, in the signed field
  (`approved_sha256`), or it is refused. Prose sums are no proof.
* `candidate_refusal`: before a lot enters the integration branch, the
  staging gate itself runs on the lot's frozen tree for the migrations it
  adds; a refusal (missing declaration, missing or unsigned decision) is the
  readable reason the lot is not a candidate.

Read-only: Git reads at exact commits, and the decision proof reader.
"""
from __future__ import annotations

import base64
import hashlib
import json
import posixpath
import re
import subprocess
from urllib.parse import quote

from . import staging_migrations

POLICY_KEY = staging_migrations.SIGN_AT_FREEZE
CAUSE = "staging-signature"

#: A migration file cited in a request: ``NNN_name.sql``, with or without its
#: directory. Rollback files (``*_restore.sql``) are not migrations.
#: Punctuation may follow the name (« …901_x.sql. »): any doubt cites it.
_CITED = re.compile(r"(?<![\w.-])(?:[\w.-]+/)*(\d+_[\w.-]*?\.sql)(?!\w)", re.I)


class SignatureError(ValueError):
    pass


def cited(question: str) -> list[str]:
    """Basenames of the migration files a request names, in order."""
    found = []
    for match in _CITED.finditer(str(question or "")):
        name = match.group(1)
        if not name.endswith("_restore.sql") and name not in found:
            found.append(name)
    return found


def enabled(tree) -> bool:
    """The project policy at this frozen tree asks for it (exact `true`)."""
    return tree.policy().get(POLICY_KEY) is True


def _tree(repo: str, sha: str):
    try:
        return staging_migrations.GitTree(repo, sha)
    except staging_migrations.Refused as exc:
        raise SignatureError("frozen tree %s unreadable: %s" % (sha[:12], exc)) from exc


def _migration_paths(repo: str, sha: str, name: str) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", repo, "ls-tree", "-r", "-z", "--name-only", sha],
        capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise SignatureError("git ls-tree %s failed" % sha[:12])
    return [path for path in proc.stdout.decode("utf-8", "replace").split("\0")
            if path and posixpath.basename(path) == name
            and "migrations" in posixpath.dirname(path).split("/")]


def frozen_sums(repo: str, sha: str, names) -> dict[str, str]:
    """``{path: sha256}`` of each cited migration at `sha`; each name must
    designate exactly one migration file there."""
    tree = _tree(repo, sha)
    sums = {}
    for name in names:
        paths = _migration_paths(repo, sha, name)
        if len(paths) != 1:
            raise SignatureError(
                "%s: %s at the frozen SHA %s" % (
                    name, "absent" if not paths else "ambiguous (%s)" % ", ".join(paths),
                    sha[:12]))
        try:
            sums[paths[0]] = hashlib.sha256(tree.read(paths[0])).hexdigest()
        except staging_migrations.Refused as exc:
            raise SignatureError("%s unreadable at %s: %s" % (paths[0], sha[:12], exc)) from exc
    return sums


def logical_sums(sums: dict[str, str]) -> dict[str, str]:
    """#11421 (§17.4): ``{logical name: sha256}``, the signed form the staging
    gate matches; two cited files with one logical name are refused."""
    named = {}
    for path, digest in sums.items():
        name = staging_migrations.logical_name(path)
        if name in named:
            raise SignatureError("two cited migrations share the logical name %s" % name)
        named[name] = digest
    return named


def delegable_additive_sums(repo: str, sha: str, paths) -> dict[str, str]:
    """Return frozen sums only when every file proves the delegation bounds.

    This check does not authorize a signature: the caller must also establish
    the request's trusted provenance, signer identity, and the other gates.
    """
    tree = _tree(repo, sha)
    try:
        policy = tree.policy()
    except staging_migrations.Refused as exc:
        raise SignatureError("frozen migration policy unreadable: %s" % exc) from exc
    declarations = policy.get("declarations", {})
    if not isinstance(declarations, dict) or not paths:
        raise SignatureError("migration declarations and files are required")
    sums = {}
    for path in paths:
        try:
            data = tree.read(path)
            digest = hashlib.sha256(data).hexdigest()
            declaration = declarations.get(path)
            if not isinstance(declaration, dict) or declaration.get("checksum") != digest:
                raise SignatureError("%s: frozen declaration checksum mismatch" % path)
            if type(declaration.get("lot")) is not int or declaration["lot"] <= 0:
                raise SignatureError("%s: carrier lot required" % path)
            proves_new, proves_revoke = staging_migrations._history_prover(tree, path)
            classification = staging_migrations.classify(
                data.decode("utf-8"), policy, proves_new=proves_new, proves_revoke=proves_revoke)
            if (declaration.get("rejects_previous_writes", False) is not False
                    or (classification.creates_trigger and "rejects_previous_writes" not in declaration)):
                raise SignatureError("%s: previous writes must be accepted" % path)
            if classification.creates_trigger and (
                    not isinstance(declaration.get("previous_writes_justification"), str)
                    or not declaration["previous_writes_justification"].strip()):
                raise SignatureError("%s: trigger justification required" % path)
            if classification.kind != "additive":
                raise SignatureError("%s: migration is not proven additive" % path)
            restore = declaration.get("restore")
            if (not isinstance(restore, str) or not restore.endswith("_restore.sql")
                    or posixpath.isabs(restore) or ".." in restore.split("/")
                    or not tree.read(restore).strip()):
                raise SignatureError("%s: nonempty frozen restore file required" % path)
            sums[path] = digest
        except (staging_migrations.Refused, UnicodeError) as exc:
            raise SignatureError("%s: frozen migration unreadable: %s" % (path, exc)) from exc
    return logical_sums(sums)


def verify_delegable_request(view: dict, repo: str, sha: str, option: str) -> None:
    """Re-derive a staging-only request from the frozen Git tree.

    A request marker or category is not authority: the signed question,
    choices and selected sums must describe only these frozen migrations.
    This check alone does not authorize an answer.
    """
    from . import decisions
    names = cited(view.get("question") or "")
    if not sha or not names or option != "a" or not view.get("lot"):
        raise SignatureError("a frozen migration request and affirmative option are required")
    try:
        if not enabled(_tree(repo, sha)):
            raise SignatureError("frozen project does not enable staging migration signatures")
    except staging_migrations.Refused as exc:
        raise SignatureError("frozen migration policy unreadable: %s" % exc) from exc
    frozen = frozen_sums(repo, sha, names)
    paths = sorted(frozen)
    expected_question = QUESTION % {"lot": view["lot"], "sha": sha[:12],
                                    "files": ", ".join(paths)}
    if view.get("question") != expected_question:
        raise SignatureError("request does not describe exactly the frozen migrations")
    expected_options = decisions.parse_options([
        "a=Staging application granted for these exact sums",
        "b=Refused: the lot does not enter the integration branch"])
    decisions.bind_approved_checksums(expected_options, delegable_additive_sums(repo, sha, paths),
                                      recommend="a")
    if view.get("options") != expected_options or view.get("recommend") != "a":
        raise SignatureError("request choices or frozen sums do not match")


def ask_sums(question: str, approved, *, repo: str | None, frozen_sha: str,
             policy_sha: str | None = None) -> dict[str, str] | None:
    """The sums a request must carry, or None when the rule does not apply.

    Applies when the request cites a migration and the project policy (at the
    frozen SHA, else at `policy_sha`) enables it. Returns the cited files'
    frozen sums keyed by logical name (#11421), bound to the affirmative
    option. Explicit `approved` sums must be exactly those frozen sums. Refuses
    (SignatureError) a cited migration on an unfrozen lot, a file absent from
    the frozen tree, or a mismatch.
    """
    names = cited(question)
    if not names or not repo:
        return None
    sha = frozen_sha or policy_sha
    if not sha:
        return None
    if not enabled(_tree(repo, sha)):
        return None
    if not frozen_sha:
        raise SignatureError(
            "the request cites %s but the lot is not frozen: freeze it first, the "
            "approved SHA-256 is read at the frozen SHA" % ", ".join(names))
    sums = frozen_sums(repo, frozen_sha, names)
    approved = [str(value).strip().lower() for value in approved or ()]
    missing = [path for path, digest in sums.items() if digest not in approved]
    if approved and missing:
        raise SignatureError(
            "--approved-sha256 does not include the frozen SHA-256 of %s (%s): "
            "omit it, ameesh fills it from the frozen SHA"
            % (", ".join(missing), ", ".join(sums[path] for path in missing)))
    extra = sorted(set(approved) - set(sums.values()))
    if extra:
        raise SignatureError(
            "--approved-sha256 %s is not the frozen SHA-256 of a cited migration: "
            "omit it, ameesh fills it from the frozen SHA" % ", ".join(extra))
    return logical_sums(sums)


def _has_commit(repo: str, sha: str) -> bool:
    try:
        return subprocess.run(["git", "-C", repo, "cat-file", "-e", sha + "^{commit}"],
                              capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ISSUE_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#\d+$")


def _repo_slug(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if _REPO_RE.fullmatch(text):
        return text
    try:
        from . import migrations
        return migrations.github_repo(text) or ""
    except Exception:  # noqa: BLE001 - unusual URL: not a repository
        return ""


def _item_slug(item: dict | None) -> str:
    for key in ("issue_ref", "pr_ref"):
        match = _ISSUE_REF_RE.match(str((item or {}).get(key) or "").strip())
        if match and _REPO_RE.fullmatch(match.group(1)):
            return match.group(1)
    return ""


def _project_entries(cfg) -> list[dict]:
    """Declarations naming a project on this host, in reading order: radar,
    release, packet_watch. An unreadable block adds nothing."""
    entries = []
    if cfg is None:
        return entries
    try:
        from . import radar
        projects = radar.settings_of(cfg).projects
    except Exception:  # noqa: BLE001 - unreadable settings: no radar clones
        projects = {}
    for name, project in (projects or {}).items():
        entries.append({
            "source": "radar", "name": str(name),
            "repo": str(getattr(project, "repo", "") or ""),
            "target": str(getattr(project, "target", "") or ""),
            "github": str(getattr(project, "github", "") or ""),
        })
    for source in ("release", "packet_watch"):
        block = getattr(cfg, source, None)
        declared = block.get("projects") if isinstance(block, dict) else None
        if not isinstance(declared, dict):
            continue
        for name, entry in sorted(declared.items()):
            if not isinstance(entry, dict):
                continue
            entries.append({
                "source": source, "name": str(name),
                "repo": str(entry.get("repo") or ""),
                "target": str(entry.get("target") or ""),
                "github": str(entry.get("github") or ""),
            })
    return entries


def _project_slugs(cfg, app: str, entries, item: dict | None = None) -> list[str]:
    slugs: list[str] = []

    def add(value) -> None:
        slug = _repo_slug(value)
        if slug and slug.casefold() not in [known.casefold() for known in slugs]:
            slugs.append(slug)

    want = str(app or "").strip().casefold()
    for entry in entries:
        if entry["name"].strip().casefold() == want:
            add(entry["github"])
    if cfg is not None:
        try:
            from . import plan_github
            add(plan_github.settings_of(cfg).repo_for(app))
        except Exception:  # noqa: BLE001 - unreadable settings: other declarations
            pass
    if not slugs:
        add(_item_slug(item))
    if not slugs:
        import os
        try:
            from . import migrations
            for entry in entries:
                if entry["name"].strip().casefold() != want:
                    continue
                path = os.path.expanduser(entry["repo"])
                if entry["repo"] and os.path.isdir(path):
                    add(migrations.origin_repo(path))
        except Exception:  # noqa: BLE001 - unreadable origin: no slug
            pass
    return slugs


def _matched_entries(entries, app: str, slugs) -> list[dict]:
    want = str(app or "").strip().casefold()
    keys = {slug.casefold() for slug in slugs}
    matched = []
    for entry in entries:
        github = _repo_slug(entry["github"])
        if entry["name"].strip().casefold() == want or (
                github and github.casefold() in keys):
            matched.append(entry)
    return matched


def _declared_clones(cfg, app: str, item: dict | None = None) -> list[tuple[str, str]]:
    """(clone path, declared target) of the project's local clones declared on
    this host: radar, release then packet_watch, plus radar's private clone
    and a checkout declared for the project's GitHub repository."""
    import os
    entries = _project_entries(cfg)
    slugs = _project_slugs(cfg, app, entries, item)
    matched = _matched_entries(entries, app, slugs)
    if not matched and slugs:
        try:
            from . import migrations
            wanted = {slug.casefold() for slug in slugs}
            for entry in entries:
                if not entry["repo"]:
                    continue
                origin = migrations.origin_repo(os.path.expanduser(entry["repo"]))
                if origin and migrations.repo_key(origin) in wanted:
                    matched.append(entry)
        except Exception:  # noqa: BLE001 - unreadable origin: next clone
            pass
    paths: list[tuple[str, str]] = []

    def add(value, target="") -> None:
        text = os.path.expanduser(str(value or "").strip())
        if text and os.path.isdir(text) and all(path != text for path, _ in paths):
            paths.append((text, str(target or "")))

    for entry in matched:
        add(entry["repo"], entry["target"])
    if cfg is not None and getattr(cfg, "state_dir", ""):
        try:
            from . import radar
            names = [app] + [entry["name"] for entry in matched
                             if entry["source"] == "radar"]
            for name in names:
                if not name:
                    continue
                target = next((entry["target"] for entry in matched
                               if entry["name"] == name), "")
                add(radar.clone_dir(cfg, name), target)
        except Exception:  # noqa: BLE001 - no private clone directory
            pass
    if slugs and cfg is not None:
        try:
            from . import migrations
            for slug in slugs:
                found = migrations.checkout_for(slug, cfg)
                if found:
                    add(found)
        except Exception:  # noqa: BLE001 - unreadable declarations: no checkout
            pass
    return paths


def _project_target(cfg, app: str, slugs, item: dict | None = None) -> str:
    try:
        from . import intake_neighbors
        target = intake_neighbors.project_target(
            cfg, app, slugs[0] if slugs else "")
    except Exception:  # noqa: BLE001 - unreadable target declaration
        target = ""
    target = str(target or "").strip()
    if target:
        return target
    branch = (item or {}).get("branch_target")
    return branch.strip() if isinstance(branch, str) else ""


def lot_repository(cfg, app: str, sha: str) -> str | None:
    """A local clone of the lot's project holding `sha`: a clone declared on
    this host (radar, release, packet_watch), else the radar's private clone;
    None when none has it (a host without the project cannot apply the rule,
    the gate still does)."""
    import os
    if not sha:
        return None
    for repo, _target in _declared_clones(cfg, app):
        if repo and os.path.isdir(repo) and _has_commit(repo, sha):
            return repo
    return None


def _github_read(cfg, path: str):
    from . import github_cli
    return github_cli.read_path(cfg, path)


def _github_target_sha(cfg, slug: str, target: str) -> str:
    ref = str(target or "").strip()
    for prefix in ("refs/remotes/origin/", "refs/heads/", "origin/"):
        if ref.startswith(prefix):
            ref = ref[len(prefix):]
            break
    if not ref or ref == "HEAD":
        data = _github_read(cfg, "/repos/%s" % slug)
        branch = data.get("default_branch") if isinstance(data, dict) else None
        if not isinstance(branch, str) or not branch.strip():
            raise ValueError("default branch unreadable")
        ref = branch.strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
        return ref.lower()
    if any(char.isspace() for char in ref):
        raise ValueError("invalid target ref")
    data = _github_read(cfg, "/repos/%s/commits/%s" % (slug, quote(ref, safe="")))
    sha = data.get("sha") if isinstance(data, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("commit SHA unreadable")
    return sha


def _github_policy_enabled(cfg, slug: str, sha: str) -> bool:
    path = "/repos/%s/contents/%s?ref=%s" % (
        slug, quote(staging_migrations.POLICY_PATH, safe="/"), quote(sha, safe=""))
    try:
        data = _github_read(cfg, path)
    except Exception as exc:  # noqa: BLE001 - only an absent policy file is off
        if getattr(exc, "status", None) == 404:
            return staging_migrations.load_policy(None).get(POLICY_KEY) is True
        raise
    if isinstance(data, str):
        return staging_migrations.load_policy(data).get(POLICY_KEY) is True
    if not isinstance(data, dict):
        raise ValueError("policy response unreadable")
    encoding = data.get("encoding")
    content = data.get("content")
    if "content" not in data and "encoding" not in data and "schema" in data:
        return staging_migrations.load_policy(
            json.dumps(data)).get(POLICY_KEY) is True
    if encoding not in (None, "base64") or not isinstance(content, str):
        raise ValueError("policy response unreadable (encoding %r)" % (encoding,))
    if encoding is None and content.lstrip().startswith("{"):
        text = content
    else:
        try:
            text = base64.b64decode(content).decode("utf-8")
        except (ValueError, UnicodeError) as exc:
            raise ValueError("policy content unreadable") from exc
    return staging_migrations.load_policy(text).get(POLICY_KEY) is True


def _remote_target_rule(cfg, app: str, item: dict | None = None):
    """(readable, enabled, reason) of the project's migration rule at its
    target, read through the GitHub API when no local clone holds the target.
    An unreadable target (missing repository declaration, API error, invalid
    policy) is not a disabled rule: it stays in doubt."""
    if cfg is None:
        return False, False, "no configuration on this host"
    entries = _project_entries(cfg)
    slugs = _project_slugs(cfg, app, entries, item)
    if not slugs:
        return False, False, (
            "no GitHub repository declared for %s (github.projects, or "
            "radar/release/packet_watch projects)" % (app or "?"))
    slug = slugs[0]
    target = _project_target(cfg, app, slugs, item)
    if not target:
        for entry in _matched_entries(entries, app, slugs):
            if entry["target"]:
                target = entry["target"]
                break
    try:
        sha = _github_target_sha(cfg, slug, target or "origin/HEAD")
        enabled = _github_policy_enabled(cfg, slug, sha)
    except Exception as exc:  # noqa: BLE001 - unreadable target: doubt, refused
        return False, False, "GitHub %s at %s unreadable (%s)" % (
            slug, target or "origin/HEAD", exc)
    return True, enabled, ""


def ask_for_lot(cfg, db, item: dict, question: str, approved) -> dict[str, str] | None:
    """`ask_sums` for a work item: its frozen SHA, its project's clone."""
    from . import freeze_gate
    if not cited(question):
        return None
    frozen = freeze_gate.frozen_head(db, int(item["id"]))
    if not frozen:
        # An unfrozen lot: the project's rule is read on its target, and the
        # request is refused if the rule applies there. A target that cannot
        # be read leaves the rule in doubt: refused too (B2 ameesh-cx2).
        app = str(item.get("app") or "")
        repo = _target_repository(cfg, app, item)
        if repo is not None:
            return ask_sums(question, approved, repo=repo[0], frozen_sha="",
                            policy_sha=repo[1])
        readable, enabled, reason = _remote_target_rule(cfg, app, item)
        if not readable:
            host = str(getattr(cfg, "host", "") or "") or "?"
            name = app or "?"
            raise SignatureError(
                "the request cites %s but the project %s cannot be read on its "
                "target (host %s; configuration or clone unavailable: declare "
                "radar.projects.%s.repo, release.projects.%s.repo or "
                "packet_watch.projects.%s.repo, or authenticate github.projects"
                ".%s with a GitHub token/gh; %s): whether its signed sums are "
                "required is unknown"
                % (", ".join(cited(question)), name, host, name, name, name,
                   name, reason))
        if enabled:
            raise SignatureError(
                "the request cites %s but the lot is not frozen: freeze it "
                "first, the approved SHA-256 is read at the frozen SHA"
                % ", ".join(cited(question)))
        return None
    repo = lot_repository(cfg, str(item.get("app") or ""), frozen)
    if repo is None:
        raise SignatureError(
            "the request cites %s: frozen SHA %s not found in a local clone of %s, "
            "the approved SHA-256 cannot be read" % (
                ", ".join(cited(question)), frozen[:12], item.get("app") or "?"))
    return ask_sums(question, approved, repo=repo, frozen_sha=frozen)


def _target_repository(cfg, app: str, item: dict | None = None):
    import os
    from . import radar
    entries = _project_entries(cfg)
    slugs = _project_slugs(cfg, app, entries, item)
    target = _project_target(cfg, app, slugs, item)
    for repo, declared in _declared_clones(cfg, app, item):
        use = target or declared or "origin/HEAD"
        if not os.path.isdir(repo):
            continue
        try:
            sha = radar.target_commit(repo, use)[0]
        except Exception:  # noqa: BLE001 - unreadable target: next clone
            sha = None
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
            return repo, sha
    return None


def candidate_refusal(repo: str, base: str, head: str, project, *,
                      connection=None, cfg=None) -> str | None:
    """Readable reason the staging gate will refuse this lot's migrations, or
    None. Runs only when the project policy at `head` enables the rule."""
    from . import packet_candidates, train_migrations
    from .db import DbError
    try:
        tree = _tree(repo, head)
    except SignatureError as exc:
        return "%s: %s" % (CAUSE, exc)
    if not enabled(tree):
        return None
    layout = train_migrations.layout(project)
    if layout is None:
        return None
    try:
        added = packet_candidates.added_migrations(repo, base, head, layout.directory)
    except packet_candidates.CandidateError as exc:
        return "%s: added migrations unreadable (%s)" % (CAUSE, exc)
    paths = sorted(path for group in added.values() for path in group)
    if not paths:
        return None
    try:
        report = staging_migrations.check_inventory(
            repo, head, getattr(project, "name", ""), paths, cfg=cfg, connection=connection,
            allow_deferrals=True)
    except (staging_migrations.Refused, UnicodeError) as exc:
        return "%s: %s" % (CAUSE, exc)
    except DbError as exc:
        # No verdict without the proof store: the lot waits, never passes.
        return "%s: decision proof store unreadable (%s)" % (CAUSE, exc)
    refused = [row.get("reason") or row.get("path") for row in report.get("files") or ()
               if not row.get("allowed")]
    if not refused:
        return None
    return ("%s: the staging gate would refuse it — %s; ask the signature with "
            "`ameesh decide ask --lot <lot>` citing the migration (sums filled at "
            "the frozen SHA): the gate finds it by the file's sum, the declaration "
            "in %s names no decision" % (CAUSE, " | ".join(refused),
                                          staging_migrations.POLICY_PATH))


QUESTION = ("Staging migrations of work item #%(lot)s, frozen %(sha)s: %(files)s. "
            "The staging gate requires the owner's signed agreement for these exact "
            "files (SHA-256 at the frozen SHA, in the signed field of option a).")


def _pending_covers(db, lot: int, sums: dict[str, str]) -> bool:
    """A pending request of the lot already signs exactly these named sums."""
    from . import decisions, storage
    for row in storage.of(db).decisions.pending_for_lot(str(lot)):
        view = decisions.view_of(row)
        if any(staging_migrations.staging_signed_sums(option) == sums
               for option in view.get("options") or ()):
            return True
    return False


def request_at_freeze(cfg, db, item: dict, sha: str, *, repo: str | None = None,
                      actor: str = "") -> dict | None:
    """§17 (#11409): at freeze, alongside the review designation, request the
    signature the staging gate will require, sums in the signed field.

    Applies only when the project policy at `sha` enables `sign_at_freeze`
    and the gate refuses at least one migration the lot adds. Idempotent: a
    pending request carrying the same sums is not repeated. Returns the
    decision view, or None when nothing is requested."""
    import os
    from . import decisions, radar, train_migrations
    app = str(item.get("app") or "")
    try:
        project = radar.settings_of(cfg).projects.get(app)
    except Exception:  # noqa: BLE001 - no project: the candidate gate refuses later
        return None
    if project is None:
        return None
    repo = repo if repo and os.path.isdir(repo) and _has_commit(repo, sha) \
        else lot_repository(cfg, app, sha)
    if repo is None or not enabled(_tree(repo, sha)):
        return None
    layout = train_migrations.layout(project)
    target = radar.target_commit(repo, item.get("branch_target") or project.target
                                 or "origin/HEAD")[0]
    if layout is None or not target:
        return None
    from . import packet_candidates
    added = packet_candidates.added_migrations(repo, target, sha, layout.directory)
    paths = sorted(path for group in added.values() for path in group)
    if not paths:
        return None
    # #11463: a covered additive migration needs no request; its reviews are
    # not rendered yet at freeze, the candidate gate requires them later.
    report = staging_migrations.check_inventory(repo, sha, app, paths, cfg=cfg,
                                                connection=db, allow_deferrals=True,
                                                programme_reviews=False)
    refused = [row["path"] for row in report.get("files") or () if not row.get("allowed")]
    if not refused:
        return None
    names = [posixpath.basename(path) for path in refused]
    sums = logical_sums(frozen_sums(repo, sha, names))
    if _pending_covers(db, int(item["id"]), sums):
        return None
    question = QUESTION % {"lot": item["id"], "sha": sha[:12], "files": ", ".join(refused)}
    return decisions.ask(
        cfg, db, requester=actor or str(item.get("assignee") or ""), question=question,
        options=["a=Staging application granted for these exact sums",
                 "b=Refused: the lot does not enter the integration branch"],
        recommend="a", why="requested at freeze, alongside the reviews (§17)",
        lot=str(item["id"]), needs_signature=True)
