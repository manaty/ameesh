-- SPDX-License-Identifier: AGPL-3.0-only
-- #9625: notes carry the actual delivered state. Ignore those notes when
-- looking for the stage preceding a correction, including old journals.
create or replace function agent_mesh_merged_annulled(p_item_id bigint, p_at timestamptz)
returns boolean
language sql
stable
as $$
    select exists (
        select 1 from work_item_events c
         where c.work_item_id = p_item_id
           and c.state = 'build'
           and c.created_at >= p_at
           and (select p.state from work_item_events p
                 where p.work_item_id = c.work_item_id and p.id < c.id
                   and p.state <> 'delivered'
                 order by p.id desc limit 1) = 'merged')
$$;

comment on function agent_mesh_merged_annulled(bigint, timestamptz) is
  '#9625: une correction merged → build annule le jalon ; les notes delivered ne masquent pas la phase précédente.';
