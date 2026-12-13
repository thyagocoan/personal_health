"use strict"

// Research chat, Phase A (HEALTH_PAGE_AND_CHAT.md section 7): follow-up questions about public
// research, on the Research page in place of the Ask AI panel. Loaded before research_ui.js,
// whose helpers (element, text, request, readForm, status and the item labels) it uses when its
// functions run; research_ui.js calls chatStart() once the page has its elements.
//
// The conversation lives only in the variables below: nothing is written to browser storage,
// cookies, the address or history.state, and a reload, close or navigation ends it. Each turn is
// sent only after its own "check what will be sent" step. Every server string is written with
// textContent. Phase B (sharing your own data) is not built, so `owner_data` is always null and
// the page has no sharing controls.

const chatTimeout = 150000
const chatDefaultMaxTurns = 8
// The answer step receives the drafted sentences of the newest 4 earlier turns that were sent
// (api/research/chat.py FULL_HISTORY_TURNS); older ones go with their question only.
const chatFullHistoryTurns = 4
// Turn states whose question went to the model (chat.SENT_STATES); refused ones never leave.
const chatSentStates = new Set(["answered", "insufficient", "rejected"])
const chatStates = new Set(["answered", "insufficient", "personal_question", "decision_question", "rejected"])
// The heading of each outcome. The body is always the server's own fixed text (CH-1).
const chatHeadings = {
  insufficient: "No answer drafted",
  personal_question: "Not answered: a question about one person's health",
  decision_question: "Not answered: a question asking for a clinical decision",
  rejected: "AI draft withheld",
}
// The consent text of the first question (ask.ASK_NOTICE, the same as Ask AI's).
const chatFirstNotice = "Your question and up to 30 public abstracts will be sent to OpenRouter and then to a model provider with a zero-data-retention policy, which this PC cannot verify. Do not include your own results, conditions, symptoms, medicines, age, dates or names, or anyone else's. The check on this PC catches common patterns only. The answer is drafted by AI, is not checked by a person and is not advice. This PC keeps only the time, models, cost, question length and the list of papers sent."
const chatFollowNotice = "As with the first question, this goes to OpenRouter and then to a model provider with a zero-data-retention policy, together with the earlier questions and answer sentences listed here. The same rules apply: no personal details, and the answer is drafted by AI, is not checked by a person and is not advice."
const chatOffText = "The research chat is switched off. While it is off, this page sends nothing to OpenRouter. It can be switched on in this PC’s research settings. Search still works on this PC."
const chatMissingText = "The research chat is not available on this PC yet. Search still works on this PC."
const chatSharedMonth = "The monthly limit is shared with the daily paper summaries."
const chatCapWords = {
  "questions-daily-cap": "today’s questions limit",
  "questions-monthly-cap": "this month’s questions limit",
  "monthly-cap": "this month’s limit for all research AI",
}
const chatHedge = "No answer was drafted. Your question may already have been sent to OpenRouter."
// EXT-18: shown above a turn whose response has `notices` containing "medicine"
// (ask.MEDICINE_NOTICE_TEXT; a static test keeps them equal).
const chatMedicineNotice = "This question mentions a medicine or supplement. Any change to it is for you and your clinician to decide."
// A 503 `medicine_list_unavailable` (ask.MEDICINE_LIST_UNAVAILABLE): the pre-send check fails closed.
const chatMedicineListText = "Nothing was sent. Your medicines list could not be read on this PC, and every question is checked against it before it is sent. Try again once the Medicines page loads."
// Progress shown while a turn runs. The server reports only the finished turn, so these advance
// on a timer (design 7.2) and the note under them says so.
const chatProgress = [
  [0, "checking the question"],
  [1500, "searching this PC"],
  [6000, "ranking papers"],
  [15000, "writing a draft"],
]
const chatUtcFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" })

let chatConversation = ""
let chatTurns = []
let chatBusy = false
let chatEnded = ""
let chatServerReasons = []
let chatOffByServer = false
let chatBudget = null
let chatProgressTimers = []
let chatStarted = false

// ----- Conversation state (page memory only) -----

function chatNewId() {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return "c-" + [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("")
}

function chatMaxTurns() {
  const value = status?.chat?.max_turns
  return Number.isInteger(value) && value >= 1 && value <= chatDefaultMaxTurns ? value : chatDefaultMaxTurns
}

// The question exactly as it will be sent: the server trims it and joins runs of spaces.
function chatQuestion() {
  return byId("chat-q").value.normalize("NFC").trim().split(/\s+/).filter(Boolean).join(" ")
}

// Earlier turns as the server signed them, re-sent with every follow-up (design 7.5).
function chatHistory() {
  return chatTurns.map((entry) => ({
    turn: entry.turn,
    q: entry.q,
    state: entry.state,
    sentences: entry.sentences,
    cited: entry.cited,
    token: entry.token,
  }))
}

// What of the earlier turns goes to OpenRouter with the next question (api/research/chat.py
// build_expand_messages and build_answer_messages): the questions of turns that were sent, and
// the drafted sentences of the newest four of them.
function chatOutgoingHistory() {
  const sent = chatTurns.filter((entry) => chatSentStates.has(entry.state))
  const full = new Set(sent.slice(-chatFullHistoryTurns).map((entry) => entry.turn))
  return {
    questions: sent.map((entry) => entry.q),
    sentences: sent.filter((entry) => full.has(entry.turn)).flatMap((entry) => entry.sentences.map((sentence) => text(sentence?.text)).filter(Boolean)),
    refused: chatTurns.length - sent.length,
  }
}

// ----- Availability and the budget (design 7.4) -----

function chatAvailability() {
  if (!status) return { shown: false, text: "The research chat is unavailable until the research status loads.", off: true }
  if (chatOffByServer || status.chat?.enabled === false) return { shown: false, text: chatOffText, off: true }
  if (!isObject(status.chat) || status.chat.enabled !== true) return { shown: false, text: chatMissingText, off: true }
  return { shown: true, text: "", off: false }
}

function chatMicros(value) {
  const number = amount(value)
  return Number.isFinite(number) && number >= 0 ? Math.round(number * 1e6) : null
}

function chatResetText(value) {
  const parsed = new Date(text(value))
  if (Number.isNaN(parsed.getTime())) return ""
  return formatTime(value) + " (" + chatUtcFormat.format(parsed) + " UTC)"
}

// The figures of the budget indicator, or null when the spend was not reported in full.
function chatBudgetFigures(spend, worstValue) {
  if (!isObject(spend)) return null
  const figures = {
    today: chatMicros(spend.questions_today_usd),
    dailyCap: chatMicros(spend.questions_daily_cap_usd),
    questionsMonth: chatMicros(spend.questions_month_usd),
    questionsMonthCap: spend.questions_monthly_cap_usd == null ? null : chatMicros(spend.questions_monthly_cap_usd),
    month: chatMicros(spend.month_usd),
    monthCap: chatMicros(spend.monthly_cap_usd),
    worst: worstValue == null ? null : chatMicros(worstValue),
  }
  for (const key of ["today", "dailyCap", "month", "monthCap"]) if (figures[key] === null) return null
  if (spend.questions_monthly_cap_usd != null && (figures.questionsMonthCap === null || figures.questionsMonth === null)) return null
  const daily = figures.dailyCap - figures.today
  const monthly = figures.monthCap - figures.month
  const questionsMonthly = figures.questionsMonthCap === null ? Infinity : figures.questionsMonthCap - figures.questionsMonth
  // The smallest of the daily, questions-month and month remainders.
  const remaining = Math.max(0, Math.min(daily, monthly, questionsMonthly))
  const resetsAt = daily <= Math.min(monthly, questionsMonthly) ? spend.day_resets_at : spend.month_resets_at
  return { ...figures, remaining, monthlyLeft: monthly, resetsAt }
}

function chatSetBudget(spend, worst) {
  chatBudget = { spend, worst, figures: chatBudgetFigures(spend, worst) }
}

function chatUsd(micros) {
  return money(micros / 1e6)
}

function chatMeter(spent, cap) {
  const bar = element("span", "chat-meter")
  bar.setAttribute("aria-hidden", "true")
  const fill = element("span")
  const share = cap > 0 ? Math.min(1, spent / cap) : 1
  fill.style.width = (share * 100).toFixed(1) + "%"
  bar.append(fill)
  return bar
}

// A missing price list is waited out like a budget pause, not fixed by the owner (HS review S6).
const chatPriceListText = "Questions cannot be sent right now: this PC cannot work out the most a question can cost, because the price list is not available."

// Why Send cannot be used because of the budget, or "".
function chatBudgetBlock() {
  if (chatBudget?.worst == null) {
    return status?.ai?.ask_configured === false
      ? "Questions cannot be sent: this PC has no OpenRouter key for questions yet."
      : chatPriceListText
  }
  return chatBudgetPaused()
}

// The pause line while the spending limit leaves less than one question's worst-case cost, or
// "". A pause is not something the owner can fix, so it is never shown as a problem (HS-FIX-1 S1).
function chatBudgetPaused() {
  const figures = chatBudget?.figures
  if (chatBudget?.worst == null || !figures || figures.worst === null) return ""
  if (figures.remaining < figures.worst) {
    const reset = chatResetText(figures.resetsAt)
    return "Questions are paused" + (reset ? " until " + reset : "") + ". The spending limit leaves less than one question’s worst-case cost."
  }
  return ""
}

function chatRenderBudget() {
  const lines = byId("chat-budget-lines")
  const note = byId("chat-budget-note")
  const figures = chatBudget?.figures
  lines.replaceChildren()
  byId("chat-budget-shared").hidden = true
  if (!figures) {
    setText(note, "The question budget was not reported. The spending limits still apply on this PC.")
    return
  }
  const line = (label, spent, cap) => {
    const row = element("div")
    const value = element("dd")
    value.append(element("span", "chat-figure", chatUsd(spent) + " of " + chatUsd(cap)), chatMeter(spent, cap))
    row.append(element("dt", "", label), value)
    lines.append(row)
  }
  line("Questions today", figures.today, figures.dailyCap)
  line("This month (all research AI)", figures.month, figures.monthCap)
  if (figures.questionsMonthCap !== null) line("Questions this month", figures.questionsMonth, figures.questionsMonthCap)
  const blocked = chatBudgetBlock()
  if (blocked) setText(note, blocked)
  else if (figures.worst === null || figures.worst === 0) setText(note, "")
  else {
    const more = Math.floor(figures.remaining / figures.worst)
    setText(note, "This question can cost up to " + chatUsd(figures.worst) + ", so at least " + counted(more, "more question") +
      (more === 1 ? " fits" : " fit") + " within the spending limits now.")
  }
  byId("chat-budget-shared").hidden = !(figures.monthlyLeft < 3e6)
}

// ----- Rendering the panel -----

function chatRender() {
  const availability = chatAvailability()
  const note = byId("chat-unavailable")
  note.hidden = availability.shown
  note.classList.toggle("is-off", availability.off)
  setText(note, availability.text)
  byId("chat-compose").hidden = !availability.shown
  byId("chat-empty").hidden = chatTurns.length > 0 || !availability.shown
  if (!availability.shown && !byId("chat-review").hidden) byId("chat-review").hidden = true
  const turn = chatTurns.length + 1
  const max = chatMaxTurns()
  setText(byId("chat-q-label"), chatTurns.length
    ? "Your follow-up question (question " + Math.min(turn, max) + " of at most " + max + ")"
    : "Your question")
  if (availability.shown) chatRenderBudget()
  const limit = chatLimitText()
  // A conversation that cannot continue is explained once, in the error line.
  setText(byId("chat-limit"), chatEnded ? "" : limit)
  const check = byId("chat-check")
  if (chatEnded || limit || chatBusy || chatBudgetPaused()) check.setAttribute("aria-disabled", "true")
  else check.removeAttribute("aria-disabled")
  const fresh = byId("chat-new")
  if (chatTurns.length || chatEnded) fresh.removeAttribute("aria-disabled")
  else fresh.setAttribute("aria-disabled", "true")
  chatUpdateReview()
}

function chatLimitText() {
  const max = chatMaxTurns()
  return chatTurns.length >= max
    ? "This conversation has reached its limit of " + counted(max, "question") + ". Start a new conversation to ask more."
    : ""
}

// Problems this page can see before anything is sent; the server's pre-send check for personal
// details runs when Send is pressed and answers 422 without sending anything.
function chatLocalFindings(q, form, errors) {
  const findings = []
  if (!q) findings.push("Type a question in the box above.")
  if (form.mine) findings.push("The topic filter under Search is set to My tests. The chat never uses it, because the papers it picks would show which tests are in your records. Choose All topics or a single topic.")
  if (errors.length) findings.push("Fix the year filters under Search first.")
  const limit = chatEnded || chatLimitText()
  if (limit) findings.push(limit)
  const blocked = chatBudgetBlock()
  if (blocked) findings.push(blocked)
  return findings
}

function chatPreviewList(items) {
  const ol = element("ol", "chat-preview-list")
  for (const item of items) ol.append(element("li", "", item))
  return ol
}

function chatUpdateReview() {
  const review = byId("chat-review")
  if (review.hidden) return
  const q = chatQuestion()
  const { form, errors } = readForm()
  const first = chatTurns.length === 0
  setText(byId("chat-review-title"), first ? "This will be sent to OpenRouter" : "This follow-up will be sent to OpenRouter")
  setText(byId("chat-notice"), first ? chatFirstNotice : chatFollowNotice)
  const preview = byId("chat-preview")
  preview.replaceChildren()
  const question = element("span")
  question.append(q ? q : missing("No question typed"))
  if (q) question.append(element("span", "hint", " (" + counted(q.length, "character") + ")"))
  addFact(preview, first ? "Your question" : "Your new question", question)
  addFact(preview, "Filters", describeFilters(form))
  if (!first) {
    const earlier = chatOutgoingHistory()
    addFact(preview, "Earlier questions sent with it", earlier.questions.length
      ? chatPreviewList(earlier.questions)
      : missing("None: no earlier question in this conversation was sent"))
    if (earlier.sentences.length) {
      const details = element("details", "chat-preview-sentences")
      details.append(element("summary", "", counted(earlier.sentences.length, "AI-drafted sentence") + " from earlier answers"), chatPreviewList(earlier.sentences))
      addFact(preview, "Earlier answers sent with it", details)
    } else {
      addFact(preview, "Earlier answers sent with it", missing("None"))
    }
    if (earlier.refused) {
      addFact(preview, "Not sent", counted(earlier.refused, "earlier question") + " that this PC did not answer " +
        (earlier.refused === 1 ? "stays" : "stay") + " on this PC.")
    }
  }
  addFact(preview, "Public papers", first
    ? "Titles and the start of the abstracts of up to 30 papers found by a search on this PC, for ranking, and up to 8 abstracts for the answer. Which papers were sent is listed with the answer."
    : "Titles and the start of the abstracts of up to 30 papers found by a search on this PC, together with up to 12 papers cited earlier in this conversation, for ranking, and up to 8 abstracts for the answer. Which papers were sent is listed with the answer.")
  const model = object(status?.model)
  const models = [...new Set([text(model.expand), text(model.rerank), text(model.answer)].filter(Boolean))]
  addFact(preview, "Sent to", "OpenRouter (openrouter.ai), then a model provider with a zero-data-retention policy" + (models.length ? ". Models: " + models.join(", ") : ""))

  const local = chatLocalFindings(q, form, errors)
  // A budget pause or a missing price list is waited out, not fixed: alone it gets a calm summary
  // (HS-FIX-1 S1, HS review S6). With other findings, only those are listed to fix; the wait
  // stays in the budget note above.
  const paused = chatBudgetPaused()
  const waitOnly = new Set([paused, chatPriceListText].filter((finding) => finding && local.includes(finding)))
  const fixable = local.filter((finding) => !waitOnly.has(finding))
  const findings = fixable.length ? fixable : local.length ? local : chatServerReasons
  byId("chat-check-list").replaceChildren(...findings.map((finding) => element("li", "", finding)))
  const summary = byId("chat-check-summary")
  summary.classList.toggle("problem", fixable.length > 0 || (!local.length && chatServerReasons.length > 0))
  setText(summary, fixable.length
    ? "Not ready to send. Fix " + (fixable.length === 1 ? "this:" : "these " + fixable.length + " things:")
    : local.length
      ? (paused ? "Nothing can be sent now. Questions are paused until the limit resets:" : "Nothing can be sent now:")
      : chatServerReasons.length
        ? "The check on this PC found:"
        : "Read your question once more. When you press Send, this PC checks it first; if the check finds something personal, nothing is sent.")
  const send = byId("chat-send")
  if (local.length || chatServerReasons.length || chatBusy) send.setAttribute("aria-disabled", "true")
  else send.removeAttribute("aria-disabled")
}

function chatOpenReview() {
  if (byId("chat-check").getAttribute("aria-disabled") === "true" || chatBusy) return
  if (!chatQuestion()) {
    setText(byId("chat-q-error"), "Type your question first, then check what will be sent.")
    byId("chat-q").setAttribute("aria-invalid", "true")
    byId("chat-q").focus()
    return
  }
  chatServerReasons = []
  setText(byId("chat-error"), "")
  byId("chat-review").hidden = false
  chatUpdateReview()
  byId("chat-review-title").focus()
}

function chatCancelReview() {
  byId("chat-review").hidden = true
  chatServerReasons = []
  setText(byId("chat-error"), "")
  byId("chat-check").focus()
}

// ----- Sending a turn -----

function chatStartProgress(turn) {
  chatStopProgress()
  byId("chat-progress-note").hidden = false
  for (const [delay, words] of chatProgress) {
    chatProgressTimers.push(setTimeout(() => {
      setText(byId("chat-status"), "Question " + turn + ": " + words + "… This can take up to two minutes.")
    }, delay))
  }
}

function chatStopProgress() {
  for (const timer of chatProgressTimers) clearTimeout(timer)
  chatProgressTimers = []
  byId("chat-progress-note").hidden = true
}

// The reasons of a 422 `presend_blocked`, each once, with the question they belong to. The
// matched text is never shown or sent back.
function chatPresendReasons(body) {
  const reasons = []
  const current = chatTurns.length + 1
  for (const check of list(body?.checks)) {
    const message = text(check?.message)
    if (!message) continue
    const turn = Number.isInteger(check?.turn) ? check.turn : current
    const line = turn === current ? message : "Earlier question " + turn + ": " + message
    if (!reasons.includes(line)) reasons.push(line)
  }
  return reasons
}

// Whether anything left this PC, from the server's `sent` (review F18 and CHAT-03 m4). Without
// it the page keeps the hedge.
function chatSentLine(body) {
  if (body?.sent === false) return "Nothing was sent."
  if (body?.sent === true) return "Your question was sent to OpenRouter, but no answer was drafted."
  return chatHedge
}

// The message for a failed turn. 400, 403, 409, 413 and 422 are refused before anything is sent
// (api/research/chat.py); for the rest the server's `sent` decides.
function chatErrorText(error) {
  const body = object(error?.body)
  const code = text(body.research)
  const detailCode = text(body.code)
  if (error?.status === 400) {
    if (detailCode === "mine-not-allowed") return "Nothing was sent. The chat never uses the My tests filter. Choose All topics or a single topic under Search."
    if (detailCode === "ask-one-topic-max") return "Nothing was sent. The chat accepts one topic at most. Choose a single topic or All topics under Search."
    if (detailCode === "q-length") return "Nothing was sent. The question must be 1 to 300 characters long."
    return "Nothing was sent. The question or filters could not be used. Check them and try again."
  }
  if (error?.status === 403) {
    if (code === "chat_off") return "Nothing was sent. The research chat is switched off in this PC’s research settings."
    if (code === "consent_required") return "Nothing was sent. The request did not carry your confirmation. Check what will be sent and press Send again."
    if (code === "owner_data_off" || code === "sharing_stopped") return "Nothing was sent. Sharing your own health data with the chat is not available."
    return "Nothing was sent. The dashboard on this PC refused the request."
  }
  if (error?.status === 409 && code === "turn_limit") {
    const max = Number.isInteger(body.max_turns) ? body.max_turns : chatMaxTurns()
    return "Nothing was sent. This conversation has reached its limit of " + counted(max, "question") + ". Start a new conversation to ask more."
  }
  if (error?.status === 409) return "Nothing was sent. This conversation can no longer continue, for example because the dashboard on this PC restarted. Start a new conversation."
  if (error?.status === 413) return "Nothing was sent. This conversation is now too long to send with another question. Start a new conversation."
  if (error?.status === 422) return text(body.message) || "Nothing was sent. Edit the question and ask again."
  if (error?.status === 429 || code === "ai_cap_reached") {
    const cap = chatCapWords[text(body.cap)] ?? "a spending limit"
    const reset = chatResetText(body.resets_at)
    return "Questions stopped because " + cap + " was reached. " + chatSentLine(body) +
      (reset ? " Questions can be sent again after " + reset + "." : "") + " Search still works on this PC."
  }
  if (error?.status === 502 || error?.status === 504) {
    const usd = amount(object(body.cost).usd)
    const cost = body.sent === true && Number.isFinite(usd) && usd > 0 ? " Cost so far: " + money(usd, 4) + "." : ""
    const lead = error.status === 504 ? "OpenRouter did not answer in time. " : "OpenRouter could not complete the answer. "
    return lead + chatSentLine(body) + cost
  }
  if (error?.status === 503) {
    if (code === "ai_unavailable") return "The research chat is unavailable right now. " + chatSentLine(body) + " Search still works on this PC."
    if (code === "medicine_list_unavailable") return chatMedicineListText
    if (code === "store-unavailable" && storageReasons.has(text(body.storage))) return problemText[text(body.storage)] + " " + chatSentLine(body)
    return "The research library on this PC is unavailable right now. " + chatSentLine(body) + " Try again in a few minutes."
  }
  if (error?.unreadable) return "The dashboard sent an answer this page could not read, so none of it is shown. Your question may have reached OpenRouter."
  if (error?.name === "TimeoutError" || error?.name === "AbortError") return "No answer arrived in time. Your question may have reached OpenRouter."
  if (error?.status) return "The chat did not finish. Your question may have reached OpenRouter."
  return "The connection to the dashboard on this PC failed. Your question may have reached OpenRouter."
}

// A 200 answer this page can show and re-send: the expected turn, a known state, a token and,
// for an answer, sentences that each cite a listed paper. Anything else is not shown.
function chatReadable(data, turn) {
  if (!isObject(data) || data.turn !== turn || !chatStates.has(data.state) || typeof data.token !== "string" || !data.token) return false
  if (!Array.isArray(data.sentences) || !Array.isArray(data.cited)) return false
  if (data.state !== "answered") return Boolean(text(data.text))
  const ids = new Set(list(data.citations).filter((item) => isObject(item) && validId(item.item_id)).map((item) => item.item_id))
  return Boolean(text(data.label)) && data.sentences.length > 0 && data.sentences.every((sentence) =>
    text(sentence?.text) && list(sentence?.citations).length > 0 && list(sentence.citations).every((id) => ids.has(id)))
}

async function chatSend() {
  if (chatBusy) return
  const send = byId("chat-send")
  if (send.getAttribute("aria-disabled") === "true") {
    byId("chat-q").focus()
    return
  }
  const q = chatQuestion()
  const { form, errors } = readForm()
  if (chatLocalFindings(q, form, errors).length) return
  const filters = askFilters(form)
  const turn = chatTurns.length + 1
  const body = {
    conversation: chatConversation,
    turn,
    q,
    filters: Object.keys(filters).length ? filters : null,
    history: chatHistory(),
    consent: true,
    owner_data: null,
  }
  chatBusy = true
  chatRender()
  send.setAttribute("aria-busy", "true")
  setText(byId("chat-error"), "")
  chatStartProgress(turn)
  let data
  try {
    data = await request(apiPath + "/chat", jsonOptions("POST", body), chatTimeout)
  } catch (error) {
    chatFinishBusy()
    chatFailed(error)
    return
  }
  chatFinishBusy()
  if (!chatReadable(data, turn)) {
    setText(byId("chat-status"), "")
    setText(byId("chat-error"), chatErrorText({ unreadable: true }))
    chatRender()
    byId("chat-review-title").focus()
    refreshStatus(false)
    return
  }
  const entry = {
    turn,
    q,
    state: data.state,
    sentences: data.sentences,
    cited: data.cited,
    token: data.token,
    view: data,
  }
  chatTurns.push(entry)
  if (isObject(data.spend)) chatSetBudget(data.spend, data.turn_worst_case_usd ?? chatBudget?.worst ?? null)
  byId("chat-review").hidden = true
  chatServerReasons = []
  byId("chat-q").value = ""
  const node = chatTurnNode(entry)
  byId("chat-log").append(node)
  chatRender()
  setText(byId("chat-status"), "Question " + turn + " finished: " + chatAnnouncement(data).replace(/\.$/, "") + ".")
  node.querySelector(".chat-answer-title").focus()
  refreshStatus(false)
}

function chatFinishBusy() {
  chatBusy = false
  chatStopProgress()
  byId("chat-send").removeAttribute("aria-busy")
}

function chatFailed(error) {
  setText(byId("chat-status"), "")
  const body = object(error?.body)
  if (error?.status === 422 && text(body.research) === "presend_blocked") {
    const reasons = chatPresendReasons(body)
    chatServerReasons = reasons.length ? reasons : ["The check on this PC found something that looks personal."]
    setText(byId("chat-error"), chatErrorText(error))
    chatRender()
    byId("chat-review-title").focus()
    return
  }
  const message = chatErrorText(error)
  if (error?.status === 409 || error?.status === 413) chatEnded = message
  if (error?.status === 403 && text(body.research) === "chat_off") chatOffByServer = true
  // A spending limit reached is a neutral state, not an error alert (HS-FIX-1 N1).
  if (error?.status === 429 || text(body.research) === "ai_cap_reached") setText(byId("chat-status"), message)
  else setText(byId("chat-error"), message)
  if (chatEnded || chatOffByServer) byId("chat-review").hidden = true
  chatRender()
  if (chatEnded) byId("chat-new").focus()
  else if (chatOffByServer) byId("chat-unavailable").focus()
  else byId(byId("chat-review").hidden ? "chat-check" : "chat-review-title").focus()
  refreshStatus(false)
}

function chatAnnouncement(data) {
  if (data.state === "answered") return text(data.label)
  return chatHeadings[data.state].charAt(0).toLowerCase() + chatHeadings[data.state].slice(1)
}

// ----- One turn in the conversation -----

function chatCitationBadges(item) {
  // The server's badges (ask.item_badges) with their hints; the page's own labels otherwise.
  const given = list(item.badges).filter((badge) => text(badge?.label))
  if (!given.length) return itemLabels(item).map(([label, kind]) => ({ label, kind, hint: labelHints.get(label) ?? "" }))
  return given.map((badge) => {
    const label = text(badge.label)
    const kind = label === preprintLabel || label === correctedLabel || label === animalLabel ? "caution"
      : label === concernLabel || label.startsWith("Journal flagged") ? "concern" : ""
    return { label, kind, hint: text(badge.hint) || labelHints.get(label) || "" }
  })
}

// A list of papers with their badges, metadata and source links. `prefix` gives each row an id
// that citation links can move focus to.
function chatPaperList(items, className, prefix) {
  const ol = element("ol", className)
  const hints = new Map(labelHints)
  const labels = []
  for (const [index, item] of items.entries()) {
    itemTitles.set(item.item_id, itemTitle(item))
    const li = element("li")
    if (prefix) {
      li.id = prefix + (index + 1)
      li.tabIndex = -1
    }
    const shown = chatCitationBadges(item)
    for (const badge of shown) {
      if (badge.hint) hints.set(badge.label, badge.hint)
      labels.push(badge.label)
    }
    li.append(openButton(item), badgeList(shown.map((badge) => [badge.label, badge.kind]), hints), metaLine(item))
    const links = sourceLinks(item)
    if (links.length) li.append(sourceList(links))
    ol.append(li)
  }
  return { list: ol, key: labelKey(labels, hints) }
}

function chatSentences(entry, container) {
  const data = entry.view
  const citations = list(data.citations).filter((item) => isObject(item) && validId(item.item_id))
  const numbers = new Map(citations.map((item, index) => [item.item_id, index + 1]))
  const prefix = "chat-" + entry.turn + "-cite-"
  for (const sentence of data.sentences) {
    const paragraph = element("p", "chat-sentence", text(sentence.text))
    const cites = [...new Set(list(sentence.citations).map((id) => numbers.get(id)))].sort((a, b) => a - b)
    for (const number of cites) {
      const link = element("a", "cite")
      link.href = "#" + prefix + number
      link.append(element("span", "visually-hidden", "source "), "[" + number + "]")
      link.addEventListener("click", (event) => {
        event.preventDefault()
        byId(prefix + number)?.focus()
      })
      paragraph.append(" ", link)
    }
    container.append(paragraph)
  }
  return chatPaperList(citations, "citations", prefix)
}

function chatSentText(data) {
  const sent = object(data.sent)
  const steps = list(sent.steps).filter(isObject)
  const used = steps.filter((step) => step.sent === true)
  if (!used.length) return "Nothing was sent off this PC."
  const chars = count(sent.question_chars)
  const earlier = count(sent.history_turns)
  const papers = list(sent.item_ids).filter(validId).length
  const parts = ["your question" + (chars ? " (" + counted(chars, "character") + ")" : "")]
  if (earlier) parts.push(counted(earlier, "earlier question") + " from this conversation, with any drafted answer sentences")
  if (papers) parts.push(counted(papers, "public paper"))
  const purposes = used.map((step) => stepWords.get(step.step)).filter(Boolean)
  const joined = parts.length > 1 ? parts.slice(0, -1).join(", ") + " and " + parts.at(-1) : parts[0]
  const version = text(data.prompt_version)
  return "Sent to OpenRouter: " + joined + (purposes.length ? ", for " + purposes.join(", ") : "") + "." +
    (version ? " Prompt version: " + version + "." : "")
}

function chatCostText(data) {
  const usd = amount(object(data.cost).usd)
  const sent = list(object(data.sent).steps).some((step) => step?.sent === true)
  if (!sent && (!Number.isFinite(usd) || usd === 0)) return "No cost."
  return Number.isFinite(usd) ? "Cost of this question: " + money(usd, 4) + "." : "The cost of this question was not reported."
}

function chatTurnNode(entry) {
  const data = entry.view
  const li = element("li", "chat-turn")
  li.dataset.state = data.state
  const asked = element("div", "chat-asked")
  asked.append(element("h3", "chat-turn-title", "Question " + entry.turn), element("p", "chat-q-text", entry.q))
  li.append(asked)

  const answer = element("section", "chat-answer")
  answer.dataset.state = data.state
  const titleId = "chat-" + entry.turn + "-answer"
  answer.setAttribute("aria-labelledby", titleId)
  const title = element("h4", "chat-answer-title", data.state === "answered" ? text(data.label) : chatHeadings[data.state])
  title.id = titleId
  title.tabIndex = -1
  answer.append(title)
  const body = element("div", "chat-answer-body")
  const extra = element("div", "chat-answer-extra")
  if (data.state === "answered") {
    const note = text(data.note)
    if (note) answer.append(element("p", "ai-label", note))
  }
  // EXT-18: the page's own fixed text, never the server's, when the question names a medicine.
  if (list(data.notices).includes("medicine")) answer.append(element("p", "ai-label", chatMedicineNotice))
  if (data.state === "answered") {
    const cited = chatSentences(entry, body)
    extra.append(element("h5", "", "Cited papers"), cited.list)
    if (cited.key) {
      cited.key.open = true
      extra.append(cited.key)
    }
  } else {
    body.append(element("p", "chat-text", text(data.text)))
  }
  if (data.state === "rejected") {
    // The papers the AI was given (CHAT-03 m3), as found: no AI sentence about them.
    const papers = list(data.papers).filter((item) => isObject(item) && validId(item.item_id))
    if (papers.length) {
      const found = chatPaperList(papers, "items compact chat-papers")
      extra.append(element("h5", "", "Papers found (" + numberFormat.format(papers.length) + ")"),
        element("p", "hint", "Listed as found and ranked for this question. No AI text about them is shown."), found.list)
      if (found.key) extra.append(found.key)
    }
  }
  const search = object(data.search)
  const mode = modeNotes.get(text(search.mode))
  if (mode) extra.append(element("p", "mode-note", mode))
  const terms = list(search.ai_terms).map(text).filter(Boolean)
  if (terms.length) {
    const wrap = element("div", "ask-terms")
    wrap.append(element("p", "ai-label", text(search.ai_terms_label) || termsLabel))
    const ul = element("ul", "terms")
    for (const term of terms) ul.append(element("li", "", term))
    wrap.append(ul)
    extra.append(wrap)
  }
  answer.append(body, extra)
  const sentNote = element("p", "chat-sent", chatSentText(data))
  const cost = element("p", "chat-cost", chatCostText(data))
  answer.append(sentNote, cost)
  li.append(answer)
  return li
}

// ----- New conversation -----

function chatAskNew() {
  if (byId("chat-new").getAttribute("aria-disabled") === "true" || chatBusy) return
  byId("chat-new-confirm").hidden = false
  byId("chat-new-yes").focus()
}

function chatKeep() {
  byId("chat-new-confirm").hidden = true
  byId("chat-new").focus()
}

function chatReset() {
  chatConversation = chatNewId()
  chatTurns = []
  chatEnded = ""
  chatServerReasons = []
  byId("chat-log").replaceChildren()
  byId("chat-review").hidden = true
  byId("chat-new-confirm").hidden = true
  byId("chat-q").value = ""
  setText(byId("chat-error"), "")
}

function chatStartNew() {
  chatReset()
  chatRender()
  setText(byId("chat-status"), "Started a new conversation. The earlier one has been cleared from this page.")
  byId("chat-q").focus()
}

// ----- Hooks called by research_ui.js -----

// The research status loaded or refreshed: the switches, the limit and the budget.
function chatStatusChanged() {
  if (!chatStarted) return
  if (status?.chat?.enabled === true) chatOffByServer = false
  if (isObject(status)) chatSetBudget(status.spend, status.chat?.turn_worst_case_usd ?? null)
  chatRender()
}

// The Search filters changed: the review shows them.
function chatFiltersChanged() {
  if (chatStarted) chatUpdateReview()
}

function chatStart() {
  chatStarted = true
  chatConversation = chatNewId()
  byId("chat-check").addEventListener("click", chatOpenReview)
  byId("chat-send").addEventListener("click", chatSend)
  byId("chat-edit").addEventListener("click", () => byId("chat-q").focus())
  byId("chat-cancel").addEventListener("click", chatCancelReview)
  byId("chat-new").addEventListener("click", chatAskNew)
  byId("chat-new-yes").addEventListener("click", chatStartNew)
  byId("chat-new-no").addEventListener("click", chatKeep)
  byId("chat-q").addEventListener("input", () => {
    if (chatQuestion()) {
      setText(byId("chat-q-error"), "")
      byId("chat-q").removeAttribute("aria-invalid")
    }
    chatServerReasons = []
    chatUpdateReview()
  })
  // Leaving the page ends the conversation: the browser asks once before it goes.
  window.addEventListener("beforeunload", (event) => {
    if (!chatTurns.length && !chatBusy) return
    event.preventDefault()
    event.returnValue = ""
  })
  chatStatusChanged()
}
