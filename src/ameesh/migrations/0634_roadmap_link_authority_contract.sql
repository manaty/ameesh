-- SPDX-License-Identifier: AGPL-3.0-only
-- #9762 : contrat de la garde des liens de projet (#9736).
--
-- ameesh: non additive
--
-- La phase expand de #9736 acceptait encore, pour le propriétaire du stockage,
-- une écriture sans `authority_version` (ligne historique ou SQL direct). Ce
-- contrat ferme cette fenêtre pour les nouvelles écritures : tout nouvel
-- événement porte le marqueur.
--
-- Deux verrous indépendants, pour ne pas dépendre de la fonction de garde que
-- #9747 (0635) et #9768 (0637) réécrivent chacune :
--   * un défaut refusant : une insertion qui OMET la colonne échoue avant même
--     les déclencheurs ;
--   * un déclencheur dédié, `roadmap_project_link_authority_contract`, qui
--     refuse un NULL explicite, y compris pour le propriétaire du stockage.
-- Le déclencheur porte un nom distinct de `roadmap_project_link_insert_guard` :
-- les migrations qui remplacent la garde métier ne peuvent pas rouvrir la
-- fenêtre. Son nom trie avant celui de la garde, donc le refus du marqueur
-- absent précède les contrôles métier.
--
-- Les lignes antérieures à la transition gardent leur marqueur NULL : elles
-- restent lisibles et identifiables par `created_at`. Aucune ligne n'est
-- réécrite ; le contrat ne s'applique qu'aux insertions.
--
-- `ameesh_roadmap_link_authority_required()` sert aussi de marqueur à la garde
-- invoker de #9768 (0637) : sa présence dit que ce contrat est en vigueur,
-- même si la garde d'insertion a été remplacée avant cette migration.
--
-- Migration contractante (non additive) : appliquer exécuteurs arrêtés, puis
-- les relancer sur la version qui écrit `authority_version` (docs/BASCULE.md).
CREATE FUNCTION ameesh_roadmap_link_authority_required() RETURNS smallint
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'project link authority version is required'
        USING ERRCODE = 'not_null_violation';
END $$;

ALTER TABLE roadmap_project_link_events
    ALTER COLUMN authority_version SET DEFAULT ameesh_roadmap_link_authority_required();

CREATE FUNCTION ameesh_roadmap_link_authority_contract() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NEW.authority_version IS NULL THEN
        RAISE EXCEPTION 'project link authority version is required'
            USING ERRCODE = 'not_null_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER roadmap_project_link_authority_contract
    BEFORE INSERT ON roadmap_project_link_events
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_link_authority_contract();
