-- SPDX-License-Identifier: AGPL-3.0-only
-- Updates keep their episode but have a distinct delivery identity.
alter table app_alerts add column if not exists revision bigint not null default 1;
