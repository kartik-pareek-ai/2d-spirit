# Video to Anime

Automated daily pipeline that turns a viral clip (or an unseen free stock clip)
into an anime-style vertical Short/Reel, keeps the **original audio**, and
uploads it to a **new YouTube channel** and an **Instagram** account.

Everything runs on GitHub Actions `ubuntu-latest` (4 vCPU, 16 GB RAM, CPU only).
No local PC is needed. This repository is standalone and does not share code,
secrets or workflows with `faceless-channel` or `webmango`.

- Repo: <https://github.com/kartik-pareek-ai/video-to-anime>
- Daily schedule: **02:00 IST** (`30 20 * * *` UTC)
- Manual run: **Actions → Daily Video → Run workflow**

## Output contract

Every successful run produces `dist/anime.mp4`:

| Property | Value |
| --- | --- |
| Aspect / size | Vertical 9:16, **1080x1920** |
| Video | H.264 High, yuv420p, 24 fps, `+faststart` |
| Audio | AAC, 48 kHz stereo, 192 kbps, **original audio window** (no new voice) |
| Duration | **Under 60 s**; aim 30-45 s when the source allows. Long inputs use one active 50-55 s window (52 s target). |
| Look | Whole clip stylized with AnimeGANv3 ONNX on CPU (Hayao / Shinkai / JP face) |

The quality gate checks the final file again before upload: playable, H.264,
1080x1920, yuv420p, AAC, faststart, duration under 60 s and within 0.25 s of the
selected window, non-silent audio, and non-blank frames. On failure it re-muxes
once, then skips the source and tries the next stock candidate.

## Pipeline

1. **Pick a source**
   - `queue/links.txt` is FIFO. If it has a link, the first link is processed.
   - If the queue is empty, auto mode asks Pexels and/or Pixabay for portrait
     stock clips and skips anything already in `state/seen.json`.
2. **Acquire**
   - Queue links: **yt-dlp + bgutil-ytdlp-pot-provider** (Node script mode) →
     **cobalt-compatible API** → **direct file** (only for direct video URLs).
   - Long links: yt-dlp downloads **audio only first**, picks the 50-55 s window
     from audio activity, then downloads only that video section with a small
     margin.
   - Stock links: direct MP4 download. Local/sample: file input.
3. **Preprocess** — accurate trim, center-crop to 9:16, scale to 720x1280,
   24 fps, light `tpad` so video covers the audio.
4. **Animate** — AnimeGANv3 ONNX, CPU, 4 threads, light motion-aware temporal
   smoothing. Attempts: primary style at 720x1280 → same style at 576x1024 →   another style at 448x768. Model files are cached and SHA-256 verified.
5. **Mux** — cut the original audio window to WAV, upscale anime frames to
   1080x1920, encode H.264 + AAC with faststart.
6. **Quality gate** — checks listed above; one re-mux retry.
7. **Upload**
   - YouTube Data API resumable upload with OAuth refresh token.
   - Instagram Reels through the Meta Graph API. The Reel needs a public URL, so
     the pipeline creates a temporary GitHub prerelease asset, uploads 
     `video.mp4`, publishes the Reel, then deletes the release and its tag.
   - Any platform without complete credentials is dry-run independently.
8. **Cleanup / state** — worker directory, cookies, temp audio/video and the
   temporary release asset are deleted. On a successful real run the processed
   queue link is removed, the source key is added to `seen.json`, and one line
   is appended to `upload_log.jsonl`; the workflow commits those three files.
   The upload log does not keep the processed queue URL.

## Repository layout

| Path | Purpose |
| --- | --- |
| `vta/config.py` | Non-secret settings from env, output constants |
| `vta/queue.py`, `vta/seen.py`, `vta/fsutil.py` | FIFO queue, seen.json dedupe, atomic writes |
| `vta/audio_window.py` | Audio-first window selection, raw PCM decode, WAV cut |
| `vta/acquire.py` | Local/stock download, yt-dlp+POT, cobalt, direct; fallback chain |
| `vta/stock.py` | Pexels/Pixabay search, parsing, ranking/dedupe |
| `vta/media.py` | ffprobe/ffmpeg, preprocess, mux, quality gate, audio correlation |
| `vta/animate.py` | AnimeGANv3 + CartoonGAN model registry/download/checksum, ONNX inference, retries |
| `vta/upload.py` | `vta/release_store.py` | YouTube + Instagram uploads, dry-run, temp release asset |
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
| `VTA_STYLE` | `hayao` | `hayao`, `shinkai`, `jp_face`, `cartoon`, or `auto` (daily rotation across anime styles) |
| `VTA_APPROVED` | `false` | First-video approval gate. Jab tak `true` na ho, workflow automatic runs force dry-run karta hai (10 s preview). Pehla video approve hone ke baad `true` set karo |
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

When the manual queue is empty, auto mode randomly chooses one of the six
profiles in `queue/profile_links.txt`, lists its reels with yt-dlp and cookies,
and uses an unseen reel that is 60 seconds or shorter. Reels whose title or
caption looks like a narrated katha are preferred. If the chosen profile has no
usable unseen reel, the other profiles are tried. If cookies are missing or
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
workflow automatic run me `DRY_RUN=1` force karta hai aur 10 second ka preview
banata hai; YouTube/Instagram par real upload nahi hota. Pehla video approve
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
duplicate uploads ko rokte hain. Dry-run previews guard se block nahi hote.

## Cloudflare Worker fallback

GitHub Actions cron primary trigger hai (20:30 UTC = 02:00 IST). Agar us din ka
run missing ya failed rahe, to `cloudflare-scheduler/` ka Worker
(`moksh-daily-dispatch`) 20:35–22:55 UTC (02:05–04:25 IST) ke beech har 5 minute
check karta hai aur `daily-video.yml` ko dispatch karta hai. 3 failed runs ke
baad retry band ho jata hai.

Deploy steps `cloudflare-scheduler/README.md` me hain. Chahiye:

1. Kartik ka Cloudflare login (`npx wrangler login`).
2. GitHub fine-grained PAT jisme sirf `kartik-pareek-ai/video-to-anime` selected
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
[DRY_RUN] YouTube: no upload (DRY_RUN=1). Would upload anime.mp4 (2845120 bytes): title='Anime Style Edit #Shorts' privacy=public
[DRY_RUN] Instagram: no upload (DRY_RUN=1). Would publish Reel via Graph API: file=anime.mp4 (2845120 bytes), caption=..., public_url=<temporary GitHub release asset, deleted after upload>
```

In dry-run, the workflow uploads a workflow artifact named
`anime-video-dry-run-<run_id>` (kept 3 days) containing `dist/anime.mp4` and
`dist/report.json`. Real uploads do not upload an artifact, and the runner
workspace is deleted at the end of the job. No queue link, `seen.json` entry or
upload log line is kept from a dry-run.

## Manual runs

### From GitHub

**Actions → Daily Video → Run workflow**:

- `source = auto` (default): queue first, then stock.
- `source = queue`: fail if the queue is empty.
- `source = stock`: ignore the queue and pick stock.
- `source = sample`: run the bundled 1.0 s sample end-to-end (useful before
  adding secrets; uploads are dry-run and a workflow artifact is created).
- `dry_run = true`: force dry-run uploads and leave state untouched.
- `dry_run = false` (default): real upload when credentials exist; otherwise
  automatic dry-run.
- Dry-run previews use a 10 s window by default so review is faster. Set
  `preview_seconds` to override it (for example `15` or `52`); setting it also
  forces dry-run so a preview never uploads.

### Locally

Requirements: Python 3.12 and ffmpeg/ffprobe on `PATH`.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# Unit tests (fast)
pytest -q -m "not e2e"

# Real sample end-to-end, real ONNX model, dry-run uploads (~1-3 minutes)
DRY_RUN=1 pytest -q -m e2e -s

# CLI sample (writes dist/anime.mp4 and dist/report.json)
DRY_RUN=1 python3 -m vta.pipeline --source sample --out-dir dist

# Local file
DRY_RUN=1 python3 -m vta.pipeline --source local --input /path/to/clip.mp4

# Queue-first, real upload when env secrets are set (never pass secrets as CLI args)
python3 -m vta.pipeline --source auto
```

The E2E test uses `sample/sample.mp4`, downloads/verifies the real Hayao model
(cached in `~/.cache/vta-models`), runs actual inference, muxes, runs the
quality gate, checks ffprobe facts, checks audio correlation with the source,
checks that anime frames differ from source frames, logs dry-run uploads, and
checks that state and worker directories are untouched/removed.

## Environment variables (CLI / workflow)

| Variable | Default | Purpose |
| --- | --- | --- |
| `DRY_RUN` | `0` | `1` forces dry-run uploads and no state changes |
| `VTA_STYLE` | `hayao` | `hayao`, `shinkai`, `jp_face`, `cartoon`, or `auto` |
| `VTA_THREADS` | `4` | ONNX Runtime CPU threads |
| `VTA_FPS` | `24` | `24` or `30` |
| `VTA_WINDOW_SECONDS` | `52` | Target window for long inputs, must be in `[50, 55]` for normal runs; dry-run previews default to 10 s |
| `VTA_SMOOTHING` | `0.25` | Previous-frame blend weight (0-0.6), reset on scene cuts |
| `VTA_ANIMATION_ATTEMPTS | `3` | 1-3 attempts (default: primary + 2 fallbacks)
| `VTA_STOCK_ATTEMPTS` | `3` | Stock candidates tried per run |
| `VTA_MODELS_DIR` | `~/.cache/vta-models` | Model cache |
| `VTA_QUEUE_FILE`, `VTA_SEEN_FILE0, `VTA_UPLOAD_LOG_FILE` | repo paths | Override state paths (tests) |
| `YTDLP_TIMEOUT` | `1800` | Per yt-dlp call timeout in seconds |
| `IG_POLL_ATTEMPTS`, `IG_POLL_INTERVAL` | `30`, `10` | Instagram container polling |

## Model notes

| Style | File | Source | SHA-256 |
| --- | --- | --- | --- |
| Hayao | `AnimeGANv3_Hayao_36.onnx` | Official `TachibanaYoshino/AnimeGANv3` v1.1.0 release | `95ba7b219073fd5b12f569bc38056ffd3019cf4caf15b1feb9f73d1286c9f69d` |
| Shinkai | `AnimeGANv3_Shinkai_37.onnx` | Official v1.1.0 release | `8dc4d789c44db472447806583c56809e155280225b991bd79f9e2cb20793dcb9` |
| JP face | `AnimeGANv3_JP_face_v1.0.onnx` | Pinned public mirror (`xuanhao44/AnimeGANv2`) because JP face is no longer in the official v1.1.0 release | `1e5f85aa230c64df96278b26bf51bc75d4327156e2f8606e613fa1574d8a6fff` |
| 2D Cartoon | `cartoongan-hosoda.onnx` | `clibdev/CartoonGAN-Test-Pytorch-Torch` release `1.0.0` (Hosoda model) | `68fb08fa85f073627efc3148c0653aaf60ca86ba172a7c5586bd271dad47f422` |

- AnimeGANv3 models (Hayao ~4.2 MB, Shinkai ~4.2 MB, JP face ~6.1 MB) use NHWC RGB input in `[-1, 1]`.
- `cartoon` uses the CartoonGAN Hosoda ONNX model (~42.6 MB), NCHW BGR input in `[-1, 1]`, plus a deterministic CPU post-process (bilateral colour smoothing, 8-colour quantisation and Canny outlines) so the result reads as a flat 2D cartoon instead of a lightly filtered photo. Retries stay on CartoonGAN at lower resolutions and never silently switch to an anime style. The upstream repository is MIT-licensed; retain attribution when redistributing the model. Training-data provenance is not separately documented upstream, so review it before commercial redistribution.
- AnimeGANv3 has a custom license (non-commercial terms). The project owner
  explicitly accepts this and handles licensing/monetization separately.
- Caching: workflow cache key `vta-models-v1-<os>-<hash of vta/animate.py>`.
  Change the key prefix when you add/change models. Checksums are verified on
  every load; a corrupt cache entry is removed and re-downloaded.

## Performance and limits

- Benchmarks from the spec on 4 vCPU: 512x512 ≈ 0.29 s/frame, 720x1280 ≈ 1.17 s/frame.
- A 52 s clip at 24 fps = 1,248 frames. That is roughly 25-45 minutes for the
  primary 720x1280 attempt on a 4 vCPU runner. The workflow timeout is 180
  minutes, which leaves room for one or two lower-res retries.
- Fallback attempts are faster: 576x1024 and 448x768 process fewer pixels.
- The pipeline is single-job by design; the `daily-video` concurrency group
  prevents two runs from editing state at once.
- Runner disk is ephemeral. No videos are committed; only the three state files
  are committed after a real run.

## Verified vs. not verified

**Automated tests (all run in CI, and locally for this change):**

- Unit tests: queue FIFO, seen dedupe, window selection, stock parsing/ranking/
  dedupe, style order/attempts, model checksum cache, quality gate (good clip,
  blank+silent clip, wrong format, 60 s+ clip, duration mismatch), upload
  dry-run/real request sequences with fake HTTP, release asset cleanup,
  pipeline state transitions and worker cleanup.
- Real E2E on `sample/sample.mp4` with the actual Hayao ONNX model: output is
  1080x1920 H.264/AAC, faststart, under 60 s, original audio correlation,
  anime frames differ from source, blank/silent checks pass, dry-run upload
  logs emitted, state untouched, worker directory removed.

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
| Anime attempt fails / job timeout | Model checksum mismatch: workflow re-downloads. Slow runner: lower `VTA_FPS` to 24, keep `VTA_ANIMATION_ATTEMPTS=3`, or choose a lighter style (`VTA_STYLE=hayao`) |
| Job succeeded in dry-run but no artifact | Artifacts are uploaded only when **no** real upload happened; check the run logs for `dry_run=0` |
| Scheduled/dispatch run skipped with `[DAILY_GUARD]` | Aaj ki IST date me real upload already ho chuka hai; ye expected hai, duplicate nahi hoga |
| Scheduled run sirf 10 s preview bana raha hai | `VTA_APPROVED=true` set karo, pehla video approve hone ke baad |

## License

Code in this repository has no separate license file yet. AnimeGANv3 model
files are governed by their own license; see **Model notes**.
