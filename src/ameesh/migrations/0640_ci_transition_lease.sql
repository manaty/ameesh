-- SPDX-License-Identifier: AGPL-3.0-only
-- #9779: one durable CI transition at a time, across worker transactions.
-- An expired holder remains recorded until its VM has been reconciled. A
-- timeout alone cannot prove that a remote halt or resume has finished.
ALTER TABLE host_lifecycle ADD COLUMN ci_resume_epoch bigint CHECK (ci_resume_epoch > 0);

CREATE TABLE ci_vm_transition_lease (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    host text,
    epoch bigint NOT NULL DEFAULT 0 CHECK (epoch >= 0),
    expires_at timestamptz,
    phase text NOT NULL DEFAULT 'idle' CHECK (phase IN
        ('idle', 'draining', 'halt_authorized', 'halted', 'resuming', 'recovering')),
    resume_epoch bigint CHECK (resume_epoch > 0),
    proof_after timestamptz,
    return_requested boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((host IS NULL) = (expires_at IS NULL)),
    CHECK (host IS NOT NULL OR (phase = 'idle' AND NOT return_requested)),
    CHECK ((phase = 'recovering') = (resume_epoch IS NOT NULL))
);
INSERT INTO ci_vm_transition_lease(singleton) VALUES (true);

-- Every reserve, including one written by the mediated executor, takes the
-- same row lock as halt authorization. An in-flight transition must return;
-- the normal wake path still has to observe the reservation and power on a
-- VM that has already stopped. Both effects roll back with the note.
-- Older writers can insert the same notes: before this feature starts the
-- singleton is idle and the trigger changes no application state.
-- ameesh: trigger compatible with previous code
CREATE FUNCTION ci_vm_reservation_fence() RETURNS trigger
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
                       'SET return_requested=true, updated_at=clock_timestamp() '
                       'WHERE singleton AND host IS NOT NULL AND NOT return_requested',
                       TG_TABLE_SCHEMA);
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION ci_vm_reservation_fence() FROM PUBLIC;
CREATE TRIGGER ci_vm_reservation_fence_before_insert
    BEFORE INSERT ON work_item_events FOR EACH ROW
    EXECUTE FUNCTION ci_vm_reservation_fence();

-- Retained independently of the lease so inspection survives slot release.
CREATE TABLE ci_vm_loss_inspection (
    epoch bigint PRIMARY KEY CHECK (epoch > 0),
    host text NOT NULL,
    repo text NOT NULL,
    candidates jsonb NOT NULL CHECK (jsonb_typeof(candidates) = 'array'),
    state text NOT NULL CHECK (state IN ('open', 'closed', 'indeterminate')),
    authorized_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    halt_started_at timestamptz,
    timeout_s integer NOT NULL CHECK (timeout_s > 0),
    deadline_at timestamptz,
    next_scan_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    scans integer NOT NULL DEFAULT 0 CHECK (scans >= 0)
);
CREATE INDEX ci_vm_loss_inspection_due ON ci_vm_loss_inspection (next_scan_at)
    WHERE state = 'open';

-- Persist each observed loss across adapter restarts. Delivery and attribution
-- to a lot require the separate CI consumer and its run observation.
CREATE TABLE ci_vm_runner_loss (
    repo text NOT NULL,
    run_id bigint NOT NULL CHECK (run_id > 0),
    run_attempt integer NOT NULL CHECK (run_attempt > 0),
    job_id bigint NOT NULL CHECK (job_id > 0),
    head_sha text NOT NULL CHECK (head_sha ~ '^[0-9a-f]{40}$'),
    host text NOT NULL,
    runner_name text NOT NULL,
    criterion text NOT NULL,
    detected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    state text NOT NULL DEFAULT 'pending' CHECK (state IN
        ('pending', 'rerun_requested', 'superseded', 'failed')),
    PRIMARY KEY (repo, run_id, run_attempt, job_id)
);
