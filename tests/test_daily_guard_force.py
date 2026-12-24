from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from vta import pipeline
from vta.acquire import SourceItem, queue_seen_key
from vta.pipeline import DailyGuardSkip, RunResult, _make_record, run_pipeline
from vta.upload import UploadResult

DAY = date(2026, 12, 19)
YT_ENV = {
    "YOUTUBE_CLIENT_ID": "YT_CLIENT_VALUE",
    "YOUTUBE_CLIENT_SECRET": "YT_SECRET_VALUE",
    "YOUTUBE_REFRESH_TOKEN": "YT_REFRESH_VALUE",
}
URL_A = "https://example.com/video-a"


def _write_queue(settings, *links: str) -> None:
    settings.queue_file.parent.mkdir(parents=True, exist_ok=True)
    text = "# queue header\n" + "".join(link + "\n" for link in links)
    settings.queue_file.write_text(text, encoding="utf-8")


def _write_today_upload(settings) -> None:
    settings.upload_log_file.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "status": "ok",
        "effective_dry_run": False,
        "uploads": [{"status": "uploaded"}],
    }
    settings.upload_log_file.write_text(json.dumps(record) + "\n", encoding="utf-8")


def _fake_process_ok(candidate, mode, settings, *, day, env, seen):
    settings.dist_dir.mkdir(parents=True, exist_ok=True)
    final_path = settings.dist_dir / settings.output_name
    final_path.write_bytes(b"video")
    uploads = [
        UploadResult(
            platform="youtube",
            status="uploaded",
            video_id="v1",
            url="https://youtube.com/shorts/v1",
            dry_run=False,
        )
    ]
    record = _make_record(
        source=candidate,
        mode=mode,
        style="original",
        duration=10.0,
        gate=None,
        uploads=uploads,
        errors=[],
        effective_dry_run=False,
        status="ok",
    )
    return RunResult(
        source=candidate,
        final_path=final_path,
        style="original",
        duration=10.0,
        effective_dry_run=False,
        state_dirty=False,
        mode=mode,
        acquired=None,
        animation=None,
        gate=None,
        metadata=None,
        uploads=uploads,
        record=record,
    )


def test_daily_guard_blocks_real_run_when_today_upload_exists(settings, monkeypatch):
    real = replace(settings, dry_run=False)
    _write_queue(settings, URL_A)
    _write_today_upload(settings)

    def should_not_run(*args, **kwargs):
        raise AssertionError("pipeline must skip before processing")

    monkeypatch.setattr(pipeline, "_process_candidate", should_not_run)
    with pytest.raises(DailyGuardSkip, match="already recorded"):
        run_pipeline(real, source_mode="auto", day=DAY, env=YT_ENV)
    assert URL_A in settings.queue_file.read_text(encoding="utf-8")


def test_force_upload_skips_daily_guard(settings, monkeypatch, caplog):
    real = replace(settings, dry_run=False)
    _write_queue(settings, URL_A)
    _write_today_upload(settings)
    processed: list[str] = []

    def track(candidate, mode, settings, *, day, env, seen):
        processed.append(candidate.key)
        return _fake_process_ok(candidate, mode, settings, day=day, env=env, seen=seen)

    monkeypatch.setattr(pipeline, "_process_candidate", track)
    with caplog.at_level(logging.INFO, logger="vta.pipeline"):
        result = run_pipeline(
            real, source_mode="auto", day=DAY, env=YT_ENV, force_upload=True
        )

    assert processed == [queue_seen_key(URL_A)]
    assert result.source.key == queue_seen_key(URL_A)
    assert result.effective_dry_run is False
    assert "[DAILY_GUARD] skipped by force flag" in caplog.text


def test_cli_force_upload_flag_reaches_pipeline(monkeypatch):
    captured: dict = {}

    def capture(*args, **kwargs):
        captured.update(kwargs)
        raise DailyGuardSkip("already uploaded")

    monkeypatch.setattr(pipeline, "run_pipeline", capture)
    code = pipeline.main(["--source", "auto", "--force-upload"])
    assert code == 0
    assert captured.get("force_upload") is True
