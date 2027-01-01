-- SPDX-License-Identifier: AGPL-3.0-only
-- 0678_work_plan_elements — #11734 (A5 de #11705) : le lien typé d'un lot à
-- un élément de la feuille de route `plan/<projet>/` du canon (canon §4 :
-- « avancement = éléments du plan en prod »).
--
-- Un lot sert au plus un élément, nommé `<projet>/<clé>` : la clé est celle
-- du tableau de `plan/<projet>/index.md` (colonne « Clé », sinon « # ») ou
-- l'identifiant d'une fiche WorkPackage sous `plan/<projet>/`, vérifiée au
-- canon appliqué à la pose (`canon_commit`). Un élément est en prod quand
-- tous ses lots sont actifs (§5) ; un lot sans ligne ici ne compte pour
-- aucun élément. Le journal du lot garde chaque pose et chaque retrait.
--
-- Additif : une table neuve, aucun lecteur superviseur, aucun GRANT ; le code
-- d'avant l'ignore.
set local lock_timeout = '5s';
create table if not exists work_plan_elements (
    work_item_id bigint primary key references work_items(id) on delete cascade,
    project      text not null check (project ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    element      text not null check (element ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
    canon_commit text check (canon_commit is null or canon_commit ~ '^[0-9a-f]{40}$'),
    linked_by    text not null,
    linked_at    timestamptz not null default now()
);
create index if not exists work_plan_elements_element
    on work_plan_elements (project, element);
