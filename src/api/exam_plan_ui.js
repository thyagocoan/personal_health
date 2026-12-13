"use strict"

// Plan next exams on Blood panels (PANEL_EXAM_PLANNING.md sections 3 to 5 and 9, EXAMS-11).
//
// Loaded before panels.js. Everything sits inside one function, so none of its names meets
// panels.js's in the page's shared script scope; panels.js reaches it through
// window.HealthExamPlan and hands it the page helpers it needs (configure).
//
// Health-content rules for this file (design 3.5): no word that judges or schedules a test;
// "Date passed" is the only time-relative label; nothing counts, groups, highlights or reorders
// passed dates (ER5); wording from a publication appears only inside a blockquote after
// "Quoted from the publication:" (A-10). Text goes in through textContent and text nodes only,
// and links only through safeUrl (L7).
window.HealthExamPlan = (() => {
  const planPath = "/v1/clinical/exam-plan"
  const topicsPath = "/v1/research/topics/"
  const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" })
  const minus = "−"
  const dayMs = 86400000
  const evidenceFirst = 5
  const timeZone = (() => {
    try {
      return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"
    } catch {
      return "UTC"
    }
  })()

  // ----- Fixed texts (design 3.2, 3.3, 5.6, 5.7, 5.9; health-safety review EXAMS-00H) -----
  const words = {
    clinician: "When to test is your clinician’s decision.",
    noSample: "No sample saved yet, so no date can be worked out.",
    noSampleTypeDate: " You can type a date instead.",
    noDate: "No next date",
    chosenNone: "You chose no next date for this test.",
    passed: "Date passed",
    methods: "Change figures are differences between printed numbers. Labs, methods and the conditions of each sample can differ, and the figures do not say whether a change matters; that is for your clinician.",
    rangesDiffer: "The two reports printed different ranges. Labs and methods can differ, so this is only the difference between the printed numbers.",
    retracted: "The publication you chose this interval from is now marked retracted. Your interval has not changed. You can keep it, choose another or remove it.",
    notice: "These are mentions found by AI in publications in this PC’s research library, not a recommendation for you. Each is quoted from the paper, about the people the authors studied or wrote for, who may differ from you. The AI may have misread or missed statements, and an empty list does not mean no guidance exists. When to test is your clinician’s decision.",
    lead: "Quoted from the publication:",
    notSetUp: "The research library is not set up on this PC, so no publications can be listed. You can type an interval or a date.",
    unavailable: "The research library could not be read. Try again later.",
    evidenceDown: "The research library could not be read. You can type the interval instead.",
    notFound: "Interval statements are not available for this test.",
    notRun: "No search for interval statements has run yet.",
    turnedOff: "The search for interval statements is turned off. It is turned on in the research settings (ai.intervals.enabled in research.json).",
    fromPublication: "This interval comes from a publication, not from your clinician.",
    plansDown: "Next dates could not be loaded.",
    changesDown: "Change figures could not be loaded.",
  }
  const units = {
    days: ["day", "days", 730],
    weeks: ["week", "weeks", 104],
    months: ["month", "months", 60],
    years: ["year", "years", 5],
  }
  const populationWords = {
    general_adults: "adults in general",
    children_or_adolescents: "children or adolescents",
    older_adults: "older adults",
    pregnancy: "pregnancy",
    people_with_a_condition: "people with a condition",
    people_on_a_treatment: "people on a treatment",
  }
  const statementWords = {
    guideline_or_consensus: "guideline or consensus",
    review_finding: "review finding",
    authors_conclusion: "authors’ conclusion",
  }
  // Indexed publication types (PubMed), in the order the list uses (A-6, M7).
  const typeWords = new Map([
    ["practice_guideline", "practice guideline"],
    ["guideline", "guideline"],
    ["consensus_development_conference", "consensus development conference"],
    ["systematic_review", "systematic review"],
    ["meta_analysis", "meta-analysis"],
    ["randomized_controlled_trial", "randomized controlled trial"],
    ["randomised_controlled_trial", "randomised controlled trial"],
    ["review", "review"],
    ["clinical_trial", "clinical trial"],
    ["observational_study", "observational study"],
  ])
  const typeRanks = new Map([
    ["practice_guideline", 0], ["guideline", 0],
    ["systematic_review", 1], ["meta_analysis", 1],
    ["randomized_controlled_trial", 2], ["randomised_controlled_trial", 2],
  ])
  const pausedWords = new Map([
    ["cap_reached", "the daily or monthly spending limit was reached"],
    ["sub_cap_reached", "the daily limit for this step was reached"],
    ["no_credits", "the OpenRouter account has no credit left"],
    ["no_zdr", "the configured model has no zero-retention provider"],
    ["provider_down", "OpenRouter is not answering"],
    ["key_missing", "the OpenRouter key for research is not set up"],
  ])
  // Research labels, worded as on the Research page (research_ui.js itemLabels).
  const labels = {
    preprint: "Preprint: not peer reviewed",
    trial: "Trial registry record, not a journal paper.",
    corrected: "Corrected",
    concern: "Journal expression of concern",
    hijacked: "Journal flagged as possibly hijacked (OpenAlex)",
    notCurated: "Not curated",
  }
  // Link names by kind, as on the Research page (research_ui.js linkKindWords).
  const linkKindWords = { pubmed: "PubMed record", pmc: "PubMed Central", doi: "DOI", ctgov: "ClinicalTrials.gov" }
  // Research links are kept only for these hosts (research_ui.js linkHosts).
  const linkHosts = new Set([
    "pubmed.ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov", "europepmc.org",
    "www.ebi.ac.uk", "clinicaltrials.gov", "doi.org", "www.medrxiv.org", "www.biorxiv.org", "openalex.org",
  ])
  const markAbove = /^(h|hh|high|alto|↑)$/i
  const markBelow = /^(l|ll|low|baixo|↓)$/i

  // ----- State (page memory only) -----
  let hooks = null
  // The last exam-plan answer, read defensively; null before it loads or when it failed.
  let plan = null
  // Per exam key: which form is open and what the owner typed, kept across redraws.
  const drafts = new Map()
  // Per exam key: the last save message, shown in that test's Plan block.
  const messages = new Map()
  const saving = new Set()
  // Per exam key: the evidence list (open, state, answer, whether all mentions show).
  const evidence = new Map()
  let choosing = null

  // ----- Small helpers -----
  function el(tag, className, content) {
    const node = document.createElement(tag)
    if (className) node.className = className
    if (content !== undefined) node.textContent = content
    return node
  }

  function str(value) {
    return typeof value === "string" ? value.trim() : ""
  }

  function object(value) {
    return value && typeof value === "object" && !Array.isArray(value) ? value : null
  }

  function isoDay(value) {
    return typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(Date.parse(value + "T00:00:00Z"))
  }

  function dateText(day) {
    return dateFormat.format(new Date(day + "T12:00:00Z"))
  }

  function dateNode(day) {
    const time = document.createElement("time")
    time.dateTime = day
    time.textContent = dateText(day)
    return time
  }

  function setText(node, content) {
    if (node && node.textContent !== content) node.textContent = content
  }

  function labelControl(control, visible, hidden) {
    control.replaceChildren(visible, el("span", "visually-hidden", " · " + hidden))
  }

  function validInterval(every, unit) {
    return Number.isInteger(every) && Object.hasOwn(units, unit ?? "") && every >= 1 && every <= units[unit][2]
  }

  function everyText(every, unit) {
    const [one, many] = units[unit]
    return every === 1 ? "every " + one : "every " + every + " " + many
  }

  function rangeText(low, high, unit) {
    if (!Number.isInteger(high)) return everyText(low, unit)
    return "every " + low + " to " + high + " " + units[unit][1]
  }

  // A signed decimal string from the server, with the minus sign printed as U+2212.
  function signed(value) {
    const raw = str(value)
    return raw.startsWith("-") ? minus + raw.slice(1) : raw
  }

  function plural(count, one, many) {
    return count === 1 ? one : many
  }

  function recordsLink(id) {
    return "/records#clinical-document-" + encodeURIComponent(id)
  }

  function reviewLink(id) {
    return "/records#review-" + encodeURIComponent(id)
  }

  function safeUrl(value) {
    try {
      const url = new URL(str(value))
      if (url.protocol !== "https:" || !linkHosts.has(url.hostname) || url.username || url.password) return ""
      return url.href
    } catch {
      return ""
    }
  }

  // The same calendar arithmetic as exam_plan.add_interval: a month after 31 January is the
  // last day of February. Only used to preview a date in the choose dialog.
  function addInterval(start, every, unit) {
    const [year, month, day] = start.split("-").map(Number)
    if (unit === "days" || unit === "weeks") {
      return new Date(Date.UTC(year, month - 1, day) + every * (unit === "weeks" ? 7 : 1) * dayMs).toISOString().slice(0, 10)
    }
    const index = year * 12 + month - 1 + (unit === "years" ? every * 12 : every)
    const target = Math.floor(index / 12)
    const targetMonth = index % 12
    const last = new Date(Date.UTC(target, targetMonth + 1, 0)).getUTCDate()
    return new Date(Date.UTC(target, targetMonth, Math.min(day, last))).toISOString().slice(0, 10)
  }

  function announce(content, isError = false) {
    setText(document.getElementById("plan-save-status"), isError ? "" : content)
    setText(document.getElementById("plan-save-error"), isError ? content : "")
  }

  // ----- The exam-plan answer -----
  function read(raw) {
    const data = object(raw)
    if (!data || !object(data.tests)) throw new Error("Unexpected answer")
    return {
      today: isoDay(data.today) ? data.today : null,
      tests: data.tests,
      changes: object(data.changes) ?? {},
      variation: object(data.variation) ?? {},
    }
  }

  function entry(key) {
    if (!plan || typeof key !== "string" || !key || !Object.hasOwn(plan.tests, key)) return null
    return object(plan.tests[key])
  }

  function nextOf(item) {
    return object(item?.next) ?? { state: "none", source: null }
  }

  function testName(key, fallback) {
    return str(entry(key)?.name) || fallback || "this test"
  }

  // ----- Next date and its source (3.2, ER3, ER6, A-9) -----

  function requestTitle(request) {
    const title = str(request?.title)
    const id = str(request?.document_id)
    const node = id ? el("a", "", title || "a saved test request") : document.createTextNode(title || "a saved test request")
    if (id) node.href = recordsLink(id)
    return { node, titled: Boolean(title) }
  }

  function anchorParts(next) {
    if (!isoDay(next.anchor_date)) return []
    return next.anchor_kind === "request"
      ? [" · counted from the request date ", dateNode(next.anchor_date)]
      : [" · counted from your sample on ", dateNode(next.anchor_date)]
  }

  function sourceLines(next) {
    const lines = []
    const inherited = str(next.inherited_from)
    if (inherited) {
      const name = str(entry(inherited)?.name)
      lines.push(el("p", "plan-source", name ? "From the " + name + " plan" : "From the plan for the whole panel"))
    }
    const every = validInterval(next.every, next.unit) ? everyText(next.every, next.unit) : ""
    switch (next.source) {
      case "owner":
      case "evidence": {
        const line = el("p", "plan-source", (next.source === "owner" ? "Your interval: " : "Interval you chose from a publication: ") + every)
        line.append(...anchorParts(next))
        lines.push(line)
        break
      }
      case "date":
        if (isoDay(next.typed_date) && next.state !== "date_used") {
          const line = el("p", "plan-source", "Date you typed: ")
          line.append(dateNode(next.typed_date))
          lines.push(line)
        }
        break
      case "request": {
        const request = object(next.request) ?? {}
        if (next.legacy_override) {
          const line = el("p", "plan-source")
          const { node, titled } = requestTitle(request)
          line.append(titled ? "Interval you set for the test request " : "Interval you set for ", node, ", ")
          line.append(isoDay(request.date) ? dateNode(request.date) : "date unconfirmed", ": " + every)
          line.append(...anchorParts(next))
          lines.push(line)
        } else {
          // "From your test request <title>, <date>, page <n>: “<phrase as printed>”", never
          // shortened to the interval alone (ER6); one implementation, in panels.js.
          const line = hooks.requestSource(request)
          line.append(...anchorParts(next))
          lines.push(line)
        }
        break
      }
    }
    return lines
  }

  // The next date with its source and the clinician sentence, all visible (A-9). `where` is
  // "row", "plan" or "list"; the list shows the clinician sentence once, at its head.
  function nextNodes(next, where) {
    const nodes = []
    const state = next.state
    if ((state === "upcoming" || state === "today" || state === "passed") && isoDay(next.date)) {
      const line = el("p", "plan-next", "Next date: ")
      if (state === "today") line.append("today, ")
      line.append(dateNode(next.date))
      // A plain grey tag beside its own date: never counted, coloured or sorted on (ER5).
      if (state === "passed") line.append(" ", el("span", "tag plan-passed", words.passed))
      nodes.push(line, ...sourceLines(next))
    } else if (state === "date_used") {
      const line = el("p", "plan-next plan-note")
      if (isoDay(next.typed_date) && isoDay(next.set_on) && isoDay(next.anchor_date)) {
        line.append("You typed the date ", dateNode(next.typed_date), " on ", dateNode(next.set_on),
          ". A sample dated ", dateNode(next.anchor_date),
          " was saved after that, so this date is no longer used. You can type a new date or choose an interval.")
      } else {
        line.textContent = "A sample was saved after the day you typed your date, so that date is no longer used. You can type a new date or choose an interval."
      }
      nodes.push(line)
      return nodes
    } else if (state === "no_sample") {
      nodes.push(el("p", "plan-next", words.noSample + (where === "plan" ? words.noSampleTypeDate : "")), ...sourceLines(next))
    } else {
      const line = el("p", "plan-next muted", words.noDate)
      if (next.source === "none") line.append(" · " + words.chosenNone)
      nodes.push(line)
      return nodes
    }
    if (where !== "list") nodes.push(el("p", "plan-clinician", words.clinician))
    return nodes
  }

  // The next-date lines of a test's row; none for a test without a catalogue exam.
  function rowNext(test) {
    if (!plan || !test?.exam_key) return []
    const wrap = el("div", "plan-row-next")
    wrap.append(...nextNodes(nextOf(entry(test.exam_key)), "row"))
    return [wrap]
  }

  // ----- Values waiting for review (section 4): a line without the number -----
  function pendingNodes(key, name) {
    const list = Array.isArray(entry(key)?.pending) ? entry(key).pending : []
    return list.filter((line) => object(line) && Number.isInteger(line.count) && line.count > 0 && str(line.document_id))
      .map((line) => {
        const wrap = el("div", "plan-pending")
        const text = el("p", "", line.count === 1 ? "1 value " : line.count + " values ")
        if (isoDay(line.date)) text.append("dated ", dateNode(line.date), " ")
        else text.append("with an unconfirmed date ")
        text.append(line.count === 1
          ? "is waiting for your review in Medical records. It joins the history, and moves the next date, once you approve it."
          : "are waiting for your review in Medical records. They join the history, and move the next date, once you approve them.")
        if (line.ai_only === true) text.append(" Read by AI only.")
        const link = el("a")
        link.href = reviewLink(line.document_id)
        labelControl(link, "Review in Medical records", name)
        wrap.append(text, link)
        return wrap
      })
  }

  // ----- History and change (3.3, 3.4, A-8) -----

  function placement(result) {
    const flag = ["below", "within", "above"].includes(result.flag) ? result.flag : null
    const mark = str(result.printed_flag)
    const side = markAbove.test(mark) ? "above" : markBelow.test(mark) ? "below" : null
    return { flag, mark, differ: Boolean(flag && side && side !== flag) }
  }

  function excludedText(excluded) {
    const counts = object(excluded) ?? {}
    const parts = [
      ["other_unit", "in another unit", "in another unit"],
      ["unit_missing", "with no unit printed", "with no unit printed"],
      ["not_numeric", "that is not a plain number", "that are not plain numbers"],
      ["value_missing", "with no value saved", "with no value saved"],
      ["date_unconfirmed", "with an unconfirmed date", "with an unconfirmed date"],
    ].filter(([key]) => Number.isInteger(counts[key]) && counts[key] > 0)
    if (!parts.length) return ""
    let total = 0
    const phrases = parts.map(([key, one, many], index) => {
      const count = counts[key]
      total += count
      const noun = index ? "" : key === "date_unconfirmed" ? plural(count, " sample", " samples") : plural(count, " earlier sample", " earlier samples")
      return count + noun + " " + plural(count, one, many)
    })
    const joined = phrases.length > 1 ? phrases.slice(0, -1).join(", ") + " and " + phrases.at(-1) : phrases[0]
    return joined + plural(total, " is", " are") + " not included."
  }

  function notCompared(reason, result, newest) {
    switch (reason) {
      case "single_sample":
        return "No earlier dated sample to compare with."
      case "no_earlier_comparable":
        return "No earlier sample in the same unit is a plain number, so no change is worked out."
      case "value_missing":
        return "Not compared: no value was saved."
      case "not_plain_number":
        return "Not compared: ‘" + str(result?.value) + "’ is not a plain number."
      case "unit_missing":
        return "Not compared: no unit was printed on this report."
      case "unit_differs":
        return "Not compared: reported in " + (str(result?.unit) || "another unit") + ", the newest sample in " +
          (str(newest?.unit) || "another unit") + ". Values are not converted."
      case "date_unconfirmed":
        return "Not compared: date unconfirmed."
      default:
        return "Not compared."
    }
  }

  // One change figure. `label` is shown before it; the subject's date tells a same-day sample.
  function changeNode(change, label, subject, newest) {
    const wrap = el("div", "plan-change")
    const line = el("p", "plan-change-line")
    if (label) line.append(el("span", "plan-change-label", label + ": "))
    if (!object(change) || change.compared !== true) {
      line.append(notCompared(change?.reason, subject, newest))
      wrap.append(line)
      const note = excludedText(change?.excluded)
      if (note) wrap.append(el("p", "item-meta", note))
      return wrap
    }
    const unit = str(change.unit)
    const absolute = str(change.absolute)
    const zero = /^[0.]+$/.test(absolute)
    const percent = typeof change.percent === "string" && change.percent ? change.percent : null
    const reference = isoDay(change.reference_date) ? change.reference_date : null
    const sameDay = reference && subject?.date === reference
    const shown = el("span", "")
    shown.setAttribute("aria-hidden", "true")
    shown.append(signed(absolute) + (unit ? " " + unit : "") + (percent !== null ? " (" + signed(percent) + "%)" : ""))
    if (reference) {
      shown.append(zero ? " · same printed value as on " : sameDay ? " · from another sample dated " : " · compared with the sample on ")
      shown.append(dateNode(reference))
    }
    if (change.percent_reason === "reference_zero") shown.append(" · % not worked out because the earlier value was 0.")
    // "higher" and "lower" are only ever read out, never shown (3.3).
    const magnitude = absolute.replace(/^[+-]/, "") + (unit ? " " + unit : "")
    const when = reference ? (sameDay ? " another sample dated " : " ") + dateText(reference) : " the earlier sample"
    let spoken = zero
      ? "Same printed value as on" + when
      : magnitude + (absolute.startsWith("-") ? " lower" : " higher") + " than on" + when
    if (percent !== null) spoken += ", " + percent.replace(/^[+-]/, "") + " percent"
    if (change.percent_reason === "reference_zero") spoken += "; percent not worked out because the earlier value was 0"
    line.append(shown, el("span", "visually-hidden", spoken + "."))
    wrap.append(line)
    const note = excludedText(change.excluded)
    if (note) wrap.append(el("p", "item-meta", note))
    if (change.ranges_differ === true) wrap.append(el("p", "item-meta", words.rangesDiffer))
    return wrap
  }

  function pair(list, term, ...content) {
    const row = el("div")
    const detail = el("dd")
    detail.append(...content)
    row.append(el("dt", "", term), detail)
    list.append(row)
  }

  function historyEntry(result, newest) {
    const item = el("li")
    const list = el("dl", "plan-sample")
    pair(list, "Date", isoDay(result.date) ? dateNode(result.date) : "Date unconfirmed")
    // A numeric 0 is a value (F-m12); only null, undefined and blank text are missing.
    const value = typeof result.value === "number" && Number.isFinite(result.value) ? String(result.value) : str(result.value)
    const unit = str(result.unit)
    pair(list, "Value", value ? el("strong", "", [value, unit].filter(Boolean).join(" ")) : el("span", "missing", "No value saved"))
    const place = placement(result)
    // Saved under the full rule for scanned pages: both readings gave this range and flag, or
    // neither found one (OCR_AGREEMENT section 6, B3 and F-m11). Other results are unchanged.
    const strict = result.verification === "machine-checked" && result.agreement === "scan-strict"
    const range = str(result.reference)
    if (strict) {
      if (range) pair(list, "Range on the report, the same in both readings", range)
      else pair(list, "Range on the report", el("span", "muted", "Neither reading found a range printed for this result."))
    } else {
      pair(list, "Range on the report", range || el("span", "muted", "No range was saved from the report."))
    }
    const markTerm = strict ? "Flag printed on the report" : "Printed after the range"
    if (place.differ) {
      pair(list, markTerm, place.mark)
      pair(list, "This PC", "The mark printed on the report and this PC’s placement differ. Check the source page.")
    } else {
      if (place.flag) pair(list, "This PC", place.flag + " the report’s range")
      if (place.mark) pair(list, markTerm, place.mark)
    }
    pair(list, "Check", hooks.badge(result))
    if (plan) {
      const change = plan.changes[result.id]
      pair(list, "Change", changeNode(object(change) ?? { compared: false, reason: "" }, "", result, newest))
    }
    pair(list, "Source", hooks.source(result))
    item.append(list)
    return item
  }

  // "History and change": every saved sample, newest first, with the change figures (only
  // here, never in the row or the list: A-8), then the fixed line about methods.
  function historyBlock(test, results, caption) {
    const block = el("div", "test-details-block plan-history")
    block.append(el("h4", "", "History and change"))
    const newest = results.find((result) => isoDay(result.date)) ?? results[0]
    if (!plan) {
      block.append(el("p", "item-meta", words.changesDown))
    } else {
      const summary = object(plan.variation[results[0]?.id])
      if (summary) {
        const previous = object(summary.from_previous)
        const first = object(summary.from_first)
        if (previous?.compared !== true && previous?.reason === "single_sample") {
          block.append(changeNode(previous, "", newest, newest))
        } else {
          block.append(changeNode(previous, "Change since the previous sample", newest, newest))
          const unit = first?.compared === true ? str(first.unit) : ""
          let label = "Change since the first sample" + (unit ? " in " + unit : "")
          if (first?.compared === true && isoDay(first.reference_date)) label += " (" + dateText(first.reference_date) + ")"
          block.append(changeNode(first, label, newest, newest))
        }
      }
      // No summary for this test (its results changed since the plan data was read): the
      // summary lines are left out until the next load rather than reported as a failure.
    }
    const list = el("ul", "history")
    list.setAttribute("aria-label", "Saved samples, newest first")
    list.append(...results.map((result) => historyEntry(result, newest)))
    block.append(list, el("p", "item-meta plan-methods", words.methods))
    if (caption) block.append(caption)
    return block
  }

  // ----- Plan block (3.2, 5.7, 9.3) -----

  function draftOf(key) {
    if (!drafts.has(key)) drafts.set(key, { form: null, every: "", unit: "", date: "" })
    return drafts.get(key)
  }

  function chosenEvidence(item) {
    const snapshot = object(item?.plan?.evidence) ?? object(item?.next?.evidence)
    if (!snapshot || item?.plan?.interval_source !== "evidence") return null
    const details = el("details", "plan-chosen")
    details.append(el("summary", "", "The publication you chose this interval from"))
    const body = el("div", "plan-chosen-body")
    const quote = str(snapshot.quote)
    if (quote) {
      // The snapshot keeps the span, not its place: the first occurrence is shown in bold.
      const printed = str(snapshot.interval_as_printed)
      const at = printed ? quote.indexOf(printed) : -1
      body.append(el("p", "evidence-lead", words.lead), quoteNode(quote, at >= 0 ? Array.from(quote.slice(0, at)).length : -1, printed))
    }
    body.append(aboutLine(snapshot.population, snapshot.population_span))
    const cite = citation(snapshot.title, snapshot.journal, snapshot.year)
    if (cite) body.append(cite)
    body.append(el("p", "item-meta", foundBy(snapshot.basis)))
    details.append(body)
    return details
  }

  function newerRequestNode(item) {
    const newer = object(item?.next?.newer_request)
    if (!newer || !validInterval(newer.every, newer.unit)) return null
    const line = el("p", "plan-notice")
    const { node } = requestTitle(newer)
    line.append("A newer test request, ", node, ", ")
    line.append(isoDay(newer.date) ? dateNode(newer.date) : "date unconfirmed", ", says " + everyText(newer.every, newer.unit) + ". ")
    const mode = item?.plan?.mode
    line.append(mode === "interval" && validInterval(item.plan.every, item.plan.unit)
      ? "Your plan still uses " + everyText(item.plan.every, item.plan.unit) + "."
      : mode === "date" ? "Your plan still uses the date you typed." : "Your plan still has no next date.")
    return line
  }

  function fieldBox(id, label, control, hint) {
    const field = el("div", "field")
    const caption = el("label", "", label)
    caption.htmlFor = id
    control.id = id
    field.append(caption, control)
    if (hint) field.append(hint)
    return field
  }

  function showFieldError(input, error, text) {
    error.textContent = text
    input.setAttribute("aria-invalid", "true")
    input.focus()
  }

  function clearFieldError(input, error) {
    error.textContent = ""
    input.removeAttribute("aria-invalid")
  }

  function intervalForm(key, name, base) {
    const draft = draftOf(key)
    const form = el("form", "plan-form")
    form.noValidate = true
    form.id = base + "-interval"
    const every = el("input")
    every.type = "number"
    every.min = "1"
    every.step = "1"
    every.inputMode = "numeric"
    every.value = draft.every
    every.dataset.focusKey = "plan:" + key + ":every"
    const unit = el("select")
    unit.append(el("option", "", "Choose a unit"))
    unit.firstChild.value = ""
    for (const [value, [, many]] of Object.entries(units)) {
      const option = el("option", "", many[0].toUpperCase() + many.slice(1))
      option.value = value
      unit.append(option)
    }
    unit.value = draft.unit
    unit.dataset.focusKey = "plan:" + key + ":unit"
    const hint = el("p", "hint", "A whole number: 1 to 730 days, 104 weeks, 60 months or 5 years. It counts from your newest saved sample.")
    hint.id = base + "-interval-hint"
    const error = el("p", "field-error")
    error.id = base + "-interval-error"
    every.setAttribute("aria-describedby", hint.id + " " + error.id)
    unit.setAttribute("aria-describedby", error.id)
    every.addEventListener("input", () => { draft.every = every.value; clearFieldError(every, error) })
    unit.addEventListener("change", () => { draft.unit = unit.value; clearFieldError(unit, error) })
    const fields = el("div", "plan-fields")
    fields.append(fieldBox(base + "-every", "Every", every), fieldBox(base + "-unit", "Unit", unit))
    const saveButton = el("button")
    saveButton.type = "submit"
    saveButton.dataset.focusKey = "plan:" + key + ":save-interval"
    labelControl(saveButton, "Save interval", name)
    const cancel = cancelButton(key, name, "interval")
    const actions = el("div", "plan-actions")
    actions.append(saveButton, cancel)
    form.append(fields, hint, error, actions)
    form.addEventListener("submit", (event) => {
      event.preventDefault()
      clearFieldError(every, error)
      clearFieldError(unit, error)
      const typed = every.value.trim()
      const number = Number(typed)
      if (!Object.hasOwn(units, unit.value)) {
        showFieldError(unit, error, "Choose a unit.")
        return
      }
      const limit = units[unit.value][2]
      if (!/^\d+$/.test(typed) || number < 1 || number > limit) {
        showFieldError(every, error, "Enter a whole number from 1 to " + limit + " " + units[unit.value][1] + ".")
        return
      }
      save(key, name, { mode: "interval", every: number, unit: unit.value }, [saveButton, cancel, every, unit], { input: every, error })
    })
    return form
  }

  function dateForm(key, name, base) {
    const draft = draftOf(key)
    const form = el("form", "plan-form")
    form.noValidate = true
    form.id = base + "-date"
    const input = el("input")
    input.type = "date"
    const today = plan?.today
    const last = today ? addInterval(today, 5, "years") : ""
    if (today) {
      input.min = today
      input.max = last
    }
    input.value = draft.date
    input.dataset.focusKey = "plan:" + key + ":date-input"
    const hint = el("p", "hint", "Today or later, up to 5 years ahead.")
    hint.id = base + "-date-hint"
    const error = el("p", "field-error")
    error.id = base + "-date-error"
    input.setAttribute("aria-describedby", hint.id + " " + error.id)
    input.addEventListener("input", () => { draft.date = input.value; clearFieldError(input, error) })
    const saveButton = el("button")
    saveButton.type = "submit"
    saveButton.dataset.focusKey = "plan:" + key + ":save-date"
    labelControl(saveButton, "Save date", name)
    const cancel = cancelButton(key, name, "date")
    const actions = el("div", "plan-actions")
    actions.append(saveButton, cancel)
    form.append(fieldBox(base + "-date-field", "Date", input), hint, error, actions)
    form.addEventListener("submit", (event) => {
      event.preventDefault()
      clearFieldError(input, error)
      const value = input.value
      if (!isoDay(value) || (today && (value < today || value > last))) {
        showFieldError(input, error, "Choose a date from today to 5 years ahead.")
        return
      }
      save(key, name, { mode: "date", date: value }, [saveButton, cancel, input], { input, error })
    })
    return form
  }

  function cancelButton(key, name, form) {
    const cancel = el("button")
    cancel.type = "button"
    labelControl(cancel, "Cancel", name)
    cancel.addEventListener("click", () => {
      const draft = draftOf(key)
      draft.form = null
      if (form === "interval") { draft.every = ""; draft.unit = "" } else draft.date = ""
      hooks.redraw()
      focusKey("plan:" + key + ":" + form)
    })
    return cancel
  }

  // A button that opens one of the inline forms. Its name stays fixed; aria-expanded carries
  // whether the form is open.
  function formToggle(key, name, form, visible, controls) {
    const button = el("button", "plan-toggle")
    button.type = "button"
    button.dataset.focusKey = "plan:" + key + ":" + form
    button.setAttribute("aria-expanded", String(draftOf(key).form === form))
    button.setAttribute("aria-controls", controls)
    labelControl(button, visible, name)
    button.addEventListener("click", () => {
      const draft = draftOf(key)
      draft.form = draft.form === form ? null : form
      messages.delete(key)
      hooks.redraw()
      focusKey(draft.form === form ? "plan:" + key + ":" + (form === "interval" ? "every" : "date-input") : "plan:" + key + ":" + form)
    })
    return button
  }

  function actionButton(key, name, visible, focus, run) {
    const button = el("button")
    button.type = "button"
    button.dataset.focusKey = "plan:" + key + ":" + focus
    labelControl(button, visible, name)
    button.addEventListener("click", () => run(button))
    return button
  }

  function planBlock(test, rowId) {
    const key = test?.exam_key
    if (!key) return null
    const name = test.name || testName(key)
    const block = el("div", "test-details-block plan-block")
    block.dataset.plan = key
    block.append(el("h4", "", "Plan"))
    if (!plan) {
      block.append(el("p", "item-meta", words.plansDown))
      return block
    }
    const item = entry(key)
    const base = rowId + "-plan"
    if (saving.has(key)) block.setAttribute("aria-busy", "true")
    const summary = el("div", "plan-summary")
    summary.tabIndex = -1
    summary.dataset.focusKey = "plan:" + key + ":summary"
    summary.append(...nextNodes(nextOf(item), "plan"))
    block.append(summary)
    const chosen = chosenEvidence(item)
    if (chosen) block.append(chosen)
    if (item?.next?.retracted_choice === true) block.append(el("p", "plan-notice", words.retracted))
    const newer = newerRequestNode(item)
    if (newer) block.append(newer)
    const message = messages.get(key)
    if (message) block.append(el("p", "feedback plan-message" + (message.error ? " error" : ""), message.text))

    const draft = draftOf(key)
    const actions = el("div", "plan-actions")
    actions.append(formToggle(key, name, "interval", "Type your own interval", base + "-interval"))
    actions.append(formToggle(key, name, "date", "Type a date", base + "-date"))
    if (item?.plan?.mode !== "none") {
      actions.append(actionButton(key, name, "No next date for this test", "none", (button) =>
        save(key, name, { mode: "none" }, [button], null)))
    }
    if (object(item?.plan)) {
      actions.append(actionButton(key, name, "Remove my plan", "remove", (button) =>
        save(key, name, null, [button], null)))
    }
    block.append(actions)
    if (draft.form === "interval") block.append(intervalForm(key, name, base))
    if (draft.form === "date") block.append(dateForm(key, name, base))
    if (saving.has(key)) for (const control of block.querySelectorAll("button, input, select")) control.disabled = true
    block.append(evidenceSection(key, name, rowId))
    return block
  }

  function saveProblem(error, body) {
    if (error?.name === "TimeoutError" || error?.status === undefined) {
      return "Could not reach the dashboard on this PC. Check that it is running, then try again."
    }
    switch (error.status) {
      case 404:
        return body === null ? "There was no plan to remove. The page now shows what applies." : "This test cannot be planned here. Reload the page."
      case 422:
        if (typeof error.detail === "string" && error.detail.length <= 200) return error.detail.replace(/\.?$/, ".")
        return body?.mention_id ? "Choose a number within the interval the publication mentions, or type your own interval."
          : body?.mode === "date" ? "Choose a date from today to 5 years ahead." : "Check the number and unit, then try again."
      case 503:
        if (error.research === "unavailable") return words.evidenceDown
        return error.storage
          ? "Your plan could not be saved because local storage is not available. Try again once the message at the top of this page has gone."
          : "Your plan could not be saved. Try again."
      default:
        return "Your plan could not be saved. Try again."
    }
  }

  // Saves (body) or removes (body null) the plan of one exam, then reloads the next dates.
  // `field` takes a rejected value's message beside its input.
  async function save(key, name, body, controls, field) {
    if (saving.has(key)) return false
    saving.add(key)
    messages.delete(key)
    announce("")
    for (const control of controls) control.disabled = true
    controls[0]?.closest(".plan-block")?.setAttribute("aria-busy", "true")
    const path = planPath + "/" + encodeURIComponent(key)
    try {
      if (body === null) {
        await hooks.request(path, { method: "DELETE" })
      } else {
        await hooks.request(path + "?" + new URLSearchParams({ timezone: timeZone }),
          { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      }
    } catch (error) {
      saving.delete(key)
      const text = saveProblem(error, body)
      const gone = body === null && error?.status === 404
      if (field && error?.status === 422) {
        for (const control of controls) control.disabled = false
        controls[0]?.closest(".plan-block")?.removeAttribute("aria-busy")
        showFieldError(field.input, field.error, text)
        announce(text, true)
        return false
      }
      messages.set(key, { text, error: !gone })
      announce(text, !gone)
      // A missing plan or test means this page is out of date, so that case reloads.
      if (error?.status === 404) await hooks.reload()
      else hooks.redraw()
      focusKey("plan:" + key + ":summary")
      return false
    }
    saving.delete(key)
    drafts.delete(key)
    const text = (body === null ? "Plan removed for " : "Plan saved for ") + name + "."
    messages.set(key, { text, error: false })
    announce(text)
    await hooks.reload()
    focusKey("plan:" + key + ":summary")
    return true
  }

  function focusKey(focus) {
    const node = document.querySelector('[data-focus-key="' + CSS.escape(focus) + '"]')
    if (node) {
      node.focus()
      return true
    }
    return false
  }

  // ----- Intervals mentioned in publications (5.6) -----

  function stateOf(key) {
    if (!evidence.has(key)) evidence.set(key, { open: false, state: "idle", data: null, all: false })
    return evidence.get(key)
  }

  function evidenceSection(key, name, rowId) {
    const state = stateOf(key)
    const wrap = el("div", "plan-evidence")
    const id = rowId + "-evidence"
    const toggle = el("button", "plan-evidence-toggle")
    toggle.type = "button"
    toggle.dataset.focusKey = "plan:" + key + ":evidence"
    toggle.setAttribute("aria-expanded", String(state.open))
    toggle.setAttribute("aria-controls", id)
    labelControl(toggle, "Intervals mentioned in publications (found by AI)", name)
    const body = el("div", "plan-evidence-body")
    body.id = id
    body.hidden = !state.open
    body.dataset.evidence = key
    toggle.addEventListener("click", () => {
      state.open = !state.open
      toggle.setAttribute("aria-expanded", String(state.open))
      body.hidden = !state.open
      if (state.open && (state.state === "idle" || state.state === "error")) loadEvidence(key, name)
    })
    if (state.open) fillEvidence(body, key, name)
    wrap.append(toggle, body)
    return wrap
  }

  function readMentions(data) {
    const list = Array.isArray(data?.mentions) ? data.mentions : []
    return list.map((mention, index) => ({ mention: object(mention), index }))
      .filter(({ mention }) => {
        if (!mention || !str(mention.mention_id) || !str(mention.quote)) return false
        const interval = object(mention.interval)
        if (!interval || !validInterval(interval.every_low, interval.unit)) return false
        if (interval.every_high !== null && interval.every_high !== undefined &&
          !(validInterval(interval.every_high, interval.unit) && interval.every_high > interval.every_low)) return false
        // A population other than "not stated" always comes with its words (ER1).
        if (mention.population !== "not_stated" && (!Object.hasOwn(populationWords, mention.population ?? "") || !str(mention.population_span))) return false
        // Never offered, whatever the route sends (A-7, 5.6).
        if (["retracted", "withdrawn"].includes(mention.status) || mention.kind === "trial") return false
        if (["animal", "in_vitro"].includes(mention.population_tag)) return false
        return true
      })
  }

  function studyTypes(mention) {
    const raw = Array.isArray(mention.study_type) ? mention.study_type : typeof mention.study_type === "string" ? [mention.study_type] : []
    return raw.map(str).filter(Boolean).map((value) => value.toLowerCase().replace(/[\s-]+/g, "_"))
  }

  function curated(mention) {
    return mention.review === "reviewed" || mention.review === "curated"
  }

  function preprint(mention) {
    return mention.is_preprint === true || mention.kind === "preprint"
  }

  // Peer-reviewed, then "Not curated", then preprints; then indexed type; then newest date;
  // then the route's own order. Never the AI's statement kind, never the interval (A-6, M7).
  function ordered(entries) {
    const tier = (mention) => (preprint(mention) ? 2 : curated(mention) ? 0 : 1)
    const rank = (mention) => Math.min(3, ...studyTypes(mention).map((type) => typeRanks.get(type) ?? 3))
    return entries.toSorted((first, second) =>
      tier(first.mention) - tier(second.mention) ||
      rank(first.mention) - rank(second.mention) ||
      str(second.mention.published_date).localeCompare(str(first.mention.published_date)) ||
      first.index - second.index)
  }

  async function loadEvidence(key, name) {
    const state = stateOf(key)
    state.state = "loading"
    state.data = null
    redrawEvidence(key, name)
    try {
      const answer = await hooks.request(topicsPath + encodeURIComponent("exam:" + key) + "/intervals?limit=50")
      if (!object(answer)) throw new Error("Unexpected answer")
      state.data = answer
      state.state = "done"
    } catch (error) {
      state.data = null
      // A 404 is a topic the research library does not list (unknown or turned off).
      state.state = error?.status === 404 && error.research === "not_found" ? "not_found"
        : error?.status === 503 && ["not_configured", "config_invalid", "disabled"].includes(error.researchStorage) ? "not_set_up" : "error"
    }
    redrawEvidence(key, name)
  }

  function redrawEvidence(key, name) {
    const body = document.querySelector('[data-evidence="' + CSS.escape(key) + '"]')
    if (body && !body.hidden) fillEvidence(body, key, name)
  }

  function fillEvidence(body, key, name) {
    const state = stateOf(key)
    const status = el("p", "plan-evidence-status")
    status.tabIndex = -1
    status.dataset.focusKey = "plan:" + key + ":evidence-status"
    const nodes = [status]
    const answerState = state.state === "done" ? str(state.data?.state) : state.state
    if (state.state === "loading" || state.state === "idle") {
      status.textContent = "Loading publications…"
      body.replaceChildren(...nodes)
      return
    }
    if (answerState === "not_set_up" || answerState === "not_found") {
      status.textContent = answerState === "not_found" ? words.notFound : words.notSetUp
      body.replaceChildren(...nodes)
      return
    }
    if (state.state === "error" || answerState === "unavailable" || !["ready", "paused", "not_run"].includes(answerState)) {
      status.textContent = words.unavailable
      const retry = el("button", "plan-evidence-retry")
      retry.type = "button"
      retry.dataset.focusKey = "plan:" + key + ":evidence-retry"
      labelControl(retry, "Try again", "publications for " + name)
      retry.addEventListener("click", () => {
        loadEvidence(key, name).then(() => focusKey("plan:" + key + ":evidence-status"))
      })
      nodes.push(retry)
      body.replaceChildren(...nodes)
      return
    }
    nodes.push(el("p", "plan-evidence-notice", words.notice))
    if (answerState === "paused" && state.data.paused_reason === "disabled") {
      nodes.push(el("p", "item-meta", words.turnedOff))
    } else if (answerState === "paused") {
      const reason = pausedWords.get(str(state.data.paused_reason)) ?? "see the Research page for details"
      nodes.push(el("p", "item-meta", "Finding intervals in new publications is paused: " + reason + "."))
    }
    const mentions = ordered(readMentions(state.data)).map(({ mention }) => mention)
    if (!mentions.length && answerState === "not_run") {
      status.textContent = words.notRun
      body.replaceChildren(...nodes)
      return
    }
    if (answerState === "not_run") nodes.push(el("p", "item-meta", words.notRun))
    if (!mentions.length) {
      const indexed = Number.isInteger(state.data.items_indexed) && state.data.items_indexed >= 0 ? state.data.items_indexed : null
      status.textContent = indexed === null
        ? "No interval statements were found for this test in the publications indexed for it. That does not mean no guidance exists."
        : "No interval statements were found for this test in the " + indexed + " " + plural(indexed, "publication", "publications") +
          " indexed for it. That does not mean no guidance exists."
      body.replaceChildren(...nodes)
      return
    }
    status.classList.add("visually-hidden")
    status.textContent = "Publications listed for " + name + "."
    const list = el("ol", "evidence-list")
    list.setAttribute("aria-label", "Intervals mentioned in publications, " + name)
    const shown = state.all ? mentions : mentions.slice(0, evidenceFirst)
    list.append(...shown.map((mention, index) => mentionItem(mention, key, name, index)))
    nodes.push(list)
    if (shown.length < mentions.length) {
      const more = el("button", "plan-evidence-more")
      more.type = "button"
      more.dataset.focusKey = "plan:" + key + ":evidence-more"
      labelControl(more, "Show more", "publications for " + name)
      more.addEventListener("click", () => {
        state.all = true
        fillEvidence(body, key, name)
        focusKey("plan:" + key + ":mention-" + evidenceFirst)
      })
      nodes.push(more)
    }
    body.replaceChildren(...nodes)
  }

  // The quote as three text nodes, with the located interval span in <strong> (L7). The
  // offset counts characters (code points), as the server records it.
  function quoteNode(quote, offset, span) {
    const block = el("blockquote", "evidence-quote")
    const chars = Array.from(quote)
    const length = Array.from(span ?? "").length
    if (Number.isInteger(offset) && offset >= 0 && length > 0 && chars.slice(offset, offset + length).join("") === span) {
      const strong = document.createElement("strong")
      strong.append(document.createTextNode(span))
      block.append(document.createTextNode(chars.slice(0, offset).join("")), strong,
        document.createTextNode(chars.slice(offset + length).join("")))
    } else {
      block.append(document.createTextNode(quote))
    }
    return block
  }

  function aboutLine(population, span) {
    const words_ = str(span)
    if (population === "not_stated" || !Object.hasOwn(populationWords, population ?? "") || !words_) {
      return el("p", "evidence-about", "About: not stated in the quote.")
    }
    const line = el("p", "evidence-about", "About: “" + words_ + "”")
    line.append(el("span", "evidence-ai", " (category chosen by AI: " + populationWords[population] + ")"))
    return line
  }

  function citation(title, journal, year) {
    const cite = str(title)
    if (!cite) return null
    const line = el("p", "evidence-cite")
    line.append(el("cite", "", cite))
    const rest = [str(journal), Number.isInteger(year) ? String(year) : str(year)].filter(Boolean).join(", ")
    if (rest) line.append(". " + rest)
    return line
  }

  function foundBy(basis) {
    return basis === "full_text"
      ? "Found by AI in the full text. Not checked by a person."
      : "Found by AI in the abstract. Not checked by a person."
  }

  function publicationType(mention) {
    if (preprint(mention)) return "Publication type: Preprint, not peer reviewed"
    const types = studyTypes(mention).map((type) => typeWords.get(type) ?? type.replace(/_/g, " "))
    if (!types.length) return "Publication type: not indexed"
    const text = types.join(", ")
    return "Publication type: " + text[0].toUpperCase() + text.slice(1) + " (indexed by PubMed)"
  }

  function mentionLabels(mention) {
    const found = []
    if (preprint(mention)) found.push(labels.preprint)
    if (mention.kind === "trial") found.push(labels.trial)
    if (mention.status === "corrected") found.push(labels.corrected)
    if (mention.status === "concern") found.push(labels.concern)
    const flags = Array.isArray(mention.journal_flags) ? mention.journal_flags.map(str) : []
    if (flags.includes("suspected_hijacked") || flags.includes("is_suspected_hijacked")) found.push(labels.hijacked)
    if (!curated(mention)) found.push(labels.notCurated)
    return found
  }

  function mentionLinks(mention, key) {
    const links = []
    // The route sends [{kind, url}]; the name comes from the kind, never from the data.
    const raw = Array.isArray(mention.links) ? mention.links : []
    for (const link of raw) {
      const label = Object.hasOwn(linkKindWords, str(link?.kind)) ? linkKindWords[link.kind] : ""
      const href = label ? safeUrl(link.url) : ""
      if (href && !links.some((known) => known.href === href)) links.push({ label, href, external: true })
    }
    links.push({ label: "This test on the Research page", href: "/research?" + new URLSearchParams({ topic: "exam:" + key }), external: false })
    return links
  }

  function linkList(links) {
    const list = el("ul", "evidence-links")
    for (const link of links) {
      const anchor = el("a", "", link.label)
      anchor.href = link.href
      if (link.external) {
        anchor.target = "_blank"
        anchor.rel = "noopener noreferrer"
        anchor.referrerPolicy = "no-referrer"
        anchor.append(el("span", "visually-hidden", " (opens in a new tab)"))
      }
      const item = el("li")
      item.append(anchor)
      list.append(item)
    }
    return list
  }

  // The AI's statement kind. A preprint is never called a guideline or consensus (HS-BATCH-1).
  function statementLine(mention) {
    const kind = mention.statement_kind ?? ""
    if (!Object.hasOwn(statementWords, kind)) return ""
    if (kind === "guideline_or_consensus" && preprint(mention)) return "Statement type: not shown. A preprint is not peer reviewed, so it is not presented as a guideline or consensus."
    return "Statement type: " + statementWords[kind] + " (chosen by AI)"
  }

  function intervalLine(mention) {
    const interval = mention.interval
    return "Interval mentioned: " + rangeText(interval.every_low, interval.every_high, interval.unit)
  }

  function mentionItem(mention, key, name, index) {
    const item = el("li", "evidence-item")
    item.tabIndex = -1
    item.dataset.focusKey = "plan:" + key + ":mention-" + index
    item.append(el("p", "evidence-lead", words.lead),
      quoteNode(mention.quote, mention.interval.offset, str(mention.interval.as_printed)),
      aboutLine(mention.population, mention.population_span),
      el("p", "evidence-interval", intervalLine(mention)),
      el("p", "evidence-type", publicationType(mention)))
    const statement = statementLine(mention)
    if (statement) item.append(el("p", "evidence-ai", statement))
    const year = isoDay(mention.published_date) || /^\d{4}/.test(str(mention.published_date)) ? str(mention.published_date).slice(0, 4) : ""
    const cite = citation(mention.title, mention.journal, year)
    if (cite) item.append(cite)
    item.append(linkList(mentionLinks(mention, key)))
    const found = mentionLabels(mention)
    if (found.length) {
      const badges = el("ul", "evidence-badges")
      badges.setAttribute("aria-label", "Labels")
      badges.append(...found.map((label) => el("li", "tag", label)))
      item.append(badges)
    }
    item.append(el("p", "item-meta evidence-found", foundBy(mention.basis)))
    const use = el("button", "evidence-use")
    use.type = "button"
    use.dataset.focusKey = "plan:" + key + ":use-" + mention.mention_id
    labelControl(use, "Use this interval…", name)
    use.addEventListener("click", () => openDialog(key, name, mention, use.dataset.focusKey))
    item.append(use)
    return item
  }

  // ----- Choose dialog (5.7): nothing pre-selected, the About line and AI label repeated -----

  function dialogParts() {
    return {
      dialog: document.getElementById("evidence-dialog"),
      title: document.getElementById("evidence-dialog-title"),
      body: document.getElementById("evidence-dialog-body"),
      error: document.getElementById("evidence-dialog-error"),
      use: document.getElementById("evidence-use"),
      cancel: document.getElementById("evidence-cancel"),
      form: document.getElementById("evidence-form"),
    }
  }

  function anchorDate(key) {
    const last = object(entry(key)?.last)
    return isoDay(last?.date) ? last.date : null
  }

  function openDialog(key, name, mention, returnKey) {
    const parts = dialogParts()
    if (!parts.dialog || typeof parts.dialog.showModal !== "function") return
    const interval = mention.interval
    const range = Number.isInteger(interval.every_high)
    choosing = { key, name, mention, returnKey, every: range ? null : interval.every_low, busy: false }
    parts.title.textContent = "Use an interval mentioned in a publication for " + name
    parts.error.textContent = ""
    const nodes = [
      el("p", "evidence-lead", words.lead),
      quoteNode(mention.quote, interval.offset, str(interval.as_printed)),
      aboutLine(mention.population, mention.population_span),
      el("p", "evidence-interval", intervalLine(mention)),
      el("p", "evidence-type", publicationType(mention)),
    ]
    const statement = statementLine(mention)
    if (statement) nodes.push(el("p", "evidence-ai", statement))
    const year = /^\d{4}/.test(str(mention.published_date)) ? str(mention.published_date).slice(0, 4) : ""
    const cite = citation(mention.title, mention.journal, year)
    if (cite) nodes.push(cite)
    nodes.push(el("p", "item-meta evidence-found", foundBy(mention.basis)))
    let input = null
    if (range) {
      input = el("input")
      input.type = "number"
      input.min = String(interval.every_low)
      input.max = String(interval.every_high)
      input.step = "1"
      input.inputMode = "numeric"
      input.value = ""
      const field = fieldBox("evidence-every", "Choose a number from " + interval.every_low + " to " + interval.every_high +
        " (" + units[interval.unit][1] + ")", input)
      input.setAttribute("aria-describedby", "evidence-dialog-error")
      nodes.push(field)
    }
    const preview = el("p", "evidence-preview")
    preview.id = "evidence-preview"
    nodes.push(preview)
    parts.body.replaceChildren(...nodes)
    const showPreview = () => {
      const anchor = anchorDate(key)
      preview.replaceChildren()
      if (!anchor) {
        preview.append(words.noSample + " " + words.fromPublication + " " + words.clinician)
      } else {
        preview.append("Your next date will be counted from your sample on ", dateNode(anchor), ": ")
        preview.append(choosing.every ? dateNode(addInterval(anchor, choosing.every, interval.unit)) : "the date shows once you choose a number")
        preview.append(". " + words.fromPublication + " " + words.clinician)
      }
      if (choosing.every) parts.use.removeAttribute("aria-disabled")
      else parts.use.setAttribute("aria-disabled", "true")
    }
    if (input) {
      input.addEventListener("input", () => {
        const number = Number(input.value.trim())
        const fits = /^\d+$/.test(input.value.trim()) && number >= interval.every_low && number <= interval.every_high
        choosing.every = fits ? number : null
        parts.error.textContent = ""
        input.removeAttribute("aria-invalid")
        showPreview()
      })
    }
    showPreview()
    parts.use.disabled = false
    parts.cancel.disabled = false
    parts.dialog.showModal()
    parts.title.focus()
  }

  function closeDialog(focus) {
    const parts = dialogParts()
    const state = choosing
    choosing = null
    if (parts.dialog?.open) parts.dialog.close()
    if (!state || focus === "none") return
    if (focus === "summary") focusKey("plan:" + state.key + ":summary")
    else if (!focusKey(state.returnKey) && !focusKey("plan:" + state.key + ":evidence")) document.getElementById("results-title")?.focus()
  }

  async function submitDialog(event) {
    event.preventDefault()
    const parts = dialogParts()
    const state = choosing
    if (!state || state.busy) return
    const interval = state.mention.interval
    if (!state.every) {
      const input = document.getElementById("evidence-every")
      parts.error.textContent = "Choose a number from " + interval.every_low + " to " + interval.every_high + "."
      input?.setAttribute("aria-invalid", "true")
      input?.focus()
      return
    }
    state.busy = true
    parts.use.disabled = true
    parts.cancel.disabled = true
    parts.form.setAttribute("aria-busy", "true")
    parts.error.textContent = ""
    const body = { mode: "interval", every: state.every, unit: interval.unit, mention_id: state.mention.mention_id }
    try {
      await hooks.request(planPath + "/" + encodeURIComponent(state.key) + "?" + new URLSearchParams({ timezone: timeZone }),
        { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    } catch (error) {
      state.busy = false
      parts.use.disabled = false
      parts.cancel.disabled = false
      parts.form.removeAttribute("aria-busy")
      parts.error.textContent = saveProblem(error, body)
      parts.use.focus()
      return
    }
    parts.form.removeAttribute("aria-busy")
    drafts.delete(state.key)
    const text = "Plan saved for " + state.name + "."
    messages.set(state.key, { text, error: false })
    announce(text)
    closeDialog("none")
    await hooks.reload()
    focusKey("plan:" + state.key + ":summary")
  }

  function wireDialog() {
    const parts = dialogParts()
    if (!parts.dialog) return
    parts.form.addEventListener("submit", submitDialog)
    parts.cancel.addEventListener("click", () => closeDialog("trigger"))
    // Escape closes the dialog; focus goes back to the button that opened it.
    parts.dialog.addEventListener("cancel", (event) => {
      event.preventDefault()
      if (!choosing?.busy) closeDialog("trigger")
    })
  }

  // ----- "Tests with a next date" (9.2): date order only, never by state (ER5) -----
  function renderDates(list, empty) {
    if (!plan) {
      list.replaceChildren()
      list.hidden = true
      empty.hidden = true
      return
    }
    const dated = Object.entries(plan.tests)
      .map(([key, item]) => ({ key, item: object(item), next: nextOf(object(item)) }))
      .filter(({ item, next }) => item && isoDay(next.date) && ["upcoming", "today", "passed"].includes(next.state))
      .toSorted((first, second) => first.next.date.localeCompare(second.next.date) ||
        testName(first.key).localeCompare(testName(second.key)) || first.key.localeCompare(second.key))
    const focused = list.contains(document.activeElement) ? document.activeElement?.dataset?.focusKey : ""
    list.replaceChildren(...dated.map(({ key, item, next }) => {
      const row = el("li", "plan-date")
      const name = testName(key)
      const heading = el("h4")
      const address = hooks.rowAddress(key)
      if (address) {
        const link = el("a", "", name)
        link.href = "#" + address
        link.dataset.focusKey = "plan-list:" + key
        heading.append(link)
      } else {
        heading.textContent = name
      }
      row.append(heading, ...nextNodes(next, "list"))
      if (!address) row.append(...pendingNodes(key, name))
      if (!address && item.is_panel === true) row.append(el("p", "item-meta", "Results are listed under the panel’s tests."))
      return row
    }))
    list.hidden = dated.length === 0
    empty.hidden = dated.length > 0
    if (focused) focusKey(focused)
  }

  return {
    timeZone,
    configure(given) {
      hooks = given
      wireDialog()
    },
    // The exam-plan answer; throws on an unreadable one so the caller shows the failure.
    set(raw) {
      plan = read(raw)
    },
    clear() {
      plan = null
    },
    get loaded() {
      return plan !== null
    },
    path() {
      return planPath + "?" + new URLSearchParams({ timezone: timeZone })
    },
    rowNext,
    pendingNodes,
    historyBlock,
    planBlock,
    renderDates,
    placement,
    get dialogOpen() {
      return choosing !== null
    },
  }
})()
