# SPDX-License-Identifier: AGPL-3.0-only
"""#9964 : attribution de la consommation GitHub entre hôtes et gh directs.

Le jeton partagé épuise son quota core (5000/h) alors que le registre
`consumers` d'un hôte (#6649) n'en attribue qu'une fraction : chaque hôte ne
voit que son client partagé, et les `gh` directs des tours n'étaient comptés
nulle part. Chaque exécuteur publie donc, une fois par heure close et par
hôte, un relevé `github.usage` dans le journal du mesh :

* `shared` : les réponses HTTP du client partagé de l'hôte (`consumers`),
  par appelant ; un 304 ne coûte pas de quota (`cost` = requêtes − 304) ;
* `direct` : les invocations `gh` des tours consignées par le shim (#1645),
  par agent et commande, avec le bucket qu'elles dépensent (`core`,
  `graphql`, sinon `write`) — un minimum : `--paginate` et `run download`
  coûtent plusieurs appels ;
* `observed` : par fenêtre de quota `<ressource>:<reset>` (#10778), le
  jeton (empreinte publiée par le client partagé), le remaining le plus haut
  et le plus bas vus et le coût hors 304 des réponses de cette fenêtre.

`ameesh github usage` agrège ces relevés de tous les hôtes, fenêtre par
fenêtre et non par heure civile : chaque jeton a ses propres remises, qui ne
tombent pas à l'heure pile. Dans une fenêtre, ce que le remaining a perdu
au-delà du coût attribué vient d'ailleurs (hôte sans exécuteur, `gh`/`curl`
par chemin absolu, workflows sur le même jeton). Les `gh` directs, sans
en-tête de quota, restent comptés par heure.
Aucun appel à l'API GitHub ; le jeton n'est jamais lu.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import fcntl
import json
import os
import threading
import time

EVENT = "github.usage"
SCHEMA = "ameesh-github-usage/2"
#: relevés d'avant #10778 : `observed` = {fenêtre: remaining le plus bas}
SCHEMAS = ("ameesh-github-usage/1", SCHEMA)
#: les plus gros consommateurs gardés par relevé (le reste est sommé)
TOP = 20
#: le marqueur de la dernière heure publiée par cet hôte
MARKER = "usage-published"


def _hour_label(hour: int) -> str:
    return time.strftime("%Y-%m-%dT%H:00Z", time.gmtime(int(hour) * 3600))


def _top(counter: collections.Counter, fields, extra=None) -> list[dict]:
    out = []
    for key, n in counter.most_common(TOP):
        row = dict(zip(fields, key))
        row["requests"] = n
        if extra is not None:
            row.update(extra.get(key, {}))
        out.append(row)
    return out


def shared_usage(consumers: dict, hour: int) -> tuple[dict, dict]:
    """Le client partagé de l'heure `hour` : (`shared`, `observed`)."""
    bucket = (consumers or {}).get(str(int(hour))) or {}
    by = collections.Counter()
    not_modified = collections.Counter()
    observed: dict = {}
    for record in bucket.values():
        if not isinstance(record, dict):
            continue
        key = (record.get("agent") or "", record.get("caller") or "",
               record.get("role") or "", record.get("resource") or "core")
        by[key] += int(record.get("requests") or 0)
        not_modified[key] += int(record.get("not_modified") or 0)
        token = str(record.get("token") or record.get("caller") or "")
        windows = record.get("windows")
        if not isinstance(windows, dict):
            # relevé d'avant #10778 : la dernière réponse seulement
            remaining, reset = record.get("remaining"), record.get("reset")
            windows = {str(int(reset)): {"hi": remaining, "lo": remaining, "cost": 0}} \
                if isinstance(remaining, int) and isinstance(reset, (int, float)) else {}
        for reset, seen in windows.items():
            if not (str(reset).isdigit() and isinstance(seen, dict)):
                continue
            _merge_window(observed, "%s:%s" % (key[3], reset),
                          {"token": token, "hi": seen.get("hi"), "lo": seen.get("lo"),
                           "cost": int(seen.get("cost") or 0),
                           "hi_cost": seen.get("hi_cost")})
    requests = sum(by.values())
    nm = sum(not_modified.values())
    shared = {"requests": requests, "not_modified": nm, "cost": requests - nm,
              "top": _top(by, ("agent", "caller", "role", "resource"),
                          {k: {"not_modified": not_modified[k]} for k in by})}
    return shared, observed


def _merge_window(observed: dict, window: str, seen) -> None:
    """Fusionne dans `observed[window]` un relevé de fenêtre (dict, ou l'entier
    `remaining` le plus bas des relevés d'avant #10778)."""
    if isinstance(seen, int):
        seen = {"hi": seen, "lo": seen, "cost": 0}
    if not isinstance(seen, dict):
        return
    hi, lo = seen.get("hi"), seen.get("lo")
    if not (isinstance(hi, int) and isinstance(lo, int)):
        return
    entry = observed.setdefault(window, {"token": "", "hi": hi, "lo": lo, "cost": 0})
    if hi > entry["hi"] or "hi_cost" not in entry:
        entry["hi_cost"] = seen.get("hi_cost")
    elif hi == entry["hi"] and entry["hi_cost"] != seen.get("hi_cost"):
        entry["hi_cost"] = None
    entry["hi"], entry["lo"] = max(entry["hi"], hi), min(entry["lo"], lo)
    entry["cost"] += int(seen.get("cost") or 0)
    entry["token"] = entry["token"] or str(seen.get("token") or "")


def _bucket_of(argv) -> str:
    from .github_budget import poll_resource
    return poll_resource(argv) or "write"


#: #11312 : le hook des `gh` lancés hors shim, posé une fois par processus
_SPAWN = {"installed": False, "state_dir": None}
#: `0` : aucun hook (la suite de tests, qui lance de faux `gh`)
SPAWN_JOURNAL_ENV = "AMEESH_GH_SPAWN_JOURNAL"
#: #11491 : les `gh` du client partagé (`GhApi` avec `SharedReads`) sont déjà
#: comptés par `consumers`, 304 à part ; le hook ne les consigne pas une
#: seconde fois en « gh directs » (850 pages d'issues/h, à 94 % en 304, lues
#: comme 850 requêtes payantes le 30/12)
_SHARED = threading.local()


@contextlib.contextmanager
def shared_client():
    """Les `gh` lancés dans ce bloc (même fil) relèvent du client partagé."""
    _SHARED.depth = getattr(_SHARED, "depth", 0) + 1
    try:
        yield
    finally:
        _SHARED.depth -= 1
#: #11312 (relectures) : `caller` ne prend que des mots d'une liste fermée ;
#: aucune forme (longueur, préfixe) ne distingue une valeur sensible d'un
#: mot, donc tout mot hors liste arrête l'étiquette
#: mots de commande des appelants de `gh` (ameesh, paquet-auto/horaire, outils)
_CALLER_COMMANDS = frozenset((
    "notify", "release", "tick", "doctor", "role", "run", "work", "github",
    "usage", "merge-pr", "land", "fire", "paquet", "sync-github", "plan", "ci",
    "status", "review", "show", "decide", "watch", "radar", "train", "deploy",
    "compose", "publish", "reconcile", "check", "sync", "list", "go"))
#: valeurs admises de `--only` (`notify.ONLY_PASSES`, `ROLE_ONLY_PASSES`) et
#: de `--pass` (`role_run`) ; `ci,issues` est admis si chaque part l'est
_CALLER_VALUES = {
    "--only": frozenset(("alerts", "take", "issues", "github-watch", "ci",
                         "fingerprints", "coherence")),
    "--pass": frozenset(("alerts", "release")),
}
#: options sans valeur, sautées (`--publish REF` prend une valeur : il arrête
#: l'étiquette, comme toute option hors de ces deux listes)
_CALLER_FLAGS = frozenset(("--once", "--json", "--dry-run", "--apply", "--fleet",
                           "--reconcile"))


def _caller_label(argv) -> str:
    """`ameesh notify ci`, `paquet-horaire.py tick` : le programme, ses mots
    de commande de `_CALLER_COMMANDS` et la valeur de `--only`/`--pass` prise
    dans `_CALLER_VALUES`. Tout autre mot ou option arrête l'étiquette : une
    valeur (`--password x`, un jeton, un nom) n'y entre jamais."""
    argv = [str(a) for a in argv or ()]
    if not argv:
        return ""
    words = [os.path.basename(argv[0])]
    named = None
    for arg in argv[1:]:
        if len(words) > 3:
            break
        if named:
            allowed, named = _CALLER_VALUES[named], None
            parts = arg.split(",")
            if not all(part in allowed for part in parts):
                break
            words.append(arg)
            continue
        if arg in _CALLER_VALUES:
            named = arg
            continue
        if arg in _CALLER_FLAGS:
            continue
        if arg not in _CALLER_COMMANDS:
            break                    # valeur, nom ou option inconnue
        words.append(arg)
    return " ".join(words)[:120]


def _spawn_hook(event, args) -> None:
    if event != "subprocess.Popen" or not _SPAWN["state_dir"]:
        return
    try:
        record_spawn(_SPAWN["state_dir"], *args)
    except Exception:  # noqa: BLE001 — la mesure ne fait jamais échouer un gh
        pass


def install_spawn_journal(env=None) -> None:
    """#11312 : consigne au journal des gestes chaque `gh` lancé par ce
    processus sans passer par le shim des tours.

    Le shim (#1645) ne couvre que les tours : l'exécuteur, les minuteries des
    rôles (`notify`, `release tick`, paquet horaire) et leurs enfants Python
    lançaient `gh` sans rien consigner, et ~4 700 appels par heure du jeton du
    mesh restaient « non attribués » le 28/12. Un hook d'audit (`sys.audit`)
    voit chaque `subprocess.Popen`, quel que soit l'appelant. Jamais bloquant."""
    import sys
    env = os.environ if env is None else env
    if env.get(SPAWN_JOURNAL_ENV) == "0":
        return                       # la suite de tests : jamais le journal de l'hôte
    base = env.get("AMEESH_GITHUB_STATE") or os.path.join(
        env.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "ameesh")
    _SPAWN["state_dir"] = base
    if not _SPAWN["installed"]:
        sys.addaudithook(_spawn_hook)
        _SPAWN["installed"] = True


def record_spawn(state_dir, executable, args, cwd=None, env=None, *, now=None) -> bool:
    """Consigne un `gh` lancé hors shim ; rend True s'il a été écrit."""
    import shutil
    import sys
    from .github_identity import ENV_JOURNAL, journal_pattern, sanitize_argv
    if isinstance(args, (str, bytes)):
        return False                 # commande shell : jamais analysée
    argv = [os.fsdecode(a) for a in args or ()]
    command = os.fsdecode(executable) if executable is not None else (argv[0] if argv else "")
    if os.path.basename(command) != "gh" or not argv:
        return False
    if getattr(_SHARED, "depth", 0):
        return False                 # #11491 : compté par le client partagé
    child = os.environ if env is None else env
    resolved = command if os.path.sep in command else (
        shutil.which(command, path=child.get("PATH")) or command)
    shim = os.path.join(str(state_dir), "github", "bin", "gh")
    if child.get(ENV_JOURNAL) and os.path.realpath(resolved) == os.path.realpath(shim):
        return False                 # le shim consigne lui-même ce geste
    now = time.time() if now is None else now
    line = json.dumps({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(now)),
        "agent": os.environ.get("AGENT_MAIL_NAME", ""),
        "turn": os.environ.get("AMEESH_TURN_ID", ""),
        "lot": os.environ.get("AMEESH_LOT", ""),
        "role": os.environ.get("AMEESH_ROLE", ""),
        "host": os.environ.get("AMEESH_HOST", ""),
        "pid": os.getpid(), "ppid": os.getppid(),
        "caller": _caller_label(sys.argv), "source": "popen",
        "argv": sanitize_argv(argv[1:])}, ensure_ascii=False)
    path = time.strftime(journal_pattern(str(state_dir)), time.gmtime(now))
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (line + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return True


def direct_usage(state_dir: str, hour: int) -> dict:
    """Les `gh` consignés pendant l'heure `hour` : ceux des tours par le shim,
    les autres par le hook des processus ameesh (#11312)."""
    from .github_identity import journal_pattern
    start = int(hour) * 3600
    path = time.strftime(journal_pattern(state_dir), time.gmtime(start))
    prefix = time.strftime("%Y-%m-%dT%H:", time.gmtime(start))
    by = collections.Counter()
    resources = collections.Counter()
    # `--paginate` : une invocation, autant d'appels que de pages (inconnu)
    paginated = 0
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if prefix not in line[:40]:
                    continue
                try:
                    geste = json.loads(line)
                except ValueError:
                    continue  # ligne coupée
                if not str(geste.get("ts", "")).startswith(prefix):
                    continue
                argv = [str(a) for a in geste.get("argv") or ()]
                bucket = _bucket_of(argv)
                command = " ".join(a for a in argv[:2] if not a.startswith("-"))
                # #11312 : hors tour, l'appelant (`ameesh notify ci`) tient lieu d'agent
                who = geste.get("agent") or (
                    "[%s]" % geste["caller"] if geste.get("caller") else "")
                by[(who, command, bucket)] += 1
                resources[bucket] += 1
                paginated += int("--paginate" in argv)
    except OSError:
        pass
    return {"invocations": sum(by.values()), "by_resource": dict(resources),
            "paginated": paginated, "top": _top(by, ("agent", "command", "resource"))}


def host_usage(state_dir: str, hour: int, *, host: str = "") -> dict:
    """Le relevé de l'hôte pour l'heure `hour` (epoch // 3600)."""
    from . import plan_github
    consumers = {}
    if str(state_dir or "").strip():
        try:
            consumers = plan_github.SharedReads(state_dir)._load().get("consumers") or {}
        except (OSError, ValueError):
            consumers = {}
    shared, observed = shared_usage(consumers, hour)
    return {"schema": SCHEMA, "host": host, "hour": int(hour),
            "label": _hour_label(hour), "shared": shared,
            "direct": direct_usage(state_dir, hour) if state_dir else
            {"invocations": 0, "by_resource": {}, "top": []},
            "observed": observed}


def publish(cfg, db, *, now: float | None = None) -> dict | None:
    """Publie une fois le relevé de la dernière heure close de cet hôte.

    Plusieurs exécuteurs partagent l'hôte : un verrou et un marqueur dans
    l'état de l'hôte font qu'un seul publie chaque heure. Rend le relevé
    publié, None s'il l'était déjà. Jamais bloquant pour l'appelant."""
    from . import storage
    state_dir, host = getattr(cfg, "state_dir", None), getattr(cfg, "host", None)
    if not (isinstance(state_dir, str) and state_dir and isinstance(host, str) and host):
        return None
    hour = int((time.time() if now is None else float(now)) // 3600) - 1
    folder = os.path.join(state_dir, "github")
    os.makedirs(folder, exist_ok=True)
    marker = os.path.join(folder, MARKER)
    with open(marker + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(marker, encoding="utf-8") as fh:
                done = int(fh.read().strip() or 0)
        except (OSError, ValueError):
            done = 0
        if done >= hour:
            return None
        usage = host_usage(state_dir, hour, host=host)
        storage.of(db).events.record(EVENT, "%s:%d" % (host, hour), None, usage)
        tmp = marker + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(str(hour))
        os.replace(tmp, marker)
        return usage


# --------------------------------------------------------------------------
# la vue tous hôtes
# --------------------------------------------------------------------------

def aggregate(usages: list[dict]) -> list[dict]:
    """Par heure, du plus récent au plus ancien : les hôtes, la somme attribuée
    (client partagé hors 304 + gh directs) et, sous `windows`, les fenêtres de
    quota vues pendant l'heure, chacune fusionnée sur TOUTES les heures et
    tous les hôtes (une fenêtre chevauche deux heures civiles, #10778)."""
    hours: dict = {}
    windows: dict = {}
    for usage in usages:
        if not isinstance(usage, dict) or usage.get("schema") not in SCHEMAS:
            continue
        hour = int(usage.get("hour") or 0)
        entry = hours.setdefault(hour, {"hour": hour, "label": _hour_label(hour),
                                        "hosts": {}, "observed": {}})
        host = usage.get("host") or "?"
        if host in entry["hosts"]:
            continue  # une seule publication par hôte et par heure
        shared, direct = usage.get("shared") or {}, usage.get("direct") or {}
        entry["hosts"][host] = {
            "shared_cost": int(shared.get("cost") or 0),
            "shared_not_modified": int(shared.get("not_modified") or 0),
            "direct": int(direct.get("invocations") or 0),
            "direct_by_resource": direct.get("by_resource") or {},
            "direct_paginated": int(direct.get("paginated") or 0),
            "top_shared": (shared.get("top") or [])[:5],
            "top_direct": (direct.get("top") or [])[:5]}
        for window, seen in (usage.get("observed") or {}).items():
            _merge_window(entry["observed"], window, seen)
            _merge_window(windows, window, seen)
    out = []
    for hour in sorted(hours, reverse=True):
        entry = hours[hour]
        entry["attributed"] = sum(h["shared_cost"] + h["direct"]
                                  for h in entry["hosts"].values())
        entry["windows"] = {w: dict(windows[w]) for w in entry["observed"]}
        out.append(entry)
    return out


def _window_line(window: str, seen: dict, limit: int) -> str:
    resource, _, reset = window.partition(":")
    at = time.strftime("%H:%M:%SZ", time.gmtime(int(reset))) if reset.isdigit() else reset
    # entre la première et la dernière réponse vues, le jeton a perdu hi − lo ;
    # le coût attribué compte aussi la réponse qui a vu `hi`
    lost = seen["hi"] - seen["lo"]
    hi_cost = seen.get("hi_cost")
    lower = max(0, lost - seen["cost"])
    upper = max(0, lost - max(0, seen["cost"] - 1))
    unattributed = str(upper if hi_cost == 1 else lower) if hi_cost in (0, 1) else (
        str(lower) if lower == upper else "%d–%d" % (lower, upper))
    return ("  %s jeton %s, remise %s : restant %d → %d, consommé ≥ %d depuis la remise ; "
            "attribué %d, non attribué %s"
            % (resource, seen.get("token") or "?", at, seen["hi"], seen["lo"],
               limit - seen["lo"], seen["cost"], unattributed))


def render(rows: list[dict], *, limit: int = 5000) -> list[str]:
    lines = []
    for entry in rows:
        windows = entry.get("windows") or {}
        core = sorted(w for w in windows if w.startswith("core:"))
        lines.append("%s : %d attribués (client partagé hors 304 + gh directs) ; %s"
                     % (entry["label"], entry["attributed"],
                        "fenêtres core (toutes heures et tous hôtes) :" if core
                        else "core observé : aucun relevé"))
        lines.extend(_window_line(w, windows[w], limit) for w in core)
        for host, h in sorted(entry["hosts"].items(),
                              key=lambda kv: -(kv[1]["shared_cost"] + kv[1]["direct"])):
            lines.append("  %-18s partagé %5d (+%d en 304)  gh directs %5d %s%s"
                         % (host, h["shared_cost"], h["shared_not_modified"], h["direct"],
                            json.dumps(h["direct_by_resource"], sort_keys=True),
                            " dont %d --paginate (pages non comptées)" % h["direct_paginated"]
                            if h["direct_paginated"] else ""))
            for row in h["top_shared"][:3]:
                lines.append("      partagé %5d  %s %s [%s]" % (
                    row["requests"], row.get("agent") or "-", row.get("caller") or "-",
                    row.get("resource") or "core"))
            for row in h["top_direct"][:3]:
                lines.append("      gh      %5d  %s gh %s [%s]" % (
                    row["requests"], row.get("agent") or "-", row.get("command") or "-",
                    row.get("resource") or "?"))
    if not rows:
        lines.append("aucun relevé github.usage publié sur la période")
    return lines


def main(argv: list[str] | None = None, *, cfg=None, db=None) -> int:
    p = argparse.ArgumentParser(prog="ameesh github usage",
                                description=__doc__.split("\n\n")[0])
    p.add_argument("--hours", type=int, default=3, help="heures closes montrées (24 au plus)")
    p.add_argument("--local", action="store_true",
                   help="l'heure en cours de CET hôte seulement, sans la base")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    if cfg is None:
        from .config import load
        cfg = load()
    hours = max(1, min(24, args.hours))
    now_hour = int(time.time() // 3600)
    if args.local:
        rows = aggregate([host_usage(cfg.state_dir, now_hour, host=cfg.host or "")])
    else:
        from . import storage
        own = db is None
        if own:
            from . import db as db_mod
            db = db_mod.connect(cfg)
        try:
            events = storage.of(db).events.recent_type(EVENT, 2, 50 * hours)
        finally:
            if own:
                db.close()
        rows = [r for r in aggregate([e.get("data") for e in events])
                if r["hour"] >= now_hour - hours]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, sort_keys=True))
    else:
        print("\n".join(render(rows)))
    return 0
