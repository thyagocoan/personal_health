const apiOrigin = new URL(process.env.PHI_API_URL ?? "http://api:8000")

if (
  !["http:", "https:"].includes(apiOrigin.protocol) ||
  apiOrigin.username ||
  apiOrigin.password ||
  apiOrigin.pathname !== "/" ||
  apiOrigin.search ||
  apiOrigin.hash
) {
  throw new Error("PHI_API_URL must be an HTTP origin")
}

/** @type {import('next').NextConfig} */
const config = {
  poweredByHeader: false,
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "Referrer-Policy", value: "no-referrer" },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
        ],
      },
    ]
  },
  async rewrites() {
    const paths = [
      "/v1/auth/check",
      "/v1/sessions/:id",
      "/v1/sessions/:id/frames",
      "/v1/sessions/:id/export",
      "/v1/wearable-imports/:id",
      "/v1/wearables/timeline",
      "/v1/nutrition/catalog",
      "/v1/nutrition/diary",
      "/v1/nutrition/drafts",
      "/v1/nutrition/confirm",
      "/v1/labs/preview",
      "/v1/labs/trends",
      "/v1/labs/example/:format",
      "/v1/labs/document-trends",
      "/v1/records/:family",
      "/v1/records/:family/:id",
      "/v1/workspace/dashboard",
      "/v1/imaging/example",
      "/v1/imaging/:id/preview",
      "/v1/imaging/:id/export",
      "/v1/clinical/fhir",
      "/v1/clinical/export-options",
      "/v1/nutrition/meal-plan",
    ]
    return paths.map((path) => ({ source: path, destination: `${apiOrigin.origin}${path}` }))
  },
}

export default config
