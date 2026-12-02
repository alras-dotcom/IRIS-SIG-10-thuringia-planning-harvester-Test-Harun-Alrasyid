# IRIS-SIG-10 — Schema Mapping and Normalization

This document is the contract between the HTML source, the Pydantic models and
the four PostgreSQL/PostGIS tables in schema `iris_staging`.

## 1. Pipeline at a glance

```
fixture HTML / live HTTP
        │
        ▼
src.parser.parse_html()          → RawPlanEntry[] + ParseIssue[]
        │
        ├─ industrial keyword rule (title + Nutzungsart + Hinweis)
        ├─ A4 municipality allowlist
        └─ spatial fallback for industrial rows not on the allowlist
        │
        ▼
src.geocoder.Geocoder            → WGS84 + EPSG:25832 + geocode_status
        │
        ▼
src.models.NormalizedApproval    → Pydantic validation
        │
        ▼
src.db.PostgresRepository        → iris_staging.* (ON CONFLICT record_key)
```

Rows rejected before validation (not industrial, or outside the A4 corridor)
are counted in `harvest_runs.records_filtered`. Rows that pass filtering but
fail parsing/validation/persistence are counted in `records_rejected` and
copied to `iris_staging.harvest_errors`.

## 2. Source HTML contract

The fixture and parser support two layouts used by German planning registers:

1. **Register table** — `table#bauleitplanung` or `table.bauleitplanung`.
   Cells are labelled with `data-label`, `data-field` or `<th>` text.
2. **Card list** — `article.plan-entry` with `<dl><dt>Label</dt><dd>Value</dd>`
   pairs, `[data-field]` elements, or `data-municipality` attributes.

The sample fixture uses the table layout:

```html
<tr class="plan-row" data-plan-id="plan-2024-041">
  <td data-label="Aktenzeichen">BP 041/2024</td>
  <td data-label="Vorhaben">Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“</td>
  <td data-label="Gemeinde">Eisenach</td>
  <td data-label="Landkreis">Wartburgkreis</td>
  <td data-label="Nutzungsart">Gewerbegebiet (GE)</td>
  <td data-label="Status">Genehmigt</td>
  <td data-label="Beschlossen am">14.03.2024</td>
  <td data-label="Ort">Eisenach, Thüringen</td>
  <td data-label="Hinweis">Erweiterung bestehender Gewerbeflächen …</td>
  <td data-label="Quelle"><a href="/bauleitplanung/plan/2024-041">Planunterlagen</a></td>
</tr>
```

## 3. HTML field → normalized model → database column

| HTML label (aliases) | Raw parser key | Pydantic field | `iris_staging.thuringia_industrial_approvals` column | Type | Notes |
|---|---|---|---|---|---|
| `Aktenzeichen` (`Plan-Referenz`, `Plan-Nr.`, `Verfahrensnummer`) | `plan_reference` | `plan_reference` | `plan_reference` | `TEXT` | Optional; retained as source spelling. |
| `Vorhaben` (`Titel`, `Planbezeichnung`, `Planname`) | `title` | `title` | `title` | `TEXT NOT NULL` | Required; blank rows are quarantined. |
| `Gemeinde` (`Stadt`, `Kommune`) | `municipality` | `municipality` | `municipality` | `TEXT NOT NULL` | Required; used for the A4 allowlist. |
| `Landkreis` (`Kreis`) | `district` | `district` | `district` | `TEXT` | Informational. |
| `Nutzungsart` (`Art der Nutzung`, `Planart`) | `land_use_raw` + derived `land_use_category` | `land_use_category` | `land_use_category` | `TEXT` | Derived: `GI`, `GE`, `LOGISTIK`, `INDUSTRIAL`, `OTHER`. |
| `Status` (`Verfahrensstatus`) | `approval_status` | `approval_status` | `approval_status` | `TEXT` | Source status is preserved verbatim; no silent legal reinterpretation. |
| `Beschlossen am` (`Datum`, `Inkrafttreten`, `Genehmigt am`) | `approval_date_raw` | `approval_date` | `approval_date` | `DATE` | ISO, `DD.MM.YYYY` and `D. Monat YYYY` accepted. Impossible dates fail validation. |
| `Ort` (`Lage`, `Standort`, `Adresse`) | `location_query` | `location_query` | `location_query` | `TEXT` | `", Deutschland"` appended if absent; sent to Nominatim. |
| `Hinweis` (`Bemerkung`, `Beschreibung`) | `notes` | — | `raw_payload` | `JSONB` | Used for keyword matching and provenance. |
| `Quelle` anchor `href` | `source_url` (absolute) | `source_url` | `source_url` | `TEXT NOT NULL` | `urljoin` against the response URL. |
| `data-plan-id` | `row_ref` | — | `raw_payload.row_ref` | `JSONB` | Stable within one HTML page; not globally unique. |
| — | computed industrial keywords | — | `corridor_match_reason` | `TEXT` | `municipality_allowlist:<name>` or `spatial_proximity_a4:distance_m=…`. |
| — | geocoder result | `geom_25832`, `lat_wgs84`, `lon_wgs84` | `geom` (`GEOMETRY(Point,25832)`) | PostGIS | WGS84 → EPSG:25832 by pyproj (or PostGIS in `geocode_cache`). |
| — | geocoder outcome | `geocode_status` | `geocode_status` | `TEXT` | `mock`, `ok`, `cached`, `fallback`, `not_found`, `error`, `disabled`. |
| — | whole row | `raw_payload` | `raw_payload` | `JSONB NOT NULL` | Lossless cells + canonical fields + filter/geocode enrichment. |
| — | SHA-256 natural key | `record_key` | `record_key` | `VARCHAR(64) UNIQUE` | `ON CONFLICT` target. |
| — | run UUID | — | `last_run_id` | `UUID FK` | References `harvest_runs.run_id`. |

### Land-use derivation

| Source text contains | `land_use_category` |
|---|---|
| `Industrie…`, token `GI` | `GI` |
| `Gewerbe…`, token `GE` | `GE` |
| `Logistik…` | `LOGISTIK` |
| `industrial` | `INDUSTRIAL` |
| anything else (e.g. `WA`, `Wohngebiet`) | `OTHER` |

The industrial filter evaluates the **title + land-use + notes** together, not
only the derived category. This catches titles such as
`"Logistikzentrum Gotha-Süd"` even when the source category is
`"Sondergebiet Logistik"`.

## 4. Record key and idempotency

```python
record_key = sha256(
    normalize(plan_reference) + "|" +
    normalize(municipality)  + "|" +
    normalize(title)
).hexdigest()
```

`normalize()` applies NFKC, case-folding, punctuation cleanup and whitespace
collapsing. The result is always 64 lowercase hexadecimal characters.

Why this key:

- plan reference alone is not unique across Thuringian municipalities;
- title alone changes between plan versions;
- the combination is stable for the same published plan and makes re-runs
  idempotent;
- a renamed plan intentionally produces a new record (see
  `docs/LIMITATIONS.md`).

The write path:

```sql
INSERT INTO iris_staging.thuringia_industrial_approvals (...) VALUES (...)
ON CONFLICT (record_key) DO UPDATE
   SET last_run_id = EXCLUDED.last_run_id,
       title = EXCLUDED.title,
       ...
       geom = COALESCE(EXCLUDED.geom, t.geom),
       raw_payload = EXCLUDED.raw_payload,
       updated_at = now()
RETURNING (xmax = 0) AS was_inserted;
```

`xmax = 0` is PostgreSQL's documented-in-practice way to distinguish a fresh
INSERT from an ON CONFLICT UPDATE in `RETURNING`; it avoids a race-prone
`SELECT` before the write. Both cases still leave exactly one row per
`record_key`.

## 5. Sample raw parser output

```json
{
  "row_ref": "plan-2024-041",
  "page_url": "https://thueringen.de/bauleitplanung",
  "source_url": "https://thueringen.de/bauleitplanung/plan/2024-041",
  "plan_reference": "BP 041/2024",
  "title": "Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“",
  "municipality": "Eisenach",
  "district": "Wartburgkreis",
  "land_use_raw": "Gewerbegebiet (GE)",
  "land_use_category": "GE",
  "approval_status": "Genehmigt",
  "approval_date_raw": "14.03.2024",
  "location_query": "Eisenach, Thüringen, Deutschland",
  "notes": "Erweiterung bestehender Gewerbeflächen; verkehrliche Erschließung über die B 19.",
  "raw_payload": {
    "row_ref": "plan-2024-041",
    "page_url": "https://thueringen.de/bauleitplanung",
    "html_classes": ["plan-row"],
    "fields": {
      "plan_reference": "BP 041/2024",
      "title": "Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“",
      "municipality": "Eisenach",
      "district": "Wartburgkreis",
      "land_use_raw": "Gewerbegebiet (GE)",
      "approval_status": "Genehmigt",
      "approval_date": "14.03.2024",
      "location": "Eisenach, Thüringen",
      "notes": "Erweiterung bestehender Gewerbeflächen; verkehrliche Erschließung über die B 19.",
      "source_url": "Planunterlagen"
    },
    "cells": {
      "Aktenzeichen": "BP 041/2024",
      "Vorhaben": "Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“",
      "Gemeinde": "Eisenach",
      "Landkreis": "Wartburgkreis",
      "Nutzungsart": "Gewerbegebiet (GE)",
      "Status": "Genehmigt",
      "Beschlossen am": "14.03.2024",
      "Ort": "Eisenach, Thüringen",
      "Hinweis": "Erweiterung bestehender Gewerbeflächen; verkehrliche Erschließung über die B 19.",
      "Quelle": "Planunterlagen"
    }
  }
}
```

## 6. Sample normalized record

```json
{
  "record_key": "18b43d3b3589d67fa51a0505d0228cf971b645c91fd10305ed2b155fb1cec194",
  "plan_reference": "BP 041/2024",
  "title": "Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“",
  "municipality": "Eisenach",
  "district": "Wartburgkreis",
  "land_use_category": "GE",
  "corridor_match_reason": "municipality_allowlist:Eisenach",
  "approval_status": "Genehmigt",
  "approval_date": "2024-03-14",
  "source_url": "https://thueringen.de/bauleitplanung/plan/2024-041",
  "location_query": "Eisenach, Thüringen, Deutschland",
  "geom_25832": [592342.784, 5647823.804],
  "lat_wgs84": 50.9746,
  "lon_wgs84": 10.3153,
  "geocode_status": "mock",
  "raw_payload": {
    "filter": {
      "industrial_keywords": ["Gewerbegebiet", "GE"],
      "municipality_allowlist": true,
      "corridor_match_reason": "municipality_allowlist:Eisenach",
      "geocode_status": "mock"
    }
  }
}
```

The EWKT representation written/displayed by the application is:

```text
SRID=25832;POINT(592342.784 5647823.804)
```

## 7. Sample SQL insert/upsert

```sql
INSERT INTO iris_staging.thuringia_industrial_approvals AS t (
    record_key, last_run_id, plan_reference, title, municipality, district,
    land_use_category, corridor_match_reason, approval_status, approval_date,
    source_url, location_query, geom, geocode_status, raw_payload
) VALUES (
    '18b43d3b3589d67fa51a0505d0228cf971b645c91fd10305ed2b155fb1cec194',
    '00000000-0000-0000-0000-000000000001',
    'BP 041/2024',
    'Bebauungsplan Nr. 12 „Gewerbegebiet Eisenach-Nord“',
    'Eisenach',
    'Wartburgkreis',
    'GE',
    'municipality_allowlist:Eisenach',
    'Genehmigt',
    DATE '2024-03-14',
    'https://thueringen.de/bauleitplanung/plan/2024-041',
    'Eisenach, Thüringen, Deutschland',
    ST_SetSRID(ST_MakePoint(592342.784, 5647823.804), 25832),
    'mock',
    '{"filter": {"industrial_keywords": ["Gewerbegebiet", "GE"]}}'::jsonb
)
ON CONFLICT (record_key) DO UPDATE
   SET last_run_id = EXCLUDED.last_run_id,
       geom = COALESCE(EXCLUDED.geom, t.geom),
       updated_at = now()
RETURNING (xmax = 0) AS was_inserted;
```

### Expected table after two fixture runs

| municipality | plan_reference | land_use | approval_date | corridor reason | EPSG:25832 point |
|---|---|---|---|---|---|
| Eisenach | BP 041/2024 | GE | 2024-03-14 | `municipality_allowlist:Eisenach` | `POINT(592342.784 5647823.804)` |
| Hörselberg-Hainich | BP 118/2023 | GI | 2023-11-09 | `municipality_allowlist:Hörselberg-Hainich` | `POINT(602952.370 5648991.712)` |
| Gotha | BP 077/2024 | LOGISTIK | 2024-05-22 | `municipality_allowlist:Gotha` | `POINT(620738.033 5645471.123)` |
| Nohra | BP 009/2024 | GE | 2024-06-03 | `municipality_allowlist:Nohra` | `POINT(657986.219 5648531.983)` |

All four rows have `ST_SRID(geom) = 25832`. The GiST index
`idx_tia_geom_gist` serves proximity queries such as:

```sql
SELECT title, municipality
FROM iris_staging.thuringia_industrial_approvals
WHERE ST_DWithin(
    geom,
    ST_Transform(ST_SetSRID(ST_MakePoint(11.0299, 50.9848), 4326), 25832),
    10000
);
```

(For a production query, build the comparison point once in EPSG:25832 rather
than transforming per row.)

## 8. Error mapping

| Failure | Stage in `harvest_errors` | Counted in `records_rejected` | Batch continues |
|---|---|---|---|
| Missing title/municipality in a discoverable row | `parse` | yes | yes |
| Impossible date, blank required field, invalid URL | `validate` | yes | yes |
| Per-record SQL error | `db` | yes | yes |
| Unexpected row-level exception | `process` | yes | yes |
| Source CAPTCHA / HTTP failure | `fetch` | no (fatal run) | run ends `failed` |
| Unknown HTML markup / zero rows | `parse` | no (fatal run) | run ends `failed` |
| Geocoder failure on an allowlisted row | not an error row | no | row is stored with `geom = NULL` and `geocode_status = error/not_found` |
| Geocoder failure on a non-allowlisted row | not an error row | no | row is filtered because proximity cannot be proven |

`harvest_errors.raw_snippet` stores the source fields and validation detail so
an operator can repair and replay the record manually.

## 9. Schema isolation

Every harvester read/write uses a fully qualified name:

- `iris_staging.harvest_runs`
- `iris_staging.thuringia_industrial_approvals`
- `iris_staging.geocode_cache`
- `iris_staging.harvest_errors`

There is no `search_path` dependency other than the PostGIS extension itself.
The only object created outside `iris_staging` is `CREATE EXTENSION postgis`.
