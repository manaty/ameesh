-- SPDX-License-Identifier: AGPL-3.0-only
-- 0675_decision_device_answers — #11667 (A3 de #11664) : le registre des
-- réponses signées sur l'appareil, relevées chez Nexlink.
--
-- Un pli relevé porte un `answer_id` (UUID du hub). Il est lié ici, une fois
-- pour toutes et pour tout le mesh, à l'empreinte de son contenu et à son
-- résultat : même answer_id et même pli → le résultat gardé, rien n'est
-- réappliqué ; même answer_id pour un autre pli (autre décision, autre
-- approbateur, même après des mois) → `replay`. Une réponse appliquée y est
-- inscrite dans la transaction qui clôt la décision et consomme le nonce du
-- reçu ; un refus est inscrit seul. Jamais purgée : une ligne par pli.
--
-- Additif : une table neuve, aucun lecteur superviseur, aucun GRANT ; le code
-- d'avant l'ignore.
set local lock_timeout = '5s';
create table if not exists decision_device_answers (
    answer_id   uuid primary key,
    fingerprint text not null check (fingerprint ~ '^[0-9a-f]{64}$'),
    decision_id bigint not null,
    approver    text not null,
    result      text not null check (result in ('applied', 'refused')),
    code        text not null check (code ~ '^[a-z_]{1,40}$'),
    reason      text not null default '',
    created_at  timestamptz not null default now()
);
