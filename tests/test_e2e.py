from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from datetime import date
from pathlib import Path

import cv2
import numpy as np
import pytest

from vta.config import REPO_ROOT, Settings
from vta.logging_utils import setup_logging
from vta.media import probe_media
from vta.pipeline import run_pipeline


@pytest.mark.e2e
def test_sample_clip_end_to_end_dry_run(tmp_path: Path, caplog):
    """Real download/copy/repost dry-run on the bundled sample."""
    setup_logging(logging.INFO)
    caplog.set_level(logging.INFO, logger="vta")
    sample = REPO_ROOT / "sample" / "sample.mp4"
    assert sample.exists(), "bundled sample/sample.mp4 must exist"

    models_dir = Path(os.environ.get("VTA_MODELS_DIR", str(Path.home() / ".cache" / "vta-models")))
    queue_file = tmp_path / "queue" / "links.txt"
    queue_file.parent.mkdir(parents=True, exist_ok=True)
    queue_file.write_text("# empty queue for the e2e sample\n", encoding="utf-8")
    settings = Settings(
        queue_file=queue_file,
        seen_file=tmp_path / "state" / "seen.json",
        upload_log_file=tmp_path / "state" / "upload_log.jsonl",
        build_dir=tmp_path / "build",
        dist_dir=tmp_path / "dist",
        models_dir=models_dir,
        ffmpeg=os.environ.get("VTA_FFMPEG", "ffmpeg"),
        ffprobe=os.environ.get("VTA_FFPROBE", "ffprobe"),
        dry_run=True,
    )

    started = time.monotonic()
    result = run_pipeline(settings, source_mode="sample", day=date(2026, 12, 19), env={})
    elapsed = time.monotonic() - started

    final = result.final_path
    assert final.exists() and final.name == "anime.mp4"
    assert result.mode == "sample"
    assert result.effective_dry_run is True
    assert result.state_dirty is False
    assert result.gate is None

    info = probe_media(final, settings.ffprobe)
    source_info = probe_media(sample, settings.ffprobe)
    assert info.has_video and info.has_audio
    assert info.video_codec == source_info.video_codec
    assert info.audio_codec == source_info.audio_codec
    assert (info.width, info.height) == (source_info.width, source_info.height)
    assert info.duration == pytest.approx(source_info.duration, abs=0.1)

    assert [u.platform for u in result.uploads] == ["youtube", "instagram"]
    assert [u.status for u in result.uploads] == ["dry_run", "dry_run"]
    assert not settings.seen_file.exists()
    assert not settings.upload_log_file.exists()
    assert queue_file.read_text(encoding="utf-8") == "# empty queue for the e2e sample\n"
    assert "[DRY_RUN] YouTube" in caplog.text and "[DRY_RUN] Instagram" in caplog.text
    assert list(settings.build_dir.glob("vta-*")) == []

    assert elapsed < 3600

    report = {
        "check": "bundled sample -> repost as-is dry run",
        "elapsed_seconds": round(elapsed, 2),
        "ffprobe": info.as_dict(),
        "source_probe": source_info.as_dict(),
        "uploads": [upload.as_dict() for upload in result.uploads],
    }
    (final.parent / "e2e_verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("E2E_VERIFICATION " + json.dumps(report, ensure_ascii=False))