# W1 synthetic wearable imports

**Scope** REQ-18 · Synthetic Apple Health XML/ZIP, FIT, TCX, GPX and scoped CSV.

Use the existing authenticated, loopback-only application. The Wearables workspace posts the selected file as bytes to `POST /v1/imports/wearables`, with `format` set to `apple-health`, `fit`, `tcx`, `gpx` or `csv`. An import returns `201` and a stable UUID on creation. An identical upload returns `200` and the same UUID. `GET /v1/wearable-imports/{id}` retrieves the normalized observations and provenance, and `DELETE` on that route applies the existing deletion procedure. A replay of deleted bytes returns `409`. Insole and wearable IDs are scoped to their own routes.

## Boundaries and provenance

The workspace timeline reads normalized observations for one calendar date in a selected
IANA timezone. It shows untimed observation counts, retains overlapping workouts and
marks duplicates by preferred source. The listed gaps describe coverage by recorded
workout and sleep intervals. A DST transition can change the elapsed length of a
calendar day. The timeline supports 128 stored imports and 5,000 events per day.
An aggregate 32 MiB limit applies before the service decodes stored observations.
For TCX activities with complete lap timing, the view derives the workout end
from the latest lap start plus duration and reports the derivation alongside the event.
Saved training annotations store planned and completed minutes, effort and splits.
The source link resolves the unmodified workout from its import and digest. After
source deletion the annotation remains available and the workout is marked unavailable.

- The Apple Health root must carry `synthetic="true"`. A ZIP may contain only one recognized export XML file and an optional empty directory entry. The importer reads the XML within byte and parser limits without extracting files. FIT files must carry development manufacturer 255 and synthetic product 65000 and pass framing and CRC checks. Use the supplied synthetic fixtures and keep actual exports outside Git.
- Store original bytes in the encrypted object directory. PostgreSQL holds the source format, SHA-256, size and normalized observations. Return UTC timestamps, source offsets, units and source/device metadata when recorded. Unsupported fields stay absent. Exact replay is deduplicated per format and source hash. Overlap reconciliation across devices or semantically equivalent files remains later work.
- Backups retain both wearable and insole originals. Restore reads earlier insole-only backups and applies the existing tombstone ledger before serving restored data. The object directory binding blocks v0.1.0 from opening a store once wearable writes have started.
- TCX uses a synthetic root marker. The supported profile preserves workout, lap and trackpoint observations and their source order. Missing timestamps stay absent.
- GPX uses the synthetic root marker and preserves waypoints, routes and track segments. Coordinates retain source indices and unknown time or elevation stays absent. Choose `format=gpx` at the upload endpoint.
- CSV starts with `# synthetic-wearables-v1` and the header `metric,start_at,end_at,value,unit,source`. The parser requires approved metric/unit pairs and explicit time offsets. A blank measurement remains absent and a measured zero is retained. Choose `format=csv` at the upload endpoint.
- Apple HealthKit, Garmin Connect, real files and route processing beyond stored supported synthetic fields are outside this increment.

The Apple format boundary follows the [Apple Health export documentation](https://support.apple.com/guide/iphone/share-your-health-data-iph5ede58c3d/ios). The FIT importer uses the [FIT protocol](https://developer.garmin.com/fit/protocol/) and [fitdecode](https://pypi.org/project/fitdecode/0.11.0/).
