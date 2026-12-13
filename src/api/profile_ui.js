"use strict"

const form = document.getElementById("profile-form")
const save = document.getElementById("save-profile")
const retry = document.getElementById("retry")
const loadStatus = document.getElementById("profile-load-status")
const loadError = document.getElementById("profile-load-error")
const saveStatus = document.getElementById("profile-save-status")
const saveError = document.getElementById("profile-save-error")
const textFields = ["name", "dob", "location"]
const goalError = document.getElementById("goal-error")
const goalUnits = {
  steps: "steps", active_energy_kcal: "kcal", exercise_minutes: "min",
  sleep_hours: "hr", distance_km: "km", basal_energy_kcal: "kcal",
}
const goalFields = Object.keys(goalUnits).map((metric) => "goal_" + metric)
const maxGoals = 4
const countWords = ["zero", "one", "two", "three", "four", "five", "six"]
const numericFields = ["weight_kg", "height_cm", ...goalFields]
const average = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 })
const wholeAverage = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 })
const field = (name) => form.elements.namedItem(name)
// The field each validation message from the server is about.
const rejectedFields = new Map([
  ["Use a date of birth that is today or earlier", "dob"],
  ["Use a date from 1900 onwards", "dob"],
  ["Use a valid calendar date", "dob"],
  ["Enter a valid weight in kilograms", "weight_kg"],
  ["Enter a valid height in centimetres", "height_cm"],
  ["Enter a valid step goal", "goal_steps"],
  ["Enter a valid active energy goal", "goal_active_energy_kcal"],
  ["Enter a valid exercise goal in minutes", "goal_exercise_minutes"],
  ["Enter a valid sleep goal in hours", "goal_sleep_hours"],
  ["Enter a valid distance goal in kilometres", "goal_distance_km"],
  ["Enter a valid resting energy goal", "goal_basal_energy_kcal"],
])
const dateProblems = new Map([
  ["Use a date of birth that is today or earlier", "Use a date that is today or earlier."],
  ["Use a date from 1900 onwards", "Use a date from 1900 onwards."],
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

// True once the goal averages were answered, even with no days to average.
let averagesLoaded = false
// Below the page heading. A retry loads again only what did not load, so nothing typed into a
// form is replaced. When everything had loaded (a save met the outage) it reads the profile
// without showing it, just to learn whether storage is back.
const storage = storageNotice((node) => document.querySelector("#profile-content > .intro").after(node), () => {
  const profileFailed = !retry.hidden
  const trainingFailed = !document.getElementById("training-retry").hidden
  if (profileFailed) loadProfile({ quiet: true })
  if (trainingFailed) loadTraining({ quiet: true })
  if (!averagesLoaded) loadGoalAverages()
  else if (!profileFailed && !trainingFailed) requestProfile().catch(() => {})
})

async function requestProfile(options, path = "/v1/profile") {
  const response = await fetch(path, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(15000),
    ...options,
  })
  if (!response.ok) {
    const error = new Error("Profile request failed")
    error.status = response.status
    error.storage = await storage.report(response)
    try {
      const body = await response.json()
      if (typeof body?.detail === "string") error.detail = body.detail
    } catch { /* The status code is enough. */ }
    throw error
  }
  storage.recovered()
  const { profile } = await response.json()
  if (profile !== null && (typeof profile !== "object" || Array.isArray(profile))) {
    throw new Error("Invalid profile response")
  }
  return profile
}

// The local calendar date, shifted by whole days. It is built from calendar fields at noon,
// so a day that is 23 or 25 hours long around a clock change still counts as one day.
function localDay(offset = 0) {
  const now = new Date()
  const day = new Date(now.getFullYear(), now.getMonth(), now.getDate() + offset, 12)
  return [day.getFullYear(), day.getMonth() + 1, day.getDate()]
    .map((part) => String(part).padStart(2, "0")).join("-")
}

function fillForm(profile) {
  for (const name of [...textFields, ...numericFields]) {
    field(name).value = profile?.[name] ?? ""
  }
}

// A quiet load is an automatic retry after a storage outage: it announces nothing until the
// result is known, and the Retry button stays where it is meanwhile.
async function loadProfile({ quiet = false } = {}) {
  if (!quiet) {
    retry.hidden = true
    loadError.textContent = ""
    loadStatus.textContent = "Loading profile…"
  }
  try {
    const profile = await requestProfile()
    fillForm(profile)
    retry.hidden = true
    loadError.textContent = ""
    form.hidden = false
    // A server started before the weekly plan existed has no routes for it, so the forms stay hidden.
    if (await planSupported(profile)) {
      fillRoutine(profile?.routine)
      fillPlan(profile?.training_plan)
      routineForm.hidden = false
      planForm.hidden = false
    }
  } catch (error) {
    // The storage notice above already says what is happening and what to do.
    const text = error?.storage ? "" : "Could not load your profile. Try again."
    if (loadError.textContent !== text) loadError.textContent = text
    retry.hidden = false
  } finally {
    if (loadStatus.textContent) loadStatus.textContent = ""
  }
}

function readFields() {
  const fields = {}
  for (const name of textFields) {
    fields[name] = field(name).value.trim() || null
  }
  for (const name of numericFields) {
    const input = field(name)
    // A blank goal is left out, which the server reads as no goal.
    if (input.value !== "" || !goalFields.includes(name)) {
      fields[name] = input.value === "" ? null : input.valueAsNumber
    }
  }
  return fields
}

function goalLimitMessage(limit) {
  return "Choose up to " + countWords[limit] + " daily goals. Clear the others, then save."
}

function goalCount() {
  return goalFields.filter((name) => field(name).value !== "").length
}

function rangeProblem(input) {
  return "Enter a " + (input.step === "1" ? "whole number" : "value") + " from " +
    average.format(Number(input.min)) + " to " + average.format(Number(input.max)) + "."
}

// Says what is wrong with a field that fails the limits written on it in the page.
function fieldProblem(input) {
  const validity = input.validity
  if (input.type === "date") {
    if (validity.rangeOverflow) return "Use a date that is today or earlier."
    if (validity.rangeUnderflow) return "Use a date from 1900 onwards."
    return "Enter a complete date."
  }
  if (input.type !== "number") return "Check this field."
  if (validity.badInput) return "Enter a number."
  if (validity.stepMismatch && !validity.rangeUnderflow && !validity.rangeOverflow) return "Enter a whole number."
  return rangeProblem(input)
}

function setFieldError(input, message) {
  const id = input.id + "-error"
  let note = document.getElementById(id)
  if (!note) {
    note = document.createElement("p")
    note.className = "field-error"
    note.id = id
    input.closest(".field, .week-cell").append(note)
  }
  note.textContent = message
  input.setAttribute("aria-invalid", "true")
  const described = (input.getAttribute("aria-describedby") ?? "").split(" ").filter(Boolean)
  if (!described.includes(id)) input.setAttribute("aria-describedby", [...described, id].join(" "))
}

function clearFieldError(input) {
  const id = input.id + "-error"
  const note = document.getElementById(id)
  if (!note) return
  note.textContent = ""
  input.removeAttribute("aria-invalid")
  const described = (input.getAttribute("aria-describedby") ?? "").split(" ").filter((item) => item && item !== id)
  if (described.length) input.setAttribute("aria-describedby", described.join(" "))
  else input.removeAttribute("aria-describedby")
}

// Marks every field outside its limits and moves the keyboard to the first one.
function reportInvalidFields() {
  field("dob").max = localDay()
  const invalid = [...textFields, ...numericFields].map(field).filter((input) => !input.checkValidity())
  for (const input of invalid) setFieldError(input, fieldProblem(input))
  invalid[0]?.focus()
  return invalid.length > 0
}

// Shows the owner's own recent daily average beside each goal field. It is a
// reference only, so a failed request leaves the hints empty.
async function loadGoalAverages() {
  try {
    const timeZone = new Intl.DateTimeFormat().resolvedOptions().timeZone
    const response = await fetch("/v1/sync/status?" + new URLSearchParams({ timezone: timeZone, day: localDay(-1) }), {
      mode: "same-origin",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(15000),
    })
    if (!response.ok) {
      await storage.report(response)
      return
    }
    storage.recovered()
    averagesLoaded = true
    const { trend } = await response.json()
    if (!Array.isArray(trend)) return
    for (const hint of document.querySelectorAll("[data-goal-average]")) {
      const metric = hint.dataset.goalAverage
      const values = trend.map((day) => day?.[metric]).filter((value) => Number.isFinite(value) && value >= 0)
      if (!values.length) continue
      const mean = values.reduce((sum, value) => sum + value, 0) / values.length
      hint.textContent = "Your recent daily average: " + (mean >= 100 ? wholeAverage : average).format(mean) + " " + goalUnits[metric] +
        " (" + values.length + (values.length === 1 ? " day" : " days") + " recorded)."
    }
  } catch { /* Averages are optional. */ }
}

// Weekly routine and training plan. Each is saved on its own and needs all seven days, or
// none to clear it.
const routineForm = document.getElementById("routine-form")
const planForm = document.getElementById("plan-form")
const weekdays = [
  ["mon", "Monday"], ["tue", "Tuesday"], ["wed", "Wednesday"], ["thu", "Thursday"],
  ["fri", "Friday"], ["sat", "Saturday"], ["sun", "Sunday"],
]
const dayTypeOptions = [["", "Choose"], ["work", "Work day"], ["free", "Free day"]]
const sessionOptions = [
  ["", "Choose"], ["rest", "Rest"], ["run", "Run"], ["walk", "Walk"], ["cycle", "Cycle"],
  ["swim", "Swim"], ["strength", "Strength"], ["hiit", "HIIT"], ["yoga", "Yoga"],
  ["sport", "Sport"], ["other", "Other"],
]
const intensityOptions = [["", "Not set"], ["easy", "Easy"], ["moderate", "Moderate"], ["hard", "Hard"]]
const control = (prefix, key, part) => document.getElementById(prefix + "-" + key + "-" + part)

function createSelect(id, options) {
  const select = document.createElement("select")
  select.id = id
  for (const [value, text] of options) select.append(new Option(text, value))
  return select
}

function createInput(id, attributes) {
  const input = document.createElement("input")
  input.id = id
  for (const [name, value] of Object.entries(attributes)) input.setAttribute(name, value)
  return input
}

function routineControls(key) {
  const span = "routine-" + key + "-span"
  const bed = createInput("routine-" + key + "-bed", { type: "time" })
  bed.setAttribute("aria-describedby", "routine-bed-hint " + span)
  const wake = createInput("routine-" + key + "-wake", { type: "time" })
  wake.setAttribute("aria-describedby", span)
  return [
    ["Day type", createSelect("routine-" + key + "-type", dayTypeOptions)],
    ["Wake-up time", wake],
    ["Bedtime the night before", bed],
  ]
}

// The time from bedtime the night before to wake-up, shown under each day of the routine.
function routineSpanNote(key) {
  const note = document.createElement("p")
  note.className = "week-span"
  note.id = "routine-" + key + "-span"
  return note
}

const clockMinutes = (value) => {
  const match = /^([01][0-9]|2[0-3]):([0-5][0-9])/.exec(value)
  return match ? Number(match[1]) * 60 + Number(match[2]) : null
}

function updateRoutineSpan(key) {
  const wake = clockMinutes(control("routine", key, "wake").value)
  const bed = clockMinutes(control("routine", key, "bed").value)
  const minutes = wake === null || bed === null || wake === bed ? null : (wake - bed + 1440) % 1440
  setStatus(control("routine", key, "span"), minutes === null
    ? ""
    : Math.floor(minutes / 60) + " h " + (minutes % 60) + " min in bed")
}

function updateRoutineSpans() {
  for (const [key] of weekdays) updateRoutineSpan(key)
}

function planControls(key) {
  const type = createSelect("plan-" + key + "-type", sessionOptions)
  type.addEventListener("change", () => updatePlanDay(key))
  return [
    ["Session", type],
    ["Minutes", createInput("plan-" + key + "-minutes", { type: "number", min: "1", max: "600", step: "1", inputmode: "numeric" })],
    ["Intensity", createSelect("plan-" + key + "-intensity", intensityOptions)],
    // Optional; shown only on a training day (NUT-07).
    ["Session start time (optional)", createInput("plan-" + key + "-start", { type: "time" })],
  ]
}

// The column headings are for sighted readers of the wide layout; each control keeps its own label.
function buildWeek(container, prefix, controlsFor, noteFor) {
  const head = document.createElement("div")
  head.className = "week-head"
  head.setAttribute("aria-hidden", "true")
  const columns = document.createElement("div")
  columns.className = "week-head-columns"
  for (const text of container.dataset.columns.split("|")) {
    const column = document.createElement("span")
    column.textContent = text
    columns.append(column)
  }
  const dayColumn = document.createElement("span")
  dayColumn.textContent = "Day"
  head.append(dayColumn, columns)
  const rows = weekdays.map(([key, name]) => {
    const row = document.createElement("div")
    row.className = "week-row"
    row.setAttribute("role", "group")
    const day = document.createElement("span")
    day.className = "week-day"
    day.id = prefix + "-" + key + "-name"
    day.textContent = name
    row.setAttribute("aria-labelledby", day.id)
    const cells = document.createElement("div")
    cells.className = "week-cells"
    for (const [text, input] of controlsFor(key)) {
      const cell = document.createElement("div")
      cell.className = "week-cell"
      const label = document.createElement("label")
      label.className = "week-label"
      label.htmlFor = input.id
      label.textContent = text
      cell.append(label, input)
      cells.append(cell)
    }
    row.append(day, cells)
    if (noteFor) row.append(noteFor(key))
    return row
  })
  container.replaceChildren(head, ...rows)
}

function weekControls(container) {
  return [...container.querySelectorAll("input, select")]
}

function fillRoutine(routine) {
  for (const [key] of weekdays) {
    const day = routine?.[key]
    control("routine", key, "type").value = day?.day_type ?? ""
    control("routine", key, "wake").value = day?.wake ?? ""
    control("routine", key, "bed").value = day?.bed ?? ""
  }
  updateRoutineSpans()
}

// Rest, or no session chosen yet, has no minutes or intensity, and no start time field.
function updatePlanDay(key) {
  const type = control("plan", key, "type").value
  for (const part of ["minutes", "intensity", "start"]) {
    const input = control("plan", key, part)
    input.disabled = type === "" || type === "rest"
    if (type === "rest") input.value = ""
    if (input.disabled) clearFieldError(input)
  }
  const start = control("plan", key, "start")
  start.closest(".week-cell").hidden = start.disabled
}

function fillPlan(plan) {
  for (const [key] of weekdays) {
    const day = plan?.[key]
    control("plan", key, "type").value = day?.type ?? ""
    control("plan", key, "minutes").value = day?.minutes ?? ""
    control("plan", key, "intensity").value = day?.intensity ?? ""
    control("plan", key, "start").value = day?.start_time ?? ""
    updatePlanDay(key)
  }
}

function timeProblem(input) {
  return input.checkValidity() ? "" : "Enter a complete time, or leave it blank."
}

// Returns { value } to save, or { problems: [[control, message]] }.
function readRoutine() {
  const rows = weekdays.map(([key]) => ({
    key, type: control("routine", key, "type"), wake: control("routine", key, "wake"), bed: control("routine", key, "bed"),
  }))
  const used = (row) => row.type.value || row.wake.value || row.bed.value || row.wake.validity.badInput || row.bed.validity.badInput
  if (!rows.some(used)) return { value: null }
  const problems = []
  for (const row of rows) {
    if (!row.type.value) problems.push([row.type, "Choose work day or free day."])
    for (const input of [row.wake, row.bed]) {
      const problem = timeProblem(input)
      if (problem) problems.push([input, problem])
    }
    if (row.wake.value && row.wake.value === row.bed.value) {
      problems.push([row.bed, "Use a bedtime that differs from the wake-up time."])
    }
  }
  if (problems.length) return { problems }
  return {
    value: Object.fromEntries(rows.map((row) => [
      row.key, { day_type: row.type.value, wake: row.wake.value || null, bed: row.bed.value || null },
    ])),
  }
}

function readPlan() {
  const rows = weekdays.map(([key]) => ({
    key, type: control("plan", key, "type"), minutes: control("plan", key, "minutes"), intensity: control("plan", key, "intensity"),
    start: control("plan", key, "start"),
  }))
  if (!rows.some((row) => row.type.value)) return { value: null }
  const problems = []
  for (const row of rows) {
    if (!row.type.value) problems.push([row.type, "Choose a session, or Rest."])
    else if (row.type.value !== "rest" && (row.minutes.value === "" || !row.minutes.checkValidity())) {
      problems.push([row.minutes, row.minutes.value === "" && !row.minutes.validity.badInput
        ? "Enter the planned minutes, from 1 to 600."
        : "Enter a whole number from 1 to 600."])
    }
    if (row.type.value && row.type.value !== "rest") {
      const problem = timeProblem(row.start)
      if (problem) problems.push([row.start, problem])
    }
  }
  if (problems.length) return { problems }
  return {
    value: Object.fromEntries(rows.map((row) => [row.key, row.type.value === "rest"
      ? { type: "rest", minutes: null, intensity: null, start_time: null }
      : {
          type: row.type.value,
          minutes: row.minutes.valueAsNumber,
          intensity: row.intensity.value || null,
          // A time input reads "HH:MM" at its default whole-minute step.
          start_time: row.start.value || null,
        }])),
  }
}

function setStatus(element, text) {
  if (element.textContent !== text) element.textContent = text
}

const planParts = {
  routine: {
    form: routineForm, week: "routine-week", field: "routine", path: "/v1/profile/routine", read: readRoutine,
    name: "weekly routine",
  },
  training_plan: {
    form: planForm, week: "plan-week", field: "training_plan", path: "/v1/profile/training-plan", read: readPlan,
    name: "training plan",
  },
}

async function savePlanPart(part) {
  const { form: partForm, field: name } = part
  const button = partForm.querySelector('button[type="submit"]')
  const status = partForm.querySelector('[id$="-save-status"]')
  const error = partForm.querySelector('[id$="-save-error"]')
  if (button.disabled) return
  const controls = weekControls(document.getElementById(part.week))
  for (const input of controls) clearFieldError(input)
  error.textContent = ""
  const { value, problems } = part.read()
  if (problems) {
    setStatus(status, "")
    for (const [input, message] of problems) setFieldError(input, message)
    problems[0][0].focus()
    return
  }
  const body = JSON.stringify({ [name]: value })
  const pressed = document.activeElement === button
  button.disabled = true
  setStatus(status, "Saving " + part.name + "…")
  try {
    await requestProfile({ method: "PUT", headers: { "Content-Type": "application/json" }, body }, part.path)
    setStatus(partForm.querySelector('[id$="-tool-status"]'), "")
    const latest = part.read()
    const current = latest.problems ? null : JSON.stringify({ [name]: latest.value })
    setStatus(status, current !== body
      ? "Previous changes saved. Save again to keep your latest edits."
      : value === null
        ? "Your " + part.name + " is cleared."
        : "Your " + part.name + " is saved.")
  } catch (failure) {
    setStatus(status, "")
    error.textContent = failure.status === 422 && failure.detail
      ? failure.detail + "."
      : "Could not save your " + part.name + ". Your changes are still in the form."
  } finally {
    button.disabled = false
    if (pressed && document.activeElement === document.body) button.focus()
  }
}

async function planSupported(profile) {
  if (profile && Object.hasOwn(profile, "routine")) return true
  try {
    // A current server answers this read with 200. One started before the read route existed
    // answers 405 (it only accepted saves), and one from before the weekly plan answers 404.
    const response = await fetch("/v1/profile/routine", {
      mode: "same-origin",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(15000),
    })
    return response.ok || response.status === 405
  } catch {
    return false
  }
}

for (const part of Object.values(planParts)) {
  part.form.addEventListener("submit", (event) => {
    event.preventDefault()
    savePlanPart(part)
  })
  part.form.addEventListener("input", (event) => {
    const status = part.form.querySelector('[id$="-save-status"]')
    if (!part.form.querySelector('button[type="submit"]').disabled) setStatus(status, "")
    if (event.target.matches("input, select")) clearFieldError(event.target)
  })
}

document.getElementById("routine-copy").addEventListener("click", () => {
  for (const [key] of weekdays.slice(1, 5)) {
    for (const part of ["type", "wake", "bed"]) {
      const input = control("routine", key, part)
      input.value = control("routine", "mon", part).value
      clearFieldError(input)
    }
  }
  updateRoutineSpans()
  setStatus(document.getElementById("routine-save-status"), "")
  setStatus(document.getElementById("routine-tool-status"), "Copied Monday to Tuesday to Friday. Save to keep it.")
})

document.getElementById("routine-clear").addEventListener("click", () => {
  fillRoutine(null)
  for (const input of weekControls(document.getElementById("routine-week"))) clearFieldError(input)
  setStatus(document.getElementById("routine-save-status"), "")
  setStatus(document.getElementById("routine-tool-status"), "All days cleared. Save to remove your weekly routine.")
})

document.getElementById("plan-clear").addEventListener("click", () => {
  fillPlan(null)
  for (const input of weekControls(document.getElementById("plan-week"))) clearFieldError(input)
  setStatus(document.getElementById("plan-save-status"), "")
  setStatus(document.getElementById("plan-tool-status"), "All days cleared. Save to remove your training plan.")
})

// Training settings (ADR-017): the map mode, the map zoom limit and the owner's own heart-rate
// zones. They have their own store and route, so they load and save apart from the profile.
// Only a missing setting means the default; a setting that cannot be read preselects nothing.
const trainingPath = "/v1/training/preferences"
const trainingForm = document.getElementById("training-form")
const trainingSave = document.getElementById("training-save")
const trainingRetry = document.getElementById("training-retry")
const trainingLoadStatus = document.getElementById("training-load-status")
const trainingLoadError = document.getElementById("training-load-error")
const trainingSaveStatus = document.getElementById("training-save-status")
const trainingSaveError = document.getElementById("training-save-error")
const trainingToolStatus = document.getElementById("training-tool-status")
const trainingSaved = document.getElementById("training-saved")
const trainingUnreadable = document.getElementById("training-unreadable")
const modeError = document.getElementById("training-map-mode-error")
const zoomSelect = document.getElementById("training-zoom")
const zoneNote = document.getElementById("training-note")
const mapModes = ["auto", "ask", "off"]
const modeNames = { auto: "Always show", ask: "Ask each time", off: "Off" }
const minZoom = 12
const maxZoom = 17
const maxZones = 7
const minZones = 2
const maxZoneBpm = 400
const maxNoteLength = 200
const modeInputs = mapModes.map((mode) => document.getElementById("training-mode-" + mode))
const zoneInputs = Array.from({ length: maxZones }, (_, index) => document.getElementById("training-zone-" + (index + 1)))
const savedFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" })
// The setting each fixed validation message from the server is about.
const trainingRejected = [
  [/^Choose a map mode/, "mode"],
  [/^Choose a whole-number map zoom limit/, "training-zoom"],
  [/zone limits from/, "training-zone-1"],
  [/^(Keep the zone note|Add a zone note)/, "training-note"],
]

const isZoneList = (zones) => Array.isArray(zones) && zones.length >= minZones && zones.length <= maxZones &&
  zones.every((bpm, index) => Number.isInteger(bpm) && bpm >= 1 && bpm <= maxZoneBpm && (index === 0 || bpm > zones[index - 1]))

// A reply outside the contract is treated as a failure, never as the default.
function validPreference(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value) &&
    mapModes.includes(value.map_mode) &&
    Number.isInteger(value.map_max_zoom) && value.map_max_zoom >= minZoom && value.map_max_zoom <= maxZoom &&
    (value.hr_zone_upper === null || isZoneList(value.hr_zone_upper)) &&
    (value.hr_zone_note === null || typeof value.hr_zone_note === "string") &&
    typeof value.saved === "boolean"
}

async function requestTraining(options = {}) {
  const response = await fetch(trainingPath, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(15000),
    ...options,
  })
  if (!response.ok) {
    const error = new Error("Training settings request failed")
    error.status = response.status
    error.storage = await storage.report(response)
    try {
      const body = await response.json()
      if (typeof body?.detail === "string") error.detail = body.detail
    } catch { /* The status code is enough. */ }
    throw error
  }
  storage.recovered()
  const preference = await response.json()
  if (!validPreference(preference)) throw new Error("Invalid training settings response")
  return preference
}

function savedText(preference) {
  if (!preference.saved) return "Not saved yet, so the default is in use: " + modeNames[preference.map_mode] + "."
  const saved = typeof preference.updated_at === "string" ? new Date(preference.updated_at) : null
  return saved && Number.isFinite(saved.getTime()) ? "Last saved " + savedFormat.format(saved) + "." : "Saved."
}

function clearModeError() {
  modeError.textContent = ""
  for (const input of modeInputs) {
    input.removeAttribute("aria-invalid")
    input.setAttribute("aria-describedby", input.id + "-note")
  }
}

function setModeError(message) {
  modeError.textContent = message
  for (const input of modeInputs) {
    input.setAttribute("aria-invalid", "true")
    input.setAttribute("aria-describedby", input.id + "-note " + modeError.id)
  }
}

function clearTrainingErrors() {
  clearModeError()
  for (const input of [zoomSelect, ...zoneInputs, zoneNote]) clearFieldError(input)
  setStatus(trainingSaveError, "")
}

// `null` is a setting that could not be read: no mode and no zoom limit are chosen for the owner.
function fillTraining(preference) {
  const unreadable = preference === null
  for (const input of modeInputs) input.checked = !unreadable && input.value === preference.map_mode
  zoomSelect.value = unreadable ? "" : String(preference.map_max_zoom)
  const zones = unreadable ? null : preference.hr_zone_upper
  zoneInputs.forEach((input, index) => { input.value = zones?.[index] ?? "" })
  zoneNote.value = unreadable ? "" : preference.hr_zone_note ?? ""
  trainingUnreadable.hidden = !unreadable
  setStatus(trainingSaved, unreadable ? "" : savedText(preference))
  clearTrainingErrors()
}

// Returns { value } to save, or { problems: [[control or "mode", message]] }.
function readTraining() {
  const problems = []
  const mode = modeInputs.find((input) => input.checked)?.value
  if (!mode) problems.push(["mode", "Choose a map setting."])
  if (zoomSelect.value === "") problems.push([zoomSelect, "Choose a map zoom limit."])
  const last = zoneInputs.findLastIndex((input) => input.value !== "" || input.validity.badInput)
  const zones = []
  for (const input of zoneInputs.slice(0, last + 1)) {
    if (input.value === "" && !input.validity.badInput) {
      problems.push([input, "Fill the zones in order, with no gaps."])
    } else if (!input.checkValidity()) {
      problems.push([input, "Enter a whole number from 1 to " + maxZoneBpm + "."])
    } else if (zones.length && input.valueAsNumber <= zones[zones.length - 1]) {
      problems.push([input, "Enter a limit above the one before."])
    }
    if (input.checkValidity() && input.value !== "") zones.push(input.valueAsNumber)
  }
  if (last === 0 && zoneInputs[0].checkValidity()) problems.push([zoneInputs[1], "Enter at least two limits, or clear zone 1."])
  const note = zoneNote.value.trim()
  if (note.length > maxNoteLength) {
    problems.push([zoneNote, "Keep the note to " + maxNoteLength + " characters."])
  } else if (/[\u0000-\u001f\u007f-\u009f]/.test(note)) {
    problems.push([zoneNote, "Use plain text without tabs or line breaks."])
  } else if (note && last < 0) {
    problems.push([zoneNote, "Add zone limits to keep a note, or clear the note."])
  }
  if (problems.length) return { problems }
  return {
    value: {
      map_mode: mode,
      map_max_zoom: Number(zoomSelect.value),
      hr_zone_upper: zones.length ? zones : null,
      hr_zone_note: note || null,
    },
  }
}

function showTrainingProblems(problems) {
  for (const [target, message] of problems) {
    if (target === "mode") setModeError(message)
    else setFieldError(target, message)
  }
  const first = problems[0][0]
  ;(first === "mode" ? modeInputs.find((input) => input.checked) ?? modeInputs[0] : first).focus()
}

// A quiet load is an automatic retry after a storage outage (see loadProfile).
async function loadTraining({ focus = false, quiet = false } = {}) {
  if (!quiet) {
    trainingRetry.hidden = true
    setStatus(trainingLoadError, "")
    setStatus(trainingLoadStatus, "Loading training settings…")
  }
  let loaded = false
  try {
    fillTraining(await requestTraining())
    loaded = true
  } catch (failure) {
    // A 503 without a storage reason is the store's answer for a saved setting that cannot be
    // read. With one, local storage as a whole is unavailable and nothing was read.
    if (failure.status === 503 && !failure.storage) {
      fillTraining(null)
      loaded = true
    } else {
      trainingForm.hidden = true
      // The storage notice at the top of the page explains an outage; the button stays.
      setStatus(trainingLoadError, failure.storage ? "" : "Could not load your training settings. Try again.")
      trainingRetry.hidden = false
    }
  } finally {
    setStatus(trainingLoadStatus, "")
  }
  if (loaded) {
    trainingRetry.hidden = true
    setStatus(trainingLoadError, "")
    trainingForm.hidden = false
    // The retry button is gone, so keep the keyboard in the card it loaded.
    if (focus) (modeInputs.find((input) => input.checked) ?? modeInputs[0]).focus()
  }
}

trainingForm.addEventListener("submit", async (event) => {
  event.preventDefault()
  if (trainingSave.disabled) return
  clearTrainingErrors()
  const { value, problems } = readTraining()
  if (problems) {
    setStatus(trainingSaveStatus, "")
    showTrainingProblems(problems)
    return
  }
  const body = JSON.stringify(value)
  const pressed = document.activeElement === trainingSave
  trainingSave.disabled = true
  setStatus(trainingSaveStatus, "Saving training settings…")
  try {
    const saved = await requestTraining({ method: "PUT", headers: { "Content-Type": "application/json" }, body })
    setStatus(trainingToolStatus, "")
    trainingUnreadable.hidden = true
    setStatus(trainingSaved, savedText(saved))
    const latest = readTraining()
    if (!latest.problems && JSON.stringify(latest.value) === body) {
      fillTraining(saved)
      setStatus(trainingSaveStatus, "Training settings saved.")
    } else {
      setStatus(trainingSaveStatus, "Previous changes saved. Save again to keep your latest edits.")
    }
  } catch (failure) {
    setStatus(trainingSaveStatus, "")
    const target = failure.status === 422 && failure.detail
      ? trainingRejected.find(([pattern]) => pattern.test(failure.detail))?.[1]
      : undefined
    if (target) {
      // The server names the setting it refused, so the message goes next to it.
      showTrainingProblems([[target === "mode" ? "mode" : document.getElementById(target), failure.detail + "."]])
    } else {
      trainingSaveError.textContent = failure.status === 422
        ? "Check the map setting, zoom limit and zones, then try again."
        : "Could not save your training settings. Your choices are still in the form."
    }
  } finally {
    trainingSave.disabled = false
    if (pressed && document.activeElement === document.body) trainingSave.focus()
  }
})

trainingForm.addEventListener("input", (event) => {
  if (!trainingSave.disabled) setStatus(trainingSaveStatus, "")
  setStatus(trainingToolStatus, "")
  if (event.target.name === "map_mode") clearModeError()
  else if (event.target.matches("input, select")) clearFieldError(event.target)
})

document.getElementById("training-zones-clear").addEventListener("click", () => {
  for (const input of [...zoneInputs, zoneNote]) {
    input.value = ""
    clearFieldError(input)
  }
  setStatus(trainingSaveStatus, "")
  setStatus(trainingToolStatus, "Zones cleared. Save to remove them.")
})

trainingRetry.addEventListener("click", () => loadTraining({ focus: true }))

form.addEventListener("submit", async (event) => {
  event.preventDefault()
  if (save.disabled) return
  for (const name of [...textFields, ...numericFields]) clearFieldError(field(name))
  saveError.textContent = ""
  if (reportInvalidFields()) {
    saveStatus.textContent = ""
    return
  }
  if (goalCount() > maxGoals) {
    goalError.textContent = goalLimitMessage(maxGoals)
    return
  }
  const body = JSON.stringify(readFields())
  const pressed = document.activeElement === save
  save.disabled = true
  saveStatus.textContent = "Saving profile…"
  try {
    await requestProfile({
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body,
    })
    saveStatus.textContent = body === JSON.stringify(readFields())
      ? "Profile saved."
      : "Previous changes saved. Save again to keep your latest edits."
  } catch (error) {
    saveStatus.textContent = ""
    const rejected = error.status === 422 ? field(rejectedFields.get(error.detail) ?? "") : null
    if (rejected) {
      // The server names the value it refused, so the message goes next to that field.
      setFieldError(rejected, dateProblems.get(error.detail) ?? fieldProblem(rejected))
      rejected.focus()
    } else if (error.status === 422 && /^Choose up to [1-6] daily goals$/.test(error.detail ?? "")) {
      // A server that has not been restarted since the limit changed may still allow fewer.
      goalError.textContent = goalLimitMessage(Number(error.detail.match(/[1-6]/)[0]))
    } else {
      saveError.textContent = error.status === 422
        ? "Check the date, measurements and goals, then try again."
        : "Could not save your profile. Your changes are still in the form."
    }
  } finally {
    save.disabled = false
    // A disabled button loses keyboard focus; return it unless a field was focused instead.
    if (pressed && document.activeElement === document.body) save.focus()
  }
})

form.addEventListener("input", (event) => {
  if (!save.disabled) saveStatus.textContent = ""
  if (goalCount() <= maxGoals) goalError.textContent = ""
  if (event.target instanceof HTMLInputElement) clearFieldError(event.target)
})
retry.addEventListener("click", () => loadProfile())
field("dob").max = localDay()
buildWeek(document.getElementById("routine-week"), "routine", routineControls, routineSpanNote)
document.getElementById("routine-week").addEventListener("input", (event) => {
  const key = /^routine-([a-z]{3})-(?:wake|bed)$/.exec(event.target.id)?.[1]
  if (key) updateRoutineSpan(key)
})
buildWeek(document.getElementById("plan-week"), "plan", planControls)
Promise.all([loadProfile(), loadTraining()]).then(() => {
  const target = ["#goals", "#routine", "#training-plan", "#training"].includes(location.hash) && document.querySelector(location.hash)
  if (target && !target.closest("form").hidden) target.scrollIntoView()
})
loadGoalAverages()
