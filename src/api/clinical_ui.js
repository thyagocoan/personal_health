"use strict"

const byId = (id) => document.getElementById(id)
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" })
const checkedFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" })
const statusPath = "/v1/clinical"
const requestTimeout = 30000
// The server may take about 20 s to receive a file and 40 s to read it.
const uploadTimeout = 75000
const earliestDate = "1900-01-01"
const pastDateFields = ["document-date", "review-document-date", "review-date", "result-date"]
const fileTypes = new Map([
  ["pdf", "application/pdf"], ["jpg", "image/jpeg"], ["jpeg", "image/jpeg"], ["png", "image/png"],
])
// Wording for the date problems the server reports with a 422.
const dateProblems = new Map([
  ["Use a date that is today or earlier", "Use a date that is today or earlier."],
  ["Use a date from 1900 onwards", "Use a date from 1900 onwards."],
  ["Use a valid calendar date", "Enter a valid date."],
  ["Review results separately by their reported collection date",
    "Select results from the confirmed collection date. Enter a corrected value manually if the source date differs."],
])
const manualReasons = new Map([
  ["no-text", "No text could be read from this file."],
  ["pdf-text-unavailable", "The text in this PDF could not be read on this PC."],
  ["text-limit", "This document has too much text to read automatically."],
  ["pdf-size-limit", "This file is too large to read automatically."],
  ["unsupported-pdf", "This file could not be read as a PDF."],
  ["ocr-unavailable", "The PDF reading service on this PC was not available when this file was read, so no values were taken from it. The file is saved; you can enter its values by hand from the document."],
])
// Documents that are not lab reports have no values to enter (HS-BATCH-2).
const otherManualReasons = new Map([
  ["ocr-unavailable", "The PDF reading service on this PC was not available when this file was read, so no text was taken from it. The file is saved."],
])
let clinicalRecords = { documents: [], results: [], reminder: null, followup: [] }
let activeReview = null
// Key of the row whose removal confirmation is open, so a refreshed list keeps it open.
let removal = null
let shownDocument = null
// The document an address such as #clinical-document-<id> points at, highlighted briefly.
let linkedDocument = null
let linkedTimer = 0
// Addresses are followed only once the records have been drawn.
let recordsDrawn = false
// Addresses of the exam plan and the appointment reminder this page used to hold. Both moved to
// the Plan next exams tab of Blood panels (PANEL_EXAM_PLANNING.md section 2, EXAMS-12).
const movedAddresses = new Map([
  ["followup-title", "/panels#plan"],
  ["plan-title", "/panels#reminder-title"],
])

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

// Above the records. A retry loads the records again when the first load did not finish, and
// otherwise refreshes the lists, which leaves forms being filled in alone.
const storage = storageNotice((node) => byId("refresh-status").before(node), () => {
  if (byId("retry").hidden) refreshRecords()
  else loadRecords({ quiet: true })
})

async function request(path, options, timeout = requestTimeout) {
  const response = await fetch(statusPath + path, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(timeout),
    ...options,
  })
  if (!response.ok) {
    const error = new Error("Clinical records request failed")
    error.status = response.status
    error.storage = await storage.report(response)
    try {
      const body = await response.json()
      if (typeof body?.detail === "string") error.detail = body.detail
    } catch { /* The status code is enough. */ }
    throw error
  }
  storage.recovered()
  if (response.status !== 204) return response.json()
}

function localToday() {
  const now = new Date()
  return [now.getFullYear(), now.getMonth() + 1, now.getDate()]
    .map((part) => String(part).padStart(2, "0")).join("-")
}

// Recorded dates cannot be in the future.
function applyDateLimits() {
  const today = localToday()
  for (const id of pastDateFields) {
    byId(id).min = earliestDate
    byId(id).max = today
  }
}

function formatDate(date) {
  return dateFormat.format(new Date(date + "T12:00:00Z"))
}

function dateNode(date) {
  const time = document.createElement("time")
  time.dateTime = date
  time.textContent = formatDate(date)
  return time
}

function counted(number, noun) {
  return number + " " + noun + (number === 1 ? "" : "s")
}

// A server message shown as a sentence, or "" when there is none.
function sentence(text) {
  const trimmed = typeof text === "string" ? text.trim() : ""
  return trimmed && !/[.!?]$/.test(trimmed) ? trimmed + "." : trimmed
}

// Adds a visible label followed by text that only assistive technology reads.
function labelControl(control, visible, hidden) {
  const extra = document.createElement("span")
  extra.className = "visually-hidden"
  extra.textContent = " · " + hidden
  control.append(visible, extra)
}

function listRow(title) {
  const row = document.createElement("li")
  const line = document.createElement("div")
  line.className = "row"
  const heading = document.createElement("strong")
  heading.textContent = title
  line.append(heading)
  row.append(line)
  return { row, line, heading }
}

function paragraph(className, text) {
  const item = document.createElement("p")
  item.className = className
  item.textContent = text
  return item
}

function keyed(key) {
  return document.querySelector('[data-key="' + CSS.escape(key) + '"]')
}

// Re-rendering a list must not drop keyboard focus from a control that is still there.
function replaceKeepingFocus(container, nodes) {
  const key = container.contains(document.activeElement) ? document.activeElement.dataset.key : ""
  container.replaceChildren(...nodes)
  if (key) keyed(key)?.focus()
}

function renderList(id, records, createRow) {
  const list = byId(id)
  const sorted = records.toSorted((first, second) => (second.date ?? "").localeCompare(first.date ?? ""))
  replaceKeepingFocus(list, sorted.map(createRow))
  list.hidden = !sorted.length
  byId(id + "-empty").hidden = Boolean(sorted.length)
}

function documentLabel(record) {
  return {
    lab: "Lab report",
    request: "Exam request",
    referral: "Exam request",
    prescription: "Prescription",
    imaging: "Imaging report",
    other: "Clinical document",
  }[record.category] ?? "Clinical document"
}

function documentDateLine(record) {
  const meta = paragraph("item-meta", documentLabel(record) + " · ")
  meta.append(record.date ? dateNode(record.date) : "Date unconfirmed")
  if (record.date && record.date_source === "crosscheck-agreed") {
    meta.append(" · Collection date agreed by two readings (machine-checked)")
  }
  if (record.date && record.date_source === "extracted") {
    meta.append(" · Date printed on the report, read automatically on this PC")
  }
  return meta
}

function documentAnchor(id) {
  return "clinical-document-" + id
}

// A value as text. A numeric 0 is a value and is shown as 0 (F-m12).
function savedValueText(value) {
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : ""
  return typeof value === "string" ? value.trim() : ""
}

function manualReason(reason, category) {
  return (category === "lab" ? null : otherManualReasons.get(reason)) ?? manualReasons.get(reason) ??
    "This file could not be read automatically."
}

function scanCaution(category) {
  return category === "lab"
    ? "Read from a scanned image — check each value against the original."
    : "Read from a scanned image — check the details against the original."
}

function sourceLink(record, label = record.title) {
  const link = document.createElement("a")
  link.textContent = label
  link.href = "#" + encodeURIComponent(documentAnchor(record.id))
  link.addEventListener("click", (event) => {
    // Following the same address again fires no hashchange, so reveal the row directly.
    if (location.hash === link.hash) {
      event.preventDefault()
      revealDocument(record.id)
      return
    }
    const search = byId("document-search")
    if (search?.value && !byId(documentAnchor(record.id))) {
      search.value = ""
      renderDocumentList()
    }
  })
  return link
}

const removals = {
  document: {
    path: "/documents/",
    section: "document",
    heading: "documents-title",
    confirm: "Remove document",
    keep: "Keep document",
    done: "Document removed.",
    conflict: "This document still has saved lab results linked to it. Remove those results first, then remove the document.",
    failed: "Could not remove the document. Try again.",
    forget(id) {
      clinicalRecords.documents = clinicalRecords.documents.filter((item) => item.id !== id)
      clinicalRecords.followup = (clinicalRecords.followup ?? []).filter((item) => item.document_id !== id)
    },
  },
  result: {
    path: "/results/",
    section: "result",
    heading: "results-title",
    confirm: "Remove result",
    keep: "Keep result",
    done: "Result removed.",
    conflict: "Could not remove the result. Try again.",
    failed: "Could not remove the result. Try again.",
    forget(id) {
      clinicalRecords.results = clinicalRecords.results.filter((item) => item.id !== id)
    },
  },
}

function closeRemovals() {
  for (const panel of document.querySelectorAll(".confirm:not([hidden])")) {
    panel.hidden = true
    document.querySelector('[aria-controls="' + CSS.escape(panel.id) + '"]')?.setAttribute("aria-expanded", "false")
  }
  removal = null
}

async function removeRecord(kind, record, controls) {
  const settings = removals[kind]
  for (const control of controls) control.disabled = true
  setSuccess(settings.section, "")
  let outcome = "done"
  try {
    await request(settings.path + encodeURIComponent(record.id), { method: "DELETE" })
  } catch (error) {
    outcome = error.status === 404 ? "missing" : error.status === 409 ? "conflict" : "failed"
  }
  removal = null
  const gone = outcome === "done" || outcome === "missing"
  if (gone) settings.forget(record.id)
  // A refused removal means this page is out of date, so that case reloads too.
  const refreshed = outcome !== "failed" && await refreshRecords()
  if (!refreshed) renderRecords()
  if (gone && kind === "result" && activeReview?.record.id === record.document_id) loadReview(activeReview, true)
  if (gone) {
    setSuccess(settings.section, (outcome === "done" ? settings.done : "That item was already removed.") +
      (refreshed ? "" : " Reload the page to refresh the lists."))
  } else {
    setError(settings.section, outcome === "conflict" ? settings.conflict : settings.failed)
  }
  const trigger = gone ? null : keyed(kind + ":" + record.id + ":remove")
  ;(trigger ?? byId(settings.heading)).focus()
}

// A "Remove" button and the confirmation step it opens inside the same row. When `blocked`
// is set the step only explains why the record cannot be removed yet.
function removalControls(kind, record, name, question, blocked = "") {
  const settings = removals[kind]
  const key = kind + ":" + record.id
  const trigger = document.createElement("button")
  trigger.type = "button"
  trigger.dataset.key = key + ":remove"
  labelControl(trigger, "Remove", name)
  const panel = document.createElement("div")
  panel.className = "confirm"
  panel.id = "confirm-" + kind + "-" + record.id
  panel.setAttribute("role", "group")
  const message = paragraph("", blocked || question)
  message.id = panel.id + "-text"
  panel.setAttribute("aria-labelledby", message.id)
  trigger.setAttribute("aria-controls", panel.id)
  const actions = document.createElement("div")
  actions.className = "confirm-actions"
  const keep = document.createElement("button")
  keep.type = "button"
  keep.dataset.key = key + ":keep"
  keep.textContent = blocked ? "Close" : settings.keep
  actions.append(keep)
  if (!blocked) {
    const confirm = document.createElement("button")
    confirm.type = "button"
    confirm.className = "danger"
    confirm.dataset.key = key + ":confirm"
    confirm.textContent = settings.confirm
    confirm.addEventListener("click", () => removeRecord(kind, record, [trigger, keep, confirm]))
    actions.append(confirm)
  }
  panel.append(message, actions)
  const show = (visible) => {
    panel.hidden = !visible
    trigger.setAttribute("aria-expanded", String(visible))
  }
  show(removal === key)
  trigger.addEventListener("click", () => {
    const opening = panel.hidden
    closeRemovals()
    if (!opening) return
    removal = key
    show(true)
    keep.focus()
  })
  keep.addEventListener("click", () => {
    closeRemovals()
    trigger.focus()
  })
  panel.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !keep.disabled) keep.click()
  })
  return { trigger, panel }
}

function renderExamCoverage() {
  const groups = new Map()
  const target = byId("coverage-groups")
  for (const record of clinicalRecords.documents) {
    for (const group of record.exam_groups ?? []) {
      const existing = groups.get(group.key) ?? { label: group.label, sources: [] }
      existing.sources.push(record)
      groups.set(group.key, existing)
    }
  }
  target.replaceChildren()
  target.hidden = groups.size === 0
  byId("coverage-empty").hidden = groups.size > 0
  for (const { label, sources } of Array.from(groups.values()).sort((first, second) => first.label.localeCompare(second.label))) {
    const heading = document.createElement("h3")
    heading.textContent = label
    const list = document.createElement("ul")
    list.className = "items"
    for (const source of sources.toSorted((first, second) => (second.date ?? "").localeCompare(first.date ?? ""))) {
      const row = document.createElement("li")
      row.append(sourceLink(source), documentDateLine(source))
      list.append(row)
    }
    target.append(heading, list)
  }
}

function reviewPath(id) {
  return "/documents/" + encodeURIComponent(id) + "/review"
}

function showCorrectionFields(record) {
  const category = byId("review-document-kind")
  category.value = record.category
  if (!category.value) category.value = "other"
  byId("review-document-date").value = record.date ?? ""
  clearFieldError(byId("review-document-date"))
}

function sourcePage(item) {
  return Number.isInteger(item.source_page) && item.source_page > 0 ? "Page " + item.source_page : ""
}

// A numeric 0 is a value and reads as 0 (F-m12).
function readingText(reading) {
  return [savedValueText(reading?.value), typeof reading?.unit === "string" ? reading.unit.trim() : ""].filter(Boolean).join(" ")
}

// The cross-check item for a draft row: same page and exam, preferring the same local reading.
function crosscheckItem(candidate, items) {
  const matches = items.filter((entry) => entry && entry.page === candidate.source_page &&
    (candidate.exam_key ? entry.exam_key === candidate.exam_key : entry.name === candidate.name))
  const own = readingText(candidate)
  return matches.find((entry) => readingText(entry.local) === own) ?? (matches.length === 1 ? matches[0] : null)
}

// How the AI model's reading of this value compared with the one made on this PC.
function crosscheckText(candidate, items) {
  const entry = crosscheckItem(candidate, items)
  const outcome = candidate.outcome ?? entry?.outcome
  const model = readingText(entry?.model)
  switch (outcome) {
    case "agree":
      return model ? "AI reading: " + model + " — the same as this PC’s reading" : "AI reading is the same as this PC’s reading"
    case "value_mismatch":
      return model ? "AI reading: " + model + " — differs from this PC’s reading" : "AI reading differs from this PC’s reading"
    case "unit_mismatch":
      return "AI reading has a different unit" + (model ? ": " + model : "")
    case "local_only":
      return "Only this PC read this value"
    case "range_mismatch":
    case "flag_mismatch":
      return byHandReasonText(outcome)
    default:
      return ""
  }
}

// ----- Rows to enter by hand (OCR_AGREEMENT 4.1, section 6 B5, B6, B7) -----
// A row read from a scanned page by Tesseract is offered without its value (`by_hand: true`).
// It cannot be selected; the owner types the value from the report in the Add a lab result form.

const byHandFields = {
  value_mismatch: "value",
  unit_mismatch: "unit",
  range_mismatch: "printed range",
  flag_mismatch: "printed flag",
  agree: "collection date",
}
const byHandIntro = "For a scanned report, a value is saved only when both readings give the same test, value, unit, printed range and flag, and the same collection date. Everything else is listed for you to enter by hand from the report."
const byHandOffState = "This scanned report was read on this PC. Readings of scanned pages can be wrong, so no values are offered here; they are used only to compare with an AI reading. You can run the AI check on Blood panels (it asks before sending the pages off this PC), then type any values it does not save. Run the check before typing values, so a result is not saved twice."

function isByHand(item) {
  return item?.by_hand === true && !item.approved
}

// A document's rows to type by hand (`by_hand_count`). They are never counted as values to
// review (`pending_count`): they have no value and cannot be approved (OCR-AGREE-12 D1).
function byHandCount(record) {
  return Number.isInteger(record?.by_hand_count) && record.by_hand_count > 0 ? record.by_hand_count : 0
}

// By-hand rows typed from "Enter by hand" (`entered_count`): one typed result each.
function typedFrom(record) {
  return Number.isInteger(record?.entered_count) && record.entered_count > 0 ? record.entered_count : 0
}

function byHandCountText(count) {
  return counted(count, "result") + " to enter by hand from the report"
}

// The one reason a compared row is to be typed by hand, from its outcome; "" when none applies.
// A row both readings agreed on is left unsaved only because the collection date was not agreed.
function byHandReasonText(outcome, duplicate = false) {
  if (duplicate) return "One reading found this test more than once on this page."
  if (byHandFields[outcome]) return "The two readings did not agree on the " + byHandFields[outcome] + "."
  if (outcome === "local_only") return "Only the reading on this PC found this row."
  if (outcome === "unrecognised") return "The test name did not match a known test."
  return ""
}

// One reading as read-only text: value and unit, then the printed range and flag when the
// check compared them. Never a form value (decision L2).
function byHandReadingText(reading) {
  const parts = [readingText(reading) || "no value"]
  if (reading && "reference" in reading) {
    const range = typeof reading.reference === "string" ? reading.reference.trim() : ""
    parts.push(range ? "printed range " + range : "no printed range")
  }
  if (reading && "flag" in reading) {
    const flag = typeof reading.flag === "string" ? reading.flag.trim() : ""
    parts.push(flag ? "printed flag " + flag : "no printed flag")
  }
  return parts.join(" · ")
}

// The by-hand row the Add a lab result form is entering, or null (OCR-AGREE-12 D1, review M1).
// It is sent with the result, so the row counts as entered and a later check does not save it
// again. The values are never pre-filled; only the report, page and test are carried.
let byHandLink = null

function setByHandLink(link) {
  byHandLink = link
  const note = byId("result-link")
  const text = byId("result-link-text")
  if (!note || !text) return
  note.hidden = !link
  text.textContent = link
    ? "For " + link.name + (link.page ? ", page " + link.page : "") + " of “" + link.title + "”. " +
      "Type the name, value, unit and range as printed on that page. Your result is saved with that report, so a later AI check will not save its own reading for this test on this page."
    : ""
}

function openResultEntry(link = null) {
  const entry = byId("result-entry")
  entry.open = true
  setByHandLink(link)
  // Nothing is pre-filled: the owner types every field from the report.
  byId("result-name").focus()
}

function byHandRow(item, checkItems) {
  const row = document.createElement("li")
  row.className = "by-hand"
  const wrap = document.createElement("div")
  wrap.className = "by-hand-row"
  const spacer = document.createElement("span")
  spacer.className = "by-hand-mark"
  spacer.setAttribute("aria-hidden", "true")
  const text = document.createElement("span")
  const name = document.createElement("strong")
  const shown = typeof item.name === "string" && item.name.trim() ? item.name.trim() : "Unnamed test"
  name.textContent = shown
  const page = Number.isInteger(item.source_page) && item.source_page > 0 ? " · page " + item.source_page : ""
  const lead = document.createElement("span")
  lead.className = "by-hand-lead"
  // The items of the last cross-check on this page for this test. With two, the row cannot be
  // told apart without its value, so only the reason is shown.
  const matches = checkItems.filter((entry) => entry && entry.page === item.source_page &&
    (item.exam_key ? entry.exam_key === item.exam_key : entry.name === item.name))
  const entry = matches.length === 1 ? matches[0] : null
  if (item.entered === true) {
    // A result for this test and page is saved from this report: nothing left to type (D1).
    // The check's readings stay readable text, never saved (HS M1).
    row.classList.add("entered")
    spacer.textContent = "✓"
    lead.append(name, page + " · saved by you (see Lab results).")
    text.append(lead)
    if (entry?.local) text.append(paragraphSpan("item-meta", "Read on this PC by OCR, not checked: " + byHandReadingText(entry.local)))
    if (entry?.model) text.append(paragraphSpan("item-meta", "Read by the AI model, not checked: " + byHandReadingText(entry.model)))
    if (entry?.local || entry?.model) text.append(paragraphSpan("item-meta", "These readings were not saved. If they differ from the result you saved, check the report."))
    wrap.append(spacer, text)
    row.append(wrap)
    return row
  }
  lead.append(name, page + " · enter by hand from the report.")
  text.append(lead)
  const outcome = item.outcome ?? entry?.outcome
  const reason = byHandReasonText(outcome, matches.some((match) => match.duplicate === true))
  if (reason) text.append(paragraphSpan("item-meta by-hand-reason", reason))
  if (entry && (entry.local || entry.model)) {
    if (entry.local) text.append(paragraphSpan("item-meta", "Read on this PC by OCR, not checked: " + byHandReadingText(entry.local)))
    if (entry.model) text.append(paragraphSpan("item-meta", "Read by the AI model, not checked: " + byHandReadingText(entry.model)))
    text.append(paragraphSpan("item-meta", "Neither reading was saved. Type the value as printed on the report."))
  }
  const enter = document.createElement("button")
  enter.type = "button"
  enter.className = "by-hand-entry"
  labelControl(enter, "Enter by hand", shown)
  // The report shown in the review: its row, page and test go with the typed result.
  const record = activeReview?.record
  const linkable = record && typeof record.id === "string" && Number.isInteger(item.source_page) &&
    typeof item.exam_key === "string" && item.exam_key
  enter.addEventListener("click", () => openResultEntry(linkable ? {
    document_id: record.id, source_page: item.source_page, exam_key: item.exam_key,
    name: shown, page: item.source_page, title: record.title,
  } : null))
  text.append(enter)
  wrap.append(spacer, text)
  row.append(wrap)
  return row
}

function paragraphSpan(className, text) {
  const item = document.createElement("span")
  item.className = className
  item.textContent = text
  return item
}

// How many pages Tesseract read, when it stopped before the end (OCR_AGREEMENT 8, B7).
function pagesReadText(details) {
  const read = details.ocr_pages_read
  const total = details.ocr_pages_total
  if (!Number.isInteger(read) || !Number.isInteger(total) || read < 0 || read >= total) return ""
  if (read === 0) return "No pages of this file were read on this PC, so no values read on this PC are listed here. Enter them by hand from the report. If you run the AI check, it may offer them as AI drafts for you to review."
  // The pages this PC did not read, named so a value read on this PC is not taken as missing.
  const rest = read + 1 === total ? "page " + total : "pages " + (read + 1) + " to " + total
  if (read === 1) return "Only page 1 of " + total + " was read on this PC, so this PC has no readings of its own for " + rest + ". Enter those values by hand from the report. If you run the AI check, it may offer them as AI drafts for you to review."
  return "Only the first " + read + " of " + total + " pages were read on this PC, so this PC has no readings of its own for " + rest + ". Enter those values by hand from the report. If you run the AI check, it may offer them as AI drafts for you to review."
}

function candidateRow(item, index, checkItems = []) {
  if (isByHand(item)) return byHandRow(item, checkItems)
  const row = document.createElement("li")
  const text = document.createElement("span")
  const name = document.createElement("strong")
  name.textContent = item.name
  const details = document.createElement("span")
  details.className = "item-meta"
  details.textContent = [[savedValueText(item.value), item.unit].filter(Boolean).join(" "), sourcePage(item)].filter(Boolean).join(" · ")
  if (item.reference_range) details.append(" · Reported range " + item.reference_range)
  if (item.date) details.append(" · ", dateNode(item.date))
  text.append(name, details)
  const compared = crosscheckText(item, checkItems)
  if (compared) {
    const note = document.createElement("span")
    note.className = "item-meta crosscheck-note"
    note.textContent = compared
    text.append(note)
  }
  return choiceRow(row, text, item, index)
}

// A saved value stays in the list, so the indices of the others do not move.
function choiceRow(row, text, item, index) {
  if (item.approved) {
    const saved = document.createElement("div")
    saved.className = "saved"
    const mark = document.createElement("span")
    mark.className = "saved-mark"
    mark.setAttribute("aria-hidden", "true")
    mark.textContent = "✓"
    const state = document.createElement("span")
    state.className = "tag"
    state.textContent = "Already saved"
    // A draft keeps its labels together on one line.
    const labels = text.querySelector(".draft-tags") ?? text
    labels.append(state)
    saved.append(mark, text)
    row.append(saved)
    return row
  }
  const label = document.createElement("label")
  const choice = document.createElement("input")
  choice.type = "checkbox"
  choice.name = "indices"
  choice.value = index
  if (isStale(item)) {
    // The server refuses it, so it cannot be selected; the note says what to do instead.
    choice.disabled = true
    label.style.cursor = "default"
    const note = document.createElement("span")
    note.className = "item-meta stale-note"
    note.textContent = staleText
    note.id = "review-stale-" + index
    choice.setAttribute("aria-describedby", note.id)
    text.append(note)
  }
  label.append(choice, text)
  row.append(label)
  return row
}

const staleText = "Read by an earlier version of the check, which may have matched it to the wrong test, so it cannot be saved. Run the check again on Blood panels (it asks before sending pages), or enter the value by hand."

// An AI draft stored before drafts kept the printed name and section. It may sit on the wrong
// test, so it is offered for reading only until a new cross-check replaces it.
function isStale(item) {
  return isDraft(item) && item.stale === true && !item.approved
}

// A value the owner can still select and save. A row to enter by hand is never one.
function isSelectable(item) {
  return !item.approved && !isStale(item) && !isByHand(item)
}

function tagNode(className, text) {
  const tag = document.createElement("span")
  tag.className = className
  tag.textContent = text
  return tag
}

// A value only the AI model read. It is never selected for the owner, and the page, the
// range and the date it carries are all labelled as machine-read.
function draftRow(item, index) {
  const row = document.createElement("li")
  row.className = "draft"
  const text = document.createElement("span")
  const name = document.createElement("strong")
  name.textContent = typeof item.name === "string" && item.name.trim() ? item.name : "Unnamed test"
  const details = document.createElement("span")
  details.className = "item-meta"
  // An approved draft was saved under the date the owner entered, shown with the lab results.
  const date = item.date ? dateNode(item.date) : item.approved ? null : "Collection date not confirmed"
  const parts = [readingText(item), sourcePage(item), date].filter(Boolean)
  parts.forEach((part, position) => details.append(...(position ? [" · ", part] : [part])))
  const range = document.createElement("span")
  range.className = "item-meta"
  range.textContent = typeof item.reference_range === "string" && item.reference_range
    ? "Range read by AI: " + item.reference_range
    : "No range read by AI"
  const tags = document.createElement("span")
  tags.className = "draft-tags"
  tags.append(tagNode("tag machine", "Read by AI only"))
  if (item.outcome === "unrecognised" || !item.exam_key) tags.append(tagNode("tag", "Unrecognised test name"))
  text.append(name, details, range)
  // The flag the AI model read beside the value, exactly as it gave it; it is never worked out
  // here. Labelled as read by AI until the owner approves the draft (B10).
  const flag = typeof item.printed_flag === "string" ? item.printed_flag.trim() : ""
  if (flag && !item.approved) {
    const mark = document.createElement("span")
    mark.className = "item-meta printed-flag"
    mark.textContent = "Flag as read by AI: " + flag
    text.append(mark)
  }
  // The name as printed on the report when it differs from the draft's, and the section it was
  // printed under whenever there is one; older reviews have neither, and the line is left out.
  const printed = typeof item.printed_name === "string" ? item.printed_name.trim() : ""
  const shownName = typeof item.name === "string" ? item.name.trim() : ""
  const section = typeof item.printed_section === "string" ? item.printed_section.trim() : ""
  const printedName = printed && printed !== shownName ? printed : ""
  if (printedName || section) {
    const line = document.createElement("span")
    line.className = "item-meta printed-name"
    const page = Number.isInteger(item.source_page) && item.source_page > 0 ? ", page " + item.source_page : ""
    // The same wording as Blood panels: both were read by the AI model, not stated as fact.
    line.textContent = (printedName
      ? "Printed name read by AI: " + printedName + (section ? ", under " + section : "")
      : "Printed under (read by AI): " + section) + page
    text.append(line)
  }
  text.append(tags)
  return choiceRow(row, text, item, index)
}

function isDraft(item) {
  return item?.source === "model"
}

// Selected AI drafts without a collection date need one entered by the owner.
function draftsNeedDate(review) {
  return Array.from(byId("review-form").querySelectorAll('input[name="indices"]:checked'))
    .some((box) => {
      const item = review.candidates[Number(box.value)]
      return isDraft(item) && !item.date
    })
}

function describedBy(input, id, on) {
  const ids = (input.getAttribute("aria-describedby") ?? "").split(" ").filter((item) => item && item !== id)
  if (on) ids.push(id)
  if (ids.length) input.setAttribute("aria-describedby", ids.join(" "))
  else input.removeAttribute("aria-describedby")
}

// A date suggested from the other values is not a confirmation for a draft that has none, so
// it is cleared while such a draft is selected, and comes back if the owner unselects it.
function updateReviewDate() {
  const review = activeReview
  if (!review) return
  const input = byId("review-date")
  const needed = draftsNeedDate(review)
  byId("review-date-draft-hint").hidden = !needed
  describedBy(input, "review-date-draft-hint", needed)
  const suggested = input.dataset.suggested ?? ""
  if (needed && suggested && input.value === suggested) {
    input.value = ""
    input.dataset.cleared = "true"
  } else if (!needed && input.dataset.cleared && !input.value) {
    input.value = suggested
    delete input.dataset.cleared
  }
}

function pageList(pages) {
  if (pages.length < 2) return "page " + pages.join("")
  return "pages " + pages.slice(0, -1).join(", ") + " and " + pages.at(-1)
}

function setReviewNotes(notes) {
  byId("review-document-status").replaceChildren(...notes.map(([className, text]) => paragraph(className, text)))
}

// Both the explanation and the form follow the review response: the server offers values
// only while the document is filed as a lab report.
function renderReview(review, details, quiet = false) {
  const form = byId("review-form")
  const exams = byId("review-exams")
  const entries = Array.isArray(details.exams) ? details.exams : []
  const candidates = Array.isArray(details.candidates) ? details.candidates : []
  const pending = candidates.filter(isSelectable)
  const stale = candidates.filter(isStale)
  const byHand = candidates.filter(isByHand)
  exams.replaceChildren(...entries.map((exam) => {
    const item = document.createElement("li")
    item.textContent = [exam.name, sourcePage(exam)].filter(Boolean).join(" · ")
    return item
  }))
  exams.hidden = entries.length === 0
  review.candidates = candidates
  const crosscheck = details.crosscheck && typeof details.crosscheck === "object" ? details.crosscheck : null
  const checkItems = Array.isArray(crosscheck?.items) ? crosscheck.items : []
  // Indices stay those of the full list: local rows first, then the AI model's drafts.
  const indexed = candidates.map((item, index) => ({ item, index }))
  const local = indexed.filter(({ item }) => !isDraft(item))
  const drafts = indexed.filter(({ item }) => isDraft(item))
  byId("review-candidates").replaceChildren(...local.map(({ item, index }) => candidateRow(item, index, checkItems)))
  byId("review-local").hidden = local.length === 0
  byId("review-draft-candidates").replaceChildren(...drafts.map(({ item, index }) => draftRow(item, index)))
  byId("review-drafts").hidden = drafts.length === 0
  const draftPages = [...new Set(drafts.map(({ item }) => item.source_page)
    .filter((page) => Number.isInteger(page) && page > 0))].sort((first, second) => first - second)
  byId("review-drafts-pages").textContent = draftPages.length ? " · these values are on " + pageList(draftPages) : ""
  form.hidden = candidates.length === 0
  byId("review-save").hidden = pending.length === 0
  byId("review-legend").textContent = local.some(({ item }) => !item.approved && !isByHand(item))
    ? "Select the values you verified against the source"
    : byHand.length ? "Tests found on this scan" : "Values detected in this document"
  // A draft with no date of its own does not decide the suggestion; the owner enters its date.
  const dated = pending.filter((item) => !isDraft(item) || item.date)
  const dates = new Set(dated.map((item) => item.date))
  const suggested = dates.size === 1 ? (dated[0].date ?? "") : ""
  const dateInput = byId("review-date")
  if (suggested || !quiet) {
    dateInput.value = suggested
    dateInput.dataset.suggested = suggested
    delete dateInput.dataset.cleared
  }
  clearFieldError(dateInput)
  updateReviewDate()

  const category = details.category
  const notes = []
  if (candidates.length && crosscheck) {
    const when = new Date(crosscheck.at)
    notes.push(["", "Compared with a second reading by " + (typeof crosscheck.model === "string" && crosscheck.model ? crosscheck.model : "an AI model") +
      " through OpenRouter" + (Number.isNaN(when.getTime()) ? "" : " on " + checkedFormat.format(when)) +
      ". Each value notes how the AI reading compared. Both readings are machine output."])
  }
  if (pending.length || stale.length || byHand.length) {
    if (byHand.length) notes.push(["", crosscheck ? byHandIntro : byHandOffState])
    if (pending.length) {
      notes.push(["", "Check each value, unit, reference range, and collection date against the original."])
    }
    if (stale.length) {
      const one = stale.length === 1
      notes.push(["", (one ? "One value read by AI was" : stale.length + " values read by AI were") +
        " read by an earlier version of the check, which may have matched " + (one ? "it" : "them") +
        " to the wrong test, so " + (one ? "it" : "they") + " cannot be saved from this review. " +
        "Run the check again on Blood panels (it asks before sending pages), or enter " +
        (one ? "the value" : "the values") + " by hand."])
    }
  } else if (candidates.length) {
    notes.push(["", candidates.length === 1
      ? "The value detected in this document is already saved."
      : "All " + candidates.length + " values detected in this document are already saved."])
  } else if (details.kind === "lab" && category !== "lab") {
    notes.push(["", "This looks like a laboratory report, but it is saved as “" + documentLabel({ category }) +
      "”. Its values appear here once the document type is set to Lab report. Use “Correct document type or date” above."])
  } else if (details.extraction === "manual") {
    const reason = review.record.media_type?.startsWith("image/") && !details.reason
      ? "Values are not read from image files."
      : manualReason(details.reason, category)
    // The OCR-unavailable sentence already says the values can be entered by hand.
    const byHand = category === "lab" && details.reason !== "ocr-unavailable"
    notes.push(["", reason + (byHand ? " You can enter verified results from the source manually." : "")])
  } else if (category === "request") {
    notes.push(["", "These are exam names from a request. Check for corresponding results in your records."])
    const unclear = (Array.isArray(details.interval_ambiguities) ? details.interval_ambiguities : [])
      .flatMap((entry) => Array.isArray(entry?.phrases) ? entry.phrases : [])
      .filter((phrase) => typeof phrase === "string" && phrase)
    if (unclear.length) {
      notes.push(["", "Some repeat intervals in this request conflict or could not be matched to one test, so they were not used: " +
        [...new Set(unclear)].map((phrase) => "“" + phrase + "”").join(", ") +
        ". Check the original request. You can set the interval agreed with your clinician on Blood panels, under Plan next exams."])
    }
  } else {
    notes.push(["", "No values are ready to review. You can enter verified results from the source manually."])
  }
  const pagesRead = pagesReadText(details)
  if (pagesRead) notes.push(["", pagesRead])
  if (details.method === "ocr") notes.push(["caution", scanCaution(category)])
  setReviewNotes(notes)
}

// A quiet reload keeps the current messages and form in place until the new state arrives.
async function loadReview(review, quiet = false) {
  const loading = Symbol()
  review.loading = loading
  if (!quiet) {
    setReviewNotes([["", "Loading document review…"]])
    byId("review-exams").hidden = true
    byId("review-form").hidden = true
    setSuccess("review", "")
  }
  try {
    const details = await request(reviewPath(review.record.id))
    if (activeReview === review && review.loading === loading) renderReview(review, details, quiet)
  } catch {
    if (activeReview !== review || review.loading !== loading) return
    byId("review-form").hidden = true
    if (quiet) {
      setReviewNotes([["", "Could not refresh this review. Close it and open it again to see its current state."]])
    } else {
      setReviewNotes([])
      setError("review", "Could not load the document review. Open it again to retry.")
    }
  }
}

function openReview(record, action) {
  const review = { record, action, candidates: [] }
  // A link names a row of the review that was shown; another review drops it (CR3).
  setByHandLink(null)
  activeReview = review
  byId("review-panel").hidden = false
  byId("review-title").textContent = "Review · " + record.title
  const original = statusPath + "/documents/" + encodeURIComponent(record.id)
  byId("review-source").href = original
  byId("review-drafts-source").href = original
  byId("document-correction").open = false
  showCorrectionFields(record)
  setSuccess("correction", "")
  byId("review-title").focus()
  loadReview(review)
}

function closeReview(restoreFocus) {
  const review = activeReview
  const panel = byId("review-panel")
  const hadFocus = panel.contains(document.activeElement)
  setByHandLink(null)
  activeReview = null
  panel.hidden = true
  if (!restoreFocus && !hadFocus) return
  const action = review && (byId(documentAnchor(review.record.id) + "-review") ?? review.action)
  if (action?.isConnected) action.focus()
  else if (restoreFocus) byId("document-entry").querySelector("summary").focus()
  else byId("documents-title").focus()
}

// Lowercase first: some capitals only fold to a plain letter once they are lowercase.
function searchable(text) {
  return text.toLowerCase().normalize("NFKD").replace(/\p{M}/gu, "")
}

function renderDocumentList() {
  const query = searchable(byId("document-search")?.value.trim() ?? "")
  const records = clinicalRecords.documents.filter((record) => {
    if (!query) return true
    const fields = [record.title, record.filename, documentLabel(record), record.note,
      ...(record.exam_groups ?? []).map((group) => group.label), ...(record.exam_names ?? [])]
    return searchable(fields.filter((field) => typeof field === "string" && field).join(" ")).includes(query)
  })
  byId("documents-empty").textContent = query ? "No matching documents." : "No files saved yet."
  const status = byId("document-search-status")
  if (status) status.textContent = query
    ? records.length + (records.length === 1 ? " matching document" : " matching documents")
    : ""
  renderList("documents", records, (record) => {
    const { row, line, heading } = listRow(record.title)
    row.id = documentAnchor(record.id)
    row.tabIndex = -1
    row.dataset.key = "document:" + record.id
    row.classList.toggle("shown", shownDocument === record.id)
    row.classList.toggle("linked", linkedDocument === record.id)
    heading.id = documentAnchor(record.id) + "-title"
    heading.tabIndex = -1
    const link = document.createElement("a")
    labelControl(link, "Download file", record.title)
    link.href = statusPath + "/documents/" + encodeURIComponent(record.id)
    link.setAttribute("download", "")
    const actions = document.createElement("div")
    actions.className = "source-actions"
    actions.append(link)
    const action = document.createElement("button")
    action.type = "button"
    action.id = documentAnchor(record.id) + "-review"
    action.dataset.key = "document:" + record.id + ":review"
    labelControl(action, "Review document", record.title)
    action.addEventListener("click", () => openReview(record, action))
    actions.append(action)
    const linked = clinicalRecords.results.filter((item) => item.document_id === record.id).length
    const derived = (clinicalRecords.followup ?? []).filter((item) => item.document_id === record.id).length
    const pending = record.pending_count > 0 ? record.pending_count : 0
    const handCount = byHandCount(record)
    const { trigger, panel } = removalControls("document", record, record.title,
      "Remove “" + record.title + "” (" + record.filename + ")? The saved file is deleted from this PC." +
      (pending ? " " + counted(pending, "detected value") + " not saved yet " + (pending === 1 ? "is" : "are") + " discarded with it." : "") +
      (handCount ? " Its list of " + counted(handCount, "result") + " to enter by hand is removed too." : "") +
      (derived ? " " + counted(derived, "item") + " it added to Plan next exams on Blood panels " + (derived === 1 ? "is" : "are") + " removed too." : "") +
      " To get it back you would need to add the file again.",
      !linked ? "" : typedFrom(record) === linked
        // Every linked result was typed from "Enter by hand" (HS m1).
        ? (linked === 1
          ? "This report has a result you saved from it. Remove that result under Lab results first."
          : "This report has " + linked + " results you saved from it. Remove those results under Lab results first.")
        : counted(linked, "saved lab result") + (linked === 1 ? " comes" : " come") +
          " from this document. Remove " + (linked === 1 ? "that result" : "those results") +
          " under Lab results first; then you can remove the document.")
    actions.append(trigger)
    line.append(actions)
    row.append(documentDateLine(record))
    if (pending) row.append(paragraph("item-flag", counted(pending, "value") + " to review"))
    if (handCount) row.append(paragraph("item-flag", byHandCountText(handCount)))
    if (record.extraction_method === "ocr") row.append(paragraph("caution", scanCaution(record.category)))
    if (record.extraction === "manual") row.append(paragraph("item-meta", manualReason(record.extraction_reason, record.category)))
    if (record.exam_groups?.length) {
      const tags = document.createElement("ul")
      tags.className = "tags"
      tags.setAttribute("aria-label", "Identified exam categories")
      for (const group of record.exam_groups) {
        const tag = document.createElement("li")
        tag.textContent = group.label
        tags.append(tag)
      }
      row.append(tags)
    }
    if (record.note) row.append(paragraph("item-note", record.note))
    row.append(panel)
    return row
  })
}

// Makes a saved document visible in the list, clearing a search that would hide it.
function showDocument(record, focus) {
  shownDocument = record.id
  renderDocumentList()
  if (!byId(documentAnchor(record.id))) {
    byId("document-search").value = ""
    renderDocumentList()
  }
  if (focus) byId(documentAnchor(record.id))?.focus()
}

// Finds a saved document named in the address, clearing a search that would hide its row.
function linkedRecord(id) {
  const record = clinicalRecords.documents.find((item) => item.id === id)
  if (!record) {
    setError("document", "The linked document is not in your saved records. It may have been removed.")
    byId("documents-title").focus()
    return null
  }
  if (!byId(documentAnchor(id))) {
    byId("document-search").value = ""
    shownDocument = null
    renderDocumentList()
  }
  return record
}

// Brings a document row into view, moves focus to its title and highlights it briefly.
function revealDocument(id) {
  if (!linkedRecord(id)) return
  window.clearTimeout(linkedTimer)
  linkedDocument = id
  const row = byId(documentAnchor(id))
  row.classList.add("linked")
  byId(documentAnchor(id) + "-title").focus({ preventScroll: true })
  row.scrollIntoView({ block: "start" })
  linkedTimer = window.setTimeout(() => {
    linkedDocument = null
    byId(documentAnchor(id))?.classList.remove("linked")
  }, 2500)
}

// An older link or bookmark to the exam plan or the reminder opens them on Blood panels.
// Replacing the address keeps Back from returning to the old one.
function followMovedAddress() {
  let name
  try {
    name = decodeURIComponent(location.hash.slice(1))
  } catch {
    return false
  }
  const target = movedAddresses.get(name)
  if (!target) return false
  location.replace(target)
  return true
}

// Follows #clinical-document-<id> and #review-<id>, from this page or from another one.
function followAddress() {
  let target
  try {
    target = decodeURIComponent(location.hash.slice(1))
  } catch {
    return
  }
  const match = /^(clinical-document|review)-([A-Za-z0-9_-]+)$/.exec(target)
  if (!match) return
  if (match[1] === "clinical-document") {
    revealDocument(match[2])
    return
  }
  const record = linkedRecord(match[2])
  if (record) openReview(record, byId(documentAnchor(record.id) + "-review"))
}

function renderDocuments() {
  renderDocumentList()
  renderExamCoverage()
}

function foldedName(name) {
  return typeof name === "string" ? name.trim().replace(/\s+/g, " ").toLocaleLowerCase() : ""
}

// How the report printed a result saved from an AI draft: its name when that differs from the
// one shown, and the section it was printed under. Other results have neither, and get "".
function printedAs(record) {
  const printed = typeof record.printed_name === "string" ? record.printed_name.trim() : ""
  const section = typeof record.printed_section === "string" ? record.printed_section.trim() : ""
  const name = printed && foldedName(printed) !== foldedName(record.name) ? printed : ""
  // The same wording as Blood panels: the printed name and section were read by the AI model.
  if (name) return "Printed name read by AI: " + name + (section ? ", under " + section : "")
  return section ? "Printed under (read by AI): " + section : ""
}

// The same labels as Blood panels: values saved by the cross-check, and values the owner checked.
function verificationBadge(record) {
  const badge = document.createElement("span")
  if (record.verification === "machine-checked") {
    badge.className = "tag machine"
    badge.textContent = "Machine-checked: two readings agreed"
  } else if (record.verification === "owner") {
    badge.className = "tag"
    badge.textContent = "You verified"
  } else {
    return null
  }
  const wrap = document.createElement("div")
  wrap.className = "result-badge"
  wrap.append(badge)
  // Saved under the full rule for scanned pages: the printed range and flag agreed as well.
  if (record.verification === "machine-checked" && record.agreement === "scan-strict") {
    const strict = document.createElement("span")
    strict.className = "tag machine"
    strict.textContent = "Range and flag compared too"
    wrap.append(" ", strict)
  }
  return wrap
}

function renderResults() {
  byId("results-machine-note").hidden = !clinicalRecords.results.some((record) => record.verification === "machine-checked")
  const names = new Map()
  for (const record of clinicalRecords.results) {
    const name = foldedName(record.name)
    names.set(name, (names.get(name) ?? 0) + 1)
  }
  renderList("results", clinicalRecords.results, (record) => {
    const { row, line } = listRow(record.name)
    const reported = [savedValueText(record.value), record.unit].filter(Boolean).join(" ")
    const value = document.createElement("span")
    // A result without a value says so, so it cannot be mistaken for zero.
    const hasValue = String(record.value ?? "").trim() !== ""
    value.className = hasValue ? "result-value" : "result-value missing"
    value.textContent = hasValue ? reported : "No value saved"
    line.append(value)
    // Two results of one name, such as a blood and a urine glucose, are told apart by how the
    // report printed them. Results with a name of their own leave the line out.
    const printed = names.get(foldedName(record.name)) > 1 ? printedAs(record) : ""
    if (printed) row.append(paragraph("item-meta printed-name", printed))
    const meta = paragraph("item-meta", "")
    meta.append(record.date ? dateNode(record.date) : "Collection date unconfirmed")
    if (record.reference_range) meta.append(" · Reported range " + record.reference_range)
    row.append(meta)
    const badge = verificationBadge(record)
    if (badge) row.append(badge)
    const actions = document.createElement("div")
    actions.className = "source-actions"
    const source = clinicalRecords.documents.find((document) => document.id === record.document_id)
    if (source) {
      const page = sourcePage(record)
      actions.append(sourceLink(source, "Source · " + source.title + (page ? " · " + page : "")))
    }
    const name = [record.name, reported].filter(Boolean).join(" ")
    const { trigger, panel } = removalControls("result", record, name + (record.date ? ", " + formatDate(record.date) : ""),
      "Remove the result “" + name + "”" + (record.date ? " from " + formatDate(record.date) : "") + "? " +
      (source ? "The source document “" + source.title + "” stays saved." : "To get it back you would need to enter it again."))
    actions.append(trigger)
    row.append(actions, panel)
    return row
  })
}

// Redraws the lists from what the page holds. A review of a document that is gone closes.
function renderRecords() {
  if (activeReview) {
    const record = clinicalRecords.documents.find((item) => item.id === activeReview.record.id)
    if (record) activeReview.record = record
    else closeReview(false)
  }
  renderDocuments()
  renderResults()
}

// Reloads documents and results.
async function refreshRecords() {
  let latest
  try {
    latest = await request("/status")
  } catch {
    return false
  }
  clinicalRecords = latest
  renderRecords()
  return true
}

// A quiet load is an automatic retry after a storage outage: it announces nothing until the
// result is known, and the Retry button stays where it is meanwhile.
async function loadRecords({ quiet = false } = {}) {
  const status = byId("refresh-status")
  const retry = byId("retry")
  if (!quiet) {
    status.classList.remove("error")
    status.textContent = "Loading medical records…"
    retry.hidden = true
  }
  try {
    clinicalRecords = await request("/status")
    renderDocuments()
    renderResults()
    byId("records-layout").inert = false
    status.classList.remove("error")
    status.textContent = ""
    retry.hidden = true
    if (!recordsDrawn) {
      recordsDrawn = true
      followAddress()
    }
  } catch (error) {
    // The storage notice above already says what is happening and what to do.
    const text = error?.storage ? "" : "Could not load medical records."
    status.classList.toggle("error", Boolean(text))
    if (status.textContent !== text) status.textContent = text
    retry.hidden = false
  }
}

function setSuccess(section, message) {
  byId(section + "-error").textContent = ""
  byId(section + "-status").textContent = message
}

function setError(section, message) {
  byId(section + "-status").textContent = ""
  byId(section + "-error").textContent = message
}

// Shows a problem next to the field it concerns and moves the keyboard there.
function setFieldError(input, message) {
  const id = input.id + "-error"
  let note = byId(id)
  if (!note) {
    note = paragraph("field-error", "")
    note.id = id
    input.closest(".field").append(note)
  }
  note.textContent = message
  input.setAttribute("aria-invalid", "true")
  const described = (input.getAttribute("aria-describedby") ?? "").split(" ").filter(Boolean)
  if (!described.includes(id)) input.setAttribute("aria-describedby", [...described, id].join(" "))
  input.focus()
}

function clearFieldError(input) {
  const id = input.id + "-error"
  const note = byId(id)
  if (!note) return
  note.textContent = ""
  input.removeAttribute("aria-invalid")
  const described = (input.getAttribute("aria-describedby") ?? "").split(" ").filter((item) => item && item !== id)
  if (described.length) input.setAttribute("aria-describedby", described.join(" "))
  else input.removeAttribute("aria-describedby")
}

function enteredValues(form) {
  return Object.fromEntries(Array.from(new FormData(form), ([key, value]) => [
    key, typeof value === "string" ? value.trim() : value,
  ]))
}

function jsonOptions(method, data) {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  }
}

// `dateField` is the input that receives the server's message when it rejects the date.
async function submit(form, section, operation, fallback, dateField) {
  const actions = form.querySelectorAll("button")
  const focused = document.activeElement
  for (const action of actions) action.disabled = true
  setSuccess(section, "")
  if (dateField) clearFieldError(dateField)
  try {
    await operation()
  } catch (error) {
    const dateProblem = error.status === 422 && dateField ? dateProblems.get(error.detail) : undefined
    if (dateProblem) setFieldError(dateField, dateProblem)
    else setError(section, error.status === 413 ? "Choose a smaller file." : fallback)
  } finally {
    for (const action of actions) action.disabled = false
    // A disabled button loses keyboard focus. Unless the operation moved it on purpose, return
    // it to the pressed button, or to the section heading when that button is no longer shown.
    if (document.activeElement === document.body && form.contains(focused)) {
      const target = focused.getClientRects().length ? focused : form.closest("section")?.querySelector("h2[tabindex]")
      target?.focus()
    }
  }
}

function savedDocumentMessage(record, created) {
  if (created === false) {
    return "This file was already saved. The saved copy keeps its own details: “" + record.title + "”, " +
      documentLabel(record) + ", " + (record.date ? formatDate(record.date) : "date unconfirmed") + "."
  }
  const handCount = byHandCount(record)
  // Before any check, the owner is told to run it before typing values (HS sign-off, D1 item 3).
  const beforeCheck = handCount && !record.crosscheck
    ? " If you plan to run the AI check on Blood panels, run it before typing values, so a result is not saved twice."
    : ""
  return "Document saved." + (record.pending_count > 0 ? " " + counted(record.pending_count, "value") + " to review." : "") +
    (handCount ? " " + byHandCountText(handCount) + "." + beforeCheck : "")
}

byId("document-form").addEventListener("submit", (event) => {
  event.preventDefault()
  const form = event.currentTarget
  const { file, ...metadata } = enteredValues(form)
  const type = fileTypes.get(file.name.split(".").at(-1).toLowerCase())
  if (!type || !file.size) {
    setError("document", "Select a PDF, JPEG, or PNG file.")
    return
  }
  if (file.size > 10 * 1024 * 1024 || file.name.length > 150) {
    setError("document", "Choose a file up to 10 MiB with a name of 150 characters or fewer.")
    return
  }
  submit(form, "document", async () => {
    const encodedMetadata = new TextEncoder().encode(JSON.stringify({ ...metadata, filename: file.name }))
    const known = new Set(clinicalRecords.documents.map((item) => item.id))
    let saved
    try {
      saved = await request("/documents", {
        method: "POST",
        headers: {
          "Content-Type": type,
          "X-Clinical-Metadata": btoa(String.fromCharCode(...encodedMetadata)),
        },
        body: file,
      }, uploadTimeout)
    } catch (error) {
      if (error.name !== "TimeoutError") throw error
      // The server keeps working after the browser stops waiting, so look for the result.
      setSuccess("document", "This is taking longer than expected. The document may still be saved — checking…")
      if (!await refreshRecords()) {
        setError("document", "Could not check whether the document was saved. Reload the page before you add it again.")
        return
      }
      const arrived = clinicalRecords.documents.find((item) => !known.has(item.id) && item.filename === file.name)
      if (arrived) {
        form.reset()
        showDocument(arrived, false)
        setSuccess("document", savedDocumentMessage(arrived, true))
      } else {
        setError("document", "The document is not in your records yet. It may still be processing: wait a minute, then save it again. A file that is already saved is not added twice.")
      }
      return
    }
    const { created, ...record } = saved
    clinicalRecords.documents = clinicalRecords.documents.filter((item) => item.id !== record.id)
    clinicalRecords.documents.push(record)
    form.reset()
    showDocument(record, created === false)
    renderExamCoverage()
    const message = savedDocumentMessage(record, created)
    setSuccess("document", message)
    if (!await refreshRecords()) setSuccess("document", message + " Reload the page to refresh the lists.")
  }, "Could not save the document. Check its file type and details, then retry.", byId("document-date"))
})

byId("close-review").addEventListener("click", () => closeReview(true))

byId("document-correction-form").addEventListener("submit", (event) => {
  event.preventDefault()
  const form = event.currentTarget
  const review = activeReview
  if (!review) return
  const { category, date } = enteredValues(form)
  submit(form, "correction", async () => {
    const updated = await request("/documents/" + encodeURIComponent(review.record.id),
      jsonOptions("PATCH", { category, date: date || null }))
    review.record = updated
    clinicalRecords.documents = clinicalRecords.documents.map((record) => record.id === updated.id ? updated : record)
    renderDocuments()
    if (activeReview === review) {
      showCorrectionFields(updated)
      setSuccess("correction", "Document corrections saved.")
      // The values on offer depend on the saved type, so the review follows the server again.
      loadReview(review, true)
    }
    if (!await refreshRecords() && activeReview === review) {
      setSuccess("correction", "Corrections saved. Reload the page to refresh the lists.")
    }
  }, "Could not save the document corrections. Check the type and date.", byId("review-document-date"))
})

byId("review-form").addEventListener("submit", (event) => {
  event.preventDefault()
  const form = event.currentTarget
  const review = activeReview
  if (!review) return
  const values = new FormData(form)
  const date = values.get("date")
  const indices = values.getAll("indices").map(Number)
  if (!indices.length) {
    setError("review", "Select at least one checked result.")
    return
  }
  if (indices.some((index) => review.candidates[index]?.date && review.candidates[index].date !== date)) {
    setError("review", "Select results from the confirmed collection date. Enter a corrected value manually if the source date differs.")
    return
  }
  submit(form, "review", async () => {
    let result
    try {
      result = await request(reviewPath(review.record.id), jsonOptions("POST", { date, indices }))
    } catch (error) {
      if (error.status === 409) {
        // A selected AI draft came from an earlier version of the cross-check. Refresh the
        // review so such drafts show as not selectable, then give the server's reason.
        if (activeReview === review) {
          await loadReview(review, true)
          setError("review", sentence(error.detail) ||
            "An AI draft you selected was read by an earlier version of the check and may sit on the wrong test, so it cannot be saved. Run the check again on Blood panels (it asks before sending pages), then review its drafts.")
        }
        return
      }
      if (error.status !== 422 || error.detail !== "Select valid results from a lab report") throw error
      // The document type or its list of values changed after this review was opened.
      if (activeReview === review) {
        await loadReview(review, true)
        setError("review", "These values could not be saved because the document changed. The review was refreshed. Check it and try again.")
      }
      return
    }
    if (activeReview === review) {
      const fromDrafts = indices.some((index) => isDraft(review.candidates[index]))
      setSuccess("review", result.saved === 0
        ? "Those values were already saved."
        : "Saved " + counted(result.saved, "checked result") + "." +
          (fromDrafts ? " Values read by AI only that you approved are saved as verified by you." : ""))
      await loadReview(review, true)
    }
    if (!await refreshRecords() && activeReview === review) {
      setSuccess("review", "Results saved. Reload the page to refresh the lab results.")
    }
  }, "Could not save the selected results. Check the collection date and try again.", byId("review-date"))
})

byId("review-form").addEventListener("change", (event) => {
  if (event.target.name === "indices") updateReviewDate()
})

// A date the owner types is theirs: it is not cleared or replaced as the selection changes.
byId("review-date").addEventListener("input", (event) => {
  delete event.currentTarget.dataset.suggested
  delete event.currentTarget.dataset.cleared
})

// The browser's own bubble would not say which date is needed, so the field says it instead.
byId("review-date").addEventListener("invalid", (event) => {
  const input = event.currentTarget
  if (!input.validity.valueMissing) return
  event.preventDefault()
  setFieldError(input, activeReview && draftsNeedDate(activeReview)
    ? "A collection date is needed to approve values read by AI only."
    : "Enter the confirmed collection date.")
})

byId("result-form").addEventListener("submit", (event) => {
  event.preventDefault()
  const form = event.currentTarget
  const values = enteredValues(form)
  const link = byHandLink
  if (link) Object.assign(values, { document_id: link.document_id, source_page: link.source_page, exam_key: link.exam_key })
  submit(form, "result", async () => {
    let record
    try {
      record = await request("/results", jsonOptions("POST", values))
    } catch (error) {
      // The row is gone or already has a result (409): the server's sentence says which (D1).
      // The row is gone, already has a result, or the name names another test (D1, CR7).
      const refusal = link && (error.status === 409 || error.status === 422) &&
        typeof error.detail === "string" && Object.hasOwn(byHandLinkErrors, error.detail)
        ? byHandLinkErrors[error.detail] : undefined
      if (typeof refusal === "function") {
        setError("result", refusal(link))
        return
      }
      throw error
    }
    clinicalRecords.results = clinicalRecords.results.filter((item) => item.id !== record.id)
    clinicalRecords.results.push(record)
    renderResults()
    // The owner may have opened another row's entry while this one was saving (L4).
    if (byHandLink === link) {
      form.reset()
      if (link) setByHandLink(null)
    }
    setSuccess("result", "Lab result saved.")
    if (link) {
      // The row now reads as entered, and the document's counts change.
      const refreshed = await refreshRecords()
      if (activeReview?.record.id === link.document_id) await loadReview(activeReview, true)
      if (!refreshed) setSuccess("result", "Lab result saved. Reload the page to refresh the lists.")
    }
  }, "Could not save the lab result. Check the reported value and collection date.", byId("result-date"))
})

// The refusals of a by-hand link, by the server's stable `detail` code (CR7).
const byHandLinkErrors = Object.freeze({
  by_hand_link_missing: () => "This test is not listed to enter by hand on that page of the report. Reload the page, then try again.",
  by_hand_entered: () => "A result for this test on that page of the report is already entered. To enter it again, remove the saved result under Lab results first.",
  by_hand_key_taken: () => "A result with this name, value and unit is already saved from this page of the report. Check the saved results under Lab results.",
  by_hand_name_mismatch: (link) => "The test name you typed is not " + link.name + ". Type the name as printed for this row, or use Unlink from the report to save it on its own.",
})

byId("result-link-clear")?.addEventListener("click", () => {
  setByHandLink(null)
  byId("result-name").focus()
})

byId("retry").addEventListener("click", () => loadRecords())
byId("document-search")?.addEventListener("input", () => {
  shownDocument = null
  renderDocumentList()
})
for (const id of pastDateFields) {
  byId(id).addEventListener("input", (event) => clearFieldError(event.currentTarget))
}
// The page can stay open past midnight, so the latest allowed date is checked again on use.
document.addEventListener("focusin", (event) => {
  if (event.target.type === "date") applyDateLimits()
})
window.addEventListener("hashchange", () => {
  if (followMovedAddress()) return
  if (recordsDrawn) followAddress()
})
applyDateLimits()
if (!followMovedAddress()) loadRecords()
