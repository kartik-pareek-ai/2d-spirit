// Cloudflare Worker: Instagram profile-info relay.
// Deploy with: npx wrangler deploy (after `npm i -g wrangler` or use npx).
// Set secrets (optional): RELAY_TOKEN (shared secret; client sends Authorization: Bearer <token>).
// The worker forwards the incoming Cookie header to Instagram, so the client
// (GitHub Actions runner) keeps owning the cookies. No cookie secrets needed here.

const IG_APP_ID = "936619743392459";
const MOBILE_UA =
  "Instagram 275.0.0.27.98 Android (33/13; 420dpi; 1080x2400; samsung; SM-G991B; o1s; exynos2100; en_US; 458229258)";

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json" },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // Health check.
    if (url.pathname === "/" || url.pathname === "/health") {
      return json({ ok: true, service: "ig-profile-relay" });
    }

    if (url.pathname !== "/profile") {
      return json({ error: "not found" }, 404);
    }

    // Optional shared-secret gate.
    if (env.RELAY_TOKEN) {
      const auth = request.headers.get("Authorization") || "";
      if (auth !== `Bearer ${env.RELAY_TOKEN}`) {
        return json({ error: "unauthorized" }, 401);
      }
    }

    const username = url.searchParams.get("username");
    if (!username) {
      return json({ error: "missing username" }, 400);
    }

    const cookie = request.headers.get("Cookie") || "";
    if (!cookie) {
      return json({ error: "missing cookie header" }, 400);
    }

    const target = `https://i.instagram.com/api/v1/users/web_profile_info/?username=${encodeURIComponent(
      username
    )}`;

    let upstream;
    try {
      upstream = await fetch(target, {
        method: "GET",
        headers: {
          "User-Agent": MOBILE_UA,
          "X-IG-App-ID": IG_APP_ID,
          "Cookie": cookie,
          "Accept": "application/json",
        },
      });
    } catch (err) {
      return json({ error: `fetch failed: ${String(err)}` }, 502);
    }

    const body = await upstream.text();
    return new Response(body, {
      status: upstream.status,
      headers: {
        "content-type": upstream.headers.get("content-type") || "application/json",
      },
    });
  },
};