-- SPDX-License-Identifier: AGPL-3.0-only
-- 0645_agent_role_session — #9822 (manaty/ameesh#7120) : la session de rôle
-- (sans lot) d'un agent est mise de côté, jamais oubliée, quand un tour de
-- lot revient.
--
-- Constat : depuis #9753, un courrier de rôle sans lot (passage horaire,
-- analyse, alerte SLO) met la session du lot de côté et part dans la session
-- sans lot ; mais au tour de lot suivant, cette session sans lot était
-- oubliée (« had no lot: forgotten », #794) : chaque passage horaire rouvrait
-- une session neuve et réécrivait tout son cache.
--
-- `agent_lot_sessions` est clé par lot (work_item_id NOT NULL, FK) : la
-- session de rôle, une par agent, est gardée au registre, avec l'origine de
-- son OUVERTURE (harnais, compte, dossier, comme une session de lot, 0384) ;
-- une origine inconnue ou différente au tour suivant l'écarte.
--
-- Additive et compatible N-1 : cinq colonnes nulles, que le code d'avant
-- n'écrit ni ne lit (il continue d'oublier la session sans lot).
alter table agent_registry add column if not exists role_session_id text;
alter table agent_registry add column if not exists role_session_harness text;
alter table agent_registry add column if not exists role_session_account text;
alter table agent_registry add column if not exists role_session_cwd text;
alter table agent_registry add column if not exists role_session_parked_at timestamptz;

comment on column agent_registry.role_session_id is
    '#9822: the agent''s role (lotless) session put aside before a lot turn; resumed by its next lotless turn under the same harness, account and cwd.';
comment on column agent_registry.role_session_harness is
    '#9822: harness the role session was opened under (NULL: unknown origin, never resumed).';
comment on column agent_registry.role_session_account is
    '#9822: account the role session was opened under.';
comment on column agent_registry.role_session_cwd is
    '#9822: working directory the role session was opened under (NULL: unknown origin, never resumed).';
comment on column agent_registry.role_session_parked_at is
    '#9822: when the role session was put aside.';
