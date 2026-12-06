-- SPDX-License-Identifier: AGPL-3.0-only
-- #9897 : rejeu du contrat de l'exécutant après les migrations
-- (deploy/mise-a-jour/staging.sh, poste.sh migrer), puis son audit.
-- Lancé par `python -m ameesh.droits_roles` sous la connexion de `migrate`
-- (propriétaire des tables, sans CREATEROLE), avec le search_path du mesh.
-- Le script rejoue role-executor.sql en mode rejeu : les GRANT/REVOKE du
-- contrat et l'audit dans la même transaction. Aucune création ni altération
-- de rôle, aucun mot de passe : un rôle absent est sauté et sa création reste
-- le geste de l'administrateur (role-executor.sql).
--
-- #9897 : sans ce rejeu, une fonction ordinaire créée par une migration qui la
-- révoque de PUBLIC (le motif de 0499, 0517, 0635) resterait sans EXECUTE pour
-- l'exécutant jusqu'à un `poste.sh role` manuel. Le défaut EXECUTE sur les
-- fonctions n'existe plus : le rejeu est la seule voie qui les accorde.
--
-- Chaque équipe a son schéma et son rôle ; ce rejeu vise le nom par défaut du
-- script (ameesh_executor). Une installation qui a choisi un autre nom garde
-- son geste d'administrateur et son contrôle de contrat.
\set ON_ERROR_STOP on
\if :{?role}
\else
  \set role ameesh_executor
\endif
SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = :'role') AS ameesh_role_present \gset
\if :ameesh_role_present
  -- Le rejeu ne touche pas au rôle (propriétaire des tables, sans CREATEROLE) :
  -- role-executor.sql exige qu'il existe et ne le crée pas dans ce mode.
  SELECT set_config('ameesh.rejeu_executor', '1', false) \g /dev/null
  \ir role-executor.sql
  \echo 'executor :' :role 'rejoue, contrat tenu'
\else
  \echo 'executor :' :role 'absent, rejeu saute (creation : role-executor.sql, administrateur)'
\endif
