-- SPDX-License-Identifier: AGPL-3.0-only
-- 0655_ci_reservation_return_cause — #10174 : le drapeau
-- ci_vm_transition_lease.return_requested porte deux causes indépendantes :
-- l'intention de retour de l'hôte (miroir de host_lifecycle.return_requested_at)
-- et une réservation CI (trigger ci_vm_reservation_fence, demande explicite).
-- La conversion d'une vidange automatique en fenêtre manuelle efface la
-- première ; elle doit préserver la seconde. Cette colonne nomme la cause CI :
-- elle survit à l'effacement du miroir et se remet à zéro avec le bail.
ALTER TABLE ci_vm_transition_lease
    ADD COLUMN IF NOT EXISTS return_requested_ci boolean NOT NULL DEFAULT false;

-- Le trigger marque la cause CI même quand le drapeau est déjà vrai (intention
-- de retour de l'hôte) : sans cela, une réservation arrivée entre l'intention
-- et la conversion resterait indistinguable de ce miroir, et la conversion
-- effacerait sa protection avec l'intention.
CREATE OR REPLACE FUNCTION ci_vm_reservation_fence() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF NEW.note LIKE 'ci-label reserve %' THEN
        -- Do not let a caller attach this privileged trigger to a table in a
        -- different schema containing attacker-controlled objects.
        IF NOT EXISTS (
            SELECT 1 FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
            JOIN pg_class c ON c.oid = t.tgrelid
            WHERE t.tgrelid = TG_RELID AND t.tgname = TG_NAME
              AND p.pronamespace = c.relnamespace AND c.relname = 'work_item_events'
        ) THEN
            RAISE EXCEPTION 'invalid CI reservation fence relation';
        END IF;
        EXECUTE format('SELECT 1 FROM %I.ci_vm_transition_lease WHERE singleton FOR UPDATE',
                       TG_TABLE_SCHEMA);
        EXECUTE format('UPDATE %I.ci_vm_transition_lease '
                       'SET return_requested=true, return_requested_ci=true, '
                       'updated_at=clock_timestamp() '
                       'WHERE singleton AND host IS NOT NULL',
                       TG_TABLE_SCHEMA);
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION ci_vm_reservation_fence() FROM PUBLIC;
