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
from .config import REPO_ROOT, Settings
from .logging_utils import setup_logging
from .media import require_media_tools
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

# Last backup link that failed to download, for run reports.
_last_failed_backup_link: str = ""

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


def get_last_failed_backup_link() -> str:
    return _last_failed_backup_link


def _set_last_failed_backup_link(url: str) -> None:
    global _last_failed_backup_link
    _last_failed_backup_link = str(url or "").strip()


def _disable_backup_link(path, url: str) -> None:
    """Comment out a failed backup link so it is not retried."""
    try:
        file_path = Path(path)
        if not file_path.is_file():
            return
        lines = file_path.read_text(encoding="utf-8").splitlines()
        changed = False
        new_lines = []
        for line in lines:
            if line.strip() == str(url).strip():
                new_lines.append(f"# {str(url).strip()}")
                changed = True
            else:
                new_lines.append(line)
            
        if changed:
            file_path.write_text(
                "\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8"
            )
    except Exception as exc:
        log.warning("Could not disable failed backup link %s: %s", url, exc)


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
        if self.mode == "backup":
            try:
                from . import instagram as _ig

                listing_error = _ig.get_last_profile_listing_error()
                probe = _ig.get_last_probe_results()
            except Exception:
                listing_error = ""
                probe = {}
            if listing_error:
                report["profile_listing_error"] = listing_error
            if probe:
                # Compact probe summary (no cookie values).
                compact = {
                    "cookies": probe.get("cookies", {}),
                    "endpoints": [
                        {
                            "name": e.get("name"),
                            "status": e.get("status"),
                            "pk": e.get("pk"),
                            "media_count": len(e.get("medias") or []),
                            "body": (e.get("body") or "")[:120],
                        }
                        for e in (probe.get("endpoints") or [])
                    ],
                }
                report["instagram_probe"] = compact
        failed_backup = get_last_failed_backup_link()
        if failed_backup:
            report["failed_backup_link"] = failed_backup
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


def _queue_candidate(settings: Settings, *, log_prefix: str = "") -> SourceItem | None:
    """Return the first queue link as a source, or None when the queue is empty."""
    try:
        link = LinkQueue(settings.queue_file).peek()
    except QueueError as exc:
        raise PipelineError(f"cannot read queue: {exc}") from exc
    if not link:
        return None
    if log_prefix:
        log.info("%squeue link found", log_prefix)
    return SourceItem(
        key=queue_seen_key(link),
        kind="queue",
        url=link,
        page_url=link,
        label=urlsplit(link).netloc or "viral link",
        source_id="queue",
    )


def _dry_run_sample_fallback(settings: Settings, source_mode: str) -> SourceItem | None:
    """Bundled sample source for a dry run when no live source can be resolved.

    Dry runs must finish even without Instagram cookies, queue links or stock
    API keys, so the workflow can still produce the inspection artifact. Real
    runs never use this fallback.
    """
    if not settings.dry_run:
        return None
    sample = REPO_ROOT / "sample" / "sample.mp4"
    if not sample.exists():
        log.warning(
            "[DRY_RUN] No live source available (--source %s) and bundled sample is missing: %s",
            source_mode,
            sample,
        )
        return None
    log.warning(
        "[DRY_RUN] No live source available (--source %s; profiles/backups/queue empty "
        "or stock keys missing); using the bundled sample fixture so the dry run can finish",
        source_mode,
    )
    return _local_source(sample, label="sample", key_prefix="sample")


def _stock_fallback_candidates(
    settings: Settings,
    seen: SeenStore,
    *,
    day: date,
    env: Mapping[str, str],
) -> list[SourceItem]:
    """Stock candidates for the tail of the fallback chain, or [] when unavailable."""
    try:
        candidates = stock_candidates(
            seen.keys,
            day=day,
            max_candidates=max(3, settings.stock_attempts),
            env=env,
        )
    except StockError as exc:
        log.info("[SOURCE] Stock fallback unavailable: %s", exc)
        return []
    if not candidates:
        return []
    return candidates[: max(1, settings.stock_attempts)]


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
        item = _queue_candidate(settings)
        if item:
            return [item], "queue"
        log.info("[SOURCE] queue/links.txt is empty; falling back to Instagram profiles")

    # Instagram profile/backup mode (manual queue is already handled above).
    if source_mode in ("auto", "queue", "profile", "instagram", "backup"):
        profiles = []
        if source_mode != "backup":
            profiles = instagram_mod.load_profile_links(settings.profile_links_file)
        # Backup links are the fallback for every Instagram mode: when no
        # unseen profile reel can be listed or downloaded, they are tried next.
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
            if source_mode == "backup" or all(item.kind == "backup" for item in items):
                resolved_mode = "backup"
            else:
                resolved_mode = "profile"
            candidates = list(items)
            if source_mode in ("profile", "instagram", "backup"):
                queue_fallback = _queue_candidate(settings, log_prefix="[SOURCE] ")
                if (
                    queue_fallback
                    and queue_fallback.key not in seen.keys
                    and all(c.key != queue_fallback.key for c in candidates)
                ):
                    log.info("[SOURCE] Added the queue link as fallback after Instagram sources")
                    candidates.append(queue_fallback)
            stock_fallbacks = _stock_fallback_candidates(settings, seen, day=day, env=env)
            if stock_fallbacks:
                log.info("[SOURCE] Added %d stock candidate(s) as final fallback", len(stock_fallbacks))
                candidates.extend(stock_fallbacks)
            return candidates, resolved_mode
        log.info("[SOURCE] no unseen Instagram sources; falling back to the next source")
        if source_mode in ("profile", "instagram", "backup"):
            fallback = _queue_candidate(settings, log_prefix="[SOURCE] ")
            if fallback:
                log.info("[SOURCE] using the first queue link instead")
                candidates = [fallback]
                stock_fallbacks = _stock_fallback_candidates(settings, seen, day=day, env=env)
                if stock_fallbacks:
                    log.info("[SOURCE] Added %d stock candidate(s) as final fallback", len(stock_fallbacks))
                    candidates.extend(stock_fallbacks)
                return candidates, "queue"


    # Stock auto mode (explicit "stock", or queue empty in "auto").
    try:
        candidates = stock_candidates(
            seen.keys,
            day=day,
            max_candidates=max(3, settings.stock_attempts),
            env=env,
        )
    except StockError as exc:
        sample = _dry_run_sample_fallback(settings, source_mode)
        if sample:
            return [sample], "sample"
        raise PipelineError(str(exc)) from exc
    if not candidates:
        sample = _dry_run_sample_fallback(settings, source_mode)
        if sample:
            return [sample], "sample"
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
        # Fill missing title/description from the downloader (e.g. yt-dlp caption).
        if not (candidate.title or "").strip() and (acquired.title or "").strip():
            candidate.title = acquired.title
        if not (candidate.description or "").strip() and (acquired.description or "").strip():
            candidate.description = acquired.description
        log.info(
            "Source ready: method=%s duration=%.2fs",
            acquired.method,
            acquired.duration,
        )

        # Repost as-is: no filtering, styling, animation or processing. Copy the
        # downloaded source to the output path and upload it unchanged.
        import shutil as _shutil

        final_path.parent.mkdir(parents=True, exist_ok=True)
        _shutil.copyfile(acquired.video_path, final_path)
        gate = None

        metadata = build_metadata(candidate, acquired.duration)
        outcome = upload_all(final_path, metadata, settings, env=env)
        effective_dry_run = not outcome.any_uploaded
        if not effective_dry_run:
            # Real upload consumed the output; remove the local copy and temp files.
            final_path.unlink(missing_ok=True)
        record = _make_record(
            source=candidate,
            mode=mode,
            style="original",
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
            style="original",
            duration=acquired.duration,
            effective_dry_run=effective_dry_run,
            state_dirty=False,
            mode=mode,
            acquired=acquired,
            animation=None,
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
            "[DONE] source=%s duration=%.2fs dry_run=%s output=%s",
            candidate.key,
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
            log.info("[DAILY_GUARD] State unchanged (queue, seen.json, upload_log.jsonl).")
            log.info("[DAILY_GUARD] %s", message)
            raise DailyGuardSkip(message)
    require_media_tools(settings)
    settings.build_dir.mkdir(parents=True, exist_ok=True)
    settings.dist_dir.mkdir(parents=True, exist_ok=True)
    try:
        seen = SeenStore(settings.seen_file)
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc

    _set_last_failed_backup_link("")
    candidates, mode = resolve_candidates(
        settings, source_mode, input_path, seen, env=source_env, day=run_day
    )
    if not candidates:
        raise PipelineError("no sources available")

    failures: list[str] = []
    for index, candidate in enumerate(candidates):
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
            if candidate.kind == "backup":
                _disable_backup_link(settings.backup_links_file, candidate.url)
                _set_last_failed_backup_link(candidate.url)
                log.warning("Disabled failed backup link: %s", candidate.url)
            if candidate.kind == "queue":
                log.error("Queue link kept at the head of the queue for the next run")
                if index + 1 >= len(candidates):
                    raise PipelineError(message, state_dirty=False) from exc
                log.warning("Trying the next fallback source after the failed queue link")
                continue
            log.warning("Trying the next candidate (%d failed so far)", len(failures))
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
        default="instagram",
        default="instagram",
        help=(
            "instagram = random unseen profile reel, then queue, then stock; "
            "auto = queue first, then profiles, then stock; queue; stock; "
            "local (needs --input); sample"
        ),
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
    parser = pipeline._build_parser() if False else None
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
        log.error("Pipeline upload failed: %s", exc)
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
        log.warning("Could not write report file %s: %s", exc)
    log.info(
        "Report: %s | uploads: %s",
        report_path,
        ", ".join(f"{u.platform}={u.status}" for u in result.uploads),
    )
    _write_github_output(
        args.github_output,
        {
            "dry_run": "1" if result.effective_dry_run else "0",
            "state_dirty": "0" if result.state_dirty else "0",
            "skipped": "0",
            "video_path": str(result.final_path),
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
