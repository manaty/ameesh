-- SPDX-License-Identifier: AGPL-3.0-only
-- 0677_avatar_mandates — #11711 (A1 de #11706) : le mandat signé de
-- l'approbateur sur son avatar délégué.
--
-- Journal des reçus `mandate` appliqués, une ligne par (approbateur, seq),
-- jamais réécrit ni purgé. L'état courant d'un approbateur est la ligne de
-- plus grand `seq` : un reçu de `seq` égal ou inférieur est refusé, si bien
-- qu'une suspension ne peut être écrasée par un réglage arrivé en retard.
-- `mandate_id` (pli relevé chez Nexlink, facultatif) rend l'application
-- idempotente : même pli → même résultat, rien n'est réappliqué.
--
-- Additif : une table neuve, aucun GRANT ; le code d'avant l'ignore.
set local lock_timeout = '5s';
create table if not exists avatar_mandates (
    approver      text not null,
    seq           bigint not null check (seq > 0),
    state         text not null check (state in ('actif', 'suspendu')),
    families      text[] not null default '{}',
    not_after     timestamptz,
    nonce         text not null,
    fingerprint   text not null check (fingerprint ~ '^[0-9a-f]{64}$'),
    credential_id text not null default '',
    mandate_id    uuid unique,
    applied_by    text not null default '',
    applied_at    timestamptz not null default now(),
    primary key (approver, seq)
);
