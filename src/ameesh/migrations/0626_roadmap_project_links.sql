-- SPDX-License-Identifier: AGPL-3.0-only
-- Each accepted change is both the immutable receipt and the new state of the
-- link. Canon sync and other link writers serialize on the project row.
CREATE TABLE roadmap_project_link_events (
    project_id text NOT NULL REFERENCES roadmap_projects(id),
    version bigint NOT NULL CHECK (version > 0),
    request_id text NOT NULL,
    revision text NOT NULL,
    action text NOT NULL CHECK (action IN ('attach','detach')),
    relation text NOT NULL CHECK (relation IN ('contribution','prerequisite')),
    lot_id bigint REFERENCES work_items(id),
    package_id text REFERENCES work_packages(id),
    package_canon text,
    actor text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((lot_id IS NULL) <> (package_id IS NULL)),
    CHECK (package_id IS NOT NULL OR package_canon IS NULL),
    PRIMARY KEY (project_id, version),
    UNIQUE (project_id, request_id)
);

CREATE INDEX roadmap_project_link_lots ON roadmap_project_link_events (lot_id, project_id)
    WHERE lot_id IS NOT NULL;
CREATE INDEX roadmap_project_link_packages ON roadmap_project_link_events (package_id, project_id)
    WHERE package_id IS NOT NULL;

CREATE FUNCTION ameesh_roadmap_link_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Project link decisions are append-only';
END
$$;
CREATE TRIGGER roadmap_project_link_immutable
    BEFORE UPDATE OR DELETE ON roadmap_project_link_events
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_link_immutable();
