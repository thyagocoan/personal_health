"use client"

import { useState } from "react"

const example = {
  diary: {
    synthetic: true,
    consent: { id: "fixture-diary-consent", version: 1, scope: "rehab_diary", status: "granted", recorded_on: "2026-01-01" },
    entries: [{ id: "fixture-day", day: "2026-01-02", activity: "walking", adherence: "completed", duration_minutes: 20 }],
  },
  plan_review: {
    synthetic: true,
    consent: { id: "fixture-plan-consent", version: 1, scope: "rehab_plan_review", status: "granted", recorded_on: "2026-01-01" },
    plan: {
      id: "fixture-plan", version: 1, created_on: "2026-01-02",
      activities: ["walking", "rest"], evidence_refs: [{ id: "rehab-review-evidence", version: 1 }],
    },
  },
}
const messages = { 404: "The rehab record is unavailable.", 409: "Open the current revision before editing.", 422: "Check the synthetic consent, dated diary entries and plan review." }
const pretty = (value) => JSON.stringify(value, null, 2)

export default function RehabPanel({ token, request }) {
  const [text, setText] = useState(() => pretty(example))
  const [id, setId] = useState("")
  const [record, setRecord] = useState(null)
  const [pending, setPending] = useState(false)
  const [notice, setNotice] = useState("")
  const [error, setError] = useState("")

  function show(saved) {
    const { diary, plan_review: plan } = saved.payload
    setRecord(saved)
    setId(saved.id)
    setText(pretty({
      diary: { synthetic: true, consent: diary.consent, entries: diary.entries },
      plan_review: { synthetic: true, consent: plan.consent, plan: plan.plan, ...(plan.review ? { review: plan.review } : {}) },
    }))
  }

  async function run(operation) {
    setPending(true)
    setNotice("")
    setError("")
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
      let values
      try {
        values = JSON.parse(text)
      } catch {
        throw new Error("Enter valid synthetic rehab JSON.")
      }
      const target = record?.id ?? crypto.randomUUID()
      const response = await request(token, `/v1/records/rehab/${target}`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...values, synthetic: true, revision: record?.revision ?? 0 }),
      }, messages)
      show(await response.json())
      setNotice("Synthetic rehab record saved.")
    })
  }

  function open(event) {
    event.preventDefault()
    run(async () => {
      const response = await request(token, `/v1/records/rehab/${encodeURIComponent(id.trim())}`, {}, messages)
      show(await response.json())
      setNotice("Synthetic rehab record opened.")
    })
  }

  function prepareReview() {
    const savedPlan = record.payload.plan_review
    try {
      const draft = JSON.parse(text)
      const block = draft.plan_review
      if (pretty(block.plan) !== pretty(savedPlan.plan) || pretty(block.consent) !== pretty(savedPlan.consent)) {
        throw new Error()
      }
      block.review = {
        plan_id: savedPlan.plan.id,
        plan_version: savedPlan.plan.version,
        plan_digest: savedPlan.plan_digest,
        consent_id: savedPlan.consent.id,
        consent_version: savedPlan.consent.version,
        reviewer: "synthetic-clinician",
        reviewed_on: [savedPlan.plan.created_on, savedPlan.consent.recorded_on].sort().at(-1),
        decision: "approved",
      }
      setText(pretty(draft))
      setError("")
      setNotice("Synthetic reviewer fixture added to the editor. Save to record it.")
    } catch {
      setError("Save the current plan and consent before preparing its review fixture.")
    }
  }

  function remove() {
    if (!window.confirm("Delete this synthetic rehab diary and plan review?")) return
    run(async () => {
      const response = await request(token, `/v1/records/rehab/${record.id}`, { method: "DELETE" }, messages)
      setRecord(null)
      setText(pretty(example))
      setNotice(response.status === 202 ? "Record hidden. Local deletion is finishing." : "Synthetic rehab record deleted.")
    })
  }

  return (
    <section className="panel capture-panel" aria-labelledby="rehab-record-title">
      <h2 id="rehab-record-title">Synthetic rehab diary and plan review</h2>
      <div className="capture-forms">
        <form onSubmit={save}>
          <label htmlFor="rehab-record-input">Synthetic rehab JSON</label>
          <textarea id="rehab-record-input" style={{ width: "100%", minHeight: "18rem", font: "inherit" }}
            value={text} spellCheck="false" required onChange={(event) => setText(event.target.value)} />
          <button type="submit" className="primary" disabled={pending}>Save rehab record</button>
          {record && <button type="button" disabled={pending} onClick={prepareReview}>Prepare synthetic reviewer fixture</button>}
        </form>
        <div>
          <form onSubmit={open}>
            <label htmlFor="rehab-record-id">Rehab record ID</label>
            <input id="rehab-record-id" value={id} onChange={(event) => setId(event.target.value)} required />
            <button type="submit" disabled={pending || !id.trim()}>Open rehab record</button>
            <button type="button" disabled={pending} onClick={() => { setId(""); setRecord(null); setText(pretty(example)); setNotice(""); setError("") }}>New example</button>
          </form>
          {record && (
            <div className="wearable-provenance">
              <p>Revision {record.revision} · {record.payload.plan_review.status.replaceAll("_", " ")}</p>
              <p className="muted">Synthetic review evidence only.</p>
              <ul>{record.payload.diary.entries.map((entry) => <li key={entry.id}>{entry.day} · {entry.activity}{entry.duration_minutes != null && ` · ${entry.duration_minutes} min`}</li>)}</ul>
              <button type="button" className="danger-outline" disabled={pending} onClick={remove}>Delete rehab record</button>
            </div>
          )}
        </div>
      </div>
      {(pending || notice) && <p role="status">{pending ? "Working with the rehab record…" : notice}</p>}
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  )
}
