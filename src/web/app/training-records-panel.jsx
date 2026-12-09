"use client"

import { useState } from "react"

const empty = {
  day: "2026-12-08", sport: "running", planned_minutes: "", completed_minutes: "", effort: "",
  splits: "", preferred_source: "", import_id: "", index: "",
}
const quantities = [["planned_minutes", "Planned minutes", 1440], ["completed_minutes", "Completed minutes", 1440], ["effort", "Effort (0–10)", 10]]
const messages = { 404: "The training record is unavailable.", 409: "Open the current revision before editing.", 422: "Check the training fields and selected workout." }

export default function TrainingRecordsPanel({ token, request }) {
  const [draft, setDraft] = useState(empty)
  const [record, setRecord] = useState(null)
  const [id, setId] = useState("")
  const [pending, setPending] = useState(false)
  const [notice, setNotice] = useState("")
  const [error, setError] = useState("")

  function change(event) {
    const { name, value } = event.target
    setDraft((previous) => ({ ...previous, [name]: value }))
  }

  function show(saved) {
    const { payload } = saved
    setRecord(saved)
    setId(saved.id)
    setDraft({
      ...empty,
      day: payload.day,
      sport: payload.sport,
      ...Object.fromEntries(quantities.map(([key]) => [key, payload[key] ?? ""])),
      splits: (payload.splits_seconds ?? []).join(", "),
      preferred_source: payload.preferred_source ?? "",
      import_id: payload.workout?.import_id ?? "",
      index: payload.workout?.index ?? "",
    })
  }

  async function run(operation) {
    setPending(true)
    setError("")
    setNotice("")
    try {
      await operation()
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending(false)
    }
  }

  function save(event) {
    event.preventDefault()
    run(async () => {
      const target = record?.id ?? crypto.randomUUID()
      const payload = { synthetic: true, revision: record?.revision ?? 0, day: draft.day, sport: draft.sport }
      for (const [key] of quantities) {
        if (draft[key] !== "") payload[key] = Number(draft[key])
      }
      if (draft.splits.trim()) {
        const splits = draft.splits.split(",").map((split) => split.trim())
        if (splits.some((split) => !/^[1-9][0-9]*$/.test(split))) throw new Error("Enter positive split seconds separated by commas.")
        payload.splits_seconds = splits.map(Number)
      }
      if (draft.preferred_source) payload.preferred_source = draft.preferred_source
      if (draft.import_id.trim() || draft.index !== "") {
        if (!draft.import_id.trim() || draft.index === "") throw new Error("Include the import ID and the workout’s zero-based index.")
        payload.workout = { import_id: draft.import_id.trim(), index: Number(draft.index) }
      }
      const response = await request(token, `/v1/records/training/${target}`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      }, messages)
      show(await response.json())
      setNotice("Training annotation saved.")
    })
  }

  function open(event) {
    event.preventDefault()
    run(async () => {
      const response = await request(token, `/v1/records/training/${encodeURIComponent(id.trim())}`, {}, messages)
      show(await response.json())
      setNotice("Training annotation opened.")
    })
  }

  function remove() {
    if (!window.confirm("Delete this synthetic training annotation?")) return
    run(async () => {
      const response = await request(token, `/v1/records/training/${record.id}`, { method: "DELETE" }, messages)
      setRecord(null)
      setDraft(empty)
      setNotice(response.status === 202 ? "Annotation hidden. Local deletion is finishing." : "Training annotation deleted.")
    })
  }

  return (
    <section className="panel capture-panel" aria-labelledby="training-record-title">
      <h2 id="training-record-title">Synthetic training annotations</h2>
      <div className="capture-forms">
        <form onSubmit={save}>
          <label htmlFor="training-day">Training date</label>
          <input type="date" id="training-day" name="day" value={draft.day} onChange={change} required />
          <label htmlFor="training-sport">Sport</label>
          <select id="training-sport" name="sport" value={draft.sport} onChange={change}>
            {["running", "cycling", "walking", "other"].map((sport) => <option key={sport}>{sport}</option>)}
          </select>
          {quantities.map(([key, label, limit]) => (
            <div className="wearable-record-details" key={key}>
              <label htmlFor={`training-${key}`}>{label}</label>
              <input type="number" id={`training-${key}`} name={key} min="0" max={limit} value={draft[key]} onChange={change} />
            </div>
          ))}
          <label htmlFor="training-splits">Split times in seconds, separated by commas</label>
          <input id="training-splits" name="splits" value={draft.splits} onChange={change} placeholder="60, 62" />
          <label htmlFor="training-source">Preferred wearable source</label>
          <select id="training-source" name="preferred_source" value={draft.preferred_source} onChange={change}>
            <option value="">Any source</option>
            {["apple-health", "fit", "tcx", "gpx", "csv"].map((source) => <option key={source}>{source}</option>)}
          </select>
          <label htmlFor="training-import">Linked wearable import ID (optional)</label>
          <input id="training-import" name="import_id" value={draft.import_id} onChange={change} />
          <label htmlFor="training-index">Workout’s zero-based index</label>
          <input id="training-index" name="index" type="number" min="0" value={draft.index} onChange={change} />
          <button type="submit" className="primary" disabled={pending}>Save training annotation</button>
        </form>
        <div>
          <form onSubmit={open}>
            <label htmlFor="training-record-id">Training record ID</label>
            <input id="training-record-id" value={id} onChange={(event) => setId(event.target.value)} required />
            <button type="submit" disabled={pending || !id.trim()}>Open training annotation</button>
            <button type="button" disabled={pending} onClick={() => { setId(""); setRecord(null); setDraft(empty); setNotice(""); setError("") }}>New annotation</button>
          </form>
          {record && (
            <div className="wearable-provenance">
              <p>Saved revision {record.revision}</p>
              {record.payload.workout && (
                <dl className="details-list">
                  <div><dt>Recorded workout</dt><dd>{record.payload.workout.original?.value ?? "Source unavailable"}</dd></div>
                  <div><dt>Source SHA-256</dt><dd>{record.payload.workout.source_sha256}</dd></div>
                </dl>
              )}
              <button type="button" className="danger-outline" disabled={pending} onClick={remove}>Delete training annotation</button>
            </div>
          )}
        </div>
      </div>
      {(pending || notice) && <p role="status">{pending ? "Working with the training record…" : notice}</p>}
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  )
}
