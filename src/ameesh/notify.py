# SPDX-License-Identifier: AGPL-3.0-only
"""Alerts pushed to the responsible human (lot L38, decision 0030 point 4).

  ameesh notify [--once] [--dry-run] [--json] [--interval S]
                [--hold-file PATH] [--hold-strict | --probe]
                [--only alerts|take|issues|github-watch|ci|fingerprints|coherence]
                [--skip issues|github-watch|ci|alerts] [--long-turn S]
                [--idle-mail S] [--dead-grace S]
                [--session-tokens N] [--stale-lot S] [--orphan-lot S]
                [--take-idle S] [--take-max-per-hour N]
                [--take-lot-idle S] [--take-lot-max-per-hour N]
                [--take-review-max-per-hour N]
                [--handoff-max-per-hour N] [--handoff-idle S]
                [--wip-max-returns N] [--wip-apply]
        follows the operations alerts (`ameesh alerts --follow`, same
        thresholds, same dedupe keys) and sends each raised alert and each
        resolution to the responsible human, on their channels.
        L119 (0037): on each pass, auto-take gives an item of the
        improvement backlog to idle agents (`ameesh.backlog.auto_take`);
        `--take-idle 0` turns it off.
        L165: before the backlog, an agent idle for `--take-lot-idle`
        (default 15 min) takes the highest-priority unassigned lot of its
        team and the orchestrator is told; `--take-lot-idle 0` turns it
        off.
        #1677/#1738: when no lot is free, auto-take proposes a review (a
        `qa` lot without a current verdict, another model family than the
        author) or a correction (current blocking verdict, author busy) to
        an idle agent; `--take-review-max-per-hour 0` turns these
        proposals off, and the improvement backlog then keeps the pass.
        L233b/L165: before any take, the non-started (`intake`) lots of a
        non-critical Claude agent paused on budget are returned to the team
        queue (no assignee, a journal note), where the automatic take gives
        them to any free capable agent (DeepSeek or Codex); its started
        (`build`) lots go to a free DeepSeek or Codex agent of the same
        project (`ameesh.handoff.budget_handoff`);
        `--handoff-max-per-hour 0` turns it off.
        §4 (owner 14/10/2026): each pass can also return the surplus lots of
        an agent above the WIP cap (`ameesh.wip.sweep`); the pass is off by
        default (`--wip-max-returns 0`) and, without `--wip-apply`, it only
        reports (nothing is returned).
        L126: on the host named by the `github` config key, each pass also
        maintains the GitHub issues of the lots
        (`ameesh.plan_github.Projector`) and polls the running CI: each
        failing test is mailed to the lot's agent (L161c,
        `ameesh.ci.Watcher`).
  ameesh notify --test human:<id> [--json]
        sends a test message on each of this human's channels.
  ameesh notify raise --app A --type T --key K (--to human:<id> | --route R)
                      [--severity normal|urgent] --text TEXT [--json]
  ameesh notify send --app A --type T (--to human:<id> | --route R)
                     [--key K] [--severity normal|urgent] --text TEXT
                     [--require-live] [--json]
  ameesh notify resolve --app A --type T --key K [--json]
  ameesh notify list [--app A] [--all] [--json]
        #8344: an application raises and resolves its own alerts, typed by
        the `alerts:` block of its canon Application card; the `alerts` pass
        delivers them like the mesh's (`ameesh.app_alerts`).
        #9928: `send` queues a one-shot notice (`ameesh.app_notices`), delivered
        by the same pass with the same routes, avatar, quiet hours, rate limit
        and retries, but without an open state or a resolution; an optional
        `--key` deduplicates it while pending and for one hour after delivery.

Alerts used to be PULLED only (`ameesh alerts`): nothing told a human that
an orchestrator had stopped with mail (seen on 2026-10-07). This service
PUSHES them, as decision 0014 requires ("alerts to the responsible human").

Recipient (first found): the alert's `responsible` field, else the agent's
responsible (`agent_registry.responsible`), else that of the lot's work
package (walking up the parents), else that of the host's Host record
(canon), else `notify.default_human`. An alert with no recipient is logged,
never silently lost.

Configuration: the `notify` key of the HOST config file (never the canon);
secrets (ntfy token, Slack webhook) come from an environment variable or a
0600 file that the config NAMES — a secret value written in the config is
refused. See docs/EXPLOITATION.md, "Alertes poussées — ameesh notify".

Reliability: #3576 — the delivery state lives in the shared database
(`notify_state`, a `ameesh-notify-state/1` document) under its own execution
lease: the `alerts` pass may change host (#3383) without re-pushing a lasting
alert or losing a resolution, and a holder whose lease expired cannot
overwrite the new holder's state. `<state>/notify/state.json` remains the
local document (read before the database for the #532 local console, and the
fallback when the database is unreachable); the shared state supersedes it
at the first pass that takes the lease. A lasting alert is not resent after
a restart; an alert resolved while stopped is sent on restart; rate limited
per human (beyond that, a summary, whose members enter the `notified` ledger
once the summary is delivered); a failing channel does not block the others
and is retried on later passes, a bounded number of times. #2395: the state
also keeps a persistent `notified` ledger — one notification per alert
identity (same `since`, same severity) and per human, even if the alert
resolves and comes back, and even after `ameesh notify` restarts;
`slo_breach` is never pushed to the owner (canon §9, owner decision 18/10),
including from an old persisted summary bucket.

Maintenance hold (#9677): `--hold-file PATH` (else `AMEESH_NOTIFY_HOLD_FILE`)
names a file whose presence suspends every pass — the local console pass
included, since it opens secondary database connections — before any schema
access: nothing is written to the database, the process stays alive and the
long-running service keeps its own liveness proof fresh, and one log line
marks the set and one the lift. A JSON file with `{"frozen": true|false}` (an
external writer-freeze format) is honoured; an unreadable or invalid file
holds (fail closed). `--probe` reads that liveness proof, without the database,
and answers `running`, `held` or `dead`; a `--once` pass never writes it.

#9994 strict hold (opt-in, `--hold-strict` or `AMEESH_NOTIFY_HOLD_STRICT`): a
configured but missing file also holds, and a thaw (`frozen: false`) only
releases when it carries its audit — nonblank `actor` and `reason`, parseable
`changed_at` (ISO 8601, `Z` accepted, or a finite epoch). A `frozen: true`
freeze still holds without them (a freeze fails closed). While a pass runs, a
watcher re-reads the file at most every second; a freeze seen there stops new
deliveries and application writes at the next effect boundary, then the
service releases its lease and publishes `held` with `quiescent: false` until
settlement, `quiescent: true` after it. A failed release (database unreachable)
keeps `quiescent: false` and is retried until the server answers that the lease
is released or already gone; the local expiry proves nothing (it is anchored
before the server call, and a renewal whose answer was lost can outlive it).
The probe exposes `quiescent`. A valid thaw resumes delivery on
the next pass. #10001: a pass cut by a freeze first settles what already left
— delivered channels, the `notified` ledger, avatar and brief mail — by
writing the delivery state before releasing the lease; that is the receipt of
effects already performed, never a new delivery or gesture, and it stops the
thaw from sending them again. The historical deletion-to-release contract
remains the default.

Channels: `desktop`, `ntfy`, `slack`, `app`, and the kinds a built-in module
declares (the `nexlink` module provides `nexlink`; #7793). L66 — the `desktop`
channel follows the OS through `ameesh.platform.notify`: `notify-send` on
Linux, `osascript` on macOS, a Windows toast through `powershell.exe` under
WSL2; native Windows comes with L67. `ameesh doctor --notify-test` says which
backend this OS uses (and sends a test if a `desktop` route is configured).
L90 — the `app` channel is the embedded interface: it pushes nothing, the
application reads the alerts through the mesh's event stream
(`GET /api/v1/events`, `alert.raised` / `alert.resolved`) and the alerts
view. Declaring it in a route says that this human's alerts are read in the
application; without it, a human whose only interface is the application
would be counted as having no channel.

A module channel is reached through `registry.notify_channel(kind)`: the
built-in `nexlink` module owns its `nexlink` channel (#7793, #3536), its
crypto envelope (`ameesh.modules.nexlink.alerts`) and its fallback contract.
The core keeps only the generic routing, validation, retry and fallback
plumbing; the bare profile has no module kind, hence no `nexlink` channel.
"""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle

import argparse
import base64
import errno
import http.client
import json
import math
import os
import re
import stat
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime

from . import migrations
from . import config as config_mod
from . import db as db_mod
from . import alert_briefs, app_alerts, app_notices, avatars, exploitation, fil, mail, \
    notify_gap, sous_utilisation, storage, work
from . import vocab
from . import quiet_hours as quiet_mod
from .config import Config
from .modules import registry
from .platform import notify as platform_notify
from .platform.child_environment import DEFAULT_SLACK_ENV

NOTIFY_SCHEMA = "ameesh-notify/1"
STATE_SCHEMA = "ameesh-notify-state/1"

#: L165 (EP5): the mechanical passes a role timer may run alone.
#: `alerts` owns the delivery state and its lock; `take` observes the alerts
#: but writes no state; `issues`, `github-watch` and `ci` are independent.
ONLY_PASSES = ("alerts", "take", "issues", "github-watch", "ci")
#: #3885 (canon §16) and #4172: passes that exist ONLY under `ameesh role run`.
#: The full notifier never runs them (a source must be read by the lease
#: holder alone, and the coherence pass writes lots); they are accepted by
#: `--only`, and the pass itself refuses without `AMEESH_ROLE`.
ROLE_ONLY_PASSES = ("fingerprints", "coherence")
#: #3327: the passes a role timer carries. A full notifier may skip exactly
#: these (and only these) from its loop; every other pass (take, budget
#: handoff, WIP sweep) stays in the service. #3383: `alerts` joined them — the
#: owner channel follows the elected lease instead of the one host that held
#: the routes; a service that skips it takes no state lock, so the role timer
#: of the same host can. `fingerprints` is never part of the full loop at all
#: (#3885): it lives only under `role run`.
SKIPPABLE_PASSES = ("issues", "github-watch", "ci", "alerts")

#: L38 (0030) : types envoyés par défaut. `delegation_expired` arrive avec L40 :
#: il est accepté ici sans dépendre de son code (un type absent n'est jamais
#: levé, c'est tout).
#: L94 : la sous-utilisation (forfait perdu, agents au repos, orchestrateur
#: tenu, hôte à vide) est poussée comme la surcharge.
DEFAULT_TYPES = ("stopped_with_mail", "avatar_failover", "orphan_lot",
                 # #8204 : l'humain apprend que la session de son avatar est perdue
                 "attached_session_forgotten",
                 "dead_runner", "runner_no_worker", "runner_row_missing",
                 "idle_with_mail",
                 "delegation_expired", "engagement_overdue", "plan_underused",
                 # #8196 : un suivi que plus aucun réveil ne suit — à l'humain
                 # seulement une heure après le brief de l'assigné (`human_due`)
                 "follow_up_unfollowed",
                 "idle_capacity", "orchestrator_held", "host_underused", "balance_low",
                 # #4164 : un compte fournisseur sans crédit — aucun tour accordé
                 "provider_credits_exhausted",
                 # #4166 : un compte fournisseur bas — recharger avant la panne
                 "provider_credits_low",
                 # L226b/#1883 : un compte de forfait facturé au-delà du plan —
                 # l'owner le sait tout de suite, la règle est « jamais de dépassement »
                 "account_overage",
                 # #1883 : deux configurations de l'hôte déclarent le même nom de
                 # compte vers deux dossiers — lecture ambiguë, compte refusé
                 "account_identity",
                 # #3647 : un rythme de compte local, hors du canon (§11)
                 "account_pace_local",
                 # #5568 : un profil connu d'un hôte, utilisable sur aucun
                 # hôte qui fait tourner son harnais — capacité perdue
                 "account_profile_confined", "account_name_collision",
                 # #313 : un autre mesh de l'hôte déclare le même identifiant de
                 # compte — quota et sessions partagés, contraire à 0033
                 "account_shared",
                 # #9660 : canon refusé, ou porte fermée, sur un hôte vivant ;
                 # #9816 : passe du canon qui reste incomplète
                 "host_canon_invalid", "host_gate_closed", "host_canon_diverged",
                 "host_not_ready", "host_power_low",
                 "host_unavailable", "host_drain_overdue", "lease_not_taken", "backlog_empty", "mail_undeliverable",
                 # #3256 A : feuille de route épuisée (une alerte à l'owner)
                 "roadmap_exhausted",
                 # #11707 : plan du projet absent ou illisible (une alerte à
                 # l'owner, jamais un lot)
                 "roadmap_plan_missing",
                 # #2341 : un hôte dont l'échantillonneur s'est tu n'alimente plus
                 # les autres alertes ; son propriétaire l'apprend
                 "host_unsampled",
                 # #3961 : la plupart des agents d'un hôte en pause opérateur
                 # depuis 15 min — une maintenance a laissé sa pause (#3014)
                 "operator_pause_host",
                 # L124 : une demande de décision attend le propriétaire, et sa
                 # relance à l'échéance (urgentes si la demande l'est)
                 "decision_pending", "decision_overdue",
                 # L161c : la CI de main est rouge (elle bloque les déploiements)
                 "ci_main_red",
                 # #6649 : quota GitHub sous la réserve — sondages différés
                 "github_quota_low",
                 # #845 : la garde de la CI — runner busy sans job (panne) et
                 # file au-delà du SLO de 15 min (capacité)
                 "ci_runner_stuck", "ci_queue_saturated", "ci_disk_low", "ci_disk_unreadable",
                 # #3344 : la carte de mesure a plus de 48 h (suite complète
                 # pour chaque lot) — plus seulement une annotation CI
                 "map_stale",
                 # #2951: every notifier reports a silent GitHub observer
                 "github_observation_stale",
                 # #246 : btrfs presque plein côté allocation (df ne le voit pas)
                 "host_disk_low",
                 # #2022 : un volume presque plein, ou au plancher de pause bientôt
                 "host_disk_soon_full",
                 # #2022 : des zombies s'accumulent sur un hôte
                 "host_zombies",
                 # #3103 : un pont Docker capte le réseau local de l'hôte (#3092)
                 "host_network_overlap",
                 # L225 : des tours sans tarif au barème échappent à la dépense
                 "turn_unpriced",
                 # L226b : un agent attend un compte authentifié sain
                 "auth_blocked",
                 # L226a : un identifiant est en échec, ou expire bientôt
                 "credential_failing", "credential_expiring",
                 # #8062 : la sonde des identifiants ne relit plus un hôte
                 "credential_probe_stale", "module_deviation",
                 # L317c : analyse profonde demandée, sans rapport dans les 30 min
                 "deep_analysis_overdue",
                 # #411: Docker storage needs an explicit owner cleanup decision.
                 "docker_orphan_volumes", "docker_build_cache", "docker_storage_unavailable",
                 # L242b : un agent critique est en pause budget
                 "critical_budget_pause",
                 # #7712 : une coordination de vague qui refuse tour après tour
                 "account_wave_coordination",
                 # #3969 : un compte déclaré invalide tient un agent sans tour
                 "account_config_invalid",
                 # #1268 : un agent critique enchaîne les échecs de tour réels
                 "critical_turn_failures",
                 # L242c : canon illisible, rôles critiques tenus
                 "critical_roles_unreadable",
                 # #330: an owner key registered or replaced lately
                 "owner_key_registered",
                 # L160e2: a merge queue no longer moves
                 "merge_blocked",
                 # #5179: the same queue, stuck on a named git lock
                 "merge_lock_stuck",
                 # #194 r6: a PR merged into a wrong base, or not checked
                 "land_uncertain", "db_connections_high",
                 # #6871 (EP8.5a) : la grappe PostgreSQL du mesh — le PC peut
                 # être éteint, ces alertes partent d'un hôte du mesh.
                 "db_no_standby", "db_replication_lag",
                 "db_sync_lost", "db_two_primaries", "db_stats_masked",
                 "db_slot_invalidated",
                 # #6862 (EP8.5) : le collecteur de santé de chaque nœud,
                 # lu sans la base par le passage local (primaire absent
                 # compris) ; le PC peut être éteint.
                 "db_no_primary", "db_failover", "db_etcd_no_quorum",
                 "db_disk_low", "db_archive_stale", "db_health_stale",
                 # #4609 : la sauvegarde quotidienne de la base du mesh n'a pas
                 # lu la base dans sa fenêtre — le propriétaire doit le savoir
                 "mesh_backup_unseen",
                 # #513 : la dépense comptée s'écarte des soldes (barème faux)
                 "budget_drift",
                 # #5503 : des réservations gardées s'accumulent, ou bloquent
                 # l'enveloppe d'un compte de facturation
                 "reservations_kept_burst", "account_cap_kept",
                 # #5692 : une migration non additive attend, sur la base du
                 # mesh ou sur une autre base configurée de l'hôte
                 "migration_pending_non_additive",
                 "host_migration_pending_non_additive",
                 # #532/#6054: a local PgBouncer pool queues its clients or
                 # reaches its server-session ceiling
                 "pgbouncer_pool_waiting", "pgbouncer_pool_at_ceiling")
#: The channel kinds the core itself implements. A built-in module adds its own
#: kinds through ``registry.notify_channel_kinds`` (#7793): the core never
#: names a module package.
CORE_CHANNEL_KINDS = ("desktop", "ntfy", "slack", "app")
DEFAULT_RATE_PER_MINUTE = 10
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_INTERVAL_S = 30.0
#: #3630 : anti-rebond du push `dead_runner` au propriétaire. Une coupure de
#: bail courte (hôte volatil, bail de 90 s renouvelé toutes les 30 s) est
#: reprise seule par l'exécuteur ; l'alerte n'est poussée qu'au-delà de cette
#: grâce, mesurée depuis l'échéance du bail (`since`). Le seuil de détection
#: (`--dead-grace`, 30 s) ne change pas : `ameesh alerts` voit la coupure.
#: Les coupures mesurées sur pc-smichea le 25/10 (relecture #3630) vont
#: jusqu'à 5,2 min après l'échéance (dev1 22:12:32 → 22:17:43) ; 8 min laisse
#: ~2,8 min de marge. Une panne réelle qui persiste au-delà pousse une alerte,
#: puis un seul `resolved`.
DEAD_RUNNER_NOTIFY_GRACE_S = 480.0
#: #10331 : hystérésis d'`auth_blocked`. Un compte en 401 est relâché dès que
#: la sonde le relit sain, le tour suivant reprend le 401 et rebloque ; sans
#: garde, chaque relâche résolvait l'alerte et chaque reblocage la relevait
#: (impl-11, 11/12 01:24Z-10:45Z : 159 courriers pour un seul compte codex).
#: L'épisode (hôte, harnais, compte) reste ouvert tant que l'absence dure
#: moins que ce délai : 30 min sans reblocage, comme `credential_failing`
#: (#10015, `exploitation.CREDENTIAL_FLAP_GUARD_S`), le clôt une seule fois.
AUTH_BLOCKED_GAP_S = exploitation.CREDENTIAL_FLAP_GUARD_S
#: fenêtre de la limite de débit, et intervalle minimal entre deux résumés
RATE_WINDOW_S = 60.0
#: #2395 : rétention du registre `notified` (une notification par identité
#: d'alerte, sévérité et humain) — 30 jours, avec une borne dure pour que
#: l'état reste petit même sur une longue série d'alertes.
NOTIFIED_RETENTION_S = 30 * 24 * 3600.0
NOTIFIED_MAX = 5000

#: clés qui porteraient un secret EN CLAIR dans la configuration : refusées
SECRET_KEYS = ("token", "password", "secret", "webhook", "webhook_url", "authorization",
               "auth", "key", "api_key")
#: options admises par type de canal (une faute de frappe est une erreur)
CHANNEL_OPTIONS = {
    "desktop": ("type", "timeout"),
    "ntfy": ("type", "timeout", "url", "topic", "token_env", "token_file"),
    "slack": ("type", "timeout", "webhook_env", "webhook_file"),
    # L90 : l'application embarquée lit le journal d'événements ; le canal ne
    # porte ni adresse ni secret, il déclare seulement la route.
    "app": ("type", "timeout"),
}
TOP_KEYS = ("default_human", "types", "routes", "default", "channels", "rate_per_minute",
            "max_attempts", "interval", "timeout", "quiet_hours")


def channel_kinds() -> tuple:
    """Channel kinds: the core's own, then the built-in modules' (#7793)."""
    return CORE_CHANNEL_KINDS + tuple(registry.notify_channel_kinds())


def channel_provider(kind):
    """The module provider of a channel kind, or ``None`` for a core kind."""
    if kind in CORE_CHANNEL_KINDS:
        return None
    return registry.notify_channel(kind)


def channel_options(kind) -> tuple:
    """The option names a channel kind admits (a typo is an error)."""
    if kind in CHANNEL_OPTIONS:
        return CHANNEL_OPTIONS[kind]
    provider = channel_provider(kind)
    options = getattr(provider, "OPTIONS", None) or {}
    admitted = options.get(kind)
    if admitted is None:
        raise NotifyConfigError("channel type %r has no option declaration" % kind)
    return tuple(admitted)


def channel_fallback(channel: "Channel") -> str | None:
    """The declared fallback channel of a module channel, or ``None``.

    Only a provider that declares ``FALLBACK`` carries one: the core keeps no
    knowledge of a module channel's fallback option (#7793)."""
    provider = channel_provider(channel.kind)
    if provider is None or not getattr(provider, "FALLBACK", False):
        return None
    name = channel.options.get("fallback")
    return str(name) if name else None


def channel_fallback_kinds(channel: "Channel") -> tuple:
    """The kinds a module channel's fallback may target."""
    provider = channel_provider(channel.kind)
    return tuple(getattr(provider, "FALLBACK_KINDS", ()) or ())


def channel_fallback_prefix(channel: "Channel") -> str:
    """The text prefix a module channel puts on its fallback body."""
    provider = channel_provider(channel.kind)
    return str(getattr(provider, "FALLBACK_PREFIX", "") or "")


#: libellés lisibles des types (R12 : un humain lit ces messages)
TYPE_LABELS = {
    "db_connections_high": "database connection capacity",
    "db_no_standby": "database standby missing",
    "db_replication_lag": "database replication lag above threshold",
    "db_sync_lost": "database has no synchronous standby",
    "db_two_primaries": "database has two primaries",
    "db_stats_masked": "database replication statistics masked",
    "db_slot_invalidated": "database replication slot invalidated",
    "db_no_primary": "database cluster has no primary",
    "db_failover": "database failover",
    "db_etcd_no_quorum": "database consensus (etcd) without quorum",
    "db_disk_low": "database disk low",
    "db_archive_stale": "database WAL archiving stale",
    "db_health_stale": "database health collector silent",
    "mesh_backup_unseen": "mesh database backup not seen",
    "migration_pending_non_additive": "non-additive migration waiting",
    "staging_canon_stale": "staging executor canon behind the agents' canon",
    "vm_adapter_drift": "VM adapter runtime or canon behind staging",
    "vm_checks_stale": "VM root controls (/opt/ameesh-vm-adapter) behind the deployed commit",
    "staging_executor_stale": "staging executor venv behind the staging it deploys",
    # #6649: routine GitHub polls deferred to keep the gate/merge reserve
    "github_quota_low": "GitHub API quota reserve reached",
    "host_migration_pending_non_additive": (
        "non-additive migration waiting on a host base"),
    "pgbouncer_pool_waiting": "local PgBouncer clients waiting",
    "pgbouncer_pool_at_ceiling": "local PgBouncer pool at server-session ceiling",
    "pgbouncer_console_unreadable": "local PgBouncer console unreadable",
    "stopped_with_mail": "agent stopped with mail",
    # #7833 : le runner de l'avatar s'est arrêté ; la bascule cloud est en
    # route et le poste attend une réparation
    "avatar_failover": "avatar failed over after its runner stopped",
    "orphan_lot": "orphan {work}",
    "dead_runner": "dead runner",
    # #9620 : l'exécuteur bat encore, mais aucun worker ne sert d'agent
    "runner_no_worker": "runner alive, no worker served",
    # #9620 : l'unité de l'agent est vivante, sa ligne de registre a disparu
    "runner_row_missing": "runner alive, registry row missing",
    "idle_with_mail": "agent idle with mail",
    # #11740 : en tour, mais plus aucun courrier lu
    "turn_with_mail": "agent in a turn, mail unread",
    # #7933 : la minuterie de veille d'un agent n'a plus rien déposé
    "watch_silent": "watch silent",
    "delegation_expired": "delegation expired",
    "engagement_overdue": "commitment or due date passed",
    "follow_up_unfollowed": "follow-up no longer followed by a wake",
    "long_turn": "long turn",
    "session_too_big": "session too big",
    # #8204 : la session d'un avatar, celle à laquelle son humain s'attache
    "attached_session_forgotten": "avatar session forgotten",
    # #10830 : un tour de reprise au-delà du plafond de coût du canon
    "resume_turn_cost_capped": "resume turn over cost cap",
    "stale_lot": "stale {work}",
    # #789 t2 (canon §9) : adressée aux agents (alert_briefs) ; poussée aux
    # humains si le type est dans `notify.types`
    "slo_breach": "internal deadline (SLO) overdue",
    # #1107 (n2 P3 de #1035) : un lot que les passes d'alerte ne savent pas lire
    "lot_unreadable": "work item unreadable by the alert passes",
    "host_pressure": "host under pressure",
    # #4433: the host's memory PSI comes from one runner's own memory.max
    "runner_pressure": "runner at its own memory ceiling",
    "host_unsampled": "host sampler silent",
    "orphan_resource": "orphan resource",
    # #5857: turn resources of a host whose only reading is publish@
    "host_no_executor": "host without executor holds turn resources",
    "tmpfs_full": "tmpfs almost full",
    "worktree_kept": "worktree kept at end of {work}",
    # #3396 : le doute sur les processus retient les retraits ; #3802 : un
    # verrou d'hôte trop vieux empêche tout passage — dans les deux cas
    # l'hôte se remplit, le détail de l'alerte dit lequel.
    "housekeeping_blocked": "housekeeping blocked",
    # #2618 : le libellé dit l'apparition, pas l'imputation : le ménage ne
    # supprime jamais une entrée qu'il n'a pas attribuée (#222, #234).
    "tmp_orphan": "/tmp entry that appeared during a turn",
    "tmp_unowned": "temporary directory without owner file (kept)",
    "tmp_unremovable": "temporary directory over quota with files it cannot remove",
    "tmp_unscanned": "temporary directory too large to scan; nothing evicted",
    "dsh_scope": "dsh tool scope left by a closed turn",
    "tmp_over_quota": "temporary directory over quota, not managed by this mesh",
    "plan_underused": "underused plan",
    "idle_capacity": "idle capacity",
    "orchestrator_held": "orchestrator held by a session",
    "host_underused": "host underused",
    "host_idle_reserved": "idle reserved host capacity",
    "baseline_oversized": "oversized baseline",
    "balance_low": "low balance",
    "provider_credits_exhausted": "provider credits exhausted",
    "provider_credits_low": "provider credits low",
    "host_not_ready": "host not ready",
    "host_canon_invalid": "host canon invalid or refused",
    "host_gate_closed": "host gate admits no lease",
    "host_canon_diverged": "host canon sync incomplete",
    "auth_blocked": "authentication failing",
    "credential_failing": "credential failing",
    "credential_expiring": "credential expiring soon",
    "credential_probe_stale": "credential probe silent",
    "host_power_low": "host battery low",
    "backlog_empty": "improvement backlog empty",
    "roadmap_exhausted": "roadmap exhausted",
    "roadmap_plan_missing": "project plan missing or unreadable",
    "mail_undeliverable": "undeliverable mail",
    # #3007: cet hôte n'a aucune route pour l'humain — rien ne lui est poussé
    "notify_undeliverable": "human not reachable by the notifier",
    "decision_pending": "decision pending",
    "decision_overdue": "decision unanswered by its deadline",
    "host_unavailable": "host unavailable",
    "lease_not_taken": "runner cannot take its lease",
    "host_drain_overdue": "host drain overdue",
    "host_release_failed": "host release adapter failed",
    "host_release_overdue": "host release overdue",
    "host_release_no_runs": "host release blocked by unknown runs",
    "host_release_governance_blocked": "host release blocked by governance successor",
    "host_release_canon_unreadable": "host release blocked by unreadable canon",
    # #5932: a queued VM adapter request is a normal wait; this type names the
    # worker that stopped progressing after a durable poweroff intent.
    "host_release_adapter_stalled": "VM adapter worker stalled after a stop intent",
    # #8459: the VM adapter could not restore the hub's synchronous standbys;
    # the list stays empty (safe) until a replay succeeds.
    "host_release_standby_exit_failed": "standby exit failed, synchronous list empty",
    "fingerprints_source_failing": "failure fingerprints source failing",
    # L125 : mesure de l'effet du regroupement du courrier ; pas poussée par
    # défaut (à ajouter dans `notify.types` pour la recevoir)
    "turn_churn": "bursts of short turns",
    # L157b : adressée aux agents (alert_briefs) ; pas poussée aux humains par
    # défaut (à ajouter dans `notify.types` pour la recevoir)
    "estimate_bias": "estimate bias",
    "ci_main_red": "CI red on main",
    "ci_disk_low": "CI VM disk almost full",
    "ci_disk_unreadable": "CI VM disk measurement unavailable",
    "ci_runner_stuck": "CI runner busy with no job running",
    "ci_queue_saturated": "CI queue beyond its SLO",
    "map_stale": "measured test map older than 48 h",
    "github_observation_stale": "GitHub observation missing or stale",
    "deep_analysis_overdue": "deep analysis without a report in time",
    "host_disk_low": "btrfs disk almost full",
    "host_disk_soon_full": "disk almost full, or filling up",
    "host_zombies": "zombie processes piling up on a host",
    "host_network_overlap": "container network overlapping a host route",
    "docker_orphan_volumes": "Docker orphan volumes accumulating",
    "docker_build_cache": "Docker reclaimable build cache above threshold",
    "docker_storage_unavailable": "Docker storage inventory unavailable",
    "turn_unpriced": "turn without a known price",
    # L233: briefed to the assignee and the orchestrators (alert_briefs); not
    # pushed to humans by default (add it to `notify.types` to receive it)
    "waiting_without_question": "{work} waiting for the owner with no question asked",
    # L159e6: not pushed by default (add it to `notify.types`)
    "guard_restart": "agents started again by the capacity guard",
    "merge_blocked": "merge queue blocked",
    "merge_lock_stuck": "merge queue stuck on a git lock",
    "land_uncertain": "PR merged by ameesh into a wrong or unchecked base",

    "owner_key_registered": "owner key registered",
    "module_deviation": "module procedure deviation",
    "critical_budget_pause": "critical agent paused on budget",
    "account_wave_coordination": "critical agent blocked by account wave coordination",
    "account_config_invalid": "no valid harness account on the host",
    "account_profile_confined": "harness account usable on no agent host",
    "account_name_collision": "possible account name collision across hosts",
    # #1268 : deux échecs de tour réels d'affilée sur un agent critique
    "critical_turn_failures": "critical agent failing turns",
    # #2729 : plus aucun tour n'aboutit — la préemption prioritaire se répète ;
    # pas poussée par défaut (à ajouter dans `notify.types`), lue par `ameesh alerts`
    "preemption_streak": "agent preempted turn after turn",
    # #3733 : briefée aux orchestrateurs de l'équipe et aux auditeurs
    # (alert_briefs) ; pas poussée aux humains par défaut (à ajouter dans
    # `notify.types`)
    "rate_limited_chronic": "agent rate-limited a large share of the last hour",
    "critical_roles_unreadable": "canon unreadable: critical roles held",
    # #1466: briefed to the orchestrators and auditors (alert_briefs); not
    # pushed to humans by default (add it to `notify.types` to receive it)
    "budget_pause_long": "agent paused on budget for a long time",
    "review_family_paused": "review family paused on budget",
    # #3961: briefed to the orchestrators and auditors; the host-wide one is
    # also pushed to humans by default (DEFAULT_TYPES)
    "operator_pause_long": "agent under operator pause for a long time",
    "operator_pause_host": "most agents of a host under operator pause",
    # #254: not pushed by default (add it to `notify.types`)
    "host_hold": "host on hold",
    # #10012: the hold linked to a lot — reminded before its end, then
    # expired while the lot is still open; mandatory (MANDATORY_TYPES) so a
    # human author receives it at the alert's `responsible` even when
    # `notify.types` omits them; an agent author is briefed
    "host_hold_expiring": "host hold linked to a lot is about to expire",
    "host_hold_expired_cause_open": "host hold expired while its lot is still open",
    "budget_drift": "counted spend strays from the provider balance",
    "reservations_kept_burst": "kept account reservations pile up for an agent",
    "account_cap_kept": "billing account blocked by kept reservations",
    # #8344 : levée par une application (`ameesh notify raise`)
    "app_alert": "application alert",
}


def type_label(kind: str, vocabulary=None) -> str:
    """The readable label of an alert type, in the active module's vocabulary.

    ``{work}``/``{works}`` in a ``TYPE_LABELS`` value are the work item's
    singular/plural (L102 T1, #4391); every other label passes through
    unchanged. The alert type itself, and the keys carrying it, never change.
    """
    vocabulary = vocab.active() if vocabulary is None else vocabulary
    label = TYPE_LABELS.get(kind, kind.replace("_", " "))
    return label.format(work=vocabulary.singular, works=vocabulary.plural)


#: types urgents : notification critique (bureau), priorité haute (ntfy)
URGENT_TYPES = ("host_unsampled", "stopped_with_mail", "avatar_failover",
                "orphan_lot", "dead_runner", "delegation_expired",
                "mail_undeliverable", "ci_main_red", "auth_blocked",
                # #4164 : plus aucun tour sur le compte tant qu'il n'est pas rechargé
                "provider_credits_exhausted",
                # #3536 : « jamais de dépassement » — l'owner le sait tout de suite
                "account_overage",
                # #5503 : un compte entier bloqué par des réservations gardées
                "account_cap_kept",
                "credential_failing", "critical_budget_pause", "critical_turn_failures",
                # #7712 : l'agent critique ne tourne plus, sans plafond en cause
                "account_wave_coordination",
                # #3969 : aucun tour tant que l'hôte n'est pas réparé
                "account_config_invalid",
                "owner_key_registered",
                "land_uncertain", "db_connections_high", "pgbouncer_pool_waiting",
                "pgbouncer_pool_at_ceiling",
                # #6871 : un secours perdu, la synchronisation perdue ou deux
                # primaires ne peuvent pas attendre le prochain tour ordinaire.
                "db_no_standby", "db_sync_lost", "db_two_primaries",
                # #6862 : plus de primaire, plus de quorum, disque plein : la
                # base s'arrête ou va s'arrêter.
                "db_no_primary", "db_etcd_no_quorum", "db_disk_low",
                "host_network_overlap")


def alert_urgent(alert: dict | None) -> bool:
    """#8345 : cette alerte traverse-t-elle les heures calmes ?

    Un type de `URGENT_TYPES`, une alerte d'application marquée `urgent`, un
    niveau critique, ou une sévérité `urgent` : la même règle que le message
    poussé, pour que l'urgence ne dépende pas du canal qui la porte.
    """
    if not isinstance(alert, dict):
        return False
    if alert.get("urgent") or alert.get("critical"):
        return True
    if alert.get("type") in URGENT_TYPES:
        return True
    for key in ("severity", "level"):
        value = alert.get(key)
        if isinstance(value, str) and value.strip().lower() in ("urgent", "critical"):
            return True
    return False


#: #8180/#10012 : ces alertes d'échéance ne peuvent pas être retirées par
#: `notify.types`. C'est le défaut de l'incident du 23/11 : le login expiré de
#: `secondaire` existait dans `ameesh alerts`, mais le notifieur le filtrait et
#: l'owner ne l'a jamais reçu (`auth_blocked` pour l'agent arrêté,
#: `credential_failing`/`credential_expiring` pour le compte,
#: `credential_probe_stale` quand la sonde se tait — sans elle, une échéance
#: n'est plus vue du tout). #10012 ajoute la même règle au hold lié à un lot :
#: son échéance ne doit pas être tue comme celle de la nuit du 07/12, où trois
#: VM ont repris leurs effets sans un mot. Elles restent livrées à leur
#: responsable (l'auteur humain du hold), sur ses canaux ; `notify.types`
#: continue de régler les autres types.
MANDATORY_TYPES = ("auth_blocked", "credential_failing",
                   "credential_expiring", "credential_probe_stale",
                   "host_hold_expiring", "host_hold_expired_cause_open")

#: L124 : types dont la résolution n'est pas envoyée — une décision se résout
#: parce que l'humain y a répondu (ou que le demandeur l'a retirée) : le lui
#: redire serait du bruit. La résolution est journalisée.
QUIET_RESOLUTION_TYPES = ("decision_pending", "decision_overdue")


def _presence_deferred(alert: dict) -> bool:
    """#10726 : une alerte groupée de décisions non urgentes n'est pas poussée
    demande par demande : elle est présentée groupée au prochain réveil de
    présence de son propriétaire (`owner_presence.relay`). L'urgence ET
    l'échéance (`decision_overdue`) poussent, elles, tout de suite. Une alerte
    unitaire (ancien état persisté, ou construite hors exploitation) garde le
    routage L124."""
    return (alert.get("type") == "decision_pending"
            and bool(alert.get("grouped"))
            and not alert.get("urgent"))


#: #10726 : borne du détail multi-lignes d'une alerte de décisions groupée.
GROUPED_DECISION_DETAIL_LIMIT = 1600
#: types qu'un passage observe depuis la configuration de l'hôte seule, sans
#: la base du mesh : la console du pool PgBouncer local (#532). Une panne de
#: base ne les résout jamais, et ne les cache pas non plus. #1179 : la passe
#: ordinaire ne lit pas cette console (`local_pool=False`) et ne résout donc
#: jamais ces types ; `run_local_pass` en est seul propriétaire.
#: #5692 : la base secondaire d'un hôte n'est lisible que sur cet hôte ; son
#: alerte est locale comme la console du pool (#532), jamais résolue par la
#: passe ordinaire d'un autre hôte qui ne voit pas ce fichier.
#: #6862 : le collecteur de santé de la grappe (`db_sante`) se lit dans le
#: fichier de l'hôte, sans la base — c'est ce qui fait partir `db_no_primary`.
LOCAL_TYPES = ("pgbouncer_pool_waiting", "pgbouncer_pool_at_ceiling",
               "pgbouncer_console_unreadable",
               "host_migration_pending_non_additive",
               "db_no_primary", "db_failover", "db_etcd_no_quorum",
               "db_disk_low", "db_archive_stale", "db_health_stale")
#: #5692 : les types d'une même source (la console du pool), pour ne retenir
#: que la source qui n'a pas conclu — une base secondaire illisible ne doit pas
#: figer une alerte de console qui, elle, a été observée et résolue.
PGBOUNCER_TYPES = ("pgbouncer_pool_waiting", "pgbouncer_pool_at_ceiling",
                   "pgbouncer_console_unreadable")

_TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_HUMAN_RE = re.compile(r"^human:[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$")
_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class NotifyConfigError(ValueError):
    """Clé `notify` de la configuration invalide (ou porteuse d'un secret)."""


class ChannelError(RuntimeError):
    """Échec d'envoi sur un canal. `permanent` : inutile de retenter tel quel
    (binaire absent, secret manquant) — journalisé une fois, pas de retentative.
    `status` : le code HTTP quand le canal en a reçu un (#3536 : 409, 429…)."""

    def __init__(self, message: str, permanent: bool = False, status: int | None = None,
                 body: bytes = b""):
        super().__init__(message)
        self.permanent = permanent
        self.status = status
        self.body = body


class HoldRefused(ChannelError):
    """#10001 : envoi refusé par un gel vu en cours de passe, pas un échec.

    L'état d'une passe coupée est désormais persisté : compter ce refus comme
    un essai userait le canal (jusqu'à l'abandon définitif) ou ouvrirait un
    repli alors que le primaire n'a jamais échoué. Les chemins d'envoi
    s'arrêtent sans rien compter quand ils reçoivent cette erreur.
    """


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Channel:
    name: str
    kind: str
    options: dict = field(default_factory=dict)


@dataclass(frozen=True)
class NotifyConfig:
    default_human: str | None = None
    types: tuple = DEFAULT_TYPES
    routes: dict = field(default_factory=dict)
    default: tuple = ()
    channels: dict = field(default_factory=dict)
    rate_per_minute: int = DEFAULT_RATE_PER_MINUTE
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    interval: float | None = None
    timeout: float = DEFAULT_TIMEOUT_S
    #: #8345 : `human:<id>` → `quiet_hours.Window` declared by this host.  The
    #: Member card remains the canonical place; this map is the host override
    #: (and its explicit time zone, when the card carries none).
    quiet_hours: dict = field(default_factory=dict)

    def channels_for(self, human: str | None) -> list:
        """Canaux d'un humain : sa route, sinon `notify.default`."""
        if not human:
            return []
        names = self.routes.get(human)
        if names is None:
            names = self.default
        return [self.channels[n] for n in names]

    @property
    def configured(self) -> bool:
        return bool(self.routes or self.default)


def normalize_human(value) -> str | None:
    """`human:<id>` ; un identifiant nu devient `human:<id>` ; un `agent:…` ou
    une valeur illisible n'est pas un humain (None : on passe au repli)."""
    text = str(value or "").strip()
    if not text:
        return None
    if ":" not in text:
        text = "human:" + text
    return text if _HUMAN_RE.match(text) else None


def _find_secret(options: dict, where: str) -> None:
    for key, value in options.items():
        if str(key).lower() in SECRET_KEYS:
            raise NotifyConfigError(
                "plaintext secret refused in the configuration (%s.%s): name an environment "
                "variable (`token_env`, `webhook_env`) or a 0600 file "
                "(`token_file`, `webhook_file`)" % (where, key))
        if isinstance(value, dict):
            _find_secret(value, "%s.%s" % (where, key))


def check_url(url: str, what: str) -> str:
    """https, ou http sur la boucle locale seulement (comme `approve_url`)."""
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and (parts.hostname or "") in _LOOPBACK:
        return url
    raise NotifyConfigError("%s: https URL expected (http only on loopback)"
                            % what)


#: canaux qui existent sans déclaration dans `notify.channels` (comme dans
#: `notify.routes`) ; #9789 : battus comme les canaux déclarés.
IMPLICIT_CHANNELS = ("desktop", "slack", "app")


def _channel(name: str, raw) -> Channel:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise NotifyConfigError("notify.channels.%s: object expected" % name)
    _find_secret(raw, "notify.channels.%s" % name)
    kind = str(raw.get("type") or name)
    kinds = channel_kinds()
    if kind not in kinds:
        raise NotifyConfigError("notify.channels.%s: unknown type %r (%s)"
                                % (name, kind, " | ".join(kinds)))
    unknown = sorted(set(raw) - set(channel_options(kind)))
    if kind == "slack" and "url" in raw:
        raise NotifyConfigError(
            "notify.channels.%s.url: a Slack webhook URL is a secret; name the variable "
            "that holds it (`webhook_env`, default %s) or a 0600 file "
            "(`webhook_file`)" % (name, DEFAULT_SLACK_ENV))
    if unknown:
        raise NotifyConfigError("notify.channels.%s: unknown option(s) %s"
                                % (name, ", ".join(unknown)))
    options = dict(raw)
    if kind == "ntfy":
        if not raw.get("url") or not raw.get("topic"):
            raise NotifyConfigError("notify.channels.%s: `url` and `topic` are required" % name)
        check_url(str(raw["url"]), "notify.channels.%s.url" % name)
        if not _TOPIC_RE.match(str(raw["topic"])):
            raise NotifyConfigError("notify.channels.%s.topic invalid: %r"
                                    % (name, raw["topic"]))
    provider = channel_provider(kind)
    if provider is not None:
        # kind-specific checks stay in the module that owns the channel; the
        # core has already refused a plaintext secret and an unknown option.
        validate = getattr(provider, "validate", None)
        if not callable(validate):
            raise NotifyConfigError("notify.channels.%s: type %r has no validator"
                                    % (name, kind))
        validate(name, raw)
    for key in ("token_env", "webhook_env"):
        if key in raw and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(raw[key] or "")):
            raise NotifyConfigError("notify.channels.%s.%s: invalid variable name"
                                    % (name, key))
    for key in ("token_file", "webhook_file"):
        if key in raw:
            options[key] = os.path.abspath(os.path.expanduser(str(raw[key])))
    if "timeout" in raw:
        options["timeout"] = _positive(raw["timeout"], "notify.channels.%s.timeout" % name)
    return Channel(name=name, kind=kind, options=options)


def _positive(value, what: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise NotifyConfigError("%s: number expected" % what) from None
    if number < 0:
        raise NotifyConfigError("%s: positive number expected" % what)
    return number


def _names(value, what: str) -> tuple:
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",") if v.strip()]
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise NotifyConfigError("%s: list of names expected" % what)
    return tuple(value)


def parse_config(raw) -> NotifyConfig:
    """Valide la clé `notify` (dict) ; lève `NotifyConfigError` avec la raison."""
    if raw in (None, {}, ""):
        return NotifyConfig()
    if not isinstance(raw, dict):
        raise NotifyConfigError("notify: JSON object expected")
    unknown = sorted(set(raw) - set(TOP_KEYS))
    if unknown:
        raise NotifyConfigError("notify: unknown key(s) %s" % ", ".join(unknown))
    default_human = None
    if raw.get("default_human"):
        default_human = normalize_human(raw["default_human"])
        if default_human is None:
            raise NotifyConfigError("notify.default_human: `human:<id>` expected")
    types = DEFAULT_TYPES
    if "types" in raw:
        types = _names(raw["types"], "notify.types")
        bad = [t for t in types if not _TYPE_RE.match(t)]
        if bad:
            raise NotifyConfigError("notify.types: unreadable type(s) %s" % ", ".join(bad))
    channels_raw = raw.get("channels") or {}
    if not isinstance(channels_raw, dict):
        raise NotifyConfigError("notify.channels: object expected")
    channels = {name: _channel(name, spec) for name, spec in channels_raw.items()}
    routes_raw = raw.get("routes") or {}
    if not isinstance(routes_raw, dict):
        raise NotifyConfigError("notify.routes: object {\"human:<id>\": [channels]} expected")
    routes = {}
    for who, names in routes_raw.items():
        human = normalize_human(who)
        if human is None or not str(who).startswith("human:"):
            raise NotifyConfigError("notify.routes: key %r, `human:<id>` expected" % who)
        routes[human] = _names(names, "notify.routes.%s" % who)
    default = _names(raw.get("default") or [], "notify.default")
    # un canal nommé par son type (desktop, slack, app) n'a pas besoin d'être déclaré
    for names in list(routes.values()) + [default]:
        for name in names:
            if name in channels:
                continue
            if name in ("desktop", "slack", "app"):
                channels[name] = _channel(name, {})
            elif name == "ntfy":
                raise NotifyConfigError("ntfy channel used without declaration: "
                                        "notify.channels.ntfy = {\"url\": …, \"topic\": …}")
            else:
                raise NotifyConfigError("channel %r used in routes but not declared "
                                        "(notify.channels)" % name)
    # #3536 : le repli d'un canal de module est un canal DÉCLARÉ, remote push,
    # jamais lui-même (pas de chaîne de replis). Le module déclare les types
    # admis ; le cœur ne connaît que la règle (#7793).
    for name, channel in channels.items():
        if not channel_fallback(channel):
            continue
        fallback = str(channel.options["fallback"])
        target = channels.get(fallback)
        if target is None:
            raise NotifyConfigError(
                "notify.channels.%s.fallback: channel %r is not declared "
                "(notify.channels)" % (name, fallback))
        if target.name == channel.name:
            raise NotifyConfigError(
                "notify.channels.%s.fallback: a channel cannot fall back to itself" % name)
        admitted = channel_fallback_kinds(channel)
        if target.kind not in admitted:
            raise NotifyConfigError(
                "notify.channels.%s.fallback: %r is a %s channel; a %s fallback "
                "must be one of %s" % (name, fallback, target.kind, channel.kind,
                                       ", ".join(admitted)))
    # #3536 : le repli ne double pas un canal déjà routé vers le même humain
    for human, names in list(routes.items()) + [(None, default)]:
        for name in names:
            channel = channels[name]
            fallback = channel_fallback(channel)
            if fallback and fallback in names:
                raise NotifyConfigError(
                    "notify.routes.%s: %r and its %s fallback %r are both routed "
                    "to the same human (double send); keep only the %s channel "
                    "and let `fallback` cover it"
                    % (human or "(default)", name, channel.kind, fallback,
                       channel.kind))
    # #8345 : fenêtres calmes déclarées par CET hôte (la carte Member reste
    # la voie canonique, lue à la livraison). Le fuseau explicite de la
    # configuration l'emporte ; sans fuseau, celui de la carte Member.
    quiet_raw = raw.get("quiet_hours") or {}
    if not isinstance(quiet_raw, dict):
        raise NotifyConfigError(
            "notify.quiet_hours: object {\"human:<id>\": \"HH:MM-HH:MM\"} expected")
    quiet_hours = {}
    for who, value in quiet_raw.items():
        human = normalize_human(who)
        if human is None or not str(who).startswith("human:"):
            raise NotifyConfigError("notify.quiet_hours: key %r, `human:<id>` "
                                    "expected" % who)
        try:
            quiet_hours[human] = quiet_mod.parse_value(
                value, where="notify.quiet_hours.%s" % who)
        except quiet_mod.QuietHoursError as exc:
            raise NotifyConfigError(str(exc)) from None
    rate = int(_positive(raw.get("rate_per_minute", DEFAULT_RATE_PER_MINUTE),
                         "notify.rate_per_minute"))
    attempts = max(1, int(_positive(raw.get("max_attempts", DEFAULT_MAX_ATTEMPTS),
                                    "notify.max_attempts")))
    interval = (_positive(raw["interval"], "notify.interval")
                if raw.get("interval") is not None else None)
    timeout = _positive(raw.get("timeout", DEFAULT_TIMEOUT_S), "notify.timeout")
    return NotifyConfig(default_human=default_human, types=types, routes=routes,
                        default=default, channels=channels, rate_per_minute=rate,
                        max_attempts=attempts, interval=interval, timeout=timeout or
                        DEFAULT_TIMEOUT_S, quiet_hours=quiet_hours)


# --------------------------------------------------------------------------
# heures calmes (#8345)
# --------------------------------------------------------------------------

def _members_from_canons(canons) -> dict:
    """`human:<id>` → Member, pour les canons qui résolvent un humain unique."""
    out = {}
    for canon in canons or ():
        for member in getattr(canon, "members", ()) or ():
            human = "human:%s" % member.title
            if human in out:
                continue
            try:
                resolved = canon.resolve_human(human)
            except Exception:  # noqa: BLE001 — un canon bancal ne fait pas d'humain
                resolved = None
            if resolved == human:
                out[human] = member
    return out


def quiet_members(cfg) -> dict:
    """Les Members des canons configurés, lus une fois (`human:<id>` → Member).

    Un canon illisible rend `{}` : aucun humain n'est alors réputé en heures
    calmes (fail-open), et `doctor` garde sa ligne « canon illisible ».
    """
    if not getattr(cfg, "canon", None):
        return {}
    try:
        from . import canon as canon_mod
        return _members_from_canons(canon_mod.load_configured(cfg))
    except Exception:  # noqa: BLE001 — la livraison ne tombe pas sur un canon
        return {}


def quiet_state(cfg, ncfg: NotifyConfig, human: str, now: float, *,
                members: dict | None = None) -> quiet_mod.State:
    """L'état d'heures calmes d'un humain à `now` (epoch).

    La fenêtre vient de `notify.quiet_hours` de l'hôte si elle y est déclarée,
    sinon de la carte Member (`quiet_hours`) ; le fuseau explicite de la
    configuration l'emporte, sinon celui de la carte. Sans fenêtre, ou sans
    fuseau lisible, l'état est inactif et nommé (`State.problem`).
    """
    members = quiet_members(cfg) if members is None else members
    member = members.get(human)
    window = ncfg.quiet_hours.get(human)
    source = "notify" if window is not None else None
    if window is None and member is not None and member.quiet_hours:
        try:
            window = quiet_mod.parse(member.quiet_hours)
        except quiet_mod.QuietHoursError:
            window = None
        source = "canon" if window is not None else None
    timezone = (window.timezone if window is not None and window.timezone else
                (member.timezone if member is not None else None))
    return quiet_mod.state(window, timezone, now, source=source)


def quiet_humans(cfg, ncfg: NotifyConfig, *, members: dict | None = None) -> list:
    """Les humains qui déclarent une fenêtre calme (configuration ou carte)."""
    members = quiet_members(cfg) if members is None else members
    humans = set(ncfg.quiet_hours)
    humans.update(human for human, member in members.items()
                  if getattr(member, "quiet_hours", None))
    return sorted(humans)


def quiet_hours_lines(cfg, *, now: float | None = None, members: dict | None = None,
                      ncfg: NotifyConfig | None = None, canons=None) -> list:
    """Les lignes de diagnostic des heures calmes (`doctor`, `--test`).

    `canons` évite une seconde lecture quand l'appelant les a déjà ; `members`
    peut venir d'un cache de passe. Sans humain déclaré : une ligne le dit.
    """
    if ncfg is None:
        ncfg = parse_config(getattr(cfg, "notify", None))
    if members is None:
        members = (_members_from_canons(canons) if canons is not None
                   else quiet_members(cfg))
    humans = quiet_humans(cfg, ncfg, members=members)
    if not humans:
        return ["none declared (a human is never held without quiet hours)"]
    now = time.time() if now is None else float(now)
    return [quiet_state(cfg, ncfg, human, now, members=members).line(human)
            for human in humans]


# --------------------------------------------------------------------------
# texte (R12 : court et lisible)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Message:
    title: str
    body: str
    urgent: bool = False
    low: bool = False
    #: #3536 : identité portée jusqu'au canal qui en a besoin (les autres
    #: l'ignorent) ; `alert_id` est posé par `_attempt`, qui connaît l'humain.
    alert_id: str | None = None
    event: str = "raised"
    occurred_at: str | None = None
    kind: str | None = None
    context: dict = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "%s\n%s" % (self.title, self.body)


def _only_set(values) -> frozenset | None:
    """Validate ``--only``; None means the historical full pass."""
    if values is None:
        return None
    if isinstance(values, str):
        values = [values]
    selected = set()
    for value in values:
        for part in str(value).split(","):
            part = part.strip()
            if not part:
                continue
            if part not in ONLY_PASSES + ROLE_ONLY_PASSES:
                raise ValueError("unknown pass %r (known: %s)"
                                 % (part, ", ".join(ONLY_PASSES + ROLE_ONLY_PASSES)))
            selected.add(part)
    return frozenset(selected) if selected else None


def _skip_set(values) -> frozenset | None:
    """Validate ``--skip``; only the role-timer passes may be excluded."""
    if values is None:
        return None
    if isinstance(values, str):
        values = [values]
    selected = set()
    for value in values:
        for part in str(value).split(","):
            part = part.strip()
            if not part:
                continue
            if part not in SKIPPABLE_PASSES:
                raise ValueError("cannot skip pass %r (skippable: %s)"
                                 % (part, ", ".join(SKIPPABLE_PASSES)))
            selected.add(part)
    return frozenset(selected) if selected else None


def _clean(text, limit: int = 300) -> str:
    """Une ligne de texte : sans caractère de contrôle, bornée."""
    text = _CONTROL_RE.sub(" ", str(text or "")).replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def local_time(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))


def iso_utc(ts) -> str:
    """L'instant UTC (`2026-10-25T11:41:27Z`), l'instant figé d'un message."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))


def _content_context(alert: dict) -> dict:
    """Champs structurés joints au texte chiffré (jamais le détail brut)."""
    context = {name: alert.get(name) for name in
               ("lot", "decision", "host", "since", "agent", "project")
               if alert.get(name) is not None}
    if alert.get("title") is not None:      # le titre du LOT, pas celui du message
        context["lot_title"] = alert.get("title")
    if alert.get("type") == app_notices.NOTICE_TYPE:
        # #9928 : un avis se distingue d'une alerte jusque dans l'enveloppe.
        context.update({name: alert.get(name) for name in
                        ("app", "app_type", "app_key", "notice_id")
                        if alert.get(name) is not None})
        context["notice"] = True
    return context


def _identify(message: Message, alert: dict, event: str, now: float) -> Message:
    """Marque un message de l'identité et du contexte qu'un canal transporte."""
    return replace(message, kind=str(alert.get("type") or "?"), event=event,
                   occurred_at=iso_utc(now), context=_content_context(alert))


def duration(seconds) -> str:
    s = int(max(0.0, float(seconds)))
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d min" % (s // 60)
    if s < 86400:
        return "%d h %02d" % (s // 3600, (s % 3600) // 60)
    return "%d d %d h" % (s // 86400, (s % 86400) // 3600)


def _account(alert: dict) -> str | None:
    """`harnais/compte` d'une alerte de jauge (L94, `plan_underused`), ou
    `fournisseur[/compte]` d'une alerte de solde (`balance_low`)."""
    if alert.get("provider"):
        return _clean(alert["provider"], 32) + (
            "/%s" % _clean(alert["account"], 64) if alert.get("account") else "")
    if alert.get("gauge") is None and alert.get("account") is None:
        return None
    return "%s/%s" % (_clean(alert.get("harness") or "?", 32),
                      _clean(alert.get("account") or "default", 64))


def _subject(alert: dict, vocabulary=None) -> str:
    if (alert or {}).get("type") in (app_alerts.ALERT_TYPE,
                                     app_notices.NOTICE_TYPE):
        label = "notice" if alert.get("type") == app_notices.NOTICE_TYPE else "app"
        return "%s %s/%s %s" % (label, _clean(alert.get("app") or "?", 64),
                                _clean(alert.get("app_type") or "?", 64),
                                _clean(alert.get("app_key") or "", 120))
    vocabulary = vocab.active() if vocabulary is None else vocabulary
    parts = []
    if _account(alert):
        parts.append("account %s" % _account(alert))
        if alert.get("gauge"):
            parts.append("window %s" % _clean(alert["gauge"], 32))
    agents = alert.get("agents") or ()
    if len(agents) > 1:
        # #8266 : le sujet nomme la cause (famille/compte ci-dessus) et le
        # nombre d'agents ; le corps les liste, sans allonger le titre.
        parts.append("%d agents" % len(agents))
    elif alert.get("agent"):
        parts.append("agent %s" % _clean(alert["agent"], 64))
    if alert.get("decision") is not None:
        parts.append("decision #%s" % alert["decision"])
    if (alert.get("type") in ("decision_pending", "decision_overdue")
            and alert.get("grouped") and alert.get("responsible")):
        parts.append("for %s" % _clean(alert["responsible"], 64))
    if alert.get("lot") is not None:
        lot = vocabulary.label(alert["lot"])
        if alert.get("title"):
            lot += ' "%s"' % _clean(alert["title"], 80)
        parts.append(lot)
    if alert.get("host") and not alert.get("grouped"):
        parts.append("host %s" % _clean(alert["host"], 64))
    return " · ".join(parts) or "mesh"


def _readable(title: str, body: str, detail_line: str | None) -> tuple:
    """R12 : même règle que les fils ; un détail illisible est retiré, pas envoyé."""
    if fil.unreadable_reason("%s\n%s" % (title, body)) and detail_line:
        body = body.replace(detail_line, "(detail removed: unreadable text)")
    return title, body


def _app_alert(alert: dict) -> bool:
    return (alert or {}).get("type") == app_alerts.ALERT_TYPE


def _app_notice(alert: dict) -> bool:
    return (alert or {}).get("type") == app_notices.NOTICE_TYPE


def _avatar_passive(alert: dict) -> bool:
    """#11277 : le dépôt chez l'avatar n'attend de lui ni geste ni décision —
    un constat d'état (`AVATAR_INFO_TYPES`). Une alerte urgente ou critique
    garde son réveil ; un avis d'application (#9928) s'adresse à l'humain et
    garde son signal court."""
    if alert_urgent(alert):
        return False
    return alert.get("type") in AVATAR_INFO_TYPES


def _render_notice(alert: dict, event: str, now: float) -> Message:
    """#9928 : le message d'un avis one-shot — jamais de « resolved » ni de
    durée d'ouverture : un avis n'a pas d'état, il se dit une fois."""
    app = _clean(alert.get("app") or "?", 64)
    kind = _clean(alert.get("app_type") or "?", 64)
    key = _clean(alert.get("app_key") or "", 120)
    label = kind.replace("_", " ")
    head = "[%s/%s]%s" % (app, kind, (" " + key) if key else "")
    detail = app_alerts.normalize_text(alert.get("detail"))
    lines = [head]
    if detail:
        lines.append(detail)
    suffix = " (%s)" % key if key else ""
    title, body = _readable("%s: notice — %s%s" % (app, label, suffix),
                            "\n".join(lines), detail)
    return _identify(Message(title, body, urgent=bool(alert.get("urgent"))),
                     alert, event, now)


def _render_app(alert: dict, event: str, now: float, raised_ts=None) -> Message:
    """#8344 : le message d'une alerte d'application — son application, son
    type déclaré au canon, sa clé et le texte qu'elle a levé."""
    app = _clean(alert.get("app") or "?", 64)
    kind = _clean(alert.get("app_type") or "?", 64)
    key = _clean(alert.get("app_key") or "", 120)
    label = kind.replace("_", " ")
    since = alert.get("since")
    start = float(since) if since is not None else (float(raised_ts) if raised_ts else None)
    head = "[%s/%s] %s" % (app, kind, key)
    if event == "resolved":
        lines = [head]
        if start is not None:
            lines.append("resolved after %s (raised on %s)" % (duration(now - start),
                                                               local_time(start)))
        else:
            lines.append("resolved")
        return _identify(Message("%s: resolved — %s (%s)" % (app, label, key),
                                 "\n".join(lines), low=True), alert, event, now)
    # #9789 : le texte garde ses retours à la ligne (une liste reste une
    # liste) ; chaque canal porte le corps tel quel.
    detail = app_alerts.normalize_text(alert.get("detail"))
    lines = [head]
    if int(alert.get("app_revision") or 1) > 1:
        lines.append("update")
    if detail:
        lines.append(detail)
    if start is not None:
        lines.append("since %s (%s)" % (local_time(start), duration(now - start)))
    title, body = _readable("%s: %s (%s)" % (app, label, key), "\n".join(lines), detail)
    return _identify(Message(title, body, urgent=bool(alert.get("urgent"))),
                     alert, event, now)


def render(alert: dict, event: str, now: float, *, raised_ts=None) -> Message:
    """Le message d'une alerte levée (`raised`) ou résolue (`resolved`)."""
    if _app_alert(alert):
        return _render_app(alert, event, now, raised_ts)
    if _app_notice(alert):
        return _render_notice(alert, event, now)
    vocabulary = vocab.active()
    kind = str(alert.get("type") or "?")
    if kind == "orphan_lot" and alert.get("grouped"):
        subject = "agent %s" % _clean(alert.get("agent") or "unknown", 64)
        title = "ameesh: %sorphan %s (%s)" % (
            "resolved — " if event == "resolved" else "", vocabulary.plural, subject)
        text = "[orphan_lot] %s\n%s" % (subject, _clean(alert.get("detail"), GROUPED_DETAIL_LIMIT))
        return _identify(Message(title, text, low=event == "resolved",
                                 urgent=event != "resolved"), alert, event, now)
    label = type_label(kind, vocabulary)
    subject = _subject(alert, vocabulary)
    since = alert.get("since")
    start = float(since) if since is not None else (float(raised_ts) if raised_ts else None)
    agents = alert.get("agents") or ()
    who = (("%d agents" % len(agents)) if len(agents) > 1 else alert.get("agent")) \
        or alert.get("host") or _account(alert) or (
            vocabulary.label(alert["lot"]) if alert.get("lot") is not None else "")
    suffix = " (%s)" % _clean(who, 64) if who else ""
    if event == "resolved":
        title = "ameesh: resolved — %s%s" % (label, suffix)
        lines = ["[%s] %s" % (kind, subject)]
        if start is not None:
            lines.append("resolved after %s (raised on %s)" % (duration(now - start),
                                                               local_time(start)))
        else:
            lines.append("resolved")
        return _identify(Message(title, "\n".join(lines), low=True), alert, event, now)
    title = "ameesh: %s%s" % (label, suffix)
    if (kind in ("decision_pending", "decision_overdue")
            and alert.get("grouped")):
        detail = app_alerts.normalize_text(
            alert.get("detail"), limit=GROUPED_DECISION_DETAIL_LIMIT)
    else:
        detail = _clean(alert.get("detail"))
    lines = ["[%s] %s" % (kind, subject)]
    if detail:
        lines.append(detail)
    if since is not None:
        lines.append("since %s (%s)" % (local_time(since), duration(now - float(since))))
    elif raised_ts:
        lines.append("observed on %s" % local_time(raised_ts))
    title, body = _readable(title, "\n".join(lines), detail)
    # L94, L106 : une alerte peut se dire urgente elle-même (`balance_low`
    # sous 12 h, `host_power_low` au seuil d'arrêt), au-delà des types
    # toujours urgents
    return _identify(Message(title, body,
                             urgent=kind in URGENT_TYPES or bool(alert.get("urgent"))),
                     alert, event, now)


def _summary_raised_counts(raised) -> dict:
    """Compte les membres levés d'un bucket (`{identité: membre}`) ; accepte
    aussi l'ancien format `{type: compte}` d'un état persisté avant #2395."""
    counts = {}
    if not isinstance(raised, dict):
        return counts
    for identity, member in raised.items():
        if isinstance(member, dict):
            kind = member.get("type") or "?"
            counts[kind] = counts.get(kind, 0) + 1
        else:
            kind = str(identity)
            counts[kind] = counts.get(kind, 0) + int(member or 0)
    return counts


def _summary_resolved_count(resolved) -> int:
    if isinstance(resolved, dict):
        return len(resolved)
    return int(resolved or 0)


def _summary_raised_urgent(raised) -> bool:
    """Un membre levé porte-t-il l'urgence (#8345, alertes d'application) ?"""
    if not isinstance(raised, dict):
        return False
    return any(isinstance(member, dict) and bool(member.get("urgent"))
               for member in raised.values())


def render_summary(bucket: dict, host: str, *, alert_id: str | None = None,
                   occurred_at: str | None = None,
                   quiet: dict | None = None) -> Message:
    raw_raised = bucket.get("raised")
    raised = _summary_raised_counts(raw_raised)
    resolved = _summary_resolved_count(bucket.get("resolved"))
    total = sum(raised.values()) + resolved
    parts = []
    if raised:
        parts.append("raised: " + ", ".join(
            "%d %s" % (n, kind) for kind, n in sorted(raised.items())))
    if resolved:
        parts.append("resolved: %d" % resolved)
    if quiet:
        # #8345 : la fenêtre a retenu ces poussées ; le titre le dit, sans
        # réveiller pour autant (le résumé part à la sortie de la fenêtre).
        window = quiet.get("window") or "?"
        zone = quiet.get("timezone")
        title = "ameesh: %d alert(s) held during quiet hours (%s)" % (total, window)
        prefix = "held during quiet hours %s%s" % (
            window, (" " + zone) if zone else "")
    else:
        title = "ameesh: %d alert(s) not detailed (rate limit)" % total
        prefix = ""
    # L94 : la sous-utilisation a sa ligne dans le résumé
    underuse = sum(n for kind, n in raised.items() if kind in sous_utilisation.UNDERUSE_TYPES)
    if underuse:
        parts.append("underuse: %d (%s)" % (underuse, ", ".join(
            "%d %s" % (n, type_label(kind)) for kind, n in sorted(raised.items())
            if kind in sous_utilisation.UNDERUSE_TYPES)))
    body = "%s%s\nsee `ameesh alerts` on host %s" % (
        (prefix + "\n") if prefix else "", "; ".join(parts) or "—", host)
    return Message(title, body,
                   urgent=(any(k in URGENT_TYPES for k in raised)
                           or _summary_raised_urgent(raw_raised)),
                   alert_id=alert_id, kind="summary", occurred_at=occurred_at)


#: Espace de noms fixe des `alert_id` (UUIDv5, jamais un UUIDv4 : la même
#: alerte garde la même ligne après un redémarrage). Il est générique : le
#: registre `notified` s'en sert quel que soit le canal qui livre.
ALERT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "ameesh:mesh-alert:v1")


def alert_id_for(identity: str) -> str:
    """`alert_id` : UUIDv5 déterministe de l'identité de registre (#2395).

    Une même identité (clé, sévérité, humain, `since`) donne toujours le même
    UUID, valide comme identité d'alerte d'un canal qui en exige un."""
    return str(uuid.uuid5(ALERT_NAMESPACE, str(identity)))


def test_alert_id(human: str, channel: Channel, host: str) -> str:
    """Identité stable d'un message de test (le statut/accusé la réutilise)."""
    return alert_id_for("test|%s|%s|%s" % (human, channel.name, host))


def render_test(human: str, channel: Channel, host: str) -> Message:
    return replace(Message("ameesh: test message",
                           "Channel %s (%s) of %s, from host %s: operations alerts "
                           "will reach you here." % (channel.name, channel.kind, human,
                                                     host)),
                   alert_id=test_alert_id(human, channel, host), kind="test",
                   occurred_at=iso_utc(time.time()))


# --------------------------------------------------------------------------
# canaux
# --------------------------------------------------------------------------

def _secret_file(path: str, what: str) -> str:
    try:
        st = os.stat(path)
    except OSError as exc:
        raise ChannelError("%s: file %s unreadable (%s)" % (what, path, exc.strerror),
                           permanent=True) from None
    if st.st_mode & 0o077:
        raise ChannelError("%s: file %s is readable by others (mode %o): "
                           "chmod 600" % (what, path, st.st_mode & 0o777), permanent=True)
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ChannelError("%s: file %s is not owned by this user"
                           % (what, path), permanent=True)
    with open(path, encoding="utf-8") as fh:
        value = fh.read().strip()
    if not value:
        raise ChannelError("%s: file %s is empty" % (what, path), permanent=True)
    return value


def _secret(channel: Channel, env: dict, env_key: str, file_key: str,
            default_env: str | None, required: bool) -> str | None:
    what = "channel %s" % channel.name
    if channel.options.get(file_key):
        return _secret_file(channel.options[file_key], what)
    var = channel.options.get(env_key) or default_env
    if not var:
        return None
    value = (env.get(var) or "").strip()
    if not value and (required or channel.options.get(env_key)):
        raise ChannelError("%s: environment variable %s empty or missing" % (what, var),
                           permanent=True)
    return value or None


#: L46 : message fixe quand l'URL est un secret (webhook Slack)
SECRET_URL_INVALID = "invalid webhook URL"


def check_secret_value(value: str, what: str) -> str:
    """L46 : un secret (URL de webhook, jeton) sans espace ni caractère de
    contrôle — typiquement un commentaire en fin de ligne dans notify.env
    (`EnvironmentFile` de systemd ne les retire pas). Le message ne contient
    JAMAIS la valeur."""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ChannelError("%s invalid: whitespace or control character (end-of-line "
                           "comment in notify.env?) — value not shown" % what,
                           permanent=True)
    return value


def _scrub(text: str, secrets: tuple) -> str:
    """L46 : retire d'un message d'erreur toute trace des secrets (et, pour une
    URL, de son chemin et de sa requête, qui portent le secret d'un webhook)."""
    out = str(text or "")
    pieces: list = []
    for secret in secrets:
        if not secret:
            continue
        pieces.append(secret)
        parts = urllib.parse.urlsplit(secret) if "://" in secret else None
        if parts is not None:
            pieces += [p for p in (parts.path, parts.query,
                                   urllib.parse.quote(parts.path)) if p and len(p) > 1]
    for piece in sorted(set(pieces), key=len, reverse=True):
        out = out.replace(piece, "<secret>")
    return out


def channel_secrets(channel: Channel, env: dict | None = None) -> tuple:
    """L46 : les valeurs secrètes d'un canal (URL de webhook, jeton), lues au
    mieux, pour les retirer d'un message d'erreur inattendu. Jamais
    d'exception."""
    env = dict(os.environ if env is None else env)
    out = []
    for env_key, file_key, default in (("webhook_env", "webhook_file",
                                        DEFAULT_SLACK_ENV if channel.kind == "slack" else None),
                                       ("token_env", "token_file", None)):
        try:
            value = _secret(channel, env, env_key, file_key, default, False)
        except Exception:
            value = None
        if value:
            out.append(value)
    return tuple(out)


#: #3383: the core channel kinds that reach a human from ANY host. The alerts
#: role timer pushes from whichever candidate holds the lease: `desktop` needs
#: that host's graphical session, `app` only records the alert in the event
#: log. A module channel declares `REMOTE_PUSH` for itself (#7793).
CORE_REMOTE_PUSH_KINDS = ("ntfy", "slack")


def remote_push_kinds() -> tuple:
    """Kinds that reach a human from any host: the core's then the modules'.

    #7813: the alerts gap names them from this function, never from a compiled
    list: a module channel counts only when its provider declares
    ``REMOTE_PUSH``, like a core kind. The bare profile keeps the core kinds.
    """
    kinds = list(CORE_REMOTE_PUSH_KINDS)
    for kind in registry.notify_channel_kinds():
        provider = registry.notify_channel(kind)
        if provider is not None and getattr(provider, "REMOTE_PUSH", False):
            kinds.append(kind)
    return tuple(kinds)


def remote_push_problem(channel: Channel, env: dict | None = None,
                        ncfg: "NotifyConfig | None" = None) -> str:
    """'' when ``channel`` can push from this environment, else why.

    The secret is resolved exactly as `Sender` does (file or environment
    variable, then L46's value check); the reason names the variable or the
    file, never the value. A module channel answers for itself
    (``push_problem``); when its extra or its secret is missing but its
    configured `fallback` is a remote push whose own secret resolves
    (``ncfg`` given), the channel is still covered (#3536).
    """
    env = dict(os.environ if env is None else env)
    provider = channel_provider(channel.kind)
    if provider is not None:
        if not getattr(provider, "REMOTE_PUSH", False):
            return "%s: %s is not a remote push" % (channel.name, channel.kind)
        return provider.push_problem(channel, env, ncfg)
    if channel.kind not in CORE_REMOTE_PUSH_KINDS:
        return "%s: %s is not a remote push" % (channel.name, channel.kind)
    try:
        if channel.kind == "slack":
            value = _secret(channel, env, "webhook_env", "webhook_file",
                            DEFAULT_SLACK_ENV, True)
            check_secret_value(value, "channel %s: %s" % (channel.name, SECRET_URL_INVALID))
        else:
            value = _secret(channel, env, "token_env", "token_file", None, False)
            if value:
                check_secret_value(value, "channel %s: ntfy token" % channel.name)
    except ChannelError as exc:
        return str(exc)
    return ""


def fallback_readiness(ncfg: NotifyConfig, channel: Channel,
                       env: dict | None = None) -> dict | None:
    """#3536 : l'état du repli d'un canal de module, affiché par `--test`.

    ``None`` sans repli ; sinon ``{channel, ready[, problem]}``. La question
    posée est celle de `role timers --check` : le repli est-il un remote push
    utilisable depuis cet environnement ?
    """
    name = channel_fallback(channel)
    if not name:
        return None
    target = ncfg.channels.get(str(name))
    if target is None:
        return {"channel": str(name), "ready": False,
                "problem": "channel not declared"}
    problem = remote_push_problem(target, env)
    out = {"channel": target.name, "ready": not problem}
    if problem:
        out["problem"] = problem
    return out


def channel_activation(cfg, env: dict | None = None) -> tuple[bool, list[str]]:
    """#3619 : `ameesh doctor` — les canaux de module routés de cet hôte.

    Rend ``(ok, lignes)``. Un canal routé dont le module refuse l'activation
    (dépendance manquante, non couverte par un repli utilisable) est refusé
    (``ok=False``) et nommé, **avant tout envoi** : l'activation échoue fermée,
    jamais par un `ModuleNotFoundError` au premier envoi. Aucun canal de module
    routé : ``(True, [])``.
    """
    try:
        ncfg = parse_config(getattr(cfg, "notify", None))
    except NotifyConfigError as exc:
        return False, ["configuration refused: %s" % " ".join(str(exc).split())[:200]]
    names = set()
    for route in ncfg.routes.values():
        names.update(route)
    names.update(ncfg.default)
    ok = True
    lines = []
    for name in sorted(names):
        channel = ncfg.channels.get(str(name))
        if channel is None:
            continue
        provider = channel_provider(channel.kind)
        check = getattr(provider, "activation_problem", None)
        if not callable(check):
            continue
        problem = check(channel, env, ncfg)
        if problem:
            ok = False
            lines.append("channel %s refused: %s" % (channel.name, problem))
        else:
            lines.append("channel %s ready" % channel.name)
    return ok, lines


def _request(url: str, data: bytes | None, headers: dict, timeout: float, *,
             method: str = "POST", show_url: bool = True,
             secrets: tuple = ()) -> tuple[int, bytes]:
    """Une requête HTTP ; rend ``(statut, corps)`` et lève `ChannelError`.

    `show_url=False` : l'URL est un secret — aucun message d'erreur ne la
    contient (L46 : message fixe pour une URL invalide, et tout texte venu
    d'une exception est nettoyé). `secrets` : autres valeurs à ne jamais
    laisser passer (jeton d'un en-tête). Le code HTTP est porté par
    `ChannelError.status` (#3536 : 409, 429).
    """
    hidden = tuple(secrets) + (() if show_url else (url,))

    def clean(text) -> str:
        return _clean(_scrub(str(text), hidden), 160)

    host = urllib.parse.urlsplit(url).hostname or ""
    handlers = [urllib.request.ProxyHandler({})] if host in _LOOPBACK else []
    opener = urllib.request.build_opener(*handlers)
    where = (" (%s)" % url) if show_url else ""
    try:
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        with opener.open(request, timeout=timeout) as response:
            return int(getattr(response, "status", 0) or 0), response.read(65536)
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read(4096)
            extrait = clean(payload[:300].decode("utf-8", "replace"))
        except OSError:
            payload, extrait = b"", ""
        finally:
            exc.close()
        raise ChannelError("HTTP %d%s%s" % (exc.code, where,
                                           ": %s" % extrait if extrait else ""),
                           status=int(exc.code), body=payload) from None
    except urllib.error.URLError as exc:
        raise ChannelError("unreachable%s: %s" % (where, clean(exc.reason))) from None
    except (http.client.InvalidURL, ValueError) as exc:
        # L46 : http.client.InvalidURL (espace, caractère de contrôle) cite le
        # chemin de l'URL — le secret d'un webhook : message fixe
        if not show_url:
            raise ChannelError(SECRET_URL_INVALID, permanent=True) from None
        raise ChannelError("send failed%s: %s" % (where, clean(exc))) from None
    except (OSError, http.client.HTTPException) as exc:
        raise ChannelError("send failed%s: %s" % (where, clean(exc))) from None


def _post(url: str, data: bytes, headers: dict, timeout: float, *, show_url: bool,
          secrets: tuple = ()) -> None:
    """Le POST historique (ntfy, Slack) : le corps de la réponse est ignoré."""
    _request(url, data, headers, timeout, method="POST", show_url=show_url,
             secrets=secrets)


def _header(value: str) -> str:
    """En-tête HTTP : ASCII tel quel, sinon encodage RFC 2047 (compris par ntfy)."""
    try:
        value.encode("ascii")
        return value
    except UnicodeEncodeError:
        return "=?UTF-8?B?%s?=" % base64.b64encode(value.encode("utf-8")).decode("ascii")


def notify_send_bin(env: dict) -> str | None:
    """L66 : le binaire `notify-send` de cet environnement (compatibilite) ;
    la couche plateforme choisit le backend selon l'OS."""
    return platform_notify.notify_send_bin(env)


class Sender:
    """Envoie un message sur un canal ; lève `ChannelError` en cas d'échec."""

    def __init__(self, env: dict | None = None, timeout: float = DEFAULT_TIMEOUT_S):
        self.env = dict(os.environ if env is None else env)
        self.timeout = timeout
        #: #7793 : état propre à chaque provider de canal (le module y garde
        #: son cache de clés key-wrap) ; le cœur ne connaît pas son contenu.
        self.channel_state: dict = {}
        #: #3536 : dernier envoi par canal (le statut/accusé de `--test`)
        self.last: dict = {}

    def send(self, channel: Channel, message: Message) -> None:
        timeout = float(channel.options.get("timeout") or self.timeout)
        provider = channel_provider(channel.kind)
        if provider is not None:
            provider.send(self, channel, message, timeout)
            return
        getattr(self, "_" + channel.kind)(channel, message, timeout)

    def _desktop(self, channel: Channel, message: Message, timeout: float) -> None:
        # L66 : le backend dépend de l'OS (notify-send, osascript, toast WSL2)
        urgency = "critical" if message.urgent else ("low" if message.low else "normal")
        try:
            platform_notify.send(message.title, message.body, urgency=urgency,
                                 env=self.env, timeout=timeout)
        except platform_notify.NotifyError as exc:
            raise ChannelError(str(exc), permanent=exc.permanent) from None

    def _ntfy(self, channel: Channel, message: Message, timeout: float) -> None:
        url = "%s/%s" % (str(channel.options["url"]).rstrip("/"), channel.options["topic"])
        headers = {"Title": _header(message.title),
                   "Priority": "high" if message.urgent else ("low" if message.low
                                                             else "default"),
                   "Tags": "ameesh",
                   "Content-Type": "text/plain; charset=utf-8"}
        token = _secret(channel, self.env, "token_env", "token_file", None, False)
        if token:
            # L46 : un jeton avec espace ou retour à la ligne ferait citer
            # l'en-tête (donc le jeton) par http.client
            check_secret_value(token, "channel %s: ntfy token" % channel.name)
            headers["Authorization"] = "Bearer %s" % token
        _post(url, message.body.encode("utf-8"), headers, timeout, show_url=True,
              secrets=(token,) if token else ())

    def _slack(self, channel: Channel, message: Message, timeout: float) -> None:
        url = _secret(channel, self.env, "webhook_env", "webhook_file",
                      DEFAULT_SLACK_ENV, True)
        # L46 : refusée à la lecture, sans jamais citer l'URL (un secret)
        check_secret_value(url, "channel %s: %s" % (channel.name, SECRET_URL_INVALID))
        try:
            check_url(url, "Slack webhook")
        except NotifyConfigError as exc:
            raise ChannelError("channel %s: %s" % (channel.name, exc), permanent=True) from None
        payload = {"text": "*%s*\n%s" % (message.title, message.body)}
        _post(url, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
              {"Content-Type": "application/json; charset=utf-8"}, timeout,
              show_url=False)   # l'URL d'un webhook est un secret : jamais journalisée

    def receipt(self, channel: Channel, alert_id: str,
                timeout: float | None = None) -> dict:
        """The read receipt of a channel that offers one (never polled)."""
        provider = channel_provider(channel.kind)
        get = getattr(provider, "receipt", None) if provider is not None else None
        if not callable(get):
            raise ChannelError("channel %s: no read receipt" % channel.name,
                               permanent=True)
        if timeout is None:
            timeout = float(channel.options.get("timeout") or self.timeout)
        return get(self, channel, alert_id, timeout)

    def _app(self, channel: Channel, message: Message, timeout: float) -> None:
        """L90 : le canal de l'interface embarquée. Rien à pousser : l'alerte
        est déjà dans le journal d'événements (`GET /api/v1/events`), que
        l'application suit en direct. Le canal réussit donc toujours ; il sert
        à router un humain vers son application, pas à transporter un texte."""
        return


class DrySender:
    """`--dry-run` : n'envoie rien, retient ce qui serait envoyé."""

    def __init__(self):
        self.sent: list = []

    def send(self, channel: Channel, message: Message) -> None:
        self.sent.append((channel.name, message))


# --------------------------------------------------------------------------
# acheminement
# --------------------------------------------------------------------------

class Router:
    """Le destinataire humain d'une alerte (une instance par passage : les
    lectures — registre, lots, paquets, canon — sont faites au plus une fois).

    `db` peut être None pour un passage sans la base (`Notifier.run_local_pass`,
    #532) : le registre et les lots ne sont alors pas lisibles, et la route se
    limite au champ `responsible` de l'alerte, à la fiche d'hôte du canon et au
    destinataire par défaut."""

    def __init__(self, cfg: Config, db, ncfg: NotifyConfig):
        self.cfg, self.db, self.ncfg = cfg, db, ncfg
        self._agents = None
        self._canon = None
        self._canon_read = False
        self._avatars = None
        self._app_routes = None

    def agents(self) -> dict:
        if self._agents is None:
            self._agents = {} if self.db is None else {
                row["name"]: row for row in storage.of(self.db).operations.listing()}
        return self._agents

    def agent_responsible(self, name) -> str | None:
        if not name:
            return None
        return (self.agents().get(name) or {}).get("responsible")

    def lot_responsible(self, lot) -> str | None:
        if lot is None or self.db is None:
            return None
        try:
            item = storage.of(self.db).work.get(int(lot))
        except (TypeError, ValueError):
            return None
        packages = storage.of(self.db).packages
        ident = (item or {}).get("package_id") or (item or {}).get("package_parent")
        seen = set()
        while ident and ident not in seen and len(seen) < 16:
            seen.add(ident)
            package = packages.get(ident) or {}
            if normalize_human(package.get("responsible")):
                return package["responsible"]
            ident = package.get("parent")
        return None

    def host_responsible(self, host) -> str | None:
        if not host or not self.cfg.canon:
            return None
        from . import canon as canon_mod
        if not self._canon_read:
            self._canon_read = True
            # L43 (0031) : la fiche Host du premier canon configuré qui décrit
            # l'hôte (le canon par défaut d'abord)
            self._canon = canon_mod.load_configured(self.cfg) or None
        fiche = canon_mod.find_host(self._canon or [], host)
        return fiche.responsible if fiche is not None else None

    def avatar_for(self, human: str | None, snapshot: str | None = None) -> str | None:
        """L'agent avatar de `human`, lu au canon (#7634), ou None.

        #9789 : `snapshot` est l'avatar lu au canon de la levée (alerte
        d'application). Il ne sert que si le canon de CE livreur n'en déclare
        aucun, et seulement si le registre dit l'agent admis et responsable
        de cet humain : une ligne en base ne désigne pas un destinataire
        que le registre ne reconnaît pas."""
        if not human:
            return None
        if self._avatars is None:
            try:
                self._avatars = avatars.configured(self.cfg)
            except Exception:  # noqa: BLE001 — un canon illisible ne fait pas d'avatar
                self._avatars = {}
        found = self._avatars.get(str(human))
        if found or not snapshot or self.db is None:
            return found
        row = self.agents().get(str(snapshot))
        if (row is None or row.get("responsible") != str(human)
                or not avatars.is_admitted(str(snapshot), [row])):
            return None
        return str(snapshot)

    def avatars(self) -> dict:
        """`{human: avatar}` des canons configurés (cache de la passe)."""
        if self._avatars is None:
            try:
                self._avatars = avatars.configured(self.cfg)
            except Exception:  # noqa: BLE001
                self._avatars = {}
        return self._avatars

    def app_routes(self) -> dict:
        """`{route:<app>/<route>: canaux}` du canon de CE livreur (cache)."""
        if self._app_routes is None:
            try:
                self._app_routes = app_alerts.route_channels(self.cfg)
            except Exception:  # noqa: BLE001 — un canon illisible ne déclare rien
                self._app_routes = {}
        return self._app_routes

    def route_recipient(self, alert: dict) -> str:
        """#9789 : le destinataire d'une alerte de route.

        La route que le canon de CE livreur déclare reste `route:<app>/<route>`.
        Sinon, les canaux lus à la levée de CETTE alerte (son épisode, filtré
        par `app_alerts`) entrent dans l'identité (`…#team,other`) : débit,
        résumé et registre sont alors par ensemble de canaux, et deux alertes
        levées sous deux versions du canon ne se mélangent jamais, ni en
        livraison directe ni dans un résumé (#50724, #50725, #50727)."""
        base = app_alerts.route_id(alert.get("app") or "?", alert["route"])
        if self.app_routes().get(base):
            return base
        return app_alerts.route_recipient(base, alert.get("route_channels"))

    def resolve(self, alert: dict, *, for_avatar: bool = False) -> tuple:
        """(humain, source) ; source ∈ alerte, agent, lot, hote, defaut ; (None, None).

        #2395 (canon §9, owner 18/10) : un `slo_breach` n'est **jamais** poussé
        à l'owner (`notify.default_human`), même si son type est configuré ou
        si une cible `owner` traîne dans l'alerte. Ses destinataires sont les
        rôles de `targets`, par courrier d'agent ; seul un `responsible`
        explicitement nommé peut désigner un autre humain."""
        if forces_owner(alert):
            # #789 t2 (canon §9) : une alerte qui CIBLE le propriétaire
            # escalade au propriétaire — `notify.default_human`. La cible prime
            # le `responsible` de l'agent, qui peut être un pilote.
            human = normalize_human(self.ncfg.default_human)
            if human:
                return human, "defaut"
        if alert.get("type") in (app_alerts.ALERT_TYPE,
                                 app_notices.NOTICE_TYPE) and alert.get("route"):
            # #8344/#9928 : une route d'équipe déclarée par la fiche
            # Application ; elle a sa propre limite de débit et son propre
            # registre, et jamais d'avatar.
            return self.route_recipient(alert), "route"
        if alert.get("type") == "module_deviation" and alert.get("project"):
            # A project procedure finding belongs to the lot, even when its
            # assignee (or their host/responsible human) belongs elsewhere.
            # A host-scoped finding (`dev` workspaces control, no project)
            # takes the generic route below: the responsible of its agent,
            # then of its host, then the default human.
            for source, value in (("lot", self.lot_responsible(alert.get("lot"))),
                                  ("defaut", self.ncfg.default_human)):
                human = normalize_human(value)
                if human:
                    return human, source
            return None, None
        agent = alert.get("agent")
        steps = (
            ("alerte", lambda: alert.get("responsible")),
            ("agent", lambda: self.agent_responsible(agent)),
            ("lot", lambda: self.lot_responsible(alert.get("lot"))),
            ("hote", lambda: self.host_responsible(
                alert.get("host") or (self.agents().get(agent) or {}).get("host")
                if agent else alert.get("host"))),
            ("defaut", lambda: self.ncfg.default_human),
        )
        for source, value in steps:
            human = normalize_human(value())
            if human:
                if (alert.get("type") == "slo_breach" and not for_avatar
                        and human == normalize_human(self.ncfg.default_human)):
                    # #2395 : même explicitement configuré, un dépassement de
                    # délai ne part pas sur le bureau de l'owner.
                    return None, None
                return human, source
        return None, None


# --------------------------------------------------------------------------
# état persistant
# --------------------------------------------------------------------------

def state_path(cfg: Config) -> str:
    return os.path.join(cfg.state_dir, "notify", "state.json")


def liveness_path(cfg: Config) -> str:
    """#9677 : la preuve de vie du SEUL processus de service (pas l'état de
    livraison, que les passages `--once` écrivent aussi)."""
    return os.path.join(cfg.state_dir, "notify", "liveness.json")


# --------------------------------------------------------------------------
# #9677 : hold de maintenance — aucune écriture au schéma tant qu'il est posé
# --------------------------------------------------------------------------

#: #9677 : chemin du hold de maintenance, par `--hold-file` ou cet environnement.
HOLD_ENV = "AMEESH_NOTIFY_HOLD_FILE"
#: #9994 : mode strict, opt-in, pour les déploiements qui projettent leur
#: propre gel d'écriture audité (`--hold-strict` ou cet environnement).
HOLD_STRICT_ENV = "AMEESH_NOTIFY_HOLD_STRICT"
_HOLD_STRICT_TRUE = ("1", "true", "yes", "on")
#: un hold plus gros qu'un document de configuration n'est pas lu : tenu.
_HOLD_MAX_BYTES = 64 * 1024
#: #9994 : le gel est relu environ une fois par seconde pendant une passe.
HOLD_POLL_S = 1.0
#: #9994 : une passe longue rafraîchit sa preuve de vie sans attendre la fin.
LIVENESS_REFRESH_S = 15.0


def hold_path(args=None) -> str | None:
    """Le chemin du hold : l'option prime, sinon `AMEESH_NOTIFY_HOLD_FILE`.

    Une valeur vide (option explicite ou environnement) désactive le hold.
    """
    raw = getattr(args, "hold_file", None) if args is not None else None
    if raw is None:
        raw = os.environ.get(HOLD_ENV)
    raw = str(raw or "").strip()
    return raw or None


def hold_strict(args=None) -> bool:
    """#9994 : le contrat strict est-il demandé ?

    L'option `--hold-strict` prime ; sinon `AMEESH_NOTIFY_HOLD_STRICT`
    (`1`, `true`, `yes`, `on`). Le mode historique reste le défaut.
    """
    raw = getattr(args, "hold_strict", None) if args is not None else None
    if raw is not None:
        return bool(raw)
    return str(os.environ.get(HOLD_STRICT_ENV, "")).strip().lower() in _HOLD_STRICT_TRUE


def _hold_detail(data: dict) -> str:
    """Le motif lisible d'un hold JSON, sur une ligne et borné."""
    parts = []
    for key in ("reason", "actor"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            parts.append("%s: %s" % (key, _clean(value, 120)))
    return "; ".join(parts)


def _hold_instant(value) -> bool:
    """#9994 : `changed_at` parsable — ISO 8601 (`Z` admis) ou epoch fini."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


def _hold_thaw_valid(data: dict) -> bool:
    """#9994 : en mode strict, un thaw ne lève qu'avec son audit complet :
    `frozen` booléen faux, `actor` et `reason` non vides, `changed_at`
    parsable. Le gel lui-même n'exige pas ces champs : geler échoue fermé."""
    return (data.get("frozen") is False
            and isinstance(data.get("actor"), str) and bool(data["actor"].strip())
            and isinstance(data.get("reason"), str) and bool(data["reason"].strip())
            and _hold_instant(data.get("changed_at")))


def read_hold(path: str | None, *, strict: bool = False) -> tuple[bool, str]:
    """Le hold est-il posé ? (tenu, motif lisible).

    Mode historique (défaut) : fichier absent = pas de hold (le geste de levée
    est de le retirer). Fichier vide, texte, JSON avec `frozen: true` = tenu.
    Un JSON `{"frozen": false}`, le format d'un gel d'écriture externe, lève le
    hold sans retirer le fichier.

    #9994, mode `strict` (opt-in) : un fichier configuré mais absent tient la
    livraison ; un thaw ne lève que s'il porte son audit (`frozen` booléen
    faux, `actor` et `reason` non vides, `changed_at` parsable). Un gel
    (`frozen: true`) n'exige pas ces champs : il tient de toute façon.

    Dans les deux modes, un fichier illisible, trop gros ou invalide est tenu :
    un gel d'écriture échoue fermé, jamais ouvert par une lecture ratée. Le
    motif ne contient ni secret ni contenu brut : seuls `reason` et `actor`
    d'un objet JSON sont repris.
    """
    if not path:
        return False, ""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        if strict:
            return True, "strict hold: configured hold file is missing"
        return False, ""
    except OSError as exc:
        return True, "unreadable hold file (%s)" % type(exc).__name__
    # Un FIFO ou un périphérique au chemin ferait bloquer ou lire à l'infini :
    # seul un fichier ordinaire porte un hold. Un lien vers un fichier
    # ordinaire (montage ConfigMap) est suivi par `stat`.
    if not stat.S_ISREG(info.st_mode):
        return True, "hold path is not a regular file"
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_HOLD_MAX_BYTES + 1)
    except FileNotFoundError:
        if strict:
            return True, "strict hold: configured hold file is missing"
        return False, ""
    except OSError as exc:
        return True, "unreadable hold file (%s)" % type(exc).__name__
    if len(raw) > _HOLD_MAX_BYTES:
        return True, "hold file too large"
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return True, ""
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return True, "invalid hold file (held, fail closed)"
        if not isinstance(data, dict):
            return True, "invalid hold file (held, fail closed)"
        frozen = data.get("frozen")
        if not isinstance(frozen, bool):
            return True, "hold file without a boolean `frozen` (held, fail closed)"
        if not frozen:
            if strict and not _hold_thaw_valid(data):
                return True, ("strict hold: incomplete thaw (actor, reason and "
                              "a parseable changed_at are required)")
            return False, ""
        return True, _hold_detail(data)
    return True, _clean(text.splitlines()[0], 160)


def hold_log(verb: str, path: str, detail: str = "") -> str:
    """La ligne de journal d'une transition de hold (posé, levé)."""
    line = "maintenance hold %s (%s)" % (verb, path)
    if detail:
        line += ": " + detail
    if verb == "set":
        line += " — no schema write until it is lifted"
    else:
        line += " — delivery resumes"
    return line


class HoldWatch:
    """#9994 : détecte un gel PENDANT une passe longue.

    Le hold était lu une fois avant la passe : un gel apparu ensuite n'était
    vu qu'au tour suivant, après la fin de la partie partagée. Ce guetteur
    relit le fichier dans un fil, au plus une fois par seconde ; au premier
    gel il publie aussitôt la preuve de vie `held` / `quiescent: false` puis
    se tait. Le service, lui, coupe les nouvelles livraisons et écritures aux
    points de passage (`Notifier._effects_open`), rend le bail, puis republie
    `held` / `quiescent: true` : la quiescence n'est annoncée qu'après le
    règlement. `reset()` réarme le guetteur après un thaw valide.

    Un `--once` et un `--dry-run` ne publient pas de preuve de vie (`cfg`
    nul) mais gardent la détection.
    """

    def __init__(self, path: str | None, *, strict: bool = False, cfg=None,
                 since: float | None = None, log=None, poll_s: float | None = None,
                 refresh_s: float | None = None):
        self.path = path
        self.strict = bool(strict)
        self.cfg = cfg
        self.since = time.time() if since is None else float(since)
        self.log = log or (lambda text: None)
        self.poll_s = max(0.05, float(HOLD_POLL_S if poll_s is None else poll_s))
        self.refresh_s = max(self.poll_s, float(
            LIVENESS_REFRESH_S if refresh_s is None else refresh_s))
        self._stop = threading.Event()
        self._hit = threading.Event()
        self._detail = ""
        self._thread: threading.Thread | None = None
        #: sérialise la publication du gel et du règlement, et empêche qu'un
        #: `trip` tardif réécrive `quiescent: false` après le règlement.
        self._lock = threading.Lock()
        self._settled = False

    # -- lecture ---------------------------------------------------------------
    def tripped(self) -> bool:
        """Le gel a-t-il été vu PENDANT la passe ?

        #10050 : la preuve `held` est publiée avant que `_hit` ne soit posé,
        mais les deux transitions se font sous `_lock`. Un lecteur qui a vu
        la preuve (fichier de vie) doit donc obtenir `True` : il attend la
        fin de la transition au lieu de lire un `False` transitoire entre la
        publication et le drapeau. Sans cela, une passe qui venait de voir le
        gel publié pouvait encore écrire l'état local ou lancer sa partie
        partagée (`cmd_notify`, #9994).
        """
        with self._lock:
            return self._hit.is_set()

    def detail(self) -> str:
        return self._detail

    def _read(self) -> tuple[bool, str]:
        return read_hold(self.path, strict=self.strict)

    # -- publication -----------------------------------------------------------
    def publish(self, state: str, *, quiescent) -> None:
        """Publie la preuve de vie du service (aucune pour `--once`/à blanc)."""
        if self.cfg is None:
            return
        write_liveness(self.cfg, state, hold_file=self.path,
                       hold_reason=self._detail, since=self.since,
                       quiescent=quiescent, log=self.log)

    def publish_running(self) -> None:
        """Publie `running`, sauf si un gel a été vu entre-temps.

        Même verrou que `trip` : la preuve de vie ne peut pas repasser à
        `running` après la publication d'un `held` (une passe longue ne doit
        pas effacer le gel qu'elle vient de voir).
        """
        with self._lock:
            if self._hit.is_set() or self._settled:
                return
            self.publish("running", quiescent=True)

    def trip(self, detail: str = "") -> None:
        """Le gel est là : une seule transition, la plus prompte possible.

        La preuve de vie est publiée AVANT que `tripped()` ne devienne vrai :
        un lecteur qui voit le gel peut déjà lire `quiescent: false`, jamais
        l'ancien `running`. Un trip tardif après le règlement ne réécrit pas
        `quiescent: false` : le service a déjà annoncé sa quiescence.
        """
        with self._lock:
            if self._hit.is_set():
                return
            self._detail = detail
            if not self._settled:
                self.publish("held", quiescent=False)
            self._hit.set()

    def pending(self, detail: str = "") -> None:
        """Le gel tient, mais le bail/verrou n'est pas encore rendu.

        #9994 B2 : publie `held` / `quiescent: false` sans marquer le
        règlement. `settle()` ne viendra qu'une fois la libération prouvée
        (rendu réussi) ou le bail expiré ; d'ici là, la preuve ne doit pas
        annoncer une quiescence qui n'est pas établie.
        """
        with self._lock:
            if detail:
                self._detail = detail
            self.publish("held", quiescent=False)

    def settle(self, detail: str | None = None) -> None:
        """Le bail/verrou est rendu : la quiescence peut être annoncée.

        Appelé même quand le fil n'a pas encore vu le gel (fichier déjà posé
        au démarrage) : c'est le service qui fait foi sur son propre
        règlement, et le fil ne pourra plus publier un `held` non réglé.
        """
        with self._lock:
            if detail is not None:
                self._detail = detail
            self._settled = True
            self.publish("held", quiescent=True)

    # -- fil -------------------------------------------------------------------
    def _run(self, stop: threading.Event) -> None:
        last_refresh = time.monotonic()
        while not stop.wait(self.poll_s):
            held, detail = self._read()
            if held:
                self.trip(detail)
                return
            # Une passe longue ne doit pas ressembler à un service mort : la
            # preuve de vie est rafraîchie, sans écrire à chaque seconde.
            if time.monotonic() - last_refresh >= self.refresh_s:
                last_refresh = time.monotonic()
                self.publish_running()

    def start(self) -> None:
        if not self.path or self._thread is not None:
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop,),
                                        daemon=True, name="notify-hold-watch")
        self._thread.start()

    def ensure_started(self) -> None:
        self.start()

    def reset(self) -> None:
        """Réarme après un thaw valide : le prochain gel doit être vu."""
        with self._lock:
            self._stop.set()
            self._hit.clear()
            self._detail = ""
            self._settled = False
            self._thread = None
        self.start()

    def close(self) -> None:
        self._stop.set()
        self._thread = None


def empty_state() -> dict:
    return {"schema": STATE_SCHEMA, "active": {}, "resolved": {}, "rate": {},
            "summary": {}, "last_summary": {}, "briefs": {}, "notified": {},
            #: #9928 : avis one-shot en cours de livraison, par identifiant de
            #: ligne `app_notices` (jamais dans `active` : aucun état ouvert)
            "notices": {},
            #: #3536 : replis de canal déjà envoyés (une fois par alert_id)
            "fallback": {},
            #: #3761 : verdicts de porte des avis, relus seulement quand le
            #: gel, la cible, les jalons ou le canon changent
            "gates": {},
            #: #5912 : épisodes de capacité réservée déjà journalisés
            "capacity_journal": {},
            #: #10762 : alertes levées déjà journalisées hors livraison
            #: humaine (`active`) et capacité (`capacity_journal`)
            "alert_journal": {},
            #: #10847 : intentions durables de clôture des lots de suivi
            #: `auth_blocked` (lot → alerte de résolution), reprises après
            #: échec ou interruption sans rejouer `alert.resolved`
            "auth_blocked_closures": {},
            #: #10847 : épisodes `auth_blocked` dont le rattachement au lot
            #: n'a pas encore abouti (clé → alerte, lot, résolu), pour
            #: reprendre même après disparition de l'alerte courante
            "auth_blocked_pending": {},
            #: #11618 : intentions durables de clôture des lots `tmp_unowned`
            #: (source ou lot → alerte), reprises après échec ou interruption
            #: même si l'épisode résolu n'a pas de lot lié.
            "tmp_unowned_closures": {},
            #: #7572 B1 : remises à zéro déjà re-briefées après leur passage
            #: (clé de brief → échéance), pour ne pas rouvrir l'épisode à
            #: chaque passe tant que la pause dure.
            "reset_rebriefed": {},
            #: #7749 : avatars sans destinataire vivant déjà journalisés pour
            #: un brief (clé de brief → raison), pour un seul repli par
            #: épisode et non un journal à chaque passe.
            "avatar_brief_fallback": {},
            #: #8391 : avis de pose d'une pause opérateur datée déjà déposés,
            #: un par hôte et par épisode (hôte → pose, jusqu'à, agents).
            "pause_notices": {},
            #: #8431 : hôtes dont l'avis de pose n'a pas trouvé de pilote, déjà
            #: journalisés pour l'épisode (hôte → instant du journal).
            "pause_notices_unrouted": {},
            #: #9914 : épisodes de niveau disque tenus au-delà de l'historique
            #: de tendance (hôte → {volume : {used, free}}).
            "disk_episodes": {},
            #: #10102 : dernier signal « ton avatar a besoin de toi » par
            #: humain (humain → instant), pour un signal au plus par fenêtre.
            "avatar_signals": {},
            #: #11665 : enveloppes `decision` déjà acceptées par un canal
            #: (`<canal>|<envelope_id>` → instant), une par état de décision
            "decision_feed": {},
            #: #11711 : enveloppes `delegation` déjà acceptées par un canal
            #: (`<canal>|<alert_id>` → instant), une par signature déléguée
            "delegation_feed": {},
            #: #11865 : enveloppes `mandate-state` déjà acceptées par un canal
            #: (`<canal>|<alert_id>` → instant), une par état effectif
            "mandate_state_feed": {}}


#: #3576 : le document d'envoi et son bail d'exécution sont partagés en base
#: (`notify_state`), pour que la passe `alerts` change d'hôte sans re-pousser.
#: #3913 : le bail ne vaut plus 10 min. Il est RENOUVELÉ pendant la passe
#: (`_StateRenewal`) : une passe tuée (redémarrage de la base, SIGKILL, timeout
#: de l'unité) ne laisse donc pas un bail orphelin plus longtemps que cette
#: durée. Avec la cadence de la minuterie de rôle (30 s), la reprise arrive en
#: ~2 min, très en dessous de `notify_gap.ALIVE_S` (600 s) : un incident de
#: cette forme ne lève plus `notify_undeliverable`, et le témoin de #3007 n'est
#: plus confondu avec une panne de 10 min. Le plafond du renouvellement est le
#: `TimeoutStartSec=10min` de l'unité de rôle (`role_timers.render_service`) :
#: la passe s'arrête d'elle-même avant.
STATE_SCOPE = "alerts"
#: #11665 : durée de vie d'une marque du registre `decision_feed` (le hub
#: déduplique par identifiant d'enveloppe au-delà)
DECISION_FEED_LEDGER_S = 30 * 86400.0
#: #11711 : fenêtre des signatures déléguées publiées à l'owner
DELEGATION_FEED_WINDOW_S = 7 * 86400.0
STATE_LEASE_S = 90.0

#: #7634 : délai laissé à l'avatar d'un humain pour lire son courrier avant
#: que la route directe (canaux de l'humain) ne reprenne, avec journal.
AVATAR_FALLBACK_S = 15 * 60.0
#: #10102 : le signal court « ton avatar a besoin de toi » ne part plus au
#: dépôt ; seulement quand le courrier reste non lu après ce délai. Un avatar
#: qui lit dans les 5 minutes ne fait jamais sonner son humain.
AVATAR_SIGNAL_S = 5 * 60.0
#: #10102 : au plus un signal par humain dans cette fenêtre ; il compte les
#: alertes en attente et nomme leurs types (jamais leur contenu).
AVATAR_SIGNAL_WINDOW_S = 60 * 60.0
#: #11277 : un dépôt passif (`_avatar_passive`) est lu au tour suivant de
#: l'avatar, sans réveil ni signal court ; la route directe ne reprend que
#: s'il reste non lu après ce délai (celui de la relance des briefs).
AVATAR_INFO_FALLBACK_S = 6 * 3600.0
#: #11277 (voie (c), mesh-design 28/12 05:19) : constats d'état sans geste
#: ni décision de l'avatar (le pilote découpe, réaffecte ou libère) ; ils ne
#: réveillent pas sa session.
AVATAR_INFO_TYPES = ("idle_capacity", "plan_underused", "host_underused",
                     "backlog_empty", "roadmap_exhausted")
#: intervalle de renouvellement : trois occasions avant l'expiration
STATE_RENEW_S = STATE_LEASE_S / 3.0
#: attente maximale du fil de renouvellement au rendu du bail
STATE_RENEW_STOP_S = 2.0


def _state_from_document(data) -> dict | None:
    """Valide un document `ameesh-notify-state/1` ; None s'il n'en est pas un."""
    if not isinstance(data, dict) or data.get("schema") != STATE_SCHEMA:
        return None
    state = empty_state()
    state.update({k: v for k, v in data.items() if k in state and isinstance(v, dict)})
    return state


def load_state(path: str, log=None, *, move_aside: bool = True) -> dict:
    """L'état d'envoi ; absent = vide. Illisible : mis de côté (journalisé),
    on repart vide — au pire une alerte en cours est renvoyée une fois.
    `move_aside=False` (`--dry-run`) : rien n'est déplacé."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        state = _state_from_document(data)
        if state is None:
            raise ValueError("unexpected schema")
    except FileNotFoundError:
        return empty_state()
    except (OSError, ValueError) as exc:
        aside = "%s.illisible-%d" % (path, int(time.time()))
        try:
            if not move_aside:
                raise OSError
            os.replace(path, aside)
        except OSError:
            aside = "(not moved)"
        if log:
            log("unreadable delivery state (%s): set aside as %s, starting from an empty "
                "state" % (exc, aside))
        return empty_state()
    return state


def _write_json(path: str, data: dict) -> None:
    """Écrit un document JSON en 0600, atomiquement (tmp + replace)."""
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def save_state(path: str, state: dict) -> None:
    _write_json(path, state)


#: Un jeton par processus : un PID recyclé après un redémarrage ne reprend
#: jamais le bail de son incarnation précédente (l'epoch, lui, ne recule pas).
_STATE_RUN = os.urandom(4).hex()


def state_owner(cfg: Config) -> str:
    """Identité du processus sur le bail d'état : hôte, PID et jeton de run.

    Une relève change d'hôte, donc d'owner ; le jeton empêche un PID recyclé
    de se faire passer pour l'ancien détenteur.
    """
    host = str(getattr(cfg, "host", None) or "?").strip() or "?"
    return "%s:%d:%s" % (host, os.getpid(), _STATE_RUN)


def read_liveness(cfg: Config) -> dict | None:
    """#9677 : le document de vivacité du service, None s'il manque/invalide.

    Ce document est distinct de `state.json` : l'état de livraison est écrit
    aussi par les passages `--once`, il ne prouve donc pas qu'un service
    tourne.
    """
    try:
        with open(liveness_path(cfg), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != PROBE_SCHEMA:
        return None
    if data.get("state") not in ("running", "held"):
        return None
    return data


#: #9994 : le guetteur et la boucle écrivent tous deux la preuve de vie ; le
#: fichier temporaire de `_write_json` est unique par PID, pas par fil.
_LIVENESS_WRITE_LOCK = threading.Lock()


def write_liveness(cfg: Config, state: str, *, hold_file: str | None = None,
                   hold_reason: str = "", since: float | None = None,
                   now: float | None = None, quiescent: bool | None = None,
                   log=None) -> bool:
    """#9677 : la preuve de vie du SEUL service de longue durée.

    Un `--once` ne l'écrit pas : un passage récent ne doit pas faire croire
    qu'un service tourne. Elle porte le PID, l'hôte et le jeton de run, pour
    que la sonde distingue un service vivant d'un processus mort laissé
    frais. #9994 : `quiescent` dit, sous hold, si le bail/verrou est rendu
    (`true`) ou si le règlement est encore en cours (`false`) — la sonde ne
    signale la quiescence qu'une fois le service arrêté proprement. Un état
    `running` est quiescent par construction. Best-effort : un état illisible
    est journalisé, jamais fatal au passage (le service a d'autres preuves à
    produire).
    """
    now = time.time() if now is None else float(now)
    quiet = (state == "running") if quiescent is None else bool(quiescent)
    doc = {"schema": PROBE_SCHEMA, "state": state,
           "pid": os.getpid(),
           "host": str(getattr(cfg, "host", None) or ""),
           "run": _STATE_RUN,
           "since": float(now if since is None else since),
           "updated_at": now,
           "hold": hold_file, "hold_reason": hold_reason,
           "quiescent": quiet}
    try:
        with _LIVENESS_WRITE_LOCK:
            _write_json(liveness_path(cfg), doc)
    except OSError as exc:
        if log:
            log("liveness state unwritable (%s): the probe may report dead" % exc)
        return False
    return True


def load_shared_state(db) -> dict | None:
    """#3576 : le document partagé de la passe alerts, None tant qu'il n'est
    pas amorcé (premier détenteur depuis la migration)."""
    return _state_from_document(storage.of(db).notify_liveness.read_state(STATE_SCOPE))


def save_shared_state(db, state: dict, *, owner: str, epoch: int) -> bool:
    """Écrit le document sous le bail vivant `(owner, epoch)` ; False s'il a
    été perdu ou a expiré (le détenteur ne doit alors plus livrer)."""
    return storage.of(db).notify_liveness.save_state(
        STATE_SCOPE, state, owner=owner, epoch=epoch)


def _local_entry_owned(entry, host) -> bool:
    """Une entrée de console appartient-elle à cet hôte ?

    Les `LOCAL_TYPES` naissent de la console d'UN hôte (`pgbouncer_local`
    pose `alert.host`) : le document partagé en porte plusieurs, et un hôte
    ne doit ni résoudre ni fusionner celle d'un autre (#3576, relecture cx1).
    """
    alert = (entry or {}).get("alert") or {}
    return (alert.get("type") in LOCAL_TYPES
            and str(alert.get("host") or "") == str(host or ""))


def _summary_key_host(key) -> str | None:
    """L'hôte d'une clé d'alerte (`key_of` est une liste JSON), ou None."""
    try:
        parsed = json.loads(key)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, list) or len(parsed) < 3:
        return None
    return str(parsed[2] or "")


def _merge_local_state(local: dict, shared: dict, host, *,
                       removed=()) -> None:
    """Reporte dans l'état partagé ce que seul le passage local a produit.

    `run_local_pass` tourne avant la base (#532) : ses alertes de console
    (`LOCAL_TYPES`) et son registre ne peuvent pas venir du document partagé.
    Seules les entrées de CET hôte traversent : une entrée de console d'un
    autre hôte reste à lui. Une résolution locale retire la clé de `active` du
    document partagé, sinon elle y reste et le passage suivant la re-résout à
    chaque tick (relecture cx1). `removed` porte les clés que le passage local
    a retirées même quand `_resolved` n'écrit rien (acknowledged, notifiee,
    sans_canal, type retiré) : sans elles, la clé resterait active dans le
    partagé et une ligne resolved repartirait à chaque tick (relecture dev4).
    Tout le reste est remplacé par l'état partagé — c'est la règle du
    dédoublonnage entre hôtes.
    """
    owned_keys = set()
    for key, entry in (local.get("active") or {}).items():
        if _local_entry_owned(entry, host):
            shared["active"][key] = entry
            owned_keys.add(key)
    for key, entry in (local.get("resolved") or {}).items():
        if _local_entry_owned(entry, host):
            shared["active"].pop(key, None)
            shared["resolved"][key] = entry
            owned_keys.add(key)
    for identity, sent_ts in (local.get("notified") or {}).items():
        shared["notified"][identity] = max(
            float(sent_ts), float(shared["notified"].get(identity, 0.0)))
    for human, stamps in (local.get("rate") or {}).items():
        known = {float(stamp) for stamp in shared["rate"].get(human) or ()}
        shared["rate"][human] = list(shared["rate"].get(human) or ()) + [
            stamp for stamp in stamps if float(stamp) not in known]
    for human, bucket in (local.get("summary") or {}).items():
        if not isinstance(bucket, dict):
            continue
        for event in ("raised", "resolved"):
            members = bucket.get(event)
            if not isinstance(members, dict):
                continue
            for identity, member in members.items():
                if not isinstance(member, dict) or member.get("type") not in LOCAL_TYPES:
                    continue
                if member.get("key") not in owned_keys \
                        and _summary_key_host(member.get("key")) != str(host or ""):
                    continue
                target = shared["summary"].get(human)
                if not isinstance(target, dict):
                    target = shared["summary"][human] = {}
                target.setdefault(event, {})[identity] = member
    for key in removed or ():
        shared["active"].pop(key, None)


class _StateRenewal:
    """Renouvelle le bail d'état partagé pendant une passe qui dure (#3913).

    Une connexion à part : la passe tient la sienne, et une transaction longue
    du passage ne retarde pas le renouvellement. Un échec réseau n'arrête pas
    le fil (la base peut revenir avant l'expiration) ; un refus du bail
    (`False`) le marque perdu. Une **échéance monotone locale**, fixée à la
    prise et prolongée seulement par un renouvellement réussi, dit au passage
    qu'il ne doit plus rien pousser même quand la base ne répond plus
    (`expired`, lu par `Notifier._delivery_open`) : un fil bloqué ou une base
    injoignable ne laisse pas livrer au-delà de la TTL. La borne initiale est
    ancrée **avant** l'appel d'acquisition (`acquired_at`), pas après son
    retour : un aller-retour lent ou une pause du processus entre la prise
    serveur et la construction ne peut pas prolonger le droit local au-delà de
    la TTL du serveur (relecture cx1).
    """

    def __init__(self, cfg: Config, owner: str, epoch: int, *,
                 ttl: float, interval: float, log=None,
                 acquired_at: float | None = None):
        self.cfg, self.owner, self.epoch = cfg, owner, int(epoch)
        self.ttl, self.interval = float(ttl), max(0.01, float(interval))
        self.log = log or (lambda text: None)
        self.lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._warned = False
        #: échéance LOCALE : ancrée avant l'acquisition, avancée ensuite par
        #: chaque renouvellement réussi seulement. Un appelant sans ancre
        #: (tests unitaires) part de l'instant courant.
        anchor = time.monotonic() if acquired_at is None else float(acquired_at)
        self._deadline = anchor + self.ttl

    def expired(self) -> bool:
        """Le bail ne couvre plus cette passe (perdu, ou échéance locale) ?"""
        return self.lost or time.monotonic() >= self._deadline

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="notify-state-lease")
        self._thread.start()

    def _run(self) -> None:
        conn = None
        try:
            while not self._stop.wait(self.interval):
                try:
                    if conn is None:
                        conn = db_mod.connect(self.cfg)
                    migrations.require_compatible_writer(conn)
                    # L'échéance locale démarre AVANT l'appel : l'heure de la
                    # base est postérieure au départ, donc la marge est du bon
                    # côté (on ne dépasse jamais le bail du serveur).
                    started = time.monotonic()
                    ok = storage.of(conn).notify_liveness.renew_state(
                        STATE_SCOPE, self.owner, self.epoch, self.ttl)
                except Exception as exc:  # noqa: BLE001 — le fil ne tombe pas
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if not self._warned:
                        self._warned = True
                        self.log("shared delivery state lease not renewed (%s): "
                                 "retrying" % exc)
                    continue
                self._warned = False
                if not ok:
                    self.lost = True
                    return
                self._deadline = started + self.ttl
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=STATE_RENEW_STOP_S)


class StateLease:
    """Le bail d'état partagé et son renouvellement (#3913).

    Il se lit comme l'ancien couple ``(owner, epoch)`` : ``lease[0]``,
    ``lease[1]``, l'itération et l'unpacking restent ceux d'avant.
    """

    __slots__ = ("owner", "epoch", "renewal")

    def __init__(self, owner: str, epoch: int, renewal=None):
        self.owner, self.epoch, self.renewal = str(owner), int(epoch), renewal

    def __iter__(self):
        return iter((self.owner, self.epoch))

    def __getitem__(self, index: int):
        return (self.owner, self.epoch)[index]

    def expired(self) -> bool:
        """Le bail ne couvre plus cette passe (#3913 B1)."""
        return self.renewal is not None and self.renewal.expired()

    def stop(self) -> None:
        if self.renewal is not None:
            self.renewal.stop()


def _pid_alive(pid: int) -> bool:
    """Ce PID existe-t-il sur CET hôte ? (0 et négatifs : jamais)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return True
    return True


#: #9677 : au-delà, la sonde locale dit « mort ». Même seuil que
#: `notify_gap.ALIVE_S` : vingt passages manqués au rythme de 30 s.
PROBE_STALE_S = 600.0
PROBE_SCHEMA = "ameesh-notify-liveness/1"


def probe(cfg: Config, *, now: float | None = None,
          stale_s: float = PROBE_STALE_S) -> dict:
    """#9677 : l'état de la sonde de vivacité, sans base ni écriture.

    La sonde lit la preuve de vie du service (`liveness.json`), pas l'état de
    livraison : elle porte le PID, l'hôte et le jeton de run, et un fichier
    frais dont le PID est mort vaut `dead`. `running` (le service passe),
    `held` (il est tenu par un hold) et `dead` (aucune preuve fraîche, ou
    processus disparu) sont donc distincts ; un `--once` récent ne fait pas
    croire qu'un service tourne. #9994 : sous `held`, `quiescent` vaut `false`
    tant que le bail/verrou n'est pas rendu (service vivant, règlement en
    cours) et `true` une fois le service arrêté proprement.
    """
    now = time.time() if now is None else float(now)
    path = liveness_path(cfg)
    try:
        age = max(0.0, now - os.stat(path).st_mtime)
    except OSError:
        age = None
    doc = read_liveness(cfg)
    quiescent = None if doc is None else doc.get("quiescent")
    if not isinstance(quiescent, bool):
        quiescent = None
    state = "dead"
    if doc is not None and age is not None and age <= float(stale_s):
        pid = doc.get("pid")
        host = str(doc.get("host") or "")
        own_host = str(getattr(cfg, "host", None) or "")
        # Le PID n'est jugeable que sur son hôte : un état partagé lu d'un
        # autre hôte garde la preuve par fraîcheur seule.
        alive = (True if host and own_host and host != own_host
                 else type(pid) is int and _pid_alive(pid))
        if alive:
            state = doc["state"]
    return {"schema": PROBE_SCHEMA, "state": state,
            "age_s": None if age is None else round(age, 3),
            "stale_s": float(stale_s),
            "path": path,
            "pid": None if doc is None else doc.get("pid"),
            "host": None if doc is None else doc.get("host"),
            "hold": None if doc is None else doc.get("hold"),
            "hold_reason": "" if doc is None else str(doc.get("hold_reason") or ""),
            "quiescent": quiescent}


def probe_interval(cfg: Config, args) -> float:
    """#9677 : l'intervalle effectif du service, pour borner la sonde.

    Même précédence que `_interval` : l'option, puis `notify.interval`, puis
    `AMEESH_NOTIFY_INTERVAL`, puis le défaut. Une valeur invalide ne rend pas
    la sonde muette : elle retombe sur le défaut.
    """
    raw = getattr(args, "interval", None)
    if raw is None:
        notify_cfg = getattr(cfg, "notify", None)
        if isinstance(notify_cfg, dict):
            raw = notify_cfg.get("interval")
    if raw is None:
        raw = os.environ.get("AMEESH_NOTIFY_INTERVAL")
    try:
        return max(0.05, float(raw))
    except (TypeError, ValueError):
        return max(0.05, float(DEFAULT_INTERVAL_S))


def cmd_probe(cfg: Config, args) -> int:
    """#9677 : `ameesh notify --probe` — lecture seule, code 0 si vivant."""
    interval = probe_interval(cfg, args)
    result = probe(cfg, stale_s=max(PROBE_STALE_S, 4.0 * interval))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        line = result["state"]
        if result["age_s"] is None:
            line += " (no liveness state at %s)" % result["path"]
        else:
            line += " (last pass %ds ago" % int(result["age_s"])
            if result["state"] == "held" and result.get("hold_reason"):
                line += "; %s" % result["hold_reason"]
            if result["state"] == "held" and result.get("quiescent") is False:
                line += "; settlement in progress"
            elif result["state"] == "held" and result.get("quiescent") is True:
                line += "; quiescent"
            line += ")"
        print(line)
    return 0 if result["state"] != "dead" else 1


def reclaim_dead_local_state(db, cfg: Config, *, log=None) -> dict | None:
    """Rend un bail d'état laissé par un processus MORT de cet hôte (#3913).

    L'owner porte ``hôte:PID:jeton`` (`state_owner`) : un autre hôte ne peut
    pas juger ce PID, mais le même hôte le voit dans son espace de PIDs. Un
    PID recyclé par un processus vivant ne fait qu'attendre la TTL (jamais un
    vol), et le jeton de run empêche un nouveau processus de reprendre le bail
    d'une incarnation précédente. Le rendu est un CAS sur ``(owner, epoch)`` :
    si le bail a bougé, rien n'est rendu.
    """
    try:
        row = storage.of(db).notify_liveness.state_lease(STATE_SCOPE)
    except Exception:  # noqa: BLE001 — pas de lecture, pas de reprise
        return None
    if not row or not row.get("owner"):
        return None
    owner = str(row["owner"])
    host, _, rest = owner.partition(":")
    pid_text, _, _token = rest.partition(":")
    if host != str(getattr(cfg, "host", "") or ""):
        return None
    try:
        pid = int(pid_text)
    except (TypeError, ValueError):
        return None
    if _pid_alive(pid):
        return None
    try:
        released = storage.of(db).notify_liveness.release_state(
            STATE_SCOPE, owner, int(row["epoch"]))
    except (db_mod.DbError, TypeError, ValueError):
        return None
    if not released:
        return None
    if log:
        log("shared delivery state lease taken back from a dead local process "
            "(%s)" % owner)
    return row


def release_shared_state(db, lease, *, cfg: Config | None = None,
                         log=None) -> bool:
    """Rend le bail ; True seulement quand le serveur a répondu (#9994 B2).

    #3913 : le rendu de la boucle `main` passait par la connexion qui venait
    de tomber (redémarrage de la base) ; l'échec était avalé et le bail restait
    orphelin jusqu'à son expiration. Une connexion NEUVE, ouverte seulement
    pour ce geste, rend le bail tout de suite quand la base est revenue.

    #9994 B1 : le booléen est une **preuve serveur**, pas le succès de cette
    tentative. `release_state` rend `False` quand le bail n'est plus le nôtre
    (déjà rendu, ou perdu au profit d'un autre epoch) : le serveur a répondu,
    on ne le tient plus, donc la libération est acquise. `False` est réservé à
    l'absence de réponse — exception sur la connexion de la passe ET sur la
    connexion neuve — où rien ne prouve la libération.
    """
    if lease is None:
        return True
    stop = getattr(lease, "stop", None)
    if stop is not None:
        stop()
    owner, epoch = lease

    def answered(conn) -> bool:
        # Un `False` de `release_state` est une réponse, pas un échec : le
        # serveur ne connaît plus ce bail à cet epoch (déjà rendu, ou
        # remplacé). Seule une exception laisse la libération non prouvée.
        storage.of(conn).notify_liveness.release_state(STATE_SCOPE, owner, epoch)
        return True

    first: Exception | None = None
    try:
        return answered(db)
    except Exception as exc:  # noqa: BLE001 — la connexion de la passe est morte
        first = exc
    if cfg is None:
        return False
    fresh = None
    try:
        fresh = db_mod.connect(cfg)
        answered(fresh)
    except Exception:  # noqa: BLE001 — la base peut être encore en redémarrage
        return False
    finally:
        if fresh is not None:
            try:
                fresh.close()
            except Exception:
                pass
    if log:
        log("shared delivery state lease released or already gone on a new "
            "connection (%s)" % first)
    return True


def release_for_hold(db, lease, *, cfg: Config | None = None, log=None):
    """#9994 B2 : rend le bail avant d'annoncer la quiescence.

    `None` seulement sur preuve serveur : `release_shared_state` a obtenu une
    réponse (bail rendu, ou bail déjà absent à cet epoch). Une base
    injoignable ne prouve rien : le bail est rendu à l'appelant pour un nouvel
    essai, sans limite. L'échéance locale n'est **pas** une preuve : elle est
    ancrée avant l'appel d'acquisition/renouvellement, donc elle précède
    l'expiration serveur, et un renouvellement appliqué côté serveur dont la
    réponse s'est perdue peut prolonger le bail sans avancer cette échéance
    (#3913, relecture cx2 #9994 B1).
    """
    if lease is None:
        return None
    if release_shared_state(db, lease, cfg=cfg, log=log):
        return None
    return lease


def enter_shared_state(db, notifier, cfg: Config, *, dry_run: bool = False,
                       log=None, lease_s: float | None = None,
                       renew_s: float | None = None
                       ) -> tuple[StateLease | None, bool]:
    """Prend le bail d'état partagé et lit le document (rendu ``(bail,
    livre)``).

    ``livre`` est faux quand un autre hôte détient le bail : ce passage se
    met en veille, sans livrer ni écrire (l'autre hôte le fait). En
    ``--dry-run``, le document est lu sans bail et rien n'est écrit.
    ``lease_s``/``renew_s`` ne servent qu'aux tests de renouvellement.
    """
    log = log or notifier.log
    ttl = STATE_LEASE_S if lease_s is None else float(lease_s)
    interval = STATE_RENEW_S if renew_s is None else float(renew_s)
    #: aucun bail périmé d'un appel antérieur ne doit autoriser la suite
    notifier.lease = None
    #: #9994 : ne pas prendre le bail (une écriture) si un gel a été vu entre
    #: le dernier point de passage et cet appel.
    watch = getattr(notifier, "hold_watch", None)
    if watch is not None and watch.tripped():
        log("maintenance hold raised before the shared state lease: standing by")
        return None, False
    if dry_run:
        shared = load_shared_state(db)
        if shared is not None:
            _merge_local_state(notifier.state, shared, getattr(cfg, "host", None),
                               removed=notifier.local_resolved_keys)
            notifier.state = shared
            notifier.local_resolved_keys.clear()
        return None, True
    owner = state_owner(cfg)
    # #3913 (relecture cx1) : l'ancre précède l'appel, pas son retour. La TTL
    # serveur commence DANS `acquire_state` ; un retour retardé ou une pause du
    # processus ne doit pas repousser l'échéance locale au-delà.
    started = time.monotonic()
    try:
        epoch = storage.of(db).notify_liveness.acquire_state(
            STATE_SCOPE, owner, ttl)
    except db_mod.DbError as exc:
        if getattr(exc, "sqlstate", None) != "42P01":
            raise
        # The migration is applied before the runners (§14), but the owner
        # channel must not fall silent on a host updated ahead of the base:
        # deliver from the local document, loudly, until `ameesh migrate`.
        log("shared delivery state table missing (migration 0487 not applied): "
            "delivering from the local state, duplicates possible until it is")
        return None, True
    if epoch is None:
        # #3913 : une passe tuée laisse `hôte:PID:jeton` ; le MÊME hôte sait
        # que ce PID n'existe plus et reprend le bail sans attendre la TTL.
        if reclaim_dead_local_state(db, cfg, log=log) is not None:
            # nouvelle tentative d'acquisition = nouvelle ancre, avant l'appel
            started = time.monotonic()
            epoch = storage.of(db).notify_liveness.acquire_state(
                STATE_SCOPE, owner, ttl)
    if epoch is None:
        log("another host holds the alerts delivery state (shared lease): "
            "standing by, nothing is delivered")
        return None, False
    lease = StateLease(owner, epoch, _StateRenewal(
        cfg, owner, epoch, ttl=ttl, interval=interval, log=log,
        acquired_at=started))
    # #3913 B1 : la passe consulte ce bail avant chaque envoi ; le retirer au
    # rendu ou sur toute sortie en erreur est aussi important que le poser.
    notifier.lease = lease
    notifier._lease_warned = False
    # #3913 : le renouvellement commence AVANT la lecture/le calcul, qui peut
    # durer : sans lui, un bail de 90 s expirerait au milieu d'une passe lente.
    lease.renewal.start()
    try:
        shared = load_shared_state(db)
        if shared is None:
            # Premier détenteur depuis la migration : son état local amorce le
            # document partagé (les autres hôtes liront celui-ci). Le passage
            # local a déjà retiré ses clés résolues de `active` ; aucun
            # tombstone n'est donc nécessaire dans le document amorcé.
            save_shared_state(db, notifier.state, owner=owner, epoch=epoch)
            notifier.local_resolved_keys.clear()
        else:
            _merge_local_state(notifier.state, shared, getattr(cfg, "host", None),
                               removed=notifier.local_resolved_keys)
            notifier.state = shared
            notifier.local_resolved_keys.clear()
    except Exception:
        # Ne pas garder un bail qu'aucune passe n'utilisera (base tombée
        # entre la prise et la lecture) : le prochain essai doit pouvoir le
        # prendre sans attendre son expiration.
        notifier.lease = None
        release_shared_state(db, lease, cfg=cfg)
        raise
    return lease, True


def leave_shared_state(db, notifier, lease, *, log=None,
                       cfg: Config | None = None) -> bool:
    """Écrit le document partagé sous le bail, puis le rend.

    False si l'écriture a été refusée (bail perdu ou expiré) : la livraison a
    eu lieu, l'état n'est plus celui du détenteur courant.
    """
    if lease is None:
        return True
    owner, epoch = lease
    log = log or notifier.log
    saved = False
    try:
        expired = getattr(lease, "expired", None)
        if expired is not None and expired():
            # #3913 B1 : ne pas écrire un document sous un bail mort — et le
            # dire, plutôt que de laisser `save_state` refuser à la fin.
            log("alerts delivery state NOT saved: the shared lease was lost or "
                "expired; the pass stopped before any new send")
            return False
        saved = save_shared_state(db, notifier.state, owner=owner, epoch=epoch)
        if not saved:
            log("alerts delivery state NOT saved: the shared lease was lost or "
                "expired; the next holder may re-push")
        return saved
    finally:
        notifier.lease = None
        release_shared_state(db, lease, cfg=cfg)


def key_of(alert: dict) -> str:
    """Clé de dédoublonnage : celle d'`ameesh alerts --follow`, en texte.

    #10847/#11618 : le `lot` de suivi rattaché à un `auth_blocked` ou à un
    `tmp_unowned` est une trace, jamais une part de l'identité de l'épisode ;
    sans cela un rattachement changerait la clé de l'alerte (et celle de son
    acquittement)."""
    if alert.get("type") in ("auth_blocked", "tmp_unowned") \
            and alert.get("lot") is not None:
        alert = {name: value for name, value in alert.items() if name != "lot"}
    key = list(exploitation.alert_key(alert))
    if alert.get("type") == "orphan_lot" and alert.get("grouped"):
        key.append(alert.get("responsible"))
    return json.dumps(key, ensure_ascii=False)


#: #3236 : les alertes de jauge datent leur fenêtre de `resets_at - window_s`.
#: Le fournisseur fait giguer `resets_at` d'une seconde entre deux relevés ;
#: `key_of` arrondit à la seconde et cette gigue créait une alerte neuve,
#: donc un brief neuf pour la même fenêtre. Le brief arrondit cette date à la
#: minute : une fenêtre de forfait dure des heures, la minute suffit à la
#: reconnaître, et deux fenêtres voisines ne se confondent pas.
BRIEF_WINDOW_BUCKET_S = 60.0


def _last_brief_ts(entry: dict) -> float:
    """#5461 : l'heure du dernier courrier d'un brief, initial ou relance.

    La garde contre l'oscillation (`idle_capacity`, `plan_underused`,
    `operator_pause_*`) garde l'entrée d'une alerte disparue d'une passe
    pendant `REMIND_AFTER_S`. Mesurée depuis le seul brief initial, elle
    tombait dès la relance de 6 h : la première oscillation suivante
    supprimait l'entrée et le retour de l'alerte repartait en brief neuf,
    16 à 22 min après la relance (02/11, agents-1/2/3)."""
    sent = float(entry.get("sent_ts") or 0.0)
    try:
        reminded = float(entry.get("reminded_ts") or 0.0)
    except (TypeError, ValueError):
        reminded = 0.0
    return max(sent, reminded)


def _disk_brief_critical(key: str) -> bool:
    """#6556 : le palier critique d'une clé `host_disk_soon_full` (#5563) ;
    une clé illisible compte critique (l'entrée tombe, comme avant)."""
    try:
        return bool(json.loads(key)[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return True


def brief_key_of(alert: dict) -> str:
    """Identité d'un brief d'agent : une alerte et une fenêtre (#3236).

    Les autres alertes gardent `key_of`. Pour une alerte de jauge
    (`plan_underused` porte `gauge` et `since`), le début de fenêtre est
    arrondi à la minute et `reason` n'entre pas dans la clé : `fin_de_fenetre`
    et `sous_rythme` décrivent la même fenêtre et appellent le même geste.
    Une gigue d'une seconde de `resets_at`, un clignotement de la raison ou
    une disparition d'une passe ne refont donc pas briefer la même fenêtre."""
    if alert.get("type") == "host_disk_soon_full":
        # #5563 : le passage au critique doit réveiller les opérateurs même
        # si l'avertissement du même hôte a déjà été briefé.
        return json.dumps([key_of(alert), bool(alert.get("critical"))])
    if alert_briefs.automatic_sleep(alert):
        # #5331 : le sommeil automatique est levé puis reposé (redémarrage de
        # staging, cycle de sommeil), et chaque épisode porte un `since` neuf.
        # La garde de 6 h de #5203 ne couvre que l'alerte qui disparaît d'une
        # passe : pour ce sommeil, la clé ignore le début d'épisode (agent,
        # hôte et projet de la raison) et la garde vaut d'un épisode au
        # suivant. Une vraie pause opérateur garde son épisode dans la clé.
        return key_of(dict(alert, since=None))
    since = alert.get("since")
    if alert.get("gauge") is None or since is None:
        return key_of(alert)
    try:
        bucket = round(float(since) / BRIEF_WINDOW_BUCKET_S)
    except (TypeError, ValueError):
        return key_of(alert)
    return key_of(dict(alert, since=bucket, reason=None))


def _notification_id(key, severity, human, since=None) -> str:
    """Identité du registre `notified` : clé, sévérité, humain, `since`. Les
    résumés de débit s'en servent aussi pour leurs membres (#2395 B2), d'où la
    fonction partagée : les deux chemins doivent produire exactement la même
    clé. Le `since` y entre car certaines clés n'en ont pas (`ci_runner_stuck`,
    #845) : un nouvel épisode reste une nouvelle notification."""
    return json.dumps([key, severity, human, since], ensure_ascii=False)


def message_alert_id(message: Message) -> str:
    """L'identité stable d'un message, portée jusqu'au canal qui en a besoin.

    Posée par `_attempt` (identité du registre `notified` en UUIDv5) et par
    `_summaries` (identité de l'épisode de bucket) ; un message construit
    sans elle (test ad hoc) en reçoit une dérivée de son texte, stable entre
    deux essais et valide comme UUID pour un canal qui en exige un.
    """
    if message.alert_id:
        return message.alert_id
    return alert_id_for("%s\n%s" % (message.title, message.body))


def _since_of(alert: dict):
    """`since` de l'épisode, arrondi comme dans `exploitation.alert_key` ; None
    si l'alerte n'en a pas (elle n'entre alors pas au registre `notified`)."""
    since = (alert or {}).get("since")
    try:
        return round(float(since)) if since is not None else None
    except (TypeError, ValueError):
        return None


def _entry_severity(entry: dict):
    """Sévérité d'une entrée d'état ; les états antérieurs au lot ne la
    persistaient pas : on la recalcule comme le fait le prochain relevé."""
    severity = entry.get("severity")
    if severity is not None:
        return severity
    alert = entry.get("alert")
    if not isinstance(alert, dict):
        return None
    from . import alert_ack
    return alert_ack.severity(alert)


def _held_dead_runner(alert: dict, now: float) -> bool:
    """#3630 : l'alerte `dead_runner` est encore dans sa grâce d'anti-rebond.

    La grâce se mesure depuis l'échéance du bail (`since`), comme la
    détection : une coupure courte (60 s) reprise avant l'échéance de la
    grâce ne pousse rien. Une alerte sans `since` n'est jamais retenue — on
    ne tait pas une alerte incomplète —, ni un âge illisible.
    """
    if alert.get("type") != "dead_runner":
        return False
    since = alert.get("since")
    if since is None:
        return False
    try:
        return float(now) - float(since) < DEAD_RUNNER_NOTIFY_GRACE_S
    except (TypeError, ValueError):
        return False


def forces_owner(alert: dict) -> bool:
    """#789 t2, restreint par #2395 : une cible `owner` force la livraison à
    l'humain même hors `notify.types`. Un `slo_breach` n'en bénéficie jamais :
    aucun dépassement de délai n'est notifié à l'owner (canon §9, décision
    owner 18/10)."""
    return (alert.get("type") != "slo_breach"
            and "owner" in (alert.get("targets") or ()))


GROUPED_LOTS_SHOWN = 5
GROUPED_DETAIL_LIMIT = 600


def group_orphan_lots(alerts: list, resolve) -> list:
    """Group orphan notifications by agent, reason and resolved human.

    Resolve each lot before grouping so different humans keep separate alerts.
    Omit lot, host and since from the group identity: changing its membership
    must not resend a notification while the orphaned-agent situation persists.
    The original alerts remain available to automatic assignment and briefs.
    """
    out, groups = [], {}
    vocabulary = vocab.active()
    for alert in alerts:
        if alert.get("type") != "orphan_lot":
            out.append(alert)
            continue
        human, _ = resolve(alert)
        groups.setdefault((alert.get("agent"), alert.get("reason"), human), []).append(alert)
    for (agent, reason, human), lots in groups.items():
        ordered = sorted(lots, key=lambda alert: int(alert["lot"]))
        names = ", ".join("#%s%s" % (
            alert["lot"], ' "%s"' % _clean(alert.get("title"), 60) if alert.get("title") else "")
            for alert in ordered[:GROUPED_LOTS_SHOWN])
        more = (" and %d more" % (len(lots) - GROUPED_LOTS_SHOWN)
                if len(lots) > GROUPED_LOTS_SHOWN else "")
        grouped = {"type": "orphan_lot", "agent": agent, "reason": reason,
                   "responsible": human, "grouped": True, "value": len(lots),
                   "detail": "%d orphan %s (%s): %s%s" % (
                       len(lots), vocabulary.abbreviation,
                       _clean(reason or "unknown", 64), names, more)}
        out.append(grouped)
    return out


#: champs d'une alerte gardés dans l'état (de quoi écrire la résolution)
_KEPT = ("module", "rule", "project", "declaration_id", "subject", "action",
         "type", "agent", "lot", "title", "host", "since", "detail", "reason", "value",
         # #11618 : le chemin d'un `tmp_unowned` est nécessaire à la clôture
         # durable de son lot même quand l'alerte n'a pas de `lot` lié.
         "path",
         "responsible", "stop_reason", "assignee", "harness", "account", "gauge",
         "provider", "currency", "urgent", "severity", "level",
         # L96 : `engagement_overdue` (la clé de dédoublonnage les lit)
         "commitment", "package", "due",
         # L124 : `decision_pending`, `decision_overdue` ; #10726 : les
         # membres groupés et les urgentes pour les clés et le rafraîchissement
         "decision", "grouped", "decisions", "urgent_decisions",
         # #789 t2 (canon §9) : un P1 garde son niveau et ses cibles dans
         # l'état — la livraison au propriétaire et la résolution les relisent
         "critical", "targets",
         # #1901 : l'hôte qui a observé l'alerte (porte d'hôte) reste dans
         # l'état — une famille non relue ne résout pas ses alertes
         "observation_host",
         # #3502 : l'épisode de biais (sens, palier, entrée) est lisible dans
         # l'état ; la clé garde `since` et `reason`, pas la publication.
         "bias_side", "bias_level", "tier_since", "biased_since",
         # #6862 : la clé des alertes du collecteur de grappe (`db_sante`)
         "cluster", "health_key",
         # #8196 : la bascule de `follow_up_unfollowed` vers l'humain reste
         # lisible à la résolution (`_deliverable`)
         "human_due", "wake_ts",
         # #8344 : l'identité d'une alerte d'application et sa route
         "app", "app_type", "app_key", "app_episode", "app_revision", "route",
         # #9789 : ce que la levée a lu au canon (livreur sans canon)
         "route_channels", "avatar",
         # #10016 : la note `packet:` du pilote datée, lue à la remise pour
         # décider du mode (info tant qu'elle a moins d'une heure)
         "packet_note_ts",
         # R2 (#10396) : clé de cause bornée et version de l'installation
         # émettrice, jointes par le producteur ; la résolution les conserve
         "cause_key", "observed_version", "emitter_host")


# --------------------------------------------------------------------------
# le service
# --------------------------------------------------------------------------

def _stderr_log(text: str) -> None:
    print("ameesh notify: %s" % text, file=sys.stderr, flush=True)


def _alert_lot_ids(alert: dict) -> list:
    """#9905 : les identifiants de lot d'une alerte, entiers ou entrées dict.

    `packet_ready_waiting` (#7759) porte des entrées `{"lot": id, ...}` ;
    `int()` sur une entrée dict faisait tomber la préparation du courrier et
    le pilote ne recevait jamais l'alerte. Une entrée illisible est sautée.
    """
    out = []
    for entry in alert.get("lots") or ():
        if isinstance(entry, dict):
            entry = entry.get("lot")
        try:
            ident = int(entry)
        except (TypeError, ValueError):
            continue
        if ident not in out:
            out.append(ident)
    return out


class Notifier:
    """Un passage = lire les alertes, envoyer les nouvelles et les résolutions,
    retenter les canaux en échec, envoyer les résumés de débit."""

    def __init__(self, cfg: Config, ncfg: NotifyConfig, state: dict | None = None, *,
                 sender=None, dry_run: bool = False, emit=None, log=None, clock=None,
                 take: dict | None = None, handoff: dict | None = None,
                 wip: dict | None = None, only=None, skip=None):
        self.cfg, self.ncfg = cfg, ncfg
        #: L165 (EP5) : passages demandés par une minuterie de rôle ; None =
        #: le passage complet historique.
        self.only = _only_set(only)
        #: #3327 : passes mécaniques retirées du passage complet (le service
        #: complet garde alertes, take, budget handoff et wip sweep).
        self.skip = _skip_set(skip)
        #: L119 : réglages de la prise automatique (`backlog.auto_take`) ; None la coupe
        self.take = take
        #: L233b : réglages de la reprise sur pause budget
        #: (`handoff.budget_handoff`) ; None la coupe
        self.handoff = handoff
        #: §4 : réglages du balayage de la limite d'en-cours (`wip.sweep`) ;
        #: None le coupe (défaut : aucun balayage du mesh actif à ce stade)
        self.wip = wip
        self.state = state if state is not None else empty_state()
        #: #3576 (relecture dev4) : clés de console retirées de `active` par le
        #: passage local, à retirer du document partagé à la fusion suivante.
        #: En mémoire seulement : une console calmée sans envoi ne laisse
        #: aucune entrée `resolved`, et la clé resterait active dans le partagé.
        self.local_resolved_keys: set = set()
        self.dry_run = dry_run
        self.sender = sender or (DrySender() if dry_run else Sender(timeout=ncfg.timeout))
        #: #3913 B1 : le bail d'état partagé de CETTE passe (posé par
        #: `enter_shared_state`, retiré au rendu). None hors d'une passe
        #: d'alertes ou en `--dry-run`. `_delivery_open` le consulte avant
        #: chaque envoi : un détenteur périmé ne pousse plus rien.
        self.lease = None
        self._lease_warned = False
        #: les enregistrements du dernier passage (remplacé par `run_pass`)
        self._records: list = []
        self.emit = emit or (lambda record: None)
        self.log = log or _stderr_log
        self.clock = clock or time.time
        #: L126 : projection des lots en issues GitHub (créée au premier passage)
        self._projector = None
        self._github_watcher = None
        #: L161c : relevé de la CI, échecs au courrier de l'agent du lot
        self._ci_watcher = None
        #: #8119 : le rattrapage des refus historiques se fait une fois par
        #: processus (les notes sont idempotentes, pas le balayage).
        self._take_history_done = False
        #: #8344 : canaux des routes d'application du canon, lus une fois par
        #: passe (`_channels_for`)
        self._app_routes = None
        #: #8345 : Members et états d'heures calmes, lus une fois par passe.
        self._quiet_members = None
        self._quiet_states: dict = {}
        #: #9928 : la base de la passe courante, pour marquer un avis livré
        #: dès qu'un canal direct a livré (jamais pendant `--dry-run`).
        self._run_db = None
        #: #9994 : guetteur du hold pendant une passe (`cmd_notify` le pose) ;
        #: quand il a vu un gel, plus aucune nouvelle livraison ni écriture
        #: applicative : `_effects_open` ferme tous les chemins d'effet.
        self.hold_watch = None
        #: #10001 : au moins un effet externe (canal, dépôt de courrier) a
        #: quitté cette passe et son état n'est pas encore durable. Un gel qui
        #: coupe la passe le persiste avant de rendre le bail, sinon le thaw
        #: renverrait une alerte déjà livrée.
        self.delivery_dirty = False

    def _hold_tripped(self) -> bool:
        """Un gel a-t-il été vu PENDANT la passe en cours ? (#9994)"""
        watch = self.hold_watch
        return bool(watch is not None and watch.tripped())

    def _effects_open(self) -> bool:
        """Un effet (envoi, écriture, dépôt) est-il encore permis ?

        #3913 : le bail partagé doit être vivant. #9994 : un gel apparu
        pendant la passe ferme aussi les effets, sans attendre le tour
        suivant. La coupure est consommée aux points de passage (avant un
        envoi, avant une passe mécanique, entre deux alertes) : le bail et
        les verrous se règlent ensuite, hors de ces chemins.
        """
        return not self._hold_tripped() and self._delivery_open()

    def _quiet_state(self, human: str, now: float) -> quiet_mod.State:
        """L'état d'heures calmes de `human`, calculé une fois par passe."""
        state = self._quiet_states.get(human)
        if state is None:
            if self._quiet_members is None:
                self._quiet_members = quiet_members(self.cfg)
            state = quiet_state(self.cfg, self.ncfg, human, now,
                                members=self._quiet_members)
            self._quiet_states[human] = state
        return state

    def _quiet_hold(self, entry: dict, human: str, now: float, *,
                    event: str = "raised") -> bool:
        """Retient une poussée non urgente pendant les heures calmes.

        Rend True quand l'entrée a été versée au résumé de la fenêtre : aucun
        canal n'a sonné. Le mail à l'avatar, lui, a déjà été écrit par
        `_deliver_avatar` ; ce sont les canaux directs qui attendent.
        """
        if not human or not human.startswith("human:"):
            return False
        state = self._quiet_state(human, now)
        if not state.active or alert_urgent(entry.get("alert")):
            return False
        bucket = self._bucket(human)
        self._summary_add(bucket, event, entry)
        bucket["quiet"] = {"window": state.window.text,
                           "timezone": state.timezone,
                           "ends_at": (state.ends_at.strftime("%Y-%m-%dT%H:%M:%S%z")
                                       if state.ends_at is not None else None)}
        self.log("[%s] %s → %s: held during quiet hours (%s %s; until %s)"
                 % ((entry.get("alert") or {}).get("type") or event,
                    _subject(entry.get("alert") or {}), human,
                    state.window.text, state.timezone,
                    state.ends_at.strftime("%Y-%m-%d %H:%M %Z")
                    if state.ends_at is not None else "?"))
        return True

    def _channels_for(self, human) -> list:
        """Les canaux d'un destinataire : ceux de l'humain sur cet hôte
        (`notify.routes`, `notify.default`), ou ceux d'une route
        d'application déclarée au canon (`route:<app>/<route>`, #8344).

        Une route nomme des canaux de `notify.channels` de l'hôte qui livre
        (les secrets restent dans sa configuration) ; `desktop`, `slack` et
        `app` n'ont pas besoin d'être déclarés, comme dans `notify.routes`.
        Un canal que l'hôte ne déclare pas est ignoré : sans canal, l'alerte
        attend (`sans_canal`) et repart quand l'hôte le déclare.

        #9789 : une route que le canon de CE livreur ne déclare pas (pas de
        canon sur disque, ou un autre canon) porte dans son identité les
        canaux lus à la levée de son alerte (`Router.route_recipient`) ; ils
        ne servent que si ce canon ne déclare toujours pas la route."""
        if not app_alerts.is_route(human):
            return self.ncfg.channels_for(human)
        if self._app_routes is None:
            try:
                self._app_routes = app_alerts.route_channels(self.cfg)
            except Exception as exc:  # noqa: BLE001 — un canon illisible n'arrête pas la passe
                self.log("application routes unreadable (%s): route alerts wait"
                         % type(exc).__name__)
                self._app_routes = {}
        base, carried = app_alerts.split_route(human)
        channels = []
        for name in self._app_routes.get(base) or carried:
            channel = self._channel_named(name)
            if channel is not None:
                channels.append(channel)
        return channels

    def _channel_named(self, name):
        """Le canal `name` de l'hôte ; `desktop`, `slack` et `app` existent
        sans déclaration (comme dans `notify.routes`), y compris quand une
        route d'application les nomme seule (#8344 B3) : la levée, les
        reprises et la résolution les retrouvent ici."""
        channel = self.ncfg.channels.get(name)
        if channel is None and name in IMPLICIT_CHANNELS:
            channel = _channel(name, {})
        return channel

    # -- passage --------------------------------------------------------------
    def _deliverable(self, alert: dict) -> bool:
        """#8180 : le type est-il livré à l'humain ? `notify.types` filtre les
        types ordinaires, jamais un type urgent ni une alerte d'échéance
        d'identifiant (MANDATORY_TYPES), ni une cible `owner`."""
        if alert.get("type") == "follow_up_unfollowed" and not alert.get("human_due"):
            # #8196 : l'assigné d'abord (brief) ; l'humain une heure après
            return False
        if alert.get("type") == app_alerts.ALERT_TYPE:
            # #8344 : le type de l'application est déclaré par sa fiche au
            # canon (vérifié à la levée), pas par `notify.types` de l'hôte
            return True
        return (alert.get("type") in self.ncfg.types
                or alert.get("type") in MANDATORY_TYPES
                or forces_owner(alert))

    def _delivery_open(self) -> bool:
        """Le bail partagé autorise-t-il encore des effets ? (#3913 B1)

        Un détenteur qui a perdu son bail pendant une passe longue ne doit
        plus pousser ni déposer de courrier : le refus de `save_state` à la fin
        ne répare pas un envoi déjà parti. Le bail local porte une échéance
        monotone, prolongée seulement par un renouvellement réussi ; une base
        injoignable ou un fil de renouvellement bloqué ne laisse donc pas
        livrer au-delà de la TTL. Sans bail (passage direct, `--dry-run`,
        `run_local_pass`), la passe est autorisée : le bail ne ferme que la
        livraison partagée.
        """
        lease = self.lease
        if lease is None:
            return True
        expired = getattr(lease, "expired", None)
        if expired is None or not expired():
            return True
        if not self._lease_warned:
            self._lease_warned = True
            self.log("alerts delivery lease lost: pass stopped before any new send")
        return False

    def _tail_without_alerts(self, db, now: float, selected):
        """Les passes mécaniques gardent leur tour quand le bail est perdu."""
        rest = (frozenset(selected) if selected is not None
                else frozenset(ONLY_PASSES) - set(self.skip or ()))
        rest = rest - {"alerts"}
        return self._run_tail(db, now, rest) if rest else []

    def run_pass(self, db, current: list | None = None, thresholds: dict | None = None,
                 only=None) -> list:
        from . import alert_ack
        from .mediated_executor import availability
        selected = self.only if only is None else _only_set(only)
        if selected is None and self.skip:
            selected = frozenset(ONLY_PASSES) - self.skip
        now = float(self.clock())
        self._run_db = None if self.dry_run else db
        # #10001 : ce passage repart d'un état livré ; seule une livraison de
        # CE passage rend l'état « à persister ».
        self.delivery_dirty = False
        self._app_routes = None
        self._quiet_members = None
        self._quiet_states = {}
        # #3057 : la passe restreinte d'une minuterie de rôle ne livre aucune
        # alerte humaine (`_run_tail`). Elle rend donc AVANT le battement de
        # #3007 : sinon une minuterie vivante rafraîchirait `notify_liveness`
        # et masquerait indéfiniment un vrai notificateur arrêté (B/P1 cx2,
        # auditeur, #3202).
        if selected is not None and "alerts" not in selected:
            return self._run_tail(db, now, selected)
        # #9994 : un gel vu pendant le calcul des alertes arrête la passe
        # avant toute nouvelle livraison ou écriture applicative ; aucune
        # passe mécanique ne prend le relais.
        if self._hold_tripped():
            self.log("maintenance hold raised during the pass: no new delivery, "
                     "no application write")
            return []
        # #3913 B1 : le bail peut s'être perdu ENTRE la prise et ce passage
        # (passe retardée, base tombée). Ne rien battre ni pousser : le
        # nouveau détenteur livre et son état fait foi ; les passes
        # mécaniques indépendantes gardent leur tour.
        if not self._delivery_open():
            return self._tail_without_alerts(db, now, selected)
        # #3007 : ce passage prouve, pour tout le maillage, que CE notificateur
        # joint ses humains. Un poste sain ne lève donc plus d'alerte de voie
        # depuis les VM ; son silence, lui, se voit partout.
        if db is not None and not self.dry_run:
            try:
                notify_gap.beat(self.cfg, db, self.ncfg, now=now)
            except Exception as exc:  # noqa: BLE001 — un battement ne fait pas le passage
                self.log("[%s] heartbeat not recorded (%s)"
                         % (notify_gap.GAP_TYPE, exc))
            try:
                # #9789 : les canaux que CE livreur sait pousser, pour qu'une
                # levée sur une route d'application prouve sa livraison.
                notify_gap.beat_channels(self.cfg, db, self.ncfg, now=now)
            except Exception as exc:  # noqa: BLE001
                self.log("[%s] channel heartbeat not recorded (%s)"
                         % (notify_gap.GAP_TYPE, exc))
        if db is not None and not self.dry_run:
            try:
                for result in storage.of(db).work.sync_validations():
                    if result.get("error"):
                        self.log("validation retry #%s: %s" % (result["id"], result["error"]))
            except Exception as exc:
                self.log("validation retry unavailable: %s" % exc)
            try:
                # #11290 : balayage serveur des réponses signées récentes ;
                # une preuve invalide rouvre la décision en attente et alerte.
                from . import decisions as decisions_mod
                decisions_mod.sweep_signed_answers(self.cfg, db, now=now)
            except Exception as exc:  # noqa: BLE001 - un balayage ne fait pas le passage
                self.log("signed answer proof sweep unavailable: %s"
                         % type(exc).__name__)
            try:
                # #11411 : holds typés dont la décision a reçu sa réponse
                # ailleurs (session médiée) : levés au plus toutes les 10 min.
                from . import programme_holds
                programme_holds.sweep(self.cfg, db, now=now)
            except Exception as exc:  # noqa: BLE001 - un balayage ne fait pas le passage
                self.log("typed hold sweep unavailable: %s" % type(exc).__name__)
        observed_ts = storage.of(db).alert_acknowledgements.clock() if db is not None else None
        #: #1901 : familles qu'une passe n'a pas pu lire du tout (porte d'hôte
        #: au registre illisible) ; une alerte absente d'un relevé incomplet
        #: n'est pas résolue pour autant.
        unreadable: list[str] = []
        if current is None:
            # #2105 : without explicit thresholds, observe and declare the same
            # perimeter — the parser's defaults (`default_thresholds`,
            # environment included), as the CLI and the API do, not the bare
            # defaults of `alerts`, which may differ. The perimeter declared
            # below is then exactly the one observed here.
            thresholds = thresholds or alert_ack.default_thresholds()
            # #1179 : la console du pool local n'est pas lue par la passe
            # ordinaire ; `run_local_pass` la lit depuis `cfg` seule et reste
            # seul juge de ses alertes. Une console illisible n'y échoue plus.
            # #3761 : la porte des avis est un calcul Git coûteux mais stable
            # tant que le gel, la cible, les jalons et le canon ne bougent pas ;
            # son verdict est porté par l'état de la passe (document partagé).
            gate_cache = self.state.get("gates")
            if not isinstance(gate_cache, dict):
                gate_cache = self.state["gates"] = {}
            disk_episodes = self.state.get("disk_episodes")
            if not isinstance(disk_episodes, dict):
                disk_episodes = self.state["disk_episodes"] = {}
            from . import canon as canon_mod
            with canon_mod.configured_cache():
                # #4579 : la passe de livraison, sous bail, date seule les
                # épisodes d'attente d'empreinte ; une passe à blanc n'écrit rien.
                current = exploitation.alerts(
                    self.cfg, db, now=now, local_pool=False,
                    unreadable=unreadable, gate_cache=gate_cache,
                    disk_episodes=disk_episodes,
                    record_footprint=not self.dry_run, refresh_gates=True, **thresholds)
        # #3913 B1 : la lecture/le calcul a pu durer plus que le bail. Avant
        # la première écriture (les accusés) et la première poussée, on
        # reprend le verdict : un détenteur périmé se tait, même si son
        # échéance locale n'a pas encore été vue par le fil de renouvellement.
        # #9994 : un gel apparu pendant cette lecture arrête ici aussi.
        if self._hold_tripped():
            self.log("maintenance hold raised during the pass: no new delivery, "
                     "no application write")
            return []
        if not self._delivery_open():
            return self._tail_without_alerts(db, now, selected)
        records: list = []
        self._records = records
        router = Router(self.cfg, db, self.ncfg)
        deferred_auth_blocked = set()
        if db is not None:
            # #10847 : reprendre les clôtures de lots de suivi en attente
            # avant de rattacher les épisodes courants (une récidive ne doit
            # pas réutiliser un lot dont la clôture est encore due).
            self._flush_auth_blocked_lot_closures(db, now)
            self._resume_auth_blocked_pending(db, router, now, current=current)
            # #11618 : reprendre les clôtures de lots tmp_unowned en attente
            # avant de rattacher les épisodes courants (même sans lot lié).
            self._flush_tmp_unowned_lot_closures(db, now)
            # #10847 : chaque épisode auth_blocked est rattaché à son lot de
            # suivi avant les événements et le calcul de wanted ; un épisode
            # sans lot (échec passager, humain introuvable) garde son
            # intention durable et sa notification humaine.
            deferred_auth_blocked = self._link_auth_blocked_lots(
                db, current, router, now)
            # #11618 : constat tmp_unowned de plus de 7 jours → lot durable
            # pour un agent vivant de l'hôte du chemin, avant les briefs.
            self._link_tmp_unowned_lots(db, current, now)
        acknowledgements = []
        if db is not None:
            # #1473 : un accusé se juge dans le périmètre qui l'a pris ; cette
            # passe réobserve l'alerte dans le sien avant de la dire résolue.
            def reobserve(own):
                # Sans la console locale (#1179) : ses alertes ne s'accusent pas.
                return alert_ack.current(self.cfg, db, now=now, local_pool=False, **own)

            acknowledgements = alert_ack.reconcile(
                db, current, observed_ts=observed_ts, dry_run=self.dry_run,
                observation_host=getattr(self.cfg, "host", None),
                unreadable=unreadable,
                perimeter=alert_ack.canonical(thresholds or alert_ack.default_thresholds()),
                evaluate=reobserve)
        # Reuse each subject's route for acknowledgement and group membership;
        # lot/package lookups belong to this snapshot, not to every projection.
        routes = {id(a): router.resolve(a) for a in current}

        def resolve_current(alert):
            return routes[id(alert)]

        notifications = group_orphan_lots(current, resolve_current)
        # Retain all group identities, including fully acknowledged groups:
        # filtering them out of wanted would falsely announce a resolution.
        unacknowledged = [a for a in current if alert_ack.matches(
            acknowledgements, a, resolve_current(a)[0]) is None]
        audible = {key_of(a): a for a in group_orphan_lots(unacknowledged, resolve_current)}
        subjects_by_key = {}
        for subject in current:
            group = group_orphan_lots([subject], resolve_current)[0]
            subjects_by_key.setdefault(key_of(group), []).append({
                "key": alert_ack.key_of(subject), "severity": alert_ack.severity(subject)})
        # #789 t2 (canon §9) : une alerte qui CIBLE le propriétaire
        # (`targets` contient "owner") ne se perd pas — elle atteint l'humain
        # même si son type a été retiré de `notify.types`. #2395 : sauf un
        # `slo_breach`, jamais poussé à l'owner (décision owner 18/10) ; ses
        # dépassements restent filtrables et partent aux rôles par courrier.
        wanted = {key_of(a): a for a in notifications
                  if self._deliverable(a) and not _presence_deferred(a)}
        active = self.state["active"]
        self._reconcile_orphan_groups(active, wanted, router)
        self._reconcile_decision_groups(active, wanted)
        # Persisted deliveries from an older routing policy must not retry or
        # resolve to an assignee's human after a project's owner is selected.
        for entry in list(active.values()) + list(self.state["resolved"].values()):
            if entry["alert"].get("type") == "module_deviation":
                human, source = router.resolve(entry["alert"])
                if human != entry.get("human"):
                    entry.update(human=human, source=source, status="nouvelle", channels={})
        for key in list(active):
            if key in wanted:
                continue
            if key in deferred_auth_blocked:
                # #10847 : le lot n'a pas pu être rattaché à cette passe ;
                # l'épisode actif reste ouvert et sera retenté, pas résolu.
                continue
            entry = active[key]
            if entry["alert"].get("type") in LOCAL_TYPES:
                # #1179 : ces alertes appartiennent à `run_local_pass`, seul à
                # pouvoir les résoudre ; ne pas les voir ici n'est pas une
                # preuve de résolution.
                continue
            observer = entry["alert"].get("observation_host")
            if (entry["alert"].get("type") == "vm_adapter_drift"
                    and "vmadapter.worker" in unreadable):
                continue
            if (entry["alert"].get("type") in ("staging_interrupted",
                                               "vm_checks_stale")
                    and "staging.sequence" in unreadable):
                continue
            if (entry["alert"].get("type") == app_alerts.ALERT_TYPE
                    and app_alerts.FAMILY in unreadable):
                # #8344 : la table des alertes d'application n'a pas été lue ;
                # son absence n'est pas une résolution.
                continue
            if (entry["alert"].get("type") == "auth_blocked"
                    and now - entry.setdefault("absent_since", now) < AUTH_BLOCKED_GAP_S):
                # #10331 : l'agent relâché par une sonde saine rebloque au
                # tour suivant ; même épisode tant que l'absence est courte.
                continue
            if (availability.GATE_FAMILY in unreadable
                    and entry["alert"].get("type") in availability.ALERT_TYPES
                    and observer in (None, getattr(self.cfg, "host", None))):
                # #1901 : la famille « porte d'hôte » n'a pas été lue par cette
                # passe ; ni résolution ni acquittement invalidé sur une absence.
                # L'état antérieur à #1901 ne gardait pas observation_host.
                continue
            if entry.get("status") == "resumee":
                # #2395 : raccorder l'ancien compte de résumé pendant que
                # l'entrée est encore visible dans `active`, avant qu'elle ne
                # disparaisse.
                self._adopt_summary_entry(entry)
            del active[key]
            if self._acknowledged(entry, acknowledgements):
                self._mute(entry)
            if not self._deliverable(entry["alert"]):
                self.log("[%s] removed from notify.types: forgotten without resolution"
                         % entry["alert"].get("type"))
                continue
            self._resolved(key, entry, now, db=db)
            alert = entry["alert"]
            if alert.get("type") == "auth_blocked" and key not in active:
                pending = self._auth_blocked_pending_state()
                if key in pending:
                    # #10847 : le lot n'a pas encore été obtenu ; l'épisode
                    # résolu reste dû durablement, sans événement sans lot.
                    self._mark_auth_blocked_pending_resolved(key, alert, now)
                    continue
            self._event(db, "alert.resolved", key, alert)
            if alert.get("type") == "auth_blocked":
                self._close_auth_blocked_lot(
                    db, alert, active, now,
                    journal=self.state.get("alert_journal"))
            elif alert.get("type") == "tmp_unowned":
                self._close_tmp_unowned_lot(db, alert, now=now)
        for key, alert in wanted.items():
            # #9994 : un gel apparu pendant la passe arrête la boucle avant
            # la prochaine levée ou le prochain envoi ; l'état de cette passe
            # n'est pas enregistré (aucune écriture applicative).
            if self._hold_tripped():
                self.log("maintenance hold raised during the pass: alert delivery "
                         "stopped, nothing new sent")
                return records
            entry = active.get(key)
            if entry is not None:
                entry.pop("absent_since", None)  # #10331 : l'épisode continue
            subjects = subjects_by_key[key]
            human, _ = (routes[id(alert)] if id(alert) in routes
                        else router.resolve(alert))
            muted = key not in audible
            # A partial orphan group only mentions its unacknowledged members.
            alert = audible.get(key, alert)
            if entry is None and _held_dead_runner(alert, now):
                # #3630 : coupure courte, peut-être déjà reprise à la passe
                # suivante ; rien n'est poussé, et faute d'entrée active,
                # aucune résolution ne partira.
                continue
            level = alert_ack.severity(alert)
            if (entry is not None and alert.get("type") == "slo_breach"
                    and entry.get("status") == "envoi" and entry.get("human")
                    and entry.get("human") == normalize_human(self.ncfg.default_human)):
                # #2395 : entrée persistée par l'ancienne politique, qui
                # retentait une livraison SLO vers l'owner. On la remet en
                # attente de destinataire : `_raise` applique les règles
                # neuves (aucun envoi owner), sans retenter ni résoudre.
                entry.update(status="sans_destinataire", channels={}, human=None)
            changed_ack_level = any(r["principal"] == human
                and any(r["alert_key"] == a["key"] and r["severity"] != a["severity"]
                        for a in subjects)
                for r in acknowledgements)
            app_updated = (entry is not None and alert.get("type") == app_alerts.ALERT_TYPE
                           and int(alert.get("app_revision") or 1) != int(entry["alert"].get("app_revision") or 1))
            if entry is not None and ((entry.get("status") == "acknowledged" and not muted)
                                      or changed_ack_level):
                self._forget_summary(entry)
                entry.update(status="nouvelle", channels={}, alert={
                    k: alert.get(k) for k in _KEPT if alert.get(k) is not None})
                entry.pop("escalated", None)
            if app_updated:
                self._forget_summary(entry)
                entry.update(status="nouvelle", channels={}, alert={
                    k: alert.get(k) for k in _KEPT if alert.get(k) is not None},
                    severity=level, human=human)
                entry.pop("escalated", None)
                entry.pop("occurred_at", None)
                entry.pop("avatar_fallback", None)
            if muted:
                if entry is None:
                    entry = active[key] = {"alert": {k: alert.get(k) for k in _KEPT
                        if alert.get(k) is not None}, "key": key, "severity": level,
                        "raised_ts": now, "channels": {}}
                entry.update(human=human, severity=level, ack_subjects=subjects)
                self._mute(entry)
                continue
            if entry is not None:
                # #2395 : l'identité et la sévérité de l'alerte vivent dans
                # l'entrée, pour le registre persistant `notified`.
                entry["key"] = key
                entry["severity"] = level
            if entry is None:
                entry = active[key] = {
                    "alert": {k: alert.get(k) for k in _KEPT if alert.get(k) is not None},
                    "key": key, "severity": level,
                    "raised_ts": now, "human": None, "source": None, "status": "nouvelle",
                    "channels": {}}
                if alert.get("type") in exploitation.ESCALATING:
                    entry["escalated"] = bool(alert.get("critical"))
                self._raise(entry, router, now, db=db)
                journal = self.state.get("alert_journal")
                if isinstance(journal, dict) and journal.pop(key, None) is not None:
                    # #10762 : l'alerte était déjà journalisée par le journal
                    # général ; `active` prend la main sans seconde levée.
                    self.delivery_dirty = True
                elif key not in deferred_auth_blocked:
                    self._event(db, "alert.raised", key, alert)
            elif (alert.get("type") in exploitation.ESCALATING and alert.get("critical")
                  and not entry.get("escalated")):
                # #246 : même épisode, niveau critique atteint — poussée une
                # seconde fois, sur place (une seule fois par épisode ; le
                # retour au seuil puis au critique ne la relève pas)
                entry.update(alert={k: alert.get(k) for k in _KEPT if alert.get(k) is not None},
                             escalated=True, status="nouvelle", channels={})
                self._raise(entry, router, now, db=db)
            else:
                if ((alert.get("type") == "orphan_lot"
                     or alert.get("type") in ("decision_pending", "decision_overdue"))
                        and alert.get("grouped")):
                    entry["alert"] = {k: alert.get(k) for k in _KEPT if alert.get(k) is not None}
                if entry["status"] in ("nouvelle", "sans_destinataire", "sans_canal"):
                    # un responsable (ou une route) a pu apparaître depuis
                    self._raise(entry, router, now, db=db)
                else:
                    self._retry(entry, "raised", now, db=db)
            entry.update(severity=level, ack_subjects=subjects)
        # #9928 : les avis one-shot des applications passent par le même
        # livreur, mais jamais par `active` ni par une résolution.
        self._notices(db, router, now)
        # #11665 : les décisions de l'owner, chiffrées, vers les canaux qui
        # savent les porter (Nexlink) ; jamais leur texte en clair. #11667 :
        # d'abord les réponses signées sur le téléphone, relevées chez eux.
        self._decision_answers(db, now)
        self._avatar_mandates(db, now)
        self._decision_feed(db, now)
        self._avatar_signals(db, now)
        self._journal_capacity(db, current, now)
        self._journal_alerts(db, notifications, deferred=deferred_auth_blocked)
        if db is not None:
            self._resume_auth_blocked_pending(db, router, now, current=current)
        self._brief_agents(db, current, router, now, unreadable=unreadable)
        self._pause_pose_notices(db, now)
        for key in list(self.state["resolved"]):
            entry = self.state["resolved"][key]
            if (entry["alert"].get("type") == "slo_breach" and entry.get("human")
                    and entry.get("human") == normalize_human(self.ncfg.default_human)):
                # #2395 : une résolution SLO persistée par l'ancienne politique
                # n'est pas renvoyée à l'owner ; elle s'arrête là.
                del self.state["resolved"][key]
                continue
            if self._acknowledged(entry, acknowledgements):
                del self.state["resolved"][key]
                continue
            self._retry(entry, "resolved", now, db=db)
            if not self._pending(entry):
                del self.state["resolved"][key]
        self._summaries(now)
        # #9928 : un avis retenu par les heures calmes ou le débit a voyagé
        # dans le résumé ; il est marqué livré avec lui, jamais re-poussé.
        self._notice_settle(db, now)
        take = selected is None or "take" in selected
        if take:
            self._unstarted_sweep(db, now)
        if take and self.handoff:
            self._budget_handoff(db, now)
        if take and self.take:
            self._auto_take(db, current, now)
        if take and self.wip:
            self._wip_sweep(db, now)
        if selected is None or "issues" in selected:
            self._github_issues(db, now)
        if selected is None or "github-watch" in selected:
            self._github_inputs(db, now)
        if selected is None or "ci" in selected:
            self._ci_failures(db)
        for human in list(self.state["rate"]):
            window = [t for t in self.state["rate"][human] if now - t < RATE_WINDOW_S]
            if window:
                self.state["rate"][human] = window
            else:
                del self.state["rate"][human]
        self._prune_notified(now)
        return records

    def _run_tail(self, db, now: float, selected) -> list:
        """The independent mechanical passes, without the alert delivery.

        `--only github-watch`, `--only ci`, `--only issues` and `--only
        fingerprints` are the role timers of EP5: they write no notify state
        and take no state lock, so two of them may share a host with the alert
        producer. `--only take` still observes the alerts first, because
        auto-take uses them. `fingerprints` (#3885) also refuses outside
        `ameesh role run`.
        """
        records: list = []
        self._records = records
        # #9994 : un gel vu avant ou entre deux passes mécaniques ferme la
        # suite : aucune nouvelle écriture applicative ne commence.
        if "take" in selected and not self._hold_tripped():
            from . import alert_ack
            thresholds = alert_ack.default_thresholds()
            gate_cache = self.state.get("gates")
            if not isinstance(gate_cache, dict):
                gate_cache = self.state["gates"] = {}
            disk_episodes = self.state.get("disk_episodes")
            if not isinstance(disk_episodes, dict):
                disk_episodes = self.state["disk_episodes"] = {}
            from . import canon as canon_mod
            with canon_mod.configured_cache():
                current = exploitation.alerts(
                    self.cfg, db, now=now, local_pool=False,
                    gate_cache=gate_cache, disk_episodes=disk_episodes,
                    **thresholds)
            if not self._hold_tripped():
                self._unstarted_sweep(db, now)
            if self.handoff and not self._hold_tripped():
                self._budget_handoff(db, now)
            if self.take and not self._hold_tripped():
                self._auto_take(db, current, now)
                if not self._hold_tripped():
                    self._queue_fill(db, now)
            if self.wip and not self._hold_tripped():
                self._wip_sweep(db, now)
        if "issues" in selected and not self._hold_tripped():
            self._github_issues(db, now)
        if "github-watch" in selected and not self._hold_tripped():
            self._github_inputs(db, now)
        if "ci" in selected and not self._hold_tripped():
            self._ci_failures(db)
        if "fingerprints" in selected and not self._hold_tripped():
            self._fingerprints(db, now)
        if "coherence" in selected and not self._hold_tripped():
            self._coherence(db, now)
        if self._hold_tripped():
            self.log("maintenance hold raised during the pass: no new delivery, "
                     "no application write")
        return records

    def run_local_pass(self, now: float | None = None) -> list:
        """Un passage sans la base du mesh : les sources locales de l'hôte.

        Le notifieur atteint la base à travers ce même pool : quand
        `max_client_conn` refuse tout le monde, sa connexion ordinaire échoue
        alors que la console, elle, répond encore. Ce passage lit donc la
        console depuis `cfg` seule, puis lève, retente et résout les alertes de
        `LOCAL_TYPES` — sans connexion ni lecture préalable de la base. Les
        autres livraisons en cours sont laissées telles quelles : une alerte
        non observée n'est jamais résolue. Une console illisible est
        journalisée et ne change rien.

        #5692 : les autres bases configurées de l'hôte
        (`config-ancienne-base.json`, `migration_alerts.local`) se lisent aussi
        ici : elles ne sont visibles que de cet hôte, et leur alerte est locale
        (`LOCAL_TYPES`). Une base secondaire illisible garde ses alertes, comme
        une console illisible."""
        now = float(self.clock() if now is None else now)
        records: list = []
        self._records = records
        self._run_db = None
        # #10001 : même règle que `run_pass`, pour la partie locale.
        self.delivery_dirty = False
        self._quiet_members = None
        self._quiet_states = {}
        # #9994 : un gel vu avant le passage local le coupe avant ses trois
        # sources (console du pool, bases secondaires, santé).
        if self._hold_tripped():
            self.log("maintenance hold raised before the local pass: no source read")
            return records
        from . import db_sante, migration_alerts, pgbouncer_local
        unobserved: set[str] = set()
        try:
            current = pgbouncer_local.probe(self.cfg)
        except db_mod.Unavailable as exc:
            self.log("local pool console unreadable (%s): active local alerts kept"
                     % exc)
            current = []
            unobserved.update(PGBOUNCER_TYPES)
        migration_current, migration_errors = migration_alerts.local(self.cfg)
        for error in migration_errors:
            self.log("configured secondary base unreadable (%s): its local alerts kept"
                     % error)
        if migration_errors:
            unobserved.add("host_migration_pending_non_additive")
        current += migration_current
        # #6862 : le collecteur de santé de la grappe. Une lecture non
        # concluante (fichier absent ou périmé) garde les alertes reprises ;
        # `db_health_stale` est rendue quand le document est périmé, gardée
        # sinon (fichier absent ou illisible : rien n'est résolu).
        health_current, health_errors = db_sante.local(self.cfg, now)
        for error in health_errors:
            self.log("database health collector not conclusive (%s): "
                     "its local alerts kept" % error)
        if health_errors:
            unobserved.update(db_sante.FORWARDED)
            if not any(a.get("type") == db_sante.STALE_TYPE for a in health_current):
                unobserved.add(db_sante.STALE_TYPE)
        current += health_current
        # R2 (#10396) : même clé de cause et même version installée que la
        # passe ordinaire, pour toute alerte locale de cet hôte.
        exploitation.annotate_alerts(
            current, emitter_host=getattr(self.cfg, "host", "") or "")
        router = Router(self.cfg, None, self.ncfg)
        wanted = {key_of(a): a for a in current if a.get("type") in self.ncfg.types}
        active = self.state["active"]
        for key, alert in wanted.items():
            # #9994 : le gel apparu pendant la lecture locale arrête la
            # livraison avant le prochain envoi.
            if self._hold_tripped():
                self.log("maintenance hold raised during the pass: local delivery "
                         "stopped, nothing new sent")
                return records
            # Une source qui represse la même clé annule le tombstone de
            # résolution en attente de fusion (#3576, relecture dev4).
            self.local_resolved_keys.discard(key)
            entry = active.get(key)
            if entry is None:
                entry = active[key] = {
                    "alert": {k: alert.get(k) for k in _KEPT if alert.get(k) is not None},
                    "raised_ts": now, "human": None, "source": None, "status": "nouvelle",
                    "channels": {}}
                self._raise(entry, router, now)
            elif entry["status"] in ("nouvelle", "sans_destinataire", "sans_canal"):
                # un responsable (ou une route) a pu apparaître depuis
                self._raise(entry, router, now)
            else:
                self._retry(entry, "raised", now)
        if not unobserved:
            self._local_resolutions(wanted, now)
        else:
            # Résolution par source : un type d'une source non lue est gardé,
            # les types des sources lues se résolvent normalement (#5692).
            self._local_resolutions(wanted, now, unobserved=unobserved)
        self._prune_notified(now)
        return records

    def _local_resolutions(self, wanted: dict, now: float, *,
                           unobserved=()) -> None:
        """Résout les alertes locales que les sources ne montrent plus, et
        retente les résolutions en vol. Les autres types ne sont jamais
        touchés : la base peut simplement être non observée.

        `unobserved` (#5692) : les types dont la source n'a pas conclu ce tour
        (console illisible, base secondaire illisible) sont gardés ; les
        autres types locaux se résolvent normalement, sans quoi une source en
        panne figerait pour toujours les alertes d'une autre.

        #3576 : l'état partagé porte les alertes de console de tous les hôtes ;
        un hôte ne résout que les siennes (`alert.host`), jamais celle d'un
        autre dont la console ne dit rien ici (relecture cx1)."""
        host = getattr(self.cfg, "host", None)
        unobserved = set(unobserved)
        # Résolutions déjà en vol AVANT ce tour : seules celles-là se soldent
        # ici ; celle que `_resolved` vient d'ajouter doit atteindre la fusion
        # de l'état partagé (#3576, relecture cx1).
        before = set(self.state["resolved"])
        for key in list(self.state["active"]):
            if key in wanted:
                continue
            entry = self.state["active"][key]
            if not _local_entry_owned(entry, host):
                continue
            if entry["alert"].get("type") in unobserved:
                continue
            del self.state["active"][key]
            # #3576 (relecture dev4) : la fusion doit retirer la clé du partagé
            # même quand `_resolved` ne garde rien (acknowledged, notifiee,
            # sans_canal, type retiré) — sinon l'entrée y reste active et une
            # résolution repart à chaque tick.
            self.local_resolved_keys.add(key)
            if entry["alert"].get("type") not in self.ncfg.types:
                self.log("[%s] removed from notify.types: forgotten without resolution"
                         % entry["alert"].get("type"))
                continue
            self._resolved(key, entry, now)
        for key in list(self.state["resolved"]):
            if key not in before:
                continue
            entry = self.state["resolved"][key]
            if not _local_entry_owned(entry, host):
                continue
            if entry["alert"].get("type") in unobserved:
                continue
            self._retry(entry, "resolved", now)
            if not self._pending(entry):
                del self.state["resolved"][key]

    @staticmethod
    def _acknowledged(entry: dict, rows: list) -> bool:
        from . import alert_ack
        subjects = entry.get("ack_subjects") or [{"key": alert_ack.key_of(entry["alert"]),
                                                "severity": alert_ack.severity(entry["alert"])}]
        return all(any(r["alert_key"] == a["key"] and r["severity"] == a["severity"]
                       and r["principal"] == entry.get("human") for r in rows)
                   for a in subjects)

    def _forget_summary(self, entry: dict) -> None:
        if entry.get("status") != "resumee":
            return
        human = entry.get("human")
        bucket = self.state["summary"].get(human)
        if not bucket:
            return
        bucket = self._normalize_summary_bucket(human, bucket)
        member = self._summary_member(entry, human)
        identity = self._summary_member_id(member)
        frozen = bucket.get("frozen") or {}
        if identity in (frozen.get("raised") or {}):
            # L'alerte est dans l'épisode déjà figé : annuler l'épisode et
            # remettre ses autres membres dans le stock vivant, avec une
            # nouvelle identité (le contenu du résumé change).
            self._summary_cancel_frozen(bucket)
        members = bucket["raised"]
        if identity in members:
            del members[identity]
        else:
            # Bucket persisté avant #2395 : les identités n'y étaient pas
            # gardées. On retire un membre du même type, comme l'ancien
            # compteur, sans toucher aux identités réelles.
            for old_id, old in list(members.items()):
                if (old.get("type") == member.get("type")
                        and str(old.get("key") or "").startswith("legacy:")):
                    del members[old_id]
                    break
        if not self._summary_has_members(bucket):
            self.state["summary"].pop(human, None)

    def _mute(self, entry: dict) -> None:
        self._forget_summary(entry)
        entry.update(status="acknowledged", channels={})

    def _reconcile_orphan_groups(self, active: dict, wanted: dict, router: Router) -> None:
        """Adopt persisted per-lot deliveries before checking for resolutions.

        Keep recipient identity and successful channels: upgrading must not
        resolve/re-raise an unchanged orphan situation or resend delivered alerts.
        Multiple old alerts share the earliest raise and a single retry budget.
        """
        ranks = {"nouvelle": 0, "sans_destinataire": 1, "sans_canal": 2,
                 "resumee": 3, "envoi": 4}
        for old_key in list(active):
            entry = active[old_key]
            alert = entry["alert"]
            if alert.get("type") != "orphan_lot" or alert.get("grouped"):
                continue
            human = entry.get("human")
            if human is None:
                human, _ = router.resolve(alert)
            identity = {"type": "orphan_lot", "agent": alert.get("agent"),
                        "reason": alert.get("reason"), "responsible": human, "grouped": True}
            key = key_of(identity)
            if key not in wanted:
                continue
            active.pop(old_key)
            target = active.get(key)
            if target is None:
                target = active[key] = entry
            else:
                target["raised_ts"] = min(target["raised_ts"], entry["raised_ts"])
                if ranks.get(entry["status"], 0) > ranks.get(target["status"], 0):
                    target.update(status=entry["status"], human=entry.get("human"),
                                  source=entry.get("source"))
                for channel, state in entry.get("channels", {}).items():
                    previous = target["channels"].get(channel)
                    if previous is None or (not previous.get("ok") and
                            (state.get("ok") or state.get("attempts", 0) < previous.get("attempts", 0))):
                        target["channels"][channel] = dict(state)
            target["alert"] = {k: wanted[key].get(k) for k in _KEPT
                               if wanted[key].get(k) is not None}

    def _reconcile_decision_groups(self, active: dict, wanted: dict) -> None:
        """#10726, B de relecture : une décision répondue quitte le groupe.

        La clé d'un groupe urgent ou échu porte ses numéros : quand un membre
        disparaît (réponse, retrait), l'ensemble rétrécit. Adopter l'entrée
        active pour le groupe réduit garde la livraison acquise — la réponse
        reste silencieuse (L124) au lieu de repousser le groupe restant. Un
        nouveau membre, lui, élargit l'ensemble : la clé neuve n'est pas
        adoptée et la poussée part, avec le groupe complet pour contexte.
        """
        for new_key, alert in list(wanted.items()):
            if new_key in active:
                continue
            if not (alert.get("type") in ("decision_pending", "decision_overdue")
                    and alert.get("grouped")):
                continue
            new_ids = {int(i) for i in alert.get("decisions") or ()}
            if not new_ids:
                continue
            for old_key in list(active):
                entry = active[old_key]
                old = entry.get("alert") or {}
                if (old.get("type") != alert.get("type")
                        or old.get("responsible") != alert.get("responsible")
                        or not old.get("grouped")):
                    continue
                if (alert.get("responsible") is None
                        and old.get("agent") != alert.get("agent")):
                    continue
                old_ids = {int(i) for i in old.get("decisions") or ()}
                if not new_ids <= old_ids:
                    continue
                active.pop(old_key)
                entry["key"] = new_key
                if entry.get("status") == "acknowledged":
                    # le groupe a déjà été accusé : pas de nouvelle poussée
                    # pour un membre qui le quitte.
                    entry.update(status="notifiee", channels={})
                entry["alert"] = {k: alert.get(k) for k in _KEPT
                                  if alert.get(k) is not None}
                active[new_key] = entry
                break

    # -- issues GitHub des lots (L126) ------------------------------------------
    def _github_issues(self, db, now: float) -> None:
        """Reconcile configured capacity forecasts, then GitHub issues.

        Chaque lot a son issue GitHub, tenue par ameesh : la projection
        tourne ici, sur l'hôte que désigne la clé `github` de la configuration
        (`plan_github.Projector`). Sans cette clé, seule la capacité passe ;
        une erreur (GitHub,
        `gh`, base) est journalisée et ne touche jamais aux alertes."""
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        from . import capacity_replan
        capacity_replan.tick(self.cfg, db, now=now, dry_run=self.dry_run, log=self.log)
        if not getattr(self.cfg, "github", None):
            return
        from . import plan_github
        try:
            if self._projector is None:
                self._projector = plan_github.Projector(
                    self.cfg, dry_run=self.dry_run, log=self.log, clock=self.clock)
            self._projector.tick(db, now)
        except Exception as exc:  # noqa: BLE001 - jamais fatal au passage des alertes
            self.log("GitHub issues: pass failed (%s)" % _clean(exc, 200))

    def _github_inputs(self, db, now: float) -> None:
        """#2845: feed external issues/comments to the canonical watcher.

        The watched repositories and cadences come from the canon's
        ``github_watch`` cards, not from the host's ``github`` key: a role
        timer on a candidate host must collect them even when that key is
        absent (#3327). The watcher's own host gate (``role_run``) decides
        whether this host may run.
        """
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        from . import github_watch
        try:
            if self._github_watcher is None:
                self._github_watcher = github_watch.Watcher(
                    self.cfg, dry_run=self.dry_run, log=self.log)
            self._github_watcher.tick(db, now)
        except Exception as exc:
            self.log("GitHub watch: pass failed (%s)" % _clean(exc, 200))

    # -- échecs de CI au courrier de l'agent du lot (L161c) ----------------------
    def _ci_failures(self, db) -> None:
        """Le relevé de la CI (`ci.Watcher`), sur le même hôte désigné que les
        issues (`github.host`). Une erreur est journalisée, jamais fatale."""
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        if not getattr(self.cfg, "github", None):
            return
        from . import ci
        try:
            if self._ci_watcher is None:
                self._ci_watcher = ci.Watcher(self.cfg, dry_run=self.dry_run, log=self.log,
                                              clock=self.clock)
            for record in self._ci_watcher.tick(db):
                self.log(ci.describe(record))
        except Exception as exc:  # noqa: BLE001 - jamais fatal au passage des alertes
            self.log("CI: poll failed (%s)" % _clean(exc, 200))

    # -- cohérence du backlog (#4172) ---------------------------------------
    def _coherence(self, db, now: float) -> None:
        """La passe de cohérence du backlog, sous le bail du rôle élu.

        #4172 : elle ferme les constats déterministes (déjà fait, obsolète)
        avec leur justification dans le journal du lot, et envoie UN digest
        par projet au PO pour les doublons et les contradictions. Le service
        complet ne la lance jamais : elle n'est admise que sous `ameesh role
        run`, où le bail désigne un seul hôte.
        """
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        from . import backlog_coherence
        if not (os.environ.get("AMEESH_ROLE") or "").strip():
            raise backlog_coherence.CoherenceError(
                "coherence pass refused: run it under the elected role "
                "(`ameesh role run <role> -- ameesh notify --once --only "
                "coherence`), never from the full notifier")
        reports = backlog_coherence.tick(
            self.cfg, db, now=now, apply=not self.dry_run, log=self.log)
        errors = [report["error"] for report in reports if report.get("error")]
        if errors:
            raise backlog_coherence.CoherenceError(
                "coherence pass incomplete: %s" % "; ".join(errors)[:500])

    # -- empreintes d'échec (canon §16, #3885) --------------------------------
    def _fingerprints(self, db, now: float) -> None:
        """La passe des empreintes d'échec : un lot par empreinte nouvelle.

        #3885 : elle n'existe QUE sous `ameesh role run` (le détenteur du bail
        lit la source avec un jeton en lecture seule). Le service complet ne
        l'exécute jamais ; un `--only fingerprints` lancé hors du rôle refuse
        explicitement, comme une source sans jeton.
        """
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        from . import fingerprints
        if not (os.environ.get("AMEESH_ROLE") or "").strip():
            raise fingerprints.FingerprintError(
                "fingerprints pass refused: run it under the elected role "
                "(`ameesh role run <role> -- ameesh notify --once --only "
                "fingerprints`), never from the full notifier")
        results = fingerprints.tick(self.cfg, db, now=now, log=self.log)
        for result in results:
            self.log("fingerprints %s: lot #%d %s (occurrences %d, users %d)"
                     % (result.get("project"), result["lot"],
                        "opened" if result.get("created") else "noted",
                        result.get("occurrences", 0), result.get("users", 0)))

    # -- prise automatique (L119, décision 0037) ------------------------------
    def _auto_take(self, db, current: list, now: float) -> None:
        if self._hold_tripped():
            return
        from . import backlog, planned_waits
        refusals = []
        try:
            # #7940 N2 : une seule lecture des routes humaines pour la passe.
            with planned_waits.human_routes_cache():
                taken = backlog.auto_take(self.cfg, db, now=now, alerts=current,
                                          dry_run=self.dry_run, refusals=refusals,
                                          **self.take)
        except db_mod.DbError:
            raise
        except Exception as exc:     # la prise ne fait jamais tomber les alertes
            self.log("auto-take failed: %s" % _clean(exc, 200))
            return
        if refusals:
            # #11795 : paquet installé incompatible avec `requires_ameesh` du
            # canon — motif visible, une ligne par changement.
            message = "auto-take refused: %s" % refusals[0].get(
                "detail", "version incompatible")
            if message != getattr(self, "_take_refusal_message", ""):
                self.log(message)
                self._take_refusal_message = message
        else:
            previous = getattr(self, "_take_refusal_message", "")
            if isinstance(previous, str) and previous:
                self.log("auto-take allowed: installed ameesh satisfies "
                         "canon requires_ameesh")
                self._take_refusal_message = ""
        for take in taken:
            item = take["item"]
            entry = {"alert": {"type": "auto_take", "agent": take["agent"],
                               "lot": int(item["id"]), "title": item.get("title")},
                     "human": None,
                     "source": {"lot": "lot de l'équipe",
                                "review": "relecture proposée",
                                "correction": "correction proposée"}.get(
                                    take.get("kind"), "file d'amélioration")}
            self._record("auto_take", entry, "a_blanc" if self.dry_run else "prise", {})
        # #8119 : le journal des refus de L165, une note par élément et par
        # heure ; le pilote est alerté quand un élément démarrable reste sans
        # preneur. En a-blanc, le journal n'écrit rien.
        if not self.dry_run:
            from . import take_refusals
            try:
                take_refusals.journal(self.cfg, db, now=now)
                if not self._take_history_done:
                    self._take_history_done = True
                    take_refusals.journal_history(self.cfg, db, now=now)
            except db_mod.DbError:
                raise
            except Exception as exc:  # le journal ne fait pas tomber les alertes
                self.log("take refusal journal failed: %s" % _clean(exc, 200))
            # #10764 : à l'échéance d'un hold qui déclare une attente owner ou
            # bureau, le lot reste tenu et le pilote est réveillé au lieu de
            # rouvrir la prise libre ; un courrier par échéance.
            try:
                for wake in take_refusals.wake_human_holds(
                        self.cfg, db, now=now):
                    self.log("human-wait hold wake: lot #%d -> %s (%s: %s)"
                             % (int(wake["lot"]),
                                ", ".join(wake.get("recipients") or ()),
                                wake.get("executor"), wake.get("gesture")))
            except db_mod.DbError:
                raise
            except Exception as exc:  # le réveil ne fait pas tomber les alertes
                self.log("human-wait hold wake failed: %s" % _clean(exc, 200))

    def _queue_fill(self, db, now: float) -> None:
        """#3256 A : le lot de découpage d'un projet dont la file est vide alors
        que la capacité est là ; repli de l'auditeur, sommeil et réveil."""
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        from . import file_decoupage
        try:
            gestures = file_decoupage.run(self.cfg, db, now=now, state=self.state,
                                          dry_run=self.dry_run)
        except db_mod.DbError:
            raise
        except Exception as exc:     # le découpage ne fait jamais tomber les alertes
            self.log("queue fill failed: %s" % _clean(exc, 200))
            return
        for gesture in gestures:
            entry = {"alert": {"type": "queue_fill_" + gesture["kind"],
                               "lot": gesture.get("lot"),
                               "project": gesture.get("project")},
                     "human": None, "source": "file remplie (#3256 A)"}
            self._record("queue_fill", entry, "a_blanc" if self.dry_run else "geste", {})
        # #11299 : goulot de l'exécutant externe — au-delà du seuil, tâche
        # « répartir » au pilote, une fois par jour et par projet.
        from . import goulot_externe
        try:
            bottlenecks = goulot_externe.run(self.cfg, db, now=now,
                                             dry_run=self.dry_run)
        except db_mod.DbError:
            raise
        except Exception as exc:     # la mesure ne fait jamais tomber les alertes
            self.log("external bottleneck failed: %s" % _clean(exc, 200))
            return
        for gesture in bottlenecks:
            entry = {"alert": {"type": "external_bottleneck",
                               "lot": gesture.get("lot") or gesture.get("oldest"),
                               "project": gesture.get("project")},
                     "human": None, "source": "goulot de l'exécutant externe (#11299)"}
            self._record("queue_fill", entry, "a_blanc" if self.dry_run else "geste", {})

    # -- §4 (owner 14/10/2026) : limite d'en-cours -----------------------------
    def _wip_sweep(self, db, now: float) -> None:
        """Rend à la file le surplus des agents au-dessus du plafond (§4).
        Sans `--wip-apply` — et sous le `--dry-run` global — le passage ne rend
        rien : il ne fait que relever (`a_blanc`)."""
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        from . import wip as wip_mod
        dry = bool(self.dry_run or not self.wip.get("apply"))
        try:
            returned = wip_mod.sweep(self.cfg, db, dry_run=dry,
                                     limit=int(self.wip.get("limit") or 0))
        except db_mod.DbError:
            raise
        except Exception as exc:     # le balayage ne fait jamais tomber les alertes
            self.log("WIP sweep failed: %s" % _clean(exc, 200))
            return
        for row in returned:
            item = row["item"]
            entry = {"alert": {"type": "wip_return", "agent": row["agent"],
                               "lot": int(item["id"]), "title": item.get("title")},
                     "human": None, "source": "limite d'en-cours (§4)"}
            self._record("wip_return", entry, "a_blanc" if dry else "rendu", {})

    def _unstarted_sweep(self, db, now: float) -> None:
        """#11709 : rend à la file les lots d'intake attribués à un agent au
        repos, jamais démarrés depuis 2 h ; l'hôte qui les portait ne les
        compte plus (`host_idle`)."""
        if db is None or self._hold_tripped():
            return
        from . import unstarted
        try:
            returned = unstarted.sweep(self.cfg, db, now=now,
                                       dry_run=self.dry_run)
        except db_mod.DbError:
            raise
        except Exception as exc:     # le balayage ne fait jamais tomber les alertes
            self.log("unstarted sweep failed: %s" % _clean(exc, 200))
            return
        for row in returned:
            item = row["item"]
            entry = {"alert": {"type": "unstarted_return", "agent": row["agent"],
                               "lot": int(item["id"]), "title": item.get("title")},
                     "human": None,
                     "source": "lot attribué non démarré (2 h)"}
            self._record("unstarted_return", entry,
                         "a_blanc" if self.dry_run else "rendu", {})

    def _budget_handoff(self, db, now: float) -> None:
        if self._hold_tripped():
            return
        from . import handoff
        try:
            moved = handoff.budget_handoff(self.cfg, db, now=now, dry_run=self.dry_run,
                                           **self.handoff)
        except db_mod.DbError:
            raise
        except Exception as exc:     # la reprise ne fait jamais tomber les alertes
            self.log("budget handoff failed: %s" % _clean(exc, 200))
            return
        for move in moved:
            item = move["item"]
            queued = bool(move.get("queued"))
            entry = {"alert": {"type": "budget_handoff", "agent": move["agent"],
                               "lot": int(item["id"]), "title": item.get("title")},
                     "human": None, "source": "pause budget de %s" % move["previous"]}
            self._record("budget_handoff", entry,
                         "a_blanc" if self.dry_run else ("rendu" if queued else "prise"), {})

    # -- registre des notifications (#2395) ------------------------------------
    @staticmethod
    def _notified_id(entry: dict, human: str) -> str:
        """Identité du registre : la clé de l'alerte (elle porte la raison,
        donc le niveau), la sévérité, l'humain et le `since` de l'épisode (pas
        toujours dans la clé, #845). Une même alerte
        qui se résout puis revient ne repart pas ; une escalade de niveau a
        une autre identité et part bien."""
        key = entry.get("key") or key_of(entry["alert"])
        identity = _notification_id(key, _entry_severity(entry), human,
                                    _since_of(entry["alert"]))
        revision = entry["alert"].get("app_revision")
        if entry["alert"].get("type") == app_alerts.ALERT_TYPE and int(revision or 1) > 1:
            return json.dumps([identity, int(revision)], ensure_ascii=False)
        return identity

    def _already_notified(self, entry: dict, human: str) -> bool:
        return self._notified_id(entry, human) in (self.state.get("notified") or {})

    def _mark_notified(self, entry: dict, now: float) -> None:
        human = entry.get("human")
        if not human or _since_of(entry["alert"]) is None:
            # sans `since`, l'épisode n'a pas d'identité : un retour après
            # résolution repart, comme avant #2395
            return
        self.state.setdefault("notified", {})[
            self._notified_id(entry, human)] = round(float(now), 3)

    def _prune_notified(self, now: float) -> None:
        ledger = self.state.get("notified") or {}
        kept = {key: ts for key, ts in ledger.items()
                if now - float(ts) < NOTIFIED_RETENTION_S}
        if len(kept) > NOTIFIED_MAX:
            newest = sorted(kept.items(), key=lambda item: float(item[1]))[-NOTIFIED_MAX:]
            kept = dict(newest)
        self.state["notified"] = kept
        # #3536 : même rétention pour le registre des replis de canal
        fallback = self.state.get("fallback") or {}
        kept = {key: ts for key, ts in fallback.items()
                if now - float(ts) < NOTIFIED_RETENTION_S}
        if len(kept) > NOTIFIED_MAX:
            newest = sorted(kept.items(), key=lambda item: float(item[1]))[-NOTIFIED_MAX:]
            kept = dict(newest)
        self.state["fallback"] = kept

    def _auth_blocked_closure_state(self) -> dict:
        closures = self.state.get("auth_blocked_closures")
        if not isinstance(closures, dict):
            closures = self.state["auth_blocked_closures"] = {}
        return closures

    @staticmethod
    def _auth_blocked_lot_shared(lot_id: int, active, journal) -> bool:
        """Le lot est-il encore porté par un autre épisode actif/journalisé ?"""
        for other in (active or {}).values():
            if not isinstance(other, dict):
                continue
            try:
                if int((other.get("alert") or {}).get("lot")) == lot_id:
                    return True
            except (TypeError, ValueError):
                continue
        for other in (journal or {}).values():
            if isinstance(other, dict):
                try:
                    if int(other.get("lot")) == lot_id:
                        return True
                except (TypeError, ValueError):
                    continue
        return False

    @staticmethod
    def _auth_blocked_closure_alert(alert: dict) -> dict:
        """Champs bornés suffisants pour la note de résolution durable."""
        from . import auth_blocked_lots
        kept = ("type", "lot", "cause_key", "agent", "host", "harness",
                "account", "project")
        stored = {name: alert.get(name) for name in kept
                  if alert.get(name) is not None}
        stored["type"] = "auth_blocked"
        if not stored.get("cause_key"):
            stored["cause_key"] = auth_blocked_lots.source_for(alert)
        return stored

    def _auth_blocked_pending_state(self) -> dict:
        pending = self.state.get("auth_blocked_pending")
        if not isinstance(pending, dict):
            pending = self.state["auth_blocked_pending"] = {}
        return pending

    @staticmethod
    def _auth_blocked_pending_alert(alert: dict) -> dict:
        """Champs bornés nécessaires au rattachement et aux événements."""
        kept = ("type", "project", "agent", "host", "harness", "account",
                "responsible", "since", "detail", "cause_key",
                "observed_version", "emitter_host", "lot")
        stored = {name: alert.get(name) for name in kept
                  if alert.get(name) is not None}
        stored["type"] = "auth_blocked"
        return stored

    @staticmethod
    def _auth_blocked_pending_with_lot(record: dict) -> dict:
        alert = dict(record.get("alert") or {})
        alert["type"] = "auth_blocked"
        lot = record.get("lot")
        if lot is not None:
            try:
                alert["lot"] = int(lot)
            except (TypeError, ValueError):
                pass
        return alert

    def _queue_auth_blocked_pending(self, alert: dict, now=None,
                                    episode_ref=None) -> None:
        from . import auth_blocked_lots
        key = key_of(alert)
        pending = self._auth_blocked_pending_state()
        record = pending.get(key)
        snapshot = self._auth_blocked_pending_alert(alert)
        ref = episode_ref or auth_blocked_lots.episode_ref(alert, key=key)
        if not isinstance(record, dict):
            if now is None:
                clock = getattr(self, "clock", None)
                now = clock() if callable(clock) else time.time()
            pending[key] = {
                "key": key,
                "alert": snapshot,
                "lot": None,
                "resolved": False,
                "queued_ts": float(now),
                "episode_ref": ref,
            }
            self.delivery_dirty = True
            return
        changed = False
        if not record.get("episode_ref"):
            record["episode_ref"] = ref
            changed = True
        if record.get("alert") != snapshot:
            record["alert"] = snapshot
            changed = True
        if changed:
            self.delivery_dirty = True

    def _mark_auth_blocked_pending_resolved(self, key, alert, now=None) -> None:
        from . import auth_blocked_lots
        pending = self._auth_blocked_pending_state()
        record = pending.get(key)
        snapshot = self._auth_blocked_pending_alert(alert)
        if isinstance(record, dict):
            merged = dict(record.get("alert") or {})
            merged.update(snapshot)
            snapshot = merged
        if not isinstance(record, dict):
            if now is None:
                clock = getattr(self, "clock", None)
                now = clock() if callable(clock) else time.time()
            record = {"key": key, "alert": snapshot, "lot": None,
                      "resolved": False, "queued_ts": float(now),
                      "episode_ref": auth_blocked_lots.episode_ref(alert)}
            pending[key] = record
        if not record.get("episode_ref"):
            record["episode_ref"] = auth_blocked_lots.episode_ref(alert)
        if record.get("alert") != snapshot:
            record["alert"] = snapshot
        if alert.get("lot") is not None and record.get("lot") is None:
            try:
                record["lot"] = int(alert.get("lot"))
            except (TypeError, ValueError):
                pass
        if not record.get("resolved"):
            record["resolved"] = True
            if now is None:
                clock = getattr(self, "clock", None)
                now = clock() if callable(clock) else time.time()
            record["resolved_ts"] = float(now)
        self.delivery_dirty = True

    def _resume_auth_blocked_pending(self, db, router, now, current=None) -> None:
        """#10847 : reprend les épisodes auth_blocked dont le lot manque.

        Un épisode disparu avant le rattachement reste dû dans l'état : il
        est marqué résolu puis, dès qu'un humain et une base le permettent,
        le lot est créé, `alert.raised` puis `alert.resolved` sont écrits
        avec son lot et le lot est clos. Idempotent : les événements déjà
        écrits pour cette clé et ce lot ne sont pas rejoués."""
        if self.dry_run or db is None or not self._effects_open():
            return
        pending = self.state.get("auth_blocked_pending")
        if not isinstance(pending, dict) or not pending:
            return
        from . import auth_blocked_lots
        active = self.state.get("active")
        active = active if isinstance(active, dict) else {}
        journal = self.state.get("alert_journal")
        journal = journal if isinstance(journal, dict) else {}
        current_keys = {key_of(alert) for alert in (current or ())
                        if isinstance(alert, dict)
                        and alert.get("type") == "auth_blocked"}
        closing = set()
        for key, record in self._auth_blocked_closure_state().items():
            value = record.get("lot") if isinstance(record, dict) else key
            try:
                closing.add(int(value))
            except (TypeError, ValueError):
                continue
        changed = False
        for key in list(pending):
            record = pending.get(key)
            if not isinstance(record, dict):
                pending.pop(key, None)
                changed = True
                continue
            if not record.get("resolved"):
                if key in active or key in journal or key in current_keys:
                    continue
                record["resolved"] = True
                record["resolved_ts"] = float(now)
                changed = True
            alert = self._auth_blocked_pending_with_lot(record)
            ref = record.get("episode_ref")
            if not isinstance(ref, str) or not ref:
                ref = auth_blocked_lots.episode_ref(alert, key=key)
                record["episode_ref"] = ref
                changed = True
            lot_id = record.get("lot")
            if lot_id is None:
                try:
                    created = auth_blocked_lots.ensure_lot(
                        db, alert, cfg=self.cfg, router=router, now=now,
                        log=self.log, closing=closing, episode=ref)
                except Exception as exc:  # noqa: BLE001 — reprise ultérieure
                    self.log("[auth_blocked] pending lot not created: %s"
                             % _clean(_scrub(exc, ()), 160))
                    continue
                if not created:
                    continue
                lot_id = int(created["lot"])
                record["lot"] = lot_id
                alert["lot"] = lot_id
                changed = True
            else:
                try:
                    lot_id = int(lot_id)
                except (TypeError, ValueError):
                    pending.pop(key, None)
                    changed = True
                    continue
                alert["lot"] = lot_id
            try:
                if not self._event(db, "alert.raised", key, alert):
                    continue
                if not self._event(db, "alert.resolved", key, alert):
                    continue
            except Exception as exc:  # noqa: BLE001 — reprise ultérieure
                self.log("[auth_blocked] pending events not written: %s"
                         % _clean(_scrub(exc, ()), 160))
                continue
            self._close_auth_blocked_lot(db, alert, active, now, journal=journal)
            pending.pop(key, None)
            changed = True
        if changed:
            self.delivery_dirty = True

    def _link_auth_blocked_lots(self, db, current, router, now) -> set:
        """#10847 : lie chaque alerte auth_blocked courante à un lot de suivi.

        Réutilise le lot déjà porté par l'entrée active ou le journal (même
        épisode), sinon `ensure_lot` retrouve le lot ouvert de la cause ou
        ouvre une récidive. Un lot dont la clôture est en attente n'est
        jamais réutilisé. Un échec inscrit l'épisode dans l'état durable
        (`auth_blocked_pending`) et le rend différé : la notification humaine
        part quand même, mais aucun événement sans lot n'est écrit ; la
        reprise se fait à la passe suivante, même si l'alerte a disparu."""
        if self.dry_run or db is None or not self._effects_open():
            return set()
        from . import auth_blocked_lots
        active = self.state.get("active")
        active = active if isinstance(active, dict) else {}
        journal = self.state.get("alert_journal")
        journal = journal if isinstance(journal, dict) else {}
        pending = self._auth_blocked_pending_state()
        closing = set()
        for key, record in self._auth_blocked_closure_state().items():
            value = record.get("lot") if isinstance(record, dict) else key
            try:
                closing.add(int(value))
            except (TypeError, ValueError):
                continue
        bound = {}
        deferred = set()
        for alert in current or ():
            if not isinstance(alert, dict) or alert.get("type") != "auth_blocked":
                continue
            key = key_of(alert)
            if key in bound:
                alert["lot"] = bound[key]
                continue
            if key in deferred:
                continue
            pending_record = pending.get(key)
            if (isinstance(pending_record, dict)
                    and pending_record.get("resolved")):
                deferred.add(key)
                continue
            entry = active.get(key)
            saved = journal.get(key)
            saved = saved if isinstance(saved, dict) else None
            existing = None
            if isinstance(entry, dict):
                existing = (entry.get("alert") or {}).get("lot")
            if existing is None and saved is not None:
                existing = saved.get("lot")
            ref = None
            if isinstance(pending_record, dict):
                ref = pending_record.get("episode_ref")
            if not isinstance(ref, str) or not ref:
                ref = auth_blocked_lots.episode_ref(alert, key=key)
            try:
                if existing is not None:
                    lot_id = int(existing)
                else:
                    created = auth_blocked_lots.ensure_lot(
                        db, alert, cfg=self.cfg, router=router, now=now,
                        log=self.log, closing=closing, episode=ref)
                    lot_id = int(created["lot"]) if created else None
            except Exception as exc:  # noqa: BLE001 — la passe continue
                self.log("[auth_blocked] follow-up lot not linked: %s"
                         % _clean(_scrub(exc, ()), 160))
                self._queue_auth_blocked_pending(alert, now, episode_ref=ref)
                deferred.add(key)
                continue
            if lot_id is None:
                self._queue_auth_blocked_pending(alert, now, episode_ref=ref)
                deferred.add(key)
                continue
            alert["lot"] = lot_id
            bound[key] = lot_id
            if isinstance(entry, dict):
                entry.setdefault("alert", {})["lot"] = lot_id
            if saved is not None:
                saved["lot"] = lot_id
            if isinstance(pending_record, dict):
                pending_record["episode_ref"] = ref
                pending_record["lot"] = lot_id
                pending_record["alert"] = self._auth_blocked_pending_alert(alert)
                self.delivery_dirty = True
                try:
                    written = self._event(db, "alert.raised", key, alert)
                except Exception as exc:  # noqa: BLE001 — reprise ultérieure
                    self.log("[auth_blocked] pending raised not written: %s"
                             % _clean(_scrub(exc, ()), 160))
                    written = False
                if written:
                    pending.pop(key, None)
        return deferred

    def _link_tmp_unowned_lots(self, db, current, now) -> None:
        """#11618 : lie chaque `tmp_unowned` de plus de 7 jours à son lot.

        Le lot est déterministe par `(hôte, chemin)` et assigné à un agent
        vivant de l'hôte du chemin ; sans agent vivant, `ensure_lot` ne crée
        rien et le brief retombe sur le bureau (`alert_briefs`). Un échec
        passager est simplement retenté à la passe suivante ; l'alerte reste
        inchangée et son identité (`key_of`) ignore le `lot` rattaché.
        """
        if self.dry_run or db is None or not self._effects_open():
            return
        from . import tmp_unowned_lots
        due = [alert for alert in (current or ())
               if isinstance(alert, dict)
               and alert.get("type") == "tmp_unowned"
               and tmp_unowned_lots.is_due(alert, now)]
        if not due:
            return
        try:
            listing = storage.of(db).operations.listing()
            closed = tmp_unowned_lots._closed_hosts(db)
        except Exception as exc:  # noqa: BLE001 — pas de lot sans registre lisible
            self.log("[tmp_unowned] registry unreadable, no lot linked (%s)"
                     % type(exc).__name__)
            return
        active = self.state.get("active")
        active = active if isinstance(active, dict) else {}
        journal = self.state.get("alert_journal")
        journal = journal if isinstance(journal, dict) else {}
        for alert in due:
            key = key_of(alert)
            entry = active.get(key)
            saved = journal.get(key)
            existing = None
            if isinstance(entry, dict):
                existing = (entry.get("alert") or {}).get("lot")
            if existing is None and isinstance(saved, dict):
                existing = saved.get("lot")
            lot_id = None
            if existing is not None:
                try:
                    lot_id = int(existing)
                except (TypeError, ValueError):
                    lot_id = None
            if lot_id is None:
                try:
                    linked = tmp_unowned_lots.ensure_lot(
                        db, alert, listing=listing, closed_hosts=closed,
                        cfg=self.cfg, now=now, actor=work.SYSTEM_SENDER,
                        log=self.log)
                except Exception as exc:  # noqa: BLE001 — la passe continue
                    self.log("[tmp_unowned] lot not linked: %s"
                             % _clean(_scrub(exc, ()), 160))
                    linked = None
                if not linked:
                    continue
                lot_id = int(linked["lot"])
            alert["lot"] = lot_id
            if isinstance(entry, dict):
                stored_alert = entry.setdefault("alert", {})
                stored_alert["lot"] = lot_id
                for field in ("host", "path", "since"):
                    if alert.get(field) is not None:
                        stored_alert.setdefault(field, alert[field])
            if isinstance(saved, dict):
                saved["lot"] = lot_id
                for field in ("host", "path", "since"):
                    if alert.get(field) is not None:
                        saved.setdefault(field, alert[field])

    def _tmp_unowned_closure_state(self) -> dict:
        closures = self.state.get("tmp_unowned_closures")
        if not isinstance(closures, dict):
            closures = self.state["tmp_unowned_closures"] = {}
        return closures

    @staticmethod
    def _tmp_unowned_closure_key(alert: dict, source: str, lot_id) -> str:
        if source:
            return source
        if lot_id:
            return "tmp_unowned:lot:%d" % int(lot_id)
        return ""

    @staticmethod
    def _tmp_unowned_closure_alert(alert: dict) -> dict:
        stored = {"type": "tmp_unowned"}
        for field in ("host", "path", "lot", "since", "agent"):
            if alert.get(field) is not None:
                stored[field] = alert.get(field)
        return stored

    def _close_tmp_unowned_lot(self, db, alert, now=None) -> None:
        """#11618 : met en attente durable la clôture d'un `tmp_unowned`.

        L'intention est écrite dans l'état avant la tentative (source
        `hôte+chemin` si connue, sinon lot), puis reprise à chaque passe
        jusqu'à un résultat terminal — y compris quand l'épisode résolu
        n'avait pas de `lot` lié. Une panne transitoire ne perd donc jamais
        la clôture.
        """
        if self.dry_run or db is None or not self._effects_open():
            return
        if not isinstance(alert, dict) or alert.get("type") != "tmp_unowned":
            return
        from . import tmp_unowned_lots
        source = tmp_unowned_lots.source_for(alert)
        lot_id = None
        if alert.get("lot") is not None:
            try:
                lot_id = int(alert.get("lot"))
            except (TypeError, ValueError):
                lot_id = None
            if lot_id is not None and lot_id <= 0:
                lot_id = None
        key = self._tmp_unowned_closure_key(alert, source, lot_id)
        if not key:
            return
        closures = self._tmp_unowned_closure_state()
        if key not in closures:
            if now is None:
                clock = getattr(self, "clock", None)
                now = clock() if callable(clock) else time.time()
            closures[key] = {
                "alert": self._tmp_unowned_closure_alert(alert),
                "source": source,
                "lot": lot_id,
                "queued_ts": float(now),
            }
            self.delivery_dirty = True
        self._flush_tmp_unowned_lot_closures(db, now)

    def _flush_tmp_unowned_lot_closures(self, db, now=None) -> None:
        """#11618 : reprend les clôtures de lots tmp_unowned en attente.

        Idempotent : un lot déjà terminal (ou absent) est retiré sans
        nouvelle note ; une erreur de lecture ou de clôture (`retry`)
        conserve l'intention pour la passe suivante.
        """
        if self.dry_run or db is None or not self._effects_open():
            return
        closures = self.state.get("tmp_unowned_closures")
        if not isinstance(closures, dict) or not closures:
            return
        from . import tmp_unowned_lots
        changed = False
        for key in list(closures):
            record = closures.get(key)
            if not isinstance(record, dict):
                closures.pop(key, None)
                changed = True
                continue
            alert = record.get("alert")
            alert = dict(alert) if isinstance(alert, dict) else {}
            alert["type"] = "tmp_unowned"
            if alert.get("host") is None and record.get("host") is not None:
                alert["host"] = record.get("host")
            if alert.get("path") is None and record.get("path") is not None:
                alert["path"] = record.get("path")
            if alert.get("lot") is None and record.get("lot") is not None:
                alert["lot"] = record.get("lot")
            if not alert.get("host") and not alert.get("path") \
                    and alert.get("lot") is None:
                closures.pop(key, None)
                changed = True
                continue
            try:
                status = tmp_unowned_lots.resolve_lot(
                    db, alert, now=now, log=self.log)
            except Exception as exc:  # noqa: BLE001 — la passe continue
                self.log("[tmp_unowned] lot not closed: %s"
                         % _clean(_scrub(exc, ()), 160))
                continue
            if status in ("closed", "terminal"):
                closures.pop(key, None)
                changed = True
                if status == "closed":
                    self.log("[tmp_unowned] lot closed for %s"
                             % _clean(str(alert.get("path")
                                           or alert.get("lot") or ""), 120))
        if changed:
            self.delivery_dirty = True

    def _close_auth_blocked_lot(self, db, alert, active=None, now=None,
                                journal=None) -> None:
        """#10847 : met en attente durable la clôture d'un lot auth_blocked.

        Ne planifie pas la clôture si un autre épisode actif (ou une autre
        entrée du journal) porte encore le même lot : l'alerte commune reste
        ouverte tant qu'un épisode vit. L'intention est écrite dans l'état
        (lot → alerte de résolution) avant la tentative de clôture, puis
        reprise à chaque passe jusqu'à un résultat terminal.
        """
        if self.dry_run or db is None or not self._effects_open():
            return
        if not isinstance(alert, dict) or alert.get("type") != "auth_blocked":
            return
        try:
            lot_id = int(alert.get("lot"))
        except (TypeError, ValueError):
            return
        if lot_id <= 0:
            return
        if active is None:
            active = self.state.get("active")
        if journal is None:
            journal = self.state.get("alert_journal")
        if self._auth_blocked_lot_shared(lot_id, active, journal):
            return
        closures = self._auth_blocked_closure_state()
        key = str(lot_id)
        if key not in closures:
            if now is None:
                clock = getattr(self, "clock", None)
                now = clock() if callable(clock) else time.time()
            closures[key] = {
                "lot": lot_id,
                "alert": self._auth_blocked_closure_alert(alert),
                "queued_ts": float(now),
            }
            self.delivery_dirty = True
        self._flush_auth_blocked_lot_closures(db, now)

    def _flush_auth_blocked_lot_closures(self, db, now=None) -> None:
        """#10847 : reprend les clôtures de lots auth_blocked en attente.

        Idempotent : un lot déjà terminal est retiré sans nouvelle note ni
        événement ; une erreur de lecture ou de clôture conserve l'intention
        pour la passe suivante. Un lot encore porté par un autre épisode
        actif ou journalisé reste ouvert jusqu'à la résolution de celui-ci.
        """
        if self.dry_run or db is None or not self._effects_open():
            return
        closures = self.state.get("auth_blocked_closures")
        if not isinstance(closures, dict) or not closures:
            return
        from . import auth_blocked_lots
        active = self.state.get("active")
        journal = self.state.get("alert_journal")
        changed = False
        for key in list(closures):
            record = closures.get(key)
            if not isinstance(record, dict):
                closures.pop(key, None)
                changed = True
                continue
            alert = record.get("alert")
            if not isinstance(alert, dict):
                closures.pop(key, None)
                changed = True
                continue
            if alert.get("lot") is None:
                alert = dict(alert, lot=record.get("lot", key))
            try:
                lot_id = int(alert.get("lot"))
            except (TypeError, ValueError):
                closures.pop(key, None)
                changed = True
                continue
            if lot_id <= 0 or str(lot_id) != str(key):
                closures.pop(key, None)
                changed = True
                continue
            if self._auth_blocked_lot_shared(lot_id, active, journal):
                continue
            try:
                status = auth_blocked_lots.resolve_lot(
                    db, alert, now=now, log=self.log)
            except Exception as exc:  # noqa: BLE001 — la passe continue
                self.log("[auth_blocked] follow-up lot #%s not closed: %s"
                         % (lot_id, _clean(_scrub(exc, ()), 160)))
                continue
            if status in ("closed", "terminal"):
                closures.pop(key, None)
                changed = True
        if changed:
            self.delivery_dirty = True

    # -- levée ----------------------------------------------------------------
    def _event(self, db, kind: str, key: str, alert: dict) -> bool:
        """L85: the alert in the event log (`GET /api/v1/events`); a base
        error is said, never fatal to the pass.

        Rend `True` quand l'événement est écrit, `False` sinon : le journal
        général s'en sert pour ne garder son état qu'après une écriture
        acquise (#10762)."""
        if self.dry_run or db is None or not self._effects_open():
            return False
        from . import events
        data = {name: alert.get(name) for name in ("agent", "lot", "host")
                if alert.get(name) is not None}
        # R2 (#10396) : une valeur absente ou vide reste inconnue, jamais
        # recopiée comme un identifiant de diagnostic.
        for name in ("cause_key", "observed_version", "emitter_host"):
            value = alert.get(name)
            if value not in (None, ""):
                data[name] = value
        try:
            if (alert.get("type") == "auth_blocked"
                    and alert.get("lot") is not None
                    and events.alert_event_exists(db, kind, key,
                                                  alert.get("lot"))):
                return True
            events.record(db, kind, ("alert:%s" % alert.get("type"))[:300],
                          project=alert.get("project"), alert=alert.get("type"), key=key,
                          **data)
        except Exception as exc:  # noqa: BLE001 — the notification goes on
            self.log("event %s not recorded: %s" % (kind, type(exc).__name__))
            return False
        return True

    def _journal_alerts(self, db, current: list, deferred=None) -> None:
        """#10762: `alert.raised` / `alert.resolved` for every alert raised by
        the pass, not only for those delivered to a human through
        `notify.types`; a briefed alert or one only visible in `ameesh alerts`
        has its episode in `ameesh_events` too.

        The capacity alerts keep their own journal (`capacity_journal`: rich
        capacity data, 15 min episode gap) and the human-delivered alerts
        already journaled by `active` are skipped so each alert produces
        exactly one `alert.raised`. A key first journaled here and later
        taken over by `active` is handed over in `run_pass` without a second
        raised. A failed write keeps its episode pending and is retried on
        the next pass."""
        if self.dry_run or db is None or not self._effects_open():
            return
        from . import host_capacity_alerts
        journal = self.state.get("alert_journal")
        if not isinstance(journal, dict):
            journal = self.state["alert_journal"] = {}
        active = self.state.get("active") or {}
        deferred = set(deferred or ())
        seen: dict = {}
        for alert in current:
            if alert.get("type") in host_capacity_alerts.TYPES:
                continue
            key = key_of(alert)
            if key in active or key in deferred:
                continue
            seen.setdefault(key, alert)
        changed = False
        for key in list(journal):
            if key in active:
                del journal[key]
                changed = True
                continue
            if key in deferred:
                # #10847 : l'épisode courant n'a pas encore son lot ; ne pas
                # résoudre son entrée de journal avant le rattachement.
                continue
            if key not in seen:
                entry = journal[key]
                if not isinstance(entry, dict):
                    del journal[key]
                    changed = True
                    continue
                if entry.get("type") == "auth_blocked":
                    pending_state = getattr(self, "_auth_blocked_pending_state", None)
                    pending_now = pending_state() if pending_state else {}
                    if key in pending_now:
                        mark = getattr(
                            self, "_mark_auth_blocked_pending_resolved", None)
                        if mark is not None:
                            mark(key, entry)
                        del journal[key]
                        changed = True
                        continue
                if self._event(db, "alert.resolved", key, entry):
                    del journal[key]
                    changed = True
                    if (isinstance(entry, dict)
                            and entry.get("type") == "auth_blocked"):
                        close = getattr(self, "_close_auth_blocked_lot", None)
                        if close is not None:
                            close(db, entry, active, journal=journal)
                    elif (isinstance(entry, dict)
                          and entry.get("type") == "tmp_unowned"):
                        close = getattr(self, "_close_tmp_unowned_lot", None)
                        if close is not None:
                            close(db, entry)
        event_fields = ("type", "project", "agent", "lot", "host",
                        "cause_key", "observed_version", "emitter_host")
        for key, alert in seen.items():
            fields = event_fields
            if alert.get("type") == "tmp_unowned":
                # #11618 : garder le chemin pour clore le lot par sa source
                # même si l'épisode journalisé n'a pas de `lot` lié.
                fields = event_fields + ("path",)
            stored = {k: alert.get(k) for k in fields
                      if alert.get(k) is not None}
            if key in journal:
                if journal[key] != stored:
                    journal[key] = stored
                    changed = True
                continue
            if self._event(db, "alert.raised", key, alert):
                journal[key] = stored
                changed = True
        if changed:
            self.delivery_dirty = True

    def _journal_capacity(self, db, current: list, now: float) -> None:
        """#5912: reserved-capacity alerts journaled although they are not in
        `notify.types` (`host_capacity_alerts.journal`); never fatal."""
        if self.dry_run or db is None or not self._effects_open():
            return
        from . import events, host_capacity_alerts

        def record(kind, obj, data):
            events.record(db, kind, obj, project=None, **data)
        try:
            host_capacity_alerts.journal(
                self.state.setdefault("capacity_journal", {}), current, now, record,
                journaled_elsewhere=set(self.ncfg.types))
        except Exception as exc:  # noqa: BLE001 — the notification goes on
            self.log("capacity alert journal not recorded: %s" % type(exc).__name__)

    def _avatar_reachable(self, name: str | None, db) -> bool:
        """L'avatar est-il joignable maintenant ?

        `externe` (session humaine, 0030) lit son courrier par son propre
        script : joignable, sauf s'il est lui-même arrêté. Sinon le registre
        tranche : une ligne arrêtée, en pause ou en erreur, ou un bail rendu,
        ne l'est pas (même règle que `alert_briefs._split_live`, sans exiger
        de bail pour un externe). Un registre illisible ne fait pas attendre
        l'alerte : elle suit la route directe, une fois."""
        if not name:
            return False
        if db is None:
            return True
        try:
            row = next((item for item in storage.of(db).operations.listing()
                        if item.get("name") == str(name)), None)
        except Exception:  # noqa: BLE001 — la route directe reprend
            return False
        if row is None:
            return False
        if row.get("retired_ts") is not None:
            return False
        if row.get("mode") in ("stopped", "off"):
            return False
        if str(row.get("status") or "") in ("stopped", "paused", "error", "dead"):
            return False
        if row.get("mode") == "externe":
            return True
        return bool(row.get("lease_live", True))

    def _brief_avatar_dead(self, name: str, by_name: dict, closed: set) -> str:
        """Pourquoi un avatar ne lira pas un brief d'alerte ("" s'il peut).

        Mêmes preuves que `alert_briefs._split_live` : pause budget ou
        opérateur, exécuteur arrêté, hôte aux claims fermés, bail rendu. Un
        avatar `externe` (session humaine) lit son fil sans bail : seule une
        ligne arrêtée le rend absent. Un nom hors registre ne reçoit rien.
        La décision est prise sur le registre de la passe, sans attendre
        `AVATAR_FALLBACK_S` : un courrier d'alerte qui attendrait un avatar
        déjà en pause n'aurait aucun détenteur (#7749)."""
        row = by_name.get(str(name))
        if row is None:
            return "not in the registry"
        if row.get("retired_ts") is not None:
            return "retired"
        if row.get("mode") in ("stopped", "off"):
            return "executor %s" % row.get("mode")
        if row.get("mode") == "externe":
            status = str(row.get("status") or "")
            if status in ("stopped", "dead", "paused", "error"):
                return "status %s" % status
            return ""
        live, dead = alert_briefs._split_live(
            {str(name): ""}, {str(name): row}, closed, respect_pause=True)
        if live:
            return ""
        return dead.get(str(name), "unavailable")

    def _deliver_avatar(self, entry: dict, avatar: str, human: str,
                        now: float, db) -> bool:
        """Dépose l'alerte dans la boîte de l'avatar (#7634).

        Le contenu reste chez l'avatar ; le canal direct ne porte qu'un
        signal court, sans le texte de l'alerte (spec #7627 §5). Le dépôt est
        durable : `_avatar_followup` replie sur le texte entier après
        `AVATAR_FALLBACK_S` si le message n'a pas été remis. Le signal court
        ne part plus ici : `_avatar_signals` l'envoie après `AVATAR_SIGNAL_S`
        sans lecture, regroupé par humain (#10102)."""
        alert = entry["alert"]
        message = render(alert, "raised", now, raised_ts=entry.get("raised_ts"))
        payload = {"alert": alert.get("type"), "human": human,
                   "avatar": avatar, "key": entry.get("key")}
        notice_id = entry.get("notice_id")
        if _app_alert(alert):
            payload.update(app=alert.get("app"), app_type=alert.get("app_type"),
                           app_key=alert.get("app_key"))
            if alert.get("urgent"):
                # #8344 : seule une alerte d'application urgente réveille
                # l'avatar tout de suite ; les autres attendent sa fenêtre de
                # regroupement (`reveil`), comme tout événement.
                payload["urgent"] = True
        if _app_notice(alert):
            # #9928 : l'avis se distingue de l'alerte dans la boîte de
            # l'avatar ; sa livraison est marquée dans la même transaction.
            payload.update(notice=True, app=alert.get("app"),
                           app_type=alert.get("app_type"),
                           app_key=alert.get("app_key"),
                           notice_id=notice_id)
            if alert.get("urgent"):
                payload["urgent"] = True
        passive = _avatar_passive(alert)
        if passive:
            payload["info"] = True
        if db is None and not self.dry_run:
            entry["status"] = "sans_destinataire"
            self._record("raised", entry, "sans_destinataire", {})
            return False
        if self.dry_run:
            self.log("[%s] mail to avatar %s (dry run): %s"
                     % (alert.get("type"), avatar, _subject(alert)))
            entry["avatar_mail_id"] = None
        else:
            try:
                if notice_id is not None:
                    with db.transaction() as tx:
                        entry["avatar_mail_id"] = mail.send(
                            tx, work.SYSTEM_SENDER, avatar, message.text,
                            kind="event", payload=payload)
                        app_notices.mark_delivered(tx, [notice_id])
                    entry["notice_delivered"] = True
                else:
                    entry["avatar_mail_id"] = mail.send(
                        db, work.SYSTEM_SENDER, avatar, message.text,
                        kind="event", payload=payload)
            except Exception as exc:  # noqa: BLE001 — la route directe reprend
                self.log("[%s] avatar %s unreachable (%s): direct route"
                         % (alert.get("type"), avatar,
                            _clean(_scrub(exc, ()), 160)))
                return False
            # #10001 : le courrier est déposé ; la marque de remise doit
            # survivre à une coupure de la passe.
            if not self.dry_run:
                self.delivery_dirty = True
        entry.pop("signal_ts", None)
        entry.update(status="avatar", avatar=avatar, avatar_sent_ts=now,
                     avatar_fallback=False, avatar_info=passive, channels={})
        self._event(db, "avatar.routed", entry.get("key") or "", alert)
        self._record("raised", entry, "avatar", {})
        return True

    def _avatar_signals(self, db, now: float) -> None:
        """Les signaux courts des dépôts restés non lus, un par humain (#10102).

        Un dépôt chez l'avatar ne fait sonner son humain que s'il reste non
        remis `AVATAR_SIGNAL_S` après le dépôt ; les dépôts en attente d'un
        même humain partent en UN signal, au plus un par
        `AVATAR_SIGNAL_WINDOW_S`, qui dit combien d'alertes et de quels types.
        Un dépôt déjà replié (`avatar_fallback`) n'est plus compté : son texte
        entier est parti par la route directe."""
        if db is None or self.dry_run or not self._effects_open():
            return
        last = self.state.get("avatar_signals")
        if not isinstance(last, dict):
            last = self.state["avatar_signals"] = {}
        for human in list(last):
            try:
                stale = now - float(last[human]) >= AVATAR_SIGNAL_WINDOW_S
            except (TypeError, ValueError):
                stale = True
            if stale:
                del last[human]
        waiting: dict = {}
        sources = (list((self.state.get("active") or {}).values())
                   + list((self.state.get("notices") or {}).values()))
        for entry in sources:
            if (not isinstance(entry, dict) or entry.get("status") != "avatar"
                    or entry.get("avatar_fallback")
                    or entry.get("signal_ts") is not None
                    or entry.get("avatar_info")
                    or not entry.get("human")):
                continue
            if now - float(entry.get("avatar_sent_ts") or now) < AVATAR_SIGNAL_S:
                continue
            if self._avatar_mail_delivered(entry, db):
                # lu à temps : aucun signal pour ce dépôt, jamais
                entry["signal_ts"] = now
                continue
            waiting.setdefault(entry["human"], []).append(entry)
        for human, entries in waiting.items():
            if human in last:
                continue    # un signal est déjà parti dans la fenêtre
            if not self._effects_open():
                return
            self._signal_direct(entries, human, now)

    def _signal_direct(self, entries: list, human: str, now: float) -> None:
        """Le signal sans contenu : « ton avatar a besoin de toi » (#7634).

        #10102 : il regroupe les dépôts non lus d'un humain et ne nomme que
        leur nombre et leurs types. Les canaux de l'humain ne portent jamais
        le texte de l'alerte tant que son avatar la lit ; après le délai sans
        remise, `_avatar_followup` envoie le texte entier par la route
        directe."""
        entries = [e for e in entries if e.get("signal_ts") is None]
        if not entries or self.dry_run:
            return
        channels = self._channels_for(human)
        if not channels:
            for entry in entries:
                entry["signal_ts"] = now
            return
        loud = []
        for entry in entries:
            if self._quiet_hold(entry, human, now, event="raised"):
                # #8345 : le mail à l'avatar est déjà écrit ; le signal direct
                # qui réveillerait l'humain attend le résumé de fin de fenêtre.
                entry["signal_ts"] = now
                self._record("raised", entry, "resumee", {})
            else:
                loud.append(entry)
        if not loud:
            return
        # #8344 : une alerte d'application non urgente ne fait pas sonner
        # l'humain non plus ; les alertes du mesh gardent leur signal urgent.
        urgent = any(bool(e["alert"].get("urgent")) if _app_alert(e["alert"])
                     else True for e in loud)
        counts: dict = {}
        for entry in loud:
            kind = str(entry["alert"].get("type") or "?")
            counts[kind] = counts.get(kind, 0) + 1
        kinds = ", ".join("%s ×%d" % (k, n) if n > 1 else k
                          for k, n in sorted(counts.items()))
        if len(loud) == 1:
            body = "Une alerte attend dans la boîte de ton avatar (%s)." % kinds
        else:
            body = ("%d alertes attendent dans la boîte de ton avatar (%s)."
                    % (len(loud), kinds))
        message = Message(title="Ton avatar a besoin de toi", body=body,
                          urgent=urgent, event="raised", kind="signal")
        results = {}
        refused = False
        for channel in channels:
            ok, error = self._send(channel, message)
            if not ok and isinstance(error, HoldRefused):
                refused = True
                break
            results[channel.name] = "ok" if ok else "failed: %s" % error
            if not ok:
                self.log("[%s] avatar signal → %s, channel %s: %s"
                         % (kinds, human, channel.name, error))
        if refused and "ok" not in results.values():
            # #10001 : aucun signal n'est parti ; le thaw le reprend.
            return
        self.state.setdefault("avatar_signals", {})[human] = now
        for entry in loud:
            entry["signal_ts"] = now
            self._record("raised", entry, "signal", results)

    def _avatar_mail_delivered(self, entry: dict, db) -> bool:
        """Le message déposé chez l'avatar a-t-il été remis (lu) ?"""
        message_id = entry.get("avatar_mail_id")
        if not message_id or db is None:
            return False
        try:
            row = mail.get(db, int(message_id))
        except Exception:  # noqa: BLE001 — non prouvé : le repli reprend
            return False
        return bool(row and (row.get("delivered_ts") is not None
                             or row.get("status") == "delivered"))

    def _avatar_followup(self, entry: dict, now: float, db) -> None:
        """Après le dépôt chez l'avatar : attendre la remise, puis replier.

        Le repli ne dépend pas de la seule « joignabilité » : un avatar
        `externe` est toujours joignable, et le bureau a laissé 76 courriers
        non remis en 24 h (nuit du 16/11). Après `AVATAR_FALLBACK_S`, si le
        message n'est pas remis — ou si l'avatar est arrêté — la route
        actuelle reprend avec le texte entier, et l'événement est journalisé."""
        if entry.get("avatar_fallback"):
            return
        sent = float(entry.get("avatar_sent_ts") or 0.0)
        if now - sent < (AVATAR_INFO_FALLBACK_S if entry.get("avatar_info")
                         else AVATAR_FALLBACK_S):
            return
        if (self._avatar_mail_delivered(entry, db)
                and self._avatar_reachable(entry.get("avatar"), db)):
            return
        alert = entry["alert"]
        entry["avatar_fallback"] = True
        self._event(db, "avatar.fallback", entry.get("key") or "", alert)
        self.log("[%s] avatar %s did not read within %ds: direct route for %s"
                 % (alert.get("type"), entry.get("avatar"), int(AVATAR_FALLBACK_S),
                    entry.get("human")))
        self._raise_direct(entry, entry.get("human"), now, first=False)

    def _raise(self, entry: dict, router: Router, now: float, db=None) -> None:
        if not self._effects_open():
            return
        alert = entry["alert"]
        first = entry["status"] == "nouvelle"
        human, source = router.resolve(alert)
        if human is None:
            if first:
                self.log("alert WITHOUT RECIPIENT [%s] %s: no `responsible`, no "
                         "agent, lot or host responsible, no notify.default_human — "
                         "%s" % (alert.get("type"), _subject(alert), alert.get("detail")))
                self._record("raised", entry, "sans_destinataire", {})
            entry["status"] = "sans_destinataire"
            return
        entry.update(human=human, source=source)
        # #7634 : d'abord la boîte de l'avatar de l'humain, s'il en a un.
        # La passe locale n'a pas de base : sa livraison est directe, sans
        # tenter une boîte avatar qui ne peut pas être écrite (relecture cx1).
        avatar = (None if db is None or entry.get("avatar_fallback")
                  else router.avatar_for(
                      human, alert.get("avatar")
                      if (_app_alert(alert) or _app_notice(alert)) else None))
        if (avatar and alert.get("type") == "follow_up_unfollowed"
                and avatar == alert.get("agent")):
            # #8196 : l'avatar est l'assigné du suivi, déjà briefé ; l'humain
            # est prévenu par ses canaux, pas par la boîte qui n'a pas réagi.
            avatar = None
        if avatar and self._deliver_avatar(entry, avatar, human, now, db):
            return
        self._raise_direct(entry, human, now, first=first)

    def _raise_direct(self, entry: dict, human: str, now: float, *,
                      first: bool) -> None:
        """La route directe historique : les canaux configurés de l'humain."""
        alert = entry["alert"]
        channels = self._channels_for(human)
        entry.update(human=human)
        if not channels:
            if entry["status"] != "sans_canal":
                self.log("no channel for %s (notify.routes, notify.default): alert [%s] "
                         "%s only logged" % (human, alert.get("type"),
                                                       _subject(alert)))
                self._record("raised", entry, "sans_canal", {})
            entry["status"] = "sans_canal"
            return
        if self._already_notified(entry, human):
            # #2395 : une seule notification par alerte (même `since`), même
            # sévérité et par humain — y compris si l'alerte se résout puis
            # revient, et après un redémarrage d'`ameesh-notify` (registre
            # persistant). Rien n'est renvoyé : seul le journal le dit.
            entry["status"] = "notifiee"
            entry["channels"] = {}
            self.log("[%s] %s already notified to %s (same alert, same severity): "
                     "not sent again" % (alert.get("type"), _subject(alert), human))
            return
        if self._quiet_hold(entry, human, now, event="raised"):
            # #8345 : poussée non urgente pendant la fenêtre calme — retenue,
            # pas perdue : le résumé de fin de fenêtre la portera.
            entry["status"] = "resumee"
            entry["channels"] = {}
            self._record("raised", entry, "resumee", {})
            return
        if not self._allow(human, now):
            entry["status"] = "resumee"
            self._summary_add(self._bucket(human), "raised", entry)
            self._record("raised", entry, "resumee", {})
            return
        entry["status"] = "envoi"
        entry["channels"] = {c.name: {"ok": False, "attempts": 0, "error": None}
                             for c in channels}
        self._attempt(entry, "raised", now)

    # -- avis one-shot des applications (#9928) -------------------------------
    def _notice_mark(self, entry: dict) -> None:
        """Mark a notice delivered as soon as a channel has delivered it.

        The mark is written before the pass state is saved, so a crash right
        after a send does not re-deliver the notice on the next start. A DB
        error leaves the entry to `_notice_settle`, which retries the mark.
        """
        notice_id = entry.get("notice_id")
        if (notice_id is None or entry.get("notice_delivered")
                or self.dry_run or self._run_db is None):
            return
        try:
            app_notices.mark_delivered(self._run_db, [notice_id])
        except Exception as exc:  # noqa: BLE001 — `_notice_settle` réessaie
            self.log("application notice #%s not marked delivered (%s)"
                     % (notice_id, type(exc).__name__))
            return
        entry["notice_delivered"] = True

    def _decision_answers(self, db, now: float) -> None:
        """#11667: fetch the device-signed answers first (a channel kind opts
        in with ``fetch_answers``), so the feed that follows publishes their
        `answered` state in the same pass. A failure is logged and retried."""
        if self._hold_tripped():
            return
        if db is None or self.dry_run or not self._effects_open():
            return
        if not hasattr(self.sender, "channel_state"):
            return
        for channel in (getattr(self.ncfg, "channels", None) or {}).values():
            provider = channel_provider(channel.kind)
            fetch = getattr(provider, "fetch_answers", None)
            enabled = getattr(provider, "answers_enabled", None)
            if not callable(fetch) or (callable(enabled) and not enabled(channel)):
                continue
            if not self._effects_open():
                return
            try:
                outcomes = fetch(self.sender, channel, self.cfg, db, now)
            except ChannelError as exc:
                self.log("decision answers on %s not fetched (%s)"
                         % (channel.name, _clean(exc, 160)))
                continue
            for outcome in outcomes:
                self.log("decision answer %s on %s: #%s %s (%s)" % (
                    outcome.get("answer_id") or "?", channel.name,
                    outcome.get("decision") or "?", outcome.get("result"),
                    outcome.get("code")))

    def _decision_feed(self, db, now: float) -> None:
        """#11665: publish each decision state once per capable channel.

        A channel kind opts in by offering ``publish_decisions`` (today the
        `nexlink` module). The recipients are the decisions' owners (the
        default human for a decision without a precise owner); each owner's
        routed channels receive their own decisions only. A failure is
        logged and retried at the next pass; nothing is marked sent."""
        if self._hold_tripped():
            return
        if db is None or self.dry_run or not self._effects_open():
            return
        if not hasattr(self.sender, "channel_state"):
            return
        capable = {}
        # configuration minimale (sans `channels`) : aucun canal, rien à publier
        for channel in (getattr(self.ncfg, "channels", None) or {}).values():
            provider = channel_provider(channel.kind)
            publish = getattr(provider, "publish_decisions", None)
            enabled = getattr(provider, "decisions_enabled", None)
            if callable(publish) and (not callable(enabled) or enabled(channel)):
                capable[channel.name] = publish
        if not capable:
            return   # aucun canal allumé : la base n'est pas lue
        from . import decisions as decisions_mod
        default = normalize_human(self.ncfg.default_human)
        by_human: dict = {}
        try:
            views = decisions_mod.pending(db, now) + decisions_mod.history(db, now)
        except Exception as exc:  # noqa: BLE001 — une table illisible ne bloque pas
            self.log("decision feed unreadable (%s)" % type(exc).__name__)
            return
        for view in views:
            human = normalize_human(view.get("owner")) or default
            if human:
                by_human.setdefault(human, []).append(view)
        if not by_human:
            return
        ledger = self.state.get("decision_feed")
        if not isinstance(ledger, dict):
            ledger = self.state["decision_feed"] = {}
        for mark, ts in list(ledger.items()):
            try:
                stale = now - float(ts) > DECISION_FEED_LEDGER_S
            except (TypeError, ValueError):
                stale = True
            if stale:
                del ledger[mark]
        for human, owned in sorted(by_human.items()):
            for channel in self.ncfg.channels_for(human):
                publish = capable.get(channel.name)
                if publish is None:
                    continue
                if not self._effects_open():
                    return
                try:
                    sent = publish(self.sender, channel, owned, ledger, now)
                except ChannelError as exc:
                    self.log("decision feed on %s not delivered (%s)"
                             % (channel.name, _clean(exc, 160)))
                    continue
                if sent:
                    self.delivery_dirty = True
                    self.log("decision feed: %d envelope(s) on %s" % (sent, channel.name))

    def _avatar_mandates(self, db, now: float) -> None:
        """#11711: fetch the signed avatar mandate settings (a channel kind
        opts in with ``fetch_mandates``), then publish each delegated
        signature once to its approver's capable channels
        (``publish_delegations``). A failure is logged and retried."""
        if self._hold_tripped():
            return
        if db is None or self.dry_run or not self._effects_open():
            return
        if not hasattr(self.sender, "channel_state"):
            return
        capable = {}
        for channel in (getattr(self.ncfg, "channels", None) or {}).values():
            provider = channel_provider(channel.kind)
            enabled = getattr(provider, "mandates_enabled", None)
            if callable(enabled) and not enabled(channel):
                continue
            fetch = getattr(provider, "fetch_mandates", None)
            publish = getattr(provider, "publish_delegations", None)
            publish_state = getattr(provider, "publish_mandate_state", None)
            if callable(publish) or callable(publish_state):
                capable[channel.name] = (publish, publish_state)
            if not callable(fetch) or not self._effects_open():
                continue
            try:
                outcomes = fetch(self.sender, channel, self.cfg, db, now)
            except ChannelError as exc:
                self.log("avatar mandates on %s not fetched (%s)"
                         % (channel.name, _clean(exc, 160)))
                continue
            for outcome in outcomes:
                self.log("avatar mandate %s on %s: %s (%s, seq %s)" % (
                    outcome.get("mandate_id") or "?", channel.name, outcome.get("result"),
                    outcome.get("code"), outcome.get("seq")))
        if not capable:
            return
        Notifier._publish_avatar_mandate_state(self, db, now, capable)
        from . import mandates
        try:
            listed = mandates.delegated_signatures(
                db, since_ts=now - DELEGATION_FEED_WINDOW_S, until_ts=now + 1)
        except Exception as exc:  # noqa: BLE001 — une table illisible ne bloque pas
            self.log("delegation feed unreadable (%s)" % type(exc).__name__)
            return
        by_human: dict = {}
        for entry in listed:
            human = normalize_human(entry.get("approver"))
            if human:
                by_human.setdefault(human, []).append(entry)
        ledger = self.state.get("delegation_feed")
        if not isinstance(ledger, dict):
            ledger = self.state["delegation_feed"] = {}
        for mark, ts in list(ledger.items()):
            try:
                stale = now - float(ts) > DECISION_FEED_LEDGER_S
            except (TypeError, ValueError):
                stale = True
            if stale:
                del ledger[mark]
        for human, entries in sorted(by_human.items()):
            for channel in self.ncfg.channels_for(human):
                publish = (capable.get(channel.name) or (None, None))[0]
                if publish is None or not self._effects_open():
                    continue
                try:
                    sent = publish(self.sender, channel, entries, ledger, now)
                except ChannelError as exc:
                    self.log("delegation feed on %s not delivered (%s)"
                             % (channel.name, _clean(exc, 160)))
                    continue
                if sent:
                    self.delivery_dirty = True
                    self.log("delegation feed: %d envelope(s) on %s" % (sent, channel.name))

    def _publish_avatar_mandate_state(self, db, now: float, capable) -> None:
        """#11865: publish the current effective mandate state of the
        delegated signer's human once per effective state (sealed to the
        owner, ``kind=mandate-state``), on channels that support it."""
        publishers = {name: pair[1] for name, pair in capable.items()
                      if callable(pair[1])}
        if not publishers:
            return
        from . import decisions, mandates
        try:
            role, _decision = decisions.delegated_signer_policy(self.cfg)
            human = decisions.avatar_human(self.cfg, role)
        except Exception as exc:  # noqa: BLE001 - canon illisible : rien n'est publié
            self.log("avatar mandate state skipped (%s)" % _clean(exc, 160))
            return
        if not human:
            self.log("avatar mandate state skipped (no human avatar for %s)" % role)
            return
        try:
            snapshot = mandates.state_snapshot(self.cfg, db, human)
        except Exception as exc:  # noqa: BLE001 - état illisible : rien n'est publié
            self.log("avatar mandate state unreadable (%s)" % _clean(exc, 160))
            return
        ledger = self.state.get("mandate_state_feed")
        if not isinstance(ledger, dict):
            ledger = self.state["mandate_state_feed"] = {}
        for mark, ts in list(ledger.items()):
            try:
                stale = now - float(ts) > DECISION_FEED_LEDGER_S
            except (TypeError, ValueError):
                stale = True
            if stale:
                del ledger[mark]
        for channel in self.ncfg.channels_for(human):
            publish = publishers.get(channel.name)
            if publish is None or not self._effects_open():
                continue
            try:
                sent = publish(self.sender, channel, snapshot, ledger, now)
            except ChannelError as exc:
                self.log("mandate state on %s not delivered (%s)"
                         % (channel.name, _clean(exc, 160)))
                continue
            if sent:
                self.delivery_dirty = True
                self.log("mandate state on %s: %s, seq %d"
                         % (channel.name, snapshot["state"], snapshot["seq"]))

    def _notices(self, db, router: Router, now: float) -> None:
        """Collect the pending one-shot notices and hand them to the deliverer.

        Each row of `app_notices` becomes an entry of `state["notices"]`, never
        of `state["active"]`: the `alerts` pass never resolves it. The entry
        goes through `_raise`/`_retry`, so the avatar first (#7634), the
        application routes, quiet hours, the per-human rate limit, channel
        retries and the `notified` ledger are those of an alert. A row never
        seen again (delivered by another notifier or pruned) leaves the state
        without a resolution: a notice has no open state to close.
        """
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        if db is None or not self._effects_open():
            return
        if not self.dry_run:
            try:
                pruned = app_notices.prune(db, now=now)
                if pruned:
                    self.log("application notices: %d delivered row(s) pruned" % pruned)
            except Exception as exc:  # noqa: BLE001 — le ménage ne bloque pas
                self.log("application notices prune failed (%s)" % type(exc).__name__)
        notices = self.state.get("notices")
        if not isinstance(notices, dict):
            notices = self.state["notices"] = {}
        from . import alert_ack
        try:
            pending = app_notices.pending(db)
        except Exception as exc:  # noqa: BLE001 — une table illisible ne bloque pas le mesh
            self.log("application notices unreadable (%s): notices wait"
                     % type(exc).__name__)
            return
        seen = set()
        for row in pending:
            ident = str(row["id"])
            seen.add(ident)
            entry = notices.get(ident)
            if entry is None:
                alert = app_notices.as_alert(row)
                entry = notices[ident] = {
                    "alert": alert, "key": key_of(alert),
                    "severity": alert_ack.severity(alert),
                    "raised_ts": row["created_ts"], "human": None,
                    "source": "application notice", "status": "nouvelle",
                    "channels": {}, "notice_id": int(row["id"])}
                self._raise(entry, router, now, db=db)
            elif entry.get("status") in ("nouvelle", "sans_destinataire",
                                         "sans_canal"):
                # no recipient or channel yet: the route may have appeared
                self._raise(entry, router, now, db=db)
            else:
                self._retry(entry, "raised", now, db=db)
        for ident, entry in list(notices.items()):
            if ident in seen:
                continue
            # #9928 (relecture cx2/auditeur) : le dépôt chez l'avatar marque
            # la ligne livrée — elle sort de `pending` — mais l'avis reste
            # suivi ici jusqu'à lecture ou repli. Le suivi survit au
            # redémarrage (état partagé) et `_retry`/`_avatar_followup` font
            # partir le texte entier après `AVATAR_FALLBACK_S`. Même suivi des
            # reprises d'un repli déjà engagé (`envoi`).
            if entry.get("status") == "avatar":
                self._retry(entry, "raised", now, db=db)
                continue
            if entry.get("status") == "envoi" and self._pending(entry):
                self._retry(entry, "raised", now, db=db)
                continue
            del notices[ident]

    def _notice_in_summary(self, human: str, identity: str) -> bool:
        bucket = (self.state.get("summary") or {}).get(human)
        if not isinstance(bucket, dict):
            return False
        frozen = bucket.get("frozen") or {}
        for event in ("raised", "resolved"):
            if identity in (bucket.get(event) or {}):
                return True
            if identity in (frozen.get(event) or {}):
                return True
        return False

    def _notice_settle(self, db, now: float) -> None:
        """Mark a notice delivered once — or failed after its retries.

        Runs after `_summaries`: a notice held by quiet hours or the rate
        limit travels in the summary, and is delivered with it (the summary
        marks its members in the `notified` ledger). A summary dropped because
        no channel was left sends the notice back to the queue instead of
        leaving it waiting forever. The DB mark is conditional on `pending`,
        so a row delivered by another notifier is never overwritten.
        """
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        if db is None or self.dry_run or not self._effects_open():
            return
        notices = self.state.get("notices")
        if not isinstance(notices, dict):
            return
        for ident, entry in list(notices.items()):
            notice_id = entry.get("notice_id")
            if notice_id is None:
                del notices[ident]
                continue
            status = entry.get("status")
            if status == "avatar":
                # #9928 (relecture cx2/auditeur) : la ligne est déjà marquée
                # livrée au dépôt (pas de renvoi après redémarrage), mais
                # l'avis n'est clos qu'une fois le courrier lu par l'avatar
                # joignable — sinon `_notices` laisse le repli direct partir.
                if (self._avatar_mail_delivered(entry, db)
                        and self._avatar_reachable(entry.get("avatar"), db)):
                    del notices[ident]
                continue
            channels = entry.get("channels") or {}
            # `notice_delivered` dit « ligne marquée au dépôt avatar », pas
            # « humain servi » : après un repli, seuls les canaux comptent.
            delivered = (status == "notifiee"
                         or any(state.get("ok") for state in channels.values()))
            if status == "resumee":
                human = entry.get("human")
                member_id = None
                if human:
                    member = self._summary_member(entry, human)
                    member_id = self._summary_member_id(member)
                if member_id is not None and member_id in (self.state.get("notified") or {}):
                    delivered = True
                elif human and not self._notice_in_summary(human, member_id):
                    # the summary was dropped (no channel left): retry direct
                    entry.update(status="nouvelle", channels={})
                else:
                    continue
            if delivered:
                try:
                    app_notices.mark_delivered(db, [notice_id])
                except Exception as exc:  # noqa: BLE001 — la passe suivante réessaie
                    self.log("application notice #%s not marked delivered (%s)"
                             % (notice_id, type(exc).__name__))
                    continue
                del notices[ident]
                continue
            if status == "envoi" and not self._pending(entry):
                # every primary and fallback channel gave up: close the row;
                # a notice never sends a `resolved`.
                try:
                    app_notices.mark_failed(db, [notice_id])
                except Exception as exc:  # noqa: BLE001
                    self.log("application notice #%s not marked failed (%s)"
                             % (notice_id, type(exc).__name__))
                    continue
                self.log("application notice #%s (%s) abandoned: no channel delivered"
                         % (notice_id, _subject(entry.get("alert") or {})))
                del notices[ident]

    # -- agents qui peuvent agir (L132) ---------------------------------------
    def _pause_pose_notices(self, db, now: float) -> None:
        """#8391 : un avis passif par hôte au pilote du canon à la pose d'une pause.

        Une pause opérateur humaine qui porte une échéance et un motif ne
        réveille personne : cet avis part en `info` (lu au tour suivant) et
        l'alerte `operator_pause_long`/`operator_pause_host` ne parle qu'à
        l'échéance dépassée. Le destinataire vient du canon — le pilote de son
        projet, jamais un nom écrit dans le cœur (#7660) ; sans pilote lisible,
        l'avis n'est pas déposé et le journal le dit. L'état `pause_notices`
        ne garde qu'un avis par hôte : une maintenance qui pose vingt pauses
        d'affilée n'écrit pas vingt courriers, et un nouvel épisode sur le même
        hôte (toutes les pauses levées puis reposées) en reçoit un. Un envoi en
        échec n'est pas marqué : la passe suivante réessaie. Sans pilote
        lisible, le journal ne parle qu'une fois par épisode et par hôte
        (`pause_notices_unrouted`, #8431) ; la passe suivante réessaie quand
        même. Jamais fatal au passage.
        """
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        if db is None or not self._effects_open() or self.dry_run:
            return
        try:
            listing = storage.of(db).operations.listing()
        except Exception as exc:  # noqa: BLE001 - un avis ne fait pas tomber la passe
            self.log("pause notices not prepared (%s)" % exc)
            return
        try:
            notices = exploitation.operator_pause_notices(listing, now)
        except Exception as exc:  # noqa: BLE001
            self.log("pause notices not computed (%s)" % exc)
            return
        state = self.state.setdefault("pause_notices", {})
        unrouted = self.state.setdefault("pause_notices_unrouted", {})
        hosts = {notice["host"] for notice in notices}
        for kept in (state, unrouted):
            for host in list(kept):
                if host not in hosts:
                    del kept[host]
        if not notices:
            return

        def undelivered(text: str) -> None:
            # #8431 : une ligne par épisode et par hôte, pas une par passe ;
            # rien n'est marqué dans `state`, la passe suivante réessaie.
            fresh = sorted(host for host in hosts
                           if host not in state and host not in unrouted)
            if not fresh:
                return
            for host in fresh:
                unrouted[host] = now
            self.log("%s (hosts: %s)" % (text, ", ".join(fresh)))

        # #8391 : le pilote est lu au canon, comme le lecteur du train
        # (`train_canon.pilot_of`), pour le projet que le canon sert.
        from . import train_canon
        try:
            recipient = train_canon.canon_pilot_of(self.cfg)(db)
        except Exception as exc:  # noqa: BLE001 - un avis ne fait pas tomber la passe
            undelivered("pause notices not delivered (pilot unreadable: %s)" % exc)
            return
        if not recipient:
            undelivered("pause notices not delivered: no readable pilot in the canon")
            return
        pilot = next((row for row in listing if row.get("name") == recipient), None)
        if pilot is None or pilot.get("retired_ts"):
            # #3460 : un pilote retiré ne reçoit plus rien ; rien n'est marqué.
            undelivered("pause notices not delivered: pilot %s is not active"
                        % recipient)
            return
        for notice in notices:
            host = notice["host"]
            if host in state:
                continue
            try:
                mail.send(db, work.SYSTEM_SENDER, recipient, notice["detail"],
                          kind="event", payload={"info": True,
                                                 "operator_pause": notice})
            except Exception as exc:  # noqa: BLE001 - la passe suivante réessaie
                self.log("pause notice for host %s not delivered (%s)" % (host, exc))
                continue
            # #10001 : l'avis est parti ; sa marque doit survivre au gel.
            self.delivery_dirty = True
            state[host] = {"since": notice.get("since"), "until": notice.get("until"),
                           "agents": list(notice.get("agents") or ()), "sent_ts": now}
            unrouted.pop(host, None)
            self.log("[operator_pause_notice] delivered to %s for host %s"
                     % (recipient, host))

    def _brief_agents(self, db, current: list, router: Router, now: float,
                      *, unreadable=()) -> None:
        """`idle_capacity`, `stale_lot`, `plan_underused`, `mail_undeliverable` :
        courrier `event` aux orchestrateurs et à l'auditeur, avec l'action
        attendue (`alert_briefs` ; `stale_lot` excepté pour l'auditeur, L713 :
        il le lit à sa passe, `ameesh alerts --json`). Une fois à la levée, une
        relance si l'alerte dure `REMIND_AFTER_S`. Pour les SLO (#2602), un
        envoi réussi par destinataire, état du lot et palier, sans relance
        périodique ; une absence transitoire ne l'oublie pas. #3036 : un agent
        sans bail vivant (ou sur un hôte aux claims fermés) n'est pas un
        destinataire ; sa remise ne compte pas, et la passe suivante réévalue
        puis remet à qui est revenu. #3236 : un brief par alerte et par
        fenêtre — la clé d'une jauge est stable à la minute, et une disparition
        d'une passe (perte projetée qui oscille autour du seuil) ne refait pas
        briefer la même fenêtre avant la relance de 6 h. Indépendant de
        `notify.types` (qui ne règle que l'humain). Jamais fatal au passage."""
        # #9994 : un gel vu avant cette passe mécanique la coupe.
        if self._hold_tripped():
            return
        if not self._effects_open():
            return
        sent = self.state["briefs"]
        # #3007 : le brief de `notify_undeliverable` dépend de la vie de CE
        # notificateur ; c'est `notify_gap.brief_once`, au ménage du runner,
        # qui le porte hors du poste (aucune duplication : réclamation en base).
        alive = {brief_key_of(a): a for a in current
                 if a.get("type") in alert_briefs.BRIEFED_TYPES
                 and a.get("type") not in alert_briefs.NOTIFIER_EXCLUDED
                 and not alert_briefs.sleep_unbriefed(a)
                 # #6642 : grâce de 5 min d'un SLO de niveau 1 ordinaire
                 and not alert_briefs.slo_grace_unbriefed(a)}
        for key, alert in alive.items():
            entry = sent.get(key)
            if entry is not None and alert.get("type") == "review_family_paused":
                # #7307 : la pause d'allure recalcule son échéance à chaque
                # passe ; l'entrée suit la plus tardive, et le retour de
                # l'alerte clôt l'absence en cours.
                entry.pop("absent_since", None)
                if alert.get("resume_ts") is not None:
                    entry["resume_ts"] = max(float(alert["resume_ts"]),
                                             float(entry.get("resume_ts") or 0))
            elif entry is not None and alert.get("type") == "budget_pause_long":
                # #7572 : l'échéance annoncée d'une pause budget recule avant
                # d'être atteinte (le plafond de rythme se recalcule) et peut
                # aussi être dépassée par une autre estimation : c'est la même
                # pause continue (l'identité est agent + hôte, #7572). L'entrée
                # suit l'échéance courante sans rouvrir l'épisode. C'est
                # l'absence prolongée de l'alerte qui clôt l'entrée
                # (`BUDGET_PAUSE_GAP_S`).
                #
                # #7175/#7572 B1 : une remise à zéro (`reset`) est une
                # promesse, pas une estimation. Passée alors que la pause
                # dure, l'agent n'a pas repris — relevé périmé ou profil
                # divergent, exactement ce que dit « a stale reading can hold
                # the pause after its window reset ». Un nouveau brief pour
                # cette échéance, une seule fois (le marqueur), puis
                # l'épisode suit de nouveau. Un rattrapage de rythme
                # (`pace`) se suit sans courrier quel que soit son recul
                # (#7521, cas du 16/11).
                entry.pop("absent_since", None)
                if entry.get("covered") and not alert.get("covered_by_decision"):
                    # #8266 : la couverture est tombée (fin de la décision
                    # owner ou reprise annoncée dépassée) alors que la pause
                    # dure : elle doit réveiller. L'entrée est retirée pour
                    # que le brief reparte à tous, sans attendre la relance
                    # de 6 h ni passer pour une relance de la pause couverte.
                    del sent[key]
                    (self.state.get("reset_rebriefed") or {}).pop(key, None)
                    continue
                announced = entry.get("resume_ts")
                # #8266 : une entrée en fenêtre de regroupement n'a pas encore
                # envoyé de courrier ; la remise à zéro passée pendant la
                # fenêtre ne la rouvre pas comme un épisode déjà briefé.
                if entry.get("coalesce_until") is None \
                        and entry.get("resume_kind") == "reset" and announced is not None \
                        and now >= float(announced) \
                        and entry.get("reset_rebriefed") != float(announced):
                    self.state.setdefault("reset_rebriefed", {})[key] = float(announced)
                    del sent[key]
                    continue
                if alert.get("resume_ts") is not None:
                    entry["resume_ts"] = float(alert["resume_ts"])
                if alert.get("resume_kind") is not None:
                    entry["resume_kind"] = alert["resume_kind"]
                entry["covered"] = bool(alert.get("covered_by_decision"))
        open_lots = None
        for key in list(sent):
            if key not in alive:
                entry = sent[key]
                if entry.get("type") == "vm_adapter_drift" and "vmadapter.worker" in unreadable:
                    continue
                if (entry.get("type") in ("staging_interrupted", "vm_checks_stale")
                        and "staging.sequence" in unreadable):
                    continue
                if entry.get("type") in ("review_family_paused",
                                         "critical_budget_pause") and (
                        now < entry["resume_ts"] if entry.get("resume_ts") is not None
                        # #5424 N4 : sans échéance, l'épisode n'a pas de fin
                        # lisible ; l'entrée tombe 6 h après le brief, sinon
                        # une pause ultérieure (même clé) resterait muette.
                        else now - _last_brief_ts(entry) < alert_briefs.REMIND_AFTER_S):
                    # #6824 : le statut d'un agent critique clignote
                    # `blocked`/`idle` ; la passe peut donc ne pas voir la
                    # pause. L'épisode (compte, fenêtre) est le même : garder
                    # l'entrée jusqu'à l'échéance évite un brief par retour.
                    continue  # same budget episode, even if no lot waits for a pass
                if entry.get("type") == "review_family_paused" \
                        and entry.get("resume_ts") is not None \
                        and now - entry.setdefault("absent_since", now) \
                        < alert_briefs.FAMILY_PAUSE_GAP_S:
                    # #7307 : échéance passée, la pause se repose d'ordinaire
                    # 10 à 25 min après (même compte, même fenêtre) : un seul
                    # brief tant que l'absence continue reste sous le seuil.
                    continue
                if entry.get("coalesce_until") is not None:
                    # #8266 : la fenêtre de regroupement n'a encore rien
                    # envoyé ; la pause qui se lève avant son terme ne laisse
                    # ni courrier ni entrée. Aucun `absent_since` à poser.
                    del sent[key]
                    (self.state.get("reset_rebriefed") or {}).pop(key, None)
                    continue
                if entry.get("type") == "budget_pause_long":
                    # #7175 : la pause déjà dite ; le statut qui clignote ne
                    # la refait pas briefer. #7572 : un recul de l'échéance
                    # (rattrapage du rythme) ou son dépassement par une autre
                    # estimation ne refait pas de courrier non plus — la
                    # remise à zéro réellement dépassée est traitée plus haut
                    # (B1). Une absence plus longue que BUDGET_PAUSE_GAP_S
                    # ferme l'épisode (l'agent a repris) ; une pause
                    # ultérieure reçoit alors son propre brief.
                    if now - entry.setdefault("absent_since", now) \
                            < alert_briefs.BUDGET_PAUSE_GAP_S:
                        continue
                if entry.get("type") == "idle_capacity" and now - _last_brief_ts(entry) \
                        < alert_briefs.REMIND_AFTER_S:
                    # #2602: brief gaps in available capacity are not a fresh
                    # reason to wake the pilots every few minutes.
                    continue
                if entry.get("type") in ("host_idle_reserved", "baseline_oversized",
                                         # #11233 : l'échec de hook quitte la
                                         # passe pendant l'attente entre deux
                                         # essais ; un succès clôt l'épisode
                                         # et l'échec suivant a un autre début
                                         # (autre clé), briefé aussitôt.
                                         "host_release_failed") \
                        and now - _last_brief_ts(entry) < alert_briefs.REMIND_AFTER_S:
                    # #9694 : la réserve inoccupée d'un hôte quitte une passe
                    # (relevé périmé, tour d'une minute, mesure invitée
                    # manquante) puis revient ; AG3 refaisait un brief par
                    # minute (02/12 21:03-21:08Z). C'est le même épisode, déjà
                    # briefé : pas de courrier par retour avant la relance.
                    continue
                if entry.get("type") == "plan_underused" \
                        and now - _last_brief_ts(entry) < alert_briefs.REMIND_AFTER_S:
                    # #3236 : la perte projetée d'une jauge oscille autour du
                    # seuil (50 % par défaut) ; l'alerte disparaît d'une passe
                    # puis revient. C'est la même fenêtre, déjà briefée : garder
                    # l'entrée évite un courrier par retour avant la relance.
                    continue
                if entry.get("type") in ("operator_pause_host", "operator_pause_long") \
                        and now - _last_brief_ts(entry) < alert_briefs.REMIND_AFTER_S:
                    # #5203 : le sommeil automatique, levé puis reposé, remet à
                    # zéro la tenue de 15 min de tous ses dormeurs ; l'alerte
                    # de chaque hôte disparaît d'une passe puis revient (et
                    # oscille au seuil de 50 %). C'est la même pause, déjà
                    # briefée : pas de courrier par retour avant la relance.
                    continue
                if entry.get("type") == "host_disk_soon_full" \
                        and not _disk_brief_critical(key) \
                        and now - _last_brief_ts(entry) < alert_briefs.REMIND_AFTER_S:
                    # #6556 : un disque stable au seuil (85 %) quitte une
                    # passe puis revient (20,0 puis 20,1 GiB libres) ; c'est
                    # le même avertissement, déjà briefé. Le passage au
                    # critique change la clé (#5563) et part tout de suite.
                    continue
                if entry.get("type") == "slo_breach" and entry.get("lot"):
                    # #2602: a planned wait or a clock crossing below a
                    # threshold must not forget deliveries for this state.
                    try:
                        if open_lots is None:
                            open_lots = {int(row["id"]): row for row in
                                         storage.of(db).operations.open_lots_activity(None)}
                        item = open_lots.get(int(entry["lot"]))
                    except Exception:  # unreadable is not a proven transition
                        continue
                    if item and item.get("state") == entry.get("lot_state") \
                            and item.get("assignee") == entry.get("agent") \
                            and item.get("state") not in (
                                lifecycle.CLOSED,
                                *lifecycle.DELIVERED,
                            ):
                        continue
                del sent[key]
                # #7572 : l'épisode est clos ; le marqueur d'une remise à
                # zéro déjà re-briefée ne doit pas suivre une pause ultérieure.
                (self.state.get("reset_rebriefed") or {}).pop(key, None)
        # #7749 : un épisode de repli d'avatar se referme avec son alerte.
        fallback_journal = self.state.get("avatar_brief_fallback") or {}
        for key in list(fallback_journal):
            if key not in alive:
                del fallback_journal[key]
        due = []
        dead_only = set()
        for key, alert in alive.items():
            entry = sent.get(key)
            if entry is None or alert.get("type") == "slo_breach":
                due.append((key, alert, entry))
            elif entry.get("pending"):
                # #3036 : une remise a échoué ; la passe la retente.
                due.append((key, alert, entry))
            elif entry.get("coalesce_until") is not None:
                # #8266 : la pause attend la fin de la fenêtre courte pour
                # être regroupée avec les agents qui la rejoignent.
                if now >= float(entry["coalesce_until"]):
                    due.append((key, alert, entry))
            elif alert.get("type") != "review_family_paused" \
                    and not entry.get("reminded") and now - float(entry["sent_ts"]) \
                    >= alert_briefs.REMIND_AFTER_S:
                due.append((key, alert, entry))
            elif entry.get("dead"):
                # #3036 : des destinataires avaient été écartés (bail mort,
                # hôte aux claims fermés) ; la passe réévalue pour remettre à
                # qui est revenu, sans redéposer chez les morts. #3057 :
                # seulement si l'un d'eux a changé (filtre plus bas).
                due.append((key, alert, entry))
                dead_only.add(key)
        if not due:
            return
        from . import mail, work
        try:
            listing = storage.of(db).operations.listing()
            # #3036 : un agent dont le bail est mort ou dont l'hôte a les
            # claims fermés ne lira pas ; la résolution des destinataires
            # l'écarte au lieu de compter une remise perdue.
            closed = alert_briefs.claims_closed_hosts(db)
            # #3057 : un bail rendu depuis quelques secondes (redémarrage)
            # compte vivant pour le routage, mais rien ne lui est remis avant
            # son retour ou la fin de la grâce.
            listing, held = alert_briefs.lease_grace(
                listing, closed, self.state.setdefault("leaseless_since", {}), now)
            by_name = {row["name"]: row for row in listing}

            def down(entry: dict) -> list:
                # les destinataires d'une entrée (remis ou écartés) qui ne
                # liraient pas à cette passe ; le fil n'a pas de bail
                names = set(entry.get("to") or ()) | set(entry.get("dead") or ())
                return sorted(n for n in names if not n.startswith("thread:") and (
                    n not in by_name or alert_briefs._unavailable(by_name[n], closed)))

            # #3057 : un destinataire mort qui le reste (agent arrêté des
            # jours) ne refait pas, à chaque passe, briefs et titres du lot.
            # L'entrée est réévaluée dès que l'un des écartés revient (ou est
            # en grâce) ou quitte le registre, et dès que l'ensemble des
            # indisponibles change depuis la dernière évaluation — un
            # destinataire déjà servi qui tombe peut appeler le repli.
            due = [(key, alert, entry) for key, alert, entry in due
                   if key not in dead_only
                   or entry.get("down") != down(entry)
                   or any(name not in by_name
                          or not alert_briefs._unavailable(by_name[name], closed)
                          for name in entry["dead"])]
            if not due:
                return
            from . import canon as canon_mod
            try:
                canons = canon_mod.load_configured(self.cfg) if self.cfg.canon else []
            except Exception:  # noqa: BLE001 - aucun auditeur explicite sans canon
                canons = []
            auditors = alert_briefs.auditors(listing, canons)
            module_auditors = alert_briefs.auditors(listing, canons, explicit_only=True)
            from . import sous_utilisation
            module_orchestrators = sous_utilisation.role_orchestrators(canons)
            avatars_by_human = avatars.from_canons(canons)
            # #7661 : les alertes d'hôte visent le rôle de conception déclaré
            # à la fiche, jamais un nom d'agent ; sans canon, la projection du
            # registre (`roles`) est la déclaration disponible.
            observers = sous_utilisation.declared_holders(
                canons, listing, sous_utilisation.DESIGN_ROLES)
        except Exception as exc:  # noqa: BLE001
            self.log("mail to agents not prepared (%s)" % exc)
            return
        unevaluated: set = set()
        for key, alert, entry in due:
            kind = alert.get("type")
            # #7634 : la route humaine vient du routeur quand la passe en a
            # un ; l'appel direct des témoins (router=None) garde les briefs
            # par rôles, sans boîte d'avatar.
            human = None
            if router is not None:
                try:
                    human, _ = router.resolve(alert, for_avatar=True)
                except Exception as exc:  # noqa: BLE001 - brief par rôles quand même
                    self.log("[%s] human route unreadable (%s)" % (kind, exc))
            avatar = avatars_by_human.get(human) if human else None
            avatar_name, avatar_dead = avatar, ""
            if avatar:
                # #7749 : un avatar déclaré mais sans destinataire vivant
                # (pause budget, exécuteur arrêté, bail rendu) ne prend pas
                # la route humaine ; la route configurée de l'humain reprend,
                # puis l'auditeur. Le repli se dit une fois par épisode.
                avatar_dead = self._brief_avatar_dead(avatar, by_name, closed)
                if avatar_dead:
                    avatar = None
            if avatar:
                desks = ()
                route_names = ()
            else:
                desks = tuple(avatars.configured_desks(
                    self.cfg, human, listing, alert.get("project")))
                # L'avatar mort garde son fil lisible en dernier recours
                # (#3036), seulement quand aucune route configurée n'existe :
                # sinon le texte nommerait l'avatar absent au lieu du bureau.
                route_names = desks or ((avatar_name,) if avatar_dead else ())
            if avatar_dead:
                journal = self.state.setdefault("avatar_brief_fallback", {})
                if journal.get(key) != avatar_dead:
                    journal[key] = avatar_dead
                    if desks:
                        route = "configured desk %s" % ", ".join(desks)
                    elif route_names:
                        route = "readable thread %s" % ", ".join(route_names)
                    else:
                        route = "auditor"
                    self.log("[%s] avatar %s not live (%s): human route by %s"
                             % (kind, avatars_by_human.get(human), avatar_dead, route))
                    self._event(db, "avatar.brief_fallback", key, alert)
            else:
                (self.state.get("avatar_brief_fallback") or {}).pop(key, None)
            # #3036 : les destinataires écartés par la vivacité, pour que les
            # passes suivantes sachent qu'il reste quelqu'un à remettre.
            dead: dict = {}
            # les destinataires qui reçoivent la relance (les autres, le brief
            # initial), et si la relance de 6 h est échue à cette passe
            reminders: set = set()
            remind_due = False
            covered: set = set()
            if kind == "slo_breach":
                # One successful delivery per recipient and escalation
                # level. Failed deliveries and newly designated pilots retry.
                # #3036 : une entrée écrite par l'ancien notificateur peut
                # nommer des destinataires dont la remise était allée sur un
                # hôte perdu. On ne se fie à son `to` que pour un destinataire
                # encore vivant ; un nom mort à cette passe est retiré, pour
                # être remis quand il revient — sans rafale vers les vivants.
                # #3100 : une entrée de ce notificateur (`live_routed`) n'a
                # remis qu'à des vivants ; son `to` fait foi même si un bail
                # cligne (redémarrage d'exécuteur, clôture de release) — le
                # courrier est dans la boîte, lu au retour — et couvre le
                # palier : ni second courrier ni escalade.
                previous = {name: "" for name in (entry or {}).get("to") or ()}
                if entry is not None and not entry.get("live_routed"):
                    by_name = {row["name"]: row for row in listing}
                    still_live, gone = alert_briefs._split_live(previous, by_name, closed)
                    entry["to"] = sorted(still_live)
                    entry["dead"] = sorted(gone)
                    covered = set(still_live)
                else:
                    covered = set(previous)
                # #9892 (B cx2) : un destinataire servi en mode passif parce
                # que le lot attendait son véhicule (`slo_vehicle_wait`) n'est
                # plus couvert quand l'attente devient actionnable au même
                # palier (CI de paquet rouge, PR immobile, sortie du véhicule) :
                # il reçoit alors un seul courrier qui réveille. Le registre
                # `vehicle_passive` se vide à cette remise : un retour au mode
                # passif puis une nouvelle bascule ne refont pas de rafale.
                for name in (entry or {}).get("vehicle_passive") or ():
                    if name in covered and not alert_briefs.slo_vehicle_wait(alert, name):
                        covered.discard(name)
            try:
                titles = {}
                for lot in _alert_lot_ids(alert)[:12]:
                    item = storage.of(db).work.get(lot)
                    if item:
                        titles[lot] = item.get("title") or ""
                briefs = alert_briefs.briefs(
                    alert, listing, titles,
                    module_auditors if kind == "module_deviation" else auditors,
                    orchestrator_names=module_orchestrators,
                    observation_names=observers,
                    closed_hosts=closed, dead_out=dead, covered=covered,
                    avatar_names=(avatar,) if avatar else (), desk_names=route_names,
                    now=now)
            except Exception as exc:  # noqa: BLE001 - l'alerte part quand même
                self.log("[%s] mail to agents not prepared (%s)" % (kind, exc))
                unevaluated.add(key)
                continue
            for name in held & set(briefs):
                # #3057 : bail rendu il y a moins de la grâce ; ni remise ni
                # escalade, la passe suivante remet à son retour.
                briefs.pop(name)
                dead[name] = "lease returned, grace"
            if kind == "slo_breach":
                # #7634 : la copie de la route humaine externe va au fil
                # lisible, sans boîte que personne ne réveille. L'avatar
                # résolu par le routeur d'abord ; #7749 : quand il est sans
                # destinataire vivant, la route configurée de l'humain
                # (`desks`) prend sa place, avec la même copie au fil si elle
                # est `externe`. Un target qui nomme directement un agent
                # externe (alertes écrites avant #7634, état repris au
                # déploiement) garde sa copie au fil, sans nom d'avatar en
                # dur. Aucune exception `home` (#2640) : les lots du canon
                # sont `app=ameesh` (#2511).
                human_targets = alert.get("targets") or ()
                route = ([str(avatar)] if avatar
                         else [str(name) for name in route_names])
                thread_desks = (route if "avatar" in human_targets else [])
                thread_desks += [str(name) for name in human_targets
                                 if name not in ("assignee", "pilot",
                                                 alert_briefs.AUDITOR_ROLES[0], "avatar")]
                for name in dict.fromkeys(thread_desks):
                    row = by_name.get(name)
                    if row is None or row.get("mode") != "externe":
                        continue
                    # #3036 : `setdefault` — un repli a pu y placer le texte
                    # du palier effectivement visé, avec ses absents nommés.
                    briefs.setdefault("thread:%s" % name,
                                      alert_briefs._slo_breach(alert, desk=name,
                                                               by_name=by_name))
            relauncher = None
            if kind == "slo_breach":
                # #11490 (B impl-11) : le relanceur se choisit sur tous les
                # gardiens du palier, déjà servis compris, et se garde d'une
                # passe à l'autre : une remise partielle ou un gardien revenu
                # plus tard le lit en `info`, sans devenir second relanceur.
                relauncher = alert_briefs.slo_palier_relauncher(
                    alert, set(briefs) | covered, by_name,
                    kept=(entry or {}).get("relauncher"),
                    avatar_names=(avatar,) if avatar else (),
                    desk_names=route_names)
                briefs = {n: t for n, t in briefs.items() if n not in covered}
            if kind == "vm_adapter_drift" and alert.get("sha") and briefs:
                # #10257 : le courrier « Staging actif » du même commit porte
                # déjà le report du VM adapter ; son destinataire n'en reçoit
                # pas un second. Tous couverts : l'épisode est noté remis.
                from . import staging_deferred
                served = {n for n in briefs if not n.startswith("thread:")
                          and staging_deferred.vm_adapter_covered(
                              db, alert["sha"], n)}
                if served:
                    briefs = {n: t for n, t in briefs.items() if n not in served}
                    self.log("[%s] %d recipient(s) served by « Staging actif » (%s)"
                             % (kind, len(served), ", ".join(sorted(served))))
                    if not briefs and entry is None:
                        sent[key] = {"type": kind, "sent_ts": now,
                                     "to": sorted(served), "dead": [],
                                     "pending": [], "reminded": True,
                                     "staging_actif": True}
                        continue
            if not briefs:
                # #3036 : une remise en attente sans destinataire à cette
                # passe ne doit pas faire tourner les passages à vide ; les
                # morts restent nommés dans `dead`.
                if entry is not None and kind != "slo_breach":
                    entry["dead"] = sorted(dead)
                    entry["pending"] = []
                    if entry.get("coalesce_until") is not None:
                        # #8266 : la fenêtre n'a plus de destinataire ; elle
                        # ne doit pas rejouer à chaque passe.
                        del sent[key]
                continue        # personne à prévenir : on réessaie au passage suivant
            if kind == "budget_pause_long" and entry is None \
                    and alert.get("covered_by_decision") and not alert.get("urgent"):
                # #8266 : une pause couverte attend la fin d'une fenêtre courte
                # avant son premier courrier, pour qu'un agent qui franchit le
                # seuil à la passe suivante soit dans le même rapport. La
                # fenêtre part du franchissement (`since` + seuil), pas de la
                # première observation : une alerte vue en retard part tout de
                # suite. Aucun courrier, donc aucune entrée `to` avant l'envoi.
                try:
                    crossing = float(alert.get("since") or 0.0) \
                        + float(alert.get("threshold") or 0.0)
                except (TypeError, ValueError):
                    crossing = 0.0
                until = crossing + exploitation.BUDGET_PAUSE_COALESCE_S
                if crossing > 0 and now < until:
                    sent[key] = {"type": kind, "sent_ts": now,
                                 "coalesce_until": until,
                                 "covered": True,
                                 "to": [], "dead": [], "pending": []}
                    self.log("[%s] first mail held %ds to group the pause (%s)"
                             % (kind, int(until - now), _subject(alert)))
                    continue
            if kind != "slo_breach" and entry is not None:
                # #1787 N1 : la relance repart aux destinataires de la levée,
                # pas à ceux que l'état vivant désignerait maintenant (le brief
                # d'un lot sans assigné est atomique, #1026).
                # #3036 : un destinataire écarté à la levée n'a rien reçu ;
                # s'il est vivant maintenant, il reçoit le brief initial (pas
                # une relance), et rien n'est redéposé chez les morts.
                already = {str(n) for n in entry.get("to") or ()}
                fresh = {n: t for n, t in briefs.items() if n not in already}
                # #8196 : une alerte par épisode, l'humain prend le relais
                remind_due = (kind != "follow_up_unfollowed"
                              and not entry.get("reminded") and now - float(
                                  entry["sent_ts"]) >= alert_briefs.REMIND_AFTER_S)
                if remind_due:
                    # #3057 : la relance échue part dans la même passe que le
                    # brief initial d'un destinataire revenu, et la relance
                    # est alors consommée : il ne la reçoit pas à la passe
                    # suivante, quelques minutes après le brief initial.
                    raised = float(entry["sent_ts"])
                    reminders = {n for n in briefs if n in already}
                    briefs = {**fresh, **{n: alert_briefs.reminder(briefs[n], raised, now)
                                          for n in reminders}}
                else:
                    briefs = fresh
                if not briefs:
                    entry["dead"] = sorted(dead)
                    # #3057 : un `pending` encore destinataire serait dans
                    # `fresh` ; ce qui reste a quitté les briefs ou a été
                    # remis depuis : oublié, la passe ne tourne pas à vide.
                    entry["pending"] = []
                    if entry.get("coalesce_until") is not None:
                        # #8266 : la fenêtre de regroupement n'a plus de
                        # destinataire ; elle ne rejoue pas à chaque passe.
                        del sent[key]
                    continue
            payload = {"alert": kind, "reminder": False}
            # #789 t2 (canon §9) : l'urgence portée par l'alerte elle-même
            # (un P1) est propagée au courrier d'agent ; le type reste la
            # règle générale (L242b (5) : le point de l'auditeur).
            if kind in URGENT_TYPES or alert.get("urgent"):
                payload["urgent"] = True
            for field_ in ("module", "rule", "project", "declaration_id", "subject",
                           "lot", "agents", "lots", "harness", "account", "gauge",
                           "idle_agents"):
                if alert.get(field_) is not None:
                    payload[field_] = alert[field_]
            if kind == "packet_ready_waiting" and alert.get("lots") is not None:
                payload["lots"] = _alert_lot_ids(alert)
            if kind == "mail_undeliverable":
                # Contrat du courrier d'orchestrateur (L118/#3036) : le
                # destinataire mort, la raison et le compte, pour que le
                # lecteur puisse relivrer sans relire l'alerte.
                payload.update(recipient=alert.get("agent"), reason=alert.get("reason"),
                               count=alert.get("value"),
                               # contrat historique du courrier d'orchestrateur
                               # (`_brief_orchestrators`), pour ses lecteurs
                               agents=list(alert.get("agents") or ()),
                               lots=list(alert.get("lots") or ()))
            if kind == "slo_breach":
                # #6642 : la mesure de l'auditeur (#207200) lit le lot
                # (`payload.lot`), l'étape et le palier dans le payload.
                payload.update(step=alert.get("step"), level=alert.get("level"))
            # pas de `work_item_id` : un message lié au lot compterait comme
            # son activité (stagnation) et effacerait l'alerte qu'il signale.
            # #6642 (accepté par mesh-design, #207423) : ne pas l'ajouter pour
            # mesurer — `lot`, `step` et `level` sont dans le payload.
            delivered = []
            woken_slo: list = []
            vehicle_passive: set = set()
            suppressed: set = set()
            # #7625 : un compte rendu de pause budget ne se répète pas tant que
            # l'état n'a pas changé. L'identité est celle de la pause (famille
            # et compte depuis #8266, agent et hôte sinon), et l'empreinte
            # ignore la durée, l'échéance reculée et les relevés de jauge (le
            # texte, lui, les porte) ; le passage de l'échéance annoncée et
            # l'ensemble des agents, eux, sont un changement d'état. Un rappel
            # repart au plus toutes les `alert_briefs.REMIND_AFTER_S` (6 h).
            report_label = report_fp = None
            if kind == "budget_pause_long":
                if alert.get("grouped") or (
                        alert.get("harness") and alert.get("account")):
                    report_label = "budget_pause_long:%s:%s" % (
                        alert.get("harness") or "", alert.get("account") or "")
                else:
                    report_label = "budget_pause_long:%s:%s" % (
                        alert.get("agent") or "", alert.get("host") or "")
                resume_ts = alert.get("resume_ts")
                try:
                    passed = resume_ts is not None and float(resume_ts) <= now
                except (TypeError, ValueError):
                    passed = False
                report_fp = json.dumps(
                    [kind, alert.get("agent"), alert.get("host"), alert.get("harness"),
                     alert.get("account"), sorted(alert.get("agents") or ()),
                     bool(alert.get("waits_reset")), alert.get("resume_kind"), passed,
                     bool(alert.get("covered_by_decision"))],
                    sort_keys=True, ensure_ascii=False)
            quiet = alert_briefs.quiet_modes(
                alert, briefs, by_name,
                avatar_names=(avatar,) if avatar else (),
                desk_names=route_names, now=now, relauncher=relauncher)
            for name, text in sorted(briefs.items()):
                if not self._effects_open():
                    break
                if self.dry_run:
                    self.log("[%s] mail to %s (dry run): %s" % (kind, name, text))
                    continue
                decision = quiet.get(name) or {"payload": {}, "reason": ""}
                meta = dict(payload, reminder=name in reminders, **decision["payload"])
                # #11490 : un gardien en copie lit qui relance et jusqu'à quand.
                text = alert_briefs.with_relauncher(text, decision["payload"])
                mode = mail.passive_reason({"payload": meta}) or "wake"
                reason = decision["reason"] if mode != "wake" \
                    else alert_briefs.wake_reason(alert, name, meta)
                try:
                    if kind == "slo_breach" and alert.get("lot"):
                        # #3512: the alert snapshot can predate a merge. Check
                        # again before each delivery, including the desk thread.
                        item = storage.of(db).work.get(int(alert["lot"]))
                        # A missing row is no evidence that delivery happened.
                        if item is not None and item.get("state") in lifecycle.COMPLETED:
                            break
                        if item is not None and alert.get("step") == "verdict_merge":
                            from . import slo_delivery
                            if slo_delivery.merge_observed(
                                    self.cfg, db, item, overview=listing):
                                break
                            # #11568 : l'instantané d'alerte peut précéder la
                            # fusion du paquet porteur ; relire son état juste
                            # avant l'envoi. Une unité d'un paquet ouvert ou
                            # fusionné n'est pas en retard `freeze-not-head`.
                            candidate = ((alert.get("waiting") or {})
                                         .get("candidate") or {})
                            if candidate.get("code") == "freeze-not-head":
                                from . import forge_packets
                                try:
                                    carried = forge_packets.carried_unit(
                                        db, self.cfg, item, None, now=now,
                                        read_forge=not self.dry_run)
                                except Exception:  # noqa: BLE001 — doute : envoi
                                    carried = None
                                if carried:
                                    break
                    if name.startswith("thread:"):
                        # #3036 : la route humaine — le fil lisible du lot,
                        # comme la copie de l'avatar externe (#2602/#2640).
                        thread_name = name.split(":", 1)[1]
                        if fil.record(self.cfg, db, sender=work.SYSTEM_SENDER,
                                      recipients=[thread_name], text=text,
                                      project=alert.get("project"), lot=alert.get("lot"),
                                      meta=meta) is None:
                            continue
                    elif kind in ("module_deviation", "release_project_undeclared"):
                        if not self._send_module_brief(db, alert, name, text, meta):
                            continue
                    else:
                        message_id = mail.send(
                            db, work.SYSTEM_SENDER, name, text, kind="event",
                            payload=meta, report=report_label,
                            report_fingerprint=report_fp)
                        if message_id is None:
                            # #7625 : le même compte rendu est déjà dans sa
                            # boîte ; le destinataire n'est ni dans `to` ni en
                            # `pending`, et l'épisode n'est pas rejoué à chaque
                            # passage.
                            suppressed.add(name)
                            self.log("[%s] identical report to %s within %d h: "
                                     "not sent" % (kind, name,
                                                   int(mail.REPORT_REMIND_S // 3600)))
                            continue
                    delivered.append(name)
                    # #10001 : un courrier de brief a quitté ; l'état qui
                    # empêche sa relance doit survivre à une coupure.
                    if not self.dry_run:
                        self.delivery_dirty = True
                    if kind == "slo_breach" and mode == "wake" \
                            and not name.startswith("thread:"):
                        woken_slo.append(name)
                    if (kind == "slo_breach" and mode != "wake"
                            and alert_briefs.slo_vehicle_wait(alert, name)):
                        vehicle_passive.add(name)
                    self.log("[%s] %s delivered to %s [%s: %s]" % (
                        kind, "reminder" if meta["reminder"] else "mail", name,
                        mode, reason))
                except Exception as exc:  # noqa: BLE001
                    self.log("[%s] mail to %s not delivered (%s)" % (kind, name, exc))
            # #3036 : une remise qui n'a pas eu lieu (destinataire filtré,
            # envoi en échec) ne crée pas d'entrée et ne compte pas « fait » :
            # le passage suivant réessaie. Une remise au fil lisible compte,
            # elle.
            if not delivered and not self.dry_run:
                if entry is not None:
                    entry["dead"] = sorted(dead)
                    if kind != "slo_breach":
                        # #3036 : l'échec transitoire d'un destinataire reste
                        # à tenter ; il n'est ni dans `to` (réussi) ni dans
                        # `dead` (écarté). #7625 : un compte rendu identique
                        # supprimé n'est pas une remise en échec — il est déjà
                        # dans la boîte et ne doit pas faire tourner la passe.
                        entry["pending"] = sorted(set(briefs) - set(dead) - suppressed)
                if not suppressed or kind == "slo_breach":
                    continue
            if kind == "slo_breach":
                if delivered:
                    sent[key] = {"type": kind, "sent_ts": now,
                                 "lot": alert.get("lot"), "lot_state": alert.get("lot_state"),
                                 # #2640: a human-assigned lot carries its holder in
                                 # `responsible`, not `agent`; the ledger must keep the
                                 # actual assignee or an absent pass resends.
                                 "agent": alert.get("agent") or alert.get("responsible"),
                                 "reminded": True,
                                 # #3100 : remis par ce notificateur, aux
                                 # seuls vivants ; `to` fait foi ensuite.
                                 "live_routed": True,
                                 "to": sorted(set((entry or {}).get("to") or ()) | set(delivered)),
                                 # #9892 : servis en mode passif d'attente de
                                 # véhicule, à réveiller une fois si l'attente
                                 # devient actionnable au même palier.
                                 "vehicle_passive": sorted(
                                     (set((entry or {}).get("vehicle_passive") or ())
                                      - set(delivered)) | vehicle_passive)}
                # #11490 : le relanceur du palier, relu aux passes suivantes ;
                # sans relanceur nommé (un seul gardien servi), celui qui a été
                # réveillé l'est de fait : un gardien revenu ensuite lit en
                # `info` au lieu de relancer une seconde fois.
                # #11502 : sans remise (simulation `dry_run`), pas d'entrée à
                # compléter : rien n'est gardé.
                if not relauncher and len(woken_slo) == 1:
                    relauncher = woken_slo[0]
                if relauncher and delivered:
                    sent[key]["relauncher"] = relauncher
            elif entry is None:
                reset_rebriefed = None
                if kind == "budget_pause_long":
                    # #7572 B1 : une remise à zéro re-briefée une fois ne doit
                    # pas rouvrir l'épisode à chaque passe ; une échéance déjà
                    # passée au premier brief n'en mérite pas un second (le
                    # brief lui-même est le signal).
                    reset_rebriefed = (self.state.get("reset_rebriefed")
                                       or {}).pop(key, None)
                    resume_ts = alert.get("resume_ts")
                    if alert.get("resume_kind") == "reset" and resume_ts is not None \
                            and float(resume_ts) <= now:
                        reset_rebriefed = float(resume_ts)
                sent[key] = {"type": kind, "sent_ts": now,
                             # `mail_undeliverable` reste un envoi unique à la
                             # levée (comportement L118) : une relance de 6 h
                             # n'ajouterait rien au courrier déjà en souffrance.
                             # #6824 : une pause critique est un épisode continu
                             # (compte, fenêtre) ; sa durée est couverte par
                             # `budget_pause_long`, pas par un second brief.
                             # #7572 : une pause budget n'est plus redite à
                             # chaque relevé ; une attente de remise à zéro
                             # (#7175, rien à faire) n'a pas de relance, mais
                             # une pause avec geste attendu (#1466) garde la
                             # sienne — une panne de configuration ne doit pas
                             # se taire.
                             "reminded": kind in ("mail_undeliverable", "review_family_paused",
                                                  "critical_budget_pause")
                             # #7175 : une attente de remise à zéro, sans relance
                             # #8266 : une pause couverte par une décision
                             # owner datée est un rapport d'information ; pas
                             # de relance tant que la couverture court.
                             or bool(alert.get("waits_reset"))
                             or bool(alert.get("covered_by_decision")),
                             "resume_ts": alert.get("resume_ts"),
                             "resume_kind": alert.get("resume_kind"),
                             "reset_rebriefed": reset_rebriefed,
                             # #8266 : l'état de couverture au moment du
                             # courrier ; sa chute rouvre un brief qui réveille.
                             "covered": bool(alert.get("covered_by_decision")),
                             "to": sorted(set(delivered)),
                             # #3036 : les écartés, pour réévaluer la passe
                             # suivante et remettre à qui est revenu, et les
                             # remises en échec, distinctes des réussies.
                             "dead": sorted(dead),
                             "pending": sorted(set(briefs) - set(delivered) - set(dead) - suppressed)}
            else:
                # #8266 : la fenêtre de regroupement a produit son courrier.
                entry.pop("coalesce_until", None)
                entry["covered"] = bool(alert.get("covered_by_decision"))
                entry["to"] = sorted(set(entry.get("to") or ()) | set(delivered))
                entry["dead"] = sorted(dead)
                entry["pending"] = sorted(set(briefs) - set(delivered) - set(dead) - suppressed)
                if alert.get("covered_by_decision") or alert.get("waits_reset"):
                    # #8266/#7175 : rapport couvert ou attente de remise à
                    # zéro — pas de relance de 6 h tant que l'état tient.
                    entry["reminded"] = True
                if remind_due:
                    entry["reminded"] = True
                    # #5461 : la garde contre l'oscillation se mesure depuis
                    # ce dernier envoi, pas depuis le brief initial.
                    entry["reminded_ts"] = now
        # #3057 : l'état des destinataires vu à cette évaluation, pour que les
        # passes suivantes sachent si quelque chose a changé ; une entrée non
        # évaluée (préparation en échec) garde l'ancien et sera reprise.
        for key, _alert, _entry in due:
            entry = sent.get(key)
            if entry is not None and entry.get("type") != "slo_breach" \
                    and key not in unevaluated:
                entry["down"] = down(entry)

    def _send_module_brief(self, db, alert, name, text, payload):
        """Reauthorize under a recipient row lock, held through mailbox commit.

        Canon roles are reread after the lock, not reused from collection or
        preparation. Thread recording happens only after commit and explicitly
        in the finding's project, independently of the recipient's team.
        """
        from . import canon, fil, mail, sous_utilisation, work
        project = alert.get("project")
        if not project:
            return False
        with db.transaction() as tx:
            row = storage.of(tx).mailbox.lock_recipient(name)
            if row is None:
                return False
            canons = canon.load_configured(self.cfg) if self.cfg.canon else []
            orchestrators = sous_utilisation.role_orchestrators(canons)
            auditors = sous_utilisation.role_orchestrators(canons, alert_briefs.AUDITOR_ROLES)
            authorized = (name in orchestrators and row.get("chantier") == project
                          and name in (alert.get("orchestrators") or ())) \
                or (name in auditors and row.get("chantier") in (None, "", project))
            if not authorized:
                return False
            message_id = mail.send(tx, work.SYSTEM_SENDER, name, text, kind="event",
                                   payload=payload, thread=False)
        if message_id is None:
            # #7625 : le même compte rendu est déjà dans sa boîte.
            return True
        # #10001 : le courrier du module a quitté.
        self.delivery_dirty = True
        fil.record(self.cfg, db, sender=work.SYSTEM_SENDER, recipients=[name], text=text,
                   project=project, mailbox_ids=[message_id], meta={"kind": "event"})
        return True

    # -- résolution -----------------------------------------------------------
    def _resolve_avatar(self, entry: dict, now: float, db) -> None:
        """La résolution suit l'alerte déposée chez l'avatar (#7634)."""
        avatar = entry.get("avatar")
        if not avatar:
            self._record("resolved", entry, "abandonnee", {})
            return
        if db is None or self.dry_run:
            self._record("resolved", entry, "sans_envoi", {})
            return
        message = render(entry["alert"], "resolved", now,
                         raised_ts=entry.get("raised_ts"))
        try:
            # #11277 : une résolution ne demande aucun geste à l'avatar : elle
            # est lue à son tour suivant, sans réveil (une session longue
            # réveillée après plus d'une heure réécrit tout son cache).
            mail.send(db, work.SYSTEM_SENDER, avatar, message.text, kind="event",
                      payload={"alert": entry["alert"].get("type"),
                               "human": entry.get("human"), "avatar": avatar,
                               "key": entry.get("key"), "info": True})
        except Exception as exc:  # noqa: BLE001 — la résolution ne bloque pas
            self.log("[%s] avatar %s resolution not delivered: %s"
                     % (entry["alert"].get("type"), avatar,
                        _clean(_scrub(exc, ()), 160)))
            self._record("resolved", entry, "abandonnee", {})
            return
        # #10001 : la résolution a quitté ; son état doit survivre au gel.
        self.delivery_dirty = True
        self._record("resolved", entry, "avatar", {})

    def _resolved(self, key: str, entry: dict, now: float, db=None) -> None:
        if not self._effects_open():
            # #10001 B (relecture auditeur) : l'appelant a déjà retiré
            # l'entrée de `active`. L'état coupé par le gel étant désormais
            # écrit, la résolution qui n'est pas partie serait perdue avec
            # elle ; on remet l'entrée en place pour la passe suivante.
            self.state["active"].setdefault(key, entry)
            self.local_resolved_keys.discard(key)
            return
        alert, human = entry["alert"], entry.get("human")
        status = entry.get("status")
        if status == "avatar":
            self._resolve_avatar(entry, now, db)
            return
        if alert.get("type") in QUIET_RESOLUTION_TYPES:
            # L124 : l'humain a répondu (ou la demande est retirée) : rien à envoyer
            self._record("resolved", entry, "sans_envoi", {})
            return
        if (alert.get("type") == "slo_breach" and human
                and human == normalize_human(self.ncfg.default_human)):
            # #2395 : une résolution de dépassement ne part pas non plus sur le
            # bureau de l'owner — y compris pour une entrée persistée par
            # l'ancienne politique, ou si son type a été configuré.
            self.log("alert resolved [%s] %s: owner notification suppressed (#2395)"
                     % (alert.get("type"), _subject(alert)))
            self._record("resolved", entry, "sans_envoi", {})
            return
        if status in ("acknowledged", "notifiee"):
            self._record("resolved", entry, "sans_envoi", {})
            return
        if status in ("sans_destinataire", "sans_canal", "nouvelle"):
            self.log("alert resolved [%s] %s (never sent: %s)" % (
                alert.get("type"), _subject(alert), _DELIVERY_LABELS.get(status, status)))
            self._record("resolved", entry, status, {})
            return
        if status == "resumee":
            bucket = self._bucket(human)
            self._adopt_summary_entry(entry, bucket)
            if self._quiet_hold(entry, human, now, event="resolved"):
                return
            self._summary_add(bucket, "resolved", entry)
            return
        # #3536 : un repli livré n'est pas une livraison du primaire ; la
        # résolution ne repart pas sur le pseudo-canal `primaire→repli`.
        delivered = [name for name, st in entry["channels"].items()
                     if st.get("ok") and not st.get("fallback_of")]
        if not delivered:
            self.log("alert [%s] %s resolved before any successful primary send: "
                     "nothing is sent" % (alert.get("type"), _subject(alert)))
            self._record("resolved", entry, "abandonnee", {})
            return
        resolved = {"alert": alert, "raised_ts": entry.get("raised_ts"), "resolved_ts": now,
                    "ack_subjects": entry.get("ack_subjects"),
                    "human": human, "source": entry.get("source"), "status": "envoi",
                    "channels": {name: {"ok": False, "attempts": 0, "error": None}
                                 for name in delivered}}
        if self._quiet_hold(resolved, human, now, event="resolved"):
            # #8345 : la résolution attend la sortie de la fenêtre avec la
            # levée qu'elle clôt ; le résumé la compte une seule fois.
            self._record("resolved", resolved, "resumee", {})
            return
        if not self._allow(human, now):
            self._summary_add(self._bucket(human), "resolved", resolved)
            self._record("resolved", resolved, "resumee", {})
            return
        self._attempt(resolved, "resolved", now)
        # #3576 : garder l'entrée même quand l'envoi a réussi. Le passage
        # local tourne AVANT la lecture de l'état partagé ; c'est cette entrée
        # qui dit à `_merge_local_state` de retirer la clé de `active` du
        # document partagé (sinon la console calme la re-résout à chaque
        # tick). Le passage complet supprime une entrée soldée dans le même
        # tour (boucle `resolved` de `run_pass`), donc rien ne s'accumule.
        self.state["resolved"][key] = resolved

    # -- envoi ----------------------------------------------------------------
    def _pending(self, entry: dict) -> list:
        return [name for name, st in entry.get("channels", {}).items()
                if not st.get("ok") and st.get("attempts", 0) < self.ncfg.max_attempts]

    def _retry(self, entry: dict, event: str, now: float, db=None) -> None:
        if not self._effects_open():
            return
        if event == "raised" and entry.get("status") == "avatar":
            self._avatar_followup(entry, now, db)
            return
        if entry.get("status") == "envoi" and self._pending(entry):
            self._attempt(entry, event, now)

    def _attempt(self, entry: dict, event: str, now: float) -> None:
        if not self._effects_open():
            return
        message = render(entry["alert"], event, now, raised_ts=entry.get("raised_ts"))
        # #3536 : l'identité que porte un canal qui en a besoin — le registre
        # `notified` (#2395) haché, donc stable d'un redémarrage à l'autre ;
        # l'instant est figé au premier essai pour que deux essais envoient les
        # mêmes octets. Un épisode sans `since` (`account_overage`) n'a pas
        # d'identité au registre : son `raised_ts`, figé dans l'entrée,
        # distingue deux occurrences successives sans changer l'identité des
        # retries (relecture cx3 B/P2).
        since = _since_of(entry["alert"])
        episode = since if since is not None else round(
            float(entry.get("raised_ts") or now), 3)
        identity = _notification_id(key_of(entry["alert"]), _entry_severity(entry),
                                    entry.get("human"), episode)
        if entry["alert"].get("type") == app_alerts.ALERT_TYPE and int(entry["alert"].get("app_revision") or 1) > 1:
            identity = json.dumps([identity, int(entry["alert"]["app_revision"])], ensure_ascii=False)
        occurred_at = entry.get("occurred_at") or iso_utc(now)
        entry["occurred_at"] = occurred_at
        message = replace(message, alert_id=alert_id_for(identity),
                          occurred_at=occurred_at)
        results = {}
        fallbacks = {}
        for name in self._pending(entry):
            st = entry["channels"][name]
            if st.get("fallback_of"):
                continue                # un repli : traité après les primaires
            channel = self._channel_named(name)
            if channel is None:          # canal retiré de la configuration
                st.update(attempts=self.ncfg.max_attempts, error="channel removed")
                continue
            ok, error = self._send(channel, message)
            if not ok and isinstance(error, HoldRefused):
                # #10001 : le gel a coupé l'envoi ; l'essai n'a pas eu lieu.
                break
            st["attempts"] = st.get("attempts", 0) + 1
            if ok:
                st.update(ok=True, error=None, ts=round(now, 3))
                results[name] = "a_blanc" if self.dry_run else "ok"
                # #9928 : un avis est livré dès le premier canal primaire ;
                # la ligne quitte la file avant l'écriture de l'état.
                self._notice_mark(entry)
                continue
            if error.permanent:
                st["attempts"] = self.ncfg.max_attempts
            st["error"] = str(error)
            results[name] = "failed: %s" % error
            last = st["attempts"] >= self.ncfg.max_attempts
            self.log("[%s] %s → %s, channel %s: %s%s" % (
                entry["alert"].get("type"), _subject(entry["alert"]), entry.get("human"),
                name, error,
                " — GIVING UP (%d attempt(s))" % st["attempts"] if last
                else " — retried on next pass (%d/%d)"
                % (st["attempts"], self.ncfg.max_attempts)))
            if channel_fallback(channel):
                self._channel_fallback(entry, channel, message, st, error, fallbacks)
        # #3536 (relecture cx1 B/P1) : le repli garde son propre compteur et
        # son propre état `pending`. Il part dans le même passage (immédiat sur
        # erreur permanente) et il est retenté même quand le primaire est
        # épuisé — sinon un premier échec temporaire du repli perdait l'alerte.
        for name in [name for name in self._pending(entry)
                     if (entry["channels"].get(name) or {}).get("fallback_of")]:
            result = self._attempt_fallback(entry, name, message, now)
            if result is not None:
                results[name] = result
                fallbacks[entry["channels"][name].get("target") or name] = result
        if results:
            primary_ok = any(
                value == "ok" and not (entry["channels"].get(name) or {}).get("fallback_of")
                for name, value in results.items())
            delivery = ("a_blanc" if self.dry_run else
                        "envoyee" if any(v == "ok" for v in results.values()) else "echec")
            if event == "raised" and primary_ok:
                # #2395 : au moins un canal a livré — l'alerte est marquée au
                # registre AVANT le journal, pour qu'un arrêt juste après ne la
                # fasse pas repartir à la reprise. Un échec total n'est pas
                # marqué : les canaux restent retentés comme avant.
                # #3536 : un repli réussi ne compte pas — le primaire continue,
                # pour que la ligne durable de l'app existe quand l'API revient.
                self._mark_notified(entry, now)
            self._record(event, entry, delivery, results, message,
                         fallback=fallbacks or None)

    def _channel_fallback(self, entry: dict, channel: Channel, message: Message,
                          st: dict, error: ChannelError, out: dict) -> None:
        """#3536 : met le repli déclaré d'un canal de module en attente.

        Déclenché au 2e échec consécutif ou tout de suite sur une erreur
        permanente ; une seule fois par alerte (registre `fallback`). Le texte
        porte le préfixe que le module déclare ; le primaire reste retenté, et
        un repli réussi ne vaut pas livraison du primaire.
        """
        name = channel_fallback(channel)
        if not name:
            return
        target = self.ncfg.channels.get(str(name))
        if target is None or target.name == channel.name:
            return
        # #3536 (relecture dev4/cx1, cas max_attempts=1) : le seuil de
        # déclenchement ne doit pas dépasser le nombre d'essais configuré,
        # sinon un échec transitoire du dernier essai n'ouvre jamais le repli.
        threshold = min(2, self.ncfg.max_attempts)
        if not (error.permanent or int(st.get("attempts") or 0) >= threshold):
            return
        key = "%s→%s" % (channel.name, target.name)
        if key in entry.setdefault("channels", {}):
            return
        alert_id = message_alert_id(message)
        if alert_id in (self.state.get("fallback") or {}):
            out[target.name] = "déjà envoyé"
            return
        entry["channels"][key] = {"ok": False, "attempts": 0, "error": None,
                                  "fallback_of": channel.name,
                                  "target": target.name}
        out[target.name] = "en attente"

    def _attempt_fallback(self, entry: dict, name: str, message: Message,
                          now: float) -> str | None:
        """Envoie (ou annule) un repli en attente ; rend le résultat du journal."""
        if not self._effects_open():
            return None
        st = entry["channels"][name]
        if st.get("ok"):
            return None
        primary = entry["channels"].get(str(st.get("fallback_of") or ""))
        if primary is not None and primary.get("ok"):
            # le primaire a fini par livrer : le repli n'a plus d'objet
            st.update(ok=True, error=None, cancelled=True)
            return "annulé"
        target = self.ncfg.channels.get(str(st.get("target") or ""))
        if target is None:
            st.update(attempts=self.ncfg.max_attempts,
                      error="fallback channel removed")
            return "failed: fallback channel removed"
        primary_channel = self.ncfg.channels.get(str(st.get("fallback_of") or ""))
        prefix = channel_fallback_prefix(primary_channel) if primary_channel else ""
        fallback = replace(message, title="[repli] " + message.title,
                           body=prefix + message.body)
        ok, failure = self._send(target, fallback)
        if not ok and isinstance(failure, HoldRefused):
            # #10001 : le gel a coupé le repli ; aucun essai n'est consommé.
            return None
        st["attempts"] = st.get("attempts", 0) + 1
        if ok:
            st.update(ok=True, error=None, ts=round(now, 3))
            self._notice_mark(entry)
            self.state.setdefault("fallback", {})[message_alert_id(message)] = \
                round(now, 3)
            self.log("[%s] %s: fallback %s sent (primary: %s)"
                     % (message.kind or "alert", _clean(message.title, 80),
                        target.name, _clean(primary.get("error") if primary else "", 120)))
            return "a_blanc" if self.dry_run else "ok"
        st["error"] = str(failure)
        if failure.permanent:
            st["attempts"] = self.ncfg.max_attempts
        last = st["attempts"] >= self.ncfg.max_attempts
        self.log("[%s] %s: fallback %s failed: %s%s"
                 % (message.kind or "alert", _clean(message.title, 80),
                    target.name, failure,
                    " — GIVING UP (%d attempt(s))" % st["attempts"] if last
                    else " — retried on next pass (%d/%d)"
                    % (st["attempts"], self.ncfg.max_attempts)))
        return "failed: %s" % failure

    def _send(self, channel: Channel, message: Message) -> tuple:
        if not self._effects_open():
            # Dernier verrou : un chemin d'envoi ajouté plus tard ne peut pas
            # pousser depuis un détenteur périmé, même s'il a oublié son garde ;
            # #9994 : ni depuis une passe où un gel vient d'être vu.
            if self._hold_tripped():
                # #10001 : refus distingué d'un échec de canal ; les appelants
                # ne le comptent pas comme un essai.
                return False, HoldRefused("maintenance hold")
            return False, ChannelError("alerts delivery lease lost")
        try:
            self.sender.send(channel, message)
            # #10001 : l'effet a quitté ; son état doit survivre à une
            # coupure de la passe (gel, arrêt) ou l'alerte repartirait.
            if not self.dry_run:
                self.delivery_dirty = True
            return True, None
        except ChannelError as exc:
            return False, exc
        except Exception as exc:   # un canal ne fait jamais tomber les autres
            return False, ChannelError("unexpected error: %s"
                                       % _clean(_scrub(exc, channel_secrets(
                                           channel, getattr(self.sender, "env", None))),
                                           160))

    # -- débit ----------------------------------------------------------------
    def _allow(self, human: str, now: float) -> bool:
        limit = self.ncfg.rate_per_minute
        window = [t for t in self.state["rate"].get(human, []) if now - t < RATE_WINDOW_S]
        if limit and len(window) >= limit:
            self.state["rate"][human] = window
            return False
        window.append(now)
        self.state["rate"][human] = window
        return True

    # -- résumés de débit (#2395 : membres identifiés) -------------------------
    @staticmethod
    def _summary_member(entry: dict, human: str) -> dict:
        alert = entry.get("alert") or {}
        since = _since_of(alert)
        # #3536 (B/P2 cx3) : un épisode sans `since` (`account_overage`) n'a
        # pas d'identité au registre. Son `raised_ts`, figé dans l'entrée, doit
        # entrer dans l'identité du membre de résumé : sinon deux occurrences
        # successives partagent le même membre et la seconde est perdue quand
        # le premier épisode se clôt.
        episode = since
        if episode is None:
            raised = entry.get("raised_ts")
            try:
                episode = round(float(raised), 3) if raised is not None else None
            except (TypeError, ValueError):
                episode = None
        return {"key": entry.get("key") or key_of(alert),
                "severity": _entry_severity(entry),
                "type": alert.get("type"),
                "app_revision": alert.get("app_revision"),
                "since": since,
                "episode": episode,
                "human": human,
                # #8345 : une alerte urgente freinée par le débit garde son
                # urgence dans le résumé (une application la porte par ce seul
                # booléen, son type ne dit rien à `URGENT_TYPES`).
                "urgent": alert_urgent(alert)}

    @staticmethod
    def _summary_member_id(member: dict) -> str:
        """L'identité d'un membre : clé, sévérité, humain et épisode — `since`
        quand il existe, sinon le `raised_ts` de secours (#3536 B/P2 cx3)."""
        episode = member.get("episode")
        if episode is None:
            episode = member.get("since")
        identity = _notification_id(member.get("key"), member.get("severity"),
                                    member.get("human"), episode)
        revision = member.get("app_revision")
        if member.get("type") == app_alerts.ALERT_TYPE and int(revision or 1) > 1:
            return json.dumps([identity, int(revision)], ensure_ascii=False)
        return identity

    def _owner_human(self, human) -> bool:
        owner = normalize_human(self.ncfg.default_human)
        return bool(owner) and normalize_human(human) == owner

    def _summary_forbidden(self, human, kind) -> bool:
        return kind == "slo_breach" and self._owner_human(human)

    def _legacy_summary_members(self, human, kind, count, exclude=()) -> list:
        """Membres d'un ancien compte `{type: n}`.

        Chaque compte est raccordé à une entrée active `resumee` du même
        humain et du même type quand le raccord est identifiable (autant
        d'entrées que de comptes) ; sinon l'identité reste synthétique : le
        compte est rendu, sans prétendre dédoublonner une alerte précise."""
        excluded = set(exclude)
        candidates = []
        for entry in (self.state.get("active") or {}).values():
            if not isinstance(entry, dict):
                continue
            if entry.get("human") != human or entry.get("status") != "resumee":
                continue
            if (entry.get("alert") or {}).get("type") != kind:
                continue
            member = self._summary_member(entry, human)
            if self._summary_member_id(member) not in excluded:
                candidates.append(member)
        candidates.sort(key=self._summary_member_id)
        members = list(candidates) if len(candidates) <= count else []
        for index in range(max(count - len(members), 0)):
            members.append({"key": "legacy:%s:%s:%d" % (human, kind, index),
                            "severity": None, "type": kind, "human": human})
        return members

    def _adopt_summary_entry(self, entry: dict, bucket: dict | None = None) -> None:
        """Raccorde un ancien compte de résumé à l'entrée qui se résout.

        L'entrée a déjà quitté `active` au moment de `_resolved` : ce raccord
        remplace une identité synthétique du même type par la vraie identité
        (clé, sévérité canonique, humain), pour que le résumé et le retour de
        l'alerte partagent le registre (#2395 B2, reprise legacy)."""
        human = entry.get("human")
        if not human:
            return
        if bucket is None:
            bucket = self._bucket(human)
        member = self._summary_member(entry, human)
        identity = self._summary_member_id(member)
        raised = bucket.get("raised") or {}
        if identity in raised:
            return
        kind = (entry.get("alert") or {}).get("type")
        for old_id, old in list(raised.items()):
            if (isinstance(old, dict) and old.get("type") == kind
                    and str(old.get("key") or "").startswith("legacy:")):
                del raised[old_id]
                raised[identity] = member
                return

    def _normalize_summary_raised(self, human, raised) -> dict:
        out = {}
        if not isinstance(raised, dict):
            return out
        legacy = {}
        for identity, member in raised.items():
            if isinstance(member, dict):
                normalized = {"key": member.get("key") or str(identity),
                              "severity": member.get("severity"),
                              "type": member.get("type"),
                              "app_revision": member.get("app_revision"),
                              "since": member.get("since"),
                              "episode": member.get("episode"),
                              "human": human,
                              "urgent": bool(member.get("urgent"))}
                if self._summary_forbidden(human, normalized["type"]):
                    self.log("owner rate summary: slo_breach member filtered (#2395)")
                    continue
                out[self._summary_member_id(normalized)] = normalized
                continue
            # Ancien format `{type: compte}` : les identités n'étaient pas
            # gardées. On tente de les raccorder aux entrées actives encore
            # présentes (même humain, même type) avant de synthétiser.
            kind = str(identity)
            count = int(member or 0)
            if self._summary_forbidden(human, kind):
                if count:
                    self.log("owner rate summary: %d slo_breach alert(s) filtered (#2395)"
                             % count)
                continue
            legacy[kind] = legacy.get(kind, 0) + count
        for kind, count in legacy.items():
            for normalized in self._legacy_summary_members(human, kind, count,
                                                           exclude=out):
                out[self._summary_member_id(normalized)] = normalized
        return out

    def _normalize_summary_resolved(self, human, resolved) -> dict:
        if isinstance(resolved, dict):
            out = {}
            for identity, member in resolved.items():
                if not isinstance(member, dict):
                    continue
                normalized = {"key": member.get("key") or str(identity),
                              "severity": member.get("severity"),
                              "type": member.get("type"),
                              "app_revision": member.get("app_revision"),
                              "since": member.get("since"),
                              "episode": member.get("episode"),
                              "human": human,
                              "urgent": bool(member.get("urgent"))}
                if self._summary_forbidden(human, normalized["type"]):
                    continue
                out[self._summary_member_id(normalized)] = normalized
            return out
        count = int(resolved or 0)
        if not count:
            return {}
        if self._owner_human(human):
            # Un compte de l'ancien format ne dit pas le type : impossible de
            # garantir qu'aucun slo_breach n'y figure (règle owner 18/10).
            self.log("owner rate summary: %d untyped resolution(s) filtered (#2395)"
                     % count)
            return {}
        out = {}
        for index in range(max(count, 0)):
            normalized = {"key": "legacy-resolved:%s:%d" % (human, index),
                          "severity": None, "type": None, "human": human}
            out[self._summary_member_id(normalized)] = normalized
        return out

    def _normalize_summary_bucket(self, human, bucket) -> dict:
        if not isinstance(bucket, dict):
            bucket = {}
        bucket["raised"] = self._normalize_summary_raised(human, bucket.get("raised"))
        bucket["resolved"] = self._normalize_summary_resolved(human, bucket.get("resolved"))
        bucket["attempts"] = int(bucket.get("attempts") or 0)
        if not isinstance(bucket.get("channels"), dict):
            bucket["channels"] = {}
        frozen = bucket.get("frozen")
        if isinstance(frozen, dict):
            for event in ("raised", "resolved"):
                if not isinstance(frozen.get(event), dict):
                    frozen[event] = {}
        elif "frozen" in bucket:
            bucket.pop("frozen", None)
        return bucket

    def _bucket(self, human: str) -> dict:
        bucket = self.state["summary"].get(human)
        if not isinstance(bucket, dict):
            bucket = {}
            self.state["summary"][human] = bucket
        return self._normalize_summary_bucket(human, bucket)

    def _summary_add(self, bucket: dict, event: str, entry: dict) -> None:
        human = entry.get("human")
        if not human:
            return
        member = self._summary_member(entry, human)
        if self._summary_forbidden(human, member.get("type")):
            self.log("[slo_breach] owner summary member refused (#2395)")
            if not bucket.get("raised") and not bucket.get("resolved"):
                self.state["summary"].pop(human, None)
            return
        members = bucket.setdefault(event, {})
        if member.get("type") == app_alerts.ALERT_TYPE:
            for old_id, old in list(members.items()):
                if (isinstance(old, dict) and old.get("type") == member["type"]
                        and all(old.get(k) == member.get(k)
                                for k in ("key", "human", "episode"))):
                    del members[old_id]
        members[self._summary_member_id(member)] = member
        if member.get("urgent"):
            # #8345 : un résumé qui contient une urgence traverse les heures
            # calmes (l'urgence ne peut pas attendre 07:00).
            bucket["urgent"] = True

    def _mark_member_notified(self, member: dict, now: float) -> None:
        human = member.get("human")
        if not human or member.get("since") is None:
            return
        self.state.setdefault("notified", {})[
            self._summary_member_id(member)] = round(float(now), 3)

    def _mark_summary_notified(self, bucket: dict, now: float) -> None:
        for event in ("raised", "resolved"):
            for member in (bucket.get(event) or {}).values():
                if isinstance(member, dict):
                    self._mark_member_notified(member, now)

    def _member_already_notified(self, member: dict) -> bool:
        return self._summary_member_id(member) in (self.state.get("notified") or {})

    def _active_member_ids(self, human: str) -> set:
        ids = set()
        for entry in (self.state.get("active") or {}).values():
            if not isinstance(entry, dict) or entry.get("human") != human:
                continue
            member = self._summary_member(entry, human)
            ids.add(self._summary_member_id(member))
        return ids

    def _drop_notified_members(self, bucket: dict, human: str) -> None:
        """Coordonne un résumé en attente avec le registre (#2395 B2, relecture
        e828508e1) : un `raised` déjà livré — en direct dans cette passe ou par
        un résumé précédent — ne repart pas ; une résolution dont l'alerte est
        revenue (active) est dépassée et ne part pas non plus."""
        active = self._active_member_ids(human)
        frozen = bucket.get("frozen") or {}
        # Un membre de l'épisode figé peut avoir été livré en direct (ou son
        # alerte revenue) depuis le gel : l'épisode est annulé et ses autres
        # membres repartent sous une nouvelle identité, plutôt que de garder
        # un contenu périmé sous le même `alert_id`.
        stale = any(
            isinstance(member, dict) and self._member_already_notified(member)
            for member in (frozen.get("raised") or {}).values())
        stale = stale or any(identity in active
                             for identity in (frozen.get("resolved") or {}))
        if stale:
            self._summary_cancel_frozen(bucket)
        raised = bucket.get("raised") or {}
        for identity, member in list(raised.items()):
            if isinstance(member, dict) and self._member_already_notified(member):
                del raised[identity]
        resolved = bucket.get("resolved") or {}
        for identity in list(resolved):
            if identity in active:
                del resolved[identity]

    def _summary_alert_id(self, human: str, bucket: dict) -> str:
        """L'identité d'un résumé est celle de son épisode de bucket, pas celle
        de son texte (#3536, relecture cx3 B/P2) : deux résumés successifs
        « 1 dead_runner » restent deux lignes dans l'app. L'épisode et
        l'`alert_id` sont figés dans l'état, donc les retries envoient le même
        UUID et l'API #3537 les déduplique."""
        alert_id = bucket.get("alert_id")
        if isinstance(alert_id, str) and alert_id:
            return alert_id
        episode = bucket.get("episode")
        if not isinstance(episode, str) or not episode:
            episode = uuid.uuid4().hex
            bucket["episode"] = episode
        alert_id = alert_id_for("summary|%s|%s" % (human, episode))
        bucket["alert_id"] = alert_id
        return alert_id

    @staticmethod
    def _summary_has_members(bucket: dict) -> bool:
        frozen = bucket.get("frozen") or {}
        return bool(bucket.get("raised") or bucket.get("resolved")
                    or frozen.get("raised") or frozen.get("resolved"))

    @staticmethod
    def _summary_clear_episode(bucket: dict) -> None:
        for key in ("frozen", "alert_id", "episode", "occurred_at", "channels"):
            bucket.pop(key, None)
        bucket["attempts"] = 0

    def _summary_freeze(self, bucket: dict) -> dict:
        """Fige les membres du résumé avant son premier envoi (#3536, relecture
        cx1) : un membre arrivé ensuite ne peut pas changer le contenu sous le
        même `alert_id`, sinon l'API #3537 déduplique le retry et le membre
        ajouté est perdu. Les nouveaux membres forment l'épisode suivant."""
        frozen = bucket.get("frozen")
        if isinstance(frozen, dict) and (frozen.get("raised") or frozen.get("resolved")):
            return frozen
        frozen = {"raised": dict(bucket.get("raised") or {}),
                  "resolved": dict(bucket.get("resolved") or {}),
                  # #8345 : la fenêtre calme et l'urgence appartiennent à
                  # l'épisode figé ; un membre arrivé ensuite forme le suivant.
                  "quiet": bucket.pop("quiet", None),
                  "urgent": bool(bucket.pop("urgent", False))}
        if not frozen["raised"] and not frozen["resolved"]:
            return frozen
        bucket["frozen"] = frozen
        for key in ("alert_id", "episode", "occurred_at", "channels"):
            bucket.pop(key, None)
        return frozen

    def _summary_finish_episode(self, bucket: dict, now: float, *,
                                notified: bool) -> None:
        """Clôt l'épisode figé : ses membres quittent le stock vivant ; ceux
        qui sont arrivés entre-temps restent pour l'épisode suivant."""
        frozen = bucket.get("frozen") or {}
        for event in ("raised", "resolved"):
            live = bucket.get(event) or {}
            for identity in (frozen.get(event) or {}):
                live.pop(identity, None)
        if notified:
            self._mark_summary_notified(frozen, now)
        self._summary_clear_episode(bucket)
        if not bucket.get("raised") and not bucket.get("resolved"):
            # Aucun membre vivant : les marqueurs de l'épisode clos ne doivent
            # pas colorer un futur résumé de débit (#8345).
            bucket.pop("quiet", None)
            bucket.pop("urgent", None)

    def _summary_cancel_frozen(self, bucket: dict) -> None:
        """Annule un épisode figé (membre acquitté) : ses autres membres
        repartent dans le stock vivant sous une nouvelle identité."""
        frozen = bucket.get("frozen") or {}
        for event in ("raised", "resolved"):
            live = bucket.setdefault(event, {})
            for identity, member in (frozen.get(event) or {}).items():
                live.setdefault(identity, member)
        if frozen.get("quiet") and not bucket.get("quiet"):
            bucket["quiet"] = frozen["quiet"]
        if frozen.get("urgent"):
            bucket["urgent"] = True
        self._summary_clear_episode(bucket)

    def _summaries(self, now: float) -> None:
        if not self._effects_open():
            return
        for human in list(self.state["summary"]):
            bucket = self._bucket(human)
            self._drop_notified_members(bucket, human)
            if not self._summary_has_members(bucket):
                # Stock entièrement filtré (ancien résumé SLO owner, #2395 B1).
                del self.state["summary"][human]
                continue
            # #8345 : pendant la fenêtre calme, le résumé attend la sortie —
            # sauf s'il porte une urgence, qui ne peut pas attendre 07:00.
            frozen = bucket.get("frozen")
            frozen_full = (isinstance(frozen, dict)
                           and bool(frozen.get("raised") or frozen.get("resolved")))
            quiet_state_now = self._quiet_state(human, now)
            if quiet_state_now.active and not (
                    bool(frozen.get("urgent")) if frozen_full
                    else bool(bucket.get("urgent"))):
                if not frozen_full:
                    bucket["quiet"] = {
                        "window": quiet_state_now.window.text,
                        "timezone": quiet_state_now.timezone,
                        "ends_at": (quiet_state_now.ends_at.strftime(
                            "%Y-%m-%dT%H:%M:%S%z")
                            if quiet_state_now.ends_at is not None else None)}
                continue
            last = self.state["last_summary"].get(human)
            if last is not None and now - float(last) < RATE_WINDOW_S:
                continue
            channels = self._channels_for(human)
            if not channels:
                self.log("rate summary for %s lost: no channel left" % human)
                del self.state["summary"][human]
                continue
            frozen = self._summary_freeze(bucket)
            alert_id = self._summary_alert_id(human, bucket)
            occurred_at = bucket.get("occurred_at") or iso_utc(now)
            bucket["occurred_at"] = occurred_at
            message = render_summary(frozen, self.cfg.host, alert_id=alert_id,
                                     occurred_at=occurred_at,
                                     quiet=frozen.get("quiet"))
            states = bucket.setdefault("channels", {})
            for channel in channels:
                states.setdefault(channel.name, {"ok": False, "attempts": 0,
                                                 "error": None})
            entry = {"alert": {"type": "summary"}, "human": human,
                     "source": "debit", "channels": states}
            results, fallbacks = {}, {}
            primary_ok = False
            refused = False
            for channel in channels:
                state = states[channel.name]
                if (state.get("fallback_of") or state.get("ok")
                        or int(state.get("attempts") or 0) >= self.ncfg.max_attempts):
                    continue
                sent, error = self._send(channel, message)
                if not sent and isinstance(error, HoldRefused):
                    # #10001 : le gel a coupé le résumé ; aucun essai compté.
                    refused = True
                    break
                state["attempts"] = int(state.get("attempts") or 0) + 1
                if sent:
                    state.update(ok=True, error=None, ts=round(now, 3))
                    results[channel.name] = "a_blanc" if self.dry_run else "ok"
                    primary_ok = True
                    continue
                if error.permanent:
                    state["attempts"] = self.ncfg.max_attempts
                state["error"] = str(error)
                results[channel.name] = "failed: %s" % error
                self.log("rate summary → %s, channel %s: %s" % (human, channel.name,
                                                                error))
                if channel_fallback(channel):
                    # #3536 (relecture cx3 B/P1) : un résumé de débit passe par
                    # le même repli qu'une alerte directe. Sans cela, un canal
                    # de module en panne perdait le résumé malgré un repli sain.
                    self._channel_fallback(entry, channel, message, state, error,
                                           fallbacks)
            for name in [name for name, state in states.items()
                         if state.get("fallback_of")]:
                state = states[name]
                if (state.get("ok")
                        or int(state.get("attempts") or 0) >= self.ncfg.max_attempts):
                    continue
                result = self._attempt_fallback(entry, name, message, now)
                if result is not None:
                    results[name] = result
                    fallbacks[state.get("target") or name] = result
            if refused and not primary_ok:
                # #10001 : rien n'est parti ; ni débit, ni essai du résumé.
                continue
            # Un primaire épuisé ne bloque plus le repli ; un repli en échec
            # temporaire est retenté même quand tous les primaires ont donné.
            primary_pending = any(
                not states[channel.name].get("ok")
                and int(states[channel.name].get("attempts") or 0)
                < self.ncfg.max_attempts
                for channel in channels)
            fallback_pending = any(
                state.get("fallback_of") and not state.get("ok")
                and int(state.get("attempts") or 0) < self.ncfg.max_attempts
                for state in states.values())
            self.state["rate"].setdefault(human, []).append(now)
            bucket["attempts"] = int(bucket.get("attempts") or 0) + 1
            if primary_ok or (not primary_pending and not fallback_pending):
                if not primary_ok:
                    self.log("rate summary → %s: GIVING UP after %d attempt(s)"
                             % (human, bucket["attempts"]))
                # #2395 B2 : les membres livrés par le résumé entrent au
                # registre, sinon la même alerte repart en envoi direct après
                # la fenêtre. Après succès du primaire seulement ; un repli
                # réussi ne vaut pas livraison du primaire.
                self._summary_finish_episode(bucket, now,
                                             notified=primary_ok and not self.dry_run)
                if not self._summary_has_members(bucket):
                    del self.state["summary"][human]
                # Les membres arrivés après le gel forment l'épisode suivant,
                # à la fenêtre de débit suivante.
                self.state["last_summary"][human] = now
            self._record("summary", entry,
                         "a_blanc" if self.dry_run else ("envoyee" if primary_ok else "echec"),
                         results, message, fallback=fallbacks or None)

    # -- journal ----------------------------------------------------------------
    def _record(self, event: str, entry: dict, delivery: str, channels: dict,
                message: Message | None = None,
                fallback: dict | None = None) -> None:
        alert = entry.get("alert") or {}
        record = {"schema": NOTIFY_SCHEMA, "event": event, "type": alert.get("type"),
                  "agent": alert.get("agent"), "lot": alert.get("lot"),
                  "host": alert.get("host"), "human": entry.get("human"),
                  "source": entry.get("source"), "delivery": delivery,
                  "channels": channels, "ts": round(float(self.clock()), 3)}
        if message is not None:
            record["title"], record["text"] = message.title, message.body
            # #3536 : l'identité poussée dans l'app (utile au `--json` et à la
            # qualification du canal)
            if message.alert_id:
                record["alert_id"] = message.alert_id
        if fallback:
            record["fallback"] = fallback
        self._records.append(record)
        self.emit(record)


def send_test(ncfg: NotifyConfig, human: str, host: str, sender=None,
              kinds: tuple | None = None) -> list:
    """`--test human:<id>` : un message par canal ; [(canal, None | erreur)].

    `kinds` restreint aux types de canal demandes (L66 : `doctor
    --notify-test` n'essaie que `desktop`, jamais ntfy ni Slack)."""
    sender = sender or Sender(timeout=ncfg.timeout)
    out = []
    for channel in ncfg.channels_for(human):
        if kinds and channel.kind not in kinds:
            continue
        try:
            sender.send(channel, render_test(human, channel, host))
            out.append((channel.name, None))
        except ChannelError as exc:
            out.append((channel.name, str(exc)))
        except Exception as exc:
            out.append((channel.name, "unexpected error: %s" % _clean(_scrub(
                exc, channel_secrets(channel, getattr(sender, "env", None))), 160)))
    return out


def desktop_human(ncfg: NotifyConfig) -> str | None:
    """L66 : le premier humain dont une route porte un canal `desktop`."""
    def porte(human: str) -> bool:
        return any(c.kind == "desktop" for c in ncfg.channels_for(human))

    if ncfg.default_human and porte(ncfg.default_human):
        return ncfg.default_human
    for human in sorted(ncfg.routes):
        if porte(human):
            return human
    return None


def desktop_probe(cfg, env: dict | None = None) -> tuple[bool, str]:
    """L66 : `doctor --notify-test` — le canal `desktop` de cet OS.

    Rend `(ok, ligne)`. N'envoie rien si aucune route ne porte de canal
    `desktop` : la ligne dit alors ce que cet OS utiliserait, et ce qui
    manque le cas échéant — sans KO, car personne n'a demandé d'affichage
    sur cet hôte (un binaire absent n'y est pas un défaut). Le KO est
    réservé à une route `desktop` qui existe et dont le backend manque ou
    échoue."""
    env = dict(os.environ if env is None else env)
    backend, binary, problem = platform_notify.describe(env=env)
    ou = "WSL2" if platform_notify.is_wsl(env) else platform_notify.SYSTEM
    try:
        ncfg = parse_config(getattr(cfg, "notify", None))
    except NotifyConfigError as exc:
        return False, "config refused: %s" % exc
    human = desktop_human(ncfg)
    if human is None:
        if problem:
            return True, "%s (%s) — unavailable: %s; no `desktop` route configured, nothing sent" % (
                backend or "desktop", ou, problem)
        return True, "%s (%s) — available; no `desktop` route configured, nothing sent" % (
            backend, ou)
    if problem:
        return False, "KO — %s" % problem
    results = send_test(ncfg, human, cfg.host,
                        sender=Sender(env=env, timeout=ncfg.timeout), kinds=("desktop",))
    errors = [detail for _name, detail in results if detail]
    if errors:
        return False, "%s (%s) — test to %s failed: %s" % (backend, ou, human, errors[0])
    if not results:
        return True, "%s (%s) — available; no `desktop` channel on %s's route" % (
            backend, ou, human)
    return True, "%s (%s) — test displayed to %s" % (backend, ou, human)


# --------------------------------------------------------------------------
# entrée
# --------------------------------------------------------------------------

#: display labels of the stored/emitted `delivery` and `status` values
_DELIVERY_LABELS = {"a_blanc": "dry run", "envoyee": "sent", "echec": "failed",
                    "sans_destinataire": "no recipient", "sans_canal": "no channel",
                    "resumee": "summarized", "abandonnee": "abandoned",
                    "sans_envoi": "not sent", "prise": "taken", "nouvelle": "new",
                    "rendu": "returned to the queue", "envoi": "sending"}


def _format(record: dict) -> str:
    who = record.get("human") or "—"
    what = "[%s] %s" % (record.get("type"), _subject(record))
    event = {"raised": "raised", "resolved": "resolved", "summary": "summary",
             "auto_take": "auto-take", "budget_handoff": "budget handoff",
             "wip_return": "WIP return"}.get(
        record["event"], record["event"])
    channels = ", ".join("%s %s" % (k, v) for k, v in sorted(record["channels"].items()))
    delivery = record["delivery"]
    line = "%s %s → %s: %s%s" % (event, what, who, _DELIVERY_LABELS.get(
        delivery, delivery.replace("_", " ")), " (%s)" % channels if channels else "")
    if record.get("delivery") == "a_blanc" and record.get("title"):
        line += "\n    %s\n    %s" % (record["title"], record["text"].replace("\n", "\n    "))
    return line


class _Lock:
    """Un seul `ameesh notify` par état (sinon deux envois de chaque alerte)."""

    def __init__(self, path: str):
        self.path, self.fh = path, None

    def acquire(self) -> bool:
        import fcntl
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        self.fh = open(self.path, "a")
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                self.fh.close()
                self.fh = None
                return False
            raise

    def release(self) -> None:
        if self.fh is not None:
            self.fh.close()
            self.fh = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ameesh notify", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true",
                        help="a single pass, then exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be sent; send nothing, write no state")
    parser.add_argument("--json", action="store_true",
                        help="one JSON object per send (schema ameesh-notify/1)")
    parser.add_argument("--hold-file", metavar="PATH",
                        default=os.environ.get(HOLD_ENV) or None,
                        help="#9677: maintenance hold file; while it is set, no "
                             "pass runs and nothing is written to the database, "
                             "the process stays alive and its liveness state is "
                             "refreshed (default: $%s)" % HOLD_ENV)
    parser.add_argument("--hold-strict", action="store_true", default=None,
                        help="#9994: strict maintenance hold (opt-in). A configured "
                             "but missing or unreadable file, a malformed payload or "
                             "an incomplete thaw keeps notification held; only a valid "
                             "thaw (boolean `frozen`, nonblank `actor` and `reason`, "
                             "parseable `changed_at`) releases. A valid freeze during a "
                             "pass stops new delivery and application writes, and the "
                             "probe signals quiescence only after lease settlement. "
                             "Off by default: deleting the file still releases "
                             "(default: $%s)" % HOLD_STRICT_ENV)
    parser.add_argument("--probe", action="store_true",
                        help="#9677: read-only liveness state (`running`, "
                             "`held` or `dead`); exit 0 when alive, 1 when dead")
    parser.add_argument("--interval", type=float, default=None,
                        help="seconds between two passes (default: notify.interval, "
                             "AMEESH_NOTIFY_INTERVAL, else 30)")
    parser.add_argument("--test", metavar="human:ID", default=None,
                        help="send a test message on each of this human's channels")
    parser.add_argument("--only", action="append", metavar="PASS[,PASS]",
                        default=None,
                        help="L165: run only these passes (%s; repeatable, "
                             "comma-separated); requires --once. #3885: "
                             "`fingerprints` runs only under `ameesh role run`"
                             % ", ".join(ONLY_PASSES + ROLE_ONLY_PASSES))
    parser.add_argument("--skip", action="append", metavar="PASS[,PASS]",
                        default=None,
                        help="L165/#3327: exclude these mechanical passes from "
                             "a full pass (skippable: %s; repeatable, "
                             "comma-separated)" % ", ".join(SKIPPABLE_PASSES))
    exploitation.add_threshold_arguments(parser)
    # L119 (0037) : prise automatique dans la file d'amélioration
    from . import backlog, handoff
    parser.add_argument("--take-idle", type=float,
                        default=exploitation._env_float("AMEESH_TAKE_IDLE",
                                                        backlog.DEFAULT_TAKE_IDLE_S),
                        help="auto-take: wakeable agent idle with no lot for S seconds "
                             "(default 1800; 0 turns auto-take off)")
    parser.add_argument("--take-max-per-hour", type=int,
                        default=int(exploitation._env_float(
                            "AMEESH_TAKE_MAX_PER_HOUR", backlog.DEFAULT_TAKE_MAX_PER_HOUR)),
                        help="maximum auto-takes per rolling hour, for the whole mesh "
                             "(default 2)")
    # #754 : la prise par un agent au token est acquise — après les forfaits,
    # jamais sous `balance_low` (owner, 13/10) ; l'ancien `--take-paid` reste
    # accepté, sans effet, pour les unités qui le passent encore.
    parser.add_argument("--take-paid", action="store_true", help=argparse.SUPPRESS)
    # L165 : prise d'un lot non assigné de l'équipe, avant la file
    parser.add_argument("--take-lot-idle", type=float,
                        default=exploitation._env_float("AMEESH_TAKE_LOT_IDLE",
                                                        backlog.DEFAULT_LOT_IDLE_S),
                        help="a wakeable agent idle with no lot for S seconds takes the "
                             "highest-priority unassigned lot of its team (default 900; 0 "
                             "turns this off)")
    parser.add_argument("--take-lot-max-per-hour", type=int,
                        default=int(exploitation._env_float(
                            "AMEESH_TAKE_LOT_MAX_PER_HOUR", backlog.DEFAULT_LOT_MAX_PER_HOUR)),
                        help="maximum team lots taken in one take pass, for the whole "
                             "mesh; the pass cap grows to one lot per taker agent "
                             "(default 6; 0 turns team-lot take off)")
    # #1738 (N3) : les propositions de relecture/correction (#1677) ont leur
    # propre interrupteur — 0 les coupe, la file d'amélioration reprend alors
    # tout le passage.
    parser.add_argument("--take-review-max-per-hour", type=int,
                        default=int(exploitation._env_float(
                            "AMEESH_TAKE_REVIEW_MAX_PER_HOUR",
                            backlog.REVIEW_PROPOSAL_MAX_PER_HOUR)),
                        help="maximum review/correction proposals per rolling hour, for "
                             "the whole mesh (default 6; 0 turns them off)")
    # L233b : reprise des lots d'un agent Claude en pause budget
    parser.add_argument("--handoff-max-per-hour", type=int,
                        default=int(exploitation._env_float(
                            "AMEESH_HANDOFF_MAX_PER_HOUR", handoff.DEFAULT_MAX_PER_HOUR)),
                        help="maximum lots returned to the queue or handed per rolling hour "
                             "from non-critical Claude agents paused on budget, the handed "
                             "ones to free DeepSeek or Codex agents of the same project "
                             "(default 4; 0 turns this off)")
    parser.add_argument("--handoff-idle", type=float,
                        default=exploitation._env_float("AMEESH_HANDOFF_IDLE",
                                                        handoff.DEFAULT_IDLE_S),
                        help="a DeepSeek or Codex agent takes a handed lot once idle for S "
                             "seconds (default 300)")
    # §4 (owner 14/10/2026) : balayage de la limite d'en-cours, coupé par
    # défaut — l'activation du balayage mutant vient après les portes et le
    # déploiement ; sans --wip-apply, le passage ne fait que relever.
    parser.add_argument("--wip-max-returns", type=int,
                        default=int(exploitation._env_float("AMEESH_WIP_MAX_RETURNS", 0)),
                        help="WIP sweep (§4): at most N surplus lots returned per pass "
                             "(default 0: off); without --wip-apply, dry run only")
    parser.add_argument("--wip-apply", action="store_true",
                        help="WIP sweep: actually return the lots to the team queue "
                             "(never with --dry-run)")
    return parser


def handoff_settings(args) -> dict | None:
    """Réglages de `handoff.budget_handoff` lus des options ; None si coupée."""
    most = int(getattr(args, "handoff_max_per_hour", 0) or 0)
    if most <= 0:
        return None
    return {"max_per_hour": most,
            "idle_s": max(0.0, float(getattr(args, "handoff_idle", 0) or 0))}


def wip_settings(args) -> dict | None:
    """§4 : réglages du balayage de la limite d'en-cours lus des options ; None
    si le balayage est coupé (le défaut). Voir `wip.notify_settings`."""
    from . import wip as wip_mod
    return wip_mod.notify_settings(args)


def take_settings(args) -> dict | None:
    """Réglages de `backlog.auto_take` lus des options ; None si les deux
    prises (file d'amélioration, lots de l'équipe) sont coupées — les
    propositions #1677 n'existent qu'avec une prise active, et
    `review_max_per_hour` à 0 les coupe en plus."""
    from . import backlog
    idle = float(getattr(args, "take_idle", 0) or 0)
    most = int(getattr(args, "take_max_per_hour", 0) or 0)
    lot_idle = float(getattr(args, "take_lot_idle", 0) or 0)
    lot_most = int(getattr(args, "take_lot_max_per_hour", 0) or 0)
    # #1738 (N3) : absent du namespace (appelant ancien), l'interrupteur reste
    # au défaut du produit — les propositions ne sont pas coupées par surprise.
    review_most = int(getattr(args, "take_review_max_per_hour",
                              backlog.REVIEW_PROPOSAL_MAX_PER_HOUR) or 0)
    if idle <= 0 or most <= 0:
        idle, most = 0.0, 0
    if lot_idle <= 0 or lot_most <= 0:
        lot_idle, lot_most = 0.0, 0
    # #1738 R1 (B2) : les propositions suivent une prise active — les deux
    # prises à 0 coupent toujours toute la prise automatique (comme avant).
    if not most and not lot_most:
        return None
    return {"idle_s": idle, "max_per_hour": most,
            "lot_idle_s": lot_idle, "lot_max_per_hour": lot_most,
            "review_max_per_hour": max(0, review_most)}


def _interval(args, ncfg: NotifyConfig) -> float:
    if args.interval is not None:
        return max(0.05, args.interval)
    if ncfg.interval is not None:
        return max(0.05, ncfg.interval)
    return max(0.05, exploitation._env_float("AMEESH_NOTIFY_INTERVAL", DEFAULT_INTERVAL_S))


def cmd_test(cfg: Config, ncfg: NotifyConfig, args) -> int:
    human = normalize_human(args.test)
    if human is None or not str(args.test).startswith("human:"):
        print("ameesh notify --test: `human:<id>` expected", file=sys.stderr)
        return 2
    # #8345 : le test dit toujours si cet humain est en heures calmes
    # maintenant — même sans canal, pour que la cause soit lisible.
    quiet = quiet_state(cfg, ncfg, human, time.time())
    if not args.json:
        print("quiet hours: %s" % quiet.line(human))
    if not ncfg.channels_for(human):
        print("ameesh notify --test: no channel for %s (notify.routes, notify.default) — "
              "this host cannot push anything to that human (no decision, no alert); "
              "declare the route on every candidate of the role that carries the "
              "alerts, then `ameesh role timers --install` (docs/EXPLOITATION.md, "
              "\"Alertes poussées\")" % human, file=sys.stderr)
        return 2
    sender = Sender(timeout=ncfg.timeout)
    results = send_test(ncfg, human, cfg.host, sender=sender)
    channels = {channel.name: channel for channel in ncfg.channels_for(human)}
    for name, error in results:
        receipt = None
        channel = channels.get(name)
        last = sender.last.get(name) or {}
        provider = channel_provider(channel.kind) if channel is not None else None
        if error is None and channel is not None and last.get("alert_id") \
                and callable(getattr(provider, "receipt", None)):
            # #3536 : l'accusé de lecture, une lecture (jamais un sondage) ;
            # son échec ne change pas le résultat de l'envoi.
            try:
                receipt = sender.receipt(channel, last["alert_id"])
            except ChannelError as exc:
                receipt = {"error": str(exc)}
        fallback = (fallback_readiness(ncfg, channel, sender.env)
                    if channel is not None else None)
        if args.json:
            record = {"schema": NOTIFY_SCHEMA, "event": "test", "human": human,
                      "channel": name, "ok": error is None, "error": error,
                      "quiet_hours": quiet.to_dict()}
            if receipt is not None:
                record["receipt"] = receipt
            if fallback is not None:
                record["fallback"] = fallback
            print(json.dumps(record, ensure_ascii=False, sort_keys=True))
        else:
            print("%s → %s: %s" % (name, human, "sent" if error is None
                                   else "FAILED: %s" % error))
            if receipt is not None:
                if "error" in receipt:
                    print("  receipt: unavailable (%s)" % _clean(receipt["error"], 120))
                else:
                    print("  receipt: accepted_at=%s pushed=%s read_at=%s"
                          % (receipt.get("accepted_at"), receipt.get("pushed"),
                             receipt.get("read_at")))
            if fallback is not None:
                print("  fallback %s: %s" % (
                    fallback["channel"],
                    "ready" if fallback["ready"] else
                    "MISSING: %s" % _clean(fallback.get("problem"), 120)))
    return 0 if all(error is None for _, error in results) else 1


def cmd_notify(cfg: Config, ncfg: NotifyConfig, args) -> int:
    try:
        only = _only_set(getattr(args, "only", None))
        skip = _skip_set(getattr(args, "skip", None))
    except ValueError as exc:
        print("ameesh notify: %s" % exc, file=sys.stderr)
        return 2
    if only is not None and not args.once:
        print("ameesh notify: --only requires --once", file=sys.stderr)
        return 2
    if only is not None and skip:
        print("ameesh notify: --only and --skip are exclusive", file=sys.stderr)
        return 2
    # #3327: a full service may skip the passes now carried by a role timer;
    # every other pass (take, budget handoff, WIP sweep) stays. #3383: with
    # `alerts` skipped, the local console pass and the state lock go too.
    #: L165: the alert delivery owns the local state file and its lock. The
    #: mechanical passes (`issues`, `github-watch`, `ci`) use database state
    #: only, so a role timer can run them beside the alert producer.
    alerts_pass = ("alerts" in only) if only is not None else not (skip and "alerts" in skip)
    if alerts_pass and not ncfg.configured:
        _stderr_log("no channel configured (`notify` key of the host configuration: "
                    "routes, default): alerts will be logged, not sent")
    # #9994 : le contrat strict est opt-in et n'a de sens qu'avec un chemin
    # configuré ; sans chemin il ne protégerait rien, on refuse plutôt que de
    # laisser un déploiement croire qu'il est tenu.
    strict = hold_strict(args)
    hold_file = hold_path(args)
    if strict and not hold_file:
        print("ameesh notify: --hold-strict requires --hold-file or %s"
              % HOLD_ENV, file=sys.stderr)
        return 2
    path = state_path(cfg)
    lock = None
    if alerts_pass and not args.dry_run:
        lock = _Lock(path + ".lock")
        if not lock.acquire():
            print("ameesh notify: another `ameesh notify` already holds %s.lock" % path,
                  file=sys.stderr)
            return 1
    state = (load_state(path, log=_stderr_log, move_aside=not args.dry_run)
             if alerts_pass else empty_state())

    def emit(record):
        if args.json:
            print(json.dumps(record, ensure_ascii=False, sort_keys=True), flush=True)
        else:
            print(_format(record), flush=True)

    notifier = Notifier(cfg, ncfg, state, dry_run=args.dry_run, emit=emit,
                        take=take_settings(args), handoff=handoff_settings(args),
                        wip=wip_settings(args), only=only, skip=skip)
    seuils = exploitation.thresholds(args)
    interval = _interval(args, ncfg)
    holding = False
    db = None
    lease = None
    # #9677 : la preuve de vie porte l'origine du service, pas du passage.
    liveness_since = time.time()
    # #9994 : le guetteur relit le hold pendant une passe ; un `--once` ou un
    # `--dry-run` le garde pour la coupure mais ne publie pas de preuve de vie.
    watch = HoldWatch(hold_file, strict=strict,
                      cfg=None if (args.once or args.dry_run) else cfg,
                      since=liveness_since, log=_stderr_log)
    notifier.hold_watch = watch

    def persist_hold_delivery_state():
        """#10001 : écrit l'état de livraison déjà acquis, avant le règlement.

        Un gel coupe une passe au point de passage suivant : les envois déjà
        partis sont dans `notifier.state`, mais la passe ne va pas jusqu'à
        `leave_shared_state`. Les oublier ferait repartir ces alertes au thaw.
        On écrit donc ici ce que la passe a déjà acquis — canaux livrés,
        registre `notified`, dépôts chez l'avatar, courriers de brief — pas
        une nouvelle action : aucun envoi, aucun geste applicatif n'est
        commencé. Rend `True` quand cet état est durable (ou qu'il n'y avait
        rien à écrire), `False` quand rien ne le prouve : le bail est alors
        conservé et le règlement retenté, comme #9994 B2.
        """
        if args.dry_run or not notifier.delivery_dirty:
            return True
        # L'état partagé d'abord : s'il est écrit, il fait foi pour tous les
        # hôtes. Pas de pré-test sur `lease.expired()` (#9994 B2 : l'échéance
        # locale n'est pas une preuve serveur — un renouvellement dont la
        # réponse s'est perdue peut avoir prolongé le bail) ; c'est la base
        # qui refuse l'écriture si le bail n'est plus le nôtre.
        shared = "none"
        if lease is not None:
            owner, epoch = lease
            first: Exception | None = None
            saved = False
            try:
                saved = save_shared_state(db, notifier.state, owner=owner,
                                          epoch=epoch)
            except Exception as exc:  # noqa: BLE001 — la connexion de la passe est morte
                first = exc
            if saved:
                shared = "saved"
            elif first is not None and cfg is not None:
                # #3913 : une connexion neuve, ouverte seulement pour ce
                # geste, écrit l'état sous le bail encore vivant.
                fresh = None
                try:
                    fresh = db_mod.connect(cfg)
                    saved = save_shared_state(fresh, notifier.state,
                                              owner=owner, epoch=epoch)
                except Exception as exc:  # noqa: BLE001 — rien ne prouve l'écriture
                    _stderr_log("maintenance hold: shared delivery state not "
                                "saved (%s); settlement pending"
                                % type(exc).__name__)
                    shared = "unreachable"
                else:
                    if saved:
                        shared = "saved"
                        _stderr_log("maintenance hold: delivery state saved on a "
                                    "new connection (%s)" % first)
                    else:
                        shared = "lost"
                finally:
                    if fresh is not None:
                        try:
                            fresh.close()
                        except Exception:  # noqa: BLE001 — fermer ne prouve rien
                            pass
            else:
                shared = "lost"
        # Le miroir local ensuite : 0600, atomique, il survit au thaw sur cet
        # hôte même si la base est encore indisponible.
        local_ok = True
        try:
            save_state(path, notifier.state)
        except OSError as exc:
            local_ok = False
            _stderr_log("maintenance hold: local delivery state not saved (%s)"
                        % exc)
        if shared == "unreachable" or not local_ok:
            # Rien ne prouve l'écriture : garder le bail et le drapeau,
            # retenter au tour suivant.
            return False
        if shared == "lost":
            # `save_shared_state` a répondu False : le bail n'est plus le
            # nôtre, un autre détenteur peut avoir lu l'ancien état.
            _stderr_log("maintenance hold: shared delivery state not saved "
                        "(lease lost); the next holder may re-push")
        notifier.delivery_dirty = False
        return True

    def enter_hold(detail=""):
        """Pose l'état tenu APRÈS le règlement du bail et de la connexion.

        #9994 B2 : un rendu de bail qui échoue (base indisponible) n'autorise
        # pas la quiescence. Le bail est conservé et retenté au tour suivant ;
        `quiescent: false` reste publié jusqu'à un rendu réussi ou l'expiration
        locale du bail. Rend `True` quand le règlement est établi.
        """
        nonlocal holding, db, lease
        if not holding:
            _stderr_log(hold_log("set", hold_file or "", detail))
            holding = True
        # #10001 : ce qui a quitté avant le gel doit survivre au thaw ; si
        # l'état n'est pas durable, rester en règlement plutôt que rendre un
        # bail qui laisserait relivrer.
        if (lease is not None or notifier.delivery_dirty) \
                and not persist_hold_delivery_state():
            # La connexion de la passe n'a pas répondu : la rendre et laisser
            # le prochain tour en ouvrir une neuve pour le règlement.
            if db is not None:
                try:
                    db.close()
                except Exception:  # noqa: BLE001 — fermer ne fait pas le hold
                    pass
                db = None
            watch.pending(detail)
            return False
        if lease is not None:
            notifier.lease = None
            lease = release_for_hold(db, lease, cfg=cfg, log=_stderr_log)
            if lease is not None:
                _stderr_log("maintenance hold: shared lease not released yet "
                            "(database unavailable); quiescent stays false")
        if db is not None:
            # Rien ne sera lu ni écrit avant la levée : rendre la connexion,
            # le premier passage après la levée en rouvrira une. Une base
            # redémarrée pendant le hold ne laisse donc pas une connexion
            # morte à réutiliser.
            try:
                db.close()
            except Exception:  # noqa: BLE001 — fermer ne fait pas le hold
                pass
            db = None
        if lease is not None:
            # #9994 B2 : la preuve annonce le règlement en cours, jamais une
            # quiescence non prouvée ; le prochain tour retente le rendu.
            watch.pending(detail)
            return False
        # #9994 : la quiescence n'est annoncée qu'ici, une fois le bail rendu
        # (ou expiré) ; le guetteur ne peut plus republier un « non réglé ».
        watch.settle(detail)
        return True

    try:
        # #9994 : le guetteur tourne aussi pour `--once` (il peut couper une
        # passe longue) ; seul son témoin de vie est alors muet.
        watch.start()
        while True:
            # #9677 : le hold se lit AVANT toute passe, la console locale
            # comprise : celle-ci ouvre les connexions secondaires de
            # `migration_alerts`/`pgbouncer` et peut livrer. Tenu, le service
            # ne touche ni la base ni l'état de livraison ; il reste vivant et
            # sa preuve de vie le dit, ce qui distingue « tenu » de « mort ».
            held, hold_detail = read_hold(hold_file, strict=strict)
            if held:
                enter_hold(hold_detail)
                if args.once:
                    return 0
                time.sleep(min(interval, HOLD_POLL_S))
                continue
            if watch.tripped():
                # #9994 : un gel vu pendant un passage et déjà levé (thaw
                # valide) : régler ce qui restait, puis reprendre sans
                # attendre le tour suivant.
                if not enter_hold(watch.detail()):
                    # #9994 B2 : rendu du bail non prouvé — rester tenu et
                    # retenter, ne pas reprendre la livraison.
                    if args.once:
                        return 0
                    time.sleep(min(interval, HOLD_POLL_S))
                    continue
                _stderr_log(hold_log("lifted", hold_file or ""))
                holding = False
                watch.reset()
            elif holding:
                if not enter_hold(""):
                    if args.once:
                        return 0
                    time.sleep(min(interval, HOLD_POLL_S))
                    continue
                _stderr_log(hold_log("lifted", hold_file or ""))
                holding = False
                watch.reset()
            watch.publish_running()
            # #532 : la console du pool local se lit depuis `cfg` seule, avant
            # la base — c'est ce qui fait survivre l'alerte au refus qu'elle
            # signale, puisque la base passe par ce même pool.
            if alerts_pass:
                notifier.run_local_pass()
                if not args.dry_run and not watch.tripped():
                    save_state(path, notifier.state)
                    notifier.delivery_dirty = False
            if watch.tripped():
                # #9994 : gel apparu pendant la partie locale — la partie
                # partagée de la MÊME passe ne s'exécute pas ; aucune écriture
                # de l'état local non plus.
                enter_hold(watch.detail())
                if args.once:
                    return 0
                time.sleep(min(interval, HOLD_POLL_S))
                continue
            try:
                if db is None:
                    db = db_mod.connect(cfg)
                    db_mod.require_schema(db)
                migrations.require_compatible_writer(db)
                if alerts_pass:
                    # #9994 : ne pas prendre le bail si un gel est déjà vu
                    # dans cette fenêtre (le prendre serait une écriture
                    # applicative de plus).
                    if watch.tripped():
                        enter_hold(watch.detail())
                        if args.once:
                            return 0
                        time.sleep(min(interval, HOLD_POLL_S))
                        continue
                    # #3576 : l'état de livraison est partagé et un seul hôte
                    # livre. Sans le bail, ce passage se met en veille sans
                    # rien pousser ni écrire (l'autre hôte le fait).
                    lease, deliver = enter_shared_state(
                        db, notifier, cfg, dry_run=args.dry_run)
                    if not deliver:
                        # Le bail ne ferme QUE la livraison d'alertes : les
                        # autres passes (take, issues, github-watch, ci) de ce
                        # service gardent leur tour, selon sa sélection.
                        if only is not None:
                            rest = frozenset(only) - {"alerts"}
                        else:
                            rest = frozenset(ONLY_PASSES) - {"alerts"} - set(skip or ())
                        if rest and not watch.tripped():
                            notifier.run_pass(db, thresholds=seuils, only=rest)
                        if watch.tripped():
                            enter_hold(watch.detail())
                        if args.once:
                            return 0
                        time.sleep(min(interval, HOLD_POLL_S) if watch.tripped()
                                   else interval)
                        continue
                if not watch.tripped():
                    notifier.run_pass(db, thresholds=seuils)
                if not watch.tripped() and alerts_pass and not args.dry_run:
                    # #3576 : le document partagé d'abord (le bail peut
                    # expirer), le miroir local ensuite quoi qu'il arrive.
                    # #9994 : une passe coupée par un gel n'écrit pas le
                    # document ; son bail est réglé par `enter_hold` plus bas,
                    # qui ne publie pas la quiescence avant un rendu prouvé
                    # (B2).
                    try:
                        leave_shared_state(db, notifier, lease, cfg=cfg)
                    finally:
                        lease = None
                        save_state(path, notifier.state)
                        notifier.delivery_dirty = False
            except db_mod.SchemaMissing:
                raise
            except db_mod.DbError as exc:
                if lease is not None:
                    # #3913 : la connexion de la passe vient de tomber ; le
                    # rendu tente une connexion neuve au lieu d'avaler l'échec.
                    notifier.lease = None
                    lease = release_for_hold(db, lease, cfg=cfg,
                                             log=_stderr_log)
                    if lease is not None and not watch.tripped():
                        # Hors gel, un bail non rendu expirera ; la boucle
                        # reprend un passage et réacquiert. Sous gel, il est
                        # conservé pour `enter_hold` ci-dessous, qui retentera
                        # avant d'annoncer la quiescence (B2).
                        lease = None
                if args.once:
                    raise
                _stderr_log("database unavailable (%s): retrying in %ds" % (exc, interval))
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass
                    db = None
            if watch.tripped():
                enter_hold(watch.detail())
                if args.once:
                    return 0
                time.sleep(min(interval, HOLD_POLL_S))
                continue
            if args.once:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0
    finally:
        watch.close()
        if lease is not None:
            notifier.lease = None
            release_shared_state(db, lease, cfg=cfg, log=_stderr_log)
        if db is not None:
            db.close()
        if lock is not None:
            lock.release()


def main(argv: list | None = None) -> int:
    from .platform.child_environment import install
    # Avant toute commande : `psql` et `git` lancés par le chemin canon/base
    # ne doivent jamais hériter des secrets de canal accordés à `notify`
    # (#8344 B5).
    install()
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in app_alerts.COMMANDS:
        # #8344 : une application lève, résout ou relit ses propres alertes ;
        # aucune livraison ici : la passe `alerts` du notificateur les pousse.
        return app_alerts.main(argv)
    args = build_parser().parse_args(argv)
    if args.probe:
        # #9677 : la sonde est une lecture locale (preuve de vie du service),
        # sans base ni secret de canal ; elle ne durcit pas le processus du
        # service.
        if args.test:
            print("ameesh notify: --probe and --test are exclusive", file=sys.stderr)
            return 2
        return cmd_probe(config_mod.load(), args)
    if not args.once and not args.test:
        from .platform.child_environment import harden
        if not harden():
            return 1
    elif args.once:
        # #5083: a role's `--once` holds the channel secrets granted to it
        # alone (#5077); its `/proc` environ stays closed to the other turns.
        from .platform.process import become_undumpable
        try:
            become_undumpable()
        except OSError as exc:
            print("ameesh notify: refusing to run: process environment protection "
                  "failed (%s)" % exc, file=sys.stderr)
            return 1
    cfg = config_mod.load()
    try:
        ncfg = parse_config(cfg.notify)
    except NotifyConfigError as exc:
        print("ameesh notify: invalid configuration: %s" % exc, file=sys.stderr)
        return 2
    if args.test:
        return cmd_test(cfg, ncfg, args)
    try:
        return cmd_notify(cfg, ncfg, args)
    except ValueError as exc:
        print("ameesh notify: %s" % exc, file=sys.stderr)
        return 2
    except db_mod.SchemaMissing as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.Unavailable as exc:
        print("error: database unreachable: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.DbError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
