// The public Pages project has no secrets. Only its production deployment gets a DO binding.
const routes = new Map([
  ["/start", ["POST"]], ["/collect", ["POST"]], ["/cancel", ["POST"]],
  ["/open", ["GET", "POST"]], ["/broker/oauth/callback", ["GET"]],
  ["/done", ["GET"]], ["/failed", ["GET"]],
]);

function empty(status) {
  return new Response(null, { status });
}

async function route(request, env) {
  const { pathname, origin } = new URL(request.url);
  const { method } = request;
  if (pathname === "/" || pathname === "/probe") {
    if (!["GET", "HEAD"].includes(method)) return empty(405);
    if (pathname === "/") return env.ASSETS.fetch(request);
    return new Response(method === "HEAD" ? null : "STOCK-NANOO-OK-v1", {
      headers: { "X-Stock-Probe": "v1", "Content-Type": "text/plain; charset=utf-8" },
    });
  }
  if (!routes.has(pathname)) return empty(404);
  if (!routes.get(pathname).includes(method)) return empty(405);
  if (origin !== "https://stock.nanoo.app" || !env.RECEIPTS) return empty(404);
  // Reject anonymous host API calls before consuming a Durable Object request.
  if (method === "POST" && pathname !== "/open" &&
      (request.headers.has("Origin") || !request.headers.has("Authorization"))) return empty(401);
  return env.RECEIPTS.getByName("mobile-v1").fetch(request);
}

export default {
  async fetch(request, env) {
    let res;
    try {
      res = await route(request, env);
    } catch {
      res = empty(503);
    }
    const headers = new Headers(res.headers);
    headers.set("Cache-Control", "no-store");
    headers.set("X-Content-Type-Options", "nosniff");
    headers.set("Referrer-Policy", res.headers.get("Referrer-Policy") || "no-referrer");
    headers.set("X-Frame-Options", "DENY");
    headers.set("X-Robots-Tag", "noindex, nofollow");
    return new Response(res.body, { status: res.status, headers });
  },
};
