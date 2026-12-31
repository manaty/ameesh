# SPDX-License-Identifier: AGPL-3.0-only
"""#6088 — les unités d'un paquet ouvert SANS lot porteur (composition à la main).

Un paquet composé à la main (branche `integration/paquet*`, PR ouverte) n'a
pas toujours de lot porteur : `planned_waits.packet_carriers` ne le voit pas,
et l'unité qu'il transporte lève une alerte SLO « review GO → merge » jusqu'au
niveau 3 alors que sa fusion est déjà dans la CI du paquet (#6067, #6069,
06/11).

Conditions du pilote (mesh-design, 07/11 01:10Z, note du lot) :

1. l'appartenance se lit aux trailers `ameesh-work:` des commits de
   composition de la branche ouverte (le lecteur de `packet record` et de
   `planned_waits.packet_trailers`), jamais au manifeste ;
2. « en paquet » seulement tant que la PR est ouverte ET que sa tête contient
   la tête gelée de l'unité. Forge ou commit illisible : aucune conclusion,
   l'alerte part comme avant et nomme l'échec — jamais de silence ;
3. rien de propre à un projet en dur : le dépôt vient du lot
   (`work.lot_repository`).

Une unité ainsi portée n'a pas d'escalade propre, comme une unité d'un paquet
à porteur (#2919) : sa ligne `verdict_merge` est retirée, sans trace. #6104 :
aucun lot porteur ne surveille une telle PR, donc ce silence est borné. La
ligne reste, et nomme la PR, quand la CI de la PR est rouge, ou quand la PR est
ouverte depuis plus longtemps que la cible de l'étape (la cible SLO de la
ligne, aucune durée propre à ce module) : un paquet rouge, abandonné ou
immobile demande une alerte. Un dépassement de durée seul est décrit comme
une PR encore en cours, après relecture de son état sur la forge (#7436).

La liste des PR ouvertes est lue une fois par dépôt et par passe, et gardée
`TTL_S` entre deux passes (borne de coût de la passe d'alertes, comme
`gate_cache` #3761). Une passe à blanc de `db.batched` ne lit pas la forge.
"""
from __future__ import annotations

import json
import os
import re
import time

#: préfixe des branches de paquet (§11 bis/§12)
PACKET_PREFIX = "integration/paquet"
#: durée de vie de la liste des PR ouvertes d'un dépôt, entre deux passes
TTL_S = 300.0
#: au plus ce nombre de PR ouvertes lues par dépôt
MAX_PRS = 50

_OPEN: dict[str, tuple[float, list[dict] | None, str]] = {}


def _default_gh(args: list[str]):
    from . import land
    return land._gh(args, timeout=30.0)


def open_packets(slug: str, *, gh=None, now: float | None = None,
                 cache: dict | None = None, reads=None) -> tuple[list[dict] | None, str]:
    """Les PR ouvertes `integration/paquet*` de `slug` : `(prs, "")`, ou
    `(None, raison)` quand la forge ne répond pas lisiblement."""
    now = time.time() if now is None else float(now)
    store = _OPEN if cache is None else cache
    hit = store.get(slug)
    if hit is not None and now - hit[0] < TTL_S:
        return hit[1], hit[2]
    # Les passages notify --once ne partagent pas _OPEN. Garder la même
    # durée de vie sur disque évite de repayer GraphQL à chaque processus.
    key = "forge-packets/open/" + slug
    entry = reads.cached(key) if reads is not None else None
    if (entry is not None and reads.fresh(entry, now=now, ttl=TTL_S)
            and isinstance(entry.value, list)
            and all(isinstance(row, dict) for row in entry.value)):
        store[slug] = (entry.read_ts, entry.value, "")
        return entry.value, ""
    prs: list[dict] | None
    reason = ""
    try:
        proc = (gh or _default_gh)(
            ["pr", "list", "--repo", slug, "--state", "open", "--limit", str(MAX_PRS),
             "--json", "number,headRefName,headRefOid,baseRefName,createdAt,statusCheckRollup"])
        if proc.returncode != 0:
            raise ValueError("gh pr list rc %s" % proc.returncode)
        rows = json.loads(proc.stdout or "[]")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError("gh pr list: unexpected output")
        prs = [{"number": int(r["number"]), "branch": str(r["headRefName"]),
                "head": str(r.get("headRefOid") or ""),
                "base": str(r.get("baseRefName") or ""),
                "created_ts": _iso_ts(r.get("createdAt")),
                "ci": ci_state(r.get("statusCheckRollup"))}
               for r in rows
               if str(r.get("headRefName") or "").startswith(PACKET_PREFIX)]
    except Exception as exc:  # noqa: BLE001 — forge illisible : aucune conclusion
        prs, reason = None, "forge unreadable (%s)" % str(exc)[:120]
    if reads is not None and prs is not None:
        reads.store(key, prs, read_ts=now)
    store[slug] = (now, prs, reason)
    return prs, reason


#: conclusions d'un check (CheckRun) ou états d'un statut (StatusContext) rouges ;
#: CANCELLED n'en est pas : un run annulé est d'ordinaire remplacé sur la même
#: tête, et un paquet laissé annulé tombe sous la borne de durée
_RED = frozenset({"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE",
                  "ERROR"})
#: un check pas encore conclu
_RUNNING = frozenset({"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED",
                      "EXPECTED"})


def ci_state(rollup) -> str:
    """#6104 : l'état des checks de la tête d'une PR : `red` dès qu'un check
    est rouge, sinon `running` tant qu'un check n'est pas conclu, sinon
    `green` ; `none` sans aucun check. Une forme illisible rend `none` : elle
    ne lève pas le silence à elle seule (la borne de durée reste)."""
    if not isinstance(rollup, list) or not rollup:
        return "none"
    running = False
    for check in rollup:
        if not isinstance(check, dict):
            continue
        conclusion = str(check.get("conclusion") or "").upper()
        state = str(check.get("state") or "").upper()
        status = str(check.get("status") or "").upper()
        if conclusion in _RED or state in _RED:
            return "red"
        if (status and status != "COMPLETED") or state in _RUNNING:
            running = True
    return "running" if running else "green"


def _iso_ts(value) -> float | None:
    """`2026-11-07T03:05:09Z` → epoch ; `None` si absent ou illisible."""
    import datetime as _dt
    try:
        return _dt.datetime.fromisoformat(
            str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def stale_reason(found: dict, target_s, now: float) -> str:
    """Pourquoi alerter sur la PR : CI rouge ou durée au-delà de la cible.

    L'âge seul ne signifie pas que la PR ne porte plus la fusion (#7436).
    """
    if found.get("ci") == "red":
        return "its CI is red"
    created = found.get("created_ts")
    if created is not None and target_s:
        age = float(now) - float(created)
        if age > float(target_s):
            status = "still running" if found.get("ci") == "running" else "still open"
            return "%s past target: open for %ds, beyond the step target (%ds)" % (
                status, int(age), int(target_s))
    return ""


def _refresh_packet(slug: str, pr: dict, *, gh=None, cache=None) -> dict:
    """Relire une PR trop âgée avant toute alerte, une fois par passe."""
    key = ("packet-state", slug, pr["number"])
    if cache is not None and key in cache:
        return cache[key]
    try:
        proc = (gh or _default_gh)([
            "pr", "view", str(pr["number"]), "--repo", slug, "--json",
            "state,headRefName,headRefOid,baseRefName,createdAt,statusCheckRollup"])
        if proc.returncode:
            raise ValueError("gh pr view rc %s" % proc.returncode)
        row = json.loads(proc.stdout)
        state = row["state"]
        if state not in ("OPEN", "CLOSED", "MERGED"):
            raise ValueError("unexpected PR state")
        created = _iso_ts(row["createdAt"])
        if created is None:
            raise ValueError("unreadable creation date")
        result = dict(pr, state=state, branch=str(row["headRefName"]),
                      head=str(row["headRefOid"] or ""), base=str(row["baseRefName"]),
                      created_ts=created,
                      ci=ci_state(row.get("statusCheckRollup")))
    except Exception as exc:  # noqa: BLE001 — le doute ne tait pas l'alerte
        result = {"unreadable": "PR #%d: fresh state unreadable (%s)" % (
            pr["number"], str(exc)[:120])}
    if cache is not None:
        cache[key] = result
    return result


def _frozen_head(milestones) -> str:
    heads = [m for m in milestones or () if m.get("kind") == "frozen" and m.get("sha")]
    if not heads:
        return ""
    last = max(heads, key=lambda m: (float(m.get("at_ts") or m.get("ts") or 0),
                                     int(m.get("id") or 0)))
    return str(last["sha"])


def vehicle(cfg, row: dict, milestones, *, db=None, gh=None, now: float | None = None,
            cache: dict | None = None, target_s=None) -> dict:
    """La PR de paquet ouverte qui porte ce lot.

    Rend `{"pr": n, "branch": b, "head": h, "created_ts": t, "ci": état}`
    quand une PR ouverte
    `integration/paquet*` cite le lot dans ses trailers de composition et
    que sa tête contient la tête gelée du lot ; `{"unreadable": raison}`
    quand on ne peut pas conclure ; `{}` quand aucune PR ne le porte.
    Si l'âge dépasse `target_s`, l'état est relu avant de conclure. Une PR
    fusionnée dont la tête porte toujours le gel rend aussi `merged=True`.
    """
    from . import planned_waits, work
    from . import plan_git

    rid = int(row["id"])
    frozen = _frozen_head(milestones)
    if not frozen:
        return {}
    try:
        slug = work.lot_repository(row, cfg)
    except Exception:  # noqa: BLE001 — dépôt du lot inconnu : aucun véhicule lisible
        return {}
    reads = None
    state_dir = str(getattr(cfg, "state_dir", "") or "").strip()
    if state_dir and gh is None:
        from . import plan_github
        reads = plan_github.SharedReads(
            state_dir, scope=plan_github.reads_scope(os.environ.get("GITHUB_API_URL"),
                                                      plan_github.token_of(os.environ)))
    prs, reason = open_packets(slug, gh=gh, now=now, cache=cache, reads=reads)
    if prs is None:
        return {"unreadable": reason}
    if not prs:
        return {}
    from . import fire, lot_class
    # #6825 : le chemin radar peut appartenir à l'ancien hôte du pilote.
    # Garder la résolution du canon, puis utiliser les mêmes sources locales
    # que la porte de revue (#6765), en vérifiant l'identité du dépôt.
    repo = fire._checkout(lot_class.repository(cfg, row))
    if repo and not fire._same_repository(repo, slug):
        repo = None
    if not repo:
        repo = fire.review_checkout(cfg, db, row, slug=slug, caller=True)
    unreadable = ""
    for pr in prs:
        # #7436 : une liste de PR en cache ne prouve pas qu'une PR ancienne
        # est encore ouverte. Le rouge est une cause distincte de son âge.
        if pr.get("ci") != "red" and stale_reason(
                pr, target_s, time.time() if now is None else now):
            pr = _refresh_packet(slug, pr, gh=gh, cache=cache)
            if pr.get("unreadable"):
                unreadable = pr["unreadable"]
                continue
            if pr["state"] == "CLOSED" or not pr["branch"].startswith(PACKET_PREFIX):
                continue
        if not repo:
            unreadable = "PR #%d: no local clone of %s" % (pr["number"], slug)
            continue
        if not pr["head"]:
            unreadable = "PR #%d: head absent from forge response" % pr["number"]
            continue
        # Un clone du bon origin peut être resté avant la composition.
        # Le registre local peut déjà disposer de la tête de cette PR.
        read_repo = repo
        if plan_git._git(read_repo, "cat-file", "-e", pr["head"] + "^{commit}").returncode:
            alternate = fire.review_checkout(cfg, db, row, slug=slug, caller=True)
            if alternate and not plan_git._git(
                    alternate, "cat-file", "-e", pr["head"] + "^{commit}").returncode:
                read_repo = alternate
            else:
                # Le clone peut précéder la composition : récupérer la ref de
                # PR explicite, puis lire le SHA observé (jamais FETCH_HEAD).
                plan_git._git(read_repo, "fetch", "--quiet", "--no-tags",
                              "--no-write-fetch-head", "--",
                              "origin", "refs/pull/%d/head" % pr["number"],
                              timeout=30.0)
        members = planned_waits.packet_trailers(
            read_repo, {"branch": pr["branch"], "branch_head": pr["head"]},
            pr["base"] or None, head=pr["head"])
        if members is None:
            unreadable = "PR #%d: head %s not readable locally" % (
                pr["number"], pr["head"][:12])
            continue
        if rid not in members:
            continue
        ancestry = plan_git._git(read_repo, "merge-base", "--is-ancestor", frozen, pr["head"])
        if ancestry.returncode not in (0, 1):
            unreadable = "PR #%d: ancestry of frozen head %s not readable locally" % (
                pr["number"], frozen[:12])
            continue
        if ancestry.returncode != 0:
            continue  # cité, mais la tête du paquet ne contient pas ce gel
        found = {"pr": pr["number"], "branch": pr["branch"], "head": pr["head"],
                 "created_ts": pr.get("created_ts"), "ci": pr.get("ci") or "none"}
        if pr.get("state") == "MERGED":
            found["merged"] = True
        return found
    return {"unreadable": unreadable} if unreadable else {}


#: #11568 : note posée par le tic horaire sur le porteur quand le pilote a
#: poussé une correction en avant au-dessus d'une composition lisible.
_FORWARD_FIX = re.compile(
    r"^paquet-horaire: correction en avant au pilote "
    r"([0-9a-f]{4,64}) \(composition lue sur ([0-9a-f]{4,64})\)")


def carrier_state(slug: str, branch: str, *, gh=None, now: float | None = None,
                  cache: dict | None = None) -> dict:
    """#11568 : état frais de la PR porteuse d'une branche de paquet.

    Relit la forge à l'instant de la passe, au-delà de la seule liste des PR
    ouvertes : une PR fusionnée pendant la CI ne doit plus déclencher
    d'escalade pour ses unités. Rend `{"state", "number", "head", ...}` pour
    `OPEN`, `MERGED` ou `CLOSED`, `{"state": ""}` quand la branche n'a aucune
    PR, ou `{"unreadable": raison}` quand la forge ne répond pas lisiblement.
    `cache` est un cache de passe (une lecture par `(dépôt, branche)`)."""
    key = ("carrier-state", slug, branch)
    if cache is not None and key in cache:
        return cache[key]
    fields = ("number,state,headRefName,headRefOid,baseRefName,createdAt,"
              "statusCheckRollup")
    result: dict
    try:
        proc = (gh or _default_gh)(
            ["pr", "list", "--repo", slug, "--head", branch, "--state", "all",
             "--limit", "10", "--json", fields])
        if proc.returncode != 0:
            raise ValueError("gh pr list --head rc %s" % proc.returncode)
        rows = json.loads(proc.stdout or "[]")
        if not isinstance(rows, list):
            raise ValueError("gh pr list --head: unexpected output")
        rows = [row for row in rows if isinstance(row, dict)
                and str(row.get("headRefName") or "") == branch]
        if not rows:
            result = {"state": "", "branch": branch}
        else:
            order = {"OPEN": 0, "MERGED": 1, "CLOSED": 2}
            row = min(rows, key=lambda item: order.get(
                str(item.get("state") or "").upper(), 3))
            state = str(row.get("state") or "").upper()
            if state not in order:
                raise ValueError("unexpected PR state %r" % state)
            result = {"number": int(row["number"]), "state": state,
                      "branch": branch, "head": str(row.get("headRefOid") or ""),
                      "base": str(row.get("baseRefName") or ""),
                      "created_ts": _iso_ts(row.get("createdAt")),
                      "ci": ci_state(row.get("statusCheckRollup"))}
    except Exception as exc:  # noqa: BLE001 — forge illisible : l'appelant décide
        result = {"unreadable": "carrier PR state unreadable (%s)" % str(exc)[:120]}
    if cache is not None:
        cache[key] = result
    return result


def _recorded_carriers(db, row: dict, marks) -> list[dict]:
    """#11568 : appartenances enregistrées d'une unité, avec leurs preuves.

    Lit `work_packet_members` sans forge ni Git : un porteur ouvert ou livré
    (pas clos sans fusion) dont le gel composé est le gel effectif courant de
    l'unité. Chaque entrée porte la tête composée enregistrée, les têtes
    connues du porteur (gel, fusion, tête de branche observée) et les notes
    de correction en avant lues au journal du porteur."""
    from . import plan_git, storage, work_lifecycle as lifecycle

    try:
        st = storage.of(db)
        if marks is None:
            marks = st.work.milestones(int(row["id"]), None)
        freeze = plan_git.latest_freeze(list(marks or ())) or {}
        frozen = plan_git.commit_id(freeze.get("sha"))
        if not frozen:
            return []
        members = st.work.packet_members(item_ids=[int(row["id"])])
    except Exception:  # noqa: BLE001 — lecture illisible : aucune preuve
        return []
    out: list[dict] = []
    for member in members or ():
        try:
            package_id = int(member["package_id"])
        except (KeyError, TypeError, ValueError):
            continue
        state = str(member.get("package_state") or "").strip()
        if not state or state == lifecycle.CLOSED:
            continue
        if state in lifecycle.COMPLETED and state not in lifecycle.DELIVERED:
            continue
        source = (plan_git.commit_id(member.get("source_sha"))
                  or plan_git.commit_id(member.get("frozen_sha")))
        recorded = plan_git.commit_id(member.get("head_sha"))
        if not source or not recorded or not plan_git.same_commit(source, frozen):
            continue
        heads: list[str] = []
        for key in ("package_frozen_sha", "package_merged_sha"):
            sha = plan_git.commit_id(member.get(key))
            if sha and sha not in heads:
                heads.append(sha)
        try:
            carrier = st.work.get(package_id) or {}
        except Exception:  # noqa: BLE001 — tête observée facultative
            carrier = {}
        branch = str(member.get("package_branch") or member.get("carrier_branch")
                     or carrier.get("branch") or "").strip()
        observed = plan_git.commit_id(carrier.get("branch_head"))
        if observed and observed not in heads:
            heads.append(observed)
        try:
            events = st.progress.lot_events([package_id])
        except Exception:  # noqa: BLE001 — journal illisible : pas de note
            events = []
        notes: list[tuple[str, str]] = []
        for event in events or ():
            match = _FORWARD_FIX.match(str(event.get("note") or ""))
            if match:
                notes.append((match.group(1).lower(), match.group(2).lower()))
        out.append({
            "package_id": package_id, "package_state": state,
            "branch": branch, "recorded_head": recorded,
            "carrier_heads": heads, "forward_notes": notes,
        })
    return out


def _carrier_proof(carrier: dict, extra_heads=(), *, fresh_only: bool = False) -> str:
    """La preuve qui rattache la tête enregistrée à une tête connue du
    porteur : `composition` (même tête), `forward-fix` (note de correction
    en avant au pilote au-dessus de cette composition), ou "".

    `fresh_only` (PR porteuse relue) : seules `extra_heads`, la tête fraîche
    de la PR, font foi ; les têtes locales enregistrées peuvent être
    périmées et ne prouvent rien contre une PR qui a avancé ou changé. Sans
    tête fraîche lisible, aucune preuve n'est rendue."""
    from . import plan_git

    heads: list[str] = []
    if not fresh_only:
        heads.extend(carrier.get("carrier_heads") or ())
    for head in extra_heads or ():
        sha = plan_git.commit_id(head)
        if sha and sha not in heads:
            heads.append(sha)
    recorded = plan_git.commit_id(carrier.get("recorded_head"))
    if not recorded:
        return ""
    if not heads:
        return "" if fresh_only else "composition"
    if any(plan_git.same_commit(recorded, head) for head in heads):
        return "composition"
    notes = list(carrier.get("forward_notes") or ())
    if not notes:
        return ""
    frontier = [recorded]
    seen = {recorded}
    while frontier:
        current = frontier.pop(0)
        for head, base in notes:
            if not plan_git.same_commit(base, current):
                continue
            if any(plan_git.same_commit(head, target) for target in heads):
                return "forward-fix"
            if head not in seen:
                seen.add(head)
                frontier.append(head)
    return ""


def carried_unit(db, cfg, row: dict, marks, *, gh=None, now: float | None = None,
                 cache: dict | None = None, read_forge: bool = True) -> dict | None:
    """#11568 : ce lot est-il l'unité d'un paquet ouvert ou fusionné ?

    L'appartenance vient de l'instantané de composition enregistré
    (`work_packet_members`) : gel effectif de l'unité égal au gel composé, et
    preuve que la tête enregistrée est encore celle du porteur — même tête
    gelée/fusionnée/observée, ou correction en avant au pilote notée au
    paquet au-dessus de cette composition. L'état de la PR porteuse est relu
    à l'instant de l'appel (sans passe à blanc) : quand elle répond
    lisiblement, seule sa tête fraîche prouve (jamais une tête locale
    périmée) ; une PR fusionnée est une preuve de paquet livré, une PR close
    sans fusion n'en est pas une. Forge illisible ou absente : l'état
    enregistré du porteur reste la preuve, sans silence pour un porteur clos.
    Rend l'entrée du porteur avec `evidence` et `merged`, ou None."""
    from . import plan_git, work, work_lifecycle as lifecycle

    candidates = _recorded_carriers(db, row, marks)
    if not candidates:
        return None
    slug = ""
    try:
        slug = work.lot_repository(row, cfg) or ""
    except Exception:  # noqa: BLE001 — dépôt illisible : lecture forge sautée
        slug = ""
    for carrier in candidates:
        state = carrier["package_state"]
        fresh = None
        if read_forge and slug and carrier.get("branch"):
            fresh = carrier_state(slug, carrier["branch"], gh=gh, now=now,
                                  cache=cache)
        if fresh:
            pr_state = str(fresh.get("state") or "").upper()
            if pr_state == "CLOSED":
                continue
            if pr_state in ("OPEN", "MERGED"):
                # La tête fraîche de la PR seule prouve la composition : une
                # tête locale périmée ne doit pas taire l'alerte d'une unité
                # retirée ou d'une PR qui a changé sans correction notée.
                fresh_head = plan_git.commit_id(fresh.get("head"))
                if not fresh_head:
                    continue
                how = _carrier_proof(carrier, [fresh_head], fresh_only=True)
                if how:
                    return dict(carrier, evidence=how, pr=fresh,
                                merged=pr_state == "MERGED")
                continue
            # PR absente ou état illisible : l'état enregistré tranche.
        if state in lifecycle.DELIVERED:
            how = _carrier_proof(carrier)
            if how:
                return dict(carrier, evidence=how, merged=True)
            continue
        if state not in lifecycle.COMPLETED:
            how = _carrier_proof(carrier)
            if how:
                return dict(carrier, evidence=how, merged=False)
    return None
