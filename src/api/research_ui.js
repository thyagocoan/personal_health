"use strict"

// Research page: local search of public literature, topics, item view, save and hide,
// status. The research chat is in research_chat.js. Every string from the server is written
// with textContent.

const byId = (id) => document.getElementById(id)
const apiPath = "/v1/research"
const requestTimeout = 20000
const searchTimeout = 30000
const topicPattern = /^(exam|activity|goal|custom):[a-z0-9_]{1,64}$/
const minYear = 1900
const maxYear = 2100
const numberFormat = new Intl.NumberFormat()
const dayFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" })
const monthFormat = new Intl.DateTimeFormat(undefined, { month: "short", year: "numeric", timeZone: "UTC" })
const localDayFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" })
const timeFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" })
// The summary label prints dates as the server does ("11 Dec 2026", ai_summary.summary_label).
const labelMonths = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

// Fixed wording (RESEARCH_LAYER §6.3 and §6.5; api/research/ai_summary.py and ask.py).
// Labels never depend on a value, range or flag of the owner's.
const preprintLabel = "Preprint: not peer reviewed"
const notCuratedLabel = "Not curated"
const trialLabel = "Trial registry record, not a journal paper."
const correctedLabel = "Corrected"
const concernLabel = "Journal expression of concern"
const animalLabel = "Animal study"
const journalFlagLabel = "Journal flagged as possibly hijacked (OpenAlex)"
// The same hints as ask.LABEL_HINTS (review RESEARCH-18a F13 and F14): every label has one.
const labelHints = new Map([
  ["Retracted", "The journal or authors have retracted this paper. Its text and AI summary have been removed, and it is not used in search or answers."],
  ["Withdrawn", "This record has been withdrawn by its source. Its text and AI summary have been removed, and it is not used in search or answers."],
  [preprintLabel, "Shared before journal review. Its findings may change."],
  [trialLabel, "A study's registered plan and status. It may not include results."],
  [correctedLabel, "The journal has published a correction to this paper. The abstract shown may not include it."],
  [concernLabel, "The journal has published a notice raising doubts about this paper."],
  [animalLabel, "Done in animals. Results in animals often differ in people."],
  [journalFlagLabel, "OpenAlex lists this journal title as a possible copy of a stolen journal title. The paper may not have been through the real journal's review. Papers without this label have not necessarily been checked."],
  [notCuratedLabel, "Added automatically; nobody has checked it for quality or relevance."],
])
const summaryHeading = "AI-written summary of a public paper. Not checked by a person."
const summaryCaveat = "It may be wrong or leave things out."
const summaryTail = "Read the abstract below and talk to your clinician about any question it raises."
// A result row has no abstract below it, so the row points to the paper instead.
const summaryRowTail = "Open the paper to read its abstract, and talk to your clinician about any question it raises."
const summaryUnavailable = "Summary unavailable. The abstract is shown below."
const summaryRowUnavailable = "AI summary unavailable. Open the paper to read its abstract."
const designDisagreesNote = "The AI's reading of the study design differs from the PubMed index. Check the abstract."
const termsLabel = "Extra search terms suggested by AI. Not checked by a person."
const notSetUpText = "Research is not set up yet on this PC. Nothing has been downloaded, and this page sends nothing off this PC."
// The `storage` reasons of a research 503 (api/research/routes.py). These three show the calm
// set-up view; the others are short messages where the failure happened.
const setupViews = {
  not_configured: ["Research is not set up yet", notSetUpText],
  config_invalid: [
    "Research settings could not be read",
    "The research settings file on this PC (research-ui.json) could not be read, so research is not available. Nothing is downloaded or sent off this PC from this page.",
  ],
  disabled: [
    "Research is turned off",
    "Research is turned off in this PC’s research settings. Nothing is downloaded or sent off this PC from this page.",
  ],
}
const storageReasons = new Set(["not_configured", "config_invalid", "disabled", "starting", "schema_behind", "wrong_database", "unavailable"])
const problemText = {
  not_configured: "Research is not set up yet on this PC.",
  config_invalid: "The research settings on this PC could not be read.",
  disabled: "Research is turned off in this PC’s research settings.",
  starting: "The research database on this PC is starting. Try again in a few seconds.",
  schema_behind: "The research database on this PC needs an update before it can be used. Run the research migration (migrate apply --schema research), then try again.",
  wrong_database: "The research settings on this PC point to a database that is not set up as the research library.",
  unavailable: "The research index is unavailable right now. The local database or search index may not be running. Try again in a few minutes.",
  "not-found": "It is no longer in the research library.",
  timeout: "The dashboard on this PC took too long to answer. Try again.",
  server: "Something went wrong in the dashboard on this PC. Try again.",
  network: "Could not reach the dashboard on this PC. Check that it is running, then try again.",
  unreadable: "The dashboard sent an answer this page could not read. Try again.",
}
const studyTypeWords = new Map([
  ["systematic_review", "systematic review"],
  ["meta_analysis", "meta-analysis"],
  ["randomized_controlled_trial", "randomized controlled trial"],
  ["randomised_controlled_trial", "randomised controlled trial"],
  ["guideline", "guideline"],
  ["practice_guideline", "practice guideline"],
  ["review", "review"],
  ["clinical_trial", "clinical trial"],
  ["observational_study", "observational study"],
  ["preprint", "preprint"],
  ["trial_registration", "trial registration"],
])
const kindWords = { article: "Journal article", preprint: "Preprint", trial: "Trial registration" }
const serverWords = { medrxiv: "medRxiv", biorxiv: "bioRxiv" }
const statusWords = {
  active: "Active",
  corrected: "Corrected",
  concern: "Journal expression of concern",
  retracted: "Retracted",
  withdrawn: "Withdrawn",
}
const outcomeWords = {
  done: "Completed",
  partial: "Partly completed: some sources or topics did not update",
  failed: "Failed",
}
// Search modes from api/research/search.py; the hybrid search needs no note.
const modeNotes = new Map([
  ["sparse_only", "Keyword search only. Meaning-based search is unavailable right now, so papers that use other words may be missed."],
  ["full_text", "Basic text search only. The search index is unavailable right now, so papers are matched on exact words."],
])
const pausedWords = new Map([
  ["cap_reached", "the daily or monthly spending limit was reached"],
  ["no_credits", "the OpenRouter account has no credit left"],
  ["no_zdr", "the configured model has no zero-retention provider"],
  ["provider_down", "OpenRouter is not answering"],
  ["disabled", "AI is turned off in the research settings"],
  ["key_missing", "the OpenRouter key for research is not set up"],
])
const featureWords = new Map([
  ["summary", "summaries"],
  ["embed_bulk", "bulk embedding"],
  ["expand", "Ask AI, expansion"],
  ["rerank", "Ask AI, ranking"],
  ["answer", "Ask AI, answers"],
  ["chat_expand", "research chat, expansion"],
  ["chat_rerank", "research chat, ranking"],
  ["chat_answer", "research chat, answers"],
  ["nutrition_plan", "Nutrition plan"],
  ["nutrition_targets", "Nutrition targets"],
  ["price_refresh", "price list"],
])
const stepWords = new Map([
  ["expand", "suggesting search terms"],
  ["rerank", "ranking papers"],
  ["answer", "drafting the answer"],
])
// Source links are rebuilt from identifiers; other links are kept only for these hosts.
const linkHosts = new Set([
  "pubmed.ncbi.nlm.nih.gov",
  "pmc.ncbi.nlm.nih.gov",
  "www.ncbi.nlm.nih.gov",
  "europepmc.org",
  "www.ebi.ac.uk",
  "clinicaltrials.gov",
  "doi.org",
  "www.medrxiv.org",
  "www.biorxiv.org",
  "openalex.org",
])

let status = null
let topics = []
let topicByKey = new Map()
let mineKnown = false
let mineOnly = false
let selectedTopic = null
let initialTopic = null
let lastSearch = null
let searchToken = 0
let recentToken = 0
let itemToken = 0
let itemOrigin = null
let openItemId = null
// The panel the item view stands in for while open: the results or the library list.
let itemHost = null
const marks = new Map()
const pendingMarks = new Set()
const itemTitles = new Map()

// ----- Helpers -----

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
  if (response.status === 204 && response.ok) return {}
  let body = null
  try {
    body = await response.json()
  } catch { /* Handled below. */ }
  if (!response.ok) {
    const error = new Error("Request failed")
    error.status = response.status
    error.body = isObject(body) ? body : null
    throw error
  }
  if (body === null || typeof body !== "object") {
    const error = new Error("Unreadable answer")
    error.unreadable = true
    throw error
  }
  return body
}

function jsonOptions(method, data) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }
}

// A key of problemText. A research 503 names its reason in `storage`; a 404 is an item or topic
// that does not exist (the routes never answer 404 for a missing set-up).
function problem(error) {
  if (error?.unreadable) return "unreadable"
  if (error?.status === 503) {
    const reason = text(error.body?.storage)
    return storageReasons.has(reason) ? reason : "unavailable"
  }
  if (error?.status === 404) return "not-found"
  if (error?.name === "TimeoutError" || error?.name === "AbortError") return "timeout"
  if (error?.status) return "server"
  return "network"
}

function isSetup(kind) {
  return Object.hasOwn(setupViews, kind)
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function object(value) {
  return isObject(value) ? value : {}
}

function text(value) {
  return typeof value === "string" ? value.trim() : ""
}

function count(value) {
  return Number.isFinite(value) && value >= 0 ? value : null
}

function list(value) {
  return Array.isArray(value) ? value : []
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

function counted(number, noun, plural = noun + "s") {
  return numberFormat.format(number) + " " + (number === 1 ? noun : plural)
}

function money(value, digits) {
  if (!Number.isFinite(value) || value < 0) return ""
  const places = digits ?? (value > 0 && value < 0.01 ? 4 : 2)
  return "$" + value.toFixed(places)
}

// Decimal amounts arrive as strings ("0.0123") or numbers.
function amount(value) {
  if (typeof value === "number") return value
  if (typeof value === "string" && /^\d{1,9}(\.\d{1,12})?$/.test(value.trim())) return Number(value)
  return NaN
}

function formatDay(value) {
  const raw = text(value)
  if (/^\d{4}$/.test(raw)) return raw
  if (/^\d{4}-\d{2}$/.test(raw)) return monthFormat.format(new Date(raw + "-01T12:00:00Z"))
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) return dayFormat.format(new Date(raw + "T12:00:00Z"))
  const parsed = new Date(raw)
  return raw && !Number.isNaN(parsed.getTime()) ? localDayFormat.format(parsed) : ""
}

function labelDay(value) {
  const raw = text(value)
  const parsed = new Date(/^\d{4}-\d{2}-\d{2}$/.test(raw) ? raw + "T12:00:00Z" : raw)
  if (!raw || Number.isNaN(parsed.getTime())) return ""
  return parsed.getUTCDate() + " " + labelMonths[parsed.getUTCMonth()] + " " + parsed.getUTCFullYear()
}

function formatTime(value) {
  const parsed = new Date(text(value))
  return Number.isNaN(parsed.getTime()) ? "" : timeFormat.format(parsed)
}

function studyTypeWord(value) {
  const raw = text(value)
  if (!raw) return ""
  return studyTypeWords.get(raw.toLowerCase().replace(/[\s-]+/g, "_")) ?? raw.replace(/_/g, " ").toLowerCase()
}

function itemTitle(item) {
  return text(item?.title) || "Untitled record"
}

function validId(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 128
}

// A visible label followed by text that only assistive technology reads.
function labelControl(control, visible, hidden) {
  control.replaceChildren(visible, element("span", "visually-hidden", " · " + hidden))
}

function missing(content = "Not reported") {
  return element("span", "missing", content)
}

function addFact(container, term, value) {
  const row = element("div")
  row.append(element("dt", "", term))
  const detail = element("dd")
  if (value instanceof Node) detail.append(value)
  else if (text(value)) detail.textContent = value
  else detail.append(missing())
  row.append(detail)
  container.append(row)
}

function isPreprint(item) {
  return item?.is_preprint === true || item?.kind === "preprint"
}

function isGone(item) {
  return item?.status === "retracted" || item?.status === "withdrawn"
}

function isHijackFlagged(item) {
  const flags = list(item?.journal_flags).map(text)
  return flags.includes("suspected_hijacked") || flags.includes("is_suspected_hijacked")
}

// ----- Labels shared by results, recent items, citations and the item view -----

// [label, style] pairs for an item, in display order.
function itemLabels(item) {
  const labels = []
  if (isGone(item)) labels.push([statusWords[item.status], "concern"])
  if (isPreprint(item)) labels.push([preprintLabel, "caution"])
  if (isPreprint(item) && (text(item.published_version_key) || isObject(item.published_version))) labels.push(["Earlier preprint version", "caution"])
  if (item.kind === "trial") labels.push([trialLabel, ""])
  if (item.status === "corrected") labels.push([correctedLabel, "caution"])
  if (item.status === "concern") labels.push([concernLabel, "concern"])
  if (item.population_tag === "animal") labels.push([animalLabel, "caution"])
  if (isHijackFlagged(item)) labels.push([journalFlagLabel, "concern"])
  // Every item is uncurated unless the server says otherwise.
  if (item.review !== "reviewed" && item.review !== "curated") labels.push([notCuratedLabel, ""])
  return labels
}

// The labels that also sit beside an AI summary heading (review L6).
function summaryLabels(item) {
  const labels = []
  if (isPreprint(item)) labels.push([preprintLabel, "caution"])
  if (item.status === "corrected") labels.push([correctedLabel, "caution"])
  if (item.status === "concern") labels.push([concernLabel, "concern"])
  if (isHijackFlagged(item)) labels.push([journalFlagLabel, "concern"])
  return labels
}

function badgeList(labels, hints = labelHints) {
  const node = element("ul", "badges")
  node.setAttribute("aria-label", "Labels")
  for (const [content, kind] of labels) {
    const li = element("li", kind, content)
    const hint = hints.get(content)
    if (hint) li.title = hint
    node.append(li)
  }
  return node
}

function badges(item) {
  return badgeList(itemLabels(item))
}

// The meaning of the labels that have one, as visible text.
function labelKey(labels, hints = labelHints, open = false) {
  const shown = [...new Set(labels)].filter((label) => hints.get(label))
  if (!shown.length) return null
  const details = element("details", "label-key")
  details.open = open
  details.append(element("summary", "", "What the labels mean"))
  const dl = element("dl", "facts")
  for (const label of shown) addFact(dl, label, hints.get(label))
  details.append(dl)
  return details
}

function badgeHints(labels, hints = labelHints) {
  const shown = [...new Set(labels)].filter((label) => hints.get(label))
  if (!shown.length) return null
  const wrap = element("div", "badge-hints")
  for (const label of shown) {
    const p = element("p", "hint")
    p.append(element("strong", "", label + ": "), hints.get(label))
    wrap.append(p)
  }
  return wrap
}

function indexedAs(item) {
  if (isPreprint(item)) {
    const server = serverWords[text(item.preprint_server).toLowerCase()] ?? text(item.preprint_server)
    return server ? "Preprint posted on " + server : "Preprint"
  }
  if (item.kind === "trial") return "Registered on ClinicalTrials.gov"
  // Citations carry no study type: say nothing rather than "none indexed".
  if (!Array.isArray(item.study_type)) return ""
  const types = list(item.study_type).map(studyTypeWord).filter(Boolean)
  return types.length ? "Indexed by PubMed as " + types.join(", ") : "No study type indexed by PubMed"
}

function metaLine(item) {
  const parts = [text(item.journal), formatDay(item.published_date), indexedAs(item)]
  if (item.kind === "trial") parts.push(text(item.trial_status), text(item.trial_phase))
  return element("p", "item-meta", parts.filter(Boolean).join(" · "))
}

function topicLabels(item) {
  const labels = list(item.topics).map((topic) => {
    const key = typeof topic === "string" ? topic : text(topic?.topic_key)
    return topicByKey.get(key)?.label ?? text(topic?.label) ?? ""
  }).filter(Boolean)
  return labels.length ? element("p", "item-topics", "Topics: " + labels.join(", ")) : null
}

// ----- AI summaries -----

function summaryPassed(summary) {
  return isObject(summary) && summary.state === "passed" && Boolean(text(summary.plain_summary))
}

// The line under the summary heading. The server sends the whole fixed label
// (ai_summary.summary_label); without one it is built from the same template.
function summaryNote(summary, inRow) {
  let label = text(summary?.label)
  if (!label) {
    const model = text(summary?.model)
    const day = labelDay(summary?.created_at)
    const basis = summary?.basis === "full_text" ? "full text" : summary?.basis === "abstract" ? "abstract" : ""
    const written = model && day && basis ? "Written by " + model + " on " + day + " from the " + basis + " only. " : ""
    label = summaryHeading + " " + written + summaryCaveat + " " + summaryTail
  }
  let note = label.startsWith(summaryHeading) ? label.slice(summaryHeading.length).trim() : label
  if (inRow && note.endsWith(summaryTail)) note = note.slice(0, -summaryTail.length) + summaryRowTail
  return note
}

// The collapsed summary shown under a search result.
function resultSummary(item) {
  const summary = item.summary
  if (!isObject(summary)) return null
  if (!summaryPassed(summary)) {
    return summary.state === "rejected" ? element("p", "item-meta unavailable", summaryRowUnavailable) : null
  }
  const details = element("details", "ai-summary")
  const head = element("summary", "", summaryHeading)
  for (const [content, kind] of summaryLabels(item)) {
    head.append(" ", element("span", "badge-inline " + kind, content))
  }
  details.append(head)
  const block = element("div", "ai-block")
  block.append(element("p", "ai-label", summaryNote(summary, true)))
  block.append(element("p", "", text(summary.plain_summary)))
  details.append(block)
  return details
}

// ----- Save and hide -----

function markOf(item) {
  if (marks.has(item.item_id)) return marks.get(item.item_id)
  const mark = item.mark === "saved" || item.mark === "hidden" ? item.mark : null
  marks.set(item.item_id, mark)
  return mark
}

function markControls(item) {
  const wrap = element("div", "marks")
  for (const [mark, label] of [["saved", "Save"], ["hidden", "Hide"]]) {
    const button = element("button", "quiet")
    button.type = "button"
    button.dataset.item = item.item_id
    button.dataset.mark = mark
    labelControl(button, label, itemTitle(item))
    button.setAttribute("aria-pressed", String(marks.get(item.item_id) === mark))
    button.addEventListener("click", () => toggleMark(item.item_id, mark))
    wrap.append(button)
  }
  return wrap
}

function markNoteText(id) {
  return marks.get(id) === "hidden" ? "Hidden: this paper is left out of future searches and topic lists." : ""
}

function syncMarks(id) {
  const busy = pendingMarks.has(id)
  for (const button of document.querySelectorAll("button[data-mark]")) {
    if (button.dataset.item !== id) continue
    button.setAttribute("aria-pressed", String(marks.get(id) === button.dataset.mark))
    if (busy) button.setAttribute("aria-busy", "true")
    else button.removeAttribute("aria-busy")
  }
  for (const node of document.querySelectorAll("[data-mark-note]")) {
    if (node.dataset.markNote !== id || node.classList.contains("error")) continue
    setText(node, markNoteText(id))
  }
  for (const row of document.querySelectorAll("li[data-item]")) {
    if (row.dataset.item === id) row.classList.toggle("is-hidden", marks.get(id) === "hidden")
  }
}

async function toggleMark(id, mark) {
  if (pendingMarks.has(id)) return
  const previous = marks.get(id) ?? null
  const next = previous === mark ? null : mark
  const title = itemTitles.get(id) ?? "this paper"
  pendingMarks.add(id)
  syncMarks(id)
  for (const node of document.querySelectorAll("[data-mark-note]")) {
    if (node.dataset.markNote === id) node.classList.remove("error")
  }
  try {
    const result = await request(apiPath + "/items/" + encodeURIComponent(id) + "/mark", jsonOptions("PUT", { mark: next }))
    const saved = "mark" in result ? result.mark : next
    marks.set(id, saved === "saved" || saved === "hidden" ? saved : null)
    setText(byId("mark-alert"), "")
    const now = marks.get(id)
    setText(byId("mark-live"), now === "saved" ? "Saved “" + title + "”."
      : now === "hidden" ? "Hidden “" + title + "” from future searches."
        : previous === "hidden" ? "“" + title + "” will appear in searches again."
          : "Removed “" + title + "” from saved papers.")
  } catch (error) {
    const kind = problem(error)
    const message = "Could not change “" + title + "”. " + (problemText[kind] ?? "Try again.")
    setText(byId("mark-alert"), message)
    for (const node of document.querySelectorAll("[data-mark-note]")) {
      if (node.dataset.markNote !== id) continue
      node.classList.add("error")
      setText(node, message)
    }
  } finally {
    pendingMarks.delete(id)
    syncMarks(id)
  }
}

// ----- Result rows -----

function openButton(item) {
  const button = element("button", "item-open", itemTitle(item))
  button.type = "button"
  button.dataset.open = item.item_id
  button.addEventListener("click", () => openItem(item.item_id, button))
  return button
}

function resultRow(item, compact) {
  itemTitles.set(item.item_id, itemTitle(item))
  const row = element("li")
  row.dataset.item = item.item_id
  row.append(openButton(item), badges(item), metaLine(item))
  if (!compact) {
    const snippet = text(item.snippet)
    if (snippet) row.append(element("p", "snippet", snippet))
    const labels = topicLabels(item)
    if (labels) row.append(labels)
    const summary = resultSummary(item)
    if (summary) row.append(summary)
    markOf(item)
    row.append(markControls(item))
    const note = element("p", "mark-note")
    note.dataset.markNote = item.item_id
    row.append(note)
  }
  return row
}

function usableItems(value) {
  // Retracted and withdrawn items never appear in lists, even if one slips through.
  return list(value).filter((item) => isObject(item) && validId(item.item_id) && !isGone(item))
}

// ----- Page load and status -----

// The calm set-up view for `not_configured`, `config_invalid` and `disabled`.
function showSetup(reason, moveFocus) {
  const [title, body] = setupViews[reason] ?? setupViews.not_configured
  byId("research-layout").hidden = true
  showTabs(false)
  byId("setup-panel").hidden = false
  byId("setup-panel").dataset.reason = reason
  setText(byId("setup-title"), title)
  setText(byId("setup-text"), body)
  setText(byId("page-status"), "")
  if (moveFocus) byId("setup-title").focus()
}

async function loadPage(moveFocus = false) {
  byId("page-retry").hidden = true
  setText(byId("page-error"), "")
  setText(byId("page-status"), "Loading research…")
  let data
  try {
    data = await request(apiPath + "/status")
  } catch (error) {
    const kind = problem(error)
    if (isSetup(kind)) {
      showSetup(kind, moveFocus)
      return
    }
    byId("setup-panel").hidden = true
    setText(byId("page-status"), "")
    setText(byId("page-error"), kind === "unavailable"
      ? "The research index is unavailable right now. The local database or search index may not be running. Search, topics and the research chat will work again once it is."
      : problemText[kind])
    byId("research-layout").hidden = true
    showTabs(false)
    byId("page-retry").hidden = false
    if (moveFocus) byId("page-retry").focus()
    return
  }
  if (data.enabled === false) {
    showSetup("disabled", moveFocus)
    return
  }
  status = data
  byId("setup-panel").hidden = true
  byId("research-layout").hidden = false
  showTabs(true)
  setText(byId("page-status"), "")
  renderStatus()
  notifyChat("chatStatusChanged")
  if (status.last_run == null) setText(byId("results-empty"), "No daily update has run yet, so there is nothing to search.")
  if (moveFocus) byId("research-content").focus()
  loadTopics()
  loadLibrary(false)
}

async function refreshStatus(announce) {
  const node = byId("status-refresh-status")
  if (announce) setText(node, "Refreshing status…")
  try {
    const data = await request(apiPath + "/status")
    if (data.enabled !== false) status = data
    renderStatus()
    notifyChat("chatStatusChanged")
    if (announce) setText(node, "Status refreshed.")
  } catch (error) {
    if (announce) setText(node, "Could not refresh the status. " + problemText[problem(error)])
  }
}

function updateLine() {
  const run = object(status?.last_run)
  if (status?.last_run == null) return "No daily update has run yet."
  const when = formatTime(run.finished_at) || formatTime(run.started_at)
  const fresh = count(run.new_items)
  const parts = [when ? "Updated " + when : "Last update time not reported"]
  if (fresh !== null) parts.push(fresh === 0 ? "nothing new" : numberFormat.format(fresh) + " new")
  if (run.outcome === "partial") parts.push("some sources did not update")
  if (run.outcome === "failed") parts[0] = when ? "Last update failed " + when : "Last update failed"
  return parts.join(" · ")
}

function spendText(spent, cap, period) {
  const spentText = money(amount(spent))
  const capText = money(amount(cap), 2)
  if (spentText && capText) return spentText + " of the " + capText + " " + period + " limit"
  if (spentText) return spentText + " (limit not reported)"
  return ""
}

function aiState() {
  const ai = object(status?.ai)
  const spend = object(ai.spend)
  const caps = object(ai.caps)
  return {
    ai,
    today: spend.today_usd,
    month: spend.month_usd,
    askToday: spend.ask_today_usd,
    dailyCap: caps.daily_usd,
    monthlyCap: caps.monthly_usd,
    askCap: caps.ask_daily_usd,
  }
}

function renderStatus() {
  setText(byId("research-status-line"), updateLine())
  const run = object(status?.last_run)
  const counts = object(status?.counts)
  const index = object(status?.index)
  const model = object(status?.model)
  const { ai, today, month, askToday, dailyCap, monthlyCap, askCap } = aiState()

  const facts = byId("status-facts")
  facts.replaceChildren()
  addFact(facts, "Last update", status?.last_run == null ? missing("No daily update has run yet") : formatTime(run.finished_at) || formatTime(run.started_at))
  if (status?.last_run != null) addFact(facts, "Outcome", outcomeWords[run.outcome] ?? text(run.outcome))
  const items = count(counts.items)
  addFact(facts, "Papers indexed", items === null ? "" : numberFormat.format(items))
  const recent = count(counts.new_30d)
  addFact(facts, "New in 30 days", recent === null ? "" : numberFormat.format(recent))
  addFact(facts, "Search index", text(index.collection) || text(index.alias) || text(index.build))
  addFact(facts, "Search model", text(model.embedding))
  addFact(facts, "Summary model", text(model.summary))
  const queue = count(ai.queue)
  addFact(facts, "Summaries waiting", queue === null ? "" : numberFormat.format(queue))

  const warnings = []
  const failures = count(status?.consecutive_failures)
  if (failures !== null && failures >= 3) {
    warnings.push("The daily update has failed " + failures + " times in a row. Run research_daily status on this PC to see why.")
  }
  const paused = text(ai.paused_reason)
  if (paused) warnings.push("AI summaries paused: " + (pausedWords.get(paused) ?? paused) + ". Search still works.")
  const warning = byId("status-warning")
  warning.hidden = warnings.length === 0
  setText(warning, warnings.join(" "))

  const hosts = byId("status-hosts")
  hosts.replaceChildren()
  const outbound = list(status?.outbound_30d).filter((row) => text(row?.host))
  for (const row of outbound) {
    const requests = count(row.requests)
    const entry = element("li")
    entry.append(element("span", "", text(row.host)), requests === null ? missing() : element("span", "count", counted(requests, "request")))
    hosts.append(entry)
  }
  const modelRows = list(status?.model_requests_30d).filter((row) => text(row?.feature))
  if (modelRows.length) {
    const entry = element("li")
    const parts = modelRows.map((row) => {
      const requests = count(row.requests)
      return (featureWords.get(row.feature) ?? text(row.feature)) + ": " + (requests === null ? "not reported" : numberFormat.format(requests))
    })
    entry.append(element("span", "", "openrouter.ai"), element("span", "count", parts.join("; ")))
    hosts.append(entry)
  }
  if (!outbound.length && !modelRows.length) {
    const entry = element("li")
    entry.append(status?.last_run == null && Array.isArray(status?.outbound_30d)
      ? element("span", "", "No requests yet.")
      : missing("Request counts not reported"))
    hosts.append(entry)
  }

  const spend = byId("status-spend")
  spend.replaceChildren()
  // `ai.enabled` is the daily update's own AI setting, as its last run recorded it.
  addFact(spend, "AI summaries", ai.enabled === true ? "On in the daily update"
    : ai.enabled === false ? "Turned off in the daily update" : missing("Not reported by a daily update yet"))
  addFact(spend, "Ask AI", askSettingText(ai))
  addFact(spend, "Summaries today", spendText(today, dailyCap, "daily"))
  addFact(spend, "This month", spendText(month, monthlyCap, "monthly"))
  addFact(spend, "Questions today (Ask AI, chat and nutrition)", spendText(askToday, askCap, "daily"))
  const chat = status?.chat
  addFact(spend, "Research chat", chat?.enabled === true ? "Switched on"
    : chat?.enabled === false ? "Switched off" : missing("Not reported"))
  // The daily update's key, from that update's own key check; this page asks OpenRouter nothing.
  const left = money(amount(ai.limit_remaining_usd), 2)
  if (left) {
    const when = formatTime(ai.limit_checked_at)
    addFact(spend, "Credit left on the daily update’s key", left + (when
      ? ", as checked by the daily update on " + when
      : ", as checked by the last daily update (time not reported)"))
  }
}

function askSettingText(ai) {
  if (ai.ask_enabled === false) return "Switched off"
  if (ai.ask_enabled !== true) return missing("Not reported")
  return ai.ask_configured === false ? "Switched on, but no OpenRouter key for Ask AI" : "Switched on"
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

// ----- Research library (GET /v1/research/library, RESEARCH-LIVE) -----

// Polled every 4 s while a daily update runs, otherwise on load and at most once a minute, and
// never while the page is hidden. Counts only: no title or question is in this answer.
const libraryLivePoll = 4000
const libraryIdlePoll = 60000
// A running update whose counts are older than this gets a "No progress reported" note.
const libraryQuietMs = 10 * 60 * 1000
const libraryStageWords = {
  starting: "Starting",
  sources: "Downloading from the public databases",
  enrich: "Checking licences and open access",
  details: "Filling in authors and sponsors",
  chunks: "Splitting new papers into text chunks",
  vectors: "Vectorising text chunks for meaning search",
  summaries: "Writing AI summaries",
  intervals: "Looking for test intervals in papers (AI)",
  finishing: "Finishing",
}
const libraryOutcomeWords = {
  done: "Completed",
  partial: "Partly completed: some steps did not finish",
  failed: "Failed",
}
// [label, count key, optional key of the total it counts towards]
const libraryRunCounts = [
  ["Downloaded", "fetched"],
  ["Requests to public databases", "requests"],
  ["New papers found", "new_items"],
  ["Already in the library", "known_items"],
  ["Updated", "changed_items"],
  ["Retractions flagged", "retractions_flagged"],
  ["Indexed (text chunks)", "chunks_written"],
  ["Vectorised for meaning search", "vectors_upserted", "vectors_queue"],
  ["AI summaries written", "summaries_written", "summaries_queue"],
  ["AI summaries refused by the checks", "summaries_rejected"],
  ["AI summaries skipped, no key", "summaries_skipped_no_key"],
  ["Authors and sponsors filled in for older papers", "details_backfilled"],
  ["Problems recorded", "failures"],
]
const libraryModeWords = {
  hybrid: "Meaning and keyword search",
  sparse_only: "Keyword search only",
  full_text: "Basic text search only",
}
const libraryModelWords = {
  present: "On this PC",
  missing: "Missing, so meaning search is off",
  not_configured: "Not set up",
}
const libraryIndexWords = {
  no_collection: "No search index has been built yet",
  not_configured: "The search index is not set up for this page",
  unavailable: "the search index did not answer",
}
let library = null
let libraryTimer = 0
let libraryBusy = false
let libraryLastAt = 0
let libraryState = ""

function libraryRunning() {
  return library?.current_run?.state === "running"
}

// Zero is a count; a value the server did not send is "Not recorded"; a value it could not
// read is "Unknown". The three look different.
function libraryCount(value, total) {
  const number = count(value)
  if (number === null) return missing("Not recorded")
  const whole = count(total)
  // "X of Y" only while Y is a real bound: a step can write more than it found waiting.
  const bounded = whole !== null && whole > 0 && number <= whole
  return numberFormat.format(number) + (bounded ? " of " + numberFormat.format(whole) : "")
}

function libraryUnknown(reason) {
  const node = element("span")
  node.append(element("span", "badge-inline", "Unknown"))
  if (reason) node.append(": " + reason)
  return node
}

function elapsedText(seconds) {
  const total = count(seconds)
  if (total === null) return ""
  const whole = Math.floor(total)
  const hours = Math.floor(whole / 3600)
  const minutes = Math.floor((whole % 3600) / 60)
  const rest = whole % 60
  if (hours) return hours + " h " + String(minutes).padStart(2, "0") + " min"
  if (minutes) return minutes + " min " + String(rest).padStart(2, "0") + " s"
  return rest + " s"
}

// Whole minutes since the run last wrote its counts, by the server's clock (`generated_at`),
// when that is more than libraryQuietMs; otherwise null.
function quietMinutes(updatedAt, generatedAt) {
  const written = Date.parse(text(updatedAt))
  if (Number.isNaN(written)) return null
  const server = Date.parse(text(generatedAt))
  const age = (Number.isNaN(server) ? Date.now() : server) - written
  return age > libraryQuietMs ? Math.floor(age / 60000) : null
}

// RESEARCH-BATCH: per-document times and the run's limits.
function secondsText(ms) {
  const value = count(ms)
  if (value === null) return ""
  const seconds = value / 1000
  if (seconds < 0.01) return "under 0.01 s"
  const digits = seconds < 1 ? 2 : seconds < 10 ? 1 : 0
  return (digits ? seconds.toFixed(digits) : numberFormat.format(Math.round(seconds))) + " s"
}

function rateText(ms, what) {
  const seconds = secondsText(ms)
  if (!seconds) return missing("Not measured yet")
  return (seconds.startsWith("under") ? "" : "about ") + seconds + " per " + what
}

function megabytes(bytes) {
  const value = count(bytes)
  if (value === null) return ""
  const mb = value / 1048576
  return (mb < 10 ? mb.toFixed(1) : numberFormat.format(Math.round(mb))) + " MB"
}

// "about 3.2 h" or "about 40 min" for `items` at `ms` each; "" without a measured rate.
function estimateText(items, ms) {
  const waiting = count(items)
  const each = count(ms)
  if (waiting === null || each === null || waiting === 0) return ""
  const minutes = (waiting * each) / 60000
  if (minutes < 60) return "about " + Math.max(1, Math.round(minutes)) + " min"
  const hours = minutes / 60
  return "about " + (hours < 10 ? hours.toFixed(1) : numberFormat.format(Math.round(hours))) + " h"
}

// RESEARCH-TIMEBOX: the steps the run's time budget stopped with work left, in run order.
const timeBudgetSteps = [
  ["sources_time_budget", "downloading"],
  ["chunks_time_budget", "splitting into chunks"],
  ["vectors_time_budget", "vectorising"],
  ["summaries_time_budget", "AI summaries"],
]

function timeBudgetText(values) {
  const names = timeBudgetSteps.filter(([key]) => count(values[key]) === 1).map(([, name]) => name)
  if (!names.length) return ""
  const joined = names.length === 1 ? names[0] : names.slice(0, -1).join(", ") + " and " + names.at(-1)
  return joined.charAt(0).toUpperCase() + joined.slice(1) + ": this run's time budget reached (continues next run)"
}

function skippedText(values) {
  const windows = windowsSkippedText(values)
  const time = timeBudgetText(values)
  if (!time) return windows
  return typeof windows === "string" && windows !== "0" ? windows + ". " + time : time
}

function windowsSkippedText(values) {
  const skipped = count(values.sources_skipped_cap)
  if (skipped === null) return missing("Not recorded")
  if (skipped === 0) return "0"
  const downloaded = count(values.download_bytes)
  const budget = count(values.download_cap_bytes)
  const newCap = count(values.new_items_cap)
  const windows = numberFormat.format(skipped) + (skipped === 1 ? " window" : " windows")
  if (downloaded !== null && budget !== null && budget > 0 && downloaded >= budget) {
    return windows + ": this run's download limit reached (continues next run)"
  }
  if (newCap !== null && newCap > 0 && count(values.new_items) >= newCap) {
    return windows + ": this run's limit on new papers reached (continues next run)"
  }
  return windows + ": this run's limit reached (continues next run)"
}

function addRunCounts(container, counts, finished = false) {
  const values = isObject(counts) ? counts : null
  if (values === null) {
    for (const [label] of libraryRunCounts) addFact(container, label, missing("Not recorded"))
    return
  }
  const newCap = count(values.new_items_cap)
  if (newCap !== null && newCap > 0) addFact(container, "Papers this run", libraryCount(values.new_items, newCap))
  const vectorCap = count(values.vectorise_cap)
  for (const [label, key, totalKey] of libraryRunCounts) {
    let total = totalKey ? values[totalKey] : null
    if (key === "vectors_upserted" && vectorCap !== null && vectorCap > 0 && count(total) !== null) total = Math.min(total, vectorCap)
    addFact(container, label, libraryCount(values[key], total))
  }
  addFact(container, "Source windows", libraryCount(values.windows_done, values.windows_total))
  // RESEARCH-BATCH-2: Europe PMC, OpenAlex, Crossref and CT.gov checks of stored papers.
  const checked = libraryCount(values.enrich_done, values.enrich_total)
  addFact(container, "Checking licences and open access", typeof checked === "string" ? checked + " papers" : checked)
  addFact(container, "Skipped", skippedText(values))
  const downloaded = megabytes(values.download_bytes)
  const budget = megabytes(values.download_cap_bytes)
  addFact(container, "Downloaded this run", downloaded
    ? downloaded + (budget ? " of the " + budget + " limit" : "") : missing("Not recorded"))
  addFact(container, "Time per paper downloaded", rateText(values.ms_per_new_item, "paper downloaded"))
  addFact(container, "Time per chunk vectorised", rateText(values.ms_per_vector, "chunk vectorised"))
  addFact(container, "Time per AI summary", rateText(values.ms_per_summary, "AI summary"))
  if (finished) {
    for (const [label, key] of [
      ["Time downloading", "stage_seconds_sources"],
      ["Time splitting into chunks", "stage_seconds_chunks"],
      ["Time vectorising", "stage_seconds_vectors"],
      ["Time writing AI summaries", "stage_seconds_summaries"],
    ]) addFact(container, label, elapsedText(values[key]) || missing("Not recorded"))
  }
}

// The newest measured time per chunk vectorised: this run's, else the last finished run's.
function vectorRate(data) {
  for (const run of [data.current_run, data.last_run]) {
    const ms = count(object(object(run).counts).ms_per_vector)
    if (ms !== null) return ms
  }
  return null
}

// PIPELINE-VIEW: the decorative pipeline picture beside the counts (aria-hidden; the facts stay
// the text). Its holder is made once, right after the element `afterId`.
const libraryPictureOutcomes = { done: "done", partial: "partial", failed: "stopped" }

function libraryPicture(id, afterId) {
  let holder = byId(id)
  if (!holder) {
    holder = document.createElement("div")
    holder.id = id
    holder.className = "library-picture"
    byId(afterId).after(holder)
  }
  return holder
}

function renderLibrary() {
  const data = object(library)
  const run = isObject(data.current_run) ? data.current_run : null
  const live = byId("library-live")
  live.hidden = run === null
  if (run !== null) {
    const running = run.state === "running"
    setText(byId("library-live-title"), running ? "Daily update running now" : "Daily update stopped before it finished")
    const stage = libraryStageWords[text(run.stage)] ?? "Step not reported"
    const parts = [(running ? "Now: " : "Stopped during: ") + stage]
    const elapsed = elapsedText(run.elapsed_seconds)
    if (elapsed) parts.push((running ? "running for " : "started ") + elapsed + (running ? "" : " ago"))
    const written = formatTime(run.updated_at)
    if (written) parts.push("counts written " + written)
    const quiet = quietMinutes(run.updated_at, data.generated_at)
    if (running && quiet !== null) parts.push("No progress reported for " + quiet + " min")
    if (!running) parts.push("the next daily update closes it and carries on")
    setText(byId("library-live-line"), parts.join(" · "))
    const picture = libraryPicture("library-live-picture", "library-live-line")
    picture.hidden = !running
    picture.replaceChildren(...(running ? [researchPipeline.build({
      live: true, stage: text(run.stage) || null, counts: run.counts, key: "library:" + text(run.started_at),
    })] : []))
    const facts = byId("library-live-facts")
    facts.replaceChildren()
    addRunCounts(facts, run.counts)
  }

  const items = object(data.items)
  const chunks = object(data.chunks)
  const summaries = object(data.summaries)
  const used = object(data.used)
  const qdrant = object(data.qdrant)
  const search = object(data.search)
  const facts = byId("library-facts")
  facts.replaceChildren()
  addFact(facts, "Papers", libraryCount(items.total))
  addFact(facts, "Journal articles", libraryCount(items.article))
  addFact(facts, "Preprints", libraryCount(items.preprint))
  addFact(facts, "Trial registrations", libraryCount(items.trial))
  addFact(facts, "Searchable", libraryCount(items.searchable))
  addFact(facts, "Hidden by you", libraryCount(items.hidden))
  addFact(facts, "Retracted or withdrawn", libraryCount(items.retracted))
  addFact(facts, "Indexed (text chunks)", libraryCount(chunks.total))
  addFact(facts, "Vectorised for meaning search", libraryCount(chunks.vectorised))
  const waitingNode = libraryCount(chunks.waiting)
  const estimate = estimateText(chunks.waiting, vectorRate(data))
  addFact(facts, "Waiting to be vectorised", typeof waitingNode === "string" && estimate
    ? waitingNode + ", " + estimate + " at the last measured rate" : waitingNode)
  const indexState = text(qdrant.state)
  addFact(facts, "Vectors in the search index", indexState === "ok"
    ? libraryCount(qdrant.points)
    : indexState === "unavailable" ? libraryUnknown(libraryIndexWords.unavailable)
      : indexState ? missing(libraryIndexWords[indexState] ?? "Not reported") : missing("Not recorded"))
  addFact(facts, "Search mode", libraryModeWords[text(search.mode)] ?? missing("Not reported"))
  addFact(facts, "Local search model", libraryModelWords[text(search.model)] ?? missing("Not reported"))
  addFact(facts, "AI summaries written", libraryCount(summaries.written))
  addFact(facts, "Waiting for an AI summary", libraryCount(summaries.waiting))
  addFact(facts, "Used in answers (30 days)", libraryCount(used.papers_30d))
  addFact(facts, "Used in answers (all time)", libraryCount(used.papers_total))

  const last = isObject(data.last_run) ? data.last_run : null
  // The last finished run's picture, only while no update is running (that one is shown above).
  const lastPicture = libraryPicture("library-last-picture", "library-last-title")
  const showLast = last !== null && run === null
  lastPicture.hidden = !showLast
  lastPicture.replaceChildren(...(showLast ? [researchPipeline.build({
    live: false, outcome: libraryPictureOutcomes[text(last.state)] ?? "unknown", counts: last.counts, ready: items.searchable,
  })] : []))
  const lastFacts = byId("library-last-facts")
  lastFacts.replaceChildren()
  if (last === null) {
    addFact(lastFacts, "Finished", missing("No daily update has finished yet"))
  } else {
    addFact(lastFacts, "Finished", formatTime(last.finished_at))
    addFact(lastFacts, "Outcome", libraryOutcomeWords[text(last.state)] ?? text(last.state))
    addFact(lastFacts, "Took", elapsedText(last.elapsed_seconds))
    if (last.counts == null) {
      addFact(lastFacts, "Counts", missing("Not recorded for this update"))
    } else {
      addRunCounts(lastFacts, last.counts, true)
    }
  }
  const checked = formatTime(data.totals_at)
  setText(byId("library-checked"), checked ? "Library counts checked " + checked + "." : "")
}

function scheduleLibrary() {
  clearTimeout(libraryTimer)
  libraryTimer = 0
  if (document.hidden || byId("research-layout").hidden || byId("library-panel").hidden || byId("panel-search").hidden) return
  const wait = libraryRunning() ? libraryLivePoll : libraryIdlePoll
  libraryTimer = setTimeout(() => loadLibrary(false), Math.max(0, libraryLastAt + wait - Date.now()))
}

async function loadLibrary(announce) {
  if (libraryBusy) return
  libraryBusy = true
  clearTimeout(libraryTimer)
  libraryTimer = 0
  const wasRunning = libraryRunning()
  if (announce) setText(byId("library-status"), "Refreshing the library counts…")
  try {
    // The button asks for the totals now; the polls take the server's 15 s copy.
    const data = await request(apiPath + "/library", announce ? { headers: { "X-Research-Refresh": "1" } } : {})
    libraryLastAt = Date.now()
    if (data.enabled === false) {
      byId("library-panel").hidden = true
      return
    }
    library = data
    setText(byId("library-error"), "")
    renderLibrary()
    const state = text(library?.current_run?.state)
    if (state !== libraryState) {
      if (state === "running") setText(byId("library-status"), "The daily update is running. The counts below update every few seconds.")
      else if (libraryState === "running") setText(byId("library-status"), "The daily update has finished.")
      libraryState = state
    } else if (announce) {
      setText(byId("library-status"), "Library counts refreshed.")
    }
    if (wasRunning && !libraryRunning()) refreshStatus(false)
  } catch (error) {
    libraryLastAt = Date.now()
    setText(byId("library-error"), "The library counts could not be loaded. " + problemText[problem(error)])
    if (announce) setText(byId("library-status"), "")
  } finally {
    libraryBusy = false
    scheduleLibrary()
  }
}

function libraryVisibility() {
  if (document.hidden) {
    clearTimeout(libraryTimer)
    libraryTimer = 0
    return
  }
  if (library !== null || libraryLastAt) scheduleLibrary()
}

// ----- Topics -----

async function loadTopics() {
  setText(byId("topics-status"), "Loading topics…")
  setText(byId("topics-error"), "")
  byId("topics-retry").hidden = true
  byId("topics-empty").hidden = true
  let data
  try {
    data = await request(apiPath + "/topics")
  } catch (error) {
    setText(byId("topics-status"), "")
    const kind = problem(error)
    setText(byId("topics-error"), "Could not load topics. " + problemText[kind])
    byId("topics-retry").hidden = isSetup(kind)
    if (initialTopic) {
      setText(byId("recent-topic"), "The topic list could not be loaded, so recent publications for the linked topic cannot be shown.")
      initialTopic = null
    }
    return
  }
  const rows = Array.isArray(data) ? data : list(data.topics)
  topics = rows.filter((topic) => isObject(topic) && topicPattern.test(topic.topic_key ?? "") && text(topic.label))
  topicByKey = new Map(topics.map((topic) => [topic.topic_key, topic]))
  mineKnown = topics.some((topic) => typeof topic.mine === "boolean")
  setText(byId("topics-status"), "")
  renderTopicFilter()
  renderMineToggle()
  renderTopics()
  if (initialTopic) {
    const key = initialTopic
    initialTopic = null
    selectTopic(key, false)
  }
}

function groupLabel(topic) {
  const label = text(topic.group_label)
  if (label) return label
  const key = text(topic.group_key) || text(topic.group)
  if (key) return key.charAt(0).toUpperCase() + key.slice(1).replace(/_/g, " ")
  const origin = topic.topic_key.split(":")[0]
  return origin === "activity" ? "Activities" : origin === "goal" ? "Goals" : origin === "custom" ? "Your topics" : "Other tests"
}

function groupedTopics(rows) {
  const groups = new Map()
  for (const topic of rows) {
    const label = groupLabel(topic)
    if (!groups.has(label)) groups.set(label, [])
    groups.get(label).push(topic)
  }
  return groups
}

function renderTopicFilter() {
  const select = byId("filter-topic")
  const value = select.value
  select.replaceChildren(new Option("All topics", ""))
  if (mineKnown) select.append(new Option("My tests", "__mine"))
  for (const [label, rows] of groupedTopics(topics)) {
    const group = document.createElement("optgroup")
    group.label = label
    for (const topic of rows) group.append(new Option(text(topic.label), topic.topic_key))
    select.append(group)
  }
  select.value = [...select.options].some((option) => option.value === value) ? value : ""
}

function renderMineToggle() {
  const toggle = byId("mine-toggle")
  toggle.setAttribute("aria-pressed", String(mineOnly && mineKnown))
  if (mineKnown) toggle.removeAttribute("aria-disabled")
  else toggle.setAttribute("aria-disabled", "true")
  setText(byId("mine-hint"), mineKnown
    ? "Shows only topics for tests in your saved results. This is worked out on this PC and is not sent anywhere."
    : "Your saved results could not be matched to topics, so this filter is unavailable.")
}

function renderTopics() {
  const container = byId("topic-groups")
  container.replaceChildren()
  const empty = byId("topics-empty")
  const rows = mineOnly ? topics.filter((topic) => topic.mine === true) : topics
  empty.hidden = rows.length > 0
  if (!topics.length) setText(empty, "No topics are set up yet.")
  else if (!rows.length) setText(empty, "None of your saved results match a topic yet.")
  for (const [label, group] of groupedTopics(rows)) {
    const details = element("details")
    details.open = mineOnly || group.some((topic) => topic.topic_key === selectedTopic)
    details.append(element("summary", "", label + " (" + group.length + ")"))
    const ul = element("ul", "topic-list")
    for (const topic of group) {
      const button = element("button")
      button.type = "button"
      button.dataset.topic = topic.topic_key
      button.setAttribute("aria-pressed", String(topic.topic_key === selectedTopic))
      button.append(element("span", "", text(topic.label)))
      const extra = []
      if (topic.mine === true) extra.push("In your results")
      const fresh = count(topic.new_30d)
      if (fresh !== null) extra.push(fresh === 0 ? "None new in 30 days" : numberFormat.format(fresh) + " new in 30 days")
      if (topic.enabled === false) extra.push("Not updated daily")
      if (extra.length) button.append(element("span", "topic-extra", extra.join(" · ")))
      button.addEventListener("click", () => selectTopic(topic.topic_key, true))
      const li = element("li")
      li.append(button)
      ul.append(li)
    }
    details.append(ul)
    container.append(details)
  }
}

function toggleMine() {
  const toggle = byId("mine-toggle")
  if (toggle.getAttribute("aria-disabled") === "true") return
  mineOnly = !mineOnly
  renderMineToggle()
  renderTopics()
  const shown = mineOnly ? topics.filter((topic) => topic.mine === true).length : topics.length
  setText(byId("topics-status"), mineOnly
    ? "Showing " + counted(shown, "topic") + " for tests in your results."
    : "Showing all " + counted(shown, "topic") + ".")
}

function selectTopic(key, moveFocus) {
  const topic = topicByKey.get(key)
  if (!topic) {
    setText(byId("recent-topic"), "That topic is not in the topic list.")
    return
  }
  selectedTopic = key
  for (const button of document.querySelectorAll("button[data-topic]")) {
    button.setAttribute("aria-pressed", String(button.dataset.topic === key))
  }
  byId("filter-topic").value = key
  const url = new URL(location.href)
  url.searchParams.set("topic", key)
  url.hash = ""
  history.replaceState(null, "", url)
  setText(byId("recent-title"), "Recent publications: " + text(topic.label))
  setText(byId("recent-topic"), "The newest journal articles indexed for this topic, by PubMed entry date. They are the same whatever your results.")
  byId("recent-search").hidden = false
  loadRecent(key)
  notifyChat("chatFiltersChanged")
  if (moveFocus) byId("recent-title").focus()
}

async function loadRecent(key) {
  const token = ++recentToken
  const listNode = byId("recent")
  listNode.replaceChildren()
  byId("recent-empty").hidden = true
  byId("recent-retry").hidden = true
  setText(byId("recent-error"), "")
  setText(byId("recent-status"), "Loading recent publications…")
  let data
  try {
    data = await request(apiPath + "/topics/" + encodeURIComponent(key) + "/recent?limit=3")
  } catch (error) {
    if (token !== recentToken) return
    setText(byId("recent-status"), "")
    const kind = problem(error)
    setText(byId("recent-error"), kind === "not-found"
      ? "This topic is not in the research library."
      : "Could not load recent publications. " + problemText[kind])
    byId("recent-retry").hidden = kind === "not-found" || isSetup(kind)
    return
  }
  if (token !== recentToken) return
  // The route returns active journal articles only (ui_store.recent).
  const items = usableItems(data.items).slice(0, 3)
  for (const item of items) listNode.append(resultRow(item, true))
  const empty = byId("recent-empty")
  empty.hidden = items.length > 0
  setText(empty, "No journal articles have been indexed for this topic yet.")
  setText(byId("recent-status"), items.length ? "Showing " + counted(items.length, "recent article") + "." : "")
}

// ----- Search -----

// The form as chosen: { topic, mine, study_type, kind, year_from, year_to }.
function readForm() {
  const form = {}
  const errors = []
  const topic = byId("filter-topic").value
  if (topic === "__mine") form.mine = true
  else if (topic) form.topic = topic
  const studyType = byId("filter-study-type").value
  if (studyType) form.study_type = studyType
  const kind = byId("filter-kind").value
  if (kind) form.kind = kind
  const fromField = byId("filter-year-from")
  const toField = byId("filter-year-to")
  const years = {}
  for (const [field, name] of [[fromField, "year_from"], [toField, "year_to"]]) {
    const raw = field.value.trim()
    if (!raw && field.validity.badInput) {
      errors.push(field)
      continue
    }
    if (!raw) continue
    const year = Number(raw)
    if (!Number.isInteger(year) || year < minYear || year > maxYear) errors.push(field)
    else years[name] = year
  }
  if (!errors.length && years.year_from && years.year_to && years.year_from > years.year_to) errors.push(fromField, toField)
  Object.assign(form, years)
  return { form, errors }
}

function mineTopicKeys() {
  return topics.filter((topic) => topic.mine === true).map((topic) => topic.topic_key)
}

// The `filters` object of api/research/search.py (`parse_filters`). "My tests" is expanded on
// this PC into its topic keys for the local search only; it is never sent to the chat.
function searchFilters(form) {
  const filters = {}
  if (form.mine) filters.topics = mineTopicKeys()
  else if (form.topic) filters.topics = [form.topic]
  if (form.study_type) filters.study_types = [form.study_type]
  if (form.kind) filters.kinds = [form.kind]
  if (form.year_from) filters.year_from = form.year_from
  if (form.year_to) filters.year_to = form.year_to
  return filters
}

// The chat takes at most one topic (review M7) and never "My tests".
function askFilters(form) {
  const filters = {}
  if (form.topic && !form.mine) filters.topics = [form.topic]
  if (form.study_type) filters.study_types = [form.study_type]
  if (form.kind) filters.kinds = [form.kind]
  if (form.year_from) filters.year_from = form.year_from
  if (form.year_to) filters.year_to = form.year_to
  return filters
}

function describeFilters(form) {
  const parts = []
  if (form.mine) parts.push("My tests")
  if (form.topic) parts.push("Topic: " + (text(topicByKey.get(form.topic)?.label) || form.topic))
  if (form.study_type) parts.push(studyTypeWord(form.study_type))
  if (form.kind) parts.push(kindWords[form.kind] ?? form.kind)
  if (form.year_from && form.year_to) parts.push(form.year_from + " to " + form.year_to)
  else if (form.year_from) parts.push("From " + form.year_from)
  else if (form.year_to) parts.push("Up to " + form.year_to)
  return parts.length ? parts.join(" · ") : "None"
}

function setQueryError(message) {
  const input = byId("search-q")
  setText(byId("search-q-error"), message)
  if (message) input.setAttribute("aria-invalid", "true")
  else input.removeAttribute("aria-invalid")
}

function checkFilters() {
  const { form, errors } = readForm()
  byId("filter-year-from").removeAttribute("aria-invalid")
  byId("filter-year-to").removeAttribute("aria-invalid")
  setText(byId("filter-years-error"), errors.length ? "Enter years between " + minYear + " and " + maxYear + ", with the first year no later than the second." : "")
  for (const field of errors) field.setAttribute("aria-invalid", "true")
  return { form, errors }
}

function submitSearch(event) {
  event.preventDefault()
  const input = byId("search-q")
  const q = input.value.trim()
  const { form, errors } = checkFilters()
  if (!q) {
    setQueryError("Type what you want to search for.")
    input.focus()
    return
  }
  setQueryError("")
  if (errors.length) {
    errors[0].focus()
    return
  }
  lastSearch = { q, form }
  runSearch()
}

function showResults(items, emptyText) {
  const results = byId("results")
  results.replaceChildren(...items.map((item) => resultRow(item, false)))
  for (const item of items) syncMarks(item.item_id)
  const key = byId("results-key")
  const labels = items.flatMap((item) => itemLabels(item).map(([label]) => label))
  key.replaceChildren(...[labelKey(labels)].filter(Boolean))
  const empty = byId("results-empty")
  empty.hidden = items.length > 0
  setText(empty, emptyText)
  setText(byId("results-status"), items.length ? counted(items.length, "result") + "." : "No results.")
}

async function runSearch() {
  if (!lastSearch) return
  const token = ++searchToken
  if (!byId("item-view").hidden && itemHost !== byId("catalogue-panel")) closeItem(false)
  const results = byId("results")
  byId("results-retry").hidden = true
  byId("results-empty").hidden = true
  byId("results-mode").hidden = true
  setText(byId("results-error"), "")
  const filters = searchFilters(lastSearch.form)
  if (lastSearch.form.mine && !filters.topics.length) {
    // No topic matches the owner's tests, so nothing is searched.
    showResults([], "None of your saved results match a topic yet, so a search limited to My tests finds nothing.")
    return
  }
  setText(byId("results-status"), "Searching on this PC…")
  results.setAttribute("aria-busy", "true")
  let data
  try {
    data = await request(apiPath + "/search", jsonOptions("POST", { q: lastSearch.q, filters }), searchTimeout)
  } catch (error) {
    if (token !== searchToken) return
    results.removeAttribute("aria-busy")
    results.replaceChildren()
    byId("results-key").replaceChildren()
    setText(byId("results-status"), "")
    const kind = problem(error)
    const refused = error.status === 400 || error.status === 422
    setText(byId("results-error"), refused ? "The search could not be run with these words or filters. Change them and try again."
      : storageReasons.has(kind) ? problemText[kind]
        : "The search did not finish. " + problemText[kind])
    byId("results-retry").hidden = isSetup(kind) || refused
    return
  }
  if (token !== searchToken) return
  results.removeAttribute("aria-busy")
  if (!Array.isArray(data.results)) {
    results.replaceChildren()
    byId("results-key").replaceChildren()
    setText(byId("results-status"), "")
    setText(byId("results-error"), problemText.unreadable)
    byId("results-retry").hidden = false
    return
  }
  const note = modeNotes.get(text(data.mode)) ?? ""
  byId("results-mode").hidden = !note
  setText(byId("results-mode"), note)
  showResults(usableItems(data.results), status?.last_run == null
    ? "No daily update has run yet, so there is nothing to search."
    : "No papers match this search. Try other words or fewer filters. Hidden papers are left out.")
}

// ----- Item view -----

async function openItem(id, origin) {
  if (!validId(id)) return
  const token = ++itemToken
  // Moving between versions inside the item view keeps the original place to return to.
  const fromView = Boolean(origin?.closest("#item-view"))
  if (!fromView) itemOrigin = origin ?? null
  openItemId = id
  placeItemView(fromView || (!origin && itemHost) ? itemHost : itemHostFor(origin))
  const view = byId("item-view")
  view.hidden = false
  byId("item-body").replaceChildren()
  byId("item-retry").hidden = true
  setText(byId("item-error"), "")
  setText(byId("item-status"), "")
  const title = byId("item-title")
  setText(title, itemTitles.get(id) ?? "Loading paper…")
  title.focus()
  setText(byId("item-status"), "Loading the paper…")
  let item
  try {
    item = await request(apiPath + "/items/" + encodeURIComponent(id))
  } catch (error) {
    if (token !== itemToken) return
    setText(byId("item-status"), "")
    const kind = problem(error)
    setText(byId("item-error"), kind === "not-found"
      ? "This paper is no longer in the research library."
      : "Could not load the paper. " + problemText[kind])
    byId("item-retry").hidden = kind === "not-found" || isSetup(kind)
    return
  }
  if (token !== itemToken) return
  if (!validId(item.item_id)) item.item_id = id
  setText(byId("item-status"), "")
  renderItem(item)
}

// The item view opens in place of the list it was opened from: the search results (and the
// research chat's citations) or the library list.
function itemHostFor(origin) {
  return origin?.closest?.("#panel-library") ? byId("catalogue-panel") : byId("results-panel")
}

function placeItemView(host) {
  const target = host ?? byId("results-panel")
  if (itemHost && itemHost !== target) itemHost.hidden = false
  itemHost = target
  const view = byId("item-view")
  if (view.previousElementSibling !== target) target.after(view)
  target.hidden = true
  setText(byId("item-back"), target.id === "catalogue-panel" ? "Back to the library list" : "Back to results")
}

function closeItem(restoreFocus = true) {
  itemToken++
  openItemId = null
  byId("item-view").hidden = true
  const host = itemHost ?? byId("results-panel")
  host.hidden = false
  itemHost = null
  if (!restoreFocus) {
    itemOrigin = null
    return
  }
  if (itemOrigin?.isConnected && !itemOrigin.closest("[hidden]")) itemOrigin.focus()
  else byId(host.id === "catalogue-panel" ? "catalogue-title" : "results-title").focus()
  itemOrigin = null
}

function linkedItemButton(content, id) {
  const button = element("button", "quiet", content)
  button.type = "button"
  button.addEventListener("click", () => openItem(id, button))
  return button
}

function itemSection(title) {
  const section = element("section", "item-section")
  section.append(element("h3", "", title))
  return section
}

function abstractNode(item) {
  const wrap = element("div", "abstract")
  // Each is a list of `{section_label, body}` (ui_store._parts), or null.
  const parts = item.kind === "trial" ? item.trial_summary ?? item.abstract : item.abstract ?? item.trial_summary
  for (const part of list(parts)) {
    const body = text(part?.body)
    if (!body) continue
    const paragraph = element("p")
    const label = text(part.section_label)
    if (label) paragraph.append(element("span", "section-label", label + ". "))
    paragraph.append(body)
    wrap.append(paragraph)
  }
  if (!wrap.childElementCount) wrap.append(element("p", "missing", "No abstract is available for this record."))
  return wrap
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

const linkKindWords = { pubmed: "PubMed record", pmc: "PubMed Central", doi: "DOI", ctgov: "ClinicalTrials.gov" }

function sourceLinks(item) {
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
  const extra = Array.isArray(item.links) ? item.links : isObject(item.links)
    ? Object.entries(item.links).map(([label, url]) => ({ label, url })) : []
  for (const link of extra) {
    const label = text(link?.label).slice(0, 80) || linkKindWords[text(link?.kind)] || "Source"
    add(label, link?.url ?? link?.href)
  }
  return links
}

function sourceList(links) {
  const ul = element("ul", "source-links")
  for (const link of links) {
    const anchor = element("a", "", link.label)
    anchor.href = link.href
    anchor.target = "_blank"
    anchor.rel = "noopener noreferrer"
    anchor.referrerPolicy = "no-referrer"
    anchor.append(element("span", "visually-hidden", " (opens in a new tab)"))
    const li = element("li")
    li.append(anchor)
    ul.append(li)
  }
  return ul
}

function attributionFor(item) {
  const given = Array.isArray(item.attribution) ? item.attribution.map(text).filter(Boolean) : [text(item.attribution)].filter(Boolean)
  if (given.length) return given
  if (isPreprint(item)) return [(serverWords[text(item.preprint_server).toLowerCase()] ?? "The preprint server") + " (api.biorxiv.org)"]
  if (item.kind === "trial") return ["ClinicalTrials.gov, U.S. National Library of Medicine"]
  return ["Courtesy of the U.S. National Library of Medicine"]
}

function renderItem(item) {
  itemTitles.set(item.item_id, itemTitle(item))
  setText(byId("item-title"), itemTitle(item))
  const body = byId("item-body")
  body.replaceChildren()
  if (isGone(item)) {
    body.append(element("p", "warning retracted", "This record is marked " + statusWords[item.status].toLowerCase() +
      ". It no longer appears in results, and its text and summary have been removed."))
  }
  const labels = itemLabels(item)
  body.append(badgeList(labels))
  const hints = badgeHints(labels.map(([label]) => label))
  if (hints) body.append(hints)
  body.append(metaLine(item))
  // The item route is the freshest source of the mark, unless a change is in flight.
  if ("mark" in item && !pendingMarks.has(item.item_id)) {
    marks.set(item.item_id, item.mark === "saved" || item.mark === "hidden" ? item.mark : null)
  }
  markOf(item)
  body.append(markControls(item))
  const note = element("p", "mark-note")
  note.dataset.markNote = item.item_id
  body.append(note)
  syncMarks(item.item_id)

  const version = object(item.published_version)
  if (isPreprint(item) && validId(version.item_id)) {
    const p = element("p", "item-meta", "A journal version of this preprint has been indexed.")
    body.append(p, linkedItemButton("Open the journal version", version.item_id))
  }
  const preprint = object(item.preprint_version)
  if (!isPreprint(item) && validId(preprint.item_id)) {
    body.append(linkedItemButton("Open the earlier preprint version", preprint.item_id))
  }

  if (item.kind !== "trial") body.append(itemSummary(item))
  body.append(factColumns(item))

  const abstract = itemSection(item.kind === "trial" ? "Registry summary" : "Abstract")
  abstract.append(abstractNode(item))
  body.append(abstract)

  const source = itemSection("Source")
  const links = sourceLinks(item)
  if (links.length) {
    source.append(sourceList(links), element("p", "hint", "Links open the source site in a new tab. That site can see which paper you opened."))
  } else {
    source.append(element("p", "missing", "No source link is available for this record."))
  }
  const facts = element("dl", "facts")
  addFact(facts, "Credit", attributionFor(item).join(" · "))
  addFact(facts, "Licence", text(item.licence) || missing("Not stated"))
  addFact(facts, "Retrieved", formatDay(item.retrieved_at) || formatDay(item.last_seen_at))
  source.append(facts)
  const history = list(item.status_history).filter(isObject)
  if (history.length) {
    source.append(element("h4", "", "Reported status"))
    const ul = element("ul", "history")
    for (const entry of history) {
      // Only the current status is stored, often with no date (`at: null`): then no date is shown.
      const source = text(entry.source)
      const parts = [statusWords[entry.status] ?? text(entry.status), entry.at ? formatDay(entry.at) : "", source ? "reported by " + source : ""]
      ul.append(element("li", "", parts.filter(Boolean).join(" · ")))
    }
    source.append(ul)
  }
  body.append(source)
}

function itemSummary(item) {
  const section = element("section", "item-section ai-block")
  const head = element("div", "summary-head")
  head.append(element("h3", "", summaryHeading))
  const labels = summaryLabels(item)
  if (labels.length) head.append(badgeList(labels))
  section.append(head)
  const summary = item.summary
  if (summaryPassed(summary)) {
    section.append(element("p", "ai-label", summaryNote(summary, false)))
    section.append(element("p", "", text(summary.plain_summary)))
  } else if (isObject(summary) && summary.state === "rejected") {
    section.append(element("p", "unavailable", summaryUnavailable))
  } else {
    section.append(element("p", "unavailable", "No AI summary yet. Summaries are written during the daily update."))
  }
  return section
}

function factColumns(item) {
  const columns = element("div", "fact-columns")
  const indexed = element("section", "fact-box")
  indexed.append(element("h3", "", "Indexed facts"))
  const indexedFacts = element("dl", "facts")
  addFact(indexedFacts, "Kind", kindWords[item.kind] ?? text(item.kind))
  addFact(indexedFacts, "Study type", indexedAs(item))
  addFact(indexedFacts, "Journal", text(item.journal) || (isPreprint(item) ? missing("Not published in a journal") : ""))
  addFact(indexedFacts, "Published", formatDay(item.published_date))
  addFact(indexedFacts, "Language", text(item.language))
  addFact(indexedFacts, "Population", item.population_tag === "animal" ? "Animal study"
    : item.population_tag === "human" || item.population_tag === "humans" ? "Humans" : missing("Not indexed"))
  addFact(indexedFacts, "Status", statusWords[item.status] ?? text(item.status))
  if (item.kind === "trial") {
    addFact(indexedFacts, "Trial status", text(item.trial_status))
    addFact(indexedFacts, "Trial phase", text(item.trial_phase))
  }
  if (isHijackFlagged(item)) addFact(indexedFacts, "Journal check", "Flagged as possibly hijacked (OpenAlex)")
  indexed.append(indexedFacts)
  columns.append(indexed)

  if (item.kind === "trial") return columns
  const summary = object(item.summary)
  const basis = summary.basis === "full_text" ? "full text" : "abstract"
  const machine = element("section", "fact-box machine")
  machine.append(element("h3", "", "AI-extracted from the " + basis + ". Not checked by a person; may be wrong."))
  if (!summaryPassed(summary)) {
    machine.append(element("p", "unavailable", summary.state === "rejected" ? "Unavailable: the extraction did not pass the checks on this PC." : "Not extracted yet."))
    columns.append(machine)
    return columns
  }
  const facts = element("dl", "facts")
  const notStated = (value) => text(value) || missing("Not stated in the " + basis)
  const disagrees = summary.design_disagrees_with_index === true || summary.design_matches_index === false
  if (disagrees) {
    const design = element("span")
    design.append("unclear", element("span", "design-note", designDisagreesNote))
    addFact(facts, "Design", design)
  } else {
    addFact(facts, "Design", notStated(studyTypeWord(summary.design)))
  }
  addFact(facts, "Population", notStated(summary.population))
  const sample = text(summary.sample_size_as_printed)
  addFact(facts, "Sample size", sample ? sample + " (as printed)" : missing("Not stated in the " + basis))
  addFact(facts, "Follow-up", notStated(summary.follow_up))
  addFact(facts, "Intervention studied", notStated(summary.intervention_described))
  addFact(facts, "Main finding", notStated(summary.main_finding))
  const limitations = list(summary.limitations).map(text).filter(Boolean)
  if (limitations.length) {
    const ul = element("ul")
    for (const limitation of limitations) ul.append(element("li", "", limitation))
    addFact(facts, "Stated limitations", ul)
  } else {
    addFact(facts, "Stated limitations", missing(summary.limitations_stated === false
      ? "The authors do not state limitations in the " + basis : "Not extracted"))
  }
  machine.append(facts)
  columns.append(machine)
  return columns
}

// ----- Library list (GET /v1/research/library/items, RESEARCH-LIBRARY-LIST) -----

// Every stored record, 50 at a time, with its source and how far the daily update has processed
// it. Loaded when the Library list tab is first opened. Public metadata and your own marks only.
const catalogueSources = {
  pubmed: "PubMed",
  medrxiv: "medRxiv",
  biorxiv: "bioRxiv",
  ctgov: "ClinicalTrials.gov",
  europepmc: "Europe PMC",
  crossref: "Crossref",
  openalex: "OpenAlex",
}
// The stages and their states in the server's order (api/research/ui_store.py LIST_STAGES), with
// the words used in the Processing filter and the totals.
const catalogueStages = [
  ["downloaded", "Downloaded", {
    done: "With its text",
    no_text: "No abstract or summary text",
    text_removed: "Text removed (retracted or withdrawn)",
  }],
  ["licence", "Licence check", {
    checked: "Checked",
    waiting: "Waiting",
    not_checked: "Not checked",
    from_source: "Given by the preprint server",
    not_applicable: "None for trial registrations",
  }],
  ["chunks", "Text chunks", {
    done: "Split into chunks",
    waiting: "Waiting to be split",
    not_kept: "Not kept (hidden, retracted or withdrawn)",
  }],
  ["vectors", "Vectors for meaning search", {
    all: "All chunks vectorised",
    some: "Some chunks vectorised",
    none: "No chunk vectorised yet",
    no_chunks: "No chunks yet",
  }],
  ["summary", "AI summary", {
    written: "Written",
    refused: "Refused by the checks",
    waiting: "Waiting",
    skipped: "Skipped (no key, AI off or hidden)",
    no_abstract: "None: no abstract",
    not_applicable: "None for trial registrations",
    not_kept: "Removed (retracted or withdrawn)",
  }],
  ["searchable", "Searchable", { yes: "Yes", no: "No" }],
]
const catalogueSkipWords = { no_key: "no OpenRouter key for the daily update", ai_off: "AI is switched off", hidden: "hidden by you" }
const catalogueGoneWords = { hidden: "hidden by you", retracted: "retracted", withdrawn: "withdrawn" }
const catalogueSearchWords = {
  ...catalogueGoneWords,
  not_chunked: "not split into chunks yet",
  not_vectorised: "not vectorised yet",
}
const catalogueDone = new Set(["done", "checked", "from_source", "all", "written", "yes"])
const catalogueWaiting = new Set(["waiting", "some", "none"])
const hiddenLabel = "Hidden by you"
let catalogueParams = ""
let catalogueCursor = null
let catalogueShown = 0
let catalogueCount = null
let catalogueToken = 0
let catalogueStarted = false
let catalogueLastMore = false
let catalogueLabelsSeen = []

function catalogueStageOptions() {
  const select = byId("catalogue-stage")
  for (const [stage, label, states] of catalogueStages) {
    const group = document.createElement("optgroup")
    group.label = label
    for (const [state, words] of Object.entries(states)) {
      const option = element("option", "", label + ": " + words)
      option.value = stage + ":" + state
      group.append(option)
    }
    select.append(group)
  }
}

// The filters as query parameters, or the fields in error.
function readCatalogueForm() {
  const params = new URLSearchParams()
  const errors = []
  const title = byId("catalogue-title-filter").value.trim().replace(/\s+/g, " ")
  if (title) params.set("title", title.slice(0, 200))
  for (const [id, name] of [["catalogue-source", "source"], ["catalogue-kind", "kind"], ["catalogue-stage", "stage"], ["catalogue-flag", "flag"]]) {
    const value = byId(id).value
    if (value) params.set(name, value)
  }
  const days = {}
  for (const [id, name] of [["catalogue-added-from", "added_from"], ["catalogue-added-to", "added_to"]]) {
    const field = byId(id)
    const raw = field.value
    if (!raw && field.validity.badInput) errors.push(field)
    else if (raw && (!/^\d{4}-\d{2}-\d{2}$/.test(raw) || raw < "1900-01-01" || raw > "2100-12-31")) errors.push(field)
    else if (raw) days[name] = raw
  }
  if (days.added_from && days.added_to && days.added_from > days.added_to) errors.push(byId("catalogue-added-from"), byId("catalogue-added-to"))
  const years = {}
  for (const [id, name] of [["catalogue-year-from", "year_from"], ["catalogue-year-to", "year_to"]]) {
    const field = byId(id)
    const raw = field.value.trim()
    if (!raw && field.validity.badInput) {
      errors.push(field)
      continue
    }
    if (!raw) continue
    const year = Number(raw)
    if (!Number.isInteger(year) || year < minYear || year > maxYear) errors.push(field)
    else years[name] = year
  }
  if (years.year_from && years.year_to && years.year_from > years.year_to) errors.push(byId("catalogue-year-from"), byId("catalogue-year-to"))
  for (const [name, value] of Object.entries({ ...days, ...years })) params.set(name, String(value))
  const sort = byId("catalogue-sort").value
  if (sort && sort !== "added") params.set("sort", sort)
  return { params, errors }
}

function checkCatalogueForm() {
  const { params, errors } = readCatalogueForm()
  for (const id of ["catalogue-added-from", "catalogue-added-to", "catalogue-year-from", "catalogue-year-to"]) byId(id).removeAttribute("aria-invalid")
  for (const field of errors) field.setAttribute("aria-invalid", "true")
  setText(byId("catalogue-dates-error"), errors.length
    ? "Enter dates and years between " + minYear + " and " + maxYear + ", with the first no later than the second."
    : "")
  return { params, errors }
}

// A zero is a count, a value the server did not send is "Not recorded", a state this page does
// not know is "Unknown": the three look different.
function stageCount(value) {
  const number = count(value)
  return number === null ? missing("Not recorded") : numberFormat.format(number)
}

function renderCatalogueTotals(totals) {
  const section = byId("catalogue-totals")
  const list = byId("catalogue-stage-totals")
  list.replaceChildren()
  section.hidden = false
  if (!isObject(totals)) {
    catalogueCount = null
    byId("catalogue-count").replaceChildren(missing("The papers could not be counted."))
    section.hidden = true
    return
  }
  const items = count(totals.items)
  catalogueCount = totals.exact === true ? items : null
  const line = byId("catalogue-count")
  if (items === null) line.replaceChildren(missing("The papers could not be counted."))
  else if (totals.exact === true) setText(line, counted(items, "paper") + " match these filters.")
  else setText(line, "About " + counted(items, "paper") + " match these filters. This is an estimate: counting them exactly took too long.")
  if (!isObject(totals.stages)) {
    addFact(list, "Processing", missing("Counts per step are not available for an estimate."))
    return
  }
  for (const [stage, label, states] of catalogueStages) {
    const values = object(totals.stages[stage])
    const ul = element("ul", "stage-counts")
    for (const [state, words] of Object.entries(states)) {
      const li = element("li")
      li.append(stageCount(values[state]), " " + words.toLowerCase())
      ul.append(li)
    }
    for (const state of Object.keys(values)) {
      if (Object.hasOwn(states, state)) continue
      const li = element("li")
      li.append(stageCount(values[state]), " ", element("span", "badge-inline", "Unknown"))
      ul.append(li)
    }
    addFact(list, label, ul)
  }
}

function catalogueLabels(item) {
  const labels = itemLabels(item).filter(([label]) => label !== notCuratedLabel && label !== trialLabel)
  if (item.hidden === true || item.mark === "hidden") labels.push([hiddenLabel, ""])
  return labels
}

function catalogueCell(label, className) {
  const td = element("td", className)
  td.dataset.label = label
  return td
}

// A step's time as a day in this browser's time zone ("Added" stays a UTC day, as labelled).
function localDay(value) {
  const raw = text(value)
  const parsed = new Date(raw)
  return raw && !Number.isNaN(parsed.getTime()) ? localDayFormat.format(parsed) : ""
}

// One processing step as a short line; an unknown state says so.
function stageLine(stage, label, info) {
  const state = text(info?.state)
  const li = element("li", "chip " + (catalogueDone.has(state) ? "done" : catalogueWaiting.has(state) ? "wait" : "off"))
  li.dataset.stage = stage
  const reason = text(info?.reason)
  const number = (value) => count(value) === null ? "not recorded" : numberFormat.format(value)
  let words = ""
  if (stage === "downloaded") {
    words = { done: "Downloaded", no_text: "Downloaded, no abstract", text_removed: "Downloaded, text removed" }[state] ?? ""
  } else if (stage === "licence") {
    const licence = text(info?.licence)
    const open = info?.is_open_access === true ? "open access" : info?.is_open_access === false ? "not open access" : ""
    const extra = [licence, open].filter(Boolean).join(", ")
    // Who answered and when are recorded since December 2026; older checks show neither.
    const by = list(info?.by).map((name) => catalogueSources[text(name)]).filter(Boolean)
    const day = localDay(info?.at)
    words = {
      checked: "Licence checked" + (by.length ? " by " + by.join(" and ") : "") + (day ? " " + day : "") + (extra ? ": " + extra : ""),
      waiting: "Licence check waiting",
      not_checked: "Licence not checked",
      from_source: "Licence from the preprint server" + (licence ? ": " + licence : ""),
      not_applicable: "No licence check (trial registration)",
    }[state] ?? ""
  } else if (stage === "chunks") {
    const chunks = count(info?.count)
    const day = localDay(info?.at)
    words = {
      done: (chunks === null ? "Split into chunks" : "Split into " + counted(chunks, "chunk")) + (day ? ", " + day : ""),
      waiting: "Waiting to be split into chunks",
      not_kept: "Chunks not kept" + (catalogueGoneWords[reason] ? ": " + catalogueGoneWords[reason] : ""),
    }[state] ?? ""
  } else if (stage === "vectors") {
    const chunks = count(info?.chunks)
    const day = localDay(info?.at)
    const origin = object(info?.origin)
    const local = count(origin.local) ?? 0
    const hosted = count(origin.hosted) ?? 0
    const where = local && hosted ? "on this PC and by OpenRouter" : hosted ? "by OpenRouter" : local ? "on this PC" : ""
    const of = "Vectorised: " + number(info?.vectorised) + " of " + (chunks === null ? "? chunks" : counted(chunks, "chunk")) +
      (day ? ", " + day : "") + (where ? " (" + where + ")" : "")
    words = { all: of, some: of, none: of, no_chunks: "Not vectorised: no chunks yet" }[state] ?? ""
  } else if (stage === "summary") {
    const day = localDay(info?.at)
    const paused = pausedWords.get(reason)
    words = {
      written: "AI summary written" + (day ? " " + day : ""),
      refused: "AI summary refused by the checks" + (day ? " " + day : ""),
      waiting: "AI summary waiting" + (paused ? ", paused: " + paused : ""),
      skipped: "AI summary skipped" + (catalogueSkipWords[reason] ? ": " + catalogueSkipWords[reason] : ""),
      no_abstract: "No AI summary: no abstract",
      not_applicable: "No AI summary for trial registrations",
      not_kept: "AI summary removed" + (catalogueGoneWords[reason] ? ": " + catalogueGoneWords[reason] : ""),
    }[state] ?? ""
  } else if (stage === "searchable") {
    words = state === "yes" ? "Searchable"
      : state === "no" ? "Not searchable" + (catalogueSearchWords[reason] ? ": " + catalogueSearchWords[reason] : "") : ""
  }
  if (words) li.textContent = words
  else li.append(label + ": ", element("span", "badge-inline", "Unknown"))
  return li
}

// Authors (the first and "et al."), or a trial's sponsor, then the journal or preprint server.
// Never read yet (null) and read with nothing listed ([]) look different.
function responsibleLines(item) {
  const who = object(item.responsible)
  const lines = []
  const line = (content) => {
    const node = element("span", "responsible-line")
    node.append(content)
    lines.push(node)
  }
  // `details_state`: the source returned the record (found, none_listed), did not return it
  // (not_found), or was not asked yet (null).
  const state = text(who.details_state)
  const none = (words) => missing(state === "not_found" ? "Not found at the source"
    : state === "found" || state === "none_listed" ? words : "Not recorded")
  if (item.kind === "trial") {
    const sponsor = text(who.sponsor)
    line(sponsor ? "Sponsor: " + sponsor : none("No sponsor listed"))
  } else {
    const names = Array.isArray(who.authors) ? who.authors.map(text).filter(Boolean) : []
    line(names.length ? names[0] + (names.length > 1 ? " et al." : "") : none("No authors listed"))
  }
  const journal = text(who.journal)
  const server = serverWords[text(who.preprint_server).toLowerCase()] ?? text(who.preprint_server)
  if (journal) line(journal)
  if (server) line("Preprint server: " + server)
  if (!journal && !server && item.kind !== "trial") line(missing("Journal not recorded"))
  return lines
}

function catalogueRow(item) {
  itemTitles.set(item.item_id, itemTitle(item))
  const row = element("tr")
  row.dataset.item = item.item_id
  const title = catalogueCell("Title", "catalogue-paper")
  title.append(openButton(item))
  const labels = catalogueLabels(item)
  catalogueLabelsSeen.push(...labels.map(([label]) => label))
  if (labels.length) title.append(badgeList(labels))

  const source = object(item.source)
  const origin = text(source.origin)
  const kind = catalogueCell("Kind and source")
  const pills = element("ul", "pills")
  pills.setAttribute("aria-label", "Kind and source")
  pills.append(element("li", "", kindWords[item.kind] ?? (text(item.kind) || "Unknown kind")))
  pills.append(element("li", "", catalogueSources[origin] ?? (origin || "Source not recorded")))
  kind.append(pills)
  const links = sourceLinks(source)
  kind.append(links.length ? sourceList(links) : missing("No source link"))

  const responsible = catalogueCell("Responsible")
  responsible.append(...responsibleLines(item))

  const published = catalogueCell("Published")
  const day = formatDay(item.published_date)
  published.append(day || missing("No date"))
  const added = catalogueCell("Added")
  const addedDay = /^\d{4}-\d{2}-\d{2}/.test(text(item.added_at)) ? formatDay(text(item.added_at).slice(0, 10)) : ""
  added.append(addedDay || missing("Not recorded"))

  const processing = catalogueCell("Processing")
  const steps = element("ul", "chips")
  steps.setAttribute("aria-label", "Processing")
  const stages = object(item.processing)
  for (const [stage, label] of catalogueStages) steps.append(stageLine(stage, label, stages[stage]))
  processing.append(steps)

  row.append(title, kind, responsible, published, added, processing)
  return row
}

function catalogueShowing() {
  if (!catalogueShown) return ""
  return catalogueCount !== null && catalogueCount >= catalogueShown
    ? "Showing " + numberFormat.format(catalogueShown) + " of " + counted(catalogueCount, "paper") + "."
    : "Showing " + counted(catalogueShown, "paper") + "."
}

async function loadCatalogue(more = false) {
  if (!more) {
    const { params, errors } = checkCatalogueForm()
    if (errors.length) {
      errors[0].focus()
      return
    }
    catalogueParams = params.toString()
    catalogueCursor = null
  }
  catalogueStarted = true
  catalogueLastMore = more
  const token = ++catalogueToken
  const params = new URLSearchParams(catalogueParams)
  if (more && catalogueCursor) params.set("cursor", catalogueCursor)
  const query = params.toString()
  const rows = byId("catalogue-rows")
  const button = byId("catalogue-more")
  byId("catalogue-retry").hidden = true
  setText(byId("catalogue-error"), "")
  setText(byId("catalogue-status"), more ? "Loading more papers…" : "Loading papers…")
  rows.setAttribute("aria-busy", "true")
  button.setAttribute("aria-disabled", "true")
  let data
  try {
    data = await request(apiPath + "/library/items" + (query ? "?" + query : ""))
    if (data.enabled !== false && !Array.isArray(data.items)) throw Object.assign(new Error("Unreadable answer"), { unreadable: true })
  } catch (error) {
    if (token !== catalogueToken) return
    rows.removeAttribute("aria-busy")
    button.removeAttribute("aria-disabled")
    setText(byId("catalogue-status"), "")
    const kind = problem(error)
    const refused = error.status === 422
    if (error.status === 503 && error.body?.research === "list_timeout") {
      setText(byId("catalogue-error"), "Listing papers with these filters took too long. Narrow the filters, for example by source, kind or added dates, then show the papers again.")
      byId("catalogue-retry").hidden = false
      return
    }
    setText(byId("catalogue-error"), refused
      ? (error.body?.code === "cursor-stale"
        ? "The list changed since it was loaded. Show the papers again to start from the top."
        : "The list could not be shown with these filters. Change them and try again.")
      : "The library list could not be loaded. " + problemText[kind])
    byId("catalogue-retry").hidden = refused || isSetup(kind)
    return
  }
  if (token !== catalogueToken) return
  rows.removeAttribute("aria-busy")
  button.removeAttribute("aria-disabled")
  if (data.enabled === false) {
    setText(byId("catalogue-status"), "")
    setText(byId("catalogue-error"), problemText.disabled)
    return
  }
  const items = data.items.filter((item) => isObject(item) && validId(item.item_id))
  if (!more) {
    rows.replaceChildren()
    catalogueShown = 0
    catalogueLabelsSeen = []
    renderCatalogueTotals(data.totals)
  }
  const added = items.map(catalogueRow)
  rows.append(...added)
  catalogueShown += added.length
  catalogueCursor = text(data.next_cursor) || null
  button.hidden = catalogueCursor === null
  byId("catalogue-table").hidden = catalogueShown === 0
  const empty = byId("catalogue-empty")
  empty.hidden = catalogueShown > 0
  setText(empty, catalogueParams
    ? "No papers match these filters. Try fewer filters."
    : "The library is empty: no daily update has stored a paper yet.")
  byId("catalogue-key").replaceChildren(...[labelKey(catalogueLabelsSeen)].filter(Boolean))
  setText(byId("catalogue-status"), catalogueShowing() || "No papers to show.")
  // After "Load more", keyboard focus moves to the first new paper.
  if (more && added.length) added[0].querySelector(".item-open")?.focus()
}

function clearCatalogueForm() {
  byId("catalogue-form").reset()
  checkCatalogueForm()
  loadCatalogue(false)
}

// ----- Tabs: Search and topics, Library list -----

// WAI-ARIA tabs with manual activation, as on the System page. The address names the tab
// (#search, #library), so a link can open either and Back returns to the one shown before.
const researchTabs = [
  { hash: "search", tab: byId("tab-search"), panel: byId("panel-search") },
  { hash: "library", tab: byId("tab-library"), panel: byId("panel-library") },
]

function currentResearchTab() {
  let name = ""
  try {
    name = decodeURIComponent(location.hash.slice(1))
  } catch { /* An unreadable address shows the first tab. */ }
  return researchTabs.find((entry) => entry.hash === name) ?? researchTabs[0]
}

function selectResearchTab(entry) {
  const shown = !byId("research-tabs").hidden
  const focusInside = researchTabs.some((item) => item !== entry && item.panel.contains(document.activeElement))
  for (const item of researchTabs) {
    const selected = item === entry
    item.tab.setAttribute("aria-selected", String(selected))
    item.tab.tabIndex = selected ? 0 : -1
    // The search panel holds the set-up and error states' layout, which keeps its own hidden.
    item.panel.hidden = !selected || (item.hash === "library" && !shown)
  }
  if (focusInside) entry.tab.focus()
  if (entry.hash === "library" && shown && !catalogueStarted) loadCatalogue(false)
  if (entry.hash === "search") scheduleLibrary()
}

function showTabs(on) {
  byId("research-tabs").hidden = !on
  selectResearchTab(on ? currentResearchTab() : researchTabs[0])
}

function startTabs() {
  for (const entry of researchTabs) {
    entry.tab.addEventListener("click", () => {
      if (entry.tab.getAttribute("aria-selected") === "true") return
      history.pushState(null, "", "#" + entry.hash)
      selectResearchTab(entry)
    })
  }
  byId("research-tabs").addEventListener("keydown", (event) => {
    const index = researchTabs.findIndex((item) => item.tab === document.activeElement)
    if (index < 0 || event.altKey || event.ctrlKey || event.metaKey) return
    const last = researchTabs.length - 1
    const next = event.key === "ArrowRight" ? (index + 1) % researchTabs.length
      : event.key === "ArrowLeft" ? (index + last) % researchTabs.length
        : event.key === "Home" ? 0
          : event.key === "End" ? last : -1
    if (next < 0) return
    event.preventDefault()
    researchTabs[next].tab.focus()
  })
  const follow = () => {
    if (!byId("research-tabs").hidden) selectResearchTab(currentResearchTab())
  }
  window.addEventListener("popstate", follow)
  window.addEventListener("hashchange", follow)
  catalogueStageOptions()
  byId("catalogue-form").addEventListener("submit", (event) => {
    event.preventDefault()
    loadCatalogue(false)
  })
  byId("catalogue-clear").addEventListener("click", clearCatalogueForm)
  byId("catalogue-more").addEventListener("click", () => {
    if (byId("catalogue-more").getAttribute("aria-disabled") !== "true") loadCatalogue(true)
  })
  byId("catalogue-retry").addEventListener("click", () => loadCatalogue(catalogueLastMore))
}

// ----- Research chat (research_chat.js) -----

// research_chat.js is a separate classic script; a hook is called only if it loaded.
function notifyChat(name) {
  const hook = globalThis[name]
  if (typeof hook === "function") hook()
}

function startChat() {
  if (typeof globalThis.chatStart === "function") {
    globalThis.chatStart()
    return
  }
  byId("chat-compose").hidden = true
  const note = byId("chat-unavailable")
  note.hidden = false
  setText(note, "The research chat could not be loaded on this page. Search still works on this PC.")
}

// ----- Start -----

function start() {
  const params = new URLSearchParams(location.search)
  const topic = params.get("topic")
  if (topic && topicPattern.test(topic)) initialTopic = topic
  else if (topic) setText(byId("recent-topic"), "The topic in the address is not a recognised topic.")

  byId("search-form").addEventListener("submit", submitSearch)
  byId("search-q").addEventListener("input", () => {
    if (byId("search-q").value.trim()) setQueryError("")
  })
  byId("search-form").addEventListener("change", () => notifyChat("chatFiltersChanged"))
  byId("page-retry").addEventListener("click", () => loadPage(true))
  byId("results-retry").addEventListener("click", runSearch)
  byId("item-back").addEventListener("click", () => closeItem(true))
  byId("item-retry").addEventListener("click", () => openItemId && openItem(openItemId, itemOrigin))
  byId("topics-retry").addEventListener("click", loadTopics)
  byId("recent-retry").addEventListener("click", () => selectedTopic && loadRecent(selectedTopic))
  byId("recent-search").addEventListener("click", () => {
    if (selectedTopic) byId("filter-topic").value = selectedTopic
    notifyChat("chatFiltersChanged")
    byId("search-q").focus()
  })
  byId("mine-toggle").addEventListener("click", toggleMine)
  byId("status-refresh").addEventListener("click", () => refreshStatus(true))
  byId("library-refresh").addEventListener("click", () => loadLibrary(true))
  document.addEventListener("visibilitychange", libraryVisibility)
  startTabs()
  startChat()
  loadPage(false)
}

start()
