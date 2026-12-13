"use strict"

// Loaded without defer in each page's <head>, so the theme is on <html> before the first paint.
// The choice is a UI preference only: "auto" follows the Windows light or dark setting.
;(() => {
  const storageKey = "personal-health:theme:v1"
  const choices = ["auto", "light", "dark"]
  const root = document.documentElement
  const darkQuery = typeof window.matchMedia === "function" ? window.matchMedia("(prefers-color-scheme: dark)") : null
  const svgNamespace = "http://www.w3.org/2000/svg"

  // 24-unit outline icons. Each entry is a list of [element, attributes].
  const icons = {
    overview: [
      ["rect", { x: 3.5, y: 3.5, width: 7, height: 7, rx: 2 }],
      ["rect", { x: 13.5, y: 3.5, width: 7, height: 7, rx: 2 }],
      ["rect", { x: 3.5, y: 13.5, width: 7, height: 7, rx: 2 }],
      ["rect", { x: 13.5, y: 13.5, width: 7, height: 7, rx: 2 }],
    ],
    heart: [["path", { d: "M12 20.2s-7.6-4.6-7.6-10.4A4.3 4.3 0 0 1 12 7.2a4.3 4.3 0 0 1 7.6 2.6c0 5.8-7.6 10.4-7.6 10.4z" }]],
    labs: [
      ["path", { d: "M12 3.2s6.2 6.6 6.2 11.2a6.2 6.2 0 0 1-12.4 0C5.8 9.8 12 3.2 12 3.2z" }],
      ["path", { d: "M9.2 15.2a3 3 0 0 0 2.8 2.6" }],
    ],
    activity: [["path", { d: "M12 21a6.5 6.5 0 0 0 6.5-6.5c0-4.6-3.6-7-5-11.5-1.1 3-2.2 4.3-3.7 5.5-.4-1.1-.6-2-.6-3C7 7.6 5.5 10.6 5.5 14.5A6.5 6.5 0 0 0 12 21z" }]],
    sleep: [["path", { d: "M19.8 14.6A8.2 8.2 0 0 1 9.4 4.2a8.2 8.2 0 1 0 10.4 10.4z" }]],
    body: [
      ["circle", { cx: 12, cy: 4.8, r: 2 }],
      ["path", { d: "M5.5 9h13M12 9v5.5M12 14.5 8.8 21M12 14.5l3.2 6.5" }],
    ],
    nutrition: [
      ["path", { d: "M5 19c0-8 5.8-14 14-14 0 8.2-6 14-14 14z" }],
      ["path", { d: "M5 19l7.5-7.5" }],
    ],
    records: [
      ["path", { d: "M7 3.5h6.8L18.5 8v12.5H7z" }],
      ["path", { d: "M13.5 3.5V8h5M10 12.5h5.5M10 16.5h5.5" }],
    ],
    data: [
      ["ellipse", { cx: 12, cy: 6, rx: 7, ry: 2.8 }],
      ["path", { d: "M5 6v12c0 1.5 3.1 2.8 7 2.8s7-1.3 7-2.8V6M5 12c0 1.5 3.1 2.8 7 2.8s7-1.3 7-2.8" }],
    ],
    profile: [
      ["circle", { cx: 12, cy: 8, r: 3.8 }],
      ["path", { d: "M4.5 20.5a7.5 7.5 0 0 1 15 0" }],
    ],
    research: [
      ["circle", { cx: 10.5, cy: 10.5, r: 6 }],
      ["path", { d: "M20 20l-5.2-5.2" }],
    ],
    stats: [["path", { d: "M4 20.5h16M7.5 17V11.5M12 17V5M16.5 17V8.5" }]],
    timeline: [
      ["circle", { cx: 6.5, cy: 7, r: 1.8 }],
      ["circle", { cx: 6.5, cy: 17, r: 1.8 }],
      ["path", { d: "M6.5 8.8v6.4M11 7h8.5M11 17h8.5" }],
    ],
    medicines: [
      ["rect", { x: 3.5, y: 8.5, width: 17, height: 7, rx: 3.5, transform: "rotate(-45 12 12)" }],
      ["path", { d: "M12 8.5v7", transform: "rotate(-45 12 12)" }],
    ],
    nutrition: [
      ["path", { d: "M3.5 11h17a8.5 8.5 0 0 1-17 0Z" }],
      ["path", { d: "M9 7.5c0-1.5 1.5-1.5 1.5-3M13.5 7.5c0-1.5 1.5-1.5 1.5-3" }],
    ],
    askme: [
      ["path", { d: "M5 4.5h14a1.5 1.5 0 0 1 1.5 1.5v9a1.5 1.5 0 0 1-1.5 1.5h-8.5l-4.5 3.5v-3.5H5A1.5 1.5 0 0 1 3.5 15V6A1.5 1.5 0 0 1 5 4.5z" }],
      ["path", { d: "M8 9h8M8 12.5h5" }],
    ],
    system: [
      ["path", { d: "M4 7h9M17 7h3M4 17h3M11 17h9" }],
      ["circle", { cx: 15, cy: 7, r: 2 }],
      ["circle", { cx: 9, cy: 17, r: 2 }],
    ],
    menu: [["path", { d: "M4 7h16M4 12h16M4 17h16" }]],
    chevron: [["path", { d: "M9.5 5.5 16 12l-6.5 6.5" }]],
  }

  // Navigation targets and their category colour and icon.
  const destinations = {
    "/#overview": ["overview", "overview"],
    "/health": ["neutral", "stats"],
    "/#cardiovascular": ["heart", "heart"],
    "/panels": ["labs", "labs"],
    "/#training": ["activity", "activity"],
    "/#sleep": ["sleep", "sleep"],
    "/#body-composition": ["body", "body"],
    "/nutrition": ["neutral", "nutrition"],
    "/records": ["records", "records"],
    "/timeline": ["neutral", "timeline"],
    "/medicines": ["neutral", "medicines"],
    "/research": ["neutral", "research"],
    "/askme": ["neutral", "askme"],
    "/#data-sources": ["neutral", "data"],
    "/profile": ["neutral", "profile"],
    "/system": ["neutral", "system"],
  }

  function icon(name) {
    const parts = icons[name]
    if (!parts) return null
    const svg = document.createElementNS(svgNamespace, "svg")
    svg.setAttribute("class", "health-icon")
    svg.setAttribute("viewBox", "0 0 24 24")
    svg.setAttribute("aria-hidden", "true")
    svg.setAttribute("focusable", "false")
    for (const [tag, attributes] of parts) {
      const part = document.createElementNS(svgNamespace, tag)
      for (const [key, value] of Object.entries(attributes)) part.setAttribute(key, String(value))
      svg.append(part)
    }
    return svg
  }

  function storedChoice() {
    try {
      const saved = localStorage.getItem(storageKey)
      return choices.includes(saved) ? saved : "auto"
    } catch {
      return "auto"
    }
  }

  let choice = storedChoice()

  function updateSwitch() {
    for (const button of document.querySelectorAll(".health-theme-option[data-theme-choice]")) {
      const pressed = String(button.dataset.themeChoice === choice)
      if (button.getAttribute("aria-pressed") !== pressed) button.setAttribute("aria-pressed", pressed)
    }
  }

  // Sets the theme on <html>. Charts drawn on a canvas listen for the event to redraw.
  function apply() {
    const theme = choice === "auto" ? (darkQuery?.matches ? "dark" : "light") : choice
    const previous = root.dataset.theme
    if (previous !== theme) root.dataset.theme = theme
    if (root.dataset.themePreference !== choice) root.dataset.themePreference = choice
    updateSwitch()
    if (previous && previous !== theme) {
      document.dispatchEvent(new CustomEvent("healththemechange", { detail: { theme, choice } }))
    }
  }

  function choose(next) {
    if (!choices.includes(next)) return
    choice = next
    try { localStorage.setItem(storageKey, next) } catch { /* Session only. */ }
    apply()
  }

  apply()
  darkQuery?.addEventListener?.("change", () => { if (choice === "auto") apply() })
  window.addEventListener("storage", (event) => {
    if (event.key !== storageKey) return
    choice = storedChoice()
    apply()
  })

  function decorateNavigation() {
    for (const link of document.querySelectorAll(".health-category-links a")) {
      const destination = destinations[link.getAttribute("href")]
      if (!destination || link.querySelector(".health-nav-icon")) continue
      const chip = document.createElement("span")
      chip.className = "health-nav-icon"
      chip.dataset.category = destination[0]
      chip.setAttribute("aria-hidden", "true")
      chip.append(icon(destination[1]))
      link.prepend(chip)
    }
  }

  // Static chips in the page markup name their icon; the drawing is added here.
  function decorateIcons() {
    for (const chip of document.querySelectorAll(".health-icon-chip[data-icon]")) {
      if (chip.firstElementChild) continue
      const svg = icon(chip.dataset.icon)
      if (svg) chip.append(svg)
    }
  }

  function wireSwitch() {
    for (const group of document.querySelectorAll(".health-theme-switch")) {
      group.addEventListener("click", (event) => {
        const button = event.target.closest(".health-theme-option[data-theme-choice]")
        if (button) choose(button.dataset.themeChoice)
      })
      group.hidden = false
    }
    updateSwitch()
  }

  // On a narrow screen the sidebar becomes a menu bar with a disclosure button. The panel
  // pushes the page down rather than covering it, so focus stays where the owner put it.
  function wireMenu() {
    const sidebar = document.querySelector(".health-sidebar")
    const toggle = sidebar?.querySelector(".health-menu-toggle")
    const panel = toggle && document.getElementById(toggle.getAttribute("aria-controls"))
    if (!panel) return
    if (!toggle.querySelector("svg")) toggle.prepend(icon("menu"))
    const setOpen = (open) => {
      sidebar.dataset.menu = open ? "open" : "closed"
      toggle.setAttribute("aria-expanded", String(open))
    }
    setOpen(false)
    toggle.hidden = false
    toggle.addEventListener("click", () => setOpen(sidebar.dataset.menu !== "open"))
    sidebar.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || sidebar.dataset.menu !== "open" || toggle.offsetParent === null) return
      setOpen(false)
      toggle.focus()
    })
    // A link to another view on the same page closes the menu; the page moves focus to its heading.
    panel.addEventListener("click", (event) => {
      if (event.target.closest(".health-category-links a")) setOpen(false)
    })
  }

  function initialize() {
    decorateNavigation()
    decorateIcons()
    wireSwitch()
    wireMenu()
  }

  window.HealthTheme = Object.freeze({ icon, current: () => root.dataset.theme, choice: () => choice })
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initialize, { once: true })
  else initialize()
})()
