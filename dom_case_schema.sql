-- Schema for the independent Suivi Cas DOM service.
-- Apply to the Replit development PostgreSQL database; production schema
-- changes are applied by the Replit Publish flow.
CREATE TABLE IF NOT EXISTS dom_imports (
    id BIGSERIAL PRIMARY KEY,
    filename TEXT NOT NULL,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    imported_by TEXT,
    exported_at TIMESTAMP NOT NULL UNIQUE,
    row_count INTEGER NOT NULL DEFAULT 0,
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    closed_count INTEGER NOT NULL DEFAULT 0,
    reopened_count INTEGER NOT NULL DEFAULT 0,
    active_count INTEGER NOT NULL DEFAULT 0,
    previous_active_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dom_import_rows (
    import_id BIGINT NOT NULL REFERENCES dom_imports(id) ON DELETE CASCADE,
    case_id TEXT NOT NULL,
    incident_guid TEXT,
    row_checksum TEXT,
    modified_at TIMESTAMP,
    title TEXT,
    motif TEXT,
    complexity TEXT,
    source_status TEXT,
    created_at TIMESTAMP,
    processing_group TEXT,
    description TEXT,
    modified_by TEXT,
    case_number TEXT,
    tax_regime TEXT,
    caller_number TEXT,
    offer_type TEXT,
    category TEXT,
    PRIMARY KEY (import_id, case_id)
);

CREATE TABLE IF NOT EXISTS dom_cases (
    case_id TEXT PRIMARY KEY,
    incident_guid TEXT,
    row_checksum TEXT,
    modified_at TIMESTAMP,
    title TEXT,
    motif TEXT,
    complexity TEXT,
    source_status TEXT,
    created_at TIMESTAMP,
    processing_group TEXT,
    description TEXT,
    modified_by TEXT,
    case_number TEXT,
    tax_regime TEXT,
    caller_number TEXT,
    offer_type TEXT,
    category TEXT,
    first_seen_at TIMESTAMP NOT NULL,
    last_seen_at TIMESTAMP NOT NULL,
    closed_at TIMESTAMP,
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED')),
    reopen_count INTEGER NOT NULL DEFAULT 0,
    close_duration_hours DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS dom_case_events (
    id BIGSERIAL PRIMARY KEY,
    case_id TEXT NOT NULL,
    import_id BIGINT NOT NULL REFERENCES dom_imports(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK (event_type IN ('FIRST_SEEN', 'CLOSED', 'REOPENED')),
    event_at TIMESTAMP NOT NULL,
    duration_hours DOUBLE PRECISION,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS dom_settings (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    cycle_target_hours DOUBLE PRECISION NOT NULL DEFAULT 24,
    merchant_offer_types JSONB,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_dom_import_rows_case
    ON dom_import_rows(case_id);
CREATE INDEX IF NOT EXISTS idx_dom_import_rows_offer
    ON dom_import_rows(offer_type);
CREATE INDEX IF NOT EXISTS idx_dom_cases_status
    ON dom_cases(status);
CREATE INDEX IF NOT EXISTS idx_dom_cases_created
    ON dom_cases(created_at);
CREATE INDEX IF NOT EXISTS idx_dom_case_events_import
    ON dom_case_events(import_id, event_type);
