import type { NextRequest } from "next/server";

const headers = {
  "Cache-Control": "private, no-store",
  "Content-Type": "application/json",
};
const failure = (status: number, code: string) =>
  Response.json({ code }, { status, headers });

export async function POST(request: NextRequest) {
  const origin = request.headers.get("origin");
  if (
    origin !==
    request.nextUrl.protocol + "//" + request.headers.get("host")
  ) {
    return failure(403, "SCOPE_DENIED");
  }
  const access = request.headers.get("authorization");
  if (!access?.startsWith("Bearer ") || access.length > 2055)
    return failure(401, "INVALID_CREDENTIAL");
  const host = URL.parse(process.env.EUREKA_WORKSPACE_ORIGIN ?? "");
  if (
    !host ||
    host.username ||
    host.password ||
    !(
      host.protocol === "https:" ||
      (host.protocol === "http:" &&
        ["127.0.0.1", "[::1]"].includes(host.hostname))
    )
  ) {
    return failure(503, "WORKSPACE_OFFLINE");
  }
  if (request.headers.get("content-type") !== "application/json")
    return failure(415, "MEDIA_TYPE");
  // The browser sends a small JSON document. Cap streaming and fixed-length bodies alike.
  const reader = request.body?.getReader();
  if (!reader) return failure(400, "BAD_REQUEST");
  const parts: Buffer[] = [];
  let size = 0;
  try {
    for (;;) {
      const part = await reader.read();
      if (part.done) break;
      size += part.value.length;
      if (size > 16384) {
        await reader.cancel();
        return failure(413, "TOO_LARGE");
      }
      parts.push(Buffer.from(part.value));
    }
    const upstream = await fetch(new URL("/workspace", host), {
      method: "POST",
      headers: { Authorization: access, "Content-Type": "application/json" },
      body: Buffer.concat(parts),
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(30000),
    });
    if (!upstream.headers.get("content-type")?.startsWith("application/json"))
      return failure(503, "UNAVAILABLE");
    return new Response(upstream.body, { status: upstream.status, headers });
  } catch {
    return failure(503, "UNAVAILABLE");
  }
}
