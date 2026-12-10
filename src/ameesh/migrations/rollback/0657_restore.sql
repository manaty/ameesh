-- SPDX-License-Identifier: AGPL-3.0-only
-- #10068 : retour arrière de 0657 (destinataires e-mail bornés).
--
-- À appliquer AVANT de redéployer le code N-1 : la colonne, les deux
-- fonctions de validation et la surcharge à 27 arguments de
-- `ameesh_standing_register_spend` disparaissent ; `ameesh_standing_covers`
-- reprend son corps de 0596. La signature à 26 arguments, laissée intacte
-- par 0657, reste celle qu'appelle un écrivain N-1. Script manuel, non
-- rejoué par l'applicateur.
set local lock_timeout = '5s';

drop function if exists ameesh_standing_register_spend(
    text, text, text, bigint, text, text, jsonb, text, bigint, text, bigint, bigint,
    bigint, integer, text, text, text, boolean, jsonb, text, text, bigint, bigint,
    jsonb, jsonb, integer, jsonb);
drop function if exists ameesh_standing_recipients_ok(jsonb, text);
drop function if exists ameesh_standing_recipient_domain_ok(text);

-- Un grant borné ne survit pas à la perte de sa borne : sans elle, le code
-- N-1 le laisserait couvrir n'importe quel destinataire (élargissement muet
-- d'une couverture permanente). On le révoque AVANT de perdre la colonne ;
-- à réémettre sous le code N-1, avec des `targets` explicites, s'il reste
-- nécessaire.
update standing_approvals
   set revoked_at = now(), revoked_by = 'rollback-0657'
 where revoked_at is null and recipient_domains <> '[]'::jsonb;

alter table standing_approvals
    drop column if exists recipient_domains;

-- Corps exact de `ameesh_standing_covers` en 0596 (couverture de dépense,
-- sans contrainte de destinataires).
create or replace function ameesh_standing_covers(p_grant_id bigint, p_action_id text)
returns boolean
language plpgsql volatile as $$
declare
    g standing_approvals%rowtype;
    a actions%rowtype;
    v_canon text;
begin
    select * into g from standing_approvals where id = p_grant_id;
    if not found then
        return false;
    end if;
    if g.revoked_at is not null then
        return false;
    end if;
    if g.valid_until <= clock_timestamp() then
        return false;
    end if;
    select ac.canon into v_canon
      from authenticators ac
     where ac.id = g.authenticator_id and ac.revoked_at is null;
    if not found then
        return false;
    end if;
    select * into a from actions where action_id = p_action_id;
    if not found then
        return g.beneficiary_kind = 'any' and jsonb_array_length(g.targets) = 0
           and g.max_per_month = 0 and g.max_per_day = 0;
    end if;
    if v_canon is distinct from a.canon then
        return false;
    end if;
    if g.connector is distinct from a.connector
       or g.action_class is distinct from a.class
       or not coalesce(g.operations @> jsonb_build_array(a.operation), false) then
        return false;
    end if;
    if coalesce(a.amount, 0) > 0
       and (a.currency is null or g.currency is distinct from a.currency) then
        return false;
    end if;
    if not ameesh_standing_beneficiary_ok(g.beneficiary_kind, g.beneficiary,
                                          a.proposed_by) then
        return false;
    end if;
    if not ameesh_standing_target_ok(g.targets, a.target) then
        return false;
    end if;
    if g.max_per_month > 0 or g.max_per_day > 0 then
        if a.recurrence not in ('once', 'daily')
           or a.spend_provider = '' or a.spend_purpose = '' then
            return false;
        end if;
        if not (g.spend_providers @> jsonb_build_array(a.spend_provider))
           or not (g.spend_purposes @> jsonb_build_array(a.spend_purpose)) then
            return false;
        end if;
    elsif a.spend_provider <> '' or a.spend_purpose <> '' or a.recurrence = 'daily' then
        -- #7865 (B cx2) : une action de dépense ne se couvre JAMAIS par un
        -- grant sans dimension dépense (le ledger, la projection et le
        -- balayage n'existeraient pas : contournement des plafonds).
        return false;
    end if;
    return true;
end
$$;
