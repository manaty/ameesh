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
import fcntl
import json
import os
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


def direct_usage(state_dir: str, hour: int) -> dict:
    """Les `gh` des tours consignés par le shim pendant l'heure `hour`."""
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
                by[(geste.get("agent") or "", command, bucket)] += 1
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
