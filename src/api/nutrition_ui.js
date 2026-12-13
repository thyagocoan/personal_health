"use strict"

// Nutrition (NUTRITION_AND_CALENDAR.md 2.2, 4.1, 4.2, 5 and 6; ADR-019; task NUT-09, phase N0).
// Food entries, bounds, targets entered by the owner, meal plans built by the owner, and the
// calendar file. Phase N0 has no AI path: nothing on this page is sent to a model.
// Every nutrient amount, total, bound, label and refusal comes from the server, which works them
// out on this PC from the owner's entries and the local public food database. This script lays
// them out; it never adds up nutrients itself. Allergen labels and notices are the server's own
// words, and a "none known" or "classified" food is never described as free or checked.

const byId = (id) => document.getElementById(id)
const apiBase = "/v1/nutrition"
const feedPath = "/v1/calendar/feed.ics"
const requestTimeout = 15000
const timeZone = zoneName()
const idPattern = /^[0-9a-f]{32}$/
const datePattern = /^\d{4}-\d{2}-\d{2}$/
const clockPattern = /^([01]\d|2[0-3]):[0-5]\d$/
const foodRefPattern = /^[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}$/
const gramRange = [5, 600]
const dayFormat = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" })
const dateFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" })
const stampFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit" })
const minus = "−"

const profileFields = [
  "allergens", "intolerances", "pattern", "excluded_food_refs", "excluded_groups", "meal_schedule",
  "meal_schedule_labels", "training_gap_before_min", "training_gap_after_min", "clinician_flag",
  "sex_for_reference", "goal", "calendar_privacy",
]
const profileDefaults = {
  allergens: [], intolerances: [], pattern: "omnivore", excluded_food_refs: [], excluded_groups: [],
  meal_schedule: {}, meal_schedule_labels: {}, training_gap_before_min: null, training_gap_after_min: null,
  clinician_flag: "not_said", sex_for_reference: "not_said", goal: "not_set", calendar_privacy: "minimal",
}
const allergenNames = {
  peanut: "Peanut", tree_nuts: "Tree nuts", milk: "Milk", egg: "Egg", sesame: "Sesame", fish: "Fish",
  crustacea: "Crustacea", molluscs: "Molluscs", soy: "Soy", wheat: "Wheat",
  gluten_cereals: "Gluten-containing cereals (barley, oats, rye)", lupin: "Lupin", sulphites: "Sulphites",
}
const intoleranceNames = { lactose: "Lactose", gluten: "Gluten" }
const patternNames = { omnivore: "Omnivore", pescatarian: "Pescatarian", vegetarian: "Vegetarian", vegan: "Vegan" }
const slotNames = {
  breakfast: "Breakfast", snack_1: "Snack 1", lunch: "Lunch", snack_2: "Snack 2", dinner: "Dinner", snack_3: "Snack 3",
}
const dayTypeNames = { work: "Work days", free: "Free days" }
const dayTypeSingular = { work: "Work day", free: "Free day" }
const flagNames = { yes: "Yes", no: "No", not_said: "Not said" }
const sexNames = { female: "Female", male: "Male", not_said: "Not said" }
const privacyNames = {
  minimal: ["Minimal", "Generic titles only, such as \"Meal\", \"Training session\", \"Workout\" and \"Health reminder\"."],
  standard: ["Standard", "Meal names such as \"Breakfast\", session types and lengths, and reminder types (\"Test checklist reminder\", \"Appointment reminder\"), which can appear on a lock screen."],
  detailed: ["Detailed", "As standard, plus the foods and grams of each meal in the event notes."],
}
const boundNames = {
  energy_kcal: "Energy", protein_pct: "Protein, share of energy", fat_pct: "Fat, share of energy",
  carb_pct: "Carbohydrate, share of energy", protein_g: "Protein", fibre_g: "Fibre",
}
const boundUnits = { energy_kcal: "kcal", protein_pct: "%", fat_pct: "%", carb_pct: "%", protein_g: "g", fibre_g: "g" }
const targetOrder = ["energy_kcal", "protein_g", "carb_g", "fat_g", "fibre_g"]
const targetNames = { energy_kcal: "Energy", protein_g: "Protein", carb_g: "Carbohydrate", fat_g: "Fat", fibre_g: "Fibre" }
const targetUnits = { energy_kcal: "kcal", protein_g: "g", carb_g: "g", fat_g: "g", fibre_g: "g" }
// Share of energy uses the same Atwater factors as the server's bound check (4.1).
const shareOf = { protein_g: ["protein_pct", 4], carb_g: ["carb_pct", 4], fat_g: ["fat_pct", 9] }
const totalNames = {
  energy_kcal: "Energy", energy_kj: "Energy (kJ)", protein_g: "Protein", fat_g: "Fat",
  saturated_fat_g: "Saturated fat", carb_g: "Carbohydrate", sugars_g: "Sugars", fibre_g: "Fibre", sodium_mg: "Sodium",
}
const dayTotalOrder = ["energy_kcal", "protein_g", "carb_g", "fat_g", "fibre_g"]
const weekTotalOrder = ["energy_kcal", "energy_kj", "protein_g", "fat_g", "saturated_fat_g", "carb_g", "sugars_g", "fibre_g", "sodium_mg"]
const libraryNutrientOrder = ["energy_kcal", "energy_kj", "protein_g", "fat_g", "saturated_fat_g", "carb_g", "sugars_g", "fibre_g", "sodium_mg"]
const stateNames = { draft: "Draft", accepted: "Accepted", needs_review: "Needs review", superseded: "Replaced by a newer version" }
const sessionNames = {
  run: "Run", walk: "Walk", cycle: "Cycle", swim: "Swim", strength: "Strength", hiit: "HIIT", yoga: "Yoga",
  sport: "Sport", other: "Other session",
}
const reviewCodeNames = {
  allergen: "Allergy entry", allergen_uncertain: "Allergen not ruled out", intolerance: "Intolerance entry",
  pattern: "Eating pattern", excluded_food: "Excluded food", excluded_group: "Excluded food group",
  supplement: "Marked as a supplement", unknown_food: "Not in the food library",
}
const originNames = { owner: "Entered by you", proposal: "From a proposal" }

const text = {
  loading: "Loading your nutrition entries…",
  offline: "This page could not be loaded. Check that the dashboard is still running, then try again.",
  unreadable: "Nutrition entries could not be read on this PC.",
  storage: "Local storage is unavailable right now. Try again in a moment.",
  conflict: "This was changed in another window, so your changes were not saved. Reload the page, then try again.",
  saveOffline: "Nothing was saved. Check that the dashboard is still running, then try again.",
  saveStorage: "Local storage is unavailable right now. Nothing was saved. Try again in a moment.",
  notSet: "Not set",
  noBound: "No bound in use",
  noValue: "No value in the source database",
  // Design 2.2 and food_library.BLR_LABEL: a result below the limit of reporting is never a plain 0.
  belowLimit: "0 or below the limit of reporting",
  noFoods: "No foods planned",
  movedForTraining: "Moved for training",
  notMoved: "Stays at its usual time",
  ownerTime: "Time set by you",
  notPassing: "Does not pass your entries",
  saved: "Saved.",
  noProfile: "Save your meal times in Food entries above to place meals in this week.",
  libraryMissingName: "Name not shown while the food library cannot be read",
  saveFirst: "Save your changes before solving or accepting the plan.",
  totalsAfterSave: "Totals and amounts update after you save your changes.",
  weekBlocked: "Save or discard your changes before changing the week.",
  gramsRange: "Use 5 to 600 g.",
  needsReviewFallback: "This plan has foods that no longer pass your allergy or food entries. Edit the plan before using it.",
  noRoutine: "No work or free day is set for this weekday in your weekly routine in Profile, so no meal times are placed.",
  noSpacing: "Set your spacing around planned training in Food entries above to place meals around this session.",
  // Health-safety review S3: with no energy floor, no energy target can be saved at all.
  noEnergyRange: "Range for your targets: none yet. Not enough recorded days, so no energy target can be saved.",
  // N3: what "Not enough recorded days." needs. The server's own words win when it sends them.
  baselineRequirement: "At least 14 of the last 28 days need resting energy (and active energy for the app limit) from Apple Health.",
  // S4: the AMDR share-of-energy range is not in use.
  amdrLabel: "NHMRC population range for adults (AMDR)",
  amdrUnused: "Not used: its figures could not be confirmed from the NHMRC source, so this share of energy has no bound unless you enter one from your clinician.",
  noGramReference: "No NHMRC reference figure is shown: it could not be confirmed from the source.",
}
// Codes whose fixed text is the baseline's "Not enough recorded days." (targets, solver, acceptance).
const baselineCodes = ["not_enough_recorded_days", "energy_floor_unavailable"]
// Allergen states of the food details, grouped in this order; each label is the server's.
const allergenStateOrder = ["contains", "uncertain", "none_known"]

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

function zoneName() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"
  } catch {
    return "UTC"
  }
}

function api(path, params = {}) {
  const query = new URLSearchParams({ ...params, timezone: timeZone })
  return apiBase + path + "?" + query.toString()
}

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
    try {
      error.body = await response.json()
    } catch {
      error.body = null
    }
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

// A section's failure line. While the storage notice shows, a storage failure steps aside
// (health_ui.css hides [data-storage-line]); any other failure stays visible.
function showLine(node, message, error = null) {
  if (!node) return
  node.toggleAttribute("data-storage-line", Boolean(error?.storage))
  setText(node, message)
}

function str(value) {
  return typeof value === "string" ? value : ""
}

function num(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value
  if (typeof value === "string" && value.trim() !== "" && Number.isFinite(Number(value))) return Number(value)
  return null
}

function list(value) {
  return Array.isArray(value) ? value : []
}

function counted(number, noun, plural = noun + "s") {
  return number + " " + (number === 1 ? noun : plural)
}

function detailOf(error) {
  return typeof error?.body?.detail === "string" ? error.body.detail : ""
}

function codeOf(error) {
  return typeof error?.body?.code === "string" ? error.body.code : ""
}

// The words for a refused write: the server's fixed text when it gave one (it never echoes the
// request), otherwise a calm local line.
function failureText(error, fallback) {
  if (error?.status === 0) return text.saveOffline
  if (error?.storage) return text.saveStorage
  if (error?.status === 409 && codeOf(error) === "revision_conflict") return text.conflict
  return detailOf(error) || fallback
}

function loadFailureText(error) {
  if (error?.status === 0) return text.offline
  if (error?.storage) return text.storage
  if (error?.status === 503) return text.unreadable
  return detailOf(error) || text.offline
}

function setBusy(button, busy) {
  if (!button) return
  button.disabled = busy
  if (busy) button.setAttribute("aria-busy", "true")
  else button.removeAttribute("aria-busy")
}

function isoDate(date) {
  return date.toISOString().slice(0, 10)
}

function validDate(value) {
  if (typeof value !== "string" || !datePattern.test(value)) return false
  const [year, month, day] = value.split("-").map(Number)
  const date = new Date(Date.UTC(year, month - 1, day))
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day
}

function addDays(value, days) {
  const [year, month, day] = value.split("-").map(Number)
  return isoDate(new Date(Date.UTC(year, month - 1, day + days)))
}

function localToday() {
  const now = new Date()
  return isoDate(new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate())))
}

function mondayOf(value) {
  const [year, month, day] = value.split("-").map(Number)
  const weekday = new Date(Date.UTC(year, month - 1, day)).getUTCDay()
  return addDays(value, -((weekday + 6) % 7))
}

function utcDate(value) {
  const [year, month, day] = value.split("-").map(Number)
  return new Date(Date.UTC(year, month - 1, day))
}

function formatDay(value) {
  return validDate(value) ? dayFormat.format(utcDate(value)) : ""
}

function formatDate(value) {
  return validDate(value) ? dateFormat.format(utcDate(value)) : ""
}

function formatStamp(value) {
  if (typeof value !== "string") return ""
  const time = Date.parse(value)
  return Number.isFinite(time) ? stampFormat.format(new Date(time)) : ""
}

const numberFormats = new Map()
function formatNumber(value, digits) {
  if (!numberFormats.has(digits)) numberFormats.set(digits, new Intl.NumberFormat(undefined, { maximumFractionDigits: digits }))
  return numberFormats.get(digits).format(value)
}

function amountText(value, unit) {
  const number = num(value)
  if (number === null) return ""
  const digits = unit === "g" || unit === "%" ? 1 : 0
  return formatNumber(number, digits) + " " + unit
}

function signed(value, unit) {
  const digits = unit === "g" || unit === "%" ? 1 : 0
  const body = formatNumber(Math.abs(value), digits) + " " + unit
  if (value > 0) return "+" + body
  if (value < 0) return minus + body
  return body
}

function rangeText(range, unit) {
  const low = num(range?.low)
  const high = num(range?.high)
  if (low === null && high === null) return text.noBound
  if (low !== null && high !== null) {
    if (low > high) return "No value fits these bounds together"
    return formatNumber(low, unit === "g" || unit === "%" ? 1 : 0) + " to " + amountText(high, unit)
  }
  if (low !== null) return "At least " + amountText(low, unit)
  return "Up to " + amountText(high, unit)
}

// N3: the line shown with "Not enough recorded days.": the server's words if it sends them.
function requirementText() {
  return str(state.bounds?.baseline?.requirement) || text.baselineRequirement
}

function needsRequirement(codes) {
  return list(codes).some((code) => baselineCodes.includes(code))
}

// True while no energy floor exists (no energy target can be saved). Unknown bounds are not this.
function noEnergyFloor() {
  const hard = state.bounds?.bounds?.hard_floor
  return Boolean(hard && typeof hard === "object" && (hard.value === null || hard.value === undefined))
}

function slotName(slot) {
  const labels = state.profile?.meal_schedule_labels
  const own = labels && typeof labels[slot] === "string" ? labels[slot] : ""
  return own || slotNames[slot] || "Meal"
}

// A neutral bar: the band is the range targets are checked against, the mark is the target.
// The words beside it carry the same facts, so the bar itself is hidden from screen readers.
// `noFloor`: the energy row while no energy floor exists, so no energy target can be saved (S3).
function rangeBar(value, range, unit, label, noFloor = false) {
  const low = num(range?.low)
  const high = num(range?.high)
  const wrap = element("div", "nut-range")
  const line = element("p", "nut-range-text")
  line.append(element("span", "nut-range-label", label + ": "), value === null ? text.notSet : amountText(value, unit))
  wrap.append(line)
  if (noFloor) {
    wrap.append(element("p", "hint", text.noEnergyRange), element("p", "hint", requirementText()))
    return wrap
  }
  if (low === null && high === null) {
    wrap.append(element("p", "hint", "Range for your targets: " + text.noBound))
    return wrap
  }
  const points = [low, high, value].filter((point) => point !== null)
  let start = Math.min(...points)
  let end = Math.max(...points)
  const pad = (end - start) * 0.25 || Math.max(1, end * 0.1)
  start = Math.max(0, start - pad)
  end += pad
  const place = (point) => Math.min(100, Math.max(0, ((point - start) / (end - start)) * 100))
  const bar = element("div", "nut-bar")
  bar.setAttribute("aria-hidden", "true")
  const band = element("span", "nut-bar-band")
  const from = low === null ? 0 : place(low)
  const to = high === null ? 100 : place(high)
  band.style.left = from + "%"
  band.style.width = Math.max(1, to - from) + "%"
  if (low === null) band.classList.add("nut-bar-open-start")
  if (high === null) band.classList.add("nut-bar-open-end")
  bar.append(band)
  if (value !== null) {
    const mark = element("span", "nut-bar-mark")
    mark.style.left = "calc(" + place(value) + "% - .1rem)"
    bar.append(mark)
  }
  wrap.append(bar)
  const outside = value !== null && ((low !== null && value < low) || (high !== null && value > high))
  wrap.append(element("p", "hint", "Range for your targets: " + rangeText(range, unit) + (outside ? ". This target is outside the current range." : "")))
  return wrap
}

function radio(name, value, label, checked, description) {
  const wrap = element("label", "nut-check")
  const input = element("input")
  input.type = "radio"
  input.name = name
  input.value = value
  input.checked = checked
  const words = element("span", "", label)
  wrap.append(input, words)
  if (description) {
    words.append(element("span", "nut-check-note", description))
  }
  return wrap
}

function checkbox(name, value, label, checked) {
  const wrap = element("label", "nut-check")
  const input = element("input")
  input.type = "checkbox"
  input.name = name
  input.value = value
  input.checked = checked
  wrap.append(input, element("span", "", label))
  return wrap
}

function checkedValues(name) {
  return [...document.querySelectorAll(`input[name="${name}"]:checked`)].map((input) => input.value)
}

function radioValue(name) {
  return document.querySelector(`input[name="${name}"]:checked`)?.value ?? null
}

// ----- Page state ----------------------------------------------------------------------------

const state = {
  profile: null,
  revision: 0,
  options: null,
  notices: {},
  labels: {},
  library: "",
  libraryDetail: "",
  sources: [],
  groups: [],
  excludedFoods: [],
  excludedGroups: [],
  bounds: null,
  targets: null,
  history: [],
  week: mondayOf(localToday()),
  placement: null,
  weekPlans: [],
  planId: null,
  view: null,
  meals: [],
  dirty: false,
  solveResult: null,
  versionsLoaded: false,
}

let loaded = false
let loading = null
let builtForm = false
let dialogTarget = null
let dialogOpener = null

const status = byId("page-status")
const pageError = byId("page-error")
const retry = byId("page-retry")
const sections = byId("nut-sections")

storage = storageNotice((node) => document.querySelector("#nutrition-content > .intro").after(node), () => loadAll())

retry.addEventListener("click", () => loadAll())
byId("profile-form").addEventListener("submit", saveProfile)
byId("exclude-search").addEventListener("click", searchExcluded)
byId("exclude-query").addEventListener("keydown", (event) => {
  if (event.key !== "Enter") return
  event.preventDefault()
  searchExcluded()
})
byId("group-add").addEventListener("click", addGroup)
byId("bound-form").addEventListener("submit", saveBound)
byId("targets-form").addEventListener("submit", saveTargets)
byId("compare-form").addEventListener("submit", (event) => {
  event.preventDefault()
  renderComparison()
})
byId("week-prev").addEventListener("click", () => changeWeek(-7))
byId("week-next").addEventListener("click", () => changeWeek(7))
byId("plan-select").addEventListener("change", (event) => {
  if (state.dirty) {
    event.target.value = state.planId ?? ""
    showLine(byId("plan-error"), text.weekBlocked)
    return
  }
  state.planId = event.target.value || null
  loadPlan()
})
byId("plan-save").addEventListener("click", savePlan)
byId("plan-discard").addEventListener("click", discardPlan)
byId("plan-solve").addEventListener("click", solvePlan)
byId("plan-accept").addEventListener("click", acceptPlan)
byId("versions-details").addEventListener("toggle", (event) => {
  if (event.target.open && !state.versionsLoaded) loadVersions()
})
byId("privacy-form").addEventListener("submit", savePrivacy)
byId("food-form").addEventListener("submit", (event) => {
  event.preventDefault()
  searchFoods()
})
byId("food-close").addEventListener("click", () => closeDialog())
byId("food-dialog").addEventListener("close", () => restoreDialogFocus())

// The feed carries the page's time zone, so meal and training times are local, not UTC (B1).
const feedUrl = feedPath + "?" + new URLSearchParams({ timezone: timeZone }).toString()
byId("feed-download").href = feedUrl
setText(byId("feed-address"), location.origin + feedUrl)

loadAll()

// ----- Loading -------------------------------------------------------------------------------

async function loadAll() {
  if (loading) return loading
  loading = (async () => {
    showLine(pageError, "")
    retry.hidden = true
    if (!loaded) setText(status, text.loading)
    try {
      // The profile first: /library and /food-groups answer without the database, so asking
      // them first would clear the storage notice while the data routes still fail.
      const profile = await request(api("/profile"))
      const [library, bounds, targets, history] = await Promise.all([
        request(api("/library")),
        request(api("/bounds")),
        request(api("/targets")),
        request(api("/targets/history")),
      ])
      acceptProfile(profile)
      acceptLibrary(library)
      state.bounds = bounds
      state.targets = targets
      state.history = list(history?.versions)
      state.groups = []
      if (state.library === "ready") {
        const groups = await request(api("/food-groups"))
        state.groups = list(groups?.groups).filter((group) => typeof group === "string")
      }
      loaded = true
      sections.hidden = false
      renderAll()
      await loadWeek()
      setText(status, "")
    } catch (error) {
      setText(status, "")
      showLine(pageError, loadFailureText(error), error)
      retry.hidden = false
      if (!loaded) sections.hidden = true
    } finally {
      loading = null
    }
  })()
  return loading
}

function acceptProfile(payload) {
  state.profile = payload?.profile && typeof payload.profile === "object" ? payload.profile : null
  state.revision = Number.isInteger(payload?.revision) ? payload.revision : 0
  state.options = payload?.options ?? state.options
  state.notices = payload?.notices && typeof payload.notices === "object" ? payload.notices : {}
  state.labels = payload?.labels && typeof payload.labels === "object" ? payload.labels : {}
  state.excludedFoods = list(payload?.excluded_foods)
    .filter((food) => typeof food?.food_ref === "string")
    .map((food) => ({ food_ref: food.food_ref, name: typeof food.name === "string" ? food.name : null }))
  state.excludedGroups = list(state.profile?.excluded_groups).filter((group) => typeof group === "string")
}

function acceptLibrary(payload) {
  state.library = str(payload?.state) || "unavailable"
  state.libraryDetail = str(payload?.detail)
  state.sources = list(payload?.sources)
  if (payload?.notices && typeof payload.notices === "object") state.notices = { ...state.notices, ...payload.notices }
}

async function reloadSummaries() {
  const [profile, targets, bounds] = await Promise.all([
    request(api("/profile")), request(api("/targets")), request(api("/bounds")),
  ])
  acceptProfile(profile)
  state.targets = targets
  state.bounds = bounds
  renderProfile()
  renderBounds()
  renderTargets()
  renderPrivacy()
}

function renderAll() {
  renderLibrary()
  renderProfile()
  renderBounds()
  renderTargets()
  renderHistory()
  renderPrivacy()
}

// ----- Food library state --------------------------------------------------------------------

function renderLibrary() {
  const section = byId("library-section")
  const ready = state.library === "ready"
  section.hidden = ready
  if (!ready) setText(byId("library-detail"), state.libraryDetail || "The food library is not available.")
  byId("exclude-query").disabled = !ready
  byId("exclude-search").disabled = !ready
  byId("group-select").disabled = !ready
  byId("group-add").disabled = !ready
}

// ----- Profile -------------------------------------------------------------------------------

function options(name, fallback) {
  const value = state.options?.[name]
  return Array.isArray(value) ? value.filter((item) => typeof item === "string") : fallback
}

function buildProfileForm() {
  if (builtForm) return
  builtForm = true
  const allergens = options("allergens", Object.keys(allergenNames))
  byId("allergen-options").replaceChildren(
    ...allergens.map((key) => checkbox("allergen", key, allergenNames[key] ?? key, false)),
  )
  byId("intolerance-options").replaceChildren(
    ...options("intolerances", Object.keys(intoleranceNames)).map((key) => checkbox("intolerance", key, intoleranceNames[key] ?? key, false)),
  )
  byId("pattern-options").replaceChildren(
    ...options("patterns", Object.keys(patternNames)).map((key) => radio("pattern", key, patternNames[key] ?? key, false)),
  )
  byId("flag-options").replaceChildren(
    ...options("clinician_flags", Object.keys(flagNames)).map((key) => radio("clinician_flag", key, flagNames[key] ?? key, false)),
  )
  byId("sex-options").replaceChildren(
    ...options("sexes", Object.keys(sexNames)).map((key) => radio("sex", key, sexNames[key] ?? key, false)),
  )
  const slots = options("slot_keys", Object.keys(slotNames))
  const dayTypes = options("day_types", Object.keys(dayTypeNames))
  const schedule = byId("schedule-options")
  schedule.replaceChildren(...dayTypes.map((dayType) => {
    const group = element("fieldset", "nut-schedule-day")
    group.append(element("legend", "", dayTypeNames[dayType] ?? dayType))
    const fields = element("div", "nut-times")
    for (const slot of slots) {
      const field = element("div", "field")
      const input = element("input")
      input.type = "time"
      input.id = `time-${dayType}-${slot}`
      input.dataset.dayType = dayType
      input.dataset.slot = slot
      input.setAttribute("aria-describedby", "schedule-error")
      const label = element("label", "", slotNames[slot] ?? slot)
      label.htmlFor = input.id
      field.append(label, input)
      fields.append(field)
    }
    group.append(fields)
    return group
  }))
  const maxLabel = Number.isInteger(state.options?.max_label) ? state.options.max_label : 40
  byId("label-options").replaceChildren(...slots.map((slot) => {
    const field = element("div", "field")
    const input = element("input")
    input.type = "text"
    input.id = `label-${slot}`
    input.dataset.slot = slot
    input.maxLength = maxLabel
    input.autocomplete = "off"
    input.spellcheck = false
    const label = element("label", "", `Name for ${slotNames[slot] ?? slot}`)
    label.htmlFor = input.id
    field.append(label, input)
    return field
  }))
  const maxGap = Number.isInteger(state.options?.max_gap_minutes) ? state.options.max_gap_minutes : 240
  byId("gap-before").max = String(maxGap)
  byId("gap-after").max = String(maxGap)
}

function renderProfile() {
  buildProfileForm()
  const profile = { ...profileDefaults, ...(state.profile ?? {}) }
  for (const input of document.querySelectorAll('input[name="allergen"]')) input.checked = list(profile.allergens).includes(input.value)
  for (const input of document.querySelectorAll('input[name="intolerance"]')) input.checked = list(profile.intolerances).includes(input.value)
  for (const input of document.querySelectorAll('input[name="pattern"]')) input.checked = input.value === profile.pattern
  for (const input of document.querySelectorAll('input[name="clinician_flag"]')) input.checked = input.value === profile.clinician_flag
  for (const input of document.querySelectorAll('input[name="sex"]')) input.checked = input.value === profile.sex_for_reference
  for (const input of document.querySelectorAll("#schedule-options input[type=time]")) {
    const slots = list(profile.meal_schedule?.[input.dataset.dayType])
    input.value = slots.find((entry) => entry?.slot === input.dataset.slot)?.time ?? ""
  }
  for (const input of document.querySelectorAll("#label-options input")) {
    input.value = str(profile.meal_schedule_labels?.[input.dataset.slot])
  }
  byId("gap-before").value = Number.isInteger(profile.training_gap_before_min) ? String(profile.training_gap_before_min) : ""
  byId("gap-after").value = Number.isInteger(profile.training_gap_after_min) ? String(profile.training_gap_after_min) : ""
  // The allergen, pattern and intolerance limits are the server's own notices (N-3, NUT-02d).
  setText(byId("allergen-scope"), str(state.notices.scope))
  setText(byId("allergen-cross-contact"), str(state.notices.cross_contact))
  setText(byId("allergen-generic"), str(state.notices.generic_name))
  setText(byId("intolerance-notice"), str(state.notices.intolerance))
  setText(byId("pattern-notice"), str(state.notices.pattern))
  renderExcludedFoods()
  renderGroups()
}

function renderExcludedFoods() {
  const listNode = byId("exclude-list")
  listNode.replaceChildren(...state.excludedFoods.map((food) => {
    const item = element("li", "nut-chip")
    const name = food.name ?? text.libraryMissingName
    item.append(element("span", "nut-chip-name", name))
    const remove = element("button", "nut-chip-remove", "Remove")
    remove.type = "button"
    remove.setAttribute("aria-label", "Remove " + name)
    remove.addEventListener("click", () => {
      const index = state.excludedFoods.indexOf(food)
      state.excludedFoods = state.excludedFoods.filter((entry) => entry !== food)
      renderExcludedFoods()
      setText(byId("exclude-status"), name + " will be removed from excluded foods when you save.")
      const buttons = listNode.querySelectorAll(".nut-chip-remove")
      ;(buttons[Math.min(index, buttons.length - 1)] ?? byId("exclude-query")).focus()
    })
    item.append(remove)
    return item
  }))
  byId("exclude-empty").hidden = state.excludedFoods.length > 0
}

function renderGroups() {
  const select = byId("group-select")
  const chosen = new Set(state.excludedGroups.map((group) => group.toLowerCase()))
  const available = state.groups.filter((group) => !chosen.has(group.toLowerCase()))
  const placeholder = element("option", "", available.length ? "Choose a food group" : state.library === "ready" ? "No other groups" : "Food groups need the food library")
  placeholder.value = ""
  select.replaceChildren(placeholder, ...available.map((group) => {
    const option = element("option", "", group)
    option.value = group
    return option
  }))
  const listNode = byId("group-list")
  listNode.replaceChildren(...state.excludedGroups.map((group) => {
    const item = element("li", "nut-chip")
    item.append(element("span", "nut-chip-name", group))
    const remove = element("button", "nut-chip-remove", "Remove")
    remove.type = "button"
    remove.setAttribute("aria-label", "Remove " + group)
    remove.addEventListener("click", () => {
      const index = state.excludedGroups.indexOf(group)
      state.excludedGroups = state.excludedGroups.filter((entry) => entry !== group)
      renderGroups()
      setText(byId("group-status"), group + " will be removed from excluded groups when you save.")
      const buttons = listNode.querySelectorAll(".nut-chip-remove")
      ;(buttons[Math.min(index, buttons.length - 1)] ?? select).focus()
    })
    item.append(remove)
    return item
  }))
  byId("group-empty").hidden = state.excludedGroups.length > 0
}

function addGroup() {
  const select = byId("group-select")
  const group = select.value
  if (!group) {
    setText(byId("group-status"), "Choose a food group first.")
    select.focus()
    return
  }
  state.excludedGroups = [...state.excludedGroups, group]
  renderGroups()
  setText(byId("group-status"), group + " will be excluded when you save.")
  select.focus()
}

async function searchExcluded() {
  const query = byId("exclude-query").value.trim()
  const statusNode = byId("exclude-status")
  const results = byId("exclude-results")
  if (!query) {
    setText(statusNode, "Type part of a food name first.")
    byId("exclude-query").focus()
    return
  }
  setText(statusNode, "Searching…")
  try {
    const payload = await request(api("/foods", { q: query, limit: "20" }))
    if (payload?.state !== "ready") {
      results.replaceChildren()
      setText(statusNode, str(payload?.detail) || "Food search needs the food library.")
      return
    }
    const chosen = new Set(state.excludedFoods.map((food) => food.food_ref))
    const foods = list(payload.foods).filter((food) => typeof food?.food_ref === "string" && !chosen.has(food.food_ref))
    results.replaceChildren(...foods.map((food) => {
      const item = element("li", "nut-result")
      item.append(foodSummary(food, payload.labels))
      const add = element("button", "", "Exclude")
      add.type = "button"
      add.setAttribute("aria-label", "Exclude " + str(food.name))
      add.addEventListener("click", () => {
        state.excludedFoods = [...state.excludedFoods, { food_ref: food.food_ref, name: str(food.name) }]
        item.remove()
        renderExcludedFoods()
        setText(statusNode, str(food.name) + " will be excluded when you save.")
        ;(results.querySelector("button") ?? byId("exclude-query")).focus()
      })
      item.append(add)
      return item
    }))
    setText(statusNode, foods.length ? counted(foods.length, "food") + " found." : "No foods found.")
  } catch (error) {
    results.replaceChildren()
    setText(statusNode, failureText(error, "The search could not be completed."))
  }
}

// One search result: the name as plain text, its group and, when the curated map did not
// classify it, the server's label for that state.
function foodSummary(food, labels) {
  const box = element("div", "nut-result-body")
  box.append(element("span", "nut-result-name", str(food.name)))
  const meta = []
  if (typeof food.food_group === "string" && food.food_group) meta.push(food.food_group)
  if (food.allergen_status === "uncertain" && typeof labels?.uncertain === "string") meta.push(labels.uncertain)
  if (meta.length) box.append(element("span", "nut-result-meta", meta.join(" · ")))
  return box
}

function scheduleFromForm() {
  const schedule = {}
  for (const input of document.querySelectorAll("#schedule-options input[type=time]")) {
    if (!input.value) continue
    ;(schedule[input.dataset.dayType] ??= []).push({ slot: input.dataset.slot, time: input.value.slice(0, 5) })
  }
  return schedule
}

function labelsFromForm() {
  const labels = {}
  for (const input of document.querySelectorAll("#label-options input")) {
    const value = input.value.trim()
    if (value) labels[input.dataset.slot] = value
  }
  return labels
}

function gapValue(input) {
  const value = input.value.trim()
  if (!value) return { value: null, ok: true }
  const number = Number(value)
  const max = Number(input.max) || 240
  return Number.isInteger(number) && number >= 0 && number <= max ? { value: number, ok: true } : { value: null, ok: false }
}

function storedProfile() {
  const profile = {}
  for (const name of profileFields) profile[name] = state.profile?.[name] ?? profileDefaults[name]
  return profile
}

async function saveProfile(event) {
  event.preventDefault()
  const button = byId("profile-save")
  const statusNode = byId("profile-status")
  const errorNode = byId("profile-error")
  const before = byId("gap-before")
  const after = byId("gap-after")
  const gaps = [gapValue(before), gapValue(after)]
  before.setAttribute("aria-invalid", String(!gaps[0].ok))
  after.setAttribute("aria-invalid", String(!gaps[1].ok))
  if (!gaps[0].ok || !gaps[1].ok) {
    setText(byId("gap-error"), `Use a spacing from 0 to ${before.max} minutes, or leave it empty.`)
    ;(gaps[0].ok ? after : before).focus()
    return
  }
  setText(byId("gap-error"), "")
  const profile = {
    ...storedProfile(),
    allergens: checkedValues("allergen"),
    intolerances: checkedValues("intolerance"),
    pattern: radioValue("pattern") ?? "omnivore",
    excluded_food_refs: state.excludedFoods.map((food) => food.food_ref),
    excluded_groups: [...state.excludedGroups],
    meal_schedule: scheduleFromForm(),
    meal_schedule_labels: labelsFromForm(),
    training_gap_before_min: gaps[0].value,
    training_gap_after_min: gaps[1].value,
    clinician_flag: radioValue("clinician_flag") ?? "not_said",
    sex_for_reference: radioValue("sex") ?? "not_said",
  }
  setBusy(button, true)
  showLine(errorNode, "")
  setText(statusNode, "Saving…")
  try {
    const result = await request(api("/profile"), jsonOptions("PUT", { profile, revision: state.revision }))
    const moved = list(result?.needs_review).length
    await reloadSummaries()
    await loadWeek()
    setText(statusNode, moved
      ? `Saved. ${counted(moved, "plan")} now ${moved === 1 ? "has" : "have"} foods that no longer pass your entries and ${moved === 1 ? "is" : "are"} marked Needs review.`
      : text.saved)
    setText(byId("exclude-status"), "")
    setText(byId("group-status"), "")
  } catch (error) {
    setText(statusNode, "")
    showLine(errorNode, failureText(error, "Your food entries could not be saved."), error)
  } finally {
    setBusy(button, false)
  }
}

// ----- Bounds --------------------------------------------------------------------------------

function sourceItem(label, detail) {
  const item = element("li", "nut-source")
  item.append(element("span", "nut-source-label", label))
  if (detail) item.append(element("span", "nut-source-detail", detail))
  return item
}

function renderBounds() {
  const body = byId("bounds-body")
  const payload = state.bounds
  const bounds = payload?.bounds
  if (!bounds || typeof bounds !== "object") {
    body.replaceChildren(element("p", "hint", "Bounds are not available."))
    return
  }
  const order = list(payload.nutrients).filter((name) => Object.hasOwn(boundNames, name))
  const rows = order.map((nutrient) => {
    const unit = boundUnits[nutrient]
    const range = bounds.ranges?.[nutrient]
    const row = element("div", "nut-bound")
    row.append(element("h3", "nut-bound-name", boundNames[nutrient]))
    row.append(element("p", "nut-bound-range", nutrient === "energy_kcal" && noEnergyFloor()
      ? text.noEnergyRange
      : "Range for your targets: " + rangeText(range?.owner, unit)))
    const sources = element("ul", "nut-sources")
    const kinds = list(range?.sources)
    // S4: no NHMRC figure is in use; say so rather than leave the reason out.
    const notes = []
    if (unit === "%" && !kinds.includes("reference")) notes.push(sourceItem(text.amdrLabel, text.amdrUnused))
    if (nutrient === "protein_g" || nutrient === "fibre_g") notes.push(element("li", "nut-source hint", text.noGramReference))
    if (kinds.includes("reference") && bounds.reference?.[nutrient]) {
      const reference = bounds.reference[nutrient]
      sources.append(sourceItem(str(reference.label), rangeText(reference, unit)))
    }
    if (nutrient === "energy_kcal") {
      const limit = bounds.app_limit
      if (limit) {
        sources.append(sourceItem(str(limit.label),
          `${rangeText(limit, "kcal")} · average ${amountText(limit.mean, "kcal")} over ${counted(num(limit.days) ?? 0, "recorded day")}`))
      } else {
        const message = list(payload.baseline?.messages).find((entry) => typeof entry === "string") ?? ""
        sources.append(sourceItem("App limit", message))
      }
      const floor = bounds.floor
      const hard = bounds.hard_floor
      if (floor) {
        sources.append(sourceItem(str(floor.label), `${amountText(floor.value, "kcal")} · average over ${counted(num(floor.days) ?? 0, "recorded day")}`))
      } else if (hard?.basis === "app_limit") {
        sources.append(sourceItem("Energy floor", "Resting energy is not recorded on enough days, so nothing below the lower edge of the app limit is allowed."))
      } else {
        sources.append(sourceItem("Energy floor", "No energy target can be saved until enough days are recorded. Other targets can still be saved."))
      }
      if (!limit || !floor) sources.append(element("li", "nut-source hint", requirementText()))
      if (str(payload.estimate_note)) sources.append(element("li", "nut-source hint", payload.estimate_note))
    }
    if (kinds.includes("clinician") && bounds.clinician?.[nutrient]) {
      const own = bounds.clinician[nutrient]
      sources.append(sourceItem(str(own.label), rangeText(own, unit)))
    }
    if (!sources.children.length) sources.append(element("li", "nut-source hint", text.noBound))
    sources.append(...notes)
    row.append(sources)
    return row
  })
  body.replaceChildren(...rows)
  renderClinicianBounds(order)
}

function renderClinicianBounds(order) {
  const records = list(state.bounds?.clinician_records).filter((record) => Object.hasOwn(boundNames, record?.nutrient))
  const labels = state.bounds?.bounds?.clinician ?? {}
  byId("clinician-empty").hidden = records.length > 0
  const listNode = byId("clinician-list")
  listNode.replaceChildren(...records.map((record) => {
    const item = element("li", "nut-list-item")
    const unit = boundUnits[record.nutrient]
    item.append(element("p", "nut-list-title", `${boundNames[record.nutrient]}: ${rangeText(record, unit)}`))
    if (str(labels[record.nutrient]?.label)) item.append(element("p", "hint", labels[record.nutrient].label))
    if (str(record.source_label)) item.append(element("p", "nut-owner-text", "Source: " + record.source_label))
    if (str(record.note)) item.append(element("p", "nut-owner-text", "Note: " + record.note))
    const remove = element("button", "", "Remove")
    remove.type = "button"
    remove.setAttribute("aria-label", "Remove the bound for " + boundNames[record.nutrient])
    remove.addEventListener("click", () => removeBound(record, remove))
    item.append(remove)
    return item
  }))
  const select = byId("bound-nutrient")
  if (!select.options.length) {
    select.replaceChildren(...(order.length ? order : Object.keys(boundNames)).map((nutrient) => {
      const option = element("option", "", `${boundNames[nutrient]} (${boundUnits[nutrient]})`)
      option.value = nutrient
      return option
    }))
  }
}

function optionalNumber(input) {
  const value = input.value.trim()
  if (!value) return { value: null, ok: true }
  const number = Number(value)
  return Number.isFinite(number) && number >= 0 ? { value: number, ok: true } : { value: null, ok: false }
}

async function saveBound(event) {
  event.preventDefault()
  const button = byId("bound-save")
  const statusNode = byId("bound-status")
  const errorNode = byId("bound-error")
  const nutrient = byId("bound-nutrient").value
  const low = optionalNumber(byId("bound-low"))
  const high = optionalNumber(byId("bound-high"))
  if (!low.ok || !high.ok || (low.value === null && high.value === null)) {
    showLine(errorNode, "Enter a lower limit, an upper limit or both, as numbers.")
    byId(low.ok ? "bound-high" : "bound-low").focus()
    return
  }
  const stored = list(state.bounds?.clinician_records).find((record) => record?.nutrient === nutrient)
  const body = {
    low: low.value,
    high: high.value,
    source_label: byId("bound-source").value.trim() || null,
    note: byId("bound-note").value.trim() || null,
    revision: Number.isInteger(stored?.revision) ? stored.revision : 0,
  }
  setBusy(button, true)
  showLine(errorNode, "")
  setText(statusNode, "Saving…")
  try {
    await request(api("/bounds/" + encodeURIComponent(nutrient)), jsonOptions("PUT", body))
    state.bounds = await request(api("/bounds"))
    renderBounds()
    renderTargets()
    for (const id of ["bound-low", "bound-high", "bound-source", "bound-note"]) byId(id).value = ""
    setText(statusNode, "Bound saved.")
  } catch (error) {
    setText(statusNode, "")
    showLine(errorNode, failureText(error, "The bound could not be saved."), error)
  } finally {
    setBusy(button, false)
  }
}

async function removeBound(record, button) {
  const statusNode = byId("bound-status")
  const errorNode = byId("bound-error")
  setBusy(button, true)
  showLine(errorNode, "")
  try {
    await request(api("/bounds/" + encodeURIComponent(record.nutrient), { revision: String(record.revision) }), { method: "DELETE" })
    state.bounds = await request(api("/bounds"))
    renderBounds()
    renderTargets()
    setText(statusNode, "Bound removed.")
    byId("bound-nutrient").focus()
  } catch (error) {
    setBusy(button, false)
    showLine(errorNode, failureText(error, "The bound could not be removed."), error)
  }
}

// ----- Targets -------------------------------------------------------------------------------

function renderBanner(node, banner) {
  const words = str(banner?.text)
  node.hidden = !words
  setText(node, words)
}

function renderTargets() {
  const banner = state.targets?.banner
  renderBanner(byId("targets-banner"), banner)
  setText(byId("targets-confirm-label"), str(banner?.confirmation_label) || "I have discussed, or will discuss, these with my clinician")
  byId("targets-confirm-hint").hidden = banner?.confirmation_required !== true
  const box = byId("targets-current")
  const current = state.targets?.current
  const ranges = state.bounds?.bounds?.ranges ?? {}
  if (!current || typeof current !== "object") {
    box.replaceChildren(element("p", "hint", "No targets saved yet."))
  } else {
    const parts = [`Version ${current.version}`]
    const saved = formatStamp(current.accepted_at)
    if (saved) parts.push("saved " + saved)
    parts.push(originNames[current.origin] ?? "Origin not recorded")
    const rows = [element("p", "nut-target-meta", parts.join(" · "))]
    const energy = num(current.energy_kcal)
    for (const nutrient of targetOrder) {
      const value = num(current[nutrient])
      const row = element("div", "nut-target")
      row.append(element("h4", "nut-target-name", targetNames[nutrient]))
      if (nutrient === "energy_kcal") {
        row.append(rangeBar(value, ranges.energy_kcal?.owner, "kcal", "Daily energy", noEnergyFloor()))
      } else if (nutrient === "protein_g" || nutrient === "fibre_g") {
        row.append(rangeBar(value, ranges[nutrient]?.owner, "g", "Grams a day"))
      } else {
        row.append(element("p", "nut-range-text", "Grams a day: " + (value === null ? text.notSet : amountText(value, "g"))))
      }
      if (Object.hasOwn(shareOf, nutrient) && value !== null && energy) {
        const [key, factor] = shareOf[nutrient]
        row.append(rangeBar((value * factor * 100) / energy, ranges[key]?.owner, "%", "Share of energy"))
      }
      rows.push(row)
    }
    if (str(current.note)) rows.push(element("p", "nut-owner-text", "Note: " + current.note))
    box.replaceChildren(...rows)
  }
  const fields = byId("target-fields")
  if (!fields.children.length) {
    fields.replaceChildren(...targetOrder.map((nutrient) => {
      const field = element("div", "field")
      const input = element("input")
      input.type = "number"
      input.id = "target-" + nutrient
      input.inputMode = "decimal"
      input.min = "0"
      input.step = "any"
      input.setAttribute("aria-describedby", `target-${nutrient}-error`)
      const label = element("label", "", `${targetNames[nutrient]} (${targetUnits[nutrient]} a day)`)
      label.htmlFor = input.id
      const error = element("p", "field-error")
      error.id = `target-${nutrient}-error`
      field.append(label, input, error)
      return field
    }))
  }
  for (const nutrient of targetOrder) {
    const value = num(current?.[nutrient])
    byId("target-" + nutrient).value = value === null ? "" : String(value)
  }
}

function clearTargetErrors() {
  for (const nutrient of targetOrder) {
    byId("target-" + nutrient).removeAttribute("aria-invalid")
    setText(byId(`target-${nutrient}-error`), "")
  }
  byId("targets-messages").replaceChildren()
}

async function saveTargets(event) {
  event.preventDefault()
  const button = byId("targets-save")
  const statusNode = byId("targets-status")
  const errorNode = byId("targets-error")
  clearTargetErrors()
  const body = {}
  let invalid = null
  for (const nutrient of targetOrder) {
    const input = byId("target-" + nutrient)
    const parsed = optionalNumber(input)
    if (!parsed.ok) {
      input.setAttribute("aria-invalid", "true")
      setText(byId(`target-${nutrient}-error`), "Enter a number, or leave it empty.")
      invalid ??= input
    }
    body[nutrient] = parsed.value
  }
  if (invalid) {
    invalid.focus()
    return
  }
  body.note = byId("target-note").value.trim() || null
  body.clinician_confirmed = byId("targets-confirm").checked
  body.current_version = Number.isInteger(state.targets?.current?.version) ? state.targets.current.version : 0
  setBusy(button, true)
  showLine(errorNode, "")
  setText(statusNode, "Saving…")
  try {
    await request(api("/targets"), jsonOptions("POST", body))
    const [targets, history] = await Promise.all([request(api("/targets")), request(api("/targets/history"))])
    state.targets = targets
    state.history = list(history?.versions)
    renderTargets()
    renderHistory()
    byId("target-note").value = ""
    byId("targets-confirm").checked = false
    setText(statusNode, "Targets saved as version " + (state.targets?.current?.version ?? "") + ".")
    if (state.view) await loadPlan()
  } catch (error) {
    setText(statusNode, "")
    showLine(errorNode, failureText(error, "Your targets could not be saved."), error)
    const code = codeOf(error)
    if (code === "targets_refused") showRefusedTargets(error.body)
    if (code === "clinician_confirmation_required") byId("targets-confirm").focus()
  } finally {
    setBusy(button, false)
  }
}

// 4.1 refusals: each message belongs to one code, in the server's sorted code order.
function showRefusedTargets(body) {
  const refused = body?.refused && typeof body.refused === "object" ? body.refused : {}
  const messages = list(body?.messages).filter((message) => typeof message === "string")
  const codes = [...new Set(Object.values(refused).flatMap((entry) => list(entry)))].sort()
  const textFor = new Map(codes.map((code, index) => [code, messages[index]]))
  const items = messages.map((message) => element("li", "", message))
  if (needsRequirement(codes)) items.push(element("li", "", requirementText()))
  byId("targets-messages").replaceChildren(...items)
  let first = null
  for (const nutrient of targetOrder) {
    const entry = list(refused[nutrient])
    if (!entry.length) continue
    const input = byId("target-" + nutrient)
    input.setAttribute("aria-invalid", "true")
    setText(byId(`target-${nutrient}-error`), entry.map((code) => textFor.get(code)).filter(Boolean).join(" ") || "This target was not saved.")
    first ??= input
  }
  first?.focus()
}

function renderHistory() {
  const versions = [...state.history].filter((entry) => Number.isInteger(entry?.version)).sort((a, b) => b.version - a.version)
  byId("history-empty").hidden = versions.length > 0
  const wrap = byId("history-wrap")
  wrap.hidden = versions.length === 0
  const table = element("table", "nut-table")
  table.append(element("caption", "visually-hidden", "Target versions, newest first"))
  const head = element("tr")
  for (const heading of ["Version", "Saved", "Origin", ...targetOrder.map((nutrient) => `${targetNames[nutrient]} (${targetUnits[nutrient]})`)]) {
    const cell = element("th", "", heading)
    cell.scope = "col"
    head.append(cell)
  }
  const thead = element("thead")
  thead.append(head)
  const tbody = element("tbody")
  for (const entry of versions) {
    const row = element("tr")
    const version = element("th", "", String(entry.version))
    version.scope = "row"
    row.append(version, element("td", "", formatStamp(entry.accepted_at) || "Not recorded"), element("td", "", originNames[entry.origin] ?? "Not recorded"))
    for (const nutrient of targetOrder) {
      const value = num(entry[nutrient])
      row.append(element("td", value === null ? "nut-missing" : "", value === null ? text.notSet : formatNumber(value, nutrient === "energy_kcal" ? 0 : 1)))
    }
    tbody.append(row)
  }
  table.append(thead, tbody)
  wrap.replaceChildren(table)
  const form = byId("compare-form")
  form.hidden = versions.length < 2
  for (const [id, index] of [["compare-from", 1], ["compare-to", 0]]) {
    const select = byId(id)
    select.replaceChildren(...versions.map((entry) => {
      const option = element("option", "", "Version " + entry.version)
      option.value = String(entry.version)
      return option
    }))
    if (versions[index]) select.value = String(versions[index].version)
  }
  byId("compare-wrap").hidden = true
  setText(byId("compare-status"), "")
}

function renderComparison() {
  const from = state.history.find((entry) => String(entry?.version) === byId("compare-from").value)
  const to = state.history.find((entry) => String(entry?.version) === byId("compare-to").value)
  const wrap = byId("compare-wrap")
  if (!from || !to || from === to) {
    wrap.hidden = true
    setText(byId("compare-status"), "Choose two different versions.")
    return
  }
  const table = element("table", "nut-table")
  table.append(element("caption", "visually-hidden", `Version ${from.version} compared with version ${to.version}`))
  const head = element("tr")
  for (const heading of ["Target", "Version " + from.version, "Version " + to.version, "Change"]) {
    const cell = element("th", "", heading)
    cell.scope = "col"
    head.append(cell)
  }
  const thead = element("thead")
  thead.append(head)
  const tbody = element("tbody")
  for (const nutrient of targetOrder) {
    const unit = targetUnits[nutrient]
    const before = num(from[nutrient])
    const after = num(to[nutrient])
    let change
    if (before === null && after === null) change = "Not set in either"
    else if (before === null || after === null) change = "Set in one version only"
    else if (before === after) change = "No change"
    else {
      const difference = after - before
      change = signed(difference, unit) + (before ? ` (${signed((difference / before) * 100, "%")})` : "")
    }
    const row = element("tr")
    const name = element("th", "", targetNames[nutrient])
    name.scope = "row"
    row.append(name,
      element("td", before === null ? "nut-missing" : "", before === null ? text.notSet : amountText(before, unit)),
      element("td", after === null ? "nut-missing" : "", after === null ? text.notSet : amountText(after, unit)),
      element("td", "", change))
    tbody.append(row)
  }
  table.append(thead, tbody)
  wrap.replaceChildren(table)
  wrap.hidden = false
  setText(byId("compare-status"), `Version ${from.version} compared with version ${to.version}.`)
}

// ----- Meal plan -----------------------------------------------------------------------------

function changeWeek(days) {
  if (state.dirty) {
    showLine(byId("plan-error"), text.weekBlocked)
    byId("plan-save").focus()
    return
  }
  state.week = addDays(state.week, days)
  state.planId = null
  loadWeek()
}

async function loadWeek() {
  const statusNode = byId("plan-status")
  const errorNode = byId("plan-error")
  setText(byId("week-label"), "Week of " + formatDate(state.week))
  showLine(errorNode, "")
  byId("plan-messages").replaceChildren()
  setText(statusNode, "Loading the week…")
  try {
    const [placement, plans] = await Promise.all([
      request(api("/placement", { week_start: state.week })),
      request(api("/plans", { first: state.week, last: addDays(state.week, 6) })),
    ])
    state.placement = placement
    const newest = new Map()
    for (const plan of list(plans?.plans)) {
      if (plan?.week_start !== state.week || !idPattern.test(str(plan.plan_id))) continue
      const known = newest.get(plan.plan_id)
      if (!known || plan.version > known.version) newest.set(plan.plan_id, plan)
    }
    // Plans still in use first, then the most recently created.
    state.weekPlans = [...newest.values()].sort((a, b) =>
      Number(a.state === "superseded") - Number(b.state === "superseded") || str(b.created_at).localeCompare(str(a.created_at)))
    if (!state.weekPlans.some((plan) => plan.plan_id === state.planId)) state.planId = state.weekPlans[0]?.plan_id ?? null
    await loadPlan(false)
    setText(statusNode, "")
  } catch (error) {
    setText(statusNode, "")
    showLine(errorNode, loadFailureText(error), error)
  }
}

async function loadPlan(announce = true) {
  state.view = null
  state.versionsLoaded = false
  if (state.planId) {
    try {
      state.view = await request(api("/plans/" + state.planId))
    } catch (error) {
      showLine(byId("plan-error"), loadFailureText(error), error)
    }
  }
  state.meals = cloneMeals(state.view?.plan?.meals)
  state.dirty = false
  renderPlan()
  if (announce) setText(byId("plan-status"), "")
}

function cloneMeals(meals) {
  return list(meals).filter((meal) => meal && typeof meal === "object").map((meal) => ({
    day: str(meal.day),
    slot: str(meal.slot),
    label: typeof meal.label === "string" ? meal.label : null,
    start_local: typeof meal.start_local === "string" ? meal.start_local : null,
    timing_basis: str(meal.timing_basis),
    items: list(meal.items).filter((item) => typeof item?.food_ref === "string").map((item) => ({
      food_ref: item.food_ref,
      food_name: str(item.food_name),
      grams: num(item.grams),
    })),
  }))
}

function markDirty() {
  state.dirty = true
  state.solveResult = null
  renderPlanState()
}

function renderPlan() {
  renderPlanChoice()
  renderPlanHead()
  renderPlanNotices()
  renderGrid()
  renderPlanState()
  renderAttribution()
}

function renderPlanChoice() {
  const choice = byId("plan-choice")
  choice.hidden = state.weekPlans.length < 2
  const select = byId("plan-select")
  select.replaceChildren(...state.weekPlans.map((plan, index) => {
    const option = element("option", "", `Plan ${index + 1}: ${stateNames[plan.state] ?? "State not recorded"}, version ${plan.version}`)
    option.value = plan.plan_id
    return option
  }))
  if (state.planId) select.value = state.planId
}

function renderPlanHead() {
  const head = byId("plan-head")
  const plan = state.view?.plan
  if (!plan) {
    head.replaceChildren(element("p", "hint", "No plan for this week yet. Add foods to the meals below, then save the plan."))
    return
  }
  const line = element("p", "nut-plan-state")
  line.append(element("span", "tag", stateNames[plan.state] ?? "State not recorded"), ` Version ${plan.version}`)
  const created = formatStamp(plan.created_at)
  if (created) line.append(` · saved ${created}`)
  const accepted = formatStamp(plan.accepted_at)
  if (plan.state === "accepted" && accepted) line.append(` · accepted ${accepted}`)
  head.replaceChildren(line)
}

function renderPlanNotices() {
  const box = byId("plan-notices")
  const view = state.view
  const parts = []
  const banner = view?.banner ?? state.targets?.banner
  if (str(banner?.text)) parts.push(element("p", "caution nut-banner", banner.text))
  const review = view?.needs_review
  if (view?.plan?.state === "needs_review") {
    const note = element("div", "caution nut-review")
    note.append(element("p", "", str(review?.text) || text.needsReviewFallback))
    const codes = list(review?.codes).map((code) => reviewCodeNames[code]).filter(Boolean)
    if (codes.length) note.append(element("p", "hint", "Entries involved: " + codes.join(", ") + "."))
    parts.push(note)
  }
  const targets = view?.targets
  if (targets?.stale && Number.isInteger(targets.plan_version) && Number.isInteger(targets.current_version)) {
    parts.push(element("p", "nut-note", `Made for targets version ${targets.plan_version}; current is ${targets.current_version}. Solve the plan again to use the current targets.`))
  }
  if (state.library !== "ready") parts.push(element("p", "nut-note", state.libraryDetail || "Food search needs the food library."))
  const days = list(state.placement?.days)
  const hasSlots = days.some((day) => list(day?.meals).length)
  if (!hasSlots) parts.push(element("p", "nut-note", text.noProfile))
  box.replaceChildren(...parts)
}

function failingRefs() {
  return new Set(list(state.view?.needs_review?.foods).map((food) => food?.food_ref).filter((ref) => typeof ref === "string"))
}

function mealFor(day, slot) {
  return state.meals.find((meal) => meal.day === day && meal.slot === slot) ?? null
}

function renderGrid() {
  const grid = byId("plan-grid")
  const days = list(state.placement?.days).filter((day) => validDate(day?.day))
  const failing = failingRefs()
  const totals = new Map(list(state.view?.totals?.days).map((day) => [day?.day, day?.totals]))
  grid.replaceChildren(...days.map((day) => dayColumn(day, failing, totals.get(day.day))))
}

function dayColumn(day, failing, totals) {
  const column = element("section", "nut-day")
  const headingId = "day-" + day.day
  column.setAttribute("aria-labelledby", headingId)
  const heading = element("h3", "nut-day-title", formatDay(day.day))
  heading.id = headingId
  column.append(heading)
  if (dayTypeSingular[day.day_type]) column.append(element("p", "nut-day-type", dayTypeSingular[day.day_type]))
  const session = day.session
  if (session && typeof session === "object") {
    const parts = ["Planned: " + (sessionNames[session.type] ?? "Session")]
    if (Number.isInteger(session.minutes)) parts.push(session.minutes + " min")
    if (clockPattern.test(str(session.start_time))) parts.push("starts " + session.start_time)
    column.append(element("p", "nut-session", parts.join(" · ")))
  }
  if (day.window && typeof day.window === "object") {
    const start = str(day.window.start).slice(11, 16)
    const end = str(day.window.end).slice(11, 16)
    if (clockPattern.test(start) && clockPattern.test(end)) {
      column.append(element("p", "hint", `Spacing around the session: ${start} to ${end} (${str(day.window.label) || "your spacing setting"})`))
    }
  }
  const codes = list(day.codes)
  const notes = list(day.messages).filter((message) => typeof message === "string")
  if (codes.includes("no_routine")) notes.unshift(text.noRoutine)
  if (codes.includes("no_spacing_setting")) notes.push(text.noSpacing)
  for (const note of notes) column.append(element("p", "nut-note", note))

  const placed = list(day.meals).filter((meal) => typeof meal?.slot === "string")
  const slots = new Map(placed.map((meal) => [meal.slot, meal]))
  for (const meal of state.meals) {
    if (meal.day === day.day && !slots.has(meal.slot)) slots.set(meal.slot, null)
  }
  const entries = [...slots.entries()].map(([slot, entry]) => {
    const meal = mealFor(day.day, slot)
    const time = meal?.start_local ?? entry?.start_local ?? ""
    return { slot, entry, meal, time }
  }).sort((a, b) => a.time.localeCompare(b.time))
  const mealsNode = element("div", "nut-meals")
  for (const item of entries) mealsNode.append(mealCard(day.day, item, failing))
  column.append(mealsNode)
  column.append(dayTotals(totals))
  return column
}

function mealCard(day, { slot, entry, meal, time }, failing) {
  const card = element("div", "nut-meal")
  const head = element("div", "nut-meal-head")
  head.append(element("h4", "nut-meal-name", slotName(slot)))
  if (clockPattern.test(time)) head.append(element("span", "nut-meal-time", time))
  card.append(head)
  const basis = meal?.timing_basis || entry?.timing_basis
  if (basis === "moved_for_training") card.append(element("span", "tag", text.movedForTraining))
  else if (basis === "owner") card.append(element("span", "tag", text.ownerTime))
  if (entry?.not_moved === true) card.append(element("span", "tag", text.notMoved))
  const items = element("ul", "nut-items")
  for (const item of meal?.items ?? []) items.append(itemRow(day, slot, meal, item, failing))
  card.append(items)
  const add = element("button", "nut-add", "Add food")
  add.type = "button"
  add.dataset.day = day
  add.dataset.slot = slot
  add.setAttribute("aria-label", `Add food to ${slotName(slot)}, ${formatDay(day)}`)
  add.disabled = state.library !== "ready" || (meal?.items.length ?? 0) >= 12
  add.addEventListener("click", () => openDialog(day, slot, entry, add))
  card.append(add)
  return card
}

function itemRow(day, slot, meal, item, failing) {
  const row = element("li", "nut-item")
  const name = element("div", "nut-item-name")
  name.append(element("span", "", item.food_name || text.libraryMissingName))
  if (failing.has(item.food_ref)) name.append(" ", element("span", "tag", text.notPassing))
  row.append(name)
  const controls = element("div", "nut-item-controls")
  const field = element("div", "nut-grams")
  const input = element("input")
  input.type = "number"
  input.min = String(gramRange[0])
  input.max = String(gramRange[1])
  input.step = "any"
  input.inputMode = "decimal"
  input.value = item.grams === null ? "" : String(item.grams)
  input.id = `grams-${day}-${slot}-${meal.items.indexOf(item)}`
  input.className = "nut-grams-input"
  const label = element("label", "", "Grams")
  label.htmlFor = input.id
  const error = element("p", "field-error")
  error.id = input.id + "-error"
  input.setAttribute("aria-describedby", error.id)
  input.addEventListener("input", () => {
    const value = Number(input.value)
    const ok = input.value.trim() !== "" && Number.isFinite(value) && value >= gramRange[0] && value <= gramRange[1]
    input.setAttribute("aria-invalid", String(!ok))
    setText(error, ok ? "" : text.gramsRange)
    item.grams = ok ? value : null
    markDirty()
  })
  field.append(label, input)
  const remove = element("button", "nut-item-remove", "Remove")
  remove.type = "button"
  remove.setAttribute("aria-label", `Remove ${item.food_name || "this food"} from ${slotName(slot)}, ${formatDay(day)}`)
  remove.addEventListener("click", () => {
    meal.items = meal.items.filter((entry) => entry !== item)
    if (!meal.items.length) state.meals = state.meals.filter((entry) => entry !== meal)
    markDirty()
    renderGrid()
    setText(byId("plan-status"), (item.food_name || "The food") + " removed. Save your changes to keep this.")
    // Day and slot are a valid date and a closed slot key, so they are safe in a selector.
    document.querySelector(`.nut-add[data-day="${day}"][data-slot="${slot}"]`)?.focus()
  })
  controls.append(field, remove)
  row.append(controls, error, foodDetails(item))
  return row
}

// "Every number links to its food row, source and version" (5.2): the library's own record.
function foodDetails(item) {
  const details = element("details", "nut-food-details")
  details.append(element("summary", "", "Food data"))
  const body = element("div", "nut-food-body")
  details.append(body)
  let filled = false
  details.addEventListener("toggle", () => {
    if (!details.open || filled) return
    filled = true
    fillFoodDetails(body, item.food_ref)
  })
  return details
}

function sourceName(source) {
  const found = state.sources.find((entry) => entry?.source === source)
  return str(found?.name) || str(source) || "Source not recorded"
}

async function fillFoodDetails(body, ref) {
  const line = element("p", "feedback", "Loading…")
  line.setAttribute("role", "status")
  body.replaceChildren(line)
  if (!foodRefPattern.test(ref)) {
    setText(line, "Food data is not available for this item.")
    return
  }
  try {
    const payload = await request(api("/foods/" + encodeURIComponent(ref)))
    const food = payload?.food
    if (payload?.state !== "ready" || !food || typeof food !== "object") {
      setText(line, str(payload?.detail) || "Food data is not available for this item.")
      return
    }
    const facts = element("dl", "nut-facts")
    const fact = (term, value) => {
      const wrap = element("div")
      wrap.append(element("dt", "", term), element("dd", "", value))
      facts.append(wrap)
    }
    fact("Source", `${sourceName(food.source)}, version ${str(food.version)}, food ID ${str(food.source_id)}`)
    if (str(food.food_group)) fact("Food group", food.food_group)
    const per100 = element("ul", "nut-per100")
    for (const key of libraryNutrientOrder) {
      const entry = food.nutrients?.[key]
      if (!entry || typeof entry !== "object") continue
      let value
      if (entry.state === "blr") value = text.belowLimit
      else if (entry.state === "value" && num(entry.per_100g) !== null) value = amountText(entry.per_100g, str(entry.unit) || "")
      else value = text.noValue
      per100.append(element("li", entry.state === "value" ? "" : "nut-missing", `${totalNames[key]}: ${value}`))
    }
    const allergens = food.allergens
    const allergenList = element("ul", "nut-per100")
    if (allergens && typeof allergens === "object") {
      // One line per state, in a fixed order, naming its allergens; unknown states are skipped.
      const labels = allergens.labels ?? {}
      for (const stateWord of allergenStateOrder) {
        if (typeof labels[stateWord] !== "string") continue
        const names = Object.keys(allergenNames)
          .filter((key) => allergens.allergens?.[key] === stateWord)
          .map((key) => allergenNames[key])
        if (!names.length) continue
        allergenList.append(element("li", "", `${labels[stateWord]}: ${names.join("; ")}`))
      }
    }
    const parts = [facts, element("p", "nut-facts-title", "Per 100 g in the source database"), per100]
    if (allergens?.status === "uncertain" && typeof allergens.labels?.status_uncertain === "string") {
      parts.push(element("p", "nut-note", allergens.labels.status_uncertain))
    }
    if (allergenList.children.length) parts.push(element("p", "nut-facts-title", "Curated allergen map"), allergenList)
    for (const key of ["generic_name", "cross_contact"]) {
      if (typeof allergens?.notices?.[key] === "string") parts.push(element("p", "hint", allergens.notices[key]))
    }
    body.replaceChildren(...parts)
  } catch (error) {
    setText(line, failureText(error, "Food data could not be loaded."))
  }
}

function totalLine(nutrient, total) {
  const item = element("li", "nut-total")
  const unit = str(total?.unit)
  const name = element("span", "nut-total-name", totalNames[nutrient] + ": ")
  item.append(name)
  if (!total || typeof total !== "object" || total.state === "missing" || total.amount === null || total.amount === undefined) {
    item.classList.add("nut-missing")
    item.append(text.noValue)
    return item
  }
  item.append(amountText(total.amount, unit))
  if (total.state === "partial") item.append(" ", element("span", "tag", "Partial total"))
  for (const label of list(total.labels)) {
    if (typeof label?.text === "string") item.append(element("span", "nut-total-note", label.text))
  }
  return item
}

function dayTotals(totals) {
  const box = element("div", "nut-day-totals")
  if (state.dirty && state.view) {
    box.append(element("p", "hint", text.totalsAfterSave))
    return box
  }
  if (!totals || typeof totals !== "object") return box
  const energy = totals.energy_kcal
  if (!energy || energy.items === 0) {
    box.append(element("p", "hint", text.noFoods))
    return box
  }
  box.append(element("p", "nut-totals-title", "Day totals"))
  const listNode = element("ul", "nut-totals")
  for (const nutrient of dayTotalOrder) listNode.append(totalLine(nutrient, totals[nutrient]))
  box.append(listNode)
  return box
}

function renderWeekTotals() {
  const box = byId("plan-totals")
  const week = state.view?.totals?.week
  if (!state.view || state.dirty || !week || typeof week !== "object") {
    box.replaceChildren()
    return
  }
  const heading = element("h3", "nut-subhead", "Week totals")
  if (!week.energy_kcal || week.energy_kcal.items === 0) {
    box.replaceChildren(heading, element("p", "hint", text.noFoods))
    return
  }
  const listNode = element("ul", "nut-totals nut-totals-week")
  for (const nutrient of weekTotalOrder) listNode.append(totalLine(nutrient, week[nutrient]))
  box.replaceChildren(heading, listNode)
}

function renderSolver() {
  const box = byId("plan-solver")
  const solver = state.view?.plan?.solver
  const parts = []
  if (!state.dirty && solver && typeof solver === "object") {
    parts.push(element("h3", "nut-subhead", "Solver result"))
    const lines = element("ul", "nut-residuals")
    for (const day of list(solver.days)) {
      const residuals = day?.residuals && typeof day.residuals === "object" ? Object.values(day.residuals) : []
      for (const residual of residuals) {
        if (typeof residual?.line !== "string") continue
        lines.append(element("li", "", `${formatDay(day.day)}: ${residual.line}`))
      }
    }
    if (lines.children.length) parts.push(lines)
    else parts.push(element("p", "hint", "No targets to compare with were saved when this plan was solved."))
  }
  const result = state.solveResult
  if (result) {
    for (const message of list(result.messages)) if (typeof message === "string") parts.push(element("p", "nut-note", message))
    if (needsRequirement(result.codes)) parts.push(element("p", "hint", requirementText()))
  }
  box.replaceChildren(...parts)
}

function renderAcceptance() {
  const box = byId("plan-acceptance")
  const view = state.view
  const parts = []
  if (view && !state.dirty) {
    const plan = view.plan
    const acceptance = view.acceptance
    if (plan?.state === "accepted") {
      parts.push(element("p", "nut-note", "This plan is accepted. Edits make a new draft version."))
    } else if (plan?.state === "superseded") {
      parts.push(element("p", "nut-note", "A newer version replaced this plan."))
    } else if (acceptance && acceptance.acceptable === false) {
      parts.push(element("p", "nut-accept-title", "This plan cannot be accepted yet:"))
      const reasons = element("ul", "nut-messages")
      for (const message of list(acceptance.messages)) if (typeof message === "string") reasons.append(element("li", "", message))
      if (needsRequirement(acceptance.codes)) reasons.append(element("li", "", requirementText()))
      parts.push(reasons)
    } else if (acceptance?.acceptable === true) {
      parts.push(element("p", "nut-note", "This draft passes the app's checks (bounds, energy floor and your food entries). These are product rules, not a clinical review."))
    }
  }
  box.replaceChildren(...parts)
  const confirm = byId("plan-confirm-box")
  const needed = Boolean(view && !state.dirty && view.acceptance?.clinician_confirmation_required === true && view.plan?.state !== "accepted")
  confirm.hidden = !needed
  setText(byId("plan-confirm-label"), str(view?.banner?.confirmation_label) || "I have discussed, or will discuss, these with my clinician")
}

function renderPlanState() {
  const plan = state.view?.plan
  const hasItems = state.meals.some((meal) => meal.items.length)
  const save = byId("plan-save")
  setText(save, plan ? "Save changes" : "Save plan")
  save.disabled = plan ? !state.dirty : !hasItems
  byId("plan-discard").hidden = !(plan && state.dirty)
  const solve = byId("plan-solve")
  const accept = byId("plan-accept")
  solve.hidden = !plan
  accept.hidden = !plan || plan.state === "accepted" || plan.state === "superseded"
  solve.disabled = state.dirty || state.library !== "ready"
  accept.disabled = state.dirty
  const messages = byId("plan-messages")
  if (state.dirty && plan) {
    if (messages.dataset.kind !== "dirty") {
      messages.dataset.kind = "dirty"
      messages.replaceChildren(element("li", "", text.saveFirst))
    }
  } else if (messages.dataset.kind === "dirty") {
    delete messages.dataset.kind
    messages.replaceChildren()
  }
  byId("versions-details").hidden = !plan
  renderWeekTotals()
  renderSolver()
  renderAcceptance()
  if (state.dirty) {
    for (const node of document.querySelectorAll(".nut-day-totals")) {
      if (node.textContent !== text.totalsAfterSave) node.replaceChildren(element("p", "hint", text.totalsAfterSave))
    }
  }
}

function renderAttribution() {
  const box = byId("plan-attribution")
  const parts = []
  const view = state.view
  if (str(view?.origin_label)) parts.push(element("p", "nut-origin", view.origin_label))
  const filter = str(view?.totals?.filter_notice) || str(state.notices.plan_filter)
  if (filter) parts.push(element("p", "nut-note", filter))
  for (const key of ["pattern_notice", "intolerance_notice"]) {
    if (str(view?.totals?.[key])) parts.push(element("p", "nut-note", view.totals[key]))
  }
  const sources = list(view?.food_library?.sources).length ? list(view.food_library.sources) : state.sources
  if (sources.length) {
    const listNode = element("ul", "nut-sources-list")
    for (const source of sources) {
      const item = element("li")
      const name = [str(source?.name), str(source?.version) ? "version " + source.version : ""].filter(Boolean).join(", ")
      if (name) item.append(element("span", "nut-source-name", name))
      if (str(source?.attribution)) item.append(element("span", "nut-source-attribution", source.attribution))
      if (/^https:\/\//.test(str(source?.licence_url))) {
        const link = element("a", "", str(source.licence_link_text) || str(source.licence) || "Licence")
        link.href = source.licence_url
        link.rel = "noopener noreferrer"
        item.append(link)
      }
      listNode.append(item)
    }
    parts.push(element("p", "nut-facts-title", "Food data"), listNode)
  }
  box.replaceChildren(...parts)
}

function discardPlan() {
  state.meals = cloneMeals(state.view?.plan?.meals)
  state.dirty = false
  renderGrid()
  renderPlanState()
  setText(byId("plan-status"), "Changes discarded.")
  byId("plan-title").focus()
}

function mealsPayload() {
  const placed = new Map()
  for (const day of list(state.placement?.days)) {
    for (const meal of list(day?.meals)) placed.set(day.day + "|" + meal.slot, meal)
  }
  const meals = []
  for (const meal of state.meals) {
    const items = meal.items.filter((item) => item.grams !== null).map((item) => ({ food_ref: item.food_ref, grams: item.grams }))
    if (!items.length) continue
    const entry = { day: meal.day, slot: meal.slot, items }
    if (meal.label) entry.label = meal.label
    // A meal at one of the owner's meal times is placed by the server again; any other keeps its time.
    if (!placed.has(meal.day + "|" + meal.slot) && clockPattern.test(str(meal.start_local))) entry.start_local = meal.start_local
    meals.push(entry)
  }
  return meals
}

function showPlanFailure(error, fallback) {
  showLine(byId("plan-error"), failureText(error, fallback), error)
  const messages = byId("plan-messages")
  delete messages.dataset.kind
  const extra = list(error?.body?.messages).filter((message) => typeof message === "string" && message !== detailOf(error))
  const foods = list(error?.body?.foods).map((food) => str(food?.name)).filter(Boolean)
  const items = extra.map((message) => element("li", "", message))
  if (foods.length && codeOf(error) === "food_filters") items.push(element("li", "", "Foods involved: " + foods.join(", ")))
  if (needsRequirement(error?.body?.codes)) items.push(element("li", "", requirementText()))
  messages.replaceChildren(...items)
}

async function savePlan() {
  const button = byId("plan-save")
  const invalid = document.querySelector('.nut-grams-input[aria-invalid="true"]')
  if (invalid) {
    showLine(byId("plan-error"), text.gramsRange)
    invalid.focus()
    return
  }
  const meals = mealsPayload()
  const plan = state.view?.plan
  setBusy(button, true)
  showLine(byId("plan-error"), "")
  setText(byId("plan-status"), "Saving…")
  try {
    const result = plan
      ? await request(api("/plans/" + plan.plan_id), jsonOptions("PUT", { version: state.view.newest_version ?? plan.version, meals }))
      : await request(api("/plans"), jsonOptions("POST", { week_start: state.week, meals }))
    state.planId = result?.plan?.plan_id ?? state.planId
    await loadWeek()
    setText(byId("plan-status"), plan ? "Changes saved as version " + (state.view?.plan?.version ?? "") + "." : "Plan saved.")
    byId("plan-title").focus()
  } catch (error) {
    setText(byId("plan-status"), "")
    showPlanFailure(error, "The plan could not be saved.")
  } finally {
    setBusy(button, false)
    renderPlanState()
  }
}

async function solvePlan() {
  const button = byId("plan-solve")
  const plan = state.view?.plan
  if (!plan) return
  setBusy(button, true)
  showLine(byId("plan-error"), "")
  byId("plan-messages").replaceChildren()
  setText(byId("plan-status"), "Solving…")
  try {
    const result = await request(api(`/plans/${plan.plan_id}/solve`), jsonOptions("POST", { version: state.view.newest_version ?? plan.version }))
    await loadPlan(false)
    state.solveResult = result
    renderSolver()
    setText(byId("plan-status"), result?.acceptable ? "Solved. Amounts were set against your targets." : "Solved. See the result below before accepting.")
  } catch (error) {
    setText(byId("plan-status"), "")
    showPlanFailure(error, "The plan could not be solved.")
  } finally {
    setBusy(button, false)
    renderPlanState()
  }
}

async function acceptPlan() {
  const button = byId("plan-accept")
  const plan = state.view?.plan
  if (!plan) return
  setBusy(button, true)
  showLine(byId("plan-error"), "")
  byId("plan-messages").replaceChildren()
  setText(byId("plan-status"), "Accepting…")
  try {
    await request(api(`/plans/${plan.plan_id}/accept`), jsonOptions("POST", {
      version: state.view.newest_version ?? plan.version,
      clinician_confirmed: byId("plan-confirm").checked,
    }))
    byId("plan-confirm").checked = false
    await loadWeek()
    setText(byId("plan-status"), "Plan accepted.")
    byId("plan-title").focus()
  } catch (error) {
    setText(byId("plan-status"), "")
    showPlanFailure(error, "The plan could not be accepted.")
    if (codeOf(error) === "clinician_confirmation_required") {
      byId("plan-confirm-box").hidden = false
      byId("plan-confirm").focus()
    }
  } finally {
    setBusy(button, false)
    renderPlanState()
  }
}

async function loadVersions() {
  const plan = state.view?.plan
  const statusNode = byId("versions-status")
  const body = byId("versions-body")
  if (!plan) return
  setText(statusNode, "Loading versions…")
  try {
    const [history, diff] = await Promise.all([
      request(api(`/plans/${plan.plan_id}/history`)),
      request(api(`/plans/${plan.plan_id}/diff`)).catch((error) => (error?.status === 422 ? null : Promise.reject(error))),
    ])
    state.versionsLoaded = true
    const versions = element("ul", "nut-list")
    for (const entry of [...list(history?.versions)].reverse()) {
      const parts = [`Version ${entry.version}`, stateNames[entry.state] ?? "State not recorded"]
      const created = formatStamp(entry.created_at)
      if (created) parts.push("saved " + created)
      if (Number.isInteger(entry.target_version)) parts.push("targets version " + entry.target_version)
      versions.append(element("li", "nut-list-item", parts.join(" · ")))
    }
    const parts = [element("h3", "nut-subhead", "Versions"), versions]
    if (diff && diff.to) parts.push(...diffParts(diff))
    body.replaceChildren(...parts)
    setText(statusNode, "")
  } catch (error) {
    setText(statusNode, failureText(error, "Versions could not be loaded."))
  }
}

function mealWords(meal) {
  const items = list(meal?.items).map((item) => `${str(item.food_name)} ${amountText(item.grams, "g")}`)
  return `${formatDay(meal?.day)}, ${slotName(meal?.slot)}: ${items.join(", ") || text.noFoods}`
}

function diffParts(diff) {
  const title = diff.from
    ? `Changes from version ${diff.from.version} to version ${diff.to.version}`
    : `Version ${diff.to.version} is the first version`
  const parts = [element("h3", "nut-subhead", title)]
  const groups = [["Added", list(diff.meals?.added)], ["Removed", list(diff.meals?.removed)]]
  for (const [label, meals] of groups) {
    if (!meals.length) continue
    const listNode = element("ul", "nut-list")
    for (const meal of meals) listNode.append(element("li", "nut-list-item", mealWords(meal)))
    parts.push(element("p", "nut-facts-title", label), listNode)
  }
  const changed = list(diff.meals?.changed)
  if (changed.length) {
    const listNode = element("ul", "nut-list")
    for (const change of changed) {
      const item = element("li", "nut-list-item")
      item.append(element("span", "", "Before: " + mealWords(change.from)), element("span", "", "After: " + mealWords(change.to)))
      listNode.append(item)
    }
    parts.push(element("p", "nut-facts-title", "Changed"), listNode)
  }
  const from = diff.totals?.from?.week?.energy_kcal
  const to = diff.totals?.to?.week?.energy_kcal
  if (to) {
    const before = from ? (from.amount === null ? text.noValue : amountText(from.amount, "kcal")) : "No earlier version"
    const after = to.amount === null ? text.noValue : amountText(to.amount, "kcal")
    parts.push(element("p", "nut-note", `Week energy: ${before} before, ${after} after.`))
  }
  if (parts.length === 1) parts.push(element("p", "hint", "No meals changed."))
  return parts
}

// ----- Food search dialog --------------------------------------------------------------------

function openDialog(day, slot, entry, opener) {
  dialogTarget = { day, slot, entry }
  dialogOpener = opener
  setText(byId("food-dialog-for"), `${formatDay(day)} · ${slotName(slot)}`)
  setText(byId("food-status"), "")
  byId("food-results").replaceChildren()
  setText(byId("food-notice"), str(state.notices.plan_filter))
  byId("food-grams").removeAttribute("aria-invalid")
  setText(byId("food-grams-error"), "")
  const dialog = byId("food-dialog")
  if (typeof dialog.showModal === "function") dialog.showModal()
  else dialog.setAttribute("open", "")
  byId("food-query").focus()
}

function closeDialog() {
  const dialog = byId("food-dialog")
  if (typeof dialog.close === "function") dialog.close()
  else {
    dialog.removeAttribute("open")
    restoreDialogFocus()
  }
}

function restoreDialogFocus() {
  const opener = dialogOpener
  dialogOpener = null
  if (opener?.isConnected) opener.focus()
  else byId("plan-title").focus()
}

function dialogGrams() {
  const input = byId("food-grams")
  const value = Number(input.value)
  const ok = input.value.trim() !== "" && Number.isFinite(value) && value >= gramRange[0] && value <= gramRange[1]
  input.setAttribute("aria-invalid", String(!ok))
  setText(byId("food-grams-error"), ok ? "" : text.gramsRange)
  return ok ? value : null
}

async function searchFoods() {
  const query = byId("food-query").value.trim()
  const statusNode = byId("food-status")
  const results = byId("food-results")
  if (!query) {
    setText(statusNode, "Type part of a food name first.")
    byId("food-query").focus()
    return
  }
  setText(statusNode, "Searching…")
  try {
    const payload = await request(api("/foods", { q: query, limit: "20" }))
    if (payload?.state !== "ready") {
      results.replaceChildren()
      setText(statusNode, str(payload?.detail) || "Food search needs the food library.")
      return
    }
    const foods = list(payload.foods).filter((food) => typeof food?.food_ref === "string")
    results.replaceChildren(...foods.map((food) => {
      const item = element("li", "nut-result")
      item.append(foodSummary(food, payload.labels))
      const add = element("button", "", "Add")
      add.type = "button"
      add.setAttribute("aria-label", "Add " + str(food.name))
      add.addEventListener("click", () => addFood(food))
      item.append(add)
      return item
    }))
    const words = [foods.length ? counted(foods.length, "food") + " found." : "No foods found."]
    const hidden = num(payload.hidden) ?? 0
    if (hidden > 0) words.push(`${counted(hidden, "food")} left out because ${hidden === 1 ? "it does" : "they do"} not pass your allergy and food entries.`)
    if (payload.profile_saved === false) words.push("Your food entries are not saved yet, so only supplements are left out.")
    setText(statusNode, words.join(" "))
    if (typeof payload.notices?.plan_filter === "string") setText(byId("food-notice"), payload.notices.plan_filter)
  } catch (error) {
    results.replaceChildren()
    setText(statusNode, failureText(error, "The search could not be completed."))
  }
}

function addFood(food) {
  const grams = dialogGrams()
  if (grams === null || !dialogTarget) {
    byId("food-grams").focus()
    return
  }
  const { day, slot } = dialogTarget
  let meal = mealFor(day, slot)
  if (!meal) {
    meal = { day, slot, label: null, start_local: null, timing_basis: "", items: [] }
    state.meals.push(meal)
  }
  meal.items.push({ food_ref: food.food_ref, food_name: str(food.name), grams })
  markDirty()
  renderGrid()
  dialogOpener = null
  closeDialog()
  const index = meal.items.length - 1
  setText(byId("plan-status"), `${str(food.name)} added to ${slotName(slot)}. Save the plan to keep it.`)
  byId(`grams-${day}-${slot}-${index}`)?.focus()
}

// ----- Calendar ------------------------------------------------------------------------------

function renderPrivacy() {
  const chosen = state.profile?.calendar_privacy ?? profileDefaults.calendar_privacy
  const box = byId("privacy-options")
  if (!box.children.length) {
    box.replaceChildren(...options("calendar_privacy", Object.keys(privacyNames)).map((key) => {
      const [label, description] = privacyNames[key] ?? [key, ""]
      return radio("calendar_privacy", key, label, false, description)
    }))
  }
  for (const input of document.querySelectorAll('input[name="calendar_privacy"]')) input.checked = input.value === chosen
}

async function savePrivacy(event) {
  event.preventDefault()
  const button = byId("privacy-save")
  const statusNode = byId("privacy-status")
  const errorNode = byId("privacy-error")
  const chosen = radioValue("calendar_privacy") ?? "minimal"
  setBusy(button, true)
  showLine(errorNode, "")
  setText(statusNode, "Saving…")
  try {
    const result = await request(api("/profile"), jsonOptions("PUT", {
      profile: { ...storedProfile(), calendar_privacy: chosen },
      revision: state.revision,
    }))
    const moved = list(result?.needs_review).length
    await reloadSummaries()
    if (moved) await loadWeek()
    setText(statusNode, "Calendar detail saved: " + (privacyNames[chosen]?.[0] ?? chosen) + ".")
  } catch (error) {
    setText(statusNode, "")
    showLine(errorNode, failureText(error, "The calendar detail could not be saved."), error)
  } finally {
    setBusy(button, false)
  }
}
