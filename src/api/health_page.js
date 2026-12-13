"use strict"

// Health stats (HEALTH_PAGE_AND_CHAT.md 1, 4 and 6; HEALTH-06). Every section loads and fails on
// its own. Nothing here is written to browser storage, and every value is set with textContent.
// Ranges and above, within or below come only from the owner's own reports, as placed on this
// PC by the server; this page never works out a range or a flag of its own.

const byId = (id) => document.getElementById(id)
const requestTimeout = 30000
const svgNamespace = "http://www.w3.org/2000/svg"
const browserZone = (() => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"
  } catch {
    return "UTC"
  }
})()
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" })
const dayMonth = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", timeZone: "UTC" })
const monthOnly = new Intl.DateTimeFormat(undefined, { month: "short", timeZone: "UTC" })
const monthYear = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric", timeZone: "UTC" })
const timeFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" })
const clockLocal = new Intl.DateTimeFormat(undefined, { timeStyle: "short" })
const clockUtc = new Intl.DateTimeFormat(undefined, { timeStyle: "short", timeZone: "UTC" })
const numberFormat = new Intl.NumberFormat()
const oneDecimal = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 })
const axisNumber = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 4 })

// Fixed texts of design section 4 (HP-1 to HP-5). A unit test reads them from here.
const words = {
  noRange: "No range was saved from the report.",
  unreadableRange: "This range could not be read as numbers, so the result is not placed against it.",
  differ: "The mark printed on the report and this PC's placement differ. Check the source page.",
  notNumber: "not a plain number, not plotted",
  undated: "Date unconfirmed",
  machine: "Machine-checked: two automated readings, at least one by AI, agreed. Not verified by you.",
  owner: "You verified",
  unverified: "Verification not recorded",
  units: "This test was reported in more than one unit. Each unit has its own chart; values are not converted.",
  noUnit: "Unit not printed on the report",
  ownRanges: "Each report printed its own range.",
  scale: "The vertical scale fits these results and their printed ranges, so small changes can look large.",
  zonesCaption: "Zone times use the heart-rate zones saved in your profile now, applied to past workouts.",
  noZones: "No heart-rate zones set. Add your own in Profile.",
  noData: "No data synced",
  notRecorded: "Not recorded",
  crossCost: "not recorded",
  chatOff: "Chat not available",
}
const flagWords = {
  below: "Below the range printed on the report",
  within: "Within the range printed on the report",
  above: "Above the range printed on the report",
}
// A printed mark is compared with this PC's placement only when its side is plain. Any other
// mark is shown as printed and never compared.
const markAbove = /^(h|hh|high|alto|↑)$/i
const markBelow = /^(l|ll|low|baixo|↓)$/i

const documentTypes = [
  ["lab", "Lab reports"],
  ["request", "Test requests"],
  ["prescription", "Prescriptions"],
  ["imaging", "Imaging"],
  ["other", "Other"],
]
const workoutDetails = [
  ["ready", "Details ready"],
  ["pending", "Details waiting"],
  ["summary_only", "Summary only"],
  ["unavailable", "Details unavailable"],
]
const requestStatuses = [
  ["requested", "Requested"],
  ["discuss", "To discuss"],
  ["completed", "Completed"],
]
const usageGroups = new Map([
  ["questions", "Questions (Ask AI and chat)"],
  ["summaries", "Paper summaries"],
  ["embeddings", "Search embeddings"],
])
const featureWords = new Map([
  ["summary", "Paper summary"],
  ["embed_bulk", "Bulk embedding"],
  ["expand", "Ask AI, search terms"],
  ["rerank", "Ask AI, ranking"],
  ["answer", "Ask AI, answer"],
  ["chat_expand", "Chat, search terms"],
  ["chat_rerank", "Chat, ranking"],
  ["chat_answer", "Chat, answer"],
  ["nutrition_plan", "Meal plan"],
  ["nutrition_targets", "Nutrition targets"],
  ["price_refresh", "Price list"],
])
const sendStatuses = new Map([
  ["completed", "Completed"],
  ["started", "Started, no result recorded. The pages may have been sent."],
  ["provider-error", "OpenRouter error. The pages may have been sent."],
  ["provider-timeout", "No answer in time. The pages may have been sent."],
  ["provider-invalid-response", "Sent; the answer could not be used"],
  ["provider-rejected-key", "Key not accepted; pages may have been sent"],
  ["save-failed", "Sent; the reading could not be stored, so nothing was saved"],
  ["review-changed", "Sent; the report was read again during the check, so nothing was saved"],
  ["sharing-stopped", "The pages may have been sent once; sharing was stopped during the check, so no further attempt was made and nothing was saved"],
  ["failed", "Did not complete; nothing saved. The pages may have been sent."],
])
// Research 503 reasons: the `storage` field of api/research/routes.py unavailable_response.
// "not_configured", "config_invalid" and "disabled" are the calm not-set-up state (setUpWords).
const researchReasons = {
  starting: "The research database is starting. Try again in a moment.",
  schema_behind: "The research database needs an update before this can be shown. The steps are in the user guide, docs/USER_GUIDE.md, under \"Updating the database\".",
  wrong_database: "The dashboard is connected to a database that is not set up as the research store.",
  unavailable: "The research database or search index is unavailable right now. Try again in a few minutes.",
}
// [card figure, card note, AI spend line] for each not-set-up reason.
const setUpWords = {
  not_configured: ["Not set up", "Research is not set up on this PC.", "Research AI is not set up on this PC, so there is no AI spend to show."],
  config_invalid: ["Not set up", "The research settings on this PC could not be read, so research is not available.", "The research settings on this PC could not be read, so there is no AI spend to show."],
  disabled: ["Turned off", "Research is turned off in this PC's research settings.", "Research is turned off on this PC, so there is no AI spend to show."],
}
const capWords = {
  "questions-daily-cap": "today's questions limit",
  "questions-monthly-cap": "this month's questions limit",
  "monthly-cap": "this month's limit for all research AI",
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

// Below the page heading. A retry loads again each section whose Try again button is showing.
const storage = storageNotice((node) => document.querySelector("#health-content > .intro").after(node), () => {
  for (const [name, load] of Object.entries(loaders)) {
    if (!byId(name + "-retry").hidden) load()
  }
})

// Only the health and clinical routes read local storage; research has its own database.
function fromStorage(url) {
  return url.startsWith("/v1/health/") || url.startsWith("/v1/clinical/")
}

async function request(url) {
  const response = await fetch(url, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(requestTimeout),
  })
  if (!response.ok) {
    const error = new Error("Request failed")
    error.status = response.status
    error.storage = await storage.report(response)
    try {
      const body = await response.json()
      if (typeof body?.detail === "string") error.detail = body.detail
      // A research store 503 is {"research": "store-unavailable", "storage": <reason>}
      // (api/research/routes.py unavailable_response); the reason is what the page shows.
      if (body?.research === "store-unavailable") {
        if (typeof body.storage === "string") error.research = body.storage
      } else if (typeof body?.research === "string") error.research = body.research
      if (typeof body?.cap === "string") error.cap = body.cap
      // Ask me routes answer {"askme": <code>} (askme/routes.py _code).
      if (typeof body?.askme === "string") error.askme = body.askme
      if (typeof body?.resets_at === "string") error.resetsAt = body.resets_at
    } catch { /* The status code is enough. */ }
    throw error
  }
  const data = await response.json()
  if (fromStorage(url)) storage.recovered()
  return data
}

// ----- Small helpers -----

function element(tag, className, text) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (text !== undefined) node.textContent = text
  return node
}

function svg(tag, attributes = {}) {
  const node = document.createElementNS(svgNamespace, tag)
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, String(value))
  return node
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text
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

function plain(value) {
  return typeof value === "string" ? value.trim() : ""
}

// A count as received: a whole number of zero or more, or null when not recorded.
function count(value) {
  return Number.isInteger(value) && value >= 0 ? value : null
}

function counted(number, noun, plural = noun + "s") {
  return numberFormat.format(number) + " " + (number === 1 ? noun : plural)
}

function isDate(value) {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)
}

function dayTime(value) {
  return isDate(value) ? Date.parse(value + "T12:00:00Z") : NaN
}

// Muted words for a value that was not recorded, so it never reads as zero.
function missing(text = words.notRecorded) {
  return element("span", "hs-missing", text)
}

function countNode(value, noun, plural) {
  const found = count(value)
  if (found === null) return missing()
  return document.createTextNode(noun ? counted(found, noun, plural) : numberFormat.format(found))
}

function dateNode(date) {
  if (!isDate(date)) return missing()
  const time = document.createElement("time")
  time.dateTime = date
  time.textContent = dateFormat.format(new Date(dayTime(date)))
  return time
}

function timeNode(instant) {
  const parsed = typeof instant === "string" ? new Date(instant) : null
  if (!parsed || Number.isNaN(parsed.getTime())) return missing()
  const time = document.createElement("time")
  time.dateTime = instant
  time.textContent = timeFormat.format(parsed)
  return time
}

function link(href, text) {
  const node = element("a", "", text)
  node.href = href
  return node
}

function recordsLink(id) {
  return "/records#clinical-document-" + encodeURIComponent(id)
}

// Money arrives as a decimal string. Amounts are compared in millionths of a dollar.
function micros(value) {
  if (typeof value === "string" && /^\d{1,9}(\.\d{1,12})?$/.test(value.trim())) {
    const [whole, part = ""] = value.trim().split(".")
    return Number(whole) * 1e6 + Number((part + "000000").slice(0, 6))
  }
  if (typeof value === "number" && Number.isFinite(value) && value >= 0) return Math.round(value * 1e6)
  return null
}

function money(amount, digits) {
  if (amount === null) return ""
  const dollars = amount / 1e6
  return "$" + dollars.toFixed(digits ?? (amount > 0 && amount < 10000 ? 4 : 2))
}

// "11:00 local (00:00 UTC)", with the date in front when it is not today.
function resetText(instant) {
  const parsed = typeof instant === "string" ? new Date(instant) : null
  if (!parsed || Number.isNaN(parsed.getTime())) return ""
  const sameDay = new Date().toDateString() === parsed.toDateString()
  const day = sameDay ? "" : new Intl.DateTimeFormat(undefined, { dateStyle: "medium" }).format(parsed) + ", "
  return day + clockLocal.format(parsed) + " local (" + clockUtc.format(parsed) + " UTC)"
}

function meter(spent, cap) {
  const bar = element("span", "hs-meter")
  bar.setAttribute("aria-hidden", "true")
  const fill = element("span", "hs-meter-fill")
  const share = cap ? Math.min(1, Math.max(0, spent / cap)) : 0
  fill.style.width = (share * 100).toFixed(1) + "%"
  bar.append(fill)
  return bar
}

function fold(value) {
  return value.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase()
}

// ----- Sections: loading, failure and retry -----

function sectionNodes(name) {
  return { status: byId(name + "-status"), error: byId(name + "-error"), retry: byId(name + "-retry") }
}

function startSection(name, message) {
  const { status, error, retry } = sectionNodes(name)
  setText(status, message)
  setText(error, "")
  retry.hidden = true
}

function finishSection(name, moveFocus) {
  setText(sectionNodes(name).status, "")
  if (moveFocus) byId(name + "-title").focus()
}

function timedOut(error) {
  return error?.name === "TimeoutError" || error?.name === "AbortError"
}

// The not-set-up words for a research failure, or null when it is a real failure. A 404 means
// the research routes are not mounted on this dashboard.
function notSetUp(error) {
  if (error?.status === 404) return setUpWords.not_configured
  if (error?.status === 503 && Object.hasOwn(setUpWords, error.research ?? "")) return setUpWords[error.research]
  return null
}

// Section messages come from fixed texts chosen by the answer's status and reason code only.
function failureText(error, what) {
  if (error?.storage) return "Could not load " + what + "."
  if (error?.status === 503 && error.detail === storageDetail) return "Some of " + what + " could not be read on this PC."
  if (error?.status === 503 && Object.hasOwn(researchReasons, error.research ?? "")) return researchReasons[error.research]
  if (error?.status === 429 && error.research === "ai_cap_reached") {
    const cap = Object.hasOwn(capWords, error.cap ?? "") ? capWords[error.cap] : "a spending limit"
    const reset = resetText(error.resetsAt)
    return "Research AI has reached " + cap + "." + (reset ? " It resets at " + reset + "." : "")
  }
  if (error?.status === 422) return "Could not load " + what + ": the dashboard did not accept the request."
  if (timedOut(error)) return "The dashboard on this PC took too long to answer. Try again."
  return "Could not load " + what + ". Try again."
}

// A line that reports a local storage outage steps aside while the shared notice explains it
// (health_ui.css); any other failure stays in view in its own section.
function failSection(name, error, what, moveFocus) {
  const { status, error: line, retry } = sectionNodes(name)
  setText(status, "")
  line.toggleAttribute("data-storage-line", Boolean(error?.storage))
  setText(line, failureText(error, what))
  retry.hidden = false
  if (moveFocus) retry.focus()
}

// One request per section at a time, and none while the page is hidden.
const inFlight = new Map()
function singleFlight(name, run) {
  if (inFlight.has(name)) return inFlight.get(name)
  const promise = whenVisible().then(run).finally(() => inFlight.delete(name))
  inFlight.set(name, promise)
  return promise
}

function whenVisible() {
  if (!document.hidden) return Promise.resolve()
  return new Promise((resolve) => {
    const shown = () => {
      if (document.hidden) return
      document.removeEventListener("visibilitychange", shown)
      resolve()
    }
    document.addEventListener("visibilitychange", shown)
  })
}

const wide = window.matchMedia("(min-width: 38rem)")

// ----- Section 1: your data at a glance -----

function card(key, title, figure, facts, extra = []) {
  const node = element("details", "hs-card health-card")
  node.dataset.card = key
  node.open = wide.matches
  const summary = element("summary", "hs-card-head")
  const figureNode = element("span", "hs-card-figure")
  figureNode.append(figure)
  summary.append(element("span", "hs-card-title", title), figureNode)
  const body = element("div", "hs-card-body")
  if (facts.length) {
    const dl = element("dl", "hs-facts")
    for (const [label, value] of facts) {
      const row = element("div")
      const dd = element("dd")
      dd.append(value)
      row.append(element("dt", "", label), dd)
      dl.append(row)
    }
    body.append(dl)
  }
  body.append(...extra)
  node.append(summary, body)
  return node
}

function figure(value, noun, plural) {
  const found = count(value)
  if (found === null) return missing()
  const wrap = document.createDocumentFragment()
  wrap.append(element("strong", "hs-figure", numberFormat.format(found)))
  if (noun) wrap.append(" " + (found === 1 ? noun : plural ?? noun + "s"))
  return wrap
}

function inventoryCards(data) {
  const documents = object(data.documents)
  const byType = object(documents.by_type)
  const results = object(data.results)
  const review = object(data.review)
  const requests = object(data.requests)
  const statuses = object(requests.by_status)
  const apple = object(data.apple_health)
  const workouts = object(data.workouts)
  const details = object(workouts.details)
  const archived = object(apple.archived)
  const typeFacts = documentTypes.map(([key, label]) => [label, countNode(byType[key])])
  for (const key of Object.keys(byType)) {
    if (!documentTypes.some(([known]) => known === key)) typeFacts.push([key, countNode(byType[key])])
  }
  const appleFigure = typeof apple.last_upload === "string" ? timeNode(apple.last_upload) : missing("No uploads yet")
  const archivedFacts = Object.keys(archived).sort().map((key) => ["Archived: " + key, countNode(archived[key])])
  return [
    card("documents", "Documents", figure(documents.total), [
      ...typeFacts,
      ["Newest document date", dateNode(documents.newest_date)],
      // No store keeps when a document was added yet, so the line appears only with a time.
      ...(typeof documents.last_added_at === "string" ? [["Last added", timeNode(documents.last_added_at)]] : []),
    ]),
    card("results", "Results", figure(results.total, "saved", "saved"), [
      ["Tests", countNode(results.tests)],
      ["You verified", countNode(results.owner_verified)],
      ["Machine-checked", countNode(results.machine_checked)],
      ["Newest result date", dateNode(results.newest_date)],
      ["Oldest result date", dateNode(results.oldest_date)],
    ]),
    card("review", "Waiting for review", figure(review.rows_waiting, "row"), [
      ["AI drafts waiting", countNode(review.ai_drafts_waiting)],
      ["Documents with rows waiting", countNode(review.documents_waiting)],
    ], [link("/records", "Review in Medical records")]),
    card("requests", "Test requests", figure(requests.documents, "request"), [
      ["Tests listed", countNode(requests.tests_listed)],
      ...requestStatuses.map(([key, label]) => [label, countNode(statuses[key])]),
    ]),
    card("apple", "Apple Health", appleFigure, [
      ["Last upload received", timeNode(apple.last_upload)],
      ["Readings stored", countNode(apple.readings)],
      ["Metrics with readings", countNode(apple.metrics)],
      ...archivedFacts,
    ]),
    card("workouts", "Workouts", figure(workouts.total), [
      ["Started in the last 30 days", countNode(workouts.last_30_days)],
      ["Newest start", timeNode(workouts.newest_start)],
      ...workoutDetails.map(([key, label]) => [label, countNode(details[key])]),
    ]),
    ...extensionCards(data),
  ]
}

// Medicines and journal counts (HEALTH_RECORD_EXTENSIONS.md 10, EXT-25): counts and one date
// only, never names or text. A dashboard whose inventory does not send a block yet shows no
// card for it; a block that is sent with a value missing says "Not recorded", never 0.
function extensionCards(data) {
  const cards = []
  if (isObject(data.medicines)) {
    const medicines = data.medicines
    cards.push(card("medicines", "Medicines and supplements", figure(medicines.listed, "listed", "listed"), [
      ["Current (by the dates you entered)", countNode(medicines.current)],
      ["Doses you logged (may be incomplete)", countNode(medicines.doses_logged)],
    ], [link("/medicines", "Open Medicines and supplements")]))
  }
  if (isObject(data.journal)) {
    const journal = data.journal
    cards.push(card("journal", "Journal notes", figure(journal.entries, "note"), [
      ["Newest note date", dateNode(journal.newest_date)],
    ], [link("/timeline", "Open the Timeline")]))
  }
  return cards
}

function renderYears(data) {
  const documents = object(data.documents)
  const rows = list(documents.by_year).filter(isObject)
  const section = byId("years")
  section.hidden = rows.length === 0
  const head = byId("years-head")
  head.replaceChildren(...["Year", ...documentTypes.map(([, label]) => label)].map((label) => {
    const th = element("th", "", label)
    th.scope = "col"
    return th
  }))
  const sorted = [...rows].sort((a, b) => (Number.isInteger(b.year) ? b.year : -Infinity) - (Number.isInteger(a.year) ? a.year : -Infinity))
  byId("years-rows").replaceChildren(...sorted.map((row) => {
    const tr = element("tr")
    const year = element("th", "", Number.isInteger(row.year) ? String(row.year) : "Date not set")
    year.scope = "row"
    tr.append(year)
    for (const [key, label] of documentTypes) {
      const td = element("td")
      td.dataset.label = label
      td.append(countNode(row[key]))
      tr.append(td)
    }
    return tr
  }))
}

let inventoryData = null

async function loadInventory(moveFocus = false) {
  startSection("inventory", "Loading your data…")
  let data
  try {
    data = await request("/v1/health/inventory?timezone=" + encodeURIComponent(browserZone))
  } catch (error) {
    failSection("inventory", error, "your data", moveFocus)
    return
  }
  inventoryData = object(data)
  byId("inventory-cards").replaceChildren(...inventoryCards(inventoryData))
  renderYears(inventoryData)
  finishSection("inventory", moveFocus)
}

// ----- Research library and the Ask about research card (from /v1/research/status) -----

let researchStatus = null
let researchProblem = null

function researchCard() {
  if (researchProblem) {
    const retry = element("button", "hs-card-retry", "Try again")
    retry.type = "button"
    retry.addEventListener("click", () => loadResearch(true))
    const calm = notSetUp(researchProblem)
    const text = calm ? calm[1] : failureText(researchProblem, "the research status")
    return card("research", "Research library", missing(calm ? calm[0] : "Not available"), [],
      [element("p", "hs-card-note", text), ...(calm ? [] : [retry])])
  }
  const counts = object(researchStatus.counts)
  const run = object(researchStatus.last_run)
  const finished = plain(run.finished_at) || plain(run.started_at)
  return card("research", "Research library", figure(counts.items, "paper"), [
    ["New in 30 days", countNode(counts.new_30d)],
    ["Last update", researchStatus.last_run == null ? missing("No update has run yet") : timeNode(finished)],
  ], [link("/research", "Open Research")])
}

// The question budget of design 7.4. Every field must be present and readable; otherwise the
// card says the chat is not available rather than guessing.
function budget() {
  const chat = researchStatus?.chat
  const spend = isObject(researchStatus?.spend) ? researchStatus.spend : null
  if (!isObject(chat) || typeof chat.enabled !== "boolean" || !spend) return null
  const figures = {
    today: micros(spend.questions_today_usd),
    dailyCap: micros(spend.questions_daily_cap_usd),
    questionsMonth: micros(spend.questions_month_usd),
    questionsMonthCap: spend.questions_monthly_cap_usd == null ? null : micros(spend.questions_monthly_cap_usd),
    month: micros(spend.month_usd),
    monthCap: micros(spend.monthly_cap_usd),
    worst: micros(chat.turn_worst_case_usd),
  }
  for (const key of ["today", "dailyCap", "month", "monthCap", "worst"]) if (figures[key] === null) return null
  if (spend.questions_monthly_cap_usd != null && (figures.questionsMonthCap === null || figures.questionsMonth === null)) return null
  const daily = figures.dailyCap - figures.today
  const monthly = figures.monthCap - figures.month
  const questionsMonthly = figures.questionsMonthCap === null ? Infinity : figures.questionsMonthCap - figures.questionsMonth
  const remaining = Math.max(0, Math.min(daily, monthly, questionsMonthly))
  const resetsAt = daily <= Math.min(monthly, questionsMonthly) ? spend.day_resets_at : spend.month_resets_at
  return { enabled: chat.enabled, figures, remaining, monthly, resetsAt }
}

function askCard() {
  const unavailable = (text) => card("ask", "Ask about research", missing(words.chatOff), [],
    [element("p", "hs-card-note", text), link("/research", "Open Research")])
  if (researchProblem) {
    return unavailable(notSetUp(researchProblem)?.[1] ?? "The question budget could not be loaded.")
  }
  const found = budget()
  if (!found) return unavailable("The research chat is not available on this PC yet.")
  if (!found.enabled) return unavailable("The research chat is turned off in this PC's research settings.")
  const { figures, remaining, monthly, resetsAt } = found
  const facts = [
    ["Questions today", spendNode(figures.today, figures.dailyCap)],
    ["This month (all research AI)", spendNode(figures.month, figures.monthCap)],
  ]
  if (figures.questionsMonthCap !== null) facts.push(["Questions this month", spendNode(figures.questionsMonth, figures.questionsMonthCap)])
  const notes = []
  if (remaining < figures.worst) {
    const reset = resetText(resetsAt)
    notes.push(element("p", "hs-card-note", "Questions are paused" + (reset ? " until " + reset : "") + "."))
  } else {
    const more = Math.floor(remaining / figures.worst)
    notes.push(element("p", "hs-card-note", "A question can cost up to " + money(figures.worst) + ", so at least " +
      counted(more, "more question") + (more === 1 ? " fits" : " fit") + " within the spending limits now."))
  }
  if (monthly < 3e6) notes.push(element("p", "hs-card-note", "The monthly limit is shared with the daily paper summaries."))
  const head = document.createDocumentFragment()
  head.append(element("strong", "hs-figure", money(remaining)), " left")
  return card("ask", "Ask about research", head, facts, [...notes, link("/research", "Open the research chat")])
}

function spendNode(spent, cap) {
  const wrap = element("span", "hs-spend")
  wrap.append(money(spent) + " of " + money(cap), meter(spent, cap))
  return wrap
}

function renderResearchCards() {
  byId("research-cards").replaceChildren(researchCard(), askCard())
}

async function loadResearch(moveFocus = false) {
  try {
    const data = object(await request("/v1/research/status"))
    // Research switched off in research-ui.json answers 200 {"enabled": false}: the same calm
    // state as the 503 "disabled" reason.
    researchStatus = data.enabled === false ? null : data
    researchProblem = data.enabled === false ? { status: 503, research: "disabled" } : null
  } catch (error) {
    researchStatus = null
    researchProblem = error
  }
  renderResearchCards()
  if (moveFocus) byId("research-cards").querySelector("summary")?.focus()
}

// ----- Section 2: result trends (design section 4) -----

let panelGroups = []
let lastTrendWidth = 0

function unitOf(result) {
  return plain(result.unit)
}

function printedMark(result) {
  return plain(result.printed_flag)
}

// How one result sits against its own report's printed range, as this PC placed it.
function placementOf(result) {
  const flag = Object.hasOwn(flagWords, result.flag ?? "") ? result.flag : null
  const mark = printedMark(result)
  const side = markAbove.test(mark) ? "above" : markBelow.test(mark) ? "below" : null
  const differ = Boolean(flag && side && side !== flag)
  const low = Number.isFinite(result.reference_low) ? result.reference_low : null
  const high = Number.isFinite(result.reference_high) ? result.reference_high : null
  const reference = plain(result.reference)
  return { flag, mark, differ, low, high, reference, readable: low !== null || high !== null }
}

// The shape of a plotted result: a hollow diamond only for a placement above or below its own
// range that the report's mark does not contradict; otherwise a filled dot.
function shapeOf(place) {
  return place.flag && place.flag !== "within" && !place.differ ? "diamond" : "dot"
}

function hasBar(place) {
  return Boolean(place.flag) && place.readable
}

function machine(result) {
  return result.verification === "machine-checked"
}

function valueText(result) {
  const value = typeof result.value === "string" ? result.value.trim() : String(result.value ?? "").trim()
  return value ? [value, unitOf(result)].filter(Boolean).join(" ") : ""
}

function sourceNode(result) {
  if (!plain(result.document_id)) return element("p", "hs-source", "No source document linked.")
  const line = element("p", "hs-source")
  const page = Number.isInteger(result.source_page) && result.source_page > 0 ? ", page " + result.source_page : ""
  line.append(link(recordsLink(result.document_id), "Source report"), page)
  return line
}

function valueItem(result) {
  const place = placementOf(result)
  const item = element("li", "hs-value")
  const head = element("p", "hs-value-head")
  head.append(isDate(result.date) ? dateNode(result.date) : element("span", "hs-undated", words.undated), " · ")
  const text = valueText(result)
  if (!text) head.append(missing("No value saved"))
  else head.append(element("strong", "", text))
  const dated = isDate(result.date)
  if (text && !Number.isFinite(result.numeric)) head.append(element("span", "hs-aside", " (" + words.notNumber + ")"))
  else if (text && !dated) head.append(element("span", "hs-aside", " (not plotted: no date)"))
  item.append(head)
  const lines = []
  if (place.differ) {
    lines.push("Printed after the range: " + place.mark + " · This PC: " + flagWords[place.flag].toLowerCase() + ".")
    lines.push(words.differ)
  } else if (place.flag) {
    lines.push(flagWords[place.flag] + (place.mark ? " · Printed after the range: " + place.mark : ""))
  } else if (place.mark) {
    lines.push("Printed after the range: " + place.mark)
  }
  if (!place.reference) lines.push(words.noRange)
  else if (!place.readable) lines.push("Range on the report: " + place.reference, words.unreadableRange)
  else lines.push("Range on the report: " + place.reference)
  for (const line of lines) item.append(element("p", line === words.differ ? "hs-differ" : "hs-line", line))
  item.append(element("p", machine(result) ? "hs-verify machine" : "hs-verify",
    machine(result) ? words.machine : result.verification === "owner" ? words.owner : words.unverified))
  item.append(sourceNode(result))
  return item
}

// The scale of a chart: its values and the printed bounds it draws, with a little room.
function valueScale(points) {
  const values = []
  for (const result of points) {
    values.push(result.numeric)
    const place = placementOf(result)
    if (hasBar(place)) {
      if (place.low !== null) values.push(place.low)
      if (place.high !== null) values.push(place.high)
    }
  }
  let low = Math.min(...values)
  let high = Math.max(...values)
  if (low === high) {
    const room = Math.abs(low) * 0.1 || 1
    low -= room
    high += room
    if (Math.min(...values) >= 0 && low < 0) low = 0
  } else {
    const room = (high - low) * 0.08
    const floor = low
    low -= room
    high += room
    if (floor >= 0 && low < 0) low = 0
  }
  return { low, high }
}

function marker(kind, x, y, dashed) {
  const group = svg("g", { class: "hs-mark", "data-shape": kind })
  if (kind === "diamond") {
    const size = 6.5
    group.append(svg("path", {
      d: `M${x} ${y - size} L${x + size} ${y} L${x} ${y + size} L${x - size} ${y} Z`,
      fill: "var(--surface)",
      stroke: "currentColor",
      "stroke-width": 2,
      ...(dashed ? { "stroke-dasharray": "3 2" } : {}),
    }))
  } else {
    group.append(svg("circle", { cx: x, cy: y, r: 4.5, fill: "currentColor" }))
    if (dashed) {
      group.append(svg("circle", { cx: x, cy: y, r: 8, fill: "none", stroke: "currentColor", "stroke-width": 1.5, "stroke-dasharray": "2.5 2" }))
    }
  }
  if (dashed) group.dataset.machine = "true"
  return group
}

// One chart for one unit of one test. `axis` is the time span shared by every chart of the
// test (HP-3). Returns null when nothing can be drawn.
function trendChart(subset, axis, width) {
  const dated = subset.filter((result) => isDate(result.date)).sort((a, b) => dayTime(a.date) - dayTime(b.date))
  const points = dated.filter((result) => Number.isFinite(result.numeric))
  if (!points.length) return null
  const height = width < 480 ? 160 : 220
  const left = 52
  const right = 14
  const top = 12
  const bottom = 26
  const base = height - bottom
  const scale = valueScale(points)
  const x = (time) => axis.last === axis.first ? left + (width - left - right) / 2 : left + (time - axis.first) / (axis.last - axis.first) * (width - left - right)
  const y = (value) => top + (1 - (value - scale.low) / (scale.high - scale.low)) * (base - top)
  const chart = svg("svg", {
    class: "hs-chart",
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    "aria-hidden": "true",
    focusable: "false",
    "data-axis-first": new Date(axis.first).toISOString().slice(0, 10),
    "data-axis-last": new Date(axis.last).toISOString().slice(0, 10),
  })
  // Axes and the value labels at the top and bottom of the scale, plus zero when it is in view.
  const labels = [scale.high, scale.low]
  if (scale.low < 0 && scale.high > 0) labels.push(0)
  for (const value of labels) {
    chart.append(svg("line", { class: "hs-grid", x1: left, x2: width - right, y1: y(value), y2: y(value) }))
    const label = svg("text", { class: "hs-axis-label", x: left - 6, y: y(value) + 4, "text-anchor": "end" })
    label.textContent = axisNumber.format(value)
    chart.append(label)
  }
  chart.append(svg("line", { class: "hs-axis", x1: left, x2: width - right, y1: base, y2: base }))
  const dates = axis.last > axis.first ? [axis.first, axis.last] : [axis.first]
  if (width >= 480 && dates.length === 2) dates.splice(1, 0, axis.first + (axis.last - axis.first) / 2)
  dates.forEach((time, index) => {
    const anchor = dates.length === 1 ? "middle" : index === 0 ? "start" : index === dates.length - 1 ? "end" : "middle"
    const label = svg("text", { class: "hs-axis-label", x: x(time), y: height - 6, "text-anchor": anchor })
    label.textContent = dateFormat.format(new Date(time))
    chart.append(label)
  })
  // Each result keeps the bar of its own printed range, drawn at its date.
  for (const result of points) {
    const place = placementOf(result)
    if (!hasBar(place)) continue
    const from = y(Math.max(place.low ?? scale.low, scale.low))
    const to = y(Math.min(place.high ?? scale.high, scale.high))
    chart.append(svg("line", { class: "hs-range-bar", "data-range": "bar", x1: x(dayTime(result.date)), x2: x(dayTime(result.date)), y1: from, y2: to }))
  }
  // The line joins plain numbers in date order and breaks at a value that is not one.
  let path = ""
  let drawing = false
  for (const result of dated) {
    if (!Number.isFinite(result.numeric)) {
      drawing = false
      continue
    }
    path += (drawing ? " L" : " M") + x(dayTime(result.date)).toFixed(1) + " " + y(result.numeric).toFixed(1)
    drawing = true
  }
  chart.append(svg("path", { class: "hs-line-path", d: path.trim() }))
  for (const result of dated) {
    if (Number.isFinite(result.numeric)) continue
    const at = x(dayTime(result.date))
    const tick = svg("line", { class: "hs-tick", "data-shape": "tick", x1: at, x2: at, y1: base - 7, y2: base + 3 })
    const title = svg("title")
    title.textContent = dateFormat.format(new Date(dayTime(result.date))) + ": " + (valueText(result) || "no value") + ", " + words.notNumber
    tick.append(title)
    chart.append(tick)
  }
  for (const result of points) {
    const place = placementOf(result)
    const shape = marker(shapeOf(place), x(dayTime(result.date)), y(result.numeric), machine(result))
    const title = svg("title")
    const page = Number.isInteger(result.source_page) && result.source_page > 0 ? " (source page " + result.source_page + ")" : ""
    title.textContent = dateFormat.format(new Date(dayTime(result.date))) + ": " + valueText(result) +
      (place.flag && !place.differ ? ". " + flagWords[place.flag] : "") + page
    if (plain(result.document_id)) {
      const anchor = svg("a", { href: recordsLink(result.document_id), tabindex: "-1" })
      anchor.append(title, shape)
      chart.append(anchor)
    } else {
      shape.append(title)
      chart.append(shape)
    }
  }
  return chart
}

// Charts are drawn at the width they have, so markers and labels keep their size. The card
// padding is taken off; CSS still scales a chart down if it would not fit. From 52rem of card
// content the values sit beside the chart (health_page.css), which then takes about 62 %.
const besideFrom = 52 * 16
function chartWidth() {
  const inner = (byId("trend-list").clientWidth || 640) - 46
  const space = inner >= besideFrom ? (inner - 16) * 0.62 : inner
  return Math.max(200, Math.min(640, Math.floor(space)))
}

function testCard(test, groupLabel, width) {
  const results = list(test.results).filter(isObject)
  const item = element("li", "hs-test health-card")
  const heading = element("h3", "", plain(test.name) || "Unnamed test")
  const section = plain(test.printed_section)
  if (section && !test.exam_key) heading.append(" ", element("span", "hs-aside", "Printed under (read by AI): " + section))
  item.append(heading, element("p", "hs-group", groupLabel))
  const units = []
  for (const result of results) if (!units.includes(unitOf(result))) units.push(unitOf(result))
  if (units.length > 1) item.append(element("p", "hs-note", words.units))
  const times = results.map((result) => dayTime(result.date)).filter(Number.isFinite)
  const axis = times.length ? { first: Math.min(...times), last: Math.max(...times) } : null
  for (const unit of units) {
    const subset = results.filter((result) => unitOf(result) === unit)
    const block = element("div", "hs-unit")
    block.dataset.unit = unit
    block.append(element("h4", "", unit ? "In " + unit : words.noUnit))
    const chart = axis ? trendChart(subset, axis, width) : null
    const column = element("div", "hs-chart-column")
    if (chart) {
      const frame = element("div", "hs-chart-frame")
      frame.append(chart)
      column.append(frame)
      const notes = [words.scale]
      const ranges = new Set(subset.map((result) => plain(result.reference)).filter(Boolean))
      if (ranges.size > 1) notes.push(words.ownRanges)
      column.append(element("p", "hs-caption", notes.join(" ")))
    } else {
      column.append(element("p", "hs-caption", "Nothing to draw: none of these results is a plain number with a date."))
    }
    block.append(column)
    const values = element("ul", "hs-values")
    values.setAttribute("aria-label", (plain(test.name) || "Unnamed test") + (unit ? ", " + unit : ", unit not printed") + ", newest first")
    values.append(...subset.map(valueItem))
    block.append(values)
    item.append(block)
  }
  if (!results.length) item.append(element("p", "hs-caption", "No results saved."))
  return item
}

function legend() {
  const wrap = byId("trend-legend")
  if (wrap.childElementCount) return
  const entries = [
    ["dot", false, false, "A result, or one within its report's range"],
    ["diamond", false, false, "Above or below the range printed on its report"],
    ["bar", false, false, "The range printed on that result's report"],
    ["dot", true, false, "Dashed outline: machine-checked, not verified by you"],
    ["tick", false, false, "Tick on the time axis: not a plain number, not plotted"],
  ]
  const items = entries.map(([kind, dashed, , label]) => {
    const item = element("li")
    const sample = svg("svg", { class: "hs-legend-sample", viewBox: "0 0 24 24", width: 24, height: 24, "aria-hidden": "true", focusable: "false" })
    if (kind === "bar") sample.append(svg("line", { class: "hs-range-bar", x1: 12, x2: 12, y1: 4, y2: 20 }))
    else if (kind === "tick") sample.append(svg("line", { class: "hs-tick", x1: 12, x2: 12, y1: 8, y2: 20 }))
    else sample.append(marker(kind, 12, 12, dashed))
    item.append(sample, element("span", "", label))
    return item
  })
  const listNode = element("ul")
  listNode.setAttribute("aria-label", "Chart key")
  listNode.append(...items)
  wrap.append(listNode)
}

function renderTrends() {
  const width = chartWidth()
  lastTrendWidth = width
  const chosen = byId("trend-group").value
  const query = fold(byId("trend-search").value.trim())
  const total = panelGroups.reduce((sum, group) => sum + group.tests.length, 0)
  const items = []
  for (const group of panelGroups) {
    if (chosen && group.key !== chosen) continue
    for (const test of group.tests) {
      if (query && !fold(plain(test.name)).includes(query)) continue
      items.push(testCard(test, group.label, width))
    }
  }
  byId("trend-list").replaceChildren(...items)
  const filtered = Boolean(chosen || query)
  setText(byId("trend-count"), filtered
    ? (items.length ? "Showing " + items.length + " of " + counted(total, "test") + "." : "No tests match. Change the group or the search words.")
    : "")
  byId("trends-empty").hidden = total > 0
  byId("trend-filters").hidden = total === 0
  byId("trend-legend").hidden = total === 0
}

function readGroups(data) {
  return list(data?.groups).filter(isObject).map((group, index) => ({
    key: plain(group.key) || "group-" + index,
    label: plain(group.label) || "Other results",
    tests: list(group.tests).filter(isObject),
  })).filter((group) => group.tests.length)
}

async function loadTrends(moveFocus = false) {
  startSection("trends", "Loading your results…")
  let data
  try {
    data = await request("/v1/clinical/panels")
  } catch (error) {
    failSection("trends", error, "your results", moveFocus)
    return
  }
  panelGroups = readGroups(data)
  const select = byId("trend-group")
  const chosen = select.value
  select.replaceChildren(new Option("All groups", ""), ...panelGroups.map((group) => new Option(group.label, group.key)))
  select.value = panelGroups.some((group) => group.key === chosen) ? chosen : ""
  legend()
  renderTrends()
  finishSection("trends", moveFocus)
}

// ----- Section 3: activity -----

const activityMetrics = [
  {
    key: "workouts",
    fromWorkouts: true,
    label: "Workouts",
    colour: "records",
    read: (bucket) => (isObject(bucket.workouts) ? count(bucket.workouts.count) : null),
    say: (value) => counted(value, "workout"),
    note: () => "",
  },
  {
    key: "time",
    fromWorkouts: true,
    label: "Workout time",
    colour: "records",
    read: (bucket) => {
      const seconds = isObject(bucket.workouts) ? bucket.workouts.duration_seconds : null
      return Number.isFinite(seconds) && seconds >= 0 ? seconds / 3600 : null
    },
    say: (value) => oneDecimal.format(value) + " h",
    note: () => "",
  },
  {
    key: "distance",
    fromWorkouts: true,
    label: "Distance",
    colour: "distance",
    read: (bucket) => {
      const value = object(object(bucket.workouts).distance_m).value
      return Number.isFinite(value) && value >= 0 ? value / 1000 : null
    },
    say: (value) => oneDecimal.format(value) + " km",
    note: (bucket) => {
      const distance = object(object(bucket.workouts).distance_m)
      const of = count(distance.of)
      const withValue = count(distance.with_value)
      if (of === null || withValue === null || of === 0) return ""
      return withValue + " of " + counted(of, "workout") + " had a distance"
    },
    missingText: (bucket) => {
      const of = count(object(object(bucket.workouts).distance_m).of)
      if (of === 0) return "No workouts"
      if (of) return "No distance for " + counted(of, "workout")
      return ""
    },
  },
  {
    key: "steps",
    label: "Steps, daily mean",
    colour: "steps",
    read: (bucket) => mean(bucket.steps, "daily_mean"),
    say: (value) => numberFormat.format(Math.round(value)) + " steps a day",
    note: (bucket) => recorded(bucket.steps, "days_recorded", "days", "day"),
  },
  {
    key: "sleep",
    label: "Sleep, nightly mean",
    colour: "sleep",
    read: (bucket) => mean(bucket.sleep, "nightly_mean_hours"),
    say: (value) => oneDecimal.format(value) + " h a night",
    note: (bucket) => recorded(bucket.sleep, "nights_recorded", "nights", "night"),
  },
  {
    key: "exercise",
    label: "Exercise minutes, daily mean",
    colour: "records",
    read: (bucket) => mean(bucket.exercise_minutes, "daily_mean"),
    say: (value) => numberFormat.format(Math.round(value)) + " min a day",
    note: (bucket) => recorded(bucket.exercise_minutes, "days_recorded", "days", "day"),
  },
]

function mean(part, key) {
  const value = object(part)[key]
  return Number.isFinite(value) && value >= 0 ? value : null
}

function recorded(part, done, of, noun) {
  const found = count(object(part)[done])
  const total = count(object(part)[of])
  return found === null || total === null ? "" : found + " of " + counted(total, noun) + " recorded"
}

let activityPeriod = "week"
let activityData = null
let lastActivityWidth = 0

function bucketLabel(bucket, period, long) {
  const start = plain(bucket.start).slice(0, 10)
  if (!isDate(start)) return "Unknown period"
  const date = new Date(dayTime(start))
  if (period === "month") return long ? monthYear.format(date) : monthOnly.format(date)
  return long ? "Week of " + dateFormat.format(date) : dayMonth.format(date)
}

// What one bucket shows for one metric: no data synced, not recorded, a recorded zero or a value.
// Workout figures are null only when the bucket has no daily data and no workouts; a bucket
// with workouts but no step or sleep totals still shows its workouts.
function bucketState(metric, bucket) {
  const synced = metric.fromWorkouts ? isObject(bucket.workouts) : count(bucket.days_with_data) !== 0
  if (!synced) return { kind: "none", text: words.noData }
  const value = metric.read(bucket)
  if (value === null) {
    const text = metric.missingText?.(bucket) || words.notRecorded
    return { kind: "missing", text }
  }
  if (value === 0) return { kind: "zero", value, text: metric.say(0) }
  return { kind: "value", value, text: metric.say(value) }
}

function activityChart(metric, buckets, period, width) {
  const height = width < 480 ? 150 : 180
  const left = 46
  const right = 8
  const top = 12
  const bottom = 24
  const base = height - bottom
  const states = buckets.map((bucket) => bucketState(metric, bucket))
  const highest = Math.max(0, ...states.filter((state) => state.kind === "value").map((state) => state.value))
  const step = (width - left - right) / Math.max(1, buckets.length)
  const barWidth = Math.max(6, step * 0.62)
  const chart = svg("svg", { class: "hs-bars", "data-colour": metric.colour, viewBox: `0 0 ${width} ${height}`, width, height, "aria-hidden": "true", focusable: "false" })
  if (highest > 0) {
    chart.append(svg("line", { class: "hs-grid", x1: left, x2: width - right, y1: top, y2: top }))
    const label = svg("text", { class: "hs-axis-label", x: left - 6, y: top + 4, "text-anchor": "end" })
    label.textContent = metric.say(highest).replace(/ (a day|a night)$/, "")
    chart.append(label)
  }
  const zero = svg("text", { class: "hs-axis-label", x: left - 6, y: base + 4, "text-anchor": "end" })
  zero.textContent = "0"
  chart.append(zero, svg("line", { class: "hs-axis", x1: left, x2: width - right, y1: base, y2: base }))
  const narrow = width < 480
  buckets.forEach((bucket, index) => {
    const state = states[index]
    const middle = left + step * index + step / 2
    const x = middle - barWidth / 2
    let mark
    if (state.kind === "value") {
      const barHeight = Math.max(2, (state.value / highest) * (base - top))
      mark = svg("rect", { class: "hs-bar", x, y: base - barHeight, width: barWidth, height: barHeight, rx: 2 })
    } else if (state.kind === "zero") {
      mark = svg("line", { class: "hs-zero", x1: x, x2: x + barWidth, y1: base - 1, y2: base - 1 })
    } else {
      mark = svg("rect", { class: "hs-empty-bar", x: x + 1, y: base - 28, width: barWidth - 2, height: 27, rx: 2 })
    }
    mark.dataset.state = state.kind
    if (bucket.complete === false) mark.classList.add("hs-so-far")
    const title = svg("title")
    title.textContent = bucketLabel(bucket, period, true) + (bucket.complete === false ? " (so far)" : "") + ": " + state.text
    mark.append(title)
    chart.append(mark)
    if (!narrow || index % 3 === 0) {
      const label = svg("text", { class: "hs-axis-label", x: middle, y: height - 6, "text-anchor": "middle" })
      label.textContent = bucketLabel(bucket, period, false)
      chart.append(label)
    }
  })
  return { chart, states }
}

function renderActivity() {
  const host = byId("activity-charts")
  const data = object(activityData)
  const buckets = list(data.buckets).filter(isObject)
  const period = data.period === "month" ? "month" : "week"
  lastActivityWidth = host.clientWidth
  if (!buckets.length) {
    host.replaceChildren(element("p", "health-card hs-empty", "No activity to show for this period."))
    byId("activity-pick").hidden = true
    return
  }
  const chosen = byId("activity-metric").value || "workouts"
  const hostWidth = host.clientWidth || 520
  const perCard = wide.matches && hostWidth >= 760 ? Math.floor((hostWidth - 16) / 2) : hostWidth
  const chartSize = Math.max(200, Math.min(560, perCard - 46))
  const cards = activityMetrics.map((metric) => {
    const card = element("figure", "hs-metric health-card")
    card.dataset.metric = metric.key
    if (metric.key !== chosen) card.classList.add("hs-narrow-hidden")
    const caption = element("figcaption", "hs-metric-title", metric.label)
    const { chart, states } = activityChart(metric, buckets, period, chartSize)
    const frame = element("div", "hs-chart-frame")
    frame.append(chart)
    const notes = []
    const last = buckets.at(-1)
    if (last?.complete === false) notes.push("The last " + (period === "month" ? "month" : "week") + " is so far, not complete.")
    if (states.some((state) => state.kind === "none")) notes.push("A dashed box marks a " + period + " with no data synced.")
    if (states.some((state) => state.kind === "missing")) {
      notes.push("A dashed box also marks a " + period + " where this was not recorded; the values list says which.")
    }
    const details = element("details", "hs-bucket-values")
    details.append(element("summary", "", "Values for each " + period))
    const values = element("ul")
    buckets.forEach((bucket, index) => {
      const item = element("li")
      item.dataset.state = states[index].kind
      const extra = states[index].kind === "value" || states[index].kind === "zero" ? metric.note(bucket) : ""
      item.append(element("span", "", bucketLabel(bucket, period, true) + (bucket.complete === false ? " (so far)" : "") + ": "),
        states[index].kind === "none" || states[index].kind === "missing" ? missing(states[index].text) : element("strong", "", states[index].text))
      if (extra) item.append(element("span", "hs-aside", " · " + extra))
      values.append(item)
    })
    details.append(values)
    card.append(caption, frame)
    if (notes.length) card.append(element("p", "hs-caption", notes.join(" ")))
    card.append(details)
    return card
  })
  host.replaceChildren(...cards)
  byId("activity-pick").hidden = false
}

async function loadActivity(moveFocus = false) {
  const period = activityPeriod
  startSection("activity", period === "month" ? "Loading 12 months…" : "Loading 12 weeks…")
  let data
  try {
    data = await request("/v1/health/activity?timezone=" + encodeURIComponent(browserZone) + "&period=" + period + "&count=12")
  } catch (error) {
    failSection("activity", error, "your activity", moveFocus)
    return
  }
  if (period !== activityPeriod) return
  activityData = object(data)
  renderActivity()
  finishSection("activity", moveFocus)
}

// ----- Planned and recorded training, by week (HEALTH_RECORD_EXTENSIONS.md 7.2, EXT-26) -----
// Plain counts and minutes side by side. No ticks, crosses, bars, ratios, streaks or per-day
// colours (P-1), and no difference figure. A dashboard without the route (404) shows nothing.

const planWeeks = 12
let planData = null

function planMinutes(value) {
  return Number.isFinite(value) && value >= 0 ? Math.round(value) : null
}

function planTotals(sessions) {
  let total = 0
  let minutes = 0
  let known = false
  for (const entry of Object.values(object(sessions))) {
    const found = count(entry?.count)
    if (found === null) return null
    total += found
    if (Number.isFinite(entry.minutes) && entry.minutes >= 0) {
      minutes += entry.minutes
      known = true
    }
  }
  // Sessions with no minutes set are not shown as 0 minutes.
  return { count: total, minutes: total > 0 && !known ? null : minutes }
}

function planFigure(number, minutes, noun) {
  const shown = planMinutes(minutes)
  if (shown === null && number > 0) return counted(number, noun) + " · time not recorded"
  return counted(number, noun) + " · " + numberFormat.format(shown ?? 0) + " min"
}

function planSide(label, value) {
  const side = element("p", "hs-plan-side")
  side.append(element("span", "hs-plan-label", label + " "), value)
  return side
}

function planWeek(week) {
  const item = element("li", "hs-plan-week")
  const start = isDate(week.start) ? week.start : null
  const head = element("p", "hs-plan-when")
  head.append(start ? "Week of " : "Week ", start ? dateNode(start) : missing("date not recorded"))
  if (week.complete === false) head.append(" (so far)")
  const plan = isObject(week.plan) ? week.plan : null
  const planned = plan ? planTotals(plan.sessions) : null
  const plannedNode = !plan
    ? missing("No weekly training plan saved")
    : planned === null ? missing(words.notRecorded) : document.createTextNode(planFigure(planned.count, planned.minutes, "session"))
  const recorded = object(week.recorded)
  const total = object(recorded.total)
  let recordedNode
  if (recorded.state === "no_data") recordedNode = missing("No data synced for this week")
  else if (Number.isInteger(total.count) && total.count >= 0) {
    // Workouts without a recorded duration are not shown as 0 minutes.
    let untimed = 0
    for (const day of Array.isArray(week.days) ? week.days : []) {
      for (const entry of Array.isArray(day?.recorded) ? day.recorded : []) {
        if (!Number.isFinite(entry?.minutes)) untimed += 1
      }
    }
    recordedNode = document.createTextNode(
      total.count > 0 && untimed >= total.count
        ? counted(total.count, "workout") + " · time not recorded"
        : untimed > 0
          ? planFigure(total.count, total.minutes, "workout") + " (" + numberFormat.format(untimed) + " with no time recorded)"
          : planFigure(total.count, total.minutes, "workout"))
  }
  else recordedNode = missing(words.notRecorded)
  item.append(head, planSide("Planned", plannedNode), planSide("Recorded", recordedNode))
  if (plan?.basis === "earliest_saved") {
    const saved = typeof plan.saved_at === "string" ? new Date(plan.saved_at) : null
    const note = element("p", "hs-caption hs-plan-basis", "Compared with the plan saved on ")
    note.append(saved && !Number.isNaN(saved.getTime())
      ? dateFormat.format(new Date(Date.UTC(saved.getFullYear(), saved.getMonth(), saved.getDate(), 12)))
      : "an unknown date", "; your plan may have been different then.")
    item.append(note)
  }
  return item
}

function renderPlan() {
  const weeks = list(object(planData).weeks).filter(isObject)
  const body = byId("plan-weeks")
  body.replaceChildren(...weeks.map(planWeek))
  byId("plan-empty").hidden = weeks.length > 0
}

async function loadPlan(moveFocus = false) {
  startSection("plan", "Loading planned and recorded training…")
  let data
  try {
    data = await request("/v1/training/plan-comparison?timezone=" + encodeURIComponent(browserZone) + "&weeks=" + planWeeks)
  } catch (error) {
    // Not on this dashboard (no route or no profile store): the section stays out of view.
    if (error?.status === 404 && !planData) {
      setText(sectionNodes("plan").status, "")
      byId("plan").hidden = true
      return
    }
    byId("plan").hidden = false
    failSection("plan", error, "your planned and recorded training", moveFocus)
    return
  }
  planData = object(data)
  byId("plan").hidden = false
  renderPlan()
  finishSection("plan", moveFocus)
}

// ----- Heart-rate zone time (loads when scrolled into view) -----

let zonesData = null

function zoneLabels(zones, length) {
  const uppers = list(zones.upper_bpm).filter((value) => Number.isFinite(value))
  return Array.from({ length }, (_, index) => {
    if (index < uppers.length) return "Zone " + (index + 1) + " (up to " + uppers[index] + " bpm)"
    if (uppers.length) return "Zone " + (index + 1) + " (above " + uppers.at(-1) + " bpm)"
    return "Zone " + (index + 1)
  })
}

function duration(seconds) {
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return minutes + " min"
  return Math.floor(minutes / 60) + " h " + String(minutes % 60).padStart(2, "0") + " min"
}

function renderZones() {
  const body = byId("zones-body")
  const data = object(zonesData)
  if (!isObject(data.zones)) {
    const note = element("p", "hs-caption")
    note.append("No heart-rate zones set. Add your own in ", link("/profile", "Profile"), ".")
    body.replaceChildren(note)
    return
  }
  const weeks = list(data.weeks).filter(isObject)
  const length = Math.max(0, ...weeks.map((week) => list(week.seconds).length))
  const labels = zoneLabels(data.zones, length)
  const without = weeks.reduce((sum, week) => sum + (count(week.workouts_without_series) ?? 0), 0)
  // `seconds` is null when no workout was counted that week: nothing counted, never 0 s.
  const hasCount = weeks.map((week) => Array.isArray(week.seconds))
  const withSeries = weeks.reduce((sum, week) => sum + (count(week.workouts_counted) ?? 0), 0)
  const notes = [words.zonesCaption]
  if (hasCount.some((value) => !value)) notes.push("A dashed box marks a week with nothing counted.")
  if (without) notes.push((without === 1 ? "1 workout had" : without + " workouts had") + " no heart-rate series. They are counted apart, not as zero.")
  if (data.limited === true) notes.push("Only the newest 150 workouts with a heart-rate series are counted. Older ones in these weeks are left out.")
  const host = byId("zones")
  const width = Math.max(200, Math.min(640, (host.clientWidth || 640) - 46))
  const height = width < 480 ? 150 : 180
  const left = 46
  const right = 8
  const top = 12
  const base = height - 24
  const totals = weeks.map((week) => list(week.seconds).reduce((sum, value) => sum + (Number.isFinite(value) && value > 0 ? value : 0), 0))
  const highest = Math.max(0, ...totals)
  const step = (width - left - right) / Math.max(1, weeks.length)
  const barWidth = Math.max(6, step * 0.62)
  const chart = svg("svg", { class: "hs-bars hs-zone-chart", viewBox: `0 0 ${width} ${height}`, width, height, "aria-hidden": "true", focusable: "false" })
  chart.append(svg("line", { class: "hs-axis", x1: left, x2: width - right, y1: base, y2: base }))
  if (highest > 0) {
    const label = svg("text", { class: "hs-axis-label", x: left - 6, y: top + 4, "text-anchor": "end" })
    label.textContent = duration(highest)
    chart.append(label, svg("line", { class: "hs-grid", x1: left, x2: width - right, y1: top, y2: top }))
  }
  const narrow = width < 480
  weeks.forEach((week, index) => {
    const middle = left + step * index + step / 2
    let y = base
    if (!hasCount[index]) {
      const box = svg("rect", { class: "hs-empty-bar", "data-state": "none", x: middle - barWidth / 2 + 1, y: base - 28, width: barWidth - 2, height: 27, rx: 2 })
      const title = svg("title")
      title.textContent = bucketLabel(week, "week", true) + ": nothing counted"
      box.append(title)
      chart.append(box)
    } else if (totals[index] === 0) {
      chart.append(svg("line", { class: "hs-zero", "data-state": "zero", x1: middle - barWidth / 2, x2: middle + barWidth / 2, y1: base - 1, y2: base - 1 }))
    }
    list(week.seconds).forEach((value, zoneIndex) => {
      if (!Number.isFinite(value) || value <= 0 || !highest) return
      const segment = (value / highest) * (base - top)
      y -= segment
      const rect = svg("rect", { class: "hs-zone", "data-zone": zoneIndex + 1, x: middle - barWidth / 2, y, width: barWidth, height: segment })
      const title = svg("title")
      title.textContent = bucketLabel(week, "week", true) + ", " + labels[zoneIndex] + ": " + duration(value)
      rect.append(title)
      chart.append(rect)
    })
    if (!narrow || index % 3 === 0) {
      const label = svg("text", { class: "hs-axis-label", x: middle, y: height - 6, "text-anchor": "middle" })
      label.textContent = bucketLabel(week, "week", false)
      chart.append(label)
    }
  })
  const key = element("ul", "hs-zone-key")
  key.setAttribute("aria-label", "Zone key")
  labels.forEach((label, index) => {
    const item = element("li")
    const swatch = element("span", "hs-swatch")
    swatch.dataset.zone = String(index + 1)
    swatch.setAttribute("aria-hidden", "true")
    item.append(swatch, label)
    key.append(item)
  })
  const details = element("details", "hs-bucket-values")
  details.append(element("summary", "", "Values for each week"))
  const values = element("ul")
  weeks.forEach((week, index) => {
    const item = element("li")
    const parts = list(week.seconds).map((value, zoneIndex) => labels[zoneIndex].replace(/ \(.*\)$/, "") + " " + (Number.isFinite(value) ? duration(value) : words.notRecorded))
    const workoutsCounted = count(week.workouts_counted)
    const noSeries = count(week.workouts_without_series)
    item.dataset.state = hasCount[index] ? "counted" : "none"
    item.append(bucketLabel(week, "week", true) + ": " + (!hasCount[index] ? "nothing counted" : totals[index] ? parts.join(", ") : "no zone time") +
      (workoutsCounted === null ? "" : " · " + counted(workoutsCounted, "workout") + " counted") +
      (noSeries ? " · " + noSeries + " without a heart-rate series" : ""))
    values.append(item)
  })
  details.append(values)
  const frame = element("div", "hs-chart-frame")
  frame.append(chart)
  body.replaceChildren(frame, key, element("p", "hs-caption", notes.join(" ")),
    element("p", "hs-caption", counted(withSeries, "workout") + " with a heart-rate series counted."), details)
}

async function loadZones(moveFocus = false) {
  startSection("zones", "Loading zone time…")
  let data
  try {
    data = await request("/v1/health/activity/zones?timezone=" + encodeURIComponent(browserZone) + "&weeks=12")
  } catch (error) {
    failSection("zones", error, "the zone time", moveFocus)
    return
  }
  zonesData = object(data)
  renderZones()
  finishSection("zones", moveFocus)
}

// ----- Section 4: AI and data sent from this PC (loads when scrolled into view) -----

function spendLine(label, spent, cap) {
  const line = element("p", "hs-spend-line")
  line.append(element("span", "", label + ": " + money(spent) + (cap === null ? " (limit not reported)" : " of " + money(cap))))
  if (cap !== null) line.append(meter(spent, cap))
  return line
}

function cellRow(cells) {
  const row = element("tr")
  for (const [label, content] of cells) {
    const td = element("td")
    td.dataset.label = label
    td.append(content)
    row.append(td)
  }
  return row
}

function table(headings, rows, className = "") {
  const wrap = element("div", "hs-table-wrap")
  const node = element("table", "hs-table hs-stack " + className)
  const head = element("tr")
  head.append(...headings.map((label) => {
    const th = element("th", "", label)
    th.scope = "col"
    return th
  }))
  const thead = element("thead")
  thead.append(head)
  const tbody = element("tbody")
  tbody.append(...rows)
  node.append(thead, tbody)
  wrap.append(node)
  return wrap
}

function tokens(row) {
  const prompt = count(row.prompt_tokens)
  const completion = count(row.completion_tokens)
  if (prompt === null && completion === null) return missing()
  return document.createTextNode((prompt === null ? "?" : numberFormat.format(prompt)) + " in · " + (completion === null ? "?" : numberFormat.format(completion)) + " out")
}

function renderUsage(data) {
  const body = byId("usage-body")
  const spend = object(data.spend)
  const today = micros(spend.questions_today_usd)
  const month = micros(spend.month_usd)
  const parts = []
  if (today !== null) parts.push(spendLine("Questions today", today, micros(spend.questions_daily_cap_usd)))
  if (month !== null) parts.push(spendLine("This month, all research AI", month, micros(spend.monthly_cap_usd)))
  const questionsMonth = micros(spend.questions_month_usd)
  if (spend.questions_monthly_cap_usd != null && questionsMonth !== null) {
    parts.push(spendLine("Questions this month", questionsMonth, micros(spend.questions_monthly_cap_usd)))
  }
  if (!parts.length) parts.push(element("p", "hs-caption", "Spend is not reported."))
  const resets = []
  const day = resetText(spend.day_resets_at)
  const monthReset = resetText(spend.month_resets_at)
  if (day) resets.push("Daily figures reset at " + day + ".")
  if (monthReset) resets.push("Monthly figures reset at " + monthReset + ".")
  if (resets.length) parts.push(element("p", "hs-caption", resets.join(" ")))

  const days = list(data.by_day).filter(isObject)
  const groups = new Map()
  for (const row of days) {
    const key = usageGroups.has(row.group) ? row.group : "other"
    const entry = groups.get(key) ?? { requests: 0, cost: 0 }
    entry.requests += count(row.requests) ?? 0
    entry.cost += micros(row.cost_usd) ?? 0
    groups.set(key, entry)
  }
  parts.push(element("h4", "", "Last 30 days by kind"))
  if (!groups.size) parts.push(element("p", "hs-caption", "No model requests in the last 30 days."))
  else {
    const order = [...usageGroups.keys(), "other"].filter((key) => groups.has(key))
    parts.push(table(["Kind", "Requests", "Cost"], order.map((key) => cellRow([
      ["Kind", document.createTextNode(usageGroups.get(key) ?? "Other")],
      ["Requests", document.createTextNode(numberFormat.format(groups.get(key).requests))],
      ["Cost", document.createTextNode(money(groups.get(key).cost))],
    ]))))
  }

  const recent = list(data.recent).filter(isObject).slice(0, 50)
  parts.push(element("h4", "", "Newest model requests"))
  if (!recent.length) parts.push(element("p", "hs-caption", "No model requests recorded yet."))
  else {
    parts.push(table(
      ["Time", "Kind", "Model", "Provider", "Tokens", "Cost", "Papers sent", "Question length", "Your results shared", "Outcome"],
      recent.map((row) => {
        const cost = micros(row.cost_usd)
        const papers = count(row.item_count ?? row.papers_sent)
        const chars = count(row.question_chars)
        const shared = count(row.owner_item_count)
        return cellRow([
          ["Time", timeNode(row.at)],
          ["Kind", document.createTextNode(featureWords.get(row.feature) ?? (plain(row.feature) || "Not recorded"))],
          ["Model", plain(row.model) ? document.createTextNode(plain(row.model)) : missing()],
          ["Provider", plain(row.provider) ? document.createTextNode(plain(row.provider)) : missing()],
          ["Tokens", tokens(row)],
          ["Cost", cost === null ? missing() : document.createTextNode(money(cost, 4))],
          ["Papers sent", papers === null ? missing() : document.createTextNode(numberFormat.format(papers))],
          ["Question length", chars === null ? document.createTextNode("No question") : document.createTextNode(counted(chars, "character"))],
          ["Your results shared", shared === null ? document.createTextNode("None") : document.createTextNode(numberFormat.format(shared))],
          ["Outcome", plain(row.outcome) ? document.createTextNode(plain(row.outcome)) : missing()],
        ])
      }),
      "hs-requests",
    ))
  }
  body.replaceChildren(...parts)
}

async function loadUsage(moveFocus = false) {
  startSection("usage", "Loading AI spend…")
  let data
  try {
    data = await request("/v1/research/usage?days=30")
  } catch (error) {
    const calm = notSetUp(error)
    if (calm) {
      setText(byId("usage-status"), "")
      byId("usage-body").replaceChildren(element("p", "hs-caption hs-not-set-up", calm[2]))
      if (moveFocus) byId("usage-title").focus()
      return
    }
    byId("usage-body").replaceChildren()
    failSection("usage", error, "the AI spend", moveFocus)
    return
  }
  renderUsage(object(data))
  finishSection("usage", moveFocus)
}

function pagesText(send) {
  const pages = list(send.pages).filter((page) => Number.isInteger(page))
  if (pages.length) return pages.join(", ")
  const total = count(send.page_count)
  return total === null ? words.notRecorded : String(total)
}

function renderSends(data) {
  const sends = list(data.sends).filter(isObject)
  const body = byId("sends-body")
  if (!sends.length) {
    body.replaceChildren(element("p", "hs-caption", "No lab report pages have been sent from this PC."))
    return
  }
  body.replaceChildren(table(["Time", "Report", "Pages", "Model", "Outcome", "Cost"], sends.map((send) => {
    const title = plain(send.title) || "Untitled report"
    const report = plain(send.document_id) ? link(recordsLink(send.document_id), title) : document.createTextNode(title)
    return cellRow([
      ["Time", timeNode(send.at)],
      ["Report", report],
      ["Pages", document.createTextNode(pagesText(send))],
      ["Model", plain(send.model) ? document.createTextNode(plain(send.model)) : missing()],
      ["Outcome", document.createTextNode(sendStatuses.get(send.status) ?? "Did not complete. The pages may have been sent.")],
      ["Cost", missing(words.crossCost)],
    ])
  })))
}

async function loadSends(moveFocus = false) {
  startSection("sends", "Loading sends…")
  let data
  try {
    data = await request("/v1/clinical/egress")
  } catch (error) {
    failSection("sends", error, "the send record", moveFocus)
    return
  }
  renderSends(object(data))
  finishSection("sends", moveFocus)
}

// ----- Ask me sends (GET /v1/askme/shares; ASK_ME.md 4.3 and 8.1) -----
// The Ask me questions asked with Use my health data on, newest first: when, the kinds of record
// (the share log's field classes) and how many, who served it, attempts, cost and how it ended.
// The endpoint returns no question text and no values. Without the endpoint (404, an older
// build) or without PostgreSQL (503 askme_requires_postgresql) the card stays hidden; any other
// failure shows the card with one line. Older rows come a page at a time through `next_before`.
const askmeClassWords = new Map([
  ["lab_result", "Blood results"],
  ["apple_activity", "Activity"],
  ["apple_sleep", "Sleep"],
  ["apple_heart", "Heart"],
  ["apple_blood_pressure", "Blood pressure"],
  ["apple_body", "Body measurements"],
  ["apple_workout", "Workouts"],
  ["medicine", "Medicines and supplements"],
  ["medicine_dose", "Logged doses"],
  ["journal_text", "Journal notes"],
  ["profile", "Profile"],
  ["age_band", "Age band"],
  ["age_sex", "Age and sex"],
  ["document_text", "Document text"],
  ["question_details", "Details in your question"],
  ["history_with_own_data", "Earlier turns that used your data"],
])
// Field classes that are not records of yours (the question itself, or earlier turns).
const askmeNotRecords = new Set(["question_details", "history_with_own_data"])
// ai_share_completion.status (askme_store.COMPLETION_STATUSES); "failed" depends on attempts.
const askmeStatuses = new Map([
  ["sent", "Sent"],
  ["provider_mismatch", "Sent; the answer's provider or model could not be confirmed as the one asked for, so it was not used"],
  ["outcome_unknown", "Outcome not known. Your data may have been sent."],
])
const askmeHeads = ["Time", "Kinds of data", "Items", "Served by", "Attempts", "Cost", "Outcome"]
let askmeNext = null
let askmeOlderBusy = false

function askmeKind(name) {
  return askmeClassWords.get(name) ?? name.charAt(0).toUpperCase() + name.slice(1).replace(/_/g, " ")
}

function askmeKinds(share) {
  const names = [...new Set(list(share.categories).map(plain).filter((name) => /^[a-z][a-z0-9_]{0,63}$/.test(name)))]
  // No record of yours went with it: said in words, never left blank or shown as a count.
  if (count(share.item_count) === 0 && names.every((name) => askmeNotRecords.has(name))) {
    return document.createTextNode(["None of your records", ...names.map(askmeKind)].join("; "))
  }
  if (!names.length) return missing()
  return document.createTextNode([...new Set(names.map(askmeKind))].join(", "))
}

function askmeOutcome(share) {
  if (share.status === "failed") return count(share.attempts) === 0 ? "Not sent; nothing left this PC" : "Did not complete. Your data may have been sent."
  return askmeStatuses.get(share.status) ?? "No outcome recorded. Your data may have been sent."
}

// An outcome not known has no attempt count to trust, so it never reads as 0.
function askmeAttempts(share) {
  if (share.status === "outcome_unknown") return missing("Not known")
  const attempts = count(share.attempts)
  return attempts === null ? missing() : document.createTextNode(numberFormat.format(attempts))
}

function askmeRow(share) {
  const providers = list(share.providers).map(plain).filter(Boolean)
  const cost = micros(share.cost_usd)
  return cellRow([
    ["Time", timeNode(share.at)],
    ["Kinds of data", askmeKinds(share)],
    ["Items", countNode(share.item_count)],
    ["Served by", providers.length ? document.createTextNode(providers.join(", ")) : missing()],
    ["Attempts", askmeAttempts(share)],
    ["Cost", cost === null ? missing() : document.createTextNode(money(cost, 4))],
    ["Outcome", document.createTextNode(askmeOutcome(share))],
  ])
}

// The token for the next older page, or null (absent before the backend pages: no button).
function askmeNextToken(data) {
  const token = isObject(data) ? data.next_before : null
  return typeof token === "string" && token.length > 0 && token.length <= 200 ? token : null
}

// Returns false when the answer is not the shares shape, so the card stays hidden.
function renderAskmeSends(data) {
  if (!isObject(data) || !Array.isArray(data.recent)) return false
  const shares = data.recent.filter(isObject)
  const body = byId("askme-sends-body")
  askmeNext = shares.length ? askmeNextToken(data) : null
  if (!shares.length) {
    body.replaceChildren(element("p", "hs-caption", "No Ask me question has been asked with Use my health data on from this PC."))
    return true
  }
  const older = element("button", "hs-older", "Show older")
  older.type = "button"
  older.id = "askme-older"
  older.hidden = !askmeNext
  older.addEventListener("click", loadOlderAskmeSends)
  body.replaceChildren(table(askmeHeads, shares.map(askmeRow)), older)
  return true
}

async function loadAskmeSends() {
  const section = byId("askme-sends")
  let data
  try {
    data = await request("/v1/askme/shares?days=30")
  } catch (error) {
    askmeNext = null
    if (error?.status === 404 || error?.askme === "askme_requires_postgresql") {
      section.hidden = true
      byId("askme-sends-body").replaceChildren()
      return
    }
    byId("askme-sends-body").replaceChildren(element("p", "hs-caption", "The Ask me send log cannot be read right now."))
    section.hidden = false
    return
  }
  section.hidden = !renderAskmeSends(data)
}

// "Show older": the next page is added under the rows shown. Focus stays on the button while
// there is more; after the last page it moves to the first added row, or to the card title.
async function loadOlderAskmeSends() {
  const older = byId("askme-older")
  if (askmeOlderBusy || !askmeNext || !older) return
  askmeOlderBusy = true
  older.setAttribute("aria-busy", "true")
  setText(byId("askme-sends-status"), "Loading older sends…")
  let data
  try {
    data = await request("/v1/askme/shares?before=" + encodeURIComponent(askmeNext))
  } catch {
    setText(byId("askme-sends-status"), "Older sends could not be loaded. Try again.")
    return
  } finally {
    askmeOlderBusy = false
    older.removeAttribute("aria-busy")
  }
  const rows = (isObject(data) ? list(data.recent) : []).filter(isObject).map(askmeRow)
  askmeNext = askmeNextToken(data)
  byId("askme-sends-body").querySelector("tbody")?.append(...rows)
  setText(byId("askme-sends-status"), "")
  older.hidden = !askmeNext
  if (older.hidden) {
    const target = rows[0]?.firstElementChild ?? byId("askme-sends-title")
    if (rows.length) target.tabIndex = -1
    target.focus()
  }
}

// ----- Start -----

const loaders = {
  inventory: (moveFocus) => singleFlight("inventory", () => loadInventory(moveFocus)),
  trends: (moveFocus) => singleFlight("trends", () => loadTrends(moveFocus)),
  activity: (moveFocus) => singleFlight("activity-" + activityPeriod, () => loadActivity(moveFocus)),
  zones: (moveFocus) => singleFlight("zones", () => loadZones(moveFocus)),
  plan: (moveFocus) => singleFlight("plan", () => loadPlan(moveFocus)),
  usage: (moveFocus) => singleFlight("usage", () => loadUsage(moveFocus)),
  sends: (moveFocus) => singleFlight("sends", () => loadSends(moveFocus)),
}

for (const name of Object.keys(loaders)) {
  byId(name + "-retry").addEventListener("click", () => loaders[name](true))
}

byId("trend-group").addEventListener("change", renderTrends)
byId("trend-search").addEventListener("input", renderTrends)

for (const button of document.querySelectorAll("[data-period]")) {
  button.addEventListener("click", () => {
    const period = button.dataset.period
    if (period === activityPeriod) return
    activityPeriod = period
    for (const other of document.querySelectorAll("[data-period]")) {
      other.setAttribute("aria-pressed", String(other.dataset.period === period))
    }
    loaders.activity(false)
  })
}

byId("activity-metric").replaceChildren(...activityMetrics.map((metric) => new Option(metric.label, metric.key)))
byId("activity-metric").addEventListener("change", () => {
  const chosen = byId("activity-metric").value
  for (const card of byId("activity-charts").querySelectorAll(".hs-metric")) {
    card.classList.toggle("hs-narrow-hidden", card.dataset.metric !== chosen)
  }
})

// Cards open on a wide screen; on a narrow one each is a single row that opens on demand.
wide.addEventListener("change", () => {
  for (const node of document.querySelectorAll(".hs-card")) node.open = wide.matches
  redraw()
})

let resizeTimer = 0
function redraw() {
  if (panelGroups.length && Math.abs(chartWidth() - lastTrendWidth) > 24) renderTrends()
  if (activityData && Math.abs(byId("activity-charts").clientWidth - lastActivityWidth) > 24) renderActivity()
  if (zonesData) renderZones()
}
window.addEventListener("resize", () => {
  window.clearTimeout(resizeTimer)
  resizeTimer = window.setTimeout(redraw, 200)
})

// Sections lower down load the first time they come near the screen.
function whenNear(node, load) {
  if (typeof IntersectionObserver !== "function") {
    load()
    return
  }
  const observer = new IntersectionObserver((entries) => {
    if (!entries.some((entry) => entry.isIntersecting)) return
    observer.disconnect()
    load()
  }, { rootMargin: "200px 0px" })
  observer.observe(node)
}

// The lower sections start watching once the sections above have settled; until then the
// page is short and they would count as in view.
singleFlight("research", () => loadResearch())
Promise.allSettled([loaders.inventory(), loaders.trends(), loaders.activity()]).then(() => {
  whenNear(byId("zones"), () => {
    loaders.plan()
    loaders.zones()
  })
  whenNear(byId("ai"), () => {
    loaders.usage()
    loaders.sends()
    singleFlight("askme-sends", () => loadAskmeSends())
  })
})
