-- SPDX-License-Identifier: AGPL-3.0-only
-- #9659: the DeepSeek tier is selected once per sandbox turn like plan/API;
-- it speaks Messages from the existing server relay and holds no seat.
-- ameesh: constraint not tightened
-- Both checks only gain `deepseek`; every existing plan/api_key row keeps
-- exactly the same verdict.
set local lock_timeout = '5s';
alter table sandbox_relay_selections
    drop constraint sandbox_relay_selections_tier_check,
    drop constraint sandbox_relay_selections_check1;
alter table sandbox_relay_selections
    add constraint sandbox_relay_selections_tier_check
        check (tier in ('plan', 'deepseek', 'api_key')),
    add constraint sandbox_relay_selections_check1
        check ((tier = 'plan' and account_name is not null) or
               (tier in ('deepseek', 'api_key') and account_name is null));
