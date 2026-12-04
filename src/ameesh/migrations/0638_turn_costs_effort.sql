-- SPDX-License-Identifier: AGPL-3.0-only
-- 0638_turn_costs_effort — #9770 (manaty/ameesh#7034).
--
-- Le profil d'un exécutant est le couple modèle + effort de raisonnement.
-- `turn_costs.model` l'était déjà ; l'effort ne vivait que dans
-- `agent_registry.effort`, valeur **courante** qui ne dit pas ce qu'un tour
-- passé a réellement reçu. La colonne porte l'effort du lancement de CE tour,
-- tel que l'exécuteur l'a passé au harnais (ou livré par son gabarit) :
-- `NULL` quand il est inconnu — jamais reconstitué depuis le réglage courant.
--
-- Le marqueur comptable porte le même effort pour qu'une réparation par un
-- autre worker écrive la même ligne. `effort_at` est l'identité de la pose :
-- un écrivain N-1 remplace le marqueur sans réécrire l'effort ; sans cette
-- borne, la réparation hériterait de l'effort du tour précédent.
--
-- Additif : colonnes nullables, aucun backfill, aucun index (les lectures
-- d'estimation agrègent déjà par tour).

alter table turn_costs add column if not exists effort text;

comment on column turn_costs.effort is
    '#9770 : effort de raisonnement du lancement du tour, NULL si inconnu';

alter table spend_pending add column if not exists effort text;
alter table spend_pending add column if not exists effort_at timestamptz;

comment on column spend_pending.effort is
    '#9770 : effort du tour en attente de comptabilité, NULL si inconnu';
comment on column spend_pending.effort_at is
    '#9770 : instant de pose de l''effort du marqueur (N-1 : NULL ou périmé)';
