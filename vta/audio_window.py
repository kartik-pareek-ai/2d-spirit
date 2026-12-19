"""Pick an active 50-55 s window from long inputs, using only the audio track."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .config import WINDOW_MAX_SECONDS, WINDOW_MIN_SECONDS, WINDOW_TARGET_SECONDS

ANALYSIS_SAMPLE_RATE = 16_000
OUTPUT_SAMPLE_RATE = 48_000
OUTPUT_CHANNELS = 2
HOP_SECONDS = 0.25
SMOOTH_SECONDS = 2.0


class AudioError(RuntimeError):
    """Raised when audio cannot be decoded or extracted."""


@dataclass(frozen=True)
class Window:
    start: float
    duration: float
    score: float = 0.0

    @property
    def end(self) -> float:
        return self.start + self.duration


def choose_window(
    pcm: np.ndarray,
    sample_rate: int,
    duration: float,
    *,
    target: float = WINDOW_TARGET_SECONDS,
    minimum: float = WINDOW_MIN_SECONDS,
    maximum: float = WINDOW_MAX_SECONDS,
) -> Window:
    """Choose the most active window from mono float PCM.

    Short inputs (``<= maximum``) are used whole, capped at ``maximum``.
    Longer inputs get a single window of ``target`` seconds (clamped to
    ``[minimum, maximum]``) that maximises smoothed loudness activity.
    Silent or unusable audio falls back to the first window.
    """
    if duration <= 0:
        raise ValueError("duration must be positive")
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    if not (minimum <= target <= maximum):
        raise ValueError("target must be between minimum and maximum")
    if maximum >= 60.0:
        raise ValueError("maximum window must stay under 60 seconds")

    if duration <= maximum:
        return Window(start=0.0, duration=float(duration), score=0.0)

    window_len = min(maximum, max(minimum, target))
    pcm = np.asarray(pcm, dtype=np.float32).reshape(-1)
    usable_duration = len(pcm) / float(sample_rate)
    if usable_duration <= 0:
        return Window(start=0.0, duration=window_len, score=0.0)
    if duration > usable_duration:
        # Probe and decoded audio usually agree; trust the decoded length.
        duration = usable_duration
        if duration <= maximum:
            return Window(start=0.0, duration=float(duration), score=0.0)

    hop = max(1, int(round(HOP_SECONDS * sample_rate)))
    bin_count = len(pcm) // hop
    if bin_count < 2:
        return Window(start=0.0, duration=min(window_len, duration), score=0.0)

    frames = pcm[: bin_count * hop].reshape(bin_count, hop)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    if float(rms.max()) <= 1e-6:
        return Window(start=0.0, duration=min(window_len, duration), score=0.0)

    # Ignore constant background noise and compress loud peaks, so one shout
    # does not outweigh a longer active passage.
    floor = float(np.percentile(rms, 20))
    ceiling = float(np.percentile(rms, 95))
    if ceiling <= floor:
        ceiling = float(rms.max())
    if ceiling <= floor:
        activity = np.ones_like(rms)
    else:
        activity = np.clip((rms - floor) / (ceiling - floor), 0.0, 1.0)

    smooth_bins = max(1, int(round(SMOOTH_SECONDS / HOP_SECONDS)))
    kernel = np.ones(smooth_bins, dtype=np.float64) / smooth_bins
    smoothed = np.convolve(activity, kernel, mode="same")

    window_bins = max(1, int(round(window_len / HOP_SECONDS)))
    window_bins = min(window_bins, bin_count)
    cumulative = np.concatenate(([0.0], np.cumsum(smoothed, dtype=np.float64)))
    sums = cumulative[window_bins:] - cumulative[:-window_bins]
    best_index = int(np.argmax(sums))  # first maximum wins ties -> earliest window
    best_score = float(sums[best_index] / window_bins)

    latest_start = max(0.0, duration - window_len)
    start = min(best_index * HOP_SECONDS, latest_start)
    return Window(start=round(float(start), 3), duration=round(window_len, 3), score=best_score)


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


def extract_audio_window(
    ffmpeg: str,
    source: str | Path,
    output: str | Path,
    start: float,
    duration: float,
    *,
    timeout: int = 600,
) -> Path:
    """Cut the original audio window into a 48 kHz stereo WAV for final mux."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-ss",
        f"{max(0.0, start):.3f}",
        "-i",
        str(source),
        "-t",
        f"{duration:.3f}",
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        str(OUTPUT_CHANNELS),
        "-ar",
        str(OUTPUT_SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        str(output),
    ]
    try:
        completed = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioError(f"could not run ffmpeg to extract the audio window: {exc}") from exc
    if completed.returncode != 0 or not output.exists() or output.stat().st_size == 0:
        tail = completed.stderr.decode("utf-8", errors="replace").strip()[-400:]
        raise AudioError(f"ffmpeg could not extract the audio window: {tail}")
    return output
