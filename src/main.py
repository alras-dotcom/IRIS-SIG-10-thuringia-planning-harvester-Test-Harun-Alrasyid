"""IRIS-SIG-10 CLI and harvest pipeline.

Usage:
    python -m src.main --mode fixture --dry-run --output-json evidence/dry.json
    python -m src.main --init-db --mode fixture --output-json evidence/run1.json
    python -m src.main --mode live --geocoder nominatim

Exit codes:
    0  run finished as success, partial (expected quarantined rows), or dry_run
    1  run finished as failed
    2  configuration/database/bootstrap failure
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
from pydantic import ValidationError
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import REPO_ROOT, Settings, configure_logging, load_settings
from .db import (
    InMemoryRepository,
    PostgresRepository,
    RepositoryProtocol,
    approval_to_summary,
)
from .geocoder import Geocoder, build_geocoder
from .models import (
    HarvestErrorSummary,
    HarvestFailure,
    HarvestSummary,
    NoPlanRowsError,
    NormalizedApproval,
    RawPlanEntry,
    SourceAccessBlockedError,
    SourceFetchError,
    compute_record_key,
)
from .parser import (
    check_a4_proximity,
    evaluate_industrial_filter,
    parse_html,
)

logger = logging.getLogger(__name__)


class ContextLogger(logging.LoggerAdapter):
    """Merge run context with per-call structured fields.

    Python's stock LoggerAdapter replaces (rather than merges) per-call
    ``extra`` in 3.12, which silently drops stage/record_ref fields. This
    adapter keeps both.
    """

    def process(self, msg: Any, kwargs: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        extra = dict(self.extra or {})
        extra.update(kwargs.get("extra") or {})
        kwargs["extra"] = extra
        return msg, kwargs


@dataclass(frozen=True)
class FetchResult:
    html: str
    page_url: str
    http_status: int | None = None
    final_url: str | None = None


@dataclass
class RunStats:
    fetched: int = 0
    filtered: int = 0
    accepted: int = 0
    inserted: int = 0
    updated: int = 0
    rejected: int = 0


def _read_fixture(path: Path) -> str:
    if not path.is_file():
        raise SourceFetchError(f"Fixture not found: {path}")
    return path.read_text(encoding="utf-8-sig")


def _looks_like_bot_challenge(html: str) -> bool:
    probe = html.casefold()
    return (
        "link11" in probe
        or "cf-challenge" in probe
        or ("captcha" in probe and "sicherheits" in probe)
    )


def fetch_html(settings: Settings) -> FetchResult:
    """Fetch the documented HTML source with timeout, retries and clear
    diagnostics for bot-protection pages."""
    if settings.mode == "fixture":
        html = _read_fixture(settings.fixture_file)
        logger.info(
            "Loaded fixture",
            extra={"stage": "fetch", "record_ref": str(settings.fixture_file)},
        )
        return FetchResult(html=html, page_url=settings.source_url)

    retry = Retry(
        total=settings.http_retries,
        connect=settings.http_retries,
        read=settings.http_retries,
        status=settings.http_retries,
        backoff_factor=settings.http_backoff_seconds,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    session.headers.update(
        {
            "User-Agent": settings.http_user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            "Accept-Language": "de-DE,de;q=0.9,en;q=0.5",
        }
    )
    try:
        response = session.get(
            settings.source_url,
            timeout=settings.http_timeout_seconds,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        raise SourceFetchError(
            f"Live fetch failed for {settings.source_url}: {exc}"
        ) from exc

    if "charset" not in response.headers.get("Content-Type", "").lower():
        response.encoding = "utf-8"
    html = response.text

    if _looks_like_bot_challenge(html):
        raise SourceAccessBlockedError(
            "Source returned a bot-protection/CAPTCHA page "
            f"(HTTP {response.status_code}, final URL {response.url}). "
            "Use --mode fixture or switch to an officially licensed data feed."
        )
    if response.status_code >= 400:
        raise SourceFetchError(
            f"Source returned HTTP {response.status_code} for {response.url}"
        )
    content_type = response.headers.get("Content-Type", "").lower()
    if content_type and not any(
        marker in content_type for marker in ("text/html", "application/xhtml+xml")
    ):
        raise SourceFetchError(
            f"Source returned non-HTML content type {content_type!r}; "
            "Blueprint B expects HTML."
        )
    if response.url != settings.source_url:
        logger.warning(
            "Source redirected",
            extra={
                "stage": "fetch",
                "source_url": response.url,
                "http_status": response.status_code,
            },
        )
    return FetchResult(
        html=html,
        page_url=response.url,
        http_status=response.status_code,
        final_url=response.url,
    )


class HarvestPipeline:
    """Filter -> geocode -> validate -> idempotent upsert orchestration."""

    def __init__(
        self,
        settings: Settings,
        repository: RepositoryProtocol,
        geocoder: Geocoder,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.geocoder = geocoder

    # ------------------------------------------------------------------
    # Error helpers
    # ------------------------------------------------------------------
    def _record_error(
        self,
        *,
        run_id: str,
        dry_run: bool,
        stage: str,
        record_ref: str | None,
        message: str,
        raw_snippet: dict[str, Any],
        errors: list[HarvestErrorSummary],
    ) -> None:
        errors.append(
            HarvestErrorSummary(
                stage=stage,
                record_ref=record_ref,
                error_message=message,
            )
        )
        if not dry_run:
            self.repository.record_error(
                run_id, stage, record_ref, message, raw_snippet
            )

    @staticmethod
    def _validation_message(exc: ValidationError) -> str:
        parts: list[str] = []
        for item in exc.errors(include_url=False):
            location = ".".join(str(part) for part in item.get("loc", ()))
            message = item.get("msg", "validation error")
            parts.append(f"{location}: {message}" if location else message)
        return "; ".join(parts)

    @staticmethod
    def _validation_snippet(
        entry: RawPlanEntry, exc: ValidationError
    ) -> dict[str, Any]:
        try:
            validation_errors = json.loads(exc.json(include_url=False))
        except (TypeError, ValueError):
            validation_errors = [{"msg": str(exc)}]
        return {
            "row_ref": entry.row_ref,
            "source_url": entry.source_url,
            "fields": entry.raw_payload.get("fields", {}),
            "validation_errors": validation_errors,
        }

    # ------------------------------------------------------------------
    # Per-record processing
    # ------------------------------------------------------------------
    def _process_entry(
        self,
        *,
        entry: RawPlanEntry,
        run_id: str,
        dry_run: bool,
        stats: RunStats,
        errors: list[HarvestErrorSummary],
        records: list[Any],
        log: ContextLogger,
    ) -> None:
        decision = evaluate_industrial_filter(
            entry, self.settings.a4_municipalities
        )
        if not decision.is_industrial:
            stats.filtered += 1
            log.info(
                "Filtered: no industrial keyword",
                extra={
                    "stage": "filter",
                    "record_ref": entry.row_ref,
                    "municipality": entry.municipality,
                },
            )
            return

        geocode_outcome = None
        if decision.requires_spatial_check:
            geocode_outcome = self.geocoder.geocode(entry.location_query or entry.municipality)
            if geocode_outcome.result is None:
                stats.filtered += 1
                log.info(
                    "Filtered: A4 spatial check unavailable / geocode failed",
                    extra={
                        "stage": "filter",
                        "record_ref": entry.row_ref,
                        "municipality": entry.municipality,
                        "geocode_status": geocode_outcome.status,
                    },
                )
                return
            proximity = check_a4_proximity(
                geocode_outcome.result.lat_wgs84,
                geocode_outcome.result.lon_wgs84,
                self.settings.corridor_buffer_meters,
                self.settings.a4_corridor_coords,
            )
            if not proximity.within_buffer:
                stats.filtered += 1
                log.info(
                    "Filtered: outside A4 corridor buffer",
                    extra={
                        "stage": "filter",
                        "record_ref": entry.row_ref,
                        "municipality": entry.municipality,
                        "geocode_status": geocode_outcome.status,
                    },
                )
                return
            corridor_match_reason = proximity.reason
        else:
            corridor_match_reason = decision.corridor_match_reason or "unknown"
            # Even allowlisted rows receive a geometry when the geocoder is
            # available. A geocoder outage must not discard a valid plan.
            geocode_outcome = self.geocoder.geocode(entry.location_query or entry.municipality)

        geo_result = geocode_outcome.result if geocode_outcome else None
        geocode_status = geocode_outcome.status if geocode_outcome else "disabled"

        raw_payload = dict(entry.raw_payload)
        raw_payload["filter"] = {
            "industrial_keywords": list(decision.matched_keywords),
            "municipality_allowlist": decision.in_a4_allowlist,
            "corridor_match_reason": corridor_match_reason,
            "geocode_status": geocode_status,
        }

        try:
            approval = NormalizedApproval(
                record_key=compute_record_key(
                    plan_reference=entry.plan_reference,
                    municipality=entry.municipality,
                    title=entry.title or "",
                ),
                plan_reference=entry.plan_reference,
                title=entry.title or "",
                municipality=entry.municipality or "",
                district=entry.district,
                land_use_category=entry.land_use_category,
                corridor_match_reason=corridor_match_reason,
                approval_status=entry.approval_status,
                approval_date=entry.approval_date_raw,
                source_url=entry.source_url,
                location_query=entry.location_query or entry.municipality or "",
                geom_25832=geo_result.geom_25832 if geo_result else None,
                lat_wgs84=geo_result.lat_wgs84 if geo_result else None,
                lon_wgs84=geo_result.lon_wgs84 if geo_result else None,
                geocode_status=geocode_status,
                raw_payload=raw_payload,
            )
        except ValidationError as exc:
            stats.rejected += 1
            message = self._validation_message(exc)
            self._record_error(
                run_id=run_id,
                dry_run=dry_run,
                stage="validate",
                record_ref=entry.row_ref,
                message=message,
                raw_snippet=self._validation_snippet(entry, exc),
                errors=errors,
            )
            log.warning(
                "Rejected invalid record",
                extra={
                    "stage": "validate",
                    "record_ref": entry.row_ref,
                    "municipality": entry.municipality,
                },
            )
            return

        if dry_run:
            stats.accepted += 1
            records.append(approval_to_summary(approval))
            return

        try:
            outcome = self.repository.upsert_approval(approval, run_id)
        except Exception as exc:
            stats.rejected += 1
            self._record_error(
                run_id=run_id,
                dry_run=dry_run,
                stage="db",
                record_ref=entry.row_ref,
                message=f"Idempotent upsert failed: {exc}",
                raw_snippet={
                    "row_ref": entry.row_ref,
                    "record_key": approval.record_key,
                    "source_url": entry.source_url,
                },
                errors=errors,
            )
            log.exception(
                "Database upsert failed",
                extra={"stage": "db", "record_ref": entry.row_ref},
            )
            return

        stats.accepted += 1
        if outcome.inserted:
            stats.inserted += 1
        else:
            stats.updated += 1
        records.append(
            approval_to_summary(
                approval, "inserted" if outcome.inserted else "updated"
            )
        )
        log.info(
            "Persisted record",
            extra={
                "stage": "db",
                "record_ref": entry.row_ref,
                "record_key": approval.record_key,
                "municipality": approval.municipality,
                "geocode_status": geocode_status,
            },
        )

    # ------------------------------------------------------------------
    # Run orchestration
    # ------------------------------------------------------------------
    def run(self, *, dry_run: bool = False) -> HarvestSummary:
        started_at = datetime.now(UTC)
        started_monotonic = time.monotonic()
        run_id = str(uuid.uuid4())
        log = ContextLogger(
            logger,
            {
                "run_id": run_id,
                "task_id": self.settings.task_id,
                "mode": self.settings.mode,
            },
        )
        stats = RunStats()
        errors: list[HarvestErrorSummary] = []
        records: list[Any] = []
        status: str = "failed"

        log.info(
            "Harvest started",
            extra={
                "event": "harvest_started",
                "source_url": self.settings.source_url,
            },
        )
        if not dry_run:
            self.repository.start_run(
                run_id, self.settings.task_id, self.settings.source_url
            )

        try:
            fetch_result = fetch_html(self.settings)
            parsed = parse_html(fetch_result.html, fetch_result.page_url)
            stats.fetched = len(parsed.rows) + len(parsed.issues)

            if not parsed.table_found:
                raise NoPlanRowsError(
                    "No Bauleitplanung table or plan card container was found. "
                    "The live portal may have changed its markup, redirected to "
                    "another official portal, or returned a consent page."
                )
            if not parsed.rows and not parsed.issues:
                raise NoPlanRowsError(
                    "The HTML container was found but contained zero plan rows."
                )

            for issue in parsed.issues:
                stats.rejected += 1
                self._record_error(
                    run_id=run_id,
                    dry_run=dry_run,
                    stage="parse",
                    record_ref=issue.row_ref,
                    message=issue.message,
                    raw_snippet=issue.raw_snippet,
                    errors=errors,
                )

            log.info(
                "Parsed source",
                extra={
                    "stage": "parse",
                    "records_fetched": stats.fetched,
                    "records_rejected": stats.rejected,
                    "http_status": fetch_result.http_status,
                },
            )

            for entry in parsed.rows:
                try:
                    self._process_entry(
                        entry=entry,
                        run_id=run_id,
                        dry_run=dry_run,
                        stats=stats,
                        errors=errors,
                        records=records,
                        log=log,
                    )
                except Exception as exc:  # one bad row must not kill the batch
                    stats.rejected += 1
                    self._record_error(
                        run_id=run_id,
                        dry_run=dry_run,
                        stage="process",
                        record_ref=entry.row_ref,
                        message=f"Unhandled row error: {exc}",
                        raw_snippet={"row_ref": entry.row_ref},
                        errors=errors,
                    )
                    log.exception(
                        "Unhandled row error",
                        extra={"stage": "process", "record_ref": entry.row_ref},
                    )

            if dry_run:
                status = "dry_run"
            elif stats.rejected and stats.accepted:
                status = "partial"
            elif stats.rejected and not stats.accepted:
                status = "failed"
            else:
                status = "success"
        except HarvestFailure as exc:
            status = "failed"
            stage = "fetch"
            if isinstance(exc, NoPlanRowsError):
                stage = "parse"
            self._record_error(
                run_id=run_id,
                dry_run=dry_run,
                stage=stage,
                record_ref=None,
                message=str(exc),
                raw_snippet={
                    "source_url": self.settings.source_url,
                    "mode": self.settings.mode,
                },
                errors=errors,
            )
            log.error(
                "Harvest failed",
                extra={"event": "harvest_failed", "stage": stage},
            )
        except Exception as exc:
            status = "failed"
            self._record_error(
                run_id=run_id,
                dry_run=dry_run,
                stage="pipeline",
                record_ref=None,
                message=f"Unexpected pipeline error: {exc}",
                raw_snippet={"source_url": self.settings.source_url},
                errors=errors,
            )
            log.exception(
                "Unexpected pipeline failure",
                extra={"event": "harvest_failed", "stage": "pipeline"},
            )

        finished_at = datetime.now(UTC)
        duration_ms = int((time.monotonic() - started_monotonic) * 1000)

        if not dry_run:
            try:
                self.repository.finish_run(
                    run_id,
                    status=status,
                    records_fetched=stats.fetched,
                    records_filtered=stats.filtered,
                    records_inserted=stats.inserted,
                    records_updated=stats.updated,
                    records_rejected=stats.rejected,
                )
            except Exception:
                log.exception(
                    "Failed to finalize harvest run",
                    extra={"stage": "db"},
                )

        summary = HarvestSummary(
            task_id=self.settings.task_id,
            run_id=run_id,
            mode=self.settings.mode,
            source_url=self.settings.source_url,
            fixture_path=(
                str(self.settings.fixture_file)
                if self.settings.mode == "fixture"
                else None
            ),
            dry_run=dry_run,
            status=status,  # type: ignore[arg-type]
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            records_fetched=stats.fetched,
            records_filtered=stats.filtered,
            records_accepted=stats.accepted,
            records_inserted=stats.inserted,
            records_updated=stats.updated,
            records_rejected=stats.rejected,
            geocoder_mode=self.settings.effective_geocoder_mode,
            errors=errors,
            records=records,
        )
        log.info(
            "Harvest finished",
            extra={
                "event": "harvest_finished",
                "duration_ms": duration_ms,
                "records_fetched": stats.fetched,
                "records_filtered": stats.filtered,
                "records_inserted": stats.inserted,
                "records_updated": stats.updated,
                "records_rejected": stats.rejected,
            },
        )
        return summary


def write_output_json(summary: HarvestSummary, destination: str) -> None:
    """Atomically write the evidence JSON, or print it for destination '-' ."""
    payload = json.dumps(
        summary.model_dump(mode="json"),
        ensure_ascii=False,
        indent=2,
        sort_keys=False,
    )
    if destination == "-":
        sys.stdout.write(payload + "\n")
        return
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(payload + "\n", encoding="utf-8")
    temporary.replace(path)


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iris-sig-10",
        description=(
            "IRIS-SIG-10 Thuringia Citizen Portal Planning Harvester "
            "(Blueprint B: HTML parsing)."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("fixture", "live"),
        help="fixture (offline HTML) or live (HTTP fetch). Default: env MODE or fixture.",
    )
    parser.add_argument(
        "--fixture",
        type=Path,
        help="Path to an offline HTML fixture (relative to repository root).",
    )
    parser.add_argument(
        "--source-url",
        help="Override SOURCE_URL for this run.",
    )
    parser.add_argument(
        "--database-url",
        help="Override DATABASE_URL for this run.",
    )
    parser.add_argument(
        "--geocoder",
        choices=("auto", "mock", "nominatim"),
        help="Geocoder implementation. auto=mock in fixture mode, nominatim in live mode.",
    )
    parser.add_argument(
        "--buffer-meters",
        type=float,
        help="Override the A4 corridor buffer in metres (default 10000).",
    )
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="Apply sql/001_init_iris_staging.sql, then continue with the harvest.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse, filter, geocode and validate, but write nothing to PostgreSQL.",
    )
    parser.add_argument(
        "--output-json",
        metavar="PATH",
        help="Write the HarvestSummary evidence JSON to PATH ('-' = stdout).",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Structured log level. Default: env LOG_LEVEL or INFO.",
    )
    return parser


def _settings_from_args(args: argparse.Namespace) -> Settings:
    overrides: dict[str, Any] = {}
    for attr, key in (
        ("mode", "mode"),
        ("fixture", "fixture_path"),
        ("source_url", "source_url"),
        ("database_url", "database_url"),
        ("geocoder", "geocoder_mode"),
        ("buffer_meters", "corridor_buffer_meters"),
        ("log_level", "log_level"),
    ):
        value = getattr(args, attr)
        if value is not None:
            overrides[key] = value
    return load_settings(**overrides)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    try:
        settings = _settings_from_args(args)
    except Exception as exc:  # noqa: BLE001 - argparse boundary
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    configure_logging(settings.log_level)
    log = logging.getLogger(__name__)

    repository: RepositoryProtocol
    try:
        if args.init_db:
            bootstrap_repository = PostgresRepository(settings.database_url)
            try:
                statements = bootstrap_repository.apply_migrations(
                    REPO_ROOT / "sql" / "001_init_iris_staging.sql"
                )
            finally:
                bootstrap_repository.close()
            log.info(
                "Database initialized (%d statements)",
                statements,
                extra={"stage": "db"},
            )
        if args.dry_run:
            repository = InMemoryRepository()
            log.info(
                "Dry-run enabled: no PostgreSQL writes",
                extra={"stage": "bootstrap", "mode": settings.mode},
            )
        else:
            repository = PostgresRepository(settings.database_url)
    except Exception:
        log.exception("Database bootstrap failed")
        return 2

    geocoder = build_geocoder(settings, cache=repository)
    try:
        summary = HarvestPipeline(
            settings=settings, repository=repository, geocoder=geocoder
        ).run(dry_run=args.dry_run)
        if args.output_json:
            write_output_json(summary, args.output_json)
            log.info(
                "Wrote evidence JSON",
                extra={"stage": "output", "record_ref": args.output_json},
            )
        return 0 if summary.status in {"success", "partial", "dry_run"} else 1
    except Exception:
        log.exception("Fatal harvester failure")
        return 2
    finally:
        geocoder.close()
        repository.close()


if __name__ == "__main__":
    raise SystemExit(main())
