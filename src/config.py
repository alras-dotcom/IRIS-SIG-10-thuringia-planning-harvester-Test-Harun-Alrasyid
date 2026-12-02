"""Configuration and structured logging for IRIS-SIG-10.

All runtime configuration is environment-driven (12-factor style). The CLI
flags in ``src.main`` override the corresponding settings for a single run.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# A4 corridor assumption.
#
# The A4 motorway crosses Thuringia from west (Eisenach / Werra) to east
# (Schmoelln / Altenburger Land). There is no single machine-readable,
# legally authoritative "A4 corridor municipality" dataset, therefore the
# allowlist below is the explicit, documented heuristic used for filtering.
# It can be overridden with A4_MUNICIPALITIES (JSON array) without code
# changes. The spatial fallback uses A4_CORRIDOR_COORDS and
# CORRIDOR_BUFFER_METERS (default 10,000 m) in EPSG:25832.
# ---------------------------------------------------------------------------
DEFAULT_A4_MUNICIPALITIES: tuple[str, ...] = (
    "Eisenach",
    "Hörselberg-Hainich",
    "Waltershausen",
    "Gotha",
    "Nesse-Apfelstädt",
    "Erfurt",
    "Nohra",
    "Weimar",
    "Apolda",
    "Jena",
    "Stadtroda",
    "Hermsdorf",
    "Gera",
    "Ronneburg",
    "Schmölln",
)

# Approximate centreline of the A4 through Thuringia, WGS84 (lon, lat).
# This is intentionally coarse (a corridor indicator, not a road centreline).
# It is densified enough that a 10 km buffer around it does not leak into
# Meiningen, Nordhausen, Suhl or other clearly non-A4 districts in tests.
DEFAULT_A4_CORRIDOR_COORDS: tuple[tuple[float, float], ...] = (
    (10.20, 50.99),
    (10.35, 50.99),
    (10.50, 51.00),
    (10.65, 50.98),
    (10.80, 50.97),
    (10.95, 51.00),
    (11.10, 51.01),
    (11.25, 51.00),
    (11.40, 51.00),
    (11.55, 50.98),
    (11.70, 50.94),
    (11.85, 50.92),
    (12.00, 50.91),
    (12.15, 50.92),
    (12.30, 50.95),
    (12.45, 50.97),
)


class Settings(BaseSettings):
    """Runtime settings. Every field can be set through an environment var."""

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    task_id: str = "IRIS-SIG-10"
    source_url: str = "https://thueringen.de/bauleitplanung"
    database_url: str = "postgresql://iris:iris@localhost:5432/iris"
    mode: Literal["fixture", "live"] = "fixture"
    fixture_path: Path = Path("tests/fixtures/thuringia_bauleitplanung_sample.html")

    http_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    http_retries: int = Field(default=3, ge=0, le=10)
    http_backoff_seconds: float = Field(default=1.5, ge=0, le=30)
    http_user_agent: str = (
        "IRIS-SIG-10-Thuringia-Planning-Harvester/1.0 "
        "(research prototype; contact: data-team@example.invalid)"
    )

    nominatim_base_url: str = "http://localhost:8080"
    nominatim_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    nominatim_retries: int = Field(default=3, ge=0, le=10)
    nominatim_backoff_seconds: float = Field(default=1.0, ge=0, le=30)
    nominatim_min_interval_seconds: float = Field(default=1.1, ge=0, le=60)
    nominatim_user_agent: str = (
        "IRIS-SIG-10-Thuringia-Planning-Harvester/1.0 "
        "(research prototype; contact: data-team@example.invalid)"
    )
    geocoder_mode: Literal["auto", "mock", "nominatim"] = "auto"
    # Opt-in deterministic centroid fallback for the mock client. Disabled by
    # default so unknown places produce an explicit not_found instead of a
    # misleading coordinate.
    mock_fallback_lat: float | None = Field(default=None, ge=-90, le=90)
    mock_fallback_lon: float | None = Field(default=None, ge=-180, le=180)

    corridor_buffer_meters: float = Field(default=10_000.0, gt=0, le=100_000)
    a4_municipalities: tuple[str, ...] = DEFAULT_A4_MUNICIPALITIES
    a4_corridor_coords: tuple[tuple[float, float], ...] = DEFAULT_A4_CORRIDOR_COORDS

    log_level: str = "INFO"

    @field_validator("source_url", "nominatim_base_url")
    @classmethod
    def _validate_http_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("URL must start with http:// or https://")
        return cleaned

    @field_validator("a4_municipalities", mode="before")
    @classmethod
    def _normalise_municipalities(cls, value: Any) -> Any:
        if isinstance(value, str):
            # Allow a comma-separated value in addition to JSON syntax.
            if value.strip().startswith("["):
                return value
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @property
    def fixture_file(self) -> Path:
        path = Path(self.fixture_path)
        return path if path.is_absolute() else REPO_ROOT / path

    @property
    def effective_geocoder_mode(self) -> Literal["mock", "nominatim"]:
        if self.geocoder_mode != "auto":
            return self.geocoder_mode
        return "mock" if self.mode == "fixture" else "nominatim"


# ---------------------------------------------------------------------------
# Structured JSON logging
# ---------------------------------------------------------------------------
_EXTRA_LOG_FIELDS = (
    "event",
    "run_id",
    "stage",
    "record_ref",
    "mode",
    "task_id",
    "source_url",
    "municipality",
    "plan_reference",
    "record_key",
    "geocode_status",
    "duration_ms",
    "http_status",
    "attempt",
    "records_fetched",
    "records_filtered",
    "records_accepted",
    "records_inserted",
    "records_updated",
    "records_rejected",
    "geocoder_mode",
)


class JsonFormatter(logging.Formatter):
    """Small, dependency-free JSON log formatter.

    The output is one JSON object per line so that container stdout can be
    ingested by Loki, CloudWatch, Elastic, etc. without a grok pattern.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=UTC
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in _EXTRA_LOG_FIELDS:
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Install the JSON formatter on the root logger exactly once."""
    root = logging.getLogger()
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root.setLevel(numeric_level)

    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)

    # Keep third-party HTTP noise out of the structured stream.
    for noisy in ("urllib3", "requests", "pyproj", "shapely"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def load_settings(**overrides: Any) -> Settings:
    """Load settings, allowing CLI overrides without mutating os.environ."""
    if not overrides:
        return Settings()
    # pydantic-settings reads env first, then init kwargs win. This is the
    # documented precedence order and keeps CLI flags authoritative.
    return Settings(**overrides)


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
