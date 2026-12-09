"use client"

import { useState } from "react"

const sources = {
  fit: "FIT",
  tcx: "TCX",
  "apple-health": "Apple Health",
  gpx: "GPX",
  csv: "CSV",
}

export default function TimelinePanel({ token, request }) {
  const [day, setDay] = useState(() => new Date().toISOString().slice(0, 10))
  const [timezone, setTimezone] = useState("UTC")
  const [preferred, setPreferred] = useState("")
  const [annotationId, setAnnotationId] = useState("")
  const [result, setResult] = useState(null)
  const [limit, setLimit] = useState(50)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState("")

  async function load(event) {
    event.preventDefault()
    setPending(true)
    setResult(null)
    setError("")
    const query = new URLSearchParams({ day, timezone: timezone.trim() })
    if (preferred) query.set("preferred", preferred)
    if (annotationId.trim()) query.set("annotation_id", annotationId.trim())
    try {
      const response = await request(token, `/v1/wearables/timeline?${query}`, {}, {
        422: "Check the date, time zone, preferred source and timeline limits.",
        404: "The training annotation is unavailable for the selected date.",
      })
      setResult(await response.json())
      setLimit(50)
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending(false)
    }
  }

  return (
    <div className="workspace">
      <section className="panel access-panel" aria-labelledby="timeline-filter-title">
        <h2 id="timeline-filter-title">Daily timeline</h2>
        <form onSubmit={load}>
          <label htmlFor="timeline-day">Date</label>
          <input id="timeline-day" type="date" required value={day} onChange={(event) => setDay(event.target.value)} />
          <label htmlFor="timeline-timezone">Time zone</label>
          <input id="timeline-timezone" list="timeline-timezones" required value={timezone} onChange={(event) => setTimezone(event.target.value)} />
          <datalist id="timeline-timezones">
            <option value="UTC" /><option value="Australia/Sydney" /><option value="America/New_York" />
          </datalist>
          <label htmlFor="timeline-source">Preferred workout source</label>
          <select id="timeline-source" value={preferred} onChange={(event) => setPreferred(event.target.value)}>
            <option value="">Default</option>
            {Object.entries(sources).map(([id, label]) => <option value={id} key={id}>{label}</option>)}
          </select>
          <label htmlFor="timeline-annotation">Saved training annotation ID</label>
          <input id="timeline-annotation" value={annotationId} maxLength={36} onChange={(event) => setAnnotationId(event.target.value)} />
          <button type="submit" className="primary" disabled={pending}>{pending ? "Loading timeline…" : "Load timeline"}</button>
        </form>
        {error && <p className="error" role="alert">{error}</p>}
      </section>
      {result && (
        <section className="panel" aria-labelledby="timeline-results-title">
          <h2 id="timeline-results-title">{result.day} · {result.timezone}</h2>
          <p role="status">{result.events.length} observations across a {result.day_seconds / 3600}-hour calendar day.</p>
          {result.untimed_records_excluded > 0 && <p>Untimed records excluded: {result.untimed_records_excluded}</p>}
          <p className="muted">Event and interval timestamps are shown in UTC.</p>
          {result.annotation && <p>Training annotation revision {result.annotation.revision} applied.</p>}
          <ul className="wearable-record-list">
            {result.events.slice(0, limit).map((event) => (
              <li className="wearable-record" key={event.event_id}>
                <div className="wearable-record-heading">
                  <h3>{event.metric.replaceAll("_", " ")}</h3>
                  <strong>{event.value ?? "Unavailable"}{event.unit ? ` ${event.unit}` : ""}</strong>
                </div>
                <p><time dateTime={event.start_at}>{event.start_at}</time>{event.end_at && <> to <time dateTime={event.end_at}>{event.end_at}</time></>}</p>
                <p className="muted">{sources[event.format] ?? event.format}{event.overlaps_with && " · Overlaps the preferred workout"}</p>
                {event.end_provenance === "tcx-lap-start-and-duration" && <p className="muted">Workout end derived from recorded TCX lap timing.</p>}
              </li>
            ))}
          </ul>
          <details className="wearable-provenance">
            <summary>Gaps between recorded intervals ({result.gaps_between_recorded_intervals.length})</summary>
            <p className="muted">These gaps describe recording coverage.</p>
            <ul>
              {result.gaps_between_recorded_intervals.slice(0, limit).map((gap) => (
                <li key={gap.start_at}><time dateTime={gap.start_at}>{gap.start_at}</time> to <time dateTime={gap.end_at}>{gap.end_at}</time></li>
              ))}
            </ul>
          </details>
          {Math.max(result.events.length, result.gaps_between_recorded_intervals.length) > limit && (
            <button type="button" onClick={() => setLimit(limit + 50)}>Show more timeline results</button>
          )}
        </section>
      )}
    </div>
  )
}
