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
