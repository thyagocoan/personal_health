"use strict"

// Workout activity icons (TRAINING-08, design section 5.2). Drawn in this repository as simple
// 24-unit outline pictograms in the style of the shell icons in theme_ui.js; no icon set is
// copied. Built with createElementNS only: no markup strings and no image or data: URLs, so the
// dashboard's CSP (no img-src) is untouched. The icon is decoration; the visible workout name
// carries the meaning, so every icon is aria-hidden.
;(() => {
  const svgNamespace = "http://www.w3.org/2000/svg"

  // Each entry is a list of [element, attributes].
  const drawings = {
    running: [
      ["circle", { cx: 15.4, cy: 4.4, r: 1.9 }],
      ["path", { d: "M13.6 7.8 10.9 13.2" }],
      ["path", { d: "M7.8 10.6l3.6-2.9 3.3 2.6 2.9.4" }],
      ["path", { d: "M10.9 13.2l3.6 2.5-1.3 4.8" }],
      ["path", { d: "M10.9 13.2l-2.3 3.4H4.8" }],
    ],
    walking: [
      ["circle", { cx: 12.6, cy: 4.2, r: 1.9 }],
      ["path", { d: "M12.2 7.6 11.4 13.4" }],
      ["path", { d: "M9.2 11.6l2.9-3.6 2.4 2.7 1.9.9" }],
      ["path", { d: "M11.4 13.4l2.4 3.2.5 4" }],
      ["path", { d: "M11.4 13.4l-1.7 3.6-2.3 3.6" }],
    ],
    hiking: [
      ["circle", { cx: 11, cy: 4.2, r: 1.9 }],
      ["path", { d: "M10.6 7.6 9.8 13.4" }],
      ["path", { d: "M10.3 7.9 7.4 8.6l.6 4.1 2.1-.4" }],
      ["path", { d: "M10.4 8.9l2.8 2.5h3.2" }],
      ["path", { d: "M16.8 9.2V21" }],
      ["path", { d: "M9.8 13.4l2.4 3.1.5 4.1" }],
      ["path", { d: "M9.8 13.4l-1.6 3.6-2.4 3.6" }],
    ],
    cycling: [
      ["circle", { cx: 5.8, cy: 15.6, r: 3.6 }],
      ["circle", { cx: 18.2, cy: 15.6, r: 3.6 }],
      ["path", { d: "M5.8 15.6h5.6L8.9 9.2M11.4 15.6l4.4-6.4 2.4 6.4M8.9 9.2h6.9" }],
      ["path", { d: "M7.4 7.6h3" }],
      ["path", { d: "M15.8 9.2l-.7-2.2h2.2" }],
    ],
    indoor_cycling: [
      ["circle", { cx: 6.2, cy: 13.4, r: 3.2 }],
      ["circle", { cx: 17.8, cy: 13.4, r: 3.2 }],
      ["path", { d: "M6.2 13.4h5L9 7.6M11.2 13.4l3.9-5.8 2.7 5.8M9 7.6h6.1" }],
      ["path", { d: "M7.6 6.2h2.8" }],
      ["path", { d: "M15.1 7.6l-.6-2h2" }],
      ["path", { d: "M4.4 20.6 6.2 13.4l1.8 7.2" }],
      ["path", { d: "M3 20.6h18" }],
    ],
    swim_pool: [
      ["circle", { cx: 16.4, cy: 7.6, r: 1.9 }],
      ["path", { d: "M4.4 12.2 8.6 8.2l3.6 2.6 2.2-.8" }],
      ["path", { d: "M3 14.6h18" }],
      ["path", { d: "M3 19.2h18M6.5 17.7v3M12 17.7v3M17.5 17.7v3" }],
    ],
    swim_open_water: [
      ["circle", { cx: 16.4, cy: 7.6, r: 1.9 }],
      ["path", { d: "M4.4 12.2 8.6 8.2l3.6 2.6 2.2-.8" }],
      ["path", { d: "M3 15c1.5-1.2 3-1.2 4.5 0s3 1.2 4.5 0 3-1.2 4.5 0 3 1.2 4.5 0" }],
      ["path", { d: "M3 19.4c1.5-1.2 3-1.2 4.5 0s3 1.2 4.5 0 3-1.2 4.5 0 3 1.2 4.5 0" }],
    ],
    strength: [
      ["path", { d: "M7.4 12h9.2" }],
      ["rect", { x: 4.4, y: 7.6, width: 3, height: 8.8, rx: 1 }],
      ["rect", { x: 16.6, y: 7.6, width: 3, height: 8.8, rx: 1 }],
      ["path", { d: "M2.4 10v4M21.6 10v4" }],
    ],
    hiit: [
      ["circle", { cx: 12, cy: 13.6, r: 7.2 }],
      ["path", { d: "M9.8 3.4h4.4M12 3.4v3" }],
      ["path", { d: "M18.1 7.6l1.4-1.4" }],
      ["path", { d: "M12.9 9.4 10.2 14h3.6l-2.7 4.4" }],
    ],
    yoga: [
      ["circle", { cx: 12, cy: 4.6, r: 1.9 }],
      ["path", { d: "M12 7.8v6.4" }],
      ["path", { d: "M5.2 12.2 8.8 9.4h6.4l3.6 2.8" }],
      ["path", { d: "M4.6 18.6c2.6-2.8 12.2-2.8 14.8 0" }],
      ["path", { d: "M8.4 15.6 12 18.4l3.6-2.8" }],
    ],
    rowing: [
      ["circle", { cx: 9.8, cy: 5.4, r: 1.9 }],
      ["path", { d: "M10.2 8.6 8.6 13.4" }],
      ["path", { d: "M9.6 10.4h5.2" }],
      ["path", { d: "M16.2 6.6 12.4 21" }],
      ["path", { d: "M2.8 15.4h18.4l-2.6 3.4H5.4z" }],
    ],
    elliptical: [
      ["ellipse", { cx: 9, cy: 15.4, rx: 5, ry: 2.6 }],
      ["path", { d: "M17.4 20.6 15.8 5.4" }],
      ["path", { d: "M15.8 5.4 12 7.6" }],
      ["path", { d: "M14.6 4.4h2.6" }],
      ["path", { d: "M9 15.4l3.2-4.6" }],
      ["path", { d: "M3.4 20.6h17" }],
    ],
    other: [
      ["circle", { cx: 12, cy: 12, r: 8.6 }],
      ["path", { d: "M5.6 12.2h2.9l1.6-3.6 2.6 7.2 1.8-4.6 1 1h2.9" }],
    ],
  }

  // Display-only mirror of workout_detail._NAMES (design section 2.4), used when a workout
  // arrives without an `activity` key (the sync-status list). The API's key always wins.
  const names = {
    running: "running", run: "running", outdoorrun: "running", indoorrun: "running", trackrunning: "running",
    walking: "walking", walk: "walking", outdoorwalk: "walking", indoorwalk: "walking",
    hiking: "hiking", hike: "hiking",
    cycling: "cycling", outdoorcycle: "cycling", biking: "cycling", indoorcycle: "indoor_cycling",
    poolswim: "swim_pool", openwaterswim: "swim_open_water",
    traditionalstrengthtraining: "strength", functionalstrengthtraining: "strength",
    strengthtraining: "strength", weighttraining: "strength", coretraining: "strength",
    highintensityintervaltraining: "hiit", hiit: "hiit",
    yoga: "yoga", rowing: "rowing", indoorrow: "rowing", elliptical: "elliptical",
  }
  const keys = Object.freeze(Object.keys(drawings))

  function normalise(value) {
    return typeof value === "string" ? value.normalize("NFKC").toLowerCase().replace(/[\s_-]/g, "") : ""
  }

  function activityFor(name) {
    const key = names[normalise(name)]
    return Object.hasOwn(drawings, key ?? "") ? key : "other"
  }

  // Returns an outline SVG for an activity key; an unknown key gets the generic icon.
  function workoutIcon(key) {
    const activity = Object.hasOwn(drawings, key) ? key : "other"
    const svg = document.createElementNS(svgNamespace, "svg")
    svg.setAttribute("class", "health-icon workout-icon")
    svg.setAttribute("viewBox", "0 0 24 24")
    svg.setAttribute("fill", "none")
    svg.setAttribute("stroke", "currentColor")
    svg.setAttribute("stroke-width", "1.75")
    svg.setAttribute("stroke-linecap", "round")
    svg.setAttribute("stroke-linejoin", "round")
    svg.setAttribute("aria-hidden", "true")
    svg.setAttribute("focusable", "false")
    svg.dataset.activity = activity
    for (const [tag, attributes] of drawings[activity]) {
      const part = document.createElementNS(svgNamespace, tag)
      for (const [name, value] of Object.entries(attributes)) part.setAttribute(name, String(value))
      svg.append(part)
    }
    return svg
  }

  window.HealthWorkoutIcons = Object.freeze({ workoutIcon, activityFor, keys })
})()
