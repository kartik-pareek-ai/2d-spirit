from __future__ import annotations

import logging
from pathlib import Path

import pytest

from vta import release_store, upload as upload_mod
from vta.acquire import SourceItem
from vta.config import Settings
from vta.release_store import GitHubReleaseStore, ReleaseAsset, ReleaseError
from vta.upload import (
    INSTAGRAM_SECRET_NAMES,
    YOUTUBE_SECRET_NAMES,
    UploadError,
    UploadMetadata,
    build_metadata,
    has_any_upload_credentials,
    missing_credentials,
    upload_all,
    upload_instagram,
    upload_youtube,
)

YT_ENV = {
    "YOUTUBE_CLIENT_ID": "YT_CLIENT_VALUE",
    "YOUTUBE_CLIENT_SECRET": "YT_SECRET_VALUE",
    "YOUTUBE_REFRESH_TOKEN": "YT_REFRESH_VALUE",
}
IG_ENV = {
    "INSTAGRAM_BUSINESS_ACCOUNT_ID": "17890000000000001",
    "INSTAGRAM_ACCESS_TOKEN": "IG_TOKEN_VALUE",
}
GH_ENV = {"GITHUB_TOKEN": "GH_TOKEN_VALUE", "GITHUB_REPOSITORY": "kartikkparik/video-to-anime"}


class FakeResp:
    def __init__(self, status_code=200, payload=None, text="", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON payload")
        return self._payload


def _video(tmp_path: Path) -> Path:
    path = tmp_path / "video.mp4"
    path.write_bytes(b"fake-mp4-bytes" * 4096)
    return path


def _meta() -> UploadMetadata:
    return UploadMetadata(title="Test title #Shorts", description="desc", caption="caption", tags=["a"])


def test_missing_credentials_lists_names():
    assert missing_credentials("youtube", {}) == list(YOUTUBE_SECRET_NAMES)
    assert missing_credentials("instagram", {}) == list(INSTAGRAM_SECRET_NAMES)
    assert has_any_upload_credentials({}) is False
    assert has_any_upload_credentials(YT_ENV) is True
    assert has_any_upload_credentials(IG_ENV) is True


def test_youtube_dry_run_with_flag_logs_clean_message_and_makes_no_request(tmp_path, caplog, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("network must not be called in dry-run")

    monkeypatch.setattr(upload_mod.requests, "post", fail)
    caplog.set_level(logging.INFO, logger="vta.upload")
    video = _video(tmp_path)
    result = upload_youtube(video, _meta(), Settings(dry_run=True), env=YT_ENV)
    assert result.status == "dry_run" and result.dry_run is True
    text = caplog.text
    assert "[DRY_RUN] YouTube: no upload (DRY_RUN=1)" in text
    assert "Would upload video.mp4" in text
    assert "Test title #Shorts" in text
    for value in YT_ENV.values():
        assert value not in text


def test_youtube_dry_run_with_missing_secrets_lists_names(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(upload_mod.requests, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")))
    caplog.set_level(logging.INFO, logger="vta.upload")
    result = upload_youtube(_video(tmp_path), _meta(), Settings(dry_run=False), env={})
    assert result.status == "dry_run"
    text = caplog.text
    assert "missing secrets: YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN" in text


def test_instagram_dry_run_logs_both_reasons(tmp_path, caplog, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("network must not be called in dry-run")

    monkeypatch.setattr(upload_mod.requests, "post", fail)
    monkeypatch.setattr(upload_mod.requests, "get", fail)
    caplog.set_level(logging.INFO, logger="vta.upload")
    video = _video(tmp_path)

    result = upload_instagram(video, _meta(), None, Settings(dry_run=True), env=IG_ENV)
    assert result.status == "dry_run"
    assert "[DRY_RUN] Instagram: no upload (DRY_RUN=1)" in caplog.text
    assert "Would publish Reel via Graph API" in caplog.text
    for value in IG_ENV.values():
        assert value not in caplog.text

    caplog.clear()
    result = upload_instagram(video, _meta(), None, Settings(dry_run=False), env={})
    assert result.status == "dry_run"
    assert "missing secrets: INSTAGRAM_BUSINESS_ACCOUNT_ID, INSTAGRAM_ACCESS_TOKEN" in caplog.text


def test_upload_all_dry_run_skips_all_network_and_release_assets(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(upload_mod.requests, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")))
    monkeypatch.setattr(upload_mod.requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")))

    def no_store(*args, **kwargs):
        raise AssertionError("release store must not be created in dry-run")

    caplog.set_level(logging.INFO, logger="vta.upload")
    outcome = upload_all(
        _video(tmp_path),
        _meta(),
        Settings(dry_run=True),
        env={**YT_ENV, **IG_ENV, **GH_ENV},
        release_store_factory=no_store,
    )
    assert outcome.errors == []
    assert outcome.any_uploaded is False
    assert outcome.all_dry_run is True
    assert [r.platform for r in outcome.results] == ["youtube", "instagram"]
    assert all(r.status == "dry_run" and r.dry_run for r in outcome.results)
    assert caplog.text.count("[DRY_RUN]") == 2


def test_build_metadata_limits_and_credit():
    stock = SourceItem(
        key="pexels:1",
        kind="stock",
        url="https://www.pexels.com/video/x-1/",
        page_url="https://www.pexels.com/video/x-1/",
        download_url="https://cdn.example/v.mp4",
        credit="Video by Asha on Pexels",
        query="nature waterfall",
    )
    meta = build_metadata(stock, "Hayao", 42.0)
    assert meta.title == "Anime Nature Waterfall #Shorts"
    assert "Video by Asha on Pexels" not in meta.description
    assert "https://www.pexels.com/video/x-1/" in meta.description
    assert meta.caption.rstrip().endswith("Video by Asha on Pexels")
    assert "#shorts #reels" not in meta.caption
    assert "#shorts #reels" in meta.description
    assert len(meta.title) <= 100 and len(meta.description) <= 5000 and len(meta.caption) <= 2200
    assert meta.caption.startswith(meta.title)

    anime_query = SourceItem(
        key="pexels:2",
        kind="stock",
        url="u",
        download_url="d",
        query="anime city night",
    )
    assert build_metadata(anime_query, "Hayao", 10).title == "Anime City Night #Shorts"

    queue = SourceItem(key="url:1", kind="queue", url="https://example.com/viral", page_url="https://instagram.com/viralprofile")
    qmeta = build_metadata(queue, "Shinkai", 50.0)
    assert qmeta.title == "Anime Short"
    assert "Anime Style Edit #Shorts" not in qmeta.title
    assert "Anime Style Edit #Shorts" not in qmeta.caption
    assert "#shorts #reels" not in qmeta.caption
    assert "Credit: @viralprofile" in qmeta.description
    assert "Credit: @viralprofile" in qmeta.caption
    assert "Source:" not in qmeta.description
    assert "Source:" not in qmeta.caption
    assert "https://example.com/viral" not in qmeta.description
    assert "https://example.com/viral" not in qmeta.caption

    local = SourceItem(key="local:x", kind="local", url="/tmp/x.mp4")
    lmeta = build_metadata(local, "Hayao", 2.5)
    assert "Source:" not in lmeta.description and "Video by" not in lmeta.description

    huge = SourceItem(
        key="pexels:3",
        kind="stock",
        url="u",
        download_url="d",
        query="very long " * 40,
        credit="credit " * 100,
        page_url="https://example.com/" + "x" * 500,
    )
    big = build_metadata(huge, "Hayao", 30)
    assert len(big.title) <= 100 and len(big.caption) <= 2200 and len(big.description) <= 5000


def test_queue_metadata_has_no_instagram_link():
    queue = SourceItem(
        key="url:2", kind="queue", url="https://example.com/viral",
        page_url="https://www.instagram.com/someuser/",
    )
    meta = build_metadata(queue, "Shinkai", 10.0)
    assert "instagram.com" not in meta.description
    assert "instagram.com" not in meta.caption
    assert "Credit: @someuser" in meta.description
    assert "Credit: @someuser" in meta.caption


def test_youtube_real_upload_request_sequence(tmp_path, caplog, monkeypatch):
    video = _video(tmp_path)
    calls = {}

    def fake_post(url, **kwargs):
        calls["post_url"] = url
        if url == upload_mod.YOUTUBE_TOKEN_URL:
            calls["token"] = kwargs
            return FakeResp(200, {"access_token": "ACCESS_TOKEN_VALUE", "expires_in": 3600})
        if url == upload_mod.YOUTUBE_UPLOAD_URL:
            calls["init"] = kwargs
            return FakeResp(200, {}, headers={"Location": "https://upload.example/session/abc"})
        raise AssertionError(f"unexpected POST {url}")

    def fake_put(url, **kwargs):
        calls["put_url"] = url
        calls["put"] = kwargs
        calls["uploaded_bytes"] = kwargs["data"].read()
        return FakeResp(200, {"id": "abc123"})

    monkeypatch.setattr(upload_mod.requests, "post", fake_post)
    monkeypatch.setattr(upload_mod.requests, "put", fake_put)
    caplog.set_level(logging.INFO, logger="vta.upload")
    meta = UploadMetadata(title="Real title", description="Real description", caption="c", tags=["anime"])
    result = upload_youtube(video, meta, Settings(dry_run=False), env=YT_ENV)

    assert result.status == "uploaded" and result.dry_run is False
    assert result.video_id == "abc123"
    assert result.url == "https://youtube.com/shorts/abc123"
    assert calls["token"]["data"] == {
        "client_id": "YT_CLIENT_VALUE",
        "client_secret": "YT_SECRET_VALUE",
        "refresh_token": "YT_REFRESH_VALUE",
        "grant_type": "refresh_token",
    }
    assert calls["init"]["params"] == {"uploadType": "resumable", "part": "snippet,status"}
    assert calls["init"]["headers"]["Authorization"] == "Bearer ACCESS_TOKEN_VALUE"
    assert calls["init"]["headers"]["X-Upload-Content-Length"] == str(video.stat().st_size)
    assert calls["init"]["headers"]["X-Upload-Content-Type"] == "video/mp4"
    assert calls["init"]["json"]["snippet"]["title"] == "Real title"
    assert calls["init"]["json"]["snippet"]["categoryId"] == "24"
    assert calls["init"]["json"]["status"] == {"privacyStatus": "public", "selfDeclaredMadeForKids": False}
    assert calls["put_url"] == "https://upload.example/session/abc"
    assert calls["put"]["headers"]["Content-Type"] == "video/mp4"
    assert calls["uploaded_bytes"] == video.read_bytes()
    assert "ACCESS_TOKEN_VALUE" not in caplog.text
    for value in YT_ENV.values():
        assert value not in caplog.text


def test_youtube_oauth_failure_raises_without_echoing_secrets(tmp_path, monkeypatch):
    secret_env = {**YT_ENV, "YOUTUBE_CLIENT_SECRET": "SUPER_SECRET_VALUE_123"}
    monkeypatch.setattr(
        upload_mod.requests,
        "post",
        lambda url, **kwargs: FakeResp(400, text='{"error":"invalid_grant"}'),
    )
    with pytest.raises(UploadError, match="OAuth token refresh failed") as excinfo:
        upload_youtube(_video(tmp_path), _meta(), Settings(dry_run=False), env=secret_env)
    message = str(excinfo.value)
    assert "SUPER_SECRET_VALUE_123" not in message
    assert "YT_REFRESH_VALUE" not in message


def test_instagram_poll_error_status_raises(tmp_path, monkeypatch):
    def fake_post(url, **kwargs):
        return FakeResp(200, {"id": "container1"})

    def fake_get(url, **kwargs):
        return FakeResp(200, {"status_code": "ERROR", "status": "Failed to process video"})

    monkeypatch.setattr(upload_mod.requests, "post", fake_post)
    monkeypatch.setattr(upload_mod.requests, "get", fake_get)
    env = {**IG_ENV, "IG_POLL_ATTEMPTS": "2", "IG_POLL_INTERVAL": "0"}
    with pytest.raises(UploadError, match="processing failed"):
        upload_instagram(_video(tmp_path), _meta(), "https://example.test/v.mp4", Settings(dry_run=False), env=env)


class FakeReleaseStore:
    def __init__(self, token, repo):
        self.token = token
        self.repo = repo
        self.asset = ReleaseAsset(
            release_id=42,
            tag="upload-test-tag",
            asset_name="video.mp4",
            public_url="https://github.com/kartikkparik/video-to-anime/releases/download/upload-test-tag/video.mp4",
        )
        self.calls = []

    def create_and_upload(self, video_path, *, asset_name="video.mp4"):
        self.calls.append(("create", Path(video_path).name))
        return self.asset

    def delete(self, asset):
        self.calls.append(("delete", asset.tag))
        return True


def _fake_ig_post(events, fail_media=False):
    def fake_post(url, **kwargs):
        if url.endswith("/media"):
            events.append("ig_container")
            if fail_media:
                return FakeResp(500, text="container boom")
            assert kwargs["data"]["media_type"] == "REELS"
            assert kwargs["data"]["video_url"].endswith("/video.mp4")
            assert kwargs["headers"]["Authorization"] == "Bearer IG_TOKEN_VALUE"
            assert "access_token" not in kwargs["data"]
            return FakeResp(200, {"id": "container1"})
        if url.endswith("/media_publish"):
            events.append("ig_publish")
            assert kwargs["data"] == {"creation_id": "container1"}
            return FakeResp(200, {"id": "media1"})
        raise AssertionError(f"unexpected POST {url}")

    return fake_post


def _fake_ig_get(events):
    polls = {"count": 0}

    def fake_get(url, **kwargs):
        if url.endswith("container1"):
            polls["count"] += 1
            events.append("ig_status")
            # First poll is still processing; the next poll is ready to publish.
            status = "IN_PROGRESS" if polls["count"] == 1 else "FINISHED"
            return FakeResp(200, {"status_code": status})
        if url.endswith("media1"):
            events.append("ig_permalink")
            return FakeResp(200, {"permalink": "https://www.instagram.com/reel/xyz/"})
        raise AssertionError(f"unexpected GET {url}")

    return fake_get


def test_upload_all_publishes_instagram_then_deletes_release_asset(tmp_path, monkeypatch, caplog):
    events = []
    stores = []

    def factory(token, repo):
        events.append(("store", token, repo))
        store = FakeReleaseStore(token, repo)
        stores.append(store)
        return store

    monkeypatch.setattr(upload_mod.requests, "post", _fake_ig_post(events))
    monkeypatch.setattr(upload_mod.requests, "get", _fake_ig_get(events))
    caplog.set_level(logging.INFO, logger="vta.upload")
    env = {**IG_ENV, **GH_ENV, "IG_POLL_ATTEMPTS": "3", "IG_POLL_INTERVAL": "0"}
    outcome = upload_all(
        _video(tmp_path), _meta(), Settings(dry_run=False), env=env, release_store_factory=factory
    )

    assert outcome.errors == []
    assert outcome.any_uploaded is True
    assert [r.status for r in outcome.results] == ["dry_run", "uploaded"]
    ig = outcome.results[1]
    assert ig.video_id == "media1" and ig.url == "https://www.instagram.com/reel/xyz/"
    assert ("store", "GH_TOKEN_VALUE", "kartikkparik/video-to-anime") in events
    assert "ig_container" in events and "ig_status" in events and "ig_publish" in events
    assert stores[0].calls == [("create", "video.mp4"), ("delete", "upload-test-tag")]
    # Store creation happened before Instagram work; its cleanup record is last.
    assert events.index("ig_container") < events.index("ig_publish") < events.index("ig_permalink")
    assert "GH_TOKEN_VALUE" not in caplog.text and "IG_TOKEN_VALUE" not in caplog.text


def test_upload_all_deletes_release_asset_when_instagram_fails(tmp_path, monkeypatch):
    events = []

    def factory(token, repo):
        store = FakeReleaseStore(token, repo)
        events.append(("store", store))
        return store

    monkeypatch.setattr(upload_mod.requests, "post", _fake_ig_post(events, fail_media=True))
    monkeypatch.setattr(upload_mod.requests, "get", _fake_ig_get(events))
    env = {**IG_ENV, **GH_ENV, "IG_POLL_INTERVAL": "0"}
    outcome = upload_all(
        _video(tmp_path), _meta(), Settings(dry_run=False), env=env, release_store_factory=factory
    )
    assert outcome.any_uploaded is False
    assert len(outcome.errors) == 1
    assert "Instagram upload failed" in outcome.errors[0]
    assert outcome.results[1].status == "failed"
    store = events[0][1]
    assert store.calls == [("create", "video.mp4"), ("delete", "upload-test-tag")]
    assert "IG_TOKEN_VALUE" not in outcome.errors[0]


def test_upload_all_keeps_going_when_youtube_fails(tmp_path, monkeypatch):
    events = []
    stores = []

    def factory(token, repo):
        store = FakeReleaseStore(token, repo)
        stores.append(store)
        return store

    def fake_post(url, **kwargs):
        if url == upload_mod.YOUTUBE_TOKEN_URL:
            return FakeResp(500, text="oauth temporarily down")
        return _fake_ig_post(events)(url, **kwargs)

    monkeypatch.setattr(upload_mod.requests, "post", fake_post)
    monkeypatch.setattr(upload_mod.requests, "get", _fake_ig_get(events))
    env = {**YT_ENV, **IG_ENV, **GH_ENV, "IG_POLL_ATTEMPTS": "2", "IG_POLL_INTERVAL": "0"}
    outcome = upload_all(
        _video(tmp_path), _meta(), Settings(dry_run=False), env=env, release_store_factory=factory
    )
    assert outcome.any_uploaded is True  # Instagram still published
    assert len(outcome.errors) == 1 and "YouTube upload failed" in outcome.errors[0]
    assert [r.status for r in outcome.results] == ["failed", "uploaded"]
    assert stores[0].calls[-1] == ("delete", "upload-test-tag")


def test_upload_all_real_instagram_without_github_token_fails_without_release(tmp_path, monkeypatch):
    def no_store(*args, **kwargs):
        raise AssertionError("release store must not be created without repo credentials")

    outcome = upload_all(
        _video(tmp_path),
        _meta(),
        Settings(dry_run=False),
        env={**IG_ENV, "IG_POLL_INTERVAL": "0"},
        release_store_factory=no_store,
    )
    assert outcome.any_uploaded is False
    assert any("GITHUB_TOKEN" in error for error in outcome.errors)
    assert [r.status for r in outcome.results] == ["dry_run", "failed"]


def test_github_release_store_creates_uploads_and_deletes(tmp_path, monkeypatch):
    video = _video(tmp_path)
    calls = []

    def fake_post(url, **kwargs):
        if "/assets" in url:
            # requests streams this file object during the call; capture bytes now.
            kwargs = {**kwargs, "data": kwargs["data"].read()}
        calls.append(("post", url, kwargs))
        if url.endswith("/releases"):
            return FakeResp(201, {"id": 42})
        if "/assets" in url:
            return FakeResp(
                201,
                {
                    "id": 77,
                    "browser_download_url": "https://github.com/kartikkparik/video-to-anime/releases/download/upload-99/video.mp4",
                },
            )
        raise AssertionError(f"unexpected POST {url}")

    def fake_delete(url, **kwargs):
        calls.append(("delete", url, kwargs))
        return FakeResp(204)

    monkeypatch.setattr(release_store.requests, "post", fake_post)
    monkeypatch.setattr(release_store.requests, "delete", fake_delete)
    store = GitHubReleaseStore("GH_TOKEN_VALUE", "owner/repo", run_id="99")
    asset = store.create_and_upload(video)

    assert asset.release_id == 42
    assert asset.tag.startswith("upload-99-")
    assert asset.asset_id == 77
    assert asset.public_url.endswith("/releases/download/upload-99/video.mp4")
    create_kwargs = calls[0][2]
    assert create_kwargs["json"]["draft"] is False
    assert create_kwargs["json"]["prerelease"] is True
    assert create_kwargs["json"]["tag_name"] == asset.tag
    upload_kwargs = calls[1][2]
    assert calls[1][1].endswith("/releases/42/assets?name=video.mp4")
    assert upload_kwargs["headers"]["Content-Type"] == "video/mp4"
    assert upload_kwargs["headers"]["Content-Length"] == str(video.stat().st_size)
    assert upload_kwargs["data"] == video.read_bytes()

    assert store.delete(asset) is True
    delete_urls = [url for _, url, _ in calls[2:]]
    assert any("/releases/42" in url for url in delete_urls)
    assert any("/git/refs/tags/" in url and asset.tag in url for url in delete_urls)


def test_github_release_store_cleans_half_created_release_on_upload_failure(tmp_path, monkeypatch):
    video = _video(tmp_path)
    calls = []

    def fake_post(url, **kwargs):
        calls.append(("post", url))
        if url.endswith("/releases"):
            return FakeResp(201, {"id": 43})
        return FakeResp(500, text="asset upload boom")

    def fake_delete(url, **kwargs):
        calls.append(("delete", url))
        return FakeResp(204)

    monkeypatch.setattr(release_store.requests, "post", fake_post)
    monkeypatch.setattr(release_store.requests, "delete", fake_delete)
    store = GitHubReleaseStore("GH_TOKEN_VALUE", "owner/repo", run_id="100")
    with pytest.raises(ReleaseError, match="asset upload failed") as excinfo:
        store.create_and_upload(video)
    assert "GH_TOKEN_VALUE" not in str(excinfo.value)
    delete_urls = [url for kind, url in calls if kind == "delete"]
    assert any("/releases/43" in url for url in delete_urls)
    assert any("/git/refs/tags/upload-100-" in url for url in delete_urls)
