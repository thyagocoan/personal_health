import { useRef, useState } from "react"
import { isAbort } from "./request"

// Shared wrapper for a panel's requests: one action at a time, with its progress label,
// success notice and error message. A request cancelled by the workspace lock is not an error.
export function useAsyncAction() {
  const [pending, setPending] = useState("")
  const [notice, setNotice] = useState("")
  const [error, setError] = useState("")
  const running = useRef(false)

  async function run(operation, label = "Working…") {
    if (running.current) return
    running.current = true
    setPending(label)
    setNotice("")
    setError("")
    try {
      await operation()
    } catch (failure) {
      if (!isAbort(failure)) setError(failure.message)
    } finally {
      running.current = false
      setPending("")
    }
  }

  return { pending, busy: Boolean(pending), notice, error, setNotice, setError, run }
}
