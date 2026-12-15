# SPDX-License-Identifier: AGPL-3.0-only
"""Mesures CI : seul le workflow dédié sur la base résout une alerte.

#5751, décision mesh-design du 04/11/2026 : aucune connexion SSH. Le
veilleur compense les tics cron manqués par workflow_dispatch après 60 min.
Les signaux des autres runs ne peuvent que lever ou aggraver une alerte.
"""
from __future__ import annotations

import json
import math
import re
from urllib.parse import quote

from . import resources

WORKFLOW = 'ci-disque.yml'
SCHEMA = 'ameesh-ci-disk/1'
MAX_AGE = 2 * 3600
READ_INTERVAL = 300
#: #5633 : une VM qui n'apparaît plus dans les jobs du workflow de base depuis
#: ce délai est sortie du périmètre (matrice/labels modifiés) : sa ligne est
#: oubliée, ses alertes avec. Un simple échec de lecture ne passe pas par
#: `collect`, donc n'oublie rien ; `expect_disk` repousse `seen_at` à chaque
#: job vu, même sans mesure.
FORGET_AGE = 24 * 3600
HOST = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
#: #5754 : volumes vérifiés par la garde, vocabulaire fermé (même liste que
#: `scripts/ci-test-space.py`). Le courrier nomme le volume sans recopier un
#: chemin du code testé.
VOLUMES = ('root', 'runner_temp', 'cwd', 'tmp')
VOLUME_LABELS = {'root': 'racine (/)', 'runner_temp': 'RUNNER_TEMP',
                 'cwd': 'répertoire courant (cwd)', 'tmp': 'temporaires (TMPDIR)'}
#: #5754 : une ligne illisible ne peut pas recevoir de courrier ; elle est
#: acquittée sur place. Ce plafond borne le balayage d'un passage quand des
#: lignes illisibles occupent la fenêtre de 100 de la boîte durable.
REFUSAL_SCAN = 500
REFUSAL_WINDOW = 100
#: #10562 : le calendrier GitHub ne sait pas quelle VM dort ; le veilleur est
#: le seul planificateur et ne vise que les hôtes éveillés. Une exécution de ce
#: chemin, sur la base, par schedule ou workflow_dispatch, est une sonde.
PATH = '.github/workflows/' + WORKFLOW
EVENTS = ('schedule', 'workflow_dispatch')
#: #10562 : un job sonde en file pour un hôte sans runner en ligne n'appelle
#: aucun réveil ; passé ce délai, son exécution est annulée pour ne pas
#: retenir before_drain des autres VM.
STUCK_AGE = 10 * 60
#: #10562 : relevé des runners et observation fournisseur plus vieux : doute.
POWER_FRESH = 1800


def boot_evidence(data, completed_ts):
    """Return only explicitly dated, valid kernel evidence from a snapshot.

    The job completion time is not a substitute for the physical sample time:
    publication may replay an older snapshot after an adapter gap.
    """
    if not isinstance(data, dict):
        return None
    boot = data.get('boot_id')
    btime = data.get('btime')
    sampled = data.get('sampled_ts')
    if (type(completed_ts) not in (int, float) or not math.isfinite(completed_ts)
            or not isinstance(boot, str)
            or not re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', boot)
            or type(btime) is not int or btime <= 0
            or not timestamp(sampled, completed_ts) or btime > sampled):
        return None
    return {'boot_id': boot, 'btime': btime, 'sampled_ts': sampled}


def annotation(row, host):
    if row.get('title') != SCHEMA:
        return None
    try:
        data = json.loads(row.get('message') or '')
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('schema') != SCHEMA or data.get('host') != host:
        return None
    free, total = data.get('free_bytes'), data.get('total_bytes')
    if (data.get('volume') != '/' or type(free) is not int or type(total) is not int
            or not 0 <= free <= total or not 0 < total < 2**63):
        return None
    return dict(host=host, volume='/', free_bytes=free, total_bytes=total)


def probe_run(run, bases):
    """#10562 : l'exécution est une sonde disque sur la base."""
    return (isinstance(run, dict) and run.get('path') == PATH
            and run.get('event') in EVENTS and run.get('head_branch') in tuple(bases))


def power(hosts, runners, observations, now, fresh_s=POWER_FRESH):
    """#10562 : état d'alimentation mesuré de chaque hôte, sans appel externe.

    `awake` (un runner en ligne ; `since` = heure du réveil, ou None), `asleep`
    (tous ses runners hors ligne ET arrêt fournisseur observé ; `since` =
    début de l'arrêt) ou `offline` (runners hors ligne, arrêt non prouvé). Un
    hôte sans runner relevé, ou au relevé périmé ou non daté par sa passe, est
    absent : inconnu, il garde toutes ses alertes.

    #10578 : pour un hôte éveillé, `since` est l'heure du réveil réel :
    `poweron_at` s'il est posé, sinon `wake_measured_for` seulement s'il
    appartient à l'épisode courant (postérieur au dernier arrêt observé
    `off_since`), sinon le début de la continuité d'observation `on_since`.
    Une coupure du worker adaptateur ne rajeunit pas la grâce de réveil et
    une mesure d'un épisode précédent ou `off_since` ne la rouvre jamais.
    """
    from .host_release import _host_runner
    seen = {o.get('host'): o for o in observations or ()}
    out = {}
    for host in hosts:
        rows = [r for r in runners or () if _host_runner(r, host)]
        if not rows or any(
                not timestamp(r.get('state_seen_ts'), now) or r.get('seen_ts') != r['state_seen_ts']
                or now - r['state_seen_ts'] > fresh_s for r in rows):
            continue
        obs = seen.get(host) or {}
        fresh = timestamp(obs.get('seen_ts'), now) and now - obs['seen_ts'] <= fresh_s
        if any(r.get('online') for r in rows):
            off = obs.get('off_ts')
            off = off if timestamp(off, now) else None
            poweron = obs.get('poweron_ts')
            measured = obs.get('wake_measured_ts')
            on = obs.get('on_ts')
            if timestamp(poweron, now):
                wake = poweron
            elif timestamp(measured, now) and (off is None or measured > off):
                wake = measured
            else:
                wake = on if timestamp(on, now) else None
            out[host] = ('awake', wake if fresh and obs.get('provider_state') == 'running'
                         else None)
        elif (fresh and obs.get('provider_state') == 'stopped'
              and timestamp(obs.get('off_ts'), now)):
            out[host] = ('asleep', obs['off_ts'])
        else:
            out[host] = ('offline', None)
    return out


def measured_power(db, now):
    """#10562 : `power` des hôtes connus de ci_disk_state ; illisible : {}
    (doute, toutes les alertes restent)."""
    try:
        from . import storage
        from .storage.postgres.vm_adapter import Queue
        store = storage.of(db).ci
        return power(sorted({r['host'] for r in store.disks()}), store.all_runners(),
                     Queue(db).observations(), now)
    except Exception:  # noqa: BLE001 - doute, jamais une alerte en moins
        return {}


def retired(hosts, runners, repo, now, fresh_s=POWER_FRESH):
    """#10562 : hôtes connus qui n'ont plus AUCUN runner inscrit au dépôt,
    prouvé par un relevé des runners frais et daté par sa passe. Seuls
    ceux-là sortent du périmètre (ligne oubliée après FORGET_AGE) ; un
    relevé absent, périmé ou non daté ne retire personne."""
    from .host_release import _host_runner
    rows = [r for r in runners or () if r.get('repo') == repo]
    if not rows or any(
            not timestamp(r.get('state_seen_ts'), now) or r.get('seen_ts') != r['state_seen_ts']
            or now - r['state_seen_ts'] > fresh_s for r in rows):
        return set()
    return {h for h in hosts if not any(_host_runner(r, h) for r in rows)}


def collect(api, repo, branch, store, *, states=None, now=None, stuck=None, keep=None):
    """Au plus 5 runs / 100 jobs / 100 annotations par job, sur la base seule.

    Un job en attente est enregistré sans mesure. Une mesure absente ou
    illisible ne remplace jamais une mesure acquise par un faux vert.

    #5633 : les noms de jobs des deux runs lus sont le périmètre courant (la
    matrice du workflow) ; une VM absente depuis FORGET_AGE en est oubliée.
    Aucun ensemble de noms vu (lecture vide ou en échec) n'oublie rien, et un
    échec de lecture lève avant l'oubli : les dernières mesures restent.

    #10562 : la sonde ne vise plus que les hôtes éveillés, donc l'absence
    des jobs ne prouve plus une sortie de matrice. `keep` (hôtes connus non
    `retired`) n'est jamais oublié, qu'il dorme, soit hors ligne ou inconnu ;
    `keep=False` (doute du veilleur) n'oublie rien. `states` désigne dans `stuck` les exécutions
    dont tous les jobs non conclus attendent un hôte sans runner en ligne
    (`stuck_run`).
    """
    from .ci import _iso_ts
    runs = api('repos/%s/actions/workflows/%s/runs?branch=%s&per_page=5'
               % (repo, WORKFLOW, quote(branch, safe=''))) or {}
    candidates = [r for r in runs.get('workflow_runs', ())
                  if r.get('head_branch') == branch
                  and r.get('event') in ('schedule', 'workflow_dispatch')]
    hosts_vus: set[str] = set()
    # Lire les deux plus récentes : le nouveau run en file ne masque pas
    # les mesures acquises par le précédent.
    for run in sorted(candidates, key=lambda r: int(r['id']), reverse=True)[:2]:
        jobs = api('repos/%s/actions/runs/%s/jobs?per_page=100' % (repo, run['id'])) or {}
        for job in jobs.get('jobs', ()):
            name = str(job.get('name') or '')
            host = name.removeprefix('disque ')
            if not name.startswith('disque ') or not HOST.fullmatch(host):
                continue
            hosts_vus.add(host)
            store.expect_disk(repo, host=host, volume='/')
            sampled = _iso_ts(job.get('completed_at'))
            if job.get('conclusion') != 'success' or sampled is None:
                continue
            # Checks API : identifiant du check lié au job, jamais une URL
            # arbitraire fournie par le contenu de l'annotation.
            match = re.fullmatch(r'https://api.github.com/repos/%s/check-runs/(\d+)'
                                 % re.escape(repo), str(job.get('check_run_url') or ''))
            if not match:
                continue
            rows = api('repos/%s/check-runs/%s/annotations?per_page=100'
                       % (repo, match[1])) or []
            for row in rows:
                data = annotation(row, host)
                if data is not None:
                    document = json.loads(row['message'])
                    physical = document.get('sampled_ts', sampled)
                    if timestamp(physical, sampled):
                        evidence = boot_evidence(document, sampled)
                        extra = ({'boot_id': evidence['boot_id'], 'boot_time': evidence['btime']}
                                 if evidence else {})
                        store.observe_disk(repo, run_id=int(run['id']), sampled_ts=physical,
                                           **data, **extra)
        if (stuck is not None and now is not None and run.get('status') in PENDING
                and stuck_run(jobs.get('jobs', ()), states, now)):
            stuck.append(int(run['id']))
    if hosts_vus and keep is not False:
        store.forget_disks(repo, hosts_vus | set(keep or ()), older_than_s=FORGET_AGE)
    return any(r.get('status') in PENDING for r in candidates)


PENDING = ('queued', 'in_progress', 'waiting', 'pending')


def stuck_run(jobs, states, now):
    """#10562 : une sonde n'est annulable que si TOUS ses jobs non conclus
    sont des jobs `disque <hôte>` encore `queued` depuis STUCK_AGE, chacun
    pour un hôte sans runner en ligne (`asleep`/`offline` mesuré). Un job
    démarré, d'un autre nom, d'un hôte éveillé ou inconnu la garde."""
    from .ci import _iso_ts
    pending = [job for job in jobs or () if job.get('status') != 'completed']
    if not pending:
        return False
    for job in pending:
        name = str(job.get('name') or '')
        host = name.removeprefix('disque ')
        queued = _iso_ts(job.get('created_at'))
        if (not name.startswith('disque ') or not HOST.fullmatch(host)
                or job.get('status') != 'queued' or queued is None
                or now - queued < STUCK_AGE
                or (states or {}).get(host, ('?',))[0] not in ('asleep', 'offline')):
            return False
    return True


DISPATCH_AGE = 60 * 60  # +45 min de part en file +5 min de sonde < MAX_AGE
#: #10562 : un hôte qui vient de se réveiller attend sa sonde (au plus une
#: intention par heure et par dépôt, puis la part) sans alerte de mesure vieille.
WAKE_GRACE = DISPATCH_AGE + 30 * 60


def needs_dispatch(rows, now):
    return not rows or any(row.get('sampled_ts') is None
                           or now - row['sampled_ts'] >= DISPATCH_AGE for row in rows)


def findings(rows, canons, now, signals=(), states=None):
    """Seuils physiques des Hosts ; une mesure saine seule résout le rouge.

    #5633 : une VM tout juste vue par ``expect_disk`` n'a pas encore de
    première mesure ; MAX_AGE de grâce après sa **première** apparition
    (``first_seen_ts``, stable) évite l'alerte de la première passe. La grâce
    ne se renouvelle pas à chaque collecte : une VM qui apparaît dans les jobs
    sans jamais produire de mesure alerte après MAX_AGE. Une mesure déjà
    acquise puis devenue vieille, elle, alerte toujours (la sonde ne remonte
    plus).

    #10562 : `states` (voir `power`). Un hôte en sommeil confirmé garde sa
    dernière mesure, gelée avec le disque, si elle était fraîche à l'arrêt ;
    un hôte réveillé depuis moins de WAKE_GRACE attend sa sonde. Un hôte
    `offline` ou inconnu alerte comme avant ; un relevé bas reste signalé.
    """
    out = []
    trusted = {(r['repo'], r['host']): r.get('sampled_ts') for r in rows}
    raised = []
    for signal in signals:
        # #5754 : une ligne illisible, déjà acquittée sans courrier, ne doit
        # pas faire échouer le relevé d'alertes ; sans date, elle ne lève rien.
        if not isinstance(signal, dict) or not timestamp(signal.get('sampled_ts'), now):
            continue
        measured = trusted.get((signal['repo'], signal['host']))
        if measured is None or measured < signal['sampled_ts']:
            raised.append(dict(signal, signal_only=True, volume='/'))
    for row in list(rows) + raised:
        host, repo = row['host'], row['repo']
        sampled = row.get('sampled_ts')
        first = row.get('first_seen_ts')
        grace = sampled is None and first is not None and now - first <= MAX_AGE
        stale = not grace and (sampled is None or now - sampled > MAX_AGE
                               or sampled > now + 300)
        kind, since = (states or {}).get(host, (None, None))
        if stale and since is not None and (sampled is None or sampled <= now + 300):
            if kind == 'asleep' and sampled is not None and sampled >= since - MAX_AGE:
                stale = False
            elif kind == 'awake' and now - since <= WAKE_GRACE and (sampled is None or sampled < since):
                stale = False
        common = dict(agent=None, since=sampled, host=host, repo=repo,
                      reason='%s:%s:%s' % (repo, host, row['volume']), run_id=row.get('run_id'))
        if stale and not row.get('signal_only'):
            out.append(dict(common, type='ci_disk_unreadable', value=None, threshold=MAX_AGE,
                            detail='CI disk %s (%s): no fresh disk measurement; inspect native retention timer, '
                                   'machine label and CI watcher' % (host, repo)))
        limits = resources.host_limits(canons, host)['limits']
        if row.get('refusal'):
            out.append(dict(common, type='ci_disk_low', value=row.get('free_bytes'),
                            threshold=5 * 1024**3, critical=True, urgent=not row.get('fork'),
                            detail='CI blocked: disk margin refusal on %s (%s); '
                                   'raise-only signal, dedicated base probe required' % (host, repo)))
            continue
        reading = {'volumes': [{'path': row['volume'], 'disk_free_bytes': row.get('free_bytes'),
                                'disk_total_bytes': row.get('total_bytes')}]}
        warnings = resources.disk_warnings(reading, limits)
        if warnings:
            warning = warnings[0]
            by_free = 'free' in warning['reasons']
            out.append(dict(common, type='ci_disk_low',
                            value=row['free_bytes'] if by_free else warning['used'],
                            threshold=limits['warn_disk_free'] if by_free else limits['warn_disk_used'],
                            critical=warning['critical'],
                            urgent=warning['critical'] and not row.get('fork'),
                            detail='CI disk %s (%s) %s: %s bytes free, %.1f%% used%s; '
                                   'check host retention timer (avatar)%s' % (
                                       host, repo, row['volume'], row['free_bytes'],
                                       100 * warnings[0]['used'],
                                       ' (last known low measurement, stale)' if stale else '',
                                       ' (raise-only CI signal)' if row.get('signal_only') else '')))
    unique = {}
    for finding in out:
        key = (finding['repo'], finding['host'], finding['type'])
        rank = (bool(finding.get('critical')), bool(finding.get('urgent')))
        if key not in unique or rank > (bool(unique[key].get('critical')),
                                        bool(unique[key].get('urgent'))):
            unique[key] = finding
    return list(unique.values())


def timestamp(value, now):
    return (type(value) in (int, float) and 0 < value <= now + 300
            and math.isfinite(value))


def volume(data):
    """#5754 : volume vérifié, projection fermée ; None si absent ou inconnu."""
    if not isinstance(data, dict):
        return None
    value = data.get('volume')
    return value if value in VOLUMES else None


def refusal_event(refusal):
    """#5754 : données d'une ligne de refus lisible, None sinon.

    Une ligne dont l'identifiant, le run ou la tentative ne sont pas les types
    attendus ne peut ni être nommée dans un courrier ni être acquittée par un
    identifiant stable : le veilleur la consomme sans courrier plutôt que de
    la laisser retenir la fenêtre des 100 (N7).
    """
    if not isinstance(refusal, dict):
        return None
    data = refusal.get('payload')
    if not isinstance(data, dict):
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", str(refusal.get('event_id', ''))):
        return None
    if (type(data.get('run_id')) is not int or not 0 < data['run_id'] < 2**64
            or type(data.get('attempt')) is not int or not 0 < data['attempt'] < 2**32):
        return None
    return data


def observe_refusal(repo, host, refusal, store, *, now, fork=False):
    if (not isinstance(refusal, dict) or refusal.get("repo") != repo
            or refusal.get("schema") != "ameesh-ci-disk-refusal/1"
            or not re.fullmatch(r"[0-9a-f]{32}", str(refusal.get("id", "")))
            or not timestamp(refusal.get("sampled_ts"), now)
            or now - refusal["sampled_ts"] > 7 * 86400):
        return
    run_id = str(refusal.get("run_id", ""))
    attempt = str(refusal.get("attempt", ""))
    if not run_id.isdecimal() or not attempt.isdecimal() or len(run_id) > 20 or len(attempt) > 10:
        return
    if not 0 < int(run_id) < 2**64 or not 0 < int(attempt) < 2**32:
        return
    payload = numeric_metrics(refusal)
    payload.update(run_id=int(run_id), attempt=int(attempt), sampled_ts=refusal["sampled_ts"],
                   volume=volume(refusal))
    if fork:
        payload["fork"] = True  # #5755 : lève sans urgence ni courrier
    store.observe_disk_refusal(repo, host=host, event_id=refusal["id"], payload=payload)


def numeric_metrics(data):
    """Projection fermée : les données du code testé ne sont jamais du texte
    d'instruction pour le pilote, pas même dans la charge du courrier."""
    return {key: value if type(value := data.get(key)) is int and 0 <= value < 2**63 else None
            for key in ("free_bytes", "available_inodes", "required_bytes")}
