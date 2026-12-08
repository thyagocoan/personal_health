import { proxyUpload } from "../_upload-proxy";
import { wearableFormats } from "../../../wearable-formats";

export async function POST(request) {
  const values = new URL(request.url).searchParams.getAll("format");
  const [format] = values;
  if (values.length !== 1 || !Object.hasOwn(wearableFormats, format)) {
    return Response.json(
      { error: { code: "invalid_request" } },
      { status: 422, headers: { "Cache-Control": "no-store" } },
    );
  }
  return proxyUpload(request, `/v1/imports/wearables?format=${format}`, "application/octet-stream");
}
