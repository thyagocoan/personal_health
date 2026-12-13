"use client"

import { useState } from "react"
import { downloadBlob } from "./lib/files"
import { useAsyncAction } from "./lib/use-async-action"

export default function ClinicalHandoffPanel({ token, request, signal }) {
  const [options, setOptions] = useState(null)
  const [selected, setSelected] = useState({})
  const { pending, busy, notice, error, setNotice, run } = useAsyncAction()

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
      <button type="button" disabled={busy} onClick={() => run(async () => {
        const response = await request(token, "/v1/clinical/export-options")
        setOptions(await response.json())
        setSelected({})
        setNotice("Eligible records loaded.")
      }, "Loading eligible records…")}>Load eligible records</button>
      {options?.partial_families.length > 0 && <p>Selection is limited for {options.partial_families.join(", ")}.</p>}
      {options && !options.options.length && <p>No current verified records are available.</p>}
      {options?.options.map((option) => (
        <fieldset key={`${option.family}:${option.id}`}>
          <legend>{option.label} · revision {option.revision}</legend>
          {(option.reviews ?? [{ id: null, label: "Include reviewed imaging reference" }]).map(({ id, label }) => {
            const key = id ? `lab:${option.id}:${id}` : `imaging:${option.id}`
            return (
              <label key={key} className="check-row">
                <input type="checkbox" checked={Boolean(selected[key])} onChange={(event) => toggle(key, event.target.checked)} />
                {label}
              </label>
            )
          })}
        </fieldset>
      ))}
      <p role="status">{pending || notice}</p>
      {error && <p className="error" role="alert">{error}</p>}
      <button type="button" className="primary" disabled={busy || selections.length < 1 || selections.length > 20} onClick={() => run(async () => {
        const response = await request(token, "/v1/clinical/fhir", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ synthetic: true, selections }),
        }, {
          selection_changed: "A selected record changed. Reload the available revisions.",
          422: "The selected records cannot be exported together. Check reviews and current revisions.",
        })
        downloadBlob(await response.blob(), "synthetic-fhir-handoff.json", signal)
        setNotice("FHIR bundle downloaded.")
      }, "Preparing the FHIR bundle…")}>Download selected FHIR bundle</button>
    </section>
  )
}
