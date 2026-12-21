from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from vta import pipeline
from vta.acquire import AcquisitionError, SourceItem, queue_seen_key
from vta.pipeline import (
    DailyGuardSkip,
    PipelineError,
    RunResult,
    UploadFailedError,
    _make_record,
    has_real_upload_on_ist_date,
    run_pipeline,
)
from vta.upload import UploadResult

DAY = date(2026, 12, 19)
YT_ENV = {
    "YOUTUBE_CLIENT_ID": "YT_CLIENT_VALUE",
    "YOUTUBE_CLIENT_SECRET": "YT_SECRET_VALUE",
    "YOUTUBE_REFRESH_TOKEN": "YT_REFRESH_VALUE",
}
URL_A = "https://example.com/video-a"
URL_B = "https://example.com/video-b"


def _write_queue(settings, *links: str) -> None:
    settings.queue_file.parent.mkdir(parents=True, exist_ok=True)
    text = "# queue header\n" + "".join(link + "\n" for link in links)
    settings.queue_file.write_text(text, encoding="utf-8")


def _queue_source(url: str) -> SourceItem:
    return SourceItem(
        key=queue_seen_key(url),
        kind="queue",
        url=url,
        page_url=url,
        label="example.com",
        source_id="queue",
    )


def _stock_source(key: str) -> SourceItem:
    return SourceItem(
        key=key,
        kind="stock",
        url="https://www.pexels.com/video/x/",
        page_url="https://www.pexels.com/video/x/",
        download_url="https://cdn.example/v.mp4",
        credit="Video by A on Pexels",
        query="nature waterfall",
        source_id=key.split(":")[1],
    )


def _uploads(yt_status="uploaded", ig_status="dry_run"):
    return [
        UploadResult(
            platform="youtube",
            status=yt_status,
            video_id="v1" if yt_status == "uploaded" else None,
            url="https://youtube.com/shorts/v1" if yt_status == "uploaded" else None,
            detail="privacy=public" if yt_status == "uploaded" else "missing secrets: INSTAGRAM_BUSINESS_ACCOUNT_ID, INSTAGRAM_ACCESS_TOKEN",
            dry_run=yt_status == "dry_run",
        ),
        UploadResult(
            platform="instagram",
            status=ig_status,
            video_id="m1" if ig_status == "uploaded" else None,
            detail="missing secrets: INSTAGRAM_BUSINESS_ACCOUNT_ID, INSTAGRAM_ACCESS_TOKEN"
            if ig_status == "dry_run"
            else ("boom" if ig_status == "failed" else "ok"),
            dry_run=ig_status == "dry_run",
        ),
    ]


def _result_for(
    candidate: SourceItem,
    mode: str,
    settings,
    *,
    uploads=None,
    effective_dry_run=False,
    status="ok",
    errors=None,
) -> tuple[RunResult, dict]:
    uploads = uploads if uploads is not None else _uploads()
    final_path = settings.dist_dir / settings.output_name
    record = _make_record(
        source=candidate,
        mode=mode,
        style="original",
        duration=10.0,
        gate=None,
        uploads=uploads,
        errors=errors or [],
        effective_dry_run=effective_dry_run,
        status=status,
    )
    result = RunResult(
        source=candidate,
        final_path=final_path,
        style="original",
        duration=10.0,
        effective_dry_run=effective_dry_run,
        state_dirty=False,
        mode=mode,
        acquired=None,
        animation=None,
        gate=None,
        metadata=None,
        uploads=uploads,
        record=record,
    )
    return result, record


def _fake_process_ok(candidate, mode, settings, *, day, env, seen):
    settings.dist_dir.mkdir(parents=True, exist_ok=True)
    (settings.dist_dir / settings.output_name).write_bytes(b"video")
    uploads = _uploads("uploaded", "dry_run") if (env.get("YOUTUBE_CLIENT_ID") and not settings.dry_run) else _uploads("dry_run", "dry_run")
    result, _ = _result_for(
        candidate, mode, settings, uploads=uploads, effective_dry_run=(uploads[0].status != "uploaded")
    )
    return result


def _fake_process_dry(candidate, mode, settings, *, day, env, seen):
    settings.dist_dir.mkdir(parents=True, exist_ok=True)
    (settings.dist_dir / settings.output_name).write_bytes(b"video")
    result, _ = _result_for(
        candidate, mode, settings, uploads=_uploads("dry_run", "dry_run"), effective_dry_run=True
    )
    return result


def test_real_success_consumes_queue_link_marks_seen_and_logs_without_source_url(settings, monkeypatch):
    _write_queue(settings, URL_A, URL_B)
    real = replace(settings, dry_run=False)
    monkeypatch.setattr(pipeline, "_process_candidate", _fake_process_ok)

    result = run_pipeline(real, source_mode="auto", day=DAY, env=YT_ENV)

    assert result.state_dirty is True
    assert result.effective_dry_run is False
    assert result.source.key == queue_seen_key(URL_A)
    remaining = settings.queue_file.read_text(encoding="utf-8")
    assert URL_A not in remaining and URL_B in remaining
    assert "# queue header" in remaining

    seen = json.loads(settings.seen_file.read_text(encoding="utf-8"))
    assert seen["keys"] == [queue_seen_key(URL_A)]

    lines = settings.upload_log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["status"] == "ok"
    assert record["effective_dry_run"] is False
    assert record["source"]["key"] == queue_seen_key(URL_A)
    assert URL_A not in lines[0]  # the processed queue link is not kept in the log
    assert [u["status"] for u in record["uploads"]] == ["uploaded", "dry_run"]


def test_dry_run_flag_leaves_queue_seen_and_log_untouched(settings, monkeypatch):
    _write_queue(settings, URL_A)
    monkeypatch.setattr(pipeline, "_process_candidate", _fake_process_dry)

    result = run_pipeline(settings, source_mode="auto", day=DAY, env=YT_ENV)

    assert result.state_dirty is False
    assert result.effective_dry_run is True
    assert [u.status for u in result.uploads] == ["dry_run", "dry_run"]
    assert settings.queue_file.read_text(encoding="utf-8").count(URL_A) == 1
    assert not settings.seen_file.exists()
    assert not settings.upload_log_file.exists()


def test_missing_credentials_auto_dry_run_leaves_state_untouched(settings, monkeypatch):
    _write_queue(settings, URL_A)
    real = replace(settings, dry_run=False)
    monkeypatch.setattr(pipeline, "_process_candidate", _fake_process_dry)

    result = run_pipeline(real, source_mode="queue", day=DAY, env={})

    assert result.state_dirty is False
    assert result.effective_dry_run is True
    assert URL_A in settings.queue_file.read_text(encoding="utf-8")
    assert not settings.seen_file.exists()
    assert not settings.upload_log_file.exists()


def test_queue_failure_keeps_link_and_removes_partial_output(settings, monkeypatch):
    _write_queue(settings, URL_A, URL_B)
    real = replace(settings, dry_run=False)

    def fail_process(candidate, mode, settings, *, day, env, seen):
        settings.dist_dir.mkdir(parents=True, exist_ok=True)
        (settings.dist_dir / settings.output_name).write_bytes(b"partial")
        raise RuntimeError("quality gate boom")

    monkeypatch.setattr(pipeline, "_process_candidate", fail_process)
    with pytest.raises(PipelineError, match="quality gate boom") as excinfo:
        run_pipeline(real, source_mode="queue", day=DAY, env=YT_ENV)

    assert excinfo.value.state_dirty is False
    remaining = settings.queue_file.read_text(encoding="utf-8")
    assert URL_A in remaining and URL_B in remaining
    assert not settings.seen_file.exists()
    assert not settings.upload_log_file.exists()
    assert not (settings.dist_dir / settings.output_name).exists()


def test_upload_failure_after_other_platform_succeeds_consumes_link_and_logs_failure(settings, monkeypatch):
    _write_queue(settings, URL_A, URL_B)
    real = replace(settings, dry_run=False)

    def fail_upload(candidate, mode, settings, *, day, env, seen):
        settings.dist_dir.mkdir(parents=True, exist_ok=True)
        final_path = settings.dist_dir / settings.output_name
        final_path.write_bytes(b"video")
        uploads = _uploads("uploaded", "failed")
        result, record = _result_for(
            candidate, mode, settings, uploads=uploads, effective_dry_run=False, status="failed", errors=["Instagram upload failed: boom"]
        )
        outcome = pipeline.UploadOutcome(results=uploads, errors=["Instagram upload failed: boom"])
        raise UploadFailedError("upload failed: Instagram upload failed: boom", result=result, outcome=outcome, record=record)

    monkeypatch.setattr(pipeline, "_process_candidate", fail_upload)
    with pytest.raises(UploadFailedError) as excinfo:
        run_pipeline(real, source_mode="auto", day=DAY, env=YT_ENV)

    assert excinfo.value.state_dirty is True
    assert URL_A not in settings.queue_file.read_text(encoding="utf-8")
    assert URL_B in settings.queue_file.read_text(encoding="utf-8")
    seen = json.loads(settings.seen_file.read_text(encoding="utf-8"))
    assert queue_seen_key(URL_A) in seen["keys"]
    lines = settings.upload_log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["status"] == "failed"
    assert [u["status"] for u in record["uploads"]] == ["uploaded", "failed"]
    assert URL_A not in lines[0]
    assert not (settings.dist_dir / settings.output_name).exists()


def test_upload_failure_without_any_upload_keeps_link_but_logs_failure(settings, monkeypatch):
    _write_queue(settings, URL_A)
    real = replace(settings, dry_run=False)

    def fail_upload(candidate, mode, settings, *, day, env, seen):
        settings.dist_dir.mkdir(parents=True, exist_ok=True)
        final_path = settings.dist_dir / settings.output_name
        final_path.write_bytes(b"video")
        uploads = _uploads("failed", "failed")
        errors = ["YouTube upload failed: yt down", "Instagram upload failed: ig down"]
        result, record = _result_for(
            candidate, mode, settings, uploads=uploads, effective_dry_run=True, status="failed", errors=errors
        )
        outcome = pipeline.UploadOutcome(results=uploads, errors=errors)
        raise UploadFailedError("upload failed: yt down; ig down", result=result, outcome=outcome, record=record)

    monkeypatch.setattr(pipeline, "_process_candidate", fail_upload)
    with pytest.raises(UploadFailedError) as excinfo:
        run_pipeline(real, source_mode="queue", day=DAY, env=YT_ENV)

    assert excinfo.value.state_dirty is True  # failure log appended
    assert URL_A in settings.queue_file.read_text(encoding="utf-8")
    assert not settings.seen_file.exists()
    lines = settings.upload_log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["status"] == "failed"
    assert not (settings.dist_dir / settings.output_name).exists()


def test_stock_retries_next_candidate_and_marks_only_successful_one_seen(settings, monkeypatch):
    real = replace(settings, dry_run=False)
    s1, s2 = _stock_source("pexels:1"), _stock_source("pexels:2")
    calls = []

    monkeypatch.setattr(
        pipeline,
        "stock_candidates",
        lambda seen_keys, **kwargs: [s1, s2],
    )

    def process(candidate, mode, settings, *, day, env, seen):
        calls.append(candidate.key)
        if candidate.key == "pexels:1":
            raise RuntimeError("first clip is broken")
        settings.dist_dir.mkdir(parents=True, exist_ok=True)
        (settings.dist_dir / settings.output_name).write_bytes(b"video")
        result, _ = _result_for(candidate, mode, settings, uploads=_uploads("uploaded", "dry_run"))
        return result

    monkeypatch.setattr(pipeline, "_process_candidate", process)
    result = run_pipeline(real, source_mode="stock", day=DAY, env=YT_ENV)

    assert calls == ["pexels:1", "pexels:2"]
    assert result.source.key == "pexels:2"
    assert result.state_dirty is True
    seen = json.loads(settings.seen_file.read_text(encoding="utf-8"))
    assert seen["keys"] == ["pexels:2"]
    lines = settings.upload_log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["source"]["key"] == "pexels:2"
    assert record["source"]["url"] == "https://www.pexels.com/video/x/"
    assert record["status"] == "ok"


def test_stock_all_candidates_failing_raises_and_keeps_state_clean(settings, monkeypatch):
    real = replace(settings, dry_run=False)
    s1, s2 = _stock_source("pexels:1"), _stock_source("pexels:2")
    monkeypatch.setattr(pipeline, "stock_candidates", lambda seen_keys, **kwargs: [s1, s2])

    def fail(candidate, mode, settings, *, day, env, seen):
        raise RuntimeError(f"{candidate.key} broken")

    monkeypatch.setattr(pipeline, "_process_candidate", fail)
    with pytest.raises(PipelineError, match="all candidates failed") as excinfo:
        run_pipeline(real, source_mode="stock", day=DAY, env=YT_ENV)

    assert excinfo.value.state_dirty is False
    assert not settings.seen_file.exists()
    assert not settings.upload_log_file.exists()


def _write_upload_log(path: Path, *records: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )


def test_daily_guard_uses_ist_date_and_real_uploads_only(tmp_path: Path):
    log = tmp_path / "upload_log.jsonl"
    _write_upload_log(
        log,
        {
            "timestamp": "2026-12-20T20:35:00+00:00",
            "status": "ok",
            "effective_dry_run": False,
            "uploads": [{"status": "uploaded"}],
        },
    )
    assert has_real_upload_on_ist_date(log, date(2026, 12, 21)) is True
    assert has_real_upload_on_ist_date(log, date(2026, 12, 20)) is False

    _write_upload_log(
        log,
        {
            "timestamp": "2026-12-20T20:35:00+00:00",
            "status": "ok",
            "effective_dry_run": True,
            "uploads": [{"status": "dry_run"}],
        },
        {
            "timestamp": "2026-12-20T20:45:00+00:00",
            "status": "failed",
            "effective_dry_run": False,
            "uploads": [{"status": "failed"}],
        },
    )
    assert has_real_upload_on_ist_date(log, date(2026, 12, 21)) is False


def test_daily_guard_skips_real_run_when_today_ist_upload_exists(settings, monkeypatch):
    real = replace(settings, dry_run=False)
    _write_queue(settings, URL_A)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    _write_upload_log(
        settings.upload_log_file,
        {
            "timestamp": now,
            "status": "ok",
            "effective_dry_run": False,
            "uploads": [{"status": "uploaded"}],
        },
    )

    def should_not_run(*args, **kwargs):
        raise AssertionError("pipeline must skip before processing")

    monkeypatch.setattr(pipeline, "_process_candidate", should_not_run)
    with pytest.raises(DailyGuardSkip, match="already recorded"):
        run_pipeline(real, source_mode="auto", day=DAY, env=YT_ENV)
    assert URL_A in settings.queue_file.read_text(encoding="utf-8")


def test_daily_guard_does_not_block_dry_run(settings, monkeypatch):
    _write_queue(settings, URL_A)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    _write_upload_log(
        settings.upload_log_file,
        {
            "timestamp": now,
            "status": "ok",
            "effective_dry_run": False,
            "uploads": [{"status": "uploaded"}],
        },
    )
    monkeypatch.setattr(pipeline, "_process_candidate", _fake_process_dry)
    result = run_pipeline(settings, source_mode="auto", day=DAY, env=YT_ENV)
    assert result.effective_dry_run is True


def test_cli_reports_skipped_on_daily_guard(tmp_path: Path, monkeypatch):
    output = tmp_path / "github-output.txt"

    def skip(*args, **kwargs):
        raise DailyGuardSkip("already uploaded")

    monkeypatch.setattr(pipeline, "run_pipeline", skip)
    code = pipeline.main(["--source", "auto", "--github-output", str(output)])
    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in output.read_text(encoding="utf-8").splitlines()
    )
    assert values["skipped"] == "1"
    assert values["dry_run"] == "1"
    assert values["state_dirty"] == "0"


def test_real_workdir_is_removed_when_acquisition_fails(settings, monkeypatch):
    _write_queue(settings, URL_A)
    real = replace(settings, dry_run=False)

    def fail_acquire(*args, **kwargs):
        raise AcquisitionError("download chain failed")

    monkeypatch.setattr(pipeline, "acquire", fail_acquire)
    with pytest.raises(PipelineError, match="download chain failed"):
        run_pipeline(real, source_mode="queue", day=DAY, env=YT_ENV)

    assert list(settings.build_dir.glob("vta-*")) == []
    assert URL_A in settings.queue_file.read_text(encoding="utf-8")
    assert not settings.upload_log_file.exists()
