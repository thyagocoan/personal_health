# Training: workout details, activity icons and an online map

**Status** Accepted by the owner on 11 December 2026 (G1), with the map default **always show**: map mode `auto` is the default, and `off` and `ask` remain available. **Amended on 11 December 2026** after security review TRAINING-02 and the TRAINING-03 key report (TRAINING-01b); the amended items are listed in [ADR-017](../adr/017-workout-details-and-online-map-tiles.md) under "Amendment".
**Base** `58bef77` plus the uncommitted working tree on `local/dashboard-overview`, read on 11 December.
**Task** TRAINING-01 (PLAN/DESIGN), amended by TRAINING-01b. Only TRAINING-03 (`src/api/workout_detail.py`) exists, uncommitted; nothing else here is built.

**Owner request (11 December 2026).** The owner asked to expand Training beyond the workout list, with:

- a map and all the details of each workout;
- icons for running, walking, weight training, swimming, cycling and similar activities.

Settled by the owner:

- **Online map tiles**, rather than an offline map file or a route drawn without a map. The owner was told that the tile service sees the area of every workout opened, and that the content security policy (CSP) must be loosened.
- **Visual style.** The approved Apple Health style in light and dark themes: `src/api/health_ui.css` and `docs/design/redesign-phase1/`.

Related: [ADR-002](../adr/002-local-first-privacy.md), [ADR-012](../adr/012-local-personal-records.md), [ADR-015](../adr/015-postgresql-qdrant-local-storage.md), [LOCAL_STORAGE](LOCAL_STORAGE.md), [HEALTH_AUTO_EXPORT](HEALTH_AUTO_EXPORT.md), [WEARABLE_IMPORTS](WEARABLE_IMPORTS.md).

---

## 1. What exists today

### 1.1 Sources

| Source | Path into the live companion | Status for workouts |
|---|---|---|
| Health Auto Export (iPad) → receiver `:8743` | `local_sync.py:326-332` → `apple_daily_totals.receive_apple_export` (`apple_daily_totals.py:107-130`) → `apple_full_export.parse_full_export` (`apple_full_export.py:230-273`) → `SyncStore.save` (`sync_store.py:326-405`) | **The only live source.** |
| Same upload to the paused mobile container | `mobile_health.py:143-147`, same parser and `SyncStore` | Paused. Exposes only `workout_count` (`mobile_health.py:58`). Not changed here. |
| Apple Health native export (`export.zip`) | `wearables.py:290-319`, `_parse_apple_xml` `:209-247` | **Synthetic workspace only.** Needs `synthetic="true"` on the root (`wearables.py:232-233`). Accepts only `export.xml` inside the ZIP and rejects every other member (`:309-312`), so `workout-routes/*.gpx` cannot enter. Reads only `Workout` attributes at depth 2 (`:234-238`), so `WorkoutStatistics`, `WorkoutEvent` and `WorkoutRoute` children are ignored. Maps 9 activity types (`:63-73`). Capped at 8 MiB (`:22`), far below a real export. |
| Strava activity files | `strava_activity_file.parse_activity_file` (`strava_activity_file.py:200-225`) | **Not wired to any route.** A test asserts that `/v1/sync/strava` returns 404 (`tests/unit/test_local_sync.py:290`). Produces a summary only: sport, start, end, duration and `sha256:index` ID, "without retaining route data" (`:201`). The projection skips non-Apple rows (`sync_store.py:500-501`). `workout_counts`, the Apple/Strava reconciliation, is unused by `status` (`sync_store.py:84-123`). |
| Synthetic GPX, TCX, FIT and CSV | `wearable_gpx.py`, `wearable_tcx.py`, `wearables.py:456-507` | Synthetic workspace only, with the same marker (`wearable_xml.py:67-71`). They parse route points, laps and per-second heart rate, cadence, power, speed and elevation. That proves the shapes but does not touch real data. |

### 1.2 Health Auto Export workout fields: what the upload carries and what is kept

Sources for the field list:

- The current HealthyApps documentation: [workouts format](https://help.healthyapps.dev/en/health-auto-export/export-format/workouts/), [export format](https://help.healthyapps.dev/en/health-auto-export/export-format/) and [REST automation](https://help.healthyapps.dev/en/health-auto-export/automations/rest-api/).
- Version 2 is the version the setup guide prescribes (`HEALTH_AUTO_EXPORT.md:16`).

Column meanings:

- **Sent when** names the app setting that adds the field.
- **Normalised** means the parser lifts the field into the workout record. Only six fields are lifted: `apple_auto_export_payload._workout`, `:103-124`.
- **Archived** means the field is kept in the encrypted original. `apple_full_export._workout_records` (`:197-205`) archives the **whole** workout object as an `apple_detail` row in section `workouts`, encrypted per record (`sync_store.py:339-345`).
- **Shown** means the dashboard displays it. `_project` exposes `name`, `start`, `end` and `duration_seconds` of the seven newest workouts, plus a count (`sync_store.py:539-553`). `renderWorkouts` shows name, date and duration (`sync_ui.js:1229-1256`).

| Item | V2 field(s) | Sent when | Normalised | Archived | Shown |
|---|---|---|---|---|---|
| Type | `name` (for example "Running"), `location` (`Indoor`, `Outdoor`, `Pool`, `Open Water`), `isIndoor` | always; `location` and `isIndoor` optional | `name` only | yes | name as text |
| Start, end, duration | `start`, `end`, `duration` (s) | always | yes | yes | start date, duration |
| Source | `source.name` | optional | yes (`source`) | yes | no |
| Distance | `distance {qty, units}` | optional | no | yes | no |
| Energy | `activeEnergyBurned`, `totalEnergy` (kcal); `activeEnergy` and `basalEnergy` series | summary optional; series with **Include Workout Metrics** | no | yes | no |
| Heart-rate summary | `heartRate {min, avg, max}`, `avgHeartRate`, `maxHeartRate` | optional | no | yes | no |
| **Heart-rate series** | `heartRateData[] {date, Min, Avg, Max, units, source}` | **Include Workout Metrics**; bucket set by **Time Grouping** (Minutes or Seconds) | no | yes | no |
| Recovery series | `heartRateRecovery[]`, the two minutes after the end | Include Workout Metrics | no | yes | no |
| Elevation | `elevationUp`, `elevationDown` (ft or m) | optional | no | yes | no |
| Speed and pace | `speed`, `avgSpeed`, `maxSpeed`; `cyclingSpeed[]`; route `speed` | optional; series with metrics | no | yes | no |
| Cadence | `stepCadence`; `cyclingCadence[]`; `swimCadence` | optional; series with metrics | no | yes | no |
| Power | `cyclingPower[]` (W). No running-power field is documented. | Include Workout Metrics | no | yes | no |
| Swimming | `lapLength`, `strokeStyle`, `swolfScore`, `salinity`, `totalSwimmingStrokeCount`, `swimDistance[]`, `swimStroke[]` | optional | no | yes | no |
| Steps and flights | `stepCount[]`, `flightsClimbed`, `walkingAndRunningDistance[]`, `cyclingDistance[]` | optional or metrics | no | yes | no |
| Weather | `temperature`, `humidity` | optional | no | yes | no |
| Intensity and effort | `intensity` (MET), `effortScore`, `estimatedEffortScore` (iOS 18 or later; **Select Export Fields**) | optional | no | yes | no |
| **Route** | `route[] {latitude, longitude, altitude, course, courseAccuracy, horizontalAccuracy, verticalAccuracy, timestamp, speed, speedAccuracy}` | **Include Route Data** (JSON only) | no | yes | no |
| **Splits, laps and events** | `splits[]` (estimated by the app, final split marked partial), `laps[]`, `segments[]`, `events[]`, `activities[]` | V2; still present with metrics off | no | yes | no |
| Custom | `metadata {}` | optional | no | yes | no |

**Element fields not documented.** The documentation does not give the element fields of `events`, `segments`, `laps`, `activities` or `splits`. It says only that values "distinguish recorded measurements from estimates" and that "unavailable values are omitted". The parser for these must therefore be defensive. See owner decision G1-10.

**What the owner's archive holds** (TRAINING-03 key-names-only report, approved under G1-10, 11 December 2026; key names and counts only, no values):

| Key | Workouts carrying it (of 69) |
|---|---|
| `route` | 58 |
| `heartRateData` | 68 |
| `splits` (groups with `items[]`) | 62 |
| `events` (with `typeCode`) | 25 |
| `segments` | 21 |
| `laps` | 0 |
| cycling keys (for example `cyclingPower`) | 0 |
| swimming keys (for example `strokeStyle`, `swolfScore`) | 0 |

The contract in 3.2 follows these shapes. Cycling, swimming and laps stay in the contract for completeness, but no real data yet exercises them; their parsing is tested with synthetic fixtures only.

**Summary of today's position:**

- **Stored but not shown.** Every documented V2 field above, whenever the iPad sends it. That includes the route and the heart-rate series, which sit encrypted in `apple_archive`. They can be reached today only through the raw section download: `GET /v1/sync/details?section=workouts` (`local_sync.py:401-409`) returns JSON lines.
- **Received but dropped.**
  - A Version 1 workout, or any workout missing `id`, `duration` or `end`, fails `_workout` and is kept only as an original. It counts as `unprojected` (`apple_full_export.py:198-204, 208-227`).
  - The legacy `parse_export` path in `apple_auto_export_payload.py` is not used for storage.
  - A batch over 8 MiB is rejected whole with 413 (`apple_auto_export_payload.py:8`, `apple_export_http.py:20-28`).
  - A batch with more than 750,000 JSON nodes is rejected with 422 (`apple_full_export.py:31, 57-72`).
- **Not received at all.**
  - Apple Watch heart-rate zones and running power: the Version 2 workout format documents neither.
  - Apple's own split and lap boundaries: HealthyApps estimates splits, and its own help says they "can differ from the recording app's splits".
  - Workout route GPX files: these come only from Manual Export or the GPX format, not from the JSON automation.
  - Anything from Strava, or from the native Apple export, for real data.

**What the owner would need to enable** in the existing **Apple workouts** automation (Workouts, JSON, Export Version 2):

1. **Include Route Data** on. This adds `route` to outdoor workouts that have GPS.
2. **Include Workout Metrics** on. This adds `heartRateData`, `heartRateRecovery`, the energy, step, cadence, power, speed and distance series.
3. **Time Grouping: Minutes.** Seconds gives finer charts but larger uploads; see the size table in 2.5.
4. **Select Export Fields:** include effort scores if wanted.
5. **Localize Units** off. This keeps unit labels stable for conversion.
6. Keep **Batch Requests** on. Then **Run Now**, and use Manual Upload in small date windows for history.

The TRAINING-03 key report shows options 1 and 2 are already on for most workouts (route in 58 of 69, heart-rate series in 68 of 69). Time Grouping and Localize Units were not read.

### 1.3 How Training renders today

- **View.** `sync_ui.html:852-890` holds two parts:
  - "Imported daily activity": five daily metric tiles;
  - "Recent workouts" (`#training`, `data-favorite-widget="workouts"`): a `<ul id="workouts">`, a count and a conflict note.
- **Data.** `GET /v1/sync/status` (`local_sync.py:372-399`) returns `workouts.apple` and `recent_workouts`: the seven newest by start, with four fields each (`sync_store.py:539-553`). `render()` calls `renderWorkouts(status.workouts?.apple ?? 0, status.recent_workouts ?? [])` (`sync_ui.js:2034`).
- **Each row.** Plain text: name as received, a `<time>`, and the duration formatted by `workoutDuration` (`sync_ui.js:1222-1227`). There are no icons, no link, no paging and no other workout field.
- **Overview.** When starred, the same section node is **moved** into the Overview mount (`sync_ui.js:2370-2384`). Anything placed in that widget therefore also appears on Overview.
- **Security headers.** Every page is a hash view inside one document, `/`. The single middleware sets these on every response (`local_sync.py:305-314`):
  - `Referrer-Policy: no-referrer`;
  - `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`.

  There is **no `img-src`**, so no image of any origin can load today.
- **Profile.** The profile has no maximum heart rate and no zones; a search of `src/api` for `max_heart`, `zones` and `hr_zone` finds nothing. Zones cannot be shown without a new owner-entered setting.

---

## 2. Data model and storage

### 2.1 Principle

One pure function, `workout_detail.derive(original: dict) -> WorkoutDetail | None`, turns one archived V2 workout object into:

- a **summary**: small, typed, safe to list;
- a **detail**: series, route, splits, laps and events.

Both storage backends call the same function, so the API payload is identical across SQLite and PostgreSQL (ADR-015 decision 4). The function:

- **normalises units:** km, m, mi, ft and yd to metres; kcal and kJ to kcal; degF to degC; m/s, km/h and mi/h to m/s. An unknown unit keeps its original value and label and is never charted together with converted values;
- **maps the activity** (2.4);
- **thins, then simplifies the route** for display within a fixed operation budget (2.5);
- **applies hard bounds** (2.6).

The full-precision original stays in the archive, unchanged.

**Where it runs (M5).** `derive` is CPU-bound. Every caller runs it in the thread pool (`starlette.concurrency.run_in_threadpool` from a request handler, or a plain call in the backfill script), never on the event loop and never while holding the store write lock.

### 2.2 Privacy level of each item

| Item | Sensitivity | At rest, SQLite now | At rest, PostgreSQL (ADR-015) | Leaves the PC |
|---|---|---|---|---|
| Activity type, times, duration, source label | Health activity | encrypted record (as today) | typed columns (already in `health.workout`) | never |
| Summary values: distance, energy, heart-rate average and maximum, elevation gain, indoor or outdoor | Health values | encrypted `summary` blob | typed columns in `workout_detail` (D1: plaintext, protected by password, loopback and disk encryption) | never |
| Heart-rate, speed, cadence and power series | Health time series | encrypted `detail` blob | **encrypted** `detail_enc` | never |
| **Route points, route bounding box, start and end coordinates** | **Precise location history.** Reveals home, work and routine. | encrypted `detail` blob | **encrypted** `detail_enc`. **No coordinate or bounding-box column in plaintext.** This keeps ADR-015 decision 2, which names routes as application-encrypted. | **Map tiles only:** z/x/y tile indices around the padded area, from the owner's browser, on an explicit open (section 4). Never the points. |
| Splits, segments, laps and events | Derived activity | encrypted `detail` blob | encrypted `detail_enc` | never |
| **Free text** from the upload other than name and source: stroke style, salinity, event and segment type text, unconverted unit labels | Health-adjacent text | encrypted `detail` blob only (L8) | encrypted `detail_enc` only; **no free-text column** | never |
| Map setting and owner heart-rate zones | Owner preference; zones are health-adjacent | own `training_preference` table in `profile.sqlite3`, own key, outside `ProfileStore` (H1, 3.3) | `workout_preference` row; the zone note is encrypted (`hr_zone_note_enc`) | never |

Series are kept encrypted in PostgreSQL even though D1 would allow typed rows. No query needs them, a single blob avoids a high-volume row table (about 7.5 million rows a year at Seconds grouping), and the route must be encrypted anyway.

### 2.3 SQLite (current live store) — additive

A new table in `records.sqlite3`, created by `SyncStore.initialize` with `CREATE TABLE IF NOT EXISTS`:

```sql
CREATE TABLE IF NOT EXISTS workout_detail (
  id      BLOB PRIMARY KEY,   -- = records.id of the workout (HMAC identity key)
  ref     BLOB NOT NULL UNIQUE CHECK (length(ref) = 16),  -- public handle, see "Ref" below
  version INTEGER NOT NULL,   -- derivation version; a newer derivation replaces the row
  summary BLOB NOT NULL,      -- AES-GCM(JSON summary),       AAD = id || b"summary" || version (2 bytes, big-endian)
  detail  BLOB NOT NULL       -- AES-GCM(zlib(JSON detail)), AAD = id || b"detail"  || version (2 bytes, big-endian)
);
```

**Keys.** The key is `hmac.digest(root_key, b"workout detail", "sha256")`. It is a new purpose label, so no key is shared with the existing cipher.

**Ref (L6).** `ref = HMAC-SHA256(hmac.digest(root_key, b"workout ref", "sha256"), id)[:16]`, shown as 32 lowercase hex characters. It is derived with its own key, so the ref reveals nothing about `records.id` and cannot be computed without the store key. It is stable for the life of the SQLite store.

**Integrity and decompression (L7).** The derivation version is in the associated data, so a row cannot be replayed under another version. Decompression uses `zlib.decompressobj().decompress(data, MAX_DETAIL_JSON_BYTES)` with `MAX_DETAIL_JSON_BYTES = 4 MiB`, and fails if `unconsumed_tail` is non-empty or the stream is not complete. A failed tag, an over-cap or truncated stream, or JSON that does not match the contract is treated as unreadable storage: 503 "Local storage unavailable" for that request, nothing partial is returned, and nothing is logged beyond the error class.

**Free text (L8).** The stored `summary` blob carries no free text except `name` and `source`, which `records` already holds. `stroke_style`, `salinity`, event and segment type text and unconverted unit labels are written only into the `detail` blob; the detail route reads them from there. PostgreSQL follows the same split (2.7).

**Write path.** In `save`, `_workout_records` already emits `[workout, original]` adjacently. The save path calls `derive(original)` and seals the summary and detail before taking the write lock, as it already does for other rows.

**Choosing among several originals.** One workout ID can arrive several times, for example first without a route and later with one. The normalised summary has the same fingerprint both times, so this is **not** a conflict under today's rule. The row that is kept is:

1. the most complete original (route, then series, then splits, laps and events) whose normalised summary equals the saved workout;
2. on a tie, the earliest.

A resend whose summary differs is already a conflict (`sync_store.py:385-391`). Its detail is never used: the saved version wins, as today.

**Backfill (L5).** Originals already archived need deriving. `scripts/backfill_workout_details.py`:

- defaults to a dry run; `--apply` writes. The dry run opens the store read-only and writes nothing, including no table creation;
- refuses, before opening the store, while anything listens on `127.0.0.1:3110`, `8743` or `8745`, which is the same guard as the reset tool; exit code 2;
- takes `--home` like the other settings tools and never reads the root `.env`;
- handles one workout at a time: decrypt one original, `derive`, seal, write, drop the plaintext. It never holds the whole `workouts` section in memory and writes no temporary file;
- applies the selection rule above inside each workout's own transaction, against the row stored at that moment (including one an upload wrote during the run), so it never replaces a detail with one derived from a conflicting original or with a less complete one. Only a row that is at the current version, opens in full and is already complete (route, series, and splits, laps or events) is skipped without deriving; any other row is compared with each original, a tie keeps the stored row unless it is at an older derivation version, and a row whose summary or detail does not open is replaced and counted as `derived`. A second `--apply` changes nothing. `DERIVATION_VERSION` is 2 since 11 Dec 2026 (small-calorie units and 0 bpm treated as missing);
- writes each workout in its own short transaction, so an interruption leaves only complete rows and a rerun resumes;
- treats a `derive` failure or an exception on one original as `summary_only` for that workout and continues; the count of failures is reported, not the workout;
- prints counts only: `scanned`, `derived`, `skipped_current`, `summary_only`, `failed`. It never prints names, dates, refs, coordinates, values or exception messages; exit code 0 on success, 1 if storage is unreadable.

Without it, existing workouts show "Details not prepared yet".

**Rollback.** Older code ignores the table, and `DROP TABLE workout_detail` removes it.

**Reads.**

- `list_workouts(cursor, limit)` scans the workout records, as `_project` already does, sorts them and decrypts only the summaries of the requested page.
- `workout_detail(ref)` reads one row.

Neither touches `apple_archive`, so opening a detail never decrypts other workouts' routes.

### 2.4 Activity mapping and icon keys

Health Auto Export's `name` is a display string, and the documentation does not list every value. Matching:

- applies `casefold()` to the name, with spaces, hyphens and underscores removed;
- also uses `location` and `isIndoor`.

| Icon key | Matched names (normalised) | Location rule |
|---|---|---|
| `running` | running, run, outdoorrun, indoorrun, trackrunning | `Indoor` → shows an "Indoor" chip |
| `walking` | walking, walk, outdoorwalk, indoorwalk | as above |
| `hiking` | hiking, hike | — |
| `cycling` | cycling, outdoorcycle, biking | outdoor or unknown |
| `indoor_cycling` | indoorcycle, cycling with `isIndoor: true` | — |
| `swim_pool` | poolswim; swimming with `location: Pool` | — |
| `swim_open_water` | openwaterswim; swimming with `location: Open Water` | — |
| `strength` | traditionalstrengthtraining, functionalstrengthtraining, strengthtraining, weighttraining, **coretraining** (accepted TRAINING-03 deviation; seen in the owner's archive) | — |
| `hiit` | highintensityintervaltraining, hiit | — |
| `yoga` | yoga | — |
| `rowing` | rowing, indoorrow | — |
| `elliptical` | elliptical | — |
| `other` | anything else | Shows the original name as received |

**Location rules (as built in TRAINING-03, accepted).**

- `location` is matched after the same normalisation (`Indoor`, `Outdoor`, `Pool`, `Open Water`). When it is absent, `isIndoor: true` gives `indoor` and `isIndoor: false` gives `outdoor`; otherwise the location is `null`.
- "Swimming" with neither `Pool` nor `Open Water` maps to `other`, not to a swim key.
- "Cycling" with `isIndoor: true` maps to `indoor_cycling`.
- The detail `route` is `null` when the location is `indoor` or `pool`, or the activity is `strength`, even if route points were uploaded. The points stay in the encrypted original.

The original `name` is always kept and is shown as the title. The icon is decoration only. `status` gains `unmapped_workout_names`, a count with no names, so the owner can see whether the table needs extending. The Strava sport strings (`sync_store.py:71-81`) reuse the same table later.

### 2.5 Size

The figures below are estimates from the documented point shape, about 230 bytes of JSON per route point. TRAINING-03 measures them.

| Workout | Route points (1 Hz) | Original JSON (route + Minutes series) | Original JSON (route + Seconds series) | Derived detail (zlib, before encryption) |
|---|---|---|---|---|
| 30 min run | 1,800 | about 0.45 MB | about 0.65 MB | about 25 KB |
| 1 h run | 3,600 | about 0.9 MB | about 1.3 MB | about 45 KB |
| 4 h ride | 14,400 | about 3.4 MB | about 5.0 MB | about 170 KB |

- **Upload cap.** Today's 8 MiB cap per batch admits one 4-hour ride with Seconds grouping, but not two of them in one batch. Whether Batch Requests splits by workout is undocumented. Recommended: Minutes grouping and no change to the cap (G1-9). A rejected batch returns 413, and the iPad's activity log shows it.
- **Node bound.** One point is about 21 JSON nodes, so 14,400 points is about 300,000 nodes against the 750,000 bound.
- **Disk.** At about 300 workout hours a year, the archive grows by about 0.3–0.4 GB a year (the originals are already kept today if routes are on) and derived rows by about 15 MB.
- **Display simplification (amended for M5).** The detail payload carries at most 2,000 route points. The steps, in order:
  1. **Bound.** At most 200,000 plausible points (2.6).
  2. **Thin.** If more than `MAX_THINNED_ROUTE_POINTS = 10_000` remain, keep every k-th point, k = ⌈n / 10,000⌉, plus the first and last points and the pause boundaries. Pause boundaries are found by binary search over the offset-sorted indices (one sort, O(n log n)), not by a scan per pause.
  3. **Simplify.** Ramer–Douglas–Peucker on the thinned points at a 2 m tolerance, doubling the tolerance until at most 2,000 points remain. All passes share one budget of `SIMPLIFY_BUDGET = 2_000_000` point-to-segment distance evaluations.
  4. **Fallback.** If the budget runs out, take an even stride of the thinned points down to 2,000, keeping first, last and pause boundaries, and add `"route_simplified_by_stride"` to `detail.truncated`.
  5. **Round** coordinates to 1e-5° (about 1.1 m).

  The derived speed and elevation series come from the thinned points, not the bounded 200,000. `route.point_count` reports the plausible points before thinning; `route.shown` the points sent. This keeps the response under about 120 KB and the worst-case `derive` cost bounded regardless of the upload. A test with 200,000 synthetic points asserts the budget is honoured and records the wall time. The full precision stays in the archive.

### 2.6 Bounds in `derive`

| Item | Bound | On excess |
|---|---|---|
| Route points | 200,000 | Truncate; `detail.truncated = ["route"]` |
| Route points entering simplification | 10,000 (thinned, 2.5) | Not flagged; `point_count` and `shown` show the reduction |
| Simplification work | 2,000,000 distance evaluations | Stride fallback; flag `route_simplified_by_stride` |
| Points in each series | 100,000 | Truncate and flag |
| Splits (rows after flattening), segments, events | 2,000 each | Truncate and flag |
| Stored detail JSON after decompression | 4 MiB | Unreadable row → 503 (2.3) |
| Values | finite, physically plausible (heart rate 0–400 bpm, speed 0–60 m/s, latitude ±90, longitude ±180 excluding 180) | Drop the point and count it in `detail.dropped` |
| Text such as `strokeStyle` and event types | the existing `_label` rule, 200 printable characters | Drop |

A route point without a timestamp keeps its order but has no time offset.

### 2.7 PostgreSQL mapping

**0002 does not need amending.** `health.workout` (`0002_apple_health.sql:163-192`) already holds the summary identity, times and the link to the original. Routes, series and splits belong in a separate encrypted blob, not in `workout`. STORAGE-05 is in progress on 0002 under another owner, so keeping the detail out avoids a conflicting edit. The migration that is still unapplied is left as ADR-015 approved it.

A new forward-only file, `0007_workout_detail.sql`, follows the conventions of 0002 (named constraints, `phi_app` grants). Numbers 0004 (cross-check) and 0006 (views) are already reserved.

```sql
CREATE TABLE health.workout_detail (
    workout_id         bigint NOT NULL CONSTRAINT workout_detail_pkey PRIMARY KEY
                       CONSTRAINT workout_detail_workout_id_fkey REFERENCES health.workout ON DELETE CASCADE,
    archive_id         bigint NOT NULL                       -- the original the detail came from (2.3 rule)
                       CONSTRAINT workout_detail_archive_id_fkey
                       REFERENCES health.apple_archive_record ON DELETE CASCADE,
    ref                bytea NOT NULL CONSTRAINT workout_detail_ref_key UNIQUE
                       CONSTRAINT workout_detail_ref_check CHECK (octet_length(ref) = 16),
    derivation_version smallint NOT NULL CONSTRAINT workout_detail_version_check CHECK (derivation_version >= 1),
    activity           text NOT NULL CONSTRAINT workout_detail_activity_check CHECK (activity IN
                       ('running','walking','hiking','cycling','indoor_cycling','swim_pool','swim_open_water',
                        'strength','hiit','yoga','rowing','elliptical','other')),
    location_kind      text CONSTRAINT workout_detail_location_check
                       CHECK (location_kind IN ('indoor','outdoor','pool','open_water')),
    distance_m         double precision CONSTRAINT workout_detail_distance_check CHECK (distance_m BETWEEN 0 AND 1e7),
    active_energy_kcal double precision CONSTRAINT workout_detail_active_check CHECK (active_energy_kcal BETWEEN 0 AND 1e5),
    total_energy_kcal  double precision CONSTRAINT workout_detail_total_check CHECK (total_energy_kcal BETWEEN 0 AND 1e5),
    avg_heart_rate     real CONSTRAINT workout_detail_avg_hr_check CHECK (avg_heart_rate BETWEEN 0 AND 400),
    max_heart_rate     real CONSTRAINT workout_detail_max_hr_check CHECK (max_heart_rate BETWEEN 0 AND 400),
    elevation_gain_m   double precision CONSTRAINT workout_detail_gain_check CHECK (elevation_gain_m BETWEEN 0 AND 1e5),
    has_route          boolean NOT NULL,
    route_points       integer NOT NULL DEFAULT 0 CONSTRAINT workout_detail_points_check CHECK (route_points BETWEEN 0 AND 200000),
    has_heart_series   boolean NOT NULL,
    -- nonce(12) || AES-256-GCM(zlib(JSON detail)) || tag(16); AAD = ref || derivation_version (2 bytes, big-endian).
    -- Holds route, series, splits, segments, laps, events and every free-text field except name and source (L8).
    detail_enc         bytea NOT NULL CONSTRAINT workout_detail_payload_check CHECK (octet_length(detail_enc) >= 29),
    CONSTRAINT workout_detail_route_pair_check CHECK (has_route = (route_points > 0))
);
ALTER TABLE health.workout_detail ALTER COLUMN detail_enc SET STORAGE EXTERNAL;

CREATE TABLE health.workout_preference (
    singleton     boolean NOT NULL DEFAULT true CONSTRAINT workout_preference_pkey PRIMARY KEY
                  CONSTRAINT workout_preference_singleton_check CHECK (singleton),
    map_mode      text NOT NULL       -- no DEFAULT: the application always writes it; absent row = DEFAULT_MAP_MODE
                  CONSTRAINT workout_preference_map_check CHECK (map_mode IN ('off','ask','auto')),
    map_max_zoom  smallint NOT NULL DEFAULT 15 CONSTRAINT workout_preference_zoom_check CHECK (map_max_zoom BETWEEN 12 AND 17),
    hr_zone_upper smallint[]                                  -- owner-entered upper bounds, ascending; NULL = no zones
                  CONSTRAINT workout_preference_zones_check CHECK (hr_zone_upper IS NULL OR
                  (cardinality(hr_zone_upper) BETWEEN 2 AND 7 AND 0 < ALL (hr_zone_upper) AND 400 >= ALL (hr_zone_upper))),
    -- nonce(12) || AES-256-GCM(UTF-8 note) || tag(16); AAD = b"workout preference note v1". Free text, so encrypted (L8).
    hr_zone_note_enc bytea CONSTRAINT workout_preference_note_check CHECK (octet_length(hr_zone_note_enc) BETWEEN 29 AND 828),  -- 200 chars x 4 bytes + 28
    updated_at    timestamptz NOT NULL DEFAULT now()
);
```

**Map mode default (M2).** The code holds one constant, `DEFAULT_MAP_MODE = "auto"`, in `training_preferences.py` (corrected in TRAINING-14; `training_routes.py` reads the preference through `TrainingPreferenceStore`). Neither the SQLite table (3.3) nor 0007 carries a default for `map_mode`: the application writes the mode on every `PUT`, and a missing row reads as `DEFAULT_MAP_MODE`. This keeps the default in one place, so a future change of default is a code change reviewed with its CSP effect, not a schema change.

**Keys.** The PostgreSQL key purpose labels are `pg workout detail v1` (detail) and `pg workout preference v1` (zone note), added to the LOCAL_STORAGE §1.3 list. `ref` is the first 16 bytes of `HMAC(pg archive identity key, "workout ref" || provider || external_id)`, shown as 32 lowercase hex characters (L6). It is stable within a backend, and bookmarks change once at cutover.

**No free-text column (L8).** The only text columns in 0007 are `activity` and `location_kind`, both closed enumerations, and `map_mode`. `stroke_style`, `salinity`, event and segment type text and unconverted unit labels live in `detail_enc`.

**Unchanged in PostgreSQL:**

- `health.timeline_event` (0006) is unchanged and carries no route.
- The reset tool truncates both new tables as data, and the backup covers them.

### 2.8 Migration and rollout

| Step | SQLite (live now) | PostgreSQL (after the ADR-015 cutover) |
|---|---|---|
| Schema | `IF NOT EXISTS` tables at start-up: `workout_detail` in `records.sqlite3`, `training_preference` in `profile.sqlite3` (3.3) | `0007` through the runner. Status must show it applied before the app starts (the ADR-015 start-up check). |
| Existing workouts | `backfill_workout_details --apply` | Not needed: the owner re-imports after the reset (ADR-015), and `save` derives at insert time. A backfill mode over `apple_archive_record` is provided for safety. |
| New uploads | Derived in `save` | Derived in `save` |
| Derivation change | Bump `version`; the backfill re-derives rows below the current version | Same, with `derivation_version` |

---

## 3. API (owner-only, loopback)

The training router is `create_training_router(store, profile)` in a new `src/api/training_routes.py`. Every data route:

- uses `Depends(owner_only)` (`owner_request.py:16`);
- sits behind the existing loopback, Host and Origin middleware (`local_sync.py:289-302`);
- returns `Cache-Control: no-store`.

No route is added to the receiver, the mobile container or `/v1/sync/status`.

### 3.1 `GET /v1/training/workouts?cursor=&limit=30&timezone=Area/City`

```json
{
  "schema_version": 1,
  "total": 214,
  "next_cursor": "opaque-or-null",
  "unmapped_names": 0,
  "workouts": [{
    "ref": "9f3c…(32 hex)",
    "activity": "running",
    "name": "Running",
    "location": "outdoor",
    "start": "2026-12-09T06:02:11+11:00",
    "end": "2026-12-09T06:48:40+11:00",
    "local_date": "2026-12-09",
    "duration_seconds": 2789,
    "source": "Apple Watch",
    "distance": {"value": 7012.4, "unit": "m", "basis": "recorded"},
    "active_energy": {"value": 512, "unit": "kcal", "basis": "recorded"},
    "avg_heart_rate": null,
    "has_route": true,
    "has_heart_rate_series": false,
    "detail": "ready"
  }]
}
```

- **Missing versus zero.** `null` means not recorded. `{"value": 0, …}` is a recorded zero. A field is never omitted.
- **`detail` states:**
  - `ready`;
  - `pending`: an original exists and the backfill has not run;
  - `summary_only`: a Version 1 workout or no usable original;
  - `unavailable`: a stored detail exists but could not be read (a damaged or off-contract sealed row). The detail route answers 503 for it (3.2). The Training list and the Latest workout card show the summary values as for `summary_only`, with no link to the detail page, plus the note "Details could not be read on this PC." (TRAINING-15b).
- **Ordering and paging.** Newest first. The cursor is unpadded base64url of the compact JSON `[start_utc, ref]`, at most **128 characters** (L6). A longer cursor, invalid base64url, wrong shape, a ref not matching `^[0-9a-f]{32}$` or an unparseable time returns 422 with a fixed message, never an echo of the input. `limit` is an integer 1–100; anything else is 422.
- **No route data**, not even a bounding box, appears in the list.
- **Unconverted units (L8).** A summary quantity whose unit had no conversion appears as `{"value": v, "unit": null, "basis": "recorded", "converted": false}`; the list shows the value with "(unit in details)" (a value with no unit at all shows "(unit not stated)"; TRAINING-11 L13, never "not recorded"), and the detail route supplies the received unit label from the encrypted detail.

### 3.2 `GET /v1/training/workouts/{ref}?timezone=Area/City`

`ref` must match `^[0-9a-f]{32}$`, otherwise 404. An unknown ref also returns 404, with no timing difference that matters locally.

**Two kinds of 503 (TRAINING-15b).** The page reads the JSON `detail` of a 503:

- `"Local storage unavailable"` (or no readable body): storage is unavailable, for example while the database starts. The page shows "Local storage is unavailable right now. Try again in a moment." with **Try again**.
- any other reason: this workout's stored detail could not be read (`detail: "unavailable"` in the list). The page shows, in its polite status line and without **Try again**, "The details of this workout could not be read on this PC." The backend must therefore give this case a 503 reason different from `"Local storage unavailable"`.

An unreadable *map setting* is not a 503 on this route: it is a 200 with `"setting": "unreadable"` (below). The 503 of `GET /v1/training/preferences` (3.3) is handled only by the Profile page.

The contract below is amended to match TRAINING-03 as built, with the deviations the lead accepted in TRAINING-01b: flattened splits with extra fields, a new `segments` list, `laps` always `[]` in derivation version 1, events typed from `typeCode`, extra series and summary fields, and the location rules of 2.4.

```json
{
  "schema_version": 1,
  "derivation_version": 1,
  "ref": "…", "activity": "running", "name": "Running", "location": "outdoor",
  "start": "…", "end": "…", "duration_seconds": 2789, "elapsed_seconds": 2909, "source": "Apple Watch",
  "summary": {
    "distance":        {"value": 7012.4, "unit": "m",        "basis": "recorded"},
    "active_energy":   {"value": 512,    "unit": "kcal",     "basis": "recorded"},
    "total_energy":    null,
    "avg_heart_rate":  {"value": 148,    "unit": "bpm",      "basis": "recorded"},
    "max_heart_rate":  {"value": 171,    "unit": "bpm",      "basis": "recorded"},
    "avg_speed":       {"value": 2.514,  "unit": "m/s",      "basis": "calculated"},
    "max_speed":       null,
    "elevation_gain":  {"value": 0,      "unit": "m",        "basis": "recorded"},
    "elevation_loss":  null,
    "step_cadence":    null, "swim_cadence": null, "total_strokes": null, "lap_length": null,
    "stroke_style":    null, "swolf": null, "salinity": null,
    "temperature":     {"value": 21.5,   "unit": "degC",     "basis": "recorded"},
    "humidity":        null, "intensity": null, "flights_climbed": null,
    "effort_score":    null, "estimated_effort_score": null
  },
  "series": {
    "grouping": "minute",
    "heart_rate_step_seconds": 60,
    "heart_rate":          {"unit": "bpm", "points": [[0, 121, 118, 125], [60, 134, 129, 139]]},
    "heart_rate_recovery": null,
    "active_energy":       {"unit": "kcal", "points": [[0, 9.8], [60, 10.4]]},
    "distance":            {"unit": "m", "points": [[0, 160.2], [60, 171.5]]},
    "speed":               {"unit": "m/s", "source": "route", "points": [[0, 2.4], [5, 2.5]]},
    "elevation":           {"unit": "m", "source": "route_altitude", "points": [[0, 31.2]]},
    "cadence":             null,
    "power":               null
  },
  "route": {
    "points": [[51.47690, -0.00053, 31.2, 0]],
    "point_count": 2911, "shown": 1480,
    "pauses": [[1203, 1323]]
  },
  "splits":   [{"index": 1, "offset_s": 0, "target_distance_m": 1000, "distance_m": 1000,
                "duration_s": 392, "elapsed_s": 392, "partial": false, "avg_heart_rate": 141,
                "basis": "estimated"}],
  "segments": [{"index": 1, "offset_s": 0, "duration_s": 600, "distance_m": 1520.4,
                "avg_heart_rate": 138, "basis": "recorded"}],
  "laps":     [],
  "events":   [{"type": "pause", "offset_s": 1203, "duration_s": null},
               {"type": "resume", "offset_s": 1323, "duration_s": null}],
  "zones":    null,
  "truncated": [], "dropped": {"route": 0},
  "provenance": {"format": "Health Auto Export workout, version 2", "conflict": false},
  "map": {"mode": "auto", "max_zoom": 15,
          "attribution": {"text": "© OpenStreetMap contributors", "href": "https://www.openstreetmap.org/copyright"}}
}
```

**Series and route encoding:**

- Series points are `[offset_seconds, value]`, or `[offset, avg, min, max]` for heart rate, where `min` and `max` may be `null`.
- `null` means the series was not received. A gap longer than 2 × the reading step is a gap, never a zero.
- `grouping` is inferred from the median spacing of the Health Auto Export series (under 30 s is `second`, otherwise `minute`). `heart_rate_step_seconds` is how long one heart-rate reading counts for: the median gap between consecutive heart-rate readings, at least 1 s and at most 60 s (one Minutes-grouping interval); with fewer than two readings it falls back to the grouping (1 s or 60 s). It is `null` without a heart-rate series. Zone times and the chart's break rule both use it (TRAINING-14, health-safety finding M1), so readings a few seconds apart under Seconds grouping count for their real spacing, not 1 s each. Computed keys are written after the stored series keys, so a stored key cannot replace them.
- `active_energy` comes from the `activeEnergy` series; `distance` from `walkingAndRunningDistance`, or `cyclingDistance` when that is absent. A sample in an unconverted unit is dropped and counted, never charted beside converted ones.
- `speed` and `elevation` are derived from the thinned route points (2.5). `cadence` is `null` in derivation version 1.
- `route.points` are `[lat, lon, altitude | null, offset_s | null]`. `route` is `null` when no route was received, and also under the location rules of 2.4 (indoor, pool or strength).

**Splits, segments, laps and events (accepted TRAINING-03 shapes):**

- **Splits** are flattened from `splits[].items[]`: one row per item, with `target_distance_m` taken from its group's `targetDistance`. `duration_s` is the active duration and `elapsed_s` the elapsed duration. `basis` maps the undocumented `boundaryOrigin` conservatively and defaults to `estimated`. A row without an integer `index` is dropped and counted.
- **Segments** are a separate list. `basis` defaults to `recorded`.
- **Laps** are always `[]` in derivation version 1: the owner's archive has no `laps` key. A later derivation version may fill them; the UI already shows "Laps" only when the list is non-empty.
- **Events** take their `type` from the HealthKit `typeCode` (1 pause, 2 resume, 3 lap, 4 marker, 5 motion paused, 6 motion resumed, 7 segment, 8 pause or resume request), falling back to the normalised `type` text. `duration_s` is `null` unless the event has an end. Pauses in `route.pauses` pair pause and resume events.
- `avg_heart_rate` on a split or segment is `null` unless its unit converts to bpm and the value is 0–400.

**`basis` values:**

- `recorded` comes from the upload;
- `calculated` is computed here, for example speed from distance ÷ moving time or pace;
- `estimated` was estimated by Health Auto Export (its splits).

**Zones.** `zones` is non-null only when `workout_preference.hr_zone_upper` is set *and* a heart-rate series exists:

```json
{"source": "profile", "updated_at": "…", "upper_bpm": [120, 140, 160, 175], "seconds": [600, 900, 1100, 189, 0]}
```

It is never derived from age or from a formula.

**Counting time in a zone.** Each reading counts for at most `heart_rate_step_seconds`, in the zone of its average; a gap longer than that counts in no zone, so the zones can add up to less than the workout time. The last reading is cut at the elapsed time. Readings taken while paused count. A reading equal to a limit counts in the lower zone. The page says this under **Time in each zone** (5.3).

**`map`** comes from the owner's setting (3.3):

- `mode` is the stored mode, or `DEFAULT_MAP_MODE` (`auto`) when none was ever saved.
- If the preference cannot be read (failed tag, malformed row), the payload carries `"map": {"mode": "off", "setting": "unreadable", …}` and the page was already served with DEFAULT_CSP (3.4). It fails closed: never tiles.
- **The tile template is not in the payload (L3).** It is the hard-coded constant `TILE_TEMPLATE = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"` in `workout_map.js`, and `TILE_HOST` in `training_routes.py` builds the CSP token. A unit test asserts both name the same host. Data from the server or the URL can never steer the host.

### 3.3 Settings: `GET` and `PUT /v1/training/preferences`

`GET` returns the effective preference and whether it was ever saved:

```json
{"map_mode": "auto", "map_max_zoom": 15, "hr_zone_upper": null, "hr_zone_note": null, "saved": false}
```

**Default (M2).** "Never set" means no row: `GET` returns `map_mode: DEFAULT_MAP_MODE` (`"auto"`), `map_max_zoom: 15`, no zones, `saved: false`. Nothing is written until the owner saves. The mode values are unchanged: `off`, `ask` and `auto` all remain available in Profile.

**Storage (H1).** Training preferences are **not** part of the owner profile.

- **SQLite.** A separate table in `profile.sqlite3`, created with `IF NOT EXISTS` by a new `TrainingPreferenceStore`:
  ```sql
  CREATE TABLE IF NOT EXISTS training_preference (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    data BLOB NOT NULL   -- nonce(12) || AES-GCM(JSON) || tag(16)
  );
  ```
  The key is `hmac.digest(store_key, b"workout preference", "sha256")`, its own purpose label, and the associated data is `b"workout preference v1"`. `ProfileStore.save`, `ProfileStore.update` and the profile delete path (`DELETE FROM profile`) never read or touch this table, so clearing the profile cannot silently reset an `off` or `ask` choice to the `auto` default. A test saves `off`, then empties the profile through `PUT /v1/profile`, and asserts the mode is still `off`.
- **PostgreSQL.** `health.workout_preference` (2.7), with the zone note encrypted.

**Fail closed.** If the row exists but cannot be read (failed tag, wrong length, invalid JSON, or a value outside the rules below):

- `GET /v1/training/preferences` returns 503 "Local storage unavailable".
- The detail page is served with DEFAULT_CSP and the payload says `"setting": "unreadable"` (3.2). No tile can load.
- It never falls back to the `auto` default. Only a **missing** row means default.
- **Recovery.** Because `PUT` is a full replacement, it needs no read: a valid `PUT` replaces an unreadable row with the owner's explicit new choice. Profile → Training shows "Your map setting could not be read. Choose one to save it again. Your zoom limit and heart-rate zones could not be read either, so enter them again if you use them." (the built copy, accepted in TRAINING-14) with **no mode preselected**, so recovery never silently picks `auto`. The reset tool's profile reset also clears the table, since it is inside `profile.sqlite3`; afterwards the mode reads as never set (`auto`), and the reset tool's dry run lists "training settings" among what it clears (TRAINING-07 adds that label).

**`PUT` validation (L4).** The body is a full replacement, not a patch.

- Same-origin write rule (`owner_only`), `Content-Type: application/json` (otherwise 415), body at most 4,096 bytes (otherwise 413), using the existing `read_fields`.
- Exactly the four keys `map_mode`, `map_max_zoom`, `hr_zone_upper`, `hr_zone_note`; a missing or extra key is 422. `saved` is not accepted.
- `map_mode` is a string, exactly one of `off`, `ask` or `auto`; no case folding.
- `map_max_zoom` is a JSON integer (not a boolean, not a float such as `15.0`) from 12 to 17.
- `hr_zone_upper` is `null` or a list of 2–7 JSON integers (booleans rejected), each 1–400, strictly ascending.
- `hr_zone_note` is `null` or a string passed through `clean_text(…, 200, optional=True)`; an empty string after trimming is stored as `null`. A note with no zones is 422.
- Error messages are fixed strings that never echo input.
- The response is the stored preference, read back. `updated_at` is set by the server.

### 3.4 Pages and per-page CSP

The detail is a **separate document**, which gives it its own security headers. The precedent is `/records`, `/panels` and `/profile`.

| Route | Serves |
|---|---|
| `GET /training/workouts/{ref}` | `workout_ui.html`, the same for every ref; the ref is validated as in 3.2 |
| `GET /workout.js`, `/workout-map.js`, `/workout-icons.js` | static scripts, `text/javascript` |

**The two policies (exact strings, from TRAINING-02).** Both are module constants in `local_sync.py`, each a single line with single spaces:

```
DEFAULT_CSP = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
TILE_CSP    = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src https://tile.openstreetmap.org; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
```

DEFAULT_CSP is today's header byte for byte.

**Middleware rule (M1; replaces "set only if absent").** The middleware **always** decides the CSP and **assigns** the header (`response.headers["Content-Security-Policy"] = …`), never appends and never keeps a handler's value except in one case:

```python
WORKOUT_PAGE = re.compile(r"/training/workouts/[0-9a-f]{32}")

csp = DEFAULT_CSP
if (
    owner
    and WORKOUT_PAGE.fullmatch(request.url.path)
    and response.status_code == 200
    and response.headers.get("content-security-policy") == TILE_CSP
):
    csp = TILE_CSP
response.headers["Content-Security-Policy"] = csp
```

- The middleware's own 403 responses, every error, every `/v1/…` response, every static script, the receiver app (`owner` false) and any route added later get DEFAULT_CSP whatever the handler set. A handler on another path that sets TILE_CSP, or any other value, is overwritten.
- **The detail page handler** sets TILE_CSP only when it has read the preference and the mode is `ask` or `auto` (including the never-set default). For `off`, for an unreadable preference and for a 404 it sets nothing, so DEFAULT_CSP applies.
- The other security headers (`Referrer-Policy: no-referrer`, `nosniff`, `X-Frame-Options: DENY`, `Cache-Control: no-store`) are assigned the same way on every response.

A tile can therefore never load on Overview, in the Training list or on any other page, whatever a script does. **That is a browser-enforced control, not a convention.**

**Equality tests over all routes.** A test enumerates `app.routes` (every path and method, with path parameters filled with a valid and an invalid value) plus the middleware 403 paths and an unknown path, and asserts that the `Content-Security-Policy` header **equals** DEFAULT_CSP on every response except `GET /training/workouts/{valid ref}` in `ask` or `auto` mode, where it **equals** TILE_CSP. A route added later is covered automatically. A second test registers a throwaway route that sets TILE_CSP on another path and asserts DEFAULT_CSP is sent. The receiver app gets the same equality test.

**Referrer (L2).** The page keeps `Referrer-Policy: no-referrer`. Each tile `<img>` is created with `referrerPolicy = "strict-origin"` (and `crossOrigin` if used, 4.2) assigned **before** `src`, so the first request already carries the policy. The tile host then receives `Referer: http://127.0.0.1:3110/`, which is the origin only: no path, no workout ref. The OSM policy requires a valid Referer from browsers and does not allow a Referrer-Policy that strips it (section 4.1). No other request from the page sends a referrer. A browser test asserts the order (no tile request without the origin Referer).

**If OSM refuses the loopback Referer** (TRAINING-12), the response is a provider switch made through an ADR-017 amendment (the documented fallback is OpenFreeMap). The dashboard never spoofs the Referer, never sends a different origin, and never proxies tiles.

---

## 4. Online map

### 4.1 Tile providers compared

Checked on 11 December 2026. Figures change; the build task re-checks them.

| Provider | Format / dark style | Key or account | Cost and limits | Privacy and terms (as published) | Attribution | Fit |
|---|---|---|---|---|---|---|
| **OpenStreetMap standard** `tile.openstreetmap.org` | Raster PNG. **No dark style**; dark theme by a CSS filter on the tile layer. | **None** | Free, best effort, **no SLA**. Heavy use may be blocked without notice. Viewport-driven requests only; **no prefetch, bulk or offline**. Honour caching; never send `no-cache`. | **Browsers must send a valid Referer; a Referrer-Policy that strips it is not allowed.** The policy names no tile-log retention. The OSMF privacy policy lists IP, browser, OS and referring page as collected; says tiles come from a CDN it does not name, which "could potentially generate a record of your location"; and says anonymised, aggregated tile-access summaries are published. | "© OpenStreetMap contributors", linking to `/copyright`, visible on the map | **Recommended.** Image-only, so `img-src` only. No key, so no account identity on requests. Non-profit operator. |
| **OpenFreeMap** `tiles.openfreemap.org` | **Vector only** (styles Liberty, Bright, Positron, Dark, Fiord). Needs MapLibre GL. | None; "no registration, no user database, no API keys, and no cookies" | Free, donation-funded, no view limits, no SLA. Hungarian operator. | **Best published log policy:** access logs have no IP addresses by default; all logs deleted after 7 days, or 30 during incidents. Requests pass through Cloudflare. | "OpenFreeMap © OpenMapTiles Data from OpenStreetMap" | Strong alternative. Costs MapLibre (WebGL, about 1 MB of third-party code, a worker, `connect-src`, and the `data:`/`blob:` image sources its documentation lists). |
| **CARTO** `basemaps.cartocdn.com` | Raster or vector. Positron, Dark Matter, Voyager. | **Key required** (watermark without one). Issued by **email** form; terms dated 29 September 2026. | Non-commercial free up to 5M requests a month | The key is in every tile URL, so each request is tied to the owner's email-registered key. | "© OpenStreetMap contributors, © CARTO" | Not recommended: identity linkage. |
| **Stadia Maps** | Raster or vector. Alidade Smooth Dark. | Keyless only for loopback development, "subject to strict rate limits". Otherwise an account and API key (or domain auth by Referer). | Free plan 200,000 credits a month, commercial use not allowed | Account-linked key in URLs | Required | Not recommended: the keyless tier is meant for development. |
| **MapTiler Cloud** | Vector or raster. Custom styles. | Account and key | Free: 100k requests and 5k map loads a month, "personal, or non-commercial"; service pauses when exceeded | Account-linked key | **MapTiler logo required** | Not recommended. |
| **Esri** (ArcGIS Location Platform) | Many styles | Account and developer key; keys expire, at most one year by default (secondary source) | About 2M basemap tiles a month free, then pay-as-you-go or disabled. **From search results, not the vendor page.** | Account-linked key | Required; exact text not verified in this task | Not recommended. |

**Why OpenStreetMap standard:**

- It is the only keyless raster option meant for real use.
- A raster `<img>` is the smallest CSP change: `img-src` for one host, with no `connect-src`, worker or WebGL.
- It allows a renderer of a few hundred lines written in this repository, with no third-party code (4.2).
- A single-owner dashboard that loads tiles only when a workout is opened is well inside "viewport-driven" use.

Its weaknesses:

- no published tile-log retention;
- no native dark style;
- no SLA;
- uncertainty about how its blocking treats a `127.0.0.1` Referer. The [blocked-tiles page](https://wiki.openstreetmap.org/wiki/Blocked_tiles) lists `strict-origin` among the fixes for a missing Referer, but says nothing about loopback origins. A one-time owner-approved live check (TRAINING-12) settles this.

**Fallback.** If OSM blocks loopback, or the owner prefers the stronger published log policy, the documented switch is OpenFreeMap through vendored MapLibre (G1-1), made through an ADR-017 amendment. Spoofing the Referer or proxying tiles is not an option (3.4). The tile host is one client constant, one server constant and one CSP token, so the switch is a contained change; MapLibre would also need the CSP additions listed in 4.2.

### 4.2 Renderer

| Option | Licence and supply chain | CSP | Features | Verdict |
|---|---|---|---|---|
| **Hand-written raster renderer** (`workout_map.js`, about 300 lines) | In-repo, reviewed, no dependency | `img-src <one host>` only | Web-Mercator maths, fit to the padded bounds, tile grid of `<img>`, route as inline SVG, start and end markers, scale bar, zoom +/− within limits, attribution. No drag-pan, no inertia, no prefetch. | **Recommended** |
| Leaflet 1.9.4, vendored under `src/api/vendor/` | BSD-2-Clause. 1.9.4 is the latest stable; 2.0 is in beta (beta.6) and moves to ES modules only. | `img-src <host>`. Works with `script-src 'self'`; inline styles are already allowed. | Drag-pan, wheel zoom, mature | Viable if the owner wants drag-pan. Pins a stable line that is about to be superseded, and adds about 150 KB of third-party code to review. |
| MapLibre GL JS v6, vendored | BSD-3-Clause, with Mapbox v1.13, glfx.js and d3-color notices. v6 ships as ES modules only. | `worker-src 'self'`, `img-src data: blob: 'self'` plus the host, `connect-src <host>` | Vector, styling, native dark | Only needed for OpenFreeMap |

**Renderer rules:**

- **Gating (M3).** Tiles are requested only when **all** of these hold, checked again immediately before each batch of requests:
  1. the detail payload has loaded;
  2. `route` is non-null with at least one point;
  3. `map.mode` is `auto`, or the owner pressed **Show map** on this page view in `ask` mode;
  4. `!document.prerendering` (an absent property counts as not prerendering). While prerendering, the page waits for `prerenderingchange`;
  5. `document.visibilityState === "visible"`. A hidden page defers, and resumes on `visibilitychange`;
  6. the map container is at least 25 % in view (`IntersectionObserver`, threshold 0.25).

  Neither the detail page nor the Training list carries `<link rel="prefetch|preload|prerender|preconnect|dns-prefetch">` or speculation rules for the tile host or for workout pages. A test asserts their absence in `workout_ui.html`, `sync_ui.html` and the served headers.
- **Tile request limits.**
  - The map container is a fixed logical viewport of about **960 × 400 CSS px**.
  - At most **20 tiles per view** (the fixed block below is 8) and at most **80 tiles per page view** across zoom changes and retries.
  - Each tile URL is requested **at most once** per page view; requested URLs are kept in a `Set`.
  - **No ring** of extra tiles outside the view, and **no 2× tiles**.
  - A resize is debounced by **at least 300 ms** and does not change the tile block (it only rescales, below).
  - **Nothing is requested while hidden**; gates 4–6 apply.
  - After any tile error, or if the block has not loaded within **8 s**, the tile layer is hidden (4.4). There is no automatic retry. A retry happens only when the owner clicks **Try map again**, and its tiles count toward the 80-tile cap; when the cap is reached the button is removed.
- **Tile URLs (L3).** Built only from `TILE_TEMPLATE` (3.2) and three integers. Before a request, `z` must be an integer in `[3, map_max_zoom]` and `x` and `y` integers in `[0, 2^z − 1]`; anything else is skipped, not requested. The resulting URL must match `^https://tile\.openstreetmap\.org/\d+/\d+/\d+\.png$`.
- **Zoom.** The fit zoom is the largest zoom at which the padded bounds fit inside the fixed viewport after centre snapping (below). It is clamped to `[3, map_max_zoom]`, default and cap 15, where a tile is about 1.2 km × 1.2 km at the equator and less towards the poles. The +/− buttons stay within `[fit − 2, map_max_zoom]`; each change loads one new block and counts toward the cap.
- **Coarsening (L1).**
  1. Pad the route bounds by 30 % on each side and at least 750 m.
  2. **Whole-tile centre snapping.** Snap the viewport centre to the nearest **tile corner** (a whole-tile grid intersection) of the chosen zoom.
  3. **Fixed block.** The view is always the **4 × 2 block** of tiles around that corner: two columns each side, one row above and below, 1,024 × 512 px of tiles behind the 960 × 400 viewport. The block does not depend on screen size.
  4. **Fit check.** If the padded bounds do not fit inside the viewport after snapping, use zoom − 1 and snap again, down to zoom 3.

  **Narrow screens.** Below 960 CSS px of available width the same logical 960 × 400 map, with the same 8 tiles, is scaled down with a CSS transform to the container width (about 0.3 at 320 px, so about 290 × 120 px). No other tiles are requested at any width, so the tiles requested reveal nothing about the screen. The attribution, notice and buttons sit outside the scaled layer, so they stay full-size and readable. The frontend task checks legibility at 320 px; if the route is too small to read, the fix is a larger container height, not more tiles.

  **This lowers precision; it does not hide the area.** Each view tells the tile operator which block, a few kilometres across, was viewed, from which IP address and browser, and when. Repeated views of short loops that start and end at the same place share snapped centres, and together can point to home within about 0.5–1 km.
- **High-density screens.** No double-resolution tiles. OSM standard has none, and requesting zoom + 1 would quadruple the requests and sharpen the location signal.
- **Hide map.** Whenever tiles are shown (in `auto`, or after **Show map**), a **Hide map** button sits beside the notice. It:
  - clears `src` on every tile `<img>` and removes the elements, so in-flight requests are cancelled where the browser allows;
  - blocks every further tile request for this page view, including **Try map again** and zoom changes;
  - is **not persisted**; the next page view follows the saved mode again;
  - shows the route on the plain background with the line "Map images hidden for this view. The route is still drawn. To change the default, go to Profile → Training.", linking to `/profile#training` (wording from TRAINING-11 L7).
- **Dark theme.** `:root[data-theme="dark"] .workout-map-tiles { filter: invert(1) hue-rotate(180deg) brightness(.85) contrast(.9) }`. It applies to the tile layer only. The route, markers and attribution use theme tokens.
- **Credentials.** Tiles are plain `<img>` elements with no `crossOrigin` (`TILE_CROSS_ORIGIN = null` in `workout_map.js`): the page never reads tile pixels, so CORS mode is not needed. This is a lead decision in TRAINING-14 after the live check: for the record, TRAINING-12 saw tile responses carry `Access-Control-Allow-Origin: *`, so `crossorigin="anonymous"` would also have worked, but it is not used. Tile requests carry no cookies unless the owner's browser holds cookies for `openstreetmap.org` that it sends on cross-site image requests (W5). `referrerPolicy` is assigned before `src` (L2); if `crossOrigin` is ever set, it must be assigned before `src` too.
- **Accessibility.** The map is `role="img"`, with a text alternative such as "Route map, 7.0 km, start and end marked". The zoom buttons are real `<button>`s. The attribution is a link that stays visible and is never collapsed while tiles are shown.
- **Attribution only with tiles (TRAINING-15b, security I-1).** The attribution link is created only once tiles are enabled for the view (`auto`, or after **Show map**); in `off`, with an unreadable setting and in `ask` before **Show map** the page has no link to the tile host. **Hide map** removes it. `workout_ui.html` also carries `<meta http-equiv="x-dns-prefetch-control" content="off">`.

### 4.3 Consent and modes

Owner setting, in Profile → Training. **Default `auto`** ("always show", owner decision G1-2, 11 December 2026), held in the single constant `DEFAULT_MAP_MODE`. `off` and `ask` remain available.

**The notice** (amended in TRAINING-14 after health-safety finding M2, approved by the lead, and again in TRAINING-15b: it names browser details, and the block is "a few kilometres across", since the fixed 4 × 2 block at zoom 15 is roughly 5 × 2.5 km at the equator; it carries what the owner was told at G1-12: the approximate precision of the area and that OpenStreetMap sees the requests). Whenever the map section is shown in `ask` or `auto` mode, this text sits **above** the map, outside the scaled map layer, and stays fully visible at 320 px:

- `auto`, and `ask` after **Show map**: "Map images for this area load from OpenStreetMap, which sees each request. It receives your IP address, browser details, the time and the map area shown, but not the route line or any health data. At the default zoom limit that area is a block a few kilometres across. Repeated views of routes near home can show roughly where home is, within about 0.5–1 km." It is followed by **Hide map** (4.2).
- `ask` before **Show map**: the same text, starting "When you choose Show map, map images for this area load from OpenStreetMap, which sees each request. …" (TRAINING-11 L8, so it does not read as if images were already loading). It is followed by **Show map**.
- Profile → Training, where the mode is chosen: "Map images load from OpenStreetMap, which sees each request. It receives your IP address, browser details, the time and the map area around each route you view, but not the route line or any health data. At the default zoom limit that area is a block a few kilometres across. Repeated views of routes near home can show roughly where home is, within about 0.5–1 km." (no "this area", which means nothing on that page).

The 0.5–1 km figure is the one in 4.2 and W17. The text does not say "not your route": the block is centred on the route, so that would overstate the protection.

**No egress log for tiles (TRAINING-11 L14, decided in TRAINING-14).** Tile requests are made by the owner's browser, not by the dashboard, and are not recorded the way ADR-014 sends to OpenRouter are. ADR-017 amends ADR-002, not ADR-014.

| Mode | Detail page behaviour | CSP on the detail page |
|---|---|---|
| `off` | Route on a plain background. No **Show map** button and no notice. | DEFAULT_CSP; no `img-src` |
| `ask` | Route on a plain background, the notice and a **Show map** button. Each click applies to this page view only. Tiles then load under the gates of 4.2. | TILE_CSP |
| `auto` (default) | Tiles load once the gates of 4.2 hold (payload loaded, route present, not prerendering, page visible, map 25 % in view), with the notice above and **Hide map** beside it | TILE_CSP |
| unreadable setting | As `off`, plus "The map setting could not be read, so map images are not loaded." | DEFAULT_CSP |

**What leaks, and the mitigations:**

| Leaks to the tile operator and its CDN | Mitigation |
|---|---|
| Tile z/x/y of a fixed 4 × 2 block around the route, giving an area a few kilometres across per view at the default zoom cap | Gating (4.2); the zoom cap; padding, whole-tile centre snapping and the fixed block; no prefetch; the 20-per-view and 80-per-page caps |
| IP address and time of each view | Inherent. With the `auto` default, **every opened workout with a route sends tile requests** once its map scrolls into view. Mode `ask` or `off`, or **Hide map** for one view, avoid it. |
| Repeated views of short loops from one place, likely home | Inherent when views repeat: shared snapped centres can point to home within about 0.5–1 km. Mode `ask` or `off`; the owner may lower the zoom cap to 12–14. |
| Referer `http://127.0.0.1:3110/` and the browser User-Agent | Origin only; no path or ref; `referrerPolicy` set before `src` |
| **Never sent:** route points, timestamps, heart rate, workout type, workout ref, any query string | Tile URLs are built only from the hard-coded template and range-checked z/x/y integers. A test asserts that every request URL matches `^https://tile\.openstreetmap\.org/\d+/\d+/\d+\.png$`. |

**Stays on the PC.** Tiles in the browser's HTTP cache reveal the areas viewed to anyone using this Windows account. That is no wider than the passwordless dashboard itself (ADR-012).

### 4.4 Offline and failure fallback

- **Base drawing.** The route is drawn as SVG on a `--surface-2` background with a light grid, a scale bar, start and end markers and a "North is up" note. This is the view in `off` and `ask` modes before **Show map**, in `auto` mode until the gates of 4.2 hold, after **Hide map**, with an unreadable setting, and the fallback for the cases below.
- **Tile failures.** If any tile errors, or the block has not loaded within 8 seconds, or `navigator.onLine` is false, the tile layer is hidden. The page shows "Map images could not be loaded. Showing the route only." and does not retry automatically. **Try map again** retries once per click; its tiles count toward the 80-tile cap, and the button disappears when the cap is reached or after **Hide map**.
- **No route.** The map area is replaced by a missing-data state (5.3).

---

## 5. User interface

### 5.1 Training list (in `/#training`)

The current "Recent workouts" list becomes **Workouts**.

- **Data.** It is fed by `GET /v1/training/workouts`, not `status.recent_workouts`. The status payload is unchanged, because the mobile container and Overview tests use it.
- **Each row is a link** to `/training/workouts/{ref}` and shows:
  - an activity icon chip (activity tint, 36 px circle);
  - the title (original name) with an "Indoor", "Pool" or "Open water" chip;
  - the date and start time;
  - on the right: duration, distance when recorded, and active energy when recorded;
  - "Not recorded" in muted text in place of a missing value, and "0 m" for a recorded zero.
- **Paging.** **Show more** loads the next cursor page. An optional row of activity filter chips filters only the loaded rows.
- **Overview.** When the widget is starred on Overview, rows show the icon and link, never a map or route. Section 3.4 enforces this.
- **Count and conflict note.** Kept.

### 5.2 Icon set

- **Location.** `workout_icons.js` exports `workoutIcon(key) -> SVGElement`, built with `createElementNS`. It contains no `innerHTML` and no external or `data:` URL (the CSP has no `img-src` on `/`).
- **Drawing.** 24×24 viewBox, `stroke="currentColor"`, 1.75 stroke, round caps, `aria-hidden="true"`. The visible title carries the meaning. Drawn in this repository as simple pictograms.
- **Set:** running, walking, hiking, cycling, indoor cycling (bike on a stand), pool swim (swimmer and lane line), open-water swim (swimmer and wave), strength (dumbbell), HIIT (stopwatch with a bolt), yoga, rowing, elliptical, and a generic fallback (pulse line in a circle).
- **Licence caution.** Do not copy SF Symbols or Apple Fitness glyphs. Apple's terms limit those to Apple-platform software; this task did not re-check the terms. If a third-party set is borrowed, use only ISC or MIT icons, with the licence text kept beside the file.

### 5.3 Detail page (`workout_ui.html`)

The page uses the shared shell: `health_ui.css`, `theme.js`, a back link to Training and the page heading. The document title is the fixed "Workout | Personal Health" and never contains the workout name, so the name does not reach tab titles, history or bookmarks (TRAINING-15b, security L2). From top to bottom:

1. **Header.**
   - The icon, the original name and the location chip.
   - "Tue 9 Dec 2026 · 06:02–06:48", with the date in the reporting time zone and offset-aware times.
   - "Recorded by Apple Watch · Imported from Health Auto Export", or "Source not named".
2. **Summary tiles.** An Apple Fitness-style grid: two columns at 320 px, four at 1280 px.
   - **Always shown for the activity** (a dash and "Not recorded" when absent):

     | Activity | Core tiles |
     |---|---|
     | Running, walking, hiking | Duration, Distance, Average pace, Active energy, Average heart rate, Elevation gain |
     | Cycling | Duration, Distance, Average speed, Active energy, Average heart rate, Elevation gain |
     | Swimming | Duration, Distance, Pace per 100 m, Strokes, Lap length |
     | Strength, HIIT, yoga, other | Duration, Active energy, Average heart rate, Maximum heart rate |

   - **Shown only when present:** total energy, maximum heart rate, cadence, power, flights, temperature, humidity, effort (labelled "Effort score as recorded by Apple"), stroke style, SWOLF, salinity, elapsed time.
   - Each tile has a small basis line: "Recorded", "Calculated from distance and moving time" or "Estimated by Health Auto Export". Average pace and pace per 100 m, worked out on the page from a recorded average speed, say "Calculated from the recorded average speed"; elapsed time says "From start to end, including pauses"; an unknown or missing basis says "Basis not stated", never "Recorded" (TRAINING-11 L1, L2).
3. **Map** (section 4). The notice sits above the map (4.3), then the map, then the attribution. Hidden for indoor, pool and strength workouts with no route.
4. **Heart rate.**
   - The chart is an SVG line of the average, with a min–max band when present, against elapsed time.
   - Gaps are breaks in the line, never zero.
   - It uses the heart category colour throughout. There is no colour change at any value, and no "high" or "low" wording.
   - Recovery is a separate short series, marked "after the workout ended".
   - **Zones:** shown only when the owner has saved them, as horizontal bands on the chart labelled only "Zone 1", "Zone 2" and so on, plus a time-in-zone bar and list. The saved date is not on the bands; it is in the note above the list, "Zones from your Profile setting, saved {date}." Ranges never overlap: "up to 120 bpm", "over 120, up to 140 bpm", "over 175 bpm" (L3). Under **Time in each zone**: "Zones from your Profile setting, saved {date}." and "Each reading counts for up to {one minute | one second | N seconds}, in the zone of its average. Time between readings longer than that counts in no zone, so the zones can add up to less than the workout time. Readings taken while paused count too." (M1; counting rule in 3.2). Without saved zones the chart shows no bands, and a single line says: "You can enter your own heart-rate zones in Profile to see time in each zone."
   - The chart caption gives the readings count and ", grouped by minute (worked out from the spacing of the readings)" or ", grouped by second (worked out from the spacing of the readings)" from `series.grouping`, which the server infers (3.2; TRAINING-15b). The recovery chart adds "Time is counted from the first reading after the workout ended." (L4).
5. **Pace or speed.**
   - Pace for foot activities, speed for cycling, pace per 100 m for swimming when laps carry it.
   - Smoothed with a 30-second median, and labelled "smoothed".
   - Pauses are drawn as gaps. Moments slower than 33:20 per km (8:20 per 100 m for swims, which chart per 100 m like their tile) are not drawn, and the line breaks where they were left out, so a slow stretch is never bridged (L5).
   - An open-water swim's caption adds "Open-water pace comes from GPS, which is less exact in water than on land." (TRAINING-15b).
6. **Elevation.** GPS altitude along the route, labelled "Altitude from GPS. It can differ from any elevation gain in the summary, which comes from the device." (L6)
7. **Splits, segments and laps.**
   - **Splits** ("Estimated by Health Auto Export" unless the row's basis says recorded): index, distance, time and pace, and average heart rate when present. The final partial split is marked "partial". The caption adds "Pace is calculated from distance and time." ("Speed …" for cycling; L2).
   - **Segments**: shown as their own small table when present, with their basis label.
   - **Laps** ("Recorded"): shown separately only when the list is non-empty; always empty in derivation version 1.
   - **Swimming** laps show strokes and stroke style when present.
8. **Events.** Pauses, resumes, laps, markers and segments as a compact timeline.
9. **Source.**
   - "The original record is kept encrypted on this computer." There is **no download link** on this page (M4): the bulk `/v1/sync/details?section=workouts` link is removed, and there is no per-workout download in version 1.
   - The derivation version.
   - A note when data was truncated, or points were dropped as implausible.
   - A conflict note when the saved version was kept.

### 5.4 Missing-data states

| Situation | Text (neutral, no advice) |
|---|---|
| No workouts | "Workouts will appear here after the first workout upload." (existing) |
| `detail: pending` | "Details for this workout have not been prepared yet." |
| `detail: summary_only` | "Only the summary of this workout was uploaded. Details need Health Auto Export workouts in Version 2." |
| `detail: unavailable` | List and Latest workout: summary values, no link, and "Details could not be read on this PC." Detail page (503): "The details of this workout could not be read on this PC." (3.2) |
| Outdoor, no route | "No route was included with this workout. Routes are sent when **Include Route Data** is on in Health Auto Export." |
| Route received, map script not loaded | "The map could not be shown." (never the no-route note; TRAINING-15b) |
| Indoor, pool or strength | Map section omitted. "Indoor workout." appears in the header chip. |
| No heart-rate series | "No heart-rate readings during the workout were included. These are sent when **Include Workout Metrics** is on." |
| Series with gaps | Drawn with breaks. The caption gives the readings count, for example "42 readings". |
| Recorded zero | "0 m", "0 kcal": an ordinary value |
| Not recorded | "—" and "Not recorded", in muted style, never "0" |
| Implausible values dropped | "3 route points outside plausible ranges were left out." |
| Map off, offline or failed | Section 4.4 |
| Database starting (after ADR-015) | The existing 503 handling and message |

### 5.5 Health content rules applied

- **No advice or judgement.** No zones, maximum heart rate, targets, "personal best", "great", "too high" or "recovery needed" are invented or evaluated. No formula such as 220 − age is used.
- **Zones** appear only from the owner's own entry, which is labelled as theirs and dated.
- **Missing, zero and out-of-range values look different:** "Not recorded", a numeric zero, and dropped-point notes respectively.
- **Labels for computed values.** Calculated and estimated values say so, and the estimator is named.
- **Neutral colour.** Colour encodes category, not risk.
- **Source and date** are shown on every page. No AI-written content is involved.
- **Review.** The health-safety review covers all copy before shipping (TRAINING-11).

---

## 6. Threat model delta

| # | Threat | Change | Control | Residual |
|---|---|---|---|---|
| W1 | Location disclosure to the tile operator and CDN | **New outbound path** from the owner's browser. **Amended:** the default is `auto` (always show), so every opened workout with a route sends tile requests unless the owner chose `ask` or `off` | TILE_CSP only on the detail page (3.4); `DEFAULT_MAP_MODE` in one constant; mode `off`/`ask`/`auto`; the six gates of 4.2; zoom cap 15; padding, whole-tile centre snapping and the fixed 4 × 2 block; 20 tiles per view and 80 per page view; each URL once; no ring, no 2× tiles; no prefetch or prerender links; **Hide map** per view; the notice above the map; tests | Area, IP and time of each opened workout are visible to OSMF and its CDN; repeated views of short loops can point to home within about 0.5–1 km. **Accepted by the owner** with the `auto` default (G1-2). |
| W2 | Workout ref or path leaks through the Referer | New. **Amended:** a first request sent before the policy is applied would carry no Referer and risk an OSM block | `referrerPolicy = "strict-origin"` assigned before `src` on tile images only; page `no-referrer`. If OSM refuses the loopback Referer, a provider switch through an ADR amendment; never Referer spoofing or a proxy | None expected; tested in the browser |
| W3 | An XSS uses the widened `img-src` to exfiltrate by encoding data in tile paths | New, small | `script-src 'self'`, no inline script, DOM built without `innerHTML`. `img-src` names one host on one page; `/` keeps no `img-src`. Hard-coded tile template; z/x/y range-checked integers (L3). | Low. Data could reach only OSMF logs, and only with a prior XSS. |
| W4 | Hostile tile responses | New | Images cannot execute script; `nosniff`; no `connect-src` to the host | Negligible |
| W5 | Cross-site cookies on tile requests | New. **Amended:** with `auto` as default these requests happen on every opened workout, so a cookie would link more views to an OSM account | Plain `<img>` with no `crossOrigin` (`TILE_CROSS_ORIGIN = null`), decided in TRAINING-14: the page never reads tile pixels. For the record, TRAINING-12 saw tile responses carry `Access-Control-Allow-Origin: *`, so CORS mode was available but is not used. The README tells the owner that being signed in to openstreetmap.org in the same browser profile can link views to the account | Low; depends on the owner's browser state |
| W6 | Route data at rest | Higher volume, same class | Application-encrypted in both backends. No plaintext coordinates or bounding box. New key purpose labels. | Same as ADR-015 decision 2 |
| W7 | Large or malicious workout payloads | Parse cost grows with routes | Existing 8 MiB and 750k-node bounds; `derive` bounds (2.6); derivation outside the write lock | Long workouts with Seconds grouping can hit 413 (G1-9) |
| W8 | Tiles in the browser cache | New local trace | None added; same exposure as the passwordless dashboard | Accepted (ADR-012 limits) |
| W9 | Third-party code | None with the recommended renderer | Hand-written renderer, no vendor files | Leaflet or MapLibre would add a pinned, vendored, reviewed dependency |
| W10 | Screenshots shared by the owner show the start and end of the route | Display only | Optional start/end trimming, not in scope (G1-8) | Owner's choice |
| W11 | The server becomes an egress point | **Not changed** | No tile proxy. The dashboard and receiver make no outbound request. | — |
| W12 | A handler, a later route or an error path sends a wider CSP, or a header is appended so two policies combine (M1) | New with per-page CSP | The middleware always assigns the CSP; TILE_CSP only for owner + `WORKOUT_PAGE` fullmatch + status 200 + handler value equal to TILE_CSP; otherwise DEFAULT_CSP. Equality tests over every route, error and 403 path, and a throwaway-route test (3.4) | Low; a regression fails the equality test |
| W13 | The owner's `off` or `ask` choice is silently lost and the `auto` default loads tiles: profile save or delete wipes it, or an unreadable row reads as "never set" (H1, M2) | New | Own `training_preference` table and key outside `ProfileStore`; only a missing row means default; an unreadable row gives 503 and DEFAULT_CSP, never tiles, until the owner explicitly saves a new choice with nothing preselected; test that clearing the profile keeps `off` (3.3) | Low |
| W14 | Tiles requested without the owner looking at the map: prerendered or background pages, a map below the fold, prefetch links, resize storms or retry loops (M3) | New | The six gates of 4.2; no prefetch, preload, prerender, preconnect or speculation rules; 300 ms resize debounce without a new block; retry only on click, within the 80-tile cap | Low. Browsers without `document.prerendering` rely on the visibility and in-view gates. |
| W15 | One click on the detail page downloads every workout original, with all routes, as plaintext JSON lines into the Downloads folder (M4) | Removed by this amendment | No download link on the detail page; no per-workout download in version 1. The existing raw section download in the Data area is unchanged and out of scope. | The existing raw download remains where it is today |
| W16 | CPU exhaustion or memory blow-up from a large or crafted route, or from a stored detail that decompresses to a huge size (M5, L7) | Parse cost grows with routes | Thin to 10,000 points before simplification; 2,000,000-evaluation budget with stride fallback; pause boundaries by binary search; `derive` in the thread pool, outside the write lock; decompression capped at 4 MiB; version in the associated data | Low; a crafted batch still costs one bounded `derive` per workout |
| W17 | Precision of the tile block, and narrowing of home across repeated views (L1) | New | Whole-tile centre snapping; a fixed 4 × 2 block independent of screen size; zoom − 1 when the padded route does not fit; zoom cap 15, adjustable down to 12; no 2× tiles | Repeated views of short loops from home can point to it within about 0.5–1 km. Accepted with the `auto` default (G1-2); stated in ADR-017 Consequences. |

**Rejected: a local caching tile proxy in the dashboard.**

- It would make the server process an egress point (ADR-002).
- OSM discourages proxies, and they must identify themselves with a contactable User-Agent.
- Offline caching of OSM tiles is prohibited.

---

## 7. Test strategy

All data is synthetic. Tests never contact a tile server: browser tests intercept the tile host and serve a fixture PNG.

| Layer | Tests |
|---|---|
| `derive` (unit) | Synthetic V2 fixtures `tests/fixtures/hae-workout-{run-route,ride-seconds,pool-swim,strength,v1,imperial,malformed}.json` cover: full detail; Minutes and Seconds; imperial units converted; an unknown unit kept unconverted; zero versus missing; V1 → `summary_only`; a malformed point dropped and counted; bounds truncate and flag; activity mapping for every key plus a fallback; simplification keeps the first, last and pause points and returns ≤ 2,000 points; series gaps kept. **M5:** a 200,000-point synthetic route is thinned to ≤ 10,000 before simplification, the evaluation count stays within 2,000,000 (counted with a spy), a pathological zig-zag route takes the stride fallback and is flagged, and the wall time is recorded. The accepted TRAINING-03 shapes of 3.2 (flattened splits, segments, `laps: []`, `typeCode` events, Core Training → strength, location rules). |
| SQLite store | Save derives (in the thread pool) and encrypts. A canary coordinate, a canary heart-rate value and a canary stroke-style string are **absent** from the raw `records.sqlite3` bytes, and the stroke style is absent from the decrypted summary blob (L8). The most-complete-original rule holds, and a conflict resend never replaces the detail. A row re-labelled with another version fails the tag; a detail that decompresses beyond 4 MiB, or is truncated, gives 503 (L7). The ref is 32 lowercase hex and differs from `records.id` (L6). Backfill (L5): the dry run changes nothing and creates no table; `--apply` is idempotent and resumes after an interruption; it refuses while any of the three ports listens; one failing original is counted and the run continues; output contains counts only. The list never decrypts `apple_archive`; this is counted with a spy. |
| Preference store (H1, M2, L4) | No row → `auto`, `saved: false`. Save `off`, then empty the profile through `PUT /v1/profile` and through `ProfileStore.update`: still `off`. A corrupted row → 503 on `GET`, the detail page sends DEFAULT_CSP with `"setting": "unreadable"` and requests no tile, and only an explicit valid `PUT` replaces it. Every L4 rejection: missing or extra key, wrong case, boolean or float zoom, booleans in zones, non-ascending zones, note without zones, over-length note, wrong media type, over 4,096 bytes. No schema default for `map_mode` in either backend. |
| PostgreSQL | Every `0007` constraint has a failing-insert test. `phi_app` grants are as in 0002. Payload parity: the same uploads give identical list and detail JSON from SQLite and PostgreSQL, apart from `ref`. Reset truncates the new tables. |
| Routes | Owner-only: 403 for a non-loopback client and for a foreign `Origin` or `Sec-Fetch-Site` on `PUT`. 404 for a bad ref, including uppercase hex. Cursor round trip; a 129-character cursor and malformed cursors give 422 without echoing input (L6). No route or bounding-box key appears in the list, status, mobile overview or timeline payloads. The detail payload has no `tiles` template and no `original_download` link (L3, M4). |
| Headers (M1) | **Equality over all routes**: enumerate `app.routes` with valid and invalid parameters, plus the middleware 403 paths and an unknown path. The CSP **equals** DEFAULT_CSP on every response except `GET /training/workouts/{valid ref}` with mode `ask`, `auto` or never set, where it **equals** TILE_CSP. Mode `off`, an unreadable preference and an unknown ref give DEFAULT_CSP. A throwaway route on another path that sets TILE_CSP still sends DEFAULT_CSP. Exactly one CSP header per response, never a combined value. The receiver app sends DEFAULT_CSP everywhere. A unit test asserts `TILE_TEMPLATE` in `workout_map.js` and `TILE_HOST` name the same host. `Referrer-Policy: no-referrer` on every response. |
| Browser (throwaway harness, 320 and 1280 px, light and dark) | Overview with the workouts widget starred, and the Training list: **zero** requests to the tile host. **Default (never set) = `auto`**: zero tile requests before the payload loads, while the page is hidden, while the map is less than 25 % in view (map pushed below the fold) and for a workout without a route; then exactly one 4 × 2 block (8 requests) at 1280 px **and the same 8 URLs at 320 px**. Every tile URL matches the z/x/y pattern with z ≤ cap and x, y in range; no URL requested twice; ≤ 20 per view and ≤ 80 per page view across zoom clicks and retries; `Referer` equals the origin only on the first request. `ask` mode: zero until **Show map**. **Hide map**: no `img` with a tile `src` remains, and no further request follows zoom clicks or **Try map again**; reloading shows the saved mode again; the Profile link is present. The notice is above the map and fully visible at 320 px. Attribution visible and linked. Aborted or timed-out tiles give the fallback message with no automatic retry. 20 resize events within 300 ms cause no tile request. No `rel=prefetch/preload/prerender/preconnect/dns-prefetch` or speculation rules in the served pages. `off` mode and an unreadable setting: no button, no requests. Icons have text titles; missing versus zero render differently; no horizontal overflow; keyboard order; no console errors. |
| Reviews | security-engineer (CSP, egress, encryption), health-safety-reviewer (copy and charts), code-reviewer |
| Live check (owner-approved, once) | TRAINING-12: open one synthetic route over a public place on the owner's PC; confirm OSM serves tiles to the `127.0.0.1` origin and whether CORS headers are present. |

---

## 8. Rollback

| To undo | Do this |
|---|---|
| The map only | Set `map_mode` to `off` in Profile; the detail page sends DEFAULT_CSP at the next page load. For one view, **Hide map**. In code, set `DEFAULT_MAP_MODE = "ask"` or `"off"`, or make the page handler never set TILE_CSP; the middleware then sends DEFAULT_CSP everywhere. |
| The preference store | Older code ignores `training_preference`; drop it if wanted. A preference saved in it is lost, and the next version reads "never set". |
| A provider switch | Change the tile constant and its CSP token together; see ADR-017 |
| The whole feature (SQLite) | Revert the code. `workout_detail` is ignored by older code; drop it if wanted. Originals are untouched. |
| The whole feature (PostgreSQL) | A forward migration drops `workout_detail` and `workout_preference`. Originals in `apple_archive_record` are untouched. |
| Health Auto Export options | Turn off Include Route Data and Include Workout Metrics. Routes already archived remain until a reset. |

---

## 9. Build task graph

Every task:

- starts after G1;
- writes only its paths;
- uses synthetic data;
- does not contact ports 3110, 8743 or 8745 or the tile host, except TRAINING-12.

The usual checks are `uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py scripts/run_local_sync.py` and `uv run --locked ruff check --select S src/api`.

| ID | Role | Depends on | Writes (disjoint) | Acceptance | Validation |
|---|---|---|---|---|---|
| TRAINING-02 | security-engineer | G1 | read-only | **Done 11 Dec 2026.** Findings H1, M1–M5 and L1–L8, dispositioned in this amendment (TRAINING-01b). | Review report |
| TRAINING-02b | security-engineer | 01b | read-only | Re-review of the amended 2.3, 2.7, 3.3, 3.4, 4.2–4.4 and 6 only: each finding closed in design, no new High. Before TRAINING-06. | Review report |
| TRAINING-03 | backend-engineer | G1 | `src/api/workout_detail.py`, `tests/unit/test_workout_detail.py`, `tests/fixtures/hae-workout-*.json` | **Built, uncommitted.** Deviations accepted in 01b and written into 2.4 and 3.2. | `uv run --locked pytest -q tests/unit/test_workout_detail.py`; Ruff and S |
| TRAINING-03b | backend-engineer | 01b | same paths as 03 | M5: thinning to 10,000, the 2,000,000-evaluation budget with stride fallback and flag, binary-search pause boundaries, speed and elevation from thinned points. L8: free text and unconverted unit labels moved out of the summary into the detail; summary quantities carry `unit: null, converted: false`. The `derive` rows of section 7. | `uv run --locked pytest -q tests/unit/test_workout_detail.py`; Ruff and S |
| TRAINING-04 | backend-engineer | 03b | `src/api/sync_store.py` (additive), `scripts/backfill_workout_details.py`, `tests/unit/test_workout_store.py` | Section 2.3 including `ref` (L6), version in the associated data and the 4 MiB decompression cap (L7), the free-text split (L8), backfill rules (L5) and `derive` in the thread pool or outside the lock (M5); the SQLite store rows of section 7. The `status` payload is unchanged apart from `unmapped_workout_names`. | `uv run --locked pytest -q tests/unit/test_workout_store.py tests/unit/test_sync_store_status.py tests/unit/test_local_sync.py` |
| TRAINING-05 | database-engineer | 03b; STORAGE-05 merged | `src/api/localdb/migrations/0007_workout_detail.sql`, the PostgreSQL workout methods in the PostgreSQL Apple store module named by STORAGE-06, `tests/integration/localdb/test_workout_detail_schema.py` | Section 2.7 as amended: `map_mode` NOT NULL **without default**, `hr_zone_note_enc`, version in the associated data, no free-text column; constraint tests; payload parity with SQLite | `uv run --locked pytest -q --postgres tests/integration/localdb/test_workout_detail_schema.py`; `uv run --locked python -m src.api.localdb.migrate status` on a scratch database |
| TRAINING-07 | backend-engineer | 01b | **new** `src/api/training_preferences.py` (`TrainingPreferenceStore`, `DEFAULT_MAP_MODE`, L4 validator), `tests/unit/test_training_preferences.py`, and the profile-reset description string only in `scripts/reset_local_health.py`. **Does not edit `personal_profile.py`.** | Section 3.3: own table and key (H1), missing row = `auto`, unreadable = error, L4 validation; the preference-store rows of section 7, including "clearing the profile keeps `off`" | `uv run --locked pytest -q tests/unit/test_training_preferences.py tests/unit/test_personal_profile*.py tests/unit/test_reset_local_health.py` |
| TRAINING-06 | backend-engineer | 04, 07, 02b | `src/api/training_routes.py`, `src/api/local_sync.py` (router wiring, page and script routes, `DEFAULT_CSP`/`TILE_CSP`/`WORKOUT_PAGE` and the **forced-CSP middleware**, M1), `tests/unit/test_training_routes.py`, `tests/unit/test_csp_all_routes.py` | Section 3 contracts; L6 cursor rules; no `tiles` or `original_download` in the payload; fail-closed page CSP; the Routes and Headers rows of section 7, including equality over all routes | `uv run --locked pytest -q tests/unit/test_training_routes.py tests/unit/test_csp_all_routes.py tests/unit/test_local_sync.py` |
| TRAINING-08 | frontend-engineer | 06 (may start against fixture JSON) | `src/api/workout_icons.js`, `src/api/sync_ui.js`, `src/api/sync_ui.html` | Section 5.1 list, 5.2 icons; Overview widget without a map; no prefetch or prerender links to workout pages | `node --check src/api/sync_ui.js src/api/workout_icons.js`; harness at 320 and 1280 px |
| TRAINING-09 | frontend-engineer | 06, 08 (icons) | `src/api/workout_ui.html`, `src/api/workout_ui.js`, `src/api/workout_map.js`, `src/api/health_ui.css` | Sections 4.2–4.4 and 5.3–5.5 as amended: the six gates (M3); hard-coded `TILE_TEMPLATE` and range checks (L3); `referrerPolicy` and `crossOrigin` before `src` (L2); whole-tile snapping, fixed 4 × 2 block, scaled on narrow screens, zoom − 1 fit (L1); tile limits; **Hide map**; the notice above the map at 320 px; no download link (M4). Light and dark themes. Fallbacks. | `node --check src/api/workout_ui.js src/api/workout_map.js`; harness |
| TRAINING-10 | frontend-engineer | 07, 06 | `src/api/profile_ui.html`, `src/api/profile_ui.js` | Profile → Training at `/profile#training`: map mode showing `auto` as the default when never saved, `off` and `ask` selectable, the notice sentence, zoom cap, own zones with a note; an unreadable setting shows "Your map setting could not be read. Choose one to save it again. Your zoom limit and heart-rate zones could not be read either, so enter them again if you use them." (built copy, accepted in TRAINING-14) with no mode preselected; Hide map's Profile link lands on this section; no derived suggestion | `node --check src/api/profile_ui.js`; harness |
| TRAINING-11 | health-safety-reviewer | 09, 10 | read-only | Section 5.5 holds on every string and chart, including the notice and Hide map text; zero findings left open | Review report |
| TRAINING-12 | qa-engineer, then owner | 06–10 integrated | new `tests/integration/test_workout_browser.py` plus a temp harness | The browser rows of section 7 pass, with the never-set default (`auto`). Then, **with owner approval** (G1-11), one live tile load with a synthetic route confirms OSM accepts the loopback Referer and records the CORS header result. A refusal stops the work and goes to an ADR-017 amendment. | `uv run --locked pytest -q tests/integration/test_workout_browser.py`; full `uv run --locked pytest -q` |
| TRAINING-13 | code-reviewer | 12 | read-only | No blocking findings | Review report |
| TRAINING-14 | technical-writer | 12 | `docs/architecture/HEALTH_AUTO_EXPORT.md`, `README.md` (Training section) | The four Health Auto Export settings in 1.2; the map privacy sentence; that the default is "always show" and how to choose `ask` or `off`; the openstreetmap.org sign-in note (W5); the backfill command | `uv run --locked python scripts/validate_framework.py` |
| TRAINING-15 | lead | G1 | `docs/adr/README.md`, `docs/project/STATUS.md`, `BACKLOG.md` | Index ADR-017; record tasks and G1 answers | `uv run --locked python scripts/validate_framework.py` |
| TRAINING-16 | owner | 14 | iPad settings | Turns on Include Route Data and Include Workout Metrics (Minutes); Run Now; runs the backfill with `--apply` after stopping the tasks | Upload response shows `stored > 0`; the Training list shows `detail: ready` |

`sync_store.py` (TRAINING-04) and `local_sync.py` (TRAINING-06) are shared with storage work. Assign them only while no STORAGE task holds them; LOCAL_STORAGE §8 puts PostgreSQL classes in new files, so the overlap is small. Integration order: 03b → 04 → 07 → 06 → 08 → 09 → 10 → 12, with 05 after STORAGE-05. 07 no longer touches `personal_profile.py` (H1), so it can run in parallel with 03b and 04.

---

## 10. Decisions for the owner (G1)

G1-1 to G1-11 were decided on 11 December 2026; the outcome is in the ADR-017 Status. G1-12 is new, raised by the security review.

| # | Decision | Recommendation |
|---|---|---|
| G1-1 | Tile provider | **OpenStreetMap standard tiles** (keyless, image-only, one host). Fall back to OpenFreeMap with vendored MapLibre if OSM refuses the loopback origin, or if you prefer its stronger published log policy (no IPs in access logs, 7-day deletion). |
| G1-2 | Map default | Recommended `ask`. **Owner decided "always show" on 11 December 2026**: `auto` is the default (`DEFAULT_MAP_MODE`), and `off` and `ask` remain available in Profile. Every opened workout with a route then loads tiles once its map is in view, unless **Hide map** is used for that view. |
| G1-3 | Zoom cap | **15**, adjustable from 12 to 17 in Profile |
| G1-4 | Renderer | **Hand-written** fit-and-zoom renderer, no drag-pan, no third-party code. Choose Leaflet 1.9.4 vendored if you want drag-pan. |
| G1-5 | When to build | **Now, on the SQLite store**, with `0007` added to the PostgreSQL plan, so both stores share one derivation. The alternative is to wait for the ADR-015 cutover. |
| G1-6 | Heart-rate zones | **Only zones you enter yourself** (for example from a clinician or a test), labelled and dated. None by default and none calculated. |
| G1-7 | Health Auto Export options | Turn on **Include Route Data** and **Include Workout Metrics**, with **Time Grouping: Minutes** and **Localize Units** off |
| G1-8 | Trim route start and end in the drawing (for screenshots) | **Not now** |
| G1-9 | Upload size cap | **Keep 8 MiB.** Revisit only if 413 rejections appear in the iPad activity log. |
| G1-10 | Laps, splits and events field names are undocumented | **Allow a key-names-only report**: a local script prints the JSON key structure of your archived workouts, with no values, coordinates or times, so the parser can be fitted. The alternative is to parse defensively and show only what matches. |
| G1-11 | One live tile check (TRAINING-12) from this PC with a synthetic route | **Approve** |
| G1-12 (raised by TRAINING-01b) | The owner accepted "always show" when the stated precision was "about 1–3 km". TRAINING-02 corrected it: repeated views of short loops can point to home within **about 0.5–1 km**. Keep `auto` as the default? | **Reconfirm with the corrected sentence** before TRAINING-09 ships. If the owner prefers, `ask` as the default is a one-constant change. Either way, `off`, `ask` and **Hide map** stay available. |

---

## 11. Sources

Health Auto Export:

- [Workouts format](https://help.healthyapps.dev/en/health-auto-export/export-format/workouts/)
- [Export format](https://help.healthyapps.dev/en/health-auto-export/export-format/)
- [REST API automation](https://help.healthyapps.dev/en/health-auto-export/automations/rest-api/)

OpenStreetMap:

- [OSMF tile usage policy](https://operations.osmfoundation.org/policies/tiles/)
- [OSMF privacy policy](https://osmfoundation.org/wiki/Privacy_Policy)
- [OSMF attribution guidelines](https://osmfoundation.org/wiki/Licence/Attribution_Guidelines)
- [OSM blocked tiles](https://wiki.openstreetmap.org/wiki/Blocked_tiles)

OpenFreeMap:

- [Home](https://openfreemap.org/)
- [Quick start](https://openfreemap.org/quick_start/)
- [Terms](https://openfreemap.org/tos/)
- [Privacy](https://openfreemap.org/privacy/)

Other providers:

- [CARTO basemap keys](https://www.carto.com/basemaps/apikey/)
- [CARTO basemaps FAQ](https://docs.carto.com/faqs/carto-basemaps), from search results only
- [MapTiler pricing](https://www.maptiler.com/cloud/pricing/)
- [Stadia pricing](https://stadiamaps.com/pricing/)
- [Stadia authentication](https://docs.stadiamaps.com/authentication/)
- [Esri basemaps](https://www.esri.com/en-us/arcgis/products/arcgis-location-platform/services/basemaps) and [basemap sessions](https://www.esri.com/arcgis-blog/products/platform/announcements/basemap-sessions), from search results only; the attribution text is not verified

Renderers:

- [MapLibre GL JS docs (CSP)](https://maplibre.org/maplibre-gl-js/docs/)
- [MapLibre licence](https://github.com/maplibre/maplibre-gl-js/blob/main/LICENSE.txt)
- [Leaflet releases](https://github.com/Leaflet/Leaflet/releases)
- [Leaflet licence](https://github.com/Leaflet/Leaflet/blob/main/LICENSE)
