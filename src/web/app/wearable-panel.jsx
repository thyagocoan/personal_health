import { useRef, useState } from "react"

const formats = {
  "apple-health": { label: "Apple Health (XML or ZIP)", accept: ".xml,.zip,application/xml,text/xml,application/zip" },
  fit: { label: "FIT", accept: ".fit" },
}

const pageSize = 20
const statusMessages = {
  404: "This wearable import is unavailable. Check the import ID.",
  409: "This wearable file conflicts with an earlier import.",
  422: "The file is not a supported synthetic fixture for the selected format.",
  capture_deleted: "This wearable import was deleted and cannot be imported again.",
  synthetic_wearable_required: "Choose an approved synthetic wearable fixture.",
}

function metricLabel(metric) {
  const label = metric.replaceAll("_", " ")
  return label.charAt(0).toUpperCase() + label.slice(1)
}

function Observation({ record }) {
  const source = record.source ?? {}
  const sourceLabel = [source.application, source.source_version, source.device, source.manufacturer, source.product, source.record_type]
    .filter((value) => typeof value === "string" || typeof value === "number")
    .join(" · ")
  const original = record.original_value != null && (
    record.original_value !== record.value || (record.original_unit ?? null) !== (record.unit ?? null)
  )
  const sourceOffsets = [...new Set([record.original_start_offset, record.original_end_offset].filter(Boolean))]

  return (
    <li className="wearable-record">
      <div className="wearable-record-heading">
        <h3>{metricLabel(record.metric)}</h3>
        <strong>{record.value ?? "Unavailable"}{record.unit ? ` ${record.unit}` : ""}</strong>
      </div>
      <dl className="wearable-record-details">
        <div><dt>Recorded</dt><dd><time dateTime={record.start_at}>{record.start_at}</time></dd></div>
        {record.end_at && record.end_at !== record.start_at && (
          <div><dt>Ended</dt><dd><time dateTime={record.end_at}>{record.end_at}</time></dd></div>
        )}
        {sourceOffsets.length > 0 && (
          <div>
            <dt>Source offset</dt>
            <dd>{sourceOffsets.join(" to ")}</dd>
          </div>
        )}
        {original && (
          <div><dt>Original value</dt><dd>{record.original_value}{record.original_unit ? ` ${record.original_unit}` : ""}</dd></div>
        )}
        {sourceLabel && (
          <div><dt>Record source</dt><dd>{sourceLabel}</dd></div>
        )}
      </dl>
    </li>
  )
}

function WearableResults({ result, pending, onDelete }) {
  const [page, setPage] = useState(0)
  const dialog = useRef(null)
  const total = result.records.length
  const start = page * pageSize
  const end = Math.min(start + pageSize, total)
  const visible = result.records.slice(start, end)

  return (
    <section className="panel" aria-labelledby="wearable-results-title">
      <div className="panel-head">
        <div>
          <h2 id="wearable-results-title">Imported observations</h2>
          <p className="muted">{total} {total === 1 ? "synthetic observation" : "synthetic observations"}</p>
        </div>
        <button type="button" className="danger-outline" onClick={() => dialog.current?.showModal()} disabled={pending}>
          Delete wearable import
        </button>
      </div>
      <details className="wearable-provenance">
        <summary>Import provenance</summary>
        <dl className="details-list">
          <div><dt>Import ID</dt><dd>{result.id}</dd></div>
          <div><dt>Source format</dt><dd>{formats[result.source_format]?.label ?? result.source_format}</dd></div>
          <div><dt>Schema version</dt><dd>{result.schema_version}</dd></div>
          <div><dt>Source SHA-256</dt><dd>{result.source_sha256}</dd></div>
        </dl>
      </details>
      {total === 0 ? (
        <p className="muted wearable-empty">No supported observations were found in this fixture.</p>
      ) : (
        <ul className="wearable-record-list">
          {visible.map((record, index) => <Observation key={start + index} record={record} />)}
        </ul>
      )}
      {total > pageSize && (
        <nav className="wearable-pagination" aria-label="Observation pages">
          <button type="button" disabled={page === 0} onClick={() => setPage(page - 1)}>Previous observations</button>
          <span role="status">Showing {start + 1 === end ? end : `${start + 1}–${end}`} of {total}</span>
          <button type="button" disabled={end === total} onClick={() => setPage(page + 1)}>Next observations</button>
        </nav>
      )}
      <dialog ref={dialog} aria-labelledby="wearable-delete-title">
        <h2 id="wearable-delete-title">Delete this wearable import?</h2>
        <p>Its source file and normalized observations will be removed from the workspace.</p>
        <div className="dialog-actions">
          <form method="dialog"><button type="submit" autoFocus>Cancel</button></form>
          <button type="button" className="danger" onClick={() => {
            dialog.current?.close()
            onDelete(result.id)
          }}>Delete wearable import</button>
        </div>
      </dialog>
    </section>
  )
}

export default function WearablePanel({ token, request, maxBytes, importIdPattern }) {
  const [format, setFormat] = useState("apple-health")
  const [file, setFile] = useState(null)
  const [lookup, setLookup] = useState("")
  const [result, setResult] = useState(null)
  const [pending, setPending] = useState("")
  const [notice, setNotice] = useState("")
  const [error, setError] = useState("")
  const [pendingPurge, setPendingPurge] = useState("")

  async function run(action, operation) {
    if (pending) return
    setPending(action)
    setNotice("")
    setError("")
    try {
      await operation()
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending("")
    }
  }

  async function display(response) {
    const data = await response.json()
    setResult(data)
    setLookup(data.id)
  }

  function upload(event) {
    event.preventDefault()
    if (!file || pending) return
    if (file.size > maxBytes) {
      setNotice("")
      setError("The file exceeds the 8 MiB upload limit.")
      return
    }
    run("Importing wearable file…", async () => {
      const response = await request(token, `/v1/imports/wearables?format=${format}`, {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream" },
        body: file,
      }, statusMessages)
      await display(response)
      setNotice(response.status === 201 ? "Wearable file imported." : "Existing wearable import reopened.")
    })
  }

  function openImport(event) {
    event.preventDefault()
    const id = lookup.trim()
    if (!importIdPattern.test(id)) return
    run("Opening wearable import…", async () => {
      await display(await request(token, `/v1/wearable-imports/${encodeURIComponent(id)}`, {}, statusMessages))
      setNotice("Wearable import opened.")
    })
  }

  function removeImport(id) {
    run("Deleting wearable import…", async () => {
      const response = await request(token, `/v1/wearable-imports/${encodeURIComponent(id)}`, {
        method: "DELETE",
      }, statusMessages)
      if (result?.id === id) setResult(null)
      if (lookup === id) setLookup("")
      setPendingPurge(response.status === 202 ? id : "")
      setNotice(response.status === 202 ? "Import hidden. Local deletion is still finishing." : "Wearable import deleted.")
    })
  }

  return (
    <div className="workspace">
      <section className="panel capture-panel" aria-labelledby="wearable-capture-title">
        <h2 id="wearable-capture-title">Open a wearable file</h2>
        <div className="capture-forms">
          <form onSubmit={upload}>
            <label htmlFor="wearable-format">Wearable file format</label>
            <select id="wearable-format" value={format} onChange={(event) => {
              setFile(null)
              setFormat(event.target.value)
            }} disabled={Boolean(pending)}>
              {Object.entries(formats).map(([key, { label }]) => <option value={key} key={key}>{label}</option>)}
            </select>
            <label htmlFor="wearable-file">Synthetic wearable file</label>
            <input
              id="wearable-file"
              key={format}
              type="file"
              accept={formats[format].accept}
              onChange={(event) => setFile(event.target.files?.[0] ?? null)}
              disabled={Boolean(pending)}
            />
            <button type="submit" className="primary" disabled={!file || Boolean(pending)}>Import wearable file</button>
          </form>
          <form onSubmit={openImport}>
            <label htmlFor="wearable-import-id">Existing wearable import ID</label>
            <input id="wearable-import-id" value={lookup} onChange={(event) => setLookup(event.target.value)} spellCheck="false" autoComplete="off" />
            <button type="submit" disabled={!importIdPattern.test(lookup.trim()) || Boolean(pending)}>Open wearable import</button>
          </form>
        </div>
        <div role="status">{pending || notice}</div>
        {error && <p className="error" role="alert">{error}</p>}
        {pendingPurge && (
          <button type="button" onClick={() => removeImport(pendingPurge)} disabled={Boolean(pending)}>
            Retry wearable deletion
          </button>
        )}
      </section>
      {result && (
        <WearableResults key={result.id} result={result} pending={Boolean(pending)} onDelete={removeImport} />
      )}
    </div>
  )
}
