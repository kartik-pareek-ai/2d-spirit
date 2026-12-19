"""AnimeGANv3 ONNX inference (Hayao / Shinkai) with temporal smoothing."""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

from .config import ANIMATION_SIZES, Settings

log = logging.getLogger("vta.animate")

MODEL_DIR_NAME = "AnimeGANv3"
ONNX_INPUT_NAME = "input"

# Pinned SHA-256 of the official AnimeGANv3 v1.1.0 ONNX weights.
STYLES: dict[str, dict[str, str]] = {
    "hayao": {
        "name": "Hayao",
        "url": (
            "https://github.com/TachibanaYoshino/AnimeGANv3/releases/download/v1.1.0/"
            "AnimeGANv3_Hayao_36.onnx"
        ),
        "sha256": "95ba7b219073fd5b12f569bc38056ffd3019cf4caf15b1feb9f73d1286c9f69d",
        "fallback_url": (
            "https://github.com/TachibanaYoshino/AnimeGANv3/releases/download/v1.1.0/"
            "AnimeGANv3_Hayao_36.onnx"
        ),
    },
    "shinkai": {
        "name": "Shinkai",
        "url": (
            "https://github.com/TachibanaYoshino/AnimeGANv3/releases/download/v1.1.0/"
            "AnimeGANv3_Shinkai_37.onnx"
        ),
        "sha256": "8dc4d789c44db472447806583c56809e155280225b991bd79f9e2cb20793dcb9",
        "fallback_url": (
            "https://github.com/TachibanaYoshino/AnimeGANv3/releases/download/v1.1.0/"
            "AnimeGANv3_Shinkai_37.onnx"
        ),
    },
    "hayao_face_jp": {
        "name": "Hayao_JP face",
        # The JP face model is only distributed through this pinned mirror.
        "url": (
            "https://raw.githubusercontent.com/xuanhao44/AnimeGANv2/"
            "a43e42a683941a52c563ba9a1e5a3d7e1be9c4a5/AnimeGANv3_JP_face.onnx"
        ),
        "sha256": "1e5f85aa230c64df96278b26bf51bc75d4327156e2f8606e613fa1574d8a6fff",
        "fallback_url": (
            "https://raw.githubusercontent.com/xuanhao44/AnimeGANv2/"
            "a43e42a683941a52c563ba9a1e5a3d7e1be9c4a5/AnimeGANv3_JP_face.onnx"
        ),
    },
}


class AnimationError(RuntimeError):
    """Raised when no animation attempt produces a usable video."""


@dataclass
class AnimationResult:
    video_path: str
    style: str
    model_path: str
    size: tuple[int, int]
    attempts: int
    frames: int
    elapsed_seconds: float
    failed_attempts: list[str]
    trailer: str

    def as_dict(self) -> dict:
        return {
            "video_path": self.video_path,
            "style": self.style,
            "model_path": self.model_path,
            "width": self.size[0],
            "height": self.size[1],
            "attempts": self.attempts,
            "frames": self.frames,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "fps": round(self.frames / self.elapsed_seconds, 3) if self.elapsed_seconds > 0 else 0.0,
            "failed_attempts": self.failed_attempts,
        }


class _SHA256Mismatch(AnimationError):
    pass


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_file(url: str, destination: Path, timeout: int) -> None:
    tmp = destination.with_name(destination.name + ".download")
    tmp.unlink(missing_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "video-to-anime/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response, tmp.open("wb") as handle:
        shutil.copyfileobj(response, handle, length=1 << 20)
    tmp.replace(destination)


def ensure_model(style: str, models_dir: str | Path) -> Path:
    """Return a verified local ONNX model path, downloading if needed."""
    style_key = style.strip().lower()
    if style_key not in STYLES:
        raise AnimationError(
            f"unknown style {style!r}; choose one of {', '.join(sorted(STYLES))}"
        )
    spec = STYLES[style_key]
    directory = Path(models_dir) / MODEL_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    filename = spec["url"].rsplit("/", 1)[-1]
    destination = directory / filename
    expected = spec["sha256"].lower()

    if destination.exists():
        actual = sha256_file(destination)
        if actual.lower() == expected:
            return destination
        log.warning("Cached model %s has a bad hash; downloading again", destination.name)
        destination.unlink(missing_ok=True)

    partial = destination.with_name(destination.name + ".download")
    partial.unlink(missing_ok=True)
    errors: list[str] = []
    for url in dict.fromkeys([spec["url"], spec["fallback_url"]]):
        try:
            log.info("Downloading %s model to %s", spec["name"], destination)
            _download_file(url, destination, timeout=120)
            actual = sha256_file(destination)
            if actual.lower() != expected:
                raise _SHA256Mismatch(
                    f"hash mismatch for {destination.name}: expected {expected}, got {actual}"
                )
            return destination
        except Exception as exc:
            errors.append(f"{url}: {exc}")
            destination.unlink(missing_ok=True)
            partial.unlink(missing_ok=True)
            log.warning("Model download failed from %s: %s", url, exc)
    raise AnimationError(
        f"could not download a verified {spec['name']} model: " + " | ".join(errors)
    )


def _make_session(model_path: str | Path, threads: int) -> tuple[ort.InferenceSession, str]:
    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, threads)
    options.inter_op_num_threads = 1
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    options.log_severity_level = 3
    session = ort.InferenceSession(
        str(model_path), sess_options=options, providers=["CPUExecutionProvider"]
    )
    inputs = session.get_inputs()
    if not inputs:
        raise AnimationError("ONNX model has no inputs")
    return session, inputs[0].name


def _to_nhwc(outputs: list[np.ndarray], target_hw: tuple[int, int]) -> np.ndarray:
    """Normalise model output to NHWC float32 in [0, 1].

    AnimeGANv3 ONNX exports use dynamic NHWC input/output ``[1,H,W,3]``. Handle
    NCHW as a safe fallback in case a different export is supplied.
    """
    output = outputs[0]
    if output.ndim != 4:
        raise AnimationError(f"unexpected model output shape: {output.shape}")
    height, width = target_hw
    if output.shape[1] == height and output.shape[2] == width:
        # NCHW
        output = np.transpose(output, (0, 2, 3, 1))
    elif not (output.shape[2] == width and output.shape[3] == 3):
        raise AnimationError(f"unexpected model output shape: {output.shape}")
    output = output[0]
    if output.shape[0] != height or output.shape[1] != width or output.shape[2] != 3:
        raise AnimationError(f"unexpected model output shape: {outputs[0].shape}")
    return np.ascontiguousarray(output, dtype=np.float32)


def _infer_frame(
    session: ort.InferenceSession,
    input_name: str,
    frame_bgr: np.ndarray,
    size: tuple[int, int],
) -> np.ndarray:
    width, height = size
    resized = cv2.resize(frame_bgr, (width, height), interpolation=cv2.INTER_AREA)
    rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32)
    # Models were trained on [-1, 1] inputs and return [-1, 1] outputs.
    tensor = (np.ascontiguousarray(rgb[None, ...]) / 127.5) - 1.0
    outputs = session.run(None, {input_name: tensor})
    anime = _to_nhwc(outputs, (height, width))
    anime_rgb = np.clip((anime + 1.0) * 127.5, 0.0, 255.0).astype(np.uint8)
    return cv2.cvtColor(anime_rgb, cv2.COLOR_RGB2BGR)


def _even_dimension(value: int, multiple: int = 16) -> int:
    return max(multiple, int(value // multiple) * multiple)


def _run_attempt(
    *,
    settings: Settings,
    input_video: Path,
    output_video: Path,
    model_path: Path,
    size: tuple[int, int],
    threads: int,
    smoothing: float,
    progress_every: int = 24,
) -> int:
    cap = cv2.VideoCapture(str(input_video))
    if not cap.isOpened():
        raise AnimationError(f"OpenCV cannot open {input_video}")
    fps = cap.get(cv2.CAP_PROP_FPS) or float(settings.fps)
    if fps <= 0 or fps > 120:
        fps = float(settings.fps)
    raw_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or settings.prep_width)
    raw_height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or settings.prep_height)
    src_width = _even_dimension(raw_width)
    src_height = _even_dimension(raw_height)

    output_video.parent.mkdir(parents=True, exist_ok=True)
    partial = output_video.with_name(output_video.name + ".part.mp4")
    encoder_cmd = [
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
        f"{src_width}x{src_height}",
        "-r",
        f"{fps:.6f}",
        "-i",
        "-",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "16",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(partial),
    ]
    encoder: subprocess.Popen[bytes] | None = None
    session: ort.InferenceSession | None = None
    previous: np.ndarray | None = None
    frames = 0
    started = time.monotonic()
    try:
        session, input_name = _make_session(model_path, threads)
        encoder = subprocess.Popen(
            encoder_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if frame is None or frame.size == 0:
                break
            if frame.shape[1] != src_width or frame.shape[0] != src_height:
                frame = cv2.resize(frame, (src_width, src_height), interpolation=cv2.INTER_AREA)
            anime = _infer_frame(session, input_name, frame, size)
            if previous is not None and previous.shape == anime.shape and smoothing > 0:
                # Blend with the previous output to steady style flicker.
                anime = cv2.addWeighted(anime, 1.0 - smoothing, previous, smoothing, 0.0)
            previous = anime
            if encoder.stdin is not None:
                encoder.stdin.write(np.ascontiguousarray(anime).tobytes())
            frames += 1
            if progress_every > 0 and frames % progress_every == 0:
                elapsed = max(0.001, time.monotonic() - started)
                log.info(
                    "Animated %d frames at %dx%d (%.2f fps)",
                    frames,
                    size[0],
                    size[1],
                    frames / elapsed,
                )
        if encoder.stdin is not None:
            encoder.stdin.close()
        stderr = b""
        if encoder.stderr is not None:
            stderr = encoder.stderr.read()
        return_code = encoder.wait(timeout=300)
        if return_code != 0:
            tail = stderr.decode("utf-8", errors="replace").strip()[-500:]
            raise AnimationError(f"ffmpeg encoder failed (exit {return_code}): {tail}")
        if frames == 0:
            raise AnimationError(f"no frames decoded from {input_video}")
        if not partial.exists() or partial.stat().st_size == 0:
            raise AnimationError("ffmpeg encoder produced no output")
        partial.replace(output_video)
        return frames
    except BaseException:
        if encoder is not None:
            if encoder.stdin is not None:
                try:
                    encoder.stdin.close()
                except Exception:
                    pass
            try:
                encoder.kill()
                encoder.wait(timeout=10)
            except Exception:
                pass
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        cap.release()


def _build_attempt_plan(style: str, max_attempts: int) -> list[tuple[str, tuple[int, int]]]:
    plan: list[tuple[str, tuple[int, int]]] = []
    fallback_style = "shinkai" if style != "shinkai" else "hayao"
    primary_style = style
    for index, size in enumerate(ANIMATION_SIZES):
        plan.append((primary_style, size))
        if index == 0:
            plan.append((fallback_style, size))
        if len(plan) >= max_attempts:
            break
    return plan[:max_attempts]


def animate_video(
    settings: Settings,
    prep_video: str | Path,
    output_video: str | Path,
    *,
    model_cache_dir: str | Path | None = None,
    max_attempts: int | None = None,
) -> AnimationResult:
    """Run AnimeGANv3 on every frame with retries and cheaper fallbacks."""
    prep_video = Path(prep_video)
    output_video = Path(output_video)
    if not prep_video.exists():
        raise AnimationError(f"preprocessed video does not exist: {prep_video}")
    models_dir = Path(model_cache_dir) if model_cache_dir is not None else settings.models_dir
    attempts_limit = max(1, max_attempts if max_attempts is not None else settings.animation_attempts)

    style = settings.style if settings.style in STYLES else "hayao"
    if settings.style not in STYLES:
        log.warning("Unknown VTA_STYLE %r; using hayao", settings.style)

    output_video.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    failed: list[str] = []
    plan = _build_attempt_plan(style, attempts_limit)
    shutil.copytree  # keep shutil imported for downstream helpers

    for attempt_index, (attempt_style, size) in enumerate(plan, start=1):
        try:
            model_path = ensure_model(attempt_style, models_dir)
            attempt_started = time.monotonic()
            candidate = output_video.with_name(output_video.stem + f".try{attempt_index}.mp4")
            frames = _run_attempt(
                settings=settings,
                input_video=prep_video,
                output_video=candidate,
                model_path=model_path,
                size=size,
                threads=settings.threads,
                smoothing=settings.smoothing,
            )
            candidate.replace(output_video)
            elapsed = time.monotonic() - started
            log.info(
                "Animation attempt %d succeeded: style=%s size=%dx%d frames=%d in %.1fs",
                attempt_index,
                attempt_style,
                size[0],
                size[1],
                frames,
                time.monotonic() - attempt_started,
            )
            return AnimationResult(
                video_path=str(output_video),
                style=attempt_style,
                model_path=str(model_path),
                size=size,
                attempts=attempt_index,
                frames=frames,
                elapsed_seconds=elapsed,
                failed_attempts=failed,
                trailer=(
                    "Trailer frames reuse the last animated frame to keep video/audio duration matched."
                ),
            )
        except Exception as exc:
            failed.append(f"attempt {attempt_index} ({attempt_style} {size[0]}x{size[1]}): {exc}")
            log.warning(
                "Animation attempt %d failed (%s %dx%d): %s",
                attempt_index,
                attempt_style,
                size[0],
                size[1],
                exc,
            )
    raise AnimationError(
        f"all {len(plan)} animation attempts failed: " + " | ".join(failed[-3:])
    )
