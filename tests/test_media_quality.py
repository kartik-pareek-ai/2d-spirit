from pathlib import Path

import pytest

from vta.media import (
    QualityGateError,
    audio_correlation,
    audio_volume_db,
    check_faststart,
    probe_media,
    quality_gate,
)


def test_probe_reads_video_and_audio_streams(make_clip, settings):
    clip = make_clip(Path(settings.build_dir) / "probe.mp4", duration=1.5, width=360, height=640)
    info = probe_media(clip, settings.ffprobe)
    assert info.has_video and info.has_audio
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert info.width == 360 and info.height == 640
    assert info.fps == pytest.approx(24.0, abs=0.1)
    assert info.audio_channels == 2
    assert info.duration == pytest.approx(1.5, abs=0.15)


def test_quality_gate_passes_valid_clip(make_clip, settings, tmp_path):
    clip = make_clip(tmp_path / "good.mp4", duration=2.0, width=1080, height=1920)
    gate = quality_gate(settings, clip, 2.0, workdir=tmp_path / "gate")
    assert gate.ok, gate.errors
    assert all(gate.checks.values())
    assert gate.info["width"] == 1080 and gate.info["height"] == 1920
    assert gate.info["video_codec"] == "h264"
    assert gate.info["audio_codec"] == "aac"
    assert gate.info["faststart"] is True
    assert gate.info["duration"] < 60.0
    assert gate.info["duration_delta"] <= 0.25
    assert gate.info["audio_max_db"] > -50.0
    assert gate.info["frame_count_sampled"] >= 3


def test_quality_gate_rejects_blank_and_silent_clip(make_clip, settings, tmp_path):
    clip = make_clip(
        tmp_path / "blank_silent.mp4",
        duration=2.0,
        width=1080,
        height=1920,
        blank=True,
        audio=True,
        silent=True,
    )
    gate = quality_gate(settings, clip, 2.0, workdir=tmp_path / "gate")
    assert not gate.ok
    assert gate.checks["frames_not_blank"] is False
    assert gate.checks["audio_not_silent"] is False
    assert gate.checks["has_audio"] is True  # the stream exists, but it is silent
    assert any("blank" in error for error in gate.errors)
    assert any("silent" in error for error in gate.errors)


def test_quality_gate_rejects_wrong_resolution_and_missing_audio(make_clip, settings, tmp_path):
    clip = make_clip(
        tmp_path / "small_no_audio.mp4",
        duration=2.0,
        width=360,
        height=640,
        audio=False,
        faststart=False,
    )
    gate = quality_gate(settings, clip, 2.0, workdir=tmp_path / "gate")
    assert not gate.ok
    assert gate.checks["resolution_1080x1920"] is False
    assert gate.checks["has_audio"] is False
    assert gate.checks["audio_codec_aac"] is False
    assert gate.checks["faststart"] is False
    assert gate.checks["video_codec_h264"] is True


def test_quality_gate_rejects_60_seconds_or_more(make_clip, settings, tmp_path):
    clip = make_clip(
        tmp_path / "long.mp4",
        duration=60.3,
        width=180,
        height=320,
        preset="ultrafast",
    )
    gate = quality_gate(settings, clip, 60.3, workdir=tmp_path / "gate")
    assert not gate.ok
    assert gate.checks["duration_under_60s"] is False
    assert gate.checks["duration_le_max"] is False
    assert any("must be in" in error for error in gate.errors)


def test_quality_gate_rejects_duration_mismatch(make_clip, settings, tmp_path):
    clip = make_clip(tmp_path / "short.mp4", duration=2.0, width=1080, height=1920)
    gate = quality_gate(settings, clip, 5.0, workdir=tmp_path / "gate")
    assert not gate.ok
    assert gate.checks["duration_matches_expected"] is False
    assert gate.checks["duration_under_60s"] is True


def test_quality_gate_rejects_missing_file(settings, tmp_path):
    gate = quality_gate(settings, tmp_path / "missing.mp4", 2.0)
    assert not gate.ok
    assert gate.checks["probe"] is False


def test_faststart_flag_detects_layout(make_clip, settings, tmp_path):
    fast = make_clip(tmp_path / "fast.mp4", duration=1.0, width=360, height=640, faststart=True)
    slow = make_clip(tmp_path / "slow.mp4", duration=1.0, width=360, height=640, faststart=False)
    assert check_faststart(fast) is True
    assert check_faststart(slow) is False


def test_audio_volume_and_correlation_show_original_audio(make_clip, settings, tmp_path):
    source = make_clip(tmp_path / "source.mp4", duration=2.0, width=360, height=640)
    # Remux the same source with faststart; audio content is unchanged (AAC re-encode).
    copy = tmp_path / "copy.mp4"
    import subprocess

    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error", "-i", str(source),
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(copy),
        ],
        check=True,
    )
    mean_db, max_db = audio_volume_db(settings, source)
    assert mean_db is not None and max_db is not None and max_db > -50.0
    assert audio_correlation(settings, source, copy, start=0.0, max_seconds=1.8) > 0.9

    other = make_clip(tmp_path / "other.mp4", duration=2.0, width=360, height=640, blank=True)
    # A blank clip still has the same 440 Hz tone; correlation is high for the
    # audio, proving this helper measures audio rather than video.
    assert audio_correlation(settings, source, other, start=0.0, max_seconds=1.8) > 0.9
