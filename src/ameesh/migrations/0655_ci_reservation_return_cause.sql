-- SPDX-License-Identifier: AGPL-3.0-only
-- 0655_ci_reservation_return_cause — #10174 : le drapeau
-- ci_vm_transition_lease.return_requested porte deux causes indépendantes :
-- l'intention de retour de l'hôte (miroir de host_lifecycle.return_requested_at)
-- et une réservation CI (trigger ci_vm_reservation_fence, demande explicite).
-- La conversion d'une vidange automatique en fenêtre manuelle efface la
-- première ; elle doit préserver la seconde. `return_requested_ci` nomme la
-- cause CI. `return_requested_host_at` nomme le miroir de l'hôte : son instant
-- d'écriture avance à chaque note de l'hôte, ce qui distingue une note du
-- nouveau code d'une écriture N-1 qui ne connaît que le booléen.
-- Les deux causes se remettent à zéro avec le bail.
ALTER TABLE ci_vm_transition_lease
    ADD COLUMN IF NOT EXISTS return_requested_ci boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS return_requested_host_at timestamptz;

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

-- Compatibilité N-1 : ci_transition_request_return d'avant #10174 écrit
-- seulement return_requested=true, sans nommer de cause. Ce drapeau peut être
-- une demande CI indépendante : le trigger la range dans return_requested_ci
-- au lieu de la laisser disparaître avec le miroir de l'hôte lors d'une
-- conversion. Le nouveau code nomme toujours sa cause : une note de l'hôte
-- avance return_requested_host_at, une demande CI pose return_requested_ci.
-- Cette fonction ne lit ni n'écrit aucune table : elle ne modifie que
-- l'image de la ligne, donc elle n'a pas besoin d'être SECURITY DEFINER.
CREATE OR REPLACE FUNCTION ci_vm_return_request_cause() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.return_requested THEN
        IF NEW.return_requested_host_at IS NOT DISTINCT FROM OLD.return_requested_host_at
                AND NEW.return_requested_ci IS NOT DISTINCT FROM OLD.return_requested_ci THEN
            -- Aucune cause nommée : écriture N-1 (ou reprise directe). La
            -- demande reste indépendante du miroir de l'hôte.
            NEW.return_requested_ci := true;
        END IF;
        NEW.return_requested := (NEW.return_requested_host_at IS NOT NULL)
                                OR NEW.return_requested_ci;
    ELSE
        -- Le bail se remet à zéro : aucune cause ne survit à son drapeau.
        NEW.return_requested_host_at := NULL;
        NEW.return_requested_ci := false;
    END IF;
    RETURN NEW;
END;
$$;
-- ameesh: trigger compatible with previous code
DROP TRIGGER IF EXISTS ci_vm_return_request_cause ON ci_vm_transition_lease;
CREATE TRIGGER ci_vm_return_request_cause
    BEFORE UPDATE OF return_requested ON ci_vm_transition_lease
    FOR EACH ROW EXECUTE FUNCTION ci_vm_return_request_cause();

-- Une demande déjà présente au moment de la migration ne nomme pas sa cause :
-- la garder comme cause indépendante, sinon la conversion l'effacerait avec le
-- miroir de l'hôte. La condition rend la migration rejouable : une ligne déjà
-- écrite par le nouveau code (host_at non NULL) garde sa cause d'hôte.
UPDATE ci_vm_transition_lease
SET return_requested_ci = true
WHERE return_requested AND return_requested_host_at IS NULL;
