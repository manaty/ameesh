-- SPDX-License-Identifier: AGPL-3.0-only
-- One relay selection per admitted sandbox turn; no credential is stored.
set local lock_timeout = '5s';
create table sandbox_relay_selections (
    turn_id text primary key references sandbox_turns(turn_id) on delete cascade,
    tier text not null check (tier in ('plan', 'api_key')),
    account_name text,
    policy_ref text not null,
    selected_at timestamptz not null default clock_timestamp(),
    first_byte_at timestamptz,
    fallback_at timestamptz,
    fallback_reason text,
    fallback_request text,
    check ((fallback_at is null and fallback_reason is null and fallback_request is null) or
           (fallback_at is not null and fallback_reason is not null and fallback_request is not null)),
    check ((tier = 'plan' and account_name is not null) or
           (tier = 'api_key' and account_name is null))
);
