-- SPDX-License-Identifier: AGPL-3.0-only
-- Retour arrière de 0664 (délai de réveil mesuré au retour des runners CI).
--
-- À appliquer AVANT de redéployer le code N-1 : le code N-1 ne nomme pas
-- `wake_measured_for` ; la colonne disparaît sans perte (le délai déjà mesuré
-- reste dans `wake_delay_s`). Script manuel, non rejoué par l'applicateur.
alter table vm_adapter_observations
    drop column if exists wake_measured_for;
