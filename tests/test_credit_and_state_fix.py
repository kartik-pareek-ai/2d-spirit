"""Regression tests for duplicate uploads and the stray credit line."""

from pathlib import Path
from types import SimpleNamespace

from vta import pipeline
from vta.acquire import SourceItem
from vta.upload import build_metadata


def test_cli_reports_state_dirty_after_real_upload(tmp_path: Path, monkeypatch):
    output = tmp_path / "github-output.txt"
    result = SimpleNamespace(
        effective_dry_run=False,
        state_dirty=True,
        final_path=tmp_path / "anime.mp4",
        as_report=lambda: {"ok": True},
        uploads=[],
    )
    monkeypatch.setattr(pipeline, "run_pipeline", lambda *a, **k: result)
    code = pipeline.main(["--source", "auto", "--github-output", str(output)])
    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in output.read_text(encoding="utf-8").splitlines()
    )
    assert values["state_dirty"] == "1"
    assert values["dry_run"] == "0"


def test_build_metadata_ignores_ytdlp_placeholder_credit_line():
    backup = SourceItem(
        key="url:reel",
        kind="backup",
        url="https://www.instagram.com/reel/x/",
        credit="Credit: @twistverse.studio",
        title="Video by twistverse.studio",
        description="Video by twistverse.studio",
    )
    meta = build_metadata(backup, 30.0)
    assert meta.title == "Anime Short"
    assert "Anime Style Edit #Shorts" not in meta.title
    assert "Video by twistverse.studio" not in meta.description
    assert meta.caption.startswith("Anime Short")
    assert "Anime Style Edit #Shorts" not in meta.caption
    assert "Video by twistverse.studio" not in meta.caption
    assert "#shorts #reels" not in meta.caption
    assert meta.caption.rstrip().endswith("Credit: @twistverse.studio")
    assert meta.caption.count("Credit:") == 1
