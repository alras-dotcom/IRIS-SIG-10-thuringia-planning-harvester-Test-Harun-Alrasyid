"""Geocoding: local Nominatim client, persistent cache, EPSG:25832 transform.

Live mode talks to a configurable local Nominatim instance
(``NOMINATIM_BASE_URL``, default ``http://localhost:8080``). Fixture mode and
tests use a deterministic mock client so no network and no external service
are required. Every successful result is projected with pyproj to EPSG:25832.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from functools import lru_cache
from typing import Any, Protocol, runtime_checkable

import requests

try:  # pragma: no cover - the fallback itself is covered by tests
    from pyproj import Transformer

    _PYPROJ_AVAILABLE = True
    _PYPROJ_IMPORT_ERROR: Exception | None = None
except Exception as exc:  # noqa: BLE001 - native DLLs blocked on hardened hosts
    Transformer = None  # type: ignore[assignment,misc]
    _PYPROJ_AVAILABLE = False
    _PYPROJ_IMPORT_ERROR = exc

from .config import Settings
from .models import GeocodeOutcome, GeocodeResult

logger = logging.getLogger(__name__)

EPSG_WGS84 = 4326
EPSG_ETRS89_UTM32N = 25832

# Deterministic offline gazetteer. Coordinates are municipality/presentation
# centroids, adequate for corridor filtering, NOT cadastral positions.
MOCK_LOCATIONS: dict[str, tuple[float, float, str]] = {
    "eisenach": (50.9746, 10.3153, "Eisenach, Thüringen, Deutschland"),
    "hörselberg-hainich": (
        50.9833,
        10.4667,
        "Hörselberg-Hainich, Wartburgkreis, Thüringen, Deutschland",
    ),
    "hoerselberg-hainich": (
        50.9833,
        10.4667,
        "Hörselberg-Hainich, Wartburgkreis, Thüringen, Deutschland",
    ),
    "waltershausen": (50.8946, 10.5585, "Waltershausen, Landkreis Gotha, Thüringen"),
    "gotha": (50.9482, 10.7188, "Gotha, Landkreis Gotha, Thüringen, Deutschland"),
    "nesse-apfelstädt": (
        50.9333,
        10.8833,
        "Nesse-Apfelstädt, Landkreis Gotha, Thüringen, Deutschland",
    ),
    "erfurt": (50.9848, 11.0299, "Erfurt, Thüringen, Deutschland"),
    "nohra": (50.9667, 11.2500, "Nohra, Landkreis Weimarer Land, Thüringen"),
    "weimar": (50.9795, 11.3235, "Weimar, Thüringen, Deutschland"),
    "apolda": (51.0265, 11.5147, "Apolda, Landkreis Weimarer Land, Thüringen"),
    "jena": (50.9271, 11.5892, "Jena, Thüringen, Deutschland"),
    "stadtroda": (50.8667, 11.7333, "Stadtroda, Saale-Holzland-Kreis, Thüringen"),
    "hermsdorf": (50.8956, 11.8567, "Hermsdorf, Saale-Holzland-Kreis, Thüringen"),
    "gera": (50.8803, 12.0819, "Gera, Thüringen, Deutschland"),
    "ronneburg": (50.8667, 12.1833, "Ronneburg, Landkreis Greiz, Thüringen"),
    "schmölln": (50.8961, 12.3636, "Schmölln, Landkreis Altenburger Land, Thüringen"),
    "schoelln": (50.8961, 12.3636, "Schmölln, Landkreis Altenburger Land, Thüringen"),
    "meiningen": (50.5679, 10.4153, "Meiningen, Landkreis Schmalkalden-Meiningen"),
    "nordhausen": (51.5018, 10.7953, "Nordhausen, Thüringen, Deutschland"),
    "suhl": (50.6089, 10.6926, "Suhl, Thüringen, Deutschland"),
}


class GeocoderError(RuntimeError):
    """A Nominatim request failed after retries."""


@lru_cache(maxsize=1)
def _wgs84_to_utm32() -> Any:
    if not _PYPROJ_AVAILABLE:
        return None
    return Transformer.from_crs(
        f"EPSG:{EPSG_WGS84}", f"EPSG:{EPSG_ETRS89_UTM32N}", always_xy=True
    )


@lru_cache(maxsize=1)
def _utm32_to_wgs84() -> Any:
    if not _PYPROJ_AVAILABLE:
        return None
    return Transformer.from_crs(
        f"EPSG:{EPSG_ETRS89_UTM32N}", f"EPSG:{EPSG_WGS84}", always_xy=True
    )


# ---------------------------------------------------------------------------
# Pure-Python Transverse Mercator fallback (WGS84 -> UTM zone 32N).
#
# The container always uses pyproj. A small number of hardened Windows hosts
# block pyproj's native DLLs; the fallback keeps fixture tests executable
# without weakening the geospatial contract. The forward series is the
# standard Snyder/USGS Transverse Mercator expansion (sub-millimetre in the
# Thuringia latitude band). The inverse is solved by Newton iteration, which
# is sufficient for diagnostics and tests.
# ---------------------------------------------------------------------------
_UTM_A = 6_378_137.0
_UTM_F = 1.0 / 298.257223563
_UTM_E2 = _UTM_F * (2.0 - _UTM_F)
_UTM_EP2 = _UTM_E2 / (1.0 - _UTM_E2)
_UTM_K0 = 0.9996
_UTM_FALSE_EASTING = 500_000.0
_UTM_LON0 = math.radians(9.0)


def _utm32_forward(lon: float, lat: float) -> tuple[float, float]:
    phi = math.radians(lat)
    lam = math.radians(lon)
    sin_phi = math.sin(phi)
    cos_phi = math.cos(phi)
    tan_phi = math.tan(phi)

    n = _UTM_A / math.sqrt(1.0 - _UTM_E2 * sin_phi * sin_phi)
    t = tan_phi * tan_phi
    c = _UTM_EP2 * cos_phi * cos_phi
    a_term = cos_phi * (lam - _UTM_LON0)

    m = _UTM_A * (
        (1.0 - _UTM_E2 / 4.0 - 3.0 * _UTM_E2**2 / 64.0 - 5.0 * _UTM_E2**3 / 256.0)
        * phi
        - (3.0 * _UTM_E2 / 8.0 + 3.0 * _UTM_E2**2 / 32.0 + 45.0 * _UTM_E2**3 / 1024.0)
        * math.sin(2.0 * phi)
        + (15.0 * _UTM_E2**2 / 256.0 + 45.0 * _UTM_E2**3 / 1024.0)
        * math.sin(4.0 * phi)
        - (35.0 * _UTM_E2**3 / 3072.0) * math.sin(6.0 * phi)
    )

    x = _UTM_K0 * n * (
        a_term
        + (1.0 - t + c) * a_term**3 / 6.0
        + (5.0 - 18.0 * t + t**2 + 72.0 * c - 58.0 * _UTM_EP2)
        * a_term**5
        / 120.0
    ) + _UTM_FALSE_EASTING
    y = _UTM_K0 * (
        m
        + n
        * tan_phi
        * (
            a_term**2 / 2.0
            + (5.0 - t + 9.0 * c + 4.0 * c**2) * a_term**4 / 24.0
            + (61.0 - 58.0 * t + t**2 + 600.0 * c - 330.0 * _UTM_EP2)
            * a_term**6
            / 720.0
        )
    )
    return x, y


def _utm32_inverse(estimated_lon: float, estimated_lat: float, x: float, y: float) -> tuple[float, float]:
    lon = estimated_lon
    lat = estimated_lat
    for _ in range(12):
        fx, fy = _utm32_forward(lon, lat)
        dx = x - fx
        dy = y - fy
        if abs(dx) < 1e-7 and abs(dy) < 1e-7:
            break
        step = 1e-6
        x_lon, y_lon = _utm32_forward(lon + step, lat)
        x_lat, y_lat = _utm32_forward(lon, lat + step)
        j11 = (x_lon - fx) / step
        j21 = (y_lon - fy) / step
        j12 = (x_lat - fx) / step
        j22 = (y_lat - fy) / step
        determinant = j11 * j22 - j12 * j21
        if abs(determinant) < 1e-12:
            break
        lon += (j22 * dx - j12 * dy) / determinant
        lat += (-j21 * dx + j11 * dy) / determinant
    return lon, lat


def transform_wgs84_to_25832(lon: float, lat: float) -> tuple[float, float]:
    """Transform WGS84 lon/lat to ETRS89/UTM32N easting/northing (metres)."""
    lon_f = float(lon)
    lat_f = float(lat)
    if not (math.isfinite(lon_f) and math.isfinite(lat_f)):
        raise ValueError("WGS84 coordinates must be finite")
    if not -180 <= lon_f <= 180 or not -90 <= lat_f <= 90:
        raise ValueError(f"WGS84 coordinates out of range: lon={lon}, lat={lat}")
    transformer = _wgs84_to_utm32()
    if transformer is not None:
        x, y = transformer.transform(lon_f, lat_f)
        return float(x), float(y)
    return _utm32_forward(lon_f, lat_f)


def transform_25832_to_wgs84(x: float, y: float) -> tuple[float, float]:
    """Inverse projection, primarily used by tests and diagnostics."""
    transformer = _utm32_to_wgs84()
    if transformer is not None:
        lon, lat = transformer.transform(float(x), float(y))
        return float(lon), float(lat)
    return _utm32_inverse(11.0, 51.0, float(x), float(y))


def normalize_query_text(query: str) -> str:
    return re.sub(r"\s+", " ", (query or "").strip())


@runtime_checkable
class GeocodeCache(Protocol):
    def get(self, query_text: str) -> GeocodeResult | None: ...

    def put(self, result: GeocodeResult) -> None: ...


class MemoryGeocodeCache:
    """Process-local cache used by dry runs and offline tests."""

    def __init__(self) -> None:
        self._items: dict[str, GeocodeResult] = {}
        self._lock = threading.Lock()

    def get(self, query_text: str) -> GeocodeResult | None:
        with self._lock:
            return self._items.get(normalize_query_text(query_text))

    def put(self, result: GeocodeResult) -> None:
        with self._lock:
            self._items[normalize_query_text(result.query_text)] = result

    def __len__(self) -> int:
        return len(self._items)


@runtime_checkable
class GeocodeClient(Protocol):
    def search(self, query: str) -> GeocodeResult | None: ...

    def close(self) -> None: ...


class MockNominatimClient:
    """Deterministic offline client with optional centroid fallback.

    The fallback is deliberately opt-in. A wrong-but-plausible centroid is
    worse than an explicit ``not_found`` for corridor decisions, so the
    default behavior is to return ``None`` for unknown places.
    """

    def __init__(
        self,
        fallback_center: tuple[float, float] | None = None,
    ) -> None:
        self.fallback_center = fallback_center
        self.calls: list[str] = []

    def search(self, query: str) -> GeocodeResult | None:
        normalized = normalize_query_text(query).casefold()
        self.calls.append(normalized)
        for place, (lat, lon, display_name) in MOCK_LOCATIONS.items():
            if place in normalized:
                x, y = transform_wgs84_to_25832(lon, lat)
                return GeocodeResult(
                    query_text=query,
                    lat_wgs84=lat,
                    lon_wgs84=lon,
                    geom_25832=(x, y),
                    display_name=display_name,
                    source="mock-gazetteer",
                    geocode_status="mock",
                )

        if self.fallback_center is not None:
            lat, lon = self.fallback_center
            x, y = transform_wgs84_to_25832(lon, lat)
            return GeocodeResult(
                query_text=query,
                lat_wgs84=lat,
                lon_wgs84=lon,
                geom_25832=(x, y),
                display_name="Thüringen (mock fallback centroid)",
                source="mock-fallback",
                geocode_status="fallback",
            )
        return None

    def close(self) -> None:
        return None


class NominatimClient:
    """Small, policy-aware client for a local Nominatim ``/search`` endpoint.

    - sends a descriptive User-Agent;
    - throttles consecutive requests to at least 1.1 s by default;
    - retries 429/5xx with exponential backoff;
    - never calls a public endpoint unless the operator explicitly configures
      one. The default is localhost.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 10.0,
        retries: int = 3,
        backoff_seconds: float = 1.0,
        min_interval_seconds: float = 1.1,
        user_agent: str = "IRIS-SIG-10-Thuringia-Planning-Harvester/1.0",
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.retries = retries
        self.backoff_seconds = backoff_seconds
        self.min_interval_seconds = min_interval_seconds
        self.user_agent = user_agent
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept": "application/json",
                "Accept-Language": "de-DE,de;q=0.9,en;q=0.5",
            }
        )
        self._last_request_monotonic: float | None = None
        self._lock = threading.Lock()

    def _throttle(self) -> None:
        with self._lock:
            now = time.monotonic()
            if self._last_request_monotonic is not None:
                elapsed = now - self._last_request_monotonic
                remaining = self.min_interval_seconds - elapsed
                if remaining > 0:
                    time.sleep(remaining)
            self._last_request_monotonic = time.monotonic()

    def search(self, query: str) -> GeocodeResult | None:
        url = f"{self.base_url}/search"
        params = {
            "q": query,
            "format": "jsonv2",
            "limit": 1,
            "addressdetails": 0,
            "countrycodes": "de",
            "accept-language": "de",
        }
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 2):
            self._throttle()
            try:
                response = self._session.get(
                    url, params=params, timeout=self.timeout_seconds
                )
            except requests.RequestException as exc:
                last_error = exc
                logger.warning(
                    "Nominatim request failed",
                    extra={
                        "stage": "geocode",
                        "attempt": attempt,
                        "http_status": None,
                    },
                )
            else:
                if response.status_code == 200:
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        raise GeocoderError(
                            f"Nominatim returned non-JSON for {query!r}"
                        ) from exc
                    if not isinstance(payload, list):
                        raise GeocoderError(
                            "Nominatim response is not a JSON array"
                        )
                    if not payload:
                        return None
                    first = payload[0]
                    try:
                        lat = float(first["lat"])
                        lon = float(first["lon"])
                    except (KeyError, TypeError, ValueError) as exc:
                        raise GeocoderError(
                            f"Nominatim result without valid lat/lon for {query!r}"
                        ) from exc
                    x, y = transform_wgs84_to_25832(lon, lat)
                    return GeocodeResult(
                        query_text=query,
                        lat_wgs84=lat,
                        lon_wgs84=lon,
                        geom_25832=(x, y),
                        display_name=str(first.get("display_name") or ""),
                        source="nominatim",
                        geocode_status="ok",
                    )

                body_preview = response.text[:200].replace("\n", " ")
                last_error = GeocoderError(
                    f"Nominatim HTTP {response.status_code}: {body_preview}"
                )
                retryable = response.status_code == 429 or response.status_code >= 500
                if not retryable:
                    raise last_error

            if attempt <= self.retries:
                sleep_for = self.backoff_seconds * (2 ** (attempt - 1))
                logger.warning(
                    "Retrying Nominatim request in %.1fs",
                    sleep_for,
                    extra={"stage": "geocode", "attempt": attempt},
                )
                time.sleep(sleep_for)

        raise GeocoderError(
            f"Nominatim request failed after {self.retries + 1} attempts: {last_error}"
        )

    def close(self) -> None:
        self._session.close()


class Geocoder:
    """Cache-first geocoder wrapping either the mock or local Nominatim."""

    def __init__(
        self,
        client: GeocodeClient,
        cache: GeocodeCache | None = None,
    ) -> None:
        self.client = client
        self.cache = cache or MemoryGeocodeCache()

    def geocode(self, query: str) -> GeocodeOutcome:
        normalized = normalize_query_text(query)
        if not normalized:
            return GeocodeOutcome(status="not_found", error="empty query")

        try:
            cached = self.cache.get(normalized)
        except Exception as exc:  # noqa: BLE001 - cache is never a hard dependency
            logger.warning(
                "Geocode cache read failed: %s",
                exc,
                extra={"stage": "geocode"},
            )
            cached = None

        if cached is not None:
            return GeocodeOutcome(
                status="cached",
                result=cached.model_copy(update={"geocode_status": "cached"}),
            )

        try:
            result = self.client.search(normalized)
        except Exception as exc:  # noqa: BLE001 - geocoder vendor boundary
            logger.warning(
                "Geocoder error for %r: %s",
                normalized,
                exc,
                extra={"stage": "geocode", "geocode_status": "error"},
            )
            return GeocodeOutcome(status="error", error=str(exc))

        if result is None:
            return GeocodeOutcome(
                status="not_found",
                error=f"no geocoding result for {normalized!r}",
            )

        try:
            self.cache.put(result)
        except Exception as exc:  # noqa: BLE001 - cache write is best effort
            logger.warning(
                "Geocode cache write failed: %s",
                exc,
                extra={"stage": "geocode"},
            )
        return GeocodeOutcome(status=result.geocode_status, result=result)

    def close(self) -> None:
        self.client.close()


def build_geocoder(
    settings: Settings,
    *,
    cache: GeocodeCache | None = None,
    client: GeocodeClient | None = None,
) -> Geocoder:
    """Factory honoring GEOCODER_MODE / fixture-vs-live defaults."""
    mode = settings.effective_geocoder_mode
    if client is None:
        if mode == "mock":
            fallback = None
            if settings.mock_fallback_lat is not None and settings.mock_fallback_lon is not None:
                fallback = (settings.mock_fallback_lat, settings.mock_fallback_lon)
            client = MockNominatimClient(fallback_center=fallback)
            logger.info(
                "Using deterministic mock geocoder",
                extra={"stage": "geocode", "geocode_status": "mock"},
            )
        else:
            client = NominatimClient(
                settings.nominatim_base_url,
                timeout_seconds=settings.nominatim_timeout_seconds,
                retries=settings.nominatim_retries,
                backoff_seconds=settings.nominatim_backoff_seconds,
                min_interval_seconds=settings.nominatim_min_interval_seconds,
                user_agent=settings.nominatim_user_agent,
            )
            logger.info(
                "Using local Nominatim at %s",
                settings.nominatim_base_url,
                extra={"stage": "geocode", "geocode_status": "nominatim"},
            )
    return Geocoder(client=client, cache=cache)
