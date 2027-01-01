# SPDX-License-Identifier: AGPL-3.0-only
"""#7483: dispatch daily psql under the elected role, recheck each admission.

Four full waves of 60-minute jobs fit from 01:47Z to 06Z; a fifth wave is
still admitted at 05:47Z. Last admission at 06Z leaves admitted jobs
finished before 07Z. #8292: the plan bounds the psql parts to what these
five waves admit (20), not to the 60-minute job timeout alone. A delayed
part fails visibly as incomplete; it never silently replaces a red result
or cancels a sibling.

#11381: packets run only the contract under psql; the pilot list is covered
by this night run alone. `watch` (role timer after the window) reads the last
night of each repository: a red night opens a root-cause lot for the pilot
(commits since the last green night, failed jobs, likely units), and a night
with no completed run opens one too. Never a silent red, never an absence
read as green. A run whose suite job was skipped (late admission refused by
`fenetre`) still concludes `success`: a green night must prove on the run's
jobs that every announced psql part actually executed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys


WORKFLOW = "psql-nocturne.yml"
START_HOUR = 0
END_HOUR = 6
#: #11381: conclusions that are a negative (a root-cause lot) — anything else
#: that is not `success` is a missing night
RED = ("failure", "timed_out", "startup_failure")
#: the likely units: the psql driver, storage and pilot list first
PILOT_PATHS = ("src/ameesh/db.py", "src/ameesh/storage/", "tests/parts/pilote-psql.txt")


def admitted(now: dt.datetime | None = None) -> bool:
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    return START_HOUR <= now.hour < END_HOUR


def main(argv=None, *, gh=None, cfg=None, now=None) -> int:
    parser = argparse.ArgumentParser(prog="ameesh psql-nocturne")
    parser.add_argument("action", choices=["dispatch", "guard", "gate", "watch"])
    parser.add_argument("--repo", action="append", default=[])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "watch":
        return _watch_main(args, gh=gh, cfg=cfg, now=now)
    allowed = admitted(now)
    reason = "within UTC window [00:00, 06:00)" if allowed else "outside UTC window [00:00, 06:00); psql suite deferred"
    if args.action in ("guard", "gate"):
        print(reason)
        if args.action == "gate":
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
                stream.write("lancer=%s\n" % str(allowed).lower())
            if not allowed:
                print("::notice::Nocturne deferred: " + reason)
                with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
                    stream.write("Nocturne deferred: " + reason + "\n")
            return 0
        if not allowed:
            print("::error::Incomplete psql nocturne: " + reason)
        return 0 if allowed else 1
    if not allowed:
        print("psql-nocturne: " + reason)
        return 0
    from . import carte, config, plan_github

    try:
        settings = plan_github.settings_of(config.load() if cfg is None else cfg)
        gh = gh or plan_github.Gh()
        targets = carte.cibles(settings, depots=args.repo)
        if not targets:
            print("psql-nocturne: no github.projects configured", file=sys.stderr)
            return 1
        failed = False
        for target in targets:
            repo, branch = target["depot"], target["branche"]
            try:
                if not carte.porte(gh, repo, branch, workflow=WORKFLOW):
                    print("psql-nocturne: %s — workflow absent" % repo)
                    continue
                if not args.dry_run:
                    code, out, err = gh.run([
                        "api", "-X", "POST",
                        "repos/%s/actions/workflows/%s/dispatches" % (repo, WORKFLOW),
                        "--input", "-"], json.dumps({"ref": branch}))
                    if code:
                        raise carte.CarteError(carte._erreur(code, out, err))
                print("psql-nocturne: %s@%s — %s" % (repo, branch, "dry-run" if args.dry_run else "dispatched"))
            except carte.CarteError as exc:
                print("psql-nocturne: %s — %s" % (repo, exc), file=sys.stderr)
                failed = True
        return int(failed)
    except (plan_github.SettingsError, plan_github.GithubError, carte.CarteError) as exc:
        print("psql-nocturne: %s" % exc, file=sys.stderr)
        return 1


def _gh_json(gh, path: str):
    code, out, err = gh.run(["api", path])
    if code:
        raise RuntimeError(" ".join((err or out or "exit code %d" % code).split())[:300])
    return json.loads(out or "null")


#: a psql part job of the night suite: `psql 3/16` (reusable workflow jobs
#: are prefixed by the calling job: `suite psql complète (nocturne) / psql 3/16`)
PSQL_PART = re.compile(r"^psql (\d+)/(\d+)$")


def _window_runs(runs: list[dict], day: dt.date) -> list[dict]:
    """Runs of `day` created in the window [00:00, 07:00) UTC, newest first."""
    found = []
    for run in runs:
        created = _ts(run.get("created_at"))
        if created is None or created.date() != day or created.hour >= END_HOUR + 1:
            continue
        found.append((created, run))
    found.sort(key=lambda item: item[0], reverse=True)
    return [run for _, run in found]


def night_of(runs: list[dict], day: dt.date) -> dict | None:
    """The latest run of `day` created in the window [00:00, 07:00) UTC."""
    window = _window_runs(runs, day)
    return window[0] if window else None


def _ts(value) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _job_leaf(name) -> str:
    """Job name without its reusable-workflow prefix (`caller / leaf`)."""
    return str(name or "").rsplit(" / ", 1)[-1].strip()


def suite_proof(jobs: list[dict]) -> bool:
    """Whether the jobs prove the full psql suite actually executed.

    A run can conclude `success` with no psql test at all: when the hourly
    gate of `fenetre` refuses a late start, the reusable `suite` job is
    skipped and GitHub still concludes the run green (#11381). The proof is
    therefore read on the jobs: every announced psql part (`psql i/n`) must
    have run and succeeded.
    """
    totals: dict[int, dict[int, str]] = {}
    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        match = PSQL_PART.fullmatch(_job_leaf(job.get("name")))
        if not match:
            continue
        part, total = int(match.group(1)), int(match.group(2))
        if total < 1 or not 1 <= part <= total:
            continue
        totals.setdefault(total, {})[part] = str(job.get("conclusion") or "")
    for total, parts in totals.items():
        if len(parts) == total and all(
                parts.get(i) == "success" for i in range(1, total + 1)):
            return True
    return False


def _jobs_of(gh, repo: str, run: dict) -> list[dict]:
    return (_gh_json(gh, "repos/%s/actions/runs/%s/jobs?per_page=100"
                     % (repo, run["id"])) or {}).get("jobs") or []


def last_green(gh, repo: str, runs: list[dict], before: dt.datetime) -> dict | None:
    """Latest earlier night whose psql suite actually ran green."""
    greens = [r for r in runs if r.get("conclusion") == "success"
              and (_ts(r.get("created_at")) or before) < before]
    greens.sort(key=lambda r: _ts(r.get("created_at")), reverse=True)
    for run in greens:
        if suite_proof(_jobs_of(gh, repo, run)):
            return run
    return None


def likely_units(files: list[str], limit: int = 12) -> list[str]:
    """Changed source files, the psql driver, storage and pilot list first."""
    code = sorted({f for f in files if f.startswith(("src/", "tests/parts/", "migrations/"))})
    first = [f for f in code if f.startswith(PILOT_PATHS)]
    return (first + [f for f in code if f not in first])[:limit]


def verdict(night: dict | None, jobs: list[dict] | None = None) -> str:
    """`green`, `red` or `missing` (no run, still running, cancelled, no proof…)."""
    if night is None or night.get("status") != "completed":
        return "missing"
    if night.get("conclusion") == "success":
        return "green" if suite_proof(jobs or []) else "missing"
    return "red" if night.get("conclusion") in RED else "missing"


def report(gh, repo: str, branch: str, day: dt.date) -> dict:
    """What the night of `day` says, with the facts a root-cause lot needs."""
    runs = (_gh_json(gh, "repos/%s/actions/workflows/%s/runs?branch=%s&per_page=30"
                     % (repo, WORKFLOW, branch)) or {}).get("workflow_runs") or []
    window = _window_runs(runs, day)
    out = {"repo": repo, "branch": branch, "day": day.isoformat(),
           "verdict": "missing", "run": None, "jobs": [], "commits": [],
           "units": [], "green": None, "proof": False}
    night, jobs, state = None, [], "missing"
    for candidate in window:
        if candidate.get("status") != "completed":
            night, state = candidate, "missing"
            break
        conclusion = candidate.get("conclusion")
        if conclusion == "success":
            found = _jobs_of(gh, repo, candidate)
            if suite_proof(found):
                night, jobs, state, out["proof"] = candidate, found, "green", True
                break
            # A green run whose `suite` job was skipped (refused gate) is not
            # an execution: an older run of the same window may be the night.
            continue
        night = candidate
        if conclusion in RED:
            jobs = _jobs_of(gh, repo, candidate)
            state = "red"
        break
    if night is None and window:
        night = window[0]  # only skipped runs: absence witnessed by latest
    out["verdict"], out["run"] = state, night
    if state != "red":
        return out
    out["jobs"] = sorted(j.get("name", "?") for j in jobs
                         if j.get("conclusion") not in ("success", "skipped", None))
    green = last_green(gh, repo, runs, _ts(night.get("created_at")))
    out["green"] = green
    if green and green.get("head_sha") and night.get("head_sha"):
        compare = _gh_json(gh, "repos/%s/compare/%s...%s"
                           % (repo, green["head_sha"], night["head_sha"])) or {}
        out["commits"] = ["%s %s" % (c.get("sha", "")[:9],
                                     ((c.get("commit") or {}).get("message") or "").splitlines()[0][:90])
                          for c in compare.get("commits") or []]
        out["units"] = likely_units([f.get("filename", "") for f in compare.get("files") or []])
    return out


def lot_text(rep: dict) -> tuple[str, str, str]:
    """(unique ref, title, body) of the root-cause lot of a night."""
    run = rep.get("run") or {}
    if rep["verdict"] == "red":
        ref = "psql-nocturne:%s:%s" % (rep["repo"], run.get("id"))
        title = ("Nocturne psql rouge du %s (%s, run %s) : cause racine à établir"
                 % (rep["day"], rep["repo"], run.get("id")))
        green = rep.get("green") or {}
        lines = [
            "Constat (ameesh psql-nocturne watch, #11381) : la suite psql complète de la nuit "
            "est rouge. Les paquets ne passent que le contrat sous psql : ce run est la seule "
            "couverture de la liste pilote.",
            "- Run : %s (tête %s, conclusion %s)." % (run.get("html_url") or run.get("id"),
                                                     str(run.get("head_sha") or "?")[:12],
                                                     run.get("conclusion")),
            "- Dernière nuit verte : %s (tête %s)." % (green.get("html_url") or "aucune lue",
                                                       str(green.get("head_sha") or "?")[:12]),
            "- Jobs en échec : %s." % (", ".join(rep.get("jobs") or []) or "non lus"),
            "- Unités probables (pilote psql, stockage, liste pilote d'abord) : %s."
            % (", ".join(rep.get("units") or []) or "non lues"),
            "- Commits depuis la dernière nuit verte (%d) :" % len(rep.get("commits") or []),
        ]
        lines += ["  - %s" % c for c in (rep.get("commits") or [])[:40]]
        lines.append("Fait = le nocturne suivant est vert, et le correctif est fusionné "
                     "s'il en faut un. Un test instable est un défaut du test (canon §3).")
    else:
        ref = "psql-nocturne-absent:%s:%s" % (rep["repo"], rep["day"])
        state = ("aucun run" if not run else "run %s %s/%s" % (
            run.get("id"), run.get("status"), run.get("conclusion")))
        if run and run.get("status") == "completed" and run.get("conclusion") == "success":
            state += ", sans preuve d'exécution psql (suite sautée ou parts absentes)"
        title = ("Nocturne psql sans résultat le %s (%s) : %s"
                 % (rep["day"], rep["repo"], state))
        lines = [
            "Constat (ameesh psql-nocturne watch, #11381) : pas de nuit psql conclue verte ou "
            "rouge (%s). Une absence n'est pas un vert : la liste pilote psql n'a pas été "
            "jouée sur %s cette nuit." % (state, rep["branch"]),
            "Établir pourquoi (minuterie, bail du rôle, fenêtre, runners), puis relancer "
            "(`gh workflow run psql-nocturne.yml`, dans la fenêtre UTC).",
            "Fait = une nuit verte, ou rouge avec son lot de cause racine.",
        ]
    return ref, title, "\n".join(lines)


def _watch_main(args, *, gh=None, cfg=None, now=None, db=None) -> int:
    from . import carte, config, open_lots_cap, plan_github, work
    from .component_drift import pilot_of
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    try:
        cfg = config.load() if cfg is None else cfg
        settings = plan_github.settings_of(cfg)
        gh = gh or plan_github.Gh()
        targets = carte.cibles(settings, depots=args.repo)
    except (plan_github.SettingsError, plan_github.GithubError, carte.CarteError) as exc:
        print("psql-nocturne watch: %s" % exc, file=sys.stderr)
        return 1
    failed = False
    for target in targets:
        repo, branch, project = target["depot"], target["branche"], target["projet"]
        try:
            if not carte.porte(gh, repo, branch, workflow=WORKFLOW):
                continue
            rep = report(gh, repo, branch, now.date())
        except (carte.CarteError, RuntimeError, ValueError) as exc:
            print("psql-nocturne watch: %s — %s" % (repo, exc), file=sys.stderr)
            failed = True
            continue
        if rep["verdict"] == "green":
            print("psql-nocturne watch: %s@%s — night %s green" % (repo, branch, rep["day"]))
            continue
        ref, title, body = lot_text(rep)
        if args.dry_run:
            print("psql-nocturne watch: %s — %s (dry-run)\n%s" % (repo, title, body))
            continue
        try:
            if db is None:
                from . import db as db_mod
                db = db_mod.open_db(cfg)
            pilot = pilot_of(cfg, db, project or "ameesh")
            fields = dict(title=title, type="bug", app=project or "", body=body,
                          source=ref, unique_ref=ref,
                          priority=1 if rep["verdict"] == "red" else 2,
                          actor=work.SYSTEM_SENDER, cfg=cfg,
                          # #11708 : une nuit rouge est une panne (exception au
                          # plafond de lots ouverts) ; ambre, elle y reste soumise
                          cap_exception=(open_lots_cap.panne_source(ref)
                                         if rep["verdict"] == "red" else None))
            try:
                lot = work.add(db, assignee=pilot, **fields)
            except Exception:  # noqa: BLE001 - a refused assignee never loses the lot
                if not pilot:
                    raise
                pilot = None
                lot = work.add(db, **fields)
            print("psql-nocturne watch: %s — %s : lot #%s (%s)"
                  % (repo, rep["verdict"], lot.get("id") if isinstance(lot, dict) else lot,
                     pilot or "unassigned"))
        except Exception as exc:  # noqa: BLE001 - a lot not written is reported, exit 1
            print("psql-nocturne watch: %s — lot not written: %s" % (repo, exc), file=sys.stderr)
            failed = True
    return int(failed)
