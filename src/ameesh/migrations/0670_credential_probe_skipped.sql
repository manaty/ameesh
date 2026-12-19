-- SPDX-License-Identifier: AGPL-3.0-only
-- #10831: the sentinel does not probe every harness on every host (an absent
-- binary, a harness outside `credential_sentinel.probes` or a retired profile
-- leaves its row untouched). `probe_skipped` marks a row whose harness/profil
-- is not probed on that host, so `credential_probe_stale` never reads the old
-- date of a probe that no longer runs; a verdict or a heartbeat clears it.
ALTER TABLE credential_health
    ADD COLUMN IF NOT EXISTS probe_skipped boolean NOT NULL DEFAULT false;

-- N-1 compatibility: an old sentinel's UPDATE does not name `probe_skipped`
-- (its SQL ignores the column). A row already marked skipped that the old
-- sentinel probes again would keep the mark while `probed_at` (or, for a
-- report, `checked_at` with `source = 'sentinel'`) advances; the new reader
-- would keep ignoring it, and a probe that stops again would stay hidden
-- from `credential_probe_stale` and the expiry alert. This trigger clears
-- the mark on every probe write, including the 0604 trigger's stamp of an
-- N-1 `checked_at`; a `turn`/`manual`/`relay` write leaves `probed_at`
-- untouched and a non-sentinel source, so it keeps the mark. The new code
-- also clears the mark explicitly in its own probe SQL.
-- ameesh: trigger compatible with previous code
create or replace function credential_health_probe_skipped() returns trigger
language plpgsql as $$
begin
    if tg_op = 'UPDATE' and new.probe_skipped
            and (new.probed_at is distinct from old.probed_at
                 or (new.source = 'sentinel'
                     and new.checked_at is distinct from old.checked_at)) then
        new.probe_skipped := false;
    end if;
    return new;
end
$$;

drop trigger if exists credential_health_probe_skipped on credential_health;
create trigger credential_health_probe_skipped
before update on credential_health
for each row execute function credential_health_probe_skipped();
