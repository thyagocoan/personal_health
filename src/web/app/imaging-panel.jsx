"use client"

import Image from "next/image"
import { useEffect, useState } from "react"
import FileInput from "./file-input"
import { downloadBlob, encodeBase64 } from "./lib/files"
import { useAsyncAction } from "./lib/use-async-action"

const maximumBytes = 80 * 1024

export default function ImagingPanel({ token, request, signal }) {
  const [file, setFile] = useState(null)
  const [lookup, setLookup] = useState("")
  const [record, setRecord] = useState(null)
  const [imageUrl, setImageUrl] = useState("")
  const { pending, busy, notice, error, setNotice, run } = useAsyncAction()

  useEffect(() => () => { if (imageUrl) URL.revokeObjectURL(imageUrl) }, [imageUrl])

  function encode(blob) {
    if (blob.size > maximumBytes) throw new Error("Choose a synthetic DICOM fixture of 80 KiB or smaller.")
    return encodeBase64(blob, () => setFile(null))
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
    run(async () => {
      await save(record.id, record.revision, data, {
        ...form, source_sha256: imported.source.sha256,
      }, report)
      setNotice("Imaging review saved.")
    }, "Saving the imaging review…")
  }

  return (
    <div className="workspace">
      <section className="panel capture-panel" aria-labelledby="imaging-import-title">
        <h2 id="imaging-import-title">Synthetic DICOM</h2>
        <div className="capture-forms">
          <form onSubmit={(event) => {
            event.preventDefault()
            run(async () => {
              await save(crypto.randomUUID(), 0, await encode(file))
              setNotice("Imaging file imported. Review it below.")
            }, "Importing the imaging file…")
          }}>
            <label htmlFor="imaging-file">Synthetic DICOM file</label>
            <FileInput id="imaging-file" accept=".dcm,application/dicom" file={file} onFile={setFile} />
            <button type="submit" disabled={!file || busy}>Import DICOM</button>
            <button type="button" disabled={busy} onClick={() => run(async () => {
              const response = await request(token, "/v1/imaging/example")
              const example = await response.blob()
              await save(crypto.randomUUID(), 0, await encode(example), undefined, {
                synthetic: true, title: "Synthetic visual reference", status: "fixture",
              })
              setNotice("Synthetic imaging example imported. Review it below.")
            }, "Importing the synthetic imaging example…")}>Import synthetic imaging example</button>
          </form>
          <form onSubmit={(event) => {
            event.preventDefault()
            run(async () => {
              const response = await request(token, `/v1/records/imaging/${encodeURIComponent(lookup.trim())}`)
              await display(await response.json())
              setNotice("Imaging record opened.")
            }, "Opening the imaging record…")
          }}>
            <label htmlFor="imaging-record-id">Saved imaging record ID</label>
            <input id="imaging-record-id" value={lookup} maxLength={36} required onChange={(event) => setLookup(event.target.value)} />
            <button type="submit" disabled={busy}>Open imaging record</button>
          </form>
        </div>
        <p role="status">{pending || notice}</p>
        {error && <p role="alert" className="error">{error}</p>}
      </section>
      {record && (
        <section className="panel" aria-labelledby="imaging-review-title">
          <h2 id="imaging-review-title">Review imaging fixture</h2>
          <p>Revision {record.revision} · {record.payload.imported.rows} × {record.payload.imported.columns} pixels</p>
          {record.payload.report && <p>Associated report: {record.payload.report.title}</p>}
          {imageUrl && <Image src={imageUrl} width={256} height={256} unoptimized alt="Synthetic grayscale DICOM preview" />}
          <ul>{record.payload.imported.warnings.map((warning) => <li key={warning}>{warning.replaceAll("_", " ")}</li>)}</ul>
          {/* Keyed by record and revision: the selects are uncontrolled, so another record at
              the same revision must not inherit this record's choices. */}
          <form key={`${record.id}:${record.revision}`} onSubmit={review}>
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
              downloadBlob(await response.blob(), "synthetic-imaging-review.json", signal)
              setNotice("Review metadata downloaded.")
            }, "Preparing the review export…")}>Export synthetic review metadata</button>
          </form>
        </section>
      )}
    </div>
  )
}
