-- 0657_standing_recipient_domains — #10068 : borner les destinataires
-- e-mail d'une approbation permanente (toutes les adresses to et cc).
--
-- Constat (manaty/ameesh#7302) : la cible d'un envoi est
-- `email:<to+cc, minuscules, dédoublonnés, triés, séparés par des virgules>`
-- (règle `join` de `ACTION_SCHEMAS`, #9680). Une approbation permanente ne
-- portait que des motifs de cible (`targets`) : `email:*@exemple.com` couvre
-- aussi `email:client@autre.example,will@exemple.com`, parce que `*` couvre
-- les virgules. Aucun motif ne dit « CHAQUE adresse est dans ces domaines ».
--
-- Modèle ajouté (migration ADDITIVE) :
--
-- * `standing_approvals.recipient_domains` : liste JSON de domaines exacts.
--   Liste vide = aucune borne de destinataire (comportement d'avant, y
--   compris pour un écrivain N-1, qui laisse le défaut). Liste non vide =
--   la cible doit être de la forme `email:` et CHAQUE adresse qu'elle porte
--   doit avoir, après son dernier `@`, un domaine de la liste (comparaison
--   insensible à la casse, domaine exact : ni wildcard, ni suffixe, ni
--   sous-domaine).
--
--   Une cible qui n'est pas `email:` n'est JAMAIS couverte par un grant qui
--   porte des domaines : pas de repli silencieux sur `targets` seul. Un grant
--   dont les motifs `targets` ne sont pas tous des cibles `email:` est refusé
--   à l'enregistrement (côté Python et ici) ; sans motif, il est accepté mais
--   ne couvre jamais une cible non e-mail (la contrainte le refuse).
--
--   Une cible malformée (élément vide, sans `@`, partie locale vide, plus
--   d'un `@`, domaine vide, espace ou caractère de contrôle) ne couvre pas :
--   la contrainte échoue fermée. Un domaine déclaré malformé (vide, `*`,
--   `@`, virgule, étiquette invalide) rend le grant inutilisable plutôt que
--   de le laisser couvrir : même choix, échouer fermé.
--
-- La décision est prise dans `ameesh_standing_covers`, appelée par
-- `ameesh_standing_reserve` APRÈS le verrou du grant et de
-- l'authentificateur : une couverture permanente ne s'élargit pas par un
-- chemin, et les pré-filtres de lecture (`covering_grants`, `candidates`)
-- appliquent la même fonction sans en décider.
--
-- L'ancienne signature à 26 arguments de `ameesh_standing_register_spend`
-- reste appelable par un écrivain N-1 : elle n'écrit pas la colonne, dont le
-- défaut `[]` ne borne rien — jamais un élargissement silencieux.

-- --------------------------------------------------------------------------
-- 1. la colonne du grant
-- --------------------------------------------------------------------------

alter table standing_approvals
    add column if not exists recipient_domains jsonb not null default '[]'::jsonb;

comment on column standing_approvals.recipient_domains is
    '#10068 : domaines exacts des destinataires e-mail ([] = aucune borne ; sinon chaque adresse to/cc doit en avoir un).';

-- --------------------------------------------------------------------------
-- 2. validation d'un domaine et couverture des destinataires
-- --------------------------------------------------------------------------

-- Un domaine déclaré : minuscules, sans wildcard, sans `@`, sans virgule,
-- sans étiquette vide ; exactement ce qui peut apparaître après le dernier
-- `@` d'une adresse. Une seule étiquette est admise (domaine interne).
create or replace function ameesh_standing_recipient_domain_ok(p_domain text)
returns boolean
language sql immutable as $$
    select p_domain is not null
       and length(p_domain) between 1 and 253
       and p_domain ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$'
$$;

-- La contrainte de destinataires : vraie si le grant ne borne rien, sinon
-- vraie seulement pour une cible `email:` dont CHAQUE adresse a un domaine
-- exactement dans la liste. Toute forme douteuse refuse (fail closed).
create or replace function ameesh_standing_recipients_ok(p_domains jsonb, p_target text)
returns boolean
language plpgsql immutable as $$
declare
    v_declared jsonb;
    v_domain text;
    v_element text;
    v_local text;
    v_at integer;
    v_found boolean;
begin
    if p_domains is null or jsonb_typeof(p_domains) <> 'array'
       or jsonb_array_length(p_domains) = 0 then
        return true;
    end if;
    if jsonb_array_length(p_domains) > 64 then
        return false;
    end if;
    if p_target is null or left(p_target, 6) <> 'email:' then
        return false;
    end if;
    if substr(p_target, 7) = '' then
        return false;
    end if;
    for v_element in
        select regexp_split_to_table(substr(p_target, 7), ',')
    loop
        if v_element = '' then
            return false;
        end if;
        v_at := position('@' in v_element);
        if v_at <= 1 then
            return false;
        end if;
        v_local := substr(v_element, 1, v_at - 1);
        v_domain := substr(v_element, v_at + 1);
        if v_domain = '' or position('@' in v_domain) > 0
           or v_local ~ '[[:space:][:cntrl:]]'
           or v_domain ~ '[[:space:][:cntrl:]]' then
            return false;
        end if;
        v_found := false;
        for v_declared in select value from jsonb_array_elements(p_domains) loop
            if jsonb_typeof(v_declared) <> 'string' then
                return false;
            end if;
            if not ameesh_standing_recipient_domain_ok(lower(v_declared #>> '{}')) then
                return false;
            end if;
            if lower(v_declared #>> '{}') = lower(v_domain) then
                v_found := true;
            end if;
        end loop;
        if not v_found then
            return false;
        end if;
    end loop;
    return true;
end
$$;

-- --------------------------------------------------------------------------
-- 3. couverture : la contrainte fait partie du grant
-- --------------------------------------------------------------------------

-- Corps de 0596, plus la contrainte de destinataires. Une action absente de
-- `actions` n'a pas de cible à comparer : un grant borné par des domaines ne
-- la couvre pas (aucun contournement par un identifiant libre).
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
           and jsonb_array_length(g.recipient_domains) = 0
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
    if not ameesh_standing_recipients_ok(g.recipient_domains, a.target) then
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

-- --------------------------------------------------------------------------
-- 4. enregistrement : la contrainte est validée avec le grant
-- --------------------------------------------------------------------------

-- Même corps que la signature à 26 arguments de 0596, plus
-- `p_recipient_domains`. La validation est faite AVANT le nonce : un domaine
-- malformé, en double, ou une cible non e-mail avec une contrainte refuse
-- l'enregistrement sans rien consommer. Le domaine est stocké en minuscules
-- et trié (la comparaison reste insensible à la casse).
create or replace function ameesh_standing_register_spend(
    p_approver text, p_nonce text, p_challenge text, p_authenticator_id bigint,
    p_receipt text, p_connector text, p_operations jsonb, p_class text,
    p_max_amount bigint, p_currency text, p_exp bigint, p_iat bigint, p_until bigint,
    p_skew integer, p_registered_by text, p_beneficiary_kind text, p_beneficiary text,
    p_beneficiary_clones boolean, p_targets jsonb, p_charter_line text,
    p_charter_version text, p_max_per_month bigint, p_max_per_day bigint,
    p_spend_providers jsonb, p_spend_purposes jsonb, p_review_horizon_hours integer,
    p_recipient_domains jsonb)
returns bigint
language plpgsql volatile as $$
declare
    v_id bigint;
    v_domains jsonb := coalesce(p_recipient_domains, '[]'::jsonb);
begin
    if p_exp is null or p_iat is null or p_until is null then
        raise exception 'ameesh_standing_register_spend : échéances signées (exp, iat, until) requises';
    end if;
    if jsonb_typeof(v_domains) <> 'array' then
        raise exception 'ameesh_standing_recipients [invalid] : liste de domaines attendue';
    end if;
    if jsonb_array_length(v_domains) > 64 then
        raise exception 'ameesh_standing_recipients [invalid] : 64 domaines au plus';
    end if;
    if exists (
        select 1 from jsonb_array_elements(v_domains) d
         where jsonb_typeof(d) <> 'string'
            or not ameesh_standing_recipient_domain_ok(lower(d #>> '{}'))
    ) then
        raise exception 'ameesh_standing_recipients [invalid] : domaine invalide (minuscules, sans * ni @ ni virgule)';
    end if;
    if (select count(distinct lower(d #>> '{}')) from jsonb_array_elements(v_domains) d)
       <> jsonb_array_length(v_domains) then
        raise exception 'ameesh_standing_recipients [invalid] : domaines en double';
    end if;
    if jsonb_array_length(v_domains) > 0 and exists (
        select 1 from jsonb_array_elements_text(coalesce(p_targets, '[]'::jsonb)) t(pattern)
         where left(t.pattern, 6) <> 'email:'
    ) then
        raise exception 'ameesh_standing_recipients [scope] : un grant borné par domaines ne peut pas viser une cible non e-mail';
    end if;
    v_domains := (
        select coalesce(jsonb_agg(lower(d #>> '{}') order by lower(d #>> '{}')), '[]'::jsonb)
          from jsonb_array_elements(v_domains) d);
    perform 1 from authenticators a
     where a.id = p_authenticator_id and a.revoked_at is null
       for share;
    if not found then
        return null;
    end if;
    perform ameesh_receipt_deadlines('enregistrement du grant', p_exp, p_iat, p_skew,
                                     to_timestamp(p_until));
    insert into mesh_consumed_nonces (approver, nonce, consumed_by, challenge)
    values (p_approver, p_nonce, coalesce(p_registered_by, 'standing'), p_challenge)
    on conflict (approver, nonce) do nothing;
    if not found then
        return null;
    end if;
    insert into standing_approvals
        (approver, nonce, authenticator_id, challenge, receipt, connector, operations,
         action_class, max_amount, currency, valid_until, registered_by,
         beneficiary_kind, beneficiary, beneficiary_clones, targets, recipient_domains,
         charter_line, charter_version, max_per_month, max_per_day, spend_providers,
         spend_purposes, review_horizon_hours)
    values
        (p_approver, p_nonce, p_authenticator_id, p_challenge, p_receipt, p_connector,
         p_operations, p_class, p_max_amount, p_currency, to_timestamp(p_until),
         p_registered_by, p_beneficiary_kind, p_beneficiary, p_beneficiary_clones,
         p_targets, v_domains, p_charter_line, p_charter_version,
         coalesce(p_max_per_month, 0), coalesce(p_max_per_day, 0),
         coalesce(p_spend_providers, '[]'::jsonb),
         coalesce(p_spend_purposes, '[]'::jsonb), coalesce(p_review_horizon_hours, 24))
    returning id into v_id;
    perform ameesh_receipt_deadlines('enregistrement du grant', p_exp, p_iat, p_skew,
                                     to_timestamp(p_until));
    return v_id;
end
$$;
