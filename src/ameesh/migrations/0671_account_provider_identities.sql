-- SPDX-License-Identifier: AGPL-3.0-only
-- #10993: cross-host comparison uses only provider account fingerprints.
-- Additive: the existing placement identities and claims are unchanged.
set local lock_timeout = '5s';
create table if not exists account_provider_identities (
    host text not null,
    harness text not null,
    account text not null,
    identity text,
    last_seen timestamptz not null default now(),
    primary key (host, harness, account)
);
create index if not exists account_provider_identities_seen_idx
    on account_provider_identities (last_seen);
