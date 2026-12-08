"use client"

import { useEffect, useRef, useState } from "react"
import WearablePanel from "./wearable-panel"
import TimelinePanel from "./timeline-panel"
import NutritionPanel from "./nutrition-panel"
import NutritionCapturePanel from "./nutrition-capture-panel"
import LabsPanel from "./labs-panel"
import LabDocumentsPanel from "./lab-documents-panel"
import TrainingRecordsPanel from "./training-records-panel"
import RehabPanel from "./rehab-panel"
import DashboardPanel from "./dashboard-panel"
import ImagingPanel from "./imaging-panel"
import MealPlanPanel from "./meal-plan-panel"
import ClinicalHandoffPanel from "./clinical-handoff-panel"

const MAX_BYTES = 8 * 1024 * 1024
const SESSION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const pressureFormat = new Intl.NumberFormat("en", { maximumFractionDigits: 2 })
const pressureBands = ["#edf5fc", "#d0e6fa", "#9bc8ed", "#5e9ad5", "#2d6bb2", "#1d487d"]

const messagesByStatus = {
  401: "The local access token was rejected. Check the token from your local setup.",
  403: "This request was denied.",
  404: "This session is unavailable. Check the session ID.",
  409: "That capture ID is already in use. Choose a different synthetic fixture.",
  413: "The file exceeds the 8 MiB upload limit.",
  422: "The file is not a valid synthetic insole capture.",
}

async function request(token, path, options = {}, statusMessages = {}) {
  const headers = new Headers(options.headers)
  headers.set("Authorization", `Bearer ${token}`)
  let response
  try {
    response = await fetch(path, {
      ...options,
      cache: "no-store",
      credentials: "omit",
      headers,
    })
  } catch (error) {
    if (error.name === "AbortError") throw error
    throw new Error("The local service could not be reached. Try again.")
  }
  if (response.ok) return response

  let message = statusMessages[response.status] ?? messagesByStatus[response.status] ?? "The local service could not complete this request."
  if ([409, 422].includes(response.status)) {
    const error = await response.json().catch(() => null)
    const code = error?.error?.code
    const fallback = code === "capture_deleted" ? "This capture was deleted and cannot be imported again." : message
    message = Object.hasOwn(statusMessages, code) ? statusMessages[code] : fallback
  }
  throw new Error(message)
}

function AccessForm({ onAccess }) {
  const [tokenInput, setTokenInput] = useState("")
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState("")

  async function submit(event) {
    event.preventDefault()
    const bearer = tokenInput.trim()
    if (!bearer || checking) return
    setChecking(true)
    setError("")
    try {
      await request(bearer, "/v1/auth/check")
      onAccess(bearer)
      setTokenInput("")
    } catch (failure) {
      setError(failure.message)
    } finally {
      setChecking(false)
    }
  }

  return (
    <section className="panel access-panel" aria-labelledby="access-title">
      <h2 id="access-title">Workspace access</h2>
      <p className="muted">Enter the token from your local setup. Locking the workspace clears it from this tab.</p>
      <form onSubmit={submit}>
        <label htmlFor="access-token">Local access token</label>
        <input
          id="access-token"
          type="password"
          value={tokenInput}
          onChange={(event) => setTokenInput(event.target.value)}
          autoComplete="off"
          disabled={checking}
          required
        />
        <button className="primary" type="submit" disabled={!tokenInput.trim() || checking}>
          {checking ? "Checking token…" : "Open workspace"}
        </button>
      </form>
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  )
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

function Replay({ summary, token }) {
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
    request(token, `/v1/sessions/${encodeURIComponent(summary.id)}/frames?${query}`, { signal: controller.signal })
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
        if (!controller.signal.aborted) setFrameState({ key: frameKey, frame: null, error: error.message })
      })
    return () => controller.abort()
  }, [token, summary.id, side, ordinal, frameKey])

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

function InsoleWorkspace({ token }) {
  const [file, setFile] = useState(null)
  const [lookup, setLookup] = useState("")
  const [summary, setSummary] = useState(null)
  const [pending, setPending] = useState("")
  const [notice, setNotice] = useState("")
  const [error, setError] = useState("")
  const [pendingPurge, setPendingPurge] = useState("")
  const dialog = useRef(null)

  async function run(action, operation) {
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

  async function loadSession(id) {
    const response = await request(token, `/v1/sessions/${encodeURIComponent(id)}`)
    setSummary(await response.json())
    setLookup(id)
  }

  function upload(event) {
    event.preventDefault()
    if (!file || pending) return
    if (file.size > MAX_BYTES) {
      setNotice("")
      setError(messagesByStatus[413])
      return
    }
    run("upload", async () => {
      const response = await request(token, "/v1/imports/insole-sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: file,
      })
      const { id } = await response.json()
      await loadSession(id)
      setNotice(response.status === 201 ? "Capture imported." : "Existing capture reopened.")
    })
  }

  function openSession(event) {
    event.preventDefault()
    if (!pending && SESSION_ID.test(lookup.trim())) run("open", () => loadSession(lookup.trim()))
  }

  function download() {
    if (!summary || pending) return
    run("export", async () => {
      const response = await request(token, `/v1/sessions/${encodeURIComponent(summary.id)}/export`)
      const url = URL.createObjectURL(await response.blob())
      const link = document.createElement("a")
      link.href = url
      link.download = "insole-session.json"
      document.body.append(link)
      link.click()
      link.remove()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
      setNotice("Session summary downloaded.")
    })
  }

  function removeSession(id) {
    dialog.current?.close()
    if (pending) return
    run("delete", async () => {
      const response = await request(token, `/v1/sessions/${encodeURIComponent(id)}`, { method: "DELETE" })
      if (summary?.id === id) setSummary(null)
      if (lookup === id) setLookup("")
      setPendingPurge(response.status === 202 ? id : "")
      setNotice(response.status === 202 ? "Session hidden. Local deletion is still finishing." : "Session deleted.")
    })
  }

  const actionLabel = {
    upload: "Importing capture…",
    open: "Opening session…",
    export: "Preparing export…",
    delete: "Deleting session…",
  }[pending]

  return (
    <div className="workspace">
      <section className="panel capture-panel" aria-labelledby="capture-title">
        <h2 id="capture-title">Open a capture</h2>
        <div className="capture-forms">
          <form onSubmit={upload}>
            <label htmlFor="capture-file">Synthetic capture file</label>
            <input id="capture-file" type="file" accept=".json,application/json" onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
            <button type="submit" className="primary" disabled={!file || Boolean(pending)}>Import capture</button>
          </form>
          <form onSubmit={openSession}>
            <label htmlFor="session-id">Existing session ID</label>
            <input id="session-id" value={lookup} onChange={(event) => setLookup(event.target.value)} spellCheck="false" autoComplete="off" />
            <button type="submit" disabled={!SESSION_ID.test(lookup.trim()) || Boolean(pending)}>Open session</button>
          </form>
        </div>
        <div aria-live="polite" role="status">{actionLabel || notice}</div>
        {error && <p className="error" role="alert">{error}</p>}
        {pendingPurge && <button type="button" onClick={() => removeSession(pendingPurge)} disabled={Boolean(pending)}>Retry pending deletion</button>}
      </section>
      {summary ? (
        <>
          <div className="section-actions session-actions">
            <button type="button" onClick={download} disabled={Boolean(pending)}>Export summary</button>
            <button type="button" className="danger-outline" onClick={() => dialog.current?.showModal()} disabled={Boolean(pending)}>Delete session</button>
          </div>
          <div className="session-grid">
            <Replay key={summary.id} summary={summary} token={token} />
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

const workspaceViews = {
  insole: { label: "Insole", title: "Insole replay", intro: "Inspect pressure frames, recording gaps and capture provenance." },
  wearables: { label: "Wearables", title: "Wearable imports", intro: "Inspect observations and source details from synthetic wearable fixtures." },
  timeline: { label: "Timeline", title: "Training timeline", intro: "Review recorded activities and observations by local calendar day." },
  nutrition: { label: "Diary", title: "Food diary", intro: "Calculate portions and recipe yields using the synthetic food catalog." },
  capture: { label: "Capture", title: "Food and hydration capture", intro: "Review each draft and confirm the food or fluid amount." },
  labs: { label: "Labs", title: "Laboratory reports", intro: "Review synthetic observations before including them in trend series." },
  rehab: { label: "Rehab", title: "Rehabilitation diary", intro: "Track dated observations and review the exact synthetic plan revision." },
  dashboard: { label: "Dashboard", title: "Workspace dashboard", intro: "Inspect recorded observations and linked summaries by local date." },
  imaging: { label: "Imaging", title: "Imaging review", intro: "Open a synthetic DICOM preview and review its source metadata." },
  plans: { label: "Meal plans", title: "Nutrition planning", intro: "Check synthetic ingredients, allergens and budget." },
  handoff: { label: "Handoff", title: "Clinical handoff", intro: "Download a synthetic FHIR bundle containing selected verified records." },
}

export default function Home() {
  const [token, setToken] = useState("")
  const [view, setView] = useState("insole")
  const [entries, setEntries] = useState([])
  const activeView = workspaceViews[view]

  function lockWorkspace() {
    setToken("")
    setView("insole")
    setEntries([])
  }

  return (
    <>
      <a className="skip-link" href="#main">Skip to content</a>
      <header className="site-header">
        <div className="shell header-inner">
          <span className="brand">Personal Health</span>
          <span className="scope">Synthetic data only</span>
        </div>
      </header>
      <main id="main" className="shell main-content" tabIndex={-1}>
        <h1>{activeView.title}</h1>
        <p className="intro">{activeView.intro}</p>
        {token ? (
          <div className="workspace">
            <div className="workspace-controls">
              <nav className="workspace-views" aria-label="Workspace views">
                {Object.entries(workspaceViews).map(([id, option]) => (
                  <button key={id} type="button" aria-pressed={view === id} onClick={() => setView(id)}>{option.label}</button>
                ))}
              </nav>
              <button type="button" className="quiet" onClick={lockWorkspace}>Lock workspace</button>
            </div>
            <div hidden={view !== "insole"}><InsoleWorkspace token={token} /></div>
            <div hidden={view !== "wearables"}>
              <WearablePanel token={token} request={request} maxBytes={MAX_BYTES} importIdPattern={SESSION_ID} />
            </div>
            <div hidden={view !== "timeline"}><TimelinePanel token={token} request={request} /></div>
            <div hidden={view !== "timeline"}><TrainingRecordsPanel token={token} request={request} /></div>
            <div hidden={view !== "nutrition"}><NutritionPanel token={token} request={request} entries={entries} setEntries={setEntries} /></div>
            <div hidden={view !== "capture"}>
              <NutritionCapturePanel token={token} request={request} diaryFull={entries.length >= 100} onFood={(portion) => {
                const key = crypto.randomUUID()
                setEntries((previous) => [...previous, { key, portion }])
              }} />
            </div>
            <div hidden={view !== "labs"}><LabsPanel token={token} request={request} /></div>
            <div hidden={view !== "labs"}><LabDocumentsPanel token={token} request={request} /></div>
            <div hidden={view !== "rehab"}><RehabPanel token={token} request={request} /></div>
            <div hidden={view !== "dashboard"}><DashboardPanel token={token} request={request} /></div>
            <div hidden={view !== "imaging"}><ImagingPanel token={token} request={request} /></div>
            <div hidden={view !== "plans"}><MealPlanPanel token={token} request={request} /></div>
            <div hidden={view !== "handoff"}><ClinicalHandoffPanel token={token} request={request} /></div>
          </div>
        ) : <AccessForm onAccess={setToken} />}
      </main>
    </>
  )
}
