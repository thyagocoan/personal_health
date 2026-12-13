import { createHash } from "node:crypto"
import { readFile } from "node:fs/promises"
import { isAbsolute, join } from "node:path"
import { chromium, expect } from "@playwright/test"

const [baseURL, localHome] = process.argv.slice(2)
const base = new URL(baseURL)
if (base.protocol !== "http:" || base.hostname !== "127.0.0.1" || base.href !== `${base.origin}/`) {
  throw new Error("Expected the loopback web origin at http://127.0.0.1:<port>")
}
if (!localHome || !isAbsolute(localHome)) {
  throw new Error("Expected the absolute local settings directory")
}

const token = (await readFile(join(localHome, "secrets", "owner-token"), "utf8")).trim()
const fixturePath = new URL("../../tests/fixtures/golden-insole.json", import.meta.url)
const fixture = await readFile(fixturePath)
const digest = createHash("sha256").update(fixture).digest("hex")
// A fixed browser zone far from UTC, so a default that used the UTC date (or a hard-coded
// zone) instead of the browser's local day would show up for about half of every day.
const timezoneId = "Pacific/Auckland"
const viewport = { width: 390, height: 844 }

// The calendar date in the browser's zone, `offset` days from today, as YYYY-MM-DD.
function zoneDay(offset = 0) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: timezoneId, year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(new Date())
  const part = (type) => Number(parts.find((item) => item.type === type).value)
  return new Date(Date.UTC(part("year"), part("month") - 1, part("day") + offset)).toISOString().slice(0, 10)
}
const browser = await chromium.launch(
  process.env.PLAYWRIGHT_BROWSER_CHANNEL ? { channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL } : {},
)

try {
  const page = await browser.newPage({ viewport, acceptDownloads: true, timezoneId, locale: "en-AU" })
  const externalRequests = []
  let pageErrors = 0
  page.on("pageerror", () => { pageErrors += 1 })
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === base.origin) return route.continue()
    externalRequests.push(true)
    return route.abort()
  })

  // The current view must not scroll sideways at a narrow phone, a tablet or a desktop width.
  async function expectNoHorizontalOverflow(view) {
    for (const width of [320, 768, 1280]) {
      await page.setViewportSize({ width, height: viewport.height })
      const [content, available] = await page.evaluate(() => [
        document.documentElement.scrollWidth, document.documentElement.clientWidth,
      ])
      expect(content, `${view} is wider than a ${width}px viewport`).toBeLessThanOrEqual(available)
    }
    await page.setViewportSize(viewport)
  }

  await page.goto(base.href)
  await page.getByLabel("Local access token").fill("invalid-token")
  await page.getByRole("button", { name: "Open workspace" }).click()
  await expect(page.getByRole("alert").filter({ hasText: "token was rejected" })).toBeVisible()
  await expect(page.getByLabel("Local access token")).toBeFocused()
  await page.getByLabel("Local access token").fill(token)
  const defaultStart = zoneDay(-6)
  await page.getByRole("button", { name: "Open workspace" }).click()
  await expect(page.getByRole("heading", { name: "Health overview" })).toBeVisible()
  await expect(page.locator("#main")).toBeFocused()
  // The default period is the seven local days ending today, in the browser's own zone.
  // (Both readings of the clock are accepted in case midnight passes during the check.)
  expect([defaultStart, zoneDay(-6)]).toContain(await page.locator("#dashboard-day").inputValue())
  await expect(page.locator("#dashboard-zone")).toHaveValue(timezoneId)
  await expect(page.getByRole("heading", { name: "Activity by day" })).toBeVisible()
  await expect(page.getByRole("region", { name: "Activity by day" }).getByRole("button")).toHaveCount(7)
  await page.getByRole("button", { name: "Insole", exact: true }).click()
  await page.getByLabel("Synthetic capture file").setInputFiles({
    name: "golden-insole.json",
    mimeType: "application/json",
    buffer: fixture,
  })

  const firstImport = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/v1/imports/insole-sessions",
  )
  await page.getByRole("button", { name: "Import capture" }).click()
  const firstImportResponse = await firstImport
  expect([200, 201]).toContain(firstImportResponse.status())
  const { id, source_sha256: sourceHash } = await firstImportResponse.json()
  expect(sourceHash).toBe(digest)
  await expect(page.getByText("4 / 5", { exact: true })).toBeVisible()
  await expect(page.getByText("5 / 5", { exact: true })).toBeVisible()
  await expect(page.getByText("Cadence unavailable for this session.")).toBeVisible()
  await expect(page.getByText(digest, { exact: true })).toBeVisible()

  const slider = page.getByRole("slider")
  await slider.press("ArrowRight")
  await slider.press("ArrowRight")
  await expect(page.getByText("Frame 2 is missing")).toBeVisible()
  await expect(page.getByRole("table")).toHaveCount(0)
  await page.getByRole("radio", { name: "Right" }).check()
  await expect(page.getByRole("table", { name: "Frame 2 pressure readings in kilopascals" })).toBeVisible()
  await expect(page.getByText("55 kPa", { exact: true })).toBeVisible()

  await page.getByRole("button", { name: "Import capture" }).click()
  await expect(page.getByText("Existing capture reopened.", { exact: true })).toBeVisible()
  await expect(page.getByLabel("Existing session ID")).toHaveValue(id)

  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Export summary" }).click(),
  ])
  const exported = JSON.parse(await readFile(await download.path(), "utf8"))
  expect(download.suggestedFilename()).toBe("insole-session.json")
  expect(exported.id).toBe(id)
  expect(exported.source_sha256).toBe(digest)

  await page.getByRole("button", { name: "Delete session" }).click()
  await expect(page.getByRole("dialog")).toBeVisible()
  await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click()
  await expect(page.getByRole("dialog")).toBeHidden()
  await expect(page.getByRole("heading", { name: "Pressure replay" })).toBeVisible()

  await page.getByRole("button", { name: "Wearables", exact: true }).click()
  await expect(page.getByRole("heading", { name: "Wearable imports" })).toBeVisible()
  const fileInput = page.getByLabel("Synthetic wearable file")
  const importButton = page.getByRole("button", { name: "Import wearable file" })
  const lookup = page.getByLabel("Existing wearable import ID")
  const appleFixture = new URL("../../tests/fixtures/wearable-apple.xml", import.meta.url)
  await fileInput.setInputFiles({name: "wearable-apple.xml", mimeType: "application/xml", buffer: await readFile(appleFixture)})
  await importButton.click()
  await expect(page.getByText("Existing wearable import reopened.")).toBeVisible()
  await expect(page.getByRole("heading", { name: "Imported observations" })).toBeVisible()
  const appleId = await lookup.inputValue()
  expect(appleId).toBeTruthy()
  await page.getByLabel("Wearable file format").selectOption("fit")
  const fitFixture = new URL("../../tests/fixtures/wearable-garmin.fit", import.meta.url)
  await fileInput.setInputFiles({name: "wearable-garmin.fit", mimeType: "application/octet-stream", buffer: await readFile(fitFixture)})
  const fitResponse = page.waitForResponse((response) => new URL(response.url()).search === "?format=fit" && response.status() === 200)
  await importButton.click()
  const fitImport = await (await fitResponse).json()
  await expect(lookup).toHaveValue(fitImport.id)
  expect(fitImport.id).not.toBe(appleId)
  expect(fitImport.records.length).toBeGreaterThan(0)
  for (const [format, name] of [
    ["tcx", "wearable-workout.tcx"],
    ["gpx", "wearable-route.gpx"],
    ["csv", "wearable-samples.csv"],
  ]) {
    await page.getByLabel("Wearable file format").selectOption(format)
    const fixtureUrl = new URL(`../../tests/fixtures/${name}`, import.meta.url)
    await fileInput.setInputFiles({ name, mimeType: "application/octet-stream", buffer: await readFile(fixtureUrl) })
    const imported = page.waitForResponse((response) => new URL(response.url()).search === `?format=${format}`)
    await importButton.click()
    const response = await imported
    expect(response.status()).toBe(200)
    const data = await response.json()
    expect(data.source_format).toBe(format)
    await expect(lookup).toHaveValue(data.id)
  }
  await lookup.fill(appleId)
  await page.getByRole("button", { name: "Open wearable import" }).click()
  await expect(page.getByText("Wearable import opened.")).toBeVisible()
  await expect(lookup).toHaveValue(appleId)

  await page.getByRole("button", { name: "Timeline", exact: true }).click()
  await page.locator("#timeline-day").fill("2026-03-08")
  await page.locator("#timeline-timezone").fill("America/New_York")
  await page.getByRole("button", { name: "Load timeline" }).click()
  await expect(page.getByRole("status").filter({ hasText: "23-hour calendar day" })).toBeVisible()

  await page.getByRole("button", { name: "Diary", exact: true }).click()
  await page.locator("#diary-source").selectOption("food_id:fixture-oats")
  await page.getByRole("button", { name: "Add portion", exact: true }).click()
  await page.getByRole("button", { name: "Calculate nutrition totals" }).click()
  await expect(page.getByText("150 kcal", { exact: true })).toBeVisible()
  await page.getByRole("button", { name: "Save diary", exact: true }).click()
  await expect(page.getByText("Saved diary revision 1.", { exact: true })).toBeVisible()
  await page.getByRole("button", { name: "Open diary", exact: true }).click()
  await expect(page.getByText("Opened diary revision 1.", { exact: true })).toBeVisible()
  await expect(page.getByText("150 kcal", { exact: true })).toBeVisible()

  await page.getByRole("button", { name: "Capture", exact: true }).click()
  await page.getByLabel("Capture method").selectOption("hydration")
  const reviewForm = page.getByRole("region", { name: "Review draft" })
  // Two entries on the same capture date: the dashboard must add their volumes as numbers.
  const hydrationEntries = [{ amount: "0.25", unit: "l", ml: 250 }, { amount: "500", unit: "ml", ml: 500 }]
  let captureDay = ""
  for (const { amount, unit, ml } of hydrationEntries) {
    await page.getByRole("button", { name: "Create review draft" }).click()
    await reviewForm.getByLabel("Amount", { exact: true }).fill(amount)
    await reviewForm.getByLabel("Unit", { exact: true }).selectOption(unit)
    captureDay = await reviewForm.getByLabel("Capture date").inputValue()
    await page.getByRole("button", { name: "Confirm reviewed entry" }).click()
    await expect(page.getByText(`water · ${ml} ml`, { exact: true })).toBeVisible()
  }
  expect([zoneDay(-1), zoneDay()]).toContain(captureDay)

  await page.getByRole("button", { name: "Labs", exact: true }).click()
  await page.getByRole("button", { name: "Preview report" }).click()
  await expect(page.getByRole("button", { name: "Show verified trends" })).toBeDisabled()
  await page.getByRole("checkbox", { name: "Verified fixture-protein from fixture-lab-first" }).check()
  await page.getByRole("button", { name: "Show verified trends" }).click()
  await expect(page.getByRole("heading", { name: "fixture-protein (g/L)" })).toBeVisible()
  await page.getByLabel("Document format").selectOption("pdf")
  await page.getByRole("button", { name: "Import synthetic example" }).click()
  const documentReview = page.getByRole("region", { name: "Review lab document" })
  await documentReview.getByRole("checkbox").check()
  await documentReview.getByRole("button", { name: "Save lab review" }).click()
  await expect(page.getByText("Observation review saved.", { exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390)
  await expectNoHorizontalOverflow("The labs view")

  await page.getByRole("button", { name: "Timeline", exact: true }).click()
  await page.getByRole("button", { name: "Save training annotation" }).click()
  await expect(page.getByText("Training annotation saved.", { exact: true })).toBeVisible()

  await page.getByRole("button", { name: "Rehab", exact: true }).click()
  await page.getByRole("button", { name: "Save rehab record" }).click()
  await expect(page.getByText("Synthetic rehab record saved.", { exact: true })).toBeVisible()

  await page.getByRole("button", { name: "Dashboard", exact: true }).click()
  await page.locator("#dashboard-day").fill(captureDay)
  await page.locator("#dashboard-zone").fill(timezoneId)
  await page.locator("#dashboard-days").selectOption("1")
  await page.getByRole("button", { name: "Show dashboard" }).click()
  const hydrationTotal = new Intl.NumberFormat("en").format(hydrationEntries.reduce((sum, { ml }) => sum + ml, 0))
  await expect(page.locator(".dashboard-metric").filter({ hasText: "Hydration logged" }))
    .toHaveText(new RegExp(`Hydration logged\\s*${hydrationTotal} mL`))
  await page.locator("#dashboard-day").fill("2026-03-08")
  await page.locator("#dashboard-zone").fill("America/New_York")
  await page.locator("#dashboard-days").selectOption("7")
  await page.getByRole("button", { name: "Show dashboard" }).click()
  const activity = page.getByRole("region", { name: "Activity by day" })
  await expect(activity.getByText("Wearable observations · America/New_York")).toBeVisible()
  await expect(activity.getByRole("button")).toHaveCount(7)
  await activity.getByRole("button").first().press("Enter")
  await expect(activity.getByRole("button").first()).toHaveAttribute("aria-pressed", "true")
  await expect(page.getByText(/23 hours ·/)).toBeVisible()
  await expect(page.getByText("No records for this date.").first()).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390)
  await expectNoHorizontalOverflow("The dashboard")
  await page.locator("#dashboard-day").fill("2026-01-04")
  await page.locator("#dashboard-zone").fill("Australia/Sydney")
  await page.locator("#dashboard-days").selectOption("1")
  await page.getByRole("button", { name: "Show dashboard" }).click()
  const appleSource = page.getByRole("button", { name: "Wearable import " + appleId.slice(-8), exact: true })
  await appleSource.click()
  await expect(page.getByRole("status").filter({ hasText: appleId })).toContainText("SHA-256")
  await page.getByRole("button", { name: "Close source" }).click()
  await expect(appleSource).toBeFocused()
  await page.getByRole("button", { name: "Insole", exact: true }).click()
  await page.getByRole("button", { name: "Dashboard", exact: true }).click()
  await expect(page.locator("#dashboard-day")).toHaveValue("2026-01-04")
  await expect(appleSource).toBeVisible()

  await page.getByRole("button", { name: "Imaging", exact: true }).click()
  await page.getByRole("button", { name: "Import synthetic imaging example" }).click()
  await expect(page.getByRole("img", { name: "Synthetic grayscale DICOM preview" })).toBeVisible()
  await page.getByLabel("Burned-in text review").selectOption("not_seen")
  await page.getByLabel("Calibration metadata review").selectOption("accepted")
  await page.getByRole("button", { name: "Save imaging review" }).click()
  await expect(page.getByText(/Revision 2 · 16 × 16 pixels/)).toBeVisible()

  await page.getByRole("button", { name: "Meal plans", exact: true }).click()
  await page.getByRole("button", { name: "Check plan constraints", exact: true }).click()
  await expect(page.getByText("Meal plan ready", { exact: true })).toBeVisible()
  await page.getByRole("button", { name: "Save supplement entry", exact: true }).click()
  await expect(page.getByText(/Supplement revision 1/)).toBeVisible()

  await page.getByRole("button", { name: "Handoff", exact: true }).click()
  await page.getByRole("button", { name: "Load eligible records", exact: true }).click()
  await page.getByRole("checkbox", { name: "Include reviewed imaging reference" }).check()
  const [handoff] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download selected FHIR bundle" }).click(),
  ])
  expect(handoff.suggestedFilename()).toBe("synthetic-fhir-handoff.json")
  const bundle = JSON.parse(await readFile(await handoff.path(), "utf8"))
  expect(bundle.entry.map(({ resource }) => resource.resourceType)).toEqual(["ImagingStudy", "Patient", "Provenance"])

  await page.getByRole("button", { name: "Insole", exact: true }).click()
  await expect(page.getByRole("heading", { name: "Pressure replay" })).toBeVisible()
  await page.getByRole("button", { name: "Lock workspace" }).click()
  await expect(page.getByLabel("Local access token")).toHaveValue("")
  await expect(page.locator("#main")).toBeFocused()
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0])
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390)
  await expectNoHorizontalOverflow("The access form")
  expect(externalRequests.length).toBe(0)
  expect(pageErrors).toBe(0)
  console.log("Browser smoke passed: owner access, imports, replay, nutrition, training, lab review, rehab, dashboard, imaging, and scoped exchange")
} finally {
  await browser.close()
}
