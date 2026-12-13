"use client"

import { useEffect, useRef, useState } from "react"
import FileInput from "./file-input"
import { downloadBlob, readBytes } from "./lib/files"
import { UPLOAD_TOO_LARGE, isAbort } from "./lib/request"
import { useAsyncAction } from "./lib/use-async-action"

const pressureFormat = new Intl.NumberFormat("en", { maximumFractionDigits: 2 })
const pressureBands = ["#edf5fc", "#d0e6fa", "#9bc8ed", "#5e9ad5", "#2d6bb2", "#1d487d"]
const statusMessages = {
  404: "This session is unavailable. Check the session ID.",
  409: "That capture ID is already in use. Choose a different synthetic fixture.",
  422: "The file is not a valid synthetic insole capture.",
  capture_deleted: "This capture was deleted and cannot be imported again.",
}

function PressureMap({ frame, rows, cols, state }) {
  if (state.error) return <p className="map-placeholder error" role="alert">{state.error}</p>
  if (!frame) return <p className="map-placeholder" role="status">Loading frame…</p>
  if (frame.status === "missing") {
    return (
      <div className="map-placeholder missing" role="status">
        <strong>Frame {frame.ordinal} is missing</strong>
        <span>No pressure readings were recorded at {frame.elapsed_ms} ms.</span>
      </div>
    )
  }
  if (!Array.isArray(frame.values) || frame.values.length !== rows * cols) {
    return <p className="map-placeholder error" role="alert">Pressure values are unavailable for this frame.</p>
  }

  return (
    <div className="grid-space">
      <table className="pressure-map" aria-label={`Frame ${frame.ordinal} pressure readings in kilopascals`}>
        <tbody>
          {Array.from({ length: rows }, (_, row) => (
            <tr key={row}>
              {frame.values.slice(row * cols, (row + 1) * cols).map((value, col) => {
                const band = Math.min(pressureBands.length - 1, Math.floor(value / 10))
                return (
                  <td key={col} style={{ backgroundColor: pressureBands[band], color: band >= 4 ? "#fff" : "#142b42" }}>
                    {pressureFormat.format(value)}
                  </td>
                )
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function Replay({ summary, token, request }) {
  const [side, setSide] = useState("left")
  const [ordinal, setOrdinal] = useState(summary.sides.left.first_ordinal)
  const [frameState, setFrameState] = useState({ key: "", frame: null, error: "" })
  const sideInfo = summary.sides[side]
  const frameKey = `${side}:${ordinal}`
  const state = frameState.key === frameKey ? frameState : { frame: null, error: "" }
  const frame = state.frame

  useEffect(() => {
    const controller = new AbortController()
    const query = new URLSearchParams({ side, from: String(ordinal), limit: "1" })
    request(token, `/v1/sessions/${encodeURIComponent(summary.id)}/frames?${query}`, { signal: controller.signal }, statusMessages)
      .then((response) => response.json())
      .then((body) => {
        if (!controller.signal.aborted) {
          setFrameState({
            key: frameKey,
            frame: body.frames?.[0] ?? null,
            error: body.frames?.[0] ? "" : "The selected frame was not returned.",
          })
        }
      })
      .catch((error) => {
        if (!controller.signal.aborted && !isAbort(error)) setFrameState({ key: frameKey, frame: null, error: error.message })
      })
    return () => controller.abort()
  }, [token, request, summary.id, side, ordinal, frameKey])

  function changeSide(event) {
    const nextSide = event.target.value
    const { first_ordinal, last_ordinal } = summary.sides[nextSide]
    setOrdinal(Math.min(last_ordinal, Math.max(first_ordinal, ordinal)))
    setSide(nextSide)
  }

  return (
    <section aria-labelledby="replay-title" className="panel replay-panel">
      <div className="panel-head">
        <h2 id="replay-title">Pressure replay</h2>
        <fieldset className="side-select">
          <legend className="sr-only">Replay side</legend>
          {["left", "right"].map((choice) => (
            <label key={choice}>
              <input type="radio" name="replay-side" value={choice} checked={side === choice} onChange={changeSide} />
              <span>{choice === "left" ? "Left" : "Right"}</span>
            </label>
          ))}
        </fieldset>
      </div>
      <dl className="metric-row">
        <div><dt>Elapsed</dt><dd>{frame ? `${frame.elapsed_ms} ms` : "—"}</dd></div>
        <div><dt>Peak pressure</dt><dd>{frame?.status === "present" ? `${pressureFormat.format(frame.max_kpa)} kPa` : "—"}</dd></div>
        <div><dt>Contact cells</dt><dd>{frame?.status === "present" ? frame.contact_count : "—"}</dd></div>
      </dl>
      <PressureMap frame={frame} rows={sideInfo.rows} cols={sideInfo.cols} state={state} />
      <div className="scale" aria-label="Pressure color scale from 0 to 60 kilopascals">
        <span>0 kPa</span><div className="scale-colors" aria-hidden="true" /><span>60+ kPa</span>
      </div>
      <div className="timeline">
        <button type="button" aria-label="Previous frame" disabled={ordinal <= sideInfo.first_ordinal} onClick={() => setOrdinal(ordinal - 1)}>‹</button>
        <div className="timeline-range">
          <label htmlFor="frame-ordinal">Frame {ordinal} of range {sideInfo.first_ordinal}–{sideInfo.last_ordinal}</label>
          <input
            type="range"
            id="frame-ordinal"
            min={sideInfo.first_ordinal}
            max={sideInfo.last_ordinal}
            value={ordinal}
            onChange={(event) => setOrdinal(event.target.valueAsNumber)}
            disabled={sideInfo.first_ordinal === sideInfo.last_ordinal}
          />
        </div>
        <button type="button" aria-label="Next frame" disabled={ordinal >= sideInfo.last_ordinal} onClick={() => setOrdinal(ordinal + 1)}>›</button>
      </div>
    </section>
  )
}

function SessionDetails({ summary }) {
  const entries = [
    ["Session ID", summary.id],
    ["Capture ID", summary.capture_id],
    ["Started", summary.started_at],
    ["Fixture schema", summary.schema_version],
    ["Generator version", summary.generator_version],
    ["Calculation version", summary.calculation_version],
    ["Pressure unit", summary.unit],
    ["Calibration", typeof summary.calibration === "string" ? summary.calibration : summary.calibration?.version],
    ["Source SHA-256", summary.source_sha256],
  ]

  return (
    <aside className="side-column" aria-label="Capture details">
      <section className="panel" aria-labelledby="coverage-title">
        <h2 id="coverage-title">Frame coverage</h2>
        <dl className="coverage-list">
          {["left", "right"].map((side) => {
            const { observed, expected, gaps } = summary.sides[side]
            return (
              <div key={side}>
                <dt>{side === "left" ? "Left" : "Right"} insole</dt>
                <dd>
                  <strong>{observed} / {expected}</strong>
                  <meter min="0" max={expected} value={observed} aria-label={`${side} insole frame coverage`} />
                  <small>{gaps} missing</small>
                </dd>
              </div>
            )
          })}
        </dl>
        {summary.metrics?.cadence?.available === false && <p className="muted">Cadence unavailable for this session.</p>}
      </section>
      <section className="panel" aria-labelledby="provenance-title">
        <h2 id="provenance-title">Provenance</h2>
        <dl className="details-list">
          {entries.filter(([, value]) => value != null).map(([label, value]) => (
            <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
          ))}
        </dl>
      </section>
    </aside>
  )
}

export default function InsolePanel({ token, request, signal, maxBytes, sessionIdPattern }) {
  const [file, setFile] = useState(null)
  const [lookup, setLookup] = useState("")
  const [summary, setSummary] = useState(null)
  const [pendingPurge, setPendingPurge] = useState("")
  const { pending, busy, notice, error, setNotice, setError, run } = useAsyncAction()
  const dialog = useRef(null)

  async function loadSession(id) {
    const response = await request(token, `/v1/sessions/${encodeURIComponent(id)}`, {}, statusMessages)
    setSummary(await response.json())
    setLookup(id)
  }

  function upload(event) {
    event.preventDefault()
    if (!file || busy) return
    if (file.size > maxBytes) {
      setNotice("")
      setError(UPLOAD_TOO_LARGE)
      return
    }
    run(async () => {
      const body = await readBytes(file, () => setFile(null))
      const response = await request(token, "/v1/imports/insole-sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
      }, statusMessages)
      const { id } = await response.json()
      await loadSession(id)
      setNotice(response.status === 201 ? "Capture imported." : "Existing capture reopened.")
    }, "Importing capture…")
  }

  function openSession(event) {
    event.preventDefault()
    if (!busy && sessionIdPattern.test(lookup.trim())) run(() => loadSession(lookup.trim()), "Opening session…")
  }

  function download() {
    if (!summary || busy) return
    run(async () => {
      const response = await request(token, `/v1/sessions/${encodeURIComponent(summary.id)}/export`, {}, statusMessages)
      downloadBlob(await response.blob(), "insole-session.json", signal)
      setNotice("Session summary downloaded.")
    }, "Preparing export…")
  }

  function removeSession(id) {
    dialog.current?.close()
    if (busy) return
    run(async () => {
      const response = await request(token, `/v1/sessions/${encodeURIComponent(id)}`, { method: "DELETE" }, statusMessages)
      if (summary?.id === id) setSummary(null)
      if (lookup === id) setLookup("")
      setPendingPurge(response.status === 202 ? id : "")
      setNotice(response.status === 202 ? "Session hidden. Local deletion is still finishing." : "Session deleted.")
    }, "Deleting session…")
  }

  return (
    <div className="workspace">
      <section className="panel capture-panel" aria-labelledby="capture-title">
        <h2 id="capture-title">Open a capture</h2>
        <div className="capture-forms">
          <form onSubmit={upload}>
            <label htmlFor="capture-file">Synthetic capture file</label>
            <FileInput id="capture-file" accept=".json,application/json" file={file} onFile={setFile} />
            <button type="submit" className="primary" disabled={!file || busy}>Import capture</button>
          </form>
          <form onSubmit={openSession}>
            <label htmlFor="session-id">Existing session ID</label>
            <input id="session-id" value={lookup} onChange={(event) => setLookup(event.target.value)} spellCheck="false" autoComplete="off" />
            <button type="submit" disabled={!sessionIdPattern.test(lookup.trim()) || busy}>Open session</button>
          </form>
        </div>
        <div aria-live="polite" role="status">{pending || notice}</div>
        {error && <p className="error" role="alert">{error}</p>}
        {pendingPurge && <button type="button" onClick={() => removeSession(pendingPurge)} disabled={busy}>Retry pending deletion</button>}
      </section>
      {summary ? (
        <>
          <div className="section-actions session-actions">
            <button type="button" onClick={download} disabled={busy}>Export summary</button>
            <button type="button" className="danger-outline" onClick={() => dialog.current?.showModal()} disabled={busy}>Delete session</button>
          </div>
          <div className="session-grid">
            <Replay key={summary.id} summary={summary} token={token} request={request} />
            <SessionDetails summary={summary} />
          </div>
          <dialog ref={dialog} aria-labelledby="delete-title">
            <h2 id="delete-title">Delete this session?</h2>
            <p>This capture will disappear from replay and cannot be imported again. Previously downloaded copies are outside this workspace.</p>
            <div className="dialog-actions">
              <form method="dialog"><button type="submit" autoFocus>Cancel</button></form>
              <button type="button" className="danger" onClick={() => removeSession(summary.id)}>Delete session</button>
            </div>
          </dialog>
        </>
      ) : (
        <section className="panel empty-panel" aria-labelledby="empty-title">
          <h2 id="empty-title">No session open</h2>
          <p className="muted">Import a synthetic capture or open an existing session to inspect its pressure frames.</p>
        </section>
      )}
    </div>
  )
}
