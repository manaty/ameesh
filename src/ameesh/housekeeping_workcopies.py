# SPDX-License-Identifier: AGPL-3.0-only
"""Conservative delayed recovery of signaled loose work-root entries."""
from __future__ import annotations

import os
import stat

from . import housekeeping as hk
from . import housekeeping_clones
from . import storage

NOTICE_DELAY_S = 24 * 3600


def _saved_payload(path, *, budget=None):
    """Keep standalone Git bundles/packs and compressed archives, even nested.

    Such files may contain the only copy of commits despite having no .git
    marker. Fail closed on unreadable or bounded-out trees and never follow a
    symlink while inspecting headers.
    """
    signatures = (b"# v2 git bundle\n", b"# v3 git bundle\n", b"PACK",
                  b"PK\x03\x04", b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00",
                  b"\x28\xb5\x2f\xfd", b"7z\xbc\xaf\x27\x1c")
    pending = [path]
    seen = 0
    try:
        while pending:
            if budget is not None and budget.expired():
                return True
            current = pending.pop()
            st = os.lstat(current)
            if stat.S_ISDIR(st.st_mode):
                with os.scandir(current) as children:
                    for child in children:
                        seen += 1
                        if seen > hk.WALK_LIMIT:
                            return True
                        pending.append(child.path)
            elif stat.S_ISREG(st.st_mode):
                fd = os.open(current, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                             | getattr(os, "O_NONBLOCK", 0))
                try:
                    opened = os.fstat(fd)
                    if (not stat.S_ISREG(opened.st_mode)
                            or (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino)):
                        return True
                    header = os.read(fd, 512)
                finally:
                    os.close(fd)
                if header.startswith(signatures) or header[257:262] == b"ustar":
                    return True
                # Git's loose objects are zlib streams, including commit
                # objects copied out of an otherwise missing repository.
                if len(header) >= 2 and header[0] == 0x78 and header[1] in (0x01, 0x5e, 0x9c, 0xda):
                    return True
        return False
    except OSError:
        return True


def summary(entries):
    """Summarize actual changes, including partial removals and archive proof."""
    removed = [row for row in entries if row.get("kind") == "workcopy"
               and row.get("action") in ("deleted", "partial")]
    archives = [{"path": row.get("path"), "bytes_freed": row.get("bytes") or 0,
                 "archive": (row.get("data") or {}).get("archive"),
                 "offsite": (row.get("data") or {}).get("offsite")}
                for row in entries if row.get("kind") == "worktree"
                and row.get("action") == "archived"]
    verified = [{"path": row.get("path"), "offsite": (row.get("data") or {}).get("offsite")}
                for row in entries if row.get("kind") == "worktree"
                and row.get("action") == "archive_verified"]
    loose_bytes = sum(int(row.get("bytes") or 0) for row in removed)
    archive_bytes = sum(int(row["bytes_freed"]) for row in archives)
    return {"freed_bytes": loose_bytes + archive_bytes,
            "loose_freed_bytes": loose_bytes, "archive_freed_bytes": archive_bytes,
            "deleted": sum(row.get("action") == "deleted" for row in removed),
            "partial": sum(row.get("action") == "partial" for row in removed),
            "archives": archives, "verified_offsite": verified}


def recover(db, report, *, host, roots, protected, running, policy, now, dry_run, budget=None):
    """Recover only the same notified, inactive, non-Git entry after its delay.

    A name is a clue, not ownership proof. All host turns must be stopped;
    every lot named in the path must be known and ended. Nested Git copies,
    incomplete readings, protected paths and uncertain process checks keep
    the whole entry. The existing host-pass lock serializes this operation.
    """
    if not policy.orphan_cleanup:
        return
    roots = {hk._real(root) for root in roots if root}
    protected = {hk._real(path) for path in protected if path}
    for row in report["plan"]:
        if budget is not None and budget.expired():
            break
        data = row.get("data") or {}
        identity = data.get("identity")
        path, agent = row.get("path") or "", row.get("agent")
        if (row.get("kind") != "workcopy" or data.get("agent_source") != "name"
                or not agent or data.get("notice_agent") != agent
                or not data.get("notice_id") or not isinstance(identity, list)
                or len(identity) != 2):
            continue
        try:
            notice_at = float(data.get("notice_at"))
        except (TypeError, ValueError):
            continue
        if notice_at <= 0 or now - notice_at < NOTICE_DELAY_S or running:
            continue
        base = hk._real(os.path.dirname(path))
        if base not in roots or any(hk._under(hk._real(path), p) or
                                    hk._under(p, hk._real(path)) for p in protected):
            continue
        if hk._tmp_entry_problem(path, base, identity[1], identity[0]):
            continue
        try:
            st = os.lstat(path)
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                continue
            names = housekeeping_clones.named_lots(os.path.basename(path), (agent,))
            if any(hk._lot_state(db, ident) not in hk.LOT_ENDED for ident in names):
                continue
            scan = hk.scan_activity(path, budget=budget, now=now)
            if (not scan["complete"] or not scan.get("latest")
                    or now - float(scan["latest"]) < NOTICE_DELAY_S):
                continue
            copies, doubt = hk._git_copies_report(path)
            if (copies or doubt or _saved_payload(path, budget=budget)
                    or hk.tmp_holder(path, allow=policy.unreadable_ok)):
                continue
            # Re-read leases and activity immediately before deleting; an
            # unreadable registry is a refusal, never evidence of idleness.
            agents = list(storage.of(db).operations.listing())
            if any(a.get("host") in (host, None, "") and a.get("status") == "running"
                   and a.get("lease_live") for a in agents):
                continue
            final = hk.scan_activity(path, budget=budget, now=now)
            if (not final["complete"] or final["latest"] != scan["latest"]
                    or final["bytes"] != scan["bytes"]
                    or any(hk._lot_state(db, ident) not in hk.LOT_ENDED for ident in names)
                    or hk.tmp_holder(path, allow=policy.unreadable_ok)
                    or hk._tmp_entry_problem(path, base, identity[1], identity[0])):
                continue
            row.update(action="suppression", detail="notified and inactive for at least 24 h")
            if dry_run:
                continue
            freed = hk._remove_tmp_entry(path, base, identity[1], identity[0])
            if os.path.lexists(path):
                row.update(action="garde", detail="partial removal; entry remains")
                report["entries"].append(dict(row, action="partial", bytes=freed))
            else:
                report["entries"].append(dict(row, action="deleted", bytes=freed))
        except (OSError, ValueError, TypeError, hk.RefusedDeletion):
            continue
        except Exception as exc:  # registry or process inspection unavailable
            report["skipped"].append("workcopy recovery refused (%s)" % type(exc).__name__)
