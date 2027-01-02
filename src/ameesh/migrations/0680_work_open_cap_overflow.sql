-- SPDX-License-Identifier: AGPL-3.0-only
-- #11708 (#11705 A2, canon §4): the overflow basket of the per-project open
-- lots cap. A creation refused at the cap (no typed exception) becomes an
-- entry here, never a lot. Additive: a new table; no existing row or writer
-- changes, a writer of the previous version never reads it.
set local lock_timeout = '5s';
create table if not exists work_open_cap_overflow (
    id bigserial primary key,
    project text not null,
    title text not null,
    body text not null default '',
    type text not null default 'evolution',
    source text not null default '',
    issue_ref text,
    parent_lot bigint,
    actor text not null default '',
    cap integer not null,
    open_count integer not null,
    reason text not null,
    attempts integer not null default 1,
    created_at timestamptz not null default now(),
    last_at timestamptz not null default now(),
    promoted_item_id bigint,
    promoted_at timestamptz,
    promoted_by text
);
-- a replayed request (same project, title and source) counts one more
-- attempt instead of a second entry, until it is taken back as a lot
create unique index if not exists work_open_cap_overflow_request_idx
    on work_open_cap_overflow (project, md5(title || chr(10) || source))
    where promoted_item_id is null;
