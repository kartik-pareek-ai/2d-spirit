from __future__ import annotations


import pytest
import requests

from vta import acquire as acquire_mod
from vta import instagram as ig
from vta.acquire import DownloaderError, SourceItem
from vta.stock import StockError, fetch_pixabay, parse_pixabay
from vta.upload import build_metadata


def test_profiles_compatibility_module_imports():
    import vta.profiles as profiles_mod

    assert callable(profiles_mod.instagram_candidates)
    assert callable(profiles_mod.list_profile_reels)


def test_candidates_skip_personal_caption_in_description(monkeypatch):
    reel = ig.SourceItem(
        key="ig:vlog",
        kind="profile",
        url="https://www.instagram.com/reel/vlog/",
        page_url="https://www.instagram.com/reel/vlog/",
        title="Sunday",
        description="A day in my life vlog at home",
        label="Sunday",
    )
    monkeypatch.setattr(ig, "list_profile_reels", lambda *a, **k: [reel])
    assert ig.instagram_candidates([], profiles=["p"], env={}) == []


def test_profile_and_backup_urls_dedupe_across_key_prefixes(monkeypatch):
    url = "https://www.instagram.com/reel/same/"
    backup = "https://www.instagram.com/reel/backup/"
    monkeypatch.setattr(ig, "list_profile_reels", lambda *a, **k: [])
    # Backup key already seen: later profile listing of the same URL is skipped.
    seen_backup = [ig.queue_seen_key(backup)]
    assert (
        ig.instagram_candidates(seen_backup, profiles=[], backup_links=[backup], env={})
        == []
    )
    # Profile key already seen: backup link with the same URL is skipped.
    seen_profile = [ig.instagram_seen_key(url)]
    assert (
        ig.instagram_candidates(seen_profile, profiles=[], backup_links=[url], env={})
        == []
    )


def test_profile_and_backup_duplicate_in_same_run_is_skipped(monkeypatch):
    url = "https://www.instagram.com/reel/same/"
    reel = ig.SourceItem(
        key=ig.instagram_seen_key(url),
        kind="profile",
        url=url,
        page_url=url,
        label="reel",
    )
    monkeypatch.setattr(ig, "list_profile_reels", lambda *a, **k: [reel])
    candidates = ig.instagram_candidates([], profiles=["p"], backup_links=[url], env={})
    assert [c.kind for c in candidates] == ["profile"]


def test_http_download_strips_url_query_from_transport_errors(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise requests.ConnectionError(
            "failed to reach https://cdn.example/v.mp4?token=SECRET_QUERY"
        )

    monkeypatch.setattr(acquire_mod.requests, "get", boom)
    with pytest.raises(DownloaderError) as excinfo:
        acquire_mod._http_download(
            "https://cdn.example/v.mp4?token=SECRET_QUERY", tmp_path / "v.mp4"
        )
    message = str(excinfo.value)
    assert "SECRET_QUERY" not in message
    assert "https://cdn.example/v.mp4" in message
    assert "SECRET_QUERY" not in acquire_mod.sanitize_text(
        "bad https://pixabay.com/api/videos/?key=SECRET_QUERY&q=x"
    )


def test_parse_pixabay_builds_page_url_when_missing():
    payload = {
        "hits": [
            {
                "id": 501,
                "duration": 28,
                "user": "Ravi",
                "videos": {
                    "medium": {
                        "url": "https://cdn.pixabay.example/medium.mp4",
                        "width": 1080,
                        "height": 1920,
                    }
                },
            }
        ]
    }
    items = parse_pixabay(payload, "autumn leaves")
    assert items[0].page_url == "https://pixabay.com/videos/id-501/"


def test_fetch_pixabay_error_does_not_leak_api_key():
    def fake_get(url, **kwargs):
        raise requests.ConnectionError(
            "Max retries exceeded with url: https://pixabay.com/api/videos/?key=SECRET_KEY&q=x"
        )

    with pytest.raises(StockError) as excinfo:
        fetch_pixabay("SECRET_KEY", "autumn leaves", http_get=fake_get)
    message = str(excinfo.value)
    assert "SECRET_KEY" not in message
    assert "https://pixabay.com/api/videos/" in message


def test_backup_metadata_credit_without_source_link():
    backup = SourceItem(
        key="url:1",
        kind="backup",
        url="https://www.instagram.com/twistverse.studio/reel/abc/",
        page_url="https://www.instagram.com/twistverse.studio/reel/abc/",
        credit="Video by @twistverse.studio",
    )
    meta = build_metadata(backup, "Original", 15.0)
    assert "Video by @twistverse.studio" not in meta.description
    assert "Video by @twistverse.studio" not in meta.caption
    assert meta.caption.rstrip().endswith("Credit: @twistverse.studio")
    assert "#shorts #reels" not in meta.caption
    assert "Source:" not in meta.description
    assert "Source:" not in meta.caption
    assert "instagram.com" not in meta.description
    assert "instagram.com" not in meta.caption
