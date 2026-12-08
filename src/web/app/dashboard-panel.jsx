"use client"

import { useState } from "react"

const sourcePaths = {
  insole: "/v1/sessions",
  wearable: "/v1/wearable-imports",
  diary: "/v1/records/diary",
  training: "/v1/records/training",
  capture: "/v1/records/capture",
  rehab: "/v1/records/rehab",
}

export default function DashboardPanel({ token, request }) {
  const [period, setPeriod] = useState(null)
  const [source, setSource] = useState(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState("")

  async function load(event) {
    event.preventDefault()
    setPending(true)
    setError("")
    setSource(null)
    try {
      const query = new URLSearchParams(new FormData(event.currentTarget))
      const response = await request(token, `/v1/workspace/dashboard?${query}`, {}, {
        422: "Check the date, time zone and workspace limits.",
      })
      setPeriod(await response.json())
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending(false)
    }
  }

  async function openSource(kind, id) {
    setSource(null)
    setError("")
    try {
      const response = await request(token, `${sourcePaths[kind]}/${id}`, {}, {
        404: "This source is no longer available.",
      })
      const record = await response.json()
      setSource({ kind, id, revision: record.revision, digest: record.source_sha256 })
    } catch (failure) {
      setError(failure.message)
    }
  }

  function link(kind, id, name) {
    return <li key={id}><button type="button" onClick={() => openSource(kind, id)}>{name}</button> <code>{id}</code></li>
  }

  return (
    <div className="workspace">
      <section className="panel access-panel" aria-labelledby="dashboard-filter">
        <h2 id="dashboard-filter">Reporting period</h2>
        <form onSubmit={load}>
          <label htmlFor="dashboard-day">First date</label>
          <input id="dashboard-day" name="day" type="date" required defaultValue={new Date().toISOString().slice(0, 10)} />
          <label htmlFor="dashboard-zone">IANA time zone</label>
          <input id="dashboard-zone" name="timezone" required defaultValue="UTC" maxLength={100} />
          <label htmlFor="dashboard-days">Days</label>
          <select id="dashboard-days" name="days"><option value="1">One day</option><option value="7">Seven days</option></select>
          <button type="submit" className="primary" disabled={pending}>Show dashboard</button>
        </form>
        {error && <p role="alert" className="error">{error}</p>}
        {source && <p role="status">Opened {source.kind} {source.id}{source.revision ? ` · revision ${source.revision}` : ""}{source.digest ? ` · SHA-256 ${source.digest}` : ""}</p>}
      </section>
      {period && (
        <section className="panel" aria-labelledby="dashboard-days-title">
          <h2 id="dashboard-days-title">Recorded days in {period.timezone}</h2>
          {period.incomplete_sources.length > 0 && <p>Partial results for {period.incomplete_sources.join(", ")}. The summary reached its record limit.</p>}
          {period.days.map((day) => (
            <section key={day.day}>
              <h3>{day.day}</h3>
              <p>{day.day_seconds / 3600} hours · {day.wearables.observations} wearable observations · {day.wearables.untimed_records} untimed in the workspace</p>
              <ul>
                {day.wearables.source_ids.map((id) => link("wearable", id, "Inspect wearable source"))}
                {day.insole_ids.map((id) => link("insole", id, "Inspect insole source"))}
                {day.diaries.map(({ id, energy }) => link("diary", id, energy.state === "missing" ? "Diary energy unavailable" : `Diary: ${energy.amount} ${energy.unit}${energy.state === "partial" ? " (partial)" : ""}`))}
                {day.training.map(({ id, sport, planned_minutes, completed_minutes }) => link("training", id, `${sport}: planned ${planned_minutes ?? "unavailable"}, completed ${completed_minutes ?? "unavailable"} minutes`))}
                {day.hydration.map(({ id, ml }) => link("capture", id, `Hydration: ${ml} ml`))}
                {day.rehab.map(({ id, entries }) => link("rehab", id, `Rehab: ${entries} entries`))}
              </ul>
            </section>
          ))}
        </section>
      )}
    </div>
  )
}
