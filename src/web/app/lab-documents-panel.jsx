"use client"

import { useState } from "react"

const maximumBytes = 80 * 1024
const errors = {
  404: "The lab document is unavailable. Check its record ID.",
  409: "The lab record changed. Open its latest revision before saving.",
  422: "Choose a valid synthetic lab document and matching review selections.",
}

async function encodeDocument(blob) {
  if (blob.size > maximumBytes) throw new Error("Choose a synthetic document of 80 KiB or smaller.")
  const bytes = new Uint8Array(await blob.arrayBuffer())
  let binary = ""
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

export default function LabDocumentsPanel({ token, request }) {
  const [format, setFormat] = useState("json")
  const [file, setFile] = useState(null)
  const [id, setId] = useState("")
  const [record, setRecord] = useState(null)
  const [checked, setChecked] = useState([])
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState("")
  const [error, setError] = useState("")

  function applyRecord(saved) {
    setRecord(saved)
    setChecked(saved.payload.confirmed ?? [])
    setId(saved.id)
  }

  async function run(operation) {
    setPending(true)
    setMessage("")
    setError("")
    try {
      await operation()
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending(false)
    }
  }

  async function write(recordId, revision, sourceFormat, data, confirmed) {
    const response = await request(token, `/v1/records/lab/${encodeURIComponent(recordId)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ synthetic: true, revision, format: sourceFormat, data_base64: data, confirmed }),
    }, errors)
    applyRecord(await response.json())
  }

  function importFile(useExample) {
    run(async () => {
      const source = useExample
        ? await (await request(token, `/v1/labs/example/${format}`, {}, errors)).blob()
        : file
      await write(crypto.randomUUID(), 0, format, await encodeDocument(source), [])
      setMessage("Synthetic document imported. Review the observations below.")
    })
  }

  function open(event) {
    event.preventDefault()
    run(async () => {
      const response = await request(token, `/v1/records/lab/${encodeURIComponent(id.trim())}`, {}, errors)
      applyRecord(await response.json())
      setMessage("Lab document opened.")
    })
  }

  function review(event) {
    event.preventDefault()
    run(async () => {
      const { format: sourceFormat, data_base64: data } = record.payload
      await write(record.id, record.revision, sourceFormat, data, checked)
      setMessage("Observation review saved.")
    })
  }

  function remove() {
    run(async () => {
      const response = await request(token, `/v1/records/lab/${record.id}`, { method: "DELETE" }, errors)
      setRecord(null)
      setChecked([])
      setMessage(response.status === 202 ? "Record hidden. Local deletion is finishing." : "Lab record deleted.")
    })
  }

  const document = record?.payload.document

  return (
    <div className="workspace">
      <section className="panel capture-panel" aria-labelledby="lab-document-import-title">
        <h2 id="lab-document-import-title">Import a synthetic lab document</h2>
        <div className="capture-forms">
          <form onSubmit={(event) => { event.preventDefault(); importFile(false) }}>
            <label htmlFor="lab-document-format">Document format</label>
            <select id="lab-document-format" value={format} onChange={(event) => { setFormat(event.target.value); setFile(null) }}>
              <option value="json">Structured JSON</option><option value="pdf">Synthetic PDF</option>
            </select>
            <label htmlFor="lab-document-file">Synthetic document file</label>
            <input id="lab-document-file" key={format} type="file" accept={format === "pdf" ? ".pdf" : ".json"} onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
            <button type="submit" className="primary" disabled={!file || pending}>Import lab document</button>
            <button type="button" disabled={pending} onClick={() => importFile(true)}>Import synthetic example</button>
          </form>
          <form onSubmit={open}>
            <label htmlFor="lab-document-id">Lab document record ID</label>
            <input id="lab-document-id" value={id} onChange={(event) => setId(event.target.value)} required />
            <button type="submit" disabled={pending || !id.trim()}>Open lab document</button>
          </form>
        </div>
        {(message || pending) && <p role="status">{pending ? "Working with the synthetic document…" : message}</p>}
        {error && <p className="error" role="alert">{error}</p>}
      </section>
      {document && (
        <section className="panel" aria-labelledby="lab-document-review-title">
          <div className="panel-head">
            <div><h2 id="lab-document-review-title">Review lab document</h2><p>{document.report_id} · revision {record.revision}</p></div>
            <button type="button" className="danger-outline" disabled={pending} onClick={() => {
              if (window.confirm("Delete this synthetic lab document and its revisions?")) remove()
            }}>Delete lab document</button>
          </div>
          <details className="wearable-provenance">
            <summary>Source details</summary>
            <dl className="details-list">
              <div><dt>Record ID</dt><dd>{record.id}</dd></div>
              {document.source?.sha256 && <div><dt>Document SHA-256</dt><dd>{document.source.sha256}</dd></div>}
              {document.collected_at && <div><dt>Collected</dt><dd>{document.collected_at}</dd></div>}
            </dl>
          </details>
          <form onSubmit={review}>
            <ul className="wearable-record-list">
              {document.observations.map((row) => (
                <li key={row.review_id} className="wearable-record">
                  <p><strong>{row.code}</strong> · {row.original_value ?? "Unavailable"} {row.original_unit}</p>
                  {row.flag && <p>Source flag: {row.flag}</p>}
                  {row.reference_range && <p>Reference: {row.reference_range.low ?? "—"} to {row.reference_range.high ?? "—"} {row.reference_range.unit}</p>}
                  {row.source_anchor?.kind === "pdf" && (
                    <p className="muted">Page {row.source_anchor.page} · region {row.source_anchor.region.join(", ")}</p>
                  )}
                  {row.source_anchor?.kind === "json" && <p className="muted">{row.source_anchor.json_pointer}</p>}
                  <label>
                    <input type="checkbox" style={{ width: "auto", minHeight: "auto", display: "inline-block", marginRight: ".35rem" }}
                      disabled={pending} checked={checked.includes(row.review_id)}
                      onChange={(event) => setChecked(event.target.checked
                        ? [...checked, row.review_id]
                        : checked.filter((value) => value !== row.review_id))} />
                    Verified {row.code} against source
                  </label>
                </li>
              ))}
            </ul>
            <button type="submit" className="primary" disabled={pending}>Save lab review</button>
          </form>
        </section>
      )}
    </div>
  )
}
