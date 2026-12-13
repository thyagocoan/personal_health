"use strict"

// System page (CONTAINER_PLATFORM.md section 6 and the 5.2 set-up wizard; CONT-10). Services,
// jobs, backups, storage, OpenRouter keys, spend, receiver and updates, all from /v1/system/.
// The page shows codes and counts only: every code is mapped to fixed text here, and an unknown
// code gets a general sentence. Keys are write-only: a typed key is sent once and cleared, and
// no answer is expected to carry it back. The recovery key and the upload token are shown only
// after an explicit request and are cleared from the page when their window or box is closed.
// Nothing here is written to browser storage, and every text is set with textContent.

const byId = (id) => document.getElementById(id)
const api = "/v1/system"
const requestTimeout = 30000
const runPollMs = 2000
// While a job runs or a command waits (SYSTEM-LIVE: every 3 to 5 s while a job runs).
const overviewBusyMs = 4000
const overviewIdleMs = 30000
const keysPendingMs = 3000
const keysPendingTries = 10
// Design section 12: "waiting for worker" after 30 s and "worker not running" after 60 s.
const waitingSeconds = 30
const notRunningSeconds = 60
const backupAgeHours = 36
const lowDiskBytes = 10e9
const certificateDays = 30

const codePattern = /^[a-z0-9][a-z0-9_.:-]{0,63}$/
const kindPattern = /^[a-z][a-z0-9_]{1,23}\.[a-z][a-z0-9_]{1,39}$/
const namePattern = /^[a-z][a-z0-9_]{0,39}$/
const componentPattern = /^[a-z0-9][a-z0-9_.:+/-]{0,95}$/
const versionPattern = /^[A-Za-z0-9_.:+~-]{1,80}$/
const advisoryPattern = /^[A-Z]+-[A-Za-z0-9-]{3,40}$/
const revisionPattern = /^[0-9a-f]{7,40}$/
const setIdPattern = /^[A-Za-z0-9_.:-]{1,80}$/
const openRouterKey = /^sk-or-v1-[A-Za-z0-9]{32,128}$/
const moneyInput = /^[0-9]{1,4}(\.[0-9]{1,2})?$/

const general = "Something unexpected was reported. The code is shown for the lead."
const generalRequest = "That did not complete. Try again in a moment."

// ----- Fixed texts for codes ------------------------------------------------------------------

const serviceNames = new Map([
  ["dashboard", "Dashboard"],
  ["receiver", "Apple Health receiver"],
  ["research-worker", "Research worker"],
  ["health-worker", "Health worker"],
  ["init", "Set-up check (init)"],
  ["postgres", "Database (PostgreSQL)"],
  ["qdrant", "Search index (Qdrant)"],
  ["pg-drill", "Restore drill database"],
  ["egress-proxy", "Internet gateway (egress proxy)"],
  ["ocr", "PDF reading (OCR)"],
  ["receiver-relay", "Receiver relay"],
  ["mobile-api", "Mobile backend"],
])
// Services that send heartbeats carry a build; the others are seen through probes only.
const heartbeatServices = new Set(["dashboard", "receiver", "research-worker", "health-worker", "init"])
const serviceStates = new Map([
  ["ok", ["Running", "ok"]],
  ["degraded", ["Needs attention", "attention"]],
  ["starting", ["Starting", "attention"]],
  ["stale", ["Not heard from in the last minute", "attention"]],
  ["not_reporting", ["Not reporting", "off"]],
])
const serviceActions = new Map([
  ["restart", "Restart"],
  ["pause_uploads", "Pause uploads"],
  ["resume_uploads", "Resume uploads"],
])

// Reason codes from heartbeats, init, backups and services (design 3, 4.7, 4.8, 5.1, 12).
const reasonTexts = new Map([
  ["starting", "Starting up."],
  ["heartbeat_stale", "No heartbeat in the last minute."],
  ["pool_unavailable", "The dashboard cannot reach the database."],
  ["postgres_unreachable", "The database is not answering."],
  ["qdrant_unreachable", "The search index is not answering."],
  ["schema_behind", "A database update is waiting. It is applied when the system next starts with the start command."],
  ["schema_ahead", "The database is newer than this build. Start the newer build again, or restore the backup taken before the update."],
  ["dirty_build", "This build was made from code that was not committed. Updates are applied from committed code only."],
  ["revision_mismatch", "This service runs a different build from the others."],
  ["cert_ip_mismatch", "The receiver certificate does not match the network address in the settings. Renew the certificate."],
  ["cert_expiring", "The receiver certificate ends within 30 days. Renew it, then trust the new certificate on the iPad."],
  ["cert_expired", "The receiver certificate has ended. Renew it, then trust the new certificate on the iPad."],
  ["uploads_paused", "Uploads are paused. The iPad is asked to send again later."],
  ["spool_backlog", "Some uploads are waiting to be saved."],
  ["quarantine_nonempty", "Some uploads were set aside because they could not be read."],
  ["model_missing", "The search model is not downloaded yet."],
  ["model_unverified", "The search model has not passed its file check."],
  ["store_key_missing", "The store key is missing while data exists. Restore from a backup with your recovery key."],
  ["legacy_conflict", "A key from the old profile differs from the one already set up. Nothing was replaced."],
  ["wrong_class", "The database is marked for a different kind of data (test or real)."],
  ["disk_low", "Less than 10 GB is free on the disk."],
  ["backup_folder_unavailable", "The backup folder cannot be reached. Check that its drive is connected."],
  ["backup_stale", "The newest backup is more than 36 hours old."],
  ["drill_not_passed", "The last restore drill did not pass. Your data was not changed. Run the restore drill again under Backups."],
  ["drill_due_after_migration", "Your data was moved to the new database, so a restore drill runs by itself once the health worker is running. It restores the newest backup into a scratch database and does not change your data. This step is marked done when the drill passes."],
  ["offsite_unavailable", "The off-site copy folder cannot be reached."],
  ["key_missing", "An OpenRouter key is not set."],
  ["three_unsuccessful", "The last three scheduled runs did not finish."],
  ["migration_scratch_not_empty", "The migration scratch volume still holds private copies of your old data. It is emptied and removed once the move has been checked."],
  // Page-wide codes of the overview (system_routes.py). The page says each in its own words when
  // it can, so these are shown only when it cannot.
  ["job_failing", "Three or more runs of a job in a row did not finish."],
  ["restore_incomplete", "A restore stopped before it finished. Running it again under Backups resumes it."],
])
// Codes of design revision 3 (sections 2.4, 3.2, 4.11, 7.3, 8.1 and the M6 rules). They can
// arrive as service reasons or as run codes, so both maps carry them.
const platformCodes = [
  ["backup_root_refused", "The backup folder was refused because it is inside the project folder or a cloud-sync folder. Set a local folder outside both in platform.env."],
  ["trusted_peer_invalid", "The trusted network address settings are not valid, so the service did not start. Check PHI_TRUSTED_PEERS in platform.env."],
  ["not_empty", "The health database already holds data, so the restore stopped before changing anything."],
  ["envelope_member_unknown", "The backup's key envelope holds an item this build does not know, so the restore stopped before replacing any key."],
  ["model_hash_mismatch", "The search model files do not match their expected checksums, so local search is off until the model is downloaded again."],
  ["ocr_unavailable", "The PDF reading service is not available. Uploads are still saved, and values can be entered by hand."],
  ["expired", "Not picked up within 10 minutes, so it was not run."],
  ["sessions_open", "Connections to the health database did not close in time, so the restore stopped. Running it again resumes it."],
  ["key_mismatch", "The key typed does not match the one shown. Check each group against what you wrote down and type it again."],
]
for (const [key, text] of platformCodes) reasonTexts.set(key, text)
// Run error codes and command outcome codes (design 4.4, 4.5).
const runCodeTexts = new Map([
  ["locked", "Another research run held the lock, so this one was skipped."],
  ["timed_out", "The run reached its time limit and stopped."],
  ["busy", "Another job in the same group was running."],
  ["unavailable", "A service it needs could not be reached."],
  ["network", "The internet could not be reached."],
  ["cap_reached", "A spending cap was reached."],
  ["key_invalid", "The OpenRouter key was not accepted."],
  ["key_missing", "The OpenRouter key is not set."],
  ["no_credit", "The OpenRouter key has no credit left."],
  ["config_invalid", "The settings could not be read."],
  ["interrupted", "The worker stopped during the run."],
  ["paused", "The schedule is paused."],
  ["superseded", "A newer request replaced this one."],
  ["already_running", "This job is already running."],
  ["not_running", "Nothing is running to cancel."],
  ["not_schedulable", "This job does not run on a schedule."],
  ["invalid_params", "These options are not allowed for this job."],
  ["unknown_kind", "The worker does not know this job."],
  ["log.dropped", "More log lines were written than are kept."],
  ["schedule.missed", "A scheduled time passed while the system was off, too long ago to catch up."],
])
for (const [key, text] of platformCodes) runCodeTexts.set(key, text)
// Answers to the page's own requests (the `code` of an error body).
const requestTexts = new Map([
  ["busy", "Another job in the same group is running. Try again when it has finished."],
  ["rate_limited", "Too many requests in one minute. Wait a moment, then try again."],
  ["revision_mismatch", "The schedule was changed elsewhere after this window opened. The saved schedule is shown now; check it and save again."],
  ["invalid_params", "These options are not allowed for this job."],
  ["invalid_time", "Enter a time as hours and minutes."],
  ["invalid_weekdays", "Choose at least one day."],
  ["invalid_format", "This does not look like an OpenRouter key. Nothing was saved."],
  ["too_long", "That is longer than a key can be. Nothing was saved."],
  ["unknown_secret", "This key is not used by this build."],
  ["cap_invalid", "Enter each cap in dollars, for example 2 or 2.50."],
  ["cap_order", "The daily cap cannot be larger than the monthly cap."],
  ["already_revealed", "The recovery key was already shown once and cannot be shown again. If it was not written down, a key rotation makes a new one."],
  ["already_confirmed", "The recovery key is already confirmed."],
  ["velocity_invalid", "These limits are outside the allowed range. Nothing was saved."],
  ["revision_conflict", "The limits were changed elsewhere after this page loaded them. The saved values are shown now; check them and save again."],
  ["askme_revision_conflict", "The Ask me switches were changed elsewhere after this page loaded them. Nothing was changed; the saved settings are shown now. Check them and try again."],
  ["askme_not_loaded", "The Ask me switches have not loaded yet, so nothing was changed. Try again in a moment."],
  ["consent_required", "Nothing was changed. The confirmation text may have changed since this page loaded. Reload the page, read it again and choose Allow."],
  ["askme_consent_page_outdated", "Nothing was changed. This page shows an older consent text than the dashboard expects. Reload the page and read it again."],
  ["confirm_required", "Resuming needs the confirmation. Nothing was changed."],
  ["not_empty", "The health database already holds data, so a restore from here is not offered."],
  ["recovery_key_mismatch", "That recovery key does not open this backup set. Check it and try again."],
  ["set_invalid", "This backup set could not be checked. Choose another set."],
  ["not_allowed", "This action is not available right now."],
  ["restore_key_required", "The recovery key typed for this restore was no longer waiting, so nothing was started. Type the key again and start the restore."],
  ["keyin_unavailable", "The key could not be passed to the health worker, so nothing was started. Try again in a moment."],
  ["no_request", "This request for a new key has ended, so no key is waiting. Close this window and start again."],
  ["handoff_refused", "The new key could not be handed over safely, so it is not shown. Close this window and start again."],
  ["same_origin_required", "A key is shown only on this page opened from the dashboard address on this PC. Open the System page from the dashboard and try again."],
])
// Recovery key codes (CONT-09): answers to the page's requests and the codes of the
// recovery.issue and recovery.confirm runs, so both maps carry them.
const recoveryCodes = [
  ["current_key_required", "A recovery key is in use, so a new one is made only after you type the key in use now."],
  ["current_key_mismatch", "That is not the recovery key in use now, so no new key was made. Check it against what you wrote down and type it again."],
  ["confirm_mismatch", "That does not match the new key shown above. Check each group against what you wrote down and type it again."],
  ["recovery_key_format", "That is not a complete recovery key. Check it against what you wrote down and type it again."],
  ["recovery_key_check", "A check character does not match, so a character was probably typed wrongly. Check it against what you wrote down and type it again."],
  ["pending_missing", "No new key is waiting to be confirmed. Close this window and make a new key."],
  ["pending_expired", "The new key was not confirmed within 24 hours, so it was dropped. Close this window and make a new key."],
  // recovery.revoke rejects undecided recovery.issue and recovery.confirm commands (FIX-D).
  ["recovery_reset", "Cancelled because the recovery key was reset. Start again if you still need it."],
]
for (const [key, text] of recoveryCodes) {
  requestTexts.set(key, text)
  runCodeTexts.set(key, text)
}
const verifyTexts = new Map([
  ["ok", "Accepted by OpenRouter."],
  ["pending", "Checking with OpenRouter…"],
  ["invalid", "Not accepted by OpenRouter. Check the key and save it again."],
  ["no_credit", "Accepted, but the key has no credit left."],
  ["unreachable", "OpenRouter could not be reached to check it. It is checked again when it is next used."],
  ["rate_limited", "OpenRouter asked to wait before checking again."],
])

const jobNames = new Map([
  ["research.daily", "Daily research update"],
  ["research.resummarise", "Summarise papers again"],
  ["research.verify", "Check the research index"],
  ["research.model_fetch", "Download the search model"],
  ["research.prices", "Refresh model prices"],
  ["research.model_parity", "Search model parity check"],
  ["research.intervals", "Test interval search"],
  ["nutrition.food_library_build", "Build the food library"],
  ["qdrant.snapshot", "Search index snapshot"],
  ["platform.update_check", "Update check"],
  ["platform.selftest", "Self-test"],
  ["backup.scheduled", "Scheduled backup"],
  ["backup.manual", "Backup now"],
  ["backup.restore_drill", "Restore drill"],
  ["backup.offsite_copy", "Off-site copy"],
  ["receiver.rotate_token", "New upload token"],
  ["receiver.renew_certificate", "New receiver certificate"],
  ["restore.into_empty", "Restore from backup"],
  ["recovery.issue", "Make a recovery key"],
  ["recovery.confirm", "Confirm the recovery key"],
  ["migration.legacy_backup", "Back up the old profile"],
  ["migration.sqlite_import", "Copy the old data"],
  ["migration.verify", "Check the copied data"],
  ["askme.reindex", "Rebuild the Ask me index"],
])
const workerNames = new Map([
  ["research", ["Research worker", "Public research data, with internet access."]],
  ["health", ["Health worker", "Your own data, with no internet access."]],
])
// Kinds with their own controls elsewhere on the page. Their cards show status only.
const kindsWithoutRunButton = new Set(["restore.into_empty", "recovery.issue", "recovery.confirm", "migration.legacy_backup", "migration.sqlite_import", "migration.verify"])
const runStates = new Map([
  ["starting", "Starting"],
  ["running", "Running"],
  ["cancelling", "Stopping"],
  ["succeeded", "Finished"],
  ["partial", "Partly finished"],
  ["cancelled", "Cancelled"],
  ["failed_config", "Stopped: settings problem"],
  ["unavailable", "Did not run: a service was unavailable"],
  ["skipped_locked", "Skipped: another run held the lock"],
  ["failed_internal", "Stopped: unexpected problem"],
  ["interrupted", "Interrupted"],
])
const activeStates = new Set(["starting", "running", "cancelling"])
const triggers = new Map([
  ["schedule", "Scheduled"],
  ["catch_up", "Catch-up"],
  ["retry", "Retry"],
  ["run_now", "Run now"],
  ["init", "Set-up"],
])
const phases = new Map([
  ["fetch", "Fetching"],
  ["index", "Indexing"],
  ["embed", "Embedding"],
  ["summarise", "Summarising"],
  ["download", "Downloading"],
  ["verify", "Checking"],
  ["dump", "Copying the databases"],
  ["encrypt", "Encrypting"],
  ["restore", "Restoring"],
  ["compare", "Comparing"],
  ["copy", "Copying"],
  ["cleanup", "Tidying up"],
  // research.daily (research_jobs.DAILY_STEP and the interval step), SYSTEM-LIVE.
  ["run.start", "Starting"],
  ["sources.batch", "Reading sources"],
  ["sources.enrich", "Checking licences and open access"],
  ["sources.details", "Filling in authors and sponsors"],
  ["run.sources", "Sources read"],
  ["chunks.batch", "Splitting papers into chunks"],
  ["index.batch", "Vectorising chunks for search"],
  ["run.index", "Search index updated"],
  ["summaries.item", "Writing summaries"],
  ["run.summaries", "Summaries written"],
  ["intervals.start", "Searching for test intervals"],
  ["intervals.item_batch", "Searching for test intervals"],
  ["intervals.cap_reached", "Test interval search stopped at its spending cap"],
  ["intervals.done", "Test interval search finished"],
  ["run.done", "Finishing"],
  ["selftest.start", "Self-test starting"],
  ["selftest.tick", "Self-test running"],
])
const countNames = new Map([
  ["requests", "Requests"],
  ["fetched", "Fetched"],
  ["new_items", "New papers"],
  ["changed_items", "Changed papers"],
  ["retracted", "Retracted"],
  ["chunks_indexed", "Passages indexed"],
  ["summaries_written", "Summaries written"],
  ["summaries_rejected", "Summaries set aside"],
  ["sources_ok", "Sources read"],
  ["sources_failed", "Sources not read"],
  ["spend_microusd", "AI spend"],
  ["bytes", "Size"],
  ["files", "Files"],
  ["items", "Items"],
  ["rows", "Rows"],
  ["sets", "Backup sets"],
  ["files_total", "Files in all"],
  ["files_done", "Files done"],
  ["files_downloaded", "Files downloaded"],
  ["bytes_total", "Size in all"],
  ["bytes_done", "Downloaded so far"],
  ["windows_total", "Windows in all"],
  ["windows_done", "Windows done"],
  // research.daily, RESEARCH-LIVE and RESEARCH-BATCH (api/research/run_progress.py).
  ["known_items", "Papers already in the library"],
  ["retractions_flagged", "Retractions flagged"],
  ["chunks_written", "Text chunks written"],
  ["vectors_queue", "Chunks waiting for vectors"],
  ["vectors_upserted", "Chunks vectorised"],
  ["summaries_queue", "Papers waiting for a summary"],
  ["summaries_skipped_no_key", "Summaries skipped, no key"],
  ["failures", "Problems recorded"],
  ["capped", "Stopped at a run limit"],
  ["new_items_cap", "Most new papers this run"],
  ["vectorise_cap", "Most chunks to vectorise this run"],
  ["sources_skipped_cap", "Windows skipped at a run limit"],
  ["download_bytes", "Downloaded this run"],
  ["download_cap_bytes", "Download limit"],
  ["stage_seconds_sources", "Seconds downloading"],
  ["stage_seconds_chunks", "Seconds splitting into chunks"],
  ["stage_seconds_vectors", "Seconds vectorising"],
  ["stage_seconds_summaries", "Seconds writing summaries"],
  ["ms_per_new_item", "Milliseconds per new paper"],
  ["ms_per_vector", "Milliseconds per chunk vectorised"],
  ["ms_per_summary", "Milliseconds per summary"],
  ["enrich_done", "Papers checked for licence and open access"],
  ["enrich_total", "Papers to check for licence and open access"],
  ["enrich_cap", "Most papers each check covers this run"],
  ["details_backfilled", "Older papers given their authors or sponsor"],
  // RESEARCH-TIMEBOX: 1 when this run's time budget stopped the step; the rest continues next run.
  ["sources_time_budget", "Downloading paused: time budget"],
  ["chunks_time_budget", "Splitting into chunks paused: time budget"],
  ["vectors_time_budget", "Vectorising paused: time budget"],
  ["summaries_time_budget", "AI summaries paused: time budget"],
])
const paramNames = new Map([
  ["backfill_years", "Years to fill in"],
  ["mode", "Mode"],
  ["limit", "Most items"],
  ["max_new_items", "Most new papers this run"],
  ["max_vectorise", "Most text chunks to vectorise this run"],
  ["max_enrich", "Most papers each licence and open-access check covers this run"],
])
// Params that may be left blank, meaning no limit; a blank one is not sent (SYSTEM-LIVE).
const optionalParams = new Set(["max_new_items", "max_vectorise", "max_enrich"])
// A cap from the run's params beside the count it limits, on Running now: [param, count, label].
const capRows = [
  ["max_new_items", "new_items", "Papers this run"],
  ["max_vectorise", "vectors_upserted", "Chunks vectorised this run"],
]
const enumNames = new Map([
  ["backfill", "Fill in"],
  ["reextract", "Read again"],
  ["dry_run", "Trial run, nothing saved"],
  ["apply", "Apply"],
])
const logLevels = new Map([
  ["info", "Info"],
  ["warn", "Notice"],
  ["error", "Problem"],
])
const stepInfo = new Map([
  ["storage", ["Check storage", "Set-up checked the databases and the search index. A container cannot see whether the system drive is encrypted, so confirm it here."]],
  ["recovery_key", ["Recovery key", "One key, with the backup folder, brings everything back after a Docker reset. It is shown once, then you type it back in full to confirm you have it. Write it down and keep it away from this PC."]],
  ["receiver", ["Receiver (optional)", "The upload address, certificate and token for the iPad."]],
  ["openrouter_keys", ["OpenRouter keys", "The research job key and the Ask key. Each is checked with OpenRouter when saved."]],
  ["spend_caps", ["Spending caps", "Daily and monthly caps for research AI, and the daily cap for Ask AI and chat."]],
  ["model", ["Search model", "The search model downloads by itself and its files are checked. Then run the parity check, which costs about $0.001."]],
  ["first_run", ["First research run", "Choose how many past years to fill in, see the estimated AI spend, and start the first run."]],
  ["schedules", ["Schedules", "Research runs daily at 14:30 and backups at 13:00 unless you change them."]],
  ["backups", ["Backups", "Back up now, then run a restore drill."]],
])
const stepStates = new Map([
  ["todo", "To do"],
  ["done", "Done"],
  ["skipped", "Skipped"],
  ["failed", "Did not complete"],
])
const stepLinks = new Map([
  ["receiver", ["#receiver", "Go to Receiver"]],
  ["openrouter_keys", ["#keys", "Go to Keys and spend"]],
  ["spend_caps", ["#spend", "Go to Spend, on the Keys and spend tab"]],
  ["model", ["#jobs", "Go to Jobs"]],
  ["schedules", ["#jobs", "Go to Jobs"]],
  ["backups", ["#backups", "Go to Backups"]],
])
const keyInfo = new Map([
  ["openrouter-job", ["Research job key", "Used by the daily research job for paper summaries."]],
  ["openrouter-ask", ["Ask key", "Used by Ask AI and chat on the Research page."]],
  ["openrouter-lab", ["Lab cross-check key (optional)", "Used for the optional AI second reading of lab report pages."]],
  ["openrouter-askme", ["Ask me key (optional)", "Used by Ask me."]],
])
const spendFeatures = new Map([
  ["summaries", "Paper summaries"],
  ["ask", "Ask AI"],
  ["chat", "Chat"],
  ["askme", "Ask me"],
  ["lab_crosscheck", "Lab cross-check"],
  ["embeddings", "Search embeddings"],
  ["nutrition", "Nutrition"],
])
const severities = ["critical", "high", "medium", "low", "unknown"]
const severityNames = new Map([
  ["critical", "Critical"],
  ["high", "High"],
  ["medium", "Medium"],
  ["low", "Low"],
  ["unknown", "Severity not given"],
])
const migrationStores = new Map([
  ["apple", "Apple Health"],
  ["clinical", "Medical records"],
  ["profile", "Profile"],
  ["training", "Training"],
  ["medicines", "Medicines"],
  ["journal", "Journal"],
  ["planning", "Planning"],
  ["secrets", "Keys and certificates"],
])
// Design 9.2 phases A to F (revision 3 stores them as "a" to "f").
const migrationPhases = new Map([
  ["a", "A. Backup of the old profile"],
  ["b", "B. Private copy"],
  ["c", "C. Trial run"],
  ["d", "D. Copy"],
  ["e", "E. Check"],
  ["f", "F. Tidy up"],
])
const migrationStates = new Map([
  ["pending", "Waiting"],
  ["running", "In progress"],
  ["done", "Done"],
  ["failed", "Did not complete"],
  ["skipped", "Skipped"],
])
const dayNames = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
const dayLongNames = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

// ----- Local storage state (LOCAL_STORAGE.md 1.4, STORAGE-11) ------------------------------
// While the database cannot be used, data routes answer 503 with
// {"detail": "Local storage unavailable", "storage": <reason>}. Each allowlisted reason has its
// own calm message, built with textContent. A 503 without one of these reasons keeps the page's
// own handling: an unreadable SQLite row gives the same detail without `storage`.
// The same block is in every dashboard script that loads data (a unit test keeps them equal).
const storageDetail = "Local storage unavailable"
const storageMessages = {
  starting: ["The database is starting. Docker Desktop may still be loading."],
  schema_behind: [
    "The database needs an update before your data can be shown. Stop the Personal Health Dashboard and Receiver tasks, run this command in the project folder (it makes a backup first), then start them again. The steps are in the user guide, docs/USER_GUIDE.md, under \"Updating the database\".",
    "uv run --locked python -m src.api.localdb.migrate apply",
  ],
  key_mismatch: [
    "The database was set up with a different store key from the one in this profile, so the dashboard cannot read it. Check that the dashboard is using your usual profile folder. This command shows the storage details:",
    "uv run --locked python -m scripts.local_storage status",
  ],
  wrong_database: [
    "The dashboard is connected to a database that is not set up as your health store. This command shows which database it uses:",
    "uv run --locked python -m scripts.local_storage status",
  ],
  unavailable: [
    "This part of your data could not be opened. Restart the Personal Health Dashboard task. If it keeps happening, this command shows the storage details:",
    "uv run --locked python -m scripts.local_storage status",
  ],
}
const storageRetryNote = "This page tries again by itself and updates when the database is ready."
// Seconds before each automatic retry: 5, 10, 20, 40, then every 60. A Retry-After from the
// server is honoured when it asks for longer, up to 10 minutes.
const storageRetryFirst = 5
const storageRetryLongest = 60
const storageRetryAfterLongest = 600

// The storage reason of a response, or "" when it is not a local storage outage.
async function storageReason(response) {
  if (response?.status !== 503) return ""
  try {
    const body = await response.clone().json()
    const reason = body?.storage
    return body?.detail === storageDetail && typeof reason === "string" && Object.hasOwn(storageMessages, reason)
      ? reason : ""
  } catch {
    return ""
  }
}

// Seconds asked for by a Retry-After header (seconds or an HTTP date); 0 without one.
function retryAfterSeconds(response) {
  const value = response?.headers?.get("Retry-After")?.trim() ?? ""
  if (!value) return 0
  const seconds = /^[0-9]+$/.test(value) ? Number(value) : (Date.parse(value) - Date.now()) / 1000
  return Number.isFinite(seconds) ? Math.min(storageRetryAfterLongest, Math.max(0, seconds)) : 0
}

// One notice per page. `place` puts the empty live region into the page once, so later text is
// announced; `retry` reloads what could not be loaded. A hidden tab retries when shown again.
// While it shows, <html> carries the class storage-unavailable, which hides the page's own
// "Could not load" lines marked data-storage-line (health_ui.css); they return when it clears.
function storageNotice(place, retry) {
  const node = document.createElement("div")
  node.className = "storage-notice"
  node.setAttribute("role", "status")
  place(node)
  let reason = ""
  let attempt = 0
  let timer = 0
  let due = false

  function run() {
    timer = 0
    if (document.hidden) due = true
    else retry()
  }

  document.addEventListener("visibilitychange", () => {
    if (!due || document.hidden) return
    due = false
    retry()
  })

  // The text changes only when the reason does, so a retry that meets the same answer is quiet.
  function show(found) {
    if (found === reason) return
    reason = found
    const [text, command] = storageMessages[found]
    const lines = [text, command, storageRetryNote].filter(Boolean).map((line) => {
      const paragraph = document.createElement("p")
      if (line === command) {
        const code = document.createElement("code")
        code.textContent = line
        paragraph.append(code)
      } else {
        paragraph.textContent = line
      }
      return paragraph
    })
    node.replaceChildren(...lines)
    document.documentElement.classList.add("storage-unavailable")
  }

  return {
    get reason() {
      return reason
    },
    // Shows the message and schedules one retry for a storage 503. Returns the reason, or "".
    async report(response) {
      const found = await storageReason(response)
      if (!found) return ""
      show(found)
      if (!timer && !due) {
        const backOff = Math.min(storageRetryLongest, storageRetryFirst * 2 ** attempt)
        attempt = Math.min(attempt + 1, 6)
        timer = window.setTimeout(run, Math.max(backOff, retryAfterSeconds(response)) * 1000)
      }
      return found
    },
    // A successful answer from a data route: storage is back, so the message goes.
    recovered() {
      window.clearTimeout(timer)
      timer = 0
      due = false
      attempt = 0
      if (!reason) return
      reason = ""
      node.replaceChildren()
      document.documentElement.classList.remove("storage-unavailable")
    },
  }
}
// ----- End of local storage state ----------------------------------------------------------

// Below the page heading. A retry loads the page data again.
const storage = storageNotice((node) => document.querySelector("#health-content > .intro").after(node), () => {
  loadOverview()
  if (!secretsLoaded) loadSecrets()
})

// ----- Requests ------------------------------------------------------------------------------

async function request(path, options = {}) {
  let response
  try {
    // Paths are under /v1/system unless a full /v1/ path is given (the Ask me velocity route).
    response = await fetch(path.startsWith("/v1/") ? path : api + path, {
      mode: "same-origin",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(requestTimeout),
      ...options,
    })
  } catch {
    const error = new Error("Request did not complete")
    error.status = 0
    throw error
  }
  if (!response.ok) {
    const error = new Error("Request refused")
    error.status = response.status
    error.storage = await storage.report(response)
    try {
      const body = await response.json()
      // Ask me routes answer {"askme": <code>} (ASK_ME.md 8.1).
      const code = [body?.code, body?.askme, body?.detail].find((value) => typeof value === "string") ?? ""
      if (codePattern.test(code)) error.code = code
    } catch { /* The status is enough. */ }
    throw error
  }
  storage.recovered()
  if (response.status === 204) return null
  const text = await response.text()
  if (!text) return null
  return JSON.parse(text)
}

function jsonOptions(method, data) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }
}

// A fixed sentence for a refused or unanswered request. A storage outage is explained by the
// notice above, so its own line steps aside (data-storage-line).
function errorText(error, fallback = generalRequest) {
  if (error?.status === 0) return "The dashboard did not answer. Check that Docker Desktop is running, then try again."
  if (error?.code && requestTexts.has(error.code)) return requestTexts.get(error.code)
  if (error?.status === 429) return requestTexts.get("rate_limited")
  if (error?.status === 404) return "This is not available in this build."
  return fallback
}

function showError(node, error, fallback) {
  node.toggleAttribute("data-storage-line", Boolean(error?.storage))
  setText(node, error ? errorText(error, fallback) : "")
}

// ----- Small helpers -------------------------------------------------------------------------

function element(tag, className, text) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (text !== undefined) node.textContent = text
  return node
}

function setText(node, text) {
  if (node && node.textContent !== text) node.textContent = text
}

function isObject(value) {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function object(value) {
  return isObject(value) ? value : {}
}

function list(value) {
  return Array.isArray(value) ? value : []
}

function count(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : null
}

function code(value) {
  return typeof value === "string" && codePattern.test(value) ? value : ""
}

function missing(text) {
  return element("span", "sys-missing", text)
}

function button(text, key, className) {
  const node = element("button", className, text)
  node.type = "button"
  if (key) node.dataset.key = key
  return node
}

// A control is held while its request runs. It keeps keyboard focus (a disabled button would
// drop it to the page body) and ignores further presses until released.
function hold(control) {
  if (!control) return true
  if (control.getAttribute("aria-busy") === "true") return false
  control.setAttribute("aria-busy", "true")
  control.setAttribute("aria-disabled", "true")
  return true
}

function release(control) {
  if (!control) return
  control.removeAttribute("aria-busy")
  control.removeAttribute("aria-disabled")
}

// A node that can take focus now: connected, enabled and shown.
function usable(node) {
  return Boolean(node?.isConnected && !node.disabled && node.getClientRects().length > 0)
}

function announce(text) {
  setText(byId("announce"), text)
}

let announceTimer = 0
// Announces a sentence even if it repeats the last one, by clearing it first.
function announceFresh(text) {
  window.clearTimeout(announceTimer)
  setText(byId("announce"), "")
  announceTimer = window.setTimeout(() => announce(text), 60)
}

// A description list of [label, value] rows. A value is text or a node.
function facts(rows) {
  const dl = element("dl", "sys-facts")
  for (const [label, value] of rows) {
    const row = element("div")
    const dd = element("dd")
    if (value instanceof Node) dd.append(value)
    else dd.textContent = value
    row.append(element("dt", "", label), dd)
    dl.append(row)
  }
  return dl
}

// Codes become fixed sentences. An unknown code gets the general sentence with the code beside it.
function codeLine(value, texts, className = "sys-reason") {
  const item = element("li", className)
  const known = texts.get(value) ?? (value.startsWith("storage-error:") ? "The database reported a problem." : "")
  if (known) {
    item.textContent = known
  } else {
    item.append(general + " ")
    item.append(element("code", "", value))
  }
  return item
}

// One code as a sentence, with an optional lead-in.
function codeParagraph(value, texts, lead = "") {
  const line = element("p", "", lead)
  const known = texts.get(value) ?? (value.startsWith("storage-error:") ? "The database reported a problem." : "")
  if (known) {
    line.append(known)
  } else {
    line.append(general + " ")
    line.append(element("code", "", value))
  }
  return line
}

function codeList(values, texts) {
  const codes = list(values).map(code).filter(Boolean)
  if (!codes.length) return null
  const ul = element("ul", "sys-reasons")
  for (const value of codes) ul.append(codeLine(value, texts))
  return ul
}

function caution(text) {
  return element("p", "caution", text)
}

// ----- Formats -------------------------------------------------------------------------------

const browserZone = (() => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"
  } catch {
    return "UTC"
  }
})()
let zone = browserZone
let zoneFromServer = false
let dateTime = makeFormat({ dateStyle: "medium", timeStyle: "short" })
let dateOnly = makeFormat({ dateStyle: "medium" })
let clock = makeFormat({ timeStyle: "medium" })
const numberFormat = new Intl.NumberFormat()

function makeFormat(options) {
  return new Intl.DateTimeFormat(undefined, { ...options, timeZone: zone })
}

// Times are shown in the scheduler's time zone (PHI_TZ, design 4.4) when it is a valid name.
function useZone(value) {
  let next = browserZone
  let fromServer = false
  if (typeof value === "string" && value.length <= 64) {
    try {
      new Intl.DateTimeFormat(undefined, { timeZone: value })
      next = value
      fromServer = true
    } catch { /* Keep the browser's zone. */ }
  }
  if (next === zone && fromServer === zoneFromServer) return
  zone = next
  zoneFromServer = fromServer
  dateTime = makeFormat({ dateStyle: "medium", timeStyle: "short" })
  dateOnly = makeFormat({ dateStyle: "medium" })
  clock = makeFormat({ timeStyle: "medium" })
  signatures.clear()
}

function instant(value) {
  if (typeof value !== "string") return null
  const time = Date.parse(value)
  return Number.isFinite(time) ? time : null
}

function formatTime(value, format = dateTime) {
  const time = instant(value)
  return time === null ? "" : format.format(time)
}

function timeNode(value, format = dateTime) {
  const time = instant(value)
  if (time === null) return null
  const node = element("time", "", format.format(time))
  node.dateTime = new Date(time).toISOString()
  return node
}

function durationText(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return ""
  const whole = Math.round(seconds)
  if (whole < 60) return whole + " s"
  const minutes = Math.floor(whole / 60)
  if (minutes < 60) return minutes + " min" + (whole % 60 ? " " + (whole % 60) + " s" : "")
  return Math.floor(minutes / 60) + " h " + (minutes % 60) + " min"
}

function ageText(milliseconds) {
  const minutes = Math.max(0, Math.floor(milliseconds / 60000))
  if (minutes < 90) return minutes === 1 ? "1 minute" : minutes + " minutes"
  const hours = Math.floor(minutes / 60)
  if (hours < 48) return hours + " hours"
  return Math.floor(hours / 24) + " days"
}

const byteUnits = [["terabyte", 1e12], ["gigabyte", 1e9], ["megabyte", 1e6], ["kilobyte", 1e3]]
const byteFormats = new Map()
function formatBytes(value) {
  const bytes = count(value)
  if (bytes === null) return ""
  for (const [unit, size] of byteUnits) {
    if (bytes >= size) {
      if (!byteFormats.has(unit)) byteFormats.set(unit, new Intl.NumberFormat(undefined, { style: "unit", unit, maximumFractionDigits: 1 }))
      return byteFormats.get(unit).format(bytes / size)
    }
  }
  return numberFormat.format(bytes) + " bytes"
}

// Spend arrives as decimal strings (design 6), in US dollars, written "$" as on the Health
// stats and Research pages. Returns "" when the value is not a number.
function money(value) {
  const amount = typeof value === "string" && /^-?[0-9]{1,9}(\.[0-9]{1,8})?$/.test(value) ? Number(value) : typeof value === "number" ? value : NaN
  if (!Number.isFinite(amount) || amount < 0) return ""
  if (amount > 0 && amount < 0.01) return "less than $0.01"
  return "$" + amount.toFixed(2)
}

function countText(key, value) {
  if (key === "spend_microusd") return money(value / 1e6)
  if (key === "bytes" || key.endsWith("_bytes") || key.startsWith("bytes_")) return formatBytes(value)
  return numberFormat.format(value)
}

function countLabel(key) {
  return countNames.get(key) ?? key.replaceAll("_", " ").replace(/^./, (first) => first.toUpperCase())
}

// Integer counts with allowlisted-looking keys only; anything else is left out.
function countEntries(value) {
  return Object.entries(object(value)).filter(([key, number]) => namePattern.test(key) && count(number) !== null)
}

function jobName(kind) {
  return jobNames.get(kind) ?? kind
}

function scheduleText(schedule) {
  const time = typeof schedule.local_time === "string" ? schedule.local_time.slice(0, 5) : ""
  if (!/^[0-2][0-9]:[0-5][0-9]$/.test(time)) return "Schedule not readable"
  const mask = Number.isSafeInteger(schedule.weekdays) ? schedule.weekdays & 127 : 127
  let days
  if (mask === 127) days = "Every day"
  else if (mask === 31) days = "Monday to Friday"
  else if (mask === 96) days = "Saturday and Sunday"
  else days = dayNames.filter((_, index) => mask & (1 << index)).join(", ") || "No days"
  return days + " at " + time
}

// ----- State ---------------------------------------------------------------------------------

let overview = null
let secrets = null
let secretsLoaded = false
let overviewTimer = 0
let overviewLoading = false
let overviewQueued = false
let capsDirty = false
const signatures = new Map()
const serviceCards = new Map()
const jobCards = new Map()
const runViews = new Map()
const historyViews = new Map()
const keyCards = new Map()
// Commands sent from this page: "job:<kind>" or "service:<name>" -> {id, action, sentAt, refused}.
const sentCommands = new Map()
// Messages for set-up steps, by step name.
const stepMessages = new Map()
let opener = null

function serverNow() {
  return instant(overview?.generated_at) ?? Date.now()
}

function jobByKind(kind) {
  return list(overview?.jobs).find((job) => isObject(job) && job.kind === kind) ?? null
}

function section(id) {
  return byId(id)
}

// Rebuilds `container` with `build`, keeping keyboard focus on the control with the same
// data-key. If that control is gone, focus moves to `fallback` rather than to the page body.
function rebuild(container, build, fallback) {
  const active = document.activeElement
  const inside = active && active !== container && container.contains(active)
  const key = inside ? active.dataset?.key : ""
  const id = inside ? active.id : ""
  const home = inside ? active.dataset?.home : ""
  build()
  if (!inside) return
  // The same control by key, else the same element by id (a heading inside the content), else
  // the control's home heading when the control itself is gone.
  const candidates = [key && container.querySelector(`[data-key="${CSS.escape(key)}"]`), !key && id && byId(id), home && byId(home)]
  const next = candidates.find((node) => usable(node) && container.contains(node))
  if (next) {
    next.focus()
    return
  }
  if (container.contains(document.activeElement)) return
  const target = typeof fallback === "function" ? fallback() : fallback
  target?.focus()
}

function renderOnce(name, data, container, build, fallback) {
  const signature = JSON.stringify(data)
  if (signatures.get(name) === signature) return
  signatures.set(name, signature)
  rebuild(container, build, fallback)
}

// Keyed list: one <li> per item, rebuilt only when its signature changes, so focus, open
// disclosures and polled run views inside other items are left alone.
function renderKeyed(listNode, items, store, keyOf, signOf, build, fallback) {
  const seen = new Set()
  let previous = null
  for (const item of items) {
    const key = keyOf(item)
    seen.add(key)
    let entry = store.get(key)
    if (!entry) {
      entry = { node: element("li", "health-card sys-card"), signature: null }
      store.set(key, entry)
    }
    const signature = signOf(item)
    if (entry.signature !== signature) {
      entry.signature = signature
      const node = entry.node
      // Focus that loses its control stays in the same card, on its heading.
      rebuild(node, () => build(node, item), () => node.querySelector("h3[tabindex]") ?? fallback)
    }
    const expected = previous ? previous.nextSibling : listNode.firstChild
    if (entry.node !== expected) listNode.insertBefore(entry.node, expected)
    previous = entry.node
  }
  for (const [key, entry] of store) {
    if (seen.has(key)) continue
    const hadFocus = entry.node.contains(document.activeElement)
    entry.node.remove()
    store.delete(key)
    if (hadFocus) fallback?.focus()
  }
}

// ----- Overview ------------------------------------------------------------------------------

function scheduleOverview(delay) {
  window.clearTimeout(overviewTimer)
  overviewTimer = window.setTimeout(loadOverview, delay)
}

function busy() {
  if (!overview) return false
  for (const job of list(overview.jobs)) {
    if (isObject(job.active_run)) return true
    if (pendingCommand(job.last_command)) return true
  }
  for (const service of list(overview.services)) if (pendingCommand(service.last_command)) return true
  for (const sent of sentCommands.values()) if (!sent.refused && Date.now() - sent.sentAt < 120000 && !sent.settled) return true
  return false
}

function pendingCommand(command) {
  return isObject(command) && !command.outcome && !command.claimed_at
}

async function loadOverview() {
  if (overviewLoading) {
    overviewQueued = true
    return
  }
  window.clearTimeout(overviewTimer)
  if (document.hidden) return
  overviewLoading = true
  const first = overview === null
  try {
    const data = await request("/overview")
    if (!isObject(data)) throw Object.assign(new Error("Unreadable answer"), { status: 200 })
    overview = data
    overviewAt = Date.now()
    render()
    setText(byId("page-status"), "")
    showError(byId("page-error"), null)
    byId("page-retry").hidden = true
    setText(byId("refresh-note"), "Status as of " + formatTime(overview.generated_at, clock) + ".")
  } catch (error) {
    if (first) {
      setText(byId("page-status"), "")
      showError(byId("page-error"), error, "The system status could not be loaded. Try again in a moment.")
      byId("page-retry").hidden = false
    } else {
      const when = formatTime(overview.generated_at, clock)
      byId("page-error").toggleAttribute("data-storage-line", Boolean(error.storage))
      setText(byId("page-error"), "The status could not be refreshed. Showing the status from " + when + ". This page tries again by itself.")
    }
  } finally {
    overviewLoading = false
  }
  if (overviewQueued) {
    overviewQueued = false
    loadOverview()
    return
  }
  if (overview) scheduleOverview(busy() ? overviewBusyMs : overviewIdleMs)
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) return
  if (overview || byId("page-retry").hidden) loadOverview()
  for (const view of runViews.values()) if (!view.timer && !view.done) pollRun(view)
})

function render() {
  useZone(overview.time_zone)
  for (const id of ["overview", "services", "jobs", "backups", "storage", "keys", "spend", "askme", "sharing", "receiver", "updates"]) section(id).hidden = false
  const first = byId("sys-tabs-area").hidden
  byId("sys-tabs-area").hidden = false
  renderBanners()
  renderSetup()
  renderMigration()
  renderServices()
  renderJobs()
  renderRunning()
  renderBackups()
  renderStorage()
  renderSpend()
  renderSafeguards()
  loadAskmeSwitches()
  loadSharing()
  renderReceiver()
  renderUpdates()
  syncCapsForm()
  // An address that named an element before the page had drawn it is shown now.
  if (first) revealPending()
}

function renderBanners() {
  const revision = object(overview.revision)
  const restore = object(overview.restore)
  const warnings = list(overview.warnings).map(code).filter(Boolean)
  const replacedAt = instant(object(overview.recovery).replaced_at) === null ? null : overview.recovery.replaced_at
  const failing = failingJobs().length > 0
  const data = { agree: revision.agree, dirty: revision.dirty_build, restore, warnings, replacedAt, replacedMessage, zone, failing }
  renderOnce("banners", data, byId("banners"), () => {
    const nodes = []
    // Design 7.3: a restore that stopped leaves the health database closed until it is resumed.
    if (restore.state === "incomplete") {
      const box = element("div", "caution sys-banner")
      const title = element("p", "sys-banner-title", "Restore incomplete")
      const at = formatTime(restore.at)
      box.append(title, element("p", "", "The restore stopped" + (at ? " on " + at : "") + " before it finished. The health database stays closed until the restore is run again, which resumes it from where it stopped."))
      const reason = code(restore.code)
      if (reason) box.append(codeParagraph(reason, runCodeTexts, "Where it stopped: "))
      const link = element("a", "sys-jump-link", "Go to Backups to resume it")
      link.href = "#backups"
      link.dataset.key = "banner:restore"
      box.append(link)
      nodes.push(box)
    }
    if (replacedAt !== null) nodes.push(replacedBanner(replacedAt))
    if (revision.agree === false) nodes.push(linkedCaution(element("p", "", "The services are running different builds. Run the start command so that they all use the same build. The services list shows which build each one runs."), "#services", "Go to Services", "banner:builds"))
    if (revision.dirty_build === true) nodes.push(linkedCaution(element("p", "", reasonTexts.get("dirty_build")), "#updates", "Go to Updates", "banner:dirty"))
    // Page-wide warnings as codes, for example migration_scratch_not_empty (design 2.4, L4).
    for (const warning of warnings) {
      // Said already, in more detail: the restore banner above, the failing jobs below.
      if (warning === "restore_incomplete" && restore.state === "incomplete") continue
      if (warning === "job_failing" && failing) continue
      const box = codeParagraph(warning, reasonTexts)
      const link = warningLinks.get(warning)
      if (link) {
        nodes.push(linkedCaution(box, link[0], link[1], "banner:" + warning))
      } else {
        box.classList.add("caution")
        nodes.push(box)
      }
    }
    byId("banners").replaceChildren(...nodes)
  })
  renderOverview()
}

// The tab that says more about a page-wide code.
const warningLinks = new Map([
  ["job_failing", ["#jobs", "Go to Jobs"]],
  ["restore_incomplete", ["#backups", "Go to Backups"]],
  ["migration_scratch_not_empty", ["#migration", "Go to Data move"]],
])

// A link to the tab or element named by `href`; in-page links open its tab (see Tabs below).
function jumpLink(href, text, key) {
  const link = element("a", "sys-jump-link", text)
  link.href = href
  link.dataset.key = key
  return link
}

function linkedCaution(paragraph, href, text, key) {
  const box = element("div", "caution sys-banner")
  box.append(paragraph, jumpLink(href, text, key))
  return box
}

function failingJobs() {
  return list(overview?.jobs).filter((job) => isObject(job) && typeof job.kind === "string" && kindPattern.test(job.kind) && count(job.consecutive_failures) >= 3)
}

// ----- Overview tab --------------------------------------------------------------------------
// A short summary of the latest status, then each warning the other tabs show, in the same
// words, with a link to its tab. The banners above count as warnings too. Nothing here is new
// information: when a tab and this list disagree, the tab is right.

// Each alert has a category, fixed for the condition it reports, so its link keeps keyboard focus
// when the wording changes (an age, a count) and the list is drawn again.
function overviewAlerts() {
  const alerts = []
  const add = (category, text, href, label) => {
    if (!alerts.some((alert) => alert.text === text)) alerts.push({ category, text, href, label })
  }
  const now = serverNow()

  const steps = setupSteps()
  const finished = steps.filter((step) => step.state === "done" || step.state === "skipped").length
  if (object(overview.setup).complete !== true && steps.length && finished < steps.length) {
    add("setup", "Set-up is not finished: " + finished + " of " + steps.length + " steps are done or skipped.", "#setup", "Go to Set-up")
  }

  const attention = list(overview.services)
    .filter((service) => isObject(service) && serviceNames.has(service.name))
    .map((service) => [serviceNames.get(service.name), serviceState(service)])
    .filter(([, [, tone]]) => tone === "attention")
  if (attention.length) {
    add("services", "Services to check: " + attention.map(([name, [text]]) => name + " (" + text.charAt(0).toLowerCase() + text.slice(1) + ")").join(", ") + ".", "#services", "Go to Services")
  }

  const failing = failingJobs()
  if (failing.length) add("jobs-failing", "Three or more runs in a row did not finish: " + failing.map((job) => jobName(job.kind)).join(", ") + ".", "#jobs", "Go to Jobs")

  const backups = object(overview.backups)
  const newest = instant(backups.newest_at)
  const sets = count(backups.count)
  const old = newest !== null && Math.floor((now - newest) / 3600000) > backupAgeHours
  if (newest === null && sets === 0) add("backup-none", "No backup has been made yet.", "#backups", "Go to Backups")
  else if (old) add("backup-age", "The newest backup is " + ageText(now - newest) + " old.", "#backups", "Go to Backups")
  const backupFree = count(backups.free_bytes)
  const lowBackupDisk = backupFree !== null && backupFree < lowDiskBytes
  if (lowBackupDisk) add("backup-disk", "Less than 10 GB is free on the backup drive. Backups stop when there is not room for two more sets.", "#backups", "Go to Backups")
  if (backups.last_drill_state && backups.last_drill_state !== "succeeded" && instant(backups.last_drill_at) !== null) add("backup-drill", reasonTexts.get("drill_not_passed"), "#backups", "Go to Backups")
  // Every reason code the Backups tab lists, in its words or the general sentence with the code.
  // The age and disk codes are left out only when the line above already says the same.
  for (const value of list(backups.reason_codes).map(code)) {
    if (!value || (value === "backup_stale" && old) || (value === "disk_low" && lowBackupDisk)) continue
    const known = reasonTexts.get(value) ?? (value.startsWith("storage-error:") ? "The database reported a problem." : "")
    add("backup-code:" + value, known || general + " (" + value + ")", "#backups", "Go to Backups")
  }
  const recovery = recoveryState()
  if (recovery.pending === true) add("recovery-pending", "A new recovery key is pending until confirmed. A pending key is dropped after 24 hours.", "#recovery-card-title", "Go to the recovery key under Backups")

  const dockerFree = count(object(overview.storage).docker_free_bytes)
  if (dockerFree !== null && dockerFree < lowDiskBytes) add("storage-disk", "Less than 10 GB is free on the Docker disk. Free some space in Docker Desktop or on the system drive.", "#storage", "Go to Storage")

  const receiver = object(overview.receiver)
  const expires = instant(receiver.certificate_expires_at)
  const daysLeft = expires === null ? null : Math.floor((expires - now) / 86400000)
  if (daysLeft !== null && daysLeft < 0) add("receiver-cert", reasonTexts.get("cert_expired"), "#receiver", "Go to Receiver")
  else if (daysLeft !== null && daysLeft <= certificateDays) add("receiver-cert", reasonTexts.get("cert_expiring"), "#receiver", "Go to Receiver")
  if (receiver.uploads_paused === true) add("receiver-paused", reasonTexts.get("uploads_paused"), "#receiver", "Go to Receiver")

  if (keyChanges.size) add("keys-changed", keyChanges.size === 1 ? "An OpenRouter key changed since this page last showed it." : keyChanges.size + " OpenRouter keys changed since this page last showed them.", "#keys", "Go to Keys and spend")
  const askme = object(object(overview.spend).askme)
  const spent = money(askme.last_hour_usd)
  if (askme.alert_last_hour === true && spent) add("askme-alert", "Ask me has used " + spent + " in the last hour, above the alert level.", "#velocity-title", "Go to Ask me sending limits, on the Keys and spend tab")

  const updates = object(overview.updates)
  if (updates.check_state === "failed") add("update-check", "The last update check did not complete.", "#updates", "Go to Updates")
  const advisories = list(updates.findings).filter((item) => isObject(item) && item.kind === "advisory" && typeof item.component === "string" && componentPattern.test(item.component))
  if (advisories.some((item) => item.severity === "critical" || item.severity === "high")) add("update-advisories", "There are critical or high severity advisories. The lead aims to prepare an update within 7 days of these.", "#updates", "Go to Updates")
  return alerts
}

function renderOverview() {
  if (!overview) return
  const alerts = overviewAlerts()
  // Banners that are warnings; a notice such as "Recovery key replaced" is information only.
  const banners = byId("banners").querySelectorAll(":scope > :not([data-notice])").length
  const revision = object(overview.revision)
  const services = list(overview.services).filter((service) => isObject(service) && serviceNames.has(service.name)).map((service) => serviceState(service)[1])
  const jobs = list(overview.jobs).filter((job) => isObject(job) && typeof job.kind === "string" && kindPattern.test(job.kind))
  const steps = setupSteps()
  const data = {
    alerts,
    banners,
    running: typeof revision.running === "string" && revisionPattern.test(revision.running) ? revision.running.slice(0, 12) : "",
    services,
    jobs: jobs.length ? jobs.filter((job) => isObject(job.active_run)).length : null,
    newest: object(overview.backups).newest_at ?? null,
    sets: count(object(overview.backups).count),
    // The hour, and the newest backup's age as shown, so the summary is not redrawn every minute.
    now: Math.floor(serverNow() / 3600000),
    age: instant(object(overview.backups).newest_at) === null ? "" : ageText(serverNow() - instant(overview.backups.newest_at)),
    sharing: sharingRead ? (sharing ? sharing.state : "unread") : "loading",
    setup: [object(overview.setup).complete === true, steps.length, steps.filter((step) => step.state === "done" || step.state === "skipped").length],
    zone,
  }
  renderOnce("overview", data, byId("overview-body"), () => {
    const parts = []
    if (alerts.length) {
      const ul = element("ul", "sys-alerts")
      for (const alert of alerts) {
        const li = element("li")
        li.append(linkedCaution(element("p", "", alert.text), alert.href, alert.label, "overview:" + alert.href + ":" + alert.category))
        ul.append(li)
      }
      parts.push(ul)
    } else if (!banners) {
      parts.push(element("p", "sys-empty", "No warnings in the latest status."))
    }
    const rows = []
    rows.push(["Running build", data.running ? element("code", "", data.running) : missing("Not reported")])
    const ok = services.filter((tone) => tone === "ok").length
    const attention = services.filter((tone) => tone === "attention").length
    const silent = services.length - ok - attention
    const serviceParts = [
      ok && ok + " running or finished",
      attention && attention + (attention === 1 ? " needs attention" : " need attention"),
      silent && silent + " not reporting",
    ].filter(Boolean)
    rows.push(["Services", services.length ? serviceParts.join(", ") : missing("None reported yet")])
    rows.push(["Jobs running now", data.jobs === null ? missing("None listed yet") : data.jobs === 0 ? "None" : numberFormat.format(data.jobs)])
    const newest = instant(data.newest)
    if (newest !== null) {
      const value = element("span")
      value.append(timeNode(data.newest), " (" + data.age + " ago)")
      rows.push(["Newest backup", value])
    } else {
      rows.push(["Newest backup", missing(data.sets === 0 ? "None yet" : "Not reported")])
    }
    const [complete, stepCount, finished] = data.setup
    rows.push(["Set-up", complete || (stepCount && finished === stepCount) ? "Finished" : stepCount ? finished + " of " + stepCount + " steps done or skipped" : missing("Not reported")])
    const sharingText = new Map([["on", "On"], ["stopped", "Stopped"]]).get(data.sharing)
    rows.push(["Sharing with AI", sharingText ?? missing(data.sharing === "loading" ? "Loading" : "Not known")])
    const card = element("div", "health-card sys-card")
    card.append(element("h3", "", "Summary"), facts(rows))
    parts.push(card)
    byId("overview-body").replaceChildren(...parts)
  }, byId("overview-title"))
  showTabCount(alerts.length + banners)
}

// The number of warnings on the Overview tab, so they are seen from any tab.
function showTabCount(total) {
  const box = byId("tab-overview-count")
  const text = total > 0 ? String(total) : ""
  if (box.dataset.count === text) return
  box.dataset.count = text
  box.hidden = !text
  const number = element("span", "", text)
  number.setAttribute("aria-hidden", "true")
  box.replaceChildren(...(text ? [number, element("span", "visually-hidden", total === 1 ? ", 1 warning" : ", " + total + " warnings")] : []))
}

// ----- Research pipeline picture (PIPELINE-VIEW) -----
// A decorative picture of the daily research update: the public sources on the left, then each
// step to "Ready to search", with packets flowing into the step being worked on. It is
// aria-hidden: the counts in text beside it stay what a screen reader reads. CSS animations of
// transform and opacity only, none with prefers-reduced-motion, paused while the page is hidden.
// The same block is in system_ui.js and research_ui.js; tests/unit/test_research_pipeline_ui.py
// keeps the two equal. Glyphs are simple line drawings made for this page, not logos.
const researchPipeline = (() => {
  const svgNS = "http://www.w3.org/2000/svg"
  const numbers = new Intl.NumberFormat()
  const glyphs = {
    pubmed: [["path", "M12 6.5C10 5 7 4.6 4 5v13c3-.4 6 0 8 1.5 2-1.5 5-1.9 8-1.5V5c-3-.4-6 0-8 1.5Z"], ["path", "M12 6.5V19"]],
    europepmc: [["circle", "12 12 8"], ["path", "M4 12h16"], ["path", "M12 4c2.4 2.2 3.5 5 3.5 8s-1.1 5.8-3.5 8c-2.4-2.2-3.5-5-3.5-8s1.1-5.8 3.5-8Z"]],
    ctgov: [["path", "M8 5H6.5A1.5 1.5 0 0 0 5 6.5v13A1.5 1.5 0 0 0 6.5 21h11a1.5 1.5 0 0 0 1.5-1.5v-13A1.5 1.5 0 0 0 17.5 5H16"], ["path", "M9 3.5h6V6H9Z"], ["path", "M8.5 13.5l2.5 2.5 4.5-5"]],
    rxiv: [["path", "M9.5 3.5h5M10.5 3.5V9l-5 9.2A1.9 1.9 0 0 0 7.2 21h9.6a1.9 1.9 0 0 0 1.7-2.8L13.5 9V3.5"], ["path", "M7.8 15h8.4"]],
    crossref: [["path", "M10.5 13.5a3.5 3.5 0 0 1 0-5l2-2a3.5 3.5 0 0 1 5 5l-1.2 1.2"], ["path", "M13.5 10.5a3.5 3.5 0 0 1 0 5l-2 2a3.5 3.5 0 0 1-5-5l1.2-1.2"]],
    openalex: [["path", "M6.5 7l5.5 5.5M17.5 6.5 12 12.5M12 12.5l-5 5M12 12.5l5.5 4.5"], ["circle", "6.5 7 2"], ["circle", "17.5 6.5 2"], ["circle", "12 12.5 2.2"], ["circle", "7 17.5 2"], ["circle", "17.5 17 2"]],
    download: [["path", "M12 4v10.5"], ["path", "M7.5 10 12 14.5 16.5 10"], ["path", "M5 19.5h14"]],
    chunks: [["path", "M5 4.5h14v4H5Z"], ["path", "M5 10.5h6v4H5ZM13 10.5h6v4h-6Z"], ["path", "M5 16.5h3.5v3H5ZM10.25 16.5h3.5v3h-3.5ZM15.5 16.5H19v3h-3.5Z"]],
    vectors: [["path", "M12 3.5l7.5 4.2v8.6L12 20.5l-7.5-4.2V7.7Z"], ["path", "M12 12l7.5-4.3M12 12v8.5M12 12 4.5 7.7"]],
    summaries: [["path", "M5 7h6M5 11h5M5 15h9M5 19h11"], ["path", "M17 3.5l1.1 2.6 2.6 1.1-2.6 1.1L17 10.9l-1.1-2.6-2.6-1.1 2.6-1.1Z"]],
    ready: [["circle", "10.5 10.5 6.5"], ["path", "M15.3 15.3 20 20"], ["path", "M7.8 10.6l2 2 3.6-3.6"]],
    check: [["path", "M5.5 12.5l4 4 9-9"]],
  }
  const sources = [["pubmed", "PubMed"], ["europepmc", "Europe PMC"], ["ctgov", "ClinicalTrials.gov"],
    ["rxiv", "medRxiv and bioRxiv"], ["crossref", "Crossref"], ["openalex", "OpenAlex"]]
  // The sources asked again in the "enrich" stage (licence, open access and updates;
  // api.research.run_progress RESEARCH-BATCH-2): only these flow then.
  const enrichers = new Set(["europepmc", "ctgov", "crossref", "openalex"])
  // count: the number shown; done/total: a part-of meter; rate: ms per item; pace: the count
  // whose rise speeds up the packets flowing into the step; paused: 1 when the run's time budget
  // stopped the step with work left (RESEARCH-TIMEBOX), which waits for the next run.
  const steps = [
    { key: "download", title: "Download", count: "new_items", units: ["new paper", "new papers"], rate: "ms_per_new_item", per: "paper", done: "windows_done", total: "windows_total", of: "source windows", extra: "enrich_done", pace: "fetched", paused: "sources_time_budget" },
    { key: "chunks", title: "Split into chunks", count: "chunks_written", units: ["chunk", "chunks"], pace: "chunks_written", paused: "chunks_time_budget" },
    { key: "vectors", title: "Vectorise", note: "Qdrant", count: "vectors_upserted", units: ["vector", "vectors"], rate: "ms_per_vector", per: "vector", done: "vectors_upserted", total: "vectors_queue", cap: "vectorise_cap", of: "in the queue", pace: "vectors_upserted", paused: "vectors_time_budget" },
    { key: "summaries", title: "AI summaries", count: "summaries_written", units: ["summary", "summaries"], rate: "ms_per_summary", per: "summary", done: "summaries_written", total: "summaries_queue", of: "in the queue", pace: "summaries_written", paused: "summaries_time_budget" },
    { key: "ready", title: "Ready to search" },
  ]
  const countKeys = ["fetched", "new_items", "chunks_written", "vectors_upserted", "vectors_queue", "vectorise_cap", "summaries_written", "summaries_queue", "windows_done", "windows_total", "enrich_done", "enrich_total", "ms_per_new_item", "ms_per_vector", "ms_per_summary", "sources_time_budget", "chunks_time_budget", "vectors_time_budget", "summaries_time_budget"]
  // The step each run stage feeds (api.research.run_progress.STAGES); "starting" feeds none yet.
  const stageSteps = { starting: -1, sources: 0, enrich: 0, details: 0, chunks: 1, vectors: 2, summaries: 3, intervals: 4, finishing: 4 }
  // research.daily progress codes and the stage after each (run_progress._STAGE_OF), and the
  // stage after each number of finished platform steps (research_jobs.DAILY_STEP).
  const phaseStages = { "run.start": "sources", "sources.batch": "sources", "sources.enrich": "enrich", "sources.details": "details", "run.sources": "chunks", "chunks.batch": "chunks", "index.batch": "vectors", "run.index": "summaries", "summaries.item": "summaries", "run.summaries": "intervals", "run.done": "finishing" }
  const finishedStages = ["sources", "chunks", "summaries", "intervals", "finishing"]
  // Seconds a packet takes along a connector: counts not rising for a while, then faster rises.
  const paces = [3.6, 2.4, 1.6, 1]
  const paceSamples = new Map()

  document.addEventListener("visibilitychange", () => document.documentElement.toggleAttribute("data-rp-paused", document.hidden))

  function rpCount(value) {
    return Number.isSafeInteger(value) && value >= 0 ? value : null
  }

  function rpNode(tag, className, text) {
    const node = document.createElement(tag)
    if (className) node.className = className
    if (text !== undefined) node.textContent = text
    return node
  }

  function rpGlyph(name, className) {
    const svg = document.createElementNS(svgNS, "svg")
    svg.setAttribute("viewBox", "0 0 24 24")
    svg.setAttribute("class", className)
    svg.setAttribute("focusable", "false")
    for (const [tag, value] of glyphs[name]) {
      const shape = document.createElementNS(svgNS, tag)
      if (tag === "circle") {
        const [cx, cy, r] = value.split(" ")
        shape.setAttribute("cx", cx)
        shape.setAttribute("cy", cy)
        shape.setAttribute("r", r)
      } else {
        shape.setAttribute("d", value)
      }
      svg.append(shape)
    }
    return svg
  }

  function rpSeconds(ms) {
    const value = rpCount(ms)
    if (value === null) return ""
    const seconds = value / 1000
    if (seconds < 0.01) return "under 0.01 s"
    const digits = seconds < 1 ? 2 : seconds < 10 ? 1 : 0
    return (digits ? seconds.toFixed(digits) : numbers.format(Math.round(seconds))) + " s"
  }

  // The counts the picture uses, whole numbers only; anything else is left out.
  function pick(counts) {
    const found = {}
    const values = typeof counts === "object" && counts !== null ? counts : {}
    for (const key of countKeys) if (rpCount(values[key]) !== null) found[key] = values[key]
    return found
  }

  // The run stage from a research.daily progress code, else from the steps finished so far.
  function stageOf(phase, finished) {
    if (typeof phase === "string" && phase.startsWith("intervals.")) return "intervals"
    if (Object.hasOwn(phaseStages, phase)) return phaseStages[phase]
    const done = rpCount(finished)
    return done === null ? null : finishedStages[Math.min(done, finishedStages.length - 1)]
  }

  // 0 to 3 from how fast `value` rose since the last different value seen under `key`.
  function rpPace(key, value) {
    if (value === null) return 1
    const now = Date.now()
    const seen = paceSamples.get(key)
    if (!seen || value < seen.value) {
      if (paceSamples.size > 32) paceSamples.clear()
      paceSamples.set(key, { value, at: now, level: 1 })
      return 1
    }
    if (value === seen.value) {
      if (now - seen.at > 20000) seen.level = 0
      return seen.level
    }
    const rate = (value - seen.value) / Math.max(0.5, (now - seen.at) / 1000)
    const level = rate >= 20 ? 3 : rate >= 2 ? 2 : 1
    paceSamples.set(key, { value, at: now, level })
    return level
  }

  function rpLink(state, packets, className) {
    const link = rpNode("div", className)
    link.dataset.state = state
    link.append(rpNode("span", "rp-track"))
    if (state === "flow") for (let index = 0; index < packets; index += 1) link.append(rpNode("span", "rp-packet"))
    return link
  }

  function rpStep(step, state, values, live) {
    const node = rpNode("div", "rp-step")
    node.dataset.step = step.key
    node.dataset.state = state
    const icon = rpNode("span", "rp-icon")
    icon.append(rpGlyph(step.key, "rp-svg"))
    node.append(icon)
    if (state === "done") {
      const badge = rpNode("span", "rp-check")
      badge.append(rpGlyph("check", "rp-svg"))
      node.append(badge)
    } else if (state === "active") {
      node.append(rpNode("span", "rp-now", "Now"))
    }
    const title = rpNode("span", "rp-title", step.title)
    if (step.note) title.append(" ", rpNode("span", "rp-note", step.note))
    node.append(title)
    const value = rpCount(values[step.count])
    const amount = rpNode("span", "rp-amount")
    if (value === null) {
      amount.classList.add("rp-missing")
      amount.textContent = live ? "Not reported yet" : "Not recorded"
    } else {
      amount.append(rpNode("span", "rp-number", numbers.format(value)), " ", rpNode("span", "rp-unit", step.units[value === 1 ? 0 : 1]))
    }
    node.append(amount)
    const done = rpCount(values[step.done])
    let total = rpCount(values[step.total])
    const cap = rpCount(values[step.cap])
    if (total !== null && cap) total = Math.min(total, cap)
    if (done !== null && total && done <= total) {
      node.append(rpNode("span", "rp-sub", numbers.format(done) + " of " + numbers.format(total) + " " + step.of))
      const meter = rpNode("span", "rp-meter")
      const fill = rpNode("span", "rp-fill")
      fill.style.setProperty("--rp-fill", String(done / total))
      meter.append(fill)
      node.append(meter)
    }
    const checked = rpCount(values[step.extra])
    const toCheck = rpCount(values[step.extra && step.extra.replace("_done", "_total")])
    if (checked !== null && toCheck && checked <= toCheck) {
      node.append(rpNode("span", "rp-sub", numbers.format(checked) + " of " + numbers.format(toCheck) + " checked for licence and open access"))
    }
    const seconds = rpSeconds(values[step.rate])
    if (seconds) node.append(rpNode("span", "rp-rate", seconds + " per " + step.per))
    if (step.paused && values[step.paused] === 1) node.append(rpNode("span", "rp-sub", "Paused: time budget"))
    return node
  }

  function rpReady(state, stage, outcome, ready) {
    const node = rpNode("div", "rp-step rp-ready")
    node.dataset.step = "ready"
    node.dataset.state = state
    const icon = rpNode("span", "rp-icon")
    icon.append(rpGlyph("ready", "rp-svg"))
    node.append(icon)
    if (state === "done") {
      const badge = rpNode("span", "rp-check")
      badge.append(rpGlyph("check", "rp-svg"))
      node.append(badge)
    } else if (state === "active") {
      node.append(rpNode("span", "rp-now", "Now"))
    }
    node.append(rpNode("span", "rp-title", "Ready to search"))
    const words = outcome === "done" ? "Ready" : outcome === "partial" ? "Partly finished" : outcome === "stopped" ? "Did not finish"
      : outcome ? "Not recorded" : stage === "intervals" ? "Searchable now" : stage === "finishing" ? "Finishing" : "Waiting"
    const amount = rpNode("span", "rp-amount rp-words", words)
    if (outcome === "partial" || outcome === "stopped") amount.classList.add("rp-attention")
    node.append(amount)
    if (stage === "intervals") node.append(rpNode("span", "rp-sub", "Looking for test intervals (AI)"))
    const count = rpCount(ready)
    if (outcome === "done" && count !== null) node.append(rpNode("span", "rp-sub", numbers.format(count) + (count === 1 ? " paper" : " papers") + " searchable"))
    return node
  }

  // state: {live: true, stage, counts, key} while a run goes on, or {live: false, outcome:
  // "done" | "partial" | "stopped" | "unknown", counts, ready} for the last finished run.
  function build(state) {
    const live = state.live === true
    const values = pick(state.counts)
    const at = live ? (stageSteps[state.stage] ?? -1) : null
    const outcome = live ? null : ["done", "partial", "stopped"].includes(state.outcome) ? state.outcome : "unknown"
    const root = rpNode("div", "rp")
    root.setAttribute("aria-hidden", "true")
    root.dataset.mode = live ? "live" : "last"
    if (live && state.stage) root.dataset.stage = state.stage
    const flowing = live && at >= 0 ? steps[at] : null
    const enriching = live && state.stage === "enrich"
    const paceKey = enriching ? "enrich_done" : flowing?.pace
    const level = flowing ? rpPace(String(state.key) + ":" + (enriching ? "enrich" : flowing.key), rpCount(values[paceKey])) : 1
    root.style.setProperty("--rp-dur", paces[level] + "s")
    // A negative delay from the page clock keeps the packets where they were when the block is
    // drawn again with new counts.
    root.style.setProperty("--rp-t", (-performance.now() / 1000).toFixed(3) + "s")

    const head = rpNode("div", "rp-head")
    const pill = rpNode("span", "rp-pill")
    pill.append(rpNode("span", "rp-dot"), live ? "Live" : "Last finished run")
    head.append(rpNode("span", "rp-heading", "Research pipeline"), pill)
    const scene = rpNode("div", "rp-scene")
    const plane = rpNode("div", "rp-plane")
    const linkState = (index) => live ? (index === at ? "flow" : index < at ? "done" : "wait") : outcome === "done" ? "done" : "idle"
    const stepState = (index) => live ? (index === at ? "active" : index < at ? "done" : "wait") : outcome === "done" ? "done" : "idle"

    const tiles = rpNode("div", "rp-sources")
    tiles.dataset.state = linkState(0) === "flow" ? "active" : linkState(0)
    for (const [key, name] of sources) {
      const tile = rpNode("div", "rp-tile")
      tile.dataset.source = key
      const tileLink = enriching && !enrichers.has(key) ? "done" : linkState(0)
      tile.dataset.state = tileLink === "flow" ? "active" : tileLink
      const chip = rpNode("span", "rp-chip")
      chip.append(rpGlyph(key, "rp-svg"))
      const label = rpNode("span", "rp-name")
      // "ClinicalTrials.gov" may wrap before its dot, never inside a word.
      const dot = name.lastIndexOf(".")
      if (dot > 0) label.append(name.slice(0, dot), document.createElement("wbr"), name.slice(dot))
      else label.textContent = name
      tile.append(chip, label, rpLink(tileLink, 1, "rp-stub"))
      tiles.append(tile)
    }
    plane.append(tiles)
    steps.forEach((step, index) => {
      plane.append(rpLink(linkState(index), 3, "rp-link"))
      plane.append(step.key === "ready"
        ? rpReady(stepState(index), live ? state.stage : null, outcome, state.ready)
        : rpStep(step, stepState(index), values, live))
    })
    scene.append(plane)
    root.append(head, scene)
    return root
  }

  // The same counts in one sentence, for a place with no counts in text beside the picture.
  function summary(state) {
    const values = pick(state.counts)
    return steps.filter((step) => step.count).map((step) => {
      const value = rpCount(values[step.count])
      const paused = step.paused && values[step.paused] === 1 ? ", paused: time budget" : ""
      return step.title + ": " + (value === null ? "not recorded" : numbers.format(value) + " " + step.units[value === 1 ? 0 : 1]) + paused
    }).join(". ") + "."
  }

  return { build, pick, stageOf, summary }
})()
// ----- End of the research pipeline picture -----

// ----- Running now (SYSTEM-LIVE) ---------------------------------------------------------------
// One block per running job, at the top of Overview and inside the job's card on Jobs: the step,
// what it is doing, live counts, the time so far and an estimated finish. The overview is read
// every 4 s while a job runs and each run's progress every 2 s (pollRun), only while the page is
// shown. The estimate, in order of preference:
//   (a) progress with a done/total pair (bytes_done and bytes_total, windows_, files_ and so on):
//       the rate this page has seen within the current step, or since the start in a first or
//       only step, gives the rest of this step; the steps after it take the average time of the
//       steps before it (or this step's own time when it is the first);
//   (b) the median time of the last succeeded runs of the kind (median_seconds), less the time
//       so far;
//   (c) not known: the first run, or no earlier run finished.
// It is always called an estimate, and once it has passed the page says so rather than showing
// a time in the past.

// The counts shown for a kind, in this order, with these labels. Other kinds show their own.
const liveCounts = new Map([
  ["research.daily", [
    ["requests", "Requests"],
    ["fetched", "Downloaded"],
    ["new_items", "New papers"],
    ["chunks_written", "Chunks"],
    ["vectors_upserted", "Vectorised"],
    ["summaries_written", "Summaries"],
    ["sources_ok", "Sources OK"],
    ["sources_failed", "Sources failed"],
  ]],
])
// What each step of a kind does, for a phase the page has no words for.
const stepNames = new Map([
  ["research.daily", ["Reading sources", "Building the search index", "Writing summaries", "Searching for test intervals"]],
])
// Done/total pairs, most telling first; any other `<name>_done` with `<name>_total` comes after.
const pairOrder = ["bytes", "windows", "files"]
// Least time and least progress seen before a rate from this page's own samples is used.
const rateMinMs = 10000
// When the overview arrived, by this browser's clock, so time so far keeps moving between reads.
let overviewAt = 0
// Per run id: the first and latest done value this page saw for the current step and pair.
const rateSamples = new Map()

function liveNow() {
  return serverNow() + (overview && overviewAt ? Math.max(0, Date.now() - overviewAt) : 0)
}

function progressPair(counts) {
  const values = new Map(countEntries(counts))
  const bases = [...values.keys()]
    .filter((key) => key.endsWith("_done"))
    .map((key) => key.slice(0, -5))
    .filter((base) => values.get(base + "_total") > 0)
    .sort((a, b) => (pairOrder.includes(a) ? pairOrder.indexOf(a) : pairOrder.length) - (pairOrder.includes(b) ? pairOrder.indexOf(b) : pairOrder.length) || a.localeCompare(b))
  if (!bases.length) return null
  const total = values.get(bases[0] + "_total")
  return { base: bases[0], done: Math.min(values.get(bases[0] + "_done"), total), total }
}

// The step being worked on, 1-based: progress `step` counts the steps already finished.
function currentStep(progress) {
  const step = count(progress.step)
  const steps = count(progress.steps)
  if (step === null || !steps) return null
  return { number: Math.min(step + 1, steps), finished: Math.min(step, steps), steps }
}

function noteProgress(run) {
  if (!isObject(run) || !Number.isSafeInteger(run.id)) return
  const progress = object(run.progress)
  const pair = progressPair(progress.counts)
  if (!pair) {
    rateSamples.delete(run.id)
    return
  }
  const step = count(progress.step)
  const now = Date.now()
  const seen = rateSamples.get(run.id)
  if (!seen || seen.base !== pair.base || seen.step !== step || pair.done < seen.lastDone) {
    rateSamples.set(run.id, { base: pair.base, step, at: now, done: pair.done, lastAt: now, lastDone: pair.done })
  } else if (pair.done !== seen.lastDone) {
    seen.lastAt = now
    seen.lastDone = pair.done
  }
}

// {method: "progress" | "median" | "first" | "unknown", seconds?, runs?}; seconds are what is left.
function finishEstimate(job, run) {
  const started = instant(run.started_at)
  const elapsed = started === null ? null : Math.max(0, (liveNow() - started) / 1000)
  const progress = object(run.progress)
  const pair = progressPair(progress.counts)
  const step = currentStep(progress)
  if (pair && elapsed !== null) {
    const seen = rateSamples.get(run.id)
    let rate = 0
    if (seen && seen.base === pair.base && seen.lastAt - seen.at >= rateMinMs && seen.lastDone > seen.done) {
      rate = (seen.lastDone - seen.done) / ((seen.lastAt - seen.at) / 1000)
    } else if ((!step || step.finished === 0) && pair.done > 0 && elapsed > 0) {
      // The first (or only) step began with the run, so the rate since the start is this step's.
      rate = pair.done / elapsed
    }
    if (rate > 0) {
      let seconds = (pair.total - pair.done) / rate
      if (step && step.finished < step.steps) {
        const inStep = pair.done / rate
        const perStep = step.finished > 0 ? Math.max(0, elapsed - inStep) / step.finished : pair.total / rate
        seconds += (step.steps - step.finished - 1) * perStep
      }
      return { method: "progress", seconds }
    }
  }
  const median = count(job?.median_seconds)
  const runs = count(job?.median_runs)
  if (median !== null && runs && elapsed !== null) return { method: "median", seconds: median - elapsed, runs }
  if (!runs && !isObject(job?.last_run)) return { method: "first" }
  return { method: "unknown" }
}

function spanText(seconds) {
  if (seconds < 60) return "less than a minute"
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return minutes === 1 ? "1 minute" : minutes + " minutes"
  return Math.floor(minutes / 60) + " h " + (minutes % 60) + " min"
}

// [value, note] for the Estimated finish row.
function estimateTexts(estimate) {
  if (estimate.method === "first") return ["Not known yet: this is the first run", ""]
  if (estimate.method === "unknown") return ["Not known yet: no earlier run of this job finished", ""]
  const note = estimate.method === "progress"
    ? "An estimate from the progress so far. It changes as the job goes on."
    : estimate.runs === 1
      ? "An estimate from how long the last finished run took."
      : "An estimate from the middle time of the last " + estimate.runs + " finished runs."
  if (estimate.seconds <= 0) return ["Taking longer than estimated", note]
  const at = liveNow() + estimate.seconds * 1000
  const sameDay = dateOnly.format(at) === dateOnly.format(liveNow())
  const when = sameDay ? makeFormat({ hour: "numeric", minute: "2-digit" }).format(at) : dateTime.format(at)
  return ["About " + when + ", in about " + spanText(estimate.seconds), note]
}

// Everything the block shows, as plain values, so a redraw happens only when something changes.
function liveModel(job, run) {
  const progress = object(run.progress)
  const phase = code(progress.phase)
  const step = currentStep(progress)
  const stage = phases.get(phase) ?? (step ? stepNames.get(job.kind)?.[step.number - 1] : undefined) ?? (run.state === "starting" ? "Starting" : "Working")
  const pair = progressPair(progress.counts)
  const fraction = pair ? pair.done / pair.total : 0
  const started = instant(run.started_at)
  const elapsed = started === null ? null : Math.max(0, (liveNow() - started) / 1000)
  const values = new Map(countEntries(progress.counts))
  const wanted = liveCounts.get(job.kind)
  const counts = wanted
    ? wanted.map(([key, label]) => [label, values.has(key) ? countText(key, values.get(key)) : null])
    : [...values].map(([key, value]) => [countLabel(key), countText(key, value)])
  const params = object(run.params)
  const caps = capRows
    .filter(([param]) => count(params[param]) !== null)
    .map(([param, key, label]) => [label, values.has(key) ? numberFormat.format(values.get(key)) + " of " + numberFormat.format(params[param]) : null, "Not reported yet, of at most " + numberFormat.format(params[param])])
  return {
    kind: job.kind,
    name: jobName(job.kind),
    state: run.state === "cancelling" ? "Stopping" : "",
    line: (step ? "Step " + step.number + " of " + step.steps + " · " : "") + stage,
    bar: step ? [step.finished + (step.finished < step.steps ? fraction : 0), step.steps, "Step " + step.number + " of " + step.steps] : pair ? [fraction, 1, Math.round(fraction * 100) + "% of this step"] : null,
    elapsed: elapsed === null ? null : elapsed < 60 ? "Less than a minute" : durationText(Math.floor(elapsed / 60) * 60),
    estimate: estimateTexts(finishEstimate(job, run)),
    caps,
    counts,
    // PIPELINE-VIEW: the picture of the daily research update, from the same progress.
    pipeline: job.kind === "research.daily" ? {
      stage: researchPipeline.stageOf(phase, step ? step.finished : null) ?? (run.state === "starting" ? "starting" : null),
      counts: researchPipeline.pick(progress.counts),
      key: "run:" + run.id,
    } : null,
  }
}

// The rows of a block: time so far, the estimate, then the counts; a count not reported yet is
// said so, never shown as zero.
function liveFacts(model) {
  const [value, note] = model.estimate
  // The note sits right under the estimate it explains, before the counts.
  const parts = [facts([["Time so far", model.elapsed ?? missing("Not recorded")], ["Estimated finish", value]])]
  if (note) parts.push(element("p", "sys-small sys-estimate-note", note))
  const rows = [
    ...model.caps.map(([label, text, none]) => [label, text ?? missing(none)]),
    ...model.counts.map(([label, text]) => [label, text ?? missing("Not reported yet")]),
  ]
  if (rows.length) parts.push(facts(rows))
  return parts
}

function liveBar(model) {
  const bar = document.createElement("progress")
  bar.className = "sys-bar"
  bar.setAttribute("aria-label", "Progress of " + model.name)
  if (model.bar) {
    bar.max = model.bar[1]
    bar.value = model.bar[0]
    bar.setAttribute("aria-valuetext", model.bar[2])
  }
  return bar
}

// The newest progress of a running job: the run poll's, else the overview's.
function liveRun(job) {
  const active = isObject(job.active_run) ? job.active_run : null
  if (!active) return null
  const view = Number.isSafeInteger(active.id) ? runViews.get(active.id) : null
  return view?.latest ? { ...active, ...view.latest } : active
}

function renderRunning() {
  if (!overview) return
  const running = list(overview.jobs)
    .filter((job) => isObject(job) && typeof job.kind === "string" && kindPattern.test(job.kind) && isObject(job.active_run))
    .map((job) => [job, liveRun(job)])
  for (const [, run] of running) noteProgress(run)
  const ids = new Set(running.map(([, run]) => run.id))
  for (const id of rateSamples.keys()) if (!ids.has(id)) rateSamples.delete(id)
  const models = running.map(([job, run]) => liveModel(job, run))
  const box = byId("running-now")
  renderOnce("running", [models, zone], box, () => {
    box.hidden = !models.length
    if (!models.length) {
      box.replaceChildren()
      return
    }
    const parts = [element("h3", "", "Running now")]
    for (const model of models) {
      const block = element("div", "sys-live")
      const head = element("div", "sys-card-head")
      head.append(element("h4", "", model.name))
      if (model.state) {
        const tag = element("span", "sys-state", model.state)
        tag.dataset.tone = "busy"
        head.append(tag)
      }
      // No bar without a measure of progress: an empty one would read as nothing done. The
      // pipeline picture is decorative; the counts below it are the text.
      const picture = model.pipeline ? [researchPipeline.build({ live: true, ...model.pipeline })] : []
      block.append(head, element("p", "sys-run-head", model.line), ...picture, ...(model.bar ? [liveBar(model)] : []), ...liveFacts(model))
      block.append(jumpLink("#job-" + model.kind.replace(".", "-"), "Go to this job on Jobs", "running:" + model.kind))
      parts.push(block)
    }
    box.replaceChildren(...parts)
  }, byId("overview-title"))
  renderFlow()
}

// PIPELINE-VIEW: while the daily research update is not running, Overview shows the picture of
// its last finished run, with the same counts in one sentence for screen readers.
const flowOutcomes = new Map([["succeeded", "done"], ["partial", "partial"]])

function renderFlow() {
  const job = jobByKind("research.daily")
  const last = job && !isObject(job.active_run) && isObject(job.last_run) ? job.last_run : null
  const state = last ? {
    live: false,
    outcome: flowOutcomes.get(last.state) ?? (runStates.has(last.state) ? "stopped" : "unknown"),
    counts: researchPipeline.pick(object(last.progress).counts),
    took: (instant(last.finished_at) ?? NaN) - (instant(last.started_at) ?? NaN),
  } : null
  const box = byId("research-flow")
  renderOnce("flow", [state, zone], box, () => {
    box.hidden = !state
    if (!state) {
      box.replaceChildren()
      return
    }
    const line = [runStates.get(last.state) ?? "State not known"]
    if (Number.isFinite(state.took)) line.push("took " + durationText(state.took / 1000))
    box.replaceChildren(
      element("h3", "", "Last daily research update"),
      element("p", "sys-small", line.join(" · ")),
      researchPipeline.build(state),
      element("p", "visually-hidden", researchPipeline.summary(state)),
      jumpLink("#job-" + job.kind.replace(".", "-"), "Go to this job on Jobs", "flow:" + job.kind),
    )
  }, byId("overview-title"))
}

// Revision 3 (M-1): after a rotation is confirmed, overview.recovery.replaced_at says when, until
// the owner dismisses the notice (POST setup/recovery-key/replaced/dismiss, 204).
let replacedMessage = ""

function replacedBanner(at) {
  const box = element("div", "caution sys-banner")
  // Information, not a warning: the Overview tab's count leaves it out.
  box.dataset.notice = "true"
  box.append(element("p", "sys-banner-title", "Recovery key replaced"))
  const when = formatTime(at)
  box.append(element("p", "", "The recovery key was replaced" + (when ? " on " + when : "") + ". Backups made since then open only with the new key. Backups made before then still open only with the old key. Scheduled backups are removed by retention up to about 5 weeks later; backups made by hand or before an update stay until you remove them. Keep the old key while any of them remain."))
  box.append(jumpLink("#recovery-card-title", "Go to the recovery key under Backups", "banner:replaced-link"))
  const dismiss = button("Dismiss this notice", "banner:replaced")
  dismiss.addEventListener("click", () => dismissReplaced(dismiss))
  box.append(dismiss)
  if (replacedMessage) box.append(element("p", "feedback error", replacedMessage))
  return box
}

async function dismissReplaced(control) {
  if (!hold(control)) return
  replacedMessage = ""
  let done = false
  try {
    await request("/setup/recovery-key/replaced/dismiss", jsonOptions("POST", {}))
    done = true
  } catch (error) {
    replacedMessage = errorText(error)
    announceFresh(replacedMessage)
  } finally {
    release(control)
  }
  if (done && overview) {
    // The notice goes now. Focus moves to the recovery key card it was about when that is on
    // the same tab; the notice is on Overview and the card on Backups, so it is the Overview heading.
    overview = { ...overview, recovery: { ...object(overview.recovery), replaced_at: null } }
    renderBanners()
    const card = byId("recovery-card-title")
    ;(usable(card) ? card : byId("overview-title")).focus()
    announceFresh("Notice dismissed.")
  } else if (overview) {
    renderBanners()
  }
  loadOverview()
}

// ----- Set-up wizard (design 5.2)-----------------------------------------------------------

function setupSteps() {
  const steps = new Map()
  for (const step of list(object(overview.setup).steps)) {
    if (isObject(step) && stepInfo.has(step.step) && !steps.has(step.step)) steps.set(step.step, step)
  }
  return [...stepInfo.keys()].filter((name) => steps.has(name)).map((name) => steps.get(name))
}

function renderSetup() {
  const setup = object(overview.setup)
  const steps = setupSteps()
  const complete = setup.complete === true || (steps.length > 0 && steps.every((step) => step.state === "done" || step.state === "skipped"))
  const node = section("setup")
  const hadFocus = node.contains(document.activeElement)
  node.hidden = complete || steps.length === 0
  // The Set-up tab stays: without steps to show it says why, and where the recovery key is.
  byId("setup-none").hidden = !node.hidden
  setText(byId("setup-none-text"), complete ? "Set-up is finished: every step is done or skipped." : "The set-up steps are not reported yet. This page tries again by itself.")
  if (node.hidden) {
    if (hadFocus) byId("setup-none-title").focus()
    return
  }
  const research = jobByKind("research.daily")
  const backup = jobByKind("backup.scheduled")
  const modelFetch = jobByKind("research.model_fetch")
  const data = {
    steps,
    estimates: setup.backfill_estimates,
    messages: [...stepMessages],
    schedules: [research?.schedule ?? null, backup?.schedule ?? null],
    model: [modelFetch?.active_run?.progress ?? null, modelFetch?.last_run?.state ?? null],
    parity: [jobByKind("research.model_parity")?.last_run?.state ?? null, Boolean(jobByKind("research.model_parity")?.active_run)],
    restore: object(overview.backups).restore_available === true,
    recovery: overview.recovery ?? null,
  }
  renderOnce("setup", data, byId("setup-steps"), () => buildSteps(steps, data), byId("setup-title"))
  const done = steps.filter((step) => step.state === "done" || step.state === "skipped").length
  setText(byId("setup-count"), done + " of " + steps.length + " steps done or skipped.")
}

function buildSteps(steps, data) {
  const first = steps.find((step) => step.step === "storage")
  const unlocked = !first || first.state === "done"
  const items = []
  steps.forEach((step, index) => {
    const [title, description] = stepInfo.get(step.step)
    const state = stepStates.has(step.state) ? step.state : "todo"
    const item = element("li", "health-card sys-step")
    item.dataset.state = state
    const head = element("div", "sys-step-head")
    const heading = element("h3", "", (index + 1) + ". " + title)
    heading.id = "step-" + step.step
    const tag = element("span", "sys-state", stepStates.get(state))
    tag.dataset.tone = state === "done" ? "ok" : state === "failed" ? "attention" : state === "skipped" ? "off" : "todo"
    head.append(heading, tag)
    item.append(head, element("p", "hint", description))
    const at = timeNode(step.at)
    if (at && (state === "done" || state === "skipped")) {
      const line = element("p", "sys-small")
      line.append(stepStates.get(state) + " on ", at)
      item.append(line)
    }
    if (state === "failed" || state === "todo") {
      const reasons = codeList([step.code], reasonTexts)
      if (reasons) item.append(reasons)
    }
    if (state !== "done" && state !== "skipped") {
      const body = stepBody(step.step, unlocked || step.step === "storage", data)
      if (body.length) item.append(...body)
      if (!unlocked && step.step !== "storage") item.append(element("p", "sys-small", "Do step 1 first."))
    }
    const message = stepMessages.get(step.step)
    if (message) {
      const line = element("p", "feedback error", message)
      item.append(line)
    }
    items.push(item)
  })
  byId("setup-steps").replaceChildren(...items)
}

function stepLink(name) {
  const link = stepLinks.get(name)
  if (!link) return null
  const anchor = element("a", "sys-jump-link", link[1])
  anchor.href = link[0]
  anchor.dataset.key = "step-link:" + name
  return anchor
}

function stepBody(name, enabled, data) {
  const nodes = []
  const actions = element("div", "sys-actions")
  const add = (control) => {
    if (control instanceof HTMLButtonElement && !enabled) control.disabled = true
    actions.append(control)
  }
  if (name === "storage") {
    const init = list(overview.services).find((service) => service.name === "init")
    if (init) {
      const reasons = codeList(serviceReasons(init), reasonTexts)
      const [stateText] = serviceState(init)
      nodes.push(element("p", "sys-small", reasons ? "The set-up check reported:" : oneShotFinished(init) ? "The set-up check reported nothing to fix." : "Set-up check: " + stateText + "."))
      if (reasons) nodes.push(reasons)
    }
    const confirm = button("Disk encryption is on", "step:storage", "primary")
    confirm.setAttribute("aria-describedby", "step-storage-note")
    const note = element("p", "sys-small", "Press this once BitLocker or Device Encryption is on for the system drive. You can check it in Windows Settings under Privacy and security.")
    note.id = "step-storage-note"
    nodes.push(note)
    confirm.addEventListener("click", () => setStep("storage", "done", confirm))
    add(confirm)
  } else if (name === "recovery_key") {
    nodes.push(caution("Backups made before you saved a recovery key cannot be restored after a Docker reset."))
    if (recoveryState().pending === true) nodes.push(element("p", "sys-small", "A key was made but not confirmed, so it is pending until confirmed. Showing a key again makes a new one."))
    const show = button("Show recovery key", "step:recovery", "primary")
    show.addEventListener("click", () => revealRecoveryKey(show, recoveryActive()))
    add(show)
  } else if (name === "receiver") {
    const done = button("Mark as done", "step:receiver:done")
    done.addEventListener("click", () => setStep("receiver", "done", done))
    const skip = button("Skip", "step:receiver:skip")
    skip.addEventListener("click", () => setStep("receiver", "skipped", skip))
    add(done)
    add(skip)
  } else if (name === "model") {
    const [progress, fetchState] = data.model
    if (isObject(progress)) nodes.push(element("p", "sys-small", "Downloading the search model. Progress is shown under Jobs."))
    else if (fetchState) nodes.push(element("p", "sys-small", "Model download: " + (runStates.get(fetchState) ?? "state not known") + "."))
    const [parityState, parityRunning] = data.parity
    if (parityRunning) nodes.push(element("p", "sys-small", "The parity check is running."))
    else if (parityState) nodes.push(element("p", "sys-small", "Last parity check: " + (runStates.get(parityState) ?? "state not known") + "."))
    const parity = jobByKind("research.model_parity")
    if (parity && list(parity.actions).includes("run_now")) {
      const run = button("Run parity check", "step:parity")
      if (parityRunning) run.disabled = true
      run.addEventListener("click", () => sendJobCommand(parity, "run_now", {}, run))
      add(run)
    }
  } else if (name === "first_run") {
    const research = jobByKind("research.daily")
    if (research && list(research.actions).includes("run_now")) {
      const start = button("Start first run…", "step:first-run", "primary")
      start.addEventListener("click", () => openRunDialog(research, start, { first: true }))
      add(start)
    } else {
      nodes.push(element("p", "sys-small", "The research job is not listed by the worker yet."))
    }
  } else if (name === "schedules") {
    const [research, backup] = data.schedules
    const rows = []
    if (isObject(research)) rows.push(["Daily research update", scheduleText(research)])
    if (isObject(backup)) rows.push(["Scheduled backup", scheduleText(backup)])
    if (rows.length) nodes.push(facts(rows))
    if (zoneFromServer) nodes.push(element("p", "sys-small", "Times are in " + zone + "."))
    const confirm = button("Confirm schedules", "step:schedules")
    confirm.addEventListener("click", () => setStep("schedules", "done", confirm))
    add(confirm)
  } else if (name === "backups" && data.restore) {
    nodes.push(element("p", "sys-small", "Setting up again after a Docker reset? A restore from your backup folder is offered under Backups."))
  }
  const link = stepLink(name)
  if (link) actions.append(link)
  if (actions.childElementCount) nodes.push(actions)
  return nodes
}

async function setStep(step, state, control) {
  if (!hold(control)) return
  stepMessages.delete(step)
  try {
    await request("/setup/steps/" + encodeURIComponent(step), jsonOptions("PUT", { state }))
    announceFresh(stepInfo.get(step)[0] + ": " + stepStates.get(state) + ".")
  } catch (error) {
    stepMessages.set(step, errorText(error))
    signatures.delete("setup")
    announceFresh(errorText(error))
  } finally {
    release(control)
  }
  await loadOverview()
  if (!control.isConnected && !section("setup").contains(document.activeElement)) focusStep(step)
}

function focusStep(step) {
  const heading = byId("step-" + step)
  if (heading) {
    heading.tabIndex = -1
    heading.focus()
  } else if (!section("setup").hidden) {
    byId("setup-title").focus()
  } else {
    // The last step is done: the Set-up tab now says so under its own heading.
    const done = byId("setup-none-title")
    ;(usable(done) ? done : byId("page-title")).focus()
  }
}

// ----- Recovery key (design 2.5, 5.2 step 2 and 7.4; revision 3, M-1 and M7) ---------------
// With no key in use, Show recovery key asks health-worker to make one (POST reveal, 202).
// With a key in use, a new key needs the current one first: POST rotate {current_key}, which
// answers 409 current_key_mismatch when health-worker finds that it does not match. The new key
// then comes once from the hand-off (POST handoff: 200 once, 404 not_ready before). It lives
// only in this page's memory until the owner has typed it back in full. The typed key goes to
// POST confirm and health-worker compares it; the page never stores either.
//
// Recovery key text v1, as api/platform/backup_jobs.py writes and reads it. Keep the two the
// same: recoveryCheckValue is check_value there, canonicalRecovery is _normalise_key and
// recoveryKeyGroups is recovery_key_groups. A key is 13 groups of five Crockford base32
// characters (0-9 and A-Z without I, L, O and U; values 0 to 31) joined by dashes. Typing is
// forgiving: either case, spaces, dashes and tabs ignored, O read as 0 and I or L as 1. In each
// group the first four characters carry the key and the fifth is the check character: Luhn
// mod 32 over [group index (0 to 12), values of characters 1 to 4]. From the rightmost value
// leftwards the factor alternates 2, 1, 2, 1, 2; each product p adds floor(p / 32) + p % 32;
// the check value is (32 - sum % 32) % 32.
// Worked example, group index 0, characters "ABCD" (values 10, 11, 12, 13):
//   D 13 x 2 = 26, C 12 x 1 = 12, B 11 x 2 = 22, A 10 x 1 = 10, index 0 x 2 = 0; sum 70;
//   (32 - 70 % 32) % 32 = 26 = "T", so the group is "ABCDT". The same four characters as
//   group index 1 give "ABCDR", so a group typed in the wrong place is caught too.
const recoveryAlphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
const recoveryAliases = new Map([["O", "0"], ["I", "1"], ["L", "1"]])
const recoveryGroups = 13
const recoveryGroupLength = 5
const recoveryLongest = 200
const handoffTries = 60
const handoffEveryMs = 1000
const confirmTries = 45
const confirmEveryMs = 2000

// check_value: the check value of one group from its index and its four values.
function recoveryCheckValue(index, values) {
  const all = [index, ...values]
  let factor = 2
  let sum = 0
  for (let position = all.length - 1; position >= 0; position -= 1) {
    const addend = factor * all[position]
    factor = factor === 2 ? 1 : 2
    sum += Math.floor(addend / 32) + (addend % 32)
  }
  return (32 - (sum % 32)) % 32
}

// Typed text as key characters: upper case, aliases applied, spaces, dashes and tabs removed.
function cleanRecovery(value) {
  return [...String(value ?? "").toUpperCase()]
    .filter((character) => character !== " " && character !== "-" && character !== "\t")
    .map((character) => recoveryAliases.get(character) ?? character)
    .join("")
}

// _normalise_key: the 65 key characters, or null when the text is not a whole key.
function canonicalRecovery(value) {
  if (typeof value !== "string" || [...value].length > recoveryLongest) return null
  const clean = cleanRecovery(value)
  const characters = [...clean]
  if (characters.length !== recoveryGroups * recoveryGroupLength) return null
  return characters.every((character) => recoveryAlphabet.includes(character)) ? clean : null
}

// Key characters in groups of five (the last may be shorter while the key is being typed).
function groupsOf(clean) {
  const characters = [...clean]
  const groups = []
  for (let start = 0; start < characters.length; start += recoveryGroupLength) {
    groups.push(characters.slice(start, start + recoveryGroupLength).join(""))
  }
  return groups
}

// Whether one group is five key characters whose check character matches.
function groupPasses(group, index) {
  const values = [...group].map((character) => recoveryAlphabet.indexOf(character))
  return values.length === recoveryGroupLength && values.every((value) => value >= 0)
    && recoveryCheckValue(index, values.slice(0, 4)) === values[4]
}

// recovery_key_groups: per group, whether its check character matches; null when the text is
// not a whole key of the right alphabet and length.
function recoveryKeyGroups(value) {
  const clean = canonicalRecovery(value)
  return clean === null ? null : groupsOf(clean).map((group, index) => groupPasses(group, index))
}

function wrongGroupsText(wrong) {
  return wrong.length === 1
    ? "Group " + wrong[0] + " does not match its check character."
    : "Groups " + wrong.join(", ") + " do not match their check characters."
}

// A sentence for a typed key that is not ready to send, or "" when it is.
function recoveryProblem(value) {
  const clean = cleanRecovery(value)
  if (!clean) return "Type the recovery key."
  if ([...clean].some((character) => !recoveryAlphabet.includes(character))) {
    return "A recovery key has digits and letters only, and never the letter U. Spaces and dashes are ignored."
  }
  const groups = recoveryKeyGroups(value)
  if (groups === null) return "Type all 13 groups of five characters."
  const wrong = groups.map((passes, index) => (passes ? 0 : index + 1)).filter(Boolean)
  return wrong.length ? wrongGroupsText(wrong) + " Check it against what you wrote down." : ""
}

let recoveryKey = ""
let recoveryChecks = false
let recoveryRun = 0
// "" (closed), "current" (typing the key in use), "waiting" or "shown" (the new key).
let recoveryStage = ""

function recoveryState() {
  return object(overview?.recovery)
}

// Whether a key is in use: health-worker's report, else the set-up step.
function recoveryActive() {
  const recovery = recoveryState()
  const step = setupSteps().find((item) => item.step === "recovery_key")
  return recovery.state === "active" || (recovery.state === undefined && step?.state === "done")
}

function resetRecoveryDialog() {
  recoveryRun += 1
  recoveryKey = ""
  recoveryChecks = false
  recoveryStage = ""
  byId("recovery-key").replaceChildren()
  for (const id of ["recovery-typed", "recovery-current-key"]) {
    byId(id).value = ""
    byId(id).removeAttribute("aria-invalid")
  }
  byId("recovery-once").hidden = false
  byId("recovery-current").hidden = true
  byId("recovery-rotate").hidden = true
  byId("recovery-shown").hidden = true
  byId("recovery-confirm").hidden = true
  for (const id of ["recovery-typed-error", "recovery-current-error", "recovery-check-summary", "recovery-status"]) setText(byId(id), "")
  showError(byId("recovery-error"), null)
  byId("recovery-checks").replaceChildren()
}

// The first stage of a new key while one is in use (revision 3, M-1): type the current key.
// `problem` is a field message (aria-invalid), `note` a status line; focus goes to the field
// when `focus` is set (the dialog may not be open yet).
function showCurrentStage({ problem = "", note = "", focus = true } = {}) {
  recoveryStage = "current"
  setText(byId("recovery-title"), "New recovery key")
  setText(byId("recovery-status"), note)
  byId("recovery-once").hidden = true
  byId("recovery-current").hidden = false
  byId("recovery-rotate").hidden = false
  const input = byId("recovery-current-key")
  input.value = ""
  setText(byId("recovery-current-error"), problem)
  if (problem) input.setAttribute("aria-invalid", "true")
  else input.removeAttribute("aria-invalid")
  if (focus) input.focus()
}

// Opens the key window. With a key in use (`rotate`), it asks for that key first; otherwise it
// asks health-worker for a key straight away.
async function revealRecoveryKey(control, rotate = recoveryActive()) {
  if (!hold(control)) return
  stepMessages.delete("recovery_key")
  resetRecoveryDialog()
  const run = recoveryRun
  if (rotate) {
    showCurrentStage({ focus: false })
    openDialog(byId("recovery-dialog"), control, byId("recovery-current-key"))
    release(control)
    return
  }
  recoveryStage = "waiting"
  setText(byId("recovery-title"), "Recovery key")
  setText(byId("recovery-status"), "Asking the health worker to make a key…")
  openDialog(byId("recovery-dialog"), control, byId("recovery-title"))
  try {
    await request("/setup/recovery-key/reveal", jsonOptions("POST", {}))
    await receiveKey(run)
  } catch (error) {
    if (run === recoveryRun) issueFailed(error)
  } finally {
    release(control)
  }
}

// Sends the key in use with a request for a new one (POST rotate). health-worker checks it
// before it makes the new key; a wrong key answers 409 current_key_mismatch.
async function submitRotate() {
  const control = byId("recovery-rotate")
  if (!hold(control)) return
  const input = byId("recovery-current-key")
  const fieldError = byId("recovery-current-error")
  const problem = recoveryProblem(input.value)
  if (problem) {
    setText(fieldError, problem)
    input.setAttribute("aria-invalid", "true")
    input.focus()
    release(control)
    return
  }
  // The key leaves the field before it is sent and is not kept anywhere on the page.
  const body = JSON.stringify({ current_key: canonicalRecovery(input.value) })
  input.value = ""
  setText(fieldError, "")
  input.removeAttribute("aria-invalid")
  showError(byId("recovery-error"), null)
  const run = recoveryRun
  recoveryStage = "waiting"
  setText(byId("recovery-status"), "Checking the key in use with the health worker. This can take up to half a minute…")
  try {
    await request("/setup/recovery-key/rotate", { method: "POST", headers: { "Content-Type": "application/json" }, body })
    if (run !== recoveryRun) return
    // Focus leaves the first stage before it is hidden.
    byId("recovery-title").focus()
    byId("recovery-current").hidden = true
    byId("recovery-rotate").hidden = true
    byId("recovery-once").hidden = false
    setText(byId("recovery-status"), "The key in use matches. Asking the health worker to make a new key…")
    await receiveKey(run)
  } catch (error) {
    if (run === recoveryRun) issueFailed(error)
  } finally {
    release(control)
  }
}

// Waits for the hand-off (POST handoff: 404 not_ready until health-worker has written it).
async function receiveKey(run) {
  let key = ""
  for (let attempt = 0; attempt < handoffTries && !key; attempt += 1) {
    if (run !== recoveryRun) return
    try {
      // Revision 4 (L-7): the hand-off is a same-origin POST; GET answers 405.
      const answer = await request("/setup/recovery-key/handoff", jsonOptions("POST", {}))
      key = canonicalRecovery(answer?.recovery_key) ?? ""
      if (!key) throw Object.assign(new Error("Unreadable key"), { status: 200 })
    } catch (error) {
      const notYet = error.status === 404 && (!error.code || error.code === "not_ready")
      const busyNow = error.status === 503 && !error.storage && ["handoff_unavailable", "ops_unavailable"].includes(error.code)
      if (!notYet && !busyNow) throw error
      await new Promise((resolve) => window.setTimeout(resolve, handoffEveryMs))
    }
  }
  if (run !== recoveryRun) return
  if (!key) throw Object.assign(new Error("No hand-off"), { status: 0, handoff: true })
  showRecoveryKey(key)
}

// A refused or unanswered request for a new key. The two current-key codes go back to the
// first stage: the key in use did not match, or one is in use after all (made in another tab).
function issueFailed(error) {
  if (error.code === "current_key_mismatch") {
    showCurrentStage({ problem: requestTexts.get("current_key_mismatch") })
    return
  }
  if (error.code === "current_key_required") {
    showCurrentStage({ note: requestTexts.get("current_key_required") })
    return
  }
  if (recoveryStage === "waiting" && !byId("recovery-current").hidden && ["recovery_key_format", "recovery_key_check"].includes(error.code)) {
    showCurrentStage({ problem: requestTexts.get(error.code) })
    return
  }
  recoveryStage = ""
  const message = error.handoff
    ? "The health worker did not hand over a key within a minute. Check that it is running under Services, then try again."
    : error.status === 200 ? "The key could not be read, so it is not shown. Close this window and try again." : errorText(error)
  setText(byId("recovery-status"), "")
  showError(byId("recovery-error"), error.handoff || error.status === 200 ? null : error)
  if (error.handoff || error.status === 200) setText(byId("recovery-error"), message)
  stepMessages.set("recovery_key", message)
  signatures.delete("setup")
  signatures.delete("backups")
}

// Shows the new key as it is written down: 13 groups joined by dashes, each check character
// set apart. `key` is the 65 key characters.
function showRecoveryKey(key) {
  recoveryKey = key
  recoveryStage = "shown"
  const groups = groupsOf(key)
  recoveryChecks = groups.length === recoveryGroups && groups.every((group, index) => groupPasses(group, index))
  byId("recovery-key").replaceChildren(...groups.map((group, index) => {
    const chunk = element("span", "sys-chunk", group.slice(0, 4))
    chunk.append(element("span", "sys-check-char", group.slice(4)))
    if (index < groups.length - 1) chunk.append(element("span", "sys-key-dash", "-"))
    return chunk
  }))
  byId("recovery-checks").hidden = !recoveryChecks
  byId("recovery-checks").replaceChildren(...groups.map((_, index) => {
    const item = element("li", "sys-check-item")
    item.dataset.state = "empty"
    item.append(element("span", "sys-check-number", String(index + 1)), element("span", "sys-check-mark", "–"))
    const words = element("span", "visually-hidden", "Group " + (index + 1) + ": not typed yet")
    item.append(words)
    return item
  }))
  setText(byId("recovery-typed-hint"), recoveryChecks
    ? "Spaces and dashes are ignored, O is read as zero and I or L as one. The last character of each group is a check character, so a typo in a group shows below as you type."
    : "Spaces and dashes are ignored. This page cannot check the groups as you type, so the health worker checks the whole key.")
  setText(byId("recovery-status"), "")
  byId("recovery-shown").hidden = false
  byId("recovery-confirm").hidden = false
  byId("recovery-title").focus()
}

function updateRecoveryChecks() {
  if (!recoveryChecks) return
  const typed = groupsOf(cleanRecovery(byId("recovery-typed").value))
  const items = [...byId("recovery-checks").children]
  const wrong = []
  let complete = 0
  items.forEach((item, index) => {
    const group = typed[index] ?? ""
    const state = !group ? "empty" : [...group].length < recoveryGroupLength ? "partial" : groupPasses(group, index) ? "ok" : "bad"
    if (state === "ok" || state === "bad") complete += 1
    if (state === "bad") wrong.push(index + 1)
    if (item.dataset.state === state) return
    item.dataset.state = state
    setText(item.querySelector(".sys-check-mark"), { empty: "–", partial: "…", ok: "✓", bad: "✗" }[state])
    setText(item.querySelector(".visually-hidden"), "Group " + (index + 1) + ": " + {
      empty: "not typed yet", partial: "being typed", ok: "check character matches", bad: "check character does not match",
    }[state])
  })
  const summary = typed.length === 0 ? "" : complete + " of " + recoveryGroups + " groups typed." + (wrong.length ? " " + wrongGroupsText(wrong) : "")
  setText(byId("recovery-check-summary"), summary)
}

byId("recovery-typed").addEventListener("input", updateRecoveryChecks)

// The outcome of a confirm command: "ok", a code, or "" while it is still being checked.
function confirmOutcome(commandId, sentAt) {
  const job = jobByKind("recovery.confirm")
  const command = object(job?.last_command)
  if (job && command.id === commandId) {
    if (command.outcome === "rejected" || command.outcome === "expired") return code(command.outcome_code) || command.outcome
    const run = object(job.last_run)
    const requested = instant(command.requested_at)
    if (run.state && requested !== null && (instant(run.started_at) ?? 0) >= requested && !activeStates.has(run.state)) {
      return run.state === "succeeded" ? "ok" : list(run.error_codes).map(code).find(Boolean) || code(run.state) || "unknown"
    }
    return ""
  }
  const recovery = recoveryState()
  const step = setupSteps().find((item) => item.step === "recovery_key")
  const confirmedAt = instant(recovery.active_since)
  if (recovery.pending === false && step?.state === "done" && (confirmedAt === null || confirmedAt >= sentAt - 120000)) return "ok"
  return ""
}

// Codes about the typed key itself: shown at the field, which keeps focus.
const typedKeyCodes = new Set(["confirm_mismatch", "recovery_key_format", "recovery_key_check"])

byId("recovery-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  if (recoveryStage === "current") {
    await submitRotate()
    return
  }
  if (!recoveryKey) return
  const input = byId("recovery-typed")
  const fieldError = byId("recovery-typed-error")
  let problem = recoveryProblem(input.value)
  // Without the per-group check (an unexpected key), only the length and alphabet are checked.
  if (!recoveryChecks && canonicalRecovery(input.value) !== null) problem = ""
  if (problem) {
    setText(fieldError, problem)
    input.setAttribute("aria-invalid", "true")
    input.focus()
    return
  }
  const typed = canonicalRecovery(input.value)
  setText(fieldError, "")
  input.removeAttribute("aria-invalid")
  showError(byId("recovery-error"), null)
  const confirmButton = byId("recovery-confirm")
  if (!hold(confirmButton)) return
  const run = recoveryRun
  try {
    const answer = await request("/setup/recovery-key/confirm", jsonOptions("POST", { key: typed }))
    const commandId = Number.isSafeInteger(answer?.command_id) ? answer.command_id : null
    const sentAt = serverNow()
    setText(byId("recovery-status"), "Checking the key with the health worker…")
    let outcome = ""
    for (let attempt = 0; attempt < confirmTries && !outcome; attempt += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, confirmEveryMs))
      if (run !== recoveryRun) return
      await loadOverview()
      outcome = confirmOutcome(commandId, sentAt)
    }
    if (run !== recoveryRun) return
    setText(byId("recovery-status"), "")
    if (outcome === "ok") {
      resetRecoveryDialog()
      closeDialog(byId("recovery-dialog"))
      announceFresh("Recovery key confirmed and now in use. It cannot be shown again.")
      // closeDialog found no control to return to (the step's button is gone once it is done),
      // so it chose a heading; on the Set-up tab the step itself, or the tab's heading, is better.
      const landed = document.activeElement
      if (!byId("panel-setup").hidden && (landed === byId("page-title") || landed?.matches("h2"))) focusStep("recovery_key")
    } else if (outcome) {
      setText(fieldError, runCodeTexts.get(outcome) ?? requestTexts.get(outcome) ?? general + " (" + outcome + ")")
      input.setAttribute("aria-invalid", "true")
      input.focus()
    } else {
      setText(byId("recovery-error"), "The health worker has not answered yet. Until it confirms the key, the Backups section shows the key as pending.")
    }
  } catch (error) {
    if (typedKeyCodes.has(error.code)) {
      setText(fieldError, requestTexts.get(error.code))
      input.setAttribute("aria-invalid", "true")
      input.focus()
    } else {
      showError(byId("recovery-error"), error)
    }
  } finally {
    release(confirmButton)
  }
})

byId("recovery-close").addEventListener("click", () => {
  resetRecoveryDialog()
  closeDialog(byId("recovery-dialog"))
  loadOverview()
})

// The recovery key card in Backups: active, missing, or a rotation pending until confirmed.
function recoveryCard() {
  const recovery = recoveryState()
  const step = setupSteps().find((item) => item.step === "recovery_key")
  const card = element("div", "sys-recovery-card")
  const heading = element("h3", "", "Recovery key")
  heading.id = "recovery-card-title"
  heading.tabIndex = -1
  card.append(heading)
  const active = recovery.state === "active" || (recovery.state === undefined && step?.state === "done")
  const since = timeNode(recovery.active_since, dateOnly)
  if (active) {
    const line = element("p")
    line.append(since ? "In use since " : "In use.", ...(since ? [since, "."] : []))
    card.append(line)
  } else {
    card.append(caution("No recovery key is saved yet. Backups made before you saved a recovery key cannot be restored after a Docker reset."))
  }
  if (recovery.pending === true) {
    const pendingSince = formatTime(recovery.pending_since)
    card.append(caution("A new recovery key is pending until confirmed" + (pendingSince ? " (made " + pendingSince + ")" : "") + "." + (active ? " Until then backups are sealed to the key already in use." : "") + " A pending key is dropped after 24 hours."))
  }
  if (active) card.append(element("p", "sys-small", "After a rotation, older backups still open only with the old key. Keep it while any of them remain: scheduled ones go up to about 5 weeks later, others only when you remove them."))
  const actions = element("div", "sys-actions")
  if (active && recovery.pending === true) {
    // A key is in use, so a new one to confirm needs that key first, as a rotation does.
    const again = button("Show a new key to confirm…", "recovery:again", "primary")
    again.dataset.home = "recovery-card-title"
    again.addEventListener("click", () => revealRecoveryKey(again, true))
    actions.append(again)
  } else if (active) {
    // The key window asks for the key in use first, then shows the new one (revision 3, M-1).
    const rotate = button("Rotate recovery key…", "recovery:rotate")
    rotate.dataset.home = "recovery-card-title"
    rotate.addEventListener("click", () => revealRecoveryKey(rotate, true))
    actions.append(rotate)
  } else if (step?.state !== "done" && ["done", undefined].includes(setupSteps().find((item) => item.step === "storage")?.state)) {
    const show = button("Show recovery key", "recovery:show", "primary")
    show.dataset.home = "recovery-card-title"
    show.addEventListener("click", () => revealRecoveryKey(show, false))
    actions.append(show)
  }
  if (actions.childElementCount) card.append(actions)
  const message = stepMessages.get("recovery_key")
  if (message && active) card.append(element("p", "feedback error", message))
  return card
}

// ----- Data move (design 9) ------------------------------------------------------------------

function renderMigration() {
  const steps = list(object(overview.migration).steps).filter((step) => isObject(step) && code(step.store) && code(step.phase))
  const node = section("migration")
  node.hidden = steps.length === 0
  byId("migration-none").hidden = !node.hidden
  // The scratch warning is on this tab as well as on Overview.
  const notes = list(overview.warnings).map(code).filter((value) => value.startsWith("migration_"))
  renderOnce("migration-warnings", [notes, zone], byId("migration-warnings"), () => {
    byId("migration-warnings").replaceChildren(...notes.map((value) => {
      const box = codeParagraph(value, reasonTexts)
      box.classList.add("caution")
      return box
    }))
  }, byId("migration-title"))
  if (node.hidden) return
  renderOnce("migration", steps, byId("migration-body"), () => {
    const table = element("table", "sys-table sys-stack")
    const head = element("tr")
    for (const label of ["Store", "Step", "State", "Counts", "Matching checks", "When"]) head.append(element("th", "", label))
    head.querySelectorAll("th").forEach((th) => { th.scope = "col" })
    const thead = element("thead")
    thead.append(head)
    const tbody = element("tbody")
    for (const step of steps) {
      const row = element("tr")
      const store = element("th", "", migrationStores.get(step.store) ?? step.store)
      store.scope = "row"
      row.append(store)
      const cells = [
        ["Step", migrationPhases.get(step.phase) ?? step.phase],
        ["State", migrationStates.get(step.state) ?? "State not known"],
        ["Counts", countEntries(step.counts).map(([key, value]) => countLabel(key) + " " + countText(key, value)).join(", ") || "None recorded"],
        ["Matching checks", count(step.digest_total) !== null && count(step.digest_matches) !== null ? numberFormat.format(step.digest_matches) + " of " + numberFormat.format(step.digest_total) : "Not checked yet"],
        ["When", formatTime(step.at) || "Not recorded"],
      ]
      for (const [label, text] of cells) {
        const cell = element("td", "", text)
        cell.dataset.label = label
        row.append(cell)
      }
      tbody.append(row)
    }
    table.append(thead, tbody)
    byId("migration-body").replaceChildren(table)
  }, byId("migration-title"))
}

// ----- Services (design 4.7) -----------------------------------------------------------------

function renderServices() {
  const services = list(overview.services).filter((service) => isObject(service) && serviceNames.has(service.name))
  const nowBucket = (service) => commandBucket("service:" + service.name, service.last_command)
  renderKeyed(byId("services-list"), services, serviceCards,
    (service) => service.name,
    (service) => JSON.stringify([service, nowBucket(service), zone]),
    buildService, byId("services-title"))
  if (!services.length) {
    const empty = byId("services-list")
    if (!empty.childElementCount) empty.append(element("li", "sys-empty", "No services have reported yet."))
  } else {
    byId("services-list").querySelector(":scope > .sys-empty")?.remove()
  }
}

// One-shot services (init) run once on every start and exit. Their heartbeat is written when
// they finish, so its age is not a sign of trouble: "ok", or "stale" from a build that did not
// know this yet, reads as finished. init is also matched by name for such builds.
function oneShot(service) {
  return service.one_shot === true || service.name === "init"
}

function oneShotFinished(service) {
  return oneShot(service) && (service.state === "ok" || service.state === "stale")
}

// Reason codes to show; a one-shot's old heartbeat is expected, so "heartbeat_stale" is dropped.
function serviceReasons(service) {
  const codes = list(service.reason_codes)
  return oneShot(service) ? codes.filter((value) => value !== "heartbeat_stale") : codes
}

function serviceState(service) {
  if (oneShotFinished(service)) return ["Finished", "ok"]
  return serviceStates.get(service.state) ?? ["State not known", "off"]
}

function buildService(node, service) {
  const [stateText, tone] = serviceState(service)
  const name = serviceNames.get(service.name)
  const head = element("div", "sys-card-head")
  const heading = element("h3", "", name)
  heading.tabIndex = -1
  heading.id = "service-" + service.name
  const tag = element("span", "sys-state", stateText)
  tag.dataset.tone = tone
  head.append(heading, tag)
  const rows = []
  const since = timeNode(service.since)
  rows.push([oneShot(service) ? "Started" : "Since", since ?? missing("Not recorded")])
  // The finish time comes only from a build that marks one-shots; older builds show no row.
  if (service.one_shot === true && service.state !== "not_reporting") rows.push(["Finished", timeNode(service.finished_at) ?? missing("Not recorded")])
  const revision = typeof service.revision === "string" && revisionPattern.test(service.revision) ? service.revision.slice(0, 12) : ""
  if (revision) {
    const value = element("code", "", revision)
    rows.push(["Build", value])
  } else if (heartbeatServices.has(service.name)) {
    rows.push(["Build", missing("Not reported")])
  }
  if (service.name === "receiver" && typeof service.uploads_paused === "boolean") rows.push(["Uploads", service.uploads_paused ? "Paused" : "Accepted"])
  const parts = [head, facts(rows)]
  const reasons = codeList(serviceReasons(service), reasonTexts)
  if (reasons) parts.push(reasons)
  const actions = element("div", "sys-actions")
  for (const action of list(service.actions)) {
    if (!serviceActions.has(action)) continue
    if (action === "pause_uploads" && service.uploads_paused === true) continue
    if (action === "resume_uploads" && service.uploads_paused !== true) continue
    const control = button(serviceActions.get(action), "service:" + service.name + ":" + action)
    control.dataset.home = heading.id
    control.addEventListener("click", () => serviceAction(service, action, control))
    actions.append(control)
  }
  if (actions.childElementCount) parts.push(actions)
  const status = commandStatus("service:" + service.name, service.last_command)
  if (status) parts.push(element("p", "sys-small sys-command-status" + (status.refused ? " error" : ""), status.text))
  node.replaceChildren(...parts)
}

const restartTitles = new Map([
  ["dashboard", "Restart the dashboard?"],
  ["receiver", "Restart the Apple Health receiver?"],
  ["research-worker", "Restart the research worker?"],
  ["health-worker", "Restart the health worker?"],
])

function serviceAction(service, action, control) {
  if (action === "restart") {
    const detail = service.name === "receiver"
      ? "The receiver saves the uploads it is holding, then exits, and Docker starts it again. Uploads sent in the next minute or so may need sending again."
      : service.name.endsWith("-worker")
        ? "A job that is running is stopped at a clean stopping point and marked as interrupted. The worker then exits, and Docker starts it again. This takes about a minute."
        : "It finishes the requests in progress, then exits, and Docker starts it again. This takes about a minute." + (service.name === "dashboard" ? " This page reconnects by itself." : "")
    openConfirm({
      title: restartTitles.get(service.name) ?? "Restart this service?",
      detail,
      confirmLabel: "Restart",
      danger: false,
      run: () => sendServiceCommand(service, action),
    }, control)
    return
  }
  sendServiceCommand(service, action).catch(() => { /* Shown on the card. */ })
}

async function sendServiceCommand(service, action) {
  const key = "service:" + service.name
  try {
    const answer = await request("/services/" + encodeURIComponent(service.name) + "/commands", jsonOptions("POST", { action }))
    sentCommands.set(key, { id: Number.isSafeInteger(answer?.command_id) ? answer.command_id : null, action, sentAt: Date.now() })
    announceFresh(serviceActions.get(action) + ": request sent for the " + serviceNames.get(service.name) + ".")
  } catch (error) {
    sentCommands.set(key, { id: null, action, sentAt: Date.now(), refused: errorText(error) })
    announceFresh(errorText(error))
    if (overview) {
      renderServices()
      renderReceiver()
    }
    throw error
  }
  scheduleOverview(0)
}

// ----- Command status (design 4.5 and 12) ----------------------------------------------------

// The waiting stage of a command: 0 sent, 1 waiting, 2 worker not picking it up.
function commandBucket(key, lastCommand) {
  const status = commandStatus(key, lastCommand)
  return status ? status.text : ""
}

// Lines about this page's own commands fade after a while; a command still waiting stays.
const settledShowMs = 60000
const refusedShowMs = 300000

function commandStatus(key, lastCommand) {
  let sent = sentCommands.get(key)
  const command = isObject(lastCommand) ? lastCommand : null
  if (sent?.refused) {
    if (Date.now() - sent.sentAt < refusedShowMs) return { text: "Not sent: " + sent.refused, refused: true }
    sentCommands.delete(key)
    sent = undefined
  }
  const ours = sent && command && (sent.id === null || command.id === sent.id) && instant(command.requested_at) !== null
  if (sent && !ours) {
    return { text: waitingText((Date.now() - sent.sentAt) / 1000) }
  }
  if (!command) return null
  if (command.outcome === "rejected") {
    if (!ours) return null
    const reason = code(command.outcome_code)
    const known = reason ? runCodeTexts.get(reason) ?? requestTexts.get(reason) : ""
    return { text: "Not started. " + (known || general + (reason ? " (" + reason + ")" : "")), refused: true }
  }
  if (command.outcome === "superseded") return ours ? { text: runCodeTexts.get("superseded") } : null
  if (command.outcome === "expired") return ours ? { text: runCodeTexts.get("expired"), refused: true } : null
  if (command.outcome === "accepted" || command.claimed_at) {
    if (!ours) return null
    sent.settled = true
    return Date.now() - sent.sentAt < settledShowMs ? { text: "Picked up by the worker." } : null
  }
  const requested = instant(command.requested_at)
  const seconds = ours ? (Date.now() - sent.sentAt) / 1000 : requested === null ? 0 : (serverNow() - requested) / 1000
  return { text: waitingText(seconds) }
}

function waitingText(seconds) {
  if (seconds >= notRunningSeconds) return "The worker has not picked this up. It may not be running; check Services, and Docker Desktop."
  if (seconds >= waitingSeconds) return "Waiting for the worker."
  return "Sent. Waiting for the worker to pick it up."
}

// ----- Jobs (design 4.4 to 4.6) --------------------------------------------------------------

const jobGroups = new Map()

function renderJobs() {
  const jobs = list(overview.jobs).filter((job) => isObject(job) && typeof job.kind === "string" && kindPattern.test(job.kind))
  const zoneText = zoneFromServer ? "Times are in the system time zone, " + zone + "." : "Times are in this browser's time zone, " + zone + "."
  setText(byId("jobs-zone"), "Each job runs on the research worker or the health worker. " + zoneText + " Progress updates every 2 seconds while a job runs.")
  const body = byId("jobs-body")
  const workers = [...new Set(jobs.map((job) => workerNames.has(job.worker) ? job.worker : "other"))]
    .sort((a, b) => [...workerNames.keys(), "other"].indexOf(a) - [...workerNames.keys(), "other"].indexOf(b))
  for (const worker of workers) {
    if (!jobGroups.has(worker)) {
      const group = element("section", "sys-group")
      const [title, note] = workerNames.get(worker) ?? ["Other jobs", "Jobs the page does not group."]
      const heading = element("h3", "", title)
      heading.id = "jobs-" + worker
      const hint = element("p", "hint", note)
      const ul = element("ul", "sys-grid sys-jobs")
      group.setAttribute("aria-labelledby", heading.id)
      group.append(heading, hint, ul)
      jobGroups.set(worker, { group, ul, cards: new Map() })
    }
  }
  let previous = null
  for (const worker of workers) {
    const entry = jobGroups.get(worker)
    const expected = previous ? previous.nextSibling : body.firstChild
    if (entry.group !== expected) body.insertBefore(entry.group, expected)
    previous = entry.group
    const mine = jobs.filter((job) => (workerNames.has(job.worker) ? job.worker : "other") === worker)
    renderKeyed(entry.ul, mine, entry.cards,
      (job) => job.kind,
      (job) => JSON.stringify([jobSignature(job), commandBucket("job:" + job.kind, job.last_command), zone]),
      buildJob, byId("jobs-title"))
  }
  for (const [worker, entry] of jobGroups) {
    if (workers.includes(worker)) continue
    entry.group.remove()
    jobGroups.delete(worker)
  }
  const empty = body.querySelector(":scope > .sys-empty")
  if (!jobs.length && !empty) body.append(element("p", "sys-empty", "No jobs are listed yet. The worker lists them when it starts."))
  else if (jobs.length) empty?.remove()
  // Run views follow the active runs; one that is no longer active is dropped.
  const active = new Set(jobs.map((job) => object(job.active_run).id).filter(Number.isSafeInteger))
  for (const [id, view] of runViews) {
    if (active.has(id)) continue
    window.clearTimeout(view.timer)
    view.node.remove()
    runViews.delete(id)
  }
}

// Progress of an active run is drawn by its own poll, so it is left out of the card signature.
function jobSignature(job) {
  const active = isObject(job.active_run) ? { id: job.active_run.id, state: job.active_run.state, started_at: job.active_run.started_at } : null
  return { ...job, active_run: active }
}

function buildJob(node, job) {
  const name = jobName(job.kind)
  const head = element("div", "sys-card-head")
  const heading = element("h3", "", name)
  heading.id = "job-" + job.kind.replace(".", "-")
  heading.tabIndex = -1
  head.append(heading)
  const active = isObject(job.active_run) ? job.active_run : null
  if (active) {
    const tag = element("span", "sys-state", runStates.get(active.state) ?? "Running")
    tag.dataset.tone = "busy"
    head.append(tag)
  }
  const rows = []
  const schedule = isObject(job.schedule) ? job.schedule : null
  if (job.schedulable === false || !schedule) rows.push(["Schedule", "Runs when started"])
  else if (schedule.enabled === false) rows.push(["Schedule", "Off"])
  else if (schedule.paused === true) rows.push(["Schedule", "Paused (" + scheduleText(schedule) + ")"])
  else rows.push(["Schedule", scheduleText(schedule)])
  if (schedule && schedule.enabled !== false && schedule.paused !== true) {
    rows.push(["Next run", timeNode(job.next_run_at) ?? missing("Not planned")])
  }
  const last = isObject(job.last_run) ? job.last_run : null
  if (last) {
    rows.push(["Last run", runStates.get(last.state) ?? "State not known"])
    const started = timeNode(last.started_at)
    if (started) rows.push(["Started", started])
    const seconds = (instant(last.finished_at) ?? NaN) - (instant(last.started_at) ?? NaN)
    if (Number.isFinite(seconds)) rows.push(["Took", durationText(seconds / 1000)])
    if (Number.isSafeInteger(last.exit_code)) rows.push(["Exit code", String(last.exit_code)])
  } else {
    rows.push(["Last run", missing("Not run yet")])
  }
  const parts = [head, element("p", "sys-kind", job.kind), facts(rows)]
  if (last) {
    const reasons = codeList(last.error_codes, runCodeTexts)
    if (reasons) parts.push(reasons)
  }
  if (count(job.consecutive_failures) >= 3) parts.push(caution("The last " + job.consecutive_failures + " runs did not finish. The codes above say why."))
  if (active && Number.isSafeInteger(active.id)) parts.push(runView(job, active).node)
  const actions = jobActions(job, active)
  for (const control of actions.querySelectorAll("button")) control.dataset.home = heading.id
  if (actions.childElementCount) parts.push(actions)
  const status = commandStatus("job:" + job.kind, job.last_command)
  if (status) parts.push(element("p", "sys-small sys-command-status" + (status.refused ? " error" : ""), status.text))
  parts.push(historyView(job))
  node.replaceChildren(...parts)
}

function jobActions(job, active) {
  const actions = element("div", "sys-actions")
  const allowed = new Set(list(job.actions))
  const schedule = isObject(job.schedule) ? job.schedule : null
  const params = paramFields(job)
  if (allowed.has("run_now") && !kindsWithoutRunButton.has(job.kind)) {
    const run = button(params.length ? "Run now…" : "Run now", "job:" + job.kind + ":run_now")
    run.addEventListener("click", () => runNow(job, run))
    actions.append(run)
  }
  if (schedule && allowed.has("pause") && schedule.paused !== true && schedule.enabled !== false) {
    const pause = button("Pause schedule", "job:" + job.kind + ":pause")
    pause.addEventListener("click", () => sendJobCommand(job, "pause", {}, pause))
    actions.append(pause)
  }
  if (schedule && allowed.has("resume") && schedule.paused === true) {
    const resume = button("Resume schedule", "job:" + job.kind + ":resume")
    resume.addEventListener("click", () => sendJobCommand(job, "resume", {}, resume))
    actions.append(resume)
  }
  if (schedule && job.schedulable !== false) {
    const edit = button("Edit schedule", "job:" + job.kind + ":schedule")
    edit.addEventListener("click", () => openScheduleDialog(job, edit))
    actions.append(edit)
  }
  if (active && allowed.has("cancel") && active.state !== "cancelling") {
    const cancel = button("Cancel run…", "job:" + job.kind + ":cancel")
    cancel.addEventListener("click", () => openConfirm({
      title: "Cancel " + jobName(job.kind).toLowerCase() + "?",
      detail: "The job stops at the next clean stopping point. Work it has finished is kept; the rest is done on the next run. Stopping can take up to a minute and a half.",
      confirmLabel: "Cancel the run",
      cancelLabel: "Keep running",
      run: () => sendJobCommand(job, "cancel", {}),
    }, cancel))
    actions.append(cancel)
  }
  return actions
}

// Jobs whose run needs a confirmation first, with the sentence that explains it.
const runConfirmations = new Map([
  ["receiver.rotate_token", ["Make a new upload token?", "The old token stops working once the receiver restarts. Until the new token is entered on the iPad, its uploads are refused.", "Make a new token"]],
  ["receiver.renew_certificate", ["Make a new receiver certificate?", "The receiver restarts with a new certificate. The iPad must trust the new certificate (sync-ca.cer) before it can send again.", "Make a new certificate"]],
])

function runNow(job, control) {
  if (paramFields(job).length) {
    openRunDialog(job, control, {})
    return
  }
  const confirmation = runConfirmations.get(job.kind)
  if (confirmation) {
    openConfirm({ title: confirmation[0], detail: confirmation[1], confirmLabel: confirmation[2], run: () => sendJobCommand(job, "run_now", {}) }, control)
    return
  }
  sendJobCommand(job, "run_now", {}, control)
}

async function sendJobCommand(job, action, params, control) {
  const key = "job:" + job.kind
  if (!hold(control)) return
  try {
    const answer = await request("/jobs/" + encodeURIComponent(job.kind) + "/commands", jsonOptions("POST", { action, params }))
    sentCommands.set(key, { id: Number.isSafeInteger(answer?.command_id) ? answer.command_id : null, action, sentAt: Date.now() })
    const verb = { run_now: "Run now", pause: "Pause", resume: "Resume", cancel: "Cancel" }[action]
    announceFresh(verb + ": request sent for " + jobName(job.kind) + ".")
  } catch (error) {
    sentCommands.set(key, { id: null, action, sentAt: Date.now(), refused: errorText(error) })
    announceFresh(errorText(error))
    if (!control) throw error
  } finally {
    release(control)
    if (overview) render()
  }
  scheduleOverview(0)
}

// ----- Run progress and log tail -------------------------------------------------------------

function runView(job, run) {
  let view = runViews.get(run.id)
  if (!view) {
    const node = element("div", "sys-run")
    const head = element("p", "sys-run-head")
    const bar = document.createElement("progress")
    bar.className = "sys-bar"
    bar.setAttribute("aria-label", "Progress of " + jobName(job.kind))
    const countsNode = element("div", "sys-run-counts")
    const log = element("details", "sys-log")
    const summary = element("summary", "", "Log")
    const logList = element("ol", "sys-log-list")
    const logEmpty = element("p", "sys-small", "No log lines yet.")
    log.append(summary, logEmpty, logList)
    node.append(head, bar, countsNode, log)
    view = { id: run.id, kind: job.kind, node, head, bar, countsNode, summary, logList, logEmpty, timer: 0, done: false, failures: 0, signature: "" }
    runViews.set(run.id, view)
    drawRun(view, run, null)
    pollRun(view)
  }
  return view
}

async function pollRun(view) {
  view.timer = 0
  if (view.done || !runViews.has(view.id)) return
  if (document.hidden) return
  try {
    const answer = await request("/runs/" + encodeURIComponent(view.id))
    // Design 6: "run, progress, last 200 log lines". Progress may sit beside the run or in it.
    const run = { ...object(answer?.run) }
    if (isObject(answer?.progress)) run.progress = answer.progress
    view.failures = 0
    drawRun(view, run, list(answer?.log))
    if (run.state && !activeStates.has(run.state)) {
      view.done = true
      announceFresh(jobName(view.kind) + ": " + (runStates.get(run.state) ?? "finished") + ".")
      scheduleOverview(0)
      return
    }
  } catch (error) {
    view.failures += 1
    if (error.status === 404) {
      view.done = true
      scheduleOverview(0)
      return
    }
  }
  if (runViews.has(view.id)) view.timer = window.setTimeout(() => pollRun(view), view.failures ? Math.min(30000, runPollMs * 2 ** view.failures) : runPollMs)
}

// The same detail as Overview's Running now block (SYSTEM-LIVE): the step and what it is doing,
// time so far, the estimated finish and the counts.
function drawRun(view, run, log) {
  view.latest = run
  const job = jobByKind(view.kind) ?? { kind: view.kind }
  // The run poll has no params; the caps the run was started with come from the overview.
  const active = isObject(job.active_run) && job.active_run.id === view.id ? job.active_run : {}
  noteProgress({ ...run, id: view.id })
  const model = liveModel(job, { ...active, ...run })
  const pieces = [runStates.get(run.state) ?? "Running", model.line]
  const started = formatTime(run.started_at, clock)
  if (started) pieces.push("started " + started)
  setText(view.head, pieces.join(" · "))
  if (model.bar) {
    view.bar.max = model.bar[1]
    view.bar.value = model.bar[0]
    view.bar.setAttribute("aria-valuetext", model.bar[2])
  } else {
    view.bar.removeAttribute("value")
    view.bar.removeAttribute("aria-valuetext")
  }
  const signature = JSON.stringify([model.elapsed, model.estimate, model.caps, model.counts])
  if (signature !== view.signature) {
    view.signature = signature
    view.countsNode.replaceChildren(...liveFacts(model))
  }
  if (log) drawLog(view, log)
  renderRunning()
}

function drawLog(view, log) {
  const lines = log.filter((line) => isObject(line) && Number.isSafeInteger(line.seq)).slice(-50)
  setText(view.summary, lines.length ? "Log, last " + lines.length + " " + (lines.length === 1 ? "entry" : "entries") : "Log")
  view.logEmpty.hidden = lines.length > 0
  const items = lines.map((line) => {
    const item = element("li", "sys-log-line")
    item.dataset.level = logLevels.has(line.level) ? line.level : "info"
    const at = timeNode(line.at, clock)
    if (at) item.append(at)
    item.append(element("span", "sys-log-level", logLevels.get(line.level) ?? "Info"))
    const lineCode = typeof line.code === "string" && /^[a-z][a-z0-9_.]{0,63}$/.test(line.code) ? line.code : ""
    item.append(lineCode ? element("code", "", lineCode) : element("span", "sys-missing", "Unrecognised entry"))
    const known = lineCode ? runCodeTexts.get(lineCode) : ""
    if (known) item.append(element("span", "sys-log-text", known))
    const entries = countEntries(line.counts)
    if (entries.length) item.append(element("span", "sys-log-counts", entries.map(([key, value]) => key + " " + countText(key, value)).join(" · ")))
    return item
  })
  view.logList.replaceChildren(...items)
}

// ----- Recent runs ---------------------------------------------------------------------------

function historyView(job) {
  let view = historyViews.get(job.kind)
  if (!view) {
    const details = element("details", "sys-history")
    const summary = element("summary", "", "Recent runs")
    const status = element("p", "feedback", "")
    status.setAttribute("role", "status")
    const error = element("p", "feedback error", "")
    error.setAttribute("role", "alert")
    const body = element("div", "sys-table-wrap")
    details.append(summary, status, error, body)
    view = { details, status, error, body, loading: false }
    details.addEventListener("toggle", () => {
      if (details.open) loadHistory(job.kind, view)
    })
    historyViews.set(job.kind, view)
  }
  return view.details
}

async function loadHistory(kind, view) {
  if (view.loading) return
  view.loading = true
  setText(view.status, "Loading recent runs…")
  showError(view.error, null)
  try {
    const answer = await request("/jobs/" + encodeURIComponent(kind) + "/runs?limit=20")
    const runs = list(answer?.runs).filter((run) => isObject(run) && Number.isSafeInteger(run.id))
    setText(view.status, runs.length ? runs.length + (runs.length === 1 ? " run." : " runs, newest first.") : "No runs recorded yet.")
    view.body.replaceChildren(...(runs.length ? [historyTable(runs)] : []))
  } catch (error) {
    setText(view.status, "")
    showError(view.error, error, "Recent runs could not be loaded. Close and open this list to try again.")
  } finally {
    view.loading = false
  }
}

function historyTable(runs) {
  const table = element("table", "sys-table sys-stack")
  const head = element("tr")
  for (const label of ["Started", "How", "Result", "Took", "Exit code", "Codes"]) {
    const th = element("th", "", label)
    th.scope = "col"
    head.append(th)
  }
  const thead = element("thead")
  thead.append(head)
  const tbody = element("tbody")
  for (const run of runs) {
    const row = element("tr")
    const seconds = ((instant(run.finished_at) ?? NaN) - (instant(run.started_at) ?? NaN)) / 1000
    const codes = list(run.error_codes).map(code).filter(Boolean)
    const cells = [
      ["Started", formatTime(run.started_at) || "Not recorded"],
      ["How", triggers.get(run.trigger) ?? "Not recorded"],
      ["Result", runStates.get(run.state) ?? "State not known"],
      ["Took", Number.isFinite(seconds) ? durationText(seconds) : activeStates.has(run.state) ? "Still running" : "Not recorded"],
      ["Exit code", Number.isSafeInteger(run.exit_code) ? String(run.exit_code) : "None"],
    ]
    for (const [label, text] of cells) {
      const cell = element("td", "", text)
      cell.dataset.label = label
      row.append(cell)
    }
    const codeCell = element("td")
    codeCell.dataset.label = "Codes"
    if (codes.length) {
      const ul = codeList(codes, runCodeTexts)
      codeCell.append(ul)
    } else {
      codeCell.textContent = "None"
    }
    row.append(codeCell)
    tbody.append(row)
  }
  table.append(thead, tbody)
  return table
}

// ----- Dialogs -------------------------------------------------------------------------------

function openDialog(dialog, from, focusTarget) {
  opener = from
  if (!dialog.open) dialog.showModal()
  focusTarget.focus()
}

// Focus goes back to the control that opened the dialog, or to the same control if the list
// was redrawn meanwhile, or to the first heading shown on the tab (for example "Set-up" once
// the last step is done and the steps are gone), or to the page heading.
function closeDialog(dialog) {
  if (dialog.open) dialog.close()
  let target = usable(opener) ? opener : null
  if (!target && opener?.dataset?.key) target = document.querySelector(`[data-key="${CSS.escape(opener.dataset.key)}"]`)
  if (!usable(target) && opener?.dataset?.home) target = byId(opener.dataset.home)
  if (!usable(target)) target = [...(tabs.find((item) => !item.panel.hidden)?.panel.querySelectorAll("h2") ?? [])].find(usable) ?? null
  ;(usable(target) ? target : byId("page-title")).focus()
}

for (const [dialogId, cancelId, onClose] of [
  ["confirm-dialog", "confirm-no", null],
  ["run-dialog", "run-cancel", null],
  ["schedule-dialog", "schedule-cancel", null],
  ["recovery-dialog", "recovery-close", () => { resetRecoveryDialog(); loadOverview() }],
  ["restore-dialog", "restore-cancel", () => { byId("restore-key").value = "" }],
]) {
  const dialog = byId(dialogId)
  if (cancelId !== "recovery-close") {
    byId(cancelId).addEventListener("click", () => {
      onClose?.()
      closeDialog(dialog)
    })
  }
  // Escape closes the dialog; focus goes back to the button that opened it.
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault()
    onClose?.()
    closeDialog(dialog)
  })
}

let confirming = null

// Removals, cancels and replacements use the red button; the rest the filled one. Focus starts
// on the safe choice.
function openConfirm(options, from) {
  confirming = options
  const yes = byId("confirm-yes")
  setText(byId("confirm-title"), options.title)
  setText(byId("confirm-detail"), options.detail)
  byId("confirm-more").replaceChildren(...(options.more ?? []).map((line) => element("p", "", line)))
  // An optional typed confirmation (options.typed {label, words}): nothing runs until it matches.
  const typed = byId("confirm-typed")
  byId("confirm-typed-field").hidden = !options.typed
  setText(byId("confirm-typed-label"), options.typed ? options.typed.label : "")
  setText(byId("confirm-typed-error"), "")
  typed.value = ""
  typed.removeAttribute("aria-invalid")
  setText(yes, options.confirmLabel)
  yes.className = options.danger === false ? "primary" : "danger"
  setText(byId("confirm-no"), options.cancelLabel ?? "Cancel")
  showError(byId("confirm-error"), null)
  release(yes)
  openDialog(byId("confirm-dialog"), from, byId("confirm-no"))
}

byId("confirm-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  const yes = byId("confirm-yes")
  if (!confirming || yes.getAttribute("aria-busy") === "true") return
  if (confirming.typed) {
    const input = byId("confirm-typed")
    // Compared without case and extra spaces, as on the Ask me page.
    if (input.value.trim().replace(/\s+/g, " ").toLowerCase() !== confirming.typed.words) {
      setText(byId("confirm-typed-error"), "Type \"" + confirming.typed.words + "\" to confirm. Nothing was changed.")
      input.setAttribute("aria-invalid", "true")
      input.focus()
      return
    }
    setText(byId("confirm-typed-error"), "")
    input.removeAttribute("aria-invalid")
  }
  if (!hold(yes)) return
  try {
    await confirming.run()
    confirming = null
    closeDialog(byId("confirm-dialog"))
  } catch (error) {
    showError(byId("confirm-error"), error)
  } finally {
    release(yes)
  }
})

// Run now with options: the fields come from the job's params_schema (int or enum only).
function paramFields(job) {
  const fields = []
  for (const [name, spec] of Object.entries(object(job.params_schema))) {
    if (!namePattern.test(name) || !isObject(spec)) continue
    if (spec.type === "int" && Number.isSafeInteger(spec.min) && Number.isSafeInteger(spec.max) && spec.min <= spec.max) {
      const fallback = Number.isSafeInteger(spec.default) && spec.default >= spec.min && spec.default <= spec.max ? spec.default : spec.min
      const optional = optionalParams.has(name)
      fields.push({ name, type: "int", min: spec.min, max: spec.max, value: optional ? "" : fallback, optional })
    } else if (spec.type === "enum") {
      const values = list(spec.values).filter((value) => typeof value === "string" && namePattern.test(value))
      if (values.length) fields.push({ name, type: "enum", values, value: values.includes(spec.default) ? spec.default : values[0] })
    }
  }
  return fields
}

let runJob = null
let runFields = []

function openRunDialog(job, from, options) {
  runJob = job
  runFields = paramFields(job)
  setText(byId("run-title"), options.first ? "Start the first research run" : "Run " + jobName(job.kind).toLowerCase() + " now")
  setText(byId("run-note"), options.first
    ? "The first run fills in papers from past years. It can take several hours and runs in the background; this page shows its progress under Jobs."
    : "Choose the options for this run.")
  setText(byId("run-start"), options.first ? "Start first run" : "Start")
  const nodes = runFields.map((field) => {
    const wrap = element("div", "field")
    const id = "run-param-" + field.name
    const label = element("label", "", paramNames.get(field.name) ?? field.name)
    label.htmlFor = id
    let input
    if (field.type === "int") {
      input = document.createElement("input")
      input.type = "number"
      input.inputMode = "numeric"
      input.min = String(field.min)
      input.max = String(field.max)
      input.step = "1"
      input.value = String(field.value)
      const range = "From " + numberFormat.format(field.min) + " to " + numberFormat.format(field.max) + "."
      const hint = element("p", "hint", field.optional ? "Leave blank for no limit. " + range : range)
      hint.id = id + "-hint"
      input.setAttribute("aria-describedby", hint.id + " " + id + "-error")
      wrap.append(label, input, hint)
    } else {
      input = document.createElement("select")
      for (const value of field.values) {
        const option = element("option", "", enumNames.get(value) ?? value)
        option.value = value
        input.append(option)
      }
      input.value = field.value
      input.setAttribute("aria-describedby", id + "-error")
      wrap.append(label, input)
    }
    input.id = id
    input.addEventListener("input", updateEstimate)
    const fieldError = element("p", "field-error")
    fieldError.id = id + "-error"
    wrap.append(fieldError)
    return wrap
  })
  byId("run-fields").replaceChildren(...nodes)
  showError(byId("run-error"), null)
  byId("run-start").disabled = false
  updateEstimate()
  openDialog(byId("run-dialog"), from, byId("run-title"))
}

const runLimitsRefused = "The dashboard did not accept these options, so nothing was started. Check the limits, or leave them blank for no limit."

// RESEARCH_LAYER 6.6: the estimated backfill spend, given by the server per number of years.
function updateEstimate() {
  const line = byId("run-estimate")
  const input = byId("run-param-backfill_years")
  if (!runJob || runJob.kind !== "research.daily" || !input) {
    setText(line, "")
    return
  }
  const years = Number(input.value)
  const estimate = list(object(overview?.setup).backfill_estimates).find((item) => isObject(item) && item.years === years)
  const amount = estimate ? money(estimate.usd) : ""
  setText(line, amount
    ? "Estimated AI spend for " + years + (years === 1 ? " year" : " years") + ": about " + amount + ". It counts towards the spending caps, so a long backfill may take more than one day."
    : "No spend estimate is available for this choice.")
}

byId("run-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  if (!runJob) return
  const params = {}
  let firstInvalid = null
  for (const field of runFields) {
    const input = byId("run-param-" + field.name)
    const fieldError = byId("run-param-" + field.name + "-error")
    let ok = true
    if (field.type === "int" && field.optional && input.value.trim() === "") {
      // Blank: no limit, and nothing is sent for it.
      setText(fieldError, "")
      input.removeAttribute("aria-invalid")
      continue
    } else if (field.type === "int") {
      const value = input.value.trim()
      const number = /^-?[0-9]{1,9}$/.test(value) ? Number(value) : NaN
      ok = Number.isSafeInteger(number) && number >= field.min && number <= field.max
      if (ok) params[field.name] = number
      setText(fieldError, ok ? "" : "Enter a whole number from " + field.min + " to " + field.max + "." + (field.optional ? " Or leave it blank for no limit." : ""))
    } else {
      ok = field.values.includes(input.value)
      if (ok) params[field.name] = input.value
      setText(fieldError, ok ? "" : "Choose one of the options.")
    }
    if (ok) input.removeAttribute("aria-invalid")
    else input.setAttribute("aria-invalid", "true")
    if (!ok && !firstInvalid) firstInvalid = input
  }
  if (firstInvalid) {
    firstInvalid.focus()
    return
  }
  const start = byId("run-start")
  if (!hold(start)) return
  try {
    await sendJobCommand(runJob, "run_now", params)
    closeDialog(byId("run-dialog"))
  } catch (error) {
    const limits = runFields.filter((field) => field.optional && field.name in params)
    if (error?.status === 422 && error.code === "invalid_params" && limits.length) {
      // The server checks the limits too (jobs.validate_params); the dialog stays open.
      byId("run-error").removeAttribute("data-storage-line")
      setText(byId("run-error"), runLimitsRefused)
      byId("run-param-" + limits[0].name).focus()
    } else {
      showError(byId("run-error"), error)
    }
  } finally {
    release(start)
  }
})

// Schedule editor. Weekdays are a bit mask: bit 0 is Monday, bit 6 is Sunday.
let scheduleJob = null

byId("schedule-days").replaceChildren(...dayLongNames.map((day, index) => {
  const label = element("label", "sys-check")
  const box = document.createElement("input")
  box.type = "checkbox"
  box.id = "schedule-day-" + index
  box.value = String(index)
  label.append(box, " " + day)
  return label
}))

function fillSchedule(job) {
  const schedule = object(job.schedule)
  byId("schedule-enabled").checked = schedule.enabled !== false
  const time = typeof schedule.local_time === "string" ? schedule.local_time.slice(0, 5) : ""
  byId("schedule-time").value = /^[0-2][0-9]:[0-5][0-9]$/.test(time) ? time : ""
  const mask = Number.isSafeInteger(schedule.weekdays) ? schedule.weekdays : 127
  for (let index = 0; index < 7; index += 1) byId("schedule-day-" + index).checked = Boolean(mask & (1 << index))
}

function openScheduleDialog(job, from) {
  scheduleJob = job
  setText(byId("schedule-title"), "Schedule: " + jobName(job.kind))
  setText(byId("schedule-zone"), (zoneFromServer ? "Times are in the system time zone, " : "Times are in this browser's time zone, ") + zone + ". A run missed while the PC was off starts when it is next on, within 20 hours.")
  fillSchedule(job)
  for (const id of ["schedule-time-error", "schedule-days-error"]) setText(byId(id), "")
  byId("schedule-time").removeAttribute("aria-invalid")
  showError(byId("schedule-error"), null)
  openDialog(byId("schedule-dialog"), from, byId("schedule-title"))
}

byId("schedule-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  if (!scheduleJob) return
  const enabled = byId("schedule-enabled").checked
  const time = byId("schedule-time").value
  let weekdays = 0
  for (let index = 0; index < 7; index += 1) if (byId("schedule-day-" + index).checked) weekdays |= 1 << index
  const timeOk = /^[0-2][0-9]:[0-5][0-9]$/.test(time)
  setText(byId("schedule-time-error"), timeOk ? "" : requestTexts.get("invalid_time"))
  if (timeOk) byId("schedule-time").removeAttribute("aria-invalid")
  else byId("schedule-time").setAttribute("aria-invalid", "true")
  const daysOk = !enabled || weekdays > 0
  setText(byId("schedule-days-error"), daysOk ? "" : requestTexts.get("invalid_weekdays"))
  if (!timeOk) {
    byId("schedule-time").focus()
    return
  }
  if (!daysOk) {
    byId("schedule-day-0").focus()
    return
  }
  const save = byId("schedule-save")
  if (!hold(save)) return
  const job = scheduleJob
  try {
    await request("/jobs/" + encodeURIComponent(job.kind) + "/schedule", jsonOptions("PUT", {
      enabled,
      local_time: time,
      weekdays,
      revision: object(job.schedule).revision,
    }))
    closeDialog(byId("schedule-dialog"))
    announceFresh("Schedule saved for " + jobName(job.kind) + ".")
    loadOverview()
  } catch (error) {
    showError(byId("schedule-error"), error)
    if (error.code === "revision_mismatch") {
      await loadOverview()
      const fresh = jobByKind(job.kind)
      if (fresh) {
        scheduleJob = fresh
        fillSchedule(fresh)
      }
    }
  } finally {
    release(save)
  }
})

// ----- Backups (design 7) --------------------------------------------------------------------

function renderBackups() {
  const backups = object(overview.backups)
  const now = serverNow()
  const newest = instant(backups.newest_at)
  const ageHours = newest === null ? null : Math.floor((now - newest) / 3600000)
  const manual = jobByKind("backup.manual")
  const drill = jobByKind("backup.restore_drill")
  const data = {
    backups,
    ageHours,
    zone,
    manual: [manual?.actions ?? null, Boolean(manual?.active_run), commandBucket("job:backup.manual", manual?.last_command)],
    drill: [drill?.actions ?? null, Boolean(drill?.active_run), commandBucket("job:backup.restore_drill", drill?.last_command)],
    recovery: [overview.recovery ?? null, setupSteps().find((item) => item.step === "recovery_key")?.state ?? null, stepMessages.get("recovery_key") ?? ""],
    restore: overview.restore ?? null,
  }
  renderOnce("backups", data, byId("backups-body"), () => {
    const parts = []
    const sets = count(backups.count)
    // Only a reported count of 0 means no backup; null fields are shown as not reported.
    if (newest === null && sets === 0) parts.push(caution("No backup has been made yet."))
    else if (newest !== null && ageHours > backupAgeHours) parts.push(caution("The newest backup is " + ageText(now - newest) + " old."))
    const rows = []
    if (newest !== null) {
      const value = element("span")
      value.append(timeNode(backups.newest_at), " (" + ageText(now - newest) + " ago)")
      // The newest set's kind and size, when health-worker reports them; nothing otherwise.
      const details = setDetails(list(backups.sets).find((set) => isObject(set) && set.id === "newest"))
      if (details.length) value.append(" · " + details.join(" · "))
      rows.push(["Newest backup", value])
    } else {
      rows.push(["Newest backup", missing(sets === 0 ? "None yet" : "Not reported")])
    }
    const bytes = formatBytes(backups.bytes)
    rows.push(["Backup sets", sets === null ? missing("Not reported") : numberFormat.format(sets) + (bytes ? ", " + bytes : "")])
    const drillAt = timeNode(backups.last_drill_at)
    if (drillAt) {
      const value = element("span")
      value.append(runStates.get(backups.last_drill_state) ?? "State not known", " on ", drillAt)
      rows.push(["Last restore drill", value])
    } else {
      rows.push(["Last restore drill", missing("Not run yet")])
    }
    if (backups.offsite_configured === true) rows.push(["Off-site copy", timeNode(backups.offsite_at) ?? missing("Not copied yet")])
    else if (backups.offsite_configured === false) rows.push(["Off-site copy", missing("No off-site folder set")])
    else rows.push(["Off-site copy", timeNode(backups.offsite_at) ?? missing("Not reported")])
    const free = count(backups.free_bytes)
    rows.push(["Free on the backup drive", free === null ? missing("Not reported") : formatBytes(free)])
    parts.push(facts(rows))
    if (free !== null && free < lowDiskBytes) parts.push(caution("Less than 10 GB is free on the backup drive. Backups stop when there is not room for two more sets."))
    if (backups.last_drill_state && backups.last_drill_state !== "succeeded" && drillAt) parts.push(caution(reasonTexts.get("drill_not_passed")))
    const reasons = codeList(backups.reason_codes, reasonTexts)
    if (reasons) parts.push(reasons)
    const actions = element("div", "sys-actions")
    for (const [job, label, kind] of [[manual, "Back up now", "backup.manual"], [drill, "Run restore drill", "backup.restore_drill"]]) {
      if (!job || !list(job.actions).includes("run_now")) continue
      const control = button(label, "backup:" + kind, kind === "backup.manual" ? "primary" : "")
      if (job.active_run) control.disabled = true
      control.addEventListener("click", () => sendJobCommand(job, "run_now", {}, control))
      actions.append(control)
    }
    if (actions.childElementCount) parts.push(actions)
    for (const [job, label] of [[manual, "Backup"], [drill, "Restore drill"]]) {
      if (!job) continue
      if (job.active_run) parts.push(element("p", "sys-small", label + " in progress. Progress is shown under Jobs."))
      const status = commandStatus("job:" + job.kind, job.last_command)
      if (status) parts.push(element("p", "sys-small sys-command-status" + (status.refused ? " error" : ""), label + ": " + status.text))
    }
    parts.push(recoveryCard())
    if (backups.restore_available === true || restoreIncomplete()) parts.push(restoreCard(backups))
    byId("backups-body").replaceChildren(...parts)
  }, byId("backups-title"))
}

// Backup set kinds (backup_jobs.SET_KINDS) in plain words. An unknown kind is left out.
const setKindTexts = new Map([
  ["scheduled", "scheduled"],
  ["manual", "made by hand"],
  ["pre-migration", "made before a database update"],
  ["pre-update", "made before an update"],
  ["reset", "made before a data reset"],
])

// A set's kind and size as short phrases, each only when reported: [] when neither is.
function setDetails(set) {
  if (!isObject(set)) return []
  const bits = []
  const kind = typeof set.kind === "string" ? setKindTexts.get(set.kind) : undefined
  if (kind) bits.push(kind)
  const size = formatBytes(set.bytes)
  if (size) bits.push(size)
  return bits
}

// Design 7.3: a restore that stopped part-way reports its step code; running it again resumes.
function restoreIncomplete() {
  return object(overview?.restore).state === "incomplete"
}

function restoreCard(backups) {
  const card = element("div", "sys-restore")
  const resume = restoreIncomplete()
  const heading = element("h3", "", resume ? "Resume the restore" : "Restore from backup")
  heading.id = "restore-card-title"
  heading.tabIndex = -1
  card.append(heading)
  card.append(element("p", "hint", resume
    ? "Running the restore again with the same backup set and your recovery key resumes it from the step where it stopped."
    : "The health database is empty, which is how it looks after a Docker reset. You can fill it from a backup set with your recovery key."))
  const sets = list(backups.sets).filter((set) => isObject(set) && typeof set.id === "string" && setIdPattern.test(set.id))
  if (!sets.length) {
    card.append(element("p", "sys-small", "No backup sets were found in the backup folder."))
    return card
  }
  const open = button(resume ? "Resume the restore…" : "Restore from backup…", "backup:restore")
  open.addEventListener("click", () => openRestoreDialog(sets, open))
  const actions = element("div", "sys-actions")
  actions.append(open)
  card.append(actions)
  return card
}

function openRestoreDialog(sets, from) {
  const select = byId("restore-set")
  // CONT-09 lists one set, "newest": the newest set in the backup folder, chosen when the
  // restore starts. Other ids (a later per-set list) keep their date, kind and size.
  select.replaceChildren(...sets.map((set) => {
    const when = formatTime(set.at)
    const bits = set.id === "newest" ? ["Newest backup set" + (when ? ", made " + when : "")] : [when || "Date not recorded"]
    bits.push(...setDetails(set))
    const option = element("option", "", bits.join(" · "))
    option.value = set.id
    return option
  }))
  byId("restore-key").value = ""
  setText(byId("restore-key-error"), "")
  byId("restore-key").removeAttribute("aria-invalid")
  showError(byId("restore-error"), null)
  openDialog(byId("restore-dialog"), from, byId("restore-title"))
}

byId("restore-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  const input = byId("restore-key")
  const problem = recoveryProblem(input.value)
  const key = problem ? null : canonicalRecovery(input.value)
  if (key === null) {
    const typed = cleanRecovery(input.value) !== ""
    // The field is cleared, so the owner types the whole key again.
    input.value = ""
    setText(byId("restore-key-error"), (problem || "Type all 13 groups of five characters.") + (typed ? " Type it again." : ""))
    input.setAttribute("aria-invalid", "true")
    input.focus()
    return
  }
  setText(byId("restore-key-error"), "")
  input.removeAttribute("aria-invalid")
  const start = byId("restore-start")
  if (!hold(start)) return
  // Design 6 and 7.3: the key goes only to POST restore/key (the keyin channel), never into
  // command params; the job is then started with the chosen set.
  const body = JSON.stringify({ key })
  const setId = byId("restore-set").value
  input.value = ""
  try {
    await request("/restore/key", { method: "POST", headers: { "Content-Type": "application/json" }, body })
    const job = jobByKind("restore.into_empty") ?? { kind: "restore.into_empty" }
    await sendJobCommand(job, "run_now", { set_id: setId })
    closeDialog(byId("restore-dialog"))
    announceFresh("Restore started. The dashboard restarts when it has finished; this page reconnects by itself.")
    scheduleOverview(0)
  } catch (error) {
    if (["recovery_key_mismatch", "recovery_key_format", "recovery_key_check"].includes(error.code)) {
      setText(byId("restore-key-error"), requestTexts.get(error.code))
      input.setAttribute("aria-invalid", "true")
      input.focus()
    } else {
      showError(byId("restore-error"), error)
    }
  } finally {
    release(start)
  }
})

// ----- Storage (design 4.8) ------------------------------------------------------------------

const databaseNames = new Map([
  ["phi_local", "Health database"],
  ["phi_research", "Research database"],
  ["phi_ops", "Control database"],
])

function renderStorage() {
  // The overview may give storage as null (not measured by this build): every row then says
  // "Not reported", never a size of zero.
  const data = object(overview.storage)
  renderOnce("storage", [data, zone], byId("storage-body"), () => {
    const rows = []
    const sizes = new Map(list(data.databases).filter(isObject).map((item) => [item.name, item.bytes]))
    for (const [name, label] of databaseNames) {
      const size = formatBytes(sizes.get(name))
      rows.push([label, size || missing("Not reported")])
    }
    const points = count(data.qdrant_points)
    rows.push(["Search index passages", points === null ? missing("Not reported") : numberFormat.format(points)])
    rows.push(["Search index size", formatBytes(data.qdrant_bytes) || missing("Not reported")])
    rows.push(["Search model files", formatBytes(data.models_bytes) || missing("Not reported")])
    const free = count(data.docker_free_bytes)
    rows.push(["Free on the Docker disk", free === null ? missing("Not reported") : formatBytes(free)])
    rows.push(["Measured", timeNode(data.measured_at) ?? missing("Not reported")])
    const parts = [facts(rows)]
    if (free !== null && free < lowDiskBytes) parts.push(caution("Less than 10 GB is free on the Docker disk. Free some space in Docker Desktop or on the system drive."))
    byId("storage-body").replaceChildren(...parts)
  }, byId("storage-title"))
}

// ----- OpenRouter keys (design 5.3) ----------------------------------------------------------

let secretsTimer = 0
let secretsTries = 0

// The label OpenRouter keeps for a key: plain text, shortened, with control characters removed.
function keyLabel(item) {
  if (item?.set !== true || typeof item.label !== "string") return ""
  const label = item.label.replace(/[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]/g, "").trim()
  return label.length > 60 ? label.slice(0, 59) + "…" : label
}

// Design 4.10: a "key changed" notice when set_at or the label differs from what this page last
// showed. Changes made from this page are not noticed; the check that follows a save may change
// the label too, so a key saved here is quiet until its check has finished.
const keySeen = new Map()
const keyChanges = new Map()
const ownKeyWrites = new Set()

function keyMark(item) {
  return JSON.stringify([item.set === true, item.set === true ? String(item.set_at ?? "") : "", keyLabel(item)])
}

function noteKeyChanges() {
  for (const item of secrets) {
    const mark = keyMark(item)
    const before = keySeen.get(item.name)
    if (ownKeyWrites.has(item.name)) {
      if (item.verify_code !== "pending") ownKeyWrites.delete(item.name)
      keyChanges.delete(item.name)
    } else if (before !== undefined && before !== mark) {
      keyChanges.set(item.name, item)
    }
    keySeen.set(item.name, mark)
  }
  renderKeyChanges()
}

function renderKeyChanges() {
  const box = byId("keys-changed")
  const data = [...keyChanges.values()].map((item) => [item.name, keyMark(item)])
  renderOnce("key-changes", data, box, () => {
    box.replaceChildren(...[...keyChanges.values()].map((item) => {
      const title = keyInfo.get(item.name)[0].replace(" (optional)", "")
      const notice = element("div", "caution sys-banner")
      notice.append(element("p", "sys-banner-title", "Key changed"))
      let text
      if (item.set !== true) {
        text = "The " + title.toLowerCase() + " was removed since this page last showed it."
      } else {
        const setAt = formatTime(item.set_at, dateOnly)
        const label = keyLabel(item)
        text = "The " + title.toLowerCase() + " changed since this page last showed it." + (setAt ? " It was set on " + setAt + "." : "") + (label ? " Its label at OpenRouter is now " + label + "." : "")
      }
      notice.append(element("p", "", text + " If you did not change it, check your keys at openrouter.ai."))
      const ok = button("OK", "key-changed:" + item.name)
      ok.dataset.home = "keys-title"
      ok.addEventListener("click", () => {
        keyChanges.delete(item.name)
        renderKeyChanges()
        byId("keys-title").focus()
      })
      notice.append(ok)
      return notice
    }))
  }, byId("keys-title"))
  renderOverview()
}

async function loadSecrets() {
  window.clearTimeout(secretsTimer)
  if (!secretsLoaded) setText(byId("keys-status"), "Loading the key list…")
  try {
    const answer = await request("/secrets")
    secrets = list(answer?.secrets).filter((item) => isObject(item) && keyInfo.has(item.name))
    noteKeyChanges()
    secretsLoaded = true
    setText(byId("keys-status"), secrets.length ? "" : "No OpenRouter keys are used by this build.")
    showError(byId("keys-error"), null)
    byId("keys-retry").hidden = true
    renderKeys()
    if (overview) renderSpend()
    if (secrets.some((item) => item.verify_code === "pending") && secretsTries < keysPendingTries) {
      secretsTries += 1
      secretsTimer = window.setTimeout(loadSecrets, keysPendingMs)
    }
  } catch (error) {
    setText(byId("keys-status"), "")
    showError(byId("keys-error"), error, "The key list could not be loaded.")
    byId("keys-retry").hidden = false
  }
}

byId("keys-retry").addEventListener("click", () => {
  byId("keys-retry").hidden = true
  loadSecrets()
})

// One card per key, built once, so a half-typed key is never wiped by a refresh.
function renderKeys() {
  const listNode = byId("keys-list")
  const names = [...keyInfo.keys()].filter((name) => secrets.some((item) => item.name === name))
  for (const name of names) {
    if (!keyCards.has(name)) keyCards.set(name, buildKeyCard(name))
    const card = keyCards.get(name)
    if (card.node.parentNode !== listNode) listNode.append(card.node)
    updateKeyCard(card, secrets.find((item) => item.name === name))
  }
  for (const [name, card] of keyCards) {
    if (names.includes(name)) continue
    card.node.remove()
    keyCards.delete(name)
  }
}

function buildKeyCard(name) {
  const [title, purpose] = keyInfo.get(name)
  const id = "key-" + name
  const node = element("form", "health-card sys-card sys-form")
  node.noValidate = true
  node.setAttribute("aria-labelledby", id + "-title")
  const heading = element("h3", "", title)
  heading.id = id + "-title"
  heading.tabIndex = -1
  const state = element("p", "sys-key-state")
  const labelLine = element("p", "sys-small sys-key-label")
  labelLine.hidden = true
  const check = element("p", "sys-small")
  const field = element("div", "field")
  const label = element("label", "", "Paste a new key")
  label.htmlFor = id + "-value"
  const input = document.createElement("input")
  input.type = "password"
  input.id = id + "-value"
  input.autocomplete = "off"
  input.spellcheck = false
  input.setAttribute("autocapitalize", "off")
  input.setAttribute("aria-describedby", id + "-error")
  const fieldError = element("p", "field-error")
  fieldError.id = id + "-error"
  field.append(label, input, fieldError)
  const save = element("button", "", "Save key")
  save.type = "submit"
  save.dataset.key = id + ":save"
  const remove = button("Remove key…", id + ":remove")
  const actions = element("div", "sys-actions")
  actions.append(save, remove)
  const status = element("p", "feedback")
  status.setAttribute("role", "status")
  const problem = element("p", "feedback error")
  problem.setAttribute("role", "alert")
  node.append(heading, element("p", "hint", purpose), state, labelLine, check, field, actions, status, problem)
  const card = { name, node, heading, state, label: labelLine, check, input, fieldError, save, remove, status, problem, item: null }
  node.addEventListener("submit", (event) => {
    event.preventDefault()
    saveKey(card)
  })
  remove.addEventListener("click", () => openConfirm({
    title: "Remove the " + title.replace(" (optional)", "").toLowerCase() + "?",
    detail: purpose + " Without a key that stops until a new key is saved. The key is deleted from this PC only; it stays active at OpenRouter until you remove it there.",
    confirmLabel: "Remove key",
    run: async () => {
      ownKeyWrites.add(name)
      await request("/secrets/" + encodeURIComponent(name), { method: "DELETE" })
      setText(card.status, "Key removed.")
      await loadSecrets()
      // The Remove button is gone now; focus goes to the key field of the same card.
      opener = card.input
    },
  }, remove))
  return card
}

function updateKeyCard(card, item) {
  card.item = item
  const setAt = formatTime(item.set_at, dateOnly)
  setText(card.state, item.set === true ? (setAt ? "Set on " + setAt + "." : "Set.") : "Not set.")
  card.state.dataset.set = String(item.set === true)
  const pieces = []
  if (item.set === true) {
    const verify = code(item.verify_code)
    const checked = formatTime(item.verified_at)
    if (verify) pieces.push(verifyTexts.get(verify) ?? general + " (" + verify + ")")
    else pieces.push("Not checked yet.")
    if (checked && verify !== "pending") pieces.push("Checked " + checked + ".")
    const left = money(item.limit_remaining_usd)
    if (item.unlimited === true) pieces.push("This key has no limit at OpenRouter; you can set one at openrouter.ai.")
    else if (left) pieces.push("Credit left on the key: " + left + ".")
  }
  setText(card.check, pieces.join(" "))
  const label = keyLabel(item)
  setText(card.label, label ? "Label at OpenRouter: " + label : "")
  card.label.hidden = !label
  card.check.hidden = pieces.length === 0
  if (card.remove.hidden !== (item.set !== true)) {
    const hadFocus = document.activeElement === card.remove
    card.remove.hidden = item.set !== true
    if (hadFocus && card.remove.hidden) card.input.focus()
  }
  setText(card.save, item.set === true ? "Replace key" : "Save key")
}

async function saveKey(card) {
  // The typed value is read once, the field is cleared at once, and the value is never shown,
  // logged or put into a message.
  const value = card.input.value.trim()
  card.input.value = ""
  setText(card.status, "")
  showError(card.problem, null)
  if (!openRouterKey.test(value)) {
    setText(card.fieldError, value ? "This does not look like an OpenRouter key; they start with sk-or-v1-. Nothing was saved. Paste it again." : "Paste a key first.")
    card.input.setAttribute("aria-invalid", "true")
    card.input.focus()
    return
  }
  setText(card.fieldError, "")
  card.input.removeAttribute("aria-invalid")
  if (!hold(card.save)) return
  try {
    ownKeyWrites.add(card.name)
    await request("/secrets/" + encodeURIComponent(card.name), jsonOptions("PUT", { value }))
    setText(card.status, "Saved. It is checked with OpenRouter next.")
    secretsTries = 0
    await loadSecrets()
    loadOverview()
  } catch (error) {
    if (error.code === "invalid_format" || error.code === "too_long") {
      setText(card.fieldError, requestTexts.get(error.code))
      card.input.setAttribute("aria-invalid", "true")
      card.input.focus()
    } else {
      showError(card.problem, error, "The key was not saved. Try again in a moment.")
    }
  } finally {
    release(card.save)
  }
}

// ----- Spend (design 4.9 and 6) --------------------------------------------------------------

// Spend days are UTC days, as the caps count them (CONT-09 `"day": "utc"`). Returns when the
// next UTC midnight is on this page's clock, or "" when the page shows UTC itself.
function utcMidnightText() {
  if (["UTC", "Etc/UTC", "Etc/GMT", "GMT"].includes(zone)) return ""
  const day = 86400000
  const next = (Math.floor(serverNow() / day) + 1) * day
  return makeFormat({ hour: "numeric", minute: "2-digit" }).format(next)
}

function renderSpend() {
  const reported = isObject(overview.spend)
  const spend = object(overview.spend)
  const keys = list(secrets).map((item) => [item.name, item.set, item.limit_remaining_usd, item.unlimited, item.verified_at])
  const midnight = utcMidnightText()
  renderOnce("spend", [reported, spend, keys, zone, midnight], byId("spend-body"), () => {
    const features = list(spend.features).filter((item) => isObject(item) && code(item.feature))
    const parts = []
    if (!reported) {
      // The research spend records could not be read: no amount is shown, not even zero.
      parts.push(element("p", "sys-empty", "AI spend is not reported right now, so no amounts are shown. This page tries again by itself."))
    } else if (!features.length) {
      parts.push(element("p", "sys-empty", "No AI spend has been recorded yet."))
    } else {
      const table = element("table", "sys-table sys-stack")
      const head = element("tr")
      for (const label of ["Feature", "Today", "This month", "Cap"]) {
        const th = element("th", "", label)
        th.scope = "col"
        head.append(th)
      }
      const thead = element("thead")
      thead.append(head)
      const tbody = element("tbody")
      for (const item of features) tbody.append(spendRow(spendFeatures.get(item.feature) ?? "Other AI use", item.today_usd, item.month_usd, capText(item)))
      const totals = object(spend.totals)
      const caps = object(spend.caps)
      if ("today_usd" in totals || "month_usd" in totals) {
        const capLine = [money(caps.daily_usd) && money(caps.daily_usd) + " a day", money(caps.monthly_usd) && money(caps.monthly_usd) + " a month"].filter(Boolean).join(", ")
        const row = spendRow("Research AI total, against the overall caps", totals.today_usd, totals.month_usd, capLine || "No cap set")
        row.className = "sys-total"
        tbody.append(row)
      }
      table.append(thead, tbody)
      const wrap = element("div", "sys-table-wrap")
      wrap.append(table)
      parts.push(wrap)
      const dayText = "Today and this month are counted in UTC, as the spending caps are, so a new day starts at midnight UTC" + (midnight ? ", which is " + midnight + " in " + zone : "") + "."
      parts.push(element("p", "sys-small", dayText + " Ask me is not counted in the overall caps. A cost shown as not recorded was not kept by the feature, so it is not counted as zero."))
    }
    const credit = list(secrets).filter((item) => item.set === true && (item.unlimited === true || money(item.limit_remaining_usd)))
    if (credit.length) {
      parts.push(facts(credit.map((item) => {
        const checked = formatTime(item.verified_at)
        const left = item.unlimited === true ? "No limit" : money(item.limit_remaining_usd)
        return ["Credit left: " + keyInfo.get(item.name)[0].replace(" (optional)", ""), left + (checked ? ", checked " + checked : "")]
      })))
    }
    byId("spend-body").replaceChildren(...parts)
  }, byId("spend-title"))
}

function capText(item) {
  const cap = money(item.cap_usd)
  if (cap) return cap + (item.cap_period === "month" ? " a month" : " a day")
  if (item.feature === "askme") return "No cap set"
  if (item.in_overall_caps === true) return "Overall caps"
  return "No cap set"
}

function spendRow(label, today, month, cap) {
  const row = element("tr")
  const th = element("th", "", label)
  th.scope = "row"
  row.append(th)
  for (const [name, value] of [["Today", today], ["This month", month]]) {
    const cell = element("td")
    cell.dataset.label = name
    const text = money(value)
    cell.append(text ? document.createTextNode(text) : missing("Not recorded"))
    row.append(cell)
  }
  const capCell = element("td", "", cap)
  capCell.dataset.label = "Cap"
  row.append(capCell)
  return row
}

const capFields = [["cap-daily", "daily_usd"], ["cap-monthly", "monthly_usd"], ["cap-ask", "ask_daily_usd"]]

for (const [id] of capFields) byId(id).addEventListener("input", () => { capsDirty = true })

function syncCapsForm() {
  if (capsDirty) return
  const caps = object(object(overview.spend).caps)
  for (const [id, name] of capFields) {
    const input = byId(id)
    if (document.activeElement === input) continue
    const value = typeof caps[name] === "string" && /^[0-9]{1,6}(\.[0-9]{1,8})?$/.test(caps[name]) ? Number(caps[name]).toFixed(2) : ""
    if (input.value !== value) input.value = value
  }
}

byId("caps-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  const body = {}
  let firstInvalid = null
  for (const [id, name] of capFields) {
    const input = byId(id)
    const value = input.value.trim().replace(/^\$/, "")
    const ok = moneyInput.test(value)
    setText(byId(id + "-error"), ok ? "" : requestTexts.get("cap_invalid"))
    if (ok) {
      input.removeAttribute("aria-invalid")
      body[name] = Number(value).toFixed(2)
    } else {
      input.setAttribute("aria-invalid", "true")
      firstInvalid ??= input
    }
  }
  setText(byId("caps-status"), "")
  showError(byId("caps-error"), null)
  if (firstInvalid) {
    firstInvalid.focus()
    return
  }
  const save = byId("caps-save")
  if (!hold(save)) return
  try {
    await request("/settings/spend", jsonOptions("PUT", body))
    capsDirty = false
    setText(byId("caps-status"), "Caps saved.")
    loadOverview()
  } catch (error) {
    if (error.code === "cap_order") {
      setText(byId("cap-daily-error"), requestTexts.get("cap_order"))
      byId("cap-daily").setAttribute("aria-invalid", "true")
      byId("cap-daily").focus()
    } else {
      showError(byId("caps-error"), error, "The caps were not saved. Try again in a moment.")
    }
  } finally {
    release(save)
  }
})

// ----- Ask me sending limits (design 4.10, M1 and N5) ----------------------------------------
// One owner: askme_setting in phi_local, behind GET and PUT /v1/askme/velocity (lead decision).
// Last-hour spend still comes from overview.spend.askme.

const velocityPath = "/v1/askme/velocity"
const velocityFields = [
  ["vel-gap", "min_seconds", 1, 60],
  ["vel-hour", "per_hour", 1, 600],
  ["vel-alert", "alert_usd_per_hour", 0.01, 1000],
]
const velocityRefreshMs = 60000
let velocity = null
let velocityLoading = false
let velocityLoadedAt = 0
let velocityDirty = false

for (const [id] of velocityFields) byId(id).addEventListener("input", () => { velocityDirty = true })

function wholeIn(value, low, high) {
  return Number.isSafeInteger(value) && value >= low && value <= high
}

async function loadVelocity() {
  if (velocityLoading) return
  velocityLoading = true
  try {
    const answer = await request(velocityPath)
    const value = object(answer)
    velocity = {
      min_seconds: wholeIn(value.min_seconds, 1, 60) ? value.min_seconds : null,
      per_hour: wholeIn(value.per_hour, 1, 600) ? value.per_hour : null,
      alert_usd_per_hour: money(value.alert_usd_per_hour) ? Number(value.alert_usd_per_hour).toFixed(2) : null,
      revision: Number.isSafeInteger(value.revision) ? value.revision : null,
    }
    velocityLoadedAt = Date.now()
    byId("velocity-retry").hidden = true
    if (byId("velocity-error").dataset.load === "true") {
      showError(byId("velocity-error"), null)
      delete byId("velocity-error").dataset.load
    }
  } catch (error) {
    velocity = null
    showError(byId("velocity-error"), error, "The current Ask me sending limits could not be loaded.")
    byId("velocity-error").dataset.load = "true"
    byId("velocity-retry").hidden = false
  } finally {
    velocityLoading = false
  }
  renderSafeguards()
}

byId("velocity-retry").addEventListener("click", () => {
  byId("velocity-retry").hidden = true
  byId("velocity-title").focus()
  loadVelocity()
})

function renderSafeguards() {
  const askme = object(object(overview?.spend).askme)
  const level = velocity?.alert_usd_per_hour ?? null
  const data = [askme.last_hour_usd, askme.alert_last_hour, velocity, zone]
  renderOnce("safeguards", data, byId("velocity-now"), () => {
    const parts = []
    if (velocity) {
      const limits = element("ul", "sys-limits")
      limits.append(
        element("li", "", velocity.min_seconds === null ? "Time between questions: not known." : velocity.min_seconds === 1 ? "At most one question every second." : "At most one question every " + velocity.min_seconds + " seconds."),
        element("li", "", velocity.per_hour === null ? "Questions an hour: not known." : velocity.per_hour === 1 ? "At most 1 question an hour." : "At most " + velocity.per_hour + " questions an hour."),
      )
      parts.push(limits)
    }
    const spent = money(askme.last_hour_usd)
    const line = element("p", "", "Ask me spend in the last hour: ")
    line.append(spent ? spent : missing("Not recorded"), level ? " (alert level " + money(level) + ")." : ".")
    parts.push(line)
    if (askme.alert_last_hour === true && spent) {
      parts.push(caution("Ask me has used " + spent + " in the last hour, above the alert level. This is a notice only: sending carries on within the limits set here."))
    }
    byId("velocity-now").replaceChildren(...parts)
  }, byId("velocity-title"))
  if (!velocityLoading && Date.now() - velocityLoadedAt > velocityRefreshMs && byId("velocity-retry").hidden) loadVelocity()
  if (velocityDirty || !velocity) return
  for (const [id, name] of velocityFields) {
    const input = byId(id)
    if (document.activeElement === input) continue
    const value = velocity[name] === null ? "" : String(velocity[name])
    if (input.value !== value) input.value = value
  }
}

byId("velocity-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  const body = {}
  let firstInvalid = null
  for (const [id, name, low, high] of velocityFields) {
    const input = byId(id)
    const raw = input.value.trim().replace(/^\$/, "")
    const dollars = name === "alert_usd_per_hour"
    const ok = (dollars ? moneyInput.test(raw) : /^[0-9]{1,4}$/.test(raw)) && Number(raw) >= low && Number(raw) <= high
    const range = dollars ? "Enter an amount from $0.01 to $1000, for example 2 or 2.50." : "Enter a whole number from " + low + " to " + high + "."
    setText(byId(id + "-error"), ok ? "" : range)
    if (ok) {
      input.removeAttribute("aria-invalid")
      body[name] = dollars ? Number(raw).toFixed(2) : Number(raw)
    } else {
      input.setAttribute("aria-invalid", "true")
      firstInvalid ??= input
    }
  }
  setText(byId("velocity-status"), "")
  showError(byId("velocity-error"), null)
  delete byId("velocity-error").dataset.load
  if (firstInvalid) {
    firstInvalid.focus()
    return
  }
  if (velocity?.revision === null || velocity?.revision === undefined) {
    setText(byId("velocity-error"), "The current limits have not loaded yet, so nothing was saved. Try again in a moment.")
    if (!velocityLoading) loadVelocity()
    return
  }
  body.revision = velocity.revision
  const save = byId("velocity-save")
  if (!hold(save)) return
  try {
    await request(velocityPath, jsonOptions("PUT", body))
    velocityDirty = false
    velocityLoadedAt = 0
    setText(byId("velocity-status"), "Limits saved. Ask me uses them from its next question.")
    await loadVelocity()
    loadOverview()
  } catch (error) {
    if (error.code === "revision_conflict" || error.status === 409) {
      velocityDirty = false
      velocityLoadedAt = 0
      await loadVelocity()
      setText(byId("velocity-error"), requestTexts.get("revision_conflict"))
      byId("vel-gap").focus()
    } else {
      showError(byId("velocity-error"), error, "The limits were not saved. Try again in a moment.")
    }
  } finally {
    release(save)
  }
})

// ----- Ask me switches (ASK_ME.md 6.5 and 8.1, C8; HS-BATCH-1) ---------------------------------
// GET and PUT /v1/askme/switches with the switches' revision. Turning "Allow Ask me to use your
// health data" on shows GLOBAL_CONSENT_DIALOG word for word, with the R9 text filled with all four
// categories in full, and sends the consent version the server pins to those texts. Turning
// either switch off needs no confirmation.

const askmeSwitchesPath = "/v1/askme/switches"
const askmeConsentVersion = "askme_global_consent_v3"
const askmeConsentTitle = "Allow Ask me to use your health data?"
const askmeConsentBody = "This makes the Use my health data switch available in Ask me. Every conversation still starts with it off, and nothing is sent until you turn it on for a conversation. This is what each question sends when it is on:"
// R9 (OWN_DATA_CONSENT) with {categories} filled in full, in the banner's order, joined with "; ".
const askmeConsentDetail = "For this conversation, each question you send goes to OpenRouter and then to a model provider with a zero-data-retention policy, together with the parts of your records that match it, from: Blood results; Apple Health activity, sleep, heart rate, blood pressure, body measurements and workouts; Medicines, logged doses and journal notes; Profile (age, sex, height, weight, daily goals and training plan) and document text. Up to 4 earlier questions of this conversation and the answers written for them are sent with it. Your question is sent exactly as you typed it. Age and sex are added to blood results only if Include age and sex is ticked. Your name, date of birth, address, document titles and file names are never sent. Known identifiers are removed from notes and document text, and anything that still looks like one is withheld, but names of other people that are not on your Never send these words list can still be sent. If a send fails, it may be tried again, up to 3 attempts in all, possibly with a different provider. This PC cannot verify the providers' policies. OpenRouter states that it screens all requests, including zero-retention ones, for child sexual abuse material and may keep flagged content for review, and that it assigns a topic category to each prompt after separating it from the account. Questions and answers are saved on this PC. You can turn this off at any time; what was already sent cannot be recalled."
const askmeNotes = {
  enabledOn: "On: questions typed on the Ask me page are sent to OpenRouter to be answered.",
  enabledOff: "Off: nothing is sent from Ask me. Saved conversations can still be read and deleted.",
  ownerOn: "On: Use my health data can be turned on in each Ask me conversation. Every conversation still starts with it off.",
  ownerOff: "Off: no Ask me conversation can use your health data.",
  unknown: "This page could not read this setting.",
  sharingStopped: "Sharing is stopped on this PC, so nothing is sent with your health data until sharing is resumed below.",
}

// {enabled, owner_data_enabled, revision}; a switch that is not reported is null, never false.
let askmeSwitches = null
let askmeLoading = false
let askmeSaving = false
// "" while the route answers; "missing" for a build without it (404), which is not asked again.
let askmeAbsent = ""

function askmeFlag(value) {
  return typeof value === "boolean" ? value : null
}

async function loadAskmeSwitches() {
  if (askmeLoading || askmeSaving || askmeAbsent === "missing") return
  askmeLoading = true
  try {
    const answer = object(await request(askmeSwitchesPath))
    askmeSwitches = {
      enabled: askmeFlag(answer.enabled),
      owner_data_enabled: askmeFlag(answer.owner_data_enabled),
      revision: Number.isSafeInteger(answer.revision) ? answer.revision : null,
    }
    askmeAbsent = ""
    setText(byId("askme-load"), "")
    if (byId("askme-error").dataset.load === "true") {
      showError(byId("askme-error"), null)
      delete byId("askme-error").dataset.load
    }
    byId("askme-retry").hidden = true
  } catch (error) {
    askmeSwitches = null
    setText(byId("askme-load"), "")
    const node = byId("askme-error")
    node.dataset.load = "true"
    if (error.status === 404) {
      askmeAbsent = "missing"
      node.removeAttribute("data-storage-line")
      setText(node, "The Ask me switches are not available in this build yet.")
    } else if (error.status === 503 && !error.storage) {
      node.removeAttribute("data-storage-line")
      setText(node, "The Ask me switches are not available yet. The service that holds them may still be starting; try again in a moment.")
    } else {
      showError(node, error, "The Ask me switches could not be loaded.")
    }
    byId("askme-retry").hidden = error.status === 404
  } finally {
    askmeLoading = false
  }
  renderAskmeSwitches()
}

function renderAskmeSwitches() {
  const box = byId("askme-switches")
  const shown = Boolean(askmeSwitches)
  if (!shown && box.contains(document.activeElement)) byId("askme-title").focus()
  box.hidden = !shown
  if (!shown) return
  const stopped = sharing?.state === "stopped"
  const rows = [
    ["askme-enabled", askmeSwitches.enabled, askmeNotes.enabledOn, askmeNotes.enabledOff],
    ["askme-owner-data", askmeSwitches.owner_data_enabled, askmeNotes.ownerOn, askmeNotes.ownerOff],
  ]
  for (const [id, value, on, off] of rows) {
    byId(id).setAttribute("aria-pressed", String(value === true))
    setText(byId(id + "-state"), value === null ? "Not reported" : value ? "On" : "Off")
    let note = value === null ? askmeNotes.unknown : value ? on : off
    if (id === "askme-owner-data" && value === true && stopped) note += " " + askmeNotes.sharingStopped
    setText(byId(id + "-note"), note)
  }
}

// One PUT. Inside the consent dialog a refusal is thrown, so the dialog shows it and stays open.
async function putAskmeSwitches(changes, done, control, inDialog = false) {
  const revision = askmeSwitches?.revision
  if (!Number.isSafeInteger(revision)) {
    const message = "The Ask me switches have not loaded yet, so nothing was changed. Try again in a moment."
    if (inDialog) throw Object.assign(new Error(message), { code: "askme_not_loaded" })
    setText(byId("askme-error"), message)
    loadAskmeSwitches()
    return
  }
  if (control && !hold(control)) return
  askmeSaving = true
  setText(byId("askme-status"), "")
  showError(byId("askme-error"), null)
  delete byId("askme-error").dataset.load
  let failure = null
  try {
    await request(askmeSwitchesPath, jsonOptions("PUT", { revision, ...changes }))
  } catch (error) {
    failure = error
    if (error.status === 409 && error.code === "consent_required") failure.code = "consent_required"
    else if (error.status === 409) failure.code = "askme_revision_conflict"
  } finally {
    askmeSaving = false
    release(control)
  }
  // The saved state is read back either way: after a conflict it is what the page now shows.
  await loadAskmeSwitches()
  if (failure) {
    if (inDialog) throw failure
    showError(byId("askme-error"), failure, "Nothing was changed. Try again in a moment.")
    return
  }
  setText(byId("askme-status"), done)
}

byId("askme-retry").addEventListener("click", () => {
  byId("askme-retry").hidden = true
  byId("askme-title").focus()
  setText(byId("askme-load"), "Loading the Ask me switches…")
  loadAskmeSwitches()
})

byId("askme-enabled").addEventListener("click", () => {
  const control = byId("askme-enabled")
  if (!askmeSwitches || control.getAttribute("aria-busy") === "true") return
  const on = askmeSwitches.enabled !== true
  putAskmeSwitches({ enabled: on }, on ? "Ask me is on." : "Ask me is off. Nothing is sent from it.", control)
})

byId("askme-owner-data").addEventListener("click", () => {
  const control = byId("askme-owner-data")
  if (!askmeSwitches || control.getAttribute("aria-busy") === "true") return
  if (askmeSwitches.owner_data_enabled === true) {
    putAskmeSwitches({ owner_data_enabled: false }, "Ask me can no longer use your health data.", control)
    return
  }
  openConfirm({
    title: askmeConsentTitle,
    detail: askmeConsentBody,
    more: [askmeConsentDetail],
    confirmLabel: "Allow",
    cancelLabel: "Cancel",
    danger: false,
    run: async () => {
      if (!(await askmeConsentCurrent())) throw Object.assign(new Error("Consent text out of date"), { code: "askme_consent_page_outdated" })
      await putAskmeSwitches({ owner_data_enabled: true, consent: true, consent_version: askmeConsentVersion },
        "Ask me may now use your health data in conversations where you turn it on.", null, true)
    },
  }, control)
})

// ASKME-10b D2, as on the Ask me page: GET /v1/askme/status names the consent version this build
// expects. When it names another one, this page's copy of the texts is out of date, so nothing is
// sent and the owner is asked to reload. A status that cannot be read, or names no version, does
// not block: the dashboard still refuses a wrong version (409 consent_required).
const askmeStatusPath = "/v1/askme/status"
const askmeConsentPattern = /^askme_global_consent_v[0-9]{1,4}$/

async function askmeConsentCurrent() {
  let answer
  try {
    answer = object(await request(askmeStatusPath))
  } catch {
    return true
  }
  const named = [answer.consent_version, object(answer.consent).version]
  const served = named.find((value) => typeof value === "string" && value) ?? ""
  return !(served && askmeConsentPattern.test(served) && served !== askmeConsentVersion)
}

// ----- Sharing (design 4.10, M2(a)) ----------------------------------------------------------

let sharing = null
let sharingLoading = false
// Whether the sharing state has been asked for once, so Overview can tell loading from unread.
let sharingRead = false
// The stop_not_saved sentence while it applies; "" otherwise. Set by Stop, cleared by Stop or Resume.
let sharingNote = ""

async function loadSharing() {
  if (sharingLoading) return
  sharingLoading = true
  try {
    const answer = await request("/sharing")
    sharing = isObject(answer) ? answer : {}
    showError(byId("sharing-error"), null)
    byId("sharing-retry").hidden = true
  } catch (error) {
    sharing = null
    showError(byId("sharing-error"), error, "The sharing state could not be loaded.")
    byId("sharing-retry").hidden = false
  } finally {
    sharingLoading = false
    sharingRead = true
  }
  // A stop that could not be saved stays said until the next stop or resume (QA, CONT-16):
  // neither a reload of the state nor a failed reload replaces it.
  if (sharingNote) {
    byId("sharing-error").toggleAttribute("data-storage-line", false)
    setText(byId("sharing-error"), sharingNote)
  }
  renderSharing()
}

function renderSharing() {
  const state = sharing ? sharing.state : "unread"
  const data = [state, sharing?.changed_at, zone]
  renderOnce("sharing", data, byId("sharing-body"), () => {
    const parts = []
    const changed = timeNode(sharing?.changed_at)
    const tag = element("span", "sys-state")
    if (state === "on") {
      // Neutral: sharing on is a choice, not a health or system "all clear" (HS-BATCH-1).
      setText(tag, "Sharing is on")
      parts.push(tag, element("p", "", "Features you have switched on can send your health data to AI."))
    } else if (state === "stopped") {
      tag.dataset.tone = "off"
      setText(tag, "Sharing is stopped")
      parts.push(tag, element("p", "", "No feature sends your health data to AI until you resume sharing. Features that do not use your health data carry on."))
    } else {
      tag.dataset.tone = "attention"
      setText(tag, "Sharing state not known")
      parts.push(tag, element("p", "", "This page could not read the sharing state. Features that send health data treat that as stopped."))
    }
    if (changed && (state === "on" || state === "stopped")) {
      const line = element("p", "sys-small", "Last changed ")
      line.append(changed, ".")
      parts.push(line)
    }
    byId("sharing-body").replaceChildren(...parts)
  }, byId("sharing-title"))
  const stop = byId("sharing-stop")
  const resume = byId("sharing-resume")
  const focused = document.activeElement
  stop.hidden = state === "stopped"
  resume.hidden = state !== "stopped"
  if ((focused === stop && stop.hidden) || (focused === resume && resume.hidden)) (stop.hidden ? resume : stop).focus()
  renderAskmeSwitches()
  renderOverview()
}

byId("sharing-retry").addEventListener("click", () => {
  byId("sharing-retry").hidden = true
  byId("sharing-title").focus()
  loadSharing()
})

// POST sharing/stop answers 503 stop_not_saved when the stop holds in memory but could not be
// saved (health-safety re-check).
const sharingStopNotSaved = "Sharing is stopped for now, but the stop could not be saved, so it ends when the dashboard restarts, which can happen after an update or a crash. Try again in a moment. If this keeps happening, the database that keeps the stop is not available."

byId("sharing-stop").addEventListener("click", async () => {
  const stop = byId("sharing-stop")
  if (!hold(stop)) return
  setText(byId("sharing-status"), "")
  sharingNote = ""
  showError(byId("sharing-error"), null)
  try {
    await request("/sharing/stop", { method: "POST" })
    setText(byId("sharing-status"), "Sharing stopped. Nothing is sent to AI with your health data until you resume it.")
  } catch (error) {
    if (error?.status === 503 && error.code === "stop_not_saved") {
      // The stop holds in memory but was not written down, so a restart would end it.
      sharingNote = sharingStopNotSaved
      byId("sharing-error").toggleAttribute("data-storage-line", false)
      setText(byId("sharing-error"), sharingStopNotSaved)
    } else {
      showError(byId("sharing-error"), error, "Sharing could not be stopped from here. Try again in a moment.")
    }
  } finally {
    release(stop)
  }
  await loadSharing()
})

// ASK_ME 6.5 RESUME_SHARING_DIALOG, word for word: the title is its first sentence. Behind the
// same typed confirmation as the Ask me page (HS-BATCH-3): the owner types the words the route
// asks for (system_routes.py RESUME_CONFIRMATION), and only then are they sent.
const resumeWords = "resume sharing"
byId("sharing-resume").addEventListener("click", () => openConfirm({
  title: "Resume sharing?",
  detail: "Features you have switched on to send your health data to AI, including Ask me conversations with Use my health data turned on, can send it again from the next request. Earlier sends are not affected. You can stop sharing again at any time.",
  confirmLabel: "Resume sharing",
  danger: false,
  typed: { label: "To confirm, type \"resume sharing\"", words: resumeWords },
  run: async () => {
    await request("/sharing/resume", jsonOptions("POST", { confirm: resumeWords }))
    sharingNote = ""
    setText(byId("sharing-status"), "Sharing resumed.")
    await loadSharing()
    // The Resume button is gone now; focus goes to Stop all sharing now.
    opener = byId("sharing-stop")
  },
}, byId("sharing-resume")))

// ----- Receiver (design 3.1 and 3.2) ---------------------------------------------------------

function renderReceiver() {
  const receiver = object(overview.receiver)
  const now = serverNow()
  const expires = instant(receiver.certificate_expires_at)
  const daysLeft = expires === null ? null : Math.floor((expires - now) / 86400000)
  const rotate = jobByKind("receiver.rotate_token")
  const renew = jobByKind("receiver.renew_certificate")
  // Pause and Resume uploads are the receiver service's commands, as on its Services card.
  const service = list(overview.services).find((item) => isObject(item) && item.name === "receiver") ?? null
  const data = {
    receiver,
    uploads: service ? [service.actions ?? null, service.uploads_paused ?? null, commandBucket("service:receiver", service.last_command)] : null,
    daysLeft,
    zone,
    rotate: [rotate?.actions ?? null, Boolean(rotate?.active_run), commandBucket("job:receiver.rotate_token", rotate?.last_command)],
    renew: [renew?.actions ?? null, Boolean(renew?.active_run), commandBucket("job:receiver.renew_certificate", renew?.last_command)],
  }
  renderOnce("receiver", data, byId("receiver-body"), () => {
    const rows = []
    const url = typeof receiver.upload_url === "string" && /^https:\/\/[A-Za-z0-9.:[\]-]{1,80}(\/[A-Za-z0-9/_.-]{0,80})?$/.test(receiver.upload_url) ? receiver.upload_url : ""
    rows.push(["Upload address", url ? element("code", "sys-wrap", url) : missing("Not reported")])
    if (expires !== null) {
      const value = element("span")
      value.append(timeNode(receiver.certificate_expires_at, dateOnly))
      if (daysLeft >= 0) value.append(" (in " + daysLeft + (daysLeft === 1 ? " day)" : " days)"))
      rows.push(["Certificate ends", value])
    } else {
      rows.push(["Certificate ends", missing("Not reported")])
    }
    rows.push(["Last upload", timeNode(receiver.last_upload_at) ?? missing("Not reported")])
    const spool = count(receiver.spool_depth)
    rows.push(["Uploads waiting to be saved", spool === null ? missing("Not reported") : numberFormat.format(spool)])
    if (typeof receiver.uploads_paused === "boolean") rows.push(["Uploads", receiver.uploads_paused ? "Paused" : "Accepted"])
    const parts = [facts(rows)]
    if (daysLeft !== null && daysLeft < 0) parts.push(caution(reasonTexts.get("cert_expired")))
    else if (daysLeft !== null && daysLeft <= certificateDays) parts.push(caution(reasonTexts.get("cert_expiring")))
    const actions = element("div", "sys-actions")
    const show = button("Show upload token", "receiver:token")
    show.addEventListener("click", () => revealToken(show))
    actions.append(show)
    for (const [job, label] of [[rotate, "New upload token…"], [renew, "New certificate…"]]) {
      if (!job || !list(job.actions).includes("run_now")) continue
      const control = button(label, "receiver:" + job.kind)
      if (job.active_run) control.disabled = true
      control.addEventListener("click", () => runNow(job, control))
      actions.append(control)
    }
    for (const action of ["pause_uploads", "resume_uploads"]) {
      if (!service || !list(service.actions).includes(action)) continue
      if (action === "pause_uploads" && service.uploads_paused === true) continue
      if (action === "resume_uploads" && service.uploads_paused !== true) continue
      const control = button(serviceActions.get(action), "receiver:" + action)
      control.dataset.home = "receiver-title"
      control.addEventListener("click", () => serviceAction(service, action, control))
      actions.append(control)
    }
    const download = element("a", "sys-jump-link", "Download the certificate for the iPad (sync-ca.cer)")
    download.href = api + "/receiver/ca.cer"
    download.download = "sync-ca.cer"
    download.dataset.key = "receiver:ca"
    actions.append(download)
    parts.push(actions)
    for (const [job, label] of [[rotate, "New upload token"], [renew, "New certificate"]]) {
      if (!job) continue
      const status = commandStatus("job:" + job.kind, job.last_command)
      if (status) parts.push(element("p", "sys-small sys-command-status" + (status.refused ? " error" : ""), label + ": " + status.text))
    }
    const serviceStatus = service ? commandStatus("service:receiver", service.last_command) : null
    if (serviceStatus) parts.push(element("p", "sys-small sys-command-status" + (serviceStatus.refused ? " error" : ""), "Receiver service: " + serviceStatus.text))
    byId("receiver-body").replaceChildren(...parts)
  }, byId("receiver-title"))
}

async function revealToken(control) {
  if (!hold(control)) return
  try {
    const answer = await request("/receiver/token/reveal", { method: "POST" })
    const token = typeof answer?.token === "string" && /^[A-Za-z0-9_.~+/=-]{16,256}$/.test(answer.token) ? answer.token : ""
    if (!token) throw Object.assign(new Error("Unreadable token"), { status: 200 })
    setText(byId("token-value"), token)
    byId("token-box").hidden = false
    byId("token-title").focus()
  } catch (error) {
    announceFresh(error.status === 200 ? "The token could not be read. Try again in a moment." : errorText(error))
  } finally {
    release(control)
  }
}

byId("token-hide").addEventListener("click", () => {
  setText(byId("token-value"), "")
  byId("token-box").hidden = true
  const show = document.querySelector('[data-key="receiver:token"]')
  ;(show ?? byId("receiver-title")).focus()
})

// ----- Updates (design 10) -------------------------------------------------------------------

function componentText(component) {
  const [prefix, ...rest] = component.split(":")
  const name = rest.join(":")
  if (prefix === "pypi" && name) return "Python package " + name
  if (prefix === "debian" && name) return "Debian package " + name
  if (prefix === "base" && name) return "Base image " + name
  if (component === "qdrant") return "Qdrant"
  return component
}

function renderUpdates() {
  const updates = object(overview.updates)
  const revision = object(overview.revision)
  const check = jobByKind("platform.update_check")
  const snapshot = jobByKind("qdrant.snapshot")
  const manual = jobByKind("backup.manual")
  const data = {
    updates,
    revision,
    zone,
    check: [check?.actions ?? null, Boolean(check?.active_run), commandBucket("job:platform.update_check", check?.last_command)],
    prepare: [snapshot?.actions ?? null, manual?.actions ?? null],
  }
  renderOnce("updates", data, byId("updates-body"), () => {
    const rows = []
    const running = typeof revision.running === "string" && revisionPattern.test(revision.running) ? revision.running : ""
    rows.push(["Running build", running ? element("code", "", running) : missing("Not reported")])
    rows.push(["Built", timeNode(revision.built_at) ?? missing("Not reported")])
    const state = updates.check_state
    if (state === "never" || (!instant(updates.checked_at) && !instant(updates.last_success_at))) rows.push(["Last check", missing("No check has run yet")])
    else rows.push(["Last check", timeNode(updates.checked_at) ?? missing("Not recorded")])
    const parts = [facts(rows)]
    if (state === "failed") {
      const success = formatTime(updates.last_success_at)
      parts.push(caution("The last check did not complete." + (success ? " The findings below are from the check on " + success + "." : "")))
    }
    if (check?.active_run) parts.push(element("p", "sys-small", "A check is running."))
    const findings = list(updates.findings).filter((item) => isObject(item) && typeof item.component === "string" && componentPattern.test(item.component) && ["digest", "advisory", "release"].includes(item.kind))
    const advisories = findings.filter((item) => item.kind === "advisory")
      .sort((a, b) => severityRank(a.severity) - severityRank(b.severity) || a.component.localeCompare(b.component))
    if (advisories.some((item) => item.severity === "critical" || item.severity === "high")) {
      parts.push(caution("There are critical or high severity advisories. The lead aims to prepare an update within 7 days of these."))
    }
    if (state !== "never" && (instant(updates.checked_at) || instant(updates.last_success_at))) {
      if (!findings.length) parts.push(element("p", "sys-empty", "Nothing to update was found at the last check."))
      const groups = [
        ["Security advisories", advisories, advisoryLine],
        ["New base image builds", findings.filter((item) => item.kind === "digest"), digestLine],
        ["New releases", findings.filter((item) => item.kind === "release"), releaseLine],
      ]
      for (const [title, items, line] of groups) {
        if (!items.length) continue
        const group = element("div", "sys-findings")
        group.append(element("h3", "", title + " (" + items.length + ")"))
        const ul = element("ul", "sys-finding-list")
        for (const item of items) ul.append(line(item))
        group.append(ul)
        parts.push(group)
      }
    }
    const actions = element("div", "sys-actions")
    if (check && list(check.actions).includes("run_now")) {
      const now = button("Check now", "updates:check")
      if (check.active_run) now.disabled = true
      now.addEventListener("click", () => sendJobCommand(check, "run_now", {}, now))
      actions.append(now)
    }
    if (snapshot && manual && list(snapshot.actions).includes("run_now") && list(manual.actions).includes("run_now")) {
      const prepare = button("Prepare update…", "updates:prepare")
      prepare.addEventListener("click", () => openConfirm({
        title: "Prepare for an update?",
        detail: "This makes a backup and a search index snapshot now. Use it before an update that changes the Qdrant version, because Qdrant converts its files when the new version starts.",
        confirmLabel: "Back up and snapshot",
        danger: false,
        run: async () => {
          await sendJobCommand(manual, "run_now", {})
          await sendJobCommand(snapshot, "run_now", {})
        },
      }, prepare))
      actions.append(prepare)
    }
    if (actions.childElementCount) parts.push(actions)
    const status = check ? commandStatus("job:platform.update_check", check.last_command) : null
    if (status) parts.push(element("p", "sys-small sys-command-status" + (status.refused ? " error" : ""), status.text))
    byId("updates-body").replaceChildren(...parts)
  }, byId("updates-title"))
}

function severityRank(severity) {
  const index = severities.indexOf(severity)
  return index < 0 ? severities.length : index
}

function version(value) {
  return typeof value === "string" && versionPattern.test(value) ? value : ""
}

function advisoryLine(item) {
  const li = element("li", "sys-finding")
  const tag = element("span", "sys-severity", severityNames.get(item.severity) ?? severityNames.get("unknown"))
  tag.dataset.severity = severities.includes(item.severity) ? item.severity : "unknown"
  li.append(tag, " ")
  const current = version(item.current)
  const available = version(item.available)
  li.append(element("span", "sys-finding-name", componentText(item.component) + (current ? " " + current : "")))
  if (available) li.append(", fixed in " + available)
  const ids = list(item.advisory_ids).filter((id) => typeof id === "string" && advisoryPattern.test(id))
  if (ids.length) {
    const idList = element("span", "sys-ids")
    ids.forEach((id, index) => {
      if (index) idList.append(", ")
      idList.append(element("code", "", id))
    })
    li.append(". ", idList)
  }
  return li
}

function digestLine(item) {
  const li = element("li", "sys-finding")
  li.append(componentText(item.component) + ": a newer build of the same version is available, usually with security fixes.")
  return li
}

function releaseLine(item) {
  const li = element("li", "sys-finding")
  const current = version(item.current)
  const available = version(item.available)
  li.append(componentText(item.component) + (available ? " " + available + " is available" : ": a newer release is available") + (current ? "; this PC runs " + current + "." : "."))
  return li
}

// ----- Page wiring ---------------------------------------------------------------------------

byId("page-retry").addEventListener("click", () => {
  byId("page-retry").hidden = true
  setText(byId("page-status"), "Loading the system status…")
  showError(byId("page-error"), null)
  loadOverview()
  if (!secretsLoaded) loadSecrets()
})

// ----- Tabs ----------------------------------------------------------------------------------
// Eleven tabs (WAI-ARIA tabs, manual activation), as on Blood panels: Overview first and the
// default. The address names the tab (#overview, #setup, #migration, #services, #jobs,
// #backups, #storage, #keys, #askme, #receiver, #updates), so a link can open any of them and
// Back returns to the tab shown before. Each name is also the id of the tab's first section.
// Any other address that names an element, such as the older section addresses #spend and
// #sharing or a card heading, opens the tab holding it and moves focus there.

const tabNames = ["overview", "setup", "migration", "services", "jobs", "backups", "storage", "keys", "askme", "receiver", "updates"]
const tabs = tabNames.map((hash) => ({ hash, tab: byId("tab-" + hash), panel: byId("panel-" + hash) }))
// An element named in the address before the page has drawn it; shown after the first render.
let pendingAddress = ""

function selectTab(entry) {
  const leaving = tabs.find((item) => item !== entry && !item.panel.hidden)
  const focusInside = Boolean(leaving?.panel.contains(document.activeElement))
  for (const item of tabs) {
    const selected = item === entry
    item.tab.setAttribute("aria-selected", String(selected))
    item.tab.tabIndex = selected ? 0 : -1
    item.panel.hidden = !selected
  }
  // Focus never stays on a control that has just been hidden.
  if (focusInside) entry.tab.focus()
}

function addressName() {
  try {
    return decodeURIComponent(location.hash.slice(1))
  } catch {
    return ""
  }
}

// Moves focus to an element named in the address and scrolls to it, as a link would: a section
// gives its heading. A target that is not shown (a section with nothing to show) hands over to
// the first heading shown on its tab.
function reveal(target, entry) {
  const own = target.matches("section") ? target.querySelector("h2") : target
  const node = usable(own) ? own : [...entry.panel.querySelectorAll("h2")].find(usable) ?? entry.tab
  if (!node.matches("a[href], button, input, select, textarea, summary, [tabindex]")) node.tabIndex = -1
  node.focus({ preventScroll: true })
  node.scrollIntoView({ block: "start" })
}

// `focus` is set for a link on this page, which moves focus even to a tab's own address.
function showAddress(focus = false) {
  const name = addressName()
  const named = tabs.find((item) => item.hash === name)
  pendingAddress = ""
  if (!name || named) {
    const entry = named ?? tabs[0]
    selectTab(entry)
    if (focus && !byId("sys-tabs-area").hidden) reveal(byId(entry.hash), entry)
    return
  }
  const target = byId(name)
  const holder = target ? tabs.find((item) => item.panel.contains(target)) : null
  if (!holder) {
    // Not drawn yet (a card), or outside the tabs (the skip link): the tab shown stays.
    if (!target) pendingAddress = name
    selectTab(tabs.find((item) => !item.panel.hidden) ?? tabs[0])
    return
  }
  selectTab(holder)
  if (byId("sys-tabs-area").hidden) pendingAddress = name
  else reveal(target, holder)
}

function revealPending() {
  const name = pendingAddress
  pendingAddress = ""
  if (!name || addressName() !== name) return
  const target = byId(name)
  const holder = target ? tabs.find((item) => item.panel.contains(target)) : null
  if (!holder) return
  selectTab(holder)
  reveal(target, holder)
}

for (const entry of tabs) {
  entry.tab.addEventListener("click", () => {
    if (entry.tab.getAttribute("aria-selected") === "true") return
    history.pushState(null, "", "#" + entry.hash)
    selectTab(entry)
  })
}
byId("sys-tabs").addEventListener("keydown", (event) => {
  const index = tabs.findIndex((item) => item.tab === document.activeElement)
  if (index < 0 || event.altKey || event.ctrlKey || event.metaKey) return
  const next = event.key === "ArrowRight" ? (index + 1) % tabs.length
    : event.key === "ArrowLeft" ? (index - 1 + tabs.length) % tabs.length
      : event.key === "Home" ? 0
        : event.key === "End" ? tabs.length - 1 : -1
  if (next < 0) return
  event.preventDefault()
  tabs[next].tab.focus()
})

// In-page links (Overview warnings, set-up steps, banners) open the tab that holds their target
// and move keyboard focus to its heading. The address changes as it would for a plain link.
document.addEventListener("click", (event) => {
  const link = event.target.closest?.('a[href^="#"]')
  if (!link || !byId("health-content").contains(link)) return
  if (event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
  const name = link.getAttribute("href").slice(1)
  if (!byId(name)) return
  event.preventDefault()
  if (addressName() !== name) history.pushState(null, "", "#" + name)
  showAddress(true)
})
// Back and Forward between tabs, and addresses typed or opened from elsewhere.
window.addEventListener("popstate", () => showAddress())
window.addEventListener("hashchange", () => showAddress())
showAddress()

loadOverview()
loadSecrets()
