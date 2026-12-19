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
from vta.media import audio_correlation, check_faststart, probe_media
from vta.pipeline import run_pipeline


def _grab_frame(ffmpeg: str, video: Path, timestamp: float, output: Path) -> np.ndarray:
    completed = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{timestamp:.3f}",
            "-i",
            str(video),
            "-frames:v",
            "1",
            str(output),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")[-500:]
    image = cv2.imread(str(output))
    assert image is not None, f"could not read frame from {video}"
    return image


@pytest.mark.e2e
def test_sample_clip_end_to_end_dry_run(tmp_path: Path, caplog):
    """Real download/cut/anime/mux/quality-gate/upload dry-run on the bundled sample."""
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
        style="hayao",
        threads=4,
    )

    started = time.monotonic()
    result = run_pipeline(settings, source_mode="sample", day=date(2026, 12, 19), env={})
    elapsed = time.monotonic() - started

    final = result.final_path
    assert final.exists() and final.name == "anime.mp4"
    assert result.mode == "sample"
    assert result.effective_dry_run is True
    assert result.state_dirty is False
    assert result.animation is not None
    assert result.animation.style == "hayao"
    assert result.animation.width == 720 and result.animation.height == 1280
    assert result.animation.frames == 24  # 1.0 s sample at 24 fps
    assert result.animation.attempts_failed == 0

    gate = result.gate
    assert gate is not None and gate.ok, gate.errors if gate else "no gate result"
    assert all(gate.checks.values())

    info = probe_media(final, settings.ffprobe)
    source_info = probe_media(sample, settings.ffprobe)
    assert info.has_video and info.has_audio
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert (info.width, info.height) == (1080, 1920)
    assert info.pix_fmt == "yuv420p"
    assert info.fps == pytest.approx(24.0, abs=0.05)
    assert info.audio_channels == 2
    assert info.audio_sample_rate == 48000
    assert settings.min_output_seconds <= info.duration < 60.0
    assert info.duration == pytest.approx(1.0, abs=0.25)
    assert abs(info.duration - source_info.duration) <= 0.25
    assert check_faststart(final) is True
    assert info.size_bytes > 20_000

    # The final audio must be the original audio window (AAC re-encode, not new audio).
    correlation = audio_correlation(settings, sample, final, start=0.0, max_seconds=0.9)
    assert correlation > 0.95, f"original audio correlation too low: {correlation:.4f}"

    # Real anime frames: output must visibly differ from the source frames and have detail.
    source_frame = _grab_frame(settings.ffmpeg, sample, 0.5, tmp_path / "source_frame.png")
    anime_frame = _grab_frame(settings.ffmpeg, final, 0.5, tmp_path / "anime_frame.png")
    assert anime_frame.shape[:2] == (1920, 1080)
    source_small = cv2.resize(source_frame, (180, 320), interpolation=cv2.INTER_AREA).astype(np.float32)
    anime_small = cv2.resize(anime_frame, (180, 320), interpolation=cv2.INTER_AREA).astype(np.float32)
    mean_abs_diff = float(np.mean(np.abs(source_small - anime_small)))
    anime_gray = cv2.cvtColor(anime_frame, cv2.COLOR_BGR2GRAY)
    anime_std = float(anime_gray.std())
    anime_lap_var = float(cv2.Laplacian(anime_gray, cv2.CV_64F).var())
    assert mean_abs_diff > 8.0, f"anime frame looks identical to source (diff={mean_abs_diff:.2f})"
    assert anime_std > 10.0, f"anime frame looks blank (std={anime_std:.2f})"
    assert anime_lap_var > 10.0

    # Uploads are dry-run and no repo state was mutated.
    assert [u.platform for u in result.uploads] == ["youtube", "instagram"]
    assert [u.status for u in result.uploads] == ["dry_run", "dry_run"]
    assert not settings.seen_file.exists()
    assert not settings.upload_log_file.exists()
    assert queue_file.read_text(encoding="utf-8") == "# empty queue for the e2e sample\n"
    assert "[DRY_RUN] YouTube" in caplog.text and "[DRY_RUN] Instagram" in caplog.text
    assert "Original audio, stylized with AnimeGANv3" in result.metadata.description
    # Temporary worker directory was removed.
    assert list(settings.build_dir.glob("vta-*")) == []

    preview = np.hstack(
        [
            cv2.resize(source_frame, (540, 960), interpolation=cv2.INTER_AREA),
            cv2.resize(anime_frame, (540, 960), interpolation=cv2.INTER_AREA),
        ]
    )
    cv2.imwrite(str(final.parent / "e2e_preview.jpg"), preview)
    report = {
        "check": "bundled 1.0 s sample -> real AnimeGANv3 Hayao -> 1080x1920 H.264/AAC dry run",
        "elapsed_seconds": round(elapsed, 2),
        "ffprobe": info.as_dict(),
        "source_probe": source_info.as_dict(),
        "quality_gate": gate.as_dict(),
        "audio_correlation_vs_source": round(correlation, 5),
        "anime_frame_mean_abs_diff_vs_source": round(mean_abs_diff, 3),
        "anime_frame_gray_std": round(anime_std, 2),
        "anime_frame_laplacian_var": round(anime_lap_var, 2),
        "animation": result.animation.as_dict(),
        "acquisition": result.acquired.as_dict() if result.acquired else None,
        "uploads": [upload.as_dict() for upload in result.uploads],
    }
    (final.parent / "e2e_verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("E2E_VERIFICATION " + json.dumps(report, ensure_ascii=False))
    assert elapsed < 3600  # sanity guard; the GitHub job timeout is the real limit
