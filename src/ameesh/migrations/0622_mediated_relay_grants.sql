-- SPDX-License-Identifier: AGPL-3.0-only
-- #9579: narrow bearer, never the executor session credential.
set local lock_timeout = '5s';
create table mediated_relay_grants (
    token_sha256 text primary key check (token_sha256 ~ '^[0-9a-f]{64}$'),
    executor_id text not null references executors(id) on delete cascade,
    agent text not null,
    lease_epoch bigint not null,
    run_ref text not null,
    tier text not null check (tier in ('plan', 'deepseek', 'api_key')),
    policy_ref text not null,
    responsible text,
    account_name text,
    expires_at timestamptz not null,
    seat_expires_at timestamptz,
    seat_ttl_seconds integer not null default 600 check (seat_ttl_seconds between 3 and 3600),
    seat_generation bigint not null default 0,
    seat_inflight integer not null default 0 check (seat_inflight >= 0),
    allow_api_fallback boolean not null default false,
    last_served_tier text check (last_served_tier in ('plan', 'api_key')),
    revoked_at timestamptz,
    created_at timestamptz not null default clock_timestamp()
);
create index mediated_relay_grants_executor on mediated_relay_grants(executor_id);
