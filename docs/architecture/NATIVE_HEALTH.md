# Personal Health on iPad and iPhone

The [Swift Playgrounds project](../../src/apple/PersonalHealth.swiftpm) uses SwiftUI split navigation, SF Symbols, and Swift Charts. Its base target is iOS and iPadOS 17 or later. It opens with synthetic sample data and contains no credentials. For an iPad review, unpack the ZIP in Files, open `PersonalHealth.swiftpm` in a current version of Swift Playgrounds, then tap **Run App**. The package targets both `.pad` and `.phone`. [Run your app in Swift Playgrounds](https://support.apple.com/guide/playgrounds-ipad/run-your-app-itc650868b1f/ipados)

Apple Intelligence can rewrite a step trend when the user taps **Activity recap**. The on-device model receives a day count and a comparison between the first and last recorded day. The dashboard works without Apple Intelligence. The recap requires a compatible device, an available model, and iOS or iPadOS 26 or later. [Apple Foundation Models](https://developer.apple.com/documentation/foundationmodels/generating-content-and-performing-tasks-with-foundation-models)

## Start a clean local container

From the repository root in PowerShell, select a new profile path inside a private directory outside the repository. Docker Desktop must have access to the two generated directories. The Compose stack binds HTTP to loopback by default for local verification or a host reverse proxy.

```powershell
$profileDir = Join-Path $env:LOCALAPPDATA 'PersonalHealthContainer'
uv run --locked python -B scripts/init_mobile_health.py $profileDir --apple-upload
$env:PHI_MOBILE_DATA_ROOT = Join-Path $profileDir 'data'
$env:PHI_MOBILE_SECRET_ROOT = Join-Path $profileDir 'secrets'
docker compose -f compose.mobile-health.yaml up --build -d --wait
Invoke-RestMethod 'http://127.0.0.1:8745/healthz'
```

The initializer refuses to overwrite a profile. It builds the profile in a temporary sibling directory and moves it into place when complete, so a failed run can be repeated. Omit `--apple-upload` to run without the import route. On Linux hosts, set `PHI_MOBILE_UID` and `PHI_MOBILE_GID` to the non-root host owner of the profile so the container can read the mounted secrets and write the encrypted database. Stop the stack with `docker compose -f compose.mobile-health.yaml down`. Protect the encrypted database and its matching 32-byte key in separate backups.

## Connect a device after LAN or HTTPS deployment is approved

Use a trusted HTTPS reverse proxy, or merge `compose.mobile-health.tls.yaml` with the base file. The TLS override requires Compose 2.24.4 or later. Set `PHI_MOBILE_BIND_IP` to the specific approved host address and `PHI_MOBILE_TLS_ROOT` to a protected directory containing only `server.pem` and `server-key.pem`. The certificate must match the server address and be trusted by the Apple device. `PHI_MOBILE_TLS_PORT` defaults to `8745`. Add a firewall rule only for the approved clients. Start and stop the stack with the same two `-f` arguments.

In the app, open **Connection**, enter the base HTTPS address, and enter the value from `mobile-read-token` without a prefix. The app sends it as a bearer credential and saves a successful pairing in device-only Keychain storage. Choose **Disconnect** to remove the saved pairing.

Apple Health Auto Export uses two routes and a separate `Authorization` header with `Bearer ` plus the container's `upload-token`. Send individual readings, workouts, and other categories to `POST /v1/imports/apple-health-auto-export`. Send cumulative metrics summarized by day to `POST /v1/imports/apple-health-auto-export/daily`, with **Date Range** set to **Yesterday**. Both routes share the handler and validation of the Windows receiver described in [Daily Apple Health sync from iPad](HEALTH_AUTO_EXPORT.md). The daily route accepts only completed days and plausible one-day totals, and returns HTTP 422 for a partial total for today. An accepted daily total replaces individual readings for its metric and day, and a later upload for the same day replaces an earlier one. A total without an end time is complete at the next local midnight only when the container's timezone has the offset in the upload. A container on UTC therefore waits 25 hours from the start of the day. On the first route, the API reports missing values when multiple point samples in a day make a total ambiguous. Existing dashboard data and credentials stay in the legacy profile until a separate migration is approved. An offline migration requires stopping writers, a coherent encrypted SQLite snapshot, and its matching key. Clinical PDFs, prescriptions, profile details, and routes are outside the mobile read API in this build.

## Publish later

Register your own bundle identifier and choose your developer team before uploading a signed build. Swift Playgrounds on iPad can upload to App Store Connect. Use TestFlight to verify installation on both devices before requesting App Store review. An external beta or public release needs a separately approved HTTPS deployment and a review of account isolation, backups, health-data handling, and App Store privacy disclosures. This container assumes one owner and one private store. [Swift Playgrounds distribution](https://support.apple.com/guide/playgrounds-ipad/share-a-playground-itc65b2d9a15/ipados) · [TestFlight](https://developer.apple.com/testflight/)
