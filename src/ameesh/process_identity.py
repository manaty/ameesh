# SPDX-License-Identifier: AGPL-3.0-only
"""Identity of the running installation, captured once for presence readings."""
from __future__ import annotations

import json
import re
import sys
import uuid
from importlib import metadata
from pathlib import Path

from . import version


def _commit(prefix: str, direct_url: str | None) -> str | None:
    # Staging uses immutable venv-<commit>[-<interpreter>] directories.  Use
    # the process's resolved prefix, never the mutable venv-courant symlink.
    name = Path(prefix).resolve().name
    match = re.fullmatch(r"venv-([0-9a-f]{7,40})(?:-[0-9a-f]{7,40})?", name)
    if match:
        return match.group(1)
    try:
        info = json.loads(direct_url or "{}")
        value = info.get("vcs_info", {}).get("commit_id")
    except (ValueError, AttributeError, TypeError):
        return None
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{7,40}", value) else None


def _identity() -> tuple[str, str | None]:
    try:
        direct_url = metadata.distribution("ameesh").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        direct_url = None
    return version(), _commit(sys.prefix, direct_url)


VERSION, COMMIT = _identity()


def installed_commit() -> str:
    """The commit of the running installation, or ``''`` when unknown.

    R2 (#10396): an alert producer joins the installed version of its
    emitting host. A versioned ``venv-<commit>`` gives that commit; a source
    tree or an unversioned venv gives ``''`` (unknown), never a guess.
    """
    return COMMIT or ""


# Identifies this process, not the configured runner name: two runners can
# overlap on one host, and a restarted runner starts a different session.
PROCESS_ID = str(uuid.uuid4())
