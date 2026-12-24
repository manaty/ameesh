#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#10682 — porte de conclusion : laisser le run précédent conclure.

Constat (16/12 16:00:37 UTC, run main 49829924783) : les 24 parts du paquet
suivant (run 49834804719) occupaient les 24 runners du pool quand l'agrégat
requis `tests` et `bilan des impactés` du run main sont devenus prêts ; ils
sont restés en file 23 à 26 min, le temps qu'une part du paquet libère un
runner.

Le plan réserve deux places (`scripts/test-plan.py`, `CONCLUSION_RESERVE`) :
pour un run complet du pool prioritaire (paquet, release, PR marquée), cinq
parts psycopg, les plus légères estimées, sont différées (`psycopg_apres`)
derrière ce job ; depuis #11077 les pilotes sont séquentiels (7 parts psycopg
immédiates, puis les 5 différées, puis 12 psql), donc la conclusion du run
précédent garde au moins 12 runners libres pendant la première vague et les
trois petits jobs au plus qui peuvent aussi prendre le pool après le plan
(`version` sur PR, `profil nu`, `préflight N-1`) laissent encore de la place
à l'agrégat requis `tests` et au bilan. Pendant ce temps, ce job — hébergé,
comme `arret-anticipe` (#10451), pour ne prendre aucun des 24 runners qu'il
coordonne — attend que les runs complets plus anciens qui partagent le pool
soient terminés avant de libérer les parts différées. Sans recouvrement, la
porte passe en quelques secondes et les parts prévues par le plan tournent :
aucune VM supplémentaire, aucune baisse permanente du parallélisme. La
poussée main est hébergée hors pool (#11077) : elle ne bloque jamais la
porte.

Le job ne juge aucun test, ne conclut aucun check et ne peut pas verdir un
run : il ne fait que retarder des parts prévues par le plan. Lecture seule
(`GET`), il n'interrompt jamais un run en cours. En cas d'échec durable de
lecture de l'API, de délai maximal atteint (fail-open borné) ou de panne de
ce job (`continue-on-error`), les parts différées partent quand même
(`if: always()` dans tests.yml) ; un run annulé reste annulé et l'agrégat
garde ses refus (part rouge ou annulée, preuve absente).

Lecture seule (`GET` sur l'API GitHub). Usage dans le job `attente` :

    python3 scripts/ci-conclusion.py --repo "$GITHUB_REPOSITORY" \\
        --run-id "$GITHUB_RUN_ID" --api "$GITHUB_API_URL" \\
        --summary "$GITHUB_STEP_SUMMARY"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

PRIO_PREFIXES = ("integration/", "release/")
#: délai entre deux lectures de l'API : la porte hébergée attend sans tenir
#: de runner du pool ; 20 s borne les appels (2 GET par tour) et la latence
#: ajoutée aux parts différées.
DEFAULT_INTERVAL_S = 20.0
#: borne de l'attente, sous le timeout-minutes du job (65 min) : au-delà on
#: libère les parts différées (fail-open) plutôt que de retenir le run.
DEFAULT_MAX_WAIT_S = 3600.0
#: une API illisible durablement (jeton absent, panne, quota) ne doit pas
#: retenir les parts différées une heure : après ce délai, on libère.
DEFAULT_ERROR_GRACE_S = 120.0


class GateError(RuntimeError):
    """Lecture GitHub impossible ou réponse inutilisable."""


def _branch(run: dict) -> str:
    return str(run.get("head_branch") or "")


def _title(run: dict) -> str:
    return str(run.get("display_title") or run.get("name") or "")


def _same_repo(run: dict, repo: str) -> bool:
    """Une PR de fourche est hébergée (jamais le pool) : elle ne bloque pas."""
    head_repo = ((run.get("head_repository") or {}).get("full_name")
                 if isinstance(run.get("head_repository"), dict) else None)
    if not head_repo:
        for pr in run.get("pull_requests") or ():
            if isinstance(pr, dict):
                value = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
                if value:
                    head_repo = value
                    break
    return not head_repo or str(head_repo).lower() == str(repo).lower()


def is_priority_full_run(run: dict, repo: str = "",
                         prio_prs: frozenset[int] = frozenset()) -> bool:
    """Vrai pour un run qui prend le pool prioritaire de 24 runners.

    Même règle que l'expression `runs-on` de `tests.yml` (et que
    `scripts/ci-queue-wait.py`), quand l'interrupteur `vars.AMEESH_CI_PRIO`
    vaut `on` — le gate n'étant lancé que lorsque la réservation est active,
    l'interrupteur n'est pas relu ici : poussée/appel sur `integration/**`
    ou `release/**`, PR dont la source ou la cible est sous ces branches ou
    PR marquée dans `AMEESH_CI_PRIO_PRS` ; aucune PR de fourche (hébergée).
    `paquet.yml` n'a que la poussée `integration/**` ; sa suite appelée porte
    les jobs préfixés dans le même run. La poussée main (#11077, hébergée
    hors pool), un lancement à la main sur main, une PR de lot ordinaire, un
    workflow hors tests/paquet (nuit psql hébergée, macOS) ne bloquent jamais
    la porte.
    """
    if repo and not _same_repo(run, repo):
        return False
    path = str(run.get("path") or "").rsplit("/", 1)[-1]
    event = str(run.get("event") or "")
    branch = _branch(run)
    if path == "paquet.yml":
        return event in ("push", "workflow_call") \
            and branch.startswith(PRIO_PREFIXES)
    if path != "tests.yml":
        return False
    if event == "push":
        # #11077 : la poussée main est hébergée hors pool ; elle ne retient
        # jamais les parts différées d'un paquet.
        return branch.startswith(PRIO_PREFIXES)
    if event in ("workflow_call", "workflow_dispatch"):
        return branch.startswith(PRIO_PREFIXES)
    if event == "pull_request":
        if branch.startswith(PRIO_PREFIXES):
            return True
        for pr in run.get("pull_requests") or ():
            if not isinstance(pr, dict):
                continue
            base = str(((pr.get("base") or {}).get("ref")) or "")
            if base.startswith(PRIO_PREFIXES):
                return True
            if pr.get("number") in prio_prs:
                return True
        return False
    return False


def _active(run: dict) -> bool:
    return str(run.get("status") or "") != "completed"


def blockers(current_id: int, runs: list[dict], repo: str = "",
             prio_prs: frozenset[int] = frozenset()) -> list[dict]:
    """Runs complets prioritaires plus anciens et encore actifs, par id."""
    seen: dict[int, dict] = {}
    for run in runs or ():
        if not isinstance(run, dict):
            continue
        rid = run.get("id")
        if not isinstance(rid, int) or rid >= current_id or not _active(run):
            continue
        if not is_priority_full_run(run, repo, prio_prs):
            continue
        seen[rid] = run
    return [seen[k] for k in sorted(seen)]


def _brief(run: dict) -> str:
    return "#%s %s (%s, %s)" % (
        run.get("id"), _title(run), run.get("event") or "?",
        run.get("status") or "?")


def parse_prio_prs(text: str) -> frozenset[int]:
    raw = (text or "").strip()
    if not raw:
        return frozenset()
    try:
        value = json.loads(raw)
    except ValueError:
        return frozenset()
    if not isinstance(value, list):
        return frozenset()
    out = set()
    for item in value:
        if isinstance(item, int) and not isinstance(item, bool):
            out.add(item)
        elif isinstance(item, str) and item.isdigit():
            out.add(int(item))
    return frozenset(out)


class GitHubReader:
    """GET en lecture seule sur l'API GitHub (jeton du run, sans `gh`)."""

    def __init__(self, api: str, repo: str, token: str):
        self.api = api.rstrip("/")
        self.repo = repo
        self.token = token

    def get(self, path: str) -> dict:
        if not self.token:
            raise GateError("jeton GitHub absent")
        request = urllib.request.Request(
            self.api + path, method="GET",
            headers={"Authorization": "Bearer " + self.token,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "ameesh-ci-conclusion"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError, OSError,
                ValueError) as exc:
            raise GateError("%s: %s" % (type(exc).__name__, exc)) from None
        if not isinstance(data, dict):
            raise GateError("reponse GitHub illisible")
        return data

    def active_runs(self) -> list[dict]:
        runs: dict[int, dict] = {}
        for status in ("in_progress", "queued"):
            data = self.get(
                "/repos/%s/actions/runs?status=%s&per_page=100"
                % (self.repo, status))
            for run in data.get("workflow_runs") or ():
                if isinstance(run, dict) and isinstance(run.get("id"), int):
                    runs[run["id"]] = run
        return list(runs.values())


def wait_for_older(current_id: int, fetch_runs, *, repo: str = "",
                   prio_prs: frozenset[int] = frozenset(),
                   interval: float = DEFAULT_INTERVAL_S,
                   max_wait: float = DEFAULT_MAX_WAIT_S,
                   error_grace: float = DEFAULT_ERROR_GRACE_S,
                   sleep=time.sleep, clock=time.monotonic, log=None) -> dict:
    """Attend que les runs plus anciens soient terminés ; borné, fail-open.

    `fetch_runs()` rend la liste des runs actifs (API). Une erreur de lecture
    isolée est réessayée au tour suivant ; si elle dure plus de
    `error_grace`, `state` vaut `error`. Au délai maximal, `state` vaut
    `timeout`. Dans les deux cas l'appelant libère quand même les parts
    différées (fail-open borné). La décision est pure (fonctions
    `blockers`/`is_priority_full_run`), l'horloge et le sommeil sont
    injectables pour les témoins.
    """
    start = clock()
    last_ids: tuple[int, ...] | None = None
    error = ""
    error_since: float | None = None
    current_blockers: list[dict] = []
    while True:
        try:
            runs = fetch_runs()
        except Exception as exc:  # noqa: BLE001 - API en panne : on réessaie
            error = str(exc) or type(exc).__name__
            runs = None
        if runs is not None:
            error = ""
            error_since = None
            current_blockers = blockers(current_id, runs, repo, prio_prs)
            ids = tuple(r["id"] for r in current_blockers)
            if ids != last_ids and log:
                if current_blockers:
                    log("attente des runs complets plus anciens : %s"
                        % ", ".join(_brief(r) for r in current_blockers))
                else:
                    log("aucun run complet plus ancien actif")
            last_ids = ids
            if not current_blockers:
                return {"state": "libre", "waited_s": round(max(0.0, clock() - start), 1),
                        "blockers": [], "error": error}
        else:
            if error_since is None:
                error_since = clock()
        now = max(0.0, clock() - start)
        elapsed = now
        if error_since is not None:
            down = max(0.0, clock() - error_since)
            if down >= error_grace:
                return {"state": "error", "waited_s": round(elapsed, 1),
                        "blockers": [_brief(r) for r in current_blockers],
                        "error": error}
        if elapsed >= max_wait:
            return {"state": "timeout", "waited_s": round(elapsed, 1),
                    "blockers": [_brief(r) for r in current_blockers],
                    "error": error}
        if log and runs is None:
            log("lecture GitHub impossible (%s) : nouvel essai dans %gs"
                % (error[:160], interval))
        limit = min(max_wait - elapsed, interval)
        if error_since is not None:
            limit = min(limit, max(0.0, error_grace - (clock() - error_since)))
        sleep(max(0.0, limit))


def _summary_lines(result: dict, current_id: int) -> list[str]:
    lines = ["### Réservation de la conclusion (#10682)", "",
             "Run courant : `%d`." % current_id]
    if result["state"] == "libre":
        lines.append("Aucun run complet plus ancien ne bloque le pool : "
                     "porte franchie après %ss d'attente."
                     % result["waited_s"])
        if result.get("waited_s", 0) > 0:
            lines.append("Deux places du pool sont restées réservées à "
                         "l'agrégat et au bilan du run précédent pendant "
                         "l'attente.")
    else:
        if result["state"] == "timeout":
            lines.append("**Délai maximal atteint (%ss)** : les parts "
                         "différées partent quand même (fail-open borné)."
                         % result["waited_s"])
        else:
            lines.append("**Lecture GitHub impossible depuis %ss** : les "
                         "parts différées partent quand même (fail-open)."
                         % result["waited_s"])
        if result.get("error"):
            lines.append("Dernière erreur de lecture : `%s`."
                         % str(result["error"])[:160])
        for item in result.get("blockers") or ():
            lines.append("- encore actif : %s" % item)
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""),
                    help="owner/repo (défaut : $GITHUB_REPOSITORY)")
    ap.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""),
                    help="run courant (défaut : $GITHUB_RUN_ID)")
    ap.add_argument("--api", default=os.environ.get(
        "GITHUB_API_URL", "https://api.github.com"),
        help="racine de l'API GitHub (défaut : $GITHUB_API_URL)")
    ap.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S,
                    help="secondes entre deux lectures (défaut : %g)" % DEFAULT_INTERVAL_S)
    ap.add_argument("--max-wait", type=float, default=DEFAULT_MAX_WAIT_S,
                    help="borne d'attente en secondes (défaut : %g)" % DEFAULT_MAX_WAIT_S)
    ap.add_argument("--error-grace", type=float, default=DEFAULT_ERROR_GRACE_S,
                    help="API illisible durablement : libérer après N secondes "
                         "(défaut : %g)" % DEFAULT_ERROR_GRACE_S)
    ap.add_argument("--prio-prs", default=os.environ.get("AMEESH_CI_PRIO_PRS", "[]"),
                    help="PR marquées prioritaires (JSON, vars.AMEESH_CI_PRIO_PRS)")
    ap.add_argument("--summary", help="fichier de résumé de job (Markdown)")
    args = ap.parse_args(argv)
    if not args.repo or not str(args.run_id).isdigit():
        print("ci-conclusion: --repo et --run-id (numériques) requis", file=sys.stderr)
        return 2
    if args.interval <= 0 or args.max_wait <= 0 or args.error_grace <= 0:
        print("ci-conclusion: --interval, --max-wait et --error-grace doivent "
              "être positifs", file=sys.stderr)
        return 2
    current_id = int(args.run_id)
    prio_prs = parse_prio_prs(args.prio_prs)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    reader = GitHubReader(args.api, args.repo, token)
    result = wait_for_older(
        current_id, reader.active_runs, repo=args.repo, prio_prs=prio_prs,
        interval=args.interval, max_wait=args.max_wait,
        error_grace=args.error_grace,
        log=lambda line: print("ci-conclusion: " + line, flush=True))
    lines = _summary_lines(result, current_id)
    if result["state"] == "timeout":
        print("::warning title=Réservation de la conclusion (#10682)::"
              "délai maximal de %ss atteint : les parts différées partent "
              "quand même (fail-open borné)" % result["waited_s"])
    elif result["state"] == "error":
        print("::warning title=Réservation de la conclusion (#10682)::"
              "lecture GitHub impossible pendant %ss : les parts différées "
              "partent quand même (fail-open)"
              % result["waited_s"])
    print("\n".join(lines))
    if args.summary:
        try:
            with open(args.summary, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError as exc:
            print("ci-conclusion: résumé illisible (%s)" % exc, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
