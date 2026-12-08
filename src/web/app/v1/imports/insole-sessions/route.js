import { proxyUpload } from "../_upload-proxy";

export async function POST(request) {
  return proxyUpload(request, "/v1/imports/insole-sessions", "application/json");
}
