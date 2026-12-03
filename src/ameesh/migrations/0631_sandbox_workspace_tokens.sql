-- SPDX-License-Identifier: AGPL-3.0-only
-- #9725: single-use workspace bearer for the builder bundle. Only the digest
-- is stored; the live turn is re-read at verification time.
set local lock_timeout = '5s';
create table sandbox_workspace_tokens (
    token_sha256 text primary key check (token_sha256 ~ '^[0-9a-f]{64}$'),
    turn_id text not null references sandbox_turns(turn_id) on delete cascade,
    host text not null,
    created_at timestamptz not null default clock_timestamp()
);
create index sandbox_workspace_tokens_turn on sandbox_workspace_tokens(turn_id);
