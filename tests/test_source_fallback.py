"""Empty-queue fallback: the run never crashes on a queue that has no links."""

from __future__ import annotations

from datetime import date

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


def test_instagram_is_the_default_source_mode():
    parser = pipeline._build_parser()
    assert parser.parse_args([]).source == "instagram"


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
    assert mode == "profile"
    assert [c.kind for c in candidates] == ["profile", "queue", "stock"]


def test_all_instagram_candidates_failing_falls_back_to_queue(settings, monkeypatch):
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
        lambda *a, **k: [_profile_item(), backup],
    )
    monkeypatch.setattr(pipeline, "stock_candidates", lambda *a, **k: [])
    calls = []

    def process(candidate, mode, settings, *, day, env, seen):
        calls.append(candidate.kind)
        if candidate.kind in ("profile", "backup"):
            raise RuntimeError("download failed")
        return _ok_result(candidate, mode, settings)

    monkeypatch.setattr(pipeline, "_process_candidate", process)
    result = pipeline.run_pipeline(
        settings, source_mode="instagram", day=date(2026, 12, 21), env={}
    )
    assert calls == ["profile", "backup", "queue"]
    assert result.source.kind == "queue"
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
    assert calls == ["profile", "queue", "stock"]
    assert result.source.kind == "stock"
    assert "https://example.com/v/1" in settings.queue_file.read_text(encoding="utf-8")
