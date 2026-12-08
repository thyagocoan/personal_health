"use client"

import { useState } from "react"

export default function ClinicalHandoffPanel({ token, request }) {
  const [options, setOptions] = useState(null)
  const [selected, setSelected] = useState({})
  const [error, setError] = useState("")
  const [pending, setPending] = useState(false)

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

  function toggle(key, checked) {
    setSelected((previous) => ({ ...previous, [key]: checked }))
  }

  const selections = (options?.options ?? []).flatMap(({ family, id, revision, reviews }) => {
    if (family === "imaging") return selected[`imaging:${id}`] ? [{ family, id, revision }] : []
    const picked = reviews.filter((review) => selected[`lab:${id}:${review.id}`]).map((review) => review.id)
    return picked.length ? [{ family, id, revision, reviews: picked }] : []
  })

  return (
    <section className="panel" aria-labelledby="clinical-export-title">
      <h2 id="clinical-export-title">Select verified records</h2>
      <button type="button" disabled={pending} onClick={() => run(async () => {
        const response = await request(token, "/v1/clinical/export-options")
        setOptions(await response.json())
        setSelected({})
      })}>Load eligible records</button>
      {options?.partial_families.length > 0 && <p>Selection is limited for {options.partial_families.join(", ")}.</p>}
      {options && !options.options.length && <p>No current verified records are available.</p>}
      {options?.options.map((option) => (
        <fieldset key={`${option.family}:${option.id}`}>
          <legend>{option.label} · revision {option.revision}</legend>
          {(option.reviews ?? [{ id: null, label: "Include reviewed imaging reference" }]).map(({ id, label }) => {
            const key = id ? `lab:${option.id}:${id}` : `imaging:${option.id}`
            return (
              <label key={key} style={{ display: "block" }}>
                <input type="checkbox" style={{ width: "auto", minHeight: "auto", marginRight: ".5rem" }} checked={Boolean(selected[key])} onChange={(event) => toggle(key, event.target.checked)} />
                {label}
              </label>
            )
          })}
        </fieldset>
      ))}
      {error && <p className="error" role="alert">{error}</p>}
      <button type="button" className="primary" disabled={pending || selections.length < 1 || selections.length > 20} onClick={() => run(async () => {
        const response = await request(token, "/v1/clinical/fhir", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ synthetic: true, selections }),
        }, {
          selection_changed: "A selected record changed. Reload the available revisions.",
          422: "The selected records cannot be exported together. Check reviews and current revisions.",
        })
        const url = URL.createObjectURL(await response.blob())
        const anchor = document.createElement("a")
        anchor.href = url
        anchor.download = "synthetic-fhir-handoff.json"
        anchor.click()
        setTimeout(() => URL.revokeObjectURL(url), 1000)
      })}>Download selected FHIR bundle</button>
    </section>
  )
}
