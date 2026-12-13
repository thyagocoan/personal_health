"use strict"

const byId = (id) => document.getElementById(id)
const clinicalPath = "/v1/clinical"
const medicineLanePath = "/v1/medicines/lane"
const requestTimeout = 30000
// The server may take about 20 s to receive a file and 40 s to read it.
const uploadTimeout = 75000
// The server gives the model up to two minutes, and the pages are prepared first.
const checkTimeout = 150000
const maxFileBytes = 10 * 1024 * 1024
const svgNamespace = "http://www.w3.org/2000/svg"
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" })
const timeFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" })

const setupReasons = new Map([
  ["key-missing", "AI checking is not set up. To turn it on, add a line OPENROUTER_API_KEY= followed by your OpenRouter key to the .env file in the project folder, then reload this page."],
  ["key-invalid", "AI checking is not set up: the OPENROUTER_API_KEY line in the .env file in the project folder does not look like an OpenRouter key. Check it, then reload this page."],
  ["model-invalid", "AI checking is not set up: the OPENROUTER_MODEL line in the .env file in the project folder is not a valid model name. Correct it or remove it, then reload this page."],
  ["key-unreadable", "AI checking is not set up. The .env file could not be read. Save it as plain UTF-8 text, then reload this page."],
])
const notSetUp = "AI checking is not set up. To turn it on, add a line OPENROUTER_API_KEY= followed by your OpenRouter key to the .env file in the project folder, then reload this page."
const providerProblems = new Map([
  ["provider-error", "OpenRouter could not complete the check. The pages may have reached OpenRouter, but no values were saved. Try again later."],
  ["provider-timeout", "OpenRouter did not answer within two minutes. The pages may have reached OpenRouter, but no values were saved. Try again later."],
  ["provider-invalid-response", "The AI model’s answer could not be used. The pages were sent, but no values were saved."],
  ["provider-rejected-key", "OpenRouter did not accept the key in .env. The pages may have reached OpenRouter, but no values were saved. Check the OPENROUTER_API_KEY line in the .env file in the project folder."],
  ["render-failed", "The pages of this report could not be turned into images on this PC, so nothing was sent and no values were saved."],
])
const outcomeWords = {
  agree: "Both readings agree",
  value_mismatch: "Different values",
  unit_mismatch: "Different units",
  local_only: "Found only on this PC",
  model_only: "Found only by the AI model",
  // Only a check under the full rule for scanned pages compares these (OCR_AGREEMENT 3.5).
  range_mismatch: "Different printed ranges",
  flag_mismatch: "Different printed flags",
}
// The full agreement rule for a scanned report (OCR_AGREEMENT section 6).
const strictIntro = "For a scanned report, a value is saved only when both readings give the same test, value, unit, printed range and flag, and the same collection date. Everything else is listed for you to enter by hand from the report."
const sendStatuses = new Map([
  ["completed", "Completed"],
  ["started", "Started, no result recorded"],
  ["provider-error", "OpenRouter error"],
  ["provider-timeout", "No answer in time"],
  ["provider-invalid-response", "Answer could not be used"],
  ["provider-rejected-key", "Key not accepted; pages may have been sent"],
  ["save-failed", "Saved nothing: reading could not be stored"],
  ["failed", "Did not complete; nothing saved"],
  // "Stop all sharing" landed during the check: no further attempt, nothing saved (HS-BATCH-3 m2).
  ["sharing-stopped", "Stopped: sharing was stopped during the check"],
  ["review-changed", "Saved nothing: the report was read again during the check"],
])
const flagWords = {
  below: "Below the range printed on the report",
  within: "Within the range printed on the report",
  above: "Above the range printed on the report",
}
// A date the folder import took from the report's printed date. It does not claim anyone
// confirmed it: a review that sends the same date back keeps this source.
const extractedDateText = "Date printed on the report, read automatically on this PC"
// Exam keys that name a whole panel (clinical_exams.PANEL_MEMBERS; a unit test keeps them equal).
// A request for one is answered by its tests' results, so it has no single value of its own.
const panelKeys = new Set(["coagulation_panel", "full_blood_count", "iron_studies", "lipid_panel", "liver_panel", "renal_panel", "urinalysis"])

let config = null
let documents = []
// The checklist from the clinical status: undefined until it first loads, null when that failed.
let followup = undefined
// The appointment reminder from the clinical status: undefined until it first loads.
let reminder = undefined
// The last panels payload, so the Plan next exams list can link each test to its row.
let panelData = null
// Next dates, history figures and plans (exam_plan_ui.js); null when that script did not load.
const examPlan = window.HealthExamPlan ?? null
// "loading", "loaded" or "failed": the state of the last exam-plan request.
let examPlanState = "loading"
// True once loading the panels failed and nothing was loaded before.
let panelsFailed = false
// Rows whose details are open, by row id, so a refreshed list keeps them open.
const openRows = new Set()
let explanations = null
// Where each test sits on iMedical's order form; null until it loads, and when it cannot.
let booking = null
// Consent is asked once per page visit, and only kept in memory. It covers one model only.
let consentGiven = false
let consentModel = null
let pendingCheck = null
let running = null
let importedRecord = null
let progressTimer = 0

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

// Below the page heading. A retry loads again each part whose Retry button is showing; when
// none is (a check or an import met the outage) it reloads the saved reports, which also tells
// whether storage is back.
const storage = storageNotice((node) => document.querySelector("#panels-content > .intro").after(node), () => {
  const failed = (id) => !byId(id).hidden
  if (failed("documents-retry") || failed("checklist-retry")) loadDocuments().then(loadResults)
  else if (failed("results-retry") || failed("plan-retry")) loadResults()
  if (failed("egress-retry")) loadEgress()
  if (!["documents-retry", "checklist-retry", "results-retry", "plan-retry", "egress-retry"].some(failed)) loadDocuments()
})
// These lines only ever report a failed load, so they step aside while the notice shows
// (health_ui.css). The results and next-date lines are marked as their failures change.
for (const id of ["documents-status", "checklist-error", "egress-status"]) byId(id).setAttribute("data-storage-line", "")

// Only the saved records come from local storage; the set-up check, the test explanations and
// the order-form table do not, so their answers say nothing about whether storage is back.
function fromStorage(url) {
  return url.startsWith(clinicalPath + "/") && !url.startsWith(clinicalPath + "/crosscheck/config")
}

async function request(url, options = {}, timeout = requestTimeout) {
  const response = await fetch(url, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(timeout),
    ...options,
  })
  if (!response.ok) {
    const error = new Error("Request failed")
    error.status = response.status
    error.storage = await storage.report(response)
    try {
      const body = await response.json()
      if (typeof body?.detail === "string") error.detail = body.detail
      // The research routes say which part failed (api/research/routes.py, exam-plan 503).
      if (typeof body?.research === "string") error.research = body.research
      if (typeof body?.research === "string" && typeof body?.storage === "string") error.researchStorage = body.storage
    } catch { /* The status code is enough. */ }
    throw error
  }
  if (fromStorage(url)) storage.recovered()
  // A removal answers 204 without a body.
  return response.status === 204 ? null : response.json()
}

function jsonOptions(method, data) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }
}

function element(tag, className, text) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (text !== undefined) node.textContent = text
  return node
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text
}

function counted(number, noun, plural = noun + "s") {
  return number + " " + (number === 1 ? noun : plural)
}

function dateNode(date) {
  const time = document.createElement("time")
  time.dateTime = date
  time.textContent = dateFormat.format(new Date(date + "T12:00:00Z"))
  return time
}

function timeNode(instant) {
  const parsed = new Date(instant)
  if (Number.isNaN(parsed.getTime())) return document.createTextNode("an unknown time")
  const time = document.createElement("time")
  time.dateTime = instant
  time.textContent = timeFormat.format(parsed)
  return time
}

// A value or unit as text. A numeric 0 is a value and is shown as 0; only null, undefined and
// blank text count as missing.
function readingPart(part) {
  if (typeof part === "number") return Number.isFinite(part) ? String(part) : ""
  return typeof part === "string" ? part.trim() : ""
}

function reading(value, unit) {
  const shown = readingPart(value)
  return shown ? [shown, readingPart(unit)].filter(Boolean).join(" ") : ""
}

// A visible label followed by text that only assistive technology reads.
function labelControl(control, visible, hidden) {
  control.replaceChildren(visible, element("span", "visually-hidden", " · " + hidden))
}

// Medical records opens the review of the document named in the address.
function reviewLink(id) {
  return "/records#review-" + encodeURIComponent(id)
}

function recordsLink(id) {
  return "/records#clinical-document-" + encodeURIComponent(id)
}

function setMessage(section, message, isError = false) {
  setText(byId(section + "-status"), isError ? "" : message)
  setText(byId(section + "-error"), isError ? message : "")
}

// ----- Set-up -----

function checkBlocked() {
  if (!config) return ""
  if (!config.configured) return setupReasons.get(config.reason) ?? notSetUp
  if (config.renderer === false) return "This PC cannot turn PDF pages into images, so reports cannot be sent for checking yet."
  return ""
}

async function loadConfig() {
  const text = byId("setup-text")
  const setup = byId("setup")
  byId("setup-retry").hidden = true
  setText(text, "Checking whether AI checking is set up…")
  try {
    config = await request(clinicalPath + "/crosscheck/config")
  } catch {
    config = null
    setup.classList.add("blocked")
    setText(text, "Could not find out whether AI checking is set up. You can still import a report.")
    byId("setup-retry").hidden = false
    updateCheckButtons()
    return
  }
  if (consentGiven && config.model !== consentModel) consentGiven = false
  const blocked = checkBlocked()
  setup.classList.toggle("blocked", Boolean(blocked))
  setText(text, blocked || "AI checking is set up. Reports are read by " + config.model +
    " through OpenRouter, up to " + config.max_pages + " pages each.")
  updateCheckButtons()
}

// ----- Checking -----

function checkButton(record) {
  const button = element("button")
  button.type = "button"
  button.className = record.crosscheck ? "" : "primary"
  button.dataset.check = record.id
  button.dataset.title = record.title
  labelControl(button, record.crosscheck ? "Check again" : "Check with AI and import", record.title)
  button.addEventListener("click", () => startCheck(record, button))
  return button
}

// Once the owner has agreed for this model, a check sends pages without asking again.
function sendsWithoutAsking() {
  return consentGiven && (config?.model ?? null) === consentModel
}

// Buttons stay focusable while unavailable, so focus is not lost and the reason can be read.
function updateCheckButtons() {
  const blocked = checkBlocked()
  const sends = sendsWithoutAsking()
  for (const button of document.querySelectorAll("[data-check]")) {
    const extra = button.querySelector(".visually-hidden")
    if (extra) setText(extra, " · " + (button.dataset.title ?? "") + (sends ? " · sends pages to OpenRouter" : ""))
    const unavailable = Boolean(running) || Boolean(blocked)
    if (unavailable) button.setAttribute("aria-disabled", "true")
    else button.removeAttribute("aria-disabled")
    if (blocked) button.setAttribute("aria-describedby", "setup-text")
    else button.removeAttribute("aria-describedby")
  }
}

function startCheck(record, trigger) {
  if (running || checkBlocked()) return
  if (sendsWithoutAsking()) {
    runCheck(record, false)
    return
  }
  consentGiven = false
  updateCheckButtons()
  pendingCheck = { record, trigger }
  const model = config?.model || "the AI model set in .env"
  const pages = config?.max_pages ? " (up to " + config.max_pages + " pages)" : ""
  setText(byId("consent-pages"), "The full pages of “" + record.title + "”" + pages +
    " are sent to OpenRouter and passed to the company that runs " + model +
    ". Everything printed on them goes, including your name, date of birth and any other details or results.")
  byId("consent").hidden = false
  byId("consent-title").focus()
}

function closeConsent() {
  const pending = pendingCheck
  pendingCheck = null
  byId("consent").hidden = true
  if (pending?.trigger.isConnected) pending.trigger.focus()
  else byId("documents-title").focus()
}

// `askedNow` is false when the owner agreed to sending earlier during this visit.
function showProgress(record, askedNow) {
  const started = Date.now()
  const message = (askedNow
    ? "Checking “" + record.title + "”."
    : "Sending the pages of “" + record.title + "” to OpenRouter (you agreed earlier during this visit).") +
    " This can take up to two minutes. Keep this page open."
  setText(byId("progress-text"), message)
  setText(byId("check-live"), message)
  setText(byId("progress-elapsed"), "Time so far: 0:00")
  byId("progress").hidden = false
  progressTimer = window.setInterval(() => {
    const seconds = Math.floor((Date.now() - started) / 1000)
    setText(byId("progress-elapsed"), "Time so far: " + Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0"))
    if (seconds >= 60) setText(byId("check-live"), "Still checking “" + record.title + "”.")
  }, 1000)
}

function hideProgress() {
  window.clearInterval(progressTimer)
  byId("progress").hidden = true
}

async function runCheck(record, askedNow) {
  running = record.id
  updateCheckButtons()
  byId("check-summary").hidden = true
  showProgress(record, askedNow)
  try {
    const result = await request(clinicalPath + "/documents/" + encodeURIComponent(record.id) + "/crosscheck",
      jsonOptions("POST", { consent: true }), checkTimeout)
    renderSummary(record, result)
  } catch (error) {
    renderFailure(record, error)
  } finally {
    running = null
    hideProgress()
    updateCheckButtons()
    byId("check-summary-title").focus()
    loadDocuments()
    loadResults()
    loadEgress()
  }
}

function checkProblem(error) {
  if (error?.name === "TimeoutError") {
    return "The check is taking longer than expected. It may still finish on this PC: reload this page in a few minutes to see whether values were saved."
  }
  switch (error?.status) {
    case undefined:
      return "Could not reach the dashboard on this PC. Check that it is running, then try again."
    case 404:
      return "This report is no longer saved. Reload the page to see your saved reports."
    case 403:
      if (error.detail === "sharing_stopped") {
        return "Sharing is stopped on this PC, so nothing was sent. The check can run once sharing is resumed on the Ask me page or the System page."
      }
      if (error.detail === "sharing_stopped_during") {
        return "Sharing was stopped during the check. The pages may have reached OpenRouter once; no further attempt was made and no values were saved."
      }
      return "Could not complete the check. No values were saved. Try again."
    case 409:
      if (typeof error.detail === "string" && error.detail.startsWith("This report was read again")) {
        return error.detail
      }
      return "A check of this report is already running. Wait for it to finish, then reload the page."
    case 422:
      return error.detail === "Only a lab report can be cross-checked"
        ? "Only a document saved as a lab report can be checked. Change its type to Lab report in Medical records, then try again."
        : "The check needs your confirmation before any page is sent. Try again."
    case 503:
      return error.storage
        ? "The check could not finish because local storage is not available. The pages may have reached OpenRouter, but no values were saved. Try again once the message at the top of this page has gone."
        : notSetUp
    case 502:
      return providerProblems.get(error.detail) ?? providerProblems.get("provider-error")
    default:
      return "Could not complete the check. No values were saved. Try again."
  }
}

function renderFailure(record, error) {
  const summary = byId("check-summary")
  summary.classList.add("failed")
  setText(byId("check-summary-title"), "Check not completed: " + record.title)
  byId("check-summary-body").replaceChildren(element("p", "", checkProblem(error)))
  summary.hidden = false
}

function dateSentence(date) {
  switch (date?.status) {
    case "agreed": {
      const line = element("p", "", "Collection date ")
      line.append(dateNode(date.used), ", the same in both readings.")
      return line
    }
    case "local_only": {
      // Only a date that is the same in both readings allows automatic saving.
      const local = date.local || date.used
      if (!local) break
      const line = element("p", "", "Collection date ")
      line.append(dateNode(local), ", read on this PC only: the AI model found no printed date, so nothing was saved automatically. Confirm the date when you review the values.")
      return line
    }
    case "mismatch":
      return element("p", "", "The two readings show different collection dates, so nothing was saved automatically. Confirm the date when you review the values.")
  }
  return element("p", "", "No single collection date was found, so nothing was saved automatically. Confirm the date when you review the values.")
}

function figure(label, value) {
  const item = element("div")
  item.append(element("dt", "", label), element("dd", "", String(value)))
  return item
}

// For a value only the AI model read: the test name as printed on the report when it differs
// from the name shown, and the section it was printed under whenever there is one. Older
// checks have neither, and then the line is left out.
function printedLine(entry) {
  const printed = typeof entry?.printed_name === "string" ? entry.printed_name.trim() : ""
  const shown = typeof entry?.name === "string" ? entry.name.trim() : ""
  const section = typeof entry?.printed_section === "string" ? entry.printed_section.trim() : ""
  const name = printed && printed !== shown ? printed : ""
  if (!name && !section) return null
  const page = [entry.source_page, entry.page].find((value) => Number.isInteger(value) && value > 0)
  // Both come from the AI model's reading, so the line says so rather than stating them as fact.
  const text = name
    ? "Printed name read by AI: " + name + (section ? ", under " + section : "")
    : "Printed under (read by AI): " + section
  return element("p", "item-meta printed-name", text + (page ? ", page " + page : ""))
}

// One reading as read-only text under the full rule: value and unit, then the printed range and
// flag as read (decision L2: text, never a form value).
function strictReading(entry) {
  const parts = [reading(entry.value, entry.unit) || "no value"]
  const range = typeof entry.reference === "string" ? entry.reference.trim() : ""
  const flag = typeof entry.flag === "string" ? entry.flag.trim() : ""
  parts.push(range ? "printed range " + range : "no printed range")
  parts.push(flag ? "printed flag " + flag : "no printed flag")
  return parts.join(" · ")
}

// How a check result is worded. `strict`: checked under the full rule for scanned pages
// (`agreement_rule` "scan-strict"), which adds the rule's intro. `byHand`: its unsaved rows are to
// be typed by hand (`by_hand_required`, a Tesseract reading only). A Windows OCR reading is
// strict but its rows stay offered for review, and an older record has neither field.
function checkMode(result) {
  return {
    strict: result?.agreement_rule === "scan-strict",
    byHand: result?.by_hand_required === true,
  }
}

// `dateStatus` is the cross-check's date status; only "agreed" lets agreeing values be saved.
// `byHand` is true when unsaved rows are to be typed by hand; `strict` when the check
// compared the printed range and flag as well.
function itemRow(item, dateStatus, byHand = false, strict = false) {
  const row = element("li")
  const line = element("div", "row")
  line.append(element("strong", "", item.name || "Unnamed test"))
  const dateNote = dateStatus === "agreed"
    ? ""
    : dateStatus === "local_only" ? " (date read on this PC only)" : " (date not confirmed)"
  const state = item.saved
    ? "Saved"
    : item.entered === true
      ? "Saved by you"
      : item.outcome === "model_only"
      ? "Not saved"
      : (byHand ? "To enter by hand" : "Waiting for your review") + (item.outcome === "agree" ? dateNote : "")
  line.append(element("span", "tag" + (item.saved ? " machine" : ""), state))
  row.append(line)
  const meta = element("p", "item-meta", (outcomeWords[item.outcome] ?? "Compared") +
    (Number.isInteger(item.page) ? " · page " + item.page : "") +
    (item.duplicate ? " · this test appears more than once on the page" : ""))
  row.append(meta)
  if (item.outcome === "model_only") {
    const printed = printedLine(item)
    if (printed) row.append(printed)
  }
  if (item.entered === true && !item.saved) {
    // The owner typed this test for this page from the report before the check (D1). Both
    // readings stay readable text; the last sentence only when one differs (HS M1).
    row.append(element("p", "compare", "You already saved a result for this test on this page; it is under Lab results. The check did not save its own reading, and the readings below were not saved." +
      (item.entered_differs === true ? " If they differ from your result, check the report." : "")))
    if (item.local) row.append(element("p", "compare", "Read on this PC by OCR, not checked: " + strictReading(item.local)))
    if (item.model) row.append(element("p", "compare", "Read by the AI model, not checked: " + strictReading(item.model)))
    return row
  }
  if (byHand && !item.saved && item.outcome !== "model_only") {
    // A row to enter by hand: both readings as labelled text, and neither was saved (B5).
    if (item.local) row.append(element("p", "compare", "Read on this PC by OCR, not checked: " + strictReading(item.local)))
    if (item.model) row.append(element("p", "compare", "Read by the AI model, not checked: " + strictReading(item.model)))
    row.append(element("p", "compare", "Neither reading was saved. Type the value as printed on the report."))
    return row
  }
  // The flag the AI model read beside a value only it found: an AI draft until approved (B10).
  const draftFlag = strict && item.outcome === "model_only" && !item.saved && typeof item.model?.flag === "string" ? item.model.flag.trim() : ""
  if (draftFlag) row.append(element("p", "item-meta", "Flag as read by AI: " + draftFlag))
  const values = []
  if (item.local) values.push("Read on this PC: " + (reading(item.local.value, item.local.unit) || "no value"))
  if (item.model) values.push("Read by the AI model: " + (reading(item.model.value, item.model.unit) || "no value"))
  if (values.length) row.append(element("p", "compare", values.join(" · ")))
  return row
}

function renderSummary(record, result) {
  const summary = byId("check-summary")
  summary.classList.remove("failed")
  setText(byId("check-summary-title"), "Check finished: " + record.title)
  const body = []
  // A scanned report checked under the full rule (OCR_AGREEMENT 3.1); older records name no rule.
  const { strict, byHand } = checkMode(result)
  // Under the full rule the printed range and flag must agree too (HS-BATCH-3 minor 12).
  const agreed = strict
    ? " Machine-checked means two separate readings of the page gave the same test, value, unit, printed range and printed flag, and the same collection date."
    : " Machine-checked means two separate readings of the page gave the same value and unit, and the same collection date."
  const intro = element("p", "", "Read by " + (result.model || "the AI model") + " through OpenRouter on ")
  intro.append(timeNode(result.at), ". Values saved by this check are labelled “Machine-checked: two readings agreed”." +
    agreed +
    " Both can misread the same line, so check the original if a value matters to you.")
  body.push(intro)
  if (strict) body.push(element("p", "", strictIntro))
  const sent = Array.isArray(result.pages_sent) ? result.pages_sent : []
  // Older check records have no count of the AI model's drafts; then none is shown.
  const modelPending = Number.isInteger(result.model_pending) && result.model_pending >= 0 ? result.model_pending : null
  const figures = element("dl", "figures")
  figures.append(
    figure("Saved as machine-checked", result.imported ?? 0),
    figure(byHand ? "To enter by hand" : modelPending === null ? "Waiting for your review" : "Read on this PC, waiting for your review", result.pending ?? 0),
  )
  // Rows the owner had already entered by hand, which the check left alone (D1).
  if (Number.isInteger(result.entered) && result.entered > 0) figures.append(figure("Already saved by you", result.entered))
  if (modelPending !== null) figures.append(figure("Read by AI only, waiting for your review", modelPending))
  figures.append(
    figure("Not matched to a known test", (result.unrecognised ?? []).length),
    figure("Pages sent", sent.length + " of " + (result.pages_total ?? sent.length)),
  )
  body.push(figures)
  const items = Array.isArray(result.items) ? result.items : []
  const earlier = items.filter((item) => item.saved).length - (result.imported ?? 0)
  if (earlier > 0) {
    body.push(element("p", "", counted(earlier, "value was", "values were") + " already saved before this check and left as they were."))
  }
  body.push(dateSentence(result.date))
  if (result.pages_total > sent.length) {
    body.push(element("p", "", "Values on the pages that were not sent were not checked."))
  }
  if (result.pending > 0) {
    const next = element("p")
    // Under `by_hand_required` the remaining rows are typed by hand, never approved (D1).
    const link = element("a", "", byHand ? "See the results to enter by hand" : "Review the remaining values")
    link.href = reviewLink(record.id)
    next.append(link, " in Medical records.")
    body.push(next)
  }
  if (modelPending > 0) {
    const drafts = element("p", "", counted(modelPending, "value read by AI only is", "values read by AI only are") +
      " waiting for your review. None is saved until you compare it with the report and approve it. ")
    const link = element("a", "", "Review values read by AI only")
    link.href = reviewLink(record.id)
    drafts.append(link, " in Medical records.")
    body.push(drafts)
  }
  const unrecognised = Array.isArray(result.unrecognised) ? result.unrecognised : []
  if (items.length || unrecognised.length) {
    const details = element("details")
    details.append(element("summary", "", "How the two readings compared"))
    if (items.length) {
      const list = element("ul", "items")
      list.append(...items.map((item) => itemRow(item, result.date?.status, byHand, strict)))
      details.append(list)
    }
    if (unrecognised.length) {
      details.append(element("p", "item-meta", modelPending === null
        ? "Read by the AI model but not matched to a known test. These are not saved:"
        : "Read by the AI model but not matched to a known test. These are not saved unless you approve them in Medical records:"))
      const list = element("ul", "items")
      for (const row of unrecognised) {
        const entry = element("li", "", [row.name, reading(row.value, row.unit), Number.isInteger(row.page) ? "page " + row.page : ""]
          .filter(Boolean).join(" · "))
        const printed = printedLine(row)
        if (printed) entry.append(printed)
        list.append(entry)
      }
      details.append(list)
    }
    body.push(details)
  }
  byId("check-summary-body").replaceChildren(...body)
  summary.hidden = false
}

// ----- Saved lab reports -----

function documentRow(record) {
  const row = element("li")
  const line = element("div", "row")
  const text = element("div")
  text.append(element("strong", "", record.title))
  const meta = element("p", "item-meta")
  meta.append(record.date ? dateNode(record.date) : "Date unconfirmed")
  if (record.date && record.date_source === "crosscheck-agreed") {
    meta.append(" · Collection date agreed by two readings (machine-checked)")
  }
  if (record.date && record.date_source === "extracted") {
    meta.append(" · " + extractedDateText)
  }
  if (record.pending_count > 0) meta.append(" · " + counted(record.pending_count, "value") + " waiting for your review")
  // Rows of a scanned report to type by hand: never values to approve (OCR-AGREE-12 D1).
  const handCount = Number.isInteger(record.by_hand_count) && record.by_hand_count > 0 ? record.by_hand_count : 0
  if (handCount) meta.append(" · " + counted(handCount, "result") + " to enter by hand from the report")
  text.append(meta)
  const check = record.crosscheck
  const status = element("p", "item-meta")
  if (check) {
    status.append("Last checked ", timeNode(check.at), " with " + (check.model || "an AI model") +
      (check.counts ? " · " + counted(check.counts.agree ?? 0, "value") + " agreed" : ""))
  } else {
    status.append("Not checked with AI yet")
  }
  text.append(status)
  line.append(text)
  if (record.candidate_count > 0) {
    line.append(checkButton(record))
  } else {
    text.append(element("p", "item-meta", "No values were read from this file on this PC, so a check could not save any. Enter results in Medical records."))
  }
  row.append(line)
  if (record.pending_count > 0 || handCount) {
    const link = element("a", "", record.pending_count > 0 ? "Review in Medical records" : "Enter by hand in Medical records")
    link.href = reviewLink(record.id)
    row.append(link)
  }
  return row
}

function renderDocuments() {
  const labs = documents.filter((record) => record.category === "lab")
  const list = byId("documents")
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.check : ""
  list.replaceChildren(...labs.map(documentRow))
  list.hidden = labs.length === 0
  byId("documents-empty").hidden = labs.length > 0
  if (focused) list.querySelector('[data-check="' + CSS.escape(focused) + '"]')?.focus()
  updateCheckButtons()
}

async function loadDocuments() {
  byId("documents-retry").hidden = true
  try {
    const status = await request(clinicalPath + "/status")
    documents = status.documents ?? []
    followup = Array.isArray(status.followup) ? status.followup : []
    const first = reminder === undefined
    reminder = status.reminder && typeof status.reminder === "object" ? status.reminder : null
    // The form is filled once; a later refresh leaves a date the owner is typing alone.
    if (first) fillReminderForm()
  } catch {
    setText(byId("documents-status"), "Could not load your saved lab reports.")
    byId("documents-retry").hidden = false
    // Lists loaded earlier stay on screen; only a first failure shows the message.
    if (!followup) followup = null
    renderChecklist()
    return false
  }
  setText(byId("documents-status"), "")
  renderDocuments()
  renderChecklist()
  renderReminder()
  if (importedRecord) {
    importedRecord = documents.find((record) => record.id === importedRecord.id) ?? importedRecord
    showImportNext(importedRecord)
  }
  return true
}

// ----- Import -----

function showImportNext(record) {
  const next = byId("import-next")
  const button = byId("import-check")
  const checkable = record.category === "lab" && record.candidate_count > 0
  next.hidden = !checkable
  if (!checkable) return
  button.dataset.check = record.id
  button.dataset.title = record.title
  button.className = record.crosscheck ? "" : "primary"
  labelControl(button, record.crosscheck ? "Check again" : "Check with AI and import", record.title)
  updateCheckButtons()
}

function importMessage(record, created) {
  if (created === false) {
    const kind = record.category === "lab" ? "" : " It is saved as another document type, so it cannot be checked here. Change its type to Lab report in Medical records first."
    return "This file was already saved as “" + record.title + "”." + kind
  }
  // A scanned report read by Tesseract: its rows are typed by hand, never offered (D1 item 6).
  const handCount = Number.isInteger(record.by_hand_count) && record.by_hand_count > 0 ? record.by_hand_count : 0
  const found = handCount
    ? " It is a scanned report read on this PC, which found " + counted(handCount, "test") + ". Readings of scanned pages can be wrong, so no values are offered from them; they are used only to compare with an AI reading. Run the check before typing values, so a result is not saved twice."
    : record.candidate_count > 0
      ? " " + counted(record.candidate_count, "value was", "values were") + " read from it on this PC."
      : " No values could be read from it on this PC, so a check could not save any. You can enter results in Medical records."
  return "Report saved: “" + record.title + "”." + found
}

function fileTitle(name) {
  return name.replace(/\.pdf$/i, "").trim().slice(0, 160) || "Lab report"
}

byId("import-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  const form = event.currentTarget
  const file = byId("import-file").files[0]
  if (!file || !/\.pdf$/i.test(file.name) || !file.size) {
    setMessage("import", "Choose a lab report saved as a PDF file.", true)
    byId("import-file").focus()
    return
  }
  if (file.size > maxFileBytes || file.name.length > 150) {
    setMessage("import", "Choose a PDF up to 10 MiB with a file name of 150 characters or fewer.", true)
    byId("import-file").focus()
    return
  }
  const title = byId("import-title-field").value.trim() || fileTitle(file.name)
  const metadata = new TextEncoder().encode(JSON.stringify({ category: "lab", title, filename: file.name }))
  const submit = byId("import-submit")
  const known = new Set(documents.map((record) => record.id))
  submit.disabled = true
  byId("import-next").hidden = true
  setMessage("import", "Saving the report and reading it on this PC…")
  let saved
  try {
    saved = await request(clinicalPath + "/documents", {
      method: "POST",
      headers: {
        "Content-Type": "application/pdf",
        "X-Clinical-Metadata": btoa(String.fromCharCode(...metadata)),
      },
      body: file,
    }, uploadTimeout)
  } catch (error) {
    submit.disabled = false
    if (error.name === "TimeoutError") {
      // The server keeps working after the browser stops waiting, so look for the result.
      setMessage("import", "This is taking longer than expected. The report may still be saved — checking…")
      const found = await loadDocuments() && documents.find((record) => !known.has(record.id) && record.filename === file.name)
      if (found) {
        form.reset()
        importedRecord = found
        setMessage("import", importMessage(found, true))
        showImportNext(found)
      } else {
        setMessage("import", "The report is not saved yet. It may still be processing: wait a minute, then reload this page. A file that is already saved is not added twice.", true)
      }
    } else {
      setMessage("import", error.status === 413
        ? "Choose a PDF up to 10 MiB."
        : error.status === undefined
          ? "Could not reach the dashboard on this PC. Check that it is running, then try again."
          : "Could not save the report. Check that it is a PDF file, then try again.", true)
    }
    submit.focus()
    return
  }
  submit.disabled = false
  const { created, ...record } = saved
  form.reset()
  importedRecord = record
  setMessage("import", importMessage(record, created))
  showImportNext(record)
  await loadDocuments()
  if (!byId("import-next").hidden) byId("import-check").focus()
  else submit.focus()
  if (created !== false) loadResults()
})

byId("import-check").addEventListener("click", (event) => {
  if (importedRecord) startCheck(importedRecord, event.currentTarget)
})

// ----- Results -----

function verificationBadge(result) {
  return result.verification === "machine-checked"
    ? element("span", "tag machine", "Machine-checked: two readings agreed")
    : element("span", "tag", "You verified")
}

// A result saved under the full rule for scanned pages (OCR_AGREEMENT 5.3). Results without
// the `agreement` field, or with null, are every other result and keep the badge alone.
function isStrict(result) {
  return result?.verification === "machine-checked" && result.agreement === "scan-strict"
}

function strictMark() {
  return element("span", "tag machine strict-mark", "Range and flag compared too")
}

// The check label in a result's details: the badge, and for a result saved under the full
// rule the mark and what the two readings were (B2).
function checkNode(result) {
  const badge = verificationBadge(result)
  if (!isStrict(result)) return badge
  const wrap = element("span", "check-node")
  wrap.append(badge, " ", strictMark())
  const record = result.document_id ? documents.find((item) => item.id === result.document_id) : null
  const page = Number.isInteger(result.source_page) && result.source_page > 0 ? result.source_page : null
  const detail = element("span", "item-meta strict-detail",
    "Machine-checked, not checked by you. Two readings of " + (page ? "page " + page : "the page") +
    " gave the same test, value, unit, printed range and printed flag, or both found none: one by OCR on this PC and one by an AI model from the page image." +
    " Both can make the same mistake, so check it against the report. Source: " +
    (record ? record.title : "a saved report") + (page ? ", page " + page : ""))
  if (result.date) detail.append(", collected ", dateNode(result.date))
  detail.append(".")
  wrap.append(detail)
  return wrap
}

// Two results of one test on one date, one entered by the owner and one saved by the check
// under the full rule (R5, F-m11): the dates on which that happened, newest first.
function duplicateDates(results) {
  const dates = []
  for (const result of results) {
    if (!isStrict(result) || !result.date || dates.includes(result.date)) continue
    if (results.some((other) => other.date === result.date && other.verification !== "machine-checked")) dates.push(result.date)
  }
  return dates
}

function positionNode(result) {
  if (!flagWords[result.flag]) return null
  const low = result.reference_low
  const high = result.reference_high
  const hasLow = Number.isFinite(low)
  const hasHigh = Number.isFinite(high)
  const wrap = element("div", "position")
  const rail = element("div", "rail")
  rail.setAttribute("aria-hidden", "true")
  const track = element("div", "track")
  // The scale is the report's own range; outside it the marker only shows the side.
  const segments = []
  if (hasLow) segments.push(["below", 1])
  segments.push(["inside", 3])
  if (hasHigh) segments.push(["above", 1])
  const total = segments.reduce((sum, [, weight]) => sum + weight, 0)
  let start = 0
  const spans = {}
  for (const [name, weight] of segments) {
    spans[name] = [start / total * 100, (start + weight) / total * 100]
    start += weight
    track.append(element("span", name === "inside" ? "inside" : ""))
  }
  rail.append(track)
  const middle = ([from, to]) => (from + to) / 2
  let position
  if (result.flag === "below") position = middle(spans.below ?? [0, 10])
  else if (result.flag === "above") position = middle(spans.above ?? [90, 100])
  else if (hasLow && hasHigh && Number.isFinite(result.numeric) && high > low) {
    const [from, to] = spans.inside
    position = from + (to - from) * Math.min(1, Math.max(0, (result.numeric - low) / (high - low)))
  } else {
    position = middle(spans.inside)
  }
  // Outside the printed range the marker is a hollow diamond, so the side is not told by place alone.
  const marker = element("span", "marker" + (result.flag === "within" ? "" : " outside"))
  marker.style.left = position + "%"
  rail.append(marker)
  const machine = result.verification === "machine-checked"
  wrap.append(rail, element("p", "position-text", flagWords[result.flag] + (machine ? ", as read on this PC" : "")))
  return wrap
}

// The mark the report printed after its range, and whether it contradicts this PC's placement
// (HEALTH_PAGE_AND_CHAT 2.2; PANEL_EXAM_PLANNING 3.4).
const markAbove = /^(h|hh|high|alto|↑)$/i
const markBelow = /^(l|ll|low|baixo|↓)$/i

function printedMark(result) {
  const mark = typeof result.printed_flag === "string" ? result.printed_flag.trim() : ""
  const side = markAbove.test(mark) ? "above" : markBelow.test(mark) ? "below" : null
  return { mark, differ: Boolean(flagWords[result.flag] && side && side !== result.flag) }
}

function rangeLine(result) {
  // Under the full rule for scanned pages both readings gave the same range, or neither found one (B3).
  const strict = isStrict(result)
  if (!result.reference) {
    return element("p", "range-line muted", strict ? "Neither reading found a range printed for this result." : "No range was saved from the report.")
  }
  // Otherwise the two readings compare the value and unit only, never the printed range.
  const machine = result.verification === "machine-checked"
  const line = element("p", "range-line", (strict
    ? "Range on the report, the same in both readings: "
    : machine
      ? "Range on the report, read on this PC and not compared: "
      : "Range on the report: ") + result.reference)
  if (!result.flag) {
    line.append(element("span", "muted", machine ? " · the value is not placed against it automatically" : " · not compared automatically"))
  }
  return line
}

function sourceNode(result) {
  if (!result.document_id) return element("p", "item-meta", "Entered by hand, without a source document.")
  const record = documents.find((item) => item.id === result.document_id)
  const page = Number.isInteger(result.source_page) && result.source_page > 0 ? ", page " + result.source_page : ""
  const line = element("p", "item-meta", "From ")
  const source = element("a", "", record ? record.title : "a saved report")
  source.href = recordsLink(result.document_id)
  const download = element("a", "", "Download the original")
  download.href = clinicalPath + "/documents/" + encodeURIComponent(result.document_id)
  download.setAttribute("download", "")
  line.append(source, page + " · ", download)
  return line
}

// The compact chart for the row and its caption for the details, or null below two numbers.
function sparkline(results) {
  const unit = results[0].unit
  const series = results.filter((result) => result.unit === unit && result.date).toReversed()
  const numeric = series.filter((result) => Number.isFinite(result.numeric))
  if (numeric.length < 2) return null
  const times = series.map((result) => Date.parse(result.date + "T12:00:00Z"))
  const first = Math.min(...times)
  const span = Math.max(...times) - first
  const values = numeric.map((result) => result.numeric)
  const low = Math.min(...values)
  const range = Math.max(...values) - low
  const width = 200
  const height = 48
  const pad = 6
  const x = (index) => pad + (span ? (times[index] - first) / span : index / (series.length - 1)) * (width - 2 * pad)
  const y = (value) => range ? pad + (1 - (value - low) / range) * (height - 2 * pad) : height / 2
  const svg = document.createElementNS(svgNamespace, "svg")
  svg.setAttribute("class", "sparkline")
  svg.setAttribute("viewBox", "0 0 " + width + " " + height)
  svg.setAttribute("width", String(width))
  svg.setAttribute("height", String(height))
  svg.setAttribute("aria-hidden", "true")
  svg.setAttribute("focusable", "false")
  // A value that is not a plain number breaks the line instead of being drawn as zero.
  let path = ""
  let drawing = false
  let gaps = false
  let started = false
  series.forEach((result, index) => {
    if (!Number.isFinite(result.numeric)) {
      drawing = false
      return
    }
    gaps ||= started && !drawing
    started = true
    path += (drawing ? " L" : " M") + x(index).toFixed(1) + " " + y(result.numeric).toFixed(1)
    drawing = true
  })
  const line = document.createElementNS(svgNamespace, "path")
  line.setAttribute("d", path.trim())
  line.setAttribute("fill", "none")
  line.setAttribute("stroke", "currentColor")
  line.setAttribute("stroke-width", "2")
  line.setAttribute("stroke-linejoin", "round")
  line.setAttribute("stroke-linecap", "round")
  line.setAttribute("vector-effect", "non-scaling-stroke")
  svg.append(line)
  series.forEach((result, index) => {
    if (!Number.isFinite(result.numeric)) return
    const dot = document.createElementNS(svgNamespace, "circle")
    dot.setAttribute("cx", x(index).toFixed(1))
    dot.setAttribute("cy", y(result.numeric).toFixed(1))
    dot.setAttribute("r", "4")
    dot.setAttribute("fill", index === series.length - 1 ? "currentColor" : "var(--surface)")
    dot.setAttribute("stroke", "currentColor")
    dot.setAttribute("stroke-width", "2")
    dot.setAttribute("vector-effect", "non-scaling-stroke")
    const title = document.createElementNS(svgNamespace, "title")
    title.textContent = dateFormat.format(new Date(result.date + "T12:00:00Z")) + ": " + reading(result.value, result.unit)
    dot.append(title)
    svg.append(dot)
  })
  const caption = element("p", "sparkline-caption",
    "Trend of the " + numeric.length + " numeric results" + (unit ? " in " + unit : "") + ", oldest to newest." +
    (gaps ? " A break in the line marks a result that is not a number." : "") +
    " The vertical scale fits these results, so small changes can look large. The values are listed above.")
  // The chart's time axis runs from its oldest to its newest date; the medicine lane uses it too.
  const dates = series.map((result) => result.date).toSorted()
  return { svg, caption, first: dates[0], last: dates.at(-1) }
}

function historyList(results) {
  const list = element("ul", "history")
  for (const result of results) {
    const row = element("li")
    row.append(result.date ? dateNode(result.date) : "Date unconfirmed")
    row.append(element("strong", "", reading(result.value, result.unit) || "No value saved"))
    if (flagWords[result.flag]) row.append(element("span", "muted", result.flag + " the report’s range"))
    row.append(checkNode(result), sourceNode(result))
    list.append(row)
  }
  return list
}

function explanationNode(key) {
  const entry = key && explanations?.explanations?.[key]
  if (!entry || typeof entry.summary !== "string") return null
  const wrap = element("div", "explanation")
  const summary = element("p")
  summary.append(element("span", "tag ai", "AI-written"), " " + entry.summary)
  wrap.append(summary)
  if (typeof entry.detail === "string" && entry.detail) {
    const details = element("details")
    details.append(element("summary", "", "More about this test (AI-written, not reviewed by a clinician)"), element("p", "", entry.detail))
    wrap.append(details)
  }
  if (entry.source?.url && /^https:\/\//.test(entry.source.url)) {
    const source = element("p", "source-link", "Source: ")
    const link = element("a", "", entry.source.title || entry.source.url)
    link.href = entry.source.url
    link.target = "_blank"
    link.rel = "noreferrer noopener"
    source.append(link, element("span", "visually-hidden", " (opens in a new tab)"))
    wrap.append(source)
  }
  return wrap
}

// The value large and its unit small. A worded value is smaller than a number, and a
// missing one says so, so neither can be mistaken for zero.
function valueNode(result) {
  const value = typeof result.value === "string" ? result.value.trim() : String(result.value ?? "").trim()
  const unit = typeof result.unit === "string" ? result.unit.trim() : ""
  if (!value) return element("span", "test-value missing", "No value saved")
  const numeric = Number.isFinite(result.numeric) || /^[<>≤≥]?\s*-?\d+(?:[.,]\d+)?$/.test(value)
  const node = element("span", "test-value" + (numeric ? "" : " worded"), value)
  if (unit) node.append(element("span", "test-unit", unit))
  return node
}

// The address of a test's row. A test with no known exam is told apart by its place in its group.
function rowId(group, test, index) {
  return "test-" + group.key + "-" + (test.exam_key || "n" + index)
}

// One cell of a row; the grid in panels_ui.html places it by its class.
function cell(name, ...children) {
  const node = element("div", "test-cell test-" + name)
  node.append(...children)
  return node
}

// The folder import took this result's date from the report's own printed date.
function dateFromReport(result) {
  const record = result.document_id && documents.find((item) => item.id === result.document_id)
  return Boolean(record && record.date && record.date === result.date && record.date_source === "extracted")
}

function testName(test) {
  const heading = element("h3", "", test.name || "Unnamed test")
  // A test with no known exam ("Other results") keeps the report section it was printed under,
  // so two of one name, such as a blood and a urine glucose, stay apart. The section is part
  // of the heading, so a screen reader's heading list tells them apart too.
  const section = typeof test.printed_section === "string" ? test.printed_section.trim() : ""
  if (section && !test.exam_key) {
    heading.append(" ", element("span", "item-meta test-section", "Printed under (read by AI): " + section))
  }
  return heading
}

// A disclosure button in the row that opens the details below it at full width. The name
// stays fixed; aria-expanded carries the state.
function detailsButton(id, name) {
  const button = element("button", "test-toggle")
  button.type = "button"
  button.dataset.row = id
  button.setAttribute("aria-controls", id + "-details")
  button.setAttribute("aria-expanded", String(openRows.has(id)))
  labelControl(button, "Details", name || "this test")
  button.addEventListener("click", () => {
    const open = button.getAttribute("aria-expanded") !== "true"
    button.setAttribute("aria-expanded", String(open))
    byId(id + "-details").hidden = !open
    if (open) openRows.add(id)
    else openRows.delete(id)
    // The medicine lane loads only once its test is opened.
    if (open) ensureLane(id)
  })
  return button
}

function detailsBlock(...children) {
  const nodes = children.filter(Boolean)
  if (!nodes.length) return null
  const block = element("div", "test-details-block")
  block.append(...nodes)
  return block
}

// Every saved sample (newest first) with its date, value and check label: the history shown
// when exam_plan_ui.js could not be loaded, without change figures.
// The history without change figures, used until the plan data has loaded. A failure to load
// it is reported on the Plan next exams tab only, so this tab says nothing about it.
function historyFallback(results, caption) {
  return detailsBlock(element("h4", "", "History"), historyList(results), caption)
}

// A test as one row: name, last sample, the report's range, the date, its label and the next
// date with its source, a small trend, and the details (history and change, plan, medicines,
// iMedical, explanation) folded below.
function testRow(test, id) {
  const planReady = Boolean(examPlan?.loaded)
  const results = Array.isArray(test.results) ? test.results : []
  const latest = results[0]
  const row = element("li", "test")
  row.id = id
  row.append(cell("name", testName(test)))
  const order = bookingNode(test)
  const explanation = explanationNode(test.exam_key)
  if (!latest) {
    row.append(cell("reading", element("span", "test-value missing", "No results saved.")))
  } else {
    row.append(cell("reading", valueNode(latest)))
    const range = cell("range")
    const printed = printedMark(latest)
    // When the report's own mark and this PC's placement disagree, no position is drawn.
    const position = printed.differ ? null : positionNode(latest)
    if (position) range.append(position)
    if (printed.differ) {
      range.append(element("p", "position-text", "The mark printed on the report and this PC’s placement differ. Check the source page."))
    }
    range.append(rangeLine(latest))
    if (printed.mark) {
      range.append(element("p", "range-line", (isStrict(latest) ? "Flag printed on the report: " : "Printed after the range: ") + printed.mark))
    }
    row.append(range)
    const when = element("p", "test-date")
    when.append(latest.date ? "Last sample: " : "", latest.date ? dateNode(latest.date) : "Collection date unconfirmed")
    const badge = element("p", "test-badge")
    badge.append(verificationBadge(latest))
    if (isStrict(latest)) badge.append(" ", strictMark())
    const meta = cell("meta", when, badge)
    if (latest.date && dateFromReport(latest)) meta.append(element("p", "item-meta", extractedDateText))
    for (const date of duplicateDates(results)) {
      const notice = element("p", "item-meta duplicate-notice", "Two results for " + (test.name || "this test") + " on ")
      notice.append(dateNode(date), ": one entered by you, one machine-checked. Check them against the report.")
      meta.append(notice)
    }
    if (planReady) meta.append(...examPlan.rowNext(test), ...examPlan.pendingNodes(test.exam_key, test.name || "this test"))
    row.append(meta)
  }
  const chart = latest ? sparkline(results) : null
  if (chart) row.append(cell("trend", chart.svg))
  const history = !latest ? null
    : planReady ? examPlan.historyBlock(test, results, chart?.caption) : historyFallback(results, chart?.caption)
  const plan = latest && planReady ? examPlan.planBlock(test, id) : null
  const about = detailsBlock(order, explanation)
  if (!history && !plan && !about) return row
  row.append(cell("more", detailsButton(id, test.name)))
  const details = element("div", "test-details")
  details.id = id + "-details"
  details.hidden = !openRows.has(id)
  // The lane sits under the chart, so only a test with a chart has one.
  const lane = chart ? laneNode(chart, test.name) : null
  details.append(...[history, plan, lane, about].filter(Boolean))
  row.append(details)
  return row
}

function bookingItem(key) {
  const entry = key && booking && Object.hasOwn(booking.items, key) ? booking.items[key] : null
  return entry && typeof entry.menu === "string" && typeof entry.label === "string" ? entry : null
}

// Where the test sits on iMedical's order form, which has no link for a single test.
function bookingNode(test) {
  const entry = bookingItem(test.exam_key)
  if (!entry) return null
  const wrap = element("div", "booking")
  const link = element("a")
  link.href = booking.url
  link.target = "_blank"
  link.rel = "noreferrer noopener"
  labelControl(link, "Find on iMedical’s order form", (test.name || "this test") + " (opens in a new tab)")
  wrap.append(link, element("p", "item-meta", entry.part_of_larger_item
    ? "Usually reported within “" + entry.label + "” in the " + entry.menu + " menu. iMedical’s page does not list what “" + entry.label + "” includes."
    : "On that page open the " + entry.menu + " menu and tick “" + entry.label + "”."))
  if (typeof entry.caveat === "string" && entry.caveat) wrap.append(element("p", "item-meta", entry.caveat))
  return wrap
}

function readBooking(data) {
  if (typeof data?.order_url !== "string" || !data.order_url.startsWith("https://imedical.com.au/") ||
    typeof data.items !== "object" || data.items === null) return null
  return { url: data.order_url, note: typeof data.note === "string" ? data.note : "", items: data.items }
}

// The dates of the latest result of each test in a panel, earliest to latest.
function groupDates(tests) {
  const latest = tests.map((test) => (Array.isArray(test.results) ? test.results[0] : null)).filter(Boolean)
  const dated = latest.map((result) => result.date).filter(Boolean).sort()
  const line = element("p", "group-dates", counted(tests.length, "test") + " · ")
  if (!dated.length) {
    line.append(latest.length ? "Collection dates unconfirmed" : "No results saved")
    return line
  }
  line.append("Latest results: ", dateNode(dated[0]))
  if (dated.at(-1) !== dated[0]) line.append(" to ", dateNode(dated.at(-1)))
  if (dated.length < latest.length) line.append(" · some dates unconfirmed")
  return line
}

function renderPanels(data) {
  const groups = Array.isArray(data?.groups) ? data.groups.filter((group) => group.tests?.length) : []
  panelData = { groups }
  const target = byId("groups")
  // A refresh keeps open details, open explanations and the focused control. Plan controls
  // carry a data-focus-key, so the same control takes focus again after the redraw.
  const active = target.contains(document.activeElement) ? document.activeElement : null
  const focusRow = active?.closest(".test")?.id ?? ""
  const focusKey = active?.dataset?.focusKey ?? ""
  const focusKind = focusKey ? "key"
    : active?.matches(".test-toggle") ? "more"
      : active?.matches(".explanation summary") ? "summary"
        : active?.closest(".lane") ? "lane" : ""
  const openExplanations = new Set([...target.querySelectorAll(".explanation details[open]")]
    .map((node) => node.closest(".test")?.id))
  const ids = new Set(groups.flatMap((group) => group.tests.map((test, index) => rowId(group, test, index))))
  for (const id of [...openRows]) if (!ids.has(id)) openRows.delete(id)
  target.replaceChildren(...groups.map((group) => {
    const section = element("section", "group health-card")
    const heading = element("h2", "", group.label)
    heading.id = "group-" + group.key
    section.setAttribute("aria-labelledby", heading.id)
    const head = element("div", "health-section-title")
    const symbol = window.HealthTheme?.icon("labs")
    if (symbol) {
      const chip = element("span", "health-icon-chip")
      chip.dataset.category = "labs"
      chip.setAttribute("aria-hidden", "true")
      chip.append(symbol)
      head.append(chip)
    }
    head.append(heading)
    const header = element("div", "group-head")
    header.append(head, groupDates(group.tests))
    const list = element("ul", "tests")
    list.append(...group.tests.map((test, index) => testRow(test, rowId(group, test, index))))
    section.append(header, list)
    return section
  }))
  for (const id of openExplanations) {
    const node = id && byId(id)?.querySelector(".explanation details")
    if (node) node.open = true
  }
  for (const id of openRows) ensureLane(id)
  if (focusRow && focusKind) {
    const row = byId(focusRow)
    const again = focusKind === "key" ? row?.querySelector('[data-focus-key="' + CSS.escape(focusKey) + '"]')
      : focusKind === "more" ? row?.querySelector(".test-toggle")
        : focusKind === "lane" ? row?.querySelector(".lane summary, .lane .lane-retry:not([hidden])")
          : row?.querySelector(".explanation summary")
    if (again) again.focus()
    // The control went away: focus goes to its row's Details button, else the list's heading.
    else (row?.querySelector(".test-toggle") ?? byId("results-title")).focus()
  }
  byId("results-empty").hidden = groups.length > 0
  renderPlanDates()
  revealPending()
  const review = byId("explanations-review")
  setText(review, groups.length && explanations?.review ? "About the test explanations: " + explanations.review : "")
  review.hidden = !review.textContent
  renderBookingNote()
}

function renderBookingNote() {
  const bookable = (panelData?.groups ?? []).some((group) => group.tests.some((test) => bookingItem(test.exam_key))) ||
    (followup ?? []).some((item) => bookingItem(item?.exam_key))
  const note = byId("booking-note")
  setText(note, bookable && booking?.note ? "About the iMedical order lines: " + booking.note : "")
  note.hidden = !note.textContent
}

// ----- Medicines you entered, on a chart's dates (HEALTH_RECORD_EXTENSIONS.md 3.5, EXT-21) -----
// Every medicine or supplement whose entered dates overlap the chart, drawn on the chart's time
// axis as dates only. Nothing pairs a medicine with a test: which one matters to a result is for
// you and your clinician. The lane is collapsed by default, and Hide lasts for this visit only.

const laneWords = {
  caption: "Dates you entered. Shown for reference only; the chart does not link a medicine to this result.",
  noStop: "No stop date entered",
  noStart: "Start date not set",
}
const laneKinds = { medicine: "Medicine", supplement: "Supplement" }
const laneForms = {
  tablet: "Tablet", capsule: "Capsule", liquid: "Liquid", injection: "Injection", topical: "Topical",
  patch: "Patch", inhaler: "Inhaler", drops: "Drops", powder: "Powder", other: "Other form",
}
// GET /v1/medicines/lane answers windows of at most 3,660 days (medicines.MAX_LANE_DAYS).
const laneMaxDays = 3660
const laneRowsFirst = 6
const dayMs = 86400000
// In page memory only: answers by window, open lanes, hidden rows and lanes showing every row.
const laneData = new Map()
const laneOpen = new Set()
const laneHidden = new Map()
const laneEvery = new Set()

function isoDay(value) {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(Date.parse(value + "T00:00:00Z"))
}

function dayNumber(value) {
  return Date.parse(value + "T00:00:00Z") / dayMs
}

// The empty lane for a chart; ensureLane fills it once its test is opened.
function laneNode(chart, name) {
  const node = element("div", "lane")
  const span = dayNumber(chart.last) - dayNumber(chart.first) + 1
  node.dataset.first = chart.first
  node.dataset.last = chart.last
  // A chart longer than the route allows asks for its newest 3,660 days.
  node.dataset.from = span > laneMaxDays
    ? new Date((dayNumber(chart.last) - laneMaxDays + 1) * dayMs).toISOString().slice(0, 10)
    : chart.first
  node.dataset.name = name || "this test"
  const status = element("p", "item-meta lane-status")
  status.setAttribute("role", "status")
  const retry = element("button", "lane-retry")
  retry.type = "button"
  retry.hidden = true
  labelControl(retry, "Retry loading medicines", node.dataset.name)
  retry.addEventListener("click", () => {
    const id = node.closest(".test")?.id
    if (id) ensureLane(id, true)
  })
  node.append(status, retry, element("div", "lane-content"))
  return node
}

function laneKey(node) {
  return node.dataset.from + "|" + node.dataset.last
}

// Only well-formed entries are drawn; IDs are re-checked before they are used.
function readLane(data) {
  if (!data || typeof data !== "object" || !Array.isArray(data.medicines)) throw new Error("Unexpected answer")
  const medicines = data.medicines.filter((item) => item && typeof item === "object" &&
    typeof item.id === "string" && /^[0-9a-f]{32}$/.test(item.id) && typeof item.name === "string")
    .map((item) => ({
      id: item.id,
      name: item.name.trim() || "Unnamed entry",
      kind: item.kind,
      form: item.form,
      start: isoDay(item.start_date) ? item.start_date : null,
      stop: isoDay(item.stop_date) ? item.stop_date : null,
      doses: (Array.isArray(item.doses) ? item.doses : []).map((dose) => dose?.taken_on).filter(isoDay),
    }))
  return { medicines, limited: data.limited === true }
}

// Loads the lane of an open test once per window; `again` retries a failed load.
function ensureLane(id, again = false) {
  const node = byId(id)?.querySelector(".lane")
  if (!node) return
  const key = laneKey(node)
  const known = laneData.get(key)
  if (!known || (known.error && again)) {
    const entry = { data: null, error: null }
    laneData.set(key, entry)
    request(medicineLanePath + "?first=" + encodeURIComponent(node.dataset.from) + "&last=" + encodeURIComponent(node.dataset.last))
      .then((data) => { entry.data = readLane(data) }, (error) => { entry.error = error })
      .then(() => {
        // Every open lane on this window, wherever the list has been redrawn meanwhile.
        for (const lane of document.querySelectorAll(".lane")) {
          const row = lane.closest(".test")
          if (laneKey(lane) === key && row && openRows.has(row.id)) showLane(row.id, again ? "retry" : "")
        }
      })
  }
  showLane(id)
}

function showLane(id, focus = "") {
  const node = byId(id)?.querySelector(".lane")
  if (!node) return
  const entry = laneData.get(laneKey(node))
  const status = node.querySelector(".lane-status")
  const retry = node.querySelector(".lane-retry")
  const content = node.querySelector(".lane-content")
  if (!entry || (!entry.data && !entry.error)) {
    status.removeAttribute("data-storage-line")
    setText(status, "Loading the medicines you entered for this period…")
    retry.hidden = true
    return
  }
  if (entry.error) {
    // A storage outage is explained by the notice at the top; this line steps aside meanwhile.
    status.toggleAttribute("data-storage-line", Boolean(entry.error.storage))
    setText(status, "Could not load the medicines you entered for this period.")
    content.replaceChildren()
    retry.hidden = false
    if (focus) retry.focus()
    return
  }
  status.removeAttribute("data-storage-line")
  setText(status, "")
  retry.hidden = true
  content.replaceChildren(...laneContent(id, node, entry.data))
  if (focus === "retry") (content.querySelector("summary") ?? content.querySelector(".lane-empty"))?.focus()
}

// Percent along the chart's time axis, kept on the chart.
function lanePosition(node, day) {
  const first = dayNumber(node.dataset.first)
  const span = dayNumber(node.dataset.last) - first
  if (!span) return 50
  return Math.min(100, Math.max(0, (dayNumber(day) - first) / span * 100))
}

function laneDates(item, node) {
  const line = element("p", "item-meta lane-dates", "From ")
  line.append(dateNode(item.start))
  if (item.stop) line.append(" to ", dateNode(item.stop))
  else line.append(" · " + laneWords.noStop)
  if (item.doses.length) line.append(" · Dose dates you logged in this period: " + item.doses.length)
  if (item.start < node.dataset.first) line.append(" · started before this chart")
  return line
}

function laneTrack(item, node) {
  const track = element("div", "lane-track")
  track.setAttribute("aria-hidden", "true")
  const { first, last } = node.dataset
  const single = first === last
  const left = single ? 0 : lanePosition(node, item.start < first ? first : item.start)
  const right = single || !item.stop || item.stop > last ? 100 : lanePosition(node, item.stop)
  const bar = element("span", "lane-bar")
  bar.classList.toggle("cut-start", item.start < first)
  bar.classList.toggle("open-end", !item.stop)
  bar.classList.toggle("cut-end", Boolean(item.stop) && item.stop > last)
  bar.style.left = left + "%"
  bar.style.width = Math.max(0, right - left) + "%"
  track.append(bar)
  for (const day of item.doses) {
    if (day < first || day > last) continue
    const tick = element("span", "lane-tick")
    tick.style.left = lanePosition(node, day) + "%"
    track.append(tick)
  }
  return track
}

function laneKindText(item) {
  return [laneForms[item.form] ?? "Other form", laneKinds[item.kind]].filter(Boolean).join(" · ")
}

function laneContent(id, node, data) {
  const name = node.dataset.name
  if (!data.medicines.length) {
    const empty = element("p", "item-meta lane-empty", "No medicines or supplements you entered overlap this chart’s dates.")
    empty.tabIndex = -1
    return [empty]
  }
  const hidden = laneHidden.get(id) ?? new Set()
  const drawn = data.medicines.filter((item) => item.start)
  const undated = data.medicines.filter((item) => !item.start)
  const visible = drawn.filter((item) => !hidden.has(item.id))
  const shown = laneEvery.has(id) ? visible : visible.slice(0, laneRowsFirst)

  const details = element("details", "lane-details")
  details.open = laneOpen.has(id)
  details.addEventListener("toggle", () => {
    if (details.open) laneOpen.add(id)
    else laneOpen.delete(id)
  })
  const summary = element("summary", "", "Medicines and supplements you entered: " + data.medicines.length)
  summary.append(element("span", "visually-hidden", " · " + name))
  const body = element("div", "lane-body")
  details.append(summary, body)

  const axis = element("div", "lane-row lane-axis")
  axis.setAttribute("aria-hidden", "true")
  const ends = element("div", "lane-axis-dates")
  ends.append(dateNode(node.dataset.first), dateNode(node.dataset.last))
  axis.append(element("span", "lane-label"), ends)
  const intro = element("p", "item-meta lane-intro", "Bars run along the dates of this test’s chart, from ")
  intro.append(dateNode(node.dataset.first), " to ", dateNode(node.dataset.last), ".")
  if (node.dataset.from !== node.dataset.first) {
    intro.append(" Medicines are looked up from ", dateNode(node.dataset.from), " only, because the chart covers more than ten years.")
  }
  body.append(intro)

  if (shown.length) {
    const rows = element("ul", "lane-rows")
    rows.setAttribute("aria-label", "Medicines and supplements you entered, " + name)
    rows.append(...shown.map((item) => {
      const row = element("li", "lane-row")
      row.dataset.medicine = item.id
      const label = element("p", "lane-label")
      label.append(element("strong", "", item.name), element("span", "item-meta lane-kind", laneKindText(item)))
      const hide = element("button", "lane-hide")
      hide.type = "button"
      labelControl(hide, "Hide", item.name + ", for this visit only")
      hide.addEventListener("click", () => {
        const place = shown.indexOf(item)
        const set = laneHidden.get(id) ?? new Set()
        set.add(item.id)
        laneHidden.set(id, set)
        showLane(id)
        // Focus goes to the row that took this one's place, else the one before, else the lane.
        const buttons = byId(id)?.querySelectorAll(".lane .lane-hide") ?? []
        const next = buttons[Math.min(place, buttons.length - 1)]
        if (next) next.focus()
        else byId(id)?.querySelector(".lane summary")?.focus()
      })
      row.append(label, laneTrack(item, node), laneDates(item, node), hide)
      return row
    }))
    body.append(axis, rows)
  }

  const more = visible.length - shown.length
  if (more > 0) {
    const button = element("button", "lane-more")
    button.type = "button"
    labelControl(button, "+" + more + " more", "show every medicine for " + name)
    button.addEventListener("click", () => {
      laneEvery.add(id)
      showLane(id)
      byId(id)?.querySelectorAll(".lane .lane-hide")[laneRowsFirst]?.focus()
    })
    body.append(button)
  }

  const hiddenHere = drawn.filter((item) => hidden.has(item.id)).length
  if (hiddenHere) {
    const line = element("p", "item-meta lane-hidden-line", "Hidden for this visit: " + hiddenHere + " ")
    const restore = element("button", "lane-restore")
    restore.type = "button"
    labelControl(restore, "Show hidden", name)
    restore.addEventListener("click", () => {
      laneHidden.delete(id)
      showLane(id)
      byId(id)?.querySelector(".lane .lane-hide")?.focus()
    })
    line.append(restore)
    body.append(line)
  }

  if (undated.length) {
    const block = element("div", "lane-undated")
    block.append(element("p", "item-meta", laneWords.noStart + ", so not drawn:"))
    const list = element("ul")
    list.append(...undated.map((item) => {
      const entry = element("li")
      entry.append(element("strong", "", item.name), " · " + laneKindText(item) + " · " +
        (item.stop ? "stopped " + dateFormat.format(new Date(item.stop + "T12:00:00Z")) : laneWords.noStop))
      return entry
    }))
    block.append(list)
    body.append(block)
  }
  if (data.limited) body.append(element("p", "item-meta", "Only the newest 2,000 dose dates you logged are drawn."))
  body.append(element("p", "lane-caption", laneWords.caption))
  return [details]
}

// ----- Plan next exams (PANEL_EXAM_PLANNING.md sections 2 and 9.2, EXAMS-11) -----
// The next dates come from exam_plan_ui.js. This part lists the tests saved test requests name,
// the owner's questions for their clinician, the calendar file and the appointment reminder.
// Nothing here chooses a test or works out a date of its own.

const intervalUnits = {
  days: ["day", "days"],
  weeks: ["week", "weeks"],
  months: ["month", "months"],
  years: ["year", "years"],
}
// Items saved before recommendations existed may still read "requested"; both mean open.
const followupLabels = {
  recommended: "In a test request",
  requested: "In a test request",
  discuss: "Discuss with clinician",
  completed: "Marked complete",
}
// Exam names are found in a request automatically, so the label says how it got there.
const detectedHint = "detected automatically; check the original request"
const calendarPath = "/v1/calendar/feed.ics"
const millisecondsPerDay = 86400000
// The question whose removal step is open, by item id.
let removing = null

function everyText({ every, unit }) {
  const [one, many] = intervalUnits[unit] ?? ["", unit]
  return every === 1 ? "every " + one : "every " + every + " " + many
}

function validInterval(value) {
  return Boolean(value) && Number.isInteger(value.every) && value.every > 0 && Object.hasOwn(intervalUnits, value.unit ?? "")
}

// The panel row of a test, and its address, by exam key.
function panelTest(key) {
  for (const group of panelData?.groups ?? []) {
    const index = group.tests.findIndex((test) => test.exam_key === key)
    if (index >= 0) return { test: group.tests[index], id: rowId(group, group.tests[index], index) }
  }
  return null
}

// The test request behind an interval: "From your test request <title>, <date>, page <n>:
// “<phrase as printed>”". It always carries the title (or "a saved test request"), the date
// (or "date unconfirmed"), the page when known and the phrase, and is never shortened to the
// interval alone (ER6). The interval the page read from the phrase may follow it.
function requestSourceLine(source, className = "plan-source") {
  const line = element("p", className)
  const title = typeof source?.title === "string" ? source.title.trim() : ""
  const id = typeof source?.document_id === "string" ? source.document_id : ""
  let name = document.createTextNode(title || "a saved test request")
  if (id) {
    name = element("a", "", title || "a saved test request")
    name.href = recordsLink(id)
  }
  line.append(title ? "From your test request " : "From ", name, ", ")
  line.append(isoDay(source?.date) ? dateNode(source.date) : "date unconfirmed")
  if (Number.isInteger(source?.source_page) && source.source_page > 0) line.append(", page " + source.source_page)
  const phrase = typeof source?.source_text === "string" ? source.source_text.trim() : ""
  line.append(": " + (phrase ? "“" + phrase + "”" : "phrase not saved; open the request to check it"))
  if (validInterval(source)) line.append(" · read as " + everyText(source))
  return line
}

// The request fields of a checklist item, in the shape requestSourceLine reads.
function itemRequest(item) {
  const source = item.source_document && typeof item.source_document === "object" ? item.source_document : {}
  const recurrence = item.recurrence && typeof item.recurrence === "object" ? item.recurrence : {}
  return {
    title: source.title,
    date: recurrence.document_date ?? source.date ?? null,
    document_id: typeof source.id === "string" && source.id ? source.id : recurrence.document_id,
    source_page: recurrence.source_page,
    source_text: recurrence.source_text,
    every: recurrence.every,
    unit: recurrence.unit,
  }
}

// ----- Tests with a next date -----

function renderPlanDates() {
  const status = byId("plan-status")
  const error = byId("plan-error")
  const list = byId("plan-dates")
  const empty = byId("plan-dates-empty")
  const loaded = Boolean(examPlan?.loaded)
  setText(status, examPlanState === "loading" && !loaded ? "Loading your next dates…" : "")
  const failed = examPlanState === "failed"
  setText(error, failed
    ? loaded ? "Could not refresh your next dates. Showing those loaded earlier." : "Next dates could not be loaded."
    : "")
  error.hidden = !failed
  byId("plan-retry").hidden = !failed
  if (!examPlan || !loaded) {
    list.replaceChildren()
    list.hidden = true
    empty.hidden = true
    return
  }
  examPlan.renderDates(list, empty)
}

let examPlanToken = null

// Loads the next dates; a failure keeps any loaded earlier and shows the Retry button.
async function loadExamPlan() {
  if (!examPlan) {
    examPlanState = "failed"
    return
  }
  const token = Symbol("exam-plan")
  examPlanToken = token
  if (!examPlan.loaded) examPlanState = "loading"
  renderPlanDates()
  try {
    const answer = await request(examPlan.path())
    if (examPlanToken !== token) return
    examPlan.set(answer)
    examPlanState = "loaded"
    byId("plan-error").removeAttribute("data-storage-line")
  } catch (error) {
    if (examPlanToken !== token) return
    examPlanState = "failed"
    // A storage outage is explained by the notice at the top; this line steps aside meanwhile.
    byId("plan-error").toggleAttribute("data-storage-line", Boolean(error.storage))
  }
}

// Draws the rows and the list again from what the page holds.
function redrawPlans() {
  if (panelsPayload) renderPanels(panelsPayload)
  else renderPlanDates()
}

// ----- From your test requests, and questions for your clinician -----

function followupLabel(item) {
  // The "Review this test request" item names no exam, so no test was detected.
  if (item.status !== "completed" && item.document_id && !item.exam_key) return "Review"
  return followupLabels[item.status] ?? "Review"
}

function followupBadge(item) {
  const badge = element("span", "tag")
  const label = followupLabel(item)
  if (label === followupLabels.recommended) labelControl(badge, label, detectedHint)
  else badge.textContent = label
  return badge
}

// Section 4: the newest saved sample of the exam, when it is dated on or after the request.
function sampleSinceRequest(item) {
  if (isoDay(item.sample_since_request)) return item.sample_since_request
  const requested = item.source_document?.date
  const last = item.last_result_date
  return isoDay(requested) && isoDay(last) && last >= requested ? last : null
}

function statusButton(item) {
  const button = element("button")
  const complete = item.status === "completed"
  button.type = "button"
  button.dataset.key = "followup:" + item.id + ":toggle"
  labelControl(button, complete ? "Reopen" : "Mark complete", item.label || "this item")
  const next = complete ? (item.document_id ? "recommended" : "discuss") : "completed"
  button.addEventListener("click", () => setFollowupStatus(item, next, button))
  return button
}

function requestRow(item) {
  const row = element("li", "plan-request")
  const line = element("div", "row")
  line.append(element("strong", "", item.label || "Unnamed test"), followupBadge(item))
  row.append(line)
  if (item.exam_key) {
    if (validInterval(item.recurrence)) {
      const source = requestSourceLine(itemRequest(item), "item-meta plan-source")
      if (item.recurrence.scope === "request") source.append(". Written for all the tests in that request.")
      row.append(source)
    }
    if (validInterval(item.override)) row.append(element("p", "item-meta", "Interval you set for this request: " + everyText(item.override)))
    if (panelKeys.has(item.exam_key)) row.append(element("p", "item-meta", "Results are listed under the panel’s tests."))
    else if (!item.last_result_date) row.append(element("p", "item-meta", "No sample saved yet"))
    const others = Array.isArray(item.also_requested_in) ? item.also_requested_in.length : 0
    if (others) row.append(element("p", "item-meta", "Also requested in " + counted(others, "other request")))
    const order = bookingNode({ exam_key: item.exam_key, name: item.label })
    if (order) row.append(order)
  }
  const actions = element("div", "plan-actions")
  const record = documents.find((entry) => entry.id === item.document_id)
  if (item.document_id) {
    const link = element("a", "", "Source · " + (record?.title || item.source_document?.title || "the saved test request"))
    link.href = recordsLink(item.document_id)
    actions.append(link)
  }
  actions.append(statusButton(item))
  row.append(actions)
  const sample = item.status !== "completed" && item.exam_key ? sampleSinceRequest(item) : null
  if (sample) {
    const hint = element("p", "item-meta", "A sample dated ")
    hint.append(dateNode(sample), " is saved for this test.")
    row.append(hint)
  }
  return row
}

function questionRow(item) {
  const row = element("li", "plan-question")
  const line = element("div", "row")
  const name = item.label || "Unnamed question"
  line.append(element("strong", "", name), followupBadge(item))
  row.append(line)
  if (typeof item.note === "string" && item.note) row.append(element("p", "item-note", item.note))
  const actions = element("div", "plan-actions")
  const remove = element("button")
  remove.type = "button"
  remove.dataset.key = "followup:" + item.id + ":remove"
  labelControl(remove, "Remove", name)
  const panel = element("div", "plan-confirm")
  panel.id = "confirm-question-" + item.id
  panel.setAttribute("role", "group")
  const question = element("p", "", "Remove “" + name + "” from your questions?")
  question.id = panel.id + "-text"
  panel.setAttribute("aria-labelledby", question.id)
  remove.setAttribute("aria-controls", panel.id)
  const keep = element("button", "", "Keep item")
  keep.type = "button"
  keep.dataset.key = "followup:" + item.id + ":keep"
  const confirm = element("button", "danger", "Remove item")
  confirm.type = "button"
  confirm.dataset.key = "followup:" + item.id + ":confirm"
  const choices = element("div", "plan-actions")
  choices.append(keep, confirm)
  panel.append(question, choices)
  const show = (open) => {
    panel.hidden = !open
    remove.setAttribute("aria-expanded", String(open))
  }
  show(removing === item.id)
  remove.addEventListener("click", () => {
    const opening = panel.hidden
    removing = opening ? item.id : null
    renderChecklist()
    byId("plan-questions").querySelector('[data-key="' + CSS.escape("followup:" + item.id + (opening ? ":keep" : ":remove")) + '"]')?.focus()
  })
  keep.addEventListener("click", () => {
    removing = null
    renderChecklist()
    byId("plan-questions").querySelector('[data-key="' + CSS.escape("followup:" + item.id + ":remove") + '"]')?.focus()
  })
  confirm.addEventListener("click", () => removeQuestion(item, [remove, keep, confirm]))
  panel.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !keep.disabled) keep.click()
  })
  actions.append(statusButton(item), remove)
  row.append(actions, panel)
  return row
}

function checklistDate(item) {
  return item.source_document?.date ?? ""
}

// Open items first, then by the request date (newest first), then by name.
function checklistOrder(first, second) {
  return Number(first.status === "completed") - Number(second.status === "completed") ||
    String(checklistDate(second)).localeCompare(String(checklistDate(first))) ||
    String(first.label ?? "").localeCompare(String(second.label ?? ""))
}

// Replaces a list's rows and gives focus back to the control that had it.
function replaceRows(list, rows) {
  const key = list.contains(document.activeElement) ? document.activeElement.dataset.key ?? "" : ""
  list.replaceChildren(...rows)
  if (key) list.querySelector('[data-key="' + CSS.escape(key) + '"]')?.focus()
}

function renderChecklist() {
  const failed = followup === null
  byId("checklist-error").hidden = !failed
  byId("checklist-retry").hidden = !failed
  renderBookingNote()
  if (!Array.isArray(followup)) return
  const items = followup.filter((item) => item && typeof item === "object" && typeof item.id === "string")
  const fromRequests = items.filter((item) => item.document_id).toSorted(checklistOrder)
  const own = items.filter((item) => !item.document_id).toSorted(checklistOrder)
  if (removing && !own.some((item) => item.id === removing)) removing = null
  replaceRows(byId("plan-requests"), fromRequests.map(requestRow))
  byId("plan-requests").hidden = fromRequests.length === 0
  byId("plan-requests-empty").hidden = fromRequests.length > 0
  replaceRows(byId("plan-questions"), own.map(questionRow))
  byId("plan-questions").hidden = own.length === 0
  byId("plan-questions-empty").hidden = own.length > 0
}

function checklistMessage(message, isError = false) {
  setText(byId("checklist-status"), isError ? "" : message)
  setText(byId("checklist-error-message"), isError ? message : "")
}

function replaceFollowup(item) {
  const items = Array.isArray(followup) ? followup : []
  const index = items.findIndex((entry) => entry.id === item.id)
  if (index === -1) items.push(item)
  else items[index] = item
  followup = items
  renderChecklist()
}

async function setFollowupStatus(item, status, button) {
  button.disabled = true
  checklistMessage("")
  try {
    replaceFollowup(await request(clinicalPath + "/followup/" + encodeURIComponent(item.id), jsonOptions("PATCH", { status })))
    checklistMessage(status === "completed" ? "Item marked complete." : "Item reopened.")
    document.querySelector('[data-key="' + CSS.escape("followup:" + item.id + ":toggle") + '"]')?.focus()
  } catch (error) {
    button.disabled = false
    checklistMessage(error.status === 404 ? "This item is no longer in your records. Reload the page." : "Could not update the item. Try again.", true)
    button.focus()
  }
}

async function removeQuestion(item, controls) {
  for (const control of controls) control.disabled = true
  checklistMessage("")
  let outcome = "done"
  try {
    await request(clinicalPath + "/followup/" + encodeURIComponent(item.id), { method: "DELETE" })
  } catch (error) {
    outcome = error.status === 404 ? "missing" : error.status === 409 ? "conflict" : "failed"
  }
  if (outcome === "failed" || outcome === "conflict") {
    for (const control of controls) control.disabled = false
    checklistMessage(outcome === "conflict"
      ? "This item comes from a saved test request, so it cannot be removed on its own. You can mark it complete instead."
      : "Could not remove the item. Try again.", true)
    controls[1].focus()
    return
  }
  removing = null
  followup = (followup ?? []).filter((entry) => entry.id !== item.id)
  renderChecklist()
  checklistMessage(outcome === "done" ? "Question removed." : "That item was already removed.")
  byId("questions-title").focus()
}

byId("question-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  const form = event.currentTarget
  const label = byId("question-label")
  const note = byId("question-note")
  const text = label.value.trim()
  label.removeAttribute("aria-invalid")
  if (!text || text.length > 160) {
    label.setAttribute("aria-invalid", "true")
    checklistMessage("Enter a question or test of up to 160 characters.", true)
    label.focus()
    return
  }
  const submit = form.querySelector('button[type="submit"]')
  submit.disabled = true
  checklistMessage("")
  const record = note.value.trim() ? { label: text, note: note.value.trim() } : { label: text }
  try {
    replaceFollowup(await request(clinicalPath + "/followup", jsonOptions("POST", record)))
  } catch {
    submit.disabled = false
    checklistMessage("Could not add the question. Try again.", true)
    submit.focus()
    return
  }
  submit.disabled = false
  form.reset()
  checklistMessage("Question added.")
  label.focus()
})

// ----- Appointment reminder (design ED1; the same form and wording as Medical records had) -----

function localDay(date = new Date()) {
  return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, "0"), String(date.getDate()).padStart(2, "0")].join("-")
}

function renderReminder() {
  const next = byId("reminder-next")
  const repeat = byId("reminder-repeat")
  const saved = reminder && isoDay(reminder.next_date) ? reminder : null
  next.replaceChildren()
  next.hidden = !saved
  repeat.hidden = !saved?.interval_days
  setText(repeat, "")
  byId("reminder-remove").hidden = !saved
  setText(byId("reminder-toggle"), saved ? "Edit reminder" : "Set a reminder")
  if (!saved) return
  const today = Date.parse(localDay() + "T00:00:00Z")
  const start = Date.parse(saved.next_date + "T00:00:00Z")
  const interval = Number.isInteger(saved.interval_days) ? saved.interval_days * millisecondsPerDay : 0
  const upcoming = start < today && interval
    ? new Date(start + Math.ceil((today - start) / interval) * interval).toISOString().slice(0, 10)
    : saved.next_date
  next.append(start < today && !interval ? "Previous reminder date " : "Next reminder ", dateNode(upcoming))
  if (interval) setText(repeat, saved.interval_days === 1 ? "Repeats every day" : "Repeats every " + saved.interval_days + " days")
}

function fillReminderForm() {
  byId("reminder-date").min = localDay()
  byId("reminder-date").value = reminder?.next_date ?? ""
  byId("reminder-every").value = reminder?.interval_days ?? ""
  byId("reminder-unit").value = "days"
  byId("reminder-entry").open = !reminder
}

function reminderMessage(message, isError = false) {
  setText(byId("reminder-status"), isError ? "" : message)
  setText(byId("reminder-error"), isError ? message : "")
}

byId("reminder-form").addEventListener("submit", async (event) => {
  event.preventDefault()
  const form = event.currentTarget
  const date = byId("reminder-date")
  const every = byId("reminder-every").value.trim()
  const intervalDays = every ? Number(every) * (byId("reminder-unit").value === "weeks" ? 7 : 1) : null
  if (!isoDay(date.value)) {
    reminderMessage("Enter the next test date.", true)
    date.focus()
    return
  }
  if (intervalDays !== null && (!Number.isSafeInteger(intervalDays) || intervalDays < 1 || intervalDays > 3660)) {
    reminderMessage("Enter a repeat interval between 1 and 3,660 days.", true)
    byId("reminder-every").focus()
    return
  }
  const controls = [...form.querySelectorAll("button, input, select")]
  for (const control of controls) control.disabled = true
  reminderMessage("")
  try {
    reminder = await request(clinicalPath + "/reminder", jsonOptions("PUT", { next_date: date.value, interval_days: intervalDays }))
    renderReminder()
    reminderMessage("Reminder saved.")
  } catch {
    reminderMessage("Could not save the reminder. Check the date and repeat interval.", true)
  } finally {
    for (const control of controls) control.disabled = false
  }
})

byId("reminder-remove").addEventListener("click", async (event) => {
  const button = event.currentTarget
  button.disabled = true
  reminderMessage("")
  try {
    await request(clinicalPath + "/reminder", { method: "DELETE" })
    reminder = null
    renderReminder()
    fillReminderForm()
    reminderMessage("Reminder removed. Remove any imported copy in your calendar.")
    byId("reminder-date").focus()
  } catch {
    reminderMessage("Could not remove the reminder. Try again.", true)
  } finally {
    button.disabled = false
  }
})

let resultsLoading = null
// The last panels answer, so a saved plan redraws the rows without asking for it again.
let panelsPayload = null

async function loadResults() {
  const loading = Symbol("results")
  resultsLoading = loading
  const status = byId("results-status")
  byId("results-retry").hidden = true
  if (!byId("groups").childElementCount) setText(status, "Loading your results…")
  const [panels, notes, order] = await Promise.allSettled([
    request(clinicalPath + "/panels"),
    explanations ? Promise.resolve(explanations) : request("/v1/panels/explanations"),
    booking ? Promise.resolve(null) : request("/v1/panels/booking"),
    loadExamPlan(),
  ])
  if (resultsLoading !== loading) return
  lastLoad = Date.now()
  if (notes.status === "fulfilled") explanations = notes.value
  // Without the order-form table the cards simply leave out the booking lines.
  if (order.status === "fulfilled" && order.value) booking = readBooking(order.value)
  if (panels.status === "rejected") {
    status.classList.add("error")
    status.setAttribute("data-storage-line", "")
    setText(status, byId("groups").childElementCount
      ? "Could not refresh your results. Showing the results loaded earlier."
      : "Could not load your results.")
    byId("results-retry").hidden = false
    panelsFailed = !panelData
    // Rows loaded earlier take the new next dates.
    redrawPlans()
    renderChecklist()
    return
  }
  panelsFailed = false
  status.classList.remove("error")
  status.removeAttribute("data-storage-line")
  setText(status, notes.status === "rejected" ? "Test explanations could not be loaded. Results are shown without them." : "")
  panelsPayload = panels.value
  renderPanels(panels.value)
  renderChecklist()
}

// ----- Sent off this PC -----

function pagesText(send) {
  const pages = Array.isArray(send.pages) ? send.pages : []
  return pages.length ? pages.join(", ") : String(send.page_count ?? "—")
}

async function loadEgress() {
  byId("egress-retry").hidden = true
  let sends
  try {
    sends = (await request(clinicalPath + "/egress")).sends ?? []
  } catch {
    setText(byId("egress-status"), "Could not load the send log.")
    byId("egress-retry").hidden = false
    return
  }
  setText(byId("egress-status"), "")
  byId("egress-rows").replaceChildren(...sends.map((send) => {
    const row = element("tr")
    const cells = [
      ["Date", timeNode(send.at)],
      ["Report", send.title || "Untitled report"],
      ["Model", send.model || "—"],
      ["Pages", pagesText(send)],
      ["Status", sendStatuses.get(send.status) ?? "Did not complete"],
    ]
    for (const [label, content] of cells) {
      const cell = element("td")
      cell.dataset.label = label
      cell.append(content)
      // How many page hashes this PC kept for the send (security C5); older sends have none.
      // The hashes themselves are not shown.
      const hashes = Array.isArray(send.page_sha256) ? send.page_sha256.length : 0
      if (label === "Pages" && hashes > 0) {
        cell.append(element("span", "item-meta page-hashes", counted(hashes, "page hash", "page hashes") + " kept on this PC"))
      }
      row.append(cell)
    }
    return row
  }))
  byId("egress-wrap").hidden = sends.length === 0
  byId("egress-empty").hidden = sends.length > 0
  setText(byId("egress-summary"), "Show the send log (" + counted(sends.length, "send") + ")")
}

// ----- Tabs -----
// Two tabs (WAI-ARIA tabs, manual activation): All tests by panel, first and the default, and
// Plan next exams. The address names the tab, #all-tests or #plan, so a link can open either and
// Back returns to the tab shown before. Any other address that names an element opens the tab
// holding it; the plan's old addresses open the Plan tab.

const tabs = [
  { hash: "all-tests", tab: byId("tab-all-tests"), panel: byId("all-tests") },
  { hash: "plan", tab: byId("tab-plan"), panel: byId("plan") },
]
const planAddresses = new Set(["followup-title", "priority", "priority-title", "priority-tests", "checklist"])
// A test row named in the address before the results have loaded; shown once they are drawn.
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

// Scrolls to an element named in the address and moves focus there, as a link would.
function reveal(target) {
  if (!target.matches("a[href], button, input, select, textarea, summary, [tabindex]")) target.tabIndex = -1
  target.focus({ preventScroll: true })
  target.scrollIntoView({ block: "start" })
}

function showAddress() {
  const name = addressName()
  const named = tabs.find((item) => item.hash === name)
  pendingAddress = ""
  if (!name || named) {
    selectTab(named ?? tabs[0])
    return
  }
  const target = planAddresses.has(name) ? byId("plan-title") : byId(name)
  const holder = target ? tabs.find((item) => item.panel.contains(target)) : null
  if (!holder) {
    // Not drawn yet, or not on this page: the first tab, and a later look once results load.
    if (!target) pendingAddress = name
    selectTab(tabs.find((item) => !item.panel.hidden) ?? tabs[0])
    return
  }
  selectTab(holder)
  reveal(target)
}

function revealPending() {
  if (!pendingAddress) return
  const target = byId(pendingAddress)
  pendingAddress = ""
  if (target && tabs[0].panel.contains(target) && !tabs[0].panel.hidden) reveal(target)
}

for (const entry of tabs) {
  entry.tab.addEventListener("click", () => {
    if (entry.tab.getAttribute("aria-selected") === "true") return
    history.pushState(null, "", "#" + entry.hash)
    selectTab(entry)
  })
}
byId("panels-tabs").addEventListener("keydown", (event) => {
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
// Back and Forward between tabs, and links to an element on this page.
window.addEventListener("popstate", showAddress)
window.addEventListener("hashchange", showAddress)
showAddress()

// ----- Start -----

byId("consent-send").addEventListener("click", () => {
  const pending = pendingCheck
  pendingCheck = null
  byId("consent").hidden = true
  if (!pending) return
  consentGiven = true
  consentModel = config?.model ?? null
  runCheck(pending.record, true)
  // The step closes, so focus goes back to the (now unavailable) button that opened it.
  if (pending.trigger.isConnected) pending.trigger.focus()
  else byId("documents-title").focus()
})
byId("consent-cancel").addEventListener("click", closeConsent)
byId("consent").addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeConsent()
})
byId("setup-retry").addEventListener("click", loadConfig)
byId("documents-retry").addEventListener("click", loadDocuments)
byId("results-retry").addEventListener("click", loadResults)
byId("checklist-retry").addEventListener("click", async () => {
  // The button hides once the lists load, so focus moves to the section heading.
  if (await loadDocuments()) byId("plan-title").focus()
})
byId("plan-retry").addEventListener("click", async () => {
  await loadExamPlan()
  redrawPlans()
  // The button hides once the next dates load, so focus moves to the section heading.
  if (byId("plan-retry").hidden) byId("plan-title").focus()
})
byId("egress-retry").addEventListener("click", loadEgress)

// The health calendar file carries the browser's time zone, so all-day dates are local (ED4).
byId("calendar-download").href = calendarPath + "?" + new URLSearchParams({
  timezone: examPlan?.timeZone ?? (Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"),
})

examPlan?.configure({
  request,
  badge: checkNode,
  source: sourceNode,
  requestSource: requestSourceLine,
  rowAddress: (key) => panelTest(key)?.id ?? "",
  redraw: redrawPlans,
  reload: async () => {
    await loadExamPlan()
    redrawPlans()
  },
})

// Values approved in Medical records join the history when this tab is shown again, at most
// every 30 seconds (design section 4).
let lastLoad = Date.now()
document.addEventListener("visibilitychange", () => {
  if (document.hidden || running || examPlan?.dialogOpen || Date.now() - lastLoad < 30000) return
  lastLoad = Date.now()
  loadDocuments().then(loadResults)
})

loadConfig()
loadDocuments().then(loadResults)
loadEgress()
