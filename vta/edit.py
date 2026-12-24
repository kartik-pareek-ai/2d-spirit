"""Original edit step: zoom-crop, flip, colour tweak, intro and end cards.

The downloaded source is never uploaded as-is. It becomes a new 720x1280,
30 fps H.264/AAC video with a 2 s brand intro card, the transformed source and
a 1.5 s end card. The source audio stays the only audio.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, features

from .config import (
    EDIT_FPS,
    EDIT_HEIGHT,
    EDIT_WIDTH,
    END_SECONDS,
    INTRO_SECONDS,
    Settings,
)
from .media import MediaError, probe_media

log = logging.getLogger("vta.edit")

BRAND_HANDLE = "@2d_sprit"
FOLLOW_TEXT = "ऐसी कहानियों के लिए फॉलो करो"
BACKGROUND = (11, 12, 20)
ACCENT = (255, 59, 92)
TEXT_COLOR = (245, 245, 250)

ZOOM_FACTOR = 1.08
SATURATION = 1.08
CONTRAST = 1.05


class EditError(RuntimeError):
    """Raised when the original edit step cannot render the output."""


def find_devanagari_font() -> Path | None:
    """Locate a Devanagari font for the intro/end cards."""
    override = os.environ.get("VTA_DEVA_FONT", "").strip()
    if override and Path(override).is_file():
        return Path(override)

    if shutil.which("fc-match"):
        for pattern in (
            "Noto Sans Devanagari:style=Bold",
            "Noto Sans Devanagari",
            "Lohit Devanagari",
        ):
            try:
                completed = subprocess.run(
                    ["fc-match", "-f", "%{file}", pattern],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            candidate = completed.stdout.strip()
            name = Path(candidate).name.lower()
            if completed.returncode == 0 and candidate and (
                "devanagari" in name or "lohit" in name
            ):
                path = Path(candidate)
                if path.is_file():
                    return path

    roots = (
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        Path.home() / ".fonts",
        Path.home() / ".local" / "share" / "fonts",
    )
    matches: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in ("*.ttf", "*.otf"):
            for path in root.rglob(pattern):
                name = path.name.lower()
                if "devanagari" in name or "lohit" in name:
                    if path.is_file():
                        matches.append(path)
    if not matches:
        return None

    def _rank(path: Path) -> tuple[int, str]:
        name = path.name.lower()
        if "bold" in name:
            weight = 0
        elif "semibold" in name or "semi-bold" in name:
            weight = 1
        elif "medium" in name:
            weight = 2
        elif "regular" in name:
            weight = 3
        else:
            weight = 4
        return weight, name

    return sorted(matches, key=_rank)[0]


def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    kwargs = {}
    try:
        if features.check("raqm"):
            kwargs["layout_engine"] = ImageFont.Layout.RAQM
    except Exception:
        pass
    font = ImageFont.truetype(str(path), size=size, **kwargs)
    try:
        font.set_variation_by_name("Bold")
    except Exception:
        pass
    return font


def _wrap_text(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int
) -> list[str]:
    words = str(text or "").split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    for word in words:
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _draw_centered(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    y: float,
    width: int,
    fill: tuple[int, int, int],
) -> float:
    w = draw.textlength(text, font=font)
    draw.text(((width - w) / 2, y), text, font=font, fill=fill)
    return y + font.size * 1.35


def render_intro_card(
    hook: str,
    output: str | Path,
    font_path: str | Path,
    *,
    width: int = EDIT_WIDTH,
    height: int = EDIT_HEIGHT,
) -> Path:
    """Render a dark 720x1280 intro card with the hook and brand handle."""
    output = Path(output)
    font_path = Path(font_path)
    image = Image.new("RGB", (width, height), BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, width, 14], fill=ACCENT)
    draw.rectangle([0, height - 14, width, height], fill=ACCENT)

    hook_text = " ".join(str(hook or "").split()) or BRAND_HANDLE
    max_width = width - 120
    max_height = 620
    font = _load_font(font_path, 48)
    lines: list[str] = []
    for size in range(96, 47, -4):
        font = _load_font(font_path, size)
        lines = _wrap_text(draw, hook_text, font, max_width)
        if lines and len(lines) * size * 1.35 <= max_height:
            break
    line_height = font.size * 1.35
    total_height = line_height * len(lines)
    y = (height - total_height) / 2 - 70
    for line in lines:
        y = _draw_centered(draw, line, font, y, width, TEXT_COLOR)

    brand_font = _load_font(font_path, 44)
    _draw_centered(draw, BRAND_HANDLE, brand_font, height - 250, width, ACCENT)
    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output, format="PNG")
    return output


def render_end_card(
    output: str | Path,
    font_path: str | Path,
    *,
    width: int = EDIT_WIDTH,
    height: int = EDIT_HEIGHT,
) -> Path:
    """Render the 720x1280 end card with the handle and follow line."""
    output = Path(output)
    font_path = Path(font_path)
    image = Image.new("RGB", (width, height), BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, width, 14], fill=ACCENT)
    draw.rectangle([0, height - 14, width, height], fill=ACCENT)

    brand_font = _load_font(font_path, 96)
    y = (height / 2) - 220
    y = _draw_centered(draw, BRAND_HANDLE, brand_font, y, width, ACCENT)

    max_width = width - 140
    follow_font = _load_font(font_path, 46)
    lines = _wrap_text(draw, FOLLOW_TEXT, follow_font, max_width)
    y += 40
    for line in lines:
        y = _draw_centered(draw, line, follow_font, y, width, TEXT_COLOR)

    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output, format="PNG")
    return output


def _run_ffmpeg(cmd: list[str], *, timeout: int, label: str) -> None:
    try:
        completed = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise EditError(f"{label} not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise EditError(f"{label} timed out after {timeout}s") from exc
    if completed.returncode != 0:
        tail = completed.stderr.decode("utf-8", errors="replace").strip()[-700:]
        raise EditError(f"{label} failed (exit {completed.returncode}): {tail}")


def apply_original_edit(
    settings: Settings,
    source: str | Path,
    output: str | Path,
    *,
    hook: str,
    timeout: int = 900,
) -> Path:
    """Transform the source into an original 720x1280 30fps H.264/AAC video."""
    source = Path(source)
    output = Path(output)
    font_path = find_devanagari_font()
    if font_path is None:
        raise EditError(
            "Devanagari font not found. Install fonts-noto-core "
            "(sudo apt-get install -y --no-install-recommends fonts-noto-core) "
            "or set VTA_DEVA_FONT to a Devanagari .ttf file."
        )
    try:
        source_info = probe_media(source, settings.ffprobe)
    except MediaError as exc:
        raise EditError(f"cannot probe source for original edit: {exc}") from exc
    if not source_info.has_video or not source_info.has_audio:
        raise EditError("original edit needs a source with video and audio streams")

    total_duration = source_info.duration + INTRO_SECONDS + END_SECONDS
    zoom_width = round(EDIT_WIDTH * ZOOM_FACTOR)
    zoom_height = round(EDIT_HEIGHT * ZOOM_FACTOR)
    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="vta-edit-") as tmp:
        intro_path = render_intro_card(
            hook, Path(tmp) / "intro.png", font_path
        )
        end_path = render_end_card(Path(tmp) / "end.png", font_path)
        filter_complex = (
            f"[0:v:0]scale={zoom_width}:{zoom_height}:"
            "force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={EDIT_WIDTH}:{EDIT_HEIGHT}:"
            f"(iw-{EDIT_WIDTH})/2:(ih-{EDIT_HEIGHT})/2,"
            f"hflip,fps={EDIT_FPS},"
            f"eq=saturation={SATURATION}:contrast={CONTRAST},"
            "setsar=1,format=yuv420p[main];"
            f"[1:v:0]scale={EDIT_WIDTH}:{EDIT_HEIGHT}:flags=lanczos,"
            f"setsar=1,fps={EDIT_FPS},format=yuv420p[intro];"
            f"[2:v:0]scale={EDIT_WIDTH}:{EDIT_HEIGHT}:flags=lanczos,"
            f"setsar=1,fps={EDIT_FPS},format=yuv420p[end];"
            "[intro][main][end]concat=n=3:v=1:a=0[v];"
            "[0:a:0]aresample=48000,"
            "aformat=sample_rates=48000:channel_layouts=stereo,"
            f"adelay={int(INTRO_SECONDS * 1000)}|{int(INTRO_SECONDS * 1000)},"
            f"apad=whole_dur={total_duration:.3f},"
            f"atrim=start=0:duration={total_duration:.3f},"
            "asetpts=PTS-STARTPTS[a]"
        )
        cmd = [
            settings.ffmpeg,
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(source),
            "-loop",
            "1",
            "-framerate",
            str(EDIT_FPS),
            "-t",
            f"{INTRO_SECONDS:.3f}",
            "-i",
            str(intro_path),
            "-loop",
            "1",
            "-framerate",
            str(EDIT_FPS),
            "-t",
            f"{END_SECONDS:.3f}",
            "-i",
            str(end_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-t",
            f"{total_duration:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(EDIT_FPS),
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
        _run_ffmpeg(cmd, timeout=timeout, label="ffmpeg original edit")

    if not output.exists() or output.stat().st_size == 0:
        raise EditError(f"original edit produced no output: {output}")
    try:
        info = probe_media(output, settings.ffprobe)
    except MediaError as exc:
        raise EditError(f"original edit output is not readable: {exc}") from exc
    if not info.has_video or not info.has_audio:
        raise EditError("original edit output is missing video or audio")
    log.info(
        "[EDIT] original edit ready: source=%.2fs output=%.2fs %sx%s @%sfps",
        source_info.duration,
        info.duration,
        info.width,
        info.height,
        EDIT_FPS,
    )
    return output
