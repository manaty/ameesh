-- SPDX-License-Identifier: AGPL-3.0-only
-- 0647_work_item_estimate_clear — #9899 (manaty/ameesh#7207) : effacer une
-- estimation en vigueur posée par un client, avec journal.
--
-- L'effacement laisse une ligne d'historique dédiée (`kind = 'clear'`) dans
-- `work_item_estimates` : `minutes` y est NULL, et la ligne garde l'ancienne
-- durée, l'ancienne source, l'ancien auteur et l'ancien instant.
-- `work_items.estimate_*` redevient NULL : le lot n'a plus d'estimation en
-- vigueur.
--
-- Les lignes d'estimation (humaine ou module) gardent `minutes NOT NULL > 0` ;
-- seule la ligne d'effacement est sans durée, et elle porte
-- `previous_minutes > 0`. Une ligne d'effacement n'est jamais comptée comme
-- une révision humaine (`kind = 'human'`) ni comme l'estimation en vigueur au
-- début (les lecteurs filtrent `kind <> 'clear'`).
--
-- Additif : une colonne existante devient nullable, quatre colonnes nullables
-- apparaissent, et le CHECK des durées est élargi à la ligne d'effacement ;
-- aucune ligne existante ne l'enfreint.

alter table work_item_estimates
    alter column minutes drop not null,
    add column if not exists previous_minutes integer,
    add column if not exists previous_source  text,
    add column if not exists previous_by      text,
    add column if not exists previous_at      timestamptz;

-- ameesh: constraint not tightened
-- Le CHECK de 0052 devient plus large : `minutes` reste obligatoire (> 0)
-- pour une estimation humaine ou module, et la ligne d'effacement
-- (`kind = 'clear'`) porte la durée effacée dans `previous_minutes`.
alter table work_item_estimates drop constraint if exists work_item_estimates_minutes_check;
alter table work_item_estimates add constraint work_item_estimates_minutes_check
    check (
        (kind = 'clear' and minutes is null and previous_minutes is not null
         and previous_minutes > 0)
        or (kind <> 'clear' and minutes is not null and minutes > 0
            and previous_minutes is null)
    );

alter table work_item_estimates drop constraint if exists work_item_estimates_kind_check;
alter table work_item_estimates add constraint work_item_estimates_kind_check
    check (kind in ('human', 'module', 'clear'));

-- #9899 : un renommage d'agent réécrit aussi l'ancien auteur d'une estimation
-- effacée (même liste que agent_rename.REWRITTEN). Le trigger ne fait que la
-- réécriture de nom d'avant, sur deux colonnes au lieu d'une.
-- ameesh: trigger compatible with previous code
drop trigger if exists ameesh_agent_spelling on work_item_estimates;
create trigger ameesh_agent_spelling
    before insert or update of estimated_by, previous_by on work_item_estimates
    for each row execute function ameesh_agent_spelling('estimated_by previous_by');

comment on column work_item_estimates.minutes is
  '#9899 : durée de l''estimation ; NULL sur la seule ligne d''effacement (kind = ''clear''), qui garde l''ancienne durée dans previous_minutes.';
comment on column work_item_estimates.previous_minutes is
  '#9899 : ancienne durée en vigueur, portée par la ligne d''effacement (NULL sur une estimation).';
comment on column work_item_estimates.previous_source is
  '#9899 : ancienne source de l''estimation effacée, pour le journal.';
comment on column work_item_estimates.previous_by is
  '#9899 : ancien auteur de l''estimation effacée, pour le journal.';
comment on column work_item_estimates.previous_at is
  '#9899 : ancien instant de l''estimation effacée, pour le journal.';
