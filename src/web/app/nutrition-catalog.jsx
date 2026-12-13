"use client"

import { useEffect, useRef, useState } from "react"

// Loads the synthetic food catalog once for the whole workspace. The diary and capture
// views share the result, and `retry` repeats a failed load.
export function useNutritionCatalog(token, request) {
  const [attempt, setAttempt] = useState(0)
  const [loaded, setLoaded] = useState(null)

  useEffect(() => {
    const controller = new AbortController()
    request(token, "/v1/nutrition/catalog", { signal: controller.signal })
      .then((response) => response.json())
      .then((foods) => {
        if (!Array.isArray(foods)) throw new Error("The local service could not complete this request.")
        if (!controller.signal.aborted) setLoaded({ attempt, foods, error: "" })
      })
      .catch((failure) => {
        if (!controller.signal.aborted && failure.name !== "AbortError") setLoaded({ attempt, foods: null, error: failure.message })
      })
    return () => controller.abort()
  }, [token, request, attempt])

  const current = loaded?.attempt === attempt
  return {
    foods: current ? loaded.foods : null,
    error: current ? loaded.error : "",
    loading: !current,
    retry: () => setAttempt((value) => value + 1),
  }
}

// Progress and failure for the shared catalog. The wrapper stays mounted and takes focus
// when a retry starts, so focus is not dropped when the retry button goes away.
export function CatalogNotice({ catalog }) {
  const wrapper = useRef(null)
  const idle = !catalog.loading && !catalog.error

  return (
    <div ref={wrapper} tabIndex={-1} className={idle ? "sr-only" : "panel catalog-notice"}>
      <p role="status">{catalog.loading ? "Loading the synthetic food catalog…" : ""}</p>
      {catalog.error && (
        <>
          <p className="error" role="alert">{catalog.error}</p>
          <button type="button" onClick={() => {
            wrapper.current?.focus()
            catalog.retry()
          }}>Retry loading the food catalog</button>
        </>
      )}
    </div>
  )
}
