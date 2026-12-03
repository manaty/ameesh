-- SPDX-License-Identifier: AGPL-3.0-only
-- #9725 rollback: the workspace bearer is a pure additive capability.
set local lock_timeout = '5s';
drop table if exists sandbox_workspace_tokens;
