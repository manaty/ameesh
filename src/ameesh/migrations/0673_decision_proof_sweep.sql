-- SPDX-License-Identifier: AGPL-3.0-only
-- 0673_decision_proof_sweep — #11290 : un client trop ancien (2.29.5, sans
-- #10946) contourne le contrôle Python local et enregistre une réponse signée
-- dont l'empreinte est invalide. Le balayage serveur vérifie les réponses
-- signées fermées après cette migration ; une preuve invalide est rouverte en
-- attente, avec alerte au demandeur et au bureau.
--
-- Additif : deux tables neuves, un index partiel et une garde de déclencheur
-- compatible avec le code d'avant (celui-ci signe le même document dès
-- 2.43.29 / #10946) ; aucune ligne existante n'est modifiée.
-- `decision_proof_sweep.since` fixe la borne : les réponses historiques
-- antérieures à la migration ne sont jamais rouvertes.
-- `decision_proof_checks` retient les preuves déjà vérifiées valides pour ne
-- pas les revérifier à chaque passe.
set local lock_timeout = '5s';
create table if not exists decision_proof_sweep (
    id smallint primary key,
    since timestamptz not null default now(),
    checked_at timestamptz
);
insert into decision_proof_sweep (id, since) values (1, now())
    on conflict (id) do nothing;
create table if not exists decision_proof_checks (
    decision_id bigint not null,
    digest text not null,
    checked_at timestamptz not null default now(),
    primary key (decision_id, digest)
);
create index if not exists agent_mailbox_signed_answer_idx
    on agent_mailbox (delivered_at)
    where kind = 'request'
      and delivered_at is not null
      and jsonb_typeof(payload -> 'decision' -> 'answer' -> 'proof') = 'object';

-- #11290 (B ameesh-cx2, #269868) : barrière au dépôt. Un client 2.29.5 qui
-- écrit directement en base contourne le contrôle Python : le déclencheur
-- recalcule l'empreinte signée du document (`answer_document` de decisions.py)
-- depuis la ligne écrite et refuse la transaction AVANT l'écriture, donc
-- avant toute clôture, tout courrier de réponse et toute notification. Le code
-- N-1 (2.43.29+) signe le même document avec `request.checksum_fields` : il
-- passe sans marqueur de version. Un ancien client dont le document omet ces
-- champs (ou toute empreinte altérée) est refusé, même par UPDATE direct.
--
-- `ameesh_decision_canonical_json` reproduit `json.dumps(sort_keys=True,
-- séparateurs ',' et ':', ensure_ascii=False)` : clés triées en ordre
-- d'octets (convert_to UTF-8), chaînes encodées comme PostgreSQL encode le JSON
-- (to_jsonb(text)::text), nombres et booléens tels quels.
-- `ameesh_decision_created_epoch` reproduit exactement la valeur de
-- `int(float(round(extract(epoch from created_at)::float8, 3)))` calculée par
-- Python (view_of puis answer_document), y compris l'autre seconde près d'un
-- changement de seconde (B ameesh-cx2 #269908).
CREATE FUNCTION ameesh_decision_canonical_json(v jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    kind text;
    out text;
    k text;
    item jsonb;
    sep text := '';
BEGIN
    IF v IS NULL THEN
        RETURN 'null';
    END IF;
    kind := jsonb_typeof(v);
    IF kind = 'object' THEN
        out := '{';
        FOR k IN SELECT x FROM jsonb_object_keys(v) AS x ORDER BY convert_to(x, 'UTF8') LOOP
            IF sep <> '' THEN
                out := out || ',';
            END IF;
            out := out || to_jsonb(k)::text || ':' ||
                   ameesh_decision_canonical_json(v -> k);
            sep := ',';
        END LOOP;
        RETURN out || '}';
    ELSIF kind = 'array' THEN
        out := '[';
        FOR item IN SELECT t.value
                      FROM jsonb_array_elements(v) WITH ORDINALITY AS t(value, ord)
                     ORDER BY t.ord LOOP
            IF sep <> '' THEN
                out := out || ',';
            END IF;
            out := out || ameesh_decision_canonical_json(item);
            sep := ',';
        END LOOP;
        RETURN out || ']';
    ELSIF kind = 'string' THEN
        RETURN to_jsonb(v #>> '{}')::text;
    ELSIF kind IN ('number', 'boolean') THEN
        RETURN v::text;
    END IF;
    RETURN 'null';
END $$;

-- Un double positif (IEEE 754, transmis par float8send) vaut mantisse * 2^-k :
-- partie entière mantisse >> k, fraction rem / 2^k. Python arrondit au
-- millième le plus proche (demi-pair), mais un double binaire n'atteint jamais
-- exactement 1999/2000 : int(round(x, 3)) vaut whole + 1 si et seulement si
-- rem * 2000 > 1999 * 2^k. On obtient ainsi la même seconde que Python, sans
-- accepter l'autre.
CREATE FUNCTION ameesh_decision_created_epoch(ts timestamptz) RETURNS bigint
LANGUAGE plpgsql IMMUTABLE
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    x double precision;
    neg boolean := false;
    raw bytea;
    bits bigint := 0;
    i integer;
    bexp integer;
    mant bigint;
    k integer;
    whole bigint;
    rem bigint;
    result bigint;
BEGIN
    IF ts IS NULL THEN
        RETURN 0;
    END IF;
    x := extract(epoch from ts)::double precision;
    IF x = 0 THEN
        RETURN 0;
    END IF;
    IF x < 0 THEN
        neg := true;
        x := -x;
    END IF;
    IF x < 0.5 THEN
        RETURN 0;
    END IF;
    raw := float8send(x);
    FOR i IN 0..7 LOOP
        bits := (bits << 8) | get_byte(raw, i)::bigint;
    END LOOP;
    bexp := ((bits >> 52) & 2047)::integer;
    IF bexp = 0 OR bexp = 2047 THEN
        RETURN 0;
    END IF;
    mant := (bits & ((1::bigint << 52) - 1)) | (1::bigint << 52);
    k := 1075 - bexp;
    IF k < 0 THEN
        result := floor(x)::bigint;
    ELSE
        whole := mant >> k;
        rem := mant - (whole << k);
        IF rem::numeric * 2000 > 1999::numeric * ((1::bigint << k)::numeric) THEN
            result := whole + 1;
        ELSE
            result := whole;
        END IF;
    END IF;
    IF neg THEN
        RETURN -result;
    END IF;
    RETURN result;
END $$;

CREATE FUNCTION ameesh_decision_answer_guard() RETURNS trigger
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
       AND a -> 'signer' ->> 'by' = 'avatar' THEN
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
    EXECUTE format('ALTER FUNCTION %I.ameesh_decision_canonical_json(jsonb)'
                   ' SET search_path = %I, pg_temp',
                   current_schema(), current_schema());
    EXECUTE format('ALTER FUNCTION %I.ameesh_decision_answer_guard()'
                   ' SET search_path = %I, pg_temp',
                   current_schema(), current_schema());
END $pin$;

set local lock_timeout = '5s';
-- ameesh: trigger compatible with previous code
drop trigger if exists ameesh_decision_answer_guard on agent_mailbox;
create trigger ameesh_decision_answer_guard
    before insert or update on agent_mailbox
    for each row
    when (NEW.kind = 'request'
          and jsonb_typeof(NEW.payload -> 'decision' -> 'answer' -> 'proof') = 'object')
    execute function ameesh_decision_answer_guard();
