"use strict"

// Workout detail page (TRAINING-09, design sections 5.3-5.5). One workout from
// GET /v1/training/workouts/{ref}. Everything is built with createElement and textContent.
// Missing values read "Not recorded" in muted text; a recorded zero is an ordinary value.
// Colour shows the category only, never a judgement. There is no download link (M4).

const refPattern = /^[0-9a-f]{32}$/
const pagePattern = /^\/training\/workouts\/([0-9a-f]{32})$/
const timezone = new Intl.DateTimeFormat().resolvedOptions().timeZone
const svgNamespace = "http://www.w3.org/2000/svg"

const dayFormat = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: timezone })
const clockFormat = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", timeZone: timezone })
const savedFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: timezone })
const whole = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 })
const oneDecimal = new Intl.NumberFormat(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 })
const twoDecimals = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const plain = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 })

const places = { indoor: "Indoor", pool: "Pool", open_water: "Open water" }
const footActivities = new Set(["running", "walking", "hiking"])
const cycleActivities = new Set(["cycling", "indoor_cycling"])
const swimActivities = new Set(["swim_pool", "swim_open_water"])
// Activities that move over a distance, so a missing route or pace is worth saying.
const distanceActivities = new Set(["running", "walking", "hiking", "cycling", "swim_open_water", "rowing"])
const basisText = {
  recorded: "Recorded",
  calculated: "Calculated from distance and moving time",
  estimated: "Estimated by Health Auto Export",
}
// Basis lines used only by summary tiles.
const tileBasisText = {
  span: "From start to end, including pauses",
  from_speed: "Calculated from the recorded average speed",
}
// Below this speed a pace is not drawn: it would stretch the axis without showing movement.
// Swims are slower, so their limit is lower (8:20 per 100 m instead of 33:20 per km).
const slowestPaceSpeed = 0.5
const slowestSwimSpeed = 0.2
// The map notice (design section 4.3). In ask mode nothing loads until Show map is pressed.
const noticeDetail = ", which sees each request. It receives your IP address, browser details, the time and the map area shown, but not the route line or any health data. At the default zoom limit that area is a block a few kilometres across. Repeated views of routes near home can show roughly where home is, within about 0.5–1 km."
const noticeText = {
  auto: "Map images for this area load from OpenStreetMap" + noticeDetail,
  ask: "When you choose Show map, map images for this area load from OpenStreetMap" + noticeDetail,
}

const page = { ref: "", payload: null, charts: [], map: null, loading: false }
const pageTitle = "Workout | Personal Health"

function byId(id) {
  return document.getElementById(id)
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text
}

function element(tag, className, text) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (text !== undefined) node.textContent = text
  return node
}

function svgNode(tag, attributes = {}) {
  const node = document.createElementNS(svgNamespace, tag)
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value))
  return node
}

function isObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value)
}

// A paragraph with **bold** setting names, built without markup strings.
function richParagraph(className, parts) {
  const paragraph = element("p", className)
  for (const part of parts) paragraph.append(Array.isArray(part) ? element("strong", "", part[0]) : part)
  return paragraph
}

function clock(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return ""
  const total = Math.round(seconds)
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  const rest = String(total % 60).padStart(2, "0")
  return hours ? hours + ":" + String(minutes).padStart(2, "0") + ":" + rest : minutes + ":" + rest
}

// "10 min", "3 min 9 s" or "45 s": a length of time, never read as a time of day.
function minutesText(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return ""
  const total = Math.round(seconds)
  const minutes = Math.floor(total / 60)
  const rest = total % 60
  if (!minutes) return rest + " s"
  return minutes + " min" + (rest ? " " + rest + " s" : "")
}

function distanceText(metres) {
  if (!Number.isFinite(metres) || metres < 0) return null
  return metres >= 1000 ? { value: twoDecimals.format(metres / 1000), unit: "km" } : { value: whole.format(metres), unit: "m" }
}

function paceText(metresPerSecond, per) {
  if (!Number.isFinite(metresPerSecond) || metresPerSecond <= 0) return null
  return { value: clock(per / metresPerSecond), unit: per === 1000 ? "/km" : "/100 m" }
}

// A summary quantity: null when not recorded. A unit the server did not convert is shown with
// the label received, or says it was not converted.
function quantity(field) {
  const item = page.payload?.summary?.[field]
  if (!isObject(item) || !Number.isFinite(item.value) || (item.value < 0 && field !== "temperature")) return null
  return item
}

function receivedUnit(field, item) {
  const labels = page.payload?.unit_labels
  const label = typeof item.unit === "string" && item.unit.trim() ? item.unit : isObject(labels) && typeof labels[field] === "string" ? labels[field] : ""
  return label.trim().slice(0, 40)
}

function detailText(field) {
  const value = page.payload?.summary?.[field] ?? page.payload?.text?.[field]
  return typeof value === "string" && value.trim() ? value.trim().slice(0, 200) : null
}

// Tile definitions: each returns { value, unit, basis } or null when not recorded.
const tileReaders = {
  duration: { label: "Duration", read: () => {
    const seconds = page.payload.duration_seconds
    return Number.isFinite(seconds) && seconds >= 0 ? { value: clock(seconds), unit: "", basis: "recorded" } : null
  } },
  elapsed: { label: "Elapsed time", read: () => {
    const seconds = page.payload.elapsed_seconds
    return Number.isFinite(seconds) && seconds >= 0 ? { value: clock(seconds), unit: "", basis: "span" } : null
  } },
  distance: { label: "Distance", read: () => measured("distance", "m", (v) => distanceText(v)) },
  avg_pace: { label: "Average pace", read: () => speedBased(1000) },
  pace_100: { label: "Pace per 100 m", read: () => speedBased(100) },
  avg_speed: { label: "Average speed", read: () => measured("avg_speed", "m/s", (v) => ({ value: oneDecimal.format(v * 3.6), unit: "km/h" })) },
  max_speed: { label: "Maximum speed", read: () => measured("max_speed", "m/s", (v) => ({ value: oneDecimal.format(v * 3.6), unit: "km/h" })) },
  active_energy: { label: "Active energy", read: () => measured("active_energy", "kcal", (v) => ({ value: whole.format(v), unit: "kcal" })) },
  total_energy: { label: "Total energy", read: () => measured("total_energy", "kcal", (v) => ({ value: whole.format(v), unit: "kcal" })) },
  avg_heart_rate: { label: "Average heart rate", read: () => measured("avg_heart_rate", "bpm", (v) => ({ value: whole.format(v), unit: "bpm" })) },
  max_heart_rate: { label: "Maximum heart rate", read: () => measured("max_heart_rate", "bpm", (v) => ({ value: whole.format(v), unit: "bpm" })) },
  elevation_gain: { label: "Elevation gain", read: () => measured("elevation_gain", "m", (v) => ({ value: whole.format(v), unit: "m" })) },
  elevation_loss: { label: "Elevation loss", read: () => measured("elevation_loss", "m", (v) => ({ value: whole.format(v), unit: "m" })) },
  lap_length: { label: "Lap length", read: () => measured("lap_length", "m", (v) => ({ value: whole.format(v), unit: "m" })) },
  temperature: { label: "Temperature", read: () => measured("temperature", "degC", (v) => ({ value: oneDecimal.format(v), unit: "°C" })) },
  total_strokes: { label: "Strokes", read: () => asReceived("total_strokes") },
  step_cadence: { label: "Cadence", read: () => asReceived("step_cadence") },
  swim_cadence: { label: "Stroke rate", read: () => asReceived("swim_cadence") },
  flights_climbed: { label: "Flights climbed", read: () => asReceived("flights_climbed") },
  humidity: { label: "Humidity", read: () => asReceived("humidity") },
  intensity: { label: "Intensity", read: () => asReceived("intensity") },
  swolf: { label: "SWOLF", read: () => asReceived("swolf") },
  effort_score: { label: "Effort score as recorded by Apple", read: () => asReceived("effort_score") },
  estimated_effort_score: { label: "Estimated effort score as recorded by Apple", read: () => asReceived("estimated_effort_score") },
  stroke_style: { label: "Stroke style", read: () => textTile("stroke_style") },
  salinity: { label: "Water", read: () => textTile("salinity") },
}

function measured(field, unit, format) {
  const item = quantity(field)
  if (!item) return null
  if (item.converted === false || item.unit !== unit) return asReceived(field)
  const shown = format(item.value)
  return shown ? { ...shown, basis: item.basis } : null
}

function asReceived(field) {
  const item = quantity(field)
  if (!item) return null
  if (item.converted === false || item.unit === null) {
    const label = receivedUnit(field, item)
    return { value: plain.format(item.value), unit: label === "count" ? "" : label, basis: item.basis, note: label ? "Unit as received" : "Unit not converted" }
  }
  return { value: plain.format(item.value), unit: typeof item.unit === "string" ? item.unit : "", basis: item.basis }
}

function speedBased(per) {
  const item = quantity("avg_speed")
  if (!item || item.converted === false || item.unit !== "m/s") return null
  // The pace itself is worked out here from the average speed.
  const basis = item.basis === "recorded" ? "from_speed" : item.basis
  const pace = paceText(item.value, per)
  if (!pace) return { value: "—", unit: "", basis, note: "Speed recorded as 0" }
  return { ...pace, basis }
}

function textTile(field) {
  const text = detailText(field)
  return text ? { value: text, unit: "", basis: "recorded", text: true } : null
}

function activityGroup(activity) {
  if (footActivities.has(activity)) return "foot"
  if (cycleActivities.has(activity)) return "cycle"
  if (swimActivities.has(activity)) return "swim"
  return "other"
}

const coreTiles = {
  foot: ["duration", "distance", "avg_pace", "active_energy", "avg_heart_rate", "elevation_gain"],
  cycle: ["duration", "distance", "avg_speed", "active_energy", "avg_heart_rate", "elevation_gain"],
  swim: ["duration", "distance", "pace_100", "total_strokes", "lap_length"],
  other: ["duration", "active_energy", "avg_heart_rate", "max_heart_rate"],
}
const optionalTiles = [
  "distance", "avg_speed", "elevation_gain", "elevation_loss", "max_speed", "total_energy", "avg_heart_rate",
  "max_heart_rate", "step_cadence", "swim_cadence", "flights_climbed", "temperature", "humidity", "intensity",
  "effort_score", "estimated_effort_score", "stroke_style", "swolf", "salinity", "elapsed",
]

function renderTiles() {
  const group = activityGroup(page.payload.activity)
  // Without prepared details only the duration is known; other values are not shown as
  // "Not recorded", because they may have been recorded.
  const prepared = isObject(page.payload.summary)
  const keys = prepared ? [...coreTiles[group]] : ["duration"]
  for (const key of prepared ? optionalTiles : []) {
    if (keys.includes(key)) continue
    // Pace already shows the average speed for foot and swimming workouts.
    if (key === "avg_speed" && (group === "foot" || group === "swim")) continue
    if (key === "elapsed" && !(page.payload.elapsed_seconds > page.payload.duration_seconds)) continue
    if (tileReaders[key].read()) keys.push(key)
  }
  const tiles = keys.map((key) => {
    const { label, read } = tileReaders[key]
    const reading = read()
    const tile = element("div", "workout-tile")
    tile.dataset.tile = key
    const term = element("dt", "", label)
    const value = element("dd", "workout-tile-value")
    if (!reading) {
      tile.classList.add("is-missing")
      value.append(element("span", "workout-tile-dash", "—"), element("span", "workout-missing", "Not recorded"))
      value.firstChild.setAttribute("aria-hidden", "true")
      tile.append(term, value)
      return tile
    }
    const strong = element("strong", reading.text ? "workout-tile-text" : "", reading.value)
    value.append(strong)
    if (reading.unit) value.append(" ", element("small", "", reading.unit))
    const basis = element("dd", "workout-tile-basis", tileBasisText[reading.basis] ?? basisText[reading.basis] ?? "Basis not stated")
    if (reading.note) basis.append(" · " + reading.note)
    tile.append(term, value, basis)
    return tile
  })
  byId("summary-tiles").replaceChildren(...tiles)
}

// ----- Header -----------------------------------------------------------------------------

function dateLine(start, end) {
  const from = typeof start === "string" ? new Date(start) : null
  if (!from || !Number.isFinite(from.getTime())) return "Date not recorded"
  const to = typeof end === "string" ? new Date(end) : null
  const day = dayFormat.format(from)
  if (!to || !Number.isFinite(to.getTime())) return day + " · " + clockFormat.format(from)
  const endDay = dayFormat.format(to)
  return endDay === day
    ? day + " · " + clockFormat.format(from) + "–" + clockFormat.format(to)
    : day + " · " + clockFormat.format(from) + " – " + endDay + " · " + clockFormat.format(to)
}

function sourceLine() {
  const source = typeof page.payload.source === "string" && page.payload.source.trim() ? page.payload.source.trim().slice(0, 200) : ""
  const format = page.payload.provenance?.format
  const imported = typeof format === "string" && format.startsWith("Health Auto Export") ? "Imported from Health Auto Export" : ""
  return [source ? "Recorded by " + source : "Source not named", imported].filter(Boolean).join(" · ")
}

function workoutName() {
  const name = page.payload.name
  return typeof name === "string" && name.trim() ? name.trim().slice(0, 200) : "Unnamed workout"
}

function renderHeader() {
  const payload = page.payload
  const name = workoutName()
  const title = byId("workout-title")
  title.replaceChildren(name)
  const place = places[payload.location]
  if (place) title.append(" ", element("span", "workout-place", place))
  // The document title stays fixed: a workout name never reaches the title, tab or history.
  if (document.title !== pageTitle) document.title = pageTitle
  const icons = window.HealthWorkoutIcons
  const chip = byId("workout-chip")
  const key = icons?.keys.includes(payload.activity) ? payload.activity : icons?.activityFor(payload.name)
  const glyph = icons ? icons.workoutIcon(key) : window.HealthTheme?.icon?.("activity")
  chip.replaceChildren(...(glyph ? [glyph] : []))
  const when = byId("workout-when")
  when.replaceChildren()
  const time = document.createElement("time")
  if (typeof payload.start === "string") time.dateTime = payload.start
  time.textContent = dateLine(payload.start, payload.end)
  when.append(time)
  setText(byId("workout-source"), sourceLine())
}

// ----- Charts -----------------------------------------------------------------------------

function niceStep(span, target) {
  const raw = span / Math.max(1, target)
  const power = 10 ** Math.floor(Math.log10(raw || 1))
  for (const factor of [1, 2, 2.5, 5, 10]) if (factor * power >= raw) return factor * power
  return 10 * power
}

function medianGap(times) {
  const gaps = []
  for (let index = 1; index < times.length; index += 1) gaps.push(times[index] - times[index - 1])
  gaps.sort((a, b) => a - b)
  return gaps.length ? gaps[Math.floor(gaps.length / 2)] : 60
}

// Splits points into runs: a gap longer than `gap` seconds, a pause between two points, or a
// point marked `breakBefore` (points left out before it) breaks the line. A gap is never
// drawn as zero.
function runsOf(points, gap, pauses = []) {
  const runs = []
  let run = []
  for (const point of points) {
    const previous = run[run.length - 1]
    if (previous && (point.breakBefore || point.t - previous.t > gap || pauses.some(([from, to]) => from < point.t && to > previous.t))) {
      runs.push(run)
      run = []
    }
    run.push(point)
  }
  if (run.length) runs.push(run)
  return runs
}

// Draws one line chart at the container's width. `points` are { t, v, low?, high? }.
function drawChart(spec) {
  const { mount, points, gap, pauses, category, format, xMax, zones, label } = spec
  const width = Math.max(240, Math.round(mount.clientWidth || 600))
  const height = 200
  const margin = { left: 46, right: 12, top: 10, bottom: 28 }
  const plotWidth = width - margin.left - margin.right
  const plotHeight = height - margin.top - margin.bottom
  const values = []
  for (const point of points) {
    values.push(point.v)
    if (Number.isFinite(point.low)) values.push(point.low)
    if (Number.isFinite(point.high)) values.push(point.high)
  }
  let low = Math.min(...values)
  let high = Math.max(...values)
  if (zones) {
    low = Math.min(low, zones.upper[0] - 10)
    high = Math.max(high, zones.upper[zones.upper.length - 1] + 5)
  }
  if (high - low < 1e-6) { low -= 1; high += 1 }
  const pad = (high - low) * 0.08
  low -= pad
  high += pad
  if (spec.floorZero && low < 0) low = 0
  const step = niceStep(high - low, 4)
  low = Math.floor(low / step) * step
  high = Math.ceil(high / step) * step
  const end = Math.max(xMax || 0, points[points.length - 1].t, 1)
  const x = (t) => margin.left + (t / end) * plotWidth
  const y = (v) => margin.top + (1 - (v - low) / (high - low)) * plotHeight

  const chart = svgNode("svg", { class: "workout-chart", viewBox: `0 0 ${width} ${height}`, width, height, role: "img", "aria-label": label })
  chart.dataset.category = category
  if (zones) {
    const edges = [low, ...zones.upper.filter((value) => value > low && value < high), high]
    for (let index = 0; index < edges.length - 1; index += 1) {
      const zoneNumber = zones.upper.filter((value) => value <= edges[index]).length + 1
      const top = y(edges[index + 1])
      const bottom = y(edges[index])
      chart.append(svgNode("rect", { x: margin.left, y: top, width: plotWidth, height: Math.max(0, bottom - top), class: zoneNumber % 2 ? "zone-odd" : "zone-even" }))
      if (bottom - top >= 14) {
        const text = svgNode("text", { x: margin.left + plotWidth - 4, y: top + 12, class: "zone-label", "text-anchor": "end" })
        text.textContent = "Zone " + zoneNumber
        chart.append(text)
      }
    }
  }
  for (let value = low; value <= high + step / 2; value += step) {
    chart.append(svgNode("line", { x1: margin.left, x2: margin.left + plotWidth, y1: y(value), y2: y(value), class: "grid" }))
    const text = svgNode("text", { x: margin.left - 6, y: y(value) + 4, "text-anchor": "end", class: "tick" })
    text.textContent = format(value)
    chart.append(text)
  }
  // Whole minutes on the time axis, or whole seconds for a series shorter than three minutes.
  const inSeconds = end < 180
  const unitSeconds = inSeconds ? 1 : 60
  const tickStep = Math.max(1, Math.round(niceStep(end / unitSeconds, Math.max(2, Math.floor(plotWidth / 80)))))
  for (let tick = 0; tick * unitSeconds <= end; tick += tickStep) {
    const text = svgNode("text", { x: x(tick * unitSeconds), y: height - 8, "text-anchor": tick === 0 ? "start" : "middle", class: "tick" })
    text.textContent = tick + (tick === 0 ? (inSeconds ? " s" : " min") : "")
    chart.append(text)
  }
  for (const [from, to] of pauses || []) {
    if (to <= 0 || from >= end) continue
    chart.append(svgNode("rect", { x: x(Math.max(0, from)), y: margin.top, width: Math.max(1, x(Math.min(end, to)) - x(Math.max(0, from))), height: plotHeight, class: "pause" }))
  }
  const runs = runsOf(points, gap, pauses)
  for (const run of runs) {
    const banded = run.filter((point) => Number.isFinite(point.low) && Number.isFinite(point.high))
    if (banded.length > 1) {
      const top = banded.map((point, index) => (index ? "L" : "M") + x(point.t).toFixed(1) + " " + y(point.high).toFixed(1)).join("")
      const bottom = [...banded].reverse().map((point) => "L" + x(point.t).toFixed(1) + " " + y(point.low).toFixed(1)).join("")
      chart.append(svgNode("path", { d: top + bottom + "Z", class: "band" }))
    }
  }
  for (const run of runs) {
    if (run.length === 1) {
      chart.append(svgNode("circle", { cx: x(run[0].t), cy: y(run[0].v), r: 2.5, class: "dot" }))
      continue
    }
    const d = run.map((point, index) => (index ? "L" : "M") + x(point.t).toFixed(1) + " " + y(point.v).toFixed(1)).join("")
    chart.append(svgNode("path", { d, class: "line" }))
  }
  mount.replaceChildren(chart)
}

function chartBlock(parent, spec) {
  const figure = element("figure", "workout-chart-figure")
  const mount = element("div", "workout-chart-mount")
  figure.append(mount)
  if (spec.caption) figure.append(element("figcaption", "hint", spec.caption))
  parent.append(figure)
  const entry = { ...spec, mount }
  page.charts.push(entry)
  drawChart(entry)
  return figure
}

function missingNote(parts) {
  return richParagraph("workout-missing-note", parts)
}

function heartPoints(series) {
  const points = []
  for (const point of Array.isArray(series?.points) ? series.points : []) {
    if (!Array.isArray(point) || !Number.isFinite(point[0]) || !Number.isFinite(point[1])) continue
    points.push({ t: point[0], v: point[1], low: Number.isFinite(point[2]) ? point[2] : null, high: Number.isFinite(point[3]) ? point[3] : null })
  }
  return points.sort((a, b) => a.t - b.t)
}

// How long one heart-rate reading counts for: the server's step, which is the median gap
// between readings from 1 s up to one minute. Zone times use the same step (design 3.2).
function readingStep(points) {
  const step = page.payload.series?.heart_rate_step_seconds
  if (Number.isFinite(step) && step > 0) return step
  return Math.min(60, Math.max(1, medianGap(points.map((point) => point.t))))
}

function groupingWords() {
  const grouping = page.payload.series?.grouping
  const basis = " (worked out from the spacing of the readings)"
  return grouping === "second" ? ", grouped by second" + basis : grouping === "minute" ? ", grouped by minute" + basis : ""
}

// "one minute", "one second" or "5 seconds": how long one reading counts for, in words.
function stepWords(seconds) {
  if (seconds >= 60) return "one minute"
  if (seconds <= 1) return "one second"
  return plain.format(seconds) + " seconds"
}

function readingsText(count) {
  return whole.format(count) + (count === 1 ? " reading" : " readings")
}

function validZones(zones, points) {
  if (!isObject(zones) || zones.source !== "profile" || !Array.isArray(zones.upper_bpm) || !points.length) return null
  const upper = zones.upper_bpm
  if (upper.length < 2 || upper.length > 7 || !upper.every((value, index) => Number.isInteger(value) && value > 0 && value <= 400 && (index === 0 || value > upper[index - 1]))) return null
  const seconds = Array.isArray(zones.seconds) && zones.seconds.length === upper.length + 1 && zones.seconds.every((value) => Number.isFinite(value) && value >= 0) ? zones.seconds : null
  const saved = typeof zones.updated_at === "string" ? new Date(zones.updated_at) : null
  return { upper, seconds, saved: saved && Number.isFinite(saved.getTime()) ? savedFormat.format(saved) : "" }
}

function renderZones(parent, zones, step) {
  const block = element("div", "workout-zones")
  const heading = element("h3", "", "Time in each zone")
  const note = element("p", "hint", "Zones from your Profile setting" + (zones.saved ? ", saved " + zones.saved : "") + ".")
  // How the times are counted, so a total below the workout time does not look like an error.
  const counting = element("p", "hint workout-zone-counting",
    "Each reading counts for up to " + stepWords(step) + ", in the zone of its average. " +
    "Time between readings longer than that counts in no zone, so the zones can add up to less than the workout time. " +
    "Readings taken while paused count too.")
  block.append(heading, note, counting)
  const list = element("ol", "workout-zone-list")
  const total = zones.seconds ? zones.seconds.reduce((sum, value) => sum + value, 0) : 0
  const bar = element("div", "workout-zone-bar")
  bar.setAttribute("aria-hidden", "true")
  for (let index = 0; index <= zones.upper.length; index += 1) {
    const from = index === 0 ? null : zones.upper[index - 1]
    const to = index < zones.upper.length ? zones.upper[index] : null
    // A reading equal to a limit counts in the lower zone, so ranges never overlap.
    const range = from === null ? "up to " + to + " bpm" : to === null ? "over " + from + " bpm" : "over " + from + ", up to " + to + " bpm"
    const item = element("li", index % 2 ? "zone-even" : "zone-odd")
    item.append(element("span", "workout-zone-name", "Zone " + (index + 1)), element("span", "workout-zone-range", range))
    const time = zones.seconds ? minutesText(zones.seconds[index]) : ""
    item.append(element("span", "workout-zone-time", time || "Not recorded"))
    if (!time) item.lastChild.classList.add("workout-missing")
    list.append(item)
    if (zones.seconds && total > 0 && zones.seconds[index] > 0) {
      const part = element("span", index % 2 ? "zone-even" : "zone-odd")
      part.style.flexGrow = String(zones.seconds[index])
      bar.append(part)
    }
  }
  if (zones.seconds && total > 0) block.append(bar)
  block.append(list)
  parent.append(block)
}

function renderHeart() {
  const body = byId("heart-body")
  body.replaceChildren()
  const series = page.payload.series?.heart_rate
  const points = heartPoints(series)
  if (!points.length) {
    body.append(missingNote(["No heart-rate readings during the workout were included. These are sent when ", ["Include Workout Metrics"], " is on."]))
  } else {
    const zones = validZones(page.payload.zones, points)
    const step = readingStep(points)
    const lowest = Math.min(...points.map((point) => point.v))
    const highest = Math.max(...points.map((point) => point.v))
    const banded = points.some((point) => point.low !== null && point.high !== null)
    const caption = readingsText(points.length) + groupingWords()
      + ". The line is the average" + (banded ? "; the shaded band runs from the lowest to the highest reading in each interval" : "")
      + ". Gaps in the readings are left as breaks."
    chartBlock(body, {
      // A gap longer than two reading steps is a break, never a line (design 3.2).
      points, gap: step * 2, pauses: [], category: "heart",
      format: (value) => whole.format(value), xMax: page.payload.elapsed_seconds ?? page.payload.duration_seconds,
      zones: zones ? { upper: zones.upper } : null, yLabel: "bpm",
      label: "Heart rate chart in beats per minute against elapsed time, " + readingsText(points.length) + " from " + whole.format(lowest) + " to " + whole.format(highest) + " bpm.",
      caption: "Beats per minute. " + caption,
    })
    if (zones) renderZones(body, zones, step)
    else {
      const hint = element("p", "hint workout-zone-hint", "You can enter your own heart-rate zones in ")
      const link = element("a", "", "Profile")
      link.href = "/profile#training"
      hint.append(link, " to see time in each zone.")
      body.append(hint)
    }
  }
  const recovery = heartPoints(page.payload.series?.heart_rate_recovery)
  if (recovery.length) {
    const first = recovery[0].t
    const shifted = recovery.map((point) => ({ ...point, t: point.t - first }))
    body.append(element("h3", "workout-subheading", "After the workout ended"))
    chartBlock(body, {
      points: shifted, gap: Math.max(2, medianGap(shifted.map((point) => point.t)) * 2), pauses: [], category: "heart",
      format: (value) => whole.format(value), xMax: shifted[shifted.length - 1].t,
      label: "Heart rate after the workout ended, " + readingsText(shifted.length) + ".",
      caption: "Beats per minute after the workout ended. " + readingsText(shifted.length) + ". Time is counted from the first reading after the workout ended.",
    })
  }
}

// A 30-second rolling median of route speed.
function smoothed(points) {
  const result = []
  let start = 0
  for (let index = 0; index < points.length; index += 1) {
    const t = points[index].t
    while (points[start].t < t - 15) start += 1
    const window = []
    for (let other = start; other < points.length && points[other].t <= t + 15; other += 1) window.push(points[other].v)
    window.sort((a, b) => a - b)
    result.push({ t, v: window[Math.floor(window.length / 2)] })
  }
  return result
}

function pairPoints(series) {
  const points = []
  for (const point of Array.isArray(series?.points) ? series.points : []) {
    if (Array.isArray(point) && Number.isFinite(point[0]) && Number.isFinite(point[1])) points.push({ t: point[0], v: point[1] })
  }
  return points.sort((a, b) => a.t - b.t)
}

function routePauses() {
  const pauses = page.payload.route?.pauses
  return Array.isArray(pauses) ? pauses.filter((pause) => Array.isArray(pause) && Number.isFinite(pause[0]) && Number.isFinite(pause[1])) : []
}

function hasRouteActivity() {
  return distanceActivities.has(page.payload.activity) && !["indoor", "pool"].includes(page.payload.location)
}

function renderPace() {
  const section = byId("pace-section")
  const body = byId("pace-body")
  body.replaceChildren()
  const group = activityGroup(page.payload.activity)
  const cycling = group === "cycle"
  setText(byId("pace-title"), cycling ? "Speed" : "Pace")
  const points = pairPoints(page.payload.series?.speed)
  if (!points.length || page.payload.series?.speed?.unit !== "m/s") {
    section.hidden = !hasRouteActivity()
    body.append(missingNote([group === "swim"
      ? "No pace per 100 m was included with this workout."
      : (cycling ? "Speed" : "Pace") + " comes from the route, and no route speed was included with this workout."]))
    return
  }
  section.hidden = false
  const smooth = smoothed(points)
  const gap = Math.max(10, medianGap(points.map((point) => point.t)) * 3)
  if (cycling) {
    chartBlock(body, {
      points: smooth.map((point) => ({ t: point.t, v: point.v * 3.6 })), gap, pauses: routePauses(), category: "activity",
      format: (value) => whole.format(value), xMax: page.payload.elapsed_seconds, floorZero: true,
      label: "Speed chart in kilometres per hour against elapsed time, smoothed.",
      caption: "Kilometres per hour, smoothed with a 30-second median. Pauses are shown as gaps.",
    })
    return
  }
  // Swims chart per 100 m, as their summary tile does; other activities per km.
  const swim = group === "swim"
  const per = swim ? 100 : 1000
  const slowest = swim ? slowestSwimSpeed : slowestPaceSpeed
  // Too-slow moments are left out, and the line breaks where they were, so a slow stretch is
  // never bridged as if the movement continued.
  const pace = []
  let skipped = false
  for (const point of smooth) {
    if (point.v < slowest) {
      skipped = true
      continue
    }
    pace.push({ t: point.t, v: per / point.v, breakBefore: skipped })
    skipped = false
  }
  if (!pace.length) {
    body.append(missingNote(["The route speed was too low throughout to draw a pace."]))
    return
  }
  const perText = swim ? "per 100 m" : "per kilometre"
  const openWater = page.payload.activity === "swim_open_water"
    ? " Open-water pace comes from GPS, which is less exact in water than on land."
    : ""
  chartBlock(body, {
    points: pace, gap, pauses: routePauses(), category: "activity",
    format: (value) => clock(value), xMax: page.payload.elapsed_seconds,
    label: "Pace chart in minutes " + perText + " against elapsed time, smoothed.",
    caption: "Minutes " + perText + ", smoothed with a 30-second median. Pauses are shown as gaps. Moments slower than "
      + clock(per / slowest) + (swim ? " per 100 m" : " per km") + " are not drawn, and the line breaks where they were left out." + openWater,
  })
}

function renderElevation() {
  const section = byId("elevation-section")
  const body = byId("elevation-body")
  body.replaceChildren()
  const points = pairPoints(page.payload.series?.elevation)
  if (!points.length || page.payload.series?.elevation?.unit !== "m") {
    section.hidden = !hasRouteActivity()
    body.append(missingNote(["No GPS altitude was included with this workout."]))
    return
  }
  section.hidden = false
  chartBlock(body, {
    points, gap: Math.max(10, medianGap(points.map((point) => point.t)) * 3), pauses: routePauses(), category: "neutral",
    format: (value) => whole.format(value), xMax: page.payload.elapsed_seconds,
    label: "Altitude chart in metres against elapsed time.",
    caption: "Metres. Altitude from GPS. It can differ from any elevation gain in the summary, which comes from the device.",
  })
}

function redrawCharts() {
  for (const chart of page.charts) if (chart.mount.isConnected) drawChart(chart)
  updateTableFocus()
}

// A table that scrolls sideways can be focused, so it can be scrolled with the keyboard.
function updateTableFocus() {
  for (const wrap of document.querySelectorAll(".workout-table-wrap")) {
    const scrolls = wrap.scrollWidth > wrap.clientWidth + 1
    if (scrolls && wrap.tabIndex !== 0) wrap.tabIndex = 0
    if (!scrolls && wrap.hasAttribute("tabindex") && wrap !== document.activeElement) wrap.removeAttribute("tabindex")
  }
}

// ----- Splits, segments, laps and events --------------------------------------------------

function basisCaption(rows, fallback) {
  const kinds = new Set(rows.map((row) => (Object.hasOwn(basisText, row.basis) ? row.basis : fallback)))
  return kinds.size === 1 ? basisText[[...kinds][0]] : "Mixed: see each row"
}

function cell(tag, text, missing = false) {
  return element(tag, missing ? "workout-missing" : "", text)
}

function table(caption, headers, rows) {
  const wrap = element("div", "workout-table-wrap")
  wrap.setAttribute("role", "region")
  wrap.setAttribute("aria-label", caption)
  const node = element("table", "workout-table")
  const head = element("thead")
  const headRow = element("tr")
  for (const header of headers) {
    const th = element("th", "", header)
    th.scope = "col"
    headRow.append(th)
  }
  head.append(headRow)
  const body = element("tbody")
  for (const row of rows) {
    const tr = element("tr")
    row.forEach((value, index) => {
      const missing = value === null
      const node = cell(index === 0 ? "th" : "td", missing ? "Not recorded" : value, missing)
      if (index === 0) node.scope = "row"
      tr.append(node)
    })
    body.append(tr)
  }
  node.append(head, body)
  wrap.append(node)
  return wrap
}

function rowPace(distance, seconds, cycling) {
  if (!Number.isFinite(distance) || !Number.isFinite(seconds) || distance <= 0 || seconds <= 0) return null
  if (cycling) return oneDecimal.format((distance / seconds) * 3.6) + " km/h"
  return clock((seconds / distance) * 1000) + " /km"
}

function distanceCell(metres) {
  const text = distanceText(metres)
  return text ? text.value + " " + text.unit : null
}

function heartCell(value) {
  return Number.isFinite(value) ? whole.format(value) + " bpm" : null
}

function renderSplits() {
  const body = byId("splits-body")
  body.replaceChildren()
  const cycling = activityGroup(page.payload.activity) === "cycle"
  const rows = (list) => (Array.isArray(list) ? list.filter(isObject) : [])
  const splits = rows(page.payload.splits)
  const segments = rows(page.payload.segments)
  const laps = rows(page.payload.laps)
  if (!splits.length && !segments.length && !laps.length) {
    body.append(missingNote(["No splits, segments or laps were included with this workout."]))
    return
  }
  const paceHeader = cycling ? "Speed" : "Pace"
  if (splits.length) {
    const block = element("div", "workout-table-block")
    block.append(element("h3", "", "Splits"), element("p", "hint", basisCaption(splits, "estimated") + ". "
      + (cycling ? "Speed" : "Pace") + " is calculated from distance and time."))
    const withHeart = splits.some((row) => Number.isFinite(row.avg_heart_rate))
    const mixed = new Set(splits.map((row) => row.basis)).size > 1
    const headers = ["Split", "Distance", "Time", paceHeader, ...(withHeart ? ["Avg heart rate"] : []), ...(mixed ? ["Basis"] : [])]
    block.append(table("Splits", headers, splits.map((row) => [
      (Number.isInteger(row.index) ? String(row.index) : "—") + (row.partial === true ? " (partial)" : ""),
      distanceCell(row.distance_m),
      Number.isFinite(row.duration_s) ? clock(row.duration_s) : null,
      rowPace(row.distance_m, row.duration_s, cycling),
      ...(withHeart ? [heartCell(row.avg_heart_rate)] : []),
      ...(mixed ? [basisText[row.basis] ?? basisText.estimated] : []),
    ])))
    body.append(block)
  }
  if (segments.length) {
    const block = element("div", "workout-table-block")
    block.append(element("h3", "", "Segments"), element("p", "hint", basisCaption(segments, "recorded") + "."))
    const withHeart = segments.some((row) => Number.isFinite(row.avg_heart_rate))
    const headers = ["Segment", "Starts at", "Time", "Distance", ...(withHeart ? ["Avg heart rate"] : [])]
    block.append(table("Segments", headers, segments.map((row, position) => [
      Number.isInteger(row.index) ? String(row.index) : String(position + 1),
      Number.isFinite(row.offset_s) ? minutesText(row.offset_s) : null,
      Number.isFinite(row.duration_s) ? clock(row.duration_s) : null,
      distanceCell(row.distance_m),
      ...(withHeart ? [heartCell(row.avg_heart_rate)] : []),
    ])))
    body.append(block)
  }
  if (laps.length) {
    const block = element("div", "workout-table-block")
    block.append(element("h3", "", "Laps"), element("p", "hint", "Recorded."))
    const strokes = laps.some((row) => Number.isFinite(row.strokes))
    const headers = ["Lap", "Time", "Distance", ...(strokes ? ["Strokes", "Stroke style"] : [])]
    block.append(table("Laps", headers, laps.map((row, position) => [
      Number.isInteger(row.index) ? String(row.index) : String(position + 1),
      Number.isFinite(row.duration_s) ? clock(row.duration_s) : null,
      distanceCell(row.distance_m),
      ...(strokes ? [Number.isFinite(row.strokes) ? whole.format(row.strokes) : null, typeof row.stroke_style === "string" && row.stroke_style ? row.stroke_style.slice(0, 200) : null] : []),
    ])))
    body.append(block)
  }
}

const eventNames = {
  pause: "Paused",
  resume: "Resumed",
  motion_paused: "Paused automatically",
  motion_resumed: "Resumed automatically",
  lap: "Lap",
  marker: "Marker",
  segment: "Segment",
  pause_or_resume_request: "Pause or resume requested",
}

function eventName(type) {
  if (Object.hasOwn(eventNames, type)) return eventNames[type]
  const text = String(type).replace(/[_-]+/g, " ").trim().slice(0, 80)
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : "Event"
}

function renderEvents() {
  const body = byId("events-body")
  body.replaceChildren()
  const events = (Array.isArray(page.payload.events) ? page.payload.events : [])
    .filter((event) => isObject(event) && typeof event.type === "string" && Number.isFinite(event.offset_s))
  if (!events.length) {
    body.append(missingNote(["No pauses, laps or markers were included with this workout."]))
    return
  }
  const elapsed = Math.max(page.payload.elapsed_seconds || 0, ...events.map((event) => event.offset_s + (event.duration_s || 0)), 1)
  const pauses = routePauses()
  if (pauses.length) {
    const total = pauses.reduce((sum, [from, to]) => sum + Math.max(0, to - from), 0)
    body.append(element("p", "hint", pauses.length + (pauses.length === 1 ? " pause" : " pauses") + ", " + minutesText(total) + " in total."))
    const line = element("div", "workout-timeline")
    line.setAttribute("aria-hidden", "true")
    for (const [from, to] of pauses) {
      const part = element("span", "workout-timeline-pause")
      part.style.left = Math.max(0, (from / elapsed) * 100) + "%"
      part.style.width = Math.max(0.6, ((to - from) / elapsed) * 100) + "%"
      line.append(part)
    }
    body.append(line)
  }
  const list = element("ol", "workout-events")
  for (const event of events) {
    const item = element("li")
    item.append(element("span", "workout-event-time", minutesText(event.offset_s)), element("span", "workout-event-name", eventName(event.type)))
    if (Number.isFinite(event.duration_s) && event.duration_s > 0) item.append(element("span", "workout-event-length", "for " + minutesText(event.duration_s)))
    list.append(item)
  }
  body.append(element("p", "hint", "Times are counted from the start of the workout."), list)
}

// ----- Source ------------------------------------------------------------------------------

const truncatedNames = {
  route: "route points",
  route_simplified_by_stride: "the route drawing (simplified by keeping evenly spaced points)",
  heart_rate: "heart-rate readings",
  heart_rate_recovery: "heart-rate readings after the workout",
  active_energy: "energy readings",
  distance: "distance readings",
  power: "power readings",
  splits: "splits",
  segments: "segments",
  events: "events",
}
const droppedNames = {
  route: ["route point", "route points", "outside plausible ranges were left out"],
  heart_rate: ["heart-rate reading", "heart-rate readings", "outside plausible ranges were left out"],
  heart_rate_recovery: ["heart-rate reading after the workout", "heart-rate readings after the workout", "outside plausible ranges were left out"],
  active_energy: ["energy reading", "energy readings", "could not be read and were left out"],
  distance: ["distance reading", "distance readings", "could not be read and were left out"],
  power: ["power reading", "power readings", "could not be read and were left out"],
  splits: ["split", "splits", "could not be read and were left out"],
  segments: ["segment", "segments", "could not be read and were left out"],
  events: ["event", "events", "could not be read and were left out"],
}

function renderSource() {
  const body = byId("source-body")
  const payload = page.payload
  const lines = [element("p", "", "The original record is kept encrypted on this computer.")]
  lines.push(element("p", "", sourceLine() + "."))
  if (Number.isInteger(payload.derivation_version)) lines.push(element("p", "hint", "Details prepared on this computer, derivation version " + payload.derivation_version + "."))
  const route = payload.route
  if (isObject(route) && Number.isInteger(route.point_count) && Number.isInteger(route.shown) && route.shown < route.point_count) {
    lines.push(element("p", "hint", "The route is drawn with " + whole.format(route.shown) + " of " + whole.format(route.point_count) + " recorded points."))
  }
  const truncated = Array.isArray(payload.truncated) ? payload.truncated.filter((name) => typeof name === "string") : []
  if (truncated.length) {
    const names = truncated.map((name) => truncatedNames[name] ?? "some data")
    lines.push(element("p", "hint", "Shortened to stay within display limits: " + [...new Set(names)].join(", ") + "."))
  }
  if (isObject(payload.dropped)) {
    for (const [name, count] of Object.entries(payload.dropped)) {
      if (!Number.isInteger(count) || count <= 0) continue
      const [one, many, ending] = droppedNames[name] ?? ["value", "values", "could not be read and were left out"]
      lines.push(element("p", "hint", whole.format(count) + " " + (count === 1 ? one : many) + " " + (count === 1 ? ending.replace("were", "was") : ending) + "."))
    }
  }
  if (payload.provenance?.conflict === true) {
    lines.push(element("p", "hint", "Another upload of this workout had different values. The version saved first is shown."))
  }
  body.replaceChildren(...lines)
}

// ----- Map ---------------------------------------------------------------------------------

function mapLabel() {
  const distance = quantity("distance")
  const text = distance && distance.converted !== false && distance.unit === "m" ? distanceText(distance.value) : null
  const count = window.HealthWorkoutMap?.routePoints(page.payload.route).length ?? 0
  if (count === 1) return "Route map with one recorded position"
  return "Route map" + (text ? ", " + text.value + " " + text.unit : "") + ", start and end marked"
}

function setMapLine(parts, focus) {
  const line = byId("map-line")
  line.replaceChildren(...parts)
  line.hidden = parts.length === 0
  if (focus) line.focus()
}

function renderMap() {
  const payload = page.payload
  const section = byId("map-section")
  const consent = byId("map-consent")
  const show = byId("map-show")
  const hide = byId("map-hide")
  const missing = byId("map-missing")
  const noRouteLocation = ["indoor", "pool"].includes(payload.location) || payload.activity === "strength"
  const renderer = window.HealthWorkoutMap
  const points = renderer?.routePoints(payload.route) ?? []
  consent.hidden = true
  show.hidden = true
  hide.hidden = true
  missing.hidden = true
  setMapLine([])
  if (noRouteLocation) {
    section.hidden = true
    return
  }
  // A route arrived but the map script did not load: say so plainly, never "no route".
  if (!renderer && Array.isArray(payload.route?.points) && payload.route.points.length) {
    section.hidden = false
    missing.replaceChildren("The map could not be shown.")
    missing.hidden = false
    byId("map-mount").replaceChildren()
    page.map = null
    return
  }
  if (!points.length) {
    section.hidden = !distanceActivities.has(payload.activity)
    missing.replaceChildren("No route was included with this workout. Routes are sent when ", element("strong", "", "Include Route Data"), " is on in Health Auto Export.")
    missing.hidden = false
    byId("map-mount").replaceChildren()
    return
  }
  section.hidden = false
  const map = isObject(payload.map) ? payload.map : {}
  const unreadable = map.setting === "unreadable"
  const mode = !unreadable && ["off", "ask", "auto"].includes(map.mode) ? map.mode : "off"
  if (unreadable) setMapLine(["The map setting could not be read, so map images are not loaded."])
  if (mode !== "off") {
    setText(byId("map-notice"), noticeText[mode])
    consent.hidden = false
    show.hidden = mode !== "ask"
    hide.hidden = mode !== "auto"
  }
  page.map = renderer.create({
    mount: byId("map-mount"),
    route: payload.route,
    maxZoom: map.max_zoom,
    tiles: mode === "auto",
    label: mapLabel(),
  }) ?? null
}

function wireMapControls() {
  byId("map-show").addEventListener("click", () => {
    if (!page.map) return
    page.map.enableTiles()
    setText(byId("map-notice"), noticeText.auto)
    byId("map-show").hidden = true
    const hide = byId("map-hide")
    hide.hidden = false
    hide.focus()
  })
  byId("map-hide").addEventListener("click", () => {
    if (!page.map) return
    page.map.hide()
    byId("map-consent").hidden = true
    const link = element("a", "", "Profile → Training")
    link.href = "/profile#training"
    setMapLine(["Map images hidden for this view. The route is still drawn. To change the default, go to ", link, "."], true)
  })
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

// ----- Loading -----------------------------------------------------------------------------

const stateText = {
  pending: "Details for this workout have not been prepared yet.",
  summary_only: "Only the summary of this workout was uploaded. Details need Health Auto Export workouts in Version 2.",
  // The detail route answers 503 for this state (see load); kept in case a payload carries it.
  unavailable: "The details of this workout could not be read on this PC.",
}

function render() {
  page.charts = []
  renderHeader()
  renderTiles()
  const state = byId("workout-state")
  const detail = page.payload.detail
  const limited = Object.hasOwn(stateText, detail)
  setText(state, limited ? stateText[detail] : "")
  state.hidden = !limited
  for (const id of ["map-section", "heart-section", "pace-section", "elevation-section", "splits-section", "events-section"]) byId(id).hidden = limited
  byId("workout-body").hidden = false
  if (!limited) {
    renderMap()
    renderHeart()
    renderPace()
    renderElevation()
    renderSplits()
    renderEvents()
  }
  renderSource()
  updateTableFocus()
}

function showError(text, retry) {
  setText(byId("page-status"), "")
  setText(byId("page-error"), text)
  byId("page-retry").hidden = !retry
}

// A calm, neutral line in the status region: nothing the owner did caused it, and trying
// again will not change it.
function showNotice(text) {
  setText(byId("page-error"), "")
  setText(byId("page-status"), text)
  byId("page-retry").hidden = true
}

// The storage message shared by every owner route (training_routes.py UNAVAILABLE). Any other
// 503 reason from the detail route means this workout's stored details could not be read.
const detailUnreadable = "Workout details could not be read"

async function unavailableReason(response) {
  try {
    const body = await response.json()
    return isObject(body) && body.detail !== undefined ? body.detail : null
  } catch {
    return null
  }
}

// Above the page status. It retries the detail request by itself, quietly: "Loading workout…"
// is not announced again on every attempt.
const storage = storageNotice((node) => byId("page-status").before(node), () => load(false, true))

async function load(fromRetry, quiet = false) {
  if (page.loading) return
  page.loading = true
  const retry = byId("page-retry")
  setText(byId("page-error"), "")
  if (!quiet) setText(byId("page-status"), "Loading workout…")
  if (fromRetry) {
    retry.hidden = true
    byId("workout-title").focus()
  }
  let response
  try {
    response = await fetch("/v1/training/workouts/" + page.ref + "?" + new URLSearchParams({ timezone }), {
      mode: "same-origin",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(15000),
    })
  } catch {
    page.loading = false
    showError("Could not reach the dashboard on this computer. Check that it is running, then try again.", true)
    return
  }
  page.loading = false
  if (response.status === 404) {
    showError("This workout was not found. It may have been removed, or the address may be incomplete.", false)
    return
  }
  if (response.status === 503) {
    // Local storage as a whole is unavailable: the notice above says why and what to do, and
    // the page retries by itself. The Try again button stays for an earlier retry.
    if (await storage.report(response)) {
      showError("", true)
      return
    }
    const reason = await unavailableReason(response)
    if (reason === detailUnreadable) {
      showNotice("The details of this workout could not be read on this PC.")
    } else {
      showError("Local storage is unavailable right now. Try again in a moment.", true)
    }
    return
  }
  if (!response.ok) {
    showError("Could not load this workout. Try again in a moment.", true)
    return
  }
  storage.recovered()
  let payload
  try {
    payload = await response.json()
  } catch {
    showError("This workout could not be read.", true)
    return
  }
  if (!isObject(payload) || payload.schema_version !== 1 || (payload.ref !== undefined && payload.ref !== page.ref)) {
    showError("This workout could not be read.", true)
    return
  }
  page.payload = payload
  setText(byId("page-status"), "")
  // An automatic retry leaves the button showing until it succeeds.
  retry.hidden = true
  render()
}

function initialize() {
  const match = pagePattern.exec(location.pathname)
  const retry = byId("page-retry")
  retry.addEventListener("click", () => load(true))
  wireMapControls()
  if (!match || !refPattern.test(match[1])) {
    showError("This workout address is not valid.", false)
    return
  }
  page.ref = match[1]
  let timer = 0
  const onResize = () => {
    clearTimeout(timer)
    timer = setTimeout(redrawCharts, 200)
  }
  if (typeof ResizeObserver === "function") new ResizeObserver(onResize).observe(byId("workout-content"))
  else window.addEventListener("resize", onResize)
  load(false)
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initialize, { once: true })
else initialize()
