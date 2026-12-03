# SPDX-License-Identifier: AGPL-3.0-only
"""#9725 — producer and consumer of a builder workspace.

A mediated builder Job cannot see the runner's filesystem, and it must never
receive a forge credential: the tree at the admitted head is prepared on the
host, served once to the Job's init container through the relay, and verified
there before the turn starts.  The result is written by the turn into a second
PVC and read by the host only after the Job has finished.

The wire is deliberately small:

* :func:`prepare` writes a shallow, self-contained git bundle of the admitted
  head in a private per-turn spool directory (0700, bundle 0600, bounded
  size).  The shallow boundary is the admitted commit itself, so the bundle
  carries exactly the tree the turn is allowed to modify.
* :func:`issue` stores only the SHA-256 of a random workspace bearer, bound to
  the live sandbox turn; :meth:`Tokens.verify` deletes it on first use.  The bearer is
  read-only: the relay route only answers ``GET .../workspace/<turn>/bundle``.
* :func:`serve` streams the bundle once and removes the spool, so a replayed
  request finds neither the token nor the file.  :func:`prune` is the TTL
  fallback for a Job that never fetched.
* :data:`PRODUCER_SCRIPT` runs in the init container (the admitted turn image,
  which must carry ``git`` and ``curl``): it downloads the bundle with the
  single-use bearer, runs ``git bundle verify``, clones it, checks
  ``HEAD == admitted SHA`` and only then lets the turn start.
* :data:`CONSUMER_SCRIPT` runs after the Job in a short-lived Pod that mounts
  the result PVC and prints the bounded result to its log; the provider reads
  that log and writes the files on the host.

Only a relay and a runner sharing one host (and one Unix user) can read the
spool.  :func:`is_local_url` is the explicit precondition: a remote relay URL
is refused before any bundle exists (``workspace-host-mismatch``), because the
spool is not reachable from another machine.  No forge token is ever copied
into the Job: the repository is only named by its public origin URL, and the
bundle is built on the host with the host's own credentials.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import pathlib
import re
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import urllib.parse

from . import relay as relay_mod, sandbox_relay
from .platform import host as platform_host
from .storage.postgres import sandbox as s1

#: prefix of a workspace bearer (distinct from the model relay's ``amsb1.``)
PREFIX = "amsw1."
_TOKEN = re.compile(r"amsw1\.[A-Za-z0-9_-]{43}\Z")

SCOPE_SCHEMA = "ameesh-sandbox-scope/1"
REPOSITORY = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?/"
    r"[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?$")
SHA = re.compile(r"^[0-9a-f]{40}$")
#: a turn id is also a Kubernetes label value (JobIdentity enforces the same)
TURN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?$")

TURN_MAX = 63
BUNDLE_NAME = "workspace.bundle"
MANIFEST_NAME = "manifest.json"
MAX_BUNDLE_BYTES = 256 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_DIFF_BYTES = 8 * 1024 * 1024
MAX_STATUS_BYTES = 1024 * 1024
MAX_META_BYTES = 64 * 1024
#: TTL of a spool the Job never fetched; the turn deadline also bounds it
SPOOL_TTL_S = 24 * 3600


class WorkspaceError(ValueError):
    """A workspace value or operation is refused before any Job exists."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def scope_problems(scope) -> list[str]:
    """Structural checks of the admitted scope; the head is mandatory."""
    out = []
    if not isinstance(scope, dict):
        return ["scope must be a mapping"]
    if scope.get("schema") != SCOPE_SCHEMA:
        out.append("scope.schema must be %s" % SCOPE_SCHEMA)
    repository = scope.get("repository")
    if not isinstance(repository, str) or not REPOSITORY.match(repository):
        out.append("scope.repository must be `owner/name`")
    head = scope.get("head")
    if not isinstance(head, str) or not SHA.match(head):
        out.append("scope.head must be a 40-character lowercase SHA")
    pr = scope.get("pr")
    if pr is not None and (isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0):
        out.append("scope.pr must be a positive integer")
    base = scope.get("base")
    if base is not None and (not isinstance(base, str) or not base):
        out.append("scope.base must be a non-empty string")
    return out


def repository_of(remote: str) -> str:
    """Normalize a git remote URL to ``owner/name`` (lowercase), or ``""``."""
    text = str(remote or "").strip()
    if not text:
        return ""
    text = re.sub(r"^git@[^:]+:", "", text)
    text = re.sub(r"^(?:https?|ssh)://[^/]+/", "", text)
    text = text.strip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text.lower() if REPOSITORY.match(text) else ""


def _git(repo: str, *args, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True,
        timeout=timeout, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))


def _check_private_dir(path: str) -> None:
    """The spool is 0700 and owned by this process: no other user may read it."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise WorkspaceError("workspace-spool-insecure")


def _turn_dir(root: str, turn_id: str) -> str:
    if (not isinstance(turn_id, str) or not TURN.match(turn_id)
            or len(turn_id) > TURN_MAX):
        raise WorkspaceError("workspace-turn-invalid")
    return os.path.join(root, turn_id)


def is_local_url(url: str) -> bool:
    """True only when the relay URL resolves to an address of this host.

    The spool is a local directory: a relay reached through another machine
    cannot read it, so it is refused before a bundle is built.  Every resolved
    address must be local (a mixed answer is not trusted); loopback is local.
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment):
        return False
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 80,
                                   type=socket.SOCK_STREAM)
    except OSError:
        return False
    addresses = {info[4][0].split("%")[0] for info in infos}
    if not addresses:
        return False
    local = platform_host.local_addresses()
    for raw in addresses:
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            return False
        if address.is_loopback:
            continue
        if address not in local:
            return False
    return True


def build_bundle(package: str, head: str, destination: str,
                 *, max_bytes: int = MAX_BUNDLE_BYTES) -> dict:
    """Write a shallow bundle of ``head`` and return its manifest fields.

    A full-history bundle of a large repository is needlessly big, and git has
    no ``--depth`` on ``bundle create``.  A temporary shallow clone at the
    admitted head is therefore built first; the bundle contains that commit,
    its tree and its blobs, and the receiver marks the commit shallow.  The
    commit object is the admitted one, so ``HEAD == head`` proves the tree.
    """
    if not isinstance(package, str) or not os.path.isabs(package):
        raise WorkspaceError("workspace-repository-invalid")
    if not isinstance(head, str) or not SHA.match(head):
        raise WorkspaceError("workspace-head-invalid")
    if not os.path.isdir(package):
        raise WorkspaceError("workspace-repository-missing")
    if _git(package, "rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
        raise WorkspaceError("workspace-repository-invalid")
    if _git(package, "cat-file", "-e", head + "^{commit}").returncode != 0:
        raise WorkspaceError("workspace-head-missing")

    work = tempfile.mkdtemp(prefix=".build-", dir=os.path.dirname(destination))
    branch = "ameesh-workspace-" + secrets.token_hex(8)
    clone_dir = os.path.join(work, "clone")
    try:
        if _git(package, "update-ref", "refs/heads/" + branch, head).returncode != 0:
            raise WorkspaceError("workspace-head-missing")
        uri = urllib.parse.urlsplit(pathlib.Path(package).resolve().as_uri())
        try:
            created = subprocess.run(
                ["git", "clone", "--quiet", "--no-local", "--depth=1",
                 "--branch", branch, uri.geturl(), clone_dir],
                capture_output=True, text=True, timeout=300,
                env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        finally:
            _git(package, "update-ref", "-d", "refs/heads/" + branch)
        if created.returncode != 0:
            raise WorkspaceError("workspace-bundle-failed")
        if _git(clone_dir, "rev-parse", "HEAD").stdout.strip() != head:
            raise WorkspaceError("workspace-head-mismatch")
        temporary = os.path.join(work, BUNDLE_NAME)
        if _git(clone_dir, "bundle", "create", temporary, "HEAD",
                timeout=300).returncode != 0:
            raise WorkspaceError("workspace-bundle-failed")
        # Verify in an empty repository: the bundle must be self-contained.
        verify = os.path.join(work, "verify.git")
        if (subprocess.run(["git", "init", "--quiet", "--bare", verify],
                           capture_output=True, text=True, timeout=60).returncode != 0
                or _git(verify, "bundle", "verify", temporary).returncode != 0):
            raise WorkspaceError("workspace-bundle-invalid")
        info = os.stat(temporary)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise WorkspaceError("workspace-bundle-invalid")
        if info.st_size > max_bytes:
            raise WorkspaceError("workspace-bundle-too-large")
        with open(temporary, "rb") as stream:
            digest = hashlib.sha256()
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        return {"sha256": digest.hexdigest(), "size": info.st_size}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def prepare(*, repo: str, turn_id: str, scope: dict, relay_url: str, root: str,
            expires_ts: float | None = None,
            max_bytes: int = MAX_BUNDLE_BYTES) -> dict:
    """Build the per-turn bundle in a private spool, or refuse before any IO.

    The caller (runner) passes its own worktree and the admitted scope.  A
    remote relay is refused first: only a relay on this host could read the
    spool.  A retry with the same turn id starts from a clean directory, so a
    stale workspace from a previous attempt can never be mounted again.
    """
    if not is_local_url(relay_url):
        raise WorkspaceError("workspace-host-mismatch")
    problems = scope_problems(scope)
    if problems:
        raise WorkspaceError("workspace-scope-invalid")
    repository = scope["repository"]
    head = scope["head"]
    if repository_of(_git(repo, "remote", "get-url", "origin").stdout.strip()) != repository.lower():
        raise WorkspaceError("workspace-repository-mismatch")
    _check_private_dir(root)
    # A crashed prepare/build may leave a staging directory behind; the TTL
    # sweep runs here too so a builder start is enough to reclaim it.
    prune(root)
    final = _turn_dir(root, turn_id)
    staging = tempfile.mkdtemp(prefix=".prepare-", dir=root)
    try:
        bundle = os.path.join(staging, BUNDLE_NAME)
        built = build_bundle(repo, head, bundle, max_bytes=max_bytes)
        manifest = {
            "schema": "ameesh-workspace-bundle/1",
            "turn_id": turn_id,
            "repository": repository,
            "head": head,
            "sha256": built["sha256"],
            "size": built["size"],
            "created_ts": time.time(),
            "expires_ts": expires_ts,
        }
        path = os.path.join(staging, MANIFEST_NAME)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(manifest, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.lexists(final):
            discard(root, turn_id)
        os.replace(staging, final)
        staging = None
        return {
            "turn_id": turn_id,
            "repository": repository,
            "head": head,
            "spool": final,
            "bundle": os.path.join(final, BUNDLE_NAME),
            "sha256": built["sha256"],
            "size": built["size"],
        }
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def discard(root: str, turn_id: str) -> bool:
    """Remove one turn's spool; never follows a symlink out of the root."""
    try:
        target = _turn_dir(root, turn_id)
    except WorkspaceError:
        return False
    if not os.path.lexists(target):
        return False
    if os.path.islink(target):
        os.unlink(target)
        return True
    if not os.path.isdir(target):
        os.unlink(target)
        return True
    shutil.rmtree(target, ignore_errors=True)
    return True


def prune(root: str, *, now: float | None = None, ttl_s: float = SPOOL_TTL_S) -> int:
    """Remove spools older than ``ttl_s`` (the Job never fetched the bundle)."""
    if not isinstance(root, str) or not os.path.isdir(root):
        return 0
    current = time.time() if now is None else float(now)
    removed = 0
    try:
        entries = os.listdir(root)
    except OSError:
        return 0
    for name in entries:
        path = os.path.join(root, name)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            continue
        if name.startswith("."):
            # `tempfile.mkdtemp` leaves `.prepare-*` (and `.build-*` from a
            # direct bundle) after a hard crash; those are private staging
            # directories, never turn ids, and expire like a spool.
            if not name.startswith((".prepare-", ".build-")):
                continue
        if current - info.st_mtime < ttl_s:
            continue
        if name.startswith("."):
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        elif discard(root, name):
            removed += 1
    return removed


def issue(db, *, agent: str, owner: str, epoch: int, turn_id: str, host: str):
    """Return a single-use bearer bound to the live turn, never a caller claim."""
    token = PREFIX + secrets.token_urlsafe(32)
    with db.transaction() as tx:
        identity = sandbox_relay.live_identity(tx, turn_id, agent, owner, epoch, host)
        tx.execute(
            "insert into sandbox_workspace_tokens (token_sha256,turn_id,host)"
            " values (%s,%s,%s)",
            (hashlib.sha256(token.encode()).hexdigest(), turn_id, host))
    return token, identity


class Tokens:
    """Verify and consume a workspace bearer exactly once."""

    def __init__(self, db):
        self.db = db

    def verify(self, token):
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise relay_mod.TokenError("workspace token required")
        digest = hashlib.sha256(token.encode()).hexdigest()
        try:
            with self.db.transaction() as tx:
                rows = tx.query(
                    "delete from sandbox_workspace_tokens"
                    " where token_sha256 = %s returning turn_id,host", (digest,))
                if len(rows) != 1:
                    raise relay_mod.TokenError("unknown workspace token")
                row = rows[0]
                turn = tx.query(
                    "select agent,owner,lease_epoch from sandbox_turns"
                    " where turn_id = %s", (row["turn_id"],))
                if len(turn) != 1:
                    raise relay_mod.TokenError("unknown workspace turn")
                return sandbox_relay.live_identity(
                    tx, row["turn_id"], turn[0]["agent"], turn[0]["owner"],
                    turn[0]["lease_epoch"], row["host"])
        except s1.Refusal as exc:
            raise relay_mod.TokenError(exc.code) from None


def purge(db, *, days: int, limit: int = 1000) -> int:
    """Delete unused workspace digests of turns long past their deadline."""
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError("retention days must be a positive integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("purge limit must be a positive integer")
    with db.transaction() as tx:
        rows = tx.query(
            "delete from sandbox_workspace_tokens t"
            " where t.token_sha256 in ("
            "   select t2.token_sha256 from sandbox_workspace_tokens t2"
            "   join sandbox_turns s on s.turn_id = t2.turn_id"
            "   where s.deadline_ts < clock_timestamp() - make_interval(days => %s)"
            "   order by t2.token_sha256 limit %s)"
            " returning t.token_sha256", (int(days), int(limit)))
        return len(rows)


def serve(handler, root: str, turn_id: str, *,
          max_bytes: int = MAX_BUNDLE_BYTES) -> None:
    """Stream the turn's bundle once, then remove the spool.

    The token has already been consumed by the caller, so a failed or partial
    transfer is not retried: the turn fails closed and a retry is a new turn.
    """
    if not root:
        raise WorkspaceError("workspace-spool-unavailable")
    target = os.path.join(_turn_dir(root, turn_id), BUNDLE_NAME)
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        discard(root, turn_id)
        raise WorkspaceError("workspace-bundle-missing") from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_size <= 0
                or info.st_size > max_bytes):
            raise WorkspaceError("workspace-bundle-invalid")
        manifest = {}
        try:
            with open(os.path.join(os.path.dirname(target), MANIFEST_NAME),
                      encoding="utf-8") as stream:
                manifest = json.load(stream)
        except (OSError, ValueError):
            manifest = {}
        if manifest.get("head") and not SHA.match(str(manifest["head"])):
            manifest = {}
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(info.st_size))
        handler.send_header("Cache-Control", "no-store")
        if manifest:
            handler.send_header("X-Ameesh-Workspace-Head", str(manifest["head"]))
            if isinstance(manifest.get("sha256"), str):
                handler.send_header("X-Ameesh-Workspace-Sha256", manifest["sha256"])
        handler.end_headers()
        remaining = info.st_size
        while remaining:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                # Une lecture courte après les en-têtes ne peut plus être un
                # refus : la connexion est coupée, le pod échoue, rien n'est
                # rejoué (le jeton est déjà consommé).
                handler.close_connection = True
                return
            remaining -= len(chunk)
            handler.wfile.write(chunk)
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        os.close(fd)
        discard(root, turn_id)


#: Init-container script.  The turn image is admitted and already has to run
#: git (the workspace is a checkout), so it carries git; curl is the narrowest
#: HTTP client with a bounded body.  No secret is copied to the workspace.
PRODUCER_SCRIPT = r'''set -eu
umask 077
for name in AMEESH_WORKSPACE_HEAD AMEESH_WORKSPACE_REPOSITORY AMEESH_WORKSPACE_BUNDLE_URL AMEESH_WORKSPACE_MAX_BYTES AMEESH_WORKSPACE_TARGET AMEESH_RESULT_TARGET; do
    eval "value=\${$name:-}"
    [ -n "$value" ] || { echo "ameesh workspace: missing $name" >&2; exit 1; }
done
case "$AMEESH_WORKSPACE_HEAD" in
    *[!0-9a-f]*|"") echo "ameesh workspace: invalid head" >&2; exit 1 ;;
esac
[ "${#AMEESH_WORKSPACE_HEAD}" -eq 40 ] || { echo "ameesh workspace: invalid head" >&2; exit 1; }
secret_dir="${AMEESH_SECRET_DIR:-/secret}"
token=$(cat "$secret_dir/workspace_token") || { echo "ameesh workspace: token missing" >&2; exit 1; }
[ -n "$token" ] || { echo "ameesh workspace: token empty" >&2; exit 1; }
tmp=$(mktemp -d /tmp/ameesh-workspace.XXXXXX)
trap 'rm -rf "$tmp"' EXIT HUP INT TERM
curl -fsS --proto '=http,https' --max-time 600 -H "Authorization: Bearer $token" -o "$tmp/workspace.bundle" "$AMEESH_WORKSPACE_BUNDLE_URL"
size=$(wc -c < "$tmp/workspace.bundle")
[ "$size" -le "$AMEESH_WORKSPACE_MAX_BYTES" ] || { echo "ameesh workspace: bundle too large" >&2; exit 1; }
git init -q --bare "$tmp/verify.git"
git -C "$tmp/verify.git" bundle verify "$tmp/workspace.bundle" >/dev/null 2>&1 || { echo "ameesh workspace: bundle invalid" >&2; exit 1; }
rm -rf -- "$AMEESH_WORKSPACE_TARGET"
mkdir -p -- "$(dirname -- "$AMEESH_WORKSPACE_TARGET")"
git clone -q --no-checkout "$tmp/workspace.bundle" "$AMEESH_WORKSPACE_TARGET"
git -C "$AMEESH_WORKSPACE_TARGET" checkout -q --detach "$AMEESH_WORKSPACE_HEAD"
actual=$(git -C "$AMEESH_WORKSPACE_TARGET" rev-parse HEAD)
[ "$actual" = "$AMEESH_WORKSPACE_HEAD" ] || { echo "ameesh workspace: head mismatch" >&2; exit 1; }
printf '%s\n' "$AMEESH_WORKSPACE_HEAD" > "$AMEESH_WORKSPACE_TARGET/.git/shallow"
git -C "$AMEESH_WORKSPACE_TARGET" remote set-url origin "https://github.com/$AMEESH_WORKSPACE_REPOSITORY.git"
rm -rf -- "$AMEESH_RESULT_TARGET"
mkdir -p -- "$AMEESH_RESULT_TARGET"
chmod 0770 -- "$AMEESH_RESULT_TARGET"
'''

#: Result Pod script.  The copy image is distroless python: no shell, no git,
#: no network.  It reads only the result PVC and prints one bounded JSON line.
CONSUMER_SCRIPT = r'''import base64, json, os, sys
root = os.environ["AMEESH_RESULT_ROOT"]
sub = os.environ["AMEESH_RESULT_SUB"]
limit = int(os.environ["AMEESH_RESULT_MAX"])
def read(name, cap):
    path = os.path.join(root, sub, name)
    with open(path, "rb") as stream:
        data = stream.read(cap + 1)
    if len(data) > cap:
        raise SystemExit(name + " too large")
    return data
try:
    meta = json.loads(read("meta.json", 65536).decode("utf-8"))
    status = read("status.txt", 1048576)
    diff = read("diff.patch", 8388608)
except (OSError, ValueError, UnicodeError) as exc:
    sys.stderr.write("ameesh workspace result: %s\n" % type(exc).__name__)
    raise SystemExit(1)
out = {"schema": "ameesh-workspace-result/1", "meta": meta,
       "status": base64.b64encode(status).decode("ascii"),
       "diff": base64.b64encode(diff).decode("ascii")}
raw = json.dumps(out, separators=(",", ":"))
if len(raw) > limit:
    raise SystemExit("result too large")
sys.stdout.write(raw)
'''
