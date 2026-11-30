-- SPDX-License-Identifier: AGPL-3.0-only
-- 0619_guest_admissions — #8553 (B de l'auditeur et B de cx2 sur 034dd9c5).
--
-- Un job d'offload est un run de l'hôte prêteur : il ne doit jamais courir
-- pendant un drain, et un drain ne doit jamais attendre sans fin les jobs
-- invités. Le verrou consultatif tenu tout le job ne suffisait pas : sa
-- session perdue le libérait avant que le client arrête le job, et des
-- admissions qui se chevauchent affamaient le drain.
--
-- `guest_admissions` porte le bail d'un job invité : l'hôte, un jeton tiré
-- par le client, les dates d'admission, de renouvellement, d'expiration et
-- de remise. Le client renouvelle le bail pendant le job et annule le job
-- avant son expiration s'il ne peut plus le renouveler ; un bail non remis
-- expire seul. `drain` ne retire l'hôte que sans bail vivant.
--
-- `guest_drain_requests` est le marqueur « drain en attente » : un drain
-- différé par un bail vivant le pose (renouvelé à chaque essai, borné par
-- `expires_at`), et toute nouvelle admission le lit et refuse l'hôte. Les
-- jobs déjà admis finissent ; un drain forcé révoque leurs baux.
--
-- Les deux écritures se font sous le verrou consultatif `host-guest:<hôte>`
-- (partagé à l'admission, exclusif au drain), tenu le temps d'une
-- transaction courte seulement.
--
-- État de supervision seulement : nom d'hôte, jeton aléatoire, acteur du
-- drain et dates. Aucun contenu de compte, aucun secret. Aucun GRANT : seul
-- le rôle du mesh (propriétaire) lit et écrit. Code d'avant : il ignore les
-- deux tables, rien de ce qu'il écrit ne change.

create table if not exists guest_admissions (
    host        text not null,
    token       text not null,
    admitted_at timestamptz not null default clock_timestamp(),
    renewed_at  timestamptz not null default clock_timestamp(),
    expires_at  timestamptz not null,
    released_at timestamptz,
    primary key (host, token),
    constraint guest_admissions_host_valid check (host <> ''),
    constraint guest_admissions_token_valid check (length(token) between 16 and 64),
    constraint guest_admissions_expires_valid check (expires_at > admitted_at)
);

create index if not exists guest_admissions_live_idx
    on guest_admissions (host, expires_at) where released_at is null;

comment on table guest_admissions is
    '#8553: lease of one guest (offload) job on a lending host; drain waits for no live lease. State only, no secret.';

create table if not exists guest_drain_requests (
    host         text primary key,
    actor        text not null,
    requested_at timestamptz not null default clock_timestamp(),
    expires_at   timestamptz not null,
    constraint guest_drain_requests_host_valid check (host <> ''),
    constraint guest_drain_requests_expires_valid check (expires_at > requested_at)
);

comment on table guest_drain_requests is
    '#8553: drain pending on a lending host; while unexpired, no new guest job is admitted. Removed when the drain proceeds.';
