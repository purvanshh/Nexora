// Vercel Routing Middleware: the static site is served from web/, and every API, sandbox
// and health request is proxied to the Python backend (the Hugging Face Space). The browser
// only ever talks to the Vercel origin, so the console and its CSP stay same-origin.
//
// Vercel environment variables:
//   NEXORA_BACKEND_URL   backend origin (default: the Hugging Face Space)
//   NEXORA_EDGE_SECRET   same value as the backend's NEXORA_EDGE_SECRET; lets the backend
//                        trust the visitor address sent below for its rate limits
import { ipAddress, rewrite } from "@vercel/functions";

export const config = { matcher: ["/api/:path*", "/mock/:path*", "/healthz"] };

const BACKEND = process.env.NEXORA_BACKEND_URL || "https://purvanshh-nexora.hf.space";

export default function middleware(request) {
  const url = new URL(request.url);
  const target = new URL(url.pathname + url.search, BACKEND);

  // The override replaces the whole request header set, so start from the visitor's
  // headers. Host must go: the backend routes on its own host name.
  const headers = new Headers(request.headers);
  headers.delete("host");
  headers.delete("x-nexora-edge-secret");
  headers.delete("x-nexora-client-ip");
  const secret = process.env.NEXORA_EDGE_SECRET;
  const ip = ipAddress(request);
  if (secret && ip) {
    headers.set("x-nexora-edge-secret", secret);
    headers.set("x-nexora-client-ip", ip);
  }
  return rewrite(target, { request: { headers } });
}
