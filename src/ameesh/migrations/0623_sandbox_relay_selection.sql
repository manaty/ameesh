-- SPDX-License-Identifier: AGPL-3.0-only
-- One relay selection per admitted sandbox turn; no credential is stored.
set local lock_timeout = '5s';
create table sandbox_relay_selections (
    turn_id text primary key references sandbox_turns(turn_id) on delete cascade,
    tier text not null check (tier in ('plan', 'api_key')),
    account_name text,
    policy_ref text not null,
    selected_at timestamptz not null default clock_timestamp(),
    check ((tier = 'plan' and account_name is not null) or
           (tier = 'api_key' and account_name is null))
);
