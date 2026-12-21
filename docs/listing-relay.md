# Listing relay options (Instagram profile listing)

Direct profile listing from GitHub Actions runners currently fails with HTTP 429
on Instagram's profile-info endpoints (`i.instagram.com` / `www.instagram.com`
`api/v1/users/web_profile_info/`). Cookies are valid (10 cookies, `sessionid`,
`csrftoken`, `ds_user_id` present, none expired), so this is an IP/rate-limit
block, not a cookie rejection. Fallback chain remains: profile -> backup -> queue -> stock.

## Default

`VTA_LISTING_RELAY=none` (default). No relay is used; behavior is unchanged.

## 1. Cloudflare Worker relay

- Code: `cloudflare-relay/worker.js` + `cloudflare-relay/wrangler.toml`.
- Deploy by the repo owner with `npx wrangler deploy` (Cloudflare account/token).
- The worker fetches `https://i.instagram.com/api/v1/users/web_profile_info/?username=<user>`
  with `X-IG-App-ID: 936619743392459` and forwards the incoming `Cookie` header.
  It returns the upstream JSON unchanged.
- GitHub Actions env: set `VTA_LISTING_RELAY=cloudflare` and `VTA_RELAY_URL=https://<worker>.workers.dev`.
  Optional shared secret: set `RELAY_TOKEN` in Cloudflare and `VTA_RELAY_TOKEN` in GitHub Actions.
- Cost: Cloudflare Workers free tier (100k requests/day) is enough for one run/day.
- Rate limit: Cloudflare egress IPs are different from GitHub runner IPs, so Instagram
  may allow the request. Status must be checked after deploy (expect 200 + pk).

## 2. Firecrawl relay

- Enabled with `VTA_LISTING_RELAY=firecrawl` and secret `FIRECRAWL_API_KEY`.
- If the key is missing, the relay is skipped and the normal (direct) path is tried.
- Uses Firecrawl scrape (stealth proxy) on the profile page / `?__a=1&__d=dis`.
- Cost: Firecrawl credits per scrape; stealth proxy costs more credits.
- Rate limit: Firecrawl rotates residential IPs; may bypass datacenter blocks,
  but Instagram may still return a login wall. Parsing is best-effort.

## Result of last diagnostic run

- Run: `50859982240` (dry_run=true, main).
- Cookies: 10 present, `sessionid`/`csrftoken`/`ds_user_id` present, 0 expired.
- Endpoints: `i_web_profile_info_mobile` 429, `www_web_profile_info_mobile` 429,
  `www_web_profile_info_desktop` 429, `profile_a1_dis` 201, `profile_page_desktop` 200 (HTML).
- No endpoint returned a usable pk, so mode stayed `backup`.

## Next step

Deploy the Cloudflare Worker, set `VTA_LISTING_RELAY=cloudflare` + `VTA_RELAY_URL`,
run a dry-run dispatch, and confirm `instagram_probe` shows a 200 with a pk.
If Cloudflare also returns 429, try Firecrawl. Upload/trim logic is unchanged.