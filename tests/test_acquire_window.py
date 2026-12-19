"""Integration test for long-input handling: audio first, active window, exact cut."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from vta.acquire import SourceItem, acquire
from vta.audio_window import extract_audio_window
from vta.media import probe_media


def test_long_local_input_selects_active_window_and_extracts_exact_audio(settings, tmp_path: Path):
    clip = tmp_path / "long.mp4"
    duration = 62.0
    # Only 46-56 s is loud. A 52 s window that covers it must start after 0 s
    # and before 46 s, and must end at or before the 62 s source end.
    audio_expr = (
        "(0.35*sin(2*PI*440*t)+0.15*sin(2*PI*880*t))"
        "*(0.6+0.4*sin(2*PI*2*t))*between(t,46,56)"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=128x224:rate=12:duration={duration:.3f}",
        "-f",
        "lavfi",
        "-i",
        f"aevalsrc=exprs='{audio_expr}':s=48000:d={duration:.3f}",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "32",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-t",
        f"{duration:.3f}",
        "-movflags",
        "+faststart",
        str(clip),
    ]
    completed = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")[-600:]

    source = SourceItem(
        key="local:long.mp4",
        kind="local",
        url=str(clip),
        download_url=str(clip),
        label="long",
    )
    acquired = acquire(source, tmp_path / "work", settings, env={})

    assert acquired.method == "local"
    assert 50.0 <= acquired.duration <= 55.0
    assert acquired.duration < 60.0
    assert 0.0 < acquired.audio_start <= 46.0
    assert acquired.audio_start + acquired.duration >= 56.0 - 0.01
    assert acquired.audio_start + acquired.duration <= duration + 0.01
    assert acquired.audio_start == acquired.video_trim_start
    assert acquired.window.score > 0.0

    wav = extract_audio_window(
        settings.ffmpeg,
        acquired.audio_path,
        tmp_path / "work" / "window.wav",
        acquired.audio_start,
        acquired.duration,
    )
    wav_info = probe_media(wav, settings.ffprobe)
    assert wav_info.has_audio and not wav_info.has_video
    assert wav_info.audio_codec == "pcm_s16le"
    assert wav_info.audio_channels == 2
    assert wav_info.audio_sample_rate == 48000
    assert wav_info.duration == pytest.approx(acquired.duration, abs=0.15)
