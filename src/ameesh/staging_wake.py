# SPDX-License-Identifier: AGPL-3.0-only
"""#10501: rattraper au reveil une VM burst reportee (idle-drained).

Une VM d'agents de classe `burst` endormie par la vidange burst pendant une
release est reportee dans l'attestation (`reportes`, raison
`burst idle-drained...`). A son retour, l'adaptateur VM rouvrirait les prises
sur le runtime encore en retard : ce module porte la demande durable de
staging de cet hote seul, au commit actif atteste, avant la reouverture.

La demande (`staging.wake:<hote>`, schema `ameesh-staging-wake/1`) est un
journal append-only d'etats `pending`, `running`, `done`, `failed`. Elle est
creee par l'adaptateur VM au retour de l'hote, consommee par l'executeur de
staging elu quand aucune release ni sequence n'est en cours, et la preuve du
journal de `staging.sh --reveil` complete l'attestation partagee (l'hote
quitte `reportes`). Un echec est terminal pour cette preuve (hote/commit/
evenement d'attestation) : l'hote reste `draining`, alerte, jamais remis au
service sur un runtime en retard. Une nouvelle preuve partielle du meme commit
(nouvel evenement) rearre une demande, meme si la precedente etait `done` ou
`failed` (#10564 B ameesh-cx2).
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone

from . import host_release, release_cutoff, staging_watch, storage

EVENT = "staging.wake"
SCHEMA = "ameesh-staging-wake/1"
STATES = ("pending", "running", "done", "failed")
WAKE_DAYS = 30
WAKE_LIMIT = 200
#: un wake `running` sans echeance lisible est perime apres ce delai (meme
#: repli que la sequence staging sans battement)
STALE_FALLBACK_S = staging_watch.STAGING_FALLBACK_S
#: etapes qui prouvent l'activation d'un hote (meme liste que actif.py)
REQUIRED_STEPS = ("installer", "redemarrer", "controler", "sante")
SANTE_ACCEPTED = ("ok", "sans-objet", "non-concluant")
_DSN_TEXT = re.compile(r"\bpostgres(?:ql)?://\S+", re.I)
_HEX_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_SHA = re.compile(r"[0-9a-f]{40}")


class WakeProofError(RuntimeError):
    """La trace de `staging.sh --reveil` ne prouve pas l'activation."""


def _object(host: str) -> str:
    return "staging-wake:" + str(host)


def _public_reason(value, limit: int = 300) -> str:
    """Raison bornee et expurgee, comme `staging_executor.public_reason`."""
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    text = _DSN_TEXT.sub("<dsn>", text)
    try:
        from .activity import redact
        text = redact(text)
    except Exception:  # noqa: BLE001 - la borne reste, le texte est deja nettoye
        pass
    return text[:limit]


def _finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def commit_id(value) -> str:
    text = str(value or "").strip().lower()
    return text if _HEX_COMMIT.fullmatch(text) else ""


def _event_id(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def target_event_id(target) -> int | None:
    """Evenement d'attestation qui identifie la preuve cible d'un wake."""
    if not isinstance(target, dict):
        return None
    return _event_id(target.get("event_id"))


def _same_commit(target: str, seen: str) -> bool:
    target, seen = str(target or "").lower(), str(seen or "").lower()
    if not _HEX_COMMIT.fullmatch(target) or not _HEX_COMMIT.fullmatch(seen):
        return False
    return target.startswith(seen) or seen.startswith(target)


def _payload(host: str, data: dict, *, now: float | None = None) -> dict:
    """Vue publique et bornee d'un etat wake (jamais de secret)."""
    if not isinstance(host, str) or not _TOKEN.fullmatch(host):
        raise ValueError("invalid staging wake host")
    if not isinstance(data, dict):
        raise ValueError("invalid staging wake data")
    state = str(data.get("state") or "")
    if state not in STATES:
        raise ValueError("invalid staging wake state")
    sha = str(data.get("sha") or "").lower()
    if not _SHA.fullmatch(sha):
        raise ValueError("invalid staging wake commit")
    request = str(data.get("request") or "")
    if not _TOKEN.fullmatch(request):
        raise ValueError("invalid staging wake request")
    at = float(time.time() if now is None else now)
    created = _finite(data.get("created_ts"))
    if created is None:
        created = at
    out = {
        "schema": SCHEMA,
        "host": host,
        "state": state,
        "sha": sha,
        "runtime_commit": commit_id(data.get("runtime_commit")) or None,
        "request": request,
        "created_ts": created,
        "updated_ts": at,
    }
    if out["runtime_commit"] is None:
        out.pop("runtime_commit")
    for key in ("reason", "raison"):
        text = _public_reason(data.get(key))
        if text:
            out[key] = text
    for key in ("started", "deadline", "finished_ts"):
        number = _finite(data.get(key))
        if number is not None:
            out[key] = number
    code = data.get("exit")
    if isinstance(code, int) and not isinstance(code, bool):
        out["exit"] = code
    event = data.get("attestation_event")
    if isinstance(event, int) and not isinstance(event, bool):
        out["attestation_event"] = event
    proof = _event_id(data.get("proof_event"))
    if proof is not None:
        out["proof_event"] = proof
    for key in ("run", "outcome", "execution"):
        text = str(data.get(key) or "").strip()
        if text:
            out[key] = _public_reason(text, 128) if key != "run" else (
                text[:128] if _TOKEN.fullmatch(text[:128]) else "")
            if not out.get(key):
                out.pop(key, None)
    return out


def latest(db, host: str) -> dict | None:
    """Dernier etat wake de `host`, ou None (journal illisible = None)."""
    try:
        rows = storage.of(db).events.recent_type(
            EVENT, WAKE_DAYS, 1, object=_object(host))
    except Exception:  # noqa: BLE001 - pas d'attestation partagee lisible
        return None
    if not rows:
        return None
    row = rows[0]
    data = row.get("data") if isinstance(row, dict) else None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None
    return data


def record(db, host: str, data: dict, *, now: float | None = None) -> int:
    """Append one wake state (`pending/running/done/failed`)."""
    payload = _payload(host, data, now=now)
    return int(storage.of(db).events.record(
        EVENT, _object(host), None, payload))


def update(db, host: str, wake: dict, *, state: str, now: float | None = None,
           **fields) -> dict:
    """Derive a new wake state from `wake`, append it, and return it."""
    merged = dict(wake)
    merged.update(fields)
    merged["state"] = state
    payload = _payload(host, merged, now=now)
    record(db, host, payload, now=now)
    return payload


def pending_requests(db) -> list[dict]:
    """Oldest pending wake per host, one state per object."""
    try:
        rows = storage.of(db).events.latest_type(
            EVENT, WAKE_DAYS, WAKE_LIMIT)
    except Exception:  # noqa: BLE001 - un journal illisible ne lance rien
        return []
    out = []
    for row in rows or ():
        data = row.get("data") if isinstance(row, dict) else None
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            continue
        if data.get("state") != "pending":
            continue
        host = str(data.get("host") or "")
        sha = str(data.get("sha") or "").lower()
        if not _TOKEN.fullmatch(host) or not _SHA.fullmatch(sha):
            continue
        out.append(data)
    out.sort(key=lambda item: (float(item.get("created_ts") or 0),
                               str(item.get("request") or "")))
    return out


def _stale(wake: dict, now: float) -> bool:
    deadline = _finite(wake.get("deadline"))
    if deadline is not None:
        return now >= deadline
    updated = _finite(wake.get("updated_ts"))
    if updated is None:
        created = _finite(wake.get("created_ts"))
        updated = created if created is not None else 0.0
    return now - updated >= STALE_FALLBACK_S


def current_target(db, host: str, topology=None) -> dict | None:
    """Commit actif atteste dont `host` est reporte burst, ou None.

    Seule la preuve partagee (`ameesh_events`) est lue : un fichier local ne
    represente pas l'attestation de reference. None si l'hote est actif dans
    la derniere attestation valide, si la topologie est vide/illisible, ou si
    l'absence n'est pas le report d'une VM burst par arret solde.

    #10564 : une attestation *partielle* valide est aussi lue. Si elle reporte
    `host` burst (reveil constate pendant la sequence, non verifie), elle est
    la cible du rattrapage ; une partielle qui ne nomme pas `host` ne le
    prouve ni actif ni reporte et la lecture continue vers une preuve plus
    ancienne.
    """
    if topology is None:
        cfg = getattr(db, "cfg", None)
        topology = (release_cutoff.staging_topology_of(cfg)
                    if cfg is not None else release_cutoff.canon_mod.StagingTopology())
    if not getattr(topology, "hosts", ()) or host not in topology.hosts:
        return None
    for item in release_cutoff.stored_attestations(db, with_ids=True):
        event_id, data = item if isinstance(item, tuple) else (None, item)
        if not isinstance(data, dict):
            continue
        sha = str(data.get("sha") or "").lower()
        if not _SHA.fullmatch(sha):
            continue
        partielle = bool(data.get("partiel"))
        if partielle:
            if not release_cutoff.partial_attestation_valid(data, sha, topology):
                continue
        elif not release_cutoff._attestation_valid(data, sha, topology):
            continue
        hosts = data.get("hotes") or {}
        if isinstance(hosts, dict) and host in hosts:
            return None
        reportes = data.get("reportes") or {}
        if not isinstance(reportes, dict) or host not in reportes:
            if partielle:
                continue
            return None
        detail = reportes.get(host)
        raison = (str(detail.get("raison") or "").strip()
                  if isinstance(detail, dict) else "")
        if (host in getattr(topology, "burst", frozenset())
                and raison.startswith(host_release.STAGING_OFF_MARKER)):
            return {"sha": sha, "raison": raison, "attestation": data,
                    "date": data.get("date"), "event_id": event_id}
        return None
    return None


def release_busy(cfg, db) -> str | None:
    """Pourquoi une release/sequence staging interdit le reveil maintenant."""
    try:
        if release_cutoff.release_in_progress(cfg):
            return "release in progress"
    except Exception as exc:  # noqa: BLE001 - un etat illisible retient
        return "release state unreadable: " + type(exc).__name__
    state = staging_watch.active_run(db)
    if state.get("state") == "active":
        return "staging sequence active: %s" % (
            state.get("run") or str(state.get("sha") or "?")[:12])
    if state.get("state") == "unknown":
        return "staging state unreadable: %s" % (
            state.get("reason") or "no measurement")
    request = staging_watch.active_request(db)
    if request.get("state") == "active":
        return "staging request active: %s" % (
            request.get("run") or str(request.get("sha") or "?")[:12])
    if request.get("state") == "unknown":
        return "staging requests unreadable: %s" % (
            request.get("reason") or "no measurement")
    return None


def ensure_request(db, cfg, host: str, target: dict, *,
                   runtime_commit=None, now: float | None = None,
                   allow_busy: bool = False) -> dict:
    """Idempotent pending wake for `host` at the attested target commit.

    Returns `{state, wake?, reason?}` where state is one of `done`, `failed`,
    `pending`, `busy`, `requested`. A failed request for the same host/commit
    is terminal (no new request is created); a stale `running` request is
    traced failed. No request is created while a release/sequence is busy,
    unless `allow_busy` is set: the post-attestation catch-up (#10564) records
    the request from the sequence's own fresh proof while that sequence is
    still closing; the elected executor consumes it only once nothing runs.
    """
    at = float(time.time() if now is None else now)
    sha = str(target.get("sha") or "").lower()
    if not _SHA.fullmatch(sha):
        raise ValueError("invalid staging wake target")
    proof = target_event_id(target)
    wake = latest(db, host)
    if wake and str(wake.get("sha") or "").lower() == sha:
        state = wake.get("state")
        if state == "running" and _stale(wake, at):
            wake = update(db, host, wake, state="failed", now=at,
                          reason="staging wake running stale (crash)")
            state = "failed"
        if state in ("pending", "running"):
            # #10765 : une demande en attente d'une preuve remplacee (une
            # nouvelle attestation du meme commit a un autre evenement) ne
            # doit pas etre consommee : elle ferait un reveil inutile. On la
            # solde et on rearre pour la preuve courante. Une preuve absente
            # (ancienne demande) reste couverte, comme avant.
            older_proof = wake.get("proof_event")
            if (state == "pending" and proof is not None
                    and older_proof is not None and older_proof != proof):
                wake = update(db, host, wake, state="failed", now=at,
                              outcome="superseded", finished_ts=at,
                              reason="preuve d'attestation remplacee")
                state = "failed"
            else:
                return {"state": "pending", "wake": wake}
        if state in ("done", "failed"):
            # #10564 B (ameesh-cx2) : la preuve identifie la generation. Un
            # wake done/failed d'une preuve precedente du meme commit ne
            # couvre pas une nouvelle partielle qui reporte encore l'hote.
            same_proof = proof is None or wake.get("proof_event") == proof
            if same_proof:
                return {"state": state, "wake": wake}
    if not allow_busy:
        busy = release_busy(cfg, db)
        if busy:
            return {"state": "busy", "reason": busy}
    data = {
        "schema": SCHEMA,
        "host": host,
        "state": "pending",
        "sha": sha,
        "runtime_commit": commit_id(runtime_commit),
        "request": uuid.uuid4().hex,
        "created_ts": at,
        "updated_ts": at,
        "raison": _public_reason(target.get("raison")),
    }
    if proof is not None:
        data["proof_event"] = proof
    payload = _payload(host, data, now=at)
    record(db, host, payload, now=at)
    return {"state": "requested", "wake": payload}


def _iso(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _parse_iso(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _report(row: dict) -> dict | None:
    rapport = row.get("rapport")
    if isinstance(rapport, dict):
        return rapport
    detail = row.get("detail")
    if isinstance(detail, str) and detail.strip().startswith("{"):
        try:
            data = json.loads(detail)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    return None


def _sante_mention(host: str, sha: str, row: dict) -> tuple[str | None, str | None]:
    """(non_concluant, sans_objet) pour la trace `sante` de l'hote."""
    verdict = str(row.get("verdict") or "")
    rapport = _report(row)
    if rapport is not None:
        seen_host = rapport.get("hote")
        if seen_host is not None and seen_host != host:
            raise WakeProofError("%s : rapport de sonde d'un autre hote (%r)"
                                 % (host, seen_host))
        seen_sha = str(rapport.get("sha") or "")
        if seen_sha and not _same_commit(sha, seen_sha):
            raise WakeProofError("%s : rapport de sonde d'un autre commit" % host)
    if verdict == "ok":
        # Une trace `ok` dont le rapport dit sans-sonde/non-concluant n'a rien
        # prouve non plus (meme regle que actif.py).
        if rapport is not None and rapport.get("verdict") in (
                "sans-sonde", "non-concluant"):
            raison = str(rapport.get("pourquoi") or rapport.get("erreur")
                         or rapport.get("verdict") or "")
            return ("sonde non concluante : %s"
                    % ((raison.strip() or "raison non dite")[:300]), None)
        return (None, None)
    if verdict == "non-concluant":
        raison = ""
        if rapport is not None:
            sonde = rapport.get("sonde") if isinstance(rapport.get("sonde"), dict) else {}
            raison = str(rapport.get("erreur") or sonde.get("tour")
                         or rapport.get("pourquoi") or "")
        if not raison:
            raison = str(row.get("detail") or "")
        return ("sonde non concluante : %s"
                % ((raison.strip() or "raison non dite")[:300]), None)
    if verdict == "sans-objet":
        if rapport is None:
            raise WakeProofError("%s : sonde sans objet sans rapport structure"
                                 % host)
        if rapport.get("verdict") != "sans-objet":
            raise WakeProofError("%s : trace sans objet, rapport %s"
                                 % (host, rapport.get("verdict")))
        motif = rapport.get("sans_objet")
        if not isinstance(motif, dict):
            raise WakeProofError("%s : sonde sans objet sans motif" % host)
        raison = str(motif.get("raison") or "").strip()
        if not raison:
            raise WakeProofError("%s : sonde sans objet sans raison" % host)
        return (None, "sonde sans objet : %s" % raison[:300])
    raise WakeProofError("%s : verdict de sante inattendu (%s)"
                         % (host, verdict or "vide"))


def read_proof(path: str, host: str, sha: str, *,
               since: str = "") -> dict:
    """Extrait la preuve d'activation du journal JSONL de `--reveil`."""
    sha = str(sha or "").lower()
    if not _SHA.fullmatch(sha):
        raise WakeProofError("commit cible invalide")
    try:
        with open(path, encoding="utf-8") as stream:
            lines = stream.read().splitlines()
    except OSError as exc:
        raise WakeProofError("journal de reveil illisible : %s" % exc)
    rows = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise WakeProofError("journal de reveil illisible : %s" % exc)
        if not isinstance(row, dict):
            raise WakeProofError("journal de reveil illisible : ligne non objet")
        if since and str(row.get("ts") or "") < since:
            continue
        rows.append(row)
    mine = [row for row in rows if row.get("hote") == host]
    if not mine:
        raise WakeProofError("%s : aucune trace de reveil" % host)
    steps, step_rows = {}, {}
    non_concluant = sans_objet = None
    actif = None
    actif_index = None
    for index, row in enumerate(mine):
        seen_sha = str(row.get("sha") or "")
        if seen_sha and not _same_commit(sha, seen_sha):
            raise WakeProofError("%s : trace d'un autre commit (%s)"
                                 % (host, seen_sha[:12]))
        etape = str(row.get("etape") or "")
        verdict = str(row.get("verdict") or "")
        if etape in REQUIRED_STEPS:
            steps[etape] = verdict
            step_rows[etape] = row
        elif etape == "actif":
            if verdict != "ok":
                raise WakeProofError("%s : trace finale actif %s" % (host, verdict))
            token = str(row.get("detail") or "").strip().split()
            seen = token[0].lower() if token else ""
            if not _same_commit(sha, seen):
                raise WakeProofError("%s : commit actif final inattendu (%s)"
                                     % (host, seen or "vide"))
            actif = seen
            actif_index = index
        elif etape in ("retour", "controle-retour"):
            raise WakeProofError("%s : retour trace dans un reveil reussi" % host)
    if actif is None or actif_index is None:
        raise WakeProofError("%s : trace finale actif ok absente" % host)
    for index, row in enumerate(mine):
        if index > actif_index and str(row.get("etape") or "") in REQUIRED_STEPS:
            raise WakeProofError("%s : etape posterieure a la trace actif" % host)
    for step in REQUIRED_STEPS:
        verdict = steps.get(step)
        if verdict is None:
            raise WakeProofError("%s : etape %s absente" % (host, step))
        if step == "sante":
            if verdict not in SANTE_ACCEPTED:
                raise WakeProofError("%s : sante en echec (%s)" % (host, verdict))
            non_concluant, sans_objet = _sante_mention(
                host, sha, step_rows[step])
        elif verdict != "ok":
            raise WakeProofError("%s : etape %s en echec (%s)"
                                 % (host, step, verdict))
    proof = {"actif": actif, "etapes": {step: steps[step] for step in REQUIRED_STEPS}}
    if non_concluant:
        proof["non_concluant"] = non_concluant
    if sans_objet:
        proof["sans_objet"] = sans_objet
    return proof


def merge_attestation(target: dict, host: str, proof: dict, *,
                      topology, now: float | None = None) -> dict:
    """Complete l'attestation du commit cible pour `host`, sans la muter.

    #10564 : une cible *partielle* (hôte en réveil non vérifié, ou autre hôte
    non attesté) est complétée puis promue en preuve complète si elle n'a plus
    ni non-attesté ni réveillé ; sinon elle reste explicitement partielle.
    """
    sha = str(target.get("sha") or "").lower()
    base = copy.deepcopy(target.get("attestation"))
    if not isinstance(base, dict) or not _SHA.fullmatch(sha):
        raise WakeProofError("attestation cible illisible")
    partielle = bool(base.get("partiel"))
    hosts = base.get("hotes")
    if not isinstance(hosts, dict):
        hosts = {}
    hosts = dict(hosts)
    entry = {"actif": str(proof.get("actif") or "").lower(),
             "etapes": dict(proof.get("etapes") or {})}
    if proof.get("non_concluant"):
        entry["non_concluant"] = _public_reason(proof["non_concluant"])
    if proof.get("sans_objet"):
        entry["sans_objet"] = _public_reason(proof["sans_objet"])
    if proof.get("mention"):
        entry["mention"] = _public_reason(proof["mention"])
    if not _same_commit(sha, entry["actif"]):
        raise WakeProofError("%s : commit actif ne correspond pas a la cible" % host)
    hosts[host] = entry
    reportes = dict(base.get("reportes") or {})
    reportes.pop(host, None)
    non_concluants = dict(base.get("non_concluants") or {})
    non_concluants.pop(host, None)
    sans_objet = dict(base.get("sans_objet") or {})
    sans_objet.pop(host, None)
    non_attestes = dict(base.get("non_attestes") or {}) if partielle else {}
    non_attestes.pop(host, None)
    reveilles = [h for h in (base.get("reveilles") or [])
                 if h != host] if partielle else []
    topo = release_cutoff.topology_for(None, topology)
    reste_partielle = partielle and bool(non_attestes or reveilles)
    at = float(time.time() if now is None else now)
    old = _parse_iso(base.get("date"))
    # Date strictement plus recente : l'attestation complete doit primer le
    # report du meme commit dans la vue par hote.
    stamp = int(at)
    if old is not None and stamp <= int(old):
        stamp = int(old) + 1
    merged = dict(base)
    merged.pop("evenement_id", None)
    merged.update({
        "schema": base.get("schema") or "ameesh-staging-actif/1",
        "cle": "%s-%dhotes%s%s" % (
            sha[:12], len(hosts),
            ("-%dreporte" % len(reportes)) if reportes else "",
            "-partiel" if reste_partielle else ""),
        "date": _iso(float(stamp)),
        "sha": sha,
        "sha_court": sha[:9],
        "hotes": hosts,
        "reportes": reportes,
        "non_concluants": non_concluants,
        "sans_objet": sans_objet,
    })
    if reste_partielle:
        merged["partiel"] = True
        merged["non_attestes"] = non_attestes
        merged["reveilles"] = sorted(reveilles)
        if not release_cutoff.partial_attestation_valid(merged, sha, topo):
            raise WakeProofError("%s : attestation partielle completee invalide" % host)
    else:
        merged.pop("partiel", None)
        merged.pop("non_attestes", None)
        merged.pop("reveilles", None)
        if not release_cutoff._attestation_valid(merged, sha, topo):
            raise WakeProofError("%s : attestation completee invalide" % host)
    return merged


def complete_attestation(db, target: dict, host: str, proof: dict, *,
                         topology, now: float | None = None) -> tuple[dict, int]:
    """Ecrit la preuve partagee `staging.attested` et son fichier local."""
    merged = merge_attestation(target, host, proof, topology=topology, now=now)
    sha = merged["sha"]
    event_id = int(storage.of(db).events.record(
        release_cutoff.STAGING_EVENT, "staging:" + sha, "ameesh", merged))
    local = dict(merged)
    if isinstance(event_id, int) and not isinstance(event_id, bool):
        local["evenement_id"] = event_id
    try:
        release_cutoff._write_attestation_file(local)
    except OSError:
        # La preuve partagee est durable ; le cache local est reconstruit a
        # la prochaine lecture.
        pass
    return merged, event_id


def active_proof(sha: str, runtime: str) -> dict:
    """Preuve d'un hote deja au commit cible : aucun geste de staging."""
    seen = str(runtime or "").lower()
    if not _same_commit(sha, seen):
        raise WakeProofError("runtime %s different de la cible" % seen)
    return {"actif": seen, "etapes": {},
            "mention": "deja a jour : runtime %s = cible, aucun geste de staging"
                       % seen}
