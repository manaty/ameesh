-- SPDX-License-Identifier: AGPL-3.0-only
-- #9738: retain the identity reported with each resource presence reading.
-- Historical readings and installations without provenance remain unknown.
alter table host_resources add column if not exists ameesh_version text;
alter table host_resources add column if not exists ameesh_commit text;

-- A session is a continuous stream from one process. Keep it independently
-- of the short-lived resource samples. A missing heartbeat ends a session at
-- its last observation; it is not evidence of an exact disconnect time.
create table if not exists host_sessions (
    id bigint generated always as identity primary key,
    host text not null,
    process_id text not null,
    runner_id text,
    connected_at timestamptz not null,
    last_seen_at timestamptz not null,
    disconnected_at timestamptz,
    expires_at timestamptz not null,
    ameesh_version text,
    ameesh_commit text,
    alerted_minimum text
);
create unique index if not exists host_sessions_open_process_idx
    on host_sessions (host, process_id) where disconnected_at is null;
create index if not exists host_sessions_host_seen_idx
    on host_sessions (host, last_seen_at desc);
create index if not exists host_sessions_open_expiry_idx
    on host_sessions (expires_at) where disconnected_at is null;

create index if not exists host_sessions_closed_retention_idx
    on host_sessions (disconnected_at, id) where disconnected_at is not null;

-- Keep alert deduplication independent of process and session lifetime.
create table if not exists host_version_alerts (
    host text not null,
    ameesh_version text not null,
    minimum_version text not null,
    primary key (host, ameesh_version, minimum_version)
);

create table if not exists host_version_policy (
    singleton boolean primary key default true check (singleton),
    minimum_version text,
    updated_by text not null check (updated_by like 'human:%'),
    updated_at timestamptz not null default now()
);
