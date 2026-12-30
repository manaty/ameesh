-- SPDX-License-Identifier: AGPL-3.0-only
-- #11458: extend the existing decision guard without changing historical documents.
CREATE OR REPLACE FUNCTION ameesh_decision_answer_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    fields text[] := ARRAY[
        'checksum', 'checksums', 'sha256', 'sha256s', 'sha256_hex',
        'sha256sum', 'sha256sums', 'artifact_sha256', 'artifact_sha256s',
        'migration_checksum', 'migration_checksums', 'migration_sha256',
        'migration_sha256s', 'digest', 'digests', 'hash', 'hashes',
        'approved_checksum', 'approved_checksums',
        'approved_sha256', 'approved_sha256s',
        'approved_migration_checksum', 'approved_migration_checksums',
        'approved_migration_sha256', 'approved_migration_sha256s',
        'authorized_checksum', 'authorized_checksums',
        'authorized_sha256', 'authorized_sha256s',
        'authorised_checksum', 'authorised_checksums',
        'authorised_sha256', 'authorised_sha256s'];
    d jsonb;
    a jsonb;
    proof jsonb;
    req jsonb;
    cf jsonb;
    doc jsonb;
    item jsonb;
    idx bigint;
    created_value bigint;
    recorded text;
BEGIN
    IF NEW.kind IS DISTINCT FROM 'request' THEN
        RETURN NEW;
    END IF;
    d := NEW.payload -> 'decision';
    IF d IS NULL OR jsonb_typeof(d) <> 'object' THEN
        RETURN NEW;
    END IF;
    a := d -> 'answer';
    IF a IS NULL OR jsonb_typeof(a) <> 'object' THEN
        RETURN NEW;
    END IF;
    proof := a -> 'proof';
    IF proof IS NULL OR jsonb_typeof(proof) <> 'object' THEN
        RETURN NEW;
    END IF;
    -- Une ligne déjà close et inchangée (méta, remise) garde son empreinte :
    -- seules une nouvelle réponse ou une transition d'état sont contrôlées.
    IF TG_OP = 'UPDATE'
       AND OLD.payload -> 'decision' -> 'answer' IS NOT DISTINCT FROM a
       AND OLD.payload -> 'decision' ->> 'state' IS NOT DISTINCT FROM d ->> 'state' THEN
        RETURN NEW;
    END IF;
    recorded := proof ->> 'digest';
    IF recorded IS NULL THEN
        RAISE EXCEPTION 'signed answer refused: not a valid signed answer — the proof carries no digest (#11290); decision #% remains pending.', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;

    cf := '{}'::jsonb;
    SELECT coalesce(jsonb_object_agg('answer.' || e.k, e.v), '{}'::jsonb)
      INTO cf
      FROM jsonb_each(a) AS e(k, v)
     WHERE lower(e.k) = ANY (fields);
    IF jsonb_typeof(d -> 'options') = 'array' THEN
        FOR idx, item IN
            SELECT (t.ord - 1)::bigint, t.value
              FROM jsonb_array_elements(d -> 'options') WITH ORDINALITY AS t(value, ord)
             ORDER BY t.ord
        LOOP
            IF jsonb_typeof(item) = 'object' THEN
                SELECT cf || coalesce(jsonb_object_agg(
                           'options.' || idx::text || '.' || e.k, e.v), '{}'::jsonb)
                  INTO cf
                  FROM jsonb_each(item) AS e(k, v)
                 WHERE lower(e.k) = ANY (fields);
            END IF;
        END LOOP;
    END IF;

    req := jsonb_build_object(
        'requester', coalesce(to_jsonb(NEW.sender), 'null'::jsonb),
        'lot', CASE
            WHEN jsonb_typeof(d -> 'lot') = 'number'
                 AND (d ->> 'lot') ~ '^[0-9]+$'
                THEN to_jsonb((d ->> 'lot')::bigint)
            WHEN jsonb_typeof(d -> 'lot') = 'string'
                 AND (d ->> 'lot') ~ '^[0-9]+$'
                THEN to_jsonb((d ->> 'lot')::bigint)
            ELSE coalesce(d -> 'lot', 'null'::jsonb)
        END,
        'question', CASE
            WHEN jsonb_typeof(d -> 'question') = 'string' THEN d -> 'question'
            ELSE to_jsonb(''::text)
        END,
        'options', CASE
            WHEN jsonb_typeof(d -> 'options') = 'array' THEN d -> 'options'
            ELSE '[]'::jsonb
        END,
        'created', '0'::jsonb
    );
    IF d ? 'supersedes' AND jsonb_typeof(d -> 'supersedes') <> 'null' THEN
        req := req || jsonb_build_object(
            'supersedes', d -> 'supersedes',
            'supersedes_option', coalesce(d -> 'supersedes_option', 'null'::jsonb));
    END IF;
    IF jsonb_typeof(d -> 'repair_plan') = 'object'
       AND coalesce(d -> 'repair_plan' ->> 'key', '') <> ''
       AND coalesce(d -> 'repair_plan' ->> 'digest', '') <> '' THEN
        req := req || jsonb_build_object('repair_plan', jsonb_build_object(
            'key', d -> 'repair_plan' -> 'key',
            'digest', d -> 'repair_plan' -> 'digest'));
    END IF;
    IF cf <> '{}'::jsonb THEN
        req := req || jsonb_build_object('checksum_fields', cf);
    END IF;

    IF a -> 'signer' ->> 'by' = 'bureau' THEN
        IF d ->> 'category' IS DISTINCT FROM 'courante' THEN
            RAISE EXCEPTION 'bureau delegation requires category courante'
                USING ERRCODE = 'check_violation';
        END IF;
        req := req || jsonb_build_object('category', d -> 'category');
    END IF;
    created_value := ameesh_decision_created_epoch(NEW.created_at);
    doc := jsonb_build_object(
        'v', 1,
        'kind', 'ameesh-decision-answer',
        'decision', to_jsonb(NEW.id),
        'request', req || jsonb_build_object('created', to_jsonb(created_value)),
        'answer', to_jsonb(coalesce(a ->> 'text', '')),
        'option', coalesce(a -> 'option', 'null'::jsonb),
        'by', to_jsonb(coalesce(a ->> 'by', ''))
    );
    IF jsonb_typeof(a -> 'signer') = 'object'
       AND a -> 'signer' ->> 'by' IN ('avatar', 'bureau') THEN
        doc := doc || jsonb_build_object('signer', a -> 'signer');
    END IF;
    IF encode(sha256(convert_to(ameesh_decision_canonical_json(doc), 'UTF8')),
              'hex') = recorded THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'signed answer refused: not a valid signed answer — the signed digest does not match the recorded answer (minimum client version >= 2.43.29 is required for a request carrying checksum fields, #10946); decision #% remains pending.', NEW.id
        USING ERRCODE = 'check_violation';
END $$;

DO $pin$
BEGIN
    EXECUTE format('ALTER FUNCTION %I.ameesh_decision_answer_guard()'
                   ' SET search_path = %I, pg_temp',
                   current_schema(), current_schema());
END $pin$;
