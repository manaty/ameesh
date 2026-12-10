-- SPDX-License-Identifier: AGPL-3.0-only
-- 0656_host_return_request_automatic — #10174 : provenance d'une intention de
-- retour, pour que la conversion d'une vidange automatique en fenêtre manuelle
-- efface l'intention recalculable du scanner sans effacer un retour
-- explicitement demandé par un opérateur (`undrain`).
--
-- Le scanner persiste une intention (`return_requested_at`/`_by`) pour un
-- motif qu'il réévalue à chaque passage : courrier, file CI, prévalidation.
-- Une intention d'opérateur, elle, n'est pas recalculable et survit à la
-- conversion. `true` : la dernière intention écrite vient du scanner.
-- Additive : un écrivain de la version précédente ne nomme pas la colonne ; le
-- défaut `false` traite une intention antérieure comme explicite (la
-- conversion la préserve, comme avant #10174).
alter table host_lifecycle
    add column if not exists return_requested_automatic boolean not null default false;
