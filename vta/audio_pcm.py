"""Decode a source audio stream to mono PCM for analysis helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

ANALYSIS_SAMPLE_RATE = 16_000


class AudioError(RuntimeError):
    """Raised when audio cannot be decoded or extracted."""


def decode_audio_pcm(
    ffmpeg: str,
    source: str | Path,
    *,
    sample_rate: int = ANALYSIS_SAMPLE_RATE,
    timeout: int = 900,
) -> np.ndarray:
    """Decode the first audio stream of ``source`` to mono float32 PCM."""
    cmd = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(source),
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        completed = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioError(f"could not run ffmpeg to decode audio: {exc}") from exc
    if completed.returncode != 0:
        tail = completed.stderr.decode("utf-8", errors="replace").strip()[-400:]
        raise AudioError(f"ffmpeg could not decode audio: {tail}")
    if not completed.stdout:
        raise AudioError("source has no decodable audio samples")
    return np.frombuffer(completed.stdout, dtype="<i2").astype(np.float32) / 32768.0
