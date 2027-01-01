-- SPDX-License-Identifier: AGPL-3.0-only
-- 0674_host_key_consumers — #11660 (part agent de #11530).
--
-- Le relevé de l'exécuteur porte, toutes les 10 min, les porteurs de la clé
-- d'un fournisseur payé au token sur son hôte (`resources.key_consumers`) :
-- processus (pid, commande masquée, unité, démarrage) et unités systemd
-- utilisateur dont l'environnement ou la configuration affecte la variable.
-- `budget_drift` nomme ceux hors de l'unité d'un exécuteur.
--
-- Des noms seulement : ni la valeur de la clé, ni un hachage, ni un argv ou
-- une configuration bruts. La colonne n'est pas accordée aux rôles
-- superviseur (deploy/sql/role-superviseur.sql). NULL : relevé sans lecture.

alter table host_resources add column if not exists key_consumers jsonb;

comment on column host_resources.key_consumers is
    '#11660: holders of a paid provider key on the host (processes, user units), names only, never the value or a hash; NULL on readings between two scans.';
