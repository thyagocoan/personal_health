"use client"

import { useEffect, useState } from "react"

const methods = {
  manual: "Manual food entry",
  photo: "Photo fixture metadata",
  voice: "Voice fixture metadata",
  barcode: "Fixture barcode",
  hydration: "Hydration",
}
const fluids = ["water", "coffee", "tea", "milk", "sports_drink", "other"]
const statusMessages = { 422: "Check the synthetic fixture, selected food and amount." }
const defaultAmount = "1"

export default function NutritionCapturePanel({ token, request, onFood, diaryFull }) {
  const [method, setMethod] = useState("manual")
  const [catalog, setCatalog] = useState([])
  const [saved, setSaved] = useState([])
  const [next, setNext] = useState(null)
  const [recordId, setRecordId] = useState("")
  const [day, setDay] = useState(() => new Date().toISOString().slice(0, 10))
  const [draft, setDraft] = useState(null)
  const [confirmed, setConfirmed] = useState(null)
  const [pending, setPending] = useState("")
  const [error, setError] = useState("")

  useEffect(() => {
    const controller = new AbortController()
    request(token, "/v1/nutrition/catalog", { signal: controller.signal })
      .then((response) => response.json())
      .then((data) => { if (!controller.signal.aborted) setCatalog(data) })
      .catch((failure) => { if (!controller.signal.aborted) setError(failure.message) })
    return () => controller.abort()
  }, [token, request])

  async function submit(path, payload, message, requestMethod = "POST") {
    setPending(message)
    setError("")
    try {
      const response = await request(token, path, {
        method: requestMethod,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ synthetic: true, ...payload }),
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
    const fields = new FormData(event.currentTarget)
    const payload = { method, ...Object.fromEntries(fields) }
    if (!payload.food_id) delete payload.food_id
    setDraft(null)
    setRecordId("")
    setConfirmed(null)
    setDraft(await submit("/v1/nutrition/drafts", payload, "Preparing draft…"))
  }

  async function confirm(event) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const id = recordId || crypto.randomUUID()
    setRecordId(id)
    const response = await submit(`/v1/records/capture/${id}`, {
      revision: 0,
      day,
      type: "confirmation",
      confirmation: { synthetic: true, draft, confirm: true, ...Object.fromEntries(fields) },
    }, "Confirming entry…", "PUT")
    if (response) {
      setConfirmed(response.payload.entry)
      setDraft(null)
      setRecordId("")
      setSaved((previous) => [response, ...previous.filter((entry) => entry.id !== response.id)])
    }
  }

  async function readSaved(cursor) {
    setPending("Opening saved captures…")
    setError("")
    try {
      const query = new URLSearchParams({ details: "true" })
      if (cursor) query.set("after", cursor)
      const response = await request(token, `/v1/records/capture?${query}`)
      const page = await response.json()
      setSaved((previous) => cursor
        ? [...previous, ...page.records.filter((item) => !previous.some(({ id }) => id === item.id))]
        : page.records)
      setNext(page.next)
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending("")
    }
  }

  async function saveFavorite() {
    const record = await submit(`/v1/records/capture/${crypto.randomUUID()}`, {
      revision: 0, day, type: "favorite", food_id: confirmed.food_id,
    }, "Saving favorite…", "PUT")
    if (record) setSaved((previous) => [record, ...previous])
  }

  const favorites = [...new Set(saved.filter(({ payload }) => payload.type === "favorite").map(({ payload }) => payload.food.id))]
  const fluidsLogged = saved.filter(({ payload }) => payload.entry?.volume_ml)
  const hydration = draft?.input.method === "hydration"
  const foodName = (id) => catalog.find((food) => food.id === id)?.name ?? id

  return (
    <div className="workspace">
      <section className="panel access-panel" aria-labelledby="capture-draft-title">
        <h2 id="capture-draft-title">Create a nutrition draft</h2>
        <p className="muted">Photo and voice fixtures use metadata IDs only.</p>
        <form onSubmit={preview}>
          <label htmlFor="nutrition-method">Capture method</label>
          <select id="nutrition-method" value={method} disabled={Boolean(pending)} onChange={(event) => {
            setMethod(event.target.value)
            setDraft(null)
            setConfirmed(null)
            setError("")
          }}>
            {Object.entries(methods).map(([id, label]) => <option value={id} key={id}>{label}</option>)}
          </select>
          {method === "manual" && (
            <>
              <label htmlFor="draft-food">Preview a synthetic food</label>
              <select id="draft-food" name="food_id">
                <option value="">Choose during review</option>
                {favorites.length > 0 && (
                  <optgroup label="Favorites">
                    {favorites.map((id) => <option key={id} value={id}>{foodName(id)}</option>)}
                  </optgroup>
                )}
                {catalog.filter(({ id }) => !favorites.includes(id)).map(({ id, name }) => <option key={id} value={id}>{name}</option>)}
              </select>
            </>
          )}
          {["photo", "voice"].includes(method) && (
            <>
              <label htmlFor="draft-fixture">Synthetic fixture ID</label>
              <input key={method} id="draft-fixture" name="fixture_id" defaultValue={method === "photo" ? "photo-blurry" : "voice-ambiguous"} required maxLength={48} />
            </>
          )}
          {method === "barcode" && (
            <>
              <label htmlFor="draft-barcode">Synthetic barcode</label>
              <input id="draft-barcode" name="barcode" inputMode="numeric" defaultValue="0200000000011" required maxLength={14} />
            </>
          )}
          {method === "hydration" && (
            <>
              <label htmlFor="draft-fluid">Fluid type</label>
              <select id="draft-fluid" name="fluid_type">
                {fluids.map((fluid) => <option key={fluid} value={fluid}>{fluid.replace("_", " ")}</option>)}
              </select>
            </>
          )}
          <button type="submit" className="primary" disabled={Boolean(pending)}>Create review draft</button>
        </form>
        {pending && <p role="status">{pending}</p>}
        {error && <p className="error" role="alert">{error}</p>}
      </section>
      {draft && (
        <section className="panel access-panel" aria-labelledby="capture-review-title">
          <h2 id="capture-review-title">Review draft</h2>
          {hydration ? <p>{draft.input.fluid_type.replace("_", " ")}</p> : (
            <p>{draft.candidates.length ? `Candidate: ${draft.candidates.map(({ name }) => name).join(", ")}` : "Choose a catalog food to complete this draft."}</p>
          )}
          <form onSubmit={confirm}>
            <label htmlFor="capture-day">Capture date</label>
            <input id="capture-day" type="date" value={day} onChange={(event) => setDay(event.target.value)} required />
            {!hydration && (
              <>
                <label htmlFor="confirmed-food">Confirm catalog food</label>
                <select id="confirmed-food" name="food_id" required defaultValue="">
                  <option value="" disabled>Choose food</option>
                  {catalog.map(({ id, name }) => <option key={id} value={id}>{name}</option>)}
                </select>
              </>
            )}
            <label htmlFor="confirmed-amount">Amount</label>
            <input id="confirmed-amount" name="amount" inputMode="decimal" defaultValue={defaultAmount} pattern="[0-9]{1,6}([.][0-9]{1,6})?" required />
            <label htmlFor="confirmed-unit">Unit</label>
            <select id="confirmed-unit" name="unit" defaultValue={hydration ? "ml" : "serving"}>
              {hydration ? <><option value="ml">Milliliters</option><option value="l">Liters</option></> :
                <><option value="g">Grams</option><option value="kg">Kilograms</option><option value="serving">Servings</option></>}
            </select>
            <button type="submit" className="primary" disabled={Boolean(pending)}>Confirm reviewed entry</button>
          </form>
        </section>
      )}
      {confirmed && (
        <section className="panel" aria-labelledby="confirmed-entry-title">
          <h2 id="confirmed-entry-title">Confirmed synthetic entry</h2>
          <p role="status">
            {foodName(confirmed.food_id) ?? confirmed.fluid_type?.replace("_", " ")} · {confirmed.amount} {confirmed.unit}
            {confirmed.volume_ml != null && ` (${confirmed.volume_ml} ml)`}
          </p>
          {confirmed.food_id && (
            <div className="actions">
              <button type="button" disabled={diaryFull} onClick={() => {
                onFood(confirmed)
                setConfirmed(null)
              }}>Add to diary</button>
              <button type="button" disabled={Boolean(pending) || favorites.includes(confirmed.food_id)} onClick={saveFavorite}>Save favorite {foodName(confirmed.food_id)}</button>
            </div>
          )}
        </section>
      )}
      <section className="panel" aria-labelledby="fluid-log-title">
          <h2 id="fluid-log-title">Saved hydration and favorites</h2>
          <button type="button" disabled={Boolean(pending)} onClick={() => readSaved(null)}>Open saved captures</button>
          {next && <button type="button" disabled={Boolean(pending)} onClick={() => readSaved(next)}>More captures</button>}
          <ul>
            {fluidsLogged.map(({ id, payload: { entry } }) => (
              <li key={id}>{entry.fluid_type.replace("_", " ")} · {entry.volume_ml} ml</li>
            ))}
          </ul>
        </section>
    </div>
  )
}
