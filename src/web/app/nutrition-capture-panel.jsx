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
  const [fluidsLogged, setFluidsLogged] = useState([])
  const [favorites, setFavorites] = useState([])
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

  async function submit(path, payload, message) {
    setPending(message)
    setError("")
    try {
      const response = await request(token, path, {
        method: "POST",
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
    setConfirmed(null)
    setDraft(await submit("/v1/nutrition/drafts", payload, "Preparing draft…"))
  }

  async function confirm(event) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const response = await submit("/v1/nutrition/confirm", {
      draft,
      confirm: true,
      ...Object.fromEntries(fields),
    }, "Confirming entry…")
    if (response) {
      setConfirmed(response.entry)
      setDraft(null)
      if (response.entry.volume_ml) {
        const key = crypto.randomUUID()
        setFluidsLogged((previous) => [...previous, { key, ...response.entry }])
      }
    }
  }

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
              <input id="draft-fixture" name="fixture_id" defaultValue="example-metadata" required maxLength={48} />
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
              <button type="button" aria-pressed={favorites.includes(confirmed.food_id)} onClick={() => {
                const id = confirmed.food_id
                setFavorites((previous) => previous.includes(id) ? previous.filter((favorite) => favorite !== id) : [...previous, id])
              }}>Favorite {foodName(confirmed.food_id)}</button>
            </div>
          )}
        </section>
      )}
      {fluidsLogged.length > 0 && (
        <section className="panel" aria-labelledby="fluid-log-title">
          <h2 id="fluid-log-title">Session hydration log</h2>
          <ul>
            {fluidsLogged.map(({ key, fluid_type, volume_ml }) => (
              <li key={key}>{fluid_type.replace("_", " ")} · {volume_ml} ml</li>
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}
