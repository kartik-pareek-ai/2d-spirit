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
from .animate import (
    STYLES,
    AnimationError,
    AnimationResult,
    animate_with_fallback,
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
    animation: AnimationResult | None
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
            "style_display": STYLES[self.style].display_name,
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
            raise PipelineError(f"cannot read queue: {exc}") from exc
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
            raise PipelineError(
                "queue is empty; add one http(s) link per line to queue/links.txt or use --source auto"
            )

    # Instagram profile/backup mode (manual queue is already handled above).
    if source_mode in ("auto", "profile", "instagram", "backup"):
        profiles = []
        backups = []
        if source_mode != "backup":
            profiles = instagram_mod.load_profile_links(settings.profile_links_file)
        if source_mode in ("auto", "backup"):
            backups = instagram_mod.load_backup_links(settings.backup_links_file)
        try:
            items = instagram_mod.instagram_candidates(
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
        if items:
            return items, "profile" if source_mode != "backup" else "backup"
        if source_mode in ("profile", "instagram", "backup"):
            raise PipelineError(
                "no unseen Instagram profile or backup sources available"
            )

    # Stock auto mode (explicit "stock", or queue empty in "auto").
    try:
        candidates = stock_candidates(
            seen.keys,
            day=day,
            max_candidates=max(3, settings.stock_attempts),
            env=env,
        )
    except StockError as exc:
        raise PipelineError(str(exc)) from exc
    if not candidates:
        raise PipelineError("no unseen stock candidates available")
    return candidates[: max(1, settings.stock_attempts)], "stock"


def _consume_source(
    source: SourceItem, settings: Settings, seen: SeenStore
) -> None:
    if source.kind == "queue":
        removed = LinkQueue(settings.queue_file).remove_first(expected=source.url)
        log.info("[CLEANUP] Removed processed queue link: %s", removed)
    if source.kind in ("queue", "stock", "profile", "instagram", "backup"):
        if seen.add(source.key):
            seen.save()
            log.info("[STATE] Added %s to seen.json", source.key)


def append_upload_log(path: Path, record: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def _make_record(
    *,
    source: SourceItem,
    mode: str,
    style: str,
    duration: float,
    gate: GateResult | None,
    uploads: list[UploadResult],
    errors: list[str],
    effective_dry_run: bool,
    status: str,
) -> dict[str, Any]:
    return {
        "timestamp": _utc_now(),
        "status": status,
        "mode": mode,
        "source": _source_for_log(source),
        "style": style,
        "duration": round(duration, 3),
        "effective_dry_run": effective_dry_run,
        "quality_gate": {
            "ok": bool(gate.ok) if gate else False,
            "checks": dict(gate.checks) if gate else {},
            "errors": list(gate.errors) if gate else [],
        },
        "uploads": [upload.as_dict() for upload in uploads],
        "errors": list(errors),
    }


def _process_candidate(
    candidate: SourceItem,
    mode: str,
    settings: Settings,
    *,
    day: date,
    env: Mapping[str, str],
    seen: SeenStore,
) -> RunResult:
    settings.build_dir.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix=f"vta-{candidate.kind}-", dir=str(settings.build_dir)))
    final_path = settings.dist_dir / settings.output_name
    log.info("=== Processing source: %s (%s) ===", candidate.key, mode)
    try:
        acquired = acquire(candidate, workdir, settings, env=env)
        log.info(
            "Source ready: method=%s duration=%.2fs audio_start=%.2fs video_trim_start=%.2fs",
            acquired.method,
            acquired.duration,
            acquired.audio_start,
            acquired.video_trim_start,
        )

        prepped = preprocess_video(
            settings,
            acquired.video_path,
            workdir / "prepped.mp4",
            trim_start=acquired.video_trim_start,
            duration=acquired.duration,
        )
        animation = animate_with_fallback(
            settings,
            prepped,
            workdir / "anime.mp4",
            duration=acquired.duration,
            day=day,
        )
        log.info(
            "Animation done: style=%s size=%dx%d frames=%d in %.1fs (failed attempts=%d)",
            animation.style,
            animation.width,
            animation.height,
            animation.frames,
            animation.seconds,
            animation.attempts_failed,
        )

        audio_wav = extract_audio_window(
            settings.ffmpeg,
            acquired.audio_path,
            workdir / "original_audio_window.wav",
            acquired.audio_start,
            acquired.duration,
        )

        mux_final(
            settings,
            animation.output_path,
            audio_wav,
            final_path,
            duration=acquired.duration,
        )
        gate = quality_gate(settings, final_path, acquired.duration, workdir=workdir / "gate")
        if not gate.ok:
            log.warning("Quality gate failed on first pass: %s", "; ".join(gate.errors))
            log.info("Retrying final mux once before giving up")
            mux_final(
                settings,
                animation.output_path,
                audio_wav,
                final_path,
                duration=acquired.duration,
            )
            gate = quality_gate(
                settings, final_path, acquired.duration, workdir=workdir / "gate_retry"
            )
        if not gate.ok:
            final_path.unlink(missing_ok=True)
            raise QualityGateError(
                "quality gate failed after retry: " + "; ".join(gate.errors), gate
            )
        log.info(
            "Quality gate passed: %dx%d %s/%s %.2fs faststart=%s audio=%.1fdB",
            gate.info.get("width"),
            gate.info.get("height"),
            gate.info.get("video_codec"),
            gate.info.get("audio_codec"),
            gate.info.get("duration", 0.0),
            gate.info.get("faststart"),
            gate.info.get("audio_max_db") if gate.info.get("audio_max_db") is not None else -999.0,
        )

        metadata = build_metadata(candidate, STYLES[animation.style].display_name, acquired.duration)
        outcome = upload_all(final_path, metadata, settings, env=env)
        effective_dry_run = not outcome.any_uploaded
        if not effective_dry_run:
            # Real upload consumed the output; remove the built video and temp files.
            final_path.unlink(missing_ok=True)
        record = _make_record(
            source=candidate,
            mode=mode,
            style=animation.style,
            duration=acquired.duration,
            gate=gate,
            uploads=outcome.results,
            errors=outcome.errors,
            effective_dry_run=effective_dry_run,
            status="ok" if not outcome.errors else "failed",
        )
        result = RunResult(
            source=candidate,
            final_path=final_path,
            style=animation.style,
            duration=acquired.duration,
            effective_dry_run=effective_dry_run,
            state_dirty=False,
            mode=mode,
            acquired=acquired,
            animation=animation,
            gate=gate,
            metadata=metadata,
            uploads=outcome.results,
            record=record,
        )
        if outcome.errors:
            raise UploadFailedError(
                "upload failed: " + "; ".join(outcome.errors),
                result=result,
                outcome=outcome,
                record=record,
            )
        log.info(
            "[DONE] source=%s style=%s duration=%.2fs dry_run=%s output=%s",
            candidate.key,
            animation.style,
            acquired.duration,
            effective_dry_run,
            final_path,
        )
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        if workdir.exists():
            log.warning("[CLEANUP] Could not fully remove workdir %s", workdir)


def run_pipeline(
    settings: Settings,
    *,
    source_mode: str = "auto",
    input_path: str | Path | None = None,
    day: date | None = None,
    env: Mapping[str, str] | None = None,
) -> RunResult:
    """Run the full pipeline for the selected source.

    Returns on success. Raises PipelineError (or UploadFailedError) on failure.
    """
    source_env: Mapping[str, str] = os.environ if env is None else env
    run_day = day or datetime.now(timezone.utc).date()
    if not settings.dry_run and has_any_upload_credentials(source_env):
        today_ist = datetime.now(IST).date()
        if has_real_upload_on_ist_date(settings.upload_log_file, today_ist):
            message = (
                f"Real upload already recorded for IST date {today_ist.isoformat()}; "
                "skipping run"
            )
            log.info("[DAILY_GUARD] %s", message)
            raise DailyGuardSkip(message)
    require_media_tools(settings)
    settings.build_dir.mkdir(parents=True, exist_ok=True)
    settings.dist_dir.mkdir(parents=True, exist_ok=True)
    try:
        seen = SeenStore(settings.seen_file)
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc

    candidates, mode = resolve_candidates(
        settings, source_mode, input_path, seen, env=source_env, day=run_day
    )
    if not candidates:
        raise PipelineError("no sources available")

    failures: list[str] = []
    for candidate in candidates:
        state_mode = _state_mode(settings, candidate, source_env)
        try:
            result = _process_candidate(
                candidate, mode, settings, day=run_day, env=source_env, seen=seen
            )
        except UploadFailedError as exc:
            final_path = exc.result.final_path
            final_path.unlink(missing_ok=True)
            state_dirty = False
            if state_mode:
                try:
                    append_upload_log(
                        settings.upload_log_file,
                        {
                            **exc.record,
                            "status": "failed",
                            "effective_dry_run": not exc.outcome.any_uploaded,
                            "errors": exc.outcome.errors,
                        },
                    )
                    state_dirty = True
                    if exc.outcome.any_uploaded:
                        # One platform published the source: consume it to avoid a duplicate.
                        _consume_source(candidate, settings, seen)
                except Exception as state_exc:
                    log.error("Could not update state after upload failure: %s", state_exc)
            exc.state_dirty = state_dirty
            log.error("Pipeline upload failed: %s", exc)
            raise
        except Exception as exc:
            (settings.dist_dir / settings.output_name).unlink(missing_ok=True)
            message = f"{candidate.key}: {exc}"
            failures.append(message)
            log.error("Source failed: %s", message)
            if candidate.kind == "queue":
                log.error("Queue link kept at the head of the queue for the next run")
                raise PipelineError(message, state_dirty=False) from exc
            log.warning("Trying the next stock candidate (%d failed so far)", len(failures))
            continue

        if state_mode:
            try:
                _consume_source(candidate, settings, seen)
                append_upload_log(settings.upload_log_file, result.record)
                result.state_dirty = True
            except Exception as exc:
                log.error("Pipeline succeeded but state update failed: %s", exc)
                raise PipelineError(
                    f"state update failed after upload: {exc}", state_dirty=result.state_dirty
                ) from exc
        elif effective_state_reason(settings, candidate, source_env):
            log.info("[DRY_RUN] State unchanged (queue, seen.json, upload_log.jsonl).")
        return result

    raise PipelineError(
        "all candidates failed: " + " | ".join(failures), state_dirty=False
    )


def effective_state_reason(
    settings: Settings, candidate: SourceItem, env: Mapping[str, str]
) -> bool:
    """Whether the run was dry-run for state purposes (for a clear log line)."""
    return (
        settings.dry_run
        or not has_any_upload_credentials(env)
        or candidate.kind not in ("queue", "stock", "profile", "instagram", "backup")
    )


def _write_github_output(path: str | None, values: Mapping[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m vta.pipeline",
        description="Video to Anime daily pipeline (queue-first, then stock auto mode).",
    )
    parser.add_argument(
        "--source",
        choices=list(SUPPORTED_SOURCES),
        default="auto",
        help="auto = queue if not empty, else stock; queue; stock; local (needs --input); sample",
    )
    parser.add_argument("--input", help="local video file for --source local")
    parser.add_argument("--out-dir", help="directory for anime.mp4 and report.json (default: dist/)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="force dry-run uploads and leave queue/seen state unchanged",
    )
    parser.add_argument(
        "--github-output", help="append dry_run/state_dirty/video_path for GitHub Actions"
    )
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    setup_logging(logging.DEBUG if args.verbose else logging.INFO)
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        log.error("Invalid configuration: %s", exc)
        return 2
    if args.dry_run:
        settings = replace(settings, dry_run=True)
    if args.out_dir:
        settings = replace(settings, dist_dir=Path(args.out_dir).expanduser().resolve())

    try:
        result = run_pipeline(settings, source_mode=args.source, input_path=args.input)
    except DailyGuardSkip as exc:
        log.info("PIPELINE SKIPPED: %s", exc)
        _write_github_output(
            args.github_output,
            {"dry_run": "1", "state_dirty": "0", "skipped": "1"},
        )
        return 0
    except Exception as exc:
        state_dirty = bool(getattr(exc, "state_dirty", False))
        log.error("PIPELINE FAILED: %s", exc)
        _write_github_output(
            args.github_output,
            {
                "dry_run": "1",
                "state_dirty": "1" if state_dirty else "0",
                "skipped": "0",
            },
        )
        return 1

    report_path = result.final_path.parent / "report.json"
    try:
        report_path.write_text(
            json.dumps(result.as_report(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        log.warning("Could not write report file %s: %s", report_path, exc)
    log.info(
        "Report: %s | uploads: %s",
        report_path,
        ", ".join(f"{u.platform}={u.status}" for u in result.uploads),
    )
    _write_github_output(
        args.github_output,
        {
            "dry_run": "1" if result.effective_dry_run else "0",
            "state_dirty": "1" if result.state_dirty else "0",
            "skipped": "0",
            "video_path": str(result.final_path),
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
