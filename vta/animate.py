"""AnimeGANv3 ONNX animation on CPU with retries, lower-res fallbacks and style choice."""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import cv2
import numpy as np
import onnxruntime as ort
import requests

from .config import ANIMATION_SIZES, Settings
from .media import MediaError, probe_media

log = logging.getLogger("vta.animate")

_OFFICIAL_V110 = "https://github.com/TachibanaYoshino/AnimeGANv3/releases/download/v1.1.0"


@dataclass(frozen=True)
class StyleSpec:
    key: str
    display_name: str
    filename: str
    url: str
    sha256: str
    source_note: str


STYLES: dict[str, StyleSpec] = {
    "hayao": StyleSpec(
        key="hayao",
        display_name="Hayao",
        filename="AnimeGANv3_Hayao_36.onnx",
        url=f"{_OFFICIAL_V110}/AnimeGANv3_Hayao_36.onnx",
        sha256="95ba7b219073fd5b12f569bc38056ffd3019cf4caf15b1feb9f73d1286c9f69d",
        source_note="Official TachibanaYoshino/AnimeGANv3 v1.1.0 release (4.2 MB, NHWC dynamic input).",
    ),
    "shinkai": StyleSpec(
        key="shinkai",
        display_name="Shinkai",
        filename="AnimeGANv3_Shinkai_37.onnx",
        url=f"{_OFFICIAL_V110}/AnimeGANv3_Shinkai_37.onnx",
        sha256="8dc4d789c44db472447806583c56809e155280225b991bd79f9e2cb20793dcb9",
        source_note="Official TachibanaYoshino/AnimeGANv3 v1.1.0 release (4.2 MB, NHWC dynamic input).",
    ),
    "jp_face": StyleSpec(
        key="jp_face",
        display_name="JP face",
        filename="AnimeGANv3_JP_face_v1.0.onnx",
        url=(
            "https://raw.githubusercontent.com/xuanhao44/AnimeGANv2/main/"
            "pb_and_onnx_model/AnimeGANv3_JP_face_v1.0.onnx"
        ),
        sha256="1e5f85aa230c64df96278b26bf51bc75d4327156e2f8606e613fa1574d8a6fff",
        source_note=(
            "JP face v1.0 is no longer in the official v1.1.0 release; this pinned source is a "
            "public mirror (6.1 MB, NHWC dynamic input). SHA-256 is enforced."
        ),
    ),

    "cartoon": StyleSpec(
        key="cartoon",
        display_name="2D Cartoon",
        filename="cartoongan-hosoda.onnx",
        url="https://github.com/clibdev/CartoonGAN-Test-Pytorch-Torch/releases/download/1.0.0/cartoongan-hosoda.onnx",
        sha256="68fb08fa85f073627efc3148c0653aaf60ca86ba172a7c5586bd271dad47f422",
        source_note="CartoonGAN Hosoda ONNX release 1.0.0 (42.6 MB, NCHW BGR input, [-1, 1]); upstream repository is MIT-licensed.",
    ),
}
STYLE_ORDER: tuple[str, ...] = ("hayao", "shinkai", "jp_face")
DEFAULT_STYLE = "cartoon"


class AnimationError(RuntimeError):
    """Raised when animation cannot produce a usable video."""


class ModelDownloadError(AnimationError):
    """Raised when the ONNX model cannot be downloaded or fails checksum."""


@dataclass(frozen=True)
class AnimationAttempt:
    style: str
    width: int
    height: int


@dataclass
class AnimationResult:
    output_path: Path
    style: str
    width: int
    height: int
    frames: int
    seconds: float
    attempts_failed: int = 0
    errors: list[str] | None = None

    @property
    def display_name(self) -> str:
        return STYLES[self.style].display_name

    def as_dict(self) -> dict[str, Any]:
        return {
            "output_path": str(self.output_path),
            "style": self.style,
            "display_name": self.display_name,
            "width": self.width,
            "height": self.height,
            "frames": self.frames,
            "seconds": round(self.seconds, 3),
            "fps": round(self.frames / self.seconds, 3) if self.seconds > 0 else None,
            "attempts_failed": self.attempts_failed,
            "errors": list(self.errors or []),
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _as_date(day: date | datetime | str | None) -> date:
    if day is None:
        return datetime.now(timezone.utc).date()
    if isinstance(day, datetime):
        return day.date()
    if isinstance(day, str):
        return date.fromisoformat(day)
    return day


def pick_style_order(preferred: str, day: date | datetime | str | None = None) -> list[str]:
    """Return the style names to try, best first.

    ``preferred`` may be a style key, ``auto`` (rotate daily across all styles),
    or anything else (falls back to Hayao).
    """
    value = (preferred or "").strip().lower()
    if value == "cartoon":
        return ["cartoon"]
    if value == "auto":
        first = STYLE_ORDER[_as_date(day).toordinal() % len(STYLE_ORDER)]
    elif value in STYLE_ORDER:
        first = value
    else:
        first = DEFAULT_STYLE
    if first == "cartoon":
        return ["cartoon"]
    return [first] + [name for name in STYLE_ORDER if name != first]


def normalize_animation_size(width: int, height: int, multiple: int = 16) -> tuple[int, int]:
    """AnimeGANv3 generator requires both dimensions to be multiples of 16."""
    width = max(multiple, int(width) // multiple * multiple)
    height = max(multiple, int(height) // multiple * multiple)
    return width, height


def plan_animation_attempts(
    preferred: str, settings: Settings, day: date | datetime | str | None = None
) -> list[AnimationAttempt]:
    """Primary 720x1280 attempt, then a lower-res retry, then another style."""
    order = pick_style_order(preferred, day)
    sizes = list(ANIMATION_SIZES)
    if len(sizes) < 3:
        sizes.extend([sizes[-1]] * (3 - len(sizes)))
    if order[0] == "cartoon":
        # USA Cartoon (CartoonGAN) is the slowest style; use the smallest
        # processing resolution first so a 30 s clip finishes in ~9 min on 4 vCPU.
        fast_cartoon_size = (256, 448)
        raw = [("cartoon", fast_cartoon_size), ("cartoon", fast_cartoon_size), ("cartoon", fast_cartoon_size)]
    else:
        raw = [
            (order[0], sizes[0]),
            (order[0], sizes[1]),
            (order[1] if len(order) > 1 else order[0], sizes[2]),
        ]
    attempts: list[AnimationAttempt] = []
    for style, (width, height) in raw[: min(3, max(1, settings.animation_attempts))]:
        norm_w, norm_h = normalize_animation_size(width, height)
        attempts.append(AnimationAttempt(style=style, width=norm_w, height=norm_h))
    return attempts


def ensure_model(
    style_key: str,
    settings: Settings,
    *,
    http: Any = None,
    retries: int = 3,
) -> Path:
    """Download and checksum-verify an ONNX model, caching it in models_dir."""
    if style_key not in STYLES:
        raise ModelDownloadError(f"unknown animation style: {style_key!r}")
    spec = STYLES[style_key]
    models_dir = Path(settings.models_dir)
    target = models_dir / spec.filename
    if target.exists():
        if _sha256_file(target) == spec.sha256:
            return target
        log.warning("Model checksum mismatch, removing cached %s", target.name)
        target.unlink(missing_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    client = http if http is not None else requests
    last_error: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            response = client.get(
                spec.url,
                stream=True,
                timeout=(30, 180),
                headers={"User-Agent": "video-to-anime/1.0"},
            )
            try:
                response.raise_for_status()
                with part.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=1 << 16):
                        if chunk:
                            handle.write(chunk)
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
            digest = _sha256_file(part)
            if digest != spec.sha256:
                raise ModelDownloadError(
                    f"{spec.filename} checksum mismatch: got {digest[:16]}..., "
                    f"expected {spec.sha256[:16]}..."
                )
            os.replace(part, target)
            log.info("Model ready: %s (%s)", spec.filename, spec.source_note)
            return target
        except Exception as exc:  # retry network and checksum failures
            last_error = exc
            part.unlink(missing_ok=True)
            if attempt < retries:
                log.warning("Model download attempt %d/%d failed for %s: %s", attempt, retries, spec.filename, exc)
                time.sleep(min(2 * attempt, 5))
    raise ModelDownloadError(f"could not download {spec.filename}: {last_error}")


class AnimeStylizer:
    """Thin ONNX Runtime wrapper for AnimeGANv3 (NHWC dynamic input)."""

    def __init__(self, model_path: str | Path, threads: int = 4):
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(threads))
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        try:
            self.session = ort.InferenceSession(
                str(model_path), sess_options=options, providers=["CPUExecutionProvider"]
            )
        except Exception as exc:
            raise AnimationError(f"could not load ONNX model {model_path}: {exc}") from exc
        self.input = self.session.get_inputs()[0]
        self.output = self.session.get_outputs()[0]
        shape = list(self.input.shape)
        if len(shape) != 4:
            raise AnimationError(f"unexpected AnimeGANv3 input rank: {shape}")
        self.nhwc = shape[-1] == 3 or str(shape[-1]) == "3"
        self.nchw = (not self.nhwc) and (shape[1] == 3 or str(shape[1]) == "3")
        if not (self.nhwc or self.nchw):
            raise AnimationError(f"cannot detect AnimeGANv3 input layout from {shape}")
        self.fixed_size: tuple[int, int] | None = None
        candidates = (shape[2], shape[1]) if self.nhwc else (shape[3], shape[2])
        if all(isinstance(dim, int) and dim > 0 for dim in candidates):
            self.fixed_size = (int(candidates[0]), int(candidates[1]))

    def stylize(self, rgb: np.ndarray) -> np.ndarray:
        """Convert an RGB uint8 frame to a stylized RGB uint8 frame."""
        height, width = rgb.shape[:2]
        work = rgb
        if self.fixed_size is not None and (width, height) != self.fixed_size:
            work = cv2.resize(rgb, self.fixed_size, interpolation=cv2.INTER_AREA)
        x = work.astype(np.float32) / 127.5 - 1.0
        if self.nhwc:
            x = x[None, ...]
        else:
            x = np.transpose(x, (2, 0, 1))[None, ...]
        try:
            output = self.session.run(None, {self.input.name: np.ascontiguousarray(x)})[0]
        except Exception as exc:
            raise AnimationError(f"ONNX Runtime inference failed: {exc}") from exc
        if output.ndim == 4:
            output = output[0]
        if self.nhwc:
            stylized = output
        else:
            stylized = np.transpose(output, (1, 2, 0))
        stylized = np.clip((stylized.astype(np.float32) + 1.0) * 127.5 + 0.5, 0, 255).astype(
            np.uint8
        )
        if stylized.shape[1] != width or stylized.shape[0] != height:
            stylized = cv2.resize(stylized, (width, height), interpolation=cv2.INTER_LINEAR)
        return np.ascontiguousarray(stylized)


def _strengthen_anime_look(rgb: np.ndarray) -> np.ndarray:
    """Apply a mild, deterministic boost to make the anime look more obvious.

    The transform is intentionally light (saturation/contrast lift plus a tiny
    amount of unsharp masking) so it cannot create artifacts or break the
    quality gate, while making flat skin tones and soft edges read as anime.
    """
    if rgb.dtype != np.uint8:
        rgb = np.clip(rgb, 0, 255).astype(np.uint8)
    # Saturation lift in HSV.
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV).astype(np.float32)
    hsv[:, :, 1] = np.clip(hsv[:, :, 1] * 1.12, 0.0, 255.0)
    hsv[:, :, 2] = np.clip(hsv[:, :, 2] * 1.03, 0.0, 255.0)
    boosted = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2RGB)
    # Gentle contrast lift.
    boosted = cv2.convertScaleAbs(boosted, alpha=1.04, beta=2.0)
    # Very light unsharp mask for crisper anime edges.
    blurred = cv2.GaussianBlur(boosted, (0, 0), sigmaX=1.0)
    sharpened = cv2.addWeighted(boosted, 1.08, blurred, -0.08, 0.0)
    return np.ascontiguousarray(np.clip(sharpened, 0, 255).astype(np.uint8))



def _strengthen_cartoon_look(rgb: np.ndarray) -> np.ndarray:
    """Make the CartoonGAN output read as a flat 2D cartoon.

    CartoonGAN alone can keep photographic shading, so this adds a stronger,
    deterministic cartoon treatment: bilateral colour smoothing, colour
    quantisation to a small palette, and dark outlines from a Canny edge map.
    The transform keeps geometry and people intact and stays fast enough for
    CPU video processing.
    """
    if rgb.dtype != np.uint8:
        rgb = np.clip(rgb, 0, 255).astype(np.uint8)
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    # Smooth colours while preserving edges.
    colour = cv2.bilateralFilter(bgr, d=9, sigmaColor=75, sigmaSpace=75)
    # Quantise to a small, flat colour palette.
    samples = colour.reshape(-1, 3).astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 10, 1.0)
    _, labels, centres = cv2.kmeans(
        samples,
        8,
        None,
        criteria,
        2,
        cv2.KMEANS_PP_CENTERS,
    )
    centres = np.uint8(centres)
    quantised = centres[labels.flatten()].reshape(colour.shape)
    # Build cartoon outlines from the original luminance.
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.medianBlur(gray, 5)
    edges = cv2.Canny(gray, 60, 140)
    edges = cv2.dilate(edges, np.ones((2, 2), dtype=np.uint8), iterations=1)
    out = quantised.copy()
    out[edges > 0] = (out[edges > 0].astype(np.uint16) * 15 // 100).astype(np.uint8)
    return np.ascontiguousarray(cv2.cvtColor(out, cv2.COLOR_BGR2RGB))




class CartoonStylizer:
    """CartoonGAN ONNX wrapper: NCHW BGR input normalized to [-1, 1]."""

    def __init__(self, model_path: str | Path, threads: int = 4):
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(threads))
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        try:
            self.session = ort.InferenceSession(
                str(model_path), sess_options=options, providers=["CPUExecutionProvider"]
            )
        except Exception as exc:
            raise AnimationError(f"could not load CartoonGAN ONNX model {model_path}: {exc}") from exc
        self.input = self.session.get_inputs()[0]
        shape = list(self.input.shape)
        if len(shape) != 4 or not (shape[1] == 3 or str(shape[1]) == "3"):
            raise AnimationError(f"unexpected CartoonGAN input shape (expected NCHW): {shape}")
        dims = (shape[3], shape[2])
        self.fixed_size = (
            (int(dims[0]), int(dims[1]))
            if all(isinstance(dim, int) and dim > 0 for dim in dims)
            else None
        )

    def stylize(self, rgb: np.ndarray) -> np.ndarray:
        height, width = rgb.shape[:2]
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        if self.fixed_size is not None and (width, height) != self.fixed_size:
            bgr = cv2.resize(bgr, self.fixed_size, interpolation=cv2.INTER_AREA)
        x = np.transpose(bgr.astype(np.float32) / 127.5 - 1.0, (2, 0, 1))[None, ...]
        try:
            output = self.session.run(None, {self.input.name: np.ascontiguousarray(x)})[0]
        except Exception as exc:
            raise AnimationError(f"CartoonGAN ONNX inference failed: {exc}") from exc
        if output.ndim == 4:
            output = output[0]
        if output.ndim != 3 or output.shape[0] != 3:
            raise AnimationError(f"unexpected CartoonGAN output shape: {output.shape}")
        result = np.transpose(output, (1, 2, 0))
        result = np.clip((result.astype(np.float32) + 1.0) * 127.5 + 0.5, 0, 255).astype(np.uint8)
        if result.shape[:2] != (height, width):
            result = cv2.resize(result, (width, height), interpolation=cv2.INTER_CUBIC)
        return cv2.cvtColor(result, cv2.COLOR_BGR2RGB)


_WORKER_STATE: dict[str, Any] = {}


def _worker_init(model_path: str, style_key: str) -> None:
    """Load the ONNX model once in each worker process."""
    global _WORKER_STATE
    resolved = Path(model_path)
    stylizer = (
        CartoonStylizer(resolved, threads=1)
        if style_key == "cartoon"
        else AnimeStylizer(resolved, threads=1)
    )
    _WORKER_STATE = {"stylizer": stylizer, "style_key": style_key}


def _worker_stylize(rgb: np.ndarray) -> np.ndarray:
    """Run ONNX inference (and cheap style strengthening) in a worker process."""
    state = _WORKER_STATE
    stylizer = state["stylizer"]
    style_key = state["style_key"]
    stylized = stylizer.stylize(rgb)
    if style_key == "cartoon":
        stylized = _strengthen_cartoon_look(stylized)
    else:
        stylized = _strengthen_anime_look(stylized)
    return stylized


def animate_video(
    settings: Settings,
    input_video: str | Path,
    output_video: str | Path,
    *,
    width: int,
    height: int,
    style_key: str,
    duration: float,
    model_path: str | Path | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, float]:
    """Run frame-by-frame AnimeGANv3 on ``input_video`` and encode the result."""
    active_log = logger or log
    output = Path(output_video)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.unlink(missing_ok=True)
    width, height = normalize_animation_size(width, height)
    fps = settings.fps
    total_frames = max(1, int(round(duration * fps)))

    resolved_model = Path(model_path) if model_path is not None else ensure_model(style_key, settings)
    stylizer = (
        CartoonStylizer(resolved_model, threads=settings.threads)
        if style_key == "cartoon"
        else AnimeStylizer(resolved_model, threads=settings.threads)
    )

    capture = cv2.VideoCapture(str(input_video))
    if not capture.isOpened():
        raise AnimationError(f"could not open input video: {input_video}")

    writer_cmd = [
        settings.ffmpeg,
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "bgr24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "-",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "15",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(output),
    ]
    try:
        writer = subprocess.Popen(
            writer_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        capture.release()
        raise AnimationError(f"could not start ffmpeg encoder: {exc}") from exc

    smoothing = float(settings.smoothing)
    alpha = max(0.0, min(1.0, 1.0 - smoothing))
    prev_gray: np.ndarray | None = None
    prev_out: np.ndarray | None = None
    last_frame: np.ndarray | None = None
    processed = 0
    started = time.monotonic()
    log_every = max(1, fps)  # one progress line per second of output
    scene_cut_threshold = 18.0

    # Use process-level parallelism for ONNX inference when more than one CPU is
    # available. Each worker loads the model once; frames are processed in small
    # chunks to keep memory bounded. Temporal smoothing is still applied in the
    # parent process so frame order and scene-cut handling stay deterministic.
    processes = min(max(1, int(settings.threads)), 4) if settings.threads and settings.threads > 1 else 1
    chunk_size = 24

    try:
        if processes <= 1:
            for index in range(total_frames):
                ok, frame = capture.read()
                if ok and frame is not None and frame.size > 0:
                    last_frame = frame
                else:
                    if last_frame is None:
                        raise AnimationError(
                            f"input video has no decodable frames at frame {index}: {input_video}"
                        )
                    frame = last_frame
                if frame.shape[1] != width or frame.shape[0] != height:
                    frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                stylized_rgb = stylizer.stylize(rgb)
                if style_key == "cartoon":
                    stylized_rgb = _strengthen_cartoon_look(stylized_rgb)
                else:
                    stylized_rgb = _strengthen_anime_look(stylized_rgb)
                current = cv2.cvtColor(stylized_rgb, cv2.COLOR_RGB2BGR)
                small = cv2.resize(frame, (32, 32), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
                if prev_out is not None and prev_gray is not None and alpha < 1.0:
                    motion = float(np.mean(np.abs(gray - prev_gray)))
                    if motion < scene_cut_threshold:
                        current = cv2.addWeighted(current, alpha, prev_out, 1.0 - alpha, 0.0)
                prev_gray = gray
                prev_out = current
                assert writer.stdin is not None
                writer.stdin.write(current.tobytes())
                processed += 1
                if processed % log_every == 0 or processed == total_frames:
                    elapsed = max(1e-6, time.monotonic() - started)
                    speed = processed / elapsed
                    eta = (total_frames - processed) / speed if speed > 0 else 0.0
                    active_log.info(
                        "%s %s %dx%d: %d/%d frames (%.2f fps, ETA %.0fs)",
                        "Cartoon" if style_key == "cartoon" else "Anime",
                        style_key,
                        width,
                        height,
                        processed,
                        total_frames,
                        speed,
                        eta,
                    )
        else:
            with ProcessPoolExecutor(
                max_workers=processes,
                initializer=_worker_init,
                initargs=(str(resolved_model), style_key),
            ) as pool:
                while processed < total_frames:
                    chunk_bgr: list[np.ndarray] = []
                    chunk_rgb: list[np.ndarray] = []
                    for _ in range(chunk_size):
                        if processed + len(chunk_rgb) >= total_frames:
                            break
                        ok, frame = capture.read()
                        if ok and frame is not None and frame.size > 0:
                            last_frame = frame
                        else:
                            if last_frame is None:
                                raise AnimationError(
                                    f"input video has no decodable frames at frame {processed + len(chunk_rgb)}: {input_video}"
                                )
                            frame = last_frame
                        if frame.shape[1] != width or frame.shape[0] != height:
                            frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
                        chunk_bgr.append(frame)
                        chunk_rgb.append(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                    if not chunk_rgb:
                        break
                    stylized_list = list(pool.map(_worker_stylize, chunk_rgb))
                    for frame, stylized_rgb in zip(chunk_bgr, stylized_list):
                        current = cv2.cvtColor(stylized_rgb, cv2.COLOR_RGB2BGR)
                        small = cv2.resize(frame, (32, 32), interpolation=cv2.INTER_AREA)
                        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
                        if prev_out is not None and prev_gray is not None and alpha < 1.0:
                            motion = float(np.mean(np.abs(gray - prev_gray)))
                            if motion < scene_cut_threshold:
                                current = cv2.addWeighted(current, alpha, prev_out, 1.0 - alpha, 0.0)
                        prev_gray = gray
                        prev_out = current
                        assert writer.stdin is not None
                        writer.stdin.write(current.tobytes())
                        processed += 1
                        if processed % log_every == 0 or processed == total_frames:
                            elapsed = max(1e-6, time.monotonic() - started)
                            speed = processed / elapsed
                            eta = (total_frames - processed) / speed if speed > 0 else 0.0
                            active_log.info(
                                "%s %s %dx%d: %d/%d frames (%.2f fps, ETA %.0fs)",
                                "Cartoon" if style_key == "cartoon" else "Anime",
                                style_key,
                                width,
                                height,
                                processed,
                                total_frames,
                                speed,
                                eta,
                            )

        if writer.stdin is not None:
            writer.stdin.close()
        stderr_bytes = writer.stderr.read() if writer.stderr is not None else b""
        return_code = writer.wait(timeout=900)
        if return_code != 0:
            tail = stderr_bytes.decode("utf-8", errors="replace").strip()[-500:]
            raise AnimationError(f"ffmpeg encoder failed (exit {return_code}): {tail}")
    except BrokenPipeError as exc:
        tail = writer.stderr.read().decode("utf-8", errors="replace").strip()[-500:] if writer.stderr else ""
        raise AnimationError(f"ffmpeg encoder closed its input early: {tail}") from exc
    except Exception:
        if writer.poll() is None:
            writer.kill()
        try:
            writer.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        output.unlink(missing_ok=True)
        raise
    finally:
        capture.release()

    elapsed = max(1e-6, time.monotonic() - started)
    try:
        info = probe_media(output, settings.ffprobe)
    except MediaError as exc:
        output.unlink(missing_ok=True)
        raise AnimationError(f"encoder wrote an unusable video: {exc}") from exc
    if not info.has_video or processed != total_frames:
        output.unlink(missing_ok=True)
        raise AnimationError(
            f"animation output incomplete: frames={processed}/{total_frames}, has_video={info.has_video}"
        )
    return {"frames": float(processed), "seconds": elapsed}


def animate_with_fallback(
    settings: Settings,
    input_video: str | Path,
    output_video: str | Path,
    *,
    duration: float,
    day: date | datetime | str | None = None,
    model_paths: Mapping[str, str | Path] | None = None,
    logger: logging.Logger | None = None,
) -> AnimationResult:
    """Try the planned attempts in order; raise only when every attempt fails."""
    active_log = logger or log
    output = Path(output_video)
    attempts = plan_animation_attempts(settings.style, settings, day)
    errors: list[str] = []
    for number, attempt in enumerate(attempts, start=1):
        active_log.info(
            "Animation attempt %d/%d: style=%s size=%dx%d",
            number,
            len(attempts),
            attempt.style,
            attempt.width,
            attempt.height,
        )
        try:
            model_path = (model_paths or {}).get(attempt.style)
            stats = animate_video(
                settings,
                input_video,
                output,
                width=attempt.width,
                height=attempt.height,
                style_key=attempt.style,
                duration=duration,
                model_path=model_path,
                logger=active_log,
            )
            return AnimationResult(
                output_path=output,
                style=attempt.style,
                width=attempt.width,
                 height=attempt.height,
                frames=int(stats["frames"]),
                seconds=float(stats["seconds"]),
                attempts_failed=number - 1,
                errors=errors,
            )
        except Exception as exc:
            message = f"{attempt.style}@{attempt.width}x{attempt.height}: {exc}"
            errors.append(message)
            active_log.warning("Animation attempt %d failed: %s", number, message)
            output.unlink(missing_ok=True)
    raise AnimationError("all animation attempts failed: " + " | ".join(errors))
