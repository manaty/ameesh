-- SPDX-License-Identifier: AGPL-3.0-only
-- 0644_human_effort_boundary — #9801 (manaty/ameesh#7098, suite de #9777).
--
-- Les deux registres de la frontière en base des tables `human_effort*`
-- (0641). La frontière elle-même — rôle propriétaire dédié, fonctions SECURITY
-- DEFINER, révocations, rôles de connexion des humains — est posée par le
-- bureau, en superutilisateur, avec deploy/sql/role-human-effort.sql : le
-- propriétaire des migrations ne peut ni créer de rôle ni se retirer ses
-- propres droits, et une fonction qu'il posséderait serait la sienne.
--
-- * `human_effort_people` : rôle de connexion PostgreSQL d'un humain →
--   `human:<id>`. C'est l'identité de l'appelant humain côté base : la
--   lecture du profil la tire de `session_user`, jamais d'un argument. Le
--   secret de ce rôle n'est connu que de l'humain (le bureau ne reçoit que son
--   vérificateur SCRAM) ; un agent ne peut donc pas l'endosser.
-- * `human_effort_responsibles` : le responsable d'un projet, recopié du
--   canon par le bureau (un registre écrit par le rôle applicatif ne vaut
--   pas : un agent pourrait s'y nommer).
--
-- Tant que le script du bureau n'a pas tourné, le code ne trouve pas les
-- fonctions : il ne collecte ni ne purge, et refuse toute lecture de profil.
--
-- Additif : deux tables neuves, rien d'existant modifié.

create table human_effort_people (
    login        name primary key,
    person       text not null unique check (person ~ '^human:[^?[:space:]]+$'
                                             and length(person) <= 200),
    enrolled_at  timestamptz not null default now()
);

comment on table human_effort_people is
  '#9801 : rôle de connexion d''un humain → human:<id> ; écrit par le bureau (deploy/sql/role-human-effort.sql), lu par ameesh_human_effort_profile via session_user.';

create table human_effort_responsibles (
    project      text primary key check (length(project) between 1 and 200),
    person       text not null check (person ~ '^human:[^?[:space:]]+$'
                                      and length(person) <= 200),
    recorded_at  timestamptz not null default now()
);

comment on table human_effort_responsibles is
  '#9801 : responsable d''un projet (fiche Application du canon), recopié par le bureau ; seul à lire l''effort d''une autre personne, sur ce projet.';
