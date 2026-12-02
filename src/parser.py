"""Blueprint B: HTML extraction plus the industrial / A4 corridor filter.

Input is either a local HTML fixture or a live response fetched by main.py.
The parser is intentionally tolerant: unknown labels are preserved in
``raw_payload``, while rows missing title or municipality are quarantined as
parse issues instead of aborting the batch.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field
from shapely.geometry import LineString, Point

from .config import DEFAULT_A4_CORRIDOR_COORDS, DEFAULT_A4_MUNICIPALITIES
from .geocoder import transform_wgs84_to_25832
from .models import FilterDecision, RawPlanEntry

logger = logging.getLogger(__name__)

# Canonical industrial keywords from the task specification. Matching is
# case-insensitive; long terms match as substrings (so "Logistikzentrum"
# matches "Logistik"), short zoning tokens require word boundaries.
INDUSTRIAL_KEYWORDS: tuple[str, ...] = (
    "Industriegebiet",
    "Gewerbegebiet",
    "GI",
    "GE",
    "Industriepark",
    "Gewerbepark",
    "Logistik",
    "industrial",
)
_SHORT_KEYWORDS = frozenset({"GI", "GE"})

_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "plan_reference": (
        "aktenzeichen",
        "plan-referenz",
        "planreferenz",
        "plan nr",
        "plan-nr",
        "plannummer",
        "verfahrensnummer",
        "reference",
    ),
    "title": (
        "vorhaben",
        "titel",
        "planbezeichnung",
        "bezeichnung",
        "planname",
        "name",
        "title",
    ),
    "municipality": (
        "gemeinde",
        "stadt",
        "kommune",
        "municipality",
        "ort",
    ),
    "district": ("landkreis", "kreis", "district"),
    "land_use_raw": (
        "nutzungsart",
        "art der nutzung",
        "land use",
        "land-use",
        "kategorie",
        "planart",
    ),
    "approval_status": (
        "status",
        "verfahrensstatus",
        "genehmigungsstatus",
        "approval status",
    ),
    "approval_date": (
        "beschlossen am",
        "datum",
        "inkrafttreten",
        "genehmigt am",
        "approval date",
    ),
    "location": ("ort", "lage", "standort", "location", "adresse"),
    "notes": (
        "hinweis",
        "hinweise",
        "bemerkung",
        "bemerkungen",
        "beschreibung",
        "notes",
    ),
    "source_url": ("quelle", "source", "link", "url"),
}

_HEADER_ALIAS_TO_FIELD: dict[str, str] = {
    alias: field for field, aliases in _FIELD_ALIASES.items() for alias in aliases
}

_MUNICIPALITY_PREFIXES = (
    "landeshauptstadt ",
    "kreisstadt ",
    "grosse kreisstadt ",
    "große kreisstadt ",
    "stadt ",
    "gemeinde ",
    "verwaltungsgemeinschaft ",
)


class ParseIssue(BaseModel):
    row_ref: str
    message: str
    raw_snippet: dict[str, Any] = Field(default_factory=dict)


class ParseResult(BaseModel):
    rows: list[RawPlanEntry] = Field(default_factory=list)
    issues: list[ParseIssue] = Field(default_factory=list)
    table_found: bool = False
    container: str = "none"


@dataclass(frozen=True)
class CorridorProximity:
    distance_m: float
    buffer_m: float
    within_buffer: bool
    reason: str


def _clean_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _normalise_label(value: str) -> str:
    return _clean_text(value).casefold().rstrip(":").strip()


def _canonical_field(label: str) -> str | None:
    normalised = _normalise_label(label)
    return _HEADER_ALIAS_TO_FIELD.get(normalised)


def _normalise_municipality(value: str) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold()
    text = text.split("(", 1)[0].split(",", 1)[0]
    text = _clean_text(text)
    for prefix in _MUNICIPALITY_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    text = re.sub(r"[^\w\s\-äöüß]", " ", text, flags=re.UNICODE)
    text = text.replace("-", " ")
    return _clean_text(text)


def _municipality_keys(values: Iterable[str]) -> frozenset[str]:
    return frozenset(_normalise_municipality(value) for value in values)


def match_industrial_keywords(text: str) -> tuple[str, ...]:
    """Return matched canonical keywords in deterministic config order."""
    haystack = unicodedata.normalize("NFKC", text or "").casefold()
    matched: list[str] = []
    for keyword in INDUSTRIAL_KEYWORDS:
        needle = keyword.casefold()
        if keyword in _SHORT_KEYWORDS:
            pattern = rf"(?<![\wäöüß]){re.escape(needle)}(?![\wäöüß])"
            if re.search(pattern, haystack, flags=re.UNICODE):
                matched.append(keyword)
        elif needle in haystack:
            matched.append(keyword)
    return tuple(matched)


def classify_land_use(text: str | None) -> str:
    """Map source terminology to a compact zoning category."""
    value = unicodedata.normalize("NFKC", text or "").casefold()
    if "industrie" in value or re.search(r"(?<![\wäöüß])gi(?![\wäöüß])", value):
        return "GI"
    if "gewerbe" in value or re.search(r"(?<![\wäöüß])ge(?![\wäöüß])", value):
        return "GE"
    if "logistik" in value:
        return "LOGISTIK"
    if "industrial" in value:
        return "INDUSTRIAL"
    return "OTHER"


def is_a4_allowlisted(
    municipality: str | None,
    a4_municipalities: Sequence[str] = DEFAULT_A4_MUNICIPALITIES,
) -> bool:
    if not municipality:
        return False
    key = _normalise_municipality(municipality)
    return key in _municipality_keys(a4_municipalities)


def evaluate_industrial_filter(
    entry: RawPlanEntry,
    a4_municipalities: Sequence[str] = DEFAULT_A4_MUNICIPALITIES,
) -> FilterDecision:
    """Apply the explicit two-part rule.

    Part 1 (industrial): a canonical keyword must occur in title, land-use
    field or notes.
    Part 2 (corridor): municipality must be on the documented A4 allowlist.
    If it is not, the caller must perform the spatial fallback; the decision
    deliberately does not accept such rows on the allowlist alone.
    """
    text = " ".join(
        part
        for part in (entry.title, entry.land_use_raw, entry.notes)
        if part
    )
    matched = match_industrial_keywords(text)
    if not matched:
        return FilterDecision(
            is_industrial=False,
            matched_keywords=(),
            rejection_reason="not_industrial",
        )

    if is_a4_allowlisted(entry.municipality, a4_municipalities):
        municipality = _clean_text(entry.municipality)
        return FilterDecision(
            is_industrial=True,
            matched_keywords=matched,
            in_a4_allowlist=True,
            corridor_match_reason=f"municipality_allowlist:{municipality}",
        )

    return FilterDecision(
        is_industrial=True,
        matched_keywords=matched,
        in_a4_allowlist=False,
        requires_spatial_check=True,
        rejection_reason="outside_a4_allowlist_pending_spatial_check",
    )


@lru_cache(maxsize=8)
def _projected_corridor(
    coords: tuple[tuple[float, float], ...],
) -> LineString:
    projected = [transform_wgs84_to_25832(lon, lat) for lon, lat in coords]
    return LineString(projected)


def distance_to_a4_corridor_m(
    lat: float,
    lon: float,
    corridor_coords: Sequence[tuple[float, float]] = DEFAULT_A4_CORRIDOR_COORDS,
) -> float:
    """Planar distance in metres from a WGS84 point to the A4 polyline."""
    x, y = transform_wgs84_to_25832(lon, lat)
    line = _projected_corridor(tuple(corridor_coords))
    return float(Point(x, y).distance(line))


def check_a4_proximity(
    lat: float,
    lon: float,
    buffer_meters: float,
    corridor_coords: Sequence[tuple[float, float]] = DEFAULT_A4_CORRIDOR_COORDS,
) -> CorridorProximity:
    distance = distance_to_a4_corridor_m(lat, lon, corridor_coords)
    within = distance <= buffer_meters
    comparator = "<=" if within else ">"
    reason = (
        f"spatial_proximity_a4:distance_m={distance:.0f}"
        f"{comparator}buffer_m={buffer_meters:.0f}"
    )
    return CorridorProximity(
        distance_m=distance,
        buffer_m=buffer_meters,
        within_buffer=within,
        reason=reason,
    )


def _build_location_query(
    *,
    location: str | None,
    municipality: str,
    district: str | None,
) -> str:
    if location:
        base = _clean_text(location)
    else:
        parts = [municipality]
        if district:
            parts.append(district)
        parts.append("Thüringen")
        base = ", ".join(parts)
    if "deutschland" not in base.casefold():
        base = f"{base}, Deutschland"
    return _clean_text(base)


def _extract_absolute_url(href: str | None, page_url: str) -> str | None:
    if not href:
        return None
    absolute = urljoin(page_url, href.strip())
    parsed = urlparse(absolute)
    if parsed.scheme not in {"http", "https"}:
        return None
    return absolute


def _row_fields_from_table_row(
    row: Tag,
    header_fields: Sequence[str | None],
) -> dict[str, str]:
    fields: dict[str, str] = {}
    cells = row.find_all("td")
    for index, cell in enumerate(cells):
        label = (
            cell.get("data-label")
            or cell.get("data-field")
            or (header_fields[index] if index < len(header_fields) else None)
        )
        field = _canonical_field(str(label)) if label else None
        if field is None:
            continue
        value = _clean_text(cell.get_text(" ", strip=True))
        if value:
            fields[field] = value
    return fields


def _header_fields(table: Tag) -> list[str | None]:
    header_row = table.find("thead")
    if not header_row:
        return []
    return [
        _canonical_field(cell.get_text(" ", strip=True))
        for cell in header_row.find_all("th")
    ]


def _raw_cells(row: Tag, header_fields: Sequence[str | None]) -> dict[str, str]:
    """Preserve the visible source labels and values for provenance."""
    cells: dict[str, str] = {}
    for index, cell in enumerate(row.find_all("td")):
        label = (
            cell.get("data-label")
            or cell.get("data-field")
            or (header_fields[index] if index < len(header_fields) else None)
            or f"column_{index + 1}"
        )
        cells[_clean_text(str(label))] = _clean_text(
            cell.get_text(" ", strip=True)
        )
    return cells


def _find_source_url(
    row: Tag,
    page_url: str,
    fields: dict[str, str],
) -> str:
    explicit = (
        row.get("data-source-url")
        or row.get("data-source")
        or row.get("data-url")
    )
    absolute = _extract_absolute_url(str(explicit) if explicit else None, page_url)
    if absolute:
        return absolute

    link = row.find("a", href=True)
    if isinstance(link, Tag):
        absolute = _extract_absolute_url(str(link.get("href")), page_url)
        if absolute:
            return absolute

    # The source column might hold a URL as plain text.
    source_text = fields.get("source_url") or fields.get("quelle")
    if source_text and source_text.startswith(("http://", "https://", "/")):
        absolute = _extract_absolute_url(source_text, page_url)
        if absolute:
            return absolute
    return page_url


def _build_entry(
    *,
    row_ref: str,
    fields: dict[str, str],
    page_url: str,
    source_url: str,
    raw_payload: dict[str, Any],
) -> RawPlanEntry:
    title = _clean_text(fields.get("title"))
    municipality = _clean_text(fields.get("municipality"))
    # Some registers label the municipality column only as "Ort"; use the
    # first comma-separated component as a municipality fallback.
    if not municipality and fields.get("location"):
        municipality = _clean_text(fields["location"].split(",", 1)[0])
    if not title:
        raise ValueError("Pflichtfeld 'Vorhaben/Titel' fehlt")
    if not municipality:
        raise ValueError("Pflichtfeld 'Gemeinde' fehlt")

    land_use_raw = _clean_text(fields.get("land_use_raw"))
    land_use_category = classify_land_use(land_use_raw or title)
    location_query = _build_location_query(
        location=fields.get("location"),
        municipality=municipality,
        district=fields.get("district"),
    )
    return RawPlanEntry(
        row_ref=row_ref,
        page_url=page_url,
        source_url=source_url,
        plan_reference=fields.get("plan_reference") or None,
        title=title,
        municipality=municipality,
        district=fields.get("district") or None,
        land_use_raw=land_use_raw or None,
        land_use_category=land_use_category,
        approval_status=fields.get("approval_status") or None,
        approval_date_raw=fields.get("approval_date") or None,
        location_query=location_query,
        notes=fields.get("notes") or None,
        raw_payload=raw_payload,
    )


def _parse_table(
    soup: BeautifulSoup,
    page_url: str,
) -> ParseResult:
    table = soup.find("table", id="bauleitplanung")
    container = "table#bauleitplanung"
    if table is None:
        table = soup.find("table", class_="bauleitplanung")
        container = "table.bauleitplanung"
    if table is None:
        return ParseResult(rows=[], issues=[], table_found=False, container="none")

    header_fields = _header_fields(table)
    body_rows = table.select("tbody tr")
    if not body_rows:
        body_rows = [
            row
            for row in table.find_all("tr")
            if row.find("td") is not None
        ]

    result = ParseResult(table_found=True, container=container)
    for index, row in enumerate(body_rows, start=1):
        if "plan-row" in (row.get("class") or []):
            pass
        elif row.find("td") is None:
            continue
        row_ref = str(row.get("data-plan-id") or f"row-{index}")
        fields = _row_fields_from_table_row(row, header_fields)
        if not fields:
            continue
        raw_payload: dict[str, Any] = {
            "row_ref": row_ref,
            "page_url": page_url,
            "html_classes": list(row.get("class") or []),
            "fields": fields,
            "cells": _raw_cells(row, header_fields),
        }
        source_url = _find_source_url(row, page_url, fields)
        try:
            entry = _build_entry(
                row_ref=row_ref,
                fields=fields,
                page_url=page_url,
                source_url=source_url,
                raw_payload=raw_payload,
            )
        except (ValueError, TypeError) as exc:
            result.issues.append(
                ParseIssue(
                    row_ref=row_ref,
                    message=str(exc),
                    raw_snippet=raw_payload,
                )
            )
            logger.warning(
                "Rejected unparseable HTML row",
                extra={"stage": "parse", "record_ref": row_ref},
            )
            continue
        result.rows.append(entry)
    return result


def _parse_article_cards(
    soup: BeautifulSoup,
    page_url: str,
) -> ParseResult:
    articles = soup.select("article.plan-entry")
    if not articles:
        return ParseResult(rows=[], issues=[], table_found=False, container="none")

    result = ParseResult(table_found=True, container="article.plan-entry")
    for index, article in enumerate(articles, start=1):
        row_ref = str(article.get("data-plan-id") or f"card-{index}")
        fields: dict[str, str] = {}
        for term in article.select("dl dt"):
            sibling = term.find_next_sibling("dd")
            if sibling is None:
                continue
            field = _canonical_field(term.get_text(" ", strip=True))
            if field:
                fields[field] = _clean_text(sibling.get_text(" ", strip=True))
        for element in article.select("[data-field]"):
            field = _canonical_field(str(element.get("data-field")))
            if field:
                fields[field] = _clean_text(element.get_text(" ", strip=True))
        heading = article.find(["h2", "h3"])
        if heading and "title" not in fields:
            fields["title"] = _clean_text(heading.get_text(" ", strip=True))
        municipality = article.get("data-municipality")
        if municipality and "municipality" not in fields:
            fields["municipality"] = _clean_text(str(municipality))
        if not fields:
            continue

        link = article.find("a", href=True)
        source_href = str(link.get("href")) if isinstance(link, Tag) else None
        source_url = (
            _extract_absolute_url(source_href, page_url)
            or str(article.get("data-source-url") or "")
            or page_url
        )
        raw_payload = {
            "row_ref": row_ref,
            "page_url": page_url,
            "html_classes": list(article.get("class") or []),
            "fields": fields,
        }
        try:
            result.rows.append(
                _build_entry(
                    row_ref=row_ref,
                    fields=fields,
                    page_url=page_url,
                    source_url=source_url,
                    raw_payload=raw_payload,
                )
            )
        except (ValueError, TypeError) as exc:
            result.issues.append(
                ParseIssue(
                    row_ref=row_ref,
                    message=str(exc),
                    raw_snippet=raw_payload,
                )
            )
    return result


def parse_html(html: str, page_url: str) -> ParseResult:
    """Parse a Thueringen Bauleitplanung response into raw plan entries.

    Two portal layouts are supported:
      * a register table with id/class ``bauleitplanung`` and labelled cells;
      * ``article.plan-entry`` cards with ``dl`` definitions.
    """
    if not html or not html.strip():
        return ParseResult(rows=[], issues=[], table_found=False, container="none")
    soup = BeautifulSoup(html, "lxml")
    table_result = _parse_table(soup, page_url)
    if table_result.table_found:
        return table_result
    return _parse_article_cards(soup, page_url)
