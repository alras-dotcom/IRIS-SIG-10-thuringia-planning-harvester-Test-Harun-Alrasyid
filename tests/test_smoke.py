"""IRIS-SIG-10 smoke and idempotency tests.

Default suite is fully offline:
    pytest -q

Optional PostGIS integration (destructive on TEST_DATABASE_URL only):
    RUN_DB_TESTS=1 TEST_DATABASE_URL=postgresql://... pytest -q -m integration
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.config import REPO_ROOT, Settings
from src.db import InMemoryRepository, PostgresRepository, split_sql_statements
from src.geocoder import (
    Geocoder,
    MemoryGeocodeCache,
    MockNominatimClient,
    build_geocoder,
    transform_25832_to_wgs84,
    transform_wgs84_to_25832,
)
from src.main import HarvestPipeline, main
from src.models import NormalizedApproval, compute_record_key, parse_approval_date
from src.parser import (
    check_a4_proximity,
    distance_to_a4_corridor_m,
    evaluate_industrial_filter,
    match_industrial_keywords,
    parse_html,
)

FIXTURE = Path(__file__).parent / "fixtures" / "thuringia_bauleitplanung_sample.html"
PAGE_URL = "https://thueringen.de/bauleitplanung"

EXPECTED_KEYS = {
    "BP 041/2024",
    "BP 118/2023",
    "BP 077/2024",
    "BP 009/2024",
}


def load_fixture() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def parsed_rows():
    result = parse_html(load_fixture(), PAGE_URL)
    assert result.table_found is True
    assert len(result.issues) == 0
    return result.rows


def make_settings(**overrides) -> Settings:
    values = {
        "mode": "fixture",
        "fixture_path": FIXTURE,
        "geocoder_mode": "mock",
        "source_url": PAGE_URL,
    }
    values.update(overrides)
    return Settings(**values)


def test_parser_extracts_all_eight_rows_and_absolute_source_urls() -> None:
    rows = parsed_rows()
    assert len(rows) == 8
    by_ref = {row.plan_reference: row for row in rows}
    assert set(by_ref) >= EXPECTED_KEYS

    eisenach = by_ref["BP 041/2024"]
    assert eisenach.municipality == "Eisenach"
    assert eisenach.district == "Wartburgkreis"
    assert eisenach.land_use_category == "GE"
    assert eisenach.approval_date_raw == "14.03.2024"
    assert eisenach.source_url == f"{PAGE_URL}/plan/2024-041"
    assert eisenach.location_query == "Eisenach, Thüringen, Deutschland"
    assert eisenach.raw_payload["cells"]["Aktenzeichen"] == "BP 041/2024"
    assert eisenach.raw_payload["fields"]["plan_reference"] == "BP 041/2024"

    fer = by_ref["BP 118/2023"]
    assert fer.land_use_category == "GI"
    assert "Logistik" in (fer.notes or "")


def test_industrial_keywords_are_explicit_and_boundary_aware() -> None:
    assert match_industrial_keywords("Gewerbegebiet (GE)") == (
        "Gewerbegebiet",
        "GE",
    )
    assert match_industrial_keywords("Industriepark") == ("Industriepark",)
    assert match_industrial_keywords("Logistikzentrum") == ("Logistik",)
    assert match_industrial_keywords("Allgemeines Wohngebiet") == ()
    # "Gemeinde" must not produce a false positive for the short token GE.
    assert match_industrial_keywords("Gemeinde Musterstadt") == ()


def test_industrial_and_a4_filter_accepts_four_and_routes_two_to_spatial_check() -> None:
    rows = parsed_rows()
    by_ref = {row.plan_reference: row for row in rows}

    allowlisted = []
    spatial = []
    rejected_non_industrial = []
    for row in rows:
        decision = evaluate_industrial_filter(row)
        if not decision.is_industrial:
            rejected_non_industrial.append(row.plan_reference)
        elif decision.in_a4_allowlist:
            allowlisted.append(row.plan_reference)
            assert decision.corridor_match_reason.startswith(
                "municipality_allowlist:"
            )
        else:
            spatial.append(row.plan_reference)
            assert decision.requires_spatial_check is True

    assert set(allowlisted) == EXPECTED_KEYS | {"BP 064/2024"}
    assert set(spatial) == {"BP 052/2023", "BP 201/2023"}
    assert rejected_non_industrial == ["BP 031/2024"]
    assert by_ref["BP 031/2024"].municipality == "Jena"

    # Jena is within the 10 km A4 buffer, but the plan is residential and is
    # therefore rejected by the industrial rule first.
    assert by_ref["BP 031/2024"].municipality == "Jena"
    assert distance_to_a4_corridor_m(50.9271, 11.5892) < 10_000

    # Meiningen and Nordhausen are industrial but far outside the corridor.
    assert by_ref["BP 052/2023"].municipality == "Meiningen"
    assert by_ref["BP 201/2023"].municipality == "Nordhausen"
    assert distance_to_a4_corridor_m(50.5679, 10.4153) > 10_000
    assert distance_to_a4_corridor_m(51.5018, 10.7953) > 10_000


def test_spatial_corridor_check_has_measurable_reason() -> None:
    within = check_a4_proximity(50.9833, 10.4667, 10_000)
    assert within.within_buffer is True
    assert "distance_m=" in within.reason
    assert "<=" in within.reason

    outside = check_a4_proximity(50.5679, 10.4153, 10_000)
    assert outside.within_buffer is False
    assert ">" in outside.reason


def test_epsg25832_projection_matches_known_reference_value() -> None:
    x, y = transform_wgs84_to_25832(10.3153, 50.9746)
    assert x == pytest.approx(592342.784, abs=0.05)
    assert y == pytest.approx(5647823.804, abs=0.05)
    assert 500_000 < x < 800_000
    assert 5_500_000 < y < 5_800_000

    lon, lat = transform_25832_to_wgs84(x, y)
    assert lon == pytest.approx(10.3153, abs=1e-6)
    assert lat == pytest.approx(50.9746, abs=1e-6)


def test_mock_geocoder_cache_and_optional_fallback() -> None:
    client = MockNominatimClient()
    cache = MemoryGeocodeCache()
    geocoder = Geocoder(client, cache)

    first = geocoder.geocode("Eisenach, Thüringen, Deutschland")
    assert first.status == "mock"
    assert first.result is not None
    assert first.result.geom_ewkt.startswith("SRID=25832;POINT(")

    second = geocoder.geocode("Eisenach,  Thüringen, Deutschland")
    assert second.status == "cached"
    assert second.result is not None
    assert second.result.lat_wgs84 == pytest.approx(50.9746)
    assert len(client.calls) == 1

    missing = geocoder.geocode("Atlantis, Deutschland")
    assert missing.status == "not_found"
    assert missing.result is None

    fallback_client = MockNominatimClient(fallback_center=(51.0, 10.8))
    fallback_geocoder = Geocoder(fallback_client, MemoryGeocodeCache())
    fallback = fallback_geocoder.geocode("Unbekannter Ort, Thüringen")
    assert fallback.status == "fallback"
    assert fallback.result is not None


def test_validation_rejects_impossible_calendar_date() -> None:
    with pytest.raises(ValueError, match="Kalenderdatum"):
        parse_approval_date("31.02.2024")

    row = next(r for r in parsed_rows() if r.plan_reference == "BP 064/2024")
    with pytest.raises(ValidationError, match="Kalenderdatum"):
        NormalizedApproval(
            record_key=compute_record_key(
                plan_reference=row.plan_reference,
                municipality=row.municipality or "",
                title=row.title or "",
            ),
            plan_reference=row.plan_reference,
            title=row.title or "",
            municipality=row.municipality or "",
            district=row.district,
            land_use_category=row.land_use_category,
            corridor_match_reason="municipality_allowlist:Erfurt",
            approval_status=row.approval_status,
            approval_date=row.approval_date_raw,
            source_url=row.source_url,
            location_query=row.location_query or "",
            geocode_status="mock",
        )


def test_record_key_is_deterministic_and_natural_key_sensitive() -> None:
    key_a = compute_record_key(
        plan_reference="BP 041/2024",
        municipality="Eisenach",
        title="Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“",
    )
    key_b = compute_record_key(
        plan_reference="  bp   041/2024 ",
        municipality="EISENACH",
        title="Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“",
    )
    key_c = compute_record_key(
        plan_reference="BP 041/2024",
        municipality="Gotha",
        title="Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“",
    )
    assert key_a == key_b
    assert key_a != key_c
    assert len(key_a) == 64


def test_pipeline_is_idempotent_across_two_consecutive_runs() -> None:
    settings = make_settings()
    repository = InMemoryRepository()
    geocoder = build_geocoder(settings, cache=repository)
    pipeline = HarvestPipeline(settings, repository, geocoder)

    first = pipeline.run()
    assert first.status == "partial"
    assert first.records_fetched == 8
    assert first.records_filtered == 3
    assert first.records_accepted == 4
    assert first.records_inserted == 4
    assert first.records_updated == 0
    assert first.records_rejected == 1
    assert len(repository.approvals) == 4
    assert len(repository.errors) == 1
    assert first.errors[0].stage == "validate"
    assert first.errors[0].record_ref == "plan-2024-064"
    assert sum(1 for r in first.records if r.upsert == "inserted") == 4

    keys_after_first = set(repository.approvals)
    second = pipeline.run()
    assert second.status == "partial"
    assert second.records_fetched == 8
    assert second.records_filtered == 3
    assert second.records_accepted == 4
    assert second.records_inserted == 0
    assert second.records_updated == 4
    assert second.records_rejected == 1
    assert set(repository.approvals) == keys_after_first
    assert len(repository.approvals) == 4
    assert len(repository.errors) == 2
    assert all(r.upsert == "updated" for r in second.records)
    assert all(
        r.geocode_status == "cached" for r in repository.approvals.values()
    )

    # The four expected industrial A4 approvals are present; the residential
    # Jena plan, the non-A4 Meiningen/Nordhausen plans and the invalid Erfurt
    # date are absent from the approvals table.
    municipalities = {a.municipality for a in repository.approvals.values()}
    assert municipalities == {"Eisenach", "Hörselberg-Hainich", "Gotha", "Nohra"}


def test_cli_dry_run_writes_evidence_json_without_database(tmp_path: Path) -> None:
    destination = tmp_path / "dry_run.json"
    exit_code = main(
        [
            "--mode",
            "fixture",
            "--dry-run",
            "--output-json",
            str(destination),
            "--log-level",
            "ERROR",
        ]
    )
    assert exit_code == 0
    payload = json.loads(destination.read_text(encoding="utf-8"))
    assert payload["task_id"] == "IRIS-SIG-10"
    assert payload["dry_run"] is True
    assert payload["status"] == "dry_run"
    assert payload["records_fetched"] == 8
    assert payload["records_filtered"] == 3
    assert payload["records_accepted"] == 4
    assert payload["records_inserted"] == 0
    assert payload["records_rejected"] == 1
    assert len(payload["records"]) == 4


def test_sql_splitter_handles_dollar_quotes_and_migration_shape() -> None:
    sql = (REPO_ROOT / "sql" / "001_init_iris_staging.sql").read_text(
        encoding="utf-8"
    )
    statements = split_sql_statements(sql)
    assert len(statements) >= 12
    joined = "\n".join(statements)
    for table in (
        "harvest_runs",
        "thuringia_industrial_approvals",
        "geocode_cache",
        "harvest_errors",
    ):
        assert f"CREATE TABLE IF NOT EXISTS iris_staging.{table}" in joined
    assert "CREATE OR REPLACE FUNCTION iris_staging.set_updated_at()" in joined
    assert "USING GIST (geom)" in joined
    assert "ON CONFLICT (record_key) DO UPDATE" in (
        REPO_ROOT / "src" / "db.py"
    ).read_text(encoding="utf-8")

    assert len(split_sql_statements("SELECT ';'; SELECT $$;$$;")) == 2


@pytest.mark.integration
def test_postgres_upsert_is_idempotent_when_test_database_is_available() -> None:
    dsn = os.getenv("TEST_DATABASE_URL")
    if os.getenv("RUN_DB_TESTS") != "1" or not dsn:
        pytest.skip("Set RUN_DB_TESTS=1 and TEST_DATABASE_URL to run PostGIS tests")

    repository = PostgresRepository(dsn)
    repository.apply_migrations(REPO_ROOT / "sql" / "001_init_iris_staging.sql")
    with repository._conn.transaction():  # test-only reset
        repository._conn.execute(
            """
            TRUNCATE TABLE
                iris_staging.harvest_errors,
                iris_staging.thuringia_industrial_approvals,
                iris_staging.geocode_cache,
                iris_staging.harvest_runs
            RESTART IDENTITY CASCADE
            """
        )

    settings = make_settings(database_url=dsn)
    geocoder = build_geocoder(settings, cache=repository)
    pipeline = HarvestPipeline(settings, repository, geocoder)
    try:
        first = pipeline.run()
        second = pipeline.run()
        assert first.records_inserted == 4
        assert second.records_inserted == 0
        assert second.records_updated == 4

        row = repository._conn.execute(
            """
            SELECT count(*) AS rows,
                   count(DISTINCT record_key) AS keys,
                   count(*) FILTER (
                       WHERE geom IS NOT NULL AND ST_SRID(geom) = 25832
                   ) AS srid_ok
              FROM iris_staging.thuringia_industrial_approvals
            """
        ).fetchone()
        assert row["rows"] == 4
        assert row["keys"] == 4
        assert row["srid_ok"] == 4

        errors = repository._conn.execute(
            "SELECT count(*) AS n FROM iris_staging.harvest_errors"
        ).fetchone()
        assert errors["n"] == 2
    finally:
        geocoder.close()
        repository.close()
