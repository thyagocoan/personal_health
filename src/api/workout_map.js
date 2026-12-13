"use strict"

// Workout route map (TRAINING-09, design sections 4.2-4.4 and ADR-017). A small hand-written
// raster renderer with a fixed view and zoom buttons; no third-party code.
//
// Privacy rules this file enforces:
// - Tile URLs come only from TILE_TEMPLATE and three range-checked integers. Nothing from the
//   payload or the address bar can change the host (L3).
// - The view is a fixed 4 x 2 block of tiles around a whole-tile corner, the same at every screen
//   width; narrow screens scale it down (L1). No ring of extra tiles, no 2x tiles, no prefetch.
// - At most 20 tiles per view and 80 per page view. Each URL is requested once; only an explicit
//   "Try map again" click re-requests a tile that failed, and it counts toward the 80.
// - Tiles load only while every gate holds (M3): the payload has loaded and has a route (the page
//   creates the map only then), tiles are enabled for this view, the page is not prerendering,
//   the page is visible, and the map is at least 25 % in view.
// - referrerPolicy is set before src, so the tile host sees the origin only, never the path (L2).
// - Hide map clears every tile and blocks all later requests for this page view; it is not saved.
;(() => {
  const TILE_TEMPLATE = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
  const TILE_URL = /^https:\/\/tile\.openstreetmap\.org\/\d+\/\d+\/\d+\.png$/
  // Plain <img>, no crossOrigin: the page never reads tile pixels, so CORS mode is not needed.
  // TRAINING-12 saw `Access-Control-Allow-Origin: *` on tile responses; kept null by decision
  // (design section 4.2, W5).
  const TILE_CROSS_ORIGIN = null
  const ATTRIBUTION_TEXT = "© OpenStreetMap contributors"
  const ATTRIBUTION_HREF = "https://www.openstreetmap.org/copyright"
  const TILE_SIZE = 256
  const VIEW_WIDTH = 960
  const VIEW_HEIGHT = 400
  const MIN_ZOOM = 3
  const DEFAULT_MAX_ZOOM = 15
  const MAX_TILES_PER_VIEW = 20
  const MAX_TILES_PER_PAGE = 80
  const TILE_TIMEOUT_MS = 8000
  const RESIZE_DEBOUNCE_MS = 300
  const IN_VIEW_RATIO = 0.25
  const MAX_LATITUDE = 85.05112878
  const svgNamespace = "http://www.w3.org/2000/svg"

  const FAILED_TEXT = "Map images could not be loaded. Showing the route only."
  const CAP_TEXT = "The limit of map images for this page view was reached. Showing the route only."

  function validMaxZoom(value) {
    return Number.isInteger(value) && value >= 12 && value <= 17 ? value : DEFAULT_MAX_ZOOM
  }

  // Route points are [lat, lon, altitude | null, offset_s | null]; anything else is skipped.
  function routePoints(route) {
    const points = []
    for (const point of Array.isArray(route?.points) ? route.points : []) {
      if (!Array.isArray(point)) continue
      const [lat, lon] = point
      if (!Number.isFinite(lat) || !Number.isFinite(lon) || Math.abs(lat) > 90 || lon < -180 || lon >= 180) continue
      points.push({ lat, lon, offset: Number.isFinite(point[3]) ? point[3] : null })
    }
    return points
  }

  function routePauses(route) {
    const pauses = []
    for (const pause of Array.isArray(route?.pauses) ? route.pauses : []) {
      if (Array.isArray(pause) && Number.isFinite(pause[0]) && Number.isFinite(pause[1]) && pause[1] >= pause[0]) {
        pauses.push([pause[0], pause[1]])
      }
    }
    return pauses
  }

  // Web Mercator world pixel at zoom z.
  function project(lat, lon, zoom) {
    const size = TILE_SIZE * 2 ** zoom
    const clamped = Math.max(-MAX_LATITUDE, Math.min(MAX_LATITUDE, lat))
    const sin = Math.sin((clamped * Math.PI) / 180)
    return [((lon + 180) / 360) * size, (0.5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI)) * size]
  }

  // Route bounds padded by 30 % of the span on each side, and at least 750 m.
  function paddedBounds(points) {
    let south = 90, north = -90, west = 180, east = -180
    for (const { lat, lon } of points) {
      south = Math.min(south, lat); north = Math.max(north, lat)
      west = Math.min(west, lon); east = Math.max(east, lon)
    }
    const middle = (south + north) / 2
    const metresPerDegree = 111320
    const padLat = Math.max((north - south) * 0.3, 750 / metresPerDegree)
    const padLon = Math.max((east - west) * 0.3, 750 / (metresPerDegree * Math.max(0.01, Math.cos((middle * Math.PI) / 180))))
    return {
      south: Math.max(-MAX_LATITUDE, south - padLat),
      north: Math.min(MAX_LATITUDE, north + padLat),
      west: Math.max(-180, west - padLon),
      east: Math.min(179.99999, east + padLon),
      middle,
    }
  }

  // The view at one zoom: the centre snapped to the nearest whole-tile corner, and the
  // 960 x 400 viewport around it.
  function viewAt(bounds, zoom) {
    const [left, top] = project(bounds.north, bounds.west, zoom)
    const [right, bottom] = project(bounds.south, bounds.east, zoom)
    const cornerX = Math.round((left + right) / 2 / TILE_SIZE)
    const cornerY = Math.round((top + bottom) / 2 / TILE_SIZE)
    const originX = cornerX * TILE_SIZE - VIEW_WIDTH / 2
    const originY = cornerY * TILE_SIZE - VIEW_HEIGHT / 2
    const fits = left >= originX && right <= originX + VIEW_WIDTH && top >= originY && bottom <= originY + VIEW_HEIGHT
    return { zoom, cornerX, cornerY, originX, originY, fits }
  }

  function fitZoom(bounds, maxZoom) {
    for (let zoom = maxZoom; zoom > MIN_ZOOM; zoom -= 1) {
      if (viewAt(bounds, zoom).fits) return zoom
    }
    return MIN_ZOOM
  }

  // The fixed 4 x 2 block: two columns each side of the corner, one row above and below.
  // x wraps around the world; a row outside the world is skipped, not requested.
  function blockTiles(view, maxZoom) {
    const { zoom, cornerX, cornerY, originX, originY } = view
    if (!Number.isInteger(zoom) || zoom < MIN_ZOOM || zoom > maxZoom) return []
    const count = 2 ** zoom
    const tiles = []
    for (let row = cornerY - 1; row <= cornerY; row += 1) {
      for (let column = cornerX - 2; column <= cornerX + 1; column += 1) {
        const x = ((column % count) + count) % count
        const y = row
        if (!Number.isInteger(x) || !Number.isInteger(y) || x < 0 || x >= count || y < 0 || y >= count) continue
        const url = TILE_TEMPLATE.replace("{z}", String(zoom)).replace("{x}", String(x)).replace("{y}", String(y))
        if (!TILE_URL.test(url)) continue
        tiles.push({ url, left: column * TILE_SIZE - originX, top: row * TILE_SIZE - originY })
      }
    }
    return tiles.length <= MAX_TILES_PER_VIEW ? tiles : []
  }

  function svg(tag, attributes = {}) {
    const node = document.createElementNS(svgNamespace, tag)
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value))
    return node
  }

  function niceScale(metresPerPixel) {
    const steps = [10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000, 200000, 500000, 1000000]
    let chosen = steps[0]
    for (const step of steps) if (step / metresPerPixel <= 150) chosen = step
    return chosen
  }

  function scaleLabel(metres) {
    return metres >= 1000 ? metres / 1000 + " km" : metres + " m"
  }

  function button(text, label) {
    const node = document.createElement("button")
    node.type = "button"
    node.textContent = text
    if (label) node.setAttribute("aria-label", label)
    return node
  }

  // options: { mount, route, maxZoom, tiles: boolean, label }
  function create(options) {
    const points = routePoints(options.route)
    if (!options.mount || points.length === 0) return null
    const pauses = routePauses(options.route)
    const maxZoom = validMaxZoom(options.maxZoom)
    const bounds = paddedBounds(points)
    const fit = fitZoom(bounds, maxZoom)
    const lowestZoom = Math.max(MIN_ZOOM, fit - 2)

    const state = {
      zoom: fit,
      view: null,
      tilesEnabled: options.tiles === true,
      blocked: false,
      inView: false,
      scale: 1,
      requests: 0,
      // url -> { img, status: "loading" | "loaded" | "failed" }
      tiles: new Map(),
      block: [],
      failure: "",
      timer: 0,
    }

    // Structure.
    const root = document.createElement("div")
    root.className = "workout-map"
    const frame = document.createElement("div")
    frame.className = "workout-map-frame"
    const stage = document.createElement("div")
    stage.className = "workout-map-stage"
    stage.setAttribute("role", "img")
    stage.setAttribute("aria-label", options.label || "Route map, start and end marked")
    const plain = document.createElement("div")
    plain.className = "workout-map-plain"
    const layer = document.createElement("div")
    layer.className = "workout-map-tiles"
    layer.hidden = true
    const drawing = svg("svg", { class: "workout-map-route", viewBox: `0 0 ${VIEW_WIDTH} ${VIEW_HEIGHT}`, width: VIEW_WIDTH, height: VIEW_HEIGHT, "aria-hidden": "true", focusable: "false" })
    stage.append(plain, layer, drawing)
    frame.append(stage)
    // The OpenStreetMap link exists only once tiles are enabled for this view (auto, or after
    // Show map); off, unreadable and ask-before-Show-map pages carry no link to the tile host.
    let attribution = null

    function ensureAttribution() {
      if (attribution) return attribution
      attribution = document.createElement("a")
      attribution.className = "workout-map-attribution"
      attribution.href = ATTRIBUTION_HREF
      attribution.rel = "noopener noreferrer"
      attribution.target = "_blank"
      attribution.textContent = ATTRIBUTION_TEXT
      attribution.hidden = true
      frame.append(attribution)
      return attribution
    }

    function hideAttribution() {
      if (attribution) attribution.hidden = true
    }

    const bar = document.createElement("div")
    bar.className = "workout-map-bar"
    const zoomGroup = document.createElement("div")
    zoomGroup.className = "workout-map-zoom"
    zoomGroup.setAttribute("role", "group")
    zoomGroup.setAttribute("aria-label", "Map zoom")
    const zoomOut = button("−", "Zoom out")
    const zoomIn = button("+", "Zoom in")
    zoomGroup.append(zoomOut, zoomIn)
    const scale = document.createElement("span")
    scale.className = "workout-map-scale"
    const scaleBar = document.createElement("span")
    scaleBar.className = "workout-map-scale-bar"
    scaleBar.setAttribute("aria-hidden", "true")
    const scaleText = document.createElement("span")
    scale.append(scaleBar, scaleText)
    const north = document.createElement("span")
    north.className = "workout-map-north"
    north.textContent = "North is up"
    const legend = document.createElement("span")
    legend.className = "workout-map-legend"
    for (const [kind, text] of [["start", "Start"], ["end", points.length > 1 ? "End" : ""]]) {
      if (!text) continue
      const dot = document.createElement("span")
      dot.className = "workout-map-key workout-map-key-" + kind
      dot.setAttribute("aria-hidden", "true")
      legend.append(dot, text)
    }
    bar.append(zoomGroup, scale, legend, north)

    const status = document.createElement("p")
    status.className = "feedback workout-map-status"
    status.setAttribute("role", "status")
    status.tabIndex = -1
    const retry = button("Try map again")
    retry.className = "workout-map-retry"
    retry.hidden = true
    root.append(frame, bar, status, retry)
    options.mount.replaceChildren(root)

    function setStatus(text) {
      if (status.textContent !== text) status.textContent = text
    }

    // Narrow screens: the same 960 x 400 view, scaled down. Only the transform changes.
    function applyScale() {
      const width = root.clientWidth || VIEW_WIDTH
      state.scale = Math.min(1, width / VIEW_WIDTH)
      stage.style.transform = state.scale < 1 ? `scale(${state.scale})` : ""
      frame.style.width = VIEW_WIDTH * state.scale + "px"
      frame.style.height = VIEW_HEIGHT * state.scale + "px"
      // Lines and markers keep their on-screen size when the drawing is scaled down.
      drawing.style.setProperty("--map-k", String(1 / state.scale))
      updateScaleBar()
    }

    function updateScaleBar() {
      if (!state.view) return
      const metresPerPixel = (40075016.686 * Math.cos((bounds.middle * Math.PI) / 180)) / (TILE_SIZE * 2 ** state.view.zoom)
      const metres = niceScale(metresPerPixel)
      scaleBar.style.width = Math.max(8, Math.round((metres / metresPerPixel) * state.scale)) + "px"
      const text = "Scale " + scaleLabel(metres)
      if (scaleText.textContent !== text) scaleText.textContent = text
    }

    function inPause(from, to) {
      return pauses.some(([start, end]) => start < to && end > from)
    }

    function drawRoute() {
      const view = state.view
      const lines = []
      let current = []
      let previous = null
      for (const point of points) {
        const [x, y] = project(point.lat, point.lon, view.zoom)
        const here = [x - view.originX, y - view.originY]
        if (previous && previous.offset !== null && point.offset !== null && inPause(previous.offset, point.offset)) {
          if (current.length) lines.push(current)
          current = []
        }
        current.push(here)
        previous = point
      }
      if (current.length) lines.push(current)
      const parts = []
      for (const line of lines) {
        const d = line.map(([x, y], index) => (index ? "L" : "M") + x.toFixed(1) + " " + y.toFixed(1)).join("")
        parts.push(svg("path", { d, class: "workout-map-halo" }))
      }
      for (const line of lines) {
        const d = line.map(([x, y], index) => (index ? "L" : "M") + x.toFixed(1) + " " + y.toFixed(1)).join("")
        parts.push(svg("path", { d, class: "workout-map-line" }))
      }
      const first = lines[0][0]
      const last = lines[lines.length - 1][lines[lines.length - 1].length - 1]
      if (points.length > 1) {
        parts.push(svg("circle", { cx: last[0].toFixed(1), cy: last[1].toFixed(1), r: 7, class: "workout-map-end" }))
      }
      parts.push(svg("circle", { cx: first[0].toFixed(1), cy: first[1].toFixed(1), r: 7, class: "workout-map-start" }))
      drawing.replaceChildren(...parts)
    }

    function updateZoomButtons() {
      const atLowest = state.zoom <= lowestZoom
      const atHighest = state.zoom >= maxZoom
      const focused = document.activeElement
      zoomOut.disabled = atLowest
      zoomIn.disabled = atHighest
      if (focused === zoomOut && atLowest) zoomIn.focus()
      if (focused === zoomIn && atHighest) zoomOut.focus()
    }

    function layout() {
      state.view = viewAt(bounds, state.zoom)
      drawRoute()
      updateScaleBar()
      updateZoomButtons()
      showTiles()
    }

    function gatesOpen() {
      return state.tilesEnabled
        && !state.blocked
        && document.prerendering !== true
        && document.visibilityState === "visible"
        && state.inView
    }

    function clearTimer() {
      if (state.timer) clearTimeout(state.timer)
      state.timer = 0
    }

    function cancel(entry) {
      entry.status = "failed"
      entry.img.removeAttribute("src")
      entry.img.remove()
    }

    function fail(kind) {
      clearTimer()
      for (const tile of state.block) {
        const entry = state.tiles.get(tile.url)
        if (entry?.status === "loading") cancel(entry)
      }
      state.failure = kind
      layer.hidden = true
      hideAttribution()
      const failed = state.block.filter((tile) => state.tiles.get(tile.url)?.status !== "loaded").length
      setStatus(kind === "cap" ? CAP_TEXT : FAILED_TEXT)
      const canRetry = kind !== "cap" && !state.blocked && failed > 0 && state.requests + failed <= MAX_TILES_PER_PAGE
      if (!canRetry && retry === document.activeElement) status.focus()
      retry.hidden = !canRetry
    }

    function settle() {
      if (state.failure || !state.block.length) return
      const entries = state.block.map((tile) => state.tiles.get(tile.url))
      if (entries.some((entry) => !entry || entry.status === "failed")) fail("error")
      else if (entries.every((entry) => entry.status === "loaded")) clearTimer()
    }

    function request(tile) {
      const img = document.createElement("img")
      img.alt = ""
      img.width = TILE_SIZE
      img.height = TILE_SIZE
      img.decoding = "async"
      img.draggable = false
      // Both policies are set before src, so the first request already carries them (L2).
      img.referrerPolicy = "strict-origin"
      if (TILE_CROSS_ORIGIN) img.crossOrigin = TILE_CROSS_ORIGIN
      const entry = { img, status: "loading" }
      img.addEventListener("load", () => {
        if (entry.status !== "loading") return
        entry.status = "loaded"
        if (state.block.some((item) => item.url === tile.url)) settle()
      })
      img.addEventListener("error", () => {
        if (entry.status !== "loading") return
        cancel(entry)
        if (state.block.some((item) => item.url === tile.url)) settle()
      })
      state.tiles.set(tile.url, entry)
      state.requests += 1
      img.src = tile.url
      return entry
    }

    // Shows the block for the current view, requesting only tiles never requested before.
    // Checked again immediately before every batch of requests.
    function showTiles() {
      clearTimer()
      layer.replaceChildren()
      state.block = []
      if (!state.tilesEnabled || state.blocked) {
        layer.hidden = true
        hideAttribution()
        return
      }
      if (!gatesOpen()) {
        layer.hidden = true
        return
      }
      const block = blockTiles(state.view, maxZoom)
      state.block = block
      state.failure = ""
      retry.hidden = true
      setStatus("")
      const missing = block.filter((tile) => !state.tiles.has(tile.url))
      if (block.some((tile) => state.tiles.get(tile.url)?.status === "failed")) {
        fail("error")
        return
      }
      if (missing.length && navigator.onLine === false) {
        fail("error")
        return
      }
      if (state.requests + missing.length > MAX_TILES_PER_PAGE) {
        fail("cap")
        return
      }
      for (const tile of block) {
        const entry = state.tiles.get(tile.url) ?? request(tile)
        entry.img.style.left = tile.left + "px"
        entry.img.style.top = tile.top + "px"
        layer.append(entry.img)
      }
      layer.hidden = false
      ensureAttribution().hidden = false
      if (block.some((tile) => state.tiles.get(tile.url).status === "loading")) {
        state.timer = setTimeout(() => {
          state.timer = 0
          if (block.some((tile) => state.tiles.get(tile.url)?.status === "loading")) fail("timeout")
        }, TILE_TIMEOUT_MS)
      }
      settle()
    }

    // Called whenever a gate may have opened. Does nothing once the current block is shown.
    function attempt() {
      if (!state.tilesEnabled || state.blocked || state.failure || state.block.length) return
      if (gatesOpen()) showTiles()
    }

    zoomIn.addEventListener("click", () => {
      if (state.zoom >= maxZoom) return
      state.zoom += 1
      layout()
    })
    zoomOut.addEventListener("click", () => {
      if (state.zoom <= lowestZoom) return
      state.zoom -= 1
      layout()
    })
    retry.addEventListener("click", () => {
      if (state.blocked) return
      // The owner asked for these tiles again: failed ones may be requested once more, and
      // every new request counts toward the page cap.
      const failed = state.block.filter((tile) => state.tiles.get(tile.url)?.status === "failed")
      if (state.requests + failed.length > MAX_TILES_PER_PAGE) {
        fail("cap")
        return
      }
      for (const tile of failed) state.tiles.delete(tile.url)
      state.failure = ""
      state.block = []
      retry.hidden = true
      status.focus()
      setStatus("Trying the map images again.")
      showTiles()
    })

    // Gates 4-6: prerendering, visibility and the share of the map in view.
    document.addEventListener("visibilitychange", attempt)
    document.addEventListener("prerenderingchange", attempt)
    if (typeof IntersectionObserver === "function") {
      const observer = new IntersectionObserver((entries) => {
        for (const entry of entries) state.inView = entry.isIntersecting && entry.intersectionRatio >= IN_VIEW_RATIO - 0.001
        attempt()
      }, { threshold: [0, IN_VIEW_RATIO, 0.5, 1] })
      observer.observe(frame)
    }

    let resizeTimer = 0
    const onResize = () => {
      clearTimeout(resizeTimer)
      resizeTimer = setTimeout(applyScale, RESIZE_DEBOUNCE_MS)
    }
    if (typeof ResizeObserver === "function") new ResizeObserver(onResize).observe(root)
    else window.addEventListener("resize", onResize)

    if (state.tilesEnabled) ensureAttribution()
    applyScale()
    layout()

    return Object.freeze({
      // "Show map" in ask mode, for this page view only.
      enableTiles() {
        if (state.blocked || state.tilesEnabled) return
        state.tilesEnabled = true
        ensureAttribution()
        showTiles()
      },
      // "Hide map": clears every tile and blocks further requests for this page view.
      hide() {
        state.blocked = true
        state.tilesEnabled = false
        clearTimer()
        for (const entry of state.tiles.values()) {
          if (entry.status === "loading") entry.status = "failed"
          entry.img.removeAttribute("src")
          entry.img.remove()
        }
        layer.replaceChildren()
        layer.hidden = true
        // No tile can load again on this page view, so the link to the tile host goes too.
        attribution?.remove()
        attribution = null
        state.block = []
        if (retry === document.activeElement) status.focus()
        retry.remove()
        setStatus("")
      },
      requests: () => state.requests,
    })
  }

  window.HealthWorkoutMap = Object.freeze({ create, TILE_TEMPLATE, routePoints })
})()
