"""Source acquisition: local files, stock MP4s, and remote links with a fallback chain.

Remote order for queue links:
1. yt-dlp + Brainicism/bgutil-ytdlp-pot-provider (Node script mode, optional cookies)
2. imputnet/cobalt-compatible API (optional COBALT_API_URL / COBALT_API_KEY)
3. direct media download when the URL itself points at a video file
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import requests

from .audio_window import (
    ANALYSIS_SAMPLE_RATE,
    AudioError,
    Window,
    choose_window,
    decode_audio_pcm,
)
from .config import Settings
from .media import MediaError, probe_media

log = logging.getLogger("vta.acquire")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0 Safari/537.36"
)
MAX_DOWNLOAD_BYTES = 700 * 1024 * 1024  # keep dated Action checkpoints small
DIRECT_SUFFIXES = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}
SECTION_MARGIN_SECONDS = 0.25
DEFAULT_COBALT_API_URL = "https://api.cobalt.tools/"

# H.264 MP4 video-only, capped around 1080p for both landscape and portrait.
YTDLP_VIDEO_FORMAT = (
    "bestvideo[ext=mp4][vcodec^=avc1][height<=1920][width<=1920]/"
    "bestvideo[ext=mp4][height<=1920][width<=1920]/"
    "bestvideo[height<=1920][width<=1920]/"
    "bestvideo/best"
)
YTDLP_AUDIO_FORMAT = "bestaudio[ext=m4a]/bestaudio/best"


class AcquisitionError(RuntimeError):
    """Raised when no acquisition strategy produces a usable source."""


class DownloaderError(RuntimeError):
    """Raised by a single download strategy; the chain moves to the next one."""


@dataclass
class SourceItem:
    key: str
    kind: str  # queue | stock | local
    url: str
    page_url: str = ""
    download_url: str = ""
    credit: str = ""
    title: str = ""
    description: str = ""
    query: str = ""
    source_id: str = ""
    label: str = ""
    duration_hint: float = 0.0
    width: int = 0
    height: int = 0
    portrait: bool = False
    headers: dict[str, str] = field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        """Report/log view that never includes request header values."""
        return {
            "key": self.key,
            "kind": self.kind,
            "url": self.url,
            "page_url": self.page_url,
            "credit": self.credit,
            "title": self.title,
            "description": self.description,
            "query": self.query,
            "source_id": self.source_id,
            "label": self.label,
            "duration_hint": self.duration_hint,
            "width": self.width,
            "height": self.height,
            "portrait": self.portrait,
        }


@dataclass
class AcquiredMedia:
    video_path: Path
    audio_path: Path
    audio_start: float
    video_trim_start: float
    duration: float
    method: str
    window: Window
    downloader: str = ""
    window_score: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "video_path": str(self.video_path),
            "audio_path": str(self.audio_path),
            "audio_start": round(self.audio_start, 3),
            "video_trim_start": round(self.video_trim_start, 3),
            "duration": round(self.duration, 3),
            "window_score": round(self.window_score, 4),
            "method": self.method,
            "downloader": self.downloader,
        }


def queue_seen_key(url: str) -> str:
    normalized = url.strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"url:{digest}"


def _safe_url(url: str) -> str:
    """Drop query/fragment so signed links and tokens never reach logs."""
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))[:240]
    except Exception:
        return "<unparseable-url>"


def _journal_transport_error(exc: Exception) -> str:
    text = str(exc)
    return text[:400]


def _find_downloaded(workdir: Path, prefix: str) -> Path:
    candidates = [
        path
        for path in workdir.glob(f"{prefix}.*")
        if path.is_file()
        and path.stat().st_size > 0
        and not path.name.endswith((".part", ".ytdl", ".temp", ".json"))
    ]
    if not candidates:
        raise DownloaderError(f"yt-dlp finished without producing a {prefix} media file")
    return max(candidates, key=lambda path: path.stat().st_size)


def _http_download(
    url: str,
    destination: Path,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: tuple[int, int] = (30, 300),
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> Path:
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    part.unlink(missing_ok=True)
    merged_headers = {"User-Agent": USER_AGENT}
    if headers:
        merged_headers.update(headers)
    try:
        with requests.get(url, headers=merged_headers, stream=True, timeout=timeout) as response:
            if response.status_code != 200:
                raise DownloaderError(
                    f"HTTP {response.status_code} downloading {_safe_url(url)}"
                )
            total = 0
            with part.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=1 << 18):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise DownloaderError(
                            f"download exceeds {max_bytes // (1024 * 1024)} MB limit: {_safe_url(url)}"
                        )
                    handle.write(chunk)
        if total == 0:
            raise DownloaderError(f"download was empty: {_safe_url(url)}")
        os.replace(part, destination)
        return destination
    except DownloaderError:
        part.unlink(missing_ok=True)
        raise
    except requests.RequestException as exc:
        part.unlink(missing_ok=True)
        raise DownloaderError(
            f"download error for {_safe_url(url)}: {_journal_transport_error(exc)}"
        ) from exc
    except OSError as exc:
        part.unlink(missing_ok=True)
        raise DownloaderError(f"could not write download for {_safe_url(url)}: {exc}") from exc


def _prepare_cookies(workdir: Path, env: Mapping[str, str]) -> str | None:
    """Write optional yt-dlp cookies to a private temp file; never log content."""
    b64 = str(env.get("YTDLP_COOKIES_B64", "") or "").strip()
    raw = str(env.get("YTDLP_COOKIES", "") or "")
    data: bytes | None = None
    if b64:
        try:
            data = base64.b64decode(b64)
        except Exception as exc:
            raise AcquisitionError("YTDLP_COOKIES_B64 is not valid base64") from exc
    elif raw.strip():
        data = raw.encode("utf-8") if raw.endswith("\n") else (raw + "\n").encode("utf-8")
    if not data or not data.strip():
        return None
    cookie_path = workdir / "cookies.txt"
    cookie_path.write_bytes(data)
    try:
        os.chmod(cookie_path, 0o600)
    except OSError:
        pass
    return str(cookie_path)


def _ytdlp_common(workdir: Path, env: Mapping[str, str]) -> list[str]:
    args = [
        "--no-playlist",
        "--no-warnings",
        "--retries",
        "5",
        "--fragment-retries",
        "5",
        "--extractor-retries",
        "3",
        "--socket-timeout",
        "30",
        "--sleep-requests",
        "1",
    ]
    pot_server_home = str(env.get("POT_SERVER_HOME", "") or "").strip()
    if pot_server_home:
        resolved = Path(pot_server_home).expanduser()
        args += ["--extractor-args", f"youtubepot-bgutilscript:server_home={resolved}"]
    players = str(env.get("YTDLP_PLAYER_CLIENTS", "") or "").strip()
    if players:
        args += ["--extractor-args", f"youtube:player-client={players}"]
    node = shutil.which("node")
    if node:
        # yt-dlp enables only Deno by default; use the Node runtime on runners.
        args += ["--js-runtimes", f"node:{node}"]
    cookies = _prepare_cookies(workdir, env)
    if cookies:
        args += ["--cookies", cookies]
    return args


def _run_ytdlp(args: list[str], *, timeout: int) -> None:
    cmd = [sys.executable, "-m", "yt_dlp", *args]
    try:
        completed = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise DownloaderError("yt-dlp is not installed (pip install yt-dlp)") from exc
    except subprocess.TimeoutExpired as exc:
        raise DownloaderError(f"yt-dlp timed out after {timeout}s") from exc
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        stdout = completed.stdout.decode("utf-8", errors="replace").strip()
        tail = (stderr or stdout)[-900:]
        raise DownloaderError(f"yt-dlp failed (exit {completed.returncode}): {tail}")


def _choose_window_for_audio(
    ffmpeg: str,
    audio_path: Path,
    video_duration: float | None,
    settings: Settings,
) -> tuple[Window, float]:
    pcm = decode_audio_pcm(ffmpeg, audio_path)
    audio_duration = len(pcm) / float(ANALYSIS_SAMPLE_RATE)
    if audio_duration < 0.5:
        raise AcquisitionError(f"audio is too short ({audio_duration:.2f}s) to use")
    effective = audio_duration if video_duration is None else min(audio_duration, video_duration)
    if effective < 0.5:
        raise AcquisitionError(
            f"audio/video overlap is too short (audio={audio_duration:.2f}s, video={video_duration:.2f}s)"
        )
    usable = int(round(effective * ANALYSIS_SAMPLE_RATE))
    window = choose_window(
        pcm[:usable],
        ANALYSIS_SAMPLE_RATE,
        effective,
        target=settings.window_target,
        minimum=settings.window_min,
        maximum=settings.window_max,
    )
    return window, audio_duration


def _acquire_local_video(
    path: Path, settings: Settings, *, method: str, downloader: str = ""
) -> AcquiredMedia:
    try:
        info = probe_media(path, settings.ffprobe)
    except MediaError as exc:
        raise AcquisitionError(f"downloaded/local file is not usable media: {exc}") from exc
    if not info.has_video:
        raise AcquisitionError(f"source has no video stream: {path.name}")
    if not info.has_audio:
        raise AcquisitionError(
            f"source has no audio stream: {path.name}; original audio is required"
        )
    try:
        window, _ = _choose_window_for_audio(
            settings.ffmpeg, path, info.duration, settings
        )
    except AudioError as exc:
        raise AcquisitionError(f"could not analyze source audio: {exc}") from exc
    return AcquiredMedia(
        video_path=path,
        audio_path=path,
        audio_start=window.start,
        video_trim_start=window.start,
        duration=window.duration,
        method=method,
        window=window,
        downloader=downloader,
        window_score=window.score,
    )


def _acquire_with_ytdlp(
    url: str, workdir: Path, settings: Settings, env: Mapping[str, str]
) -> AcquiredMedia:
    """Audio-first download, choose window, then fetch only that video section."""
    timeout = int(str(env.get("YTDLP_TIMEOUT", "1800") or "1800"))
    common = _ytdlp_common(workdir, env)

    audio_template = str(workdir / "yt_audio.%(ext)s")
    log.info("Downloader yt-dlp: fetching audio-only first for %s", _safe_url(url))
    _run_ytdlp(
        common + ["-f", YTDLP_AUDIO_FORMAT, "-o", audio_template, url],
        timeout=timeout,
    )
    audio_path = _find_downloaded(workdir, "yt_audio")
    try:
        audio_info = probe_media(audio_path, settings.ffprobe)
    except MediaError as exc:
        raise DownloaderError(f"yt-dlp audio is not usable: {exc}") from exc
    if not audio_info.has_audio:
        raise DownloaderError("yt-dlp downloaded a file without audio")
    try:
        window, audio_duration = _choose_window_for_audio(
            settings.ffmpeg, audio_path, None, settings
        )
    except AudioError as exc:
        raise DownloaderError(f"could not analyze yt-dlp audio: {exc}") from exc

    section_start = max(0.0, window.start - SECTION_MARGIN_SECONDS)
    section_end = min(audio_duration, window.end + SECTION_MARGIN_SECONDS)
    if section_end - section_start < window.duration:
        section_end = min(audio_duration, section_start + window.duration + SECTION_MARGIN_SECONDS)
    if section_end <= section_start:
        raise DownloaderError("could not compute a video download section")
    log.info(
        "Audio window: start=%.2fs duration=%.2fs score=%.3f; downloading video section %.2f-%.2fs",
        window.start,
        window.duration,
        window.score,
        section_start,
        section_end,
    )

    video_template = str(workdir / "yt_video.%(ext)s")
    _run_ytdlp(
        common
        + [
            "-f",
            YTDLP_VIDEO_FORMAT,
            "--download-sections",
            f"*{section_start:.3f}-{section_end:.3f}",
            "--force-keyframes-at-cuts",
            "-o",
            video_template,
            url,
        ],
        timeout=timeout,
    )
    video_path = _find_downloaded(workdir, "yt_video")
    try:
        video_info = probe_media(video_path, settings.ffprobe)
    except MediaError as exc:
        raise DownloaderError(f"yt-dlp video section is not usable: {exc}") from exc
    if not video_info.has_video:
        raise DownloaderError("yt-dlp section download produced no video stream")

    return AcquiredMedia(
        video_path=video_path,
        audio_path=audio_path,
        audio_start=window.start,
        video_trim_start=max(0.0, window.start - section_start),
        duration=window.duration,
        method="yt-dlp",
        window=window,
        downloader=(
            "yt-dlp+pot-provider"
            if str(env.get("POT_SERVER_HOME", "") or "").strip()
            else "yt-dlp"
        ),
        window_score=window.score,
    )


def _acquire_with_cobalt(
    url: str, workdir: Path, settings: Settings, env: Mapping[str, str]
) -> AcquiredMedia:
    """Fallback: ask a cobalt-compatible API for a direct download URL."""
    base = str(env.get("COBALT_API_URL", "") or DEFAULT_COBALT_API_URL).strip()
    if not base.endswith("/"):
        base += "/"
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    api_key = str(env.get("COBALT_API_KEY", "") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "url": url,
        "videoQuality": "1080",
        "youtubeVideoCodec": "h264",
        "filenameStyle": "basic",
        "downloadMode": "auto",
    }
    log.info("Fallback downloader cobalt: requesting %s", _safe_url(base))
    try:
        response = requests.post(base, json=payload, headers=headers, timeout=40)
    except requests.RequestException as exc:
        raise DownloaderError(f"cobalt request failed: {_journal_transport_error(exc)}") from exc
    if response.status_code >= 400:
        raise DownloaderError(
            f"cobalt HTTP {response.status_code}: {response.text[:300]}"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise DownloaderError(f"cobalt returned invalid JSON: {exc}") from exc
    status = str(data.get("status") or "").lower() if isinstance(data, dict) else ""
    if status in {"redirect", "tunnel"}:
        download_url = str(data.get("url") or "").strip()
    elif status == "picker":
        picks = data.get("picker") or []
        download_url = ""
        for pick in picks:
            if isinstance(pick, dict) and pick.get("url") and pick.get("type", "video") == "video":
                download_url = str(pick["url"]).strip()
                break
        if not download_url and picks and isinstance(picks[0], dict):
            download_url = str(picks[0].get("url") or "").strip()
    else:
        error = data.get("error") if isinstance(data, dict) else None
        code = error.get("code") if isinstance(error, dict) else str(error or status)
        raise DownloaderError(f"cobalt error: {code or 'unknown response'}")
    if not download_url:
        raise DownloaderError("cobalt response had no download URL")

    downloaded = _http_download(
        download_url,
        workdir / "cobalt_source.mp4",
        timeout=(30, 300),
    )
    return _acquire_local_video(
        downloaded, settings, method="cobalt", downloader="cobalt"
    )


def _acquire_with_direct(
    url: str, workdir: Path, settings: Settings
) -> AcquiredMedia:
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix not in DIRECT_SUFFIXES:
        raise DownloaderError(
            f"URL does not point at a direct video file (suffix {suffix or 'none'})"
        )
    log.info("Fallback downloader direct: downloading %s", _safe_url(url))
    downloaded = _http_download(url, workdir / f"direct_source{suffix}")
    return _acquire_local_video(
        downloaded, settings, method="direct", downloader="direct"
    )


def _acquire_remote(
    url: str, workdir: Path, settings: Settings, env: Mapping[str, str]
) -> AcquiredMedia:
    errors: dict[str, str] = {}
    strategies: list[tuple[str, Any]] = [
        ("yt-dlp", lambda: _acquire_with_ytdlp(url, workdir, settings, env)),
        ("cobalt", lambda: _acquire_with_cobalt(url, workdir, settings, env)),
        ("direct", lambda: _acquire_with_direct(url, workdir, settings)),
    ]
    for name, strategy in strategies:
        try:
            media = strategy()
            log.info(
                "Acquired via %s: video=%s audio=%s start=%.2fs duration=%.2fs",
                name,
                media.video_path.name,
                media.audio_path.name,
                media.audio_start,
                media.duration,
            )
            if errors:
                log.info("Earlier downloader errors: %s", errors)
            return media
        except (DownloaderError, AcquisitionError, AudioError, MediaError) as exc:
            errors[name] = str(exc)[-600:]
            log.warning("Downloader %s failed: %s", name, str(exc)[-300:])
        except Exception as exc:  # never let one strategy abort the fallback chain
            errors[name] = f"{type(exc).__name__}: {exc}"[-600:]
            log.warning("Downloader %s crashed: %s", name, str(exc)[-300:])
    detail = " | ".join(f"{name}: {error}" for name, error in errors.items())
    raise AcquisitionError(f"all download strategies failed for {_safe_url(url)}: {detail}")


def acquire(
    source: SourceItem,
    workdir: str | Path,
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
) -> AcquiredMedia:
    """Acquire source media and select the audio window to use."""
    source_env = os.environ if env is None else env
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    if source.kind == "local":
        path = Path(source.download_url or source.url)
        if not path.exists():
            raise AcquisitionError(f"local source does not exist: {path}")
        return _acquire_local_video(path, settings, method="local", downloader="local")

    if source.kind == "stock":
        if not source.download_url:
            raise AcquisitionError(f"stock candidate {source.key} has no direct download URL")
        log.info("Downloading stock video %s directly (%s)", source.key, _safe_url(source.download_url))
        headers = {"User-Agent": USER_AGENT}
        headers.update(source.headers or {})
        try:
            downloaded = _http_download(
                source.download_url, workdir / "stock_source.mp4", headers=headers
            )
        except DownloaderError as exc:
            raise AcquisitionError(f"stock download failed for {source.key}: {exc}") from exc
        return _acquire_local_video(
            downloaded, settings, method="stock-direct", downloader="direct"
        )

    if source.kind in ("queue", "profile", "instagram", "backup"):
        return _acquire_remote(source.url, workdir, settings, source_env)

    raise AcquisitionError(f"unknown source kind: {source.kind!r}")
