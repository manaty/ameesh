# SPDX-License-Identifier: AGPL-3.0-only
"""Start a freeze outside the agent turn; its service journal is the receipt."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid

from . import work


def launch(args, note: str) -> str:
    if args.kind != "frozen":
        raise work.WorkError("--detach only applies to a freeze")
    unit = "ameesh-freeze-%s-%s" % (args.id, uuid.uuid4().hex)
    # Pass names, not values, in argv: systemd-run copies them from its own
    # environment. Include the session binding and database configuration.
    names = sorted(k for k in os.environ if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
                   and (k.startswith(("AMEESH_", "AGENT_", "PG"))
                        or k in ("PATH", "PYTHONPATH", "VIRTUAL_ENV", "TMPDIR", "HOME")))
    cmd = ["systemd-run", "--user", "--no-ask-password", "--quiet",
           "--same-dir", "--expand-environment=no", "--unit", unit]
    cmd.extend("--setenv=" + name for name in names)
    cmd.extend([sys.executable, "-m", "ameesh", "work", "milestone",
                str(args.id), "frozen", "--sha=" + (args.sha or "")])
    if args.verdict is not None:
        cmd.append(args.verdict)
    for flag, value in (("--note", note), ("--actor", args.actor),
                        ("--repo", args.repo), ("--prevalidation-map", args.prevalidation_map),
                        ("--prevalidation-budget", args.prevalidation_budget),
                        ("--no-static-checks", args.no_static_checks)):
        if value is not None and (value != "" or flag == "--no-static-checks"):
            cmd.append("%s=%s" % (flag, value))
    for value in args.supersedes:
        cmd.append("--supersedes=%s" % value)
    try:
        result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=10, check=False)
    except subprocess.TimeoutExpired as exc:
        raise work.WorkError("freeze launch status unknown; inspect journal for %s before retrying" % unit) from exc
    except OSError as exc:
        raise work.WorkError("cannot launch detached freeze: %s" % exc) from exc
    if result.returncode:
        raise work.WorkError("cannot launch detached freeze: %s" % (result.stderr.strip() or result.returncode))
    return unit
