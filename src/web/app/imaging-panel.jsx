"use client"

import Image from "next/image"
import { useEffect, useState } from "react"

async function encode(blob) {
  if (blob.size > 80 * 1024) throw new Error("Choose a synthetic DICOM fixture of 80 KiB or smaller.")
  const bytes = new Uint8Array(await blob.arrayBuffer())
  return btoa(Array.from(bytes, (byte) => String.fromCharCode(byte)).join(""))
}

export default function ImagingPanel({ token, request }) {
  const [file, setFile] = useState(null)
  const [lookup, setLookup] = useState("")
  const [record, setRecord] = useState(null)
  const [imageUrl, setImageUrl] = useState("")
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)

  useEffect(() => () => { if (imageUrl) URL.revokeObjectURL(imageUrl) }, [imageUrl])

  async function run(operation) {
    setBusy(true)
    setError("")
    try {
      await operation()
    } catch (failure) {
      setError(failure.message)
    } finally {
      setBusy(false)
    }
  }

  async function display(saved) {
    setRecord(saved)
    setLookup(saved.id)
    setImageUrl("")
    const response = await request(token, `/v1/imaging/${saved.id}/preview`)
    setImageUrl(URL.createObjectURL(await response.blob()))
  }

  async function save(id, revision, dataBase64, review, report) {
    const response = await request(token, `/v1/records/imaging/${id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ synthetic: true, revision, data_base64: dataBase64, review, report }),
    }, { 422: "Choose a supported synthetic imaging fixture and valid review." })
    await display(await response.json())
  }

  function review(event) {
    event.preventDefault()
    const form = Object.fromEntries(new FormData(event.currentTarget))
    const { data_base64: data, imported, report } = record.payload
    run(() => save(record.id, record.revision, data, {
      ...form, source_sha256: imported.source.sha256,
    }, report))
  }

  return (
    <div className="workspace">
      <section className="panel capture-panel" aria-labelledby="imaging-import-title">
        <h2 id="imaging-import-title">Synthetic DICOM</h2>
        <div className="capture-forms">
          <form onSubmit={(event) => {
            event.preventDefault()
            run(async () => save(crypto.randomUUID(), 0, await encode(file)))
          }}>
            <label htmlFor="imaging-file">Synthetic DICOM file</label>
            <input id="imaging-file" type="file" accept=".dcm,application/dicom" onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
            <button type="submit" disabled={!file || busy}>Import DICOM</button>
            <button type="button" disabled={busy} onClick={() => run(async () => {
              const response = await request(token, "/v1/imaging/example")
              const example = await response.blob()
              await save(crypto.randomUUID(), 0, await encode(example), undefined, {
                synthetic: true, title: "Synthetic visual reference", status: "fixture",
              })
            })}>Import synthetic imaging example</button>
          </form>
          <form onSubmit={(event) => {
            event.preventDefault()
            run(async () => {
              const response = await request(token, `/v1/records/imaging/${encodeURIComponent(lookup.trim())}`)
              await display(await response.json())
            })
          }}>
            <label htmlFor="imaging-record-id">Saved imaging record ID</label>
            <input id="imaging-record-id" value={lookup} maxLength={36} required onChange={(event) => setLookup(event.target.value)} />
            <button type="submit" disabled={busy}>Open imaging record</button>
          </form>
        </div>
        {error && <p role="alert" className="error">{error}</p>}
      </section>
      {record && (
        <section className="panel" aria-labelledby="imaging-review-title">
          <h2 id="imaging-review-title">Review imaging fixture</h2>
          <p>Revision {record.revision} · {record.payload.imported.rows} × {record.payload.imported.columns} pixels</p>
          {record.payload.report && <p>Associated report: {record.payload.report.title}</p>}
          {imageUrl && <Image src={imageUrl} width={256} height={256} unoptimized alt="Synthetic grayscale DICOM preview" />}
          <ul>{record.payload.imported.warnings.map((warning) => <li key={warning}>{warning.replaceAll("_", " ")}</li>)}</ul>
          <form key={record.revision} onSubmit={review}>
            <label htmlFor="imaging-burned">Burned-in text review</label>
            <select id="imaging-burned" name="burned_in_review" defaultValue={record.payload.review?.burned_in_review ?? "uncertain"}>
              <option value="uncertain">Uncertain</option><option value="present">Present</option><option value="not_seen">Not seen</option>
            </select>
            <label htmlFor="imaging-calibration">Calibration metadata review</label>
            <select id="imaging-calibration" name="calibration_review" defaultValue={record.payload.review?.calibration_review ?? "uncertain"}>
              <option value="uncertain">Uncertain</option><option value="accepted">Reported spacing reviewed</option><option value="unavailable">Unavailable</option>
            </select>
            <button type="submit" disabled={busy}>Save imaging review</button>
            <button type="button" disabled={busy} onClick={() => run(async () => {
              const response = await request(token, `/v1/imaging/${record.id}/export`)
              const url = URL.createObjectURL(await response.blob())
              const anchor = document.createElement("a")
              anchor.href = url
              anchor.download = "synthetic-imaging-review.json"
              anchor.click()
              setTimeout(() => URL.revokeObjectURL(url), 1000)
            })}>Export synthetic review metadata</button>
          </form>
        </section>
      )}
    </div>
  )
}
