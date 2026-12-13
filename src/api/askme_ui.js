"use strict"

// Ask me (ASK_ME.md sections 6.4, 6.5 and 8; ASKME-10): saved conversations about the research
// library and, when the owner turns it on for one conversation, their own records. Conversations
// are kept by the dashboard on this PC. This page holds the open one in variables only and writes
// nothing to browser storage, cookies, history or the address. Every server string is written
// with textContent: no HTML, no Markdown and no links from the model. Links are built only from
// local record paths and public paper identifiers.

const byId = (id) => document.getElementById(id)
const apiPath = "/v1/askme"
const requestTimeout = 20000
const prepareTimeout = 60000
// The dashboard gives a turn 150 seconds (ASK_ME.md 2.2).
const turnTimeout = 160000
const listPageSize = 50
const defaultQuestionChars = 1000
const defaultTurnLimit = 200
const idPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const numberFormat = new Intl.NumberFormat()
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" })
const clockFormat = new Intl.DateTimeFormat(undefined, { timeStyle: "short" })
const timeFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" })

// ----- Fixed texts (ASK_ME.md 6.5 and 8.2; askme/texts.py and research/ask.py) ---------------
// Signed by health-safety. Change them only together with the server's copies.
const texts = Object.freeze({
  pageNotice: "Ask me answers from the research library on this PC and, when you turn it on for a conversation, from your own records. Answers are written by AI, are not checked by a person and are not advice. It does not diagnose, suggest medicine or dose changes, or say when a test is due.",
  ownDataConsent: "For this conversation, each question you send goes to OpenRouter and then to a model provider with a zero-data-retention policy, together with the parts of your records that match it, from: {categories}. Up to 4 earlier questions of this conversation and the answers written for them are sent with it. Your question is sent exactly as you typed it. Age and sex are added to blood results only if Include age and sex is ticked. Your name, date of birth, address, document titles and file names are never sent. Known identifiers are removed from notes and document text, and anything that still looks like one is withheld, but names of other people that are not on your Never send these words list can still be sent. If a send fails, it may be tried again, up to 3 attempts in all, possibly with a different provider. This PC cannot verify the providers' policies. OpenRouter states that it screens all requests, including zero-retention ones, for child sexual abuse material and may keep flagged content for review, and that it assigns a topic category to each prompt after separating it from the account. Questions and answers are saved on this PC. You can turn this off at any time; what was already sent cannot be recalled.",
  askmeLabel: "AI-written answer from your records and {n} public papers. Not checked by a person. Not advice.",
  askmeLabelOne: "AI-written answer from your records and 1 public paper. Not checked by a person. Not advice.",
  askmeLabelRecordsOnly: "AI-written answer from your records. Not checked by a person. Not advice.",
  answerLabel: "AI-drafted answer from {n} public papers. Not checked by a person. Not advice.",
  answerLabelOne: "AI-drafted answer from 1 public paper. Not checked by a person. Not advice.",
  footer: "Ranges and flags come only from your own reports. This chat does not diagnose, suggest medicine or dose changes, or say when a test is due; your clinician can help with those.",
  diagnosis: "Not answered. This chat cannot say whether you have a condition, what is causing a symptom or what a result means for your health; your clinician can. It can show what your records say and what studies report on the topic.",
  decision: "Not answered. This chat does not give doses, suggest starting, stopping or changing a medicine or supplement, say when a test is due, or choose treatments; your clinician can. It can show what you entered and what studies compared.",
  offPersonal: "This conversation does not use your health data, so this question was not sent. To ask about your own records, turn on Use my health data for this conversation.",
  noRecords: "No records on this PC matched this question, so none were sent. Records are matched by test names, words and dates in the question, so a record saved under another name may not be found.",
  // Before sending (HS-BATCH-1).
  noRecordsPreview: "No records on this PC matched this question, so none will be sent. Records are matched by test names, words and dates in the question, so a record saved under another name may not be found.",
  // The same when part of the records could not be read or searched (CONT-18-FIX-K).
  noRecordsPreviewUnread: "No records that this PC could check matched this question, so none will be sent. The parts listed under \"Not read on this PC\" were not checked.",
  offRange: "Ranges come only from your own reports; turn on Use my health data to see what your reports printed.",
  rangesOwn: "Ranges and flags come only from your own reports",
  researchSeparator: "The research below describes the people in the studies. It is not compared with your records and does not say what applies to you.",
  answerWrittenOn: "Answer written on {date}.",
  // Not shown yet: this build does not compare sent records with the current ones.
  recordChanged: "This record has changed or been deleted since this answer was written.",
  deleteDialog: "Deleting removes the questions, answers and the record of exactly what was sent. A log of when your data was sent to AI, with categories and counts only, stays on the Health page. Copies remain in older backups until they are removed: 7 daily and 4 weekly backups, and manual backups until you remove them.",
  ocrNote: "Read by OCR on this PC. It may contain reading errors; check it against the document.",
  recordsWithheld: "The AI summary of your records did not pass this PC's checks, so it is not shown. The records that were sent are listed below.",
  researchWithheld: "The AI summary of the papers did not pass this PC's checks, so it is not shown. Any papers found are listed below.",
  symptom: "This chat cannot assess symptoms. For new, severe or worrying symptoms, contact your clinician.",
  medicine: "This question mentions a medicine or supplement. Any change to it is for you and your clinician to decide.",
  abstain: "No answer drafted. The papers found in this PC's research library do not answer this question. That does not mean no research exists on it.",
  // An insufficient verdict on a turn that sent records (HS-BATCH-1).
  insufficientRecords: "No answer written. The AI found that the records sent with this question and the papers found in this PC's research library do not answer it. A record saved under another name may not have been sent, and research may exist that this library does not hold.",
  // An insufficient verdict with own data on and no records sent (HS-BATCH-2).
  insufficientNoRecords: "No answer written. No records on this PC matched this question, so none were sent, and the papers found in this PC's research library do not answer it. Records are matched by test names, words and dates in the question, so a record saved under another name may not be found, and research may exist that this library does not hold.",
  // An insufficient verdict on a turn that sent records but no paper (papers_outcome
  // "below_floor" or "relevance_unavailable"; askme/texts.py ASKME_INSUFFICIENT_OWN_NO_PAPERS_TEXT).
  insufficientOwnNoPapers: "No answer written. The AI found that the records sent with this question do not answer it. No paper from this PC's research library was sent with it, because none matched closely enough or this PC could not check which papers match. A record saved under another name may not have been sent, and research may exist that this library does not hold.",
  ownDataNoRecordsMarker: "Use my health data was on; no records were sent",
  unavailable: "Answer unavailable. The AI service did not return a usable draft. Any papers found are listed below.",
  mayHaveReached: "Your question may have reached OpenRouter.",
  outcomeUnknown: "This question may have reached OpenRouter. No answer was saved.",
  pending: "This question is still being answered, or its answer was not saved. It may have reached OpenRouter. Reload the page later to see it.",
  // A turn the model judged a diagnosis or decision question: saved as refused, but it was sent
  // (refused_by "model", receipt.sent true). Not in askme/texts.py; listed for HS-BATCH-3.
  modelRefused: "This question was sent; the model declined to answer it.",
  // The dashboard's own time limit for a turn passed; the turn keeps running and saves (routes.py).
  stillRunning: "The answer is taking longer than the dashboard waits. It may still finish and be saved here; reload the conversation in a minute to see it. Your question may have reached OpenRouter.",
  blockedBeforeSend: "A check on this PC stopped this question just before it was sent.",
  // A blocked retry whose receipt says an earlier attempt was sent (HS-BATCH-3 minor 6).
  blockedRepeat: "A check on this PC stopped a repeat attempt of this question before it was sent. An earlier attempt reached OpenRouter; what it sent is listed below.",
  // The same under the question box, which is below the conversation (listed for health-safety).
  blockedRepeatAbove: "A check on this PC stopped a repeat attempt of this question before it was sent. An earlier attempt reached OpenRouter; what it sent is listed above, under Sent with this question.",
  // ASKME-13-FIX (listed for health-safety re-check): a stop of sharing that landed during a turn
  // (turn failure "sharing_stopped"). The turn's receipt says whether anything was sent first.
  sharingStoppedMid: "Sharing was stopped while this question was being sent, so no further attempt was made. What was sent before the stop is listed below.",
  // The same under the question box, which is below the conversation.
  sharingStoppedMidAbove: "Sharing was stopped while this question was being sent, so no further attempt was made. What was sent before the stop is listed above, under Sent with this question.",
  sharingStoppedBefore: "Sharing was stopped before this question was sent, so nothing was sent.",
  receiptNothing: "Nothing was sent off this PC for this question.",
  receiptUnknown: "Details of what was sent are not available for this question. It may have reached OpenRouter. If Use my health data was on, the Health page lists the send.",
  recordsUsed: "As sent with this question. Values, ranges and flags of blood results are as saved on this PC from your reports or entered by you; this PC adds no range or flag of its own. Position places a value against the report's printed range. Apple Health values are averages or totals worked out on this PC.",
  ownDataOnNote: "On: each question in this conversation is sent to OpenRouter with the parts of your records that match it.",
  ownDataOffNote: "Off: questions in this conversation are sent to OpenRouter without your records. A check on this PC tries to stop questions that hold personal health details, yours or someone else's; it can miss some.",
  keyRefusedTurn: "OpenRouter refused the request: the key's credit or limit was reached.",
  keyRefusedLast: "OpenRouter refused the last question: the key's credit or limit was reached. Nothing more was sent.",
  resumeTitle: "Resume sharing?",
  resumeBody: "Features you have switched on to send your health data to AI, including Ask me conversations with Use my health data turned on, can send it again from the next request. Earlier sends are not affected. You can stop sharing again at any time.",
  globalTitle: "Allow Ask me to use your health data?",
  globalBody: "This makes the Use my health data switch available in Ask me. Every conversation still starts with it off, and nothing is sent until you turn it on for a conversation. This is what each question sends when it is on:",
  ownDataOnNotice: "Ask me was allowed to use your health data on {date} at {time} on this PC. Your records are sent only from conversations where Use my health data is turned on, and each send is listed on the Health page. If you did not make this change, you can switch it off on the System page.",
  off: "Ask me is switched off. Saved conversations can still be read and deleted. Nothing is sent while it is off. It can be switched on from the System page.",
  noKey: "Ask me needs the OpenRouter key for questions on this PC.",
  spend: "Ask me spend: today {today}, this month {month}. No app limit; your OpenRouter key limit applies.",
  keyRemaining: "Key limit remaining: {x}",
  noLimit: "Your OpenRouter key has no spending limit. Ask me has no app limit either, so its cost is bounded only by how often you send questions. A limit can be set at OpenRouter.",
  sharedKey: "This key is also used by the other AI features on this PC.",
  lastHour: "Ask me has used {x} in the last hour.",
  velocity: "Sending is paused for {n} seconds: at most one question every {min} seconds and {per_hour} an hour. This is a rate limit, not a spending limit; it can be changed on the System page.",
  // ASK_ME.md 8.2 ends "({label})"; the dashboard never sends the key label (routes.py), so the
  // page names the date only.
  keyChanged: "The OpenRouter key used by Ask me was changed on {set_at}.",
  worstCase: "A question can cost up to {x} for each attempt, up to 3 attempts.",
  storage: "Your saved conversations cannot be read right now. Nothing was sent.",
  research: "The research library is unavailable, so questions cannot be sent (the spending record is kept there).",
  ownDataOffGlobal: "Using your health data is switched off on this PC",
  sharingStopped: "Sharing is stopped on this PC.",
  // ASK_ME.md 8.1 (M2a): the stop holds in memory but was not written to the database.
  stopNotSaved: "The stop could not be saved, so it ends when the dashboard restarts. To keep Ask me from using your health data after that, also switch off Allow Ask me to use your health data on the System page.",
  resumeTyped: "To confirm, type \"resume sharing\"",
  ownDataBanner: "This conversation uses your health data: {categories}.",
  earlierSent: "Earlier questions in this conversation already sent your data; they are not sent again.",
  otherPerson: "This question is about another person. Their health details are not yours to share. Ask about the topic in general instead.",
})
// The version of the consent texts this page shows (askme/texts.py GLOBAL_CONSENT_VERSION, v3
// after HS-BATCH-2). It names the page's own copies of GLOBAL_CONSENT_DIALOG and R9 above, so it
// changes with them. The dashboard does not serve the texts or their version yet: when the status
// names a version, the page sends it only if it is the one shown here, and otherwise asks for a
// reload. A wrong version is refused by the dashboard (409 consent_required), never logged.
const shownConsentVersion = "askme_global_consent_v3"
const consentPattern = /^askme_global_consent_v[0-9]{1,4}$/
const consentOutdated = "This page shows an older consent text than the dashboard expects. Reload the page and read it again."
const progressSteps = [
  [0, "Checking the question", false],
  [1500, "Finding your records", true],
  [4000, "Searching the research library", false],
  [9000, "Writing a draft", false],
]

// The four categories a conversation can use, in the banner's order (ASK_ME.md 8.2).
const categoryWords = new Map([
  ["blood_results", "Blood results"],
  ["activity_sleep", "Activity and sleep"],
  ["medicines_notes", "Medicines and notes"],
  ["profile_documents", "Profile and documents"],
])
const allCategories = [...categoryWords.keys()]
// The same categories in full, as the R9 consent text names them (HS-BATCH-1). Joined with "; ".
const categoryDetails = new Map([
  ["blood_results", "Blood results"],
  ["activity_sleep", "Apple Health activity, sleep, heart rate, blood pressure, body measurements and workouts"],
  ["medicines_notes", "Medicines, logged doses and journal notes"],
  ["profile_documents", "Profile (age, sex, height, weight, daily goals and training plan) and document text"],
])
// Field classes of the share log and receipt counts (ASK_ME.md 7.1).
const classWords = new Map([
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
// Kinds of record in "Records used" (one R line each, ASK_ME.md 4.2).
const recordKinds = new Map([
  ["blood_result", "Blood results"],
  ["activity", "Activity and sleep"],
  ["blood_pressure", "Blood pressure"],
  ["body", "Body measurements"],
  ["workout", "Workouts"],
  ["medicine", "Medicines and supplements"],
  ["medicine_dose", "Logged doses"],
  ["journal_note", "Journal notes"],
  ["profile", "Profile"],
  ["document_text", "Document text"],
])
const fieldOrder = [
  "test", "metric", "type", "kind", "name", "name_as_entered", "value", "systolic", "diastolic", "unit",
  "printed_range", "printed_flag", "position", "period", "part_of_day", "form", "amount_as_entered",
  "schedule_as_entered", "started", "stopped", "doses_logged_in_window", "last_dose_logged",
  "duration_min", "distance_km", "average_heart_rate", "active_energy_kcal", "days_with_data", "age",
  "sex_for_reference", "height_cm", "weight_kg", "daily_goals", "training_plan", "tags", "document",
  "page", "read_by", "text", "date", "verification", "source",
]
const fieldWords = new Map([
  ["test", "Test"],
  ["metric", "Measure"],
  ["type", "Type"],
  ["kind", "Kind"],
  ["name", "Name as entered"],
  ["name_as_entered", "Name as entered"],
  ["value", "Value"],
  ["systolic", "Systolic"],
  ["diastolic", "Diastolic"],
  ["unit", "Unit"],
  ["printed_range", "Printed range"],
  ["printed_flag", "Printed flag"],
  ["position", "Position"],
  ["period", "Period"],
  ["part_of_day", "Part of day"],
  ["form", "Form"],
  ["amount_as_entered", "Amount as entered"],
  ["schedule_as_entered", "Schedule as entered"],
  ["started", "Started"],
  ["stopped", "Stopped"],
  ["doses_logged_in_window", "Doses logged in window"],
  ["last_dose_logged", "Last dose logged"],
  ["duration_min", "Duration (min)"],
  ["distance_km", "Distance (km)"],
  ["average_heart_rate", "Average heart rate"],
  ["active_energy_kcal", "Active energy (kcal)"],
  ["days_with_data", "Days with data"],
  ["age", "Age"],
  ["sex_for_reference", "Sex for reference"],
  ["height_cm", "Height (cm)"],
  ["weight_kg", "Weight (kg)"],
  ["daily_goals", "Daily goals"],
  ["training_plan", "Training plan"],
  ["tags", "Tags"],
  ["document", "Document"],
  ["page", "Page"],
  ["read_by", "Read by"],
  ["text", "Text as sent"],
  ["date", "Date"],
  ["verification", "Verification"],
  ["source", "Source"],
])
// Values that mean nothing was recorded or a field was not sent: muted words, never a zero.
const missingValue = /^(no data|withheld on this PC|not saved)$/i
// Positions outside the report's printed range (the same words as panels_ui.js flagWords).
const outsidePosition = /^(Above|Below) the range printed on the report/
// Local pages a record may link to (ASK_ME.md 6.4).
const recordLinks = [
  [/^\/panels(#[A-Za-z0-9=:_%.-]{1,200})?$/, "Open in Blood panels"],
  [/^\/records(#[A-Za-z0-9=:_%.-]{1,200})?$/, "Open in Medical records"],
  [/^\/medicines(#[A-Za-z0-9=:_%.-]{1,200})?$/, "Open in Medicines"],
  [/^\/timeline(\?date=\d{4}-\d{2}-\d{2})?$/, "Open in Timeline"],
]
// Paper labels and their meaning (research/ask.py LABEL_HINTS).
const preprintLabel = "Preprint: not peer reviewed"
const trialLabel = "Trial registry record, not a journal paper."
const correctedLabel = "Corrected"
const concernLabel = "Journal expression of concern"
const animalLabel = "Animal study"
const notCuratedLabel = "Not curated"
const labelHints = new Map([
  [preprintLabel, "Shared before journal review. Its findings may change."],
  [trialLabel, "A study's registered plan and status. It may not include results."],
  [correctedLabel, "The journal has published a correction to this paper. The abstract shown may not include it."],
  [concernLabel, "The journal has published a notice raising doubts about this paper."],
  [animalLabel, "Done in animals. Results in animals often differ in people."],
  [notCuratedLabel, "Added automatically; nobody has checked it for quality or relevance."],
])
const linkHosts = new Set(["pubmed.ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov", "clinicaltrials.gov", "doi.org"])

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

// Below the page notice. A retry reloads the status and the list.
const storage = storageNotice((node) => document.querySelector("#askme-content > .askme-notice").after(node), () => {
  loadPage(false)
})

// ----- Page state (variables only) ----------------------------------------------------------

let status = null
let conversations = []
let nextBefore = ""
let listLoaded = false
let storageDown = false
// The open conversation: {conversation, turns, readable}, or null for a new one not yet saved.
let current = null
let openToken = 0
// The read of the open conversation's settings after a turn, while it runs (see refreshConversation).
let conversationRefresh = null
let busy = false
let saving = false
let preview = null
let pauseText = ""
let pauseTimer = 0
let progressTimers = []
let dialogAction = null
let dialogCancel = null
let dialogReturn = null
let dialogBusy = false
let dialogTyped = null

// ----- Helpers -------------------------------------------------------------------------------

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function object(value) {
  return isObject(value) ? value : {}
}

function text(value) {
  return typeof value === "string" ? value.trim() : ""
}

function list(value) {
  return Array.isArray(value) ? value : []
}

function count(value) {
  return Number.isInteger(value) && value >= 0 ? value : null
}

function element(tag, className, content) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (content !== undefined) node.textContent = content
  return node
}

function setText(node, content) {
  if (node.textContent !== content) node.textContent = content
}

function fill(template, values) {
  return template.replace(/\{(\w+)\}/g, (match, key) => Object.hasOwn(values, key) ? String(values[key]) : match)
}

function counted(number, noun, plural = noun + "s") {
  return numberFormat.format(number) + " " + (number === 1 ? noun : plural)
}

// Decimal amounts arrive as strings ("0.0123") or numbers.
function amount(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value
  if (typeof value === "string" && /^\d{1,9}(\.\d{1,12})?$/.test(value.trim())) return Number(value)
  return NaN
}

function money(value, digits) {
  const number = amount(value)
  if (!Number.isFinite(number) || number < 0) return ""
  const places = digits ?? (number > 0 && number < 0.01 ? 4 : 2)
  return "$" + number.toFixed(places)
}

function parseTime(value) {
  const parsed = new Date(text(value))
  return Number.isNaN(parsed.getTime()) ? null : parsed
}

function formatTime(value) {
  const parsed = parseTime(value)
  return parsed ? timeFormat.format(parsed) : ""
}

function formatDate(value) {
  const parsed = parseTime(value)
  return parsed ? dateFormat.format(parsed) : ""
}

function humanise(code) {
  const words = text(code).replace(/_/g, " ")
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : ""
}

function categoryWord(code) {
  return categoryWords.get(code) ?? classWords.get(code) ?? humanise(code)
}

function categoryNames(codes) {
  const known = list(codes).map(text).filter(Boolean)
  return (known.length ? known : allCategories).map(categoryWord).join(", ")
}

// The R9 fill: the chosen categories in full, in the banner's order.
function consentCategories(codes) {
  const chosen = new Set(list(codes).map(text).filter(Boolean))
  const known = allCategories.filter((code) => chosen.has(code))
  return (known.length ? known : allCategories).map((code) => categoryDetails.get(code)).join("; ")
}

function missing(content) {
  return element("span", "missing", content)
}

function addFact(container, term, value) {
  const row = element("div")
  row.append(element("dt", "", term))
  const detail = element("dd")
  if (value instanceof Node) detail.append(value)
  else if (text(value)) detail.textContent = value
  else detail.append(missing("Not reported"))
  row.append(detail)
  container.append(row)
}

function announce(message) {
  const node = byId("announce")
  // The same words twice in a row are announced again.
  if (node.textContent === message) node.textContent = ""
  window.setTimeout(() => setText(node, message), 30)
}

function disable(button, disabled) {
  if (disabled) button.setAttribute("aria-disabled", "true")
  else button.removeAttribute("aria-disabled")
}

function isDisabled(button) {
  return button.getAttribute("aria-disabled") === "true"
}

function narrow() {
  return byId("list-toggle").offsetParent !== null
}

// ----- Requests ------------------------------------------------------------------------------

// The fixed code of an error body. Ask me answers with {"askme": <code>}; other fields are read
// in case a shared helper answers.
function codeOf(body) {
  for (const key of ["askme", "code", "error"]) {
    const value = body?.[key]
    if (typeof value === "string" && /^[a-z0-9_-]{1,64}$/.test(value)) return value
  }
  const detail = body?.detail
  return typeof detail === "string" && /^[a-z0-9_-]{1,64}$/.test(detail) ? detail : ""
}

async function request(url, options = {}, timeout = requestTimeout) {
  const response = await fetch(url, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    referrerPolicy: "no-referrer",
    signal: AbortSignal.timeout(timeout),
    ...options,
  })
  if (!response.ok) {
    const error = new Error("Request failed")
    error.status = response.status
    error.storage = await storage.report(response)
    error.retryAfter = retryAfterSeconds(response)
    let body = null
    try {
      body = await response.json()
    } catch { /* The status code is enough. */ }
    error.body = object(body)
    error.code = codeOf(error.body)
    throw error
  }
  // Conversation routes read the local database; their answer means it is back.
  const fromStorage = url.startsWith(apiPath + "/conversations")
  if (response.status === 204 || response.status === 202) {
    if (fromStorage) storage.recovered()
    return {}
  }
  let body = null
  try {
    body = await response.json()
  } catch { /* Handled below. */ }
  if (!isObject(body)) {
    const error = new Error("Unreadable answer")
    error.unreadable = true
    throw error
  }
  if (fromStorage) {
    storage.recovered()
    storageDown = false
  }
  return body
}

function jsonOptions(method, data) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }
}

function isTimeout(error) {
  return error?.name === "TimeoutError" || error?.name === "AbortError"
}

const ledgerText = "Questions cannot be sent right now: this PC could not write its spending record, so nothing more is sent until it can."

// Page words for the fixed codes the Ask me routes answer with (askme/routes.py and turn.py).
// Operational words only: no health wording. Callers add "Nothing was sent." or "Nothing was
// changed." where that is what happened. A code not listed gets a general sentence by status.
const codeTexts = new Map([
  ["askme_requires_postgresql", "Ask me needs the PostgreSQL database on this PC, so it is not available with this set-up."],
  ["askme_multi_process", "Ask me works in one dashboard process only, and more than one is running on this PC. Restart the dashboard: with Restart beside Dashboard on the System page, or by running .\\health restart in the project folder."],
  ["askme_off", "Ask me is switched off on this PC. It can be switched on from the System page."],
  ["owner_data_off", texts.ownDataOffGlobal + "."],
  ["sharing_stopped", texts.sharingStopped],
  ["sharing_state_unreadable", "This PC could not read whether sharing is stopped, so it counts as stopped."],
  ["latch_unavailable", "This PC could not save the change, so sharing is still stopped. Try again."],
  ["switches_unavailable", "The Ask me settings file on this PC could not be read or saved."],
  ["consent_required", consentOutdated],
  ["revision_conflict", "This was changed in another window. Try again."],
  // ASKME-13-FIX codes (listed for health-safety re-check). This text says itself that nothing
  // was sent, so the send path does not add it again.
  ["conversation_changed", "This conversation changed while the question was being prepared. Nothing was sent. Check it and ask again."],
  ["consent_outdated", "The consent text changed since you agreed. Read it and agree again before Ask me uses your health data."],
  ["conversation_unreadable", "This conversation could not be read on this PC."],
  ["unreadable", "Saved Ask me data could not be read on this PC."],
  ["storage_error", "Saved Ask me data could not be read on this PC."],
  ["conversation_limit", "You have the most saved conversations this PC keeps. Delete some to start a new one."],
  ["turn_in_progress", "Another question in this conversation is still being answered. Wait for it, then try again."],
  ["turn_limit", "This conversation has reached its question limit. Start a new conversation to ask more."],
  ["rate_limited", "Too many requests in one minute. Wait a moment, then try again."],
  ["body_too_large", "The request was too large for the dashboard."],
  ["body_timeout", "The request took too long to reach the dashboard. Try again."],
  ["confirm_required", "The confirmation was not accepted. Try again."],
  ["index_unavailable", "The index of your records is not available on this PC right now."],
  ["ledger", ledgerText],
  ["ledger_unavailable", ledgerText],
  ["prices", "The price list for the AI model could not be read on this PC, so the most a question can cost is not known. Try again later."],
  ["no_key", texts.noKey],
  ["key_unreadable", "The OpenRouter key file for Ask me could not be read on this PC."],
  ["medicine_list_unavailable", "Your medicines list could not be read on this PC, and every question is checked against it before it is sent. Try again once the Medicines page loads."],
  ["identifier_sources_unavailable", "This PC could not read the names and details it removes before sending. Try again once the Profile and Medical records pages load."],
  ["identifier_after_build", texts.blockedBeforeSend],
  ["payload_changed", texts.blockedBeforeSend],
])

function codeMessage(code) {
  return codeTexts.get(text(code)) ?? ""
}

// The consent version to send with the text this page shows, or "" when the dashboard names
// another one (the page is then out of date and sends nothing).
function consentVersion() {
  const served = text(status?.consent_version) || text(object(status?.consent).version)
  if (served && consentPattern.test(served) && served !== shownConsentVersion) return ""
  return shownConsentVersion
}

// A short message for errors outside sending: loading, settings, renaming and deleting.
function generalError(error, what) {
  if (error?.storage) {
    storageDown = true
    return texts.storage
  }
  if (error?.unreadable) return "The dashboard sent an answer this page could not read. " + what
  if (isTimeout(error)) return "The dashboard on this PC took too long to answer. " + what
  if (error?.status === 404) return "This conversation is no longer on this PC."
  if (error?.status === 503 && Object.hasOwn(error.body ?? {}, "research")) return texts.research
  const message = codeMessage(error?.code)
  if (message) return message
  if (error?.status) return "Something went wrong in the dashboard on this PC. " + what
  return "Could not reach the dashboard on this PC. Check that it is running. " + what
}

// ----- Status, banners and the spend line ----------------------------------------------------

function sendingState() {
  if (!status) return "unknown"
  if (status.enabled === false) return "off"
  return text(status.sending) || "ok"
}

function questionLimit() {
  const value = object(status?.limits).question_chars
  return Number.isInteger(value) && value > 0 && value <= 4000 ? value : defaultQuestionChars
}

function turnLimit() {
  const value = object(status?.limits).turns
  return Number.isInteger(value) && value > 0 ? value : defaultTurnLimit
}

function ownDataAllowed() {
  return status?.owner_data === "allowed" && status?.sharing?.stopped !== true
}

function banner(className, lines, actions = []) {
  const node = element("div", "askme-banner " + className)
  for (const line of lines) node.append(line instanceof Node ? line : element("p", "", line))
  if (actions.length) {
    const row = element("div", "actions")
    row.append(...actions)
    node.append(row)
  }
  return node
}

function okButton(notice, at) {
  const button = element("button", "quiet", "OK")
  button.type = "button"
  button.addEventListener("click", () => acknowledge(notice, at, button))
  return button
}

function renderBanners() {
  const container = byId("banners")
  const nodes = []
  const sending = sendingState()
  if (sending === "off") nodes.push(banner("is-off", [texts.off]))
  else if (sending === "no_key") nodes.push(banner("is-off", [texts.noKey]))
  else if (sending === "storage" || storageDown) {
    const reason = text(status?.storage)
    const lines = [texts.storage]
    if (sending === "storage" && Object.hasOwn(storageMessages, reason)) lines.push(storageMessages[reason][0])
    nodes.push(banner("is-off", lines))
  } else if (sending === "research") nodes.push(banner("is-off", [texts.research]))
  else if (sending === "ledger") nodes.push(banner("is-off", [ledgerText]))
  else if (sending !== "ok" && sending !== "unknown") nodes.push(banner("is-off", ["Questions cannot be sent right now. Saved conversations can still be read and deleted."]))

  const notice = object(status?.own_data_on_notice)
  const noticeAt = parseTime(notice.at)
  if (noticeAt) {
    const link = element("a", "", "Open System page")
    link.href = "/system#askme"
    nodes.push(banner("is-note", [fill(texts.ownDataOnNotice, { date: dateFormat.format(noticeAt), time: clockFormat.format(noticeAt) })],
      [okButton("own_data_on", text(notice.at)), link]))
  }
  const key = object(status?.key)
  if (key.changed_since_seen === true) {
    // Never the key's label: the dashboard drops it, and this page would not show it anyway.
    const when = formatTime(key.set_at) || "an unknown date"
    nodes.push(banner("is-note", [fill(texts.keyChanged, { set_at: when })], [okButton("key_changed", text(key.set_at))]))
  }
  if (key.no_limit === true) {
    nodes.push(banner("is-note", [texts.noLimit + (key.source === "shared" ? " " + texts.sharedKey : "")]))
  }
  const spend = object(status?.spend)
  if (spend.alert_last_hour === true) {
    const used = money(spend.last_hour_usd)
    if (used) nodes.push(banner("is-alert", [fill(texts.lastHour, { x: used })]))
  }
  container.replaceChildren(...nodes)
}

function renderSpend() {
  const spend = object(status?.spend)
  const today = money(spend.askme_today_usd)
  const month = money(spend.askme_month_usd)
  let line = today && month
    ? fill(texts.spend, { today, month })
    : "Ask me spend was not reported. No app limit; your OpenRouter key limit applies."
  const remaining = money(object(status?.key).limit_remaining_usd)
  if (remaining && object(status?.key).no_limit !== true) line += " " + fill(texts.keyRemaining, { x: remaining }) + "."
  // One attempt's worst case before a question exists (status turn_worst_case_usd); none when
  // the dashboard has no usable price list.
  const worst = money(status?.turn_worst_case_usd)
  if (worst) line += " " + fill(texts.worstCase, { x: worst })
  setText(byId("spend-line"), line)
}

async function acknowledge(notice, at, button) {
  if (isDisabled(button)) return
  disable(button, true)
  try {
    await request(apiPath + "/acknowledge", jsonOptions("POST", { notice, at }))
  } catch (error) {
    disable(button, false)
    setText(byId("page-error"), generalError(error, "The notice was not cleared. Try again."))
    return
  }
  await refreshStatus()
  announce("Notice cleared.")
  byId("question").focus()
}

async function refreshStatus() {
  try {
    status = await request(apiPath + "/status")
  } catch { /* The last status stays. */ }
  renderBanners()
  renderSettings()
  renderComposer()
}

// ----- Page load -----------------------------------------------------------------------------

async function loadPage(moveFocus) {
  setText(byId("page-status"), "Loading Ask me…")
  setText(byId("page-error"), "")
  byId("page-retry").hidden = true
  try {
    status = await request(apiPath + "/status")
  } catch (error) {
    setText(byId("page-status"), "")
    setText(byId("page-error"), error?.status === 404
      ? "Ask me is not available on this PC yet."
      : generalError(error, "Ask me could not be loaded."))
    byId("page-retry").hidden = error?.status === 404
    if (moveFocus) byId("page-title").focus()
    return
  }
  setText(byId("page-status"), "")
  byId("layout").hidden = false
  byId("question").maxLength = questionLimit()
  setText(byId("question-hint"), "Enter sends; Shift+Enter starts a new line. Up to " + numberFormat.format(questionLimit()) + " characters.")
  renderBanners()
  renderConversation()
  await loadList(true)
  if (moveFocus) byId("page-title").focus()
}

// ----- Conversation list ---------------------------------------------------------------------

function listRow(value) {
  if (!isObject(value) || !idPattern.test(text(value.id))) return null
  return {
    id: text(value.id),
    title: text(value.title),
    own_data: value.own_data === true,
    updated_at: text(value.updated_at) || text(value.created_at),
    revision: Number.isInteger(value.revision) ? value.revision : null,
    readable: value.readable !== false,
  }
}

async function loadList(reset) {
  const more = !reset && nextBefore
  const url = apiPath + "/conversations?limit=" + listPageSize + (more ? "&before=" + encodeURIComponent(nextBefore) : "")
  setText(byId("list-status"), more ? "Loading older conversations…" : "Loading conversations…")
  setText(byId("list-error"), "")
  byId("list-retry").hidden = true
  let data
  try {
    data = await request(url)
  } catch (error) {
    setText(byId("list-status"), "")
    if (reset) conversations = []
    listLoaded = true
    setText(byId("list-error"), generalError(error, "The list could not be loaded."))
    byId("list-retry").hidden = false
    renderList()
    renderBanners()
    renderComposer()
    return
  }
  const rows = list(data.conversations).map(listRow).filter(Boolean)
  if (reset) conversations = rows
  else for (const row of rows) if (!conversations.some((known) => known.id === row.id)) conversations.push(row)
  nextBefore = text(data.next_before)
  listLoaded = true
  setText(byId("list-status"), "")
  renderList()
  renderBanners()
  renderComposer()
}

function renderList() {
  const ul = byId("conversation-list")
  const openId = current?.conversation.id
  ul.replaceChildren(...conversations.map((row) => {
    const li = element("li")
    const button = element("button", "conversation-item")
    button.type = "button"
    button.dataset.id = row.id
    if (row.id === openId) button.setAttribute("aria-current", "true")
    button.append(element("span", "conversation-name", row.readable ? row.title || "New conversation" : "Unreadable conversation"))
    const when = formatTime(row.updated_at)
    if (when) button.append(element("span", "conversation-when", when))
    if (row.own_data) button.append(element("span", "own-marker", "Uses your data"))
    button.addEventListener("click", () => openConversation(row.id, true))
    li.append(button)
    return li
  }))
  byId("list-empty").hidden = !listLoaded || conversations.length > 0 || Boolean(text(byId("list-error").textContent))
  byId("list-more").hidden = !nextBefore
  disable(byId("delete-all"), conversations.length === 0)
}

function setListOpen(open) {
  byId("layout").dataset.list = open ? "open" : "closed"
  byId("list-toggle").setAttribute("aria-expanded", String(open))
}

function upsertRow(conversation) {
  const row = listRow({ ...conversation, readable: true })
  if (!row) return
  const index = conversations.findIndex((known) => known.id === row.id)
  if (index === -1) conversations.unshift(row)
  else conversations[index] = { ...conversations[index], ...row, updated_at: row.updated_at || conversations[index].updated_at }
  renderList()
}

// ----- One conversation ----------------------------------------------------------------------

function normaliseConversation(value, id) {
  const raw = object(value)
  return {
    id: idPattern.test(text(raw.id)) ? text(raw.id) : id,
    revision: Number.isInteger(raw.revision) ? raw.revision : null,
    title: text(raw.title) || "New conversation",
    own_data: raw.own_data === true,
    categories: Array.isArray(raw.categories) ? raw.categories.map(text).filter(Boolean) : [...allCategories],
    include_age_sex: raw.include_age_sex === true,
    preview_each_turn: raw.preview_each_turn !== false,
    created_at: text(raw.created_at),
    updated_at: text(raw.updated_at),
  }
}

const turnStates = new Set(["answered", "partial", "insufficient", "refused", "rejected", "failed", "outcome_unknown", "pending"])
// Whether papers went with a turn (askme/texts.py PAPERS_OUTCOMES). Only "sent" means they did.
const papersOutcomes = new Set(["sent", "below_floor", "relevance_unavailable"])
const papersNotSent = new Set(["below_floor", "relevance_unavailable"])

// The context's withheld or unavailable entries ({kind, category, reason, text, what?, field?}):
// the first source that holds any, objects only.
function contextEntries(...sources) {
  for (const source of sources) {
    const entries = list(source).filter(isObject)
    if (entries.length) return entries
  }
  return []
}

function normaliseTurn(value) {
  if (!isObject(value) || !Number.isInteger(value.ordinal) || value.ordinal < 1) return null
  const state = turnStates.has(value.state) ? value.state : "unknown"
  const withheld = new Set(list(value.withheld).map(text))
  if (value.records === null) withheld.add("records")
  if (value.research === null) withheld.add("research")
  const receipt = object(value.receipt)
  return {
    ordinal: value.ordinal,
    created_at: text(value.created_at),
    state,
    question: typeof value.question === "string" ? value.question : "",
    verdict: text(value.verdict),
    // "sent", "below_floor" or "relevance_unavailable"; "" for older turns and rule refusals.
    papers_outcome: papersOutcomes.has(value.papers_outcome) ? value.papers_outcome : "",
    // What the context withheld or could not read (objects; the turn's own `withheld` lists AI
    // sections by name, so only its objects are context entries). From the receipt, else the turn.
    context_withheld: contextEntries(receipt.withheld, value.withheld),
    context_unavailable: contextEntries(receipt.unavailable, value.unavailable),
    context_dropped: contextEntries(receipt.dropped, value.dropped),
    records: list(value.records).filter((sentence) => text(sentence?.text)),
    research: list(value.research).filter((sentence) => text(sentence?.text)),
    record_refs: list(value.record_refs).filter((item) => isObject(item) && text(item.ref)),
    citations: list(value.citations).filter(isObject),
    papers: list(value.papers).filter(isObject),
    notices: list(value.notices).map(text).filter(Boolean),
    label: text(value.label),
    text: text(value.text),
    failure: text(value.failure),
    refused_by: text(value.refused_by),
    own_data: typeof value.own_data === "boolean" ? value.own_data : Boolean(sentBlock(receipt)),
    withheld,
    receipt,
  }
}

async function openConversation(id, moveFocus) {
  if (!idPattern.test(id)) return
  closePreview()
  closeRename(false)
  const token = ++openToken
  setText(byId("conversation-error"), "")
  byId("conversation-retry").hidden = true
  setText(byId("conversation-status"), "Opening the conversation…")
  let data
  try {
    data = await request(apiPath + "/conversations/" + encodeURIComponent(id))
  } catch (error) {
    if (token !== openToken) return
    setText(byId("conversation-status"), "")
    if (error?.status === 404) {
      conversations = conversations.filter((row) => row.id !== id)
      current = null
      renderList()
      renderConversation()
      setText(byId("conversation-error"), "This conversation is no longer on this PC.")
    } else {
      setText(byId("conversation-error"), generalError(error, "The conversation could not be opened."))
      byId("conversation-retry").hidden = false
      byId("conversation-retry").dataset.id = id
    }
    if (moveFocus) byId("conversation-title").focus()
    return
  }
  if (token !== openToken) return
  setText(byId("conversation-status"), "")
  const conversation = normaliseConversation(data.conversation, id)
  const readable = data.readable !== false && object(data.conversation).readable !== false
  const turns = readable ? list(data.turns).map(normaliseTurn).filter(Boolean).sort((a, b) => a.ordinal - b.ordinal) : []
  current = { conversation, turns, readable }
  if (readable) upsertRow(conversation)
  else renderList()
  if (narrow()) setListOpen(false)
  renderConversation()
  if (moveFocus) byId("conversation-title").focus()
}

// A saved turn changes the conversation on the dashboard (the first one names it), so its
// revision moves on. The turn reply does not carry the conversation, so it is read again and
// only its settings are taken: the turns on screen, the composer and focus stay as they are.
// A failed read changes nothing; a later change is then refused with revision_conflict, which
// reloads the conversation. Nothing is tried again by itself.
function refreshConversation(conversationId) {
  const run = (async () => {
    let data
    try {
      data = await request(apiPath + "/conversations/" + encodeURIComponent(conversationId))
    } catch {
      return
    }
    if (current?.conversation.id !== conversationId || !current.readable) return
    const raw = object(data?.conversation)
    if (data?.readable === false || raw.readable === false) return
    const fresh = normaliseConversation(raw, conversationId)
    const known = current.conversation.revision
    // An older read (one that crossed a newer change) never replaces a newer copy.
    if (fresh.revision === null || (known !== null && fresh.revision < known)) return
    current.conversation = fresh
    upsertRow(fresh)
    renderHeading()
    renderSettings()
    renderComposer()
  })().catch(() => {})
  conversationRefresh = run
  run.finally(() => {
    if (conversationRefresh === run) conversationRefresh = null
  })
  return run
}

// Waits for a refresh still running, so a change sends the revision it brought.
async function settledConversation(conversation) {
  if (conversationRefresh) await conversationRefresh
  return current?.conversation.id === conversation.id ? current.conversation : conversation
}

function startNew() {
  if (busy) {
    announce("Wait for the answer to finish before starting a new conversation.")
    return
  }
  openToken++
  current = null
  closePreview()
  closeRename(false)
  setText(byId("conversation-error"), "")
  setText(byId("conversation-status"), "")
  setText(byId("send-error"), "")
  byId("check-list").replaceChildren()
  byId("question").value = ""
  if (narrow()) setListOpen(false)
  renderList()
  renderConversation()
  announce("New conversation. It is saved when you send the first question.")
  byId("question").focus()
}

// The open conversation, saved first when it is new.
async function ensureConversation() {
  if (current) return current.conversation
  const data = await request(apiPath + "/conversations", jsonOptions("POST", {}))
  if (!idPattern.test(text(data.id))) {
    const error = new Error("Unreadable answer")
    error.unreadable = true
    throw error
  }
  current = { conversation: normaliseConversation(data, text(data.id)), turns: [], readable: true }
  upsertRow({ ...current.conversation, updated_at: new Date().toISOString() })
  renderConversation()
  return current.conversation
}

function createError(error) {
  if (error?.status === 409) return "You have the most saved conversations this PC keeps. Delete some to start a new one."
  return generalError(error, "The conversation could not be started.")
}

function renderHeading() {
  const conversation = current?.conversation
  setText(byId("conversation-title"), conversation ? conversation.title : "New conversation")
  const meta = conversation
    ? [conversation.created_at && "Started " + formatTime(conversation.created_at), current.turns.length ? counted(current.turns.length, "question") : ""].filter(Boolean).join(" · ")
    : "Not saved yet. It is saved when you send the first question."
  setText(byId("conversation-meta"), meta)
}

function renderConversation() {
  const conversation = current?.conversation
  renderHeading()
  byId("conversation-actions").hidden = !conversation
  byId("unreadable").hidden = !current || current.readable
  renderSettings()
  renderTurns()
  renderComposer()
}

// ----- Settings of the open conversation -----------------------------------------------------

function renderSettings() {
  const conversation = current?.conversation
  const settings = byId("settings")
  settings.hidden = Boolean(current && !current.readable) || !status
  if (settings.hidden) return
  const on = conversation?.own_data === true
  const allowed = ownDataAllowed()
  const switchButton = byId("own-data")
  switchButton.setAttribute("aria-pressed", String(on))
  setText(byId("own-data-state"), on ? "On" : "Off")
  disable(switchButton, saving || busy || (!on && !allowed))
  const stopped = status?.owner_data === "sharing_stopped" || status?.sharing?.stopped === true
  let note = ""
  if (stopped) note = texts.sharingStopped + (status?.sharing?.saved === false ? " " + texts.stopNotSaved : "")
  else if (status?.owner_data !== "allowed") note = texts.ownDataOffGlobal + "."
  else if (on) note = texts.ownDataOnNote
  else note = texts.ownDataOffNote
  setText(byId("own-data-note"), note)
  byId("owner-data-actions").hidden = !stopped && status?.owner_data === "allowed"
  byId("resume-sharing").hidden = !stopped
  byId("allow-owner-data").hidden = stopped || status?.owner_data === "allowed"

  const fieldset = byId("categories")
  fieldset.hidden = !on
  const ticks = byId("category-ticks")
  const chosen = new Set(conversation?.categories ?? allCategories)
  if (!ticks.childElementCount) {
    for (const [code, label] of categoryWords) {
      const row = element("label", "tick")
      const box = element("input")
      box.type = "checkbox"
      box.value = code
      box.addEventListener("change", changeCategories)
      row.append(box, " " + label)
      ticks.append(row)
    }
  }
  // While a change is being saved the ticks keep what the owner chose; the saved values follow.
  for (const box of ticks.querySelectorAll("input")) {
    if (!saving) box.checked = chosen.has(box.value)
  }
  byId("age-sex-row").hidden = !on
  if (!saving) byId("age-sex").checked = conversation?.include_age_sex === true
  if (!saving) byId("preview-each").checked = conversation ? conversation.preview_each_turn : true
  const index = object(status?.index)
  const noText = count(index.documents_no_text)
  byId("index-note").hidden = !on || !noText
  if (on && noText) setText(byId("index-note"), counted(noText, "document") + " cannot be searched.")
}

async function patchConversation(changes, done) {
  if (saving || busy) return false
  saving = true
  setText(byId("settings-error"), "")
  renderSettings()
  let conversation
  try {
    conversation = await settledConversation(await ensureConversation())
  } catch (error) {
    saving = false
    setText(byId("settings-error"), createError(error))
    renderSettings()
    return false
  }
  let data
  try {
    data = await request(apiPath + "/conversations/" + encodeURIComponent(conversation.id),
      jsonOptions("PATCH", { revision: conversation.revision, ...changes }))
  } catch (error) {
    saving = false
    if (error?.status === 409 && error.code === "consent_required") {
      setText(byId("settings-error"), "Nothing was changed. " + consentOutdated)
    } else if (error?.status === 409) {
      setText(byId("settings-error"), error.code === "conversation_unreadable"
        ? "Nothing was changed. " + codeMessage(error.code)
        : "This conversation was changed in another window, so it has been reloaded. Try again.")
      await openConversation(conversation.id, false)
    } else if (error?.status === 403) {
      setText(byId("settings-error"), "Nothing was changed. " + (error.code === "sharing_stopped" ? texts.sharingStopped : texts.ownDataOffGlobal + "."))
      await refreshStatus()
    } else {
      setText(byId("settings-error"), generalError(error, "Nothing was changed."))
    }
    renderSettings()
    return false
  }
  saving = false
  const updated = normaliseConversation(isObject(data.conversation) ? data.conversation : data, conversation.id)
  // A reply without a revision keeps the page's own copy of the change.
  current.conversation = updated.revision === null ? { ...conversation, ...changes, revision: conversation.revision } : updated
  delete current.conversation.consent
  delete current.conversation.consent_version
  upsertRow(current.conversation)
  renderConversation()
  setText(byId("settings-status"), done)
  return true
}

function toggleOwnData() {
  const button = byId("own-data")
  if (isDisabled(button)) return
  if (current?.conversation.own_data) {
    patchConversation({ own_data: false }, "Use my health data is off for this conversation.")
    return
  }
  const categories = consentCategories(current?.conversation.categories)
  openDialog({
    title: "Use your health data in this conversation?",
    body: [fill(texts.ownDataConsent, { categories })],
    confirm: "Turn on",
    action: async () => {
      const version = consentVersion()
      if (!version) throw new Error("Nothing was changed. " + consentOutdated)
      const ok = await patchConversation({ own_data: true, consent: true, consent_version: version }, "Use my health data is on for this conversation.")
      if (!ok) throw new Error(byId("settings-error").textContent || "Nothing was changed.")
      return byId("own-data")
    },
  })
}

function changeCategories(event) {
  if (saving || busy) {
    event.target.checked = !event.target.checked
    return
  }
  const chosen = [...byId("category-ticks").querySelectorAll("input")].filter((box) => box.checked).map((box) => box.value)
  if (!chosen.length) {
    event.target.checked = true
    setText(byId("categories-error"), "Keep at least one ticked, or turn off Use my health data.")
    return
  }
  setText(byId("categories-error"), "")
  const done = "Data this conversation may use: " + categoryNames(chosen) + "."
  const before = new Set(current?.conversation.categories ?? allCategories)
  const added = chosen.filter((code) => !before.has(code))
  // A category added while own data is on is sent only after the consent text is read again.
  if (current?.conversation.own_data && added.length) {
    openDialog({
      title: "Use more of your health data in this conversation?",
      body: ["Added: " + consentCategories(added) + ".", fill(texts.ownDataConsent, { categories: consentCategories(chosen) })],
      confirm: "Use the added data",
      cancel: () => renderSettings(),
      action: async () => {
        const version = consentVersion()
        if (!version) throw new Error("Nothing was changed. " + consentOutdated)
        const ok = await patchConversation({ categories: chosen, consent: true, consent_version: version }, done)
        if (!ok) throw new Error(byId("settings-error").textContent || "Nothing was changed.")
        return event.target.isConnected ? event.target : byId("own-data")
      },
    })
    return
  }
  patchConversation({ categories: chosen }, done)
}

// ----- Rename and delete ---------------------------------------------------------------------

function openRename() {
  if (!current || saving) return
  byId("rename-form").hidden = false
  byId("conversation-actions").hidden = true
  byId("rename-input").value = current.conversation.title
  setText(byId("rename-error"), "")
  byId("rename-input").removeAttribute("aria-invalid")
  byId("rename-input").focus()
}

function closeRename(moveFocus) {
  byId("rename-form").hidden = true
  byId("conversation-actions").hidden = !current
  if (moveFocus) byId("rename").focus()
}

async function saveRename(event) {
  event.preventDefault()
  const title = byId("rename-input").value.trim()
  if (!title || title.length > 120) {
    setText(byId("rename-error"), "Give the conversation a name of 1 to 120 characters.")
    byId("rename-input").setAttribute("aria-invalid", "true")
    byId("rename-input").focus()
    return
  }
  const ok = await patchConversation({ title }, "Conversation renamed.")
  if (!ok) {
    setText(byId("rename-error"), byId("settings-error").textContent)
    return
  }
  closeRename(false)
  byId("conversation-title").focus()
}

function askDelete() {
  if (!current || busy) return
  const opened = current.conversation
  const { id } = opened
  openDialog({
    title: "Delete this conversation?",
    body: [texts.deleteDialog],
    confirm: "Delete",
    danger: true,
    action: async () => {
      // The revision at the moment of deleting, after any read a finished turn started.
      const { revision } = await settledConversation(opened)
      try {
        await request(apiPath + "/conversations/" + encodeURIComponent(id) + "?revision=" + encodeURIComponent(String(revision ?? "")), { method: "DELETE" })
      } catch (error) {
        if (error?.status === 409) {
          await openConversation(id, false)
          throw new Error("This conversation was changed in another window, so it has been reloaded. Check it, then delete it again.")
        }
        throw new Error(generalError(error, "Nothing was deleted."))
      }
      conversations = conversations.filter((row) => row.id !== id)
      current = null
      renderList()
      renderConversation()
      announce("Conversation deleted.")
      return byId("conversation-title")
    },
  })
}

function askDeleteAll() {
  if (isDisabled(byId("delete-all")) || busy) return
  openDialog({
    title: "Delete all conversations?",
    body: [texts.deleteDialog],
    confirm: "Delete all",
    danger: true,
    action: async () => {
      let data
      try {
        data = await request(apiPath + "/conversations", jsonOptions("DELETE", { confirm: "delete all conversations" }))
      } catch (error) {
        throw new Error(generalError(error, "Nothing was deleted."))
      }
      const deleted = count(data.deleted)
      conversations = []
      nextBefore = ""
      current = null
      renderList()
      renderConversation()
      announce(deleted === null ? "All conversations deleted." : "Deleted " + counted(deleted, "conversation") + ".")
      return byId("conversation-title")
    },
  })
}

// ----- Global switch and sharing -------------------------------------------------------------

// The words POST /v1/askme/resume-sharing requires (routes.py RESUME_CONFIRMATION).
const resumeWords = "resume sharing"

function askAllowOwnData() {
  openGlobalConsent()
}

// The global consent dialog. `lead`: a line said before the consent text (a consent of an older
// text version, 403 consent_outdated "global"); `returnTo` "question" puts focus back in the
// question box after agreeing, so the owner can send again.
function openGlobalConsent({ lead = "", returnTo = "own-data" } = {}) {
  const consent = fill(texts.ownDataConsent, { categories: consentCategories(allCategories) })
  openDialog({
    title: texts.globalTitle,
    body: [lead, texts.globalBody, consent].filter(Boolean),
    confirm: "Allow",
    action: async () => {
      const version = consentVersion()
      if (!version) throw new Error("Nothing was changed. " + consentOutdated)
      try {
        // The switches' own revision from the status (switches.revision), or read just before the
        // change when the status has none (ASK_ME.md 8.1). An unreadable switch file has none.
        let revision = object(status?.switches).revision
        if (!Number.isInteger(revision)) revision = (await request(apiPath + "/switches")).revision
        if (!Number.isInteger(revision)) throw Object.assign(new Error("No revision"), { status: 503, code: "switches_unavailable" })
        await request(apiPath + "/switches", jsonOptions("PUT", {
          revision,
          owner_data_enabled: true,
          consent: true,
          consent_version: version,
        }))
      } catch (error) {
        if (error?.status === 409 && error.code === "consent_required") throw new Error("Nothing was changed. " + consentOutdated)
        if (error?.status === 409) {
          await refreshStatus()
          throw new Error("Nothing was changed. The setting was changed elsewhere; read the text above and press Allow again.")
        }
        const message = generalError(error, "Nothing was changed.")
        throw new Error(codeMessage(error?.code) ? "Nothing was changed. " + message : message)
      }
      await refreshStatus()
      announce("Ask me may now use your health data in conversations where you turn it on.")
      return byId(returnTo)
    },
  })
}

// ASKME-13-FIX M2: this conversation's consent is of an older text version. Agreeing again is
// the PATCH {revision, own_data: true, consent, consent_version} with the current revision; it
// is accepted while own data is already on, and turns it on if it was turned off meanwhile.
function askConversationConsent() {
  const categories = consentCategories(current?.conversation.categories)
  openDialog({
    title: "Use your health data in this conversation?",
    body: [codeMessage("consent_outdated"), fill(texts.ownDataConsent, { categories })],
    confirm: "Agree",
    action: async () => {
      const version = consentVersion()
      if (!version) throw new Error("Nothing was changed. " + consentOutdated)
      const ok = await patchConversation({ own_data: true, consent: true, consent_version: version }, "Use my health data is on for this conversation.")
      if (!ok) throw new Error(byId("settings-error").textContent || "Nothing was changed.")
      return byId("question")
    },
  })
}

// RESUME_SHARING_DIALOG (askme/texts.py), behind a typed confirmation: the owner types the
// words the route asks for, and only then is {"confirm": "resume sharing"} sent.
function askResumeSharing() {
  openDialog({
    title: texts.resumeTitle,
    body: [texts.resumeBody],
    confirm: "Resume sharing",
    typed: { label: texts.resumeTyped, words: resumeWords },
    action: async () => {
      try {
        await request(apiPath + "/resume-sharing", jsonOptions("POST", { confirm: resumeWords }))
      } catch (error) {
        const message = error?.code === "latch_unavailable" ? "This PC could not save the change. Try again." : generalError(error, "Try again.")
        await refreshStatus()
        throw new Error("Sharing is still stopped. " + message)
      }
      await refreshStatus()
      announce("Sharing resumed.")
      return byId("own-data")
    },
  })
}

// ----- Dialog --------------------------------------------------------------------------------

function openDialog({ title, body, confirm, danger = false, action, cancel = null, typed = null }) {
  const dialog = byId("dialog")
  dialogReturn = document.activeElement
  dialogAction = action
  dialogCancel = cancel
  dialogTyped = typed
  setText(byId("dialog-title"), title)
  byId("dialog-body").replaceChildren(...body.map((line) => element("p", "", line)))
  // An optional typed confirmation: the action runs only when the words match.
  const input = byId("dialog-typed")
  byId("dialog-typed-field").hidden = !typed
  setText(byId("dialog-typed-label"), typed ? typed.label : "")
  setText(byId("dialog-typed-error"), "")
  input.value = ""
  input.removeAttribute("aria-invalid")
  const button = byId("dialog-confirm")
  setText(button, confirm)
  button.className = danger ? "danger" : "primary"
  button.removeAttribute("aria-busy")
  setText(byId("dialog-error"), "")
  if (!dialog.open) dialog.showModal()
  byId("dialog-title").focus()
}

// Typed words compared without case and extra spaces.
function typedMatches(value, words) {
  return value.trim().replace(/\s+/g, " ").toLowerCase() === words
}

async function confirmDialog() {
  if (dialogBusy || !dialogAction) return
  if (dialogTyped) {
    const input = byId("dialog-typed")
    if (!typedMatches(input.value, dialogTyped.words)) {
      setText(byId("dialog-typed-error"), "Type \"" + dialogTyped.words + "\" to confirm. Nothing was changed.")
      input.setAttribute("aria-invalid", "true")
      input.focus()
      return
    }
    setText(byId("dialog-typed-error"), "")
    input.removeAttribute("aria-invalid")
  }
  dialogBusy = true
  const button = byId("dialog-confirm")
  button.setAttribute("aria-busy", "true")
  setText(byId("dialog-error"), "")
  let target = null
  try {
    target = await dialogAction()
  } catch (error) {
    dialogBusy = false
    button.removeAttribute("aria-busy")
    setText(byId("dialog-error"), error?.message || "Something went wrong. Try again.")
    return
  }
  dialogBusy = false
  button.removeAttribute("aria-busy")
  closeDialog(target)
}

// Cancel or Escape: the dialog's own clean-up runs after focus is back.
function cancelDialog() {
  const after = dialogCancel
  closeDialog(null)
  after?.()
}

function closeDialog(target) {
  const dialog = byId("dialog")
  dialogAction = null
  dialogCancel = null
  dialogTyped = null
  byId("dialog-typed").value = ""
  const back = target ?? dialogReturn
  dialogReturn = null
  if (dialog.open) dialog.close()
  if (back?.isConnected) back.focus()
}

// ----- Composer and sending ------------------------------------------------------------------

function previewApplies() {
  return current?.conversation.own_data === true && current.conversation.preview_each_turn === true
}

// Why Send cannot be used now, or "".
function sendBlock() {
  const sending = sendingState()
  if (sending === "unknown") return "Sending is off until Ask me's status loads."
  if (sending === "off") return "Sending is off: Ask me is switched off on this PC."
  if (sending === "no_key") return "Sending is off: " + texts.noKey
  if (sending === "storage" || storageDown) return "Sending is off: your saved conversations cannot be read right now."
  if (sending === "research") return "Sending is off: the research library is unavailable."
  if (sending !== "ok") return "Sending is off right now."
  if (current && !current.readable) return "This conversation could not be read on this PC, so it cannot continue. Start a new conversation."
  if (current && current.turns.length >= turnLimit()) return "This conversation has reached its limit of " + counted(turnLimit(), "question") + ". Start a new conversation to ask more."
  if (current?.conversation.own_data && !ownDataAllowed()) {
    return status?.owner_data === "sharing_stopped" || status?.sharing?.stopped === true
      ? "This conversation has Use my health data turned on, but sharing is stopped on this PC. Resume sharing, or turn Use my health data off for this conversation, to send a question."
      : "This conversation has Use my health data turned on, but using your health data is switched off on this PC. Turn Use my health data off for this conversation to send a question without it."
  }
  return pauseText
}

function renderComposer() {
  const conversation = current?.conversation
  const on = conversation?.own_data === true
  byId("own-data-banner").hidden = !on
  if (on) setText(byId("own-data-banner-text"), fill(texts.ownDataBanner, { categories: categoryNames(conversation.categories) }))
  byId("earlier-sent-note").hidden = on || !current?.turns.some((turn) => turn.own_data)
  const send = byId("send")
  setText(send, previewApplies() ? "Check what will be sent" : "Send")
  const blocked = sendBlock()
  setText(byId("send-block"), blocked)
  disable(send, Boolean(blocked) || busy || saving)
  byId("composer").hidden = Boolean(current && !current.readable)
  for (const id of ["preview-send", "preview-without"]) disable(byId(id), Boolean(blocked) || busy)
  renderSpend()
}

function questionText() {
  return byId("question").value.trim()
}

function onSend() {
  if (busy) return
  if (isDisabled(byId("send"))) {
    byId("question").focus()
    return
  }
  const q = questionText()
  if (!q) {
    setText(byId("question-error"), "Type a question first.")
    byId("question").setAttribute("aria-invalid", "true")
    byId("question").focus()
    return
  }
  setText(byId("send-error"), "")
  byId("send-reload").hidden = true
  byId("check-list").replaceChildren()
  if (previewApplies()) prepare(q)
  else sendTurn(q, {})
}

function setBusy(value, ownData) {
  busy = value
  const send = byId("send")
  if (value) send.setAttribute("aria-busy", "true")
  else send.removeAttribute("aria-busy")
  for (const timer of progressTimers) window.clearTimeout(timer)
  progressTimers = []
  byId("progress-note").hidden = !value
  if (value) {
    for (const [delay, words, needsOwnData] of progressSteps) {
      if (needsOwnData && !ownData) continue
      progressTimers.push(window.setTimeout(() => setText(byId("send-status"), words + "…"), delay))
    }
  }
  renderSettings()
  renderComposer()
}

async function prepare(q) {
  const conversation = current.conversation
  busy = true
  renderComposer()
  setText(byId("send-status"), "Checking the question and finding your records…")
  let data
  try {
    data = await request(apiPath + "/conversations/" + encodeURIComponent(conversation.id) + "/prepare", jsonOptions("POST", { q }), prepareTimeout)
  } catch (error) {
    busy = false
    setText(byId("send-status"), "")
    renderComposer()
    // A check saves and sends nothing, so a slow one is simply tried again.
    if (isTimeout(error)) {
      setText(byId("send-error"), "Nothing was sent. The check on this PC took too long. Try again.")
      byId("question").focus()
      return
    }
    sendFailed(error, q, conversation.id)
    return
  }
  busy = false
  setText(byId("send-status"), "")
  preview = { q, data }
  renderPreview()
  renderComposer()
  byId("preview-title").focus()
}

function refusalText(refusal, notices) {
  const code = isObject(refusal) ? text(refusal.code) || text(refusal.verdict) : text(refusal)
  const given = isObject(refusal) ? text(refusal.text) : ""
  // A local no-answer (no paper to send, own data off): the dashboard's own text, which already
  // begins "Nothing was sent.", word for word.
  if (code === "no_papers") return given || "Not answered. This question was not sent."
  let words = given
  if (/diagnosis/.test(code)) words = texts.diagnosis
  else if (/decision/.test(code)) words = texts.decision
  else if (/personal/.test(code)) words = texts.offPersonal
  if (list(notices).includes("off_range") && words !== texts.offRange) words = [words, texts.offRange].filter(Boolean).join(" ")
  return words || "Not answered. This question was not sent."
}

function textList(items, className = "plain-list") {
  const ul = element("ul", className)
  for (const item of items) ul.append(element("li", "", item))
  return ul
}

// One line per context entry: what it was, then the dashboard's sentence for it (its `text`),
// else its reason code.
function contextNoteLines(items) {
  return list(items).filter(isObject).map((item) => {
    const what = [text(item.what) || text(item.category) && categoryWord(text(item.category)), text(item.field)].filter(Boolean).join(" ")
    const reason = text(item.text) || text(item.reason)
    return [what, reason].filter(Boolean).join(": ")
  }).filter(Boolean)
}

// Under a local no-answer (refusal code no_papers): what this PC withheld, could not read or left
// out for size while it looked for records. Null when there is none, so nothing extra is shown.
function contextNotesNode(withheld, unavailable, dropped) {
  const held = contextNoteLines(withheld)
  const unread = contextNoteLines(unavailable)
  const left = contextNoteLines(dropped)
  if (!held.length && !unread.length && !left.length) return null
  const dl = element("dl", "facts")
  if (held.length) addFact(dl, "Withheld on this PC", textList(held))
  if (unread.length) addFact(dl, "Not read on this PC", textList(unread))
  if (left.length) addFact(dl, "Left out for size", textList(left))
  return dl
}

// One line per withheld entry: what it was, then the dashboard's sentence for it (its `text`),
// else its reason code. A string entry (an AI section name) is shown as it is.
function withheldLines(items) {
  return list(items).map((item) => {
    if (typeof item === "string") return text(item)
    const what = [text(item?.ref), text(item?.what) || text(item?.item) || text(item?.label) || text(item?.category) && categoryWord(text(item.category)), text(item?.field)].filter(Boolean).join(" ")
    const reason = text(item?.text) || text(item?.reason)
    return [what, reason].filter(Boolean).join(": ")
  }).filter(Boolean)
}

// "Not read on this PC" and "Left out for size" rows, each only when it has entries.
function addContextFacts(dl, unavailable, dropped) {
  const unread = contextNoteLines(unavailable)
  if (unread.length) addFact(dl, "Not read on this PC", textList(unread))
  const left = contextNoteLines(dropped)
  if (left.length) addFact(dl, "Left out for size", textList(left))
}

function countLines(counts, categories) {
  const known = object(counts)
  const codes = Object.keys(known).length ? Object.keys(known) : list(categories).map(text).filter(Boolean)
  return codes.map((code) => {
    const n = count(known[code])
    return categoryWord(code) + (n === null ? "" : ": " + counted(n, "item"))
  })
}

// The exact block a turn sent. The dashboard seals "none" when no records were sent (ASK_ME.md 4.3).
function sentBlock(receipt) {
  const block = typeof receipt.block === "string" ? receipt.block : ""
  return block.trim() === "none" ? "" : block
}

// Whether nothing left this PC for a turn. A refusal by this PC's rules sends nothing and is saved
// with receipt.sent false; a refusal by the model (refused_by "model") was sent, and its receipt
// says so. A refused turn counts as sent only when its receipt says sent.
function nothingSent(turn) {
  return turn.receipt.sent === false || (turn.state === "refused" && turn.receipt.sent !== true)
}

function modelRefused(turn) {
  return turn.state === "refused" && !nothingSent(turn)
}

// A turn a check on this PC stopped after something may have left it (a retry blocked after an
// earlier attempt). Only a receipt that says sent names the earlier attempt; one that cannot tell
// says the question may have reached OpenRouter. `composer`: said under the question box, below
// the conversation, rather than in the turn above its receipt.
function blockedWords(turn, composer = false) {
  if (turn.receipt.sent !== true) return texts.blockedBeforeSend + " " + texts.mayHaveReached
  return composer ? texts.blockedRepeatAbove : texts.blockedRepeat
}

// A turn whose send was ended by a stop of sharing (failure "sharing_stopped"). Only a receipt
// that says nothing was sent is described as nothing sent; otherwise the receipt lists what went.
function stoppedWords(turn, composer = false) {
  if (nothingSent(turn)) return texts.sharingStoppedBefore
  return composer ? texts.sharingStoppedMidAbove : texts.sharingStoppedMid
}

// Whether a turn sent records: "sent", "none" or "unknown". A receipt without its block or counts
// may still hide a send, so it is never read as "none".
function recordsSentState(turn) {
  const receipt = turn.receipt
  if (!turn.own_data || nothingSent(turn)) return "none"
  const counts = Object.values(object(receipt.counts)).map(count).filter((n) => n !== null)
  if (sentBlock(receipt) || turn.record_refs.length || counts.some((n) => n > 0)) return "sent"
  return text(receipt.block) === "none" || counts.length ? "none" : "unknown"
}

// The text of an insufficient verdict, as askme/answer.py insufficient_text: own data off, own
// data on with no records sent, records sent without any paper (papers_outcome "below_floor" or
// "relevance_unavailable"; also when the receipt cannot tell whether records went), or records
// sent with papers. A turn whose receipt cannot tell is not described as having sent nothing;
// one without papers_outcome (older) keeps the text it had.
function insufficientWords(turn) {
  if (!turn.own_data) return texts.abstain
  const records = recordsSentState(turn)
  if (records === "none") return texts.insufficientNoRecords
  if (records !== "none" && papersNotSent.has(turn.papers_outcome)) return texts.insufficientOwnNoPapers
  return texts.insufficientRecords
}

function renderPreview() {
  const section = byId("preview")
  const body = byId("preview-body")
  const data = object(preview?.data)
  section.hidden = !preview
  if (!preview) return
  const refused = data.outcome === "refuse"
  setText(byId("preview-title"), refused ? "Not sent" : "This will be sent to OpenRouter")
  byId("preview-send").hidden = refused
  byId("preview-without").hidden = refused
  setText(byId("preview-cancel"), refused ? "Edit the question" : "Cancel")
  const nodes = []
  if (refused) {
    nodes.push(element("p", "refusal", refusalText(data.refusal, data.notices)))
    if (text(object(data.refusal).code) === "no_papers") {
      // The fields of a normal preview, at the top level, in the refusal or in a preview object.
      const refusal = object(data.refusal)
      const shown = object(data.preview)
      const notes = contextNotesNode(contextEntries(data.withheld, refusal.withheld, shown.withheld),
        contextEntries(data.unavailable, refusal.unavailable, shown.unavailable),
        contextEntries(data.dropped, refusal.dropped, shown.dropped))
      if (notes) nodes.push(notes)
    }
    body.replaceChildren(...nodes)
    return
  }
  const shown = object(data.preview)
  const dl = element("dl", "facts")
  const question = element("span")
  question.append(element("span", "preview-question", typeof shown.question === "string" ? shown.question : preview.q))
  const chars = count(shown.question_chars)
  if (chars !== null) question.append(element("span", "hint", " (" + counted(chars, "character") + ")"))
  addFact(dl, "Your question", question)
  const block = typeof shown.block === "string" ? shown.block : ""
  const lines = countLines(shown.counts, shown.categories)
  // No records matched: when some parts were not read, the sentence says only the rest was checked.
  const noRecords = contextNoteLines(shown.unavailable).length ? texts.noRecordsPreviewUnread : texts.noRecordsPreview
  addFact(dl, "Your health data", block && lines.length ? textList(lines) : element("span", "", noRecords))
  const withheld = withheldLines(shown.withheld)
  addFact(dl, "Withheld on this PC", withheld.length ? textList(withheld) : element("span", "", "Nothing"))
  addContextFacts(dl, shown.unavailable, shown.dropped)
  addFact(dl, "Earlier questions and answers", earlierNode(shown))
  const papers = list(shown.papers)
  const paperCount = count(shown.papers) ?? papers.length
  if (paperCount) {
    const titles = papers.map((paper) => typeof paper === "string" ? text(paper) : text(paper?.title)).filter(Boolean)
    if (titles.length) {
      const details = element("details", "collapsed-list")
      details.append(element("summary", "", counted(paperCount, "public paper") + " found on this PC"), textList(titles))
      addFact(dl, "Public papers", details)
    } else {
      addFact(dl, "Public papers", counted(paperCount, "public paper") + " found on this PC")
    }
  } else {
    addFact(dl, "Public papers", "None found on this PC")
  }
  const worst = money(data.turn_worst_case_usd)
  addFact(dl, "Most it can cost", worst ? "Up to " + worst + " for each attempt, up to 3 attempts" : "")
  addFact(dl, "Sent to", "OpenRouter (openrouter.ai), then a model provider with a zero-data-retention policy")
  nodes.push(dl)
  for (const notice of noticeLines(list(data.notices))) nodes.push(element("p", "notice-line", notice))
  nodes.push(element("h4", "", "Exact records text"))
  if (block) nodes.push(element("pre", "exact-block", block))
  else nodes.push(element("p", "", "No records will be sent."))
  body.replaceChildren(...nodes)
}

// The earlier turns exactly as they will be sent, collapsed (ASK_ME.md 4.3).
function earlierNode(shown) {
  const earlier = list(shown.earlier).filter(isObject)
  const n = earlier.length || count(shown.history_turns) || 0
  if (!n) return element("span", "", "None")
  if (!earlier.length) return element("span", "", counted(n, "earlier question") + " from this conversation, with its answer sentences")
  const details = element("details", "collapsed-list")
  details.append(element("summary", "", counted(n, "earlier question") + " from this conversation"))
  const ol = element("ol", "earlier-list")
  for (const turn of earlier) {
    const li = element("li")
    li.append(element("p", "earlier-q", typeof turn.question === "string" ? turn.question : text(turn.q)))
    const sentences = list(turn.sentences).map((sentence) => typeof sentence === "string" ? sentence : text(sentence?.text)).filter(Boolean)
    if (sentences.length) li.append(textList(sentences, "earlier-sentences"))
    ol.append(li)
  }
  details.append(ol)
  return details
}

function closePreview() {
  preview = null
  byId("preview").hidden = true
  byId("preview-body").replaceChildren()
}

async function sendTurn(q, extra) {
  let conversation
  setText(byId("send-error"), "")
  try {
    conversation = await ensureConversation()
  } catch (error) {
    setText(byId("send-error"), createError(error))
    return
  }
  const ownData = conversation.own_data === true && extra.own_data !== false
  setBusy(true, ownData)
  let data
  try {
    data = await request(apiPath + "/conversations/" + encodeURIComponent(conversation.id) + "/turns",
      jsonOptions("POST", { q, ...extra }), turnTimeout)
  } catch (error) {
    setBusy(false)
    setText(byId("send-status"), "")
    sendFailed(error, q, conversation.id)
    // A failure the dashboard answered may still have saved the turn (and so moved the revision on).
    if (error?.status && error.status !== 404) refreshConversation(conversation.id)
    return
  }
  setBusy(false)
  const turn = normaliseTurn(isObject(data.turn) ? data.turn : data)
  if (!turn) {
    closePreview()
    setText(byId("send-status"), "")
    setText(byId("send-error"), "The dashboard sent an answer this page could not read. " + texts.mayHaveReached)
    await openConversation(conversation.id, false)
    return
  }
  showTurn(conversation.id, turn, data.spend)
  // The saved turn moved the conversation's revision on: take it before the next change.
  refreshConversation(conversation.id)
  const lead = "Question " + turn.ordinal + " finished: " + turnHeading(turn) + "."
  setText(byId("send-status"), turn.state === "failed" && turn.failure === "key_limit" ? texts.keyRefusedLast : lead)
  announce(lead)
  byId("question").focus()
  // The first question names the conversation on the server.
  if (turn.ordinal === 1) loadList(true)
  refreshStatus()
}

// A saved turn into the open conversation: from a finished send, or from a failure the dashboard
// saved first (the key limit, provider errors and its own timeout carry the turn in the body).
function showTurn(conversationId, turn, spend) {
  if (isObject(spend) && status) status.spend = { ...object(status.spend), ...spend }
  closePreview()
  byId("question").value = ""
  if (current?.conversation.id !== conversationId) return
  if (current.turns.some((known) => known.ordinal === turn.ordinal)) return
  current.turns.push(turn)
  byId("turn-empty").hidden = true
  byId("turn-log").append(turnNode(turn))
  renderComposer()
  renderSettings()
}

function presendLines(body) {
  const lines = []
  for (const check of list(body?.checks)) {
    const message = text(check?.message) || (text(check?.code) === "other-person" ? texts.otherPerson : "")
    if (message && !lines.includes(message)) lines.push(message)
  }
  return lines.length ? lines : ["The check on this PC found something that cannot be sent."]
}

// Codes after which the open conversation is read again.
const reloadCodes = new Set(["revision_conflict", "conversation_changed", "conversation_unreadable", "turn_in_progress", "consent_outdated"])

// What went wrong with a send or a preview, said where it happened. Error bodies are
// {"askme": code, ...}; a failure the dashboard saved also carries {turn, spend}.
function sendFailed(error, q, conversationId = current?.conversation.id) {
  const httpStatus = error?.status
  const code = text(error?.code)
  const body = object(error?.body)
  const say = (message) => setText(byId("send-error"), message)
  const focusQuestion = () => byId("question").focus()
  const reload = () => {
    if (conversationId && current?.conversation.id === conversationId) openConversation(conversationId, false)
  }
  byId("send-reload").hidden = true
  const saved = isObject(body.turn) ? normaliseTurn(body.turn) : null
  if (saved) {
    showTurn(conversationId, saved, body.spend)
    if (saved.ordinal === 1) loadList(true)
    refreshStatus()
  }
  // A saved turn says itself what was sent; otherwise nothing was.
  const before = saved ? "" : "Nothing was sent. "
  if (code === "presend_blocked") {
    byId("check-list").replaceChildren(...presendLines(body).map((line) => element("li", "", line)))
    say("Nothing was sent. Edit the question and ask again.")
    byId("question").setAttribute("aria-invalid", "true")
    focusQuestion()
    return
  }
  if (code === "askme_velocity") {
    const seconds = pauseSeconds(count(body.retry_after) ?? error.retryAfter)
    startPause(seconds)
    setText(byId("send-status"), pauseText)
    focusQuestion()
    // The limits may have been changed on the System page: the words follow the fresh status.
    refreshStatus().then(() => {
      if (!pauseText) return
      pauseText = velocityText(seconds)
      renderComposer()
      setText(byId("send-status"), pauseText)
    })
    return
  }
  if (code === "key_limit" || (httpStatus === 402 && !code)) {
    setText(byId("send-status"), texts.keyRefusedLast)
    if (!saved) reload()
    renderComposer()
    focusQuestion()
    return
  }
  if (code === "preview_changed" || code === "preview_required") {
    say(code === "preview_changed"
      ? "Nothing was sent. Something changed after the check, so it has been checked again. Read what will be sent, then send."
      : "Nothing was sent. Check what will be sent first.")
    prepare(q)
    return
  }
  // The dashboard's own time limit (504 "timeout" without a turn) or this page's: the turn keeps
  // running there and is saved, so the page offers to read the conversation again.
  if (code === "timeout" || httpStatus === 504 || isTimeout(error)) {
    if (saved) say("OpenRouter did not answer in time. " + texts.mayHaveReached)
    else {
      say(texts.stillRunning)
      byId("send-reload").hidden = !conversationId
    }
    renderComposer()
    focusQuestion()
    return
  }
  // ASKME-13-FIX M2: the consent this send needs is of an older text version, either the global
  // one ("global") or this conversation's ("conversation"). Nothing was sent; the owner reads the
  // current text and agrees again, then sends again. Nothing is sent again by itself.
  if (code === "consent_outdated") {
    say(before + codeMessage(code))
    refreshStatus()
    const which = text(body.consent)
    if (which === "global") openGlobalConsent({ lead: codeMessage(code), returnTo: "question" })
    else if (which === "conversation" && conversationId && current?.conversation.id === conversationId) askConversationConsent()
    else focusQuestion()
    renderComposer()
    return
  }
  // A stop of sharing that landed during the send: the saved turn's receipt says what went.
  if (code === "sharing_stopped" && saved) {
    say(stoppedWords(saved, true))
    refreshStatus()
    renderComposer()
    focusQuestion()
    return
  }
  const message = codeMessage(code)
  if (error?.storage) {
    storageDown = true
    renderBanners()
    say(texts.storage)
  } else if (httpStatus === 503 && Object.hasOwn(body, "research")) say(before + texts.research)
  else if (code === "identifier_after_build" || code === "payload_changed") {
    say(!saved || nothingSent(saved) ? "Nothing was sent. " + texts.blockedBeforeSend : blockedWords(saved, true))
  } else if (httpStatus === 502 || code === "unavailable") {
    say("OpenRouter could not complete the answer. " + texts.mayHaveReached)
    if (!saved) reload()
  } else if (code === "turn_limit") {
    say(before + "This conversation has reached its limit of " + counted(turnLimit(), "question") + ". Start a new conversation to ask more.")
  } else if (message) {
    say(message.includes("Nothing was sent.") ? message : before + message)
    if (httpStatus === 403 || code === "no_key" || code === "ledger" || code === "askme_multi_process") refreshStatus()
    if (reloadCodes.has(code)) reload()
  } else if (httpStatus === 409) {
    say(before + "This conversation changed in another window. It has been reloaded; try again.")
    reload()
  } else if (httpStatus === 422 || httpStatus === 400) {
    say(before + "The question must be 1 to " + numberFormat.format(questionLimit()) + " characters long.")
  } else if (httpStatus === 403) {
    say(before + "The dashboard refused the request.")
    refreshStatus()
  } else if (httpStatus === 503) say(before + "Ask me is unavailable right now. Try again in a few minutes.")
  else if (error?.unreadable) {
    say("The dashboard sent an answer this page could not read. " + texts.mayHaveReached)
    reload()
  } else if (httpStatus) say("The question did not finish. " + texts.mayHaveReached)
  else say("The connection to the dashboard on this PC failed. " + texts.mayHaveReached)
  renderComposer()
  focusQuestion()
}

// Whole seconds to wait: the Retry-After the dashboard gave, else the status's min_seconds.
function pauseSeconds(seconds) {
  return Math.max(1, Math.ceil(Number(seconds) || object(status?.velocity).min_seconds || 5))
}

// The velocity words with the status's limits (velocity{min_seconds, per_hour}).
function velocityText(n) {
  const velocity = object(status?.velocity)
  return fill(texts.velocity, {
    n: numberFormat.format(n),
    min: numberFormat.format(Number.isInteger(velocity.min_seconds) ? velocity.min_seconds : 5),
    per_hour: numberFormat.format(Number.isInteger(velocity.per_hour) ? velocity.per_hour : 60),
  })
}

function startPause(seconds) {
  const n = pauseSeconds(seconds)
  pauseText = velocityText(n)
  window.clearTimeout(pauseTimer)
  pauseTimer = window.setTimeout(() => {
    pauseText = ""
    renderComposer()
    setText(byId("send-status"), "Sending is available again.")
  }, n * 1000)
  renderComposer()
}

// ----- Turns ---------------------------------------------------------------------------------

function isAiTurn(turn) {
  return turn.state === "answered" || turn.state === "partial"
}

function turnHeading(turn) {
  if (isAiTurn(turn)) return "Answer"
  return {
    insufficient: "No answer written",
    refused: "Not answered",
    rejected: "AI answer withheld",
    failed: "No answer",
    outcome_unknown: "No answer saved",
    pending: "No answer yet",
  }[turn.state] ?? "This answer cannot be shown"
}

// The software's own notices for a turn (ASK_ME.md 5.2 and 6.4). Never the model's words.
function noticeLines(notices) {
  const lines = []
  if (notices.includes("medicine")) lines.push(texts.medicine)
  if (notices.includes("symptom")) lines.push(texts.symptom)
  if (notices.includes("ranges_own_reports")) lines.push(texts.rangesOwn + ".")
  return lines
}

function turnNode(turn) {
  const li = element("li", "turn")
  li.dataset.state = turn.state
  const prefix = "turn-" + turn.ordinal
  const asked = element("div", "turn-asked")
  const head = element("div", "turn-asked-head")
  head.append(element("h3", "turn-title", "Question " + turn.ordinal))
  if (turn.own_data) {
    head.append(element("span", "own-marker", recordsSentState(turn) === "none" ? texts.ownDataNoRecordsMarker : "Used your health data"))
  }
  asked.append(head, element("p", "turn-q", turn.question))
  li.append(asked)

  const answer = element("section", "turn-answer")
  answer.dataset.kind = isAiTurn(turn) ? "ai" : "plain"
  const titleId = prefix + "-answer"
  answer.setAttribute("aria-labelledby", titleId)
  const title = element("h4", "turn-answer-title", turnHeading(turn))
  title.id = titleId
  title.tabIndex = -1
  if (isAiTurn(turn)) title.append(" ", element("span", "tag ai", "AI-written"))
  answer.append(title)
  const written = formatDate(turn.created_at)
  if (written && (isAiTurn(turn) || turn.state === "rejected" || turn.state === "insufficient")) {
    answer.append(element("p", "written-on", fill(texts.answerWrittenOn, { date: written })))
  }
  for (const line of noticeLines(turn.notices)) answer.append(element("p", "notice-line", line))

  if (turn.state === "refused") {
    answer.append(element("p", "turn-text", refusalText({ code: turn.verdict, text: turn.text }, turn.notices)))
    const notes = turn.verdict === "no_papers" ? contextNotesNode(turn.context_withheld, turn.context_unavailable, turn.context_dropped) : null
    if (notes) answer.append(notes)
    // The model's refusal came after the question was sent: the receipt below lists what went.
    if (modelRefused(turn)) answer.append(element("p", "turn-text", texts.modelRefused))
  } else if (turn.state === "failed") {
    let words = texts.unavailable + (nothingSent(turn) ? "" : " " + texts.mayHaveReached)
    if (turn.failure === "key_limit") words = texts.keyRefusedTurn
    else if (turn.failure === "blocked") words = nothingSent(turn) ? texts.blockedBeforeSend : blockedWords(turn)
    else if (turn.failure === "sharing_stopped") words = stoppedWords(turn)
    answer.append(element("p", "turn-text", words))
    appendPapers(answer, turn, prefix, "Papers found")
  } else if (turn.state === "outcome_unknown" || turn.state === "pending") {
    answer.append(element("p", "turn-text", turn.state === "pending" ? texts.pending : texts.outcomeUnknown))
  } else if (turn.state === "insufficient") {
    answer.append(element("p", "turn-text", insufficientWords(turn)))
    if (turn.own_data) appendRecords(answer, turn, prefix)
  } else if (turn.state === "unknown") {
    answer.append(element("p", "turn-text", "This page cannot show this answer. It is still saved on this PC."))
  } else {
    appendAnswer(answer, turn, prefix)
  }
  answer.append(receiptNode(turn))
  li.append(answer)
  return li
}

function appendAnswer(answer, turn, prefix) {
  const rejected = turn.state === "rejected"
  if (turn.own_data) {
    const records = element("section", "answer-part")
    records.append(element("h5", "", "Your records say"))
    if (rejected || turn.withheld.has("records")) records.append(element("p", "withheld-line", texts.recordsWithheld))
    else if (turn.records.length) {
      records.append(element("p", "ai-label", "AI-written summary of the records listed below. Check it against them."))
      for (const sentence of turn.records) records.append(sentenceNode(sentence, prefix, "R"))
    } else if (!turn.record_refs.length) records.append(element("p", "turn-text", texts.noRecords))
    answer.append(records)
    appendRecords(answer, turn, prefix)
    answer.append(element("p", "separator-line", texts.researchSeparator))
  }
  const research = element("section", "answer-part")
  research.append(element("h5", "", "Research says"))
  const citations = turn.citations.length ? turn.citations : turn.papers
  const researchShown = !rejected && !turn.withheld.has("research") && turn.research.length > 0
  const cited = researchShown ? citedPapers(turn) : 0
  if (rejected || turn.withheld.has("research")) research.append(element("p", "withheld-line", texts.researchWithheld))
  else if (turn.research.length) {
    research.append(element("p", "ai-label", answerLabel(cited || citations.length)))
    for (const sentence of turn.research) research.append(sentenceNode(sentence, prefix, "P"))
  } else research.append(element("p", "turn-text", "No research sentences were written for this question."))
  answer.append(research)
  appendPapers(answer, turn, prefix, turn.research.length && !rejected ? "Cited papers" : "Papers found")
  const label = rejected ? "" : turn.label || fallbackLabel(turn, cited)
  if (label) answer.append(element("p", "turn-label", label))
  answer.append(element("p", "footer-line", texts.footer))
}

// Distinct papers the shown research sentences cite ([P1], [P2] ...).
function citedPapers(turn) {
  const refs = new Set()
  for (const sentence of turn.research) {
    for (const ref of list(sentence.sources).map(text)) if (/^P\d{1,3}$/.test(ref)) refs.add(ref)
  }
  return refs.size
}

// research/ask.py answer_label: the research-only label, singular for one paper.
function answerLabel(papers) {
  return papers === 1 ? texts.answerLabelOne : fill(texts.answerLabel, { n: numberFormat.format(papers) })
}

// Mirrors askme/texts.py askme_label: records and papers, records only, papers only, or none.
// `papers` counts only the papers the shown research sentences cite.
function fallbackLabel(turn, papers) {
  const records = turn.own_data && turn.records.length > 0 && !turn.withheld.has("records")
  if (records && papers === 0) return texts.askmeLabelRecordsOnly
  if (records) return papers === 1 ? texts.askmeLabelOne : fill(texts.askmeLabel, { n: numberFormat.format(papers) })
  if (papers) return answerLabel(papers)
  return ""
}

// A sentence followed by its [R1] or [P1] chips. Chips move focus to the cited row.
function sentenceNode(sentence, prefix, kind) {
  const paragraph = element("p", "answer-sentence", text(sentence.text))
  const refs = [...new Set(list(sentence.sources).map(text).filter((ref) => new RegExp("^" + kind + "\\d{1,3}$").test(ref)))]
  for (const ref of refs) {
    const link = element("a", "cite")
    const target = prefix + "-" + ref
    link.href = "#" + target
    link.append(element("span", "visually-hidden", "source "), "[" + ref + "]")
    link.addEventListener("click", (event) => {
      event.preventDefault()
      const node = byId(target)
      if (!node) return
      const details = node.closest("details")
      if (details) details.open = true
      node.focus()
    })
    paragraph.append(" ", link)
  }
  return paragraph
}

function fieldPairs(fields) {
  if (Array.isArray(fields)) {
    return fields.map((pair) => Array.isArray(pair) ? [text(pair[0]), pair[1]] : [text(pair?.name), pair?.value]).filter(([name]) => name)
  }
  const entries = Object.entries(object(fields))
  const rank = (name) => {
    const index = fieldOrder.indexOf(name)
    return index === -1 ? fieldOrder.length : index
  }
  return entries.sort((a, b) => rank(a[0]) - rank(b[0]))
}

function valueNode(name, value) {
  const shown = typeof value === "number" && Number.isFinite(value) ? String(value)
    : Array.isArray(value) ? value.map((part) => typeof part === "string" ? part : "").filter(Boolean).join(", ")
      : typeof value === "string" ? value : ""
  if (!shown) return missing("Not in the receipt")
  if (missingValue.test(shown.trim())) return missing(shown.trim())
  if (name === "position" && outsidePosition.test(shown)) {
    const span = element("span", "position-outside")
    const mark = element("span", "outside-mark", "◇")
    mark.setAttribute("aria-hidden", "true")
    span.append(mark, " " + shown)
    return span
  }
  return element("span", name === "text" ? "record-text" : "", shown)
}

function recordLink(value) {
  const path = text(value)
  for (const [pattern, words] of recordLinks) if (pattern.test(path)) return { path, words }
  return null
}

// "Records used", from the sealed receipt: the values as sent, never live data (R11).
function appendRecords(answer, turn, prefix) {
  if (!turn.record_refs.length) return
  const wrap = element("section", "records-used")
  wrap.append(element("h5", "", "Records used"),
    element("p", "hint", texts.recordsUsed))
  const groups = new Map()
  for (const item of turn.record_refs) {
    const kind = text(item.category) || "other"
    if (!groups.has(kind)) groups.set(kind, [])
    groups.get(kind).push(item)
  }
  for (const [kind, items] of groups) {
    const pairsByItem = items.map((item) => fieldPairs(item.fields))
    const columns = []
    for (const pairs of pairsByItem) for (const [name] of pairs) if (!columns.includes(name)) columns.push(name)
    const table = element("table", "records-table")
    table.append(element("caption", "", recordKinds.get(kind) ?? humanise(kind)))
    const headRow = element("tr")
    for (const label of ["Ref", ...columns.map((name) => fieldWords.get(name) ?? humanise(name)), "On this PC"]) {
      const th = element("th", "", label)
      th.scope = "col"
      headRow.append(th)
    }
    const thead = element("thead")
    thead.append(headRow)
    const tbody = element("tbody")
    items.forEach((item, index) => {
      const tr = element("tr")
      tr.id = prefix + "-" + text(item.ref)
      tr.tabIndex = -1
      const th = element("th", "", text(item.ref))
      th.scope = "row"
      th.dataset.label = "Ref"
      tr.append(th)
      const values = new Map(pairsByItem[index])
      for (const name of columns) {
        const td = element("td")
        td.dataset.label = fieldWords.get(name) ?? humanise(name)
        td.append(values.has(name) ? valueNode(name, values.get(name)) : element("span", "not-applicable", "–"))
        tr.append(td)
      }
      const cell = element("td", "record-where")
      cell.dataset.label = "On this PC"
      // One wrapper, so the stacked layout keeps the notes and the link in the value column.
      // record_refs are {ref, category, fields, link?, read_by?}: what was sent, with no
      // comparison against the records as they are now (turn.py record_refs; ASKME-06 decision
      // 8). So the page never says a record is the same, changed or deleted.
      const where = element("div")
      const link = recordLink(item.link)
      if (link) {
        const anchor = element("a", "", link.words)
        anchor.href = link.path
        where.append(anchor)
      }
      const readBy = text(item.read_by) || text(values.get("read_by"))
      if (/ocr/i.test(readBy)) where.append(element("p", "record-ocr", texts.ocrNote))
      if (!where.childElementCount) where.append(element("span", "not-applicable", "–"))
      cell.append(where)
      tr.append(cell)
      tbody.append(tr)
    })
    table.append(thead, tbody)
    const scroller = element("div", "records-wrap")
    scroller.append(table)
    wrap.append(scroller)
  }
  answer.append(wrap)
}

function paperLabels(item) {
  const given = list(item.badges).filter((badge) => text(badge?.label))
  if (given.length) return given.map((badge) => [text(badge.label), text(badge.hint) || labelHints.get(text(badge.label)) || ""])
  const labels = []
  if (item.is_preprint === true || item.kind === "preprint") labels.push(preprintLabel)
  if (item.kind === "trial") labels.push(trialLabel)
  if (item.status === "corrected") labels.push(correctedLabel)
  if (item.status === "concern") labels.push(concernLabel)
  if (item.population_tag === "animal") labels.push(animalLabel)
  if (item.review !== "reviewed" && item.review !== "curated") labels.push(notCuratedLabel)
  return labels.map((label) => [label, labelHints.get(label) ?? ""])
}

function safeUrl(value) {
  try {
    const url = new URL(text(value))
    if (url.protocol !== "https:" || !linkHosts.has(url.hostname) || url.username || url.password) return ""
    return url.href
  } catch {
    return ""
  }
}

// Source links are rebuilt from public identifiers only (never a link written by the model).
function paperLinks(item) {
  const links = []
  const add = (label, href) => {
    const safe = safeUrl(href)
    if (safe && !links.some((link) => link.href === safe)) links.push({ label, href: safe })
  }
  const pmid = String(item.pmid ?? "")
  if (/^\d{1,9}$/.test(pmid)) add("PubMed record " + pmid, "https://pubmed.ncbi.nlm.nih.gov/" + pmid + "/")
  const pmcid = text(item.pmcid).toUpperCase()
  if (/^PMC\d{1,9}$/.test(pmcid)) add("PubMed Central " + pmcid, "https://pmc.ncbi.nlm.nih.gov/articles/" + pmcid + "/")
  const nct = text(item.nct_id).toUpperCase()
  if (/^NCT\d{8}$/.test(nct)) add("ClinicalTrials.gov " + nct, "https://clinicaltrials.gov/study/" + nct)
  const doi = text(item.doi)
  if (/^10\.\d{4,9}\/\S{1,300}$/.test(doi)) add("DOI " + doi, "https://doi.org/" + doi.split("/").map(encodeURIComponent).join("/"))
  return links
}

function appendPapers(answer, turn, prefix, heading) {
  const items = turn.citations.length ? turn.citations : turn.papers
  if (!items.length) return
  const wrap = element("div", "papers")
  wrap.append(element("h5", "", heading + " (" + numberFormat.format(items.length) + ")"))
  const ol = element("ol", "citations")
  const hints = new Map()
  items.forEach((item, index) => {
    const ref = /^P\d{1,3}$/.test(text(item.ref)) ? text(item.ref) : "P" + (index + 1)
    const li = element("li")
    li.id = prefix + "-" + ref
    li.tabIndex = -1
    li.append(element("span", "paper-ref", ref + " "), element("span", "paper-title", text(item.title) || "Untitled record"))
    const labels = paperLabels(item)
    if (labels.length) {
      const ul = element("ul", "badges")
      ul.setAttribute("aria-label", "Labels")
      for (const [label, hint] of labels) {
        const badge = element("li", label === notCuratedLabel || label === trialLabel ? "" : "caution", label)
        if (hint) {
          badge.title = hint
          hints.set(label, hint)
        }
        ul.append(badge)
      }
      li.append(ul)
    }
    const year = /^\d{4}/.exec(text(item.published_date) || String(item.year ?? ""))
    const meta = [text(item.journal), year ? year[0] : ""].filter(Boolean).join(" · ")
    if (meta) li.append(element("p", "paper-meta", meta))
    const links = paperLinks(item)
    if (links.length) {
      const ul = element("ul", "source-links")
      for (const link of links) {
        const anchor = element("a", "", link.label)
        anchor.href = link.href
        anchor.target = "_blank"
        anchor.rel = "noopener noreferrer"
        anchor.referrerPolicy = "no-referrer"
        anchor.append(element("span", "visually-hidden", " (opens in a new tab)"))
        const row = element("li")
        row.append(anchor)
        ul.append(row)
      }
      li.append(ul)
    }
    ol.append(li)
  })
  wrap.append(ol)
  if (hints.size) {
    const details = element("details", "label-key")
    details.append(element("summary", "", "What the labels mean"))
    const dl = element("dl", "facts")
    for (const [label, hint] of hints) addFact(dl, label, hint)
    details.append(dl)
    wrap.append(details)
  }
  answer.append(wrap)
}

// "Sent with this question": the sealed receipt (ASK_ME.md 4.3).
function receiptNode(turn) {
  const receipt = turn.receipt
  const details = element("details", "receipt")
  details.append(element("summary", "", "Sent with this question"))
  // "Nothing was sent" only when the dashboard says so; a missing receipt may hide a send, and a
  // refusal by the model was sent.
  if (nothingSent(turn)) {
    details.append(element("p", "", texts.receiptNothing))
    return details
  }
  if (!text(receipt.model) && count(receipt.question_chars) === null && !text(receipt.block)) {
    details.append(element("p", "", texts.receiptUnknown))
    return details
  }
  const dl = element("dl", "facts")
  const chars = count(receipt.question_chars)
  addFact(dl, "Your question", chars === null ? "" : counted(chars, "character"))
  const block = sentBlock(receipt)
  const sent = recordsSentState(turn)
  addFact(dl, "Your health data", turn.own_data ? healthDataSent(receipt, sent, block) : element("span", "", "Not used"))
  const withheld = withheldLines(receipt.withheld)
  if (turn.own_data) addFact(dl, "Withheld on this PC", withheld.length ? textList(withheld) : element("span", "", "Nothing"))
  addContextFacts(dl, receipt.unavailable, receipt.dropped)
  const history = count(receipt.history_turns)
  addFact(dl, "Earlier questions and answers sent", history === null ? "" : history ? counted(history, "earlier question") : "None")
  const papers = Array.isArray(receipt.item_ids) ? receipt.item_ids.length : count(receipt.papers)
  addFact(dl, "Public papers sent", papers === null ? "" : papers ? counted(papers, "paper") : "None")
  addFact(dl, "Model", text(receipt.model))
  addFact(dl, "Served by", list(receipt.providers).map(text).filter(Boolean).join(", "))
  const attempts = count(receipt.attempts)
  addFact(dl, "Attempts", attempts === null ? "" : numberFormat.format(attempts))
  addFact(dl, "Cost", money(receipt.cost_usd, 4))
  details.append(dl)
  const exact = element("details", "exact")
  exact.append(element("summary", "", "Show exact text"))
  exact.append(block ? element("pre", "exact-block", block)
    : element("p", "", sent === "none" ? "No records were sent with this question." : "Exact text not available."))
  details.append(exact)
  return details
}

// The receipt's counts per category. Counts without the exact block are shown as they are,
// never as "none sent".
function healthDataSent(receipt, sent, block) {
  if (sent === "none") return element("span", "", "No records were sent.")
  if (sent === "unknown") return ""
  const node = element("div")
  const lines = Object.keys(object(receipt.counts)).length ? countLines(receipt.counts, []) : []
  node.append(lines.length ? textList(lines) : missing("Not reported"))
  if (!block) node.append(element("p", "", "Exact text not available."))
  return node
}

function renderTurns() {
  const log = byId("turn-log")
  const turns = current?.readable ? current.turns : []
  log.replaceChildren(...turns.map(turnNode))
  byId("turn-empty").hidden = turns.length > 0 || Boolean(current && !current.readable)
}

// ----- Start ---------------------------------------------------------------------------------

function start() {
  byId("page-retry").addEventListener("click", () => loadPage(true))
  byId("list-retry").addEventListener("click", () => loadList(true))
  byId("list-more").addEventListener("click", () => loadList(false))
  byId("conversation-retry").addEventListener("click", () => openConversation(byId("conversation-retry").dataset.id ?? "", true))
  byId("new-conversation").addEventListener("click", startNew)
  byId("delete-all").addEventListener("click", askDeleteAll)
  byId("list-toggle").addEventListener("click", () => {
    const open = byId("layout").dataset.list !== "open"
    setListOpen(open)
    if (open) byId("list-title").focus()
  })
  byId("list-panel").addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !narrow() || byId("layout").dataset.list !== "open") return
    setListOpen(false)
    byId("list-toggle").focus()
  })
  byId("rename").addEventListener("click", openRename)
  byId("rename-form").addEventListener("submit", saveRename)
  byId("rename-cancel").addEventListener("click", () => closeRename(true))
  byId("delete-one").addEventListener("click", askDelete)
  byId("own-data").addEventListener("click", toggleOwnData)
  byId("allow-owner-data").addEventListener("click", askAllowOwnData)
  byId("resume-sharing").addEventListener("click", askResumeSharing)
  byId("age-sex").addEventListener("change", (event) => {
    if (saving || busy) {
      event.target.checked = !event.target.checked
      return
    }
    patchConversation({ include_age_sex: event.target.checked }, event.target.checked
      ? "Age and sex are added to blood results in this conversation."
      : "Age and sex are not added in this conversation.")
  })
  byId("preview-each").addEventListener("change", (event) => {
    if (saving || busy) {
      event.target.checked = !event.target.checked
      return
    }
    patchConversation({ preview_each_turn: event.target.checked }, event.target.checked
      ? "What will be sent is shown before each question."
      : "Questions are sent without showing what will be sent first. Each answer still lists what was sent.")
  })
  byId("banner-change").addEventListener("click", () => {
    const box = byId("category-ticks").querySelector("input")
    if (box) box.focus()
  })
  byId("banner-off").addEventListener("click", () => {
    patchConversation({ own_data: false }, "Use my health data is off for this conversation.").then((ok) => {
      if (ok) byId("own-data").focus()
    })
  })
  byId("send").addEventListener("click", onSend)
  byId("question").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return
    event.preventDefault()
    onSend()
  })
  byId("question").addEventListener("input", () => {
    setText(byId("question-error"), "")
    byId("question").removeAttribute("aria-invalid")
    byId("check-list").replaceChildren()
    if (preview && questionText() !== preview.q) {
      closePreview()
      setText(byId("send-status"), "The question changed, so what will be sent is checked again when you send it.")
    }
  })
  byId("preview-send").addEventListener("click", () => {
    if (!preview || isDisabled(byId("preview-send")) || busy) return
    const id = text(object(preview.data.preview).preview_id)
    sendTurn(preview.q, id ? { preview_id: id } : {})
  })
  byId("preview-without").addEventListener("click", () => {
    if (!preview || isDisabled(byId("preview-without")) || busy) return
    sendTurn(preview.q, { own_data: false })
  })
  byId("preview-cancel").addEventListener("click", () => {
    closePreview()
    byId("question").focus()
  })
  byId("send-reload").addEventListener("click", async () => {
    const id = current?.conversation.id
    if (!id) return
    // The button goes once used; focus moves to the newest answer, or the question box.
    byId("question").focus()
    byId("send-reload").hidden = true
    setText(byId("send-error"), "")
    await openConversation(id, false)
    const titles = byId("turn-log").querySelectorAll(".turn-answer-title")
    const last = titles[titles.length - 1]
    setText(byId("send-status"), current?.turns.length ? "Conversation reloaded. Latest: " + turnHeading(current.turns[current.turns.length - 1]) + "." : "Conversation reloaded.")
    if (last) last.focus()
  })
  byId("dialog-typed").addEventListener("input", () => {
    setText(byId("dialog-typed-error"), "")
    byId("dialog-typed").removeAttribute("aria-invalid")
  })
  byId("dialog-typed").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing) return
    event.preventDefault()
    confirmDialog()
  })
  byId("dialog-confirm").addEventListener("click", confirmDialog)
  byId("dialog-cancel").addEventListener("click", () => {
    if (!dialogBusy) cancelDialog()
  })
  byId("dialog").addEventListener("cancel", (event) => {
    event.preventDefault()
    if (!dialogBusy) cancelDialog()
  })
  loadPage(false)
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, { once: true })
else start()
