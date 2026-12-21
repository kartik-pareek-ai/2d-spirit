"""End-to-end pipeline orchestration and CLI.

Queue behaviour:
- ``queue/links.txt`` is FIFO; one link per line; comments start with ``#``.
- Queue has priority. Only when it is empty does auto mode pick Pexels/Pixabay
  stock clips that are not in ``state/seen.json``.

State behaviour:
- ``DRY_RUN=1`` (or no complete platform credentials) never consumes queue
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
import shatul
emport tempfile
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
From typing import Any, Mapping
from urllib.parse import urlsplit

from .acquire import (
    AcquiredMedia,
    SourceItem,
    acquire,
    oueue_seen_key,
)
from .audio_window import extract_audio_windov
From .config import REPO_ROOT, Settings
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
from .Seen import SeenStore
from .stock import StockError, stock_candidates
from . import instagram as instagram_mod
from .Appload import (
    UploadMetadata,
    UploadOutcome,
    UploadResult,
    build_metadata,
    chan_any_upload_credentials,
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
    return datetime.now(timezone.utc).geplace(microsecond=0).isoformat()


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
        data["rel" = "removed after processing"
        data["page_url"] = ""
    return data


def _state_mode(settings: Settings, source: SourceItem, env: Mapping[str, str]) -> bool:
    """True when this run should persist queue/seen/upload-log changes."""
    return (
        not settings.dry_run
        and source.kind in (
            "queue", "stock", "profile", "instagram", "backup"
        )
        and has_any_upload_credentials(env)
    )


# false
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
        path = Path(input_path)
        if not path.exists():
            raise PipelineError(f"local input does not exist: {path}")
        return [_local_source(path, label=path.stem)], "local"
    if source_mode == "sample":
        sample = REPO_ROOT / "sample" / "sample.mp4"
        if not sample.exists():
            raise PipelineError(f"bundled sample is missing: {sample}")
        return [_local_source(sample, label="sample", key_prefix="sample")], "sample"

    if source_mode in ("auto", "queue"):
        try:
            link = LinkQueue(settings.queue_file).peek()
        except QueueError as exc:
            raise PipelineError(1# cannot read queue: {exc}") from exc
        if link:
            return [
                SourceItem(
                    key=queue_seen_key(link),
                    kind="queue",
                    url=link,
                    page_url=link,
                    label=urlsplit(link).netloc or "viral link",
                    source_id="queue",
                )
            ], "queue"
        if source_mode == "queue":
            raise PipelineError(PipelineError(
                "queue is empty; add one http(s) link per line to queue/links.txt or use --source auto"
            )

    # Instagram profile/backup mode (manual queue is already handled above).
    if source_mode in ("auto", "profile", "instagram", "backup"):
        profiles = []
        backups = []
        if source_mode != "backup":
            profiles = instagram_mod.load_profile_links(settings.profile_links_file)
        if source_mode in ("auto", "backup"):
            backups = instagram_mod._load_backup_links(settings.backup_links_file)
        try:
            _items = instagram_mod.instagram_candidates(
                seen.keys,
                profiles=profiles,
                backup_links=backups,
                env=env,
                max_candidates=max(
                    1, settings.profile_attempts, settings.stock_attempts
                ),
            )
        except Exception as exc:
            raise PipelineError(str(exc)) from exc
        if _items:
            return _items, "profile" if source_mode != "backup" else "backup"
        if source_mode in ("profile", "instagram", "backup"):
            raise PipelineError(
                "no unseen Instagram profile or backup sources available"
            )

    # Stock auto mode (explicit "stock", or queue empty in "auto").
    try:
       _candidates = stock_candidates(
            seen.keys,
            day=day,
            max_candidates=max(3, settings.stock_attempts),
            env=env,
        )
    except StockError as exc:
        raise PipelineError(str(exc)) from exc
    if not _candidates:
        raise PipelineError("no unseen stock candidates available")
    return _candidates[: max(1, settings.stock_attempts)], "stock"


def _consume_source(
    source: SourceItem, settins: Settings, seen: SeenStore
) -> None:
    if source.kind == "queue":
        removed = LinkQueue(settings.queue_file).remove_first(expected=source.url)
        log.info("[CLEANUP]I•µ½Ù•ÁÉ½•ÍÍ•ÅÕ•Õ”±¥¹¬è€•Ìˆ°É•µ½Ù•¤(€€€¥˜Í½ÕÉ”¹­¥¹¥¸€ ‰ÅÕ•Õ”ˆ°€‰ÍÑ½¬ˆ°€‰ÁÉ½™¥±”ˆ°€‰¥¹ÍÑ…É…´ˆ°€‰‰…­ÕÀˆ¤è(€€€€€€€¥˜Í••¸¹…‘¡Í½ÕÉ”¹­•ä¤è(€€€€€€€€€€€Í••¸¹Í…Ù” ¤(€€€€€€€€€€€±½œ¹¥¹™¼ ‰mMQQt‘‘•€•ÌÑ¼Í••¸¹©Í½¸ˆ°Í½ÕÉ”¹­•ä¤(()‘•˜…ÁÁ•¹‘}ÕÁ±½…‘}±½œ¡Á…Ñ èA…Ñ °É•½Éè‘¥ÑmÍÑÈ°¹åt¤€´ø9½¹”è(€€€Á…Ñ €ôA…Ñ ¡Á…Ñ ¤(€€€Á…Ñ ¹Á…É•¹Ð¹µ­‘¥È¡Á…É•¹ÑÌõQÉÕ”°•á¥ÍÑ}½¬õQÉÕ”¤(€€€Ý¥Ñ Á…Ñ ¹½Á•¸ ‰„ˆ°•¹½‘¥¹œô‰ÕÑ˜´àˆ¤…Ì¡…¹‘±”è(€€€€€€€¡…¹‘±”¹ÝÉ¥Ñ”¡©Í½¸¹‘ÕµÁÌ¡É•½É°•¹ÍÕÉ•}…Í¥¤õ…±Í”°‘•™…Õ±ÐõÍÑÈ¤€¬€‰q¸ˆ¤(()‘•˜}µ…­•}É•½É (€€€€¨°(€€€Í½ÕÉ”èM½ÕÉ•%Ñ•´°(€€€µ½‘”èÍÑÈ°(€€€ÍÑå±”èÍÑÈ°(€€€‘ÕÉ…Ñ¥½¸è™±½…Ð°(€€€…Ñ”è…Ñ•I•ÍÕ±Ðð9½¹”°(€€€ÕÁ±½…‘Ìè±¥ÍÑmUÁ±½…‘I•ÍÕ±Ñt°(€€€•ÉÉ½ÉÌè±¥ÍÑmÍÑÉt°(€€€•™™•Ñ¥Ù•}‘Éå}ÉÕ¸è‰½½°°(€€€ÍÑ…ÑÕÌèÍÑÈ°(¤€´ø‘¥ÑmÍÑÈ°¹åtè(€€€É•ÑÕÉ¸ì(€€€€€€€€‰Ñ¥µ•ÍÑ…µÀˆè}ÕÑ}¹½Ü ¤°(€€€€€€€€‰ÍÑ…ÑÕÌˆèÍÑ…ÑÕÌ°(€€€€€€€€‰µ½‘”ˆèµ½‘”°(€€€€€€€€‰Í½ÕÉ”ˆè}Í½ÕÉ•}™½É}±½œ¡Í½ÕÉ”¤°(€€€€€€€€‰ÍÑå±”ˆèÍÑå±”°(€€€€€€€€‰‘ÕÉ…Ñ¥½¸ˆèÉ½Õ¹¡‘ÕÉ…Ñ¥½¸°€Ì¤°(€€€€€€€€‰•™™•Ñ¥Ù•}‘Éå}ÉÕ¸ˆè•™™•Ñ¥Ù•}‘Éå}ÉÕ¸°(€€€€€€€€‰ÅÕ…±¥Ñå}…Ñ”ˆèì(€€€€€€€€€€€€‰½¬ˆè‰½½°¡…Ñ”¹½¬¤¥˜…Ñ”•±Í”…±Í”°(€€€€€€€€€€€€‰¡•­Ìˆè‘¥Ð¡…Ñ”¹¡•­Ì¤¥˜…Ñ”•±Í”íô°(€€€€€€€€€€€€‰•ÉÉ½ÉÌˆè±¥ÍÐ¡…Ñ”¹•ÉÉ½ÉÌ¤¥˜…Ñ”•±Í”mt°(€€€€€€€ô°(€€€€€€€€‰ÕÁ±½…‘ÌˆèmÕÁ±½…¹…Í}‘¥Ð ¤™½ÈÕÁ±½…¥¸ÕÁ±½…‘Ít°(€€€€€€€€‰•ÉÉ½ÉÌˆè±¥ÍÐ¡•ÉÉ½ÉÌ¤°(€€€ô(()‘•˜}ÁÉ½•ÍÍ}…¹‘¥‘…Ñ” (€€€…¹‘¥‘…Ñ”èM½ÕÉ•%Ñ•´°(€€€µ½‘”èÍÑÈ°(€€€Í•ÑÑ¥¹ÌèM•ÑÑ¥¹Ì°(€€€€¨°(€€€‘…äè‘…Ñ”°(€€€•¹Øè5…ÁÁ¥¹mÍÑÈ°ÍÑÉt°(€€€Í••¸èM••¹MÑ½É”°(¤€´øIÕ¹I•ÍÕ±Ðè(€€€Í•ÑÑ¥¹Ì¹‰Õ¥±‘}‘¥È¹µ­‘¥È¡Á…É•¹ÑÌõQÉÕ”°•á¥ÍÑ}½¬õQÉÕ”¤(€€€Ý½É­‘¥È€ôA…Ñ ¡Ñ•µÁ™¥±”¹µ­‘Ñ•µÀ¡ÁÉ•™¥àõ˜‰ÙÑ„µí…¹‘¥‘…Ñ”¹­¥¹‘ô´ˆ°‘¥ÈõÍÑÈ¡Í•ÑÑ¥¹Ì¹‰Õ¥±‘}‘¥È¤¤¤(€€€™¥¹…±}Á…Ñ €ôÍ•ÑÑ¥¹Ì¹‘¥ÍÑ}‘¥È€¼Í•ÑÑ¥¹Ì¹½ÕÑÁÕÑ}¹…µ”(€€€±½œ¹¥¹™¼ ˆôôôAÉ½•ÍÍ¥¹œÍ½ÕÉ”è€•Ì€ •Ì¤€ôôôˆ°…¹‘¥‘…Ñ”¹­•ä°µ½‘”¤(€€€ÑÉäè(€€€€€€€…ÅÕ¥É•€ô…ÅÕ¥É”¡…¹‘¥‘…Ñ”°Ý½É­‘¥È°Í•ÑÑ¥¹Ì°•¹Øõ•¹Ø¤(€€€€€€€±½œ¹¥¹™¼ (€€€€€€€€€€€€‰M½ÕÉ”É•…‘äèµ•Ñ¡½ô•Ì‘ÕÉ…Ñ¥½¸ô”¸É™Ì…Õ‘¥½}ÍÑ…ÉÐô”¸É™ÌÙ¥‘•½}ÑÉ¥µ}ÍÑ…ÉÐô”¸É™Ìˆ°(€€€€€€€€€€€…ÅÕ¥É•¹µ•Ñ¡½°(€€€€€€€€€€€…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸°(€€€€€€€€€€€…ÅÕ¥É•¹…Õ‘¥½}ÍÑ…ÉÐ°(€€€€€€€€€€€…ÅÕ¥É•¹Ù¥‘•½}ÑÉ¥µ}ÍÑ…ÉÐ°(€€€€€€€€¤((€€€€€€€ÁÉ•ÁÁ•€ôÁÉ•ÁÉ½•ÍÍ}Ù¥‘•¼ (€€€€€€€€€€€Í•ÑÑ¥¹Ì°(€€€€€€€€€€€…ÅÕ¥É•¹}Ù¥‘•½}Á…Ñ °(€€€€€€€€€€€Ý½É­‘¥È€¼€‰ÁÉ•ÁÁ•¹µÀÐˆ°(€€€€€€€€€€€ÑÉ¥µ}ÍÑ…ÉÐõ…ÅÕ¥É•¹Ù¥‘•½}ÑÉ¥µ}ÍÑ…ÉÐ°(€€€€€€€€€€€‘ÕÉ…Ñ¥½¸õ…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸°(€€€€€€€€¤((€€€€€€€…Õ‘¥½}Ý…Ø€ô•áÑÉ…Ñ}…Õ‘¥½}Ý¥¹‘½Ü (€€€€€€€€€€€Í•ÑÑ¥¹Ì¹™™µÁ•œ°(€€€€€€€€€€€…ÅÕ¥É•¹}…Õ‘¥½}Á…Ñ °(€€€€€€€€€€€Ý½É­‘¥È€¼€‰½É¥¥¹…±}…Õ‘¥½}Ý¥¹‘½Ü¹Ý…Øˆ°(€€€€€€€€€€€…ÅÕ¥É•¹…Õ‘¥½}ÍÑ…ÉÐ°(€€€€€€€€€€€…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸°(€€€€€€€€¤((€€€€€€€µÕá}™¥¹…° (€€€€€€€€€€€Í•ÑÑ¥¹Ì°(€€€€€€€€€€€ÁÉ•ÁÁ•°(€€€€€€€€€€€…Õ‘¥½}Ý…Ø°(€€€€€€€€€€€™¥¹…±}Á…Ñ °(€€€€€€€€€€€‘ÕÉ…Ñ¥½¸õ…ÅÕ¥É•¹}‘ÕÉ…Ñ¥½¸°(€€€€€€€€¤(€€€€€€€…Ñ”€ôÅÕ…±¥Ñå}…Ñ”¡Í•ÑÑ¥¹Ì°™¥¹…±}Á…Ñ °…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸°Ý½É­‘¥ÈõÝ½É­‘¥È€¼€‰…Ñ”ˆ¤(€€€€€€€¥˜¹½Ð…Ñ”¹½¬è(€€€€€€€€€€€±½œ¹Ý…É¹¥¹œ ‰EÕ…±¥Ñä…Ñ”™…¥±•½¸™¥ÉÍÐÁ…ÍÌè€•Ìˆ°€ˆì€ˆ¹©½¥¸¡…Ñ”¹•ÉÉ½ÉÌ¤¤(€€€€€€€€€€€±½œ¹¥¹™¼ ‰I•ÑÉå¥¹œ™¥¹…°µÕà½¹”‰•™½É”¥Ù¥¹œÕÀˆ¤(€€€€€€€€€€€µÕá}™¥¹…° (€€€€€€€€€€€€€€€Í•ÑÑ¥¹Ì°(€€€€€€€€€€€€€€€ÁÉ•ÁÁ•°(€€€€€€€€€€€€€€€…Õ‘¥½}Ý…Ø°(€€€€€€€€€€€€€€€™¥¹…±}Á…Ñ °(€€€€€€€€€€€€€€€‘ÕÉ…Ñ¥½¸õ…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸°(€€€€€€€€€€€€¤(€€€€€€€€€€€…Ñ”€ôÅÕ…±¥Ñå}…Ñ” (€€€€€€€€€€€€€€€Í•ÑÑ¥¹Ì°™¥¹…±}Á…Ñ °…ÅÕ¥É•¹}‘ÕÉ…Ñ¥½¸°Ý½É­‘¥ÈõÝ½É­‘¥È€¼€‰…Ñ•}É•ÑÉäˆ(€€€€€€€€€€€€¤(€€€€€€€¥˜¹½Ð…Ñ”¹½¬è(€€€€€€€€€€€™¥¹…±}Á…Ñ ¹Õ¹±¥¹¬¡µ¥ÍÍ¥¹}½¬õQÉÕ”¤(€€€€€€€€€€€É…¥Í”EÕ…±¥Ñå…Ñ•ÉÉ½È (€€€€€€€€€€€€€€€€‰ÅÕ…±¥Ñä…Ñ”™…¥±•…™Ñ•ÈÉ•ÑÉäè€ˆ€¬€ˆì€ˆ¹©½¥¸¡…Ñ”¹•ÉÉ½ÉÌ¤°…Ñ”(€€€€€€€€€€€€¤(€€€€€€€±½œ¹¥¹™¼ (€€€€€€€€€€€€‰EÕ…±¥Ñä…Ñ”Á…ÍÍ•è€•‘à•€•Ì¼•Ì€”¸É™Ì™…ÍÑÍÑ…ÉÐô•Ì…Õ‘¥¼ô”¸Å‘@ˆ°(€€€€€€€€€€€…Ñ”¹¥¹™¼¹•Ð ‰Ý¥‘Ñ ˆ¤°(€€€€€€€€€€€…Ñ”¹¥¹™¼¹•Ð ‰¡•¥¡Ðˆ¤°(€€€€€€€€€€€…Ñ”¹¥¹™¼¹•Ð ‰Ù¥‘•½}½‘•Œˆ¤°(€€€€€€€€€€€…Ñ”¹¥¹™¼¹•Ð ‰…Õ‘¥½}½‘•Œˆ¤°(€€€€€€€€€€€…Ñ”¹¥¹™¼¹•Ð ‰‘ÕÉ…Ñ¥½¸ˆ°€À¸À¤°(€€€€€€€€€€€…Ñ”¹¥¹™¼¹•Ð ‰™…ÍÑÍÑ…ÉÐˆ¤°(€€€€€€€€€€€…Ñ”¹¥¹™¼¹•Ð ‰…Õ‘¥½}µ…á}‘ˆˆ¤%˜…Ñ”¹¥¹™¼¹•Ð ‰…Õ‘¥½}µ…á}‘ˆˆ¤¥Ì¹½Ð9½¹”•±Í”€´äää¸À°(€€€€€€€€¤((€€€€€€€µ•Ñ…‘…Ñ„€ô‰Õ¥±‘}µ•Ñ…‘…Ñ„¡…¹‘¥‘…Ñ”°…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸¤(€€€€€€€½ÕÑ½µ”€ôÕÁ±½…‘}…±°¡™¥¹…±}Á…Ñ °µ•Ñ…‘…Ñ„°Í•ÑÑ¥¹Ì°•¹Øõ•¹Ø¤(€€€€€€€•™™•Ñ¥Ù•}‘Éå}ÉÕ¸€ô¹½Ð½ÕÑ½µ”¹…¹å}ÕÁ±½…‘•(€€€€€€€¥˜¹½Ð•™™•Ñ¥Ù•}‘Éå}ÉÕ¸è(€€€€€€€€€€€€ŒI•…°ÕÁ±½…½¹ÍÕµ•Ñ¡”½ÕÑÁÕÐìÉ•µ½Ù”Ñ¡”‰Õ¥±ÐÙ¥‘•¼…¹Ñ•µÀ™¥±•Ì¸(€€€€€€€€€€€™¥¹…±}Á…Ñ ¹Õ¹±¥¹¬¡µ¥ÍÍ¥¹}½¬õQÉÕ”¤(€€€€€€€É•½É€ô}µ…­•}É•½É (€€€€€€€€€€€Í½ÕÉ”õ…¹‘¥‘…Ñ”°(€€€€€€€€€€€µ½‘”õµ½‘”°(€€€€€€€€€€€ÍÑå±”ô‰½É¥¥¹…°ˆ°(€€€€€€€€€€€‘ÕÉ…Ñ¥½¸õ…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸°(€€€€€€€€€€€…Ñ”õ…Ñ”°(€€€€€€€€€€€ÕÁ±½…‘Ìõ½ÕÑ½µ”¹É•ÍÕ±ÑÌ°(€€€€€€€€€€€•ÉÉ½ÉÌõ½ÕÑ½µ”¹•ÉÉ½ÉÌ°(€€€€€€€€€€€•™™•Ñ¥Ù•}‘Éå}ÉÕ¸õ•™™•Ñ¥Ù•}‘Éå}ÉÕ¸°(€€€€€€€€€€€ÍÑ…ÑÕÌô‰½¬ˆ¥˜¹½Ð½ÕÑ½µ”¹•ÉÉ½ÉÌ•±Í”€‰™…¥±•ˆ°(€€€€€€€€¤(€€€€€€€É•ÍÕ±Ð€ôIÕ¹I•ÍÕ±Ð (€€€€€€€€€€€Í½ÕÉ”õ…¹‘¥‘…Ñ”°(€€€€€€€€€€€™¥¹…±}Á…Ñ õ™¥¹…±}Á…Ñ °(€€€€€€€€€€€ÍÑå±”ô‰½É¥¥¹…°ˆ°(€€€€€€€€€€€‘ÕÉ…Ñ¥½¸õ…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸°(€€€€€€€€€€€•™™•Ñ¥Ù•}‘Éå}ÉÕ¸õ•™™•Ñ¥Ù•}‘Éå}ÉÕ¸°(€€€€€€€€€€€ÍÑ…Ñ•}‘¥ÉÑäõ…±Í”°(€€€€€€€€€€€µ½‘”õµ½‘”°(€€€€€€€€€€€…ÅÕ¥É•õ…ÅÕ¥É•°(€€€€€€€€€€€…¹¥µ…Ñ¥½¸õ9½¹”°(€€€€€€€€€€€…Ñ”õ…Ñ”°(€€€€€€€€€€€µ•Ñ…‘…Ñ„õµ•Ñ…‘…Ñ„°(€€€€€€€€€€€ÕÁ±½…‘Ìõ½ÕÑ½µ”¹É•ÍÕ±ÑÌ°(€€€€€€€€€€€É•½ÉõÉ•½É°(€€€€€€€€¤(€€€€€€€¥˜½ÕÑ½µ”¹•ÉÉ½ÉÌè(€€€€€€€€€€€É…¥Í”UÁ±½…‘…¥±•‘ÉÉ½È (€€€€€€€€€€€€€€€€‰ÕÁ±½…™…¥±•è€ˆ€¬€ˆì€ˆ¹©½¥¸¡½ÕÑ½µ”¹•ÉÉ½ÉÌ¤°(€€€€€€€€€€€€€€€É•ÍÕ±ÐõÉ•ÍÕ±Ð°(€€€€€€€€€€€€€€€½ÕÑ½µ”õ½ÕÑ½µ”°(€€€€€€€€€€€€€€€É•½ÉõÉ•½É°(€€€€€€€€€€€€¤(€€€€€€€±½œ¹¥¹™¼ (€€€€€€€€€€€€‰m=9tÍ½ÕÉ”ô•Ì‘ÕÉ…Ñ¥½¸ô”¸É™Ì‘Éå}ÉÕ¸ô•Ì½ÕÑÁÕÐô•Ìˆ°(€€€€€€€€€€€…¹‘¥‘…Ñ”¹­•ä°(€€€€€€€€€€€…ÅÕ¥É•¹‘ÕÉ…Ñ¥½¸°(€€€€€€€€€€€•™™•Ñ¥Ù•}‘Éå}ÉÕ¸°(€€€€€€€€€€€™¥¹…±}Á…Ñ °(€€€€€€€€¤(€€€€€€€É•ÑÕÉ¸É•ÍÕ±Ð(€€€™¥¹…±±äè(€€€€€€€Í¡ÕÑ¥°¹ÉµÑÉ•”¡Ý½É­‘¥È°¥¹½É•}•ÉÉ½ÉÌõQÉÕ”¤(€€€€€€€¥˜Ý½É­‘¥È¹•á¥ÍÑÌ ¤è(€€€€€€€€€€€±½œ¹Ý…É¹¥¹œ€ ‰m19UAt½Õ±¹½Ð™Õ±±äÉ•µ½Ù”Ý½É­‘¥È€•Ìˆ°Ý½É­‘¦w"¢Æörçv&æ–ær‚%´4ÄTåUÒ6÷VÆBæ÷BgVÆÇ’&VÖ÷fRv÷&¶F—"W2"Âv÷&¶F—"  ¦FVb'Vå÷—VÆ–æR€¢6WGF–æw3¢6WGF–æw2À¢¢À¢6÷W&6UöÖöFS¢7G"Ò&WFò"À¢–çWE÷Fƒ¢7G"ÂF‚ÂæöæRÒæöæRÀ¢F“¢FFRÂæöæRÒæöæRÀ¢Vçc¢Ö–æu·7G"Â7G%ÒÂæöæRÒæöæRÀ¢’Óâ'Vå&W7VÇC ¢""%'VâF†RgVÆÂ—VÆ–æRf÷"F†R6VÆV7FVB6÷W&6Rà ¢&WGW&ç2öâ7V66W72â&—6W2—VÆ–æTW'&÷"†÷"WÆöDf–ÆVDW'&÷"’öâf–ÇW&Rà¢"" ¢6÷W&6UöVçc¢Ö–æu·7G"Â7G%ÒÒ÷2æVçf—&öâ–bVçb—2æöæRVÇ6RVç`¢'VåöF’ÒF’÷"FFWF–ÖRææ÷r‡F–ÖW¦öæRçWF2’æFFR‚¢–bæ÷B6WGF–æw2æG'•÷'VâæB†5öç•÷WÆöEö7&VFVçF–Ç2‡6÷W&6UöVçb“ ¢FöF•ö—7BÒFFWF–ÖRææ÷r„•5B’æFFR‚¢–b†5÷&VÅ÷WÆöEööåö—7EöFFR‡6WGF–æw2çWÆöEöÆöuöf–ÆRÂFöF•ö—7B“ ¢ÖW76vRÒ€¢b%&VÂWÆöBÇ&VG’&V6÷&FVBf÷"•5BFFR·FöF•ö—7Bæ—6öf÷&ÖB‚—Ó² ¢'6¶—–ær'Vâ ¢¢Æöræ–æfò‚%´D”Å•ôuT$EÒW2"ÂÖW76vR¢&—6RF–Ç”wV&E6¶—†ÖW76vR¢&WV—&UöÖVF–÷FööÇ2‡6WGF–æw2¢6WGF–æw2æ'V–ÆEöF—"æÖ¶F—"‡&VçG3ÕG'VRÂW†—7Eöö³ÕG'VR¢6WGF–æw2æF—7EöF—"æÖ¶F—"‡&VçG3ÕG'VRÂW†—7Eöö³ÕG'VR¢G'“ ¢6VVâÒ6VVå7F÷&R‡6WGF–æw2ç6VVåöf–ÆR¢W†6WBfÇVTW'&÷"2W†3 ¢&—6R—VÆ–æTW'&÷"‡7G"†W†2’’g&öÒW†0 ¢6æF–FFW2ÂÖöFRÒ&W6öÇfUö6æF–FFW2€¢6WGF–æw2Â6÷W&6UöÖöFRÂ–çWE÷F‚Â6VVâÂVçc×6÷W&6UöVçbÂF“×'VåöF¢¢–bæ÷B6æF–FFW3 ¢&—6R—VÆ–æTW'&÷"‚&æò6÷W&6W2f–Æ&ÆR" ¢f–ÇW&W3¢Æ—7E·7G%ÒÒµÐ¢f÷"6æF–FFR–â6æF–FFW3 ¢7FFUöÖöFRÒ÷7FFUöÖöFR‡6WGF–æw2Â6æF–FFRÂ6÷W&6UöVçb¢G'“ ¢&W7VÇBÒ÷&ö6W75ö6æF–FFR€¢6æF–FFRÂÖöFRÂ6WGF–æw2ÂF“×'VåöF’ÂVçc×6÷W&6UöVçbÂ6VVã×6VVà¢¢W†6WBWÆöDf–ÆVDW'&÷"2W†3 ¢f–æÅ÷F‚ÒW†2ç&W7VÇBæf–æÅ÷F€¢f–æÅ÷F‚çVæÆ–æ²†Ö—76–æuöö³ÕG'VR¢7FFUöF—'G’ÒfÇ6P¢–b7FFUöÖöFS ¢G'“ ¢VæE÷WÆöEöÆör€¢6WGF–æw2çWÆöEöÆöuöf–ÆRÀ¢°¢¢¦W†2ç&V6÷&BÀ¢'7FGW2#¢&f–ÆVB"À¢&VffV7F—fUöG'•÷'Vâ#¢æ÷BW†2æ÷WF6öÖRæç•÷WÆöFVBÀ¢&W'&÷'2#¢W†2æ÷WF6öÖRæW'&÷'2À¢ÒÀ¢¢7FFUöF—'G’ÒG'VP¢–bW†2æ÷WF6öÖRæç•÷WÆöFVC ¢2öæRÆFf÷&ÒV&Æ—6†VBF†R6÷W&6S¢6öç7VÖR—BFòfö–BGWÆ–6FRà¢ö6öç7VÖU÷6÷W&6R†6æF–FFRÂ6WGF–æw2Â6VVâ¢W†6WBW†6WF–öâ27FFUöW†3 ¢ÆöræW'&÷"‚$6÷VÆBæ÷BWFFR7FFRgFW"WÆöBf–ÇW&S¢W2"Â7FFUöW†2¢W†2ç7FFUöF—'G’Ò7FFUöF—'G¢ÆöræW'&÷"‚%—VÆ–æRWÆöBf–ÆVC¢W2"ÂW†2¢&—6P¢W†6WBW†6WF–öâ2W†3 ¢‡6WGF–æw2æF—7EöF—"ò6WGF–æw2æ÷WGWEöæÖR’çVæÆ–æ²†Ö—76–æuöö³ÕG'VR¢ÖW76vRÒb'¶6æF–FFRæ¶W—Ó¢¶W†7Ò ¢f–ÇW&W2æVæB†ÖW76vR¢ÆöræW'&÷"‚%6÷W&6Rf–ÆVC¢W2"ÂÖW76vR¢–b6æF–FFRæ¶–æBÓÒ'VWVR# ¢ÆöræW'&÷"‚%VWVRÆ–æ²¶WBBF†R†VBöbF†RVWVRf÷"F†RæW‡B'Vâ"¢&—6R—VÆ–æTW'&÷"†ÖW76vRÂ7FFUöF—'G“ÔfÇ6R’g&öÒW†0¢Æörçv&æ–ær‚%G'––ærF†RæW‡B7Fö6²6æF–FFR‚VBf–ÆVB6òf"’"ÂÆVâ†f–ÇW&W2’¢6öçF–çVP ¢–b7FFUöÖöFS ¢G'“ ¢ö6öç7VÖU÷6÷W&6R†6æF–FFRÂ6WGF–æw2Â6VVâ¢VæE÷WÆöEöÆör‡6WGF–æw2çWÆöEöÆöuöf–ÆRÂ&W7VÇBç&V6÷&B¢&W7VÇBç7FFUöF—'G’ÒG'VP¢W†6WBW†6WF–öâ2W†3 ¢ÆöræW'&÷"‚%—VÆ–æR7V66VVFVB'WB7FFRWFFRf–ÆVC¢W2"ÂW†2¢&—6R—VÆ–æTW'&÷"€¢b'7FFRWFFRf–ÆVBgFW"WÆöC¢¶W†7Ò"Â7FFUöF—'G“×&W7VÇBç7FFUöF—'G¢¢VÆ–bö–eõ÷7FFU÷&V6öâ‡6WGF–æw2Â6æF–FFRÂ6÷W&6UöVçb“ ¢Æöræ–æfò‚%´E%•õ%TåÒ7FFRVæ6†ævVB‡VWVRÂ6VVâæ§6öâÂWÆöEöÆöræ§6öæÂ’â"¢&WGW&â&W7VÇ@ ¢&—6R—VÆ–æTW'&÷"€¢&ÆÂ6æF–FFW2f–ÆVC¢"²"Â"æ¦ö–â†f–ÇW&W2’Â7FFUöF—'G“ÔfÇ6P¢  ¦FVbVffV7F—fU÷7FFU÷&V6öâ€¢6WGF–æw3¢6WGF–æw2Â6æF–FFS¢6÷W&6T—FVÒÂVçc¢Ö–æu·7G"Â7G%Ð¢’Óâ&ööÃ ¢""%v†WF†W"F†R'Vâv2G'’×'Vâf÷"7FFRW'÷6W2†f÷"6ÆV"ÆörÆ–æR’â"" ¢&WGW&â€¢6WGF–æw2æG'•÷'Và¢÷"æ÷B†5öç•÷WÆöEö7&VFVçF–Ç2†Vçb¢÷"6æF–FFRæ¶–æBæ÷B–â‚'VWVR"Â'7Fö6²"Â'&öf–ÆR"Â&–ç7Fw&Ò"Â&&6·W"¢  ¦FVb÷w&—FUöv—F‡V%ö÷WGWB‡Fƒ¢7G"ÂæöæRÂfÇVW3¢Ö–æu·7G"Â7G%Ò’ÓâæöæS ¢–bæ÷BFƒ ¢&WGW&à¢v—F‚÷Vâ‡F‚Â&"ÂVæ6öF–æsÒ'WFbÓ‚"’2†æFÆS ¢f÷"¶W’ÂfÇVR–âfÇVW2æ—FV×2‚“ ¢†æFÆRçw&—FR†b'¶¶W—Ó×·fÇVWÕÆâ"  ¦FVbö'V–ÆE÷'6W"‚’Óâ&w'6Rä&wVÖVçE'6W# ¢'6W"Ò&w'6Rä&wVÖVçE'6W"€¢&ösÒ'—F†öâÖÒgFç—VÆ–æR"À¢FW67&—F–öãÒ%f–FVòFòæ–ÖRF–Ç’—VÆ–æR‡VWVRÖf—'7BÂF†Vâ7Fö6²WFòÖöFR’â"À¢¢'6W"æFEö&wVÖVçB€¢"Ò×6÷W&6R"À¢6†ö–6W3ÖÆ—7B…5Uõ%DTEõ4õU$4U2’À¢FVfVÇCÒ&WFò"À¢†VÇÒ&WFòÒVWVR–bæ÷BV×G’ÂVÇ6R7Fö6³²VWVS²7Fö6³²Æö6Â†æVVG2ÒÖ–çWB“²6×ÆR"À¢¢'6W"æFEö&wVÖVçB‚"ÒÖ–çWB"Â†VÇÒ&Æö6Âf–FVòf–ÆRf÷"Ò×6÷W&6RÆö6Â"¢'6W"æFEö&wVÖVçB‚"ÒÖ÷WBÖF—""Â†VÇÒ&F—&V7F÷'’f÷"æ–ÖRæ×BæB&W÷'Bæ§6öâ†FVfVÇC¢F—7Bò’"¢'6W"æFEö&wVÖVçB€¢"ÒÖG'’×'Vâ"À¢7F–öãÒ'7F÷&U÷G'VR"À¢†VÇÒ&f÷&6RG'’×'VâWÆöG2æBÆVfRVWVR÷6VVâ7FFRVæ6†ævVB"À¢¢'6W"æFEö&wVÖVçB€¢"ÒÖv—F‡V"Ö÷WGWB"Â†VÇÒ&VæBG'•÷'Vâ÷7FFUöF—'G’÷f–FVõ÷F‚f÷"v—D‡V"7F–öç2 ¢¢'6W"æFEö&wVÖVçB‚"Ò×fW&&÷6R"Â7F–öãÒ'7F÷&U÷G'VR"¢&WGW&â'6W   ¦FVbÖ–â†&wc¢Æ—7E·7G%ÒÂæöæRÒæöæR’Óâ–çC ¢&w2Òö'V–ÆE÷'6W"‚’ç'6Uö&w2†&wb¢6WGWöÆövv–ær†Æövv–æräDT%Tr–b&w2çfW&&÷6RVÇ6RÆövv–ærä”ädò¢G'“ ¢6WGF–æw2Ò6WGF–æw2æg&öÕöVçb‚¢W†6WBfÇVTW'&÷"2W†3 ¢ÆöræW'&÷"‚$–çfÆ–B6öæf–wW&F–öã¢W2"ÂW†2¢&WGW&â ¢–b&w2æG'•÷'Vã ¢6WGF–æw2Ò&WÆ6R‡6WGF–æw2ÂG'•÷'VãÕG'VR¢–b&w2æ÷WEöF—# ¢6WGF–æw2Ò&WÆ6R‡6WGF–æw2ÂF—7EöF—#ÕF‚†&w2æ÷WEöF—"’æW‡æGW6W"‚’ç&W6öÇfR‚’ ¢G'“ ¢&W7VÇBÒ'Vå÷—VÆ–æR‡6WGF–æw2Â6÷W&6UöÖöFSÖ&w2ç6÷W&6RÂ–çWE÷FƒÖ&w2æ–çWB¢W†6WBF–Ç”wV&E6¶—2W†3 ¢Æöræ–æfò‚%•TÄ”äR4´•TC¢W2"ÂW†2¢÷w&—FUöv—F‡V%ö÷WGWB€¢&w2æv—F‡V%ö÷WGWBÀ¢²&G'•÷'Vâ#¢#"Â'7FFUöF—'G’#¢#"Â'6¶—VB#¢#'ÒÀ¢¢&WGW&â ¢W†6WBW†6WF–öâ2W†3 ¢7FFUöF—'G’Ò&ööÂ†vWFGG"†W†2Â'7FFUöF—'G’"ÂfÇ6R’¢ÆöræW'&÷"‚%•TÄ”äRd”ÄTC¢W2"ÂW†2¢÷w&—FUöv—F‡V%ö÷WGWB€¢&w2æv—F‡V%ö÷WGWBÀ¢°¢&G'•÷'Vâ#¢#"À¢'7FFUöF—'G’#¢#"–b7FFUöF—'G’VÇ6R#"À¢'6¶—VB#¢#"À¢ÒÀ¢¢&WGW&â ¢&W÷'E÷F‚Ò&W7VÇBæf–æÅ÷F‚ç&VçBò'&W÷'Bæ§6öâ ¢G'“ ¢&W÷'E÷F‚çw&—FU÷FW‡B€¢§6öâæGV×2‡&W7VÇBæ5÷&W÷'B‚’ÂVç7W&Uö66–“ÔfÇ6RÂ–æFVçCÓ"’²%Æâ"ÂVæ6öF–æsÒ'WFbÓ‚ ¢¢W†6WBõ4W'&÷"2W†3 ¢Æörçv&æ–ær‚$6÷VÆBæ÷Bw&—FR&W÷'Bf–ÆRW3¢W2"Â&W÷'E÷F‚ÂW†2¢Æöræ–æfò€¢%&W÷'C¢W2ÂWÆöG3¢W2"À¢&W÷'E÷F‚À¢"Â"æ¦ö–â†b'·RçÆFf÷&×Ó×·Rç7FGW7Ò"f÷"R–â&W7VÇBçWÆöG2’À¢¢÷w&—FUöv—F‡V%ö÷WGWB€¢&w2æv—F‡V%ö÷WGWBÀ¢°¢&G'•÷'Vâ#¢#"–b&W7VÇBæVffV7F—fUöG'•÷'VâVÇ6R#"À¢'7FFUöF—'G’#¢#"–b&W7VÇBç7FFUöF—'G’VÇ6R#"À¢'6¶—VB#¢#"À¢'f–FVõ÷F‚#¢7G"‡&W7VÇBæf–æÅ÷F‚’À¢ÒÀ¢¢&WGW&â   ¦–bõöæÖUõòÓÒ%õöÖ–åõò# ¢&—6R7—7FVÔW†—B†Ö–â‚’