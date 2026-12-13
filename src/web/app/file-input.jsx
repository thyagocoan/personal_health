"use client"

import { useEffect, useRef } from "react"

// File field whose selection lives in the parent's state. Opening the picker clears the
// field first so the same file can be chosen again, and the field empties whenever the
// parent drops the file (format change, or a file that can no longer be read).
export default function FileInput({ file, onFile, ...props }) {
  const input = useRef(null)

  useEffect(() => {
    if (!file && input.current) input.current.value = ""
  }, [file])

  return (
    <input
      {...props}
      ref={input}
      type="file"
      onClick={(event) => {
        event.currentTarget.value = ""
        onFile(null)
      }}
      onChange={(event) => onFile(event.target.files?.[0] ?? null)}
    />
  )
}
