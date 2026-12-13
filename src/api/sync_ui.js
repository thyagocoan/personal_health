"use strict"

const byId = (id) => document.getElementById(id)
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 })
const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" })
const dateOnly = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" })
const weeklyDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" })
const weeklyLabel = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", timeZone: "UTC" })
const weeklyNumber = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 })
const timezone = new Intl.DateTimeFormat().resolvedOptions().timeZone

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

// Above the views, so it is seen on every one. A retry reloads the status, the lab summary, the
// workout list, the planned and recorded weeks and the vitals on screen, as Refresh does.
const storage = storageNotice((node) => byId("refresh-error").before(node), () => {
  workoutState.statusKey = ""
  comparison.stale = true
  vitals?.invalidate()
  refresh()
  refreshLabSummary()
})
// The page-level line only ever reports a failed load, so it always steps aside for the notice.
byId("refresh-error").setAttribute("data-storage-line", "")

// A section's "Could not load" line is marked so it steps aside while the storage notice shows
// (health_ui.css); any other text in the same place stays visible.
function setLoadLine(node, text, failed) {
  setText(node, text)
  node.toggleAttribute("data-storage-line", failed)
}
const dailyUnits = {
  steps: "steps",
  sleep_hours: "hr",
  exercise_minutes: "min",
  active_energy_kcal: "kcal",
  basal_energy_kcal: "kcal",
}
const metricLabels = {
  step_count: "Steps",
  active_energy: "Active energy",
  basal_energy_burned: "Resting energy",
  body_mass: "Weight",
  body_mass_index: "BMI",
  apple_exercise_time: "Exercise time",
  walking_running_distance: "Walking + running distance",
  hrv: "Heart rate variability",
}
const summaryMetrics = {
  "summary-resting-heart-rate": ["resting_heart_rate"],
  "summary-hrv": ["heart_rate_variability", "heart_rate_variability_sdnn", "hrv", "hrv_sdnn"],
  "summary-vo2-max": ["vo2_max"],
  "summary-cardio-recovery": ["cardio_recovery", "heart_rate_recovery_one_minute", "heart_rate_recovery"],
  "cardio-heart-rate": ["heart_rate"],
  "cardio-blood-oxygen": ["blood_oxygen_saturation", "oxygen_saturation", "blood_oxygen"],
  "cardio-respiratory-rate": ["respiratory_rate"],
}
const favoriteMetrics = {
  "resting-heart-rate": summaryMetrics["summary-resting-heart-rate"],
  hrv: summaryMetrics["summary-hrv"],
  "vo2-max": summaryMetrics["summary-vo2-max"],
  "cardio-recovery": summaryMetrics["summary-cardio-recovery"],
  "heart-rate": ["heart_rate"],
  "blood-oxygen": ["blood_oxygen_saturation", "oxygen_saturation", "blood_oxygen"],
  "respiratory-rate": ["respiratory_rate"],
  ecg: ["ecg_count"],
  workouts: ["workout_count"],
}
const favoriteTotals = {
  steps: "steps", "sleep-duration": "sleep_hours", "exercise-time": "exercise_minutes",
  "active-energy": "active_energy_kcal", "resting-energy": "basal_energy_kcal", distance: "distance_km",
}
const australianGuidelines = "https://www.health.gov.au/topics/physical-activity/24-hour-movement-guidelines-for-all-australians"
const guidelinesByAge = {
  adult: australianGuidelines + "/recommendations-for-adults-18-to-64-years",
  older_adult: australianGuidelines + "/recommendations-for-older-adults-65-years-and-over",
}
const stepGuidelines = "https://www.health.gov.au/sites/default/files/2026-03/australian-24-hour-movement-guidelines-for-adults-18-to-64-years-and-older-adults-65-years.pdf"
const bmiGuidelines = "https://www.healthdirect.gov.au/procedures/health-screenings/body-mass-index-bmi-and-waist-circumference"
const reportingDate = new Intl.DateTimeFormat("en-CA", {
  timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit",
})
const sectionLabels = {
  metrics: "Health metrics",
  workouts: "Workouts",
  ecg: "ECG",
  heartRateNotifications: "Heart rate notifications",
  cycleTracking: "Cycle tracking",
  stateOfMind: "State of mind",
  medications: "Medications",
  symptoms: "Symptoms",
}
const regions = {
  head: {
    title: "Head & sleep",
    description: "Sleep for the night ending on the selected date, with your latest related readings.",
    measurements: [
      { label: "Sleep duration", daily: "sleep_hours", unit: "hr", metrics: ["sleep_total"] },
      { label: "Sleep breathing disturbances", metrics: ["apple_sleeping_breathing_disturbances", "sleep_breathing_disturbances", "breathing_disturbances"] },
      { label: "Sleeping wrist temperature", metrics: ["apple_sleeping_wrist_temperature", "sleeping_wrist_temperature"] },
      { label: "Mindful minutes", metrics: ["mindful_minutes", "mindful_session"] },
    ],
  },
  chest: {
    title: "Heart & lungs",
    description: "Latest cardiovascular and respiratory readings.",
    measurements: [
      { label: "Heart rate", metrics: ["heart_rate"] },
      { label: "Resting heart rate", metrics: ["resting_heart_rate"] },
      // Shown once the vitals routes answer; the reading and its state come from vitals_ui.js.
      { label: "Blood pressure", vitals: "blood_pressure" },
      { label: "Heart rate variability", metrics: ["heart_rate_variability", "heart_rate_variability_sdnn", "hrv", "hrv_sdnn"] },
      { label: "Blood oxygen", metrics: ["oxygen_saturation", "blood_oxygen_saturation", "blood_oxygen"] },
      { label: "Respiratory rate", metrics: ["respiratory_rate"] },
      { label: "ECG recordings", section: "ecg" },
    ],
  },
  torso: {
    title: "Body measurements",
    description: "Latest readings from Apple Health or your profile.",
    measurements: [
      { label: "Weight", body: "weight_kg", time: "weight_at", unit: "kg" },
      { label: "Height", body: "height_m", time: "height_at", unit: "cm", scale: 100 },
      { label: "BMI", body: "bmi", detail: "Calculated from weight and height" },
      { label: "Body fat", metrics: ["body_fat_percentage", "body_fat"] },
      { label: "Waist circumference", metrics: ["waist_circumference"] },
      { label: "Lean body mass", metrics: ["lean_body_mass"] },
    ],
  },
  legs: {
    title: "Movement",
    description: "Activity for the selected date and your latest mobility readings.",
    measurements: [
      { label: "Steps", daily: "steps", unit: "steps" },
      { label: "Walking + running distance", daily: "distance_km", unit: "km" },
      { label: "Exercise time", daily: "exercise_minutes", unit: "min" },
      { label: "Flights climbed", metrics: ["flights_climbed"] },
      { label: "Walking speed", metrics: ["walking_speed"] },
      { label: "Walking step length", metrics: ["walking_step_length"] },
    ],
  },
}

const weeklyMetricKey = "personal-health:weekly-metric:v1"
const earliestDay = "2000-01-01"
const dayLength = 24 * 60 * 60 * 1000

let refreshing = false
let refreshAgain = false
let hasUpload = false
// An empty selection follows the last completed day; otherwise it is an explicit YYYY-MM-DD.
let selectedDay = ""
let displayedSelection = ""
let dateRefreshTimer = 0
let readings = {}
let sampleCounts = {}
let weightHistory = []
let activeRegion = "torso"
// The status and daily record on screen. Both change only once a status has rendered.
let lastStatus = {}
let shownDaily = null
let renderedStatus = ""
let bodyExplorer = null
let refreshingLabs = false
let updateFavoriteTrends = null
// Apple vitals (vitals_ui.js), started the first time a view shows one of its elements.
let vitals = null
let vitalsStatusKey = ""
const summarySparklines = new Map()
const regionButtons = [...document.querySelectorAll(".body-marker")]

// Live regions announce every write, so leave them alone when the text is the same.
function setText(element, text) {
  if (element.textContent !== text) element.textContent = text
}

function localDay(timestamp) {
  const date = new Date(timestamp)
  if (!timestamp || !Number.isFinite(date.getTime())) return ""
  const parts = Object.fromEntries(reportingDate.formatToParts(date).map(({ type, value }) => [type, value]))
  return [parts.year, parts.month, parts.day].join("-")
}

function trendDays(status) {
  return Array.isArray(status.trend) ? status.trend.filter((day) => typeof day?.day === "string") : []
}

// Daily totals arrive once a day is complete, so without an explicit choice show the last
// finished day. The seven-day window still ends today.
function dailyFor(status, selection) {
  const days = trendDays(status)
  if (!selection && days.length > 1 && days.at(-1).day === localDay(Date.now())) return days.at(-2)
  return typeof status.daily?.day === "string" ? status.daily : days.at(-1) ?? null
}

function favoriteSeries(id, title) {
  const metric = id === "weekly-trend" ? byId("weekly-metric").value : favoriteTotals[id]
  const keys = favoriteMetrics[id]
  const weight = id === "weight" || id === "weight-trend"
  if (!metric && !keys && !weight) return null

  let recordedWeights
  if (weight) {
    recordedWeights = new Map(weightHistory.map((point) => [localDay(point.start), point.weight_kg]))
    const body = lastStatus.body
    if (Number.isFinite(body?.weight_kg) && body.weight_at) {
      recordedWeights.set(localDay(body.weight_at), body.weight_kg)
    }
  }
  let averaged = false
  const values = trendDays(lastStatus).map((day) => {
    if (metric) return { day: day.day, value: day[metric], unit: metric === "distance_km" ? "km" : dailyUnits[metric] }
    const daily = lastStatus.metric_trend?.[day.day]
    if (weight) {
      return { day: day.day, value: recordedWeights.get(day.day) ?? daily?.weight_kg?.value, unit: "kg" }
    }
    const reading = latestSummaryReading(daily, keys)
    if (reading?.aggregate === "mean") averaged = true
    return { day: day.day, value: reading?.value, unit: reading?.unit }
  })
  return {
    label: id === "weekly-trend"
      ? byId("weekly-metric").selectedOptions[0].textContent.trim()
      : title + (averaged ? " daily average" : ""),
    // Favourites that plot the same series share a key, so Overview draws the chart once.
    key: weight ? "weight" : metric ?? id,
    metric: weight ? "weight" : metric, values, id,
  }
}

function guidelineLink(href, title) {
  const link = document.createElement("a")
  link.href = href
  link.textContent = title
  if (href.startsWith("https://")) {
    link.target = "_blank"
    link.rel = "noreferrer"
  }
  return link
}

function trendReference(metric, includeBmi = true) {
  const band = lastStatus.reference_age_band
  const adult = band === "adult"
  const older = band === "older_adult"
  if (metric === "weight") {
    if (!lastStatus.body || band === "under_18") return null
    const bmi = lastStatus.body.bmi
    const baseline = includeBmi && Number.isFinite(bmi) ? "Latest BMI " + number.format(bmi) + " · " : ""
    return {
      text: baseline + (adult
        ? "General adult BMI reference 18.5–24.9. Age, body composition and ethnicity can affect interpretation."
        : "BMI interpretation can vary with age, body composition and ethnicity."),
      href: bmiGuidelines,
      source: "Healthdirect BMI guidance",
      needsAge: !band,
    }
  }
  if (!["sleep_hours", "steps", "exercise_minutes"].includes(metric) || band === "under_18") return null
  if (!adult && !older) {
    if (!lastStatus.daily) return null
    return metric === "sleep_hours"
      ? {
          text: "General sleep guidance is 7–9 hours for ages 18–64 and 7–8 hours for ages 65 and up.",
          href: australianGuidelines,
          source: "Australian movement guidelines",
          needsAge: true,
        }
      : { needsAge: true }
  }
  const age = adult ? "ages 18–64" : "ages 65 and up"
  if (metric === "sleep_hours") {
    const high = adult ? 9 : 8
    return {
      low: 7, high,
      text: "Sleep reference for " + age + " · 7–" + high + " hours per night.",
      href: guidelinesByAge[band], source: "Australian sleep guidance",
    }
  }
  if (metric === "steps") {
    return {
      low: 7000,
      text: "Activity reference for " + age + " · Aim for 7,000 or more steps a day if you can walk and track steps.",
      href: stepGuidelines, source: "Australian step guidance",
    }
  }
  return {
    text: "Activity guidance for " + age + " · At least 30 minutes of moderate or vigorous activity on most days. Apple Exercise Time uses the device’s own criteria.",
    href: guidelinesByAge[band], source: "Australian activity guidance",
  }
}

function referenceNote(reference) {
  const block = document.createElement("div")
  block.className = "trend-reference"
  if (reference.text) {
    const note = document.createElement("p")
    note.textContent = reference.text
    note.append(" ", guidelineLink(reference.href, reference.source))
    block.append(note)
  }
  if (reference.needsAge) {
    const note = document.createElement("p")
    note.append("Set your date of birth in ", guidelineLink("/profile", "Profile"), " to see age-based guidance.")
    block.append(note)
  }
  return block
}

function svgElement(tag, attributes) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag)
  for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value)
  return element
}

// Cubic segments through points in x order, with Fritsch–Carlson tangents. Each segment stays
// between the two readings it joins, so the smoothing never draws a peak or dip that was not
// recorded. Returns [c1x, c1y, c2x, c2y, x, y] for each segment after the first point.
function monotoneSegments(points) {
  const count = points.length
  if (count < 2) return []
  const gaps = [], slopes = []
  for (let index = 0; index < count - 1; index++) {
    gaps[index] = points[index + 1].x - points[index].x
    slopes[index] = gaps[index] ? (points[index + 1].y - points[index].y) / gaps[index] : 0
  }
  const tangents = [slopes[0]]
  for (let index = 1; index < count - 1; index++) {
    tangents[index] = slopes[index - 1] * slopes[index] <= 0 ? 0 : (slopes[index - 1] + slopes[index]) / 2
  }
  tangents[count - 1] = slopes[count - 2]
  for (let index = 0; index < count - 1; index++) {
    if (slopes[index] === 0) {
      tangents[index] = tangents[index + 1] = 0
      continue
    }
    const before = tangents[index] / slopes[index]
    const after = tangents[index + 1] / slopes[index]
    const size = before * before + after * after
    if (size > 9) {
      const scale = 3 / Math.sqrt(size)
      tangents[index] = scale * before * slopes[index]
      tangents[index + 1] = scale * after * slopes[index]
    }
  }
  return points.slice(1).map((point, index) => {
    const start = points[index]
    const third = gaps[index] / 3
    return [
      start.x + third, start.y + tangents[index] * third,
      point.x - third, point.y - tangents[index + 1] * third,
      point.x, point.y,
    ]
  })
}

const svgNumber = (value) => String(Math.round(value * 100) / 100)

function curvePath(points) {
  return "M" + svgNumber(points[0].x) + " " + svgNumber(points[0].y) +
    monotoneSegments(points).map((segment) => "C" + segment.map(svgNumber).join(" ")).join("")
}

// Breaks a series into runs of neighbouring readings. A missing day ends a run, so the line has
// a gap there instead of dropping to zero.
function seriesRuns(points) {
  const runs = []
  let run = []
  for (const point of points) {
    if (point) run.push(point)
    else if (run.length) {
      runs.push(run)
      run = []
    }
  }
  if (run.length) runs.push(run)
  return runs
}

let gradientCount = 0

// A soft fill under each run of the line, fading to the bottom of the plot.
function areaFill(svg, runs, bottom) {
  const id = "trend-fill-" + ++gradientCount
  const gradient = svgElement("linearGradient", { id, x1: 0, y1: 0, x2: 0, y2: 1 })
  gradient.append(
    svgElement("stop", { class: "trend-fill-top", offset: 0 }),
    svgElement("stop", { class: "trend-fill-bottom", offset: 1 }),
  )
  const definitions = svgElement("defs", {})
  definitions.append(gradient)
  svg.append(definitions)
  for (const run of runs.filter((items) => items.length > 1)) {
    svg.append(svgElement("path", {
      class: "trend-line-area", fill: `url(#${id})`,
      d: curvePath(run) + `L${svgNumber(run.at(-1).x)} ${bottom}L${svgNumber(run[0].x)} ${bottom}Z`,
    }))
  }
}

// A small chart for a card: the line, its fill and a dot on the latest reading.
function sparklineGraphic(values) {
  const finite = values.filter(Number.isFinite)
  if (finite.length < 2) return null
  const width = 120, height = 36, pad = 4
  const low = Math.min(...finite), high = Math.max(...finite)
  const points = values.map((value, index) => Number.isFinite(value) ? {
    x: pad + (width - 2 * pad) * index / Math.max(values.length - 1, 1),
    y: high === low ? height / 2 : pad + (height - 2 * pad) * (high - value) / (high - low),
  } : null)
  const svg = svgElement("svg", {
    class: "category-sparkline", viewBox: `0 0 ${width} ${height}`,
    preserveAspectRatio: "none", "aria-hidden": "true", focusable: "false",
  })
  const runs = seriesRuns(points)
  areaFill(svg, runs, height)
  for (const run of runs) {
    if (run.length > 1) svg.append(svgElement("path", { class: "trend-line-series", d: curvePath(run) }))
  }
  const last = points.findLast(Boolean)
  svg.append(svgElement("line", {
    class: "trend-line-point", x1: last.x, x2: last.x, y1: last.y, y2: last.y,
  }))
  return svg
}

function trendGraphic(points, low, high, reference) {
  const width = 700, height = 124, pad = 9
  const y = (value) => height - pad - (value - low) / (high - low) * (height - 2 * pad)
  const svg = svgElement("svg", {
    class: "trend-line-graphic", viewBox: `0 0 ${width} ${height}`,
    preserveAspectRatio: "none", "aria-hidden": "true", focusable: "false",
  })
  const horizontal = (value, style) => svgElement("line", {
    class: style, x1: 0, x2: width, y1: y(value), y2: y(value),
  })
  for (const fraction of [0, .25, .5, .75, 1]) {
    svg.append(horizontal(low + (high - low) * fraction, "trend-line-grid"))
  }
  if (Number.isFinite(reference?.low)) {
    if (Number.isFinite(reference.high)) {
      svg.prepend(svgElement("rect", {
        class: "trend-line-reference-band", x: 0, y: y(reference.high),
        width, height: y(reference.low) - y(reference.high),
      }))
      svg.append(horizontal(reference.high, "trend-line-reference-mark"))
    }
    svg.append(horizontal(reference.low, "trend-line-reference-mark"))
  }

  const coordinates = points.map((point, index) => point.comparable
    ? { x: width * (index + .5) / points.length, y: y(point.value) }
    : null)
  const runs = seriesRuns(coordinates)
  areaFill(svg, runs, y(low))
  for (const run of runs) {
    if (run.length > 1) svg.append(svgElement("path", { class: "trend-line-series", d: curvePath(run) }))
  }
  const latest = coordinates.findLast(Boolean)
  for (const point of coordinates.filter(Boolean)) {
    svg.append(svgElement("line", {
      class: "trend-line-point" + (point === latest ? " is-latest" : ""),
      x1: point.x, x2: point.x, y1: point.y, y2: point.y,
    }))
  }
  return svg
}

// Sleep belongs to the day a night ends on, so its charts are labelled by night.
function createLineChart(label, values, reference, period = "day") {
  const last = values.findLast((point) => Number.isFinite(point.value))
  if (!last) return null
  const points = values.map((point) => ({
    ...point, comparable: Number.isFinite(point.value) && point.unit === last.unit,
  }))
  const plotted = points.filter((point) => point.comparable).map((point) => point.value)
  if (Number.isFinite(reference?.low)) plotted.push(reference.low)
  if (Number.isFinite(reference?.high)) plotted.push(reference.high)
  const min = Math.min(...plotted), max = Math.max(...plotted)
  const padding = (max - min || Math.max(Math.abs(min) * .1, 1)) * .16
  const low = min < 0 ? min - padding : Math.max(0, min - padding)
  const high = max + padding
  const chart = document.createElement("div")
  chart.className = "trend-line-chart"
  const plot = document.createElement("ol")
  plot.className = "trend-line-values"
  plot.style.setProperty("--trend-days", points.length)
  plot.setAttribute("aria-label", label + " by " + period + (last.unit ? " in " + last.unit : ""))
  for (const point of points) {
    const date = new Date(point.day + "T00:00:00Z")
    const cell = document.createElement("li")
    const exactValue = point.comparable
      ? [number.format(point.value), point.unit].filter(Boolean).join(" ") : "No comparable reading"
    cell.title = weeklyDate.format(date) + " · " + exactValue
    const value = document.createElement("strong")
    value.textContent = point.comparable ? (Math.abs(point.value) >= 1000
      ? weeklyNumber.format(point.value) : number.format(point.value)) : "—"
    value.setAttribute("aria-hidden", "true")
    const accessibleValue = document.createElement("span")
    accessibleValue.className = "weekly-hidden-label"
    accessibleValue.textContent = exactValue
    const day = document.createElement("time")
    day.dateTime = point.day
    day.textContent = weeklyLabel.format(date)
    cell.append(value, accessibleValue, day)
    plot.append(cell)
  }
  chart.append(trendGraphic(points, low, high, reference), plot)
  return chart
}

function createFavoriteTrend({ label, metric, values, id }) {
  const card = document.createElement("article")
  card.className = "favorite-trend-card"
  // Daily totals take their goal ring colour; the other favourites are heart readings or workouts.
  if (metric) card.dataset.metric = metric
  else card.dataset.category = id === "workouts" ? "activity" : "heart"
  const title = document.createElement("h3")
  title.textContent = label
  const reference = trendReference(metric)
  const chart = createLineChart(label, values, reference, metric === "sleep_hours" ? "night" : "day")
  card.append(title)
  if (chart) card.append(chart)
  else {
    const empty = document.createElement("p")
    empty.className = "note"
    empty.textContent = "No readings in this period."
    card.append(empty)
  }
  if (reference) card.append(referenceNote(reference))
  return card
}

function regionReading(measurement, status) {
  if (measurement.vitals) return vitals?.regionReading(measurement.vitals) ?? { value: null }
  if (measurement.body) {
    const body = status.body ?? {}
    const value = body[measurement.body]
    const time = body[measurement.time]
    return {
      value: Number.isFinite(value) ? value * (measurement.scale ?? 1) : null,
      unit: measurement.unit,
      detail: measurement.detail ?? formatDate(time, dateOnly),
    }
  }
  const daily = shownDaily ?? {}
  if (measurement.daily && Number.isFinite(daily[measurement.daily])) {
    const day = daily.day ? formatDate(daily.day + "T00:00:00", dateOnly) : ""
    const period = measurement.daily === "sleep_hours"
      ? "Night ending "
      : daily.day === localDay(Date.now()) ? "Today so far · " : "Daily total · "
    return { value: daily[measurement.daily], unit: measurement.unit, detail: day && period + day }
  }
  if (measurement.section && status.sections?.[measurement.section] > 0) {
    return { value: status.sections[measurement.section], detail: "Available in imported data downloads" }
  }
  for (const metric of measurement.metrics ?? []) {
    const record = status.latest?.[metric]
    if (Number.isFinite(record?.value)) {
      return {
        value: record.value,
        unit: record.unit,
        detail: [measurement.daily && "Latest sample", formatDate(record.start, dateOnly), record.source].filter(Boolean).join(" · "),
      }
    }
  }
  return { value: null }
}

function createRegionRow(measurement, status) {
  // A vitals reading arrives as text (a blood-pressure pair) with its own missing wording.
  const { value, unit, detail, text, missing } = regionReading(measurement, status)
  const row = document.createElement("li")
  const label = document.createElement("div")
  const title = document.createElement("span")
  const result = document.createElement("span")
  row.className = "region-reading"
  title.className = "reading-title"
  title.textContent = measurement.label
  label.append(title)
  if (Number.isFinite(value) || text) {
    result.className = "reading-value"
    result.textContent = text ?? number.format(value)
    if (unit) {
      const units = document.createElement("small")
      units.textContent = " " + unit
      result.append(units)
    }
    if (detail) {
      const context = document.createElement("span")
      context.className = "reading-detail"
      context.textContent = detail
      label.append(context)
    }
  } else {
    result.className = "reading-missing"
    result.textContent = missing ?? (status.body ? "No reading" : "Checking readings")
  }
  row.append(label, result)
  return row
}

// Vitals rows are left out until the vitals routes have answered.
function regionMeasurements(region) {
  return regions[region].measurements.filter((item) => !item.vitals || vitals?.available)
}

function renderRegion() {
  const group = regions[activeRegion]
  setText(byId("region-title"), group.title)
  setText(byId("region-description"), group.description)
  byId("region-readings").replaceChildren(...regionMeasurements(activeRegion).map((item) => createRegionRow(item, lastStatus)))
  const bmiReference = activeRegion === "torso" ? trendReference("weight", false) : null
  byId("body-bmi-reference").replaceChildren(...(bmiReference ? [referenceNote(bmiReference)] : []))
  byId("region-profile").hidden = activeRegion !== "torso"
  byId("region-sync").hidden = activeRegion === "torso"
  const coverage = (region) => regionMeasurements(region).filter((item) => {
    const reading = regionReading(item, lastStatus)
    return Number.isFinite(reading.value) || Boolean(reading.text)
  }).length
  const count = byId("region-count")
  count.hidden = !lastStatus.body
  count.textContent = coverage(activeRegion) + " of " + regionMeasurements(activeRegion).length + " recorded"
  const statuses = {}
  for (const button of regionButtons) {
    const region = button.dataset.region
    const recorded = coverage(region)
    const total = regionMeasurements(region).length
    button.setAttribute("aria-pressed", String(region === activeRegion))
    statuses[region] = !recorded ? "missing" : recorded === total ? "recorded" : "partial"
    button.dataset.coverage = statuses[region]
    // The marker dot shows coverage by colour alone, so the name carries it too.
    if (lastStatus.body) {
      button.setAttribute("aria-label", button.textContent.trim() + ", " + recorded + " of " + total + " readings recorded")
    } else {
      button.removeAttribute("aria-label")
    }
  }
  bodyExplorer?.setCoverage?.(statuses)
}

function initializeBody() {
  const stage = byId("body-stage")
  function setPreviewMode(mode) {
    const unavailable = mode === "unavailable"
    stage.dataset.bodyRender = mode
    byId("body-placeholder").hidden = !unavailable
    byId("stage-controls").hidden = unavailable
    byId("body-drag-help").hidden = unavailable
  }
  for (const button of regionButtons) {
    button.addEventListener("click", () => {
      activeRegion = button.dataset.region
      bodyExplorer?.setRegion(activeRegion)
      renderRegion()
    })
  }
  // The explorer can swap its canvas for a fresh one, so listen where the event bubbles to.
  stage.addEventListener("bodyexplorer:render", (event) => {
    const { anchors, renderedIn } = event.detail ?? {}
    if (renderedIn) setPreviewMode(renderedIn)
    for (const button of regionButtons) {
      const point = anchors?.[button.dataset.region]
      if (Number.isFinite(point?.y)) button.style.setProperty("--point-y", point.y + "%")
    }
  })
  try {
    bodyExplorer = window.createBodyExplorer?.(byId("body-reference"))
    if (bodyExplorer) bodyExplorer.setRegion(activeRegion)
    else setPreviewMode("unavailable")
  } catch {
    bodyExplorer = null
    setPreviewMode("unavailable")
  }
  byId("body-turn-left").addEventListener("click", () => bodyExplorer?.rotate(-30))
  byId("body-turn-right").addEventListener("click", () => bodyExplorer?.rotate(30))
  byId("body-reset").addEventListener("click", () => bodyExplorer?.reset())
  byId("region-sync").addEventListener("click", () => { byId("setup").open = true })
  renderRegion()
}

function formatDate(start, formatter = dateTime) {
  const date = new Date(start)
  return typeof start === "string" && Number.isFinite(date.getTime()) ? formatter.format(date) : ""
}

function titleFromKey(key) {
  const words = key.replace(/_/g, " ").replace(/([a-z])([A-Z])/g, "$1 $2")
  return words.charAt(0).toUpperCase() + words.slice(1)
}

function renderValue(id, value, unit, { note = "", empty = "No readings" } = {}) {
  const card = byId(id)
  const display = card.querySelector("strong")
  const hasValue = Number.isFinite(value)
  display.textContent = hasValue ? number.format(value) : "—"
  display.dataset.empty = String(!hasValue)
  card.querySelector("small").textContent = hasValue ? unit : ""
  card.querySelector("span").textContent = hasValue ? note : empty
}

function updateDateBounds() {
  const dateInput = byId("activity-date")
  const today = localDay(Date.now())
  if (dateInput.max !== today) dateInput.max = today
}

// Shows the day on screen. A focused field is left alone so a date being typed is not replaced.
function syncDateControls(force = false) {
  const dateInput = byId("activity-date")
  const day = selectedDay || shownDaily?.day || ""
  if (day && dateInput.value !== day && (force || document.activeElement !== dateInput)) dateInput.value = day
  byId("activity-today").disabled = !shownDaily?.day || selectedDay === localDay(Date.now())
}

function renderDaily(daily) {
  byId("activity-date").disabled = !daily?.day
  updateDateBounds()
  syncDateControls()
  const today = daily?.day === localDay(Date.now())
  const options = { note: today ? "Today so far" : "", empty: today ? "No total yet today" : "No daily total" }
  for (const [key, unit] of Object.entries(dailyUnits)) {
    if (key !== "sleep_hours") renderValue("daily-" + key, daily?.[key], unit, options)
  }
  renderValue("daily-distance", daily?.distance_km, "km", options)
}

function drawWeightTrend() {
  if (weightHistory.length < 2) return
  const canvas = byId("weight-chart")
  const { width, height } = canvas.getBoundingClientRect()
  if (!width || !height) return
  const dpr = window.devicePixelRatio || 1
  canvas.width = Math.round(width * dpr)
  canvas.height = Math.round(height * dpr)
  const context = canvas.getContext("2d")
  if (!context) return
  context.scale(dpr, dpr)
  const start = weightHistory[0]
  const finish = weightHistory.at(-1)
  const weights = weightHistory.map((point) => point.weight_kg)
  const low = Math.min(...weights)
  const high = Math.max(...weights)
  const timeSpan = finish.timestamp - start.timestamp
  const pad = 5
  const points = weightHistory.map((point, index) => ({
    x: pad + (width - 2 * pad) * (timeSpan ? (point.timestamp - start.timestamp) / timeSpan : index / (weights.length - 1)),
    y: pad + (height - 2 * pad) * (high === low ? .5 : (high - point.weight_kg) / (high - low)),
  }))

  context.clearRect(0, 0, width, height)
  drawCanvasSeries(context, [points], getComputedStyle(canvas).color, height, 2.5, 3)
}

// Colour with an alpha channel, from a computed "rgb(r, g, b)" value.
function withAlpha(color, alpha) {
  const channels = color.match(/[0-9.]+/g)
  return channels?.length >= 3 ? `rgba(${channels[0]}, ${channels[1]}, ${channels[2]}, ${alpha})` : color
}

// Draws runs of points as smooth lines with a fading fill and a dot on each reading.
function drawCanvasSeries(context, runs, color, bottom, lineWidth, radius) {
  const trace = (run) => {
    context.moveTo(run[0].x, run[0].y)
    for (const segment of monotoneSegments(run)) context.bezierCurveTo(...segment)
  }
  const top = Math.min(...runs.flat().map((point) => point.y))
  const fill = context.createLinearGradient(0, top, 0, bottom)
  fill.addColorStop(0, withAlpha(color, .24))
  fill.addColorStop(1, withAlpha(color, 0))
  context.fillStyle = fill
  for (const run of runs.filter((items) => items.length > 1)) {
    context.beginPath()
    trace(run)
    context.lineTo(run.at(-1).x, bottom)
    context.lineTo(run[0].x, bottom)
    context.closePath()
    context.fill()
  }
  context.strokeStyle = color
  context.lineWidth = lineWidth
  context.lineJoin = "round"
  context.lineCap = "round"
  for (const run of runs.filter((items) => items.length > 1)) {
    context.beginPath()
    trace(run)
    context.stroke()
  }
  context.fillStyle = color
  for (const point of runs.flat()) {
    context.beginPath()
    context.arc(point.x, point.y, radius, 0, 2 * Math.PI)
    context.fill()
  }
}

function renderBody(body) {
  weightHistory = (body?.history ?? [])
    .map((point) => ({ ...point, timestamp: Date.parse(point.start) }))
    .filter((point) => Number.isFinite(point.weight_kg) && Number.isFinite(point.timestamp))
    .sort((a, b) => a.timestamp - b.timestamp)
  const trend = byId("weight-trend")
  trend.hidden = false
  const enoughReadings = weightHistory.length >= 2
  byId("weight-chart").hidden = !enoughReadings
  trend.querySelector(".trend-axis").hidden = !enoughReadings
  if (!enoughReadings) {
    byId("weight-trend-description").textContent = "Two recorded weights are needed to show a trend."
    return
  }
  const first = weightHistory[0]
  const last = weightHistory.at(-1)
  byId("weight-start").textContent = formatDate(first.start, dateOnly)
  byId("weight-end").textContent = formatDate(last.start, dateOnly)
  byId("weight-trend-description").textContent = number.format(weightHistory.length) +
    " weight readings, from " + number.format(first.weight_kg) +
    " kg to " + number.format(last.weight_kg) + " kg"
  drawWeightTrend()
}

function latestSummaryReading(latest, keys) {
  return keys.map((key) => latest?.[key])
    .map((record) => typeof record === "number" ? { value: record } : record)
    .filter((record) => Number.isFinite(record?.value))
    .sort((first, second) => (Date.parse(second.start) || 0) - (Date.parse(first.start) || 0))[0]
}

function renderSummaryReading(id, { value, unit, start, detail, empty = "No reading" } = {}) {
  const card = byId(id)
  if (!card) return
  const hasValue = Number.isFinite(value)
  card.dataset.empty = String(!hasValue)
  card.querySelector("[data-value]").textContent = hasValue ? number.format(value) : "—"
  card.querySelector("[data-unit]").textContent = hasValue ? unit ?? "" : ""
  card.querySelector("[data-meta]").textContent = hasValue ? detail ?? formatDate(start, dateOnly) : empty
}

function drawSummarySparkline(canvas) {
  const points = summarySparklines.get(canvas)
  if (!points) return
  const { width, height } = canvas.getBoundingClientRect()
  if (width < 10 || height < 10) return
  const dpr = window.devicePixelRatio || 1
  const canvasWidth = Math.round(width * dpr)
  const canvasHeight = Math.round(height * dpr)
  if (canvas.width !== canvasWidth) canvas.width = canvasWidth
  if (canvas.height !== canvasHeight) canvas.height = canvasHeight
  const context = canvas.getContext("2d")
  if (!context) return
  context.setTransform(dpr, 0, 0, dpr, 0, 0)
  context.clearRect(0, 0, width, height)
  const values = points.map((point) => point.value).filter(Number.isFinite)
  const low = Math.min(...values)
  const high = Math.max(...values)
  const first = points[0].time
  const span = points.at(-1).time - first
  const pad = 5
  const coordinates = points.map(({ time, value }, index) => Number.isFinite(value) ? {
    x: pad + (width - 2 * pad) * (span > 0 ? (time - first) / span : index / (points.length - 1)),
    y: pad + (height - 2 * pad) * (high === low ? .5 : (high - value) / (high - low)),
  } : null)
  drawCanvasSeries(context, seriesRuns(coordinates), getComputedStyle(canvas).color, height, 2, 2)
}

// Canvas charts take their colours from CSS when drawn, so a theme change redraws them.
document.addEventListener("healththemechange", () => {
  for (const canvas of summarySparklines.keys()) drawSummarySparkline(canvas)
  drawWeightTrend()
})

function renderSummarySparkline(id, points) {
  const canvas = byId(id)?.querySelector("canvas")
  if (!canvas) return
  canvas.hidden = points.filter((point) => Number.isFinite(point.value)).length < 2
  if (canvas.hidden) {
    summarySparklines.delete(canvas)
    return
  }
  summarySparklines.set(canvas, points)
  drawSummarySparkline(canvas)
}

function renderSummary(status, daily, empty) {
  const days = trendDays(status)
  for (const [id, keys] of Object.entries(summaryMetrics)) {
    renderSummaryReading(id, { ...latestSummaryReading(status.latest, keys), empty })
    // Cards without a sparkline canvas skip this. Days in another unit are left out.
    const byDay = days.map((day) => latestSummaryReading(status.metric_trend?.[day.day], keys))
    const unit = byDay.findLast(Boolean)?.unit
    renderSummarySparkline(id, byDay.map((reading, index) => ({
      time: index,
      value: reading && reading.unit === unit ? reading.value : null,
    })))
  }
  renderSummaryReading("summary-sleep", {
    value: daily?.sleep_hours,
    unit: "hr",
    detail: daily?.day && "Night ending " + formatDate(daily.day + "T00:00:00", dateOnly),
    empty: empty ?? "No sleep recorded",
  })
  renderSummaryReading("summary-weight", {
    value: status.body?.weight_kg,
    unit: "kg",
    start: status.body?.weight_at,
    empty,
  })
  const count = status.sections?.ecg
  renderSummaryReading("cardio-ecg", {
    value: count > 0 ? count : null,
    unit: count === 1 ? "recording" : "recordings",
    detail: "Download in Data sources",
    empty: empty ?? "No recordings",
  })

  renderSummarySparkline("summary-sleep", days.slice(-7).map((day, index) => ({
    time: index,
    value: day.sleep_hours,
  })))
  renderSummarySparkline("summary-weight", weightHistory.slice(-7).map((point) => ({
    time: point.timestamp,
    value: point.weight_kg,
  })))
}

// Category cards on Overview: one headline reading per health category, with a seven-day line
// where there is one. A missing reading shows a dash and says so; it is never drawn as zero.
const categoryCards = [
  { key: "activity", title: "Activity", href: "/#training", label: "Steps" },
  { key: "heart", title: "Heart", href: "/#cardiovascular", label: "Resting heart rate" },
  { key: "sleep", title: "Sleep", href: "/#sleep", label: "Sleep duration" },
  { key: "body", title: "Body", href: "/#body-composition", label: "Weight" },
  { key: "labs", title: "Blood panels", href: "/panels", label: "Latest lab results" },
  { key: "records", title: "Medical records", href: "/records", label: "Saved documents" },
]
const categoryIcons = { activity: "activity", heart: "heart", sleep: "sleep", body: "body", labs: "labs", records: "records" }
const categoryNodes = new Map()

function createCategoryCards() {
  const mount = byId("category-cards")
  if (!mount) return
  const icon = (name) => window.HealthTheme?.icon?.(name) ?? null
  for (const entry of categoryCards) {
    const card = document.createElement("article")
    card.className = "category-card"
    card.dataset.category = entry.key
    card.dataset.empty = "true"
    const head = document.createElement("div")
    head.className = "category-head"
    const glyph = icon(categoryIcons[entry.key])
    if (glyph) {
      const chip = document.createElement("span")
      chip.className = "health-icon-chip"
      chip.setAttribute("aria-hidden", "true")
      chip.append(glyph)
      head.append(chip)
    }
    const title = document.createElement("h3")
    title.className = "category-title"
    const link = document.createElement("a")
    link.href = entry.href
    link.textContent = entry.title
    title.append(link)
    head.append(title)
    const arrow = icon("chevron")
    if (arrow) {
      const chevron = document.createElement("span")
      chevron.className = "category-chevron"
      chevron.setAttribute("aria-hidden", "true")
      chevron.append(arrow)
      head.append(chevron)
    }
    const label = document.createElement("p")
    label.className = "category-label"
    label.textContent = entry.label
    const body = document.createElement("div")
    body.className = "category-body"
    const reading = document.createElement("p")
    reading.className = "category-reading"
    const value = document.createElement("strong")
    value.dataset.value = ""
    value.textContent = "—"
    const unit = document.createElement("span")
    unit.dataset.unit = ""
    reading.append(value, unit)
    const chart = document.createElement("div")
    chart.className = "category-chart"
    chart.hidden = true
    body.append(reading, chart)
    const meta = document.createElement("p")
    meta.className = "category-meta"
    meta.textContent = "Loading…"
    card.append(head, label, body, meta)
    mount.append(card)
    categoryNodes.set(entry.key, { card, value, unit, meta, chart })
  }
}

function setCategory(key, { value, unit = "", meta, series = [] }) {
  const nodes = categoryNodes.get(key)
  if (!nodes) return
  const hasValue = Number.isFinite(value)
  nodes.card.dataset.empty = String(!hasValue)
  setText(nodes.value, hasValue ? number.format(value) : "—")
  setText(nodes.unit, hasValue ? unit ?? "" : "")
  setText(nodes.meta, meta)
  const graphic = sparklineGraphic(series)
  nodes.chart.replaceChildren(...(graphic ? [graphic] : []))
  nodes.chart.hidden = !graphic
}

function renderCategoryCards(status, daily, empty) {
  const days = trendDays(status)
  const dayText = daily?.day ? formatDate(daily.day + "T00:00:00Z", weeklyDate) : ""
  const today = daily?.day === localDay(Date.now())
  const steps = daily?.steps
  setCategory("activity", {
    value: steps,
    unit: steps === 1 ? "step" : "steps",
    meta: Number.isFinite(steps)
      ? (today ? "Today so far · " : "Daily total · ") + dayText
      : empty ?? (dayText ? "No step total for " + dayText : "No daily total"),
    series: days.map((day) => day.steps),
  })

  const heartKeys = summaryMetrics["summary-resting-heart-rate"]
  const heart = latestSummaryReading(status.latest, heartKeys)
  const heartDays = days.map((day) => latestSummaryReading(status.metric_trend?.[day.day], heartKeys))
  const heartUnit = heartDays.findLast(Boolean)?.unit
  const heartDate = formatDate(heart?.start, dateOnly)
  setCategory("heart", {
    value: heart?.value,
    unit: heart?.unit,
    meta: heart ? (heartDate ? "Updated " + heartDate : "Latest reading") : empty ?? "No reading yet",
    series: heartDays.map((reading) => reading && reading.unit === heartUnit ? reading.value : null),
  })

  setCategory("sleep", {
    value: daily?.sleep_hours,
    unit: "hr",
    meta: Number.isFinite(daily?.sleep_hours)
      ? "Night ending " + dayText
      : empty ?? "No sleep recorded",
    series: days.map((day) => day.sleep_hours),
  })

  const weightDate = formatDate(status.body?.weight_at, dateOnly)
  setCategory("body", {
    value: status.body?.weight_kg,
    unit: "kg",
    meta: Number.isFinite(status.body?.weight_kg)
      ? (weightDate ? "Updated " + weightDate : "Latest reading")
      : empty ?? "No weight recorded",
    series: weightHistory.slice(-7).map((point) => point.weight_kg),
  })
}

// Lab results and documents come from Medical records. Counts are not readings, so an empty
// record shows a dash and a note rather than a large zero.
function renderClinicalCards(data) {
  const results = Array.isArray(data?.results) ? data.results : []
  const documents = Array.isArray(data?.documents) ? data.documents : []
  const latestDate = results.find((record) => typeof record?.date === "string" && record.date)?.date
  const latestCount = latestDate ? results.filter((record) => record?.date === latestDate).length : results.length
  setCategory("labs", {
    value: latestCount || null,
    unit: latestCount === 1 ? "result" : "results",
    meta: !latestCount
      ? "No saved results"
      : latestDate ? "Dated " + formatDate(latestDate + "T00:00:00Z", weeklyDate) : "No result dates",
  })
  const datedDocument = documents.find((entry) => typeof entry?.date === "string" && entry.date)
  setCategory("records", {
    value: documents.length || null,
    unit: documents.length === 1 ? "document" : "documents",
    meta: !documents.length
      ? "No documents saved"
      : datedDocument
        ? "Latest dated " + formatDate(datedDocument.date + "T00:00:00Z", weeklyDate)
        : "No document dates",
  })
}

// One row per test. A mapped exam is identified by its key; an unmapped printed name also keeps
// its mapping marker and printed section, so an unplaced urine "Glucose" never hides a blood one.
function labResultKey(record) {
  if (typeof record.exam_key === "string" && record.exam_key) return JSON.stringify(["exam", record.exam_key])
  const name = typeof record.name === "string"
    ? record.name.trim().normalize("NFKC").toLowerCase().replace(/\s+/g, " ")
    : ""
  if (!name) return ""
  const label = (value) => typeof value === "string" ? value.trim().normalize("NFKC").toLowerCase().replace(/\s+/g, " ") : ""
  return JSON.stringify(["name", name, label(record.name_mapping), label(record.printed_section)])
}

function latestLabResults(results) {
  const seen = new Set()
  const latest = []
  for (const record of results) {
    const key = labResultKey(record)
    if (!key || seen.has(key)) continue
    seen.add(key)
    latest.push(record)
    if (latest.length === 4) break
  }
  return latest
}

function numericLabRange(record) {
  if (typeof record.unit !== "string" || !record.unit.trim()) return null
  const decimal = "([+-]?(?:[0-9]+(?:\\.[0-9]+|,[0-9]{1,2})?|\\.[0-9]+))"
  const rangePattern = new RegExp("^\\s*" + decimal + "\\s*(?:[-–—]|to|a)\\s*" + decimal + "\\s*$", "i")
  const valuePattern = new RegExp("^\\s*" + decimal + "\\s*$")
  const bounds = rangePattern.exec(record.reference_range ?? "")
  const match = valuePattern.exec(record.value ?? "")
  if (!bounds || !match) return null
  const parts = [bounds[1], bounds[2], match[1]]
  if (parts.some((text) => /^[+-]?[0-9]{1,3}\.[0-9]{3}$/.test(text))) return null
  const [low, high, value] = parts.map((text) => Number(text.replace(",", ".")))
  if (![low, high, value].every(Number.isFinite) || high <= low || !Number.isFinite(high - low)) return null
  return { position: Math.min(100, Math.max(0, 100 * ((value - low) / (high - low)))), outside: value < low ? "Below" : value > high ? "Above" : "" }
}

function renderLabResult(record, documentIds) {
  const row = document.createElement("li")
  row.className = "lab-summary-row"
  const name = document.createElement("strong")
  name.className = "lab-summary-name"
  name.textContent = record.name
  const value = document.createElement("span")
  value.className = "lab-summary-value"
  value.textContent = [record.value, record.unit].filter(Boolean).join(" ")
  const meta = document.createElement("p")
  meta.className = "lab-summary-meta"
  const linkedReport = documentIds.has(record.document_id) && /^[0-9a-f]{32}$/.test(record.document_id)
  const rangeLabel = linkedReport ? "Reported range" : "Saved range"
  const date = formatDate(record.date && record.date + "T00:00:00Z", weeklyDate)
  if (date) {
    const time = document.createElement("time")
    time.dateTime = record.date
    time.textContent = date
    meta.append(time)
  }
  if (record.reference_range) meta.append((date ? " · " : "") + rangeLabel + " " + record.reference_range)
  if (linkedReport) {
    const link = document.createElement("a")
    link.href = "/v1/clinical/documents/" + record.document_id
    link.textContent = Number.isInteger(record.source_page) && record.source_page > 0
      ? "Report, page " + record.source_page
      : "Source report"
    if (meta.hasChildNodes()) meta.append(" · ")
    meta.append(link)
  }
  const numeric = numericLabRange(record)
  row.append(name, value)
  if (numeric) {
    const rail = document.createElement("span")
    rail.className = "lab-range"
    rail.setAttribute("aria-hidden", "true")
    rail.style.setProperty("--lab-marker-position", numeric.position + "%")
    const marker = document.createElement("span")
    marker.className = "lab-range-marker"
    rail.append(marker)
    row.append(rail)
    if (numeric.outside) meta.append(" · " + numeric.outside + " " + rangeLabel.toLowerCase())
  }
  if (meta.hasChildNodes()) row.append(meta)
  return row
}

async function refreshLabSummary() {
  const status = byId("lab-summary-status")
  const list = byId("lab-summary-rows")
  if (refreshingLabs || !status || !list) return
  refreshingLabs = true
  try {
    const response = await fetch("/v1/clinical/status", {
      mode: "same-origin",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(10000),
    })
    if (!response.ok) {
      await storage.report(response)
      throw new Error("Clinical summary unavailable")
    }
    storage.recovered()
    const data = await response.json()
    const documents = new Set((data.documents ?? []).map((entry) => entry.id))
    const rows = latestLabResults(data.results ?? []).map((record) => renderLabResult(record, documents))
    list.replaceChildren(...rows)
    list.hidden = rows.length === 0
    setLoadLine(status, rows.length ? "" : "Review an uploaded report or save a result in Medical records to see it here.", false)
    for (const key of ["labs", "records"]) categoryNodes.get(key)?.meta.removeAttribute("data-storage-line")
    renderClinicalCards(data)
  } catch {
    // Cards keep what they showed; only cards still loading report the failure.
    for (const key of ["labs", "records"]) {
      const nodes = categoryNodes.get(key)
      if (nodes?.meta.textContent === "Loading…") setLoadLine(nodes.meta, "Could not load. Use Refresh to try again.", true)
    }
    // Results already on screen stay; only the status line reports the failed refresh.
    setLoadLine(status, list.childElementCount
      ? "Could not refresh laboratory results. Showing the results loaded earlier."
      : "Could not load laboratory results. Use Refresh to try again.", true)
  } finally {
    refreshingLabs = false
  }
}

// Blood-pressure parts and summary sleep stages are records derived from one sample (design 4.3).
// Their raw rows carry no display state, so the catalog leaves them out: the Blood pressure card
// and the Sleep stages card show them with their states (V-2).
const vitalsCatalogKeys = new Set([
  "blood_pressure_systolic", "blood_pressure_diastolic",
  "sleep_stage_core", "sleep_stage_deep", "sleep_stage_rem", "sleep_stage_awake", "sleep_stage_asleep", "sleep_stage_in_bed",
])

function renderCatalog() {
  const filter = byId("metric-filter").value.trim().toLowerCase()
  const all = new Set([...Object.keys(sampleCounts), ...Object.keys(readings)])
  const keys = [...all].filter((key) => !vitalsCatalogKeys.has(key))
  const vitalsHidden = [...all].filter((key) => vitalsCatalogKeys.has(key))
  const matches = keys
    .map((key) => [key, Object.hasOwn(metricLabels, key) ? metricLabels[key] : titleFromKey(key)])
    .filter(([key, title]) => title.toLowerCase().includes(filter) || key.includes(filter))
    .sort((a, b) => a[1].localeCompare(b[1]))
  const rows = matches.map(([key, title]) => {
    const tr = document.createElement("tr")
    const label = document.createElement("th")
    const reading = readings[key]
    const latest = document.createElement("td")
    const count = document.createElement("td")
    label.scope = "row"
    label.textContent = title
    latest.textContent = Number.isFinite(reading?.value)
      ? [number.format(reading.value), reading.unit].filter(Boolean).join(" ")
      : "—"
    if (reading) {
      const time = document.createElement("small")
      time.textContent = formatDate(reading.start)
      latest.append(time)
    }
    count.textContent = sampleCounts[key] === undefined ? "—" : number.format(sampleCounts[key])
    tr.append(label, latest, count)
    return tr
  })
  byId("reading-rows").replaceChildren(...rows)
  byId("reading-table").hidden = rows.length === 0
  const status = rows.length ? "" : filter ? "No matching metrics."
    : vitalsHidden.length ? "" : "Readings appear here after your first upload."
  if (byId("reading-status").textContent !== status) byId("reading-status").textContent = status
  const pressure = vitalsHidden.some((key) => key.startsWith("blood_pressure_"))
  const stages = vitalsHidden.some((key) => key.startsWith("sleep_stage_"))
  setText(byId("reading-vitals-note"), [
    pressure ? "Blood pressure is listed under Cardiovascular." : "",
    stages ? "Sleep stages are listed under Sleep." : "",
  ].filter(Boolean).join(" "))
}

function renderCoverage(sections) {
  const rows = Object.entries(sections ?? {})
    .filter(([, count]) => Number.isFinite(count) && count > 0)
    .map(([key, count]) => {
      const row = document.createElement("div")
      const term = document.createElement("dt")
      const link = document.createElement("a")
      const title = Object.hasOwn(sectionLabels, key) ? sectionLabels[key] : titleFromKey(key)
      link.href = "/v1/sync/details?" + new URLSearchParams({ section: key })
      link.download = ""
      link.textContent = title
      link.setAttribute("aria-label", "Download " + title + " as JSON Lines")
      term.append(link)
      const description = document.createElement("dd")
      description.textContent = number.format(count)
      row.append(term, description)
      return row
    })
  byId("coverage-list").replaceChildren(...rows)
  byId("coverage").hidden = rows.length === 0
}

function renderLatest(status) {
  readings = status.latest ?? {}
  sampleCounts = status.counts ?? {}
  renderCatalog()
  renderCoverage(status.sections)
}

// Training workouts (TRAINING-08). The list comes page by page from /v1/training/workouts. Until
// that route exists (404) the recent workouts in the sync status are shown instead, with their
// duration only. Nothing here loads a map, a route or any image: the detail page does that.
const workoutRefPattern = /^[0-9a-f]{32}$/
const workoutPageSize = 30
const workoutDay = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short", year: "numeric" })
const workoutClock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" })
const workoutWhole = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 })
const workoutKilometres = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const workoutPlaces = { indoor: "Indoor", pool: "Pool", open_water: "Open water" }
// Activities measured by distance keep a distance slot, so a missing distance says so.
const distanceActivities = new Set([
  "running", "walking", "hiking", "cycling", "indoor_cycling", "swim_pool", "swim_open_water", "rowing",
])
const workoutState = {
  // "loading", then "api" (the training list) or "status" (the sync status fallback).
  mode: "loading",
  rows: [],
  total: null,
  cursor: null,
  unmapped: 0,
  expanded: false,
  failed: false,
  note: "",
  statusKey: "",
  shown: "",
  generation: 0,
  status: null,
}
let workoutApiMissing = false

function workoutDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return ""
  if (seconds < 60) return Math.round(seconds) + " sec"
  const minutes = Math.round(seconds / 60)
  const hours = Math.floor(minutes / 60)
  return hours ? hours + " hr " + (minutes % 60) + " min" : minutes + " min"
}

function workoutActivity(record) {
  const icons = window.HealthWorkoutIcons
  if (!icons) return "other"
  return icons.keys.includes(record.activity) ? record.activity : icons.activityFor(record.name)
}

function workoutChip(record, large = false) {
  const chip = document.createElement("span")
  chip.className = "health-icon-chip workout-chip" + (large ? " workout-chip-large" : "")
  chip.dataset.category = "activity"
  chip.setAttribute("aria-hidden", "true")
  const icons = window.HealthWorkoutIcons
  const glyph = icons ? icons.workoutIcon(workoutActivity(record)) : window.HealthTheme?.icon?.("activity")
  if (glyph) chip.append(glyph)
  return chip
}

function workoutName(record) {
  return typeof record.name === "string" && record.name.trim() ? record.name : "Unnamed workout"
}

function workoutTime(record) {
  const start = typeof record.start === "string" ? new Date(record.start) : null
  if (!start || !Number.isFinite(start.getTime())) return null
  const time = document.createElement("time")
  time.dateTime = record.start
  time.textContent = workoutDay.format(start) + " · " + workoutClock.format(start)
  return time
}

// `null` means not recorded. A recorded zero is an ordinary value ("0 m"). A unit the server
// could not convert is shown as received; a value without a unit is still a recorded value.
function workoutQuantity(item, unit) {
  if (!item || typeof item !== "object" || !Number.isFinite(item.value) || item.value < 0) return null
  if (typeof item.unit !== "string" || !item.unit.trim()) {
    // An unconverted unit's label is kept in the workout's details (design 3.1, L8).
    return { value: number.format(item.value), unit: item.converted === false ? "(unit in details)" : "(unit not stated)" }
  }
  if (item.converted === false || item.unit !== unit) return { value: number.format(item.value), unit: item.unit }
  if (unit === "m" && item.value >= 1000) return { value: workoutKilometres.format(item.value / 1000), unit: "km" }
  return { value: workoutWhole.format(item.value), unit }
}

// The values a row and the Latest workout card show. The sync status carries only the duration,
// so in that mode the other values are left out rather than shown as not recorded.
function workoutStats(record, detailed) {
  const duration = workoutDuration(record.duration_seconds)
  const stats = [{ key: "duration", label: "Duration", value: duration || null, unit: "" }]
  if (!detailed) return stats
  const quantity = (key, label, item, unit, extra = {}) => {
    const reading = workoutQuantity(item, unit)
    return { key, label, value: reading?.value ?? null, unit: reading?.unit ?? "", ...extra }
  }
  const distance = quantity("distance", "Distance", record.distance, "m")
  if (distance.value !== null || distanceActivities.has(workoutActivity(record))) stats.push(distance)
  stats.push(quantity("active_energy", "Active energy", record.active_energy, "kcal"))
  const heart = quantity("avg_heart_rate", "Average heart rate", record.avg_heart_rate, "bpm", { prefix: "Avg" })
  if (heart.value !== null) stats.push(heart)
  return stats
}

// A stored detail that could not be read (`detail: "unavailable"`): the row keeps its summary
// values, like `summary_only`, but has no link, because the detail route answers 503 for it.
const workoutUnavailableText = "Details could not be read on this PC."

function workoutUnavailable(record, detailed) {
  return detailed && record.detail === "unavailable"
}

function workoutDetailRef(record, detailed) {
  if (workoutUnavailable(record, detailed)) return ""
  return detailed && typeof record.ref === "string" && workoutRefPattern.test(record.ref) ? record.ref : ""
}

function workoutTitle(record, detailed, nameTag) {
  const title = document.createElement("span")
  const name = document.createElement(nameTag)
  name.className = "workout-name"
  name.textContent = workoutName(record)
  title.append(name)
  const place = detailed && Object.hasOwn(workoutPlaces, record.location ?? "") ? workoutPlaces[record.location] : ""
  if (place) {
    const chip = document.createElement("span")
    chip.className = "workout-place"
    chip.textContent = place
    title.append(" ", chip)
  }
  return title
}

function workoutRow(record, detailed) {
  const item = document.createElement("li")
  const ref = workoutDetailRef(record, detailed)
  // Only a well-formed detail ref becomes a link; anything else is shown without one.
  const row = document.createElement(ref ? "a" : "div")
  row.className = "workout-row"
  if (ref) {
    row.href = "/training/workouts/" + ref
    item.dataset.ref = ref
  } else {
    item.tabIndex = -1
  }
  const main = document.createElement("span")
  main.className = "workout-main"
  const title = workoutTitle(record, detailed, "strong")
  title.className = "workout-title"
  const when = document.createElement("span")
  when.className = "workout-when"
  const time = workoutTime(record)
  when.append(time ?? "Date not recorded")
  main.append(title, when)
  if (workoutUnavailable(record, detailed)) {
    const note = document.createElement("span")
    note.className = "workout-when workout-unavailable"
    note.textContent = workoutUnavailableText
    main.append(note)
  }
  const stats = document.createElement("span")
  stats.className = "workout-stats"
  for (const stat of workoutStats(record, detailed)) {
    const value = document.createElement("span")
    value.className = "workout-stat" + (stat.key === "duration" ? " duration" : "")
    if (stat.value === null) {
      value.classList.add("workout-missing")
      value.textContent = stat.label + " not recorded"
    } else {
      const label = document.createElement("span")
      label.className = "visually-hidden"
      label.textContent = stat.label + " "
      value.append(label)
      if (stat.prefix) {
        const prefix = document.createElement("span")
        prefix.className = "workout-stat-prefix"
        prefix.setAttribute("aria-hidden", "true")
        prefix.textContent = stat.prefix + " "
        value.append(prefix)
      }
      value.append([stat.value, stat.unit].filter(Boolean).join(" "))
    }
    stats.append(value)
  }
  row.append(workoutChip(record), main, stats)
  const arrow = ref && window.HealthTheme?.icon?.("chevron")
  if (arrow) {
    const chevron = document.createElement("span")
    chevron.className = "workout-chevron"
    chevron.setAttribute("aria-hidden", "true")
    chevron.append(arrow)
    row.append(chevron)
  }
  item.append(row)
  return item
}

function renderLatestWorkout(record, detailed, emptyText) {
  const status = byId("latest-workout-status")
  const body = byId("latest-workout-body")
  const hadFocus = body.contains(document.activeElement)
  setLoadLine(status, record ? "" : emptyText, !record && workoutLoadFailed())
  status.hidden = Boolean(record)
  if (!record) {
    body.replaceChildren()
    body.hidden = true
    if (hadFocus) focusHeading("latest-workout-title")
    return
  }
  const head = document.createElement("div")
  head.className = "latest-workout-head"
  const text = document.createElement("div")
  const name = workoutTitle(record, detailed, "strong")
  name.className = "latest-workout-name"
  const when = document.createElement("p")
  when.className = "latest-workout-when"
  const time = workoutTime(record)
  when.append(time ?? "Date not recorded")
  text.append(name, when)
  head.append(workoutChip(record, true), text)

  const stats = document.createElement("dl")
  stats.className = "latest-workout-stats"
  for (const stat of workoutStats(record, detailed)) {
    const group = document.createElement("div")
    group.dataset.stat = stat.key
    const term = document.createElement("dt")
    term.textContent = stat.label
    const value = document.createElement("dd")
    if (stat.value === null) {
      const dash = document.createElement("strong")
      dash.className = "workout-missing"
      dash.setAttribute("aria-hidden", "true")
      dash.textContent = "—"
      const missing = document.createElement("span")
      missing.className = "workout-missing"
      missing.textContent = "Not recorded"
      value.append(dash, missing)
    } else {
      const strong = document.createElement("strong")
      strong.textContent = stat.value
      value.append(strong)
      if (stat.unit) {
        const unit = document.createElement("small")
        unit.textContent = stat.unit
        value.append(unit)
      }
    }
    group.append(term, value)
    stats.append(group)
  }
  const parts = [head, stats]
  if (workoutUnavailable(record, detailed)) {
    const note = document.createElement("p")
    note.className = "latest-workout-when workout-unavailable"
    note.textContent = workoutUnavailableText
    parts.push(note)
  }
  const ref = workoutDetailRef(record, detailed)
  if (ref) {
    const link = document.createElement("a")
    link.className = "latest-workout-link"
    link.href = "/training/workouts/" + ref
    link.append("Workout details")
    const context = document.createElement("span")
    context.className = "visually-hidden"
    context.textContent = " for " + workoutName(record) + (time ? ", " + time.textContent : "")
    link.append(context)
    const arrow = window.HealthTheme?.icon?.("chevron")
    if (arrow) link.append(arrow)
    parts.push(link)
  }
  body.replaceChildren(...parts)
  body.hidden = false
  if (hadFocus) {
    const link = body.querySelector(".latest-workout-link")
    if (link) link.focus()
    else focusHeading("latest-workout-title")
  }
}

// A heading takes focus only when the control that had it was removed.
function focusHeading(id) {
  const heading = byId(id)
  if (!heading.hasAttribute("tabindex")) heading.tabIndex = -1
  heading.focus({ preventScroll: true })
}

function workoutCountText() {
  const count = workoutState.mode === "api"
    ? workoutState.total
    : workoutState.status?.workouts?.apple
  return Number.isInteger(count) && count > 0 ? number.format(count) + (count === 1 ? " workout" : " workouts") : ""
}

function workoutEmptyText() {
  const { mode, failed, status } = workoutState
  if (mode === "loading") return failed ? "Could not load workouts. Use Refresh to try again." : "Loading…"
  const count = status?.workouts?.apple
  return mode === "status" && Number.isInteger(count) && count > 0
    ? "Recent workout details are unavailable."
    : "Workouts will appear here after the first workout upload."
}

// True while the empty text says the workouts could not be loaded.
function workoutLoadFailed() {
  return workoutState.mode === "loading" && workoutState.failed
}

function workoutPagingText() {
  const { mode, rows, total, cursor, expanded } = workoutState
  if (workoutState.note) return workoutState.note
  if (mode !== "api" || !rows.length) return ""
  if (cursor) return Number.isInteger(total) && total >= rows.length
    ? "Showing " + number.format(rows.length) + " of " + number.format(total) + " workouts."
    : "Showing " + number.format(rows.length) + " workouts."
  return expanded ? "Showing all " + number.format(rows.length) + " workouts." : ""
}

// Count, empty text, Show more and the paging line follow the rows on screen.
function updateWorkoutChrome() {
  const { mode, rows } = workoutState
  const list = byId("workouts")
  list.hidden = rows.length === 0
  const empty = byId("workout-empty")
  empty.hidden = rows.length > 0
  setLoadLine(empty, workoutEmptyText(), workoutLoadFailed())
  const count = byId("workout-count")
  const countText = workoutCountText()
  setText(count, countText)
  count.hidden = !countText
  const more = byId("workout-more")
  more.hidden = !(mode === "api" && workoutState.cursor)
  // The failure notes ("Could not refresh workouts…") step aside during an outage too.
  setLoadLine(byId("workout-paging-status"), workoutPagingText(), Boolean(workoutState.note) && workoutState.failed)
  setText(byId("workout-unmapped"), mode === "api" && workoutState.unmapped > 0
    ? "Some workout types have no matching icon yet and show a general one."
    : "")
}

function renderWorkoutRows() {
  const { mode, rows } = workoutState
  const detailed = mode === "api"
  const failedToLoad = mode === "loading" && workoutState.failed
  const shown = JSON.stringify([mode, failedToLoad, rows])
  if (shown !== workoutState.shown) {
    const list = byId("workouts")
    const focused = list.contains(document.activeElement) ? document.activeElement.closest("li")?.dataset.ref : null
    const hadFocus = list.contains(document.activeElement)
    list.replaceChildren(...rows.map((record) => workoutRow(record, detailed)))
    workoutState.shown = shown
    if (hadFocus) {
      const same = focused && [...list.children].find((item) => item.dataset.ref === focused)
      if (same) same.querySelector("a").focus()
      else focusHeading("workout-title")
    }
    const latest = rows[0] ?? null
    renderLatestWorkout(latest, detailed, workoutEmptyText())
  }
  updateWorkoutChrome()
}

function showStatusWorkouts(note = "") {
  const recent = workoutState.status?.recent_workouts
  workoutState.mode = "status"
  workoutState.rows = Array.isArray(recent) ? recent.filter((record) => record && typeof record === "object") : []
  workoutState.cursor = null
  workoutState.expanded = false
  workoutState.note = note
  renderWorkoutRows()
}

async function fetchWorkoutPage(cursor, limit) {
  const query = new URLSearchParams({ limit: String(limit), timezone })
  if (cursor) query.set("cursor", cursor)
  const response = await fetch("/v1/training/workouts?" + query, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(10000),
  })
  // The training route arrives with TRAINING-06; until then the sync status list is used.
  if (response.status === 404) return null
  if (!response.ok) {
    await storage.report(response)
    throw new Error("Workout list unavailable")
  }
  storage.recovered()
  const data = await response.json()
  if (!data || typeof data !== "object" || data.schema_version !== 1 || !Array.isArray(data.workouts)) {
    throw new Error("Workout list unreadable")
  }
  return {
    workouts: data.workouts.filter((record) => record && typeof record === "object" && !Array.isArray(record)),
    total: Number.isInteger(data.total) && data.total >= 0 ? data.total : null,
    cursor: typeof data.next_cursor === "string" && data.next_cursor ? data.next_cursor : null,
    unmapped: Number.isInteger(data.unmapped_names) && data.unmapped_names > 0 ? data.unmapped_names : 0,
  }
}

async function loadWorkouts() {
  const generation = ++workoutState.generation
  if (workoutApiMissing) {
    showStatusWorkouts()
    return
  }
  // A reload keeps as many rows as were on screen, up to the largest page the API allows.
  const limit = Math.min(100, Math.max(workoutPageSize, workoutState.mode === "api" ? workoutState.rows.length : 0))
  let page
  try {
    page = await fetchWorkoutPage(null, limit)
  } catch {
    if (generation !== workoutState.generation) return
    workoutState.failed = true
    if (workoutState.mode === "api" && workoutState.rows.length) {
      workoutState.note = "Could not refresh workouts. Showing the workouts loaded earlier."
      updateWorkoutChrome()
    } else if (workoutState.status) {
      showStatusWorkouts("Could not load the workout list. Showing recent workouts from the last sync.")
    } else {
      renderWorkoutRows()
    }
    return
  }
  if (generation !== workoutState.generation) return
  workoutState.failed = false
  if (page === null) {
    workoutApiMissing = true
    showStatusWorkouts()
    return
  }
  Object.assign(workoutState, {
    mode: "api",
    rows: page.workouts,
    total: page.total,
    cursor: page.cursor,
    unmapped: page.unmapped,
    expanded: page.workouts.length > workoutPageSize,
    note: "",
  })
  renderWorkoutRows()
}

async function showMoreWorkouts() {
  const button = byId("workout-more")
  if (button.getAttribute("aria-disabled") === "true" || workoutState.mode !== "api" || !workoutState.cursor) return
  const generation = workoutState.generation
  // aria-disabled rather than disabled, so focus stays on the button while the page loads.
  button.setAttribute("aria-disabled", "true")
  setText(byId("workout-paging-status"), "Loading more workouts…")
  let page
  try {
    page = await fetchWorkoutPage(workoutState.cursor, workoutPageSize)
  } catch {
    page = undefined
  }
  button.removeAttribute("aria-disabled")
  // A reload of the whole list while this page was loading replaces it.
  if (generation !== workoutState.generation) return
  if (!page) {
    setText(byId("workout-paging-status"), "Could not load more workouts. Use Show more to try again.")
    return
  }
  const known = new Set(workoutState.rows.map((record) => record.ref))
  const fresh = page.workouts.filter((record) => !(typeof record.ref === "string" && known.has(record.ref)))
  workoutState.rows = [...workoutState.rows, ...fresh]
  workoutState.cursor = page.cursor
  workoutState.total = page.total ?? workoutState.total
  workoutState.expanded = true
  workoutState.note = ""
  const items = fresh.map((record) => workoutRow(record, true))
  byId("workouts").append(...items)
  workoutState.shown = JSON.stringify(["api", false, workoutState.rows])
  updateWorkoutChrome()
  // With nothing left to load the button goes, so focus moves to the first new workout.
  if (!workoutState.cursor && button.hidden) {
    const first = items[0]
    if (first) (first.querySelector("a") ?? first).focus()
    else focusHeading("workout-title")
  }
}

// Called after every status refresh. The list reloads only when the status shows a change in
// workouts, after a failed load, or when the owner presses Refresh.
function syncWorkouts(status, force = false) {
  workoutState.status = status
  const key = JSON.stringify([status.workouts ?? null, status.recent_workouts ?? null, status.workout_conflicts ?? null])
  if (key === workoutState.statusKey && !workoutState.failed && !force) return
  workoutState.statusKey = key
  loadWorkouts()
}

function showWorkoutsUnavailable() {
  if (workoutState.mode !== "loading") return
  workoutState.failed = true
  renderWorkoutRows()
}

function renderWeeklyTrend(trend) {
  const select = byId("weekly-metric")
  const metric = select.value
  byId("weekly-trend").dataset.metric = metric
  const unit = metric === "distance_km" ? "km" : dailyUnits[metric]
  const target = byId("weekly-chart")
  const dateFor = (day) => new Date(day.day + "T00:00:00Z")
  select.disabled = !trend.length
  const sleep = metric === "sleep_hours"
  byId("weekly-range").textContent = trend.length
    ? weeklyDate.formatRange(dateFor(trend[0]), dateFor(trend.at(-1))) + " · " + unit +
      (sleep ? " · night ending each day" : "")
    : ""
  const reference = trendReference(metric)
  const values = trend.map((day) => ({ day: day.day, value: day[metric], unit }))
  const chart = createLineChart(
    select.selectedOptions[0].textContent.trim(), values, reference, sleep ? "night" : "day",
  )
  setText(byId("weekly-empty"), chart ? "" : sleep
    ? "No sleep recorded in this period."
    : "No recorded daily totals for this metric.")
  target.replaceChildren()
  if (chart) target.append(chart)
  if (reference) target.append(referenceNote(reference))
}

// Daily goals come from the owner's profile. Rings follow this order, outermost first. Each
// ring takes its metric's colour (data-goal), which the trend charts for that metric share.
const goalMetrics = {
  steps: ["Steps", "steps"],
  active_energy_kcal: ["Active energy", "kcal"],
  exercise_minutes: ["Exercise", "min"],
  sleep_hours: ["Sleep", "hr"],
  distance_km: ["Distance", "km"],
  basal_energy_kcal: ["Resting energy", "kcal"],
}
const svgNamespace = "http://www.w3.org/2000/svg"
// A day picked in the week strip, kept with the activity date it was picked under. A new
// activity date drops the pick; a refresh of the same one keeps it.
let goalPick = null
let updateOverviewControls = null

const maxGoalRings = 4
const validGoal = (value) => Number.isFinite(value) && value > 0
const plainObject = (value) => Boolean(value) && typeof value === "object" && !Array.isArray(value)

// Goals the owner accepted for one date. They replace the everyday goal for that date only.
function plannedGoals(status, day) {
  const planned = plainObject(status?.day_goals) ? status.day_goals[day] : null
  return plainObject(planned) ? planned : {}
}

// One metric per ring for the whole week strip, so a ring keeps its colour from day to day.
// Everyday goals come first, then the metrics planned on the most days.
function activeGoals(status, days = trendDays(status).map((day) => day.day)) {
  const defaults = plainObject(status?.goals) ? status.goals : {}
  return Object.keys(goalMetrics)
    .map((key, order) => ({
      key, order,
      weight: validGoal(defaults[key])
        ? days.length + 1
        : days.filter((day) => validGoal(plannedGoals(status, day)[key])).length,
    }))
    .filter(({ weight }) => weight > 0)
    .sort((a, b) => b.weight - a.weight || a.order - b.order)
    .slice(0, maxGoalRings)
    .sort((a, b) => a.order - b.order)
    .map(({ key }) => {
      const [label, unit] = goalMetrics[key]
      return { key, label, unit, goal: validGoal(defaults[key]) ? defaults[key] : null }
    })
}

// A day without any goal for a metric has no ring there; a goal without a recorded total
// has a dashed track. Neither reads as zero progress. A planned goal of 0 means the owner
// chose no goal for that day, such as a rest day, so it also has no ring.
function goalProgress(goals, day) {
  const planned = plannedGoals(lastStatus, day?.day)
  return goals.map((goal) => {
    const own = validGoal(planned[goal.key])
    const none = planned[goal.key] === 0
    const target = own ? planned[goal.key] : none ? null : goal.goal
    const value = day?.[goal.key]
    const recorded = Number.isFinite(value) && value >= 0
    return {
      ...goal,
      goal: target,
      planned: own || none,
      value: recorded ? value : null,
      percent: recorded && target !== null ? value / target * 100 : null,
    }
  })
}

function goalCircle(className, radius, share) {
  const circle = document.createElementNS(svgNamespace, "circle")
  circle.setAttribute("class", className)
  circle.setAttribute("cx", "60")
  circle.setAttribute("cy", "60")
  circle.setAttribute("r", String(radius))
  if (share !== undefined) {
    circle.setAttribute("pathLength", "100")
    circle.setAttribute("stroke-dasharray", Math.min(share, 100) + " 100")
    circle.setAttribute("transform", "rotate(-90 60 60)")
  }
  return circle
}

// A missing total keeps a dashed track and no arc, so it never reads as zero progress.
function createGoalRings(progress) {
  const svg = document.createElementNS(svgNamespace, "svg")
  svg.setAttribute("class", "goal-rings")
  svg.setAttribute("viewBox", "0 0 120 120")
  svg.setAttribute("aria-hidden", "true")
  svg.setAttribute("focusable", "false")
  progress.forEach(({ goal, percent, key }, index) => {
    if (goal === null) return
    const ring = document.createElementNS(svgNamespace, "g")
    ring.setAttribute("class", "goal-ring-" + (index + 1))
    if (key) ring.setAttribute("data-goal", key)
    // Four 10-unit rings with 3-unit gaps fit inside the 120-unit box.
    const radius = 54 - index * 13
    const track = goalCircle("goal-track", radius)
    if (percent === null) track.setAttribute("data-missing", "")
    ring.append(track)
    if (percent > 0) ring.append(goalCircle("goal-arc", radius, percent))
    if (percent > 100) ring.append(goalCircle("goal-lap", radius, percent - 100))
    svg.append(ring)
  })
  return svg
}

function goalSummary({ label, goal, percent, planned }) {
  if (goal === null) return label + " no goal" + (planned ? " (planned)" : "")
  if (percent === null) return label + " not recorded" + (planned ? ", planned goal" : "")
  return label + " " + Math.round(percent) + "%" + (planned ? " of planned goal" : "")
}

function renderGoals() {
  const card = byId("goal-rings")
  if (!card) return
  const trend = trendDays(lastStatus)
  const goals = activeGoals(lastStatus)
  card.hidden = !goals.length || !trend.length
  byId("goal-empty").hidden = !lastStatus.goals || goals.length > 0
  // Planning needs a server that keeps day goals; an older one leaves the button hidden.
  const plan = byId("goal-plan")
  if (plan) plan.hidden = !plainObject(lastStatus.day_goals)
  updateOverviewControls?.()
  if (card.hidden) return

  // The rings open on the same day as the daily totals unless a day in the strip was picked.
  const picked = goalPick?.selection === selectedDay && trend.find((day) => day.day === goalPick.day)
  const shown = picked || trend.find((day) => day.day === shownDaily?.day) || trend.at(-1)
  const goalDay = shown.day
  const progress = goalProgress(goals, shown)
  byId("goal-day").textContent = formatDate(goalDay + "T00:00:00Z", weeklyDate) +
    (goalDay === localDay(Date.now()) ? " · today so far" : "")
  byId("goal-figure").replaceChildren(createGoalRings(progress))

  byId("goal-legend").replaceChildren(...progress.map((entry, index) => {
    const row = document.createElement("div")
    row.className = "goal-ring-" + (index + 1)
    row.dataset.goal = entry.key
    const term = document.createElement("dt")
    const swatch = document.createElement("span")
    swatch.className = "goal-swatch"
    term.append(swatch, entry.label)
    const description = document.createElement("dd")
    const value = document.createElement("strong")
    const target = document.createElement("span")
    if (entry.goal === null) {
      const planned = entry.planned ? " (planned)" : ""
      if (entry.value === null) {
        target.textContent = "No goal for this day" + planned
        description.append(target)
      } else {
        value.textContent = number.format(entry.value)
        target.textContent = entry.unit + " · no goal for this day" + planned
        description.append(value, target)
      }
    } else if (entry.value === null) {
      target.textContent = "No total recorded · goal " + number.format(entry.goal) + " " + entry.unit
      description.append(target)
    } else {
      value.textContent = number.format(entry.value)
      target.textContent = "of " + number.format(entry.goal) + " " + entry.unit
      const percent = document.createElement("span")
      percent.className = "goal-percent"
      percent.textContent = Math.round(entry.percent) + "%"
      description.append(value, target, percent)
    }
    if (entry.planned && entry.goal !== null) {
      const note = document.createElement("span")
      note.className = "goal-planned"
      // A planned sleep goal comes from an estimate of time asleep; the ring counts what was recorded.
      note.textContent = "Planned for this day" +
        (entry.key === "sleep_hours" ? " · ring counts recorded time asleep" : "")
      description.append(note)
    }
    row.append(term, description)
    return row
  }))

  // Buttons are reused by day so a refresh does not take keyboard focus out of the strip.
  const week = byId("goal-week")
  const focusedDay = week.contains(document.activeElement) ? document.activeElement.dataset.day : ""
  const existing = new Map([...week.children].map((item) => [item.firstElementChild.dataset.day, item]))
  const items = trend.map((day) => {
    const item = existing.get(day.day) ?? document.createElement("li")
    let button = item.firstElementChild
    if (!button) {
      button = document.createElement("button")
      button.type = "button"
      button.dataset.day = day.day
      button.addEventListener("click", () => {
        goalPick = { day: day.day, selection: selectedDay }
        renderGoals()
      })
      item.append(button)
    }
    const dayProgress = goalProgress(goals, day)
    const date = new Date(day.day + "T00:00:00Z")
    const state = {
      "aria-pressed": String(day.day === goalDay),
      "aria-label": weeklyDate.format(date) + ": " + dayProgress.map(goalSummary).join(", "),
    }
    for (const [name, value] of Object.entries(state)) {
      if (button.getAttribute(name) !== value) button.setAttribute(name, value)
    }
    const label = document.createElement("span")
    label.textContent = weeklyLabel.format(date)
    button.replaceChildren(createGoalRings(dayProgress), label)
    if (dayProgress.some((entry) => entry.planned)) {
      const mark = document.createElement("span")
      mark.className = "goal-planned-mark"
      button.append(mark)
    }
    return item
  })
  if (items.length !== week.children.length || items.some((item, index) => item !== week.children[index])) {
    week.replaceChildren(...items)
    // The seven days moved. Keep focus in the strip: on the same day, or on the day now shown.
    if (focusedDay) {
      const sameDay = items.find((item) => item.firstElementChild.dataset.day === focusedDay)
      const target = sameDay?.firstElementChild ?? week.querySelector('[aria-pressed="true"]')
      target?.focus({ preventScroll: true })
    }
  }
}

// Planning a week of day goals. The server works out each suggestion from the owner's weekly
// routine, training plan and recent totals; the owner edits and accepts them here.
const goalLimits = {
  steps: [1, 200000, "1"],
  active_energy_kcal: [1, 20000, "1"],
  exercise_minutes: [1, 1440, "1"],
  // Quarter hours, so a value such as 7.75 is kept as it is.
  sleep_hours: [0.25, 24, "0.25"],
  distance_km: [0.1, 500, "any"],
  basal_energy_kcal: [1, 20000, "1"],
}
const sessionNames = {
  rest: "Rest", run: "Run", walk: "Walk", cycle: "Cycle", swim: "Swim", strength: "Strength training",
  hiit: "HIIT", yoga: "Yoga", sport: "Sport", other: "Other session",
}
const intensityNames = { easy: "easy", moderate: "moderate", hard: "hard" }
const planLabels = { exercise_minutes: "Exercise time" }
const basisDate = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" })
const planDay = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" })
const planDayLong = new Intl.DateTimeFormat(undefined, { weekday: "long", day: "numeric", month: "long", timeZone: "UTC" })
const isoDay = /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/
let planRequest = 0
let planSaving = false

function shiftDay(day, offset) {
  const date = new Date(day + "T00:00:00Z")
  date.setUTCDate(date.getUTCDate() + offset)
  return date.toISOString().slice(0, 10)
}

// The coming Monday; on a Monday, the one after.
function nextWeekStart() {
  const today = localDay(Date.now())
  const weekday = new Date(today + "T00:00:00Z").getUTCDay()
  return shiftDay(today, (8 - weekday) % 7 || 7)
}

const utcDate = (day) => new Date(day + "T00:00:00Z")

async function goalPlanFetch(path, options = {}) {
  const response = await fetch(path, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(15000),
    ...options,
  })
  if (!response.ok) {
    const error = new Error("Goal planning request failed")
    error.status = response.status
    error.storage = await storage.report(response)
    try {
      const body = await response.json()
      if (typeof body?.detail === "string") error.detail = body.detail
    } catch { /* The status code is enough. */ }
    throw error
  }
  storage.recovered()
  return response.json()
}

function sessionText(session) {
  if (!plainObject(session) || !Object.hasOwn(sessionNames, session.type)) return "No session planned"
  if (session.type === "rest") return "Rest day"
  return [
    sessionNames[session.type],
    Number.isFinite(session.minutes) ? number.format(session.minutes) + " min" : "",
    Object.hasOwn(intensityNames, session.intensity) ? intensityNames[session.intensity] : "",
  ].filter(Boolean).join(", ")
}

function dayTypeText(type) {
  return type === "work" ? "Work day" : type === "free" ? "Free day" : "Routine not set"
}

// Only well-formed days and known metrics are shown; anything else in the reply is ignored.
function suggestedDays(reply) {
  if (!plainObject(reply) || !Array.isArray(reply.days)) return null
  const days = reply.days.filter((day) => plainObject(day) && isoDay.test(day.date ?? "") && plainObject(day.goals))
  return days.length ? days : null
}

function goalInputValue(key, value) {
  if (!Number.isFinite(value) || value <= 0) return ""
  const step = goalLimits[key][2]
  if (step === "1") return String(Math.round(value))
  const scale = step === "0.25" ? 100 : 10
  return String(Math.round(value * scale) / scale)
}

const isoClock = /^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/

const clockMinutes = (clock) => typeof clock === "string" && isoClock.test(clock) ?Number(clock.slice(0, 2)) * 60 + Number(clock.slice(3)) : null

// "Time in bed 8 h 30 min (22:30 to 07:00)". The times come from the saved weekly routine and
// are left out unless they give the same span as the suggestion's time in bed.
function timeInBedText(day, routine) {
  const hours = day.time_in_bed_hours
  if (!Number.isFinite(hours) || hours <= 0) return ""
  const minutes = Math.round(hours * 60)
  const planned = plainObject(routine) && plainObject(routine[day.weekday]) ? routine[day.weekday] : {}
  const bed = clockMinutes(planned.bed)
  const wake = clockMinutes(planned.wake)
  const times = bed !== null && wake !== null && (wake - bed + 1440) % 1440 === minutes
    ? " (" + planned.bed + " to " + planned.wake + ")"
    : ""
  return "Time in bed " + Math.floor(minutes / 60) + " h " + (minutes % 60) + " min" + times
}

// The weekly routine, for the bedtimes and wake times beside each suggestion. Optional.
async function loadPlanRoutine() {
  try {
    const { profile } = await goalPlanFetch("/v1/profile")
    return plainObject(profile?.routine) ? profile.routine : null
  } catch {
    return null
  }
}

// A goal accepted earlier for the date fills the field; the suggestion is still shown beside it.
// A rest day in the training plan, or a day already planned without a goal, starts blank, and
// a blank field then saves as 0: no goal for that day.
function createPlanGoal(day, key, suggestion, accepted, routine) {
  const [label, unit] = goalMetrics[key]
  const [min, max, step] = goalLimits[key]
  const id = "plan-" + day.date + "-" + key
  const cell = document.createElement("div")
  cell.className = "goal-plan-goal"
  const name = document.createElement("label")
  name.htmlFor = id
  name.textContent = (planLabels[key] ?? label) + (unit === "steps" ? "" : " (" + unit + ")")
  const value = document.createElement("div")
  value.className = "goal-plan-value"
  const input = document.createElement("input")
  Object.assign(input, { id, type: "number", min: String(min), max: String(max), step })
  input.inputMode = step === "1" ? "numeric" : "decimal"
  input.dataset.metric = key
  const restDay = suggestion?.rest_day === true
  const plannedNone = accepted === 0
  const suggested = restDay ? "" : goalInputValue(key, suggestion?.value)
  const kept = validGoal(accepted) ? goalInputValue(key, accepted) : ""
  input.value = plannedNone ? "" : kept || suggested
  if (restDay || plannedNone) input.dataset.blankIsNone = ""
  value.append(input)
  const described = []
  const tags = []
  if (kept || plannedNone) tags.push("Already planned")
  if (restDay) tags.push("Rest day")
  else if (!suggested) tags.push("No suggestion")
  else if (suggestion?.estimate === true) tags.push("Estimate")
  for (const [index, text] of tags.entries()) {
    const tag = document.createElement("span")
    tag.className = "goal-plan-tag"
    tag.id = id + "-tag-" + index
    tag.textContent = text
    value.append(tag)
    described.push(tag.id)
  }
  cell.append(name, value)
  const bedText = key === "sleep_hours" ? timeInBedText(day, routine) : ""
  if (bedText) {
    const bed = document.createElement("p")
    bed.className = "goal-plan-bed"
    bed.id = id + "-bed"
    bed.textContent = bedText
    cell.append(bed)
    described.push(bed.id)
  }
  const reason = typeof suggestion?.why === "string" ? suggestion.why.trim() : ""
  const note = [
    plannedNone ? "Planned with no goal for this day." : "",
    kept && suggested && kept !== suggested ? "Suggested " + number.format(Number(suggested)) + " " + unit + "." : "",
    reason ? reason + "." : "",
  ].filter(Boolean).join(" ")
  if (note) {
    const why = document.createElement("p")
    why.className = "goal-plan-why"
    why.id = id + "-why"
    why.textContent = note
    cell.append(why)
    described.push(why.id)
  }
  const problem = document.createElement("p")
  problem.className = "goal-plan-field-error"
  problem.id = id + "-error"
  cell.append(problem)
  if (described.length) input.setAttribute("aria-describedby", described.join(" "))
  return cell
}

function createPlanDay(day, routine) {
  const item = document.createElement("li")
  item.className = "goal-plan-day"
  item.dataset.day = day.date
  const head = document.createElement("div")
  head.className = "goal-plan-day-head"
  const title = document.createElement("div")
  const heading = document.createElement("h3")
  heading.id = "plan-day-" + day.date
  heading.textContent = planDay.format(utcDate(day.date))
  const meta = document.createElement("p")
  meta.className = "goal-plan-meta"
  meta.textContent = dayTypeText(day.day_type) + " · " + sessionText(day.session)
  title.append(heading, meta)
  const actions = document.createElement("div")
  actions.className = "goal-plan-day-actions"
  const saved = document.createElement("span")
  saved.className = "goal-plan-day-saved"
  const accept = document.createElement("button")
  accept.type = "button"
  accept.className = "button-quiet goal-plan-accept"
  accept.dataset.day = day.date
  accept.append("Accept day")
  const which = document.createElement("span")
  which.className = "visually-hidden"
  which.textContent = ", " + planDayLong.format(utcDate(day.date))
  accept.append(which)
  actions.append(saved, accept)
  head.append(title, actions)
  const goals = document.createElement("div")
  goals.className = "goal-plan-goals"
  goals.setAttribute("role", "group")
  goals.setAttribute("aria-labelledby", heading.id)
  const accepted = plainObject(day.accepted) ? day.accepted : {}
  for (const key of Object.keys(goalMetrics)) {
    if (Object.hasOwn(day.goals, key)) {
      goals.append(createPlanGoal(day, key, plainObject(day.goals[key]) ? day.goals[key] : null, accepted[key], routine))
    }
  }
  item.append(head, goals)
  return item
}

// Says what is missing for the suggestions to follow the owner's week, with a link to set it.
function showPlanSetup(reply, days) {
  const note = byId("goal-plan-setup")
  const basis = plainObject(reply.basis) ? reply.basis : {}
  const noRoutine = typeof basis.has_routine === "boolean"
    ? !basis.has_routine
    : days.every((day) => day.day_type !== "work" && day.day_type !== "free")
  const noPlan = typeof basis.has_training_plan === "boolean"
    ? !basis.has_training_plan
    : days.every((day) => !plainObject(day.session))
  const noGoals = days.every((day) => !Object.keys(day.goals).some((key) => Object.hasOwn(goalMetrics, key)))
  const link = document.createElement("a")
  if (noGoals) {
    link.href = "/profile#goals"
    link.textContent = "Set a daily goal on your profile"
    note.replaceChildren("Suggestions cover your daily goals for exercise time, active energy, sleep and steps. ",
      link, " for any of these to plan it day by day.")
  } else if (noRoutine || noPlan) {
    link.href = noRoutine ? "/profile#routine" : "/profile#training-plan"
    link.textContent = noRoutine && noPlan ? "Set them on your profile" : noRoutine ? "Set your weekly routine" : "Set your training plan"
    const what = noRoutine && noPlan
      ? "Your weekly routine and training plan are"
      : noRoutine ? "Your weekly routine is" : "Your training plan is"
    note.replaceChildren(what + " not set, so some suggestions are missing. ", link, ".")
  } else {
    note.replaceChildren()
  }
  note.hidden = !note.firstChild
  return !noGoals
}

// Names the data the suggestions were worked out from. Without a history date it stays hidden.
function showPlanBasis(reply) {
  const note = byId("goal-plan-basis")
  const basis = plainObject(reply?.basis) ? reply.basis : {}
  const through = isoDay.test(basis.history_through ?? "") ? basis.history_through : ""
  const weeks = (days, fallback) => Number.isFinite(days) && days > 0 ? Math.round(days / 7) : fallback
  const zone = typeof basis.timezone === "string" && basis.timezone.trim() ? " (" + basis.timezone.trim() + ")" : ""
  setText(note, through
    ? "From your weekly routine, training plan and Apple Health totals up to " +
      basisDate.format(utcDate(through)) + zone + ": steps from the last " +
      weeks(basis.steps_window_days, 8) + " weeks, active energy and workouts from the last " +
      weeks(basis.energy_window_days, 13) + " weeks."
    : "")
  note.hidden = !through
}

async function loadGoalSuggestions() {
  const start = byId("goal-plan-start")
  const form = byId("goal-plan-form")
  const request = ++planRequest
  setText(byId("goal-plan-error"), "")
  // Goals can only be planned from today on; the limits move on if the panel stays open overnight.
  setPlanStartLimits(start)
  const problem = !isoDay.test(start.value)
    ? "Choose the first day of the week to plan."
    : start.value < start.min
      ? "Choose today or a later date."
      : start.value > start.max
        ? "Choose a date up to " + planDayLong.format(utcDate(start.max)) + "."
        : ""
  if (problem) {
    setText(byId("goal-plan-error"), problem)
    start.focus()
    return
  }
  setText(byId("goal-plan-loading"), "Loading suggestions…")
  form.hidden = true
  byId("goal-plan-setup").hidden = true
  byId("goal-plan-basis").hidden = true
  let reply = null
  const routine = loadPlanRoutine()
  try {
    reply = await goalPlanFetch("/v1/profile/goal-suggestions?" + new URLSearchParams({ start: start.value, timezone }))
  } catch (error) {
    if (request !== planRequest) return
    setText(byId("goal-plan-loading"), "")
    setText(byId("goal-plan-error"), error.status === 422 && error.detail
      ? error.detail + "."
      : "Could not load suggestions. Try again.")
    return
  }
  if (request !== planRequest) return
  const days = suggestedDays(reply)
  if (!days) {
    setText(byId("goal-plan-loading"), "")
    setText(byId("goal-plan-error"), "No suggestions are available for this week.")
    return
  }
  const range = weeklyDate.formatRange(utcDate(days[0].date), utcDate(days.at(-1).date))
  showPlanBasis(reply)
  if (!showPlanSetup(reply, days)) {
    byId("goal-plan-days").replaceChildren()
    setText(byId("goal-plan-loading"), "No goals to plan for " + range + ".")
    return
  }
  const weekRoutine = await routine
  if (request !== planRequest) return
  byId("goal-plan-days").replaceChildren(...days.map((day) => createPlanDay(day, weekRoutine)))
  form.hidden = false
  setText(byId("goal-plan-loading"), "Showing suggestions for " + range + ".")
}

// Today at the earliest. Day goals can be saved up to 60 days ahead, so the last week that
// fits starts 54 days out.
function setPlanStartLimits(start) {
  start.min = localDay(Date.now())
  start.max = shiftDay(start.min, 54)
}

function openGoalPlan() {
  const panel = byId("goal-plan-panel")
  if (!panel.hidden) return closeGoalPlan()
  const start = byId("goal-plan-start")
  setPlanStartLimits(start)
  if (!start.value || start.value < start.min || start.value > start.max) start.value = nextWeekStart()
  panel.hidden = false
  byId("goal-plan-open").setAttribute("aria-expanded", "true")
  setText(byId("goal-plan-saved"), "")
  byId("goal-plan-title").focus()
  loadGoalSuggestions()
}

function closeGoalPlan() {
  planRequest += 1
  byId("goal-plan-panel").hidden = true
  byId("goal-plan-form").hidden = true
  byId("goal-plan-days").replaceChildren()
  byId("goal-plan-basis").hidden = true
  setText(byId("goal-plan-loading"), "")
  setText(byId("goal-plan-error"), "")
  byId("goal-plan-open").setAttribute("aria-expanded", "false")
  byId("goal-plan-open").focus()
}

function planProblem(input) {
  if (input.validity.badInput) return "Enter a number."
  if (input.validity.stepMismatch && input.step === "0.25" && !input.validity.rangeUnderflow && !input.validity.rangeOverflow) {
    return "Enter hours in quarter steps, such as 7.5 or 7.75."
  }
  const range = number.format(Number(input.min)) + " to " + number.format(Number(input.max))
  return (input.step === "1" ? "Enter a whole number from " : "Enter a value from ") + range + "."
}

function setPlanProblem(input, message) {
  const note = byId(input.id + "-error")
  setText(note, message)
  const described = (input.getAttribute("aria-describedby") ?? "").split(" ").filter((id) => id && id !== note.id)
  if (message) {
    input.setAttribute("aria-invalid", "true")
    described.push(note.id)
  } else {
    input.removeAttribute("aria-invalid")
  }
  if (described.length) input.setAttribute("aria-describedby", described.join(" "))
  else input.removeAttribute("aria-describedby")
}

// Reads the values for the given days, or marks the first problem and returns null.
function readPlanDays(items) {
  const days = {}
  let first = null
  for (const item of items) {
    const goals = {}
    for (const input of item.querySelectorAll("input[data-metric]")) {
      if (!input.checkValidity()) {
        setPlanProblem(input, planProblem(input))
        first ??= input
        continue
      }
      // A blank field keeps the everyday goal (null), except where it stands for no goal (0).
      goals[input.dataset.metric] = input.value !== ""
        ? input.valueAsNumber
        : Object.hasOwn(input.dataset, "blankIsNone") ? 0 : null
    }
    days[item.dataset.day] = goals
  }
  if (first) {
    first.focus()
    return null
  }
  return days
}

async function saveGoalPlan(items, trigger) {
  if (planSaving) return
  setText(byId("goal-plan-error"), "")
  const days = readPlanDays(items)
  if (!days) return
  const dates = Object.keys(days)
  const pressed = document.activeElement === trigger
  const buttons = [...byId("goal-plan-form").querySelectorAll("button")]
  planSaving = true
  for (const button of buttons) button.disabled = true
  setText(byId("goal-plan-saved"), "Saving goals…")
  try {
    await goalPlanFetch("/v1/profile/day-goals", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ days }),
    })
  } catch (error) {
    setText(byId("goal-plan-saved"), "")
    setText(byId("goal-plan-error"), error.status === 422 && error.detail
      ? "Could not save these goals: " + error.detail + "."
      : "Could not save these goals. Your values are still in the form.")
    return
  } finally {
    planSaving = false
    for (const button of buttons) button.disabled = false
    if (pressed && document.activeElement === document.body) trigger.focus()
  }
  const range = dates.length === 1
    ? planDayLong.format(utcDate(dates[0]))
    : weeklyDate.formatRange(utcDate(dates[0]), utcDate(dates.at(-1)))
  setText(byId("goal-plan-saved"), "Saved goals for " + range + ".")
  if (dates.length === items.length && items.length === byId("goal-plan-days").children.length) {
    closeGoalPlan()
  } else {
    for (const item of items) setText(item.querySelector(".goal-plan-day-saved"), "Saved")
  }
  refresh(true)
}

function initializeGoalPlan() {
  if (!byId("goal-plan")) return
  byId("goal-plan-open").addEventListener("click", openGoalPlan)
  byId("goal-plan-dismiss").addEventListener("click", closeGoalPlan)
  byId("goal-plan-dismiss-end").addEventListener("click", closeGoalPlan)
  byId("goal-plan-load").addEventListener("click", loadGoalSuggestions)
  byId("goal-plan-start").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault()
      loadGoalSuggestions()
    }
  })
  byId("goal-plan-form").addEventListener("submit", (event) => {
    event.preventDefault()
    saveGoalPlan([...byId("goal-plan-days").children], byId("goal-plan-accept-all"))
  })
  byId("goal-plan-days").addEventListener("click", (event) => {
    const button = event.target.closest(".goal-plan-accept")
    if (button) saveGoalPlan([button.closest(".goal-plan-day")], button)
  })
  byId("goal-plan-days").addEventListener("input", (event) => {
    const item = event.target.closest(".goal-plan-day")
    if (item) setText(item.querySelector(".goal-plan-day-saved"), "")
    if (event.target.matches("input[data-metric]")) setPlanProblem(event.target, "")
  })
}

// The sync badge depends on the clock as well as the status, so it is checked on every refresh.
function renderSyncState(status) {
  const now = Date.now()
  const age = now - Date.parse(status.last_upload)
  let name = "waiting"
  let label = "Waiting for Apple Health"
  if (status.last_upload) {
    const stale = age > 2 * dayLength
    name = stale ? "stale" : "ready"
    label = stale ? "Last synced " + number.format(Math.floor(age / dayLength)) + " days ago" : "Apple Health synced"
  }
  const state = byId("sync-state")
  if (state.dataset.state !== name) state.dataset.state = name
  setText(state, label)
  setText(byId("last-upload"), status.last_upload
    ? "Last upload " + formatDate(status.last_upload)
    : "Set up sync from your iPad.")

  const unread = status.last_upload_result?.unprojected
  setText(byId("upload-unread"), Number.isFinite(unread) && unread > 0
    ? (unread === 1 ? "1 reading" : number.format(unread) + " readings") + " in the last upload could not be read."
    : "")
  const expires = typeof status.certificate_expires === "string" ? Date.parse(status.certificate_expires) : NaN
  let warning = ""
  if (expires - now < 30 * dayLength) {
    const date = formatDate(status.certificate_expires, dateOnly)
    warning = expires <= now
      ? "The iPad upload certificate expired on " + date + ". iPad uploads will fail until it is renewed."
      : "The iPad upload certificate expires on " + date + ". iPad uploads will stop then unless it is renewed."
  }
  setText(byId("certificate-warning"), warning)
}

function renderStatusParts(status) {
  renderGoals()
  renderRegion()
  renderWeeklyTrend(trendDays(status))
  renderDaily(shownDaily)
  renderBody(status.body)
  renderSummary(status, shownDaily)
  renderCategoryCards(status, shownDaily)
  renderLatest(status)
  updateFavoriteTrends?.()
  const conflicts = status.workout_conflicts ?? 0
  setText(byId("workout-conflicts"), conflicts === 1
    ? "Kept the saved version of one workout that changed in the latest workout upload."
    : conflicts > 1
      ? "Kept the saved versions of " + number.format(conflicts) + " workouts that changed in the latest workout upload."
      : "")
  byId("receiver-url").value = status.upload_url ?? ""
  byId("copy-url").disabled = !status.upload_url
  if (status.last_upload && !hasUpload) {
    hasUpload = true
    if (!byId("setup").contains(document.activeElement)) byId("setup").open = false
  }
}

// Apple Health reports heart rates in "count/min". The page shows "bpm" instead; only this
// copy of the status changes, so every card, chart and table shows the same unit. Breathing
// rates also arrive in "count/min" and keep it.
const heartRateMetric = /(?:^|_)heart_rate(?:_|$)|^cardio_recovery$/
function showHeartRatesInBpm(status) {
  const convert = (readings) => {
    if (!readings || typeof readings !== "object") return
    for (const [metric, reading] of Object.entries(readings)) {
      if (heartRateMetric.test(metric) && reading && typeof reading === "object" &&
        typeof reading.unit === "string" && reading.unit.trim().toLowerCase() === "count/min") reading.unit = "bpm"
    }
  }
  convert(status.latest)
  for (const day of Object.values(status.metric_trend ?? {})) convert(day)
}

// Several renderers read the status on screen, so it is set first and put back if any of them
// fails. The caller then still holds the last status that rendered in full.
function renderStatus(status, selection) {
  const previous = { lastStatus, shownDaily }
  lastStatus = status
  shownDaily = dailyFor(status, selection)
  try {
    renderStatusParts(status)
  } catch (error) {
    ({ lastStatus, shownDaily } = previous)
    if (shownDaily) {
      try {
        renderStatusParts(lastStatus)
      } catch {
        // The first failure is the one reported.
      }
    }
    throw error
  }
}

// Returns to the selection on screen and explains what is still shown. While local storage is
// unavailable with nothing on screen yet, the storage notice is the whole explanation.
function showRefreshFailure(action, storageDown = false) {
  const shownDay = shownDaily?.day
  if (!shownDay) {
    setText(byId("refresh-error"), storageDown ? "" : "Could not " + (action === "refresh" ? "load" : action) +
      " health data. Use Refresh to try again.")
    return
  }
  selectedDay = displayedSelection
  if (goalPick) goalPick.selection = selectedDay
  syncDateControls(true)
  setText(byId("refresh-error"), "Could not " + action + " health data. Showing daily totals for " +
    formatDate(shownDay + "T00:00:00Z", weeklyDate) + ".")
}

async function refresh(force) {
  if (refreshing) {
    if (force === true) refreshAgain = true
    return
  }
  refreshing = true
  const requestedDay = selectedDay
  byId("refresh").disabled = true
  updateDateBounds()
  let status = null
  let body = ""
  let storageDown = ""
  try {
    const query = new URLSearchParams({ timezone })
    if (requestedDay) query.set("day", requestedDay)
    const response = await fetch("/v1/sync/status?" + query, {
      mode: "same-origin",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(10000),
    })
    if (!response.ok) {
      storageDown = await storage.report(response)
      throw new Error("Status unavailable")
    }
    storage.recovered()
    body = await response.text()
    status = JSON.parse(body)
    if (!status || typeof status !== "object" || Array.isArray(status)) throw new Error("Status unreadable")
    showHeartRatesInBpm(status)
  } catch {
    status = null
  }
  try {
    // A response for a date the owner has since moved away from is dropped.
    if (requestedDay !== selectedDay) return
    if (!status) {
      const state = byId("sync-state")
      state.dataset.state = storageDown ? "loading" : "error"
      setText(state, storageDown ? "Waiting for local storage" : "Status unavailable")
      if (!shownDaily) {
        setText(byId("weekly-empty"), "Daily totals are unavailable.")
        renderSummary({}, null, "Unavailable")
        renderCategoryCards({}, null, "Unavailable")
      }
      showWorkoutsUnavailable()
      showRefreshFailure("refresh", Boolean(storageDown))
      return
    }
    // An unchanged status on the same day needs no redraw, which keeps focus and live regions quiet.
    const rendered = [requestedDay, localDay(Date.now()), body].join("|")
    if (rendered !== renderedStatus) {
      renderStatus(status, requestedDay)
      renderedStatus = rendered
    }
    displayedSelection = requestedDay
    syncDateControls()
    renderSyncState(status)
    syncWorkouts(status)
    // Vitals windows end today, so a new upload or a new day makes them stale; a new selected
    // day only moves the sleep-stage night.
    const vitalsKey = [status.last_upload, localDay(Date.now())].join("|")
    vitals?.refreshed(vitalsKey !== vitalsStatusKey)
    vitalsStatusKey = vitalsKey
    planComparisonRefreshed(status)
    setText(byId("refresh-error"), "")
  } catch (error) {
    console.error("Could not display health data", error)
    showRefreshFailure("display")
  } finally {
    refreshing = false
    byId("refresh").disabled = false
    if (refreshAgain) {
      refreshAgain = false
      refresh()
    }
  }
}

function selectDay(day, delay = 0) {
  window.clearTimeout(dateRefreshTimer)
  selectedDay = day
  // The default day is only known once its status arrives, so the field waits for that render.
  if (day) syncDateControls()
  else byId("activity-today").disabled = false
  dateRefreshTimer = window.setTimeout(() => refresh(true), delay)
}

function savedWeeklyMetric() {
  try {
    const saved = localStorage.getItem(weeklyMetricKey)
    return [...byId("weekly-metric").options].some((option) => option.value === saved) ? saved : ""
  } catch {
    return ""
  }
}

function showWeeklyMetric() {
  renderWeeklyTrend(trendDays(lastStatus))
  updateFavoriteTrends?.()
}

byId("refresh").addEventListener("click", () => {
  // Refresh also reloads the workout list, the planned and recorded weeks and the vitals on
  // screen once the status arrives.
  workoutState.statusKey = ""
  comparison.stale = true
  vitals?.invalidate()
  refresh()
  refreshLabSummary()
})
// The page markup opens on sleep; a saved choice replaces that default.
const savedMetric = savedWeeklyMetric()
if (savedMetric) byId("weekly-metric").value = savedMetric
byId("weekly-metric").addEventListener("change", (event) => {
  try { localStorage.setItem(weeklyMetricKey, event.target.value) } catch { /* Session only. */ }
  showWeeklyMetric()
})
window.addEventListener("storage", (event) => {
  const saved = event.key === weeklyMetricKey && savedWeeklyMetric()
  if (!saved || saved === byId("weekly-metric").value) return
  byId("weekly-metric").value = saved
  showWeeklyMetric()
})
byId("metric-filter").addEventListener("input", renderCatalog)
byId("workout-more").addEventListener("click", showMoreWorkouts)
// Typing a date fires a change for every complete value on the way, including years such as
// 0002, so out-of-range values are ignored and the request waits for a pause.
byId("activity-date").addEventListener("change", (event) => {
  updateDateBounds()
  const { value, max } = event.target
  if (value === selectedDay || (value && (value < earliestDay || value > max))) return
  selectDay(value, 400)
})
byId("activity-date").addEventListener("blur", () => {
  if (selectedDay === displayedSelection) syncDateControls(true)
})
byId("activity-today").addEventListener("click", () => selectDay(localDay(Date.now())))
new ResizeObserver(drawWeightTrend).observe(byId("weight-chart"))
const summaryResize = new ResizeObserver((entries) => {
  for (const entry of entries) drawSummarySparkline(entry.target)
})
for (const canvas of document.querySelectorAll(".summary-sparkline")) summaryResize.observe(canvas)
byId("copy-url").addEventListener("click", async () => {
  const field = byId("receiver-url")
  if (!field.value) return
  try {
    await navigator.clipboard.writeText(field.value)
    byId("copy-notice").textContent = "Receiver URL copied."
  } catch {
    field.focus()
    field.select()
    byId("copy-notice").textContent = "Receiver URL selected. Use your device’s copy command."
  }
})

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    refresh()
    refreshLabSummary()
  }
})
window.addEventListener("pageshow", (event) => {
  if (event.persisted && !document.hidden) refreshLabSummary()
})

function initializeHealthViews() {
  const views = [...document.querySelectorAll("[data-health-view]")]
  const routes = new Map(views.map((view) => [view.dataset.healthView, view]))
  const mount = byId("favorite-widgets")
  const trends = byId("favorite-trends")
  if (!mount || !trends || !routes.has("overview")) return

  const fragments = new Map(routes)
  for (const view of views) {
    for (const target of view.querySelectorAll("[id]")) fragments.set(target.id, view)
  }
  const storageKey = "personal-health:overview-favorites:v1"
  const widgets = new Map()
  const links = [...document.querySelectorAll(".health-category-links a")]
  const latestSection = byId("favorite-latest-section")
  const trendSection = byId("favorite-trends-section")
  const generatedTrends = document.createElement("div")
  generatedTrends.className = "favorite-trend-group"
  const chartIndicators = new Map()
  let currentView = routes.get("overview")
  let favorites = []

  for (const node of document.querySelectorAll("[data-favorite-widget]")) {
    const { favoriteWidget: id, favoriteTitle: title } = node.dataset
    const home = document.createComment("Original location for " + id)
    node.before(home)
    const inList = node.parentElement.tagName === "DL"
    const toggle = createToggle(id, title)
    const container = inList ? node.querySelector("dd") : node
    container.append(toggle)
    widgets.set(id, { node, title, home, inList, toggle })
  }

  // The name stays fixed and aria-pressed carries the state, so it is never read as "Remove, pressed".
  function createToggle(id, title) {
    const toggle = document.createElement("button")
    toggle.type = "button"
    toggle.className = "favorite-toggle"
    toggle.title = "Show " + title + " on Overview"
    toggle.setAttribute("aria-label", toggle.title)
    toggle.addEventListener("click", () => toggleFavorite(id))
    return toggle
  }

  function toggleFavorite(id) {
    const position = favorites.indexOf(id)
    favorites = position < 0 ? [...favorites, id] : favorites.filter((item) => item !== id)
    try { localStorage.setItem(storageKey, JSON.stringify(favorites)) } catch { /* Session only. */ }
    if (currentView !== routes.get("overview")) {
      updateButtons()
      return
    }
    // Overview is rebuilt, which drops focus. Continue at the favourite that took this one's
    // place, or at the heading once none are left.
    renderFavorites()
    const next = position < 0 ? id : favorites[Math.min(position, favorites.length - 1)]
    const toggle = next && (chartIndicators.get(next)?.toggle ?? widgets.get(next).toggle)
    if (toggle) toggle.focus()
    else byId("health-view-title").focus({ preventScroll: true })
  }

  function savedFavorites() {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey))
      return Array.isArray(saved) ? [...new Set(saved.filter((id) => widgets.has(id)))] : []
    } catch {
      return []
    }
  }

  function updateButtons() {
    for (const [id, { toggle }] of widgets) {
      const favorite = favorites.includes(id)
      toggle.textContent = favorite ? "★" : "☆"
      toggle.setAttribute("aria-pressed", String(favorite))
    }
  }

  function restoreWidgets() {
    for (const { node, home } of widgets.values()) {
      if (home.nextSibling !== node) home.after(node)
    }
    mount.replaceChildren()
    trends.replaceChildren(generatedTrends)
    generatedTrends.replaceChildren()
    chartIndicators.clear()
  }

  function createChartIndicator(id, title) {
    const tile = document.createElement("article")
    tile.className = "summary-card favorite-indicator"
    tile.setAttribute("data-favorite-summary", id)
    const name = document.createElement("h3")
    name.textContent = title
    const value = document.createElement("strong")
    value.className = "summary-reading"
    const meta = document.createElement("p")
    meta.className = "summary-meta"
    const toggle = createToggle(id, title)
    toggle.textContent = "★"
    toggle.setAttribute("aria-pressed", "true")
    tile.append(name, value, meta, toggle)
    chartIndicators.set(id, { name, value, meta, toggle })
    return tile
  }

  function updateOverviewTrends() {
    if (currentView !== routes.get("overview")) return
    const lastDay = trendDays(lastStatus).at(-1)?.day
    setText(byId("favorite-trends-title"), lastDay && lastDay !== localDay(Date.now())
      ? "7 days to " + formatDate(lastDay + "T00:00:00Z", weeklyDate)
      : "Last 7 days")
    const cards = []
    // The 7-day trend widget is shown whole, so its metric counts as already charted.
    const charted = new Set(favorites.includes("weekly-trend") ? [byId("weekly-metric").value] : [])
    for (const id of favorites) {
      const series = favoriteSeries(id, widgets.get(id).title)
      const summary = chartIndicators.get(id)
      if (summary) {
        const latest = series?.values.findLast((point) => Number.isFinite(point.value))
        summary.name.textContent = series?.label ?? widgets.get(id).title
        summary.value.textContent = latest
          ? [number.format(latest.value), latest.unit].filter(Boolean).join(" ") : "—"
        summary.meta.textContent = latest
          ? formatDate(latest.day + "T00:00:00Z", weeklyDate) : "No readings in this period"
      }
      if (!series || id === "weekly-trend" || charted.has(series.key)) continue
      charted.add(series.key)
      cards.push(createFavoriteTrend(series))
    }
    generatedTrends.replaceChildren(...cards)
    trendSection.hidden = cards.length === 0 && !favorites.includes("weekly-trend")
  }

  function renderFavorites() {
    restoreWidgets()
    const overview = currentView === routes.get("overview")
    if (overview) {
      for (const id of favorites) {
        const { node, inList, title } = widgets.get(id)
        if (id === "weekly-trend" || id === "weight-trend") {
          mount.append(createChartIndicator(id, title))
          if (id === "weekly-trend") trends.append(node)
        } else if (inList) {
          const list = document.createElement("dl")
          list.className = "favorite-metric"
          list.append(node)
          mount.append(list)
        } else {
          mount.append(node)
        }
      }
    }
    latestSection.hidden = !favorites.length
    byId("favorite-empty").hidden = favorites.length > 0
    updateControls()
    updateButtons()
    updateOverviewTrends()
    showVitals(currentView)
    showPlanComparison(currentView)
  }

  // Refresh stays in reach on every view; only the date controls come and go. Goal rings and
  // the body explorer's daily rows follow the activity date, as do the dated views.
  function updateControls() {
    const overview = currentView === routes.get("overview")
    const hasGoals = overview && activeGoals(lastStatus).length > 0
    const dated = ["sleep", "training", "body-composition"].includes(currentView.dataset.healthView)
    const needsDate = dated || hasGoals || (overview && favorites.some(
      (id) => widgets.get(id).node.hasAttribute("data-favorite-calendar") || favoriteSeries(id),
    ))
    byId("health-date-controls").hidden = !needsDate
  }

  function showView({ scroll = false, focus = false } = {}) {
    const fragment = location.hash.slice(1)
    if (scroll && fragment === "health-main") return
    const previousView = currentView
    currentView = fragments.get(fragment) ?? routes.get("overview")
    for (const view of views) view.hidden = view !== currentView
    const key = currentView.dataset.healthView
    const heading = byId("health-view-title")
    setText(heading, currentView.dataset.viewTitle)
    document.title = currentView.dataset.viewTitle + " | Personal Health"
    for (const link of links) {
      if (link.getAttribute("href") === "/#" + key) link.setAttribute("aria-current", "page")
      else link.removeAttribute("aria-current")
    }
    renderFavorites()
    const target = fragment !== key && document.getElementById(fragment)
    // The browser cannot move focus into a view that was hidden when the link was followed, so
    // a change of view starts at its heading. A jump within the same view is left to the browser.
    if (focus && (currentView !== previousView || !target)) heading.focus({ preventScroll: true })
    if (scroll) {
      if (target) target.scrollIntoView()
      else window.scrollTo(0, 0)
    }
  }

  favorites = savedFavorites()
  const initialScroll = Boolean(location.hash) && location.hash !== "#health-main"
  showView({ scroll: initialScroll })
  // The browser applies its own fragment scroll after this deferred script has run, which lands
  // part-way down a view that was hidden at the time. Repeat the scroll once loading has finished.
  if (initialScroll && document.readyState !== "complete") {
    window.addEventListener("load", () => showView({ scroll: true }), { once: true })
  }
  document.querySelector('.health-skip-link[href="#health-main"]')?.addEventListener("click", (event) => {
    event.preventDefault()
    byId("health-main").focus()
  })
  window.addEventListener("hashchange", () => showView({ scroll: true, focus: true }))
  updateFavoriteTrends = updateOverviewTrends
  updateOverviewControls = updateControls
  window.addEventListener("storage", (event) => {
    if (event.key !== storageKey) return
    favorites = savedFavorites()
    renderFavorites()
  })
}

// ----- Apple vitals (EXT-09) -------------------------------------------------------------------
// vitals_ui.js is fetched the first time the view on screen holds a vitals element (a card, a
// History disclosure, the sleep stages, the Units panel) or the body explorer, so a view that
// never shows one makes no vitals request. These hooks are all it reads from this page.
let vitalsScript = null
const vitalsHooks = {
  timezone,
  storage,
  day: () => shownDaily?.day ?? "",
  today: () => localDay(Date.now()),
  view: () => document.querySelector("[data-health-view]:not([hidden])"),
  changed: () => renderRegion(),
}

function showVitals(view) {
  if (!view?.querySelector("[data-vitals], #region-panel")) return
  if (vitals) {
    vitals.viewShown(view)
    return
  }
  if (vitalsScript) return
  vitalsScript = document.createElement("script")
  vitalsScript.src = "/vitals.js"
  vitalsScript.addEventListener("load", () => {
    vitals = window.HealthVitals?.start(vitalsHooks) ?? null
    vitals?.viewShown()
  })
  document.head.append(vitalsScript)
}

// ----- Planned and recorded training, by week (EXT-22; HEALTH_RECORD_EXTENSIONS.md 7.2, 7.3) ---
// The Training view's card below Imported daily activity. Planned and recorded counts and
// minutes are plain text side by side: no ticks, crosses, progress bars, ratios, streaks,
// per-day colours or difference figures (P-1). A table on a wide card; on a narrow one a
// "Planned" block, then a "Recorded" block. It loads when the Training view is first shown, and
// again after a new upload, a new day, Refresh or a storage retry. Without the route (404) the
// card is hidden.
const comparisonRoute = "/v1/training/plan-comparison"
const comparisonWeeks = 8
const comparisonNouns = {
  run: ["run", "runs"],
  walk: ["walk", "walks"],
  cycle: ["cycling session", "cycling sessions"],
  swim: ["swim", "swims"],
  strength: ["strength session", "strength sessions"],
  hiit: ["HIIT session", "HIIT sessions"],
  yoga: ["yoga session", "yoga sessions"],
  sport: ["sport session", "sport sessions"],
  other: ["other session", "other sessions"],
}
const comparisonStates = new Set(["recorded", "none_recorded", "no_data"])
const comparisonDay = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" })
const comparisonStart = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", timeZone: "UTC" })
const comparisonStartYear = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" })
const comparison = {
  data: null,
  raw: "",
  // The status key ([last upload, day]) the weeks were loaded for; null until the first status.
  key: null,
  stale: true,
  // The last load failed: showing the view again, Refresh or a new upload tries again.
  failed: false,
  loading: false,
  again: false,
  missing: false,
}

function comparisonNoun(type, count) {
  const nouns = Object.hasOwn(comparisonNouns, type) ? comparisonNouns[type] : comparisonNouns.other
  return count === 1 ? nouns[0] : nouns[1]
}

function comparisonLabel(type) {
  const plural = comparisonNoun(type, 2)
  return plural[0].toUpperCase() + plural.slice(1)
}

// Minutes may be fractional; they are rounded only here, for display.
function comparisonMinutes(value) {
  if (!Number.isFinite(value) || value < 0) return ""
  const rounded = Math.round(value)
  return rounded === 0 && value > 0 ? "under 1 min" : number.format(rounded) + " min"
}

function comparisonEntries(value) {
  return plainObject(value)
    ? Object.entries(value).filter(([, entry]) => plainObject(entry) && Number.isInteger(entry.count) && entry.count >= 0)
    : []
}

function comparisonDays(week) {
  return week.days.filter((day) => plainObject(day) && isoDay.test(day.date ?? ""))
}

function comparisonItems(day) {
  return Array.isArray(day.recorded) ? day.recorded.filter((item) => plainObject(item) && typeof item.type === "string") : []
}

// Recorded workouts without a duration, by type: their minutes are unknown, never 0.
function comparisonUntimed(week) {
  const untimed = new Map()
  for (const day of comparisonDays(week)) {
    for (const item of comparisonItems(day)) {
      if (!Number.isFinite(item.minutes)) untimed.set(item.type, (untimed.get(item.type) ?? 0) + 1)
    }
  }
  return untimed
}

function comparisonPlanned(entry) {
  const minutes = comparisonMinutes(entry.minutes)
  return number.format(entry.count) + (minutes ? " · " + minutes : "")
}

function comparisonRecorded(type, entry, untimed, withNoun) {
  const missing = Math.min(entry.count, untimed.get(type) ?? 0)
  const head = number.format(entry.count) + (withNoun ? " " + comparisonNoun(type, entry.count) : "")
  if (missing === entry.count) return head + " · time not recorded"
  const minutes = comparisonMinutes(entry.minutes)
  return head + (minutes ? " · " + minutes : "") + (missing ? " (" + number.format(missing) + " with no time recorded)" : "")
}

function comparisonWeekTitle(week) {
  const sameYear = week.start.slice(0, 4) === localDay(Date.now()).slice(0, 4)
  return "Week of " + (sameYear ? comparisonStart : comparisonStartYear).format(utcDate(week.start)) +
    (week.complete === false ? " (so far)" : "")
}

// OD4: a week before the first saved plan is compared with that plan, and says so.
function comparisonBasis(plan, zone) {
  const saved = typeof plan.saved_at === "string" ? new Date(plan.saved_at) : null
  let day = ""
  if (saved && Number.isFinite(saved.getTime())) {
    const options = { day: "numeric", month: "short", year: "numeric" }
    try {
      day = new Intl.DateTimeFormat(undefined, { ...options, timeZone: zone }).format(saved)
    } catch {
      day = new Intl.DateTimeFormat(undefined, options).format(saved)
    }
  }
  return day
    ? "Compared with the plan saved on " + day + "; your plan may have been different then."
    : "Compared with the earliest saved plan; your plan may have been different then."
}

// Rows shared by the table and the blocks. `planned` or `recorded` is null where a note covers
// the column, "" where nothing applies and true for none recorded in a week with data.
function comparisonModel(week) {
  const plan = plainObject(week.plan) ? week.plan : null
  const recorded = plainObject(week.recorded) ? week.recorded : {}
  const state = comparisonStates.has(recorded.state) ? recorded.state : ""
  const byType = new Map(state === "recorded" ? comparisonEntries(recorded.by_type) : [])
  const untimed = comparisonUntimed(week)
  const sessions = plan ? comparisonEntries(plan.sessions).filter(([type]) => type !== "rest") : []
  const covered = state !== "recorded" && state !== "none_recorded"
  const rows = sessions.map(([type, entry]) => ({
    label: comparisonLabel(type),
    planned: comparisonPlanned(entry),
    recorded: covered ? null : byType.has(type) ? comparisonRecorded(type, byType.get(type), untimed, false) : true,
  }))
  const unplanned = [...byType].filter(([type]) => !sessions.some(([planned]) => planned === type))
  if (plan && unplanned.length) {
    rows.push({
      label: "Not in the plan",
      planned: "",
      recorded: unplanned.map(([type, entry]) => comparisonRecorded(type, entry, untimed, true)).join(", "),
    })
  }
  if (!plan) {
    for (const [type, entry] of unplanned) {
      rows.push({ label: comparisonLabel(type), planned: null, recorded: comparisonRecorded(type, entry, untimed, false) })
    }
  }
  if (plan && Number.isInteger(plan.rest_days) && plan.rest_days >= 0) {
    rows.push({ label: "Rest days planned", planned: number.format(plan.rest_days), recorded: covered ? null : "", rest: true })
  }
  const soFar = week.complete === false ? " so far" : ""
  return {
    plan,
    state,
    rows,
    plannedNote: plan ? "" : "No weekly training plan saved",
    recordedNote: state === "no_data" ? "No data synced for this week"
      : covered ? "Recorded workouts are not available for this week" : "",
    noneNote: state === "none_recorded" ? "No workouts recorded" + soFar : "",
  }
}

function comparisonText(tag, className, text) {
  const node = document.createElement(tag)
  if (className) node.className = className
  node.textContent = text
  return node
}

// "—" for none recorded in a week with data; screen readers hear the words.
function comparisonNone() {
  const none = comparisonText("span", "plan-none", "")
  const mark = comparisonText("span", "", "—")
  mark.setAttribute("aria-hidden", "true")
  none.append(mark, comparisonText("span", "visually-hidden", "None recorded"))
  return none
}

function comparisonCell(value) {
  const cell = document.createElement("td")
  if (value === true) cell.append(comparisonNone())
  else cell.textContent = value
  return cell
}

function comparisonTable(model, title) {
  const table = document.createElement("table")
  table.className = "plan-week-table"
  const caption = comparisonText("caption", "visually-hidden", title + ": planned and recorded sessions")
  const head = document.createElement("thead")
  const headRow = document.createElement("tr")
  const typeHead = comparisonText("th", "", "")
  typeHead.append(comparisonText("span", "visually-hidden", "Session type"))
  for (const node of [typeHead, comparisonText("th", "", "Planned"), comparisonText("th", "", "Recorded")]) {
    node.scope = "col"
    headRow.append(node)
  }
  head.append(headRow)
  const body = document.createElement("tbody")
  model.rows.forEach((row, index) => {
    const line = document.createElement("tr")
    const label = comparisonText("th", "", row.label)
    label.scope = "row"
    line.append(label)
    for (const [value, note] of [[row.planned, model.plannedNote], [row.recorded, model.recordedNote]]) {
      if (value !== null) line.append(comparisonCell(value))
      else if (index === 0) {
        // One note covers the whole column, so missing never reads as a column of zeros.
        const cell = comparisonText("td", "plan-missing", note)
        cell.rowSpan = model.rows.length
        line.append(cell)
      }
    }
    body.append(line)
  })
  table.append(caption, head, body)
  return table
}

function comparisonList(rows, key) {
  const list = document.createElement("dl")
  for (const row of rows) {
    const pair = document.createElement("div")
    const value = document.createElement("dd")
    if (row[key] === true) value.append(comparisonNone())
    else value.textContent = row[key]
    pair.append(comparisonText("dt", "", row.label), value)
    list.append(pair)
  }
  return list
}

function comparisonBlocks(model) {
  const blocks = comparisonText("div", "plan-week-blocks", "")
  const planned = comparisonText("div", "plan-week-block", "")
  planned.append(comparisonText("h4", "", "Planned"))
  planned.append(model.plan
    ? comparisonList(model.rows.filter((row) => row.planned), "planned")
    : comparisonText("p", "plan-missing", model.plannedNote))
  const recorded = comparisonText("div", "plan-week-block", "")
  recorded.append(comparisonText("h4", "", "Recorded"))
  if (model.recordedNote) recorded.append(comparisonText("p", "plan-missing", model.recordedNote))
  else if (model.noneNote) recorded.append(comparisonText("p", "", model.noneNote))
  else recorded.append(comparisonList(model.rows.filter((row) => !row.rest), "recorded"))
  blocks.append(planned, recorded)
  return blocks
}

function comparisonPlannedDay(planned) {
  if (!plainObject(planned) || !Object.hasOwn(sessionNames, planned.type)) return "No session planned"
  if (planned.type === "rest") return "Rest"
  const minutes = comparisonMinutes(planned.minutes)
  return sessionNames[planned.type] + (minutes ? " " + minutes : "")
}

function comparisonRecordedDay(items, state, line) {
  if (state === "no_data") {
    line.append(comparisonText("span", "plan-missing", "No data synced"))
    return
  }
  if (!state) {
    line.append(comparisonText("span", "plan-missing", "Not available"))
    return
  }
  if (!items.length) {
    line.append("None recorded")
    return
  }
  items.forEach((item, index) => {
    if (index) line.append(", ")
    const name = Object.hasOwn(sessionNames, item.type) && item.type !== "rest" ? sessionNames[item.type] : sessionNames.other
    const minutes = comparisonMinutes(item.minutes)
    const text = name + " " + (minutes || "(time not recorded)")
    // Only a well-formed ref becomes a link to the workout's own page.
    if (typeof item.ref === "string" && workoutRefPattern.test(item.ref)) {
      const link = comparisonText("a", "", text)
      link.href = "/training/workouts/" + item.ref
      line.append(link)
    } else {
      line.append(text)
    }
  })
}

function comparisonDayList(week, model, title, open) {
  const details = document.createElement("details")
  details.className = "plan-week-days"
  details.open = open
  const summary = comparisonText("summary", "", "Days")
  summary.append(comparisonText("span", "visually-hidden", ", " + title))
  const list = document.createElement("ul")
  const today = localDay(Date.now())
  for (const day of comparisonDays(week)) {
    const future = Boolean(today) && day.date > today
    if (future && !model.plan) continue
    const item = document.createElement("li")
    item.append(comparisonText("span", "plan-day-date", comparisonDay.format(utcDate(day.date))))
    if (model.plan) {
      const planned = comparisonText("span", "plan-day-line", "")
      planned.append(comparisonText("span", "plan-day-label", "Planned "), comparisonPlannedDay(day.planned))
      item.append(planned)
    }
    // Days still to come this week have nothing recorded yet, so they show the plan only.
    if (!future) {
      const recorded = comparisonText("span", "plan-day-line", "")
      recorded.append(comparisonText("span", "plan-day-label", "Recorded "))
      comparisonRecordedDay(comparisonItems(day), model.state, recorded)
      item.append(recorded)
    }
    list.append(item)
  }
  details.append(summary, list)
  return details
}

function comparisonWeek(week, zone, open) {
  const model = comparisonModel(week)
  const title = comparisonWeekTitle(week)
  const article = document.createElement("article")
  article.className = "plan-week" + (model.rows.length ? "" : " plan-week-plain")
  article.dataset.week = week.start
  article.append(comparisonText("h3", "", title))
  if (model.plan?.basis === "earliest_saved") {
    article.append(comparisonText("p", "plan-week-basis", comparisonBasis(model.plan, zone)))
  }
  if (model.rows.length) article.append(comparisonTable(model, title))
  article.append(comparisonBlocks(model), comparisonDayList(week, model, title, open))
  return article
}

function renderPlanComparison() {
  const mount = byId("plan-comparison-weeks")
  const open = new Set([...mount.querySelectorAll(".plan-week-days[open]")].map((node) => node.closest("[data-week]")?.dataset.week))
  const hadFocus = mount.contains(document.activeElement)
  const focusedWeek = hadFocus ? document.activeElement.closest("[data-week]")?.dataset.week : ""
  const weeks = comparison.data.weeks.filter((week) => plainObject(week) && isoDay.test(week.start ?? "") && Array.isArray(week.days))
  const zone = typeof comparison.data.zone === "string" ? comparison.data.zone : undefined
  mount.replaceChildren(...weeks.map((week) => comparisonWeek(week, zone, open.has(week.start))))
  setLoadLine(byId("plan-comparison-status"), weeks.length ? "" : "No weeks to show.", false)
  if (hadFocus) {
    const same = [...mount.querySelectorAll(".plan-week")].find((node) => node.dataset.week === focusedWeek)
    if (same) same.querySelector("summary").focus()
    else focusHeading("plan-comparison-title")
  }
}

async function fetchPlanComparison() {
  const query = new URLSearchParams({ timezone, weeks: String(comparisonWeeks) })
  const response = await fetch(comparisonRoute + "?" + query, {
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(15000),
  })
  if (response.status === 404) return { missing: true }
  if (!response.ok) {
    const reason = await storage.report(response)
    // A 503 without a storage reason: a saved plan or workout could not be read on this PC.
    return { failed: true, storage: Boolean(reason), unreadable: !reason && response.status === 503 }
  }
  storage.recovered()
  const raw = await response.text()
  const data = JSON.parse(raw)
  if (!plainObject(data) || data.schema_version !== 1 || !Array.isArray(data.weeks)) throw new Error("Plan comparison unreadable")
  return { raw, data }
}

async function loadPlanComparison() {
  if (comparison.missing) return
  if (comparison.loading) {
    comparison.again = true
    return
  }
  comparison.loading = true
  comparison.stale = false
  const mount = byId("plan-comparison-weeks")
  const status = byId("plan-comparison-status")
  mount.setAttribute("aria-busy", "true")
  // A retry after a failure keeps the failure line until it has an answer, so the live region
  // does not flicker between the two.
  if (!comparison.data && !comparison.failed) setLoadLine(status, "Loading planned and recorded training…", false)
  let outcome
  try {
    outcome = await fetchPlanComparison()
  } catch {
    outcome = { failed: true, storage: false, unreadable: false }
  }
  comparison.loading = false
  mount.removeAttribute("aria-busy")
  if (outcome.missing) {
    comparison.missing = true
    setLoadLine(status, "", false)
    byId("plan-comparison").hidden = true
    return
  }
  comparison.failed = Boolean(outcome.failed)
  if (outcome.failed) {
    const text = comparison.data
      ? "Could not refresh planned and recorded training. Showing the weeks loaded earlier."
      : outcome.unreadable
        ? "Planned and recorded training could not be read on this PC."
        : "Could not load planned and recorded training. Use Refresh to try again."
    setLoadLine(status, text, outcome.storage)
    status.toggleAttribute("data-not-loaded", true)
  } else {
    status.removeAttribute("data-not-loaded")
    if (outcome.raw !== comparison.raw) {
      comparison.raw = outcome.raw
      comparison.data = outcome.data
      renderPlanComparison()
    } else {
      setLoadLine(status, comparison.data.weeks.length ? "" : "No weeks to show.", false)
    }
  }
  if (comparison.again) {
    comparison.again = false
    if (comparisonShown()) loadPlanComparison()
  }
}

function comparisonShown() {
  const section = byId("plan-comparison")
  return Boolean(section) && !comparison.missing && section.closest("[data-health-view]")?.hidden === false
}

// Called whenever a view is shown.
function showPlanComparison(view) {
  if ((comparison.stale || comparison.failed) && view?.contains(byId("plan-comparison"))) loadPlanComparison()
}

// Called after every status refresh: a new upload or a new day makes the weeks stale.
function planComparisonRefreshed(status) {
  const key = [status.last_upload ?? "", localDay(Date.now())].join("|")
  if (comparison.key !== null && key !== comparison.key) comparison.stale = true
  comparison.key = key
  if (comparison.stale && comparisonShown()) loadPlanComparison()
}

window.setInterval(() => {
  if (!document.hidden) refresh()
}, 60000)
createCategoryCards()
initializeHealthViews()
initializeGoalPlan()
initializeBody()
refresh()
refreshLabSummary()
