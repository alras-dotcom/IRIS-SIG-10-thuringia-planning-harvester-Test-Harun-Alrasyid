# IRIS-SIG-10 — Thuringia Citizen Portal Planning Harvester

**Task:** IRIS-SIG-10 · Thuringia Citizen Portal Planning Harvester  
**Integration pattern:** B — HTML scraping/parsing (BeautifulSoup 4 + lxml)  
**Priority:** P1 (Thuringia)  
**Objective:** filter industrial site plans along the A4 corridor in Thuringia
and persist them idempotently in PostgreSQL 16 / PostGIS 3.4, schema
`iris_staging`.

Documented source: <https://thueringen.de/bauleitplanung>

> On 2026-12-02, requests to the documented URL returned HTTP 404 and/or a
> Link11 WAF/CAPTCHA page depending on request origin and headers; it did not
> serve a stable structured HTML table. The active official TLVwA page
> (<https://landesverwaltungsamt.thueringen.de/bauen/raumordnung/bauleitplanung>)
> is informational/regulatory, and spatial datasets are published through GIS
> services such as the Thüringen Viewer
> (<https://thueringenviewer.thueringen.de/thviewer/planung.html>) and
> GDI-Th/INSPIRE PLU. The submission is therefore fully runnable and verifiable
> **offline** with the bundled fixture; live HTTP mode fails closed with a clear
> diagnostic. See [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md).

---

## 1. What it does

1. Fetches HTML from a live URL **or** reads a bundled fixture.
2. Parses the planning register table (or article cards) with BeautifulSoup/lxml.
3. Applies the documented industrial keyword rule and A4 corridor rule.
4. Geocodes the location through a configurable local Nominatim service, or a
   deterministic mock in fixture mode.
5. Projects WGS84 to **EPSG:25832** with pyproj (PostGIS `ST_Transform` is used
   by the geocode-cache write path).
6. Validates every record with Pydantic v2.
7. Upserts with `INSERT … ON CONFLICT (record_key) DO UPDATE`, so a second run
   on the same input creates **zero duplicate rows**.
8. Quarantines malformed rows in `iris_staging.harvest_errors` and keeps going.
9. Emits structured JSON logs and optional `--output-json` evidence.

### Architecture

```
┌────────────────────┐      ┌──────────────────────┐
│ fixture HTML       │      │ live HTTP fetch      │
│ (offline, default) │      │ timeout + retries    │
└─────────┬──────────┘      └──────────┬───────────┘
          └──────────────┬─────────────┘
                         ▼
             src/parser.py  (BeautifulSoup/lxml)
             industrial + A4 allowlist
                         │
             ┌───────────┴────────────┐
             │ spatial fallback       │
             │ (10 km A4 buffer)      │
             └───────────┬────────────┘
                         ▼
             src/geocoder.py (Nominatim/mock + cache + pyproj)
                         ▼
             src/models.py (Pydantic validation)
                         ▼
             src/db.py (iris_staging + ON CONFLICT)
                         ▼
   harvest_runs · approvals · geocode_cache · harvest_errors
```

---

## 2. Repository layout

```text
IRIS-SIG-10-thuringia-planning-harvester/
├── .devcontainer/
│   └── devcontainer.json
├── .github/
│   └── workflows/
│       └── ci.yml
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── requirements-dev.txt
├── pytest.ini
├── .dockerignore
├── .env.example
├── .gitignore
├── README.md
├── evidence/
│   └── .gitkeep
├── sql/
│   ├── 001_init_iris_staging.sql
│   └── 002_sample_queries.sql
├── src/
│   ├── __init__.py
│   ├── config.py
│   ├── models.py
│   ├── parser.py
│   ├── geocoder.py
│   ├── db.py
│   └── main.py
├── tests/
│   ├── fixtures/
│   │   └── thuringia_bauleitplanung_sample.html
│   └── test_smoke.py
└── docs/
    ├── schema_mapping.md
    └── LIMITATIONS.md
```

---

## 3. Docker quick start (PostGIS 16-3.4 + harvester)

Requirements: Docker Engine 24+ / Docker Desktop with Compose v2.

```bash
# Build, start PostGIS, apply the schema and run the fixture TWICE.
# The second run is the built-in idempotency proof.
# --abort-on-container-exit makes the command return when the one-shot
# harvester finishes instead of staying attached to the long-running db.
docker compose up --build --abort-on-container-exit --exit-code-from harvester harvester

# Copy both evidence JSON files out of the named volume.
docker compose cp harvester:/app/evidence/run1.json ./evidence/run1.json
docker compose cp harvester:/app/evidence/run2.json ./evidence/run2.json

# Make sure PostGIS is running, then run the verification SQL
# (row counts, SRID, duplicates, errors).
docker compose up -d db
docker compose exec db psql -U iris -d iris -f /sql/002_sample_queries.sql
```

Expected compose result:

| Counter | Run 1 | Run 2 |
|---|---:|---:|
| `records_fetched` | 8 | 8 |
| `records_filtered` | 3 | 3 |
| `records_accepted` | 4 | 4 |
| `records_inserted` | 4 | **0** |
| `records_updated` | 0 | **4** |
| `records_rejected` | 1 | 1 |
| approvals table rows | 4 | **4** (no duplicates) |
| `harvest_errors` rows | 1 | 2 (audit history) |

### GitHub Codespaces (VS Code in the browser or desktop)

The repository includes `.devcontainer/devcontainer.json`. It starts Python
3.12 with Docker-in-Docker, so the whole Compose proof runs inside a GitHub
Codespace without installing Docker locally.

1. Push the repository to GitHub.
2. On the repository page choose **Code → Codespaces → Create codespace on main**.
3. Wait until the container is built and `postCreateCommand` finishes.
4. In the Codespaces terminal run:

```bash
docker compose up --build --abort-on-container-exit --exit-code-from harvester harvester
mkdir -p evidence
docker compose cp harvester:/app/evidence/run1.json evidence/run1.json
docker compose cp harvester:/app/evidence/run2.json evidence/run2.json
docker compose up -d db
docker compose exec db psql -U iris -d iris -f /sql/002_sample_queries.sql \
  | tee evidence/postgis_queries.txt
```

5. Download `evidence/run1.json`, `evidence/run2.json` and
   `evidence/postgis_queries.txt` from the VS Code Explorer
   (right-click → **Download**).

The included GitHub Actions workflow `.github/workflows/ci.yml` performs the
same PostGIS proof automatically on every push to `main` and uploads the
evidence files as workflow artifacts.

### Stop and clean up

Stop and remove containers while keeping volumes:

```bash
docker compose down
```

Remove the database volume as well (fresh start):

```bash
docker compose down -v
```

### Standalone image smoke run (no database)

```bash
docker build -t iris-sig-10 .
docker run --rm iris-sig-10
# default CMD: fixture + dry-run, writes /app/evidence/dry_run.json
```

### Docker test target

```bash
docker build --target test -t iris-sig-10-test .
docker run --rm iris-sig-10-test
# 11 passed, 1 skipped (PostGIS integration is gated by env)
```

### Run the PostGIS integration test in Docker

`pytest` is installed only in the `test` stage, so the integration test uses the
dedicated `harvester-test` service, which builds that target:

```bash
docker compose --profile test run --rm --build harvester-test
```

The service command is `python -m pytest -q -m integration`; `RUN_DB_TESTS=1`
and `TEST_DATABASE_URL` are already set in `docker-compose.yml`. The equivalent
explicit form is:

```bash
docker compose --profile test run --rm --build harvester-test \
  python -m pytest -q -m integration
```

The integration test **truncates** the four `iris_staging` tables in the
compose database. Run it only after capturing the two-run evidence, or rerun the
harvest proof afterwards to restore the documented database state.

---

## 4. Local run (without Docker)

Python 3.11+ (tested on 3.12).

```bash
# Linux/macOS
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# Windows PowerShell
# python -m venv .venv
# .\.venv\Scripts\Activate.ps1
# pip install -r requirements-dev.txt
```

### Offline fixture + dry run (no PostgreSQL needed)

```bash
python -m src.main --mode fixture --dry-run --output-json evidence/dry_run.json
```

### Offline fixture against PostgreSQL/PostGIS

Start only the compose database (or provide your own PostgreSQL 16 + PostGIS
3.4 instance and `DATABASE_URL`):

```bash
docker compose up -d db
export DATABASE_URL=postgresql://iris:iris@localhost:5432/iris   # Linux/macOS
# $env:DATABASE_URL = "postgresql://iris:iris@localhost:5432/iris" # PowerShell

python -m src.main --init-db --mode fixture --output-json evidence/run1.json
python -m src.main --mode fixture --output-json evidence/run2.json
```

`--init-db` applies `sql/001_init_iris_staging.sql` and then continues with the
harvest. It is safe to re-run; the SQL is idempotent.

### Live mode

```bash
# A local Nominatim must already be running and imported with Thuringia data.
export NOMINATIM_BASE_URL=http://localhost:8080
python -m src.main --mode live --geocoder nominatim --output-json evidence/live.json
```

If the source returns HTTP 404 or a CAPTCHA/WAF page, the run exits with status
`failed` and an actionable diagnostic; it does not bypass the protection. The
active TLVwA page is informational/regulatory, and spatial datasets are served
through GIS services, so production integration should use an official
API/WFS/INSPIRE feed rather than scrape the landing page.

### Tests

```bash
pytest -q
# 11 passed, 1 skipped (integration test requires RUN_DB_TESTS=1)
```

Optional PostGIS integration (destructive on the target database):

```bash
RUN_DB_TESTS=1 \
TEST_DATABASE_URL=postgresql://iris:iris@localhost:5432/iris \
pytest -q -m integration
```

---

## 5. CLI reference

```text
python -m src.main [options]

  --mode {fixture,live}       fixture (default) or live HTTP fetch
  --fixture PATH              offline HTML path (relative to repo root)
  --source-url URL            override SOURCE_URL for this run
  --database-url URL          override DATABASE_URL for this run
  --geocoder {auto,mock,nominatim}
                              auto = mock in fixture, nominatim in live
  --buffer-meters METRES      A4 spatial buffer (default 10000)
  --init-db                   apply sql/001, then continue
  --dry-run                   parse/filter/geocode/validate, no DB writes
  --output-json PATH          write HarvestSummary JSON; "-" = stdout
  --log-level {DEBUG,INFO,WARNING,ERROR}
```

Exit codes: `0` success/partial/expected dry-run, `1` failed run, `2`
configuration or database bootstrap failure.

---

## 6. Configuration

All values can be set via environment variables (and `.env`). CLI flags win for
a single run.

| Variable | Default | Purpose |
|---|---|---|
| `TASK_ID` | `IRIS-SIG-10` | Audit task identifier. |
| `SOURCE_URL` | `https://thueringen.de/bauleitplanung` | Documented source URL; observed 404/WAF, not a stable HTML table. |
| `DATABASE_URL` | `postgresql://iris:iris@localhost:5432/iris` | PostgreSQL/PostGIS DSN. |
| `MODE` | `fixture` | Default harvest mode. |
| `FIXTURE_PATH` | `tests/fixtures/thuringia_bauleitplanung_sample.html` | Fixture. |
| `HTTP_TIMEOUT_SECONDS` | `30` | Live fetch timeout. |
| `HTTP_RETRIES` | `3` | Live fetch retries (429/5xx, connect/read). |
| `HTTP_BACKOFF_SECONDS` | `1.5` | Exponential backoff base. |
| `NOMINATIM_BASE_URL` | `http://localhost:8080` | Local Nominatim root. |
| `NOMINATIM_TIMEOUT_SECONDS` | `10` | Geocoder timeout. |
| `NOMINATIM_RETRIES` | `3` | Geocoder retries. |
| `NOMINATIM_MIN_INTERVAL_SECONDS` | `1.1` | Usage-policy throttle. |
| `GEOCODER_MODE` | `auto` | `auto`, `mock`, or `nominatim`. |
| `CORRIDOR_BUFFER_METERS` | `10000` | A4 spatial fallback buffer. |
| `A4_MUNICIPALITIES` | documented allowlist | JSON array override. |
| `LOG_LEVEL` | `INFO` | Structured log level. |
| `MOCK_FALLBACK_LAT/LON` | unset | Optional mock centroid fallback. |

See `.env.example`.

---

## 7. Filtering rule (explicit assumption)

A row is accepted only if:

1. **Industrial:** title, land-use or notes contain one of
   `Industriegebiet`, `Gewerbegebiet`, `GI`, `GE`, `Industriepark`,
   `Gewerbepark`, `Logistik`, `industrial` (short tokens are word-boundary
   matched); **and**
2. **A4 corridor:** the municipality is on the documented allowlist
   (`Eisenach`, `Hörselberg-Hainich`, `Waltershausen`, `Gotha`,
   `Nesse-Apfelstädt`, `Erfurt`, `Nohra`, `Weimar`, `Apolda`, `Jena`,
   `Stadtroda`, `Hermsdorf`, `Gera`, `Ronneburg`, `Schmölln`) **or** the
   geocoded point is within `CORRIDOR_BUFFER_METERS` of the coarse A4
   centreline.

The allowlist is a heuristic, not a legal boundary. See
[`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) §2 and
[`docs/schema_mapping.md`](docs/schema_mapping.md) §3–§4.

---

## 8. Database schema

Created by `sql/001_init_iris_staging.sql`:

- `iris_staging.harvest_runs` — run UUID, counters, status, timestamps.
- `iris_staging.thuringia_industrial_approvals` — normalized records,
  `record_key VARCHAR(64) UNIQUE`, `geom GEOMETRY(Point,25832)`, GiST index.
- `iris_staging.geocode_cache` — `query_text` PK, WGS84 + EPSG:25832, display
  name.
- `iris_staging.harvest_errors` — quarantined parse/validation/db failures.

All writes are schema-qualified. The GiST index is
`idx_tia_geom_gist`; the idempotency constraint is the unique `record_key`.

Full mapping and sample SQL: [`docs/schema_mapping.md`](docs/schema_mapping.md).

---

## 9. Verification Evidence

All values below are taken from the checked-in evidence files:
[`evidence/run1.json`](evidence/run1.json),
[`evidence/run2.json`](evidence/run2.json), and
[`evidence/postgis_queries.txt`](evidence/postgis_queries.txt).

### 9.1 Harvest counters

| Check | Run 1 observed | Run 2 observed |
|---|---:|---:|
| HTML data rows discovered | 8 | 8 |
| Industrial + A4 accepted | 4 | 4 |
| Filtered (non-industrial / non-A4) | 3 | 3 |
| Inserted | 4 | 0 |
| Updated | 0 | 4 |
| Rejected / quarantined | 1 | 1 |
| Harvester status | `partial` | `partial` |

Both runs are `partial` because the fixture deliberately contains the invalid
date `31.02.2024`; the other seven rows continue through the batch.

### 9.2 Database state after both runs

From `evidence/postgis_queries.txt`:

| Check | Observed | Expected |
|---|---:|---:|
| `thuringia_industrial_approvals` rows | 4 | 4 |
| Distinct `record_key` values | 4 | 4 |
| Duplicate `record_key` rows | 0 | 0 |
| Geometries with SRID 25832 | 4 / 4 | 4 / 4 |
| Wrong SRID | 0 | 0 |
| Invalid geometries | 0 | 0 |
| `harvest_runs` rows | 2 | 2 |
| `harvest_errors` rows | 2 | 2 |
| `geocode_cache` rows | 7 | 7 |
| Approvals without a run | 0 | 0 |
| Errors without a run | 0 | 0 |
| Rows violating the filter contract | 0 | 0 |

The two `harvest_errors` rows are the expected audit history: one rejected
`31.02.2024` row per run, both at stage `validate`.

### 9.3 Idempotency proof

```text
Run 1: records_inserted = 4, records_updated = 0
Run 2: records_inserted = 0, records_updated = 4
SELECT count(*) AS rows, count(DISTINCT record_key) AS keys
  FROM iris_staging.thuringia_industrial_approvals;
-- observed: rows = 4, keys = 4
```

### 9.4 Validation evidence

The fixture row `BP 064/2024` contains `31.02.2024`. Observed in
`evidence/postgis_queries.txt`:

```text
stage       = validate
record_ref  = plan-2024-064
message     = Ungültiges Kalenderdatum: '31.02.2024'
rows        = 2 (one per run)
```

The other seven rows continue through the batch; the run status is `partial`,
not `failed`.

### 9.5 SRID / geometry evidence

```text
rows_total=4, rows_with_geometry=4, wrong_srid=0, invalid_geometry=0
easting  = 592342.78 … 657986.22
northing = 5645471.12 … 5648991.71
```

### 9.6 Artifacts

- `evidence/run1.json`, `evidence/run2.json`
- `evidence/postgis_queries.txt`
- `docker compose logs harvester` (structured JSON)
- `pytest -q` output

---

## 10. Verification status of this submission

- Offline pytest suite: **11 passed, 1 skipped** (the skipped test is the
  optional destructive PostGIS integration test, gated by `RUN_DB_TESTS=1`).
- Docker PostGIS integration target (`harvester-test`): **1 passed, 11
  deselected**.
- Fixture dry-run: **8 fetched, 3 filtered, 4 accepted, 1 rejected**; the
  rejected row is the intentionally impossible `31.02.2024` date.
- In-memory two-run test: **4 inserted / 0 updated**, then **0 inserted /
  4 updated**, with exactly 4 distinct `record_key` values.
- PostGIS/Docker proof executed on 2026-12-02 with Docker Desktop 29.10.1 and
  `postgis/postgis:16-3.4`: run 1 inserted **4** rows and updated **0**; run 2
  inserted **0** and updated the same **4** rows. The approvals table stayed at
  **4** rows with **0** duplicate `record_key` values, `harvest_errors` held
  **2** audit rows (one rejected date per run), and `geocode_cache` held
  **7** rows. All 4 geometries were valid EPSG:25832.
- Evidence files from that run: [`evidence/run1.json`](evidence/run1.json),
  [`evidence/run2.json`](evidence/run2.json) and
  [`evidence/postgis_queries.txt`](evidence/postgis_queries.txt). The included
  GitHub Actions workflow (`postgis-proof`) repeats the same proof in the cloud
  and uploads those artifacts to the workflow run.

---

## 11. License and attribution

The bundled fixture is synthetic and contains no real personal data. Real-source
data, GDI-Th/INSPIRE PLU data, plan documents and Nominatim/OSM results have
their own terms, including DL-DE-BY-2.0 attribution obligations and the
Nominatim usage policy. See [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) §3.
This repository is an engineering prototype, not legal, planning or valuation
advice.
