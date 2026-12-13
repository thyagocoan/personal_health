# ADR-017 · Workout details and online map tiles

**Status** Accepted by the owner on 11 December 2026 (G1), with one change from the recommendations: the map default is **always show** (G1-2), not `ask`. The owner chose the fixed-view, hand-written renderer (G1-4), and approved two one-off checks: a key-names-only report of the stored workout originals (G1-10) and one live OpenStreetMap tile load with a synthetic location (G1-11). The other G1 items follow the recommendations: OSM tiles with OpenFreeMap as the documented fallback, zoom cap 15, build now on SQLite with 0007 in the PostgreSQL plan, owner-entered zones only, no route trimming, keep the 8 MiB cap. **Amended 11 Dec 2026 after security review TRAINING-02** (TRAINING-01b): "always show" is map mode `auto` as the default, with `off` and `ask` still available; the other changes are listed under [Amendment](#amendment-11-december-2026). The corrected precision statement (about 0.5–1 km for repeated views of short loops) is put back to the owner as G1-12. **G1-12 answered 11 December 2026:** after being told the corrected figure (repeated views of a short loop from home can locate it to within about 0.5–1 km, and OpenStreetMap always sees the IP address and time), the owner chose to keep "always show" (`auto`).

Design detail: [Training workouts](../architecture/TRAINING_WORKOUTS.md). Base revision `58bef77` plus the uncommitted working tree on `local/dashboard-overview`.

## Context

The owner asked for full workout details on Training, with a map and activity icons. They chose online map tiles over an offline map file or a route drawn without a map. They were told two things: the tile service sees the area of each workout they open, and the content security policy (CSP) must be loosened.

Health Auto Export already uploads the whole Version 2 workout object, and the receiver keeps all of it encrypted in the archive. That includes the route, heart-rate series, splits, laps and events when the iPad sends them. Only name, start, end and duration are shown today. Strava and the native Apple export provide no real workout data.

## Decision

1. **Derived detail.** One pure function turns each archived Version 2 workout into:
   - a typed summary;
   - an encrypted detail blob holding the route, series, splits, laps and events.

   Both stores call it. SQLite gets an additive `workout_detail` table and a count-only backfill script. PostgreSQL gets a new migration, `0007_workout_detail.sql`, with `workout_detail` and `workout_preference`. **Migration 0002 is not amended.**
2. **Routes stay application-encrypted.** No coordinate or bounding box is stored as plaintext in either backend. Summary values follow ADR-015 decision 1 (D1).
3. **Owner-only API.** `GET /v1/training/workouts` (paged list, no route data), `GET /v1/training/workouts/{ref}` (detail) and `GET`/`PUT /v1/training/preferences`.
4. **Activity icons.** Inline SVG pictograms drawn in this repository, covering 12 activity types plus a fallback, with the original name always shown.
5. **Tiles.** OpenStreetMap standard raster tiles from `https://tile.openstreetmap.org/{z}/{x}/{y}.png`, keyless. The renderer is hand-written and uses no third-party code.
6. **CSP scope.** The detail page is its own document. Only that page adds `img-src https://tile.openstreetmap.org`, and only when the map mode is not `off`. Every other page and every API response keeps today's CSP byte for byte. Tile images carry `referrerpolicy="strict-origin"`, as the OSM policy requires; the page keeps `no-referrer`. *Amended:* the middleware always assigns the CSP (see Amendment, M1).
7. **Map consent.** The owner chooses `off`, `ask` or `auto` in Profile; *amended:* the default is `auto` (always show). Tiles are requested only for the visible area of an opened workout. There is no prefetch and no retry loop. The zoom cap defaults to 15. The view is padded and snapped to the tile grid. No route data appears in any request. Without tiles, the route is drawn on a plain background.
8. **Heart-rate zones** appear only from values the owner enters. They are never derived.

## Amendment (11 December 2026)

After security review TRAINING-02 and the TRAINING-03 key report, the lead decided (TRAINING-01b). Detail is in the design sections named.

| Finding | Change |
|---|---|
| M2 | "Always show" is `auto` as the default, in one constant `DEFAULT_MAP_MODE = "auto"`. `map_mode` has no schema default in SQLite or in 0007; the application always writes it (2.7, 3.3, 4.3). |
| H1 | Training preferences live in their own `training_preference` table in `profile.sqlite3`, with their own key label `b"workout preference"`, outside `ProfileStore.save`/`update` and the profile delete path. A missing row means the default; an unreadable row fails closed (503, DEFAULT_CSP, never tiles) (3.3). |
| M1 | The middleware always assigns DEFAULT_CSP. Its only exception is TILE_CSP for the owner app, a `WORKOUT_PAGE` fullmatch, status 200 and a handler value equal to TILE_CSP. Tests assert CSP equality over all routes (3.4). This replaces "set only if absent". |
| M3 | Tiles load only after the payload, with a route, in `auto` or after **Show map**, not prerendering, page visible, map at least 25 % in view. No prefetch or prerender links (4.2). |
| M4 | The bulk `/v1/sync/details` link is removed from the detail page; no per-workout download in version 1 (5.3). |
| M5 | Route thinned to about 10,000 points before simplification, with an operation budget; `derive` runs in the thread pool (2.1, 2.5). |
| L1 | Whole-tile centre snapping; a fixed 4 × 2 tile block at every screen size (scaled down on narrow screens); zoom − 1 if the padded route does not fit; cap 15 (4.2). |
| L2–L8 | `referrerPolicy` before `src`; a loopback refusal leads to a provider switch by ADR amendment, never Referer spoofing or a proxy; hard-coded tile template and z/x/y range checks; strict `PUT` validation; backfill rules; HMAC-derived 32-hex ref and a cursor of at most 128 characters; capped decompression with the version in the associated data; free text only in the encrypted detail (2.3, 2.7, 3.1–3.4, 4.2). |
| Limits | At most 20 tiles per view and 80 per page view; each URL once; no ring or 2× tiles; resize debounced 300 ms; nothing while hidden; retry only on click, within the cap. **Hide map** per page view, not persisted, linking to Profile. The notice sits above the map and is visible at 320 px (4.2, 4.3). |
| TRAINING-03 | Accepted deviations: flattened splits with extra fields, `segments`, `laps` always `[]`, `typeCode` events, Core Training → strength, extra series and summary fields, location rules (2.4, 3.2). |

Exact policies:

- DEFAULT_CSP: `default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`
- TILE_CSP: `default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src https://tile.openstreetmap.org; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`

## Amends

| Record | Change |
|---|---|
| [ADR-002](002-local-first-privacy.md) | Scoped egress exception. The owner's browser, not the server, fetches map images from one host, and only on the workout detail page under the owner's setting. The request reveals the IP address, the viewed area and the time. The dashboard and receiver still make no outbound request. |
| [ADR-012](012-local-personal-records.md) | Archived workout originals are also derived into an encrypted detail row. Opening a detail decrypts one workout, not the archive. |
| [ADR-015](015-postgresql-qdrant-local-storage.md) | Adds migration `0007` and key purposes `pg workout detail v1` and `pg workout preference v1`. Routes are kept application-encrypted, consistent with decision 2. The same-contract rule covers the new routes, and the reset and backup cover the new tables. |
| [Project charter](../project/PROJECT_CHARTER.md) | This record is the separate egress approval the charter requires for location data. |

## Alternatives

| Alternative | Why not |
|---|---|
| Offline map file, or a route drawn without a map | Owner's choice. The route-only drawing is kept as the default view and as the fallback. |
| OpenFreeMap vector tiles with MapLibre | Best published log policy, but it needs WebGL, a worker, `connect-src` and about 1 MB of vendored code. Kept as the documented fallback. |
| CARTO, Stadia, MapTiler, Esri | Each needs an account key, which ties every tile request to the owner's identity. Some also add a logo or usage limits. |
| Leaflet 1.9.4, vendored | Viable if drag-pan is wanted. It adds third-party code, and the 2.0 line is in beta. |
| A local caching tile proxy | Turns the server into an egress point. OSM discourages proxies and prohibits offline use of its tiles. |
| Tiles allowed on the whole dashboard | Overview and the list could then load tiles. A per-page CSP enforces the limit in the browser. |
| Route points as typed PostgreSQL rows | Precise location history in plaintext, about 7.5 million rows a year at second grouping, and no query needs them |

## Consequences

- OpenStreetMap and its CDN can learn, for each workout the owner opens with the map on, which block of a few square kilometres was viewed, the IP address and the time. With `auto` as the default, that is every opened workout with a route unless the owner uses **Hide map** or chooses `ask` or `off`. **Repeated views of short loops can point to home within about 0.5–1 km.** (The accepted text said "about 1–3 km"; the review corrected it, and the owner is asked to reconfirm, G1-12.)
- OSM gives no service guarantee. It may block traffic it considers non-compliant, and whether it accepts a `127.0.0.1` origin is unverified until one live check.
- The dark theme uses a CSS filter over light tiles; OSM has no dark style.
- Uploads grow. A long workout with route and second grouping approaches the 8 MiB batch cap.
- Disk grows by about 15 MB a year for derived rows, plus the originals that are already archived.
- Map images in the browser cache reveal the viewed areas to anyone using this Windows account.

## Rollback

- **Map only.** Set the map mode to `off`; the detail page then sends DEFAULT_CSP. Or change `DEFAULT_MAP_MODE`, or stop the page handler setting TILE_CSP; the middleware then sends DEFAULT_CSP everywhere.
- **Feature.** Revert the code. SQLite ignores the extra table. In PostgreSQL, a forward migration drops the two tables. The originals in the archive are untouched.
- **Provider.** Change the tile constant and its CSP token together.

## Acceptance

- Every response on every route equals DEFAULT_CSP, except the workout detail page in `ask`, `auto` or never-set mode, which equals TILE_CSP. `off`, an unreadable preference and errors give DEFAULT_CSP.
- With the tile host intercepted, Overview and the Training list make zero tile requests. In `ask` mode, the detail page makes none until the owner clicks. In the default `auto` mode it makes none before the gates hold, and at most one 8-tile block per view, 80 per page view. After **Hide map** it makes none.
- Clearing the owner profile does not change a saved map mode.
- Every tile URL matches `^https://tile\.openstreetmap\.org/\d+/\d+/\d+\.png$`, at or below the zoom cap. The Referer is the origin only.
- A canary coordinate and a canary heart-rate value are absent from the raw SQLite file. No coordinate column exists in PostgreSQL.
- SQLite and PostgreSQL return identical list and detail payloads for the same synthetic uploads, apart from `ref`.
- At 320 and 1280 px, in light and dark themes, the attribution is visible. Missing, zero and dropped values render differently, and the offline fallback shows the route.
- Security, health-safety and code reviews pass with no open High findings.
