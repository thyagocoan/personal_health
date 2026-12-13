"use strict"

// Medicines and supplements (HEALTH_RECORD_EXTENSIONS.md 3.3, 3.4 and 3.6, task EXT-19).
// One script for the list page (/medicines) and its print view (/medicines/print).
// A record only: text the owner typed is shown as typed. Nothing is parsed, checked, compared,
// suggested or worked out, and dose dates are only ever entered by the owner.

const byId = (id) => document.getElementById(id)
const apiPath = "/v1/medicines"
const requestTimeout = 15000
const idPattern = /^[0-9a-f]{32}$/
const datePattern = /^\d{4}-\d{2}-\d{2}$/
const timePattern = /^([01]\d|2[0-3]):[0-5]\d$/
const dateFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" })
const kindWords = { medicine: "Medicine", supplement: "Supplement" }
const formWords = {
  tablet: "Tablet", capsule: "Capsule", liquid: "Liquid", injection: "Injection", topical: "Topical",
  patch: "Patch", inhaler: "Inhaler", drops: "Drops", powder: "Powder", other: "Other form",
}
// Group order follows the server's sort (design 3.3). The first heading is fixed text (M-3).
const currentHeading = "Current (by the dates you entered)"
const groupOrder = [
  ["current", currentHeading],
  ["starts_later", "Starts later"],
  ["stopped", "Stopped"],
  ["no_dates", "No dates entered"],
]
const limits = { name: 120, text: 200, notes: 2000, doseNote: 500 }
const doseLimit = 50

const text = {
  loading: "Loading your list…",
  unreadable: "Medicines could not be read on this PC.",
  storage: "Local storage is unavailable right now. Try again in a moment.",
  offline: "Your list could not be loaded. Check that the dashboard is still running, then try again.",
  notEntered: "Not entered",
  noStop: "No stop date entered",
  noStart: "Start date not set",
  amountLabel: "Amount (as entered)",
  scheduleLabel: "Schedule (as entered)",
  // Fixed texts of design section 12 (M-1): changes need health-safety review.
  dosesLabel: "Doses you logged (may be incomplete)",
  saveConflict: "This entry was changed in another window, so your changes were not saved. Reload the list, then edit it again.",
  saveMissing: "This entry is no longer on your list. Reload the list to see it as it is now.",
  saveInvalid: "The entry could not be saved. Check the fields and try again.",
  saveTooLong: "This entry is too long to save. Shorten the notes and try again.",
  saveStorage: "Local storage is unavailable right now. Nothing was saved. Try again in a moment.",
  saveOffline: "The entry could not be saved. Check that the dashboard is still running, then try again.",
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

// ----- Shared helpers ------------------------------------------------------------------------

let storage = null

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
    error.storage = storage ? await storage.report(response) : ""
    throw error
  }
  storage?.recovered()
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

function formatDate(value) {
  if (!validDate(value)) return ""
  const [year, month, day] = value.split("-").map(Number)
  return dateFormat.format(new Date(Date.UTC(year, month - 1, day)))
}

function isoDate(date) {
  return date.toISOString().slice(0, 10)
}

function addDays(value, days) {
  const [year, month, day] = value.split("-").map(Number)
  return isoDate(new Date(Date.UTC(year, month - 1, day + days)))
}

// The browser's own calendar date, used until the server's date is known.
function localToday() {
  const now = new Date()
  return isoDate(new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate())))
}

function counted(number, noun, plural = noun + "s") {
  return number + " " + (number === 1 ? noun : plural)
}

function kindWord(value) {
  return kindWords[value] ?? "Kind not recorded"
}

function formWord(value) {
  return formWords[value] ?? "Form not recorded"
}

// The dates line of an entry, in the words of design section 12.
function datesLine(item) {
  const parts = []
  const start = formatDate(item.start_date)
  const stop = formatDate(item.stop_date)
  if (!start) parts.push(text.noStart)
  else parts.push((item.dated === "starts_later" ? "Starts " : "Started ") + start)
  if (!stop) parts.push(text.noStop)
  else parts.push((item.dated === "stopped" ? "Stopped " : "Stop date ") + stop)
  return parts.join(" · ")
}

function doseCountText(item) {
  if (!Number.isInteger(item.dose_count) || item.dose_count < 0) return text.dosesLabel + ": not available"
  const last = formatDate(item.last_dose_on)
  return text.dosesLabel + ": " + item.dose_count + (last ? " · Last logged " + last : "")
}

function validItem(item) {
  return item && typeof item === "object" && idPattern.test(item.id ?? "") && typeof item.name === "string"
}

function itemsOf(payload) {
  return Array.isArray(payload?.medicines) ? payload.medicines.filter(validItem) : []
}

if (document.body.classList.contains("med-print")) initPrint()
else initList()

// ----- List page -----------------------------------------------------------------------------

function initList() {
  const status = byId("page-status")
  const pageError = byId("page-error")
  const retry = byId("page-retry")
  const groupsNode = byId("med-groups")
  const empty = byId("med-empty")
  const addButton = byId("add-medicine")
  const editor = byId("editor")
  const editorForm = byId("editor-form")
  const doseEditor = byId("dose-editor")
  const doseForm = byId("dose-form")
  const confirm = byId("confirm")

  let items = []
  let today = localToday()
  let loaded = false
  let loading = null
  let hashHandled = false
  // Page memory only: which collapsed groups, narrow cards and dose lists are open.
  const openGroups = new Set()
  const openCards = new Set()
  const openDoses = new Set()
  const doseCache = new Map()
  let editing = null
  let doseEditing = null
  let confirming = null
  let returnFocus = null

  storage = storageNotice((node) => document.querySelector("#medicines-content > .intro").after(node), () => load())

  retry.addEventListener("click", () => load())
  addButton.addEventListener("click", () => openEditor(null, addButton))
  window.addEventListener("hashchange", () => focusFromHash())

  wireSegments("kind", byId("kind-select"))
  wireSegments("form", byId("form-select"))

  async function load() {
    if (loading) return loading
    loading = (async () => {
      setText(pageError, "")
      retry.hidden = true
      if (!loaded) setText(status, text.loading)
      try {
        const payload = await request(apiPath)
        if (validDate(payload?.today)) today = payload.today
        items = itemsOf(payload)
        loaded = true
        addButton.disabled = false
        render()
        setText(status, items.length ? counted(items.length, "item") + " on your list." : "")
        focusFromHash()
      } catch (error) {
        setText(status, "")
        if (error.storage) setText(pageError, text.storage)
        else if (error.status === 503) setText(pageError, text.unreadable)
        else setText(pageError, text.offline)
        retry.hidden = false
        if (!loaded) {
          groupsNode.replaceChildren()
          empty.hidden = true
        }
      } finally {
        loading = null
      }
    })()
    return loading
  }

  function render() {
    empty.hidden = items.length > 0
    const byGroup = new Map(groupOrder.map(([key]) => [key, []]))
    for (const item of items) (byGroup.get(item.dated) ?? byGroup.get("no_dates")).push(item)
    const sections = []
    for (const [key, label] of groupOrder) {
      const list = byGroup.get(key)
      if (!list.length) continue
      sections.push(key === "current" ? currentSection(label, list) : collapsedSection(key, label, list))
    }
    groupsNode.replaceChildren(...sections)
  }

  function currentSection(label, list) {
    const section = element("section", "med-group")
    section.setAttribute("aria-labelledby", "group-current")
    const heading = element("h2", "med-group-title")
    heading.id = "group-current"
    heading.append(label, " ", element("span", "med-count", String(list.length)))
    section.append(heading, cardList(list))
    return section
  }

  function collapsedSection(key, label, list) {
    const details = element("details", "med-group med-group-collapsed")
    details.id = "group-" + key
    details.open = openGroups.has(key)
    details.addEventListener("toggle", () => {
      if (details.open) openGroups.add(key)
      else openGroups.delete(key)
    })
    const summary = element("summary", "med-group-summary")
    summary.append(label, " ", element("span", "med-count", String(list.length)))
    details.append(summary, cardList(list))
    return details
  }

  function cardList(list) {
    const ul = element("ul", "med-cards")
    for (const item of list) {
      const li = element("li")
      li.append(card(item))
      ul.append(li)
    }
    return ul
  }

  function card(item) {
    const base = "medicine-" + item.id
    const article = element("article", "med-card health-card")
    article.id = base
    article.dataset.open = String(openCards.has(item.id))
    article.setAttribute("aria-labelledby", base + "-name")

    const head = element("div", "med-card-head")
    const title = element("div", "med-card-title")
    const name = element("h3", "med-card-name", item.name)
    name.id = base + "-name"
    name.tabIndex = -1
    title.append(name, element("p", "med-card-sub", formWord(item.form) + " · " + kindWord(item.kind)))
    const toggle = element("button", "med-card-toggle", "Details")
    toggle.type = "button"
    toggle.setAttribute("aria-expanded", String(openCards.has(item.id)))
    toggle.setAttribute("aria-controls", base + "-more")
    toggle.setAttribute("aria-describedby", base + "-name")
    toggle.addEventListener("click", () => {
      const open = article.dataset.open !== "true"
      article.dataset.open = String(open)
      toggle.setAttribute("aria-expanded", String(open))
      if (open) openCards.add(item.id)
      else openCards.delete(item.id)
    })
    head.append(title, toggle)

    const dates = element("p", "med-dates", datesLine(item))

    const more = element("div", "med-card-more")
    more.id = base + "-more"
    const fields = element("dl", "med-fields")
    fields.append(
      field(text.amountLabel, str(item.amount_text)),
      field(text.scheduleLabel, str(item.schedule_text)),
    )
    more.append(fields, element("p", "med-dose-count", doseCountText(item)))
    if (str(item.notes)) {
      const notes = element("div", "med-notes")
      notes.append(element("p", "med-label", "Notes"), element("p", "med-notes-text", item.notes))
      more.append(notes)
    }

    const actions = element("div", "med-actions")
    const logDose = actionButton("Log a dose", base + "-name")
    logDose.addEventListener("click", () => openDoseEditor(item, null, logDose))
    const dosesButton = actionButton("Doses", base + "-name")
    dosesButton.setAttribute("aria-expanded", String(openDoses.has(item.id)))
    dosesButton.setAttribute("aria-controls", base + "-doses")
    const edit = actionButton("Edit", base + "-name")
    edit.addEventListener("click", () => openEditor(item, edit))
    const remove = actionButton("Delete", base + "-name")
    remove.addEventListener("click", () => confirmDeleteMedicine(item, remove))
    actions.append(logDose, dosesButton, edit, remove)

    const panel = element("div", "med-doses-panel")
    panel.id = base + "-doses"
    panel.hidden = !openDoses.has(item.id)
    dosesButton.addEventListener("click", () => {
      const open = panel.hidden
      panel.hidden = !open
      dosesButton.setAttribute("aria-expanded", String(open))
      if (open) {
        openDoses.add(item.id)
        loadDoses(item, panel)
      } else {
        openDoses.delete(item.id)
      }
    })
    if (!panel.hidden) loadDoses(item, panel)
    more.append(actions, panel)
    article.append(head, dates, more)
    return article
  }

  function field(label, value) {
    const row = element("div", "med-field")
    const dd = element("dd", value ? "med-value" : "med-value med-missing", value || text.notEntered)
    row.append(element("dt", "", label), dd)
    return row
  }

  function actionButton(label, describedBy) {
    const button = element("button", "", label)
    button.type = "button"
    button.setAttribute("aria-describedby", describedBy)
    return button
  }

  // ----- Dose list ---------------------------------------------------------------------------

  async function loadDoses(item, panel, before = null) {
    const statusNode = panel.querySelector(".med-doses-status") ?? element("p", "feedback med-doses-status")
    statusNode.setAttribute("role", "status")
    if (!statusNode.isConnected) panel.replaceChildren(statusNode)
    const cached = doseCache.get(item.id)
    if (!before && !cached) setText(statusNode, "Loading doses…")
    const query = new URLSearchParams({ limit: String(doseLimit) })
    if (before) query.set("before", before)
    try {
      const payload = await request(`${apiPath}/${item.id}/doses?${query}`)
      const doses = (Array.isArray(payload?.doses) ? payload.doses : []).filter((dose) => idPattern.test(dose?.id ?? "") && validDate(dose.taken_on))
      const next = typeof payload?.next_before === "string" && payload.next_before ? payload.next_before : null
      const list = before && cached ? cached.doses.concat(doses) : doses
      doseCache.set(item.id, { doses: list, next })
      renderDoses(item, panel, statusNode)
      // "Show earlier doses" is replaced by the page it loaded: focus its first dose.
      if (before && doses.length) byId("dose-" + doses[0].id)?.focus()
    } catch (error) {
      if (!panel.isConnected) return
      const message = error.storage ? text.storage : error.status === 503 ? "Doses could not be read on this PC." : "Doses could not be loaded. Try again."
      if (before && cached) {
        // Earlier doses could not be loaded: keep the doses already shown, and the button.
        renderDoses(item, panel, statusNode)
        setText(statusNode, message)
        return
      }
      setText(statusNode, message)
      const again = element("button", "med-doses-retry", "Try again")
      again.type = "button"
      again.addEventListener("click", () => loadDoses(item, panel, before))
      panel.replaceChildren(statusNode, again)
    }
  }

  function renderDoses(item, panel, statusNode) {
    const { doses, next } = doseCache.get(item.id)
    const nodes = [statusNode]
    if (!doses.length) {
      setText(statusNode, "No doses logged.")
    } else {
      setText(statusNode, counted(doses.length, "dose") + " shown, newest first.")
      const ol = element("ol", "med-dose-list")
      for (const dose of doses) {
        const li = element("li", "med-dose")
        const when = formatDate(dose.taken_on) + (timePattern.test(dose.time ?? "") ? " · " + dose.time : "")
        const whenNode = element("p", "med-dose-when", when)
        whenNode.id = "dose-" + dose.id
        whenNode.tabIndex = -1
        li.append(whenNode)
        const amount = str(dose.amount_text)
        li.append(element("p", amount ? "med-dose-amount" : "med-dose-amount med-missing", amount ? text.amountLabel + ": " + amount : "Amount not entered"))
        if (str(dose.note)) li.append(element("p", "med-dose-note", dose.note))
        const actions = element("div", "med-dose-actions")
        const edit = element("button", "", "Edit")
        edit.type = "button"
        edit.setAttribute("aria-label", "Edit dose of " + formatDate(dose.taken_on))
        edit.addEventListener("click", () => openDoseEditor(item, dose, edit))
        const remove = element("button", "", "Delete")
        remove.type = "button"
        remove.setAttribute("aria-label", "Delete dose of " + formatDate(dose.taken_on))
        remove.addEventListener("click", () => confirmDeleteDose(item, dose, remove))
        actions.append(edit, remove)
        li.append(actions)
        ol.append(li)
      }
      nodes.push(ol)
    }
    if (next) {
      const earlier = element("button", "med-doses-more", "Show earlier doses")
      earlier.type = "button"
      earlier.addEventListener("click", () => loadDoses(item, panel, next))
      nodes.push(earlier)
    }
    panel.replaceChildren(...nodes)
  }

  // ----- Dialogs -----------------------------------------------------------------------------

  function openDialog(dialog, opener, focusTarget) {
    returnFocus = opener
    if (!dialog.open) dialog.showModal()
    focusTarget.focus()
  }

  function closeDialog(dialog, focusTarget = returnFocus) {
    if (dialog.open) dialog.close()
    const target = focusTarget?.isConnected ? focusTarget : byId("page-title")
    target?.focus()
  }

  for (const [dialog, cancel] of [[editor, "editor-cancel"], [doseEditor, "dose-cancel"], [confirm, "confirm-cancel"]]) {
    byId(cancel).addEventListener("click", () => closeDialog(dialog))
    // Escape closes the dialog; focus goes back to the button that opened it.
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault()
      closeDialog(dialog)
    })
  }

  // A segmented control (radios) and its narrow-screen <select> show the same choice.
  function wireSegments(name, select) {
    const radios = [...document.querySelectorAll(`input[type="radio"][name="${name}"]`)]
    for (const radio of radios) radio.addEventListener("change", () => { if (radio.checked) select.value = radio.value })
    select.addEventListener("change", () => setSegment(name, select, select.value))
  }

  function setSegment(name, select, value) {
    for (const radio of document.querySelectorAll(`input[type="radio"][name="${name}"]`)) radio.checked = radio.value === value
    select.value = value || ""
  }

  function segmentValue(name) {
    return document.querySelector(`input[type="radio"][name="${name}"]:checked`)?.value ?? ""
  }

  function clearErrors(form) {
    for (const node of form.querySelectorAll(".field-error")) setText(node, "")
    for (const node of form.querySelectorAll("[aria-invalid]")) node.removeAttribute("aria-invalid")
    for (const node of form.querySelectorAll(".med-seg-field.is-invalid")) node.classList.remove("is-invalid")
  }

  function fieldError(id, message, control) {
    setText(byId(id), message)
    if (control?.matches?.("fieldset")) {
      control.classList.add("is-invalid")
      byId(control.id === "kind-group" ? "kind-select" : "form-select").setAttribute("aria-invalid", "true")
    } else {
      control?.setAttribute("aria-invalid", "true")
    }
  }

  function focusFirstInvalid(form) {
    // The first visible control with a problem: a segmented control's first radio on a wide
    // screen, its <select> on a narrow one.
    const candidates = form.querySelectorAll("[aria-invalid='true'], .med-seg-field.is-invalid input")
    const target = [...candidates].find((node) => node.getClientRects().length > 0)
    target?.focus()
  }

  // ----- Entry editor ------------------------------------------------------------------------

  function openEditor(item, opener) {
    editing = item
    clearErrors(editorForm)
    setText(byId("editor-error"), "")
    byId("editor-reload").hidden = true
    setText(byId("editor-title"), item ? "Edit " + item.name : "Add a medicine or supplement")
    setSegment("kind", byId("kind-select"), item?.kind ?? "")
    setSegment("form", byId("form-select"), item?.form ?? "")
    byId("med-name").value = item?.name ?? ""
    byId("med-amount").value = str(item?.amount_text)
    byId("med-schedule").value = str(item?.schedule_text)
    byId("med-start").value = validDate(item?.start_date) ? item.start_date : ""
    byId("med-stop").value = validDate(item?.stop_date) ? item.stop_date : ""
    byId("med-notes").value = str(item?.notes)
    const latest = addDays(today, 366)
    byId("med-start").max = latest
    byId("med-stop").max = latest
    byId("editor-save").disabled = false
    openDialog(editor, opener, byId("editor-title"))
  }

  function readEntry() {
    clearErrors(editorForm)
    const entry = {
      kind: segmentValue("kind"),
      name: byId("med-name").value.trim(),
      form: segmentValue("form"),
      amount_text: byId("med-amount").value.trim(),
      schedule_text: byId("med-schedule").value.trim(),
      start_date: byId("med-start").value || null,
      stop_date: byId("med-stop").value || null,
      notes: byId("med-notes").value.trim(),
    }
    let valid = true
    const fail = (id, message, control) => {
      fieldError(id, message, control)
      valid = false
    }
    if (!Object.hasOwn(kindWords, entry.kind)) fail("kind-field-error", "Choose a kind.", byId("kind-group"))
    if (!entry.name) fail("name-field-error", "Enter a name.", byId("med-name"))
    else if (entry.name.length > limits.name) fail("name-field-error", "Use 120 characters or fewer.", byId("med-name"))
    if (!Object.hasOwn(formWords, entry.form)) fail("form-field-error", "Choose a form.", byId("form-group"))
    if (entry.amount_text.length > limits.text) fail("amount-field-error", "Use 200 characters or fewer.", byId("med-amount"))
    if (entry.schedule_text.length > limits.text) fail("schedule-field-error", "Use 200 characters or fewer.", byId("med-schedule"))
    if (entry.notes.length > limits.notes) fail("notes-field-error", "Use 2,000 characters or fewer.", byId("med-notes"))
    const latest = addDays(today, 366)
    const dateProblem = (value) => {
      if (value === null) return ""
      if (!validDate(value)) return "Enter a full date."
      if (value < "1900-01-01" || value > latest) return "Enter a date from 1 Jan 1900 to " + formatDate(latest) + "."
      return ""
    }
    const startProblem = dateProblem(entry.start_date)
    const stopProblem = dateProblem(entry.stop_date)
    // A half-typed date field reports an empty value but is not empty.
    if (byId("med-start").validity.badInput) fail("start-field-error", "Enter a full date.", byId("med-start"))
    else if (startProblem) fail("start-field-error", startProblem, byId("med-start"))
    if (byId("med-stop").validity.badInput) fail("stop-field-error", "Enter a full date.", byId("med-stop"))
    else if (stopProblem) fail("stop-field-error", stopProblem, byId("med-stop"))
    else if (entry.start_date && entry.stop_date && entry.stop_date < entry.start_date) {
      fail("stop-field-error", "The stop date is before the start date.", byId("med-stop"))
    }
    return valid ? entry : null
  }

  editorForm.addEventListener("submit", async (event) => {
    event.preventDefault()
    const save = byId("editor-save")
    if (save.disabled) return
    setText(byId("editor-error"), "")
    byId("editor-reload").hidden = true
    const entry = readEntry()
    if (!entry) {
      setText(byId("editor-error"), "Check the highlighted fields.")
      focusFirstInvalid(editorForm)
      return
    }
    save.disabled = true
    save.setAttribute("aria-busy", "true")
    try {
      const saved = editing
        ? await request(`${apiPath}/${editing.id}`, jsonOptions("PUT", { ...entry, revision: editing.revision }))
        : await request(apiPath, jsonOptions("POST", entry))
      const savedId = idPattern.test(saved?.id ?? "") ? saved.id : editing?.id
      doseCache.delete(savedId)
      editor.close()
      await load()
      setText(status, "Saved " + entry.name + ".")
      const heading = savedId && byId("medicine-" + savedId + "-name")
      if (heading) {
        heading.closest("details")?.setAttribute("open", "")
        heading.focus()
      } else {
        byId("page-title").focus()
      }
    } catch (error) {
      showWriteError(error, byId("editor-error"), byId("editor-reload"))
    } finally {
      save.disabled = false
      save.removeAttribute("aria-busy")
    }
  })

  function showWriteError(error, node, reloadButton) {
    let message = text.saveOffline
    if (error.status === 409) message = text.saveConflict
    else if (error.status === 404) message = text.saveMissing
    else if (error.status === 413) message = text.saveTooLong
    else if (error.status === 422) message = text.saveInvalid
    else if (error.status === 503) message = text.saveStorage
    setText(node, message)
    if (reloadButton) reloadButton.hidden = !(error.status === 409 || error.status === 404)
  }

  for (const [id, dialog] of [["editor-reload", editor], ["dose-reload", doseEditor]]) {
    byId(id).addEventListener("click", async () => {
      dialog.close()
      doseCache.clear()
      await load()
      byId("page-title").focus()
    })
  }

  // ----- Dose editor -------------------------------------------------------------------------

  function openDoseEditor(item, dose, opener) {
    doseEditing = { item, dose }
    clearErrors(doseForm)
    setText(byId("dose-error"), "")
    byId("dose-reload").hidden = true
    setText(byId("dose-title"), dose ? "Edit dose" : "Log a dose")
    setText(byId("dose-for"), item.name + " · " + formWord(item.form))
    byId("dose-date").value = dose && validDate(dose.taken_on) ? dose.taken_on : ""
    byId("dose-date").max = addDays(today, 1)
    byId("dose-time").value = dose && timePattern.test(dose.time ?? "") ? dose.time : ""
    // A new dose's amount starts empty; nothing is prefilled (design 3.3).
    byId("dose-amount").value = dose ? str(dose.amount_text) : ""
    byId("dose-note").value = dose ? str(dose.note) : ""
    byId("dose-copy").hidden = !str(item.amount_text)
    byId("dose-save").disabled = false
    openDialog(doseEditor, opener, byId("dose-title"))
  }

  byId("dose-today").addEventListener("click", () => {
    byId("dose-date").value = localToday()
    byId("dose-date").focus()
  })

  byId("dose-copy").addEventListener("click", () => {
    const listed = str(doseEditing?.item?.amount_text)
    if (!listed) return
    byId("dose-amount").value = listed
    byId("dose-amount").focus()
  })

  function readDose() {
    clearErrors(doseForm)
    const dose = {
      taken_on: byId("dose-date").value,
      time: byId("dose-time").value || null,
      amount_text: byId("dose-amount").value.trim(),
      note: byId("dose-note").value.trim(),
    }
    let valid = true
    const latest = addDays(today, 1)
    if (byId("dose-date").validity.badInput || (dose.taken_on && !validDate(dose.taken_on))) {
      fieldError("dose-date-field-error", "Enter a full date.", byId("dose-date"))
      valid = false
    } else if (!dose.taken_on) {
      fieldError("dose-date-field-error", "Enter the date the dose was taken.", byId("dose-date"))
      valid = false
    } else if (dose.taken_on < "1900-01-01" || dose.taken_on > latest) {
      fieldError("dose-date-field-error", "Enter a date from 1 Jan 1900 to " + formatDate(latest) + ".", byId("dose-date"))
      valid = false
    }
    if (byId("dose-time").validity.badInput || (dose.time && !timePattern.test(dose.time))) {
      fieldError("dose-time-field-error", "Enter a time as hours and minutes, or leave it empty.", byId("dose-time"))
      valid = false
    }
    if (dose.amount_text.length > limits.text) {
      fieldError("dose-amount-field-error", "Use 200 characters or fewer.", byId("dose-amount"))
      valid = false
    }
    if (dose.note.length > limits.doseNote) {
      fieldError("dose-note-field-error", "Use 500 characters or fewer.", byId("dose-note"))
      valid = false
    }
    return valid ? dose : null
  }

  doseForm.addEventListener("submit", async (event) => {
    event.preventDefault()
    const save = byId("dose-save")
    if (save.disabled || !doseEditing) return
    setText(byId("dose-error"), "")
    byId("dose-reload").hidden = true
    const dose = readDose()
    if (!dose) {
      setText(byId("dose-error"), "Check the highlighted fields.")
      focusFirstInvalid(doseForm)
      return
    }
    const { item, dose: existing } = doseEditing
    save.disabled = true
    save.setAttribute("aria-busy", "true")
    try {
      if (existing) await request(`${apiPath}/${item.id}/doses/${existing.id}`, jsonOptions("PUT", dose))
      else await request(`${apiPath}/${item.id}/doses`, jsonOptions("POST", dose))
      doseCache.delete(item.id)
      doseEditor.close()
      await load()
      setText(status, (existing ? "Dose updated for " : "Dose logged for ") + item.name + ".")
      const opener = returnFocus?.isConnected ? returnFocus : byId("medicine-" + item.id + "-name")
      ;(opener ?? byId("page-title")).focus()
    } catch (error) {
      showWriteError(error, byId("dose-error"), byId("dose-reload"))
    } finally {
      save.disabled = false
      save.removeAttribute("aria-busy")
    }
  })

  // ----- Deletion ----------------------------------------------------------------------------

  function confirmDeleteMedicine(item, opener) {
    let doses = "Any logged doses are deleted with it."
    if (Number.isInteger(item.dose_count)) {
      doses = item.dose_count === 0
        ? "It has no logged doses."
        : "This also deletes " + counted(item.dose_count, "logged dose") + "."
    }
    confirming = { type: "medicine", item }
    openConfirm("Delete " + item.name + "?", doses + " This cannot be undone.", opener)
  }

  function confirmDeleteDose(item, dose, opener) {
    confirming = { type: "dose", item, dose }
    openConfirm("Delete this dose?", "The dose of " + item.name + " logged on " + formatDate(dose.taken_on) + " will be deleted. This cannot be undone.", opener)
  }

  function openConfirm(title, detail, opener) {
    setText(byId("confirm-title"), title)
    setText(byId("confirm-detail"), detail)
    setText(byId("confirm-error"), "")
    byId("confirm-delete").disabled = false
    openDialog(confirm, opener, byId("confirm-cancel"))
  }

  byId("confirm-delete").addEventListener("click", async () => {
    const button = byId("confirm-delete")
    if (button.disabled || !confirming) return
    button.disabled = true
    button.setAttribute("aria-busy", "true")
    const target = confirming
    try {
      if (target.type === "medicine") {
        await request(`${apiPath}/${target.item.id}?revision=${encodeURIComponent(target.item.revision)}`, { method: "DELETE" })
        openCards.delete(target.item.id)
        openDoses.delete(target.item.id)
        doseCache.delete(target.item.id)
      } else {
        await request(`${apiPath}/${target.item.id}/doses/${target.dose.id}`, { method: "DELETE" })
        doseCache.delete(target.item.id)
      }
      confirm.close()
      confirming = null
      await load()
      if (target.type === "medicine") {
        setText(status, "Deleted " + target.item.name + ".")
        byId("page-title").focus()
      } else {
        setText(status, "Dose deleted for " + target.item.name + ".")
        const panel = byId("medicine-" + target.item.id + "-doses")
        const heading = byId("medicine-" + target.item.id + "-name")
        ;(panel?.querySelector(".med-doses-status") ?? heading ?? byId("page-title")).focus()
      }
    } catch (error) {
      let message = "This could not be deleted. Check that the dashboard is still running, then try again."
      if (error.status === 409) message = "This entry was changed in another window, so nothing was deleted. Reload the list, then try again."
      else if (error.status === 404) message = "This is no longer on your list. Reload the list to see it as it is now."
      else if (error.status === 503) message = "Local storage is unavailable right now. Nothing was deleted. Try again in a moment."
      setText(byId("confirm-error"), message)
    } finally {
      button.disabled = false
      button.removeAttribute("aria-busy")
    }
  })

  // ----- Links from the Timeline: /medicines#medicine-<id> -------------------------------------

  function focusFromHash() {
    if (!loaded) return
    const match = /^#medicine-([0-9a-f]{32})$/.exec(location.hash)
    if (!match) return
    if (hashHandled === location.hash) return
    const heading = byId("medicine-" + match[1] + "-name")
    if (!heading) return
    hashHandled = location.hash
    heading.closest("details")?.setAttribute("open", "")
    heading.scrollIntoView({ block: "start" })
    heading.focus({ preventScroll: true })
  }

  load()
}

// ----- Print view (design 3.6, OD1) ------------------------------------------------------------

function initPrint() {
  const status = byId("page-status")
  const pageError = byId("page-error")
  const retry = byId("page-retry")
  const tables = byId("print-tables")
  const empty = byId("print-empty")
  const header = byId("print-header")
  const printButton = byId("print-button")
  const notesBox = byId("include-notes")
  const options = byId("print-options")
  const includeValues = ["current", "current_and_stopped_12m"]

  let items = []
  // The include value the shown list was read with, and a counter so that only the answer to
  // the latest request is shown when the choice changes while a request is in flight.
  let shownInclude = ""
  let sequence = 0

  storage = storageNotice((node) => byId("print-header").after(node), () => load())

  const requested = new URLSearchParams(location.search).get("include")
  if (includeValues.includes(requested)) {
    for (const radio of options.querySelectorAll('input[name="include"]')) radio.checked = radio.value === requested
  }

  function include() {
    const value = options.querySelector('input[name="include"]:checked')?.value
    return includeValues.includes(value) ? value : "current"
  }

  options.addEventListener("change", (event) => {
    if (event.target.name === "include") {
      const url = new URL(location.href)
      url.searchParams.set("include", include())
      history.replaceState(null, "", url.pathname + url.search)
      // The server chooses the entries (design 3.6): read the list again for this choice.
      load()
    } else if (shownInclude) {
      render()
    }
  })
  options.addEventListener("submit", (event) => event.preventDefault())
  printButton.addEventListener("click", () => window.print())
  retry.addEventListener("click", () => load())

  async function load() {
    const chosen = include()
    const mine = ++sequence
    setText(pageError, "")
    retry.hidden = true
    // Until the list for this choice arrives, nothing from another choice stays on the page.
    printButton.disabled = true
    shownInclude = ""
    tables.replaceChildren()
    empty.hidden = true
    setText(status, text.loading)
    try {
      const payload = await request(apiPath + "?" + new URLSearchParams({ include: chosen }))
      if (mine !== sequence) return
      const today = validDate(payload?.today) ? payload.today : localToday()
      items = itemsOf(payload)
      shownInclude = chosen
      // The fixed header of design section 12 (M-1), dated with the server's day.
      setText(header, "Medicines and supplements as entered on this PC on " + formatDate(today) + ". Copied as typed; not checked by this app; may differ from current prescriptions. Doses logged are only those the owner entered and may be incomplete. Not a prescription or medication reconciliation.")
      header.hidden = false
      render()
      printButton.disabled = false
    } catch (error) {
      if (mine !== sequence) return
      setText(status, "")
      setText(pageError, error.storage ? text.storage : error.status === 503 ? text.unreadable : text.offline)
      retry.hidden = false
    }
  }

  function render() {
    const withNotes = notesBox.checked
    // Grouped as the server dated them; which entries are here is the server's choice.
    const groups = [
      ["current", currentHeading, items.filter((item) => item.dated === "current")],
      ["starts_later", "Starts later", items.filter((item) => item.dated === "starts_later")],
      ["no_dates", "No dates entered", items.filter((item) => !["current", "starts_later", "stopped"].includes(item.dated))],
      ["stopped", shownInclude === "current_and_stopped_12m" ? "Stopped in the last 12 months" : "Stopped", items.filter((item) => item.dated === "stopped")],
    ]
    const shown = groups.filter(([, , list]) => list.length)
    tables.replaceChildren(...shown.map(([key, label, list]) => table(key, label, list, withNotes)))
    setText(empty, shownInclude === "current_and_stopped_12m"
      ? "Nothing to list: no current entries and none stopped in the last 12 months, by the dates you entered."
      : "Nothing to list: no current entries, by the dates you entered.")
    empty.hidden = shown.length > 0
    const count = shown.reduce((sum, [, , list]) => sum + list.length, 0)
    setText(status, count ? counted(count, "item") + " ready to print." : "")
  }

  function table(key, label, list, withNotes) {
    const section = element("section", "med-print-group")
    section.setAttribute("aria-labelledby", "print-group-" + key)
    const heading = element("h2", "", label)
    heading.id = "print-group-" + key
    const tableNode = element("table", "med-print-table")
    const head = element("thead")
    const headRow = element("tr")
    const columns = ["Kind", "Name", "Form", text.amountLabel, text.scheduleLabel, "Started", "Stop date", text.dosesLabel, "Last dose logged"]
    if (withNotes) columns.push("Notes")
    for (const column of columns) {
      const th = element("th", "", column)
      th.scope = "col"
      headRow.append(th)
    }
    head.append(headRow)
    const body = element("tbody")
    for (const item of list) {
      const row = element("tr")
      const cells = [
        kindWord(item.kind),
        item.name,
        formWord(item.form),
        str(item.amount_text) || text.notEntered,
        str(item.schedule_text) || text.notEntered,
        formatDate(item.start_date) || text.noStart,
        formatDate(item.stop_date) || text.noStop,
        Number.isInteger(item.dose_count) ? String(item.dose_count) : "Not available",
        formatDate(item.last_dose_on) || "None logged",
      ]
      if (withNotes) cells.push(str(item.notes) || "None")
      cells.forEach((value, index) => {
        const cell = element(index === 1 ? "th" : "td", "", value)
        if (index === 1) cell.scope = "row"
        cell.dataset.label = columns[index]
        row.append(cell)
      })
      body.append(row)
    }
    tableNode.append(head, body)
    section.append(heading, tableNode)
    return section
  }

  load()
}
