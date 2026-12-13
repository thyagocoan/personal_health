function pad(value) {
  return String(value).padStart(2, "0")
}

// Today's calendar date (YYYY-MM-DD) in the browser's own time zone, the same local day the
// dashboard and timeline bucket records by. `toISOString()` would give the UTC date instead.
export function localToday(now = new Date()) {
  return [now.getFullYear(), pad(now.getMonth() + 1), pad(now.getDate())].join("-")
}

// Moves a YYYY-MM-DD calendar date by whole days without involving any time zone.
export function shiftDay(day, offset) {
  const [year, month, date] = day.split("-").map(Number)
  return new Date(Date.UTC(year, month - 1, date + offset)).toISOString().slice(0, 10)
}

export function browserTimeZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"
  } catch {
    return "UTC"
  }
}
