# AGENTS.md — Video to Anime

Guidance for coding agents working in `kartik-pareek-ai/video-to-anime`.

## Scope and hard rules

- This repo is standalone. **Do not touch** `kartik-pareek-ai/faceless-channel`
  or `kartik-pareek-ai/webmango` (code, secrets, workflows, state).
- Never commit secrets, cookies, tokens, `.env` files, rendered videos or build
  output. Secret **names** are documented in `README.md`; values only live in
  GitHub Actions secrets.
- Do not ask the user to paste secret values in chat. Point them to
  **Settings → Secrets and variables → Actions**.
- Do not edit `state/upload_log.jsonl`, `state/seen.json` or `queue/links.txt`
  during tests; tests must use temp paths. `pytest` creates all fixtures under
  `tmp_path`.
- Never remove the real-model E2E test or weaken its assertions to make CI pass.

## Git / PR workflow

- Work on `feat/<short-desc>`, `fix/<short-desc>` or `chore/<short-desc>`
  branches. Do not work directly on `main`.
- Commits use conventional style: `feat:`, `fix:`, `chore:`, `docs:`, `test:`.
- Use `gh` for GitHub operations when it is authenticated:
  `gh pr create`, `gh pr view <N> --comments`, `gh pr checks <N>`,
  `gh api repos/{owner}/{repo}/pulls/{N}/comments`, `gh pr merge`.
- Before committing run the project's own checks (see **Verify** below).
- Never force-push. Merge PRs only after CI is green (or explain clearly why
  checks could not run).

## Architecture invariants

- **Queue is FIFO.** `queue/links.txt` = one `http(s)` URL per line; blank lines
  and `#` comments are ignored. LinkQueue raises on invalid lines.
- **State changes only after real success.** `DRY_RUN=1`, no complete platform
  credentials, or a local/sample source must never touch `queue/links.txt`,
  `seen.json` or `upload_log.jsonl`. `_state_mode()` in `vta/pipeline.py` is the
  single source of truth.
- **One real upload per IST day.** Before a real run, `run_pipeline()` checks
  `upload_log.jsonl` for a real upload on today's IST date. If found, it raises
  `DailyGuardSkip`; the CLI exits 0 and writes `skipped=1`. Dry-run previews are
  not blocked. IST is UTC+05:30, so the 20:30 UTC cron belongs to the next IST
  date.
- **First-video approval gate.** `VTA_APPROVED` defaults to false. Unless
  `vars.VTA_APPROVED == 'true'`, `daily-video.yml` forces `DRY_RUN=1` and a 10 s
  preview. Do not enable the workflow or set the variable before Kartik approves
  the first video.
- **Upload log must not retain processed queue URLs.** `_source_for_log()`
  replaces them with `(removed after processing)`.
- **Failed queue source stays at the head.** Stock failures try the next
  candidate (up to `VTA_STOCK_ATTEMPTS`). An upload failure keeps the queue link
  unless the other platform already published, in which case the source counts
  as used to avoid duplicates and the run still fails.
- **Window rules.** Inputs `<= 55 s` are used whole (capped at 55 s); longer
  inputs get one window of `VTA_WINDOW_SECONDS` (default 52 s, must be within
  50-55 s, hard-capped below 60 s). Window selection uses audio loudness only.
  Dry-run review previews default to 10 s; `preview_seconds` overrides it.
- **Audio is original.** No text-to-speech, no voice replacement. The final mux
  cuts the original audio window and re-encodes to AAC (`aresample` is not used).
- **Output contract.** 1080x1920, H.264 High yuv420p, AAC 48 kHz stereo,
  `+faststart`, duration in `[VTA_MIN_OUTPUT_SECONDS, 60 s)` and within 0.25 s
  of the selected window, non-silent audio, non-blank frames.
- **AnimeGANv3 inputs are NHWC** `[1, H, W, 3]` in `[-1, 1]`; both dimensions
  must be multiples of 16. Lower-res attempts are 576x1024 and 448x768.
  Existing anime attempts remain primary → same-style retry → next-style fallback.
  CartoonGAN uses NCHW BGR in `[-1, 1]`; cartoon retries stay on that model at
  lower resolutions and must never fall back to an anime model. All model files
  are SHA-256 verified; a mismatch forces re-download.
- **Temporary public asset for Instagram** is a GitHub prerelease asset created
  in `GitHubReleaseStore.create_and_upload`; it must be deleted in a `finally`
  block even when publishing fails. Never leave a public release behind.
- **Dry-run must not require network.** Upload functions return dry-run before
  any HTTP call. Do not add network-dependent work to metadata building.
- **No secrets in logs.** All Graph API tokens go in `Authorization` headers,
  never query params. yt-dlp/Google tokens are only in request bodies/headers.
  Errors truncate response bodies; URLs are stripped of query strings before
  logging.

## Module map

| Module | Responsibility |
| --- | --- |
| `vta/config.py` | `Settings` dataclass, env parsing, output constants |
| `vta/queue.py`, `vta/seen.py`, `vta/fsutil.py` | FIFO queue, seen.json, atomic writes |
| `vta/audio_window.py` | `choose_window()` pure logic, PCM decode, WAV cut |
| `vta/acquire.py` | `SourceItem`, `AcquiredMedia`, local/stock/queue acquisition, yt-dlp+POT, cobalt, direct chain |
| `vta/stock.py` | Pexels/Pixabay parsing, fetch, filter, rank |
| `vta/media.py` | ffprobe, preprocess, mux, quality gate, audio correlation |
| `vta/animate.py` | `STYLES`, `pick_style_order`, `plan_animation_attempts`, `ensure_model`, `AnimeStylizer`, `CartoonStylizer`, `animate_with_fallback` |
| `vta/upload.py` | Metadata, YouTube resumable, Instagram Reels, `upload_all`, dry-run |
| `vta/release_store.py` | Temporary GitHub release asset create/upload/delete |
| `vta/pipeline.py` | `run_pipeline`, state transitions, CLI |

## Verify

```bash
# Local setup (Python 3.12; ffmpeg/ffprobe must be on PATH)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# Fast unit tests (95 tests, no network, ~15 s)
pytest -q -m "not e2e"

# Real end-to-end sample, real AnimeGANv3 ONNX, dry-run uploads (~1-3 min)
DRY_RUN=1 pytest -q -m e2e -s

# Full CI equivalent
DRY_RUN=1 pytest -q
```

Model cache: `~/.cache/vta-models` (override with `VTA_MODELS_DIR`). CI caches
this path with key `vta-models-v1-<os>-<hashFiles('vta/animate.py')>`. Bump the
key prefix after adding/removing model files. On a fresh machine with network
access, the E2E test downloads and checksum-verifies the Hayao model.

## CI and daily workflow

- `.github/workflows/ci.yml`: on `pull_request`, `push` to `main`,
  `workflow_dispatch`. Runs unit tests, then the real sample E2E with
  `DRY_RUN=1`. Job timeout 45 min.
- `.github/workflows/daily-video.yml`: cron `30 20 * * *` (20:30 UTC = 02:00
  IST next day) and `workflow_dispatch` (`source`: auto/queue/stock/sample;
  `dry_run`: false/true). `VTA_APPROVED != 'true'` forces dry-run with a 10 s
  window. Builds the bgutil POT provider tag `2.0.2` in script mode, sets
  `POT_SERVER_HOME`, caches models, runs `python3 -m vta.pipeline`, uploads the
  dry-run artifact when `dry_run=1`, commits the three state files when
  `state_dirty=1`, and deletes `build/`, `tools/`, `dist/` at the end.
- Required workflow permissions: `contents: write` for state push and release
  assets. Repo Actions settings must allow read/write workflow permissions.

## Secrets and variables

Documented with setup steps in `README.md`. Secret names (never values):

- `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REFRESH_TOKEN`
- `INSTAGRAM_BUSINESS_ACCOUNT_ID`, `INSTAGRAM_ACCESS_TOKEN`
- `PEXELS_API_KEY`, `PIXABAY_API_KEY`
- Optional: `YTDLP_COOKIES_B64` (or `YTDLP_COOKIES`), `COBALT_API_KEY`
- Automatic: `GITHUB_TOKEN` (not a user-managed secret)

Repository variables: `VTA_STYLE`, `VTA_SMOOTHING`, `VTA_APPROVED` (default
false), `YOUTUBE_PRIVACY_STATUS`, `YTDLP_PLAYER_CLIENTS`, `COBALT_API_URL`,
`IG_GRAPH_API_VERSION`, `IG_GRAPH_BASE_URL`.

Cloudflare Worker fallback lives in `cloudflare-scheduler/` (`moksh-daily-dispatch`,
cron `*/5 20-22 * * *`). It uses only the `GITHUB_TOKEN` Worker secret and
GitHub Actions `workflow_dispatch` with `source=auto`, `dry_run=false`. Do not
commit a token or deploy it without Kartik's Cloudflare login and PAT.

When adding a secret, env var or repo variable, update **all** of:
`README.md` (setup + env table), this file if it affects invariants,
`.github/workflows/daily-video.yml`, `vta/config.py` or `vta/upload.py`, and
`tests/test_workflows.py` where relevant.

## Common changes

- **New anime style:** add a `StyleSpec` with filename/URL/SHA-256 to `STYLES`
  in `vta/animate.py`, append to `STYLE_ORDER`, update `README.md` model table
  and tests. Do not hardcode host-specific download logic elsewhere.
- **Change window length:** set `VTA_WINDOW_SECONDS` (must stay in 50-55 s) or
  change `vta/config.py` defaults; update `tests/test_audio_window.py` and README.
- **Change stock ranking:** edit `_file_rank`/`_candidate_rank` in
  `vta/stock.py`; keep tests for portrait/HD preference and seen filtering.
- **Change state policy:** edit `run_pipeline()`/`_state_mode()` in
  `vta/pipeline.py` and update `tests/test_pipeline_state.py` first.
- **Upload API changes:** keep the no-network dry-run path and release cleanup
  `finally`; update `tests/test_upload.py` fake HTTP tests. Real API details can
  only be fully verified with credentials, so state that clearly in the PR.

## Branch/PR checklist

- [ ] Branch name is `feat/...`, `fix/...`, or `chore/...`
- [ ] `pytest -q -m "not e2e"` passes locally
- [ ] `pytest -q -m e2e -s` passes locally for media/animation/pipeline changes
- [ ] CI is green on the PR
- [ ] README/AGENTS updated if behavior, secrets or setup changed
- [ ] No secrets, cookies, videos, build artifacts or temp files staged
- [ ] PR description lists what was verified and what still needs real credentials
