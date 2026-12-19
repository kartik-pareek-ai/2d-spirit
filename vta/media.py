"""ffmpeg/ffprobe helpers: probe, preprocess, mux and quality gate."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import cv2
import numpy as np

from .config import Settings

# H.264 level 4.2 is enough for 1080x1920 at 24-30 fps on phones.
_FRAME_FRACTIONS = (0.1, 0.3, 0.5, 0.7, 0.9)


class MediaError(RuntimeError):
    """Raised when ffmpeg/ffprobe fails or the media is not usable."""


class QualityGateError(MediaError):
    """Raised when the final video fails the output contract."""

    def __init__(self, message: str, result: "GateResult | None" = None):
        super().__init__(message)
        self.result = result


@dataclass
class MediaInfo:
    path: str
    duration: float
    size_bytes: int
    has_video: bool
    has_audio: bool
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    pix_fmt: str | None = None
    audio_codec: str | None = None
    audio_channels: int | None = None
    audio_sample_rate: int | None = None
    video_duration: float | None = None
    audio_duration: float | None = None
    nb_frames: int | None = None
    format_names: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "duration": round(self.duration, 3),
            "size_bytes": self.size_bytes,
            "has_video": self.has_video,
            "has_audio": self.has_audio,
            "width": self.width,
            "height": self.height,
            "fps": round(self.fps, 3) if self.fps else None,
            "video_codec": self.video_codec,
            "pix_fmt": self.pix_fmt,
            "audio_codec": self.audio_codec,
            "audio_channels": self.audio_channels,
            "audio_sample_rate": self.audio_sample_rate,
            "video_duration": (
                round(self.video_duration, 3) if self.video_duration is not None else None
            ),
            "audio_duration": (
                round(self.audio_duration, 3) if self.audio_duration is not None else None
            ),
            "nb_frames": self.nb_frames,
            "format_names": self.format_names,
        }


@dataclass
class GateResult:
    ok: bool
    checks: dict[str, bool]
    errors: list[str]
    info: dict[str, Any]
    frames: list[dict[str, float]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": self.checks,
            "errors": self.errors,
            "info": self.info,
            "frames": self.frames,
        }


def _run(
    cmd: Sequence[str],
    *,
    timeout: int | None = None,
    label: str = "command",
) -> subprocess.CompletedProcess[bytes]:
    try:
        completed = subprocess.run(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise MediaError(f"{label} not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{label} timed out after {timeout}s") from exc
    if completed.returncode != 0:
        tail = completed.stderr.decode("utf-8", errors="replace").strip()[-700:]
        raise MediaError(f"{label} failed (exit {completed.returncode}): {tail}")
    return completed


def require_media_tools(settings: Settings) -> None:
    for tool, name in ((settings.ffmpeg, "ffmpeg"), (settings.ffprobe, "ffprobe")):
        found = shutil.which(tool) or (Path(tool).exists() if "/" in tool else False)
        if not found:
            raise MediaError(
                f"{name} is not installed or not executable ({tool!r}). "
                "Install ffmpeg (it includes ffprobe)."
            )


def _parse_rate(value: str | None) -> float | None:
    if not value:
        return None
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            if den_f == 0:
                return None
            rate = float(num) / den_f
        else:
            rate = float(value)
    except (TypeError, ValueError):
        return None
    return rate if rate > 0 else None


def _as_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def probe_media(path: str | Path, ffprobe: str = "ffprobe") -> MediaInfo:
    """Read stream and container facts with ffprobe JSON output."""
    media_path = Path(path)
    if not media_path.exists() or media_path.stat().st_size == 0:
        raise MediaError(f"media file is missing or empty: {media_path}")
    completed = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ],
        timeout=120,
        label="ffprobe",
    )
    try:
        payload = json.loads(completed.stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise MediaError(f"ffprobe returned invalid JSON for {media_path}: {exc}") from exc

    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video_duration = _as_float(video.get("duration")) if video else None
    audio_duration = _as_float(audio.get("duration")) if audio else None
    duration = _as_float(fmt.get("duration"))
    if duration is None:
        duration = max((d for d in (video_duration, audio_duration) if d is not None), default=0.0)
    if duration <= 0:
        raise MediaError(f"ffprobe found no positive duration for {media_path}")

    nb_frames = None
    if video and video.get("nb_frames") is not None:
        try:
            nb_frames = int(video["nb_frames"])
        except (TypeError, ValueError):
            nb_frames = None

    return MediaInfo(
        path=str(media_path),
        duration=float(duration),
        size_bytes=media_path.stat().st_size,
        has_video=video is not None,
        has_audio=audio is not None,
        width=int(video["width"]) if video and video.get("width") else None,
        height=int(video["height"]) if video and video.get("height") else None,
        fps=_parse_rate(video.get("avg_frame_rate") or video.get("r_frame_rate"))
        if video
        else None,
        video_codec=video.get("codec_name") if video else None,
        pix_fmt=video.get("pix_fmt") if video else None,
        audio_codec=audio.get("codec_name") if audio else None,
        audio_channels=int(audio["channels"]) if audio and audio.get("channels") else None,
        audio_sample_rate=(
            int(audio["sample_rate"]) if audio and audio.get("sample_rate") else None
        ),
        video_duration=video_duration,
        audio_duration=audio_duration,
        nb_frames=nb_frames,
        format_names=str(fmt.get("format_name", "")).split(",") if fmt.get("format_name") else [],
    )


def preprocess_video(
    settings: Settings,
    source: str | Path,
    output: str | Path,
    *,
    trim_start: float,
    duration: float,
    timeout: int = 900,
) -> Path:
    """Center-crop to 9:16, resize to 720x1280, set fps and drop audio."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    width, height, fps = settings.prep_width, settings.prep_height, settings.fps
    filter_complex = (
        f"[0:v:0]trim=start={max(0.0, trim_start):.3f}:duration={duration:.3f},"
        "setpts=PTS-STARTPTS,"
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{height},"
        f"fps={fps},"
        "tpad=stop_mode=clone:stop_duration=2,"
        "format=yuv420p[v]"
    )
    cmd = [
        settings.ffmpeg,
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(source),
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-an",
        "-t",
        f"{duration:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(output),
    ]
    _run(cmd, timeout=timeout, label="ffmpeg preprocess")
    info = probe_media(output, settings.ffprobe)
    if not info.has_video or not info.width or not info.height:
        raise MediaError(f"preprocess produced no video: {output}")
    return output


def mux_final(
    settings: Settings,
    anime_video: str | Path,
    audio_wav: str | Path,
    output: str | Path,
    *,
    duration: float,
    timeout: int = 900,
) -> Path:
    """Upscale anime frames to 1080x1920, mux original audio, write faststart MP4."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    width, height, fps = settings.output_width, settings.output_height, settings.fps
    video_filter = (
        f"[0:v:0]scale={width}:{height}:flags=lanczos,"
        f"fps={fps},setsar=1,"
        "tpad=stop_mode=clone:stop_duration=0.5,"
        "format=yuv420p[v]"
    )
    cmd = [
        settings.ffmpeg,
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(anime_video),
        "-i",
        str(audio_wav),
        "-filter_complex",
        video_filter,
        "-map",
        "[v]",
        "-map",
        "1:a:0",
        "-t",
        f"{duration:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-profile:v",
        "high",
        "-level:v",
        "4.2",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(output),
    ]
    _run(cmd, timeout=timeout, label="ffmpeg mux")
    if not output.exists() or output.stat().st_size == 0:
        raise MediaError(f"mux produced no output: {output}")
    return output


def check_faststart(path: str | Path) -> bool:
    """Return True when the moov atom comes before mdat (faststart)."""
    data = Path(path).read_bytes()[:4_000_000]
    moov = data.find(b"moov")
    mdat = data.find(b"mdat")
    return moov != -1 and (mdat == -1 or moov < mdat)


def _scan_top_level_atoms(path: Path, limit: int = 5) -> list[str]:
    """List the first top-level ISO-BMFF atoms; used for diagnostics/tests."""
    atoms: list[str] = []
    with path.open("rb") as handle:
        while len(atoms) < limit:
            header = handle.read(8)
            if len(header) < 8:
                break
            size = int.from_bytes(header[:4], "big")
            kind = header[4:8].decode("latin-1", errors="replace")
            atoms.append(kind)
            if size == 1:
                large = handle.read(8)
                if len(large) < 8:
                    break
                size = int.from_bytes(large, "big")
            if size < 8:
                break
            handle.seek(size - 8, 1)
    return atoms


def audio_volume_db(
    settings: Settings, path: str | Path, timeout: int = 120
) -> tuple[float | None, float | None]:
    """Return (mean_volume_db, max_volume_db) using ffmpeg volumedetect."""
    cmd = [
        settings.ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-i",
        str(path),
        "-vn",
        "-af",
        "volumedetect",
        "-f",
        "null",
        "-",
    ]
    try:
        completed = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    text = completed.stderr.decode("utf-8", errors="replace")
    mean_match = re.search(r"mean_volume:\s*(-?inf|-?[0-9.]+)\s*dB", text)
    max_match = re.search(r"max_volume:\s*(-?inf|-?[0-9.]+)\s*dB", text)
    mean = _as_float(mean_match.group(1)) if mean_match else None
    peak = _as_float(max_match.group(1)) if max_match else None
    return mean, peak


def _frame_stats(settings: Settings, video: Path, duration: float, workdir: Path) -> list[dict[str, float]]:
    stats: list[dict[str, float]] = []
    for index, fraction in enumerate(_FRAME_FRACTIONS):
        timestamp = max(0.0, min(duration * fraction, max(0.0, duration - 0.1)))
        frame_path = workdir / f"gate_frame_{index}.png"
        cmd = [
            settings.ffmpeg,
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
            str(frame_path),
        ]
        try:
            _run(cmd, timeout=60, label="ffmpeg frame grab")
        except MediaError:
            continue
        image = cv2.imread(str(frame_path))
        if image is None:
            continue
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        stats.append(
            {
                "t": round(timestamp, 3),
                "mean": round(float(gray.mean()), 2),
                "std": round(float(gray.std()), 2),
                "lap_var": round(lap_var, 1),
            }
        )
    return stats


def quality_gate(
    settings: Settings,
    video: str | Path,
    expected_duration: float,
    *,
    workdir: str | Path | None = None,
) -> GateResult:
    """Check the final video against the full output contract."""
    video = Path(video)
    checks: dict[str, bool] = {}
    errors: list[str] = []
    info: dict[str, Any] = {}

    def check(name: str, ok: bool, message: str) -> None:
        checks[name] = bool(ok)
        if not ok:
            errors.append(message)

    try:
        media = probe_media(video, settings.ffprobe)
    except MediaError as exc:
        return GateResult(
            ok=False,
            checks={"probe": False},
            errors=[f"probe failed: {exc}"],
            info={"path": str(video)},
        )

    info = media.as_dict()
    info["faststart"] = check_faststart(video)
    check("has_video", media.has_video, "no video stream")
    check(
        "video_codec_h264",
        media.has_video and media.video_codec == "h264",
        f"video codec must be h264, got {media.video_codec!r}",
    )
    check(
        "resolution_1080x1920",
        media.width == settings.output_width and media.height == settings.output_height,
        f"resolution must be {settings.output_width}x{settings.output_height}, "
        f"got {media.width}x{media.height}",
    )
    check(
        "pixel_format_yuv420p",
        media.pix_fmt == "yuv420p",
        f"pixel format must be yuv420p, got {media.pix_fmt!r}",
    )
    check("has_audio", media.has_audio, "no audio stream")
    check(
        "audio_codec_aac",
        media.has_audio and media.audio_codec == "aac",
        f"audio codec must be aac, got {media.audio_codec!r}",
    )
    check("faststart", bool(info["faststart"]), "moov atom is not before mdat (faststart missing)")
    check(
        "duration_under_60s",
        settings.min_output_seconds <= media.duration < 60.0,
        f"duration must be in [{settings.min_output_seconds}, 60)s, got {media.duration:.3f}s",
    )
    check(
        "duration_le_max",
        media.duration <= settings.max_output_seconds,
        f"duration {media.duration:.3f}s exceeds far end of max {settings.max_output_seconds:.3f}s",
    )
    duration_delta = abs(media.duration - expected_duration)
    info["expected_duration"] = round(expected_duration, 3)
    info["duration_delta"] = round(duration_delta, 3)
    check(
        "duration_matches_expected",
        duration_delta <= 0.25,
        f"duration {media.duration:.3f}s differs from expected {expected_duration:.3f}s "
        f"by {duration_delta:.3f}s (limit 0.25s)",
    )
    check(
        "file_size",
        media.size_bytes >= 20_000,
        f"output is suspiciously small ({media.size_bytes} bytes)",
    )

    mean_db, max_db = audio_volume_db(settings, video)
    info["audio_mean_db"] = mean_db
    info["audio_max_db"] = max_db
    check(
        "audio_not_silent",
        max_db is not None and mean_db is not None and max_db > -50.0 and mean_db > -60.0,
        f"audio looks silent (mean={mean_db} dB, max={max_db} dB)",
    )

    frames: list[dict[str, float]] = []
    if workdir is None:
        tmp = tempfile.TemporaryDirectory(prefix="vta-gate-")
        gate_dir = Path(tmp.name)
    else:
        tmp = None
        gate_dir = Path(workdir)
        gate_dir.mkdir(parents=True, exist_ok=True)
    try:
        frames = _frame_stats(settings, video, media.duration, gate_dir)
    finally:
        if tmp is not None:
            tmp.cleanup()
    info["frame_count_sampled"] = len(frames)
    non_blank = [
        f for f in frames if f["std"] >= 5.0 or f["lap_var"] >= 8.0
    ]
    check(
        "frames_not_blank",
        len(frames) >= 3 and len(non_blank) >= math.ceil(0.6 * len(frames)),
        f"too many blank frames: {len(non_blank)}/{len(frames)} sampled frames have detail",
    )
    return GateResult(ok=not errors, checks=checks, errors=errors, info=info, frames=frames)


def audio_correlation(
    settings: Settings,
    original: str | Path,
    final: str | Path,
    *,
    start: float = 0.0,
    max_seconds: float = 4.0,
) -> float:
    """Waveform correlation between the source audio window and the final audio.

    Used by the end-to-end test to prove the final video carries the original
    audio (AAC re-encode changes samples slightly, so use correlation, not equality).
    """
    from .audio_window import ANALYSIS_SAMPLE_RATE, decode_audio_pcm

    src = decode_audio_pcm(settings.ffmpeg, original, sample_rate=ANALYSIS_SAMPLE_RATE)
    start_i = max(0, int(round(start * ANALYSIS_SAMPLE_RATE)))
    src = src[start_i : start_i + int(max_seconds * ANALYSIS_SAMPLE_RATE)]
    out = decode_audio_pcm(settings.ffmpeg, final, sample_rate=ANALYSIS_SAMPLE_RATE)
    out = out[: int((max_seconds + 0.5) * ANALYSIS_SAMPLE_RATE)]
    if len(src) < 800 or len(out) < 800:
        return 0.0
    src = src - float(src.mean())
    out = out - float(out.mean())

    # Cross-correlate via FFT to absorb AAC encoder delay, then compute Pearson r.
    n = 1 << int(math.ceil(math.log2(len(src) + len(out) - 1)))
    corr = np.fft.irfft(np.fft.rfft(out, n) * np.conj(np.fft.rfft(src, n)), n)
    max_lag = int(0.2 * ANALYSIS_SAMPLE_RATE)
    best_lag = int(np.argmax(corr[:max_lag]))
    if best_lag < 0:
        best_lag = 0
    aligned_out = out[best_lag : best_lag + len(src)]
    m = min(len(src), len(aligned_out))
    if m < 800:
        return 0.0
    a = src[:m]
    b = aligned_out[:m]
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom == 0:
        return 0.0
    return float(np.dot(a, b) / denom)
