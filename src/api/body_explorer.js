"use strict";

// Proportions are fixed to a reference figure, independent of personal readings.
(() => {
  const radians = Math.PI / 180
  const restingAngle = -19 * radians
  const elevation = 9 * radians
  const floorHeight = -3.76
  const regions = {
    head: { id: 1, point: [.29, 3.38, .49] },
    chest: { id: 2, point: [-.36, 1.82, .58] },
    torso: { id: 3, point: [.32, .39, .51] },
    legs: { id: 4, point: [-.51, -1.94, .34] },
  }
  const coverageState = { recorded: 1, partial: 2, missing: 3 }
  const coverageTint = ["#9ae3d6", "#a8f4d2", "#d0c4ff", "#97adba"]

  // Each section is y, centre x, radius x, radius z, centre z.
  const torso = [
    [2.80, 0, .27, .28, 0],
    [2.61, 0, .35, .31, 0],
    [2.43, 0, .65, .37, -.01],
    [2.25, 0, .95, .43, -.02],
    [2.03, 0, .99, .50, 0],
    [1.72, 0, .90, .53, .015],
    [1.36, 0, .79, .43, -.015],
    [.97, 0, .70, .37, -.02],
    [.59, 0, .70, .39, -.01],
    [.26, 0, .81, .44, -.015],
    [-.03, 0, .84, .47, -.025],
    [-.29, 0, .71, .40, -.025],
    [-.43, 0, .47, .29, -.01],
    [-.51, 0, .14, .12, .015],
    [-.53, 0, .001, .001, .015],
  ]

  const head = [
    [3.95, 0, .001, .001, .015],
    [3.91, 0, .20, .21, .015],
    [3.79, 0, .35, .33, .012],
    [3.60, 0, .416, .384, .023],
    [3.37, 0, .430, .386, .029],
    [3.18, 0, .378, .348, .054],
    [2.99, 0, .278, .277, .095],
    [2.89, 0, .170, .233, .095],
    [2.85, 0, .13, .18, .035],
    [2.80, 0, .20, .235, 0],
    [2.63, 0, .265, .27, -.025],
    [2.52, 0, .30, .285, -.03],
    [2.43, 0, .001, .001, -.03],
  ]

  const arm = [
    [2.35, .83, .005, .005, -.02],
    [2.27, .91, .23, .27, -.025],
    [2.06, 1.015, .30, .317, -.025],
    [1.80, 1.085, .275, .283, -.022],
    [1.51, 1.165, .225, .238, -.02],
    [1.20, 1.244, .18, .18, -.024],
    [.98, 1.30, .173, .171, -.022],
    [.80, 1.362, .195, .188, .012],
    [.54, 1.43, .170, .161, .040],
    [.28, 1.49, .125, .12, .06],
    [.12, 1.53, .106, .107, .073],
    [-.06, 1.574, .126, .105, .089],
    [-.22, 1.61, .113, .086, .119],
    [-.34, 1.637, .075, .054, .145],
    [-.39, 1.64, .002, .002, .153],
  ]

  const thumb = [
    [.065, 1.515, .025, .035, .12],
    [.022, 1.477, .044, .052, .151],
    [-.105, 1.465, .046, .054, .177],
    [-.189, 1.493, .029, .031, .179],
    [-.218, 1.505, .002, .002, .169],
  ]

  const leg = [
    [.25, .425, .10, .17, -.01],
    [.10, .431, .346, .377, -.003],
    [-.17, .452, .386, .433, .006],
    [-.53, .481, .364, .395, .037],
    [-.88, .510, .322, .345, .045],
    [-1.27, .544, .271, .295, .061],
    [-1.66, .578, .225, .237, .079],
    [-1.835, .605, .202, .203, .098],
    [-1.99, .622, .202, .226, .06],
    [-2.23, .643, .229, .252, -.015],
    [-2.50, .666, .216, .216, -.021],
    [-2.83, .692, .171, .159, -.014],
    [-3.13, .722, .132, .137, .013],
    [-3.30, .731, .126, .144, .026],
    [-3.45, .742, .162, .261, .133],
    [-3.62, .764, .218, .388, .259],
    [-3.715, .77, .206, .389, .263],
    [-3.744, .77, .172, .348, .259],
    [-3.75, .77, .002, .002, .258],
  ]

  function interpolated(before, from, to, after, fraction) {
    return from.map((value, index) => {
      const slopeFrom = (to[index] - before[index]) / 2
      const slopeTo = (after[index] - value) / 2
      const squared = fraction * fraction
      const cubed = squared * fraction
      return (
        (2 * cubed - 3 * squared + 1) * value
        + (cubed - 2 * squared + fraction) * slopeFrom
        + (-2 * cubed + 3 * squared) * to[index]
        + (cubed - squared) * slopeTo
      )
    })
  }

  function appendLoft(mesh, sections, sides, subdivisions, mirror = 1, sculptHead = false) {
    const rings = []
    for (let section = 0; section < sections.length - 1; section += 1) {
      for (let step = 0; step < subdivisions; step += 1) {
        rings.push(interpolated(
          sections[Math.max(0, section - 1)],
          sections[section],
          sections[section + 1],
          sections[Math.min(sections.length - 1, section + 2)],
          step / subdivisions,
        ))
      }
    }
    rings.push(sections.at(-1))

    const vertices = rings.map(([height, centerX, radiusX, radiusZ, centerZ]) => {
      return Array.from({ length: sides }, (_, side) => {
        const angle = side * 2 * Math.PI / sides
        const towardFront = Math.sin(angle)
        const bridge = sculptHead && towardFront > 0
          ? .092 * Math.exp(-((height - 3.325) ** 2) / .012) * towardFront ** 36
          : 0
        return [
          mirror * centerX + Math.max(radiusX, .001) * Math.cos(angle),
          height,
          centerZ + Math.max(radiusZ, .001) * towardFront + bridge,
        ]
      })
    })

    const offset = mesh.points.length
    vertices.forEach((ring, index) => {
      ring.forEach((point, sector) => {
        const left = ring[(sector + sides - 1) % sides]
        const right = ring[(sector + 1) % sides]
        const above = vertices[Math.max(index - 1, 0)][sector]
        const below = vertices[Math.min(index + 1, vertices.length - 1)][sector]
        const ux = right[0] - left[0]
        const uz = right[2] - left[2]
        const [vx, vy, vz] = below.map((coordinate, dimension) => coordinate - above[dimension])
        const normal = [-uz * vy, uz * vx - ux * vz, ux * vy]
        const length = Math.hypot(...normal) || 1
        mesh.points.push(point)
        mesh.normals.push(normal.map((component) => component / length))
        if (index < vertices.length - 1) {
          const start = offset + index * sides
          const next = (sector + 1) % sides
          mesh.indices.push(
            start + sector, start + next, start + sides + sector,
            start + next, start + sides + next, start + sides + sector,
          )
        }
      })
    })
  }

  function makeMesh(sides, subdivisions) {
    const mesh = { points: [], normals: [], indices: [] }
    appendLoft(mesh, torso, sides, subdivisions)
    appendLoft(mesh, head, sides, subdivisions, 1, true)
    for (const side of [-1, 1]) {
      appendLoft(mesh, arm, sides, subdivisions, side)
      appendLoft(mesh, thumb, sides, subdivisions, side)
      appendLoft(mesh, leg, sides, subdivisions, side)
    }
    return mesh
  }

  function camera(canvas, angle) {
    const width = canvas.width
    const height = canvas.height
    const frameHeight = Math.max(8.65, 4.15 * height / width)
    return {
      spin: [Math.cos(angle), Math.sin(angle)],
      tilt: [Math.cos(elevation), Math.sin(elevation)],
      scale: [2 * height / (frameHeight * width), 2 / frameHeight],
      center: -.055,
    }
  }

  function cameraPoint(point, view) {
    const [x, y, z] = point
    const [cosSpin, sinSpin] = view.spin
    const [cosTilt, sinTilt] = view.tilt
    const cameraX = x * cosSpin + z * sinSpin
    const spunZ = z * cosSpin - x * sinSpin
    return [cameraX, y * cosTilt - spunZ * sinTilt, y * sinTilt + spunZ * cosTilt]
  }

  function projected(point, view) {
    const [x, y, z] = cameraPoint(point, view)
    return [
      (x * view.scale[0] + 1) / 2,
      (1 - (y + view.center) * view.scale[1]) / 2,
      z,
    ]
  }

  const cameraShader = `
    uniform vec2 uSpin;
    uniform vec2 uTilt;
    uniform vec2 uScale;
    uniform float uCenter;
    vec3 cameraPoint(vec3 point) {
      float x = point.x * uSpin.x + point.z * uSpin.y;
      float z = point.z * uSpin.x - point.x * uSpin.y;
      return vec3(x, point.y * uTilt.x - z * uTilt.y, point.y * uTilt.y + z * uTilt.x);
    }
    vec4 projectPoint(vec3 point) {
      vec3 camera = cameraPoint(point);
      return vec4(vec2(camera.x, camera.y + uCenter) * uScale, -camera.z * .12, 1.);
    }`

  const meshVertex = `
    attribute vec3 aPosition;
    attribute vec3 aNormal;
    attribute float aRegion;
    uniform float uPixel;
    uniform mediump float uRegion;
    varying mediump vec3 vPosition;
    varying mediump vec3 vNormal;
    varying mediump float vRegion;
    ${cameraShader}
    void main() {
      vPosition = aPosition;
      vNormal = cameraPoint(aNormal);
      vRegion = aRegion;
      gl_Position = projectPoint(aPosition);
      gl_PointSize = uPixel * (abs(uRegion - aRegion) < .25 ? 18. : 13.);
    }`

  const meshFragment = `
    precision mediump float;
    varying mediump vec3 vPosition;
    varying mediump vec3 vNormal;
    uniform mediump float uRegion;
    void main() {
      vec3 normal = normalize(vNormal);
      float key = max(dot(normal, normalize(vec3(-.42, .56, .76))), 0.);
      float accent = max(dot(normal, normalize(vec3(.72, .28, -.55))), 0.);
      float opposite = max(dot(normal, normalize(vec3(.74, -.33, .16))), 0.);
      float rim = pow(1. - max(normal.z, 0.), 2.35);
      float specular = pow(max(dot(normal, normalize(vec3(-.31, .42, 1.4))), 0.), 38.);
      float band = 0.;
      if (uRegion > .5 && uRegion < 1.5) band = smoothstep(2.52, 3.05, vPosition.y);
      if (uRegion > 1.5 && uRegion < 2.5) band = smoothstep(1.16, 1.58, vPosition.y) * (1. - smoothstep(2.41, 2.7, vPosition.y));
      if (uRegion > 2.5 && uRegion < 3.5) band = smoothstep(-.43, -.02, vPosition.y) * (1. - smoothstep(1.18, 1.55, vPosition.y));
      if (uRegion > 3.5) band = (1. - smoothstep(-.77, -.4, vPosition.y));
      vec3 body = mix(vec3(.235, .43, .44), vec3(.17, .61, .48), .7 * band);
      vec3 color = body * (.59 + key * .77)
        + vec3(.022, .08, .073) * opposite
        + vec3(.08, .22, .16) * accent
        + vec3(.095, .18, .17) * rim
        + vec3(.44, .57, .54) * specular;
      float contour = smoothstep(.985, 1., cos(vPosition.y * 21.));
      color += vec3(.055, .14, .096) * contour * (.16 + band * .64) * (1. - rim * .4);
      gl_FragColor = vec4(color, 1.);
    }`

  const floorFragment = `
    precision mediump float;
    varying mediump vec3 vPosition;
    void main() {
      float distance = length(vPosition.xz);
      float rings = 1. - smoothstep(.006, .038, abs(fract(distance * 2.1 + .5) - .5));
      float halo = (1. - smoothstep(1.6, 3.6, distance)) * rings * .30;
      vec2 gridPoint = abs(fract(vPosition.xz * 2.1 + .5) - .5);
      float grid = (1. - smoothstep(.0, .025, min(gridPoint.x, gridPoint.y))) * .074;
      grid *= 1. - smoothstep(1.2, 4.4, distance);
      float shadow = exp(-4. * (vPosition.x * vPosition.x * .85 + vPosition.z * vPosition.z));
      gl_FragColor = vec4(mix(vec3(.17, .57, .48), vec3(.0, .04, .04), shadow), max(halo + grid, shadow * .25));
    }`

  const markerFragment = `
    precision mediump float;
    uniform mediump float uRegion;
    uniform vec4 uCoverage;
    varying mediump float vRegion;
    void main() {
      float radius = length(gl_PointCoord - .5) * 2.;
      float marked = 1. - step(.25, abs(uRegion - vRegion));
      float edge = (1. - smoothstep(.78, .92, radius)) * smoothstep(.53, .66, radius);
      float core = 1. - smoothstep(.25, .42, radius);
      float coverage = vRegion < 1.5 ? uCoverage.x : vRegion < 2.5 ? uCoverage.y : vRegion < 3.5 ? uCoverage.z : uCoverage.w;
      vec3 color = vec3(.58, .9, .84);
      if (coverage == 1.) color = vec3(.65, .96, .82);
      if (coverage == 2.) color = vec3(.82, .76, 1.);
      if (coverage == 3.) color = vec3(.59, .68, .73);
      color = mix(color, vec3(.92, 1., .99), marked * .35);
      gl_FragColor = vec4(color, (core + edge * (.55 + .28 * marked)) * (1. - smoothstep(.94, 1., radius)));
    }`

  function shader(gl, type, source) {
    const compiled = gl.createShader(type)
    gl.shaderSource(compiled, source)
    gl.compileShader(compiled)
    if (gl.getShaderParameter(compiled, gl.COMPILE_STATUS)) return compiled
    gl.deleteShader(compiled)
    throw new Error("Body shader is unavailable")
  }

  function program(gl, fragmentSource) {
    const vertex = shader(gl, gl.VERTEX_SHADER, meshVertex)
    let fragment
    let linked
    try {
      fragment = shader(gl, gl.FRAGMENT_SHADER, fragmentSource)
      linked = gl.createProgram()
      gl.attachShader(linked, vertex)
      gl.attachShader(linked, fragment)
      gl.linkProgram(linked)
      if (!gl.getProgramParameter(linked, gl.LINK_STATUS)) throw new Error("Body renderer is unavailable")
      return {
        handle: linked,
        attributes: Object.fromEntries(["aPosition", "aNormal", "aRegion"].map(
          (name) => [name, gl.getAttribLocation(linked, name)],
        )),
        uniforms: Object.fromEntries(["uSpin", "uTilt", "uScale", "uCenter", "uRegion", "uPixel", "uCoverage"].map(
          (name) => [name, gl.getUniformLocation(linked, name)],
        )),
      }
    } catch (error) {
      if (linked) gl.deleteProgram(linked)
      throw error
    } finally {
      gl.deleteShader(vertex)
      if (fragment) gl.deleteShader(fragment)
    }
  }

  function makeWebglRenderer(gl) {
    const buffers = []
    const programs = []

    function retainProgram(fragmentSource) {
      const linked = program(gl, fragmentSource)
      programs.push(linked.handle)
      return linked
    }

    function retainBuffer(type, data) {
      const buffer = gl.createBuffer()
      gl.bindBuffer(type, buffer)
      gl.bufferData(type, data, gl.STATIC_DRAW)
      buffers.push(buffer)
      return buffer
    }

    function drawShape(programInfo, positions, view, selected, extraAttributes = {}) {
      gl.useProgram(programInfo.handle)
      const { attributes, uniforms } = programInfo
      gl.uniform2fv(uniforms.uSpin, view.spin)
      gl.uniform2fv(uniforms.uTilt, view.tilt)
      gl.uniform2fv(uniforms.uScale, view.scale)
      gl.uniform1f(uniforms.uCenter, view.center)
      gl.uniform1f(uniforms.uRegion, selected)
      gl.uniform1f(uniforms.uPixel, Math.min(window.devicePixelRatio || 1, 2))
      for (const [name, location] of Object.entries(attributes)) {
        if (location < 0) continue
        const buffer = name === "aPosition" ? positions : extraAttributes[name]
        if (buffer) {
          gl.bindBuffer(gl.ARRAY_BUFFER, buffer)
          gl.enableVertexAttribArray(location)
          gl.vertexAttribPointer(location, name === "aRegion" ? 1 : 3, gl.FLOAT, false, 0, 0)
        } else {
          gl.disableVertexAttribArray(location)
          gl.vertexAttrib4f(location, 0, 0, 0, 1)
        }
      }
    }

    function destroy() {
      buffers.forEach((buffer) => gl.deleteBuffer(buffer))
      programs.forEach((linked) => gl.deleteProgram(linked))
    }

    try {
      const mesh = makeMesh(40, 4)
      const bodyProgram = retainProgram(meshFragment)
      const floorProgram = retainProgram(floorFragment)
      const markerProgram = retainProgram(markerFragment)
      const bodyPoints = retainBuffer(gl.ARRAY_BUFFER, new Float32Array(mesh.points.flat()))
      const normals = retainBuffer(gl.ARRAY_BUFFER, new Float32Array(mesh.normals.flat()))
      const indices = retainBuffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(mesh.indices))
      const floor = retainBuffer(gl.ARRAY_BUFFER, new Float32Array([
        -4.8, floorHeight, -4.8, -4.8, floorHeight, 4.8, 4.8, floorHeight, -4.8,
        4.8, floorHeight, -4.8, -4.8, floorHeight, 4.8, 4.8, floorHeight, 4.8,
      ]))
      const indicators = Object.values(regions)
      const markerPoints = retainBuffer(gl.ARRAY_BUFFER, new Float32Array(
        indicators.flatMap(({ point }) => point),
      ))
      const markerRegions = retainBuffer(gl.ARRAY_BUFFER, new Float32Array(
        indicators.map(({ id }) => id),
      ))

      return {
        name: "webgl",
        draw(view, selected, width, height, coverage) {
          gl.viewport(0, 0, width, height)
          gl.clearColor(0, 0, 0, 0)
          gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT)
          gl.enable(gl.DEPTH_TEST)
          gl.enable(gl.BLEND)
          gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA)
          gl.depthMask(false)
          drawShape(floorProgram, floor, view, selected)
          gl.drawArrays(gl.TRIANGLES, 0, 6)
          gl.depthMask(true)
          gl.disable(gl.BLEND)
          gl.enable(gl.CULL_FACE)
          drawShape(bodyProgram, bodyPoints, view, selected, { aNormal: normals })
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, indices)
          gl.drawElements(gl.TRIANGLES, mesh.indices.length, gl.UNSIGNED_SHORT, 0)
          gl.disable(gl.CULL_FACE)
          gl.enable(gl.BLEND)
          drawShape(markerProgram, markerPoints, view, selected, { aRegion: markerRegions })
          gl.uniform4fv(markerProgram.uniforms.uCoverage, coverage)
          gl.drawArrays(gl.POINTS, 0, indicators.length)
        },
      }
    } catch (error) {
      destroy()
      throw error
    }
  }

  function makeCanvasRenderer(context) {
    // Use the same geometry with fewer triangles for software rendering.
    const mesh = makeMesh(16, 1)
    const faces = []
    for (let index = 0; index < mesh.indices.length; index += 3) {
      const indices = mesh.indices.slice(index, index + 3)
      faces.push({
        indices,
        height: indices.reduce((total, vertex) => total + mesh.points[vertex][1], 0) / 3,
        normals: indices.map((vertex) => mesh.normals[vertex]),
      })
    }

    return {
      name: "canvas",
      draw(view, selected, width, height, coverage) {
        context.clearRect(0, 0, width, height)
        const pointToPixels = (point) => {
          const [x, y, z] = projected(point, view)
          return [x * width, y * height, z]
        }
        const [centerX, centerY] = pointToPixels([0, floorHeight, 0])
        for (const radius of [.46, .75, 1.03, 1.30]) {
          context.beginPath()
          context.ellipse(centerX, centerY, height * radius * .112, height * radius * .018, 0, 0, 2 * Math.PI)
          context.strokeStyle = "rgba(65, 158, 139, .38)"
          context.lineWidth = 1
          context.stroke()
        }

        const points = mesh.points.map(pointToPixels)
        const visible = []
        for (const face of faces) {
          const [a, b, c] = face.indices.map((index) => points[index])
          if ((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) >= 0) continue
          visible.push({ face, a, b, c, depth: a[2] + b[2] + c[2] })
        }
        visible.sort((first, second) => first.depth - second.depth)

        for (const { face, a, b, c } of visible) {
          const light = face.normals.reduce((total, normal) => {
            const [x, y, z] = cameraPoint(normal, view)
            return total + Math.max(0, -.46 * x + .48 * y + .74 * z)
          }, 0) / 3
          const id = face.height > 2.57 ? 1 : face.height > 1.33 ? 2 : face.height > -.45 ? 3 : 4
          const active = id === selected
          const color = `rgb(${Math.round((active ? 54 : 69) + 75 * light)}, ${Math.round((active ? 119 : 113) + 91 * light)}, ${Math.round((active ? 98 : 112) + 76 * light)})`
          context.beginPath()
          context.moveTo(a[0], a[1])
          context.lineTo(b[0], b[1])
          context.lineTo(c[0], c[1])
          context.closePath()
          context.fillStyle = context.strokeStyle = color
          context.lineWidth = .65
          context.stroke()
          context.fill()
        }

        for (const region of Object.values(regions)) {
          const [x, y, depth] = pointToPixels(region.point)
          if (depth < .24) continue
          const radius = region.id === selected ? 5 : 3
          context.beginPath()
          context.arc(x, y, radius, 0, 2 * Math.PI)
          context.fillStyle = coverageTint[coverage[region.id - 1]]
          context.fill()
        }
      },
    }
  }

  // How long a lost WebGL context may take to come back before the 2D renderer takes over.
  const contextRestoreWait = 4000

  window.createBodyExplorer = function createBodyExplorer(initialCanvas) {
    let canvas = initialCanvas
    let angle = restingAngle
    let selected = 0
    let frame = 0
    let pointers
    let anchors = {}
    let coverage = [0, 0, 0, 0]
    let renderer
    let webgl
    let listeners
    let restoreTimer = 0
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(requestDraw) : null

    function publish() {
      const renderedIn = renderer?.name ?? "unavailable"
      canvas.dataset.renderer = renderedIn
      canvas.dispatchEvent(new CustomEvent("bodyexplorer:render", {
        bubbles: true,
        detail: { anchors, renderedIn },
      }))
    }

    function draw() {
      frame = 0
      const scale = Math.min(window.devicePixelRatio || 1, 2)
      const width = Math.round(canvas.clientWidth * scale)
      const height = Math.round(canvas.clientHeight * scale)
      if (!width || !height) return
      if (canvas.width !== width) canvas.width = width
      if (canvas.height !== height) canvas.height = height
      const view = camera(canvas, angle)
      renderer?.draw(view, selected, width, height, coverage)
      anchors = Object.fromEntries(Object.entries(regions).map(([id, { point }]) => {
        const [x, y] = projected(point, view)
        return [id, { x: x * 100, y: y * 100 }]
      }))
      publish()
    }

    function requestDraw() {
      if (!frame) frame = window.requestAnimationFrame(draw)
    }

    function rotate(deltaDegrees) {
      if (Number.isFinite(deltaDegrees)) {
        angle = (angle + deltaDegrees * radians) % (2 * Math.PI)
        requestDraw()
      }
    }

    function reset() {
      angle = restingAngle
      requestDraw()
    }

    function stopDragging(event) {
      if (pointers?.id === event.pointerId) pointers = undefined
    }

    function canvasRenderer() {
      try {
        const context = canvas.getContext("2d")
        return context ? makeCanvasRenderer(context) : undefined
      } catch {
        // Measurements remain available in the dashboard when rendering is disabled.
        return undefined
      }
    }

    // A canvas that has handed out a WebGL context can never give a 2D one, so the software
    // renderer needs a fresh element in its place.
    function fallBackToCanvas() {
      window.clearTimeout(restoreTimer)
      const replacement = canvas.cloneNode(false)
      canvas.replaceWith(replacement)
      canvas = replacement
      webgl = undefined
      attach()
      renderer = canvasRenderer()
      if (!renderer) publish()
      requestDraw()
    }

    // Browsers may hold a lost context back while the page is in the background, so the wait
    // only runs out on a visible page.
    function awaitRestore() {
      window.clearTimeout(restoreTimer)
      restoreTimer = window.setTimeout(() => {
        if (document.hidden) awaitRestore()
        else fallBackToCanvas()
      }, contextRestoreWait)
    }

    // Listeners and the resize observer follow the canvas when it is replaced.
    function attach() {
      listeners?.abort()
      listeners = new AbortController()
      const options = { signal: listeners.signal }
      pointers = undefined

      canvas.addEventListener("pointerdown", (event) => {
        if (!renderer || !event.isPrimary || event.button !== 0) return
        pointers = { id: event.pointerId, x: event.clientX, y: event.clientY, dragging: false }
      }, options)

      canvas.addEventListener("pointermove", (event) => {
        if (pointers?.id !== event.pointerId) return
        const dx = event.clientX - pointers.x
        const dy = event.clientY - pointers.y
        if (!pointers.dragging) {
          if (Math.abs(dx) < 7 || Math.abs(dx) < Math.abs(dy)) return
          pointers.dragging = true
          canvas.setPointerCapture(event.pointerId)
        }
        rotate(dx * .67)
        pointers.x = event.clientX
        pointers.y = event.clientY
      }, options)

      for (const event of ["pointerup", "pointercancel", "lostpointercapture"]) {
        canvas.addEventListener(event, stopDragging, options)
      }
      canvas.addEventListener("pointerleave", (event) => {
        if (pointers?.id === event.pointerId && !pointers.dragging) stopDragging(event)
      }, options)

      canvas.addEventListener("webglcontextlost", (event) => {
        event.preventDefault()
        renderer = undefined
        publish()
        awaitRestore()
      }, options)

      canvas.addEventListener("webglcontextrestored", () => {
        window.clearTimeout(restoreTimer)
        try {
          renderer = makeWebglRenderer(webgl)
          requestDraw()
        } catch {
          fallBackToCanvas()
        }
      }, options)

      if (observer) {
        observer.disconnect()
        observer.observe(canvas)
      } else {
        window.addEventListener("resize", requestDraw, options)
      }
    }

    try {
      webgl = canvas.getContext("webgl", { alpha: true, antialias: true, depth: true })
    } catch {
      // Some browser policies disable all hardware graphics contexts.
    }
    attach()
    if (webgl) {
      try {
        renderer = makeWebglRenderer(webgl)
      } catch {
        // The context was granted but a shader did not compile or link.
        fallBackToCanvas()
      }
    } else {
      renderer = canvasRenderer()
    }

    if (!renderer) publish()
    requestDraw()
    return {
      setRegion(region) {
        selected = regions[region]?.id ?? 0
        requestDraw()
      },
      setCoverage(statuses) {
        coverage = Object.keys(regions).map((region) => {
          const state = statuses?.[region]
          return Object.hasOwn(coverageState, state) ? coverageState[state] : 0
        })
        requestDraw()
      },
      rotate,
      reset,
    }
  }
})()
