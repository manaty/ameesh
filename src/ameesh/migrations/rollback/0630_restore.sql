-- SPDX-License-Identifier: AGPL-3.0-only
-- #9659 rollback: no DeepSeek selection survives the old constraint.
set local lock_timeout = '5s';
delete from sandbox_relay_selections where tier = 'deepseek';
alter table sandbox_relay_selections
    drop constraint sandbox_relay_selections_tier_check,
    drop constraint sandbox_relay_selections_check1;
alter table sandbox_relay_selections
    add constraint sandbox_relay_selections_tier_check
        check (tier in ('plan', 'api_key')),
    add constraint sandbox_relay_selections_check1
        check ((tier = 'plan' and account_name is not null) or
               (tier = 'api_key' and account_name is null));
