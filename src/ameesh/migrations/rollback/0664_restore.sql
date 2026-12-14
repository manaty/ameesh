-- SPDX-License-Identifier: AGPL-3.0-only
-- Retour arrière de 0664 (délai de réveil mesuré au retour des runners CI).
--
-- Retour arrière du code : rien à faire sur le schéma. Le code N-1 ne nomme
-- pas `wake_measured_for`, une colonne additive en trop lui est compatible ;
-- la colonne RESTE tant qu'un worker N peut tourner (ses `wake_measured` et
-- `healthy` la lisent : la supprimer avant ferait échouer le retour d'une VM
-- CI).
--
-- Étape facultative, seulement APRÈS le retour complet de tous les workers en
-- N-1 (VM CI comprises) : la colonne disparaît alors sans perte (le délai déjà
-- mesuré reste dans `wake_delay_s`). Script manuel, non rejoué par
-- l'applicateur.
alter table vm_adapter_observations
    drop column if exists wake_measured_for;
