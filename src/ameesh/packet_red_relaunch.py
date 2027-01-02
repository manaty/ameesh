# SPDX-License-Identifier: AGPL-3.0-only
"""#11870 — paquet rouge sans retrait : le pilote relancé toutes les 5 min.

Constat (h-20270102-04) : la ci-full du paquet rougit sur un test à égalité
entre deux unités ; le tic `paquet-horaire` consigne le rouge, écrit une fois
au pilote, et personne ne recompose pendant 20 min, 24 places de CI libres.

Le tic retire désormais seul les unités que la bissection des préfixes ou le
fichier du test désignent sans ambiguïté, et recompose aussitôt. Ce qui reste
sans unité (doute, rejeu non concluant, retrait épuisé) est consigné avec une
marque (`rouge consigné <run> : … [rouge sans retrait (#11870) tête=<sha>
pilote=<nom>]`) et un courrier urgent. Ce module, appelé par le tic release
(chaque minute, sous le bail), relance ce pilote en urgent toutes les
`RELAUNCH_S` tant qu'aucun geste n'est vu sur le porteur depuis la marque :

* une tentative de (re)composition (`paquet-horaire: tentative `) ;
* une nouvelle demande de ci-full (`ci-label reserve|applied … sha=<tête>`),
  un run de la tête créé après la marque, ou le run consigné relancé ;
* la note explicite du pilote `rouge pris en main : …` ;
* un nouveau rouge consigné (l'épisode suivant prend la main) ;
* une tête gelée différente, un porteur clos ou fusionné.

Un envoi raté n'est pas journalisé : le passage suivant le retente. Une lecture
illisible (journal, gel) n'invente ni geste ni relance.
"""
from __future__ import annotations

import re
import time

from . import mail, storage, work

ACTOR = "ameesh"
#: mêmes valeurs que `scripts/paquet-horaire.py` (MARK_RED, RED_AMBIGUOUS_TAG,
#: RED_TAKEN_PREFIX, RED_RELAUNCH_S) ; les témoins vérifient l'accord.
MARK_RED = "paquet-horaire: rouge consigné "
TAKEN_PREFIX = "rouge pris en main : "
RELAUNCH_S = 300
RELAUNCH_PREFIX = "paquet-horaire: rouge sans retrait relancé "
ATTEMPT_PREFIX = "paquet-horaire: tentative "
_TAG = re.compile(
    r"\[rouge sans retrait \(#11870\) tête=(?P<sha>[0-9a-f]{40}) pilote=(?P<pilot>[^\]\s]+)\]$")
_RUN = re.compile(r"^paquet-horaire: rouge consigné (?P<run>\S+) : ")
_CI_LABEL = re.compile(r"^ci-label (?:reserve|applied) .*\bsha=(?P<sha>[0-9a-f]{40})\b")
_OPEN_STATES = ("intake", "build", "qa", "validated", "blocked", "waiting_human")
_IN_FLIGHT = ("running", "queued", "pending", "in_progress", "waiting", "requested")


def _text(value) -> str:
    return str(value or "").strip()


def episode(events: list[dict]) -> dict | None:
    """Le dernier rouge consigné du porteur, s'il porte la marque #11870.

    `events` : les notes du porteur, des plus anciennes aux plus récentes.
    Rend `{id, ts, run, sha, pilot}` ou None (dernier rouge sans marque :
    courrier simple, rien à relancer)."""
    last = None
    for event in events:
        if _text(event.get("note")).startswith(MARK_RED):
            last = event
    if last is None:
        return None
    note = _text(last.get("note"))
    tag = _TAG.search(note)
    run = _RUN.match(note)
    if not tag or not run:
        return None
    return {"id": int(last.get("id") or 0), "ts": float(last.get("created_ts") or 0),
            "run": run.group("run"), "sha": tag.group("sha"),
            "pilot": tag.group("pilot")}


def _run_ts(row: dict) -> float:
    """Instant de création du run (GitHub), sinon de sa première vue ; 0 si
    illisible."""
    for key in ("created_ts", "first_seen_ts"):
        try:
            value = float(row.get(key) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    return 0.0


def gesture(events: list[dict], red: dict, runs: list[dict] | None) -> str:
    """Le geste vu depuis la marque, ou "" (relance due)."""
    for event in events:
        if int(event.get("id") or 0) <= red["id"]:
            continue
        note = _text(event.get("note"))
        if note.startswith(ATTEMPT_PREFIX):
            return "recomposition"
        if note.startswith(TAKEN_PREFIX):
            return "pris en main"
        found = _CI_LABEL.match(note)
        if found and found.group("sha") == red["sha"]:
            return "ci-full redemandée"
    for row in runs or ():
        if _text(row.get("head_sha")).lower() != red["sha"]:
            continue
        if _text(row.get("run_id")) != red["run"]:
            # un run de la même tête antérieur à la marque (rejeu d'avant
            # l'épisode) n'est pas un geste ; instant illisible : rien inventé
            if _run_ts(row) > red["ts"]:
                return "nouveau run %s" % _text(row.get("run_id"))
            continue
        if _text(row.get("status")).lower() in _IN_FLIGHT:
            return "run relancé"
    return ""


def last_reminder(events: list[dict], red: dict) -> tuple[float, int]:
    """(instant de la dernière relance ou de la marque, nombre de relances)."""
    at, count = red["ts"], 0
    for event in events:
        if int(event.get("id") or 0) > red["id"] \
                and _text(event.get("note")).startswith(RELAUNCH_PREFIX):
            at = max(at, float(event.get("created_ts") or 0))
            count += 1
    return at, count


def _carriers(db, app: str, target: str) -> list[dict]:
    from . import packet_watch
    st = storage.of(db)
    rows: dict[int, dict] = {}
    for state in _OPEN_STATES:
        for row in st.work.items(state=state, assignee=None, limit=None) or ():
            if packet_watch._carrier(row, app, target, composing=False):
                rows[int(row["id"])] = row
    out = []
    for key in sorted(rows):
        # la ligne de liste ne porte pas le gel ; le détail le porte
        try:
            detailed = work.get(db, key)
        except Exception:  # noqa: BLE001 - lecture impossible : porteur écarté
            detailed = None
        if detailed is not None:
            out.append(dict(rows[key], **detailed))
    return out


def _default_send(db, recipient: str, body: str, payload: dict, carrier: int):
    return mail.send(db, work.SYSTEM_SENDER, recipient, body, kind="event",
                     work_item_id=str(int(carrier)), payload=payload)


def _runs(db, carrier: int) -> list[dict] | None:
    try:
        return list(storage.of(db).ci.for_lot(int(carrier), 5) or ())
    except Exception:  # noqa: BLE001 - relevé CI illisible : les notes suffisent
        return None


def watch(cfg, db, watch_obj, *, now: float | None = None, dry_run: bool = False,
          send=None, carriers=None, runs_of=None) -> list[dict]:
    """Un passage pour un projet : une relance par porteur dû, au plus."""
    now = time.time() if now is None else float(now)
    name = getattr(watch_obj, "name", "")
    app = getattr(watch_obj, "app", "") or name
    target = _text(getattr(watch_obj, "target", ""))
    send = send or (lambda recipient, body, payload, carrier:
                    _default_send(db, recipient, body, payload, carrier))
    runs_of = runs_of or (lambda carrier: _runs(db, carrier))
    rows = carriers if carriers is not None else _carriers(db, app, target)
    out: list[dict] = []
    for row in rows:
        carrier = int(row["id"])
        base = {"project": name, "result": "packet-red-relaunch", "carrier": carrier}
        try:
            events = work.events_noted(db, carrier, "", 0.0) or []
        except Exception as exc:  # noqa: BLE001 - journal illisible : rien inventé
            out.append(dict(base, result="error", error="%s: %s" % (type(exc).__name__, exc)))
            continue
        red = episode(events)
        if red is None:
            continue
        frozen = _text(row.get("frozen_sha")).lower()
        if frozen and frozen != red["sha"]:
            continue
        seen = gesture(events, red, runs_of(carrier))
        if seen:
            continue
        at, count = last_reminder(events, red)
        if now - at < RELAUNCH_S:
            continue
        waited = max(0.0, now - red["ts"])
        body = ("Porteur #%d (%s) : ci-full rouge (run %s, tête %s) sans retrait "
                "automatique depuis %.0f min ; relance %d (#11870, toutes les %d min). "
                "Geste attendu : retirer l'unité fautive et recomposer "
                "(`scripts/paquet-horaire.py recompose --carrier %d --exclude LOT`), "
                "relancer la ci-full, ou noter `%s…` au porteur. "
                "Détail : `ameesh ci status %d`."
                % (carrier, _text(row.get("branch")), red["run"], red["sha"][:12],
                   waited / 60.0, count + 1, RELAUNCH_S // 60, carrier,
                   TAKEN_PREFIX, carrier))
        payload = {"urgent": True, "packet_red_relaunch": {
            "project": name, "carrier": carrier, "run": red["run"],
            "sha": red["sha"], "relaunch": count + 1,
            "waited_s": round(waited, 1)}}
        if dry_run:
            out.append(dict(base, action="would-relaunch", notify=[red["pilot"]]))
            continue
        try:
            send(red["pilot"], body, payload, carrier)
        except Exception as exc:  # noqa: BLE001 - retenté au passage suivant
            out.append(dict(base, result="not-delivered", action="relaunch",
                            error="%s: %s" % (type(exc).__name__, exc)))
            continue
        entry = dict(base, action="relaunched", notify=[red["pilot"]], relaunch=count + 1)
        try:
            work.note(db, carrier, "%srun=%s n=%d pilote=%s"
                      % (RELAUNCH_PREFIX, red["run"], count + 1, red["pilot"]),
                      actor=ACTOR)
        except Exception as exc:  # noqa: BLE001 - relance faite, note manquante
            entry["warning"] = "journal note failed: %s" % exc
        out.append(entry)
    return out
