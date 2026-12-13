"use client"

import { useMemo, useRef, useState } from "react"
import InsolePanel from "./insole-panel"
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
import PanelBoundary from "./panel-boundary"
import TimeZoneList from "./time-zone-list"
import { useNutritionCatalog } from "./nutrition-catalog"
import { browserTimeZone, localToday } from "./lib/dates"
import { request, scopedRequest } from "./lib/request"

const MAX_BYTES = 8 * 1024 * 1024
const SESSION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

function AccessForm({ onAccess }) {
  const [tokenInput, setTokenInput] = useState("")
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState("")
  const field = useRef(null)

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
      field.current?.focus()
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
          ref={field}
          id="access-token"
          type="password"
          value={tokenInput}
          onChange={(event) => setTokenInput(event.target.value)}
          autoComplete="off"
          readOnly={checking}
          aria-invalid={error ? "true" : undefined}
          aria-describedby={error ? "access-error" : undefined}
          required
        />
        <button className="primary" type="submit" disabled={!tokenInput.trim() || checking}>
          {checking ? "Checking token…" : "Open workspace"}
        </button>
      </form>
      {error && <p id="access-error" className="error" role="alert">{error}</p>}
    </section>
  )
}

const workspaceViews = {
  dashboard: { label: "Dashboard", title: "Health overview", intro: "Review your recorded activity, training, nutrition and rehabilitation." },
  insole: { label: "Insole", title: "Insole replay", intro: "Inspect pressure frames, recording gaps and capture provenance." },
  wearables: { label: "Wearables", title: "Wearable imports", intro: "Inspect observations and source details from synthetic wearable fixtures." },
  timeline: { label: "Timeline", title: "Training timeline", intro: "Review recorded activities and observations by local calendar day." },
  nutrition: { label: "Diary", title: "Food diary", intro: "Calculate portions and recipe yields using the synthetic food catalog." },
  capture: { label: "Capture", title: "Food and hydration capture", intro: "Review each draft and confirm the food or fluid amount." },
  labs: { label: "Labs", title: "Laboratory reports", intro: "Review synthetic observations before including them in trend series." },
  rehab: { label: "Rehab", title: "Rehabilitation diary", intro: "Track dated observations and review the exact synthetic plan revision." },
  imaging: { label: "Imaging", title: "Imaging review", intro: "Open a synthetic DICOM preview and review its source metadata." },
  plans: { label: "Meal plans", title: "Nutrition planning", intro: "Check synthetic ingredients, allergens and budget." },
  handoff: { label: "Handoff", title: "Clinical handoff", intro: "Download a synthetic FHIR bundle containing selected verified records." },
}

// Every view stays mounted so its unsaved work survives switching views. Each one has its
// own boundary: a view that fails to render does not take the others, or the token, with it.
function View({ id, view, label = workspaceViews[id].title, children }) {
  return (
    <div hidden={view !== id}>
      <PanelBoundary label={label}>{children}</PanelBoundary>
    </div>
  )
}

function Workspace({ token, request, signal, view, today, zone }) {
  const [entries, setEntries] = useState([])
  const catalog = useNutritionCatalog(token, request)

  return (
    <>
      <TimeZoneList zone={zone} />
      <View id="insole" view={view}>
        <InsolePanel token={token} request={request} signal={signal} maxBytes={MAX_BYTES} sessionIdPattern={SESSION_ID} />
      </View>
      <View id="wearables" view={view}>
        <WearablePanel token={token} request={request} maxBytes={MAX_BYTES} importIdPattern={SESSION_ID} />
      </View>
      <View id="timeline" view={view}><TimelinePanel token={token} request={request} zone={zone} /></View>
      <View id="timeline" view={view} label="Training annotations"><TrainingRecordsPanel token={token} request={request} /></View>
      <View id="nutrition" view={view}>
        <NutritionPanel token={token} request={request} catalog={catalog} entries={entries} setEntries={setEntries} />
      </View>
      <View id="capture" view={view}>
        <NutritionCapturePanel token={token} request={request} catalog={catalog} diaryFull={entries.length >= 100} onFood={(portion) => {
          const key = crypto.randomUUID()
          setEntries((previous) => [...previous, { key, portion }])
        }} />
      </View>
      <View id="labs" view={view}><LabsPanel token={token} request={request} /></View>
      <View id="labs" view={view} label="Lab documents"><LabDocumentsPanel token={token} request={request} /></View>
      <View id="rehab" view={view}><RehabPanel token={token} request={request} /></View>
      <View id="dashboard" view={view}>
        <DashboardPanel token={token} request={request} active={view === "dashboard"} today={today} zone={zone} />
      </View>
      <View id="imaging" view={view}><ImagingPanel token={token} request={request} signal={signal} /></View>
      <View id="plans" view={view}><MealPlanPanel token={token} request={request} /></View>
      <View id="handoff" view={view}><ClinicalHandoffPanel token={token} request={request} signal={signal} /></View>
    </>
  )
}

function readClock(previous) {
  const next = { today: localToday(), zone: browserTimeZone() }
  return previous?.today === next.today && previous.zone === next.zone ? previous : next
}

export default function Home() {
  // The token lives only in this component's state: never in storage, the URL or logs.
  // `controller` cancels every request the workspace still has in flight when it is locked.
  const [access, setAccess] = useState(null)
  const [view, setView] = useState("dashboard")
  const [clock, setClock] = useState(null)
  const main = useRef(null)
  const signal = access?.controller.signal
  const scoped = useMemo(() => (signal ? scopedRequest(signal) : null), [signal])
  const activeView = workspaceViews[view]

  // The control that had focus is removed on both transitions, so focus moves to the main
  // region, which is always mounted.
  function unlockWorkspace(token) {
    main.current?.focus()
    setClock(readClock(clock))
    setAccess({ token, controller: new AbortController() })
  }

  function lockWorkspace() {
    access?.controller.abort()
    main.current?.focus()
    setAccess(null)
    setView("dashboard")
  }

  function showView(id) {
    // Re-read the local date when the dashboard is opened, so its default period follows
    // the calendar when the workspace stays open past midnight.
    if (id === "dashboard") setClock(readClock(clock))
    setView(id)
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
      <main id="main" ref={main} className="shell main-content" tabIndex={-1}>
        <h1>{access ? activeView.title : "Personal Health"}</h1>
        <p className="intro">{access ? activeView.intro : "Open your local health workspace."}</p>
        {access ? (
          <div className="workspace">
            <div className="workspace-controls">
              <nav className="workspace-views" aria-label="Workspace views">
                {Object.entries(workspaceViews).map(([id, option]) => (
                  <button key={id} type="button" aria-pressed={view === id} onClick={() => showView(id)}>{option.label}</button>
                ))}
              </nav>
              <div className="section-actions">
                <button type="button" className="quiet" onClick={lockWorkspace}>Lock workspace</button>
              </div>
            </div>
            <PanelBoundary label="The workspace">
              <Workspace token={access.token} request={scoped} signal={signal} view={view} today={clock.today} zone={clock.zone} />
            </PanelBoundary>
            <p className="records-note">
              Your own records are kept in a separate local dashboard.{" "}
              <a href="http://127.0.0.1:3110" target="_blank" rel="noreferrer">Open local records dashboard (new tab)</a>
            </p>
          </div>
        ) : <AccessForm onAccess={unlockWorkspace} />}
      </main>
    </>
  )
}
