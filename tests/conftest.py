from __future__ import annotations

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vta.config import Settings  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _ensure_sample_fixture() -> None:
    """Reassemble the committed sample fixture from base64 chunks when needed."""
    sample = ROOT / "sample" / "sample.mp4"
    if sample.is_file() and sample.stat().st_size > 10_000:
        return
    chunks = sorted((ROOT / "sample" / "chunks").glob("*.b64"))
    if not chunks:
        return
    payload = "".join(path.read_text(encoding="utf-8") for path in chunks)
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_bytes(base64.b64decode("".join(payload.split())))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Isolated settings; models use the real cache so CI can reuse them."""
    models_dir = Path(os.environ.get("VTA_MODELS_DIR", str(Path.home() / ".cache" / "vta-models")))
    return Settings(
        queue_file=tmp_path / "queue" / "links.txt",
        seen_file=tmp_path / "state" / "seen.json",
        upload_log_file=tmp_path / "state" / "upload_log.jsonl",
        uploaded_log_file=tmp_path / "state" / "uploaded.jsonl",
        build_dir=tmp_path / "build",
        dist_dir=tmp_path / "dist",
        models_dir=models_dir,
        ffmpeg=os.environ.get("VTA_FFMPEG", "ffmpeg"),
        ffprobe=os.environ.get("VTA_FFPROBE", "ffprobe"),
        dry_run=True,
    )


@pytest.fixture
def make_clip():
    """Create small synthetic MP4 clips with ffmpeg lavfi sources."""

    def _make(
        path: Path,
        *,
        duration: float = 2.0,
        width: int = 1080,
        height: int = 1920,
        fps: int = 24,
        audio: bool = True,
        silent: bool = False,
        blank: bool = False,
        faststart: bool = True,
        preset: str = "ultrafast",
    ) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if blank:
            video_src = f"color=c=black:size={width}x{height}:rate={fps}:duration={duration:.3f}"
        else:
            video_src = f"testsrc2=size={width}x{height}:rate={fps}:duration={duration:.3f}"
        cmd = ["ffmpeg", "-y", "-nostdin", "-v", "error", "-f", "lavfi", "-i", video_src]
        if audio:
            if silent:
                audio_src = f"anullsrc=r=48000:cl=stereo:d={duration:.3f}"
            else:
                audio_src = f"sine=frequency=440:sample_rate=48000:duration={duration:.3f}"
            cmd += ["-f", "lavfi", "-i", audio_src, "-map", "0:v:0", "-map", "1:a:0"]
            cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
        else:
            cmd += ["-map", "0:v:0", "-an"]
        cmd += ["-c:v", "libx264", "-preset", preset, "-crf", "28", "-pix_fmt", "yuv420p"]
        if faststart:
            cmd += ["-movflags", "+faststart"]
        cmd += ["-t", f"{duration:.3f}", str(path)]
        completed = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if completed.returncode != 0:
            raise AssertionError(
                "ffmpeg fixture creation failed: " + completed.stderr.decode("utf-8", errors="replace")[-800:]
            )
        return path

    return _make
