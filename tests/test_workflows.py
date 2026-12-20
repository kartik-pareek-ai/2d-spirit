import subprocess
from pathlib import Path

from vta.config import REPO_ROOT
from vta.queue import LinkQueue
from vta.upload import INSTAGRAM_SECRET_NAMES, YOUTUBE_SECRET_NAMES

DAILY = (REPO_ROOT / ".github" / "workflows" / "daily-video.yml").read_text(encoding="utf-8")
CI = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
AGENTS = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")


def test_daily_workflow_has_schedule_dispatch_and_permissions():
    assert "cron: \"30 20 * * *\"" in DAILY
    assert "30 12 * * *" not in DAILY
    assert "workflow_dispatch:" in DAILY
    assert "runs-on: ubuntu-latest" in DAILY
    assert "contents: write" in DAILY
    assert "concurrency:" in DAILY
    assert "cancel-in-progress: false" in DAILY
    assert "timeout-minutes: 180" in DAILY
    assert "source:" in DAILY and "dry_run:" in DAILY
    assert "options: [auto, queue, stock, sample]" in DAILY
    assert "style:" in DAILY and "smoothing:" in DAILY
    assert "preview_seconds:" in DAILY
    assert "options: [default, hayao, shinkai, jp_face, cartoon]" in DAILY
    assert "python -m vta.pipeline" in DAILY
    assert "--github-output" in DAILY


def test_daily_workflow_installs_pot_provider_and_uses_node():
    assert "Brainicism/bgutil-ytdlp-pot-provider" in DAILY
    assert "--branch 2.0.2" in DAILY
    assert "npm ci" in DAILY
    assert "npx tsc" in DAILY
    assert "POT_SERVER_HOME:" in DAILY
    assert "actions/setup-node@v4" in DAILY
    assert "actions/cache@v4" in DAILY
    assert "~/.cache/vta-models" in DAILY


def test_daily_workflow_passes_all_secret_and_variable_names():
    for name in (*YOUTUBE_SECRET_NAMES, *INSTAGRAM_SECRET_NAMES):
        assert f"secrets.{name}" in DAILY, f"{name} missing from daily workflow"
    for name in ("PEXELS_API_KEY", "PIXABAY_API_KEY", "YTDLP_COOKIES_B64", "COBALT_API_KEY"):
        assert f"secrets.{name}" in DAILY, f"{name} missing from daily workflow"
    assert "secrets.GITHUB_TOKEN" in DAILY
    for name in (
        "VTA_STYLE",
        "VTA_SMOOTHING",
        "YOUTUBE_PRIVACY_STATUS",
        "YTDLP_PLAYER_CLIENTS",
        "COBALT_API_URL",
        "IG_GRAPH_API_VERSION",
        "IG_GRAPH_BASE_URL",
        "VTA_APPROVED",
    ):
        assert f"vars.{name}" in DAILY, f"{name} missing from daily workflow"
    assert "DRY_RUN:" in DAILY
    assert "vars.VTA_APPROVED != 'true'" in DAILY
    assert "vars.VTA_APPROVED != 'true') && '10'" in DAILY
    assert "github.event.inputs.dry_run" in DAILY
    assert "github.event.inputs.style" in DAILY
    assert "github.event.inputs.smoothing" in DAILY
    assert "github.event.inputs.preview_seconds" in DAILY
    assert "github.event.inputs.dry_run == 'true'" in DAILY
    assert "github.event.inputs.dry_run == 'true' || vars.VTA_APPROVED != 'true') && '10'" in DAILY
    assert "github.event.inputs.preview_seconds != ''" in DAILY
    assert "VTA_WINDOW_SECONDS:" in DAILY
    assert "VTA_WINDOW_MIN_SECONDS:" in DAILY
    assert "VTA_WINDOW_MAX_SECONDS:" in DAILY


def test_daily_workflow_artifact_state_commit_and_cleanup_guards():
    assert "if: success() && steps.run.outputs.dry_run == '1' && steps.run.outputs.skipped != '1'" in DAILY
    assert "actions/upload-artifact@v4" in DAILY
    assert "if: always() && !cancelled() && steps.run.outputs.state_dirty == '1'" in DAILY
    assert "git add queue/links.txt state/seen.json state/upload_log.jsonl" in DAILY
    assert "git pull --rebase origin main && git push origin HEAD:main" in DAILY
    assert "if: always()" in DAILY
    assert "rm -rf build tools dist" in DAILY


def test_ci_workflow_runs_unit_and_real_sample_e2e():
    assert "pull_request:" in CI
    assert "branches: [main]" in CI
    assert "workflow_dispatch:" in CI
    assert "permissions:" in CI and "contents: read" in CI
    assert 'pytest -q -m "not e2e"' in CI
    assert "pytest -q -m e2e -s" in CI
    assert 'DRY_RUN: "1"' in CI
    assert "ffmpeg" in CI
    assert "~/.cache/vta-models" in CI


def test_readme_and_agents_document_all_secret_names_and_setup():
    for doc_name, doc in (("README.md", README), ("AGENTS.md", AGENTS)):
        for name in (
            *YOUTUBE_SECRET_NAMES,
            *INSTAGRAM_SECRET_NAMES,
            "PEXELS_API_KEY",
            "PIXABAY_API_KEY",
            "YTDLP_COOKIES_B64",
            "GITHUB_TOKEN",
        ):
            assert name in doc, f"{name} missing from {doc_name}"
    assert "GitHub Actions" in README and "queue/links.txt" in README
    assert "workflow_dispatch" in README or "Run workflow" in README
    assert "DRY_RUN" in README and "--source sample" in README
    assert "Not verifiable without the real credentials" in README
    assert "faceless-channel" in AGENTS and "webmango" in AGENTS


def test_repo_queue_is_valid_and_contains_no_active_links():
    queue = LinkQueue(REPO_ROOT / "queue" / "links.txt")
    assert queue.links() == []
    text = (REPO_ROOT / "queue" / "links.txt").read_text(encoding="utf-8")
    assert text.startswith("#")
    for line in text.splitlines():
        stripped = line.strip()
        assert not stripped or stripped.startswith("#"), "template queue must not ship active links"


def test_state_files_are_clean_templates():
    assert '"keys": []' in (REPO_ROOT / "state" / "seen.json").read_text(encoding="utf-8")
    assert (REPO_ROOT / "state" / "upload_log.jsonl").read_text(encoding="utf-8").strip() == ""


def test_sample_fixture_is_committed_and_not_empty():
    sample = REPO_ROOT / "sample" / "sample.mp4"
    assert sample.exists()
    assert sample.stat().st_size > 10_000


def test_cloudflare_worker_files_and_config():
    root = REPO_ROOT / "cloudflare-scheduler"
    wrangler = (root / "wrangler.toml").read_text(encoding="utf-8")
    worker = (root / "src" / "index.mjs").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert 'name = "moksh-daily-dispatch"' in wrangler
    assert 'main = "src/index.mjs"' in wrangler
    assert 'crons = ["*/5 20-22 * * *"]' in wrangler
    assert 'GITHUB_REPO = "video-to-anime"' in wrangler
    assert 'GITHUB_WORKFLOW = "daily-video.yml"' in wrangler
    assert "PRIMARY_HOUR_UTC = 20" in worker
    assert "PRIMARY_MINUTE_UTC = 30" in worker
    assert "MAX_RUNS_PER_DAY = 3" in worker
    assert "inputs: WORKFLOW_INPUTS" in worker
    assert "GITHUB_TOKEN" in worker and "GITHUB_TOKEN" in readme
    assert "npx wrangler deploy" in readme
    assert "npx wrangler secret put GITHUB_TOKEN" in readme
    assert "npx wrangler triggers list" in readme


def test_cloudflare_worker_node_tests_pass():
    root = REPO_ROOT / "cloudflare-scheduler"
    completed = subprocess.run(
        ["node", "--test", str(root / "test" / "worker.test.mjs")],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
