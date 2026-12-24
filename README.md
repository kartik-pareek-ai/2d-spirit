# Video to Anime

Automated daily pipeline that picks one unseen video from the queue, Instagram
backup links or stock, downloads it, applies an **original edit** (zoom-crop,
flip, colour tweak, intro/end cards) and uploads it to a **new YouTube channel**
and an **Instagram** account (source audio).

Everything runs on GitHub Actions `ubuntu-latest` (4 vCPU, 16 GB RAM, CPU only).
No local PC is needed. This repository is standalone and does not share code,
secrets or workflows with `faceless-channel` or `webmango`.

- Repo: <https://github.com/kartikkparik/video-to-anime>
- Daily schedule: **02:00 IST** (`30 20 * * *` UTC)
- Manual run: **Actions → Daily Video → Run workflow**

## Output contract

Every successful run produces `dist/anime.mp4`:

| Property | Value |
| --- | --- |
| Aspect / size | Vertical 9:16, **720x1280** |
| Video | H.264, yuv420p, **30 fps**, `+faststart` |
| Audio | **Source audio only** (AAC 48 kHz stereo; no new voice) |
| Duration | **Source duration + 3.5 s** (2 s intro + 1.5 s end card). No length cap, no trim. |
| Look | Original edit: center zoom-crop ~8%, horizontal flip, saturation +8%, contrast +5%, dark intro/end cards |

The source is always transformed before upload so it is materially different
from the source reel. The 2 s intro card shows the source caption's first line
(hook, emoji removed) and `@2d_sprit`; the 1.5 s end card shows `@2d_sprit`
and `ऐसी कहानियों के लिए फॉलो करो`. Only a source with a video stream and an
audio stream is accepted. Devanagari cards need `fonts-noto-core` (installed
by CI and the daily workflow).

## Pipeline

1. **Pick a source** (default `queue`)
   - `queue`: the first link in `queue/links.txt`, then unseen links from
     `queue/backup_links.txt`, then stock. If the queue is empty the run logs a
     clear line and uses backup links, then stock; it does not crash.
   - `auto`: same queue-first order as `queue`.
   - `stock`: Pexels and/or Pixabay portrait clips, skipping anything already in
     `state/seen.json`.
   - Live Instagram profile listing is no longer used (GitHub Actions IPs are
     blocked by Instagram).
2. **Acquire**
   - Queue and profile links: **yt-dlp + bgutil-ytdlp-pot-provider** (Node
     script mode) → **cobalt-compatible API** → **direct file** (only for direct
     video URLs). yt-dlp downloads the whole video with its original audio.
   - Stock links: direct MP4 download. Local/sample: file input.
3. **Original edit** — `vta/edit.py` builds `dist/anime.mp4`: center zoom-crop
   ~8%, horizontal flip, 30 fps, saturation +8%, contrast +5%, a 2 s intro card
   (hook line + `@2d_sprit`) and a 1.5 s end card (`@2d_sprit` + follow line).
   The source audio is kept. The same edited file is made for dry-run uploads.
   No length cap and no trim.
4. **Upload**
   - YouTube Data API resumable upload with OAuth refresh token.
   - Instagram Reels through the Meta Graph API. The Reel needs a public URL, so
     the pipeline creates a temporary GitHub prerelease asset, uploads 
     `video.mp4`, publishes the Reel, then deletes the release and its tag.
   - Any platform without complete credentials is dry-run independently.
5. **Cleanup / state** — worker directory, cookies, temp audio/video and the
   temporary release asset are deleted. On a successful real run the processed
   queue link is removed, the source key is added to `seen.json`, and one line
   is appended to `upload_log.jsonl`; the workflow commits those three files.
   The upload log does not keep the processed queue URL.

## Repository layout

| Path | Purpose |
| --- | --- |
| `vta/config.py` | Non-secret settings from env, output constants |
| `vta/queue.py`, `vta/seen.py`, `vta/fsutil.py` | FIFO queue, seen.json dedupe, atomic writes |
| `vta/audio_pcm.py` | PCM decode for audio checks |
| `vta/acquire.py` | Local/stock download, yt-dlp+POT, cobalt, direct; fallback chain |
| `vta/stock.py` | Pexels/Pixabay search, parsing, ranking/dedupe |
| `vta/media.py` | ffprobe/ffmpeg, preprocess, mux, quality gate, audio correlation |
| `vta/edit.py` | Original edit: zoom-crop, flip, colour tweak, intro/end cards, 720x1280 H.264/AAC |
| `vta/upload.py` | `vta/release_store.py` | Metadata/captions, YouTube + Instagram uploads, dry-run, temp release asset |
| `vta/pipeline.py` | Orchestration, state policy, CLI (`python3 -m vta.pipeline`) |
| `queue/links.txt` | Manual FIFO queue (one URL per line) |
| `state/seen.json`, `state/upload_log.jsonl` | Dedupe set and upload history |
| `sample/sample.mp4` | 1.0 s synthetic fixture for the real end-to-end test |
| `tests/` | Unit tests + real sample E2E test |
| `.github/workflows/ci.yml` | Unit tests + sample E2E on PR/push |
| `.github/workflows/daily-video.yml` | Daily cron + `workflow_dispatch` |
| `cloudflare-scheduler/` | Cloudflare Worker fallback dispatch (optional) |

## Setup

### 1. Repository settings

1. The repo is public, so GitHub release asset URLs are public (needed by Instagram).
2. Check **Settings → Actions → General → Workflow permissions**:
   **Read and write permissions** must be enabled so the daily workflow can push
   state files with `GITHUB_TOKEN`. (`daily-video.yml` also declares
   `permissions: contents: write`.)
3. Check Actions are enabled for the repo.

### 2. Secrets

Add these in **Settings → Secrets and variables → Actions → Secrets**.
Never commit a secret value, and never paste one into an issue, PR or chat.

| Secret name | Required for | Notes |
| --- | --- | --- |
| `YOUTUBE_CLIENT_ID` | YouTube real upload | OAuth Web client ID from Google Cloud |
| `YOUTUBE_CLIENT_SECRET` | YouTube real upload | OAuth Web client secret |
| `YOUTUBE_REFRESH_TOKEN` | YouTube real upload | Refresh token for the new channel's Google account, scope `youtube.upload` |
| `INSTAGRAM_BUSINESS_ACCOUNT_ID` | Instagram real upload | Numeric IG professional account ID (not the username) |
| `INSTAGRAM_ACCESS_TOKEN` | Instagram real upload | Long-lived Meta token with `instagram_content_publish` |
| `PEXELS_API_KEY` | Auto stock mode | Free from <https://www.pexels.com/api/> |
| `PIXABAY_API_KEY` | Stock mode | Free from <https://pixabay.com/api/docs/> |
| `YTDLP_COOKIES_B64` | Optional | Base64 of a Netscape `cookies.txt` for yt-dlp when datacenter IPs get bot checks |
| `YTDLP_COOKIES` | Optional | Raw cookies text (same purpose; `_B64` wins if both are set) |
| `COBALT_API_KEY` | Optional | Only if your cobalt API endpoint requires a bearer key |

@RY_RUN` is **automatic** in Actions (do not add it as a secret). It is
used for the temporary release asset and for pushing state commits.

Auto stock mode needs **at least one** of `PEXELS_API_KEY` / `PIXABAY_API_KEY`
when the queue is empty. YouTube needs all three YouTube secrets; Instagram
needs both Instagram secrets. A platform with missing secrets runs in dry-run
mode; it does not stop the other platform.

### 3. Optional repository variables

Add these in **Settings → Secrets and variables → Actions → Variables**:

| Variable | Default | Purpose |
| --- | --- | --- |
| `VTA_APPROVED` | `false` | First-video approval gate. Jab tak `true` na ho, workflow automatic runs force dry-run karta hai. Pehla video approve hone ke baad `true` set karo |
| `YOUTUBE_PRIVACY_STATUS` | `public` | `public`, `unlisted`, or `private` |
| `YTDLP_PLAYER_CLIENTS` | empty | Passed as `youtube:player-client=...`, e.g. `mweb,tv,web_safari` (POT troubleshooting) |
| `COBALT_API_URL` | `https://api.cobalt.tools/` | Base URL of a cobalt-compatible API |
| `IG_GRAPH_API_VERSION` | `v27.0` | Graph API version; bump if Meta retires the current one |
| `IG_GRAPH_BASE_URL` | `https://graph.facebook.com` | Use `https://graph.instagram.com` for Instagram Login tokens |

## YouTube setup (new channel)

1. Create the new YouTube channel and sign in with the Google account that owns it.
2. In <https://console.cloud.google.com/> create (or select) a project and enable
   **YouTube Data API v3**.
3. Configure the **OAuth consent screen** as External. While the app is in
   **Testing**, refresh tokens expire after **7 days**. Publish the app to
   **Production** before creating the refresh token you put in Actions.
4. Create **OAuth client ID → Web application** and add this redirect URI:
   `https://developers.google.com/oauthplayground`
5. Open <https://developers.google.com/oauthplayground/>:
   - Open the gear menu and tick **Use your own OAuth credentials**; enter the
     client ID and secret.
   - In Step 1, enable the scope `https://www.googleapis.com/auth/youtube.upload`.
   - Authorize with the new channel's Google account.
   - In Step 2, exchange the authorization code for tokens and copy the
     **refresh token**.
6. Add `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REFRESH_TOKEN`.
7. Notes:
   - Default quota is 10,000 units/day; one upload costs 1,600 units, so one
     daily upload fits comfortably.
   - YouTube may keep videos from an unverified API project locked as private.
     If uploads succeed but stay private, apply for the YouTube API audit from
     the Google Cloud project.
   - The pipeline refreshes the access token on every run.

## Instagram setup (Reels)

1. Use an Instagram **professional** account (Business or Creator) and link it
   to a Facebook Page.
2. In <https://developers.facebook.com/apps/> create a **Business** app and add
   the **Instagram** product (Instagram Graph API) and Facebook Login.
3. Required permissions: `instagram_basic`, `instagram_content_publish`,
   `pages_show_list`, `pages_read_engagement`, `business_management`.
4. Find the Instagram Business Account ID, for example in Graph API Explorer:
   - `GET /me/accounts` → copy the Page ID.
   - `GET /{page-id}?fields=instagram_business_account` → copy `id`.
5. Generate a **long-lived** user/Page access token with publishing permissions
   (Graph API Explorer, then extend it in Access Token Debugger). Long-lived
   tokens last about **60 days**; renew before expiry and update the secret.
6. Add `INSTAGRAM_BUSINESS_ACCOUNT_ID` and `INSTAGRAM_ACCESS_TOKEN`.
7. Notes:
   - Instagram fetches the video from a public URL. The workflow uploads the
     final MP4 as a temporary GitHub prerelease asset in this public repo, gives
     that URL to Instagram, then deletes the release and tag in a `finally`
     block (also when publishing fails).
   - Default Graph version is `v27.0` (current in December 2026). Override with
     the `IG_GRAPH_API_VERSION` variable if Meta changes it.
   - If you use an Instagram Login token instead of a Facebook Login token, set
     `IG_GRAPH_BASE_URL=https://graph.instagram.com`.

## Queue and auto mode

### Manual queue

Edit `queue/links.txt` on `main` (or open a PR):

```text
# one URL per line, first link first
https://www.youtube.com/watch?v=...
https://www.instagram.com/reel/...
```

- One `http(s)` link per line. Blank lines and lines starting with `#` are ignored.
- Links are processed **FIFO**, one per day.
- A successful real run removes the first link. A failed run keeps it at the
  head of the queue for the next run.
- `DRY_RUN=1` (or no upload credentials) never removes a link and never updates
  `seen.json`, so you can test safely with real links in the queue.
- If the other platform already published and only one platform failed, the
  source counts as used (link removed, `seen` updated) to avoid a duplicate on
  the next day; the run still fails so you see the error.

### Auto stock mode

When the queue is empty, the pipeline rotates through 12 queries such as
`anime city night`, `nature waterfall`, `rainy street`, `cherry blossom`,
`neon city`. It asks Pexels (portrait, HD) and Pixabay (film clips), ranks
portrait HD clips with duration near 35 s first, removes keys already in
`state/seen.json`, and tries up to 3 candidates per run. Stock clips often lack
speech; that is acceptable in auto mode. After a successful real run the chosen
key is added to `seen.json`.

If the queue is empty and neither stock key is set, the run fails with a clear
message and does not change state.

### Instagram profile mode

When the manual queue is empty, auto mode randomly chooses one of the profiles
in `queue/profile_links.txt`, lists its reels with yt-dlp and cookies, and uses
one random unseen reel. Only creator-made/edited
clips are used; personal/vlog/real-life reels (or reels whose caption or
metadata indicates a personal/vlog video) are skipped. If the chosen profile has
no usable unseen reel, the other profiles are tried. If cookies are missing or
yt-dlp fails, the first unseen link from `queue/backup_links.txt` is used, and
the next backup link is tried if that one fails. Every source is recorded in
`state/seen.json` so a reel is never reused.

### yt-dlp downloads from GitHub runners

- The workflow clones `Brainicism/bgutil-ytdlp-pot-provider` tag `2.0.2`,
  builds it (`npm ci && npx tsc`) and passes `POT_SERVER_HOME` so yt-dlp can use
  the Node **script mode** provider (`youtubepot-bgutilscript:server_home=...`).
- yt-dlp only enables Deno by default; the pipeline adds
  `--js-runtimes node:<path>` because the runner has Node 22.
- YouTube may still reject datacenter IPs with "Sign in to confirm you're not a
  bot". A PO token helps but does not guarantee it. Fallbacks:
  1. Optional secret `YTDLP_COOKIES_B64`: on a machine where you are logged in,
     export Netscape-format cookies for the site, then
     `base64 -w0 cookies.txt` (macOS: `base64 -i cookies.txt`) and save the
     output as the secret. Cookies are written to a private temp file and are
     never logged or committed. Use a throwaway account you accept the risk for.
  2. Optional `YTDLP_PLAYER_CLIENTS` variable, e.g. `mweb,tv,web_safari` (from
     the POT provider troubleshooting notes).
  3. Point `COBALT_API_URL` at a working cobalt-compatible API, optionally with
     `COBALT_API_KEY`.
  4. A queue link that ends in `.mp4`/`.mov`/ .webm` can be fetched directly as
     the last fallback.

## First-video approval gate

Pehla video Kartik ko dikhane se pehle `Daily Video` workflow disabled rehta hai.
Repository variable `VTA_APPROVED` default `false` hai. Jab tak ye `true` nahi hota,
workflow automatic run me `DRY_RUN=1` force karta hai; YouTube/Instagram par
real upload nahi hota aur poora original video artifact me milta hai. Pehla video approve
hone ke baad:

1. **Settings → Secrets and variables → Actions → Variables** me
   `VTA_APPROVED=true` set karo.
2. **Actions → Daily Video → Enable workflow** karo.

Jab tak pehla video approve nahi hua, workflow enable mat karo aur
`VTA_APPROVED` ko `true` mat karo.

## Daily one-upload guard

Real run shuru hone se pehle pipeline `state/upload_log.jsonl` me aaj ki IST date
ka koi real upload check karta hai. Agar mil jata hai to run exit 0 ke saath
skip hota hai, log me `[DAILY_GUARD]` aata hai aur workflow output me
`skipped=1` hota hai. Ye guard backup cron ya Cloudflare fallback se hone wale
duplicate uploads ko rokte hain. Dry-run runs guard se block nahi hote.

## Cloudflare Worker fallback

GitHub Actions cron primary trigger hai (20:30 UTC = 02:00 IST). Agar us din ka
run missing ya failed rahe, to `cloudflare-scheduler/` ka Worker
(`moksh-daily-dispatch`) 20:35–22:55 UTC (02:05–04:25 IST) ke beech har 5 minute
check karta hai aur `daily-video.yml` ko dispatch karta hai. 3 failed runs ke
baad retry band ho jata hai.

Deploy steps `cloudflare-scheduler/README.md` me hain. Chahiye:

1. Kartik ka Cloudflare login (`npx wrangler login`).
2. GitHub fine-grained PAT jisme sirf `kartikkparik/video-to-anime` selected
   ho aur **Actions: Read and write** permission ho.
3. `cd cloudflare-scheduler && npx wrangler deploy`
4. `npx wrangler secret put GITHUB_TOKEN` (PAT hidden prompt me paste karo).
5. `npx wrangler triggers list` se cron `*/5 20-22 * * *` confirm karo.

Token kabhi chat me paste mat karo aur repo me commit mat karo.

## Dry-run mode

Three ways to get clean dry-run logs:

1. **No secrets yet** — any platform missing its complete secret set is
   dry-run. If neither platform has complete credentials, the whole run is
   treated as a dry-run for state.
2. **Force it** — repository secret/variable `DRY_RUN=1`, or
   `workflow_dispatch` input **dry_run = true**, or CLI `--dry-run`.
3. **Local sample** — `DRY_RUN=1 python3 -m vta.pipeline --source sample`.

Example log lines:

```text
[DRY_RUN] YouTube: no upload (DRY_RUN=1). Would upload anime.mp4 (2845120 bytes): title='जंगल की रानी' privacy=public
[DRY_RUN] Instagram: no upload (DRY_RUN=1). Would publish Reel via Graph API: file=anime.mp4 (2845120 bytes), caption=..., public_url=<temporary GitHub release asset, deleted after upload>
```

In dry-run, the workflow uploads a workflow artifact named
`anime-video-dry-run-<run_id>` (kept 3 days) containing `dist/anime.mp4` and
`dist/report.json`. Real uploads do not upload an artifact, and the runner
workspace is deleted at the end of the job. No queue link, `seen.json` entry or
upload log line is kept from a dry-run.

When a dry run cannot resolve any live source (backup links fail or are empty,
the queue is empty, and no stock key is set), the pipeline logs a `[DRY_RUN]`
warning and falls back to the bundled `sample/sample.mp4` fixture so the run
still succeeds and produces the inspection artifact. A real (non-dry) run still
fails with the clear `PEXELS_API_KEY`/`PIXABAY_API_KEY` or queue error.

## Manual runs

### From GitHub

**Actions → Daily Video → Run workflow**:

- `source = queue` (default): queue/links.txt first, then unseen backup links,
  then stock.
- `source = auto`: same queue-first order as `queue`.
- `source = stock`: ignore the queue and pick stock.
- `dry_run = true`: force dry-run uploads and leave state untouched. The whole
  edited video is kept in the artifact.
- `dry_run = false` (default): real upload when credentials exist; otherwise
  automatic dry-run.

### Locally

Requirements: Python 3.12, ffmpeg/ffprobe on `PATH` and a Devanagari font
(CI/workflow install `fonts-noto-core`). For local tests without the system
font, set `VTA_DEVA_FONT` to a Devanagari `.ttf`; otherwise the edit test skips
with a clear message.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# Unit tests (fast)
pytest -q -m "not e2e"

# Real sample end-to-end, dry-run uploads
DRY_RUN=1 pytest -q -m e2e -s

# CLI sample (writes dist/anime.mp4 and dist/report.json)
DRY_RUN=1 python3 -m vta.pipeline --source sample --out-dir dist

# Local file
DRY_RUN=1 python3 -m vta.pipeline --source local --input /path/to/clip.mp4

# Queue-first, real upload when env secrets are set (never pass secrets as CLI args)
python3 -m vta.pipeline --source auto
```

The E2E test uses `sample/sample.mp4`, runs the original edit into
`dist/anime.mp4`, checks 720x1280 H.264/AAC, 30 fps and source duration + 3.5 s
with ffprobe, logs dry-run uploads, and checks that state and worker
directories are untouched/removed.

## Environment variables (CLI / workflow)

| Variable | Default | Purpose |
| --- | --- | --- |
| `DRY_RUN` | `0` | `1` forces dry-run uploads and no state changes |
| `VTA_FPS` | `24` | `24` or `30` |
| `VTA_STOCK_ATTEMPTS` | `3` | Stock candidates tried per run |
| `VTA_QUEUE_FILE`, `VTA_SEEN_FILE`, `VTA_UPLOAD_LOG_FILE` | repo paths | Override state paths (tests) |
| `YTDLP_TIMEOUT` | `1800` | Per yt-dlp call timeout in seconds |
| `IG_POLL_ATTEMPTS`, `IG_POLL_INTERVAL` | `30`, `10` | Instagram container polling |

## Verified vs. not verified

**Automated tests (all run in CI, and locally for this change):**

- Unit tests: queue FIFO, source fallback, seen dedupe, stock parsing/ranking/
  dedupe, quality gate (good clip, blank+silent clip, wrong format, 60 s+ clip,
  duration mismatch), upload dry-run/real request sequences with fake HTTP,
  release asset cleanup, pipeline state transitions and worker cleanup.
- Real E2E on `sample/sample.mp4`: output is the original edit (720x1280,
  30 fps, H.264/AAC, duration = source + 3.5 s), dry-run upload logs emitted,
  state untouched, worker directory removed.

**Not verifiable without the real credentials (verify after adding secrets):**

- Actual YouTube OAuth refresh + resumable upload response from Google.
- Actual Instagram Reels container processing and publishing.
- Real temporary GitHub release asset creation/deletion with `GITHUB_TOKEN`
  (the API calls are implemented and unit-tested with fake HTTP only).
- Real YouTube/TikTok/Instagram downloads from a GitHub runner IP (POT/cookies/
  cobalt behavior depends on the runner IP and the source site).
- GitHub Actions schedule firing and state push from the runner; after the first
  manual real run, check that `chore: record daily pipeline state` appears on
  `main`.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `gh`/Actions cannot push state (`403`, `Resource not accessible`) | Enable **Read and write permissions** in Actions settings; keep `permissions: contents: write` in the workflow |
| YouTube `invalid_grant` | Refresh token expired/revoked. Publish the OAuth app to Production and generate a new token for the channel account |
| YouTube upload succeeds but video is private | Unverified API project: apply for the YouTube API audit |
| yt-dlp: "Sign in to confirm you're not a bot" | Add `YTDLP_COOKIES_B64`, try `YTDLP_PLAYER_CLIENTS=mweb,tv,web_safari`, or configure a cobalt endpoint |
| Instagram `190` / `102` | Token expired or lacks permission: regenerate a long-lived token with `instagram_content_publish`, update the secret |
| Instagram container `ERROR` | Check the token account is professional, video URL is public, and run again after reading the container `status` message in logs |
| Instagram media not ready after polling | Raise `IG_POLL_ATTEMPTS` / `IG_POLL_INTERVAL` variables if Meta is slow |
| "Auto mode needs PEXELS_API_KEY..." | Add at least one stock key, or put a link in `queue/links.txt` |
| Queue line error | Each non-comment line must be one `http(s)` URL with no spaces |
| Job succeeded in dry-run but no artifact | Artifacts are uploaded only when **no** real upload happened; check the run logs for `dry_run=0` |
| Scheduled/dispatch run skipped with `[DAILY_GUARD]` | Aaj ki IST date me real upload already ho chuka hai; ye expected hai, duplicate nahi hoga |
| Scheduled run dry-run hi kar raha hai | `VTA_APPROVED=true` set karo, pehla video approve hone ke baad |

## License

Code in this repository has no separate license file yet.

## Profile selection rule

Only creator-made/edited clips (AI-made or edited) are used. Personal/vlog/real-life
videos where the creator appears, or normal real footage, are skipped. Reels whose
caption or metadata indicates a personal/vlog video are skipped in selection code.
