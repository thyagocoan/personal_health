export const UPLOAD_TOO_LARGE = "The file exceeds the 8 MiB upload limit."

const messagesByStatus = {
  401: "The local access token was rejected. Check the token from your local setup.",
  403: "This request was denied.",
  404: "That record was not found. Check the ID.",
  409: "This record changed since you opened it. Reopen it and try again.",
  413: UPLOAD_TOO_LARGE,
  422: "The request was not valid. Check the fields and try again.",
}

export function isAbort(failure) {
  return failure?.name === "AbortError"
}

// Sends an owner-authorized request to the same-origin API. `statusMessages` maps an HTTP
// status, or an error code returned with a 409 or 422, to the wording a panel wants to show.
export async function request(token, path, options = {}, statusMessages = {}) {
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
    if (isAbort(error)) throw error
    throw new Error("The local service could not be reached. Try again.")
  }
  if (response.ok) return response

  let message = statusMessages[response.status] ?? messagesByStatus[response.status] ?? "The local service could not complete this request."
  if ([409, 422].includes(response.status)) {
    const error = await response.json().catch(() => null)
    const code = error?.error?.code
    if (Object.hasOwn(statusMessages, code)) message = statusMessages[code]
  }
  throw new Error(message)
}

function linked(scope, signal) {
  if (!signal) return scope
  if (typeof AbortSignal.any === "function") return AbortSignal.any([scope, signal])
  const controller = new AbortController()
  for (const source of [scope, signal]) {
    if (source.aborted) controller.abort(source.reason)
    else source.addEventListener("abort", () => controller.abort(source.reason), { once: true })
  }
  return controller.signal
}

// Returns a `request` whose calls are also cancelled when `scope` aborts (the workspace lock).
export function scopedRequest(scope) {
  return (token, path, options = {}, statusMessages) =>
    request(token, path, { ...options, signal: linked(scope, options.signal) }, statusMessages)
}
