# SPDX-License-Identifier: AGPL-3.0-only
"""#9845: re-read the root VM controls between two staging runs.

The staging attestation records, per host, whether the root copies of
`/opt/ameesh-vm-adapter` match the deployed commit (#9623/#9794).  When the
office replays the root gesture after a staging run, nothing read the copies
again before the next staging: `vm_checks_stale` stayed raised and the lots
of the stale files stayed "not active" for up to a whole cutoff interval.

`ameesh staging-vm-reread` runs on the host itself, after the declared root
gesture: it compares the installed files with the commit attested for this
host, with the `controles-vm.py` of that commit and in read-only mode
(`--local`, the files are world-readable), and records the report as a
`staging.vm_checks_reread` event.  `overlay` applies those reads on top of
the attestation's `controles_vm`, for the alert and for the activation view:

- only a read of the attested commit counts, never another one (a read can
  neither lower nor raise the deployed commit);
- the order proof is the shared event sequence, never a clock (dates are
  rounded to the second and hosts' clocks differ, #9845 B of cx2, impl-11,
  cx1): before reading the files, the read records a start event
  (`START_EVENT`) and keeps its id (`debut_id`).  A read counts for an
  attestation only if `debut_id` is greater than that attestation's event
  id: the attestation was inserted, hence its own controls read, before the
  read started.  A later staging run (greater id) is never cleared by an
  earlier read; an attestation known only from a local file has no id and
  is never cleared; the newest read of each host (greatest `debut_id`) wins;
- an inconclusive read changes nothing: the alert is never cleared without a
  fresh conclusive read; a host still behind stays in the alert.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import tempfile
import time

from . import storage

EVENT = "staging.vm_checks_reread"
SCHEMA = "ameesh-vm-checks-reread/1"
DAYS = 60
LIMIT = 1000
TOOL = "deploy/mise-a-jour/controles-vm.py"
ADAPTER = "/opt/ameesh-vm-adapter"
#: Verdicts that replace the attested one.  `non-concluant` is a doubt, and
#: `absent` after an attested copy is one too (wrong host, removed tree):
#: only "everything matches" clears.
CONCLUSIVE = ("ok", "retard")
#: Recorded before the files are read: its id is the read's order proof.
START_EVENT = "staging.vm_checks_reread_start"


def _same_commit(a, b) -> bool:
    a, b = str(a or "").lower(), str(b or "").lower()
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def stamp(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.datetime.fromisoformat(
            value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def host_sheet(report: dict) -> dict:
    """The per-host sheet of `controles_vm`, as `actif.controles_vm` builds it."""
    fichiers = report.get("fichiers") if isinstance(
        report.get("fichiers"), dict) else {}
    verdict = str(report.get("verdict") or "non-concluant")
    lots = set()
    if verdict == "retard":
        for fiche in fichiers.values():
            if not isinstance(fiche, dict) or fiche.get("verdict") not in (
                    "retard", "manquant"):
                continue
            for lot in fiche.get("lots") or ():
                if isinstance(lot, str) and lot.startswith("#") and lot[1:].isdigit():
                    lots.add(lot)
    return {
        "verdict": verdict,
        "detail": str(report.get("detail") or ""),
        "fichiers": fichiers,
        "lots": sorted(lots, key=lambda lot: int(lot[1:])),
        "lots_complets": bool(report.get("lots_complets", True)),
    }


def _aggregate(hotes: dict) -> dict:
    verdicts = [fiche.get("verdict") for fiche in hotes.values()]
    if "retard" in verdicts:
        verdict = "retard"
    elif "non-concluant" in verdicts:
        verdict = "non-concluant"
    elif verdicts and all(v == "absent" for v in verdicts):
        verdict = "absent"
    else:
        verdict = "ok"
    inactifs: dict[str, dict] = {}
    for hote, fiche in sorted(hotes.items()):
        if fiche.get("verdict") != "retard":
            continue
        for chemin, detail in sorted((fiche.get("fichiers") or {}).items()):
            if not isinstance(detail, dict) or detail.get("verdict") not in (
                    "retard", "manquant"):
                continue
            for lot in detail.get("lots") or ():
                if not (isinstance(lot, str) and lot.startswith("#")
                        and lot[1:].isdigit()):
                    continue
                entree = inactifs.setdefault(
                    lot, {"lot": lot, "hotes": [], "fichiers": []})
                if hote not in entree["hotes"]:
                    entree["hotes"].append(hote)
                if chemin not in entree["fichiers"]:
                    entree["fichiers"].append(chemin)
    order = sorted(inactifs, key=lambda lot: int(lot[1:]))
    return {
        "verdict": verdict,
        "hotes": hotes,
        "lots": order,
        "lots_inactifs": [dict(inactifs[lot], hotes=sorted(inactifs[lot]["hotes"]),
                               fichiers=sorted(inactifs[lot]["fichiers"]))
                          for lot in order],
        "lots_complets": all(fiche.get("lots_complets", True)
                             for fiche in hotes.values()),
    }


def overlay(controles, sha, attestation_id, rereads) -> dict | None:
    """`controles` (an attestation's `controles_vm` for commit `sha`, event
    `attestation_id` of the shared history) updated by the conclusive rereads
    started after it.

    `rereads`: event data of `EVENT`.  Unchanged when no read applies.
    """
    if not isinstance(controles, dict) or not isinstance(
            controles.get("hotes"), dict):
        return controles
    # No shared id (attestation read from a local file only): no proof.
    if isinstance(attestation_id, bool) or not isinstance(attestation_id, int):
        return controles
    latest: dict[str, tuple[int, dict, object]] = {}
    for data in rereads or ():
        if not isinstance(data, dict) or not _same_commit(data.get("sha"), sha):
            continue
        hote = data.get("hote")
        report = data.get("rapport")
        debut = data.get("debut_id")
        if (not isinstance(hote, str) or hote not in controles["hotes"]
                or not isinstance(report, dict)
                or isinstance(debut, bool) or not isinstance(debut, int)):
            continue
        # #9845 B (cx2, impl-11, cx1): the order proof is the event sequence.
        # The read started (START_EVENT inserted) after the attestation was
        # inserted; its files were read after the attestation's own.
        if debut <= attestation_id:
            continue
        if hote not in latest or debut > latest[hote][0]:
            latest[hote] = (debut, report, data.get("date"))
    changed = {hote: host_sheet(report) for hote, (_, report, _) in latest.items()
               if report.get("verdict") in CONCLUSIVE}
    if not changed:
        return controles
    hotes = dict(controles["hotes"])
    for hote, fiche in changed.items():
        fiche["relu"] = latest[hote][2]
        hotes[hote] = fiche
    return _aggregate(hotes)


def stored(db) -> list[dict]:
    """The recorded rereads, newest first; a read failure raises."""
    rows = storage.of(db).events.recent_type(EVENT, DAYS, LIMIT)
    return [row["data"] for row in rows or ()
            if isinstance(row, dict) and isinstance(row.get("data"), dict)]


def _git(repo, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=False, timeout=60)


def read_local(sha: str, host: str, repos, *, adapter: str = ADAPTER) -> dict:
    """Run the attested commit's `controles-vm.py --local`; its JSON report.

    Never writes under `/opt` and runs no privileged command.  A repository
    without the commit or an unreadable tool is an inconclusive report.
    """
    for repo in repos:
        if _git(repo, "cat-file", "-e", sha + "^{commit}").returncode == 0:
            break
    else:
        return {"verdict": "non-concluant", "hote": host, "fichiers": {},
                "detail": "commit %s absent des clones locaux" % sha[:12]}
    tool = _git(repo, "show", "%s:%s" % (sha, TOOL))
    if tool.returncode != 0:
        return {"verdict": "non-concluant", "hote": host, "fichiers": {},
                "detail": "%s absent du commit %s" % (TOOL, sha[:12])}
    with tempfile.TemporaryDirectory(prefix="vm-reread-") as tmp:
        path = os.path.join(tmp, "controles-vm.py")
        with open(path, "wb") as handle:
            handle.write(tool.stdout)
        proc = subprocess.run(
            [sys.executable, "-I", path, "--repo", str(repo), "--sha", sha,
             "--hote", host, "--adapter", adapter, "--local"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=False, timeout=300, cwd=tmp)
    try:
        report = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except ValueError:
        report = None
    if not isinstance(report, dict) or proc.returncode not in (0, 1, 3):
        return {"verdict": "non-concluant", "hote": host, "fichiers": {},
                "detail": "controles-vm.py rc %s, rapport illisible"
                          % proc.returncode}
    return report


def reread(db, cfg, *, reason: str, adapter: str = ADAPTER,
           now: float | None = None) -> dict:
    """Read this host's root controls against its attested commit; record it."""
    from . import staging_pending, staging_watch
    host = str(getattr(cfg, "host", "") or "")
    entry = staging_pending.active_hosts(db).get(host) if host else None
    if not entry or entry.get("absent") or not entry.get("sha"):
        raise ValueError("no staging attestation for host %r: nothing to re-read"
                         % host)
    sha = str(entry["sha"]).lower()
    attestation_id = entry.get("event_id")
    if isinstance(attestation_id, bool) or not isinstance(attestation_id, int):
        raise ValueError("staging attestation for host %r is not in the shared "
                         "history: a re-read could not be ordered after it" % host)

    def iso(ts):
        return datetime.datetime.fromtimestamp(
            ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    events = storage.of(db).events
    # Recorded BEFORE the files are read: its id is the order proof (overlay).
    debut_id = events.record(START_EVENT, "vm-checks:%s" % host, "ameesh",
                             {"sha": sha, "hote": host,
                              "attestation_id": attestation_id,
                              "declencheur": reason})
    report = read_local(sha, host, staging_watch.ancestry_repos(cfg),
                        adapter=adapter)
    data = {
        "schema": SCHEMA,
        "sha": sha,
        "hote": host,
        "debut_id": int(debut_id),
        "attestation_id": attestation_id,
        "date": iso(now if now is not None else time.time()),
        "declencheur": reason,
        "rapport": report,
    }
    data["id"] = events.record(
        EVENT, "vm-checks:%s" % host, "ameesh", data)
    return data


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="ameesh staging-vm-reread",
        description="#9845: after a declared root gesture, re-read this host's "
                    "/opt/ameesh-vm-adapter against its attested staging "
                    "commit (read-only) and update vm_checks_stale.")
    parser.add_argument("--reason", required=True,
                        help="the declared root gesture (lot, journal)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    from . import config, db as db_mod
    cfg = config.load()
    conn = db_mod.connect(cfg)
    try:
        data = reread(conn, cfg, reason=args.reason)
    except ValueError as exc:
        print("staging-vm-reread: %s" % exc, file=sys.stderr)
        return 2
    finally:
        conn.close()
    report = data["rapport"]
    if args.json:
        print(json.dumps(data, ensure_ascii=False, sort_keys=True))
    else:
        print("%s @ %s: %s%s" % (data["hote"], data["sha"][:12],
                                 report.get("verdict"),
                                 (" — %s" % report["detail"])
                                 if report.get("detail") else ""))
    return {"ok": 0, "absent": 0, "retard": 1}.get(report.get("verdict"), 3)
