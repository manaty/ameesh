# SPDX-License-Identifier: AGPL-3.0-only
"""#11805 — veille d'âge des étapes de paquet : relance, réattribution, écartement.

Panne observée (#277044) : une étape de paquet attend en silence (par exemple
un porteur composé, « start by mesh-design », sans exécutant). La veille mesure
l'âge de quatre étapes, à partir de faits datés (jamais d'une durée supposée) :

* `ready_without_packet` : un lot `validated` du projet n'est membre d'aucun
  porteur ouvert ; âge depuis `packet_watch.ready_since` (transition `qa`/
  `validated` ou dernier jalon prêt), à défaut `updated_ts` ;
* `composed_without_executor` : un porteur ouvert porte une composition
  enregistrée et n'a ni exécutant désigné ni début (ni délégation en cours,
  ni assigné hors pilote) ; âge depuis la dernière composition ;
* `freeze_not_head` : un porteur ouvert a une tête gelée différente de sa tête
  de branche (`frozen_sha` ≠ `branch_head`) ; âge depuis le plus récent des
  deux relevés ;
* `green_without_merge` : un porteur ouvert est gelé sur sa tête de branche,
  sa CI y est entièrement verte (dernier essai de chaque workflow), et il
  n'est pas fusionné ; âge depuis la fin du dernier job vert.

Les quatre seuils (secondes) viennent du bloc optionnel `packet_stages` du
canon (`mechanics.PacketStages`) : sans bloc, la veille est désactivée et
aucun seuil n'est inventé.

Escalade (`slo.level(age, seuil)` : 1×, 2×, 3×), un geste par épisode et par
niveau, journalisé sur le porteur (sur le lot lui-même quand aucun porteur
n'existe encore) sous le préfixe `packet-age: ` :

1. relance l'exécutant (le composeur désigné pour un lot sans paquet, sinon
   l'assigné du porteur) par courrier d'événement ;
2. désigne un autre exécutant : le porteur est réattribué, sous garde
   (`if_holder`), à un agent au repos (`sous_utilisation.idle_agents`) ; sans
   porteur (étape 1), le pilote est sollicité pour désigner un autre
   composeur ;
3. écarte le lot bloquant : pour un porteur horaire recomposable, un membre
   dont le gel a bougé depuis la composition (ou nommé par le dernier état
   `auto-merge held`/`not-armed` pertinent du gel courant, tête et date du gel
   comprises) est exclu par
   `scripts/paquet-horaire.py recompose --exclude` sur la tête gelée
   (`--expect-head`). Sans bloquant identifiable ou hors porteur horaire,
   l'échéance est portée au pilote (échec fermé : aucun retrait inventé) et
   journalisée.

Un geste qui échoue (courrier, attribution, recomposition) n'est pas
journalisé : le passage suivant le retente. Les lectures incertaines
n'inventent ni âge ni bloquant : l'étape est écartée de ce passage.
"""
from __future__ import annotations

import dataclasses
import math
import os
import pathlib
import re
import subprocess
import sys
import time

from . import mail, packet_head, slo, storage, work, work_lifecycle as lifecycle

#: acteur des gestes mécaniques (comme les autres notes de l'outillage)
ACTOR = "ameesh"
#: préfixe des notes de journal de la veille
NOTE_PREFIX = "packet-age: "
#: étape → clé du bloc canon, et libellé lisible
STAGE_THRESHOLDS = {
    "ready_without_packet": "ready_without_packet_seconds",
    "composed_without_executor": "composed_without_executor_seconds",
    "freeze_not_head": "freeze_not_head_seconds",
    "green_without_merge": "green_without_merge_seconds",
}
STAGE_LABELS = {
    "ready_without_packet": "validé sans paquet",
    "composed_without_executor": "composé sans exécutant",
    "freeze_not_head": "gel ≠ tête",
    "green_without_merge": "vert sans fusion",
}
#: marques de journal de la fusion automatique lues pour le bloquant
_AUTO_MERGE_PREFIX = "auto-merge "
_MEMBER_REF = re.compile(r"#(\d+)\b")
_AGE_NOTE = re.compile(
    r"^packet-age: (?P<stage>[a-z_]+) level=(?P<level>\d+) anchor=(?P<anchor>\S+)")
#: états de porteur ouverts (mêmes que `packet_watch`)
_OPEN_STATES = (lifecycle.REQUESTED, lifecycle.IN_PROGRESS, lifecycle.QA,
                lifecycle.VALIDATED, lifecycle.BLOCKED, lifecycle.WAITING_HUMAN)
#: motifs de branches qui ne sont jamais des unités de paquet
_NON_PACKET_BRANCHES = ("canon/", "review/", "integration/")


@dataclasses.dataclass(frozen=True)
class Finding:
    """Une étape de paquet dont l'âge dépasse son seuil (niveau >= 1)."""

    stage: str
    subject: int
    carrier: int | None
    blocking: int | None
    anchor: str
    since_ts: float
    age_s: float
    threshold_s: float
    level: int
    executor: str
    current: str = ""
    recomposable: bool = False
    frozen_sha: str = ""


def thresholds(rules) -> dict[str, float]:
    """Les quatre seuils (secondes) du bloc canon, ou `{}` si absent."""
    block = getattr(rules, "packet_stages", None)
    if block is None:
        return {}
    out: dict[str, float] = {}
    for stage, key in STAGE_THRESHOLDS.items():
        value = getattr(block, key, None)
        if value is None:
            return {}
        out[stage] = float(value)
    return out


def _finite(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _text(value) -> str:
    return str(value or "").strip()


def _pilots(cfg, db, watch) -> set[str]:
    """Les pilotes du projet (lecture partagée tolérante) ; vide si illisible."""
    from . import packet_watch
    try:
        return set(packet_watch._pilot_names(cfg, db, watch))
    except Exception:  # noqa: BLE001 - rôle illisible : aucun pilote supposé
        return set()


def _held_ids(db, cfg, ids) -> set[int]:
    """Les lots retenus par un hold actif, lus comme le fait le décompte."""
    from . import canon as canon_mod
    from . import planned_waits
    st = storage.of(db)
    events = st.progress.lot_hold_events(list(ids), planned_waits.HOLD_NOTE_PATTERNS)
    with canon_mod.configured_cache(cfg):
        active = planned_waits.active_holds(db, events, cfg=cfg, strict=True)
    return {int(key) for key in (active or {})}


def _composer(watch) -> str:
    notify = tuple(getattr(watch, "notify", ()) or ())
    return notify[0] if notify else ""


def _pilot_targets(cfg, db, watch, pilots=None) -> list[str]:
    pilots = set(_pilots(cfg, db, watch) if pilots is None else pilots)
    if pilots:
        return sorted(name for name in pilots if name and name != ACTOR)
    notify = tuple(getattr(watch, "notify", ()) or ())
    return list(notify[1:]) or list(notify[:1])


def _executor(item: dict, composer: str) -> str:
    assignee = _text(item.get("assignee"))
    if assignee and not assignee.startswith("human:") and assignee != ACTOR:
        return assignee
    return composer


def _target(watch) -> str:
    return _text(getattr(watch, "target", ""))


def _hourly_carrier(item: dict) -> bool:
    branch = _text(item.get("branch"))
    return (branch.startswith("integration/paquet-h")
            and "paquet-horaire" in _text(item.get("source")))


def _merged(db, carrier: int, frozen: str = "") -> bool:
    """Le porteur porte-t-il une fusion (jalon ou marque auto-merge) ?"""
    for mark in work.milestones(db, int(carrier), 20) or ():
        kind = _text(mark.get("kind"))
        if kind in ("merged", "delivered", "closed"):
            return True
    tail = (frozen or "")[:12].lower()
    for ev in work.events_noted(db, int(carrier), _AUTO_MERGE_PREFIX + "merged", 0.0) or ():
        note = (_text(ev.get("note"))).lower()
        if not tail or tail in note:
            return True
    return False


def _member_frozen(db, member: int, cache: dict) -> str:
    if member not in cache:
        item = work.get(db, int(member)) or {}
        cache[member] = _text(item.get("frozen_sha")).lower()
    return cache[member]


def _blocking_member(db, carrier: dict, members: list[dict],
                     cache: dict) -> int | None:
    """Membre dont le gel courant diffère du gel enregistré à la composition."""
    for member in sorted(members, key=lambda m: float(_finite(m.get("recorded_ts")) or 0.0),
                         reverse=True):
        try:
            ident = int(member["work_item_id"])
        except (KeyError, TypeError, ValueError):
            continue
        recorded = _text(member.get("frozen_sha")).lower()
        current = _member_frozen(db, ident, cache)
        if recorded and current and not packet_head.same_commit(recorded, current):
            return ident
    return None


def _auto_merge_blocking(db, carrier: int, members: set[int],
                         frozen: str, frozen_at: float) -> int | None:
    """Le membre nommé par le dernier état `auto-merge` pertinent du gel courant.

    Seules les marques qui portent la tête gelée ET postérieures au gel courant
    comptent : un `held`/`not-armed` d'un autre gel, même sur le même SHA après
    un regel, ne survit pas à l'épisode. Seul le dernier état pertinent
    (`armed`, `disarmed`, `merged`, `held`, `not-armed`) fait foi : une mention
    ancienne d'un membre encore présent ne l'accuse plus si le blocage a été
    résolu ou réarmé. Sans date de gel ou de marque lisible, aucun bloquant
    n'est prouvé (l'appelant échoue fermé vers le pilote).
    """
    from . import packet_automerge
    tail = _text(frozen).lower()
    cutoff = _finite(frozen_at)
    if not tail or cutoff is None or cutoff <= 0:
        return None
    notes = work.events_noted(db, int(carrier), _AUTO_MERGE_PREFIX, cutoff) or ()
    last = None
    for ev in notes:
        stamp = _finite(ev.get("created_ts"))
        if stamp is None or stamp < cutoff:
            continue
        mark = packet_automerge.MARK_RE.match(_text(ev.get("note")))
        if not mark:
            continue
        if not packet_head.same_commit(mark.group("sha"), tail):
            continue
        state = mark.group("state")
        if state in ("held", "not-armed"):
            last = (state, mark.group("why") or "")
        else:
            last = (state, "")
    if last is None or last[0] not in ("held", "not-armed"):
        return None
    for match in _MEMBER_REF.finditer(last[1]):
        ident = int(match.group(1))
        if ident in members:
            return ident
    return None


def _green_at(db, carrier: int, frozen: str) -> float | None:
    """Instant de fin du vert complet sur `frozen`, ou None (pas vert/illisible)."""
    st = storage.of(db)
    ci = getattr(st, "ci", None)
    if ci is None:
        return None
    runs = ci.for_lot(int(carrier), 100) or ()
    latest: dict[str, dict] = {}
    for run in runs:
        if run.get("superseded_by") not in (None, ""):
            continue
        if not packet_head.same_commit(run.get("head_sha"), frozen):
            continue
        # Une tête de paquet couverte par sa PR n'a que la suite de la PR
        # (`pull_request`) : le portier poussé (`paquet`) y finit vert sans
        # tests. Tous les évènements comptent, comme `held_after_green`.
        workflow = _text(run.get("workflow")) or ""
        key = (int(run.get("run_id") or 0), int(run.get("run_attempt") or 1))
        current = latest.get(workflow)
        if current is None or key >= (int(current.get("run_id") or 0),
                                      int(current.get("run_attempt") or 1)):
            latest[workflow] = run
    if not latest:
        return None
    if any(_text(run.get("status")).lower() != "success" for run in latest.values()):
        return None
    stamps = [_finite(run.get("concluded_ts")) for run in latest.values()]
    stamps = [stamp for stamp in stamps if stamp is not None]
    return max(stamps) if stamps else None


def _finding(stage: str, **kw) -> Finding:
    return Finding(stage=stage, **kw)


def inspect(cfg, db, watch, thresholds_map: dict[str, float], *,
            now: float, pilots=None) -> list[Finding]:
    """Mesure les quatre étapes et rend les dépassements (niveau >= 1).

    Lecture de base uniquement ; toute incertitude (hold illisible, gel
    introuvable, CI absente) écarte l'étape concernée de ce passage.
    """
    from . import packet_link, packet_watch
    app = getattr(watch, "app", "") or getattr(watch, "name", "")
    target = _target(watch)
    composer = _composer(watch)
    if pilots is None:
        pilots = _pilots(cfg, db, watch)
    pilots = set(pilots)
    if not pilots:
        # Repli nommé : les destinataires informés du réglage tiennent le
        # rôle de pilote quand le canon ne le rend pas lisible.
        pilots = set(tuple(getattr(watch, "notify", ()) or ())[1:])
    st = storage.of(db)
    found: list[Finding] = []

    # -- porteurs ouverts, avec leur ligne complète (gel, tête, début) ----
    carriers: dict[int, dict] = {}
    for state in _OPEN_STATES:
        for row in st.work.items(state=state, assignee=None, limit=None) or ():
            if packet_watch._carrier(row, app, target, composing=False):
                carriers[int(row["id"])] = row
    full: dict[int, dict] = {}
    for ident, row in list(carriers.items()):
        try:
            detailed = work.get(db, ident)
        except Exception:  # noqa: BLE001 - lecture impossible : porteur écarté
            detailed = None
        if detailed is None:
            carriers.pop(ident, None)
            continue
        full[ident] = detailed
        carriers[ident] = dict(row, **detailed)
    carrier_ids = sorted(carriers)
    members_by_carrier: dict[int, list[dict]] = {}
    if carrier_ids:
        try:
            for member in packet_link.memberships(db, package_ids=carrier_ids) or ():
                members_by_carrier.setdefault(int(member["package_id"]), []).append(member)
        except Exception:  # noqa: BLE001 - composition illisible : étapes 2-4 écartées
            members_by_carrier = {}
            carrier_ids = []

    # -- étape 1 : lots validés sans porteur ouvert ------------------------
    ready_rows = []
    for row in st.work.items(state=lifecycle.VALIDATED, assignee=None,
                             limit=None) or ():
        if (row.get("app") or "") != app:
            continue
        if lifecycle.is_follow_up(row):
            continue
        if _text(row.get("external_executor")):
            continue
        branch = _text(row.get("branch"))
        if not branch or branch.startswith(_NON_PACKET_BRANCHES):
            continue
        wake = _finite(row.get("wake_ts"))
        if wake is not None and wake > now:
            continue
        ready_rows.append(row)
    if ready_rows:
        ready_ids = [int(row["id"]) for row in ready_rows]
        try:
            held = _held_ids(db, cfg, ready_ids)
        except Exception:  # noqa: BLE001 - retenues illisibles : doute, rien d'agi
            held = set(ready_ids)
        try:
            carried: set[int] = set()
            for member in packet_link.memberships(db, item_ids=ready_ids) or ():
                if int(member.get("package_id") or 0) in set(carrier_ids):
                    carried.add(int(member["work_item_id"]))
        except Exception:  # noqa: BLE001 - appartenance illisible : doute
            carried = set(ready_ids)
        try:
            since = packet_watch.ready_since(db, ready_ids)
        except Exception:  # noqa: BLE001 - date illisible : repli updated_ts
            since = {}
        threshold = thresholds_map["ready_without_packet"]
        for row in ready_rows:
            ident = int(row["id"])
            if ident in held or ident in carried:
                continue
            anchor_ts = _finite(since.get(ident))
            if anchor_ts is None:
                anchor_ts = _finite(row.get("updated_ts"))
            if anchor_ts is None:
                anchor_ts = _finite(row.get("created_ts"))
            if anchor_ts is None or anchor_ts > now:
                continue
            age = now - anchor_ts
            level = slo.level(age, threshold)
            if level <= 0:
                continue
            found.append(_finding(
                "ready_without_packet", subject=ident, carrier=None, blocking=None,
                anchor="r%.3f" % anchor_ts, since_ts=anchor_ts, age_s=age,
                threshold_s=threshold, level=level, executor=composer,
                current=_text(row.get("assignee"))))

    # -- étapes 2 à 4 : porteurs ouverts -----------------------------------
    cache: dict[int, str] = {}
    for ident in carrier_ids:
        row = carriers.get(ident) or {}
        members = members_by_carrier.get(ident) or []
        if not members:
            continue
        member_ids = {int(m["work_item_id"]) for m in members}
        assignee = _text(row.get("assignee"))
        executor = _executor(row, composer)

        # étape 2 : composé sans exécutant
        recorded = [_finite(m.get("recorded_ts")) for m in members]
        recorded = [stamp for stamp in recorded if stamp is not None]
        started = _finite(row.get("started_ts"))
        delegated = _text(row.get("delegated_by"))
        has_executor = (bool(assignee) and not assignee.startswith("human:")
                        and assignee not in pilots)
        if recorded and started is None and not delegated and not has_executor:
            anchor_ts = max(recorded)
            if anchor_ts <= now:
                threshold = thresholds_map["composed_without_executor"]
                age = now - anchor_ts
                level = slo.level(age, threshold)
                if level > 0:
                    newest = max(members, key=lambda m: _finite(m.get("recorded_ts")) or 0.0)
                    anchor = "c%s:%.3f" % (_text(newest.get("head_sha"))[:12], anchor_ts)
                    found.append(_finding(
                        "composed_without_executor", subject=ident, carrier=ident,
                        blocking=None, anchor=anchor, since_ts=anchor_ts, age_s=age,
                        threshold_s=threshold, level=level, executor=executor,
                        current=assignee))

        frozen = _text(row.get("frozen_sha")).lower()
        branch_head = _text(row.get("branch_head")).lower()
        if not frozen:
            continue
        try:
            merged = _merged(db, ident, frozen)
        except Exception:  # noqa: BLE001 - fusion illisible : étape écartée
            continue
        if merged:
            continue

        frozen_at = _finite(row.get("frozen_at")) or 0.0

        # étape 3 : gel ≠ tête
        if branch_head and not packet_head.same_commit(frozen, branch_head):
            head_at = _finite(row.get("branch_head_ts")) or 0.0
            anchor_ts = max(frozen_at, head_at)
            if anchor_ts > 0 and anchor_ts <= now:
                threshold = thresholds_map["freeze_not_head"]
                age = now - anchor_ts
                level = slo.level(age, threshold)
                if level > 0:
                    try:
                        blocking = _blocking_member(db, row, members, cache)
                    except Exception:  # noqa: BLE001 - membre illisible : doute
                        blocking = None
                    found.append(_finding(
                        "freeze_not_head", subject=ident, carrier=ident,
                        blocking=blocking,
                        anchor="f%s:h%s:t%.0f" % (frozen[:12], branch_head[:12], anchor_ts),
                        since_ts=anchor_ts, age_s=age, threshold_s=threshold,
                        level=level, executor=executor, current=assignee,
                        recomposable=bool(blocking and _hourly_carrier(row)),
                        frozen_sha=frozen))
            continue

        # étape 4 : vert sans fusion (gel sur la tête de branche)
        if not branch_head or not packet_head.same_commit(frozen, branch_head):
            continue
        try:
            green_at = _green_at(db, ident, frozen)
        except Exception:  # noqa: BLE001 - CI illisible : étape écartée
            green_at = None
        if green_at is None or green_at > now:
            continue
        threshold = thresholds_map["green_without_merge"]
        age = now - green_at
        level = slo.level(age, threshold)
        if level <= 0:
            continue
        try:
            blocking = _auto_merge_blocking(db, ident, member_ids, frozen,
                                            frozen_at)
            if blocking is None:
                blocking = _blocking_member(db, row, members, cache)
        except Exception:  # noqa: BLE001 - bloquant illisible : doute
            blocking = None
        found.append(_finding(
            "green_without_merge", subject=ident, carrier=ident, blocking=blocking,
            anchor="s%s:g%.0f" % (frozen[:12], green_at), since_ts=green_at,
            age_s=age, threshold_s=threshold, level=level, executor=executor,
            current=assignee, recomposable=bool(blocking and _hourly_carrier(row)),
            frozen_sha=frozen))

    return found


# --------------------------------------------------------------------------
# escalade
# --------------------------------------------------------------------------

def _note_text(finding: Finding, action: str, detail: str) -> str:
    return ("%s%s level=%d anchor=%s — %s; t=%.0fs threshold=%.0fs %s"
            % (NOTE_PREFIX, finding.stage, finding.level, finding.anchor,
               action, finding.age_s, finding.threshold_s, detail))


def _handled(db, subject: int, finding: Finding, cache: dict) -> bool:
    if subject not in cache:
        try:
            cache[subject] = work.events_noted(db, int(subject), NOTE_PREFIX, 0.0) or ()
        except Exception:  # noqa: BLE001 - journal illisible : doute, ne pas agir
            cache[subject] = None
    notes = cache[subject]
    if notes is None:
        return True
    for event in notes:
        match = _AGE_NOTE.match(_text(event.get("note")))
        if not match:
            continue
        if (match.group("stage") == finding.stage
                and match.group("anchor") == finding.anchor
                and int(match.group("level")) >= finding.level):
            return True
    return False


def _default_send(db, recipient, body, payload, subject):
    return mail.send(db, work.SYSTEM_SENDER, recipient, body, kind="event",
                     work_item_id=str(int(subject)), payload=payload)


def _idle_names(cfg, db, watch, current: str, pilots: set[str], now: float) -> list[str]:
    """Agents au repos réveillables, hors pilotes, humains et agent courant."""
    from . import sous_utilisation
    try:
        listing = storage.of(db).operations.listing()
    except Exception:  # noqa: BLE001 - registre illisible : aucun candidat
        return []
    rows = sous_utilisation.idle_agents(listing or (), float(now), 0.0,
                                        waiting_free=True, actionable_idle=True)
    out = []
    for row in rows:
        name = _text(row.get("name"))
        if not name or name == current or name == ACTOR:
            continue
        if name.startswith("human:") or name in pilots:
            continue
        if row.get("ephemeral") or row.get("releve") in ("election", "preference"):
            continue
        projects = row.get("projects")
        if projects:
            names = ({str(item) for item in projects}
                     if isinstance(projects, (list, tuple, set))
                     else {part.strip() for part in str(projects).split(",") if part.strip()})
            app = getattr(watch, "name", "")
            if names and app and app not in names:
                continue
        out.append(name)
    return sorted(dict.fromkeys(out))


def _recompose(cfg, watch, carrier: int, blocking: int, expect_head: str,
               reason: str) -> str:
    """Lance la recomposition du pilote (détachée par le script), ou refuse."""
    repo = _text(getattr(watch, "repo", "")) or _text(os.environ.get("AMEESH_PAQUET_REPO"))
    if not repo:
        raise RuntimeError("no dedicated packet repository configured "
                           "(packet_watch.projects.%s.repo)" % getattr(watch, "name", ""))
    script = (pathlib.Path(__file__).resolve().parents[2]
              / "scripts" / "paquet-horaire.py")
    if not script.is_file():
        script = pathlib.Path("scripts") / "paquet-horaire.py"
    command = [sys.executable, str(script), "recompose", "--repo", repo,
               "--carrier", str(int(carrier)), "--exclude", str(int(blocking)),
               "--exclude-reason", reason, "--expect-head", expect_head]
    done = subprocess.run(command, capture_output=True, text=True, timeout=120)
    out = (done.stdout or done.stderr or "").strip()
    if done.returncode != 0:
        raise RuntimeError("recompose rc=%d: %s" % (done.returncode, out[-400:]))
    return out


def _body(finding: Finding, watch, action: str, note: str) -> str:
    label = STAGE_LABELS.get(finding.stage, finding.stage)
    subject = ("porteur #%d" % finding.carrier if finding.carrier is not None
               else "lot #%d" % finding.subject)
    lines = [
        "Veille d'âge des étapes de paquet (#11805) — projet %s : %s à l'étape "
        "%s (%s) depuis %.0f min (seuil %.0f min, niveau %d)."
        % (getattr(watch, "name", ""), subject, finding.stage, label,
           finding.age_s / 60.0, finding.threshold_s / 60.0, finding.level),
        "Geste niveau %d : %s. %s" % (finding.level, action, note),
        "Journal du porteur : note `%s`." % NOTE_PREFIX.strip(),
    ]
    if finding.blocking:
        lines.append("Lot bloquant identifié : #%d." % finding.blocking)
    return "\n".join(lines)


def _payload(finding: Finding, watch, action: str) -> dict:
    return {"packet_stage_age": {
        "project": getattr(watch, "name", ""), "stage": finding.stage,
        "lot": finding.subject, "carrier": finding.carrier,
        "level": int(finding.level), "age_s": round(float(finding.age_s), 1),
        "threshold_s": float(finding.threshold_s), "action": action,
        "blocking": finding.blocking}, "urgent": True}


def escalate(cfg, db, watch, finding: Finding, *, now: float, dry_run: bool = False,
             send=None, assign=None, recompose=None, idle=None, pilots=None,
             notes=None) -> dict:
    """Exécute le geste du niveau atteint pour un dépassement (idempotent)."""
    send = send or (lambda recipient, body, data, subject:
                    _default_send(db, recipient, body, data, subject))
    assign = assign or (lambda carrier, new, current, detail: work.assign(
        db, int(carrier), new, if_holder=current or "", actor=ACTOR,
        cfg=cfg))
    recompose = recompose or (lambda carrier, blocking, expect_head, reason:
                              _recompose(cfg, watch, carrier, blocking, expect_head, reason))
    pilots = set(_pilots(cfg, db, watch) if pilots is None else pilots)
    notes = {} if notes is None else notes
    journal_target = finding.carrier if finding.carrier is not None else finding.subject

    base = {"project": getattr(watch, "name", ""), "result": "packet-stage-%s" % finding.stage,
            "stage": finding.stage, "level": int(finding.level),
            "lot": finding.subject, "carrier": finding.carrier,
            "age_s": round(float(finding.age_s), 1)}

    if not dry_run and _handled(db, journal_target, finding, notes):
        return dict(base, action="already-handled")

    if finding.level <= 1:
        recipient = finding.executor or _composer(watch)
        if not recipient:
            return dict(base, action="deferred", reason="no executor designated")
        if dry_run:
            return dict(base, action="would-remind", notify=[recipient])
        body = _body(finding, watch, "relance de l'exécutant",
                     "Reprendre l'étape maintenant ou dire ce qui la retient.")
        data = _payload(finding, watch, "remind")
        try:
            send(recipient, body, data, journal_target)
        except Exception as exc:  # noqa: BLE001 - envoi raté : retenté au passage suivant
            return dict(base, result="not-delivered", action="remind",
                        notify=[], error="%s: %s" % (type(exc).__name__, exc))
        detail = "reminder sent to %s" % recipient
        try:
            work.note(db, int(journal_target), _note_text(finding, "remind", detail),
                      actor=ACTOR)
        except Exception as exc:  # noqa: BLE001 - geste fait, note manquante
            return dict(base, action="reminded", notify=[recipient],
                        warning="journal note failed: %s" % exc)
        return dict(base, action="reminded", notify=[recipient])

    if finding.level == 2:
        # étape 1 : pas de porteur à réattribuer ; le pilote désigne un autre
        # composeur.
        if finding.carrier is None:
            recipients = _pilot_targets(cfg, db, watch, pilots)
            if not recipients:
                return dict(base, action="deferred", reason="no pilot recipient")
            if dry_run:
                return dict(base, action="would-escalate", notify=recipients)
            body = _body(finding, watch, "désignation d'un autre composeur",
                         "Le lot validé attend toujours un paquet ; désigner un "
                         "autre composeur ou composer le paquet.")
            data = _payload(finding, watch, "designate-composer")
            sent = []
            for recipient in recipients:
                try:
                    send(recipient, body, data, journal_target)
                    sent.append(recipient)
                except Exception:  # noqa: BLE001 - un destinataire n'empêche pas l'autre
                    continue
            if not sent:
                return dict(base, result="not-delivered", action="escalate",
                            notify=[], failed=recipients)
            detail = "pilot escalation for another composer: %s" % ", ".join(sent)
            try:
                work.note(db, int(journal_target),
                          _note_text(finding, "designate-composer", detail), actor=ACTOR)
            except Exception as exc:  # noqa: BLE001 - geste fait, note manquante
                return dict(base, action="escalated", notify=sent,
                            warning="journal note failed: %s" % exc)
            return dict(base, action="escalated", notify=sent)
        # étapes 2-4 : réattribution gardée du porteur à un agent au repos
        current = finding.current
        if idle is not None:
            try:
                candidates = list(idle())
            except Exception:  # noqa: BLE001 - sélection illisible : reporter
                candidates = []
        else:
            candidates = _idle_names(cfg, db, watch, current, pilots, now)
        chosen = ""
        for row in candidates:
            name = _text(row.get("name") if isinstance(row, dict) else row)
            if name and name != current and name not in pilots \
                    and not name.startswith("human:") and name != ACTOR:
                chosen = name
                break
        if not chosen:
            return dict(base, action="deferred", reason="no idle executor")
        if dry_run:
            return dict(base, action="would-reassign", notify=[chosen],
                        previous=current)
        try:
            assign(finding.carrier, chosen, current, finding)
        except Exception as exc:  # noqa: BLE001 - garde ou course : retenté
            return dict(base, result="error", action="reassign",
                        error="%s: %s" % (type(exc).__name__, exc))
        body = _body(finding, watch, "réattribution du porteur",
                     "Le porteur vous est réattribué ; reprendre l'étape.")
        data = _payload(finding, watch, "reassign")
        notified, warning = [], ""
        try:
            send(chosen, body, data, finding.carrier)
            notified.append(chosen)
        except Exception as exc:  # noqa: BLE001 - attribution faite, courrier raté
            warning = "notice not delivered to %s: %s" % (chosen, exc)
        detail = "carrier reassigned from %s to %s" % (current or "nobody", chosen)
        try:
            work.note(db, int(finding.carrier),
                      _note_text(finding, "reassign", detail), actor=ACTOR)
        except Exception as exc:  # noqa: BLE001 - geste fait, note manquante
            warning = (warning + "; " if warning else "") + \
                "journal note failed: %s" % exc
        out = dict(base, action="reassigned", notify=notified, previous=current)
        if warning:
            out["warning"] = warning
        return out

    # niveau 3 : écarter le lot bloquant, sinon échec fermé vers le pilote
    if finding.blocking and finding.carrier is not None and finding.recomposable \
            and finding.frozen_sha:
        reason = ("packet-age: %s level=3 anchor=%s age=%.0fs threshold=%.0fs"
                  % (finding.stage, finding.anchor, finding.age_s, finding.threshold_s))
        if dry_run:
            return dict(base, action="would-exclude", exclude=[finding.blocking])
        try:
            detail = recompose(finding.carrier, finding.blocking,
                               finding.frozen_sha, reason)
        except Exception as exc:  # noqa: BLE001 - refus/busy : retenté au passage suivant
            return dict(base, result="error", action="exclude",
                        error="%s: %s" % (type(exc).__name__, exc))
        note_detail = ("excluded #%d from carrier #%d (%s)"
                       % (finding.blocking, finding.carrier,
                          " ".join((detail or "").split())[:160]))
        try:
            work.note(db, int(finding.carrier),
                      _note_text(finding, "exclude", note_detail), actor=ACTOR)
        except Exception as exc:  # noqa: BLE001 - geste fait, note manquante
            return dict(base, action="excluded", exclude=[finding.blocking],
                        warning="journal note failed: %s" % exc)
        return dict(base, action="excluded", exclude=[finding.blocking])

    # échec fermé : aucun bloquant identifiable ou porteur non recomposable ;
    # le pilote reçoit l'échéance et décide du retrait.
    recipients = _pilot_targets(cfg, db, watch, pilots)
    why = ("no blocking member identified" if not finding.blocking
           else "carrier is not an hourly recomposable packet")
    if not recipients:
        return dict(base, action="deferred", reason=why + "; no pilot recipient")
    if dry_run:
        return dict(base, action="would-escalate", notify=recipients, reason=why)
    body = _body(finding, watch, "écartement au-delà du seuil",
                 "Échec fermé (%s) : décider du lot à écarter et recomposer." % why)
    data = _payload(finding, watch, "exclude-escalation")
    sent = []
    for recipient in recipients:
        try:
            send(recipient, body, data, journal_target)
            sent.append(recipient)
        except Exception:  # noqa: BLE001 - un destinataire suffit pas à taire
            continue
    if not sent:
        return dict(base, result="not-delivered", action="escalate",
                    notify=[], failed=recipients)
    note_detail = "pilot escalation (%s): %s" % (why, ", ".join(sent))
    try:
        work.note(db, int(journal_target),
                  _note_text(finding, "escalate", note_detail), actor=ACTOR)
    except Exception as exc:  # noqa: BLE001 - geste fait, note manquante
        return dict(base, action="escalated", notify=sent,
                    warning="journal note failed: %s" % exc)
    return dict(base, action="escalated", notify=sent, reason=why)


def watch(cfg, db, watch_obj, rules, *, now: float | None = None,
          dry_run: bool = False, findings=None, send=None, assign=None,
          recompose=None, idle=None, pilots=None, max_actions: int = 50) -> list[dict]:
    """Un passage de la veille d'âge pour un projet ; vide sans bloc canon."""
    thresholds_map = thresholds(rules)
    if not thresholds_map:
        return []
    now = time.time() if now is None else float(now)
    if findings is None:
        findings = inspect(cfg, db, watch_obj, thresholds_map, now=now, pilots=pilots)
    if not findings:
        return []
    if pilots is None:
        pilots = _pilots(cfg, db, watch_obj)
    notes: dict = {}
    out: list[dict] = []
    for finding in sorted(findings, key=lambda f: (int(f.level), -float(f.age_s))):
        if max_actions is not None and len(out) >= int(max_actions):
            break
        try:
            out.append(escalate(cfg, db, watch_obj, finding, now=now,
                                dry_run=dry_run, send=send, assign=assign,
                                recompose=recompose, idle=idle, pilots=pilots,
                                notes=notes))
        except Exception as exc:  # noqa: BLE001 - un lot ne fait pas tomber les autres
            out.append({"project": getattr(watch_obj, "name", ""),
                        "result": "error",
                        "stage": finding.stage, "lot": finding.subject,
                        "error": "%s: %s" % (type(exc).__name__, exc)})
    return out
