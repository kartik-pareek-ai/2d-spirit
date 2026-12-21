"""End-to-end pipeline orchestration and CLI.

Queue behaviour:
- ``queue/links.txt`` is FIFO; one link per line; comments start with ``#``.
- Queue has priority. Only when it is empty does auto mode pick Pexels/Pixabay
  stock clips that are not in ``state/seen.json``.

State behaviour:
- ``DRY_RUN=1`` (or no complete platform credentials) never consumes a queue
  link, never updates seen.json and never writes state/upload_log.jsonl.
- Real state changes happen only after a successful run: the processed queue
  link is removed, the source key is added to seen.json, and one line is
  appended to upload_log.jsonl. Workflow commits these three files.
- A failed queue source stays at the head of the queue. A failed upload keeps
  the link unless the other platform already succeeded (then the source counts
  as used, to avoid posting a duplicate next day).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from .acquire import (
    AcquiredMedia,
    SourceItem,
    acquire,
    queue_seen_key,
)
from .audio_window import extract_audio_window
from .config import REPO_ROOT, Settings
from .logging_utils import setup_logging
from .media import (
    GateResult,
    QualityGateError,
    mux_final,
    preprocess_video,
    quality_gate,
    require_media_tools,
)
from .queue import LinkQueue, QueueError
from .seen import SeenStore
from .stock import StockError, stock_candidates
from . import instagram as instagram_mod
from .upload import (
    UploadMetadata,
    UploadOutcome,
    UploadResult,
    build_metadata,
    has_any_upload_credentials,
    upload_all,
)

log = logging.getLogger("vta.pipeline")

SUPPORTED_SOURCES = (
    "auto",
    "queue",
    "stock",
    "local",
    "sample",
    "profile",
    "instagram",
    "backup",
)


class PipelineError(RuntimeError):
    def __init__(self, message: str, *, state_dirty: bool = False):
        super().__init__(message)
        self.state_dirty = state_dirty


class DailyGuardSkip(Exception):
    """Raised when today's IST date already has a real upload."""


class UploadFailedError(PipelineError):
    def __init__(
        self,
        message: str,
        *,
        result: "RunResult",
        outcome: UploadOutcome,
        record: dict[str, Any],
    ):
        super().__init__(message)
        self.result = result
        self.outcome = outcome
        self.record = record


@dataclass
class RunResult:
    source: SourceItem
    final_path: Path
    style: str
    duration: float
    effective_dry_run: bool
    state_dirty: bool
    mode: str
    acquired: AcquiredMedia | None
    animation: Any | None
    gate: GateResult | None
    metadata: UploadMetadata | None
    uploads: list[UploadResult]
    record: dict[str, Any]

    def as_report(self) -> dict[str, Any]:
        is_sample = self.mode == "sample" or self.source.key.startswith("sample:")
        report: dict[str, Any] = {
            "ok": True,
            "mode": self.mode,
            "source": self.source.to_public_dict(),
            "style": self.style,
            "style_display": "Original (no filter)",
            "duration": round(self.duration, 3),
            "effective_dry_run": self.effective_dry_run,
            "state_updated": self.state_dirty,
            "final_path": str(self.final_path),
            "file_size_bytes": self.final_path.stat().st_size if self.final_path.exists() else 0,
            "metadata": self.metadata.as_dict() if self.metadata else None,
            "acquisition": self.acquired.as_dict() if self.acquired else None,
            "animation": self.animation.as_dict() if self.animation else None,
            "quality_gate": self.gate.as_dict() if self.gate else None,
            "uploads": [upload.as_dict() for upload in self.uploads],
        }
        if is_sample:
            report["sample"] = True
        return report


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


IST = timezone(timedelta(hours=5, minutes=30))


def _ist_day_from_timestamp(raw: Any) -> date | None:
    """Convert an upload-log timestamp to its IST calendar date."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(IST).date()


def _record_has_real_upload(record: Mapping[str, Any]) -> bool:
    """True when an upload-log record contains at least one real upload."""
    if record.get("effective_dry_run") is True:
        return False
    uploads = record.get("uploads")
    if not isinstance(uploads, list):
        return False
    return any(
        isinstance(item, Mapping) and item.get("status") == "uploaded"
        for item in uploads
    )


def has_real_upload_on_ist_date(log_file: Path, target_day: date) -> bool:
    """Check upload_log.jsonl for a real upload on the given IST date."""
    path = Path(log_file)
    if not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        if _ist_day_from_timestamp(record.get("timestamp")) != target_day:
            continue
        if _record_has_real_upload(record):
            return True
    return False


def _local_source(path: Path, *, label: str, key_prefix: str = "local") -> SourceItem:
    resolved = Path(path).resolve()
    return SourceItem(
        key=f"{key_prefix}:{resolved.name}",
        kind="local",
        url=str(resolved),
        download_url=str(resolved),
        page_url="",
        label=label,
        source_id=resolved.stem,
    )


def _source_for_log(source: SourceItem) -> dict[str, Any]:
    """Upload-log view: the processed queue link is not retained."""
    data = source.to_public_dict()
    if source.kind == "queue":
        data["url"] = "(removed after processing)"
        data["page_url"] = ""
    return data


def _state_mode(settings: Settings, source: SourceItem, env: Mapping[str, str]) -> bool:
    """True when this run should persist queue/seen/upload-log changes."""
    return (
        not settings.dry_run
        and source.kind in ("queue", "stock", "profile", "instagram", "backup")
        and has_any_upload_credentials(env)
    )


def resolve_candidates(
    settings: Settings,
    source_mode: str,
    input_path: str | Path | None,
    seen: SeenStore,
    *,
    env: Mapping[str, str],
    day: date,
) -> tuple[list[SourceItem], str]:
    """Return candidate sources in priority order and the resolved mode."""
    if source_mode not in SUPPORTED_SOURCES:
        raise PipelineError(f"unsupported source mode: {source_mode!r}")
    if source_mode == "local":
        if not input_path:
            raise PipelineError("--source local requires --input PATH")
        path = Path(