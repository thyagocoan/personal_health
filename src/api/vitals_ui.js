"use strict"

// Apple Health vitals on the Overview page (EXT-09; HEALTH_RECORD_EXTENSIONS.md 4.4, 4.6, 4.7).
//
// sync_ui.js loads this file the first time a view holds a vitals element ([data-vitals]) and
// calls HealthVitals.start(hooks). The hooks give the reporting timezone, the page's storage
// notice, the selected day, the visible view and a callback for the body explorer. Values come
// from GET /v1/health/metrics/history and /v1/health/metrics/units; nothing is kept in browser
// storage. Everything is built with createElement and textContent.
//
// Display states (design 2 and 4.2): "ok" is a point; "zero" is a tick on the baseline with
// "Recorded as 0"; "outside_plotted_range" is an edge chevron (▲ at the top edge, ▼ at the bottom
// edge), never the lab hollow diamond (V-1); "pair_reversed" (V-2) and "unit_not_recognised" are
// listed as received and never drawn. A day without a reading is left out: never drawn as 0.
// Plotting ranges are drawing limits, not reference ranges, and no category or band is shown.
//
// Until the routes are mounted they answer 404: every vitals element then stays hidden.
window.HealthVitals = (() => {
  const svgNamespace = "http://www.w3.org/2000/svg"
  const historyRoute = "/v1/health/metrics/history"
  const unitsRoute = "/v1/health/metrics/units"
  const requestTimeout = 10000
  const defaultPeriods = [30, 90, 365]
  const listStep = 10
  const isoDay = /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/
  const isoMoment = /^([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}):([0-9]{2})/
  const dayLength = 24 * 60 * 60 * 1000

  const families = {
    resting_heart_rate: { title: "Resting heart rate", unit: "bpm" },
    hrv_sdnn: { title: "Heart rate variability" },
    vo2_max: { title: "VO₂ max" },
    respiratory_rate: { title: "Respiratory rate" },
    body_mass: { title: "Weight" },
    body_fat: { title: "Body fat" },
    blood_pressure: { title: "Blood pressure" },
    sleep_stage: { title: "Sleep stages", unit: "hr" },
  }
  // Windows the cards read: blood pressure counts readings in 30 days (4.7); body fat is measured
  // rarely, so its card looks back a year.
  const cardDays = { blood_pressure: 30, body_fat: 365 }
  const parts = [["systolic", "Systolic"], ["diastolic", "Diastolic"]]
  // Left to right in the night's bar and top to bottom in each history column.
  const stages = [
    ["awake", "Awake"],
    ["rem", "REM"],
    ["core", "Core"],
    ["deep", "Deep"],
    ["asleep_unspecified", "Asleep, stage not recorded"],
  ]
  const conversions = {
    s_to_ms: "seconds", g_to_kg: "g", lb_to_kg: "lb", kpa_to_mmhg: "kPa",
    min_to_hr: "minutes", s_to_hr: "seconds",
  }
  const stateCounts = [
    ["outside_plotted_range", (count) => plural(count, "reading") + " outside the plotted range, shown at the chart edge"],
    ["unit_not_recognised", (count) => plural(count, "reading") + " with a unit not recognised, not drawn"],
    ["pair_reversed", (count) => plural(count, "reading") + " with systolic not above diastolic, not drawn"],
    ["zero", (count) => plural(count, "reading") + " recorded as 0"],
  ]

  // Fixed texts (design section 12). Changes need health-safety review.
  const zeroText = "Recorded as 0"
  const reversedText = "Systolic not above diastolic as received. Shown as received, not drawn."
  const unknownUnitText = "Unit not recognised: shown as received, not drawn."
  const segmentsText = "From your watch's sleep segments"
  const summaryText = "From the daily sleep summary"
  const noStagesText = "Stages not recorded for this night"
  const outsideText = (low, high, unit) =>
    "Outside the plotted range (" + plainNumber.format(low) + "–" + plainNumber.format(high) + " " + unit +
    "). Shown as received. This is a chart limit, not a judgement."
  const loadingText = "Loading…"
  const failedText = "Could not load. Use Refresh to try again."
  const refreshFailedText = "Could not refresh. Showing what loaded earlier."

  // Two decimals, as elsewhere on Overview, so a value such as 0.25 reads as received.
  const valueFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 })
  const hourFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 })
  const plainNumber = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 })
  const countFormat = new Intl.NumberFormat(undefined)
  const dayFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" })
  const axisDay = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", timeZone: "UTC" })
  const momentFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" })

  let hooks = null
  // null until the first answer, then true, or false once a route answers 404 (not mounted).
  let available = null
  const entries = new Map()
  const components = new Map()

  // ----- small helpers --------------------------------------------------------------------------

  const isNumber = (value) => typeof value === "number" && Number.isFinite(value)
  const plainObject = (value) => Boolean(value) && typeof value === "object" && !Array.isArray(value)
  const text = (value) => typeof value === "string" ? value : ""

  function plural(count, noun) {
    return countFormat.format(count) + " " + noun + (count === 1 ? "" : "s")
  }

  function setText(node, value) {
    if (node.textContent !== value) node.textContent = value
  }

  function element(tag, className, content) {
    const node = document.createElement(tag)
    if (className) node.className = className
    if (content !== undefined) node.textContent = content
    return node
  }

  function svgElement(tag, attributes = {}) {
    const node = document.createElementNS(svgNamespace, tag)
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value))
    return node
  }

  const svgNumber = (value) => String(Math.round(value * 100) / 100)

  function dayLabel(day) {
    return typeof day === "string" && isoDay.test(day) ? dayFormat.format(new Date(day + "T00:00:00Z")) : ""
  }

  function momentLabel(at) {
    const date = new Date(text(at))
    return Number.isFinite(date.getTime()) ? momentFormat.format(date) : ""
  }

  function timeNode(label, value) {
    const node = element("time", "vitals-when", label)
    if (value) node.dateTime = value
    return node
  }

  function familyUnit(payload) {
    return families[payload.family]?.unit ?? text(payload.canonical_unit)
  }

  function conversionNote(rule) {
    return Object.hasOwn(conversions, rule) ? "Converted from " + conversions[rule] : ""
  }

  function excludedTotal(excluded) {
    return plainObject(excluded)
      ? stateCounts.reduce((sum, [state]) => sum + (isNumber(excluded[state]) ? excluded[state] : 0), 0)
      : 0
  }

  function excludedSentence(excluded, prefix) {
    if (!plainObject(excluded)) return ""
    const items = stateCounts
      .filter(([state]) => isNumber(excluded[state]) && excluded[state] > 0)
      .map(([state, describe]) => describe(excluded[state]))
    return items.length ? prefix + items.join("; ") + "." : ""
  }

  // ----- requests -------------------------------------------------------------------------------

  async function getJson(path) {
    let response
    try {
      response = await fetch(path, {
        mode: "same-origin",
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(requestTimeout),
      })
    } catch {
      return { failed: true, storage: false }
    }
    if (response.status === 404) return { missing: true }
    if (!response.ok) {
      const reason = await hooks.storage.report(response)
      return { failed: true, storage: Boolean(reason) }
    }
    hooks.storage.recovered()
    try {
      return { data: await response.json() }
    } catch {
      return { failed: true, storage: false }
    }
  }

  function historyKey(family, days) {
    return family + "|" + days
  }
  // The body explorer's blood-pressure row reads the card's window.
  const regionKey = historyKey("blood_pressure", cardDays.blood_pressure)

  function validHistory(family) {
    return (data) => plainObject(data) && data.family === family && Array.isArray(data.days) &&
      typeof data.first === "string" && typeof data.last === "string"
  }

  // Each key keeps its last good payload, so a failed refresh still shows what loaded earlier.
  function load(key, path, valid) {
    if (available === false) return
    const current = entries.get(key)
    if (current && (current.status === "loading" || (current.status === "ok" && !current.stale))) return
    const next = { status: "loading", payload: current?.payload ?? null, storage: false, stale: false }
    entries.set(key, next)
    renderKey(key)
    getJson(path).then((answer) => {
      if (key === regionKey) queueMicrotask(() => hooks.changed())
      if (entries.get(key) !== next) return
      if (answer.missing) {
        entries.delete(key)
        setAvailable(false)
        return
      }
      if (answer.data !== undefined && valid(answer.data)) {
        next.status = "ok"
        next.payload = answer.data
      } else {
        next.status = "error"
        next.storage = Boolean(answer.storage)
      }
      setAvailable(true)
      renderKey(key)
    })
  }

  function loadHistory(family, days) {
    const query = new URLSearchParams({ family, timezone: hooks.timezone, days: String(days) })
    load(historyKey(family, days), historyRoute + "?" + query, validHistory(family))
  }

  function loadUnits() {
    load("units", unitsRoute, (data) => plainObject(data) && Array.isArray(data.families))
  }

  function setAvailable(value) {
    if (available === value) return
    available = value
    if (!value) {
      for (const node of document.querySelectorAll("[data-vitals]")) node.hidden = true
      hooks.changed()
    }
  }

  function renderKey(key) {
    for (const component of components.values()) {
      if (component.keys().includes(key)) component.render()
    }
  }

  // The line under a section: loading, a failed load (stepping aside for the storage notice) or
  // a failed refresh over data loaded earlier. A live region, so it changes only when it must.
  function showLoadState(line, entry, { loading = loadingText, done = "" } = {}) {
    let message = done
    let failed = false
    if (!entry || entry.status === "loading") message = entry?.payload ? done : loading
    else if (entry.status === "error") {
      message = entry.payload ? refreshFailedText : failedText
      failed = true
    }
    setText(line, message)
    line.toggleAttribute("data-not-loaded", failed)
    line.toggleAttribute("data-storage-line", failed && Boolean(entry?.storage))
  }

  // ----- charts ---------------------------------------------------------------------------------
  // A 640×200 SVG at desktop widths and the full card width ×160 on narrow screens. The SVG is
  // decoration for sighted readers (aria-hidden); the list under it carries every value.

  function chartSize(container) {
    const room = Math.floor(container.getBoundingClientRect().width)
    if (room < 120) return null
    const width = Math.min(640, room)
    return { width, height: width >= 480 ? 200 : 160 }
  }

  function chartFrame(size, count, values, fallback) {
    const left = 46
    const right = 10
    const top = 14
    const bottom = size.height - 30
    const plotWidth = size.width - left - right
    let low = values.length ? Math.min(...values) : fallback[0]
    let high = values.length ? Math.max(...values) : fallback[1]
    if (low === high) {
      const pad = Math.abs(low) * 0.05 || 1
      low -= pad
      high += pad
    } else {
      const pad = (high - low) * 0.08
      low -= pad
      high += pad
    }
    // A recorded 0 sits on the baseline, so the axis starts there; values never go below it.
    if (values.length && Math.min(...values) >= 0) low = Math.max(0, low)
    if (values.includes(0)) low = 0
    // Round the axis out to whole steps of 1, 2 or 5 (times a power of ten), so its labels read
    // as plain numbers. A recorded 0 keeps the baseline at 0.
    const rough = (high - low) / 3
    const power = 10 ** Math.floor(Math.log10(rough))
    const step = [1, 2, 5, 10].find((factor) => factor * power >= rough) * power
    const keepZero = low === 0
    low = Math.floor(low / step) * step
    high = Math.ceil(high / step) * step
    if (keepZero || (values.length && Math.min(...values) >= 0)) low = Math.max(0, low)
    const ticks = []
    for (let value = low; value <= high + step / 2; value += step) ticks.push(Math.round(value / step) * step)
    const svg = svgElement("svg", {
      width: size.width,
      height: size.height,
      viewBox: `0 0 ${size.width} ${size.height}`,
      "aria-hidden": "true",
      focusable: "false",
    })
    const frame = {
      svg, top, bottom, left, right: size.width - right,
      x: (position) => left + (position + 0.5) * (plotWidth / count),
      y: (value) => bottom - (bottom - top) * ((value - low) / (high - low)),
      columnWidth: plotWidth / count,
    }
    for (const value of ticks) {
      const y = frame.y(value)
      svg.append(svgElement("line", { class: "vitals-grid", x1: left, x2: frame.right, y1: svgNumber(y), y2: svgNumber(y) }))
      const label = svgElement("text", { class: "vitals-axis", x: left - 6, y: svgNumber(y + 4), "text-anchor": "end" })
      label.textContent = valueFormat.format(value)
      svg.append(label)
    }
    return frame
  }

  function dayAxis(frame, first, count) {
    const start = Date.parse(first + "T00:00:00Z")
    const marks = count > 2 ? [0, Math.floor((count - 1) / 2), count - 1] : [0, count - 1]
    for (const [order, index] of [...new Set(marks)].entries()) {
      const label = svgElement("text", {
        class: "vitals-axis",
        x: svgNumber(order === 0 ? frame.left : index === count - 1 ? frame.right : frame.x(index)),
        y: frame.bottom + 24,
        "text-anchor": order === 0 ? "start" : index === count - 1 ? "end" : "middle",
      })
      label.textContent = axisDay.format(new Date(start + index * dayLength))
      frame.svg.append(label)
    }
  }

  function dot(frame, x, value, className = "vitals-dot", radius = 3) {
    frame.svg.append(svgElement("circle", { class: className, cx: svgNumber(x), cy: svgNumber(frame.y(value)), r: radius }))
  }

  function square(frame, x, value) {
    const y = frame.y(value)
    frame.svg.append(svgElement("rect", { class: "vitals-square", x: svgNumber(x - 3.5), y: svgNumber(y - 3.5), width: 7, height: 7 }))
  }

  // A recorded 0: a short tick on the baseline, never a point.
  function zeroTick(frame, x) {
    const y = svgNumber(frame.y(0))
    frame.svg.append(svgElement("line", { class: "vitals-zero", x1: svgNumber(x - 6), x2: svgNumber(x + 6), y1: y, y2: y }))
  }

  // Outside the plotted range: a chevron just beyond the top or bottom edge (V-1).
  function edgeChevron(frame, x, above) {
    const points = above
      ? [[x - 5, frame.top - 2], [x + 5, frame.top - 2], [x, frame.top - 10]]
      : [[x - 5, frame.bottom + 2], [x + 5, frame.bottom + 2], [x, frame.bottom + 10]]
    frame.svg.append(svgElement("polygon", {
      class: "vitals-edge",
      "data-edge": above ? "top" : "bottom",
      points: points.map(([px, py]) => svgNumber(px) + "," + svgNumber(py)).join(" "),
    }))
  }

  // The daily point of one family: a line through consecutive days, a dot on each reading.
  function singleChart(payload, size) {
    const days = payload.days
    const [low, high] = Array.isArray(payload.plotting_range) ? payload.plotting_range : [0, 1]
    const marks = []
    days.forEach((entry, index) => {
      const point = entry?.point
      if (!plainObject(point)) return
      if (point.state === "ok" && isNumber(point.value)) marks.push({ index, kind: "ok", value: point.value })
      else if (point.state === "zero") marks.push({ index, kind: "zero", value: 0 })
      else if (point.state === "outside_plotted_range" && isNumber(point.value)) {
        marks.push({ index, kind: point.value > high ? "above" : "below" })
      }
    })
    if (!marks.length) return null
    const values = marks.filter((mark) => isNumber(mark.value)).map((mark) => mark.value)
    const frame = chartFrame(size, days.length, values, [low, high])
    dayAxis(frame, payload.first, days.length)
    let path = ""
    let previous = null
    for (const mark of marks.filter((item) => item.kind === "ok")) {
      const command = previous && mark.index === previous.index + 1 ? " L " : " M "
      path += command + svgNumber(frame.x(mark.index)) + " " + svgNumber(frame.y(mark.value))
      previous = mark
    }
    if (path) frame.svg.append(svgElement("path", { class: "vitals-line", d: path.trim() }))
    const radius = days.length > 120 ? 2 : 3
    for (const mark of marks) {
      const x = frame.x(mark.index)
      if (mark.kind === "ok") dot(frame, x, mark.value, "vitals-dot", radius)
      else if (mark.kind === "zero") zeroTick(frame, x)
      else edgeChevron(frame, x, mark.kind === "above")
    }
    return { svg: frame.svg, kinds: new Set(marks.map((mark) => mark.kind)) }
  }

  // The position of a reading in the window: its local day plus the time of day.
  function readingPosition(first, at) {
    const match = isoMoment.exec(text(at))
    if (!match) return null
    const days = (Date.parse(match[1] + "T00:00:00Z") - Date.parse(first + "T00:00:00Z")) / dayLength
    return days + (Number(match[2]) * 60 + Number(match[3])) / 1440 - 0.5
  }

  function partMark(payload, reading, part) {
    const value = reading?.[part]
    if (!plainObject(value)) return null
    const range = payload.plotting_range?.[part]
    const high = Array.isArray(range) ? range[1] : Infinity
    if (value.state === "ok" && isNumber(value.canonical_value)) return { kind: "ok", value: value.canonical_value }
    if (value.state === "zero") return { kind: "zero", value: 0 }
    if (value.state === "outside_plotted_range" && isNumber(value.canonical_value)) {
      return { kind: value.canonical_value > high ? "above" : "below" }
    }
    return null
  }

  // Blood pressure: systolic dots and diastolic squares, joined per reading by a thin line.
  function pressureChart(payload, size) {
    const readings = Array.isArray(payload.readings) ? payload.readings : []
    const marks = []
    for (const reading of readings) {
      const position = readingPosition(payload.first, reading?.at)
      if (position === null) continue
      const upper = partMark(payload, reading, "systolic")
      const lower = partMark(payload, reading, "diastolic")
      if (upper || lower) marks.push({ position, upper, lower })
    }
    if (!marks.length) return null
    const values = marks.flatMap(({ upper, lower }) => [upper?.value, lower?.value]).filter(isNumber)
    const fallback = [payload.plotting_range?.diastolic?.[0] ?? 0, payload.plotting_range?.systolic?.[1] ?? 1]
    const frame = chartFrame(size, payload.days.length, values, fallback)
    dayAxis(frame, payload.first, payload.days.length)
    const kinds = new Set()
    for (const { position, upper, lower } of marks) {
      const x = frame.x(position)
      if (isNumber(upper?.value) && isNumber(lower?.value)) {
        frame.svg.append(svgElement("line", {
          class: "vitals-join", x1: svgNumber(x), x2: svgNumber(x),
          y1: svgNumber(frame.y(upper.value)), y2: svgNumber(frame.y(lower.value)),
        }))
        kinds.add("join")
      }
      for (const [mark, part] of [[upper, "systolic"], [lower, "diastolic"]]) {
        if (!mark) continue
        kinds.add(mark.kind === "ok" ? part : mark.kind)
        if (mark.kind === "ok") {
          if (part === "systolic") dot(frame, x, mark.value, "vitals-dot", 3.5)
          else square(frame, x, mark.value)
        } else if (mark.kind === "zero") zeroTick(frame, x)
        else edgeChevron(frame, x, mark.kind === "above")
      }
    }
    return { svg: frame.svg, kinds }
  }

  // The hours of each stage that can be drawn: recorded, above 0 and inside 0–24.
  function drawnStages(point) {
    const hours = plainObject(point?.hours) ? point.hours : {}
    return stages
      .map(([key]) => [key, hours[key]])
      .filter(([, value]) => isNumber(value) && value > 0 && value <= 24)
  }

  function recordedStages(point) {
    const hours = plainObject(point?.hours) ? point.hours : {}
    return stages.filter(([key]) => isNumber(hours[key]))
  }

  // Sleep stages: one stacked column per night. Neutral tints tell the stages apart.
  function stageChart(payload, size) {
    const days = payload.days
    const nights = days.map((entry) => entry?.point)
    const totals = nights.map((point) => drawnStages(point).reduce((sum, [, value]) => sum + value, 0))
    const zeroNights = nights.map((point, index) => recordedStages(point).length > 0 && totals[index] === 0 &&
      recordedStages(point).every(([key]) => point.hours[key] === 0))
    if (!totals.some((total) => total > 0) && !zeroNights.includes(true)) return null
    const highest = Math.max(1, Math.ceil(Math.max(...totals)))
    const frame = chartFrame(size, days.length, [0, highest], [0, highest])
    dayAxis(frame, payload.first, days.length)
    const width = Math.max(2, Math.min(18, frame.columnWidth * 0.7))
    const kinds = new Set()
    nights.forEach((point, index) => {
      const x = frame.x(index)
      if (zeroNights[index]) {
        zeroTick(frame, x)
        kinds.add("zero")
        return
      }
      let base = 0
      for (const [key, value] of [...drawnStages(point)].reverse()) {
        const top = frame.y(base + value)
        frame.svg.append(svgElement("rect", {
          class: "vitals-stage vitals-stage-" + key,
          x: svgNumber(x - width / 2), y: svgNumber(top), width: svgNumber(width),
          height: svgNumber(Math.max(1, frame.y(base) - top)),
        }))
        base += value
        kinds.add(key)
      }
    })
    return { svg: frame.svg, kinds }
  }

  // ----- legends --------------------------------------------------------------------------------

  function legendShape(kind) {
    const icon = svgElement("svg", { width: 16, height: 16, viewBox: "0 0 16 16", "aria-hidden": "true", focusable: "false" })
    if (kind === "ok" || kind === "systolic") icon.append(svgElement("circle", { class: "vitals-dot", cx: 8, cy: 8, r: 3.5 }))
    else if (kind === "diastolic") icon.append(svgElement("rect", { class: "vitals-square", x: 4.5, y: 4.5, width: 7, height: 7 }))
    else if (kind === "join") icon.append(svgElement("line", { class: "vitals-join", x1: 8, x2: 8, y1: 2, y2: 14 }))
    else if (kind === "zero") icon.append(svgElement("line", { class: "vitals-zero", x1: 2, x2: 14, y1: 12, y2: 12 }))
    else if (kind === "edge") {
      icon.append(svgElement("polygon", { class: "vitals-edge", points: "3,7 13,7 8,1" }))
      icon.append(svgElement("polygon", { class: "vitals-edge", points: "3,9 13,9 8,15" }))
    } else icon.append(svgElement("rect", { class: "vitals-stage vitals-stage-" + kind, x: 2, y: 2, width: 12, height: 12 }))
    return icon
  }

  function legend(items) {
    const list = element("ul", "vitals-legend")
    for (const [kind, label] of items) {
      const item = element("li")
      item.append(legendShape(kind), element("span", "", label))
      list.append(item)
    }
    return list
  }

  function chartLegend(payload, kinds) {
    const unit = familyUnit(payload)
    const items = []
    if (payload.family === "blood_pressure") {
      if (kinds.has("systolic")) items.push(["systolic", "Systolic"])
      if (kinds.has("diastolic")) items.push(["diastolic", "Diastolic"])
      if (kinds.has("join")) items.push(["join", "Line joins the two parts of one reading"])
    } else if (payload.family === "sleep_stage") {
      for (const [key, label] of stages) if (kinds.has(key)) items.push([key, label])
    } else if (kinds.has("ok")) items.push(["ok", "Recorded value"])
    if (kinds.has("zero")) items.push(["zero", zeroText])
    if (kinds.has("above") || kinds.has("below")) {
      const range = payload.family === "blood_pressure"
        ? parts.map(([part, label]) => {
          const [low, high] = payload.plotting_range?.[part] ?? []
          return label + " " + plainNumber.format(low) + "–" + plainNumber.format(high)
        }).join(", ") + " " + unit
        : plainNumber.format(payload.plotting_range?.[0]) + "–" + plainNumber.format(payload.plotting_range?.[1]) + " " + unit
      items.push(["edge", "At the chart edge: outside the plotted range (" + range + ")"])
    }
    return legend(items)
  }

  // ----- value lists ----------------------------------------------------------------------------

  function valueWithUnit(value, unit) {
    return [valueFormat.format(value), unit].filter(Boolean).join(" ")
  }

  function listItem(when, value, notes) {
    const item = element("li")
    item.tabIndex = -1
    item.append(when, element("strong", "vitals-value", value))
    for (const note of notes.filter(Boolean)) item.append(element("span", "vitals-item-note", note))
    return item
  }

  function singleItem(payload, entry) {
    const point = entry.point
    const unit = familyUnit(payload)
    const [low, high] = Array.isArray(payload.plotting_range) ? payload.plotting_range : []
    const latest = payload.latest
    // A point in an unrecognised unit has no value in the family's unit (the note says why).
    let value = isNumber(point.value) ? valueWithUnit(point.value, unit) : "—"
    const notes = []
    if (point.aggregate === "mean" && isNumber(point.readings) && point.readings > 1) {
      notes.push("Daily mean of " + plural(point.readings, "reading"))
    }
    if (point.state === "zero") notes.push(zeroText)
    else if (point.state === "outside_plotted_range") notes.push(outsideText(low, high, unit))
    else if (point.state === "unit_not_recognised") {
      // The day's point has no value in a recognised unit; the newest reading keeps its own.
      if (plainObject(latest) && latest.state === "unit_not_recognised" && text(latest.at).slice(0, 10) === entry.day &&
        isNumber(latest.value)) value = [valueFormat.format(latest.value), text(latest.unit)].filter(Boolean).join(" ")
      notes.push(unknownUnitText)
    }
    notes.push(conversionNote(point.converted_by))
    notes.push(excludedSentence(point.excluded, "Other readings this day: "))
    return listItem(timeNode(dayLabel(entry.day), entry.day), value, notes)
  }

  function pairText(reading) {
    const part = (name) => isNumber(reading?.[name]?.value) ? valueFormat.format(reading[name].value) : "—"
    return part("systolic") + "/" + part("diastolic")
  }

  // Values as received. The received unit is shown when it differs from mmHg in meaning (a
  // conversion) or is not recognised; an alias such as "mmhg" reads as mmHg.
  function pairUnit(reading) {
    const states = parts.map(([part]) => reading?.[part]?.state)
    return reading?.converted_by || states.includes("unit_not_recognised") ? text(reading?.unit) : "mmHg"
  }

  function pairNotes(payload, reading) {
    const notes = []
    const states = parts.map(([part]) => reading?.[part]?.state).filter(Boolean)
    if (states.includes("pair_reversed")) notes.push(reversedText)
    else if (states.includes("unit_not_recognised")) notes.push(unknownUnitText)
    else {
      for (const [part, label] of parts) {
        const value = reading?.[part]
        if (!plainObject(value)) notes.push(label + " not recorded")
        else if (value.state === "zero") notes.push(label + ": " + zeroText)
        else if (value.state === "outside_plotted_range") {
          const [low, high] = payload.plotting_range?.[part] ?? []
          notes.push(label + ": " + outsideText(low, high, "mmHg"))
        }
      }
      if (reading?.converted_by) {
        const drawn = (part) => isNumber(reading[part]?.canonical_value) ? valueFormat.format(reading[part].canonical_value) : "—"
        notes.push("Drawn as " + drawn("systolic") + "/" + drawn("diastolic") + " mmHg, converted from " +
          (conversions[reading.converted_by] ?? text(reading.unit)))
      }
    }
    return notes
  }

  function pressureItem(payload, reading) {
    const notes = [text(reading.source), ...pairNotes(payload, reading)]
    return listItem(timeNode(momentLabel(reading.at), text(reading.at)), pairText(reading) + " " + pairUnit(reading), notes)
  }

  function stageSummary(point) {
    const hours = plainObject(point?.hours) ? point.hours : {}
    const recorded = recordedStages(point)
    if (!recorded.length) return { value: noStagesText, notes: [] }
    const notes = []
    const values = recorded.map(([key, label]) => {
      const value = hours[key]
      if (value === 0) return label + " 0 hr (" + zeroText.toLowerCase() + ")"
      if (value < 0 || value > 24) {
        notes.push(label + ": " + outsideText(0, 24, "hr"))
        return label + " " + hourFormat.format(value) + " hr"
      }
      return label + " " + hourFormat.format(value) + " hr"
    })
    const missing = stages.filter(([key]) => !isNumber(hours[key])).map(([, label]) => label)
    if (missing.length) notes.push("Not recorded: " + missing.join(", "))
    return { value: values.join(", "), notes }
  }

  function sleepTotals(point) {
    const totals = []
    if (isNumber(point?.asleep_hours)) totals.push("Asleep " + hourFormat.format(point.asleep_hours) + " hr")
    if (isNumber(point?.in_bed_hours)) totals.push("In bed " + hourFormat.format(point.in_bed_hours) + " hr")
    return totals.join(" · ")
  }

  function basisText(point) {
    return point?.basis === "segments" ? segmentsText : point?.basis === "summary" ? summaryText : ""
  }

  function stageItem(entry) {
    const { value, notes } = stageSummary(entry.point)
    return listItem(
      timeNode("Night ending " + dayLabel(entry.day), entry.day),
      value,
      [...notes, sleepTotals(entry.point), recordedStages(entry.point).length ? basisText(entry.point) : ""],
    )
  }

  function historyItems(payload) {
    if (payload.family === "blood_pressure") {
      return (Array.isArray(payload.readings) ? payload.readings : [])
        .filter(plainObject).toReversed().map((reading) => pressureItem(payload, reading))
    }
    const recorded = payload.days.filter((entry) => plainObject(entry?.point)).toReversed()
    return payload.family === "sleep_stage"
      ? recorded.map(stageItem)
      : recorded.map((entry) => singleItem(payload, entry))
  }

  // ----- History disclosure ---------------------------------------------------------------------

  function createHistory(mount) {
    const family = mount.dataset.vitalsFamily
    const meta = families[family]
    const periods = (mount.dataset.vitalsPeriods ?? "").split(" ").map(Number).filter((days) => [7, 30, 90, 365].includes(days))
    const choices = periods.length ? periods : defaultPeriods
    let period = choices[0]
    let shown = listStep

    const details = element("details", "vitals-history")
    const summary = element("summary", "", "History")
    summary.append(element("span", "visually-hidden", " of " + meta.title.toLowerCase()))
    const body = element("div", "vitals-history-body")
    const buttons = new Map()
    if (choices.length > 1) {
      const group = element("div", "vitals-periods")
      group.setAttribute("role", "group")
      group.setAttribute("aria-label", meta.title + " history period")
      for (const days of choices) {
        const button = element("button", "", countFormat.format(days) + " days")
        button.type = "button"
        button.setAttribute("aria-pressed", String(days === period))
        button.addEventListener("click", () => {
          if (days === period) return
          period = days
          shown = listStep
          for (const [value, item] of buttons) item.setAttribute("aria-pressed", String(value === period))
          ensure()
          render()
        })
        buttons.set(days, button)
        group.append(button)
      }
      body.append(group)
    }
    const status = element("p", "vitals-status")
    status.setAttribute("role", "status")
    const figure = element("div", "vitals-chart")
    const totals = element("p", "vitals-period-note")
    const list = element("ol", "vitals-values")
    list.setAttribute("aria-label", meta.title + ", newest first")
    const more = element("button", "button-quiet vitals-more")
    more.type = "button"
    more.hidden = true
    body.append(status, figure, totals, list, more)
    details.append(summary, body)
    mount.replaceChildren(details)

    let drawn = ""
    const resize = new ResizeObserver(() => drawChart())
    resize.observe(figure)

    function key() {
      return historyKey(family, period)
    }

    function ensure() {
      if (details.open) loadHistory(family, period)
    }

    function drawChart(force = false) {
      const payload = entries.get(key())?.payload
      const size = details.open && payload ? chartSize(figure) : null
      const signature = size ? [key(), size.width, size.height, entries.get(key())?.status].join("|") : ""
      if (!force && signature === drawn) return
      drawn = signature
      if (!size) {
        if (!payload) figure.replaceChildren()
        return
      }
      const chart = family === "blood_pressure" ? pressureChart(payload, size)
        : family === "sleep_stage" ? stageChart(payload, size)
          : singleChart(payload, size)
      figure.replaceChildren(...(chart ? [chart.svg, chartLegend(payload, chart.kinds)] : []))
    }

    function render() {
      const entry = entries.get(key())
      const payload = entry?.payload
      const items = payload ? historyItems(payload) : []
      const noun = family === "sleep_stage" ? "nights" : "days"
      const empty = family === "blood_pressure"
        ? "No readings in the last " + countFormat.format(period) + " days."
        : family === "sleep_stage"
          ? "No sleep recorded in the last " + countFormat.format(period) + " nights."
          : "No readings in the last " + countFormat.format(period) + " days."
      showLoadState(status, entry, {
        loading: details.open ? "Loading " + countFormat.format(period) + " " + noun + "…" : "",
        done: payload ? (items.length ? "Showing the last " + countFormat.format(period) + " " + noun + "." : empty) : "",
      })
      drawChart(true)
      const parts = []
      if (payload) {
        parts.push(excludedSentence(payload.excluded, "In this period: "))
        const labels = Array.isArray(payload.unrecognised_units) ? payload.unrecognised_units.filter((label) => typeof label === "string") : []
        if (labels.length) parts.push("Unit labels not recognised: " + labels.map((label) => label || "(none)").join(", ") + ".")
      }
      setText(totals, parts.filter(Boolean).join(" "))
      list.replaceChildren(...items.slice(0, shown))
      const hidden = items.length - shown
      more.hidden = hidden <= 0
      if (hidden > 0) setText(more, "Show " + plural(hidden, family === "blood_pressure" ? "more reading" : family === "sleep_stage" ? "more night" : "more day"))
    }

    more.addEventListener("click", () => {
      const first = shown
      shown = Infinity
      render()
      // The button is gone, so focus moves to the first value it revealed.
      list.children[first]?.focus()
    })
    details.addEventListener("toggle", () => {
      ensure()
      render()
    })

    return { keys: () => [key()], ensure, render }
  }

  // ----- cards ----------------------------------------------------------------------------------

  function createCard(node) {
    const family = node.dataset.vitalsFamily
    const days = cardDays[family]
    const value = node.querySelector(".summary-reading strong")
    const unit = node.querySelector(".summary-reading span")
    const meta = node.querySelector(".vitals-meta")
    const count = node.querySelector(".vitals-count")
    const note = node.querySelector(".vitals-note")
    const key = () => historyKey(family, days)

    function render() {
      const entry = entries.get(key())
      const payload = entry?.payload
      const latest = plainObject(payload?.latest) ? payload.latest : null
      node.dataset.empty = String(!latest)
      if (!latest) {
        setText(value, "—")
        setText(unit, "")
        setText(note, "")
        setText(count, "")
        showLoadState(meta, entry, { done: "No readings in the last " + countFormat.format(days) + " days" })
        return
      }
      const notes = []
      if (family === "blood_pressure") {
        setText(value, pairText(latest))
        setText(unit, pairUnit(latest))
        notes.push(...pairNotes(payload, latest))
        const readings = Array.isArray(payload.readings) ? payload.readings.length : 0
        setText(count, plural(readings, "reading") + " in " + countFormat.format(days) + " days")
      } else {
        const canonical = isNumber(latest.canonical_value)
        setText(value, valueFormat.format(canonical ? latest.canonical_value : latest.value))
        setText(unit, canonical ? familyUnit(payload) : text(latest.unit))
        const [low, high] = Array.isArray(payload.plotting_range) ? payload.plotting_range : []
        if (latest.state === "zero") notes.push(zeroText)
        else if (latest.state === "outside_plotted_range") notes.push(outsideText(low, high, familyUnit(payload)))
        else if (latest.state === "unit_not_recognised") notes.push(unknownUnitText)
        notes.push(conversionNote(latest.converted_by))
        setText(count, "")
      }
      const done = [momentLabel(latest.at), text(latest.source)].filter(Boolean).join(" · ")
      showLoadState(meta, entry, { done })
      setText(note, notes.filter(Boolean).join(" "))
    }

    return { keys: () => [key()], ensure: () => loadHistory(family, days), render }
  }

  // ----- sleep stages for the selected night ----------------------------------------------------

  function sleepWindow(day) {
    const today = hooks.today()
    if (!isoDay.test(day) || !isoDay.test(today)) return 30
    const age = Math.round((Date.parse(today + "T00:00:00Z") - Date.parse(day + "T00:00:00Z")) / dayLength)
    return [30, 90, 365].find((days) => age < days) ?? null
  }

  function createSleep(node) {
    const night = node.querySelector(".vitals-night")
    const status = node.querySelector(".vitals-status")
    const content = node.querySelector(".vitals-sleep-night")
    let day = ""

    function current() {
      day = hooks.day() || hooks.today()
      return sleepWindow(day)
    }

    function render() {
      const days = current()
      setText(night, isoDay.test(day) ? "Night ending " + dayLabel(day) : "")
      if (days === null) {
        setText(status, "Sleep stages can be shown for the last 365 nights.")
        status.removeAttribute("data-not-loaded")
        status.removeAttribute("data-storage-line")
        content.replaceChildren()
        return
      }
      const entry = entries.get(historyKey("sleep_stage", days))
      const payload = entry?.payload
      const found = payload?.days.find((item) => item?.day === day)
      showLoadState(status, entry, { loading: "Loading sleep stages…" })
      if (!payload) {
        if (entry?.status !== "loading") content.replaceChildren()
        return
      }
      if (!found) {
        // The window ends on the server's today; a night after it has not been projected yet.
        content.replaceChildren(element("p", "vitals-empty", noStagesText))
        return
      }
      content.replaceChildren(...nightView(found.point))
    }

    return {
      keys: () => {
        const days = current()
        return days === null ? [] : [historyKey("sleep_stage", days)]
      },
      ensure: () => {
        const days = current()
        if (days !== null) loadHistory("sleep_stage", days)
      },
      render,
    }
  }

  function nightView(point) {
    const drawn = drawnStages(point)
    const recorded = recordedStages(point)
    const nodes = []
    if (!recorded.length) {
      nodes.push(element("p", "vitals-empty", noStagesText))
    } else {
      if (drawn.length) {
        const bar = element("div", "vitals-stage-bar")
        bar.setAttribute("aria-hidden", "true")
        for (const [key, value] of drawn) {
          const segment = element("span", "vitals-stage vitals-stage-" + key)
          segment.style.flexGrow = String(value)
          bar.append(segment)
        }
        nodes.push(bar)
      }
      const list = element("ul", "vitals-legend vitals-stage-legend")
      for (const [key, label] of stages) {
        const value = point.hours?.[key]
        const item = element("li")
        item.append(legendShape(key))
        let words = label + ": not recorded"
        if (value === 0) words = label + ": 0 hr, " + zeroText.toLowerCase()
        else if (isNumber(value) && (value < 0 || value > 24)) words = label + ": " + hourFormat.format(value) + " hr. " + outsideText(0, 24, "hr")
        else if (isNumber(value)) words = label + ": " + hourFormat.format(value) + " hr"
        item.append(element("span", isNumber(value) ? "" : "vitals-missing", words))
        list.append(item)
      }
      nodes.push(list)
      nodes.push(element("p", "vitals-basis", basisText(point)))
    }
    const totals = sleepTotals(point)
    if (totals) nodes.push(element("p", "vitals-sleep-totals", totals))
    return nodes
  }

  // ----- Units diagnostics (Data sources) -------------------------------------------------------

  function unitRuleText(rule) {
    if (rule === "alias") return "recognised"
    if (Object.hasOwn(conversions, rule)) return "converted from " + conversions[rule]
    return "not recognised"
  }

  function createUnits(node) {
    const status = node.querySelector(".vitals-status")
    const content = node.querySelector(".vitals-units-list")

    function render() {
      const entry = entries.get("units")
      const payload = entry?.payload
      showLoadState(status, entry, { done: "" })
      if (!payload) {
        if (entry?.status !== "loading") content.replaceChildren()
        return
      }
      const cards = payload.families.filter(plainObject).map((item) => {
        const card = element("article", "vitals-unit-family")
        card.append(element("h3", "", families[item.family]?.title ?? text(item.family)))
        const names = plainObject(item.received_names) ? Object.entries(item.received_names) : []
        if (!names.length) {
          card.append(element("p", "vitals-missing", "Nothing received"))
          return card
        }
        const facts = element("dl")
        const add = (term, values) => {
          const row = element("div")
          const list = element("ul")
          for (const value of values) list.append(element("li", "", value))
          const description = element("dd")
          description.append(list)
          row.append(element("dt", "", term), description)
          facts.append(row)
        }
        add("Names received", names.map(([name, count]) => name + ": " + countFormat.format(count)))
        const units = plainObject(item.units) ? Object.entries(item.units) : []
        add("Unit labels", units.map(([label, info]) =>
          (label || "No unit label") + ": " + countFormat.format(info?.count ?? 0) + ", " + unitRuleText(info?.rule)))
        const states = plainObject(item.states) ? item.states : {}
        const notDrawn = stateCounts
          .filter(([state]) => isNumber(states[state]) && states[state] > 0)
          .map(([state, describe]) => describe(states[state]))
        add("Readings in other states", notDrawn.length ? notDrawn : ["None"])
        card.append(facts)
        return card
      })
      content.replaceChildren(...cards)
    }

    return { keys: () => ["units"], ensure: loadUnits, render }
  }

  // ----- wiring ---------------------------------------------------------------------------------

  function componentFor(node) {
    let component = components.get(node)
    if (component) return component
    const kind = node.dataset.vitals
    if (kind === "history") component = createHistory(node)
    else if (kind === "card") component = createCard(node)
    else if (kind === "sleep") component = createSleep(node)
    else if (kind === "units") component = createUnits(node)
    if (component) components.set(node, component)
    return component
  }

  // Loads and draws what the view on screen shows. The body explorer lists blood pressure too.
  function viewShown(view = hooks.view()) {
    if (!view || available === false) return
    for (const node of view.querySelectorAll("[data-vitals]")) {
      if (Object.hasOwn(families, node.dataset.vitalsFamily ?? "") || node.dataset.vitals === "sleep" || node.dataset.vitals === "units") {
        const component = componentFor(node)
        component?.ensure()
        component?.render()
      }
    }
    if (view.querySelector("#region-panel")) loadHistory("blood_pressure", cardDays.blood_pressure)
  }

  function markStale() {
    for (const entry of entries.values()) entry.stale = true
  }

  function regionReading(family) {
    if (available === false || family !== "blood_pressure") return null
    const entry = entries.get(historyKey(family, 30))
    const latest = plainObject(entry?.payload?.latest) ? entry.payload.latest : null
    if (!latest) {
      if (!entry?.payload && entry?.status === "error") return { value: null, missing: "Could not load" }
      if (!entry?.payload) return { value: null, missing: "Checking readings" }
      return { value: null, missing: "No reading in 30 days" }
    }
    const notes = pairNotes(entry.payload, latest).filter((note) => !note.startsWith("Drawn as"))
    return {
      value: null,
      text: pairText(latest),
      unit: pairUnit(latest),
      detail: [momentLabel(latest.at), text(latest.source), ...notes].filter(Boolean).join(" · "),
    }
  }

  // The elements show their loading state at once; a 404 from either route hides them again.
  function start(pageHooks) {
    if (hooks) return api
    hooks = pageHooks
    for (const node of document.querySelectorAll("[data-vitals]")) node.hidden = false
    return api
  }

  const api = {
    get available() {
      return available !== false
    },
    viewShown,
    // After each refresh that reached the server: a changed status makes every window stale.
    // Failed or stale windows in the view on screen load again; the sleep night follows the day.
    refreshed(changed) {
      if (changed) markStale()
      viewShown()
    },
    // Refresh and the storage notice's retry ask for fresh data on the next refresh.
    invalidate: markStale,
    regionReading,
  }

  return { start }
})()
