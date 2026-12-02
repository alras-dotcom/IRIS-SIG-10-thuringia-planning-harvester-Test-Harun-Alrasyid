-- ============================================================================
-- IRIS-SIG-10 verification queries
--
-- Run with:
--   docker compose exec db psql -U iris -d iris -f /sql/002_sample_queries.sql
-- or locally:
--   psql "$DATABASE_URL" -f sql/002_sample_queries.sql
--
-- Expected values below assume two consecutive fixture runs:
--   run 1: fetched=8 filtered=3 inserted=4 updated=0 rejected=1
--   run 2: fetched=8 filtered=3 inserted=0 updated=4 rejected=1
--   approvals table: 4 rows, 4 distinct record_key values, 0 duplicates
--   harvest_errors: 2 rows (one validation failure per run)
-- ============================================================================

-- 1) Row counts in every harvester-owned table.
SELECT 'harvest_runs' AS relation, count(*) AS row_count
  FROM iris_staging.harvest_runs
UNION ALL
SELECT 'thuringia_industrial_approvals', count(*)
  FROM iris_staging.thuringia_industrial_approvals
UNION ALL
SELECT 'geocode_cache', count(*)
  FROM iris_staging.geocode_cache
UNION ALL
SELECT 'harvest_errors', count(*)
  FROM iris_staging.harvest_errors
ORDER BY relation;

-- Expected after two runs:
--   geocode_cache                 7
--   harvest_errors                2
--   harvest_runs                  2
--   thuringia_industrial_approvals 4
--
-- The cache contains the four accepted locations, the two spatially rejected
-- industrial locations (Meiningen, Nordhausen) and the invalid Erfurt row
-- (geocoded before validation rejected the impossible date).


-- 2) Latest run audit trail (inserted vs updated proves the UPSERT path).
SELECT run_id,
       started_at,
       finished_at,
       status,
       records_fetched,
       records_filtered,
       records_inserted,
       records_updated,
       records_rejected,
       (records_inserted + records_updated) AS records_accepted
  FROM iris_staging.harvest_runs
 ORDER BY started_at DESC
 LIMIT 5;

-- Expected:
--   newest run: records_inserted = 0, records_updated = 4
--   older run : records_inserted = 4, records_updated = 0


-- 3) SRID / geometry integrity. All geometries must be EPSG:25832.
SELECT count(*) AS rows_total,
       count(geom) AS rows_with_geometry,
       count(*) FILTER (
           WHERE geom IS NOT NULL AND ST_SRID(geom) <> 25832
       ) AS wrong_srid,
       count(*) FILTER (
           WHERE geom IS NOT NULL AND NOT ST_IsValid(geom)
       ) AS invalid_geometry,
       round(min(ST_X(geom))::numeric, 2) AS min_easting,
       round(max(ST_X(geom))::numeric, 2) AS max_easting,
       round(min(ST_Y(geom))::numeric, 2) AS min_northing,
       round(max(ST_Y(geom))::numeric, 2) AS max_northing
  FROM iris_staging.thuringia_industrial_approvals;

-- Expected: rows_total=4, rows_with_geometry=4, wrong_srid=0,
--           invalid_geometry=0, easting ~592k..658k, northing ~5645k..5649k


-- 4) Explicit SRID predicate required by the challenge.
SELECT count(*) AS rows_not_in_epsg_25832
  FROM iris_staging.thuringia_industrial_approvals
 WHERE geom IS NOT NULL
   AND ST_SRID(geom) <> 25832;

-- Expected: 0


-- 5) Idempotency check: one row per deterministic record_key.
SELECT count(*) AS total_rows,
       count(DISTINCT record_key) AS distinct_record_keys,
       count(*) - count(DISTINCT record_key) AS duplicate_rows
  FROM iris_staging.thuringia_industrial_approvals;

-- Expected: total_rows=4, distinct_record_keys=4, duplicate_rows=0


-- 6) Same check as a violation query: must return zero rows.
SELECT record_key, count(*) AS occurrences
  FROM iris_staging.thuringia_industrial_approvals
 GROUP BY record_key
HAVING count(*) > 1
 ORDER BY occurrences DESC;

-- Expected: zero rows


-- 7) Record keys are lowercase SHA-256 digests (64 hex characters).
SELECT count(*) AS invalid_record_keys
  FROM iris_staging.thuringia_industrial_approvals
 WHERE record_key !~ '^[0-9a-f]{64}$';

-- Expected: 0


-- 8) Error log grouped by pipeline stage.
SELECT stage, count(*) AS errors
  FROM iris_staging.harvest_errors
 GROUP BY stage
 ORDER BY stage;

-- Expected after two runs: validate = 2


-- 9) Latest quarantined rows. The malformed calendar date must be visible
--    in the error message and raw snippet, without blocking the other rows.
SELECT e.created_at,
       e.run_id,
       e.stage,
       e.record_ref,
       e.error_message,
       e.raw_snippet -> 'fields' ->> 'plan_reference' AS plan_reference,
       e.raw_snippet #>> '{validation_errors,0,msg}' AS validation_detail
  FROM iris_staging.harvest_errors e
 ORDER BY e.created_at DESC
 LIMIT 10;


-- 10) Geocode cache integrity and SRID.
SELECT count(*) AS cached_queries,
       count(*) FILTER (WHERE ST_SRID(geom_25832) <> 25832) AS wrong_srid,
       count(*) FILTER (WHERE lat_wgs84 NOT BETWEEN -90 AND 90) AS bad_latitude,
       count(*) FILTER (WHERE lon_wgs84 NOT BETWEEN -180 AND 180) AS bad_longitude
  FROM iris_staging.geocode_cache;

-- Expected: cached_queries=7, wrong_srid=0, bad_latitude=0, bad_longitude=0


-- 11) Corridor provenance: allowlist vs spatial proximity.
SELECT corridor_match_reason, count(*) AS records
  FROM iris_staging.thuringia_industrial_approvals
 GROUP BY corridor_match_reason
 ORDER BY records DESC, corridor_match_reason;

-- Expected: four rows containing "municipality_allowlist:"
-- (Eisenach, Hörselberg-Hainich, Gotha, Nohra)


-- 12) Geocode provenance distribution.
SELECT geocode_status, count(*) AS records
  FROM iris_staging.thuringia_industrial_approvals
 GROUP BY geocode_status
 ORDER BY geocode_status;

-- Expected: cached=4 after the second run (first run may show mock=4).


-- 13) Orphan checks. Foreign keys should make both queries return 0.
SELECT count(*) AS approvals_without_run
  FROM iris_staging.thuringia_industrial_approvals a
  LEFT JOIN iris_staging.harvest_runs r ON r.run_id = a.last_run_id
 WHERE r.run_id IS NULL;

SELECT count(*) AS errors_without_run
  FROM iris_staging.harvest_errors e
  LEFT JOIN iris_staging.harvest_runs r ON r.run_id = e.run_id
 WHERE r.run_id IS NULL;

-- Expected: 0 and 0


-- 14) Human-readable sample of the normalized output.
SELECT id,
       left(record_key, 12) || '…' AS record_key_prefix,
       plan_reference,
       title,
       municipality,
       district,
       land_use_category,
       approval_status,
       approval_date,
       corridor_match_reason,
       geocode_status,
       ST_AsText(geom) AS geom_25832_wkt
  FROM iris_staging.thuringia_industrial_approvals
 ORDER BY approval_date DESC NULLS LAST, municipality;

-- Expected: 4 rows, all geometries like POINT(592342.784 5647823.804)


-- 15) Idempotency proof: compare both runs side by side.
SELECT row_number() OVER (ORDER BY started_at) AS run_number,
       status,
       records_fetched,
       records_filtered,
       records_inserted,
       records_updated,
       records_rejected
  FROM iris_staging.harvest_runs
 ORDER BY started_at;

-- Expected:
--   run 1: 8 fetched, 3 filtered, 4 inserted, 0 updated, 1 rejected
--   run 2: 8 fetched, 3 filtered, 0 inserted, 4 updated, 1 rejected


-- 16) Filter coverage: every stored row must carry an industrial keyword
--     and an A4 corridor reason (defence-in-depth check).
SELECT count(*) AS rows_violating_filter_contract
  FROM iris_staging.thuringia_industrial_approvals
 WHERE corridor_match_reason IS NULL
    OR corridor_match_reason = ''
    OR raw_payload -> 'filter' -> 'industrial_keywords' = '[]'::jsonb;

-- Expected: 0
