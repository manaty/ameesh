-- SPDX-License-Identifier: AGPL-3.0-only
-- Retour arrière de 0663 (hystérésis d'allumage publiée avec l'observation).
--
-- À appliquer AVANT de redéployer le code N-1 : le lecteur N-1 ne nomme pas
-- `min_on_s`, la colonne peut disparaître sans perte (elle est réécrite à
-- chaque tick du worker). Script manuel, non rejoué par l'applicateur.
alter table vm_adapter_observations
    drop column if exists min_on_s;
