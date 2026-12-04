-- SPDX-License-Identifier: AGPL-3.0-only
-- #9747 (manaty/ameesh#7038, suite #9736) : passage d'un lien à « vérifié » et
-- date déléguée effective, sur décision `ameesh decide` signée par une clé owner.
--
-- La décision porte dans le libellé de son option répondue une clause de portée
-- qui contient l'empreinte exacte du contenu approuvé :
--   roadmap-verify:<projet>#<version de la proposition>@<sha256 hex>
--   roadmap-date:<projet>#<version de l'événement>@<sha256 hex>
-- La clause est recalculée ici depuis la ligne insérée : une décision signée pour
-- un autre contenu, une autre proposition ou une autre version ne vaut pas.
-- Python revérifie en plus la signature Ed25519 (verify_proof) et l'absence de
-- remplacement prouvé (require_current) ; Ed25519 n'existe pas dans Postgres.
-- Frontière (avis ameesh-cx2 #243432) : aucune fonction SECURITY DEFINER. Les
-- contrats de l'exécutant et de la connexion limitée interdisent d'en exécuter
-- une ; appliquer une décision signée (verify, date déléguée) est donc un geste
-- de la connexion propriétaire du stockage, comme toute décision acceptée
-- (0625). Les agents proposent ; une autre connexion est refusée avant toute
-- lecture des tables privées.
-- Additive : deux colonnes nulles, une fonction, deux fonctions de garde
-- remplacées. Le code N-1 n'écrit jamais `verify` ni de date déléguée (il les
-- refuse) : ses écritures restent acceptées à l'identique.
ALTER TABLE roadmap_project_link_events
    ADD COLUMN signed_decision bigint CHECK (signed_decision > 0),
    ADD COLUMN signed_by text;
-- `verify` enters the vocabulary: N-1 readers (#9736) already count it as an
-- open attachment; only the guard below lets one in, and only signed.
-- ameesh: constraint not tightened
ALTER TABLE roadmap_project_link_events
    DROP CONSTRAINT roadmap_project_link_events_action_check,
    ADD CONSTRAINT roadmap_project_link_events_action_check
        CHECK (action IN ('attach', 'detach', 'verify'));

-- Lit le courrier de décision, l'approbation et la clé avec les droits de
-- l'appelant (les gardes ne l'appellent que pour le propriétaire du stockage).
-- Rend le nom du signataire, ou NULL si la décision n'autorise pas exactement
-- `scope`.
CREATE FUNCTION ameesh_roadmap_signed_decision(s text, decision bigint, scope text)
RETURNS text LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
DECLARE signer text;
BEGIN
    IF s IS DISTINCT FROM current_schema() THEN
        RAISE EXCEPTION 'invalid project link schema' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF decision IS NULL OR scope IS NULL OR scope !~ '^roadmap-(verify|date):[^[:space:]]+@[0-9a-f]{64}$' THEN
        RETURN NULL;
    END IF;
    EXECUTE format($q$
        SELECT a.approver
          FROM %I.agent_mailbox m
          CROSS JOIN LATERAL (SELECT m.payload->'decision' AS d) x
          JOIN %I.mesh_approvals a
            ON (x.d->'answer'->'proof'->>'approval_id') ~ '^[0-9]{1,18}$'
           AND a.id = (x.d->'answer'->'proof'->>'approval_id')::bigint
          JOIN %I.mesh_keys k
            ON k.name = CASE WHEN starts_with(a.approver, 'human:')
                             THEN substr(a.approver, 7) ELSE a.approver END
         WHERE m.id = $1 AND m.kind = 'request'
           AND jsonb_typeof(x.d) = 'object'
           AND x.d->>'state' = 'answered'
           AND x.d->'needs_signature' = 'true'::jsonb
           AND a.action = 'decision' AND a.decision = 'approved'
           AND a.consumed_by = 'decision:' || m.id
           AND a.artifact_hash = x.d->'answer'->'proof'->>'digest'
           AND k.key_role = 'owner' AND k.key_revoked_at IS NULL
           AND k.public_key_fingerprint = a.signature_key
           AND NOT EXISTS (SELECT 1 FROM %I.decision_supersessions r WHERE r.supersedes = m.id)
           AND (SELECT count(*) FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(x.d->'options') = 'array'
                         THEN x.d->'options' ELSE '[]'::jsonb END) o(v)
                 WHERE jsonb_typeof(o.v) = 'object'
                   AND o.v->>'key' = x.d->'answer'->>'option') = 1
           AND EXISTS (SELECT 1 FROM jsonb_array_elements(x.d->'options') o(v)
                 WHERE jsonb_typeof(o.v) = 'object'
                   AND o.v->>'key' = x.d->'answer'->>'option'
                   AND $2 = ANY (regexp_split_to_array(coalesce(o.v->>'label', ''), '[[:space:]]+')))
        $q$, s, s, s, s) INTO signer USING decision, scope;
    RETURN signer;
END $$;
REVOKE ALL ON FUNCTION ameesh_roadmap_signed_decision(text, bigint, text) FROM PUBLIC;

DO $pin$
BEGIN
    EXECUTE format('ALTER FUNCTION %I.ameesh_roadmap_signed_decision(text,bigint,text) SET search_path = %I, pg_temp',
                   current_schema(), current_schema());
END $pin$;

-- Contenu approuvé d'une proposition de lien : la proposition exacte (version,
-- révision, auteur, cible, canon), séparée par « | » ; la clause en porte le
-- sha256. Python le reproduit (roadmap_signed.link_content). Calculé dans les
-- gardes : leur search_path ne contient que pg_catalog.
CREATE OR REPLACE FUNCTION ameesh_roadmap_link_insert_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE revision text; definition jsonb; current_version bigint; prior text; prior_state text;
        allowed boolean; trusted boolean; human boolean; principal text;
        proposal record; content text; scope text; signer text;
BEGIN
    -- Only the storage owner may use the legacy N-1 path, which never verifies.
    trusted := current_user::regrole = (SELECT relowner FROM pg_class WHERE oid = TG_RELID);
    IF NEW.authority_version IS NULL AND trusted AND NEW.action <> 'verify'
       AND NEW.signed_decision IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.authority_version IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION 'unsupported link authority version';
    END IF;
    NEW.created_at := clock_timestamp();
    NEW.signed_by := NULL;
    human := starts_with(NEW.actor, 'human:');
    principal := CASE WHEN human THEN NEW.actor ELSE 'agent:' || NEW.actor END;
    EXECUTE format('SELECT revision, definition FROM %I.ameesh_roadmap_link_lock_project($1,$2)', TG_TABLE_SCHEMA)
        INTO revision, definition USING TG_TABLE_SCHEMA, NEW.project_id;
    EXECUTE format('SELECT coalesce(max(version),0) FROM %I.roadmap_project_link_events WHERE project_id=$1', TG_TABLE_SCHEMA)
        INTO current_version USING NEW.project_id;
    IF revision IS NULL OR revision IS DISTINCT FROM NEW.revision OR NEW.version <> current_version + 1 THEN
        RAISE EXCEPTION 'project link revision or version changed';
    END IF;
    IF human AND NEW.actor IS DISTINCT FROM definition->>'responsible'
       AND NOT (coalesce(definition->'delegates'->'links', '[]'::jsonb) @> jsonb_build_array(principal)) THEN
        RAISE EXCEPTION 'project link actor is not delegated' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.action <> 'verify' AND NEW.signed_decision IS NOT NULL THEN
        RAISE EXCEPTION 'a signed decision only verifies a proposed link';
    END IF;
    IF NEW.action = 'verify' AND NOT trusted THEN
        RAISE EXCEPTION 'project link verification is applied by the storage owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT human THEN
        EXECUTE format('SELECT %I.ameesh_roadmap_link_agent_authorized($1,$2,$3,$4)', TG_TABLE_SCHEMA)
            INTO allowed USING TG_TABLE_SCHEMA, NEW.project_id, NEW.actor, NEW.binding_id;
        IF NOT allowed OR NEW.action NOT IN ('attach', 'detach', 'verify') THEN
            RAISE EXCEPTION 'project link requires an authorized bound agent'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    ELSIF NOT trusted THEN
        RAISE EXCEPTION 'human project link requires trusted storage owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    EXECUTE format($q$SELECT version, revision, action, verification, actor
        FROM %I.roadmap_project_link_events
        WHERE project_id=$1 AND relation=$2 AND lot_id IS NOT DISTINCT FROM $3
          AND package_id IS NOT DISTINCT FROM $4 AND package_canon IS NOT DISTINCT FROM $5
        ORDER BY version DESC LIMIT 1$q$, TG_TABLE_SCHEMA)
        INTO proposal USING NEW.project_id, NEW.relation, NEW.lot_id, NEW.package_id, NEW.package_canon;
    prior := proposal.action;
    prior_state := proposal.verification;
    IF NOT human AND NEW.action = 'detach' AND prior_state = 'verified' THEN
        RAISE EXCEPTION 'agent cannot detach a verified link without a signed decision'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.action = 'attach' AND prior IN ('attach', 'verify'))
       OR (NEW.action IN ('detach', 'verify') AND coalesce(prior, 'detach') = 'detach')
       OR (NEW.action = 'verify' AND (prior <> 'attach' OR prior_state IS DISTINCT FROM 'proposed')) THEN
        RAISE EXCEPTION 'project link state changed';
    END IF;
    IF NEW.action = 'verify' THEN
        content := concat_ws('|', 'ameesh-roadmap-verify/1', NEW.project_id, proposal.version::text,
                             proposal.revision, NEW.relation,
                             CASE WHEN NEW.lot_id IS NULL THEN 'package' ELSE 'lot' END,
                             coalesce(NEW.lot_id::text, NEW.package_id), coalesce(NEW.package_canon, ''),
                             proposal.actor);
        scope := 'roadmap-verify:' || NEW.project_id || '#' || proposal.version::text || '@'
                 || encode(sha256(convert_to(content, 'UTF8')), 'hex');
        EXECUTE format('SELECT %I.ameesh_roadmap_signed_decision($1,$2,$3)', TG_TABLE_SCHEMA)
            INTO signer USING TG_TABLE_SCHEMA, NEW.signed_decision, scope;
        IF signer IS NULL THEN
            RAISE EXCEPTION 'project link verification requires a signed owner decision for %', scope
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.signed_by := signer;
        NEW.verification := 'verified';
        RETURN NEW;
    END IF;
    NEW.verification := CASE WHEN human THEN 'verified' ELSE 'proposed' END;
    RETURN NEW;
END $$;

-- Contenu approuvé d'une date déléguée : l'événement exact (version, révision,
-- délégué, opération, jalon, date ou proposition). Python le reproduit
-- (roadmap_signed.date_content).
CREATE OR REPLACE FUNCTION ameesh_roadmap_delegated_date_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE definition jsonb; content text; scope text; signer text; signed bigint;
BEGIN
    IF NEW.decision->>'operation' IN ('accept-target', 'revise-forecast')
       AND current_user::regrole IS DISTINCT FROM (SELECT relowner FROM pg_class WHERE oid = TG_RELID) THEN
        RAISE EXCEPTION 'accepted project decisions require the storage owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.decision->>'operation' IN ('accept-target', 'revise-forecast') THEN
        EXECUTE format('SELECT definition FROM %I.roadmap_projects WHERE id=$1', TG_TABLE_SCHEMA)
            INTO definition USING NEW.project_id;
        IF NEW.decision->>'actor' IS DISTINCT FROM definition->>'responsible' THEN
            IF jsonb_typeof(NEW.decision->'actor') IS DISTINCT FROM 'string'
               OR NOT starts_with(NEW.decision->>'actor', 'human:')
               OR NOT (coalesce(definition->'delegates'->'dates', '[]'::jsonb)
                       @> jsonb_build_array(NEW.decision->>'actor'))
               OR jsonb_typeof(NEW.decision->'signed_decision') IS DISTINCT FROM 'number'
               OR (NEW.decision->>'signed_decision') !~ '^[1-9][0-9]{0,17}$' THEN
                RAISE EXCEPTION 'delegated date decision requires a date delegate and a signed owner decision'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            signed := (NEW.decision->>'signed_decision')::bigint;
            content := concat_ws('|', 'ameesh-roadmap-date/1', NEW.project_id, NEW.version::text,
                coalesce(NEW.decision->>'revision', ''), NEW.decision->>'actor',
                NEW.decision->>'operation', coalesce(NEW.decision->'data'->>'milestone', ''),
                coalesce(NEW.decision->'data'->>'proposal', ''),
                coalesce(NEW.decision->'data'->'date'->>'precision', ''),
                coalesce(NEW.decision->'data'->'date'->>'value', ''),
                coalesce(NEW.decision->'data'->'date'->>'start', ''),
                coalesce(NEW.decision->'data'->'date'->>'end', ''));
            scope := 'roadmap-date:' || NEW.project_id || '#' || NEW.version::text || '@'
                     || encode(sha256(convert_to(content, 'UTF8')), 'hex');
            EXECUTE format('SELECT %I.ameesh_roadmap_signed_decision($1,$2,$3)', TG_TABLE_SCHEMA)
                INTO signer USING TG_TABLE_SCHEMA, signed, scope;
            IF signer IS NULL THEN
                RAISE EXCEPTION 'delegated date decision requires a signed owner decision for %', scope
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            NEW.decision := NEW.decision || jsonb_build_object('signed_by', signer);
            RETURN NEW;
        END IF;
    END IF;
    IF NEW.decision ? 'signed_decision' OR NEW.decision ? 'signed_by' THEN
        RAISE EXCEPTION 'a signed decision only makes a delegated date effective';
    END IF;
    RETURN NEW;
END $$;
