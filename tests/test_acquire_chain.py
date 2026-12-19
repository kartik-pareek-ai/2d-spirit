"""Fallback-chain ordering and error aggregation for queue downloads."""

from __future__ import annotations

from pathlib import Path

import pytest

from vta import acquire as acquire_mod
from vta.acquire import (
    AcquiredMedia,
    AcquisitionError,
    DownloaderError,
)
from vta.audio_window import Window


def _media(tmp_path: Path) -> AcquiredMedia:
    return AcquiredMedia(
        video_path=tmp_path / "video.mp4",
        audio_path=tmp_path / "audio.m4a",
        audio_start=1.0,
        video_trim_start=0.25,
        duration=10.0,
        method="direct",
        window=Window(1.0, 10.0),
        downloader="direct",
    )


def _fail_recorder(calls: list[str], name: str):
    def fail(*args, **kwargs):
        calls.append(name)
        raise DownloaderError(f"{name} strategy failed: simulated")

    return fail


def test_remote_chain_goes_ytdlp_then_cobalt_then_direct(settings, tmp_path, monkeypatch):
    calls: list[str] = []
    expected = _media(tmp_path)
    monkeypatch.setattr(acquire_mod, "_acquire_with_ytdlp", _fail_recorder(calls, "yt-dlp"))
    monkeypatch.setattr(acquire_mod, "_acquire_with_cobalt", _fail_recorder(calls, "cobalt"))

    def direct(url, workdir, cfg):
        calls.append("direct")
        assert url == "https://example.com/v.mp4?token=SECRET_QUERY"
        return expected

    monkeypatch.setattr(acquire_mod, "_acquire_with_direct", direct)

    media = acquire_mod._acquire_remote(
        "https://example.com/v.mp4?token=SECRET_QUERY",
        tmp_path / "work",
        settings,
        {"COBALT_API_URL": "https://cobalt.invalid"},
    )
    assert calls == ["yt-dlp", "cobalt", "direct"]
    assert media is expected


def test_remote_chain_continues_after_unexpected_exception(settings, tmp_path, monkeypatch):
    calls: list[str] = []

    def crash(*args, **kwargs):
        calls.append("yt-dlp")
        raise RuntimeError("unexpected yt-dlp crash")

    expected = _media(tmp_path)
    monkeypatch.setattr(acquire_mod, "_acquire_with_ytdlp", crash)
    monkeypatch.setattr(
        acquire_mod,
        "_acquire_with_cobalt",
        lambda *a, **k: (calls.append("cobalt") or expected),
    )
    monkeypatch.setattr(
        acquire_mod,
        "_acquire_with_direct",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("direct should not be needed")),
    )

    media = acquire_mod._acquire_remote("https://example.com/v", tmp_path / "work", settings, {})
    assert calls == ["yt-dlp", "cobalt"]
    assert media is expected


def test_remote_chain_reports_all_failures_and_strips_url_query(settings, tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(acquire_mod, "_acquire_with_ytdlp", _fail_recorder(calls, "yt-dlp"))
    monkeypatch.setattr(acquire_mod, "_acquire_with_cobalt", _fail_recorder(calls, "cobalt"))
    monkeypatch.setattr(acquire_mod, "_acquire_with_direct", _fail_recorder(calls, "direct"))

    with pytest.raises(AcquisitionError, match="all download strategies failed") as excinfo:
        acquire_mod._acquire_remote(
            "https://example.com/v.mp4?token=SECRET_QUERY",
            tmp_path / "work",
            settings,
            {},
        )
    message = str(excinfo.value)
    assert calls == ["yt-dlp", "cobalt", "direct"]
    assert "yt-dlp strategy failed" in message
    assert "cobalt strategy failed" in message
    assert "direct strategy failed" in message
    assert "SECRET_QUERY" not in message


def test_prepare_cookies_writes_private_file_and_never_logs(tmp_path, caplog):
    import base64
    import logging
    import os
    import stat

    caplog.set_level(logging.DEBUG, logger="vta.acquire")
    cookie_text = "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t0\tsid\tCOOKIE_SECRET_VALUE\n"
    env = {"YTDLP_COOKIES_B64": base64.b64encode(cookie_text.encode()).decode()}
    path = acquire_mod._prepare_cookies(tmp_path, env)
    assert path is not None
    assert Path(path).read_text(encoding="utf-8") == cookie_text
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert "COOKIE_SECRET_VALUE" not in caplog.text

    args = acquire_mod._ytdlp_common(tmp_path, {"YTDLP_COOKIES": cookie_text, "POT_SERVER_HOME": str(tmp_path / "pot")})
    assert "--cookies" in args
    assert any("youtubepot-bgutilscript:server_home=" in arg for arg in args)


def test_prepare_cookies_rejects_invalid_base64(tmp_path):
    with pytest.raises(AcquisitionError, match="valid base64"):
        acquire_mod._prepare_cookies(tmp_path, {"YTDLP_COOKIES_B64": "!!!not-base64!!!"})
