"use client"

import { useState } from "react"

const fixtures = {
  meals: {
    synthetic: true, week_start: "2026-02-02", allergens: ["milk"],
    budget: { amount: "6.00", currency: "AUD" },
    meals: [{ day: "2026-02-02", slot: "breakfast", items: [{ food_id: "fixture-oats", amount: "1", unit: "serving" }] }],
  },
  supplement: {
    synthetic: true,
    record: { id: "fixture-log", day: "2026-02-02", product_id: "fixture-supplement-a", interaction_flag: "unknown" },
  },
}

function ReviewForm({ token, request, kind, title }) {
  const [draft, setDraft] = useState(() => JSON.stringify(fixtures[kind], null, 2))
  const [result, setResult] = useState(null)
  const [saved, setSaved] = useState(null)
  const [id, setId] = useState("")
  const [error, setError] = useState("")
  const [pending, setPending] = useState(false)
  const supplement = kind === "supplement"

  async function run(operation) {
    setPending(true)
    setError("")
    try {
      await operation()
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending(false)
    }
  }

  function submit(event) {
    event.preventDefault()
    run(async () => {
      const values = JSON.parse(draft)
      const targetId = saved?.id || crypto.randomUUID()
      const options = { headers: { "Content-Type": "application/json" } }
      const response = await request(token, supplement ? `/v1/records/supplement/${targetId}` : "/v1/nutrition/meal-plan", {
        ...options,
        method: supplement ? "PUT" : "POST",
        body: JSON.stringify(supplement ? { ...values, revision: saved?.revision ?? 0 } : values),
      }, { 422: "Check the synthetic fixtures, constraints and required fields." })
      const data = await response.json()
      if (supplement) {
        setSaved(data)
        setId(data.id)
      }
      setResult(supplement ? data.payload : data)
    })
  }

  return (
    <section className="panel capture-panel" aria-labelledby={`planning-${kind}-title`}>
      <h2 id={`planning-${kind}-title`}>{title}</h2>
      <form onSubmit={submit}>
        <label htmlFor={`planning-${kind}-data`}>Synthetic {supplement ? "supplement entry" : "meal plan"} JSON</label>
        <textarea id={`planning-${kind}-data`} rows={10} style={{ width: "100%" }} value={draft} required onChange={(event) => setDraft(event.target.value)} />
        <button type="submit" disabled={pending}>{supplement ? "Save supplement entry" : "Check plan constraints"}</button>
      </form>
      {supplement && (
        <form onSubmit={(event) => {
          event.preventDefault()
          run(async () => {
            const response = await request(token, `/v1/records/supplement/${encodeURIComponent(id.trim())}`)
            const data = await response.json()
            setSaved(data)
            setResult(data.payload)
            setDraft(JSON.stringify(data.payload.input, null, 2))
          })
        }}>
          <label htmlFor="supplement-lookup">Saved supplement ID</label>
          <input id="supplement-lookup" required value={id} maxLength={36} onChange={(event) => setId(event.target.value)} />
          <button type="submit" disabled={pending}>Open supplement entry</button>
        </form>
      )}
      {error && <p role="alert" className="error">{error}</p>}
      {result && (
        <div role="status">
          <p>{supplement ? `Supplement revision ${saved.revision} · ${result.result.status.replaceAll("_", " ")}` : `Meal plan ${result.status}`}</p>
          {!supplement && result.status === "blocked" && <ul>{result.blockers.map((block, index) => <li key={index}>{block.reason.replaceAll("_", " ")}</li>)}</ul>}
          {!supplement && result.status === "ready" && <p>{result.budget.total} {result.budget.currency} · {result.grocery_list.length} grocery items</p>}
        </div>
      )}
    </section>
  )
}

export default function MealPlanPanel({ token, request }) {
  return (
    <div className="workspace">
      <ReviewForm token={token} request={request} kind="meals" title="Meal plan constraints" />
      <ReviewForm token={token} request={request} kind="supplement" title="Separate supplement log" />
    </div>
  )
}
