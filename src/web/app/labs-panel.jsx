"use client"

import { useState } from "react"

const fixture = {
  synthetic: true,
  report_id: "fixture-lab-first",
  collected_at: "2026-01-04T09:00:00+11:00",
  observations: [{ code: "fixture-protein", value: "1500", unit: "mg/L", flag: "H" }],
}
const amendment = {
  ...fixture,
  report_id: "fixture-lab-amendment",
  amends: fixture.report_id,
  observations: [{ code: "fixture-protein", value: "1.6", unit: "g/L", flag: "H" }],
}
const statusMessages = { 422: "Check the synthetic report fields, amendment links and review selections." }
const jsonText = (payload) => JSON.stringify(payload, null, 2)

export default function LabsPanel({ token, request }) {
  const [reportText, setReportText] = useState(() => jsonText(fixture))
  const [reports, setReports] = useState([])
  const [confirmed, setConfirmed] = useState([])
  const [trends, setTrends] = useState(null)
  const [pending, setPending] = useState("")
  const [error, setError] = useState("")

  async function submit(path, payload, message) {
    setPending(message)
    setError("")
    try {
      const response = await request(token, path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }, statusMessages)
      return await response.json()
    } catch (failure) {
      setError(failure.message)
      return null
    } finally {
      setPending("")
    }
  }

  async function preview(event) {
    event.preventDefault()
    let raw
    try {
      raw = JSON.parse(reportText)
    } catch {
      setError("Enter a valid synthetic JSON report.")
      return
    }
    if (raw?.synthetic !== true) {
      setError("Use a report explicitly marked as synthetic.")
      return
    }
    const prepared = await submit("/v1/labs/preview", raw, "Preparing report review…")
    if (!prepared) return
    const next = [...reports.filter(({ preview }) => preview.report_id !== prepared.report_id), { raw, preview: prepared }]
    const validIds = new Set(next.flatMap(({ preview }) => preview.observations.map(({ review_id }) => review_id)))
    setReports(next)
    setConfirmed((previous) => previous.filter((id) => validIds.has(id)))
    setTrends(null)
  }

  function review(id, checked) {
    setConfirmed((previous) => checked ? [...previous, id] : previous.filter((value) => value !== id))
    setTrends(null)
  }

  async function loadTrends() {
    setTrends(null)
    setTrends(await submit("/v1/labs/trends", {
      synthetic: true,
      reports: reports.map(({ raw }) => raw),
      confirmed,
    }, "Loading verified trends…"))
  }

  const inputStyle = { display: "block", width: "100%", minHeight: "13rem", font: "inherit" }
  const checkboxStyle = { display: "inline-block", width: "auto", minHeight: "auto", marginRight: ".45rem" }

  return (
    <div className="workspace">
      <section className="panel access-panel" aria-labelledby="lab-preview-title">
        <h2 id="lab-preview-title">Synthetic lab report</h2>
        <form onSubmit={preview}>
          <label htmlFor="lab-report-input">Synthetic report JSON</label>
          <textarea id="lab-report-input" style={inputStyle} value={reportText}
            onChange={(event) => setReportText(event.target.value)} spellCheck="false" required />
          <button type="submit" className="primary" disabled={Boolean(pending)}>Preview report</button>
          <button type="button" disabled={Boolean(pending)} onClick={() => setReportText(jsonText(amendment))}>Load amendment fixture</button>
        </form>
        {pending && <p role="status">{pending}</p>}
        {error && <p className="error" role="alert">{error}</p>}
      </section>
      {reports.length > 0 && (
        <section className="panel" aria-labelledby="lab-verify-title">
          <h2 id="lab-verify-title">Verify results against the report</h2>
          {reports.map(({ preview: report }) => (
            <div key={report.report_id} className="wearable-provenance">
              <h3>{report.report_id}</h3>
              {report.amends && <p className="muted">Amends {report.amends}</p>}
              <ul className="wearable-record-list">
                {report.observations.map((row) => (
                  <li key={row.review_id} className="wearable-record">
                    <p><strong>{row.code}</strong> · {row.original_value} {row.original_unit}</p>
                    <p><time dateTime={row.reported_timestamp}>{row.reported_timestamp}</time></p>
                    {row.flag && <p>Source flag: {row.flag}</p>}
                    <label>
                      <input type="checkbox" style={checkboxStyle} checked={confirmed.includes(row.review_id)}
                        disabled={Boolean(pending)} onChange={(event) => review(row.review_id, event.target.checked)} />
                      Verified {row.code} from {report.report_id}
                    </label>
                  </li>
                ))}
              </ul>
            </div>
          ))}
          <button type="button" className="primary" disabled={!confirmed.length || Boolean(pending)} onClick={loadTrends}>Show verified trends</button>
        </section>
      )}
      {trends && (
        <section className="panel" aria-labelledby="lab-trends-title">
          <h2 id="lab-trends-title">Verified trends</h2>
          {trends.series.length === 0 && <p role="status">No current verified observations were returned.</p>}
          {trends.series.map((series) => (
            <div className="wearable-provenance" key={`${series.code}:${series.unit}`}>
              <h3>{series.code} ({series.unit})</h3>
              <ul>
                {series.observations.map((row) => (
                  <li key={row.review_id}>
                    <time dateTime={row.collected_at}>{row.collected_at}</time> · <strong>{row.value} {row.unit}</strong> · {row.report_id}
                    {row.flag && ` · Source flag: ${row.flag}`}
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </section>
      )}
    </div>
  )
}
