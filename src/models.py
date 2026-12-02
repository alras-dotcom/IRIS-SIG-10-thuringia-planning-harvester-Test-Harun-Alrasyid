"""Pydantic v2 contracts shared by parser, geocoder, database and CLI.

The models deliberately separate:
  * ``RawPlanEntry``       - lossless parser output, no DB concerns;
  * ``NormalizedApproval`` - validated, filter-passing, geo-ready record;
  * ``GeocodeOutcome``     - explicit success/failure of the geocoder;
  * ``HarvestSummary``     - machine-readable evidence for --output-json.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

GERMAN_MONTHS = {
    "januar": 1,
    "februar": 2,
    "märz": 3,
    "maerz": 3,
    "april": 4,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "august": 8,
    "september": 9,
    "oktober": 10,
    "november": 11,
    "dezember": 12,
}

_GERMAN_NUMERIC_DATE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{2,4})$")
_GERMAN_TEXT_DATE = re.compile(r"^(\d{1,2})\.?\s+([A-Za-zÄÖÜäöüß]+)\s+(\d{4})$")
_RECORD_KEY = re.compile(r"^[0-9a-f]{64}$")


def parse_approval_date(value: Any) -> date | None:
    """Parse ISO, German numeric (31.12.2024) and German textual dates.

    Raises ``ValueError`` for impossible calendar dates such as 31.02.2024.
    Returning ``None`` is reserved for genuinely absent values.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    text = str(value).strip()
    if not text or text in {"-", "—", "k. A.", "k.A.", "n/a", "N/A"}:
        return None

    iso_candidate = text.replace("Z", "+00:00")
    try:
        if "T" in iso_candidate:
            return datetime.fromisoformat(iso_candidate).date()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Ungültiges ISO-Datum: {text!r}") from exc

    match = _GERMAN_NUMERIC_DATE.match(text)
    if match:
        day, month, year = (int(part) for part in match.groups())
        if year < 100:
            year += 2000 if year < 70 else 1900
        try:
            parsed = date(year, month, day)
        except ValueError as exc:
            raise ValueError(f"Ungültiges Kalenderdatum: {text!r}") from exc
        if not 1990 <= parsed.year <= 2100:
            raise ValueError(f"Datum außerhalb des zulässigen Bereichs: {text!r}")
        return parsed

    match = _GERMAN_TEXT_DATE.match(text)
    if match:
        day_text, month_text, year_text = match.groups()
        month = GERMAN_MONTHS.get(month_text.casefold())
        if month is None:
            raise ValueError(f"Unbekannter deutscher Monatsname: {text!r}")
        try:
            return date(int(year_text), month, int(day_text))
        except ValueError as exc:
            raise ValueError(f"Ungültiges Kalenderdatum: {text!r}") from exc

    raise ValueError(f"Nicht unterstütztes Datumsformat: {text!r}")


def normalize_key_part(value: str | None) -> str:
    """Canonical, stable form used inside the record_key hash."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKC", value).casefold()
    text = re.sub(r"[^\w\s\-./]", " ", text, flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def compute_record_key(
    *,
    plan_reference: str | None,
    municipality: str,
    title: str,
) -> str:
    """Deterministic SHA-256 idempotency key.

    Natural key: plan_reference + municipality + title.
    Plan reference alone is not unique across Thuringian municipalities;
    title alone is not stable across plan versions. The combination is the
    most stable key available in the documented HTML source. A changed title
    in the source intentionally creates a new record; see docs/LIMITATIONS.md.
    """
    canonical = "|".join(
        (
            normalize_key_part(plan_reference),
            normalize_key_part(municipality),
            normalize_key_part(title),
        )
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RawPlanEntry(BaseModel):
    """Lossless row as extracted from HTML, before filtering or validation."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    row_ref: str = Field(min_length=1)
    page_url: str
    source_url: str
    plan_reference: str | None = None
    title: str | None = None
    municipality: str | None = None
    district: str | None = None
    land_use_raw: str | None = None
    land_use_category: str = "OTHER"
    approval_status: str | None = None
    approval_date_raw: str | None = None
    location_query: str | None = None
    notes: str | None = None
    raw_payload: dict[str, Any] = Field(default_factory=dict)


class FilterDecision(BaseModel):
    """Result of the explicit industrial + A4 corridor rule."""

    model_config = ConfigDict(frozen=True)

    is_industrial: bool
    matched_keywords: tuple[str, ...] = ()
    in_a4_allowlist: bool = False
    corridor_match_reason: str | None = None
    requires_spatial_check: bool = False
    rejection_reason: str | None = None

    @property
    def accepted(self) -> bool:
        return self.rejection_reason is None and not self.requires_spatial_check


class NormalizedApproval(BaseModel):
    """Validated record ready for the idempotent PostGIS upsert."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    record_key: str = Field(min_length=64, max_length=64)
    plan_reference: str | None = None
    title: str = Field(min_length=1)
    municipality: str = Field(min_length=1)
    district: str | None = None
    land_use_category: str = Field(min_length=1)
    corridor_match_reason: str = Field(min_length=1)
    approval_status: str | None = None
    approval_date: date | None = None
    source_url: str
    location_query: str = Field(min_length=1)
    geom_25832: tuple[float, float] | None = None
    lat_wgs84: float | None = None
    lon_wgs84: float | None = None
    geocode_status: str = "not_attempted"
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("record_key")
    @classmethod
    def _validate_record_key(cls, value: str) -> str:
        if not _RECORD_KEY.match(value):
            raise ValueError("record_key must be a lowercase SHA-256 hex digest")
        return value

    @field_validator("approval_date", mode="before")
    @classmethod
    def _parse_date(cls, value: Any) -> date | None:
        return parse_approval_date(value)

    @field_validator("source_url")
    @classmethod
    def _validate_source_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("source_url must be an absolute http(s) URL")
        return value

    @field_validator("title", "municipality")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("value must not be blank")
        return cleaned

    @model_validator(mode="after")
    def _validate_geometry_pair(self) -> NormalizedApproval:
        if self.geom_25832 is not None:
            x, y = self.geom_25832
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError("geom_25832 coordinates must be finite")
            if self.lat_wgs84 is None or self.lon_wgs84 is None:
                raise ValueError("WGS84 coordinates are required when geometry is set")
        return self

    @property
    def geom_ewkt(self) -> str | None:
        if self.geom_25832 is None:
            return None
        x, y = self.geom_25832
        return f"SRID=25832;POINT({x:.3f} {y:.3f})"


class GeocodeResult(BaseModel):
    """A successful geocoding result with both CRS representations."""

    model_config = ConfigDict(frozen=True)

    query_text: str
    lat_wgs84: float = Field(ge=-90, le=90)
    lon_wgs84: float = Field(ge=-180, le=180)
    geom_25832: tuple[float, float]
    display_name: str = ""
    source: str = "nominatim"
    geocode_status: Literal["ok", "cached", "mock", "fallback"] = "ok"

    @model_validator(mode="after")
    def _validate_projected(self) -> GeocodeResult:
        x, y = self.geom_25832
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("projected coordinates must be finite")
        return self

    @property
    def geom_ewkt(self) -> str:
        x, y = self.geom_25832
        return f"SRID=25832;POINT({x:.3f} {y:.3f})"


class GeocodeOutcome(BaseModel):
    """Explicit geocoder outcome. ``result`` is never silently fabricated."""

    model_config = ConfigDict(frozen=True)

    status: Literal[
        "ok", "cached", "mock", "fallback", "not_found", "error", "disabled"
    ]
    result: GeocodeResult | None = None
    error: str | None = None

    @model_validator(mode="after")
    def _consistent(self) -> GeocodeOutcome:
        if self.status in {"not_found", "error", "disabled"} and self.result is not None:
            raise ValueError("failed geocode outcome cannot carry a result")
        if self.status in {"ok", "cached", "mock", "fallback"} and self.result is None:
            raise ValueError("successful geocode outcome requires a result")
        return self


class UpsertOutcome(BaseModel):
    inserted: bool
    record_key: str


class RecordSummary(BaseModel):
    record_key: str
    plan_reference: str | None = None
    title: str
    municipality: str
    district: str | None = None
    land_use_category: str
    corridor_match_reason: str
    approval_status: str | None = None
    approval_date: date | None = None
    geocode_status: str
    geom_ewkt: str | None = None
    upsert: Literal["inserted", "updated"] | None = None


class HarvestErrorSummary(BaseModel):
    stage: str
    record_ref: str | None = None
    error_message: str


class HarvestSummary(BaseModel):
    """Stable evidence contract for --output-json and CI assertions."""

    task_id: str = "IRIS-SIG-10"
    run_id: str
    mode: Literal["fixture", "live"]
    source_url: str
    fixture_path: str | None = None
    dry_run: bool = False
    status: Literal["success", "partial", "failed", "dry_run"]
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    records_fetched: int = 0
    records_filtered: int = 0
    records_accepted: int = 0
    records_inserted: int = 0
    records_updated: int = 0
    records_rejected: int = 0
    geocoder_mode: str = "mock"
    errors: list[HarvestErrorSummary] = Field(default_factory=list)
    records: list[RecordSummary] = Field(default_factory=list)


class HarvestFailure(Exception):
    """Base class for controlled pipeline failures."""


class SourceFetchError(HarvestFailure):
    """The HTML endpoint could not be fetched."""


class SourceAccessBlockedError(SourceFetchError):
    """The endpoint returned a CAPTCHA / bot-protection page."""


class NoPlanRowsError(HarvestFailure):
    """The response was HTML but contained no recognizable plan rows."""
