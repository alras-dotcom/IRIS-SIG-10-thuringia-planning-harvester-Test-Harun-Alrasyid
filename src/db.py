"""Database access. Every SQL write is schema-qualified with iris_staging.

The idempotent upsert uses the deterministic ``record_key`` unique constraint:
``INSERT ... ON CONFLICT (record_key) DO UPDATE``. PostgreSQL exposes
``xmax = 0`` in RETURNING for a fresh INSERT, which lets the harvester
distinguish inserted from updated rows without a race-prone pre-check.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import psycopg
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import Settings
from .geocoder import transform_wgs84_to_25832
from .models import (
    GeocodeResult,
    HarvestErrorSummary,
    NormalizedApproval,
    RecordSummary,
    UpsertOutcome,
)

logger = logging.getLogger(__name__)

APPROVALS_TABLE = "iris_staging.thuringia_industrial_approvals"
RUNS_TABLE = "iris_staging.harvest_runs"
ERRORS_TABLE = "iris_staging.harvest_errors"
CACHE_TABLE = "iris_staging.geocode_cache"


def split_sql_statements(sql: str) -> list[str]:
    """Split a PostgreSQL script on top-level semicolons.

    Handles single/double quotes, dollar-quoted function bodies ($$ ... $$),
    line comments and block comments. This avoids a psql dependency in the
    container while still allowing one migration file with many statements.
    """
    statements: list[str] = []
    buffer: list[str] = []
    index = 0
    length = len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    dollar_tag: str | None = None

    while index < length:
        char = sql[index]
        nxt = sql[index + 1] if index + 1 < length else ""

        if in_line_comment:
            buffer.append(char)
            if char == "\n":
                in_line_comment = False
            index += 1
            continue

        if in_block_comment:
            buffer.append(char)
            if char == "*" and nxt == "/":
                buffer.append(nxt)
                in_block_comment = False
                index += 2
            else:
                index += 1
            continue

        if dollar_tag is not None:
            if sql.startswith(dollar_tag, index):
                buffer.append(dollar_tag)
                index += len(dollar_tag)
                dollar_tag = None
            else:
                buffer.append(char)
                index += 1
            continue

        if in_single:
            buffer.append(char)
            if char == "'" and nxt == "'":
                buffer.append(nxt)
                index += 2
                continue
            if char == "'":
                in_single = False
            index += 1
            continue

        if in_double:
            buffer.append(char)
            if char == '"' and nxt == '"':
                buffer.append(nxt)
                index += 2
                continue
            if char == '"':
                in_double = False
            index += 1
            continue

        if char == "-" and nxt == "-":
            buffer.append(char)
            buffer.append(nxt)
            in_line_comment = True
            index += 2
            continue

        if char == "/" and nxt == "*":
            buffer.append(char)
            buffer.append(nxt)
            in_block_comment = True
            index += 2
            continue

        if char == "'":
            in_single = True
            buffer.append(char)
            index += 1
            continue

        if char == '"':
            in_double = True
            buffer.append(char)
            index += 1
            continue

        if char == "$":
            # Find a dollar quote tag such as $$ or $body$.
            end = sql.find("$", index + 1)
            if end != -1:
                candidate = sql[index : end + 1]
                if candidate.count("$") == 2 and all(
                    part.isidentifier() or part == ""
                    for part in candidate[1:-1].split("_")
                ):
                    dollar_tag = candidate
                    buffer.append(candidate)
                    index = end + 1
                    continue

        if char == ";":
            statement = "".join(buffer).strip()
            if statement and not _is_only_comments(statement):
                statements.append(statement)
            buffer = []
            index += 1
            continue

        buffer.append(char)
        index += 1

    trailing = "".join(buffer).strip()
    if trailing and not _is_only_comments(trailing):
        statements.append(trailing)
    return statements


def _is_only_comments(statement: str) -> bool:
    for line in statement.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("--"):
            return False
    return True


class RepositoryProtocol(Protocol):
    def start_run(self, run_id: str, task_id: str, source_url: str) -> None: ...

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        records_fetched: int,
        records_filtered: int,
        records_inserted: int,
        records_updated: int,
        records_rejected: int,
    ) -> None: ...

    def upsert_approval(
        self, approval: NormalizedApproval, run_id: str
    ) -> UpsertOutcome: ...

    def record_error(
        self,
        run_id: str,
        stage: str,
        record_ref: str | None,
        error_message: str,
        raw_snippet: dict[str, Any],
    ) -> None: ...

    def get(self, query_text: str) -> GeocodeResult | None: ...

    def put(self, result: GeocodeResult) -> None: ...

    def close(self) -> None: ...


class PostgresRepository:
    """Thin repository around psycopg 3. Autocommit is intentional: each
    record is an independent idempotent unit, and an error row must survive
    a failed record without a long-lived transaction.
    """

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self._conn: Connection = psycopg.connect(
            database_url, autocommit=True, row_factory=dict_row
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> PostgresRepository:
        return cls(settings.database_url)

    def close(self) -> None:
        self._conn.close()

    def apply_migrations(self, sql_path: Path) -> int:
        sql = sql_path.read_text(encoding="utf-8")
        statements = split_sql_statements(sql)
        for statement in statements:
            self._conn.execute(statement)
        logger.info(
            "Applied database migration",
            extra={"stage": "db", "record_ref": str(sql_path)},
        )
        return len(statements)

    def start_run(self, run_id: str, task_id: str, source_url: str) -> None:
        self._conn.execute(
            f"""
            INSERT INTO {RUNS_TABLE} (run_id, task_id, source_url, started_at, status)
            VALUES (%s, %s, %s, now(), 'running')
            """,
            (run_id, task_id, source_url),
        )

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        records_fetched: int,
        records_filtered: int,
        records_inserted: int,
        records_updated: int,
        records_rejected: int,
    ) -> None:
        self._conn.execute(
            f"""
            UPDATE {RUNS_TABLE}
               SET finished_at = now(),
                   status = %s,
                   records_fetched = %s,
                   records_filtered = %s,
                   records_inserted = %s,
                   records_updated = %s,
                   records_rejected = %s
             WHERE run_id = %s
            """,
            (
                status,
                records_fetched,
                records_filtered,
                records_inserted,
                records_updated,
                records_rejected,
                run_id,
            ),
        )

    def upsert_approval(
        self, approval: NormalizedApproval, run_id: str
    ) -> UpsertOutcome:
        x: float | None = None
        y: float | None = None
        if approval.geom_25832 is not None:
            x, y = approval.geom_25832

        row = self._conn.execute(
            f"""
            INSERT INTO {APPROVALS_TABLE} AS t (
                record_key, last_run_id, plan_reference, title, municipality,
                district, land_use_category, corridor_match_reason,
                approval_status, approval_date, source_url, location_query,
                geom, geocode_status, raw_payload
            )
            VALUES (
                %(record_key)s, %(last_run_id)s, %(plan_reference)s, %(title)s,
                %(municipality)s, %(district)s, %(land_use_category)s,
                %(corridor_match_reason)s, %(approval_status)s,
                %(approval_date)s, %(source_url)s, %(location_query)s,
                CASE
                    WHEN %(x)s IS NULL THEN NULL
                    ELSE ST_SetSRID(ST_MakePoint(%(x)s, %(y)s), 25832)
                END,
                %(geocode_status)s, %(raw_payload)s
            )
            ON CONFLICT (record_key) DO UPDATE
               SET last_run_id = EXCLUDED.last_run_id,
                   plan_reference = EXCLUDED.plan_reference,
                   title = EXCLUDED.title,
                   municipality = EXCLUDED.municipality,
                   district = EXCLUDED.district,
                   land_use_category = EXCLUDED.land_use_category,
                   corridor_match_reason = EXCLUDED.corridor_match_reason,
                   approval_status = EXCLUDED.approval_status,
                   approval_date = EXCLUDED.approval_date,
                   source_url = EXCLUDED.source_url,
                   location_query = EXCLUDED.location_query,
                   geom = COALESCE(EXCLUDED.geom, t.geom),
                   geocode_status = CASE
                       WHEN EXCLUDED.geom IS NULL AND t.geom IS NOT NULL
                       THEN t.geocode_status
                       ELSE EXCLUDED.geocode_status
                   END,
                   raw_payload = EXCLUDED.raw_payload,
                   updated_at = now()
            RETURNING (xmax = 0) AS was_inserted
            """,
            {
                "record_key": approval.record_key,
                "last_run_id": run_id,
                "plan_reference": approval.plan_reference,
                "title": approval.title,
                "municipality": approval.municipality,
                "district": approval.district,
                "land_use_category": approval.land_use_category,
                "corridor_match_reason": approval.corridor_match_reason,
                "approval_status": approval.approval_status,
                "approval_date": approval.approval_date,
                "source_url": approval.source_url,
                "location_query": approval.location_query,
                "x": x,
                "y": y,
                "geocode_status": approval.geocode_status,
                "raw_payload": Jsonb(approval.raw_payload),
            },
        ).fetchone()
        inserted = bool(row and row["was_inserted"])
        return UpsertOutcome(inserted=inserted, record_key=approval.record_key)

    def record_error(
        self,
        run_id: str,
        stage: str,
        record_ref: str | None,
        error_message: str,
        raw_snippet: dict[str, Any],
    ) -> None:
        try:
            self._conn.execute(
                f"""
                INSERT INTO {ERRORS_TABLE}
                    (run_id, stage, record_ref, error_message, raw_snippet)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    run_id,
                    stage,
                    record_ref,
                    error_message[:4000],
                    Jsonb(raw_snippet),
                ),
            )
        except Exception:
            # Never mask the original batch failure with an error-log failure.
            logger.exception(
                "Failed to persist harvest error",
                extra={"stage": "db", "record_ref": record_ref},
            )

    # ------------------------------------------------------------------
    # Geocode cache protocol
    # ------------------------------------------------------------------
    def get(self, query_text: str) -> GeocodeResult | None:
        row = self._conn.execute(
            f"""
            SELECT query_text, lat_wgs84, lon_wgs84, display_name
              FROM {CACHE_TABLE}
             WHERE query_text = %s
            """,
            (query_text,),
        ).fetchone()
        if not row:
            return None
        x, y = transform_wgs84_to_25832(
            float(row["lon_wgs84"]), float(row["lat_wgs84"])
        )
        return GeocodeResult(
            query_text=row["query_text"],
            lat_wgs84=float(row["lat_wgs84"]),
            lon_wgs84=float(row["lon_wgs84"]),
            geom_25832=(x, y),
            display_name=row["display_name"] or "",
            source="iris_staging.geocode_cache",
            geocode_status="cached",
        )

    def put(self, result: GeocodeResult) -> None:
        self._conn.execute(
            f"""
            INSERT INTO {CACHE_TABLE}
                (query_text, lat_wgs84, lon_wgs84, geom_25832, display_name, cached_at)
            VALUES (
                %s, %s, %s,
                ST_Transform(
                    ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                    25832
                ),
                %s, now()
            )
            ON CONFLICT (query_text) DO UPDATE
               SET lat_wgs84 = EXCLUDED.lat_wgs84,
                   lon_wgs84 = EXCLUDED.lon_wgs84,
                   geom_25832 = EXCLUDED.geom_25832,
                   display_name = EXCLUDED.display_name,
                   cached_at = now()
            """,
            (
                result.query_text,
                result.lat_wgs84,
                result.lon_wgs84,
                result.lon_wgs84,
                result.lat_wgs84,
                result.display_name,
            ),
        )


class InMemoryRepository:
    """Offline repository used by pytest and optional --dry-run simulations.

    It mirrors the unique-record-key semantics of the PostGIS upsert, so the
    same pipeline can prove idempotency without a database. It is never used
    for live persistence.
    """

    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.approvals: dict[str, NormalizedApproval] = {}
        self.errors: list[HarvestErrorSummary] = []
        self.cache: dict[str, GeocodeResult] = {}

    def start_run(self, run_id: str, task_id: str, source_url: str) -> None:
        self.runs[run_id] = {
            "task_id": task_id,
            "source_url": source_url,
            "started_at": datetime.now(UTC),
            "status": "running",
        }

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        records_fetched: int,
        records_filtered: int,
        records_inserted: int,
        records_updated: int,
        records_rejected: int,
    ) -> None:
        if run_id in self.runs:
            self.runs[run_id].update(
                {
                    "finished_at": datetime.now(UTC),
                    "status": status,
                    "records_fetched": records_fetched,
                    "records_filtered": records_filtered,
                    "records_inserted": records_inserted,
                    "records_updated": records_updated,
                    "records_rejected": records_rejected,
                }
            )

    def upsert_approval(
        self, approval: NormalizedApproval, run_id: str
    ) -> UpsertOutcome:
        was_present = approval.record_key in self.approvals
        self.approvals[approval.record_key] = approval
        return UpsertOutcome(
            inserted=not was_present, record_key=approval.record_key
        )

    def record_error(
        self,
        run_id: str,
        stage: str,
        record_ref: str | None,
        error_message: str,
        raw_snippet: dict[str, Any],
    ) -> None:
        self.errors.append(
            HarvestErrorSummary(
                stage=stage,
                record_ref=record_ref,
                error_message=error_message,
            )
        )

    def get(self, query_text: str) -> GeocodeResult | None:
        return self.cache.get(query_text)

    def put(self, result: GeocodeResult) -> None:
        self.cache[result.query_text] = result

    def close(self) -> None:
        return None


def approval_to_summary(
    approval: NormalizedApproval,
    upsert: str | None = None,
) -> RecordSummary:
    return RecordSummary(
        record_key=approval.record_key,
        plan_reference=approval.plan_reference,
        title=approval.title,
        municipality=approval.municipality,
        district=approval.district,
        land_use_category=approval.land_use_category,
        corridor_match_reason=approval.corridor_match_reason,
        approval_status=approval.approval_status,
        approval_date=approval.approval_date,
        geocode_status=approval.geocode_status,
        geom_ewkt=approval.geom_ewkt,
        upsert=upsert,  # type: ignore[arg-type]
    )
