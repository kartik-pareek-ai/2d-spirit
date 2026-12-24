"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Output contract.
OUTPUT_WIDTH = 1080
OUTPUT_HEIGHT = 1920
PREP_WIDTH = 720
PREP_HEIGHT = 1280
DEFAULT_FPS = 24

# Original edit output contract (upload-ready Reels/Shorts).
EDIT_WIDTH = 720
EDIT_HEIGHT = 1280
EDIT_FPS = 30
INTRO_SECONDS = 2.0
END_SECONDS = 1.5



def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return Path(raw).expanduser().resolve()


def _env_path_with_aliases(names: tuple[str, ...], default: Path) -> Path:
    for name in names:
        raw = os.environ.get(name)
        if raw is not None and raw.strip() != "":
            return Path(raw).expanduser().resolve()
    return default


@dataclass(frozen=True)
class Settings:
    """All non-secret pipeline settings. Secrets are read from env at use time."""

    queue_file: Path = REPO_ROOT / "queue" / "links.txt"
    seen_file: Path = REPO_ROOT / "state" / "seen.json"
    upload_log_file: Path = REPO_ROOT / "state" / "upload_log.jsonl"
    uploaded_log_file: Path = REPO_ROOT / "state" / "uploaded.jsonl"
    build_dir: Path = REPO_ROOT / "build"
    dist_dir: Path = REPO_ROOT / "dist"
    models_dir: Path = Path.home() / ".cache" / "vta-models"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"

    dry_run: bool = False
    fps: int = DEFAULT_FPS
    prep_width: int = PREP_WIDTH
    prep_height: int = PREP_HEIGHT
    output_width: int = OUTPUT_WIDTH
    output_height: int = OUTPUT_HEIGHT
    output_name: str = "anime.mp4"

    stock_attempts: int = 3
    profile_links_file: Path = REPO_ROOT / "queue" / "profile_links.txt"
    backup_links_file: Path = REPO_ROOT / "queue" / "backup_links.txt"
    profile_attempts: int = 10

    @property
    def uploaded_file(self) -> Path:
        return self.uploaded_log_file

    @property
    def uploaded_record_file(self) -> Path:
        return self.uploaded_log_file

    @classmethod
    def from_env(cls) -> "Settings":
        fps = _env_int("VTA_FPS", DEFAULT_FPS)
        if fps not in (24, 30):
            raise ValueError("VTA_FPS must be 24 or 30")
        return cls(
            queue_file=_env_path("VTA_QUEUE_FILE", REPO_ROOT / "queue" / "links.txt"),
            seen_file=_env_path("VTA_SEEN_FILE", REPO_ROOT / "state" / "seen.json"),
            upload_log_file=_env_path(
                "VTA_UPLOAD_LOG_FILE", REPO_ROOT / "state" / "upload_log.jsonl"
            ),
            uploaded_log_file=_env_path_with_aliases(
                (
                    "VTA_UPLOADED_LOG_FILE",
                    "VTA_UPLOADED_FILE",
                    "VTA_UPLOADED_RECORD_FILE",
                ),
                REPO_ROOT / "state" / "uploaded.jsonl",
            ),
            build_dir=_env_path("VTA_BUILD_DIR", REPO_ROOT / "build"),
            dist_dir=_env_path("VTA_DIST_DIR", REPO_ROOT / "dist"),
            models_dir=_env_path(
                "VTA_MODELS_DIR", Path.home() / ".cache" / "vta-models"
            ),
            ffmpeg=os.environ.get("VTA_FFMPEG", "ffmpeg"),
            ffprobe=os.environ.get("VTA_FFPROBE", "ffprobe"),
            dry_run=_env_bool("DRY_RUN", False),
            fps=fps,
            prep_width=_env_int("VTA_PREP_WIDTH", PREP_WIDTH),
            prep_height=_env_int("VTA_PREP_HEIGHT", PREP_HEIGHT),
            output_width=_env_int("VTA_OUTPUT_WIDTH", OUTPUT_WIDTH),
            output_height=_env_int("VTA_OUTPUT_HEIGHT", OUTPUT_HEIGHT),
            output_name=os.environ.get("VTA_OUTPUT_NAME", "anime.mp4"),
            stock_attempts=max(1, _env_int("VTA_STOCK_ATTEMPTS", 3)),
            profile_links_file=_env_path_with_aliases(
                ("VTA_PROFILE_LINKS_FILE", "VTA_PROFILES_FILE", "VTA_INSTAGRAM_PROFILES_FILE"),
                REPO_ROOT / "queue" / "profile_links.txt",
            ),
            backup_links_file=_env_path_with_aliases(
                ("VTA_BACKUP_LINKS_FILE", "VTA_BACKUP_QUEUE_FILE", "VTA_BACKUP_FILE"),
                REPO_ROOT / "queue" / "backup_links.txt",
            ),
            profile_attempts=max(1, _env_int("VTA_PROFILE_ATTEMPTS", 10)),
        )
