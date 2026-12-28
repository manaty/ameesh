-- SPDX-License-Identifier: AGPL-3.0-only
-- 0673_decision_proof_sweep — #11290 : un client trop ancien (2.29.5, sans
-- #10946) contourne le contrôle Python local et enregistre une réponse signée
-- dont l'empreinte est invalide. Le balayage serveur vérifie les réponses
-- signées fermées après cette migration ; une preuve invalide est rouverte en
-- attente, avec alerte au demandeur et au bureau.
--
-- Additif : deux tables neuves et un index partiel ; aucune ligne existante
-- n'est modifiée. `decision_proof_sweep.since` fixe la borne : les réponses
-- historiques antérieures à la migration ne sont jamais rouvertes.
-- `decision_proof_checks` retient les preuves déjà vérifiées valides pour ne
-- pas les revérifier à chaque passe.
set local lock_timeout = '5s';
create table if not exists decision_proof_sweep (
    id smallint primary key,
    since timestamptz not null default now(),
    checked_at timestamptz
);
insert into decision_proof_sweep (id, since) values (1, now())
    on conflict (id) do nothing;
create table if not exists decision_proof_checks (
    decision_id bigint not null,
    digest text not null,
    checked_at timestamptz not null default now(),
    primary key (decision_id, digest)
);
create index if not exists agent_mailbox_signed_answer_idx
    on agent_mailbox (delivered_at)
    where kind = 'request'
      and delivered_at is not null
      and jsonb_typeof(payload -> 'decision' -> 'answer' -> 'proof') = 'object';
