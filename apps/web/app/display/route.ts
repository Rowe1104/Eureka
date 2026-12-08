import type { NextRequest } from "next/server";

const headers = { "Cache-Control": "no-store" };
const unavailable = () =>
  Response.json({ code: "UNAVAILABLE" }, { status: 503, headers });

export async function GET(request: NextRequest) {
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
  )
    return unavailable();
  const search = request.nextUrl.search;
  if (search.length > 257)
    return Response.json({ code: "BAD_REQUEST" }, { status: 400, headers });
  try {
    const upstream = await fetch(new URL("/display" + search, host), {
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(8000),
    });
    if (
      ![200, 400, 404, 503].includes(upstream.status) ||
      !upstream.headers.get("content-type")?.startsWith("application/json")
    )
      return unavailable();
    return new Response(upstream.body, {
      status: upstream.status,
      headers: { ...headers, "Content-Type": "application/json" },
    });
  } catch {
    return unavailable();
  }
}
