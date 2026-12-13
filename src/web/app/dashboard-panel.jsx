"use client"

import { useEffect, useMemo, useRef, useState } from "react"
import { shiftDay } from "./lib/dates"
import { isAbort } from "./lib/request"
import { TIME_ZONE_LIST } from "./time-zone-list"

// The page is marked lang="en", so dates and numbers are formatted in that language too.
const number = new Intl.NumberFormat("en", { maximumFractionDigits: 1 })
const compactNumber = new Intl.NumberFormat("en", { notation: "compact" })
const weekday = new Intl.DateTimeFormat("en", { weekday: "short", timeZone: "UTC" })
const weekdayInitial = new Intl.DateTimeFormat("en", { weekday: "narrow", timeZone: "UTC" })
const dayOfMonth = new Intl.DateTimeFormat("en", { day: "numeric", timeZone: "UTC" })
const fullDate = new Intl.DateTimeFormat("en", { dateStyle: "full", timeZone: "UTC" })
const sourcePaths = {
  wearable: "/v1/wearable-imports",
  insole: "/v1/sessions",
  diary: "/v1/records/diary",
  training: "/v1/records/training",
  capture: "/v1/records/capture",
  rehab: "/v1/records/rehab",
}

// The API sends decimal quantities (for example hydration millilitres) as strings.
// Returns a finite number, or null when the value is absent or not numeric.
function finite(value) {
  if (value == null || value === "") return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

function samePeriod(a, b) {
  return a.day === b.day && a.timezone === b.timezone && a.days === b.days
}

// Checks the parts of the summary this panel reads before it is stored for rendering.
function validPeriod(period) {
  const list = Array.isArray
  return Boolean(period) && typeof period.timezone === "string" && list(period.incomplete_sources) &&
    list(period.days) && period.days.length > 0 && period.days.every((day) =>
      day && typeof day.day === "string" && !Number.isNaN(Date.parse(day.day)) &&
      day.wearables && list(day.wearables.source_ids) && list(day.insole_ids) &&
      list(day.diaries) && day.diaries.every((diary) => diary?.energy) &&
      list(day.training) && list(day.hydration) && list(day.rehab))
}

function daySources(day) {
  return [
    {
      title: "Activity",
      sources: [
        ...day.wearables.source_ids.map((id) => ({ kind: "wearable", id, label: "Wearable import" })),
        ...day.insole_ids.map((id) => ({ kind: "insole", id, label: "Insole session" })),
      ],
    },
    {
      title: "Training",
      sources: day.training.map(({ id, revision, sport, planned_minutes, completed_minutes }) => ({
        kind: "training", id, revision, label: sport,
        detail: [
          planned_minutes == null ? "Plan unavailable" : number.format(planned_minutes) + " min planned",
          completed_minutes == null ? "Completion unavailable" : number.format(completed_minutes) + " min completed",
        ].join(" · "),
      })),
    },
    {
      title: "Nutrition & hydration",
      sources: [
        ...day.diaries.map(({ id, revision, energy }) => ({
          kind: "diary", id, revision, label: "Food diary",
          detail: energy.state === "missing" ? "Energy unavailable" :
            number.format(energy.amount) + " " + energy.unit + (energy.state === "partial" ? " (partial)" : ""),
        })),
        ...day.hydration.map(({ id, revision, ml }) => {
          const volume = finite(ml)
          return {
            kind: "capture", id, revision, label: "Hydration entry",
            detail: volume == null ? "" : number.format(volume) + " mL",
          }
        }),
      ],
    },
    {
      title: "Rehabilitation",
      sources: day.rehab.map(({ id, revision, entries }) => ({
        kind: "rehab", id, revision, label: "Rehab diary", detail: number.format(entries) + (entries === 1 ? " entry" : " entries"),
      })),
    },
  ]
}

function PeriodOverview({ period, selectedDay, onSelect }) {
  let observations = 0
  let completed = 0
  let hydration = 0
  let rehab = 0
  let trainingCount = 0
  let completedCount = 0
  let hydrationCount = 0
  for (const day of period.days) {
    observations += finite(day.wearables.observations) ?? 0
    for (const entry of day.training) {
      trainingCount += 1
      const minutes = finite(entry.completed_minutes)
      if (minutes != null) {
        completed += minutes
        completedCount += 1
      }
    }
    for (const entry of day.hydration) {
      const volume = finite(entry.ml)
      if (volume != null) {
        hydration += volume
        hydrationCount += 1
      }
    }
    for (const record of day.rehab) rehab += finite(record.entries) ?? 0
  }

  const cards = [
    { label: "Wearable observations", value: observations, note: "Sum of daily counts" },
    {
      label: "Training completed", value: completedCount ? completed : null, unit: "min",
      note: trainingCount ? completedCount + " of " + trainingCount + " entries report minutes" : "No training entries",
    },
    { label: "Hydration logged", value: hydrationCount ? hydration : null, unit: "mL", note: "From saved entries" },
    { label: "Rehab entries", value: rehab, note: "From saved diaries" },
  ]
  const counts = period.days.map((day) => finite(day.wearables.observations) ?? 0)
  const peak = Math.max(1, ...counts)
  const untimed = finite(period.days[0].wearables.untimed_records) ?? 0

  return (
    <>
      <dl className="dashboard-metrics" aria-label="Period totals">
        {cards.map(({ label, value, unit, note }) => (
          <div key={label} className="dashboard-metric">
            <dt>{label}</dt>
            <dd>
              {value == null ? (
                <><span aria-hidden="true">—</span><span className="sr-only">No recorded value</span></>
              ) : number.format(value)}
              {unit && value != null && <small> {unit}</small>}
            </dd>
            <dd className="dashboard-metric-note">{note}</dd>
          </div>
        ))}
      </dl>
      <section className="dashboard-activity panel" aria-labelledby="dashboard-days-title">
        <div className="dashboard-section-head">
          <div>
            <h2 id="dashboard-days-title">Activity by day</h2>
            <p className="muted">Wearable observations · {period.timezone}</p>
          </div>
          <p className="muted">Select a day to inspect its sources.</p>
        </div>
        <div className="dashboard-chart" style={{ "--day-count": period.days.length }}>
          {period.days.map((day, index) => {
            const date = new Date(day.day)
            const count = counts[index]
            return (
              <button
                type="button"
                key={day.day}
                aria-label={fullDate.format(date) + ", " + number.format(count) + " wearable observations"}
                aria-pressed={selectedDay === day.day}
                onClick={() => onSelect(day.day)}
              >
                <span className="dashboard-chart-bar" aria-hidden="true">
                  <span style={{ height: (count / peak * 100) + "%" }} />
                </span>
                {/* Narrow screens show the compact count and a one-letter weekday (see globals.css). */}
                <strong aria-hidden="true">
                  <span className="dashboard-count-full">{number.format(count)}</span>
                  <span className="dashboard-count-compact">{compactNumber.format(count)}</span>
                </strong>
                <span className="dashboard-chart-date" aria-hidden="true">
                  <span className="dashboard-weekday-full">{weekday.format(date)}</span>
                  <span className="dashboard-weekday-initial">{weekdayInitial.format(date)}</span>
                  {" "}<span>{dayOfMonth.format(date)}</span>
                </span>
              </button>
            )
          })}
        </div>
        {untimed > 0 && <p className="dashboard-coverage">Across the workspace, {number.format(untimed)} untimed {untimed === 1 ? "record is" : "records are"} excluded from daily counts.</p>}
      </section>
    </>
  )
}

export default function DashboardPanel({ token, request, active, today, zone }) {
  // Until the owner edits or submits the form, the period is the seven days ending today.
  // `today` is re-read by the page each time this view is opened, so the default follows the
  // calendar when the workspace stays open past midnight.
  const defaults = useMemo(() => ({ day: shiftDay(today, -6), timezone: zone, days: "7" }), [today, zone])
  const [edited, setEdited] = useState(null)
  const [submitted, setSubmitted] = useState(null)
  const [refresh, setRefresh] = useState(0)
  const [result, setResult] = useState(null)
  const [selectedDay, setSelectedDay] = useState("")
  const [inspection, setInspection] = useState(null)
  const inspecting = useRef(null)
  const sourceButton = useRef(null)
  const filters = edited ?? defaults
  const query = useMemo(() => ({ params: submitted ?? defaults, refresh }), [submitted, defaults, refresh])
  const loading = result?.query !== query
  const period = loading ? null : result?.period
  const day = period?.days.find((entry) => entry.day === selectedDay) ?? period?.days.at(-1)
  const groups = day ? daySources(day) : []
  const hasInspection = Boolean(inspection) && groups.some(({ sources }) =>
    sources.some(({ kind, id }) => kind === inspection.kind && id === inspection.id))
  const partial = period?.incomplete_sources.length
    ? "Partial results for " + period.incomplete_sources.join(", ") + ". The summary reached its record limit."
    : ""
  let status = ""
  if (loading) status = "Loading your recorded activity…"
  else if (period) {
    status = "Showing " + (period.days.length === 1 ? "one day" : period.days.length + " days") +
      " from " + fullDate.format(new Date(period.days[0].day)) + "." + (partial && " " + partial)
  }

  useEffect(() => {
    if (!active) return
    const controller = new AbortController()
    async function load() {
      try {
        const response = await request(token, "/v1/workspace/dashboard?" + new URLSearchParams(query.params), {
          signal: controller.signal,
        }, { 422: "Check the date, time zone and workspace limits." })
        let summary = null
        try {
          summary = await response.json()
        } catch (failure) {
          if (isAbort(failure)) throw failure
        }
        if (controller.signal.aborted) return
        setResult(validPeriod(summary)
          ? { query, period: summary }
          : { query, error: "The dashboard summary was not in the expected format. Try again." })
      } catch (failure) {
        if (!controller.signal.aborted && !isAbort(failure)) setResult({ query, error: failure.message })
      }
    }
    load()
    return () => controller.abort()
  }, [active, query, request, token])

  useEffect(() => () => inspecting.current?.abort(), [])

  function clearInspection() {
    inspecting.current?.abort()
    setInspection(null)
  }

  function change(field, value) {
    setEdited({ ...filters, [field]: value })
  }

  function submit(event) {
    event.preventDefault()
    clearInspection()
    setSelectedDay("")
    const next = { ...filters, timezone: filters.timezone.trim() }
    // Submitting the untouched default keeps the form following the calendar.
    const custom = samePeriod(next, defaults) ? null : next
    setEdited(custom)
    setSubmitted(custom)
    setRefresh((value) => value + 1)
  }

  async function openSource({ kind, id, label, revision }) {
    inspecting.current?.abort()
    const controller = new AbortController()
    inspecting.current = controller
    setInspection({ kind, id, label, pending: true })
    try {
      const response = await request(token, sourcePaths[kind] + "/" + id, { signal: controller.signal }, {
        404: "This source is no longer available.",
      })
      const record = await response.json()
      if (!controller.signal.aborted) {
        setInspection({
          kind, id, label, revision: record.revision, digest: record.source_sha256,
          summaryRevision: revision !== record.revision ? revision : null,
        })
      }
    } catch (failure) {
      if (!controller.signal.aborted && !isAbort(failure)) setInspection({ kind, id, label, error: failure.message })
    }
  }

  return (
    <div className="health-dashboard">
      <section className="dashboard-filter" aria-labelledby="dashboard-filter">
        <div>
          <h2 id="dashboard-filter">Reporting period</h2>
          <p>Choose a start date and time zone.</p>
        </div>
        <form onSubmit={submit}>
          <label htmlFor="dashboard-day">Start date
            <input id="dashboard-day" type="date" required value={filters.day}
              onChange={(event) => change("day", event.target.value)} />
          </label>
          <label htmlFor="dashboard-days">Range
            <select id="dashboard-days" value={filters.days} onChange={(event) => change("days", event.target.value)}>
              <option value="1">One day</option><option value="7">Seven days</option>
            </select>
          </label>
          <label htmlFor="dashboard-zone">Time zone
            <input id="dashboard-zone" list={TIME_ZONE_LIST} required value={filters.timezone} maxLength={100}
              spellCheck="false"
              onChange={(event) => change("timezone", event.target.value)} />
          </label>
          <button type="submit" className="primary" disabled={loading}>Show dashboard</button>
        </form>
      </section>
      {/* Always mounted, so screen readers announce each change of its text. */}
      <p className={loading ? "panel" : "sr-only"} role="status">{status}</p>
      {!loading && result?.error && <p className="panel error" role="alert">{result.error}</p>}
      {period && (
        <>
          {partial && <p className="dashboard-notice">{partial}</p>}
          <PeriodOverview period={period} selectedDay={day.day} onSelect={(date) => {
            clearInspection()
            setSelectedDay(date)
          }} />
          <section className="dashboard-day panel" aria-labelledby="dashboard-day-title">
            <div className="dashboard-section-head">
              <div>
                <h2 id="dashboard-day-title">{fullDate.format(new Date(day.day))}</h2>
                <p className="muted">{number.format(day.day_seconds / 3600)} hours · {number.format(day.wearables.observations)} wearable observations</p>
              </div>
            </div>
            <div className="dashboard-sources">
              {groups.map(({ title, sources }) => (
                <section key={title}>
                  <h3>{title}</h3>
                  {sources.length === 0 ? <p className="muted">No records for this date.</p> : (
                    <ul>
                      {sources.map((source) => (
                        <li key={source.kind + "/" + source.id}>
                          <button type="button" aria-pressed={inspection?.id === source.id && inspection?.kind === source.kind}
                            onClick={(event) => {
                              sourceButton.current = event.currentTarget
                              openSource(source)
                            }}>
                            {source.label} <code title={source.id}>{source.id.slice(-8)}</code>
                          </button>
                          {source.detail && <span>{source.detail}</span>}
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
              ))}
            </div>
            {/* The status region stays mounted while no source is open, so opening one is announced. */}
            <div className={hasInspection ? "dashboard-inspection open" : "dashboard-inspection"}>
              <div>
                {hasInspection && <h3>{inspection.label}</h3>}
                <div role="status">
                  {hasInspection && inspection.pending && "Opening source…"}
                  {hasInspection && !inspection.pending && !inspection.error && (
                    <>
                      <code>{inspection.id}</code>
                      {inspection.revision && <span> · Revision {inspection.revision}</span>}
                      {inspection.digest && <span> · SHA-256 <code>{inspection.digest}</code></span>}
                      {inspection.summaryRevision && <span> · Summary used revision {inspection.summaryRevision}. Refresh the dashboard for the latest values.</span>}
                    </>
                  )}
                </div>
                {hasInspection && inspection.error && <p className="error" role="alert">{inspection.error}</p>}
              </div>
              {hasInspection && (
                <button type="button" onClick={() => {
                  clearInspection()
                  sourceButton.current?.focus()
                }}>Close source</button>
              )}
            </div>
          </section>
        </>
      )}
    </div>
  )
}
