-- SPDX-License-Identifier: AGPL-3.0-only
-- 0654_repli_marque_evidence — #10147 : authentifier les marques de repli
-- déjà écrites avant que la porte ne porte leur preuve.
--
-- #6990 écrit la marque `paused-family-review-fallback` dans le journal du
-- lot ; #10147 en fait un simple index, dont la valeur est la colonne
-- `evidence`. Les marques écrites avant ce lot n'ont pas cette colonne :
-- sans cette migration, `review_family_paused.authentic` les ignore et la
-- relecture après fusion due par le repli (#6990/#7012) ne s'ouvre jamais
-- (#10088, #10108 livrés ; #10140, #10143 validés et non fusionnés).
--
-- La migration ne remplit `evidence` que sur concordance avec le gel admis :
-- le gel nommé par la charge utile est un jalon `frozen` du même lot, écrit
-- avant la marque, et la désignation de ce gel y liste la famille comme
-- indisponible (« families without an available reviewer: … »). Une note
-- illisible ou discordante reste sans preuve : le doute n'authentifie rien.
-- Une marque écrite par un ancien processus entre cette migration et le
-- redémarrage des exécuteurs n'est pas couverte ; elle reste ignorée, et la
-- relecture est ouverte à la main (note du lot #10147).

do $$
declare
    mark record;
    payload jsonb;
    designation jsonb;
begin
    for mark in
        select e.id, e.work_item_id, e.created_at, e.note
          from work_item_events e
         where e.actor = 'ameesh'
           and e.evidence is null
           and e.note like 'paused-family-review-fallback:#213032:%'
         order by e.id
    loop
        payload := null;
        begin
            payload := substring(mark.note
                from length('paused-family-review-fallback:#213032:') + 1)::jsonb;
        exception when others then
            payload := null;
        end;
        if payload is null
           or payload->>'schema' is distinct from 'ameesh-paused-family-fallback/1'
           or coalesce(payload->>'freeze', '') = ''
           or coalesce(payload->>'family', '') = '' then
            continue;
        end if;

        -- Le gel nommé est un gel réel du lot, antérieur à la marque.
        if not exists (
            select 1
              from work_item_milestones m
             where m.work_item_id = mark.work_item_id
               and m.kind = 'frozen'
               and m.sha = payload->>'freeze'
               and m.at <= mark.created_at
        ) then
            continue;
        end if;

        -- La désignation de ce gel dit la famille sans relecteur disponible.
        designation := null;
        begin
            select (regexp_replace(d.note,
                        '^review-designation:[0-9]+:[0-9]+: ', ''))::jsonb
              into designation
              from work_item_events d
             where d.work_item_id = mark.work_item_id
               and d.note like 'review-designation:%'
               and d.created_at <= mark.created_at
               and ((regexp_replace(d.note,
                        '^review-designation:[0-9]+:[0-9]+: ', ''))::jsonb
                        #>> '{freeze,sha}') = payload->>'freeze'
             order by d.id desc
             limit 1;
        exception when others then
            designation := null;
        end;
        if designation is null
           or coalesce(designation->>'why', '') not like
              '%families without an available reviewer: '
              || (payload->>'family') || '%' then
            continue;
        end if;

        update work_item_events
           set evidence = payload
         where id = mark.id
           and evidence is null;
    end loop;
end $$;
