# Daily Apple Health sync from iPad

The [Personal Health dashboard](http://127.0.0.1:3110) shows daily activity and sleep, weight history, height, BMI, recent workouts, and the latest imported value per numeric metric. It opens without a password on the Windows PC. Users and programs with access to this computer can reach the local dashboard. The iPad sends to a separate HTTPS endpoint on the local Wi-Fi. Its upload token authorizes uploads only.

## Pair the iPad

1. On the PC, open Personal Health and expand **iPad setup**. Download the public `sync-ca.cer` certificate and transfer only that certificate to the iPad. Install its profile, then turn on trust at **Settings → General → About → Certificate Trust Settings**. [Apple's certificate instructions](https://support.apple.com/en-au/102390)
2. On the iPad, join the same Wi-Fi, confirm the desired readings are visible in the Health app, and grant Health Auto Export access to those categories. Allow local network access if iPadOS prompts. [Health data and sources](https://support.apple.com/en-au/108779)
3. Under **Automations → New Automation → REST API**, edit the existing automations or create one per available data type below. Set **Export Format** to **JSON**, **Date Range** to **Default**, enable **Batch Requests**, and set **Sync Frequency** to **1 Day**. Default covers yesterday through the current run. [HealthyApps REST setup](https://help.healthyapps.dev/en/health-auto-export/automations/rest-api/)
4. Use the HTTPS receiver URL shown in Personal Health. For the daily totals automation below, append `/daily` to that URL. Set the **Authorization** HTTP header to `Bearer <upload-token>` using the value in `%LOCALAPPDATA%\PersonalHealthSync\upload-token` on the PC. Keep the token inside the app and keep it out of automation backups.

| Automation | Data Type and settings |
|---|---|
| Daily activity totals | **Health Metrics** on the `/daily` URL. Select **Steps**, **Walking + Running Distance**, **Active Energy**, **Basal Energy Burned**, and **Apple Exercise Time**. Turn **Summarize Data** on, choose **Days** for **Time Grouping**, and set **Date Range** to **Yesterday** for a completed day. If the same metric has separate totals from multiple devices, select one preferred source. |
| Apple Health detail | **Health Metrics** on the original URL. Select the metrics you want to archive, including **Sleep Analysis**, **Weight & Body Mass**, and **Height**. Turn **Summarize Data** off for individual readings. You can keep the five activity metrics in this automation for detail. |
| Apple workouts | **Workouts**, **Export Version 2**. The importer retains workout details and metrics. Enable routes if you want to include GPS locations. |
| Additional categories | Create separate JSON automations for **Symptoms**, **ECG**, **Heart Rate Notifications**, **State of Mind**, **Cycle Tracking**, and **Medications** when these are available to the app on the iPad. |

Tap **Run Now** on each automation while the iPad is unlocked. On the PC, check the last successful upload and **Imported data downloads**, then enable the automations. Enable **Background App Refresh** for Health Auto Export and leave Low Power Mode off when you expect the sync. The daily cadence is best-effort and iPadOS requires the device to be unlocked while reading Health data. For a chosen time, use a **Time of Day** personal automation in Shortcuts, set it to **Run Immediately**, and add Health Auto Export's **Run Automation** action for each configured automation. Use Activity Logs to check a missed run or **Manual Upload** to fill earlier dates in small windows. The receiver accepts up to 8 MiB per batch. [HealthyApps background behavior](https://help.healthyapps.dev/en/health-auto-export/automations/) · [Shortcuts setup](https://help.healthyapps.dev/en/health-auto-export/automations/schedule-automations-using-shortcuts/)

## Dashboard and original data

The encrypted archive accepts all eight documented HealthyApps JSON sections. Numeric measurements and compatible sleep segments and workouts also populate the dashboard. Categories such as ECG and medication events are available as original records in the section downloads. Records that cannot be plotted are still archived if their JSON structure is accepted. The iPad's available records and Health permissions determine what can be sent. Use Apple Health's native export for a separate device archive. [HealthyApps JSON sections](https://help.healthyapps.dev/en/health-auto-export/export-format/) · [Apple Health export](https://support.apple.com/en-au/guide/ipad/ipade9e6b160/ipados)

For cumulative activity metrics, a validated daily summary takes precedence over individual readings for the same day. A summary belongs to the calendar date written in its own timestamp and offset, whichever timezone the dashboard reports in. When the `/daily` URL receives several summaries for one metric and day, the most recent upload wins, including when the source name differs. Exact replays are idempotent. Individual readings can supply a total when their intervals are compatible and the day has no summary. Conflicting sources or multiple readings without coverage intervals can leave a gap. Both formats remain in the archive for inspection. Keep completed-day summaries separate from partially recorded totals for today.

The `/daily` URL accepts a batch only when every total in it is for a completed local day and is plausible for one day. A summary without an end time is complete at the next local midnight when the iPad's offset matches this PC's timezone, and otherwise 25 hours after it starts. A batch with a total above 150,000 steps, 15,000 kcal of active energy, 6,000 kcal of resting energy, 1,440 exercise minutes, or 250 km is rejected with HTTP 422, which catches weekly or monthly grouping.

Sleep counts toward the day you wake up. Asleep segments from one source that are less than three hours apart form one session, and the whole session is added to the local date on which it ends. If segments for a day come from more than one source, or there are none, the dashboard uses the most recently uploaded summarized sleep total for that date.

In the seven-day trends, heart rate, blood oxygen, and respiratory rate show each day's mean. Other metrics show the day's last reading. The latest-value tiles and body measurements ignore readings dated more than 24 hours after the current time.

Each upload response reports `received`, `stored`, `projected`, and `unprojected`. `projected` counts readings the dashboard can use. `unprojected` counts metric samples and workouts that were kept only as originals because they could not be read, for example a missing quantity or an unreadable date. The dashboard's status response repeats the counts for the latest upload as `last_upload_result`.

To label an already-imported ZIP that is known to contain daily summaries, run `uv run --locked python -m scripts.mark_apple_daily_export <zip>`. Review the proposed label count before repeating with `--apply`. This changes calculation metadata for matching encrypted rows and leaves the original import and last-upload timestamp in place. The ZIP must contain completed days only. A label added this way ranks below every summary the `/daily` URL has already received for that metric and day.

The BMI tile uses the latest valid weight and height and shows the date of each source measurement. Add the measurements in Apple Health if they are missing. [BMI calculation and limitations](https://www.healthdirect.gov.au/procedures/health-screenings/body-mass-index-bmi-and-waist-circumference)

The dashboard uses your current age band to display Australian population references. Save a birth date in **Profile** to enable the matching sleep range and steps reference. Missing readings leave gaps in the line chart. BMI is shown separately as screening context. The app uses measured activity and sleep as recorded and does not derive a weight, distance, calorie, or heart-rate target from BMI. [Australian movement guidelines and evidence report](https://www.health.gov.au/resources/publications/australian-24-hour-movement-guidelines-for-adults-18-to-64-years-and-older-adults-65years) · [Healthdirect BMI guidance](https://www.healthdirect.gov.au/procedures/health-screenings/body-mass-index-bmi-and-waist-circumference)

## Labs and prescriptions

Use [Profile setup](http://127.0.0.1:3110/profile) to save a name, date of birth, location, and optional measurements. The dashboard uses the most recent valid measurement from Apple Health or the saved profile.

Open [Clinical records](http://127.0.0.1:3110/records) on the PC to upload lab reports, exam requests, imaging reports, or prescriptions as PDF, JPEG, or PNG. PDF review runs locally with the installed text extractor and Windows OCR when available. Open each candidate result beside its source PDF, verify the value, units, and collection date, then record the selected rows. For unclear documents, correct the document type and date in the review view or enter values manually. The records stay in the encrypted local profile.

**Plan next exams** lists possible tests detected in clinician requests with links to the originals. Confirm whether each item was completed and add questions for your next visit. The panel does not assign clinical urgency or derive indications from missing files. [Interpreting pathology results](https://www.healthdirect.gov.au/procedures/diagnostic-tests-and-scans/understanding-pathology-tests)

For a local folder review, run `uv run --locked python -m scripts.import_clinical_folder <folder>` to count and classify PDFs. Add `--apply` to archive originals and draft observations. The tool reports only counts and does not print filenames or result values.

Under **Blood-test reminder**, enter the first date and optional repeat interval agreed with your clinician. Download the calendar reminder and open it in your calendar to enable its alerts. The event uses a generic private title. This workflow schedules reminders. Test orders and bookings go through your care provider.

## Windows startup and recovery

The default profile is `%LOCALAPPDATA%\PersonalHealthSync`. Keep that profile on an encrypted drive with access limited to the Windows owner and administrators. On a new PC, choose the Wi-Fi address and its actual prefix length before creating a profile. Use a stable DHCP reservation if your router supports it, because the generated certificate is specific to the configured IP address.

```powershell
uv sync --locked
uv run --locked python -m scripts.run_local_sync setup --bind 192.168.1.20/24
.\scripts\register_local_health.ps1
```

The two Windows tasks start the dashboard and HTTPS listener when this Windows user signs in. The PC must be awake with this user signed in when the iPad uploads. For manual startup, run `uv run --locked python -m scripts.run_local_sync dashboard` and `uv run --locked python -m scripts.run_local_sync serve` from separate terminals.

The scoped Windows Firewall exception allows inbound TCP 8743 to the receiver's private IP from its local subnet on the Wi-Fi interface and network profile. The dashboard port 3110 binds to loopback. To check TLS from the iPad, open the receiver URL in Safari. An HTTP 405 response indicates that HTTPS reached the upload endpoint, which accepts POST. If Safari cannot connect, check the Wi-Fi subnet, certificate trust, firewall profile, and whether Windows is awake.

The encrypted store is separate from the synthetic workspace. Repeat original records are deduplicated. If a saved workout ID is uploaded with changed details, the dashboard keeps the saved summary and reports the conflict. The conflict count covers every distinct workout affected across uploads. The later source record is still archived alongside new records from the same batch.

### Renew the certificate

The receiver's certificate is valid for 365 days and its certificate authority for 370 days. The dashboard's status response gives the expiry as `certificate_expires`. Renew before that date, because the iPad stops uploading once the certificate has expired.

1. On the PC, run `uv run --locked python -m scripts.run_local_sync renew-cert`. This issues a new certificate authority and receiver certificate for the same address. The upload token, store key, profile settings, and databases are unchanged. The replaced files stay in the profile as `sync-ca.cer.previous`, `server.pem.previous`, and `server-key.pem.previous`.
2. Restart the HTTPS receiver task so it serves the new certificate.
3. On the iPad, remove the old profile under **Settings → General → VPN & Device Management**. Download the new `sync-ca.cer` from **iPad setup**, install it, and turn on trust at **Settings → General → About → Certificate Trust Settings**, as in pairing.
4. Tap **Run Now** on one automation and confirm the last upload time changes on the PC.

The authority's private key is never stored, so every renewal needs the trust step on each device. The automations keep their URL and token.

### Back up or retire

The store uses SQLite's write-ahead log. While a task is running, `records.sqlite3-wal` and `records.sqlite3-shm` can appear beside `records.sqlite3` and belong to it. Stop both Windows tasks before copying the profile. Keep the copy encrypted. To rotate the upload credential, run `uv run --locked python -m scripts.run_local_sync rotate upload-token` and replace the header value on both iPad automations. To retire the setup, stop both tasks in Task Scheduler and run `./scripts/register_local_health.ps1 -Uninstall`. Remove the scoped firewall rule and the iPad's certificate trust.

### Start again from an empty system

The reset tool empties the local stores so that everything can be imported again. By default it clears the Apple Health store, which holds everything the iPad uploaded, and the clinical records store, which holds documents, results, checklist items, and the reminder. It replaces each store's whole database file, so anything else kept inside those two stores goes with them. The saved profile stays unless you ask for it.

The store key, the certificate files, the upload token, and `profile.json` are never touched, so the iPad keeps its pairing, URL, and token. Any other file in the profile directory that the tool does not recognise is left in place and counted in its output. The output gives kinds of file, counts, and sizes only.

1. Stop both Windows tasks: `Stop-ScheduledTask -TaskName 'Personal Health Dashboard'` and `Stop-ScheduledTask -TaskName 'Personal Health Receiver'`. The tool refuses to change anything while the dashboard or receiver is listening, while another program has a store open, or while a document import is running.
2. Run `uv run --locked python -m scripts.reset_local_health`. This is a dry run. It lists what would be cleared and changes nothing.
3. Run it again with `--apply` and type `erase my local health data` when asked. For a run without a prompt, add `--confirm "erase my local health data"`.
4. Start both tasks with `Start-ScheduledTask`. On the iPad, tap **Run Now** on each automation and use **Manual Upload** for earlier dates. Upload your documents again in Clinical records, or run `uv run --locked python -m scripts.import_clinical_folder <folder> --apply`.

| Option | Effect |
|---|---|
| `--include-profile` | Also clears the saved name, date of birth, location, measurements, and daily goals. |
| `--only apple` or `--only clinical` | Clears that one store. |
| `--delete` | Deletes the cleared files instead of keeping a backup. Deleted data cannot be recovered. This is an ordinary file deletion, not a secure erase. |
| `--purge-backups` | Deletes earlier `reset-backup-*` folders and clears nothing else. It needs `--apply` and the same phrase. |
| `--home <directory>` | Uses a profile directory other than `%LOCALAPPDATA%\PersonalHealthSync`. |

With `--apply`, the cleared files move into a new `reset-backup-<UTC time>` folder inside the profile directory, and empty stores are created in their place. The earlier records therefore stay on this PC, encrypted with the same store key, until you run `--purge-backups --apply`. To undo a reset, stop both tasks and move the files from that folder back into the profile directory, replacing the empty ones.

The tool exits with status 0 after a dry run or a completed reset, and with 1 when it refused and changed nothing. Status 3 means it stopped or finished with a problem. The output then says what was done, what was not, and where the cleared files are.
