export const CHOOSE_FILE_AGAIN = "Choose the file again."

// Reads a chosen file up front. A File kept in state stops being readable once the file
// changes on disk; reading it here separates that from a network failure. `onUnreadable`
// lets the caller drop the stale selection.
export async function readBytes(blob, onUnreadable) {
  try {
    return new Uint8Array(await blob.arrayBuffer())
  } catch {
    onUnreadable?.()
    throw new Error(CHOOSE_FILE_AGAIN)
  }
}

export async function encodeBase64(blob, onUnreadable) {
  const bytes = await readBytes(blob, onUnreadable)
  let binary = ""
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

// Saves a blob through a temporary link. Nothing is downloaded once `signal` has aborted,
// so an export that was still in flight cannot land after the workspace is locked.
export function downloadBlob(blob, filename, signal) {
  if (signal?.aborted) throw new DOMException("The download was cancelled.", "AbortError")
  const url = URL.createObjectURL(blob)
  const link = document.createElement("a")
  link.href = url
  link.download = filename
  document.body.append(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
