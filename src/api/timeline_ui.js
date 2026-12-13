"use strict"

// Timeline and journal (HEALTH_RECORD_EXTENSIONS.md sections 5 and 6, task EXT-20).
// A day-grouped list, newest first, of lab reports, documents, workouts, medicine dates the
// owner entered and the owner's own notes. Notes are the owner's words, shown as written; no
// part of this page sends them anywhere but this PC's own dashboard.

const byId = (id) => document.getElementById(id)
const timelinePath = "/v1/timeline"
const journalPath = "/v1/journal"
const requestTimeout = 15000
const idPattern = /^[0-9a-f]{32}$/
const datePattern = /^\d{4}-\d{2}-\d{2}$/
const timePattern = /^([01]\d|2[0-3]):[0-5]\d$/
const tagPattern = /^[\p{L}\p{N} -]{1,32}$/u
const maxTags = 8
const maxText = 4000
const maxWindowDays = 366
const titleLength = 80
const dateFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" })
const dayFormat = new Intl.DateTimeFormat(undefined, { weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: "UTC" })
const narrowScreen = typeof window.matchMedia === "function" ? window.matchMedia("(max-width: 36rem)") : null

// Filter chips and the event kinds each one asks the server for (design section 6).
const filters = {
  all: { kinds: null, noun: "everything", empty: "Nothing recorded in this period." },
  results: { kinds: ["lab_report"], noun: "lab reports", empty: "No lab reports in this period." },
  documents: { kinds: ["document"], noun: "documents", empty: "No documents in this period." },
  workouts: { kinds: ["workout"], noun: "workouts", empty: "No workouts in this period." },
  medicines: { kinds: ["medicine_start", "medicine_stop", "medicine_dose"], noun: "medicine dates", empty: "No medicine dates in this period." },
  journal: { kinds: ["journal"], noun: "notes", empty: "No notes in this period." },
}
const kindLabels = {
  lab_report: "Lab report",
  document: "Document",
  workout: "Workout",
  medicine_start: "Medicine",
  medicine_stop: "Medicine",
  medicine_dose: "Medicine",
  journal: "Note",
}
const kindCategories = {
  lab_report: "labs",
  document: "records",
  workout: "activity",
  medicine_start: "neutral",
  medicine_stop: "neutral",
  medicine_dose: "neutral",
  journal: "neutral",
}
const medicineEvents = { medicine_start: "Start date", medicine_stop: "Stop date", medicine_dose: "Dose logged" }
const medicineKinds = { medicine: "Medicine", supplement: "Supplement" }
const formWords = {
  tablet: "Tablet", capsule: "Capsule", liquid: "Liquid", injection: "Injection", topical: "Topical",
  patch: "Patch", inhaler: "Inhaler", drops: "Drops", powder: "Powder", other: "Other form",
}
// The same words as Medical records (clinical_ui.js documentLabel).
const documentWords = {
  lab: "Lab report",
  request: "Exam request",
  referral: "Exam request",
  prescription: "Prescription",
  imaging: "Imaging report",
  other: "Clinical document",
}

const text = {
  loading: "Loading your timeline…",
  storage: "Local storage is unavailable right now. Try again in a moment.",
  unreadable: "The timeline could not be read on this PC.",
  offline: "Your timeline could not be loaded. Check that the dashboard is still running, then try again.",
  badPeriod: "This period could not be shown. Choose another period.",
  hidden: "Note text hidden",
  saveConflict: "This note was changed in another window, so your changes were not saved. Reload the timeline, then edit it again.",
  saveMissing: "This note is no longer saved. Reload the timeline to see it as it is now.",
  saveInvalid: "The note could not be saved. Check the fields and try again.",
  saveTooLong: "This note is too long to save. Shorten it and try again.",
  saveStorage: "Local storage is unavailable right now. Nothing was saved. Try again in a moment.",
  saveOffline: "The note could not be saved. Check that the dashboard is still running, then try again.",
}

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

// ----- Helpers -------------------------------------------------------------------------------

async function request(url, options = {}) {
  let response
  try {
    response = await fetch(url, {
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
    throw error
  }
  storage.recovered()
  if (response.status === 204) return null
  return response.json()
}

function jsonOptions(method, data) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }
}

function element(tag, className, content) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (content !== undefined) node.textContent = content
  return node
}

function setText(node, value) {
  if (node && node.textContent !== value) node.textContent = value
}

function str(value) {
  return typeof value === "string" ? value : ""
}

function validDate(value) {
  if (typeof value !== "string" || !datePattern.test(value)) return false
  const [year, month, day] = value.split("-").map(Number)
  const date = new Date(Date.UTC(year, month - 1, day))
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day
}

function utcDate(value) {
  const [year, month, day] = value.split("-").map(Number)
  return new Date(Date.UTC(year, month - 1, day))
}

function formatDate(value) {
  return validDate(value) ? dateFormat.format(utcDate(value)) : ""
}

function addDays(value, days) {
  const date = utcDate(value)
  date.setUTCDate(date.getUTCDate() + days)
  return date.toISOString().slice(0, 10)
}

function daysBetween(first, last) {
  return Math.round((utcDate(last) - utcDate(first)) / 86400000)
}

function localToday() {
  const now = new Date()
  return new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate())).toISOString().slice(0, 10)
}

function browserZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"
  } catch {
    return "UTC"
  }
}

function duration(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return null
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return minutes + " min"
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return hours + " h" + (rest ? " " + rest + " min" : "")
}

function shortText(value) {
  const flat = value.replace(/\s+/g, " ").trim()
  const characters = [...flat]
  return characters.length > titleLength ? characters.slice(0, titleLength).join("").trimEnd() + "…" : flat
}

function foldTag(tag) {
  return tag.toLocaleLowerCase()
}

function validTags(value) {
  return Array.isArray(value) ? value.filter((tag) => typeof tag === "string" && tag.trim()) : []
}

// ----- Page --------------------------------------------------------------------------------

const status = byId("timeline-status")
const timelineError = byId("timeline-error")
const retry = byId("timeline-retry")
const empty = byId("timeline-empty")
const daysNode = byId("timeline-days")
const moreButton = byId("timeline-more")
const periodLine = byId("period-line")
const hideToggle = byId("hide-notes")
const composer = byId("composer")
const noteEditor = byId("note-editor")
const noteConfirm = byId("note-confirm")

const storage = storageNotice((node) => document.querySelector("#timeline-content > .intro").after(node), () => load({ reset: true }))
timelineError.setAttribute("data-storage-line", "")

let filter = "all"
let rangeChoice = "90"
let customRange = null
let hideNotes = false
let events = []
let nextBefore = null
let sequence = 0
let loadedOnce = false
let editing = null
let confirming = null
let returnFocus = null
let eventCounter = 0
// Page memory only: which events are open.
const expanded = new Set()

function currentWindow() {
  const today = localToday()
  if (rangeChoice === "custom" && customRange) return customRange
  const days = Number(rangeChoice)
  return { first: addDays(today, -(days - 1)), last: today }
}

function eventKey(event) {
  const id = event.entry_id ?? event.dose_id ?? event.document_id ?? event.ref ?? event.medicine_id ?? ""
  return event.kind + ":" + id + ":" + event.date
}

function validEvent(event) {
  if (!event || typeof event !== "object" || !Object.hasOwn(kindLabels, event.kind) || !validDate(event.date)) return false
  if (event.kind === "journal") return idPattern.test(event.entry_id ?? "") && typeof event.text === "string"
  if (event.kind.startsWith("medicine_")) return idPattern.test(event.medicine_id ?? "")
  return true
}

async function load({ reset = true } = {}) {
  const mine = ++sequence
  const period = currentWindow()
  const query = new URLSearchParams({ timezone: browserZone(), first: period.first, last: period.last })
  const kinds = filters[filter].kinds
  if (kinds) query.set("kinds", kinds.join(","))
  if (!reset && nextBefore) query.set("before", nextBefore)
  setText(timelineError, "")
  retry.hidden = true
  moreButton.disabled = true
  setText(periodLine, "From " + formatDate(period.first) + " to " + formatDate(period.last) + ".")
  if (reset) setText(status, text.loading)
  try {
    const payload = await request(`${timelinePath}?${query}`)
    if (mine !== sequence) return
    const received = (Array.isArray(payload?.events) ? payload.events : []).filter(validEvent)
    const firstNew = reset ? 0 : events.length
    events = reset ? received : events.concat(received)
    nextBefore = typeof payload?.next_before === "string" && payload.next_before ? payload.next_before : null
    loadedOnce = true
    render()
    const noun = filters[filter].noun
    setText(status, events.length
      ? "Showing " + noun + " from " + formatDate(period.first) + " to " + formatDate(period.last) + "."
      : filters[filter].empty)
    if (!reset) focusEvent(events[firstNew])
  } catch (error) {
    if (mine !== sequence) return
    setText(status, "")
    if (error.storage) setText(timelineError, text.storage)
    else if (error.status === 503) setText(timelineError, text.unreadable)
    else if (error.status === 422) setText(timelineError, text.badPeriod)
    else setText(timelineError, text.offline)
    retry.hidden = false
    if (reset) {
      events = []
      nextBefore = null
      daysNode.replaceChildren()
      empty.hidden = true
      moreButton.hidden = true
    }
  } finally {
    if (mine === sequence) moreButton.disabled = false
  }
}

function render() {
  const days = new Map()
  for (const event of events) {
    if (!days.has(event.date)) days.set(event.date, [])
    days.get(event.date).push(event)
  }
  // A day with nothing has no row; there is never a "0" line.
  const items = []
  for (const [day, list] of days) {
    const li = element("li", "tl-day")
    const heading = element("h2", "tl-day-title", dayFormat.format(utcDate(day)))
    heading.id = "day-" + day
    heading.tabIndex = -1
    const ul = element("ul", "tl-events")
    ul.setAttribute("aria-labelledby", heading.id)
    for (const event of list) ul.append(eventNode(event))
    li.append(heading, ul)
    items.push(li)
  }
  daysNode.replaceChildren(...items)
  empty.hidden = events.length > 0
  setText(empty, filters[filter].empty)
  moreButton.hidden = !nextBefore
}

function eventNode(event) {
  const key = eventKey(event)
  const open = expanded.has(key)
  const li = element("li", "tl-event")
  li.dataset.kind = event.kind
  eventCounter += 1
  const detailId = "event-" + eventCounter
  const heading = element("h3", "tl-event-heading")
  const toggle = element("button", "tl-event-toggle")
  toggle.type = "button"
  toggle.dataset.key = key
  toggle.setAttribute("aria-expanded", String(open))
  toggle.setAttribute("aria-controls", detailId)
  const kind = element("span", "tl-kind", kindLabels[event.kind])
  kind.dataset.category = kindCategories[event.kind]
  const main = element("span", "tl-event-main")
  const title = titleOf(event)
  main.append(element("span", title.missing ? "tl-event-title tl-missing" : "tl-event-title", title.text))
  const meta = metaOf(event)
  if (meta) main.append(element("span", "tl-event-meta", meta))
  if (event.kind === "journal" && !hideNotes) {
    const tags = validTags(event.tags)
    if (tags.length) {
      const tagLine = element("span", "tl-event-tags")
      for (const tag of tags) tagLine.append(element("span", "tl-tag", tag))
      main.append(tagLine)
    }
  }
  toggle.append(kind, main, element("span", "tl-chevron"))
  heading.append(toggle)
  const detail = element("div", "tl-event-detail")
  detail.id = detailId
  detail.hidden = !open
  if (open) detail.append(...detailOf(event))
  toggle.addEventListener("click", () => {
    const opening = detail.hidden
    detail.hidden = !opening
    toggle.setAttribute("aria-expanded", String(opening))
    if (opening) {
      expanded.add(key)
      detail.replaceChildren(...detailOf(event))
    } else {
      expanded.delete(key)
    }
  })
  li.append(heading, detail)
  return li
}

function medicineName(event) {
  return str(event.name) || "Name not recorded"
}

function formWord(value) {
  return formWords[value] ?? "Form not recorded"
}

// The collapsed line of an event (design section 6, "Title").
function titleOf(event) {
  switch (event.kind) {
    case "lab_report":
      if (str(event.title)) return { text: event.title }
      // Results typed in by hand have no source document; do not call them a report.
      return { text: str(event.document_id) ? "Lab report" : "Results entered by hand" }
    case "document": {
      const category = documentWords[event.category] ?? "Clinical document"
      return { text: (str(event.title) || "Untitled document") + " · " + category }
    }
    case "workout": {
      const length = duration(event.duration_seconds)
      return { text: (str(event.name) || "Workout") + " · " + (length ?? "Duration not recorded") }
    }
    case "medicine_start":
    case "medicine_stop":
    case "medicine_dose":
      return { text: medicineName(event) + " · " + formWord(event.form) + " · " + medicineEvents[event.kind] }
    case "journal":
      return hideNotes ? { text: text.hidden, missing: true } : { text: shortText(event.text) || "Empty note", missing: !event.text.trim() }
    default:
      return { text: "" }
  }
}

function metaOf(event) {
  return timePattern.test(event.time ?? "") ? event.time : ""
}

function link(href, label) {
  const anchor = element("a", "tl-link", label)
  anchor.href = href
  return anchor
}

function line(className, content) {
  return element("p", className, content)
}

// The expanded part of an event (design section 6, "Detail on expand"). Links are rebuilt from
// IDs checked here, never taken from the payload.
function detailOf(event) {
  const nodes = []
  switch (event.kind) {
    case "lab_report": {
      nodes.push(Number.isInteger(event.test_count) && event.test_count >= 0
        ? line("tl-detail-line", event.test_count === 1 ? "1 test" : event.test_count + " tests")
        : line("tl-detail-line tl-missing", "Test count not recorded"))
      const links = element("p", "tl-links")
      links.append(link("/panels", "Open Blood panels"))
      if (idPattern.test(event.document_id ?? "")) links.append(link("/records#clinical-document-" + event.document_id, "Open the report in Medical records"))
      nodes.push(links)
      break
    }
    case "document": {
      nodes.push(line("tl-detail-line", documentWords[event.category] ?? "Clinical document"))
      if (idPattern.test(event.document_id ?? "")) {
        const links = element("p", "tl-links")
        links.append(link("/records#clinical-document-" + event.document_id, "Open in Medical records"))
        nodes.push(links)
      }
      break
    }
    case "workout": {
      const length = duration(event.duration_seconds)
      nodes.push(length === null ? line("tl-detail-line tl-missing", "Duration not recorded") : line("tl-detail-line", "Duration " + length))
      if (idPattern.test(event.ref ?? "")) {
        const links = element("p", "tl-links")
        links.append(link("/training/workouts/" + event.ref, "Open workout"))
        nodes.push(links)
      }
      break
    }
    case "medicine_start":
    case "medicine_stop":
    case "medicine_dose": {
      nodes.push(line("tl-detail-line", (medicineKinds[event.medicine_kind] ?? "Kind not recorded") + " · " + formWord(event.form)))
      const amount = str(event.amount_text)
      nodes.push(amount
        ? line("tl-detail-line tl-preserve", "Amount (as entered): " + amount)
        : line("tl-detail-line tl-missing", "Amount not entered"))
      const links = element("p", "tl-links")
      links.append(link("/medicines#medicine-" + event.medicine_id, "Open in Medicines and supplements"))
      nodes.push(links)
      break
    }
    case "journal": {
      if (hideNotes) {
        nodes.push(line("tl-detail-line tl-missing", text.hidden))
      } else {
        nodes.push(line("tl-note-text", event.text))
        const tags = validTags(event.tags)
        if (tags.length) {
          const list = element("ul", "tl-tag-list")
          list.setAttribute("aria-label", "Tags")
          for (const tag of tags) list.append(element("li", "tl-tag", tag))
          nodes.push(list)
        }
      }
      const actions = element("div", "tl-note-actions")
      const edit = element("button", "", "Edit note")
      edit.type = "button"
      edit.addEventListener("click", () => openNoteEditor(event, edit))
      const remove = element("button", "", "Delete note")
      remove.type = "button"
      remove.addEventListener("click", () => openNoteConfirm(event, remove))
      actions.append(edit, remove)
      nodes.push(actions)
      break
    }
  }
  return nodes
}

function focusEvent(event) {
  if (!event) return
  const key = eventKey(event)
  const toggle = [...daysNode.querySelectorAll(".tl-event-toggle")].find((node) => node.dataset.key === key)
  toggle?.focus()
}

// ----- Filters, period and note hiding -------------------------------------------------------

function pressOnly(group, button) {
  for (const chip of group.querySelectorAll(".tl-chip")) {
    const pressed = String(chip === button)
    if (chip.getAttribute("aria-pressed") !== pressed) chip.setAttribute("aria-pressed", pressed)
  }
}

byId("kind-chips").addEventListener("click", (event) => {
  const button = event.target.closest(".tl-chip[data-filter]")
  if (!button || !Object.hasOwn(filters, button.dataset.filter) || button.dataset.filter === filter) return
  filter = button.dataset.filter
  pressOnly(byId("kind-chips"), button)
  load({ reset: true })
})

byId("range-chips").addEventListener("click", (event) => {
  const button = event.target.closest(".tl-chip[data-range]")
  if (!button) return
  const choice = button.dataset.range
  const form = byId("custom-range")
  pressOnly(byId("range-chips"), button)
  if (choice === "custom") {
    const period = currentWindow()
    byId("range-first").value = period.first
    byId("range-last").value = period.last
    form.hidden = false
    byId("range-first").focus()
    return
  }
  form.hidden = true
  setText(byId("range-field-error"), "")
  if (choice === rangeChoice) return
  rangeChoice = choice
  customRange = null
  load({ reset: true })
})

byId("custom-range").addEventListener("submit", (event) => {
  event.preventDefault()
  const first = byId("range-first").value
  const last = byId("range-last").value
  const error = byId("range-field-error")
  for (const id of ["range-first", "range-last"]) byId(id).removeAttribute("aria-invalid")
  let problem = ""
  if (!validDate(first) || !validDate(last) || byId("range-first").validity.badInput || byId("range-last").validity.badInput) problem = "Enter both dates in full."
  else if (first < "1900-01-01") problem = "Choose a start date from 1 Jan 1900."
  else if (first > last) problem = "The start of the period is after its end."
  else if (daysBetween(first, last) + 1 > maxWindowDays) problem = "Choose a period of up to 366 days."
  if (problem) {
    setText(error, problem)
    byId(!validDate(first) ? "range-first" : "range-last").setAttribute("aria-invalid", "true")
    byId(!validDate(first) ? "range-first" : "range-last").focus()
    return
  }
  setText(error, "")
  rangeChoice = "custom"
  customRange = { first, last }
  load({ reset: true })
})

hideToggle.addEventListener("click", () => {
  hideNotes = !hideNotes
  hideToggle.setAttribute("aria-pressed", String(hideNotes))
  render()
})

retry.addEventListener("click", () => load({ reset: !loadedOnce || !events.length }))
moreButton.addEventListener("click", () => load({ reset: false }))

// ----- Note forms (composer and editor) ------------------------------------------------------

// A tag field: an input, an Add tag button and a list of removable chips.
function tagField(prefix) {
  const input = byId(prefix + "-tag")
  const add = byId(prefix + "-tag-add")
  const list = byId(prefix + "-tags")
  const error = byId(prefix + "-tag-field-error")
  let tags = []

  function draw() {
    list.replaceChildren(...tags.map((tag) => {
      const li = element("li", "tl-tag-chip")
      const remove = element("button", "tl-tag-remove", "Remove")
      remove.type = "button"
      remove.setAttribute("aria-label", "Remove tag " + tag)
      remove.addEventListener("click", () => {
        tags = tags.filter((item) => item !== tag)
        draw()
        input.focus()
      })
      li.append(element("span", "tl-tag", tag), remove)
      return li
    }))
    list.hidden = tags.length === 0
  }

  // Adds what is typed; returns false and says why when it cannot be added.
  function addTyped() {
    const value = input.value.trim().replace(/\s+/g, " ")
    setText(error, "")
    input.removeAttribute("aria-invalid")
    if (!value) return true
    let problem = ""
    if (!tagPattern.test(value)) problem = "Use 1 to 32 letters, numbers, spaces or hyphens."
    else if (tags.some((tag) => foldTag(tag) === foldTag(value))) problem = "This tag is already on the note."
    else if (tags.length >= maxTags) problem = "A note can have up to 8 tags."
    if (problem) {
      setText(error, problem)
      input.setAttribute("aria-invalid", "true")
      return false
    }
    tags.push(value)
    input.value = ""
    draw()
    return true
  }

  add.addEventListener("click", () => {
    addTyped()
    input.focus()
  })
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return
    event.preventDefault()
    addTyped()
  })
  draw()

  return {
    get tags() { return tags.slice() },
    set(value) {
      tags = validTags(value).slice(0, maxTags)
      input.value = ""
      setText(error, "")
      input.removeAttribute("aria-invalid")
      draw()
    },
    addTyped,
  }
}

const composerTags = tagField("note")
const editorTags = tagField("edit")

function clearFieldErrors(form) {
  for (const node of form.querySelectorAll(".field-error")) setText(node, "")
  for (const node of form.querySelectorAll("[aria-invalid]")) node.removeAttribute("aria-invalid")
}

// Reads one note form. `prefix` is "note" (composer) or "edit" (editor).
function readNote(prefix, tags) {
  const form = byId(prefix === "note" ? "composer-form" : "note-editor-form")
  clearFieldErrors(form)
  // A tag still in the tag field is added with the note, or says why it cannot be.
  const tagProblem = !tags.addTyped()
  const dateInput = byId(prefix + "-date")
  const timeInput = byId(prefix + "-time")
  const textInput = byId(prefix + "-text")
  const note = {
    entry_date: dateInput.value,
    time: timeInput.value || null,
    text: textInput.value.trim(),
    tags: tags.tags,
  }
  const latest = addDays(localToday(), 1)
  let valid = !tagProblem
  const fail = (id, message, control) => {
    setText(byId(id), message)
    control.setAttribute("aria-invalid", "true")
    valid = false
  }
  if (dateInput.validity.badInput || (note.entry_date && !validDate(note.entry_date))) fail(prefix + "-date-field-error", "Enter a full date.", dateInput)
  else if (!note.entry_date) fail(prefix + "-date-field-error", "Enter the date of the note.", dateInput)
  else if (note.entry_date < "1900-01-01" || note.entry_date > latest) fail(prefix + "-date-field-error", "Enter a date from 1 Jan 1900 to " + formatDate(latest) + ".", dateInput)
  if (timeInput.validity.badInput || (note.time && !timePattern.test(note.time))) fail(prefix + "-time-field-error", "Enter a time as hours and minutes, or leave it empty.", timeInput)
  if (!note.text) fail(prefix + "-text-field-error", "Write the note first.", textInput)
  else if ([...note.text].length > maxText) fail(prefix + "-text-field-error", "Use 4,000 characters or fewer.", textInput)
  return valid ? note : null
}

function focusFirstInvalid(form) {
  form.querySelector("[aria-invalid='true']")?.focus()
}

function writeErrorText(error) {
  if (error.status === 409) return text.saveConflict
  if (error.status === 404) return text.saveMissing
  if (error.status === 413) return text.saveTooLong
  if (error.status === 422) return text.saveInvalid
  if (error.status === 503) return text.saveStorage
  return text.saveOffline
}

function resetComposerDate() {
  const today = localToday()
  byId("note-date").value = today
  byId("note-date").max = addDays(today, 1)
}

byId("composer-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  const save = byId("composer-save")
  const composerStatus = byId("composer-status")
  if (save.disabled) return
  composerStatus.classList.remove("error")
  const note = readNote("note", composerTags)
  if (!note) {
    composerStatus.classList.add("error")
    setText(composerStatus, "Check the highlighted fields.")
    focusFirstInvalid(byId("composer-form"))
    return
  }
  save.disabled = true
  save.setAttribute("aria-busy", "true")
  setText(composerStatus, "Saving…")
  try {
    await request(journalPath, jsonOptions("POST", note))
    byId("note-text").value = ""
    byId("note-time").value = ""
    composerTags.set([])
    updateCount()
    setText(composerStatus, "Note saved for " + formatDate(note.entry_date) + ".")
    loadTags()
    await load({ reset: true })
  } catch (error) {
    composerStatus.classList.add("error")
    setText(composerStatus, writeErrorText(error))
  } finally {
    save.disabled = false
    save.removeAttribute("aria-busy")
  }
})

function updateCount() {
  const length = [...byId("note-text").value].length
  setText(byId("note-text-count"), length ? length + " of 4,000 characters." : "Up to 4,000 characters.")
}
byId("note-text").addEventListener("input", updateCount)

// ----- Note editor and deletion --------------------------------------------------------------

function openDialog(dialog, opener, focusTarget) {
  returnFocus = opener
  if (!dialog.open) dialog.showModal()
  focusTarget.focus()
}

function closeDialog(dialog, target = returnFocus) {
  if (dialog.open) dialog.close()
  ;(target?.isConnected ? target : byId("page-title")).focus()
}

for (const [dialog, cancel] of [[noteEditor, "note-editor-cancel"], [noteConfirm, "note-confirm-cancel"]]) {
  byId(cancel).addEventListener("click", () => closeDialog(dialog))
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault()
    closeDialog(dialog)
  })
}

function openNoteEditor(event, opener) {
  editing = event
  clearFieldErrors(byId("note-editor-form"))
  setText(byId("note-editor-error"), "")
  byId("note-editor-reload").hidden = true
  byId("edit-date").value = event.date
  byId("edit-date").max = addDays(localToday(), 1)
  byId("edit-time").value = timePattern.test(event.time ?? "") ? event.time : ""
  byId("edit-text").value = event.text
  editorTags.set(event.tags)
  byId("note-editor-save").disabled = false
  openDialog(noteEditor, opener, byId("note-editor-title"))
}

byId("note-editor-form").addEventListener("submit", async (submit) => {
  submit.preventDefault()
  const save = byId("note-editor-save")
  if (save.disabled || !editing) return
  setText(byId("note-editor-error"), "")
  byId("note-editor-reload").hidden = true
  const note = readNote("edit", editorTags)
  if (!note) {
    setText(byId("note-editor-error"), "Check the highlighted fields.")
    focusFirstInvalid(byId("note-editor-form"))
    return
  }
  save.disabled = true
  save.setAttribute("aria-busy", "true")
  const target = editing
  try {
    await request(`${journalPath}/${target.entry_id}`, jsonOptions("PUT", { ...note, revision: target.revision }))
    noteEditor.close()
    expanded.add(eventKey({ ...target, date: note.entry_date }))
    loadTags()
    await load({ reset: true })
    setText(status, "Note saved for " + formatDate(note.entry_date) + ".")
    focusAfterChange(target.entry_id, note.entry_date)
  } catch (error) {
    setText(byId("note-editor-error"), writeErrorText(error))
    byId("note-editor-reload").hidden = !(error.status === 409 || error.status === 404)
  } finally {
    save.disabled = false
    save.removeAttribute("aria-busy")
  }
})

byId("note-editor-reload").addEventListener("click", async () => {
  noteEditor.close()
  await load({ reset: true })
  byId("page-title").focus()
})

function openNoteConfirm(event, opener) {
  confirming = event
  setText(byId("note-confirm-detail"), "The note from " + formatDate(event.date) + " will be deleted. This cannot be undone.")
  setText(byId("note-confirm-error"), "")
  byId("note-confirm-delete").disabled = false
  openDialog(noteConfirm, opener, byId("note-confirm-cancel"))
}

byId("note-confirm-delete").addEventListener("click", async () => {
  const button = byId("note-confirm-delete")
  if (button.disabled || !confirming) return
  button.disabled = true
  button.setAttribute("aria-busy", "true")
  const target = confirming
  try {
    await request(`${journalPath}/${target.entry_id}?revision=${encodeURIComponent(target.revision)}`, { method: "DELETE" })
    noteConfirm.close()
    confirming = null
    expanded.delete(eventKey(target))
    loadTags()
    await load({ reset: true })
    setText(status, "Note deleted.")
    focusAfterChange(null, target.date)
  } catch (error) {
    let message = "The note could not be deleted. Check that the dashboard is still running, then try again."
    if (error.status === 409) message = "This note was changed in another window, so nothing was deleted. Reload the timeline, then try again."
    else if (error.status === 404) message = "This note is no longer saved. Reload the timeline to see it as it is now."
    else if (error.status === 503) message = "Local storage is unavailable right now. Nothing was deleted. Try again in a moment."
    setText(byId("note-confirm-error"), message)
  } finally {
    button.disabled = false
    button.removeAttribute("aria-busy")
  }
})

// After an edit, focus the note; after a deletion, its day, or the list when the day is gone.
function focusAfterChange(entryId, day) {
  if (entryId) {
    const toggle = [...daysNode.querySelectorAll(".tl-event-toggle")].find((node) => node.dataset.key.startsWith("journal:" + entryId + ":"))
    if (toggle) return toggle.focus()
  }
  const heading = byId("day-" + day)
  if (heading) return heading.focus()
  if (!empty.hidden) return empty.focus()
  ;(daysNode.querySelector(".tl-day-title") ?? byId("page-title")).focus()
}

// ----- Tag suggestions -----------------------------------------------------------------------

async function loadTags() {
  try {
    const payload = await request(`${journalPath}/tags`)
    const tags = (Array.isArray(payload?.tags) ? payload.tags : [])
      .filter((item) => typeof item?.tag === "string" && tagPattern.test(item.tag))
      .slice(0, 200)
    byId("tag-suggestions").replaceChildren(...tags.map((item) => {
      const option = document.createElement("option")
      option.value = item.tag
      return option
    }))
  } catch {
    // Suggestions are optional; typing a tag still works without them.
  }
}

// ----- Start -------------------------------------------------------------------------------

resetComposerDate()
// At 320 px the composer folds behind its Add a note summary (design section 6).
if (narrowScreen?.matches) composer.open = false
load({ reset: true })
loadTags()
