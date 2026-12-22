"""Empty-queue fallback: the run never crashes on a queue that has no links."""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest

from vta import pipeline
from vta.acquire import SourceItem
from vta.seen import SeenStore


def _profile_item() -> SourceItem:
    return SourceItem(
        key="ig:reel",
        kind="profile",
        url="https://www.instagram.com/reel/x/",
        page_url="https://www.instagram.com/reel/x/",
        label="reel",
    )


def _stock_item() -> SourceItem:
    return SourceItem(
        key="stock:clip",
        kind="stock",
        url="https://example.com/clip.mp4",
        download_url="https://example.com/clip.mp4",
        label="clip",
    )


def _seen(settings) -> SeenStore:
    settings.seen_file.parent.mkdir(parents=True, exist_ok=True)
    return SeenStore(settings.seen_file)


def test_empty_queue_falls_back_to_instagram_profiles(settings, monkeypatch):
    monkeypatch.setattr(
        pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [_profile_item()]
    )
    candidates, mode = pipeline.resolve_candidates(
        settings, "queue", None, _seen(settings), env={}, day=date(2026, 12, 21)
    )
    assert mode == "profile"
    assert [c.key for c in candidates] == ["ig:reel"]


def test_empty_queue_and_no_profiles_falls_back_to_stock(settings, monkeypatch):
    monkeypatch.setattr(pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [])
    monkeypatch.setattr(pipeline, "stock_candidates", lambda *a, **k: [_stock_item()])
    candidates, mode = pipeline.resolve_candidates(
        settings, "queue", None, _seen(settings), env={}, day=date(2026, 12, 21)
    )
    assert mode == "stock"
    assert [c.key for c in candidates] == ["stock:clip"]


def test_instagram_mode_uses_the_queue_when_profiles_are_empty(settings, monkeypatch):
    settings.queue_file.parent.mkdir(parents=True, exist_ok=True)
    settings.queue_file.write_text("https://example.com/v/1\n", encoding="utf-8")
    monkeypatch.setattr(pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [])
    candidates, mode = pipeline.resolve_candidates(
        settings, "instagram", None, _seen(settings), env={}, day=date(2026, 12, 21)
    )
    assert mode == "queue"
    assert [c.url for c in candidates] == ["https://example.com/v/1"]


def test_dry_run_with_no_live_sources_falls_back_to_bundled_sample(settings, monkeypatch):
    """Default dry run must finish when profiles, queue and stock keys are unavailable."""
    monkeypatch.setattr(pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [])

    def no_stock_keys(*a, **k):
        raise pipeline.StockError(
            "Auto mode needs PEXELS_API_KEY and/or PIXABAY_API_KEY when the queue is empty."
        )

    monkeypatch.setattr(pipeline, "stock_candidates", no_stock_keys)
    candidates, mode = pipeline.resolve_candidates(
        settings, "instagram", None, _seen(settings), env={}, day=date(2026, 12, 21)
    )
    assert mode == "sample"
    assert len(candidates) == 1
    assert candidates[0].kind == "local"
    assert candidates[0].key == "sample:sample.mp4"
    assert pipeline._state_mode(settings, candidates[0], {}) is False


def test_dry_run_uses_bundled_sample_when_stock_candidates_are_empty(settings, monkeypatch):
    monkeypatch.setattr(pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [])
    monkeypatch.setattr(pipeline, "stock_candidates", lambda *a, **k: [])
    candidates, mode = pipeline.resolve_candidates(
        settings, "stock", None, _seen(settings), env={}, day=date(2026, 12, 21)
    )
    assert mode == "sample"
    assert candidates[0].key == "sample:sample.mp4"


def test_real_run_with_no_live_sources_still_fails_clearly(settings, monkeypatch):
    real = dataclasses.replace(settings, dry_run=False)
    monkeypatch.setattr(pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [])

    def no_stock_keys(*a, **k):
        raise pipeline.StockError(
            "Auto mode needs PEXELS_API_KEY and/or PIXABAY_API_KEY when the queue is empty."
        )

    monkeypatch.setattr(pipeline, "stock_candidates", no_stock_keys)

    with pytest.raises(pipeline.PipelineError, match="PEXELS_API_KEY"):
        pipeline.resolve_candidates(
            real, "instagram", None, _seen(real), env={}, day=date(2026, 12, 21)
        )


def test_instagram_is_the_default_source_mode():
    parser = pipeline._build_parser()
    assert parser.parse_args([]).source == "queue"


def test_instagram_mode_uses_backup_links_when_profiles_are_empty(settings, monkeypatch, tmp_path):
    profile_file = tmp_path / "profile_links.txt"
    profile_file.write_text("# empty\n", encoding="utf-8")
    backup_file = tmp_path / "backup_links.txt"
    backup_file.write_text(
        "# backups\nhttps://www.instagram.com/reel/backup1/\n", encoding="utf-8"
    )
    import dataclasses
    real = dataclasses.replace(
        settings, profile_links_file=profile_file, backup_links_file=backup_file
    )
    monkeypatch.setattr(pipeline.instagram_mod, "list_profile_reels", lambda *a, **k: [])
    candidates, mode = pipeline.resolve_candidates(
        real, "instagram", None, _seen(real), env={}, day=date(2026, 12, 21)
    )
    assert mode == "backup"
    assert [c.url for c in candidates] == ["https://www.instagram.com/reel/backup1/"]
    assert candidates[0].kind == "backup"


def _ok_result(candidate, mode, settings):
    settings.dist_dir.mkdir(parents=True, exist_ok=True)
    final_path = settings.dist_dir / settings.output_name
    final_path.write_bytes(b"video")
    uploads = [pipeline.UploadResult(platform="youtube", status="dry_run", dry_run=True)]
    record = pipeline._make_record(
        source=candidate,
        mode=mode,
        style="original",
        duration=1.0,
        gate=None,
        uploads=uploads,
        errors=[],
        effective_dry_run=True,
        status="ok",
    )
    return pipeline.RunResult(
        source=candidate,
        final_path=final_path,
        style="original",
        duration=1.0,
        effective_dry_run=True,
        state_dirty=False,
        mode=mode,
        acquired=None,
        animation=None,
        gate=None,
        metadata=None,
        uploads=uploads,
        record=record,
    )


def test_profile_candidates_are_followed_by_queue_then_stock(settings, monkeypatch):
    settings.queue_file.parent.mkdir(parents=True, exist_ok=True)
    settings.queue_file.write_text("https://example.com/v/1\n", encoding="utf-8")
    monkeypatch.setattr(
        pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [_profile_item()]
    )
    monkeypatch.setattr(pipeline, "stock_candidates", lambda *a, **k: [_stock_item()])
    candidates, mode = pipeline.resolve_candidates(
        settings, "instagram", None, _seen(settings), env={}, day=date(2026, 12, 21)
    )
    assert mode == "queue"
    assert [c.kind for c in candidates] == ["queue", "profile", "stock"]


def test_queue_then_backup_fallback(settings, monkeypatch):
    settings.queue_file.parent.mkdir(parents=True, exist_ok=True)
    settings.queue_file.write_text("https://example.com/v/1\n", encoding="utf-8")
    backup = SourceItem(
        key="url:backup",
        kind="backup",
        url="https://www.instagram.com/reel/backup1/",
        page_url="https://www.instagram.com/reel/backup1/",
        label="backup1",
    )
    monkeypatch.setattr(
        pipeline.instagram_mod,
        "instagram_candidates",
        lambda *a, **k: [backup],
    )
    monkeypatch.setattr(pipeline, "stock_candidates", lambda *a, **k: [])
    calls = []

    def process(candidate, mode, settings, *, day, env, seen):
        calls.append(candidate.kind)
        if candidate.kind == "queue":
            raise RuntimeError("queue failed")
        return _ok_result(candidate, mode, settings)

    monkeypatch.setattr(pipeline, "_process_candidate", process)
    result = pipeline.run_pipeline(
        settings, source_mode="instagram", day=date(2026, 12, 21), env={}
    )
    assert calls == ["queue", "backup"]
    assert result.source.kind == "backup"
    assert "https://example.com/v/1" in settings.queue_file.read_text(encoding="utf-8")


def test_failed_queue_fallback_falls_back_to_stock(settings, monkeypatch):
    settings.queue_file.parent.mkdir(parents=True, exist_ok=True)
    settings.queue_file.write_text("https://example.com/v/1\n", encoding="utf-8")
    monkeypatch.setattr(
        pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [_profile_item()]
    )
    monkeypatch.setattr(pipeline, "stock_candidates", lambda *a, **k: [_stock_item()])
    calls = []

    def process(candidate, mode, settings, *, day, env, seen):
        calls.append(candidate.kind)
        if candidate.kind != "stock":
            raise RuntimeError("download failed")
        return _ok_result(candidate, mode, settings)

    monkeypatch.setattr(pipeline, "_process_candidate", process)
    result = pipeline.run_pipeline(
        settings, source_mode="instagram", day=date(2026, 12, 21), env={}
    )
    assert calls == ["queue", "profile", "stock"]
    assert result.source.kind == "stock"
    assert "https://example.com/v/1" in settings.queue_file.read_text(encoding="utf-8")


def test_failed_backup_link_is_disabled_and_reported(settings, monkeypatch, tmp_path):
    import dataclasses

    settings.queue_file.parent.mkdir(parents=True, exist_ok=True)
    settings.queue_file.write_text("https://example.com/v/1\n", encoding="utf-8")
    backup_url = "https://www.instagram.com/reel/backup1/"
    backup_file = tmp_path / "backup_links.txt"
    backup_file.write_text(f"# backups\n{backup_url}\n", encoding="utf-8")
    real = dataclasses.replace(settings, backup_links_file=backup_file)

    backup = SourceItem(
        key="url:backup",
        kind="backup",
        url=backup_url,
        page_url=backup_url,
        label="backup1",
    )
    monkeypatch.setattr(
        pipeline.instagram_mod, "instagram_candidates", lambda *a, **k: [backup]
    )
    monkeypatch.setattr(pipeline, "stock_candidates", lambda *a, **k: [])

    calls = []

    def process(candidate, mode, settings, *, day, env, seen):
        calls.append(candidate.kind)
        if candidate.kind in ("queue", "backup"):
            raise RuntimeError("download failed")
        return _ok_result(candidate, mode, settings)

    monkeypatch.setattr(pipeline, "_process_candidate", process)
    with pytest.raises(pipeline.PipelineError):
        pipeline.run_pipeline(
            real, source_mode="instagram", day=date(2026, 12, 21), env={}
        )
    assert "backup" in calls
    assert backup_url not in [
        line.strip()
        for line in backup_file.read_text().splitlines()
        if line.strip().startswith("http")
    ]
    assert pipeline.get_last_failed_backup_link() == backup_url


def test_resolve_candidates_does_not_call_profile_listing(settings, monkeypatch, tmp_path):
    import dataclasses
    from datetime import date

    def fail_profile_listing(*args, **kwargs):
        raise AssertionError("profile listing must not be called")

    monkeypatch.setattr(pipeline.instagram_mod, "list_profile_reels", fail_profile_listing)
    monkeypatch.setattr(pipeline, "stock_candidates", lambda *a, **k: [])

    settings.queue_file.parent.mkdir(parents=True, exist_ok=True)
    settings.queue_file.write_text("https://example.com/v/1\n", encoding="utf-8")
    backup_file = tmp_path / "backup_links.txt"
    backup_file.write_text("https://www.instagram.com/reel/backup1/\n", encoding="utf-8")
    real = dataclasses.replace(settings, backup_links_file=backup_file)

    candidates, mode = pipeline.resolve_candidates(
        real, "queue", None, _seen(real), env={}, day=date(2026, 12, 21)
    )
    assert mode == "queue"
    assert [c.kind for c in candidates] == ["queue", "backup"]
