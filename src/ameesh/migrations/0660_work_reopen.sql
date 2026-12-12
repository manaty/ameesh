-- SPDX-License-Identifier: AGPL-3.0-only
-- 0660_work_reopen — #10177 (manaty/ameesh#7322) : rouvrir un lot fermé.
--
-- `work reopen` ramène un lot `closed` à `intake`, journalise l'événement et
-- pose un jalon `reopened` qui nomme l'acteur et le motif. La fermeture
-- annulée n'est pas effacée : ses jalons `closed` et `delivered` restent dans
-- la table avec `annulled = true`, et le module d'estimation cesse de compter
-- la livraison (la mesure reste, l'échantillon est retiré).
--
-- Un lot rouvert peut être refermé : l'unicité d'un jalon `closed` (et
-- `delivered`) ne porte plus que sur les jalons ACTIFS. Un index partiel
-- antérieur (0026, 0430) est remplacé ; aucune ligne n'est réécrite.
--
-- Additif (L151) : une colonne avec défaut, une contrainte élargie (le kind
-- `reopened` s'ajoute), deux index partiels dont le prédicat couvre les
-- mêmes lignes actives. Le code d'avant ignore la colonne et le kind.
-- ameesh: constraint not tightened

alter table work_item_milestones
    add column if not exists annulled boolean not null default false;

alter table work_item_milestones drop constraint if exists work_item_milestones_kind_check;
alter table work_item_milestones add constraint work_item_milestones_kind_check
    check (kind in ('requested', 'frozen', 'verdict', 'fire', 'unfire', 'merged',
                    'closed', 'delivered', 'reopened'));

comment on column work_item_milestones.annulled is
  '#10177 : jalon annulé par `work reopen` (fermeture ou livraison qui n''a pas eu lieu) ; la ligne reste lisible, les lectures effectives l''écartent.';

-- au plus un jalon `closed` ACTIF par lot : une fermeture annulée laisse place
-- à la fermeture suivante du même lot.
drop index if exists work_item_milestones_closed_idx;
create unique index if not exists work_item_milestones_closed_idx
    on work_item_milestones (work_item_id) where kind = 'closed' and not annulled;

-- idem pour la livraison hors cible (#988).
drop index if exists work_item_milestones_delivered_idx;
create unique index if not exists work_item_milestones_delivered_idx
    on work_item_milestones (work_item_id) where kind = 'delivered' and not annulled;
