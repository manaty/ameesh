-- SPDX-License-Identifier: AGPL-3.0-only
-- 0650_app_notices — #9928 (issue manaty/ameesh#7243).
--
-- Un avis one-shot n'est pas une condition : un digest, une action humaine à
-- faire, un événement de déploiement se disent une fois et n'ont ni état
-- ouvert ni résolution. `app_alerts` modélise une condition durable (ouverte
-- jusqu'à `resolve`, et sa disparition pousse « resolved ») ; une ligne d'avis
-- y serait ouverte indéfiniment ou produirait un « resolved » trompeur.
--
-- La table sépare donc les avis des alertes, sans toucher `app_alerts` : une
-- version N-1 ne lit ni n'écrit `app_notices`, et la migration est additive.
-- L'avis est écrit par `ameesh notify send` (mêmes refus, même canon, même
-- lecture de livreur que `raise`) puis livré par la passe `alerts` du
-- notificateur, une fois : `delivered_at` est posé par la transaction qui le
-- livre, et un avis déjà livré n'est jamais repris après redémarrage.
--
-- `key` est optionnelle : avec une clé, un avis est dédoublonné sur
-- (app, type, key) tant qu'il est en attente, et pendant la fenêtre qui suit
-- sa livraison ; sans clé, chaque envoi est un avis distinct. Le texte est
-- celui que l'application pousse à l'humain, sans secret.
--
-- `state` porte le cycle de vie : `pending` (à livrer), `delivered` (livré une
-- fois) ou `failed` (reprises épuisées). Les colonnes `route_channels` et
-- `avatar` gardent ce que l'envoi a lu au canon, pour un livreur sans canon
-- (#9789), comme la levée d'une alerte.

create table if not exists app_notices (
    id             bigserial primary key,
    app            text not null,
    type           text not null,
    key            text,
    recipient      text,
    route          text,
    urgent         boolean not null default false,
    text           text not null,
    sent_by        text,
    created_at     timestamptz not null default clock_timestamp(),
    state          text not null default 'pending',
    delivered_at   timestamptz,
    failed_at      timestamptz,
    route_channels text[],
    avatar         text,
    constraint app_notices_one_recipient
        check ((recipient is null) <> (route is null)),
    constraint app_notices_app_valid check (btrim(app) <> ''),
    constraint app_notices_type_valid check (btrim(type) <> ''),
    constraint app_notices_key_valid
        check (key is null or btrim(key) <> ''),
    constraint app_notices_text_valid check (btrim(text) <> ''),
    constraint app_notices_state_valid
        check (state in ('pending', 'delivered', 'failed')),
    constraint app_notices_state_consistent
        check ((state = 'delivered') = (delivered_at is not null)
               and (state = 'failed') = (failed_at is not null))
);
-- Un seul avis en attente par clé : deux envois concurrents de la même
-- déduplication ne peuvent pas produire deux livraisons.
create unique index if not exists app_notices_pending_key_idx
    on app_notices (app, type, key) where key is not null and state = 'pending';
create index if not exists app_notices_pending_idx
    on app_notices (created_at) where state = 'pending';
create index if not exists app_notices_dedup_idx
    on app_notices (app, type, key, delivered_at) where key is not null;

comment on table app_notices is
    '#9928 : avis one-shot d''une application (bloc alerts: de sa fiche Application), livrés une fois par le notificateur, sans état ouvert ni résolution';
