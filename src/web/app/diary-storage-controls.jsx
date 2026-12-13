"use client"

import { useState } from "react"

const messages = {
  404: "This diary is unavailable.",
  422: "Check the diary date, portions and recipes.",
  record_deleted: "This diary has been deleted. Start a new diary.",
  revision_conflict: "This diary has changed. Reopen it before saving.",
}

// `busy` is shared with the diary panel: `onBusy` reports this component's own requests so
// the panel's controls are disabled while a diary is being saved or opened, and vice versa.
export default function DiaryStorageControls({ token, request, draft, busy, onBusy, onLoad, onNew, onDay }) {
  const [currentId, setCurrentId] = useState("")
  const [revision, setRevision] = useState(0)
  const [lookupId, setLookupId] = useState("")
  const [message, setMessage] = useState("")
  const [error, setError] = useState("")

  async function persist(event) {
    event.preventDefault()
    if (busy) return
    onBusy(true)
    setError("")
    setMessage("")
    const id = currentId || crypto.randomUUID()
    setCurrentId(id)
    try {
      const response = await request(token, `/v1/records/diary/${id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ synthetic: true, ...draft, revision }),
      }, messages)
      const saved = await response.json()
      setRevision(saved.revision)
      setLookupId(saved.id)
      setMessage(`Saved diary revision ${saved.revision}.`)
    } catch (failure) {
      setError(failure.message)
    } finally {
      onBusy(false)
    }
  }

  async function reopen(event) {
    event.preventDefault()
    if (busy) return
    onBusy(true)
    setError("")
    setMessage("")
    try {
      const response = await request(token, `/v1/records/diary/${encodeURIComponent(lookupId.trim())}`, {}, messages)
      const saved = await response.json()
      setCurrentId(saved.id)
      setRevision(saved.revision)
      onLoad(saved.payload)
      setMessage(`Opened diary revision ${saved.revision}.`)
    } catch (failure) {
      setError(failure.message)
    } finally {
      onBusy(false)
    }
  }

  return (
    <section className="panel capture-panel" aria-labelledby="stored-diary-heading">
      <h2 id="stored-diary-heading">Saved diaries</h2>
      <div className="capture-forms">
        <form onSubmit={persist}>
          <label htmlFor="diary-day">Diary date</label>
          <input id="diary-day" type="date" value={draft.day} onChange={(event) => onDay(event.target.value)} required />
          <button type="submit" disabled={busy || !draft.entries.length}>Save diary</button>
          <button type="button" disabled={busy} onClick={() => {
            setCurrentId("")
            setRevision(0)
            setLookupId("")
            setMessage("")
            setError("")
            onNew()
          }}>Start new diary</button>
        </form>
        <form onSubmit={reopen}>
          <label htmlFor="saved-diary-id">Saved diary ID</label>
          <input id="saved-diary-id" value={lookupId} onChange={(event) => setLookupId(event.target.value)} required maxLength={36} />
          <button type="submit" disabled={busy}>Open diary</button>
        </form>
      </div>
      {message && <p role="status">{message}</p>}
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  )
}
