-- ============================================================================
-- IRIS-SIG-10 / Thuringia Citizen Portal Planning Harvester
-- Migration 001: create the isolated staging schema, PostGIS objects and
-- all tables used by the harvester.
--
-- Target: PostgreSQL 16 + PostGIS 3.4
-- All harvester-owned objects live in schema "iris_staging". The only object
-- outside that schema is the PostGIS extension itself.
--
-- This file is safe to re-run. It uses IF NOT EXISTS / OR REPLACE, therefore
-- it can be applied by the container entrypoint on every start.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE SCHEMA IF NOT EXISTS iris_staging;

-- ----------------------------------------------------------------------------
-- harvest_runs: one audit row per harvester invocation.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS iris_staging.harvest_runs (
    run_id           UUID PRIMARY KEY,
    task_id          TEXT        NOT NULL DEFAULT 'IRIS-SIG-10',
    source_url       TEXT        NOT NULL,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at      TIMESTAMPTZ,
    status           TEXT        NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running', 'success', 'partial', 'failed')),
    records_fetched  INTEGER     NOT NULL DEFAULT 0 CHECK (records_fetched  >= 0),
    records_filtered INTEGER     NOT NULL DEFAULT 0 CHECK (records_filtered >= 0),
    records_inserted INTEGER     NOT NULL DEFAULT 0 CHECK (records_inserted >= 0),
    records_updated  INTEGER     NOT NULL DEFAULT 0 CHECK (records_updated  >= 0),
    records_rejected INTEGER     NOT NULL DEFAULT 0 CHECK (records_rejected >= 0)
);

COMMENT ON TABLE iris_staging.harvest_runs IS
    'IRIS-SIG-10 audit trail. One row per fixture/live harvester execution.';
COMMENT ON COLUMN iris_staging.harvest_runs.records_filtered IS
    'Rows excluded by the industrial keyword rule or by the A4 corridor rule.';
COMMENT ON COLUMN iris_staging.harvest_runs.records_rejected IS
    'Rows that passed filtering but failed parsing, validation, or persistence.';

-- ----------------------------------------------------------------------------
-- thuringia_industrial_approvals: normalized industrial plans in the A4
-- corridor. record_key is the deterministic idempotency key.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS iris_staging.thuringia_industrial_approvals (
    id                    BIGSERIAL PRIMARY KEY,
    record_key            VARCHAR(64) NOT NULL UNIQUE,
    last_run_id           UUID        NOT NULL
                          REFERENCES iris_staging.harvest_runs(run_id) ON DELETE RESTRICT,
    plan_reference        TEXT,
    title                 TEXT        NOT NULL,
    municipality          TEXT        NOT NULL,
    district              TEXT,
    land_use_category     TEXT,
    corridor_match_reason TEXT,
    approval_status       TEXT,
    approval_date         DATE,
    source_url            TEXT        NOT NULL,
    location_query        TEXT,
    geom                  GEOMETRY(Point, 25832),
    geocode_status        TEXT,
    raw_payload           JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_tia_geom_srid
        CHECK (geom IS NULL OR ST_SRID(geom) = 25832),
    CONSTRAINT chk_tia_record_key_len
        CHECK (char_length(record_key) = 64)
);

COMMENT ON TABLE iris_staging.thuringia_industrial_approvals IS
    'IRIS-SIG-10 normalized industrial/GI/GE/logistics plans in the Thuringian A4 corridor.';
COMMENT ON COLUMN iris_staging.thuringia_industrial_approvals.record_key IS
    'SHA-256 of the normalized natural key. Unique idempotency key for ON CONFLICT.';
COMMENT ON COLUMN iris_staging.thuringia_industrial_approvals.corridor_match_reason IS
    'Why the row is in the A4 corridor: municipality allowlist or measured buffer distance.';
COMMENT ON COLUMN iris_staging.thuringia_industrial_approvals.geom IS
    'Geocoded location centroid, EPSG:25832 (ETRS89 / UTM zone 32N).';
COMMENT ON COLUMN iris_staging.thuringia_industrial_approvals.raw_payload IS
    'Lossless parser output for provenance, debugging and re-normalization.';

CREATE INDEX IF NOT EXISTS idx_tia_geom_gist
    ON iris_staging.thuringia_industrial_approvals USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_tia_municipality
    ON iris_staging.thuringia_industrial_approvals (municipality);
CREATE INDEX IF NOT EXISTS idx_tia_district
    ON iris_staging.thuringia_industrial_approvals (district);
CREATE INDEX IF NOT EXISTS idx_tia_approval_date
    ON iris_staging.thuringia_industrial_approvals (approval_date DESC);
CREATE INDEX IF NOT EXISTS idx_tia_last_run
    ON iris_staging.thuringia_industrial_approvals (last_run_id);
CREATE INDEX IF NOT EXISTS idx_tia_raw_payload_gin
    ON iris_staging.thuringia_industrial_approvals USING GIN (raw_payload);

-- ----------------------------------------------------------------------------
-- geocode_cache: persistent cache of successful local-Nominatim lookups.
-- Only successful lookups are cached. A cache hit does not consume the
-- Nominatim rate limit again.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS iris_staging.geocode_cache (
    query_text   TEXT PRIMARY KEY,
    lat_wgs84    DOUBLE PRECISION NOT NULL CHECK (lat_wgs84 BETWEEN -90  AND 90),
    lon_wgs84    DOUBLE PRECISION NOT NULL CHECK (lon_wgs84 BETWEEN -180 AND 180),
    geom_25832   GEOMETRY(Point, 25832) NOT NULL,
    display_name TEXT,
    cached_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_geocode_cache_srid
        CHECK (ST_SRID(geom_25832) = 25832)
);

COMMENT ON TABLE iris_staging.geocode_cache IS
    'IRIS-SIG-10 persistent cache for the configurable local Nominatim geocoder.';
COMMENT ON COLUMN iris_staging.geocode_cache.query_text IS
    'Normalized (trimmed, whitespace-collapsed) geocoding query. Primary key.';

CREATE INDEX IF NOT EXISTS idx_geocode_cache_geom_gist
    ON iris_staging.geocode_cache USING GIST (geom_25832);

-- ----------------------------------------------------------------------------
-- harvest_errors: rejected/unparseable rows. Writing an error must never
-- abort the rest of the batch.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS iris_staging.harvest_errors (
    error_id      BIGSERIAL PRIMARY KEY,
    run_id        UUID NOT NULL
                  REFERENCES iris_staging.harvest_runs(run_id) ON DELETE CASCADE,
    stage         TEXT NOT NULL,
    record_ref    TEXT,
    error_message TEXT NOT NULL,
    raw_snippet   JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMENT ON TABLE iris_staging.harvest_errors IS
    'IRIS-SIG-10 quarantined parse/validation/persistence failures.';
COMMENT ON COLUMN iris_staging.harvest_errors.stage IS
    'Pipeline stage: fetch, parse, validate, geocode or db.';

CREATE INDEX IF NOT EXISTS idx_harvest_errors_run
    ON iris_staging.harvest_errors (run_id);
CREATE INDEX IF NOT EXISTS idx_harvest_errors_stage
    ON iris_staging.harvest_errors (stage);
CREATE INDEX IF NOT EXISTS idx_harvest_errors_created_at
    ON iris_staging.harvest_errors (created_at DESC);

-- ----------------------------------------------------------------------------
-- Audit index for run history.
-- ----------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_harvest_runs_started_at
    ON iris_staging.harvest_runs (started_at DESC);
CREATE INDEX IF NOT EXISTS idx_harvest_runs_status
    ON iris_staging.harvest_runs (status);

-- ----------------------------------------------------------------------------
-- Keep updated_at truthful for every UPDATE, including non-harvester manual
-- corrections performed by operators.
-- ----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION iris_staging.set_updated_at()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_tia_set_updated_at
    ON iris_staging.thuringia_industrial_approvals;
CREATE TRIGGER trg_tia_set_updated_at
    BEFORE UPDATE ON iris_staging.thuringia_industrial_approvals
    FOR EACH ROW
    EXECUTE FUNCTION iris_staging.set_updated_at();
