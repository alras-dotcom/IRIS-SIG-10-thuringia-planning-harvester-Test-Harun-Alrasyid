# IRIS-SIG-10 — Limitations, Assumptions and Operational Risks

This is a prototype harvester, not an authoritative planning register and not a
property valuation system. The following limitations are deliberate and must be
read before using the output for decisions.

## 1. Documented endpoint behavior and accessibility

### 1.1 HTTP 404 and bot protection observed

On **2026-12-02**, manual verification of the documented URL
`https://thueringen.de/bauleitplanung` returned **HTTP 404** and/or a
**Link11 WAF/CAPTCHA page**, depending on request origin and headers; it did not
serve a stable structured HTML table. The CAPTCHA variant contained the German
text:

> „Aus Sicherheitsgründen füllen Sie bitte das Captcha aus, um auf die Seite
> zuzugreifen.“

The harvester therefore:

- fails an HTTP 404 with `SourceFetchError`;
- detects Link11/CAPTCHA markers and fails with `SourceAccessBlockedError`
  instead of writing junk rows;
- does **not** attempt to solve CAPTCHAs, spoof a browser, rotate proxies or
  bypass access controls;
- supports `--mode fixture` for deterministic verification;
- documents that a production integration requires an official, licensed
  data feed or written permission from the publisher.

### 1.2 Official portals and GIS distribution

The documented URL is a citizen-portal landing page, not a stable HTML data
endpoint. The active official TLVwA page
(`https://landesverwaltungsamt.thueringen.de/bauen/raumordnung/bauleitplanung`)
is an informational/regulatory page rather than a structured HTML table of
industrial approvals. Spatial datasets are distributed through GIS services,
including:

- the **Thüringen Viewer**
  (`https://thueringenviewer.thueringen.de/thviewer/planung.html`);
- INSPIRE PLU data and WMS/Atom services published through GDI-Th /
  Geoportal Thüringen (`geomis.geoportal-th.de`,
  `geoportal.thueringen.de`).

`live` mode expects either the register table or the article-card markup
implemented in `src/parser.py`. If the real portal returns a 404, a
JavaScript application shell, or a WMS/INSPIRE-only distribution, the run will
report `SourceFetchError`, `NoPlanRowsError`, or produce zero rows. That is an
intentional fail-closed behavior. A real production deployment should prefer a
documented API/WFS/INSPIRE feed over scraping.

### 1.3 HTML fragility

- No headless browser is used. JavaScript-rendered content is invisible.
- Cell labels, column order and URL patterns can change without notice.
- `source_url` is resolved with `urljoin`; relative links are only as reliable
  as the response URL.
- The parser recognizes German labels and a limited alias list; a new label
  may be ignored even though the whole row is retained in `raw_payload`.
- The fixture is synthetic and intentionally does not claim to reproduce the
  current production DOM byte-for-byte.

## 2. A4 corridor filtering assumptions (explicit)

The task requires “industrial site approvals along the A4 corridor in
Thuringia”. There is no single authoritative machine-readable polygon or
municipality list named “A4 corridor” in the source. The harvester uses this
**explicit rule**:

1. **Industrial test (mandatory):** at least one configured keyword occurs in
   title, land-use field or notes:
   `Industriegebiet`, `Gewerbegebiet`, `GI`, `GE`, `Industriepark`,
   `Gewerbepark`, `Logistik`, `industrial`. Short tokens `GI`/`GE` require
   word boundaries to avoid matching words such as “Gemeinde”.
2. **Corridor test (one of):**
   - **Allowlist:** municipality is in
     `A4_MUNICIPALITIES` (default: Eisenach, Hörselberg-Hainich,
     Waltershausen, Gotha, Nesse-Apfelstädt, Erfurt, Nohra, Weimar, Apolda,
     Jena, Stadtroda, Hermsdorf, Gera, Ronneburg, Schmölln); **or**
   - **Spatial fallback:** for an industrial row outside the allowlist, a
     successful geocode is placed in EPSG:25832 and its distance to a
     deliberately coarse A4 centreline (`A4_CORRIDOR_COORDS`) is at most
     `CORRIDOR_BUFFER_METERS` (default 10,000 m).

Consequences:

- The allowlist is a **heuristic**, not a legal delineation. Municipal boundaries
  are not used, and a plan can be in a listed municipality but far from the A4.
- The coarse centreline is not the official road geometry. A 10 km buffer is
  wide; it may include industrial sites that are functionally not “along” the
  motorway and exclude sites just outside the buffer.
- The rule is **OR**, not AND. A plan in an allowlisted municipality is accepted
  even if its geocoded centroid is far from the A4 within that municipality.
- Geocoding uses a **municipality/place centroid**, not the plan site or parcel.
  A large municipality can produce a centroid tens of kilometres from the actual
  industrial area.
- If a non-allowlisted industrial row cannot be geocoded, it is filtered because
  proximity cannot be proven. This biases coverage toward places present in the
  geocoder and is visible in `records_filtered`, not in the approvals table.
- Names are normalized (case, prefixes such as “Stadt”, hyphens, parenthetical
  suffixes). Alternative spellings (e.g. “Schoelln” vs “Schmölln”) are handled
  only by the mock gazetteer and may fail with a real Nominatim instance.
- The filter does not impose an approval-status cutoff. “Öffentliche Auslegung”
  and “Satzung in Kraft” rows are retained with their source status because the
  task’s specified filter is industrial + corridor. A downstream legal review is
  required if only final approvals are wanted.
- “Industrial site approval” is interpreted broadly as a published
  Bebauungsplan/plan entry with industrial, commercial or logistics land use.
  It is not a building permit, environmental permit or binding approval.

All thresholds and the allowlist can be overridden by environment variables
(`A4_MUNICIPALITIES` as a JSON array, `CORRIDOR_BUFFER_METERS`) or the CLI
`--buffer-meters`; code changes are not required for calibration.

## 3. Open data and licensing (DL-DE-BY-2.0 / OSM)

The fixture is synthetic and contains no real personal data.

For real data, the following must be checked before ingestion and publication:

- **Source terms:** Thuringian administrative portals may publish under
  **Datenlizenz Deutschland – Namensnennung – Version 2.0
  (DL-DE-BY-2.0)** or another licence. DL-DE-BY-2.0 generally requires
  attribution of the provider, a licence notice and an indication of changes.
  The exact wording is source-specific.
- **GDI-Th / INSPIRE PLU:** the metadata entry observed for the Thuringian
  INSPIRE PLU dataset names **Creative Commons BY 4.0** with attribution
  “© GDI-Th”, not necessarily DL-DE-BY-2.0. Do not assume one licence applies
  to every portal, municipality or plan document.
- **Municipal documents:** individual plan PDFs, notices and attachments can
  carry separate rights. Scraping a listing does not grant redistribution
  rights for the documents behind the links.
- **Nominatim / OpenStreetMap:** geocoding results derive from OSM data
  (ODbL) and Nominatim’s usage policy. The harvester caches successful lookups
  in `iris_staging.geocode_cache`, sends a descriptive User-Agent and throttles
  requests to at least 1.1 s by default. Bulk geocoding, heavy automated use or
  redistribution of derived databases may require an OSMF agreement and
  attribution. See the Nominatim usage policy before pointing this at any
  public endpoint.
- **Personal data:** planning documents may contain names, addresses or
  objections. The harvester stores only the listing fields and raw table cells;
  a production deployment must still assess GDPR/DSGVO obligations.
- **No legal advice:** this section is an engineering checklist, not a licence
  opinion. Consult the publisher and legal counsel before operational use.

## 4. Valuation and analytical limitations

The output is a **planning-document index**, not a valuation dataset.

- No transaction prices, rents, yields, vacancy, construction costs, cadastral
  parcels, ownership or soil/contamination data are collected.
- A plan being industrial/commercial does not imply that a site is available,
  developable, permitted, serviced or valuable.
- `approval_status` and `approval_date` are copied from the source and are not
  legally verified. Source dates can be wrong; the fixture deliberately includes
  `31.02.2024` to prove rejection.
- A geocoded point is a place centroid, not the plan boundary or the parcel
  centroid. It must not be used for distance-to-property, noise, emissions or
  accessibility valuations.
- The A4 buffer is an approximate corridor indicator, not a transport,
  environmental or planning-law assessment.
- No deduplication across renamed plans, split plans or different source
  versions is attempted. `record_key` changes when the natural key changes.
- No time-series completeness guarantee: the source may omit plans, publish
  late, or remove documents.
- The output must not be used as the sole basis for investment, lending,
  insurance, permitting or compensation decisions.

## 5. Local Nominatim is an unverified external service

`NOMINATIM_BASE_URL` defaults to `http://localhost:8080`, but **no Nominatim
instance is bundled** in this repository or in `docker-compose.yml`.

- Availability, version, imported extracts, language settings, rate limits and
  result quality are entirely the operator’s responsibility.
- A Nominatim instance must be provisioned separately and imported with at
  least the relevant Thuringia/Germany extract. A localhost service that is not
  running causes `GeocodeOutcome.status = error`; allowlisted rows are then
  stored with `geom = NULL`, while non-allowlisted rows are filtered.
- The client assumes the standard Nominatim `/search?format=jsonv2` response
  shape (`lat`, `lon`, `display_name`). A proxy or a different geocoder that
  returns another schema will fail explicitly.
- The client does not validate that the returned place is in Thuringia beyond
  `countrycodes=de`; a wrong fuzzy match can place a point in another state.
  `display_name` is retained for review but is not automatically verified.
- The mock client is deterministic and intended for tests/fixtures, not for
  production geocoding. Its coordinates are municipal centroids.
- The optional `MOCK_FALLBACK_LAT`/`MOCK_FALLBACK_LON` centroid fallback is
  disabled by default; enabling it can turn an unknown place into a plausible
  but wrong point and should never be used for corridor decisions without
  review.
- The pure-Python Transverse Mercator fallback is used only when pyproj’s
  native library cannot load. The container installs pyproj and the database
  cache path uses PostGIS `ST_Transform`; nevertheless, operators should
  verify CRS behaviour in their own environment.

## 6. Idempotency scope and data lifecycle

- Idempotency is exactly “same `record_key` → one row, updated in place”.
  Re-running the same fixture twice produces 4 rows, not 8.
- `harvest_errors` is an **audit log** and intentionally accumulates one row per
  failed record per run. Two runs with one malformed row produce two error rows.
  This is not a duplicate-approval bug.
- The harvester never deletes approvals that disappear from the source. There is
  no tombstone/soft-delete model. A source removal must be handled by a separate
  reconciliation process.
- A changed title, municipality or plan reference creates a new `record_key` and
  therefore a new approval row. Old rows remain until manually retired.
- `last_run_id` records the most recent run that touched a row, not the run that
  first created it. `created_at` is preserved on update.
- If a geocode attempt fails on an update, the existing geometry is preserved
  with its previous `geocode_status`; a later successful run replaces both.
- The run is not a single all-or-nothing transaction. Each row is an independent
  autocommit unit so one bad record cannot roll back the batch. A crash can
  leave a `running` row; operators should reconcile it (see SQL 002) rather than
  assuming success.
- `(xmax = 0)` in `RETURNING` is used to distinguish insert from update. It
  relies on PostgreSQL’s system-column behaviour and should be covered by the
  PostGIS integration test when upgrading major PostgreSQL versions.

## 7. Security and deployment assumptions

- `docker-compose.yml` uses development credentials (`iris`/`iris`) and exposes
  PostgreSQL on the host. Do not use it unchanged in production.
- `DATABASE_URL`, Nominatim credentials (if any) and proxy settings belong in
  environment variables or a secret manager, never in source control.
- The container runs as a non-root user (UID 10001). Named volumes are used so
  the non-root user can write evidence without host-permission surprises.
- The harvester has no authentication layer; it is a batch job, not an API.
- Network egress should be restricted to the approved source and the local
  Nominatim service. Do not point it at public endpoints without permission and
  rate-limit review.
- `CREATE EXTENSION postgis` requires appropriate database privileges. The
  compose database user is a superuser for local verification only.

## 8. Known gaps deliberately left out of scope

- No scheduler/orchestrator (cron, Airflow, Kubernetes CronJob) is included.
- No alerting, metrics endpoint, dead-letter replay UI or secret manager.
- No automated legal-license acceptance or attribution rendering.
- No incremental "changed since" harvesting; every run parses the full fixture
  or response.
- No OCR/PDF parsing of the linked plan documents.
- No cross-source reconciliation with GDI-Th/INSPIRE geometries.
- No guarantee that the documented URL remains reachable or that its terms
  permit automated access. The fixture path is the reproducible verification
  path of record for this submission.
