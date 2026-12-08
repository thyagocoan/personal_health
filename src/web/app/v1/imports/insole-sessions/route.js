const MAX_BYTES = 8 * 1024 * 1024;
const origin = process.env.PHI_API_URL ?? "http://api:8000";
const noStore = { "Cache-Control": "no-store" };

function problem(status, code) {
  return Response.json({ error: { code } }, { status, headers: noStore });
}

export async function POST(request) {
  const bearer = request.headers.get("authorization");
  if (!bearer) return problem(401, "unauthorized");

  try {
    const auth = await fetch(new URL("/v1/auth/check", origin), {
      headers: { Authorization: bearer },
      signal: AbortSignal.timeout(10_000),
    });
    if (auth.status === 401) return problem(401, "unauthorized");
    if (auth.status !== 204) return problem(502, "internal_error");

    const declared = request.headers.get("content-length");
    if (declared && /^\d+$/.test(declared) && Number(declared) > MAX_BYTES) {
      return problem(413, "upload_too_large");
    }
    const chunks = [];
    let size = 0;
    if (request.body) {
      for await (const chunk of request.body) {
        size += chunk.byteLength;
        if (size > MAX_BYTES) return problem(413, "upload_too_large");
        chunks.push(chunk);
      }
    }
    const headers = { Authorization: bearer, "Content-Type": "application/json" };
    const browserOrigin = request.headers.get("origin");
    if (browserOrigin !== null) headers.Origin = browserOrigin;
    const upstream = await fetch(new URL("/v1/imports/insole-sessions", origin), {
      method: "POST",
      body: Buffer.concat(chunks, size),
      headers,
      signal: AbortSignal.timeout(25_000),
    });
    return new Response(upstream.body, {
      status: upstream.status,
      headers: { ...noStore, "Content-Type": "application/json" },
    });
  } catch {
    return problem(502, "internal_error");
  }
}
